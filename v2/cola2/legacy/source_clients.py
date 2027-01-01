# Ported from app/ at 7d1cb94. No V1 storage or schedulers.
"""GET-only catalog adapters. No download URL, tracker or raw response leaves this module."""

import ipaddress
import json
import os
import re
import socket
import threading
import time
from dataclasses import dataclass, field
from http.client import HTTPException, HTTPSConnection
from urllib import error, parse, request
from xml.etree import ElementTree as ET

from . import rss_search
from .clients import USER_AGENT, NoRedirect, Problem
from .cola_terms import free_status, protection_flag
from .episodes import coverage
from .source_config import BUILTIN, DEFAULT


def seed_count(release):
    value = release.get("seeders", release.get("seeds"))
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,12}", value.strip()):
        return int(value)
    return None


LIMIT = 5 * 1024 * 1024
CATEGORIES = {
    "bao": {401: "movie", 402: "tv", 405: "anime"},
    "nova": {401: "movie", 402: "tv", 405: "anime", 412: "anime"},
    "lemon": {
        401: "movie",
        406: "tv",
        403: "anime",
        402: "music",
        405: "documentary",
        407: "variety",
    },
}
SAMPLES = {
    "cola": "雪中悍刀行",
    "bao": "雪中悍刀行",
    "nova": "雪中悍刀行",
    "lemon": "凡人修仙传",
    "luna": "Blue Note",
    "dc": "Planet Earth",
    "retro": "Tom and Jerry",
    "bp": "test",
}


def clean(text):
    if not isinstance(text, str) or re.search(
        r"://|magnet:|passkey|token[=:]|api[_-]?key|[a-z0-9_-]{32,}", text, re.I
    ):
        return ""
    return " ".join(text.split())[:300]


@dataclass
class Candidate:
    rid: str
    title: str
    seeds: int | None
    extra: str = ""
    kind: str = ""
    quality: str = ""
    year: str = ""
    free: bool | None = None
    allowed: bool = True
    scope: set | None = None
    warnings: list = field(default_factory=list)
    cost: str = ""
    digest: str = ""
    size: int = 0
    count: int = 0
    hr: int | None = None
    link: str = field(default="", repr=False)
    chinese_subtitles: bool = False
    media_id: str = ""
    group: str = ""


def category(site, x, registry=DEFAULT):
    categories = registry.entries[site]["categories"]
    if categories:
        return categories.get(str(x.get("category")), "unknown")
    if site == "luna":
        return "music"
    label = str((x.get("category_info") or {}).get("name", ""))
    for pattern, kind in (
        ("动漫|动画|anime", "anime"),
        ("剧集|电视剧|TV Series", "tv"),
        ("电影|movie", "movie"),
        ("纪录|documentary", "documentary"),
    ):
        if re.search(pattern, label, re.I):
            return kind
    return CATEGORIES[site].get(int(x.get("category") or 0), "")


def xml_channel(raw):
    # Restrict to UTF-8, do not let declarations expand external or internal entities.
    text = raw.decode("utf-8-sig")
    if "\x00" in text or re.search(r"<!DOCTYPE|<!ENTITY", text, re.I):
        raise ValueError
    root = ET.fromstring(text)
    if root.tag != "rss" or (channel := root.find("channel")) is None:
        raise ValueError
    return channel


def torznab(channel):
    for item in channel.findall("item"):
        attrs = {a.get("name"): a.get("value") for a in item.findall("{*}attr")}
        guid = parse.urlsplit(item.findtext("guid", ""))
        rid = parse.parse_qs(guid.query).get("id", [""])[0]
        yield Candidate(
            rid,
            clean(item.findtext("title")),
            seed_count(attrs),
            kind="anime",
            hr=rss_search.torznab_flags(item, retro=True),
            media_id=attrs.get("tmdbid") or "",
            size=int(item.findtext("size") or attrs.get("size") or 0),
            digest=attrs.get("infohash") or "",
            link=item.find("enclosure").get("url", "")
            if item.find("enclosure") is not None
            else "",
            free=attrs.get("downloadvolumefactor") in ("0", "0.0"),
        )


def nexus_cost(promo):
    return {
        "0": "免费",
        "0.0": "免费",
        "0.5": "50% 计费",
        "0.3": "30% 计费",
        "1": "正常计费",
        "1.0": "正常计费",
    }.get(str(promo), "")


