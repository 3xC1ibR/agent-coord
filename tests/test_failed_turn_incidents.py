"""Regression tests for failed turns that still own agent work.

Production incident, 2026-11-24: an orchestrating conversation's turn failed
before the provider accepted its prompt. Wakes paused, supervised agents kept
queueing requests, and nothing alerted the user for seven days.
"""
import copy
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'plugins/agent-coord/scripts'))
from agent_coord.store import CoordinationStore
from agent_coord import app_agent_failures, stall_notifications as stalls, supervision
from agent_coord.browser_wake import BrowserInboxWake


class FailedTurnIncidentTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.failed_at = self.now = 10000.0
        self.store = CoordinationStore(self.root / 'coord.sqlite3', clock=lambda: self.now)
        self.wake = BrowserInboxWake(SimpleNamespace(store=self.store))
        for identity in ('lead', 'operator', 'parent'):
            self.store.register(session_id=identity, client='claude', cwd=str(self.root), name=identity)
        with self.store._connection() as db:
            supervision.ensure_schema(db)

    def fail_turn(self, thread='lead', turn='scheduled'):
        self.store.threads.start_turn(thread, turn_id=turn, prompt='Retry the restricted key')
        self.store.threads.finish_turn(thread, turn_id=turn, status='failed')
        self.wake.pause(thread, 'The turn stopped or failed. Send a message to continue.', kind='failure')

    def queue(self, recipient='lead', sender='operator'):
        return self.store.send_message(sender_session_id=sender, recipient_session_id=recipient,
                                       body='PRIVATE blocker', classification='action_required', reply_required=True)

    def supervise(self, child, supervisor, kind='session'):
        with self.store._connection() as db:
            db.execute("""INSERT OR REPLACE INTO agent_supervisors
                (thread_id, supervisor_session_id, transfer_id, updated_at, supervisor_kind) VALUES (?, ?, 'test', ?, ?)""",
                (child, supervisor, self.now, kind))

    def at(self, age, *, alive=('operator', 'parent')):
        self.now = self.failed_at + age
        with self.store._connection() as db:
            for identity in alive:
                db.execute('UPDATE sessions SET last_seen_at=? WHERE session_id=?', (self.now, identity))

    def scan(self):
        return stalls.process_failed_turns(self.store)

    def dismiss(self, thread='lead'):
        """The inbox Dismiss action: a handled receipt for the displayed failed completion."""
        completion = self.store.threads.get(thread, history=False)['turn_completion']
        self.store.threads.update(thread, handled=True, handled_checkpoint_id=0, handled_completion_id=completion['id'])

    def incidents(self):
        with self.store.reading(), self.store._connection() as db:
            return [dict(r) for r in db.execute('SELECT * FROM app_agent_stall_incidents ORDER BY id')]

    def test_failed_lead_with_queued_request_alerts_the_user_and_keeps_alerting(self):
        self.fail_turn()
        self.queue()
        self.at(599)
        self.assertEqual(self.scan(), [])
        self.assertEqual(stalls.notifications(self.store), [])
        self.at(600)
        first = self.scan()[0]
        self.assertEqual((first['event'], first['classification'], first['sequence']),
                         ('app_agent_turn_failed', 'failed_turn', 1))
        self.assertTrue(first['user_escalated'])
        self.assertIsNone(first['message_id'])
        self.assertEqual(first['actionable_inbox_count'], 1)
        self.assertEqual(first['agent_owned_work'], ['1 queued actionable request'])
        self.assertEqual(first['recovery'], 'agent-coord thread resume --session-id lead --expected-turn-id scheduled')
        self.assertIn('no prompt was replayed', first['guidance'])
        notice = stalls.notifications(self.store)[0]
        self.assertEqual((notice['thread_id'], notice['label'], notice['status']), ('lead', 'Agent turn failed', 'stalled'))
        self.assertIn('Send it a message to resume', notice['body'])
        self.assertIn('1 queued actionable request; oldest 10 min', notice['body'])
        self.assertNotIn('PRIVATE', json.dumps(notice))
        self.assertEqual(self.scan(), [])
        # Each later alert follows a doubling of the unrecovered time, then one per day.
        for sequence, age in enumerate((1200, 2400, 4800, 9600, 19200, 38400, 76800, 153600, 240000, 326400), 2):
            self.at(age - 1)
            self.queue()  # Blockers keep arriving, as they did for seven days.
            self.assertEqual(self.scan(), [])
            self.at(age)
            alert = self.scan()[0]
            self.assertEqual(alert['sequence'], sequence)
            self.assertTrue(alert['user_escalated'])
            self.assertEqual(alert['actionable_inbox_count'], sequence)
        self.assertEqual(len(stalls.notifications(self.store)), 1)

    def test_every_saved_signal_of_owned_work_opens_an_incident(self):
        def schedule():
            with self.store._connection() as db:
                db.execute("""CREATE TABLE IF NOT EXISTS scheduled_prompts (
                    id TEXT PRIMARY KEY, state TEXT NOT NULL, target_thread_id TEXT)""")
                db.execute("INSERT INTO scheduled_prompts VALUES ('retry', 'scheduled', 'lead')")
        def checkpoint():
            self.store.threads.checkpoint('lead', {'phase': 'implementation', 'summary': 'Deploying.',
                                                   'next_step': {'actor': 'agent', 'action': 'Verify the deployment'}})
        signals = {'1 queued actionable request': self.queue, '1 pending scheduled prompt': schedule,
                   '1 open supervised agent': lambda: self.supervise('operator', 'lead'),
                   'its checkpoint names an agent as the next actor': checkpoint}
        for reason, arrange in signals.items():
            with self.subTest(reason=reason):
                self.setUp()
                self.fail_turn()
                arrange()
                self.at(600)
                self.assertEqual(self.scan()[0]['agent_owned_work'], [reason])

    def test_failed_turn_without_agent_work_stays_silent(self):
        self.fail_turn()
        self.at(86400)
        self.assertEqual(self.scan(), [])
        self.assertEqual(self.incidents(), [])

    def test_dormant_agent_stops_alerting_until_new_work_arrives(self):
        self.fail_turn()
        self.queue()
        self.at(600)
        self.assertEqual(len(self.scan()), 1)
        self.at(stalls.DORMANT_AFTER + 1)
        self.assertEqual(self.scan(), [])
        self.assertEqual(self.incidents()[0]['resolution'], 'dormant')
        self.assertEqual(stalls.notifications(self.store), [])
        self.assertEqual(self.scan(), [])
        self.queue()
        resumed = self.scan()[0]
        self.assertEqual((resumed['sequence'], resumed['actionable_inbox_count']), (1, 2))
        self.assertEqual(resumed['next_alert_at'], self.now + stalls.MAX_FAILURE_INTERVAL)

    def test_available_supervisor_is_told_first_and_the_user_from_the_third_alert(self):
        self.supervise('lead', 'parent')
        self.fail_turn()
        self.queue()
        self.at(600)
        first = self.scan()[0]
        self.assertFalse(first['user_escalated'])
        message = self.store.inbox('parent', mark_delivered=False)[0]
        self.assertEqual((message['id'], message['classification'], message['reply_required']),
                         (first['message_id'], 'action_required', False))
        self.assertEqual(json.loads(message['body'])['recovery'], first['recovery'])
        self.assertEqual(stalls.notifications(self.store), [])
        self.at(1200)
        second = self.scan()[0]
        self.assertFalse(second['user_escalated'])
        self.assertEqual([m['id'] for m in self.store.inbox('parent', mark_delivered=False)], [second['message_id']])
        self.at(2400)
        self.assertTrue(self.scan()[0]['user_escalated'])
        self.assertEqual(len(stalls.notifications(self.store)), 1)

    def test_creator_failure_report_covers_the_first_occurrence(self):
        self.supervise('lead', 'parent')
        self.fail_turn()
        self.queue()
        with self.store._connection() as db:
            app_agent_failures._track_followup(self.store, db, {'thread_id': 'lead', 'request_id': 'create'}, 'scheduled')
        self.at(600)
        first = self.scan()[0]
        self.assertIsNone(first['message_id'])
        self.assertFalse(first['user_escalated'])
        self.assertEqual(self.store.inbox('parent', mark_delivered=False), [])
        self.at(1200)
        self.assertIsNotNone(self.scan()[0]['message_id'])

    def test_agent_under_a_failed_supervisor_waits_for_the_supervisor_incident(self):
        self.supervise('operator', 'lead')
        self.fail_turn('lead')
        self.fail_turn('operator', turn='blocked')
        self.queue('operator', sender='parent')
        self.at(600, alive=('parent',))
        alerts = {alert['session_id']: alert for alert in self.scan()}
        self.assertTrue(alerts['lead']['user_escalated'])
        self.assertEqual(alerts['lead']['agent_owned_work'], ['1 open supervised agent'])
        self.assertTrue(alerts['operator']['supervisor_failed'])
        self.assertFalse(alerts['operator']['user_escalated'])
        self.assertIsNone(alerts['operator']['message_id'])
        self.assertEqual([n['thread_id'] for n in stalls.notifications(self.store)], ['lead'])
        # Dismissing the supervisor ends its incident, so the agent no longer has one to wait for.
        self.dismiss('lead')
        self.at(1200, alive=('parent',))
        alerts = {alert['session_id']: alert for alert in self.scan()}
        self.assertEqual(list(alerts), ['operator'])
        self.assertTrue(alerts['operator']['user_escalated'])
        self.assertEqual([n['thread_id'] for n in stalls.notifications(self.store)], ['operator'])

    def test_supervisor_incident_is_recorded_before_its_agents_whatever_the_scan_order(self):
        self.supervise('operator', 'lead')
        self.supervise('parent', 'operator')
        for thread in ('parent', 'operator', 'lead'):  # Scan order: the deepest agent first.
            self.fail_turn(thread, turn='turn-' + thread)
        self.queue('parent', sender='operator')
        self.at(600, alive=())
        alerts = self.scan()
        self.assertEqual([alert['session_id'] for alert in alerts], ['lead', 'operator', 'parent'])
        self.assertEqual([alert['user_escalated'] for alert in alerts], [True, False, False])
        self.assertEqual([alert['supervisor_failed'] for alert in alerts], [False, True, True])

    def test_quiet_pass_reads_without_entering_a_write_scope(self):
        from unittest.mock import patch
        self.fail_turn()
        self.queue()
        self.fail_turn('operator', turn='idle')  # No agent work: never recorded.
        self.at(600)
        self.assertEqual(len(self.scan()), 1)
        statements, original = [], self.store._connect

        def traced():
            connection = original()
            connection.set_trace_callback(statements.append)
            return connection
        with patch.object(self.store, '_connect', side_effect=traced):
            self.assertEqual(self.scan(), [])
        self.assertTrue(statements)
        self.assertFalse([s for s in statements if s.lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE', 'BEGIN IMMEDIATE'))])

    def test_only_recovery_stop_or_closure_ends_the_incident(self):
        def recovered():
            self.wake.resume('lead')
        def reconciled():
            with self.store._connection() as db:
                db.execute("UPDATE turn_completions SET status='completed' WHERE thread_id='lead'")
        endings = {'new_turn': lambda: self.store.threads.start_turn('lead', turn_id='continuation'),
                   'dismissed': self.dismiss,
                   'stop': lambda: self.store.threads.request_stop('lead', 'scheduled'),
                   'user_stop_pause': lambda: self.wake.pause('lead', 'Stopped.', kind='stop'),
                   'closed': lambda: self.store.threads.update('lead', attention='archived'),
                   'resumed': recovered, 'reconciled': reconciled}
        for name, end in endings.items():
            with self.subTest(ending=name):
                self.setUp()
                self.fail_turn()
                self.queue()
                self.at(600)
                self.assertEqual(len(self.scan()), 1)
                # Stall lifecycle callbacks for the finished turn must not close a failure.
                self.store.threads.finish_turn('lead', turn_id='scheduled', status='failed')
                stalls.clear_stall(self.store, 'lead', 'scheduled', reason='turn/completed')
                stalls.record_progress(self.store, 'lead', 'scheduled', progress_at=self.now)
                self.assertIsNone(stalls.record_stall(self.store, 'lead', 'scheduled', progress_at=self.failed_at,
                                                      detail='Late observation', classification='stalled'))
                self.assertEqual(len(stalls.notifications(self.store)), 1)
                end()
                if name in {'user_stop_pause', 'resumed'}:
                    self.assertEqual(self.scan(), [])  # A changed wake pause is seen by the next watchdog pass.
                self.assertEqual(stalls.notifications(self.store), [])
                self.at(86400)
                self.assertEqual(self.scan(), [])
                self.assertIsNotNone(self.incidents()[0]['resolved_at'])
                self.assertEqual(self.scan(), [])

    def test_dismissal_is_final_for_the_turn_and_a_later_failure_alerts_again(self):
        self.fail_turn()
        self.queue()
        self.at(300)
        self.dismiss()  # Dismissed before the first alert was due: no incident is ever opened.
        self.at(600)
        self.assertEqual(self.scan(), [])
        self.assertEqual(self.incidents(), [])
        self.setUp()
        self.fail_turn()
        self.queue()
        self.at(600)
        self.assertEqual(len(self.scan()), 1)
        self.dismiss()
        self.assertEqual(stalls.notifications(self.store, include_claimed=True), [])
        self.assertIsNone(self.store.threads.get('lead', history=False)['stall_incident'])
        self.queue()  # Work queued after the dismissal does not reopen it.
        self.at(86400)
        self.assertEqual(self.scan(), [])
        self.assertEqual([incident['resolution'] for incident in self.incidents()], ['dismissed'])
        self.assertEqual(self.scan(), [])
        # The wake stays paused and the queue intact: dismissal neither resumes nor delivers.
        self.assertEqual(len(self.store.inbox('lead', mark_delivered=False)), 2)
        # A later failed turn is a new incident.
        self.wake.resume('lead')
        self.failed_at = self.now
        self.fail_turn(turn='second')
        self.at(600)
        again = self.scan()
        self.assertEqual([(alert['turn_id'], alert['sequence']) for alert in again], [('second', 1)])

    def test_restart_keeps_the_schedule_without_a_catch_up_burst(self):
        self.fail_turn()
        self.queue()
        self.at(600)
        self.assertEqual(len(self.scan()), 1)
        self.store = CoordinationStore(self.store.database_path, clock=lambda: self.now)
        self.assertEqual(self.scan(), [])
        self.at(50000)  # The runtime was down across several due times.
        late = self.scan()
        self.assertEqual([alert['sequence'] for alert in late], [2])
        self.assertEqual(late[0]['next_alert_at'], self.now + 50000)
        self.assertEqual(self.scan(), [])

    def test_claim_snooze_and_projection_follow_the_stall_alert_contract(self):
        from agent_coord import notification_policy
        self.fail_turn()
        self.queue()
        self.at(600)
        alert = self.scan()[0]
        thread = self.store.threads.get('lead', history=False)
        self.assertEqual(thread['stall_incident']['classification'], 'failed_turn')
        self.assertEqual(thread['turn_completion']['status'], 'failed')
        self.assertTrue(notification_policy.decide(thread)['needs_user'])
        # The failed result or paused inbox owns the Attention row and its dismissible key.
        thread.update(needs_attention=True, snoozed=False, attention_key='wake:lead:10000.0', can_handle_response=True)
        before = dict(thread)
        stalls.apply_attention(thread, now=self.now)
        self.assertEqual(thread, before)
        key = 'stall:' + str(alert['id'])
        self.assertTrue(stalls.claim_notification(self.store, key))
        self.assertFalse(stalls.claim_notification(self.store, key))
        self.assertEqual(stalls.notifications(self.store), [])
        self.at(1200)
        self.assertEqual(len(self.scan()), 1)
        self.assertEqual(len(stalls.notifications(self.store)), 1)
        self.store.threads.update('lead', snoozed_until=self.now + 3600)
        self.assertEqual(stalls.notifications(self.store), [])

    def test_concurrent_passes_commit_one_occurrence(self):
        from concurrent.futures import ThreadPoolExecutor
        self.fail_turn()
        self.queue()
        self.at(600)
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: stalls.record_failed_turn(self.store, 'lead', 'scheduled'), range(4)))
        self.assertEqual(sum(result is not None for result in results), 1)


