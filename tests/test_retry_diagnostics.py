"""Deterministic Q-RF-STREAM-20261207 recovery and disclosure regressions."""
from __future__ import annotations
import copy
import http.client
import io
import json
import tempfile
import unittest
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_codex_app_server import FakeCodex
from agent_coord.codex_app_server import BrowserSessions, BrowserBusyError
from agent_coord.history_persistence import read_history
from agent_coord.message_delivery import MessageDelivery
from agent_coord.store import CoordinationStore, CoordinationError
from agent_coord.submission_receipts import SubmissionUncertainError


class RetryDiagnosticTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = CoordinationStore(self.root / 'state.sqlite3')
        self.sessions = BrowserSessions(self.store, str(self.root), rpc_factory=FakeCodex)
        self.addCleanup(self.sessions.close)
        self.identity = self.sessions.create({'name': 'Stream recovery'})['session']['thread_id']
        self.sessions.send(self.identity, {'message': 'Perform the operation'})
        self.turn = self.sessions.rpc.threads[self.identity]['turns'][-1]
        self.flush()

    def flush(self):
        self.assertTrue(self.sessions.persistence.flush(timeout=5, key=self.identity))

    def retry(self, **values):
        self.sessions._event({'method': 'error', 'params': {
            'threadId': self.identity, 'turnId': self.turn['id'], 'willRetry': True,
            'error': {'message': 'stream disconnected before completion: error decoding response body'}, **values}})

    def complete(self, status='failed'):
        self.turn['status'] = status
        if status == 'failed':
            self.turn['error'] = {'message': 'stream disconnected before completion: error decoding response body'}
        self.sessions._event({'method': 'turn/completed', 'params': {'threadId': self.identity, 'turn': copy.deepcopy(self.turn)}})
        self.flush()

    def tool(self):
        item = {'id': 'operation', 'type': 'commandExecution', 'status': 'completed', 'aggregatedOutput': 'Operation receipt: recorded'}
        self.turn['items'].append(item)
        self.sessions._event({'method': 'item/completed', 'params': {'threadId': self.identity, 'turnId': self.turn['id'], 'item': item}})

    def view(self):
        return self.sessions.read(self.identity, snapshot=True)['thread']['turns'][-1]

    def starts(self):
        return len([call for call in self.sessions.rpc.calls if call[0] in {'turn/start', 'turn/steer'}])

    def test_multiple_retries_then_success_clear_state_without_replay(self):
        self.tool()
        for attempt in range(1, 6):
            self.retry(retryAttempt=attempt)
        self.assertEqual(self.view()['retryDiagnostic']['attempt'], 5)
        self.assertEqual(self.view()['retryDiagnostic']['noticeCount'], 5)
        self.assertEqual(self.sessions.active[self.identity], self.turn['id'])
        self.complete('completed')
        self.assertIsNone(self.view()['retryDiagnostic'])
        self.assertEqual(self.starts(), 1)
        self.assertEqual([i['id'] for i in self.view()['items']], ['user', 'operation'])

    def test_exhaustion_retains_tool_output_and_pauses_without_replay(self):
        self.tool()
        self.retry(retryCount=5)
        self.sessions.queue.enqueue(self.identity, {'message': 'Queued request'})
        self.complete()
        saved = read_history(self.store, self.identity)['turns'][-1]
        self.assertEqual(saved['status'], 'failed')
        self.assertEqual(saved['items'][-1]['aggregatedOutput'], 'Operation receipt: recorded')
        self.assertFalse(saved['retryDiagnostic']['willRetry'])
        self.assertEqual(saved['retryDiagnostic']['terminalStatus'], 'failed')
        self.assertIn('error decoding response body', saved['error']['message'])
        self.assertNotIn(self.identity, self.sessions.active)
        self.assertEqual(self.sessions.queue.list(self.identity)[0]['state'], 'paused')
        self.assertEqual(self.starts(), 1)

    def test_late_duplicate_retry_and_completion_cannot_replace_newer_turn(self):
        self.retry()
        self.complete()
        old = copy.deepcopy(self.turn)
        self.sessions.send(self.identity, {'message': 'Inspect saved progress'})
        new_id = self.sessions.active[self.identity]
        sequence = self.sessions.sequence
        self.retry()
        for _ in range(2):
            self.sessions._event({'method': 'turn/completed', 'params': {'threadId': self.identity, 'turn': old}})
        self.flush()
        self.assertEqual(self.sessions.active[self.identity], new_id)
        self.assertEqual(self.view()['id'], new_id)
        self.assertNotIn('retryDiagnostic', self.view())
        self.assertEqual(self.sessions.sequence, sequence)

    def test_native_read_snapshot_and_live_journal_restore_retry_without_input(self):
        self.retry(attempt=3)
        for kwargs in ({}, {'snapshot': True}, {'recent': True}):
            result = self.sessions.read(self.identity, **kwargs)
            self.assertTrue(result['running'])
            self.assertTrue(result['thread']['turns'][-1]['retryDiagnostic']['willRetry'])
        recovered = read_history(CoordinationStore(self.store.database_path), self.identity)
        self.assertTrue(recovered['turns'][-1]['retryDiagnostic']['willRetry'])
        self.assertEqual(self.starts(), 1)

    def test_continuation_receipt_is_idempotent_and_new_turn_rejects_stale_intent(self):
        self.retry()
        self.complete()
        self.sessions.review_failed_turn(self.identity, self.turn['id'])
        body = {'message': 'Inspect saved progress and continue', 'continueAfterTurnId': self.turn['id'], 'requestId': 'continue-once'}
        first = self.sessions.submit(self.identity, body)
        self.assertEqual(self.sessions.submit(self.identity, body), first)
        self.assertEqual(self.starts(), 2)
        with self.assertRaises(BrowserBusyError):
            self.sessions.submit(self.identity, {**body, 'requestId': 'stale-continuation'})
        self.assertEqual(self.starts(), 2)

    def test_lost_continuation_acknowledgment_remains_uncertain(self):
        self.retry()
        self.complete()
        native = self.sessions.rpc.request
        def lost(method, params=None):
            result = native(method, params)
            if method == 'turn/start':
                raise CoordinationError('Acknowledgment lost')
            return result
        self.sessions.rpc.request = lost
        body = {'message': 'Inspect saved progress', 'continueAfterTurnId': self.turn['id'], 'requestId': 'lost-ack'}
        for _ in range(2):
            with self.assertRaises(SubmissionUncertainError):
                self.sessions.submit(self.identity, body)
        self.assertEqual(self.starts(), 2)

    def test_lost_steer_acknowledgment_remains_uncertain_during_retry(self):
        self.retry()
        native = self.sessions.rpc.request
        def lost(method, params=None):
            result = native(method, params)
            if method == 'turn/steer':
                raise CoordinationError('Acknowledgment lost')
            return result
        self.sessions.rpc.request = lost
        body = {'message': 'Correction', 'expectedTurnId': self.turn['id'], 'requestId': 'lost-steer'}
        for _ in range(2):
            with self.assertRaises(SubmissionUncertainError):
                self.sessions.submit(self.identity, body)
        self.assertEqual(self.starts(), 2)

    def test_failure_restart_preserves_confirmed_and_unconfirmed_delivery(self):
        self.store.register(session_id='sender', client='codex', cwd=str(self.root))
        delivery = self.sessions.message_delivery
        first = self.store.send_message(sender_session_id='sender', recipient_session_id=self.identity, body='Confirmed')['id']
        batch = delivery.prepare(self.identity, 'confirmed')
        delivery.attempted('confirmed', batch, provider_turn_id=self.turn['id'])
        delivery.submitted(self.identity, 'confirmed', batch, provider_turn_id=self.turn['id'])
        second = self.store.send_message(sender_session_id='sender', recipient_session_id=self.identity, body='Unconfirmed')['id']
        batch = delivery.prepare(self.identity, 'unconfirmed')
        delivery.attempted('unconfirmed', batch, provider_turn_id=self.turn['id'])
        self.retry()
        self.complete()
        restarted = MessageDelivery(CoordinationStore(self.store.database_path))
        self.assertEqual(restarted.read('sender', first)['delivery']['state'], 'delivered')
        self.assertEqual(restarted.read('sender', second)['delivery']['state'], 'uncertain')
        self.assertIsNone(restarted.prepare(self.identity, 'restart'))

    def test_truncated_chunked_sse_and_sleep_gap_are_observations_not_latency(self):
        class Socket:
            def makefile(self, mode):
                return io.BytesIO(b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nContent-Type: text/event-stream\r\n\r\n20\r\ndata: {"type": "response')
        with http.client.HTTPResponse(Socket()) as response:
            response.begin()
            with self.assertRaises(http.client.IncompleteRead):
                response.read()
        self.tool()
        self.store.clock = lambda: 1000.0
        self.retry(attempt=1)
        self.store.clock = lambda: 209039.0
        self.retry(attempt=2)
        diagnostic = self.view()['retryDiagnostic']
        self.assertEqual(diagnostic['observedAt'], 209039.0)
        self.assertEqual(diagnostic['attempt'], 2)
        self.assertEqual(diagnostic['noticeCount'], 2)
        self.assertFalse(any('duration' in key.lower() or 'latency' in key.lower() for key in diagnostic))
        self.assertEqual(self.starts(), 1)

    def test_diagnostic_redaction_in_history_journal_and_public_event(self):
        secrets = ['private-prompt', 'private-tool-body', 'credential-value', 'cookie-value', 'signed.example', 'org-private', 'project-private']
        self.retry(error={'message': 'stream disconnected ' + ' '.join(secrets), 'headers': {'Authorization': 'credential-value'},
                          'prompt': 'private-prompt', 'organization': 'org-private'},
                   prompt='private-prompt', tool='private-tool-body', cookies='cookie-value',
                   url='https://signed.example/?signature=credential-value', project='project-private', attempt='credential-value')
        diagnostic = self.view()['retryDiagnostic']
        event = self.sessions.events[-1]
        recovered = read_history(CoordinationStore(self.store.database_path), self.identity)['turns'][-1]['retryDiagnostic']
        encoded = json.dumps([diagnostic, event, recovered])
        for secret in secrets:
            self.assertNotIn(secret, encoded)
        self.assertEqual(diagnostic['category'], 'stream_disconnected')
        self.assertNotIn('attempt', diagnostic)
        self.assertLess(len(json.dumps(diagnostic)), 500)

    def test_resumed_provider_output_clears_retry_but_tool_output_does_not(self):
        self.retry()
        self.tool()
        self.assertTrue(self.view()['retryDiagnostic']['willRetry'])
        item = {'id': 'answer', 'type': 'agentMessage', 'text': 'Continuing'}
        self.turn['items'].append(item)
        self.sessions._event({'method': 'item/started', 'params': {'threadId': self.identity, 'turnId': self.turn['id'], 'item': item}})
        self.assertFalse(self.view()['retryDiagnostic']['willRetry'])
        recovered = read_history(CoordinationStore(self.store.database_path), self.identity)
        self.assertFalse(recovered['turns'][-1]['retryDiagnostic']['willRetry'])
        self.assertEqual(self.starts(), 1)

    def test_native_reads_preserve_terminal_observation_timestamp(self):
        self.store.clock = lambda: 1000.0
        self.retry()
        self.store.clock = lambda: 1100.0
        self.complete()
        self.store.clock = lambda: 1200.0
        for _ in range(2):
            turn = self.sessions.read(self.identity)['thread']['turns'][-1]
            self.assertEqual(turn['retryDiagnostic']['terminalObservedAt'], 1100.0)

    def test_stale_terminal_after_newer_completed_turn_is_ignored(self):
        self.retry()
        self.complete()
        old = copy.deepcopy(self.turn)
        self.sessions.rpc.fast_turn = True
        self.sessions.send(self.identity, {'message': 'Inspect saved progress'})
        self.flush()
        current = copy.deepcopy(self.view())
        self.sessions._event({'method': 'turn/completed', 'params': {'threadId': self.identity, 'turn': old}})
        self.flush()
        self.assertEqual(self.view(), current)
        self.assertEqual(self.store.threads.get(self.identity)['turn_id'], current['id'])

    def test_continuation_guard_cannot_be_discarded_by_queue_or_review_routing(self):
        self.retry()
        self.complete()
        body = {'message': 'Inspect saved progress', 'continueAfterTurnId': self.turn['id'], 'requestId': 'guarded'}
        for extra, queued in (({}, True), ({'review': {'client': 'codex', 'model': 'available-model'}}, False)):
            with self.assertRaises(BrowserBusyError):
                self.sessions.submit(self.identity, {**body, **extra}, queued=queued)
        self.assertEqual(self.sessions.queue.list(self.identity), [])
        self.assertEqual(self.starts(), 1)

    def test_review_projection_receives_resumed_retry_metadata_without_raw_output(self):
        from unittest.mock import patch
        self.retry()
        with patch.object(self.sessions.reviews, 'stage_for', return_value={'stage': 'draft', 'run_id': 'review'}):
            self.sessions._event({'method': 'item/agentMessage/delta', 'params': {
                'threadId': self.identity, 'turnId': self.turn['id'], 'itemId': 'answer', 'delta': 'private draft'}})
        event = self.sessions.events[-1]
        self.assertFalse(event['params']['retryDiagnostic']['willRetry'])
        self.assertNotIn('private draft', json.dumps(event))

    def test_late_events_cannot_clear_a_new_turn_start_reservation(self):
        self.retry()
        self.complete()
        self.sessions.active[self.identity] = None
        self.retry()
        self.sessions._event({'method': 'turn/completed', 'params': {
            'threadId': self.identity, 'turn': copy.deepcopy(self.turn)}})
        self.assertIn(self.identity, self.sessions.active)
        self.assertIsNone(self.sessions.active[self.identity])
        self.assertEqual(self.starts(), 1)
