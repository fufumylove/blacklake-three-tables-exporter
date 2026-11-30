#!/usr/bin/env bash
# Read-only check for fixed Python/Node runtimes and installer cache.
# Run inside ~/work/local-tools-portal on WSL.

cd ~/work/local-tools-portal || exit 1
echo "cwd: $(pwd)"

echo ""
echo "=== 1. Installed executables ==="
for item in python-3.11.16/bin/python3.11 node-24.21.0/bin/node; do
    path=".runtime/runtimes/$item"
    if [ -x "$path" ]; then
        echo "OK  $path"
        "$path" --version
    else
        echo "MISSING  $path"
    fi
done

echo ""
echo "=== 2. Installation receipts ==="
for name in python-3.11.16 node-24.21.0; do
    receipt=".runtime/runtimes/$name/.portal-distribution.json"
    if [ -f "$receipt" ]; then
        echo "OK  $receipt"
        cat "$receipt"
    else
        echo "MISSING  $receipt"
    fi
done

echo ""
echo "=== 3. Installer cache ==="
mkdir -p .runtime/runtime-downloads
ls -lh .runtime/runtime-downloads 2>/dev/null || true

echo ""
echo "=== 4. Expected cache archives and sha256 ==="
check_archive() {
    label="$1"; sha="$2"
    target=".runtime/runtime-downloads/${sha}.tar"
    if [ -f "$target" ]; then
        actual="$(sha256sum "$target" | awk '{print $1}')"
        if [ "$actual" = "$sha" ]; then
            echo "OK  $label archive hash"
        else
            echo "BAD  $label archive hash: expected $sha, got $actual"
        fi
    else
        echo "MISSING  $label archive: $target"
    fi
}
check_archive python 64427febea27864d136db46c8efe968eb6fa5ca2813ce1dca4bb95aec31cb2e4
check_archive node   fd8e59d5a511510f6a298afb548f18c7d2b1be404d8b4a27d94fbe49f56cb2d6

echo ""
echo "=== 5. venv ==="
if [ -x .venv/bin/python ]; then
    .venv/bin/python --version
else
    echo "MISSING  .venv/bin/python"
fi

echo ""
echo "=== 6. git status ==="
git status --short
