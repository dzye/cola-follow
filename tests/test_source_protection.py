"""A site rule or selected file percentage never proves account clearance."""
import json
import tempfile
import unittest
from unittest.mock import Mock, patch

from app.clients import Problem
from app.server import Application, Store


class SourceProtection(unittest.TestCase):
    def setUp(self):
        self.store = Store(self.enterContext(tempfile.TemporaryDirectory()))
        self.store.save_config({"qb_url": "http://offline", "qb_user": "", "api_key": "offline"})
        self.qb = Mock()
        self.app = Application(self.store, "offline", qb_factory=lambda _: self.qb)
        self.sid = self.store.add_sub(dict(media_id="demo", title="Demo"), 1, 1, [], "/shows/demo")
        self.enterContext(patch("app.cleanup.guard.ready", return_value=(True, "")))

    def reserve(self, n, site="bao", *, pack=False, multi=True):
        job = self.store.reserve(self.store.current(self.sid), {"id": 22, "release_name": "Demo"},
                                 {n}, f"{n:040x}", str(n))
        self.store.write("""UPDATE jobs SET state='sent',tried=1,multi=?,source_site=?,pack_json=?
                            WHERE id=?""", (int(multi), site, '{"index":1}' if pack else "", job["id"]))
        # Even stale deletion rights or an enabled cleanup rule must not suffice.
        self.store.write("""UPDATE cleanup_files SET owner_tag='cola-example',included=1,downloader='offline',
                            snapshot=? WHERE job_id=?""",
                         (json.dumps(dict(completed_at=1, size=100, name="Demo.mkv")), job["id"]))
        return job["id"]

    def cleanup(self, action, **kw):
        return self.app.action("/api/cleanup", dict(id=self.sid, action=action, **kw))

    def test_cleanup_and_retrack_keep_only(self):
        self.reserve(1)
        self.reserve(2, "cola", pack=True)
        self.app.cleanup.cycle()
        items = self.cleanup("list")["items"]
        self.assertEqual(len(items), 2)
        for item in items:
            c = item["cleanup"]
            self.assertEqual(c["state"], "unmanaged")
            self.assertIsNone(c["due_at"])
            self.assertFalse(c["can_delete"] or c["can_manage"] or c["retrack"]["can_remove"])
            args = dict(job_id=item["id"], version=c["version"])
            with self.assertRaises(Problem):
                self.cleanup("delete", **args)
            for mode in ("files", "task"):
                with self.assertRaises(Problem):
                    self.app.action("/api/retrack", dict(id=self.sid, disposition=mode, **args))
            self.app.action("/api/retrack", dict(id=self.sid, disposition="keep", **args))
        self.assertEqual(len(self.store.rejected(self.sid)), 2)
        self.assertFalse(self.qb.mock_calls)

    def test_reactivating_history_never_adopts_protected_jobs(self):
        self.reserve(1)
        self.store.write("UPDATE cleanup_files SET included=0,legacy=1")
        self.assertFalse(self.cleanup("list")["items"][0]["cleanup"]["eligible_history"])
        settings = dict(days=1, include_history=True)
        plan = self.cleanup("preview", **settings)
        self.assertEqual(plan["affected"], [])
        self.cleanup("save", token=plan["token"], **settings)
        self.assertEqual(self.store.rows("SELECT included FROM cleanup_files"), [{"included": 0}])
        self.assertFalse(self.qb.mock_calls)

    def test_mixed_season_permits_future_only(self):
        self.reserve(1, "cola", multi=False)
        self.reserve(2, "nova")
        states = {i["label"]: i["cleanup"] for i in self.cleanup("list")["items"]}
        self.assertTrue(states["1"]["can_delete"])
        self.assertFalse(states["2"]["can_delete"])
        opts = dict(id=self.sid, save_path="/new/demo")
        with self.assertRaisesRegex(Problem, "保种"):
            self.app.action("/api/move", dict(action="preview", **opts))
        opts["future_only"] = True
        plan = self.app.action("/api/move", dict(action="preview", **opts))
        self.app.action("/api/move", dict(action="start", token=plan["token"], **opts))
        self.assertEqual(self.store.current(self.sid)["save_path"], opts["save_path"])
        self.assertEqual({r["save_path"] for r in self.store.rows("SELECT save_path FROM jobs")}, {"/shows/demo"})
        self.assertFalse(self.qb.mock_calls)

    def test_shared_manual_hash_protects_legacy_task(self):
        self.reserve(1, "cola", multi=False)
        self.store.write("""INSERT INTO manual_downloads(media_id,title,torrent_id,release_name,hash,
                            save_path,downloader,tag,state,created,updated,source_kind)
                            VALUES('m','Demo',22,'Demo',?,'/archive','offline','tag','sent',1,1,'tv')""",
                         (f"{1:040x}",))
        self.assertFalse(self.cleanup("list")["items"][0]["cleanup"]["can_delete"])
        self.assertTrue(self.app.moves._protected([f"{2:040x}", f"{1:040x}"]))
        self.assertFalse(self.qb.mock_calls)
