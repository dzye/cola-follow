# Adapted from app/seeding.py. Trackers never leave the service.
from .clients import Problem, info_hash
from .source_audit import SITES, site_for

ACTIVE = ("uploading", "stalledUP", "forcedUP")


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
    stats = {
        key: dict(id=key, label=label, total=0, seeding=0, healthy=0, downloading=0)
        for key, (label, _, _) in registry.items()
    }
    seen, affected = set(), set()
    unknown = 0
    for row in qb.seeding_rows() if rows is None else rows:
        aliases = {
            h
            for k in ("hash", "infohash_v1", "infohash_v2")
            if (h := info_hash(row.get(k))) and h.strip("0")
        }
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
        # qB reports 100% and stalledUP when just the selected files finish.
        # Only verified bytes for the entire torrent count towards a site's floor.
        total = row.get("total_size")
        active = (
            row.get("state") in ACTIVE
            and type(row.get("progress")) in (int, float)
            and row["progress"] == 1
            and row.get("amount_left") == 0
            and type(total) is int
            and total > 0
            and type(row.get("completed")) is int
            and row["completed"] == total
        )
        for key in sites - {None}:
            station = stats[key]
            station["total"] += 1
            station["seeding"] += int(active)
            station["healthy"] += int(active and key in working)
            station["downloading"] += int(
                row.get("state") in ("downloading", "forcedDL", "stalledDL", "queuedDL")
            )
    if target and (not affected or None in affected):
        raise Problem("无法确认待清理任务的全部 PT 站点")
    return stats, affected, unknown
