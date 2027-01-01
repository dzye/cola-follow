"""Standalone browser acceptance on a fresh v2 volume, synthetic data only."""

import os
import secrets
import sys
from pathlib import Path

root = Path(os.environ["COLA_TEST_DIR"]).resolve()
data = root / "center"
url = "http://127.0.0.1:18809"

if sys.argv[1:] == ["serve"]:
    import uvicorn

    from cola2.api import build
    from cola2.connectors import Hub

    assert not data.exists()
    folder = root / "library"
    (folder / "演示").mkdir(parents=True)
    (folder / "演示" / "片段.mkv").write_bytes(b"sample")
    (folder / ".cola2-volume").write_text("test")
    hub = Hub(media=dict(scraper_root=str(folder), host="/sample", volume="test"))
    uvicorn.run(build(data, hub=hub), host="127.0.0.1", port=18809, access_log=False)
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

        pg.goto(url + "/subtitles")
        pg.get_by_text("暂无可用下载记录").wait_for()
        shot("empty")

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

        click("详情")
        click("影视资料", "link")
        fill("year", "2024")
        fill("tmdb", "55")
        click("重置")
        assert not pg.locator('[name="year"]').input_value()
        assert not pg.locator('[name="tmdb"]').input_value()
        click("查询资料")
        pg.get_by_role("alert").wait_for()
        shot("lookup")
        click("执行记录", "link")
        pg.get_by_text("尚未配置 TMDB 读取令牌", exact=False).first.wait_for()
        shot("personal-history")
        pg.goto(url + "/admin/scrape")
        fill("folder", "演示")
        click("预览范围")
        pg.get_by_text("演示/片段.mkv", exact=False).wait_for()
        click("确认本地体检")
        pg.get_by_role("button", name="查看日志").first.wait_for(timeout=8000)
        assert not pg.locator("pre").count()
        click("查看日志")
        pg.get_by_text("缺 NFO", exact=False).first.wait_for()
        shot("scrape")
        tab("自动入库")
        pg.get_by_text("暂无入库任务").wait_for()
        assert pg.get_by_role("button", name="开启自动入库").is_disabled()
        shot("pipeline-empty")
        tab("定时扫描")
        click("扫描子目录", "combobox")
        click("演示", "option")
        pg.get_by_text("/sample/演示 · 可写").wait_for()
        shot("plan")
        pg.set_viewport_size({"width":390,"height":844})
        shot("scan-mobile")
        click("上一级")
        pg.get_by_text("/sample",exact=True).wait_for()
        pg.set_viewport_size({"width":1360,"height":880})
        tab("飞牛授权")
        pg.goto(url + "/admin/notifications")
        click("发送测试消息")
        click("取消发送")
        click("发送测试消息")
        click("确认发送测试")
        pg.get_by_text("请先配置系统 WXPush 通道", exact=False).last.wait_for()
        test_run = pg.locator("article.row").filter(has_text="通道测试").first
        failure = test_run.locator('[data-slot="badge"][data-variant="destructive"]')
        failure.wait_for(timeout=8000)
        assert failure.inner_text() == "失败"
        shot("system")
        pg.goto(
            url + "/tasks/system?view=history&kind=scrape", wait_until="networkidle"
        )
        pg.get_by_text("目录体检", exact=False).first.wait_for()
        shot("calendar-history")
        pg.set_viewport_size({"width": 390, "height": 844})
        pg.goto(url + "/records")
        click("字幕管理", "link")
        pg.get_by_text("等待下载完成", exact=False).first.wait_for()
        shot("subtitles")
        tab("自动字幕与来源")
        for width in (1244, 390):
            pg.set_viewport_size({"width": width, "height": 844})
            for name in ("系统管理", "账号菜单"):
                click(name)
                menu = pg.get_by_role("menu")
                menu.wait_for()
                assert menu.evaluate("e => e.scrollHeight <= e.clientHeight")
                pg.keyboard.press("Escape")
            controls = pg.locator("[data-compact]")
            assert controls.count() >= 4
            assert controls.evaluate_all(
                "els => els.every(e => e.offsetHeight <= 44 && e.scrollWidth <= e.clientWidth)"
            )
        shot("sources")
        pg.goto(url + "/notifications", wait_until="networkidle")
        click("保存设置")
        pg.get_by_text("已保存", exact=True).wait_for()
        shot("notify")
        pg.goto(url + "/metadata", wait_until="networkidle")
        pg.get_by_text("自动补全", exact=True).first.wait_for()
        shot("metadata-settings")
        pg.goto(url + "/admin/scrape", wait_until="networkidle")
        shot("scrape-mobile")
        tab("自动入库")
        shot("pipeline-mobile")
        pg.route(
            "**/api/v2/admin/pipeline?*",
            lambda r: r.fulfill(
                json={
                    "revision": 3,
                    "enabled": True,
                    "folder": "独立库",
                    "warning": "",
                    "total": 2,
                    "nextPage": None,
                    "items": [
                        {
                            "id": "123456789",
                            "label": "字幕补全",
                            "stage": "subtitle",
                            "revision": 4,
                            "updated": 1798545200,
                            "due": None,
                            "summary": "字幕低于 85 分，请在个人字幕页确认并保存后重试",
                        },
                        {
                            "id": "aa2245780",
                            "label": "入库完成",
                            "stage": "done",
                            "revision": 4,
                            "updated": 1798545100,
                            "due": None,
                            "summary": "飞牛已按完整路径收录，文件校验通过",
                            "caption": "简英 · 95 分",
                        },
                    ],
                }
            ),
        )
        pg.goto(url + "/admin/scrape#pipeline")
        pg.reload(wait_until="networkidle")
        pg.get_by_role("button", name="重试此步骤").wait_for()
        shot("pipeline-queue")
        click("重试此步骤")
        pg.get_by_text("任务不存在", exact=False).first.wait_for()
        shot("pipeline-error")
        click("入库记录", "link")
        pg.wait_for_url("**/tasks/system?view=history&kind=pipeline")
        assert not errors, errors
        print(
            "PASS local browser desktop/390px, empty, errors, preview, worker inspection, history, settings and isolation"
        )
    except Exception:
        print(pg.locator("main").inner_text()[:480], errors)
        pg.screenshot(path=root / "failed.png", full_page=True)
        raise
    finally:
        b.close()
