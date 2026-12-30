"""No live services. Use real metainfo and a strict in-memory downloader double."""
import json
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from app.clients import Problem
from app.server import Application, Store
from app.source_audit import read_manifest
from app.source_clients import Candidate
from app.source_registry import SITES
if __package__:
    from .test_pack_meta import encode, file, hashes
else:
    from test_pack_meta import encode, file, hashes


def torrent(site, numbers, ext="mp4", *, movie=False):
    info = {b"name": b"Show.S01", b"private": 1,
            b"files": [file("Film.mkv" if movie else f"Show.S01E{n:02d}.{ext}", 4) for n in numbers],
            **hashes(b"x" * 4 * len(numbers), 4)}
    return encode({b"announce":("https://"+SITES[site][1]+"/announce/SECRET").encode(), b"info":info})


class Offline:
    base = "http://offline"
    user = "test"

    def __init__(self):
        self.rows, self.files_by_hash, self.calls = {}, {}, []
        self.hide = False

    def add(self, raw, path, stopped=False, tag=None, keep_seeding=False):
        assert keep_seeding
        meta = read_manifest(raw, 1)
        h = meta["hash"]
        assert h not in self.rows
        self.calls.append(("add", h, stopped))
        self.rows[h] = dict(hash=h, save_path=path, tags=tag, state="stoppedDL" if stopped else "downloading",
                            auto_tmm=False, added_on=int(time.time()), progress=0, downloaded=0, completed=0,
                            uploaded=0, dlspeed=0, upspeed=0, num_seeds=0, num_leechs=0,
                            size=meta["size"], amount_left=meta["size"])
        self.files_by_hash[h] = [dict(name=f["path"], size=f["size"], index=21-i, priority=1, progress=0)
                                 for i, f in enumerate(meta["files"])][::-1]
        if self.hide:
            raise Problem("timeout")

    def find(self, h):
        return None if self.hide else self.rows.get(h)

    def find_many(self, values=None):
        return {} if self.hide else self.rows

    def directory_entries(self, path):
        return []

    def files(self, h):
        return self.files_by_hash[h]

    def set_file_priority(self, h, indices, priority):
        assert self.rows[h]["state"] == "stoppedDL"
        for f in self.files(h):
            if f["index"] in indices:
                f["priority"] = priority
        self.calls.append(("priority", sorted(indices), priority))

    def rename_file(self, h, old, new):
        next(f for f in self.files(h) if f["name"]==old)["name"] = new
        self.calls.append(("rename", old, new))

    def start(self, h):
        self.rows[h]["state"] = "downloading"
        self.calls.append(("start", h))


