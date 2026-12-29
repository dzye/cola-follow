import './icons/register.js'
import './vendor/webawesome/components/button/button.js'
import './vendor/webawesome/components/checkbox/checkbox.js'
import './vendor/webawesome/components/input/input.js'
const words={claimed:'已领取，跳过',confirmed:'本次领取成功',challenge:'需要手动验证',login:'需要登录',
  unknown:'状态不明，未领取',uncertain:'结果待核对，不重试',locked:'本期已有记录，跳过',
  pending:'已锁定，等待核对',available:'可领取，未操作',error:'未同步，请核对站点',visit:'已访问'}
const get=id=>document.getElementById(id)
const fields={}
let dirty=false, timer
function edit() {
  dirty=true
  get('save').disabled=false
  get('manual').disabled=true
  get('phase').textContent='计划尚未保存。已过设定时间的站点将在保存后本日内检查。'
}
function build(plan) {
  for (const k of sites) {
    const row=document.createElement('li')
    const enabled=document.createElement('wa-checkbox')
    enabled.textContent=labels[k]
    enabled.checked=plan[k].enabled
    enabled.addEventListener('change',edit)
    const time=document.createElement('wa-input')
    time.type='time'
    time.setAttribute('aria-label',labels[k]+' 签到时间')
    time.value=plan[k].time
    time.addEventListener('input',edit)
    const detail=document.createElement('span')
    const hint=document.createElement('small')
    hint.textContent={colapt:'每日登录 · 每周签到',digitalcore:'连续登录',retrotoon:'每日礼物',bitporn:'免费 BON'}[k] || '每日签到'
    row.append(enabled,hint,time,detail)
    fields[k]={row,enabled,time,detail}
    get('results').append(row)
  }
}
function present(k,rec) {
  if (!rec) return '尚未核对'
  const clock=chinaTime(rec.checked*1000)
  const when=(clock.day===chinaTime().day?'今天':clock.day)+' '+clock.time
  let text=words[rec.status] || '待核对'
  if (rec.status==='visit') text='连续登录第 '+rec.streak+' 天'
  if (['claimed','confirmed'].includes(rec.status)) {
    if (rec.amount) text+=' · +'+rec.amount+({bitporn:' BON',colapt:' 可乐',retrotoon:' 积分'}[k]||' 魔力')
    if (rec.daily) text+=' · 登录 +'+rec.daily
  }
  return when+' · '+text
}
async function update(request='status') {
  clearTimeout(timer)
  try {
    const state=await chrome.runtime.sendMessage(request)
    if (!state || state.error) throw Error()
    if (!fields.colapt) build(state.plan)
    if (request.op==='save') dirty=false
    const busy=state.running
    for (const k of sites) {
      const {row,detail}=fields[k]
      const rec=state.history[k]
      row.dataset.result=busy && state.current===k?'wait':!rec?'none':
        ['confirmed','claimed','visit'].includes(rec.status)?'good':'warn'
      detail.textContent=row.dataset.result==='wait'?'正在核对…':present(k,rec)
    }
    get('audit').disabled=busy
    get('manual').disabled=dirty || busy || !Object.values(state.plan).some(p=>p.enabled)
    get('save').disabled=!dirty
    if (!dirty) get('phase').textContent=busy ? '正在核对'+(labels[state.current]||'飞牛连接')+'…' :
      request.op==='save'?'计划已保存。':state.phase==='offline'?'未连接配对的飞牛，请检查局域网和配对。':
      state.phase==='finished'?'本轮结束 · 已检查 '+Object.keys(state.observations).length+' 个站点':
      '已开启 '+Object.values(state.plan).filter(p=>p.enabled).length+' / '+sites.length+' 站'
    if (busy) timer=setTimeout(()=>update(),800)
  } catch {
    get('phase').textContent='无法同步计划，请重新打开扩展核对。'
  }
}
get('save').onclick=()=>{
  const plan={}
  for (const [k,{time,enabled}] of Object.entries(fields)) {
    if (!time.value) {
      time.focus()
      get('phase').textContent='请设置'+labels[k]+'的签到时间。'
      return
    }
    plan[k]={time:time.value,enabled:enabled.checked}
  }
  update({op:'save',plan})
}
for (const action of ['audit','manual']) get(action).onclick=()=>update(action)
update()