class FailedTurnPushTests(unittest.TestCase):
    def test_web_and_native_push_deliver_the_failure_without_private_content(self):
        import test_web_push as web
        from agent_coord.native_push import NativePush
        from test_native_push import registration
        for native in (False, True):
            with self.subTest(native=native):
                f = web.WebPushTests()
                f.setUp()
                self.addCleanup(f.doCleanups)
                if native:
                    f.push = NativePush(f.store, f.sessions, f.remote, transport=f.transport, clock=lambda: f.now)
                    self.addCleanup(f.push.close)
                f.push.subscribe(f.device, registration() if native else web.subscription())
                wake = BrowserInboxWake(SimpleNamespace(store=f.store))
                for identity in ('lead', 'operator'):
                    f.store.register(session_id=identity, client='claude', cwd=f.temp.name, name='HoldCo lead')
                f.store.threads.start_turn('lead', turn_id='scheduled')
                f.store.threads.finish_turn('lead', turn_id='scheduled', status='failed')
                wake.pause('lead', 'The turn stopped or failed. Send a message to continue.', kind='failure')
                f.store.send_message(sender_session_id='operator', recipient_session_id='lead',
                                     body='PRIVATE blocker', classification='action_required', reply_required=True)
                f.now += 600
                self.assertEqual(len(stalls.process_failed_turns(f.store)), 1)
                f.push.tick()
                payloads = [sent['payload'] for sent in f.transport.sent if 'failed' in sent['payload']['title'].lower()
                            and sent['payload']['title'].endswith('Agent turn failed')]
                self.assertEqual(len(payloads), 1)
                self.assertIn('Send it a message to resume', payloads[0]['body'])
                self.assertIn('1 queued actionable request; oldest 10 min', payloads[0]['body'])
                self.assertEqual(payloads[0]['url'], '/#lead')
                self.assertNotIn('PRIVATE', json.dumps(f.transport.sent))


