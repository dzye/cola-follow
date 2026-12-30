"""Read-only selection. No tracker scheduling, link signing or downloader access."""
import json
import re
import unicodedata
from collections import Counter

from .clients import Problem, standard_video_name
from .episodes import episode_range
from .source_audit import Metadata, check_files, protection, selection_risk
from .source_clients import Catalogs, SAMPLES
from .source_config import GROUPS, DEFAULT, SourceSettings
from .source_registry import CHECKIN
from .tracker import RESOLUTIONS, UNKNOWN_RESOLUTION

PAGE_LIMIT = 3
SEASON = re.compile(r"(?<![a-z0-9])s(\d{1,3})(?=e\d|[^a-z0-9]|$)|第\s*(\d{1,3})\s*季", re.I)
RANGE = re.compile(r"(?<![a-z])ep?(\d{1,4})(?:\s*[-~–至]\s*(?:s\d{1,3})?e?p?(\d{1,4}))?(?!\d)", re.I)
CHINESE = re.compile(r"第\s*(\d{1,4})(?:\s*[-~–至]\s*(\d{1,4}))?\s*集")


def declared(row, season):
    if row.scope is not None:
        return row.scope
    seasons = {int(a or b) for a, b in SEASON.findall(row.title + " " + row.extra)}
    if seasons != {season}:
        return set()
    ranges = RANGE.findall(row.title) or CHINESE.findall(row.title + " " + row.extra)
    if not ranges:
        ranges = [("1", n) for n in re.findall(r"全\s*(\d{1,4})\s*集", row.title + " " + row.extra)]
    if len(ranges) != 1:
        return set()
    start, end = ranges[0]
    if end and int(end) - int(start) > 1000:
        return set()
    return episode_range(start + ("-" + end if end else ""))


def normalized(value):
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", value).casefold())


def quality(row):
    found = re.search(r"(?<!\d)(2160p|1080[pi]|720p|576[pi]|480[pi]|4k)\b", row.quality + " " + row.title, re.I)
    return found[1].lower().replace("4k", "2160p") if found else ""


def text(data, key):
    value = data.get(key, "")
    if not isinstance(value, str) or len(value) > 160 or not value.isprintable():
        raise Problem("请检查搜索条件")
    return value.strip()


def valid_release(row):
    return bool(row.title and re.fullmatch(r"[1-9][0-9]{0,18}", row.rid) and int(row.rid) < 2**63)


def catalog_page(value):
    if type(value) is not int or not 1 <= value <= 9999:
        raise Problem("搜索页码无效")
    return value


def evaluate(row, kind, query, year, qualities, free):
    if not valid_release(row):
        return "缺少有效编号或标题"
    if not any(query in normalized(value) for value in (row.title, row.extra)):
        return "关键词未命中"
    if row.kind and row.kind != kind:
        return "类型不同"
    if not row.kind and kind == "movie" and SEASON.search(row.title):
        return "电影搜索跳过含季号的资源"
    years = [row.year] if row.year else re.findall(r"(?<!\d)(?:19|20)\d{2}(?!\d)", row.title)
    if year and year not in years:
        return "年份不同或未知"
    if not row.allowed:
        return "受限或未发布"
    if not row.seeds:
        return "无做种或做种未知"
    if qualities and (quality(row) or UNKNOWN_RESOLUTION) not in qualities:
        return "画质不同或未知"
    if free and row.free is not True:
        return "非免费或计费未知"
    if re.search(r"\b(sample|trailer)\b|预告片|样片|\.rar\b", row.title, re.I):
        return "样片或分卷"
    return ""


def order_for(plan, kind, sub_id="", registry=DEFAULT):
    profiles = plan["profiles"]
    if sub_id and sub_id in profiles:
        return profiles[sub_id]
    if kind in profiles:
        return profiles[kind]
    if kind == "private" or plan["order"] == registry.public:
        return registry.groups[kind]
    return [k for k in plan["order"] if k in registry.groups[kind]]


def select(step, eligible, wanted, rejected, targets, pending, choices, query, season, lock, audit):
    for row, ns in eligible:
        if targets and (quality(row) or UNKNOWN_RESOLUTION) != lock:
            rejected["不符合本次画质锁定"] += 1
            continue
        matches = sorted(ns & pending)
        warn = list(row.warnings)
        if not row.kind:
            warn.append("类型待核对")
        if len(ns) > 1:
            warn.append("合集选集待核验")
        item = dict(site=step["site"], id=row.rid, title=row.title, seeds=row.seeds, quality=quality(row),
                    free=row.free, cost=row.cost, warnings=warn, episodes=sorted(ns & wanted) if targets else [])
        if matches and audit:
            report = audit.check(step, row, matches if targets else [], ns, rejected)
            if not report:
                continue
            item["audit"] = report
            item["warnings"] = [w for w in warn if w != "合集选集待核验"]
        if len(step["candidates"]) < 10:
            step["candidates"].append(item)
        if matches:
            names = [standard_video_name(query, season, n, "") if n else query for n in matches]
            if audit and targets:
                extensions = {f["episode"]: "." + f["path"].rsplit(".", 1)[-1] for f in report["files"]
                              if f["role"] == "视频" and f["episode"]}
                names = [standard_video_name(query, season, n, extensions[n]) for n in matches]
            choices.append(dict(item, episodes=matches if targets else [], names=names))
            pending.difference_update(matches)
    step["rejected"] = dict(rejected)
    step["state"] = "命中候选" if step["candidates"] else "没有合格候选"


