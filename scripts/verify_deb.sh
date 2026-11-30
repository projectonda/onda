#!/usr/bin/env bash
# Verify the onda .deb on a clean Debian 13 amd64 machine (M1 PASS criteria).
#
# Remote (from a workstation, over SSH; the target user needs sudo):
#
#   scripts/verify_deb.sh --ssh user@n150.local [--port 22] [--identity KEY] dist/onda_*.deb
#
#   Copies the .deb and this script to the target, runs phase "pre" (checks
#   1-8), reboots the target, waits for SSH, runs phase "post" (checks 9-11)
#   and prints the PASS/FAIL table. sudo may ask for the password twice
#   (once per phase).
#
# Local (directly on the target):
#
#   sudo scripts/verify_deb.sh --phase pre ./onda_*.deb    # checks 1-8, then reboots
#   sudo scripts/verify_deb.sh --phase post                # after the reboot: 9-11
#
# Checks:
#    1  clean target: Debian 13 amd64, onda not installed, no /var/lib/onda, no /etc/onda
#    2  apt install ./onda_*.deb succeeds
#    3  onda.service is active and enabled
#    4  `onda info` answers (as user onda) with a DID
#    5  daemon logs are in journald
#    6  hardening: ProtectSystem=strict, ProtectHome, NoNewPrivileges, PrivateTmp,
#       Restart=on-failure, User=onda
#    7  /etc/onda/onda.env is 0640 root:onda
#    8  kill -9 of the main process -> systemd restarts it
#    9  after reboot: service active again by itself, same DID
#   10  apt remove: service gone, /var/lib/onda data and /etc/onda/onda.env kept
#   11  reinstall: service active again with the same DID
#
# Exit code: 0 if all 11 checks PASS, 1 otherwise.
set -euo pipefail

state_dir=/var/tmp/onda-verify
results="$state_dir/results.tsv"

usage() { sed -n '2,32p' "$0"; }

# ---------------------------------------------------------------------------
# Target-side helpers (run as root on the machine under test)
# ---------------------------------------------------------------------------

record() {  # record <n> <PASS|FAIL> <title> [detail]
    printf '%s\t%s\t%s\t%s\n' "$1" "$2" "$3" "${4:-}" >> "$results"
    printf '  [%s] %2s  %s %s\n' "$2" "$1" "$3" "${4:+($4)}"
}

check() {  # check <n> <title> <command...>: PASS if the command succeeds
    local n="$1" title="$2"; shift 2
    local detail
    if detail="$("$@" 2>&1)"; then
        record "$n" PASS "$title" "$(printf '%s' "$detail" | tail -1)"
    else
        record "$n" FAIL "$title" "$(printf '%s' "$detail" | tail -1)"
    fi
}

wait_active() {  # wait_active <seconds>
    local i
    for ((i = 0; i < $1; i++)); do
        systemctl is-active --quiet onda.service && return 0
        sleep 1
    done
    return 1
}

node_did() {  # print the DID reported by `onda info`, retrying up to 30 s
    local i out
    for ((i = 0; i < 30; i++)); do
        if out="$(runuser -u onda -- /usr/bin/onda info 2>/dev/null)"; then
            printf '%s' "$out" | /opt/onda/venv/bin/python -c 'import json,sys; print(json.load(sys.stdin)["did"])' && return 0
        fi
        sleep 1
    done
    return 1
}

c1_clean() {
    # shellcheck disable=SC1091
    . /etc/os-release
    [ "${ID:-}" = debian ] && [ "${VERSION_ID:-}" = 13 ] || { echo "not Debian 13: ${PRETTY_NAME:-?}"; return 1; }
    [ "$(dpkg --print-architecture)" = amd64 ] || { echo "not amd64"; return 1; }
    if dpkg-query -W -f='${db:Status-Status}' onda 2>/dev/null | grep -qv '^not-installed$'; then
        echo "onda package already known to dpkg"; return 1
    fi
    [ ! -e /var/lib/onda ] || { echo "/var/lib/onda exists"; return 1; }
    [ ! -e /etc/onda ] || { echo "/etc/onda exists"; return 1; }
    echo "${PRETTY_NAME}, amd64, no onda"
}

c2_install() {
    DEBIAN_FRONTEND=noninteractive apt-get install -y "$state_dir/onda.deb" >"$state_dir/apt-install.log" 2>&1 \
        || { tail -3 "$state_dir/apt-install.log"; return 1; }
    dpkg-query -W -f='${Version}\n' onda
}

