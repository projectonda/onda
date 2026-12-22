#!/usr/bin/env bash
# GMP for the fastecdsa wheels, on Linux (inside the manylinux container) and
# macOS. Installed in /tmp/gmp; auditwheel or delocate then copies the shared
# library into each wheel. Shared, not static: GMP is LGPL and the user must
# be able to replace it.
#
# One GMP for every system, so one source archive goes with the release.
# Runs on CI runners only (it writes in /tmp).
set -euo pipefail

GMP_VERSION=6.3.0
GMP_SHA256=a3c2b80201b89e68616f4ad30bc66aee4927c3ce50e33929ca819d5c43538898
archive="gmp-${GMP_VERSION}.tar.xz"

here="$(cd "$(dirname "$0")" && pwd)"
cd /tmp
# In the release workflow one job downloads the archive for all the others.
[ ! -f "$here/$archive" ] || cp "$here/$archive" .
# gmplib.org often does not answer CI runners: GNU mirrors first. The hash
# decides, whatever the source.
got=""
[ ! -f "$archive" ] || got="a local copy"
for base in https://ftpmirror.gnu.org/gmp https://ftp.gnu.org/gnu/gmp https://gmplib.org/download/gmp; do
    [ -z "$got" ] || break
    if curl -fsSL --retry 3 --connect-timeout 20 --max-time 180 -o "$archive" "$base/$archive"; then
        got="$base"
    fi
done
[ -n "$got" ] || { echo "GMP download failed from every source" >&2; exit 1; }
echo "GMP from $got"
# macOS also has a `sha256sum`, but its -c is different: go by the system.
if [ "$(uname -s)" = Darwin ]; then
    echo "$GMP_SHA256  $archive" | shasum -a 256 -c
else
    echo "$GMP_SHA256  $archive" | sha256sum -c
fi
[ "${1:-}" != "--download-only" ] || exit 0

tar -xf "$archive"
cd "gmp-${GMP_VERSION}"
# GMP_ARCH=arm64 on an Intel Mac: build for Apple Silicon (release.yml says
# why). The result cannot run here, so `make check` is skipped.
arch="${GMP_ARCH:-$(uname -m)}"
options=()
if [ "$arch" != "$(uname -m)" ]; then
    [ "$(uname -s) $arch" = "Darwin arm64" ] || { echo "cannot build for $arch here" >&2; exit 1; }
    options+=(--build=x86_64-apple-darwin --host=aarch64-apple-darwin)
    export CC="clang -arch arm64" CC_FOR_BUILD=clang
elif [ "$arch" = x86_64 ]; then
    # The CPU is detected at run time. Without this GMP is tuned for the
    # runner's CPU and may crash on an older one.
    options+=(--enable-fat)
fi
jobs="$(getconf _NPROCESSORS_ONLN)"
# ${options[@]+...}: bash 3.2 (macOS) calls an empty array unset.
./configure --prefix=/tmp/gmp --enable-shared --disable-static ${options[@]+"${options[@]}"}
make -j"$jobs"
[ "$arch" != "$(uname -m)" ] || make check -j"$jobs"
make install
