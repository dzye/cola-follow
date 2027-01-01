import hashlib
import unittest

from bep52_fixture import metadata
from test_sources import encode

from cola2.legacy.clients import Problem
from cola2.legacy.source_audit import read_manifest
from cola2.packs import matches_task
from cola2.storage import verify_bytes


class FileTree(unittest.TestCase):
    def test_identity_and_alignment(self):
        for hybrid in (False, True):
            for single in (False, True):
                meta = metadata(hybrid, single)
                data = encode(meta[b"info"])
                full = hashlib.sha256(data).hexdigest()
                v1 = hashlib.sha1(data).hexdigest() if hybrid else ""
                report = read_manifest(encode(meta), 1)
                self.assertEqual(report["hash"], full[:40])
                self.assertEqual(report["size"], 30 if single else 54)
                self.assertEqual(report["count"], 1 if single else 3)
                self.assertEqual(report["single_file"], single)
                row = dict(hash=full[:40], infohash_v2=full, infohash_v1=v1)
                self.assertTrue(matches_task(row, report, report))
                row["infohash_v2"] = full[:40] + "f" * 24
                self.assertFalse(matches_task(row, report, report))

    def test_hybrid_disagreement(self):
        for change in ("path", "size", "order", "gap", "padding", "pieces", "missing"):
            with self.subTest(change=change):
                meta = metadata(True)
                info = meta[b"info"]
                files = info[b"files"]
                if change == "path":
                    files[0][b"path"] = [b"other.flac"]
                elif change == "size":
                    files[0][b"length"] += 1
                elif change == "order":
                    files[0], files[2] = files[2], files[0]
                elif change == "gap":
                    del files[1]
                elif change == "padding":
                    files[1][b"length"] -= 1
                elif change == "pieces":
                    info[b"pieces"] = b"x" * 20
                else:
                    del info[b"files"]
                with self.assertRaises(Problem):
                    read_manifest(encode(meta), 1)

    def test_legacy_cleanup_cannot_use_v1_offsets_for_v2(self):
        for hybrid in (True, False):
            with self.assertRaisesRegex(Problem, "已保留"):
                verify_bytes(None, [], metadata(hybrid)[b"info"])

    def test_invalid_tree(self):
        for field, value in [
            (b"private", 0),
            (b"meta version", 3),
            (b"piece length", 17000),
            (b"file tree", {}),
            (b"file tree", {b"..": {}}),
            (b"file tree", {b"x": {b"": {b"length": 1, b"attr": b"l"}}}),
        ]:
            meta = metadata()
            meta[b"info"][field] = value
            with self.assertRaises(Problem):
                read_manifest(encode(meta), 1)

    def test_layers(self):
        meta = metadata(single=True)
        info = meta[b"info"]
        info[b"piece length"] = 32768
        leaf = info[b"file tree"][b"track.flac"][b""]
        leaf[b"length"] = 65537

        def h(b):
            return hashlib.sha256(b).digest()

        a, b, c = h(b"a"), h(b"b"), h(b"c")
        root = h(h(a + b) + h(c + h(bytes(64))))
        leaf[b"pieces root"] = root
        meta[b"piece layers"] = {root: a + b + c}
        self.assertEqual(read_manifest(encode(meta), 1)["pieces"], 3)
        for layers in [{}, {root: b + a + c}, {root: a + b}, {root: a + b + c, a: b}]:
            meta[b"piece layers"] = layers
            with self.assertRaises(Problem):
                read_manifest(encode(meta), 1)
