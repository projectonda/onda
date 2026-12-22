#!/bin/sh
# Onda installer: one command, on top of Ollama (docs/install.md).
#
#   curl -fsSL https://github.com/projectonda/onda/releases/latest/download/install.sh | sh
#   ... | sh -s -- --lan --model qwen2.5:3b
#
# Everything goes in your home folder, without sudo:
#   ~/.local/share/onda   program, with its own Python
#   ~/.local/bin/onda     command
#   ~/.onda               configuration, identity, memory
# plus one file that starts Onda when you log in. `onda uninstall` removes it.
#
# This file checks the system, asks, and downloads; every download is
# compared with a hash written below. The rest is done by the program itself
# (src/onda/local_install.py). Run again, it updates.
#
# The file in the repository is a template: the release workflow fills in
# VERSION and the list of files (packaging/release/bundle.py).
set -eu

VERSION="@VERSION@"
# Another place with the same files, for tests. The hashes do not change.
BASE_URL="${ONDA_RELEASE_URL:-https://github.com/projectonda/onda/releases/download/v$VERSION}"
OLLAMA=http://127.0.0.1:11434
WEB_PORT=7466
P2P_PORT=9001
MIN_MACOS=13
MIN_GLIBC=28 # 2.28
MIN_FREE_MB=1000

# System, SHA-256, file name.
release_files() {
    cat <<'FILES'
@FILES@
FILES
}

say() { printf '%s\n' "$*"; }
die() {
    printf '\nOnda was not installed: %s\n' "$1" >&2
    shift
    for line in "$@"; do printf '%s\n' "$line" >&2; done
    exit 1
}

usage() {
    cat <<'EOF_USAGE'
Usage: install.sh [options]
  --model NAME   use this Ollama model (otherwise: the only one, or asks)
  --lan          the page also opens from your phone, on your home network
  --local        the page opens on this computer only (default)
  --no-open      do not open the browser at the end
  --help
EOF_USAGE
}

# A question for a person: the script itself may be on stdin (curl | sh).
ask() { # ask PROMPT -> $answer, empty without a terminal
    answer=""
    if [ "$interactive" = 1 ]; then
        printf '%s' "$1" >/dev/tty
        read -r answer </dev/tty || die "no answer."
    fi
}

port_busy() { # 7 = nobody listens there
    code=0
    curl -s -o /dev/null --noproxy '*' --max-time 3 "http://127.0.0.1:$1/" || code=$?
    [ "$code" -ne 7 ]
}

check_system() {
    [ -z "${SUDO_USER:-}" ] || die "do not use sudo." "Onda goes in your own home folder. Run the same command without sudo."
    for tool in curl gzip awk sed grep df; do
        command -v "$tool" >/dev/null 2>&1 || die "'$tool' is missing." "Install it and run this command again."
    done
    case "$(uname -s) $(uname -m)" in
        "Linux x86_64") target="linux-x86_64" ;;
        "Linux aarch64" | "Linux arm64") target="linux-aarch64" ;;
        "Darwin x86_64")
            target="macos-x86_64"
            # A terminal running under Rosetta says x86_64 on Apple Silicon.
            [ "$(sysctl -n sysctl.proc_translated 2>/dev/null || echo 0)" != 1 ] || target="macos-arm64"
            ;;
        "Darwin arm64") target="macos-arm64" ;;
        *) die "$(uname -s) on $(uname -m) is not supported." "Onda runs on macOS and Linux, 64 bit (Intel/AMD or ARM)." ;;
    esac
    case "$target" in
        macos-*)
            macos="$(sw_vers -productVersion)"
            [ "${macos%%.*}" -ge "$MIN_MACOS" ] || die "macOS $macos is too old." "Onda needs macOS $MIN_MACOS or later."
            ;;
        linux-*)
            glibc="$(getconf GNU_LIBC_VERSION 2>/dev/null | sed -n 's/^glibc 2\.\([0-9]*\).*/\1/p')"
            [ "${glibc:-0}" -ge "$MIN_GLIBC" ] || die "this Linux is not supported." "Onda needs glibc 2.$MIN_GLIBC or later (Debian 10, Ubuntu 20.04, Fedora 29 or newer)."
            if command -v dpkg-query >/dev/null 2>&1 &&
                [ "$(dpkg-query -W -f='${db:Status-Status}' onda 2>/dev/null || true)" = installed ]; then
                die "the onda .deb package is already installed here." "Keep that one, or remove it first: sudo apt remove onda"
            fi
            systemctl --user show-environment >/dev/null 2>&1 || die "systemd does not answer for your user." \
                "Onda uses it to start by itself. Log in directly (not with su) and run this command again."
            ;;
    esac
    free_mb="$(df -Pk "$HOME" | awk 'NR == 2 { print int($4 / 1024) }')"
    [ "$free_mb" -ge "$MIN_FREE_MB" ] || die "only $free_mb MB free in your home folder." "Onda needs about $MIN_FREE_MB MB."
    if command -v sha256sum >/dev/null 2>&1 && [ "$(uname -s)" = Linux ]; then
        sha256() { sha256sum "$1" | cut -d' ' -f1; }
    elif command -v shasum >/dev/null 2>&1; then
        sha256() { shasum -a 256 "$1" | cut -d' ' -f1; }
    else
        die "neither sha256sum nor shasum is available." "They are needed to check the downloads."
    fi

    installed=0
    if [ -e "$share/current" ]; then
        installed=1
    else
        for port in "$WEB_PORT" "$P2P_PORT"; do
            ! port_busy "$port" || die "port $port is already in use." \
                "Another program, or an Onda started by hand, is using it. Close it and run this command again."
        done
    fi
}

