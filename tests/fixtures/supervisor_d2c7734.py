# Frozen supervise() from desktop_runtime.py at d2c7734. The process fixture
# installs this function in the staged source module for supervisor launches only.
def supervise(database, payload, owner_fd, *, start_paused=False, source_exit_fd=None,
              source_instance=None, ready_fd=None, adopted_req_fd=None, adopted_ack_fd=None):
    """Retain ownership across coordinator restarts and orchestrate blue/green standbys."""
    from . import runtime_update
    directory = runtime_directory(database)
    current = Path(payload)
    failures = 0
    child = None
    req_read = adopted_req_fd
    ack_write = adopted_ack_fd

    if source_exit_fd is not None:
        atomic_json(directory / "supervisor.json", {
            "pid": os.getpid(), "source_instance": source_instance, "payload": str(current)})
        if ready_fd is not None:
            os.write(ready_fd, b"ready\n")
            os.close(ready_fd)
            ready_fd = None

    def spawn_coordinator(target: Path, *, paused: bool, standby: bool = False):
        r_read, r_write = os.pipe()
        s_req_read, s_req_write = os.pipe()
        s_ack_read, s_ack_write = os.pipe()
        c_read = c_write = c_ack_read = c_ack_write = None
        command = payload_command(target) + [
            "--runtime-serve", "--db", str(database),
            "--inherit-owner-fd", str(owner_fd), "--ready-fd", str(r_write),
            "--supervisor-req-fd", str(s_req_write), "--supervisor-ack-fd", str(s_ack_read),
        ]
        descriptors = [owner_fd, r_write, s_req_write, s_ack_read]
        if standby:
            c_read, c_write = os.pipe()
            c_ack_read, c_ack_write = os.pipe()
            descriptors.extend([c_read, c_ack_write])
            command += ["--commit-fd", str(c_read), "--commit-ack-fd", str(c_ack_write), "--runtime-start-paused"]
        elif paused:
            command.append("--runtime-start-paused")
        environment = payload_environment(target)
        environment["RIBBON_RUNTIME_SUPERVISED"] = "1"
        try:
            with (directory / "runtime.log").open("ab", buffering=0) as log:
                proc = subprocess.Popen(
                    command, env=environment, pass_fds=tuple(descriptors),
                    cwd=str(Path.home()), stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
                )
        except BaseException:
            for fd_item in (r_read, r_write, s_req_read, s_req_write, s_ack_read, s_ack_write,
                            c_read, c_write, c_ack_read, c_ack_write):
                if fd_item is not None:
                    os.close(fd_item)
            raise
        for fd_item in (r_write, s_req_write, s_ack_read, c_read, c_ack_write):
            if fd_item is not None:
                os.close(fd_item)
        return proc, r_read, s_req_read, s_ack_write, c_write, c_ack_read

    def cleanup_standby(state):
        if state is None:
            return
        proc, _target, c_write, c_ack_read, n_req_read, n_ack_write = state
        for fd_item in (c_write, c_ack_read, n_req_read, n_ack_write):
            if fd_item is not None:
                try:
                    os.close(fd_item)
                except OSError:
                    pass
        _terminate_child(proc)

    def perform_rollback_after_source_exit(source_proc, s_req, s_ack, exit_pipe):
        for fd_item in (s_req, s_ack):
            if fd_item is not None:
                try:
                    os.close(fd_item)
                except OSError:
                    pass
        if source_proc is not None:
            try:
                source_proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                _terminate_child(source_proc)
        elif exit_pipe is not None:
            try:
                while os.read(exit_pipe, 64):
                    pass
            finally:
                os.close(exit_pipe)
        update = runtime_update.read(directory)
        if not update:
            return False, current
        if update.get("cancelled"):
            stop_retained_transport(directory, database)
            if update.get("backup"):
                runtime_update.restore(str(database), directory, update)
            else:
                runtime_update.write(directory, update, phase="rolled-back")
            clear_stopped_projection(database)
            record_path = directory / "discovery.json"
            record_path.unlink(missing_ok=True)
            atomic_json(directory / "stop-proof.json", {
                "instance": update["source_instance"], "database": str(Path(database).resolve()),
                "schema": SCHEMA_VERSION, "protocol": PROTOCOL_VERSION})
            return True, current
        update = runtime_update.write(directory, update,
                                      error="Candidate exited before readiness; previous coordinator restored.")
        if update.get("backup"):
            runtime_update.restore(str(database), directory, update)
        else:
            runtime_update.write(directory, update, phase="rolled-back")
        return False, Path(update["previous"])

    try:
        while True:
            if child is None and source_exit_fd is None:
                proc, r_read, req_read, ack_write, _, _ = spawn_coordinator(current, paused=start_paused)
                ready = False
                try:
                    deadline = time.monotonic() + 30
                    while proc.poll() is None and time.monotonic() < deadline:
                        readable, _, _ = select.select([r_read], [], [], 0.1)
                        if readable:
                            ready = os.read(r_read, 32) == b"ready\n"
                            break
                finally:
                    os.close(r_read)
                if not ready:
                    os.close(req_read)
                    os.close(ack_write)
                    req_read = ack_write = None
                    _terminate_child(proc)
                    failures += 1
                    if failures >= 3:
                        raise RuntimeError("Coordinator repeatedly failed to restore; provider transports remain retained.")
                    time.sleep(0.2)
                    continue
                failures = 0
                child = proc
                atomic_json(directory / "supervisor.json", {
                    "pid": os.getpid(), "coordinator_pid": child.pid, "payload": str(current)})

            standby_state = None
            buffer = bytearray()
            rollback_triggered = False
            while True:
                readable, _, _ = select.select([req_read], [], [], 0.2)
                if not readable:
                    if child is not None and child.poll() is not None:
                        break
                    continue
                chunk = os.read(req_read, 4096)
                if not chunk:
                    break
                buffer.extend(chunk)
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    request = json.loads(line.decode("utf-8"))
                    op = request.get("op")
                    if op == "prepare_candidate":
                        cleanup_standby(standby_state)
                        standby_state = None
                        target_path = Path(request["target"])
                        update = runtime_update.read(directory)
                        if update:
                            update = runtime_update.write(directory, update, phase="trial")
                        try:
                            c_proc, c_ready_read, n_req_read, n_ack_write, c_write, c_ack_read = spawn_coordinator(
                                target_path, paused=True, standby=True)
                        except Exception as exc:
                            os.write(ack_write, (json.dumps({
                                "ok": False, "rollback_required": True, "error": str(exc)}) + "\n").encode("utf-8"))
                            rollback_triggered = True
                            break
                        prepared_ok = False
                        cancelled_during_trial = False
                        try:
                            deadline = time.monotonic() + 30
                            while c_proc.poll() is None and time.monotonic() < deadline:
                                latest = runtime_update.read(directory)
                                if latest and latest.get("cancelled"):
                                    cancelled_during_trial = True
                                ready_fds, _, _ = select.select([c_ready_read], [], [], 0.05)
                                if ready_fds:
                                    prepared_ok = os.read(c_ready_read, 32) == b"prepared\n"
                                    break
                        finally:
                            os.close(c_ready_read)
                        latest = runtime_update.read(directory)
                        if latest and latest.get("cancelled"):
                            cancelled_during_trial = True
                        if prepared_ok and not cancelled_during_trial:
                            standby_state = (c_proc, target_path, c_write, c_ack_read, n_req_read, n_ack_write)
                            os.write(ack_write, (json.dumps({"ok": True, "pid": c_proc.pid}) + "\n").encode("utf-8"))
                        else:
                            cleanup_standby((c_proc, target_path, c_write, c_ack_read, n_req_read, n_ack_write))
                            os.write(ack_write, (json.dumps({
                                "ok": False, "rollback_required": True, "cancelled": cancelled_during_trial,
                                "error": "Candidate exited before readiness; previous coordinator restored.",
                            }) + "\n").encode("utf-8"))
                            rollback_triggered = True
                            break
                    elif op == "abort_candidate":
                        cleanup_standby(standby_state)
                        standby_state = None
                        os.write(ack_write, b'{"ok":true}\n')
                    elif op == "commit_candidate":
                        if standby_state is None:
                            os.write(ack_write, b'{"ok":false,"error":"No prepared candidate."}\n')
                            rollback_triggered = True
                            break
                        c_proc, target_path, c_write, c_ack_read, n_req_read, n_ack_write = standby_state
                        standby_state = None
                        guard = lock_file(directory / "update-control.lock", blocking=True)
                        try:
                            latest = runtime_update.read(directory)
                            cancelled = bool(latest and latest.get("cancelled"))
                            if not cancelled:
                                runtime_update.write(
                                    directory, latest, phase="committed", uninterrupted=True, blocked=[],
                                    admission_drain_seconds=request.get("admission_drain_seconds", 0.0),
                                    queue_owner=request.get("queue_owner"),
                                    schedule_start=request.get("schedule_start"),
                                )
                        finally:
                            os.close(guard)
                        if cancelled:
                            cleanup_standby((c_proc, target_path, c_write, c_ack_read, n_req_read, n_ack_write))
                            os.write(ack_write, b'{"ok":false,"cancelled":true}\n')
                            rollback_triggered = True
                            break
                        commit_payload = json.dumps({
                            "commit": True,
                            "queue_owner": request.get("queue_owner"),
                            "schedule_start": request.get("schedule_start"),
                        }).encode("utf-8") + b"\n"
                        committed_ok = False
                        try:
                            os.write(c_write, commit_payload)
                            os.close(c_write)
                            c_write = None
                            deadline = time.monotonic() + 20
                            while c_proc.poll() is None and time.monotonic() < deadline:
                                ready_fds, _, _ = select.select([c_ack_read], [], [], 0.05)
                                if ready_fds:
                                    committed_ok = os.read(c_ack_read, 32) == b"committed\n"
                                    break
                        except OSError:
                            committed_ok = False
                        finally:
                            if c_write is not None:
                                os.close(c_write)
                            os.close(c_ack_read)
                        if not committed_ok:
                            cleanup_standby((c_proc, target_path, None, None, n_req_read, n_ack_write))
                            os.write(ack_write, b'{"ok":false,"error":"Candidate failed commit."}\n')
                            rollback_triggered = True
                            break
                        os.write(ack_write, b'{"ok":true}\n')
                        old_child, old_exit = child, source_exit_fd
                        os.close(req_read)
                        os.close(ack_write)
                        if old_child is not None:
                            threading.Thread(target=old_child.wait, daemon=True).start()
                        if old_exit is not None:
                            os.close(old_exit)
                            source_exit_fd = None
                        child = c_proc
                        current = target_path
                        req_read, ack_write = n_req_read, n_ack_write
                        buffer.clear()
                        atomic_json(directory / "supervisor.json", {
                            "pid": os.getpid(), "coordinator_pid": child.pid, "payload": str(current)})
                if rollback_triggered:
                    break

            cleanup_standby(standby_state)
            standby_state = None

            if rollback_triggered:
                should_exit, next_payload = perform_rollback_after_source_exit(child, req_read, ack_write, source_exit_fd)
                child = None
                source_exit_fd = None
                req_read = ack_write = None
                if should_exit:
                    return 0
                current = next_payload
                update = runtime_update.read(directory)
                start_paused = bool(update and update.get("requires_review"))
                continue

            for fd_item in (req_read, ack_write):
                if fd_item is not None:
                    os.close(fd_item)
            req_read = ack_write = None
            if child is not None:
                result = child.wait()
                child = None
            else:
                result = 0
                if source_exit_fd is not None:
                    try:
                        while os.read(source_exit_fd, 64):
                            pass
                    finally:
                        os.close(source_exit_fd)
                        source_exit_fd = None
            proof = directory / "stop-proof.json"
            if result == 0 and proof.exists():
                return 0
            update = runtime_update.read(directory)
            start_paused = bool(update and update.get("requires_review"))
    finally:
        for fd_item in (ready_fd, source_exit_fd, req_read, ack_write):
            if fd_item is not None:
                try:
                    os.close(fd_item)
                except OSError:
                    pass
