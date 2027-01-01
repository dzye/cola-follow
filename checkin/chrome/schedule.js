// The browser clock and the paired receiver both use Beijing calendar days.
const labels = Object.freeze({colapt:'COLAPT',ptsbao:'烧包',novahd:'NovaHD',lemonhd:'LemonHD',
  lunacd:'LunaCD',retrotoon:'RetroToon',digitalcore:'DigitalCore',bitporn:'BitPorn',
  btschool:'BTSCHOOL',carpt:'CarPT',c411:'C411（每日访问）'})
const sites = Object.keys(labels)
function chinaTime(now=Date.now()) {
  const iso = new Date(now+8*3600000).toISOString()
  return {day:iso.slice(0,10), time:iso.slice(11,16)}
}
function period(site, day) {
  if (site!=='colapt') return day
  const stamp = Date.parse(day+'T00:00:00Z')
  return new Date(stamp - ((new Date(stamp).getUTCDay()+6)%7)*86400000).toISOString().slice(0,10)
}
function schedule(value={}) {
  if (!value || typeof value!=='object' || Array.isArray(value) || Object.keys(value).some(k=>!sites.includes(k))) throw Error('site')
  return Object.fromEntries(sites.map((site,i)=>{
    const row = Object.hasOwn(value,site) ? value[site] : {enabled:false,time:'09:'+String(i*5).padStart(2,'0')}
    if (!row || typeof row.enabled!=='boolean' || typeof row.time!=='string' ||
        !/^([01]\d|2[0-3]):[0-5]\d$/.test(row.time)) throw Error('time')
    return [site,{enabled:row.enabled,time:row.time}]
  }))
}
function due(plan, history, clock) {
  return sites.filter(site=>plan[site].enabled && plan[site].time<=clock.time && (history[site]?.day!==clock.day || history[site].audit===true))
}
// A missing receipt is never permission to repeat a submission.
function recoveryMode(row,day) {
  if (!row || row.day!==day) return null
  if (['pending','uncertain','locked','error'].includes(row.status)) return 'verify'
  if (['unknown','login','challenge'].includes(row.status)) return 'retry'
  return null
}
if (typeof module!=='undefined') module.exports={schedule,chinaTime,due,period,recoveryMode}
