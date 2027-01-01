const { test } = require('node:test')
const assert = require('node:assert/strict')
const homes = require('../chrome/stations.json')
const { host_permissions: permissions } = require('../chrome/manifest.json')
const fs = require('node:fs')
const vm = require('node:vm')

const source = fs.readFileSync(require.resolve('../chrome/worker.js'), 'utf8')
const worker = source.slice(source.indexOf('const allowed='), source.indexOf('let busy=false'))

test('CarPT and BTSCHOOL cookies may be non-Secure or on the parent domain, but sites stay HTTPS',async()=>{
  const expected = ['http://carpt.net/*','http://pt.btschool.club/*','http://btschool.club/*']
  assert.deepEqual(permissions.filter(p=>p.startsWith('http:')).sort(),expected.sort())
  for(const [site,domain,secure] of [
    ['carpt','.carpt.net',false],['btschool','pt.btschool.club',false],
    ['btschool','.btschool.club',false],['btschool','.btschool.club',true]
  ]) {
    const scope=(secure?'https://':'http://')+domain.replace(/^\./,'')+'/*'
    assert.ok(permissions.includes(scope))
    const sample={domain,secure,path:'/',value:'fixture',httpOnly:true}
    const getAll=async({url})=>{
      assert.equal(url,homes[site])
      assert.equal(new URL(url).protocol,'https:')
      return [{...sample,name:'c_secure_uid'}, {...sample,name:'c_secure_pass'},
        {...sample,name:'analytics'}, {...sample,name:'uid',domain:'other.example'},
        {...sample,name:'session',partitionKey:{topLevelSite:'https://other.example'}}]
    }
    const exchange=async(_,msg)=>{
      assert.equal(msg.site,site)
      assert.equal(msg.op,'session')
      assert.deepEqual(Array.from(msg.items,x=>x.name),['c_secure_uid','c_secure_pass'])
      return {ok:true}
    }
    const syncSite=vm.runInNewContext(worker+';syncSite',{chrome:{cookies:{getAll}},exchange,URL,sites:Object.keys(homes)})
    assert.equal(await syncSite({},site,homes[site]),'ok')
    await assert.rejects(syncSite({},site,homes[site].replace('https:', 'http:')),/site/)
  }
})
