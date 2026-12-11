"""Replay the common application contract for each supported native protocol."""
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import unittest
from urllib.parse import urlparse
from unittest.mock import Mock, patch

from provider_contract_replay import NativeReplay, sessions_for
from agent_coord import provider_limits
from agent_coord.app_control import AppControlWorker
from agent_coord.ui import _handler
from agent_coord.store import CoordinationError, CoordinationStore

DISPLAY = json.loads((Path(__file__).parent / "fixtures/provider_contract/displays.json").read_text())
SCENARIOS = (
    "catalog", "settings", "startup", "normal_output", "pre_submission_block", "native_failure",
    "inventory", "history_replay", "manual_compaction", "automatic_compaction", "permission_mode",
    "approval", "question", "steering", "queued_input", "interrupt", "limits", "limits_failure",
    "accounting", "missing_counters", "model_period", "fork_usage", "economics", "durability",
    "handover", "client_display",
)


class ProviderContract(unittest.TestCase):
    def initialize(self, provider):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.now = 1797000000.
        env = {"HOME": str(self.root), "KIMI_CODE_HOME": str(self.root / "kimi"),
               "CODEX_HOME": str(self.root / "codex"), "CLAUDE_CONFIG_DIR": str(self.root / "claude")}
        for guard in (patch.dict(os.environ, env),
                      patch("agent_coord.kimi_status.FLUSH_WAIT_SECONDS", 0),
                      patch("socket.create_connection", side_effect=AssertionError("Unexpected network connection")),
                      patch("agent_coord.provider_limits._http_json", side_effect=AssertionError("Unexpected HTTP request"))):
            guard.start()
            self.addCleanup(guard.stop)
        self.store = CoordinationStore(self.root / "coordination.sqlite3", clock=lambda: self.now)
        self.sessions = sessions_for(self.store, self.root)
        self.addCleanup(self.sessions.close)
        self.native = NativeReplay(self.sessions, provider, self.root)
        self.provider = provider
        self.display = DISPLAY[provider]

    def start(self):
        self.thread = self.native.create()
        return self.native.start()

    def history(self):
        self.sessions._await_persistence(self.thread)
        return self.store.transcripts.read_window(self.thread)["turns"]

    def receipt(self, operation, payload, service=None):
        worker = AppControlWorker(self.sessions, provider_limits=service)
        request = worker.control.request(operation, self.thread, payload)
        worker.process_once()
        response = worker.control.status(request["request_id"])
        self.assertEqual(response["status"], "completed", response)
        return response["result"]

    def catalog(self):
        with ThreadPoolExecutor(max_workers=3) as executor:
            rows = list(executor.map(self.sessions.models, [self.provider] * 3))
        self.assertTrue(rows[0])
        self.assertEqual(rows, [rows[0]] * 3)
        self.assertEqual(len({r["model"] for r in rows[0]}), len(rows[0]))
        self.assertEqual(self.sessions.list_work_threads(), [])
        self.assertEqual(self.sessions.models(self.provider), rows[0])

    def settings(self):
        model = self.sessions.models(self.provider)[0]["model"]
        self.thread = self.native.create(model=model)
        with self.assertRaises(CoordinationError):
            self.sessions._change_settings(self.thread, {"model": model, "effort": "unoffered"})
        self.assertEqual(self.sessions.read(self.thread)["session"]["model"], model)
        self.native.start()
        with self.assertRaises(CoordinationError):
            self.sessions._change_settings(self.thread, {"model": model})

    def startup(self):
        result = self.start()
        replay = self.sessions.submit(self.thread, {"message": "First request", "requestId": "first-input"})
        self.assertEqual(result["turn"]["id"], replay["turn"]["id"])
        self.assertEqual(len(self.history()), 1)
        record = self.store.get_session(self.thread)
        self.assertEqual((record["client"], record["cwd"]), (self.provider, str(self.root)))

    def normal_output(self):
        self.start()
        self.native.finish()
        turns = self.history()
        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0]["status"], "completed")
        self.assertEqual([i["text"] for i in turns[0]["items"] if i["type"] == "agentMessage"], ["Recorded reply"])
        disk = CoordinationStore(self.store.database_path)
        self.assertEqual(disk.transcripts.read_window(self.thread)["turns"], turns)

    def pre_submission_block(self):
        self.thread = self.native.create()
        rejected = Mock(side_effect=CoordinationError("Admission was denied before native submission"))
        with self.assertRaisesRegex(CoordinationError, "Admission was denied"):
            self.sessions.send(self.thread, {"message": "Do not execute"}, admission=rejected)
        rejected.assert_called_once_with()
        self.assertFalse(self.history())
        self.assertNotIn(self.thread, self.sessions.active)

        if self.provider == "kimi":
            self.native.start()
            records = [{"type": "turn.prompt", "turnId": 0, "promptId": "native-input"},
                {"type": "context.append_message", "message": {"role": "assistant",
                    "origin": {"kind": "hook_result", "event": "UserPromptSubmit", "blocked": True},
                    "content": [{"type": "text", "text": "python: can't open file '/retired/plugins/agent-coord/scripts/agent-coord-hook': [Errno 2] No such file or directory"}]}},
                {"type": "prompt.completed", "promptId": "native-input", "reason": "blocked"}]
            self.native.journal([{**row, "agentId": "main", "time": 10**15} for row in records])
            self.native.connection.future.set_result({"stopReason": "end_turn"})
            saved, = self.history()
            self.assertEqual(saved["status"], "failed")
            self.assertIn("hook executable is missing", saved["error"]["message"])
            self.assertNotIn("retired", json.dumps(saved["error"]))
            self.assertEqual(self.store.usage.summary(self.thread)["totals"], {})
            self.assertEqual(CoordinationStore(self.store.database_path).transcripts.read_window(self.thread)["turns"], [saved])

    def native_failure(self):
        self.start()
        self.native.finish(error=True)
        turns = self.history()
        self.assertEqual([(r["id"], r["status"]) for r in turns], [(self.native.turn, "failed")])

    def inventory(self):
        self.thread = self.native.create()
        for _ in range(2):
            rows = [r for r in self.sessions.list_work_threads() if r["client"] == self.provider]
            self.assertEqual([r["thread_id"] for r in rows], [self.thread])
            self.assertTrue(rows[0]["can_read_history"])
        self.assertEqual(self.history(), [])

    def history_replay(self):
        self.start()
        self.native.finish()
        for number in (2, 3):
            result = self.sessions.submit(self.thread, {"message": "Same message", "requestId": str(number)})
            self.native.turn = result["turn"]["id"]
            self.native.finish()
        first = self.sessions.read(self.thread)["thread"]["turns"]
        replay = self.sessions.read(self.thread)["thread"]["turns"]
        self.assertEqual(first, replay)
        self.assertEqual(len({turn["id"] for turn in replay}), 3)
        self.assertEqual([turn["status"] for turn in first], ["completed"] * 3)

    def manual_compaction(self):
        self.thread = self.native.create()
        with self.assertRaisesRegex(CoordinationError, "Send a message"):
            self.sessions.submit(self.thread, {"message": "/compact"})
        self.native.start()
        if self.provider in {"kimi", "antigravity"}:
            self.native.update(sessionUpdate="available_commands_update", availableCommands=[{"name": "help"}])
            with self.assertRaisesRegex(CoordinationError, "does not offer /compact"):
                self.sessions.submit(self.thread, {"message": "/compact"})
            self.native.update(sessionUpdate="available_commands_update", availableCommands=[{"name": "compact"}])
        queued = self.sessions.submit(self.thread, {"message": "/compact", "requestId": "compact-input"})
        self.assertTrue(queued["queued"])
        self.assertEqual(len(self.sessions.queue.list(self.thread)), 1)
        self.assertEqual(len(self.history()), 1)

    def automatic_compaction(self):
        self.start()
        if self.provider == "kimi":
            # Arm the submission cursor before a journal is created.
            self.native.journal([{"type": event, "agentId": "main", "source": "auto", "time": 10**15}
                for event in ("full_compaction.begin", "context.apply_compaction", "full_compaction.complete")])
        elif self.provider == "claude":
            self.native.connection.callback({"type": "system", "subtype": "compact_boundary", "uuid": "boundary",
                                          "compact_metadata": {"pre_tokens": 4000, "post_tokens": 500}})
        elif self.provider == "codex":
            item = {"id": "boundary", "type": "contextCompaction"}
            self.native.connection.threads[self.thread]["turns"][-1]["items"].append(item)
            self.native.connection.callback({"method": "item/completed", "params": {
                "threadId": self.thread, "turnId": self.native.turn, "item": item}})
        elif self.provider == "muse":
            self.native.event(self.thread, "item/completed", item={"kind": "compaction", "itemId": "boundary",
                "turnId": self.native.turn, "revision": 2, "status": "completed", "trigger": "automatic", "outcome": "compacted"})
        else:
            self.native.update(sessionUpdate="usage_update", used=1500, size=10000)
        self.native.finish()
        self.assertEqual(len(self.history()), 1)
        self.assertEqual(self.store.usage.summary(self.thread)["totals"], {})
        if self.provider != "antigravity":
            self.assertEqual(sum(i["type"] == "contextCompaction" for i in self.history()[0]["items"]), 1)

    def permission_mode(self):
        self.thread = self.native.create()
        record = self.sessions.read(self.thread)["session"]
        self.assertFalse(record["yolo"])
        with self.assertRaises(CoordinationError):
            self.sessions._change_settings(self.thread, {"permission_mode": "unadvertised"})
        self.assertEqual(record["permission_mode"], self.sessions.read(self.thread)["session"]["permission_mode"])

    def approval(self):
        self.start()
        pending = self.native.decision()
        with self.assertRaises(CoordinationError):
            self.sessions.answer(self.thread, pending["key"], {"decision": "unoffered"})
        self.sessions.answer(self.thread, pending["key"], {"decision": "decline"})
        with self.assertRaises(CoordinationError):
            self.sessions.answer(self.thread, pending["key"], {"decision": "accept"})
        self.assertEqual(self.sessions.pending_requests(self.thread), [])

    def question(self):
        self.start()
        pending = self.native.decision(question=True)
        with self.assertRaises(CoordinationError):
            self.sessions.answer(self.thread, pending["key"], {"answers": {}})
        values = {"kimi": {"q0": ["Flask"], "q1": ["Linux", "macOS"]}, "antigravity": {"interaction_1": ["first"]},
                  "claude": {"0": ["First"]}}.get(self.provider, {"choice": ["First"]})
        self.sessions.answer(self.thread, pending["key"], {"answers": {key: {"answers": v} for key, v in values.items()}})
        self.assertEqual(self.sessions.pending_requests(self.thread), [])

    def steering(self):
        self.start()
        body = {"message": "Amend the request", "expectedTurnId": self.native.turn}
        self.assertEqual(self.sessions.work_thread(self.thread)["can_steer"], self.display["can_steer"])
        with self.assertRaises(CoordinationError):
            self.sessions.send(self.thread, {**body, "expectedTurnId": "retired-turn"})
        if self.display["can_steer"]:
            with self.subTest(capability="offered", operation="steer"):
                self.assertEqual(self.sessions.send(self.thread, body)["turnId"], self.native.turn)
        else:
            with self.subTest(capability="unavailable", operation="steer"), self.assertRaises(CoordinationError):
                self.sessions.send(self.thread, body)
        self.assertEqual(self.sessions.active[self.thread], self.native.turn)

        if self.provider == "kimi":
            rpc = self.sessions.kimi
            rpc.capabilities[self.thread]["_meta"] = {"ribbon-field/conditional-steer": 1}
            reply = {"accepted": True, "promptRequestId": rpc.active_request_ids[self.thread]}
            native = self.native.connection
            request = {**body, "requestId": "active-amendment"}
            with self.subTest(capability="offered", operation="steer"), patch.object(native, "request", return_value=reply) as method:
                for _ in range(2):
                    self.sessions.submit(self.thread, request)
                method.assert_called_once()
                self.assertEqual(method.call_args.args[0], "_ribbon/steer")
            with patch.object(native, "request", return_value={**reply, "accepted": False}):
                with self.subTest(capability="declined", operation="steer"), self.assertRaisesRegex(CoordinationError, "declined"):
                    self.sessions.send(self.thread, {**body, "message": "Declined"})
            self.assertEqual(self.sessions.active[self.thread], self.native.turn)

    def queued_input(self):
        self.start()
        with patch.object(self.sessions.queue, "wake"):
            for number in (1, 2):
                self.sessions.submit(self.thread, {"message": "Queued " + str(number), "requestId": "q" + str(number)}, queued=True)
            rows = self.sessions.queue.list(self.thread)
            self.assertEqual([r["message"] for r in rows], ["Queued 1", "Queued 2"])
            self.sessions.queue.change(self.thread, {"action": "cancel", "id": rows[0]["id"]})
            self.native.finish()
            self.sessions.queue._dispatch(self.thread)
        self.assertEqual(self.sessions.queue.list(self.thread), [])
        self.assertNotEqual(self.sessions.active[self.thread], self.native.turn)

    def interrupt(self):
        self.start()
        self.sessions.interrupt(self.thread)
        if self.thread in self.sessions.active:
            if self.provider == "muse":
                self.native.event(self.thread, "turn/completed", turnId=self.native.turn, terminal="interrupted")
            elif self.provider == "claude":
                self.native.connection.callback({"type": "result", "subtype": "error_during_execution", "is_error": True})
        turn = self.history()[-1]
        self.assertEqual(turn["id"], self.native.turn)
        self.assertIn(turn["status"], {"interrupted", "failed"})

    def quota_service(self):
        parser = getattr(provider_limits, self.provider + "_windows")
        reader = Mock(return_value={"windows": parser(self.display["quota"]), "plan": "Fixture plan"})
        service = provider_limits.ProviderLimits(self.sessions, clock=lambda: self.now, collectors={self.provider: reader})
        return reader, service

    def limits(self):
        self.thread = self.native.create()
        reader, service = self.quota_service()
        for _ in range(2):
            result = self.receipt("provider-limits", {"client": self.provider}, service)["provider"]
            self.assertEqual((result["state"], result["windows"][0]["used_percent"], result["plan"]), ("ready", self.display["observed_percent"], "Fixture plan"))
        reader.assert_called_once_with()

    def limits_failure(self):
        self.thread = self.native.create()
        reader, service = self.quota_service()
        refresh = lambda: self.receipt("provider-limits", {"client": self.provider}, service)["provider"]
        prior = refresh()
        self.now += 121
        reader.side_effect = RuntimeError("private transport detail")
        stale = refresh()
        self.assertTrue(stale["stale"])
        self.assertNotIn("private transport detail", json.dumps(stale))
        self.assertEqual(stale["windows"], prior["windows"])
        reader.side_effect = provider_limits.QuotaError("Rate limit reached.", retry_after=240)
        self.now += 121
        throttled = refresh()
        self.assertEqual(throttled["next_refresh_at"], self.now + 240)
        self.assertEqual(throttled["observed_at"], prior["observed_at"])
        self.now += 240
        self.assertEqual(stale["observed_at"], prior["observed_at"])
        reader.side_effect = provider_limits.QuotaError("Sign in again.", state="sign_in_required")
        self.now += 121
        self.assertEqual(refresh()["windows"], [])

    def accounting(self):
        self.start()
        summary = self.native.consumption()
        self.assertEqual(summary["totals"].get("total_tokens"), self.display["request_tokens"])
        if self.display["request_tokens"] is None:
            with self.subTest(capability="unavailable", operation="request_token_counts"):
                self.assertEqual(summary["context"]["used_tokens"], 777)
        else:
            with self.subTest(capability="offered", operation="request_token_counts"):
                self.assertEqual(summary["totals"]["input_tokens"], 125)

    def missing_counters(self):
        self.start()
        summary = self.store.usage.summary(self.thread)
        self.assertFalse(summary["totals"])
        self.assertNotEqual(summary["status"], "available")

    def model_period(self):
        self.accounting()
        summary = self.store.usage.summary(self.thread)
        if self.provider == "kimi":
            row, = summary["accounting_periods"]
            self.assertEqual(row["requests"], 1)
            self.assertEqual(row["model"], "kimi-code/kimi-for-coding")
            self.assertIsNotNone(row["day"])
        else:
            self.assertTrue(summary["observed_at"] or summary["context"])

    def fork_usage(self):
        self.accounting()
        if self.thread in self.sessions.active:
            self.native.finish()
        source = self.sessions.work_thread(self.thread)
        if self.provider in {"muse", "antigravity", "kimi"}:
            self.assertFalse(source["can_fork"])
            with self.subTest(capability="unavailable", operation="fork"), self.assertRaises(CoordinationError):
                self.sessions.fork_work_thread(self.thread)
        else:
            with self.subTest(capability="offered", operation="fork"):
                self.assertTrue(source["can_fork"])
        self.assertEqual(self.store.usage.summary(self.thread)["totals"].get("total_tokens"), self.display["request_tokens"])

        if self.provider == "kimi":
            rpc = self.sessions.kimi
            rpc.capabilities[self.thread]["sessionCapabilities"]["fork"] = {}
            rpc._persist_session_state(self.thread)
            self.assertTrue(self.sessions.work_thread(self.thread)["can_fork"])
            connection = self.native.connection
            original = connection.request
            def fork(method, params, **options):
                if method == "session/fork":
                    self.assertEqual(params["sessionId"], self.native.native)
                    return {"sessionId": "forked-native"}
                return original(method, params, **options)
            with self.subTest(capability="offered", operation="fork"), patch.object(connection, "request", side_effect=fork):
                child = self.sessions.fork_work_thread(self.thread)
            self.assertNotEqual(child["thread_id"], self.thread)
            with self.store.reading(), self.store._connection() as db:
                self.assertEqual(db.execute("SELECT native_id FROM kimi_sessions WHERE thread_id=?",
                                           (child["thread_id"],)).fetchone()[0], "forked-native")
            self.assertTrue(self.sessions.kimi.supports_fork(self.thread))

    def economics(self):
        self.accounting()
        summary = self.store.usage.summary(self.thread)
        self.assertIsNone(summary.get("reported_charge"))
        if self.provider == "kimi":
            row, = summary["accounting_periods"]
            self.assertTrue(row["estimate_basis"]["substitute"])
            self.assertAlmostEqual(row["api_equivalent_usd"], (100*.95 + 7*4 + 20*.19 + 5*.95)/1000000)
            self.assertIsNone(row["reported_charge"])

    def durability(self):
        self.accounting()
        before = self.store.usage.summary(self.thread)
        reopened = CoordinationStore(self.store.database_path)
        self.assertEqual(reopened.usage.summary(self.thread), before)
        if self.provider == "kimi":
            for path in (self.root / "kimi/sessions").rglob("wire.jsonl"):
                path.unlink()
            self.assertEqual(reopened.usage.backfill(self.thread)["accounting_periods"], before["accounting_periods"])

    def handover(self):
        result = self.start()
        self.native.finish()
        successor = sessions_for(CoordinationStore(self.store.database_path), self.root)
        self.addCleanup(successor.close)
        retry = successor.submit(self.thread, {"message": "First request", "requestId": "first-input"})
        self.assertEqual(result["turn"]["id"], retry["turn"]["id"])
        self.assertEqual(len(self.history()), 1)
        self.assertNotIn(self.thread, successor.active)

    def client_display(self):
        self.thread = self.native.create()
        cli = self.receipt("models", {"client": self.provider})
        http = _handler(self.store, None, str(self.root), self.sessions)
        handler = object.__new__(http)
        handler._json = Mock()
        handler._browser_get(urlparse("/api/browser/models?client=" + self.provider))
        status, body = handler._json.call_args.args
        self.assertEqual(status, 200)
        self.assertEqual(cli["models"], body["data"])
        self.assertEqual(cli["models"], self.sessions.models(self.provider))
        display = self.sessions.read(self.thread)["work_thread"]
        row, = self.sessions.list_work_threads()
        self.assertEqual((row["client"], display["client"]), (self.provider, self.provider))
        self.assertEqual(display["can_steer"], self.display["can_steer"])


def replay(provider, scenario):
    def execute(self):
        self.initialize(provider)
        getattr(self, scenario)()
    return execute


for number, scenario in enumerate(SCENARIOS, start=1):
    for provider in DISPLAY:
        setattr(ProviderContract, f"test_{number:02d}_{scenario}_{provider}", replay(provider, scenario))
