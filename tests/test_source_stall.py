"""No live PT calls. Exercise the normal reservation, ownership and handoff paths."""
import json
import unittest
from unittest.mock import patch

from app import source_stall
from app.clients import Problem
from app.source_clients import Candidate
if __package__:
    from . import test_source_flow as fixture
else:
    import test_source_flow as fixture


class StallCase(unittest.TestCase):
    def setUp(self):
        self.fx = fixture.Flow()
        self.addCleanup(self.fx.doCleanups)
        self.fx.setUp()
        self.app, self.store, self.qb = self.fx.app, self.fx.store, self.fx.qb
        self.act = self.fx.act
        self.act("credentials", site="lemon", credential="SECRET")
        self.fx.data["order"] = ["bao", "lemon", "nova"]
        self.fx.raw = {s:fixture.torrent(s, [1], ext) for s,ext in
                       (("bao", "mp4"), ("nova", "mkv"), ("lemon", "avi"))}
        self.results = {s:Candidate("77", "Show 2026 S01E01 2160p", 5, kind="anime", free=True, hr=0)
                        for s in self.fx.raw}
        self.fx.c.search.side_effect = lambda s, *_: ([self.results[s]],False)
        self.qb.stop = self.stop
        self.clock = self.enterContext(patch("app.source_stall.now", return_value=1000))
        self.enterContext(patch("app.source_delivery.time.sleep"))
        self.sub = self.fx.subscribe()

    def stop(self, h):
        self.qb.calls.append(("stop", h))
        self.qb.rows[h]["state"] = "stoppedDL"

    def policy(self, **changes):
        self.act("save", **dict(self.act("config")["plan"], **changes))

    def save(self, value):
        self.policy(stall_minutes=value)

    def scan(self, at):
        self.clock.return_value = at
        self.app.tracker.cycle(self.fx.cfg)
        return self.store.current(self.sub["id"])["note"]

    def seed(self):
        self.scan(900)
        self.h, = self.qb.rows
        self.old = self.qb.rows[self.h]
        self.old.update(state="stalledDL", num_complete=100)
        self.qb.calls.clear()
        self.scan(1000)

    def active(self):
        return self.store.rows("SELECT j.* FROM jobs j JOIN episodes e ON j.id=e.job_id")[0]

    def assertProtected(self):
        self.assertFalse(self.qb.calls)
        self.assertEqual(self.h, self.active()["hash"])
        self.assertEqual(set(self.qb.rows), {self.h})


