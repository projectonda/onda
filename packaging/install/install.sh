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

# Italian when the system is in Italian. Same rules as `system_language` in
# src/onda/local_install.py.
find_language() {
    wanted="${LC_ALL:-${LC_MESSAGES:-}}"
    if [ -z "$wanted" ] && [ "$(uname -s)" = Darwin ]; then
        # The language chosen in System Settings; LANG can follow the region.
        wanted="$(defaults read -g AppleLanguages 2>/dev/null | tr -d ' ("\n' || true)"
    fi
    case "${wanted:-${LANG:-}}" in it*) language=it ;; *) language=en ;; esac
}
t() { if [ "$language" = it ]; then printf '%s' "$2"; else printf '%s' "$1"; fi; } # t ENGLISH ITALIAN

die() {
    printf '\n%s: %s\n' "$(t "Onda was not installed" "Onda non è stata installata")" "$1" >&2
    shift
    for line in "$@"; do printf '%s\n' "$line" >&2; done
    exit 1
}

usage() {
    if [ "$language" = it ]; then
        cat <<'EOF_USAGE'
Uso: install.sh [opzioni]
  --model NOME   usa questo modello di Ollama (altrimenti: l'unico, o chiede)
  --lan          la pagina si apre anche dal telefono, sulla rete di casa
  --local        la pagina si apre solo su questo computer (predefinito)
  --no-open      non aprire il browser alla fine
  --help
EOF_USAGE
        return
    fi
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
        read -r answer </dev/tty || die "$(t "no answer." "nessuna risposta.")"
    fi
}

port_busy() { # 7 = nobody listens there
    code=0
    curl -s -o /dev/null --noproxy '*' --max-time 3 "http://127.0.0.1:$1/" || code=$?
    [ "$code" -ne 7 ]
}

check_system() {
    [ -z "${SUDO_USER:-}" ] || die "$(t "do not use sudo." "non usare sudo.")" \
        "$(t "Onda goes in your own home folder. Run the same command without sudo." \
            "Onda va nella tua cartella personale. Ripeti lo stesso comando senza sudo.")"
    for tool in curl gzip awk sed grep df; do
        command -v "$tool" >/dev/null 2>&1 || die "$(t "'$tool' is missing." "manca '$tool'.")" \
            "$(t "Install it and run this command again." "Installalo e ripeti questo comando.")"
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
        *) die "$(t "$(uname -s) on $(uname -m) is not supported." "$(uname -s) su $(uname -m) non è supportato.")" \
            "$(t "Onda runs on macOS and Linux, 64 bit (Intel/AMD or ARM)." \
                "Onda funziona su macOS e Linux a 64 bit (Intel/AMD o ARM).")" ;;
    esac
    case "$target" in
        macos-*)
            macos="$(sw_vers -productVersion)"
            [ "${macos%%.*}" -ge "$MIN_MACOS" ] || die "$(t "macOS $macos is too old." "macOS $macos è troppo vecchio.")" \
                "$(t "Onda needs macOS $MIN_MACOS or later." "Onda richiede macOS $MIN_MACOS o successivo.")"
            ;;
        linux-*)
            glibc="$(getconf GNU_LIBC_VERSION 2>/dev/null | sed -n 's/^glibc 2\.\([0-9]*\).*/\1/p')"
            [ "${glibc:-0}" -ge "$MIN_GLIBC" ] || die "$(t "this Linux is not supported." "questo Linux non è supportato.")" \
                "$(t "Onda needs glibc 2.$MIN_GLIBC or later (Debian 10, Ubuntu 20.04, Fedora 29 or newer)." \
                    "Onda richiede glibc 2.$MIN_GLIBC o successiva (da Debian 10, Ubuntu 20.04, Fedora 29 in poi).")"
            if command -v dpkg-query >/dev/null 2>&1 &&
                [ "$(dpkg-query -W -f='${db:Status-Status}' onda 2>/dev/null || true)" = installed ]; then
                die "$(t "the onda .deb package is already installed here." "qui c'è già il pacchetto .deb di onda.")" \
                    "$(t "Keep that one, or remove it first" "Tieni quello, oppure prima rimuovilo"): sudo apt remove onda"
            fi
            systemctl --user show-environment >/dev/null 2>&1 || die \
                "$(t "systemd does not answer for your user." "systemd non risponde per il tuo utente.")" \
                "$(t "Onda uses it to start by itself. Log in directly (not with su) and run this command again." \
                    "Onda lo usa per avviarsi da sola. Accedi direttamente (non con su) e ripeti questo comando.")"
            ;;
    esac
    free_mb="$(df -Pk "$HOME" | awk 'NR == 2 { print int($4 / 1024) }')"
    [ "$free_mb" -ge "$MIN_FREE_MB" ] || die \
        "$(t "only $free_mb MB free in your home folder." "solo $free_mb MB liberi nella tua cartella personale.")" \
        "$(t "Onda needs about $MIN_FREE_MB MB." "Onda richiede circa $MIN_FREE_MB MB.")"
    if command -v sha256sum >/dev/null 2>&1 && [ "$(uname -s)" = Linux ]; then
        sha256() { sha256sum "$1" | cut -d' ' -f1; }
    elif command -v shasum >/dev/null 2>&1; then
        sha256() { shasum -a 256 "$1" | cut -d' ' -f1; }
    else
        die "$(t "neither sha256sum nor shasum is available." "non ci sono né sha256sum né shasum.")" \
            "$(t "They are needed to check the downloads." "Servono a controllare i file scaricati.")"
    fi

    # The link `current` can be missing or broken; the program is still ours,
    # and it may be what uses the ports. Installing again writes the link.
    installed=0
    for python in "$share"/current/bin/python "$share"/versions/*/bin/python; do
        [ ! -x "$python" ] || installed=1
    done
    if [ "$installed" = 0 ]; then
        for port in "$WEB_PORT" "$P2P_PORT"; do
            ! port_busy "$port" || die \
                "$(t "port $port is already in use." "la porta $port è già occupata.")" \
                "$(t "Another program, or an Onda started by hand, is using it. Close it and run this command again." \
                    "La usa un altro programma, o una Onda avviata a mano. Chiudilo e ripeti questo comando.")"
        done
    fi
}

check_ollama() {
    tags="$(curl -fsS --noproxy '*' --max-time 10 "$OLLAMA/api/tags" 2>/dev/null)" || die \
        "$(t "Ollama does not answer at $OLLAMA." "Ollama non risponde su $OLLAMA.")" \
        "$(t "If you do not have it" "Se non ce l'hai"): https://ollama.com/download" \
        "$(t "If you have it, start it, then run this command again." "Se ce l'hai, avvialo e ripeti questo comando.")"
    # One model per line. Models that only compute embeddings cannot chat.
    models="$(printf '%s' "$tags" | grep -o '"name"[[:space:]]*:[[:space:]]*"[^"]*"' |
        sed 's/.*"\([^"]*\)"$/\1/' | grep -Eiv 'embed|minilm|(^|/)bge-|rerank' || true)"
    [ -n "$models" ] || die \
        "$(t "Ollama has no chat model yet." "Ollama non ha ancora un modello per la chat.")" \
        "$(t "Choose one at https://ollama.com/library and download it, for example:" \
            "Scegline uno su https://ollama.com/library e scaricalo, per esempio:")" \
        "  ollama pull $(t NAME NOME)" "$(t "Then run this command again." "Poi ripeti questo comando.")"
}

choose_model() {
    if [ -n "$model" ]; then
        printf '%s\n' "$models" | grep -Fxq -- "$model" || die \
            "$(t "Ollama does not have the model '$model'." "Ollama non ha il modello '$model'.")" "$(t "It has:" "Ha:")" "$models"
        return
    fi
    # An update keeps the engine already chosen.
    [ "$installed" = 0 ] || return 0
    count="$(printf '%s\n' "$models" | wc -l)"
    if [ "$count" -eq 1 ]; then
        model="$models"
        return
    fi
    [ "$interactive" = 1 ] || { say "$(t "Several models: you will choose one on the page." "Più modelli: ne sceglierai uno nella pagina.")"; return 0; }
    say "$(t "Which model should Onda use? You can change it later." "Quale modello deve usare Onda? Potrai cambiarlo.")"
    printf '%s\n' "$models" | awk '{ printf "  %d) %s\n", NR, $0 }'
    while [ -z "$model" ]; do
        ask "$(t "Number: " "Numero: ")"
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
    ask "$(t "Open Onda from your phone too, on your home network? The connection is not encrypted. [y/N] " \
        "Vuoi aprire Onda anche dal telefono, sulla rete di casa? La connessione non è cifrata. [s/N] ")"
    case "$answer" in [yYsS]*) access=lan ;; esac
}

fetch() { # fetch SHA256 NAME
    curl -fsSL --proto-redir '=https' --retry 3 --connect-timeout 20 -o "$tmp/$2" "$BASE_URL/$2" ||
        die "$(t "download failed: $2" "download non riuscito: $2")" \
            "$(t "Check the connection and run this command again." "Controlla la connessione e ripeti questo comando.")"
    [ "$(sha256 "$tmp/$2")" = "$1" ] || die \
        "$(t "$2 is not the file expected (wrong hash)." "$2 non è il file atteso (hash sbagliato).")" \
        "$(t "Nothing was changed. If it happens again, please report it:" \
            "Non è cambiato niente. Se succede ancora, segnalalo:")" "https://github.com/projectonda/onda/issues"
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

    say "$(t "Downloading Onda $VERSION (about 60 MB) ..." "Scarico Onda $VERSION (circa 60 MB) ...")"
    release_files | awk -v t="$target" '$1 == t { print $2, $3 }' >"$tmp/list"
    [ -s "$tmp/list" ] || die "$(t "this release has no files for $target." "questa versione non ha file per $target.")"
    while read -r hash name; do fetch "$hash" "$name"; done <"$tmp/list"
    gzip -dc "$tmp/uv-$target.gz" >"$tmp/uv"
    chmod +x "$tmp/uv"

    # Settings of another uv or Python on this computer must not matter here.
    for name in $(env | sed -n 's/^\(UV_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$name"; done
    unset PYTHONPATH PYTHONHOME VIRTUAL_ENV || true
    export UV_NO_CONFIG=1 UV_CACHE_DIR="$tmp/cache" UV_PYTHON_INSTALL_DIR="$share/python"
    export UV_PYTHON_INSTALL_BIN=0 UV_PYTHON_PREFERENCE=only-managed UV_NO_PROGRESS=1

    say "$(t "Preparing Python and the libraries (a minute or two) ..." "Preparo Python e le librerie (un minuto o due) ...")"
    {
        "$tmp/uv" python install --quiet 3.13 &&
            "$tmp/uv" venv --quiet --python 3.13 "$new" &&
            "$tmp/uv" pip install --quiet --python "$new/bin/python" --require-hashes \
                --only-binary :all: --default-index https://pypi.org/simple \
                --find-links "$tmp" -r "$tmp/requirements-$target.txt"
    } || die "$(t "the libraries could not be installed (see above)." "non è stato possibile installare le librerie (vedi sopra).")" \
        "$(t "Nothing was changed." "Non è cambiato niente.")"
}

main() {
    find_language
    model="" access="" open=1
    while [ $# -gt 0 ]; do
        case "$1" in
            --model) [ $# -ge 2 ] || die "$(t "--model needs a name." "a --model serve un nome.")"; model="$2"; shift ;;
            --model=*) model="${1#--model=}" ;;
            --lan) access=lan ;;
            --local) access=local ;;
            --no-open) open=0 ;;
            --help | -h) usage; exit 0 ;;
            *) usage >&2; die "$(t "unknown option: $1" "opzione sconosciuta: $1")" ;;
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
