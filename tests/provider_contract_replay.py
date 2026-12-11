"""In-process native peers for the five-provider contract."""

import copy
import json
from pathlib import Path

from test_antigravity import AntigravityRPC, AntigravityTests, FakeACP
from test_browser_providers import claude_factory
from test_codex_app_server import BrowserSessions, CodexRPC, FakeCodex
from test_kimi import FakeKimi, KimiRPC, KimiTests
from test_muse import FakeMuse, MuseRPC, MuseTests


class RecordedCodex(CodexRPC):
    def __init__(self, store, callback):
        super().__init__(store, callback)
        self.peer = FakeCodex(store, self._message)

    def start(self):
        self.ready = True

    def write(self, message):
        if "method" in message:
            result = self.peer.request(message["method"], message["params"])
            self._message({"id": message["id"], "result": result})
        else:
            self.peer.write(message)


class RecordedMuse(FakeMuse):
    def request(self, method, params, **options):
        result = super().request(method, params, **options)
        if method in {"turn/steer", "session/compact"}:
            result.update(commandId=params["commandId"], turnId=params.get("expectedTurnId", self.turn))
        return result


def sessions_for(store, root):
    return BrowserSessions(store, str(root), rpc_factory=RecordedCodex, claude_factory=claude_factory,
        antigravity_factory=lambda s, callback: AntigravityRPC(s, callback, connection_factory=FakeACP),
        kimi_factory=lambda s, callback: KimiRPC(s, callback, connection_factory=FakeKimi),
        muse_factory=lambda s, callback: MuseRPC(s, callback, connection_factory=RecordedMuse))


class NativeReplay:
    def __init__(self, sessions, provider, root):
        self.sessions, self.provider, self.root = sessions, provider, root

    def create(self, **values):
        self.thread = self.sessions.create({"client": self.provider, **values})["session"]["thread_id"]
        self.rpc = self.sessions._provider(self.provider)
        return self.thread

    def start(self):
        result = self.sessions.submit(self.thread, {"message": "First request", "requestId": "first-input"})
        self.turn = self.sessions.active[self.thread]
        self.connection = self.rpc.peer if self.provider == "codex" else self.rpc.connections[self.thread]
        self.native = getattr(self.rpc, "native", {}).get(self.thread, self.thread)
        return result

    def event(self, thread, method, **params):
        self.connection.callback({"method": method, "params": {"sessionId": self.native, **params}})

    def update(self, **update):
        self.event(self.thread, "session/update", update=update)

    def journal(self, records, *, agent="main", tail=b""):
        directory = self.root / "kimi/sessions/workspace" / self.native
        path = directory / "agents" / agent / "wire.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        state = directory / "state.json"
        if not state.exists():
            state.write_text(json.dumps({"version": 2, "id": self.native, "cwd": str(self.root)}))
        rows = [{"type": "metadata", "protocol_version": "1.5"}, *records]
        path.write_bytes(b"".join((json.dumps(row) + "\n").encode() for row in rows) + tail)
        return path

    def finish(self, *, error=False, text="Recorded reply", **fields):
        conn = self.connection
        if self.provider == "codex":
            turn = conn.threads[self.thread]["turns"][-1]
            item = {"type": "agentMessage", "id": self.turn + "-answer", "text": text}
            turn["items"].append(item)
            conn.callback({"method": "item/completed", "params": {"threadId": self.thread, "turnId": self.turn, "item": item}})
            turn["status"] = "failed" if error else "completed"
            if error:
                turn["error"] = {"message": "Provider request refused"}
            conn.callback({"method": "turn/completed", "params": {"threadId": self.thread, "turn": copy.deepcopy(turn)}})
        elif self.provider == "claude":
            conn.callback({"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}})
            conn.callback({"type": "result", "subtype": "error_during_execution" if error else "success",
                           "is_error": error, "result": text, "uuid": self.turn, **fields})
        elif self.provider == "muse":
            self.event(self.thread, "item/completed", item={"itemId": self.turn + "-answer", "turnId": self.turn,
                "kind": "agentMessage", "revision": 1, "status": "completed", "text": text})
            self.event(self.thread, "turn/completed", turnId=self.turn, terminal="failed" if error else "completed")
        else:
            self.update(sessionUpdate="agent_message_chunk", content={"type": "text", "text": text})
            conn.future.set_result({"stopReason": "refusal" if error else "end_turn"})
        self.sessions._await_persistence(self.thread)

    def decision(self, *, question=False):
        if self.provider == "kimi":
            return KimiTests.permission(self, self.thread, form=question)
        if self.provider == "antigravity":
            return AntigravityTests.permission(self, self.thread, question=question)
        if self.provider == "muse" and not question:
            return MuseTests.permission(self, self.thread)
        if self.provider == "muse":
            self.event(self.thread, "userInput/requested", userInputId="q", questions=[
                {"id": "choice", "header": "Selection", "question": "Which?", "options": [{"label": "First"}],
                 "selection": {"mode": "single"}}])
        elif self.provider == "claude":
            request = {"subtype": "can_use_tool", "tool_name": "Bash", "input": {"command": "pwd"}}
            if question:
                request.update(tool_name="AskUserQuestion", input={"questions": [
                    {"question": "Which?", "options": [{"label": "First"}]}]})
            self.connection.callback({"type": "control_request", "request_id": "request", "request": request})
        else:
            method = "item/tool/requestUserInput" if question else "item/commandExecution/requestApproval"
            self.connection.callback({"id": 42, "method": method, "params": {"threadId": self.thread,
                "command": "pwd", "questions": [{"id": "choice", "question": "Which?", "options": [{"label": "First"}]}]}})
        return self.sessions.pending_requests(self.thread)[0]

    def consumption(self, input_other=100, output=7, cached=20, writes=5):
        total_input = input_other + cached + writes
        total = total_input + output
        if self.provider == "kimi":
            self.journal([{"type": "usage.record", "agentId": "main", "model": "kimi-code/kimi-for-coding",
                "usageScope": "turn", "time": 1797000000000, "usage": {"inputOther": input_other, "output": output,
                    "inputCacheRead": cached, "inputCacheCreation": writes}}])
            self.sessions.store.usage.backfill(self.thread)
        elif self.provider == "codex":
            self.connection.callback({"method": "thread/tokenUsage/updated", "params": {"threadId": self.thread,
                "tokenUsage": {"total": {"inputTokens": total_input, "cachedInputTokens": cached,
                    "outputTokens": output, "totalTokens": total}}}})
        elif self.provider == "muse":
            self.event(self.thread, "session/tokenUsage", turnId=self.turn, viewCursor="usage-1",
                sourceRange={"first": "usage-1", "last": "usage-1"}, modelId="muse-wonder-1.0",
                promptTokens=total_input, totalTokens=total, usage={"inputTokens": total_input,
                    "outputTokens": output, "cacheReadTokens": cached, "cacheWriteTokens": writes})
        elif self.provider == "claude":
            self.finish(usage={"input_tokens": input_other, "output_tokens": output,
                "cache_read_input_tokens": cached, "cache_creation_input_tokens": writes}, session_id=self.thread)
        else:
            self.update(sessionUpdate="usage_update", used=777, size=2048)
        self.sessions._await_persistence(self.thread)
        return self.sessions.store.usage.summary(self.thread)
