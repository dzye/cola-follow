"use strict";

import {initSources} from "./sources.js";
import {initScraper} from "./scraper.js";
import {initSeeding} from "./seeding.js";
import {initSubtitles} from "./subtitles.js";
import {initMovies} from "./movies.js";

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
const detailsDialog = byId("details-dialog");
const moveDialog = byId("move-dialog");
const moveForm = byId("move-form");
const movePath = byId("move-path");
const movePreview = byId("move-preview");
const cleanupForm = byId("cleanup-form");
const settingsForm = byId("settings-form");
const notificationsForm = byId("notifications-form");
const notificationUrl = byId("notifications-url");
const notificationToken = byId("notifications-token");
const notificationEvents = [...notificationsForm.querySelectorAll(".notification-events wa-checkbox")];
const passwordForm = byId("password-form");
const agentTokenForm = byId("agent-token-form");
const subForm = byId("subscribe-form");
const startModes = {
  future: {label: "只追后续更新", hint: "如果订阅时站内已更新到第 12 集，将从第 13 集开始追更。"},
  latest: {label: "含订阅时最新集", hint: "如果订阅时站内已更新到第 12 集，首次检查就会尝试下载第 12 集，之后继续追更。"},
  from: {label: "指定起始集", hint: "从填写的这一集开始补齐已发布的集数，之后继续追更。"}
};
const directoryForm = byId("directory-form");
const mainViews = ["home", "movies", "sources", "downloads", "scraper", "seeding", "parameters", "settings"];
let dashboard, chosen, view = "home", pageNumber = 1, searchTerm = "";
let editingDirectoryId = null, autoDirectoryName = "";
let loginSession = new AbortController(), pendingTokenId = null, settingsDirty = false;
let savedNotificationUrl = "", notificationDirty = false;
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
  if (!dashboard) return;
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

function confirmAction(title, message, acceptLabel = "确认", {affected = [], extend = false, retrackWarning = ""} = {}) {
  if (confirmationResolve) finishConfirmation(false);
  confirmDialog.setAttribute("label", title);
  byId("confirm-message").replaceChildren(message);
  const items = byId("confirm-items");
  items.hidden = !affected.length;
  items.replaceChildren(...affected.map((item) => node("p", [
    "第 " + item.label + " 集", item.name ? folderPath(item.save_path, item.name) : item.save_path, fileSize(item.size),
    item.protection || (!item.due_at ? "等待确认" : item.due_at * 1000 <= Date.now() ? "已到期" : cleanupTime(item.due_at) + " 到期")
  ].filter(Boolean).join(" · "), "meta")));
  byId("extend-days").hidden = !extend;
  byId("retrack-options").hidden = !retrackWarning;
  if (extend) byId("extend-days").value = "7";
  const accept = byId("confirm-accept");
  accept.textContent = acceptLabel;
  accept.onclick = () => {
    // Keep the dialog open between steps, including during touch interactions.
    if (!byId("retrack-options").hidden && byId("retrack-disposition").value === "files") {
      byId("retrack-options").hidden = true;
      confirmDialog.setAttribute("label", "删除原任务和文件？");
      byId("confirm-message").textContent = retrackWarning;
      accept.textContent = "删除并追踪";
      byId("confirm-cancel").focus();
      return;
    }
    const days = byId("extend-days");
    if (days.hidden || days.reportValidity()) finishConfirmation(true);
  };
  return new Promise((resolve) => {
    confirmationResolve = resolve;
    confirmDialog.open = true;
  });
}

byId("confirm-cancel").onclick = () => finishConfirmation(false);
confirmDialog.addEventListener("wa-hide", (event) => {
  if (event.target !== confirmDialog) return;
  if (confirmationResolve) {
    const resolve = confirmationResolve;
    confirmationResolve = null;
    resolve(false);
  }
});

function showLogin() {
  scraper.reset();
  loginSession.abort();
  loginSession = new AbortController();
  ++dashboardRequest;
  ++searchGeneration;
  closeMobileNav(false);
  if (folderDialog.open) folderDialog.open = false;
  if (dialog.open) dialog.open = false;
  if (cleanupDialog.open) cleanupDialog.open = false;
  if (detailsDialog.open) detailsDialog.open = false;
  movies.reset();
  sources.reset();
  subtitles.reset();
  seeding.reset();
  selectSource("all");
  for (const list of Object.values(lists)) list.reset();
  if (moveDialog.open) moveDialog.open = false;
  if (confirmationResolve) finishConfirmation(false);
  shell.hidden = true;
  dashboard = null;
  clearTimeout(toastTimer);
  byId("toast").hidden = true;
  settingsForm.reset();
  settingsDirty = false;
  notificationsForm.reset();
  notificationsForm.hidden = byId("notifications-recent").hidden = true;
  notificationDirty = false;
  savedNotificationUrl = "";
  notificationToken.value = notificationUrl.value = "";
  byId("notifications-history").replaceChildren();
  formMessage("notifications-msg", "");
  passwordForm.reset();
  agentTokenForm.reset();
  resetDirectoryForm();
  clearPendingToken();
  formMessage("password-msg", "");
  formMessage("settings-msg", "");
  loginPage.hidden = false;
  byId("password").focus();
}

async function api(route, data) {
  const {signal} = loginSession;
  const options = data === undefined ? {} : {
    method: "POST", headers: {"Content-Type": "application/json", "X-Cola-Request": "1"},
    body: JSON.stringify(data)
  };
  let response;
  try { response = await fetch("/api/" + route, {...options, signal}); }
  catch { throw new Error("无法连接追剧服务，请检查 NAS 网络"); }
  const value = await response.json().catch(() => null);
  if (signal.aborted) throw new Error("本次登录已结束");
  if (response.status === 401) showLogin();
  if (!value) throw new Error("服务返回异常，请刷新后核对操作结果");
  if (!response.ok) throw new Error(value.error || "请求失败");
  return value;
}

function switchView(name, sourceTarget) {
  view = name;
  closeMobileNav(true);
  for (const section of mainViews) {
    byId(section).hidden = section !== name;
    const button = byId("nav-" + section);
    if (section === name) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  }
  if (name === "sources") sources.load(sourceTarget);
  scraper.show(name === "scraper");
  if (name === "seeding") seeding.load();
  if (name === "settings") {
    if (!settingsDirty) fillSettings();
    if (!byId("notifications-panel").hidden) loadNotifications();
    drawAgents();
  }
  if (name === "parameters") drawDirectories();
  window.scrollTo(0, 0);
}

