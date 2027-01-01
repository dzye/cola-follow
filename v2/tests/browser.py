"""Run both processes with the same fresh COLA_TEST_DIR. Never use the live service."""

import os
import secrets
import sys
from pathlib import Path

root = Path(os.environ["COLA_TEST_DIR"]).resolve()
data = root / "isolated"
if sys.argv[1:] == ["serve"]:
    import uvicorn

    from cola2.api import build
    from cola2.connectors import Hub

    assert not data.exists()
    uvicorn.run(build(data, hub=Hub()), host="127.0.0.1", port=18779, access_log=False)
    raise SystemExit

from playwright.sync_api import expect, sync_playwright  # noqa: E402

url = "http://127.0.0.1:18779"
errors = []
pw = secrets.token_urlsafe(22)


def guard(route):
    if (
        "webawesome" in route.request.url.lower()
        or "web-awesome" in route.request.url.lower()
    ):
        errors.append("legacy UI dependency")
    if route.request.url.startswith(url + "/"):
        return route.continue_()
    errors.append("external request")
    route.abort()


def open_page(width, path):
    ctx = b.new_context(
        viewport={"width": width, "height": 880},
        has_touch=width < 900,
        service_workers="block",
    )
    ctx.route("**/*", guard)
    pg = ctx.new_page()
    pg.set_default_timeout(4000)
    pg.on("pageerror", lambda e: errors.append(str(e)))
    pg.goto(url + path)
    pg.wait_for_load_state("networkidle")
    return pg


def snap(tag):
    pg.wait_for_timeout(700)
    pg.screenshot(path=root / (tag + ".png"), full_page=tag != "retain-mobile")
    assert pg.evaluate("document.documentElement.scrollWidth<=innerWidth"), tag


def click(label):
    pg.get_by_role("button", name=label, exact=True).click()


def fill(name, value):
    pg.locator('[name="' + name + '"]').fill(value)


def login(name):
    fill("username", name)
    fill("password", pw)
    click("登录")
    pg.get_by_text("最近下载", exact=True).wait_for()
    primary = pg.locator('main a[href="/search"]')
    assert (
        primary.evaluate("el => getComputedStyle(el).backgroundColor")
        == "rgb(0, 117, 222)"
    )
    touch = pg.viewport_size["width"] <= 880
    assert pg.get_by_role("button", name="账号菜单").bounding_box()["height"] >= (
        44 if touch else 36
    )
    assert primary.bounding_box()["height"] == (44 if touch else 32)


def choose():
    pg.get_by_role("link", name="找资源", exact=True).first.click()
    pg.get_by_role("searchbox").fill("远岸")
    pg.wait_for_timeout(450)
    assert pg.get_by_text("选择集数").count() == 0
    click("搜索")
    click("选择集数")
    pg.get_by_text("仅补第 8 集").wait_for()


