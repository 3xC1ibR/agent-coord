"""Top-level Projects organize threads without changing execution or Groups."""
import json
import sqlite3
import tempfile
import urllib.request
import urllib.parse
import threading
import unittest
from pathlib import Path

from test_codex_app_server import BrowserSessions, CoordinationStore, FakeCodex
from agent_coord.app_control import AppControl, AppControlWorker
from agent_coord.store import CoordinationError


class WorkspaceProjectTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.child = self.root / 'holdco'
        self.child.mkdir()
        self.outside = self.root / 'out'
        self.outside.mkdir()
        self.store = CoordinationStore(self.root / 'state.db')
        self.projects = self.store.threads.workspace_projects
        self.sessions = BrowserSessions(self.store, rpc_factory=FakeCodex)
        self.addCleanup(self.sessions.close)

    def thread(self, cwd=None, **values):
        return self.sessions.create({'cwd': str(cwd or self.root), **values})['session']['thread_id']

    def read(self, identity):
        return self.store.threads.get(identity)

    def test_schema_is_additive_and_no_historical_directories_or_groups_seed_projects(self):
        for number in range(4):
            self.store.register(session_id=f'old-{number}', client='codex', cwd=str(self.root / str(number)))
            self.store.threads.organization.create_project(f'Group {number}', str(self.root))
        self.assertEqual(self.projects.list(), [])
        reopened = CoordinationStore(self.store.database_path)
        self.assertEqual(reopened.threads.workspace_projects.list(), [])
        with self.store.reading(), self.store._connection() as db:
            foreign = [dict(row) for row in db.execute('PRAGMA foreign_key_list(work_threads)')]
        self.assertTrue(any(row['from'] == 'workspace_project_id' and row['on_delete'] == 'SET NULL' for row in foreign))

    def test_open_is_idempotent_and_longest_root_binding_rehomes_only_automatic_threads(self):
        a, b = self.thread(self.child), self.thread(self.child)
        parent = self.projects.open(str(self.root))
        self.assertEqual(self.read(a)['workspace_project_id'], parent['id'])
        self.store.threads.update(b, workspace_project_id=parent['id'])
        child = self.projects.open(str(self.child))
        self.assertEqual(self.projects.open(str(self.child))['id'], child['id'])
        self.assertEqual(self.read(a)['workspace_project_id'], child['id'])
        self.assertEqual(self.read(a)['workspace_project_source'], 'auto')
        self.assertEqual(self.read(b)['workspace_project_id'], parent['id'])
        self.assertEqual(self.read(b)['workspace_project_source'], 'explicit')
        self.assertEqual(self.read(self.thread(self.child))['workspace_project_id'], child['id'])

    def test_sibling_prefix_does_not_match_and_most_specific_of_multiple_roots_wins(self):
        parent = self.projects.create('Root', str(self.root))
        child = self.projects.create('HoldCo', str(self.child), roots=[str(self.child), str(self.outside)])
        self.assertEqual(self.read(self.thread(self.outside))['workspace_project_id'], child['id'])
        self.store.register(session_id='sibling', client='codex', cwd=str(self.root / 'holdco-other'))
        self.assertEqual(self.read('sibling')['workspace_project_id'], parent['id'])

    def test_explicit_creation_defaults_directory_but_accepts_override_without_changing_membership(self):
        project = self.projects.create('HoldCo', str(self.child))
        identity = self.sessions.create({'workspace_project_id': project['id']})['session']['thread_id']
        self.assertEqual(self.read(identity)['cwd'], str(self.child))
        identity = self.thread(self.outside, workspace_project_id=project['id'])
        self.assertEqual(self.read(identity)['cwd'], str(self.outside))
        self.assertEqual(self.read(identity)['workspace_project_id'], project['id'])
        self.assertEqual(self.read(identity)['workspace_project_source'], 'explicit')

    def test_running_thread_assignment_preserves_execution_provider_and_legacy_group(self):
        parent = self.projects.open(str(self.root))
        child = self.projects.create('HoldCo', str(self.child))
        identity = self.thread()
        group = self.store.threads.organization.create_project('Campaign', str(self.root))
        self.store.threads.update(identity, project_id=group['id'])
        self.sessions.send(identity, {'message': 'Keep working'})
        self.sessions._await_persistence(identity)
        before = self.sessions.work_thread(identity)
        provider_calls = list(self.sessions.rpc.calls)
        updated = self.sessions.update_work_thread(identity, {'workspace_project_id': child['id']})
        self.assertEqual(updated['workspace_project_id'], child['id'])
        self.assertEqual(self.sessions.rpc.calls, provider_calls)
        for field in ('cwd', 'project_cwd', 'workspace_id', 'project_id', 'turn_id', 'turn_active'):
            self.assertEqual(updated[field], before[field], field)
        self.assertEqual(updated['project_id'], group['id'])
        self.assertEqual(self.projects.get(parent['id'])['default_cwd'], str(self.root))

    def test_orchestration_inherits_project_despite_unrelated_execution_directory(self):
        project = self.projects.create('HoldCo', str(self.child))
        creator = self.thread(self.root, workspace_project_id=project['id'])
        worker = AppControlWorker(self.sessions)
        self.addCleanup(worker.close)
        control = AppControl(self.store)
        request = control.request('create', creator, {'cwd': str(self.outside), 'mode': 'orchestration', 'prompt': 'Inspect the work', 'subscribe': False}, request_id='inherited-child')
        worker.process_once()
        receipt = control.status(request['request_id'])
        self.assertEqual(receipt['status'], 'completed', receipt)
        identity = receipt['result']['session_id']
        self.assertEqual(self.read(identity)['workspace_project_id'], project['id'])
        self.assertEqual(self.read(identity)['workspace_project_source'], 'inherited')
        self.projects.open(str(self.outside))
        self.assertEqual(self.read(identity)['workspace_project_id'], project['id'])

    def test_forks_inherit_membership_and_external_reregistration_preserves_explicit_choice(self):
        project = self.projects.create('HoldCo', str(self.child))
        identity = self.thread(self.root, workspace_project_id=project['id'])
        fork = self.sessions.fork_work_thread(identity)['thread_id']
        self.assertEqual(self.read(fork)['workspace_project_id'], project['id'])
        self.store.register(session_id=identity, client='codex', cwd=str(self.outside))
        self.assertEqual(self.read(identity)['workspace_project_id'], project['id'])

    def test_names_roots_rename_ambiguity_and_invalid_assignment_are_atomic(self):
        project = self.projects.create('HoldCo', str(self.child))
        for reference in (project['id'], 'holdco', str(self.child)):
            self.assertEqual(self.projects.get(reference)['id'], project['id'])
        identity = self.thread()
        with self.assertRaises(CoordinationError):
            self.store.threads.update(identity, title='Must not persist', workspace_project_id='missing')
        self.assertNotEqual(self.read(identity)['title'], 'Must not persist')
        self.projects.rename(project['id'], 'Campaigns')
        self.assertEqual(self.projects.get('Campaigns')['id'], project['id'])
        self.projects.create('Campaigns', str(self.outside))
        with self.assertRaises(CoordinationError):
            self.projects.get('Campaigns')

    def test_deleting_project_clears_membership_and_cascades_roots(self):
        project = self.projects.open(str(self.root))
        identity = self.thread()
        with self.store._connection() as db:
            db.execute('DELETE FROM workspace_projects WHERE id=?', (project['id'],))
            self.assertEqual(db.execute('SELECT COUNT(*) FROM workspace_project_roots').fetchone()[0], 0)
        self.assertIsNone(self.read(identity)['workspace_project_id'])

    def test_terminal_delegate_inherits_creator_project(self):
        project = self.projects.create('HoldCo', str(self.child))
        parent = self.thread(self.root, workspace_project_id=project['id'])
        self.store.register(session_id='delegate', client='codex', cwd=str(self.outside))
        declaration = self.store.create_delegation(parent_session_id=parent, cwd=str(self.outside),
            scopes=['file.py'], instructions='Validate', mode='reviewed')
        self.store.attach_delegation(declaration['delegation_id'], 'delegate')
        self.assertEqual(self.read('delegate')['workspace_project_id'], project['id'])
        self.assertEqual(self.read('delegate')['workspace_project_source'], 'inherited')

    def test_cli_creates_renames_lists_and_assigns_without_changing_groups(self):
        from agent_coord.cli import _parser, run
        # CLI parsing and execution share the runtime-owned store.
        parse = _parser()
        project = run(parse.parse_args(['workspace-project', 'create', '--name', 'HoldCo', '--cwd', str(self.child)]), store=self.store)
        identity = self.thread()
        result = run(parse.parse_args(['thread', 'update', '--session-id', identity, '--workspace-project', 'HoldCo']), store=self.store)
        self.assertEqual(result['workspace_project_id'], project['id'])
        self.assertEqual(result['cwd'], str(self.root))
        renamed = run(parse.parse_args(['workspace-project', 'rename', project['id'], '--name', 'Campaigns']), store=self.store)
        self.assertEqual(renamed['name'], 'Campaigns')
        self.assertEqual(len(run(parse.parse_args(['workspace-project', 'list']), store=self.store)), 1)

    def test_http_opens_only_selected_projects_and_search_uses_membership(self):
        from agent_coord.ui import make_ui_server
        a = self.projects.open(str(self.root))
        b = self.projects.create('HoldCo', str(self.child))
        identity = self.thread(self.root, name='Campaign keyword', workspace_project_id=b['id'])
        server = make_ui_server(self.store, port=0, browser_sessions=self.sessions)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(worker.join)
        self.addCleanup(server.shutdown)
        url = f'http://127.0.0.1:{server.server_port}/api/browser/'
        with urllib.request.urlopen(url + 'workspace-projects') as response:
            self.assertEqual(len(json.load(response)['data']), 2)
        for project, expected in ((a, []), (b, [identity])):
            query = urllib.parse.urlencode({'q': 'keyword', 'scope': 'all', 'workspace_project_id': project['id']})
            with urllib.request.urlopen(url + 'search?' + query) as response:
                self.assertEqual([row['thread_id'] for row in json.load(response)['items']], expected)
