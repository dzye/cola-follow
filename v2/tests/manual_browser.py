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
        pg.goto(url + "/search", wait_until="networkidle")
        pg.get_by_role("combobox", name="类型", exact=True).click()
        pg.get_by_role("option", name="音乐", exact=True).click()
        click("全选")
        pg.get_by_role("searchbox").fill("Harbor")
        click("搜索")
        click("下载")
        expect(pg.get_by_role("combobox", name="下载目录")).to_be_visible()
        click("浏览 NAS")
        pg.get_by_role("button", name="音乐 ›").click()
        pg.get_by_text("/isolated/音乐", exact=True).wait_for()
        click("选用此目录")
        for width in [375, 1360]:
            pg.set_viewport_size({"width": width, "height": 830})
            pg.screenshot(path=root / f"confirm{width}.png")
        with pg.expect_response("**/me/deliveries") as event:
            click("确认下载")
        res = event.value
        assert len(res.request.headers["idempotency-key"]) == 32
        assert res.status == 200 and res.json()["state"] == "accepted", res.text()
        assert (root / "receipt").read_text().startswith("1 /isolated/音乐/")
        expect(pg.get_by_text("查看下载记录")).to_be_visible()
        assert not errors, errors
        print(
            "PASS HTTP music bundle -> selected folder -> accepted, one simulated qB add"
        )
    finally:
        pg.screenshot(path=root / "last.png")
        browser.close()
