# Ported from app/ at 7d1cb94. No V1 storage or schedulers.
"""Inspect private torrent metadata only. Never persist trackers, authorized URLs or raw bytes."""

import json
import re
import time
import unicodedata
from urllib.parse import parse_qs, urljoin, urlsplit

from . import bep52, pack_meta, rss_search
from .clients import Problem
from .metainfo import torrent_digest
from .source_config import DEFAULT

# Rules observed on 2026-12-29. Never turn a threshold or a promotion into account clearance.
RULES = {
    "cola": ("站点 Wiki 标注 H&R 暂未启用，需核对最新公告。", "/wiki"),
    "bao": (
        "暂定条件，若启用且下载超过 80%，7 天内做种至少 24 小时，或单种分享率超过 1.1。",
        "/rules.php",
    ),
    "nova": (
        "未达到资源要求前不得停止客户端、移动或删除。24 小时加成门槛不能证明已达标。",
        "/wiki/",
    ),
    "luna": ("未确认下载者的统一保种期限。上传者的规则不能套用。", "/rules.php"),
    "lemon": ("未确认下载者的统一保种期限。上传者的规则不能套用。", "/rules.php"),
    "retro": ("每种累计做种 72 小时或分享率达 1:1。", "/rules.php"),
    "dc": (
        "下载超过 10% 后须上传至少等于下载量，或完整下载后有效做种 120 小时。部分下载不能累计该时长。",
        "/faq/#37",
    ),
    "bp": (
        "常规下载达到 10% 后须在 14 天内做种 72 小时或分享率达 1:1。活动豁免需另核对。",
        "/help/rules",
    ),
}


def protection(site, flag=None, registry=DEFAULT):
    entry = registry.entries[site]
    rule, path = RULES.get(site, ("保种要求未知，请核对站规。", ""))
    return dict(
        rule=entry["seeding"] or rule,
        source="https://" + registry.sites[site][1] + path if path else "",
        hr=flag if type(flag) is int and flag in (0, 1) else None,
        status="存在 H&R 标记" if flag == 1 else "账号义务待核实",
        protected=True,
        partial=entry["partial"],
    )


def read_manifest(raw, season):
    # Decode under the same size, depth, component and symlink constraints as pack selection.
    meta = pack_meta._decode(raw)
    info = meta.get(b"info")
    if (
        not isinstance(info, dict)
        or info.get(b"private") != 1
        or pack_meta._attributes(info) == b"p"
    ):
        raise Problem("种子未标明私有属性或根目录属性异常")
    root = pack_meta._component(info.get(b"name"))
    if info.get(b"name.utf-8", info[b"name"]) != info[b"name"]:
        raise Problem("根目录编码冲突")
    protocol = None
    if b"meta version" in info or b"file tree" in info:
        entries, protocol = bep52.normalize(meta, raw)
    else:
        if (b"files" in info) == (b"length" in info):
            raise Problem("文件结构无效")
        entries = (
            info.get(b"files")
            if b"files" in info
            else [{b"path": [info[b"name"]], b"length": info[b"length"]}]
        )
    if not isinstance(entries, list) or not 1 <= len(entries) <= 20000:
        raise Problem("清单文件数量异常")
    files, paths, total = [], [], 0
    for index, entry in enumerate(entries):
        attr = pack_meta._attributes(entry)
        path, size = entry.get(b"path"), entry.get(b"length")
        if (
            not isinstance(path, list)
            or not 1 <= len(path) <= 64
            or path != entry.get(b"path.utf-8", path)
            or type(size) is not int
            or not 0 <= size < 2**63
        ):
            raise Problem("种子路径或大小无效")
        parts = [pack_meta._component(part) for part in path]
        name = "/".join(parts)
        if len(name.encode()) > 4096:
            raise Problem("路径过长")
        total += size
        lower = name.casefold()
        episode, role = None, "辅助"
        if attr == b"p" or parts[0] == ".pad":
            role = "填充"
        else:
            paths.append(tuple(unicodedata.normalize("NFC", lower).split("/")))
            if lower.endswith(pack_meta._VIDEOS):
                role = "样片" if pack_meta._EXTRA.search(lower) else "视频"
                if role == "视频":
                    try:
                        pack_meta._check_season(root, season)
                        episode = pack_meta._video_episode(parts, season)
                    except Problem:
                        role = "季号冲突"
            elif re.search(r"\.(?:rar|r\d{2,3}|\d{3}|zip|7z)$", lower):
                role = "分卷"
            elif lower.endswith(
                (
                    ".flac",
                    ".mp3",
                    ".wav",
                    ".ape",
                    ".m4a",
                    ".dsf",
                    ".ogg",
                    ".dff",
                    ".wv",
                    ".tta",
                    ".aif",
                    ".aiff",
                    ".opus",
                    ".aac",
                    ".wma",
                )
            ):
                role = "音频"
        files.append(
            dict(index=index, path=name, size=size, role=role, episode=episode)
        )
    paths.sort()
    if (
        not total
        or total >= 2**63
        or any(a == b[: len(a)] for a, b in zip(paths, paths[1:]))
    ):
        raise Problem("总大小异常或文件路径冲突")
    if protocol is None:
        pack_meta._add_proofs(info, [], total, True)
        protocol = dict(
            hash=torrent_digest(raw),
            pieces=len(info[b"pieces"]) // 20,
            single_file=b"length" in info,
        )
    return dict(
        **protocol,
        root=root,
        size=total,
        files=files,
        count=len(files),
    )


