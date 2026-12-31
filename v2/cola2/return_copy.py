"""Reconstruct a legacy rollback candidate without opening the original for writing."""

import hashlib
import json
import os
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from .common import digest
from .legacy_snapshot import encode, frozen, require


def baseline(db):
    # Preserve row identities and sensitive-to-change fields without duplicating credentials.
    queries = {
        "users": "id,username,role,status,password",
        "subscriptions": "id,owner,work,season,start,policy",
        "watches": "id,owner,spec",
        "sites": "*",
        "destinations": "*",
        "refill": "id,revision,policy",
        "protection": "*",
        "task_policy": "*",
        "media_plans": "*",
        "metadata_links": "*",
        "removals": "*",
        "connector_overrides": "*",
        "records": "*",
        "operations": "*",
        "seeds": "*",
        "cleanup_rules": "*",
        "legacy_rows": "*",
        "legacy_import": "*",
    }
    return {
        table: digest(
            repr(
                [
                    tuple(r)
                    for r in db.execute(f"SELECT {cols} FROM {table} ORDER BY rowid")
                ]
            )
        )
        for table, cols in queries.items()
    }


def restore(db, source, target, state):
    require(target.is_absolute() and target.resolve() == target and not target.exists())
    original, rows = frozen(source)
    expected, report = db.execute("SELECT source,report FROM legacy_import").fetchone()
    require(
        expected == original and baseline(db) == state.get("protected"),
        "源或不可逆业务已变化",
    )
    changes = {}
    with tempfile.TemporaryDirectory(dir=target.parent) as temp:
        candidate = Path(temp) / "cola.sqlite3"
        raw = source.read_bytes()
        require(hashlib.sha256(raw).hexdigest() == expected)
        candidate.touch(mode=0o600)
        candidate.write_bytes(raw)
        with closing(sqlite3.connect(candidate)) as old, old:
            old.execute("PRAGMA trusted_schema=OFF")
            old.execute("PRAGMA journal_mode=DELETE")
            old.execute("PRAGMA foreign_keys=ON")
            require(
                not old.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='trigger'"
                ).fetchone()
            )
            for table, key in (("subscriptions", "id"), ("source_watches", "id")):
                for r in rows[table]:
                    uid = db.execute(
                        "SELECT target FROM legacy_rows WHERE source_table=? AND old_key=?",
                        (table, encode([r[key]])),
                    ).fetchone()[0]
                    require(uid)
                    if table == "subscriptions":
                        status, checked = db.execute(
                            "SELECT status,checked FROM subscriptions WHERE id=?",
                            (uid,),
                        ).fetchone()
                        if r["removed"]:
                            require(status == "removed")
                            continue
                        require(status in ("active", "paused"), "移除订阅须人工核账")
                        new = (int(status == "active"), checked)
                        if new == (r["active"], r["checked"]):
                            continue
                        old.execute(
                            "UPDATE subscriptions SET active=?,checked=? WHERE id=?",
                            (*new, r[key]),
                        )
                    else:
                        enabled, due, queued, checked, revision = db.execute(
                            "SELECT enabled,due,queued,checked,revision FROM watches WHERE id=?",
                            (uid,),
                        ).fetchone()
                        if revision == 1 and not enabled:
                            continue
                        pending = (
                            "手动" if queued == "manual" else "RSS" if queued else ""
                        )
                        old.execute(
                            "UPDATE source_watches SET active=?,next_check=?,pending=?,checked=?,revision=revision+1 WHERE id=?",
                            (enabled, due or 0, pending, checked, r[key]),
                        )
                    changes.setdefault(table, []).append(r[key])
            for r in rows["source_feeds"]:
                record = db.execute(
                    "SELECT seen,checked,due FROM feeds WHERE site=? AND fingerprint=?",
                    (r["site"], r["fingerprint"]),
                ).fetchone()
                if record and record[0] and record[1] > r["checked"]:
                    require(
                        set(json.loads(r["seen"] or "[]")) <= set(json.loads(record[0]))
                        or len(json.loads(record[0])) == 1000
                    )
                    old.execute(
                        "UPDATE source_feeds SET seen=?,checked=?,next_poll=? WHERE site=? AND fingerprint=?",
                        (*record, r["site"], r["fingerprint"]),
                    )
                    changes.setdefault("source_feeds", []).append(r["site"])
            for table, n in json.loads(report).get("receipts", []):
                require(table in ("jobs", "manual_downloads"))
                require(
                    old.execute(
                        f"UPDATE {table} SET state='sent',actual_path=save_path WHERE state='pending' AND id=?",
                        (n,),
                    ).rowcount
                    == 1
                )
                changes.setdefault(table, []).append(n)
            for table, key in json.loads(report).get("settled", []):
                require(table in ("source_pending", "pack_pending"))
                value = next(r["hash"] for r in rows[table] if digest(r["hash"]) == key)
                require(
                    old.execute(
                        f"DELETE FROM {table} WHERE hash=? AND armed=1", (value,)
                    ).rowcount
                    == 1
                )
                changes.setdefault(table, []).append(key)
            require(not old.execute("PRAGMA foreign_key_check").fetchone())
        sha, _ = frozen(candidate)
        os.link(candidate, target)
    return dict(sha256=sha, applied=changes)
