"""Shared identity map. Web sessions remain inside the paired receiver."""

import json
import re
import time

from . import anime_detail, seed_sources

# site id -> paired receiver id, immutable domain, search protocol
IDENTITIES = {
    "cola": ("colapt", "www.colapt.com", "colapt"),
    "bao": ("ptsbao", "ptsbao.club", "nexusphp"),
    "nova": ("novahd", "pt.novahd.top", "nexusphp"),
    "lemon": ("lemonhd", "lemonhd.net", "nexusphp"),
    "luna": ("lunacd", "www.lunacd.cc", "nexusphp"),
    "dc": ("digitalcore", "digitalcore.club", "digitalcore"),
    "retro": ("retrotoon", "retrotoon.world", "torznab"),
    "bp": ("bitporn", "bitporn.eu", "unit3d"),
}
SEEDS = frozenset(IDENTITIES)


def paired(site):
    identity = IDENTITIES.get(site["id"])
    if identity and identity[1:] == (site["domain"], site["adapter"]):
        return identity[0]
    return None


def binding(sites, site):
    entry = sites.get(site["id"], {})
    if (entry.get("domain"), entry.get("adapter")) == (site["domain"], site["adapter"]):
        return entry
    return {}


def session_cookie(db, cipher, key):
    name = key if key in anime_detail.HOSTS else IDENTITIES[key][0]
    row = db.execute(
        "SELECT sealed FROM sessions JOIN timetable USING(site) WHERE site=? AND enabled=1",
        (name,),
    ).fetchone()
    if not row:
        raise ValueError("unpaired")
    raw = row[0]
    items = json.loads(cipher.decrypt(raw[:12], raw[12:], name.encode()))
    jar = {
        c["name"]: c["value"]
        for c in items
        if c["expires"] == -1 or c["expires"] > time.time()
    }
    if not jar or any(";" in v for v in jar.values()):
        raise ValueError("expired")
    return "; ".join(k + "=" + v for k, v in jar.items())


def verify(key, cookie):
    path = {
        "cola": "/api/v1/me",
        "bp": "/api/me",
        "dc": "/api/v1/status?timeSinceLastCheck=0",
        "retro": "/index.php",
    }.get(key, "/usercp.php")
    raw = seed_sources.fetch(key, cookie, path)
    if key == "cola":
        return bool(json.loads(raw).get("session"))
    if key == "bp":
        return type(json.loads(raw).get("bon")) in (int, float)
    if key == "dc":
        return bool(json.loads(raw).get("user", {}).get("id"))
    if key == "retro":
        return bool(re.search(r"logout\.php", raw, re.I))
    return bool(re.search(r"userdetails\.php\?id=\d+", raw) and "logout" in raw.lower())


def request_session(db, cipher, request):
    if set(request) != {"operation", "key", "ids", "instance"}:
        raise ValueError("fields")
    key = request["key"]
    ids = request["ids"]
    detail = request["operation"] == "anime_detail"
    if (
        type(ids) is not list
        or (key not in (anime_detail.HOSTS if detail else IDENTITIES))
        or (detail and len(ids) != (0 if key == "c411" else 1))
        or len(ids) > 100
        or any(type(i) is not int or not 0 < i < 10**15 for i in ids)
    ):
        raise ValueError("binding")
    if (
        request["instance"]
        != db.execute("SELECT instance FROM center_identity").fetchone()[0]
    ):
        raise ValueError("receiver")
    cookie = session_cookie(db, cipher, key)
    if detail:
        return anime_detail.read(key, ids, cookie)
    if request["operation"] == "verify" and not ids:
        return {"valid": verify(key, cookie)}
    if request["operation"] == "seeds" and ids and key in SEEDS:
        return {"records": seed_sources.read_site(key, cookie, set(ids))}
    raise ValueError("operation")


def session_view(s, data, configured):
    name = paired(s)
    if not name:
        return None
    enabled = data.get("plan", {}).get(name, {}).get("enabled")
    synced = data.get("synced", {}).get(name)
    state = (
        "未连接接收器"
        if not configured
        else "接收器离线"
        if not data
        else "签到计划未启用"
        if not enabled
        else "等待浏览器同步"
        if not synced
        else "已同步"
    )
    return dict(
        state=state,
        synced=synced,
        seed=s["id"] in SEEDS,
        ready=bool(enabled and synced),
    )
