#!/usr/bin/env bash
# Prefetch Python/Node runtime archives into the installer cache using curl.
# Run inside ~/work/local-tools-portal on WSL after the installer fails with
# RemoteDisconnected / timeout / hash mismatch due to network instability.
# The installer's sha256 verification is NOT bypassed: this script verifies too.

set -euo pipefail

if ! command -v curl >/dev/null 2>&1; then
    echo "curl is missing. Run: sudo apt install -y curl"
    exit 1
fi

echo "Proxy env (if any):"
env | grep -i proxy || true
echo "If a localhost proxy is listed and downloads fail, run:"
echo "  unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY ALL_PROXY all_proxy"

mkdir -p .runtime/runtime-downloads

python3 - <<'PY' > /tmp/portal-runtime-urls.tsv
import json
import platform

manifest = json.load(open("deploy/runtime-distributions.json", encoding="utf-8"))
machine = {"aarch64": "arm64", "AMD64": "x86_64"}.get(platform.machine(), platform.machine())
key = "linux-" + machine
entries = manifest["platforms"][key]
for name, item in entries.items():
    print(name, item["url"], item["sha256"], sep="\t")
PY

while IFS=$'\t' read -r name url sha; do
    target=".runtime/runtime-downloads/${sha}.tar"
    partial="${target}.part"
    if [ -f "$target" ] && [ "$(sha256sum "$target" | awk '{print $1}')" = "$sha" ]; then
        echo "$name: already cached and hash OK"
        continue
    fi
    echo "$name: downloading $url"
    if [ -f "$partial" ]; then
        echo "$name: resuming existing partial file"
        curl -L --http1.1 --retry 10 --retry-all-errors --retry-delay 3 -C - -o "$partial" "$url"
    else
        curl -L --http1.1 --retry 10 --retry-all-errors --retry-delay 3 -o "$partial" "$url"
    fi
    actual="$(sha256sum "$partial" | awk '{print $1}')"
    if [ "$actual" != "$sha" ]; then
        echo "$name: hash mismatch (expected $sha, got $actual)"
        exit 1
    fi
    mv "$partial" "$target"
    echo "$name: cached and hash OK"
done < /tmp/portal-runtime-urls.tsv

echo "Prefetch complete. Rerun:"
echo "  python3 deploy/install_project_runtimes.py --prefix .runtime/runtimes --cache .runtime/runtime-downloads"
