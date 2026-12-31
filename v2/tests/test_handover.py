import json
import os
import sqlite3
import sys
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import test_migrate
from test_foundation import service

from cola2 import handover as h
from cola2.fence import ENV, Fence
from cola2.legacy.clients import Problem


class Cutover(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
        self.addCleanup(sys.path.pop, 0)
        f = self.f = test_migrate.Migration()
        f.addCleanup = self.addCleanup
        f.setUp()
        f.collect_files()
        f.file("qb", json.dumps(f.snap))
        f.file("admin-password", "old-pw")
        f.source.rename(f.root / "cola.sqlite3")
        with closing(sqlite3.connect(f.root / "cola.sqlite3")) as db, db:
            db.execute(
                """update settings set value='{"api_key":"private-key-99"}' where key='connection'"""
            )
        self.gate = f.root / "gate"
        self.gate.mkdir(mode=0o700)
        self.env = patch.dict(
            os.environ,
            {"ADMIN_PASSWORD": "", "PTFLOW_SITES_FILE": str(f.root / "empty")},
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        with Fence(self.gate) as lock:
            lock.write(dict(writer="legacy"))

    def plan(self, pw="old-pw"):
        f = self.f
        return h.plan(f.root, f.root / "qb", f.root / "bindings", "Owner", pw)

    def activate(self, lock):
        p, s = self.plan()
        return h.publish(lock, p, s, self.f.target, p.preview, self.f.pw)

    def test_wrong_or_changed(self):
        with self.assertRaises(ValueError):
            self.plan("bad")
        p, _ = self.plan()
        with patch.dict(os.environ, ADMIN_PASSWORD="env-only"):
            with self.assertRaises(ValueError):
                self.plan()
            updated, entries = self.plan("env-only")
            with Fence(self.gate) as lock, self.assertRaises(ValueError):
                h.publish(lock, updated, entries, self.f.target, p.preview, self.f.pw)

    def test_hashed_verifier_and_unmapped_work(self):
        import base64
        import hashlib

        from fastapi import HTTPException

        from cola2.delivery import reserve

        salt = b"temporary-test-salt"

        def enc(data):
            return base64.urlsafe_b64encode(data).decode().rstrip("=")

        proof = hashlib.pbkdf2_hmac("sha256", b"old-pw", salt, 200000)
        self.f.file(
            "admin-password",
            "$".join(["pbkdf2_sha256", "200000", enc(salt), enc(proof)]),
        )
        self.f.file("bindings", "{}")
        with self.assertRaises(ValueError):
            self.plan("wrong")
        with Fence(self.gate) as lock:
            self.activate(lock)
        with (
            closing(sqlite3.connect(self.f.target / "cola2.sqlite3")) as db,
            self.assertRaises(HTTPException) as e,
        ):
            reserve(
                db,
                {},
                dict(client="qb", spec=dict(season=1), hash="a1" * 20),
                [],
                None,
                None,
            )
        self.assertEqual(e.exception.detail["code"], "LEGACY_MAPPING")

    def test_atomic(self):
        with Fence(self.gate) as lock:
            with self.assertRaises(BlockingIOError):
                Fence(self.gate)
            with (
                patch.object(h, "install", side_effect=Problem("interrupted")),
                self.assertRaises(Problem),
            ):
                self.activate(lock)
            self.assertFalse(self.f.target.exists())
            self.assertEqual(lock.read()["writer"], "legacy")

    async def test_fencing(self):
        with Fence(self.gate) as lock:
            result = self.activate(lock)
        target = self.f.target
        self.assertNotIn(b"private-key-99", (target / "cola2.sqlite3").read_bytes())
        with patch.dict(os.environ, {ENV: str(self.gate)}):
            async with service(target) as client:
                state = client._transport.app.state
                self.assertIsNone(state.store.reason)
                self.assertFalse(state.rehearsal)
                self.assertEqual(state.hub.sites["cola"]["token"], "private-key-99")
                with self.assertRaises(BlockingIOError):
                    Fence(self.gate)
            with Fence(self.gate) as lock:
                state = h.rollback(lock, target, result["generation"])
                self.assertEqual(state["state"], "legacy")
            async with service(target) as client:
                self.assertEqual(
                    client._transport.app.state.store.reason, "WRITER_FENCED"
                )

                with Fence(self.gate) as restored:
                    self.assertEqual(restored.read()["writer"], "legacy")

    def test_reconcile(self):
        with Fence(self.gate) as lock:
            r = self.activate(lock)
            with closing(sqlite3.connect(self.f.target / "cola2.sqlite3")) as db, db:
                db.execute("update subscriptions set revision=revision+1")
            result = h.rollback(lock, self.f.target, r["generation"])
            self.assertEqual(result["state"], "reconcile")
            self.assertEqual(lock.read()["writer"], "v2")
            self.assertEqual(
                h.rollback(
                    lock, self.f.target, r["generation"], result["confirmation"]
                )["state"],
                "legacy",
            )

    def test_delta_and_external(self):
        from cola2.reconciliation import delta, ledger, works

        f = self.f
        p, _ = self.plan()
        self.assertIsNone(works(p.rows)["series:a"]["proposal"])
        old = ledger(p)
        f.snap["tasks"].append(
            dict(f.task, hash="f" * 40, infohash_v2="e" * 64, tags="")
        )
        f.file("qb", json.dumps(f.snap))
        with closing(sqlite3.connect(f.root / "cola.sqlite3")) as db, db:
            db.execute("update subscriptions set checked=4 where id=2")
        current, _ = self.plan()
        self.assertEqual(current.report["review"]["tasks"]["external"], 1)
        self.assertEqual(current.hashes["e" * 64], "f" * 40)
        changes = delta(old, ledger(current))
        self.assertEqual(len(changes["inventory"]["added"]), 1)
        self.assertEqual(len(changes["subscriptions"]["changed"]), 1)
        self.assertEqual(delta(old, old), {})
        with self.assertRaises(ValueError):
            delta(old, dict(old, instance="other"))
        f.file("bindings", json.dumps({"series:a": "tv:same", "series:b": "tv:same"}))
        with self.assertRaises(ValueError):
            self.plan()

    def test_supplement(self):
        import shutil

        from cola2.reconciliation import corroborate

        f = self.f
        src = f.root / "cola.sqlite3"
        with closing(sqlite3.connect(src)) as db, db:
            db.executescript("""
            DELETE FROM episodes WHERE job_id=8;
            DELETE FROM cleanup_files WHERE job_id=8;
            DELETE FROM jobs WHERE id=8;
            UPDATE jobs SET pack_json='';
            UPDATE cleanup_files SET downloader='mapping',source_name='A - S01E07.mkv';
            """)
        proof = f.root / "proof"
        shutil.copy(src, proof)
        with closing(sqlite3.connect(src)) as db, db:
            db.execute(
                "update cleanup_files set owner_tag='', registered_hash='',downloader=''"
            )
        f.task["files"] = [
            dict(index=0, name="A - S01E07.mkv", size=100, priority=1, progress=1)
        ]
        f.collect_files()
        f.file("qb", json.dumps(f.snap))
        p, _ = self.plan()
        self.assertNotEqual(p.targets[f.h], "matched")
        checked = corroborate(p, proof)
        self.assertEqual(checked.report["supplement"]["jobs"], [7])
        self.assertNotEqual(checked.preview, p.preview)
        with closing(sqlite3.connect(proof)) as db, db:
            db.execute("update cleanup_files set downloader='other'")
        self.assertEqual(corroborate(p, proof).report["supplement"]["jobs"], [])

    def test_pending_block(self):
        with closing(sqlite3.connect(self.f.root / "cola.sqlite3")) as db, db:
            db.execute("update manual_downloads set state='pending'")
        with Fence(self.gate) as lock:
            with self.assertRaises(ValueError):
                self.activate(lock)
            self.assertEqual(lock.read()["writer"], "legacy")

    def test_receipt_and_incremental_return(self):
        f = self.f
        source = f.root / "cola.sqlite3"
        with closing(sqlite3.connect(source)) as db, db:
            db.execute("UPDATE manual_downloads SET state='pending'")
        original = source.read_bytes()
        resume = f.file("resume", "{}")

        def preview():
            return h.plan(
                f.root,
                f.root / "qb",
                f.root / "bindings",
                "Owner",
                "old-pw",
                resume=resume,
            )

        import copy

        wrong = copy.deepcopy(f.snap)
        wrong["tasks"][1]["tags"] = "another"
        f.file("qb", json.dumps(wrong))
        with Fence(self.gate) as lock:
            p, s = preview()
            with self.assertRaises(ValueError):
                h.publish(lock, p, s, f.target, p.preview, f.pw)
            f.file("qb", json.dumps(f.snap))
            p, s = preview()
            self.assertEqual(p.report["receipts"], [["manual_downloads", 1]])
            g = h.publish(lock, p, s, f.target, p.preview, f.pw)["generation"]
            candidate = f.root / "return.sqlite3"
            with closing(sqlite3.connect(f.target / "cola2.sqlite3")) as db, db:
                db.execute(
                    "UPDATE subscriptions SET status='paused' WHERE status='active'"
                )
            challenge = h.rollback(lock, f.target, g)["confirmation"]
            with closing(sqlite3.connect(f.target / "cola2.sqlite3")) as db, db:
                db.execute("UPDATE subscriptions SET checked=100")
            changed = h.rollback(lock, f.target, g, challenge, source, candidate)
            self.assertEqual(changed["state"], "reconcile")
            self.assertFalse(candidate.exists())
            h.rollback(lock, f.target, g, changed["confirmation"], source, candidate)
            self.assertEqual(original, source.read_bytes())
            with closing(sqlite3.connect(candidate)) as db:
                self.assertEqual(
                    db.execute("SELECT state FROM manual_downloads").fetchone(),
                    ("sent",),
                )
                self.assertFalse(
                    db.execute("SELECT 1 FROM subscriptions WHERE active=1").fetchone()
                )

    def test_return_conflicts_do_not_publish(self):
        with Fence(self.gate) as lock:
            f = self.f
            g = self.activate(lock)["generation"]
            with closing(sqlite3.connect(f.target / "cola2.sqlite3")) as db, db:
                db.execute("UPDATE subscriptions SET start=start+1")
            review = h.rollback(lock, f.target, g)
            self.assertIn("subscriptions", review["conflicts"])
            with self.assertRaises(ValueError):
                h.rollback(
                    lock,
                    f.target,
                    g,
                    review["confirmation"],
                    f.root / "cola.sqlite3",
                    f.root / "new",
                )
            self.assertEqual(lock.read()["writer"], "v2")
            self.assertFalse((f.root / "new").exists())

    def test_armed_pack(self):
        f = self.f
        source = f.root / "cola.sqlite3"
        layout = [dict(name=str(n), episode=n, size=100, index=n - 7) for n in (7, 8)]
        with closing(sqlite3.connect(source)) as db, db:
            db.execute("UPDATE jobs SET state='pending',tried=100")
            db.execute(
                "INSERT INTO pack_pending VALUES(?,2,'tag',?,'mapping',1)",
                (f.h, json.dumps(layout)),
            )
        resume = f.file("resume", "{}")

        def preview():
            return h.plan(
                f.root,
                f.root / "qb",
                f.root / "bindings",
                "Owner",
                "old-pw",
                resume=resume,
            )

        p, s = preview()
        self.assertFalse(p.rows["pack_pending"])
        self.assertEqual(len(p.report["receipts"]), 2)
        f.task["files"][0]["priority"] = 0
        f.file("qb", json.dumps(f.snap))
        rejected, _ = preview()
        self.assertTrue(rejected.rows["pack_pending"])
        with Fence(self.gate) as lock:
            with self.assertRaises(ValueError):
                h.publish(lock, rejected, s, f.target, rejected.preview, f.pw)

    def test_cola_media_restore(self):
        f = self.f
        with closing(sqlite3.connect(f.root / "cola.sqlite3")) as db, db:
            db.execute(
                "INSERT INTO settings VALUES('source_plan',?)",
                (json.dumps(dict(enabled=["cola"], order=["cola"], profiles={})),),
            )
        f.file(
            "bindings",
            json.dumps(
                {
                    "series:a": "tv:a",
                    "series:b": "tv:b",
                    "series:c": "tv:c",
                    "movie:m": "movie:m",
                }
            ),
        )
        resume = f.file(
            "resume",
            json.dumps(
                dict(
                    subscriptions={
                        "2": dict(
                            sites=["cola"],
                            directory="/lab",
                            interval=30,
                            colaPacks="partial",
                        )
                    }
                )
            ),
        )
        cfg = f.file(
            "connectors",
            json.dumps(
                dict(
                    sites=dict(
                        cola=dict(
                            domain="www.colapt.com",
                            adapter="colapt",
                            token="fixture",
                            media={"a": "tv:a", "new": "tv:a"},
                        )
                    ),
                    downloader=dict(
                        instance="lab",
                        directory="/lab",
                        allow_add=True,
                        qb_url="http://127.0.0.1:18857",
                        qb_user="lab",
                        qb_pass="test",
                    ),
                )
            ),
        )
        with (
            patch.dict(os.environ, COLA2_CONNECTORS_FILE=str(cfg)),
            Fence(self.gate) as lock,
        ):
            plan, entries = h.plan(
                f.root,
                f.root / "qb",
                f.root / "bindings",
                "Owner",
                "old-pw",
                resume=resume,
            )
            h.publish(lock, plan, entries, f.target, plan.preview, f.pw)
            with closing(sqlite3.connect(f.target / "cola2.sqlite3")) as db:
                self.assertEqual(
                    db.execute(
                        "select follow,packs from sites where id='cola'"
                    ).fetchone(),
                    (1, "partial"),
                )
                policy = json.loads(
                    db.execute(
                        "select policy from subscriptions where due is not null"
                    ).fetchone()[0]
                )
                self.assertTrue(policy["automatic"])
                self.assertEqual(policy["spec"]["sites"], ["cola"])

    def test_watch_feed_and_approved_subscription(self):
        from app.source_config import DEFAULT

        f = self.f
        source = f.root / "cola.sqlite3"
        domain, auth = DEFAULT.sites["bao"][1:]
        rss = "https://" + domain + "/torrentrss.php?test=yes"
        site = dict(
            domain=domain, auth=auth, credential="sample-only", feeds=dict(reader=rss)
        )
        f.file("empty", json.dumps(dict(schema=1, sites=[site])))
        config = dict(
            sites=dict(
                bao=dict(
                    domain=domain,
                    adapter="nexusphp",
                    token="fixture",
                    series={"Synthetic.Episode.{episode}": "a"},
                )
            ),
            downloader=dict(
                instance="lab",
                directory="/lab",
                allow_add=True,
                qb_url="http://127.0.0.1:18857",
                qb_user="lab",
                qb_pass="test",
            ),
        )
        cfg = f.file("connectors", json.dumps(config))
        with closing(sqlite3.connect(source)) as db, db:
            db.execute("update subscriptions set locked_resolution='1080p' where id=2")
            db.execute(
                "INSERT INTO settings VALUES('source_plan',?)",
                (
                    json.dumps(
                        dict(enabled=["bao"], order=["bao"], profiles={"2": ["bao"]})
                    ),
                ),
            )
            db.execute(
                "INSERT INTO source_watches(spec,minutes,verify,pending) VALUES(?,30,0,'RSS')",
                (
                    json.dumps(
                        dict(
                            query="A",
                            season=1,
                            kind="tv",
                            subscription="2",
                            follow=True,
                        )
                    ),
                ),
            )
            db.execute(
                "INSERT INTO source_feeds(site,fingerprint,seen,checked,next_poll) VALUES(?,?,?,10,20)",
                ("bao", h.digest(rss), json.dumps([h.digest("one")])),
            )
        f.file(
            "bindings",
            json.dumps(
                {
                    "series:a": "tv:a",
                    "series:b": "tv:b",
                    "series:c": "tv:c",
                    "movie:m": "movie:m",
                }
            ),
        )
        resume = f.file(
            "resume",
            json.dumps(
                dict(
                    subscriptions={
                        "2": dict(sites=["bao"], directory="/lab", interval=30)
                    },
                    watches=[1],
                )
            ),
        )
        with (
            patch.dict(os.environ, COLA2_CONNECTORS_FILE=str(cfg)),
            Fence(self.gate) as lock,
        ):
            p, s = h.plan(
                f.root,
                f.root / "qb",
                f.root / "bindings",
                "Owner",
                "old-pw",
                resume=resume,
            )
            self.assertEqual(p.report["continuity"]["feeds"], 1)
            g = h.publish(lock, p, s, f.target, p.preview, f.pw)["generation"]
            with closing(sqlite3.connect(f.target / "cola2.sqlite3")) as db, db:
                spec, queued = db.execute("SELECT spec,queued FROM watches").fetchone()
                self.assertEqual(
                    json.loads(spec)["subscription"], p.key("subscriptions", 2)
                )
                self.assertEqual(queued, "event")
                self.assertEqual(
                    db.execute(
                        "SELECT count(*) FROM subscriptions WHERE due IS NOT NULL"
                    ).fetchone()[0],
                    1,
                )
                db.execute(
                    "UPDATE feeds SET seen=?,checked=30,due=60",
                    (json.dumps([h.digest("two"), h.digest("one")]),),
                )
                db.execute(
                    "UPDATE watches SET enabled=0,queued=NULL,revision=revision+1"
                )
            challenge = h.rollback(lock, f.target, g)["confirmation"]
            with self.assertRaises(ValueError):
                h.rollback(lock, f.target, g, challenge)
            candidate = f.root / "candidate"
            h.rollback(lock, f.target, g, challenge, source, candidate)
            with closing(sqlite3.connect(candidate)) as db:
                self.assertEqual(
                    db.execute("SELECT active FROM source_watches").fetchone(), (0,)
                )
                self.assertEqual(
                    db.execute("SELECT next_poll FROM source_feeds").fetchone(), (60,)
                )
