from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/agent-coord/scripts"))

from agent_coord.codex_app_server import BrowserSessions
from agent_coord.store import CoordinationStore
from test_codex_app_server import FakeCodex


class ThreadTitleAPITests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.store = CoordinationStore(self.root / "coord.sqlite3")
        self.sessions = BrowserSessions(self.store, str(self.root), rpc_factory=FakeCodex)
        self.addCleanup(self.sessions.close)

    def checkpoint(self, thread_id, title):
        return self.store.threads.checkpoint(thread_id, {
            "phase": "discussion", "summary": "Compared the available approaches.", "title": title,
        })

    def test_agent_title_is_visible_in_overview_for_browser_and_terminal_threads(self):
        thread_id = self.sessions.create({})["session"]["thread_id"]
        self.sessions.rpc.fast_turn = True
        self.sessions.send(thread_id, {"message": "Please compare the database options."})
        self.store.register(session_id="terminal", client="codex", cwd=str(self.root))
        self.store.threads.start_turn("terminal", prompt="Can we improve session naming?")
        self.checkpoint(thread_id, "Database write performance")
        self.checkpoint("terminal", "Session naming improvements")
        threads = {thread["thread_id"]: thread for thread in self.sessions.list_work_threads()}
        self.assertEqual(threads[thread_id]["title"], "Database write performance")
        self.assertEqual(threads["terminal"]["title"], "Session naming improvements")
        self.assertEqual(threads[thread_id]["original_request"], "Please compare the database options.")
        self.assertEqual(threads["terminal"]["original_request"], "Can we improve session naming?")

    def test_browser_rename_protects_user_title_across_service_restart(self):
        thread_id = self.sessions.create({})["session"]["thread_id"]
        self.checkpoint(thread_id, "Database write performance")
        self.sessions.update_work_thread(thread_id, {"title": "My database project"})
        self.sessions.close()
        store = CoordinationStore(self.store.database_path)
        reopened = BrowserSessions(store, str(self.root), rpc_factory=FakeCodex)
        self.addCleanup(reopened.close)
        store.threads.checkpoint(thread_id, {
            "phase": "finished", "summary": "Comparison complete.", "title": "An unwanted new name",
        })
        thread = reopened.work_thread(thread_id)
        self.assertEqual(thread["title"], "My database project")
        self.assertEqual(thread["title_source"], "user")
        self.assertEqual(thread["checkpoint"]["summary"], "Comparison complete.")

    def test_user_checkpoint_can_name_thread_and_agent_cannot_replace_it(self):
        thread_id = self.sessions.create({})["session"]["thread_id"]
        self.sessions.checkpoint_work_thread(thread_id, {
            "phase": "discussion", "summary": "My note.", "title": "My chosen title",
        })
        self.checkpoint(thread_id, "An unwanted new name")
        self.assertEqual(self.sessions.work_thread(thread_id)["title"], "My chosen title")

    def test_browser_launch_explains_checkpoint_naming_and_user_precedence(self):
        self.sessions.create({})
        options = next(params for method, params in self.sessions.rpc.calls if method == "thread/start")
        instructions = options["developerInstructions"]
        self.assertIn("Checkpoints are optional", instructions)
        self.assertIn("preserve user choices", instructions)
        # Every provider is told to name an automatically titled thread.
        self.assertIn("title_source auto", instructions)
        self.assertIn("thread update --if-auto --title", instructions)
        self.assertIn("never replace a user title", instructions)

    def test_conditional_agent_rename_names_only_an_automatic_title(self):
        from unittest.mock import patch
        from agent_coord.cli import _parser, run
        from agent_coord.store import CoordinationError

        def rename(*arguments):
            with patch("agent_coord.cli.caller_session", return_value="terminal"):
                return run(_parser().parse_args(["thread", "update", "--session-id", "terminal", *arguments]),
                           store=self.store)

        self.store.register(session_id="terminal", client="claude", cwd=str(self.root))
        self.store.threads.start_turn("terminal", prompt="Why did the nightly export fail twice this week?")
        self.assertEqual(self.store.threads.get("terminal")["title_source"], "auto")
        rename("--if-auto", "--title", "Nightly export failures")
        thread = self.store.threads.get("terminal")
        self.assertEqual((thread["title"], thread["title_source"]), ("Nightly export failures", "agent"))
        # A later conditional rename keeps the established name.
        rename("--if-auto", "--title", "Another name")
        self.assertEqual(self.store.threads.get("terminal")["title"], "Nightly export failures")
        # An unconditional rename is a deliberate choice and stays user-owned.
        rename("--title", "Export incident review")
        thread = self.store.threads.get("terminal")
        self.assertEqual((thread["title"], thread["title_source"]), ("Export incident review", "user"))
        rename("--if-auto", "--title", "Agent override")
        self.assertEqual(self.store.threads.get("terminal")["title"], "Export incident review")
        with self.assertRaisesRegex(CoordinationError, "--if-auto requires --title"):
            rename("--if-auto")


if __name__ == "__main__":
    unittest.main()

class StableConversationReuseTests(unittest.TestCase):
    setUp = ThreadTitleAPITests.setUp
    def test_assignments_update_latest_summary_without_replacing_established_agent_name(self):
        tid = self.sessions.create({})['session']['thread_id']
        self.store.threads.start_turn(tid, prompt='Add mentions', turn_id='first')
        self.store.threads.checkpoint(tid, {'title':'Chat interface', 'phase':'implementation',
                                         'summary':'Adding thread mentions.'})
        self.store.threads.finish_turn(tid)
        self.store.threads.start_turn(tid, prompt='Make unread responses clear', turn_id='second')
        self.store.threads.checkpoint(tid, {'title':'Unread cards', 'phase':'implementation',
                                         'summary':'Making unread responses clearer.'})
        thread=self.sessions.work_thread(tid)
        self.assertEqual(thread['title'],'Chat interface')
        self.assertEqual(thread['checkpoint']['summary'],'Making unread responses clearer.')
        self.store.threads.checkpoint(tid, {'title':'Completed cards', 'phase':'finished',
                                         'summary':'Implemented clear read/unread response cards.'})
        self.store.threads.finish_turn(tid,status='failed')
        reopened=CoordinationStore(self.store.database_path)
        saved=reopened.threads.get(tid,history=True)
        self.assertEqual(saved['title'],'Chat interface')
        self.assertEqual(saved['title_source'],'agent')
        self.assertEqual(saved['turn_completion']['status'],'failed')
        self.assertEqual(saved['checkpoint']['summary'],'Implemented clear read/unread response cards.')
        self.assertEqual(len(saved['checkpoints']),3)
        self.assertTrue(saved['unread_result'])
        self.assertTrue(saved['unhandled_response'])
        self.assertEqual(saved['original_request'],'Add mentions')
        renamed=self.sessions.update_work_thread(tid,{'title':'My chat workspace'})
        self.assertEqual(renamed['title_source'],'user')
        self.store.threads.checkpoint(tid, {'title':'Another assignment','phase':'investigation','summary':'Investigating failure recovery.'})
        self.assertEqual(self.sessions.work_thread(tid)['title'],'My chat workspace')
