"""Offline OCR decisions and subtitle-queue routing, with no NAS or API calls."""
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from app.clients import Problem
from app.state import Store
from app.subtitles import config, hardsubs, media
from app.subtitles.service import Subtitles

if __package__:
    from .test_subtitles import ITEM, NAME, QB, SUB
else:
    from test_subtitles import ITEM, NAME, QB, SUB


LINES = ["我们明天再出发", "我去车站等你", "别忘了带上雨伞"]


class FrameSamplingTests(unittest.TestCase):
    def test_blank_frame_skips_ocr_and_invalid_frame_is_a_failure(self):
        with patch.object(hardsubs.subprocess, "check_output", return_value=bytes(90 * hardsubs.WIDTH)) as run:
            self.assertEqual(hardsubs.sample(8, 300), [])
            run.assert_called_once()
            run.return_value = b""
            with self.assertRaises(Problem):
                hardsubs.sample(8, 300)

    def test_centered_strokes_feed_ocr_and_only_confident_chinese_counts(self):
        blank = bytes(hardsubs.WIDTH)
        strokes = (b"\xff\xff\x00\x00" * 40).center(hardsubs.WIDTH, b"\x00")
        frame = blank * 32 + strokes * 26 + blank * 32
        tsv = ("level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
               "5\t1\t1\t1\t1\t1\t0\t0\t60\t20\t96.3\t開門吧\n"
               "5\t1\t1\t1\t1\t2\t60\t0\t40\t20\t99.0\tTest\n"
               "5\t1\t1\t1\t1\t3\t100\t0\t60\t20\t12.0\t中文字幕\n").encode()
        with patch.object(hardsubs.subprocess, "check_output", side_effect=[frame, tsv]) as run:
            (line, y), = hardsubs.sample(8, 300)
        self.assertEqual(line, "開門吧")
        self.assertAlmostEqual(y, .5, delta=.1)
        decode, ocr = run.call_args_list
        args = decode.args[0]
        self.assertEqual(args[args.index("-protocol_whitelist") + 1], "file")
        self.assertEqual(decode.kwargs["pass_fds"], (8,))
        self.assertIn("-sn", args)
        self.assertIn("chi_sim+chi_tra", ocr.args[0])
        self.assertTrue(ocr.kwargs["input"].startswith(b"P5\n"))
        for call in (decode, ocr):
            self.assertGreater(call.kwargs["timeout"], 0)
        with patch.object(hardsubs.subprocess, "check_output", return_value=tsv):
            self.assertEqual(list(hardsubs.recognize(b"image")), [])  # Far left, outside the dialogue area.
        with patch.object(hardsubs.subprocess, "check_output", return_value=b"invalid output"):
            with self.assertRaises(Problem):
                list(hardsubs.recognize(b"image"))


