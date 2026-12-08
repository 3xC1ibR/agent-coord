"""Disposable browser fixture for exclusive Project membership; never starts providers."""
import json
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'plugins/agent-coord/scripts'), str(ROOT / 'tests')]
from agent_coord.store import CoordinationStore
from agent_coord.codex_app_server import BrowserSessions
from agent_coord.ui import make_ui_server
from agent_coord import supervision
from test_codex_app_server import FakeCodex


def main():
    with tempfile.TemporaryDirectory(prefix='workspace-project-verification-') as directory:
        root = Path(directory).resolve()
        child, outside, specific = [root / name for name in ('holdco', 'outside', 'specific')]
        for path in (child, outside, specific):
            path.mkdir()
        store = CoordinationStore(root / 'state.sqlite3')
        projects = store.threads.workspace_projects
        parent = projects.create('projects', str(root))
        holdco = projects.create('HoldCo', str(child))
        sessions = BrowserSessions(store, rpc_factory=FakeCodex)
        identities = {}
        for name, cwd, project in [('Project planning', root, parent), ('HoldCo campaign', child, holdco),
                ('HoldCo arbitrary directory', outside, holdco), ('Automatic child', specific, None),
                ('Project family', root, parent), ('Other Project agent', child, holdco), ('Closed Project agent', child, holdco)]:
            body = {'cwd': str(cwd), 'name': name}
            if project:
                body['workspace_project_id'] = project['id']
            identity = sessions.create(body)['session']['thread_id']
            identities[name] = identity
            store.threads.capture_request(identity, 'Inspect the campaign and report the result.')
            store.threads.checkpoint(identity, {'phase': 'planning', 'summary': 'Campaign review is ready.', 'next_step': None})
        supervision.attach(store, parent=identities['Project family'],
            thread_ids=[identities[name] for name in ['Other Project agent', 'Closed Project agent']],
            request_id='project-family-fixture', reason='Verify family counts across exclusive Projects.')
        store.threads.update(identities['Closed Project agent'], attention='archived')
        group = store.threads.organization.create_project('Campaign', str(root))
        store.threads.update(identities['HoldCo arbitrary directory'], project_id=group['id'])
        server = make_ui_server(store, port=0, browser_sessions=sessions)
        print(json.dumps({'url': f'http://127.0.0.1:{server.server_port}', 'root': str(root),
            'holdco': str(child), 'outside': str(outside), 'specific': str(specific),
            'projects': parent, 'campaign': holdco, 'threads': identities, 'group': group}), flush=True)
        try:
            server.serve_forever()
        finally:
            server.server_close()
            sessions.close()


if __name__ == '__main__':
    main()
