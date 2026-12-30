"""Search COLAPT movie groups and keep only versions shown to the administrator."""
from copy import deepcopy
import re
import threading
import time
from urllib.parse import urlencode

from .clients import Problem
from .tracker import RESOLUTIONS, seed_count


PAGE_SIZE = 20
RESOLUTION_PAGES = 5
RESULT_TTL = 15 * 60
MEDIA_LIMIT = 200
VERSION_LIMIT = 1000


def _filters(data):
    page = data.get("page", 1)
    if type(page) is not int or not 1 <= page <= 9999:
        raise Problem("电影页码无效")
    resolution, subtitle = data.get("resolution", ""), data.get("subtitle", "")
    seeded = data.get("seeded", False)
    if resolution not in RESOLUTIONS or subtitle not in ("", "zh") or type(seeded) is not bool:
        raise Problem("请检查电影清晰度、字幕和做种筛选条件")
    params = {"category": "movie"}
    if resolution:
        params["resolution"] = resolution
    if subtitle:
        params["subtitle"] = subtitle
    if seeded:
        params["seeded"] = "true"
    return page, params


def _search_key(mode, value):
    if not isinstance(value, str) or len(value) > 160 or any(ord(c) < 32 for c in value):
        raise Problem("请填写不超过 160 字的片名或编号")
    value = value.strip()
    if mode == "title" and value:
        return "q", value
    if mode == "douban":
        match = re.fullmatch(r"(?:https?://movie\.douban\.com/subject/)?([1-9][0-9]{0,18})/?(?:[?#].*)?", value, re.I)
        if match:
            return "douban_id", match[1]
        raise Problem("请填写豆瓣电影数字编号或详情页地址")
    if mode == "imdb":
        match = re.fullmatch(r"(?:https?://(?:www\.)?imdb\.com/title/)?(tt[0-9]{1,18})/?(?:[?#].*)?", value, re.I)
        if match:
            return "imdb_id", match[1].lower()
        raise Problem("请填写以 tt 开头的 IMDb 编号或详情页地址")
    raise Problem("请填写电影片名或选择查询方式")


def _text(value, limit=256):
    if not isinstance(value, str) or re.search(
            r"://|/downloads/|(?:authorization|cookie|passkey|api[_-]?key|token|secret)\s*[:=]", value, re.I):
        return ""
    # Keep spaces intact for the download-time comparison with torrent detail.
    return value[:limit]


def _labels(values):
    if not isinstance(values, list):
        return []
    result = []
    for value in values[:30]:
        if isinstance(value, dict):
            value = value.get("name_zh") or value.get("name") or value.get("name_en")
        if label := _text(value, 80):
            result.append(label)
    return result


def _count(value):
    return value if type(value) is int and value >= 0 else None


def _folder_name(value, fallback):
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f\x7f]', "_", value or "")
    return " ".join(name.split()).strip(" .")[:60].rstrip(" .") or fallback


def _movie(group):
    media = group.get("media") if isinstance(group, dict) else None
    if not isinstance(media, dict) or media.get("category") != "movie":
        return None
    mid = media.get("media_id")
    title = _text(media.get("title")).strip()
    if not title or not isinstance(mid, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,256}", mid):
        return None
    poster = media.get("poster_url")
    poster = poster.strip() if isinstance(poster, str) and len(poster) <= 2048 else ""
    movie = dict(media_id=mid, title=title, original_title=_text(media.get("original_title")),
                 category="movie", year=_count(media.get("year")),
                 summary=_text(media.get("synopsis") or media.get("synopsis_en"), 2000),
                 directors="、".join(_labels(media.get("directors"))), genres="、".join(_labels(media.get("genres"))),
                 poster_url="/api/movies/poster?" + urlencode({"media_id": mid}) if poster else "",
                 visible_count=_count(group.get("visible_count")), matched_count=_count(group.get("matched_count")))
    for key, pattern in (("douban_id", r"[1-9][0-9]{0,18}"), ("imdb_id", r"tt[0-9]{1,18}")):
        value = str(media.get(key) or "").lower()
        movie[key] = value if re.fullmatch(pattern, value) else ""
    return movie, poster


def _versions(groups, movie, params):
    for group in groups:
        row = group.get("media") if isinstance(group, dict) else None
        if (not isinstance(row, dict) or row.get("media_id") != movie["media_id"]
                or row.get("category") != "movie" or not isinstance(group.get("versions"), list)):
            continue
        for item in group["versions"]:
            if (not isinstance(item, dict) or not _count(item.get("id"))
                    or item.get("media_id", movie["media_id"]) != movie["media_id"]
                    or item.get("release_scope") is not None or item.get("status", "approved") != "approved"
                    or item.get("publication_stage", "published") != "published"):
                continue
            subtitles = _labels(item.get("subtitles"))
            seeds = seed_count(item)
            if ((params.get("seeded") and not seeds)
                    or ("subtitle" in params and params["subtitle"] not in subtitles)
                    or ("resolution" in params and params["resolution"] != item.get("resolution"))):
                continue
            release = {k: _text(item.get(k), 512) for k in
                       ("release_name", "resolution", "source", "video_codec", "hdr", "download_denied_reason")}
            size = str(item.get("size_bytes"))
            revision = _count(item.get("revision"))
            release.update(id=item["id"], media_id=movie["media_id"], revision=revision,
                           subtitles=subtitles, seeders=seeds, published_at=_text(item.get("published_at"), 64) or None,
                           size_bytes=size if re.fullmatch(r"[0-9]{1,24}", size) else None,
                           download_allowed=(item.get("download_allowed") is True and revision is not None
                                             and bool(release["release_name"])))
            year = f" ({movie['year']})" if re.fullmatch(r"\d{4}", str(movie["year"])) else ""
            release["folder"] = _folder_name(movie["title"], "电影") + year
            release["version_folder"] = _folder_name(release["resolution"], "未标注") + "-" + str(item["id"])
            yield release


