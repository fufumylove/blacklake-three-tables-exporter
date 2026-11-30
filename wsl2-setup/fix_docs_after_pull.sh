#!/usr/bin/env bash
# Reapply only the two count edits onto the freshly pulled main versions.
# Run after migrate_changes.sh if git pull updated main.

set -euo pipefail

cd ~/work/local-tools-portal

echo "Restoring README.md and docs/CURRENT_STATE.md from new main..."
git checkout HEAD -- README.md docs/CURRENT_STATE.md

python3 - <<'PY'
from pathlib import Path

def replace_once(path, old, new, label):
    text = path.read_text(encoding="utf-8")
    if old not in text:
        raise SystemExit(f"ERROR: expected pattern not found for {label}: {old}")
    path.write_text(text.replace(old, new, 1), encoding="utf-8")
    print(f"OK  {label}")

replace_once(
    Path("docs/CURRENT_STATE.md"),
    "| 获批共享脚本 | 16 |",
    "| 获批共享脚本 | 17 |",
    "CURRENT_STATE scripts count",
)
replace_once(
    Path("docs/CURRENT_STATE.md"),
    "| 独立脚本入口 | 10 |",
    "| 独立脚本入口 | 11 |",
    "CURRENT_STATE entry count",
)
replace_once(
    Path("README.md"),
    "16 个获批脚本，其中 10 个",
    "17 个获批脚本，其中 11 个",
    "README summary count",
)
PY

echo "=== git status ==="
git status --short
echo "Done. Keep exactly 7 changed entries."
