"""Exercise each shell route against a disposable server, without external requests."""

import json
import os
import secrets
import sys
from pathlib import Path

root = Path(os.environ["COLA_TEST_DIR"]).resolve()
data = root / "isolated"
port = 18829
url = f"http://127.0.0.1:{port}"
if sys.argv[1:] == ["serve"]:
    import uvicorn
    from test_seed_issues import SeedIssues

    from cola2.api import build
    from cola2.connectors import Hub

    assert not data.exists()
    seed = SeedIssues()
    seed.setUp()
    audit = root / "audit.json"
    audit.write_text(json.dumps(dict(snapshot=seed.snap, accounts=[seed.row])))
    audit.chmod(0o600)
    os.environ["COLA2_SEED_AUDIT_FILE"] = str(audit)
    uvicorn.run(build(data, hub=Hub()), host="127.0.0.1", port=port, access_log=False)
    raise SystemExit

from playwright.sync_api import expect, sync_playwright  # noqa: E402

paths = [
    "home",
    "search",
    "subscriptions",
    "records",
    "tasks/me",
    "tasks/system",
    "account",
    "metadata",
    "subtitles",
    "notifications",
    "cleanup",
    "watches",
    "admin/sites",
    "admin/users",
    "admin/connections",
    "admin/notifications",
    "admin/refill",
    "admin/reclaim",
    "admin/seed-issues",
    "admin/scrape",
]
with sync_playwright() as pl:
    browser = pl.chromium.launch(
        headless=True, executable_path=os.environ.get("CHROMIUM_BIN")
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

    path = "setup"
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
        for path in paths:
            pg.goto(url + "/" + path, wait_until="networkidle")
            for width in (1360, 1024, 768, 375):
                pg.set_viewport_size(dict(width=width, height=840))
                pg.wait_for_timeout(100)
                assert pg.locator("main").inner_text().strip(), path
                assert pg.evaluate(
                    "document.documentElement.scrollWidth<=innerWidth"
                ), (path, width)
                if width in (375, 1360):
                    pg.screenshot(
                        path=root / (path.replace("/", "-") + str(width) + ".png")
                    )
            if path == "admin/seed-issues":
                assert not any("/seed-issues/" in u for u in requests)
                click("详情")
                pg.get_by_text("哈希绑定", exact=False).wait_for()
                pg.screenshot(path=root / "seed-detail.png")
                click("关闭")
                pg.get_by_role("combobox", name="异常类型").click()
                pg.get_by_role("option", name="禁止清理").click()
                pg.get_by_text("没有符合条件的任务").wait_for()
                click("重置")
                pg.get_by_role("button", name="详情").wait_for()
            elif path == "admin/users":
                click("详情")
                pg.get_by_text("账号管理记录").wait_for()
                click("返回列表")
            elif path == "subtitles":
                pg.route(
                    "**/api/v2/me/subtitles?*",
                    lambda r: r.fulfill(
                        json=dict(
                            total=1,
                            items=[
                                dict(
                                    id="example",
                                    title="样本",
                                    ready=True,
                                    choiceCount=1,
                                )
                            ],
                        )
                    ),
                )
                pg.route(
                    "**/api/v2/me/subtitles/example/choices",
                    lambda r: r.fulfill(
                        json=[dict(id="c", site="测试", name="候选示例", score=80)]
                    ),
                )
                pg.reload(wait_until="networkidle")
                click("在线搜索")
                keyword = pg.locator('[name="keyword"]')
                keyword.fill("测试字幕")
                click("重置")
                expect(keyword).to_have_value("")
                click("关闭")
                click("查看候选（1）")
                pg.get_by_text("候选示例", exact=False).wait_for()
                click("关闭")
            assert not errors, (path, errors)
        assert all(
            u.startswith(url + "/")
            and "webawesome" not in u.lower()
            and "web-awesome" not in u.lower()
            for u in requests
        )
        print(
            "PASS",
            len(paths),
            "routes, four widths, seed + user details, simulated subtitle candidate and reset, local assets",
        )
    except Exception:
        print(path, errors)
        pg.screenshot(path=root / "failed.png")
        raise
    finally:
        browser.close()
