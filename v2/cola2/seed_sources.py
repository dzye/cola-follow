"""GET-only account readers. No redirects, page scripts, cookie persistence or announce."""

import http.client
import json
import re
from html import unescape
from urllib.parse import parse_qs, quote, urlsplit

HOSTS = {
    "cola": "www.colapt.com",
    "dc": "digitalcore.club",
    "bao": "ptsbao.club",
    "nova": "pt.novahd.top",
    "lemon": "lemonhd.net",
    "luna": "www.lunacd.cc",
    "retro": "retrotoon.world",
    "bp": "bitporn.eu",
}


def fetch(site, cookie, path):
    if not cookie or not re.fullmatch(r"[ -~]+", cookie):
        raise ValueError("session")
    c = http.client.HTTPSConnection(HOSTS[site], timeout=12)
    try:
        c.request(
            "GET",
            path,
            headers={
                "Cookie": cookie,
                "User-Agent": "Cola/0.3 NAS attendance",
                "Accept-Encoding": "identity",
            },
        )
        r = c.getresponse()
        if r.status != 200:
            raise ValueError("account")
        data = r.read(4_000_001)
        if len(data) > 4_000_000:
            raise ValueError("limit")
        return data.decode()
    finally:
        c.close()


def seconds(n):
    if type(n) is not int or n < 0:
        raise ValueError("duration")
    return n


def nexus(text, ids):
    rows = re.findall(r"<tr\b[^>]*>(.*?)</tr>", text, re.I | re.S)
    result = {}
    for pos, row in enumerate(rows):
        cells = [
            re.sub(r"\s+", "", unescape(re.sub("<[^>]+>", "", x)))
            for x in re.findall(r"<t[dh]\b[^>]*>(.*?)</t[dh]>", row, re.I | re.S)
        ]
        if not pos:
            col = next(
                i
                for i, x in enumerate(cells)
                if x in ("做种时间", "做種時間", "SeedTime", "SeedingTime", "Se.Time")
            )
            continue
        links = re.findall(r"""href=["']([^"']*details\.php\?[^"']+)""", row, re.I)
        for link in links:
            u = urlsplit(unescape(link))
            if u.path.split("/")[-1] != "details.php":
                continue
            rid = int(parse_qs(u.query).get("id", ["0"])[0])
            if rid not in ids:
                continue
            m = re.fullmatch(
                r"(?:(\d+)(?:天|days?|d))?(\d+):([0-5]\d):([0-5]\d)", cells[col], re.I
            )
            if not m:
                continue
            days, h, minute, sec = map(int, m.groups("0"))
            if rid in result:
                raise ValueError("duplicate")
            result[rid] = dict(
                seconds=((days * 24 + h) * 60 + minute) * 60 + sec, completed=True
            )
            break
    if not rows:
        raise ValueError("login")
    return result


def read_site(site, cookie, ids):
    def get(path):
        return fetch(site, cookie, path)

    result = {}
    if site == "retro":
        return retro_pending(get("/myhr.php"), ids)
    if site == "bp":
        return bp_history(get, ids)
    if site in ("bao", "nova", "lemon", "luna"):
        m = re.search(r"userdetails\.php\?id=(\d+)", get("/usercp.php"))
        if not m:
            raise ValueError("login")
        return nexus(
            get("/getusertorrentlistajax.php?userid=" + m[1] + "&type=completed"), ids
        )
    if site == "dc":
        uid = int(json.loads(get("/api/v1/status?timeSinceLastCheck=0"))["user"]["id"])
        for page in range(10):
            rows = json.loads(
                get(f"/api/v1/users/{uid}/myseeds?index={page * 50}&limit=50")
            )
            for row in rows:
                rid = int(row["torrent"]["id"])
                if rid in ids:
                    if rid in result:
                        raise ValueError("duplicate")
                    result[rid] = dict(
                        seconds=seconds(row["seedtime"]),
                        remaining=seconds(row["seedtime_left"]),
                        rule="remaining",
                        hr={"no": False, "yes": True}.get(row["hnr"]),
                    )
            if len(rows) < 50 or result.keys() >= ids:
                break
    elif site == "cola":
        for page in range(1, 11):
            data = json.loads(get(f"/api/v1/me/activity?page={page}&page_size=25"))
            for row in data["items"]:
                rid = int(row["torrent_id"])
                if rid in ids:
                    if rid in result:
                        raise ValueError("duplicate")
                    result[rid] = dict(
                        seconds=seconds(row["seed_seconds"]),
                        seeding={"seeding": True, "downloading": False}.get(
                            row.get("state")
                        ),
                        rule="partial" if row["state"] == "downloading" else "unknown",
                        hr=True if row.get("hr") else None,
                    )
            if page >= data["total_pages"] or result.keys() >= ids:
                break
    else:
        raise ValueError("unsupported")
    return result


