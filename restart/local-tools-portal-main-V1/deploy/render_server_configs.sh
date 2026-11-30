#!/usr/bin/env bash

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
APP_DIR="${APP_DIR:-$(cd "$SCRIPT_DIR/.." && pwd)}"
SERVICE_NAME="${SERVICE_NAME:-$(basename "$APP_DIR")}"
SERVICE_TITLE="${SERVICE_TITLE:-$SERVICE_NAME}"
ENV_FILE="${ENV_FILE:-/etc/${SERVICE_NAME}.env}"
APP_USER="${APP_USER:-nginx}"
APP_GROUP="${APP_GROUP:-$APP_USER}"
SERVER_NAME="${SERVER_NAME:-_}"
# SERVER_NAME remains a backward-compatible alias for the HTTP names.  HTTPS
# deliberately uses one certificate-covered name so a multi-name HTTP vhost
# cannot accidentally redirect users to a certificate mismatch.
HTTP_SERVER_NAMES="${HTTP_SERVER_NAMES:-$SERVER_NAME}"
TLS_SERVER_NAME="${TLS_SERVER_NAME:-}"
HTTPS_REDIRECT_SERVER_NAME="${HTTPS_REDIRECT_SERVER_NAME:-}"
NGINX_ENABLE_HTTPS="${NGINX_ENABLE_HTTPS:-false}"
ACME_WEBROOT="${ACME_WEBROOT:-/var/www/letsencrypt}"
TLS_CERTIFICATE_PATH="${TLS_CERTIFICATE_PATH:-}"
TLS_CERTIFICATE_KEY_PATH="${TLS_CERTIFICATE_KEY_PATH:-}"
CLIENT_MAX_BODY_SIZE="${CLIENT_MAX_BODY_SIZE:-2048m}"
CLIENT_BODY_TIMEOUT="${CLIENT_BODY_TIMEOUT:-600s}"
CLIENT_HEADER_TIMEOUT="${CLIENT_HEADER_TIMEOUT:-120s}"
SEND_TIMEOUT="${SEND_TIMEOUT:-600s}"
PROXY_CONNECT_TIMEOUT="${PROXY_CONNECT_TIMEOUT:-60s}"
PROXY_TIMEOUT="${PROXY_TIMEOUT:-600s}"
UPSTREAM_HOST="${UPSTREAM_HOST:-127.0.0.1}"
GUNICORN_BIND_VALUE="${GUNICORN_BIND:-127.0.0.1:8765}"
UPSTREAM_PORT="${UPSTREAM_PORT:-${GUNICORN_BIND_VALUE##*:}}"
PORTAL_PORT_VALUE="${PORTAL_PORT:-$UPSTREAM_PORT}"
RUNTIME_DIR="${PORTAL_RUNTIME_DIR:-/var/lib/${SERVICE_NAME}}"
PUBLIC_BASE_URL_VALUE="${PORTAL_PUBLIC_BASE_URL:-}"
OUTPUT_DIR="${1:-$SCRIPT_DIR/generated/$SERVICE_NAME}"

case "$NGINX_ENABLE_HTTPS" in
  1|true|TRUE|yes|YES|on|ON)
    NGINX_ENABLE_HTTPS_VALUE="true"
    ;;
  0|false|FALSE|no|NO|off|OFF)
    NGINX_ENABLE_HTTPS_VALUE="false"
    ;;
  *)
    echo "NGINX_ENABLE_HTTPS 必须是 true 或 false。" >&2
    exit 1
    ;;
esac

declare -a HTTP_SERVER_NAME_LIST=()
read -r -a HTTP_SERVER_NAME_LIST <<< "$HTTP_SERVER_NAMES"
if [[ "${#HTTP_SERVER_NAME_LIST[@]}" -eq 0 ]]; then
  echo "HTTP_SERVER_NAMES 至少需要一个主机名；使用 _ 可保留默认 HTTP 兼容入口。" >&2
  exit 1
fi

declare -a NORMALIZED_HTTP_SERVER_NAMES=()
for name in "${HTTP_SERVER_NAME_LIST[@]}"; do
  if [[ ! "$name" =~ ^(_|[A-Za-z0-9*][A-Za-z0-9._*:-]*)$ ]]; then
    echo "HTTP_SERVER_NAMES 含有不安全或不支持的主机名：$name" >&2
    exit 1
  fi
  duplicate="false"
  for existing in "${NORMALIZED_HTTP_SERVER_NAMES[@]:-}"; do
    if [[ "$existing" == "$name" ]]; then
      duplicate="true"
      break
    fi
  done
  if [[ "$duplicate" == "false" ]]; then
    NORMALIZED_HTTP_SERVER_NAMES+=("$name")
  fi
