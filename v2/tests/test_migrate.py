"""Use the real legacy DDL in an empty directory. Never open the user's old volume."""

import ast
import json
import secrets
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException
from test_foundation import service

from cola2 import migrate, refill
from cola2.common import now
from cola2.connectors import Hub
from cola2.db import Database
from cola2.delivery import attach
from cola2.legacy_snapshot import capture


class Migration(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.target = self.root / "volume"
        self.source = self.root / "old.sqlite3"
        # Read only the constant DDL. No legacy Store initialisation or production secrets.
        module = ast.parse(
            (Path(__file__).resolve().parents[2] / "app/state.py").read_text()
        )
        schema = next(
            ast.literal_eval(n.value)
            for n in module.body
            if isinstance(n, ast.Assign) and n.targets[0].id == "SCHEMA"
        )
        self.h = "a" * 40
        self.alias = "b" * 64
        self.pw = secrets.token_urlsafe(24)
        with closing(sqlite3.connect(self.source)) as db:
            db.executescript(schema)
            db.executescript("""
            INSERT INTO settings VALUES('connection','DO_NOT_COPY');
            INSERT INTO subscriptions(id,media_id,title,media_json,season,start_ep,resolution,save_path,created,active,removed,start_mode) VALUES
             (1,'a','A','{}',1,NULL,'','/test/a',1,0,1,'legacy'),
             (2,'a','A','{}',1,7,'1080p','/test/a',2,1,0,'from'),
             (3,'b','B','{}',2,NULL,'','/b',3,0,0,'future'),
             (4,'c','C','{}',1,6,'','/c',3,1,0,'latest');
            INSERT INTO manual_episodes VALUES('a',1,9,'1111111111111111111111111111111111111111');
            INSERT INTO observed_packs VALUES('a',1,'2222222222222222222222222222222222222222','[10]');
            INSERT INTO cleanup_rules VALUES(2,15,2,72,1);
            INSERT INTO manual_downloads(id,media_id,title,torrent_id,release_name,hash,save_path,downloader,tag,state,created,updated,size_bytes)
             VALUES(1,'m','M',1,'M','cccccccccccccccccccccccccccccccccccccccc','/test/movie','instance','movie','sent',100,100,200);
            INSERT INTO seed_jobs VALUES(1,'demo','1','dddddddddddddddddddddddddddddddddddddddd','instance','mapping','seed','/test/seed',200,100,100,7,'active');
            """)
            for n in (7, 8):
                db.execute(
                    """INSERT INTO jobs(id,media_id,season,torrent_id,title,release_name,label,hash,save_path,state,created,updated,pack_json)
                 VALUES(?,'a',1,11,'A','A','A',?,'/test/a','sent',100,100,?)""",
                    (
                        n,
                        self.h,
                        json.dumps(dict(index=n - 7, size=100, episode=n, name=str(n))),
                    ),
                )
                db.execute("INSERT INTO episodes VALUES('a',1,?,?)", (n, n))
                db.execute(
                    """INSERT INTO cleanup_files(job_id,subscription_id,included,pinned,extend_until,owner_tag,source_name,registered_hash)
                VALUES(?,2,1,1,123456,'tag',?,?)""",
                    (n, str(n), self.h),
                )
            db.commit()
        self.source.chmod(0o600)
        self.task = dict(
            hash=self.h,
            infohash_v2=self.alias,
            added_on=100,
            save_path="/test/a",
            state="stalledUP",
            progress=1,
            seeding_time=800,
            tags="tag",
            files=[
                dict(index=i, name=str(i + 7), priority=1, size=100, progress=1)
                for i in range(2)
            ],
        )
        self.snap = dict(
            instance="lab",
            observed=now(),
            downloader="instance",
            cleanup="mapping",
            tasks=[
                self.task,
                dict(
                    self.task,
                    hash="c" * 40,
                    infohash_v2="",
                    tags="movie",
                    save_path="/test/movie",
                ),
                dict(
                    self.task,
                    hash="d" * 40,
                    infohash_v2="",
                    tags="seed",
                    save_path="/test/seed",
                ),
            ],
        )
        self.mount = self.root / "media"
        for d in ("a", "movie", "seed"):
            (self.mount / d).mkdir(parents=True)
            for n in ("7", "8", "A - S01E07.mkv"):
                (self.mount / d / n).write_bytes(bytes(100))
        self.file("verifier", "old-pw")
        self.file("bindings", json.dumps({"series:a": "tv:a", "movie:m": "movie:m"}))

    def file(self, name, body):
        f = self.root / name
        f.write_text(body)
        f.chmod(0o600)
        return f

    def collect_files(self):
        from cola2.legacy_files import inspect_files

        for t in self.snap["tasks"]:
            t["evidence"] = inspect_files(
                t, dict(qb_root="/test", media_root=str(self.mount))
            )

    def preview(self, secret="old-pw"):
        self.collect_files()
        return migrate.prepare(
            self.source,
            self.file("qb", json.dumps(self.snap)),
            self.root / "bindings",
            self.root / "verifier",
            secret,
            "Owner",
        )

    def import_once(self):
        p = self.preview()
        self.assertEqual(migrate.claim(p, self.target, p.preview, self.pw), "imported")
        return p

    def test_confirm_retry_and_no_old_secrets(self):
        before = self.source.read_bytes()
        with self.assertRaises(ValueError):
            self.preview("bad")
        old = self.preview()
        self.task["seeding_time"] += 1
        with self.assertRaises(ValueError):
            migrate.claim(self.preview(), self.target, old.preview, self.pw)
        self.assertFalse(self.target.exists())
        p = self.import_once()
        self.assertEqual(p.report["tasks"], {"matched": 2})
        self.assertEqual(p.report["independentSeeds"], {"matched": 1})
        self.assertEqual(
            migrate.claim(self.preview(), self.target, p.preview, self.pw), "verified"
        )
        self.assertEqual(before, self.source.read_bytes())
        self.assertFalse((self.target / "setup-code").exists())
        self.assertNotIn(b"DO_NOT_COPY", (self.target / "cola2.sqlite3").read_bytes())
        self.assertNotIn(b"old-pw", (self.target / "cola2.sqlite3").read_bytes())
        with closing(sqlite3.connect(self.target / "cola2.sqlite3")) as db:
            self.assertEqual(
                db.execute(
                    "select count(*) from records where pinned=1 and extended=123456"
                ).fetchone()[0],
                2,
            )
            self.assertEqual(db.execute("select count(*) from claims").fetchone()[0], 3)
            self.assertEqual(
                db.execute("select count(*) from legacy_coverage").fetchone()[0], 4
            )
            self.assertEqual(
                db.execute(
                    "select count(*) from seeds where state='legacy'"
                ).fetchone()[0],
                1,
            )
            self.assertEqual(db.execute("select count(*) from users").fetchone()[0], 1)
            self.assertEqual(
                db.execute("select count(*) from sessions").fetchone()[0], 0
            )
            self.assertEqual(
                db.execute("select count(*) from import_baseline").fetchone()[0], 3
            )

    def test_replay_rejects_changed_status(self):
        p = self.import_once()
        with closing(sqlite3.connect(self.target / "cola2.sqlite3")) as db:
            db.execute("UPDATE operations SET transfer='paused'")
            db.commit()
        with self.assertRaises(ValueError):
            migrate.claim(p, self.target, p.preview, self.pw)

    def test_fail_closed(self):
        p = self.preview()
        with (
            patch.object(migrate, "verify", side_effect=ValueError),
            self.assertRaises(ValueError),
        ):
            migrate.claim(p, self.target, p.preview, self.pw)
        self.assertFalse(self.target.exists())
        self.target.mkdir()
        with self.assertRaises(ValueError):
            migrate.claim(p, self.target, p.preview, self.pw)
        self.assertFalse(list(self.target.iterdir()))
        self.source.chmod(0o644)
        with self.assertRaises(ValueError):
            self.preview()
        self.source.chmod(0o600)
        self.file("old.sqlite3-wal", "x")
        with self.assertRaises(ValueError):
            self.preview()

    def test_partial_or_untrusted_ownership(self):
        for key, value, reason in (
            ("save_path", "/wrong", "location"),
            ("tags", "not-tag", "ownership"),
            ("state", "missingFiles", "unsettled"),
            ("files", self.task["files"][:1], "selection"),
        ):
            with self.subTest(key=key), patch.dict(self.task, {key: value}):
                self.assertEqual(self.preview().targets[self.h], reason)
        self.snap["tasks"].append(self.task)
        with self.assertRaises(ValueError):
            self.preview()
        self.snap["tasks"] = []
        self.assertEqual(self.preview().report["tasks"], {"missing": 2})

    def test_pending_and_external_are_never_submitted(self):
        with closing(sqlite3.connect(self.source)) as db:
            db.execute("INSERT INTO pack_pending VALUES(?,2,'x','{}','d',1)", (self.h,))
            db.execute("update manual_downloads set state='pending'")
            db.commit()
        self.assertEqual(self.import_once().report["tasks"], {"unsettled": 2})
        with closing(sqlite3.connect(self.target / "cola2.sqlite3")) as db:
            self.assertFalse(db.execute("SELECT 1 FROM claims").fetchone())
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM operations WHERE state='unknown'"
                ).fetchone()[0],
                2,
            )

    def test_shared_no_resubmission(self):
        p = self.import_once()
        store = Database(self.target)
        store.start()
        self.addCleanup(store.close)
        with store.transaction(True) as db:
            db.execute(
                "INSERT INTO users(id,username,display,role,status,created) VALUES('member','Member','','member','pending',1)"
            )
            user = dict(id="member", epoch=1)
            hub = Hub()
            item = dict(
                hash=self.alias.upper(),
                spec=dict(season=1),
                client="other",
                work="tv:a",
                title="A",
                release="A",
                label="Site",
            )
            _, oid, n = attach(
                db, user, item, [7, 8], "subscription", "request1", "payload", hub
            )
            self.assertEqual((oid, n), (None, 0))
            self.assertEqual(
                db.execute("select count(*) from operations").fetchone()[0], 2
            )
            self.assertEqual(
                db.execute(
                    "select count(*) from records where owner=?", (p.owner,)
                ).fetchone()[0],
                3,
            )
            for key in (self.h, self.alias, "d" * 40, "1" * 40):
                self.assertTrue(refill.duplicate(db, hub, key))
            for pick, ep, reason in (
                (dict(item, hash="e" * 40), 7, "LEGACY_REVIEW"),
                (dict(item, work="tv:b"), 7, "LEGACY_HASH"),
                (item, 9, "LEGACY_REVIEW"),
                (dict(item, hash="e" * 40), 10, "REHEARSAL"),
            ):
                with self.assertRaises(HTTPException) as exc:
                    attach(db, user, pick, [ep], "once", "request2", "test", hub)
                self.assertEqual(exc.exception.detail["code"], reason)

    async def test_restart_read_only(self):
        self.import_once()
        for _ in range(2):
            with (
                patch("cola2.api.delivery.recover", side_effect=AssertionError),
                patch("cola2.api.tasks.start", side_effect=AssertionError),
            ):
                async with service(self.target) as c:
                    self.assertEqual((await c.get("me/records")).status_code, 401)
                    r = await c.post(
                        "sessions", json=dict(username="Owner", password=self.pw)
                    )
                    self.assertEqual(r.status_code, 200)
                    subs = (await c.get("me/subscriptions")).json()["items"]
                    self.assertEqual(
                        {r["startMode"] for r in subs}, {"from", "future", "latest"}
                    )
                    self.assertTrue(
                        all(not r["automatic"] and not r["due"] for r in subs)
                    )
                    records = (await c.get("me/records")).json()
                    self.assertEqual(records["total"], 3)
                    self.assertNotIn(self.h, json.dumps(records))
                    for r in records["items"]:
                        self.assertNotIn("seedSeconds", r)
                        item = (await c.get("me/records/" + r["id"])).json()
                        self.assertEqual(item["seedSeconds"], 800)
                    for path in (
                        "me/deliveries",
                        "me/subscriptions",
                        "admin/reclaim/example/confirm",
                        "admin/refill/abc/skip",
                    ):
                        self.assertEqual((await c.post(path, json={})).status_code, 409)

    def test_capture_read_endpoints_only(self):
        class Fake:
            base = "http://localhost"
            user = "reader"

            def find_many(inner):
                return {self.h: self.task}

            def files(inner, h):
                self.assertEqual(h, self.h)
                return self.task["files"]

        with patch("cola2.legacy_snapshot.QB", return_value=Fake()):
            result = capture(dict(instance="test"))
        self.assertEqual(len(result["tasks"]), 1)
        self.assertNotIn("reader", json.dumps(result))

    def single(self):
        with closing(sqlite3.connect(self.source)) as db:
            db.executescript("""DELETE FROM episodes WHERE n=8;
                DELETE FROM cleanup_files WHERE job_id=8;
                DELETE FROM jobs WHERE id=8;
                UPDATE jobs SET pack_json='',label='7';
                UPDATE cleanup_files SET source_name='original.mkv';""")
        self.task["files"] = self.task["files"][:1]
        self.task["files"][0]["name"] = "A - S01E07.mkv"

    def test_historical_subtitle_ownership(self):
        from types import SimpleNamespace

        from cola2 import subtitles
        from cola2.legacy.clients import Problem

        self.single()
        p = self.import_once()
        hub = SimpleNamespace(
            instance="lab",
            qb=SimpleNamespace(
                find=lambda h: self.task, files=lambda h: self.task["files"]
            ),
        )
        with Database(self.target).transaction() as db:
            rid = db.execute("select id from records where episode=7").fetchone()[0]
            for user, pipeline in [(p.owner, True), ("other", False)]:
                with self.assertRaises(Problem):
                    subtitles.record(db, user, rid, pipeline=pipeline)
            r = subtitles.record(db, p.owner, rid)
            self.assertEqual(
                subtitles.locate(hub, r)[:2], ("/test/a/A - S01E07.mkv", 100)
            )
            for obj, changes in [
                (
                    self.task,
                    dict(
                        added_on=200, tags="other", save_path="/other", state="moving"
                    ),
                ),
                (
                    self.task["files"][0],
                    dict(index=3, progress=0, priority=0, size=70, name="other.mkv"),
                ),
            ]:
                for k, v in changes.items():
                    with patch.dict(obj, {k: v}), self.assertRaises(Problem):
                        subtitles.locate(hub, r)

    def test_historical_pack_discovery_and_scope(self):
        from types import SimpleNamespace

        from cola2 import subtitles

        with closing(sqlite3.connect(self.source)) as db:
            for f in self.task["files"]:
                n = f["index"] + 7
                f["name"] = f"A - S01E{n:02}.mkv"
                (self.mount / "a" / f["name"]).write_bytes(bytes(100))
                db.execute(
                    "UPDATE cleanup_files SET source_name=? WHERE job_id=?",
                    (f["name"], n),
                )
                db.execute(
                    "UPDATE jobs SET pack_json=json_set(pack_json,'$.name',?) WHERE id=?",
                    (f["name"], n),
                )
            db.commit()
        p = self.import_once()
        with Database(self.target).transaction(True) as db:
            plan = subtitles.plan(db, p.owner, "subtitle")
            cfg = subtitles.settings(plan)
            hub = SimpleNamespace(client="lab")
            subtitles.discover(db, dict(plan, since=now()), cfg, hub)
            self.assertFalse(db.execute("SELECT 1 FROM media_queue").fetchone())
            subtitles.discover(db, plan, cfg, hub)
            subtitles.discover(db, plan, cfg, hub)
            rows = list(db.execute("SELECT object FROM media_queue"))
            self.assertEqual(len(rows), 2)
            for row in rows:
                r = subtitles.record(db, p.owner, row[0])
                self.assertEqual(r["history"][1]["index"], r["episode"] - 7)
            self.assertFalse(
                db.execute("SELECT 1 FROM operations WHERE phase!='legacy'").fetchone()
            )

    def test_file_protection(self):
        from cola2.legacy_files import file_verdict, inspect_files

        f = self.mount / "a/7"
        f.write_bytes(b"x")
        self.assertEqual(self.preview().targets[self.h], "size_mismatch")
        f.unlink()
        f.symlink_to(self.mount / "a/8")
        self.assertEqual(self.preview().targets[self.h], "unverified")
        f.unlink()
        self.assertEqual(self.preview().targets[self.h], "files_missing")
        f.write_bytes(bytes(100))
        self.task["state"] = "stoppedUP"
        self.assertEqual(self.preview().targets[self.h], "inactive_seed")
        self.task["state"] = "stalledUP"
        config = dict(
            media_root=str(self.mount), qb_root="/qb", directory_aliases={"old": "a"}
        )
        task = dict(self.task, save_path="/qb/old")
        task["evidence"] = inspect_files(task, config)
        self.assertEqual(file_verdict(task), "renamed")
        task["save_path"] = "/qb/a"
        self.assertEqual(file_verdict(task), "unverified")
        f.unlink()
        self.import_once()
        with closing(sqlite3.connect(self.target / "cola2.sqlite3")) as db:
            self.assertFalse(
                db.execute("SELECT 1 FROM claims WHERE work='tv:a'").fetchone()
            )
            self.assertTrue(
                db.execute(
                    "SELECT 1 FROM legacy_hashes WHERE hash=?", (self.h,)
                ).fetchone()
            )

    def test_exact_standard_name_only(self):
        self.single()
        self.assertEqual(self.preview().targets[self.h], "matched")
        for name in ("A - S01E08.mkv", "A - S01E07.mp4", "dir/A - S01E07.mkv"):
            self.task["files"][0]["name"] = name
            self.assertEqual(self.preview().targets[self.h], "selection")

    def test_old_task_observation_never_grants_claim(self):
        self.single()
        with closing(sqlite3.connect(self.source)) as db:
            db.executescript("UPDATE cleanup_files SET downloader='other'")
            self.assertEqual(self.preview().targets[self.h], "instance_changed")
            db.executescript(
                "UPDATE cleanup_files SET downloader='',owner_tag='',legacy=1"
            )
        from cola2 import subtitles

        p = self.import_once()
        self.assertEqual(p.targets[self.h], "observed")
        with Database(self.target).transaction() as db:
            rid = db.execute("select id from records where episode=7").fetchone()[0]
            r = subtitles.record(db, p.owner, rid)
            self.assertEqual(
                subtitles.save(None, None, None, None, r, None, None)[0], "review"
            )
        with closing(sqlite3.connect(self.target / "cola2.sqlite3")) as db:
            self.assertFalse(
                db.execute("select 1 from claims where work='tv:a'").fetchone()
            )

    def test_missing_superseded_by_external(self):
        self.single()
        with closing(sqlite3.connect(self.source)) as db:
            db.executescript("UPDATE manual_episodes SET n=7")
        self.task.update(hash="1" * 40, infohash_v2="")
        self.assertEqual(self.preview().targets[self.h], "external_pack")
        self.task["files"][0]["priority"] = 0
        self.assertEqual(self.preview().targets[self.h], "conflict")

    def test_rejected_history_keeps_number_without_claim(self):
        self.single()
        self.snap["tasks"].remove(self.task)
        with closing(sqlite3.connect(self.source)) as db:
            db.executescript("UPDATE jobs SET state='existing'")
            self.assertEqual(self.preview().targets[self.h], "existing_history")
            db.executescript("""UPDATE jobs SET state='invalid';
                DELETE FROM episodes;
                INSERT INTO episode_retries VALUES(7,2,7,'keep',200);""")
        self.assertEqual(self.import_once().targets[self.h], "invalid_history")
        with closing(sqlite3.connect(self.target / "cola2.sqlite3")) as db:
            self.assertEqual(
                db.execute("select episode from records where work='tv:a'").fetchone(),
                (7,),
            )
            self.assertFalse(
                db.execute("select 1 from legacy_coverage where episode=7").fetchone()
            )
