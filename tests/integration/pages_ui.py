"""Exercise SQL-backed dashboard lists in Chrome with a temporary DB and fake downloader.
Run with PYTHONPATH=. python tests/integration/pages_ui.py [output-folder] [widths...].
"""
import os
import sys
import tempfile
import threading
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

from app.server import ColaServer, Handler
from cleanup_ui import fixture, navigate


def manual_pack(app):
    # E01–E03 also have individual download records. E04 only exists in the manual pack.
    qb = app.qb_factory({})
    key, path = "f" * 40, "/downloads/时光代理人"
    qb.tasks[key] = dict(hash=key, name="Link.Click.S01", state="stalledUP", progress=1,
                         save_path=path, content_path=path + "/Link.Click.S01")
    files = []
    for n in range(1, 5):
        app.store.write("INSERT INTO manual_episodes(media_id,season,n,hash) VALUES('fixture',1,?,?)", (n, key))
        files.append(dict(index=n - 1, name=f"Link.Click.S01/Link.Click.S01E0{n}.mkv",
                          size=262144, progress=1, priority=1))
    original, release = qb.files, threading.Event()

    def read_files(value):
        if value != key:
            return original(value)
        # Hold the first qB response until the user opens the details dialog.
        assert release.wait(15)
        return files

    qb.files = read_files
    return release


def populate(store, numbers):
    for n in numbers:
        series, season = (n + 1) // 2, 1 + (n - 1) % 2
        title = f"云海纪行 {series:02d}"
        if n == 52:
            title += " · 100%_特别篇 " + "MountainsAndOceans" * 6
        media = {"media_id": f"travel-{series}", "title": title}
        path = f"/downloads/纪录片/{title}/Season {season}"
        sub = store.current(store.add_sub(media, season, 1, [], path))
        release = {"id": 100 + n, "release_name": f"Travel.{series:02d}.S{season:02d}E01.2160p.WEB-DL"}
        job = store.reserve(sub, release, {1}, f"{n:040x}", "1")
        assert job
    # The secondary sort by ID must keep page boundaries stable for simultaneous jobs.
    store.write("UPDATE jobs SET updated=(SELECT MAX(updated) FROM jobs) WHERE id>3")


