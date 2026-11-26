#!/usr/bin/env bash
set -euo pipefail

if [[ $EUID != 0 || $# != 1 ]]; then
    echo "Usage: sudo $0 /absolute/path/to/radius.sqlite3" >&2
    exit 2
fi

database=$1
if [[ ! $database =~ ^/[A-Za-z0-9_./-]+$ || ! -f $database ]]; then
    echo "Supply an existing absolute path to the Radius SQLite database." >&2
    exit 2
fi

source_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
if ! getent group workbench-entitlements >/dev/null; then
    groupadd --system workbench-entitlements
fi
install -d -m 0755 /usr/local/lib/workbench-entitlements
install -m 0644 "$source_dir/check_entitlement.py" /usr/local/lib/workbench-entitlements/
install -m 0644 "$source_dir/workbench-entitlements.service" /etc/systemd/system/
install -m 0644 "$source_dir/workbench-entitlements.socket" /etc/systemd/system/

env_file=$(mktemp /etc/.workbench-entitlements.XXXXXX)
trap 'rm -f -- "$env_file"' EXIT
printf 'WORKBENCH_RADIUS_DATABASE=%s\n' "$database" > "$env_file"
mv -f -- "$env_file" /etc/workbench-entitlements.env

systemctl daemon-reload
systemctl enable --now workbench-entitlements.socket
systemctl try-restart workbench-entitlements.service
