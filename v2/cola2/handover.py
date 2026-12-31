"""Cold cutover. Never start a container, change a legacy volume or call a tracker."""

import argparse
import getpass
import hashlib
import json
import os
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from . import connections, continuity, migrate, reconciliation, return_copy
from .common import digest, now, token
from .db import Database
from .fence import Fence, legacy_exec
from .legacy_snapshot import encode, private, require
from .sites import Definition, validate_site
from .transfer_sites import bind_sites, snapshot_sites
from .watches import validate_rss


def plan(
    root, snapshot, bindings, username, secret, proof=None, baseline=None, resume=None
):
    source = root / "cola.sqlite3"
    supplied = os.environ.get("ADMIN_PASSWORD")
    verifier = root / "admin-password"
    if supplied:
        require(supplied == supplied.strip())
        with tempfile.TemporaryDirectory() as tmp:
            tmpfile = Path(tmp).resolve() / "admin-password"
            tmpfile.touch(mode=0o600)
            tmpfile.write_text(supplied)
            p = migrate.prepare(source, snapshot, bindings, tmpfile, secret, username)
    else:
        p = migrate.prepare(source, snapshot, bindings, verifier, secret, username)
    if proof:
        p = reconciliation.corroborate(p, proof)
    if resume:
        p = continuity.receipts(p)
    p.report["unresolved"] = p.report["review"]
    p.report["review"] = reconciliation.review(p)
    if baseline:
        previous = json.loads(private(baseline))
        p.report["delta"] = reconciliation.delta(previous, reconciliation.ledger(p))
        p.preview = digest(encode([p.preview, previous]))
    watch_orders = {}
    entries = snapshot_sites(source, root, watch_orders)
    require(hashlib.sha256(private(source)).hexdigest() == p.source)
    continuity.plan(p, entries, resume, watch_orders)
    p.preview = digest(encode([p.preview, entries]))
    p.preview = digest(encode([p.preview, p.report]))
    return p, entries


def install(db, store, entries):
    rows = []
    for i, e in enumerate(entries, 1):
        d = e["definition"]
        cats = d["categories"]
        require(all(v == d["kind"] for v in cats.values()))
        row = Definition(
            **{
                k: d[k]
                for k in (
                    "id",
                    "domain",
                    "adapter",
                    "label",
                    "minutes",
                    "seeding",
                    "kind",
                )
            },
            priority=i,
            enabled=e["enabled"],
            extra_categories=",".join(cats),
        ).model_dump()
        validate_site(rows, row)
        rows.append(row)
        db.execute(
            """INSERT INTO sites(id,label,domain,adapter,kind,priority,enabled,members,follow,minutes,seeding,extra_categories)
        VALUES(:id,:label,:domain,:adapter,:kind,:priority,:enabled,0,0,:minutes,:seeding,:extra_categories)""",
            row,
        )
    summary = bind_sites(db, connections.cipher(store, True), entries)
    restored = connections.saved(db, store)
    for row in rows:
        binding = restored.get("site:" + row["id"], {})
        for slot in ("rss", "rss_bt"):
            if binding.get(slot):
                validate_rss(row, binding[slot])
    connections.connectors.Hub(**connections.merged({}, restored))
    return summary


def fingerprint(db):
    h = hashlib.sha256()
    for (table,) in db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
    ):
        if table in {
            "sessions",
            "throttles",
            "audit",
            "previews",
            "search_results",
            "receiver_cache",
            "sqlite_sequence",
        }:
            continue
        h.update(table.encode())
        quoted = table.replace('"', '""')
        for row in db.execute(f'SELECT * FROM "{quoted}" ORDER BY rowid'):
            h.update(repr(tuple(row)).encode())
    return h.hexdigest()


def publish(fence, p, entries, target, confirm, password):
    require(fence.read()["writer"] == "legacy" and p.preview == confirm)
    require(target.is_absolute() and target.resolve() == target and not target.exists())
    require(
        not any(
            p.rows[t] for t in ("source_pending", "pack_pending", "subscription_moves")
        )
    )
    require(
        not any(
            r["state"] == "pending" or r.get("replacing")
            for t in ("jobs", "manual_downloads")
            for r in p.rows[t]
        )
    )
    require(not any(r["state"] in ("pending", "removing") for r in p.rows["seed_jobs"]))
    require(
        not any(
            r.get("pending_tag")
            or (r["requested"] is not None and r["deleted"] is None)
            for r in p.rows["cleanup_files"]
        )
    )
    generation = token()
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        stage = Path(tmp).resolve() / "new"
        migrate.claim(p, stage, confirm, password)
        store = Database(stage)
        try:
            store.start()
            with store.transaction(True) as db:
                migrate.verify(db, p)
                db.execute("DELETE FROM sites WHERE adapter='sample'")
                summary = install(db, store, entries)
                db.execute(
                    "INSERT INTO handover VALUES(1,?,?,?)", (generation, p.owner, now())
                )
                db.execute(
                    "UPDATE subscriptions SET summary='历史已归属 · 需复核来源后再追更'"
                )
                db.execute(
                    "UPDATE legacy_import SET content_digest=?",
                    (migrate.content_digest(db),),
                )
                db.execute(
                    "INSERT INTO audit(actor,target,action,at,request_id) VALUES(?,?,'takeover',?,?)",
                    (p.owner, p.owner, now(), generation),
                )
                migrate.verify(db, p)
                continuity.install(db, store, p)
                db.execute(
                    "UPDATE legacy_import SET content_digest=?",
                    (migrate.content_digest(db),),
                )
                migrate.verify(db, p)
                protected = return_copy.baseline(db)
                baseline = fingerprint(db)
        finally:
            store.close()
        require(not target.exists())
        stage.rename(target)
        fence.write(
            dict(
                writer="v2",
                generation=generation,
                baseline=baseline,
                protected=protected,
                resume=bool(any(p.restore) or p.report.get("receipts")),
            )
        )
        return dict(state="v2", generation=generation, sites=len(entries), **summary)


