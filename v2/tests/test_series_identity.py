import os
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from cola2.legacy.source_clients import Catalogs, Problem
from cola2.series_identity import evidence, matches_release


class Identity(unittest.TestCase):
    def test_identity(self):
        hub = SimpleNamespace(media={"tmdb": "test"}, library=Mock())
        sub = dict(id="s123", work="pending:tmdb:42")
        spec = dict(query="星球", kind="anime", season=1)
        policy = dict(spec=spec, seriesId=42)
        item = dict(title="星球", original="Planet", date="2020-01-01", id=42)
        hub.library.lookup.return_value = [item, dict(item, id=43)]
        self.assertIsNone(evidence(hub, sub, policy))
        hub.library.lookup.return_value = [item, dict(item, id=43, date="2021-01-01")]
        proof = evidence(hub, sub, policy)
        self.assertEqual(proof["work"], "anime:tmdb-42")
        self.assertEqual(
            evidence(
                hub,
                dict(sub, work="anime:old"),
                dict(restored=True, spec=dict(spec, year=2020)),
            )["work"],
            "anime:old",
        )
        spec["_series"] = proof
        row = SimpleNamespace(
            title="Planet.2020.S01E03.1080p",
            kind="anime",
            extra="星球 第3集",
            year="2020",
        )
        self.assertTrue(matches_release(row, spec))
        for changes in (
            dict(year="2021"),
            dict(kind="tv"),
            dict(extra="星球 第4集"),
            dict(title="Planet.2020.S02E03"),
            dict(title="Planets.2020.S01E03", extra="星球大战"),
        ):
            self.assertFalse(
                matches_release(SimpleNamespace(**{**vars(row), **changes}), spec),
                changes,
            )

    @patch.dict(os.environ, COLA2_NOVA_PROXY="http://127.0.0.1:8080")
    @patch("cola2.legacy.source_clients.request.build_opener")
    def test_tunnel(self, build):
        c = Catalogs(None)
        op = build.return_value.open
        response = op.return_value.__enter__.return_value
        response.status = 200
        response.read.return_value = b"ok"
        url = "https://pt.novahd.top/api/v1/torrents"
        c.get("nova", url, {})
        req = op.call_args.args[0]
        self.assertEqual(
            (req.type, req.host, req.get_header("Host")),
            ("https", "127.0.0.1:8080", "pt.novahd.top"),
        )
        c.get("bao", "https://example.org/", {})
        self.assertEqual(op.call_args.args[0].host, "example.org")
        with self.assertRaises(Problem):
            c.get("nova", "https://example.org/", {})
        op.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            c.get("nova", url, {})
        self.assertEqual(op.call_count, 3)
        os.environ["COLA2_NOVA_PROXY"] = "http://user:secret@localhost:8000"
        with self.assertRaises(Problem):
            c.get("nova", url, {})

    def test_timeout_does_not_block_verified_site(self):
        from unittest.mock import MagicMock

        from cola2 import subscriptions as s

        store = MagicMock()
        store.transaction.return_value.__enter__.return_value.execute.return_value.fetchone.return_value = None
        hub = SimpleNamespace(media={})
        sites = [dict(id=k, revision=1) for k in ("nova", "bao")]
        sub = dict(id="s", season=1, work="pending:tmdb:42")
        proof = dict(work="anime:tmdb-42")
        policy = dict(
            seriesId=42, spec=dict(kind="anime", _series=proof), sourceMode="global"
        )
        cache = {}
        with (
            patch.object(s, "authenticated", return_value=dict(id="u")),
            patch.object(s, "snapshot", return_value=sites),
            patch.object(s, "follow_sources", return_value=["nova", "bao"]),
            patch.object(
                s, "releases", side_effect=[TimeoutError(), [dict(work=proof["work"])]]
            ),
            patch.object(s, "owned", return_value=proof),
        ):
            self.assertEqual(s.identify(store, hub, sub, policy, cache), proof)
        self.assertIsNone(cache["nova", 1])
        self.assertEqual(cache["bao", 1], [proof])