done
HTTP_SERVER_NAMES_VALUE="${NORMALIZED_HTTP_SERVER_NAMES[*]}"

if [[ -z "$TLS_SERVER_NAME" ]]; then
  for name in "${NORMALIZED_HTTP_SERVER_NAMES[@]}"; do
    if [[ "$name" != "_" ]]; then
      TLS_SERVER_NAME="$name"
      break
    fi
  done
fi

if [[ -n "$TLS_SERVER_NAME" ]]; then
  if [[ "$TLS_SERVER_NAME" =~ [[:space:]] || ! "$TLS_SERVER_NAME" =~ ^[A-Za-z0-9][A-Za-z0-9._:-]*$ ]]; then
    echo "TLS_SERVER_NAME 必须是一个不含空白的域名或 IP，不能是 server_name 列表。" >&2
    exit 1
  fi
fi

if [[ -z "$HTTPS_REDIRECT_SERVER_NAME" ]]; then
  HTTPS_REDIRECT_SERVER_NAME="$TLS_SERVER_NAME"
fi

if [[ -n "$HTTPS_REDIRECT_SERVER_NAME" ]]; then
  if [[ "$HTTPS_REDIRECT_SERVER_NAME" =~ [[:space:]] || ! "$HTTPS_REDIRECT_SERVER_NAME" =~ ^[A-Za-z0-9][A-Za-z0-9._:-]*$ ]]; then
    echo "HTTPS_REDIRECT_SERVER_NAME 必须是一个不含空白的域名或 IP。" >&2
    exit 1
  fi
  if [[ "$HTTPS_REDIRECT_SERVER_NAME" != "$TLS_SERVER_NAME" ]]; then
    echo "HTTPS_REDIRECT_SERVER_NAME 必须与证书覆盖的 TLS_SERVER_NAME 一致。" >&2
    exit 1
  fi
fi

