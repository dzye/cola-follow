"use strict";

const byId = (id) => document.getElementById(id);
const svgNamespace = "http://www.w3.org/2000/svg";
const iconParts = {
  warning: [
    ["path", {d: "m10.3 3.86-8.1 14a2 2 0 0 0 1.73 3h16.14a2 2 0 0 0 1.73-3l-8.07-14a2 2 0 0 0-3.46 0Z"}],
    ["path", {d: "M12 9v4M12 17h.01"}]
  ]
};
const loginPage = byId("login");
const shell = byId("shell");
const dialog = byId("dialog");
const confirmDialog = byId("confirm-dialog");
const settingsForm = byId("settings-form");
const passwordForm = byId("password-form");
const agentTokenForm = byId("agent-token-form");
const subForm = byId("subscribe-form");
const directoryForm = byId("directory-form");
let dashboard, chosen, view = "home", pageNumber = 1, searchTerm = "";
let editingDirectoryId = null;
let toastTimer, refreshing = false, searchGeneration = 0, confirmationResolve = null;

function node(tag, value, className) {
  const result = document.createElement(tag);
  if (value !== null && value !== undefined) result.textContent = value;
  if (className) result.className = className;
  return result;
}

function icon(name, className = "icon") {
  const svg = document.createElementNS(svgNamespace, "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("class", className);
  svg.setAttribute("aria-hidden", "true");
  svg.setAttribute("focusable", "false");
  for (const [tag, attributes] of iconParts[name] || []) {
    const shape = document.createElementNS(svgNamespace, tag);
    for (const [key, value] of Object.entries(attributes)) shape.setAttribute(key, value);
    svg.append(shape);
  }
  return svg;
}

function warningMessage(message) {
  const warning = node("p", null, "quality-warning");
  warning.append(icon("warning", "icon warning-icon"), document.createTextNode(message));
  return warning;
}

function makeButton(value, className, appearance = "outlined") {
  const button = node("wa-button", value, className);
  button.setAttribute("appearance", appearance);
  button.setAttribute("type", "button");
  return button;
}

function notify(message) {
  const toast = byId("toast");
  toast.textContent = message;
  toast.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { toast.hidden = true; }, 4000);
}

function finishConfirmation(confirmed) {
  if (!confirmationResolve) return;
  const resolve = confirmationResolve;
  confirmationResolve = null;
  confirmDialog.open = false;
  resolve(confirmed);
}

function confirmAction(title, message, acceptLabel = "确认") {
  if (confirmationResolve) finishConfirmation(false);
  confirmDialog.setAttribute("label", title);
  byId("confirm-message").textContent = message;
  byId("confirm-accept").textContent = acceptLabel;
  return new Promise((resolve) => {
    confirmationResolve = resolve;
    confirmDialog.open = true;
  });
}

byId("confirm-cancel").onclick = () => finishConfirmation(false);
byId("confirm-accept").onclick = () => finishConfirmation(true);
confirmDialog.addEventListener("wa-hide", () => {
  if (confirmationResolve) {
    const resolve = confirmationResolve;
    confirmationResolve = null;
    resolve(false);
  }
});

function showLogin() {
  closeMobileNav(false);
  if (dialog.open) dialog.open = false;
  if (confirmationResolve) finishConfirmation(false);
  shell.hidden = true;
  dashboard = null;
  byId("agent-token-value").value = "";
  byId("agent-token-once").hidden = true;
  loginPage.hidden = false;
  byId("password").focus();
}

async function api(route, data) {
  const options = data === undefined ? {} : {
    method: "POST", headers: {"Content-Type": "application/json", "X-Cola-Request": "1"},
    body: JSON.stringify(data)
  };
  let response;
  try { response = await fetch("/api/" + route, options); }
  catch { throw new Error("无法连接追剧服务，请检查 NAS 网络"); }
  const value = await response.json();
  if (response.status === 401) showLogin();
  if (!response.ok) throw new Error(value.error || "请求失败");
  return value;
}

function switchView(name) {
  view = name;
  closeMobileNav(true);
  for (const section of ["home", "parameters", "settings"]) {
    byId(section).hidden = section !== name;
    const button = byId("nav-" + section);
    if (section === name) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  }
  if (name === "settings") fillSettings();
  if (name === "parameters") drawDirectories();
}

