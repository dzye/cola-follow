"use strict";

const byId = (id) => document.getElementById(id);
const svgNamespace = "http://www.w3.org/2000/svg";
const iconParts = {
  folder: [["path", {d: "M3 6a2 2 0 0 1 2-2h5l2 3h7a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2Z"}]],
  warning: [
    ["path", {d: "m10.3 3.86-8.1 14a2 2 0 0 0 1.73 3h16.14a2 2 0 0 0 1.73-3l-8.07-14a2 2 0 0 0-3.46 0Z"}],
    ["path", {d: "M12 9v4M12 17h.01"}]
  ]
};
const loginPage = byId("login");
const shell = byId("shell");
const dialog = byId("dialog");
const folderDialog = byId("folder-dialog");
const confirmDialog = byId("confirm-dialog");
const cleanupDialog = byId("cleanup-dialog");
const moveDialog = byId("move-dialog");
const moveForm = byId("move-form");
const movePath = byId("move-path");
const movePreview = byId("move-preview");
const cleanupForm = byId("cleanup-form");
const settingsForm = byId("settings-form");
const passwordForm = byId("password-form");
const agentTokenForm = byId("agent-token-form");
const subForm = byId("subscribe-form");
const startModes = {
  future: {label: "只追后续更新", hint: "如果订阅时站内已更新到第 12 集，将从第 13 集开始追更。"},
  latest: {label: "含订阅时最新集", hint: "如果订阅时站内已更新到第 12 集，首次检查就会尝试下载第 12 集，之后继续追更。"},
  from: {label: "指定起始集", hint: "从填写的这一集开始补齐已发布的集数，之后继续追更。"}
};
const directoryForm = byId("directory-form");
let dashboard, chosen, view = "home", pageNumber = 1, searchTerm = "";
let editingDirectoryId = null;
let searchPosition = null;
let toastTimer, refreshing = false, searchGeneration = 0, confirmationResolve = null;

function node(tag, value, className) {
  const result = document.createElement(tag);
  if (value !== null && value !== undefined) result.textContent = value;
  if (className) result.className = className;
  return result;
}