def nexus(site, rows, registry=DEFAULT):
    for x in rows:
        promo = (x.get("promotion_info") or {}).get("down_multiplier")
        cost = nexus_cost(promo)
        yield Candidate(
            str(x["id"]),
            clean(x["name"]),
            seed_count(x),
            clean(x.get("small_descr")),
            category(site, x, registry),
            free=None if promo is None else str(promo) in ("0", "0.0"),
            cost=cost,
            digest=x.get("hash") or "",
            size=int(x.get("size") or 0),
            count=int(x.get("numfiles") or 0),
            hr=x.get("hr"),
            warnings=["有保种标记"] if x.get("hr") in (1, "1") else [],
        )


def colapt(client, query, kind, season, page):
    params = {"view": "torrents", "q": query, "sort": "latest"}
    if kind:
        params["category"] = kind
    result = client.page(params, page, 50)
    rows = []
    for item in result["items"]:
        media = item.get("media") or {}
        for v in item.get("versions", []):
            scope = (
                coverage(v, media, season)
                if season and v.get("release_scope")
                else None
            )
            rows.append(
                Candidate(
                    str(v["id"]),
                    clean(v.get("release_name")),
                    seed_count(v),
                    clean(media.get("title")),
                    media.get("category", ""),
                    clean(v.get("resolution")),
                    str(media.get("year") or ""),
                    allowed=(
                        v.get("download_allowed") is not False
                        and v.get("status") in (None, "approved")
                        and v.get("publication_stage") in (None, "published")
                        and v.get("media_id") in (None, media.get("media_id"))
                        and (v.get("release_scope") or {}).get("category")
                        in (None, media.get("category"))
                    ),
                    scope=scope,
                    group=clean(v.get("release_group")),
                    media_id=str(media.get("media_id") or ""),
                    free=free_status(v),
                    hr=protection_flag(v),
                    digest=v.get("info_hash") or "",
                    size=int(v.get("size_bytes") or 0),
                    chinese_subtitles=any(
                        s in ("zh", "zh-Hans", "zh-Hant")
                        for s in v.get("subtitles") or []
                    ),
                )
            )
    return rows, page < result["total_pages"]


def public_connection(address, timeout, source_address):
    # Pin the checked IP for the TCP connection. TLS still verifies the original host.
    host, port = address
    answers = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    for _, _, _, _, addr in answers:
        ip = ipaddress.ip_address(addr[0])
        if (
            not ip.is_global
            or ip.is_multicast
            or ip.is_reserved
            or (ip.version == 6 and (ip.ipv4_mapped or ip.sixtofour or ip.teredo))
        ):
            raise Problem("自定义站点只允许公网 HTTPS 地址")
    last = OSError()
    for _, _, _, _, addr in answers:
        try:
            return socket.create_connection((addr[0], port), timeout, source_address)
        except OSError as exc:
            last = exc
    raise last


class PublicHTTPS(HTTPSConnection):
    def connect(self):
        self._create_connection = public_connection
        super().connect()


