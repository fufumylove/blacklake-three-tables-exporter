#!/usr/bin/env bash
# Run this script inside Ubuntu on WSL2, after Windows reboot and Ubuntu first-run setup.
# It follows docs/developer_onboarding.md for the Jack private repository.

set -euo pipefail

echo "=== Ubuntu setup for local-tools-portal ==="

echo "1) Architecture check (must be x86_64)"
uname -m

echo "2) Install base tools"
sudo apt update
sudo apt install -y git python3 gh ca-certificates

echo "3) GitHub login (interactive web flow)"
echo "Expected account: fufumylove. Accept Jack's repo invitation first."
gh auth login --hostname github.com --git-protocol https --web
gh auth setup-git
LOGIN="$(gh api user --jq .login)"
echo "GitHub login: $LOGIN"
if [ "$LOGIN" != "fufumylove" ]; then
    echo "Unexpected GitHub account. Stop and ask Jack."
    exit 1
fi

echo "4) Clone Jack private repository into ~/work"
echo "Using HTTP/1.1 to avoid HTTP/2 stream CANCEL errors on WSL."
mkdir -p ~/work
cd ~/work
git -c http.version=HTTP/1.1 clone https://github.com/yingjiechen0510-ship-it/local-tools-portal.git
cd local-tools-portal

echo "5) Install fixed runtimes and venv"
python3 deploy/install_project_runtimes.py --prefix .runtime/runtimes --cache .runtime/runtime-downloads
PORTAL_DEV_PYTHON_VERSION="$(cat .python-version)"
".runtime/runtimes/python-${PORTAL_DEV_PYTHON_VERSION}/bin/python3.11" -m venv .venv
.venv/bin/python -m pip --isolated install --disable-pip-version-check --no-deps --require-hashes --only-binary=:all: --index-url https://pypi.org/simple -r requirements-tooling.txt
.venv/bin/python -m pip --isolated install --disable-pip-version-check --no-deps --require-hashes --only-binary=:all: --index-url https://pypi.org/simple -r requirements-hashed.txt
.venv/bin/python -m pip check

echo "6) Start development site"
echo "Open http://127.0.0.1:8876 in Windows browser and create a test admin."
echo "Ctrl+C stops the site. Use --port 8877 if 8876 is busy."
.venv/bin/python deploy/run_development.py
