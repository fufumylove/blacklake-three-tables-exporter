#!/usr/bin/env bash

set -euo pipefail

APP_DIR="${1:-/opt/local-tools-portal}"
SERVICE_NAME="${SERVICE_NAME:-$(basename "$APP_DIR")}"
ENV_FILE="${ENV_FILE:-/etc/${SERVICE_NAME}.env}"
GENERATED_DIR="${GENERATED_DIR:-$APP_DIR/deploy/generated/$SERVICE_NAME}"
PYTHON_BIN="${PYTHON_BIN:-/opt/local-tools-portal.runtimes/python-$(cat "$APP_DIR/.python-version")/bin/python3.11}"
APP_USER="${APP_USER:-nginx}"
TOOLING_REQUIREMENTS="$APP_DIR/requirements-tooling.txt"
PIP_INDEX_URL="https://pypi.org/simple"
BOOTSTRAP_VENV_CREATED=0
BOOTSTRAP_COMPLETE=0

cleanup_failed_bootstrap_venv() {
  if [[ "$BOOTSTRAP_VENV_CREATED" == "1" && "$BOOTSTRAP_COMPLETE" != "1" ]]; then
    rm -rf -- "$APP_DIR/.venv"
  fi
}
trap cleanup_failed_bootstrap_venv EXIT

cd "$APP_DIR"

if [[ "$SERVICE_NAME" == "local-tools-portal" ]]; then
  "$PYTHON_BIN" -c 'from pathlib import Path; from portal_tools.runtime_storage import require_data_mount; require_data_mount(Path("/var/lib/local-tools-portal"))'
  export TMPDIR=/var/lib/local-tools-portal/deploy-tmp
  export SQLITE_TMPDIR="$TMPDIR"
  export PYTHONDONTWRITEBYTECODE=1
  [[ -d "$TMPDIR" && ! -L "$TMPDIR" ]] || { echo "请先准备数据盘 deploy-tmp 目录。" >&2; exit 1; }
fi

if [[ -e .venv || -L .venv ]]; then
  echo "检测到现有 .venv；bootstrap 只允许首次初始化。后续更新必须使用 update_from_runtime.py 的候选发布流程。" >&2
  exit 1
fi
if command -v systemctl >/dev/null 2>&1 && systemctl is-active --quiet "$SERVICE_NAME"; then
  echo "服务仍在运行，拒绝用 bootstrap 修改现有环境：$SERVICE_NAME" >&2
  exit 1
fi

if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
  echo "未找到 Python 命令：$PYTHON_BIN" >&2
  exit 1
fi

EXPECTED_PYTHON_VERSION="$(<.python-version)"
ACTUAL_PYTHON_VERSION="$($PYTHON_BIN -c 'import platform; print(platform.python_version())')"
if [[ "$ACTUAL_PYTHON_VERSION" != "$EXPECTED_PYTHON_VERSION" ]]; then
  echo "Python 版本不一致：需要 $EXPECTED_PYTHON_VERSION，当前是 $ACTUAL_PYTHON_VERSION。" >&2
  exit 1
fi
if [[ ! -f "$TOOLING_REQUIREMENTS" || -L "$TOOLING_REQUIREMENTS" ]]; then
  echo "缺少普通构建工具锁文件：$TOOLING_REQUIREMENTS" >&2
  exit 1
fi

BOOTSTRAP_VENV_CREATED=1
"$PYTHON_BIN" -m venv .venv
PIP_CONFIG_FILE=/dev/null ./.venv/bin/python -m pip --isolated install \
  --no-cache-dir \
  --disable-pip-version-check \
  --no-deps \
  --require-hashes \
  --only-binary=:all: \
  --index-url "$PIP_INDEX_URL" \
  -r "$TOOLING_REQUIREMENTS"
PIP_CONFIG_FILE=/dev/null ./.venv/bin/python -m pip --isolated install \
  --no-cache-dir \
  --disable-pip-version-check \
  --no-deps \
  --index-url "$PIP_INDEX_URL" \
  --require-hashes \
  --only-binary=:all: \
  -r requirements-hashed.txt
APP_DIR="$APP_DIR" \
SERVICE_NAME="$SERVICE_NAME" \
ENV_FILE="$ENV_FILE" \
PREFLIGHT_USER="$APP_USER" \
./deploy/run_server_preflight.sh

