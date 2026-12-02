"""Run isolated backend suites. Set ARKHAM_TEST_DATABASE_URL to a disposable test database."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from collections import Counter

ROOT = Path(__file__).resolve().parents[2]


def main():
    if not os.environ.get("ARKHAM_TEST_DATABASE_URL"):
        sys.exit("A disposable PostgreSQL database is required for the full suite.")
    counts = Counter()
    failed = []
    with tempfile.TemporaryDirectory() as directory:
        for package in sorted((ROOT / "packages").glob("arkham-*")):
            targets = sorted(package.glob("test_*.py"))
            if (package / "tests").is_dir():
                targets.append(package / "tests")
            if not targets:
                continue
            print(f"=== {package.name} ===", flush=True)
            report = Path(directory) / (package.name + ".xml")
            # Shards reuse module names and maintain module-level service registries.
            # A fresh interpreter prevents cross-package imports and state leaks.
            outcome = subprocess.run(
                [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-o", "addopts=",
                 "-o", "asyncio_default_fixture_loop_scope=function", "--import-mode=importlib",
                 "-q", "-rs", "--tb=short", f"--junitxml={report}", *map(str, targets)],
                cwd=ROOT, timeout=600,
            )
            if outcome.returncode or not report.exists():
                failed.append(package.name)
            if report.exists():
                for suite in ET.parse(report).iter("testsuite"):
                    for key in ("tests", "failures", "errors", "skipped"):
                        counts[key] += int(suite.get(key, 0))
            counts["packages"] += 1
    print(dict(counts), flush=True)
    if counts["skipped"]:
        sys.exit("The release runtime must exercise every collected test. See skip reasons above.")
    if failed or not counts["tests"]:
        sys.exit("Unsuccessful suites: " + ", ".join(failed))


if __name__ == "__main__":
    main()
