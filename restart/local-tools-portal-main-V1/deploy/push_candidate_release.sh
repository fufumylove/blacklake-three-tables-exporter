#!/usr/bin/env bash

# Deliver an already-built candidate source tree without consulting the caller's
# worktree. The manifest-bound candidate is uploaded first, then a root-only
# systemd transient job performs the locked promotion independently of SSH.

set -euo pipefail

STATUS_ONLY=0
STATUS_RELEASE_ID=""
if [[ "${1:-}" == "--status" ]]; then
  if [[ $# -lt 3 || $# -gt 4 ]]; then
    echo "用法: $0 --status <release_id> <user@host> [remote_dir]" >&2
    exit 1
  fi
  STATUS_ONLY=1
  STATUS_RELEASE_ID="$2"
  TARGET="$3"
  REMOTE_DIR="${4:-/opt/local-tools-portal}"
  CANDIDATE_ROOT=""
else
  if [[ $# -lt 2 || $# -gt 3 ]]; then
    echo "用法: $0 <candidate_root> <user@host> [remote_dir]" >&2
    exit 1
  fi
  CANDIDATE_ROOT="$1"
  TARGET="$2"
  REMOTE_DIR="${3:-/opt/local-tools-portal}"
fi

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd -P)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/.." && pwd -P)"
VERIFY_SCRIPT="$SCRIPT_DIR/verify_release_candidate.py"
JOB_RUNNER="$SCRIPT_DIR/run_candidate_release_job.sh"
LOCAL_PYTHON="${PORTAL_CANDIDATE_PYTHON:-python3}"
SERVICE_NAME="${SERVICE_NAME:-$(basename "$REMOTE_DIR")}"
ENV_FILE="${ENV_FILE:-/etc/$SERVICE_NAME.env}"
PREFLIGHT_USER="${PREFLIGHT_USER:-__AUTO__}"
INTERNAL_HEALTH_URL="${PORTAL_INTERNAL_HEALTH_URL:-http://127.0.0.1:8765/health}"
INTERNAL_HEALTH_URL_REGEX='^http://127\.0\.0\.1:[0-9]+/[A-Za-z0-9._/?=&%-]*$'
if [[ "$STATUS_ONLY" == "1" ]]; then
  RELEASE_ID="$STATUS_RELEASE_ID"
else
  RELEASE_ID="${PORTAL_CANDIDATE_RELEASE_ID:-$(date +%Y%m%d%H%M%S)-$$}"
fi

RELEASE_ROOT="$REMOTE_DIR.releases"
RELEASE_DIR="$RELEASE_ROOT/$RELEASE_ID"
REMOTE_JOB_ROOT="$RELEASE_ROOT/.candidate-jobs"
if [[ "$REMOTE_DIR" == "/opt/local-tools-portal" ]]; then
  REMOTE_JOB_ROOT="/var/lib/local-tools-portal/deployment-jobs"
fi
REMOTE_JOB_DIR="$REMOTE_JOB_ROOT/$RELEASE_ID"
REMOTE_MANIFEST="$REMOTE_JOB_DIR/source-manifest.jsonl"
REMOTE_BASE_MANIFEST="$REMOTE_JOB_DIR/base-source-manifest.jsonl"
REMOTE_VERIFIER="$REMOTE_JOB_DIR/verify_release_candidate.py"
REMOTE_JOB_RUNNER="$REMOTE_JOB_DIR/run_candidate_release_job.sh"
REMOTE_JOB_STATUS="$REMOTE_JOB_DIR/status"
REMOTE_JOB_RESULT="$REMOTE_JOB_DIR/result"
REMOTE_JOB_LOG="$REMOTE_JOB_DIR/job.log"
UNIT_NAME="local-tools-portal-candidate-$RELEASE_ID.service"
LOCK_FILE="/run/lock/$SERVICE_NAME.deploy.lock"
JOB_TIMEOUT_SECONDS="${PORTAL_CANDIDATE_JOB_TIMEOUT_SECONDS:-3600}"
WAIT_TIMEOUT_SECONDS="${PORTAL_CANDIDATE_WAIT_TIMEOUT_SECONDS:-3900}"
RECONNECT_TIMEOUT_SECONDS="${PORTAL_CANDIDATE_RECONNECT_TIMEOUT_SECONDS:-300}"
POLL_SECONDS="${PORTAL_CANDIDATE_POLL_SECONDS:-5}"

LOCAL_MANIFEST_FILE=""
REMOTE_TOUCHED=0
PROMOTION_IN_FLIGHT=0
PROMOTION_CONFIRMED=0
JOB_LAUNCH_ATTEMPTED=0
REMOTE_CLEAN=0
EXPECTED_BASE_RELEASE_ID=""
EXPECTED_BASE_MANIFEST_SHA256=""
EXPECTED_CANDIDATE_MANIFEST_SHA256=""
EXPECTED_VERIFIER_SHA256=""
EXPECTED_RUNNER_SHA256=""
EXPECTED_CURRENT=""
JOB_STATE=""
JOB_REASON=""
JOB_EXIT_CODE=""
JOB_BASE_RELEASE_ID=""
JOB_CURRENT_STATE=""
JOB_SERVICE_ACTIVE=""
SNAPSHOT_OUTPUT=""

is_safe_absolute_path() {
  local value="$1"
  local segment=""
  local path_without_root=""
  local -a path_segments=()
  if [[ ! "$value" =~ ^/([A-Za-z0-9._-]+/)*[A-Za-z0-9._-]+$ ]]; then
    return 1
  fi
  path_without_root="${value#/}"
  IFS=/ read -r -a path_segments <<< "$path_without_root"
  for segment in "${path_segments[@]}"; do
    if [[ "$segment" == "." || "$segment" == ".." ]]; then
      return 1
    fi
  done
}

if [[ ! "$TARGET" =~ ^[A-Za-z0-9._-]+@[A-Za-z0-9.:-]+$ ]]; then
  echo "SSH 目标格式不合法。" >&2
  exit 1
fi
if ! is_safe_absolute_path "$REMOTE_DIR"; then
  echo "remote_dir 必须是规范、安全且非根目录的绝对路径。" >&2
  exit 1
fi
if ! is_safe_absolute_path "$ENV_FILE"; then
  echo "ENV_FILE 必须是规范、安全的绝对路径。" >&2
  exit 1
fi
if ! is_safe_absolute_path "$LOCK_FILE"; then
  echo "部署锁路径必须是规范、安全的绝对路径。" >&2
  exit 1
fi
if [[ ! "$SERVICE_NAME" =~ ^[A-Za-z0-9_.@-]+$ ]]; then
  echo "SERVICE_NAME 格式不合法。" >&2
  exit 1
fi
if [[ ! "$RELEASE_ID" =~ ^[0-9]{14}-[0-9]+$ ]]; then
  echo "release_id 必须是安全的时间戳与数字序号。" >&2
  exit 1
fi
if [[ "$UNIT_NAME" != "local-tools-portal-candidate-$RELEASE_ID.service" ]]; then
  echo "候选远端作业 unit 名称不安全。" >&2
  exit 1
fi
if [[ "$PREFLIGHT_USER" != "__AUTO__" && ! "$PREFLIGHT_USER" =~ ^[A-Za-z0-9_.-]+$ ]]; then
  echo "PREFLIGHT_USER 格式不合法。" >&2
  exit 1
fi
if [[ ! "$INTERNAL_HEALTH_URL" =~ $INTERNAL_HEALTH_URL_REGEX || \
      "$INTERNAL_HEALTH_URL" != "http://127.0.0.1:8765/health" ]]; then
  echo "正式候选的内部健康地址必须是固定的本机 8765 /health。" >&2
  exit 1
fi
if [[ ! "$JOB_TIMEOUT_SECONDS" =~ ^[0-9]+$ || \
      "$JOB_TIMEOUT_SECONDS" -lt 600 || "$JOB_TIMEOUT_SECONDS" -gt 7200 ]]; then
  echo "PORTAL_CANDIDATE_JOB_TIMEOUT_SECONDS 必须是 600 到 7200 秒。" >&2
  exit 1
fi
if [[ ! "$WAIT_TIMEOUT_SECONDS" =~ ^[0-9]+$ || \
      "$WAIT_TIMEOUT_SECONDS" -lt 1 || "$WAIT_TIMEOUT_SECONDS" -gt 7500 ]]; then
  echo "PORTAL_CANDIDATE_WAIT_TIMEOUT_SECONDS 必须是 1 到 7500 秒。" >&2
  exit 1
fi
if [[ ! "$RECONNECT_TIMEOUT_SECONDS" =~ ^[0-9]+$ || \
      "$RECONNECT_TIMEOUT_SECONDS" -lt 1 || "$RECONNECT_TIMEOUT_SECONDS" -gt 1800 ]]; then
  echo "PORTAL_CANDIDATE_RECONNECT_TIMEOUT_SECONDS 必须是 1 到 1800 秒。" >&2
  exit 1
fi
if [[ ! "$POLL_SECONDS" =~ ^([1-9][0-9]*([.][0-9]+)?|0[.][0-9]*[1-9][0-9]*)$ || \
      ${#POLL_SECONDS} -gt 8 ]]; then
  echo "PORTAL_CANDIDATE_POLL_SECONDS 必须是简短的正数。" >&2
  exit 1
fi
if [[ "${PORTAL_RESTART_SERVICE:-1}" != "1" ]]; then
  echo "现行发布必须重启服务并通过健康门禁；PORTAL_RESTART_SERVICE 只能为 1。" >&2
  exit 1
fi
if [[ "${PORTAL_CANDIDATE_DRY_RUN:-0}" != "0" && "${PORTAL_CANDIDATE_DRY_RUN:-0}" != "1" ]]; then
  echo "PORTAL_CANDIDATE_DRY_RUN 只能为 0 或 1。" >&2
  exit 1
fi
if [[ "$(git -C "$PROJECT_DIR" rev-parse --is-inside-work-tree 2>/dev/null || true)" != "true" ]]; then
  echo "候选交付工具必须从正式 Git checkout 执行。" >&2
  exit 1
fi
if [[ -n "$(git -C "$PROJECT_DIR" status --porcelain --untracked-files=normal)" ]]; then
  echo "候选交付工具自身所在 worktree 必须是 clean；请从独立已提交 checkout 执行。" >&2
  exit 1
fi
if [[ ! -f "$VERIFY_SCRIPT" || -L "$VERIFY_SCRIPT" || \
      ! -f "$JOB_RUNNER" || -L "$JOB_RUNNER" ]]; then
  echo "候选交付缺少本地清单验证器或持久作业执行器。" >&2
  exit 1
fi
if ! command -v "$LOCAL_PYTHON" >/dev/null 2>&1; then
  echo "候选交付本地 Python 不可用：$LOCAL_PYTHON" >&2
  exit 1
fi

SSH_CMD=(ssh -o BatchMode=yes -o ConnectTimeout=15 -o ServerAliveInterval=15 -o ServerAliveCountMax=3)
RSYNC_RSH="${PORTAL_RSYNC_RSH:-ssh -o BatchMode=yes -o ConnectTimeout=15 -o ServerAliveInterval=15 -o ServerAliveCountMax=3}"
if [[ -n "${PORTAL_SSH_KEY:-}" ]]; then
  SSH_CMD+=( -i "$PORTAL_SSH_KEY" )
  printf -v QUOTED_SSH_KEY '%q' "$PORTAL_SSH_KEY"
  RSYNC_RSH="ssh -o BatchMode=yes -o ConnectTimeout=15 -o ServerAliveInterval=15 -o ServerAliveCountMax=3 -i $QUOTED_SSH_KEY"
fi

remote_job_snapshot() {
  "${SSH_CMD[@]}" "$TARGET" "/bin/bash -s -- '$REMOTE_JOB_DIR' '$RELEASE_DIR' '$REMOTE_DIR' '$UNIT_NAME' '$SERVICE_NAME' '$RELEASE_ID'" <<'REMOTE_SNAPSHOT'
set -u
job_dir="$1"
release_dir="$2"
app_link="$3"
unit_name="$4"
service_name="$5"
release_id="$6"
status_file="$job_dir/status"
result_file="$job_dir/result"

emit_record() {
  printf 'schema=1\nstate=%s\nreason=%s\nexit_code=%s\nrelease_id=%s\nunit_name=%s\nbase_release_id=%s\ncurrent_state=%s\nservice_active=%s\n' \
    "$1" "$2" "$3" "$release_id" "$unit_name" "$4" "$5" "$6"
}

canonical_record() {
  local record="$1"
  local schema state reason exit_code record_release record_unit base_release current_state service_active
  schema="$(sed -n 's/^schema=//p' "$record" | head -n 1)"
  state="$(sed -n 's/^state=//p' "$record" | head -n 1)"
  reason="$(sed -n 's/^reason=//p' "$record" | head -n 1)"
  exit_code="$(sed -n 's/^exit_code=//p' "$record" | head -n 1)"
  record_release="$(sed -n 's/^release_id=//p' "$record" | head -n 1)"
  record_unit="$(sed -n 's/^unit_name=//p' "$record" | head -n 1)"
  base_release="$(sed -n 's/^base_release_id=//p' "$record" | head -n 1)"
  current_state="$(sed -n 's/^current_state=//p' "$record" | head -n 1)"
  service_active="$(sed -n 's/^service_active=//p' "$record" | head -n 1)"
  if [[ "$schema" != "1" || "$record_release" != "$release_id" || "$record_unit" != "$unit_name" || \
        ! "$state" =~ ^(queued|running|succeeded|failed)$ || ! "$reason" =~ ^[a-z0-9_]+$ || \
        ! "$exit_code" =~ ^[0-9]+$ || ! "$base_release" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ || \
        ! "$current_state" =~ ^(expected|candidate|other|missing|unknown)$ || ! "$service_active" =~ ^(0|1|unknown)$ ]]; then
    emit_record failed unsafe_job_record 126 unknown unknown unknown
    return
  fi
  emit_record "$state" "$reason" "$exit_code" "$base_release" "$current_state" "$service_active"
}

current_target="$(readlink -f "$app_link" 2>/dev/null || true)"
if [[ ! -e "$job_dir" ]]; then
  if [[ "$current_target" == "$release_dir" ]] && systemctl is-active --quiet "$service_name"; then
    emit_record succeeded sidecars_already_cleaned 0 unknown candidate 1
  else
    emit_record missing job_not_found 127 unknown unknown unknown
  fi
  exit 0
fi
if [[ ! -d "$job_dir" || -L "$job_dir" || \
      "$(stat -c '%u' "$job_dir" 2>/dev/null || true)" != "$(id -u)" || \
      "$(stat -c '%a' "$job_dir" 2>/dev/null || true)" != "700" ]]; then
  emit_record failed unsafe_job_directory 126 unknown unknown unknown
  exit 0
fi
# The runner writes its result before exiting. Observe the unit first so a
# result created during this query cannot be mistaken for a missing result.
unit_state="$(systemctl show "$unit_name" --property=ActiveState --value 2>/dev/null || true)"
if [[ -e "$result_file" ]]; then
  if [[ ! -f "$result_file" || -L "$result_file" || \
        "$(stat -c '%u' "$result_file" 2>/dev/null || true)" != "$(id -u)" || \
        "$(stat -c '%a' "$result_file" 2>/dev/null || true)" != "600" ]]; then
    emit_record failed unsafe_result_sidecar 126 unknown unknown unknown
  else
    canonical_record "$result_file"
  fi
  exit 0
fi
if [[ "$unit_state" =~ ^(active|activating|deactivating|reloading)$ ]]; then
  if [[ -f "$status_file" && ! -L "$status_file" && \
        "$(stat -c '%u' "$status_file" 2>/dev/null || true)" == "$(id -u)" && \
        "$(stat -c '%a' "$status_file" 2>/dev/null || true)" == "600" ]]; then
    canonical_record "$status_file"
  else
    emit_record failed unsafe_status_sidecar 126 unknown unknown unknown
  fi
elif [[ "$unit_state" == "failed" ]]; then
  emit_record failed unit_failed_without_result 125 unknown unknown unknown
elif [[ -f "$status_file" && ! -L "$status_file" && \
        "$(stat -c '%u' "$status_file" 2>/dev/null || true)" == "$(id -u)" && \
        "$(stat -c '%a' "$status_file" 2>/dev/null || true)" == "600" ]]; then
  record="$(canonical_record "$status_file")"
  record_state="$(sed -n 's/^state=//p' <<< "$record")"
  if [[ "$record_state" =~ ^(queued|running)$ ]]; then
    record_base="$(sed -n 's/^base_release_id=//p' <<< "$record")"
    emit_record failed unit_exited_without_result 125 "$record_base" unknown unknown
  else
    printf '%s\n' "$record"
  fi
else
  emit_record failed unsafe_status_sidecar 126 unknown unknown unknown
fi
REMOTE_SNAPSHOT
}

parse_job_snapshot() {
  local payload="$1"
  JOB_STATE="$(sed -n 's/^state=//p' <<< "$payload" | head -n 1)"
  JOB_REASON="$(sed -n 's/^reason=//p' <<< "$payload" | head -n 1)"
  JOB_EXIT_CODE="$(sed -n 's/^exit_code=//p' <<< "$payload" | head -n 1)"
  JOB_BASE_RELEASE_ID="$(sed -n 's/^base_release_id=//p' <<< "$payload" | head -n 1)"
  JOB_CURRENT_STATE="$(sed -n 's/^current_state=//p' <<< "$payload" | head -n 1)"
  JOB_SERVICE_ACTIVE="$(sed -n 's/^service_active=//p' <<< "$payload" | head -n 1)"
  if [[ "$(sed -n 's/^schema=//p' <<< "$payload" | head -n 1)" != "1" || \
        "$(sed -n 's/^release_id=//p' <<< "$payload" | head -n 1)" != "$RELEASE_ID" || \
        "$(sed -n 's/^unit_name=//p' <<< "$payload" | head -n 1)" != "$UNIT_NAME" || \
        ! "$JOB_STATE" =~ ^(missing|queued|running|succeeded|failed)$ || \
        ! "$JOB_REASON" =~ ^[a-z0-9_]+$ || ! "$JOB_EXIT_CODE" =~ ^[0-9]+$ || \
        ! "$JOB_BASE_RELEASE_ID" =~ ^([A-Za-z0-9][A-Za-z0-9._-]*|unknown)$ || \
        ! "$JOB_CURRENT_STATE" =~ ^(expected|candidate|other|missing|unknown)$ || \
        ! "$JOB_SERVICE_ACTIVE" =~ ^(0|1|unknown)$ ]]; then
    return 1
  fi
}

remote_postcheck_success() {
  "${SSH_CMD[@]}" "$TARGET" "/bin/bash -s -- '$REMOTE_DIR' '$RELEASE_DIR' '$SERVICE_NAME'" <<'REMOTE_POSTCHECK'
set -euo pipefail
app_link="$1"
release_dir="$2"
service_name="$3"
test "$(readlink -f "$app_link" 2>/dev/null || true)" = "$release_dir"
systemctl is-active --quiet "$service_name"
REMOTE_POSTCHECK
}

remote_unit_is_inactive() {
  "${SSH_CMD[@]}" "$TARGET" "/bin/bash -s -- '$UNIT_NAME'" <<'REMOTE_UNIT'
set -u
unit_state="$(systemctl show "$1" --property=ActiveState --value 2>/dev/null || true)"
[[ ! "$unit_state" =~ ^(active|activating|deactivating|reloading)$ ]]
REMOTE_UNIT
}

remote_cleanup_success_sidecars() {
  "${SSH_CMD[@]}" "$TARGET" "/bin/bash -s -- '$REMOTE_JOB_DIR' '$REMOTE_JOB_ROOT' '$REMOTE_DIR' '$RELEASE_DIR' '$SERVICE_NAME' '$UNIT_NAME'" <<'REMOTE_CLEAN_SUCCESS'
set -euo pipefail
job_dir="$1"
job_root="$2"
app_link="$3"
release_dir="$4"
service_name="$5"
unit_name="$6"
test "$(readlink -f "$app_link" 2>/dev/null || true)" = "$release_dir"
systemctl is-active --quiet "$service_name"
unit_state="$(systemctl show "$unit_name" --property=ActiveState --value 2>/dev/null || true)"
[[ ! "$unit_state" =~ ^(active|activating|deactivating|reloading)$ ]]
if [[ -e "$job_dir" ]]; then
  test -d "$job_dir" && ! test -L "$job_dir"
  test "$(stat -c '%u' "$job_dir")" = "$(id -u)"
  test "$(stat -c '%a' "$job_dir")" = "700"
  shopt -s nullglob dotglob
  entries=("$job_dir"/*)
  for path in "${entries[@]}"; do
    name="$(basename "$path")"
    case "$name" in
      source-manifest.jsonl|base-source-manifest.jsonl|verify_release_candidate.py|run_candidate_release_job.sh|status|result|job.log) ;;
      *) echo "unexpected candidate sidecar: $name" >&2; exit 73 ;;
    esac
    test -f "$path" && ! test -L "$path"
    test "$(stat -c '%u' "$path")" = "$(id -u)"
    test "$(stat -c '%a' "$path")" = "600"
  done
  for path in "${entries[@]}"; do
    rm -f -- "$path"
  done
  rmdir -- "$job_dir"
  rmdir -- "$job_root" 2>/dev/null || true
fi
REMOTE_CLEAN_SUCCESS
}

remote_cleanup_prelaunch() {
  "${SSH_CMD[@]}" "$TARGET" "/bin/bash -s -- '$REMOTE_JOB_DIR' '$REMOTE_JOB_ROOT' '$REMOTE_DIR' '$RELEASE_DIR' '$RELEASE_ROOT' '$UNIT_NAME'" <<'REMOTE_CLEAN_PRELAUNCH'
set -euo pipefail
job_dir="$1"
job_root="$2"
app_link="$3"
release_dir="$4"
release_root="$5"
unit_name="$6"
[[ "$release_dir" == "$release_root"/* && "$job_dir" == "$job_root"/* ]]
test "$(readlink -f "$app_link" 2>/dev/null || true)" != "$release_dir"
unit_state="$(systemctl show "$unit_name" --property=ActiveState --value 2>/dev/null || true)"
[[ ! "$unit_state" =~ ^(active|activating|deactivating|reloading)$ ]]
if [[ -e "$release_dir" ]]; then
  test -d "$release_dir" && ! test -L "$release_dir"
  rm -rf -- "$release_dir"
fi
if [[ -e "$job_dir" ]]; then
  test -d "$job_dir" && ! test -L "$job_dir"
  rm -rf -- "$job_dir"
  rmdir -- "$job_root" 2>/dev/null || true
fi
REMOTE_CLEAN_PRELAUNCH
}

remote_failure_postcheck() {
  local expected_current="$RELEASE_ROOT/$JOB_BASE_RELEASE_ID"
  "${SSH_CMD[@]}" "$TARGET" "/bin/bash -s -- '$REMOTE_DIR' '$RELEASE_DIR' '$expected_current' '$SERVICE_NAME' '$JOB_REASON'" <<'REMOTE_FAILURE_CHECK'
set -euo pipefail
app_link="$1"
release_dir="$2"
expected_current="$3"
service_name="$4"
reason="$5"
current_target="$(readlink -f "$app_link" 2>/dev/null || true)"
systemctl is-active --quiet "$service_name"
if [[ "$reason" == "base_stale" ]]; then
  test "$current_target" != "$release_dir"
else
  test "$current_target" = "$expected_current"
fi
REMOTE_FAILURE_CHECK
}

cleanup() {
  if [[ -n "$LOCAL_MANIFEST_FILE" ]]; then
    rm -f -- "$LOCAL_MANIFEST_FILE"
  fi
  if [[ "$STATUS_ONLY" == "1" || "$REMOTE_TOUCHED" != "1" || "$REMOTE_CLEAN" == "1" ]]; then
    return
  fi
  if [[ "$JOB_LAUNCH_ATTEMPTED" == "1" || "$PROMOTION_IN_FLIGHT" == "1" ]]; then
    echo "远端持久作业已经尝试启动且结果未确认；保留候选暂存与受限 sidecar。" >&2
    echo "可重连查询: $0 --status $RELEASE_ID <configured-target> <configured-remote-dir>" >&2
    return
  fi
  remote_cleanup_prelaunch >/dev/null 2>&1 || \
    echo "候选尚未启动，但自动清理未能确认安全边界；已保留暂存以供诊断。" >&2
}
trap cleanup EXIT

finish_success() {
  local wait_started="$SECONDS"
  if ! remote_postcheck_success; then
    echo "作业报告成功，但 current 或服务复核失败；保留 sidecar。" >&2
    return 1
  fi
  while ! remote_unit_is_inactive >/dev/null 2>&1; do
    if (( SECONDS - wait_started >= RECONNECT_TIMEOUT_SECONDS )); then
      echo "作业已成功，但尚未确认远端 unit 退出；保留 sidecar，稍后重查。" >&2
      return 75
    fi
    sleep "$POLL_SECONDS"
  done
  if ! remote_cleanup_success_sidecars; then
    echo "current 与服务已确认，但 sidecar 安全清理失败；请按 release_id 人工复核。" >&2
    return 1
  fi
  PROMOTION_CONFIRMED=1
  PROMOTION_IN_FLIGHT=0
  REMOTE_CLEAN=1
  echo "candidate_job_state=succeeded release_id=$RELEASE_ID current_verified=1 service_active=1 sidecars_cleaned=1"
}

report_failure() {
  local postcheck="0"
  if [[ "$JOB_BASE_RELEASE_ID" != "unknown" ]] && remote_failure_postcheck >/dev/null 2>&1; then
    postcheck="1"
  fi
  echo "candidate_job_state=failed release_id=$RELEASE_ID reason=$JOB_REASON exit_code=$JOB_EXIT_CODE old_current_and_service_verified=$postcheck" >&2
  echo "诊断 sidecar 保留于远端受限目录：$REMOTE_JOB_DIR" >&2
  if [[ "$postcheck" != "1" ]]; then
    echo "严重：失败后无法确认安全 current 与服务状态，请立即人工复核。" >&2
  fi
  return 1
}

query_once() {
  if ! SNAPSHOT_OUTPUT="$(remote_job_snapshot 2>/dev/null)"; then
    return 75
  fi
  if ! parse_job_snapshot "$SNAPSHOT_OUTPUT"; then
    echo "远端作业状态记录格式不可信。" >&2
    return 1
  fi
}

if [[ "$STATUS_ONLY" == "1" ]]; then
  status_rc=0
  query_once || status_rc=$?
  if [[ "$status_rc" != "0" ]]; then
    echo "无法安全查询候选作业：release_id=$RELEASE_ID" >&2
    exit "$status_rc"
  fi
  case "$JOB_STATE" in
    queued|running)
      echo "candidate_job_state=$JOB_STATE release_id=$RELEASE_ID unit=$UNIT_NAME"
      exit 0
      ;;
    succeeded)
      finish_success
      exit $?
      ;;
    failed)
      report_failure
      exit $?
      ;;
    missing)
      echo "未找到候选作业：release_id=$RELEASE_ID" >&2
      exit 1
      ;;
  esac
fi

if [[ ! -d "$CANDIDATE_ROOT" || -L "$CANDIDATE_ROOT" ]]; then
  echo "candidate_root 必须是非链接目录。" >&2
  exit 1
fi
CANDIDATE_ROOT="$(cd "$CANDIDATE_ROOT" && pwd -P)"
SOURCE_DIR="$CANDIDATE_ROOT/source"
EVIDENCE_DIR="$CANDIDATE_ROOT/evidence"
CANDIDATE_MANIFEST="$EVIDENCE_DIR/source-manifest.jsonl"
BASE_MANIFEST="$EVIDENCE_DIR/base-source-manifest.jsonl"
CANDIDATE_METADATA="$EVIDENCE_DIR/metadata.json"
if [[ ! -d "$SOURCE_DIR" || -L "$SOURCE_DIR" ]]; then
  echo "candidate_root 缺少非链接 source 目录。" >&2
  exit 1
fi
if [[ ! -d "$EVIDENCE_DIR" || -L "$EVIDENCE_DIR" ]]; then
  echo "candidate_root 缺少非链接 evidence 目录。" >&2
  exit 1
fi
for evidence_file in "$CANDIDATE_MANIFEST" "$BASE_MANIFEST" "$CANDIDATE_METADATA"; do
  if [[ ! -f "$evidence_file" || -L "$evidence_file" ]]; then
    echo "candidate_root 缺少普通且完整的 evidence 文件。" >&2
    exit 1
  fi
done

LOCAL_MANIFEST_FILE="$(mktemp -t local-tools-portal-candidate-manifest.XXXXXX)"
DELIVERY_BINDING="$("$LOCAL_PYTHON" "$VERIFY_SCRIPT" \
  --source-dir "$SOURCE_DIR" \
  --manifest "$CANDIDATE_MANIFEST" \
  --metadata "$CANDIDATE_METADATA" \
  --format delivery-binding)"
IFS=$'\t' read -r EXPECTED_BASE_RELEASE_ID EXPECTED_CANDIDATE_MANIFEST_SHA256 EXPECTED_BASE_MANIFEST_SHA256 <<< "$DELIVERY_BINDING"
if [[ ! "$EXPECTED_BASE_RELEASE_ID" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || \
   [[ ! "$EXPECTED_CANDIDATE_MANIFEST_SHA256" =~ ^[a-f0-9]{64}$ ]] || \
   [[ ! "$EXPECTED_BASE_MANIFEST_SHA256" =~ ^[a-f0-9]{64}$ ]]; then
  echo "候选交付元数据没有生成安全、完整的基线与清单锚点。" >&2
  exit 1
fi
"$LOCAL_PYTHON" "$VERIFY_SCRIPT" \
  --source-dir "$SOURCE_DIR" \
  --manifest "$CANDIDATE_MANIFEST" \
  --metadata "$CANDIDATE_METADATA" \
  --expected-manifest-sha256 "$EXPECTED_CANDIDATE_MANIFEST_SHA256" \
  --format nul > "$LOCAL_MANIFEST_FILE"
EXPECTED_CURRENT="$RELEASE_ROOT/$EXPECTED_BASE_RELEASE_ID"
EXPECTED_VERIFIER_SHA256="$("$LOCAL_PYTHON" -c 'import hashlib, pathlib, sys; print(hashlib.sha256(pathlib.Path(sys.argv[1]).read_bytes()).hexdigest())' "$VERIFY_SCRIPT")"
EXPECTED_RUNNER_SHA256="$("$LOCAL_PYTHON" -c 'import hashlib, pathlib, sys; print(hashlib.sha256(pathlib.Path(sys.argv[1]).read_bytes()).hexdigest())' "$JOB_RUNNER")"

if [[ "${PORTAL_CANDIDATE_DRY_RUN:-0}" == "1" ]]; then
  echo "candidate_release_dry_run=OK source_only=1 persistent_job=1"
  exit 0
fi

if ! "${SSH_CMD[@]}" "$TARGET" "/bin/bash -s -- '$REMOTE_DIR' '$EXPECTED_CURRENT' '$SERVICE_NAME'" <<'REMOTE_PREFLIGHT'
set -euo pipefail
app_link="$1"
expected_current="$2"
service_name="$3"
current="$(readlink -f "$app_link" 2>/dev/null || true)"
expected="$(readlink -f "$expected_current" 2>/dev/null || true)"
test -n "$expected" && test "$current" = "$expected"
test -x "$app_link/.venv/bin/python"
test -f "$expected_current/deploy/secure_deploy_lock.py" && ! test -L "$expected_current/deploy/secure_deploy_lock.py"
command -v systemd-run >/dev/null
command -v systemctl >/dev/null
systemd-run --help | grep -q -- '--collect'
systemctl is-active --quiet "$service_name"
REMOTE_PREFLIGHT
then
  echo "当前基线、服务或 systemd 持久作业能力未通过交付前置检查。" >&2
  exit 1
fi

"${SSH_CMD[@]}" "$TARGET" "/bin/bash -s -- '$RELEASE_DIR' '$REMOTE_JOB_ROOT' '$REMOTE_JOB_DIR'" <<'REMOTE_PREPARE'
set -euo pipefail
release_dir="$1"
job_root="$2"
job_dir="$3"
umask 077
if [[ "$job_root" == "/var/lib/local-tools-portal/deployment-jobs" ]]; then
  mountpoint -q /var/lib/local-tools-portal
  test "$(stat -c '%d' /)" != "$(stat -c '%d' /var/lib/local-tools-portal)"
fi
mkdir -- "$release_dir"
if [[ -e "$job_root" ]]; then
  test -d "$job_root" && ! test -L "$job_root"
  test "$(stat -c '%u' "$job_root")" = "$(id -u)"
  chmod 700 "$job_root"
else
  mkdir -m 700 -- "$job_root"
fi
mkdir -m 700 -- "$job_dir"
REMOTE_PREPARE
REMOTE_TOUCHED=1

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
  --files-from="$LOCAL_MANIFEST_FILE" \
  "$SOURCE_DIR"/ "$TARGET:$RELEASE_DIR/"

for delivery_sidecar in \
  "$CANDIDATE_MANIFEST:$REMOTE_MANIFEST" \
  "$BASE_MANIFEST:$REMOTE_BASE_MANIFEST" \
  "$VERIFY_SCRIPT:$REMOTE_VERIFIER" \
  "$JOB_RUNNER:$REMOTE_JOB_RUNNER"; do
  local_sidecar="${delivery_sidecar%%:*}"
  remote_sidecar="${delivery_sidecar#*:}"
  rsync -az -e "$RSYNC_RSH" --no-owner --no-group \
    "$local_sidecar" "$TARGET:$remote_sidecar"
done

"${SSH_CMD[@]}" "$TARGET" "/bin/bash -s -- '$REMOTE_JOB_DIR' '$REMOTE_MANIFEST' '$REMOTE_BASE_MANIFEST' '$REMOTE_VERIFIER' '$REMOTE_JOB_RUNNER' '$EXPECTED_CANDIDATE_MANIFEST_SHA256' '$EXPECTED_BASE_MANIFEST_SHA256' '$EXPECTED_VERIFIER_SHA256' '$EXPECTED_RUNNER_SHA256' '$REMOTE_JOB_STATUS' '$EXPECTED_BASE_RELEASE_ID' '$RELEASE_ID' '$UNIT_NAME'" <<'REMOTE_BIND_SIDECARS'
set -euo pipefail
job_dir="$1"
candidate_manifest="$2"
base_manifest="$3"
verifier="$4"
runner="$5"
candidate_sha="$6"
base_sha="$7"
verifier_sha="$8"
runner_sha="$9"
status_file="${10}"
base_release_id="${11}"
release_id="${12}"
unit_name="${13}"
test -d "$job_dir" && ! test -L "$job_dir"
chmod 700 "$job_dir"
for sidecar in "$candidate_manifest" "$base_manifest" "$verifier" "$runner"; do
  test -f "$sidecar" && ! test -L "$sidecar"
  chmod 600 "$sidecar"
done
test "$(sha256sum "$candidate_manifest" | awk '{print $1}')" = "$candidate_sha"
test "$(sha256sum "$base_manifest" | awk '{print $1}')" = "$base_sha"
test "$(sha256sum "$verifier" | awk '{print $1}')" = "$verifier_sha"
test "$(sha256sum "$runner" | awk '{print $1}')" = "$runner_sha"
temporary="$status_file.tmp.$$"
umask 077
printf 'schema=1\nstate=queued\nreason=none\nexit_code=0\nrelease_id=%s\nunit_name=%s\nbase_release_id=%s\ncurrent_state=expected\nservice_active=1\n' \
  "$release_id" "$unit_name" "$base_release_id" > "$temporary"
chmod 600 "$temporary"
mv -f -- "$temporary" "$status_file"
REMOTE_BIND_SIDECARS

PROMOTION_IN_FLIGHT=1
JOB_LAUNCH_ATTEMPTED=1
launch_rc=0
# This paired, hash-verified runner accepts a base ID, not the old absolute
# path. Neither the SSH launcher nor the persistent systemd parent may retain
# that path in argv while promotion runs its in-use-safe retention check.
"${SSH_CMD[@]}" "$TARGET" "/bin/bash -s -- '$REMOTE_JOB_DIR' '$REMOTE_JOB_RESULT' '$REMOTE_JOB_RUNNER' '$RELEASE_DIR' '$REMOTE_MANIFEST' '$REMOTE_DIR' '$EXPECTED_BASE_RELEASE_ID' '$REMOTE_BASE_MANIFEST' '$EXPECTED_BASE_MANIFEST_SHA256' '$EXPECTED_CANDIDATE_MANIFEST_SHA256' '$REMOTE_VERIFIER' '$RELEASE_DIR/deploy/promote_release.sh' '$SERVICE_NAME' '$ENV_FILE' '$RELEASE_ID' '$INTERNAL_HEALTH_URL' '$PREFLIGHT_USER' '$LOCK_FILE' '$UNIT_NAME' '$JOB_TIMEOUT_SECONDS' '$EXPECTED_BASE_RELEASE_ID'" <<'REMOTE_LAUNCH' || launch_rc=$?
set -u
job_dir="$1"
result_file="$2"
runner="$3"
shift 3
release_id="${12}"
unit_name="${16}"
job_timeout="${17}"
base_release_id="${18}"
runner_arguments=("${@:1:16}")

write_launch_failure() {
  local temporary="$result_file.tmp.$$"
  umask 077
  printf 'schema=1\nstate=failed\nreason=launch_failed\nexit_code=72\nrelease_id=%s\nunit_name=%s\nbase_release_id=%s\ncurrent_state=expected\nservice_active=1\n' \
    "$release_id" "$unit_name" "$base_release_id" > "$temporary"
  chmod 600 "$temporary"
  mv -f -- "$temporary" "$result_file"
}

if [[ ! -d "$job_dir" || -L "$job_dir" || \
      "$(stat -c '%u' "$job_dir" 2>/dev/null || true)" != "$(id -u)" || \
      "$(stat -c '%a' "$job_dir" 2>/dev/null || true)" != "700" || \
      ! -f "$runner" || -L "$runner" || \
      "$(stat -c '%u' "$runner" 2>/dev/null || true)" != "$(id -u)" || \
      "$(stat -c '%a' "$runner" 2>/dev/null || true)" != "600" ]]; then
  write_launch_failure
  exit 72
fi
load_state="$(systemctl show "$unit_name" --property=LoadState --value 2>/dev/null || true)"
if [[ "$load_state" != "" && "$load_state" != "not-found" ]]; then
  exit 0
fi
if ! systemd-run --quiet --collect --no-block --unit="$unit_name" \
  --property=Type=oneshot \
  --property=UMask=0077 \
  --property=KillMode=control-group \
  --property=TimeoutStopSec=300s \
  --property="TimeoutStartSec=${job_timeout}s" \
  -- /bin/bash "$runner" "$job_dir" "${runner_arguments[@]}"; then
  write_launch_failure
  exit 72
fi
REMOTE_LAUNCH

if [[ "$launch_rc" != "0" ]]; then
  echo "远端启动连接返回 ${launch_rc}；将按同一 release_id 查询持久作业，不清理暂存。" >&2
fi

poll_started="$SECONDS"
transport_failed_at=""
while (( SECONDS - poll_started < WAIT_TIMEOUT_SECONDS )); do
  query_rc=0
  query_once || query_rc=$?
  if [[ "$query_rc" != "0" ]]; then
    if [[ "$query_rc" != "75" ]]; then
      exit "$query_rc"
    fi
    if [[ -z "$transport_failed_at" ]]; then
      transport_failed_at="$SECONDS"
    elif (( SECONDS - transport_failed_at >= RECONNECT_TIMEOUT_SECONDS )); then
      echo "SSH 重连窗口已到；远端作业结果未知，已保留候选与 sidecar。" >&2
      echo "可重连查询: $0 --status $RELEASE_ID <configured-target> <configured-remote-dir>" >&2
      exit 75
    fi
    sleep "$POLL_SECONDS"
    continue
  fi
  transport_failed_at=""
  case "$JOB_STATE" in
    queued|running)
      sleep "$POLL_SECONDS"
      ;;
    succeeded)
      finish_success
      exit $?
      ;;
    failed)
      report_failure
      exit $?
      ;;
    missing)
      echo "远端持久作业在启动后丢失；保留候选证据。" >&2
      exit 1
      ;;
  esac
done

echo "本地等待窗口已到，远端作业仍未结束；候选与 sidecar 已保留。" >&2
echo "可重连查询: $0 --status $RELEASE_ID <configured-target> <configured-remote-dir>" >&2
exit 75