function closeMobileNav(restoreFocus = false) {
  const nav = byId("main-nav");
  const toggle = byId("nav-toggle");
  const wasOpen = nav.classList.contains("is-open");
  nav.classList.remove("is-open");
  byId("nav-backdrop").classList.remove("is-open");
  document.body.classList.remove("mobile-nav-open");
  document.querySelector(".workspace").inert = false;
  toggle.setAttribute("aria-expanded", "false");
  if (wasOpen && restoreFocus && window.matchMedia("(max-width: 800px)").matches) toggle.focus();
}

function fillSettings() {
  const cfg = dashboard.settings;
  for (const k of ["qb_url", "qb_user", "save_path", "interval"]) settingsForm.elements[k].value = cfg[k];
  for (const k of ["api_key", "qb_pass"]) settingsForm.elements[k].value = "";
  settingsForm.elements.api_key.placeholder = cfg.has_key ? "已保存，留空沿用" : "填写站点签发的密钥";
  settingsForm.elements.api_key.required = !cfg.has_key;
  settingsForm.elements.qb_pass.placeholder = cfg.has_pass ? "同一地址与用户名可留空沿用" : "";
  byId("settings-msg").textContent = "";
  drawAgents();
}

function drawAgents() {
  if (!dashboard) return;
  byId("mcp-address").textContent = "http://" + window.location.hostname + ":" + dashboard.mcp_port + "/mcp";
  const list = byId("agent-token-list");
  list.replaceChildren();
  if (!dashboard.agent_tokens.length) list.append(node("p", "还没有 Agent 令牌。", "empty"));
  for (const token of dashboard.agent_tokens) {
    const row = node("article", null, "directory-item");
    const details = node("div", null, "directory-details");
    details.append(node("strong", token.name), node("span", token.last_used ? "最近使用 " + timeLabel(token.last_used) : "尚未使用", "meta"));
    const revoke = makeButton("撤销", "sub-action");
    revoke.onclick = async () => {
      if (!(await confirmAction("撤销 Agent 令牌", "撤销「" + token.name + "」的令牌后，该 Agent 将无法继续访问。", "撤销令牌"))) return;
      revoke.disabled = true;
      try { const result = await api("agent-token", {action: "revoke", id: token.id}); await refreshDashboard(); notify(result.message); }
      catch (e) { notify(e.message); }
      finally { revoke.disabled = false; }
    };
    row.append(details, revoke);
    list.append(row);
  }
  const audit = byId("agent-audit-list");
  audit.replaceChildren();
  if (!dashboard.agent_audit.length) audit.append(node("p", "还没有调用记录。", "empty"));
  const names = {search_series: "搜索作品", list_directories: "查看目录", list_subscriptions: "查看订阅",
    create_subscription: "创建订阅", pause_subscription: "暂停订阅", resume_subscription: "恢复订阅"};
  for (const item of dashboard.agent_audit) {
    const row = node("article", null, "directory-item");
    const details = node("div", null, "directory-details");
    details.append(node("strong", item.name + " · " + (names[item.operation] || item.operation)),
      node("span", [timeLabel(item.created), item.success ? "成功" : "未完成", item.target].filter(Boolean).join(" · "), "meta"));
    row.append(details); audit.append(row);
  }
}

function timeLabel(seconds) {
  return new Date(seconds * 1000).toLocaleString("zh-CN", {
    month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false
  });
}

function resolutionLabel(value) {
  if (value === "2160p") return "4K（2160p）";
  if (value === "__unlabeled__") return "未标注清晰度";
  return value;
}

function subButton(text, action, sub) {
  const button = makeButton(text, "sub-action");
  button.onclick = async () => {
    if (action === "remove" && !(await confirmAction("移除订阅", "移除《" + sub.title + "》的这季订阅？下载记录会保留。", "移除订阅"))) return;
    button.disabled = true;
    try { await api("subscription", {id: sub.id, action}); await refreshDashboard(); }
    catch (e) { notify(e.message); }
    finally { button.disabled = false; }
  };
  return button;
}

