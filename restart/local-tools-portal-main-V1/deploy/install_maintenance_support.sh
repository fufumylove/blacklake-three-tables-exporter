#!/bin/bash

set -euo pipefail

PYTHON_BIN="/usr/bin/python3"
SCRIPT_SOURCE="${BASH_SOURCE[0]}"
if [[ "$SCRIPT_SOURCE" != /* || ! -x "$PYTHON_BIN" ]]; then
  echo "maintenance support installation refused: fixed Python or script path is unsafe" >&2
  exit 1
fi
SCRIPT_DIR="$(cd -- "${SCRIPT_SOURCE%/*}" && pwd -P)"
exec "$PYTHON_BIN" "$SCRIPT_DIR/install_maintenance_support.py" "$@"
