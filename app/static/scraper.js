export function initScraper({byId, api, makeButton, confirmAction, notify}) {
  const el = id => byId("xy-" + id);
  const call = (action, data = {}) => api("scraper/" + action, data);
  const flags = ["enabled", "translate", "images", "sync"];
  const label = name => name === "番剧" ? "9kg" : name === "记录片" ? "纪录片（记录片）" : name;
  let state, timer, active = false, folder = "", generation = 0;
  function error(message = "") {
    el("error").hidden = !message;
    el("error").textContent = message;
  }
  function bind(id, handler) {
    el(id).onclick = async () => {
      error();
      el(id).disabled = true;
      try { await handler(); }
      catch (e) { error(e.message); }
      finally { el(id).disabled = false; update(); }
    };
  }
  async function browse(path) {
    const request = ++generation;
    const {folders} = await call("browse", {folder:path});
    if (!active || request !== generation) return;
    folder = path;
    el("path").textContent = [state.host || "媒体根目录", path].filter(Boolean).join("/");
    const buttons = [];
    function append(name, target) {
      const button = makeButton(name, "xy-folder");
      button.onclick = () => browse(target).catch(e => error(e.message));
      buttons.push(button);
    }
    if (path) append("上一级", path.split("/").slice(0, -1).join("/"));
    for (const name of folders) {
      const text = !path && name === "纪录片" && folders.includes("记录片") ? "纪录片（其他目录）" : label(name);
      append(path ? name : text, path ? path + "/" + name : name);
    }
    el("folders").replaceChildren(...buttons);
    update();
  }
  function update() {
    if (!state) return;
    const kind = el("kind").value;
    el("tmdb").hidden = kind !== "tmdb";
    el("preview").hidden = kind === "sync";
    el("preview").textContent = ({check:"开始体检", match:"核对路径", trial:"开始试刮"})[kind] || "预览任务";
    el("run").hidden = ["check", "match", "trial"].includes(kind);
    el("run").textContent = ({sync:"同步到飞牛", translate:"补译并写入"})[kind] || "开始刮削";
    el("note").textContent = ({
      sync:"按完整视频路径更新标题、简介和海报。未精确匹配的条目会跳过。",
      translate:"补译已有 NFO 的标题与简介。写入前备份原文件。",
      tmdb:"每个目录只匹配一部电影。指定 ID 时请关闭“包含子目录”。",
      match:"用飞牛影视文件明细核对完整路径，不发起扫描，不修改媒体库。",
      trial:"请选择单视频目录。实际抓取番号信息与海报，检查后删除临时结果，不修改视频目录或影视库。",
      check:"只读检查同名 NFO、XML 格式和海报，不访问刮削站点。",
      jav:"按文件名或目录名识别番号。补齐缺失的 NFO 和海报，不覆盖已有文件。"
    })[kind];
    el("stop").hidden = !state.busy;
    el("use").disabled = !folder;
    el("run").disabled = state.busy || !folder || !!state.write_error ||
      (!state.authorized && (state.settings.sync || kind === "sync"));
    el("preview").disabled = state.busy || (kind === "match" && (!folder || !state.authorized))
      || (kind === "trial" && !folder);
    el("recursive").disabled = kind === "trial";
  }
  function render(value, fill = false) {
    if (!active) return;
    state = value;
    const cfg = value.settings;
    if (fill) {
      for (const key of flags) el(key).checked = cfg[key];
      for (const key of ["interval", "settle", "scan"]) el(key).value = String(cfg[key]);
    }
    el("summary").textContent = ["撷引", label(cfg.scan), "每 " + cfg.interval + " 分钟",
      cfg.enabled ? "已启用" : "未启用", value.last ? "上次扫描 " + new Date(value.last*1000).toLocaleString() : ""]
      .filter(Boolean).join(" · ");
    el("auth").textContent = (value.endpoint || "未设置飞牛影视地址") + " · " +
      (value.blocked ? "授权失效，定时任务已暂停。请重新登录。" :
        value.authorized ? (value.automatic ? "已登录，自动重登已启用" : "已授权，请重新登录以启用自动重登") :
          "尚未登录。登录后可核对路径和同步海报。");
    el("login").hidden = value.automatic && value.authorized;
    el("forget").hidden = !value.authorized && !value.blocked;
    el("status").textContent = value.status;
    el("lines").hidden = !value.lines.length;
    el("lines").textContent = value.lines.join("\n");
    if (value.write_error) error(value.write_error);
    update();
    clearTimeout(timer);
    timer = setTimeout(() => refresh().catch(e => error(e.message)), value.busy ? 1200 : 15000);
  }
  async function refresh(fill = false) {
    const value = await call("state");
    render(value, fill);
  }
  async function start(write) {
    const data = {kind:el("kind").value, folder, recursive:el("recursive").checked, write};
    if (data.kind === "trial") data.recursive = false;
    if (data.kind === "tmdb") data.tmdb_id = el("tmdb").value.trim();
    if (write) {
      const scope = folder + (data.recursive ? " 及其子目录" : "");
      const target = state.settings.sync || data.kind === "sync" ? "，并更新飞牛影视" : "";
      if (!(await confirmAction(el("run").textContent + "？", "处理 " + scope + target + "。不会删除视频。", "确认执行"))) return;
      data.confirm = "WRITE";
    }
    render(await call("start", data));
  }
  el("kind").addEventListener("change", update);
  bind("refresh", () => refresh());
  bind("preview", () => start(false));
  bind("run", () => start(true));
  bind("stop", async () => render(await call("stop")));
  bind("use", () => { el("scan").value = folder; });
  bind("authorize", async () => {
    const username = el("user").value.trim();
    const password = el("password").value;
    if (!username || !password) throw new Error("请填写影视账号和密码");
    el("password").value = "";
    el("user").value = "";
    render(await call("authorize", {username, password, remember:true}));
    notify("影视登录成功，已核对媒体库路径");
  });
  bind("forget", async () => {
    if (await confirmAction("清除影视授权？", "同时暂停定时扫描。飞牛端可能仍保留会话，请在影视中核对登录设备。", "清除")) render(await call("forget"), true);
  });
  bind("save", async () => {
    const data = {scan:el("scan").value, interval:Number(el("interval").value), settle:Number(el("settle").value)};
    for (const key of flags) data[key] = el(key).checked;
    if (data.enabled && !state.settings.enabled) {
      if (!(await confirmAction("接管定时扫描？", "请先停用原撷引的定时任务。启用后将自动向 " +
        data.scan + " 写入缺失的媒体信息。", "已停用原任务，开始接管"))) return;
      data.takeover = true;
    }
    render(await call("save", data), true);
    notify("刮削设置已保存");
  });
  function show(open) {
    active = open;
    clearTimeout(timer);
    generation++;
    el("password").value = "";
    el("user").value = "";
    if (!open) return;
    error();
    refresh(true).then(() => { if (active) return browse(folder); }).catch(e => error(e.message));
  }
  return {show, reset() {
    show(false);
    state = null;
    folder = "";
    for (const key of ["path", "folders", "summary", "lines", "status", "auth"]) el(key).replaceChildren();
  }};
}
