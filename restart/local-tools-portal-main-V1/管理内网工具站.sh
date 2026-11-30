#!/bin/zsh

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT_DIR="$SCRIPT_DIR"
RUNTIME_DIR="$ROOT_DIR/.runtime"
VENV_DIR="$ROOT_DIR/.venv"
PID_FILE="$RUNTIME_DIR/server.pid"
LOG_FILE="$RUNTIME_DIR/server.log"
REQUIREMENTS_FILE="$ROOT_DIR/requirements-hashed.txt"
TOOLING_REQUIREMENTS_FILE="$ROOT_DIR/requirements-tooling.txt"
REQUIREMENTS_STAMP="$RUNTIME_DIR/requirements_installed.stamp"
PYTHON_VERSION_FILE="$ROOT_DIR/.python-version"
LOCAL_PYTHON="${PORTAL_LOCAL_PYTHON:-$RUNTIME_DIR/runtimes/python-$(cat "$PYTHON_VERSION_FILE")/bin/python3.11}"
SERVER_PYTHON=""
URL="http://127.0.0.1:8765"
PORT="8765"


ensure_runtime() {
  mkdir -p "$RUNTIME_DIR"
}


find_running_pid() {
  if [[ -f "$PID_FILE" ]]; then
    local pid
    pid="$(<"$PID_FILE")"
    if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null && lsof -p "$pid" -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1; then
      echo "$pid"
      return 0
    fi
    rm -f "$PID_FILE"
  fi

  local pid_from_port
  pid_from_port="$(lsof -tiTCP:"$PORT" -sTCP:LISTEN 2>/dev/null | head -n 1 || true)"
  if [[ -n "$pid_from_port" ]]; then
    echo "$pid_from_port" > "$PID_FILE"
    echo "$pid_from_port"
    return 0
  fi

  return 1
}


wait_until_running() {
  local pid="$1"
  local attempt=0
  while (( attempt < 30 )); do
    if ! kill -0 "$pid" 2>/dev/null; then
      return 1
    fi
    if lsof -tiTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1; then
      return 0
    fi
    sleep 1
    (( attempt += 1 ))
  done
  return 1
}


ensure_environment() {
  cd "$ROOT_DIR"

  local needs_install=0
  local venv_seed_python="$LOCAL_PYTHON"
  if [[ ! -x "$venv_seed_python" ]]; then
    venv_seed_python="$(command -v python3)"
  fi

  local expected_python_version
  local seed_python_version
  expected_python_version="$(<"$PYTHON_VERSION_FILE")"
  seed_python_version="$($venv_seed_python -c 'import platform; print(platform.python_version())')"
  if [[ "$seed_python_version" != "$expected_python_version" ]]; then
    echo "Python 版本不一致：需要 $expected_python_version，当前种子解释器是 $seed_python_version（$venv_seed_python）。" >&2
    return 1
  fi

  if [[ -x "$VENV_DIR/bin/python" ]]; then
    local venv_python_version
    venv_python_version="$($VENV_DIR/bin/python -c 'import platform; print(platform.python_version())')"
    if [[ "$venv_python_version" != "$expected_python_version" ]]; then
      echo "现有环境为 $venv_python_version，需要 $expected_python_version。请先在独立环境验证新版本并保留旧环境后切换。" >&2
      return 1
    fi
  fi

  if [[ ! -x "$VENV_DIR/bin/python" ]]; then
    "$venv_seed_python" -m venv --copies "$VENV_DIR"
    needs_install=1
  fi

  source "$VENV_DIR/bin/activate"

  if ! python "$ROOT_DIR/deploy/check_runtime_dependencies.py" --profile local >/dev/null 2>&1; then
    needs_install=1
  fi

  if [[ ! -f "$REQUIREMENTS_STAMP" ]] || \
      [[ "$REQUIREMENTS_FILE" -nt "$REQUIREMENTS_STAMP" ]] || \
      [[ "$TOOLING_REQUIREMENTS_FILE" -nt "$REQUIREMENTS_STAMP" ]]; then
    needs_install=1
  fi

  if (( needs_install )); then
    PIP_CONFIG_FILE=/dev/null python -m pip --isolated install \
      --disable-pip-version-check \
      --no-deps \
      --require-hashes \
      --only-binary=:all: \
      --index-url https://pypi.org/simple \
      -r "$TOOLING_REQUIREMENTS_FILE" >/dev/null
    PIP_CONFIG_FILE=/dev/null python -m pip --isolated install \
      --disable-pip-version-check \
      --no-deps \
      --require-hashes \
      --only-binary=:all: \
      --index-url https://pypi.org/simple \
      -r "$REQUIREMENTS_FILE" >/dev/null
    touch "$REQUIREMENTS_STAMP"
  fi

  if [[ -f "$RUNTIME_DIR/start_local.env" ]]; then
    source "$RUNTIME_DIR/start_local.env"
  fi
  if [[ -f "$RUNTIME_DIR/changxiang_node.env" ]]; then
    source "$RUNTIME_DIR/changxiang_node.env"
  fi

  python "$ROOT_DIR/deploy/check_runtime_dependencies.py" --profile local
  python "$ROOT_DIR/deploy/office_pdf_preflight.py" --probe-only
  python "$ROOT_DIR/deploy/system_capability_preflight.py"
  python "$ROOT_DIR/deploy/staged_gunicorn_preflight.py" --app-dir "$ROOT_DIR"
  SERVER_PYTHON="$VENV_DIR/bin/python"
}


