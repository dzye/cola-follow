"""Explicit offline CLI. Only 'capture' may contact an explicitly configured qB."""

import argparse
import base64
import getpass
import hashlib
import hmac
import json
import os
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from .common import digest, now
from .db import Database, Unavailable
from .identity import Setup, make_hash, matches
from .legacy.clients import Problem
from .legacy_import import Projection
from .legacy_snapshot import capture, encode, frozen, private, require

VERSION = 3


def authenticate(stored, secret):
    stored = stored.strip()
    require(stored and secret, "缺少旧管理员凭据")
    if stored.startswith("pbkdf2_sha256$"):
        _, rounds, salt, expected = stored.split("$")
        require(100000 <= int(rounds) <= 1000000)
        actual = hashlib.pbkdf2_hmac(
            "sha256",
            secret.encode(),
            base64.urlsafe_b64decode(salt + "=="),
            int(rounds),
        )
        valid = hmac.compare_digest(actual, base64.urlsafe_b64decode(expected + "=="))
    else:
        valid = hmac.compare_digest(stored.encode(), secret.encode())
    require(valid, "旧管理员验证失败")


def prepare(source, snapshot, bindings, verifier, secret, username):
    stored = private(verifier).decode()
    authenticate(stored, secret)
    p = Projection(
        *frozen(source),
        json.loads(private(snapshot)),
        json.loads(private(bindings)) if bindings else {},
    )
    valid = {
        "series:" + r["media_id"]
        for t in ("subscriptions", "jobs", "manual_episodes")
        for r in p.rows[t]
    }
    valid.update("movie:" + r["media_id"] for r in p.rows["manual_downloads"])
    require(set(p.bindings) <= valid, "存在无法匹配的作品映射")
    p.username = username
    p.preview = digest(
        encode([VERSION, p.source, p.snap, p.bindings, username, digest(stored)])
    )
    return p


def content_digest(db):
    # Exclude login timestamps, audit and sessions. Reopening a rehearsal
    # may change those but must never change even one delivery or protection.
    check = hashlib.sha256()
    for table in (
        "subscriptions",
        "operations",
        "claims",
        "records",
        "seeds",
        "import_baseline",
        "legacy_rows",
        "legacy_tasks",
        "legacy_hashes",
        "legacy_coverage",
    ):
        check.update(table.encode())
        for row in db.execute(f"SELECT * FROM {table} ORDER BY rowid"):
            check.update(encode(tuple(row)).encode())
    return check.hexdigest()


def verify(db, p):
    seal = db.execute(
        "SELECT content_digest FROM legacy_import WHERE version=? AND source=? AND preview=? AND owner=? AND report=?",
        (VERSION, p.source, p.preview, p.owner, encode(p.report)),
    ).fetchone()
    require(seal and content_digest(db) == seal[0], "迁移内容已变更")
    require(
        db.execute("PRAGMA integrity_check").fetchall()[0][0] == "ok"
        and not db.execute("PRAGMA foreign_key_check").fetchone()
    )
    expected = dict(
        subscriptions=len(p.rows["subscriptions"]),
        operations=len(p.groups),
        records=p.report["records"],
        legacy_hashes=len(p.hashes),
        legacy_tasks=len(p.groups),
        seeds=len(p.rows["seed_jobs"]),
        legacy_coverage=len(p.coverage),
        legacy_rows=sum(p.report["rows"].values()),
        claims=sum(
            1
            for keys in p.coverage.values()
            if len(keys) == 1 and p.targets.get(next(iter(keys))) == "matched"
        ),
    )
    for table, n in expected.items():
        require(
            db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == n,
            "迁移数量不符",
        )
    for table, rows in p.rows.items():
        data = db.execute(
            "SELECT evidence FROM legacy_rows WHERE source_table=? ORDER BY rowid",
            (table,),
        )
        require([r[0] for r in data] == [encode(r) for r in rows], "旧记录核对失败")
    require(
        not db.execute(
            "SELECT 1 FROM operations WHERE phase!='legacy' OR state='queued'"
        ).fetchone()
    )
    require(
        not db.execute(
            "SELECT 1 FROM subscriptions WHERE owner!=?", (p.owner,)
        ).fetchone()
    )
    scheduled = {
        r[0] for r in db.execute("SELECT id FROM subscriptions WHERE due IS NOT NULL")
    }
    if scheduled:
        require(
            db.execute("SELECT 1 FROM handover").fetchone()
            and scheduled
            == {
                p.key("subscriptions", int(k))
                for k in p.report["continuity"]["approved"]
            }
        )
    require(
        not db.execute("SELECT 1 FROM records WHERE owner!=?", (p.owner,)).fetchone()
    )


