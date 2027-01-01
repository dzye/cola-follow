"""Run with COLA_TEST_DIR pointing to a fresh directory, first with serve, then without."""

import os
import secrets
import sys
from pathlib import Path

root = Path(os.environ["COLA_TEST_DIR"]).resolve()
data = root / "isolated"
port = 18829
url = f"http://cola.test:{port}"
if sys.argv[1:] == ["serve"]:
    import uvicorn
    from test_sources import Migration

    from cola2.api import TrustedHostMiddleware, build

    assert not data.exists()
    case = Migration()
    case.audio_fixture()
    (root / "nas" / "音乐").mkdir(parents=True)
    (root / "nas" / "Albums").mkdir()
    os.environ.update(
        COLA2_BROWSE_ROOT=str(root / "nas"), COLA2_BROWSE_QB_ROOT="/isolated"
    )

    def qb(*args, **kwargs):
        result = case.qb(*args, **kwargs)
        if case.task:
            (root / "receipt").write_text(str(case.adds) + " " + case.task["save_path"])
        return result

    case.hub.qb.call = qb
    app = build(data, hub=case.hub)
    for middleware in app.user_middleware:
        if middleware.cls is TrustedHostMiddleware:
            middleware.kwargs["allowed_hosts"].append("cola.test")
    uvicorn.run(app, host="127.0.0.1", port=port, access_log=False)
    raise SystemExit

from playwright.sync_api import expect, sync_playwright  # noqa: E402