class PolicyTests(StallCase):
    def notify(self, events=("replacement_failed",)):
        self.app.action("/api/notifications/save", dict(enabled=True, url="http://wxpush:3939",
                        token="test-secret", events=list(events), hide_title=True))

    def alerts(self):
        return self.store.rows("SELECT * FROM notification_outbox WHERE topic LIKE 'replacement_failed:limit:%'")

    def first_switch(self, **policy):
        self.policy(stall_minutes=1, **policy)
        self.seed()
        self.scan(1030)
        self.assertProtected()
        self.scan(1060)
        self.assertEqual("lemon", self.active()["source_site"])
        self.qb.rows[self.active()["hash"]]["state"] = "stalledDL"

    def test_defaults_both_time_and_streak_required(self):
        plan = self.act("config")["plan"]
        self.assertEqual([60, 3, 2, 6], [plan[k] for k in
                         ("stall_minutes", "stall_checks", "switch_limit", "switch_cooldown_hours")])
        self.seed()
        for at in (1900, 2800, 3700, 4599):
            self.scan(at)
            self.assertProtected()
        self.assertIn("已切换至LemonHD", self.scan(4600))
        self.assertFalse(self.alerts())

    def test_repeated_sample_reset_and_count(self):
        self.policy(stall_minutes=1)
        self.seed()
        self.scan(1061)
        self.scan(1061)
        self.assertProtected()
        self.old["num_seeds"] = 1
        self.scan(1080)
        self.old["num_seeds"] = 0
        self.scan(1090)
        self.scan(1150)
        self.assertProtected()
        self.scan(1151)
        self.assertEqual("lemon", self.active()["source_site"])

    def test_cooldown_and_one_redacted_alert_after_second_confirmation(self):
        self.notify()
        self.first_switch()
        self.assertFalse(self.alerts())
        deadline = 1060 + 6 * 3600
        for at in (deadline-100, deadline-50, deadline-1):
            note = self.scan(at)
        self.assertIn("冷却", note)
        self.assertEqual("lemon", self.active()["source_site"])
        self.assertFalse(self.alerts())
        self.assertIn("上限", self.scan(deadline))
        self.assertEqual("nova", self.active()["source_site"])
        alert, = self.alerts()
        self.assertIn("订阅剧集 第1季 第1集", alert["title"])
        self.assertIn("已跨站换源 2 次", alert["content"])
        for literal in ("规范名", "SECRET", "/demo", self.active()["hash"]):
            self.assertNotIn(literal, str(alert))
        with patch("app.notifications.send_wxpush") as send:
            self.assertTrue(self.app.notifications.deliver_one())
            send.assert_called_once()
        self.qb.rows[self.active()["hash"]]["state"] = "stalledDL"
        with patch.object(self.app.flow, "alternative") as search:
            for at in (0, 30, 60, 90):
                self.scan(deadline + 7*3600 + at)
            search.assert_not_called()
        self.assertEqual(["已受理"], [row["status"] for row in self.alerts()])

    def test_lower_limit_retains_history_and_higher_limit_retains_cooldown(self):
        self.notify()
        self.first_switch()
        self.policy(switch_limit=1)
        with patch.object(self.app.flow, "alternative") as search:
            for at in (1200, 1230, 1260, 1320):
                note = self.scan(at)
            self.assertIn("上限", note)
            self.policy(switch_limit=2)
            for at in (1400, 1430, 1460):
                note = self.scan(at)
            self.assertIn("冷却", note)
            search.assert_not_called()
        self.assertEqual(1, len(self.alerts()))

    def test_alert_requires_confirmation_not_just_attempt(self):
        self.notify()
        self.policy(stall_minutes=1, switch_limit=1)
        self.seed()
        self.scan(1030)
        with patch.object(self.qb, "start", side_effect=Problem("timeout")):
            self.scan(1060)
            self.scan(1170)
        self.assertEqual("pending", self.active()["state"])
        self.assertFalse(self.alerts())
        self.qb.rows[self.active()["hash"]]["state"] = "downloading"
        self.scan(1200)
        self.assertEqual("sent", self.active()["state"])
        self.assertEqual(1, len(self.alerts()))
        self.assertEqual(1200, self.store.rows("SELECT switched_at FROM source_health WHERE previous!=''")[0]["switched_at"])

    def test_unselected_alert_never_replayed(self):
        self.notify(("complete",))
        self.first_switch(switch_limit=1)
        self.notify()
        for at in (1200, 1230, 1260):
            self.scan(at)
        self.assertFalse(self.alerts())
        self.assertEqual("lemon", self.active()["source_site"])

    def test_pause_during_qb_read_cannot_restore_an_old_window(self):
        self.policy(stall_minutes=1)
        self.seed()
        self.scan(1030)

        def pause_resume(_):
            for action in ("pause", "resume"):
                self.app.action("/api/subscription", dict(id=self.sub["id"], action=action))
            return self.qb.rows

        with patch.object(self.qb, "find_many", side_effect=pause_resume) as read:
            self.scan(1060)
            read.assert_called()
        self.assertProtected()
        self.assertEqual(0, self.store.rows("SELECT streak FROM source_health")[0]["streak"])
        self.scan(1130)
        self.assertProtected()

    def test_raise_limit_during_qb_read_avoids_old_limit_alert(self):
        self.notify()
        self.first_switch()
        self.policy(switch_limit=1)
        self.scan(1160)
        self.scan(1190)

        def raise_limit(_):
            self.policy(switch_limit=2)
            return self.qb.rows

        with patch.object(self.qb, "find_many", side_effect=raise_limit) as read:
            self.scan(1220)
            read.assert_called()
        self.assertFalse(self.alerts())
        self.assertEqual(0, self.store.rows("SELECT limit_handled FROM source_health WHERE previous!=''")[0]["limit_handled"])

    def test_bytes_seen_on_start_protect_even_after_session_reset(self):
        self.policy(stall_minutes=1)
        start = self.qb.start

        def transfer(h):
            start(h)
            self.qb.rows[h]["downloaded_session"] = 1

        with patch.object(self.qb, "start", side_effect=transfer):
            self.scan(900)
        self.h, = self.qb.rows
        self.qb.rows[self.h].update(downloaded_session=0, state="stalledDL")
        self.qb.calls.clear()
        self.scan(1000)
        self.scan(1030)
        self.assertIn("已有传输", self.scan(1060))
        self.assertProtected()

    def test_policy_constraints_and_older_client(self):
        for key, low, high in (("stall_checks", 2, 100), ("switch_limit", 1, 63),
                               ("switch_cooldown_hours", 0, 720)):
            for invalid in (False, "3", 2.5, None, low-1, high+1):
                with self.subTest(key=key, value=invalid), self.assertRaises(Problem):
                    self.policy(**{key: invalid})
        self.policy(stall_checks=4, switch_limit=3, switch_cooldown_hours=12)
        old = self.act("config")["plan"]
        for key in ("stall_checks", "switch_limit", "switch_cooldown_hours"):
            old.pop(key)
        self.act("save", **old)
        plan = self.act("config")["plan"]
        self.assertEqual((4, 3, 12), (plan["stall_checks"], plan["switch_limit"], plan["switch_cooldown_hours"]))
        old["stall_minutes"] = 0
        self.store.write("UPDATE settings SET value=? WHERE key='source_plan'", (json.dumps(old),))
        plan = self.act("config")["plan"]
        self.assertEqual((0, 3, 2, 6), (plan["stall_minutes"], plan["stall_checks"],
                                        plan["switch_limit"], plan["switch_cooldown_hours"]))

    def test_upgrade_preserves_old_switch_budget_and_starts_fresh_streak(self):
        self.first_switch()
        job = self.active()
        with self.store.db() as db:
            for column in ("switched_at", "limit_handled", "streak"):
                db.execute("ALTER TABLE source_health DROP COLUMN " + column)
        migrated = fixture.Store(self.store.root)
        row, = migrated.rows("SELECT * FROM source_health WHERE hash=?", (job["hash"],))
        self.assertEqual(job["updated"], row["switched_at"])
        self.assertEqual((0, 0), (row["streak"], row["limit_handled"]))
        self.assertEqual(["bao", "lemon"], source_stall.chain(row))


