#!/usr/bin/env bash
# Apply the "generate selected tables" change to the current WSL repo.
# Idempotent: copies full files from backup (no duplicate adapter insertion).
# Does not touch git, script_runner.py, app.py, or real samples.

set -euo pipefail

export REPO="${REPO:-$HOME/work/local-tools-portal}"
export BACKUP="${BACKUP:-/mnt/e/workbuddy/spaces/2026_11_25_16-46-41/backup/local-tools-portal-p0}"
export EXPECTED_SHA="ee9f9741e725846b4aa125d742d398855fa4ac59e4cd31ba6ef4f85d75a20a33"

python3 - <<'PY'
import hashlib
import os
import json
from pathlib import Path

repo = Path(os.environ["REPO"])
backup = Path(os.environ["BACKUP"])
expected = os.environ["EXPECTED_SHA"]
files = [
    "tool_library/scripts/小工单/黑湖三表导出.py",
    "tests/test_blacklake_process_export.py",
    "script_adapters.py",
    "tool_library/script_registry.json",
]

if not repo.is_dir():
    raise SystemExit(f"ERROR: repo not found: {repo}")
if not backup.is_dir():
    raise SystemExit(f"ERROR: backup not found: {backup}")

runner = repo / "script_runner.py"
runner_sha = hashlib.sha256(runner.read_bytes()).hexdigest()
if runner_sha != "2b3f228f28b0c4a7e6d5870143e9983c829fc2432a901889bf8f5c09f62f58ca":
    raise SystemExit(f"ERROR: script_runner.py changed unexpectedly: {runner_sha}")

for rel in files:
    src = backup / rel
    dst = repo / rel
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(src.read_bytes())
    print("copy", rel)

script_sha = hashlib.sha256((repo / files[0]).read_bytes()).hexdigest()
if script_sha != expected:
    raise SystemExit(f"ERROR: script sha mismatch: expected {expected}, got {script_sha}")
registry = json.loads((repo / "tool_library/script_registry.json").read_text(encoding="utf-8"))
registered = registry["scripts"]["小工单/黑湖三表导出.py"]["sha256"]
if registered != script_sha:
    raise SystemExit(f"ERROR: registry sha mismatch: {registered}")

adapter = (repo / "script_adapters.py").read_text(encoding="utf-8")
for needle in ("生成所选文件", "export_tables", '"--tables"', '"type": "text_list"'):
    if needle not in adapter:
        raise SystemExit(f"ERROR: adapter missing {needle}")

print("OK  script sha256:", script_sha)
print("OK  adapter/table selection configured")
PY

echo "=== git status ==="
git -C "$REPO" status --short

echo "=== key checks ==="
cd "$REPO"
grep -n "action_label\|export_tables\|--tables" script_adapters.py | head -12
grep -n "获批共享脚本\|独立脚本入口\|路由快照 endpoint\|Jinja 模板" docs/CURRENT_STATE.md
.venv/bin/python -m unittest tests.test_blacklake_process_export -v
git diff --check
