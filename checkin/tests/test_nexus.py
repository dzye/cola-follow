"""Offline checks for NexusPHP's claim-on-navigation behavior."""
import unittest
from unittest.mock import Mock
from urllib.parse import urljoin

from checkin import nexus
from checkin.core import Observation


LUNA, LEMON = nexus.HOMES


def homepage(home, label, *, count=1, in_header=True, target="/attendance.php",
             logged_in=True, challenge=False):
    page = Mock(url=home)
    link = Mock()
    link.count.return_value = int(in_header)
    link.inner_text.return_value = label
    link.evaluate.return_value = urljoin(home, target)
    matches = {
        nexus.ATTENDANCE: Mock(),
        nexus.HEADER + nexus.ATTENDANCE: link,
        nexus.LOGOUT: Mock(),
        nexus.CHALLENGE: Mock(),
    }
    matches[nexus.ATTENDANCE].count.return_value = count
    matches[nexus.LOGOUT].evaluate_all.return_value = logged_in
    matches[nexus.CHALLENGE].count.return_value = int(challenge)
    page.locator.side_effect = matches.__getitem__
    return page


class NexusAttendanceTests(unittest.TestCase):
    def test_pending_to_signed_is_the_only_confirmed_transition(self):
        for home, pending, signed, reward in [
            (LUNA, "[Attend get bonus]", "[Attend got: 10, card: 0]", 10),
            (LEMON, "[签到得魔力]", "[签到已得100, 补签卡: 0]", 100),
            (LEMON, "[簽到得魔力]", "[簽到已得 35，補簽卡： 2]", 35),
        ]:
            with self.subTest(home=home, label=signed):
                page = homepage(home, pending)
                before = nexus.observe(page, home)
                self.assertEqual(before.status, "available")
                page.goto.assert_not_called()
                nexus.claim(page, home)
                page.goto.assert_called_once_with(urljoin(home, "/attendance.php"),
                                                  wait_until="domcontentloaded", timeout=30000)
                fresh = homepage(home, signed)
                after = nexus.observe(fresh, home)
                self.assertEqual((after.status, after.amount), ("claimed", reward))
                receipt = nexus.confirm(before, after)
                self.assertTrue(receipt.confirmed)
                self.assertEqual(receipt.amount, reward)
                self.assertFalse(nexus.confirm(after, after).confirmed)
                with self.assertRaises(ValueError):
                    nexus.claim(fresh, home)
                fresh.goto.assert_not_called()

    def test_manual_claim_during_check_is_not_repeated(self):
        page = homepage(LUNA, "[Attend get bonus]")
        self.assertEqual(nexus.observe(page, LUNA).status, "available")
        page.locator(nexus.HEADER + nexus.ATTENDANCE).inner_text.return_value = "[Attend got: 10, card: 0]"
        with self.assertRaises(ValueError):
            nexus.claim(page, LUNA)
        page.goto.assert_not_called()

    def test_ambiguous_or_unsafe_controls_do_not_open_attendance(self):
        for opts in [
            {"count": 0}, {"count": 2}, {"in_header": False},
            {"target": "https://www.lunacd.cc/attendance.php"},
            {"target": "https://lemonhd.net.example/attendance.php"},
            {"target": "http://lemonhd.net/attendance.php"},
            {"target": "/attendance.php?action=repair"}, {"target": "/attendance.php#repair"},
            {"target": "/repair.php"}, {"target": "javascript:void(0)"},
        ]:
            with self.subTest(options=opts):
                page = homepage(LEMON, "[签到得魔力]", **opts)
                self.assertEqual(nexus.observe(page, LEMON).status, "unknown")
                with self.assertRaises(ValueError):
                    nexus.claim(page, LEMON)
                page.goto.assert_not_called()
        for label in ("[签到得魔力] 补签", "签到", "Repair", "Attend got: 10", "[Claim]", ""):
            with self.subTest(label=label):
                page = homepage(LEMON, label)
                self.assertEqual(nexus.observe(page, LEMON).status, "unknown")
                page.goto.assert_not_called()

    def test_session_and_challenge(self):
        for url, status, options in [
            (LEMON, "login", {"logged_in": False}),
            (LEMON, "challenge", {"challenge": True}),
            ("https://lemonhd.net/login.php?returnto=%2Findex.php", "login", {}),
            ("https://lemonhd.net/attendance.php", "unknown", {}),
            ("https://example.org/index.php", "unknown", {}),
        ]:
            with self.subTest(url=url, options=options):
                page = homepage(LEMON, "[签到得魔力]", **options)
                page.url = url
                result = nexus.observe(page, LEMON)
                self.assertEqual(result.status, status)
                self.assertFalse(nexus.confirm(Observation("available"), result).confirmed)
                with self.assertRaises(ValueError):
                    nexus.claim(page, LEMON)
                page.goto.assert_not_called()

    def test_unknown_result_and_timeout_are_not_retried(self):
        page = homepage(LUNA, "[Attend get bonus]")
        page.goto.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            nexus.claim(page, LUNA)
        page.goto.assert_called_once()
        for after in (Observation("available"), Observation("claimed"), Observation("unknown")):
            self.assertFalse(nexus.confirm(Observation("available"), after).confirmed)