class Failover(StallCase):
    def setUp(self):
        super().setUp()
        self.policy(stall_minutes=15, stall_checks=2, switch_cooldown_hours=0)

    def test_profile_priority_timing_history_and_no_loop(self):
        self.seed()
        self.scan(1899)
        self.assertProtected()
        note = self.scan(1900)
        self.assertIn("已切换至LemonHD", note)
        self.assertEqual("lemon", self.active()["source_site"])
        self.assertEqual("stoppedDL", self.old["state"])
        new = self.qb.rows[self.active()["hash"]]
        self.assertNotEqual(new["save_path"], self.old["save_path"])
        self.assertEqual({"superseded","sent"}, {j["state"] for j in self.store.dashboard()["history"]})
        self.assertLess([c[0] for c in self.qb.calls].index("rename"), [c[0] for c in self.qb.calls].index("stop"))
        new.update(state="stalledDL")
        self.scan(2000)
        self.scan(2901)
        self.assertEqual("nova", self.active()["source_site"])
        self.qb.rows[self.active()["hash"]].update(state="stalledDL")
        self.scan(3000)
        self.scan(3900)
        self.assertEqual(3,len(self.qb.rows))
        self.assertEqual(2,len([c for c in self.qb.calls if c[0]=="stop"]))
        self.assertEqual({1},self.store.covered(self.sub))
        self.assertNotIn("SECRET",str(self.store.rows("SELECT * FROM source_health")))

    def test_skip_same_hash_and_skip_hr(self):
        self.seed()
        self.fx.raw["lemon"] = self.fx.raw["bao"]
        self.results["nova"].hr = 1
        self.assertIn("未找到",self.scan(1901))
        self.assertProtected()
        self.results["nova"].hr = 0
        self.scan(2802)
        self.assertEqual("nova",self.active()["source_site"])

    def test_promo_cannot_change_after_list(self):
        self.seed()
        self.fx.c.get.side_effect = lambda *a:self.fx.get(*a).replace('"down_multiplier": 0','"down_multiplier": 1')
        self.scan(1900)
        self.assertProtected()

    def test_changed_or_missing_hr_in_detail_blocks_before_fetching_torrent(self):
        self.seed()
        self.fx.c.get.reset_mock()

        def changed(site, url, headers):
            data = self.fx.get(site, url, headers)
            if site in ("lemon", "nova") and "/detail/" in url:
                return data.replace('"hr": 0', '"hr": 1' if site == "lemon" else '"hr": null')
            return data

        self.fx.c.get.side_effect = changed
        self.scan(1900)
        urls = [(c.args[0], c.args[1]) for c in self.fx.c.get.call_args_list]
        self.assertEqual({"lemon", "nova"}, {site for site, url in urls if "/detail/" in url})
        self.assertFalse(any("/download.php" in url for _, url in urls))
        self.assertProtected()

    def test_paid_fallback_is_capped_even_if_subscription_accepts_paid_downloads(self):
        self.store.write("UPDATE subscriptions SET source_free=0")
        for candidate in self.results.values():
            candidate.free, candidate.cost = False, "正常计费"
        def normal(site, *args):
            data = self.fx.get(site, *args)
            return data.replace('"down_multiplier": 0', '"down_multiplier": 1') if isinstance(data, str) else data
        self.fx.c.get.side_effect = normal
        self.seed()
        self.results["lemon"].title = "Show 2026 S01E01-E02 2160p"
        self.fx.raw["lemon"] = fixture.torrent("lemon", [1, 2], "avi")
        # Keep E02 covered so regular gap filling does not submit a second job.
        self.store.write("INSERT INTO manual_episodes VALUES(?,1,2,?)", (self.sub["media_id"], "e"*40))
        self.scan(1901)
        self.assertEqual("nova", self.active()["source_site"])
        self.assertEqual(2, len(self.qb.rows))

    def test_reverse_direction_after_reorder_does_not_repeat_an_old_station(self):
        self.seed()
        self.scan(1900)
        new = self.active()["hash"]
        self.qb.rows[new]["state"] = "stalledDL"
        plan = self.act("config")["plan"]
        plan["profiles"][str(self.sub["id"])] = ["lemon", "bao", "nova"]
        self.act("save", **plan)
        self.fx.raw["bao"] = fixture.torrent("bao", [1], "webm")
        self.scan(2000)
        self.scan(2900)
        self.assertEqual("nova", self.active()["source_site"])

    def test_wrong_kind_substring_and_mismatched_episode(self):
        self.seed()
        self.results["lemon"].title = "Showcase 2026 S01E01 2160p"
        self.results["nova"].title = "Show 2026 S01E02 2160p"
        self.scan(1900)
        self.assertProtected()

    def test_partial_latched_after_stats_reset(self):
        self.seed()
        self.old["downloaded"] = 1
        self.scan(1020)
        self.old["downloaded"] = 0
        self.scan(1040)
        self.assertIn("已有传输",self.scan(1940))
        self.assertProtected()

    def test_no_single_counter_implies_permission(self):
        self.seed()
        for i, (key, value) in enumerate([("downloaded",None),("num_seeds",1),("num_leechs",1),
                                         ("amount_left",0),("dlspeed",5),("upspeed",1),("completed",None),
                                         ("state","pausedDL"),("state","queuedDL"),("state","forcedDL"),
                                         ("state","checkingDL"),("state","stoppedDL")]):
            with self.subTest(field=key, value=value):
                before = self.old[key]
                self.old[key] = value
                self.scan(1900+1000*i)
                self.old[key] = before
                self.scan(2000+1000*i)
                self.assertProtected()

    def test_stop_race_resumes_original_and_abandons_candidate(self):
        self.seed()
        def race(h):
            self.stop(h)
            self.old.update(downloaded=1)
        self.qb.stop = race
        self.assertIn("取消",self.scan(1901))
        self.assertEqual(self.h, self.active()["hash"])
        self.assertEqual("downloading",self.old["state"])
        self.assertEqual([("start",self.h)],[c for c in self.qb.calls if c[0]=="start"])
        self.assertEqual({"cancelled","sent"},{j["state"] for j in self.store.dashboard()["history"]})
        self.assertFalse(self.store.rows("SELECT 1 FROM source_pending"))

    def test_missing_post_never_stops_original(self):
        self.seed()
        with patch.object(self.qb, "add", side_effect=Problem("timeout")) as add:
            self.scan(1901)
            self.scan(2950)
            add.assert_called_once()
        self.assertProtected()
        self.assertIn("取消", str(self.store.dashboard()["history"]))

    def test_stop_reply_lost_after_completion_recovers_seeding(self):
        self.seed()
        def completed(h):
            self.stop(h)
            self.old.update(downloaded=4, progress=1, state="stoppedUP", amount_left=0)
            raise Problem("timeout")
        self.qb.stop = completed
        self.scan(1901)
        self.assertEqual(self.h, self.active()["hash"])
        self.assertEqual([("stop", self.h), ("start", self.h)],
                         [c for c in self.qb.calls if c[0] in ("start", "stop")])
        self.assertEqual(1,self.store.rows("SELECT transferred FROM source_health WHERE hash=?", (self.h,))[0]["transferred"])

    def test_start_timeout_never_blindly_restarts_a_stopped_task(self):
        self.seed()
        with patch.object(self.qb, "start", side_effect=Problem("timeout")) as start:
            self.scan(1901)
            self.assertEqual("pending", self.active()["state"])
            self.assertIn("未重复启动", self.scan(2100))
            start.assert_called_once()
        new = self.active()["hash"]
        self.qb.rows[new]["state"] = "downloading"
        self.scan(2105)
        self.assertEqual("sent", self.active()["state"])
        self.assertFalse(self.store.rows("SELECT * FROM source_pending"))
        self.assertEqual(2, len(self.qb.rows))

    def test_ambiguous_add_after_process_restart_never_replays(self):
        self.seed()
        class Interrupted(Exception):
            pass
        with patch.object(self.qb, "add", side_effect=Interrupted) as add:
            self.scan(1901)
            self.assertTrue(self.store.rows("SELECT * FROM source_pending"))
            self.scan(2000)
            self.scan(3000)
            add.assert_called_once()
        self.assertFalse(self.store.rows("SELECT * FROM source_pending"))
        self.assertProtected()

    def test_fresh_plan_required_even_while_choosing_a_backup(self):
        self.seed()
        def changed(*args):
            if args[0]=="lemon" and "/download.php" in args[1]:
                self.save(0)
            return self.fx.get(*args)
        self.fx.c.get.side_effect = changed
        self.scan(1900)
        self.assertProtected()

    def test_disabled_fallback_station_is_skipped(self):
        self.seed()
        plan = self.act("config")["plan"]
        plan["enabled"].remove("lemon")
        self.act("save", **plan)
        self.scan(1020)
        self.scan(1950)
        self.assertEqual("nova",self.active()["source_site"])

    def test_mandatory_or_unknown_obligation_never_grants_automatic_stop(self):
        for site in ("retro", "dc", "bp", "cola", "unknown"):
            self.assertNotEqual("clear",source_stall.obligation(site, 0))

    def test_newly_arriving_data_during_staging(self):
        self.seed()
        rename = self.qb.rename_file
        def race(*a):
            rename(*a)
            self.old.update(downloaded=1)
        self.qb.rename_file = race
        self.scan(1901)
        self.assertEqual(self.h,self.active()["hash"])
        self.assertFalse(any(c[0] in ("stop","start") for c in self.qb.calls))

    def test_plan_change_and_pause_resets_window(self):
        self.seed()
        self.save(0)
        self.scan(2000)
        self.assertProtected()
        self.save(1)
        self.scan(2010)
        for action in ("pause","resume"):
            self.app.action("/api/subscription",dict(id=self.sub["id"],action=action))
        self.scan(2100)
        self.assertProtected()
        self.scan(2161)
        self.assertEqual("lemon", self.active()["source_site"])

    def test_partial_hr_unknown_and_changed_flag(self):
        self.seed()
        for i,flag in enumerate((1,None)):
            self.store.write("UPDATE source_health SET hr=?", (flag,))
            self.assertIn("H&R",self.scan(1901+i))
            self.assertProtected()
        self.store.write("UPDATE source_health SET hr=0")
        def changed(site,*args):
            data = self.fx.get(site,*args)
            return data.replace('"hr": 0','"hr": 1') if site=="bao" and isinstance(data,str) else data
        self.fx.c.get.side_effect = changed
        self.assertIn("保种标记",self.scan(1904))
        self.assertProtected()

    def test_external_change_rejects_before_add(self):
        self.seed()
        self.old.update(tags="another")
        self.assertIn("归属", self.scan(1900))
        self.assertProtected()

    def test_legacy_job_is_never_adopted(self):
        self.seed()
        self.store.write("DELETE FROM source_health")
        self.scan(1900)
        self.assertProtected()

    def test_reset_after_gap_and_backward_clock(self):
        self.seed()
        for ts in (3000, 2000, 2890):
            self.scan(ts)
            self.assertProtected()

    def test_selective_progress_or_different_files_do_not_switch(self):
        self.seed()
        self.qb.files(self.h)[0].update(progress=.25)
        self.scan(1900)
        self.qb.files(self.h)[0].update(progress=0)
        self.scan(2801)
        self.assertProtected()

    def test_shared_task_keeps_current_download_even_when_tag_matches(self):
        self.seed()
        self.store.write("INSERT INTO manual_episodes VALUES(?,1,2,?)", ("another-series", self.h))
        self.assertIn("共用", self.scan(1900))
        self.assertProtected()

    def test_settings_validation(self):
        self.assertEqual(15, self.act("config")["plan"]["stall_minutes"])
        for v in ("0",False,1.5,-1,1441,None):
            with self.assertRaises(Problem):
                self.save(v)
        self.save(1440)
        self.assertEqual(1440,self.act("config")["plan"]["stall_minutes"])

    def test_manual_download_uses_no_monitor_even_on_active_sub(self):
        pick, = self.act("inspect", **self.fx.data, subscription=str(self.sub["id"]),episodes="1")["choices"]
        self.act("download", ticket=pick["ticket"], save_path="/demo")
        self.h, = self.qb.rows
        self.qb.rows[self.h]["state"] = "stalledDL"
        self.qb.calls.clear()
        for at in (1000,2000):
            self.scan(at)
        self.assertFalse(self.store.rows("SELECT * FROM source_health"))
        self.assertProtected()
