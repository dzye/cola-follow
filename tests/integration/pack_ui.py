"""Chrome checks with a private SQLite database, temporary videos and offline qB.
Run with PYTHONPATH=. python tests/integration/pack_ui.py [output-folder] [widths...].
"""
import sys
import threading
import time
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

from app.server import ColaServer, Handler
from cleanup_ui import close_details, navigate, open_details

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_pack_cleanup import PackCleanupTests


def check(browser, width, out):
    mobile = width <= 800
    with ExitStack() as stack:
        # Use the same isolated media fixture as the file deletion tests.
        real_sleep = time.sleep
        fixture = PackCleanupTests()
        stack.callback(fixture.doCleanups)
        fixture.setUp()
        stack.enter_context(patch("time.sleep", real_sleep))
        fixture.qb.find_many = lambda hashes: {h: fixture.qb.tasks[h] for h in hashes if h in fixture.qb.tasks}
        fixture.task.update(progress=.5, state="downloading")
        fixture.manifest[1]["progress"], fixture.manifest[2]["progress"] = .75, .25
        app = fixture.app
        app.store.write("UPDATE jobs SET selection_note='合集已选第 2–3 集'")
        app.store.write("UPDATE jobs SET release_name=?", ("Show.S01E01-E03.WEB-DL" + ".HEVC" * 22,))
        other_video = fixture.files[3].read_bytes()
        subtitle = fixture.extra.read_bytes()

        def update_progress():
            fixture.clock.return_value += 15
            app.dashboard()
            for _ in range(100):
                if not app.tracker.download_refreshing:
                    assert not app.tracker.download_failed
                    return
                real_sleep(.02)
            raise AssertionError("offline download progress did not refresh")

        update_progress()
        server = stack.enter_context(ColaServer(("127.0.0.1", 0), Handler))
        server.application = app
        threading.Thread(target=server.serve_forever, daemon=True).start()
        stack.callback(server.shutdown)
        page = browser.new_page(viewport=dict(width=width, height=844 if mobile else 930),
                                is_mobile=mobile, has_touch=mobile, locale="zh-CN", timezone_id="Asia/Shanghai")
        stack.callback(page.context.close)
        page.set_default_timeout(9000)
        errors = []
        page.on("requestfailed", lambda r: errors.append((r.url, r.failure)))
        page.on("console", lambda m: errors.append(m.text[:160]) if m.type == "error" else None)
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.on("response", lambda r: errors.append((r.status, r.url)) if r.status >= 400 else None)
        loc = page.locator
        origin = f"http://127.0.0.1:{server.server_port}"
        page.route("**/*", lambda r: r.continue_() if r.request.url.startswith(origin + "/") else r.abort())

        def tap(selector):
            button = loc(selector)
            expect(button).to_be_visible()
            if mobile:
                # The dialog scales in. Measure and tap the final touch target.
                page.wait_for_function("q => document.querySelector(q)?.getBoundingClientRect().height >= 44",
                                       arg=selector)
                button.tap()
            else:
                button.click()

        def record(n):
            return loc(f'#history [data-job-id="{fixture.jobs[n]}"]')

        def shot(label):
            page.wait_for_timeout(300)
            if out:
                page.screenshot(path=out / f"{width}-{label}.png")
            overflow = page.evaluate("""() => [document.documentElement, ...document.querySelectorAll(
                '.panel,.record,.record-meta,.record-transfer,#cleanup-items,#confirm-message,'
                +'.cleanup-actions,#details-fields,#details-cleanup,.detail-note,.path'
              )].filter(e=>e.clientWidth && e.scrollWidth>e.clientWidth+1).map(e=>e.id||e.className)""")
            assert not overflow, (width, label, overflow)
            if mobile:
                for button in loc('[data-cleanup-action]:visible,[data-job-action]:visible,#details-close:visible').all():
                    assert button.bounding_box()["height"] >= 44, (width, label, button.inner_text())

        try:
            page.goto(origin, wait_until="networkidle")
            loc("#password input").fill("test")
            tap("#login-form wa-button")
            expect(loc("#subscriptions .sub")).to_be_visible()
            page.reload(wait_until="networkidle")
            navigate(page, "downloads", mobile)
            expect(loc("#history .record")).to_have_count(2)
            for n, percent in ((2, "75.0"), (3, "25.0")):
                expect(record(n)).to_contain_text(f"第 {n} 集")
                expect(record(n)).to_contain_text("合集选集")
                expect(record(n).get_by_role("progressbar")).to_have_attribute("aria-valuenow", percent)
                expect(record(n).locator(".download-progress-value")).to_have_text(percent + "%")
            shot("progress")
            detail = open_details(page, mobile, job=fixture.jobs[2])
            expect(detail).to_contain_text("75.0%")
            expect(detail.locator("[data-cleanup-action=delete]")).not_to_be_visible()
            close_details(page, mobile)

            fixture.task.update(progress=1, state="stalledUP")
            fixture.manifest[1]["progress"] = fixture.manifest[2]["progress"] = 1
            fixture.cycle()
            update_progress()
            page.reload(wait_until="networkidle")
            if not loc("#downloads").is_visible():
                navigate(page, "downloads", mobile)
            detail = open_details(page, mobile, job=fixture.jobs[2])
            expect(detail).to_contain_text("COLA_PACK_WRITE_ROOT")
            delete = "#details-dialog [data-cleanup-action=delete]"
            expect(loc(delete)).not_to_be_visible()
            shot("read-only")
            close_details(page, mobile)
            fixture.mapped()
            page.reload(wait_until="networkidle")
            if not loc("#downloads").is_visible():
                navigate(page, "downloads", mobile)
            detail = open_details(page, mobile, job=fixture.jobs[2])
            expect(detail).to_contain_text("合集选集")
            expect(detail).to_contain_text("E02.mkv")
            expect(detail).to_contain_text("已计划清理")
            expect(detail).to_contain_text("100.0%")
            shot("detail")
            tap(delete)
            expect(loc("#confirm-message")).to_contain_text("停止整个合集做种")
            expect(loc("#confirm-message")).to_contain_text(fixture.path + "/season/E02.mkv")
            expect(loc("#confirm-accept")).to_have_text("删除这一集")
            shot("confirmation")
            tap("#confirm-cancel")
            expect(loc("#confirm-dialog dialog[open]")).to_have_count(0)
            expect(detail.locator("dialog[open]")).to_be_visible()
            fixture.assert_untouched()
            assert fixture.status(2)["state"] == "scheduled"
            tap(delete)
            tap("#confirm-accept")
            expect(detail.locator(".cleanup-info")).to_contain_text("已清理")
            shot("cleaned")
            close_details(page, mobile)
            expect(record(2)).to_contain_text("已清理")
            expect(record(3)).to_contain_text("已完成")
            page.reload(wait_until="networkidle")
            if not loc("#downloads").is_visible():
                navigate(page, "downloads", mobile)
            expect(record(2)).to_contain_text("已清理")
            detail = open_details(page, mobile, job=fixture.jobs[3])
            expect(detail).to_contain_text("E03.mkv")
            expect(detail).to_contain_text("已停止做种")
            expect(detail).to_contain_text("已计划清理")
            expect(detail).not_to_contain_text("下载器中未找到")
            shot("remaining")
            tap(delete)
            expect(loc("#confirm-message")).to_contain_text("已停止做种")
            expect(loc("#confirm-message")).to_contain_text(fixture.path + "/season/E03.mkv")
            tap("#confirm-cancel")
            expect(loc("#confirm-dialog dialog[open]")).to_have_count(0)
            assert fixture.qb.removed == [fixture.value] and not fixture.qb.tasks
            assert not fixture.files[2].exists()
            assert fixture.files[3].read_bytes() == other_video
            assert fixture.extra.read_bytes() == subtitle
            assert fixture.status(3)["detached"]
            assert not errors, errors
            print(width, "PASS progress, read-only, cancel, E02 removed, E03 + subtitle preserved", flush=True)
        except Exception:
            if out:
                page.screenshot(path=out / f"{width}-failed.png")
            print(width, errors, flush=True)
            raise


if __name__ == "__main__":
    output = Path(sys.argv[1]) if sys.argv[1:] else None
    if output:
        output.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        chrome = playwright.chromium.launch(channel="chrome", headless=True)
        try:
            for w in map(int, sys.argv[2:] or (1440, 390, 320)):
                check(chrome, w, output)
        finally:
            chrome.close()