function speedLabel(bytes) {
  if (!Number.isFinite(bytes) || bytes < 0) return "";
  if (bytes < 1024) return bytes.toFixed(0) + " B/s";
  if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + " KiB/s";
  return (bytes / (1024 * 1024)).toFixed(1) + " MiB/s";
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

function setDisclosure(button, expanded) {
  byId(button.getAttribute("aria-controls")).hidden = !expanded;
  button.setAttribute("aria-expanded", String(expanded));
}

for (const button of document.querySelectorAll("wa-button.disclosure")) {
  button.onclick = () => setDisclosure(button, button.getAttribute("aria-expanded") !== "true");
}

function formMessage(id, text, failed = false) {
  const status = byId(id);
  status.classList.toggle("failed", failed);
  status.textContent = text;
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

function confirmAction(title, message, acceptLabel = "确认", {affected = [], extend = false} = {}) {
  if (confirmationResolve) finishConfirmation(false);
  confirmDialog.setAttribute("label", title);
  byId("confirm-message").textContent = message;
  const items = byId("confirm-items");
  items.hidden = !affected.length;
  items.replaceChildren(...affected.map((item) => node("p", [
    "第 " + item.label + " 集", item.name, fileSize(item.size),
    item.protection || (!item.due_at ? "等待确认" : item.due_at * 1000 <= Date.now() ? "已到期" : cleanupTime(item.due_at) + " 到期")
  ].filter(Boolean).join(" · "), "meta")));
  byId("extend-days").hidden = !extend;
  if (extend) byId("extend-days").value = "7";
  byId("confirm-accept").textContent = acceptLabel;
  return new Promise((resolve) => {
    confirmationResolve = resolve;
    confirmDialog.open = true;
  });
}

byId("confirm-cancel").onclick = () => finishConfirmation(false);
byId("confirm-accept").onclick = () => {
  const days = byId("extend-days");
  if (days.hidden || days.reportValidity()) finishConfirmation(true);
};
confirmDialog.addEventListener("wa-hide", () => {
  if (confirmationResolve) {
    const resolve = confirmationResolve;
    confirmationResolve = null;
    resolve(false);
  }
});

function showLogin() {
  closeMobileNav(false);
  if (folderDialog.open) folderDialog.open = false;
  if (dialog.open) dialog.open = false;
  if (cleanupDialog.open) cleanupDialog.open = false;
  if (moveDialog.open) moveDialog.open = false;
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
  window.scrollTo(0, 0);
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
  formMessage("settings-msg", "");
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

function setRowText(element, text) {
  const value = String(text ?? "");
  if (element.textContent !== value) element.textContent = value;
  if (element.hidden !== !value) element.hidden = !value;
}

function setRowWarning(warning, message) {
  warning.hidden = !message;
  if (warning.lastChild.data !== (message || "")) warning.lastChild.data = message || "";
}

// Keep the same controls and text nodes across polls, including when a new item is prepended.
function keyedList(id, emptyMessage, createView) {
  const list = byId(id);
  const empty = node("p", emptyMessage, "empty");
  const views = new Map();
  return (items) => {
    const ids = new Set(items.map((item) => item.id));
    for (const [key, view] of views) {
      if (!ids.has(key)) { view.row.remove(); views.delete(key); }
    }
    if (!items.length) {
      if (!empty.isConnected) list.append(empty);
      return;
    }
    empty.remove();
    let next = null;
    for (let i = items.length - 1; i >= 0; i--) {
      const item = items[i];
      if (!views.has(item.id)) views.set(item.id, createView(item.id));
      const view = views.get(item.id);
      view.update(item);
      if (!view.row.isConnected || view.row.nextElementSibling !== next) list.insertBefore(view.row, next);
      next = view.row;
    }
  };
}

function fileSize(bytes) {
  if (!Number.isFinite(bytes) || bytes < 0) return "";
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  let unit = 0;
  while (bytes >= 1024 && unit < units.length - 1) { bytes /= 1024; unit++; }
  return bytes.toLocaleString("zh-CN", {maximumFractionDigits: 2}) + " " + units[unit];
}

function cleanupTime(seconds) {
  return new Date(seconds * 1000).toLocaleString("zh-CN", {
    year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false
  });
}

function cleanupSummary(policy) {
  if (!policy?.days) return "";
  return ["每集保留 " + policy.days + " 天", policy.keep && "保留最新 " + policy.keep + " 集",
    policy.seed_hours && "做种至少 " + policy.seed_hours + " 小时",
    policy.next_at && "下次到期 " + cleanupTime(policy.next_at),
    policy.planned_bytes && "计划清理 " + fileSize(policy.planned_bytes)].filter(Boolean).join(" · ");
}

function cleanupFields(root, history) {
  root.append(byId("cleanup-fields").content.cloneNode(true));
  const days = root.querySelector(".cleanup-days");
  const custom = root.querySelector(".cleanup-custom");
  const keep = root.querySelector(".cleanup-keep");
  const seed = root.querySelector(".cleanup-seed");
  const options = root.querySelector(".cleanup-options");
  const hint = root.querySelector(".cleanup-hint");
  let hasHistory = false;
  function update() {
    custom.hidden = custom.disabled = days.value !== "custom";
    options.hidden = keep.disabled = seed.disabled = days.value === "0";
    hint.hidden = !hint.textContent || options.hidden;
    if (history) {
      history.hidden = options.hidden || !hasHistory || !dashboard.cleanup_ready;
      if (history.hidden) history.checked = false;
    }
  }
  days.onchange = update;
  return {
    reset(policy = {days: 30}, items = []) {
      const preset = [...days.querySelectorAll("wa-option")].some((option) => option.value === String(policy.days));
      days.value = preset ? String(policy.days) : "custom";
      custom.value = preset ? "" : String(policy.days);
      keep.value = String(policy.keep || 0);
      seed.value = String(policy.seed_hours || 0);
      setRowText(hint, dashboard.cleanup_ready ? "" : dashboard.cleanup_hint || "下载目录未就绪。设置可以保存，完成只读挂载前不会清理文件。");
      if (history) {
        history.checked = false;
        hasHistory = items.some((item) => item.cleanup?.eligible_history);
      }
      update();
    },
    read() {
      if (days.value === "0") return {days: 0, keep: 0, seed_hours: 0};
      const value = Number(days.value === "custom" ? custom.value : days.value);
      if (!Number.isInteger(value) || value < 1 || value > 3650) throw new Error("请填写 1 至 3650 之间的整数天数。");
      return {days: value, keep: Number(keep.value), seed_hours: Number(seed.value)};
    }
  };
}

const newCleanup = cleanupFields(byId("new-cleanup"));
const editCleanup = cleanupFields(byId("cleanup-settings"), byId("cleanup-history"));
const cleanupStates = {
  unmanaged: "未纳入清理", waiting: "等待下载确认", scheduled: "已计划清理", protected: "暂不清理",
  pinned: "永久保留", blocked: "已跳过", disabled: "自动清理已关闭", deleting: "正在清理",
  deleted: "已清理", unverified: "清理结果待核实"
};
let cleanupSession = null;

function cleanupDetails(c) {
  const parts = [];
  if (c.size) parts.push("文件 " + fileSize(c.size));
  if (c.deleted_at) parts.push(cleanupTime(c.deleted_at));
  if (c.state === "deleted") {
    if (c.freed_bytes > 0) parts.push("可用空间增加 " + fileSize(c.freed_bytes));
    else parts.push("未确认空间增加");
  } else if (c.due_at && !c.pinned && !["disabled", "unverified", "protected"].includes(c.state)) {
    parts.push(cleanupTime(c.due_at) + " 到期");
  }
  return parts.join(" · ");
}

async function jobAction(item, action, button) {
  const c = item.cleanup;
  const sub = dashboard.subscriptions.find((s) => s.id === c.subscription_id);
  if (!sub || sub.move || button.disabled) return;
  const session = cleanupSession;
  const episode = "《" + sub.title + "》第 " + sub.season + " 季第 " + item.label + " 集";
  const data = {id: sub.id, action, job_id: item.id, version: c.version};
  if (action === "retain") {
    if (!(await confirmAction("核对并保留这一集？", [
      episode, "请先确认 qBittorrent 已结束处理上次删除请求，原任务和文件仍在。已发出的删除请求无法撤回。",
      "提交满一分钟后可重新核对。核对通过会解除待核实状态，永久保留这一集，不会再次请求删除。"
    ].join("\n"), "核对并保留"))) return;
  } else if (action === "delete") {
    const message = [episode, (item.actual_path || item.save_path || sub.save_path) + "/" + c.filename, fileSize(c.size),
      "将立即删除 qBittorrent 任务和 NAS 上的对应文件，无法撤销。记录会保留，不会自动补下。"].filter(Boolean).join("\n");
    if (!(await confirmAction("立即删除这一集？", message, "删除任务和文件"))) return;
  } else if (action === "extend") {
    if (!(await confirmAction("延期清理", episode, "确认延期", {extend: true}))) return;
    data.days = Number(byId("extend-days").value);
  } else if (action === "unpin" && !(await confirmAction("取消永久保留？",
    episode + " 将按本季规则清理。已到期的文件可能在下一次检查时被删除。", "取消保留"))) return;
  if (session !== cleanupSession || !dashboard) return;
  button.disabled = true;
  if (session) formMessage("cleanup-msg", action === "delete" ? "正在校验视频内容，请稍候…" : "正在处理…");
  else if (action === "delete") notify("正在核对视频内容，较大的文件需要一些时间。");
  try {
    const response = await api("cleanup", data);
    await refreshDashboard();
    if (session && session === cleanupSession) {
      await loadCleanup(session, false);
      formMessage("cleanup-msg", response.message);
    } else notify(response.message);
  } catch (e) {
    if (session && session === cleanupSession) formMessage("cleanup-msg", e.message, true);
    else notify(e.message);
  } finally { button.disabled = false; }
}

// The dashboard and the full season list share the same per-episode controls.
function cleanupView(row, inDialog) {
  const info = node("p", null, "cleanup-info");
  const reason = node("p", null, "hint");
  const actions = node("div", null, "cleanup-actions");
  row.append(info, reason, actions);
  let current, pin, extend, remove, retain;
  function actionButton(action, label, appearance) {
    const button = makeButton(label, "sub-action", appearance);
    button.dataset.cleanupAction = action;
    button.onclick = () => jobAction(current, button.dataset.cleanupAction, button);
    actions.append(button);
    return button;
  }
  return (item) => {
    current = item;
    const c = item.cleanup;
    const hidden = !c || (!inDialog && ["disabled", "unmanaged"].includes(c.state));
    info.hidden = reason.hidden = actions.hidden = hidden;
    if (hidden) return;
    const state = c.state === "waiting" && item.download?.kind === "complete" ? "等待清理核验" : cleanupStates[c.state];
    const terminal = ["deleted", "deleting", "unverified"].includes(c.state);
    setRowText(info, [!inDialog && terminal ? "" : state, cleanupDetails(c)].filter(Boolean).join(" · "));
    setRowText(reason, c.reason === state ? "" : c.reason);
    reason.classList.toggle("cleanup-issue", c.state === "blocked" || c.state === "unverified");
    const recover = c.state === "unverified";
    actions.hidden = (!recover && (terminal || (!c.can_manage && !c.can_delete))) ||
      !dashboard.subscriptions.some((s) => s.id === c.subscription_id && !s.move);
    if (actions.hidden) return;
    if (!pin) {
      pin = actionButton("pin", "永久保留");
      extend = actionButton("extend", "延期");
      remove = actionButton("delete", "立即删除", "plain");
      retain = actionButton("retain", "核对并保留");
    }
    retain.hidden = !recover;
    pin.dataset.cleanupAction = c.pinned ? "unpin" : "pin";
    setRowText(pin, c.pinned ? "取消保留" : "永久保留");
    pin.hidden = !c.can_manage;
    extend.hidden = !c.can_manage || c.pinned || !c.due_at;
    remove.hidden = !c.can_delete || !dashboard.cleanup_ready || c.pinned;
  };
}

function cleanupItemView(id) {
  const row = node("article", null, "record");
  row.dataset.jobId = id;
  const label = node("strong"), release = node("p", null, "release");
  row.append(label, release);
  const draw = cleanupView(row, true);
  return {row, update(item) {
    setRowText(label, "第 " + item.label + " 集");
    setRowText(release, item.release_name);
    draw(item);
  }};
}
const drawCleanupItems = keyedList("cleanup-items", "本季还没有下载记录。", cleanupItemView);

async function loadCleanup(session, reset) {
  const result = await api("cleanup", {action: "list", id: session.id});
  if (session !== cleanupSession) return;
  if (reset) {
    editCleanup.reset(result.cleanup, result.items);
    cleanupForm.hidden = false;
    byId("cleanup-save").disabled = false;
  }
  setRowText(byId("cleanup-count"), result.items.length);
  setRowText(byId("cleanup-summary"), "当前设置 · " + (cleanupSummary(result.cleanup) || "不自动删除"));
  drawCleanupItems(result.items);
}

async function openCleanup(sub) {
  const session = {id: sub.id};
  cleanupSession = session;
  byId("cleanup-title").textContent = sub.title + " · 第 " + sub.season + " 季";
  cleanupForm.hidden = true;
  byId("cleanup-save").disabled = true;
  byId("cleanup-items").hidden = true;
  setRowText(byId("cleanup-count"), "");
  setRowText(byId("cleanup-summary"), "正在读取清理计划…");
  formMessage("cleanup-msg", "");
  cleanupDialog.open = true;
  try {
    await loadCleanup(session, true);
    if (session === cleanupSession) byId("cleanup-items").hidden = false;
  } catch (e) {
    if (session === cleanupSession) setRowText(byId("cleanup-summary"), e.message);
  }
}

cleanupDialog.addEventListener("wa-hide", (event) => {
  if (event.target === cleanupDialog) cleanupSession = null;
});
cleanupDialog.addEventListener("wa-after-show", (event) => {
  if (event.target !== cleanupDialog) return;
  cleanupDialog.shadowRoot.querySelector('[part~="body"]').scrollTop = 0;
});
byId("cleanup-close").onclick = () => { cleanupDialog.open = false; };
byId("cleanup-save").onclick = () => cleanupForm.requestSubmit();
cleanupForm.onsubmit = async (event) => {
  event.preventDefault();
  const session = cleanupSession;
  const save = byId("cleanup-save");
  if (!session || save.disabled) return;
  save.disabled = true;
  formMessage("cleanup-msg", "");
  try {
    const data = {id: session.id, ...editCleanup.read(), include_history: byId("cleanup-history").checked};
    const preview = await api("cleanup", {...data, action: "preview"});
    if (session !== cleanupSession) return;
    const title = !data.days ? "关闭自动清理？" : data.include_history ? "纳入历史单集？" : "确认清理计划";
    const message = [byId("cleanup-title").textContent, preview.message,
      data.days && !dashboard.cleanup_ready && dashboard.cleanup_hint,
      data.days ? "到期后会删除任务和 NAS 文件，无法撤销。" : "尚未执行的清理将停止。"].filter(Boolean).join("\n");
    if (!(await confirmAction(title, message, "确认保存", preview)) || session !== cleanupSession) return;
    const result = await api("cleanup", {...data, action: "save", token: preview.token});
    if (session === cleanupSession) cleanupDialog.open = false;
    await refreshDashboard();
    notify(result.message || "清理设置已保存");
  } catch (e) {
    if (session === cleanupSession) formMessage("cleanup-msg", e.message, true);
    else notify(e.message);
  } finally {
    if (session === cleanupSession) save.disabled = false;
  }
};

let moveSession = null;
const moveRetention = byId("move-retention");
function retentionMessage(rule, mode) {
  if (!rule?.days) return "本季自动清理已关闭。";
  if (mode === "disable") return "迁移成功后关闭本季自动清理，保留历史和后续下载。";
  if (mode === "keep") return "沿用原到期日。已到期的 qBittorrent 任务和 NAS 文件可能在迁移后立即被删除。";
  return "已纳入清理的剧集从迁移成功起至少再保留 " + rule.days + " 天。延期和永久保留仍然有效。";
}
function updateRetentionHint() {
  const hint = byId("move-retention-hint");
  setRowText(hint, retentionMessage(moveSession.sub.cleanup, moveRetention.value));
  hint.classList.toggle("cleanup-issue", moveRetention.value === "keep");
}
moveRetention.addEventListener("change", () => { if (moveSession) updateRetentionHint(); });

function openMove(sub) {
  moveSession = {sub};
  moveRetention.hidden = !sub.cleanup?.days;
  moveRetention.value = "restart";
  updateRetentionHint();
  byId("move-title").textContent = sub.title + " · 第 " + sub.season + " 季";
  byId("move-source").textContent = sub.save_path;
  setRowText(byId("move-previous"), sub.move ? "上次迁移未完成，目标是 " + sub.move.save_path +
    "。可改选其他目录，或保留原路径将任务迁回。" : "");
  const folder = sub.save_path.split("/").filter((part) => part && part !== ".").pop() || seriesFolderName(sub.title);
  setupDirectoryPicker(byId("move-picker"), movePath, folder, sub.save_path);
  setRowText(byId("move-full-path"), "");
  moveForm.inert = movePreview.disabled = false;
  byId("move-cancel").textContent = "取消";
  formMessage("move-msg", "");
  moveDialog.open = true;
}

function showLongDestination() {
  if (!moveSession) return;
  const input = movePath.shadowRoot.querySelector("input");
  const clipped = input && input.scrollWidth > input.clientWidth && movePath.value !== moveSession.sub.save_path;
  setRowText(byId("move-full-path"), clipped ? "新目录  " + movePath.value : "");
}
new ResizeObserver(showLongDestination).observe(movePath);
function movePathChanged() {
  formMessage("move-msg", "");
  movePath.updateComplete.then(showLongDestination);
}

function moveSummary(sub, plan, mode) {
  const rule = plan.cleanup;
  return [
    sub.title + " · 第 " + sub.season + " 季",
    "原目录  " + plan.source,
    sub.move && "上次目标  " + sub.move.save_path,
    "新目录  " + plan.save_path,
    "本季有 " + plan.total + " 个 qBittorrent 历史任务，需移动 " + (plan.total - plan.already) + " 个。" +
      (plan.already ? plan.already + " 个已在新目录。" : ""),
    plan.external && "另有 " + plan.external + " 个下载器原有任务将留在原处。",
    plan.skipped && "跳过 " + plan.skipped + " 个已清理的任务。",
    (plan.pending ? plan.pending + " 个待提交任务和" : "") + "后续新集将保存到新目录。",
    rule.days && "原清理计划 · " + cleanupSummary(rule),
    rule.days && "已到期 " + rule.overdue + " 集，未来 7 天内到期 " + rule.soon + " 集。" +
      (rule.unknown ? "另有 " + rule.unknown + " 集待核验。" : ""),
    retentionMessage(rule, mode),
    "请确认 qBittorrent 可写入新目录，空间充足且没有同名文件。"
  ].filter(Boolean).join("\n");
}

moveDialog.addEventListener("wa-hide", (event) => {
  if (event.target === moveDialog) moveSession = null;
});
byId("move-cancel").onclick = () => { moveDialog.open = false; };
moveForm.oninput = moveForm.onchange = movePathChanged;
movePreview.onclick = () => moveForm.requestSubmit();
moveForm.onsubmit = async (event) => {
  event.preventDefault();
  const session = moveSession;
  if (!session || movePreview.disabled) return;
  const {sub} = session;
  moveForm.inert = movePreview.disabled = true;
  formMessage("move-msg", "正在核对本季的 qBittorrent 任务…");
  try {
    const retention = moveRetention.value;
    const plan = await api("move", {id: sub.id, action: "preview", save_path: movePath.value, retention});
    if (session !== moveSession) return;
    if (plan.source !== sub.save_path) throw new Error("订阅原目录已更改，请刷新页面后重新选择。");
    formMessage("move-msg", "");
    if (!(await confirmAction("确认迁移目录？", moveSummary(sub, plan, retention), "确认迁移")) || session !== moveSession) return;
    byId("move-cancel").textContent = "关闭";
    formMessage("move-msg", "正在提交迁移…");
    const result = await api("move", {id: sub.id, action: "start", save_path: plan.save_path, retention, token: plan.token});
    if (session === moveSession) moveDialog.open = false;
    await refreshDashboard();
    notify(result.message);
  } catch (e) {
    if (session === moveSession) formMessage("move-msg", e.message, true);
    else if (dashboard) notify(e.message);
  } finally {
    if (session === moveSession) {
      byId("move-cancel").textContent = "取消";
      moveForm.inert = movePreview.disabled = false;
    }
  }
};

const moveActions = ["move", "retry", "abandon"];
function blockedByMove(action, move) {
  return !!move && (move.state !== "failed" || !moveActions.includes(action));
}

function subButton(id, action, label) {
  const button = makeButton(label, "sub-action");
  button.dataset.subAction = action;
  if (moveActions.includes(action)) button.setAttribute("aria-haspopup", "dialog");
  button.onclick = async () => {
    const sub = dashboard?.subscriptions.find((item) => item.id === id);
    if (!sub || button.disabled) return;
    const action = button.dataset.subAction;
    if (action === "manage") return openCleanup(sub);
    if (action === "move") return openMove(sub);
    if (action === "retry" && !(await confirmAction("重试迁移？", [
      sub.title + " · 第 " + sub.season + " 季", "原目录  " + sub.save_path, "新目录  " + sub.move.save_path,
      retentionMessage(sub.cleanup, sub.move.retention),
      "已核对 " + sub.move.done + " / " + sub.move.total + " 个任务。将重新核对 qBittorrent 并继续迁移。"
    ].join("\n"), "重试迁移"))) return;
    if (action === "abandon" && !(await confirmAction("结束迁移并暂停追更？", [
      sub.title + " · 第 " + sub.season + " 季", "订阅将保留原目录  " + sub.save_path,
      "已移至 " + sub.move.save_path + " 的文件会留在原地。qBittorrent 已接收的移动操作不会撤回，历史文件位置以下载器为准。",
      "本季将暂停追更并关闭自动清理。请核对文件位置后再恢复。"
    ].join("\n"), "结束迁移"))) return;
    if (action === "remove" && !(await confirmAction("移除订阅", "移除《" + sub.title + "》的这季订阅？后续清理计划将取消，已下载的文件和记录会保留。", "移除订阅"))) return;
    const focused = document.activeElement === button;
    button.disabled = true;
    button.dataset.busy = "true";
    try {
      const recovery = action === "retry" || action === "abandon";
      const result = recovery
        ? await api("move", {id, action, save_path: sub.move.save_path})
        : await api("subscription", {id, action});
      await refreshDashboard();
      if (recovery) notify(result.message);
      if (action === "pause" && sub.cleanup?.days) notify("已暂停追更。自动清理仍会执行，可在「管理」中关闭。");
    }
    catch (e) { notify(e.message); }
    finally {
      delete button.dataset.busy;
      button.disabled = blockedByMove(action, dashboard?.subscriptions.find((item) => item.id === id)?.move);
      await button.updateComplete;
      if (focused && button.isConnected && document.activeElement === document.body) button.focus({preventScroll: true});
    }
  };
  return button;
}

function subscriptionView(id) {
  const row = node("article", null, "sub");
  row.dataset.subId = id;
  const top = node("div", null, "sub-top");
  const title = node("h3"), season = node("span", null, "meta"), chip = node("span");
  top.append(title, season, chip);
  const details = node("p", null, "meta"), warning = warningMessage("");
  const path = node("p", null, "path"), note = node("p", null, "meta");
  const actions = node("div", null, "sub-actions");
  const toggle = subButton(id, "pause", "暂停");
  const plan = node("p", null, "cleanup-info");
  const moveStatus = node("p", null, "move-status");
  moveStatus.setAttribute("role", "status");
  const retry = subButton(id, "retry", "重试迁移");
  const abandon = subButton(id, "abandon", "结束迁移");
  actions.append(toggle, subButton(id, "manage", "管理"), subButton(id, "move", "迁移目录"),
    retry, abandon, subButton(id, "remove", "移除"));
  row.append(top, details, warning, path, moveStatus, note, plan, actions);

  function update(sub) {
    setRowText(title, sub.title);
    setRowText(season, "第 " + sub.season + " 季");
    const retrying = sub.failed && sub.retry_count > 0 && sub.retry_count < 3;
    const {move} = sub;
    const failed = move?.state === "failed";
    const state = move ? (failed ? "迁移未完成" : "迁移中") :
      !sub.active ? "已暂停" : retrying ? "等待重试" : sub.failed ? "检查异常" : sub.quality_warning ? "清晰度待处理" : "追更中";
    const stateClass = move ? (failed ? "issue" : "active") :
      !sub.active || retrying ? "muted" : sub.failed || sub.quality_warning ? "issue" : "active";
    chip.className = "chip " + stateClass;
    setRowText(chip, state);
    const start = sub.start_ep === null ? "正在核对起始集" : "从第 " + sub.start_ep + " 集起";
    let quality;
    if (sub.resolution_mode === "consistent") {
      const preferences = sub.resolution ? sub.resolution.split(",").filter(Boolean).map(resolutionLabel).join(" > ") : "不限";
      const locked = resolutionLabel(sub.locked_resolution);
      quality = locked ? "整季锁定 " + locked : "清晰度偏好 " + preferences + " · 等起始集确定";
    } else quality = sub.resolution ? "清晰度 " + sub.resolution : "清晰度不限";
    const group = sub.preferred_group ? "优先 " + sub.preferred_group : "优先同一发布组";
    setRowText(details, [startModes[sub.start_mode]?.label, start, quality, group, "已提交 " + sub.queued + " 集"]
      .filter(Boolean).join(" · "));
    setRowWarning(warning, sub.quality_warning);
    setRowText(path, move ? "原目录  " + sub.save_path : sub.save_path);
    setRowText(moveStatus, move ? [
      "迁移至  " + move.save_path, "已核对 " + move.done + " / " + move.total + " 个任务", move.message,
      failed && "可重试，或点「迁移目录」改选路径、迁回原处。"
    ].filter(Boolean).join("\n") : "");
    moveStatus.classList.toggle("failed", failed);
    toggle.dataset.subAction = sub.active ? "pause" : "resume";
    setRowText(toggle, sub.active ? "暂停" : "继续追更");
    for (const button of actions.children) {
      const blocked = blockedByMove(button.dataset.subAction, move);
      button.disabled = !!button.dataset.busy || blocked;
      button.hidden = button === retry || button === abandon ? !failed : failed && blocked;
    }
    setRowText(note, move ? "" : [sub.checked ? timeLabel(sub.checked) : "", sub.note].filter(Boolean).join(" · "));
    const cleanupLabel = move ? "清理暂缓" : dashboard.cleanup_ready ? "自动清理" : "清理未就绪";
    setRowText(plan, sub.cleanup?.days ? cleanupLabel + " · " + cleanupSummary(sub.cleanup) : "");
  }
  return {row, update};
}

const submissionStates = {pending: "待提交", sent: "已提交", existing: "下载器已有"};
const downloadStates = {complete: "已完成", downloading: "下载中", no_seeds: "等待做种",
  waiting: "等待连接", queued: "排队中", stopped: "已停止", checking: "校验中",
  error: "下载异常", missing: "下载器中未找到", unknown: "状态待确认"};

function downloadView(id) {
  const row = node("article", null, "record");
  row.dataset.jobId = id;
  const top = node("div", null, "record-top");
  const badge = node("span"), title = node("strong"), stamp = node("span", null, "stamp");
  top.append(badge, title, stamp);
  const line = node("div", null, "download-progress");
  const track = node("div", null, "download-progress-track");
  track.setAttribute("role", "progressbar");
  track.setAttribute("aria-valuemin", "0"); track.setAttribute("aria-valuemax", "100");
  const fill = node("span", null, "download-progress-fill");
  const value = node("span", null, "download-progress-value");
  track.append(fill);
  line.append(track, value);
  const status = node("p", null, "meta"), note = node("p", null, "meta");
  const release = node("p", null, "release"), file = node("p", null, "path");
  const path = node("p", null, "path"), requested = node("p", null, "path");
  const warning = warningMessage("");
  row.append(top, line, status, note, release, file, path, requested, warning);
  const drawCleanup = cleanupView(row, false);

  function update(job) {
    const cleanupState = job.cleanup?.state;
    const terminal = ["deleted", "deleting", "unverified"].includes(cleanupState);
    const download = terminal ? null : job.download;
    const issue = cleanupState === "unverified" || (!job.reselecting && ["error", "missing"].includes(download?.kind));
    const pending = job.state === "pending" || download?.kind === "no_seeds";
    const state = terminal ? cleanupStates[cleanupState] : job.reselecting ? "正在更换版本" :
      download ? downloadStates[download.kind] : submissionStates[job.state];
    const stateText = state || "状态待确认";
    const stateClass = issue ? "state issue" : job.download_stale ? "state muted" : pending ? "state pending" : "state";
    row.classList.toggle("stale", Boolean(job.download_stale));
    if (badge.textContent !== stateText || badge.className !== stateClass) {
      badge.className = stateClass;
      badge.textContent = stateText;
      if (issue) badge.prepend(icon("warning", "icon warning-icon"));
    }
    setRowText(title, job.title + " · 第 " + job.season + " 季 · 第 " + job.label + " 集");
    setRowText(stamp, timeLabel(job.updated));
    line.hidden = !Number.isFinite(download?.progress);
    if (!line.hidden) {
      const percent = Math.max(0, Math.min(100, download.progress * 100));
      track.setAttribute("aria-label", title.textContent + (job.download_stale ? " 上次下载进度" : " 下载进度"));
      track.setAttribute("aria-valuenow", percent.toFixed(1));
      fill.style.width = percent + "%";
      setRowText(value, percent.toFixed(1) + "%");
    }
    const info = [];
    if (["downloading", "waiting", "no_seeds"].includes(download?.kind) && Number.isFinite(download.speed)) {
      info.push((job.download_stale ? "上次速度：" : "下载速度：") + speedLabel(download.speed));
    }
    if (!terminal && job.download_checked) info.push("下载状态更新于 " + timeLabel(job.download_checked));
    setRowText(status, info.join(" · "));
    setRowText(note, terminal ? "" : job.selection_note);
    setRowText(release, "资源：" + job.release_name);
    setRowText(file, download?.filename ? "视频文件：" + download.filename : "");
    setRowText(path, job.actual_path || job.save_path);
    setRowText(requested, job.actual_path && job.actual_path !== job.save_path ? "订阅指定目录 " + job.save_path : "");
    setRowWarning(warning, terminal ? "" : job.layout_warning);
    drawCleanup(job);
  }
  return {row, update};
}

const drawSubscriptions = keyedList("subscriptions", "还没有订阅。添加一部剧开始追更。", subscriptionView);
const drawHistory = keyedList("history", "有新集提交给下载器后，记录会出现在这里。", downloadView);
const staleWarning = warningMessage("下载器暂未响应。进度和速度来自上次查询，暂无记录的任务无法确认下载状态。");

function drawHome() {
  const d = dashboard;
  const schedule = !d.configured ? "请先配置站点与下载器。" : d.running ? "正在检查订阅…" :
    "每 " + d.settings.interval + " 分钟检查" + (d.next_check ? " · 下次 " + timeLabel(d.next_check) : "");
  setRowText(byId("schedule"), schedule);
  byId("check").disabled = !d.configured || !d.subscriptions.some((s) => s.active && !s.move) || d.running;
  setRowText(byId("sub-count"), d.subscriptions.length);
  byId("selection-rule").hidden = !d.subscriptions.length;
  drawSubscriptions(d.subscriptions);
  drawHistory(d.history);
  if (d.history.some((job) => job.download_stale)) {
    if (!staleWarning.isConnected) byId("history").prepend(staleWarning);
  } else staleWarning.remove();
}

const folderList = byId("folder-list");
const folderAccept = byId("folder-accept");
const folderAppend = byId("folder-append");
const folderUp = byId("folder-up");
// A single NAS directory can contain thousands of shows. Build only the
// first batch of tree items until the user approaches the end of the list.
const folderBatches = new WeakMap();
const folderObserver = new IntersectionObserver((entries) => {
  for (const {target, isIntersecting} of entries) {
    if (!isIntersecting || !target.isConnected) continue;
    folderObserver.unobserve(target);
    folderBatches.get(target)?.();
    folderBatches.delete(target);
  }
}, {root: folderList, rootMargin: "160px 0px"});

function folderItem(name, path) {
  const item = node("wa-tree-item");
  item.dataset.path = path;
  item.lazy = !!path;
  item.append(icon("folder"), node("span", name));
  return item;
}

function fillFolders(parent, names, error = "") {
  parent.lazy = false;
  if (!names.length) {
    const note = node("wa-tree-item", error || "没有子文件夹", "folder-note");
    note.disabled = true;
    parent.append(note);
    return;
  }
  const prefix = parent.dataset.path ? parent.dataset.path + "/" : "";
  function appendBatch(start) {
    const batch = names.slice(start, start + 100).map((name) => folderItem(name, prefix + name));
    parent.append(...batch);
    const next = start + batch.length;
    if (next < names.length) {
      const last = batch[batch.length - 1];
      folderBatches.set(last, () => appendBatch(next));
      folderObserver.observe(last);
    }
  }
  appendBatch(0);
}

function folderPath(root, path) {
  return path ? root + "/" + path : root;
}

function seriesFolderName(title) {
  return Array.from(String(title || "未命名剧集")
    .replace(/[\\/:*?"<>|\x00-\x1f\x7f]/g, "_")
    .replace(/\s+/g, " ").trim().replace(/^\.+|\.+$/g, "")).slice(0, 100).join("") || "未命名剧集";
}

function seriesFolderPath(parent, folder) {
  return folderPath(parent.replace(/\/+$/, ""), folder);
}

function setupDirectoryPicker(picker, input, folder, initialPath = "") {
  picker.dataset.folder = folder;
  picker.replaceChildren();
  const preset = (name, path, value) => {
    const option = node("wa-option", name + " · " + path);
    option.setAttribute("value", value);
    option.dataset.path = path;
    picker.append(option);
  };
  preset("默认目录", dashboard.settings.save_path, "__default__");
  for (const directory of dashboard.directories || []) {
    preset(directory.name, directory.path, "dir-" + directory.id);
  }
  const customOption = node("wa-option", input === movePath ? "自定义" : "自定义本次路径…");
  customOption.setAttribute("value", "__custom__");
  picker.append(customOption);
  picker.value = initialPath ? "__custom__" : "__default__";
  input.value = initialPath || seriesFolderPath(dashboard.settings.save_path, folder);
  picker.onchange = () => {
    const option = [...picker.querySelectorAll("wa-option")].find((candidate) => candidate.value === picker.value);
    if (!option) return;
    if (option.value === "__custom__") input.focus();
    else input.value = seriesFolderPath(option.dataset.path, folder);
  };
  input.oninput = () => { picker.value = "__custom__"; };
}

function drawFolderStart() {
  const enabled = dashboard.folder_browsing;
  byId("folder-start-path").textContent = enabled
    ? folderPath(dashboard.folder_root, dashboard.folder_start) : "尚未在 Docker 中授权文件夹";
  byId("folder-start-edit").textContent = enabled ? "更改起点" : "配置说明";
}

async function openFolders(input, start = dashboard.folder_start) {
  const settingStart = input === null;
  const picker = input === movePath ? byId("move-picker") :
    input === subForm.elements.save_path ? byId("directory-picker") : null;
  const enabled = dashboard.folder_browsing;
  folderDialog.setAttribute("label", !enabled ? "配置 NAS 目录浏览" : settingStart ? "选择 NAS 浏览起点" : "选择 NAS 文件夹");
  byId("folder-setup").hidden = enabled;
  folderDialog.querySelector(".folder-tools").hidden = !enabled;
  folderUp.hidden = !start;
  folderDialog.querySelector(".folder-tools .hint").textContent = settingStart
    ? "起点只影响目录浏览。要看到更上层的文件夹，请在 Docker 中调整只读挂载。" : "点箭头展开，点名称选中。";
  byId("folder-path-label").textContent = settingStart ? "NAS 浏览起点" : "qBittorrent 保存路径";
  byId("folder-preview").hidden = folderAccept.hidden = !enabled;
  folderAppend.hidden = !enabled || !picker;
  folderAppend.textContent = input === movePath ? "在所选目录下追加原文件夹名" : "在所选目录下追加剧名文件夹";
  if (!folderDialog.open) folderAppend.checked = !!picker;
  folderAccept.textContent = settingStart ? "设为起点" : "使用此目录";
  folderAccept.disabled = true;
  byId("folder-cancel").textContent = enabled ? "取消" : "关闭";
  byId("folder-path").textContent = "请选择文件夹";
  formMessage("folder-message", enabled ? "正在读取目录…" : "");
  folderDialog.open = true;
  if (!enabled) return;

  // Refresh and reopen both replace the tree. Ignore late responses from
  // detached trees, including those for a different form.
  const tree = node("wa-tree");
  tree.setAttribute("aria-label", "已授权的 NAS 文件夹");
  folderObserver.disconnect();
  folderList.replaceChildren(tree);
  folderList.scrollTop = 0;
  byId("folder-refresh").onclick = () => openFolders(input, start);
  folderUp.onclick = () => openFolders(input, start.split("/").slice(0, -1).join("/"));
  let selected = null, root, savingStart = false;
  const parentPath = () => folderPath(root, selected.dataset.path);
  const savePath = () => picker && folderAppend.checked ? seriesFolderPath(parentPath(), picker.dataset.folder) : parentPath();
  function preview() {
    if (!selected || !tree.isConnected) return;
    const path = savePath();
    const tooLong = Array.from(path).length > 1024;
    const previewPath = byId("folder-path");
    previewPath.textContent = path;
    previewPath.scrollTop = previewPath.scrollHeight;
    folderAccept.disabled = savingStart || selected.lazy || selected.disabled || tooLong;
    formMessage("folder-message", tooLong ? "保存路径超过 1024 个字符，请选择上级目录。" : "", tooLong);
  }

  tree.addEventListener("wa-lazy-load", async (event) => {
    const item = event.target;
    if (item.dataset.requested) return;
    item.dataset.requested = "true";
    try {
      const listing = await api("folders", {path: item.dataset.path});
      if (!tree.isConnected) return;
      if (listing.root !== root) throw new Error("目录映射已更改，请刷新后重新选择。");
      fillFolders(item, listing.folders);
    } catch (e) {
      if (!tree.isConnected) return;
      item.disabled = true;
      fillFolders(item, [], e.message);
    }
    if (selected === item) preview();
  });
  tree.addEventListener("wa-selection-change", (event) => {
    selected = event.detail.selection[0];
    if (selected?.lazy) selected.expanded = true;
    preview();
  });
  folderAppend.onchange = preview;
  folderAccept.onclick = async () => {
    if (folderAccept.disabled || !tree.isConnected) return;
    if (settingStart) {
      savingStart = true;
      folderAccept.disabled = true;
      try {
        const result = await api("folder-start", {root, path: selected.dataset.path});
        if (!dashboard) return;
        ++dashboardRequest; // Ignore a dashboard poll that began before the save.
        dashboard.folder_root = result.folder_root;
        dashboard.folder_start = result.folder_start;
        drawFolderStart();
        if (tree.isConnected) folderDialog.open = false;
        notify(result.message);
      } catch (e) {
        if (!tree.isConnected) return;
        savingStart = false;
        preview();
        formMessage("folder-message", e.message, true);
      }
      return;
    }
    input.value = savePath();
    if (input === movePath) movePathChanged();
    if (input === directoryForm.elements.path && !directoryForm.elements.name.value?.trim()) {
      directoryForm.elements.name.value = Array.from(parentPath().split("/").pop()).slice(0, 80).join("");
    }
    if (picker) {
      picker.querySelector('[value="__nas__"]')?.remove();
      if (folderAppend.checked) {
        const option = node("wa-option", "NAS · " + parentPath());
        option.setAttribute("value", "__nas__");
        option.dataset.path = parentPath();
        picker.insertBefore(option, picker.lastElementChild);
      }
      picker.value = folderAppend.checked ? "__nas__" : "__custom__";
    }
    folderDialog.open = false;
  };
  try {
    const listing = await api("folders", {path: start});
    if (!tree.isConnected) return;
    root = listing.root;
    if (root !== dashboard.folder_root) throw new Error("目录映射已更改，请重新加载页面。");
    const item = folderItem(folderPath(root, start), start);
    item.expanded = true;
    fillFolders(item, listing.folders);
    tree.append(item);
    formMessage("folder-message", "");
  } catch (e) {
    if (tree.isConnected) {
      const hint = start ? "可返回上一级，或在「参数设置」中更改起点。" : "";
      formMessage("folder-message", [e.message, hint].filter(Boolean).join(" "), true);
    }
  }
}

for (const button of document.querySelectorAll(".folder-field wa-button")) {
  const glyph = icon("folder");
  glyph.slot = "start";
  button.prepend(glyph);
}
byId("browse-default").onclick = () => openFolders(settingsForm.elements.save_path);
byId("browse-preset").onclick = () => openFolders(directoryForm.elements.path);
byId("browse-subscription").onclick = () => openFolders(subForm.elements.save_path);
byId("browse-move").onclick = () => openFolders(movePath);
byId("folder-start-edit").onclick = () => openFolders(null, "");
byId("folder-cancel").onclick = () => { folderDialog.open = false; };
folderDialog.addEventListener("wa-hide", () => {
  folderObserver.disconnect();
  folderList.replaceChildren();
  folderAccept.onclick = folderAppend.onchange = folderUp.onclick = byId("folder-refresh").onclick = null;
});

function resetDirectoryForm() {
  editingDirectoryId = null;
  directoryForm.reset();
  byId("directory-form-title").textContent = "添加目录";
  byId("directory-submit").textContent = "添加目录";
  byId("directory-cancel").hidden = true;
  formMessage("directory-msg", "");
}

function drawDirectories() {
  drawFolderStart();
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
      byId("directory-form-title").textContent = "编辑目录";
      byId("directory-submit").textContent = "保存修改";
      byId("directory-cancel").hidden = false;
      formMessage("directory-msg", "");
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

let dashboardRequest = 0;
async function refreshDashboard() {
  const request = ++dashboardRequest;
  const d = await api("dashboard");
  // A poll started before a subscription change must not overwrite its result.
  if (request !== dashboardRequest) return;
  const previous = dashboard ? new Map(dashboard.subscriptions.map((s) => [s.id, s])) : null;
  dashboard = d;
  drawHome();
  if (view === "parameters") drawDirectories();
  if (view === "settings") drawAgents();
  if (previous && !document.hidden && !dialog.open && !cleanupDialog.open && !moveDialog.open && !confirmDialog.open && view === "home") {
    const moved = d.subscriptions.find((s) => !s.move && previous.get(s.id)?.move?.save_path === s.save_path);
    const changed = d.subscriptions.find((s) => s.quality_warning && s.quality_warning !== previous.get(s.id)?.quality_warning);
    if (moved) notify("《" + moved.title + "》第 " + moved.season + " 季目录迁移完成");
    else if (changed) notify(changed.title + "：" + changed.quality_warning);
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
  formMessage("settings-msg", "正在验证站点和下载器…");
  try {
    const response = await api("settings", Object.fromEntries(new FormData(settingsForm)));
    await refreshDashboard();
    settingsForm.elements.api_key.value = settingsForm.elements.qb_pass.value = "";
    switchView("home"); notify(response.message);
  } catch (e) { formMessage("settings-msg", e.message, true); }
  finally { button.disabled = false; }
};
directoryForm.onsubmit = async (event) => {
  event.preventDefault();
  const button = byId("directory-submit");
  const data = Object.fromEntries(new FormData(directoryForm));
  data.action = editingDirectoryId ? "update" : "add";
  if (editingDirectoryId) data.id = editingDirectoryId;
  button.disabled = true;
  formMessage("directory-msg", "正在保存…");
  try {
    const result = await api("directory", data);
    resetDirectoryForm();
    await refreshDashboard();
    notify(result.message);
  } catch (e) { formMessage("directory-msg", e.message, true); }
  finally { button.disabled = false; }
};
byId("directory-cancel").onclick = resetDirectoryForm;
passwordForm.onsubmit = async (event) => {
  event.preventDefault();
  const button = passwordForm.querySelector("wa-button[type=submit]");
  const data = Object.fromEntries(new FormData(passwordForm));
  button.disabled = true;
  formMessage("password-msg", "正在更新管理密码…");
  try {
    const result = await api("password", data);
    passwordForm.reset();
    formMessage("password-msg", result.message);
  } catch (e) { formMessage("password-msg", e.message, true); }
  finally { button.disabled = false; }
};
agentTokenForm.onsubmit = async (event) => {
  event.preventDefault();
  if (!byId("agent-token-once").hidden) { notify("请先保存并关闭当前令牌"); return; }
  const button = byId("agent-token-submit");
  button.disabled = true;
  formMessage("agent-token-msg", "");
  try {
    const result = await api("agent-token", {action: "create", name: agentTokenForm.elements.name.value});
    agentTokenForm.reset();
    byId("agent-token-value").value = result.token;
    byId("agent-token-once").hidden = false;
    await refreshDashboard();
    formMessage("agent-token-msg", result.message);
  } catch (e) { formMessage("agent-token-msg", e.message, true); }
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
  formMessage("agent-token-msg", "");
};
byId("check").onclick = async () => {
  byId("check").disabled = true;
  try { const r = await api("check", {}); notify(r.message); await refreshDashboard(); }
  catch (e) { notify(e.message); byId("check").disabled = false; }
};

function modeChanged() {
  const mode = byId("mode").value;
  byId("start-label").hidden = mode !== "from";
  subForm.elements.start.disabled = mode !== "from";
  byId("mode-hint").textContent = startModes[mode].hint;
}
byId("mode").onchange = modeChanged;
// The dialog body scrolls independently of the document.
function dialogBody() {
  return dialog.shadowRoot.querySelector('[part~="body"]');
}

function choose(item, button) {
  searchPosition = {button, top: dialogBody().scrollTop};
  chosen = item;
  byId("finder").hidden = true;
  subForm.hidden = false;
  subForm.reset();
  byId("mode").value = "future";
  newCleanup.reset();
  const hasSeason = Number.isInteger(item.season) && item.season >= 0;
  subForm.elements.season.value = hasSeason ? item.season : "";
  byId("season").toggleAttribute("readonly", hasSeason);
  byId("season").setAttribute("label", hasSeason ? "季号（已识别）" : "季号（请确认）");
  byId("season-hint").hidden = false;
  byId("season-hint").textContent = hasSeason
    ? "季号来自 COLAPT 搜索结果，订阅会跟踪这一季。"
    : "搜索结果未标注季号，请根据站点条目信息填写。不会默认按第 1 季处理。";
  setupDirectoryPicker(byId("directory-picker"), subForm.elements.save_path, seriesFolderName(item.title));
  byId("chosen-title").textContent = item.title;
  byId("chosen-meta").textContent = [item.year || "年份未标注", hasSeason ? "第 " + item.season + " 季" : "季号未标注", item.id,
    item.episodes ? "共 " + item.episodes + " 集" : "总集数待定"].join(" · ");
  byId("sub-error").textContent = "";
  setDisclosure(byId("layout-help-toggle"), false);
  modeChanged();
  dialogBody().scrollTop = 0;
  byId("chosen-title").focus({preventScroll: true});
}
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
      button.onclick = () => choose(item, button); byId("results").append(button);
    }
    byId("pager").hidden = results.pages < 2;
    byId("page-number").textContent = page + " / " + results.pages;
    byId("prev").disabled = page <= 1; byId("next").disabled = page >= results.pages;
  } catch (e) { if (generation === searchGeneration) byId("search-msg").textContent = e.message; }
}
byId("add").onclick = () => {
  if (!dashboard.configured) { switchView("settings"); return; }
  searchGeneration++;
  searchPosition = null;
  byId("finder").hidden = false; subForm.hidden = true; byId("pager").hidden = true;
  byId("results").replaceChildren(); byId("query").value = "";
  byId("search-msg").textContent = "从 COLAPT 搜索你要追的电视剧或番剧。";
  dialog.open = true;
};
dialog.addEventListener("wa-after-show", (event) => {
  if (event.target !== dialog) return;
  dialogBody().scrollTop = 0;
  byId("query").focus({preventScroll: true});
});
byId("back").onclick = () => {
  byId("finder").hidden = false;
  subForm.hidden = true;
  dialogBody().scrollTop = searchPosition.top;
  searchPosition.button.focus({preventScroll: true});
};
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
  data.media_id = chosen.id;
  if (data.mode !== "from") data.start = null;
  try {
    data.cleanup = newCleanup.read();
    if (data.cleanup.days) {
      const message = [byId("chosen-title").textContent + " · 第 " + data.season + " 季", cleanupSummary(data.cleanup),
        !dashboard.cleanup_ready && dashboard.cleanup_hint,
        "到期后会删除 qBittorrent 任务和 NAS 上的对应文件，无法撤销。"].filter(Boolean).join("\n");
      if (!(await confirmAction("开启自动清理？", message, "开启并订阅"))) return;
    }
    const result = await api("subscribe", data);
    dialog.open = false; notify(result.message); await refreshDashboard();
  } catch (err) { byId("sub-error").textContent = err.message; }
  finally { button.disabled = false; }
};

setInterval(async () => {
  if (refreshing || document.hidden || shell.hidden || dialog.open || cleanupDialog.open || moveDialog.open || confirmDialog.open || view !== "home") return;
  refreshing = true;
  try { await refreshDashboard(); }
  catch (e) { if (dashboard) byId("schedule").textContent = e.message; }
  finally { refreshing = false; }
}, 4000);
(async () => {
  try { if ((await api("session")).authenticated) await enter(); else showLogin(); }
  catch (e) { showLogin(); byId("login-error").textContent = e.message; }
})();
