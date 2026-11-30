#!/usr/bin/env bash

set -euo pipefail

APP_DIR="${APP_DIR:-${1:-/opt/local-tools-portal}}"
SERVICE_NAME="${SERVICE_NAME:-$(basename "$APP_DIR")}"
ENV_FILE="${ENV_FILE:-/etc/${SERVICE_NAME}.env}"
PREFLIGHT_USER="${PREFLIGHT_USER:-}"
PYTHON_BIN="${PYTHON_BIN:-$APP_DIR/.venv/bin/python}"
PORTAL_RUN_FULL_TESTS="${PORTAL_RUN_FULL_TESTS:-1}"

if [[ ! -x "$PYTHON_BIN" ]]; then
  echo "服务器虚拟环境不存在：$PYTHON_BIN" >&2
  exit 1
fi

if [[ "$PORTAL_RUN_FULL_TESTS" != "0" && "$PORTAL_RUN_FULL_TESTS" != "1" ]]; then
  echo "PORTAL_RUN_FULL_TESTS 只能是 0 或 1。" >&2
  exit 1
fi

if [[ -f "$APP_DIR/.node-version" ]]; then
  NODE_BIN="$("$PYTHON_BIN" "$APP_DIR/deploy/runtime_versions.py" node --project-root "$APP_DIR")"
else
  NODE_BIN="$(command -v node)"
fi
NODE_VERSION="$("$NODE_BIN" --version)"
NODE_DIR="$(dirname "$NODE_BIN")"
NODE_MAJOR="${NODE_VERSION#v}"
NODE_MAJOR="${NODE_MAJOR%%.*}"
if [[ ! "$NODE_MAJOR" =~ ^[0-9]+$ ]] || [[ "$NODE_MAJOR" -lt 20 ]]; then
  echo "Node.js 20 or newer is required" >&2
  exit 1
fi

if [[ -z "$PREFLIGHT_USER" ]] && command -v systemctl >/dev/null 2>&1; then
  PREFLIGHT_USER="$(systemctl show "$SERVICE_NAME" --property User --value 2>/dev/null || true)"
fi

OFFICE_CONVERTER="${PORTAL_OFFICE_CONVERTER:-}"
if [[ -z "$OFFICE_CONVERTER" && -f "$ENV_FILE" ]]; then
  OFFICE_CONVERTER="$($PYTHON_BIN "$APP_DIR/deploy/read_env_value.py" "$ENV_FILE" PORTAL_OFFICE_CONVERTER)"
fi

PREFLIGHT_PARENT="${PORTAL_PREFLIGHT_TMPDIR:-${TMPDIR:-/tmp}}"
if [[ "$APP_DIR" == /opt/local-tools-portal* ]]; then
  "$PYTHON_BIN" -c 'import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); from portal_tools.runtime_storage import require_data_mount; require_data_mount(Path("/var/lib/local-tools-portal"))' "$APP_DIR"
  PREFLIGHT_PARENT="/var/lib/local-tools-portal/deploy-tmp"
fi
if [[ ! -d "$PREFLIGHT_PARENT" || -L "$PREFLIGHT_PARENT" ]]; then
  echo "预检临时目录不存在或不安全：$PREFLIGHT_PARENT" >&2
  exit 1
fi
PREFLIGHT_HOME="$(mktemp -d "$PREFLIGHT_PARENT/local-tools-portal-preflight-home.XXXXXX")"
PREFLIGHT_RUNTIME="$PREFLIGHT_HOME/runtime"
mkdir -p "$PREFLIGHT_RUNTIME" "$PREFLIGHT_HOME/tmp" "$PREFLIGHT_HOME/cache"
cleanup_preflight_home() {
  rm -rf "$PREFLIGHT_HOME"
}
trap cleanup_preflight_home EXIT

RUN_AS_SERVICE_USER=0
if [[ -n "$PREFLIGHT_USER" && "$(id -un)" != "$PREFLIGHT_USER" ]]; then
  if [[ "$(id -u)" -ne 0 ]]; then
    echo "当前用户无法切换到服务用户 $PREFLIGHT_USER 执行预检。" >&2
    exit 1
  fi
  if ! id "$PREFLIGHT_USER" >/dev/null 2>&1; then
    echo "服务用户不存在：$PREFLIGHT_USER" >&2
    exit 1
  fi
  chown -R "$PREFLIGHT_USER" "$PREFLIGHT_HOME"
  RUN_AS_SERVICE_USER=1
fi

