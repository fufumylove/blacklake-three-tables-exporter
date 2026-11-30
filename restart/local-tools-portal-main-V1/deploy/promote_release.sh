#!/bin/bash

set -Eeuo pipefail

if [[ $# -lt 6 || $# -gt 7 ]]; then
  echo "用法: $0 <release_dir> <app_link> <service_name> <env_file> <release_id> <health_url> [preflight_user]" >&2
  exit 1
fi

RELEASE_DIR="$1"
APP_LINK="$2"
SERVICE_NAME="$3"
ENV_FILE="$4"
RELEASE_ID="$5"
HEALTH_URL="$6"
PREFLIGHT_USER="${7:-}"
if [[ "$PREFLIGHT_USER" == "__AUTO__" ]]; then
  PREFLIGHT_USER=""
fi
if [[ "$HEALTH_URL" != "http://127.0.0.1:8765/health" ]]; then
  echo "正式发布健康地址必须是固定的本机 8765 /health。" >&2
  exit 1
fi

RELEASE_ROOT="${APP_LINK}.releases"
if [[ "$SERVICE_NAME" == "local-tools-portal" ]]; then
  if [[ -n "${PORTAL_DEPLOY_LOCK_DIR:-}" && "${PORTAL_DEPLOY_LOCK_DIR}" != "/run/lock" ]]; then
    echo "正式服务的部署锁目录不可改写。" >&2
    exit 1
  fi
  LOCK_ROOT="/run/lock"
else
  LOCK_ROOT="${PORTAL_DEPLOY_LOCK_DIR:-/run/lock}"
fi
LOCK_FILE="$LOCK_ROOT/${SERVICE_NAME}.deploy.lock"
BASE_PYTHON="$APP_LINK/.venv/bin/python"
NEW_PYTHON="$RELEASE_DIR/.venv/bin/python"
TOOLING_REQUIREMENTS="$RELEASE_DIR/requirements-tooling.txt"
PUBLIC_BASE_URL=""
LIVE_RUNTIME_DIR=""
SERVICE_USER=""
PREVIOUS_KIND=""
PREVIOUS_TARGET=""
LEGACY_RELEASE="$RELEASE_ROOT/legacy-$RELEASE_ID"
MAINTENANCE_COMMAND="$RELEASE_DIR/deploy/maintenance_mode.sh"
MAINTENANCE_SMOKE="$RELEASE_DIR/deploy/maintenance_smoke.py"
LOCK_HELPER="$RELEASE_DIR/deploy/secure_deploy_lock.py"
SYSTEM_PYTHON="/usr/bin/python3"
PROMOTED=0
CLEANUP_RELEASE=1
CUTOVER_STARTED=0
MAINTENANCE_ON_ATTEMPTED=0

if [[ "$RELEASE_DIR" != "$RELEASE_ROOT/$RELEASE_ID" || "$APP_LINK" == "/" ]]; then
  echo "release 路径与 app 路径不符合受控布局。" >&2
  exit 1
fi
if [[ ! -d "$RELEASE_DIR" || -L "$RELEASE_DIR" ]]; then
  echo "release 目录不存在或不是普通目录：$RELEASE_DIR" >&2
  exit 1
fi
if [[ ! -x "$SYSTEM_PYTHON" ]]; then
  echo "固定系统 Python 不可用，无法安全获取部署锁。" >&2
  exit 1
fi
if [[ ! -f "$LOCK_HELPER" || -L "$LOCK_HELPER" ]]; then
  echo "release 缺少安全部署锁入口。" >&2
  exit 1
fi
PROMOTION_SELF="$(cd "$(dirname "$0")" && pwd -P)/$(basename "$0")"
if [[ "${PORTAL_DEPLOY_LOCK_INHERITED:-}" != "9" ]]; then
  exec "$SYSTEM_PYTHON" "$LOCK_HELPER" run "$LOCK_FILE" 9 "$PROMOTION_SELF" "$@"
fi
"$SYSTEM_PYTHON" "$LOCK_HELPER" validate "$LOCK_FILE" 9

switch_app_link() {
  local target="$1"
  local swap_link="${APP_LINK}.swap-$RELEASE_ID"
  rm -f "$swap_link"
  ln -s "$target" "$swap_link"
  mv -Tf "$swap_link" "$APP_LINK"
}

cleanup_unpromoted_release() {
  local current_target=""
  if [[ "$PROMOTED" == "1" || "$CLEANUP_RELEASE" != "1" ]]; then
    return
  fi
  if [[ -L "$APP_LINK" ]]; then
    current_target="$(readlink -f "$APP_LINK" 2>/dev/null || true)"
  fi
  if [[ "$current_target" == "$RELEASE_DIR" ]]; then
    echo "CRITICAL: 未确认发布成功，但 current 仍指向新 release；保留现场。" >&2
    return
  fi
  rm -rf "$RELEASE_DIR"
}
trap cleanup_unpromoted_release EXIT

if [[ ! -x "$BASE_PYTHON" ]]; then
  echo "现用 Python 环境不存在：$BASE_PYTHON" >&2
  exit 1
fi
if [[ ! -x "$RELEASE_DIR/deploy/run_server_preflight.sh" ]]; then
  echo "release 缺少服务器预检入口。" >&2
  exit 1
fi
if [[ ! -f "$TOOLING_REQUIREMENTS" || -L "$TOOLING_REQUIREMENTS" ]]; then
  echo "release 缺少普通构建工具锁文件。" >&2
  exit 1
fi
if [[ ! -x "$MAINTENANCE_COMMAND" || -L "$MAINTENANCE_COMMAND" ]]; then
  echo "release 缺少受控维护模式入口。" >&2
  exit 1
fi
if [[ ! -f "$MAINTENANCE_SMOKE" || -L "$MAINTENANCE_SMOKE" ]]; then
  echo "release 缺少维护页面验收入口。" >&2
  exit 1
fi
if ! systemctl is-active --quiet "$SERVICE_NAME"; then
  echo "服务当前不是 active，拒绝在未知状态下切换：$SERVICE_NAME" >&2
  exit 1
fi

PUBLIC_BASE_URL="$($BASE_PYTHON "$RELEASE_DIR/deploy/read_env_value.py" "$ENV_FILE" PORTAL_PUBLIC_BASE_URL)"
if [[ -z "$PUBLIC_BASE_URL" ]]; then
  echo "服务环境缺少 PORTAL_PUBLIC_BASE_URL，无法执行公网发布门禁。" >&2
  exit 1
fi
"$BASE_PYTHON" "$RELEASE_DIR/deploy/validate_server_env.py" "$ENV_FILE"

LIVE_RUNTIME_DIR="$($BASE_PYTHON "$RELEASE_DIR/deploy/read_env_value.py" "$ENV_FILE" PORTAL_RUNTIME_DIR)"
if [[ "$SERVICE_NAME" == "local-tools-portal" ]]; then
  "$BASE_PYTHON" -c 'import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); from portal_tools.runtime_storage import require_data_mount; require_data_mount(Path("/var/lib/local-tools-portal"))' "$RELEASE_DIR"
  export TMPDIR=/var/lib/local-tools-portal/deploy-tmp
  export SQLITE_TMPDIR="$TMPDIR"
  export PYTHONDONTWRITEBYTECODE=1
  [[ -d "$TMPDIR" && ! -L "$TMPDIR" ]] || { echo "数据盘部署临时目录未准备。" >&2; exit 1; }
fi
SERVICE_USER="$(systemctl show "$SERVICE_NAME" --property User --value)"
if [[ -z "$SERVICE_USER" || ! "$SERVICE_USER" =~ ^[A-Za-z0-9_.-]+$ ]]; then
  echo "无法确定非 root 的 systemd 服务用户：$SERVICE_NAME" >&2
  exit 1
fi
if [[ -n "$PREFLIGHT_USER" && "$PREFLIGHT_USER" != "$SERVICE_USER" ]]; then
  echo "预检用户与 systemd 服务用户不一致。" >&2
  exit 1
fi
PREFLIGHT_USER="$SERVICE_USER"

rm -rf "$RELEASE_DIR/.venv"
if [[ -f "$RELEASE_DIR/deploy/runtime_versions.py" ]]; then
  SEED_PYTHON="$("$BASE_PYTHON" "$RELEASE_DIR/deploy/runtime_versions.py" python --project-root "$RELEASE_DIR" --fallback "$BASE_PYTHON")"
else
  SEED_PYTHON="$BASE_PYTHON"
fi
PIP_CACHE_DIR="$LIVE_RUNTIME_DIR/cache/pip"
[[ ! -L "$LIVE_RUNTIME_DIR/cache" ]] || { echo "cache parent must not be a symlink" >&2; exit 1; }
mkdir -p "$PIP_CACHE_DIR"
[[ ! -L "$PIP_CACHE_DIR" ]] || { echo "pip cache must be a regular directory" >&2; exit 1; }
chmod 700 "$PIP_CACHE_DIR"
if "$BASE_PYTHON" -B "$RELEASE_DIR/deploy/reuse_release_environment.py" \
    --base "$APP_LINK" --candidate "$RELEASE_DIR" --seed "$SEED_PYTHON"; then
  echo "dependency_install=skipped compatible_environment_copied=1"
else
  [[ -f "$RELEASE_DIR/requirements-hashed.txt" ]] || {
    echo "Legacy environment reuse failed; a reviewed wheel hash lock is required before rebuilding." >&2
    exit 1
  }
  PYTHON_RUNTIME_VERSION="$(tr -d '[:space:]' < "$RELEASE_DIR/.python-version")"
  [[ "$PYTHON_RUNTIME_VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || {
    echo "Python runtime pin is invalid; refusing an unbound dependency install." >&2
    exit 1
  }
  WHEELHOUSE_DIR="${PORTAL_DEPLOY_WHEELHOUSE_DIR:-$LIVE_RUNTIME_DIR/cache/wheelhouse-python-${PYTHON_RUNTIME_VERSION}-v1}"
  [[ -d "$WHEELHOUSE_DIR" && ! -L "$WHEELHOUSE_DIR" ]] || {
    echo "Verified Python wheelhouse is unavailable: $WHEELHOUSE_DIR" >&2
    exit 1
  }
  rm -rf "$RELEASE_DIR/.venv"
  "$SEED_PYTHON" -m venv --copies "$RELEASE_DIR/.venv"
  PIP_CONFIG_FILE=/dev/null "$NEW_PYTHON" -m pip --isolated install \
    --cache-dir "$PIP_CACHE_DIR" \
    --disable-pip-version-check \
    --no-deps \
    --no-index \
    --find-links "$WHEELHOUSE_DIR" \
    --require-hashes \
    --only-binary=:all: \
    -r "$TOOLING_REQUIREMENTS"
  PIP_CONFIG_FILE=/dev/null "$NEW_PYTHON" -m pip --isolated install \
    --cache-dir "$PIP_CACHE_DIR" \
    --disable-pip-version-check \
    --no-deps \
    --no-index \
    --find-links "$WHEELHOUSE_DIR" \
    --require-hashes \
    --only-binary=:all: \
    -r "$RELEASE_DIR/requirements-hashed.txt"
fi

# Runtime upgrades require the complete server preflight before the release switch.
APP_DIR="$RELEASE_DIR" \
PYTHON_BIN="$NEW_PYTHON" \
SERVICE_NAME="$SERVICE_NAME" \
ENV_FILE="$ENV_FILE" \
PREFLIGHT_USER="$PREFLIGHT_USER" \
PORTAL_RUN_FULL_TESTS="${PORTAL_RUN_FULL_TESTS:-1}" \
PORTAL_BASE_RELEASE_DIR="$(readlink -f "$APP_LINK")" \
"$RELEASE_DIR/deploy/run_server_preflight.sh"

if [[ -L "$APP_LINK" ]]; then
  PREVIOUS_KIND="symlink"
  PREVIOUS_TARGET="$(readlink -f "$APP_LINK")"
  if [[ ! -d "$PREVIOUS_TARGET" ]]; then
    echo "current symlink 指向无效 release。" >&2
    exit 1
  fi
elif [[ -d "$APP_LINK" ]]; then
  PREVIOUS_KIND="directory"
else
  echo "现用 app 路径既不是 release symlink，也不是可迁移目录。" >&2
  exit 1
fi

enter_verified_maintenance() {
  "$MAINTENANCE_COMMAND" on --lock-fd 9 && \
    "$NEW_PYTHON" "$MAINTENANCE_SMOKE" --base-url "$PUBLIC_BASE_URL"
}

rollback() {
  local failed_status="${1:-1}"
  local rollback_rc=0
  local rollback_target_restored=0
  local directory_restore_failed=0
  local restored_target=""
  trap - ERR HUP INT TERM
  set +e

  if [[ "$CUTOVER_STARTED" != "1" ]]; then
    if [[ "$MAINTENANCE_ON_ATTEMPTED" == "1" ]] && \
        ! "$MAINTENANCE_COMMAND" off --lock-fd 9; then
      echo "CRITICAL: 切换前失败，维护标记无法在旧服务健康门禁后关闭。" >&2
      CLEANUP_RELEASE=0
    elif ! "$BASE_PYTHON" "$RELEASE_DIR/deploy/http_smoke.py" \
        --base-url "$PUBLIC_BASE_URL" \
        --asset-file "$APP_LINK/static/vendor/lucide/lucide.min.js"; then
      if enter_verified_maintenance; then
        echo "CRITICAL: 切换前失败，旧服务公网验收失败，已验证并保留维护模式。" >&2
      else
        echo "CRITICAL: 切换前失败，旧服务公网验收失败，且无法确认维护页面。" >&2
      fi
      CLEANUP_RELEASE=0
    else
      echo "发布在停服前失败；旧服务保持运行并重新通过公网门禁。" >&2
    fi
    exit "$failed_status"
  fi

  if ! enter_verified_maintenance; then
    echo "CRITICAL: 回滚前无法确认公网维护页面；拒绝再次停服。" >&2
    CLEANUP_RELEASE=0
    exit "$failed_status"
  fi

  if ! systemctl stop "$SERVICE_NAME"; then
    echo "CRITICAL: 回滚前无法停止服务。" >&2
    rollback_rc=1
  fi

  if [[ "$PREVIOUS_KIND" == "symlink" ]]; then
    if ! switch_app_link "$PREVIOUS_TARGET"; then
      echo "CRITICAL: 无法把 current 切回旧 release。" >&2
      rollback_rc=1
    else
      restored_target="$(readlink -f "$APP_LINK" 2>/dev/null || true)"
      if [[ ! -L "$APP_LINK" || "$restored_target" != "$PREVIOUS_TARGET" ]]; then
        echo "CRITICAL: current 未确认恢复到预期旧 release。" >&2
        rollback_rc=1
      else
        rollback_target_restored=1
      fi
    fi
  elif [[ "$PREVIOUS_KIND" == "directory" ]]; then
    if [[ -L "$APP_LINK" ]]; then
      if ! rm -f "$APP_LINK"; then
        rollback_rc=1
        directory_restore_failed=1
      fi
    fi
    if [[ -e "$LEGACY_RELEASE" || -L "$LEGACY_RELEASE" ]]; then
      if [[ ! -d "$LEGACY_RELEASE" || -L "$LEGACY_RELEASE" || -e "$APP_LINK" || -L "$APP_LINK" ]]; then
        echo "CRITICAL: 迁移前目录恢复路径处于歧义状态。" >&2
        rollback_rc=1
        directory_restore_failed=1
      elif ! mv "$LEGACY_RELEASE" "$APP_LINK"; then
        echo "CRITICAL: 无法恢复迁移前的 app 目录。" >&2
        rollback_rc=1
        directory_restore_failed=1
      fi
    elif [[ ! -d "$APP_LINK" || -L "$APP_LINK" ]]; then
      echo "CRITICAL: 迁移前目录与 legacy release 均不存在。" >&2
      rollback_rc=1
      directory_restore_failed=1
    fi
    if [[ "$directory_restore_failed" == "0" && \
          -d "$APP_LINK" && ! -L "$APP_LINK" && \
          ! -e "$LEGACY_RELEASE" && ! -L "$LEGACY_RELEASE" ]]; then
      rollback_target_restored=1
    else
      echo "CRITICAL: 未确认迁移前 app 目录已恢复。" >&2
      rollback_rc=1
    fi
  fi

  if [[ "$rollback_target_restored" != "1" ]]; then
    echo "CRITICAL: 旧 release 未确认恢复；保留维护模式且拒绝重启未知代码。" >&2
    rollback_rc=1
  elif ! systemctl restart "$SERVICE_NAME"; then
    echo "CRITICAL: 旧版本恢复后服务无法重启。" >&2
    rollback_rc=1
  elif [[ ! -x "$APP_LINK/.venv/bin/python" ]] || ! "$APP_LINK/.venv/bin/python" "$APP_LINK/deploy/health_gate.py" \
      --url "$HEALTH_URL" --timeout 60 --interval 1 --request-timeout 3 --consecutive-successes 5; then
    echo "CRITICAL: 旧版本恢复后的健康门禁失败。" >&2
    rollback_rc=1
  elif ! "$APP_LINK/.venv/bin/python" "$APP_LINK/deploy/http_smoke.py" \
      --base-url "http://127.0.0.1:8765" \
      --asset-file "$APP_LINK/static/vendor/lucide/lucide.min.js"; then
    echo "CRITICAL: 旧版本恢复后的内部页面门禁失败。" >&2
    rollback_rc=1
  elif ! "$MAINTENANCE_COMMAND" off --lock-fd 9; then
    echo "CRITICAL: 旧版本健康，但维护模式无法安全关闭。" >&2
    rollback_rc=1
  elif ! "$APP_LINK/.venv/bin/python" "$APP_LINK/deploy/http_smoke.py" \
      --base-url "$PUBLIC_BASE_URL" \
      --asset-file "$APP_LINK/static/vendor/lucide/lucide.min.js"; then
    if enter_verified_maintenance; then
      echo "CRITICAL: 旧版本恢复后的公网门禁失败，已重新验证维护页面。" >&2
    else
      echo "CRITICAL: 旧版本恢复后的公网门禁失败，且无法确认维护页面。" >&2
    fi
    rollback_rc=1
  fi

  if [[ "$rollback_rc" == "0" ]]; then
    echo "发布失败；旧 release 已恢复并重新通过健康门禁。" >&2
  else
    CLEANUP_RELEASE=0
    echo "CRITICAL: 发布失败且自动回滚不完整，已保留新旧 release 现场。" >&2
  fi
  exit "$failed_status"
}
trap 'rollback $?' ERR
trap 'rollback 129' HUP
trap 'rollback 130' INT
trap 'rollback 143' TERM

"$MAINTENANCE_COMMAND" install-page --lock-fd 9
MAINTENANCE_ON_ATTEMPTED=1
enter_verified_maintenance

CUTOVER_STARTED=1
systemctl stop "$SERVICE_NAME"
if [[ "$PREVIOUS_KIND" == "symlink" ]]; then
  switch_app_link "$RELEASE_DIR"
else
  rm -rf "$LEGACY_RELEASE"
  mv "$APP_LINK" "$LEGACY_RELEASE"
  ln -s "$RELEASE_DIR" "$APP_LINK"
fi

systemctl restart "$SERVICE_NAME"
"$APP_LINK/.venv/bin/python" "$APP_LINK/deploy/validate_server_env.py" "$ENV_FILE"
"$APP_LINK/.venv/bin/python" "$APP_LINK/deploy/health_gate.py" \
  --url "$HEALTH_URL" --timeout 60 --interval 1 --request-timeout 3 --consecutive-successes 5
"$APP_LINK/.venv/bin/python" "$APP_LINK/deploy/http_smoke.py" \
  --base-url "http://127.0.0.1:8765" \
  --asset-file "$APP_LINK/static/vendor/lucide/lucide.min.js"
"$MAINTENANCE_COMMAND" off --lock-fd 9
"$APP_LINK/.venv/bin/python" "$APP_LINK/deploy/http_smoke.py" \
  --base-url "$PUBLIC_BASE_URL" \
  --asset-file "$APP_LINK/static/vendor/lucide/lucide.min.js"

PROMOTED=1
trap - ERR HUP INT TERM
echo "release_promotion=OK release=$RELEASE_ID current=$RELEASE_DIR previous=${PREVIOUS_TARGET:-$LEGACY_RELEASE}"
if [[ "$SERVICE_NAME" == "local-tools-portal" ]]; then
  if ! "$NEW_PYTHON" "$RELEASE_DIR/deploy/archive_system_data.py" --apply --lock-fd 9; then
    echo "storage_retention=FAILED；发布已成功，旧版本清理未完成，需检查留档状态。" >&2
  fi
fi
