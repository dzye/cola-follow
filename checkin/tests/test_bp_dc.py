"""Offline status and action checks. Fixtures contain no account material."""
from dataclasses import replace
from unittest import TestCase
from unittest.mock import Mock

from checkin import bitporn as bp, digitalcore as dc
from checkin.core import Observation


def node(text="", count=1):
    loc = Mock()
    loc.count.return_value = count
    loc.inner_text.return_value = text
    loc.is_visible.return_value = bool(count)
    loc.is_enabled.return_value = True
    return loc


def bitporn(*, balance="0", streak=0, action="Claim: +50 BON", claims=1, tomorrow=60, disabled=False):
    page = Mock(url=bp.HOME)
    wallet = node(balance)
    wallet.get_attribute.return_value = "BON: " + balance
    wallet.evaluate.return_value = bp.HOME + "bon"
    streak_label = node(f"{streak}-day streak")
    page.get_by_text.return_value.filter.return_value = streak_label
    button = node(action)
    button.is_enabled.return_value = not disabled
    button.is_disabled.return_value = disabled
    card = node(f"{streak}-day streak\ntomorrow: +{tomorrow} BON\n" + action)
    button.locator.return_value = card
    card.locator.return_value = node()
    controls = node()
    controls.and_.side_effect = lambda matches: button if matches.count() else node(count=0)
    selectors = {bp.WALLET: wallet, bp.CHALLENGE: node(count=0), 'input[type="password"]:visible': node(count=0),
                 'button[type="button"]:visible': controls}
    page.locator.side_effect = selectors.__getitem__
    page.get_by_role.side_effect = lambda role, name: node(count=claims if name.search(action) else 0)
    return page, button, card


def digitalcore(day=1):
    page = Mock(url=dc.HOME)
    item = node(f"DAILY LOGIN STREAK\nDay {day} of 7\n1,000p weekly total")
    item.get_attribute.return_value = f"Day {day} of 7 - 1,000p weekly total. Next claim: 75p."
    selectors = {dc.STATUS: item, dc.CHALLENGE: node(count=0), 'input[type="password"]:visible': node(count=0)}
    page.locator.side_effect = selectors.__getitem__
    return page, item


