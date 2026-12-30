const names = {assrt: "射手网", subdl: "SubDL"};
const languages = {"简英": "简英双语", "简中": "简体中文", "繁英": "繁英双语", "繁中": "繁体中文"};
const events = {saved: "保存成功", review: "待确认", missing: "暂无字幕", error: "处理异常"};

export function initSubtitles({byId, node, makeButton, api, notify, confirmAction, history}) {
  const call = (path, data = {}) => api("subtitles/" + path, data);
  const dialog = byId("sub-dialog"), results = byId("sub-results"), info = byId("sub-info");
  let job = "", page = 1, timer, generation = 0;
  function button(label, action, primary = false) {
    const b = makeButton(label, primary ? "primary" : "");
    b.onclick = async () => {
      b.disabled = true;
      try { await action(); }
      catch (e) { if (dialog.open) info.textContent = e.message; else notify(e.message); }
      finally { b.disabled = false; }
    };
    return b;
  }
  function check(label, value) {
    const box = node("wa-checkbox", label);
    box.checked = !!value;
    return box;
  }
  function input(label, value, type = "text") {
    const el = node("wa-input");
    el.setAttribute("label", label);
    el.type = type;
    el.value = String(value);
    return el;
  }
  function group(panel, title, hint) {
    const block = node("section", null, "sub-block");
    block.append(node("h3", title));
    if (hint) block.append(node("p", hint, "hint"));
    panel.append(block);
    return block;
  }
  function ordered(parent, labels, selected) {
    const list = node("div", null, "sub-order");
    const items = [...new Set([...selected, ...Object.keys(labels)])].map(key => {
      const row = node("div", null, "subtitle-actions"), box = check(labels[key], selected.includes(key));
      const up = makeButton("上移", "");
      up.onclick = () => {
        if (row.previousElementSibling) list.insertBefore(row, row.previousElementSibling);
        update();
      };
      up.setAttribute("aria-label", "上移" + labels[key]);
      row.append(box, up);
      list.append(row);
      return {key, row, box, up};
    });
    function update() { for (const x of items) x.up.disabled = !x.row.previousElementSibling; }
    update();
    parent.append(list);
    return () => [...list.children].map(row => items.find(x => x.row === row)).filter(x => x.box.checked).map(x => x.key);
  }
  async function settings(id) {
    const panel = byId(id), stamp = ++generation;
    panel.textContent = "正在读取设置…";
    try {
      const cfg = await call("settings");
      if (stamp !== generation) return;
      panel.replaceChildren();
      const fields = {}, footer = node("div", null, "subtitle-actions");
      if (id === "sub-connections") {
        panel.append(node("h2", "字幕服务"), node("p",
          [cfg.ready ? "字幕目录可写" : "请检查字幕挂载和写权限", cfg.probe ? "视频检测可用" : "未安装 ffprobe",
            cfg.ocr ? "中文硬字幕识别可用" : "请检查 FFmpeg、Tesseract 和简繁中文模型"].join(" · "), "hint"));
        for (const site of Object.keys(names)) {
          const block = group(panel, names[site]);
          const key = input(site === "assrt" ? "API Token" : "API Key", "", "password");
          key.autocomplete = "off";
          key.placeholder = cfg.keys[site] ? "已保存，留空保持不变" : "请输入个人密钥";
          const note = node("p", cfg.errors[site] || cfg.quota[site] || "测试连接可查看当前额度", "hint");
          const link = node("a", "申请密钥");
          link.href = site === "assrt" ? "https://secure.assrt.net/usercp.php" : "https://subdl.com/panel/api";
          link.target = "_blank"; link.rel = "noreferrer";
          const actions = node("div", null, "subtitle-actions");
          actions.append(button("测试连接", async () => {
            note.textContent = "正在连接…";
            try { note.textContent = "连接成功 · " + (await call("test", {site, key: key.value})).message; }
            catch (e) { note.textContent = e.message; }
          }), link);
          if (cfg.environment[site]) block.append(node("p", "环境变量已配置。清除页面保存的密钥后将使用环境变量。", "hint"));
          if (cfg.stored[site]) {
            const clear = check("清除已保存的密钥", false);
            actions.append(clear);
            fields["clear_"+site] = () => clear.checked;
          }
          fields[site] = () => key.value;
          block.append(key, actions, note);
        }
        fields.sources = ordered(group(panel, "启用与搜索顺序", "优先使用排在前面的服务。字幕服务由 assrt.net 和 SubDL 提供。"), names, cfg.sources);
      } else {
        panel.append(node("h2", "字幕设置"));
        const scope = group(panel, "自动补全", "仅处理开启后的新下载。已有中文时跳过，历史资源可在下载记录中补全。");
        const grid = node("div", null, "sub-grid");
        for (const [key, label] of Object.entries({enabled:"自动下载中文字幕", movie:"电影", tv:"电视剧", anime:"动漫", documentary:"纪录片", retry:"未找到时自动重试"})) {
          const box = check(label, cfg[key]);
          fields[key] = () => box.checked;
          grid.append(box);
        }
        const days = input("重试期限（1 至 30 天）", cfg.days, "number");
        fields.days = () => Number(days.value);
        scope.append(grid, days);
        const picture = group(panel, "硬字幕识别",
          "未发现中文外挂或内封字幕时，用本机 CPU 抽查视频画面。识别到中文对白就跳过下载，结果不确定时转为待确认。");
        const hardsub = check("识别画面中的中文字幕", cfg.hardsub);
        picture.append(hardsub);
        fields.hardsub = () => hardsub.checked;
        if (!cfg.ocr) picture.append(node("p", "本机缺少识别工具或中文模型。开启后，需识别画面的任务会进入待确认。", "hint"));
        fields.languages = ordered(group(panel, "语言优先级", "仅下载勾选的中文类型，可上移调整顺序。"), languages, cfg.languages);
        fields.formats = ordered(group(panel, "格式优先级"), {ass:"ASS", srt:"SRT", ssa:"SSA", vtt:"VTT"}, cfg.formats);
        const ext = group(panel, "外部 qBittorrent 任务", "只补字幕，不改动种子。标签和分类同时填写时须全部匹配。已完成的匹配任务也会检查。");
        const external = check("监听外部下载", cfg.external);
        const tag = input("标签", cfg.tag), category = input("分类", cfg.category);
        ext.append(external, tag, category);
        fields.external = () => external.checked;
        fields.tag = () => tag.value;
        fields.category = () => category.value;
        const alerts = group(panel, "微信通知", "沿用连接设置中的微信通知开关与隐私设置。");
        const boxes = Object.keys(events).map(key => {
          const box = check(events[key], cfg.events.includes(key));
          alerts.append(box);
          return {key, box};
        });
        fields.events = () => boxes.filter(x => x.box.checked).map(x => x.key);
      }
      const msg = node("span", cfg.error, "hint");
      msg.setAttribute("role","status");
      footer.append(button("保存设置", async () => {
        try {
          await call("save", Object.fromEntries(Object.entries(fields).map(([k, fn]) => [k, fn()])));
          notify("字幕设置已保存");
          if (stamp === generation) await settings(id);
        } catch (e) { msg.textContent = e.message; }
      }, true), msg);
      panel.append(footer);
    } catch (e) { if (stamp === generation) panel.textContent = e.message; }
  }
  function options() {
    const site = byId("sub-site").value;
    return {keyword: byId("sub-keyword").value, site: site === "all" ? "" : site};
  }
  async function run(action, data) {
    info.textContent = "正在处理…";
    const response = await call(action, data);
    await refresh(response.message);
  }
  function card(task) {
    const block = node("section", null, "sub-task");
    const actions = node("div", null, "subtitle-actions");
    block.append(node("strong", task.file), node("p", [task.external ? "外部任务" : "", task.status, task.message,
      task.due && ["error","missing"].includes(task.state) ? "重试时间 " + new Date(task.due * 1000).toLocaleString() : ""].filter(Boolean).join(" · "), "hint"));
    if (task.state === "cleaned") return block;
    if (!task.due && ["exists","review","missing","error"].includes(task.state)) {
      actions.append(button("复查本地字幕", () => run("check", {task: task.id})));
    }
    actions.append(button("重新搜索", () => run("search", {task: task.id, ...options()})),
      button("无需字幕", () => run("ignore", {task: task.id})));
    block.append(actions);
    if (!["running","queued","ignored","stale"].includes(task.state)) {
      for (const c of task.choices) {
        const choice = node("div", null, "sub-choice");
        choice.append(node("strong", [names[c.site], c.lang, c.format.toUpperCase(), c.score + " 分"].join(" · ")),
          node("p", [c.name,c.group].filter(Boolean).join(" · "), "meta"), node("p",c.reason,"hint"),
          button("使用这份字幕", async () => {
            if (await confirmAction("保存这份字幕？", "仅替换 Cola 创建且未修改的字幕。请核对季集与版本，时间轴可能有偏差。", "保存字幕"))
              await run("use", {task:task.id, choice:c.id});
          }));
        block.append(choice);
      }
    }
    return block;
  }
  async function refresh(message = "") {
    clearTimeout(timer);
    const stamp = ++generation;
    try {
      const d = await call("list", {job, page});
      if (!dialog.open || stamp !== generation) return;
      results.replaceChildren(...d.tasks.map(card));
      if (job && (!d.tasks.length || d.tasks.every(t => t.state === "stale"))) {
        results.append(button("搜索候选字幕", () => run("scan", {jobs:[job], force:true, ...options()}), true));
      }
      byId("sub-prev").hidden = page <= 1;
      byId("sub-next").hidden = !d.more;
      info.textContent = message || d.error || (d.tasks.length ? "复查只检查本地文件。重新搜索会跳过检测，候选保留 24 小时。" :
        job ? "确认已下载完成后再搜索，已有字幕会保留。" : "暂无字幕任务。可在参数设置中启用自动下载。");
      if (d.tasks.some(t => ["queued","running"].includes(t.state))) timer = setTimeout(() => refresh(), 3500);
    } catch (e) { info.textContent = e.message; }
  }
  function open(id = "") {
    job = id; page = 1;
    results.replaceChildren();
    info.textContent = "正在读取字幕任务…";
    byId("sub-keyword").value = "";
    byId("sub-site").value = "all";
    byId("sub-search").hidden = false;
    dialog.open = true;
    return refresh();
  }
  byId("sub-tasks").onclick = () => open();
  byId("sub-refresh").onclick = () => refresh();
  byId("sub-close").onclick = () => { dialog.open = false; };
  byId("sub-prev").onclick = () => { page--; refresh(); };
  byId("sub-next").onclick = () => { page++; refresh(); };
  byId("sub-batch").onclick = async () => {
    const jobs = history().filter(j => j.state === "sent" && !j.other_downloader && j.download?.kind === "complete").map(j => j.id);
    if (!jobs.length) return notify("本页没有已确认完成的下载");
    if (!await confirmAction("补全本页字幕？", "将检查本页 " + jobs.length + " 条已完成记录，仅自动保存匹配度高的缺失中文字幕。", "开始检查")) return;
    try { await call("scan", {jobs}); await open(); } catch (e) { notify(e.message); }
  };
  function reset() {
    generation++; clearTimeout(timer);
    dialog.open = false;
    results.replaceChildren();
    for (const id of ["sub-connections","sub-options"]) byId(id).replaceChildren();
  }
  return {settings, open, reset};
}