function openSourcesAfterClose(modal, target) {
  // Until the close animation finishes, the document is still inert.
  const closed = event => {
    if (event.target !== modal) return;
    modal.removeEventListener("wa-after-hide", closed);
    if (dashboard) switchView("sources",target);
  };
  modal.addEventListener("wa-after-hide", closed);
  modal.open = false;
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

async function setupSettingsTabs(list) {
  const tabs = [...list.querySelectorAll("wa-button")];
  await Promise.all(tabs.map((tab) => tab.updateComplete));
  const panels = tabs.map((tab) => byId(tab.getAttribute("aria-controls")));
  function select(active) {
    for (const [index, tab] of tabs.entries()) {
      tab.toggleAttribute("data-selected", tab === active);
      tab.button.tabIndex = tab === active ? 0 : -1;
      tab.button.setAttribute("aria-selected", String(tab === active));
      panels[index].hidden = tab !== active;
    }
    if (active.id === "tab-notifications") loadNotifications();
    if (active.id.startsWith("tab-sub-")) subtitles.settings(active.getAttribute("aria-controls"));
  }
  for (const [index, tab] of tabs.entries()) {
    // Give the single focusable control the tab role, not a tab wrapping a second button.
    tab.button.setAttribute("role", "tab");
    tab.button.ariaControlsElements = [panels[index]];
    tab.addEventListener("click", () => select(tab));
    tab.addEventListener("keydown", (event) => {
      let next;
      if (event.key === "Home") next = tabs[0];
      else if (event.key === "End") next = tabs.at(-1);
      else if (event.key === "ArrowRight") next = tabs[(index + 1) % tabs.length];
      else if (event.key === "ArrowLeft") next = tabs[(index + tabs.length - 1) % tabs.length];
      else return;
      event.preventDefault();
      select(next);
      next.focus();
    });
  }
  select(tabs[0]);
  // Logout resets the settings form. Never carry tab selection across sessions.
  settingsForm.addEventListener("reset", () => select(tabs[0]));
}
document.querySelectorAll('.settings-tabs[role="tablist"]').forEach(setupSettingsTabs);

function fillSettings() {
  const cfg = dashboard.settings;
  for (const k of ["qb_url", "qb_user", "save_path", "interval"]) settingsForm.elements[k].value = cfg[k];
  for (const k of ["api_key", "qb_pass"]) settingsForm.elements[k].value = "";
  settingsForm.elements.api_key.placeholder = cfg.has_key ? "已保存，留空沿用" : "填写站点签发的密钥";
  settingsForm.elements.api_key.required = false;
  settingsForm.elements.qb_pass.placeholder = cfg.has_pass ? "同一地址与用户名可留空沿用" : "";
  formMessage("settings-msg", "");
  settingsDirty = false;
}

function notificationAddressChanged() {
  const base = (url) => (url || "").trim().replace(/\/(?:wxsend\/?)?$/, "");
  return savedNotificationUrl && base(savedNotificationUrl) !== base(notificationUrl.value);
}

function notificationTokenHint() {
  notificationToken.placeholder = notificationAddressChanged() ? "更换服务地址后请重新填写" :
    savedNotificationUrl ? "已保存，留空沿用" : "填写 WXPush 访问令牌";
}

function drawNotificationHistory(history) {
  const list = byId("notifications-history");
  list.replaceChildren();
  if (!history.length) list.append(node("p", "还没有通知记录。", "hint"));
  for (const item of history) {
    const row = node("article", null, "directory-item");
    const details = node("div", null, "directory-details");
    details.append(node("strong", item.title),
      node("span", [timeLabel(item.time), item.message].filter(Boolean).join(" · "), "meta"));
    row.append(details, node("span", item.status, item.status === "失败" ? "state issue" : "state"));
    list.append(row);
  }
}

function setNotificationBusy(busy) {
  notificationsForm.inert = byId("notifications-refresh").disabled =
    byId("notifications-test").disabled = byId("notifications-save").disabled = busy;
}

async function loadNotifications(feedback = "", failed = false) {
  if (notificationsForm.inert) return;
  const {signal} = loginSession;
  setNotificationBusy(true);
  byId("notifications-retry").hidden = true;
  formMessage("notifications-msg", feedback || "正在读取微信通知…", failed);
  try {
    const cfg = await api("notifications", {});
    if (!notificationDirty) {
      savedNotificationUrl = cfg.has_token ? cfg.url : "";
      notificationUrl.value = cfg.url;
      notificationToken.value = "";
      notificationTokenHint();
      byId("notifications-enabled").checked = cfg.enabled;
      byId("notifications-hide-title").checked = cfg.hide_title;
      for (const box of notificationEvents) box.checked = cfg.events.includes(box.value);
    }
    drawNotificationHistory(cfg.history);
    notificationsForm.hidden = byId("notifications-recent").hidden = false;
    formMessage("notifications-msg", feedback, failed);
  } catch (e) {
    if (signal.aborted) return;
    formMessage("notifications-msg", feedback ? feedback + "。刷新记录失败，请重新加载。" : e.message, true);
    byId("notifications-retry").hidden = false;
  } finally { setNotificationBusy(false); }
}

async function submitNotifications(action) {
  if (notificationsForm.inert || !notificationsForm.reportValidity()) return;
  const {signal} = loginSession;
  const data = {
    enabled: byId("notifications-enabled").checked, url: (notificationUrl.value || "").trim(),
    token: (notificationToken.value || "").trim(), hide_title: byId("notifications-hide-title").checked,
    events: notificationEvents.filter((box) => box.checked).map((box) => box.value)
  };
  if (data.url && notificationAddressChanged() && !data.token) {
    formMessage("notifications-msg", "更换服务地址后，请重新填写 API Token。", true);
    notificationToken.focus();
    return;
  }
  setNotificationBusy(true);
  formMessage("notifications-msg", action === "test" ? "正在发送测试通知…" : "正在保存…");
  let message, failed = false;
  try {
    const result = await api("notifications/" + action, data);
    if (action === "save") {
      notificationToken.value = "";
      notificationDirty = false;
    }
    message = result.message;
  } catch (e) {
    message = e.message;
    failed = true;
  } finally { setNotificationBusy(false); }
  if (signal.aborted) return;
  await loadNotifications(message, failed);
  if (!signal.aborted && view === "settings" && !byId("notifications-panel").hidden) {
    byId("notifications-msg").scrollIntoView({block: "nearest"});
  }
}

notificationsForm.oninput = notificationsForm.onchange = () => {
  notificationDirty = true;
  formMessage("notifications-msg", "");
};
notificationUrl.oninput = () => {
  notificationToken.value = "";
  notificationTokenHint();
};
byId("notifications-refresh").onclick = byId("notifications-retry").onclick = () => loadNotifications();
byId("notifications-test").onclick = () => submitNotifications("test");
notificationsForm.onsubmit = (event) => {
  event.preventDefault();
  submitNotifications("save");
};

function clearPendingToken() {
  pendingTokenId = null;
  byId("agent-token-value").value = "";
  byId("agent-token-once").hidden = true;
  formMessage("agent-token-msg", "");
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
      try {
        const result = await api("agent-token", {action: "revoke", id: token.id});
        if (pendingTokenId === token.id) clearPendingToken();
        await refreshAfterSave(result.message);
      }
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
  return (items, noMatch = false) => {
    const ids = new Set(items.map((item) => item.id));
    for (const [key, view] of views) {
      if (!ids.has(key)) { view.row.remove(); views.delete(key); }
    }
    if (!items.length) {
      setRowText(empty, noMatch ? "没有匹配的记录，请换个关键词或清空搜索。" : emptyMessage);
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

function cleanupSummary(policy, showSchedule = true) {
  if (!policy?.days) return "";
  return ["每集保留 " + policy.days + " 天", policy.keep && "保留最新 " + policy.keep + " 集",
    policy.seed_hours && "做种至少 " + policy.seed_hours + " 小时",
    showSchedule && policy.next_at && "下次到期 " + cleanupTime(policy.next_at),
    showSchedule && policy.planned_bytes && "计划清理 " + fileSize(policy.planned_bytes)].filter(Boolean).join(" · ");
}

// Preview only. The deletion guard still checks the actual task and file on the NAS.
function outsideCleanupRoot(path) {
  if (!dashboard.cleanup_ready) return false;
  const root = dashboard.cleanup_qb_root;
  const value = (path || "").trim().replace(/\/+$/, "");
  return !root || !value.startsWith(root + "/") || /[\\\x00-\x1f]/.test(value) ||
    value.slice(1).split("/").some((part) => !part || part === "." || part === "..");
}

function cleanupHint(path) {
  if (!dashboard.cleanup_ready) return "清理目录未就绪，当前不会自动删除文件。请检查 NAS 只读挂载和清理设置。";
  if (!outsideCleanupRoot(path)) return "";
  const guide = dashboard.cleanup_qb_root ? "如需清理，请选择 " + dashboard.cleanup_qb_root + " 下的子目录。" : "";
  return "此目录超出清理范围。可以保存规则，当前不会自动删除这里的文件。" + guide;
}

const packRemovalNotice = "首次清理会停止整个合集做种，移除 qBittorrent 合集任务。只删除指定集的视频，其他集按各自的规则保留或清理。";

function cleanupFields(root, history) {
  root.append(byId("cleanup-fields").content.cloneNode(true));
  const days = root.querySelector(".cleanup-days");
  const custom = root.querySelector(".cleanup-custom");
  const keep = root.querySelector(".cleanup-keep");
  const seed = root.querySelector(".cleanup-seed");
  const options = root.querySelector(".cleanup-options");
  const hint = root.querySelector(".cleanup-hint");
  const notice = root.querySelector(".cleanup-notice");
  const packHint = root.querySelector(".pack-hint");
  let hasHistory = false, currentPath = "";
  function update() {
    if (!dashboard) return;
    custom.hidden = custom.disabled = days.value !== "custom";
    options.hidden = keep.disabled = seed.disabled = days.value === "0";
    const warning = cleanupHint(history ? currentPath : subForm.elements.save_path.value);
    setRowText(hint, options.hidden ? "" : warning);
    setRowText(packHint, warning || options.hidden ? "" : dashboard.pack_cleanup_hint || packRemovalNotice);
    notice.hidden = !!warning;
    if (history) {
      history.hidden = options.hidden || !hasHistory || !dashboard.cleanup_ready;
      if (history.hidden) history.checked = false;
    }
  }
  days.onchange = update;
  return {
    update,
    reset(policy = {days: 30}, items = [], path = "") {
      const preset = [...days.querySelectorAll("wa-option")].some((option) => option.value === String(policy.days));
      days.value = preset ? String(policy.days) : "custom";
      custom.value = preset ? "" : String(policy.days);
      keep.value = String(policy.keep || 0);
      seed.value = String(policy.seed_hours || 0);
      currentPath = path;
      if (history) {
        history.checked = false;
        hasHistory = items.some((item) => item.cleanup?.eligible_history && !outsideCleanupRoot(item.save_path));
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
  deleted: "已清理", unverified: "清理结果待核实", invalid: "错误资源"
};
let cleanupSession = null;

function cleanupDetails(c) {
  const parts = [];
  if (c.size) parts.push("文件 " + fileSize(c.size));
  if (c.deleted_at) parts.push(cleanupTime(c.deleted_at));
  if (c.state === "deleted") {
    if (c.freed_bytes > 0) parts.push("可用空间增加 " + fileSize(c.freed_bytes));
    else if (!c.reason) parts.push("未确认空间增加");
  } else if (c.due_at && !c.pinned && !["disabled", "unverified", "protected"].includes(c.state)) {
    parts.push(cleanupTime(c.due_at) + " 到期");
  }
  return parts.join(" · ");
}

function cleanupOwner(item) {
  // A download and its owner can be on different pages. Season rows come from the active subscription.
  const id = item.cleanup.subscription_id;
  const sub = item.subscription ?? (cleanupSession?.id === id && dashboard.subscriptions.find(s => s.id === id));
  return sub && sub.id === id && !sub.move && !sub.moving && submittingMoveId !== id ? sub : null;
}

async function confirmRetrack(item, episode, data) {
  const c = item.cleanup;
  const choice = byId("retrack-disposition");
  const check = byId("retrack-check");
  choice.value = "keep";
  choice.disabled = !c.retrack.can_remove;
  choice.querySelector('[value="files"]').disabled = !c.can_delete;
  check.checked = true;
  function explain() {
    const hint = byId("retrack-hint");
    hint.classList.toggle("cleanup-issue", choice.value !== "keep");
    hint.textContent = choice.value === "files" ? "停止做种并永久删除原文件。将再次确认文件路径。" :
      choice.value === "task" ? "原任务会停止做种，NAS 上的文件会保留。" :
      c.state === "deleted" ? "原资源已清理，下载记录会保留。" :
      item.pack ? "保留合集和选集，暂停该合集的自动清理，避免中断做种。" :
      "不改动下载器和文件，原记录退出自动清理。";
  }
  choice.onchange = explain;
  explain();
  const message = [episode, "排除种子 #" + c.retrack.torrent_id + " 和相同哈希的资源。新下载使用独立目录，暂无匹配时继续等待。暂停的订阅将在恢复后检查。"].join("\n");
  const warning = [episode, folderPath(item.save_path, c.filename), fileSize(c.size),
    "停止做种并删除这个文件，无法撤销。确认删除后重新追踪本集。"].join("\n");
  if (!(await confirmAction("重新追踪本集？", message, "重新追踪", {retrackWarning: warning}))) return false;
  data.disposition = choice.value;
  data.check = check.checked;
  return true;
}

async function jobAction(item, action, button) {
  const c = item.cleanup;
  const sub = cleanupOwner(item);
  if (!sub || button.disabled) return;
  const session = cleanupSession;
  const detail = activeDetails;
  const episode = "《" + sub.title + "》第 " + sub.season + " 季第 " + item.label + " 集";
  const data = {id: sub.id, action, job_id: item.id, version: c.version};
  if (action === "retrack") {
    if (!(await confirmRetrack(item, episode, data))) return;
  } else if (action === "retain") {
    if (!(await confirmAction("核对并保留这一集？", [
      episode, item.pack ? "请先确认合集任务已移除，这一集的原视频仍在。已发出的删除请求无法撤回。" :
        "请先确认 qBittorrent 已结束处理上次删除请求，原任务和文件仍在。已发出的删除请求无法撤回。",
      "提交满一分钟后可重新核对。核对通过会解除待核实状态，永久保留这一集，不会再次请求删除。"
    ].join("\n"), "核对并保留"))) return;
  } else if (action === "delete") {
    const effect = item.pack ? c.detached ? "合集已停止做种。只删除这一集的 NAS 视频，其他文件保留。" :
      packRemovalNotice : "将立即删除 qBittorrent 任务和 NAS 上的对应文件。";
    const message = [episode, folderPath(item.save_path, c.filename), fileSize(c.size),
      effect, "删除无法撤销。记录会保留，不会自动补下。"].filter(Boolean).join("\n");
    if (!(await confirmAction("立即删除这一集？", message, item.pack ? "删除这一集" : "删除任务和文件"))) return;
  } else if (action === "extend") {
    if (!(await confirmAction("延期清理", episode, "确认延期", {extend: true}))) return;
    data.days = Number(byId("extend-days").value);
  } else if (action === "unpin" && !(await confirmAction("取消永久保留？",
    episode + " 将按本季规则清理。已到期的文件可能在下一次检查时被删除。", "取消保留"))) return;
  if (session !== cleanupSession || detail !== activeDetails || !dashboard) return;
  button.disabled = true;
  if (session) formMessage("cleanup-msg", action === "delete" ? "正在校验视频内容，请稍候…" : "正在处理…");
  else formMessage("details-msg", action === "delete" ? "正在核对视频内容，较大的文件需要一些时间。" : "正在处理…");
  try {
    const response = await api(action === "retrack" ? "retrack" : "cleanup", data);
    await refreshDashboard();
    if (session && session === cleanupSession) {
      await loadCleanup(session, false);
      formMessage("cleanup-msg", response.message);
    } else if (detail && detail === activeDetails) {
      const cleared = action === "delete" && dashboard.history.some(j => j.id === item.id && j.cleanup?.state === "deleted");
      formMessage("details-msg", cleared ? "" : response.message);
    }
    else notify(response.message);
  } catch (e) {
    if (session && session === cleanupSession) formMessage("cleanup-msg", e.message, true);
    else if (detail && detail === activeDetails) formMessage("details-msg", e.message, true);
    else notify(e.message);
  } finally { button.disabled = false; }
}

// The dashboard and the full season list share the same per-episode controls.
function cleanupView(row, inDialog) {
  const info = node("p", null, "cleanup-info");
  const reason = node("p", null, "hint");
  const actions = node("div", null, "cleanup-actions");
  row.append(info, reason, actions);
  let current, pin, extend, remove, retain, retrack;
  function actionButton(action, label, appearance) {
    const button = makeButton(label, "sub-action", appearance);
    button.dataset.cleanupAction = action;
    button.onclick = () => jobAction(current, button.dataset.cleanupAction, button);
    actions.append(button);
    return button;
  }
  return (item, moving = false) => {
    current = item;
    const c = item.cleanup;
    const hidden = !c || (!inDialog && ["disabled", "unmanaged"].includes(c.state));
    info.hidden = reason.hidden = actions.hidden = hidden;
    if (hidden) return;
    const terminal = ["deleted", "deleting", "unverified"].includes(c.state);
    if (moving && !terminal) {
      setRowText(info, "迁移期间暂缓清理");
      reason.hidden = actions.hidden = true;
      return;
    }
    const state = c.state === "waiting" && item.download?.kind === "complete" ? "等待清理核验" : cleanupStates[c.state];
    setRowText(info, [!inDialog && terminal ? "" : state, cleanupDetails(c)].filter(Boolean).join(" · "));
    setRowText(reason, c.reason === state ? "" : c.reason);
    reason.classList.toggle("cleanup-issue", c.state === "blocked" || c.state === "unverified");
    const recover = c.state === "unverified" && (!item.pack || c.detached);
    actions.hidden = moving || !cleanupOwner(item) || (!c.retrack && !recover && (terminal || (!c.can_manage && !c.can_delete)));
    if (actions.hidden) return;
    if (!pin) {
      pin = actionButton("pin", "永久保留");
      extend = actionButton("extend", "延期");
      retrack = actionButton("retrack", "重新追踪本集");
      remove = actionButton("delete", "立即删除", "plain");
      retain = actionButton("retain", "核对并保留");
    }
    retain.hidden = !recover;
    retrack.hidden = !c.retrack;
    pin.dataset.cleanupAction = c.pinned ? "unpin" : "pin";
    setRowText(pin, c.pinned ? "取消保留" : "永久保留");
    pin.hidden = !c.can_manage;
    extend.hidden = !c.can_manage || c.pinned || !c.due_at;
    remove.hidden = !c.can_delete || !dashboard.cleanup_ready || c.pinned || !c.filename ||
      !item.save_path || item.actual_path !== item.save_path || outsideCleanupRoot(item.save_path);
  };
}

function cleanupItemView(id) {
  const row = node("article", null, "record");
  row.dataset.jobId = id;
  const label = node("strong"), release = node("p", null, "release");
  row.append(label, release);
  const draw = cleanupView(row, true);
  return {row, update(item) {
    setRowText(label, "第 " + item.label + " 集" + (item.pack ? " · 合集选集" : ""));
    setRowText(release, item.pack && item.cleanup?.filename || item.release_name);
    draw(item, dashboard.subscriptions.some((sub) => sub.id === item.cleanup?.subscription_id && sub.move));
  }};
}
const drawCleanupItems = keyedList("cleanup-items", "本季还没有下载记录。", cleanupItemView);

async function loadCleanup(session, reset) {
  const result = await api("cleanup", {action: "list", id: session.id});
  if (session !== cleanupSession) return;
  session.hasPacks = result.items.some(item => item.pack && !item.cleanup?.detached);
  if (reset) {
    editCleanup.reset(result.cleanup, result.items, session.path);
    cleanupForm.hidden = false;
    byId("cleanup-save").disabled = false;
  }
  setRowText(byId("cleanup-count"), result.items.length);
  setRowText(byId("cleanup-summary"), "当前设置 · " + (cleanupSummary(result.cleanup) || "不自动删除"));
  drawCleanupItems(result.items);
}

async function openCleanup(sub) {
  const session = {id: sub.id, path: sub.save_path, detail: activeDetails};
  cleanupSession = session;
  cleanupDialog.label = session.detail ? "修改自动清理规则" : "管理订阅";
  if (session.detail) formMessage("details-msg", "");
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
      data.days && cleanupHint(session.path),
      data.days && session.hasPacks && !cleanupHint(session.path) && (dashboard.pack_cleanup_hint || packRemovalNotice),
      data.days ? "清理范围内符合条件的任务和 NAS 文件到期后会被删除，无法撤销。" : "尚未执行的清理将停止。"].filter(Boolean).join("\n");
    if (!(await confirmAction(title, message, "确认保存", preview)) || session !== cleanupSession) return;
    const result = await api("cleanup", {...data, action: "save", token: preview.token});
    if (session === cleanupSession) cleanupDialog.open = false;
    await refreshAfterSave(result.message || "清理设置已保存", session.detail);
  } catch (e) {
    if (session === cleanupSession) formMessage("cleanup-msg", e.message, true);
    else notify(e.message);
  } finally {
    if (session === cleanupSession) save.disabled = false;
  }
};

let moveSession = null;
const moveRetention = byId("move-retention");
const moveFind = byId("move-find");
const moveSkipMissing = byId("move-skip-missing");
const moveCandidates = byId("move-candidates");

function setMoveScope(sub, futureOnly = false) {
  // Changing scope invalidates any outstanding lookup and its selection.
  moveSession = {sub, futureOnly, candidates: []};
  byId("move-scope").hidden = !!sub.move;
  for (const id of ["move-existing", "move-future"]) {
    const button = byId(id);
    const active = (id === "move-future") === futureOnly;
    button.toggleAttribute("data-selected", active);
    button.button.setAttribute("aria-pressed", String(active));
  }
  byId("move-scope-hint").textContent = futureOnly
    ? "仅从未提交过的任务和后续新集使用新目录。已提交的任务、文件和清理计划保持原样。"
    : "由 qBittorrent 移动本季订阅任务，保留原任务做种。后续新集也会保存到新目录。";
  byId("move-options").hidden = futureOnly || !!sub.move;
  byId("move-cleanup").hidden = futureOnly;
  movePreview.textContent = futureOnly ? "预览修改" : "预览迁移";
  moveSkipMissing.checked = false;
  moveCandidates.replaceChildren();
  moveFind.textContent = "查找手动合集";
  moveFind.disabled = movePreview.disabled = false;
  formMessage("move-find-status", "");
  formMessage("move-msg", "");
}
byId("move-existing").onclick = () => {
  if (moveSession?.futureOnly) setMoveScope(moveSession.sub);
};
byId("move-future").onclick = () => {
  if (moveSession && !moveSession.futureOnly) setMoveScope(moveSession.sub, true);
};

function manualLabel(item) {
  return "第 " + item.label + " 集 · 下载器已选 " + item.selected + " / " + item.total + " 个文件";
}

moveFind.onclick = async () => {
  const session = moveSession;
  if (!session || session.futureOnly || session.sub.move || moveFind.disabled) return;
  moveFind.disabled = movePreview.disabled = true;
  session.candidates = [];
  moveCandidates.replaceChildren();
  formMessage("move-msg", "");
  formMessage("move-find-status", "正在核对 qBittorrent 中的合集…");
  try {
    const {candidates} = await api("move", {id: session.sub.id, action: "candidates"});
    if (session !== moveSession) return;
    for (const item of candidates) {
      const box = node("wa-checkbox");
      box.append(node("strong", manualLabel(item)), node("span", item.name), node("span", item.source, "path"));
      moveCandidates.append(box);
      session.candidates.push({box, hash: item.hash, token: item.token});
    }
    moveFind.textContent = "重新查找";
    formMessage("move-find-status", candidates.length ? "请核对名称和原目录，未勾选的合集留在原处。" : "没有找到本季可迁移的手动合集。");
    await Promise.all(session.candidates.map(({box}) => box.updateComplete));
  } catch (e) {
    if (session === moveSession) formMessage("move-find-status", e.message, true);
  } finally {
    if (session === moveSession) {
      moveFind.disabled = movePreview.disabled = false;
      byId("move-options").scrollIntoView({block: "start"});
    }
  }
};

function retentionMessage(rule, mode) {
  if (!rule?.days) return "本季自动清理已关闭。";
  if (mode === "disable") return "迁移成功后关闭本季自动清理，保留历史和后续下载。";
  if (mode === "keep") return "沿用原到期日。已到期的 qBittorrent 任务和 NAS 文件可能在迁移后立即被删除。";
  return "本次迁移且已纳入清理的剧集从迁移成功起至少再保留 " + rule.days + " 天。延期和永久保留仍然有效。";
}
function updateRetentionHint() {
  const hint = byId("move-retention-hint");
  setRowText(hint, retentionMessage(moveSession.sub.cleanup, moveRetention.value));
  hint.classList.toggle("cleanup-issue", moveRetention.value === "keep");
}
moveRetention.addEventListener("change", () => { if (moveSession) updateRetentionHint(); });

function openMove(sub) {
  setMoveScope(sub);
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
  moveForm.inert = false;
  byId("move-cancel").textContent = "取消";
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

function moveSummary(sub, plan) {
  const summary = node("span", null, "move-summary");
  function section(title, ...lines) {
    const row = node("span");
    if (title) row.append(node("strong", title));
    row.append(lines.filter(Boolean).join("\n"));
    summary.append(row);
  }
  section(sub.title + " · 第 " + sub.season + " 季", "原目录  " + plan.source,
    sub.move && "上次目标  " + sub.move.save_path, "新目录  " + plan.save_path);
  const upcoming = (plan.pending ? plan.pending + " 个待提交任务和" : "") + "后续新集将保存到新目录。";
  if (plan.future_only) {
    section(upcoming, "已有任务和文件留在原处，不更改做种状态、下载记录或清理时间。",
      "请确认 qBittorrent 可写入新目录。");
    return summary;
  }
  const {cleanup: rule, retention, manual = []} = plan;
  section("共 " + plan.total + " 个任务，需移动 " + (plan.total - plan.already) + " 个",
    plan.already && plan.already + " 个已在新目录。",
    plan.total > plan.already && "qBittorrent 保留原任务，移动期间做种可能短暂中断。",
    plan.missing?.length && "跳过第 " + plan.missing.join("、") + " 集的历史任务，保留记录，不纳入本次迁移。",
    plan.external && "另有 " + plan.external + " 个下载器原有任务将留在原处。",
    plan.skipped && "跳过 " + plan.skipped + " 个已清理的任务。",
    !sub.move && "未勾选的手动合集留在原处。", upcoming);
  section(rule.days && "原清理计划 · " + cleanupSummary(rule),
    rule.days && "已到期 " + rule.overdue + " 集，未来 7 天内到期 " + rule.soon + " 集。" +
      (rule.unknown ? "另有 " + rule.unknown + " 集待核验。" : ""),
    retentionMessage(rule, retention), rule.days && retention !== "disable" && cleanupHint(plan.save_path));
  if (manual.length) section("包含 " + manual.length + " 个手动合集，整包移动，不纳入自动清理。",
    ...manual.map(item => [manualLabel(item), item.name, "原目录  " + item.source].join("\n")));
  section(null, "请确认 qBittorrent 可写入新目录，空间充足且没有同名文件。");
  return summary;
}

for (const panel of [moveDialog, confirmDialog]) {
  panel.addEventListener("wa-after-show", (event) => {
    if (event.target === panel) panel.shadowRoot.querySelector('[part~="body"]').scrollTop = 0;
  });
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
  const {sub, futureOnly} = session;
  moveForm.inert = movePreview.disabled = true;
  formMessage("move-msg", futureOnly ? "正在检查新目录…" : "正在核对本季的 qBittorrent 任务…");
  try {
    const manual = session.candidates.filter(item => item.box.checked).map(({hash, token}) => ({hash, token}));
    const request = {id: sub.id, save_path: movePath.value, future_only: futureOnly,
      skip_missing: moveSkipMissing.checked, manual};
    if (!futureOnly) request.retention = moveRetention.value;
    const plan = await api("move", {...request, action: "preview"});
    if (session !== moveSession) return;
    if (plan.source !== sub.save_path) throw new Error("订阅原目录已更改，请刷新页面后重新选择。");
    if (!!plan.future_only !== futureOnly || (plan.missing?.length && !request.skip_missing) ||
        (plan.manual?.length || 0) !== manual.length || manual.some(item => !plan.manual.some(row => row.hash === item.hash))) {
      throw new Error("迁移范围已更改，请重新预览。");
    }
    if (plan.retention !== (request.retention ?? "keep")) throw new Error("迁移后的清理方式已更改，请重新预览。");
    formMessage("move-msg", "");
    const title = futureOnly ? "仅修改后续下载目录？" : "确认迁移目录？";
    const accepted = await confirmAction(title, moveSummary(sub, plan), futureOnly ? "确认修改" : "确认迁移");
    if (!accepted || session !== moveSession) return;
    byId("move-cancel").textContent = "关闭";
    formMessage("move-msg", futureOnly ? "正在保存目录…" : "正在提交迁移…");
    await submitMove({...request, action: "start", save_path: plan.save_path, token: plan.token}, session);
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
let submittingMoveId = null;
function movingId() {
  return submittingMoveId ?? dashboard.moving_id;
}

function fixedMoveScope(move) {
  return !!(move?.manual_count || move?.missing_count);
}

function moveScopeSummary(move) {
  return [
    move?.manual_count && "包含 " + move.manual_count + " 个手动合集，整包移动，不纳入自动清理。",
    move?.missing_count && "跳过 " + move.missing_count + " 条历史任务，保留记录，不纳入本次迁移。"
  ].filter(Boolean).join("\n");
}

// The server allows one active move. Cover the time before the next dashboard response too.
async function submitMove(data, session = null) {
  if (submittingMoveId !== null) return;
  submittingMoveId = data.id;
  drawDashboard();
  try {
    const result = await api("move", data);
    if (session && session === moveSession) moveDialog.open = false;
    await refreshAfterSave(result.message);
  } finally {
    submittingMoveId = null;
    if (dashboard) drawDashboard();
  }
}

function subButton(id, action, label) {
  const button = makeButton(label, "sub-action");
  button.dataset.subAction = action;
  if (action === "manage" || moveActions.includes(action)) button.setAttribute("aria-haspopup", "dialog");
  button.onclick = async () => {
    const sub = dashboard?.subscriptions.find((item) => item.id === id);
    if (!sub || button.disabled) return;
    const action = button.dataset.subAction;
    if (action === "manage") {
      if (!sub.move && submittingMoveId !== id) return openCleanup(sub);
      return;
    }
    if (action === "move") {
      if (fixedMoveScope(sub.move)) return;
      detailsDialog.open = false;
      return openMove(sub);
    }
    if (action === "retry" && !(await confirmAction("重试迁移？", [
      sub.title + " · 第 " + sub.season + " 季", "原目录  " + sub.save_path, "新目录  " + sub.move.save_path,
      moveScopeSummary(sub.move),
      retentionMessage(sub.cleanup, sub.move.retention),
      sub.cleanup?.days && sub.move.retention !== "disable" && cleanupHint(sub.move.save_path),
      "已核对 " + sub.move.done + " / " + sub.move.total + " 个任务。将重新核对 qBittorrent 并继续迁移。"
    ].filter(Boolean).join("\n"), "重试迁移"))) return;
    if (action === "abandon" && !(await confirmAction("结束迁移并暂停追更？", [
      sub.title + " · 第 " + sub.season + " 季", "订阅将保留原目录  " + sub.save_path,
      "已移至 " + sub.move.save_path + " 的文件会留在原地。qBittorrent 已接收的移动操作不会撤回，历史文件位置以下载器为准。",
      "本季将暂停追更并关闭自动清理。请核对文件位置后再恢复。"
    ].join("\n"), "结束迁移"))) return;
    const detail = action === "remove" ? activeDetails : null;
    if (action === "remove") {
      if (!(await confirmAction("移除订阅", "移除《" + sub.title + "》第 " + sub.season + " 季的订阅？后续清理计划将取消，已下载的文件和记录会保留。", "移除订阅"))) return;
      if (!detail || detail !== activeDetails) return;
      formMessage("details-msg", "正在移除订阅…");
    }
    const focused = document.activeElement === button;
    button.disabled = true;
    button.dataset.busy = "true";
    try {
      if (action === "retry" || action === "abandon") {
        await submitMove({id, action, save_path: sub.move.save_path,
          retention: action === "retry" ? sub.move.retention : undefined});
        return;
      }
      await api("subscription", {id, action});
      if (detail && detail === activeDetails) detailsDialog.open = false;
      await refreshDashboard();
      if (action === "pause" && sub.cleanup?.days) notify("已暂停追更。保留规则未改变，可在「管理」中关闭清理。");
    }
    catch (e) {
      if (detail && detail === activeDetails && detailsDialog.open) {
        formMessage("details-msg", e.message, true);
        byId("details-msg").scrollIntoView({block: "nearest"});
      } else notify(e.message);
    } finally {
      delete button.dataset.busy;
      // The remove button belongs to the dialog, outside the list refreshed below.
      if (detail) button.disabled = false;
      if (dashboard) drawSubscriptions(dashboard.subscriptions, !!lists.subscriptions.params.query);
      await button.updateComplete;
      if (focused && button.isConnected && document.activeElement === document.body) button.focus({preventScroll: true});
    }
  };
  return button;
}

function subscriptionStatus(sub) {
  if (sub.move) return sub.move.state === "failed" ? ["迁移未完成", "issue"] : ["迁移中", "active"];
  if (!sub.active) return ["已暂停", "muted"];
  if (sub.failed) return sub.retry_count > 0 && sub.retry_count < 3 ? ["等待重试", "muted"] : ["检查异常", "issue"];
  return sub.quality_warning ? ["清晰度待处理", "issue"] : ["追更中", "active"];
}

function retryLabel(attempt) {
  const {download, state} = attempt;
  if (download === "complete") return "已重新下载";
  if (state === "pending") return "等待提交确认";
  if (!state) return "等待新资源";
  if (download === "downloading") return "重新下载中";
  return "补下任务" + (downloadStates[download] || "待核对");
}

function downloadedLabel(sub, showEpisodes = false) {
  const retry = (sub.retries || []).filter(r => showEpisodes || r.download !== "complete")
    .map(r => "第 " + r.n + " 集" + retryLabel(r));
  const extra = retry.length ? " · " + retry.join("、") : "";
  const ready = sub.download_status === "ready";
  const checking = sub.download_status === "checking";
  if (!ready && !sub.downloaded) return (checking ? "正在核对下载集数" : "下载集数待核实") + extra;
  const count = (ready ? "已下载 " : "已确认下载 ") + sub.downloaded + " 集";
  const range = showEpisodes && sub.downloaded_label ? " · 第 " + sub.downloaded_label + " 集" : "";
  return count + range + (ready ? "" : checking ? " · 其余核对中" : " · 其余待核实") + extra;
}

function cleanupLabel(sub) {
  if (!sub.cleanup?.days) return "";
  if (sub.move) return "迁移期间暂缓清理";
  if (outsideCleanupRoot(sub.save_path)) return "当前目录超出清理范围";
  if (!dashboard.cleanup_ready) return "清理未就绪";
  return "";
}

function detailButton(list, id) {
  const button = makeButton("详情", "sub-action details-button");
  if (list === "subscriptions") button.dataset.subAction = "details";
  else button.dataset.jobAction = "details";
  button.setAttribute("aria-haspopup", "dialog");
  button.onclick = () => openDetails(list, id);
  return button;
}

function subscriptionView(id) {
  const row = node("article", null, "sub");
  row.dataset.subId = id;
  const top = node("div", null, "sub-top");
  const title = node("h3"), season = node("span", null, "meta"), chip = node("span");
  top.append(title, season, chip);
  const summary = node("p", null, "meta");
  const plan = node("p", null, "cleanup-info cleanup-issue");
  const moveStatus = node("p", null, "move-status");
  moveStatus.setAttribute("role", "status");
  const actions = node("div", null, "sub-actions");
  const toggle = subButton(id, "pause", "暂停");
  const retry = subButton(id, "retry", "重试迁移");
  const abandon = subButton(id, "abandon", "结束迁移");
  const details = detailButton("subscriptions", id);
  actions.append(toggle, subButton(id, "manage", "管理"), retry, abandon, details);
  const info = node("div", null, "sub-info");
  info.append(top, summary, moveStatus, plan);
  row.append(info, actions);

  function update(sub) {
    const {move} = sub;
    const failed = move?.state === "failed";
    const [state, tone] = subscriptionStatus(sub);
    chip.className = "chip " + tone;
    setRowText(chip, state);
    setRowText(title, sub.title);
    setRowText(season, "第 " + sub.season + " 季");
    const note = sub.quality_warning || (sub.failed || !sub.checked ? sub.note : timeLabel(sub.checked) + " 检查");
    setRowText(summary, [sub.multi && "多站追更", downloadedLabel(sub), resolutionLabel(sub.locked_resolution),
      !move && note].filter(Boolean).join(" · "));
    setRowText(moveStatus, move ? "已核对 " + move.done + " / " + move.total + " 个任务" + (failed ? " · 详见迁移信息" : "") : "");
    moveStatus.classList.toggle("failed", failed);
    setRowText(plan, move ? "" : cleanupLabel(sub));
    toggle.dataset.subAction = sub.active ? "pause" : "resume";
    setRowText(toggle, sub.active ? "暂停" : "继续追更");
    const busy = movingId();
    for (const button of actions.children) {
      if (button === details) continue;
      button.hidden = button === retry || button === abandon ? !failed : failed;
      button.disabled = !!button.dataset.busy || busy === id ||
        (busy != null && button === retry) || (submittingMoveId !== null && button === abandon);
    }
  }
  return {row, update};
}

const submissionStates = {pending: "待提交", sent: "已提交", existing: "下载器已有", invalid: "错误资源", failed: "提交未确认"};
const downloadStates = {complete: "已完成", downloading: "下载中", no_seeds: "等待做种",
  waiting: "等待连接", queued: "排队中", stopped: "已停止", checking: "校验中", moving: "正在移动文件",
  error: "下载异常", missing: "下载器中未找到", unknown: "状态待确认"};

function downloadStatus(job) {
  if (job.state === "superseded" || job.state === "cancelled") {
    return {download: null, terminal: true, archived: true, issue: false, pending: false, percent: "", speed: "",
      state: job.state === "superseded" ? "已跨站换源" : "换源已取消"};
  }
  const cleanupState = job.cleanup?.state;
  const terminal = ["deleted", "deleting", "unverified"].includes(cleanupState);
  const download = terminal ? null : job.download;
  const issue = job.state === "failed" || job.other_downloader || cleanupState === "unverified" || (!job.reselecting && ["error", "missing"].includes(download?.kind));
  const pending = job.state === "pending" || download?.kind === "no_seeds";
  const state = job.other_downloader ? "下载器已切换" :
    job.source === "manual" && job.state === "pending" ? "提交核对中" :
    terminal ? cleanupStates[cleanupState] : job.reselecting ? "正在更换版本" :
    download ? downloadStates[download.kind] : submissionStates[job.state];
  const percent = Number.isFinite(download?.progress) ? (download.progress * 100).toFixed(1) : "";
  const speed = ["downloading", "waiting", "no_seeds"].includes(download?.kind) ? speedLabel(download.speed) : "";
  return {download, terminal, issue, pending, percent, speed, state: state || "状态待确认"};
}

function manualKind(job) {
  return {music:"音乐",private:"独立分组",tv:"电视剧",anime:"动画",movie:"电影"}[job.source_kind] || "电影";
}

function jobEpisode(job) {
  if (job.source === "manual") return [manualKind(job), job.year, job.resolution, fileSize(job.size_bytes)].filter(Boolean).join(" · ");
  return "第 " + job.season + " 季 · 第 " + job.label + " 集";
}

function jobTitle(job) {
  return job.title + " · " + jobEpisode(job);
}

function downloadView(id) {
  const row = node("article", null, "record");
  row.dataset.jobId = id;
  const top = node("div", null, "record-top");
  const badge = node("span"), title = node("strong"), stamp = node("span", null, "stamp");
  const heading = node("div", null, "record-title");
  const meta = node("div", null, "record-meta"), episode = node("span");
  heading.append(title, badge);
  meta.append(episode, stamp);
  top.append(heading, meta);
  const line = node("div", null, "download-progress");
  const track = node("div", null, "download-progress-track");
  track.setAttribute("role", "progressbar");
  track.setAttribute("aria-valuemin", "0");
  track.setAttribute("aria-valuemax", "100");
  const fill = node("span", null, "download-progress-fill");
  const value = node("span", null, "download-progress-value");
  track.append(fill);
  line.append(track, value);
  const transfer = node("div", null, "record-transfer");
  const status = node("p", null, "meta");
  transfer.append(line, status);
  const subtitle = makeButton("字幕", "sub-link", "plain");
  subtitle.onclick = () => subtitles.open(String(id));
  transfer.append(subtitle);
  row.append(top, transfer, detailButton("history", id));

  function update(job) {
    const {terminal, issue, pending, percent, speed, state} = downloadStatus(job);
    subtitle.hidden = terminal || job.state !== "sent" || job.other_downloader;
    subtitle.textContent = job.subtitle_status ? "字幕 · " + job.subtitle_status : "搜索字幕";
    const stateClass = issue ? "state issue" : job.download_stale ? "state muted" : pending ? "state pending" : "state";
    row.classList.toggle("stale", Boolean(job.download_stale));
    if (badge.textContent !== state || badge.className !== stateClass) {
      badge.className = stateClass;
      badge.textContent = state;
      if (issue) badge.prepend(icon("warning", "icon warning-icon"));
    }
    setRowText(title, job.title);
    const source = job.source === "manual" ? "手动下载" : "订阅下载";
    setRowText(episode, [source, job.source_label, jobEpisode(job)].filter(Boolean).join(" · ") + (job.pack ? " · 合集选集" : ""));
    setRowText(stamp, timeLabel(job.updated));
    line.hidden = !percent;
    if (percent) {
      track.setAttribute("aria-label", jobTitle(job) + (job.download_stale ? " 上次下载进度" : " 下载进度"));
      track.setAttribute("aria-valuenow", percent);
      fill.style.width = percent + "%";
      setRowText(value, percent + "%");
    }
    const c = job.cleanup;
    const hint = terminal ? "" : job.subscription?.moving ? "迁移期间暂缓清理" :
      job.layout_warning ? "文件整理异常" : c?.pinned ? "永久保留" :
      job.pack && c?.state === "blocked" ? "清理受限" :
      c?.state === "scheduled" && c.due_at ? timeLabel(c.due_at) + " 到期" : "";
    setRowText(status, [speed && (job.download_stale ? "上次速度 " : "") + speed, hint].filter(Boolean).join(" · "));
    status.classList.toggle("cleanup-issue", Boolean(job.layout_warning && !terminal));
    transfer.hidden = line.hidden && status.hidden;
  }
  return {row, update};
}

let activeDetails = null;
function detailField(label, text, className = "detail-short") {
  if (!text) return;
  const value = node("dd", null, className);
  value.append(text);
  byId("details-fields").append(node("dt", label), value);
  return value;
}

function lastCheck(sub) {
  return [sub.checked && cleanupTime(sub.checked), sub.note].filter(Boolean).join(" · ");
}

function subscriptionDetails(sub) {
  const {move, cleanup} = sub;
  const start = sub.start_ep === null ? "正在核对起始集" : "从第 " + sub.start_ep + " 集起";
  const preferences = sub.resolution ? sub.resolution.split(",").filter(Boolean).map(resolutionLabel).join(" > ") : "不限";
  const locked = resolutionLabel(sub.locked_resolution);
  const quality = sub.resolution_mode === "consistent"
    ? (locked ? "整季锁定 " + locked : preferences + " · 等待起始集确定清晰度") : preferences;
  byId("details-title").textContent = sub.title + " · 第 " + sub.season + " 季";
  detailField("状态", subscriptionStatus(sub)[0]);
  activeDetails.downloadField = detailField("下载情况", downloadedLabel(sub, true));
  const sourcesButton = makeButton("配置选源","sub-action source-link","plain");
  sourcesButton.onclick = () => {
    openSourcesAfterClose(detailsDialog,{subscription:String(sub.id),tracking:true});
  };
  detailField("追更方式",node("span", sub.multi ? "多站追更与补缺" : "COLAPT 单站", "cleanup-info"),"detail-rule").prepend(sourcesButton);
  detailField("追更起点", [startModes[sub.start_mode]?.label, start].filter(Boolean).join(" · "));
  detailField("清晰度", quality);
  if (!sub.multi) detailField("发布组", sub.preferred_group ? "优先 " + sub.preferred_group : "优先同一发布组");
  detailField("清晰度提示", sub.quality_warning, "cleanup-issue");
  detailField(move ? "原目录" : "保存目录", sub.save_path, "path");
  activeDetails.checkField = detailField("最近检查", lastCheck(sub), "detail-note");
  if (move) {
    detailField("迁移至", move.save_path, "path");
    const scope = moveScopeSummary(move);
    detailField("迁移进度", ["已核对 " + move.done + " / " + move.total + " 个任务", scope, move.message,
      move.state === "failed" && (scope ? "请按原计划重试或结束迁移。" : "可重试，或点「迁移目录」改选路径、迁回原处。")
    ].filter(Boolean).join("\n"),
      move.state === "failed" ? "move-status failed" : "move-status");
  }
  const warning = cleanupLabel(sub);
  const plan = node("span", [warning, cleanupSummary(cleanup, !warning) || "不自动删除"].filter(Boolean).join(" · "),
    warning ? "cleanup-info cleanup-issue" : "cleanup-info");
  const edit = subButton(sub.id, "manage", "修改规则");
  edit.disabled = !!move || submittingMoveId === sub.id;
  edit.setAttribute("aria-controls", "cleanup-dialog");
  detailField("自动清理", plan, "detail-rule").prepend(edit);
  if (!warning && cleanup?.days) {
    // Only the open subscription needs a whole-season forecast.
    api("cleanup", {action: "summary", id: sub.id}).then(result => {
      if (plan.isConnected) plan.textContent = cleanupSummary(result.cleanup) || "不自动删除";
    }).catch(() => {
      if (plan.isConnected) plan.textContent += " · 暂时无法获取到期计划";
    });
  }
  detailField("换源规则", sub.multi
    ? "可在「多站选源 → 站点管理」设置停滞时长、连续检测次数、换源上限和冷却时间。仅新建的自动任务持续无连接且从未传输时，才会按优先级尝试跨站换源。手动添加、已暂停或保种要求不明的任务不会自动切换。"
    : "单集无做种或持续低速时会自动查找其他版本。已完成、排队或手动停止的任务不会更换。", "detail-note");
  const migrate = subButton(sub.id, "move", "迁移目录");
  const remove = subButton(sub.id, "remove", "移除订阅");
  migrate.disabled = movingId() != null || fixedMoveScope(move);
  remove.disabled = !!move || submittingMoveId === sub.id;
  remove.hidden = move?.state === "failed";
  byId("details-cleanup").append(migrate, remove);
}

function downloadDetails(job) {
  const {download, state, percent, speed, terminal, archived} = downloadStatus(job);
  const moving = !!job.subscription?.moving;
  byId("details-title").textContent = jobTitle(job);
  detailField("下载状态", [state, percent && percent + "%", speed, !terminal && job.download_stale && "下载器未响应，显示上次查询结果"].filter(Boolean).join(" · "));
  detailField("创建时间", job.created && cleanupTime(job.created));
  detailField("任务更新", cleanupTime(job.updated));
  detailField("进度查询", download && job.download_checked && cleanupTime(job.download_checked));
  detailField("来源站点", job.source_label);
  detailField("资源名称", job.release_name, "release");
  detailField(job.source_kind === "music" ? "音频文件" : "视频文件", job.pack?.name || download?.filename || job.cleanup?.filename, "path");
  if (job.source === "manual") {
    detailField("下载来源", "手动下载 · " + manualKind(job));
    detailField("资源版本", [job.resolution, job.release_source, fileSize(job.size_bytes)].filter(Boolean).join(" · "));
    detailField("确认完成", job.completed && cleanupTime(job.completed));
    detailField("保存目录", job.actual_path || job.save_path, "path");
    detailField("指定目录", job.actual_path && job.actual_path !== job.save_path && job.save_path, "path");
    detailField("提交说明", job.state !== "sent" && job.message, "detail-note");
    detailField("完成提醒", job.notify ? "已选择，按微信通知设置发送" : "未选择");
    detailField("文件管理", "由 qBittorrent 管理下载和做种。可乐追剧不会自动换源或清理此任务。", "detail-note");
    return;
  }
  if (job.multi) {
    detailField("保种保护", "站点义务待核实，保留此任务和文件，不自动清理。", "detail-note");
  } else if (job.pack) {
    detailField("合集选集", job.cleanup?.protected_pack ? "包含标为错误资源的集数，保留原合集并暂停自动清理。" :
      job.cleanup?.detached ? "已停止做种，合集任务已移除。其他集按各自规则管理。" :
      "按集记录进度和到期时间。等已选集全部完成后才能清理，首次清理会停止整个合集做种。", "detail-note");
  }
  detailField(moving && !terminal && job.state === "sent" ? "迁移前目录" : "保存目录", job.actual_path || job.save_path, "path");
  detailField("订阅指定目录", job.actual_path && job.actual_path !== job.save_path && job.save_path, "path");
  detailField("选源说明", (!terminal || archived) && job.selection_note, "detail-note");
  detailField("文件整理", !terminal && job.layout_warning, "cleanup-issue");
  const cleanup = byId("details-cleanup");
  if (job.cleanup && !archived) {
    cleanup.append(node("h4", "单集管理"));
    cleanupView(cleanup, true)(job, moving);
  }
}

function drawDetails() {
  if (!activeDetails) return;
  const {list, id} = activeDetails;
  const item = dashboard[list].find(entry => entry.id === id);
  if (!item) {
    detailsDialog.open = false;
    return;
  }
  byId("details-fields").replaceChildren();
  byId("details-cleanup").replaceChildren();
  if (list === "subscriptions") subscriptionDetails(item);
  else downloadDetails(item);
}

function openDetails(list, id) {
  activeDetails = {list, id};
  detailsDialog.label = list === "subscriptions" ? "订阅详情" : "下载详情";
  formMessage("details-msg", "");
  drawDetails();
  detailsDialog.open = true;
}

byId("details-close").onclick = () => { detailsDialog.open = false; };
detailsDialog.addEventListener("wa-hide", event => {
  if (event.target === detailsDialog) activeDetails = null;
});
detailsDialog.addEventListener("wa-after-show", () => {
  detailsDialog.shadowRoot.querySelector('[part~="body"]').scrollTop = 0;
});

// The server filters before counting and slicing. Keep each tab's query between visits.
function dashboardList(name, label, placeholder) {
  const list = byId(name);
  const heading = list.parentElement.querySelector(".section-head");
  const filter = byId("list-filter").content.firstElementChild.cloneNode(true);
  const query = filter.querySelector("wa-input");
  const clear = filter.querySelector("wa-button");
  const pager = byId("list-pager").content.firstElementChild.cloneNode(true);
  const size = pager.querySelector("wa-select");
  const prev = pager.querySelector(".prev-page");
  const next = pager.querySelector(".next-page");
  const numbers = pager.querySelector(".page-numbers");
  const total = pager.querySelector(".page-total");
  const count = heading.querySelector(".count");
  const params = {page: 1, page_size: 10, query: ""};
  // An untouched wa-input can be null when a saved session skips the login reset.
  const searchText = () => (query.value ?? "").trim();
  let timer, composing = false, pagerKey = "";
  filter.setAttribute("aria-label", label);
  query.id = name + "-query";
  query.setAttribute("aria-label", "搜索" + label);
  query.setAttribute("placeholder", placeholder);
  clear.id = name + "-clear";
  prev.id = name + "-prev";
  next.id = name + "-next";
  pager.setAttribute("aria-label", label + "分页");
  heading.append(filter);
  list.after(pager);

  async function load(page, jump = false) {
    clearTimeout(timer);
    const text = searchText();
    params.page = text === params.query ? Math.max(1, page) : 1;
    params.query = text;
    params.page_size = Number(size.value);
    list.setAttribute("aria-busy", "true");
    try {
      const applied = await refreshDashboard();
      if (applied && jump && list.getClientRects().length) window.scrollTo(0, 0);
    } catch (error) {
      if (dashboard) notify(error.message);
    } finally {
      list.removeAttribute("aria-busy");
    }
  }

  function searchLater() {
    clear.hidden = !query.value;
    clearTimeout(timer);
    if (!composing && searchText() !== params.query) timer = setTimeout(() => load(1), 300);
  }
  query.addEventListener("compositionstart", () => { composing = true; clearTimeout(timer); });
  query.addEventListener("compositionend", () => { composing = false; searchLater(); });
  query.oninput = searchLater;
  query.onkeydown = event => {
    if (event.isComposing || composing) return;
    if (event.key === "Enter") { event.preventDefault(); load(1); }
    if (event.key === "Escape" && query.value) clear.click();
  };
  clear.onclick = () => {
    query.value = "";
    clear.hidden = true;
    query.focus();
    load(1);
  };
  prev.onclick = () => load(params.page - 1, true);
  next.onclick = () => load(params.page + 1, true);
  size.onchange = () => load(1, true);

  function update({page, pages, total: matches}) {
    params.page = page;
    setRowText(count, matches);
    pager.hidden = matches <= 10 && params.page_size === 10;
    prev.disabled = page <= 1;
    next.disabled = page >= pages;
    if (pagerKey === page + "/" + pages) return;
    pagerKey = page + "/" + pages;
    setRowText(total, page + " / " + pages);
    numbers.replaceChildren();
    const start = Math.max(1, Math.min(page - 2, pages - 4));
    const end = Math.min(pages, start + 4);
    for (const n of new Set([1, ...Array.from({length: end - start + 1}, (_, i) => start + i), pages])) {
      if ((n === start && start > 2) || (n === pages && end < pages - 1)) numbers.append(node("span", "…"));
      const button = makeButton(String(n), "page-number", "plain");
      button.setAttribute("aria-label", "第 " + n + " 页");
      if (n === page) button.setAttribute("aria-current", "page");
      else button.onclick = () => load(n, true);
      numbers.append(button);
    }
  }

  function reset(keepSize = false) {
    clearTimeout(timer);
    composing = false;
    params.page = 1;
    params.query = query.value = "";
    if (!keepSize) {
      params.page_size = 10;
      size.value = "10";
    }
    clear.hidden = true;
  }
  return {params, update, reset, load};
}

const lists = {
  subscriptions: dashboardList("subscriptions", "我的订阅", "搜索剧名或保存目录"),
  history: dashboardList("history", "下载记录", "搜片名、集号、资源或目录")
};

const sourceButtons = [...byId("history-sources").querySelectorAll("wa-button")];
function selectSource(source) {
  lists.history.params.source = source;
  for (const button of sourceButtons) {
    const selected = button.dataset.source === source;
    button.toggleAttribute("data-selected", selected);
    button.setAttribute("aria-pressed", String(selected));
  }
}
for (const button of sourceButtons) button.onclick = () => {
  selectSource(button.dataset.source);
  lists.history.load(1);
};
const subtitles = initSubtitles({byId, node, makeButton, api, notify, confirmAction, history: () => dashboard.history});
const sources = initSources({
  byId, node, makeButton, api, notify, confirmAction, openFolders, setupDirectoryPicker,
  seriesFolderName, seriesFolderPath, refreshAfterSave
});
byId("movie-sources").onclick = () => {
  const mode = byId("movie-mode").value;
  const title = ["title", "all"].includes(mode);
  const quality = byId("movie-resolution").value;
  switchView("sources", {kind:mode === "all" ? "tv" : "movie", query:title ? byId("movie-query").value : "",
    year:byId("movie-year").value, quality:quality === "all" ? "any" : quality});
  if (!title) notify("多站搜索使用片名，请填写作品名。");
};
byId("subscribe-sources").onclick = () => {
  openSourcesAfterClose(dialog,{kind:"tv",query:byId("query").value,tracking:true});
};
const scraper = initScraper({byId, api, makeButton, confirmAction, notify});
const seeding = initSeeding({byId, node, api, confirmAction});
byId("seed-notice").onclick = () => switchView("seeding");
const movies = initMovies({
  byId, node, makeButton, api, notify, formMessage, fileSize, confirmAction,
  openSource: target => switchView("sources", target),
  openFolder: input => openFolders(input), getDashboard: () => dashboard,
  showDownloads: () => {
    lists.history.reset(true);
    selectSource("manual");
    switchView("downloads");
    return lists.history.load(1);
  }
});

const drawSubscriptions = keyedList("subscriptions", "还没有订阅。添加一部剧开始追更。", subscriptionView);
const drawHistory = keyedList("history", "暂无下载记录。提交下载任务后，记录会出现在这里。", downloadView);
const staleWarning = warningMessage("下载器暂未响应。进度和速度来自上次查询，暂无记录的任务无法确认下载状态。");

function drawDashboard(poll = false) {
  const d = dashboard;
  const schedule = !d.configured ? "请先配置下载器。" : d.running ? "正在检查订阅…" :
    "每 " + d.settings.interval + " 分钟检查" + (d.next_check ? " · 下次 " + timeLabel(d.next_check) : "");
  setRowText(byId("schedule"), schedule);
  byId("seed-notice").hidden = !d.seeding_notice;
  if (d.seeding_notice) setRowText(byId("seed-notice"), d.seeding_notice + " · 查看做种监控");
  byId("check").disabled = !d.configured || !d.can_check || d.running;
  byId("move-queue").hidden = d.subscription_count < 2 || movingId() == null;
  lists.subscriptions.update(d.pagination.subscriptions);
  lists.history.update(d.pagination.history);
  drawSubscriptions(d.subscriptions, !!lists.subscriptions.params.query);
  drawHistory(d.history, !!lists.history.params.query);
  if (detailsDialog.open) {
    // Keep focus, scroll position and the existing cleanup forecast during progress checks.
    const sub = poll && activeDetails?.downloadField && d.subscriptions.find(s => s.id === activeDetails.id);
    if (sub) {
      setRowText(activeDetails.downloadField, downloadedLabel(sub, true));
      if (activeDetails.checkField) setRowText(activeDetails.checkField, lastCheck(sub));
    } else drawDetails();
  }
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
    else input.value = seriesFolderPath(option.dataset.path, picker.dataset.folder);
    if (input === subForm.elements.save_path) newCleanup.update();
  };
  input.oninput = () => {
    picker.value = "__custom__";
    if (input === subForm.elements.save_path) newCleanup.update();
  };
}

function drawFolderStart() {
  const enabled = dashboard.folder_browsing;
  byId("folder-start-path").textContent = enabled
    ? folderPath(dashboard.folder_root, dashboard.folder_start) : "尚未在 Docker 中授权文件夹";
  byId("folder-start-edit").textContent = enabled ? "更改起点" : "配置说明";
}

async function openFolders(input, start = dashboard.folder_start, previewPathFor) {
  const settingStart = input === null;
  const movie = input === byId("movie-path") && input?.dataset.folder;
  const picker = input === movePath ? byId("move-picker") :
    input === byId("src-path") ? byId("src-parent") :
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
  folderAppend.hidden = !enabled || !(picker || movie);
  folderAppend.textContent = movie ? "在所选目录下追加电影和版本文件夹" :
    input === movePath ? "在所选目录下追加原文件夹名" : "在所选目录下追加剧名文件夹";
  if (!folderDialog.open) folderAppend.checked = !!(picker || movie);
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
  byId("folder-refresh").onclick = () => openFolders(input, start, previewPathFor);
  folderUp.onclick = () => openFolders(input, start.split("/").slice(0, -1).join("/"), previewPathFor);
  let selected = null, root, savingStart = false;
  const parentPath = () => folderPath(root, selected.dataset.path);
  const savePath = () => (picker || movie) && folderAppend.checked ?
    seriesFolderPath(parentPath(), movie || picker.dataset.folder) : parentPath();
  function preview() {
    if (!tree.isConnected) return;
    if (!selected) {
      folderAccept.disabled = true;
      byId("folder-path").textContent = "请选择文件夹";
      return;
    }
    const path = previewPathFor ? previewPathFor(savePath()) : savePath();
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
    if (!selected || folderAccept.disabled || !tree.isConnected) return;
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
    if (movie || previewPathFor) input.dispatchEvent(new Event("input", {bubbles: true}));
    if (input === settingsForm.elements.save_path) settingsDirty = true;
    if (input === movePath) movePathChanged();
    if (input === subForm.elements.save_path) newCleanup.update();
    if (input === directoryForm.elements.path && !editingDirectoryId &&
        (!directoryForm.elements.name.value?.trim() || directoryForm.elements.name.value === autoDirectoryName)) {
      autoDirectoryName = Array.from(parentPath().split("/").pop()).slice(0, 80).join("");
      directoryForm.elements.name.value = autoDirectoryName;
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
  autoDirectoryName = "";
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
        await refreshAfterSave(result.message);
      } catch (e) { notify(e.message); }
      finally { remove.disabled = false; }
    };
    actions.append(edit, remove);
    row.append(details, actions);
    list.append(row);
  }
}

let dashboardRequest = 0;
async function refreshDashboard({poll = false} = {}) {
  const request = ++dashboardRequest;
  let d;
  try {
    d = await api("dashboard", {subscriptions: lists.subscriptions.params, history: lists.history.params});
  } catch (error) {
    if (request !== dashboardRequest) return;
    throw error;
  }
  // A poll started before a subscription change must not overwrite its result.
  if (request !== dashboardRequest) return;
  const previous = dashboard ? new Map(dashboard.subscriptions.map((s) => [s.id, s])) : null;
  dashboard = d;
  if (pendingTokenId !== null && !d.agent_tokens.some((token) => token.id === pendingTokenId)) clearPendingToken();
  byId("downloads-error").textContent = "";
  drawDashboard(poll);
  if (view === "parameters") drawDirectories();
  if (view === "settings") drawAgents();
  if (previous && canPollDashboard()) {
    const moved = d.subscriptions.find((s) => !s.move && previous.get(s.id)?.move?.save_path === s.save_path);
    const changed = d.subscriptions.find((s) => s.quality_warning && s.quality_warning !== previous.get(s.id)?.quality_warning);
    if (moved) notify("《" + moved.title + "》第 " + moved.season + " 季目录迁移完成");
    else if (changed) notify(changed.title + "：" + changed.quality_warning);
  }
  return true;
}

async function refreshAfterSave(message, detail = null) {
  let failed = false;
  try { await refreshDashboard(); }
  catch {
    failed = true;
    message += "。列表刷新失败，请刷新页面核对。";
  }
  if (detail && detail === activeDetails) formMessage("details-msg", message, failed);
  else if (dashboard) notify(message);
  return !!dashboard && !failed;
}

async function enter() {
  await refreshDashboard();
  if (!dashboard) return;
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
for (const name of mainViews) byId("nav-" + name).onclick = () => switchView(name);
settingsForm.oninput = settingsForm.onchange = () => { settingsDirty = true; };
settingsForm.onsubmit = async (event) => {
  event.preventDefault();
  const button = byId("save-settings");
  if (button.disabled) return;
  const data = Object.fromEntries(new FormData(settingsForm));
  settingsForm.inert = button.disabled = true;
  formMessage("settings-msg", "正在验证连接…");
  try {
    const response = await api("settings", data);
    settingsForm.elements.api_key.value = settingsForm.elements.qb_pass.value = "";
    formMessage("settings-msg", response.message);
    if (await refreshAfterSave(response.message)) {
      fillSettings();
      if (view === "settings" && !settingsForm.hidden) switchView("home");
    }
  } catch (e) { if (dashboard) formMessage("settings-msg", e.message, true); }
  finally { settingsForm.inert = button.disabled = false; }
};
directoryForm.onsubmit = async (event) => {
  event.preventDefault();
  const button = byId("directory-submit");
  if (button.disabled) return;
  const data = Object.fromEntries(new FormData(directoryForm));
  data.action = editingDirectoryId ? "update" : "add";
  if (editingDirectoryId) data.id = editingDirectoryId;
  directoryForm.inert = byId("directory-list").inert = button.disabled = true;
  formMessage("directory-msg", "正在保存…");
  try {
    const result = await api("directory", data);
    resetDirectoryForm();
    await refreshAfterSave(result.message);
  } catch (e) { if (dashboard) formMessage("directory-msg", e.message, true); }
  finally { directoryForm.inert = byId("directory-list").inert = button.disabled = false; }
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
  } catch (e) { if (dashboard) formMessage("password-msg", e.message, true); }
  finally { button.disabled = false; }
};
agentTokenForm.onsubmit = async (event) => {
  event.preventDefault();
  if (!byId("agent-token-once").hidden) { notify("请先保存并关闭当前令牌"); return; }
  const button = byId("agent-token-submit");
  if (button.disabled) return;
  button.disabled = true;
  formMessage("agent-token-msg", "");
  try {
    const result = await api("agent-token", {action: "create", name: agentTokenForm.elements.name.value});
    agentTokenForm.reset();
    pendingTokenId = result.id;
    byId("agent-token-value").value = result.token;
    byId("agent-token-once").hidden = false;
    formMessage("agent-token-msg", result.message);
    await refreshDashboard();
  } catch (e) { if (dashboard) formMessage("agent-token-msg", e.message, true); }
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
byId("agent-token-close").onclick = clearPendingToken;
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
  ++searchGeneration;
  searchPosition = {button, top: dialogBody().scrollTop};
  chosen = item;
  byId("finder").hidden = true;
  subForm.hidden = false;
  subForm.reset();
  subForm.querySelector("wa-button[type=submit]").disabled = false;
  byId("mode").value = "future";
  const hasSeason = Number.isInteger(item.season) && item.season >= 0;
  subForm.elements.season.value = hasSeason ? item.season : "";
  byId("season").toggleAttribute("readonly", hasSeason);
  byId("season").setAttribute("label", hasSeason ? "季号（已识别）" : "季号（请确认）");
  byId("season-hint").hidden = false;
  byId("season-hint").textContent = hasSeason
    ? "季号来自 COLAPT 搜索结果，订阅会跟踪这一季。"
    : "搜索结果未标注季号，请根据站点条目信息填写。不会默认按第 1 季处理。";
  setupDirectoryPicker(byId("directory-picker"), subForm.elements.save_path, seriesFolderName(item.title));
  newCleanup.reset();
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
function resetSearch() {
  ++searchGeneration;
  chosen = null;
  searchPosition = null;
  byId("pager").hidden = true;
  byId("results").replaceChildren();
  byId("search-msg").textContent = "从 COLAPT 搜索你要追的电视剧或番剧。";
}
byId("query").oninput = resetSearch;
byId("add").onclick = () => {
  if (!dashboard.configured) { switchView("settings"); return; }
  resetSearch();
  byId("finder").hidden = false; subForm.hidden = true;
  byId("query").value = "";
  dialog.open = true;
};
dialog.addEventListener("wa-hide", (event) => {
  if (event.target === dialog) resetSearch();
});
dialog.addEventListener("wa-after-show", (event) => {
  if (event.target !== dialog) return;
  dialogBody().scrollTop = 0;
  byId("query").focus({preventScroll: true});
});
byId("back").onclick = () => {
  ++searchGeneration;
  chosen = null;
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
  if (!chosen || button.disabled) return;
  const generation = searchGeneration;
  button.disabled = true;
  const formData = new FormData(subForm);
  const data = Object.fromEntries(formData);
  data.resolutions = formData.getAll("resolutions");
  data.media_id = chosen.id;
  if (data.mode !== "from") data.start = null;
  try {
    if (Array.from(data.save_path.trim()).length > 1024) throw new Error("订阅目录不能超过 1024 个字符，请缩短路径。");
    data.cleanup = newCleanup.read();
    if (data.cleanup.days) {
      const warning = cleanupHint(data.save_path);
      const message = [byId("chosen-title").textContent + " · 第 " + data.season + " 季", data.save_path, cleanupSummary(data.cleanup),
        warning || "符合条件的 qBittorrent 任务和 NAS 文件到期后会被删除，无法撤销。",
        !warning && (dashboard.pack_cleanup_hint || packRemovalNotice)].filter(Boolean).join("\n");
      if (!(await confirmAction(warning ? "保存清理规则并订阅？" : "开启自动清理？", message,
        warning ? "保存并订阅" : "开启并订阅"))) return;
    }
    if (generation !== searchGeneration) return;
    const result = await api("subscribe", data);
    if (generation === searchGeneration) dialog.open = false;
    lists.subscriptions.reset(true);
    await refreshAfterSave(result.message);
  } catch (err) {
    if (generation === searchGeneration) byId("sub-error").textContent = err.message;
    else notify(err.message);
  } finally {
    if (generation === searchGeneration) button.disabled = false;
  }
};

function canPollDashboard() {
  return (view === "home" || view === "downloads") && !document.hidden && !shell.hidden &&
    !dialog.open && !cleanupDialog.open && !moveDialog.open && !confirmDialog.open &&
    (!detailsDialog.open || activeDetails?.list === "subscriptions");
}

setInterval(async () => {
  if (refreshing || !canPollDashboard()) return;
  refreshing = true;
  try { await refreshDashboard({poll: true}); }
  catch (e) {
    if (dashboard) {
      byId("schedule").textContent = e.message;
      byId("downloads-error").textContent = e.message;
    }
  }
  finally { refreshing = false; }
}, 4000);
(async () => {
  try { if ((await api("session")).authenticated) await enter(); else showLogin(); }
  catch (e) { showLogin(); byId("login-error").textContent = e.message; }
})();
