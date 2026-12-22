"""Asks follow workspace roles: ownership, delivery and legacy attribution at action time.

An ask filed by a role's holder belongs to the role. Whoever holds it when the
ask is acted on owns it; a retired holder never does. Ordinary agents keep
their thread. Every fixture here is synthetic and isolated.
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "plugins/agent-coord/scripts"))

from agent_coord import asks, workspace_roles
from agent_coord import store as store_module
from agent_coord.cli import _parser
from agent_coord.cli import run as cli_run
from agent_coord.store import CoordinationError, CoordinationStore
from agent_coord.submission_receipts import SubmissionReceipts
from test_subagent_close import attach


class RoleOwnedAskTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.now = 1700000000.0
        self.store = CoordinationStore(self.root / "state.sqlite3", clock=lambda: self.now)
        for session in ("first", "second", "third", "worker", "outsider"):
            self.store.register(session_id=session, client="claude", cwd=str(self.root))
            self.store.threads.ensure(session)
        with self.store._connection() as db:
            db.execute("CREATE TABLE browser_sessions (thread_id TEXT PRIMARY KEY)")
            db.executemany("INSERT INTO browser_sessions VALUES (?)",
                           [(name,) for name in ("first", "second", "third", "worker", "outsider")])

    def tick(self, seconds=1.0):
        self.now += seconds

    def role(self, holder=None, name="Field lead"):
        role = workspace_roles.create_role(self.store, workspace=str(self.root), name=name, requester_kind="user")
        if holder:
            self.tick()
            self.appoint(role["role_id"], holder)
        self.tick()
        return role["role_id"]

    def appoint(self, role_id, holder):
        result = workspace_roles.appoint(self.store, role_id=role_id, holder=holder, requester_kind="user",
                                         workspace=str(self.root))
        self.tick()
        return result

    def ask(self, session, question="Which export format?", **kwargs):
        kwargs.setdefault("blocking", False)
        if not kwargs["blocking"]:
            kwargs.setdefault("context", "Default: CSV.")
        result = self.store.asks.create(session, question, **kwargs)
        self.tick()
        return result

    def retire(self, session):
        self.store.threads.update(session, attention="archived")

    def messages(self, recipient):
        with self.store.reading(), self.store._connection() as db:
            return [dict(row) for row in db.execute(
                "SELECT id, recipient_session_id, thread_id, classification, body FROM messages "
                "WHERE recipient_session_id = ? AND thread_id LIKE 'ask:%' ORDER BY id", (recipient,))]

    def ask_messages(self):
        with self.store.reading(), self.store._connection() as db:
            return [tuple(row) for row in db.execute(
                "SELECT recipient_session_id, thread_id FROM messages WHERE thread_id LIKE 'ask:%' ORDER BY id")]

    def legacy(self, ask_id):
        """The shape of an ask filed before role ownership existed."""
        with self.store._connection() as db:
            db.execute("UPDATE asks SET role_id = NULL WHERE id = ?", (ask_id,))

    def upgrade(self):
        with self.store._connection() as db:
            asks.initialize_schema(db)

    def cli(self, *argv):
        arguments = _parser().parse_args(["--db", str(self.root / "state.sqlite3"), *argv])
        return cli_run(arguments, store=self.store)

    # -- creation and transfer --------------------------------------------
    def test_a_holders_ask_belongs_to_its_role_and_passes_to_the_successor(self):
        role = self.role(holder="first")
        ask = self.ask("first")
        self.assertEqual((ask["session_id"], ask["role_id"], ask["role_name"], ask["owner_session_id"]),
                         ("first", role, "Field lead", "first"))
        self.appoint(role, "second")
        current = self.store.asks.get(ask["id"])
        # The asker stays on record; the owner is the live holder.
        self.assertEqual((current["session_id"], current["owner_session_id"]), ("first", "second"))
        self.assertEqual([item["id"] for item in self.store.asks.list(session_id="second")], [ask["id"]])
        self.assertEqual(self.store.asks.list(session_id="first"), [])
        with self.assertRaisesRegex(CoordinationError, "only its current holder"):
            self.store.asks.withdraw(ask["id"], "first")
        withdrawn = self.store.asks.withdraw(ask["id"], "second")
        self.assertEqual((withdrawn["status"], withdrawn["session_id"]), ("withdrawn", "first"))
        # Repeating the withdrawal is idempotent for the owner and still refused for anyone else.
        self.assertEqual(self.store.asks.withdraw(ask["id"], "second")["status"], "withdrawn")
        with self.assertRaisesRegex(CoordinationError, "only its current holder"):
            self.store.asks.withdraw(ask["id"], "first")

    def test_a_resolution_reaches_the_current_holder_and_never_the_retired_asker(self):
        role = self.role(holder="first")
        ask = self.ask("first", fields=[{"id": "count", "label": "Count", "type": "number"}])
        self.appoint(role, "second")
        self.retire("first")
        resolved = self.store.asks.resolve(ask["id"], "answered", values={"count": 0}, note="Zero is fine.")
        self.assertEqual(self.messages("first"), [])
        [message] = self.messages("second")
        self.assertEqual((message["id"], message["thread_id"], message["classification"]),
                         (resolved["answer_message_id"], f"ask:{ask['id']}:second", "action_required"))
        self.assertIn("belongs to role 'Field lead', which you hold now", message["body"])
        self.assertIn('Values: {"count": 0}', message["body"])
        self.assertTrue(message["body"].rstrip().endswith('Values: {"count": 0}'))
        self.assertEqual((resolved["status"], resolved["values"], resolved["note"]), ("resolved", {"count": 0}, "Zero is fine."))

    def test_an_ordinary_agent_keeps_its_ask_even_when_it_reports_to_a_holder(self):
        role = self.role(holder="first")
        attach(self.store, "first", "worker")
        ask = self.ask("worker")
        self.assertEqual((ask["role_id"], ask["owner_session_id"]), (None, "worker"))
        self.appoint(role, "second")
        for holder in ("first", "second"):
            with self.assertRaisesRegex(CoordinationError, f"Ask {ask['id']} is not yours"):
                self.store.asks.withdraw(ask["id"], holder)
        self.store.asks.resolve(ask["id"], "dismissed")
        self.assertEqual(self.ask_messages(), [("worker", f"ask:{ask['id']}")])

    def test_supersede_request_id_and_title_follow_the_role(self):
        role = self.role(holder="first")
        original = self.ask("first", request_id="export-format")
        self.appoint(role, "second")
        # The successor's retry of the role's open need returns it rather than filing a duplicate.
        again = self.ask("second", request_id="export-format")
        self.assertEqual((again["id"], again["existing"]), (original["id"], True))
        same = self.ask("second", "which export format")
        self.assertEqual((same["id"], same["existing"]), (original["id"], True))
        with self.assertRaisesRegex(CoordinationError, "only its current holder"):
            self.ask("first", "Which format now?", supersedes=original["id"])
        replacement = self.ask("second", "Which format now?", supersedes=original["id"])
        self.assertEqual((replacement["session_id"], replacement["role_id"], replacement["supersedes"]),
                         ("second", role, original["id"]))
        self.assertEqual(self.store.asks.get(original["id"])["status"], "withdrawn")
        # A closed need does not capture the key: the role files a new ask.
        self.store.asks.withdraw(replacement["id"], "second")
        self.store.asks.withdraw(self.ask("second", "Fresh need", request_id="reused")["id"], "second")
        self.appoint(role, "third")
        fresh = self.ask("third", "Another need", request_id="reused")
        self.assertNotIn("existing", fresh)

    def test_wait_belongs_to_the_owner_and_records_its_own_delivery(self):
        role = self.role(holder="first")
        ask = self.ask("first", blocking=True)
        self.appoint(role, "second")
        with self.assertRaisesRegex(CoordinationError, "only its current holder"):
            self.store.asks.wait(ask["id"], "first", timeout_seconds=1, sleep=self.tick)
        self.store.asks.resolve(ask["id"], "answered", answer="JSON")
        result = self.store.asks.wait(ask["id"], "second", timeout_seconds=1, sleep=self.tick)
        self.assertFalse(result["timed_out"])
        self.assertEqual(self.store.inbox("second"), [])  # The waited resolution counts as delivered.

    # -- attention and display -------------------------------------------
    def test_attention_and_display_follow_the_owner(self):
        role = self.role(holder="first")
        ask = self.ask("first", blocking=True)
        self.appoint(role, "second")
        self.retire("first")
        with self.store.reading(), self.store._connection() as db:
            self.assertEqual(set(self.store.asks.open_blocking(db)), {"second"})
            self.assertEqual(self.store.asks.open_blocking(db, ["first"]), {})
        shown = self.store.asks.show(ask["id"])
        self.assertEqual((shown["owner_session_id"], shown["thread_closed"], shown["stale"]), ("second", False, False))
        self.assertEqual([item["id"] for item in self.store.asks.overview(session_id="second")], [ask["id"]])
        self.assertEqual(self.store.asks.overview(session_id="first"), [])

    def test_a_retired_holder_owns_none_of_its_roles_asks_before_succession_runs(self):
        role = self.role(holder="first")
        ask = self.ask("first")
        self.retire("first")
        self.assertEqual(workspace_roles.list_roles(self.store, workspace=str(self.root))["data"][0]["holder_session_id"], "first")
        self.assertEqual(self.store.asks.overview(session_id="first"), [])
        self.assertEqual(self.store.asks.list(session_id="first"), [])
        self.assertIsNone(self.store.asks.show(ask["id"])["owner_session_id"])
        with self.assertRaisesRegex(CoordinationError, "which has no holder"):
            self.store.asks.withdraw(ask["id"], "first")
        self.assertEqual(role, self.store.asks.get(ask["id"])["role_id"])

    def test_reading_a_sessions_asks_adds_no_catalog_or_role_statements(self):
        # Opening a conversation reads its asks; the role condition is part of that one query.
        self.role(holder="first")
        ask = self.ask("second")
        for _ in range(2):
            self.store.asks.overview(session_id="second")
        executed = []
        original = store_module._StoreCursor.execute

        def counted(cursor, sql, parameters=(), /):
            executed.append(" ".join(sql.split()))
            return original(cursor, sql, parameters)

        with patch.object(store_module._StoreCursor, "execute", counted):
            items = self.store.asks.overview(session_id="second")
        self.assertEqual([item["id"] for item in items], [ask["id"]])
        self.assertEqual([sql for sql in executed if "sqlite_master" in sql or "pragma" in sql.lower()], [])
        self.assertEqual(len([sql for sql in executed if "FROM asks" in sql or "workspace_roles" in sql]), 1)

    # -- vacancy and reappointment ----------------------------------------
    def test_a_vacant_roles_resolution_is_held_and_reaches_the_next_holder_once(self):
        role = self.role(holder="first")
        ask = self.ask("first", blocking=True)
        self.retire("first")
        # Before succession runs the retired holder still names the role; it owns nothing.
        shown = self.store.asks.show(ask["id"])
        self.assertEqual((shown["owner_session_id"], shown["stale_reason"], shown["thread_title"]),
                         (None, "role_vacant", "Field lead"))
        with self.store.reading(), self.store._connection() as db:
            self.assertEqual(self.store.asks.open_blocking(db), {})
        with self.assertRaisesRegex(CoordinationError, "which has no holder"):
            self.store.asks.withdraw(ask["id"], "first")
        resolved = self.store.asks.resolve(ask["id"], "dismissed", note="Old retro.")
        self.assertIsNone(resolved["answer_message_id"])
        self.assertEqual(self.ask_messages(), [])
        workspace_roles.process(self.store, str(self.root))
        self.assertEqual(self.ask_messages(), [])
        self.appoint(role, "second")
        self.assertEqual(self.ask_messages(), [("second", f"ask:{ask['id']}:second")])
        body = self.messages("second")[0]["body"]
        self.assertIn("The user resolved it while the role had no holder.", body)
        self.assertIn("dismissed", body)
        self.assertIn("Note: Old retro.", body)
        # Neither another pass nor another appointment repeats the delivery.
        workspace_roles.process(self.store, str(self.root))
        self.appoint(role, "third")
        self.assertEqual(len(self.ask_messages()), 1)
        self.assertEqual(self.store.asks.get(ask["id"])["answer_message_id"], self.messages("second")[0]["id"])

    def test_a_holder_reopened_before_succession_receives_its_held_resolution(self):
        role = self.role(holder="first")
        ask = self.ask("first")
        self.retire("first")
        self.store.asks.resolve(ask["id"], "answered", answer="JSON")
        self.store.threads.update("first", attention="now")
        self.assertEqual(workspace_roles.process(self.store, str(self.root)), 1)
        self.assertEqual(self.ask_messages(), [("first", f"ask:{ask['id']}")])
        self.assertEqual(workspace_roles.process(self.store, str(self.root)), 0)
        self.assertEqual(self.store.asks.get(ask["id"])["role_id"], role)

    def test_reopening_a_dismissed_role_ask_notes_only_a_live_holder(self):
        role = self.role(holder="first")
        ask = self.ask("first")
        self.store.asks.resolve(ask["id"], "dismissed")
        workspace_roles.appoint(self.store, role_id=role, holder=None, requester_kind="user", workspace=str(self.root))
        reopened = self.store.asks.reopen(ask["id"])
        self.assertEqual((reopened["status"], reopened["owner_session_id"]), ("open", None))
        self.assertEqual(self.ask_messages(), [("first", f"ask:{ask['id']}")])  # Only the earlier dismissal.
        self.store.asks.resolve(ask["id"], "dismissed")
        self.appoint(role, "second")
        self.store.asks.reopen(ask["id"])
        self.assertEqual(self.ask_messages()[-2:], [("second", f"ask:{ask['id']}:second")] * 2)

    def test_an_empty_role_owns_nothing_and_a_role_with_open_asks_is_not_deleted(self):
        empty = self.role(name="Unfilled")
        self.assertEqual(workspace_roles.delete_role(self.store, role_id=empty, workspace=str(self.root))["deleted"], True)
        role = self.role(holder="first")
        ask = self.ask("first")
        workspace_roles.appoint(self.store, role_id=role, holder=None, requester_kind="user", workspace=str(self.root))
        with self.assertRaisesRegex(CoordinationError, "1 open ask"):
            workspace_roles.delete_role(self.store, role_id=role, workspace=str(self.root))
        self.store.asks.resolve(ask["id"], "dismissed")
        workspace_roles.delete_role(self.store, role_id=role, workspace=str(self.root))
        record = self.store.asks.get(ask["id"])
        # History stays; a deleted role owns nothing, and its ask cannot return to the queue.
        self.assertEqual((record["status"], record["role_id"], record["owner_session_id"]), ("resolved", role, None))
        with self.assertRaisesRegex(CoordinationError, "no longer exists"):
            self.store.asks.reopen(ask["id"])

    # -- races ------------------------------------------------------------
    def test_authority_is_checked_when_the_action_commits(self):
        role = self.role(holder="first")
        ask = self.ask("first")
        seen = self.store.asks.get(ask["id"])
        self.assertEqual(seen["owner_session_id"], "first")
        # The role changes hands between the caller's read and its write.
        self.appoint(role, "second")
        with self.assertRaisesRegex(CoordinationError, "only its current holder"):
            self.store.asks.withdraw(ask["id"], "first")
        # A resolution begun before the transfer is delivered to the holder at commit.
        original = asks.AskStore.get

        def transfer_after_read(store, ask_id):
            result = original(store, ask_id)
            workspace_roles.appoint(self.store, role_id=role, holder="third", requester_kind="user",
                                    workspace=str(self.root))
            return result
        asks.AskStore.get = transfer_after_read
        try:
            self.store.asks.resolve(ask["id"], "answered", answer="JSON")
        finally:
            asks.AskStore.get = original
        self.assertEqual(self.ask_messages(), [("third", f"ask:{ask['id']}:third")])

    # -- legacy asks ---------------------------------------------------------
    def test_an_open_ask_from_a_retired_holders_tenure_is_attributed_to_the_role(self):
        role = self.role(holder="first")
        ask = self.ask("first")
        self.legacy(ask["id"])
        self.appoint(role, "second")
        self.retire("first")
        # Before the upgrade the successor cannot act on it.
        with self.assertRaisesRegex(CoordinationError, "is not yours"):
            self.store.asks.withdraw(ask["id"], "second")
        self.upgrade()
        current = self.store.asks.show(ask["id"])
        self.assertEqual((current["session_id"], current["role_id"], current["owner_session_id"]), ("first", role, "second"))
        withdrawn = self.cli("ask", "--from-session", "second", "--withdraw", str(ask["id"]))
        self.assertEqual((withdrawn["status"], withdrawn["session_id"]), ("withdrawn", "first"))
        self.assertEqual(self.ask_messages(), [])

    def test_attribution_needs_the_tenure_and_a_continuous_history(self):
        self.ask("first", "Filed before the appointment")
        before = self.store.asks.list(session_id="first")[0]
        role = self.role(holder="first")
        during = self.ask("first", "Filed during the tenure")
        self.appoint(role, "second")
        after = self.ask("first", "Filed after the handoff")
        for item in (before, during, after):
            self.legacy(item["id"])
        self.upgrade()
        owners = {item["id"]: item["role_id"] for item in self.store.asks.list(status="all")}
        self.assertEqual(owners, {before["id"]: None, during["id"]: role, after["id"]: None})
        # A gap in the record is ambiguous: nothing is attributed.
        other = self.role(holder="third", name="Night lead")
        filed = self.ask("third", "Filed in a broken record")
        self.appoint(other, "outsider")
        self.legacy(filed["id"])
        with self.store._connection() as db:
            db.execute("DELETE FROM workspace_role_appointments WHERE role_id = ? AND to_session_id = 'third'", (other,))
        self.upgrade()
        self.assertIsNone(self.store.asks.get(filed["id"])["role_id"])

    def test_workspace_boundaries_are_kept(self):
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        role = self.role(holder="first")
        with self.store._connection() as db:
            db.execute("UPDATE sessions SET cwd = ? WHERE session_id = 'first'", (outside.name,))
        # A holder working outside its role's workspace files ordinary asks.
        ask = self.ask("first")
        self.assertIsNone(ask["role_id"])
        with self.store._connection() as db:
            db.execute("UPDATE sessions SET cwd = ? WHERE session_id = 'first'", (str(self.root),))
        held = self.ask("first", "Inside the workspace")
        self.retire("first")
        self.store.asks.resolve(held["id"], "answered", answer="Yes")
        workspace_roles.process(self.store, outside.name)  # Another workspace's pass does not deliver it.
        self.assertEqual(self.ask_messages(), [])
        workspace_roles.process(self.store, str(self.root))
        self.appoint(role, "second")
        self.assertEqual(self.ask_messages(), [("second", f"ask:{held['id']}:second")])

    def test_show_and_list_are_read_only_role_views(self):
        role = self.role(holder="first")
        ask = self.ask("first")
        self.appoint(role, "second")
        shown = self.cli("ask", "--show", str(ask["id"]))
        self.assertEqual((shown["role_id"], shown["role_name"], shown["owner_session_id"]), (role, "Field lead", "second"))
        listed = self.cli("ask", "--from-session", "second", "--list")
        self.assertEqual([item["id"] for item in listed], [ask["id"]])
        with self.assertRaisesRegex(CoordinationError, "only its current holder"):
            self.cli("ask", "--from-session", "first", "--withdraw", str(ask["id"]))


    # -- replies ------------------------------------------------------------
    def replies(self):
        """The reply route over real submission receipts; returns the record of what was sent."""
        with self.store._connection() as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name = 'browser_sessions'").fetchone():
                db.execute("CREATE TABLE browser_sessions(thread_id TEXT PRIMARY KEY)")
            for session in ("first", "second", "third"):
                db.execute("INSERT OR IGNORE INTO browser_sessions(thread_id) VALUES (?)", (session,))
        receipts, sent = SubmissionReceipts(self.store), []

        def submit(thread_id, body, guard):
            return receipts.run(thread_id, body, lambda: sent.append((thread_id, body["message"])) or {"turnId": "t"},
                                guard=guard)
        return submit, sent

    def test_a_reply_reaches_only_the_conversation_that_owns_the_ask_when_it_is_accepted(self):
        submit, sent = self.replies()
        role = self.role(holder="first")
        ask = self.ask("first", "Which export format?\nDetails follow.")
        shown = self.store.asks.show(ask["id"])["owner_session_id"]
        self.appoint(role, "second")  # A transfer after the page loaded.
        with self.assertRaises(asks.AskOwnerChangedError) as refused:
            self.store.asks.deliver_reply(ask["id"], "Use JSON.", owner_session_id=shown, request_id="r1", submit=submit)
        self.assertEqual(refused.exception.owner_session_id, "second")
        self.assertEqual(sent, [])
        with self.store.reading(), self.store._connection() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM browser_submission_receipts").fetchone()[0], 0)
        result = self.store.asks.deliver_reply(ask["id"], "Use JSON.", owner_session_id="second", request_id="r2",
                                               submit=submit)
        self.assertEqual(sent, [("second", f'Re ask #{ask["id"]} "Which export format?" (still open): Use JSON.')])
        self.assertEqual((result["status"], result["reply_text"], result["reply_delivery"]["thread_id"]),
                         ("open", "Use JSON.", "second"))
        # The same request again returns its first outcome without sending twice, even after another transfer.
        self.appoint(role, "third")
        self.store.asks.deliver_reply(ask["id"], "Use JSON.", owner_session_id="second", request_id="r2", submit=submit)
        self.assertEqual(len(sent), 1)
        # A response lost before a transfer, then retried to the new owner, is not sent twice.
        with self.assertRaisesRegex(CoordinationError, "already carried a reply to another conversation"):
            self.store.asks.deliver_reply(ask["id"], "Use JSON.", owner_session_id="third", request_id="r2",
                                          submit=submit)
        self.assertEqual(len(sent), 1)
        self.retire("third")
        with self.assertRaises(asks.AskOwnerChangedError) as vacant:
            self.store.asks.deliver_reply(ask["id"], "Still JSON.", owner_session_id="third", request_id="r3",
                                          submit=submit)
        self.assertIsNone(vacant.exception.owner_session_id)
        self.store.asks.resolve(ask["id"], "dismissed")
        with self.assertRaisesRegex(CoordinationError, "already resolved"):
            self.store.asks.deliver_reply(ask["id"], "Late.", owner_session_id="third", request_id="r4", submit=submit)
        self.assertEqual(len(sent), 1)

    def test_an_ordinary_asks_reply_goes_to_its_asker(self):
        submit, sent = self.replies()
        self.role(holder="first")
        attach(self.store, "first", "second")
        ask = self.ask("second")
        with self.assertRaises(asks.AskOwnerChangedError):
            self.store.asks.deliver_reply(ask["id"], "No.", owner_session_id="first", request_id="r1", submit=submit)
        self.store.asks.deliver_reply(ask["id"], "Yes.", owner_session_id="second", request_id="r2", submit=submit)
        self.assertEqual([thread for thread, _ in sent], ["second"])

if __name__ == "__main__":
    unittest.main()
