#!/usr/bin/env bash

set -euo pipefail

if [[ $# -lt 1 || $# -gt 2 ]]; then
  echo "用法: $0 <user@host> [remote_dir]" >&2
  exit 1
fi

TARGET="$1"
REMOTE_DIR="${2:-/opt/local-tools-portal}"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
LOCAL_PYTHON="${PORTAL_LOCAL_PYTHON:-$PROJECT_DIR/.venv/bin/python}"
SERVICE_NAME="${SERVICE_NAME:-$(basename "$REMOTE_DIR")}"
ENV_FILE="${ENV_FILE:-/etc/${SERVICE_NAME}.env}"
PREFLIGHT_USER="${PREFLIGHT_USER:-__AUTO__}"
INTERNAL_HEALTH_URL="${PORTAL_INTERNAL_HEALTH_URL:-http://127.0.0.1:8765/health}"
INTERNAL_HEALTH_URL_REGEX='^http://127\.0\.0\.1:[0-9]+/[A-Za-z0-9._/?=&%-]*$'
RELEASE_ID="$(date +%Y%m%d%H%M%S)-$$"
RELEASE_ROOT="${REMOTE_DIR}.releases"
RELEASE_DIR="$RELEASE_ROOT/$RELEASE_ID"
MANIFEST_FILE=""
PROMOTION_STARTED=0

if [[ ! "$TARGET" =~ ^[A-Za-z0-9._-]+@[A-Za-z0-9.:-]+$ ]]; then
  echo "SSH 目标格式不合法。" >&2
  exit 1
fi
if [[ ! "$REMOTE_DIR" =~ ^/[A-Za-z0-9._/-]+$ || "$REMOTE_DIR" == "/" || "$REMOTE_DIR" == *".."* ]]; then
  echo "remote_dir 必须是安全的绝对路径，且不能是根目录或包含 ..。" >&2
  exit 1
fi
if [[ ! "$ENV_FILE" =~ ^/[A-Za-z0-9._/-]+$ || "$ENV_FILE" == *".."* ]]; then
  echo "ENV_FILE 必须是安全的绝对路径。" >&2
  exit 1
fi
if [[ ! "$SERVICE_NAME" =~ ^[A-Za-z0-9_.@-]+$ ]]; then
  echo "SERVICE_NAME 格式不合法。" >&2
  exit 1
fi
if [[ "$PREFLIGHT_USER" != "__AUTO__" && ! "$PREFLIGHT_USER" =~ ^[A-Za-z0-9_.-]+$ ]]; then
  echo "PREFLIGHT_USER 格式不合法。" >&2
  exit 1
fi
if [[ ! "$INTERNAL_HEALTH_URL" =~ $INTERNAL_HEALTH_URL_REGEX ]]; then
  echo "内部健康地址只允许 127.0.0.1 的 http URL。" >&2
  exit 1
fi
if [[ "${PORTAL_RESTART_SERVICE:-1}" != "1" ]]; then
  echo "现行发布必须重启服务并通过健康门禁；PORTAL_RESTART_SERVICE 只能为 1。" >&2
  exit 1
fi
if [[ "$(git -C "$PROJECT_DIR" rev-parse --is-inside-work-tree 2>/dev/null || true)" != "true" ]]; then
  echo "发布必须从正式 Git checkout 执行。" >&2
  exit 1
fi
if [[ ! -x "$LOCAL_PYTHON" ]]; then
  echo "发布清单必须由项目虚拟环境生成，未找到：$LOCAL_PYTHON" >&2
  exit 1
fi
if [[ "${PORTAL_ALLOW_DIRTY_DEPLOY:-0}" != "1" ]] && [[ -n "$(git -C "$PROJECT_DIR" status --porcelain --untracked-files=normal)" ]]; then
  echo "工作区不是 clean 状态；请提交改动，或按发布清单做精确文件同步。" >&2
  echo "确需发布当前受控变更时显式设置 PORTAL_ALLOW_DIRTY_DEPLOY=1。" >&2
  exit 1
fi

MANIFEST_FILE="$(mktemp -t local-tools-portal-release.XXXXXX)"
trap 'rm -f "$MANIFEST_FILE"' EXIT
"$LOCAL_PYTHON" "$SCRIPT_DIR/build_release_manifest.py" "$PROJECT_DIR" > "$MANIFEST_FILE"

SSH_CMD=(ssh)
RSYNC_RSH="${PORTAL_RSYNC_RSH:-ssh}"
if [[ -n "${PORTAL_SSH_KEY:-}" ]]; then
  SSH_CMD+=( -i "$PORTAL_SSH_KEY" )
  printf -v QUOTED_SSH_KEY '%q' "$PORTAL_SSH_KEY"
  RSYNC_RSH="ssh -i $QUOTED_SSH_KEY"
fi

cleanup() {
  if [[ -n "$MANIFEST_FILE" ]]; then
    rm -f "$MANIFEST_FILE"
  fi
  if [[ "$PROMOTION_STARTED" == "0" ]]; then
    "${SSH_CMD[@]}" "$TARGET" "rm -rf '$RELEASE_DIR'" >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT

"${SSH_CMD[@]}" "$TARGET" "mkdir -p '$RELEASE_DIR'"
rsync -azR \
  -e "$RSYNC_RSH" \
  --no-owner \
  --no-group \
  --exclude '.git/' \
  --exclude '.idea/' \
  --exclude '.claude/' \
  --exclude '.venv/' \
  --exclude '.runtime/' \
  --exclude '.playwright-cli/' \
  --exclude '.pytest_cache/' \
  --exclude '__pycache__/' \
  --exclude '*.pyc' \
  --exclude '.DS_Store' \
  --exclude '._*' \
  --exclude '.backups/' \
  --exclude 'deploy/generated/' \
  --exclude 'output/' \
  --exclude 'outputs/' \
  --exclude 'tmp/' \
  --from0 \
  --files-from="$MANIFEST_FILE" \
  "$PROJECT_DIR"/ "$TARGET:$RELEASE_DIR/"

"${SSH_CMD[@]}" "$TARGET" "set -euo pipefail; find '$RELEASE_DIR/tool_library/scripts' -type f -name '._*' -delete 2>/dev/null || true; find '$RELEASE_DIR' -type d -exec chmod a+rx {} +; find '$RELEASE_DIR' -type f -exec chmod a+r {} +"

if ! "${SSH_CMD[@]}" "$TARGET" "test -x '$REMOTE_DIR/.venv/bin/python'"; then
  "${SSH_CMD[@]}" "$TARGET" "set -euo pipefail; mkdir -p '$REMOTE_DIR'; rsync -a '$RELEASE_DIR/' '$REMOTE_DIR/'; rm -rf '$RELEASE_DIR'"
  PROMOTION_STARTED=1
  echo "bootstrap_required=1：代码已放置，但服务尚无虚拟环境；请按 README 执行 bootstrap_remote.sh。" >&2
  exit 2
fi

PROMOTION_STARTED=1
"${SSH_CMD[@]}" "$TARGET" \
  "'$RELEASE_DIR/deploy/promote_release.sh' '$RELEASE_DIR' '$REMOTE_DIR' '$SERVICE_NAME' '$ENV_FILE' '$RELEASE_ID' '$INTERNAL_HEALTH_URL' '$PREFLIGHT_USER'"

rm -f "$MANIFEST_FILE"
trap - EXIT
echo "代码、完整 Python 锁与系统能力已在固定 release 中验证，并完成受控切换（后续 release 为原子切换）：$TARGET:$REMOTE_DIR"
