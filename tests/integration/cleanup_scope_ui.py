"""Exercise cleanup scope in the subscription form, dashboard, and move preview.
Run with PYTHONPATH=. python tests/integration/cleanup_scope_ui.py [output-folder] [widths...].
"""
import os
import re
import sys
import tempfile
import threading
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

from app.server import ColaServer, Handler
from cleanup_ui import close_details, fixture, open_details


def check(browser, width, output):
    mobile = width <= 800
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, COLA_QB_ROOT="/downloads",
                                                        COLA_BROWSE_ROOT="", COLA_BROWSE_QB_ROOT=""):
        root = Path(tmp).resolve()
        os.environ["COLA_MEDIA_ROOT"] = str(root)
        app = fixture(root)
        original = app.store.current(1)["save_path"]
        server = ColaServer(("127.0.0.1", 0), Handler)
        server.application = app
        threading.Thread(target=server.serve_forever, daemon=True).start()
        page = browser.new_page(viewport={"width": width, "height": 844 if mobile else 930},
                                is_mobile=mobile, has_touch=mobile, locale="zh-CN")
        page.set_default_timeout(8500)
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.on("response", lambda r: errors.append((r.status, r.url)) if r.status >= 400 else None)
        loc = page.locator
        message = loc("#confirm-message")
        hint = loc("#new-cleanup .cleanup-hint")

        def tap(selector):
            target = loc(selector)
            target.tap() if mobile else target.click()

        def cancel():
            tap("#confirm-cancel")
            # The host hides before the inner dialog releases focus.
            expect(loc("#confirm-dialog dialog[open]")).to_have_count(0)

        def warning(element):
            expect(element).to_be_visible()
            expect(element).to_contain_text("清理范围")
            expect(element).not_to_contain_text(re.compile("到期后会被?删除"))
            assert element.evaluate("el => el.scrollWidth <= el.clientWidth + 1")

        def shot(label):
            if output:
                if mobile:
                    page.wait_for_timeout(320)  # Let the touch highlight fade.
                page.screenshot(path=output / f"{width}-scope-{label}.png", animations="disabled")

        try:
            page.goto(f"http://127.0.0.1:{server.server_port}", wait_until="networkidle")
            loc("#password input").fill("only-for-tests")
            tap("#login-form wa-button")
            detail = open_details(page, mobile, sub=1)
            expect(detail.locator(".path")).to_have_text(original)
            tap('#details-dialog [data-sub-action="move"]')
            expect(detail.locator("dialog[open]")).to_have_count(0)
            loc("#move-path input").fill("/downloads2/时光代理人")
            tap("#move-preview")
            warning(message)
            expect(message).to_contain_text("/downloads 下的子目录")
            shot("move")
            cancel()
            tap("#move-cancel")
            expect(loc("#move-dialog")).to_be_hidden()
            assert not app.store.moving(1) and app.store.current(1)["save_path"] == original

            tap("#add")
            # Changing the query invalidates both visible and in-flight results.
            delayed = []
            page.route("**/api/search", lambda route: delayed.append(route), times=1)
            loc("#query input").fill("旧搜索")
            with page.expect_request("**/api/search"):
                tap("#search-form wa-button")
            loc("#query input").fill("山海情")
            with page.expect_response("**/api/search"):
                delayed[0].continue_()
            page.wait_for_load_state("networkidle")
            expect(loc(".result")).to_have_count(0)
            tap("#search-form wa-button")
            expect(loc(".result")).to_have_count(1)
            loc("#query input").fill("新关键词")
            expect(loc(".result")).to_have_count(0)
            loc("#query input").fill("山海情")
            tap("#search-form wa-button")
            tap(".result")
            path = loc("#subscription-path input")
            submit = "#subscribe-form wa-button[type=submit]"
            outside = "/downloads2/山海情"
            for target in (outside, "/downloads"):
                path.fill(target)
                expect(path).to_have_value(target)
                warning(hint)
                tap(submit)
                expect(message).to_contain_text(target)
                warning(message)
                cancel()
            path.fill("/downloads/山海情")
            expect(hint).to_be_hidden()
            tap(submit)
            expect(message).to_contain_text("30 天")
            expect(message).to_contain_text("无法撤销")
            expect(message).not_to_contain_text("清理范围")
            cancel()

            path.fill(outside)
            warning(hint)
            tap(submit)
            warning(message)
            shot("subscribe")
            tap("#confirm-accept")
            expect(loc("#dialog")).to_be_hidden()
            row = '#subscriptions [data-sub-id="2"]'
            warning(loc(row + " .cleanup-info"))
            detail = open_details(page, mobile, sub=2)
            expect(detail.locator(".path")).to_have_text(outside)
            close_details(page, mobile)
            assert app.dashboard()["subscriptions"][0]["cleanup"]["days"] == 30
            tap(row + ' [data-sub-action="manage"]')
            warning(loc("#cleanup-settings .cleanup-hint"))
            shot("manage")
            assert not errors, errors
            print(width, "cleanup scope PASS", flush=True)
        except Exception:
            shot("failure")
            raise
        finally:
            page.context.close()
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    out = Path(sys.argv[1]) if sys.argv[1:] else None
    if out:
        out.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        chrome = p.chromium.launch(channel="chrome", headless=True)
        try:
            for w in map(int, sys.argv[2:] or [1440, 390, 320]):
                check(chrome, w, out)
        finally:
            chrome.close()