SAFE_ENV=(
  /usr/bin/env -i
  "HOME=$PREFLIGHT_HOME"
  "XDG_RUNTIME_DIR=$PREFLIGHT_HOME"
  "TMPDIR=$PREFLIGHT_HOME/tmp"
  "SQLITE_TMPDIR=$PREFLIGHT_HOME/tmp"
  "XDG_CACHE_HOME=$PREFLIGHT_HOME/cache"
  "PYTHONDONTWRITEBYTECODE=1"
  "PORTAL_RUNTIME_DIR=$PREFLIGHT_RUNTIME"
  # Keep the environment deterministic while allowing Apple Silicon Homebrew
  # system tools used by the local parity gate. Missing directories are safe.
  "PATH=$NODE_DIR:/opt/homebrew/bin:/opt/homebrew/sbin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
  "LANG=C.UTF-8"
  "LC_ALL=C.UTF-8"
  "CHANGXIANG_NODE_ROLE=receiver"
  "CHANGXIANG_AUTO_SYNC=false"
  "PORTAL_DINGTALK_BOT_ENABLED=false"
  "PORTAL_DINGTALK_USAGE_BOT_ENABLED=false"
)
if [[ -n "$OFFICE_CONVERTER" ]]; then
  SAFE_ENV+=("PORTAL_OFFICE_CONVERTER=$OFFICE_CONVERTER")
fi
if [[ "$RUN_AS_SERVICE_USER" == "1" ]]; then
  RUN_AS=(runuser -u "$PREFLIGHT_USER" -- "${SAFE_ENV[@]}")
else
  # macOS still ships Bash 3.2. With `set -u`, expanding an empty prefix array
  # raises "unbound variable", so build this command without an empty array.
  RUN_AS=("${SAFE_ENV[@]}")
fi

# SSH promotions normally start in /root. The LibreOffice wrapper records the
# caller cwd and later returns to it, which fails after switching to nginx.
# Match the service WorkingDirectory before every service-user preflight.
cd "$APP_DIR"

"${RUN_AS[@]}" "$PYTHON_BIN" "$APP_DIR/deploy/check_runtime_dependencies.py" --profile server
CHECK_SCOPE=full
if [[ -n "${PORTAL_BASE_RELEASE_DIR:-}" ]]; then
  CHECK_SCOPE="$("$PYTHON_BIN" -B "$APP_DIR/deploy/release_checks.py" mode --base "$PORTAL_BASE_RELEASE_DIR" --candidate "$APP_DIR")"
fi
if [[ "$CHECK_SCOPE" == "full" || "$CHECK_SCOPE" == "conversion" ]]; then
  "${RUN_AS[@]}" "$PYTHON_BIN" "$APP_DIR/deploy/office_pdf_preflight.py"
  "${RUN_AS[@]}" "$PYTHON_BIN" "$APP_DIR/deploy/system_capability_preflight.py"
  if [[ -f "$APP_DIR/deploy/business_output_preflight.py" ]]; then
    "${RUN_AS[@]}" "$PYTHON_BIN" "$APP_DIR/deploy/business_output_preflight.py"
  fi
fi

while IFS= read -r -d '' javascript_file; do
  "${RUN_AS[@]}" "$NODE_BIN" --check "$javascript_file"
done < <(
  find "$APP_DIR/static" "$APP_DIR/tests/visual_baseline" -type f \
    \( -name '*.js' -o -name '*.mjs' \) -print0
)

if [[ "$PORTAL_RUN_FULL_TESTS" == "1" ]]; then
  (
    cd "$APP_DIR"
    if [[ -n "${PORTAL_BASE_RELEASE_DIR:-}" ]]; then
      # Classification is recomputed outside the service-user sandbox, whose
      # account may not read the old release. Arguments remain explicit arrays.
      TEST_ARGS=()
      while IFS= read -r module; do
        [[ -z "$module" ]] || TEST_ARGS+=("$module")
      done < <("$PYTHON_BIN" -B "$APP_DIR/deploy/release_checks.py" modules --base "$PORTAL_BASE_RELEASE_DIR" --candidate "$APP_DIR")
      if [[ ${#TEST_ARGS[@]} -gt 0 ]]; then
        "${RUN_AS[@]}" "$PYTHON_BIN" "$APP_DIR/deploy/run_local_checks.py" "${TEST_ARGS[@]}" -q
      else
        "${RUN_AS[@]}" "$PYTHON_BIN" "$APP_DIR/deploy/run_local_checks.py"
      fi
    else
      "${RUN_AS[@]}" "$PYTHON_BIN" "$APP_DIR/deploy/run_local_checks.py"
    fi
  )
fi
"${RUN_AS[@]}" "$PYTHON_BIN" "$APP_DIR/deploy/staged_gunicorn_preflight.py" --app-dir "$APP_DIR"

echo "server_preflight=OK user=${PREFLIGHT_USER:-$(id -un)} node=$NODE_VERSION tests_enabled=$PORTAL_RUN_FULL_TESTS scope=$CHECK_SCOPE"
