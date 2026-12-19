import hashlib
import io
import unittest

from app.clients import Problem
from app.pack_meta import manifest, match_files, selected_episodes, verify_pack_content


def encode(value):
    if isinstance(value, bytes):
        return str(len(value)).encode() + b":" + value
    if isinstance(value, int):
        return b"i" + str(value).encode() + b"e"
    if isinstance(value, list):
        return b"l" + b"".join(map(encode, value)) + b"e"
    return b"d" + b"".join(encode(k) + encode(v) for k, v in sorted(value.items())) + b"e"


def file(name, size=100):
    return {b"path": name.encode().split(b"/"), b"length": size}


def torrent(*files, root=b"Series.S01", extra=None):
    return encode({b"info": {b"name": root, b"files": list(files), **(extra or {})}})


def hashes(data, length):
    return {b"piece length": length,
            b"pieces": b"".join(hashlib.sha1(data[i:i + length]).digest() for i in range(0, len(data), length))}


class PackMetaTests(unittest.TestCase):
    def test_file_order_includes_sidecars(self):
        data = torrent(file("剧集/Series.S01E03.2160p.WEB-DL.MKV", 40), file("cover.jpg", 2),
                       file("剧集/Series.E01.ass", 3), file("剧集/Series.E01.mp4", 20),
                       file("剧集/剧名 第02集.mkv", 30))
        self.assertEqual(manifest(data, 1, {1, 2, 3}), [
            {"name": "剧集/Series.S01E03.2160p.WEB-DL.MKV", "size": 40, "episode": 3},
            {"name": "cover.jpg", "size": 2, "episode": None},
            {"name": "剧集/Series.E01.ass", "size": 3, "episode": None},
            {"name": "剧集/Series.E01.mp4", "size": 20, "episode": 1},
            {"name": "剧集/剧名 第02集.mkv", "size": 30, "episode": 2},
        ])

    def test_episode_labels_including_anime(self):
        names = ["S01.EP01.1080p.mkv", "动漫 [02] [1080P].mkv", "03.mp4", "第04話.ts",
                 "Season 01/第05集.m2ts", "Title.S01E203 2020 2160p BILI WEB-DL H.265.mkv"]
        episodes = [1, 2, 3, 4, 5, 203]
        rows = manifest(torrent(*map(file, names)), 1, set(episodes))
        self.assertEqual([r["episode"] for r in rows], episodes)

    def test_ambiguous_or_incomplete(self):
        for name in ("S01E01E02.mkv", "E01-02.mp4", "S01E01–02.mp4", "E1+E2.mkv", "第1集、2集.mkv",
                     "E01.5.mkv", "E01 [02].mkv", "S01E01 第01集.mkv", "[01][02].mkv",
                     "trailer.E01.mkv", "E01/unknown.mkv", "Show.01.1080p.mkv", "2025.mkv",
                     "02-E01.mkv", "S01-02/E01.mkv", "第1-2季/E01.mkv", "S02E01.mkv",
                     "第二季/E01.mkv", "Season 02/01.mkv", "第2季/第1集.mkv"):
            with self.subTest(name=name), self.assertRaises(Problem):
                manifest(torrent(file(name)), 1, {1})
        for names in (["E01.mkv"], ["E01.mp4", "E03.mp4"], ["E01.mkv", "E02.mkv", "E01.mp4"],
                      ["E01.mkv", "E02.mkv", "sample.avi"], ["cover.jpg"]):
            with self.subTest(names=names), self.assertRaises(Problem):
                manifest(torrent(*map(file, names)), 1, {1, 2})
        with self.assertRaises(Problem):
            manifest(torrent(file("01.mkv"), root=b"Series.S02"), 1, {1})

    def test_paths_and_links(self):
        for path in ("../E01.mkv", "/E01.mkv", "a//E01.mkv", "a/./E01.mkv", "C:/E01.mkv",
                     "..\\E01.mkv", "\0/E01.mkv", ".unwanted/E01.mkv", "a\u202e/E01.mkv",
                     "dir/.pad/E01.mkv", "_____padding_file_1_E01.mkv"):
            with self.subTest(path=path), self.assertRaises(Problem):
                manifest(torrent(file(path)), 1, {1})
        for extra in ({b"symlink path": [b"name"]}, {b"hardlink path": [b"name"]}, {b"attr": b"l"},
                      {b"attr": b"p"}, {b"path.utf-8": [b"other"]}, {b"path": [b"\xff"]},
                      {b"length": 0}, {b"length": -5}, {b"path": [b"dir/E01.mkv"]}):
            with self.subTest(extra=extra), self.assertRaises(Problem):
                manifest(torrent({**file("E01.mkv"), **extra}), 1, {1})
        for path in ("E01.mkv", "e01.MKV", "e01.mkv/cover.jpg"):
            with self.subTest(path=path), self.assertRaises(Problem):
                manifest(torrent(file("E01.mkv"), file(path)), 1, {1})
        with self.assertRaises(Problem):
            manifest(torrent(file("E01.mkv"), root=b".."), 1, {1})

    def test_malformed_or_unsupported_metadata(self):
        good = torrent(file("01.mkv"))
        for data in (b"", good + b"e", good[:-1], b"d4:infode4:infodee", good.replace(b"i100e", b"i0100e"),
                     b"l" * 40 + b"e" * 40, b"l" + b"0:" * 200001 + b"e",
                     torrent(file("01.mkv"), extra={b"file tree": {}}), torrent(file("01.mkv"), extra={b"length": 1})):
            with self.subTest(size=len(data)), self.assertRaises(Problem):
                manifest(data, 1, {1})

    def test_padding_hidden_and_real_indexes_reordered(self):
        pad = {**file(".pad/16384", 16384), b"attr": b"p"}
        data = torrent(file("01.mkv"), pad, file("02.mkv"), pad, file("cover.png", 12))
        entries = manifest(data, 1, {1, 2})
        self.assertEqual(len(entries), 3)
        files = [{"index": 2, "size": 100, "name": "02.mkv"},
                 {"index": 4, "size": 12, "name": "cover.png"},
                 {"index": 0, "size": 100, "name": "01.mkv"}]
        self.assertEqual(match_files(entries, files), [dict(e, index=i) for e, i in zip(entries, (0, 2, 4))])

    def test_qb_common_root_and_temporary_paths(self):
        entries = manifest(torrent(file("Season 1/01.mkv"), file("Season 1/02.mkv")), 1, {1, 2})
        files = [{"index": 1, "size": 100, "name": "Series/Season 1/.unwanted/02.mkv.!qB"},
                 {"index": 0, "size": 100, "name": "Series/Season 1/01.mkv.!qB"}]
        self.assertEqual(match_files(entries, files), [dict(files[1], episode=1), dict(files[0], episode=2)])

    def test_qb_requires_exact_bijection(self):
        entries = manifest(torrent(file("01.mkv"), file("02.mkv")), 1, {1, 2})
        first = {"index": 0, "size": 100, "name": "root/01.mkv"}
        second = {"index": 1, "size": 100, "name": "root/02.mkv"}
        with self.assertRaises(Problem):
            match_files([entries[0], entries[0]], [first, second])
        for override in ({"index": 0}, {"index": -1}, {"index": True}, {"index": None}, {"size": 99},
                         {"name": "root/01.mkv.!qB"}, {"name": "root/03.mkv"}, {"name": "02.mkv"},
                         {"name": "root/sub/02.mkv"}, {"name": "other/02.mkv"}, {"name": "../02.mkv"}):
            with self.subTest(override=override), self.assertRaises(Problem):
                match_files(entries, [first, dict(second, **override)])
        for files in ([first], [first, second, dict(second, name="cover.png", index=2)]):
            with self.assertRaises(Problem):
                match_files(entries, files)

    def test_piece_proof_accounts_for_padding_shared_and_last_short_pieces(self):
        # Four-byte v1 pieces: [x00a] [bcde] [fghi] [jABC] [DEFG] [HI]
        one, two = b"abcdefghij", b"ABCDEFGHI"
        contents = b"x\0\0" + one + two
        data = torrent(file("cover.jpg", 1), {**file(".pad/2", 2), b"attr": b"p"},
                       file("01.mkv", len(one)), file("02.mkv", len(two)), extra=hashes(contents, 4))
        rows = manifest(data, 1, {1, 2})
        files = [dict(name=e["name"], size=e["size"], index=i) for i, e in enumerate(rows)]
        cover, first, second = match_files(rows, files)
        self.assertNotIn("proof", cover)
        self.assertEqual((first["proof"]["start"], first["proof"]["stop"]), (1, 9))
        self.assertEqual((second["proof"]["start"], second["proof"]["stop"]), (3, 9))
        for entry, content in ((first, one), (second, two)):
            self.assertEqual(verify_pack_content(entry, io.BytesIO(content)), hashlib.sha256(content).hexdigest())
        for entry, content in ((first, b"aBcdefghij"), (first, b"abcdefghIj"), (second, b"ABCDEFGHx"),
                               (first, one[:-1]), (first, one + b"k")):
            with self.subTest(content=content), self.assertRaises(Problem):
                verify_pack_content(entry, io.BytesIO(content))
        # The first shared byte is covered by the whole-file fingerprint for subsequent checks.
        changed = verify_pack_content(first, io.BytesIO(b"Xbcdefghij"))
        self.assertNotEqual(changed, hashlib.sha256(one).hexdigest())

    def test_missing_proof_and_no_contained_piece_never_allow_cleanup(self):
        for extra in (None, hashes(b"abcdef", 4), hashes(b"wrong count", 4)):
            data = torrent(file("01.mkv", 3), file("02.mkv", 3), extra=extra)
            first, last = manifest(data, 1, {1, 2})
            self.assertNotIn("proof", first)
            with self.assertRaises(Problem):
                verify_pack_content(first, io.BytesIO(b"abc"))
            if extra == hashes(b"abcdef", 4):
                self.assertEqual(verify_pack_content(last, io.BytesIO(b"def")), hashlib.sha256(b"def").hexdigest())
            else:
                with self.assertRaises(Problem):
                    verify_pack_content(last, io.BytesIO(b"def"))

    def test_external_selection_counts_priority_and_completed_only(self):
        files = [{"name": "Series/E01.mkv", "priority": 1, "progress": 0},
                 {"name": "Series/.unwanted/E02.mkv.!qB", "priority": 0, "progress": 0.03},
                 {"name": "Series/E03.mkv", "priority": 0, "progress": 1},
                 {"name": "Series/E02.ass", "priority": 1, "progress": 1}]
        declared = {1, 2, 3}
        self.assertEqual(selected_episodes(files, 1, declared), {1, 3})
        for bad in (None, [], files[1:], files + [files[1]],
                    [*files, {"name": "other.mkv", "priority": 0, "progress": 0}]):
            self.assertEqual(selected_episodes(bad, 1, declared), declared)
        for change in ({"priority": None}, {"priority": False}, {"progress": None},
                       {"name": "S02E02.mp4"}, {"name": "../E02.mp4"}):
            files2 = [files[0], dict(files[1], **change), files[2]]
            self.assertEqual(selected_episodes(files2, 1, declared), declared)


if __name__ == "__main__":
    unittest.main()
