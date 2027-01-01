const {test} = require('node:test')
const assert = require('node:assert/strict')
const {schedule,chinaTime,due,period,recoveryMode} = require('../chrome/schedule.js')

test('recovery is scoped to today, and any ambiguous attempt is read-only',()=>{
  const day='2026-12-30'
  assert.equal(recoveryMode(undefined,day),null)
  assert.equal(recoveryMode({day:'2026-12-29',status:'unknown'},day),null)
  for (const status of ['confirmed','claimed','visit','available','untrusted'])
    assert.equal(recoveryMode({day,status},day),null)
  for (const status of ['pending','uncertain','locked','error'])
    assert.equal(recoveryMode({day,status},day),'verify')
  for (const status of ['unknown','challenge','login'])
    assert.equal(recoveryMode({day,status},day),'retry')
})

test('independent site clocks, no default visits and no replay after restart',()=>{
  const plan=schedule()
  const clock=chinaTime(Date.parse('2026-12-29T01:04:00Z'))
  assert.deepEqual(clock,{day:'2026-12-29',time:'09:04'})
  assert.deepEqual(Object.keys(plan),Object.keys(require('../chrome/stations.json')))
  assert.equal(plan.btschool.time,'09:40')
  assert.equal(plan.carpt.time,'09:45')
  assert.deepEqual(due(plan,{},clock),[])
  plan.ptsbao.enabled=plan.novahd.enabled=true
  plan.ptsbao.time='09:04'
  assert.deepEqual(due(plan,{},clock),['ptsbao'])
  const history={ptsbao:{day:clock.day,status:'confirmed'}}
  assert.deepEqual(due(schedule(plan),history,clock),[])
  assert.deepEqual(due(plan,history,{...clock,time:'09:10'}),['novahd'])
  assert.deepEqual(due(plan,history,{...clock,time:'23:59'}),['novahd'])
  assert.deepEqual(due(plan,history,{day:'2026-12-30',time:'13:30'}),['ptsbao','novahd'])
  assert.equal(chinaTime(Date.parse('2026-12-29T16:00:00Z')).day,'2026-12-30')
})
test('weekly COLAPT guard spans year boundary, daily sites reset at midnight',()=>{
  assert.equal(period('colapt','2027-01-03'),'2026-12-28')
  assert.equal(period('colapt','2027-01-04'),'2027-01-04')
  assert.equal(period('ptsbao','2027-01-03'),'2027-01-03')
})
test('reject unknown sites, non-booleans and invalid clocks',()=>{
  for (const time of ['24:00','09:60','7:10',null,'09:01:20','09:00 '])
    assert.throws(()=>schedule({novahd:{enabled:true,time}}))
  assert.throws(()=>schedule({untrusted:{enabled:true,time:'10:30'}}))
  assert.throws(()=>schedule({lemonhd:{enabled:'true',time:'10:30'}}))
})