class BitPornTests(TestCase):
    def test_free_streak_only_and_verified_delta(self):
        page, button, _ = bitporn()
        before = bp.observe(page, bp.HOME)
        self.assertEqual((before.status, before.amount, before.balance, before.streak), ("available", 50, 0, 0))
        button.click.assert_not_called()
        bp.claim(page, bp.HOME)
        button.click.assert_called_once_with(timeout=7000)
        page.goto.assert_not_called()
        fresh, disabled, _ = bitporn(balance="50", streak=1, action="Claimed today: +50 BON", disabled=True)
        after = bp.observe(fresh, bp.HOME)
        self.assertEqual((after.status, after.amount, after.balance, after.streak), ("claimed", 50, 50, 1))
        receipt = bp.confirm(before, after)
        self.assertEqual((receipt.confirmed, receipt.amount), (True, 50))
        with self.assertRaises(ValueError):
            bp.claim(fresh, bp.HOME)
        disabled.click.assert_not_called()
        self.assertFalse(bp.confirm(after, after).confirmed)

    def test_no_reward_when_only_one_piece_of_evidence_changes(self):
        before = bp.observe(bitporn(balance="1,250", streak=4)[0], bp.HOME)
        after = Observation("claimed", amount=50, balance=1300, streak=5)
        self.assertTrue(bp.confirm(before, after).confirmed)
        for changes in (dict(status="available"), dict(status="unknown"), dict(amount=None), dict(amount=60),
                        dict(balance=1250),
                        dict(balance=1310), dict(balance=None), dict(streak=4), dict(streak=6), dict(streak=None)):
            with self.subTest(changes=changes):
                self.assertFalse(bp.confirm(before, replace(after, **changes)).confirmed)

    def test_streak_without_a_unique_disabled_matching_receipt_is_unknown(self):
        for changes in (dict(claims=0), dict(claims=2), dict(disabled=False), dict(streak=0),
                        dict(action="Claimed"), dict(action="Claimed today: +0 BON"),
                        dict(action="Claim: +50 BON"), dict(action="Claimed today: +50 BON plus gift")):
            spec = dict(balance="50", streak=1, action="Claimed today: +50 BON", disabled=True)
            page, button, _ = bitporn(**(spec | changes))
            with self.subTest(changes=changes):
                self.assertEqual(bp.observe(page, bp.HOME).status, "unknown")
                with self.assertRaises(ValueError):
                    bp.claim(page, bp.HOME)
                button.click.assert_not_called()
        page, _, card = bitporn(balance="50", streak=1, action="Claimed today: +50 BON", disabled=True)
        for text in ("Claimed today: +60 BON", "Claim: +50 BON"):
            card.inner_text.return_value = "1-day streak\ntomorrow: +60 BON\n" + text
            self.assertEqual(bp.observe(page, bp.HOME).status, "unknown")

    def test_other_actions_and_ambiguous_cards_are_rejected(self):
        for action in ("Spin", "Enter raffle", "Claim gift", "Buy: +50 BON", "Claim: +0 BON",
                       "Claim: -5 BON", "Claim: +50 BON (cost 5 BON)", "Claim: +1.5 BON"):
            with self.subTest(action=action):
                page, button, _ = bitporn(action=action)
                with self.assertRaises(ValueError):
                    bp.claim(page, bp.HOME)
                button.click.assert_not_called()
        for setup in ("another button", "paid", "disabled", "duplicates", "changed", "missing streak"):
            page, button, card = bitporn(claims=2 if setup == "duplicates" else 1)
            if setup == "another button":
                card.locator.return_value.count.return_value = 2
            if setup == "paid":
                card.inner_text.return_value += "\nBuy for 20 BON"
            if setup == "disabled":
                button.is_enabled.return_value = False
            if setup == "changed":
                card.inner_text.side_effect = [card.inner_text.return_value, "Spin"]
            if setup == "missing streak":
                page.get_by_text.return_value.filter.return_value.count.return_value = 0
            with self.subTest(setup=setup), self.assertRaises(ValueError):
                bp.claim(page, bp.HOME)
            button.click.assert_not_called()

    def test_balance_must_be_unique_and_consistent(self):
        for label, target, count in (("BON: 0", "https://example.org/bon", 1), ("BON: 1", bp.HOME+"bon", 1),
                                     ("BON: 0", bp.HOME+"bon", 2), ("BON: private", bp.HOME+"bon", 1)):
            page, button, _ = bitporn()
            link = page.locator(bp.WALLET)
            link.count.return_value = count
            link.get_attribute.return_value = label
            link.evaluate.return_value = target
            state = bp.observe(page, bp.HOME)
            self.assertEqual(state.status, "unknown")
            self.assertNotIn("private", str(state))
            button.click.assert_not_called()

    def test_failed_click_not_repeated(self):
        page, button, _ = bitporn()
        button.click.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            bp.claim(page, bp.HOME)
        button.click.assert_called_once()


class DigitalCoreTests(TestCase):
    def test_streak_visit_is_not_a_claim(self):
        for n in [1, 7]:
            page, item = digitalcore(n)
            info = dc.observe(page, dc.HOME)
            self.assertEqual((info.status, info.streak, info.amount, info.daily, info.balance),
                             ("visit", n, None, None, None))
            self.assertNotIn("1,000", str(info))
            self.assertNotIn("75p", str(info))
            with self.assertRaises(ValueError):
                dc.claim(page, dc.HOME)
            self.assertFalse(dc.confirm(Observation("available"), info).confirmed)
            item.click.assert_not_called()
            page.goto.assert_not_called()

    def test_unrecognized_or_conflicting_status(self):
        for n in (0, 8):
            self.assertEqual(dc.observe(digitalcore(n)[0], dc.HOME).status, "unknown")
        page, item = digitalcore()
        item.get_attribute.return_value = "Day 2 of 7 - 1,000p weekly total."
        self.assertEqual(dc.observe(page, dc.HOME).status, "unknown")
        item.get_attribute.return_value = None
        item.count.return_value = 2
        self.assertEqual(dc.observe(page, dc.HOME).status, "unknown")


class AccessTests(TestCase):
    def test_redirect_login_and_challenge_no_action(self):
        for site, make_page in ((bp, bitporn), (dc, digitalcore)):
            page, control, *_ = make_page()
            for url in (site.HOME+"?redirect=other", "https://example.org/", site.HOME+"shop"):
                page.url = url
                self.assertEqual(site.observe(page, site.HOME).status, "unknown")
            page.url = site.HOME
            page.locator('input[type="password"]:visible').count.return_value = 1
            self.assertEqual(site.observe(page, site.HOME).status, "login")
            page.locator(site.CHALLENGE).count.return_value = 1
            self.assertEqual(site.observe(page, site.HOME).status, "challenge")
            with self.assertRaises(ValueError):
                site.claim(page, site.HOME)
            control.click.assert_not_called()
