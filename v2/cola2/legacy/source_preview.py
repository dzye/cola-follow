# Ported from app/ at 7d1cb94. No V1 storage or schedulers.
import re
import unicodedata

from .clients import Problem
from .episodes import episode_range

UNKNOWN_RESOLUTION = "__unlabeled__"
PAGE_LIMIT = 3
SEASON = re.compile(
    r"(?<![a-z0-9])s(\d{1,3})(?=e\d|[^a-z0-9]|$)|第\s*(\d{1,3})\s*季", re.I
)
RANGE = re.compile(
    r"(?<![a-z])ep?(\d{1,4})(?:\s*[-~–至]\s*(?:s\d{1,3})?e?p?(\d{1,4}))?(?!\d)", re.I
)
CHINESE = re.compile(r"第\s*(\d{1,4})(?:\s*[-~–至]\s*(\d{1,4}))?\s*集")


def declared(row, season):
    if row.scope is not None:
        return row.scope
    seasons = {int(a or b) for a, b in SEASON.findall(row.title + " " + row.extra)}
    if seasons != {season}:
        return set()
    ranges = RANGE.findall(row.title) or CHINESE.findall(row.title + " " + row.extra)
    if not ranges:
        ranges = [
            ("1", n)
            for n in re.findall(r"全\s*(\d{1,4})\s*集", row.title + " " + row.extra)
        ]
    if len(ranges) != 1:
        return set()
    start, end = ranges[0]
    if end and int(end) - int(start) > 1000:
        return set()
    return episode_range(start + ("-" + end if end else ""))


def normalized(value):
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", value).casefold())


def quality(row):
    found = re.search(
        r"(?<!\d)(2160p|1080[pi]|720p|576[pi]|480[pi]|4k)\b",
        row.quality + " " + row.title,
        re.I,
    )
    return found[1].lower().replace("4k", "2160p") if found else ""


def text(data, key):
    value = data.get(key, "")
    if not isinstance(value, str) or len(value) > 160 or not value.isprintable():
        raise Problem("请检查搜索条件")
    return value.strip()


def valid_release(row, *, rss_site=None):
    if rss_site == "c411" and re.fullmatch(
        r"[a-fA-F0-9]{40}(?:[a-fA-F0-9]{24})?", row.rid
    ):
        return bool(row.title)
    return bool(
        row.title
        and re.fullmatch(r"[1-9][0-9]{0,18}", row.rid)
        and int(row.rid) < 2**63
    )


def catalog_page(value):
    if type(value) is not int or not 1 <= value <= 9999:
        raise Problem("搜索页码无效")
    return value


def evaluate(row, kind, query, year, qualities, free, *, rss_site=None, manual=False):
    if not valid_release(row, rss_site=rss_site):
        return "缺少有效编号或标题"
    if not any(query in normalized(value) for value in (row.title, row.extra)):
        return "关键词未命中"
    if row.kind and row.kind != kind:
        return "类型不同"
    if not row.kind and kind == "movie" and SEASON.search(row.title):
        return "电影搜索跳过含季号的资源"
    years = (
        [row.year]
        if row.year
        else re.findall(r"(?<!\d)(?:19|20)\d{2}(?!\d)", row.title)
    )
    if year and year not in years:
        return "年份不同或未知"
    if not row.allowed:
        return "受限或未发布"
    if not manual and not row.seeds and not (rss_site and row.seeds is None):
        return "无做种或做种未知"
    if qualities and (quality(row) or UNKNOWN_RESOLUTION) not in qualities:
        return "画质不同或未知"
    if free and row.free is not True:
        return "非免费或计费未知"
    if re.search(r"\b(sample|trailer)\b|预告片|样片|\.rar\b", row.title, re.I):
        return "样片或分卷"
    return ""
