// Only this local, fixed catalogue can open tabs. The receiver never provides addresses or scripts.
importScripts('schedule.js', 'transport.js', 'weekly.js', 'sites.js')
const pages = Object.freeze({
  ptsbao:'https://ptsbao.club/',
  novahd:'https://pt.novahd.top/',
  retrotoon:'https://retrotoon.world/index.php',
  bitporn:'https://bitporn.eu/',
  digitalcore:'https://digitalcore.club/',
  lunacd:'https://www.lunacd.cc/index.php',
  lemonhd:'https://lemonhd.net/index.php',
  colapt:'https://www.colapt.com/account/cola'
})
const calendar = 'https://retrotoon.world/attendance.php'
const pause = ms => new Promise(resolve => setTimeout(resolve, ms))
let running = false
let phase = 'ready'
let current = ''
let observations = {}
let failed = []
const missing = {status:'unknown'}
const pair = () => fetch(chrome.runtime.getURL('pair.json')).then(r=>r.json())

function sanitize(state) {
  if (!state || !['login','challenge','unknown','available','claimed','visit','view'].includes(state.status)) return missing
  const clean = {status:state.status}
  for (const key of ['amount','balance','daily','weeklyAt','streak']) {
    if (Number.isSafeInteger(state[key]) && state[key]>=0) clean[key]=state[key]
  }
  return clean
}

async function inspect(tabId,site,act=false,documentId) {
  const tab = await chrome.tabs.get(tabId)
  if (tab.active || tab.pendingUrl || tab.status !== 'complete' || !tab.url ||
      new URL(tab.url).origin !== new URL(pages[site]).origin) return null
  const func = ['colapt','retrotoon'].includes(site) ? inspectTwo : inspectFour
  const target = documentId ? {tabId,documentIds:[documentId]} : {tabId}
  const [frame] = await chrome.scripting.executeScript({target,func,args:[site,act],world:'ISOLATED'})
  if (!frame || frame.frameId!==0 || !frame.documentId) return null
  return {state:sanitize(frame.result), doc:frame.documentId, url:tab.url}
}

async function read(tabId, site, url) {
  if (url) {
    if ((await chrome.tabs.get(tabId)).active) return {state:missing}
    await chrome.tabs.update(tabId,{url})
  }
  const until = Date.now()+22000
  let recent = null
  let first = 0
  while (Date.now()<until) {
    await pause(450)
    let item
    try { item=await inspect(tabId,site) } catch { continue }
    if (!item) continue
    if (url && item.url!==url && !['login','challenge'].includes(item.state.status)) continue
    if (!first) first = Date.now()
    recent=item
    if (item.state.status !== 'unknown' && (item.state.status!=='login' || Date.now()-first>1200)) return item
    if (Date.now()-first>6000) break
  }
  return recent || {state:missing}
}

async function observe(tabId,site,refresh) {
  let entry=await read(tabId,site,refresh ? pages[site] : null)
  if (site==='retrotoon' && ['view','available'].includes(entry.state.status)) {
    const previous = entry.state
    entry=await read(tabId,site,calendar)
    if (entry.state.status==='available' && (previous.status!=='available' ||
        previous.balance!==entry.state.balance)) return {state:missing}
  }
  return entry.state.status==='view' ? {state:missing} : entry
}

async function submitOnce(tabId,site,entry) {
  const again=await inspect(tabId,site,false,entry.doc)
  if (!again || again.url!==entry.url || JSON.stringify(again.state)!==JSON.stringify(entry.state)) return missing
  // A navigation may destroy the document after the one click. Never retry a click.
  try { await inspect(tabId,site,true,entry.doc) } catch {}
  await pause(2300)
  let receipt
  if (site==='retrotoon') {
    const landed=await read(tabId,site)
    if (landed.state.status==='claimed') receipt=landed.state.amount
  }
  const refreshed=(await observe(tabId,site,true)).state
  if (receipt && refreshed.status==='claimed') refreshed.amount=receipt
  return refreshed
}

