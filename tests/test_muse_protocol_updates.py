"""Muse Code 1.4.28 MSP additions: reclaimed queued turns and compaction instructions."""
import unittest

import test_muse
from agent_coord.muse_setup import SCHEMA_FINGERPRINT, TESTED_VERSION


class MuseProtocolUpdateTests(unittest.TestCase):
    setUp, factory, make_sessions = test_muse.MuseTests.setUp, test_muse.MuseTests.factory, test_muse.MuseTests.make_sessions
    create, start, event, complete = (test_muse.MuseTests.create, test_muse.MuseTests.start,
                                      test_muse.MuseTests.event, test_muse.MuseTests.complete)

    def test_reference_schema_is_1_4_28(self):
        self.assertEqual(TESTED_VERSION, "1.4.28")
        self.assertEqual(SCHEMA_FINGERPRINT, "sha256:ae5eb5f0dea7d3019da71f157f9e703120d4d43648fdd367bef9d15218e21ed5")

    def test_unqueued_turn_finishes_instead_of_waiting_forever(self):
        thread = self.create()
        connection = self.start(thread)
        self.assertIn(thread, self.sessions.active)
        self.event(thread, "turn/unqueued", turnId=connection.turn, commandId=connection.turn)
        self.sessions._await_persistence(thread)
        self.assertNotIn(thread, self.sessions.active)
        saved = self.store.transcripts.read_window(thread)["turns"][-1]
        self.assertEqual(saved["status"], "interrupted")
        self.assertIn("withdrew", saved["error"]["message"])

    def test_unqueued_for_another_turn_is_ignored(self):
        thread = self.create()
        self.start(thread)
        self.event(thread, "turn/unqueued", turnId="another-turn", commandId="another-turn")
        self.assertIn(thread, self.sessions.muse.turns)

    def test_compact_passes_instructions(self):
        thread = self.create()
        connection = self.start(thread)
        self.complete(thread)
        self.sessions._await_persistence(thread)
        original = connection.request

        def request(method, params, **kwargs):
            result = original(method, params, **kwargs)
            return {"commandId": params["commandId"], "status": "accepted"} if method == "session/compact" else result

        connection.request = request
        for message, expected in (("/compact keep the open decisions", "keep the open decisions"), ("/compact", None)):
            self.sessions.submit(thread, {"message": message})
            compact = [params for method, params in connection.calls if method == "session/compact"][-1]
            self.assertEqual(compact.get("instructions"), expected)
            self.event(thread, "item/completed", item={"kind": "compaction", "itemId": "compact-" + str(expected),
                       "turnId": connection.turn, "status": "completed", "outcome": "noop",
                       "reason": "no_compactable_history"})
            self.sessions._await_persistence(thread)


if __name__ == "__main__":
    unittest.main()