if [[ "$ACME_WEBROOT" != /* ]]; then
  echo "ACME_WEBROOT 必须是绝对路径。" >&2
  exit 1
fi

if [[ "$NGINX_ENABLE_HTTPS_VALUE" == "true" ]]; then
  if [[ -z "$TLS_SERVER_NAME" || "$TLS_SERVER_NAME" == "_" ]]; then
    echo "启用 HTTPS 时必须显式设置 TLS_SERVER_NAME（证书覆盖的域名或公网 IP）。" >&2
    exit 1
  fi
  if [[ "$TLS_CERTIFICATE_PATH" != /* || "$TLS_CERTIFICATE_KEY_PATH" != /* ]]; then
    echo "启用 HTTPS 时必须提供绝对路径 TLS_CERTIFICATE_PATH 和 TLS_CERTIFICATE_KEY_PATH。" >&2
    exit 1
  fi
fi

declare -a HTTP_COMPAT_SERVER_NAME_LIST=()
for name in "${NORMALIZED_HTTP_SERVER_NAMES[@]}"; do
  if [[ "$NGINX_ENABLE_HTTPS_VALUE" != "true" || "$name" != "$HTTPS_REDIRECT_SERVER_NAME" ]]; then
    HTTP_COMPAT_SERVER_NAME_LIST+=("$name")
  fi
done
if [[ "${#HTTP_COMPAT_SERVER_NAME_LIST[@]}" -eq 0 ]]; then
  HTTP_COMPAT_SERVER_NAME_LIST=("_")
fi
HTTP_COMPAT_SERVER_NAMES_VALUE="${HTTP_COMPAT_SERVER_NAME_LIST[*]}"

PRIMARY_HTTP_SERVER_NAME=""
for name in "${NORMALIZED_HTTP_SERVER_NAMES[@]}"; do
  if [[ "$name" != "_" ]]; then
    PRIMARY_HTTP_SERVER_NAME="$name"
    break
  fi
done

if [[ -z "$PUBLIC_BASE_URL_VALUE" ]]; then
  if [[ "$NGINX_ENABLE_HTTPS_VALUE" == "true" ]]; then
    PUBLIC_BASE_URL_VALUE="https://${PORTAL_HTTPS_DOMAIN:-$TLS_SERVER_NAME}${PORTAL_HTTPS_PATH_PREFIX:-}"
  elif [[ -n "$PRIMARY_HTTP_SERVER_NAME" ]]; then
    PUBLIC_BASE_URL_VALUE="http://$PRIMARY_HTTP_SERVER_NAME"
  fi
fi
if [[ -n "$PUBLIC_BASE_URL_VALUE" && ! "$PUBLIC_BASE_URL_VALUE" =~ ^https?://[^[:space:]]+$ ]]; then
  echo "PORTAL_PUBLIC_BASE_URL 必须是单个不含空白的 http:// 或 https:// URL。" >&2
  exit 1
fi

mkdir -p "$OUTPUT_DIR"

export APP_DIR SERVICE_NAME SERVICE_TITLE ENV_FILE APP_USER APP_GROUP
export SERVER_NAME HTTP_SERVER_NAMES_VALUE HTTP_COMPAT_SERVER_NAMES_VALUE
export TLS_SERVER_NAME HTTPS_REDIRECT_SERVER_NAME
export CLIENT_MAX_BODY_SIZE CLIENT_BODY_TIMEOUT CLIENT_HEADER_TIMEOUT
export SEND_TIMEOUT PROXY_CONNECT_TIMEOUT PROXY_TIMEOUT
export UPSTREAM_HOST GUNICORN_BIND_VALUE
export UPSTREAM_PORT PORTAL_PORT_VALUE RUNTIME_DIR PUBLIC_BASE_URL_VALUE
export NGINX_ENABLE_HTTPS_VALUE ACME_WEBROOT TLS_CERTIFICATE_PATH TLS_CERTIFICATE_KEY_PATH

python3 - "$SCRIPT_DIR/systemd.service.template" "$OUTPUT_DIR/${SERVICE_NAME}.service" <<'PY'
import pathlib
import sys
import os
import re

template_path = pathlib.Path(sys.argv[1])
output_path = pathlib.Path(sys.argv[2])
content = template_path.read_text(encoding="utf-8")
replacements = {
    "__SERVICE_TITLE__": os.environ["SERVICE_TITLE"],
    "__APP_USER__": os.environ["APP_USER"],
    "__APP_GROUP__": os.environ["APP_GROUP"],
    "__APP_DIR__": os.environ["APP_DIR"],
    "__ENV_FILE__": os.environ["ENV_FILE"],
}
for source, target in replacements.items():
    content = content.replace(source, target)
output_path.write_text(content, encoding="utf-8")
PY

python3 - \
  "$SCRIPT_DIR/packaging-reminders.service.template" \
  "$SCRIPT_DIR/packaging-reminders.timer.template" \
  "$SCRIPT_DIR/packaging-email-reminders.service.template" \
  "$SCRIPT_DIR/packaging-email-reminders.timer.template" \
  "$SCRIPT_DIR/packaging-preview-cache-gc.service.template" \
  "$SCRIPT_DIR/packaging-preview-cache-gc.timer.template" \
  "$OUTPUT_DIR/${SERVICE_NAME}-packaging-reminders.service" \
  "$OUTPUT_DIR/${SERVICE_NAME}-packaging-reminders.timer" \
  "$OUTPUT_DIR/${SERVICE_NAME}-packaging-email-reminders.service" \
  "$OUTPUT_DIR/${SERVICE_NAME}-packaging-email-reminders.timer" \
  "$OUTPUT_DIR/${SERVICE_NAME}-packaging-preview-cache-gc.service" \
  "$OUTPUT_DIR/${SERVICE_NAME}-packaging-preview-cache-gc.timer" \
  "$SCRIPT_DIR/changxiang-report-read-model.service.template" \
  "$SCRIPT_DIR/changxiang-report-read-model.timer.template" \
  "$OUTPUT_DIR/${SERVICE_NAME}-changxiang-report-read-model.service" \
  "$OUTPUT_DIR/${SERVICE_NAME}-changxiang-report-read-model.timer" <<'PY'
import pathlib
import sys
import os
import re

service_template = pathlib.Path(sys.argv[1])
timer_template = pathlib.Path(sys.argv[2])
email_service_template = pathlib.Path(sys.argv[3])
email_timer_template = pathlib.Path(sys.argv[4])
preview_gc_service_template = pathlib.Path(sys.argv[5])
preview_gc_timer_template = pathlib.Path(sys.argv[6])
service_output = pathlib.Path(sys.argv[7])
timer_output = pathlib.Path(sys.argv[8])
email_service_output = pathlib.Path(sys.argv[9])
email_timer_output = pathlib.Path(sys.argv[10])
preview_gc_service_output = pathlib.Path(sys.argv[11])
preview_gc_timer_output = pathlib.Path(sys.argv[12])
report_index_service_template = pathlib.Path(sys.argv[13])
report_index_timer_template = pathlib.Path(sys.argv[14])
report_index_service_output = pathlib.Path(sys.argv[15])
report_index_timer_output = pathlib.Path(sys.argv[16])
replacements = {
    "__SERVICE_NAME__": os.environ["SERVICE_NAME"],
    "__SERVICE_TITLE__": os.environ["SERVICE_TITLE"],
    "__APP_USER__": os.environ["APP_USER"],
    "__APP_GROUP__": os.environ["APP_GROUP"],
    "__APP_DIR__": os.environ["APP_DIR"],
    "__ENV_FILE__": os.environ["ENV_FILE"],
    "__RUNTIME_DIR__": os.environ["RUNTIME_DIR"],
}
for template, output in (
    (service_template, service_output),
    (timer_template, timer_output),
    (email_service_template, email_service_output),
    (email_timer_template, email_timer_output),
    (preview_gc_service_template, preview_gc_service_output),
    (preview_gc_timer_template, preview_gc_timer_output),
    (report_index_service_template, report_index_service_output),
    (report_index_timer_template, report_index_timer_output),
):
    content = template.read_text(encoding="utf-8")
    for source, target in replacements.items():
        content = content.replace(source, target)
    unresolved = sorted(set(re.findall(r"__[A-Z0-9_]+__", content)))
    if unresolved:
        raise SystemExit(
            f"{template.name} 仍有未解析变量：" + ", ".join(unresolved)
        )
    output.write_text(content, encoding="utf-8")
PY

# nginx.site.conf.template is the sole managed Nginx source.  Keeping HTTP and
# HTTPS generation here prevents a hand-edited static copy from dropping the
# live 443/ACME or Changxiang endpoint controls on a later deployment.
python3 - "$SCRIPT_DIR/nginx.site.conf.template" "$OUTPUT_DIR/${SERVICE_NAME}.nginx.conf" <<'PY'
import pathlib
import sys
import os
import re

template_path = pathlib.Path(sys.argv[1])
output_path = pathlib.Path(sys.argv[2])
content = template_path.read_text(encoding="utf-8")
replacements = {
    "__HTTP_COMPAT_SERVER_NAMES__": os.environ["HTTP_COMPAT_SERVER_NAMES_VALUE"],
    "__TLS_SERVER_NAME__": os.environ["TLS_SERVER_NAME"],
    "__HTTPS_REDIRECT_SERVER_NAME__": os.environ["HTTPS_REDIRECT_SERVER_NAME"],
    "__CLIENT_MAX_BODY_SIZE__": os.environ["CLIENT_MAX_BODY_SIZE"],
    "__CLIENT_BODY_TIMEOUT__": os.environ["CLIENT_BODY_TIMEOUT"],
    "__CLIENT_HEADER_TIMEOUT__": os.environ["CLIENT_HEADER_TIMEOUT"],
    "__SEND_TIMEOUT__": os.environ["SEND_TIMEOUT"],
    "__PROXY_CONNECT_TIMEOUT__": os.environ["PROXY_CONNECT_TIMEOUT"],
    "__PROXY_TIMEOUT__": os.environ["PROXY_TIMEOUT"],
    "__UPSTREAM_HOST__": os.environ["UPSTREAM_HOST"],
    "__UPSTREAM_PORT__": os.environ["UPSTREAM_PORT"],
    "__ACME_WEBROOT__": os.environ["ACME_WEBROOT"],
    "__TLS_CERTIFICATE_PATH__": os.environ["TLS_CERTIFICATE_PATH"],
    "__TLS_CERTIFICATE_KEY_PATH__": os.environ["TLS_CERTIFICATE_KEY_PATH"],
}
for source, target in replacements.items():
    content = content.replace(source, target)

https_enabled = os.environ["NGINX_ENABLE_HTTPS_VALUE"] == "true"
if https_enabled:
    content = content.replace("# __HTTPS_ONLY_BEGIN__\n", "").replace("# __HTTPS_ONLY_END__\n", "")
else:
    content = re.sub(
        r"\n?# __HTTPS_ONLY_BEGIN__\n.*?# __HTTPS_ONLY_END__\n?",
        "\n",
        content,
        flags=re.DOTALL,
    )
unresolved = sorted(set(re.findall(r"__[A-Z0-9_]+__", content)))
if unresolved:
    raise SystemExit("Nginx 模板仍有未解析变量：" + ", ".join(unresolved))
output_path.write_text(content, encoding="utf-8")
PY

# Optional domain certificate alongside the existing IP certificate. Reuse the
# managed template so maintenance and machine-interface limits stay aligned.
if [[ -n "${PORTAL_HTTPS_DOMAIN:-}" ]]; then
  if [[ "$NGINX_ENABLE_HTTPS_VALUE" != "true" ]]; then
    echo "PORTAL_HTTPS_DOMAIN requires the existing HTTPS IP gateway." >&2
    exit 1
  fi
  python3 "$SCRIPT_DIR/configure_domain_nginx.py" \
    --source "$OUTPUT_DIR/${SERVICE_NAME}.nginx.conf" \
    --output "$OUTPUT_DIR/${SERVICE_NAME}.domain.nginx.conf" \
    --domain "$PORTAL_HTTPS_DOMAIN" --ip "$TLS_SERVER_NAME" \
    --company-domain "${PORTAL_HTTPS_COMPANY_DOMAIN:-}"
  mv "$OUTPUT_DIR/${SERVICE_NAME}.domain.nginx.conf" "$OUTPUT_DIR/${SERVICE_NAME}.nginx.conf"
fi

if [[ -n "${PORTAL_HTTPS_PATH_PREFIX:-}" ]]; then
  if [[ -z "${PORTAL_HTTPS_DOMAIN:-}" || -n "${PORTAL_HTTPS_COMPANY_DOMAIN:-}" ]]; then
    echo "PORTAL_HTTPS_PATH_PREFIX requires one company domain gateway." >&2
    exit 1
  fi
  python3 "$SCRIPT_DIR/configure_path_nginx.py" \
    --source "$OUTPUT_DIR/${SERVICE_NAME}.nginx.conf" \
    --output "$OUTPUT_DIR/${SERVICE_NAME}.path.nginx.conf" \
    --domain "$PORTAL_HTTPS_DOMAIN" --prefix "$PORTAL_HTTPS_PATH_PREFIX"
  mv "$OUTPUT_DIR/${SERVICE_NAME}.path.nginx.conf" "$OUTPUT_DIR/${SERVICE_NAME}.nginx.conf"
fi

python3 - "$SCRIPT_DIR/server.env.example" "$OUTPUT_DIR/${SERVICE_NAME}.env.example" <<'PY'
import pathlib
import sys
import os

template_path = pathlib.Path(sys.argv[1])
output_path = pathlib.Path(sys.argv[2])
lines = template_path.read_text(encoding="utf-8").splitlines()
overrides = {
    "PORTAL_PORT": os.environ["PORTAL_PORT_VALUE"],
    "PORTAL_RUNTIME_DIR": os.environ["RUNTIME_DIR"],
    "PORTAL_PUBLIC_BASE_URL": os.environ["PUBLIC_BASE_URL_VALUE"],
    "PORTAL_PATH_PREFIX": os.environ.get("PORTAL_HTTPS_PATH_PREFIX", ""),
    "GUNICORN_BIND": os.environ["GUNICORN_BIND_VALUE"],
}
updated = []
for line in lines:
    key, sep, value = line.partition("=")
    if sep and key in overrides:
        updated.append(f"{key}={overrides[key]}")
    else:
        updated.append(line)
output_path.write_text("\n".join(updated) + "\n", encoding="utf-8")
PY

printf '%s\n' \
  "已生成部署文件：" \
  "  $OUTPUT_DIR/${SERVICE_NAME}.service" \
  "  $OUTPUT_DIR/${SERVICE_NAME}-packaging-reminders.service" \
  "  $OUTPUT_DIR/${SERVICE_NAME}-packaging-reminders.timer" \
  "  $OUTPUT_DIR/${SERVICE_NAME}-packaging-email-reminders.service" \
  "  $OUTPUT_DIR/${SERVICE_NAME}-packaging-email-reminders.timer" \
  "  $OUTPUT_DIR/${SERVICE_NAME}-packaging-preview-cache-gc.service" \
  "  $OUTPUT_DIR/${SERVICE_NAME}-packaging-preview-cache-gc.timer" \
  "  $OUTPUT_DIR/${SERVICE_NAME}-changxiang-report-read-model.service" \
  "  $OUTPUT_DIR/${SERVICE_NAME}-changxiang-report-read-model.timer" \
  "  $OUTPUT_DIR/${SERVICE_NAME}.nginx.conf" \
  "  $OUTPUT_DIR/${SERVICE_NAME}.env.example"
