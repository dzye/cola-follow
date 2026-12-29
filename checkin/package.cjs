// Build a private unpacked extension. Only client.pub is sent to the NAS.
const fs = require('node:fs')
const path = require('node:path')
const { createECDH, hkdfSync } = require('node:crypto')
const { isIPv4 } = require('node:net')
const assert = require('node:assert/strict')
const [op, location, peer, endpoint] = process.argv.slice(2)
process.umask(0o077)
const dir = path.resolve(location)
const key = createECDH('prime256v1')
const keyFile = path.join(dir,'browser.key')
const out = path.join(dir, 'Cola-Checkin')
if (op === 'init') {
  fs.mkdirSync(dir, {recursive:true, mode:0o700})
  key.generateKeys()
  fs.writeFileSync(keyFile, key.getPrivateKey(), {flag:'wx',mode:0o600})
  fs.writeFileSync(path.join(dir,'client.pub'),key.getPublicKey('hex','compressed'),{flag:'wx'})
} else if (op === 'build') {
  const url = new URL(endpoint)
  assert(isIPv4(url.hostname) && /^(192\.168\.|10\.|172\.(1[6-9]|2\d|3[01])\.|127\.)/.test(url.hostname))
  assert(endpoint === url.origin && url.protocol === 'http:' && url.port)
  assert(/^(02|03)[a-f0-9]{64}$/.test(peer))
  key.setPrivateKey(fs.readFileSync(keyFile))
  const shared = key.computeSecret(Buffer.from(peer,'hex'))
  const keys = Buffer.from(hkdfSync('sha256', shared, Buffer.alloc(32), 'cola-attendance-v1', 64))
  const cfg = {endpoint, inbound:keys.subarray(0,32).toString('base64'), outbound:keys.subarray(32).toString('base64')}
  const src = path.join(__dirname,'chrome')
  const manifest = JSON.parse(fs.readFileSync(path.join(src, 'manifest.json')))
  manifest.host_permissions.push('http://' + url.hostname + '/*')
  fs.mkdirSync(out,{recursive:true,mode:0o700})
  require('./assets.cjs')(out)
  const origin = process.argv[6] || 'http://' + url.hostname + ':8787'
  const app = new URL(origin)
  assert(app.origin === origin && app.hostname===url.hostname && ['http:', 'https:'].includes(app.protocol))
  manifest.content_scripts = [{matches:[app.protocol+'//'+app.hostname+'/*'],js:['launcher.js']}]
  fs.writeFileSync(path.join(out,'launcher.js'), 'const colaOrigin='+JSON.stringify(origin)+';\n'+fs.readFileSync(path.join(src,'launcher.js'),'utf8'))
  for (const file of ['schedule.js','sites.js', 'weekly.js', 'worker.js','transport.js','report.html','report.js','report.css']) {
    fs.copyFileSync(path.join(src, file),path.join(out,file))
  }
  fs.writeFileSync(path.join(out,'pair.json'),JSON.stringify(cfg),{mode:0o600})
  fs.writeFileSync(path.join(out,'manifest.json'),JSON.stringify(manifest,null,2))
  console.log(out)
} else throw new Error('Use init or build')