c3_active_enabled() {
    wait_active 30 || { echo "is-active: $(systemctl is-active onda.service || true)"; return 1; }
    systemctl is-enabled --quiet onda.service || { echo "is-enabled: $(systemctl is-enabled onda.service || true)"; return 1; }
    echo "active, enabled"
}

c4_info() {
    local did
    did="$(node_did)" || { echo "onda info did not answer within 30 s"; return 1; }
    printf '%s\n' "$did" > "$state_dir/did"
    echo "$did"
}

c5_journald() {
    journalctl -b -u onda.service --no-pager -o cat | grep -m1 "Onda node '" \
        || { echo "no daemon start line in journald"; return 1; }
}

c6_hardening() {
    local got want
    got="$(systemctl show onda.service -p User -p ProtectSystem -p ProtectHome -p NoNewPrivileges -p PrivateTmp -p Restart | sort | tr '\n' ' ')"
    want="NoNewPrivileges=yes PrivateTmp=yes ProtectHome=yes ProtectSystem=strict Restart=on-failure User=onda "
    [ "$got" = "$want" ] || { echo "got: $got"; return 1; }
    echo "$got"
}

c7_env_perms() {
    local got
    got="$(stat -c '%a %U %G' /etc/onda/onda.env)"
    [ "$got" = "640 root onda" ] || { echo "got: $got"; return 1; }
    echo "$got"
}

c8_kill_restart() {
    local old new i
    old="$(systemctl show -p MainPID --value onda.service)"
    [ "$old" -gt 0 ] || { echo "no MainPID"; return 1; }
    kill -9 "$old"
    for ((i = 0; i < 30; i++)); do
        sleep 1
        new="$(systemctl show -p MainPID --value onda.service)"
        if [ "$new" -gt 0 ] && [ "$new" != "$old" ] && systemctl is-active --quiet onda.service; then
            echo "pid $old killed, restarted as $new after ~$((i + 1)) s"
            return 0
        fi
    done
    echo "not restarted within 30 s (state: $(systemctl is-active onda.service || true))"
    return 1
}

c9_after_reboot() {
    local boot_before did
    boot_before="$(cat "$state_dir/boot_id")"
    [ "$(cat /proc/sys/kernel/random/boot_id)" != "$boot_before" ] || { echo "no reboot happened"; return 1; }
    wait_active 60 || { echo "not active after reboot"; return 1; }
    did="$(node_did)" || { echo "onda info did not answer"; return 1; }
    [ "$did" = "$(cat "$state_dir/did")" ] || { echo "DID changed: $did"; return 1; }
    echo "active after reboot, same DID"
}

c10_remove_keeps_data() {
    DEBIAN_FRONTEND=noninteractive apt-get remove -y onda >"$state_dir/apt-remove.log" 2>&1 \
        || { tail -3 "$state_dir/apt-remove.log"; return 1; }
    ! systemctl is-active --quiet onda.service || { echo "service still active"; return 1; }
    [ ! -e /usr/lib/systemd/system/onda.service ] || { echo "unit file still present"; return 1; }
    [ -f /var/lib/onda/default/identity.json ] || { echo "identity.json gone"; return 1; }
    [ -f /etc/onda/onda.env ] || { echo "onda.env gone"; return 1; }
    echo "service gone; identity.json and onda.env kept"
}

c11_reinstall() {
    local did
    DEBIAN_FRONTEND=noninteractive apt-get install -y "$state_dir/onda.deb" >"$state_dir/apt-reinstall.log" 2>&1 \
        || { tail -3 "$state_dir/apt-reinstall.log"; return 1; }
    wait_active 30 || { echo "not active after reinstall"; return 1; }
    did="$(node_did)" || { echo "onda info did not answer"; return 1; }
    [ "$did" = "$(cat "$state_dir/did")" ] || { echo "DID changed: $did"; return 1; }
    echo "active, same DID"
}

print_table() {
    local fails
    echo
    echo "| # | Check | Result | Detail |"
    echo "|---|---|---|---|"
    awk -F'\t' '{ printf "| %s | %s | %s | %s |\n", $1, $3, $2, $4 }' "$results"
    fails="$(awk -F'\t' '$2 != "PASS"' "$results" | wc -l)"
    local total
    total="$(wc -l < "$results")"
    echo
    if [ "$total" -eq 11 ] && [ "$fails" -eq 0 ]; then
        echo "RESULT: PASS (11/11)"
        return 0
    fi
    echo "RESULT: FAIL ($((total - fails))/11 passed)"
    return 1
}

