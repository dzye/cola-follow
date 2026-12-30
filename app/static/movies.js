function published(value) {
  const date = new Date(value);
  return value && Number.isFinite(date.getTime()) ? date.toLocaleDateString("zh-CN") : "";
}

export function initMovies(ui) {
  const {byId, node, makeButton, api, notify, formMessage, fileSize, confirmAction, openFolder, getDashboard, showDownloads} = ui;
  const searchForm = byId("movie-search-form"), query = byId("movie-query"), mode = byId("movie-mode");
  const results = byId("movie-results"), dialog = byId("movie-dialog"), detail = byId("movie-detail");
  const versions = byId("movie-versions"), sort = byId("movie-sort");
  const form = byId("movie-download-form"), path = byId("movie-path"), preset = byId("movie-preset");
  const back = byId("movie-back"), submit = byId("movie-submit"), reminder = byId("movie-notify");
  const body = () => dialog.shadowRoot.querySelector('[part~="body"]');
  let searchGeneration = 0, versionGeneration = 0, submitting = false;
  let selection = null;

  function pager(id, page, pages, load) {
    const nav = byId(id);
    nav.hidden = !(pages > 1);
    nav.querySelector("span").textContent = page + " / " + pages;
    const [prev, next] = nav.querySelectorAll("wa-button");
    prev.disabled = page <= 1;
    next.disabled = page >= pages;
    prev.onclick = () => load(page - 1);
    next.onclick = () => load(page + 1);
  }

  function movieInfo(movie, summary = false) {
    const row = node("div", null, "movie-info");
    const cover = byId("movie-poster").content.firstElementChild.cloneNode(true);
    // Only use the local poster endpoint. Failed image loads keep the inline placeholder.
    if (movie.poster_url?.startsWith("/api/movies/poster?")) {
      const img = node("img");
      img.alt = "";
      img.loading = "lazy";
      img.referrerPolicy = "no-referrer";
      img.onerror = () => img.remove();
      img.src = movie.poster_url;
      cover.append(img);
    }
    const text = node("div", null, "movie-caption");
    const heading = node("h3", movie.title);
    if (movie.year) heading.append(node("span", movie.year, "movie-year"));
    text.append(heading);
    if (movie.original_title && movie.original_title !== movie.title) {
      text.append(node("p", movie.original_title, "meta"));
    }
    const info = [movie.genres, movie.directors && "导演 " + movie.directors].filter(Boolean);
    if (info.length) text.append(node("p", info.join(" · "), "meta"));
    if (!summary) {
      const total = movie.visible_count, count = movie.matched_count;
      if (Number.isInteger(count)) {
        text.append(node("p", count < total ? count + " / " + total + " 个版本符合筛选" :
          count ? count + " 个版本" : "暂无资源", "meta"));
      }
    }
    row.append(cover, text);
    return row;
  }

  function clearResults() {
    ++searchGeneration;
    results.replaceChildren();
    byId("movie-pages").hidden = true;
    formMessage("movie-search-msg", "");
  }

  function filters() {
    const resolution = byId("movie-resolution").value;
    return {
      resolution: resolution === "all" ? "" : resolution,
      subtitle: byId("movie-zh").checked ? "zh" : "",
      seeded: byId("movie-seeded").checked
    };
  }

  const kinds = {movie:"电影", tv:"电视剧", anime:"动画", music:"音乐", private:"独立分组",
    documentary:"纪录片", variety:"综艺"};

  function catalogRow(item, site, page, params) {
    const row = node("article", null, "movie-version catalog-result");
    const info = node("div", null, "movie-release-info");
    const seeds = item.seeds == null ? "做种未知" : item.seeds + " 人做种";
    const fee = item.cost || (item.free == null ? "" : item.free ? "免费" : "非免费");
    const meta = [kinds[item.kind] || "类型未知", "#" + item.id, item.quality,
      item.size > 0 && fileSize(item.size), seeds, fee];
    info.append(node("strong", item.title));
    if (item.extra && item.extra !== item.title) info.append(node("p", item.extra, "meta"));
    info.append(node("p", meta.filter(Boolean).join(" · "), "meta"));
    row.append(info);
    const reason = !item.allowed ? "站点限制下载" : !item.seeds ? "暂无可用做种" :
      ["documentary", "variety", "unknown"].includes(item.kind) ? "暂不支持此类型下载" : "";
    if (reason) row.append(node("span", reason, "hint"));
    else {
      const button = makeButton("选择资源", "sub-action");
      button.onclick = () => ui.openSource({
        kind:item.kind || (/\bS\d{1,3}E\d/i.test(item.title) ? "tv" : "movie"),
        query:params.query, year:params.year, quality:params.resolution || "any",
        selection:{site:site.id, page, id:item.id, title:item.title, kind:item.kind}
      });
      row.append(button);
    }
    return row;
  }

  async function searchAll(params, generation) {
    formMessage("movie-search-msg", "正在读取站点…");
    const config = await api("sources/config", {});
    if (generation !== searchGeneration) return;
    const {plan, sites, groups} = config;
    const order = [...new Set([...plan.order, ...(plan.profiles.private || []), ...groups.private])];
    const active = order.map(id => sites.find(s => s.id === id))
      .filter(s => s?.configured && plan.enabled.includes(s.id));
    if (!active.length) {
      formMessage("movie-search-msg", "请在「多站选源 → 站点管理」配置凭据并启用站点。", true);
      return;
    }
    let pending = active.length, count = 0;
    const failed = new Set();
    function progress() {
      const status = pending ? "正在查询 " + (active.length - pending) + " / " + active.length + " 站" :
        "已查询 " + active.length + " 站";
      const hits = !pending && !count && failed.size < active.length ? "当前页没有匹配的资源" : count + " 条结果";
      formMessage("movie-search-msg", [status, hits, failed.size && failed.size + " 站失败"].filter(Boolean).join(" · "),
        failed.size === active.length);
    }
    progress();
    const queue = active.map(site => {
      const section = node("section", null, "catalog-group");
      const heading = node("h2", site.label), status = node("span", "等待查询", "meta");
      const list = node("div"), more = makeButton("加载更多", "catalog-more");
      const seen = new Set();
      heading.append(status);
      more.hidden = true;
      section.append(heading, list, more);
      results.append(section);
      async function load(page) {
        status.textContent = "查询中…";
        more.disabled = true;
        try {
          const data = await api("sources/search", {...params, site:site.id, page});
          if (generation !== searchGeneration) return;
          failed.delete(site.id);
          for (const item of data.items) {
            if (seen.has(item.id)) continue;
            list.append(catalogRow(item, site, page, params));
            seen.add(item.id);
            ++count;
          }
          status.textContent = seen.size + " 条" + (data.more ? " · 还有下一页" : "");
          more.hidden = !data.more;
          more.textContent = "加载更多";
          more.onclick = () => load(page + 1);
        } catch (e) {
          if (generation !== searchGeneration) return;
          failed.add(site.id);
          status.textContent = e.message;
          more.hidden = false;
          more.textContent = "重试";
          more.onclick = () => load(page);
        } finally {
          if (generation === searchGeneration) {
            more.disabled = false;
            progress();
          }
        }
      }
      return () => load(1);
    });
    // Bound outstanding requests and stop dispatching an obsolete search.
    async function worker() {
      while (generation === searchGeneration && queue.length) {
        await queue.shift()();
        if (generation !== searchGeneration) return;
        --pending;
        progress();
      }
    }
    await Promise.all(Array.from({length:Math.min(4, queue.length)}, worker));
  }

  async function search(page) {
    clearResults();
    const generation = searchGeneration;
    const term = (query.value || "").trim();
    if (!term) { query.focus(); return; }
    if (mode.value !== "all" && !getDashboard()?.configured) {
      formMessage("movie-search-msg", "请先在「连接设置」中配置站点与下载器。", true);
      return;
    }
    const criteria = filters();
    const params = {query: term, mode: mode.value, year: byId("movie-year").value || "", ...criteria, page};
    try {
      if (mode.value === "all") return await searchAll(params, generation);
      formMessage("movie-search-msg", "正在搜索电影…");
      const data = await api("movies/search", params);
      if (generation !== searchGeneration) return;
      const empty = data.pages > 1 ? "本页没有匹配的电影，可继续翻页。" : "没有匹配的电影，请更换关键词或调整筛选条件。";
      formMessage("movie-search-msg", data.message || (data.items.length ? "" : empty));
      for (const movie of data.items) {
        const row = node("article", null, "movie-result");
        const button = makeButton("查看版本", "sub-action");
        button.setAttribute("aria-haspopup", "dialog");
        button.setAttribute("aria-label", "查看版本 · " + movie.title);
        button.onclick = () => openMovie(movie, criteria);
        row.append(movieInfo(movie), button);
        results.append(row);
      }
      pager("movie-pages", data.page, data.pages, search);
      if (page > 1 || results.getBoundingClientRect().top < 0) searchForm.scrollIntoView({block: "start"});
    } catch (e) {
      if (generation === searchGeneration) formMessage("movie-search-msg", e.message, true);
    }
  }

  function releaseInfo(version) {
    const info = node("div", null, "movie-release-info");
    const quality = [version.resolution || "清晰度未标注", version.source, version.video_codec, version.hdr];
    info.append(node("strong", quality.filter(Boolean).join(" · ")));
    const seeders = Number.isInteger(version.seeders) ? version.seeders + " 人做种" : "做种人数未知";
    const languages = {zh: "中文", "zh-Hans": "简体中文", "zh-Hant": "繁体中文", en: "英文"};
    const subtitles = version.subtitles?.length ?
      "字幕 " + version.subtitles.map((s) => Object.hasOwn(languages, s) ? languages[s] : s).join("、") : "字幕未标注";
    const size = version.size_bytes == null ? "" : fileSize(Number(version.size_bytes));
    const meta = [size, seeders, subtitles, published(version.published_at)];
    info.append(node("p", meta.filter(Boolean).join(" · "), "meta"), node("p", version.release_name, "release"));
    return info;
  }

  async function loadVersions(movie, criteria, page) {
    const generation = ++versionGeneration;
    versions.replaceChildren();
    byId("movie-version-pages").hidden = true;
    formMessage("movie-version-msg", "正在读取版本…");
    try {
      const data = await api("movies/versions", {media_id: movie.media_id, ...criteria, page, sort: sort.value});
      if (generation !== versionGeneration) return;
      const empty = data.pages > 1 ? "本页没有符合筛选的版本，可继续翻页。" :
        criteria.resolution || criteria.subtitle || criteria.seeded ? "没有符合条件的版本，请返回调整筛选。" : "这部电影暂无资源。";
      formMessage("movie-version-msg", data.message || (data.items.length ? "" : empty));
      for (const version of data.items) {
        const row = node("article", null, "movie-version");
        const info = releaseInfo(version);
        const label = version.downloaded ? "已提交" : version.download_allowed ? "选择下载" : "不可下载";
        const button = makeButton(label, "sub-action");
        button.disabled = !!version.downloaded || !version.download_allowed;
        if (!version.download_allowed && version.download_denied_reason) {
          info.append(node("p", version.download_denied_reason, "error"));
        }
        button.onclick = () => {
          if (button.disabled || generation !== versionGeneration) return;
          choose(movie, version, data, button);
        };
        row.append(info, button);
        versions.append(row);
      }
      pager("movie-version-pages", data.page, data.pages, load);
    } catch (e) {
      if (generation === versionGeneration) formMessage("movie-version-msg", e.message, true);
    }
    function load(next) {
      loadVersions(movie, criteria, next);
      sort.scrollIntoView({block: "start"});
    }
  }

  function openMovie(movie, criteria) {
    byId("movie-info").replaceChildren(movieInfo(movie, true));
    if (movie.summary) {
      const summary = node("p", movie.summary, "movie-summary");
      byId("movie-info").append(summary);
      if (movie.summary.length > 100) {
        const toggle = makeButton("展开简介", "disclosure", "plain");
        toggle.setAttribute("aria-expanded", "false");
        summary.textContent = movie.summary.slice(0, 100) + "…";
        toggle.onclick = () => {
          const expanded = toggle.getAttribute("aria-expanded") !== "true";
          toggle.setAttribute("aria-expanded", String(expanded));
          summary.textContent = expanded ? movie.summary : movie.summary.slice(0, 100) + "…";
          toggle.textContent = expanded ? "收起简介" : "展开简介";
        };
        byId("movie-info").append(toggle);
      }
    }
    setReview(false);
    sort.value = "seeders";
    sort.onchange = () => loadVersions(movie, criteria, 1);
    dialog.open = true;
    body().scrollTop = 0;
    loadVersions(movie, criteria, 1);
  }

  function showPath() {
    requestAnimationFrame(() => {
      const input = path.shadowRoot.querySelector("input");
      const version = selection?.version;
      const current = (path.value || "").trim().replace(/\/+$/, "");
      const preview = byId("movie-path-preview");
      if (version && current && ![version.folder, version.version_folder].includes(current.split("/").pop())) {
        const dashboard = getDashboard();
        const shared = current === dashboard.settings.save_path || dashboard.directories.some(d => d.path === current);
        preview.textContent = (shared ? "作品目录　" : "若为无目录单文件，将保存到　") + current + "/" + version.folder;
      } else {
        preview.textContent = input?.clientWidth && input.scrollWidth > input.clientWidth ? path.value : "";
      }
    });
  }
  new ResizeObserver(showPath).observe(path);

  function directories(folder) {
    const dashboard = getDashboard();
    const choices = [{name: "默认目录", path: dashboard.settings.save_path}, ...dashboard.directories];
    const preferred = choices.findIndex((dir) => dir.name.trim() === "电影");
    path.dataset.folder = folder;
    preset.replaceChildren();
    for (const [index, dir] of choices.entries()) {
      const option = node("wa-option", dir.name + " · " + dir.path);
      option.setAttribute("value", String(index));
      preset.append(option);
    }
    const custom = node("wa-option", "自定义最终目录");
    custom.setAttribute("value", "custom");
    preset.append(custom);
    preset.value = String(Math.max(0, preferred));
    preset.onchange = () => {
      if (preset.value === "custom") { path.focus(); return; }
      const parent = choices[Number(preset.value)];
      if (!parent) return;
      path.value = parent.path.replace(/\/+$/, "") + "/" + folder;
      showPath();
    };
    preset.onchange();
  }

  function setReview(active) {
    dialog.label = active ? "确认电影下载" : "选择电影版本";
    detail.hidden = active;
    form.hidden = submit.hidden = back.hidden = !active;
    formMessage("movie-submit-msg", "");
  }

  function choose(movie, version, data, button) {
    selection = {movie, version, button, position: body().scrollTop};
    byId("movie-chosen").textContent = movie.title + (movie.year ? " (" + movie.year + ")" : "");
    byId("movie-release").replaceChildren(releaseInfo(version));
    const warnings = [];
    if (data.other_versions) warnings.push("已有该片的其他版本。请确认是否需要再下载一个版本。");
    if (version.seeders === 0) warnings.push("当前没有做种，提交后可能需要等待。");
    byId("movie-warning").textContent = warnings.join(" ");
    byId("movie-warning").hidden = !warnings.length;
    directories(version.folder + "/" + version.version_folder);
    byId("movie-subtitle").hidden = !data.subtitle_available;
    byId("movie-subtitle").checked = !!data.subtitle_default;
    reminder.checked = !!data.notify_available;
    reminder.disabled = !data.notify_available;
    byId("movie-notify-hint").hidden = !!data.notify_available;
    setReview(true);
    body().scrollTop = 0;
    byId("movie-chosen").focus({preventScroll: true});
  }

  function setBusy(active) {
    submitting = form.inert = submit.disabled = back.disabled = active;
  }

  async function download(event) {
    event.preventDefault();
    if (!selection || submitting || !form.reportValidity()) return;
    const {movie, version} = selection;
    const current = selection;
    const data = {media_id: movie.media_id, torrent_id: version.id, revision: version.revision,
      save_path: (path.value || "").trim(), subtitle: byId("movie-subtitle").hidden ? undefined : byId("movie-subtitle").checked,
      notify: !reminder.disabled && reminder.checked, allow_another: false};
    setBusy(true);
    formMessage("movie-submit-msg", "正在核对下载任务…");
    try {
      let result = await api("movies/download", data);
      if (current !== selection) return;
      if (result.confirm) {
        const accepted = await confirmAction("再次下载这部电影？", result.message, "下载此版本");
        if (current !== selection || !accepted) {
          if (current === selection) formMessage("movie-submit-msg", "");
          return;
        }
        result = await api("movies/download", {...data, allow_another: true});
      }
      if (current !== selection) return;
      if (!["sent", "pending"].includes(result.state)) throw new Error(result.message || "提交失败，请检查下载记录。");
      setBusy(false);
      dialog.open = false;
      notify(result.message);
      showDownloads();
    } catch (e) {
      if (current !== selection) return;
      formMessage("movie-submit-msg", e.message, true);
      byId("movie-submit-msg").scrollIntoView({block: "nearest"});
    } finally {
      if (current === selection) setBusy(false);
    }
  }

  dialog.addEventListener("wa-hide", (event) => {
    if (event.target !== dialog) return;
    if (submitting) { event.preventDefault(); return; }
    ++versionGeneration;
    selection = null;
  });
  back.onclick = () => {
    if (!selection || submitting) return;
    const {position, button} = selection;
    selection = null;
    setReview(false);
    body().scrollTop = position;
    button.focus({preventScroll: true});
  };
  path.oninput = () => { preset.value = "custom"; showPath(); };
  byId("movie-browse").onclick = () => openFolder(path);
  byId("movie-history").onclick = () => showDownloads();
  form.onsubmit = submit.onclick = download;
  searchForm.onsubmit = (e) => { e.preventDefault(); search(1); };
  query.oninput = byId("movie-year").oninput = clearResults;
  const allHint = byId("movie-scope").textContent;
  function showMode(value) {
    query.placeholder = {all: "作品名、编号或关键词", title: "中文名或原名", douban: "豆瓣 ID 或链接", imdb: "IMDb ID 或链接"}[value];
    byId("movie-scope").textContent = value === "all" ? allHint : "仅查询 COLAPT 电影目录，选片后可查看各个版本。";
  }
  mode.onchange = () => {
    showMode(mode.value);
    clearResults();
  };
  for (const id of ["movie-resolution", "movie-zh", "movie-seeded"]) byId(id).onchange = clearResults;
  byId("movie-clear").onclick = () => {
    byId("movie-year").value = "";
    byId("movie-resolution").value = "all";
    byId("movie-zh").checked = byId("movie-seeded").checked = false;
    clearResults();
    query.focus();
  };

  return {reset() {
    ++versionGeneration;
    selection = null;
    setBusy(false);
    dialog.open = false;
    clearResults();
    searchForm.reset();
    showMode("all");
    form.reset();
    versions.replaceChildren();
    byId("movie-info").replaceChildren();
    byId("movie-release").replaceChildren();
    byId("movie-chosen").textContent = "";
    byId("movie-path-preview").textContent = "";
    delete path.dataset.folder;
    preset.replaceChildren();
  }};
}
