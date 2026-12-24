"""Cost of the composite conversation open.

The work one open performs is counted and asserted exactly. Its latency is
asserted on the fastest request: scheduling and input/output delay on a shared
host only ever add time, so the fastest of many identical requests is the
estimate of what the code path itself costs.
"""
from __future__ import annotations

import collections
import http.client
import json
import os
import sqlite3
import statistics
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/agent-coord/scripts"))

from agent_coord import store as store_module
from agent_coord.history_window import RECENT_TURNS
import test_conversation_open as conversation_open

# SQL statements one warm open of the 100-turn conversation executes on the
# thread that serves it, in the steady state. The counts were 87 and 89 when
# this benchmark was introduced on 2026-11-25. Raise a ceiling only together
# with the change that needs the additional statements. 2026-12-14: +1 for the
# turn origins and silent completions of the shown turns (annotate_turn_origins).
# 2026-12-16: 81 and 75 after the composite open built one work_thread record,
# read the family relations from a stamped snapshot and recorded its entity-tag
# stamp as one combined statement (conversation_open_validator).
# 2026-12-24: one ceiling per writer state. An open that finds no write scope open
# in its process also reads the validator's stamp, ten statements; an open that
# finds one skips it. The 81 above was counted without a write scope and the 75
# with one, so the test failed whenever a background worker's timing differed.
# Counts are 81/85 and 71/75 on Python 3.12, and three higher on Python 3.13.
STATEMENT_CEILING = {
    "settled": {"resident": 85, "saved": 90},
    "writing": {"resident": 75, "saved": 80},
}
# The fastest request needs enough repetitions to include one the host did not delay.
TIMED_OPENS = 100
COUNTED_OPENS = 35