def claim(p, target, confirmation, password):
    require(confirmation == p.preview, "预览已变化，请重新核对")
    form = Setup(code=p.preview, username=p.username, password=password)
    require(
        form.username == p.username
        and target.is_absolute()
        and target.resolve() == target,
        "请使用独立绝对目录",
    )
    if target.exists():
        # No Database.start here: never upgrade, bootstrap or overwrite another volume.
        file = target / "cola2.sqlite3"
        require(
            file.is_file()
            and not file.is_symlink()
            and not any(target.glob("cola2.sqlite3-*")),
            "目标卷非空或仍在使用",
        )
        with closing(
            sqlite3.connect(file.as_uri() + "?immutable=1&mode=ro", uri=True)
        ) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            row = db.execute(
                "SELECT u.password FROM legacy_import i JOIN users u ON u.id=i.owner WHERE i.preview=? AND i.owner=? AND u.username=? AND u.role='admin' AND u.status='active'",
                (p.preview, p.owner, p.username),
            ).fetchone()
            require(row and matches(row[0], password), "已有目标卷与本次认领不一致")
            verify(db, p)
        return "verified"
    started = now()
    # Publish only the closed, verified database. No unclaimed setup code
    # or partly imported database is visible at the target during conversion.
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        stage = Path(tmp) / "volume"
        store = Database(stage)
        try:
            store.start()
            with store.transaction(True) as db:
                db.execute(
                    "INSERT INTO users(id,username,display,role,status,password,created) VALUES(?,?,'','admin','active',?,?)",
                    (p.owner, form.username, make_hash(form.password), started),
                )
                p.write(db)
                db.execute(
                    "INSERT INTO legacy_import VALUES(1,?,?,?,?,?,?,?,?)",
                    (
                        VERSION,
                        p.source,
                        p.preview,
                        p.owner,
                        started,
                        now(),
                        encode(p.report),
                        content_digest(db),
                    ),
                )
                db.execute(
                    "INSERT INTO audit(actor,target,action,at,request_id) VALUES(?,?,'legacy-claim',?,?)",
                    (p.owner, p.owner, now(), p.preview),
                )
                verify(db, p)
            store.setup.unlink()
        finally:
            store.close()
        store.file.chmod(0o600)
        require(not target.exists(), "目标卷已存在")
        stage.rename(target)
    return "imported"


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description="旧库只读迁移演练")
    commands = parser.add_subparsers(dest="command", required=True)
    grab = commands.add_parser("capture")
    grab.add_argument("--config", required=True, type=Path)
    grab.add_argument("--output", required=True, type=Path)
    for action in ("preview", "claim"):
        cmd = commands.add_parser(action)
        for key in ("source", "snapshot", "verifier", "bindings"):
            cmd.add_argument("--" + key, type=Path, required=key != "bindings")
        cmd.add_argument("--username", required=True)
        if action == "claim":
            cmd.add_argument("--target", type=Path, required=True)
            cmd.add_argument("--confirm", required=True)
    args = parser.parse_args()
    try:
        if args.command == "capture":
            raw = encode(capture(json.loads(private(args.config))))
            with args.output.open("x") as out:
                out.write(raw)
            return
        secret = getpass.getpass("旧管理密码 ")
        p = prepare(
            args.source,
            args.snapshot,
            args.bindings,
            args.verifier,
            secret,
            args.username,
        )
        state = "preview"
        if args.command == "claim":
            password = getpass.getpass("新版管理员密码 ")
            require(
                password != secret and password == getpass.getpass("再次输入新版密码 ")
            )
            state = claim(p, args.target, args.confirm, password)
        print(
            json.dumps(dict(state=state, preview=p.preview, report=p.report), indent=2)
        )
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        sqlite3.Error,
        Problem,
        Unavailable,
        EOFError,
    ):
        parser.exit(
            1,
            "无法完成迁移，请核对私有文件、凭据、预览编号、数据库完整性和空目标路径。\n",
        )


if __name__ == "__main__":
    main()
