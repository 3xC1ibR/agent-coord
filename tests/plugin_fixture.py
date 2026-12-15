"""A private installation for tests that register persistent command paths."""
import json
from pathlib import Path
import shutil
import sys


def install_test_commands(home: Path) -> Path:
    # A worktree is transient, so registered commands must outlive its path.
    # Supply the two entry points without copying the entire backend per test.
    scripts = Path(__file__).resolve().parents[1] / "plugins/agent-coord/scripts"
    resources = home / "Applications/Ribbon Field.app/Contents/Resources"
    backend = resources / "backend"
    backend.mkdir(parents=True)
    (resources / "backend.json").write_text(json.dumps({"python": sys.executable}))
    for command in ("agent-coord", "agent-coord-hook"):
        shutil.copy2(scripts / command, backend / command)
    (backend / "agent_coord").symlink_to(scripts / "agent_coord", target_is_directory=True)
    return backend