class HardSubtitleDetectionTests(unittest.TestCase):
    def setUp(self):
        self.available = self.enterContext(patch.object(hardsubs, "available", return_value=True))
        self.sample = self.enterContext(patch.object(hardsubs, "sample", return_value=[]))

    def detect(self, frames):
        frames = iter(frames)
        self.sample.side_effect = lambda fd, sec: next(frames, [])
        return hardsubs.detect(8, 1200)

    def test_changing_lines_at_same_height_across_frames(self):
        note = self.detect([[], [(LINES[0], .25)], [(LINES[1], .26)], [], [(LINES[2], .25)]])
        self.assertIn("已有中文硬字幕", note)
        times = {call.args[1] for call in self.sample.call_args_list}
        self.assertGreaterEqual(len(times), 3)
        self.assertTrue(all(0 < sec < 1200 for sec in times))
        for line in LINES:
            self.assertNotIn(line, note)

    def test_several_lines_in_one_frame_are_one_observation(self):
        self.assertIn("待确认", self.detect([[(line, .25) for line in LINES]]))

    def test_stationary_watermark_is_not_changing_dialogue(self):
        self.sample.return_value = [("本地视频频道", .32)]
        self.assertIn("待确认", hardsubs.detect(8, 1200))

    def test_watermark_with_small_ocr_errors_does_not_count_as_dialogue(self):
        frames = [[(text, .72)] for text in ("本地视频频道", "本地视频道", "本地视颁频道")]
        self.assertIn("待确认", self.detect(frames))

    def test_intermittent_read_error_allows_confirmation_but_never_absence(self):
        self.sample.side_effect = [Problem("超时"), *[[(line, .72)] for line in LINES]]
        self.assertIn("已有中文硬字幕", hardsubs.detect(8, 1200))
        self.sample.side_effect = [Problem("超时"), *[[] for _ in range(hardsubs.SAMPLES-1)]]
        self.assertIn("待确认", hardsubs.detect(8, 1200))

    def test_two_distinct_lines_are_not_enough(self):
        self.assertIn("待确认", self.detect([[(LINES[0], .25)], [(LINES[1], .25)]]))

    def test_scattered_scene_text_requires_confirmation(self):
        frames = [[(line, y)] for line, y in zip(LINES, (.13, .5, .87))]
        self.assertIn("待确认", self.detect(frames))

    def test_no_detected_lines(self):
        self.assertEqual(hardsubs.detect(8, 1200), "")
        self.assertGreater(self.sample.call_count, 0)

    def test_missing_engine_does_not_count_as_no_subtitles(self):
        self.available.return_value = False
        self.assertIn("待确认", hardsubs.detect(8, 1200))
        self.sample.assert_not_called()

    def test_failed_samples_do_not_count_as_no_subtitles(self):
        self.sample.side_effect = Problem("抽样超时")
        self.assertIn("待确认", hardsubs.detect(8, 1200))

    def test_overall_timeout_stops_sampling_and_requires_review(self):
        with patch.object(hardsubs.time, "monotonic", side_effect=[0, 1, 900]):
            self.assertIn("待确认", hardsubs.detect(8, 1200))
        self.sample.assert_called_once()


class HardSubtitleQueueTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.video = root / "tv" / (NAME + ".mkv")
        self.video.parent.mkdir()
        self.video.write_bytes(b"video!")
        self.sidecar = self.video.with_suffix(".zh-CN.srt")
        self.enterContext(patch.dict(os.environ, COLA_SUBTITLE_MEDIA_ROOT=str(root),
                                     COLA_SUBTITLE_QB_ROOT="/downloads"))
        self.enterContext(patch.object(config, "environment", return_value=""))
        self.enterContext(patch.object(config, "ready", return_value=True))
        self.enterContext(patch.object(hardsubs, "available", return_value=True))
        self.inspect = self.enterContext(patch.object(media, "inspect", return_value=(1200, [], "")))
        self.reference = self.enterContext(patch.object(media, "reference", return_value=[]))
        self.detect = self.enterContext(patch.object(hardsubs, "detect", return_value=""))
        store = Store(root / "state")
        store.save_config({"qb_url": "http://offline"})
        self.service = Subtitles(store, lambda _: QB(), threading.RLock())
        self.search = self.enterContext(patch.object(self.service.providers, "search", return_value=[]))
        self.download = self.enterContext(patch.object(self.service.providers, "download"))
        self.service.action("save", dict(enabled=True, external=True, assrt="offline", sources=["assrt"]))
        self.assertEqual(self.service.enqueue(config.load(store)), 1)

    def work(self):
        self.assertTrue(self.service.work())
        task, = self.service.action("list", {})["tasks"]
        self.assertEqual(self.video.read_bytes(), b"video!")
        return task

    def test_detected_hardsubs_stop_before_reference_and_provider(self):
        self.detect.return_value = "已有中文硬字幕"
        task = self.work()
        self.assertEqual(task["state"], "exists", task)
        self.assertIn("硬字幕", task["message"])
        self.assertIsNone(task["due"])
        self.detect.assert_called_once()
        self.reference.assert_not_called()
        self.search.assert_not_called()
        self.download.assert_not_called()
        self.assertFalse(self.sidecar.exists())

    def test_manual_search_bypasses_uncertain_ocr(self):
        self.detect.return_value = "硬字幕检测待确认"
        task = self.work()
        self.assertEqual(task["state"], "review", task)
        self.assertIsNone(task["due"])
        self.search.assert_not_called()
        self.service.action("search", {"task": task["id"]})
        self.assertEqual(self.work()["state"], "missing")
        self.detect.assert_called_once()
        self.search.assert_called_once()
        self.assertFalse(self.sidecar.exists())

    def test_force_scan_of_confirmed_hardsubs_only_proposes_candidates(self):
        self.inspect.return_value = (20, [], "")
        self.detect.return_value = "已有中文硬字幕"
        task = self.work()
        self.assertEqual(task["state"], "exists")
        self.service.action("scan", {"jobs": [task["job"]], "force": True})
        self.search.return_value = [ITEM]
        self.download.return_value = SUB
        task = self.work()
        self.assertEqual(task["state"], "review", task)
        self.assertGreaterEqual(task["choices"][0]["score"], 85)
        self.detect.assert_called_once()
        self.search.assert_called_once()
        self.assertFalse(self.sidecar.exists())

    def test_existing_track_skips_ocr(self):
        self.inspect.return_value = (1200, [], "已有内封中文")
        self.assertEqual(self.work()["state"], "exists")
        self.detect.assert_not_called()
        self.search.assert_not_called()

    def test_external_chinese_skips_probe_and_ocr(self):
        self.sidecar.write_bytes(SUB)
        self.assertEqual(self.work()["state"], "exists")
        self.inspect.assert_not_called()
        self.detect.assert_not_called()
        self.search.assert_not_called()
        self.assertEqual(self.sidecar.read_bytes(), SUB)

    def test_disabled_detection_preserves_subtitle_search(self):
        self.service.action("save", {"hardsub": False})
        self.assertFalse(self.service.settings()["hardsub"])
        self.assertEqual(self.work()["state"], "missing")
        self.detect.assert_not_called()
        self.search.assert_called_once()

    def test_detection_defaults_on_and_requires_a_boolean(self):
        self.assertIs(self.service.settings()["hardsub"], True)
        for value in (0, 1, "false", None):
            with self.subTest(value=value), self.assertRaises(Problem):
                self.service.action("save", {"hardsub": value})
        self.assertIs(self.service.settings()["hardsub"], True)

    def test_no_evidence_allows_retry_without_decoding_twice(self):
        task = self.work()
        self.assertEqual(task["state"], "missing")
        self.assertIsNotNone(task["due"])
        with patch("app.subtitles.service.time.time", return_value=task["due"] + 1):
            self.assertEqual(self.work()["state"], "missing")
        self.detect.assert_called_once()
        self.assertEqual(self.search.call_count, 2)

    def test_local_recheck_never_searches_writes_or_schedules_a_provider_retry(self):
        self.detect.return_value = "已有中文硬字幕"
        task = self.work()
        self.detect.return_value = ""
        for _ in range(2):
            self.service.action("check", {"task": task["id"], "force": True})
            task = self.work()
            self.assertEqual(task["state"], "missing")
            self.assertIsNone(task["due"])
        self.assertEqual(self.detect.call_count, 3)
        self.reference.assert_not_called()
        self.search.assert_not_called()
        self.assertFalse(self.sidecar.exists())

    def test_local_recheck_does_not_replace_a_pending_retry(self):
        task = self.work()
        with self.assertRaises(Problem):
            self.service.action("check", {"task": task["id"]})
        self.assertEqual(self.service.listing({})["tasks"][0]["due"], task["due"])

    def test_retry_resamples_same_size_video_after_mtime_changes(self):
        task = self.work()
        self.assertEqual(task["state"], "missing")
        info = self.video.stat()
        os.utime(self.video, ns=(info.st_atime_ns, info.st_mtime_ns + 5_000_000_000))
        self.detect.return_value = "已有中文硬字幕"
        with patch("app.subtitles.service.time.time", return_value=task["due"] + 1):
            self.assertEqual(self.work()["state"], "exists")
        self.assertEqual(self.detect.call_count, 2)
        self.search.assert_called_once()
