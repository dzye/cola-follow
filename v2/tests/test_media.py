"""No network: synthetic qB, v2 API and disposable local directories."""

import os
import shutil
import subprocess
import unittest
from unittest.mock import patch

import test_maintenance as fx

from cola2 import delivery, media, metadata, notifications, scraping, subtitles
from cola2.common import now
from cola2.legacy.clients import Problem
from cola2.legacy.subtitles import storage


class Media(unittest.IsolatedAsyncioTestCase):
    for name in (
        "admin",
        "member",
        "search",
        "submit",
        "records",
        "response",
        "make",
        "path",
        "call",
        "complete",
        "update",
        "post",
        "get",
        "fixture",
    ):
        locals()[name] = getattr(fx.Maintenance, name)
    qb = None
    lost = False

    async def asyncSetUp(self):
        start = media.start

        def setup(store, hub):
            start(store, hub)()

        with patch.object(media, "start", setup):
            await fx.Maintenance.asyncSetUp(self)
        with self.store.transaction() as db:
            self.uid = db.execute("SELECT id FROM users").fetchone()[0]
        self.mount = self.local / "isolated"
        self.lib = self.local / "library"
        self.folder = self.lib / "movie"
        self.folder.mkdir(parents=True)
        (self.lib / ".cola2-volume").write_text("media")
        self.video = self.folder / "Sample.mkv"
        self.video.write_bytes(b"sample")
        os.utime(self.video, (now() - 7200, now() - 7200))
        patch.dict(
            os.environ,
            COLA2_SUBTITLE_MEDIA_ROOT=str(self.mount),
            COLA2_SUBTITLE_QB_ROOT="/isolated",
        ).start()
        self.hub.media.update(
            scraper_root=str(self.lib),
            volume="media",
            host="/media",
            allow_write=True,
            allow_scrape=True,
            allow_subtitles=True,
            assrt="testing",
            tmdb="read-key",
            wxpush={
                self.uid: dict(url="http://test.invalid:3939", token="user-token"),
                "system": dict(url="http://test.invalid:3939", token="system-token"),
            },
        )

    def process(self, kind):
        self.assertTrue(media.process(self.store, self.hub, kind))

    def tick(self):
        self.update("UPDATE media_plans SET due=1 WHERE enabled")
        media.schedule(self.store, self.hub)

    async def save(self, kind, cfg, status=200, rev=1):
        r = await self.c.put("media/" + kind, json=cfg, headers={"If-Match": str(rev)})
        self.assertEqual(r.status_code, status, r.text)

    async def log(self, kind):
        path = "system" if kind in ("scrape", "system_notify") else "me"
        return (await self.get(path + "/tasks?view=history&kind=" + kind))["items"]

    async def test_personal_shelf_metadata_and_explicit_clear(self):
        await self.fixture()
        rid = (await self.records())[0]["id"]
        sub = (await self.get("me/subscriptions"))["items"][0]
        self.assertEqual(sub["recordedEpisodes"], 1)
        with patch.object(
            metadata,
            "fetch",
            return_value=dict(
                results=[
                    dict(
                        id=42,
                        name="山海",
                        first_air_date="2024-01-01",
                        genres=[dict(name="剧情")],
                        vote_count=12,
                        vote_average=8.4,
                        overview="海边的故事",
                        poster_path="/coast.jpg",
                    )
                ]
            ),
        ):
            candidate = (
                await self.post(
                    "me/metadata/search", dict(object=rid, type="tv", query="Harbor")
                )
            )[0]
        await self.post(
            "me/metadata",
            dict(object=rid, candidate=candidate["candidate"], action="bind"),
            rev=1,
        )

        async def shelf():
            return (await self.get("me/subscriptions"))["items"][0]

        info = (await shelf())["metadata"]
        self.assertEqual(info["object"], rid)
        self.assertEqual(info["rating"], 8.4)
        self.assertNotIn("overview", info)
        self.assertNotIn("genres", info)
        info = (await self.get("me/subscriptions/" + sub["id"]))["metadata"]
        self.assertEqual(info["genres"], ["剧情"])
        self.assertEqual(info["overview"], "海边的故事")
        self.assertTrue(info["poster"])
        await self.post("me/metadata", dict(object=sub["id"], action="clear"), rev=1)
        self.assertNotIn("metadata", await shelf())
        self.assertIn("metadata", (await self.records())[0])

    async def test_link_undo_isolation_and_cache(self):
        await self.fixture()
        rid = (await self.records())[0]["id"]
        url = "me/metadata"
        with patch.object(
            metadata,
            "fetch",
            return_value=dict(
                results=[dict(id=8, name="新名字", poster_path="//invalid.test/x.jpg")]
            ),
        ) as fetch:
            for _ in range(2):
                items = await self.post(
                    url + "/search", dict(object=rid, type="tv", query="Harbor")
                )
            fetch.assert_called_once()
        self.assertFalse(items[0]["poster"])
        self.assertNotIn("overview", items[0])
        detail = url + "/" + rid + "/candidate?candidate=" + items[0]["candidate"]
        self.assertIn("overview", await self.get(detail))
        b = dict(object=rid, candidate=items[0]["candidate"], action="bind")
        await self.post(url, b, rev=1)
        self.assertEqual((await self.c.get(detail)).status_code, 409)
        self.assertEqual((await self.records())[0]["metadata"]["title"], "新名字")
        self.assertEqual(list(self.folder.iterdir()), [self.video])
        await self.post(url, b, 409, rev=2)
        await self.post(url, dict(object=rid, action="undo"), rev=2)
        self.assertNotIn("metadata", (await self.records())[0])
        self.assertGreaterEqual(len(await self.log("metadata")), 1)
        await self.member(self.c)
        self.assertEqual((await self.c.get(url + "/" + rid)).status_code, 404)
        self.assertEqual((await self.c.get("media/scrape")).status_code, 403)
        self.assertEqual((await self.c.get("media/system_notify")).status_code, 403)
        self.assertFalse(await self.log("metadata"))

    async def preview(self, **kwargs):
        return (
            await self.post("admin/scrape/preview", dict(folder="movie", **kwargs))
        )["preview"]

    async def run_preview(self, key):
        await self.post("admin/scrape/run", dict(preview=key))
        self.process("scrape")

    async def test_inspect_scope_replay_and_drift(self):
        (self.lib / "link").symlink_to(self.folder)
        for folder in ["", "..", "link", "/", "movie/.."]:
            await self.post("admin/scrape/preview", dict(folder=folder), 422)
        key = await self.preview()
        await self.run_preview(key)
        await self.post("admin/scrape/run", dict(preview=key), 409)
        run = (await self.get("media/scrape"))["history"][0]
        self.assertNotIn("detail", run)
        self.assertTrue(run["hasDetail"])
        self.assertIn(
            "缺 NFO", (await self.get("media/scrape/history/" + run["id"]))["detail"]
        )
        key = await self.preview()
        self.video.write_bytes(b"different")
        await self.run_preview(key)
        self.assertIn("预览后变化", (await self.log("scrape"))[0]["summary"])
        self.assertEqual(list(self.folder.iterdir()), [self.video])

    async def test_movie_write_and_stable_replay(self):
        with patch.object(
            metadata, "fetch", return_value=dict(id=7, title="片名", overview="x & y")
        ):
            for _ in range(2):
                await self.run_preview(
                    await self.preview(kind="tmdb", id=7, images=False)
                )
        nfo = self.video.with_suffix(".nfo")
        self.assertIn("x &amp; y", nfo.read_text())
        self.assertIn("写入 0", (await self.log("scrape"))[0]["summary"])
        self.assertEqual(self.video.read_bytes(), b"sample")

    async def test_scheduled_movie_waits_for_named_download_and_never_overwrites(self):
        key = "b" * 40
        target = dict(id=603, torrent=key, filename=self.video.name)
        cfg = dict(
            enabled=True, takeover=True, folder="movie", images=False, movie=target
        )
        await self.save(
            "scrape", dict(cfg, movie=dict(target, filename="../Other.mkv")), 422
        )
        await self.save("scrape", cfg)
        self.assertEqual((await self.get("media/scrape"))["policy"]["movie"], target)
        row = dict(
            hash=key,
            save_path="/media/movie",
            state="stalledUP",
            progress=1,
            completion_on=now(),
        )
        self.fake.tasks[key] = row
        self.fake.entries[key] = [
            dict(name=self.video.name, progress=1, priority=1, size=6)
        ]
        nfo = self.video.with_suffix(".nfo")
        with patch.object(
            metadata, "fetch", return_value=dict(id=603, title="Movie")
        ) as fetch:
            self.tick()
            self.process("scrape")
            self.assertEqual((await self.log("scrape"))[0]["status"], "skipped")
            self.assertFalse(nfo.exists())
            row["completion_on"] -= 3600
            row["save_path"] = "/media/other"
            self.tick()
            self.process("scrape")
            self.assertEqual((await self.log("scrape"))[0]["status"], "failed")
            fetch.assert_not_called()
            row["save_path"] = "/media/movie"
            self.tick()
            self.process("scrape")
            self.assertIn("<tmdbid>603</tmdbid>", nfo.read_text())
            self.assertEqual((await self.log("scrape"))[0]["trigger"], "scheduled")
            nfo.write_text("existing")
            self.tick()
            self.process("scrape")
            self.assertEqual(nfo.read_text(), "existing")
            self.assertEqual((await self.log("scrape"))[0]["status"], "skipped")
            self.hub.client = "other"
            self.tick()
            self.assertFalse((await self.get("media/scrape"))["policy"]["enabled"])

    async def test_movie_rechecks_download_before_publishing(self):
        key = "c" * 40
        target = dict(id=603, torrent=key, filename=self.video.name)
        cfg = dict(
            enabled=True, takeover=True, folder="movie", images=False, movie=target
        )
        await self.save(
            "scrape", dict(cfg, movie=dict(target, filename="bad.strm")), 422
        )
        await self.save("scrape", cfg)
        row = dict(
            hash=key,
            save_path="/media/movie",
            state="stalledUP",
            progress=1,
            completion_on=now() - 7200,
        )
        self.fake.tasks[key] = row
        entry = dict(name=self.video.name, progress=1, priority=1, size=6)
        self.fake.entries[key] = [entry]
        with patch.object(metadata, "fetch") as fetch:
            for field, value in (("size", 7), ("priority", 0), ("name", "Other.mkv")):
                with patch.dict(entry, {field: value}):
                    self.tick()
                    self.process("scrape")
                    self.assertEqual((await self.log("scrape"))[0]["status"], "failed")
            fetch.assert_not_called()

            def changed(*args):
                row["progress"] = 0.5
                return dict(id=603, title="Movie")

            fetch.side_effect = changed
            self.tick()
            self.process("scrape")
            fetch.assert_called_once()
            self.assertEqual((await self.log("scrape"))[0]["status"], "failed")
            self.assertEqual(list(self.folder.iterdir()), [self.video])

    async def test_scan_directory(self):
        url = "admin/scrape/scan-directory?folder="
        self.assertIn("movie", (await self.get(url))["children"])
        self.assertEqual((await self.get(url + "movie"))["path"], "/media/movie")
        with patch.object(media.os, "access", return_value=False):
            self.assertFalse((await self.get(url + "movie"))["writable"])
        for bad in ("../", "missing"):
            self.assertEqual((await self.c.get(url + bad)).status_code, 422)
        await self.save("scrape", dict(enabled=True, takeover=True, folder=""), 422)
        await self.save(
            "scrape", dict(enabled=True, takeover=True, folder="missing"), 422
        )

    async def test_verified_writer(self):
        from types import SimpleNamespace

        gate = SimpleNamespace(read=lambda: dict(writer="v2", generation="a"))
        state = SimpleNamespace(writer_gate=gate, writer_generation="a")
        req = SimpleNamespace(app=SimpleNamespace(state=state))
        self.assertTrue(media.verified_writer(req))
        state.writer_generation = "b"
        from fastapi import HTTPException

        with self.assertRaises(HTTPException):
            media.verified_writer(req)
        with patch.object(media, "verified_writer", return_value=True):
            await self.save("scrape", dict(enabled=True, folder="movie"))

    async def test_takeover_and_stop(self):
        await self.save("scrape", dict(enabled=True, folder="movie"), 422)
        await self.save("scrape", dict(enabled=True, folder="movie", takeover=True))
        self.tick()
        self.assertEqual((await self.get("media/scrape"))["pending"], 1)
        await self.post("admin/scrape/stop")
        self.assertFalse(media.process(self.store, self.hub, "scrape"))
        self.tick()
        with patch.object(scraping.work, "run_cli", side_effect=Problem("无结果")):
            self.process("scrape")
        self.assertEqual((await self.log("scrape"))[0]["status"], "failed")

    def test_language_uses_main_audio_before_linked_original(self):
        main = subtitles.media.main_audio
        en = dict(codec_type="audio", tags={"language": "eng"})
        zh = dict(codec_type="audio", tags={"language": "zho"})
        self.assertEqual(main([zh, dict(en, disposition={"default": 1})]), "eng")
        self.assertEqual(main([dict(en, disposition={"comment": 1}), zh]), "zho")
        self.assertEqual(main([dict(en, codec_type="subtitle")]), "")
        original = {"originalLanguage": "en"}
        self.assertFalse(subtitles.english_audio("zho", original))
        self.assertTrue(subtitles.english_audio("", original))
        self.assertTrue(subtitles.english_audio("en-US", None))
        self.assertFalse(subtitles.english_audio("", None))

    def test_bilingual_across_sources_and_safe_fallback(self):
        from types import SimpleNamespace

        def choose(scores, english=True, languages=None, manual=False):
            calls = []

            def search(site, *args):
                calls.append(site)
                return [
                    dict(site=site, id=str(i), names=[])
                    for i in range(len(scores[site]))
                ]

            def matches(v, item, *args):
                site = item["site"]
                score, lang = scores[site][int(item["id"])]
                yield dict(
                    site=site,
                    lang=lang,
                    score=score,
                    format="srt",
                    data=(site + item["id"]).encode(),
                )

            cfg = subtitles.Policy().model_dump()
            if languages:
                cfg["languages"] = languages
            providers = SimpleNamespace(search=search, download=lambda *_: b"")
            hub = SimpleNamespace(
                media={"assrt": "test", "subdl": "test"}, providers=providers
            )
            with (
                patch.object(subtitles.match, "eligible", return_value=True),
                patch.object(subtitles.match, "matches", side_effect=matches),
            ):
                rows = subtitles.candidates(
                    hub, cfg, dict(manual=manual), dict(english_audio=english), 100, []
                )
            return [(r["score"], r["lang"]) for r in rows], calls

        scores = dict(assrt=[(99, "简中")], subdl=[(85, "简英")])
        rows, calls = choose(scores)
        self.assertEqual(calls, ["assrt", "subdl"])
        self.assertEqual(rows[0], (85, "简英"))
        self.assertEqual(choose(scores, english=False)[1], ["assrt"])
        self.assertEqual(choose(scores, languages=["简中", "简英"])[1], ["assrt"])
        scores["subdl"] = [(84, "简英"), (100, "繁英")]
        self.assertEqual(choose(scores)[0][0], (99, "简中"))
        scores["assrt"] = [(98, "简中"), (90, "简英"), (93, "简英")]
        self.assertEqual(choose(scores)[0][0], (90, "简英"))
        self.assertEqual(choose(scores, manual=True)[0][0], (93, "简英"))
        scores["assrt"] = [(99, "简中")] * 3 + [(100, "简英")]
        scores["subdl"] = []
        self.assertEqual(len(choose(scores)[0]), 3)

    async def sub(self, rid, action, **extra):
        await self.post("me/subtitles", dict(records=[rid], action=action, **extra))
        self.process("subtitle")
        return (await self.get("me/subtitles?recordId=" + rid))["items"][0]

    async def test_sidecar_shared_and_ownership(self):
        key, path, _ = await self.fixture()
        rid = (await self.records())[0]["id"]
        name = next(path.iterdir())
        side = name.with_suffix(".zh-CN.srt")
        side.write_text("mine")
        self.assertEqual((await self.sub(rid, "local"))["state"], "exists")
        self.fake.tasks[key]["tags"] = "wrong"
        self.assertEqual((await self.sub(rid, "local"))["state"], "failed")
        self.assertEqual(side.read_text(), "mine")
        await self.member(self.c)
        await self.post("me/subtitles", dict(records=[rid], action="ignore"), 409)
        self.assertFalse((await self.get("me/subtitles"))["items"])

    async def search_sub(self, rid, score=81):
        candidate = dict(
            lang="简中",
            format="srt",
            score=score,
            reason="需核对",
            site="assrt",
            data=b"subtitle",
            name="sample.srt",
        )
        with (
            patch.object(subtitles.media, "inspect", return_value=(3600, [], "", "")),
            patch.object(subtitles, "candidates", return_value=[candidate]),
        ):
            r = await self.sub(rid, "search")
            self.assertEqual(r["state"], "review", r)
            self.assertNotIn("choices", r)
            self.assertGreater(r["choiceCount"], 0)
            return (await self.get("me/subtitles/" + rid + "/choices"))[0]["id"]

    async def test_pack_sidecar_manual_confirm_and_changed_bytes(self):
        _, path, _ = await self.fixture((1, 2))
        rid = (await self.records())[0]["id"]
        pick = await self.search_sub(rid, 99)
        self.assertFalse(list(path.glob("*.srt")))
        self.assertEqual((await self.sub(rid, "apply", choice=pick))["state"], "saved")
        side = next(path.glob("*.srt"))
        side.write_text("edited")
        pick = await self.search_sub(rid)
        self.assertEqual((await self.sub(rid, "apply", choice=pick))["state"], "failed")
        self.assertEqual(side.read_text(), "edited")
        self.assertTrue(await self.log("subtitle"))

    async def test_automatic_missing_retry_and_cancel(self):
        await self.save("subtitle", dict(enabled=True, hardsub=False))
        await self.fixture()
        self.tick()
        with (
            patch.object(subtitles.media, "inspect", return_value=(3600, [], "", "")),
            patch.object(subtitles, "candidates", return_value=[]),
        ):
            self.process("subtitle")
        r = (await self.get("me/subtitles"))["items"][0]
        self.assertEqual(r["state"], "missing", r)
        self.assertGreater(r["queue"]["due"], now() + 7100)
        await self.save("subtitle", dict(enabled=False), rev=2)
        self.assertFalse((await self.get("media/subtitle"))["pending"])

    async def test_notification_merge_redaction_and_cancel(self):
        cfg = dict(enabled=True, events=["sent", "complete"])
        await self.save("notify", cfg)
        await self.fixture((1, 2))
        self.tick()
        self.tick()
        self.assertEqual((await self.get("media/notify"))["pending"], 2)
        with patch.object(
            notifications.wxpush, "send_wxpush", side_effect=Problem("断开", "retry")
        ) as send:
            self.process("notify")
            self.assertNotIn("Harbor", send.call_args.args[-1])
            self.assertIn("共 2", send.call_args.args[-1])
            self.assertEqual(send.call_args.args[1], "user-token")
        await self.save("notify", cfg, rev=2)
        self.tick()
        self.assertFalse(media.process(self.store, self.hub, "notify"))
        self.assertIn("重试", (await self.log("notify"))[0]["summary"])
        self.assertNotIn("user-token", str(await self.get("media/notify")))
        self.assertNotIn("Harbor", str(await self.get("system/tasks")))

    async def test_no_history_or_redirect_to_new_channel(self):
        await self.fixture()
        await self.save("notify", dict(enabled=True, events=["sent", "complete"]))
        self.tick()
        self.assertFalse(media.process(self.store, self.hub, "notify"))
        await self.post("media/system_notify/test")
        with patch.object(notifications.wxpush, "send_wxpush") as send:
            self.process("system_notify")
            self.assertEqual(send.call_args.args[1], "system-token")
        self.assertIn("已受理", (await self.log("system_notify"))[0]["summary"])
        await self.member(self.c)
        await self.post("media/notify/test")
        with patch.object(notifications.wxpush, "send_wxpush") as send:
            self.process("notify")
            send.assert_not_called()
        self.assertIn("单独配置", (await self.log("notify"))[0]["summary"])

    async def test_stall_observation_resets_on_pause(self):
        key = self.make([1])
        await self.submit([1])
        row = self.fake.tasks[key]
        for state, expected in [
            ("stalledDL", True),
            ("stoppedDL", False),
            ("checkingDL", False),
        ]:
            row.update(state=state, dlspeed=0)
            with self.store.transaction() as db:
                op = db.execute("SELECT * FROM operations").fetchone()
            delivery.reconcile(self.store, None, op, self.hub)
            with self.store.transaction() as db:
                self.assertEqual(
                    bool(db.execute("SELECT idle_from FROM operations").fetchone()[0]),
                    expected,
                )

    @unittest.skipUnless(
        shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs FFmpeg"
    )
    async def test_real_probe_synthetic_video(self):
        src = self.mount / "video.mkv"
        sub = self.mount / "sample.srt"
        sub.write_text("1\n00:00:00,000 --> 00:00:00,900\n测试字幕\n")
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=size=64x64:duration=1",
                "-i",
                str(sub),
                "-metadata:s:s:0",
                "language=chi",
                "-c:v",
                "ffv1",
                "-c:s",
                "srt",
                str(src),
            ],
            check=True,
        )
        with storage.video("/isolated/video.mkv", src.stat().st_size) as (fd, _, _):
            self.assertEqual(subtitles.media.inspect(fd)[2], "已有内封中文")

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg")
    async def test_english_video_prefers_actual_bilingual_body(self):
        from types import SimpleNamespace

        src = self.mount / "Lab.1999.1080p.BluRay-GROUP.mkv"
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-nostdin",
                "-f",
                "lavfi",
                "-i",
                "color=size=64x64:rate=1:duration=10",
                "-f",
                "lavfi",
                "-i",
                "anullsrc=r=8000:cl=mono:d=10",
                "-metadata:s:a:0",
                "language=eng",
                "-c:v",
                "ffv1",
                "-c:a",
                "pcm_s16le",
                str(src),
            ],
            check=True,
        )
        with src.open("rb") as f:
            duration, tracks, note, audio = subtitles.media.inspect(f.fileno())
        self.assertEqual((tracks, note, audio), ([], "", "eng"))

        def body(english):
            return "".join(
                f"{i}\n00:00:0{i},000 --> 00:00:0{i},900\n我们正在测试字幕\n{english}\n\n"
                for i in range(1, 10)
            ).encode()

        def search(site, *args):
            release = src.stem if site == "assrt" else src.stem.replace("-GROUP", "")
            return [
                dict(
                    release=release + ".srt",
                    title="Lab",
                    id="1",
                    site=site,
                    group="",
                    names=[],
                )
            ]

        def download(item, key):
            return body("Test line" if item["site"] == "subdl" else "")

        self.hub.media["subdl"] = "test"
        self.hub.providers = SimpleNamespace(search=search, download=download)
        video = subtitles.match.metadata(src.name, {})
        video["english_audio"] = subtitles.english_audio(audio, None)
        rows = subtitles.candidates(
            self.hub,
            subtitles.Policy().model_dump(),
            {},
            video,
            duration,
            list(range(1, 10)),
        )
        self.assertEqual([r["lang"] for r in rows], ["简英", "简中"])
        self.assertGreaterEqual(rows[0]["score"], 85)
        self.assertGreater(rows[1]["score"], rows[0]["score"])

        # Exercise the scheduled discovery and save path, with no manual choice.
        key = "d" * 40
        self.fake.tasks[key] = dict(
            hash=key,
            save_path="/qb/isolated",
            state="stalledUP",
            added_on=1,
            tags="test-lang",
            progress=1,
        )
        self.fake.entries[key] = [
            dict(
                name=src.name, index=0, priority=1, progress=1, size=src.stat().st_size
            )
        ]
        self.hub.media.update(external_owner=self.uid, external_root="/qb/isolated")
        with (
            patch.dict(
                os.environ,
                COLA2_SUBTITLE_MEDIA_ROOT=str(self.local),
                COLA2_SUBTITLE_QB_ROOT="/qb",
            ),
            patch.object(subtitles.media, "reference", return_value=list(range(1, 10))),
        ):
            await self.save(
                "subtitle",
                dict(enabled=True, external=True, tag="test-lang", hardsub=False),
            )
            self.tick()
            self.process("subtitle")
            self.process("subtitle")
            result = (await self.get("me/subtitles"))["items"][0]
            self.assertEqual(result["state"], "saved", result)
            self.assertIn("简英", result["summary"])
            self.assertEqual(
                src.with_suffix(".zh-CN.srt").read_bytes(), body("Test line")
            )

    async def test_trusted_auto_and_no_cross_account(self):
        self.hub.media["tmdb_ids"] = {"tv:other": 7}
        await self.save("metadata", dict(enabled=True, scope="both"))
        await self.fixture()
        self.tick()
        self.assertFalse(media.process(self.store, self.hub, "metadata"))
        record = (await self.records())[0]
        self.hub.media["tmdb_ids"] = {record["work"]: 7}
        self.tick()
        self.assertFalse((await self.get("media/metadata"))["policy"]["enabled"])
        await self.save("metadata", dict(enabled=True, scope="both"), rev=3)
        self.update("UPDATE media_plans SET since=0")
        self.tick()
        with patch.object(
            metadata,
            "fetch",
            return_value=dict(id=7, name="远岸", vote_average=8.8, vote_count=3),
        ) as call:
            self.process("metadata")
            self.process("metadata")
            call.assert_called_once()
        self.assertEqual((await self.records())[0]["metadata"]["title"], "远岸")
        await self.post("admin/metadata/clear")
        self.assertEqual((await self.get("media/metadata"))["cache"], 0)
        await self.member(self.c)
        await self.post("admin/metadata/clear", code=403)
        self.assertFalse(await self.log("metadata"))

    async def test_external_tag_and_category_admin_only(self):
        self.hub.media.update(external_owner=self.uid, external_root="/outside")
        key = "a" * 40
        row = dict(
            hash=key,
            save_path="/outside/videos",
            state="stalledUP",
            added_on=1,
            tags="mine",
            category="other",
            progress=1,
        )
        self.fake.tasks[key] = row
        self.fake.entries[key] = [
            dict(name="Test.S01E01.mkv", index=0, priority=1, progress=1, size=12)
        ]
        path = self.local / "outside/videos"
        path.mkdir(parents=True)
        (path / "Test.S01E01.mkv").write_bytes(b"x" * 12)
        (path / "Test.S01E01.zh.srt").write_bytes(b"existing")
        with patch.dict(
            os.environ,
            COLA2_SUBTITLE_MEDIA_ROOT=str(self.local),
            COLA2_SUBTITLE_QB_ROOT="/qb",
        ):
            self.hub.media.update(external_root="/qb/outside")
            row["save_path"] = "/qb/outside/videos"
            cfg = dict(enabled=True, external=True, category="shows", tag="mine")
            await self.save("subtitle", cfg)
            self.tick()
            self.process("subtitle")
            self.assertFalse((await self.get("me/subtitles"))["items"])
            row["category"] = "shows"
            self.tick()
            self.process("subtitle")
            self.process("subtitle")
            result = (await self.get("me/subtitles"))["items"][0]
            self.assertTrue(result["external"])
            self.assertEqual(result["state"], "exists", result)
            self.assertFalse(await self.records())
            await self.member(self.c)
            await self.save("subtitle", cfg, 403)
            self.assertFalse((await self.get("me/subtitles"))["items"])

    async def test_shared_video_confirm_never_modifies_shared_bytes(self):
        _, path, _ = await self.fixture(sub=False)
        rid = (await self.records())[0]["id"]
        pick = await self.search_sub(rid)
        original = dict(self.c.cookies)
        await self.member(self.c)
        await self.submit([1], key="second-user")
        self.c.cookies.clear()
        self.c.cookies.update(original)
        r = await self.sub(rid, "apply", choice=pick)
        self.assertIn("共享", r["summary"])
        self.assertFalse(list(path.glob("*.srt")))

    async def test_fnos_encrypted_and_revoked(self):
        session = dict(
            username="viewer",
            password="never-store-clear",
            token="abc",
            host="/media",
            endpoint="http://example.invalid",
        )
        with (
            patch.object(scraping.media, "BASE", session["endpoint"]),
            patch.object(scraping.auth, "login", return_value=session),
            patch.object(scraping.auth, "logout", side_effect=Problem("离线")),
        ):
            await self.post(
                "admin/scrape/login",
                dict(username="viewer", password=session["password"]),
            )
            with self.store.transaction() as db:
                self.assertNotIn(
                    session["password"],
                    db.execute("SELECT session FROM fnos").fetchone()[0],
                )
            self.assertEqual(scraping.session(self.store, self.hub), session)
            self.assertNotIn(session["password"], str(await self.get("media/scrape")))
            self.assertEqual(
                (await self.c.delete("admin/scrape/login")).status_code, 200
            )
            self.assertFalse((await self.get("media/scrape"))["fnos"])
            self.assertIn("未确认", (await self.log("scrape"))[0]["summary"])

    async def test_real_zip_ranking_and_wrong_episode(self):
        import io
        import zipfile

        name = "Harbor.S01E01.1080p.WEB-DL-GROUP"
        v = subtitles.match.metadata(
            name + ".mkv", dict(title="Harbor", season=1, label=1)
        )
        item = dict(release=name, title="Harbor", group="GROUP", id="1", site="assrt")
        body = "".join(
            f"{i}\n00:00:0{i},000 --> 00:00:0{i},900\n我们在这里看到了什么\n\n"
            for i in range(1, 10)
        )
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as z:
            for file in (
                name + ".srt",
                name.replace("E01", "E02") + ".srt",
                "../bad.srt",
            ):
                z.writestr(file, body)
        options = list(
            subtitles.match.matches(
                v, item, archive.getvalue(), 10, [], subtitles.Policy().model_dump()
            )
        )
        self.assertEqual([x["name"] for x in options], [name + ".srt"])

    async def test_site_incident_suppression_and_recovery(self):
        await self.save(
            "system_notify", dict(enabled=True, events=["site_error", "site_recovered"])
        )
        with patch.object(notifications.wxpush, "send_wxpush") as send:
            for _ in range(2):
                notifications.site_result(self.store, "blue", Problem("offline"))
            self.assertFalse(media.process(self.store, self.hub, "system_notify"))
            for _ in range(3):
                notifications.site_result(self.store, "blue", Problem("offline"))
            self.process("system_notify")
            self.assertFalse(media.process(self.store, self.hub, "system_notify"))
            notifications.site_result(self.store, "blue")
            self.process("system_notify")
            notifications.site_result(
                self.store, "blue", Problem("private-error", "site_auth")
            )
            self.process("system_notify")
            self.assertEqual(send.call_count, 3)
            self.assertNotIn("private-error", str(send.call_args_list))

    async def test_wxpush_response_required(self):
        from unittest.mock import MagicMock

        opener = MagicMock()
        response = opener.open.return_value.__enter__.return_value
        response.status = 200
        send = notifications.wxpush.send_wxpush
        with patch.object(
            notifications.wxpush.request, "build_opener", return_value=opener
        ):
            response.read.return_value = b'{"msg":"ok"}'
            with self.assertRaises(Problem):
                send("https://example.invalid", "key", "test", "content")
            response.read.return_value = (
                b'{"msg":"Successfully sent messages to 1 user(s). First response: ok"}'
            )
            send("https://example.invalid", "key", "test", "content")
            r = opener.open.call_args.args[0]
            self.assertEqual(r.full_url, "https://example.invalid/wxsend")
            self.assertEqual(r.get_header("Authorization"), "Bearer key")