class ConversationOpenBenchmarkTests(conversation_open.ConversationOpenFixture):
    # Latency is measured here, so no other test worker may share the host.
    requires_exclusive_execution = True

    @contextmanager
    def settled_writer(self):
        """Another process holds the database lock, and this process has no write scope open.

        A background worker that writes on its own schedule would otherwise be admitted
        and wait for that lock with its scope open, for as long as five seconds. Every
        write of this process reserves the shared writer, so it is refused there.
        """
        writer = self.store._writer
        reserve = writer.reserve

        def refuse_new_scopes(*args, **options):
            if writer.owner == threading.get_ident():
                return reserve(*args, **options)
            raise sqlite3.OperationalError("database is locked")

        with patch.object(writer, "reserve", refuse_new_scopes):
            with writer.condition:
                self.assertTrue(
                    writer.condition.wait_for(lambda: writer.owner is None and not writer.queue, timeout=10),
                    f"A write scope stayed open: {writer.active_operation}",
                )
            with self.held_writer():
                yield

    def test_benchmark_100_turn_conversation_open_under_5ms_with_zero_write_scopes(self) -> None:
        thread_id = self.sessions.create({"name": "Hundred-turn benchmark"})["session"]["thread_id"]
        self.sessions.models("codex")
        large_output = "benchmark-line-" * 120
        turns = [
            {
                "id": f"turn-{index}",
                "status": "completed",
                "items": [
                    {
                        "id": f"user-{index}",
                        "type": "userMessage",
                        "content": [{"type": "text", "text": f"Investigate step {index}"}],
                    },
                    {
                        "id": f"cmd-{index}",
                        "type": "commandExecution",
                        "command": "pytest -q",
                        "status": "completed",
                        "aggregatedOutput": large_output,
                    },
                    {
                        "id": f"agent-{index}",
                        "type": "agentMessage",
                        "text": f"Completed analysis for step {index}.",
                    },
                ],
            }
            for index in range(100)
        ]
        self.sessions._remember_thread({"id": thread_id, "turns": turns, "status": {"type": "idle"}})
        self.assertTrue(self.sessions.persistence.flush(timeout=5, key=thread_id))
        for component in (self.server.app_control, self.sessions.inbox_wake, self.sessions.sidecars):
            component.close()

        path = f"/api/browser/conversations/{thread_id}/open"
        handler = self.server.RequestHandlerClass
        original_get = handler.do_GET
        original_conn = self.store._connection
        original_execute = store_module._StoreCursor.execute
        for mode in ("resident", "saved"):
            with self.subTest(mode=mode):
                if mode == "saved":
                    self.sessions.histories.pop(thread_id, None)
                    self.sessions.loaded.discard(thread_id)
                serving_threads: set[int] = set()
                write_scopes = 0
                statements = 0
                statement_texts: list[str] = []

                def tracked_get(request_handler):
                    # The server answers each request on a pooled worker thread, usually the same one.
                    serving_threads.add(threading.get_ident())
                    return original_get(request_handler)

                @contextmanager
                def tracked_connection():
                    nonlocal write_scopes
                    if (threading.get_ident() in serving_threads
                            and not getattr(self.store._connection_options, "reading", False)):
                        write_scopes += 1
                    with original_conn() as db:
                        yield db

                def counted_execute(cursor, sql, parameters=(), /):
                    nonlocal statements
                    # Other threads of the fixture read the same store on their own schedule.
                    if threading.get_ident() in serving_threads:
                        statements += 1
                        statement_texts.append(" ".join(str(sql).split())[:80])
                    return original_execute(cursor, sql, parameters)

                def count_opens() -> tuple[list[int], list[list[str]], int]:
                    """Statements and their texts per open, and how many opens skipped the stamp."""
                    nonlocal statements, statement_texts
                    counts, texts = [], []
                    skipped = self.sessions.open_validator.ineligible
                    with patch.object(store_module._StoreCursor, "execute", counted_execute):
                        for _ in range(COUNTED_OPENS):
                            statements = 0
                            statement_texts = []
                            conn.request("GET", path)
                            resp = conn.getresponse()
                            resp.read()
                            self.assertEqual(resp.status, 200)
                            counts.append(statements)
                            texts.append(statement_texts)
                    return counts, texts, self.sessions.open_validator.ineligible - skipped

                conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
                try:
                    with patch.object(handler, "do_GET", tracked_get), patch.object(
                        self.store, "_connection", tracked_connection
                    ):
                        # Warm the serving thread's SQLite connection and the window cache.
                        for _ in range(5):
                            conn.request("GET", path)
                            warm_resp = conn.getresponse()
                            warm_body = json.loads(warm_resp.read())
                            self.assertEqual(warm_resp.status, 200)
                        self.assertEqual(len(warm_body["thread"]["turns"]), RECENT_TURNS)
                        self.assertEqual(warm_body["thread"]["earlierTurns"], 100 - RECENT_TURNS)

                        durations_ms: list[float] = []
                        with patch.object(
                            self.sessions.rpc, "request", side_effect=AssertionError("Unexpected provider RPC")
                        ):
                            with self.settled_writer():
                                write_scopes = 0
                                for _ in range(TIMED_OPENS):
                                    started = time.perf_counter()
                                    conn.request("GET", path)
                                    resp = conn.getresponse()
                                    raw = resp.read()
                                    elapsed_ms = (time.perf_counter() - started) * 1000.0
                                    self.assertEqual(resp.status, 200)
                                    self.assertGreater(len(raw), 100)
                                    durations_ms.append(elapsed_ms)
                                # Counted separately, so that counting does not add to the measured latency.
                                counted = {"settled": count_opens()}
                            # A write scope of this process, held by this thread for the whole count.
                            with original_conn():
                                counted["writing"] = count_opens()
                finally:
                    conn.close()

                self.assertEqual(write_scopes, 0, "Expected 0 SQLite write scopes during /open")
                for state, (statements_per_open, texts_per_open, skipped) in counted.items():
                    ceiling = STATEMENT_CEILING[state][mode]
                    self.assertEqual(
                        skipped, 0 if state == "settled" else COUNTED_OPENS,
                        f"Opens that skipped the validator's stamp ({mode}, {state})",
                    )
                    # A request that the server hands to a new worker thread also opens that
                    # thread's connection. The steady state is the median, and nine opens in
                    # ten must stay within one statement of the ceiling.
                    steady = int(statistics.median(statements_per_open))
                    # Name the statements of the costliest open, so a count above the ceiling shows its cause.
                    costliest = collections.Counter(max(texts_per_open, key=len)).most_common(8)
                    self.assertLessEqual(
                        steady, ceiling,
                        f"One /open executed {steady} SQL statements ({mode}, {state}); the ceiling is {ceiling}; "
                        f"counts per open {sorted(statements_per_open)}; most repeated statements of the costliest open {costliest}",
                    )
                    self.assertLessEqual(
                        sorted(statements_per_open)[COUNTED_OPENS * 9 // 10], ceiling + 1,
                        f"Statements per /open ({mode}, {state}) vary beyond a cache refill: "
                        f"{sorted(set(statements_per_open))}",
                    )
                fastest_ms = min(durations_ms)
                budget_ms = 15.0 if os.environ.get("CI") else 5.0
                self.assertLess(
                    fastest_ms,
                    budget_ms,
                    f"Expected /open latency < {budget_ms} ms ({mode}); fastest of {TIMED_OPENS} was "
                    f"{fastest_ms:.3f} ms, median {statistics.median(durations_ms):.3f} ms",
                )