check_ollama() {
    tags="$(curl -fsS --noproxy '*' --max-time 10 "$OLLAMA/api/tags" 2>/dev/null)" || die "Ollama does not answer at $OLLAMA." \
        "If you do not have it: https://ollama.com/download" \
        "If you have it, start it, then run this command again."
    # One model per line. Models that only compute embeddings cannot chat.
    models="$(printf '%s' "$tags" | grep -o '"name"[[:space:]]*:[[:space:]]*"[^"]*"' |
        sed 's/.*"\([^"]*\)"$/\1/' | grep -Eiv 'embed|minilm|(^|/)bge-|rerank' || true)"
    [ -n "$models" ] || die "Ollama has no chat model yet." \
        "Choose one at https://ollama.com/library and download it, for example:" \
        "  ollama pull NAME" "Then run this command again."
}

choose_model() {
    if [ -n "$model" ]; then
        printf '%s\n' "$models" | grep -Fxq -- "$model" || die "Ollama does not have the model '$model'." "It has:" "$models"
        return
    fi
    # An update keeps the engine already chosen.
    [ "$installed" = 0 ] || return 0
    count="$(printf '%s\n' "$models" | wc -l)"
    if [ "$count" -eq 1 ]; then
        model="$models"
        return
    fi
    [ "$interactive" = 1 ] || { say "Several models: you will choose one on the page."; return 0; }
    say "Which model should Onda use? You can change it later."
    printf '%s\n' "$models" | awk '{ printf "  %d) %s\n", NR, $0 }'
    while [ -z "$model" ]; do
        ask "Number: "
        case "$answer" in
            "" | *[!0-9]*) ;;
            *) model="$(printf '%s\n' "$models" | sed -n "${answer}p" 2>/dev/null || true)" ;;
        esac
    done
}

choose_access() {
    [ -z "$access" ] || return 0
    [ "$installed" = 0 ] || return 0 # an update keeps the choice
    access=local
    ask "Open Onda from your phone too, on your home network? The connection is not encrypted. [y/N] "
    case "$answer" in [yYsS]*) access=lan ;; esac
}

fetch() { # fetch SHA256 NAME
    curl -fsSL --proto-redir '=https' --retry 3 --connect-timeout 20 -o "$tmp/$2" "$BASE_URL/$2" ||
        die "download failed: $2" "Check the connection and run this command again."
    [ "$(sha256 "$tmp/$2")" = "$1" ] || die "$2 is not the file expected (wrong hash)." \
        "Nothing was changed. If it happens again, please report it:" "https://github.com/projectonda/onda/issues"
}

in_use() { [ "$(basename "$(readlink "$share/current" 2>/dev/null || true)")" = "$(basename "$new")" ]; }

download_and_install() {
    mkdir -p "$share/versions"
    tmp="$(mktemp -d "$share/download.XXXXXX")"
    new="$share/versions/$VERSION-$(date +%Y%m%d%H%M%S)"
    # On any failure: remove what this run created, leave the rest alone. Not
    # the new version if it is already in use (an error in the last messages).
    status=0
    trap 'status=$?; rm -rf "$tmp"; [ "$status" = 0 ] || in_use || rm -rf "$new"; rmdir "$share/versions" "$share" 2>/dev/null || true; exit "$status"' EXIT
    trap 'exit 130' INT TERM HUP

    say "Downloading Onda $VERSION (about 60 MB) ..."
    release_files | awk -v t="$target" '$1 == t { print $2, $3 }' >"$tmp/list"
    [ -s "$tmp/list" ] || die "this release has no files for $target."
    while read -r hash name; do fetch "$hash" "$name"; done <"$tmp/list"
    gzip -dc "$tmp/uv-$target.gz" >"$tmp/uv"
    chmod +x "$tmp/uv"

    # Settings of another uv or Python on this computer must not matter here.
    for name in $(env | sed -n 's/^\(UV_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$name"; done
    unset PYTHONPATH PYTHONHOME VIRTUAL_ENV || true
    export UV_NO_CONFIG=1 UV_CACHE_DIR="$tmp/cache" UV_PYTHON_INSTALL_DIR="$share/python"
    export UV_PYTHON_INSTALL_BIN=0 UV_PYTHON_PREFERENCE=only-managed UV_NO_PROGRESS=1

    say "Preparing Python and the libraries (a minute or two) ..."
    {
        "$tmp/uv" python install --quiet 3.13 &&
            "$tmp/uv" venv --quiet --python 3.13 "$new" &&
            "$tmp/uv" pip install --quiet --python "$new/bin/python" --require-hashes \
                --only-binary :all: --default-index https://pypi.org/simple \
                --find-links "$tmp" -r "$tmp/requirements-$target.txt"
    } || die "the libraries could not be installed (see above)." "Nothing was changed."
}

main() {
    model="" access="" open=1
    while [ $# -gt 0 ]; do
        case "$1" in
            --model) [ $# -ge 2 ] || die "--model needs a name."; model="$2"; shift ;;
            --model=*) model="${1#--model=}" ;;
            --lan) access=lan ;;
            --local) access=local ;;
            --no-open) open=0 ;;
            --help | -h) usage; exit 0 ;;
            *) usage >&2; die "unknown option: $1" ;;
        esac
        shift
    done
    interactive=0
    if (: </dev/tty) 2>/dev/null; then interactive=1; fi
    share="$HOME/.local/share/onda"

    # Up to here and through the questions nothing is written.
    check_system
    check_ollama
    choose_model
    choose_access
    download_and_install

    set -- finish
    [ -z "$model" ] || set -- "$@" --model "$model"
    [ -z "$access" ] || set -- "$@" "--$access"
    [ "$open" = 1 ] || set -- "$@" --no-open
    (cd / && "$new/bin/python" -P -m onda.local_install "$@")
}

# Last line on purpose: a download cut half way runs nothing.
main "$@"
