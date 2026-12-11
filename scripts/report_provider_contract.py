"""Summarize executed provider contract scenarios and their capability assertions."""
import argparse
from collections import Counter
import json
from pathlib import Path
import re


PROVIDERS = {"codex", "claude", "antigravity", "muse", "kimi"}
CASE = re.compile(r"test_provider_contract\.ProviderContract\.test_(\d+)_(.+)_(codex|claude|antigravity|muse|kimi)(?: |$)")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("test_report", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    data = json.loads(args.test_report.read_text())
    cases = {}
    for identity, status, _ in data["events"]:
        match = CASE.match(identity)
        if not match:
            continue
        number, scenario, provider = match.groups()
        row = cases.setdefault((int(number), provider), {"provider": provider, "number": int(number), "scenario": scenario,
                                                        "results": [], "capabilities": {}})
        capability = re.search(r"capability='(offered|declined|unavailable)'", identity)
        if capability and status.startswith("subtest_"):
            counts = row["capabilities"].setdefault(capability[1], Counter())
            counts[status.removeprefix("subtest_")] += 1
        elif not status.startswith("subtest_"):
            row["results"].append(status)
    expected = {(n, provider) for n in range(1, 27) for provider in PROVIDERS}
    passed = sum(row["results"] == ["pass"] for row in cases.values())
    report = {"expected": len(expected), "passed": passed, "failed_or_missing": len(expected) - passed,
              "complete": set(cases) == expected and passed == len(expected),
              "cases": [cases[key] for key in sorted(cases)]}
    args.output.write_text(json.dumps(report, indent=2) + "\n")
    print(f"Provider contract: {passed}/{len(expected)} passed.")
    return 0 if report["complete"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
