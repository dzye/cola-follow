"""Selection and fresh, in-memory verification for independent seeding downloads."""
import re

from . import pack_meta
from .clients import Problem, info_hash
from .seeding import site_for
from .source_audit import fetch_manifest
from .source_config import SITES

ITEM_FLAGS = {"bao", "nova", "luna", "lemon"}
# These sites have seeding obligations even on freeleech items.
MANDATORY = {"retro", "dc", "bp"}


def obligation(site, flag):
    if site in MANDATORY or flag in (1, "1"):
        return "required"
    if site in ITEM_FLAGS and (type(flag) is int or isinstance(flag, str)) and flag in (0, "0"):
        return "clear"
    return "unknown"


def allowed(policy, site, row):
    hr = obligation(site, row.hr)
    return (row.allowed and re.fullmatch(r"[1-9][0-9]{0,18}", row.rid)
            and type(row.seeds) is int and row.seeds >= policy["min_seeds"]
            and 0 < row.size <= policy["max_mb"] * 10**6
            and (policy["free"] != "only" or row.free is True)
            and (hr == "clear" or policy["hr"] == "all"
                 or (hr == "required" and policy["hr"] == "known")))


def candidates(catalogs, site, token, policy):
    rows = []
    for kind in (("tv", "anime", "movie") if site == "cola" else ("tv",)):
        batch, _ = catalogs.search(site, token, "", kind, 0, 1)
        rows.extend(row for row in batch if allowed(policy, site, row))

    def score(row):
        paid = policy["free"] == "prefer" and row.free is not True
        return (paid, *([row.size, -row.seeds] if policy["order"] == "small" else [-row.seeds, row.size]), row.rid)
    return sorted(rows, key=score)


def verify_trackers(raw, site, registry=SITES):
    meta = pack_meta._decode(raw)
    urls = [meta.get(b"announce")]
    tiers = meta.get(b"announce-list", [])
    if not isinstance(tiers, list) or any(not isinstance(t, list) for t in tiers):
        raise Problem("Tracker 分组异常")
    urls.extend(u for tier in tiers for u in tier)
    if (any(not isinstance(url, bytes) or site_for(url.decode("utf-8", "replace"), registry) != site for url in urls)
            or any(meta.get(k) for k in (b"url-list", b"httpseeds", b"nodes"))):
        raise Problem("种子含其他来源或无法核对 Tracker")


def download(catalogs, site, token, row, policy, current):
    def check_detail(detail):
        if not current():
            raise Problem("设置已变化，取消取种")
        if site == "cola":
            if (detail.get("download_allowed") is not True or detail.get("status") != "approved"
                    or detail.get("publication_stage") != "published" or not info_hash(detail.get("info_hash"))
                    or str(detail.get("size_bytes")) != str(row.size)):
                raise Problem("资源状态或下载权限已变化")
        else:
            multiplier = (detail.get("promotion_info") or {}).get("down_multiplier")
            if (row.free is True and policy["free"] != "any" and str(multiplier) not in ("0", "0.0")):
                raise Problem("免费状态已变化")
            if (obligation(site, detail.get("hr")) != obligation(site, row.hr)
                    or str(detail.get("size")) != str(row.size)
                    or not info_hash(detail.get("hash")) or detail.get("download_allowed") is False):
                raise Problem("保种标记、大小或下载权限已变化")
        if row.digest and info_hash(row.digest) != info_hash(detail.get("info_hash") if site == "cola" else detail.get("hash")):
            raise Problem("资源编号对应的种子已变化")

    def retrieve():
        if not current():
            raise Problem("设置已变化，取消取种")
        report, raw = fetch_manifest(catalogs, site, token, row, 1, before_download=check_detail)
        verify_trackers(raw, site, catalogs.registry.sites)
        if report["size"] != row.size or not report["hash"].strip("0"):
            raise Problem("种子大小或编号不匹配")
        return report["hash"], raw
    return catalogs.read(site, retrieve)
