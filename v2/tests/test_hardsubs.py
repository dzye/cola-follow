"""Offline regression cases for OCR geometry and conservative routing."""

import unittest
from unittest.mock import patch

from cola2.legacy.subtitles import hardsubs as h


class HardSubtitles(unittest.TestCase):
    def read(self, boxes, *, left=0, sparse=False):
        tsv = "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
        for n, (x, y, w, height, confidence, text) in enumerate(boxes):
            tsv += (
                f"5\t1\t1\t1\t1\t{n}\t{x}\t{y}\t{w}\t{height}\t{confidence}\t{text}\n"
            )
        with patch.object(h.subprocess, "check_output", return_value=tsv.encode()):
            return list(h.recognize(b"", left=left, sparse=sparse))

    def test_scattered_three_high_confidence_boxes(self):
        # Reproduced geometry from sample 28. Synthetic characters only.
        boxes = [
            (216, 0, 24, 45, 90, "甲"),
            (399, 0, 45, 45, 85, "乙"),
            (444, 0, 27, 45, 96, "丙"),
        ]
        self.assertFalse(self.read(boxes, left=280))
        self.assertFalse(
            self.read(
                [(530, 0, 20, 20, 90, "甲"), (550, 35, 40, 20, 90, "乙丙")], sparse=True
            )
        )

    def test_adjacent_strong_phrase_survives_unrelated_boxes(self):
        boxes = [
            (20, 1, 20, 22, 89, "甲"),
            (590, 2, 20, 21, 80, "我"),
            (620, 1, 44, 22, 86, "來了"),
        ]
        self.assertEqual(self.read(boxes)[0][0], "我來了")
        self.assertFalse(self.read(boxes[:2] + [(620, 1, 44, 22, 40, "來了")]))
        self.assertEqual(self.read([(610, 0, 60, 20, 85, "开门吧")])[0][0], "开门吧")

    def test_uncertain_or_failed_scan_still_blocks(self):
        def scan(results):
            with (
                patch.object(h, "available", return_value=True),
                patch.object(h, "sample", side_effect=results + [[]] * 32),
            ):
                return h.detect(5, 1200)

        self.assertIn("待确认", scan([OSError()]))
        self.assertIn("待确认", scan([[("开门吧", 0.5)]]))
        self.assertIn(
            "已有中文硬字幕",
            scan([[(text, 0.5)] for text in ("开门吧", "外面很冷", "快进来")]),
        )
        self.assertEqual(scan([]), "")
