#!/usr/bin/env python3
"""Measure what the Ribbon Field interface retains and repeats while agents work for hours.

Seeds synthetic conversations (attached screenshots, command output, file
changes and long answers) behind a real UI server backed by FakeCodex, then
drives the served interface in a headless browser through one scenario:

* ``foreground``: open every conversation in turn for several rounds while one
  conversation streams tool calls;
* ``hidden`` / ``unfocused``: open every conversation once, then leave the
  window occluded or unfocused while several agents run turns, and return;
* ``stream-hidden`` / ``stream-visible``: stream answer and tool deltas at a
  fixed rate into the open conversation for several rounds.

Each sample records the web-content processes' physical footprint (the metric
that matters under memory pressure; resident size falls as pages compress),
retained conversation copies and rendered transcripts with their images, the
open conversation's size, timeline render calls, reads per route, and, in
Chromium, the JavaScript heap and DOM node counts after garbage collection.
A defect that retains memory shows as growth across rounds after every
conversation has been opened once; a bounded interface levels off.

    uv run --python /Users/walle/.pyenv/versions/3.12.7/bin/python3 \
      --with playwright==1.57.0 python scripts/measure_interface_memory.py \
      --engine webkit --scenario stream-hidden --output build/interface-memory.json

All content is synthetic; nothing is read from the live database.
"""
from __future__ import annotations

import argparse
import json
import os
import struct
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "plugins/agent-coord/scripts"))
sys.path.insert(0, str(ROOT / "tests"))

from agent_coord.codex_app_server import BrowserSessions  # noqa: E402
from agent_coord.store import CoordinationStore  # noqa: E402
from agent_coord.ui import make_ui_server  # noqa: E402
from test_codex_app_server import FakeCodex  # noqa: E402


def png(width: int, height: int, seed: int) -> bytes:
    """A gradient PNG: small to store, full size once decoded (width*height*4 bytes)."""
    rows = bytearray()
    for y in range(height):
        rows.append(0)
        value = (y * 255 // max(1, height - 1) + seed * 37) & 0xFF
        rows.extend(bytes((value, (value + seed) & 0xFF, (255 - value) & 0xFF)) * width)

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(bytes(rows), 9)) + chunk(b"IEND", b"")


def data_url(data: bytes) -> str:
    import base64
    return "data:image/png;base64," + base64.b64encode(data).decode()


def synthetic_turns(index: int, turns: int, images_per_turn: int, image_every: int, image_url: list[str]) -> list[dict]:
    result = []
    for n in range(turns):
        content = [{"type": "text", "text": f"Request {n} for conversation {index}: inspect the layout and report."}]
        if images_per_turn and n % image_every == 0:
            content += [{"type": "image", "url": image_url[(index + n + k) % len(image_url)]} for k in range(images_per_turn)]
        items = [
            {"id": f"user-{n}", "type": "userMessage", "content": content},
            {"id": f"reason-{n}", "type": "reasoning", "summary": [f"Considering step {n}. " * 20]},
            {"id": f"exec-{n}", "type": "commandExecution", "command": f"rg -n pattern-{n} src",
             "aggregatedOutput": f"src/module_{n}.py:{n}: matched line with some context\n" * 120,
             "exitCode": 0, "status": "completed"},
            {"id": f"patch-{n}", "type": "fileChange", "status": "completed", "changes": [
                {"path": f"src/module_{n}.py", "kind": {"type": "update"},
                 "diff": "".join(f"-old line {k}\n+new line {k}\n" for k in range(60))}]},
            {"id": f"answer-{n}", "type": "agentMessage",
             "text": (f"## Result {n}\n\n" + f"Paragraph with `code` and **emphasis** number {n}. " * 30 + "\n\n") * 3},
        ]
        result.append({"id": f"turn-{n}", "status": "completed", "items": items})
    return result


def web_content_rss(engine: str) -> int | None:
    """Resident bytes of the engine's page processes among this process's descendants."""
    output = subprocess.run(["ps", "-axo", "pid=,ppid=,rss=,args="], capture_output=True, text=True).stdout
    rows = []
    for line in output.splitlines():
        parts = line.split(None, 3)
        if len(parts) == 4:
            rows.append((int(parts[0]), int(parts[1]), int(parts[2]), parts[3]))
    descendants, frontier = set(), {os.getpid()}
    while frontier:
        children = {pid for pid, ppid, _, _ in rows if ppid in frontier and pid not in descendants}
        descendants |= children
        frontier = children
    if engine == "chromium":
        total = sum(rss * 1024 for pid, _, rss, args in rows if pid in descendants and "--type=renderer" in args)
    else:
        # Playwright's WebKit page processes are XPC services launched outside this process tree.
        total = sum(rss * 1024 for _, _, rss, args in rows if "ms-playwright/webkit" in args and "WebContent" in args)
    return total or None


