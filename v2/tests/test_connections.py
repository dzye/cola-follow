import json
import os
import unittest
from unittest.mock import patch

import test_foundation as base
import test_sources as sources

from cola2 import connections, storage
from cola2.legacy.clients import Problem


class Settings(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = base.Foundation.asyncSetUp
    admin = base.Foundation.admin
    member = base.Foundation.member

    def setUp(self):
        self.q = dict(
            action="save",
            confirm=True,
            instance="lab",
            qb_url="http://127.0.0.1:1",
            qb_user="lab",
            qb_pass="secret-only-in-test",
            directory="/managed",
            allow_add=True,
            interval=45,
        )
        self.url = "admin/connections"
        self.presets = "admin/destinations"
        self.h = {"If-Match": "0"}
        self.one = {"If-Match": "1"}

    async def config(self, c):
        await self.admin(c)
        with patch.object(connections.QB, "login"):
            r = await c.post(self.url + "/qb", headers=self.h, json=self.q)
        self.assertEqual(r.status_code, 200, r.text)

    async def test_restart_encryption_and_scope(self):
        async with base.service(self.root) as c:
            await self.config(c)
            self.assertIsNone(c._transport.app.state.hub.qb)
            self.assertEqual(
                (
                    await c.post(self.url + "/qb", headers=self.h, json=self.q)
                ).status_code,
                412,
            )
            r = await c.get(self.url)
            self.assertNotIn(self.q["qb_pass"], r.text)
            self.assertTrue(r.json()["qb"]["pending"])
            self.assertEqual(
                (
                    await c.post(
                        self.url + "/qb",
                        headers=self.one,
                        json={
                            **self.q,
                            "qb_pass": "",
                            "qb_url": "http://localhost:9999",
                        },
                    )
                ).status_code,
                422,
            )
            await self.member(c)
            for path in [self.url, "admin/folders"]:
                self.assertEqual((await c.get(path)).status_code, 403)
            self.assertEqual(
                (
                    await c.post(self.url + "/qb", headers=self.one, json=self.q)
                ).status_code,
                403,
            )
        self.assertNotIn(
            self.q["qb_pass"].encode(), (self.root / "cola2.sqlite3").read_bytes()
        )
        self.assertEqual((self.root / "connections.key").stat().st_mode & 0o777, 0o600)
        async with base.service(self.root) as c:
            hub = c._transport.app.state.hub
            self.assertEqual(hub.path, "/managed")
            self.assertEqual(hub.interval, 45)
            self.assertEqual(hub.sync_seconds, 60)
            self.assertEqual(hub.qb.password, self.q["qb_pass"])
            await c.post("sessions", json=dict(username="Owner", password=self.pw))
            self.assertFalse((await c.get(self.url)).json()["qb"]["pending"])
            self.assertEqual(
                (
                    await c.post(
                        self.url + "/qb",
                        headers=self.one,
                        json=dict(action="restore", confirm=True),
                    )
                ).status_code,
                200,
            )
        async with base.service(self.root) as c:
            self.assertIsNone(c._transport.app.state.hub.qb)

    async def test_site_scope_and_grants(self):
        async with base.service(self.root) as c:
            await self.admin(c)
            site = dict(
                **sources.config("blue"),
                extra_categories="403,404",
                minutes=75,
                seeding="等待站点解除",
            )
            for invalid in ("001", "4,4", "x"):
                self.assertEqual(
                    (
                        await c.post(
                            "admin/sites", json=dict(site, extra_categories=invalid)
                        )
                    ).status_code,
                    422,
                )
            self.assertEqual((await c.post("admin/sites", json=site)).status_code, 201)
            path = self.url + "/site:blue"
            data = dict(
                action="save",
                confirm=True,
                credential="site-secret",
                rss="https://blue.example.org/torrentrss.php?passkey=my-secret",
                rss_bt="https://blue.example.org/torrentrss.php?passkey=bt-secret",
                works={"87": "harbor"},
            )
            self.assertEqual(
                (
                    await c.post(
                        path,
                        headers=self.h,
                        json=dict(data, rss="https://red.example.org/rss"),
                    )
                ).status_code,
                422,
            )
            self.assertEqual(
                (await c.post(path, headers=self.h, json=data)).status_code, 200
            )
            with patch.object(connections.connectors.Hub, "catalog") as catalog:
                catalog.return_value.read.return_value = (
                    b"<rss><channel><title>Test</title></channel></rss>"
                )
                r = await c.post(
                    path, headers=self.one, json=dict(action="test", query="Harbor")
                )
                self.assertEqual(r.status_code, 200, r.text)
                catalog.return_value.read.assert_not_called()
                r = await c.post(path, headers=self.one, json=dict(action="rss"))
                self.assertEqual(r.status_code, 200, r.text)
                catalog.return_value.read.assert_called_once()
                r = await c.post(path, headers=self.one, json=dict(action="rss_bt"))
                self.assertEqual(r.status_code, 200, r.text)
                r = await c.post(
                    path, headers=self.one, json=dict(data, rss_bt=data["rss"])
                )
                self.assertEqual(r.status_code, 422, r.text)
                catalog.return_value.search.assert_called_once()
            for route in ("admin/sites", self.url, "sources"):
                r = await c.get(route)
                self.assertNotIn("site-secret", r.text)
                self.assertNotIn("my-secret", r.text)
                self.assertNotIn("bt-secret", r.text)
        async with base.service(self.root) as c:
            self.assertEqual(c._transport.app.state.hub.secret(site), "site-secret")
            self.assertEqual(
                c._transport.app.state.hub.sites["blue"]["works"], {"87": "harbor"}
            )

    async def test_separate_search_and_watch(self):
        from cola2.legacy.source_clients import Candidate

        async with base.service(self.root) as c:
            await self.admin(c)
            templates = (await c.get("admin/site-templates")).json()
            for key, kind in [("bp", "private"), ("luna", "music")]:
                site = next(s for s in templates if s["id"] == key)
                self.assertEqual(site["kind"], kind)
                r = await c.post(
                    "admin/sites", json=dict(site, priority=4, enabled=True)
                )
                self.assertEqual(r.status_code, 201, r.text)
                hub = c._transport.app.state.hub
                hub.sites[key] = dict(site, token="lab")
                spec = dict(kind=kind, sites=[key], revisions={key: 1}, query="Harbor")
                with patch.object(hub, "catalog") as catalog:
                    catalog.return_value.search.return_value = (
                        [Candidate("12", "Harbor", 3, kind=kind)],
                        False,
                    )
                    r = await c.post("searches", json=spec)
                    self.assertEqual(r.status_code, 200, r.text)
                    self.assertEqual("未授权下载器", r.json()["items"][0]["reason"])
                    self.assertEqual(
                        (
                            await c.post("searches", json=dict(spec, kind="tv"))
                        ).status_code,
                        403,
                    )
                    r = await c.post("me/watches", json=spec)
                    self.assertLess(r.status_code, 300, r.text)
                    self.assertEqual(
                        (
                            await c.post("me/watches", json=dict(spec, verify=True))
                        ).status_code,
                        422,
                    )
            await self.member(c)
            self.assertFalse(
                {"luna", "bp"}
                & {s["id"] for s in (await c.get("sources")).json()["items"]}
            )

    async def test_browse_and_preset(self):
        root = self.root.resolve() / "library"
        (root / "Movies").mkdir(parents=True)
        (root / ".hidden").mkdir()
        (root / "link").symlink_to(root / "Movies")
        (root / "file").touch()
        with patch.dict(
            os.environ, COLA2_BROWSE_ROOT=str(root), COLA2_BROWSE_QB_ROOT="/managed"
        ):
            async with base.service(self.root / "state") as c:
                self.root = self.root / "state"
                await self.config(c)
                path = "admin/folders"
                self.assertEqual((await c.get(path)).json()["folders"], ["Movies"])
                for bad in ("link", "..", "/etc", ".hidden", "Movies//child", "file"):
                    self.assertNotEqual(
                        (await c.get(path, params=dict(path=bad))).status_code, 200
                    )
                self.assertEqual(
                    (
                        await c.put(
                            path + "/start", json=dict(path="Movies", root="/managed")
                        )
                    ).status_code,
                    200,
                )
                self.assertEqual(
                    (await c.get(path)).json()["destination"], "/managed/Movies"
                )
                body = dict(label="Movies", path="/managed/Movies", members=False)
                for bad in [
                    "/managed2",
                    "/managed/link",
                    "/managed/../outside",
                    "/managed//Movies",
                ]:
                    self.assertNotEqual(
                        (
                            await c.post(self.presets, json=dict(body, path=bad))
                        ).status_code,
                        200,
                    )
                self.assertEqual(
                    (await c.post(self.presets, json=body)).status_code, 200
                )
                self.assertEqual(
                    (await c.post(self.presets, json=body)).status_code, 409
                )
                row = (await c.get(self.url)).json()["directories"][0]
                target = self.presets + "/" + row["id"]
                self.assertEqual(
                    (
                        await c.put(
                            target, headers=self.one, json=dict(body, label="Films")
                        )
                    ).status_code,
                    200,
                )
                self.assertEqual(
                    (await c.delete(target, headers=self.one)).status_code, 412
                )
                self.assertEqual(
                    (await c.delete(target, headers={"If-Match": "2"})).status_code, 200
                )

    async def test_qb_test_no_save(self):
        async with base.service(self.root) as c:
            await self.admin(c)
            with patch.object(
                connections.QB, "call", side_effect=[b"Ok.", b"v5.3.0"]
            ) as call:
                r = await c.post(
                    self.url + "/qb", headers=self.h, json=dict(self.q, action="test")
                )
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual(
                    [v.args[0] for v in call.call_args_list],
                    ["auth/login", "app/version"],
                )
            with patch.object(connections.QB, "login", side_effect=OSError()):
                self.assertEqual(
                    (
                        await c.post(self.url + "/qb", headers=self.h, json=self.q)
                    ).status_code,
                    422,
                )
            self.assertFalse((await c.get(self.url)).json()["qb"]["override"])

    async def test_manual_folder_scope(self):
        case = sources.Migration()
        self.addCleanup(case.doCleanups)
        case.pw = self.pw
        case.connectors()
        root = self.root.resolve() / "library"
        self.root = self.root / "state"
        case.root = self.root
        (root / "isolated" / "Music").mkdir(parents=True)
        (root / "isolated" / "link").symlink_to(root)
        with patch.dict(
            os.environ, COLA2_BROWSE_ROOT=str(root), COLA2_BROWSE_QB_ROOT="/isolated"
        ):
            async with base.service(self.root, hub=case.hub) as c:
                await case.setup_sites(c)
                route = "admin/download-folders"
                self.assertEqual((await c.get(route)).json()["folders"], ["isolated"])
                self.assertEqual(
                    (await c.get(route, params={"path": "isolated"})).json()["folders"],
                    ["Music"],
                )
                for bad in ["../sibling", "isolated/link", "/etc"]:
                    self.assertGreaterEqual(
                        (await c.get(route, params={"path": bad})).status_code, 400
                    )
                await self.member(c)
                self.assertEqual((await c.get(route)).status_code, 403)
                hit = (await case.search(c))["items"][0]
                body = await case.verify(c, hit)
                r = await c.post(
                    "me/deliveries",
                    json=dict(body, destination=dict(path="/isolated/isolated/Music")),
                    headers={"Idempotency-Key": "dir-test-01"},
                )
                self.assertEqual(r.status_code, 403, r.text)
                self.assertEqual(case.adds, 0)

    async def test_type_defaults(self):
        case = sources.Migration()
        self.addCleanup(case.doCleanups)
        case.connectors()
        async with base.service(self.root, hub=case.hub) as c:
            await self.admin(c)

            async def add(label, folder, shared):
                r = await c.post(
                    self.presets,
                    json=dict(label=label, path="/isolated/" + folder, members=shared),
                )
                self.assertEqual(r.status_code, 200, r.text)
                dirs = (await c.get(self.url)).json()["directories"]
                return next(d["id"] for d in dirs if d["label"] == label)

            music = await add("唱片", "Music", True)
            private = await add("仅管理", "vault", False)
            self.assertEqual(
                (await c.get("destinations")).json()["defaults"], {"music": music}
            )
            await add("音乐", "library", True)
            self.assertEqual((await c.get("destinations")).json()["defaults"], {})
            settings = (await c.get(self.url)).json()
            path = "admin/destination-defaults"
            headers = {"If-Match": settings["directoryVersion"]}
            rules = dict(
                tv="auto", anime=music, movie="default", music=private, private="auto"
            )
            invalid = await c.put(
                path,
                headers=headers,
                json={"defaults": dict(rules, movie="no-such-directory")},
            )
            self.assertEqual(invalid.status_code, 422)
            r = await c.put(path, headers=headers, json={"defaults": rules})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(
                (
                    await c.put(path, headers=headers, json={"defaults": rules})
                ).status_code,
                412,
            )
            self.assertEqual(
                (await c.get("destinations")).json()["defaults"],
                {"music": private, "anime": music},
            )
            r = await c.delete(self.presets + "/" + music, headers=self.one)
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(
                (await c.get(self.url)).json()["defaults"]["anime"], "default"
            )
            await self.member(c)
            r = await c.get("destinations")
            self.assertNotIn(private, r.text)
            self.assertNotIn("/isolated", r.text)
            self.assertEqual(r.json()["defaults"], {})
            self.assertEqual(
                (
                    await c.put(path, headers=headers, json={"defaults": rules})
                ).status_code,
                403,
            )

    async def test_directory_used_on_delivery(self):
        case = sources.Migration()
        self.addCleanup(case.doCleanups)
        case.root = self.root
        case.pw = self.pw
        case.connectors()
        async with base.service(self.root, hub=case.hub) as c:
            await case.setup_sites(c)
            case.hub.base_config = {"downloader": dict(self.q, directory="/isolated")}
            body = dict(label="Films", path="/isolated/Films", members=True)
            self.assertEqual((await c.post(self.presets, json=body)).status_code, 200)
            opt = (await c.get("destinations")).json()["items"][0]
            ref = dict(id=opt["id"], revision=opt["revision"])
            found = await case.search(c)
            selection = await case.verify(c, found["items"][0])
            h = {"Idempotency-Key": "request-1"}
            r = await c.post(
                "me/subscriptions",
                json=dict(selection, destination=dict(ref, revision=4)),
                headers=h,
            )
            self.assertEqual(r.status_code, 409)
            self.assertEqual(case.adds, 0)
            r = await c.post(
                "me/subscriptions", json=dict(selection, destination=ref), headers=h
            )
            self.assertEqual(r.status_code, 200, r.text)
            self.assertTrue(case.task["save_path"].startswith("/isolated/Films/"))
            self.assertEqual(
                (
                    await c.delete(self.presets + "/" + ref["id"], headers=self.one)
                ).status_code,
                200,
            )
            self.assertEqual(
                (
                    await c.post(self.url + "/qb", headers=self.h, json=self.q)
                ).status_code,
                409,
            )
            case.episodes = [8, 9]
            sub = (await c.get("me/subscriptions")).json()["items"][0]
            r = await c.post(
                "me/subscriptions/" + sub["id"] + "/check", headers=self.one
            )
            self.assertEqual(r.json()["added"], 1, r.text)
            self.assertTrue(case.task["save_path"].startswith("/isolated/Films/"))
            await self.member(c)
            opts = await c.get("destinations")
            self.assertNotIn("/isolated", opts.text)
            self.assertEqual(opts.json()["items"], [])
            found = await case.search(c)
            choice = await case.verify(
                c, next(i for i in found["items"] if "S01E08" in i["release"])
            )
            r = await c.post("me/deliveries", headers=h, json=choice)
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(case.adds, 2)

    def test_nested_storage(self):
        (self.root / "Films").mkdir()
        op = dict(
            id="x" * 43,
            client="qb",
            proof=json.dumps(dict(folder="/Films", path="/managed/Films/" + "x" * 43)),
        )
        with patch.object(storage, "root", return_value=("/managed", self.root)):
            self.assertEqual(
                storage.directory(type("Hub", (), {"client": "qb"}), op, False),
                self.root / "Films" / op["id"],
            )
            (self.root / "Films").rmdir()
            (self.root / "Films").symlink_to(self.root)
            with self.assertRaises(Problem):
                storage.directory(type("Hub", (), {"client": "qb"}), op, False)
