"""Run with PYTHONPATH=. python tests/integration/seeding_ui.py. No NAS or PT connections."""
import tempfile
import threading
from pathlib import Path
from unittest.mock import Mock

from playwright.sync_api import expect, sync_playwright

from app.clients import Problem
from app.server import Application, ColaServer, Handler, Store


def check(root, browser):
    db = Store(root / "state")
    db.save_config(dict(qb_url="http://localhost:8085", qb_user="", qb_pass="", api_key="offline",
                        interval=15, save_path="/test"))
    qb = Mock()
    qb.seeding_rows.return_value = [
        dict(hash=f"{n:040x}", trackers=[{"url": "https://tracker.colapt.com/announce", "status": 2 if n < 5 else 4}],
             state="stalledUP", progress=1) for n in range(1, 6)]
    app = Application(db, "offline", qb_factory=lambda _: qb)
    app.seeding.refresh()
    with ColaServer(("127.0.0.1", 0), Handler) as server:
        server.application = app
        threading.Thread(target=server.serve_forever, daemon=True).start()
        page = browser.new_page(viewport={"width": 1350, "height": 920}, has_touch=True)
        page.set_default_timeout(6000)
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        url = f"http://127.0.0.1:{server.server_port}"
        page.route("**/*", lambda r: r.continue_() if r.request.url.startswith(url + "/") else r.abort())
        loc = page.locator
        try:
            page.goto(url, wait_until="networkidle")
            loc("#password input").fill("offline")
            loc("#login-form wa-button").click()
            expect(loc("#seed-notice")).to_contain_text("7 个站点")
            loc("#seed-notice").click()
            field = loc("#seed-minimum input")
            expect(field).to_have_value("3")
            expect(loc("#seed-rows .seed-line:not(.seed-head)")).to_have_count(8)
            expect(loc("#seed-rows")).to_contain_text("1 个做种任务")
            field.fill("5")
            loc("#seed-save").click()
            expect(loc("#seed-summary")).to_contain_text("8 站不足")
            assert app.seeding.minimum() == 5
            page.reload(wait_until="networkidle")
            loc("#nav-seeding").click()
            expect(field).to_have_value("5")
            expect(loc("#seed-stations wa-checkbox")).to_have_count(8)
            master = loc("#seed-auto-enabled")
            expect(master).to_have_js_property("checked", False)
            expect(loc("#seed-enabled")).to_have_text("已关闭")
            assert app.refill.policy()["auto_enabled"] is False
            assert app.refill.policy()["enabled"] == []
            loc("#seed-options summary").click()
            loc("#seed-site-bao").click()
            loc("#seed-site-lemon").click()
            loc("#seed-consecutive input").fill("4")
            loc("#seed-minutes input").fill("7")
            loc("#seed-max_mb input").fill("512")
            loc("#seed-free").click()
            loc('#seed-free wa-option[value=only]').click()
            loc("#seed-save").click()
            expect(loc("#seed-feedback")).to_contain_text("已保存")
            assert app.refill.policy()["auto_enabled"] is False
            assert app.refill.policy()["enabled"] == ["bao", "lemon"]
            expect(loc("#seed-stations")).not_to_contain_text("等待定时检查")
            master.click()
            expect(loc("#seed-enabled")).to_have_text("保存后开启")
            loc("#seed-save").click()
            expect(loc("#confirm-message")).to_contain_text("烧包、LemonHD")
            loc("#confirm-cancel").click()
            assert app.refill.policy()["auto_enabled"] is False
            loc("#seed-save").click()
            loc("#confirm-accept").click()
            expect(loc("#seed-enabled")).to_contain_text("2 站")
            page.reload(wait_until="networkidle")
            loc("#nav-seeding").click()
            expect(master).to_have_js_property("checked", True)
            expect(loc("#seed-site-lemon")).to_have_js_property("checked", True)
            expect(loc("#seed-site-bao")).to_have_js_property("checked", True)
            expect(loc("#seed-site-cola")).to_have_js_property("checked", False)
            expect(loc("#seed-minutes input")).to_have_value("7")
            loc("#seed-options summary").click()
            expect(loc("#seed-max_mb input")).to_have_value("512")
            expect(loc("#seed-free")).to_have_js_property("value", "only")
            loc("#seed-site-lemon").click()
            loc("#seed-save").click()
            expect(loc("#seed-enabled")).to_contain_text("1 站")
            assert app.refill.policy()["enabled"] == ["bao"]
            qb.add.assert_not_called()
            for width in (1350, 1200, 1061, 930, 801, 768, 390, 320):
                page.set_viewport_size({"width": width, "height": 844})
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), width
                if width <= 800:
                    for selector in ("#seed-refresh", "#seed-save", "#seed-minimum input", "#seed-auto-enabled",
                                     "#seed-site-bao", "#seed-options summary", "#seed-max_mb input"):
                        assert loc(selector).bounding_box()["height"] >= 44, (selector, width)
                page.screenshot(path=str(root / f"{width}.png"))
            master.tap()
            expect(loc("#seed-enabled")).to_have_text("保存后关闭")
            loc("#seed-save").tap()
            expect(loc("#seed-enabled")).to_have_text("已关闭")
            assert app.refill.policy()["auto_enabled"] is False
            assert app.seeding.minimum() == 5
            page.reload(wait_until="networkidle")
            loc("#nav-toggle").tap()
            loc("#nav-seeding").tap()
            expect(field).to_be_enabled()
            expect(master).to_have_js_property("checked", False)
            expect(loc("#seed-site-bao")).to_have_js_property("checked", True)
            expect(loc("#seed-summary")).to_contain_text("下限 5")
            expect(loc("#seed-max_mb")).to_have_js_property("value", "512")
            master.tap()
            loc("#seed-save").tap()
            expect(loc("#confirm-message")).to_contain_text("烧包")
            loc("#confirm-accept").tap()
            expect(loc("#seed-enabled")).to_contain_text("1 站")
            expect(loc("#confirm-accept")).not_to_be_visible()
            field.fill("0")
            expect(loc("#seed-minimum")).to_have_js_property("value", "0")
            expect(loc("#seed-save")).to_have_js_property("disabled", False)
            loc("#seed-save").tap()
            loc("#confirm-cancel").tap()
            expect(loc("#confirm-accept")).not_to_be_visible()
            assert app.seeding.minimum() == 5
            loc("#seed-save").tap()
            loc("#confirm-accept").tap()
            expect(loc("#seed-summary")).to_have_text("保护已关闭")
            expect(loc("#seed-enabled")).to_contain_text("已暂停")
            qb.seeding_rows.side_effect = Problem("下载器不可用")
            loc("#seed-refresh").tap()
            expect(loc("#seed-status")).to_contain_text("下载器不可用")
            expect(loc("#seed-rows .seed-line")).to_have_count(0)
            assert not errors, errors
            print("PASS master switch, station persistence, independent floor, mobile confirmation, error state, 8 widths")
        finally:
            page.close()
            server.shutdown()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory, sync_playwright() as playwright:
        chromium = playwright.chromium.launch(headless=True, channel="chrome")
        try:
            check(Path(directory), chromium)
        finally:
            chromium.close()
