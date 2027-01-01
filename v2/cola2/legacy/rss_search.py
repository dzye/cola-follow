"""NexusPHP RSS and Torznab feeds. Never persist a feed URL."""

import re
from urllib.parse import parse_qs, urlencode, urlsplit

from .clients import Problem

# Only these fixed identities may send a search passkey in an RSS URL.
SOURCES = {
    "btschool": (
        "BTSCHOOL",
        "pt.btschool.club",
        "nexusphp",
        {"tv": 406, "anime": 407, "movie": 405, "music": 409},
    ),
    "carpt": (
        "CarPT",
        "carpt.net",
        "nexusphp",
        {"tv": 402, "anime": 403, "movie": 401, "music": 406},
    ),
    "c411": (
        "C411",
        "c411.org",
        "torznab",
        {"tv": 5000, "anime": 5070, "movie": 2000, "music": 3010},
    ),
}


def categories(site):
    source = SOURCES.get(site["id"])
    if source and site["adapter"] == source[2] and site.get("domain") == source[1]:
        return source[3]
    return {}


def follow_feed(site):
    return bool(categories(site)) or (
        site["id"] == "retro"
        and site["adapter"] == "torznab"
        and site.get("domain") == "retrotoon.world"
    )


def checked_link(site, rid, token, url):
    if not url or not token or not follow_feed(site):
        return False
    key = site["id"]
    host = "www.retrotoon.world" if key == "retro" else site["domain"]
    try:
        parts = urlsplit(url)
        args = parse_qs(parts.query, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        return False
    if parts.scheme != "https" or parts.netloc != host or parts.fragment:
        return False
    if key == "c411":
        return parts.path == "/api" and args == {
            "t": ["get"],
            "id": [rid],
            "apikey": [token],
        }
    if parts.path != "/download.php" or not re.fullmatch("[1-9][0-9]{0,14}", rid):
        return False
    if key == "carpt":
        return (
            set(args) == {"downhash"}
            and len(args["downhash"]) == 1
            and bool(re.fullmatch(r"[a-zA-Z0-9_.-]{130}", args["downhash"][0]))
        )
    if key == "retro":
        return (
            set(args) == {"id", "torrent_pass"}
            and args["id"] == [rid]
            and len(args["torrent_pass"]) == 1
            and bool(re.fullmatch("[a-zA-Z0-9]{16,128}", args["torrent_pass"][0]))
        )
    return args == {"id": [rid], "passkey": [token]}


def torznab_flags(item, retro=False):
    values = {}
    for a in item.findall("{*}attr"):
        values.setdefault((a.get("name") or "").lower(), []).append(a.get("value"))
    if "5070" not in values.get("category", []):
        return None
    if any(
        values.get(name, ["0"]) not in (["0"], ["false"], ["0.0"])
        for name in (
            "hr",
            "hitandrun",
            "hit_and_run",
            "minimumratio",
            "minimumseedtime",
        )
    ):
        return 1
    if any(
        len(values.get(k, [])) > 1
        for k in ("infohash", "downloadvolumefactor", "tmdbid")
    ):
        return None
    if retro and values.get("hrexempt") != ["1"]:
        return None
    return 0


def valid_key(value):
    return bool(re.fullmatch(r"[a-zA-Z0-9]{32}", value))


def search(client, site, token, query, kind, page):
    from .source_clients import Candidate, clean, seed_count, xml_channel

    category = categories(site).get(kind)
    if not category or not query.strip():
        raise Problem("RSS 搜索需要指定分类和关键词")
    if site["adapter"] == "torznab":
        return c411(client, token, query, kind, category, page)
    if not valid_key(token):
        raise Problem("请填写本站 RSS 链接中的 32 位 Passkey", "site_auth")
    if page != 1:
        return [], False
    host = site["domain"]
    params = {
        "rows": 50,
        f"cat{category}": 1,
        "icat": 1,
        "ismalldescr": 1,
        "isize": 1,
        "search": query,
        "search_mode": 0,
        "linktype": "dl",
        "passkey": token,
    }
    url = "https://" + host + "/torrentrss.php?" + urlencode(params)
    raw = client.get(
        site["id"], url, {"Accept": "application/rss+xml, application/xml, text/xml"}
    )
    if b"passkey" in raw[:200].lower() and not raw.lstrip().startswith(b"<"):
        raise Problem("RSS 授权失败，请核对本站 Passkey", "site_auth")
    channel = xml_channel(raw)
    rows = []
    seen = set()
    items = channel.findall("item")
    for item in items[:50]:
        cat = item.find("category")
        if cat is None:
            continue
        source = urlsplit(cat.get("domain", ""))
        detail = urlsplit((item.findtext("link") or "").strip())
        if (source.scheme, source.netloc, source.path) != (
            "https",
            host,
            "/torrents.php",
        ) or parse_qs(source.query).get("cat") != [str(category)]:
            continue
        if (detail.scheme, detail.netloc, detail.path) != (
            "https",
            host,
            "/details.php",
        ):
            continue
        ids = parse_qs(detail.query).get("id", [])
        if (
            len(ids) != 1
            or not re.fullmatch("[1-9][0-9]{0,17}", ids[0])
            or ids[0] in seen
        ):
            continue
        # Keep only a validated download link in memory for the current lookup.
        enclosure = item.find("enclosure")
        length = enclosure.get("length", "") if enclosure is not None else ""
        title = (item.findtext("title") or "").strip()
        title = title.removeprefix(f"[{cat.text}]").strip()
        title = re.sub(r"\[[\d., ]+[KMGT]i?B\]$", "", title, flags=re.I)
        title = clean(title)
        if not title or token in title:
            continue
        guid = (item.findtext("guid") or "").strip().lower()
        link = enclosure.get("url", "") if enclosure is not None else ""
        valid = re.fullmatch("[a-f0-9]{40}(?:[a-fA-F0-9]{24})?", guid) and checked_link(
            site, ids[0], token, link
        )
        # The first bracket is the structured short title from ismalldescr.
        # Do not match arbitrary mentions in the rest of the description.
        short = re.match(r"[^\[]+\[([^\[\]|]{2,80}?\s+第\s*\d{1,4}\s*集)", title)
        seen.add(ids[0])
        # Only structured counts, never peer totals or numbers in free text.
        attrs = {
            node.get("name"): node.get("value") for node in item.findall("{*}attr")
        }
        for field in ("seeders", "seeds"):
            value = item.findtext("{*}" + field)
            if value is not None:
                attrs[field] = value
        rows.append(
            Candidate(
                ids[0],
                title,
                seed_count(attrs),
                kind=kind,
                extra=short[1] if valid and short else "",
                digest=guid if valid else "",
                link=link if valid else "",
                size=int(length) if re.fullmatch("[0-9]{1,18}", length) else 0,
            )
        )
    if items and not rows:
        raise Problem("RSS 返回的分类或详情链接与本站不匹配")
    return rows, False


def c411(client, token, query, kind, category, page):
    from .source_clients import Candidate, clean, seed_count, xml_channel

    params = dict(
        apikey=token,
        t="search",
        cat=category,
        q=query,
        limit=50,
        offset=(page - 1) * 50,
    )
    raw = client.get("c411", "https://c411.org/api?" + urlencode(params), {})
    channel = xml_channel(raw)
    rows = []
    items = channel.findall("item")
    for item in items[:50]:
        attrs = {
            node.get("name"): node.get("value") for node in item.findall("{*}attr")
        }
        cats = {
            node.get("value")
            for node in item.findall("{*}attr")
            if node.get("name") == "category"
        }
        if cats and str(category) not in cats or kind == "tv" and "5070" in cats:
            continue
        title = clean(item.findtext("title"))
        if not title or token in title:
            continue
        rid = ""
        for field in ("comments", "guid", "link"):
            value = (item.findtext(field) or "").strip()
            parts = urlsplit(value)
            if parts.netloc and (parts.scheme, parts.netloc) != ("https", "c411.org"):
                continue
            match = re.fullmatch(
                r"(?:/torrents?/)?([a-fA-F0-9]{40}(?:[a-fA-F0-9]{24})?|[1-9][0-9]{0,17})(?:[-/].*)?",
                parts.path,
            )
            if match:
                rid = match[1]
                break
        if not rid:
            continue
        size = item.findtext("size") or attrs.get("size") or ""
        enclosure = item.find("enclosure")
        link = enclosure.get("url", "") if enclosure is not None else ""
        digest = (attrs.get("infohash") or "").lower()
        valid = (
            re.fullmatch("[a-f0-9]{40}(?:[a-fA-F0-9]{24})?", digest)
            and rid.lower() == digest
            and (kind != "anime" or torznab_flags(item) == 0)
        )
        rows.append(
            Candidate(
                rid,
                title,
                seed_count(attrs),
                kind=kind,
                digest=digest if valid else "",
                media_id=attrs.get("tmdbid") or "",
                link=link if valid else "",
                size=int(size) if re.fullmatch("[0-9]{1,18}", size) else 0,
                free=attrs.get("downloadvolumefactor") in ("0", "0.0"),
            )
        )
    if items and not rows:
        raise Problem("C411 返回的分类或资源编号无法识别")
    return rows, len(items) == 50
