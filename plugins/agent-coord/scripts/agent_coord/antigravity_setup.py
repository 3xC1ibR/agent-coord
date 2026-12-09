"""Install, resolve and authenticate Google's official Antigravity ACP runtime.

Ribbon Field prefers the installed ``agy`` CLI (1.5.0 or later), launched as
``agy acp`` against Ribbon Field's private profile. The managed standalone ACP
server from the official ACP registry remains the fallback for machines
without that CLI. Both runtimes keep the conversation stores, OAuth token,
hooks and skills under ``providers/antigravity/profile``: ``agy acp`` receives
the profile through ``--gemini-dir`` and ``--app-data-dir antigravity-acp``,
the standalone server through ``GEMINI_HOME``. Their conversation databases
share one schema, so saved sessions resume across either runtime.

Runtime layout and launch environment were checked against T3 Code's
antigravityRelease.ts and antigravityAuthSupport.ts (2026-10-11) and against
``agy acp --help`` 1.5.16 (2026-12-02).
No Google credentials are read or copied by Ribbon Field.
"""
from __future__ import annotations

import hashlib
import os
import platform
import re
import shutil
import subprocess
import tempfile
import threading
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path

from .store import CoordinationError

VERSION = "1.5.2"
REGISTRY = "https://github.com/agentclientprotocol/registry/blob/main/antigravity-acp/agent.json"
# Official Google archives, SHA-256, archive size and uncompressed member sizes
# (server, harness), pinned to the registry's 1.5.2 release.
RELEASES = {
    ("Darwin", "arm64"): ("macos", "darwin-arm64", "123a16d5c40a8ac99e20f01a62b68dd860fd96b1c528dfb8eaa37ca8733d4845", 100309778, 179921328, 129208672),
    ("Darwin", "x86_64"): ("macos", "darwin-x86_64", "92addb5580577b5356d35484d72d1a113d9c5312ad766bcb304983aa8e3fbb06", 106351992, 184312784, 134350320),
    ("Linux", "x86_64"): ("linux", "linux-x86_64", "99dd8612450805011619d7b8447ce374c289e00549d8557f36790e1dd6256852", 273964075, 714384320, 139194456),
    ("Linux", "arm64"): ("linux", "linux-arm64", "e729e05ef54ef0763e48900032466b47fa7c9939cde257f93ba49410ab577acb", 264270419, 721649155, 132598576),
    ("Windows", "x86_64"): ("windows", "windows-x86_64", "5cbadd4f4df698572473d8890fc26ec2dc1724501f06e3a963941daec2bd21d6", 105407645, 58368800, 155357336),
    ("Windows", "arm64"): ("windows", "windows-arm64", "8a4b2ea8df2ffefae33309348752e9119d21a6d36090c0eb48631c2e8f5781ab", 108049351, 65130848, 146707096),
}
# ``agy acp`` first shipped in 1.5.0, together with mid-turn steering.
CLI_MINIMUM_VERSION = (1, 5, 0)
STEERING_MINIMUM_VERSION = (1, 5, 0)
# agy acp dispatches /compact from this release onward.
COMPACTION_MINIMUM_VERSION = (1, 5, 22)
APP_DATA_DIRECTORY = "antigravity-acp"


def provider_directory(store):
    return store.database_path.parent / "providers" / "antigravity"


def executable_names():
    return ("agy_acp_server.exe", "localharness_external.exe") if os.name == "nt" else ("agy_acp_server.par", "localharness_external")


def parse_version(text):
    """Return the first dotted numeric version in ``text`` as a tuple."""
    match = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", str(text or ""))
    if not match:
        return None
    return tuple(int(part or 0) for part in match.groups())


def supports_steering(version):
    parsed = parse_version(version) if not isinstance(version, tuple) else version
    return parsed is not None and parsed >= STEERING_MINIMUM_VERSION


def supports_native_compaction(version):
    parsed = parse_version(version) if not isinstance(version, tuple) else version
    return parsed is not None and parsed >= COMPACTION_MINIMUM_VERSION


