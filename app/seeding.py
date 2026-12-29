"""qB-only seeding inventory and the per-site floor for automatic retention."""
import threading
import time
from urllib.parse import urlsplit

from .clients import Problem, info_hash
from .source_config import SITES

DEFAULT = 3
ACTIVE = ("uploading", "stalledUP", "forcedUP")


def site_for(url, registry=SITES):
    # Never return or log a tracker URL. Its path or query can contain a passkey.
    if not isinstance(url, str):
        return None
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").rstrip(".").lower()
        if parts.scheme not in ("http", "https", "udp") or parts.username is not None:
            return None
    except ValueError:
        return None
    matches = []
    for site, (_, domain, _) in registry.items():
        domain = domain.removeprefix("www.") if site != "nova" else domain.removeprefix("pt.")
        if host == domain or host.endswith("." + domain):
            matches.append(site)
    return matches[0] if len(matches) == 1 else None


def tracker_sites(items, registry=SITES):
    if not isinstance(items, list):
        raise Problem("无法核实 Tracker 清单")
    sites, working = set(), set()
    for item in items:
        if not isinstance(item, dict):
            raise Problem("Tracker 信息不完整")
        url, status = item.get("url"), item.get("status")
        if url in ("** [DHT] **", "** [PeX] **", "** [LSD] **"):
            continue
        site = site_for(url, registry)
        sites.add(site)
        if site and type(status) is int and status == 2:
            working.add(site)
    return sites, working


def inventory(qb, exclude=(), target=None, *, rows=None, registry=SITES):
    """Resolve all affected sites, even if their tracker is temporarily down."""
    stats = {key: dict(id=key, label=label, total=0, seeding=0, healthy=0, downloading=0)
             for key, (label, _, _) in registry.items()}
    seen, affected = set(), set()
    unknown = 0
    for row in qb.seeding_rows() if rows is None else rows:
        aliases = {h for k in ("hash", "infohash_v1", "infohash_v2")
                   if (h := info_hash(row.get(k))) and h.strip("0")}
        if not aliases or seen & aliases:
            raise Problem("下载器任务编号重复或异常，无法确认做种数")
        seen.update(aliases)
        sites, working = tracker_sites(row.get("trackers"), registry)
        if not sites or None in sites:
            unknown += 1
        if target in aliases:
            affected = sites
            continue
        if not aliases.isdisjoint(exclude):
            continue
        active = (row.get("state") in ACTIVE and type(row.get("progress")) in (int, float)
                  and row["progress"] == 1 and row.get("amount_left", 0) == 0)
        for key in sites - {None}:
            station = stats[key]
            station["total"] += 1
            station["seeding"] += int(active)
            station["healthy"] += int(active and key in working)
            station["downloading"] += int(row.get("state") in ("downloading", "forcedDL", "stalledDL", "queuedDL"))
    if target and (not affected or None in affected):
        raise Problem("无法确认待清理任务的全部 PT 站点")
    return stats, affected, unknown


def validate(value):
    if type(value) is not int or not 0 <= value <= 9999:
        raise Problem("每站最低做种数须为 0 至 9999 的整数")
    return value


class Seeding:
    def __init__(self, store, qb_factory, policy_lock):
        self.store, self.qb_factory, self.policy_lock = store, qb_factory, policy_lock
        self.scan_lock = threading.Lock()
        self.latest = None
        self.interval = 300
        self.settings = None

    @property
    def sites(self):
        return self.settings.registry.sites if self.settings else SITES

    def minimum(self):
        rows = self.store.rows("SELECT value FROM settings WHERE key='seed_minimum'")
        if not rows:
            return DEFAULT
        try:
            return validate(int(rows[0]["value"]))
        except (ValueError, TypeError):
            raise Problem("最低做种数配置异常，请重新保存") from None

    def save(self, value):
        with self.policy_lock:
            self.store.write("INSERT OR REPLACE INTO settings VALUES('seed_minimum',?)", (str(validate(value)),))
        return {"minimum": value}

    def protect(self, qb, target):
        # Never trust a UI snapshot or a task still visible after an ambiguous deletion.
        minimum = self.minimum()
        if not minimum:
            return
        pending = self.store.rows("""SELECT DISTINCT lower(j.hash) AS hash FROM cleanup_files c
            JOIN jobs j ON j.id=c.job_id WHERE c.deleted IS NULL AND
            (c.requested IS NOT NULL OR json_extract(c.snapshot,'$.detaching')=1)
            UNION SELECT hash FROM seed_jobs WHERE state='removing'""")
        try:
            stats, affected, _ = inventory(qb, {r["hash"] for r in pending}, target, registry=self.sites)
        except Problem as exc:
            raise Problem(f"做种保护：{exc}，已跳过自动清理") from None
        for key in sorted(affected):
            item = stats[key]
            if item["healthy"] < minimum:
                raise Problem(f"做种保护：移除后 {item['label']} 仅能确认 {item['healthy']} 个做种，"
                              f"低于最低 {minimum} 个，已跳过自动清理")

    def refresh(self):
        with self.scan_lock:
            config = self.store.config()
            try:
                if not config.get("qb_url"):
                    raise Problem("请先在连接设置中配置 qBittorrent")
                stats, _, unknown = inventory(self.qb_factory(config), registry=self.sites)
                result = dict(sites=list(stats.values()), unknown=unknown, error="")
            except Problem as exc:
                result = dict(sites=[], unknown=0, error=str(exc))
            with self.policy_lock:
                if config != self.store.config():
                    raise Problem("下载器设置已变化，请重新检查")
                self.latest = dict(**result, checked_at=int(time.time()))
                return dict(**self.latest, minimum=self.minimum())

    def notice(self):
        result = self.latest
        if not result:
            return ""
        if result["error"] or time.time() - result["checked_at"] > self.interval * 2:
            return "做种状态待核对"
        minimum = self.minimum()
        missing = sum(item["healthy"] < minimum for item in result["sites"])
        return f"{missing} 个站点做种不足" if missing else ""
