#!/bin/bash

# Execute one manifest-bound candidate promotion as a persistent systemd job.
# The uploaded runner is kept as a root-only sidecar outside the candidate
# source tree and active application release.

set -euo pipefail

if [[ $# -ne 17 ]]; then
  echo "candidate job argument contract refused" >&2
  exit 64
fi

JOB_DIR="$1"
RELEASE_DIR="$2"
CANDIDATE_MANIFEST="$3"
APP_LINK="$4"
# Keep the long-lived job's argv free of the old absolute release path. It is
# baseline metadata, not an open resource; retention must still reject every
# real cmdline/cwd/exe/map/fd reference while this parent waits for promotion.
BASE_RELEASE_ID="$5"
BASE_MANIFEST="$6"
BASE_MANIFEST_SHA256="$7"
CANDIDATE_MANIFEST_SHA256="$8"
VERIFY_SCRIPT="$9"
PROMOTION_SCRIPT="${10}"
SERVICE_NAME="${11}"
ENV_FILE="${12}"
RELEASE_ID="${13}"
HEALTH_URL="${14}"
PREFLIGHT_USER="${15}"
LOCK_FILE="${16}"
UNIT_NAME="${17}"

SYSTEM_PYTHON="/usr/bin/python3"
RELEASE_ROOT="${APP_LINK}.releases"
EXPECTED_CURRENT="$RELEASE_ROOT/$BASE_RELEASE_ID"
EXPECTED_JOB_DIR="$RELEASE_ROOT/.candidate-jobs/$RELEASE_ID"
if [[ "$APP_LINK" == "/opt/local-tools-portal" ]]; then
  EXPECTED_JOB_DIR="/var/lib/local-tools-portal/deployment-jobs/$RELEASE_ID"
  mountpoint -q /var/lib/local-tools-portal
  test "$(stat -c '%d' /)" != "$(stat -c '%d' /var/lib/local-tools-portal)"
fi
EXPECTED_RELEASE_DIR="$RELEASE_ROOT/$RELEASE_ID"
STATUS_FILE="$JOB_DIR/status"
RESULT_FILE="$JOB_DIR/result"
LOG_FILE="$JOB_DIR/job.log"
FINALIZED=0
JOB_REASON="internal_error"
CURRENT_STATE="unknown"
SERVICE_ACTIVE="unknown"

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

write_record() {
  local destination="$1"
  local state="$2"
  local reason="$3"
  local exit_code="$4"
  local temporary="$destination.tmp.$$"
  (
    umask 077
    printf 'schema=1\nstate=%s\nreason=%s\nexit_code=%s\nrelease_id=%s\nunit_name=%s\nbase_release_id=%s\ncurrent_state=%s\nservice_active=%s\n' \
      "$state" "$reason" "$exit_code" "$RELEASE_ID" "$UNIT_NAME" \
      "$BASE_RELEASE_ID" "$CURRENT_STATE" "$SERVICE_ACTIVE" > "$temporary"
    chmod 600 "$temporary"
    mv -f -- "$temporary" "$destination"
  )
}

observe_runtime() {
  local current_target=""
  current_target="$(readlink -f "$APP_LINK" 2>/dev/null || true)"
  if [[ -z "$current_target" ]]; then
    CURRENT_STATE="missing"
  elif [[ "$current_target" == "$EXPECTED_CURRENT" ]]; then
    CURRENT_STATE="expected"
  elif [[ "$current_target" == "$RELEASE_DIR" ]]; then
    CURRENT_STATE="candidate"
  else
    CURRENT_STATE="other"
  fi
  if systemctl is-active --quiet "$SERVICE_NAME"; then
    SERVICE_ACTIVE="1"
  else
    SERVICE_ACTIVE="0"
  fi
}

finalize_unexpected_exit() {
  local exit_code="$?"
  if [[ "$FINALIZED" == "1" || ! -d "$JOB_DIR" || -L "$JOB_DIR" ]]; then
    return
  fi
  observe_runtime || true
  write_record "$RESULT_FILE" "failed" "$JOB_REASON" "$exit_code" || true
}

if ! is_safe_absolute_path "$JOB_DIR" || \
   ! is_safe_absolute_path "$RELEASE_DIR" || \
   ! is_safe_absolute_path "$CANDIDATE_MANIFEST" || \
   ! is_safe_absolute_path "$APP_LINK" || \
   ! is_safe_absolute_path "$EXPECTED_CURRENT" || \
   ! is_safe_absolute_path "$BASE_MANIFEST" || \
   ! is_safe_absolute_path "$VERIFY_SCRIPT" || \
   ! is_safe_absolute_path "$PROMOTION_SCRIPT" || \
   ! is_safe_absolute_path "$ENV_FILE" || \
   ! is_safe_absolute_path "$LOCK_FILE"; then
  echo "candidate job path contract refused" >&2
  exit 64
fi
if [[ ! "$RELEASE_ID" =~ ^[0-9]{14}-[0-9]+$ ]] || \
   [[ "$UNIT_NAME" != "local-tools-portal-candidate-$RELEASE_ID.service" ]] || \
   [[ ! "$SERVICE_NAME" =~ ^[A-Za-z0-9_.@-]+$ ]] || \
   [[ "$PREFLIGHT_USER" != "__AUTO__" && ! "$PREFLIGHT_USER" =~ ^[A-Za-z0-9_.-]+$ ]] || \
   [[ ! "$BASE_MANIFEST_SHA256" =~ ^[a-f0-9]{64}$ ]] || \
   [[ ! "$CANDIDATE_MANIFEST_SHA256" =~ ^[a-f0-9]{64}$ ]] || \
   [[ "$HEALTH_URL" != "http://127.0.0.1:8765/health" ]] || \
   [[ "$JOB_DIR" != "$EXPECTED_JOB_DIR" ]] || \
   [[ "$RELEASE_DIR" != "$EXPECTED_RELEASE_DIR" ]] || \
   [[ "$CANDIDATE_MANIFEST" != "$JOB_DIR/source-manifest.jsonl" ]] || \
   [[ "$BASE_MANIFEST" != "$JOB_DIR/base-source-manifest.jsonl" ]] || \
   [[ "$VERIFY_SCRIPT" != "$JOB_DIR/verify_release_candidate.py" ]] || \
   [[ "$PROMOTION_SCRIPT" != "$RELEASE_DIR/deploy/promote_release.sh" ]] || \
   [[ "$LOCK_FILE" != "/run/lock/$SERVICE_NAME.deploy.lock" ]] || \
   [[ ! "$BASE_RELEASE_ID" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || \
   [[ "$EXPECTED_CURRENT" != "$RELEASE_ROOT/$BASE_RELEASE_ID" ]]; then
  echo "candidate job identity contract refused" >&2
  exit 64
fi
if [[ ! -d "$JOB_DIR" || -L "$JOB_DIR" || \
      "$(stat -c '%u' "$JOB_DIR" 2>/dev/null || true)" != "$(id -u)" || \
      "$(stat -c '%a' "$JOB_DIR" 2>/dev/null || true)" != "700" ]]; then
  echo "candidate job directory contract refused" >&2
  exit 64
fi
for controlled_file in "$CANDIDATE_MANIFEST" "$BASE_MANIFEST" "$VERIFY_SCRIPT" "$0"; do
  if [[ ! -f "$controlled_file" || -L "$controlled_file" || \
        "$(stat -c '%u' "$controlled_file" 2>/dev/null || true)" != "$(id -u)" || \
        "$(stat -c '%a' "$controlled_file" 2>/dev/null || true)" != "600" ]]; then
    echo "candidate job sidecar contract refused" >&2
    exit 64
  fi
done

trap finalize_unexpected_exit EXIT
trap 'JOB_REASON=interrupted_hup; exit 129' HUP
trap 'JOB_REASON=interrupted_int; exit 130' INT
trap 'JOB_REASON=interrupted_term; exit 143' TERM

umask 077
: > "$LOG_FILE"
chmod 600 "$LOG_FILE"
exec >> "$LOG_FILE" 2>&1

observe_runtime
write_record "$STATUS_FILE" "running" "none" "0"

LOCKED_PROMOTION_COMMAND='set -euo pipefail
current="$(readlink -f "$4" 2>/dev/null || true)"
expected="$(readlink -f "$5" 2>/dev/null || true)"
if [[ -z "$expected" || "$current" != "$expected" ]]; then
  echo "candidate_base_stale=1" >&2
  exit 42
fi
if ! /usr/bin/python3 "$1" --source-dir "$expected" --manifest "$6" --expected-manifest-sha256 "$7" --allow-active-base-transients --format summary; then
  echo "candidate_base_manifest_invalid=1" >&2
  exit 43
fi
if ! /usr/bin/python3 "$1" --source-dir "$2" --manifest "$3" --expected-manifest-sha256 "$8" --format summary; then
  echo "candidate_source_manifest_invalid=1" >&2
  exit 44
fi
find "$2" -type d -exec chmod a+rx {} +
# The application service user must be able to read the new virtualenv.
# This changes only the locked promotion child; job sidecars retain umask 077.
umask 022
exec "$9" "$2" "$4" "${10}" "${11}" "${12}" "${13}" "${14}"'

LOCK_HELPER="$EXPECTED_CURRENT/deploy/secure_deploy_lock.py"
job_exit_code=0
if [[ ! -x "$SYSTEM_PYTHON" || ! -f "$LOCK_HELPER" || -L "$LOCK_HELPER" ]]; then
  echo "trusted deployment lock helper unavailable" >&2
  job_exit_code=45
else
  "$SYSTEM_PYTHON" "$LOCK_HELPER" run "$LOCK_FILE" 9 /bin/bash -c "$LOCKED_PROMOTION_COMMAND" -- \
    "$VERIFY_SCRIPT" \
    "$RELEASE_DIR" \
    "$CANDIDATE_MANIFEST" \
    "$APP_LINK" \
    "$EXPECTED_CURRENT" \
    "$BASE_MANIFEST" \
    "$BASE_MANIFEST_SHA256" \
    "$CANDIDATE_MANIFEST_SHA256" \
    "$PROMOTION_SCRIPT" \
    "$SERVICE_NAME" \
    "$ENV_FILE" \
    "$RELEASE_ID" \
    "$HEALTH_URL" \
    "$PREFLIGHT_USER" || job_exit_code=$?
fi

job_state="failed"
case "$job_exit_code" in
  0)
    current_target="$(readlink -f "$APP_LINK" 2>/dev/null || true)"
    if [[ "$current_target" == "$RELEASE_DIR" ]] && systemctl is-active --quiet "$SERVICE_NAME"; then
      job_state="succeeded"
      JOB_REASON="none"
    else
      job_exit_code=70
      JOB_REASON="postcheck_failed"
    fi
    ;;
  42)
    JOB_REASON="base_stale"
    current_target="$(readlink -f "$APP_LINK" 2>/dev/null || true)"
    if [[ "$current_target" != "$RELEASE_DIR" ]]; then
      rm -rf -- "$RELEASE_DIR"
    fi
    ;;
  43)
    JOB_REASON="base_manifest_invalid"
    current_target="$(readlink -f "$APP_LINK" 2>/dev/null || true)"
    if [[ "$current_target" != "$RELEASE_DIR" ]]; then
      rm -rf -- "$RELEASE_DIR"
    fi
    ;;
  44)
    JOB_REASON="candidate_manifest_invalid"
    current_target="$(readlink -f "$APP_LINK" 2>/dev/null || true)"
    if [[ "$current_target" != "$RELEASE_DIR" ]]; then
      rm -rf -- "$RELEASE_DIR"
    fi
    ;;
  45)
    JOB_REASON="lock_helper_unavailable"
    ;;
  129|130|143)
    JOB_REASON="interrupted"
    ;;
  *)
    JOB_REASON="promotion_failed"
    ;;
esac

observe_runtime
write_record "$RESULT_FILE" "$job_state" "$JOB_REASON" "$job_exit_code"
FINALIZED=1
trap - EXIT HUP INT TERM
exit "$job_exit_code"