def _resolution_order(item):
    # COLAPT's version_sort uses pixel count, then bytes, then a stable id.
    resolution = item["resolution"]
    pixels = int(resolution[:-1]) if resolution in RESOLUTIONS[1:] else 0
    return -pixels, -int(item["size_bytes"] or 0), item["id"]


def _remember(cache, key, value, limit):
    cache.pop(key, None)
    cache[key] = (time.monotonic(), value)
    if len(cache) > limit:
        cache.pop(next(iter(cache)))


def _lookup(cache, key):
    entry = cache.get(key)
    if entry and time.monotonic() - entry[0] < RESULT_TTL:
        return entry[1]
    cache.pop(key, None)
    return None


class MovieCatalog:
    def __init__(self):
        self.lock = threading.Lock()
        self.movies = {}
        self.versions_seen = {}

    def clear(self):
        with self.lock:
            self.movies = {}
            self.versions_seen.clear()

    def search(self, site, data):
        page, params = _filters(data)
        key, value = _search_key(data.get("mode", "title"), data.get("query"))
        params.update({"view": "media", key: value})
        year = data.get("year", "")
        if year != "":
            if type(year) not in (str, int) or not re.fullmatch(r"[1-9][0-9]{3}", str(year)):
                raise Problem("请填写四位电影年份")
            params["year"] = int(year)
        with self.lock:
            cache = self.movies
        result = site.page(params, page, size=PAGE_SIZE)
        found = {}
        for group in result["items"]:
            entry = _movie(group)
            if not entry:
                continue
            movie, poster = entry
            if ((key != "q" and movie[key] != value)
                    or ("year" in params and movie["year"] != params["year"])):
                continue
            found[movie["media_id"]] = movie, poster
        with self.lock:
            if self.movies is not cache:
                raise Problem("站点设置已变化，请重新搜索电影")
            for mid, entry in found.items():
                _remember(self.movies, mid, entry, MEDIA_LIMIT)
        return {"items": [m.copy() for m, _ in found.values()], "page": page, "pages": result["total_pages"]}

    def poster_url(self, media_id):
        with self.lock:
            entry = _lookup(self.movies, media_id) if isinstance(media_id, str) else None
            return entry[1] if entry else ""

    def _get(self, mid):
        entry = _lookup(self.movies, mid) if isinstance(mid, str) else None
        if not entry:
            raise Problem("电影搜索结果已过期，请重新搜索")
        return entry[0]

    def versions(self, site, data):
        page, params = _filters(data)
        mid, sort = data.get("media_id"), data.get("sort", "seeders")
        if sort not in ("seeders", "size", "latest", "resolution"):
            raise Problem("电影版本排序方式无效")
        with self.lock:
            movie = self._get(mid)
        # listMedia rejects media_id. Narrow the query first, then require
        # the exact selected media_id in every group, even for external IDs.
        site_sort = sort
        if sort == "resolution":
            site_sort = "size" if "resolution" in params else "latest"
        params.update(view="torrents", direction="desc", official_first="false", sort=site_sort)
        if movie["douban_id"]:
            params["douban_id"] = movie["douban_id"]
        elif movie["imdb_id"]:
            params["imdb_id"] = movie["imdb_id"]
        else:
            params["q"] = movie["title"]
            if movie["year"]:
                params["year"] = movie["year"]

        # In torrents view there is only one release per group, so the site's
        # version_sort cannot implement a cross-page resolution sort.
        by_resolution = sort == "resolution" and not params.get("resolution")
        result = site.page(params, page, size=PAGE_SIZE)
        pages = result["total_pages"]
        message = ""
        if by_resolution and pages > RESOLUTION_PAGES:
            message = "结果较多，按最新发布分页，每页内按清晰度排序。可筛选具体清晰度。"
        releases = {v["id"]: v for v in _versions(result["items"], movie, params)}
        if by_resolution and page <= pages <= RESOLUTION_PAGES:
            for n in range(1, pages + 1):
                if n == page:
                    continue
                more = site.page(params, n, size=PAGE_SIZE)
                releases.update((v["id"], v) for v in _versions(more["items"], movie, params))
        items = list(releases.values())
        if by_resolution:
            items.sort(key=_resolution_order)
            if pages <= RESOLUTION_PAGES:
                pages = (len(items) + PAGE_SIZE - 1) // PAGE_SIZE
                items = items[(page - 1) * PAGE_SIZE:page * PAGE_SIZE]
        if not items and pages > page:
            message = "本页没有属于这部电影的匹配版本，可以查看下一页。" + message
        with self.lock:
            if self._get(mid) is not movie:
                raise Problem("电影搜索结果已变化，请重新查看版本")
            for version in items:
                _remember(self.versions_seen, (mid, version["id"]), version, VERSION_LIMIT)
        return {"items": deepcopy(items), "page": page, "pages": pages, "message": message}

    def selection(self, media_id, torrent_id):
        with self.lock:
            movie = self._get(media_id)
            if type(torrent_id) is not int:
                raise Problem("电影版本编号无效")
            version = _lookup(self.versions_seen, (media_id, torrent_id))
            if not version:
                raise Problem("电影版本未查询或已过期，请重新查看版本")
            if not version["download_allowed"]:
                raise Problem("该电影版本当前不可下载，请重新查看版本")
            return movie.copy(), deepcopy(version)
