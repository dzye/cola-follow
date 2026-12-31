"""No configurable hosts. Never persist bearer tokens, signed URLs or API responses in search cache."""

import hashlib
import json
import re
import threading
import time
from http.client import HTTPException
from urllib import error, parse, request

from ..clients import NoRedirect, Problem

SITES = {"assrt": "射手网", "subdl": "SubDL"}
BASE = {"assrt": "https://api.assrt.net/v1/", "subdl": "https://api.subdl.com/api/v2/"}


def fetch(site, path, token="", params=None, binary=False):
    url = BASE[site] + path if token else path
    if params:
        url += "?" + parse.urlencode(params)
    limit = (48 if binary else 6) * 1024**2
    opener = request.build_opener(NoRedirect())
    for turn in range(4):
        u = parse.urlsplit(url)
        if token and not turn and url.startswith(BASE[site]):
            headers = {"Authorization": "Bearer " + token}
        elif (
            site == "assrt"
            and re.fullmatch(r"file\d+\.assrt\.net", u.netloc)
            and u.scheme in ("http", "https")
        ):
            url = u._replace(
                scheme="https", path=parse.quote(u.path, safe="/%:+.-_()")
            ).geturl()
            headers = {}
        elif (
            site == "subdl"
            and u.scheme == "https"
            and u.netloc in ("dl.subdl.com", "api.subdl.com")
        ):
            headers = {}
        else:
            raise Problem("字幕下载地址无效或已过期")
        try:
            with opener.open(
                request.Request(
                    url, headers={**headers, "User-Agent": "ColaFollow/1.0"}
                ),
                timeout=28,
            ) as r:
                body = r.read(limit + 1)
                if len(body) > limit:
                    raise Problem("字幕文件超过大小限制")
                if binary:
                    return body
                d = json.loads(body)
                if not isinstance(d, dict):
                    raise ValueError
                if site == "assrt" and d.get("status") != 0:
                    code = d.get("status")
                    if code == 30900:
                        raise Problem("射手网额度不足", "quota")
                    if code in (1, 20001):
                        raise Problem("射手网密钥无效", "auth")
                    raise Problem("射手网暂时无法查询", "retry")
                if site == "subdl" and d.get("status") is False:
                    raise Problem("SubDL 拒绝请求，请核对密钥与额度", "retry")
                return d
        except error.HTTPError as e:
            with e:
                if (
                    binary
                    and e.code in (301, 302, 307, 308)
                    and e.headers.get("Location")
                ):
                    url = parse.urljoin(url, e.headers["Location"])
                    continue
                code = (
                    "auth"
                    if e.code in (401, 403) and token
                    else "quota"
                    if e.code in (429, 509, 402)
                    else "retry"
                )
                raise Problem(
                    f"{SITES[site]} 请求失败（HTTP {e.code}）", code
                ) from None
        except (OSError, ValueError, HTTPException):
            raise Problem(f"{SITES[site]} 连接或响应异常", "retry") from None
    raise Problem("字幕地址跳转过多")


def unpack(site, d):
    if site == "assrt":
        for x in d.get("sub", {}).get("subs") or []:
            names = [v["f"] for v in x.get("filelist") or [] if v.get("f")]
            yield dict(
                site=site,
                id=str(x["id"]),
                release=x.get("filename") or x.get("native_name") or "",
                title=x.get("native_name") or "",
                group=x.get("release_site") or "",
                names=names,
                lang=(x.get("lang") or {}).get("desc", ""),
            )
    else:
        results = d.get("results") or []
        title = results[0].get("name") if len(results) == 1 else ""
        for x in d.get("subtitles") or []:
            names = [v["name"] for v in x.get("unpack_files") or [] if v.get("name")]
            yield dict(
                site=site,
                id=str(x["n_id"]),
                release=x.get("release_name") or "",
                title=title or "",
                names=names,
                group=x.get("author") or "",
                lang=x.get("language") or "",
                season=x.get("season"),
                episode=x.get("episode"),
            )


