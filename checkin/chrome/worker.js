// The desktop has no scripting permission, no website navigation and no claim operation.
importScripts('schedule.js','transport.js')
const local=chrome.storage.local
local.setAccessLevel({accessLevel:'TRUSTED_CONTEXTS'})
const load=name=>fetch(chrome.runtime.getURL(name)).then(r=>r.json())
const syncAlarm='cola-login-sync'
const allowed=/^(?:c_secure_(?:uid|pass|ssl|tracker_ssl|login|lang|access|ip|tracker)|PHPSESSID|uid|pass|lang|session|sessionid|session_id|auth_session|auth_token|access_token|refresh_token|remember_web_[a-z0-9]+|XSRF-TOKEN|[a-z0-9_-]+_session|(?:__Secure-)?(?:authjs|next-auth)\.session-token(?:\.\d+)?)$/i

async function syncSite(cfg,site,home) {
  const origin=new URL(home)
  if (origin.protocol!=='https:' || !sites.includes(site)) throw Error('site')
  // Match the request path actually used for these API calls. COLAPT may
  // scope the login session to /api/v1, outside the HTML page's cookie path.
  const scope={colapt:'/api/v1/me/cola',bitporn:'/api/daily',digitalcore:'/api/v1/status'}[site]
  const url=scope?new URL(scope,origin).href:home
  const rows=await chrome.cookies.getAll({url})
  const loginCookie=c=>allowed.test(c.name) ||
    (site==='c411' && c.httpOnly && /^(?:__Host-|__Secure-)?(?:c411[._-])?(?:auth|token|session|sid|session_token|auth_token|authToken|remember_me(?:_web)?|remember_web|adonis-session|connect[.]sid|jwt)$/i.test(c.name)) || (site==='colapt' && c.httpOnly && c.secure &&
    /^(?:__Host-|__Secure-)?(?:(?:colapt|cola|better-auth|web|pt)[._-])?(?:auth|session|sid|login|token|access|refresh|session_token|auth_token|access_token|refresh_token|jwt)(?:[._-](?:id|key|session|v?[0-9]+))?$/i.test(c.name))
  const relevant=rows.filter(c=>!c.partitionKey && c.value &&
    (origin.hostname===c.domain || c.domain==='.'+origin.hostname ||
     c.domain.startsWith('.') && origin.hostname.endsWith(c.domain)))
  const items=relevant.filter(c=>loginCookie(c) && (c.path==='/' ||
    scope && /^\/api(?:\/v1)?\/?$/.test(c.path))).map(c=>({name:c.name,value:c.value,httpOnly:c.httpOnly,
      expires:c.expirationDate?Math.floor(c.expirationDate):-1}))
  if (!items.some(c=>!/^(?:lang|c_secure_(?:ssl|tracker_ssl|lang)|XSRF-TOKEN)$/i.test(c.name)))
    return relevant.length?'unmatched':'empty'
  if (new Set(items.map(c=>c.name)).size!==items.length) return 'conflict'
  return (await exchange(cfg,{op:'session',site,items})).ok===true ? 'ok':'error'
}
let busy=false
async function handle(msg) {
  if (busy) throw Error('busy')
  busy=true
  try {
    const cfg=await load('pair.json')
    let info=await exchange(cfg,{op:'dashboard'})
    const saved=await local.get(['plan','linked'])
    let plan=schedule(Object.keys(info.plan).length?info.plan:saved.plan)
    const failed=[], reasons={}
    if (msg.op==='save') {
      if (Object.keys(msg.plan).length!==sites.length) throw Error('plan')
      plan=schedule(msg.plan)
      await exchange(cfg,{op:'plan',plan})
      for (const site of sites) if (!plan[site].enabled && info.synced[site]) await exchange(cfg,{op:'forget',site})
      await local.set({plan,linked:true})
      await arm()
    }
    if (msg.op==='save' || (msg.op==='sync' && saved.linked)) {
      const homes=await load('stations.json')
      for (const site of sites) if (plan[site].enabled) {
        try { reasons[site]=await syncSite(cfg,site,homes[site]) }
        catch { reasons[site]='error' }
        if (reasons[site]!=='ok') failed.push(site)
      }
      info=await exchange(cfg,{op:'dashboard'})
      await chrome.action.setBadgeText({text:failed.length?'!':''})
    }
    const result=await exchange(cfg,{op:'summary'})
    return {plan,linked:saved.linked||msg.op==='save',failed,reasons,synced:info.synced,checks:info.checks,history:result.sites}
  } finally { busy=false }
}
async function arm() {
  await chrome.alarms.clear('cola-daily')
  if ((await local.get('linked')).linked && !await chrome.alarms.get(syncAlarm))
    await chrome.alarms.create(syncAlarm,{periodInMinutes:360})
}
chrome.runtime.onInstalled.addListener(arm)
chrome.runtime.onStartup.addListener(arm)
chrome.action.onClicked.addListener(()=>chrome.runtime.openOptionsPage())
chrome.alarms.onAlarm.addListener(a=>{
  if (a.name===syncAlarm) handle({op:'sync'}).catch(()=>chrome.action.setBadgeText({text:'!'}))
})
chrome.runtime.onMessage.addListener((msg,sender,reply)=>{
  if (sender.id!==chrome.runtime.id) return
  if (msg==='open-settings' && sender.tab && sender.frameId===0) { chrome.runtime.openOptionsPage();return }
  if (sender.url!==chrome.runtime.getURL('report.html') || !['status','save','sync'].includes(msg?.op)) return
  handle(msg).then(reply,()=>reply({error:true}))
  return true
})