def retro_pending(text, ids):
    # The homepage promotion also links to a torrent. Only inspect the pending section.
    section = re.split(
        r"Pending\s+Hit\s*&\s*Runs", unescape(text), maxsplit=1, flags=re.I
    )
    if len(section) != 2:
        raise ValueError("missing pending list")
    body = section[1]
    if re.search(r"You have no pending Hit\s*&\s*Runs", body, re.I):
        return {}
    result = {}
    seen = set()
    for row in re.findall(r"<tr\b[^>]*>(.*?)</tr>", body, re.I | re.S):
        links = set(
            re.findall(r"""href=["']/?details\.php\?id=(\d+)(?=[&"'])""", row, re.I)
        )
        if not links:
            continue
        if len(links) != 1:
            raise ValueError("ambiguous")
        rid = int(links.pop())
        if rid in seen:
            raise ValueError("duplicate")
        seen.add(rid)
        if rid not in ids:
            continue
        item = dict(hr=True)
        label = " ".join(re.sub(r"<[^>]*>", " ", row).split())
        for field, pattern in (
            ("seconds", "seeded|seed time"),
            ("remaining", "remaining|time left"),
        ):
            m = re.search(
                rf"\b(?:{pattern})\s*:?\s*(\d+)\s*h(?:ours?)?\s+(\d+)\s*m(?:inutes?)?\b",
                label,
                re.I,
            )
            if m and int(m[2]) < 60:
                item[field] = 3600 * int(m[1]) + 60 * int(m[2])
        if "remaining" in item:
            item["rule"] = "remaining"
        result[rid] = item
    if not seen:
        raise ValueError("unrecognized pending list")
    return result


def bp_history(get, ids):
    name = json.loads(get("/api/me"))["username"]
    if (
        not isinstance(name, str)
        or not name
        or name in (".", "..")
        or any(x in name for x in "/\\")
    ):
        raise ValueError("account")
    base = "/api/profile/" + quote(name, safe="") + "/"
    result = {}
    for history in (True, False):
        seen = set()
        for page in range(1, 11):
            suffix = (
                f"torrents?scope=history&page={page}"
                if history
                else f"hnr?page={page}&sort=remaining&dir=asc"
            )
            data = json.loads(get(base + suffix))
            rows = data["items"]
            if type(rows) is not list or data["page"] != page:
                raise ValueError("page")
            for row in rows:
                rid = int(row["torrent_id"])
                if rid in seen:
                    raise ValueError("duplicate")
                seen.add(rid)
                if rid not in ids:
                    continue
                elapsed = seconds(row["seedtime"])
                if history:
                    result[rid] = dict(
                        seconds=elapsed, completed=bool(row.get("completed_at"))
                    )
                else:
                    minimum = seconds(data["settings"]["min_seedtime"])
                    if not minimum:
                        raise ValueError("threshold")
                    result[rid] = dict(
                        seconds=elapsed,
                        hr=True,
                        rule="remaining",
                        remaining=max(0, minimum - elapsed),
                    )
            if seen >= ids or len(seen) >= seconds(data["total"]):
                break
            if not rows or page == 10:
                raise ValueError("incomplete history")
    return result
