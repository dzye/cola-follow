"""Receiver-side, fixed read-only requests. Only policy evidence leaves the receiver."""

import html
import http.client
import re

HOSTS = {"btschool": "pt.btschool.club", "carpt": "carpt.net", "c411": "c411.org"}


def parse(key, page):
    full = html.unescape(page)
    if key == "c411":
        disabled = (
            "SYSTÈME H&R DÉSACTIVÉ" in full
            and "actuellement désactivé" in full
            and "seedtime obligatoire" in full
            and not re.search(
                r"SYSTÈME H&R (?:RÉ)?ACTIVÉ|actuellement (?:ré)?activé", full, re.I
            )
        )
        return {"hr": 0 if disabled else None}
    headers = re.findall(
        r"""<h1\b[^>]*\bid=["']top["'][^>]*>(.*?)</h1>""", page, re.I | re.S
    )
    text = " ".join(html.unescape(re.sub("<[^>]+>", " ", page)).split())
    hashes = re.findall(
        r"Hash码\s*[:：]\s*([a-f0-9]{40}(?:[a-fA-F0-9]{24})?)\b", text, re.I
    )
    if len(headers) != 1 or len(hashes) != 1 or "logout.php" not in page:
        raise ValueError("unverified")
    head = headers[0]
    seeds = re.search(r"(\d{1,8})\s*个做种者", text)
    free = bool(
        re.search(r"""<font\s+class=["']free["']\s*>\s*免费\s*</font>""", head, re.I)
    )
    # Both sites impose seeding obligations by default. Missing icons and
    # uploader-supplied text in the title cannot establish an exemption.
    exempt = re.search(
        r"""<img\s+(?=[^>]*\s?class=["']hr[-_]exempt["'])(?=[^>]*\balt=["'](?:免H&(?:amp;)?R|H&(?:amp;)?R exempt)["'])[^>]*>""",
        head,
        re.I,
    )
    remaining = head.replace(exempt[0], "", 1) if exempt else head
    marked = re.search(
        r"""class=["'](?:hitandrun|hr)["']|H&(?:amp;)?R""", remaining, re.I
    )
    return dict(
        hash=hashes[0].lower(),
        seeds=int(seeds[1]) if seeds else None,
        free=free,
        hr=1 if marked else 0 if exempt else None,
    )


def read(key, ids, cookie):
    path = "/wiki/ratio-seedtime" if key == "c411" else f"/details.php?id={ids[0]}"
    conn = http.client.HTTPSConnection(HOSTS[key], timeout=12)
    try:
        conn.request(
            "GET",
            path,
            headers={
                "User-Agent": "Cola/0.3 NAS attendance",
                "Cookie": cookie,
                "Accept-Encoding": "identity",
            },
        )
        response = conn.getresponse()
        data = response.read(3500001)
        if response.status != 200 or len(data) > 3500000:
            raise ValueError("detail")
        return parse(key, data.decode("utf-8"))
    finally:
        conn.close()
