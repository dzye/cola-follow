"""Test the folder picker against a temporary NAS tree and an isolated HTTP server.
Run with PYTHONPATH=. python tests/integration/folders_ui.py [output-folder] [widths...].
"""
import os
import sys
import tempfile
import threading
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

from app.server import Application, ColaServer, Handler
from app.state import Store
from cleanup_ui import Downloads, Site


def check(browser, width, output):
    mobile = width <= 800
    root = "/downloads/家庭影音库"
    start = "电视剧/国产"
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, COLA_BROWSE_QB_ROOT=root,
                                                          COLA_MEDIA_ROOT="", COLA_QB_ROOT=""):
        base = Path(tmp).resolve()
        media = base / "NAS media"
        for name in (start + "/精选", "电视剧/海外", "电影", "番剧"):
            (media / name).mkdir(parents=True)
        os.environ["COLA_BROWSE_ROOT"] = str(media)
        store = Store(base / "state")
        config = {"api_key": "offline", "qb_url": Downloads.base, "save_path": root + "/番剧"}
        store.save_config(config)
        store.add_directory("日常", config["save_path"])
        presets = store.directories()
        server = ColaServer(("127.0.0.1", 0), Handler)
        server.application = app = Application(store, "only-for-tests", Site, lambda _: Downloads(media))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        page = browser.new_page(viewport={"width": width, "height": 844 if mobile else 930},
                                is_mobile=mobile, has_touch=mobile, locale="zh-CN")
        page.set_default_timeout(8500)
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.on("response", lambda r: errors.append((r.status, r.url)) if r.status >= 400 else None)
        loc = page.locator

        def tap(selector):
            target = loc(selector)
            target.tap() if mobile else target.click()

        def navigate(view):
            if mobile:
                tap("#nav-toggle")
            tap("#nav-" + view)
            expect(loc("#" + view)).to_be_visible()

        def tree(path):
            expect(loc("#folder-list > wa-tree > wa-tree-item")).to_have_attribute("data-path", path)
            if path:
                expect(loc("#folder-up")).to_be_visible()
            else:
                expect(loc("#folder-up")).to_be_hidden()

        def select(path, accept=True):
            tap(f'#folder-list wa-tree-item[data-path="{path}"] > span')
            expect(loc("#folder-path")).to_contain_text(root + ("/" + path if path else ""))
            expect(loc("#folder-accept")).to_have_js_property("disabled", False)
            if accept:
                tap("#folder-accept")
                expect(loc("#folder-dialog dialog[open]")).to_have_count(0)

        def check_layout(label):
            if output:
                # Let Chrome finish painting the mobile tap highlight before capturing.
                page.wait_for_timeout(320)
                page.screenshot(path=output / f"{width}-{label}.png", animations="disabled")
            overflow = page.evaluate("""() => [document.documentElement, ...document.querySelectorAll(
                '#parameters .panel, #folder-list, .folder-tools, #folder-preview'
            )].filter(el => el.clientWidth && el.scrollWidth > el.clientWidth + 1)
              .map(el => el.id || el.className || el.tagName)""")
            assert not overflow, (label, overflow)
            for button in loc("#folder-start-edit:visible, #parameters [role=tab]:visible, #folder-dialog wa-button[id]:visible").all():
                assert button.evaluate("el => el.offsetHeight") >= 44, (label, button.inner_text())

        try:
            page.goto(f"http://127.0.0.1:{server.server_port}", wait_until="networkidle")
            loc("#password input").fill("only-for-tests")
            tap("#login-form wa-button")
            expect(loc("#home")).to_be_visible()
            page.reload(wait_until="networkidle")
            navigate("parameters")
            expect(loc("#tab-directories").get_by_role("tab")).to_have_attribute("aria-selected", "true")
            expect(loc("#folder-start-edit")).to_be_hidden()
            check_layout("directory-list")
            tap("#tab-folder-start")
            expect(loc("#directory-form")).to_be_hidden()
            expect(loc("#folder-start-path")).to_have_text(root)
            tap("#folder-start-edit")
            tree("")
            select("电视剧", accept=False)
            check_layout("edit")
            select(start)
            expect(loc("#folder-start-path")).to_have_text(root + "/" + start)
            page.reload(wait_until="networkidle")
            navigate("parameters")
            tap("#tab-folder-start")
            expect(loc("#folder-start-path")).to_have_text(root + "/" + start)
            check_layout("parameters")

            tap("#tab-directories")
            tap("#browse-preset")
            tree(start)
            check_layout("picker")
            tap("#folder-up")
            tree("电视剧")
            with page.expect_response("**/api/folders"):
                tap("#folder-refresh")
            tree("电视剧")
            select("电视剧/海外")
            expect(loc("#directory-form [name=path] input")).to_have_value(root + "/电视剧/海外")
            name = loc("#directory-form [name=name] input")
            expect(name).to_have_value("海外")
            tap("#browse-preset")
            tree(start)
            select(start + "/精选")
            expect(name).to_have_value("精选")
            name.fill("手填的目录名")
            expect(name).to_have_value("手填的目录名")
            tap("#browse-preset")
            tree(start)
            select(start)
            expect(name).to_have_value("手填的目录名")

            navigate("settings")
            tap("#browse-default")
            tree(start)
            tap("#folder-up")
            tree("电视剧")
            tap("#folder-up")
            tree("")
            select("电影")
            expect(loc("#settings-form [name=save_path] input")).to_have_value(root + "/电影")
            navigate("parameters")
            navigate("settings")
            expect(loc("#settings-form [name=save_path] input")).to_have_value(root + "/电影")

            # A saved login bypasses the login form's reset handlers. Exercise
            # the default subscription path before touching any folder fields.
            page.reload(wait_until="networkidle")
            tap("#add")
            tap("#search-form wa-button")
            expect(loc("#query:invalid")).to_be_visible()
            expect(loc("#query input")).to_be_focused()
            loc("#query input").fill("山海情")
            tap("#search-form wa-button")
            tap(".result")
            default = config["save_path"] + "/山海情"
            expect(loc("#subscription-path input")).to_have_value(default)
            tap("#subscribe-form wa-button[type=submit]")
            expect(loc("#confirm-message")).to_contain_text(default)
            tap("#confirm-cancel")
            expect(loc("#confirm-dialog dialog[open]")).to_have_count(0)
            tap("#layout-help-toggle")
            expect(loc("#layout-help")).to_be_visible()
            tap("#layout-help-toggle")
            expect(loc("#layout-help")).to_be_hidden()
            tap("#browse-subscription")
            tree(start)
            select(start, accept=False)
            expect(loc("#folder-path")).to_have_text(root + "/" + start + "/山海情")
            tap("#folder-append")
            expect(loc("#folder-path")).to_have_text(root + "/" + start)
            tap("#folder-cancel")
            expect(loc("#folder-dialog")).to_be_hidden()
            expect(loc("#subscription-path input")).to_have_value(default)
            tap("#browse-subscription")
            tree(start)
            expect(loc("#folder-append")).to_have_js_property("checked", True)
            select(start + "/精选")
            expect(loc("#subscription-path input")).to_have_value(root + "/" + start + "/精选/山海情")
            page.keyboard.press("Escape")
            expect(loc("#dialog")).to_be_hidden()

            navigate("parameters")
            # A moved starting folder must not trap the user below the authorized root.
            (media / start).rename(media / "电视剧/新目录")
            with page.expect_response("**/api/folders") as missing:
                tap("#browse-preset")
            assert missing.value.status == 400
            errors.remove((400, missing.value.url))
            expect(loc("#folder-message")).to_contain_text("上一级")
            tap("#folder-up")
            tree("电视剧")
            select("电视剧/新目录", accept=False)
            tap("#folder-cancel")
            expect(loc("#folder-dialog")).to_be_hidden()
            tap("#tab-folder-start")
            expect(loc("#folder-start-path")).to_have_text(root + "/" + start)
            tap("#folder-start-edit")
            tree("")
            select("")
            expect(loc("#folder-start-path")).to_have_text(root)
            tap("#tab-directories")
            tap("#browse-preset")
            tree("")
            check_layout("top")
            assert app.dashboard()["folder_start"] == ""
            tap("#folder-cancel")
            expect(loc("#folder-dialog")).to_be_hidden()
            with patch.dict(os.environ, COLA_BROWSE_ROOT=""):
                page.reload(wait_until="networkidle")
                navigate("parameters")
                tap("#tab-folder-start")
                tap("#folder-start-edit")
                expect(loc("#folder-setup")).to_be_visible()
                expect(loc("#folder-accept")).to_be_hidden()
                check_layout("setup")
            assert store.config() == config and store.directories() == presets
            assert not errors, errors
            print(width, "PASS", flush=True)
        except Exception:
            if output:
                page.screenshot(path=output / f"{width}-failure.png")
            print(width, errors, loc("#folder-message").text_content(), flush=True)
            raise
        finally:
            page.context.close()
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    out = Path(sys.argv[1]) if sys.argv[1:] else None
    if out:
        out.mkdir(exist_ok=True, parents=True)
    with sync_playwright() as p:
        chrome = p.chromium.launch(channel="chrome", headless=True)
        try:
            for w in map(int, sys.argv[2:] or [1440, 390, 320]):
                check(chrome, w, out)
        finally:
            chrome.close()
