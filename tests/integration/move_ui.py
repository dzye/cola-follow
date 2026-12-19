"""Exercise subscription moves with a real HTTP server, temporary files and an offline qB.
Run with PYTHONPATH=. python tests/integration/move_ui.py [output-folder] [widths...].
"""
import os
import sys
import tempfile
import threading
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

from app.clients import Problem
from app.server import ColaServer, Handler
from cleanup_ui import fixture


def check(browser, width, output, *, abandon=False):
    mobile = width <= 800
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ):
        root = Path(tmp).resolve()
        os.environ.update(COLA_QB_ROOT="/downloads", COLA_MEDIA_ROOT=str(root),
                          COLA_BROWSE_QB_ROOT="/downloads", COLA_BROWSE_ROOT=str(root))
        app = fixture(root)
        store, qb = app.store, app.qb_factory({})
        sub = store.current(1)
        original = sub["save_path"]
        parent = "新盘 · 影视归档"
        (root / parent).mkdir()
        target = "/downloads/" + parent + "/" + qb.dest.name
        store.add_directory("常用", "/downloads/精选")
        assert store.reserve(sub, {"id": 4, "release_name": "Link.Click.S01E04"}, {4}, "4" * 40, "4")

        # Hold one move in progress to exercise protection, then fail one call on touch
        # screens. A retry must never issue a second move for a completed torrent.
        started, proceed = threading.Event(), threading.Event()
        calls = []

        def directory_entries(path):
            folder = root / Path(path).relative_to("/downloads")
            return [item.name for item in folder.iterdir()] if folder.is_dir() else []

        def set_location(key, path):
            assert path == target
            calls.append(key)
            if mobile and len(calls) == 2:
                raise Problem("模拟新盘暂时不可用")
            task = qb.tasks[key]
            task["state"] = "moving"
            started.set()
            assert proceed.wait(30)
            dest = root / parent / qb.dest.name
            dest.mkdir(exist_ok=True)
            (qb.dest / task["name"]).rename(dest / task["name"])
            task.update(state="stalledUP", save_path=path, content_path=path + "/" + task["name"])

        qb.set_location = set_location
        qb.directory_entries = directory_entries
        server = ColaServer(("127.0.0.1", 0), Handler)
        server.application = app
        threading.Thread(target=server.serve_forever, daemon=True).start()
        page = browser.new_page(viewport={"width": width, "height": 844 if mobile else 930},
                                is_mobile=mobile, has_touch=mobile, locale="zh-CN")
        page.set_default_timeout(12000)
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.on("response", lambda r: errors.append((r.status, r.url)) if r.status >= 400 else None)
        loc = page.locator
        move = '[data-sub-action="move"]'
        retry = '[data-sub-action="retry"]'
        end = '[data-sub-action="abandon"]'

        def tap(selector):
            button = loc(selector)
            button.tap() if mobile else button.click()

        def layout(label):
            if output:
                if mobile:
                    page.wait_for_timeout(320)  # Let Chrome clear its touch highlight.
                page.screenshot(path=output / f"{width}-{label}.png", animations="disabled")
            overflow = page.evaluate("""() => [document.documentElement, ...document.querySelectorAll(
                '.panel, .sub, .sub-actions, .record, #move-form, #move-source, #confirm-message'
            )].filter(el => el.clientWidth && el.scrollWidth > el.clientWidth + 1)
              .map(el => el.id || el.className)""")
            assert not overflow, (label, overflow)
            if mobile:
                buttons = loc('[data-sub-action]:visible, #move-dialog wa-button[id]:visible, '
                              '#confirm-dialog wa-button[id]:visible')
                for button in buttons.all():
                    assert button.evaluate("el => el.offsetHeight") >= 44, button.inner_text()

        def preview():
            with page.expect_response("**/api/move") as response:
                tap("#move-preview")
            result = response.value.json()
            assert result["total"] == 3 and result["pending"] == 1 and result["token"], result
            assert result["source"] == original and result["save_path"] == target
            expect(loc("#confirm-message")).to_contain_text(original)
            expect(loc("#confirm-message")).to_contain_text(target)
            expect(loc("#confirm-message")).to_contain_text("需移动 3 个")
            expect(loc("#confirm-message")).to_contain_text("1 个待提交任务")
            expect(loc("#confirm-message")).to_contain_text("已到期 0 集")
            assert result["retention"] == loc("#move-retention").evaluate("el => el.value")

        def confirm_recovery(action):
            with page.expect_response("**/api/move") as response:
                tap("#confirm-accept")
            assert response.value.ok, response.value.json()
            assert response.value.request.post_data_json == {"id": 1, "action": action, "save_path": target}

        def end_partial_move():
            tap(end)
            expect(loc("#confirm-message")).to_contain_text("暂停")
            expect(loc("#confirm-message")).to_contain_text("清理")
            layout("abandon")
            tap("#confirm-cancel")
            expect(loc("#confirm-accept")).to_be_hidden()
            assert store.moving(1) and len(calls) == 2
            tap(end)
            confirm_recovery("abandon")
            expect(loc("#subscriptions .chip")).to_have_text("已暂停")
            expect(loc("#subscriptions .path")).to_have_text(original)
            expect(loc(end)).to_be_hidden()
            expect(loc(retry)).to_be_hidden()
            expect(loc(move)).to_have_js_property("disabled", False)
            assert not store.moving(1) and len(calls) == 2
            assert app.dashboard()["subscriptions"][0]["cleanup"]["days"] == 0
            for job in store.dashboard()["history"]:
                path = target if job["hash"] == calls[0] else original
                assert (job["actual_path"] or job["save_path"]) == path
                expect(loc(f'#history [data-job-id="{job["id"]}"]')).to_contain_text(path)
            layout("abandoned")

        try:
            page.goto(f"http://127.0.0.1:{server.server_port}", wait_until="networkidle")
            loc("#password input").fill("only-for-tests")
            tap("#login-form wa-button")
            expect(loc("#subscriptions .path")).to_have_text(original)
            expect(loc("#history .record")).to_have_count(4)
            expect(loc(end)).to_be_hidden()
            tap(move)
            expect(loc("#move-path input")).to_have_value(original)
            tap("#move-picker [part=combobox]")
            tap('#move-picker wa-option[value="dir-1"]')
            expect(loc("#move-path input")).to_have_value("/downloads/精选/" + qb.dest.name)
            tap("#move-cancel")
            expect(loc("#move-form")).to_be_hidden()
            tap(move)
            expect(loc("#move-path input")).to_have_value(original)
            conflict = root / "冲突" / next(iter(qb.tasks.values()))["name"]
            conflict.parent.mkdir()
            conflict.write_text("keep")
            loc("#move-path input").fill("/downloads/冲突")
            with page.expect_response("**/api/move") as blocked:
                tap("#move-preview")
            assert blocked.value.status in (400, 409)
            errors.remove((blocked.value.status, blocked.value.url))
            expect(loc("#move-msg")).to_contain_text("同名文件")
            assert not calls and conflict.read_text() == "keep"
            tap("#browse-move")
            tap(f'#folder-list wa-tree-item[data-path="{parent}"] > span')
            expect(loc("#folder-path")).to_have_text(target)
            tap("#folder-accept")
            expect(loc("#folder-list")).to_be_hidden()
            expect(loc("#move-path input")).to_have_value(target)
            expect(loc("#move-msg")).to_have_text("")
            if width == 320:
                expect(loc("#move-full-path")).to_contain_text(target)
            layout("destination")
            expect(loc("#move-retention-hint")).to_contain_text("至少再保留 30 天")
            tap("#move-retention [part=combobox]")
            tap('#move-retention wa-option[value="keep"]')
            expect(loc("#move-retention-hint")).to_contain_text("立即被删除")
            preview()
            expect(loc("#confirm-message")).to_contain_text("立即被删除")
            layout("preview")
            tap("#confirm-cancel")
            expect(loc("#confirm-accept")).to_be_hidden()
            assert not calls and store.current(1)["save_path"] == original
            selection = "disable" if width == 320 else "restart"
            tap("#move-retention [part=combobox]")
            tap(f'#move-retention wa-option[value="{selection}"]')
            preview()
            expect(loc("#confirm-message")).to_contain_text("关闭本季自动清理" if selection == "disable" else "至少再保留 30 天")
            tap("#confirm-accept")
            expect(loc("#move-form")).to_be_hidden()
            expect(loc(".move-status")).to_be_visible()
            assert started.wait(5)
            for action in ("move", "remove", "manage", "pause"):
                expect(loc(f'[data-sub-action="{action}"]')).to_have_js_property("disabled", True)
            expect(loc("#history [data-cleanup-action]:visible")).to_have_count(0)
            expect(loc("#subscriptions .path")).to_contain_text(original)
            expect(loc(end)).to_be_hidden()
            layout("moving")
            proceed.set()
            if mobile:
                expect(loc(retry)).to_be_visible(timeout=12000)
                expect(loc(end)).to_be_visible()
                expect(loc(move)).to_be_visible()
                expect(loc("#subscriptions [data-sub-action]:visible")).to_have_count(3)
                expect(loc(".move-status")).to_contain_text(target)
                expect(loc(".move-status")).to_contain_text("1 / 3")
                expect(loc(".move-status")).to_contain_text("模拟新盘暂时不可用")
                layout("retry")
                page.reload(wait_until="networkidle")
                if abandon:
                    end_partial_move()
                    assert not errors, errors
                    print(width, "abandon PASS", flush=True)
                    return
                tap(retry)
                expect(loc("#confirm-message")).to_contain_text(target)
                tap("#confirm-cancel")
                expect(loc("#confirm-accept")).to_be_hidden()
                assert len(calls) == 2 and store.current(1)["save_path"] == original
                tap(retry)
                confirm_recovery("retry")
            # Completion waits for the worker to recheck and for the next dashboard poll.
            expect(loc("#subscriptions .path")).to_have_text(target, timeout=12000)
            expect(loc(".move-status")).to_be_hidden()
            expect(loc(move)).to_have_js_property("disabled", False)
            expect(loc("#history .record")).to_contain_text([target] * 4)
            expect(loc("#history")).not_to_contain_text(original)
            assert len(calls) == 3 + int(mobile) and set(calls) == set(qb.tasks)
            assert calls.count(calls[0]) == 1
            assert store.current(1)["save_path"] == target and store.covered(sub) == {1, 2, 3, 4}
            assert all(t["save_path"] == target and t["state"] == "stalledUP" for t in qb.tasks.values())
            assert store.config()["save_path"] == "/downloads"
            assert app.cleanup._rule(1)["days"] == (0 if selection == "disable" else 30)
            layout("complete")
            assert not errors, errors
            print(width, "PASS", flush=True)
        except Exception:
            if output:
                page.screenshot(path=output / f"{width}-failure.png")
            print(width, errors, loc("#move-msg").text_content(), app.dashboard()["subscriptions"], flush=True)
            raise
        finally:
            proceed.set()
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
                if w == 390:
                    check(chrome, w, out, abandon=True)
        finally:
            chrome.close()
