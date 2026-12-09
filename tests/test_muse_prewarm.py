"""Composer prewarm starts the Muse host and resumes its session before the next turn."""
import threading
import unittest.mock
import unittest

import test_muse
from test_muse import FakeMuse


class MusePrewarmTests(unittest.TestCase):
    # Reuse the Muse fixture without inheriting (and rerunning) its tests.
    setUp, factory, make_sessions = test_muse.MuseTests.setUp, test_muse.MuseTests.factory, test_muse.MuseTests.make_sessions
    create, start, event, complete = test_muse.MuseTests.create, test_muse.MuseTests.start, test_muse.MuseTests.event, test_muse.MuseTests.complete

    def finished_thread(self):
        thread = self.create()
        self.start(thread)
        self.complete(thread)
        self.sessions._await_persistence(thread)
        return thread

    def restart(self):
        """A new runtime: no host is running, saved state remains."""
        self.sessions.close()
        self.connections.clear()
        self.sessions = self.make_sessions()

    def test_unstarted_conversation_is_not_prewarmed(self):
        thread = self.create()
        self.sessions._prewarm(thread)
        self.assertNotIn(thread, self.sessions.muse.connections)
        self.assertFalse([c for c in self.connections if c.options.get("threadId") == thread])

    def test_prewarm_resumes_and_next_turn_reuses_the_host(self):
        thread = self.finished_thread()
        self.restart()
        self.assertEqual(self.sessions.prewarm(thread), {"started": True})
        self.wait_for(lambda: thread in self.sessions.muse.connections)
        connection = self.sessions.muse.connections[thread]
        self.wait_for(lambda: thread in self.sessions.muse.ready)
        self.assertIn("session/resume", [method for method, _ in connection.calls])
        self.assertNotIn("turn/start", [method for method, _ in connection.calls])
        # A second prewarm finds the host warm.
        self.assertFalse(self.sessions.muse.prewarm(thread))
        self.sessions.send(thread, {"message": "Next"})
        self.assertIs(self.sessions.muse.connections[thread], connection)
        self.assertEqual([c for c in self.connections if c.options.get("threadId") == thread], [connection])
        self.assertEqual([method for method, _ in connection.calls].count("session/resume"), 1)
        self.assertIn("turn/start", [method for method, _ in connection.calls])

    def test_turn_during_prewarm_waits_and_reuses_it(self):
        thread = self.finished_thread()
        self.restart()
        entered, release = threading.Event(), threading.Event()
        original = FakeMuse.initialize

        def slow_initialize(connection):
            entered.set()
            release.wait(10)
            return original(connection)

        self.sessions.read(thread)
        self.addCleanup(release.set)
        with unittest.mock.patch.object(FakeMuse, "initialize", slow_initialize):
            warming = threading.Thread(target=self.sessions._prewarm, args=(thread,))
            warming.start()
            self.assertTrue(entered.wait(10))
            sent = {}
            sending = threading.Thread(target=lambda: sent.update(self.sessions.send(thread, {"message": "Next"})))
            sending.start()
            sending.join(0.2)
            self.assertTrue(sending.is_alive(), "turn/start must wait for the starting host")
            release.set()
            warming.join(10)
            sending.join(10)
        self.assertTrue(sent.get("turn"))
        started = [c for c in self.connections if c.options.get("threadId") == thread]
        self.assertEqual(len(started), 1)
        self.assertEqual([method for method, _ in started[0].calls].count("session/resume"), 1)

    def test_running_turn_is_not_prewarmed(self):
        thread = self.create()
        self.start(thread)
        self.assertFalse(self.sessions.muse.prewarm(thread))

    def wait_for(self, condition):
        import time
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not condition():
            time.sleep(0.01)
        self.assertTrue(condition())


if __name__ == "__main__":
    unittest.main()