class AuditRun:
    """A bad catalog must not cause unlimited metadata requests."""
    def __init__(self, inspector, secrets, season, kind, validate=None):
        self.inspector, self.secrets = inspector, secrets
        self.season, self.kind = season, kind
        self.validate = validate
        self.remaining = 8
        self.per_site = Counter()
        self.results = {}

    def check(self, step, row, requested, declared, rejected):
        site = step["site"]
        key = (site, row.rid, tuple(requested))
        if key not in self.results:
            try:
                report = self(site, row)
                report["risk"] = selection_risk(site, report, requested)
                problem = check_files(report, self.kind, requested, declared)
                if not problem and self.validate:
                    try:
                        self.validate(report, requested)
                    except Problem as exc:
                        problem = str(exc)
                if problem:
                    step.setdefault("blocked", []).append(dict(id=row.rid, reason=problem, audit=report))
                    rejected[problem] += 1
                self.results[key] = None if problem else report
            except Problem as exc:
                rejected[str(exc)] += 1
                self.results[key] = None
        return self.results[key]

    def __call__(self, site, row):
        if not self.remaining or self.per_site[site] >= 4:
            raise Problem("本轮核验达到上限")
        self.remaining -= 1
        self.per_site[site] += 1
        return self.inspector.inspect(site, self.secrets[site]["credential"], row, self.season)


