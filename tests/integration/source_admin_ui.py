"""Isolated, offline station management test with a real Chrome and a temporary store."""
import json
import os
import tempfile
import threading
from pathlib import Path
from unittest.mock import Mock

from playwright.sync_api import expect, sync_playwright

from app.server import Application, ColaServer, Handler, Store


def check(root, browser):
    qb = Mock(side_effect=AssertionError)
    app = Application(Store(root), "offline", qb_factory=qb)
    app.sources.settings.baseline = root / "empty"
    app.sources.catalogs.get = Mock(return_value=b'{"ret":0,"data":{"data":[],"meta":{"last_page":1}}}')
    with ColaServer(("127.0.0.1", 0), Handler) as server:
        server.application = app
        threading.Thread(target=server.serve_forever, daemon=True).start()
        page = browser.new_page(viewport={"width":1280, "height":900}, has_touch=True)
        page.set_default_timeout(5000)
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        url = f"http://127.0.0.1:{server.server_port}"
        page.route("**/*", lambda r: r.continue_() if r.request.url.startswith(url + "/") else r.abort())
        loc = page.locator
        try:
            page.goto(url, wait_until="networkidle")
            loc("#password input").fill("offline")
            loc("#login-form wa-button").click()
            loc("#nav-sources").click()
            loc("#src-toggle").click()
            expect(loc("#src-sites > .src-line")).to_have_count(8)
            loc("#src-add").click()
            for k,v in dict(id="demo",domain="pt.example.org",label="示例站",tv="402",anime="405,412",
                            rule="按站规保种",minutes="35").items():
                loc("#src-def-"+k+" input").fill(v)
            for width in (1280,801,390,320):
                page.set_viewport_size({"width":width,"height":900})
                loc("#src-definition").scroll_into_view_if_needed()
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), width
                if os.environ.get("SITE_SHOTS"):
                    page.screenshot(animations="disabled", path=str(Path(os.environ["SITE_SHOTS"]) / f"站点管理-{width}.png"))
            loc(".src-apply").tap()
            row = loc("#src-site-demo")
            expect(row).to_be_visible()
            row.locator(".src-edit").tap()
            row.locator("wa-input[type=password] input").first.fill("dummy-secret")
            row.locator(".src-credential").first.tap()
            expect(row.locator(".src-checks")).to_contain_text("0 条")
            row.locator(".src-detail:visible wa-input input").fill("Show")
            expect(row.locator(".src-checks")).not_to_contain_text("0 条")
            row.locator(".src-test-api").tap()
            expect(row.locator(".src-checks")).to_contain_text("0 条")
            row.locator("wa-checkbox").tap()
            loc("#src-save").tap()
            expect(loc("#src-message")).to_contain_text("已保存")
            page.set_viewport_size({"width":1280,"height":900})
            rows = loc("#src-order .src-line")
            expect(rows.last).to_contain_text("示例站")
            loc("#src-order").scroll_into_view_if_needed()
            rows.last.drag_to(rows.first)
            expect(rows.first).to_contain_text("示例站")
            loc("#src-save").click()
            expect(loc("#src-message")).to_contain_text("已保存")
            loc("#src-export").click()
            with page.expect_download() as download:
                loc(".src-download").click()
            payload = download.value.path().read_text()
            assert "dummy-secret" not in payload and len(json.loads(payload)["sites"]) == 9
            loc(".src-close").click()
            loc("#src-import").click()
            loc("#src-definition textarea").fill(payload)
            loc(".src-apply").click()
            loc("#confirm-accept").click()
            expect(loc("#src-definition textarea")).to_have_count(0)
            page.reload(wait_until="networkidle")
            loc("#nav-sources").click()
            loc("#src-toggle").click()
            expect(rows.first).to_contain_text("示例站")
            row.locator(".src-define").click()
            expect(loc("#src-def-minutes input")).to_have_value("35")
            expect(loc("#src-def-domain input")).to_be_disabled()
            assert not errors, errors
            qb.assert_not_called()
            print("PASS add, credentials, automatic check, sorting, export/import, persistence and responsive layout")
        finally:
            if errors:
                print(errors)
            page.close()
            server.shutdown()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory, sync_playwright() as pw:
        chrome = pw.chromium.launch(headless=True, channel="chrome")
        try:
            check(Path(directory), chrome)
        finally:
            chrome.close()
