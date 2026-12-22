"""What Onda needs from the compiled dependencies works on this machine.

Run by the release workflow with the installed venv, on every system.
"""

from __future__ import annotations

import importlib

import argon2
from cryptography.hazmat.backends.openssl import backend
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from fastecdsa import curve, ecdsa, keys


def main() -> None:
    for c in (curve.P256, curve.secp256k1):  # the curves libp2p uses
        private, public = keys.gen_keypair(c)
        signature = ecdsa.sign("onda", private, curve=c)
        assert ecdsa.verify(signature, "onda", public, curve=c)
        assert not ecdsa.verify(signature, "other", public, curve=c)

    key = Ed25519PrivateKey.generate()
    key.public_key().verify(key.sign(b"onda"), b"onda")
    box = ChaCha20Poly1305(ChaCha20Poly1305.generate_key())
    assert box.decrypt(b"0" * 12, box.encrypt(b"0" * 12, b"onda", None), None) == b"onda"

    hasher = argon2.PasswordHasher()
    assert hasher.verify(hasher.hash("onda"), "onda")

    for name in ("libp2p", "onda.web"):
        importlib.import_module(name)

    print("ok:", backend.openssl_version_text())


if __name__ == "__main__":
    main()
