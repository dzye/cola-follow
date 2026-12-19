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
from cleanup_ui import close_details, fixture, navigate, open_details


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
            assert proceed.wait(60)  # Hold the worker while checking each task in its own dialog.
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
        move = '#details-dialog [data-sub-action="move"]'
        remove = '#details-dialog [data-sub-action="remove"]'
        retry = '#subscriptions [data-sub-action="retry"]'
        end = '#subscriptions [data-sub-action="abandon"]'

        def tap(selector):
            button = loc(selector)
            button.tap() if mobile else button.click()

        def layout(label):
            if output:
                if mobile:
                    page.wait_for_timeout(320)  # Let Chrome clear its touch highlight.
                page.screenshot(path=output / f"{width}-{label}.png", animations="disabled")
            overflow = page.evaluate("""() => [document.documentElement, ...document.querySelectorAll(
                '.panel, .sub, .sub-actions, .record, #move-form, #move-source, #confirm-message, #details-fields, #details-cleanup'
            )].filter(el => el.clientWidth && el.scrollWidth > el.clientWidth + 1)
              .map(el => el.id || el.className)""")
            assert not overflow, (label, overflow)
            if mobile:
                buttons = loc('[data-sub-action]:visible, [data-job-action]:visible, #details-close:visible, '
                              '#move-dialog wa-button[id]:visible, '
                              '#confirm-dialog wa-button[id]:visible')
                for button in buttons.all():
                    assert button.evaluate("el => el.offsetHeight") >= 44, button.inner_text()

        def open_move():
            detail = open_details(page, mobile, sub=1)
            expect(detail.locator(".path")).to_have_text(original)
            tap(move)
            expect(detail.locator("dialog[open]")).to_have_count(0)
            expect(loc("#move-path input")).to_have_value(original)

        def check_job_path(job_id, path):
            detail = open_details(page, mobile, job=job_id)
            # A partially moved task can also show the original subscription path.
            expect(detail.locator('dt:text-is("保存目录") + dd')).to_have_text(path)
            if not abandon:
                expect(detail).not_to_contain_text(original)
            close_details(page, mobile)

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
            payload = {"id": 1, "action": action, "save_path": target}
            if action == "retry":
                payload["retention"] = selection
            assert response.value.request.post_data_json == payload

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
            expect(loc(end)).to_be_hidden()
            expect(loc(retry)).to_be_hidden()
            detail = open_details(page, mobile, sub=1)
            expect(detail.locator(".path")).to_have_text(original)
            expect(loc(move)).to_have_js_property("disabled", False)
            close_details(page, mobile)
            assert not store.moving(1) and len(calls) == 2
            assert app.dashboard()["subscriptions"][0]["cleanup"]["days"] == 0
            navigate(page, "downloads", mobile)
            expect(loc("#history .record:visible")).to_have_count(4)
            for job in store.dashboard()["history"]:
                path = target if job["hash"] == calls[0] else original
                assert (job["actual_path"] or job["save_path"]) == path
                check_job_path(job["id"], path)
            layout("abandoned")

        try:
            page.goto(f"http://127.0.0.1:{server.server_port}", wait_until="networkidle")
            loc("#password input").fill("only-for-tests")
            tap("#login-form wa-button")
            expect(loc("#history .record")).to_have_count(4)
            expect(loc(end)).to_be_hidden()
            open_move()
            tap("#move-picker [part=combobox]")
            tap('#move-picker wa-option[value="dir-1"]')
            expect(loc("#move-path input")).to_have_value("/downloads/精选/" + qb.dest.name)
            tap("#move-cancel")
            expect(loc("#move-form")).to_be_hidden()
            open_move()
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
            selection = "disable" if width == 320 else "restart" if mobile else "keep"
            if selection != "keep":
                tap("#move-retention [part=combobox]")
                tap(f'#move-retention wa-option[value="{selection}"]')
            preview()
            notice = {"disable": "关闭本季自动清理", "restart": "至少再保留 30 天", "keep": "立即被删除"}[selection]
            expect(loc("#confirm-message")).to_contain_text(notice)
            with page.expect_response("**/api/move") as submitted:
                tap("#confirm-accept")
            assert submitted.value.ok and submitted.value.request.post_data_json["retention"] == selection
            expect(loc("#move-form")).to_be_hidden()
            expect(loc("#subscriptions .move-status")).to_be_visible()
            assert started.wait(5)
            for action in ("manage", "pause"):
                expect(loc(f'#subscriptions [data-sub-action="{action}"]')).to_have_js_property("disabled", True)
            detail = open_details(page, mobile, sub=1)
            expect(detail.locator(".path")).to_have_text([original, target])
            expect(detail.locator(".cleanup-info")).to_contain_text("迁移期间暂缓清理")
            expect(detail.locator(".cleanup-info")).not_to_contain_text("下次到期")
            expect(detail.locator("[data-sub-action=manage]")).to_have_js_property("disabled", True)
            for selector in (move, remove):
                expect(loc(selector)).to_be_visible()
                expect(loc(selector)).to_have_js_property("disabled", True)
            layout("moving-detail")
            close_details(page, mobile)
            navigate(page, "downloads", mobile)
            expect(loc("#history .record:visible")).to_have_count(4)
            expect(loc("#history [data-cleanup-action]:visible")).to_have_count(0)
            expect(loc("#history")).to_contain_text("迁移期间暂缓清理")
            expect(loc("#history")).not_to_contain_text("已计划清理")
            layout("moving-downloads")
            for job in store.dashboard()["history"]:
                detail = open_details(page, mobile, job=job["id"])
                expect(detail.locator(".cleanup-info")).to_contain_text("迁移期间暂缓清理")
                expect(detail).not_to_contain_text("已计划清理")
                expect(detail.locator("[data-cleanup-action]:visible")).to_have_count(0)
                close_details(page, mobile)
            navigate(page, "home", mobile)
            expect(loc("#subscriptions .cleanup-info")).not_to_contain_text("下次到期")
            expect(loc(end)).to_be_hidden()
            layout("moving")
            # A different season can still be managed, but cannot start another move.
            store.add_sub({"media_id": "fixture", "title": sub["title"]}, 2, 1, [], "/downloads/第二季")
            page.reload(wait_until="networkidle")
            other = '#subscriptions [data-sub-id="2"] '
            expect(loc("#move-queue")).to_be_visible()
            expect(loc(other + '[data-sub-action="manage"]')).to_have_js_property("disabled", False)
            detail = open_details(page, mobile, sub=2)
            expect(detail.locator(".path")).to_have_text("/downloads/第二季")
            expect(loc(move)).to_have_js_property("disabled", True)
            expect(loc(remove)).to_have_js_property("disabled", False)
            tap(remove)
            expect(loc("#confirm-message")).to_contain_text("第 2 季")
            tap("#confirm-cancel")
            expect(loc("#confirm-dialog dialog[open]")).to_have_count(0)
            expect(detail.locator("dialog[open]")).to_be_visible()
            assert store.current(2)
            tap(remove)
            expect(loc("#confirm-message")).to_contain_text("第 2 季")
            tap("#confirm-accept")
            expect(detail.locator("dialog[open]")).to_have_count(0)
            expect(loc("#subscriptions .sub")).to_have_count(1)
            expect(loc("#move-queue")).to_be_hidden()
            assert store.moving(1) and not store.current(2)
            proceed.set()
            if mobile:
                expect(loc(retry)).to_be_visible(timeout=12000)
                expect(loc(end)).to_be_visible()
                expect(loc("#subscriptions [data-sub-action]:visible")).to_have_count(3)
                expect(loc("#subscriptions .move-status")).to_contain_text("1 / 3")
                detail = open_details(page, mobile, sub=1)
                expect(loc(move)).to_be_visible()
                expect(loc(move)).to_have_js_property("disabled", False)
                expect(loc(remove)).to_be_hidden()
                expect(detail.locator(".path")).to_have_text([original, target])
                expect(detail.locator(".move-status")).to_contain_text("1 / 3")
                expect(detail.locator(".move-status")).to_contain_text("模拟新盘暂时不可用")
                layout("retry")
                close_details(page, mobile)
                page.reload(wait_until="networkidle")
                if abandon:
                    end_partial_move()
                    assert not errors, errors
                    print(width, "abandon PASS", flush=True)
                    return
                tap(retry)
                expect(loc("#confirm-message")).to_contain_text(target)
                expect(loc("#confirm-message")).to_contain_text(notice)
                tap("#confirm-cancel")
                expect(loc("#confirm-accept")).to_be_hidden()
                assert len(calls) == 2 and store.current(1)["save_path"] == original
                tap(retry)
                confirm_recovery("retry")
            # Completion waits for the worker to recheck and for the next dashboard poll.
            expect(loc("#subscriptions .move-status")).to_be_hidden(timeout=12000)
            detail = open_details(page, mobile, sub=1)
            expect(detail.locator(".path")).to_have_text(target)
            expect(detail.locator(".move-status")).to_be_hidden()
            expect(loc(move)).to_have_js_property("disabled", False)
            close_details(page, mobile)
            navigate(page, "downloads", mobile)
            expect(loc("#history .record:visible")).to_have_count(4)
            for job in store.dashboard()["history"]:
                check_job_path(job["id"], target)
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
