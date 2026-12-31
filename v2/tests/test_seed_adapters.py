import json
import unittest
from unittest.mock import patch

from cola2 import seed_sources as sources
from cola2 import seed_sync as sync
from cola2 import site_login as login


class Adapters(unittest.TestCase):
    def test_eight(self):
        self.assertEqual(set(sources.HOSTS), set(login.SEEDS))
        for site in login.SEEDS:
            sync.Binding(
                site=site, release=1, hash="b" * 40, instance="lab", added_on=1
            )

    def test_completed(self):
        for site, col, value in [
            ("lemon", "做种时间", "1天17:42:08"),
            ("luna", "Se. Time", "1 day<br>17:42:08"),
        ]:
            table = f'<tr><td>Title</td><td>{col}</td></tr><tr><td><a href="details.php?id=3">item</a></td><td>{value}</td></tr>'
            with patch.object(
                sources, "fetch", side_effect=["userdetails.php?id=1", table]
            ):
                self.assertEqual(
                    sources.read_site(site, "test", {3, 4}),
                    {3: dict(seconds=150128, completed=True)},
                )

    def test_retro_empty(self):
        html = '<a href="/details.php?id=7">Featured</a> Pending Hit &amp; Runs <b>You have no pending Hit &amp; Runs.</b>'
        with patch.object(sources, "fetch", return_value=html) as get:
            self.assertEqual(sources.read_site("retro", "test", {7}), {})
            get.assert_called_once_with("retro", "test", "/myhr.php")
        for text in ("login", "Pending Hit &amp; Runs <div>error</div>"):
            with self.assertRaises(ValueError):
                sources.retro_pending(text, {7})

    def test_retro_positive_fixture(self):
        text = """Pending Hit &amp; Runs<tr><td><a href='/details.php?id=7'>item</a></td><td>Seeded: 3h 12m</td></tr>"""
        self.assertEqual(
            sources.retro_pending(text, {7}), {7: dict(hr=True, seconds=11520)}
        )

    def test_bp(self):
        def run(hr):
            pages = [
                {"username": "a b"},
                dict(page=1, items=[dict(torrent_id=5, seedtime=0)], total=2),
                dict(page=2, items=[dict(torrent_id=8, seedtime=10)], total=2),
                dict(page=1, items=hr, total=len(hr), settings=dict(min_seedtime=100)),
            ]
            with patch.object(
                sources, "fetch", side_effect=map(json.dumps, pages)
            ) as get:
                result = sources.read_site("bp", "local", {5, 8})
                self.assertTrue(
                    get.call_args_list[1].args[-1].startswith("/api/profile/a%20b/")
                )
                return result

        result = run([])
        self.assertEqual(result[5]["seconds"], 0)
        self.assertNotIn("remaining", result[8])
        self.assertEqual(run([dict(torrent_id=8, seedtime=21)])[8]["remaining"], 79)
        with self.assertRaises(ValueError):
            run([dict(torrent_id=8, seedtime=-1)])
