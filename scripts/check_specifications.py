#!/usr/bin/env python3
"""Model-check the TLA+ specifications in specs/tla against their expected verdicts.

specs/tla/checks.json lists every configuration with the verdict it must
produce. A configuration that documents a known counterexample is expected to
fail with that property; an unexpected pass is reported as loudly as an
unexpected failure, because it means the specification or the code changed.

Requires the everystate model checker (https://github.com/mattzcarey/everystate)
on PATH, or its path in the EVERYSTATE environment variable.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

SPECIFICATIONS = Path(__file__).resolve().parents[1] / "specs/tla"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--workers", type=int, default=2, help="search threads (default 2); liveness is checked on one")
    parser.add_argument("--only", help="run configurations whose name contains this text")
    parser.add_argument("--skip-slow", action="store_true", help="omit configurations that take minutes")
    parser.add_argument("--output", type=Path, help="write the results as JSON")
    arguments = parser.parse_args()
    checker = os.environ.get("EVERYSTATE") or shutil.which("everystate")
    if not checker:
        print("everystate is not installed; set EVERYSTATE or install it on PATH.", file=sys.stderr)
        return 2
    results, failed = [], False
    for check in json.loads((SPECIFICATIONS / "checks.json").read_text()):
        if (arguments.only and arguments.only not in check["config"]) or (arguments.skip_slow and check.get("slow")):
            continue
        command = [checker, "-json", "-workers", str(arguments.workers),
                   "-config", check["config"], check["specification"]]
        started = time.monotonic()
        completed = subprocess.run(command, cwd=SPECIFICATIONS, capture_output=True, text=True)
        lines = [line for line in completed.stdout.splitlines() if line.startswith("{")]
        verdict = json.loads(lines[-1]) if lines else {"status": "error", "name": completed.stderr.strip()[:200]}
        expected = check["expect"]
        matches = verdict.get("status") == expected["status"] and verdict.get("name") == expected.get("name")
        failed |= not matches
        results.append({"config": check["config"], "expected": expected, "status": verdict.get("status"),
                        "name": verdict.get("name"), "generated": verdict.get("generated"),
                        "distinct": verdict.get("distinct"), "depth": verdict.get("depth"),
                        "seconds": round(time.monotonic() - started, 2), "matches": matches})
        found = str(verdict.get("status")) + (f" {verdict['name']}" if verdict.get("name") else "")
        print(f"{'ok  ' if matches else 'FAIL'} {check['config']}: {found}, "
              f"{verdict.get('distinct')} distinct states, {results[-1]['seconds']} s")
        if not matches:
            wanted = expected["status"] + (f" {expected['name']}" if expected.get("name") else "")
            print(f"     expected {wanted}", file=sys.stderr)
    if arguments.output:
        arguments.output.parent.mkdir(parents=True, exist_ok=True)
        arguments.output.write_text(json.dumps(results, indent=2) + "\n")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