def check(browser, width, output):
    mobile = width <= 800
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, COLA_QB_ROOT="/downloads",
                                                        COLA_BROWSE_ROOT="", COLA_BROWSE_QB_ROOT=""):
        root = Path(tmp).resolve()
        os.environ["COLA_MEDIA_ROOT"] = str(root)
        app = fixture(root)
        # Start with 18 jobs so the last page has eight rows, as on an upgraded NAS.
        populate(app.store, range(1, 16))
        release = manual_pack(app)
        server = ColaServer(("127.0.0.1", 0), Handler)
        server.application = app
        threading.Thread(target=server.serve_forever, daemon=True).start()
        page = browser.new_page(viewport={"width": width, "height": 844 if mobile else 930},
                                is_mobile=mobile, has_touch=mobile, locale="zh-CN")
        page.set_default_timeout(8500)
        errors, queries = [], []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.on("response", lambda r: errors.append((r.status, r.url)) if r.status >= 400 else None)

        def observe(request):
            if request.method == "POST" and request.url.endswith("/api/dashboard"):
                queries.append(request.post_data_json)

        page.on("request", observe)
        loc = page.locator
        subs, jobs = loc("#subscriptions .sub"), loc("#history .record")
        details = loc("#details-dialog")

        def tap(selector):
            target = loc(selector)
            target.tap() if mobile else target.click()

        def verify_page(name, number, ids):
            rows, key = (jobs, "job") if name == "history" else (subs, "sub")
            expect(rows).to_have_count(len(ids))
            expect(rows.first).to_have_attribute(f"data-{key}-id", str(ids[0]))
            actual = rows.evaluate_all("(rows, key) => rows.map(el => Number(el.dataset[key]))", key + "Id")
            assert actual == list(ids), (name, number, actual, ids)
            pager = loc(f"#{name} + .list-pager")
            expect(pager.locator('[aria-current="page"]')).to_have_text(str(number))
            expect(pager.locator(".page-total")).to_have_text(f"{number} / {2 if name == 'history' else 6}")

        def select_page(name, number, ids):
            # The narrow layout shows a count between two arrows instead of numeric buttons.
            numeric = f'#{name} + .list-pager wa-button[aria-label="第 {number} 页"]'
            arrow = f"#{name}-{'next' if number == 2 else 'prev'}"
            start = len(queries)
            tap(arrow if mobile and not loc(numeric).is_visible() else numeric)
            verify_page(name, number, ids)
            assert any(q[name] == {"page": number, "page_size": 10, "query": ""}
                       for q in queries[start:]), queries[start:]

        def search(name, value):
            field = loc(f"#{name}-query input")
            field.fill(value)
            field.press("Enter")

        def close_details():
            tap("#details-close")
            expect(loc("#details-dialog dialog[open]")).to_have_count(0)

        def layout(label):
            if output:
                page.mouse.move(0, 0)
                page.wait_for_timeout(350)
                page.screenshot(path=output / f"{width}-{label}.png", animations="disabled",
                                full_page=not label.endswith("-detail"))
            overflow = page.evaluate("""() => {
                const dialog = document.querySelector('#details-dialog').shadowRoot;
                const elements = [document.documentElement,
                    ...document.querySelectorAll('.panel,.sub,.record,#details-dialog,.sub-actions,.cleanup-actions'),
                    ...dialog.querySelectorAll('dialog,[part=body],[part=footer]')];
                return elements.filter(el=>el.clientWidth && el.scrollWidth>el.clientWidth+1)
                    .map(el=>el.id||el.className||el.tagName);
            }""")
            assert not overflow, (label, overflow)
            if mobile:
                controls = loc('[data-sub-action=details]:visible,[data-job-action=details]:visible,'
                               '#details-close:visible,#subscriptions-next:visible,#history-next:visible')
                short = controls.evaluate_all("els => els.filter(el=>el.offsetHeight<44).map(el=>el.id||el.innerText)")
                assert not short, (label, short)

        try:
            page.goto(f"http://127.0.0.1:{server.server_port}", wait_until="networkidle")
            loc("#password input").fill("only-for-tests")
            tap("#login-form wa-button")
            expect(subs).to_have_count(10)
            # Reuse the session without touching either search field. A fresh login calls
            # reset() and masks the null value Web Awesome gives an untouched search box.
            page.reload(wait_until="networkidle")
            navigate(page, "downloads", mobile)
            expect(loc("#history-count")).to_have_text("18")
            verify_page("history", 1, range(18, 8, -1))
            select_page("history", 2, range(8, 0, -1))
            expect(loc("#history-next")).to_have_js_property("disabled", True)
            with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/api/dashboard")) as poll:
                pass  # Wait for the next automatic refresh without interacting with the page.
            assert poll.value.request.post_data_json["history"]["page"] == 2
            assert [job["id"] for job in poll.value.json()["history"]] == list(range(8, 0, -1))
            verify_page("history", 2, range(8, 0, -1))
            layout("downloads-second-page")
            select_page("history", 1, range(18, 8, -1))
            expect(loc("#history-prev")).to_have_js_property("disabled", True)

            # Keep the three original completed episodes and their owner beyond the first 50 rows.
            populate(app.store, range(16, 53))
            # Page two warmed the three individual qB statuses. Start the manual
            # pack scenario with a cold cache so it still tests the initial check.
            with app.tracker.download_lock:
                app.tracker.download_cache.clear()
            page.reload(wait_until="networkidle")
            select_page("subscriptions", 2, range(43, 33, -1))
            select_page("subscriptions", 1, range(53, 43, -1))
            layout("subscriptions")
            search("subscriptions", "%_")
            expect(subs).to_have_count(1)
            tap("#subscriptions [data-sub-action=details]")
            expect(details.locator("dialog[open]")).to_be_visible()
            expect(details).to_contain_text(app.store.current(53)["save_path"])
            layout("subscription-detail")
            close_details()
            search("subscriptions", "时光代理人")
            expect(subs.first).to_have_attribute("data-sub-id", "1")
            expect(subs.first).to_contain_text("正在核对下载集数")
            tap("#subscriptions [data-sub-action=details]")
            expect(details.locator("dialog[open]")).to_be_visible()
            expect(details).to_contain_text("正在核对下载集数")
            edit = details.locator("[data-sub-action=manage]").element_handle()
            release.set()
            expect(details).to_contain_text("已下载 4 集 · 第 1–4 集", timeout=10000)
            expect(details).not_to_contain_text("已提交 3 集")
            assert edit.evaluate("button => button.isConnected"), "Polling replaced the active dialog controls"
            layout("manual-pack-detail")
            close_details()
            expect(subs.first).to_contain_text("已下载 4 集")
            expect(subs.first).not_to_contain_text("已提交 3 集")
            layout("manual-pack")
            search("subscriptions", "没有这样的订阅")
            expect(subs).to_have_count(0)
            layout("no-subscriptions")
            tap("#subscriptions-clear")
            expect(loc("#subscriptions-query input")).to_have_value("")
            expect(subs).to_have_count(10)
            # Series 10-19 each have two seasons, spanning two pages.
            search("subscriptions", "云海纪行 1")
            expect(subs.first).to_have_attribute("data-sub-id", "39")
            tap("#subscriptions-next")
            expect(subs.first).to_have_attribute("data-sub-id", "29")

            navigate(page, "downloads", mobile)
            expect(jobs).to_have_count(10)
            expect(jobs.first).to_have_attribute("data-job-id", "55")
            expect(jobs.first.locator(".record-meta")).to_contain_text("第 2 季 · 第 1 集")
            layout("downloads")
            for n in range(2, 7):
                tap("#history-next")
                expect(jobs.first).to_have_attribute("data-job-id", str(55 - (n - 1) * 10))
            expect(jobs).to_have_count(5)
            expect(loc('#history [data-job-id="1"]')).to_be_visible()
            layout("last-downloads")
            tap("#history-prev")
            expect(jobs.first).to_have_attribute("data-job-id", "15")
            search("history", "时光代理人")
            expect(jobs).to_have_count(3)
            # Its subscription is off-page and excluded by the independent subscription search.
            tap('#history [data-job-id="1"] [data-job-action=details]')
            expect(details.locator("dialog[open]")).to_be_visible()
            expect(details).to_contain_text("Link.Click.S01E01.1080p.WEB-DL")
            expect(details).to_contain_text("/downloads/时光代理人")
            layout("download-detail")
            tap("#details-dialog [data-cleanup-action=delete]")
            expect(loc("#confirm-message")).to_contain_text("/downloads/时光代理人/时光代理人 - S01E01.mkv")
            tap("#confirm-cancel")
            expect(loc("#confirm-dialog dialog[open]")).to_have_count(0)
            expect(details.locator("dialog[open]")).to_be_visible()
            close_details()
            assert (root / "时光代理人" / "时光代理人 - S01E01.mkv").is_file()

            navigate(page, "home", mobile)
            expect(loc("#subscriptions-query input")).to_have_value("云海纪行 1")
            expect(subs.first).to_have_attribute("data-sub-id", "29")
            tap("#subscriptions-prev")
            expect(subs.first).to_have_attribute("data-sub-id", "39")
            navigate(page, "downloads", mobile)
            expect(loc("#history-query input")).to_have_value("时光代理人")
            expect(jobs).to_have_count(3)
            search("history", "link.click.s01e02")
            expect(jobs).to_have_count(1)
            expect(jobs.first).to_have_attribute("data-job-id", "2")
            search("history", "没有这样的文件")
            expect(jobs).to_have_count(0)
            tap("#history-clear")
            expect(loc("#history-query input")).to_have_value("")
            expect(jobs).to_have_count(10)
            expect(jobs.first).to_have_attribute("data-job-id", "55")
            assert any(q["history"]["page"] == 6 and q["history"].get("page_size", q.get("page_size", 10)) == 10
                       for q in queries)
            assert any(q["subscriptions"]["page"] == 2 and q["history"]["query"] == "时光代理人"
                       for q in queries)
            tap("#downloads .list-pager wa-select [part=combobox]")
            tap('#downloads .list-pager wa-option[value="20"]')
            expect(jobs).to_have_count(20)
            tap("#history-next")
            expect(jobs.first).to_have_attribute("data-job-id", "35")
            assert any(q["history"]["page"] == 2 and q["history"].get("page_size", q.get("page_size")) == 20
                       for q in queries)
            # A page-size change must work as the first action on a restored list too.
            page.reload(wait_until="networkidle")
            tap("#subscriptions + .list-pager wa-select [part=combobox]")
            tap('#subscriptions + .list-pager wa-option[value="50"]')
            expect(subs).to_have_count(50)
            tap("#subscriptions-next")
            expect(subs).to_have_count(3)
            expect(subs.first).to_have_attribute("data-sub-id", "3")
            expect(loc("#subscriptions-next")).to_have_js_property("disabled", True)
            navigate(page, "downloads", mobile)
            expect(jobs).to_have_count(10)
            assert any(q["subscriptions"] == {"page": 2, "page_size": 50, "query": ""}
                       and q["history"]["page_size"] == 10 for q in queries)
            assert not errors, errors
            print(width, "paged lists PASS", flush=True)
        except Exception:
            if output:
                page.screenshot(path=output / f"{width}-pages-failure.png", animations="disabled")
            raise
        finally:
            release.set()
            page.context.close()
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    out = Path(sys.argv[1]) if sys.argv[1:] else None
    if out:
        out.mkdir(exist_ok=True, parents=True)
    with sync_playwright() as playwright:
        chrome = playwright.chromium.launch(channel="chrome", headless=True)
        try:
            for w in map(int, sys.argv[2:] or [1440, 390, 320]):
                check(chrome, w, out)
        finally:
            chrome.close()
