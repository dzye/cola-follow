"""Only V2-specific, operator-bound connectors. No V1 settings or credentials."""

import json
import os
import re
import threading
from collections import OrderedDict
from pathlib import Path
from types import SimpleNamespace

from . import packs
from .common import digest, now
from .legacy import rss_search
from .legacy.clients import QB, Cola, Problem, valid_path
from .legacy.cola_terms import free_status
from .legacy.source_audit import (
    check_files,
    fetch_manifest,
    protection,
    verify_trackers,
)
from .legacy.source_clients import Catalogs, nexus_cost
from .legacy.source_preview import (
    CHINESE,
    RANGE,
    SEASON,
    declared,
    evaluate,
    normalized,
    quality,
)
from .series_identity import matches_release
from .site_login import binding
from .sites import registry

CATALOG = {"coast": "远岸", "forest": "森林来信", "night": "夜航"}
SAMPLE = "sandbox-v1"


def anime_receipt(key, rid):
    from .attendance import Client

    client = Client()
    try:
        if not client.path:
            raise ValueError
        instance = client.exchange({})["instance"]
        reply = client.exchange(
            dict(
                operation="anime_detail",
                key=key,
                ids=[] if key == "c411" else [int(rid)],
                instance=instance,
            )
        )
        if not isinstance(reply, dict) or "hr" not in reply:
            raise ValueError
        return reply
    except (OSError, ValueError, KeyError, TypeError):
        raise Problem("无法核对站内规则，请检查签到接收器和登录状态") from None


def check_anime(site, row, token, receipts):
    key = site["id"]
    if (
        not re.fullmatch("[a-fA-F0-9]{40}(?:[a-fA-F0-9]{24})?", row.digest or "")
        or not row.size
        or not rss_search.checked_link(site, row.rid, token, row.link)
    ):
        return "缺少可核对的 Hash 或取种地址"
    if site["adapter"] == "nexusphp":
        if len(receipts) >= 3:
            return "本轮详情核验已达上限"
        info = receipts[row.rid] = anime_receipt(key, row.rid)
        if info.get("hash") != row.digest:
            return "详情 Hash 不匹配"
        row.free = info.get("free") is True
        row.seeds = info.get("seeds")
        row.hr = info["hr"]
    if row.free is not True:
        return "目前仅允许已确认免费的版本"
    if key == "c411":
        if key not in receipts:
            receipts[key] = anime_receipt(key, row.rid)
        row.hr = receipts[key]["hr"]
    if type(row.hr) is not int or row.hr != 0:
        return "存在 H&R 或未确认豁免"
    if type(row.seeds) is not int or row.seeds <= 0:
        return "无做种或做种未知"
    return ""


def feed_binding(site):
    """Accept the legacy reader/bt or default slots, without logging their URLs."""
    if not isinstance(site, dict):
        raise ValueError("invalid binding")
    result = dict(site)
    feeds = result.pop("feeds", {})
    slots = (
        {"reader": "rss", "bt": "rss_bt"}
        if site.get("adapter") == "nexusphp"
        else {"default": "rss"}
    )
    if not isinstance(feeds, dict) or feeds.keys() - slots.keys():
        raise ValueError("unknown feed")
    for slot, url in feeds.items():
        result.setdefault(slots[slot], url)
    if result.get("rss_bt") and (
        "bt" not in slots or result["rss_bt"] == result.get("rss")
    ):
        raise ValueError("invalid BT channel")
    return result


def configuration():
    name = os.environ.get("COLA2_CONNECTORS_FILE")
    if not name:
        return {}
    file = Path(name)
    if not file.is_absolute() or file.is_symlink() or file.stat().st_mode & 0o077:
        raise ValueError("invalid connector permissions")
    config = json.loads(file.read_text())
    if config.get("sites"):
        config["sites"] = {k: feed_binding(v) for k, v in config["sites"].items()}
    return config


def load():
    return Hub(**configuration())


def expected_cost(item):
    # Previously stored proofs are from the free-only delivery policy.
    cost = item.get("cost", "免费")
    return "" if cost == "计费或未知" else cost


