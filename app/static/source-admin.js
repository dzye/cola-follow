const adapters = {nexusphp:"NexusPHP", torznab:"Torznab", digitalcore:"DigitalCore", unit3d:"UNIT3D", colapt:"COLAPT"};
const kinds = {tv:"剧集",anime:"动画",movie:"电影",music:"音乐",private:"独立分组"};
const names = {api:"搜索",rss:"RSS",bt:"客户端 RSS",reader:"阅读 RSS",default:"RSS",torrent:"种子",checkin:"签到"};

export function siteAdmin({el,node,makeButton,request,confirmAction,notify,getConfig,apply}) {
  const checks = new Map();
  const panel = el("definition");
  function close() { panel.replaceChildren(); }
  function reset() { close(); checks.clear(); }
  function field(box, id, label, value="", choices=null) {
    const input = node(choices ? "wa-select" : "wa-input");
    input.id = "src-def-" + id;
    input.setAttribute("label",label);
    if (choices) for (const [key,title] of Object.entries(choices)) {
      const option = node("wa-option",title);
      option.setAttribute("value",key);
      if (key === value) option.setAttribute("selected","");
      input.append(option);
    }
    input.setAttribute("value",String(value));
    box.append(input);
    return input;
  }
  function ready() {
    if (el("save").disabled) return true;
    notify("请先保存已修改的启停和排序方案。");
    return false;
  }
  function controls(label, read) {
    const revision = getConfig().plan.revision;
    const actions = node("div",null,"actions"), error = node("p","","src-error");
    const save = makeButton(label,"src-apply primary","filled"), cancel = makeButton("取消","src-cancel");
    save.setAttribute("variant","brand");
    cancel.onclick = close;
    save.onclick = async () => {
      if (!ready()) return;
      save.disabled = cancel.disabled = true;
      try {
        const bundle = await read();
        if (!bundle) return;
        const saved = await request("define",{bundle,revision});
        reset();
        apply(saved);
        notify("站点配置已保存。新增站点需验证后手动启用。");
        const id = bundle.sites.length === 1 && bundle.sites[0].id;
        if (id) el("site-"+id)?.scrollIntoView({block:"center"});
      } catch (e) { error.textContent = e.message; }
      finally { save.disabled = cancel.disabled = false; }
    };
    actions.append(save,cancel);
    panel.append(error,actions);
    panel.scrollIntoView({block:"start"});
  }
  function editor(site) {
    if (!ready()) return;
    const d = site?.definition || {adapter:"nexusphp",kind:"tv",categories:{},minutes:15};
    const grid = node("div",null,"src-grid");
    panel.replaceChildren(node("h3",site ? "编辑 " + site.label : "新增站点"),grid);
    const label = field(grid,"label","站点名称",d.label);
    const id = field(grid,"id","站点 ID",d.id);
    id.placeholder = "例如 examplept";
    const domain = field(grid,"domain","HTTPS 域名",d.domain);
    domain.placeholder = "pt.example.org";
    const adapter = field(grid,"adapter","接口类型",d.adapter,site ? adapters : Object.fromEntries(Object.entries(adapters).filter(([k])=>k!=="colapt")));
    const kind = field(grid,"kind","分组",d.kind,kinds);
    id.disabled = adapter.disabled = domain.disabled = kind.disabled = !!site;
    const minutes = field(grid,"minutes","RSS 最短间隔（分钟）",d.minutes);
    minutes.type = "number";
    minutes.min = 15;
    minutes.max = 1440;
    const help = node("p","","hint"), cats = node("div",null,"src-grid");
    panel.append(help,cats);
    const inputs = {};
    for (const [key,name] of Object.entries(kinds)) {
      if (key === "private") continue;
      inputs[key] = field(cats,key,name + "分类编号",Object.keys(d.categories).filter(id=>d.categories[id]===key).join(","));
    }
    function showFields() {
      const nexus = adapter.value === "nexusphp";
      cats.hidden = !nexus;
      kind.hidden = nexus || !!site && !site.custom;
      minutes.hidden = adapter.value === "colapt";
      help.textContent = nexus ? "多个编号用逗号分隔。自定义映射只匹配列出的分类。" +
        (site && !site.custom ? "全部留空使用内置映射。" : "") :
        "请核对接口路径与认证方式。固定分组只适合单一资源类型的站点。";
    }
    adapter.onchange = showFields;
    showFields();
    if (site?.rule) panel.append(node("p","当前保种提示　" + site.rule,"hint"));
    const rule = field(panel,"rule","保种说明",d.seeding);
    rule.placeholder = site?.rule || "未核实前保持保护";
    const partial = node("wa-checkbox","允许预演部分选集");
    partial.checked = !!d.partial;
    partial.disabled = ["bp","dc"].includes(d.id);
    panel.append(partial,node("p","站点 ID、域名和协议保存后锁定。凭据在站点列表单独填写。","hint"));
    controls("保存站点",() => {
      const categories = {};
      if (adapter.value === "nexusphp") for (const [key,input] of Object.entries(inputs)) {
        for (const n of input.value.split(/[,，\s]+/).filter(Boolean)) {
          if (!/^[1-9]\d{0,5}$/.test(n) || n in categories) throw Error("请检查重复或无效的分类编号");
          categories[n] = key;
        }
      }
      const entry = {id:id.value.trim(),label:label.value.trim(),domain:domain.value.trim().toLowerCase(),
        adapter:adapter.value,kind:site ? d.kind : adapter.value === "nexusphp" ? "tv" : kind.value,
        categories,minutes:Number(minutes.value),seeding:rule.value.trim(),partial:partial.checked};
      if (!site && getConfig().sites.some(s=>s.id===entry.id)) throw Error("该站点 ID 已存在");
      return {schema:1,sites:[entry]};
    });
  }
  function transfer(exporting) {
    if (!ready()) return;
    const config = getConfig(), area = node("wa-textarea");
    area.setAttribute("rows","7");
    area.setAttribute("label",exporting ? "公开配置" : "粘贴站点管理导出的 JSON");
    area.setAttribute("spellcheck","false");
    panel.replaceChildren(node("p","仅含站点定义、全局顺序和类型方案。保留本机启停、凭据、订阅和监听。","hint"),area);
    if (exporting) {
      const profiles = Object.fromEntries(Object.entries(config.plan.profiles).filter(([k])=>k in kinds));
      area.value = JSON.stringify({schema:1,sites:config.sites.map(s=>s.definition),order:config.plan.order,profiles},null,2);
      area.readOnly = true;
      const download = makeButton("下载 JSON","src-download"), done = makeButton("关闭","src-close");
      download.onclick = () => {
        const a = node("a");
        a.href = URL.createObjectURL(new Blob([area.value],{type:"application/json"}));
        a.download = "pt-sites.json";
        a.click();
        setTimeout(()=>URL.revokeObjectURL(a.href),1000);
      };
      done.onclick = close;
      const actions = node("div",null,"actions");
      actions.append(download,done);
      panel.append(actions);
    } else controls("导入配置",async () => {
      let bundle;
      try { bundle = JSON.parse(area.value); } catch { throw Error("无法解析 JSON，请检查格式"); }
      if (!Array.isArray(bundle?.sites) || !bundle.sites.length) throw Error("缺少站点清单");
      if (await confirmAction("导入站点配置？","将合并 " + bundle.sites.length + " 个站点，同 ID 的公开设置和导入的排序方案会更新。新站默认停用。")) return bundle;
    });
  }
  el("add").onclick = () => editor();
  el("import").onclick = () => transfer(false);
  el("export").onclick = () => transfer(true);

  function tests(site,box) {
    const buttons = node("div",null,"actions"), log = node("div",null,"src-checks");
    const query = node("wa-input");
    query.setAttribute("label","测试关键词");
    query.placeholder = "留空使用默认样本";
    box.append(query,buttons,log);
    const state = checks.get(site.id) || {query:"",output:{}};
    const output = state.output;
    query.value = state.query;
    checks.set(site.id,state);
    query.oninput = () => {
      state.query = query.value;
      delete output.api;
      delete output.torrent;
      draw();
    };
    function draw() {
      log.replaceChildren();
      for (const [key,v] of Object.entries(output)) {
        const line = node("p",null,v.error ? "src-error" : "hint");
        line.append(node("strong",names[key] + "　"));
        line.append(v.error || v.message || (v.hash ? (v.matched ? "站方 Hash 一致" : "本地计算 Hash") +
          " · " + v.count + " 个文件 · " + v.hash + " · " + v.protection.status :
          v.count + " 条" + (v.ttl ? " · TTL " + v.ttl + " 分钟" : "")));
        log.append(line);
      }
    }
    draw();
    const run = async mode => {
      if (mode === "torrent" && !await confirmAction("获取一份种子元数据？","将核验该站首个可用结果的 Hash 与文件数。站点可能记录取种，不添加到下载器。")) return;
      query.disabled = true;
      buttons.querySelectorAll("wa-button").forEach(b=>b.disabled=true);
      log.textContent = "正在验证 " + site.label + "…";
      try {
        const result = await request("check",{site:site.id,mode,query:query.value || ""});
        if (mode === "all" || mode === "api") delete output.torrent;
        Object.assign(output,result);
        draw();
      } catch (e) { log.textContent = e.message; }
      finally {
        query.disabled = false;
        buttons.querySelectorAll("wa-button").forEach(b=>b.disabled=false);
      }
    };
    for (const mode of ["all","api","rss","torrent","checkin"]) {
      const btn = makeButton(mode==="all" ? "搜索与 RSS" : mode==="checkin" ? "签到支持" : "测试"+names[mode],"src-test-"+mode);
      btn.onclick = () => run(mode);
      buttons.append(btn);
    }
    return run;
  }
  return {editor,tests,reset,forget:id=>checks.delete(id),name:site=>adapters[site.definition.adapter]};
}