APP_DIR="$APP_DIR" \
SERVICE_NAME="$SERVICE_NAME" \
ENV_FILE="$ENV_FILE" \
SERVICE_TITLE="${SERVICE_TITLE:-$SERVICE_NAME}" \
APP_USER="$APP_USER" \
APP_GROUP="${APP_GROUP:-${APP_USER:-nginx}}" \
SERVER_NAME="${SERVER_NAME:-_}" \
HTTP_SERVER_NAMES="${HTTP_SERVER_NAMES:-${SERVER_NAME:-_}}" \
TLS_SERVER_NAME="${TLS_SERVER_NAME:-}" \
PORTAL_HTTPS_DOMAIN="${PORTAL_HTTPS_DOMAIN:-}" \
PORTAL_HTTPS_COMPANY_DOMAIN="${PORTAL_HTTPS_COMPANY_DOMAIN:-}" \
PORTAL_HTTPS_PATH_PREFIX="${PORTAL_HTTPS_PATH_PREFIX:-}" \
HTTPS_REDIRECT_SERVER_NAME="${HTTPS_REDIRECT_SERVER_NAME:-}" \
NGINX_ENABLE_HTTPS="${NGINX_ENABLE_HTTPS:-false}" \
ACME_WEBROOT="${ACME_WEBROOT:-/var/www/letsencrypt}" \
TLS_CERTIFICATE_PATH="${TLS_CERTIFICATE_PATH:-}" \
TLS_CERTIFICATE_KEY_PATH="${TLS_CERTIFICATE_KEY_PATH:-}" \
CLIENT_MAX_BODY_SIZE="${CLIENT_MAX_BODY_SIZE:-2048m}" \
CLIENT_BODY_TIMEOUT="${CLIENT_BODY_TIMEOUT:-600s}" \
CLIENT_HEADER_TIMEOUT="${CLIENT_HEADER_TIMEOUT:-120s}" \
SEND_TIMEOUT="${SEND_TIMEOUT:-600s}" \
PROXY_CONNECT_TIMEOUT="${PROXY_CONNECT_TIMEOUT:-60s}" \
PROXY_TIMEOUT="${PROXY_TIMEOUT:-600s}" \
UPSTREAM_HOST="${UPSTREAM_HOST:-127.0.0.1}" \
GUNICORN_BIND="${GUNICORN_BIND:-127.0.0.1:8765}" \
UPSTREAM_PORT="${UPSTREAM_PORT:-}" \
PORTAL_PORT="${PORTAL_PORT:-}" \
PORTAL_RUNTIME_DIR="${PORTAL_RUNTIME_DIR:-/var/lib/$SERVICE_NAME}" \
PORTAL_PUBLIC_BASE_URL="${PORTAL_PUBLIC_BASE_URL:-}" \
./deploy/render_server_configs.sh "$GENERATED_DIR"

if [[ ! -f "$ENV_FILE" ]]; then
  echo "还没有检测到环境文件：$ENV_FILE"
  echo "请先参考 $GENERATED_DIR/${SERVICE_NAME}.env.example 创建它。"
fi

echo
echo "Gunicorn 试跑命令："
echo "cd $APP_DIR && set -a && source $ENV_FILE && set +a && ./.venv/bin/gunicorn --config deploy/gunicorn.conf.py wsgi:app"
echo
echo "如需 systemd："
echo "1. 复制 $GENERATED_DIR/$SERVICE_NAME.service 到 /etc/systemd/system/$SERVICE_NAME.service"
echo "2. 复制 $GENERATED_DIR/$SERVICE_NAME-packaging-reminders.service、$SERVICE_NAME-packaging-email-reminders.service、$SERVICE_NAME-packaging-preview-cache-gc.service 及各自 .timer 到 /etc/systemd/system/"
echo "3. 执行 systemctl daemon-reload"
echo "4. 先执行 systemctl enable --now $SERVICE_NAME-packaging-reminders.timer"
echo "5. 若已配置并启用包装邮件提醒，再执行 systemctl enable --now $SERVICE_NAME-packaging-email-reminders.timer"
echo "6. 执行 systemctl enable --now $SERVICE_NAME-packaging-preview-cache-gc.timer"
echo "7. 再执行 systemctl enable --now $SERVICE_NAME"
echo
echo "如需 Nginx："
echo "CentOS / Alibaba Cloud Linux:"
echo "1. 复制 $GENERATED_DIR/$SERVICE_NAME.nginx.conf 到 /etc/nginx/conf.d/$SERVICE_NAME.conf"
echo "2. 执行 nginx -t && systemctl reload nginx"
echo
echo "Ubuntu / Debian:"
echo "1. 复制 $GENERATED_DIR/$SERVICE_NAME.nginx.conf 到 /etc/nginx/sites-available/$SERVICE_NAME.conf"
echo "2. 建立软链接到 /etc/nginx/sites-enabled/"
echo "3. 执行 nginx -t && systemctl reload nginx"

BOOTSTRAP_COMPLETE=1
