"""Offline regression tests for the browser-to-NAS attendance ledger."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest

from checkin.bridge import Ledger


class LedgerTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.ledger = Ledger(self.directory)

    def check(self, site, status="available", *, run=True, **facts):
        return self.ledger.dispatch(dict(op="check", site=site, run=run, state=dict(status=status, **facts)))

    def ticket(self, site, **facts):
        response = self.check(site, **facts)
        self.assertEqual(response["action"], "claim")
        self.assertTrue(response["ticket"])
        return response["ticket"]

    def finish(self, site, ticket, status="claimed", **facts):
        return self.ledger.dispatch(dict(op="finish", site=site, ticket=ticket, state=dict(status=status, **facts)))

    def test_read_only_state_never_authorizes_a_claim(self):
        for status in ("login", "unknown", "challenge"):
            with self.subTest(status=status):
                self.assertEqual(self.check("lunacd", status)["action"], "skip")
        self.assertEqual(self.check("digitalcore", "visit", streak=1)["action"], "skip")
        self.assertEqual(self.check("digitalcore", "available")["action"], "skip")
        self.assertEqual(self.check("lemonhd", run=False)["action"], "skip")
        self.ticket("lemonhd")  # A dry run cannot have consumed today's permit.

    def test_prior_claim_and_pending_attempt_survive_a_restart_per_site(self):
        self.assertEqual(self.check("lunacd", "claimed", amount=10)["action"], "skip")
        self.ticket("lemonhd")
        self.ledger = Ledger(self.directory)
        summary = self.ledger.dispatch({"op": "summary"})["sites"]
        self.assertEqual(summary["lunacd"]["status"], "claimed")
        self.assertEqual(summary["lunacd"]["amount"], 10)
        for site in ("lunacd", "lemonhd"):
            self.assertEqual(self.check(site)["action"], "skip")
        self.ticket("retrotoon", balance=100)

    def test_missing_evidence_or_foreign_fields_cannot_issue_a_ticket(self):
        for site, facts in (("retrotoon", {}), ("colapt", dict(balance=10)), ("colapt", dict(daily=3))):
            with self.subTest(site=site, facts=facts):
                self.assertEqual(self.check(site, **facts)["action"], "skip")
        with self.assertRaises(ValueError):
            self.check("bitporn", amount=50, streak=0)
        with self.assertRaises(ValueError):
            self.check("lunacd", balance=50)
        self.ticket("bitporn", amount=50, balance=10, streak=0)
        summary = self.ledger.dispatch({"op": "summary"})["sites"]["bitporn"]
        self.assertNotIn("balance", summary)
        self.assertNotIn("amount", summary)  # An advertised reward is not a receipt.

    def test_ticket_is_site_bound_and_single_use(self):
        ticket = self.ticket("lemonhd")
        with self.assertRaises(ValueError):
            self.finish("lunacd", ticket, amount=10)
        self.assertEqual(self.finish("lemonhd", ticket, amount=100)["status"], "confirmed")
        with self.assertRaises(ValueError):
            self.finish("lemonhd", ticket, amount=100)
        self.assertEqual(self.check("lemonhd")["action"], "skip")
        self.assertNotIn(ticket, json.dumps(self.ledger.dispatch({"op": "summary"})))

    def test_unconfirmed_result_cannot_be_retried(self):
        ticket = self.ticket("bitporn", amount=50, balance=0, streak=0)
        # A new streak alone is not evidence that the balance was credited.
        result = self.finish("bitporn", ticket, amount=50, balance=0, streak=1)
        self.assertEqual(result["status"], "uncertain")
        self.assertEqual(self.check("bitporn", amount=50, balance=0, streak=0)["action"], "skip")
        with self.assertRaises(ValueError):
            self.finish("bitporn", ticket, amount=50, balance=50, streak=1)

    def test_old_weekly_record_and_changed_balance_do_not_prove_a_new_reward(self):
        old = int(time.time()) - 15 * 86400
        ticket = self.ticket("colapt", daily=3, balance=10, weeklyAt=old)
        result = self.finish("colapt", ticket, daily=3, balance=20, amount=10, weeklyAt=old)
        self.assertEqual(result["status"], "uncertain")

    def test_finish_rejects_rich_and_non_integer_data(self):
        ticket = self.ticket("lunacd")
        for facts in (dict(amount=10, html="private-marker"), dict(amount="10"),
                      dict(amount=10, cookie="private-marker"), dict(amount=True)):
            with self.subTest(facts=facts), self.assertRaises(ValueError):
                self.finish("lunacd", ticket, **facts)
        self.assertNotIn("private-marker", json.dumps(self.ledger.dispatch({"op": "summary"})))

    def test_confirmed_rewards_require_site_specific_evidence(self):
        cases = [
            ("bitporn", dict(amount=50, balance=0, streak=0), dict(amount=50, balance=50, streak=1)),
            ("retrotoon", dict(balance=5), dict(balance=212, amount=207)),
            ("colapt", dict(daily=3, balance=10),
             dict(daily=3, balance=20, amount=10, weeklyAt=int(time.time()))),
        ]
        for site, before, after in cases:
            with self.subTest(site=site):
                ticket = self.ticket(site, **before)
                self.assertEqual(self.finish(site, ticket, **after)["status"], "confirmed")
                self.assertEqual(self.check(site, **before)["action"], "skip")

    def test_unknown_fields_and_untyped_values_are_rejected(self):
        state = dict(status="claimed", amount=10)
        valid = dict(op="check", site="lunacd", state=state, run=True)
        bad = [{}, {"op": "invalid"}, dict(valid, site="other"),
               dict(valid, run="yes"), dict(valid, token="private-marker"),
               {"op": "check", "site": "lunacd", "run": True},
               {"op": "finish", "site": "lunacd", "state": state},
               dict(valid, state={}), dict(valid, state={"status": "invented"})]
        bad.extend(dict(valid, state=dict(state, amount=a)) for a in ("10", True, 1.5, []))
        bad.extend(dict(valid, state=dict(state, **{k: "private-marker"}))
                   for k in ("cookie", "token", "html", "url", "detail"))
        for message in bad:
            with self.subTest(message=message), self.assertRaises(ValueError):
                self.ledger.dispatch(message)
        self.assertNotIn("private-marker", json.dumps(self.ledger.dispatch({"op": "summary"})))
        self.ticket("lunacd")  # Rejected input must not have locked this site.
