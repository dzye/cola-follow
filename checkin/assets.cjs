// Chrome extension pages cannot rely on the app's inline import map. Resolve its
// offline module paths at packaging time, keeping the original component files.
const fs=require('node:fs')
const path=require('node:path')
function assets(out) {
  const root=path.resolve(__dirname,'../app/static')
  const vendor='vendor/webawesome'
  const map=JSON.parse(fs.readFileSync(path.join(root,'index.html'),'utf8')
    .match(/<script type="importmap">([\s\S]*?)<\/script>/)[1]).imports
  const keys=Object.keys(map).sort((a,b)=>b.length-a.length)
  const seen=new Set()
  function copy(id) {
    if (seen.has(id)) return
    seen.add(id)
    const dir=path.dirname(id)
    if (!id.startsWith(vendor+'/') && id!=='icons/register.js') throw Error(id)
    const source=fs.readFileSync(path.join(root,id),'utf8')
    const code=source.replace(/(\b(?:from|import)\s*["'])([^"']+)(["'])/g,(_,start,name,end)=>{
      const key=keys.find(k=>k===name || k.endsWith('/') && name.startsWith(k))
      if (!key && !name.startsWith('.')) return _
      const target=key ? map[key].slice(1)+name.slice(key.length) : path.join(dir,name)
      copy(target)
      return start+'./'+path.relative(dir,target)+end
    })
    fs.mkdirSync(path.join(out,dir),{recursive:true})
    fs.writeFileSync(path.join(out,id), code)
  }
  for (const name of ['button','checkbox','input']) copy(vendor+'/components/'+name+'/'+name+'.js')
  copy('icons/register.js')
  for (const file of ['icons/check.svg','icons/xmark.svg',vendor+'/styles',vendor+'/LICENSE.md'])
    fs.cpSync(path.join(root,file),path.join(out,file),{recursive:true})
}
if (require.main===module) assets(process.argv[2])
module.exports=assets
