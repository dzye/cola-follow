import {siteAdmin} from "./source-admin.js";
import {monitor, auditCard} from "./source-monitor.js";

export function initSources({byId, node, makeButton, api, notify, confirmAction, openFolders,
                            setupDirectoryPicker, seriesFolderName, seriesFolderPath, refreshAfterSave}) {
  const el = id => byId("src-" + id);
  const request = (action, data = {}) => api("sources/" + action, data);
  const labels = {api:"搜索", bt:"客户端 RSS", reader:"阅读 RSS", default:"RSS"};
  const subId = () => el("sub").value === "new" ? "" : el("sub").value;
  const selected = () => config?.subscriptions.find(s => String(s.id) === subId());
  const group = () => el("kind").value;
  const slot = () => subId() || group();
  const global = () => el("scope").value === "global";
  const title = k => config.sites.find(s => s.id === k)?.label || k;
  let config, plan, selection, generation = 0, previewId = 0;
  const stallFields = el("admin").querySelectorAll(".src-stall wa-input[name]");
  function applyPlan(saved) {
    config = saved;
    plan = structuredClone(saved.plan);
    for (const field of stallFields) {
      plan[field.name] ??= Number(field.getAttribute("value"));
      field.value = String(plan[field.name]);
    }
  }

  const watches = monitor({el, node, makeButton, request, title, criteria, confirmAction});

  const admin = siteAdmin({el,node,makeButton,request,confirmAction,notify,getConfig:()=>config,
    apply(saved) {
      applyPlan(saved);
      clear();
      drawSites();
      drawOrder();
    }});

  function message(text, error = false) {
    el("message").textContent = text;
    el("message").className = error ? "src-error" : "";
  }
  function clear() {
    ++previewId;
    el("output").replaceChildren(node("p", "填写条件后预演。每个目标找到合格候选后，将停止查询后续站点。", "hint"));
  }
  function dirty() {
    el("save").disabled = false;
    message("方案尚未保存。预演使用当前顺序，站点启停和停滞换源设置在保存后生效。");
    clear();
  }
  function order() {
    return global() ? plan.order : searchOrder();
  }
  function searchOrder() {
    return plan.profiles[slot()] || plan.profiles[group()] ||
      (group() === "private" || plan.order.join() === config.default_order.join() ? config.groups[group()] :
        plan.order.filter(k => config.groups[group()].includes(k)));
  }
  function update(seq) {
    if (global()) plan.order = seq;
    else plan.profiles[slot()] = seq;
    dirty();
    drawOrder();
  }
  function drawOrder() {
    if (!config) return;
    const seq = order(), box = el("order");
    box.replaceChildren();
    el("more").replaceChildren();
    el("revert").hidden = global() || !plan.profiles[slot()];
    el("priority").textContent = global() ? "影响未单独排序的类型。独立分组单独排序，手动全站搜索仍会查询。" :
      (plan.profiles[slot()] ? "已自定义" : subId() ? "继承类型方案" : "按类型筛选") + " · 拖拽或用箭头排序，上方站点优先";
    let dragging;
    seq.forEach((k, i) => {
      const row = node("div", null, "src-line");
      const site = config.sites.find(x => x.id === k);
      const status = !plan.enabled.includes(k) ? "停用" : !site.configured ? "未配置" : "";
      const info = node("strong", site.label);
      if (status) info.append(node("span", " " + status, "hint"));
      row.append(node("span", String(i+1), "count"), info);
      row.draggable = seq.length > 1;
      row.ondragstart = e => {
        dragging = i;
        e.dataTransfer.setData("text/plain", k);
        e.dataTransfer.effectAllowed = "move";
      };
      row.ondragover = e => {
        if (dragging == null) return;
        e.preventDefault();
        row.classList.add("src-over");
      };
      row.ondragleave = () => row.classList.remove("src-over");
      row.ondragend = () => {
        dragging = null;
        box.querySelectorAll(".src-over").forEach(x=>x.classList.remove("src-over"));
      };
      row.ondrop = e => {
        e.preventDefault();
        if (dragging == null) return;
        const next = [...seq];
        next.splice(i,0,...next.splice(dragging,1));
        update(next);
      };
      for (const [label, name, delta] of [["↑","上移",-1],["↓","下移",1],["×","移出",0]]) {
        if (!delta && (global() || seq.length === 1)) continue;
        const btn = makeButton(label, "src-move", "plain");
        btn.setAttribute("aria-label", name + site.label);
        btn.disabled = i + delta < 0 || i + delta >= seq.length;
        btn.onclick = () => {
          const next = [...seq];
          next.splice(i,1);
          if (delta) next.splice(i + delta,0,k);
          update(next);
        };
        row.append(btn);
      }
      box.append(row);
    });
    if (!global()) {
      const allowed = group() === "private" ? config.groups.private : plan.order;
      for (const k of allowed.filter(k => !seq.includes(k))) {
        const btn = makeButton("+ " + title(k), "src-include");
        btn.onclick = () => update([...seq,k]);
        el("more").append(btn);
      }
    }
  }
  function drawForm() {
    if (!config) return;
    const sub = selected();
    if (sub) {
      el("kind").value = sub.kind;
      el("query").value = sub.query || sub.title;
      el("canonical").value = sub.title;
      el("free").checked = !!sub.free;
      el("season").value = sub.season;
      el("year").value = sub.year;
      el("quality").value = sub.locked_resolution && sub.locked_resolution !== "__unlabeled__" ? sub.locked_resolution : "any";
    }
    for (const id of ["query","canonical","kind","season","quality","year"]) el(id).disabled = !!sub;
    const series = ["tv","anime"].includes(group());
    for (const id of ["season","episodes"]) el(id).hidden = !series;
    el("episodes").required = !!sub;
    el("follow").hidden = !sub;
    el("tracking").hidden = !series;
    el("selected").hidden = !selection;
    el("sub").disabled = el("order-panel").hidden = el("new-watch").hidden = !!selection;
    el("compare").hidden = !!selection;
    if (selection) {
      el("query").disabled = true;
      el("kind").disabled = !!selection.kind;
      el("tracking").hidden = true;
      el("selected").querySelector("strong").textContent = title(selection.site) + " · #" + selection.id;
      el("selected").querySelector("p").textContent = selection.title;
    }
    el("start-fields").hidden = !!sub;
    el("track-error").textContent = "";
    el("track").textContent = !sub ? "创建多站订阅" : sub.multi ? "更新追更条件" : "开启多站追更";
    el("track").disabled = !config.connected || !!sub && !sub.start_ep;
    el("untrack").hidden = !sub?.multi || !!sub.native;
    const origin = sub ? [
      sub.multi ? "已开启多站追更" : "当前由 COLAPT 单站追更",
      sub.active ? "" : "订阅已暂停，恢复后才会自动下载",
      sub.native ? "此订阅仅支持多站模式" : "",
      sub.start_ep ? "从第 " + sub.start_ep + " 集开始" : "请先确认起始集",
      sub.save_path
    ].filter(Boolean).join(" · ") + "。" : "";
    el("tracking-hint").textContent = origin + (config.connected ?
      "按已保存的站点顺序定时补齐缺集、追踪新集并自动下载。沿用上方的免费筛选，忽略目标集号和比较选项。" :
      "需先在连接设置中配置下载器。");
    if (!sub && config.connected && !el("parent").childElementCount) {
      setupDirectoryPicker(el("parent"),el("path"),folderName());
    }
    updatePath();
    el("quality").hidden = group() === "music";
    el("help").textContent = selection ? "只核验所选站点和编号。" + (series ? "请核对季号并填写目标集号。" : "请核对资源类型和统一片名。") :
      sub ? "请输入目标集号。沿用订阅的画质条件，排除已有记录及起点前的集数。" :
      group() === "private" ? "仅查询独立站。已保存的初始 RSS 使用 test 过滤条件。" :
      "按作品名筛选。限定年份可减少同名误选，版本搜索可留空集号。";
    el("scope").value = "current";
    clear();
    drawOrder();
  }
  const canonical = () => (el("canonical").value || "").trim() || (el("query").value || "").trim();
  const folderName = () => seriesFolderName(canonical());
  function updatePath() {
    const picker = el("parent");
    if (selected() || !picker.childElementCount) return;
    picker.dataset.folder = folderName();
    if (picker.value === "__custom__") return;
    const option = [...picker.querySelectorAll("wa-option")].find(x => x.value === picker.value);
    if (option?.dataset.path) el("path").value = seriesFolderPath(option.dataset.path, folderName());
  }
  el("browse").onclick = () => openFolders(el("path"));
  el("track").onclick = () => setTracking(true);
  el("untrack").onclick = () => setTracking(false);
  async function setTracking(multi) {
    const sub = selected(), error = el("track-error");
    error.textContent = "";
    if (!el("save").disabled) {
      error.textContent = "请先保存站点方案。";
      return;
    }
    if (!sub && !["query","season","start","path"].every(k => el(k).reportValidity())) return;
    const spec = criteria();
    const path = sub ? sub.save_path : (el("path").value || "").trim();
    const start = sub ? sub.start_ep : Number(el("start").value);
    const data = sub ? {subscription:spec.subscription,multi,free:spec.free} : {
      query:spec.query,canonical:spec.canonical,year:spec.year,season:spec.season,kind:spec.kind,
      quality:spec.quality,free:spec.free,start,save_path:path
    };
    const label = multi ? el("track").textContent : "切回 COLAPT";
    const info = [
      canonical() + " · 第 " + spec.season + " 季 · 从第 " + start + " 集起",
      path,
      multi && spec.order.filter(k=>plan.enabled.includes(k)).map(title).join(" → "),
      multi && !sub && [spec.year && spec.year + " 年",spec.quality || "画质不限"].filter(Boolean).join(" · "),
      multi && (spec.free ? "仅明确免费" : "包含按流量计费的资源"),
      multi && (plan.stall_minutes === 0 ? "已关闭停滞换源。" :
        `新建的自动任务从未传输，持续无连接满 ${plan.stall_minutes} 分钟且连续 ${plan.stall_checks} 次检测均停滞时，才尝试跨站换源。最多换源 ${plan.switch_limit} 次，` +
        (plan.switch_cooldown_hours ? `每次换源后冷却 ${plan.switch_cooldown_hours} 小时。` : "不设冷却。")),
      sub && !sub.active ? "订阅保持暂停，恢复后生效。" : "",
      multi ? "有合格资源时会自动提交到 qBittorrent，请遵守各站保种要求。" : "后续将只从 COLAPT 追更。已有下载保留。"
    ].filter(Boolean).join("\n");
    const id = generation;
    if (!await confirmAction(label + "？", info, label) || generation !== id) return;
    el("tracking").inert = true;
    try {
      const result = await request(sub ? "follow" : "subscribe",data);
      if (generation !== id) return;
      await refreshAfterSave(result.message || "多站追更设置已保存");
      if (generation === id) await load({subscription:String(sub?.id || result.id || ""),tracking:true});
    } catch(e) {
      if (generation === id) error.textContent = e.message;
    } finally {
      el("tracking").inert = false;
    }
  }
  function credentialEditor(site, box) {
    if (box.childElementCount) { box.replaceChildren(); return; }
    box.append(node("p", "仅更新填写的字段，留空保留原值。多站选源和已单独启用的补种任务共用这些凭据。", "hint"));
    const fields = {};
    for (const key of ["credential", ...site.slots]) {
      const input = node("wa-input");
      input.setAttribute("label", labels[key] || (site.auth === "bearer" ? "Bearer Token" :
        site.auth === "torznab_passkey" ? "Torznab Passkey" : "API Key"));
      input.setAttribute("type", "password");
      input.setAttribute("autocomplete","new-password");
      box.append(input);
      fields[key] = input;
    }
    const actions = node("div", null, "actions"), status = node("p", "", "src-error");
    for (const reset of [false, true]) {
      const btn = makeButton(reset ? "恢复初始凭据" : "保存凭据", "src-credential");
      btn.onclick = async () => {
        if (reset && !await confirmAction("恢复初始凭据？", "移除该站手动填写的覆盖值，重新读取本地配置。不会撤销站点令牌。")) return;
        const feeds = {};
        for (const key of site.slots) if ((fields[key].value || "").trim()) feeds[key] = (fields[key].value || "").trim();
        btn.disabled = true;
        try {
          const saved = await request("credentials", reset ? {site:site.id, reset} :
            {site:site.id, credential:(fields.credential.value || "").trim(), feeds});
          admin.forget(site.id);
          config.sites = saved.sites;
          drawSites(reset ? "" : site.id);
          drawOrder();
          clear();
          notify("站点凭据已更新");
        } catch (e) { status.textContent = e.message; }
        finally { btn.disabled = false; }
      };
      actions.append(btn);
    }
    box.append(actions,status);
  }
  function drawSites(autoTest = "") {
    el("count").textContent = config.sites.filter(s => s.configured).length + " / " + config.sites.length + " 已配置";
    el("sites").replaceChildren();
    for (const site of config.sites) {
      const row = node("div", null, "src-line"), info = node("div");
      row.id = "src-site-" + site.id;
      info.append(node("strong", site.label), node("span", " · " + site.host, "hint"),
        node("p", admin.name(site) + " · " + (site.configured ? "凭据已配置" : "缺少凭据") + " · " +
          (site.slots.length ? site.feeds.length + " 条 RSS" : "定时搜索") + " · " + site.checkin, "hint"));
      const toggle = node("wa-checkbox", "启用");
      toggle.checked = plan.enabled.includes(site.id);
      toggle.setAttribute("aria-label", "启用" + site.label);
      toggle.onchange = () => {
        plan.enabled = plan.enabled.filter(k => k !== site.id);
        if (toggle.checked) plan.enabled.push(site.id);
        dirty();
        drawOrder();
      };
      const editor = node("div",null,"src-detail"), tests = node("div",null,"src-detail");
      tests.hidden = true;
      const run = admin.tests(site,tests);
      const edit = makeButton("凭据","src-edit"), check = makeButton("验证","src-check");
      const definition = makeButton("设置","src-define");
      definition.onclick = () => admin.editor(site);
      edit.onclick = () => credentialEditor(site,editor);
      check.onclick = () => {
        tests.hidden = !tests.hidden;
        check.textContent = tests.hidden ? "验证" : "收起";
        if (!tests.hidden && !tests.querySelector(".src-checks p")) run("all");
      };
      row.append(info,toggle,definition,edit,check,editor,tests);
      el("sites").append(row);
      if (site.id === autoTest) check.onclick();
    }
  }
  function version(x) {
    const fee = x.free === null ? "计费未知" : x.free ? "免费" : "非免费";
    return ["#" + x.id, x.quality, x.seeds + " 人做种", x.cost || fee, ...x.warnings].filter(Boolean).join(" · ");
  }
  function report(r) {
    const box = el("output");
    box.replaceChildren(node("p", r.steps.filter(x=>x.pages).length + " 站返回结果 · 选中 " +
      r.choices.length + " 个候选" + (r.missing.length ? " · 未覆盖 " + r.missing.join("、") + " 集" : "") +
      (r.excluded.length ? " · 已排除 " + r.excluded.join("、") + " 集" : "")));
    if (r.quality) box.append(node("p", "本次画质　" + (r.quality === "__unlabeled__" ? "未标注" : r.quality), "hint"));
    const sub = selected(), series = ["tv","anime"].includes(r.kind);
    if (r.choices.length && !r.verified && (!series || r.choices.some(p=>p.episodes.length))) {
      const inspect = makeButton("获取种子并核验","src-inspect");
      inspect.onclick = () => {
        el("verify").checked = true;
        el("form").requestSubmit();
      };
      box.append(node("p","提交前需核验种子，站点可能记录本次请求。","hint"),inspect);
    } else if (r.choices.length && !config.connected) {
      box.append(node("p","配置下载器后可确认下载。","hint"));
    }
    for (const pick of r.choices) {
      const card = node("div", null, "src-pick");
      card.append(node("strong", title(pick.site) + (pick.episodes.length ? " · 第 " + pick.episodes.join("、") + " 集" : "")),
        node("p", pick.title), node("p", version(pick), "hint"),
        node("p", "名称预览　" + pick.names.join("　")));
      if (pick.audit) card.append(auditCard(node,pick.audit));
      if (pick.blocked) card.append(node("p",pick.blocked,"src-error"));
      else if (series && !pick.episodes.length) card.append(node("p","指定目标集号后可核验并下载。","hint"));
      else if (pick.ticket && pick.audit && config.connected) downloadCard(card,pick,sub,series);
      box.append(card);
    }
    box.append(node("p",r.verified ? "核验仅检查种子元数据。预演不传输媒体，不能据此判断已履行保种义务。" : "仅依据目录信息。实际文件、下载授权与保种条件待核验。", "hint"));
    for (const step of r.steps) {
      const trace = node("details", null, "src-trace");
      trace.open = !!step.candidates.length && el("compare").checked;
      trace.append(node("summary", title(step.site) + " · " + step.state +
        (step.pages ? " · " + step.count + " 条" : "") + (step.limited ? "（只查前三页）" : "")));
      if (step.pages) trace.append(node("p",step.protection.rule,"hint"));
      for (const bad of step.blocked || []) trace.append(node("p","#" + bad.id + " · " + bad.reason,"src-error"),auditCard(node,bad.audit));
      for (const [why,n] of Object.entries(step.rejected)) trace.append(node("p", why + " × " + n,"hint"));
      for (const c of step.candidates) trace.append(node("p", c.title), node("p", version(c),"hint"));
      box.append(trace);
    }
    el("report").scrollIntoView({block:"start"});
  }
  async function confirmDownload(details) {
    // A fast duplicate response may need to open the same dialog again.
    const dialog = byId("confirm-dialog");
    const closed = new Promise(resolve => {
      const finish = event => {
        if (event.target !== dialog) return;
        dialog.removeEventListener("wa-after-hide", finish);
        resolve();
      };
      dialog.addEventListener("wa-after-hide", finish);
    });
    const ok = await confirmAction("提交到 qBittorrent？",details,"提交下载");
    if (ok) await closed;
    return ok;
  }
  function downloadCard(card,pick,sub,series) {
    const footer = node("div",null,"src-delivery");
    let path, browse;
    const destination = value => {
      const parent = value.trim().replace(/\/+$/, "");
      if (!pick.folder || !parent || parent.endsWith("/" + pick.folder)) return value.trim();
      return seriesFolderPath(parent, pick.folder);
    };
    if (sub) footer.append(node("p","保存目录　" + sub.save_path));
    else {
      path = node("wa-input");
      path.setAttribute("label",pick.folder ? "保存到父目录" : "最终保存目录");
      path.setAttribute("maxlength","1024");
      path.required = true;
      const dir = series ? folderName() : seriesFolderName(canonical()) + "/" + pick.site + "-" + pick.id;
      path.value = pick.folder ? config.save_path : (series && el("path").value || seriesFolderPath(config.save_path,dir));
      browse = makeButton("浏览 NAS","src-delivery-browse");
      browse.onclick = () => openFolders(path, undefined, pick.folder ? destination : undefined);
      const field = node("div",null,"folder-field");
      field.append(path,browse);
      footer.append(field);
      if (pick.folder) {
        const preview = node("p", "", "hint src-destination");
        path.oninput = () => {
          preview.textContent = path.value?.trim() ? "单文件自动建目录　" + destination(path.value) : "";
        };
        path.oninput();
        footer.append(preview);
      }
    }
    const notice = [
      !sub && series && "会创建暂停的同季订阅，仅登记所选集。恢复订阅后才会自动追更。",
      series && pick.audit.count > 1 && "多文件资源将保存到此目录下的独立子目录。"
    ].filter(Boolean).join(" ");
    if (notice) footer.append(node("p",notice,"hint"));
    const submit = makeButton("确认下载","src-download-choice");
    const status = node("p","核验结果 10 分钟内可用。","hint");
    status.setAttribute("role","status");
    const id = previewId;
    submit.onclick = async () => {
      if (id !== previewId || submit.disabled || path && !path.reportValidity()) return;
      const data = {ticket:pick.ticket,save_path:sub ? sub.save_path : destination(path.value)};
      const details = [
        title(pick.site) + " · " + pick.title,version(pick),data.save_path,pick.names.join("\n"),notice,
        pick.audit.protection.rule, "提交后可能产生下载流量和保种义务。"
      ].filter(Boolean).join("\n");
      if (!await confirmDownload(details) || id !== previewId) return;
      submit.disabled = true;
      if (path) path.disabled = browse.disabled = true;
      status.textContent = "正在复核来源及下载记录…";
      try {
        let result = await request("download",data);
        if (result.confirm) {
          if (id !== previewId || !await confirmAction("已有其他版本",result.message,"仍要下载")) {
            submit.disabled = false;
            if (path) path.disabled = browse.disabled = false;
            status.textContent = "已取消。";
            return;
          }
          if (id !== previewId) return;
          result = await request("download",{...data,another:true});
        }
        status.textContent = result.message;
        await refreshAfterSave(result.message);
      } catch(e) {
        status.className = "src-error";
        status.textContent = e.message + " 请核对下载记录后重新预演。";
      }
    };
    footer.append(submit,status);
    card.append(footer);
  }
  function criteria() {
    const series = ["anime","tv"].includes(group());
    const q = el("quality").value;
    return {subscription:subId(), kind:group(), order:selection ? [selection.site] : searchOrder(),
        selection:selection ? {id:selection.id, page:selection.page} : undefined,
        canonical:subId() ? "" : (el("canonical").value || "").trim(),
        query:el("query").value || "", season:series ? Number(el("season").value) : 1,
        episodes:series ? el("episodes").value || "" : "", year:el("year").value || "",
        quality:q === "any" || group() === "music" || subId() ? "" : q,
        compare:el("compare").checked, free:el("free").checked};
  }
  el("form").onsubmit = async event => {
    event.preventDefault();
    if ([...plan.enabled].sort().join() !== [...config.plan.enabled].sort().join()) {
      message("请先保存站点启停设置。",true);
      return;
    }
    el("scope").value = "current";
    if (el("save").disabled) message("");
    drawOrder();
    const id = ++previewId;
    el("run").disabled = true;
    el("run").textContent = "正在查询…";
    el("output").textContent = "正在按顺序查询站点…";
    try {
      const result = await request(el("verify").checked ? "inspect" : "preview",criteria());
      if (id === previewId) report(result);
    } catch (e) { if (id === previewId) el("output").textContent = e.message; }
    finally { el("run").disabled = false; el("run").textContent = "开始预演"; }
  };
  el("form").oninput = () => { clear(); updatePath(); };
  el("sub").onchange = () => {
    if (!config) return;
    if (!selected()) {
      el("query").value = el("canonical").value = el("year").value = "";
      el("parent").replaceChildren();
      el("path").value = "";
      el("quality").value = "any";
      el("season").value = "1";
    }
    drawForm();
  };
  el("kind").onchange = drawForm;
  el("selected").querySelector("wa-button").onclick = () => {
    selection = null;
    el("verify").checked = false;
    drawForm();
  };
  el("attendance").onclick = () => {
    if (!el("attendance").hasAttribute("data-connected")) {
      message("请在已登录站点的 Chrome 中打开「扩展程序 → Cola 签到」，保存计划到飞牛并同步登录状态。请使用 0.3.0 或以上版本和配套的 NAS 签到服务。");
    }
  };
  el("scope").onchange = drawOrder;
  el("revert").onclick = () => { delete plan.profiles[slot()]; dirty(); drawOrder(); };
  for (const field of stallFields) field.oninput = dirty;
  el("toggle").onclick = () => {
    el("admin").hidden = !el("admin").hidden;
    el("toggle").textContent = el("admin").hidden ? "站点管理" : "收起管理";
  };
  el("save").onclick = async () => {
    const next = {...plan};
    for (const field of stallFields) {
      const value = Number(field.value);
      if (!field.value || !Number.isInteger(value) || value < field.min || value > field.max) {
        if (el("admin").hidden) el("toggle").click();
        message(`${field.label}须填 ${field.min} 至 ${field.max} 的整数。`,true);
        field.focus();
        field.reportValidity();
        return;
      }
      next[field.name] = value;
    }
    el("save").disabled = true;
    for (const field of stallFields) field.disabled = true;
    try {
      applyPlan(await request("save", next));
      message("已保存多站搜索、监听和停滞换源方案。");
      drawOrder();
    } catch (e) { message(e.message,true); el("save").disabled = false; }
    finally { for (const field of stallFields) field.disabled = false; }
  };
  function reset() {
    watches.reset();
    admin.reset();
    ++generation;
    clear();
    config = plan = selection = null;
    el("selected").querySelector("p").textContent = "";
    el("selected").querySelector("strong").textContent = "";
    el("work").hidden = el("admin").hidden = el("save").disabled = true;
    el("toggle").textContent = "站点管理";
    el("sites").replaceChildren();
    el("sub").querySelectorAll("wa-option:not([value=new])").forEach(o=>o.remove());
    el("sub").value = "new";
    el("form").reset();
    el("parent").replaceChildren();
    el("path").value = "";
    el("start").value = "1";
    el("tracking").open = false;
    el("order").replaceChildren();
    el("more").replaceChildren();
  }
  async function load(target) {
    if (config && !el("save").disabled) {
      if (target) message("请先保存已修改的站点方案，再切换追更目标。",true);
      return;
    }
    const id = ++generation;
    el("work").hidden = true;
    message("正在读取站点配置…");
    try {
      const saved = await request("config");
      if (id !== generation) return;
      if (config?.save_path !== saved.save_path) el("parent").replaceChildren();
      applyPlan(saved);
      if (target) selection = target.selection || null;
      const current = target ? target.subscription || "" : subId();
      if (target) {
        el("admin").hidden = el("watches").hidden = true;
        el("toggle").textContent = "站点管理";
        // wa-select emits delayed changes on form.reset(), clearing the incoming search.
        el("canonical").value = el("episodes").value = "";
        el("season").value = "1";
        el("free").checked = el("compare").checked = el("verify").checked = false;
        el("parent").replaceChildren();
        el("path").value = "";
        el("start").value = "1";
        el("kind").value = target.kind || "tv";
        el("query").value = target.query || "";
        el("year").value = target.year || "";
        el("quality").value = target.quality || "any";
        el("tracking").open = !!target.tracking;
        el("new-watch").open = false;
      }
      el("sub").querySelectorAll("wa-option:not([value=new])").forEach(o=>o.remove());
      for (const s of saved.subscriptions) {
        const opt = node("wa-option", s.title + " · 第 " + s.season + " 季");
        opt.setAttribute("value", String(s.id));
        el("sub").append(opt);
      }
      // Newly appended wa-option elements register on the next component update.
      await Promise.all([...el("sub").children].map(option => option.updateComplete));
      if (id !== generation) return;
      el("sub").value = saved.subscriptions.some(s => String(s.id) === current) ? current : "new";
      await el("sub").updateComplete;
      if (id !== generation) return;
      el("work").hidden = false;
      if (!el("watches").hidden) watches.refresh();
      message("");
      drawSites();
      drawForm();
    } catch (e) { message(e.message,true); }
  }
  return {load,reset};
}
