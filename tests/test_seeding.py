import json
import tempfile
import unittest
from unittest.mock import Mock

from app.clients import Problem, QB
from app.server import Application, Store


def tracker(host, status=2):
    return dict(url=f"https://{host}/announce?passkey=sensitive", status=status, msg="private-response")


def task(n, *trackers, state="stalledUP", progress=1):
    return dict(hash=f"{n:040x}", progress=progress, state=state, name="secret-title",
                trackers=list(trackers) or [tracker("tracker.colapt.com")])


class SeedingTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.store = Store(root.name)
        self.store.save_config(dict(qb_url="http://localhost:8085", qb_user="", qb_pass=""))
        self.qb = Mock()
        self.app = Application(self.store, "offline", qb_factory=lambda _: self.qb)
        self.rows = self.qb.seeding_rows.return_value = []

    def report(self):
        return self.app.action("/api/seeding", {})

    def test_monitor_only_returns_aggregates_and_includes_empty_sites(self):
        self.rows.extend([task(1, tracker("tracker.digitalcore.club"), tracker("trackerprxy.digitalcore.club")),
                          task(2, tracker("tracker.novahd.top"), tracker("www.lunacd.cc", 4)),
                          task(3, tracker("lemonhd.net.fake")), task(4, tracker("ptsbao.club"), state="queuedDL"),
                          task(5, tracker("colapt.com", 4))])
        report = self.report()
        by_site = {s["id"]: s for s in report["sites"]}
        self.assertEqual(len(by_site), 8)
        self.assertEqual(report["unknown"], 1)
        self.assertEqual(report["minimum"], 3)
        self.assertEqual(by_site["dc"]["healthy"], 1)
        self.assertEqual(by_site["nova"]["healthy"], 1)
        self.assertEqual(by_site["luna"]["healthy"], 0)
        self.assertEqual(by_site["retro"]["total"], 0)
        self.assertEqual(by_site["bao"]["downloading"], 1)
        self.assertEqual(by_site["cola"]["seeding"], 1)
        self.assertEqual(by_site["cola"]["healthy"], 0)
        for value in ("sensitive", "announce", "passkey", "secret-title", "private-response", self.rows[0]["hash"]):
            self.assertNotIn(value, json.dumps(report))

    def test_no_credit_for_paused_queued_incomplete_or_unconfirmed_tasks(self):
        states = ["uploading", "forcedUP", "stalledUP", "stoppedUP", "pausedUP", "queuedUP",
                  "checkingUP", "moving", "error", "missingFiles", "downloading"]
        self.rows.extend(task(i, state=state) for i, state in enumerate(states, 1))
        self.rows.extend([task(50, progress=.9), task(51, progress=True), task(52, tracker("colapt.com", 3))])
        cola = next(s for s in self.report()["sites"] if s["id"] == "cola")
        self.assertEqual((cola["seeding"], cola["healthy"]), (4, 3))

    def test_every_affected_site_must_retain_the_minimum(self):
        self.rows.extend([task(1, tracker("colapt.com"), tracker("ptsbao.club"),
                               dict(url="** [PeX] **", status=0)), task(2), task(3), task(4)])
        self.report()
        with self.assertRaisesRegex(Problem, "烧包"):
            self.app.seeding.protect(self.qb, self.rows[0]["hash"])
        self.rows.extend(task(i, tracker("ptsbao.club")) for i in (5, 6, 7))
        self.app.seeding.protect(self.qb, self.rows[0]["hash"])
        self.rows[0]["trackers"].append(tracker("unlisted.local"))
        with self.assertRaisesRegex(Problem, "全部 PT 站点"):
            self.app.seeding.protect(self.qb, self.rows[0]["hash"])

    def test_missing_duplicate_or_unavailable_inventory_never_means_safe(self):
        self.rows.extend([task(1), task(2), task(3), task(4)])
        with self.assertRaises(Problem):
            self.app.seeding.protect(self.qb, task(8)["hash"])
        self.rows[1]["infohash_v1"] = self.rows[0]["hash"].upper()
        with self.assertRaises(Problem):
            self.app.seeding.protect(self.qb, self.rows[0]["hash"])
        self.qb.seeding_rows.side_effect = Problem("连接失败")
        self.assertEqual(self.report()["sites"], [])
        self.assertIn("待核对", self.app.seeding.notice())

    def test_config_validation_and_notice(self):
        for n in (-1, 1.5, True, 10000, "0", None):
            with self.assertRaises(Problem):
                self.app.action("/api/seeding/save", {"minimum": n})
        self.report()
        self.assertIn("8 个站点", self.app.seeding.notice())
        self.app.action("/api/seeding/save", {"minimum": 0})
        self.assertEqual(self.app.seeding.notice(), "")
        self.assertEqual(Application(self.store, "test").seeding.minimum(), 0)
        self.app.seeding.protect(self.qb, task(1)["hash"])
        self.qb.seeding_rows.assert_called_once()

    def test_qb_bulk_read_and_older_version_fallback(self):
        qb = QB(self.store.config())
        qb.logged_in = True
        row = task(1)
        qb.call = Mock(return_value=json.dumps([row]).encode())
        self.assertEqual(qb.seeding_rows(), [row])
        qb.call.assert_called_once_with("torrents/info?includeTrackers=true")
        other = dict(row)
        trackers = other.pop("trackers")
        qb.call = Mock(side_effect=[json.dumps([other]).encode(), json.dumps(trackers).encode()])
        self.assertEqual(qb.seeding_rows(), [row])
        qb.call.assert_called_with("torrents/trackers?hash=" + row["hash"])
