"""Bridge the same ordered, inspected candidates to subscriptions and explicit downloads."""
import hashlib
import json
import re
import secrets
import threading
import time
import unicodedata
from collections import OrderedDict
from contextlib import contextmanager
from pathlib import PurePosixPath

from . import source_delivery, source_movie, source_stall
from .clients import Problem, valid_path
from .episodes import format_episodes, number
from .refill_sources import obligation, verify_trackers
from .source_audit import fetch_manifest, protection
from .source_clients import nexus_cost
from .source_preview import normalized, order_for, text
from .tracker import UNKNOWN_RESOLUTION

SERIES = ("tv", "anime")


def destination(path):
    path = valid_path(path)
    if path == "/" or "\\" in path or str(PurePosixPath(path)) != path or any(
            len(part.encode()) > 255 for part in path.split("/")):
        raise Problem("请为作品选择独立的保存目录")
    return path


def identity(kind, canonical, year):
    key = json.dumps([kind, normalized(canonical), year]).encode()
    return "pt-series-" + hashlib.sha256(key).hexdigest()


def signature(pick):
    # Includes the displayed price and the selected file set. A changed candidate needs consent again.
    return (pick["site"], pick["id"], pick["title"], pick["quality"], pick["free"], pick["cost"],
            pick["audit"]["hash"], pick["audit"]["hr"], tuple(pick["episodes"]), tuple(pick["names"]))


class Discovery:
    def __init__(self, store, sub, query):
        self.start = sub["start_ep"]
        self.held = store.covered(sub)
        self.rejected = store.rejected(sub["id"])
        self.high = min(9999, max(self.start, max(self.held, default=0)+1))
        words = re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", query), re.UNICODE)
        # Do not let a substring of a longer series name authorize unattended downloads.
        self.title = re.compile(r"(?<![^\W_])" + r"[\W_]*".join(map(re.escape, words))
                                + r"(?=$|[\W_]|第\d+[季集]|S\d+E)", re.I)

    def accept(self, site, row, numbers):
        if not row.kind or not any(self.title.search(unicodedata.normalize("NFKC", s))
                                   for s in (row.title, row.extra)):
            return "自动追更需要明确类型和完整片名"
        if any(b["n"] in numbers and b["source_site"] == site and str(b["torrent_id"]) == row.rid
               for b in self.rejected):
            return "重追已排除本源"
        return ""

    def extend(self, numbers=()):
        self.high = min(9999, max(self.high, max(numbers, default=0)))
        gaps = [n for n in range(self.start, self.high+1) if n not in self.held]
        # Bound the initial gap query. A verified pack gets one reservation per hash,
        # so all its eligible gaps must be selected together, even across this window.
        if len(gaps) <= 30:
            return set(gaps)
        wanted = set(gaps[:29] + [gaps[-1]])
        if len(numbers) > 1:
            wanted.update(n for n in numbers if self.start <= n <= self.high and n not in self.held)
        return wanted


class Fresh:
    """Short-lived per-operation bytes, never serialized or placed in the preview cache."""
    def __init__(self, preview, expected=None, *, require_clear_hr=False):
        self.client = preview.catalogs
        self.expected = expected
        self.require_clear_hr = require_clear_hr
        self.payload = {}

    def inspect(self, site, token, row, season):
        if self.expected and (site, row.rid) != self.expected[:2]:
            raise Problem("候选不符")
        if (site, row.rid) in self.payload:
            return self.payload[site, row.rid][0].copy()

        def detail(d):
            if self.require_clear_hr and obligation(site, d.get("hr")) != "clear":
                raise Problem("替代资源详情存在 H&R 标记或状态未知，取消取种")
            if d.get("download_allowed") is False or (site == "cola" and (
                    d.get("download_allowed") is not True or d.get("publication_stage") != "published"
                    or d.get("status") != "approved" or not d.get("info_hash"))):
                raise Problem("站点下载权限或发布状态已变化")
            multiplier = (d.get("promotion_info") or {}).get("down_multiplier")
            if self.client.registry.adapter(site) == "nexusphp":
                if row.free is True and nexus_cost(multiplier) != "免费":
                    raise Problem("免费状态已变化，取消取种")
                if row.cost and nexus_cost(multiplier) != row.cost:
                    raise Problem("计费比例已变化，取消取种")

        def retrieve():
            report, raw = fetch_manifest(self.client, site, token, row, season, before_download=detail)
            verify_trackers(raw, site, self.client.registry.sites)
            return report, raw
        report, raw = self.client.read(site, retrieve)
        report["protection"] = protection(site, report["hr"], self.client.registry)
        self.payload[site, row.rid] = report, raw
        return report.copy()


