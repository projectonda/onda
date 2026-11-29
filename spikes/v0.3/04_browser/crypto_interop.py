"""Spike 04a: PyNaCl (node side) <-> tweetnacl-js (browser side) interop.

Proves the exact primitives option B needs, end to end, across languages:
  1. phone -> node : crypto_box (X25519 + XSalsa20-Poly1305), phone keys made in JS
  2. node -> phone : crypto_box reply + detached Ed25519 signature by the node's key
  3. tamper        : a "malicious relay" flips one byte of the signed ciphertext
                     -> JS signature verification MUST fail AND box.open MUST fail.

The JS half (crypto_interop.mjs) runs under Node with the same tweetnacl build
that would ship to the browser; tweetnacl is pure JS with no WebCrypto
dependency, so the result carries over to an insecure-context page.

Run: cd spikes/v0.3/04_browser && npm i && ../.venv081/bin/python crypto_interop.py
"""

from __future__ import annotations

import base64
import json
import subprocess
import sys
from pathlib import Path

from nacl.public import Box, PrivateKey, PublicKey
from nacl.signing import SigningKey

HERE = Path(__file__).parent
b64 = lambda b: base64.b64encode(b).decode()  # noqa: E731
unb64 = base64.b64decode


def js(cmd: dict) -> dict:
    out = subprocess.run(
        ["node", str(HERE / "crypto_interop.mjs")],
        input=json.dumps(cmd), capture_output=True, text=True, check=True,
    )
    return json.loads(out.stdout)


def main() -> None:
    node_x = PrivateKey.generate()   # node X25519 (published in pairing QR)
    node_sig = SigningKey.generate()  # node Ed25519 (the did:key)

    # 1. JS generates its keypair and encrypts a prompt to the node.
    r1 = js({"op": "init_and_encrypt", "node_x_pub": b64(bytes(node_x.public_key)),
             "plaintext": "Ciao, sono il telefono"})
    phone_pub = PublicKey(unb64(r1["phone_pub"]))
    box = Box(node_x, phone_pub)
    got = box.decrypt(unb64(r1["ciphertext"]), unb64(r1["nonce"])).decode()
    step1 = got == "Ciao, sono il telefono"

    # 2. Node answers: encrypt, then sign (nonce||ciphertext) with Ed25519.
    enc = box.encrypt("Risposta dal nodo".encode())
    blob = enc.nonce + enc.ciphertext
    sig = node_sig.sign(blob).signature
    common = {"phone_sec": r1["phone_sec"], "node_x_pub": b64(bytes(node_x.public_key)),
              "node_ed_pub": b64(bytes(node_sig.verify_key)), "sig": b64(sig)}
    r2 = js({"op": "verify_and_decrypt", "blob": b64(blob), **common})
    step2 = r2["sig_ok"] and r2["plaintext"] == "Risposta dal nodo"

    # 3. Malicious relay flips one byte in the middle of the ciphertext.
    bad = bytearray(blob)
    bad[len(bad) // 2] ^= 0x01
    r3 = js({"op": "verify_and_decrypt", "blob": b64(bytes(bad)), **common})
    step3 = (not r3["sig_ok"]) and r3["plaintext"] is None

    print(json.dumps({"phone_to_node_box": step1, "node_to_phone_box_and_sig": step2,
                      "tampered_rejected": step3, "tampered_detail": r3}, indent=2))
    ok = step1 and step2 and step3
    print("RESULT:", "PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