@dataclass(frozen=True)
class AntigravityRuntime:
    """One resolved ACP runtime: ``cli`` (``agy acp``) or ``server`` (standalone)."""

    kind: str
    binary: Path
    harness: Path | None
    source: str
    version: str | None = None

    @property
    def identity(self):
        return f"{self.kind}:{self.binary}:{self.version or 'unknown'}"

    def command(self, profile, *, skip_permissions=False):
        if self.kind == "cli":
            command = [str(self.binary), "acp", "--gemini-dir", str(profile), "--app-data-dir", APP_DATA_DIRECTORY]
            # agy acp has no native YOLO session mode; it is a process option.
            if skip_permissions:
                command.append("--dangerously-skip-permissions")
            return command
        import sys
        return [str(self.binary)] + (["--uid="] if sys.platform.startswith("linux") else [])


_version_cache = {}
_version_lock = threading.Lock()


def cli_version(binary):
    """Return ``agy --version`` output, cached by path, size and modification time."""
    path = Path(binary)
    try:
        stat = path.stat()
    except OSError:
        return None
    key = (str(path), stat.st_size, stat.st_mtime_ns)
    with _version_lock:
        if key in _version_cache:
            return _version_cache[key]
    try:
        completed = subprocess.run([str(path), "--version"], capture_output=True, text=True, timeout=15,
                                   stdin=subprocess.DEVNULL, check=False)
        output = (completed.stdout or "") + (completed.stderr or "")
        parsed = parse_version(output) if completed.returncode == 0 else None
        version = ".".join(str(part) for part in parsed) if parsed else None
    except (OSError, subprocess.SubprocessError):
        version = None
    with _version_lock:
        _version_cache[key] = version
    return version


def _executable(path):
    return path.is_file() and os.access(path, os.X_OK)


def _server_runtime(binary, source, version=None):
    _, harness_name = executable_names()
    binary = Path(binary).expanduser().resolve()
    helper = binary.with_name(harness_name)
    if not all(_executable(p) for p in (binary, helper)):
        raise CoordinationError("Antigravity needs an executable ACP server and matching localharness_external in the same directory. Run agent-coord antigravity install or set AGENT_COORD_ANTIGRAVITY_BIN.")
    return AntigravityRuntime("server", binary, helper, source, version)


def installed_cli():
    """Return the first installed agy CLI that supports agy acp, or None.

    Every candidate is version-checked, so an outdated agy earlier on PATH
    does not hide a supported ~/.local/bin/agy.
    """
    seen = set()
    names = ("agy.exe", "agy") if os.name == "nt" else ("agy",)
    directories = [Path(entry) for entry in os.environ.get("PATH", "").split(os.pathsep) if entry]
    candidates = [directory / name for directory in directories for name in names]
    for candidate in (*candidates, Path.home() / ".local/bin/agy"):
        if not _executable(Path(candidate)):
            continue
        path = Path(candidate).expanduser().resolve()
        if path in seen:
            continue
        seen.add(path)
        parsed = parse_version(cli_version(path))
        if parsed is not None and parsed >= CLI_MINIMUM_VERSION:
            return path
    return None


def _managed_versions(store):
    root = provider_directory(store) / "runtime"
    executable, _ = executable_names()
    found = []
    try:
        for entry in root.iterdir():
            version = parse_version(entry.name)
            if version and (entry / executable).is_file():
                found.append((version, entry.name, entry / executable))
    except OSError:
        return []
    # The pinned version first, then any older installation that still works.
    return [item[1:] for item in sorted(found, key=lambda item: (item[1] != VERSION, tuple(-p for p in item[0])))]


def server_signed_in(store):
    """Whether the standalone server has a saved login in the private profile."""
    return (provider_directory(store) / "profile" / APP_DATA_DIRECTORY / "acp_token.json").is_file()


