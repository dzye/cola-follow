// The browser never sends site credentials to the receiver. Bind every reply to its request.
async function exchange(config, message, send = fetch) {
  const encoder = new TextEncoder()
  const key = (s, use) => crypto.subtle.importKey('raw', Uint8Array.from(atob(s), x=>x.charCodeAt(0)),
    'AES-GCM', false, [use])
  const iv = crypto.getRandomValues(new Uint8Array(12))
  const plain = encoder.encode(JSON.stringify({...message, ts:Math.floor(Date.now()/1000)}))
  const sealed = await crypto.subtle.encrypt({name:'AES-GCM',iv,additionalData:encoder.encode('checkin')},
    await key(config.inbound,'encrypt'),plain)
  const body = new Uint8Array(iv.length + sealed.byteLength)
  body.set(iv)
  body.set(new Uint8Array(sealed), iv.length)
  const response = await send(config.endpoint + '/v1', {
    method:'POST', headers:{'Content-Type':'application/octet-stream'}, body,
    cache:'no-store',credentials:'omit',redirect:'error',signal:AbortSignal.timeout(8000)
  })
  if (!response.ok || !(Number(response.headers.get('Content-Length')) <= 4096)) throw Error('bridge')
  const data = new Uint8Array(await response.arrayBuffer())
  const result = await crypto.subtle.decrypt({name:'AES-GCM',iv:data.slice(0,12),additionalData:iv},
    await key(config.outbound,'decrypt'), data.slice(12))
  return JSON.parse(new TextDecoder().decode(result))
}
if (typeof module !== 'undefined') module.exports = {exchange}
