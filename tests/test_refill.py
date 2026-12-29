import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from app import refill_sources as sources
from app.clients import Problem
from app.metainfo import torrent_digest
from app.server import Application, Store
from app.source_clients import Candidate
from test_pack_meta import encode, hashes
from test_seeding import tracker, task


def torrent(n=1, host="tracker.ptsbao.club"):
    return encode({b"announce": f"https://{host}/announce".encode(),
                   b"info": {b"name": f"{n}.mkv".encode(), b"private": 1, b"length": 4, **hashes(b"data", 4)}})


class RefillTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        mounts = patch.dict(os.environ, COLA_MEDIA_ROOT=str(self.root), COLA_QB_ROOT="/media")
        mounts.start()
        self.addCleanup(mounts.stop)
        self.store = Store(self.root / "state")
        self.store.save_config(dict(qb_url="http://localhost:8085", qb_user="", qb_pass="", save_path="/media"))
        self.qb = Mock(base="http://localhost", user="")
        self.rows = self.qb.seeding_rows.return_value = []
        self.qb.find.side_effect = lambda key: next((r for r in self.rows if r["hash"] == key), None)
        self.qb.free_space_at.return_value = 100 * 10**9
        self.qb.directory_entries.return_value = []
        self.qb.add.side_effect = self.add
        self.start()
        self.settings.credentials(dict(site="bao", credential="offline"))
        self.row = Candidate("1", "example", 10, free=True, size=4, hr=0, digest=torrent_digest(torrent()))
        self.catalogs.search.return_value = ([self.row], False)
        self.detail = dict(id=1, hash=self.row.digest, size=4, hr=0, numfiles=1,
                           promotion_info=dict(down_multiplier=0), download_url="/download.php?downhash=test")
        self.catalogs.get.side_effect = self.get

    def start(self):
        self.app = Application(self.store, "offline", qb_factory=lambda _: self.qb)
        self.settings = self.app.sources.settings
        self.settings.baseline = self.root / "missing"
        self.service = self.app.refill
        self.catalogs = self.app.sources.catalogs
        self.catalogs.get = Mock()
        self.catalogs.search = Mock()

    def get(self, site, url, headers):
        if "/detail/" in url:
            return json.dumps(dict(ret=0, data=dict(data=self.detail))).encode()
        return torrent()

    def save(self, floor=3, **options):
        cfg = dict(self.service.policy(), auto_enabled=True, enabled=["bao"], consecutive=1)
        cfg.update(options)
        return self.app.action("/api/seeding/save", dict(minimum=floor, policy=cfg))

    def add(self, raw, path, *, tag, keep_seeding):
        self.assertTrue(keep_seeding)
        self.rows.append(dict(hash=torrent_digest(raw), state="downloading", tags=tag, added_on=int(time.time()),
                              trackers=[tracker("tracker.ptsbao.club")], amount_left=4, progress=0, save_path=path))

    def test_disabled_default_atomic_validation_and_stale_save(self):
        self.service.cycle()
        self.catalogs.search.assert_not_called()
        old = self.service.policy()
        self.assertIs(old["auto_enabled"], False)
        self.assertEqual(old["enabled"], [])
        for invalid in (0, 1, "true", "false", None):
            with self.assertRaises(Problem):
                self.save(8, auto_enabled=invalid)
        for bad in [dict(max_mb=0), dict(parallel=True), dict(minutes=0), dict(enabled=["none"]), dict(free=""),
                    dict(hr="yes"), dict(days=-1), dict(directory="/a/../b"), dict(directory="/")]:
            with self.assertRaises(Problem):
                self.save(8, **bad)
        self.assertEqual(self.app.seeding.minimum(), 3)
        self.save(4, minutes=7, consecutive=3, min_seeds=2, max_mb=500, directory="/media/keep")
        with self.assertRaises(Problem):
            self.service.save(dict(minimum=3, policy=old))
        self.start()
        self.assertIs(self.service.policy()["auto_enabled"], True)
        self.assertEqual(self.service.policy()["enabled"], ["bao"])
        self.assertEqual(self.app.seeding.interval, 420)
        self.assertEqual(self.app.seeding.minimum(), 4)

    def test_legacy_policy_and_legacy_client_never_enable_refill(self):
        self.save(enabled=["bao", "nova"], max_mb=250)
        legacy = json.loads(self.store.rows("SELECT value FROM settings WHERE key='seed_refill'")[0]["value"])
        del legacy["auto_enabled"]
        self.store.write("UPDATE settings SET value=? WHERE key='seed_refill'", (json.dumps(legacy),))
        self.start()
        policy = self.service.policy()
        self.assertIs(policy["auto_enabled"], False)
        self.assertEqual(policy["enabled"], ["bao", "nova"])
        self.assertEqual(policy["max_mb"], 250)
        del policy["auto_enabled"]
        result = self.service.save(dict(minimum=4, policy=policy))
        self.assertIs(result["policy"]["auto_enabled"], False)
        self.service.cycle()
        self.catalogs.search.assert_not_called()
        self.qb.add.assert_not_called()

    def test_global_switch_retains_station_settings_and_floor_without_counting_checks(self):
        self.save(auto_enabled=False, consecutive=2, max_mb=300)
        self.rows.append(task(2, tracker("ptsbao.club")))
        for _ in range(3):
            self.service.cycle()
        self.assertEqual(self.service.streak, {})
        self.assertEqual(next(s for s in self.app.seeding.latest["sites"] if s["id"] == "bao")["healthy"], 1)
        with self.assertRaisesRegex(Problem, "做种保护"):
            self.app.seeding.protect(self.qb, self.rows[0]["hash"])
        self.catalogs.search.assert_not_called()
        cfg = self.service.policy()
        self.assertEqual((cfg["enabled"], cfg["max_mb"]), (["bao"], 300))
        self.service.save(dict(minimum=3, policy=dict(cfg, auto_enabled=True)))
        self.service.cycle()
        self.qb.add.assert_not_called()
        self.service.cycle()
        self.qb.add.assert_called_once()

    def test_threshold_manual_checks_do_not_trigger_and_error_resets(self):
        self.save(consecutive=3)
        for _ in range(4):
            self.app.action("/api/seeding", {})
        self.service.cycle()
        self.qb.seeding_rows.side_effect = Problem("offline")
        self.service.cycle()
        self.qb.seeding_rows.side_effect = None
        self.service.cycle()
        self.service.cycle()
        self.catalogs.search.assert_not_called()
        self.service.cycle()
        self.qb.add.assert_called_once()
        self.assertEqual(self.rows[0]["hash"], self.row.digest)
        self.assertEqual(self.service.status()["recent"][0]["state"], "active")
        self.service.cycle()
        self.catalogs.search.assert_called_once()
        self.save(enabled=[])
        self.rows.clear()
        self.service.cycle()
        self.save(0)
        self.service.cycle()
        self.catalogs.search.assert_called_once()

    def test_custom_site_appears_disabled(self):
        item = dict(id="demo", label="Demo", domain="demo.example", adapter="torznab", categories={},
                    seeding="", minutes=15, partial=False, kind="tv")
        self.settings.define(dict(revision=0, bundle=dict(schema=1, sites=[item])))
        self.rows.append(task(1, tracker("t.demo.example")))
        result = self.app.action("/api/seeding", {})
        self.assertEqual(result["sites"][-1]["healthy"], 1)
        self.assertNotIn("demo", result["policy"]["enabled"])
        self.save(2, enabled=["demo"])
        self.service.cycle()
        self.assertIn("H&R", self.service.messages["demo"])
        self.catalogs.search.assert_not_called()

    def test_order_free_size_seeds_hr_filters(self):
        def choice(n, **kw):
            return Candidate(**{**vars(self.row), "rid": str(n), **kw})
        self.catalogs.search.return_value = ([choice(1, free=False, size=1), choice(2, size=8, seeds=20),
            choice(3, seeds=5), choice(4, seeds=0), choice(5, hr=1), choice(6, hr=None),
            choice(7, size=10**9 + 1), choice(8, allowed=False)], False)
        def picks(site="bao", **overrides):
            cfg = dict(self.service.policy(), **overrides)
            return [r.rid for r in sources.candidates(self.catalogs, site, "offline", cfg)]
        self.assertEqual(picks(), ["3", "2", "1"])
        self.assertEqual(picks(free="only", order="popular"), ["2", "3"])
        self.assertEqual(picks(free="any", hr="known"), ["1", "5", "3", "2"])
        self.assertIn("6", picks(hr="all"))
        self.assertEqual(picks("dc"), [])
        self.assertTrue(picks("dc", hr="known"))
        self.assertFalse(sources.allowed(self.service.policy(), "cola", self.row))

    def test_space_inflight_and_duplicate(self):
        self.save(1)
        self.rows.append(task(2, tracker("ptsbao.club"), state="queuedDL", progress=0))
        self.service.cycle()
        self.rows.clear()
        self.qb.free_space_at.return_value = 50 * 10**9
        self.service.cycle()
        self.catalogs.search.assert_not_called()
        self.qb.free_space_at.return_value += 2
        self.service.cycle()
        self.assertIn("空间", self.service.messages["bao"])
        self.qb.free_space_at.return_value += 20
        self.rows.append(dict(task(3, state="stoppedUP"), hash=self.row.digest))
        self.service.cycle()
        self.catalogs.get.assert_not_called()
        self.qb.add.assert_not_called()

    def test_other_adapters_need_explicit_permission_and_keep_forever(self):
        links = {"bp": "/torrent/download/example", "retro": "/download.php?id=1", "dc": "", "cola": ""}
        for site in links:
            self.settings.credentials(dict(site=site, credential="offline"))
        self.save(enabled=list(links))
        self.service.cycle()
        self.catalogs.search.assert_not_called()
        fixtures = {k: torrent(n, self.settings.registry.sites[k][1]) for n, k in enumerate(links, 1)}
        def search(site, *args):
            return [Candidate("1", "test", 2, size=4, link=links[site], digest=torrent_digest(fixtures[site]))], False
        self.catalogs.search.side_effect = search
        self.catalogs.get.side_effect = lambda site, url, headers: fixtures[site]
        api = Mock()
        self.catalogs.site_factory = Mock(return_value=api)
        api.detail.return_value = dict(id=1, download_allowed=True, status="approved", publication_stage="published",
                                       info_hash=torrent_digest(fixtures["cola"]), size_bytes=4)
        api.torrent.return_value = fixtures["cola"]
        self.save(enabled=list(links), hr="all", days=10)
        self.service.cycle()
        jobs = self.service.status()["recent"]
        self.assertEqual({j["site"] for j in jobs}, set(links), self.service.messages)
        self.assertTrue(all(j["days"] == 0 for j in jobs))
        self.assertEqual(self.qb.add.call_count, 4)

    def test_changed_detail_and_foreign_tracker(self):
        self.save()
        for key, value in (("hr", 1), ("size", 3), ("promotion_info", {}), ("hash", "1"*40)):
            with patch.dict(self.detail, {key: value}):
                self.service.cycle()
        self.assertEqual(self.catalogs.get.call_count, 4)
        self.catalogs.get.side_effect = [self.get("bao", "/detail/", {}), torrent(host="ptsbao.club.other")]
        self.service.cycle()
        self.assertIn("Tracker", self.service.messages["bao"])
        self.qb.add.assert_not_called()

    def test_disable_during_lookup(self):
        self.save()
        def change(*args):
            self.save(enabled=[])
            return self.get(*args)
        self.catalogs.get.side_effect = change
        self.service.cycle()
        self.catalogs.get.assert_called_once()
        self.qb.add.assert_not_called()

    def test_global_disable_after_fetch_cancels_submission(self):
        self.save()
        def disable(*args):
            self.save(auto_enabled=False)
            return self.row.digest, torrent()
        with patch.object(sources, "download", side_effect=disable) as download:
            self.service.cycle()
            download.assert_called_once()
        self.qb.add.assert_not_called()
        self.assertEqual(self.service.status()["recent"], [])
        self.assertEqual(self.service.policy()["enabled"], ["bao"])

    def test_parallel_never_exceeds_gap_or_paused_reservations(self):
        self.save(2, parallel=3)
        self.catalogs.search.return_value = ([Candidate(str(n), "test", 5, free=True, hr=0, size=4)
                                              for n in range(1, 5)], False)
        def download(catalogs, site, token, row, cfg, current):
            raw = torrent(int(row.rid))
            return torrent_digest(raw), raw
        with patch.object(sources, "download", download):
            self.service.cycle()
            self.assertEqual(len(self.rows), 2)
            self.rows[0].update(state="stoppedDL")
            self.service.cycle()
            self.assertEqual(len(self.rows), 2)

    def test_uncertain_submission_blocks_retry_across_restart(self):
        self.save()
        self.qb.add.side_effect = Problem("timeout")
        self.service.cycle()
        self.start()
        self.service.cycle()
        self.assertEqual(self.service.status()["recent"][0]["state"], "pending")
        self.catalogs.search.assert_not_called()
        self.qb.add.assert_called_once()
        call = self.qb.add.call_args
        self.add(*call.args, **call.kwargs)
        self.service.cycle()
        self.assertEqual(self.service.status()["recent"][0]["state"], "active")
        self.qb.add.assert_called_once()

    def test_abandon_requires_delay_and_no_matching_task_or_files(self):
        self.save()
        self.qb.add.side_effect = Problem("timeout")
        self.service.cycle()
        job, = self.service.status()["recent"]
        with self.assertRaises(Problem):
            self.service.abandon(job["id"])
        self.store.write("UPDATE seed_jobs SET created=created-650")
        self.qb.directory_entries.return_value = ["other"]
        with self.assertRaises(Problem):
            self.service.abandon(job["id"])
        self.qb.directory_entries.return_value = []
        self.app.action("/api/seeding/abandon", {"id": job["id"]})
        self.assertEqual(self.service.status()["recent"][0]["state"], "abandoned")
        self.service.cycle()
        self.qb.add.assert_called_once()
        self.qb.remove_with_files.assert_not_called()

    def test_connection_switch_resets_master_with_or_without_selected_sites(self):
        self.app.site_factory = Mock()
        self.qb.version = (5, 3)
        for name, sites in (("second", ["bao"]), ("third", [])):
            self.save(enabled=sites)
            self.app.connection(dict(qb_url="http://localhost:8085", qb_user=name, qb_pass="",
                                     api_key="offline", save_path="/media", interval=10))
            self.assertIs(self.service.policy()["auto_enabled"], False)
            self.assertEqual(self.service.policy()["enabled"], [])

    def test_different_downloader_never_inherits_permission(self):
        self.save()
        self.store.save_config(dict(self.store.config(), qb_user="changed"))
        self.assertEqual(self.service.policy()["enabled"], [])
        self.service.cycle()
        self.catalogs.search.assert_not_called()

    def test_hr_and_permanent_jobs_never_expire(self):
        self.row.hr = self.detail["hr"] = 1
        self.save(hr="known", days=1)
        self.service.cycle()
        self.assertEqual(self.service.status()["recent"][0]["days"], 0)

    def test_expiration_only_for_surplus_verified_content(self):
        self.save(1, days=1)
        self.service.cycle()
        row, = self.rows
        old = int(time.time()) - 100000
        directory = self.root / Path(row["save_path"]).relative_to("/media")
        directory.mkdir(parents=True)
        target = directory / "1.mkv"
        target.write_bytes(b"data")
        row.update(added_on=old, completion_on=old+10, state="stalledUP", progress=1, amount_left=0,
                   content_path=row["save_path"] + "/1.mkv")
        self.store.write("UPDATE seed_jobs SET created=?,added=?", (old, old))
        self.qb.export_torrent.return_value = torrent()
        self.qb.files.return_value = [dict(name="1.mkv", size=4, priority=1, progress=1)]
        self.qb.all_for_cleanup.return_value = [row]
        self.service.cycle()
        self.qb.remove_with_files.assert_not_called()
        self.rows.append(task(9, tracker("ptsbao.club")))
        self.save(1, days=1, auto_enabled=False)
        self.service.cycle()
        self.qb.export_torrent.assert_not_called()
        self.qb.remove_with_files.assert_not_called()
        self.save(1, days=0)
        self.service.cycle()
        self.qb.export_torrent.assert_not_called()
        self.save(1, days=1)
        (directory / "other").touch()
        self.service.cycle()
        self.qb.remove_with_files.assert_not_called()
        (directory / "other").unlink()
        target.write_bytes(b"fake")
        self.service.cycle()
        self.qb.remove_with_files.assert_not_called()
        target.write_bytes(b"data")
        with patch.dict(row, tags="other"):
            self.service.cycle()
            self.qb.remove_with_files.assert_not_called()
        self.qb.remove_with_files.side_effect = lambda _: self.rows.remove(row)
        self.service.cycle()
        self.assertEqual(self.service.status()["recent"][0]["state"], "removed", self.service.messages)
        self.qb.remove_with_files.assert_called_once_with(self.row.digest)
