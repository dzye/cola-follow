import json
import unittest
from unittest.mock import patch

from cola2 import delivery, seed_sources
from cola2.common import station_key


class Status(unittest.TestCase):
    def test_whole_is_not_selected(self):
        self.assertAlmostEqual(
            delivery.whole_progress(
                dict(total_size=181603894, completed=82251318, progress=1)
            ),
            0.452916048,
        )
        self.assertEqual(delivery.whole_progress(dict(total_size=42, completed=42)), 1)
        for bad in (
            {},
            dict(total_size=0, completed=0),
            dict(total_size=1, completed=True),
            dict(total_size=5, completed=6),
        ):
            self.assertIsNone(delivery.whole_progress(bad))

    @patch("cola2.delivery.now", return_value=100000)
    def test_receipts(self, clock):
        self.assertEqual(delivery.station_status(None), "unknown")
        for state, expected in [
            ("seeding", "confirmed"),
            ("downloading", "partial"),
            ("other", "unknown"),
        ]:
            body = json.dumps(
                dict(
                    total_pages=1,
                    items=[dict(torrent_id=1, seed_seconds=0, state=state)],
                )
            )
            with patch.object(seed_sources, "fetch", return_value=body):
                data = seed_sources.read_site("cola", "fixture", {1})[1]
            receipt = dict(
                at=99999,
                active=data["seeding"],
                partial=data["rule"] == "partial",
                seconds=data["seconds"],
            )
            self.assertEqual(delivery.station_status(receipt), expected)
            self.assertEqual(delivery.station_status(receipt | dict(at=1)), "stale")
        self.assertEqual(
            delivery.station_status(dict(at=99999, seconds=1234)), "history"
        )

    def test_identity_includes_instance_time_site_and_release(self):
        base = ["lab", "a" * 40, 55, "cola", 123]
        key = station_key(*base)
        self.assertEqual(key, station_key(*base[:-1], "123"))
        for i, v in enumerate(("other", "b" * 40, 56, "nova", 124)):
            self.assertNotEqual(key, station_key(*base[:i], v, *base[i + 1 :]))
        self.assertIsNone(station_key(*base[:2], None, *base[3:]))