class Preview:
    def __init__(self, store, factory):
        self.settings = SourceSettings(store)
        self.catalogs = Catalogs(factory, self.settings)
        self.metadata = Metadata(self.catalogs)

    def action(self, route, data):
        actions = {"config": lambda _: self.settings.public(), "save": self.settings.configure,
                   "define": self.settings.define, "credentials": self.settings.credentials, "check": self.check, "preview": self.preview,
                   "search": self.search, "inspect": lambda d: self.preview(d, verify=True)}
        if route not in actions:
            raise Problem("未知的选源操作", status=404)
        return actions[route](data)

    def search(self, data):
        """One page of one enabled catalog. Discovery never inspects or signs a torrent."""
        site, query = text(data, "site"), text(data, "query")
        page = catalog_page(data.get("page", 1))
        year, res, subtitle = (text(data, k) for k in ("year", "resolution", "subtitle"))
        keyword = normalized(query)
        if not keyword:
            raise Problem("请输入作品名或编号")
        if (res not in RESOLUTIONS or subtitle not in ("", "zh") or
                (year and not re.fullmatch(r"[0-9]{4}", year))):
            raise Problem("请检查年份、清晰度和字幕筛选条件")
        plan, secrets = self.settings.snapshot()
        token = secrets.get(site, {}).get("credential")
        if site not in plan["enabled"] or not token:
            raise Problem("站点未启用或未配置凭据")
        rows, more = self.catalogs.search(site, token, query, "", None, page)
        items = {}
        for row in rows:
            if not valid_release(row) or row.rid in items:
                continue
            if not any(keyword in normalized(s) for s in (row.title, row.extra)):
                continue
            description = row.title + " " + row.extra
            if year and year not in ([row.year] if row.year else re.findall(r"(?<!\d)\d{4}(?!\d)", description)):
                continue
            if (res and quality(row) != res) or (data.get("seeded") is True and not row.seeds):
                continue
            if subtitle and not row.chinese_subtitles and not re.search(
                    r"中字|中英双语|简繁|简体字幕|繁体字幕|中文字幕|\bCH[ST]\b", description, re.I):
                continue
            # Unmapped categories remain visible. Only the existing verification flow may offer a download.
            kind = row.kind if row.kind in (*GROUPS, "documentary", "variety", "") else "unknown"
            items[row.rid] = dict(id=row.rid, title=row.title, extra=row.extra, kind=kind,
                                  quality=quality(row), seeds=row.seeds, size=row.size, allowed=row.allowed,
                                  free=row.free, cost=row.cost)
        return dict(items=list(items.values()), more=bool(more and page < 9999))

    def check(self, data):
        site = data.get("site")
        if site not in list(self.settings.registry.sites):
            raise Problem("请选择站点")
        entry = self.settings.snapshot()[1].get(site, {})
        mode = data.get("mode", "all")
        registry = self.settings.registry
        if mode not in ("all", "api", "rss", "torrent", "checkin"):
            raise Problem("请选择验证项目")
        if mode == "checkin":
            return {"checkin": {"message": CHECKIN[site] + " · 在「Cola 签到」同步登录状态，由飞牛定时执行" if site in CHECKIN else "未适配签到"}}
        report = {}
        if mode in ("all", "api", "torrent"):
            key = "torrent" if mode == "torrent" else "api"
            try:
                if not entry.get("credential"):
                    raise Problem("未配置凭据")
                query = text(data, "query") or SAMPLES.get(site, "test")
                rows, _ = self.catalogs.search(site, entry["credential"], query, registry.entries[site]["kind"], 1, 1)
                if mode == "torrent":
                    candidate = next((r for r in rows if r.allowed and r.title and re.fullmatch(r"[1-9]\d{0,18}", r.rid)), None)
                    if not candidate:
                        raise Problem("没有可核验的结果，请更换测试关键词")
                    result = self.metadata.inspect(site, entry["credential"], candidate, 1)
                    report[key] = {k: result[k] for k in ("hash", "matched", "count", "size", "protection")}
                    report["api"] = {"count": len(rows)}
                else:
                    report[key] = {"count": len(rows)}
            except Problem as exc:
                report[key] = {"error": str(exc)}
        if mode in ("all", "rss"):
            for slot, url in entry.get("feeds", {}).items():
                try:
                    report[slot] = self.catalogs.rss(site, slot, url)
                except Problem as exc:
                    report[slot] = {"error": str(exc)}
            if not entry.get("feeds"):
                report["rss"] = {"message": "未配置 RSS" if registry.slots(site) else "使用定时搜索"}
        return report

    def prepare(self, data, plan):
        kind, sub_id = text(data, "kind"), text(data, "subscription")
        query, year, res = text(data, "query"), text(data, "year"), text(data, "quality")
        season = data.get("season", 1)
        ranges = text(data, "episodes")
        targets = episode_range(ranges)
        if (kind not in GROUPS or res not in RESOLUTIONS or (year and not re.fullmatch(r"(19|20)\d\d", year))
                or type(season) is not int or not 1 <= season <= 999 or len(targets) > 100
                or (ranges and (not targets or kind not in ("anime", "tv")))):
            raise Problem("请核对类型、季号、年份及画质，集号可填 2,4-6，最多预演 100 集")
        excluded = set()
        qualities = {res} if res else set()
        if sub_id:
            store = self.settings.store
            sub = store.current(int(sub_id)) if re.fullmatch(r"[0-9]{1,15}", sub_id) else None
            if not sub or kind not in ("tv", "anime") or not targets:
                raise Problem("请选择有效的剧集订阅并填写目标集号")
            media = json.loads(sub["media_json"])
            query, season = media.get("source_query") or sub["title"], sub["season"]
            kind = "anime" if media.get("category") == "anime" else "tv"
            year = str(media.get("year") or year)
            if sub["locked_resolution"]:
                qualities = {sub["locked_resolution"]}
            elif sub["resolution"]:
                qualities = set(sub["resolution"].split(","))
            args = (sub["media_id"], season)
            held = store.rows("""SELECT n FROM episodes WHERE media_id=? AND season=?
                              UNION SELECT n FROM manual_episodes WHERE media_id=? AND season=?""", args + args)
            excluded = targets.intersection(r["n"] for r in held)
            excluded.update(n for n in targets if n < (sub["start_ep"] or 1))
        keyword = normalized(query)
        if not keyword or len(query) > 160:
            raise Problem("请输入作品名或关键词")
        registry = self.settings.registry
        order = registry.order(kind, data.get("order", order_for(plan, kind, sub_id, registry)))
        return kind, query, year, season, targets, excluded, qualities, order

    def preview(self, data, *, verify=False, inspector=None, discover=None, validate=None, expected=None,
                replacing=None):
        plan, secrets = self.settings.snapshot()
        kind, query, year, season, targets, excluded, qualities, order = self.prepare(data, plan)
        # A manual search result is bound to one site and ID, including on the final recheck.
        selected = data.get("selection")
        if selected is not None:
            if (not isinstance(selected, dict) or len(order) != 1 or data.get("subscription")
                    or not re.fullmatch(r"[1-9][0-9]{0,18}", text(selected, "id"))):
                raise Problem("请重新选择搜索结果")
            selection = (order[0], text(selected, "id"))
            if expected and expected != selection:
                raise Problem("所选资源已变化")
            expected = selection
            pages = [catalog_page(selected.get("page"))]
        else:
            pages = range(1, PAGE_LIMIT + 1)
        # Internal-only override. An HTTP preview cannot release any episode reservations.
        if replacing is not None:
            if not targets or targets != excluded or targets != replacing:
                raise Problem("原任务集号已变化")
            excluded = set()
        canonical = text(data,"canonical") or query
        if data.get("subscription"):
            sub = self.settings.store.current(int(data["subscription"]))
            if not sub:
                raise Problem("订阅已移除")
            canonical = sub["title"]
        keyword = normalized(query)
        pending = (targets - excluded) if targets else {0}
        def validate_pick(report, requested):
            if validate:
                validate(kind, canonical, year, season, report, requested)
        audit = AuditRun(inspector or self.metadata, secrets, season, kind, validate_pick) if verify else None
        choices, steps, waiting = [], [], []
        # A preview can simulate a season lock, never update the real subscription.
        lock = next(iter(qualities)) if len(qualities) == 1 else ""
        anchor = min(pending) if pending else None
        compare = data.get("compare") is True
        for site in order:
            step = {"site": site, "protection": protection(site, registry=self.settings.registry), "count": 0, "pages": 0, "rejected": {}, "candidates": []}
            steps.append(step)
            token = secrets.get(site, {}).get("credential")
            if not pending and (not compare or not choices):
                step["state"] = "目标已覆盖，未查询"
                continue
            if site not in plan["enabled"] or not token:
                step["state"] = "已停用" if site not in plan["enabled"] else "未配置凭据"
                continue
            wanted = (targets - excluded if targets else {0}) if compare else pending.copy()
            seen, eligible, rejected = set(), [], Counter()
            try:
                for page in pages:
                    rows, more = self.catalogs.search(site, token, query, "" if selected else kind, season, page)
                    step["pages"] += 1
                    before = len(seen)
                    for row in rows:
                        if row.rid in seen:
                            continue
                        seen.add(row.rid)
                        if expected and (site, row.rid) != expected:
                            continue
                        reason = evaluate(row, kind, keyword, year, qualities, data.get("free") is True)
                        numbers = declared(row, season) if targets else {0}
                        if not reason and discover is not None and numbers:
                            reason = discover.accept(site, row, numbers)
                            if not reason:
                                new = discover.extend(numbers) - targets
                                targets.update(new)
                                wanted.update(new)
                                pending.update(new)
                        if not reason and not numbers.intersection(wanted):
                            reason = "季集不明或不在目标内"
                        if not verify and not reason and self.settings.registry.adapter(site) == "digitalcore" and (len(numbers) > 1 or row.warnings):
                            reason = "分卷或合集待人工确认"
                        if reason:
                            rejected[reason] += 1
                            continue
                        eligible.append((row, numbers))
                    step["count"] = len(seen)
                    if selected or not more or len(seen) == before or wanted.issubset(
                            {next(iter(ns)) for _, ns in eligible if len(ns) == 1}):
                        break
                else:
                    step["limited"] = True
            except Problem as exc:
                step["state"] = str(exc)
                continue
            step["rejected"] = dict(rejected)
            eligible.sort(key=lambda pair: (len(pair[1]) > 1, RESOLUTIONS.index(quality(pair[0])) or 99,
                                             -pair[0].seeds, -len(pair[1])))
            if not eligible:
                step["state"] = ("所选资源已变化，请重新搜索" if selected and expected[1] not in seen else
                                 "没有合格候选" if seen else "没有搜索结果")
                continue
            waiting.append((step, eligible, wanted, rejected))
            if targets and not lock:
                first = next((r for r, ns in eligible if anchor in ns
                              and (not audit or audit.check(step, r, sorted(ns & pending), ns, rejected))), None)
                step["rejected"] = dict(rejected)
                if first:
                    lock = quality(first) or UNKNOWN_RESOLUTION
                    qualities = {lock}
                else:
                    continue
            for batch in waiting:
                select(*batch, targets, pending, choices, canonical, season, lock, audit)
            waiting.clear()
        if discover and audit and waiting and not lock:
            # Keep following new releases even when an old gap has no viable version.
            for step, eligible, _, rejected in waiting:
                first = next((r for r, ns in eligible if ns & pending
                              and audit.check(step, r, sorted(ns & pending), ns, rejected)), None)
                if first:
                    lock = quality(first) or UNKNOWN_RESOLUTION
                    for batch in waiting:
                        select(*batch, targets, pending, choices, canonical, season, lock, audit)
                    waiting.clear()
                    break
        for step, *_ in waiting:
            step["state"] = "起始缺集无候选，无法确定画质"
        return dict(verified=verify, steps=steps, choices=choices, missing=sorted(pending) if targets else [],
                    excluded=sorted(excluded), query=query, canonical=canonical, year=year, season=season, kind=kind, quality=lock)
