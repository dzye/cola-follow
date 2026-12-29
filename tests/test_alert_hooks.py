"""Notification hooks observe a scan without running additional client calls."""
import io
import json
import tempfile
import time
import unittest
from unittest.mock import Mock, call, patch
from urllib import error

from app.clients import Cola, Problem, QB
from app.state import Store
from app.tracker import Tracker

if __package__:
    from .test_tracker import PATH, WORK, ReplacementDownloader, Site
else:
    from test_tracker import PATH, WORK, ReplacementDownloader, Site


class AlertHookTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = dict(api_key="fake", qb_url="http://qb.invalid", qb_user="test", qb_pass="password")
        self.store.save_config(self.config)
        self.store.add_sub(WORK, 1, 1, [], PATH)
        self.site = Cola(self.config["api_key"])
        self.qb = QB(self.config)
        self.alerts = Mock()
        self.tracker = Tracker(self.store, lambda _: self.site, lambda _: self.qb)
        self.tracker.alerts = self.alerts
        self.enterContext(patch("app.clients.budget.take"))
        self.enterContext(patch("app.clients.time.sleep"))
        self.site.opener.open = Mock()
        self.qb.opener.open = Mock()

    def scan(self):
        self.alerts.reset_mock()
        self.tracker.cycle(self.config)

    def test_network_failures_count_once_after_retries_and_clear_on_recovery(self):
        self.store.add_sub(WORK, 2, 1, [], PATH)
        self.site.opener.open.side_effect = TimeoutError("secret-url")
        self.scan()
        self.alerts.service.assert_called_once_with("site_error", True, immediate=False)
        self.assertEqual(self.site.opener.open.call_count, 6)
        self.qb.opener.open.assert_not_called()
        self.site.opener.open.side_effect = lambda *a, **kw: io.BytesIO(b'{"page":1,"items":[],"total_pages":1}')
        self.scan()
        self.alerts.service.assert_called_once_with("site_error", False, immediate=False)
        self.store.write("UPDATE subscriptions SET active=0")
        self.scan()
        self.alerts.service.assert_not_called()

    def test_site_auth_is_immediate_but_a_resource_denial_is_not(self):
        for status, code, expected in ((403, "api_key_scope_denied", True),
                                       (401, "invalid_credentials", True),
                                       (403, "permission_denied", None),
                                       (503, "", False)):
            with self.subTest(status=status, code=code):
                body = json.dumps({"error": {"code": code}}).encode()
                self.site.opener.open.side_effect = error.HTTPError("https://site.invalid/", status, "", {}, io.BytesIO(body))
                self.scan()
                if expected is None:
                    self.alerts.service.assert_not_called()
                else:
                    self.alerts.service.assert_called_once_with("site_error", True, immediate=expected)

    def test_qb_login_denial_and_recovery_are_separate_from_the_site(self):
        fixture = Site()
        fixture.release(1, 1, seeders=0)
        listing = json.dumps(dict(page=1, total_pages=1, items=fixture.groups)).encode()
        self.site.opener.open.side_effect = lambda *a, **kw: io.BytesIO(listing)
        self.qb.opener.open.side_effect = [io.BytesIO(b"Fails.")]
        self.scan()
        self.assertEqual(self.alerts.service.call_args_list, [
            call("site_error", False, immediate=False), call("qb_error", True, immediate=True)])
        self.qb.opener.open.side_effect = [io.BytesIO(b"Ok."), io.BytesIO(b"v5.0.0"), io.BytesIO(b"[]")]
        self.scan()
        self.assertEqual(self.alerts.service.call_args_list, [
            call("site_error", False, immediate=False), call("qb_error", False, immediate=False)])
        self.qb.opener.open.side_effect = [TimeoutError("password")]
        self.scan()
        self.assertEqual(self.alerts.service.call_args_list[-1], call("qb_error", True, immediate=False))

    def test_notifications_cannot_interrupt_scans_or_hide_existing_failures(self):
        self.alerts.service.side_effect = RuntimeError("storage error")
        self.site.opener.open.side_effect = TimeoutError("password")
        self.scan()
        self.assertEqual(self.store.current(1)["retry_count"], 1)
        self.assertNotIn("password", self.store.current(1)["note"])

    def stalled(self):
        self.site, self.qb = Site(), ReplacementDownloader()
        release = self.site.release(1, 1)
        self.scan()
        self.alerts.replacement.assert_not_called()
        original = self.qb.items[release["info_hash"]]
        original.update(state="stalledDL", progress=0.2, dlspeed=0,
                        num_complete=0, num_seeds=0, last_activity=time.time() - 3600)
        return original

    def assert_outcome(self, expected, immediate=True):
        self.alerts.replacement.assert_called_once()
        (job, reason), kwargs = self.alerts.replacement.call_args
        self.assertEqual((job["title"], job["season"], job["label"]), (WORK["title"], 1, "1"))
        self.assertEqual(kwargs, {"immediate": immediate})
        if expected is None:
            self.assertIsNone(reason)
        else:
            self.assertIn(expected, reason)
            self.assertNotIn("sensitive", reason)

    def test_no_candidate_and_recovered_task_are_not_failures(self):
        row = self.stalled()
        self.scan()
        self.alerts.replacement.assert_not_called()
        self.site.release(2, 1)
        row["tags"] = ""
        self.scan()
        self.assert_outcome("安全核验")
        row.update(progress=1, state="uploading")
        self.scan()
        self.assert_outcome(None)
        self.scan()
        self.alerts.replacement.assert_not_called()
        row.update(progress=0.2, state="stalledDL")
        self.scan()
        self.assert_outcome("安全核验")

    def test_replacement_limit_and_notification_exception_leave_task_alone(self):
        row = self.stalled()
        self.store.write("UPDATE jobs SET speed_json=?", (json.dumps({"switches": 2}),))
        self.alerts.replacement.side_effect = RuntimeError("offline")
        self.scan()
        self.assert_outcome("上限")
        self.assertIn("上限", self.store.rows("SELECT selection_note FROM jobs")[0]["selection_note"])
        self.assertEqual(row["state"], "stalledDL")
        self.assertFalse(self.store.current(1)["failed"])

    def test_pending_swaps_count_once_per_scan_and_recover_after_restart(self):
        self.stalled()
        self.site.release(2, 1)
        with patch.object(self.qb, "rename_file", side_effect=Problem("sensitive", "network_transient")):
            for _ in range(3):
                self.scan()
                self.assert_outcome("多次", immediate=False)
        self.tracker = Tracker(self.store, lambda _: self.site, lambda _: self.qb)
        self.tracker.alerts = self.alerts
        self.scan()
        self.assert_outcome(None)
        self.assertEqual(self.store.rows("SELECT state FROM jobs"), [dict(state="sent")])

    def test_swap_that_never_started_does_not_clear_the_fault(self):
        self.stalled()
        self.site.release(2, 1)
        with patch.object(self.qb, "standardize_video", return_value="sensitive"):
            self.scan()
            self.assert_outcome("确认替代任务启动", immediate=False)
        self.scan()
        self.assert_outcome(None)

    def test_activity_restored_during_swap_is_not_a_safety_failure(self):
        row = self.stalled()
        self.site.release(2, 1)
        original = self.tracker.plan_replacement

        def recovered(*args):
            result = original(*args)
            row.update(state="downloading", dlspeed=1024, num_seeds=1)
            return result

        with patch.object(self.tracker, "plan_replacement", side_effect=recovered):
            self.scan()
        self.assert_outcome(None)
        self.assertEqual(self.qb.events, [("add", row["hash"]), ("standardize", row["hash"])])
