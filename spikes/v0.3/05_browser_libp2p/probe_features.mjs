// Spike 05b: which browser primitives exist, in a secure vs insecure context.
// "insecure" = page loaded from a LAN IP over plain http (like http://onda.local:8080).
import * as pw from 'playwright'
import { createServer } from 'node:http'
import { networkInterfaces } from 'node:os'
const lan = Object.values(networkInterfaces()).flat().find(i => i.family === 'IPv4' && !i.internal)?.address
const srv = createServer((q, r) => { r.setHeader('content-type', 'text/html'); r.end('<!doctype html><p>probe') }).listen(18182, '0.0.0.0')
const probe = () => ({
  isSecureContext: window.isSecureContext,
  subtle: !!(window.crypto && window.crypto.subtle),
  webtransport: typeof WebTransport !== 'undefined',
  webauthn: typeof PublicKeyCredential !== 'undefined',
  serviceWorker: 'serviceWorker' in navigator,
  rtcPeerConnection: typeof RTCPeerConnection !== 'undefined',
})
const out = {}
for (const engine of ['chromium', 'webkit', 'firefox']) {
  const b = await pw[engine].launch(); const p = await b.newPage()
  out[engine] = { version: b.version() }
  for (const [label, url] of [['secure_localhost', 'http://localhost:18182/'], ['insecure_lan_http', `http://${lan}:18182/`]]) {
    await p.goto(url); const r = await p.evaluate(probe)
    // X25519 / Ed25519 in WebCrypto (only meaningful where subtle exists)
    if (r.subtle) {
      r.x25519 = await p.evaluate(() => crypto.subtle.generateKey({ name: 'X25519' }, true, ['deriveBits']).then(() => true, () => false))
      r.ed25519 = await p.evaluate(() => crypto.subtle.generateKey({ name: 'Ed25519' }, true, ['sign', 'verify']).then(() => true, () => false))
    }
    out[engine][label] = r
  }
  await b.close()
}
srv.close(); console.log(JSON.stringify({ lan_ip_used: lan, ...out }, null, 2))
