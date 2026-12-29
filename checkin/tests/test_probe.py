from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from checkin import probe, nexus
from checkin.core import Observation, safe_path


class SingleRunTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.before = Observation("available")

    def test_exact_site_and_path(self):
        home = nexus.HOMES[0]
        self.assertTrue(safe_path(home, home, "/index.php"))
        for url in (home.replace("https", "http"), nexus.HOMES[1], home + "?repair=1",
                    home + "#shop", home.replace("//", "//user@"), home.replace(".cc/", ".cc:8443/"),
                    home.replace(".cc/", ".cc.example.com/"), home.replace(".cc/", ".cc:bad/")):
            with self.subTest(url=url):
                self.assertFalse(safe_path(url, home, "/index.php"))

    def test_default_and_non_actionable_states_never_claim(self):
        page = Mock()
        for status in ("available", "claimed", "unknown", "login", "challenge", "visit"):
            result = probe.check_once(page, "lemonhd", Observation(status), self.directory,
                                      allow_claim=status != "available")
            self.assertEqual(result.status, status)
        self.assertEqual(page.mock_calls, [])
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_timeout_keeps_attempt_even_if_reload_fails(self):
        page = Mock()
        with patch.object(nexus, "observe", return_value=self.before), \
                patch.object(nexus, "claim", side_effect=TimeoutError) as claim, \
                patch.object(probe, "read_home", side_effect=TimeoutError) as refresh:
            def run():
                return probe.check_once(page, "lunacd", self.before, self.directory, allow_claim=True)
            self.assertEqual(run().status, "uncertain")
            self.assertEqual(run().status, "locked")
            claim.assert_called_once_with(page, nexus.HOMES[0])
            refresh.assert_called_once_with(page, "lunacd")
        self.assertTrue((self.directory / "lunacd.attempt").is_file())

    def test_timeout_followed_by_receipt_never_resubmits(self):
        with patch.object(nexus, "observe", return_value=self.before), \
                patch.object(nexus, "claim", side_effect=TimeoutError) as claim, \
                patch.object(probe, "read_home", return_value=Observation("claimed", amount=10)):
            result = probe.check_once(Mock(), "lunacd", self.before, self.directory, allow_claim=True)
            self.assertEqual((result.status, result.amount), ("confirmed", 10))
            self.assertEqual(claim.call_count, 1)

    def test_restart_session_lost_or_balance_changed(self):
        old = Observation("available", balance=100)
        for changed in (Observation("login"), Observation("available", balance=125)):
            first, context, second = Mock(), Mock(), Mock()
            with patch.object(probe, "inspect_pages", return_value={"bitporn": old}), \
                    patch.object(probe, "read_home", return_value=changed), \
                    patch.object(probe, "check_once") as action:
                results = probe.verify(first, context, {"bitporn": Mock()}, lambda: second,
                                       directory=self.directory, claim_sites=("bitporn",))
                self.assertEqual(results["bitporn"].status, "changed")
                action.assert_not_called()
                first.close.assert_called_once()
                second.close.assert_called_once()

    def test_calendar_alone_does_not_prove_this_run_claimed(self):
        with patch.object(probe.retrotoon, "observe", return_value=self.before), \
                patch.object(probe.retrotoon, "claim"), \
                patch.object(probe.retrotoon, "landing", return_value=None), \
                patch.object(probe, "read_home", return_value=Observation("claimed", balance=207)):
            result = probe.check_once(Mock(), "retrotoon", self.before, self.directory, allow_claim=True)
            self.assertEqual(result.status, "uncertain")

    def test_retrotoon_receipt_needs_matching_calendar_and_balance(self):
        before = Observation("available", balance=5)
        verified = probe.retrotoon.confirm(before, Observation("claimed", balance=212, amount=207))
        self.assertEqual((verified.confirmed, verified.amount), (True, 207))
        for state in (Observation("available", balance=212, amount=207),
                      Observation("unknown", balance=212, amount=207),
                      Observation("claimed", balance=211, amount=207),
                      Observation("claimed", balance=212),
                      Observation("claimed", amount=207)):
            with self.subTest(state=state):
                self.assertFalse(probe.retrotoon.confirm(before, state).confirmed)
