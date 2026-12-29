// Read-only health and attendance check. No cookie, browser profile or site API access.
const path = require('node:path')
const fs = require('node:fs')
const {exchange} = require('./chrome/transport.js')
const dir = path.resolve(process.argv[2] || 'data/paired-checkin/Cola-Checkin')
const config = JSON.parse(fs.readFileSync(path.join(dir,'pair.json')))
exchange(config, {op:'summary'}).then(({day,sites})=>{
  console.log('飞牛签到记录',day)
  for (const [id,r] of Object.entries(sites)) {
    const checked = new Date(r.checked*1000).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false})
    const fields = [id,checked,r.status]
    if ('amount' in r) fields.push('奖励 '+r.amount)
    if ('daily' in r) fields.push('每日 '+r.daily)
    if ('streak' in r) fields.push('连续 '+r.streak+' 天')
    console.log(fields.join('  '))
  }
  if (!Object.keys(sites).length) console.log('没有签到记录')
}).catch(()=>{console.error('未能查询飞牛，请检查配对文件、局域网连接和两端时间。'); process.exitCode=1})
