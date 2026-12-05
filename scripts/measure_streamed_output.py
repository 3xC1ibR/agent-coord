#!/usr/bin/env python3
"""Measure streamed command output handling (agent-coord-0c5i).

Streams a wide-Unicode command output through BrowserSessions._event as
item/commandExecution/outputDelta frames, then delivers the provider's
item/completed payload with the complete output, as Codex does. While it
streams, client threads open other conversations and the streaming one over
HTTP (GET /api/browser/conversations/<id>/open?view=recent).

Reported: streaming time and nanoseconds per character, peak resident memory
during streaming and after completion, conversation-open latency
distributions, writer admission timeouts, saved row sizes, and whether the
stored complete output is byte-identical to what was streamed.

``--mode baseline`` restores the earlier unbounded concatenation for
comparison; use it only with small ``--characters`` values.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "plugins/agent-coord/scripts"))
sys.path.insert(0, str(ROOT / "tests"))

from agent_coord.codex_app_server import BrowserSessions  # noqa: E402
from agent_coord.store import CoordinationStore  # noqa: E402
from agent_coord.ui import make_ui_server  # noqa: E402
from test_codex_app_server import FakeCodex  # noqa: E402

# Wide characters: CPython stores this text at four bytes per character.
UNIT = "rg: 日本語 — résumé ✓ 🙂 voice-dispatch/transcripts/live.jsonl:1\n"


def resident_bytes(pid: int) -> int:
    output = subprocess.run(["ps", "-o", "rss=", "-p", str(pid)], capture_output=True, text=True).stdout
    return int(output.strip() or 0) * 1024


def distribution(samples: list[float]) -> dict:
    if not samples:
        return {"count": 0}
    ordered = sorted(samples)

    def percentile(fraction):
        return round(ordered[min(len(ordered) - 1, int(fraction * len(ordered)))], 3)

    return {"count": len(ordered), "p50_ms": percentile(0.50), "p95_ms": percentile(0.95),
            "p99_ms": percentile(0.99), "max_ms": round(ordered[-1], 3), "mean_ms": round(statistics.fmean(ordered), 3)}


def use_baseline(sessions: BrowserSessions) -> None:
    """Restore the pre-fix behaviour: unbounded concatenation and unbounded saved rows."""
    def append(thread_id, turn_id, item, delta):
        item["aggregatedOutput"] = (item.get("aggregatedOutput") or "") + delta

    sessions._append_output_locked = append
    sessions._retain_event_output = lambda thread_id, method, params: params
    sessions.store.transcripts._retained = lambda thread_id, turn: turn


def measure(characters: int, delta_units: int, mode: str, openers: int, conversations: int,
            rate: float | None) -> dict:
    pid = os.getpid()
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        store = CoordinationStore(root / "state.sqlite3")
        sessions = BrowserSessions(store, str(root), rpc_factory=FakeCodex)
        if mode == "baseline":
            use_baseline(sessions)
        server = make_ui_server(store, port=0, cwd=str(root), browser_sessions=sessions)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        url = "http://127.0.0.1:" + str(server.server_address[1])
        try:
            # Other conversations with ordinary saved history.
            others = []
            for index in range(conversations):
                identity = sessions.create({"name": f"Conversation {index}"})["session"]["thread_id"]
                turns = [{"id": f"turn-{n}", "status": "completed", "items": [
                    {"id": f"user-{n}", "type": "userMessage", "content": [{"type": "text", "text": f"Request {n}"}]},
                    {"id": f"exec-{n}", "type": "commandExecution", "command": "make test",
                     "aggregatedOutput": "ok\n" * 400},
                    {"id": f"answer-{n}", "type": "agentMessage", "text": f"Answer {n} " * 40}]} for n in range(30)]
                sessions._remember_thread({"id": identity, "turns": turns, "status": {"type": "idle"}})
                others.append(identity)
            streaming = sessions.create({"name": "Search everything"})["session"]["thread_id"]
            assert sessions.persistence.flush(timeout=30)
            turn_id = sessions.send(streaming, {"message": "Search"})["turn"]["id"]
            params = {"threadId": streaming, "turnId": turn_id}
            item_id = "exec-search"
            sessions._event({"method": "item/started", "params": {**params, "item": {
                "id": item_id, "type": "commandExecution", "command": "rg -n voice-dispatch ~/.local/state",
                "aggregatedOutput": None, "status": "inProgress"}}})

            stop = threading.Event()
            latencies: dict[str, list[float]] = {"other": [], "streaming": []}
            failures: list[str] = []

            def open_loop(index: int) -> None:
                position = index
                while not stop.is_set():
                    target, kind = ((streaming, "streaming") if position % 5 == 0
                                    else (others[position % len(others)], "other"))
                    position += 1
                    started = time.perf_counter()
                    try:
                        with urllib.request.urlopen(f"{url}/api/browser/conversations/{target}/open?view=recent",
                                                    timeout=120) as response:
                            response.read()
                    except Exception as exc:  # noqa: BLE001 -- recorded as a failure.
                        failures.append(repr(exc))
                        continue
                    latencies[kind].append((time.perf_counter() - started) * 1000)
                    time.sleep(0.005)

            rss_samples: list[int] = []

            def sample_memory() -> None:
                while not stop.is_set():
                    rss_samples.append(resident_bytes(pid))
                    time.sleep(0.1)

            baseline_rss = resident_bytes(pid)
            threads = [threading.Thread(target=open_loop, args=(index,), daemon=True) for index in range(openers)]
            sampler = threading.Thread(target=sample_memory, daemon=True)
            for thread in [sampler, *threads]:
                thread.start()

            delta = UNIT * delta_units
            count = max(1, characters // len(delta))
            total = count * len(delta)
            digest = hashlib.sha256()
            # Each delta is decoded from its JSON frame, as the transport reader does.
            frame = json.dumps({"method": "item/commandExecution/outputDelta", "params": {
                **params, "itemId": item_id, "delta": delta}}, ensure_ascii=False)
            started = time.perf_counter()
            cpu_started = time.process_time()
            for index in range(count):
                sessions._event(json.loads(frame))
                digest.update(delta.encode("utf-8"))
                if rate:
                    ahead = (index + 1) * len(delta) / rate - (time.perf_counter() - started)
                    if ahead > 0:
                        time.sleep(ahead)
            stream_seconds = time.perf_counter() - started
            stream_cpu = time.process_time() - cpu_started
            streaming_peak = max(rss_samples or [baseline_rss])
            streaming_latencies = {kind: distribution(values) for kind, values in latencies.items()}
            for values in latencies.values():
                values.clear()

            completion_started = time.perf_counter()
            complete = UNIT * (count * delta_units)
            sessions._event({"method": "item/completed", "params": {**params, "item": {
                "id": item_id, "type": "commandExecution", "command": "rg -n voice-dispatch ~/.local/state",
                "aggregatedOutput": complete, "exitCode": 0, "status": "completed"}}})
            del complete
            sessions._event({"method": "turn/completed", "params": {
                "threadId": streaming, "turn": {"id": turn_id, "status": "completed", "items": []}}})
            assert sessions.persistence.flush(timeout=600, key=streaming)
            completion_seconds = time.perf_counter() - completion_started
            time.sleep(0.5)
            stop.set()
            for thread in threads:
                thread.join(timeout=150)
            sampler.join(timeout=5)
            completion_peak = max(rss_samples or [baseline_rss])

            transcripts = store.transcripts
            directory_path = transcripts.directory_for(streaming)
            # The download the application would serve: the record's verified, content-addressed file.
            stored = (sessions.output_file(streaming, turn_id, item_id)
                      or transcripts.stored_output_path(streaming, turn_id, item_id, digest.hexdigest()))
            stored_digest = None
            if stored.is_file():
                file_digest = hashlib.sha256()
                with open(stored, "rb") as handle:
                    for block in iter(lambda: handle.read(1 << 20), b""):
                        file_digest.update(block)
                stored_digest = file_digest.hexdigest()
            with sessions.lock:
                history_item = next(item for item in sessions.histories[streaming]["turns"][-1]["items"]
                                    if item["id"] == item_id)
                resident_display = len(history_item.get("aggregatedOutput") or "")
            writer = store._writer.snapshot()
            return {
                "mode": mode,
                "target_characters_per_second": rate,
                "characters": total,
                "deltas": count,
                "delta_characters": len(delta),
                "utf8_bytes": total * len(UNIT.encode("utf-8")) // len(UNIT),
                "stream_seconds": round(stream_seconds, 3),
                "stream_cpu_seconds": round(stream_cpu, 3),
                "nanoseconds_per_character": round(stream_seconds * 1e9 / total, 2),
                "characters_per_second": round(total / stream_seconds),
                "completion_seconds": round(completion_seconds, 3),
                "baseline_rss_mib": round(baseline_rss / 2**20, 1),
                "streaming_peak_rss_mib": round(streaming_peak / 2**20, 1),
                "streaming_peak_growth_mib": round((streaming_peak - baseline_rss) / 2**20, 1),
                "completion_peak_rss_mib": round(completion_peak / 2**20, 1),
                "open_during_streaming": streaming_latencies,
                "open_during_completion": {kind: distribution(values) for kind, values in latencies.items()},
                "open_failures": len(failures),
                "resident_display_characters": resident_display,
                "turns_full_bytes": (directory_path / "turns.full.jsonl").stat().st_size,
                "turns_compact_bytes": (directory_path / "turns.compact.jsonl").stat().st_size,
                "stored_output_bytes": stored.stat().st_size if stored.is_file() else None,
                "stored_output_identical": stored_digest == digest.hexdigest() if stored_digest else False,
                "admission_timeouts": writer["admission_timeouts"],
                "writer_hold": writer["writer_hold"],
            }
        finally:
            server.shutdown()
            server.server_close()
            worker.join(5)
            sessions.close()
            store.close_idle_connections()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--characters", type=int, action="append",
                        help="Streamed characters; repeat for a scaling series (default 75,000,000).")
    parser.add_argument("--delta-units", type=int, default=64,
                        help=f"Repetitions of the {len(UNIT)}-character unit per delta (default 64).")
    parser.add_argument("--mode", choices=("retained", "baseline"), default="retained")
    parser.add_argument("--rate", type=float, default=None,
                        help="Pace the stream at this many characters per second (default: as fast as possible).")
    parser.add_argument("--openers", type=int, default=4)
    parser.add_argument("--conversations", type=int, default=20)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--check", action="store_true",
                        help="Fail unless open p95 < 50 ms, growth is bounded and the stored output is identical.")
    arguments = parser.parse_args()
    revision = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True,
                              text=True).stdout.strip()
    runs = [measure(size, arguments.delta_units, arguments.mode, arguments.openers, arguments.conversations,
                    arguments.rate) for size in (arguments.characters or [75_000_000])]
    report = {"revision": revision, "python": platform.python_version(), "machine": platform.machine(),
              "runs": runs}
    text = json.dumps(report, indent=2)
    print(text)
    if arguments.output:
        arguments.output.parent.mkdir(parents=True, exist_ok=True)
        arguments.output.write_text(text + "\n")
    if arguments.check:
        failed = [run for run in runs if not (
            run["open_during_streaming"]["other"].get("p95_ms", 0) < 50
            and run["open_during_streaming"]["streaming"].get("p95_ms", 0) < 50
            and run["streaming_peak_growth_mib"] < 256
            and run["stored_output_identical"]
            and run["open_failures"] == 0
            and run["admission_timeouts"] == 0)]
        if failed:
            print(f"check failed for {len(failed)} run(s)", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