with sync_playwright() as pl:
    browser = pl.chromium.launch(
        headless=True,
        args=["--host-resolver-rules=MAP cola.test 127.0.0.1", "--no-proxy-server"],
        executable_path=os.environ.get("CHROMIUM_BIN"),
    )
    pg = browser.new_page()
    pg.set_default_timeout(5000)
    errors = []
    requests = []
    pg.on("pageerror", lambda e: errors.append(str(e)))
    pg.on("request", lambda req: requests.append(req.url))
    pg.route(
        "**/*",
        lambda route: (
            route.continue_()
            if route.request.url.startswith(url + "/")
            else route.abort()
        ),
    )

    def click(text):
        pg.get_by_role("button", name=text, exact=True).first.click()

    try:
        pg.goto(url)
        password = secrets.token_urlsafe(20)
        for k, v in dict(
            code=(data / "setup-code").read_text().strip(),
            username="Owner",
            password=password,
            confirm=password,
        ).items():
            pg.locator(f'[name="{k}"]').fill(v)
        click("创建管理员")
        pg.get_by_text("返回登录").click()
        pg.locator('[name="username"]').fill("Owner")
        pg.locator('[name="password"]').fill(password)
        click("登录")
        pg.get_by_text("最近下载").wait_for()

        assert pg.evaluate("!window.isSecureContext && !crypto.randomUUID")
        status = pg.evaluate(
            """async data => (await fetch('/api/v2/admin/sites', {
            method:'POST', headers:{'Content-Type':'application/json','X-Cola-Request':'v2'},
            body:JSON.stringify(data)
        })).status""",
            dict(
                id="blue",
                label="Blue",
                domain="blue.example.org",
                adapter="nexusphp",
                category=402,
                kind="music",
                priority=1,
                enabled=True,
            ),
        )
        assert status == 201, status
        pg.goto(url + "/admin/connections", wait_until="networkidle")
        click("新增目录")
        dlg = pg.get_by_role("dialog")
        dlg.locator('input[name="label"]').fill("唱片收藏")
        dlg.locator('input[name="path"]').fill("/isolated/Albums")
        click("保存目录")
        pg.get_by_text("/isolated/Albums", exact=True).wait_for()
        click("类型映射")
        pg.get_by_role("combobox", name="音乐默认目录").click()
        pg.get_by_role("option", name="唱片收藏", exact=False).click()
        for width in [375, 1360]:
            pg.set_viewport_size({"width": width, "height": 830})
            pg.wait_for_timeout(240)
            assert pg.evaluate("document.documentElement.scrollWidth<=innerWidth")
            pg.screenshot(path=root / f"mapping{width}.png")
        click("保存映射")
        pg.get_by_text("下载目录映射已保存").wait_for()
        pg.goto(url + "/search", wait_until="networkidle")
        pg.get_by_role("combobox", name="类型", exact=True).click()
        pg.get_by_role("option", name="音乐", exact=True).click()
        click("全选")
        pg.get_by_role("searchbox").fill("Harbor")
        click("搜索")
        download = pg.get_by_role("button", name="下载", exact=True)
        row = pg.locator("main .row").filter(has_text="Harbor")
        expect(download).to_be_visible()
        expect(row.get_by_text("做种 12 人", exact=True)).to_be_visible()
        expect(row.get_by_text("有下载记录")).to_have_count(0)
        queue = []

        def delay(endpoint, button):
            pg.route(endpoint, lambda r: queue.append(r), times=1)
            rect = button.bounding_box()
            with pg.expect_request(endpoint):
                button.click()
            expect(button).to_have_attribute("aria-busy", "true")
            expect(button).to_be_disabled()
            expect(pg.locator("main .loading-state")).to_have_count(0)
            assert rect == button.bounding_box(), (rect, button.bounding_box())

        before = row.bounding_box()
        delay("**/resource-verifications", download)
        detail = "第 2 个文件「setup.exe」未通过检查。整包未提交给 qBittorrent。"
        queue.pop().fulfill(status=409, json={"code": "VERIFY", "message": detail})
        notice = pg.locator('[data-slot="toast"]')
        expect(notice).to_contain_text("下载核验失败 · Harbor")
        expect(notice).to_contain_text(detail)
        assert row.bounding_box() == before
        expect(download).to_be_enabled()
        delay("**/resource-verifications", download)
        assert row.bounding_box() == before
        queue.pop().continue_()
        expect(pg.get_by_role("combobox", name="下载目录")).to_be_visible()
        expect(pg.get_by_role("combobox", name="下载目录")).to_have_value("唱片收藏")
        expect(dlg.get_by_text("做种 12 人", exact=True)).to_be_visible()
        expected = "Albums"
        if os.getenv("COLA_TEST_MAPPED_ONLY") != "1":
            expected = "音乐"
            click("浏览 NAS")
            pg.get_by_role("button", name="音乐 ›").click()
            pg.get_by_text("/isolated/音乐", exact=True).wait_for()
            click("选用此目录")
        for width in [375, 1360]:
            pg.set_viewport_size({"width": width, "height": 830})
            pg.screenshot(path=root / f"confirm{width}.png")
        button = pg.get_by_role("button", name="确认下载", exact=True)
        delay("**/me/deliveries", button)
        expect(pg.get_by_role("combobox", name="下载目录")).to_be_visible()
        with pg.expect_response("**/me/deliveries") as event:
            queue.pop().continue_()
        res = event.value
        assert len(res.request.headers["idempotency-key"]) == 32
        assert res.status == 200 and res.json()["state"] == "accepted", res.text()
        assert (root / "receipt").read_text().startswith(f"1 /isolated/{expected}/")
        expect(pg.get_by_text("查看下载记录")).to_be_visible()
        expect(row.get_by_text("有下载记录")).to_be_visible()
        expect(download).to_be_enabled()
        expect(pg.locator("main").get_by_text("查看下载记录")).to_have_count(0)
        expect(pg.locator('[data-slot="toast"]')).to_have_attribute(
            "data-state", "open"
        )
        expect(pg.locator('[data-slot="toast"]')).to_have_css("opacity", "1")
        pg.screenshot(path=root / "success.png")
        with pg.expect_response("**/searches") as refreshed:
            click("搜索")
        assert refreshed.value.json()["items"][0]["hasRecord"]
        expect(row.get_by_text("有下载记录")).to_be_visible()
        expect(pg.locator('[data-slot="toast"]')).to_have_count(0, timeout=7000)
        assert not errors, errors
        print(
            "PASS HTTP music bundle -> selected folder -> accepted, one simulated qB add"
        )
    finally:
        pg.screenshot(path=root / "last.png")
        browser.close()