def web_content_footprint(engine: str) -> int | None:
    """Physical footprint (resident plus compressed) of the engine's page processes."""
    output = subprocess.run(["ps", "-axo", "pid=,ppid=,args="], capture_output=True, text=True).stdout
    own, rows = os.getpid(), []
    for line in output.splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3:
            rows.append((int(parts[0]), int(parts[1]), parts[2]))
    descendants, frontier = set(), {own}
    while frontier:
        children = {pid for pid, ppid, _ in rows if ppid in frontier and pid not in descendants}
        descendants |= children
        frontier = children
    if engine == "chromium":
        pids = [pid for pid, _, args in rows if pid in descendants and "--type=renderer" in args]
    else:
        pids = [pid for pid, _, args in rows if "ms-playwright/webkit" in args and "WebContent" in args]
    if not pids:
        return None
    command = ["top", "-l", "1", "-stats", "pid,mem"] + [part for pid in pids for part in ("-pid", str(pid))]
    total = 0
    for line in subprocess.run(command, capture_output=True, text=True).stdout.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].isdigit() and int(parts[0]) in pids:
            value, unit = parts[1].rstrip("+-"), 1
            for suffix, scale in (("K", 2**10), ("M", 2**20), ("G", 2**30), ("B", 1)):
                if value.endswith(suffix):
                    value, unit = value[:-1], scale
            total += int(float(value) * unit)
    return total


# Emulates an occluded (hidden) or merely unfocused window. WebKit suspends
# animation frames of a hidden page and delivers them when it is shown again.
VISIBILITY_SCRIPT = r"""(() => {
  const control = globalThis.__visibility = {hidden: false, unfocused: false, frames: []};
  Object.defineProperty(Document.prototype, 'hidden', {configurable: true, get() { return control.hidden; }});
  Object.defineProperty(Document.prototype, 'visibilityState', {configurable: true,
    get() { return control.hidden ? 'hidden' : 'visible'; }});
  const hasFocus = Document.prototype.hasFocus;
  Document.prototype.hasFocus = function () { return control.hidden || control.unfocused ? false : hasFocus.call(this); };
  const frame = window.requestAnimationFrame.bind(window);
  window.requestAnimationFrame = callback => {
    if (!control.hidden) return frame(callback);
    control.frames.push(callback);
    return 1e9 + control.frames.length;
  };
  const timers = globalThis.__timers = {pending: 0, created: 0};
  const setTimeoutOriginal = window.setTimeout.bind(window), clearTimeoutOriginal = window.clearTimeout.bind(window);
  const live = new Set();
  window.setTimeout = (callback, delay, ...rest) => {
    timers.created++;
    const id = setTimeoutOriginal((...args) => { live.delete(id); timers.pending = live.size;
      return typeof callback === 'function' ? callback(...args) : undefined; }, delay, ...rest);
    live.add(id); timers.pending = live.size;
    return id;
  };
  window.clearTimeout = id => { live.delete(id); timers.pending = live.size; return clearTimeoutOriginal(id); };
  const reads = globalThis.__reads = {};
  const fetchOriginal = window.fetch.bind(window);
  window.fetch = async (input, init) => {
    const url = String(input?.url || input);
    const route = url.replace(/^https?:\/\/[^/]+/, '').replace(/\?.*$/, '')
      .replace(/\/(conversations|sessions|threads)\/[^/]+/, '/$1/ID').replace(/\/turns\/[^/]+/, '/turns/ID');
    const key = (init?.method || 'GET') + ' ' + route;
    const response = await fetchOriginal(input, init);
    const entry = reads[key] ||= {count: 0, bytes: 0};
    entry.count++;
    entry.bytes += Number(response.headers.get('content-length') || 0);
    return response;
  };
  control.show = () => {
    control.hidden = false; control.unfocused = false;
    document.dispatchEvent(new Event('visibilitychange'));
    window.dispatchEvent(new Event('focus'));
    const frames = control.frames.splice(0);
    for (const callback of frames) frame(callback);
    return frames.length;
  };
  control.hide = hidden => {
    control.hidden = hidden; control.unfocused = true;
    window.dispatchEvent(new Event('blur'));
    if (hidden) document.dispatchEvent(new Event('visibilitychange'));
  };
})();"""