const alarmName='cola-daily'
const storage=chrome.storage.local
storage.setAccessLevel({accessLevel:'TRUSTED_CONTEXTS'})
const readPlan=async()=>schedule((await storage.get('plan')).plan)
const historyRows=async()=> (await storage.get('history')).history || {}
async function record(site,state,day,audit=false) {
  const history=await historyRows()
  const row={day,status:state.status,checked:Math.floor(Date.now()/1000)}
  for (const key of ['amount','daily','streak']) if (Number.isSafeInteger(state[key])) row[key]=state[key]
  if (audit && !['claimed','visit','locked'].includes(row.status) && history[site]?.ran!==day) {
    row.audit=true
  } else row.ran=day
  history[site]=row
  await storage.set({history})
  observations[site]=row
}
async function stillEnabled(site,day,mode) {
  const rule=(await readPlan())[site], clock=chinaTime()
  return clock.day===day && rule.enabled && (mode==='manual' || rule.time<=clock.time)
}
async function visit(config,summary,site,mode) {
  const day=summary.day
  const tab=await chrome.tabs.create({active:false,url:pages[site]})
  const id=tab.id
  try {
    const entry=await observe(id,site,false)
    const state=entry.state
    const key='lock:'+site, stamp=period(site,day)
    const locked=(await storage.get(key))[key]===stamp
    const offer=state.status==='available' && site!=='digitalcore' && !!entry.doc
    const allowed=offer && !locked && mode!=='audit' && await stillEnabled(site,day,mode)
    // The six-site receiver cannot grant tickets for the two new Nexus sites.
    // In that case use the paired browser's persistent guard only for these two.
    const local=['ptsbao','novahd'].includes(site) && !summary.supports?.includes(site)
    if (state.status==='claimed') await storage.set({[key]:stamp})
    if (mode==='audit') return await record(site,{...state,status:offer && locked?'locked':state.status},day,true)
    const decision=local ? {action:allowed?'claim':'skip',status:state.status} :
      await exchange(config,{op:'check',site,state,run:allowed})
    if (!allowed || decision.action!=='claim' || (!local && !/^[a-f0-9]{32}$/.test(decision.ticket))) {
      const status=offer && locked?'locked':decision.status
      return await record(site,{...state,status},day)
    }
    // Commit before any click. A suspended worker, missing reply or stale
    // page cannot give this profile another chance to submit in this period.
    await storage.set({[key]:stamp})
    await record(site,{status:'pending'},day)
    let after=missing
    if (await stillEnabled(site,day,mode)) {
      try { after=await submitOnce(id,site,entry) } catch {}
    }
    const result=local ? {status:after.status==='claimed' && after.amount>0?'confirmed':'uncertain'} :
      await exchange(config,{op:'finish',site,ticket:decision.ticket,state:after})
    await record(site,{...after,status:result.status},day)
  } finally {
    const last=await chrome.tabs.get(id).catch(()=>null)
    if (last && !last.active && (!last.url || new URL(last.url).origin===new URL(pages[site]).origin)) {
      await chrome.tabs.remove(id).catch(()=>{})
    }
  }
}

async function run(mode) {
  if (running || !['audit','manual','auto'].includes(mode)) return
  running=true
  try {
    const plan=await readPlan(), previous=await historyRows(), clock=chinaTime()
    const selected=mode==='auto'?due(plan,previous,clock):sites.filter(k=>mode==='audit'||plan[k].enabled)
    if (!selected.length) return
    phase='connecting'
    observations={}
    failed=[]
    const config=mode==='audit'?null:await pair()
    await chrome.action.setBadgeText({text:'…'})
    const summary=mode==='audit'?{day:clock.day}:await exchange(config,{op:'summary'})
    if (summary.day!==clock.day) throw Error('clock')
    phase='running'
    for (const site of selected) {
      if (chinaTime().day!==clock.day) break
      if (mode!=='audit' && !await stillEnabled(site,clock.day,mode)) continue
      current=site
      try { await visit(config,summary,site,mode) }
      catch {
        failed.push(site)
        await record(site,{status:'error'},clock.day,mode==='audit')
      }
    }
    phase='finished'
  } catch { phase='offline' }
  finally {
    current=''
    running=false
    if (phase!=='ready') {
      const bad=phase==='offline' || failed.length ||
        Object.values(observations).some(v=>!['confirmed','claimed','visit'].includes(v?.status))
      await chrome.action.setBadgeText({text:bad?'!':'✓'})
    }
  }
}

async function arm() {
  const active=Object.values(await readPlan()).some(rule=>rule.enabled)
  if (!active) return chrome.alarms.clear(alarmName)
  if (!await chrome.alarms.get(alarmName)) await chrome.alarms.create(alarmName,{periodInMinutes:1})
}
async function resume() {
  await arm()
  await run('auto')
}
chrome.runtime.onInstalled.addListener(resume)
chrome.runtime.onStartup.addListener(resume)
chrome.alarms.onAlarm.addListener(alarm=>{if (alarm.name===alarmName) run('auto')})
chrome.action.onClicked.addListener(()=>chrome.runtime.openOptionsPage())
chrome.runtime.onMessage.addListener((msg,sender,reply)=>{
  if (sender.id!==chrome.runtime.id) return
  if (msg==='open-settings' && sender.tab && sender.frameId===0) {
    chrome.runtime.openOptionsPage()
    return
  }
  if (sender.url!==chrome.runtime.getURL('report.html')) return
  async function handle() {
    if (msg?.op==='save') {
      if (Object.keys(msg.plan).length!==sites.length) throw Error('plan')
      await storage.set({plan:schedule(msg.plan)})
      await arm()
    } else if (msg==='manual'||msg==='audit') {
      if (running) throw Error('busy')
      run(msg)
    } else if (msg!=='status') throw Error('op')
    return {phase,running,current,observations,failed,history:await historyRows(),plan:await readPlan()}
  }
  handle().then(reply,()=>reply({error:true}))
  return true
})
