#!/usr/bin/env bash
# WSL verification after migration. Run inside ~/work/local-tools-portal.

set -euo pipefail

cd ~/work/local-tools-portal

echo "=== 1. git diff --check ==="
git diff --check

echo "=== 2. CLI unit tests ==="
.venv/bin/python -m unittest tests.test_blacklake_process_export -v

echo "=== 3. Manifest and docs consistency ==="
.venv/bin/python -m unittest tests.test_script_manifest tests.test_docs_consistency -v

echo "=== 4. Script CLI help ==="
.venv/bin/python tool_library/scripts/小工单/黑湖三表导出.py --help

echo "=== 5. run_local_checks: functional module ==="
.venv/bin/python deploy/run_local_checks.py tests.test_blacklake_process_export -v

echo "=== 6. run_local_checks: manifest module ==="
.venv/bin/python deploy/run_local_checks.py tests.test_script_manifest -v

echo "=== 7. run_local_checks: docs consistency module ==="
.venv/bin/python deploy/run_local_checks.py tests.test_docs_consistency -v

echo "=== All WSL verification commands completed ==="