function drawHome() {
  const d = dashboard;
  const schedule = !d.configured ? "请先配置站点与下载器。" : d.running ? "正在检查订阅…" :
    "每 " + d.settings.interval + " 分钟检查" + (d.next_check ? " · 下次 " + timeLabel(d.next_check) : "");
  byId("schedule").textContent = schedule;
  byId("check").disabled = !d.configured || !d.subscriptions.some((s) => s.active) || d.running;
  byId("sub-count").textContent = d.subscriptions.length;
  const subs = byId("subscriptions");
  subs.replaceChildren();
  if (!d.subscriptions.length) subs.append(node("p", "还没有订阅。添加一部剧，选择从哪一集开始追。", "empty"));
  for (const sub of d.subscriptions) {
    const row = node("article", null, "sub");
    const top = node("div", null, "sub-top");
    top.append(node("h3", sub.title), node("span", "第 " + sub.season + " 季", "meta"));
    const retrying = sub.failed && sub.retry_count > 0 && sub.retry_count < 3;
    const state = !sub.active ? "已暂停" : retrying ? "等待重试" : sub.failed ? "检查异常" : sub.quality_warning ? "清晰度待处理" : "追更中";
    const stateClass = !sub.active || retrying ? "muted" : sub.failed || sub.quality_warning ? "issue" : "active";
    top.append(node("span", state, "chip " + stateClass));
    const start = sub.start_ep === null ? "正在核对起始集" : "从第 " + sub.start_ep + " 集起";
    let quality;
    if (sub.resolution_mode === "consistent") {
      const preferences = sub.resolution ? sub.resolution.split(",").filter(Boolean).map(resolutionLabel).join(" > ") : "不限";
      const locked = resolutionLabel(sub.locked_resolution);
      quality = locked ? "整季锁定 " + locked : "清晰度偏好 " + preferences + " · 等起始集确定";
    } else quality = sub.resolution ? "清晰度 " + sub.resolution : "清晰度不限";
    row.append(top, node("p", [start, quality, "已确认 " + sub.queued + " 集"].join(" · "), "meta"));
    if (sub.quality_warning) row.append(warningMessage(sub.quality_warning));
    row.append(node("p", sub.save_path, "path"),
      node("p", (sub.checked ? timeLabel(sub.checked) + " · " : "") + sub.note, "meta"));
    const actions = node("div", null, "sub-actions");
    actions.append(subButton(sub.active ? "暂停" : "继续追更", sub.active ? "pause" : "resume", sub), subButton("移除", "remove", sub));
    row.append(actions); subs.append(row);
  }
  const history = byId("history");
  history.replaceChildren();
  if (!d.history.length) history.append(node("p", "有新集提交给下载器后，记录会出现在这里。", "empty"));
  const states = {pending: "待确认", sent: "已提交", existing: "下载器已有"};
  for (const job of d.history) {
    const row = node("article", null, "record");
    const top = node("div", null, "record-top");
    top.append(node("span", states[job.state], "state " + (job.state === "pending" ? "pending" : "")),
      node("strong", job.title + " · 第 " + job.season + " 季 · 第 " + job.label + " 集"),
      node("span", timeLabel(job.updated), "stamp"));
    row.append(top, node("p", job.release_name, "release"), node("p", job.actual_path || job.save_path, "path"));
    if (job.actual_path && job.actual_path !== job.save_path) row.append(node("p", "订阅指定目录 " + job.save_path, "meta"));
    if (job.layout_warning) row.append(warningMessage(job.layout_warning));
    history.append(row);
  }
}

function resetDirectoryForm() {
  editingDirectoryId = null;
  directoryForm.reset();
  byId("directory-form-title").textContent = "添加下载目录";
  byId("directory-submit").textContent = "添加目录";
  byId("directory-cancel").hidden = true;
  byId("directory-msg").textContent = "";
}

function drawDirectories() {
  const list = byId("directory-list");
  list.replaceChildren();
  const directories = dashboard?.directories || [];
  if (!directories.length) {
    list.append(node("p", "还没有保存的目录。添加后，可在新建订阅时选择。", "empty"));
    return;
  }
  for (const directory of directories) {
    const row = node("article", null, "directory-item");
    const details = node("div", null, "directory-details");
    details.append(node("strong", directory.name), node("span", directory.path, "path"));
    const actions = node("div", null, "sub-actions");
    const edit = makeButton("编辑", "sub-action");
    edit.onclick = () => {
      editingDirectoryId = directory.id;
      directoryForm.elements.name.value = directory.name;
      directoryForm.elements.path.value = directory.path;
      byId("directory-form-title").textContent = "编辑下载目录";
      byId("directory-submit").textContent = "保存修改";
      byId("directory-cancel").hidden = false;
      byId("directory-msg").textContent = "";
      directoryForm.elements.name.focus();
    };
    const remove = makeButton("删除", "sub-action");
    remove.onclick = async () => {
      if (!(await confirmAction("删除目录", "删除目录预设《" + directory.name + "》？已有订阅和已提交任务的保存路径不会改变。", "删除目录"))) return;
      remove.disabled = true;
      try {
        const result = await api("directory", {action: "delete", id: directory.id});
        if (editingDirectoryId === directory.id) resetDirectoryForm();
        await refreshDashboard();
        notify(result.message);
      } catch (e) { notify(e.message); }
      finally { remove.disabled = false; }
    };
    actions.append(edit, remove);
    row.append(details, actions);
    list.append(row);
  }
}

