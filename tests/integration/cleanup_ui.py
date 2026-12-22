"""Desktop Chrome and emulated touch test. Only talks to an in-process test server.
Run with PYTHONPATH=. python tests/integration/cleanup_ui.py [output-folder] [widths...].
Requires playwright, Chrome. For the actual qB and disk checks, see cleanup_qb.py.
"""
import hashlib
import os
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import sync_playwright, expect

from app.server import Application, Handler, ColaServer
from app.state import Store
from cleanup_qb import make_torrent


class Site:
    def __init__(self, key):
        pass

    def page(self, *args, **kwargs):
        return {"items": [{"media": {"category": "tv", "title": "山海情", "media_id": "new",
                                     "series": {"season_number": 1}, "year": 2021, "episode_count": 23}}],
                "total_pages": 1}


class Downloads:
    base, user = "http://isolated.invalid", "test"

    def __init__(self, dest):
        self.dest, self.tasks = dest, {}

    def find_many(self, hashes=None):
        return {k: v for k, v in self.tasks.items() if not hashes or k in hashes}

    def find(self, key):
        return self.tasks.get(key)

    def files(self, key):
        return [{"name": self.tasks[key]["name"], "progress": 1, "size": self.tasks[key]["size"]}]

    def add(self, torrent, save_path, stopped=False, tag=None):
        key = hashlib.sha1(torrent[7:-1]).hexdigest()
        name, payload = self.fixture
        (self.dest / name).write_bytes(payload)
        self.tasks[key] = dict(hash=key, name=name, size=len(payload), added_on=int(time.time()),
                               completion_on=int(time.time()), progress=1, state="stalledUP", tags=tag,
                               seeding_time=60, save_path=save_path, content_path=save_path + "/" + name)

    def remove_with_files(self, key):
        path = self.dest / self.tasks.pop(key)["name"]
        assert path.parent == self.dest and path.name == "时光代理人 - S01E01.mkv"
        path.unlink()


def fixture(root):
    dest = root / "时光代理人"
    dest.mkdir()
    store = Store(root / "state")
    store.save_config({"api_key": "offline", "qb_url": Downloads.base, "qb_user": Downloads.user, "save_path": "/downloads"})
    qb = Downloads(dest)
    app = Application(store, "only-for-tests", Site, lambda _: qb)
    sub = store.current(store.add_sub({"media_id": "fixture", "title": dest.name}, 1, 1, [], "/downloads/" + dest.name))
    for n in (1, 2, 3):
        qb.fixture = (f"{dest.name} - S01E0{n}.mkv", os.urandom(1024 * 256))
        torrent, key = make_torrent(*qb.fixture)
        release = {"id": n, "release_name": "Link.Click.S01E0%d.1080p.WEB-DL" % n + (".HEVC" * 25 if n == 2 else "")}
        job = store.reserve(sub, release, {n}, key, str(n))
        src = Site(None)
        src.torrent = lambda _: torrent
        assert app.tracker.deliver(job, src, qb, sub)
    store.write("UPDATE cleanup_files SET included=0 WHERE job_id=2")
    app.cleanup.cycle()
    return app


def navigate(page, name, mobile):
    loc = page.locator
    button = loc("#nav-" + name)
    if mobile:
        loc("#nav-toggle").tap()
        button.tap()
        expect(loc("#main-nav")).to_be_hidden()
    else:
        button.click()
    expect(button).to_have_attribute("aria-current", "page")
    expect(loc('#main-nav [aria-current="page"]')).to_have_count(1)
    expect(loc("#" + name)).to_be_visible()


def open_details(page, mobile, *, sub=None, job=None):
    assert (sub is None) != (job is None)
    selector = (f'#subscriptions [data-sub-id="{sub}"] [data-sub-action=details]' if sub is not None else
                f'#history [data-job-id="{job}"] [data-job-action=details]')
    button = page.locator(selector)
    button.scroll_into_view_if_needed()
    button.tap() if mobile else button.click()
    dialog = page.locator("#details-dialog")
    expect(dialog.locator("dialog[open]")).to_be_visible()
    return dialog