PAGE_PROBE = """() => {
  const cache = typeof state !== 'undefined' ? state.conversations : null;
  let retainedNodes = 0, details = 0, detailBytes = 0, images = 0;
  for (const entry of cache?.values() || []) {
    if (entry.detail) details++;
    for (const item of entry.nodes || []) {
      retainedNodes += 1 + (item.querySelectorAll ? item.querySelectorAll('*').length : 0);
      images += item.querySelectorAll ? item.querySelectorAll('img').length : 0;
    }
  }
  for (const entry of cache?.values() || []) {
    if (entry.detail && entry !== cache.get(state.selected)) {
      try { detailBytes += JSON.stringify(entry.detail).length; } catch {}
    }
  }
  const revalidations = state.openRevalidations;
  let revalidationText = 0;
  for (const held of revalidations?.values() || []) revalidationText += held.text?.length || 0;
  return {
    cachedConversations: cache?.size || 0, cachedDetails: details, retainedDetachedNodes: retainedNodes,
    retainedDetachedImages: images, cachedDetailCharacters: detailBytes,
    revalidations: revalidations?.size || 0, revalidationCharacters: revalidationText,
    documentNodes: document.getElementsByTagName('*').length,
    documentImages: document.images.length,
    selectedTurns: state.detail?.thread?.turns?.length || 0,
    selectedItems: (state.detail?.thread?.turns || []).reduce((sum, turn) => sum + (turn.items?.length || 0), 0),
    selectedDetailCharacters: (() => { try { return JSON.stringify(state.detail || null).length; } catch { return -1; } })(),
    selectedRequests: state.detail?.requests?.length || 0,
    pendingTimeouts: globalThis.__timers?.pending ?? null,
    createdTimeouts: globalThis.__timers?.created ?? null,
    suspendedFrames: globalThis.__visibility?.frames.length ?? null,
    timelineRenders: globalThis.__renders ?? null,
    reads: globalThis.__reads ?? null,
  };
}"""


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--engine", choices=["chromium", "webkit"], default="chromium")
    parser.add_argument("--scenario", choices=["foreground", "hidden", "unfocused", "stream-hidden", "stream-visible"], default="foreground",
                        help="foreground: reopen every conversation each round; hidden/unfocused: open every "
                             "conversation once, then leave the window occluded or unfocused while agents work")
    parser.add_argument("--conversations", type=int, default=24)
    parser.add_argument("--inventory", type=int, default=0, help="additional empty conversations in the thread list")
    parser.add_argument("--turns", type=int, default=24)
    parser.add_argument("--images-per-turn", type=int, default=2)
    parser.add_argument("--image-every", type=int, default=3, help="attach images to every Nth turn")
    parser.add_argument("--image-size", default="1600x1000")
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--stream-events", type=int, default=40, help="streamed tool calls per opened conversation")
    parser.add_argument("--agent-turns", type=int, default=20,
                        help="background scenarios: agent turns per round in the selected conversation")
    parser.add_argument("--active-agents", type=int, default=4,
                        help="background scenarios: other conversations that also run turns each round")
    parser.add_argument("--stream-seconds", type=float, default=60.0,
                        help="stream scenarios: seconds of sustained streaming per round")
    parser.add_argument("--delta-rate", type=float, default=20.0, help="stream scenarios: deltas per second")
    parser.add_argument("--output-lines", type=int, default=40, help="lines of output per streamed tool call")
    parser.add_argument("--settle", type=float, default=0.6, help="seconds to wait after each open")
    parser.add_argument("--output")
    args = parser.parse_args()
    from playwright.sync_api import sync_playwright

    width, height = (int(value) for value in args.image_size.split("x"))
    images = [data_url(png(width, height, seed)) for seed in range(6)]
    report = {"engine": args.engine, "scenario": args.scenario, "parameters": vars(args),
              "decoded_image_bytes": width * height * 4,
              "started_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "rounds": [], "errors": []}
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        store = CoordinationStore(root / "state.sqlite3")
        sessions = BrowserSessions(store, str(root), rpc_factory=FakeCodex)
        server = make_ui_server(store, host="127.0.0.1", port=0, cwd=str(root), browser_sessions=sessions)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        origin = f"http://127.0.0.1:{server.server_address[1]}/"
        try:
            threads = []
            for index in range(args.conversations):
                identity = sessions.create({"name": f"Synthetic conversation {index}"})["session"]["thread_id"]
                sessions._remember_thread({"id": identity, "status": {"type": "idle"},
                                           "turns": synthetic_turns(index, args.turns, args.images_per_turn,
                                                                    args.image_every, images)})
                threads.append(identity)
            for index in range(args.inventory):
                sessions.create({"name": f"Inventory conversation {index}"})
            assert sessions.persistence.flush(timeout=120)
            counter = [0]

            def tool_calls(thread_id: str, turn_id: str, count: int) -> None:
                params = {"threadId": thread_id, "turnId": turn_id}
                for _ in range(count):
                    n = counter[0] = counter[0] + 1
                    item = {"id": f"live-exec-{n}", "type": "commandExecution", "command": f"make check-{n}",
                            "aggregatedOutput": None, "status": "inProgress"}
                    sessions._event({"method": "item/started", "params": {**params, "item": item}})
                    sessions._event({"method": "item/commandExecution/outputDelta",
                                     "params": {**params, "itemId": item["id"], "delta": f"step {n} ok\n" * args.output_lines}})
                    sessions._event({"method": "item/completed", "params": {**params, "item": {
                        **item, "aggregatedOutput": f"step {n} ok\n" * args.output_lines, "exitCode": 0, "status": "completed"}}})
                    sessions._event({"method": "item/agentMessage/delta",
                                     "params": {**params, "itemId": f"live-answer-{turn_id}", "delta": f"Progress {n}. "}})

            def agent_turn(thread_id: str, calls: int) -> None:
                turn_id = sessions.send(thread_id, {"message": f"Continue with step {counter[0]}"})["turn"]["id"]
                tool_calls(thread_id, turn_id, calls)
                sessions._event({"method": "turn/completed", "params": {
                    "threadId": thread_id, "turn": {"id": turn_id, "status": "completed", "items": []}}})

            streaming = threads[0]
            foreground_turn = sessions.send(streaming, {"message": "Keep working"})["turn"]["id"] \
                if args.scenario == "foreground" else None

            with sync_playwright() as driver:
                browser = getattr(driver, args.engine).launch()
                context = browser.new_context(viewport={"width": 1440, "height": 900})
                context.add_init_script(VISIBILITY_SCRIPT)
                page = context.new_page()
                page.on("pageerror", lambda error: report["errors"].append(str(error)[:300]))
                cdp = context.new_cdp_session(page) if args.engine == "chromium" else None
                if cdp:
                    cdp.send("HeapProfiler.enable")
                page.goto(origin + "#" + threads[-1])
                page.wait_for_selector("#timeline article", timeout=60000)
                # Count complete timeline renders (a global function binding in the classic script).
                page.evaluate("""() => { globalThis.__renders = 0; const original = renderTimeline;
                  renderTimeline = function (...rest) { globalThis.__renders++; return original.apply(this, rest); }; }""")

                def measure(label: str, **extra) -> dict:
                    sample = {"label": label, **extra}
                    if cdp:
                        cdp.send("HeapProfiler.collectGarbage")
                        cdp.send("HeapProfiler.collectGarbage")
                        usage = cdp.send("Runtime.getHeapUsage")
                        sample["js_heap_used_mib"] = round(usage["usedSize"] / 2**20, 1)
                        counters = cdp.send("Memory.getDOMCounters")
                        sample["dom_nodes"] = counters["nodes"]
                        sample["js_event_listeners"] = counters["jsEventListeners"]
                    time.sleep(1.0)
                    rss = web_content_rss(args.engine)
                    sample["web_content_rss_mib"] = round(rss / 2**20, 1) if rss is not None else None
                    footprint = web_content_footprint(args.engine)
                    sample["web_content_footprint_mib"] = round(footprint / 2**20, 1) if footprint else None
                    sample.update(page.evaluate(PAGE_PROBE))
                    report["rounds"].append(sample)
                    print(json.dumps(sample), flush=True)
                    return sample

                def open_conversation(position: int, identity: str) -> None:
                    page.evaluate("id => { location.hash = '#' + encodeURIComponent(id); }", identity)
                    try:
                        page.wait_for_function(
                            "id => state.selected === id && document.querySelectorAll('#timeline article').length > 0",
                            arg=identity, timeout=30000)
                    except Exception as exc:  # noqa: BLE001
                        report["errors"].append(f"open {position}: {str(exc)[:200]}")
                    # Scroll through the conversation so lazy images load, as a reader does.
                    page.evaluate("() => { const t = document.getElementById('timeline'); t.scrollTop = 0; }")
                    time.sleep(args.settle / 2)
                    page.evaluate("() => { const t = document.getElementById('timeline'); t.scrollTop = t.scrollHeight; }")
                    time.sleep(args.settle / 2)

                measure("first-open")
                if args.scenario == "foreground":
                    for round_index in range(args.rounds):
                        for position, identity in enumerate(threads):
                            open_conversation(position, identity)
                            if args.stream_events:
                                tool_calls(streaming, foreground_turn, args.stream_events)
                        measure(f"round-{round_index + 1}")
                elif args.scenario.startswith("stream-"):
                    for position, identity in enumerate(threads):
                        open_conversation(position, identity)
                    open_conversation(0, streaming)
                    measure("all-opened")
                    if args.scenario == "stream-hidden":
                        page.evaluate("() => globalThis.__visibility.hide(true)")
                    turn_id = sessions.send(streaming, {"message": "Stream continuously"})["turn"]["id"]
                    params = {"threadId": streaming, "turnId": turn_id}
                    renders_before = page.evaluate("() => globalThis.__timers.created")
                    for round_index in range(args.rounds):
                        started, sent = time.perf_counter(), 0
                        while time.perf_counter() - started < args.stream_seconds:
                            n = counter[0] = counter[0] + 1
                            if n % 10 == 0:
                                item = {"id": f"live-exec-{n}", "type": "commandExecution", "command": f"make check-{n}",
                                        "aggregatedOutput": None, "status": "inProgress"}
                                sessions._event({"method": "item/started", "params": {**params, "item": item}})
                                sessions._event({"method": "item/commandExecution/outputDelta", "params": {
                                    **params, "itemId": item["id"], "delta": f"step {n} ok\n" * args.output_lines}})
                                sessions._event({"method": "item/completed", "params": {**params, "item": {
                                    **item, "aggregatedOutput": f"step {n} ok\n" * args.output_lines,
                                    "exitCode": 0, "status": "completed"}}})
                            sessions._event({"method": "item/agentMessage/delta", "params": {
                                **params, "itemId": f"live-answer-{round_index}", "delta": f"Progress {n}. "}})
                            sent += 1
                            ahead = sent / args.delta_rate - (time.perf_counter() - started)
                            if ahead > 0:
                                time.sleep(ahead)
                        measure(f"{args.scenario}-round-{round_index + 1}", deltas=sent,
                                timers_created=page.evaluate("() => globalThis.__timers.created") - renders_before)
                    if args.scenario == "stream-hidden":
                        frames = page.evaluate("() => globalThis.__visibility.show()")
                        time.sleep(3.0)
                        measure("returned-to-foreground", resumed_frames=frames)
                else:
                    for position, identity in enumerate(threads):
                        open_conversation(position, identity)
                    open_conversation(0, streaming)
                    measure("all-opened")
                    page.evaluate("hidden => globalThis.__visibility.hide(hidden)", args.scenario == "hidden")
                    others = threads[1:1 + args.active_agents]
                    for round_index in range(args.rounds):
                        started = time.perf_counter()
                        for turn_index in range(args.agent_turns):
                            agent_turn(streaming, args.stream_events)
                            for other in others:
                                agent_turn(other, max(1, args.stream_events // 4))
                            time.sleep(0.05)
                        time.sleep(1.0)
                        measure(f"{args.scenario}-round-{round_index + 1}",
                                agent_turns=(round_index + 1) * args.agent_turns * (1 + len(others)),
                                traffic_seconds=round(time.perf_counter() - started, 1))
                    started = time.perf_counter()
                    frames = page.evaluate("() => globalThis.__visibility.show()")
                    page.wait_for_function("() => !state.detailRefreshing && !state.conversations.get(state.selected)?.pending",
                                           timeout=60000)
                    time.sleep(2.0)
                    measure("returned-to-foreground", resumed_frames=frames,
                            catch_up_seconds=round(time.perf_counter() - started - 2.0, 2))
                browser.close()
        finally:
            server.shutdown()
            server.server_close()
            worker.join(5)
            sessions.close()
            store.close_idle_connections()
    report["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    report["errors"] = report["errors"][:20]
    text = json.dumps(report, indent=2)
    if args.output:
        Path(args.output).parent.mkdir(parents=True, exist_ok=True)
        Path(args.output).write_text(text + "\n")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
