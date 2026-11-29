// Spike 05 (browser side): js-libp2p running INSIDE Chromium tries to reach the
// py-libp2p node over each candidate browser transport. Bundled with esbuild
// into bundle.js; driven by run_browser.mjs (Playwright).
import { createLibp2p } from 'libp2p'
import { webRTCDirect } from '@libp2p/webrtc'
import { webTransport } from '@libp2p/webtransport'
import { webSockets } from '@libp2p/websockets'
import { circuitRelayTransport } from '@libp2p/circuit-relay-v2'
import { noise } from '@chainsafe/libp2p-noise'
import { yamux } from '@chainsafe/libp2p-yamux'
import { identify } from '@libp2p/identify'
import { ping } from '@libp2p/ping'
import { multiaddr } from '@multiformats/multiaddr'

const ECHO = '/onda-spike/echo/1.0.0'

async function withTimeout (p, ms, what) {
  let t
  const timeout = new Promise((_, rej) => { t = setTimeout(() => rej(new Error(`timeout: ${what} after ${ms}ms`)), ms) })
  try { return await Promise.race([p, timeout]) } finally { clearTimeout(t) }
}

window.runDial = async (ma) => {
  const out = { ma, secureContext: window.isSecureContext, steps: [] }
  const node = await createLibp2p({
    transports: [webRTCDirect(), webTransport(), webSockets(), circuitRelayTransport()],
    connectionEncrypters: [noise()],
    streamMuxers: [yamux()],
    connectionGater: { denyDialMultiaddr: () => false }, // allow 127.0.0.1 for the spike
    services: { identify: identify(), ping: ping() }
  })
  try {
    const t0 = performance.now()
    const conn = await withTimeout(node.dial(multiaddr(ma)), 20000, 'dial')
    out.steps.push({ step: 'dial', ok: true, ms: Math.round(performance.now() - t0), remote: conn.remoteAddr.toString(), limited: !!conn.limits })

    try {
      const rtt = await withTimeout(node.services.ping.ping(multiaddr(ma)), 10000, 'ping')
      out.steps.push({ step: 'ping', ok: true, rtt_ms: rtt })
    } catch (e) { out.steps.push({ step: 'ping', ok: false, err: String(e) }) }

    try {
      const stream = await withTimeout(conn.newStream(ECHO, { runOnLimitedConnection: true }), 10000, 'newStream')
      const msg = new TextEncoder().encode('ciao dal browser')
      const rtts = []
      const it = stream[Symbol.asyncIterator]()
      for (let i = 0; i < 10; i++) {
        const t1 = performance.now()
        stream.send(msg)
        let got = 0
        while (got < msg.length) {
          const { value } = await withTimeout(it.next(), 5000, 'echo read')
          got += value.byteLength
        }
        rtts.push(performance.now() - t1)
      }
      rtts.sort((a, b) => a - b)
      out.steps.push({ step: 'echo', ok: true, rtt_ms_median: +rtts[5].toFixed(2) })
      await stream.close()
    } catch (e) { out.steps.push({ step: 'echo', ok: false, err: String(e) }) }
  } catch (e) {
    out.steps.push({ step: 'dial', ok: false, err: String(e) })
  } finally {
    await node.stop()
  }
  out.ok = out.steps.length > 0 && out.steps.every(s => s.ok)
  return out
}
window.bundleReady = true