def resolve_runtime(store, *, server_only=False):
    """Resolve the ACP runtime: configured, installed agy CLI, then managed server.

    ``server_only`` skips the installed CLI, for example while it is signed
    out and a signed-in standalone server can still resume conversations. An
    explicitly configured runtime is always used.
    """
    executable, harness_name = executable_names()
    configured = os.environ.get("AGENT_COORD_ANTIGRAVITY_BIN")
    if configured:
        path = Path(configured).expanduser().resolve()
        if path.name.startswith("agy_acp_server"):
            return _server_runtime(path, "configured")
        if not _executable(path):
            raise CoordinationError(f"AGENT_COORD_ANTIGRAVITY_BIN is not an executable: {path}")
        version = cli_version(path)
        parsed = parse_version(version)
        if parsed is None and path.with_name(harness_name).is_file():
            # A renamed standalone server: no agy version, its harness beside it.
            return _server_runtime(path, "configured")
        if parsed is None or parsed < CLI_MINIMUM_VERSION:
            raise CoordinationError(
                f"AGENT_COORD_ANTIGRAVITY_BIN must be agy {'.'.join(map(str, CLI_MINIMUM_VERSION))} or later "
                "(for agy acp) or an agy_acp_server binary.")
        return AntigravityRuntime("cli", path, None, "configured", version)
    cli = None if server_only else installed_cli()
    if cli is not None:
        return AntigravityRuntime("cli", cli, None, "installed", cli_version(cli))
    for version, path in _managed_versions(store):
        try:
            return _server_runtime(path, "managed", version)
        except CoordinationError:
            continue
    discovered = shutil.which(executable)
    if discovered:
        return _server_runtime(discovered, "path")
    raise CoordinationError("Antigravity is not installed. Install the agy CLI (1.5.0 or later), or run agent-coord antigravity install, then agent-coord antigravity login on this machine.")


def install_runtime(store):
    machine = {"aarch64": "arm64", "AMD64": "x86_64"}.get(platform.machine(), platform.machine())
    release = RELEASES.get((platform.system(), machine))
    if not release:
        raise CoordinationError("No managed Antigravity runtime is available for this platform. See " + REGISTRY)
    folder, target, digest, size, binary_size, harness_size = release
    root = provider_directory(store) / "runtime"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    destination = root / VERSION
    names = dict(zip(executable_names(), (binary_size, harness_size)))
    if destination.exists():
        if all((destination / name).is_file() and (destination / name).stat().st_size == count for name, count in names.items()):
            return {"status": "installed", "version": VERSION, "path": str(destination / executable_names()[0])}
        raise CoordinationError(f"The Antigravity installation at {destination} is incomplete. Move it aside and retry installation.")
    if shutil.disk_usage(root).free < size + binary_size + harness_size + 512 * 1024 * 1024:
        raise CoordinationError("Not enough free disk space to install Antigravity.")
    url = f"https://dl.google.com/agy-extensions/releases/{folder}/agy-acp-server-{VERSION}-{target}.zip"
    try:
        with tempfile.TemporaryDirectory(prefix=".install-", dir=root) as temporary:
            staging = Path(temporary)
            archive = staging / "download.zip"
            checksum, received = hashlib.sha256(), 0
            with urllib.request.urlopen(url, timeout=60) as response, archive.open("xb") as output:
                while chunk := response.read(1024 * 1024):
                    received += len(chunk)
                    if received > size:
                        raise CoordinationError("Antigravity download exceeds the pinned release size.")
                    checksum.update(chunk)
                    output.write(chunk)
            if received != size or checksum.hexdigest() != digest:
                raise CoordinationError("Antigravity download failed its SHA-256 or size check; nothing was installed.")
            pair = staging / "runtime"
            pair.mkdir(mode=0o700)
            with zipfile.ZipFile(archive) as source:
                members = source.infolist()
                if len(members) != 2 or {m.filename for m in members} != set(names):
                    raise CoordinationError("Antigravity archive contains unexpected members.")
                for member in members:
                    kind = (member.external_attr >> 16) & 0o170000
                    if member.file_size != names[member.filename] or kind not in (0, 0o100000) or member.flag_bits & 1:
                        raise CoordinationError("Antigravity archive contains an unsafe or incorrectly sized member.")
                    path = pair / member.filename
                    with source.open(member) as input_file, path.open("xb") as output:
                        shutil.copyfileobj(input_file, output)
                    path.chmod(0o755)
            # Publish the complete pair atomically; never replace an in-use version.
            pair.rename(destination)
    except (OSError, urllib.error.URLError, zipfile.BadZipFile) as exc:
        raise CoordinationError(f"Could not install Antigravity: {exc}") from exc
    return {"status": "installed", "version": VERSION, "path": str(destination / executable_names()[0])}