class FailedTurnRuntimeTests(unittest.TestCase):
    """The runtime path: provider failure, wake pause, watchdog pass, user notification."""

    def setUp(self):
        from test_codex_app_server import BrowserSessions, FakeCodex
        from test_browser_providers import claude_factory
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        # A whole-second epoch keeps ages exact. SQLite before 3.52 renders JSON reals with 15
        # significant digits, so the inventory can round a fractional queue time upward.
        self.now, self.epoch = 0, float(int(time.time()))
        self.store = CoordinationStore(self.root / 'state.sqlite3', clock=lambda: self.epoch + self.now)
        self.sessions = BrowserSessions(self.store, str(self.root), rpc_factory=FakeCodex, claude_factory=claude_factory)
        self.addCleanup(self.sessions.close)
        self.sessions.watchdog.clock = lambda: self.now

    def tick(self, now):
        self.assertTrue(self.sessions.persistence.flush())
        self.now = now
        self.sessions.watchdog.process_once()
        self.assertTrue(self.sessions.persistence.flush())

    def test_failed_user_created_lead_reaches_the_user_with_its_recorded_error(self):
        lead = self.sessions.create({'name': 'HoldCo lead'})['session']['thread_id']
        operator = self.sessions.create({'name': 'Operator'})['session']['thread_id']
        self.sessions.send(lead, {'message': 'Retry the restricted key.'})
        turn = self.sessions.rpc.threads[lead]['turns'][-1]
        turn.update(status='failed', error={'message': 'Claude Code disconnected before accepting the message.'})
        self.sessions._event({'method': 'turn/completed', 'params': {'threadId': lead, 'turn': copy.deepcopy(turn)}})
        self.assertTrue(self.sessions.persistence.flush())
        thread = self.sessions.work_thread(lead, history=False)
        self.assertEqual((thread['turn_completion']['status'], thread['wake_pause_kind']), ('failed', 'failure'))
        sent = self.store.send_message(sender_session_id=operator, recipient_session_id=lead, body='Blocked on the key.',
                                       classification='action_required', reply_required=True)
        self.assertEqual(sent['recipient_wake']['kind'], 'failure')  # The sender is told at send time.
        self.tick(599)
        self.assertEqual([n for n in self.sessions.approval_notifications() if n['status'] == 'stalled'], [])
        self.tick(600)
        notices = [n for n in self.sessions.approval_notifications() if n['status'] == 'stalled']
        self.assertEqual([(n['thread_id'], n['label'], n['actionable_inbox_count']) for n in notices],
                         [(lead, 'Agent turn failed', 1)])
        thread = self.sessions.work_thread(lead, history=False)
        self.assertEqual(thread['stall_incident']['detail'], 'Claude Code disconnected before accepting the message.')
        # The row keeps the paused inbox's key, which the inbox Dismiss action acknowledges.
        self.assertTrue(thread['needs_attention'] and thread['can_handle_response'])
        self.assertTrue(thread['attention_key'].startswith('wake:'))
        return lead, thread

    def stalled(self):
        return [n for n in self.sessions.approval_notifications() if n['status'] == 'stalled']

    def test_user_message_recovers_the_agent_and_ends_the_incident(self):
        lead, _ = self.test_failed_user_created_lead_reaches_the_user_with_its_recorded_error()
        self.sessions.send(lead, {'message': 'Continue.'})
        self.tick(601)
        self.assertEqual(self.stalled(), [])
        self.assertIsNone(self.sessions.work_thread(lead, history=False)['stall_incident'])

    def test_inbox_dismiss_ends_the_incident_without_resuming_the_agent(self):
        lead, thread = self.test_failed_user_created_lead_reaches_the_user_with_its_recorded_error()
        self.sessions.update_work_thread(lead, {
            'handled': True, 'handled_checkpoint_id': thread['checkpoint']['id'] if thread['checkpoint'] else 0,
            'handled_completion_id': thread['turn_completion']['id'], 'handled_attention_key': thread['attention_key']})
        self.assertEqual(self.stalled(), [])
        dismissed = self.sessions.work_thread(lead, history=False)
        self.assertIsNone(dismissed['stall_incident'])
        self.assertFalse(dismissed['needs_attention'])
        self.assertTrue(dismissed['wake_paused'])
        self.tick(86400)
        self.assertEqual(self.stalled(), [])
        self.assertFalse(self.sessions.work_thread(lead, history=False)['needs_attention'])
        with self.store.reading(), self.store._connection() as db:
            self.assertEqual([row[0] for row in db.execute('SELECT resolution FROM app_agent_stall_incidents')], ['dismissed'])

    def test_closing_the_conversation_ends_the_incident(self):
        lead, _ = self.test_failed_user_created_lead_reaches_the_user_with_its_recorded_error()
        self.sessions.update_work_thread(lead, {'attention': 'archived'})
        self.assertEqual(self.stalled(), [])
        self.tick(86400)
        self.assertEqual(self.stalled(), [])


if __name__ == '__main__':
    unittest.main()
