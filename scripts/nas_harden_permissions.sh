#!/usr/bin/env bash
# Tighten an existing Royal NAS installation while keeping its service owner.
set -euo pipefail

mode=dry-run
if [[ ${1:-} == --apply ]]; then
    mode=apply
    shift
fi
if [[ $# != 1 || $1 != /* ]]; then
    printf 'Usage: %s [--apply] /absolute/royal-project-path\n' "$0" >&2
    exit 2
fi
project=$(realpath -e -- "$1")
runtime="$project/runtime"
data_root="$project/data"
[[ -f "$project/start.sh" && -d "$runtime/releases" && -d "$data_root" ]]
[[ ! -L "$runtime" && ! -L "$runtime/releases" && ! -L "$data_root" ]]
release=$(realpath -e -- "$runtime/current")
[[ "$release" == "$runtime/releases/"* && -f "$release/server.py" ]]
if [[ $mode == apply && $EUID -ne 0 ]]; then
    printf 'Run --apply as the NAS administrator with sudo.\n' >&2
    exit 2
fi

set_mode() {
    local permissions=$1
    shift
    for target in "$@"; do
        [[ ! -L "$target" ]] || { printf 'Symlink skipped: %s\n' "$target"; continue; }
        [[ -e "$target" ]] || continue
        if [[ $mode == apply ]]; then
            chmod -- "$permissions" "$target"
        else
            printf '%s %s\n' "$permissions" "$target"
        fi
    done
}

set_mode go-w "$project" "$project/start.sh" "$runtime" "$runtime/releases" "$data_root"
for config_root in "$data_root" "$data_root/FilmeDownloader"; do
    [[ -d "$config_root" && ! -L "$config_root" ]] || continue
    set_mode go-w "$config_root"
    set_mode 600 "$config_root/users.json" "$config_root/sessions.json" \
        "$config_root/mfa.key" "$config_root/setup_bootstrap.json"
done
set_mode 600 "$project/.env"

# Include rollback releases. Never follow symlinks or traverse other mounts.
if [[ $mode == apply ]]; then
    find "$runtime/releases" -xdev \( -type d -o -type f \) -perm /022 -exec chmod go-w -- {} +
else
    find "$runtime/releases" -xdev \( -type d -o -type f \) -perm /022 -printf 'go-w %p\n'
fi
printf '%s complete: %s\n' "$mode" "$project"