async function refreshDashboard() {
  const previousWarnings = dashboard ? new Map(dashboard.subscriptions.map((s) => [s.id, s.quality_warning])) : null;
  const d = await api("dashboard");
  dashboard = d;
  drawHome();
  drawDirectories();
  drawAgents();
  if (previousWarnings && !document.hidden && !dialog.open && !confirmDialog.open && view === "home") {
    const changed = d.subscriptions.find((s) => s.quality_warning && s.quality_warning !== previousWarnings.get(s.id));
    if (changed) notify(changed.title + "：" + changed.quality_warning);
  }
}

async function enter() {
  await refreshDashboard();
  loginPage.hidden = true;
  shell.hidden = false;
  switchView(dashboard.configured ? "home" : "settings");
}

byId("login-form").onsubmit = async (event) => {
  event.preventDefault();
  const button = event.target.querySelector("wa-button");
  button.disabled = true;
  byId("login-error").textContent = "";
  try {
    await api("login", {password: byId("password").value, remember: byId("remember").checked});
    byId("password").value = "";
    await enter();
  } catch (e) { byId("login-error").textContent = e.message; }
  finally { button.disabled = false; }
};

byId("logout").onclick = async () => {
  try { await api("logout", {}); showLogin(); }
  catch (e) { notify(e.message); }
};
byId("nav-toggle").onclick = () => {
  const nav = byId("main-nav");
  if (nav.classList.contains("is-open")) { closeMobileNav(true); return; }
  nav.classList.add("is-open");
  byId("nav-backdrop").classList.add("is-open");
  document.body.classList.add("mobile-nav-open");
  document.querySelector(".workspace").inert = true;
  byId("nav-toggle").setAttribute("aria-expanded", "true");
  setTimeout(() => {
    if (nav.classList.contains("is-open") && !nav.contains(document.activeElement)) byId("nav-close").focus();
  }, 220);
};
byId("nav-close").onclick = () => closeMobileNav(true);
byId("nav-backdrop").onclick = () => closeMobileNav(true);
document.addEventListener("keydown", (event) => {
  const nav = byId("main-nav");
  if (!nav.classList.contains("is-open")) return;
  if (event.key === "Escape") { event.preventDefault(); closeMobileNav(true); return; }
  if (event.key !== "Tab") return;
  const items = [...nav.querySelectorAll("wa-button:not([disabled])")];
  if (event.shiftKey && document.activeElement === items[0]) { event.preventDefault(); items[items.length - 1].focus(); }
  else if (!event.shiftKey && document.activeElement === items[items.length - 1]) { event.preventDefault(); items[0].focus(); }
});
window.matchMedia("(max-width: 800px)").addEventListener("change", (event) => {
  if (!event.matches) closeMobileNav();
});
byId("nav-home").onclick = () => switchView("home");
byId("nav-parameters").onclick = () => switchView("parameters");
byId("nav-settings").onclick = () => switchView("settings");
settingsForm.onsubmit = async (event) => {
  event.preventDefault();
  const button = byId("save-settings");
  button.disabled = true;
  byId("settings-msg").textContent = "正在验证站点和下载器…";
  try {
    const response = await api("settings", Object.fromEntries(new FormData(settingsForm)));
    await refreshDashboard();
    settingsForm.elements.api_key.value = settingsForm.elements.qb_pass.value = "";
    switchView("home"); notify(response.message);
  } catch (e) { byId("settings-msg").textContent = e.message; }
  finally { button.disabled = false; }
};
directoryForm.onsubmit = async (event) => {
  event.preventDefault();
  const button = byId("directory-submit");
  const data = Object.fromEntries(new FormData(directoryForm));
  data.action = editingDirectoryId ? "update" : "add";
  if (editingDirectoryId) data.id = editingDirectoryId;
  button.disabled = true;
  byId("directory-msg").textContent = "正在保存…";
  try {
    const result = await api("directory", data);
    resetDirectoryForm();
    await refreshDashboard();
    notify(result.message);
  } catch (e) { byId("directory-msg").textContent = e.message; }
  finally { button.disabled = false; }
};
byId("directory-cancel").onclick = resetDirectoryForm;
passwordForm.onsubmit = async (event) => {
  event.preventDefault();
  const button = passwordForm.querySelector("wa-button[type=submit]");
  const data = Object.fromEntries(new FormData(passwordForm));
  button.disabled = true;
  byId("password-msg").textContent = "正在更新管理密码…";
  try {
    const result = await api("password", data);
    passwordForm.reset();
    byId("password-msg").textContent = result.message;
  } catch (e) { byId("password-msg").textContent = e.message; }
  finally { button.disabled = false; }
};
agentTokenForm.onsubmit = async (event) => {
  event.preventDefault();
  if (!byId("agent-token-once").hidden) { notify("请先保存并关闭当前令牌"); return; }
  const button = byId("agent-token-submit");
  button.disabled = true;
  byId("agent-token-msg").textContent = "";
  try {
    const result = await api("agent-token", {action: "create", name: agentTokenForm.elements.name.value});
    agentTokenForm.reset();
    byId("agent-token-value").value = result.token;
    byId("agent-token-once").hidden = false;
    await refreshDashboard();
    byId("agent-token-msg").textContent = result.message;
  } catch (e) { byId("agent-token-msg").textContent = e.message; }
  finally { button.disabled = false; }
};
byId("agent-token-copy").onclick = async () => {
  const field = byId("agent-token-value");
  field.focus(); field.select();
  try {
    if (navigator.clipboard && window.isSecureContext) await navigator.clipboard.writeText(field.value);
    else if (!document.execCommand("copy")) throw new Error("copy unavailable");
    notify("令牌已复制");
  } catch { notify("请手动复制已选中的令牌"); }
};
byId("agent-token-close").onclick = () => {
  byId("agent-token-value").value = "";
  byId("agent-token-once").hidden = true;
  byId("agent-token-msg").textContent = "";
};
byId("check").onclick = async () => {
  byId("check").disabled = true;
  try { const r = await api("check", {}); notify(r.message); await refreshDashboard(); }
  catch (e) { notify(e.message); byId("check").disabled = false; }
};