def close_details(page, mobile):
    button = page.locator("#details-close")
    button.tap() if mobile else button.click()
    expect(page.locator("#details-dialog dialog[open]")).to_have_count(0)


def check(browser, width, output):
    mobile = width <= 800
    with tempfile.TemporaryDirectory() as t, patch.dict(os.environ, COLA_QB_ROOT="/downloads",
                                                         COLA_MEDIA_ROOT=str(Path(t).resolve())):
        server = ColaServer(("127.0.0.1", 0), Handler)
        server.application = app = fixture(Path(t).resolve())
        if width == 320:
            # After a partial move, the season directory may differ from an episode's location.
            app.store.write("UPDATE subscriptions SET save_path=? WHERE id=1", ("/downloads/另一目录",))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        page = browser.new_page(viewport={"width": width, "height": 844 if mobile else 930},
                                is_mobile=mobile, has_touch=mobile, locale="zh-CN", timezone_id="Asia/Shanghai")
        page.set_default_timeout(8500)
        errors = []
        page.on("requestfailed", lambda r: errors.append((r.url,r.failure)))
        page.on("console", lambda m: errors.append(m.text[:160]) if m.type=="error" else None)
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.on("response", lambda r: errors.append((r.status, r.url)) if r.status >= 400 else None)
        loc = page.locator

        def tap(selector):
            target = loc(selector).first
            target.tap() if mobile else target.click()

        def shot(label):
            page.wait_for_timeout(320)
            if output:
                page.screenshot(path=output / f"{width}-{label}.png")
            overflow = page.evaluate("""() => [document.documentElement, ...document.querySelectorAll(
            '.panel,.sub,.record,#cleanup-items,#cleanup-form,#confirm-message,.cleanup-actions,.sub-actions,'
            +'#details-fields,#details-cleanup'
            )].filter(e=>e.clientWidth&&e.scrollWidth>e.clientWidth+1).map(e=>e.id||e.className)""")
            assert not overflow, (label, overflow)
            for button in loc('[data-cleanup-action]:visible,[data-sub-action]:visible,[data-job-action]:visible,'
                              '#details-close:visible,#cleanup-save:visible').all():
                assert button.bounding_box()["height"] >= 44, button.inner_text()

        def choose(root, value):
            sel = root + " .cleanup-days"
            tap(sel + " [part=combobox]")
            tap(sel + ' wa-option[value="' + value + '"]')
            page.wait_for_timeout(250)
            assert loc(sel).evaluate("e=>e.value") == value

        def manage():
            tap("#subscriptions .sub:last-child [data-sub-action=manage]")
            expect(loc("#cleanup-form")).to_be_visible()
            page.wait_for_timeout(320)

        def edit_rules_from_details():
            selector = "#details-dialog [data-sub-action=manage]"
            expect(loc(selector)).to_have_text("修改规则")
            tap(selector)
            expect(loc("#cleanup-dialog dialog[open]")).to_be_visible()
            expect(loc("#cleanup-form")).to_be_visible()
            expect(loc("#cleanup-form .cleanup-days")).to_have_js_property("value", "30")
            expect(loc("#cleanup-form .cleanup-keep input")).to_have_value("0")
            expect(loc("#cleanup-history")).to_be_visible()
            expect(loc("#cleanup-history")).to_have_js_property("checked", False)

        def save():
            tap("#cleanup-save")
            tap("#confirm-accept")
            expect(loc("#cleanup-dialog")).to_be_hidden()
            page.wait_for_timeout(240)

        def items():
            return app.action("/api/cleanup", {"action": "list", "id": 1})["items"]

        try:
            page.goto(f"http://127.0.0.1:{server.server_port}")
            page.wait_for_load_state("networkidle")
            loc("#password input").fill("only-for-tests")
            tap("#login-form wa-button")
            expect(loc("#subscriptions .sub")).to_be_visible()
            page.reload(wait_until="networkidle")
            expect(loc("#subscriptions .sub")).to_be_visible()
            expect(loc("#history")).to_be_hidden()
            shot("home")
            # On a restored session, exercise the original buttons before editing any fields.
            tap("#subscriptions [data-sub-action=pause]")
            expect(loc("#subscriptions .chip")).to_have_text("已暂停")
            expect(loc("#check")).to_have_js_property("disabled", True)
            assert not app.store.current(1)["active"]
            page.reload(wait_until="networkidle")
            tap("#subscriptions [data-sub-action=resume]")
            expect(loc("#subscriptions .chip")).to_have_text("追更中")
            expect(loc("#check")).to_have_js_property("disabled", False)
            assert app.store.current(1)["active"]
            app.tracker.wake.clear()
            tap("#check")
            expect(loc("#toast")).to_have_text("已安排检查")
            assert app.tracker.wake.is_set()
            expect(loc("#check")).to_have_js_property("disabled", False)
            navigate(page, "downloads", mobile)
            expect(loc("#home")).to_be_hidden()
            expect(loc("#check:visible, #add:visible, [data-sub-action]:visible")).to_have_count(0)
            expect(loc("#downloads #history .record:visible")).to_have_count(3)
            shot("downloads")
            detail = open_details(page, mobile, job=1)
            expect(detail).to_contain_text("Link.Click.S01E01.1080p.WEB-DL")
            expect(detail).to_contain_text("/downloads/时光代理人")
            expect(detail.locator(".cleanup-info")).to_contain_text("已计划清理")
            shot("download-detail")
            tap("#details-dialog [data-cleanup-action=retrack]")
            expect(loc("#confirm-message")).to_contain_text("第 1 集")
            expect(loc("#confirm-message")).to_contain_text("排除种子 #1")
            expect(loc("#retrack-disposition")).to_have_js_property("value", "keep")
            expect(loc("#retrack-check")).to_have_js_property("checked", True)
            shot("retrack")
            tap("#retrack-disposition [part=combobox]")
            tap('#retrack-disposition wa-option[value="files"]')
            expect(loc("#retrack-hint")).to_contain_text("永久删除")
            tap("#confirm-accept")
            expect(loc("#confirm-message")).to_contain_text("时光代理人 - S01E01.mkv")
            tap("#confirm-cancel")
            expect(loc("#confirm-dialog dialog[open]")).to_have_count(0)
            assert not app.store.rejected(1)
            tap("#details-dialog [data-cleanup-action=delete]")
            expect(loc("#confirm-message")).to_contain_text("/downloads/时光代理人/时光代理人 - S01E01.mkv")
            tap("#confirm-cancel")
            expect(loc("#confirm-dialog dialog[open]")).to_have_count(0)
            expect(detail.locator("dialog[open]")).to_be_visible()
            assert items()[-1]["cleanup"]["state"] == "scheduled"
            close_details(page, mobile)
            navigate(page, "home", mobile)
            expect(loc("#downloads")).to_be_hidden()
            page.reload(wait_until="networkidle")
            detail = open_details(page, mobile, sub=1)
            plan = detail.locator(".cleanup-info")
            expect(plan).to_contain_text("每集保留 30 天")
            shot("subscription-detail")
            edit_rules_from_details()
            shot("manage")
            # Accept the defaults as-is through the preview, then back out.
            tap("#cleanup-save")
            expect(loc("#confirm-accept")).to_have_text("确认保存")
            tap("#confirm-cancel")
            expect(loc("#confirm-dialog dialog[open]")).to_have_count(0)
            expect(loc("#cleanup-save")).to_have_js_property("disabled", False)
            choose("#cleanup-form", "7")
            loc("#cleanup-form .cleanup-keep input").fill("2")
            tap("#cleanup-history")
            expect(loc("#cleanup-history")).to_have_js_property("checked", True)
            tap("#cleanup-close")
            expect(loc("#cleanup-dialog")).to_be_hidden()
            expect(detail.locator("dialog[open]")).to_be_visible()
            expect(plan).to_contain_text("每集保留 30 天")
            assert items()[1]["cleanup"]["state"] == "unmanaged"
            edit_rules_from_details()
            choose("#cleanup-form", "custom")
            loc("#cleanup-form .cleanup-custom input").fill("42")
            loc("#cleanup-form .cleanup-keep input").fill("1")
            tap("#cleanup-history")
            shot("custom")
            tap("#cleanup-save")
            expect(loc("#confirm-items")).to_contain_text("第 2 集")
            expect(loc("#confirm-items")).to_contain_text("/downloads/时光代理人/")
            shot("preview")
            tap("#confirm-cancel")
            expect(loc("#confirm-dialog")).to_be_hidden()
            assert items()[1]["cleanup"]["state"] == "unmanaged"
            save()
            expect(detail.locator("dialog[open]")).to_be_visible()
            expect(plan).to_contain_text("每集保留 42 天")
            expect(plan).to_contain_text("保留最新 1 集")
            expect(detail.locator("#details-msg")).to_contain_text("清理设置已保存")
            shot("subscription-detail-saved")
            assert [j["cleanup"]["state"] for j in items()] == ["protected", "scheduled", "scheduled"]
            close_details(page, mobile)
            expect(loc("#subscriptions .sub")).to_be_visible()
            page.reload(wait_until="networkidle")
            manage()
            expect(loc("#cleanup-form .cleanup-custom input")).to_have_value("42")
            action = '#cleanup-items [data-job-id="1"] [data-cleanup-action='
            tap(action + "pin]")
            expect(loc(action + "unpin]")).to_be_visible()
            assert items()[-1]["cleanup"]["pinned"]
            tap(action + "unpin]")
            tap("#confirm-accept")
            expect(loc(action + "extend]")).to_be_visible()
            original = items()[-1]["cleanup"]["due_at"]
            tap(action + "extend]")
            expect(loc("#extend-days input")).to_have_value("7")
            loc("#extend-days input").fill("5")
            tap("#confirm-accept")
            expect(loc("#cleanup-msg")).to_contain_text("延期 5 天")
            assert items()[-1]["cleanup"]["due_at"] == original + 5 * 86400
            tap(action + "delete]")
            expect(loc("#confirm-message")).to_contain_text("/downloads/时光代理人/时光代理人 - S01E01.mkv")
            expect(loc("#confirm-message")).not_to_contain_text("另一目录")
            shot("delete")
            tap("#confirm-cancel")
            expect(loc("#confirm-dialog")).to_be_hidden()
            assert items()[-1]["cleanup"]["state"] == "scheduled"
            tap(action + "delete]")
            tap("#confirm-accept")
            expect(loc('#cleanup-items [data-job-id="1"] .cleanup-info')).to_contain_text("已清理")
            shot("cleaned")
            # Simulate an unresolved cleanup after a restart, with the original
            # task and file still present. Recovery must protect this episode.
            app.store.write("UPDATE jobs SET state='cleaning' WHERE id=2")
            app.store.write("UPDATE cleanup_files SET requested=?,reason='暂未确认' WHERE job_id=2", (time.time()-90,))
            tap("#cleanup-close")
            expect(loc("#cleanup-dialog")).to_be_hidden()
            manage()
            recover = '#cleanup-items [data-job-id="2"] [data-cleanup-action=retain]'
            tap(recover)
            expect(loc("#confirm-message")).to_contain_text("无法撤回")
            tap("#confirm-cancel")
            expect(loc("#confirm-dialog")).to_be_hidden()
            assert items()[1]["cleanup"]["state"] == "unverified"
            tap(recover)
            tap("#confirm-accept")
            expect(loc('#cleanup-items [data-job-id="2"] .cleanup-info')).to_contain_text("永久保留")
            assert items()[1]["cleanup"]["pinned"]
            shot("recovered")
            choose("#cleanup-form", "0")
            save()
            assert app.dashboard()["subscriptions"][0]["cleanup"]["days"] == 0
            manage()
            app.tracker.wake.clear()
            tap('#cleanup-items [data-job-id="3"] [data-cleanup-action=retrack]')
            expect(loc("#retrack-disposition")).to_have_js_property("value", "keep")
            tap("#retrack-check")
            tap("#confirm-accept")
            expect(loc('#cleanup-items [data-job-id="3"] .cleanup-info')).to_contain_text("错误资源")
            assert not app.tracker.wake.is_set()
            tap("#cleanup-close")
            expect(loc("#subscriptions")).to_contain_text("第 3 集等待新资源")
            navigate(page, "downloads", mobile)
            detail = open_details(page, mobile, job=1)
            tap("#details-dialog [data-cleanup-action=retrack]")
            expect(loc("#retrack-disposition")).to_have_js_property("disabled", True)
            tap("#confirm-accept")
            expect(detail.locator(".cleanup-info")).to_contain_text("错误资源")
            assert app.tracker.wake.is_set()
            close_details(page, mobile)
            navigate(page, "home", mobile)
            expect(loc("#subscriptions")).to_contain_text("第 1 集等待新资源")
            shot("retracking")
            tap("#add")
            loc("#query input").fill("山海情")
            tap("#search-form wa-button")
            tap(".result")
            expect(loc("#new-cleanup")).to_be_visible()
            assert loc("#new-cleanup .cleanup-days").evaluate("e=>e.value") == "30"
            choose("#new-cleanup", "7")
            loc("#new-cleanup .cleanup-seed input").fill("8")
            shot("add")
            tap("#subscribe-form wa-button[type=submit]")
            tap("#confirm-accept")
            expect(loc("#subscriptions .sub")).to_have_count(2)
            subs = app.dashboard()["subscriptions"]
            assert [s["cleanup"]["days"] for s in subs] == [7, 0]
            assert subs[0]["cleanup"]["seed_hours"] == 8
            # Removing the test subscription must not discard the local job history.
            page.reload(wait_until="networkidle")
            detail = open_details(page, mobile, sub=1)
            remove = "#details-dialog [data-sub-action=remove]"
            tap(remove)
            expect(loc("#confirm-message")).to_contain_text("已下载的文件和记录会保留")
            tap("#confirm-cancel")
            expect(loc("#confirm-dialog dialog[open]")).to_have_count(0)
            expect(detail.locator("dialog[open]")).to_be_visible()
            assert app.store.current(1)
            # A concurrent move can block removal. Keep the error and retry in this dialog.
            tap(remove)
            with patch.object(app.store, "moving", return_value=True):
                with page.expect_response("**/api/subscription") as blocked:
                    tap("#confirm-accept")
            assert blocked.value.status == 409
            expect(detail.locator("#details-msg")).to_have_text("请先完成该订阅的目录迁移")
            expect(loc(remove)).to_have_js_property("disabled", False)
            assert app.store.current(1)
            shot("remove-blocked")
            errors.remove((409, blocked.value.url))
            for error in list(errors):
                if isinstance(error, str) and error.startswith("Failed to load resource: the server responded with a status of 409"):
                    errors.remove(error)
            tap(remove)
            tap("#confirm-accept")
            expect(loc("#subscriptions .sub")).to_have_count(1)
            expect(loc("#subscriptions .sub")).to_contain_text("山海情")
            assert not app.store.current(1)
            navigate(page, "downloads", mobile)
            expect(loc("#history .record")).to_have_count(3)
            assert not errors, errors
            print(width, "PASS", flush=True)
        except Exception:
            if output:
                page.screenshot(path=output / f"{width}-failure.png")
            print(width, errors, loc("#cleanup-msg").text_content(), loc("#sub-error").text_content(), flush=True)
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
