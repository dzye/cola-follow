export function initSeeding({byId, node, api, confirmAction}) {
  const minimum = byId("seed-minimum"), save = byId("seed-save"), refresh = byId("seed-refresh");
  const rows = byId("seed-rows"), summary = byId("seed-summary"), stamp = byId("seed-time");
  const status = byId("seed-status"), feedback = byId("seed-feedback");
  let generation = 0, dirty = false, last = null;

  function draw(data) {
    rows.replaceChildren();
    summary.hidden = !!data.error;
    stamp.textContent = data.checked_at ? new Date(data.checked_at * 1000).toLocaleTimeString() + " 检查" : "";
    status.textContent = data.error || (data.unknown ? data.unknown + " 个任务含未识别的 Tracker 或没有 Tracker，无法确认归属时会跳过自动清理。" : "");
    if (data.error) return;
    const floor = data.minimum;
    const sites = [...data.sites].sort((a, b) => a.healthy - b.healthy);
    const low = sites.filter(s => s.healthy < floor).length;
    summary.textContent = floor ? (low ? low + " 站不足" : "全部达标") + " · 下限 " + floor : "保护已关闭";
    const header = node("div", null, "seed-line seed-head");
    for (const text of ["站点", "总任务", "下载中", "qB 做种", "Tracker 正常", "做种保护"]) header.append(node("span", text));
    rows.append(header);
    for (const site of sites) {
      const line = node("div", null, "seed-line");
      const gap = floor - site.healthy;
      const state = !floor ? "未启用" : gap > 0 ? "缺 " + gap + " 个" : gap === 0 ? "已到下限" : "达标";
      line.append(node("strong", site.label));
      for (const [key, label] of [["total", "总任务"], ["downloading", "下载中"], ["seeding", "qB 做种"], ["healthy", "Tracker 正常"]]) {
        const cell = node("span", site[key]);
        cell.prepend(node("small", label));
        line.append(cell);
      }
      line.append(node("span", state, gap > 0 ? "state seed-low" : "state"));
      if (site.seeding > site.healthy) {
        line.append(node("p", (site.seeding - site.healthy) + " 个做种任务的 Tracker 未确认正常，未计入下限。", "meta"));
      }
      rows.append(line);
    }
  }

  const form = byId("seed-form"), stations = byId("seed-stations"), options = byId("seed-options");
  const field = key => byId("seed-" + key);
  const master = field("auto-enabled");
  const numbers = ["minutes", "consecutive", "parallel", "max_mb", "reserve_gb", "min_seeds", "days"];
  const strings = ["directory", "order", "hr", "free"];
  const hints = {required: "有常规保种要求", unknown: "H&R 未知", item: "逐种核对 H&R"};
  const states = {pending: "待核实", active: "已添加", removing: "清理待核实", removed: "已清理", abandoned: "已跳过"};
  let timer, revision;

  function showMasterState() {
    const cfg = last.policy;
    if (master.checked !== (cfg.auto_enabled === true)) {
      field("enabled").textContent = master.checked ? "保存后开启" : "保存后关闭";
      return;
    }
    field("enabled").textContent = !master.checked ? "已关闭" : !last.minimum ? "下限为 0，已暂停" :
      cfg.enabled.length ? cfg.enabled.length + " 站开启补种" : "已开启，未选站点";
  }

  function displaySettings(data) {
    const cfg = data.policy;
    field("interval").textContent = "当前 qBittorrent 的全部任务 · 每 " + cfg.minutes + " 分钟检查一次";
    if (!dirty) {
      revision = cfg.revision;
      minimum.value = String(data.minimum);
      master.checked = cfg.auto_enabled === true;
      for (const key of [...numbers, ...strings]) field(key).value = String(cfg[key]);
      stations.replaceChildren();
      for (const site of data.stations) {
        const line = node("div"), box = node("wa-checkbox", site.label);
        box.id = "seed-site-" + site.id;
        box.checked = cfg.enabled.includes(site.id);
        box.value = site.id;
        line.append(box, node("p", hints[site.risk], "meta"));
        if (master.checked && box.checked && data.minimum && !data.error) {
          const blocked = (site.risk === "required" && cfg.hr === "exclude") || (site.risk === "unknown" && cfg.hr !== "all");
          line.append(node("p", blocked ? "当前 H&R 条件会跳过本站" : site.message || "等待定时检查", "meta"));
        }
        stations.append(line);
      }
    }
    showMasterState();
    field("history").hidden = !data.recent.length;
    const labels = new Map(data.stations.map(s => [s.id, s.label]));
    field("recent").replaceChildren(...data.recent.map(job => {
      const item = node("div");
      const retention = job.days ? "至少 " + job.days + " 天" : "永久保留";
      item.append(node("strong", (labels.get(job.site) || job.site) + " #" + job.rid + " · " + states[job.state]),
        node("p", [new Date(job.created * 1000).toLocaleString(), (job.size / 1e6).toFixed(2) + " MB", retention].join(" · "), "meta"),
        node("p", job.path, "meta"));
      if (job.state === "pending") {
        const button = node("wa-button", "核实并跳过");
        button.appearance = "outlined";
        button.onclick = async () => {
          const current = generation;
          if (!await confirmAction("跳过这条补种记录？",
              "提交满 10 分钟且原下载器查不到对应任务和文件时，允许另选资源。原种不会重试，已有文件不会删除。", "核实并跳过")) return;
          if (current !== generation) return;
          button.disabled = true;
          try {
            await api("seeding/abandon", {id: job.id});
            if (current === generation) await load();
          } catch (e) {
            note.textContent = e.message;
            button.disabled = false;
          }
        };
        const note = node("p", "原站暂停新增，请先在 qB 中核对任务。", "hint");
        item.append(note, button);
      }
      return item;
    }));
  }

  function busy(value) {
    refresh.disabled = value;
    for (const el of form.querySelectorAll("wa-checkbox,wa-select,wa-input")) el.disabled = value || !last;
    save.disabled = value || !last || !dirty;
    clearTimeout(timer);
    if (!value) timer = setTimeout(tick, (last?.policy.minutes || 5) * 60000);
  }

  function tick() {
    if (!document.hidden && !byId("shell").hidden && !byId("seeding").hidden && !dirty) load();
    else timer = setTimeout(tick, (last?.policy.minutes || 5) * 60000);
  }

  async function load() {
    if (refresh.disabled) return;
    const current = generation;
    busy(true);
    try {
      const data = await api("seeding", {});
      if (current !== generation) return;
      last = data;
      displaySettings(data);
      draw(data);
    } catch (e) {
      if (current === generation) {
        last = null;
        draw({error: e.message});
      }
    } finally {
      if (current === generation) busy(false);
    }
  }

  function changed() {
    if (!last || refresh.disabled) return;
    dirty = true;
    showMasterState();
    feedback.textContent = "修改尚未保存";
    save.disabled = false;
  }
  form.addEventListener("input", changed);
  form.addEventListener("change", changed);
  form.noValidate = true;
  form.onsubmit = async event => {
    event.preventDefault();
    if (save.disabled) return;
    const current = generation, value = Number(minimum.value);
    const policy = {revision, auto_enabled: master.checked === true,
      enabled: [...stations.querySelectorAll("wa-checkbox")].filter(el => el.checked).map(el => el.value)};
    for (const key of ["minimum", ...numbers]) {
      const el = field(key), n = Number(el.value);
      if (!el.value || !Number.isInteger(n) || n < Number(el.min) || n > Number(el.max)) {
        if (options.contains(el)) options.open = true;
        feedback.textContent = el.label + "须为 " + el.min + " 至 " + el.max + " 的整数";
        el.focus();
        return;
      }
      if (key !== "minimum") policy[key] = n;
    }
    for (const key of strings) policy[key] = field(key).value.trim();
    if (policy.enabled.length && !policy.directory) {
      options.open = true;
      feedback.textContent = "请填写 qB 保种目录";
      field("directory").focus();
      return;
    }
    const warnings = [];
    if (value < last.minimum) warnings.push("下一轮自动清理可能移除之前受保护的到期任务和文件。");
    const enabled = last.stations.filter(s => policy.enabled.includes(s.id));
    if (policy.auto_enabled && value && enabled.length && (!last.policy.auto_enabled || !last.minimum ||
        enabled.some(s => !last.policy.enabled.includes(s.id)) ||
        [...numbers, ...strings].some(k => policy[k] !== last.policy[k]))) {
      warnings.push("将为 " + enabled.map(s => s.label).join("、") + " 自动下载，每个最多 " + policy.max_mb + " MB。");
      if (policy.free !== "only") warnings.push("可能消耗站点下载流量。");
      if (policy.hr !== "exclude") warnings.push("可能产生 H&R 义务，请先核对站规。");
      if (policy.days) warnings.push("保留 " + policy.days + " 天后，符合条件的补种任务和文件将自动删除。");
    }
    if (warnings.length && !await confirmAction(value ? "确认修改做种设置？" : "关闭做种保护？",
        warnings.join(" "), "确认保存")) return;
    if (generation !== current) return;
    busy(true);
    try {
      const result = await api("seeding/save", {minimum: value, policy});
      if (current !== generation) return;
      dirty = false;
      Object.assign(last, result);
      feedback.textContent = value ? "已保存，每站至少保留 " + value + " 个做种。" : "已关闭保护并暂停自动补种。";
      displaySettings(last);
      draw(last);
    } catch (e) {
      if (current === generation) feedback.textContent = e.message;
    } finally {
      if (current === generation) busy(false);
    }
  };
  refresh.onclick = load;
  return {load, reset() {
    generation++;
    dirty = false;
    last = null;
    stations.replaceChildren();
    master.checked = false;
    field("enabled").textContent = "";
    field("recent").replaceChildren();
    minimum.value = field("directory").value = feedback.textContent = "";
    draw({error: "正在检查…"});
    busy(false);
    clearTimeout(timer);
  }};
}