class PublicHandler(request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(PublicHTTPS, req)


class Catalogs:
    def __init__(self, site_factory, settings=None):
        self.settings = settings
        self.site_factory = site_factory
        self.locks = {}
        self.cooldown = {}

    @property
    def registry(self):
        return self.settings.registry if self.settings else DEFAULT

    def get(self, site, url, headers):
        req = request.Request(url, headers={"User-Agent": USER_AGENT, **headers})
        handlers = [NoRedirect(), request.ProxyHandler({})]
        proxy = os.environ.get("COLA2_NOVA_PROXY", "") if site == "nova" else ""
        if proxy:
            parts = parse.urlsplit(url)
            if parts.scheme != "https" or parts.netloc != "pt.novahd.top":
                raise Problem("NovaHD 代理仅允许本站 HTTPS")
            try:
                target = parse.urlsplit(proxy)
                if (
                    target.scheme != "http"
                    or not target.hostname
                    or not target.port
                    or target.username is not None
                    or target.path not in ("", "/")
                    or target.query
                    or target.fragment
                ):
                    raise ValueError
            except ValueError:
                raise Problem("请核对 NovaHD HTTP CONNECT 代理地址") from None
            req.add_unredirected_header("Host", parts.netloc)
            req.set_proxy(target.netloc, "http")
        if site not in BUILTIN:
            parts = parse.urlsplit(url)
            if parts.scheme != "https" or parts.netloc != self.registry.sites[site][1]:
                raise Problem("自定义站点地址不匹配")
            handlers.append(PublicHandler())
        opener = request.build_opener(*handlers)
        try:
            with opener.open(req, timeout=18) as response:
                raw = response.read(LIMIT + 1)
                if response.status != 200 or len(raw) > LIMIT:
                    raise ValueError
                return raw
        except error.HTTPError as exc:
            with exc:
                if exc.code == 429:
                    retry = exc.headers.get("Retry-After", "")
                    self.cooldown[site] = time.monotonic() + (
                        int(retry) if re.fullmatch(r"\d{1,7}", retry) else 60
                    )
                reason = {401: "认证失效", 403: "访问受限", 429: "请求限流"}.get(
                    exc.code, "请求失败"
                )
                raise Problem(f"{reason}（HTTP {exc.code}）") from None

    def read(self, site, operation):
        with self.locks.setdefault(site, threading.Lock()):
            if self.cooldown.get(site, 0) > time.monotonic():
                raise Problem("站点限流冷却中")
            try:
                return operation()
            except (OSError, HTTPException):
                raise Problem("连接失败或超时") from None
            except (
                ArithmeticError,
                ValueError,
                KeyError,
                TypeError,
                AttributeError,
                ET.ParseError,
                RecursionError,
            ):
                raise Problem("返回格式异常，请检查接口或授权") from None

    def search(self, site, token, query, kind, season, page):
        rows, more = self.read(
            site, lambda: self._search(site, token, query, kind, season, page)
        )
        for row in rows:
            if token and token in row.title:
                row.title = ""
            if token and token in row.extra:
                row.extra = ""
        return rows, more

    def _search(self, site, token, query, kind, season, page):
        if site == "cola":
            return colapt(self.site_factory(token), query, kind, season, page)
        registry = self.registry
        adapter = registry.adapter(site)
        base = "https://" + registry.sites[site][1]
        if rss_search.categories(registry.entries[site]):
            return rss_search.search(
                self, registry.entries[site], token, query, kind, page
            )
        fixed = registry.entries[site]["kind"]
        headers = {"Accept": "application/json", "Authorization": "Bearer " + token}
        if adapter == "torznab":
            if site == "retro":
                base = "https://www.retrotoon.world"
            url = (
                base
                + "/torznab.php?"
                + parse.urlencode(
                    dict(
                        apikey=token,
                        t="search",
                        q=query,
                        limit=50,
                        offset=(page - 1) * 50,
                    )
                )
            )
            channel = xml_channel(self.get(site, url, {}))
            rows = list(torznab(channel))
            for row in rows:
                row.kind = fixed
            return rows, len(rows) == 50
        if adapter == "digitalcore":
            path, params = (
                "/api/v1/torrents",
                dict(search=query, limit=50, offset=(page - 1) * 50),
            )
            headers = {"X-API-KEY": token, "Accept": "application/json"}
        elif adapter == "unit3d":
            path, params = "/api/torrents/filter", dict(name=query, page=page)
        else:
            path, params = "/api/v1/torrents", {"filter[title]": query, "page": page}
        raw = self.get(site, base + path + "?" + parse.urlencode(params), headers)
        # DigitalCore returns HTTP 200 with an empty body for an empty result set.
        if site == "dc" and raw == b"":
            return [], False
        data = json.loads(raw)
        if adapter == "nexusphp":
            if data.get("ret") != 0:
                raise Problem("站点拒绝查询，请检查令牌权限", "site_auth")
            block = data["data"]
            return list(nexus(site, block["data"], registry)), int(
                block["meta"]["last_page"]
            ) > page
        if adapter == "unit3d":
            rows = []
            for item in data["data"]:
                x = item["attributes"]
                rows.append(
                    Candidate(
                        str(item["id"]),
                        clean(x["name"]),
                        seed_count(x),
                        kind=fixed,
                        link=x.get("download_link") or "",
                        digest=x.get("info_hash") or x.get("infohash") or "",
                        size=int(x.get("size") or 0),
                        count=int(x.get("num_file") or 0),
                        year=str(x.get("release_year") or ""),
                        free=str(x.get("freeleech")) == "100",
                    )
                )
            return rows, bool(data["links"].get("next"))
        if not isinstance(data, list):
            raise ValueError
        rows = []
        for x in data:
            warnings = [] if x.get("unrar") in (1, "1", True) else ["需确认分卷与正片"]
            rows.append(
                Candidate(
                    str(x["id"]),
                    clean(x["name"]),
                    seed_count(x),
                    clean(x.get("title")),
                    kind="" if site == "dc" else fixed,
                    digest=x.get("info_hash") or x.get("infohash") or "",
                    year=str(x.get("year") or ""),
                    size=int(x.get("size") or 0),
                    count=int(x.get("numfiles") or 0),
                    warnings=warnings,
                )
            )
        return rows, len(rows) == 50
