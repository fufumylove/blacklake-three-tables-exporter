#!/usr/bin/env bash

set -euo pipefail

APP_USER="${PORTAL_STORAGE_MONITOR_USER:-localtoolsportal}"

if [[ "$(id -u)" != "0" ]]; then
  echo "storage monitor permission preparation must run as root" >&2
  exit 1
fi
if ! id "$APP_USER" >/dev/null 2>&1; then
  echo "storage monitor user does not exist: $APP_USER" >&2
  exit 1
fi
if ! command -v setfacl >/dev/null 2>&1; then
  echo "setfacl is required to prepare storage monitor permissions" >&2
  exit 1
fi

# The monitor only needs to list directories and stat entries. Granting ACLs
# exclusively to directories keeps backup, TLS and log file contents private.
DIRECTORY_ROOTS=(
  /var/lib/local-tools-portal/lost+found
  /var/lib/local-tools-portal/tls
  /var/log/nginx
)
RECURSIVE_DIRECTORY_ROOTS=(
  /var/lib/local-tools-portal/backups
  /var/backups/local-tools-portal
  /opt/local-tools-portal-backups
)

shopt -s nullglob
RECURSIVE_DIRECTORY_ROOTS+=(
  /opt/local-tools-portal-staging-*
  /opt/local-tools-portal.release-*
  /opt/local-tools-portal-release-*
)
shopt -u nullglob

for directory in "${DIRECTORY_ROOTS[@]}"; do
  if [[ -d "$directory" && ! -L "$directory" ]]; then
    setfacl -m "u:${APP_USER}:r-x" -- "$directory"
  fi
done

for directory in "${RECURSIVE_DIRECTORY_ROOTS[@]}"; do
  if [[ -d "$directory" && ! -L "$directory" ]]; then
    find -P "$directory" -xdev -type d -exec setfacl -m "u:${APP_USER}:r-x" -- {} +
  fi
done
