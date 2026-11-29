// Spike 05 driver: starts py_server.py in each mode, opens headless Chromium on
// a page served from http://localhost (a secure context, like the relay's
// HTTPS page would be), and runs window.runDial(<multiaddr>) inside it.
//
// Run: cd spikes/v0.3/05_browser_libp2p && npm i && npx playwright install chromium \
//      && npm run build && node run_browser.mjs [webrtc webtransport wsrelay]
import { spawn } from 'node:child_process'
import { createServer } from 'node:http'
import { readFileSync, statSync } from 'node:fs'
import { gzipSync } from 'node:zlib'
import * as pw from 'playwright'

const PY = process.env.SPIKE_PY ?? '../.venv081/bin/python'
const modes = process.argv.slice(2).length ? process.argv.slice(2) : ['webrtc', 'webtransport', 'wsrelay']

const bundle = readFileSync('bundle.js')
const http = createServer((req, res) => {
  if (req.url === '/bundle.js') { res.setHeader('content-type', 'text/javascript'); return res.end(bundle) }
  res.setHeader('content-type', 'text/html'); res.end('<!doctype html><script src="/bundle.js"></script>')
}).listen(18181)

function startPy (mode) {
  return new Promise((resolve, reject) => {
    const p = spawn(PY, ['py_server.py', mode], { stdio: ['ignore', 'pipe', 'pipe'] })
    let buf = ''
    const t = setTimeout(() => reject(new Error(`py ${mode} not ready`)), 30000)
    p.stdout.on('data', d => {
      buf += d
      const m = buf.match(/READY (.*)\n/)
      if (m) { clearTimeout(t); resolve({ p, info: JSON.parse(m[1]) }) }
    })
    p.stderr.on('data', d => { if (process.env.PYLOG) process.stderr.write(`[py ${mode}] ${d}`) })
  })
}

const engine = process.env.BROWSER ?? 'chromium'
const browser = await pw[engine].launch()
const results = {
  bundle_bytes: statSync('bundle.js').size,
  bundle_gzip_bytes: gzipSync(bundle).length,
  engine, version: browser.version()
}
for (const mode of modes) {
  let py
  try {
    py = await startPy(mode)
    const page = await browser.newPage()
    await page.goto('http://localhost:18181/')
    await page.waitForFunction(() => window.bundleReady === true)
    results[mode] = await page.evaluate(ma => window.runDial(ma), py.info.dial)
    await page.close()
  } catch (e) {
    results[mode] = { ok: false, err: String(e) }
  } finally {
    py?.p.kill('SIGKILL')
  }
}
await browser.close()
http.close()
console.log(JSON.stringify(results, null, 2))
for (const m of modes) console.log(`RESULT ${m}: ${results[m]?.ok ? 'PASS' : 'FAIL'}`)