phase_pre() {
    local deb="$1"
    [ "$(id -u)" -eq 0 ] || { echo "phase pre must run as root (sudo)" >&2; exit 2; }
    [ -f "$deb" ] || { echo "no such .deb: $deb" >&2; exit 2; }
    mkdir -p "$state_dir"
    [ "$(cd "$(dirname "$deb")" && pwd)/$(basename "$deb")" = "$state_dir/onda.deb" ] || cp "$deb" "$state_dir/onda.deb"
    : > "$results"
    echo "== onda .deb verification, phase pre ($(hostname), $(date -u +%FT%TZ))"
    check 1 "clean Debian 13 amd64 target" c1_clean
    check 2 "apt install ./onda_*.deb" c2_install
    check 3 "onda.service active + enabled" c3_active_enabled
    check 4 "onda info answers with a DID" c4_info
    check 5 "logs in journald" c5_journald
    check 6 "systemd hardening + restart policy" c6_hardening
    check 7 "/etc/onda/onda.env is 0640 root:onda" c7_env_perms
    check 8 "kill -9 -> automatic restart" c8_kill_restart
    cat /proc/sys/kernel/random/boot_id > "$state_dir/boot_id"
}

phase_post() {
    [ "$(id -u)" -eq 0 ] || { echo "phase post must run as root (sudo)" >&2; exit 2; }
    [ -f "$results" ] && [ -f "$state_dir/boot_id" ] || { echo "run --phase pre first" >&2; exit 2; }
    echo "== onda .deb verification, phase post ($(hostname), $(date -u +%FT%TZ))"
    check 9 "after reboot: active by itself, same DID" c9_after_reboot
    check 10 "apt remove keeps /var/lib/onda + onda.env" c10_remove_keeps_data
    check 11 "reinstall: active, same DID" c11_reinstall
    print_table
}

# ---------------------------------------------------------------------------
# Workstation side: drive both phases over SSH
# ---------------------------------------------------------------------------

remote() {
    local target="$1" port="$2" identity="$3" deb="$4"
    local ssh_opts=(-p "$port" -o ServerAliveInterval=10)
    local scp_opts=(-P "$port")
    if [ -n "$identity" ]; then
        ssh_opts+=(-i "$identity")
        scp_opts+=(-i "$identity")
    fi
    # /var/tmp, not /tmp: /tmp is a tmpfs on trixie and the reboot wipes it.
    local rdir="/var/tmp/onda-verify-upload"

    echo ">> uploading $(basename "$deb") and verify_deb.sh to $target"
    ssh "${ssh_opts[@]}" "$target" "mkdir -p $rdir"
    scp "${scp_opts[@]}" "$deb" "$target:$rdir/onda.deb"
    scp "${scp_opts[@]}" "$0" "$target:$rdir/verify_deb.sh"

    echo ">> phase pre (checks 1-8)"
    ssh -t "${ssh_opts[@]}" "$target" "sudo bash $rdir/verify_deb.sh --phase pre $rdir/onda.deb && sudo systemd-run --quiet --on-active=3 systemctl reboot" \
        || echo "!! phase pre reported an error; continuing to collect results"

    echo ">> waiting for the target to reboot"
    sleep 15
    local i
    for ((i = 0; i < 60; i++)); do
        if ssh "${ssh_opts[@]}" -o ConnectTimeout=5 -o BatchMode=yes "$target" true 2>/dev/null; then
            break
        fi
        sleep 5
    done

    echo ">> phase post (checks 9-11)"
    ssh -t "${ssh_opts[@]}" "$target" "sudo bash $rdir/verify_deb.sh --phase post"
}

main() {
    local phase="" ssh_target="" port=22 identity="" deb=""
    while [ $# -gt 0 ]; do
        case "$1" in
            --phase) phase="$2"; shift 2 ;;
            --ssh) ssh_target="$2"; shift 2 ;;
            --port) port="$2"; shift 2 ;;
            --identity) identity="$2"; shift 2 ;;
            -h|--help) usage; exit 0 ;;
            -*) echo "unknown option: $1" >&2; exit 2 ;;
            *) deb="$1"; shift ;;
        esac
    done

    if [ -n "$ssh_target" ]; then
        [ -n "$deb" ] && [ -f "$deb" ] || { echo "give the path of the .deb" >&2; exit 2; }
        remote "$ssh_target" "$port" "$identity" "$deb"
        return
    fi
    case "$phase" in
        pre)
            [ -n "$deb" ] || { echo "phase pre needs the path of the .deb" >&2; exit 2; }
            phase_pre "$deb"
            echo ">> now reboot (sudo systemctl reboot) and run: sudo $0 --phase post"
            ;;
        post) phase_post ;;
        *) usage; exit 2 ;;
    esac
}

main "$@"
