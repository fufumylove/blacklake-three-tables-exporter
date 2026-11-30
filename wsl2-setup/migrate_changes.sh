#!/usr/bin/env bash
# Migrate the 7 backed-up changes into the fresh Jack repo clone.
# Run inside Ubuntu, from anywhere. Does NOT commit or push.

set -euo pipefail

BACKUP="/mnt/e/workbuddy/spaces/2026_11_25_16-46-41/backup/local-tools-portal-p0"
REPO="$HOME/work/local-tools-portal"
BRANCH="codex/blacklake-process-export"
EXPECTED_ORIGIN="https://github.com/yingjiechen0510-ship-it/local-tools-portal.git"

FILES=(
  "tool_library/scripts/小工单/黑湖三表导出.py"
  "tests/test_blacklake_process_export.py"
  "script_adapters.py"
  "tool_library/script_registry.json"
  "tests/test_script_manifest.py"
  "docs/CURRENT_STATE.md"
  "README.md"
)

cd "$REPO"

echo "=== 1. Preflight ==="
if [ -n "$(git status --porcelain)" ]; then
  echo "ERROR: working tree is not clean. Stop and ask Jack / inspect manually."
  git status --short
  exit 1
fi
ORIGIN="$(git remote get-url origin)"
echo "origin: $ORIGIN"
if [ "$ORIGIN" != "$EXPECTED_ORIGIN" ]; then
  echo "ERROR: origin is not the Jack repository. Stop."
  exit 1
fi
if [ ! -d "$BACKUP" ]; then
  echo "ERROR: backup directory not found: $BACKUP"
  exit 1
fi

echo "=== 2. Branch ==="
git switch main
git pull --ff-only origin main
if git show-ref --verify --quiet "refs/heads/$BRANCH"; then
  git switch "$BRANCH"
  echo "Using existing branch: $BRANCH"
else
  git switch -c "$BRANCH"
  echo "Created branch: $BRANCH"
fi

echo "=== 3. Copy 7 files and verify sha256 ==="
for rel in "${FILES[@]}"; do
  cp "$BACKUP/$rel" "$rel"
  src_sha="$(sha256sum "$BACKUP/$rel" | awk '{print $1}')"
  dst_sha="$(sha256sum "$rel" | awk '{print $1}')"
  if [ "$src_sha" != "$dst_sha" ]; then
    echo "ERROR: hash mismatch for $rel"
    exit 1
  fi
  echo "OK  $rel"
done

echo "=== 4. Verify registry hash ==="
python3 - <<'PY'
import hashlib
import json

path = "tool_library/scripts/小工单/黑湖三表导出.py"
key = "小工单/黑湖三表导出.py"
registry = json.load(open("tool_library/script_registry.json", encoding="utf-8"))
expected = registry["scripts"][key]["sha256"]
actual = hashlib.sha256(open(path, "rb").read()).hexdigest()
if actual != expected:
    raise SystemExit(f"ERROR: registry sha mismatch: expected {expected}, got {actual}")
print("OK  registry sha256 matches script")
PY

echo "=== 5. Git status ==="
git status --short
COUNT="$(git status --porcelain | wc -l)"
echo "Changed entries: $COUNT (expected 7)"
if [ "$COUNT" -ne 7 ]; then
  echo "ERROR: expected exactly 7 changed entries. Stop and inspect."
  exit 1
fi

echo "=== Migration complete ==="
echo "Next: run verification, then git add/commit/push/PR."