with sync_playwright() as pl:
    browser_path = os.environ.get("CHROMIUM_BIN")
    b = pl.chromium.launch(headless=True, executable_path=browser_path)
    pg = open_page(1360, "/")
    try:
        snap("setup")
        fill("code", (data / "setup-code").read_text().strip())
        fill("username", "owner")
        fill("password", pw)
        fill("confirm", pw)
        click("创建管理员")
        pg.get_by_text("返回登录").click()
        fill("username", "owner")
        fill("password", "bad")
        click("登录")
        pg.get_by_text("用户名或密码不正确", exact=False).wait_for()
        snap("invalid")
        login("owner")
        snap("empty")
        pg.goto(url + "/account")
        click("创建令牌")
        fill("agentName", "Test Agent")
        pg.get_by_role("combobox", name="选择站点").click()
        pg.get_by_role("option", name="本地片库", exact=True).click()
        fill("agentPassword", pw)
        click("生成令牌")
        pg.get_by_text("令牌仅显示这一次", exact=False).wait_for()
        click("完成")
        pg.reload()
        click("撤销")
        click("确认撤销")
        pg.get_by_text("已撤销", exact=False).first.wait_for()
        click("操作记录")
        pg.get_by_text("撤销令牌 · 成功", exact=False).first.wait_for()
        assert "cola_mcp_" not in pg.locator("body").inner_text()
        snap("agent-desktop")
        pg.set_viewport_size({"width": 390, "height": 850})
        snap("agent-mobile")
        pg.set_viewport_size({"width": 1360, "height": 880})
        pg.goto(url + "/")
        click("系统管理")
        pg.get_by_role("menuitem", name="站点管理").click()
        pg.get_by_text("备用片库", exact=True).wait_for()
        click("新增站点")
        fill("id", "harbor")
        fill("label", "海港影视")
        fill("domain", "harbor.example.org")
        fill("category", "402")

        def pick(label, value):
            pg.get_by_role("combobox", name=label, exact=True).click()
            pg.get_by_role("option", name=value, exact=True).click()

        pick("追更授权", "允许")
        pick("整季合集", "允许选集")
        pick("参与跨站换源", "允许")
        snap("pack-site")
        click("保存站点")
        pg.get_by_text("海港影视", exact=True).wait_for()
        click("保种保护与换源")
        pg.get_by_text("保存保护设置").wait_for()
        fill("minimum", "4")
        click("保存保护设置")
        pg.get_by_text("保护设置已保存").wait_for()
        snap("protection")
        pg.keyboard.press("Escape")
        snap("sites")
        click("凭据与验证")
        dialog = pg.get_by_role("dialog")
        dialog.get_by_text("验证登录态", exact=True).or_(
            dialog.locator("form")
        ).first.wait_for()
        dialog.get_by_role("button", name="新增资源映射").click()
        for width in (1360, 375):
            pg.set_viewport_size(dict(width=width, height=820))
            pg.wait_for_timeout(160)
            assert dialog.evaluate(
                "d=>d.scrollWidth<=d.clientWidth && d.getBoundingClientRect().width<=innerWidth"
            )
            assert dialog.locator(".mapping-fields").last.evaluate(
                "d=>d.scrollWidth<=d.clientWidth"
            )
            snap("credentials-" + str(width))
        pg.set_viewport_size(dict(width=1360, height=880))
        pg.keyboard.press("Escape")
        dialog.wait_for(state="hidden")

        # Keep the actual saved row on page two, without persisting test-only filler.
        def extra_sites(route):
            response = route.fetch()
            payload = response.json()
            payload["items"][:0] = [
                dict(payload["items"][0], id=f"fixture{n}", label=f"样本站 {n}")
                for n in range(10)
            ]
            route.fulfill(response=response, json=payload)

        pg.route(url + "/api/v2/admin/sites", extra_sites)
        pg.reload()
        click("下一页")
        backup = pg.get_by_role("article").filter(has_text="备用片库")
        backup.get_by_role("button", name="编辑").click()
        dialog.locator('[name="priority"]').fill("99")
        pg.keyboard.press("Escape")
        dialog.wait_for(state="hidden")
        assert backup.is_visible()
        assert "优先级 99" not in backup.inner_text()
        pg.get_by_role("article").filter(has_text="备用片库").get_by_role(
            "button", name="编辑"
        ).click()
        fill("priority", "5")
        click("保存站点")
        pg.get_by_text("优先级 5", exact=False).wait_for()
        pg.set_viewport_size({"width": 375, "height": 812})
        snap("sites-mobile")
        backup.get_by_role("button", name="编辑").click()
        dialog.wait_for()
        assert dialog.evaluate(
            "d=>d.scrollWidth<=d.clientWidth && d.getBoundingClientRect().width<=innerWidth"
        )
        snap("site-modal-mobile")
        dialog.get_by_role("button", name="取消").click()
        assert backup.is_visible()
        pg.unroute(url + "/api/v2/admin/sites", extra_sites)
        pg.set_viewport_size({"width": 1360, "height": 880})
        pg.get_by_role("link", name="找资源", exact=True).first.click()
        pg.get_by_role("combobox", name="站点", exact=True).click()
        pg.get_by_role("option", name="本地片库").click()
        pg.keyboard.press("Escape")
        pg.get_by_role("searchbox").fill("远岸")
        click("搜索")
        expect(pg.get_by_text("选择集数")).to_have_count(2)
        snap("multi")
        pg.set_viewport_size({"width": 375, "height": 812})
        snap("multi-mobile")
        buttons = [
            pg.get_by_role("button", name=name, exact=True).bounding_box()
            for name in ("搜索", "重置")
        ]
        station = pg.get_by_role("combobox", name="站点", exact=True).bounding_box()
        assert (
            station["y"] + station["height"] <= buttons[0]["y"]
            and buttons[1]["x"] > buttons[0]["x"]
        )
        assert all(button["height"] >= 44 for button in buttons)
        click("重置")
        expect(pg.get_by_role("searchbox")).to_have_value("")
        expect(pg.get_by_text("选择集数")).to_have_count(0)
        pg.get_by_role("searchbox").fill("远岸")
        pg.get_by_role("searchbox").press("Enter")
        expect(pg.get_by_text("选择集数")).to_have_count(1)
        pg.set_viewport_size({"width": 1360, "height": 880})
        pg.get_by_role("link", name="首页", exact=True).first.click()
        click("系统管理")
        pg.get_by_role("menuitem", name="用户管理").click()
        click("新增用户")
        fill("username", "member")
        fill("display", "小林")
        click("创建并生成激活码")
        code = pg.locator("output").inner_text()
        click("已保存，返回列表")
        pg.get_by_text("member", exact=True).first.wait_for()
        click("member")
        pg.get_by_text("账号管理记录").wait_for()
        click("返回列表")
        snap("admin")
        pg.get_by_role("searchbox").fill("missing")
        click("查询")
        pg.get_by_text("没有符合条件的用户").wait_for()
        snap("empty-filter")
        click("重置")
        pg.get_by_text("member", exact=True).first.wait_for()
        pg.set_viewport_size({"width": 375, "height": 812})
        snap("mobile-admin")
        pg.set_viewport_size({"width": 1360, "height": 880})
        choose()
        snap("select")
        click("仅补第 8 集")
        pg.get_by_text("模拟已接收", exact=False).wait_for()
        listing = pg.context.request.get(url + "/api/v2/me/records")
        assert listing.ok, listing.text()
        first = listing.json()["items"][0]
        owner = pg
        pg = open_page(375, "/activate")
        fill("code", code)
        fill("password", pw)
        fill("confirm", pw)
        click("设置密码")
        pg.get_by_text("返回登录").click()
        login("member")
        assert pg.get_by_role("button", name="系统管理").count() == 0
        choose()
        snap("mobile")
        click("从第 8 集订阅")
        pg.get_by_text("模拟已接收", exact=False).wait_for()
        details = []
        pg.on(
            "request",
            lambda req: (
                details.append(req.url) if "/api/v2/me/records/" in req.url else None
            ),
        )
        pg.get_by_text("查看下载记录").click()
        pg.get_by_text("模拟已接收", exact=True).wait_for()
        assert not details
        expect(pg.get_by_text("锁定保留")).to_have_count(0)
        pattern = "**/api/v2/me/records/*"
        pg.route(
            pattern,
            lambda route: route.fulfill(status=404, json={"message": "测试记录已移除"}),
        )
        click("详情")
        pg.get_by_text("测试记录已移除").wait_for()
        pg.unroute(pattern)
        details.clear()
        click("重试")
        pg.get_by_text("锁定保留", exact=True).wait_for()
        assert len(details) == 1
        snap("detail-mobile")
        click("关闭")
        snap("records")
        assert (
            pg.context.request.get(url + "/api/v2/me/records/" + first["id"]).status
            == 404
        )
        assert owner.context.request.get(
            url + "/api/v2/system/tasks/summary"
        ).json() == {"accepted": 1}
        pg.set_viewport_size({"width": 768, "height": 1024})
        pg.get_by_role("link", name="我的订阅").click()
        pg.get_by_text("已登记").wait_for()
        snap("tablet")
        click("添加订阅")
        pg.get_by_label("剧集或动漫名称").fill("远岸")
        click("重置")
        expect(pg.get_by_label("剧集或动漫名称")).to_have_value("")
        click("关闭")
        click("详情")
        pg.get_by_role("dialog").get_by_text("集开始", exact=False).wait_for()
        click("关闭")
        click("设置")
        pg.get_by_text("保存订阅", exact=True).wait_for()
        pick("检查频率", "定时自动检查")
        fill("interval", "45")
        snap("edit-follow")
        click("保存订阅")
        pg.get_by_text("每 45 分钟", exact=False).wait_for()
        pg.get_by_text("立即检查", exact=True).wait_for()
        click("立即检查")
        pg.get_by_text("新增 4 集", exact=False).wait_for()
        click("暂停")
        pg.get_by_text("已暂停", exact=True).wait_for()
        click("恢复")
        pg.get_by_text("已登记", exact=True).wait_for()
        snap("follow")
        click("更多")
        pg.get_by_role("menuitem", name="移除", exact=True).click()
        pg.get_by_text("确认移除", exact=True).wait_for()
        click("取消")
        pg.get_by_role("link", name="任务中心").click()
        pg.get_by_text("新增 4 集", exact=False).wait_for()
        snap("tasks")
        pg.set_viewport_size({"width": 375, "height": 812})
        choose()
        for n in (8, 2, 4):
            click(f"第 {n} 集")
        snap("pack-mobile")
        click("仅下载所选 2 集")
        pg.get_by_text("已提交 2 集", exact=False).wait_for()
        pg.get_by_text("查看下载记录").click()
        for width in (1360, 1024, 768, 375):
            pg.set_viewport_size({"width": width, "height": 812})
            pg.get_by_role("button", name="详情", exact=True).first.wait_for()
            snap("records-" + str(width))
        pg.get_by_role("button", name="详情", exact=True).first.click()
        pg.get_by_role("button", name="锁定保留", exact=True).first.click()
        pg.get_by_text("已锁定保留", exact=False).first.wait_for()
        snap("retain-mobile")
        click("解除锁定")
        pg.get_by_text("锁定保留", exact=True).wait_for()
        click("关闭")
        click("账号菜单")
        pg.get_by_text("退出登录").click()
        pg.get_by_text("登录 Cola").wait_for()
        assert not errors, errors
        print(
            "PASS: isolated setup, sign-in, user activation, search, shared delivery, privacy, logout"
        )
    except Exception:
        print(errors)
        print(pg.locator("body").inner_text()[:400].replace(pw, "***"))
        pg.screenshot(path=root / "debug.png")
        raise
    finally:
        b.close()
