#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

has_basetemp=0
has_numprocs=0
for arg in "$@"; do
    case "$arg" in
        --basetemp|--basetemp=*) has_basetemp=1 ;;
        -n|-n*|--numprocesses|--numprocesses=*) has_numprocs=1 ;;
    esac
done

# Bash 3.2 treats an empty array expansion as unbound under set -u.
pytest_cmd=(.venv/bin/pytest)
basetemp=""
cleanup() {
    if [[ -n "$basetemp" ]]; then
        rm -rf "$basetemp"
    fi
}
trap cleanup EXIT

if [[ $has_basetemp -eq 0 && -d /dev/shm && -w /dev/shm ]]; then
    basetemp="/dev/shm/hakimi-pytest-$$"
    mkdir -p "$basetemp"
    pytest_cmd+=("--basetemp=$basetemp")
fi

if [[ $has_numprocs -eq 0 ]] && .venv/bin/python -c "import xdist" >/dev/null 2>&1; then
    pytest_cmd+=("-n" "auto" "--dist=worksteal")
fi

"${pytest_cmd[@]}" "$@"
