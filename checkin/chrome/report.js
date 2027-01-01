import './icons/register.js'
import './vendor/webawesome/components/button/button.js'
import './vendor/webawesome/components/checkbox/checkbox.js'
import './vendor/webawesome/components/input/input.js'
const get=id=>document.getElementById(id)
const words={claimed:'已领取',confirmed:'领取成功',visit:'已确认当日访问',login:'需要重新登录',challenge:'需要验证',
  unclear:'图片不清，未提交',unknown:'状态不明',uncertain:'待核对，不再提交',pending:'已锁定',locked:'已跳过',error:'检查异常',available:'待签到'}
const fields={}
function edit() {
  get('save').disabled=false
  get('sync').disabled=get('refresh').disabled=true
  get('phase').textContent='尚未保存。已过计划时间且今天没有记录的站点会在飞牛上执行。'
}
function render(state) {
  for (const site of sites) {
    if (!fields[site]) {
      const row=document.createElement('li')
      const enabled=document.createElement('wa-checkbox')
      enabled.textContent=labels[site]
      enabled.addEventListener('change',edit)
      const time=document.createElement('wa-input')
      time.type='time'
      time.setAttribute('aria-label',labels[site]+' 签到时间')
      time.addEventListener('input',edit)
      const status=document.createElement('small')
      const result=document.createElement('span')
      row.append(enabled,status,time,result)
      get('results').append(row)
      fields[site]={row,enabled,time,status,result}
    }
    const {row,enabled,time,status,result}=fields[site]
    enabled.checked=state.plan[site].enabled
    time.value=state.plan[site].time
    const synced=state.synced[site], audit=state.checks[site], entry=state.history[site]
    const failed=state.failed.includes(site)
    const checked=audit && audit.checked>=synced
    const errors={empty:'未读到会话，请检查站点权限和登录状态',unmatched:'未匹配登录会话',conflict:'登录会话有冲突',error:'未能同步'}
    status.textContent=failed?errors[state.reasons[site]]:!synced?'未同步':checked && ['login','error','unknown','challenge','unclear'].includes(audit.status)?
      words[audit.status]:'已同步 '+chinaTime(synced*1000).time
    const clock=entry && chinaTime(entry.checked*1000)
    const unit={colapt:' 可乐',bitporn:' BON',retrotoon:' 积分'}[site]||' 魔力'
    row.dataset.result=failed?'warn':!entry?'none':['confirmed','claimed','visit'].includes(entry.status)?'good':'warn'
    result.textContent=entry ? (clock.day===chinaTime().day?'今天':clock.day)+' '+clock.time+' · '+(words[entry.status]||'待核对')+
      (entry.amount?' +'+entry.amount+unit:'')+(entry.daily?' · 登录 +'+entry.daily:'')+(entry.streak?' · '+entry.streak+' 天':''):'暂无记录'
  }
}
async function update(op='status') {
  const msg={op}
  if (op==='save') {
    msg.plan={}
    for (const [site,{enabled,time}] of Object.entries(fields)) {
      if (!time.value) { time.focus();return }
      msg.plan[site]={enabled:enabled.checked,time:time.value}
    }
  }
  get('phase').textContent='正在连接飞牛…'
  get('save').disabled=get('sync').disabled=get('refresh').disabled=true
  for (const f of Object.values(fields)) f.enabled.disabled=f.time.disabled=true
  try {
    const state=await chrome.runtime.sendMessage(msg)
    if (!state || state.error) throw Error()
    render(state)
    get('sync').disabled=!state.linked
    get('phase').textContent=!state.linked?'请核对原计划并保存到飞牛。本机签到已停止。':
      '飞牛定时 · 已开启 '+sites.filter(s=>state.plan[s].enabled).length+' / '+sites.length+' 站'+
      (state.failed.length?' · 未同步 '+state.failed.map(s=>labels[s]).join('、'):'')
  } catch {
    get('phase').textContent='无法核实飞牛状态，请检查配对和网络后刷新。'
  } finally {
    get('refresh').disabled=false
    get('save').disabled=!fields.colapt
    for (const f of Object.values(fields)) f.enabled.disabled=f.time.disabled=false
  }
}
get('save').onclick=()=>update('save')
get('sync').onclick=()=>update('sync')
get('refresh').onclick=()=>update()
update()
