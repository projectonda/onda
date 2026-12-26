#!/usr/bin/env bash
# Build the onda .deb for Debian 13 (trixie) amd64.
#
#   packaging/deb/build.sh [--version 0.3.0~m1-1] [--out dist]
#
# Runs on a Debian 13 amd64 machine (the N150 itself or any trixie box) as a
# normal user: nothing is written outside a temp dir and --out. Needs:
#
#   sudo apt install python3.13-venv python3.13-dev build-essential \
#       dpkg-dev libgmp-dev git
#
# and network access to PyPI (dependency wheels + the hatchling build
# backend). Why a self-contained venv and not the alternatives: see
# docs/packaging.md.
#
# Layout produced:
#   /opt/onda/venv/                    Python 3.13 venv (onda + pinned deps)
#   /opt/onda/BUILD-MANIFEST           commit, date, pip freeze
#   /usr/bin/onda                      wrapper (reads /etc/onda/onda.env)
#   /usr/lib/systemd/system/onda.service
#   /etc/onda/onda.env                 conffile, 0640 (root:onda set by postinst)
#   /usr/share/doc/onda/copyright      Apache-2.0 text from LICENSE
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo="$(cd "$here/../.." && pwd)"
version="0.3.0~m1-1"
out="$repo/dist"
prefix="/opt/onda"
python="python3.13"

while [ $# -gt 0 ]; do
    case "$1" in
        --version) version="$2"; shift 2 ;;
        --out) out="$2"; shift 2 ;;
        -h|--help) sed -n '2,22p' "$0"; exit 0 ;;
        *) echo "unknown argument: $1" >&2; exit 2 ;;
    esac
done

die() { echo "build.sh: $*" >&2; exit 1; }

# ---- Preconditions ---------------------------------------------------------
[ -r /etc/os-release ] || die "not a Debian system (/etc/os-release missing)"
# shellcheck disable=SC1091
. /etc/os-release
[ "${ID:-}" = "debian" ] && [ "${VERSION_ID:-}" = "13" ] \
    || die "needs Debian 13 (found ${PRETTY_NAME:-unknown})"
[ "$(dpkg --print-architecture)" = "amd64" ] || die "needs amd64"
for cmd in "$python" dpkg-deb dpkg-shlibdeps gcc; do
    command -v "$cmd" >/dev/null || die "missing '$cmd' (see the apt line at the top of this script)"
done
"$python" -c 'import venv, ensurepip' 2>/dev/null || die "missing python3.13-venv"

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
stage="$work/root"
venv_stage="$stage$prefix/venv"
venv_final="$prefix/venv"
mkdir -p "$out"
out="$(cd "$out" && pwd)"

# ---- Python venv -----------------------------------------------------------
echo ">> creating venv"
"$python" -m venv "$venv_stage"
"$venv_stage/bin/pip" --disable-pip-version-check wheel --no-deps -w "$work/wheels" "$repo"
whl="$(ls "$work"/wheels/onda-*.whl)"
# [web]: the v0.3 web UI (starlette, hypercorn, argon2-cffi), pinned too.
"$venv_stage/bin/pip" --disable-pip-version-check install --no-cache-dir \
    -c "$here/constraints.txt" "${whl}[web]"

# Relocate: the venv was created under $stage, it will live at $prefix/venv.
# Text files (script shebangs, activate*, pyvenv.cfg) carry the build path;
# bytecode is regenerated below with the final path.
echo ">> relocating venv to $venv_final"
find "$venv_stage" -name __pycache__ -type d -prune -exec rm -rf {} +
# PEP 610 metadata records the local wheel path (file:///tmp/...): drop it.
rm -f "$venv_stage"/lib/python3.*/site-packages/onda-*.dist-info/direct_url.json
grep -rlI --null -F "$venv_stage" "$venv_stage" \
    | xargs -0 -r sed -i "s#$venv_stage#$venv_final#g"
"$venv_stage/bin/python" -m compileall -q -j 0 -s "$stage" -p / "$venv_stage/lib" >/dev/null
if grep -rl -F "$work" "$stage" >/dev/null 2>&1; then
    grep -rl -F "$work" "$stage" | head >&2
    die "build path leaked into the package (files above)"
fi

# ---- Package files -----------------------------------------------------------
echo ">> staging package files"
install -D -m 0755 "$here/onda-wrapper.sh" "$stage/usr/bin/onda"
install -D -m 0644 "$here/onda.service" "$stage/usr/lib/systemd/system/onda.service"
install -D -m 0640 "$here/onda.env" "$stage/etc/onda/onda.env"
install -D -m 0644 "$repo/LICENSE" "$stage/usr/share/doc/onda/copyright"
{
    echo "package_version: $version"
    echo "built_at: $(date -u +%Y-%m-%dT%H:%M:%SZ)"
    echo "git_commit: $(git -C "$repo" rev-parse HEAD 2>/dev/null || echo unknown)"
    echo "git_dirty: $(git -C "$repo" status --porcelain 2>/dev/null | grep -q . && echo yes || echo no)"
    echo "python: $("$venv_stage/bin/python" -VV | head -1)"
    echo "--- pip freeze"
    # Not bin/pip: its first line already names /opt/onda, not there on a clean machine.
    "$venv_stage/bin/python" -m pip --disable-pip-version-check freeze --all
} > "$stage$prefix/BUILD-MANIFEST"
chmod 0644 "$stage$prefix/BUILD-MANIFEST"

mkdir -p "$stage/DEBIAN"
install -m 0755 "$here/postinst" "$here/prerm" "$here/postrm" "$stage/DEBIAN/"
install -m 0644 "$here/conffiles" "$stage/DEBIAN/conffiles"

# ---- Shared-library dependencies -------------------------------------------
# dpkg-shlibdeps maps the native libraries our wheels link against (e.g.
# libgmp for fastecdsa) to Debian packages, so the target gets them via apt.
# Libraries vendored inside manylinux wheels (*.libs/) are private: passed
# with -l so they are not resolved against the system.
echo ">> computing shared-library dependencies"
mkdir -p "$work/shlibs/debian"
printf 'Source: onda\n\nPackage: onda\nArchitecture: amd64\n' > "$work/shlibs/debian/control"
mapfile -d '' sofiles < <(find "$venv_stage" -type f -name '*.so*' -print0)
libdirs=()
while IFS= read -r -d '' d; do libdirs+=("-l$d"); done \
    < <(find "$venv_stage" -type d -name '*.libs' -print0)
shlibs=""
if [ "${#sofiles[@]}" -gt 0 ]; then
    shlibs="$(cd "$work/shlibs" && dpkg-shlibdeps -O --ignore-missing-info \
        "${libdirs[@]}" "${sofiles[@]}" 2>"$work/shlibdeps.log" \
        | sed -n 's/^shlibs:Depends=//p')"
fi
depends="python3.13, adduser, systemd, init-system-helpers (>= 1.54)"
[ -n "$shlibs" ] && depends="$depends, $shlibs"

installed_size="$(du -sk --exclude=DEBIAN "$stage" | cut -f1)"
sed -e "s/@VERSION@/$version/" \
    -e "s/@INSTALLED_SIZE@/$installed_size/" \
    -e "s/@DEPENDS@/$depends/" \
    "$here/control.in" > "$stage/DEBIAN/control"

# ---- Build -------------------------------------------------------------------
deb="$out/onda_${version}_amd64.deb"
dpkg-deb --root-owner-group -Zxz --build "$stage" "$deb" >/dev/null
echo ">> built $deb"
dpkg-deb --field "$deb" Package Version Installed-Size Depends
sha256sum "$deb"