function modeChanged() {
  const future = byId("mode").value === "future";
  byId("start-label").hidden = future;
  subForm.elements.start.disabled = future;
  byId("mode-hint").textContent = future ? "以订阅时站内已发布的最高集数为起点，追踪之后的集数。" :
    "将补齐指定集及之后站内可用的版本，并继续追更新。";
}
byId("mode").onchange = modeChanged;
function seriesFolderPath(parent, title) {
  const folder = Array.from(String(title || "未命名剧集")
    .replace(/[\\/:*?"<>|\x00-\x1f\x7f]/g, "_")
    .replace(/\s+/g, " ").trim().replace(/^\.+|\.+$/g, "")).slice(0, 100).join("") || "未命名剧集";
  const base = String(parent || "").replace(/\/+$/, "");
  return (base || "") + "/" + folder;
}
function choose(item) {
  chosen = item;
  byId("finder").hidden = true;
  subForm.hidden = false;
  subForm.reset();
  const hasSeason = Number.isInteger(item.season) && item.season >= 0;
  subForm.elements.season.value = hasSeason ? item.season : "";
  byId("season").toggleAttribute("readonly", hasSeason);
  byId("season").setAttribute("label", hasSeason ? "季号（已识别）" : "季号（请确认）");
  byId("season-hint").hidden = false;
  byId("season-hint").textContent = hasSeason
    ? "季号来自 COLAPT 搜索结果，订阅会跟踪这一季。"
    : "搜索结果未标注季号，请根据站点条目信息填写。不会默认按第 1 季处理。";
  const picker = byId("directory-picker");
  picker.replaceChildren();
  const defaultOption = node("wa-option", "默认目录 · " + dashboard.settings.save_path);
  defaultOption.setAttribute("value", "__default__");
  defaultOption.dataset.path = dashboard.settings.save_path;
  picker.append(defaultOption);
  for (const directory of dashboard.directories || []) {
    const option = node("wa-option", directory.name + " · " + directory.path);
    option.setAttribute("value", "dir-" + directory.id);
    option.dataset.path = directory.path;
    picker.append(option);
  }
  const customOption = node("wa-option", "自定义本次路径…");
  customOption.setAttribute("value", "__custom__");
  picker.append(customOption);
  picker.value = "__default__";
  subForm.elements.save_path.value = seriesFolderPath(dashboard.settings.save_path, item.title);
  byId("chosen-title").textContent = item.title;
  byId("chosen-meta").textContent = [item.year || "年份未标注", hasSeason ? "第 " + item.season + " 季" : "季号未标注", item.id,
    item.episodes ? "共 " + item.episodes + " 集" : "总集数待定"].join(" · ");
  byId("sub-error").textContent = "";
  modeChanged();
}
byId("directory-picker").onchange = (event) => {
  const picker = event.currentTarget;
  const option = [...picker.querySelectorAll("wa-option")].find((candidate) => candidate.value === picker.value);
  if (!option) return;
  if (option.value !== "__custom__") {
    subForm.elements.save_path.value = seriesFolderPath(option.dataset.path || "", chosen?.title);
  }
  else subForm.elements.save_path.focus();
};
subForm.elements.save_path.oninput = () => { byId("directory-picker").value = "__custom__"; };
async function search(term, page) {
  const generation = ++searchGeneration;
  byId("search-msg").textContent = "正在搜索…";
  byId("results").replaceChildren(); byId("pager").hidden = true;
  try {
    const results = await api("search", {query: term, page});
    if (generation !== searchGeneration) return;
    searchTerm = term; pageNumber = page;
    byId("search-msg").textContent = results.items.length ? "选择要追的作品" : "本页没有可订阅的电视剧或番剧。";
    for (const item of results.items) {
      const button = makeButton(null, "result", "plain");
      button.append(node("strong", item.title), node("span", [item.year, item.original_title,
        item.season !== null ? "第 " + item.season + " 季" : "", item.id].filter(Boolean).join(" · ")));
      button.onclick = () => choose(item); byId("results").append(button);
    }
    byId("pager").hidden = results.pages < 2;
    byId("page-number").textContent = page + " / " + results.pages;
    byId("prev").disabled = page <= 1; byId("next").disabled = page >= results.pages;
  } catch (e) { if (generation === searchGeneration) byId("search-msg").textContent = e.message; }
}
byId("add").onclick = () => {
  if (!dashboard.configured) { switchView("settings"); return; }
  searchGeneration++;
  byId("finder").hidden = false; subForm.hidden = true; byId("pager").hidden = true;
  byId("results").replaceChildren(); byId("query").value = "";
  byId("search-msg").textContent = "从 COLAPT 搜索你要追的电视剧或番剧。";
  dialog.open = true;
};
dialog.addEventListener("wa-after-show", () => byId("query").focus());
byId("back").onclick = () => { byId("finder").hidden = false; subForm.hidden = true; };
byId("search-form").onsubmit = (e) => { e.preventDefault(); search(byId("query").value.trim(), 1); };
byId("prev").onclick = () => search(searchTerm, pageNumber - 1);
byId("next").onclick = () => search(searchTerm, pageNumber + 1);
subForm.onsubmit = async (e) => {
  e.preventDefault();
  const button = subForm.querySelector("wa-button[type=submit]");
  button.disabled = true;
  const formData = new FormData(subForm);
  const data = Object.fromEntries(formData);
  data.resolutions = formData.getAll("resolutions");
  data.media_id = chosen.id; data.start = byId("mode").value === "future" ? null : data.start;
  try {
    const result = await api("subscribe", data);
    dialog.open = false; notify(result.message); await refreshDashboard();
  } catch (err) { byId("sub-error").textContent = err.message; }
  finally { button.disabled = false; }
};

setInterval(async () => {
  if (refreshing || document.hidden || shell.hidden || dialog.open || confirmDialog.open || view !== "home") return;
  refreshing = true;
  try { await refreshDashboard(); }
  catch (e) { if (dashboard) byId("schedule").textContent = e.message; }
  finally { refreshing = false; }
}, 4000);
(async () => {
  try { if ((await api("session")).authenticated) await enter(); else showLogin(); }
  catch (e) { showLogin(); byId("login-error").textContent = e.message; }
})();
