"""Standalone browser acceptance on a fresh v2 volume, synthetic attendance only."""

import os
import secrets
import sys
from pathlib import Path
from unittest.mock import patch

root = Path(os.environ["COLA_TEST_DIR"]).resolve()
data = root / "center"
url = "http://127.0.0.1:18789"

if sys.argv[1:] == ["serve"]:
    import uvicorn
    from test_center import snapshot

    from cola2 import attendance, tasks
    from cola2.api import build
    from cola2.connectors import Hub

    assert not data.exists()
    ts = attendance.stamp("2026-12-30", "10:30")
    original = snapshot(attendance.day_at(ts), True)
    original["synced"] = {k: ts - 7200 for k in attendance.LABELS}

    def exchange(self, command):
        if command:
            if command["revision"] != original["revision"]:
                return {"conflict": True}
            original["revision"] += 1
            site = command["site"]
            original["plan"][site] = dict(
                enabled=command["enabled"], time=command["time"]
            )
            if not command["enabled"]:
                original["synced"].pop(site, None)
        return original

    with (
        patch.dict(os.environ, COLA2_ATTENDANCE_SOCKET="/synthetic"),
        patch.object(attendance.Client, "exchange", exchange),
        patch.object(attendance, "now", return_value=ts),
        patch.object(tasks, "now", return_value=ts),
    ):
        uvicorn.run(
            build(data, hub=Hub()), host="127.0.0.1", port=18789, access_log=False
        )
    raise SystemExit

from playwright.sync_api import sync_playwright  # noqa: E402


def shot(tag):
    pg.wait_for_timeout(350)
    pg.screenshot(path=root / (tag + ".png"), full_page=True)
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
        click("任务中心", "link")
        pg.get_by_text("暂无待执行计划").wait_for()
        shot("center-empty")
        click("系统任务")
        pg.get_by_text("5 / 8 站完成", exact=False).wait_for()
        shot("center")
        click("今日明细")
        pg.get_by_text("98.7%", exact=False).wait_for()
        shot("calendar")
        pg.set_viewport_size({"width": 375, "height": 812})
        shot("calendar-phone")
        click("周")
        assert pg.locator(".tc-month button").count() == 7
        pg.get_by_role("combobox", name="签到站点").click()
        click("烧包", "option")
        pg.get_by_text("26/29", exact=False).wait_for()
        shot("calendar-week")
        tab("定时任务")
        click("编辑计划")
        pg.locator('[name="time"]').fill("17:20")
        click("保存计划")
        pg.get_by_text("每天 17:20", exact=False).wait_for()
        shot("attendance-phone")
        tab("执行记录")
        requests = []
        pg.on(
            "request",
            lambda req: (
                requests.append(req.url) if "/system/tasks" in req.url else None
            ),
        )
        pg.get_by_role("combobox", name="执行状态").click()
        click("失败", "option")
        pg.locator('[name="q"]').fill("无此任务")
        assert not requests
        click("搜索")
        pg.get_by_text("暂无匹配记录", exact=True).wait_for()
        assert "status=failed" in requests[-1]
        click("重置")
        pg.get_by_role("button", name="详情").first.wait_for()
        assert not pg.locator('[name="q"]').input_value()
        assert not any("/tasks/detail" in u for u in requests)
        click("详情")
        pg.get_by_text("核对接收器回执").wait_for()
        shot("history-phone")
        tab("异常任务")
        pg.get_by_text("待处理问题", exact=False).wait_for()
        shot("issues-phone")
        click("我的任务")
        pg.get_by_text("暂无待执行计划").wait_for()
        assert not pg.get_by_text("烧包", exact=True).count()
        click("系统任务")
        pg.route(
            "**/api/v2/system/tasks?*",
            lambda route: route.fulfill(
                status=503, json={"message": "测试接收器暂不可用"}
            ),
        )
        tab("执行记录")
        pg.get_by_text("测试接收器暂不可用").wait_for()
        shot("center-error")
        assert not errors, errors
        print(
            "PASS: scopes, monthly and weekly calendars, narrow and wide screens, filters, plan receipt, detail, issues, offline"
        )
    except Exception:
        print(pg.locator("main").inner_text()[:480], errors)
        pg.screenshot(path=root / "failed.png", full_page=True)
        raise
    finally:
        b.close()
