"""A former role holder is a stale address: its role's current holder receives the work.

Regression for 2026-12-23: a message to a conversation that had handed its role
to a successor through an appointment reopened and woke the retired
conversation, which spent a turn forwarding the message to the real holder.
"""
from __future__ import annotations

import json
import unittest
import uuid

import test_role_succession
from agent_coord import workspace_roles
from agent_coord.store import CoordinationError


class FormerRoleHolderRoutingTests(unittest.TestCase):
    # Borrow the succession fixture without inheriting and repeating its tests.
    _base = vars(test_role_succession.SuccessionFixture)
    role_name = _base["role_name"]
    scalar, schedule, incoming, appoint = _base["scalar"], _base["schedule"], _base["incoming"], _base["appoint"]

    def setUp(self):
        self._base["setUp"](self)
        self.holder = self.incoming()

    def transfer(self):
        self.appoint(self.holder, reason="Move the role to a fresh conversation")
        # The predecessor is closed afterwards, as the user does for retired role conversations.
        self.store.threads.update(self.source, attention="archived")

    def turns(self, thread):
        return self.sessions.rpc.threads.get(thread, {}).get("turns", [])

    def test_message_to_a_former_holder_reaches_the_current_holder_without_waking_it(self):
        self.transfer()
        sent = self.store.send_message(sender_session_id="peer", recipient_session_id=self.source,
                                       body="Charlie has vaccines tomorrow.", reply_required=False)

        self.assertEqual(sent["recipient_session_id"], self.holder)
        redirect = sent["role_redirect"]
        self.assertEqual(redirect["addressed_session_id"], self.source)
        self.assertEqual(redirect["delivered_to_session_id"], self.holder)
        self.assertEqual(redirect["role"], self.role_name)
        self.assertIn(self.holder, redirect["notice"])
        self.assertIn("was not woken", redirect["notice"])
        self.assertEqual(self.scalar("SELECT addressee_session_id FROM message_addressees WHERE message_id=?",
                                     sent["id"]), self.source)
        self.assertEqual(self.store.threads.get(self.source, history=False)["attention"], "archived")

        self.sessions.inbox_wake._dispatch(self.source)
        self.assertEqual(self.turns(self.source), [])
        self.sessions.inbox_wake._dispatch(self.holder)
        self.assertIn("Charlie has vaccines tomorrow.", str(self.turns(self.holder)))
        self.assertIn(f'"addressed_session_id": "{self.source}"', str(self.turns(self.holder)))

    def test_retried_send_repeats_the_redirect_notice(self):
        self.transfer()
        first = self.store.send_message(sender_session_id="peer", recipient_session_id=self.source,
                                        body="Check the calendar.", request_id="calendar")
        again = self.store.send_message(sender_session_id="peer", recipient_session_id=self.source,
                                        body="Check the calendar.", request_id="calendar")
        self.assertTrue(again["idempotent"])
        self.assertEqual(again["id"], first["id"])
        self.assertEqual(again["role_redirect"]["delivered_to_session_id"], self.holder)

    def test_holder_inbox_names_the_original_addressee(self):
        self.transfer()
        sent = self.store.send_message(sender_session_id="peer", recipient_session_id=self.source,
                                       body="Status?", classification="informational", reply_required=False)
        self.assertEqual(sent["recipient_session_id"], self.holder)
        messages = {item["id"]: item for item in self.store.inbox(self.holder, mark_delivered=False)}
        self.assertEqual(messages[sent["id"]]["addressed_session_id"], self.source)

    def test_an_existing_exchange_with_the_former_holder_continues_as_a_new_exchange(self):
        earlier = self.store.send_message(sender_session_id="peer", recipient_session_id=self.source,
                                          body="First question", reply_required=False)
        self.store.inbox(self.source)
        self.transfer()
        sent = self.store.send_message(sender_session_id="peer", recipient_session_id=self.source,
                                       body="Follow-up", thread_id=earlier["thread_id"], reply_required=False)
        self.assertEqual(sent["recipient_session_id"], self.holder)
        self.assertTrue(sent["thread_id"].startswith(earlier["thread_id"] + ":holder:"))

    def test_vacant_role_refuses_wake_capable_messages_and_never_wakes_the_former_holder(self):
        workspace_roles.appoint(self.store, role_id=self.role, holder=None, requester_kind="session",
                                requester_session=self.source, reason="Stepping away", workspace=str(self.root))
        before = self.scalar("SELECT COUNT(*) FROM messages")
        for classification in ("action_required", "deferred"):
            with self.assertRaisesRegex(CoordinationError, "role is vacant.*appoint"):
                self.store.send_message(sender_session_id="peer", recipient_session_id=self.source,
                                        body="Review this.", classification=classification, reply_required=False)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM messages"), before)

        kept = self.store.send_message(sender_session_id="peer", recipient_session_id=self.source,
                                       body="For the record.", classification="informational", reply_required=False)
        self.assertEqual(kept["recipient_session_id"], self.source)
        self.assertNotIn("role_redirect", kept)

        # A runtime notice addressed to a vacant role's former holder stays on record without a wake.
        with self.store._connection() as db:
            self.store._insert_message(db, sender_session_id=self.source, recipient_session_id=self.source,
                                       body=json.dumps({"event": "subscription_matched"}), classification="action_required",
                                       thread_id="event:vacant-test", reply_required=False, now=self.now)
        self.sessions.inbox_wake._dispatch(self.source)
        self.assertEqual(self.turns(self.source), [])

    def test_reply_to_a_former_holder_goes_to_the_current_holder(self):
        request = self.store.send_message(sender_session_id=self.source, recipient_session_id="peer",
                                          body="Send the evidence", reply_required=True)
        self.store.inbox("peer")
        self.transfer()
        answer = self.store.reply_message(sender_session_id="peer", message_id=request["id"], body="Evidence")
        self.assertEqual(answer["recipient_session_id"], self.holder)
        self.assertEqual(answer["role_redirect"]["addressed_session_id"], self.source)
        self.assertEqual(answer["in_reply_to"], request["id"])
        self.sessions.inbox_wake._dispatch(self.source)
        self.assertEqual(self.turns(self.source), [])

    def test_current_holder_cannot_wake_its_predecessor(self):
        request = self.store.send_message(sender_session_id=self.source, recipient_session_id=self.holder,
                                          body="Confirm you have the notes", reply_required=True)
        self.store.inbox(self.holder)
        self.transfer()
        with self.assertRaisesRegex(CoordinationError, "which you now hold"):
            self.store.send_message(sender_session_id=self.holder, recipient_session_id=self.source, body="Hello?")
        answer = self.store.reply_message(sender_session_id=self.holder, message_id=request["id"], body="Received")
        self.assertEqual(answer["recipient_session_id"], self.source)
        self.assertEqual(answer["classification"], "informational")
        self.sessions.inbox_wake._dispatch(self.source)
        self.assertEqual(self.turns(self.source), [])

    def test_runtime_notice_for_a_former_holder_becomes_the_holders_own_notice(self):
        self.transfer()
        with self.store._connection() as db:
            message, _ = self.store._insert_message(
                db, sender_session_id=self.source, recipient_session_id=self.source,
                body=json.dumps({"event": "subscription_matched"}), classification="action_required",
                thread_id="event:job-test", reply_required=False, now=self.now)
        self.assertEqual(message["sender_session_id"], self.holder)
        self.assertEqual(message["recipient_session_id"], self.holder)
        self.assertEqual(self.scalar("SELECT addressee_session_id FROM message_addressees WHERE message_id=?",
                                     message["id"]), self.source)

    def test_message_queued_before_routing_existed_does_not_wake_the_former_holder(self):
        self.transfer()
        with self.store._connection() as db:
            db.execute("""INSERT INTO messages (sender_session_id, recipient_session_id, body, created_at,
                classification, thread_id, reply_required) VALUES ('peer', ?, 'Stale work', ?, 'action_required',
                ?, 0)""", (self.source, self.now, f"message:{uuid.uuid4()}"))
        self.sessions.inbox_wake._dispatch(self.source)
        self.assertEqual(self.turns(self.source), [])
        self.assertEqual(self.store.threads.get(self.source, history=False)["attention"], "archived")

    def test_terminal_wake_claims_skip_a_former_holder(self):
        self.store.register(session_id="terminal-lead", client="codex", cwd=str(self.root))
        terminal_role = workspace_roles.create_role(self.store, workspace=str(self.root), name="Terminal lead",
                                                    requester_kind="session", requester_session="terminal-lead")
        workspace_roles.appoint(self.store, role_id=terminal_role["role_id"], holder="peer",
                                requester_kind="session", requester_session="terminal-lead")
        with self.store._connection() as db:
            db.execute("""INSERT INTO wake_targets (session_id, transport, endpoint_json, enabled, registered_at,
                updated_at) VALUES ('terminal-lead', 'zellij', '{}', 1, ?, ?)""", (self.now, self.now))
            # Queued before routing existed; new messages would already go to the current holder.
            message_id = db.execute("""INSERT INTO messages (sender_session_id, recipient_session_id, body, created_at,
                classification, thread_id, reply_required) VALUES ('peer', 'terminal-lead', 'Old work', ?,
                'action_required', 'message:terminal', 0)""", (self.now,)).lastrowid
        self.assertEqual(self.store.claim_wake_messages("terminal-lead", [message_id]), [])

    def test_schedules_never_wake_a_former_holder(self):
        kept_target = self.incoming(yolo=False)
        schedule = self.schedule("Continue the inspection")
        receipt = self.appoint(kept_target)
        self.assertEqual(receipt["kept_duties"]["schedules"], [schedule])
        with self.assertRaisesRegex(CoordinationError, f"current holder is {kept_target}"):
            self.schedule("Another reminder")

        self.now += 120
        self.sessions.schedules.process_once()
        self.assertEqual(self.turns(self.source), [])
        state, error = (self.scalar("SELECT state FROM scheduled_prompts WHERE id=?", schedule),
                        self.scalar("SELECT error FROM scheduled_prompts WHERE id=?", schedule))
        self.assertEqual(state, "failed")
        self.assertIn(kept_target, error)

    def test_the_user_can_still_continue_an_old_thread_directly(self):
        self.appoint(self.holder, reason="Move the role")
        self.sessions.send(self.source, {"message": "What did you decide yesterday?"})
        self.assertIn("What did you decide yesterday?", str(self.turns(self.source)))

    def test_an_open_conversation_that_kept_working_after_its_handover_is_addressed_directly(self):
        # A deputy that created a role only to appoint someone else keeps receiving its own work.
        self.appoint(self.holder, reason="Hand the new role to its standing holder")
        with self.store._connection() as db:
            db.execute("""INSERT INTO turn_completions (thread_id, turn_key, status, completed_at)
                VALUES (?, 'later-work', 'completed', ?)""",
                (self.source, self.now + workspace_roles.HANDOVER_GRACE_SECONDS + 60))
        sent = self.store.send_message(sender_session_id="peer", recipient_session_id=self.source,
                                       body="Continue the deputy work", reply_required=False)
        self.assertEqual(sent["recipient_session_id"], self.source)
        self.assertNotIn("role_redirect", sent)

    def test_a_handover_turn_does_not_keep_a_former_holder_addressable(self):
        self.appoint(self.holder, reason="Move the role")
        with self.store._connection() as db:
            db.execute("""INSERT INTO turn_completions (thread_id, turn_key, status, completed_at)
                VALUES (?, 'handover', 'completed', ?)""", (self.source, self.now + 300))
        sent = self.store.send_message(sender_session_id="peer", recipient_session_id=self.source,
                                       body="Status?", reply_required=False)
        self.assertEqual(sent["recipient_session_id"], self.holder)

    def test_a_conversation_that_holds_a_role_again_is_addressed_directly(self):
        self.appoint(self.holder, reason="Move the role")
        workspace_roles.appoint_named(self.store, name=self.role_name, holder=self.source, requester="peer",
                                      reason="Return the role", directory=str(self.root))
        sent = self.store.send_message(sender_session_id="peer", recipient_session_id=self.source,
                                       body="Welcome back", reply_required=False)
        self.assertEqual(sent["recipient_session_id"], self.source)
        self.assertNotIn("role_redirect", sent)


if __name__ == "__main__":
    unittest.main()
