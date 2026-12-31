"""Explicit opt-in smoke test. Never fetch details, feeds, torrent files or the downloader."""

import argparse
import asyncio
import json
import os
import secrets
import stat
import sys
import tempfile
from pathlib import Path
from urllib import parse, request

from test_foundation import Foundation, service

from cola2.connectors import Hub
from cola2.legacy.source_clients import Catalogs
from cola2.legacy.source_registry import Registry

# These public film/TV groups have list-only clients. Never include private feeds.
SCOPE = {
    "bao": ("tv", "庆余年", "/api/v1/torrents"),
    "nova": ("tv", "庆余年", "/api/v1/torrents"),
    "lemon": ("tv", "庆余年", "/api/v1/torrents"),
    "dc": ("movie", "Interstellar", "/api/v1/torrents"),
    "retro": ("anime", "Dragon Ball", "/torznab.php"),
}


def bindings(keys):
    file = Path.home() / ".config/ptflow/sites.private.json"
    with os.fdopen(os.open(file, os.O_RDONLY | os.O_NOFOLLOW), "rb") as f:
        st = os.fstat(f.fileno())
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_uid != os.getuid()
            or st.st_mode & 0o077
            or st.st_size > 2000000
        ):
            raise ValueError("unsafe file")
        bundle = json.load(f)
    if bundle["schema"] != 1:
        raise ValueError("schema")
    registry = Registry()
    sites = {}
    for k in keys:
        _, host, auth = registry.sites[k]
        (row,) = [
            s for s in bundle["sites"] if s["domain"] == host and s["auth"] == auth
        ]
        token = row["credential"]
        if not token or not token.isascii() or not token.isprintable():
            raise ValueError("credential")
        sites[k] = dict(domain=host, adapter=registry.adapter(k), token=token)
    return sites


async def main(keys):
    hub = Hub(sites=bindings(keys))
    result = {}
    original = request.OpenerDirector.open
    search = Catalogs.search

    def guard(opener, req, *args, **kwargs):
        url = parse.urlsplit(req.full_url)
        host = (
            "www.retrotoon.world" if active == "retro" else hub.sites[active]["domain"]
        )
        if (
            req.get_method() != "GET"
            or req.data is not None
            or url.scheme != "https"
            or url.netloc != host
            or url.path != SCOPE[active][2]
            or stats["requests"]
            or (active == "retro" and parse.parse_qs(url.query).get("t") != ["search"])
        ):
            raise RuntimeError("unexpected request")
        stats["requests"] += 1
        try:
            response = original(opener, req, *args, **kwargs)
        except Exception as exc:
            stats["http"] = getattr(exc, "code", None)
            stats["transport"] = type(getattr(exc, "reason", exc)).__name__
            raise
        stats["http"] = response.status
        return response

    def counted(client, *args, **kwargs):
        rows, more = search(client, *args, **kwargs)
        stats["parsed"] = len(rows)
        return rows, more

    request.OpenerDirector.open = guard
    Catalogs.search = counted
    who = Foundation()
    with tempfile.TemporaryDirectory() as folder:
        who.root = Path(folder)
        who.pw = secrets.token_urlsafe(24)
        async with service(who.root, hub=hub) as c:
            await who.admin(c)
            for active in keys:
                kind, q, _ = SCOPE[active]
                stats = result[active] = {"requests": 0}
                site = hub.sites[active]
                r = await c.post(
                    "admin/sites",
                    json=dict(
                        id=active,
                        label=active,
                        adapter=site["adapter"],
                        domain=site["domain"],
                        kind=kind,
                        priority=10,
                        enabled=True,
                    ),
                )
                r.raise_for_status()
                r = await c.post(
                    "searches",
                    json=dict(
                        query=q, kind=kind, sites=[active], revisions={active: 1}
                    ),
                )
                r.raise_for_status()
                body = r.json()
                if site["token"] in r.text or "://" in r.text:
                    raise RuntimeError("unexpected public fields")
                stats.update(
                    visible=len(body["items"]),
                    ok="error" not in body["sources"][0] and stats["requests"] == 1,
                )
                print(json.dumps({active: stats}), flush=True)
            if (await c.get("me/records")).json()["total"] or (
                await c.get("me/subscriptions")
            ).json()["total"]:
                raise RuntimeError("side effect")
    return all(x["ok"] for x in result.values())


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--query", choices=list(SCOPE), nargs="+", required=True)
    args = parser.parse_args()
    try:
        ok = asyncio.run(main(list(dict.fromkeys(args.query))))
    except Exception as exc:
        print("stopped:", type(exc).__name__)
        sys.exit(2)
    sys.exit(0 if ok else 1)
