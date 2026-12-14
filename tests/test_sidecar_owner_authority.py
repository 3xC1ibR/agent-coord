from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/agent-coord/scripts"))

from agent_coord import supervision
from agent_coord.sidecars import Sidecars
from agent_coord.store import CoordinationStore
from test_subagent_close import attach


class SidecarOwnerAuthorityTests(unittest.TestCase):
    """A watch owner supervises the dedicated sidecar thread the runtime created for it."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.store = CoordinationStore(self.root / "coord.sqlite3")
        for session in ("owner", "stranger", "target", "sidecar", "reused", "successor"):
            self.store.register(session_id=session, client="codex", cwd=str(self.root))
        Sidecars(self.store)
        self.count = 0

    def watch(self, sidecar, *, owner="owner", state="active", dedicated=1, created_at=1.0):
        self.count += 1
        with self.store._connection() as db:
            db.execute("""INSERT INTO sidecar_watches
                (id, owner_id, target_id, sidecar_id, cwd, purpose, mode, context_mode, continuous,
                 max_reviews, max_interventions, assignment_json, state, dedicated, created_at)
                VALUES (?, ?, 'target', ?, ?, 'review', 'notify', 'stateless', 1, 0, 0, '{}', ?, ?, ?)""",
                (f"watch-{self.count}", owner, sidecar, str(self.root), state, dedicated, created_at))

    def authorizes(self, session, thread="sidecar"):
        with self.store._connection() as db:
            return supervision.authorizes(db, session, thread)

    def test_owner_of_an_active_dedicated_sidecar_is_authorized(self):
        self.watch("sidecar")
        self.assertTrue(self.authorizes("owner"))
        with self.store._connection() as db:
            self.assertIsNone(supervision.effective_supervisor(db, "sidecar"))

    def test_attention_and_paused_watches_keep_the_owner_authorized(self):
        for state in ("attention", "paused"):
            with self.subTest(state=state):
                self.watch("sidecar", state=state)
                self.assertTrue(self.authorizes("owner"))
                with self.store._connection() as db:
                    db.execute("DELETE FROM sidecar_watches")

    def test_non_owner_and_missing_identity_are_rejected(self):
        self.watch("sidecar")
        self.assertFalse(self.authorizes("stranger"))
        self.assertFalse(self.authorizes("target"))
        self.assertFalse(self.authorizes(None))

    def test_reused_thread_is_not_dedicated(self):
        self.watch("reused", dedicated=0)
        self.assertFalse(self.authorizes("owner", "reused"))

    def test_detached_and_complete_watches_release_authority(self):
        for state in ("detached", "complete"):
            with self.subTest(state=state):
                self.watch("sidecar", state=state)
                self.assertFalse(self.authorizes("owner"))
                with self.store._connection() as db:
                    db.execute("DELETE FROM sidecar_watches")

    def test_detached_dedicated_thread_reused_by_another_owner_follows_the_live_watch(self):
        self.watch("sidecar", state="detached", created_at=1.0)
        self.watch("sidecar", owner="stranger", state="active", dedicated=0, created_at=2.0)
        self.assertFalse(self.authorizes("owner"))
        self.assertFalse(self.authorizes("stranger"))

    def supervise(self, kind, session):
        with self.store._connection() as db:
            supervision.ensure_schema(db)
        with self.store._connection() as db:
            db.execute("""INSERT INTO agent_supervisors
                (thread_id, supervisor_session_id, transfer_id, updated_at, supervisor_kind)
                VALUES ('sidecar', ?, 'transfer', 1.0, ?)""", (session, kind))

    def test_explicit_transfer_prevails_over_the_watch_owner(self):
        self.watch("sidecar")
        self.supervise("session", "successor")
        self.assertTrue(self.authorizes("successor"))
        self.assertFalse(self.authorizes("owner"))

    def test_user_and_runtime_supervision_prevail_over_the_watch_owner(self):
        for kind in ("user", "runtime"):
            with self.subTest(kind=kind):
                self.watch("sidecar")
                self.supervise(kind, "owner")
                self.assertFalse(self.authorizes("owner"))
                with self.store._connection() as db:
                    db.execute("DELETE FROM agent_supervisors")
                    db.execute("DELETE FROM sidecar_watches")

    def test_completed_creator_prevails_over_the_watch_owner(self):
        attach(self.store, "stranger", "sidecar")
        self.watch("sidecar")
        self.assertTrue(self.authorizes("stranger"))
        self.assertFalse(self.authorizes("owner"))

    def test_absent_watch_table_authorizes_no_one(self):
        other = CoordinationStore(self.root / "other.sqlite3")
        other.register(session_id="sidecar", client="codex", cwd=str(self.root))
        with other._connection() as db:
            self.assertFalse(supervision.authorizes(db, "owner", "sidecar"))


if __name__ == "__main__":
    unittest.main()
