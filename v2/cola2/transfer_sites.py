"""One-way legacy site export. Run with the original application on its own host."""

import json
import sqlite3
from contextlib import closing


def snapshot_sites(source, root, watch_orders=None):
    from app.source_config import SourceSettings

    with closing(
        sqlite3.connect(source.as_uri() + "?mode=ro&immutable=1", uri=True)
    ) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA trusted_schema=OFF")

        class ReadOnly:
            def config(self):
                return json.loads(
                    db.execute(
                        "SELECT value FROM settings WHERE key='connection'"
                    ).fetchone()[0]
                )

            def rows(self, q):
                return [dict(r) for r in db.execute(q)]

        store = ReadOnly()
        store.root = root
        ss = SourceSettings(store)
        plan, secrets = ss.snapshot()
        if (
            watch_orders is not None
            and db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='source_watches'"
            ).fetchone()
        ):
            from app.source_preview import order_for

            for r in db.execute("SELECT id,spec FROM source_watches"):
                v = json.loads(r["spec"])
                kind = v["kind"]
                sid = str(v.get("subscription") or "")
                keys = v.get("order", order_for(plan, kind, sid, ss.registry))
                watch_orders[r["id"]] = (
                    ss.registry.order(kind, keys),
                    "order" not in v
                    and sid not in plan["profiles"]
                    and kind not in plan["profiles"]
                    and keys
                    == [k for k in plan["order"] if k in ss.registry.groups[kind]],
                )
        order = list(dict.fromkeys([*plan["order"], *ss.registry.sites]))
        if secrets.keys() - set(order):
            raise ValueError("unknown source")
        return [
            dict(
                definition=ss.registry.entries[k],
                enabled=k in plan["enabled"],
                secret=secrets.get(k),
            )
            for k in order
        ]


def bind_sites(db, cipher, entries):
    """Never import downloader credentials, session cookies or site write grants."""
    count = feeds = 0
    for entry in entries:
        d = entry["definition"]
        site = d["id"]
        secret = entry["secret"]
        if not secret:
            continue
        value = dict(
            domain=d["domain"], adapter=d["adapter"], token=secret["credential"]
        )
        slots = (
            {"reader": "rss", "bt": "rss_bt"}
            if d["adapter"] == "nexusphp"
            else {"default": "rss"}
        )
        for slot, url in secret["feeds"].items():
            value[slots[slot]] = url
            feeds += 1
        name = "site:" + site
        sealed = cipher.encrypt(json.dumps(dict(name=name, value=value)).encode())
        db.execute("INSERT INTO connector_overrides VALUES(?,1,?)", (name, sealed))
        check = json.loads(
            cipher.decrypt(
                db.execute(
                    "SELECT secret FROM connector_overrides WHERE name=?", (name,)
                ).fetchone()[0]
            )
        )
        if check != dict(name=name, value=value):
            raise ValueError("credential mismatch")
        count += 1
    return dict(credentials=count, feeds=feeds)
