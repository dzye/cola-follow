"""No live credentials, network or production downloader."""

import unittest
from unittest.mock import patch

from cola2 import sites, subscriptions
from cola2.connectors import Hub, check_cola
from cola2.legacy.clients import Cola, Problem
from cola2.legacy.cola_terms import free_status, protection_flag

PROMO = dict(download=dict(num=0, den=1), ends_at="2099-01-01T00:00:00Z")


class Native(unittest.TestCase):
    def test_source_kinds_match_permissions(self):
        hub = Hub()
        site = dict(
            id="cola",
            adapter="colapt",
            kind="tv",
            label="demo",
            packs="off",
            handoff=False,
            follow=True,
            revision=1,
        )
        with patch.object(hub, "secret", return_value="configured"):
            data = sites.capabilities(site, hub)
            self.assertEqual(data["supportedKinds"], ["tv", "anime", "movie"])
            self.assertTrue(data["follow"])
            other = dict(site, id="other", adapter="nexusphp", follow=False)
            data = sites.capabilities(other, hub)
            self.assertEqual(data["supportedKinds"], ["tv"])
            self.assertFalse(data["follow"])
            self.assertEqual(
                sites.capabilities(dict(other, kind="private"), hub)["supportedKinds"],
                ["private"],
            )

    def test_cost_and_obligations(self):
        for promo in [
            None,
            {},
            dict(PROMO, ends_at="2020-01-01T00:00:00Z"),
            dict(PROMO, ends_at="2099-01-01"),
            dict(PROMO, starts_at="2098-01-01T00:00:00Z"),
            *(
                dict(PROMO, download=dict(num=n, den=d))
                for n, d in [(0, 0), (False, 1), (1, 2), ("0", 1)]
            ),
        ]:
            self.assertIsNot(free_status(dict(promotion=promo)), True)
        self.assertTrue(free_status(dict(promotion=PROMO)))
        self.assertIsNone(protection_flag(dict(seed_guard=False)))
        self.assertEqual(protection_flag(dict(seed_guard=True, hit_and_run=False)), 1)
        self.assertEqual(protection_flag(dict(seed_guard=False, hit_and_run=True)), 1)

    def test_recheck(self):
        item = dict(mediaId="new", rid="11", hr=0, hash="a" * 40)
        detail = dict(
            id=11,
            media_id="new",
            download_allowed=True,
            info_hash=item["hash"],
            promotion=PROMO,
            seed_guard=False,
        )
        check_cola(detail, item)
        for change in [
            dict(id=12),
            dict(media_id="other"),
            dict(download_allowed=False),
            dict(promotion=None),
            dict(seed_guard=True),
            dict(hit_and_run=True),
            dict(info_hash="b" * 40),
            dict(info_hash=None),
        ]:
            with self.assertRaises(Problem):
                check_cola(detail | change, item)

    def test_rank_and_aliases(self):
        site = dict(
            id="cola",
            label="Test",
            adapter="colapt",
            domain="www.colapt.com",
            revision=1,
            category=0,
            packs="partial",
            kind="tv",
        )
        hub = Hub(
            sites={
                "cola": dict(
                    site,
                    token="fixture",
                    media={"old": "anime:demo", "new": "anime:demo"},
                )
            }
        )
        hub.qb = object()
        policy = dict(
            spec=dict(kind="anime", query="Test", season=1, year="2026"),
            quality="2160p",
            preferredGroup="Best",
        )

        def entry(rid, media, group, seeds=100, **changes):
            row = dict(
                id=rid,
                release_name="Test S01E08 2160p-" + group,
                seeders=seeds,
                resolution="2160p",
                release_group=group,
                media_id=media,
                download_allowed=True,
                promotion=PROMO,
                hit_and_run=False,
                seed_guard=False,
                release_scope=dict(season="1", episodes="8", category="anime"),
            )
            return dict(
                media=dict(title="Test", category="anime", year=2026, media_id=media),
                versions=[row | changes],
            )

        rows = [
            entry(1, "old", "Other"),
            entry(2, "new", "BEST", 1),
            entry(3, "stranger", "Best"),
            entry(4, "new", "Best", promotion=None),
            entry(5, "new", "Best", seed_guard=True),
            entry(6, "new", "Best", hit_and_run=None),
            entry(7, "new", "Best", release_scope=dict(season="2", episodes="8")),
            entry(
                8,
                "new",
                "Best",
                resolution="720p",
                release_name="Test S01E08 720p-Best",
            ),
        ]
        with (
            patch.object(subscriptions, "fresh_site"),
            patch.object(Cola, "page", return_value=dict(items=rows, total_pages=1)),
            patch.object(Cola, "torrent") as torrent,
        ):

            def choices():
                return [
                    i["rid"]
                    for i in subscriptions.releases(
                        None, hub, dict(work="anime:demo"), [site], site, policy
                    )
                ]

            self.assertEqual(choices(), ["2", "1"])
            rows[1]["versions"][0]["promotion"] = None
            self.assertEqual(choices(), ["1"])
            torrent.assert_not_called()

    def test_gaps(self):
        self.assertEqual(
            subscriptions.historical_gaps(104, {104, 105, 108}), [106, 107]
        )
        self.assertEqual(subscriptions.historical_gaps(205, {205, 206}), [])
        self.assertEqual(subscriptions.historical_gaps(1, set()), [])
