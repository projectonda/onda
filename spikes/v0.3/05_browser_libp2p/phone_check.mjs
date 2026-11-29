// Drives spikes/v0.3/02_nat/phone.html in WebKit/Chromium: run + tamper buttons.
import * as pw from 'playwright'
const [url, engine = 'webkit'] = process.argv.slice(2)
const b = await pw[engine].launch(); const p = await b.newPage()
await p.goto(url)
const read = async () => JSON.parse(await p.textContent('#out'))
await p.click('#run'); await p.waitForFunction(() => document.querySelector('#out').textContent.includes('median_ms') || document.querySelector('#out').textContent.includes('error'), null, { timeout: 30000 })
const run = await read()
await p.click('#tamper'); await p.waitForFunction(() => document.querySelector('#out').textContent.includes('tampered'), null, { timeout: 30000 })
console.log(JSON.stringify({ engine, version: b.version(), run, tamper: await read() }))
await b.close()