class SourceFlow:
    def __init__(self, preview, tracker, manual):
        self.preview, self.tracker, self.manual = preview, tracker, manual
        self.settings, self.store = preview.settings, preview.settings.store
        self.tickets = OrderedDict()
        self.lock = threading.Lock()
        self.watch = None

    def connected(self):
        cfg = self.store.config()
        if not cfg.get("qb_url"):
            raise Problem("请先配置下载器")
        return cfg

    def stamp(self):
        plan, keys = self.settings.snapshot()
        cfg = self.store.config()
        return plan["revision"], cfg.get("qb_url"), cfg.get("qb_user"), hashlib.sha256(
            json.dumps(keys, sort_keys=True).encode()).digest()

    def wake(self):
        self.tracker.wake.set()
        if self.watch:
            self.watch.wake.set()

    def follow(self, data):
        sid = self.sid(data)
        multi, free = data.get("multi"), data.get("free", False)
        if type(multi) is not bool or type(free) is not bool:
            raise Problem("追更设置无效")
        with self.tracker.cleanup.lock:
            sub = self.store.current(sid)
            if not sub or not sub["start_ep"] or sid in self.tracker.scanning or self.store.moving(sid):
                raise Problem("请先确认起始集，并等待订阅检查或迁移完成")
            cfg = self.connected()
            media = json.loads(sub["media_json"])
            if not multi and (media.get("source_query") or not cfg.get("api_key")):
                raise Problem("此订阅没有可用的单站目录或凭据")
            if self.store.rows("""SELECT 1 FROM jobs j JOIN cleanup_files c ON c.job_id=j.id
                    WHERE c.subscription_id=? AND (j.state='pending' OR j.replacement_json!='' OR j.prepare_new=1)""", (sid,)):
                raise Problem("请先核对未完成的提交或换源任务")
            if multi:
                kind = "anime" if media.get("category") == "anime" else "tv"
                plan, keys = self.settings.snapshot()
                self.usable(order_for(plan, kind, str(sid), self.settings.registry), plan, keys)
            with self.store.db() as db:
                db.execute("UPDATE subscriptions SET multi=?,source_free=?,note=? WHERE id=? AND removed=0",
                           (multi, free, "已更新追更方式", sid))
                db.execute("UPDATE source_health SET since=NULL,sampled=NULL,streak=0,retry_after=NULL WHERE subscription_id=?", (sid,))
        self.wake()
        return dict(id=sid, message="已开启多站追更与自动补缺" if multi else "已恢复 COLAPT 单站追更")

    @staticmethod
    def sid(data):
        sid = str(data.get("subscription", ""))
        if not re.fullmatch("[1-9][0-9]{0,14}", sid):
            raise Problem("请选择有效订阅")
        return int(sid)

    @staticmethod
    def usable(order, plan, keys):
        if not any(s in plan["enabled"] and keys.get(s, {}).get("credential") for s in order):
            raise Problem("所选方案没有已启用且已配置凭据的站点")

    def series(self, kind, query, canonical, year, season, start, res, path, free, *, manual=False, order=None):
        mid = identity(kind, canonical, year)
        media = dict(title=canonical, media_id=mid, source_query=query, year=year, category=kind)
        for sub in self.store.rows("SELECT * FROM subscriptions WHERE removed=0 AND season=?", (season,)):
            old = json.loads(sub["media_json"])
            if (manual and mid == sub["media_id"] and sub["save_path"] == path and not sub["active"]
                    and old.get("source_query") == query and sub["start_ep"] <= start):
                return sub
            if (sub["save_path"] == path or (normalized(sub["title"]) == normalized(canonical)
                    and (not year or not old.get("year") or str(old["year"]) == year))):
                raise Problem("本季已有同名订阅或目录，请选择已有订阅核验")
        if not normalized(canonical):
            raise Problem("请填写有效的统一名称")
        sid = self.store.add_sub(media, season, start, [res] if res else [], path, multi=True, free=free,
                                 active=not manual, order=order)
        return self.store.current(sid)

    def subscribe(self, data):
        self.connected()
        with self.tracker.cleanup.lock, self.settings.lock:
            start = number(data.get("start"))
            free = data.get("free", False)
            if not start or type(free) is not bool or data.get("subscription"):
                raise Problem("请核对订阅起点和筛选条件")
            plan, keys = self.settings.snapshot()
            kind, query, year, season, _, _, _, order = self.preview.prepare(dict(data, episodes=str(start)), plan)
            self.usable(order, plan, keys)
            canonical = text(data, "canonical") or query
            if "order" in data:
                self.store.write("INSERT OR IGNORE INTO settings VALUES('source_plan',?)", (json.dumps(plan),))
            sub = self.series(kind, query, canonical, year, season, start, text(data, "quality"),
                              destination(text_path(data)), free, order=data.get("order"))
        self.wake()
        return dict(id=sub["id"], message="已添加多站订阅，按站点顺序追更并补缺")

    def validate(self, kind, canonical, year, season, report, requested):
        # A candidate must be usable before it can consume missing episodes or stop fallback.
        if kind in SERIES:
            if not requested:
                return
            source_delivery.layout(dict(audit=report, episodes=requested, canonical=canonical, season=season))
        else:
            source_movie.movie_names(canonical, year, kind, report)
        with self.store.db() as db:
            source_delivery.check_duplicate(db, report["hash"])

    def verified(self, data, *, validate=None, **kwargs):
        result = self.preview.preview(data, verify=True, validate=validate or self.validate, **kwargs)
        for p in result["choices"]:
            p.update(kind=result["kind"], season=result["season"], year=result["year"], canonical=result["canonical"],
                     lock=p["quality"] or UNKNOWN_RESOLUTION)
            try:
                if p["kind"] in SERIES:
                    if not p["episodes"]:
                        raise Problem("请填写目标集号后重新核验")
                    _, p["names"] = source_delivery.layout(p)
                else:
                    p["names"] = source_movie.movie_names(p["canonical"], p["year"], p["kind"], p["audit"])
                    p["folder"] = source_movie.single_folder(p["kind"], p["audit"], p["names"])
            except Problem as exc:
                p["blocked"] = str(exc)
        return result

    def inspect(self, data):
        stamp = self.stamp()
        # A download offer needs the same tracker and permission checks as an automatic pick.
        result = self.verified(data, inspector=Fresh(self.preview))
        if stamp != self.stamp():
            raise Problem("核验过程中设置有变，请重新选源")
        for pick in result["choices"]:
            if pick.get("blocked"):
                continue
            ticket = secrets.token_urlsafe(24)
            criteria = {k:data[k] for k in ("query", "canonical", "kind", "year", "season", "quality",
                                             "free", "subscription", "selection") if k in data}
            criteria.update(order=[pick["site"]], episodes=format_episodes(pick["episodes"]) if pick["episodes"] else "")
            if pick["episodes"]:
                criteria["first_target"] = min(n for p in result["choices"] for n in p["episodes"])
            with self.lock:
                self.tickets[ticket] = (time.monotonic()+600, stamp, criteria, signature(pick))
                while len(self.tickets)>256:
                    self.tickets.popitem(last=False)
            pick["ticket"] = ticket
        return result

    def materialize(self, record):
        expires, stamp, criteria, expected = record
        if expires < time.monotonic() or stamp != self.stamp():
            raise Problem("核验已过期或配置已更改，请重新选源")
        fresh = Fresh(self.preview, expected)
        result = self.verified(criteria, inspector=fresh, expected=expected[:2])
        pick = next((p for p in result["choices"] if not p.get("blocked") and signature(p)==expected), None)
        if not pick or self.stamp()!=stamp or expires < time.monotonic():
            raise Problem("无法复核相同的来源、费用、集号或 Hash，请重新预演")
        return pick, fresh.payload[pick["site"], pick["id"]][1]

    @contextmanager
    def claim(self, sid):
        with self.tracker.cleanup.lock:
            if sid in self.tracker.scanning or self.store.moving(sid):
                raise Problem("该订阅正在检查或迁移")
            self.tracker.scanning.add(sid)
        try:
            yield
        finally:
            with self.tracker.cleanup.lock:
                self.tracker.scanning.discard(sid)

    def download(self, data):
        cfg = self.connected()
        ticket = text(data, "ticket")
        path = destination(text_path(data))
        with self.lock:
            record = self.tickets.pop(ticket, None)
        if not record:
            raise Problem("请重新核验，选择未提交的候选")
        pick, raw = self.materialize(record)
        if pick["kind"] not in SERIES:
            result = self.manual.submit_source(cfg, pick, raw, path, another=data.get("another", False))
            if result.get("confirm"):
                with self.lock:
                    self.tickets[ticket] = record
            return result
        criteria = record[2]
        qb = self.tracker.qb_factory(cfg)
        prepared = None
        if not criteria.get("subscription"):
            prepared = source_delivery.preflight(qb, path, pick, raw)
        with self.tracker.cleanup.lock:
            if self.stamp() != record[1] or self.store.config() != cfg:
                raise Problem("设置已变化，请重新核验")
            if criteria.get("subscription"):
                sid = self.sid(criteria)
            else:
                sid = self.series(pick["kind"], criteria["query"].strip(), pick["canonical"], pick["year"], pick["season"],
                                  criteria["first_target"], pick["quality"], path, criteria.get("free") is True, manual=True)["id"]
        with self.claim(sid):
            sub = self.store.current(sid)
            if not sub or sub["save_path"] != path:
                raise Problem("请使用当前订阅目录")
            result = source_delivery.deliver(self.store, qb, sub, pick, raw, True, cfg, prepared)
            return dict(result, subscription=sid)

    def automatic(self, sub):
        """Resolve and verify without writing a reservation or constructing a downloader."""
        media = json.loads(sub["media_json"])
        query = media.get("source_query") or sub["title"]
        discover = Discovery(self.store, sub, query)
        gaps = discover.extend()
        if not gaps:
            return [], "没有待补集"
        spec = dict(subscription=str(sub["id"]), kind="tv", free=bool(sub["source_free"]), episodes=format_episodes(gaps))
        fresh = Fresh(self.preview)
        result = self.verified(spec, inspector=fresh, discover=discover)
        ready, notes = [], []
        for pick in result["choices"]:
            if pick.get("blocked"):
                notes.append(pick["blocked"])
                continue
            raw = fresh.payload[pick["site"], pick["id"]][1]
            ready.append((pick, raw))
        for step in result["steps"]:
            if step["state"] == "目标已覆盖，未查询":
                continue
            notes.append(self.settings.registry.sites[step["site"]][0] + " " + step["state"])
            if step["rejected"] and not step["candidates"]:
                notes.append("、".join(list(step["rejected"])[:3]))
        if result["missing"]:
            notes.append("待补第 " + format_episodes(result["missing"]) + " 集")
        return ready, " · ".join(notes)

    def alternative(self, sub, qb, numbers, order, cost, size):
        """A replacement must cover the entire old selection with one independently verified hash."""
        query = json.loads(sub["media_json"]).get("source_query") or sub["title"]
        discovery = Discovery(self.store, sub, query)
        class Alternative(Fresh):
            def inspect(self, site, token, row, season):
                report = super().inspect(site, token, row, season)
                # For a paid fallback assume even unselected files could count.
                if row.free is not True and report["size"] > size:
                    raise Problem("替代资源可能增加计费量")
                return report

        fresh = Alternative(self.preview, require_clear_hr=True)
        class SameEpisodes:
            def accept(self, site, row, declared):
                if not numbers <= declared:
                    return "不能覆盖原任务全部选集"
                if obligation(site, row.hr) != "clear":
                    return "替代站保种义务不明或存在 H&R 要求"
                if row.free is not True and (not cost or row.cost != cost):
                    return "替代资源计费变化或未知"
                return discovery.accept(site, row, declared)

            def extend(self, declared):
                return numbers

        def validate(kind, canonical, year, season, report, requested):
            self.validate(kind, canonical, year, season, report, requested)
            if not source_stall.clear_flag(report.get("hr")):
                raise Problem("替代资源存在 H&R 标记或状态未知")
            if qb.find(report["hash"]) is not None:
                raise Problem("下载器已有替代资源")

        spec = dict(subscription=str(sub["id"]), kind="tv", free=bool(sub["source_free"]) or cost == "免费",
                    episodes=format_episodes(numbers), order=order)
        result = self.verified(spec, inspector=fresh, discover=SameEpisodes(), replacing=numbers, validate=validate)
        for pick in result["choices"]:
            if not pick.get("blocked") and set(pick["episodes"]) == numbers:
                return pick, fresh.payload[pick["site"], pick["id"]][1]
        return None

    def scan(self, sub, qb, config):
        notes, problems = [], []
        for row in self.store.rows("SELECT hash FROM source_pending WHERE subscription_id=? AND manual=0", (sub["id"],)):
            try:
                if not source_delivery.reconcile(self.store, qb, sub, row["hash"]):
                    notes.append("等待下载器确认")
            except Problem as exc:
                problems.append(str(exc))
        source_stall.scan(self, sub, qb, config, notes, problems)
        stamp = self.stamp()
        ready, summary = self.automatic(sub)
        for pick, raw in ready:
            if stamp != self.stamp():
                raise Problem("站点设置已变化，等待重新选源")
            try:
                result = source_delivery.deliver(self.store, qb, sub, pick, raw, False, config)
                notes.append(self.settings.registry.sites[pick["site"]][0]+" 第 "+format_episodes(pick["episodes"])+" 集 "+result["message"])
            except Problem as exc:
                problems.append(str(exc))
        self.store.note(sub["id"], " · ".join(["多站追更", *notes, summary, *problems])[:1500], bool(problems), "")

    def recover_manual(self, qb):
        for row in self.store.rows("SELECT * FROM source_pending WHERE manual!=0"):
            sid = row["subscription_id"]
            try:
                with self.claim(sid):
                    sub = self.store.current(sid)
                    if sub and (sub["active"] or row["manual"] == 2):
                        source_delivery.reconcile(self.store, qb, sub, row["hash"])
            except Problem as exc:
                self.store.write("UPDATE jobs SET selection_note=? WHERE hash=? AND state='pending' AND multi=1",
                                 (str(exc), row["hash"]))


def text_path(data):
    path = data.get("save_path")
    if not isinstance(path, str):
        raise Problem("请填写保存目录")
    return path
