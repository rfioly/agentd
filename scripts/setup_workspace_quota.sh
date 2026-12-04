#!/usr/bin/env bash
# Provision the loop-backed workspace filesystem. Run on the Docker host as root.
set -euo pipefail
umask 027

error() { printf 'workspace setup: %s\n' "$*" >&2; exit 1; }

(( EUID == 0 )) || error 'Run this script as root (for example via sudo).'
base=/var/lib/agentd
image=$base/workspace.img
workspaces=$base/workspaces
lock=$base/.workspace-setup.lock
size_gb=${AGENTD_WORKSPACE_DISK_GB:-20}
[[ "$size_gb" =~ ^[1-9][0-9]{0,3}$ ]] || error 'AGENTD_WORKSPACE_DISK_GB must be a positive integer (GiB).'

# Prefer the service account. On a development host use the invoking account.
account=agentd
if ! id "$account" >/dev/null 2>&1; then
    account=${SUDO_UID:-1000}
fi
uid=$(id -u -- "$account") || error "Cannot resolve workspace owner $account."
gid=$(id -g -- "$account") || error "Cannot resolve workspace group for $account."
(( uid > 0 )) || error 'The workspace owner must be a non-root service user.'

for path in "$base" "$workspaces" "$image" "$lock"; do
    [[ ! -L "$path" ]] || error "Refusing symlink $path."
done
mkdir -p -m 0755 -- "$base"
[[ "$(stat -c '%u' -- "$base")" == 0 ]] || error "$base must be root-owned."
[[ "$(stat -c '%a' -- "$base")" =~ ^[0-7][0145][0145]$ ]] \
    || error "$base must not be writable by group or others."

exec 9>"$lock"
flock -x 9
mkdir -p -m 0755 -- "$workspaces"

pending_image=''
trap 'if [[ -n "$pending_image" ]]; then rm -f -- "$pending_image"; fi' EXIT
if ! mountpoint -q -- "$workspaces"; then
    [[ -z "$(find "$workspaces" -mindepth 1 -maxdepth 1 -print -quit)" ]] \
        || error "Refusing to cover files already under $workspaces."
    if [[ ! -e "$image" ]]; then
        # Format only this newly-created scratch file. Existing images keep their data and size.
        pending_image=$(mktemp "$base/.workspace-image.XXXXXXXX")
        chmod 0600 -- "$pending_image"
        truncate -s "${size_gb}G" -- "$pending_image"
        mkfs.ext4 -q -F -O project,quota -E quotatype=usrquota:grpquota:prjquota "$pending_image"
        ln -- "$pending_image" "$image"
        rm -- "$pending_image"
        pending_image=''
    fi
    [[ -f "$image" && "$(stat -c '%u' -- "$image")" == 0 ]] \
        || error "$image must be a root-owned regular file."
    mount -o loop,prjquota -- "$image" "$workspaces"
fi

read -r source fstype options < <(findmnt -nro SOURCE,FSTYPE,OPTIONS --mountpoint "$workspaces")
[[ "$fstype" == ext4 && ",$options," == *,prjquota,* && ",$options," == *,rw,* ]] \
    || error "$workspaces must be a writable ext4 project-quota mount."
[[ "$source" =~ ^/dev/loop[0-9]+$ ]] || error "$workspaces is not mounted from a loop device."
[[ "$(losetup -nO BACK-FILE -- "$source")" == "$image" ]] \
    || error "The mount is backed by a different image. Expected $image."
repquota -P "$workspaces" >/dev/null

chown -- "$uid:$gid" "$workspaces"
chmod 0750 -- "$workspaces"
printf 'workspace root ready: %s (image %s, %s logical bytes)\n' \
    "$workspaces" "$image" "$(stat -c '%s' -- "$image")"
