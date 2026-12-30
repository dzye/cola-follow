"""Isolated browser acceptance. No external service access or real secrets."""
from pathlib import Path
import tempfile
import threading
import time

from playwright.sync_api import sync_playwright, expect

from app.server import Application, Store, ColaServer, Handler


def check(browser, root):
    store = Store(root)
    app = Application(store, "offline")
    server = ColaServer(("127.0.0.1", 0), Handler)
    server.application = app
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    page = browser.new_page(viewport={"width": 1280, "height": 900}, has_touch=True)
    page.set_default_timeout(5000)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.route("**/*", lambda route: route.continue_() if route.request.url.startswith(base+"/") else route.abort())
    loc = page.locator
    try:
        page.goto(base, wait_until="networkidle")
        loc("#password input").fill("offline")
        loc("#login-form wa-button").click()
        loc("#nav-settings").click()
        loc("#tab-sub-connections").click()
        loc("#sub-connections input[type=password]").first.fill("offline-only")
        loc("#sub-connections wa-button.primary").click()
        expect(loc("#sub-connections wa-input input").first).to_have_attribute("placeholder", "已保存，留空保持不变")
        assert "offline-only" not in page.content()
        for width in (1280, 768, 390, 320):
            page.set_viewport_size({"width": width, "height": 844})
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), width
        loc("#nav-toggle").tap()
        loc("#nav-parameters").tap()
        loc("#tab-sub-options").tap()
        expect(loc("#sub-options")).to_contain_text("监听外部下载")
        hardsub = loc("#sub-options wa-checkbox").filter(has_text="识别画面中的中文字幕")
        expect(hardsub).to_have_js_property("checked", True)
        assert hardsub.bounding_box()["height"] >= 44
        hardsub.tap()
        loc("#sub-options wa-input input").first.fill("5")
        with page.expect_response("**/api/subtitles/save") as response:
            loc("#sub-options wa-button.primary").tap()
        assert response.value.ok, response.value.json()
        assert response.value.json()["days"] == 5, response.value.json()
        assert response.value.json()["hardsub"] is False
        expect(hardsub).to_have_js_property("checked", False)
        expect(loc("#sub-options wa-input input").first).to_have_value("5")
        page.wait_for_load_state("networkidle")
        assert app.subtitles.settings()["days"] == 5
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        store.write("""INSERT INTO subtitle_tasks(uid,job,hash,detail,state,created,updated)
                    VALUES ('a','qb-a','a','{"path":"/test/Blue.Planet.II.S01E01.mkv"}','review',0,0)""")
        store.write("""INSERT INTO subtitle_choices(task,meta,body,expires)
                    VALUES(1,'{"site":"assrt","score":81,"format":"ass","name":"Blue.Planet.II.S01E01.ass",
                    "lang":"简英","reason":"片源一致"}',X'00',?)""", (time.time()+100,))
        loc("#nav-toggle").tap()
        loc("#nav-downloads").tap()
        loc("#sub-tasks").tap()
        expect(loc("#sub-results")).to_contain_text("简英")
        assert loc("#sub-results").evaluate("el=>el.scrollWidth<=el.clientWidth+1")
        loc("#sub-results wa-button").last.tap()
        loc("#confirm-cancel").tap()
        expect(loc("#sub-results")).to_contain_text("复查本地字幕")
        loc("#sub-results wa-button").filter(has_text="无需字幕").tap()
        expect(loc("#sub-results")).to_contain_text("已忽略")
        loc("#sub-close").tap()
        assert not errors, errors
        print("PASS subtitle settings, key masking, mobile task review/cancel/ignore, 4 widths")
    finally:
        page.close()
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory, sync_playwright() as pw:
        b = pw.chromium.launch(channel="chrome", headless=True)
        try:
            check(b, Path(directory))
        finally:
            b.close()
