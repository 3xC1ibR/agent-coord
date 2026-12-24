"""Expose installed skills inside the private ACP profile's readable paths.

Snapshots contain real files, including skill resources, rather than links out
of Antigravity's workspace. Immutable directories preserve the resources used
by other conversations when an installed skill changes.

Each use of an existing snapshot or catalog renews its modification time, so
``provider_retention`` can tell recently used snapshots from abandoned ones. A
conversation records the context it was given; when retention has removed it,
the next turn receives the current catalog instead (see ``refresh_notice``).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import textwrap
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .antigravity_setup import provider_directory
from .context import cli_path
from .store import CoordinationError


@dataclass(frozen=True)
class SkillContext:
    coordination_skill: Path
    catalog: Path

    @property
    def guidance(self):
        return (
            f"Skill catalog relative to the coordination skill directory: ../../{self.catalog.name}. "
            "Use agent-coord schedule create --mode self for timed wakes. Native schedule is unavailable. "
            "A background run_command blocks turn completion and wakeups until it exits. "
            "Resolve it before finishing. Use manage_task to stop a hung command and verify its outcome."
        )

    @property
    def available(self):
        return self.coordination_skill.is_file() and self.catalog.is_file()

    def record(self):
        return {"coordination_skill": str(self.coordination_skill), "catalog": str(self.catalog)}

    @classmethod
    def from_record(cls, value):
        """The context a conversation saved, or None for a missing or malformed record."""
        if not isinstance(value, dict):
            return None
        skill, catalog = value.get("coordination_skill"), value.get("catalog")
        if not isinstance(skill, str) or not isinstance(catalog, str) or not skill or not catalog:
            return None
        return cls(Path(skill), Path(catalog))


def refresh_notice(context):
    """Tell a resumed conversation where its skills are now; earlier paths may no longer exist."""
    return (f"Skill paths changed. Read the coordination skill at {context.coordination_skill} "
            "instead of any earlier skill path. " + context.guidance)


def _mark_used(path):
    """Renew the modification time that retention reads as the last use.

    False means the entry is gone (retention removed it), so the caller
    publishes it again. Retention restores an entry renewed while it was being
    discarded, so a True result always names an entry that remains.
    """
    try:
        os.utime(path, follow_symlinks=False)
    except FileNotFoundError:
        return False
    except OSError:
        pass
    return os.path.lexists(path)


def _metadata(path):
    lines = path.read_text(encoding="utf-8").splitlines()
    values = {}
    if lines and lines[0].strip() == "---":
        key = None
        for line in lines[1:]:
            if line.strip() == "---":
                break
            if line[:1].isspace() and key:
                values[key] += " " + line.strip()
            elif ":" in line:
                key, value = line.split(":", 1)
                key = key.strip()
                values[key] = "" if value.strip() in {"|", ">", "|-", ">-"} else value.strip().strip("\"'")
            else:
                key = None
    return values.get("name") or path.parent.name, " ".join(values.get("description", "").split())[:1000]


def _snapshot(source, destination):
    """Hash outside database scopes and publish a complete resource tree."""
    files, skills = [], []
    ignored = {".git", ".venv", "__pycache__", "node_modules", ".DS_Store"}

    def collect(directory, relative, ancestors):
        resolved = directory.resolve()
        if resolved in ancestors:
            raise CoordinationError(f"Skill resources contain a directory link cycle: {directory}")
        for path in sorted(directory.iterdir()):
            if path.name in ignored:
                continue
            target = relative / path.name
            if path.is_dir():
                collect(path, target, ancestors | {resolved})
            elif path.is_file():
                files.append((target, path.read_bytes(), path.stat().st_mode & 0o777))

    for directory in sorted(source.iterdir()) if source.is_dir() else []:
        definition = directory / "SKILL.md"
        if directory.is_dir() and definition.is_file():
            name, description = _metadata(definition)
            skills.append((name, description, directory.name))
            collect(directory, Path(directory.name), set())
    digest = hashlib.sha256()
    for relative, content, mode in files:
        header = json.dumps([str(relative), len(content), mode]).encode("utf-8")
        digest.update(len(header).to_bytes(8, "big"))
        digest.update(header)
        digest.update(content)
    target = destination / digest.hexdigest()
    if not (target.is_dir() and _mark_used(target)):
        destination.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.TemporaryDirectory(prefix=".staging-", dir=destination) as temporary:
            staging = Path(temporary) / "skills"
            staging.mkdir(mode=0o700)
            for relative, content, mode in files:
                path = staging / relative
                path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                path.write_bytes(content)
                path.chmod(mode)
            try:
                staging.rename(target)
            except OSError:
                if not target.is_dir():
                    raise
                # A concurrent connection published this same complete snapshot.
    return target, [(name, description, target / folder / "SKILL.md") for name, description, folder in skills]


def prepare_skills(store, cwd, *, home=None, bundled=None):
    """Catalog workspace, personal, native global, and bundled skills."""
    home = Path.home() if home is None else Path(home)
    bundled = cli_path().parent.parent / "skills" if bundled is None else Path(bundled)
    workspace = Path(cwd)
    destination = provider_directory(store) / "profile/antigravity-acp/skill-snapshots"
    sources = [workspace / ".agents/skills", workspace / ".gemini/skills",
               home / ".agents/skills", home / ".gemini/config/skills", bundled]
    inventory, bundle_snapshot = {}, None
    try:
        for source in sources:
            snapshot, entries = _snapshot(source, destination)
            if source == bundled:
                bundle_snapshot = snapshot
            for name, description, path in entries:
                inventory.setdefault(name, (description, path))
    except (OSError, UnicodeError) as exc:
        raise CoordinationError(f"Cannot prepare Antigravity skills: {exc}") from exc
    coordination = bundle_snapshot / "agent-coordination/SKILL.md"
    if not coordination.is_file():
        raise CoordinationError(f"The bundled agent-coordination skill is missing: {bundled}. Reinstall Ribbon Field.")
    # Long private snapshot prefixes are identical across dozens of skills.
    # Name each root once, keeping each entry directly resolvable on disk.
    groups = {}
    for name in sorted(inventory, key=str.casefold):
        description, path = inventory[name]
        sentence = re.split(r"(?<=[.!?])\s+", description, maxsplit=1)[0]
        summary = textwrap.shorten(sentence, width=88, placeholder="…")
        groups.setdefault(path.parent.parent, []).append(f"- {name}: {summary} ({path.parent.name}/SKILL.md)")
    lines = ["Read a named skill from its listed directory before acting. Resolve its resources relative to SKILL.md."]
    for root, entries in groups.items():
        lines.extend([f"Directory: {root.relative_to(destination)}", *entries])
    contents = "\n".join(lines).encode("utf-8")
    catalog = destination / f"catalog-{hashlib.sha256(contents).hexdigest()}.txt"
    if not (catalog.is_file() and _mark_used(catalog)):
        with tempfile.TemporaryDirectory(dir=destination) as temporary:
            staged = Path(temporary) / "catalog.txt"
            staged.write_bytes(contents)
            staged.replace(catalog)
    return SkillContext(coordination, catalog)
