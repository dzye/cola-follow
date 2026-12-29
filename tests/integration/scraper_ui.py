"""Run as python -m tests.integration.scraper_ui in an isolated test environment."""
import os
import tempfile
import threading
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import sync_playwright, expect

from app.server import Application, Store, ColaServer, Handler


def check(home, browser):
    root = home / "Movie"
    for name in ("电视剧", "电影", "记录片", "纪录片", "动漫", "番剧", "Other"):
        (root / name).mkdir(parents=True)
    video = root / "番剧" / "TEST-123.mp4"
    video.write_bytes(b"video")
    os.utime(video, (1, 1))
    os.environ.update(COLA_MEDIA_ROOT=str(root), COLA_QB_ROOT="/vol2/1000/Movie",
                      COLA_SCRAPER_HOST_ROOT="/vol2/1000/Movie")
    app = Application(Store(home / "data"), "offline")
    server = ColaServer(("127.0.0.1", 0), Handler)
    server.application = app
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    page = browser.new_page(viewport={"width": 1280, "height": 900}, has_touch=True)
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.route("**/*", lambda r: r.continue_() if r.request.url.startswith(base+"/") else r.abort())
    page.set_default_timeout(5000)
    loc = page.locator
    try:
        page.goto(base, wait_until="networkidle")
        loc("#password input").fill("offline")
        loc("#login-form wa-button").click()
        loc("#nav-scraper").click()
        expect(loc("#xy-folders")).to_contain_text("9kg")
        loc("#xy-folders wa-button").filter(has_text="纪录片（记录片）").click()
        expect(loc("#xy-path")).to_contain_text("/记录片")
        loc("#xy-folders wa-button").filter(has_text="上一级").click()
        loc("#xy-folders wa-button").filter(has_text="9kg").click()
        expect(loc("#xy-path")).to_contain_text("/番剧")
        loc("#xy-preview").click()
        expect(loc("#xy-lines")).to_contain_text("TEST-123", timeout=10000)
        expect(loc("#xy-status")).to_contain_text("预览完成")
        assert loc("#xy-run").evaluate("x=>x.disabled")
        for width in (1440, 1280, 1221, 1024, 971, 820, 801, 390, 320):
            page.set_viewport_size({"width": width, "height": 844})
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), width
            if width <= 390:
                assert loc("#xy-preview").bounding_box()["height"] >= 44
        loc("#xy-use").tap()
        loc("#xy-save").tap()
        expect(loc("#toast")).to_contain_text("已保存")
        loc("#xy-user input").fill("offline-user")
        loc("#xy-password input").fill("offline-secret")
        loc("#xy-authorize").tap()
        expect(loc("#xy-password input")).to_have_value("")
        expect(loc("#xy-user input")).to_have_value("")
        expect(loc("#xy-error")).to_contain_text("影视服务地址")
        assert "offline-secret" not in page.content()
        assert not errors, errors
        assert list(video.parent.iterdir()) == [video]
        print("PASS scraper desktop/mobile, preview, save, auth masking")
    finally:
        page.close()
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp, sync_playwright() as pw, patch.dict(os.environ, {}, clear=False):
        os.environ.pop("XIEYIN_FNOS_API", None)
        browser = pw.chromium.launch(channel="chrome", headless=True)
        try:
            check(Path(tmp).resolve(), browser)
        finally:
            browser.close()
