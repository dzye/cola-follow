"""No outside network, download directories, libraries or real recipients."""

import asyncio
import os
import threading
import unittest
from unittest.mock import patch
from xml.etree import ElementTree

import test_media as fx

from cola2 import (
    import_media,
    media,
    metadata,
    notifications,
    pipeline,
    scraping,
    subtitles,
)
from cola2.legacy.scraper import sync

NATIVE_START = media.start


class Pipeline(unittest.IsolatedAsyncioTestCase):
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
        "save",
        "tick",
        "process",
    ):
        locals()[name] = getattr(fx.Media, name)
    qb = None
    lost = False
    indexed = True
    ambiguous = False
    score = 93
    endpoint = "admin/pipeline"

    async def asyncSetUp(self):
        await fx.Media.asyncSetUp(self)
        self.stop = threading.Event()
        self.dest = self.lib / "imports"
        self.dest.mkdir()
        self.hub.media.update(import_folder="imports")
        patch.object(pipeline, "STABLE", -1).start()
        patch.object(scraping.media, "BASE", "http://fake.invalid").start()
        patch.object(scraping.auth, "ensure", side_effect=lambda s: s).start()
        scraping.remember(
            self.store,
            dict(
                server="s",
                uid="u",
                host="/media",
                endpoint=scraping.media.BASE,
                token="fake",
            ),
        )
        self.libs = [dict(guid="library_1", dir_list=["/media/imports"])]
        patch.object(scraping.media.Client, "list", return_value=self.libs).start()
        patch.object(sync, "_read", side_effect=self.read).start()
        patch.object(metadata, "fetch", side_effect=self.tmdb).start()
        patch.object(
            subtitles.media, "inspect", return_value=(3600, [], "", "eng")
        ).start()
        patch.object(subtitles.media, "reference", return_value=[]).start()
        patch.object(subtitles.hardsubs, "detect", return_value="").start()
        self.choices = patch.object(
            subtitles, "candidates", side_effect=self.candidates
        ).start()
        self.sent = patch.object(notifications.wxpush, "send_wxpush").start()

    def read(self, client, url, body=None):
        files = sorted(self.dest.rglob("*.mkv")) if self.indexed else []

        def episode(i):
            doc = ElementTree.parse(files[i].with_suffix(".nfo"))
            return dict(
                season_number=int(doc.findtext("season")),
                episode_number=int(doc.findtext("episode")),
            )

        if url == "/item/list":
            self.assertEqual(body["ancestor_guid"], "library_1")
            self.assertEqual(body["tags"]["type"], ["Episode"])
            return dict(
                list=[
                    dict(guid="episode_" + str(i), type="Episode", **episode(i))
                    for i in range(len(files))
                ]
            )
        i = int(url[-1])
        return [
            dict(
                item_guid="episode_" + str(i),
                file_path="/media/" + files[i].relative_to(self.lib).as_posix(),
                **episode(i),
            )
        ]

    def test_episode_receipt_requires_matching_file_and_episode(self):
        row = dict(guid="episode_1", type="Episode", season_number=2, episode_number=1)
        file = dict(
            item_guid=row["guid"],
            file_path="/test.mkv",
            season_number=2,
            episode_number=1,
        )

        def check(item, files):
            with patch.object(sync, "_read", side_effect=[dict(list=[item]), files]):
                return sync.lookup(None, "library_1", {"/test.mkv"}, episode=(2, 1))[
                    "/test.mkv"
                ]

        self.assertEqual(check(row, [file]), {"episode_1"})
        self.assertFalse(check(dict(row, type="TV"), [file]))
        self.assertFalse(check(dict(row, season_number=1), [file]))
        self.assertFalse(check(row, [dict(file, episode_number=2)]))
        self.assertFalse(check(row, [dict(file, item_guid="episode_2")]))
        self.assertFalse(check(row, [file, dict(file, file_path="/other.mkv")]))
        self.assertFalse(check(row, [dict(file, file_path="/other/test.mkv")]))

    def test_movie_lookup_does_not_accept_episode_paths(self):
        rows = [
            dict(guid="episode_1", type="Episode"),
            dict(guid="movie_001", type="Movie"),
        ]
        with patch.object(
            sync, "_read", side_effect=[dict(list=rows), [dict(file_path="/test.mkv")]]
        ) as read:
            ids = sync.lookup(None, "library_1", {"/test.mkv"})
        self.assertEqual(ids["/test.mkv"], {"movie_001"})
        self.assertNotIn("Episode", read.call_args_list[0].args[2]["tags"]["type"])

    def tmdb(self, url, key):
        if "image.tmdb.org" in url:
            return b"poster"
        if "/episode/" in url:
            e = int(url.partition("/episode/")[2].partition("?")[0])
            return dict(id=100 + e, name=f"第{e}集", season_number=1, episode_number=e)
        item = dict(
            id=99,
            name="港湾",
            original_name="Harbor",
            first_air_date="2024-01-01",
            poster_path="/poster.jpg",
        )
        if "search/" in url:
            return dict(
                results=[item, dict(item, id=100)] if self.ambiguous else [item]
            )
        return item

    def candidates(self, hub, cfg, cmd, v, *args):
        self.assertTrue(v["english_audio"])
        return [dict(score=self.score, format="srt", lang="简英", data=b"bilingual")]

    async def enable(self, code=200, enabled=True, rev=1):
        res = await self.c.put(
            self.endpoint,
            json=dict(enabled=enabled, takeover=True),
            headers={"If-Match": str(rev)},
        )
        self.assertEqual(res.status_code, code, res.text)

    async def test_web_settings(self):
        url = self.endpoint + "/settings"
        body = dict(
            import_folder="imports",
            tmdb="key-private",
            allow_write=True,
            allow_scrape=True,
            allow_subtitles=True,
        )
        headers = {"If-Match": "0"}
        bad = await self.c.put(
            url, json=dict(body, import_folder="../bad"), headers=headers
        )
        self.assertEqual(bad.status_code, 422)
        result = await self.c.put(url, json=body, headers=headers)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(
            (await self.c.put(url, json=body, headers=headers)).status_code, 412
        )
        info = await self.get(self.endpoint)
        self.assertTrue(info["settings"]["tmdb"])
        self.assertNotIn("key-private", str(info))
        body["tmdb"] = ""
        self.assertEqual(
            (await self.c.put(url, json=body, headers={"If-Match": "1"})).status_code,
            200,
        )
        self.assertEqual(self.hub.media["tmdb"], "key-private")
        from cola2 import connections

        with self.store.transaction() as db:
            saved = connections.saved(db, self.store)
            self.assertEqual(
                connections.merged({}, saved)["media"]["tmdb"], "key-private"
            )
        result = await self.post(self.endpoint + "/check", rev=2)
        self.assertEqual(result["results"]["飞牛独立媒体库"], "通过")

    def run_ticks(self, n=6):
        for _ in range(n):
            pipeline.tick(self.store, self.hub, self.stop)

    async def items(self):
        return (await self.get(self.endpoint))["items"]

    async def test_worker_from_completed_record_to_personal_delivery(self):
        await self.enable()
        await self.save("notify", dict(enabled=True, events=["imported"]))
        timed = os.environ.get("COLA_TEST_NORMAL_INTERVALS") == "1"
        if timed:
            patch.object(pipeline, "STABLE", 60).start()
            key = self.make([1])
            await self.submit([1])
        else:
            _, path, _ = await self.fixture()
        # Production worker threads, without calling individual stages or forcing the final event.
        end = NATIVE_START(self.store, self.hub)
        try:
            if timed:
                # Only the downloader reports completion. Wait for the real status observer.
                path = self.complete(key, seed=True)
            for _ in range(760 if timed else 70):
                if self.sent.called:
                    break
                await asyncio.sleep(0.25)
        finally:
            end()
        jobs = await self.items()
        self.assertEqual([i["stage"] for i in jobs], ["done"], jobs)
        self.sent.assert_called_once()
        self.assertEqual(self.sent.call_args.args[-1], "飞牛入库完成")
        self.assertEqual(len(list(path.iterdir())), 1)
        self.assertEqual(next(self.dest.rglob("*.mkv")).read_bytes(), b"x" * 12)
        self.assertEqual(next(self.dest.rglob("*.jpg")).read_bytes(), b"poster")
        self.assertEqual(next(self.dest.rglob("*.srt")).read_bytes(), b"bilingual")
        self.assertEqual(
            ElementTree.parse(next(self.dest.rglob("*.nfo"))).findtext("episode"), "1"
        )
        self.assertIn("收录", (await self.records())[0]["importStatus"])
        log = await self.get("system/tasks?view=history&kind=pipeline")
        self.assertEqual(len(log["items"]), 5)
        self.assertNotIn("Harbor", str(log))
        self.tick()
        self.run_ticks()
        self.assertFalse(media.process(self.store, self.hub, "notify"))

    async def test_hidden_first_request_still_imports_shared_pack_once(self):
        await self.enable()
        await self.fixture((1, 2))
        for record in await self.records():
            self.assertEqual(
                (await self.c.delete("me/records/" + record["id"])).status_code, 200
            )
        self.assertFalse(await self.records())
        await self.member(self.c)
        await self.submit([1, 2])
        self.run_ticks(14)
        self.assertEqual(len(list(self.dest.rglob("*.mkv"))), 2)
        self.assertEqual(self.choices.call_count, 2)
        self.assertEqual(len(await self.records()), 2)

    async def test_shared_pack_receipt_delay_and_restart(self):
        await self.enable()
        await self.save("notify", dict(enabled=True, events=["imported"]))
        await self.fixture((1, 2))
        await self.member(self.c)
        await self.submit([1, 2])
        self.assertEqual((await self.c.get(self.endpoint)).status_code, 403)
        self.indexed = False
        self.run_ticks(11)
        self.assertEqual(len(list(self.dest.rglob("*.mkv"))), 2)
        self.tick()
        self.assertFalse(media.process(self.store, self.hub, "notify"))
        self.assertFalse(self.sent.called)
        self.indexed = True
        self.update("UPDATE import_jobs SET stage='publish',due=1")
        self.run_ticks()
        self.tick()
        self.process("notify")
        self.sent.assert_called_once()
        self.assertIn("共 2 项", self.sent.call_args.args[-1])
        self.assertEqual(len(list(self.dest.rglob("*.mkv"))), 2)
        self.assertEqual(self.choices.call_count, 2)

    async def test_ambiguous_then_low_score_requires_retry(self):
        self.ambiguous = True
        await self.enable()
        await self.fixture()
        self.run_ticks()
        item = (await self.items())[0]
        self.assertIsNone(item["due"], item)
        self.assertEqual(item["stage"], "match")
        self.assertFalse(self.choices.called)
        retry = self.endpoint + "/" + item["id"] + "/retry"
        await self.post(retry, rev=item["revision"])
        await self.post(retry, code=412, rev=item["revision"])
        self.hub.media["tmdb_ids"] = {(await self.records())[0]["work"]: 99}
        self.score = 84
        self.run_ticks()
        item = (await self.items())[0]
        self.assertEqual(item["stage"], "subtitle", item)
        self.assertIsNone(item["due"])
        self.assertFalse(list(self.dest.iterdir()))
        self.score = 85
        await self.post(retry, rev=item["revision"])
        self.run_ticks()
        self.assertEqual((await self.items())[0]["stage"], "done")

    async def test_disabled_baseline_and_overlapping_library(self):
        await self.fixture()
        self.run_ticks()
        self.assertFalse(await self.items())
        self.libs.append(dict(guid="production", dir_list=["/media"]))
        await self.enable(422)
        self.libs.pop()
        await self.enable()
        self.run_ticks()
        self.assertFalse(await self.items())
        self.assertFalse(list(self.dest.iterdir()))

    async def test_mount_or_source_change_blocks_write(self):
        await self.enable()
        _, path, _ = await self.fixture()
        self.run_ticks(3)
        next(path.iterdir()).write_bytes(b"r" * 12)
        self.run_ticks()
        job = (await self.items())[0]
        self.assertEqual(job["stage"], "publish", job)
        self.assertIsNone(job["due"])
        self.assertFalse(list(self.dest.iterdir()))
        (self.lib / ".cola2-volume").write_text("different")
        self.update("UPDATE media_plans SET due=1")
        self.run_ticks()
        self.assertFalse((await self.get(self.endpoint))["enabled"])

    async def test_wrong_file_after_publish_cannot_notify(self):
        await self.enable()
        await self.fixture()
        self.run_ticks(4)
        next(self.dest.rglob("*.srt")).write_bytes(b"corrupted")
        self.run_ticks()
        item = (await self.items())[0]
        self.assertEqual(item["stage"], "verify")
        self.assertIsNone(item["due"])
        self.assertFalse(self.sent.called)

    def test_movie_resolution_and_no_year_rejection(self):
        data = dict(
            id="a",
            episode=0,
            release="Harbor.2024.1080p.mkv",
            proof='{"media_type":"movie"}',
        )
        self.assertEqual(import_media.resolve(self.hub, data, "movie:x")["id"], 99)
        with self.assertRaises(import_media.Review):
            import_media.resolve(
                self.hub, dict(data, release="Harbor.1080p.mkv"), "movie:x"
            )

    async def test_pause_mid_copy_and_resume(self):
        from cola2 import import_files

        await self.enable()
        _, path, _ = await self.fixture()
        self.run_ticks(3)
        write = import_files.write

        def pause(fd, name, chunks, guard):
            result = write(fd, name, chunks, guard)
            if name.endswith(".mkv"):
                self.stop.set()
            return result

        with patch.object(import_files, "write", side_effect=pause):
            self.run_ticks(1)
        self.assertFalse(list(self.dest.iterdir()))
        self.assertEqual(next(path.iterdir()).read_bytes(), b"x" * 12)
        self.stop.clear()
        await self.enable(enabled=False, rev=2)
        self.run_ticks()
        self.assertFalse(list(self.dest.iterdir()))
        await self.enable(rev=3)
        self.run_ticks()
        self.assertEqual((await self.items())[0]["stage"], "done")
        self.assertEqual(self.choices.call_count, 1)

    async def test_existing_folder_not_owned(self):
        await self.enable()
        await self.fixture()
        self.run_ticks(3)
        job = (await self.items())[0]
        existing = self.dest / ("港湾 (2024) S01E01 - " + job["id"][:16])
        existing.mkdir()
        (existing / "foreign").write_bytes(b"mine")
        self.run_ticks()
        self.assertEqual((existing / "foreign").read_bytes(), b"mine")
        self.assertFalse(list(self.dest.rglob("*.mkv")))
        self.assertIsNone((await self.items())[0]["due"])

    async def test_notification_failure_retries_only_delivery(self):
        from cola2.legacy.clients import Problem

        await self.enable()
        await self.save("notify", dict(enabled=True, events=["imported"]))
        await self.save("subtitle", dict(enabled=True, hardsub=False))
        await self.fixture()
        self.tick()
        self.assertFalse(media.process(self.store, self.hub, "subtitle"))
        self.run_ticks()
        self.tick()
        self.sent.side_effect = [Problem("通道忙", "retry"), None]
        self.process("notify")
        self.assertEqual((await self.items())[0]["stage"], "done")
        self.update("UPDATE media_queue SET due=1 WHERE kind='notify'")
        self.process("notify")
        self.run_ticks()
        self.tick()
        self.assertFalse(media.process(self.store, self.hub, "notify"))
        self.assertEqual(self.sent.call_count, 2)
        self.assertEqual(self.choices.call_count, 1)
        self.assertEqual(len(list(self.dest.rglob("*.mkv"))), 1)

    async def test_existing_chinese_file_and_isolated_permission(self):
        await self.enable()
        _, path, _ = await self.fixture()
        src = next(path.iterdir())
        body = "".join(
            f"{i}\n00:00:0{i},000 --> 00:00:0{i},900\n这是我们的字幕 hello world\n\n"
            for i in range(1, 9)
        )
        src.with_suffix(".zh.srt").write_text(body)
        self.run_ticks()
        self.assertFalse(self.choices.called)
        self.assertEqual(next(self.dest.rglob("*.srt")).read_text(), body)
        await self.member(self.c)
        await self.enable(403)
        self.assertFalse(await self.records())
        self.assertFalse(self.sent.called)

    async def test_expired_login_stops_other_jobs(self):
        await self.enable()
        await self.fixture()
        self.run_ticks(3)
        with patch.object(
            scraping.auth,
            "ensure",
            side_effect=scraping.auth.SignInRequired("请重新登录"),
        ) as auth:
            self.run_ticks()
        auth.assert_called_once()
        self.assertFalse((await self.get(self.endpoint))["enabled"])
        self.assertFalse(list(self.dest.iterdir()))

    async def test_progress_drop_does_not_publish(self):
        await self.enable()
        key, _, _ = await self.fixture()
        self.run_ticks(3)
        self.fake.entries[key][0]["progress"] = 0.7
        self.run_ticks()
        self.assertFalse(list(self.dest.iterdir()))
        self.assertEqual((await self.items())[0]["stage"], "publish")
        self.assertFalse(self.sent.called)

    async def test_smb_publishes_video_only_after_sidecars(self):
        from cola2 import import_files

        self.hub.media["import_publish"] = "video_last"
        await self.enable()
        await self.fixture()
        rename = os.rename
        observed = []

        def watch(src, dst, **kw):
            (folder,) = self.dest.iterdir()
            observed.append((src, dst))
            self.assertTrue(src.endswith(".part"))
            self.assertTrue(dst.endswith(".mkv"))
            self.assertFalse(list(folder.glob("*.mkv")))
            self.assertEqual(
                {p.suffix for p in folder.iterdir()}, {".part", ".nfo", ".jpg", ".srt"}
            )
            rename(src, dst, **kw)

        with patch.object(import_files.os, "rename", side_effect=watch):
            self.run_ticks()
        self.assertEqual(len(observed), 1)
        self.assertEqual((await self.items())[0]["stage"], "done")
        self.assertFalse(list(self.dest.rglob("*.part")))
        self.assertEqual(next(self.dest.rglob("*.mkv")).read_bytes(), b"x" * 12)

    async def test_publish_policy_is_bound_to_plan(self):
        await self.enable()
        await self.fixture()
        self.hub.media["import_publish"] = "video_last"
        self.run_ticks()
        self.assertFalse((await self.get(self.endpoint))["enabled"])
        self.assertFalse(list(self.dest.iterdir()))