class Providers:
    def __init__(self, store):
        self.store = store
        self.locks = {s: threading.Lock() for s in SITES}
        self.next = dict.fromkeys(SITES, 0)
        self.quota = {}
        self.errors = {}
        self.invalid = {}

    def call(self, site, key, path, params=None, binary=False, testing=False):
        with self.locks[site]:
            wait = self.next[site] - time.monotonic()
            if wait > 16 and not testing:
                raise Problem(SITES[site] + " 等待额度恢复", "quota")
            if self.invalid.get(site) == key and not testing:
                raise Problem(SITES[site] + " 密钥无效，请重新配置", "auth")
            if wait > 0 and wait <= 16:
                time.sleep(wait)
            self.next[site] = time.monotonic() + (15 if site == "assrt" else 0.6)
            try:
                d = fetch(site, path, key, params, binary)
                self.errors.pop(site, None)
                self.invalid.pop(site, None)
                return d
            except Problem as e:
                self.errors[site] = str(e)
                if e.code == "quota":
                    self.next[site] = time.monotonic() + (
                        65 if site == "assrt" else 1800
                    )
                if e.code == "auth":
                    self.invalid[site] = key
                raise

    def test(self, site, key):
        if site == "assrt":
            d = self.call(site, key, "user/quota", testing=True)
            label = f"当前可用 {int(d['user']['quota'])} 次"
        else:
            usage = self.call(site, key, "me", testing=True)["usage"]
            label = " · ".join(
                f"{name} {int(usage[k]['used'])}/{int(usage[k]['limit'])}"
                for k, name in (("search", "搜索"), ("downloads", "下载"))
            )
        self.quota[site] = label
        return label

    def search(self, site, key, video, keyword="", refresh=False):
        ep = video.get("episode")
        code = f"S{video['season']:02}E{ep:02}" if ep else video.get("year", "")
        title = video["english"] or video["title"]
        if site == "assrt":
            path = "sub/search"
            queries = (
                [dict(q=keyword, filelist=1)]
                if keyword
                else [
                    dict(q=f"{title} {code}".strip(), filelist=1),
                    dict(q=title, filelist=1),
                    dict(q=video["title"], filelist=1),
                ]
            )
        else:
            path = "subtitles/search"
            base = dict(languages="ZH,ZH_BG,ZH_TW,ZH_CN", type="tv" if ep else "movie")
            if ep:
                base.update(season=video["season"], episode=ep)
            ids = (
                [dict(film_name=keyword)]
                if keyword
                else [{k: video[k]} for k in ("imdb_id", "tmdb_id") if video.get(k)]
                + [dict(film_name=title)]
            )
            queries = [dict(base, **item) for item in ids]
            if ep:
                queries.append(dict(base, **ids[0], full_season=1))
                queries[-1].pop("episode")
        seen = set()
        for params in queries:
            if site == "assrt" and len(params["q"]) < 3:
                continue
            cache = hashlib.sha256(
                json.dumps([site, params], sort_keys=True).encode()
            ).hexdigest()
            if cache in seen:
                continue
            seen.add(cache)
            rows = self.store.rows(
                "SELECT payload FROM subtitle_search_cache WHERE key=? AND expires>?",
                (cache, time.time()),
            )
            if rows and not refresh:
                items = json.loads(rows[0]["payload"])
            else:
                d = self.call(site, key, path, params)
                try:
                    items = list(unpack(site, d))[:30]
                except (TypeError, ValueError, KeyError, AttributeError):
                    raise Problem(SITES[site] + " 搜索响应异常", "retry") from None
                self.store.write(
                    "INSERT OR REPLACE INTO subtitle_search_cache VALUES(?,?,?)",
                    (cache, time.time() + 3600, json.dumps(items)),
                )
            for x in items:
                yield x

    def download(self, item, key):
        ident = item["id"]
        if not re.fullmatch(r"[\w-]{1,80}", ident):
            raise Problem("字幕编号无效")
        if item["site"] == "subdl":
            return self.call(
                "subdl",
                key,
                f"subtitles/{ident}/download",
                {"format": "zip"},
                binary=True,
            )
        d = self.call("assrt", key, "sub/detail", {"id": ident})
        try:
            url = d["sub"]["subs"][0]["url"]
            if not isinstance(url, str):
                raise ValueError
        except (KeyError, TypeError, IndexError, ValueError):
            raise Problem("射手网未提供有效下载地址", "retry") from None
        return fetch("assrt", url, binary=True)
