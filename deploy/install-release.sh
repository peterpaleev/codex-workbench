#!/usr/bin/env bash
set -euo pipefail

if [[ $# -lt 4 || $# -gt 5 || $(id -u) != 0 ]]; then
    printf 'Usage: sudo %s INSTANCE RELEASE_SOURCE GIT_REVISION DOMAIN [WEB_PORT]\n' "$0" >&2
    exit 2
fi
instance=$1
source_dir=$(realpath "$2")
revision=$3
domain=$4
web_port=${5:-18893}
instance_pattern='^[a-z0-9][a-z0-9-]{0,19}$'
if [[ ! $instance =~ $instance_pattern || ! $revision =~ ^[0-9a-f]{7,40}$ ]]; then
    printf 'Invalid instance name or Git revision.\n' >&2
    exit 2
fi

# Reuse the nginx renderer's validation even for a loopback-only install.
bash "$source_dir/deploy/render-nginx.sh" "$domain" "$instance" "$web_port" >/dev/null
base=/opt/codex-workbench/$instance
state=/var/lib/codex-workbench/$instance
config=/etc/codex-workbench/$instance
group=cw-$instance
web_user=$group-web
worker_user=$group-run
service=codex-workbench-$instance
python_bin=${WORKBENCH_PYTHON:-python3}

install -d -m 0755 "$base" "$base/releases"
exec 9>"$base/.deploy.lock"
flock 9

previous=$(readlink "$base/current" || true)
if [[ -z $previous || ! -r $previous/WEB_PORT || $(cat "$previous/WEB_PORT") != "$web_port" ]]; then
    "$python_bin" - "$web_port" <<'PYTHON'
import socket
import sys

try:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", int(sys.argv[1])))
except OSError as error:
    raise SystemExit(f"The selected web port is unavailable. {error}")
PYTHON
fi

getent group "$group" >/dev/null || groupadd --system "$group"
for account in "$web_user" "$worker_user"; do
    id -u "$account" >/dev/null 2>&1 ||
        useradd --system --user-group --home-dir "$state" --no-create-home --shell /usr/sbin/nologin "$account"
done
install -d -m 0750 -o root -g "$group" "$state"
install -d -m 2770 -o root -g "$group" "$state/data"
install -d -m 0700 -o "$worker_user" -g "$worker_user" "$state/codex" "$state/workspaces"
install -d -m 0711 -o root -g root "$config"

# SQLite adopts the database mode for new WAL files. Open the file without
# following links so an app account cannot redirect this operator operation.
"$python_bin" - "$state/data" "$web_user" "$worker_user" "$group" <<'PYTHON'
import grp
import os
import pwd
import stat
import sys

folder, web_user, worker_user, group = sys.argv[1:]
web_uid = pwd.getpwnam(web_user).pw_uid
worker_uid = pwd.getpwnam(worker_user).pw_uid
shared_gid = grp.getgrnam(group).gr_gid
directory = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
try:
    for suffix in ("", "-wal", "-shm", "-journal"):
        name = "workbench.sqlite3" + suffix
        flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
        if not suffix:
            flags |= os.O_CREAT
        try:
            file = os.open(name, flags, 0o660, dir_fd=directory)
        except FileNotFoundError:
            if suffix:
                continue
            raise
        try:
            info = os.fstat(file)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or info.st_uid not in {0, web_uid, worker_uid}):
                raise SystemExit(f"Unexpected owner or file type for {name}")
            os.fchown(file, web_uid if info.st_uid == 0 else -1, shared_gid)
            os.fchmod(file, 0o660)
        finally:
            os.close(file)
finally:
    os.close(directory)
PYTHON

if [[ ! -f "$config/common.env" ]]; then
    install -m 0600 /dev/null "$config/common.env"
    cat > "$config/common.env" <<ENV
WORKBENCH_DATA_DIR=$state/data
WORKBENCH_PUBLIC_ORIGIN=https://$domain
WORKBENCH_AUTH_MODE=disabled
ENV
fi
if [[ ! -f "$config/session-key" ]]; then
    key_file=$(mktemp "$config/.session-key.XXXXXXXX")
    "$python_bin" -c 'import secrets; print(secrets.token_urlsafe(48))' > "$key_file"
    chown root:"$web_user" "$key_file"
    chmod 0640 "$key_file"
    mv -Tf "$key_file" "$config/session-key"
fi
if [[ ! -f "$config/web.env" ]]; then
    install -m 0600 /dev/null "$config/web.env"
    printf '%s\n' "WORKBENCH_SECRET_FILE=$config/session-key" > "$config/web.env"
fi
if [[ ! -f "$config/worker.env" ]]; then
    install -m 0600 /dev/null "$config/worker.env"
    cat > "$config/worker.env" <<ENV
WORKBENCH_CODEX_HOME=$state/codex
WORKBENCH_WORKSPACE_DIR=$state/workspaces
ENV
fi

release=$(mktemp -d "$base/releases/$(date -u +%Y%m%dT%H%M%SZ)-$revision.XXXXXXXX")
usable=false
trap 'if [[ $usable == false ]]; then rm -rf -- "$release"; fi' EXIT
chmod 0755 "$release"
cp -R "$source_dir/workbench" "$release/"
cp "$source_dir/pyproject.toml" "$release/"
for file in LICENSE README.md; do
    if [[ -f "$source_dir/$file" ]]; then
        cp "$source_dir/$file" "$release/"
    fi
done
install -d -m 0755 "$release/deploy/systemd"
for role in web worker; do
    sed -e "s/%i/$instance/g" -e "s/@WEB_PORT@/$web_port/g" \
        "$source_dir/deploy/systemd/$role.service" > "$release/deploy/systemd/$role.service"
done
printf '%s\n' "$revision" > "$release/REVISION"
printf '%s\n' "$web_port" > "$release/WEB_PORT"
"$python_bin" -m venv "$release/.venv"
pip_flags=(--disable-pip-version-check --no-cache-dir)
if [[ -n ${WORKBENCH_WHEELHOUSE:-} ]]; then
    pip_flags+=(--no-index --find-links "$WORKBENCH_WHEELHOUSE")
fi
"$release/.venv/bin/python" -m pip install "${pip_flags[@]}" "$release"
"$release/.venv/bin/python" -m pip check

register_services() {
    local target=$1 role
    for role in web worker; do
        install -m 0644 "$target/deploy/systemd/$role.service" "/etc/systemd/system/$service-$role.service" || return
    done
    systemctl daemon-reload
}
activate() {
    ln -sfn "$1" "$base/.current.$$" || return
    mv -Tf "$base/.current.$$" "$base/current"
}
check_web() {
    curl -fsS --retry 6 --retry-connrefused --retry-delay 1 --max-time 4 \
        -H "Host: $domain" "http://127.0.0.1:$1/healthz"
}

worker_was_active=false
if systemctl is-active --quiet "$service-worker"; then
    worker_was_active=true
    systemctl stop "$service-worker"
fi
rollback() {
    if [[ -n $previous ]]; then
        register_services "$previous" || return
        activate "$previous" || return
        systemctl restart "$service-web" || return
        check_web "$(cat "$previous/WEB_PORT")" || return
        if [[ $worker_was_active == true ]]; then
            systemctl start "$service-worker"
        fi
    else
        systemctl stop "$service-web" || return
        rm -f -- "$base/current"
    fi
}
if register_services "$release" && activate "$release" && systemctl restart "$service-web" && check_web "$web_port" &&
   { [[ $worker_was_active == false ]] || systemctl start "$service-worker"; }; then
    usable=true
    systemctl enable "$service-web"
    printf '\nInstalled %s\n' "$release"
else
    if ! rollback; then
        usable=true
        printf 'Automatic rollback failed. The release files were retained.\n' >&2
    fi
    printf '\nActivation failed. Check the %s web and worker journals.\n' "$service" >&2
    exit 1
fi
