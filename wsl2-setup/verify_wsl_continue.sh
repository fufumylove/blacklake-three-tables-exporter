#!/usr/bin/env bash
# Continue verification after the direct-unittest Target order check failure.
# Run inside ~/work/local-tools-portal on WSL.

set -uo pipefail

cd ~/work/local-tools-portal

echo "=== A. Single Target test under run_local_checks ==="
.venv/bin/python deploy/run_local_checks.py tests.test_script_manifest.ScriptManifestTestCase.test_runner_executes_target_order_check_with_project_venv_dependencies -v
A=$?
echo "run_local_checks single test exit: $A"

echo "=== B. Script help ==="
.venv/bin/python tool_library/scripts/小工单/黑湖三表导出.py --help
B=$?
echo "script help exit: $B"

echo "=== C. run_local_checks: blacklake CLI module ==="
.venv/bin/python deploy/run_local_checks.py tests.test_blacklake_process_export -v
C=$?
echo "run_local_checks CLI exit: $C"

echo "=== D. run_local_checks: manifest module ==="
.venv/bin/python deploy/run_local_checks.py tests.test_script_manifest -v
D=$?
echo "run_local_checks manifest exit: $D"

echo "=== E. run_local_checks: docs consistency module ==="
.venv/bin/python deploy/run_local_checks.py tests.test_docs_consistency -v
E=$?
echo "run_local_checks docs exit: $E"

echo "=== F. git diff --check ==="
git diff --check
F=$?
echo "git diff --check exit: $F"

echo "=== Summary ==="
echo "A single Target=$A, B help=$B, C CLI=$C, D manifest=$D, E docs=$E, F diff=$F"
if [ "$A" -ne 0 ] || [ "$B" -ne 0 ] || [ "$C" -ne 0 ] || [ "$D" -ne 0 ] || [ "$E" -ne 0 ] || [ "$F" -ne 0 ]; then
    echo "At least one check failed. Paste the full output to the assistant."
    exit 1
fi
echo "All continuation checks passed."
