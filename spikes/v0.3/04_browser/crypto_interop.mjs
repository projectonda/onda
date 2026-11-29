// JS half of spike 04a. Reads one JSON command on stdin, writes JSON on stdout.
// Uses tweetnacl exactly as a browser page would (no WebCrypto).
import nacl from "tweetnacl";

const b64 = (u8) => Buffer.from(u8).toString("base64");
const unb64 = (s) => new Uint8Array(Buffer.from(s, "base64"));

let input = "";
for await (const chunk of process.stdin) input += chunk;
const cmd = JSON.parse(input);

if (cmd.op === "init_and_encrypt") {
  const kp = nacl.box.keyPair();
  const nonce = nacl.randomBytes(nacl.box.nonceLength);
  const ct = nacl.box(new TextEncoder().encode(cmd.plaintext), nonce, unb64(cmd.node_x_pub), kp.secretKey);
  console.log(JSON.stringify({ phone_pub: b64(kp.publicKey), phone_sec: b64(kp.secretKey), nonce: b64(nonce), ciphertext: b64(ct) }));
} else if (cmd.op === "verify_and_decrypt") {
  const blob = unb64(cmd.blob);
  // Verify FIRST: a relay that tampers must be caught before we even try to decrypt.
  const sigOk = nacl.sign.detached.verify(blob, unb64(cmd.sig), unb64(cmd.node_ed_pub));
  let plaintext = null;
  if (sigOk) {
    const nonce = blob.slice(0, nacl.box.nonceLength);
    const ct = blob.slice(nacl.box.nonceLength);
    const pt = nacl.box.open(ct, nonce, unb64(cmd.node_x_pub), unb64(cmd.phone_sec));
    plaintext = pt ? new TextDecoder().decode(pt) : null;
  } else {
    // Also show box.open independently rejects it (Poly1305 MAC).
    const nonce = blob.slice(0, nacl.box.nonceLength);
    const pt = nacl.box.open(blob.slice(nacl.box.nonceLength), nonce, unb64(cmd.node_x_pub), unb64(cmd.phone_sec));
    if (pt) plaintext = "UNEXPECTED_DECRYPT";
  }
  console.log(JSON.stringify({ sig_ok: sigOk, plaintext }));
}
