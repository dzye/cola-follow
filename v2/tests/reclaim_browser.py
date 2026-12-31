"""Loopback only. The real application handles all HTTP requests, with a fake qB and disposable files."""

import os
import sys
from pathlib import Path

root = Path(os.environ["COLA_TEST_DIR"]).resolve()
url = "http://127.0.0.1:18798"
if sys.argv[1:] == ["serve"]:
    import uvicorn
    from test_maintenance import Maintenance

    class Browser(Maintenance):
        async def test_ui(self):
            _, _, items = await self.fixture((1, 2), sub=False)
            for row in items.values():
                self.assertEqual(
                    (await self.c.delete("me/records/" + row["id"])).status_code, 200
                )
            self.update("UPDATE protection SET minimum=1")
            with (root / "password").open("x") as f:
                f.write(self.pw)
            # The isolated HTTP fixture already owns this app's lifespan.
            app = self.c._transport.app
            await uvicorn.Server(
                uvicorn.Config(
                    app, host="127.0.0.1", port=18798, lifespan="off", access_log=False
                )
            ).serve()

    Browser("test_ui").debug()
    raise SystemExit

from playwright.sync_api import sync_playwright  # noqa: E402

with sync_playwright() as pl:
    b = pl.chromium.launch(
        headless=True, executable_path=os.environ.get("CHROMIUM_BIN")
    )
    pg = b.new_page(viewport={"width": 1360, "height": 880})
    errors = []
    pg.on("pageerror", lambda e: errors.append(str(e)))
    pg.on(
        "request",
        lambda r: (
            errors.append("legacy asset")
            if "webawesome" in r.url.lower() or "web-awesome" in r.url.lower()
            else None
        ),
    )
    pg.route(
        "**/*",
        lambda route: (
            route.continue_()
            if route.request.url.startswith(url + "/")
            else route.abort()
        ),
    )
    pg.set_default_timeout(5500)

    def click(name, role="button"):
        pg.get_by_role(role, name=name, exact=True).click()

    def shot(name):
        pg.wait_for_timeout(320)
        pg.screenshot(path=root / (name + ".png"), full_page=True)
        assert pg.evaluate("document.documentElement.scrollWidth<=innerWidth"), name

    try:
        pg.goto(url + "/login")
        pw = root / "password"
        pg.locator('[name="username"]').fill("Owner")
        pg.locator('[name="password"]').fill(pw.read_text())
        pw.unlink()
        click("登录")
        click("系统管理")
        click("共享资源回收", "menuitem")
        pg.get_by_text("磁盘占用", exact=False).wait_for()
        shot("list")
        click("安全检查")
        pg.get_by_text("低于做种下限", exact=False).wait_for()
        shot("blocked")
        path = url + "/api/v2/admin/protection"
        old = pg.request.get(path).json()
        body = {
            k: old[k] for k in ("minutes", "observations", "limit_count", "cooldown")
        }
        assert pg.request.patch(
            path,
            data=dict(body, minimum=0),
            headers={
                "If-Match": str(old["revision"]),
                "X-Cola-Request": "v2",
                "Origin": url,
            },
        ).ok
        pg.reload()
        click("安全检查")
        pg.get_by_text("确认回收并删除文件").wait_for()
        shot("preview")
        click("取消")
        pg.set_viewport_size({"width": 375, "height": 812})
        click("安全检查")
        pg.get_by_text("确认回收并删除文件").wait_for()
        shot("phone")
        click("确认回收并删除文件")
        pg.get_by_text("暂无无人使用的下载资源").wait_for()
        pg.get_by_text("已移除 24 字节", exact=False).wait_for()
        shot("empty")
        click("执行记录", "link")
        pg.get_by_text("已移除 24 字节", exact=False).first.wait_for()
        shot("history")
        assert not errors, errors
        print(
            "PASS: admin menu, floor refusal, preview, cancel, mobile confirm, disk receipt and system history"
        )
    except Exception:
        print(pg.locator("body").inner_text()[:500], errors)
        shot("failed")
        raise
    finally:
        b.close()
