"""fastecdsa works: sign and verify on the curves libp2p uses (spike)."""

from fastecdsa import curve, ecdsa, keys

for c in (curve.P256, curve.secp256k1):
    priv, pub = keys.gen_keypair(c)
    r, s = ecdsa.sign("onda", priv, curve=c)
    assert ecdsa.verify((r, s), "onda", pub, curve=c)
    assert not ecdsa.verify((r, s), "other", pub, curve=c)
print("fastecdsa ok")
