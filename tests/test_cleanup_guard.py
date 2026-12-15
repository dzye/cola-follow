import hashlib
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from app import cleanup_guard as guard
from app.clients import Problem


def encode(value):
    if isinstance(value, int):
        return b"i%d" % value + b"e"
    if isinstance(value, dict):
        return b"d" + b"".join(encode(k) + encode(v) for k, v in sorted(value.items())) + b"e"
    if isinstance(value, list):
        return b"l" + b"".join(encode(v) for v in value) + b"e"
    return str(len(value)).encode() + b":" + value


class TestCleanupGuard(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.dir = self.root / "Sample"
        self.dir.mkdir()
        self.name = "Sample - S01E01.mkv"
        self.file = self.dir / self.name
        self.data = b"a" * 16384 + b"end"
        self.pieces = hashlib.sha1(self.data[:16384]).digest() + hashlib.sha1(self.data[16384:]).digest()
        self.info = {b"name": b"first.mkv", b"length": len(self.data),
                     b"piece length": 16384, b"pieces": self.pieces}
        self.torrent = encode({b"info": self.info})
        self.hash = hashlib.sha1(encode(self.info)).hexdigest()
        self.tag = "cola-" + "2" * 32
        self.save = "/downloads/Sample"
        self.job = dict(save_path=self.save, actual_path=self.save, state="sent", hash=self.hash,
                        source_name="first.mkv", title="Sample", label="1", season=1)
        self.row = dict(hash=self.hash, state="stalledUP", progress=1, save_path=self.save,
                        content_path=self.save + "/" + self.name, tags="user, " + self.tag,
                        completion_on=int(time.time()) - 100, added_on=int(time.time()) - 200,
                        seeding_time=3600, total_size=len(self.data))
        self.rows = [self.row]
        self.manifest = {self.hash: [dict(name=self.name, size=len(self.data), progress=1)]}
        config = patch.dict(os.environ, COLA_MEDIA_ROOT=str(self.root), COLA_QB_ROOT="/downloads")
        config.start()
        self.addCleanup(config.stop)

    def all_for_cleanup(self):
        return self.rows

    def files(self, h):
        return self.manifest[h]

    def find(self, h):
        return self.row if h == self.hash else None

    def inspect(self, snapshot=None):
        return guard.inspect_target(self, self.job, self.tag, 1, snapshot)

    def test_unsafe_paths_and_missing_mapping(self):
        self.assertTrue(guard.ready()[0])
        self.assertEqual(guard.media_path(self.save + "/future"), self.dir / "future")
        for value in ("", "/", "/downloads", "/downloads2/A", "downloads/A", "/downloads//A",
                      "/downloads/./A", "/downloads/../A", "/downloads/A\\B", "/downloads/A\0"):
            with self.subTest(value=value), self.assertRaises(Problem):
                guard.media_path(value)
        with patch.dict(os.environ, COLA_MEDIA_ROOT=""):
            self.assertFalse(guard.ready()[0])
            with self.assertRaises(Problem):
                guard.media_path(self.save)
        (self.root / "Link").symlink_to(self.dir)
        with self.assertRaises(Problem):
            guard.media_path("/downloads/Link/else")
        with patch.dict(os.environ, COLA_MEDIA_ROOT=str(self.root / "Link")):
            self.assertFalse(guard.ready()[0])

    def test_candidate_prevents_data_adoption_and_checks_piece_proof(self):
        self.assertEqual(guard.proof(self.torrent), (16384, hashlib.sha256(self.pieces).hexdigest()))
        self.assertEqual(guard.candidate(self.torrent, self.save, self.job), "first.mkv")
        for name in ("first.mkv", "FIRST.mkv", self.name, self.name + ".!qB"):
            file = self.dir / name
            file.write_bytes(self.data)
            with self.subTest(name=name), self.assertRaises(Problem):
                guard.candidate(self.torrent, self.save, self.job)
            self.assertEqual(file.read_bytes(), self.data)
            file.unlink()

    def test_malformed_or_ambiguous_torrents(self):
        for data in (b"d", b"d4:infode4:infodee", self.torrent + b"e", b"d1:xi42ee"):
            with self.assertRaises(Problem):
                guard.candidate(data, self.save)
        for change in ({b"name": b"../x.mkv"}, {b"name": b"file.txt"}, {b"name": b"/a.mp4"},
                       {b"name.utf-8": b"other.mkv"}, {b"attr": b"l"}, {b"pieces": b"123"},
                       {b"file tree": {}}, {b"piece length": 0}, {b"files": []}):
            with self.subTest(change=change), self.assertRaises(Problem):
                guard.candidate(encode({b"info": self.info | change}), self.save)
        info = self.info.copy()
        entry = {b"length": info.pop(b"length"), b"path": [b"one.mp4"]}
        info[b"files"] = [entry]
        self.assertEqual(guard.candidate(encode({b"info": info}), self.save), "one.mp4")
        info[b"files"].append({b"length": 1, b"path": [b"one.srt"]})
        with self.assertRaises(Problem):
            guard.candidate(encode({b"info": info}), self.save)

    def test_stable_snapshot_and_real_disappearance(self):
        self.file.write_bytes(self.data)
        snapshot = json.loads(json.dumps(self.inspect()))
        self.assertEqual(self.inspect(snapshot), snapshot)
        self.assertEqual(snapshot["size"], len(self.data))
        self.assertFalse(guard.missing(self.save, snapshot))
        self.assertGreater(guard.free_bytes(self.save), 0)
        self.file.unlink()
        self.assertTrue(guard.missing(self.save, snapshot))
        self.dir.rename(self.root / "moved")
        self.dir.mkdir()
        with self.assertRaises(Problem):
            guard.missing(self.save, snapshot)
        with patch.dict(os.environ, COLA_MEDIA_ROOT=str(self.root / "gone")):
            with self.assertRaises(Problem):
                guard.missing(self.save, snapshot)

    def test_legacy_preview_has_no_deletion_authority(self):
        self.assertEqual(guard.source_name(self.torrent), "first.mkv")
        self.file.write_bytes(self.data)
        with self.assertRaises(Problem):
            guard.legacy_snapshot(self, self.job)
        self.row["tags"] = "unrelated"
        snapshot = guard.legacy_snapshot(self, self.job)
        for tag in (None, "", self.tag):
            with self.subTest(tag=tag), self.assertRaises(Problem):
                guard.inspect_target(self, self.job, tag, 0, snapshot)
        self.row["tags"] = self.tag
        self.assertEqual(self.inspect(snapshot), snapshot)
        self.row["tags"] += ", cola-other"
        with self.assertRaises(Problem):
            self.inspect(snapshot)
        self.row["tags"] = ""
        self.job["state"] = "existing"
        with self.assertRaises(Problem):
            guard.legacy_snapshot(self, self.job)

    def test_link_and_replacement_detection(self):
        other = self.dir / "other.mkv"
        other.write_bytes(self.data)
        self.file.symlink_to(other)
        with self.assertRaises(Problem):
            self.inspect()
        self.file.unlink()
        os.link(other, self.file)
        with self.assertRaises(Problem):
            self.inspect()
        self.file.unlink()
        self.file.write_bytes(self.data)
        snapshot = self.inspect()
        other.replace(self.file)
        with self.assertRaises(Problem):
            self.inspect(snapshot)

    def test_qb_changes_and_uncertain_states_block_deletion(self):
        self.file.write_bytes(self.data)
        snapshot = self.inspect()
        for change in (dict(label="1–2"), dict(state="existing"), dict(prepare_new=1),
                       dict(replacement_json="{}"), dict(hash="all"), dict(actual_path="/elsewhere")):
            with self.subTest(change=change), patch.dict(self.job, change), self.assertRaises(Problem):
                self.inspect()
        for change in (dict(tags=self.tag + "x"), dict(state="moving"), dict(state="error"), dict(progress=.5),
                       dict(save_path="/downloads/unrelated"), dict(content_path="/downloads/unrelated/a.mkv"),
                       dict(added_on=self.row["added_on"] - 1), dict(completion_on=-1), dict(seeding_time=3599)):
            with self.subTest(change=change), patch.dict(self.row, change), self.assertRaises(Problem):
                self.inspect(snapshot)
        self.manifest[self.hash].append(dict(name="subtitle.ass", size=100, progress=1))
        with self.assertRaises(Problem):
            self.inspect()

    def test_other_torrent_shared_path_even_when_parent_differs(self):
        self.file.write_bytes(self.data)
        other = "b" * 40
        row = dict(hash=other, save_path="/downloads", tags="")
        self.rows.append(row)
        self.manifest[other] = [dict(name="Sample/" + self.name.upper())]
        with self.assertRaises(Problem):
            self.inspect()
        self.manifest[other] = [dict(name="Different/file.mkv")]
        self.inspect()
        row.update(tags=self.tag)
        with self.assertRaises(Problem):
            self.inspect()
        row.clear()
        with self.assertRaises(Problem):
            self.inspect()

    def test_directory_alias_cannot_hide_shared_file(self):
        self.file.write_bytes(self.data)
        (self.root / "Alias").symlink_to(self.dir)
        self.rows.append(dict(hash="f" * 40, save_path="/downloads/Alias", tags=""))
        with self.assertRaisesRegex(Problem, "符号链接"):
            self.inspect()
