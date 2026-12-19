"""Manual packs must be proven from the catalog, qB and local ownership together."""
import json
import tempfile
import unittest
from unittest.mock import patch

from app import manual_pack, move_guard
from app.clients import Problem
from app.state import Store

if __package__:
    from .test_pack_download import PATH, WORK, PackSite, ReplacementDownloader
else:
    from test_pack_download import PATH, WORK, PackSite, ReplacementDownloader


class ManualPackTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(tmp.name)
        self.sid = self.store.add_sub(WORK, 1, 1, [], PATH)
        self.sub = self.store.current(self.sid)
        self.site, self.qb = PackSite(), ReplacementDownloader()
        self.site.release(101, "1-4", media=dict(WORK, media_id="other"))
        self.site.release(102, "1-4", season=2)
        self.value = self.site.pack(103, "1-4")
        self.release = self.site.groups[-1]["versions"][0]
        name = "Fierce.Sabre.in.the.Snow.S01E01-E04.4K.QHstudio"
        source = "/downloads/Other"
        self.row = self.qb.items[self.value] = dict(hash=self.value, name=name, state="stalledUP",
            tags="动漫, 私人", added_on=1780000000, auto_tmm=False, progress=1, save_path=source + "/",
            content_path=source + "/" + name)
        self.files = self.qb.file_lists[self.value] = [
            dict(f, name=name + "/" + f["name"], progress=1) for f in self.site.files[self.value]]

    def discover(self):
        return manual_pack.discover(self.store, self.sub, self.site, self.qb)

    def tearDown(self):
        self.assertEqual(self.site.issued, [])
        self.assertEqual(self.qb.added, [])
        self.assertEqual(self.qb.events, [])

    def test_selective_pack_from_later_page_retains_all_files_without_adopting_them(self):
        self.files[2].update(priority=0, progress=0)
        self.files[0].update(priority=7)
        self.release.pop("info_hash")  # Read metadata only, never issue a torrent.
        item, = self.discover()
        self.assertEqual(item["episodes"], [1, 2, 4])
        self.assertEqual(item["label"], "1–2、4")
        self.assertEqual((item["selected"], item["total"]), (5, 6))
        self.assertEqual(item["files"], move_guard.files(self.qb, self.value))
        self.assertEqual(item["existing_ids"], [])
        self.assertEqual(item["subscription_id"], self.sid)
        self.assertEqual(item["source"], "/downloads/Other")
        self.assertFalse(self.store.covered(self.sub))
        self.assertEqual(self.store.rows("SELECT * FROM jobs"), [])
        self.files.reverse()
        self.row.update(save_path=PATH, content_path=PATH + "/" + self.row["name"], state="uploading")
        manual_pack.verify(self.store, self.qb, self.row, json.loads(json.dumps(item)))

    def test_hash_and_scope_must_both_match(self):
        self.site.groups[0]["versions"][0]["info_hash"] = self.value
        self.site.groups[1]["versions"][0]["info_hash"] = self.value
        for change in (dict(info_hash="a" * 40), dict(status="pending"), dict(publication_stage="draft"),
                       dict(media_id="other"), dict(release_scope={"season": "2", "episodes": "1-4"}),
                       dict(release_scope={"season": "1", "episodes": "1-3"})):
            with self.subTest(change=change), patch.dict(self.release, change):
                self.assertEqual(self.discover(), [])
        self.site.release(104, "1-3")["info_hash"] = self.value
        self.assertEqual(self.discover(), [])

    def test_hash_alias_matches_once_but_ambiguous_tasks_are_excluded(self):
        alt = "b" * 64
        self.row["infohash_v2"] = alt
        self.qb.items[alt] = self.row
        self.release["info_hash"] = alt.upper()
        item, = self.discover()
        self.assertEqual(item["hash"], self.value)
        self.qb.items["c" * 40] = dict(self.row, hash="c" * 40)
        self.assertEqual(self.discover(), [])

    def test_inconsistent_or_incomplete_catalog_and_qb_metadata_are_not_authority(self):
        self.release.pop("info_hash")
        for change in (dict(media_id="other"), dict(publication_stage="draft"), dict(release_scope="unknown"),
                       dict(release_scope={"season": "1", "episodes": "1-3"}), dict(info_hash="0" * 40)):
            with self.subTest(change=change), patch.dict(self.site.details[103], change):
                self.assertEqual(self.discover(), [])
        self.row["infohash_v1"] = self.row.pop("hash")
        self.assertEqual(self.discover(), [])

    def test_unsafe_qb_task_is_never_offered(self):
        for change in (dict(state="missingFiles"), dict(auto_tmm=True), dict(progress=.9), dict(added_on=None),
                       dict(auto_tmm=None), dict(content_path=None), dict(tags=None),
                       dict(tags="动漫, CoLa-test"), dict(tags="colafollow-01"), dict(content_path="/external"),
                       dict(name="Show.S02"), dict(state="moving"), dict(state="downloading")):
            with self.subTest(change=change), patch.dict(self.row, change):
                self.assertEqual(self.discover(), [])

    def test_no_optimistic_episode_fallback_for_ambiguous_file_lists(self):
        for change in (dict(index=self.files[2]["index"]), dict(index=True), dict(priority=None),
                       dict(progress=0), dict(size=-1), dict(name="x/../../test.mkv"),
                       dict(name=self.row["name"] + "/Test.S02E04.mkv"),
                       dict(name=self.row["name"] + "/Test.S01E02.mkv"),
                       dict(name=self.row["name"] + "/Sample.mkv")):
            with self.subTest(change=change), patch.dict(self.files[1], change):
                self.assertEqual(self.discover(), [])
        with patch.dict(self.files[0], name=self.row["name"] + "/Test.S02E01.ass"):
            self.assertEqual(self.discover(), [])

    def test_previous_manual_coverage_conflicts_only_across_shows_or_seasons(self):
        self.store.write("INSERT INTO manual_episodes VALUES(?,1,1,?)", (self.sub["media_id"], self.value))
        item, = self.discover()
        self.store.write("UPDATE manual_episodes SET season=2")
        with self.assertRaises(Problem):
            manual_pack.verify(self.store, self.qb, self.row, item)
        self.assertEqual(self.discover(), [])

    def test_verify_rechecks_file_indices_sidecars_priorities_and_identity(self):
        item, = self.discover()
        for obj, change in ((self.row, dict(added_on=10)), (self.row, dict(tags="变更")),
                            (self.row, dict(infohash_v2="e" * 64)), (self.files[0], dict(size=42)),
                            (self.files[0], dict(index=12)), (self.files[1], dict(priority=7)),
                            (self.files[1], dict(priority=0))):
            with self.subTest(change=change), patch.dict(obj, change), self.assertRaises(Problem):
                manual_pack.verify(self.store, self.qb, self.row, item)

    def test_only_proven_external_observation_by_this_subscription_is_allowed(self):
        unseen, = self.discover()
        job = self.store.reserve(self.sub, self.release, {1, 2}, self.value, "1–2")
        self.assertEqual(self.discover(), [])
        self.store.write("UPDATE jobs SET state='existing'")
        seen, = self.discover()
        self.assertEqual(seen["existing_ids"], [job["id"]])
        with self.assertRaises(Problem):
            manual_pack.verify(self.store, self.qb, self.row, unseen)
        with patch.dict(self.files[4], priority=0):
            self.assertEqual(self.discover(), [])
        self.store.write("UPDATE jobs SET tried=1")
        with self.assertRaises(Problem):
            manual_pack.verify(self.store, self.qb, self.row, seen)
        self.store.write("UPDATE jobs SET tried=0")
        self.store.write("UPDATE cleanup_files SET owner_tag='cola-legacy'")
        self.assertEqual(self.discover(), [])
        self.store.write("DELETE FROM cleanup_files")
        self.assertEqual(self.discover(), [])

    def test_cross_subscription_pending_replacements_and_moves_are_not_manual(self):
        other = self.store.add_sub(WORK, 2, 1, [], PATH)
        other_sub = self.store.current(other)
        alt = "b" * 64
        self.row["infohash_v2"] = alt
        plan = json.dumps({"tasks": [{"hash": self.value}]})
        self.store.write("INSERT INTO subscription_moves VALUES(?, ?, ?, 'moving', 1, 0, '')",
                         (self.sid, PATH, plan))
        item, = self.discover()
        manual_pack.verify(self.store, self.qb, self.row, item)
        self.store.write("UPDATE subscription_moves SET subscription_id=?, state='failed'", (other,))
        self.assertEqual(self.discover(), [])
        self.store.write("DELETE FROM subscription_moves")
        self.store.write("INSERT INTO pack_pending(hash,subscription_id,tag,manifest,downloader) VALUES(?,?,'','','')",
                         (alt, other))
        self.assertEqual(self.discover(), [])
        self.store.write("DELETE FROM pack_pending")
        self.store.reserve(other_sub, self.release, {1}, "d" * 40, "1")
        self.store.write("UPDATE jobs SET replacement_json=?", (json.dumps({"new_hash": alt}),))
        self.assertEqual(self.discover(), [])
        self.store.write("UPDATE jobs SET replacement_json='',state='existing',hash=?", (alt,))
        self.assertEqual(self.discover(), [])