def check_cola(detail, item):
    # Details can omit hit_and_run. The fresh list must explicitly clear both flags.
    if (
        str(detail.get("id")) != item["rid"]
        or not item.get("mediaId")
        or detail.get("media_id") != item["mediaId"]
        or detail.get("download_allowed") is not True
        or detail.get("status") not in (None, "approved")
        or detail.get("publication_stage") not in (None, "published")
        or (free_status(detail) is True) != item.get("free", True)
        or detail.get("seed_guard") is not False
        or detail.get("hit_and_run", False) is not False
        or item["hr"] != 0
        or not re.fullmatch(
            "[a-f0-9]{40}(?:[a-fA-F0-9]{24})?", str(detail.get("info_hash", "")).lower()
        )
        or (
            item.get("hash")
            and detail["info_hash"].lower()
            not in item.get("hashes", [item["hash"].lower()])
        )
    ):
        raise Problem("COLAPT 作品、授权、Hash、免费或保种条件未通过复核")


class Hub:
    def __init__(self, sites=None, downloader=None, maintenance=None, media=None):
        self.site_observer = None
        self.media = media or {}
        if not isinstance(self.media, dict):
            raise ValueError("invalid media config")
        for key in (
            "tmdb",
            "subdl",
            "assrt",
            "host",
            "external_root",
            "external_owner",
            "volume",
            "scraper_root",
            "import_folder",
        ):
            if not isinstance(self.media.get(key, ""), str):
                raise ValueError("invalid media field")
        ids = self.media.get("tmdb_ids", {})
        if not isinstance(ids, dict) or any(
            type(i) is not int or not 0 < i < 10**12 for i in ids.values()
        ):
            raise ValueError("invalid TMDB mapping")
        channels = self.media.get("wxpush", {})
        if not isinstance(channels, dict) or any(
            not isinstance(ch, dict)
            or not isinstance(ch.get("token"), str)
            or not isinstance(ch.get("url"), str)
            for ch in channels.values()
        ):
            raise ValueError("invalid WXPush binding")
        self.maintenance = maintenance or {}
        if not isinstance(self.maintenance, dict):
            raise ValueError("invalid maintenance settings")
        self.sites = sites or {}
        if not isinstance(self.sites, dict):
            raise ValueError("invalid site bindings")
        self.sites = {k: feed_binding(v) for k, v in self.sites.items()}
        for site in self.sites.values():
            if (
                not isinstance(site, dict)
                or not isinstance(site.get("token"), str)
                or not site["token"].isprintable()
            ):
                raise ValueError("invalid connector")
            media = site.get("media", {})
            if not isinstance(media, dict) or not all(
                site.get("adapter") == "colapt"
                and isinstance(k, str)
                and re.fullmatch(r"[a-zA-Z0-9_.-]{1,80}", k)
                and isinstance(v, str)
                and re.fullmatch(r"(tv|anime):[A-Za-z0-9_.-]{1,80}", v)
                for k, v in media.items()
            ):
                raise ValueError("invalid COLAPT media identity")
            for field in ("works", "series"):
                mapping = site.get(field, {})
                if not isinstance(mapping, dict) or not all(
                    isinstance(v, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", v)
                    for v in mapping.values()
                ):
                    raise ValueError("invalid work mapping")
            if any(
                x.count("{episode}") != 1 or len(x) > 300 or len(x) < 14
                for x in site.get("series", {})
            ):
                raise ValueError("invalid episode template")
        self.qb = None
        self.client = None
        self.instance = (downloader or {}).get("instance")
        self.lock = threading.Lock()
        self.jobs = threading.Lock()
        self.scanner = threading.Lock()
        self.cache = OrderedDict()
        self.locks = {}
        self.cooldown = {}
        if downloader and downloader.get("allow_add") is True:
            self.qb = QB(downloader)
            self.path = valid_path(downloader["directory"])
            if self.path == "/":
                raise ValueError("separate directory required")
            self.client = "qb-" + digest(
                json.dumps([downloader["instance"], self.qb.base, self.path])
            )
        # RSS and explicit cleanup clearance must not invalidate existing subscription bindings.
        bindings = {
            k: {f: x for f, x in site.items() if f not in ("rss", "rss_bt", "clear_hr")}
            for k, site in self.sites.items()
        }
        if any(
            not isinstance(site.get(k, ""), str)
            for site in self.sites.values()
            for k in ("rss", "rss_bt")
        ):
            raise ValueError("invalid RSS binding")
        self._bindings = bindings
        self.version = self.binding_version(bindings)
        self.follow_aliases = {}

    def binding_version(self, keys):
        data = {k: self._bindings[k] for k in keys if k in self._bindings}
        return digest(json.dumps(data, sort_keys=True) + str(self.client))

    def follow_version(self, sources):
        # Include missing/sample source names explicitly. Order and revisions are
        # verified separately by the normal permissions and source selection path.
        return "follow:" + digest(
            json.dumps(sorted(sources)) + self.binding_version(sources)
        )

    def accepts_follow(self, policy):
        version = policy.get("version")
        sources = policy.get("sources") or {}
        if not version or not sources or policy.get("legacy"):
            return False
        current = self.follow_version(sources)
        return (
            version in (self.version, current)
            or self.follow_aliases.get((version, tuple(sorted(sources)))) == current
        )

    def secret(self, s):
        return binding(self.sites, s).get("token")

    def catalog(self, rows):
        c = Catalogs(Cola, SimpleNamespace(registry=registry(rows)))
        c.locks = self.locks
        c.cooldown = self.cooldown
        return c

    def remember(self, k, raw):
        with self.lock:
            self.cache[k] = (now() + 300, raw)
            while (
                len(self.cache) > 32
                or sum(len(x[1]) for x in self.cache.values()) > 32 * 1024 * 1024
            ):
                self.cache.popitem(last=False)

    def take(self, k):
        with self.lock:
            expires, raw = self.cache.pop(k, (0, None))
            return raw if expires > now() else None

    def lookup(self, rows, spec, site):
        if site["adapter"] == "sample":
            if (
                spec["season"] != 1
                or spec["quality"] not in ("", "1080p")
                or spec["page"] != 1
            ):
                return [], False
            items = []
            for work, title in CATALOG.items():
                if normalized(spec["query"]) in normalized(title):
                    items.append(
                        (
                            dict(
                                work=work,
                                title=title,
                                release=title + " S01 · 1080p",
                                episodes=list(range(1, 13)),
                                free=True,
                                cost="免费",
                                quality="1080p",
                                seeds=24,
                                rid=work,
                                hr=0,
                                size=0,
                                reason="",
                                hash="",
                            ),
                            None,
                        )
                    )
            return items, False
        key = site["id"]
        secret = self.secret(site)
        if not secret:
            raise Problem("未配置匹配的站点凭据")
        client = self.catalog(rows)
        season = spec["season"]
        kind = spec["kind"]
        try:
            releases, more = client.search(
                key, secret, spec["query"], kind, season, spec["page"]
            )
        except Problem as e:
            if self.site_observer:
                self.site_observer(key, e)
            raise
        if self.site_observer:
            self.site_observer(key)
        items = []
        rss_only = bool(rss_search.categories(site))
        feed = (
            spec.get("_feed") is True
            and kind == "anime"
            and site.get("follow")
            and rss_search.follow_feed(site)
        )
        manual = bool(spec.get("_manual"))
        receipts = {}
        if feed and site["adapter"] == "nexusphp" and releases and "_round" in spec:
            # Rotate the detail budget so older gaps are not starved.
            offset = 3 * spec["_round"] % len(releases)
            releases = releases[offset:] + releases[:offset]
        for row in releases[:100]:
            if feed and spec.get("_target", row.rid) != row.rid:
                continue
            if evaluate(
                row,
                kind,
                normalized(spec["query"]),
                spec.get("year", ""),
                [spec["quality"]] if spec["quality"] else [],
                spec["freeOnly"] and not feed,
                rss_site=key if rss_only else None,
                manual=manual and not feed,
            ):
                continue
            # Only explicit, operator-approved identities. Never fuzzy title matching.
            rules = self.sites[key]
            bindings = (
                {rules["works"][row.rid]}
                if row.rid in rules.get("works", {})
                else set()
            )
            if kind in ("tv", "anime"):
                for template, canonical in rules.get("series", {}).items():
                    prefix, suffix = template.split("{episode}")
                    match = re.fullmatch(
                        re.escape(prefix) + r"([0-9]{1,4})" + re.escape(suffix),
                        row.title,
                    )
                    if match and declared(row, season) == {int(match[1])}:
                        bindings.add(canonical)
            if (
                feed
                and row.media_id
                and row.media_id == str(spec.get("_series", {}).get("id", ""))
            ):
                # A matching TMDB identifier supplies a missing year only.
                # Any explicit conflicting year still fails matches_release.
                row.year = spec["_series"]["year"]
            explicit = bool(bindings)
            if key == "cola" and kind in ("tv", "anime"):
                canonical = rules.get("media", {}).get(row.media_id, "")
                explicit = explicit or bool(canonical)
                if row.media_id and canonical.startswith(kind + ":"):
                    bindings.add(canonical.split(":", 1)[1])
                else:
                    bindings.clear()
            binding = next(iter(bindings)) if len(bindings) == 1 else ""
            if not isinstance(binding, str) or not re.fullmatch(
                r"[A-Za-z0-9_.-]{1,80}", binding
            ):
                binding = ""
            if (
                not explicit
                and (feed or site["adapter"] in ("nexusphp", "colapt"))
                and (key != "cola" or row.media_id)
                and matches_release(row, spec)
            ):
                binding = spec["_series"]["work"].partition(":")[2]
            eps = sorted(declared(row, season)) if kind in ("tv", "anime") else [0]
            if key == "cola" and kind in ("tv", "anime"):
                stated = {int(a or b) for a, b in SEASON.findall(row.title)}
                if stated and stated != {season}:
                    continue
            # Bare season releases are eligible only with an explicit identity,
            # a unique season and a complete, inspectable listing.
            season_pack = (
                not eps
                and site["packs"] != "off"
                and row.count > 1
                and {
                    int(a or b) for a, b in SEASON.findall(row.title + " " + row.extra)
                }
                == {season}
                and not RANGE.search(row.title)
                and not CHINESE.search(row.title + " " + row.extra)
            )
            # A manual release identity never becomes a series or a coverage claim for other releases.
            whole = (
                manual
                and kind in ("tv", "anime")
                and (
                    not eps
                    and not season_pack
                    or len(eps) > 1
                    and site["packs"] == "off"
                )
            )
            if whole:
                eps = [0]
            once = manual and (
                not binding
                or whole
                or not quality(row)
                or row.free is not True
                or rss_only
            )
            if once:
                binding = "release-" + digest(key + ":" + row.rid)
            reason = ""
            if (
                rss_only
                and not feed
                and (
                    not manual
                    or not row.size
                    or not re.fullmatch(
                        "[a-fA-F0-9]{40}(?:[a-fA-F0-9]{24})?", row.digest or ""
                    )
                    or not rss_search.checked_link(site, row.rid, secret, row.link)
                )
            ):
                reason = "RSS 缺少可核对的取种地址、文件大小或 Hash，仅支持搜索"
            elif not self.qb:
                reason = "未授权下载器"
            elif not binding:
                reason = "缺少可信作品映射"
            elif not eps and not season_pack:
                reason = "季集不明确"
            elif len(eps) > 1 and site["packs"] == "off":
                reason = "本站未开放合集"
            elif not quality(row) and not manual:
                reason = "画质未知"
            elif row.kind != kind and (row.kind or not manual):
                reason = "资源类型待核对"
            elif row.warnings and key == "dc" and not manual:
                reason = "分卷待核对"
            elif feed:
                if (
                    len(eps) != 1
                    or eps[0] < spec.get("_start", 1)
                    or eps[0] in spec.get("_skip", ())
                ):
                    continue
                if row.media_id and row.media_id != str(
                    spec.get("_series", {}).get("id", "")
                ):
                    reason = "站点作品编号不匹配"
                elif any(
                    int(a) != eps[0] or int(b or a) != eps[0]
                    for a, b in CHINESE.findall(row.title)
                ):
                    reason = "集号冲突"
                else:
                    reason = check_anime(site, row, secret, receipts)
            elif row.free is not True and not manual:
                reason = "目前仅允许已确认免费的版本"
            if not re.fullmatch(
                "[a-fA-F0-9]{40}(?:[a-fA-F0-9]{24})?", str(row.digest or "")
            ):
                row.digest = ""
            if not 0 <= row.size < 2**63:
                continue
            items.append(
                (
                    dict(
                        work=kind + ":" + binding,
                        onceOnly=once,
                        title=row.extra or row.title,
                        release=row.title,
                        episodes=eps,
                        free=row.free is True,
                        cost=row.cost or ("免费" if row.free is True else "计费或未知"),
                        quality=quality(row),
                        seeds=row.seeds,
                        rid=row.rid,
                        hr=row.hr if type(row.hr) is int else None,
                        size=row.size,
                        reason=reason,
                        hash=row.digest,
                        **(
                            {"mediaId": row.media_id, "releaseGroup": row.group}
                            if key == "cola"
                            else {}
                        ),
                    ),
                    row,
                )
            )
        return sorted(
            items, key=lambda item: (bool(item[0]["reason"]), -(item[0]["seeds"] or 0))
        ), more

    def prepare(self, rows, s, item, automatic=False):
        if automatic and (
            item.get("free") is not True
            or item["spec"].get("_manual")
            or item.get("onceOnly")
            or item["spec"]["kind"] in ("music", "private")
        ):
            raise Problem("此资源仅支持单次下载")
        if item["reason"]:
            raise Problem(item["reason"])
        if s["adapter"] == "sample":
            return {
                **item,
                "client": SAMPLE,
                "partial": True,
                "rule": "本地模拟，不会取种或写入媒体目录",
            }, None
        # Re-read the exact site. An explicit choice never falls back to another source.
        spec = item["spec"]
        feed = (
            rss_search.follow_feed(s)
            and spec.get("_feed") is True
            and spec["kind"] == "anime"
        )
        if feed and not (
            automatic
            and s["follow"]
            and item["free"] is True
            and item["hr"] == 0
            and len(item["episodes"]) == 1
        ):
            raise Problem("仅允许已核验的动画单集追更")
        results, _ = self.lookup(
            rows, dict(spec, _target=item["rid"]) if feed else spec, s
        )
        pair = next(((a, b) for a, b in results if a["rid"] == item["rid"]), None)
        if not pair or any(pair[0][k] != item[k] for k in pair[0] if k != "seeds"):
            raise Problem("来源、费用或版本已变化，请重新搜索")
        row = pair[1]
        key = s["id"]
        client = self.catalog(rows)

        manual_feed = bool(spec.get("_manual") and rss_search.follow_feed(s))

        def check(detail):
            if feed or manual_feed:
                return
            if key == "cola":
                check_cola(detail, item)
                return
            if detail.get("download_allowed") is False:
                raise Problem("下载授权已变化")
            if s["adapter"] == "nexusphp" and nexus_cost(
                (detail.get("promotion_info") or {}).get("down_multiplier")
            ) != expected_cost(item):
                raise Problem("计费状态变化")
            if automatic and detail.get("hr") != 0:
                raise Problem("保种状态未确认")

        if automatic and (
            (not feed and s["adapter"] not in ("colapt", "nexusphp")) or row.hr != 0
        ):
            raise Problem("自动交付要求明确无 H&R 标记")
        report, raw = client.read(
            key,
            lambda: fetch_manifest(
                client,
                key,
                self.secret(s),
                row,
                spec["season"],
                before_download=check,
                **({"manual_feed": True} if manual_feed else {}),
            ),
        )
        verify_trackers(raw, key, client.registry.sites)
        if "hashes" in report:
            self.qb.login()
            build = json.loads(self.qb.call("app/buildInfo"))
            if not str(build.get("libtorrent", "")).startswith("2."):
                raise Problem(
                    "当前下载器未启用 libtorrent 2，无法核对 v2 文件树，请使用支持 v2 的 qBittorrent 构建"
                )
            item = dict(
                item, hashes=report["hashes"], paddedSize=report.get("paddedSize")
            )
        report["protection"] = protection(key, report["hr"], client.registry)
        eps = set(item["episodes"]) if spec["kind"] in ("tv", "anime") else set()
        if report["hr"] != row.hr or not report["matched"]:
            raise Problem("保种状态变化或缺少 Hash")
        if (
            (item.get("onceOnly") and item["episodes"] == [0])
            or spec["kind"] in ("music", "private", "movie")
            and (report["count"] > 1 or spec["kind"] != "movie")
        ):
            media = {"music": {"音频"}, "private": {"音频", "视频"}}.get(
                spec["kind"], {"视频"}
            )
            files = report["files"]
            if not any(f["role"] in media and f["size"] for f in files):
                required = "或".join(sorted(media))
                examples = "、".join(Path(f["path"]).name for f in files[:2])
                raise Problem(
                    f"整包共 {len(files)} 个文件，没有找到大小大于 0 的受支持{required}文件。"
                    f"请检查文件格式和大小（{examples}）。未向 qBittorrent 提交任务。"
                )
            for f in files:
                if f["role"] not in media and not (
                    f["role"] == "辅助"
                    and f["path"]
                    .lower()
                    .endswith(
                        (
                            ".cue",
                            ".log",
                            ".txt",
                            ".jpg",
                            ".jpeg",
                            ".png",
                            ".nfo",
                            ".md5",
                            ".srt",
                            ".ass",
                            ".lrc",
                            ".m3u",
                            ".m3u8",
                            ".sfv",
                            ".accurip",
                            ".ffp",
                            ".sha1",
                            ".sha256",
                            ".md5sum",
                            ".bmp",
                            ".tif",
                            ".tiff",
                            ".webp",
                            ".avif",
                            ".gif",
                            ".pdf",
                            ".smi",
                        )
                    )
                ):
                    name = Path(f["path"]).name
                    suffix = Path(name).suffix.lower()
                    reason = {
                        "辅助": (
                            f"Cola 暂不支持将 {suffix} 文件作为附件下载"
                            if suffix
                            else "文件没有扩展名，Cola 无法判断附件格式"
                        ),
                        "分卷": "这是压缩包或分卷文件，Cola 无法检查其中的内容",
                        "填充": "这是种子填充文件，Cola 暂不支持核对这类文件",
                        "季号冲突": "视频的季号与当前选择不一致",
                        "样片": "Cola 将这段视频识别为样片，当前整包不支持附带样片",
                        "视频": "音乐整包中含有视频，Cola 暂不支持音视频混合下载",
                        "音频": "视频整包中含有独立音频，Cola 暂不支持这种组合",
                    }.get(f["role"], "Cola 无法识别这个文件的类型")
                    raise Problem(
                        f"第 {f['index'] + 1} 个文件「{name}」未通过检查。"
                        f"{reason}，因此整包未提交给 qBittorrent。"
                    )
            if not report["single_file"]:
                self.qb.login()
                if self.qb.version < (5, 0):
                    raise Problem("带目录的资源需要 qBittorrent 5 或以上版本")
            return {
                **item,
                "bundle": [[f["path"], f["size"]] for f in files],
                "hash": report["hash"],
                "size": report["size"],
                "client": self.client,
                "rule": report["protection"]["rule"],
            }, raw
        if report["count"] > 1:
            layout = packs.shape(report, item, s, spec["season"])
            self.qb.login()
            if self.qb.version < (5, 0):
                raise Problem("合集需要 qBittorrent 5 或以上版本")
            return {
                **item,
                **layout,
                "declared": item["episodes"],
                "hash": report["hash"],
                "size": report["size"],
                "client": self.client,
                "rule": report["protection"]["rule"],
            }, raw
        issue = check_files(report, spec["kind"], eps, eps)
        if issue or (spec["kind"] in ("tv", "anime") and len(eps) != 1):
            raise Problem(issue or "仅交付可核对 Hash 的单文件正片")
        # qB 5 is explicitly sent NoSubfolder. A one-entry files list
        # therefore lands under the verified leaf name, not info.name.
        leaf = report["files"][0]["path"]
        if not report["single_file"]:
            if "/" in leaf:
                raise Problem("暂不支持嵌套目录中的单文件")
            self.qb.login()
            if self.qb.version < (5, 0):
                raise Problem("带目录的单文件需要 qBittorrent 5 或以上版本")
        return {
            **item,
            "hash": report["hash"],
            "size": report["size"],
            "file": leaf,
            "client": self.client,
            "rule": report["protection"]["rule"],
        }, raw

    def recheck(self, rows, s, item):
        # A fresh lookup is read-only. Never re-fetch a torrent on submit.
        spec = item["spec"]
        feed = spec.get("_feed") is True and rss_search.follow_feed(s)
        hits, _ = self.lookup(
            rows, dict(spec, _target=item["rid"]) if feed else spec, s
        )
        match = next((a for a, b in hits if a["rid"] == item["rid"]), None)
        if not match or any(
            match[k] != (item.get("declared", item[k]) if k == "episodes" else item[k])
            for k in match
            if k not in ("seeds", "size", "hash")
        ):
            raise Problem("版本、权限或费用发生变化，请重新搜索")
        if (
            match["hash"]
            and match["hash"].lower() not in item.get("hashes", [item["hash"].lower()])
        ) or (
            match["size"]
            and match["size"] not in (item["size"], item.get("paddedSize"))
        ):
            raise Problem("文件发生变化，请重新核验")
        if feed or (spec.get("_manual") and rss_search.follow_feed(s)):
            return
        if s["adapter"] == "nexusphp":
            self.detail(rows, s, item)
        elif s["adapter"] == "colapt":
            client = self.catalog(rows)
            detail = client.read(
                "cola",
                lambda: client.site_factory(self.secret(s)).detail(int(item["rid"])),
            )
            check_cola(detail, item)

    def detail(self, rows, s, item):
        key = s["id"]
        client = self.catalog(rows)
        url = "https://" + s["domain"] + "/api/v1/detail/" + item["rid"]
        raw = client.read(
            key,
            lambda: client.get(
                key,
                url,
                {
                    "Authorization": "Bearer " + self.secret(s),
                    "Accept": "application/json",
                },
            ),
        )
        body = json.loads(raw)
        detail = body["data"]["data"]
        if (
            body.get("ret") != 0
            or str(detail["id"]) != item["rid"]
            or detail["hash"].lower() not in (item.get("hashes") or [item["hash"]])
            or detail.get("hr") != item["hr"]
            or detail.get("download_allowed") is False
            or nexus_cost((detail.get("promotion_info") or {}).get("down_multiplier"))
            != expected_cost(item)
        ):
            raise Problem("详情、计费或保种条件发生变化，请重新核验")

    def transfer_info(self, op):
        proof = json.loads(op["proof"])
        if self.client != op["client"] or not self.qb:
            return None
        row = self.qb.find(op["hash"])
        if (
            not row
            or not packs.matches_task(row, op, proof)
            or proof["tag"] not in [t.strip() for t in row.get("tags", "").split(",")]
        ):
            return None
        if row.get("save_path", "").rstrip("/") != proof["path"]:
            return None
        files = self.qb.files(op["hash"])
        if proof.get("bundle"):
            expected = proof["bundle"]
            if len(files) != len(expected):
                return None
            done = 0
            for i, (f, (path, size)) in enumerate(zip(files, expected)):
                progress = f.get("progress")
                if (
                    f.get("index") != i
                    or f.get("name") != path
                    or f.get("size") != size
                    or type(progress) not in (float, int)
                    or not 0 <= progress <= 1
                ):
                    return None
                done += size * progress
            return row, done / proof["size"]
        if (
            len(files) != 1
            or files[0].get("index") != 0
            or files[0].get("name") != proof["file"]
            or files[0].get("size") != proof["size"]
        ):
            return None
        progress = files[0].get("progress")
        if type(progress) not in (int, float) or not 0 <= progress <= 1:
            return None
        return row, progress

    def send(self, op, raw, stopped=False):
        proof = json.loads(op["proof"])
        if (
            not raw
            or not self.qb
            or op["client"] != self.client
            or self.qb.find(op["hash"])
        ):
            return
        # A dedicated operation folder prevents unverified path reuse.
        self.qb.add(
            raw, proof["path"], stopped=stopped, tag=proof["tag"], keep_seeding=True
        )
        return True
