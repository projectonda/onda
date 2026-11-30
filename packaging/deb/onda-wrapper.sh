#!/bin/sh
# /usr/bin/onda: run the packaged CLI with the same environment as onda.service.
#
# Reads ONDA_* lines from /etc/onda/onda.env (KEY=VALUE, never executed as
# shell) and exports them unless already set in the caller's environment.
# The daemon's IPC socket is owned by the `onda` user (mode 0600), so client
# commands talking to the service run as that user:
#
#     sudo -u onda onda info
#
# ONDA_ENV_FILE / ONDA_BIN override the paths (used by the packaging tests).
set -eu

env_file="${ONDA_ENV_FILE:-/etc/onda/onda.env}"
onda_bin="${ONDA_BIN:-/opt/onda/venv/bin/onda}"

if [ -r "$env_file" ]; then
    while IFS= read -r line || [ -n "$line" ]; do
        case "$line" in
            ONDA_START_ARGS=*) ;;  # service-only, not a setting
            ONDA_*=*)
                key=${line%%=*}
                value=${line#*=}
                case "$key" in
                    *[!A-Z0-9_]*) continue ;;  # not a plain variable name
                esac
                # $key is validated above, so this eval only reads a variable.
                eval "already=\${$key+set}"
                if [ -z "$already" ]; then
                    export "$key=$value"
                fi
                ;;
        esac
    done < "$env_file"
fi

exec "$onda_bin" "$@"
