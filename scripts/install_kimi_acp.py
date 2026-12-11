#!/usr/bin/env python3
"""Install the pinned, application-owned Kimi ACP engine without replacing the terminal CLI."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import selectors
import subprocess
import sys
import tarfile
import tempfile
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "plugins/agent-coord/scripts"))
from agent_coord.kimi_config import revision
from agent_coord.kimi_setup import resolve_runtime

COMMIT = "a8f643ad2e7f197d6ec4409b7cdad8a544afad86"
ARCHIVE_SHA256 = "5d459b8872e5fe1f1401fa7412abdf85d909ced42e29c370793390dc96b73604"
SOURCE = ROOT / "integrations/kimi-acp"


def build(directory, archive):
    with tempfile.TemporaryDirectory(dir=directory) as temporary:
        staging = Path(temporary)
        if archive is None:
            archive = staging / "source.tgz"
            url = f"https://codeload.github.com/MoonshotAI/kimi-code/tar.gz/{COMMIT}"
            with urllib.request.urlopen(url, timeout=60) as response, archive.open("wb") as output:
                shutil.copyfileobj(response, output)
        if hashlib.sha256(archive.read_bytes()).hexdigest() != ARCHIVE_SHA256:
            raise ValueError("Kimi source archive checksum mismatch.")
        with tarfile.open(archive, "r:gz") as source:
            source.extractall(staging, filter="data")
        tree = staging / ("kimi-code-" + COMMIT)
        subprocess.run(["git", "apply", str(SOURCE / "conditional-steering.patch")], cwd=tree, check=True)
        acp = tree / "packages/acp-server"
        shutil.copy2(SOURCE / "conditional-steering.ts", acp / "src")
        for name in ("ribbon-field-acp.ts", "verify-steering.ts"):
            shutil.copy2(SOURCE / name, acp)
        shutil.copytree(SOURCE / "toolchain", tree / "build-tools")
        subprocess.run(["npm", "ci", "--no-fund", "--no-audit"], cwd=tree / "build-tools", check=True)
        binaries = tree / "build-tools/node_modules/.bin"
        environment = {**os.environ, "PATH": str(binaries) + os.pathsep + os.environ["PATH"], "CI": "true"}
        subprocess.run([str(binaries / "pnpm"), "--filter", "@moonshot-ai/acp-server...", "--filter",
                        "@moonshot-ai/monorepo", "install", "--frozen-lockfile", "--ignore-scripts",
                        "--child-concurrency=1", "--network-concurrency=6"], cwd=tree, env=environment, check=True)
        return tree.rename(directory / "engine")


def command(root):
    return [str(root / "build-tools/node_modules/node/bin/node"), "--import",
            (root / "node_modules/tsx/dist/loader.mjs").as_uri(), "--import",
            (root / "build/register-raw-text-loader.mjs").as_uri(), str(root / "packages/acp-server/ribbon-field-acp.ts")]


def verify(root):
    with tempfile.TemporaryDirectory() as home:
        environment = {**os.environ, "HOME": home, "KIMI_CODE_HOME": home, "TSX_TSCONFIG_PATH": str(root / "tsconfig.base.json")}
        requests = [
            {"id": 1, "method": "initialize", "params": {"protocolVersion": 1, "clientCapabilities": {}}},
            {"id": 2, "method": "_ribbon/steer", "params": {"sessionId": "absent", "requestId": "input-2",
             "expectedRequestId": "input-1", "input": [{"type": "text", "text": "check"}]}},
        ]
        fixture = command(root)[:-1] + [str(root / "packages/acp-server/verify-steering.ts")]
        subprocess.run(fixture, cwd=root, env=environment, check=True, timeout=60)
        with subprocess.Popen(command(root), cwd=root, env=environment, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
            try:
                with selectors.DefaultSelector() as selector:
                    selector.register(child.stdout, selectors.EVENT_READ)
                    for req in requests:
                        child.stdin.write((json.dumps({"jsonrpc": "2.0", **req}) + "\n").encode())
                        child.stdin.flush()
                        if not selector.select(60):
                            raise ValueError("Kimi owner did not complete the protocol check.")
                        reply = json.loads(child.stdout.readline())
                        result = reply.get("result", {})
                        if reply.get("id") != req["id"] or (req["id"] == 1 and
                                result.get("agentCapabilities", {}).get("_meta", {}).get("ribbon-field/conditional-steer") != 1
                                or req["id"] == 2 and result.get("accepted") is not False):
                            raise ValueError("Kimi owner did not confirm conditional steering.")
            finally:
                child.terminate()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, help="Use the verified upstream source archive already on disk.")
    args = parser.parse_args()
    runtime = Path(resolve_runtime())
    version = subprocess.check_output([str(runtime), "--version"], text=True, timeout=15).strip().split()
    if "2.7.3" not in version:
        parser.error("The installed terminal CLI must be version 2.7.3.")
    digest = hashlib.sha256(ARCHIVE_SHA256.encode())
    for source in sorted(file for file in SOURCE.rglob("*") if file.is_file()):
        digest.update(source.read_bytes())
    base = Path.home() / ".local/share/agent-coord/kimi-acp"
    directory = base / digest.hexdigest()
    directory.mkdir(parents=True, exist_ok=True)
    with (base / "installation.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        root = directory / "engine"
        if not root.is_dir():
            build(directory, args.archive)
        verify(root)
        with tempfile.NamedTemporaryFile("w", dir=base, delete=False) as out:
            json.dump({"engine": str(root), "cli": revision(runtime), "version": "2.7.3"}, out)
        os.replace(out.name, base / "installed.json")
    print("Verified the Kimi 2.7.3 ACP execution owner.")


if __name__ == "__main__":
    main()