start_server() {
  ensure_runtime
  local running_pid
  if running_pid="$(find_running_pid)"; then
    echo "网站已经在运行。"
    echo "PID: $running_pid"
    echo "地址: $URL"
    return 0
  fi

  ensure_environment

  : > "$LOG_FILE"
  local python_bin="$SERVER_PYTHON"
  if [[ ! -x "$python_bin" ]]; then
    python_bin="$VENV_DIR/bin/python"
  fi
  nohup "$python_bin" "$ROOT_DIR/app.py" >> "$LOG_FILE" 2>&1 < /dev/null &
  local pid=$!
  disown "$pid" 2>/dev/null || true
  echo "$pid" > "$PID_FILE"

  if wait_until_running "$pid"; then
    echo "网站已启动。"
    echo "PID: $pid"
    echo "地址: $URL"
    return 0
  fi

  echo "网站启动失败，请检查日志：$LOG_FILE" >&2
  tail -n 40 "$LOG_FILE" >&2 || true
  return 1
}


stop_server() {
  ensure_runtime
  local running_pid=""
  if running_pid="$(find_running_pid)"; then
    kill "$running_pid" 2>/dev/null || true
    sleep 1
    if kill -0 "$running_pid" 2>/dev/null; then
      kill -9 "$running_pid" 2>/dev/null || true
    fi
    rm -f "$PID_FILE"
    echo "网站已关闭。"
    return 0
  fi

  local port_pids
  port_pids="$(lsof -tiTCP:"$PORT" -sTCP:LISTEN 2>/dev/null || true)"
  if [[ -n "$port_pids" ]]; then
    echo "$port_pids" | xargs kill 2>/dev/null || true
    sleep 1
    echo "网站已关闭。"
    return 0
  fi

  rm -f "$PID_FILE"
  echo "网站当前没有在运行。"
}


status_server() {
  ensure_runtime
  local running_pid=""
  if running_pid="$(find_running_pid)"; then
    echo "当前状态：运行中"
    echo "PID: $running_pid"
    echo "地址: $URL"
  else
    echo "当前状态：未启动"
    echo "地址: $URL"
  fi
}


open_site() {
  open "$URL"
  echo "已尝试打开：$URL"
}


show_log_path() {
  ensure_runtime
  echo "$LOG_FILE"
}


case "${1:-status}" in
  start)
    start_server
    ;;
  stop)
    stop_server
    ;;
  restart)
    stop_server >/dev/null 2>&1 || true
    start_server
    ;;
  open)
    open_site
    ;;
  log)
    show_log_path
    ;;
  status)
    status_server
    ;;
  *)
    echo "用法: $0 {start|stop|restart|open|log|status}" >&2
    exit 1
    ;;
esac
