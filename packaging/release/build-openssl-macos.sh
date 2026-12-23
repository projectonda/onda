#!/usr/bin/env bash
# Static OpenSSL for the cryptography wheel on Intel Macs, in /tmp/openssl.
# Same version as in the upstream wheels of the pinned cryptography (see its
# CHANGELOG): bump the two together, with the hash of the new archive.
# Runs on CI runners only (it writes in /tmp).
set -euo pipefail

OPENSSL_VERSION=4.1.1
OPENSSL_SHA256=cb6a1080edd2f71fd0cf785d57df479fe67998aa166151f407cb50e50db8fc62
archive="openssl-${OPENSSL_VERSION}.tar.gz"

cd /tmp
curl -fsSL --retry 3 --connect-timeout 20 --max-time 300 -o "$archive" \
    "https://github.com/openssl/openssl/releases/download/openssl-${OPENSSL_VERSION}/$archive"
echo "$OPENSSL_SHA256  $archive" | shasum -a 256 -c
tar -xzf "$archive"
cd "openssl-${OPENSSL_VERSION}"
# Options as in the upstream wheels: static, no compression, no engines or
# loadable modules (nothing is read from the user's disk). Not `no-legacy`:
# cryptography looks for the legacy provider at every start and warns without.
./Configure darwin64-x86_64-cc --prefix=/tmp/openssl --libdir=lib --openssldir=/tmp/openssl \
    no-shared no-zlib no-comp no-module no-tests no-docs
make -j"$(sysctl -n hw.ncpu)"
make install_sw
