#!/usr/bin/env bash
# GMP for the fastecdsa wheels on macOS (spike). Installed in /tmp/gmp,
# then copied into each wheel by delocate.
set -euo pipefail
GMP_VERSION=6.3.0
GMP_SHA256=a3c2b80201b89e68616f4ad30bc66aee4927c3ce50e33929ca819d5c43538898
cd /tmp
# gmplib.org is often unreachable from CI runners: try the GNU mirrors first.
# The hash below decides, whatever the source.
got=""
for base in https://ftpmirror.gnu.org/gmp https://ftp.gnu.org/gnu/gmp https://gmplib.org/download/gmp; do
  if curl -fsSL --retry 3 --connect-timeout 20 -o "gmp-${GMP_VERSION}.tar.xz" "${base}/gmp-${GMP_VERSION}.tar.xz"; then
    got="$base"
    break
  fi
done
[ -n "$got" ] || { echo "GMP download failed from every source" >&2; exit 1; }
echo "GMP from ${got}"
echo "${GMP_SHA256}  gmp-${GMP_VERSION}.tar.xz" | shasum -a 256 -c
tar -xf "gmp-${GMP_VERSION}.tar.xz"
cd "gmp-${GMP_VERSION}"
export MACOSX_DEPLOYMENT_TARGET=11.0
extra=()
if [ "$(uname -m)" = x86_64 ]; then extra+=(--enable-fat); fi
./configure --prefix=/tmp/gmp --enable-shared --disable-static "${extra[@]}"
make -j"$(sysctl -n hw.ncpu)"
make check -j"$(sysctl -n hw.ncpu)"
make install