def rollback(fence, target, generation, ack=None, source=None, candidate=None):
    state = fence.read()
    require(state["writer"] == "v2" and state["generation"] == generation)
    path = target / "cola2.sqlite3"
    require(target.resolve() == target and path.is_file() and not path.is_symlink())
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN")
        require(
            db.execute("SELECT generation FROM handover").fetchone() == (generation,)
        )
        require(db.execute("PRAGMA integrity_check").fetchone() == ("ok",))
        require(bool(source) == bool(candidate))
        current = fingerprint(db)
        if current != state["baseline"]:
            challenge = digest(generation + current)
            if ack != challenge:
                protected = return_copy.baseline(db)
                return dict(
                    state="reconcile",
                    confirmation=challenge,
                    conflicts=[
                        t
                        for t, v in protected.items()
                        if state.get("protected", {}).get(t) != v
                    ],
                )
            require(
                not db.execute(
                    "SELECT 1 FROM operations WHERE phase!='legacy' AND (state IN ('queued','unknown') OR phase NOT IN ('active','detached'))"
                ).fetchone()
            )
        if state.get("resume"):
            require(source and candidate, "已恢复历史业务，须先生成旧版回退副本")
        restored = return_copy.restore(db, source, candidate, state) if source else None
        fence.write(
            dict(
                writer="legacy",
                retired=generation,
                reviewed=current != state["baseline"],
            )
        )
        return dict(state="legacy", retained=True, restored=restored)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument("gate", type=Path)
    cmds = parser.add_subparsers(dest="action", required=True)
    cmds.add_parser("init")
    cmds.add_parser("status")
    cmds.add_parser("legacy").add_argument("command", nargs=argparse.REMAINDER)
    for name in ("preview", "activate"):
        c = cmds.add_parser(name)
        for arg in ("root", "snapshot", "bindings"):
            c.add_argument("--" + arg, type=Path, required=arg != "bindings")
        c.add_argument("--username", required=True)
        c.add_argument("--proof", type=Path)
        c.add_argument("--baseline", type=Path)
        c.add_argument("--resume", type=Path)
        if name == "preview":
            c.add_argument("--export", type=Path)
            c.add_argument("--catalog", type=Path)
        if name == "activate":
            c.add_argument("--target", type=Path, required=True)
            c.add_argument("--confirm", required=True)
    c = cmds.add_parser("rollback")
    c.add_argument("--target", type=Path, required=True)
    c.add_argument("--generation", required=True)
    c.add_argument("--reconciled")
    c.add_argument("--restore-from", type=Path)
    c.add_argument("--restore-to", type=Path)
    a = parser.parse_args()
    if a.action == "legacy":
        legacy_exec(a.gate, a.command)
    with Fence(a.gate) as fence:
        if a.action == "init":
            require(not fence.file.exists())
            fence.write(dict(writer="legacy"))
        if a.action in ("init", "status"):
            return fence.read()
        if a.action == "rollback":
            return rollback(
                fence,
                a.target,
                a.generation,
                a.reconciled,
                a.restore_from,
                a.restore_to,
            )
        require(fence.read()["writer"] == "legacy")
        secret = getpass.getpass("旧管理员密码 ")
        p, entries = plan(
            a.root,
            a.snapshot,
            a.bindings,
            a.username,
            secret,
            a.proof,
            a.baseline,
            a.resume,
        )
        if a.action == "preview":
            for dest, data in (
                (a.export, reconciliation.ledger(p)),
                (a.catalog, reconciliation.works(p.rows)),
            ):
                if dest:
                    require(dest.is_absolute() and dest.resolve() == dest)
                    with dest.open("x") as file:
                        json.dump(data, file, ensure_ascii=False, indent=2)
            return dict(
                preview=p.preview, report=p.report, sites=len(entries), owner=p.username
            )
        password = getpass.getpass("新管理员密码 ")
        require(password != secret and password == getpass.getpass("再次输入新密码 "))
        p, entries = plan(
            a.root,
            a.snapshot,
            a.bindings,
            a.username,
            secret,
            a.proof,
            a.baseline,
            a.resume,
        )
        return publish(fence, p, entries, a.target, a.confirm, password)


if __name__ == "__main__":
    try:
        result = main()
    except Exception:
        raise SystemExit(
            "交接未完成，请核对写入锁、管理员身份、备份、配置及确认版本。"
        ) from None
    print(json.dumps(result, ensure_ascii=False))
    if result.get("state") == "reconcile":
        raise SystemExit(2)
