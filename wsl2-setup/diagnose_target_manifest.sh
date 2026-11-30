#!/usr/bin/env bash
# Read-only diagnosis for the failing Target runner test in WSL.
# Run from anywhere in Ubuntu; it cd's to ~/work/local-tools-portal.
# It does NOT modify the project source, tests, dependencies, or git state.

set -uo pipefail

cd ~/work/local-tools-portal || exit 1

echo "=== 0. Project state ==="
pwd
git status --short
git rev-parse --abbrev-ref HEAD

echo ""
echo "=== 1. Interpreter and dependency visibility ==="
.venv/bin/python - <<'PY'
import importlib.metadata
import site
import sys
from pathlib import Path

print("sys.executable:", sys.executable)
print("sys.version:", sys.version.replace("\n", " "))
for name in ("pandas", "openpyxl"):
    try:
        print(f"{name} version:", importlib.metadata.version(name))
    except Exception as exc:
        print(f"{name} version: ERROR {type(exc).__name__}: {exc}")

print("site.getsitepackages():")
try:
    for item in site.getsitepackages():
        print("  ", item)
except Exception as exc:
    print("  ERROR", type(exc).__name__, exc)

print("sys.path site-packages entries:")
for item in sys.path:
    if "site-packages" in item:
        print("  ", item)

try:
    import script_runner
    print("script_runner.SCRIPT_ROOT:", script_runner.SCRIPT_ROOT)
except Exception as exc:
    print("script_runner import ERROR:", type(exc).__name__, exc)
PY

echo ""
echo "=== 2. Filesystem risks under tool_library/scripts ==="
echo "symlinks:"
find tool_library/scripts -type l -print 2>/dev/null || true
echo "pyc files:"
find tool_library/scripts -name '*.pyc' -print 2>/dev/null || true
echo "__pycache__ dirs:"
find tool_library/scripts -type d -name '__pycache__' -print 2>/dev/null || true

echo ""
echo "=== 3. Run failing test and print result.json ==="
cat > /tmp/diagnose_target_manifest_driver.py <<'PY'
import json
import sys
import unittest
from pathlib import Path

# The driver lives in /tmp, so add the project root explicitly.
sys.path.insert(0, str(Path.cwd()))

import script_runner

original_main = script_runner.main


def patched_main(*args, **kwargs):
    result = original_main(*args, **kwargs)
    try:
        result_path = Path(sys.argv[2])
        if not result_path.exists():
            print("result.json NOT FOUND:", result_path)
            return result
        payload = json.loads(result_path.read_text(encoding="utf-8"))
        print("=== result.json summary ===")
        print("ok:", payload.get("ok"))
        print("new_files:", payload.get("new_files"))
        print("stdout:", payload.get("stdout"))
        print("stderr:", payload.get("stderr"))
        print("exception:")
        print(payload.get("exception"))
    except Exception as exc:
        print("ERROR reading result.json:", type(exc).__name__, exc)
    return result


script_runner.main = patched_main

name = (
    "tests.test_script_manifest.ScriptManifestTestCase."
    "test_runner_executes_target_order_check_with_project_venv_dependencies"
)
suite = unittest.defaultTestLoader.loadTestsFromName(name)
result = unittest.TextTestRunner(verbosity=2).run(suite)
sys.exit(0 if result.wasSuccessful() else 1)
PY

.venv/bin/python -B /tmp/diagnose_target_manifest_driver.py
DRIVER_EXIT=$?
echo "diagnostic driver exit: $DRIVER_EXIT"

echo ""
echo "=== 4. Project state after diagnosis ==="
git status --short
echo "Diagnosis finished. Paste the full output to the assistant."
