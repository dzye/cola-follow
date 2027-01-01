"""Standalone browser acceptance on a fresh v2 volume, synthetic data only."""

import os
import secrets
import sys
from pathlib import Path

root = Path(os.environ["COLA_TEST_DIR"]).resolve()
data = root / "center"
url = "http://127.0.0.1:18799"

if sys.argv[1:] == ["serve"]:
    import uvicorn

    from cola2.api import build
    from cola2.connectors import Hub

    assert not data.exists()
    uvicorn.run(build(data, hub=Hub()), host="127.0.0.1", port=18799, access_log=False)
    raise SystemExit

from playwright.sync_api import sync_playwright  # noqa: E402


def shot(tag):
    pg.wait_for_timeout(350)
    pg.screenshot(path=root / (tag + ".png"), full_page=pg.viewport_size["width"] > 600)
    assert pg.evaluate("document.documentElement.scrollWidth<=innerWidth"), tag


def click(label, role="button"):
    pg.get_by_role(role, name=label, exact=True).first.click()


def tab(label):
    click(label, "tab")
    pg.wait_for_load_state("networkidle")


with sync_playwright() as pl:
    b = pl.chromium.launch(
        headless=True, executable_path=os.environ.get("CHROMIUM_BIN")
    )
    pg = b.new_page(viewport={"width": 1360, "height": 880})
    errors = []
    pg.on("pageerror", lambda e: errors.append(str(e)))
    pg.route(
        "**/*",
        lambda route: (
            route.continue_()
            if route.request.url.startswith(url + "/")
            else route.abort()
        ),
    )
    pg.set_default_timeout(4500)
    pg.goto(url)
    pw = secrets.token_urlsafe(22)

    def fill(name, x):
        pg.locator('[name="' + name + '"]').fill(x)

    try:
        fill("code", (data / "setup-code").read_text().strip())
        fill("username", "Owner")
        fill("password", pw)
        fill("confirm", pw)
        click("创建管理员")
        pg.get_by_text("返回登录").click()
        fill("username", "Owner")
        fill("password", pw)
        click("登录")
        click("我的订阅", "link")
        click("资源监听", "link")
        pg.get_by_text("暂无监听规则").wait_for()
        shot("empty")

        def watch_sites(route):
            result = route.fetch().json()
            result["items"].append(
                dict(id="feed", label="测试订阅源", kind="tv", ready=True, rssOnly=True)
            )
            route.fulfill(json=result)

        pg.route(url + "/api/v2/sources", watch_sites, times=1)
        click("新建监听")
        fill("query", "远岸")
        fill("episodes", "1, 3, 12")
        click("全选")
        count = pg.locator(".site-select .selection-count")
        selected = int(count.inner_text().rstrip("项"))
        assert selected >= 2
        pg.get_by_role("combobox", name="核验方式").click()
        pg.get_by_role("option", name="取种核验文件").click()
        assert count.inner_text() == f"{selected - 1}项"
        click("清空")
        click("全选")
        assert count.inner_text() == f"{selected - 1}项"
        click("清空")
        pg.get_by_role("combobox", name="核验方式").click()
        pg.get_by_role("option", name="仅搜索").click()
        pg.get_by_role("combobox", name="监听站点").click()
        pg.get_by_role("option", name="本地片库").click()
        pg.keyboard.press("Escape")
        shot("new")
        click("保存监听")
        pg.get_by_text("本地片库 命中", exact=False).wait_for(timeout=18000)
        shot("watch")
        click("详情")
        pg.get_by_text("目标集", exact=False).wait_for()
        click("关闭")
        click("立即检查")
        pg.get_by_text("排队中").wait_for()
        click("暂停")
        pg.get_by_text("已暂停监听", exact=True).wait_for()
        pg.locator("main").get_by_text("已暂停", exact=True).wait_for()
        click("恢复")
        click("执行记录", "link")
        pg.get_by_text("本地片库 命中", exact=False).first.wait_for()
        shot("history")
        tab("定时任务")
        click("管理资源监听", "link")
        pg.get_by_text("监听规则", exact=False).first.wait_for()
        pg.set_viewport_size({"width": 375, "height": 812})
        shot("watch-phone")

        def post(path, body):
            r = pg.request.post(
                url + "/api/v2/" + path,
                headers={
                    "Origin": url,
                    "X-Cola-Request": "v2",
                    "Idempotency-Key": "cleanup-browser-sample",
                },
                data=body,
            )
            assert r.ok, r.text()
            return r.json()

        v = post("resource-verifications", {"work": "coast"})
        post("me/subscriptions", {"verificationId": v["verificationId"], "episode": 3})
        pg.goto(url + "/records")
        click("文件清理", "link")
        pg.get_by_text("无实际文件", exact=False).first.wait_for()
        shot("cleanup-phone")
        click("永久保留")
        tab("永久保留")
        click("解除永久保留")
        tab("清理规则")
        click("设置规则")
        click("预览影响")
        pg.get_by_text("影响清单", exact=False).wait_for()
        pg.get_by_text("确认保存规则").scroll_into_view_if_needed()
        pg.mouse.wheel(0, 140)
        shot("rules-phone")
        click("确认保存规则")
        pg.get_by_text("保留 30 天", exact=False).wait_for()
        pg.goto(url + "/home")
        click("系统管理")
        click("自动补种", "menuitem")
        pg.get_by_text("保存策略").wait_for()
        shot("refill-phone")
        pg.set_viewport_size({"width": 1360, "height": 880})
        shot("refill")
        click("刷新做种统计")
        pg.get_by_text("未接入独立下载器").wait_for()
        shot("refill-error")
        tab("补种记录")
        pg.get_by_text("暂无补种记录").wait_for()
        pg.goto(url + "/records")
        pg.wait_for_load_state("networkidle")
        click("详情")
        click("仅删除我的记录")
        pg.get_by_text("仅从我的下载记录中移除本条", exact=False).wait_for()
        shot("dismiss-desktop")
        blocked = "请先核对清理、选集或换源结果，再删除记录"
        pattern = "**/api/v2/me/records/*"
        pg.route(
            pattern, lambda route: route.fulfill(status=409, json={"message": blocked})
        )
        click("确认删除记录")
        pg.get_by_text(blocked).wait_for()
        shot("dismiss-blocked")
        pg.unroute(pattern)
        click("取消")
        pg.get_by_text(blocked).wait_for(state="hidden")
        pg.set_viewport_size({"width": 375, "height": 812})
        click("仅删除我的记录")
        shot("dismiss-phone")
        with pg.expect_response(
            lambda r: "/api/v2/me/records/" in r.url and r.request.method == "DELETE"
        ) as deletion:
            click("确认删除记录")
        assert deletion.value.status == 200
        pg.get_by_text("暂无下载记录").wait_for()
        pg.reload()
        pg.get_by_text("暂无下载记录").wait_for()
        shot("dismiss-empty")
        pg.goto(url + "/subscriptions")
        pg.get_by_role("button", name="立即检查", exact=True).wait_for()
        assert not errors, errors
        print(
            "PASS: real local scheduler, watch, personal task filter, cleanup preview, retention, refill offline, personal history dismissal, desktop and mobile"
        )
    except Exception:
        print(pg.locator("main").inner_text()[:480], errors)
        pg.screenshot(path=root / "failed.png", full_page=True)
        raise
    finally:
        b.close()