class Flow(unittest.TestCase):
    def setUp(self):
        self.store = Store(self.enterContext(tempfile.TemporaryDirectory()))
        self.cfg = dict(api_key="", qb_url="http://offline", qb_user="test", qb_pass="", save_path="/tmp/demo", interval=15)
        self.store.save_config(self.cfg)
        self.qb = Offline()
        self.data = dict(query="Show", kind="anime", season=1, canonical="规范名", year="2026",
                         order=["bao", "nova"], quality="2160p", free=True)
        self.start()
        for site in ("bao", "nova"):
            self.act("credentials", site=site, credential="SECRET", feeds={"bt":"https://"+SITES[site][1]+"/torrentrss.php?x=SECRET"})

    def start(self):
        self.cola = Mock(side_effect=AssertionError("COLAPT unavailable"))
        self.app = Application(self.store, "offline", site_factory=self.cola, qb_factory=lambda _:self.qb)
        self.p = self.app.sources
        self.p.settings.baseline = self.store.root/"empty"
        self.c = self.p.catalogs
        self.raw = dict(bao=torrent("bao", [1, 2, 3, 4]), nova=torrent("nova", [5]))
        self.c.search = Mock(side_effect=self.search)
        self.c.get = Mock(side_effect=self.get)

    def search(self, site, *args):
        part = "01-E04" if site=="bao" else "05"
        return [Candidate("77", f"Show 2026 S01E{part} 2160p", 5, kind="anime", free=True, hr=0)], False

    def get(self, site, url, headers):
        if "/detail/" in url:
            report = read_manifest(self.raw[site], 1)
            return json.dumps(dict(ret=0, data=dict(data=dict(hash=report["hash"], id=77, hr=0,
                            promotion_info={"down_multiplier":0}, download_url="/download.php?downhash=SECRET"))))
        return self.raw[site]

    def act(self, op, **kw):
        return self.app.action("/api/sources/"+op, kw)

    def subscribe(self):
        sid = self.act("subscribe", **self.data, start=1, save_path="/demo")["id"]
        return self.store.current(sid)

    def test_automatic_pack_single_same_site_numbers_restart(self):
        sub = self.subscribe()
        for n in (1, 3, 6):
            self.store.write("INSERT INTO manual_episodes VALUES(?,1,?,?)", (sub["media_id"], n, "f"*40))
        self.app.tracker.cycle(self.cfg)
        jobs = self.store.rows("SELECT * FROM jobs ORDER BY label")
        self.assertEqual([(j["source_site"], j["label"], j["state"], j["torrent_id"]) for j in jobs],
                         [("bao", "2", "sent", 77), ("bao", "4", "sent", 77), ("nova", "5", "sent", 77)])
        self.assertEqual("2160p", self.store.current(sub["id"])["locked_resolution"])
        self.assertIn(("priority", [19, 21], 0), self.qb.calls)
        self.assertEqual([x[2] for x in self.qb.calls if x[0]=="rename"],
                         ["规范名 - S01E02.mp4", "规范名 - S01E04.mp4", "规范名 - S01E05.mp4"])
        self.assertTrue(all(call[2] for call in self.qb.calls if call[0]=="add"))
        self.assertEqual({"bao", "nova"}, {j["source_site"] for j in self.store.dashboard()["history"]})
        self.assertNotIn("SECRET", json.dumps(jobs))
        self.assertEqual({1, 2, 3, 4, 5, 6}, self.store.covered(sub))
        self.start()
        self.app.tracker.cycle(self.cfg)
        self.assertEqual(2, len([x for x in self.qb.calls if x[0]=="add"]))
        self.cola.assert_not_called()

    def test_ticket_one_use_revalidates_and_survives_unknown_add(self):
        a = self.act("inspect", **self.data, episodes="2")["choices"][0]
        self.assertFalse(self.qb.calls)
        self.qb.hide = True
        result = self.act("download", ticket=a["ticket"], save_path="/demo", site="bp", episodes="1")
        self.assertEqual("pending", result["state"])
        sub = self.store.current(result["subscription"])
        self.assertFalse(sub["active"])
        self.assertEqual({2}, self.store.covered(sub))
        with self.assertRaises(Problem):
            self.act("download", ticket=a["ticket"], save_path="/demo")
        self.start()
        self.app.tracker.cycle(self.cfg)
        self.assertEqual(1, len(self.qb.calls))
        self.qb.hide = False
        self.app.tracker.cycle(self.cfg)
        self.assertEqual("sent", self.store.rows("SELECT state FROM jobs")[0]["state"])
        self.assertEqual(1, len([x for x in self.qb.calls if x[0]=="add"]))

    def test_stale_hash_credential_or_plan_never_adds(self):
        a = self.act("inspect", **self.data, episodes="2")["choices"][0]
        self.raw["bao"] = torrent("bao", [1, 2, 3, 4], "mkv")
        with self.assertRaises(Problem):
            self.act("download", ticket=a["ticket"], save_path="/demo")
        for action in ("credentials", "save"):
            ticket = self.act("inspect", **self.data, episodes="5")["choices"][0]["ticket"]
            if action=="credentials":
                self.act(action, site="nova", credential="other")
            else:
                self.act(action, **self.act("config")["plan"])
            with self.assertRaises(Problem):
                self.act("download", ticket=ticket, save_path="/demo")
        self.assertFalse(self.qb.calls)
        self.assertFalse(self.store.rows("SELECT * FROM jobs"))

    def test_wrong_tracker_or_promo_and_substrings_blocked(self):
        sub = self.subscribe()
        self.raw["bao"] = torrent("nova", [1, 2, 3, 4])
        self.assertEqual(["nova"], [p["site"] for p, raw in self.app.flow.automatic(sub)[0]])
        wrong = self.act("inspect", **self.data, episodes="1")
        self.assertFalse(wrong["choices"])
        self.assertIn("Tracker", str(wrong["steps"][0]["rejected"]))
        self.raw["bao"] = torrent("bao", [1, 2, 3, 4])
        self.c.get.side_effect = lambda *a:self.get(*a).replace('"down_multiplier": 0', '"down_multiplier": 1')
        self.assertFalse(self.app.flow.automatic(sub)[0])
        self.c.search.side_effect = None
        self.c.search.return_value = [Candidate("77", "Showcase 2026 S01E01-E04 2160p", 2, kind="anime", free=True)], False
        self.assertFalse(self.app.flow.automatic(sub)[0])
        self.assertFalse(self.qb.calls)

    def test_existing_subscription_opt_in_rss_and_pause(self):
        sid = self.store.add_sub(dict(title="Show", category="anime", media_id="id", year="2026"), 1, 2, ["2160p"], "/demo")
        self.assertFalse(self.store.current(sid)["multi"])
        self.act("follow", subscription=str(sid), multi=True, free=True)
        feed = self.c.feed = Mock(return_value=({"old":"Show"}, {"count":1, "ttl":15}))
        wake = self.app.tracker.wake
        wake.clear()
        self.app.watches.cycle(10)
        self.assertFalse(wake.is_set())
        feed.return_value = ({"fresh":"Show S01E02"}, {"count":1, "ttl":15})
        self.app.watches.cycle(920)
        self.assertFalse(wake.is_set())
        self.assertEqual({sid}, self.app.tracker.rss_due)
        with patch.object(self.app.tracker, "scan") as scan:
            self.app.tracker.cycle(self.cfg, only={sid+1})
            scan.assert_not_called()
            self.app.tracker.cycle(self.cfg, only={sid})
            scan.assert_called_once()
        self.assertFalse(self.qb.calls)
        self.app.action("/api/subscription", dict(id=sid, action="pause"))
        self.app.tracker.cycle(self.cfg)
        self.assertFalse(self.qb.calls)
        self.app.action("/api/subscription", dict(id=sid, action="resume"))
        self.app.tracker.cycle(self.cfg)
        self.assertEqual({2, 3, 4}, self.store.covered(self.store.current(sid)))
        self.store.save_config(dict(self.cfg, api_key="test"))
        self.act("follow", subscription=str(sid), multi=False)
        self.assertFalse(self.store.current(sid)["multi"])
        self.assertFalse(self.store.rows("SELECT * FROM jobs WHERE multi=0"))

    def test_movie_inspect_and_download(self):
        self.raw["bao"] = torrent("bao", [1], movie=True)
        self.c.search.side_effect = None
        self.c.search.return_value = [Candidate("77", "Film 2026 1080p", 3, kind="movie", free=True)], False
        pick = self.act("inspect", kind="movie", query="Film", canonical="片名", year="2026", order=["bao"])["choices"][0]
        self.assertEqual(["片名 (2026).mkv"], pick["names"])
        self.assertFalse(pick["folder"])  # one video inside a torrent root
        r = self.act("download", ticket=pick["ticket"], save_path="/film")
        self.assertEqual("sent", r["state"])
        self.assertIn(("rename", "Film.mkv", "片名 (2026).mkv"), self.qb.calls)

    def test_rootless_single_episode_stays_in_series_directory(self):
        for kind, n in (("tv", 1), ("anime", 2)):
            name = f"Show.S01E{n:02d}.mp4"
            self.raw["bao"] = encode({
                b"announce": ("https://" + SITES["bao"][1] + "/announce/SECRET").encode(),
                b"info": {b"name": name.encode(), b"length": 4, b"private": 1, **hashes(b"data", 4)},
            })
            self.c.search.side_effect = None
            self.c.search.return_value = [Candidate("77", f"Show 2026 S01E{n:02d} 2160p", 5,
                                                    kind=kind, free=True)], False
            spec = dict(self.data, kind=kind, canonical=f"示例{kind}", episodes=str(n), order=["bao"])
            pick, = self.act("inspect", **spec)["choices"]
            self.assertTrue(pick["audit"]["single_file"])
            self.assertFalse(pick.get("folder"))
            directory = f"/剧集/{kind}"
            result = self.act("download", ticket=pick["ticket"], save_path=directory)
            self.assertEqual(directory, self.store.current(result["subscription"])["save_path"])
            self.assertEqual(directory, self.qb.find(pick["audit"]["hash"])["save_path"])

    def test_catalog_ticket_stays_on_chosen_page_and_release(self):
        self.raw["bao"] = torrent("bao", [1], movie=True)
        self.c.search.side_effect = None
        self.c.search.return_value = [Candidate("80", "Film 1080p", 20, kind="movie"),
                                      Candidate("77", "Film 720p", 1, kind="movie")], True
        result = self.act("inspect", kind="movie", query="Film", order=["bao"], selection=dict(id="77", page=4))
        pick, = result["choices"]
        self.assertEqual("77", pick["id"])
        verified, _ = self.app.flow.materialize(self.app.flow.tickets[pick["ticket"]])
        self.assertEqual("77", verified["id"])
        self.assertEqual([4, 4], [call.args[-1] for call in self.c.search.call_args_list])
        self.assertFalse(self.qb.calls)

    def test_movie_fallback_and_exact_ticket_recheck(self):
        self.raw["bao"] = torrent("bao", [1, 2])
        self.raw["nova"] = torrent("nova", [1], movie=True)
        candidate = Candidate("77", "Film 2026 1080p", 3, kind="movie", free=True)
        self.c.search.side_effect = None
        self.c.search.return_value = [candidate], False
        result = self.act("inspect", kind="movie", query="Film", year="2026", order=["bao", "nova"])
        self.assertIn("单一正片", result["steps"][0]["blocked"][0]["reason"])
        pick, = result["choices"]
        self.assertEqual("nova", pick["site"])
        # More popular releases appeared before the chosen one. Do not audit or submit those.
        self.c.search.return_value = [
            *[Candidate(str(i), "Film 2026 1080p", 9, kind="movie") for i in range(1, 8)], candidate], False
        self.c.get.reset_mock()
        verified, _ = self.app.flow.materialize(self.app.flow.tickets[pick["ticket"]])
        self.assertEqual("77", verified["id"])
        self.assertEqual(2, self.c.get.call_count)
        self.assertFalse(self.qb.calls)

    def test_manual_series_reverse_order_and_path_conflict(self):
        first, last = self.act("inspect", **self.data, episodes="2,4,5")["choices"]
        with patch.object(self.qb, "directory_entries", return_value=["规范名 - S01E05.mp4"]):
            with self.assertRaises(Problem):
                self.act("download", ticket=last["ticket"], save_path="/demo")
        self.assertFalse(self.store.rows("SELECT * FROM subscriptions"))
        first, last = self.act("inspect", **self.data, episodes="2,4,5")["choices"]
        sid = self.act("download", ticket=last["ticket"], save_path="/demo")["subscription"]
        self.assertEqual(sid, self.act("download", ticket=first["ticket"], save_path="/demo")["subscription"])
        sub = self.store.current(sid)
        self.assertEqual(2, sub["start_ep"])
        self.assertFalse(sub["active"])
        self.assertEqual({2, 4, 5}, self.store.covered(sub))

    def test_unavailable_anchor_does_not_block_new_episode_and_saved_hash_falls_back(self):
        sub = self.store.current(self.act("subscribe", **dict(self.data, quality=""), start=1, save_path="/demo")["id"])
        self.c.search.side_effect = lambda site, *args: self.search(site) if site=="nova" else ([], False)
        ready, note = self.app.flow.automatic(sub)
        self.assertEqual([[5]], [p["episodes"] for p, _ in ready])
        self.assertIn("待补", note)
        self.c.search.side_effect = self.search
        self.store.write("INSERT INTO source_pending(hash,subscription_id,tag,downloader,manifest,manual) VALUES(?,?,?,?,?,0)",
                         (read_manifest(self.raw["bao"], 1)["hash"], sub["id"], "tag", "test", "[]"))
        ready, note = self.app.flow.automatic(sub)
        self.assertEqual(["nova"], [p["site"] for p, _ in ready])
        self.assertFalse(self.qb.calls)

    def test_long_pack_does_not_strand_a_gap_on_a_reserved_hash(self):
        sid = self.act("subscribe", **self.data, start=2, save_path="/demo")["id"]
        sub = self.store.current(sid)
        self.store.write("INSERT INTO manual_episodes VALUES(?,1,?,?)", (sub["media_id"], 3, "5"*40))
        self.raw["bao"] = torrent("bao", range(1, 34))
        self.c.search.side_effect = None
        self.c.search.return_value = [Candidate("77", "Show 2026 S01E01-E33 2160p", 5, kind="anime", free=True)], False
        ready, _ = self.app.flow.automatic(sub)
        self.assertEqual([2, *range(4, 34)], ready[0][0]["episodes"])
        limited = self.act("inspect", **self.data, episodes="2,33")
        self.assertEqual([2, 33], limited["choices"][0]["episodes"])

    def test_delayed_registration_and_start_are_confirmed_without_retrying_post(self):
        pick, = self.act("inspect", **self.data, episodes="2")["choices"]
        count = dict(add=0, start=0)
        original = self.qb.find

        def delayed(h):
            task = original(h)
            if task and count["add"] < 2:
                count["add"] += 1
                return None
            if task and task["state"] == "downloading" and count["start"] < 2:
                count["start"] += 1
                return dict(task, state="stoppedDL")
            return task

        with patch.object(self.qb, "find", delayed), patch("app.source_delivery.time.sleep"):
            result = self.act("download", ticket=pick["ticket"], save_path="/demo")
        self.assertEqual("sent", result["state"])
        self.assertEqual({"add": 2, "start": 2}, count)
        self.assertEqual(["add", "start"], [c[0] for c in self.qb.calls if c[0] in ("add", "start")])

    def test_rename_detects_a_new_neighbor_after_add(self):
        pick, = self.act("inspect", **self.data, episodes="5")["choices"]
        with patch.object(self.qb, "directory_entries", side_effect=[[], pick["names"]]):
            result = self.act("download", ticket=pick["ticket"], save_path="/demo")
        self.assertEqual("pending", result["state"])
        self.assertIn("同名文件", result["message"])
        self.assertEqual(["add"], [c[0] for c in self.qb.calls])

    def test_wrong_selection_after_start_stops_only_our_own_task(self):
        pick, = self.act("inspect", **self.data, episodes="2")["choices"]
        start = self.qb.start

        def wrong_priority(h):
            start(h)
            for entry in self.qb.files(h):
                entry["priority"] = 1

        self.qb.start = wrong_priority
        self.qb.stop = Mock()
        result = self.act("download", ticket=pick["ticket"], save_path="/demo")
        self.assertEqual("pending", result["state"])
        self.assertIn("文件选择异常", result["message"])
        self.qb.stop.assert_called_once_with(pick["audit"]["hash"])
        self.assertEqual({"pending"}, {j["state"] for j in self.store.rows("SELECT state FROM jobs")})