def authorized_link(site, rid, link, registry=DEFAULT):
    host = registry.sites[site][1]
    adapter = registry.adapter(site)
    if site == "retro":
        host = "www." + host
    url = urljoin("https://" + host + "/", link)
    parts = urlsplit(url)
    if adapter == "unit3d":
        valid = re.fullmatch(r"/torrent/download/[\w.~-]+", parts.path)
    elif adapter == "torznab":
        valid = parts.path == "/download.php" and parse_qs(parts.query).get("id") == [
            rid
        ]
    else:
        valid = parts.path == "/download.php" and parse_qs(parts.query).get("downhash")
    if not valid or parts.netloc != host or parts.scheme != "https" or parts.fragment:
        raise Problem("站点授权地址与资源或域名不符")
    return url


def fetch_manifest(
    client, site, token, row, season, *, before_download=None, manual_feed=False
):
    registry = client.registry
    entry = registry.entries[site]
    feed = before_download is not None and rss_search.follow_feed(entry)
    if not feed and rss_search.categories(entry):
        raise Problem("本站 RSS 仅支持搜索，无法核验种子")
    adapter = registry.adapter(site)
    base = "https://" + registry.sites[site][1]
    rid, expected, flag = row.rid, row.digest, row.hr
    if not (feed and site == "c411") and not re.fullmatch(r"[1-9]\d{0,18}", rid):
        raise Problem("资源编号无效")
    detail = {}
    if feed:
        if (
            (
                not manual_feed
                and (
                    row.kind != "anime"
                    or row.free is not True
                    or type(flag) is not int
                    or flag != 0
                    or type(row.seeds) is not int
                    or row.seeds <= 0
                )
            )
            or not re.fullmatch("[0-9a-fA-F]{40}(?:[a-fA-F0-9]{24})?", expected or "")
            or not row.size
            or (site == "c411" and rid.lower() != expected.lower())
            or not rss_search.checked_link(entry, rid, token, row.link)
        ):
            raise Problem("取种条件未核实")
        before_download({"hr": flag})
        raw = client.get(site, row.link, {})
    elif site == "cola":
        api = client.site_factory(token)
        detail = api.detail(int(rid))
        if str(detail.get("id")) != rid or detail.get("download_allowed") is False:
            raise Problem("站点未授权该资源")
        expected = detail.get("info_hash") or expected
        if before_download:
            before_download(detail)
        raw = api.torrent(int(rid))
    elif adapter == "digitalcore":
        raw = client.get(
            site, base + "/api/v1/torrents/download/" + rid, {"X-API-KEY": token}
        )
    else:
        link = row.link
        if adapter == "nexusphp":
            url = (
                base + f"/api/v1/detail/{rid}?include_fields%5Btorrent%5D=download_url"
            )
            data = json.loads(
                client.get(
                    site,
                    url,
                    {"Authorization": "Bearer " + token, "Accept": "application/json"},
                )
            )
            if data.get("ret") != 0:
                raise Problem("详情授权失败")
            detail = data["data"]["data"]
            if str(detail["id"]) != rid or not detail.get("hash"):
                raise Problem("详情编号或 Hash 缺失")
            expected, flag, link = (
                detail["hash"],
                detail.get("hr"),
                detail["download_url"],
            )
            if before_download:
                before_download(detail)
        raw = client.get(site, authorized_link(site, rid, link, registry), {})
    report = read_manifest(raw, season)
    for digest in (row.digest, expected):
        if digest and str(digest).lower() not in report.get("hashes", [report["hash"]]):
            raise Problem("站方 Hash 与种子不符")
    for size, count in (
        (row.size, row.count),
        (detail.get("size"), detail.get("numfiles")),
    ):
        if (size and int(size) not in (report["size"], report.get("paddedSize"))) or (
            count and int(count) not in (report["count"], report.get("paddedCount"))
        ):
            raise Problem("文件数或总大小与站点不符")
    report.update(matched=bool(expected), hr=flag, checked=int(time.time()))
    return (report, raw) if before_download else report


def check_files(report, kind, requested, declared):
    files = report["files"]
    videos = [f for f in files if f["role"] == "视频" and f["size"]]
    if kind == "music":
        return (
            ""
            if any(f["role"] == "音频" and f["size"] for f in files)
            else "未找到音频"
        )
    if not videos:
        return "无可识别正片或仅有样片、分卷"
    if kind == "movie" and any(v["episode"] is not None for v in videos):
        return "电影正片中包含集号，请核对资源类型"
    if requested:
        episodes = [v["episode"] for v in videos]
        if (
            None in episodes
            or len(set(episodes)) != len(videos)
            or set(episodes) != declared
        ):
            return "正片文件与声明集号不一致"
        if not report["protection"]["partial"] and (
            set(episodes) != set(requested)
            or sum(f["size"] for f in videos) != report["size"]
        ):
            return "保种限制，不支持部分选集"
    return ""


SITES = DEFAULT.sites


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
        domain = (
            domain.removeprefix("www.")
            if site not in ("nova", "btschool")
            else domain.removeprefix("pt.")
        )
        if host == domain or host.endswith("." + domain):
            matches.append(site)
    return matches[0] if len(matches) == 1 else None


def verify_trackers(raw, site, registry=SITES):
    meta = pack_meta._decode(raw)
    urls = [meta.get(b"announce")]
    tiers = meta.get(b"announce-list", [])
    if not isinstance(tiers, list) or any(not isinstance(t, list) for t in tiers):
        raise Problem("Tracker 分组异常")
    urls.extend(u for tier in tiers for u in tier)
    if any(
        not isinstance(url, bytes)
        or site_for(url.decode("utf-8", "replace"), registry) != site
        for url in urls
    ) or any(meta.get(k) for k in (b"url-list", b"httpseeds", b"nodes")):
        raise Problem("种子含其他来源或无法核对 Tracker")
