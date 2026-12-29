const time = n => n ? new Date(n * 1000).toLocaleString("zh-CN", {hour12:false}) : "等待调度";

export function monitor({el, node, makeButton, request, title, criteria, confirmAction}) {
  let poll, serial = 0;
  function reset() {
    clearTimeout(poll);
    serial++;
    el("watches").hidden = true;
    el("watch-list").replaceChildren();
    el("feeds").replaceChildren();
    el("new-watch").open = false;
    el("follow").checked = el("inherit").checked = false;
    el("watch-error").textContent = "";
  }
  function draw(data) {
    const list = el("watch-list");
    list.replaceChildren();
    if (!data.watches.length) list.append(node("p","还没有监听。在查找资源下方展开「用当前条件创建监听」。","hint"));
    for (const w of data.watches) {
      const x = w.spec, r = w.summary;
      const row = node("div",null,"src-watch-row");
      const label = x.follow ? "自动补缺" : x.episodes ? "第 " + x.episodes + " 集" : "版本搜索";
      row.append(node("strong",x.query + " · " + label),
        node("span",!w.active ? "已暂停" : w.pending ? "待检查" : "监听中","count"),
        node("p", (x.order ? x.order.map(title).join(" → ") : "跟随已保存方案") +
          " · 每 " + w.minutes + " 分钟 · " + (w.verify ? "核验种子" : "仅列表"), "hint"),
        node("p","上次 " + time(w.checked) + (w.active ? "　下次 " + time(w.next_check) : ""),"hint"));
      if (r.error) row.append(node("p", r.error, "src-error"));
      if (r.steps) {
        row.append(node("p",r.reason + " · " + r.steps.map(s=>title(s.site) + " " + s.state).join(" / "),"hint"));
        for (const s of r.steps) {
          const excluded = Object.entries(s.rejected).map(([why,n])=>why + " × " + n);
          if (excluded.length) row.append(node("p",title(s.site) + " · " + excluded.join("，"),"hint"));
        }
        if (r.missing.length) row.append(node("p","仍缺 " + r.missing.join("、") + " 集"));
        if (r.excluded.length) row.append(node("p","已排除 " + r.excluded.join("、") + " 集","hint"));
        for (const pick of r.choices) {
          const a = pick.audit;
          row.append(node("p",title(pick.site) + " #" + pick.id + " " + pick.quality +
            (pick.episodes.length ? " · 第 " + pick.episodes.join("、") + " 集" : "") +
            (a ? " · " + a.count + " 文件 · " + (a.matched ? "Hash 一致" : "本地计算") +
              " · 保种待核实" : "")));
          if (a?.protection) {
            const more=node("details",null,"src-trace");
            more.append(node("summary","上次核验 · " + time(a.checked)),
              node("p",a.hash),node("p",a.size.toLocaleString() + " 字节 · 预计选取 " + a.risk.fraction + "%","hint"),
              node("p",a.protection.status + " · " + a.protection.rule));
            row.append(more);
          }
        }
      }
      const actions = node("div",null,"actions");
      for (const [op,name] of [["run","立即检查"],w.active ? ["pause","暂停"] : ["resume","恢复"],["remove","移除"]]) {
        if (!w.active && op === "run") continue;
        const btn = makeButton(name,"src-watch-action");
        btn.onclick = async () => {
          if (op === "remove" && !await confirmAction("移除这条监听？","只删除监听规则和上次检查摘要，保留原订阅。","移除")) return;
          btn.disabled = true;
          await refresh({op,id:w.id});
          btn.disabled = false;
        };
        actions.append(btn);
      }
      row.append(actions);
      list.append(row);
    }
    el("feeds").replaceChildren(...data.feeds.map(f=>node("p",title(f.site) + " · " +
      (f.error || f.count + " 条 · 新增 " + f.fresh + (f.ttl ? " · TTL " + f.ttl + " 分钟" : "")) +
      " · 下次最早 " + time(f.next_poll), "hint")));
    if (!data.feeds.length) el("feeds").append(node("p","暂无刷新记录","hint"));
  }
  async function refresh(data={}) {
    clearTimeout(poll);
    const id = ++serial;
    try {
      const result = await request("watch",data);
      if (id !== serial) return;
      draw(result);
      if (data.op === "add") {
        el("watches").hidden = false;
        el("watches").scrollIntoView({block:"start"});
      }
      if (!el("watches").hidden && !el("watches").closest("#sources").hidden) {
        const busy = result.running || result.watches.some(w=>w.active && (w.pending || !w.checked));
        poll = setTimeout(()=>refresh(), busy ? 3500 : 30000);
      }
    } catch (e) {
      if (id !== serial) return;
      if (data.op === "add") el("watch-error").textContent = e.message;
      else el("watch-list").replaceChildren(node("p",e.message,"src-error"));
    }
  }
  el("monitor").onclick = () => {
    el("watches").hidden = !el("watches").hidden;
    if (!el("watches").hidden) refresh();
    else clearTimeout(poll);
  };
  el("refresh").onclick = () => refresh();
  el("create").onclick = async () => {
    el("watch-error").textContent = "";
    if (!el("save").disabled) {
      el("watch-error").textContent = "请先保存选源方案。";
      return;
    }
    const spec = criteria();
    el("create").disabled = true;
    await refresh({...spec,op:"add",follow:!!spec.subscription && el("follow").checked,
      verify:el("verify").checked,inherit:el("inherit").checked,minutes:Number(el("minutes").value)});
    el("create").disabled = false;
  };
  return {reset,refresh};
}

export function auditCard(node, audit) {
  const box=node("div",null,"src-audit");
  const p=audit.protection;
  box.append(node("p",(audit.matched ? "与站方 Hash 一致" : "本地计算，站方未提供 Hash") + " · " + audit.hash),
    node("p",audit.count + " 个文件 · " + audit.size.toLocaleString() + " 字节 · " + audit.pieces + " 个分片 · " + time(audit.checked),"hint"),
    node("p",p.status + "，保留保护" + (p.hr === null ? "" : " · HR " + p.hr)),
    node("p",p.rule,"hint"));
  const risk=audit.risk;
  if (risk) box.append(node("p","预计选取 " + risk.fraction + "% 的文件字节" +
    (risk.threshold === null ? "" : risk.threshold ? " · 按常规规则可能触发保种" : " · 低于或未超过触发线，仍需核实"), "hint"));
  if (p.source) {
    const link=node("a","查看站规");
    link.href=p.source;
    link.target="_blank";
    link.rel="noreferrer noopener";
    box.append(link);
  }
  const details=node("details",null,"src-trace");
  details.append(node("summary","文件清单 · " + audit.root));
  const list=node("div",null,"src-files");
  details.ontoggle=()=>{
    if (!details.open || list.childElementCount) return;
    for (const f of audit.files) {
      list.append(node("p","#" + f.index + " · " + f.role + (f.episode ? " E" + f.episode : "") +
        " · " + f.size.toLocaleString() + " 字节", "hint"),node("p",f.path));
    }
  };
  details.append(list);
  box.append(details);
  return box;
}
