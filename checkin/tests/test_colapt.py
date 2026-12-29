"""Verify the COLAPT adapter without a browser or site credentials."""
from dataclasses import replace
from datetime import datetime, timedelta
from unittest import TestCase
from unittest.mock import Mock

from checkin import colapt as site
from checkin.core import Observation


OLD = "每周签到\n+14\n18天前\n2026-01-10 15:15:34 GMT+8"
DAY = "每日登录\n+3\n今日已领\n每天第一次打开站点时发放"


def fixture(*, done=False, buttons=1, daily=DAY):
    page = Mock(url=site.HOME)
    area, weekly, login, ledger, button = (Mock() for _ in range(5))
    roles = {"region": area, "main": Mock(), "dialog": Mock()}
    page.get_by_role.side_effect = lambda role, **kw: roles[role]
    page.get_by_text.return_value.first.is_visible.return_value = False
    page.locator.return_value.count.return_value = 0
    roles["dialog"].count.return_value = 0
    roles["main"].get_by_role.return_value = ledger
    entries = ledger.get_by_role.return_value
    entries.all_inner_texts.return_value = [OLD, "每日登录\n+3\n今天"]
    area.inner_text.return_value = "我的核子可乐\n1,068\n个"
    weekly.inner_text.return_value = "每周签到\n随机 1–30 个\n" + ("本周已领" if done else "签到领可乐")
    login.inner_text.return_value = daily
    for loc in (area, ledger, weekly, login):
        loc.count.return_value = 1
        loc.is_visible.return_value = True

    def locator(selector):
        cards = Mock()
        if selector == ".cola-action.is-done":
            cards.filter.return_value.count.return_value = int(done)
        else:
            cards.filter.side_effect = lambda has_text: {"每周签到": weekly, "每日登录": login}[has_text]
        return cards

    area.locator.side_effect = locator
    area.get_by_role.return_value = weekly.get_by_role.return_value = button
    button.count.return_value = buttons
    button.is_visible.return_value = button.is_enabled.return_value = True
    button.is_disabled.return_value = False
    return page, button, entries


class ColaptTests(TestCase):
    def test_weekly_reward_and_daily_status_are_separate(self):
        page, button, _ = fixture()
        info = site.observe(page, site.HOME)
        self.assertEqual((info.status, info.daily, info.amount, info.balance), ("available", 3, None, 1068))
        self.assertEqual(info.rows, ((14, "2026-01-10 15:15:34"),))
        button.click.assert_not_called()
        site.claim(page, site.HOME)
        button.click.assert_called_once()
        page.get_by_role("region").get_by_role.assert_called_with("button", name="签到领可乐", exact=True)

    def test_already_claimed_does_not_report_a_new_credit(self):
        page, button, _ = fixture(done=True, buttons=0)
        info = site.observe(page, site.HOME)
        self.assertEqual((info.status, info.daily, info.amount), ("claimed", 3, None))
        with self.assertRaises(ValueError):
            site.claim(page, site.HOME)
        button.click.assert_not_called()
        self.assertFalse(site.confirm(info, info).confirmed)

    def test_unsafe_or_ambiguous_pages_never_submit(self):
        for spec in (dict(buttons=2), dict(done=True), dict(buttons=0), dict(daily="每日登录 +3")):
            with self.subTest(spec=spec):
                page, button, _ = fixture(**spec)
                with self.assertRaises(ValueError):
                    site.claim(page, site.HOME)
                button.click.assert_not_called()
        page, button, _ = fixture()
        for url, status in (("https://www.colapt.com/login?redirect=x", "login"),
                            ("https://example.org/account/cola", "unknown"),
                            (site.HOME + "?redirect=x", "unknown")):
            page.url = url
            self.assertEqual(site.observe(page, site.HOME).status, status)
            with self.assertRaises(ValueError):
                site.claim(page, site.HOME)
        page.url = site.HOME
        page.get_by_text.return_value.first.is_visible.return_value = True
        self.assertEqual(site.observe(page, site.HOME).status, "challenge")
        with self.assertRaises(ValueError):
            site.claim(page, site.HOME)
        button.click.assert_not_called()

    def test_broken_weekly_entry_cannot_borrow_date_from_daily_row(self):
        page, _, entries = fixture()
        entries.all_inner_texts.return_value = ["每周签到 +5", "每日登录 +3 今天 2026-01-10 15:15:34 GMT+8"]
        self.assertEqual(site.observe(page, site.HOME).status, "unknown")

    def test_confirmation_needs_state_transition_and_one_recent_matching_receipt(self):
        now = datetime.now(site.ZONE)
        stamp = now.strftime(site.STAMP)
        old = (14, (now - timedelta(days=12)).strftime(site.STAMP))
        stale = (10, (now - timedelta(days=1)).strftime(site.STAMP))
        before = Observation("available", daily=3, balance=68, rows=(old,))
        after = Observation("claimed", daily=3, balance=78, rows=((10, stamp), old))
        result = site.confirm(before, after)
        self.assertEqual((result.confirmed, result.amount), (True, 10))
        for change in (dict(status="available"), dict(rows=(old,)), dict(rows=(stale,)),
                       dict(rows=((10, stamp), (11, stamp))), dict(rows=((10, "invalid"),)),
                       dict(rows=((31, stamp),), balance=99), dict(balance=77)):
            with self.subTest(change=change):
                self.assertFalse(site.confirm(before, replace(after, **change)).confirmed)