def run_setup(store, operation):
    from .antigravity import AntigravityConnection, authenticate
    if operation == "install":
        return install_runtime(store)
    if operation == "status":
        try:
            runtime = resolve_runtime(store)
        except CoordinationError as exc:
            return {"installed": False, "message": str(exc)}
        result = {"installed": True, "path": str(runtime.binary), "runtime": runtime.kind,
                  "source": runtime.source, "version": runtime.version}
        if runtime.kind == "cli":
            # agy acp uses the agy CLI login in the login Keychain.
            result["credentials"] = "agy CLI login (Keychain)"
        else:
            result["saved_login"] = server_signed_in(store)
        return result
    import sys
    import webbrowser
    def authorize(url):
        print("Complete Google sign-in in your browser:\n" + url, file=sys.stderr, flush=True)
        webbrowser.open(url)
    connection = AntigravityConnection(store, lambda event: None,
        {"cwd": str(provider_directory(store)), "authorize": authorize})
    try:
        connection.initialize()
        authenticate(connection, explicit=True)
        # Authentication alone does not establish subscription/account access.
        session = connection.request("session/new", {"cwd": str(provider_directory(store)), "mcpServers": []})
        return {"status": "authenticated", "models": model_catalog(session)}
    finally:
        connection.close()


def _model_option(session):
    return next((item for item in session.get("configOptions", []) or [] if item.get("id") == "model" or item.get("category") == "model"), {})


def _config_model_values(session):
    values = []
    for entry in _model_option(session).get("options", []):
        values.extend([entry] if "value" in entry else entry.get("options", []))
    return values


def _available_models(session):
    models = session.get("models")
    entries = models.get("availableModels") if isinstance(models, dict) else None
    return [entry for entry in entries or [] if isinstance(entry, dict) and isinstance(entry.get("modelId"), str) and entry["modelId"]]


def current_model(session):
    """Return the session's selected model in the catalog's identifier space."""
    models = session.get("models")
    if _available_models(session) and isinstance(models, dict) and models.get("currentModelId"):
        return models["currentModelId"]
    return _model_option(session).get("currentValue")


def config_model_values(session):
    return {entry["value"] for entry in _config_model_values(session) if isinstance(entry.get("value"), str)}


def model_catalog(session):
    """Return selectable models.

    ACP 1.3.0 lists combined model and thinking-level identifiers (for example
    ``gemini-4-neon-high``) as model configuration values. agy acp 1.5 lists
    base models there with a separate thinking-level option, while its
    ``models.availableModels`` keeps the combined identifiers that saved Ribbon
    Field conversations use. Prefer that list when the runtime provides it.
    """
    available = _available_models(session)
    if available:
        current = current_model(session)
        return [{"model": entry["modelId"], "displayName": entry.get("name") or entry["modelId"],
                 "isDefault": entry["modelId"] == current,
                 "supportedReasoningEfforts": [], "defaultReasoningEffort": None} for entry in available]
    option = _model_option(session)
    return [{"model": entry["value"], "displayName": entry.get("name", entry["value"]),
             "isDefault": entry["value"] == option.get("currentValue"),
             "supportedReasoningEfforts": [], "defaultReasoningEffort": None} for entry in _config_model_values(session)]
