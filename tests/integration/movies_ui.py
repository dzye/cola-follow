"""Movies through the real Cola HTTP API with a local test site and offline downloader.
Run with PYTHONPATH=. python tests/integration/movies_ui.py [output-folder] [widths...].
"""
import os
import sys
import tempfile
import threading
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

from app.server import Application, ColaServer, Handler
from app.clients import Problem
from app.source_clients import Candidate
from app.source_audit import protection, read_manifest
from app.source_config import save_private
from app.state import Store
from cleanup_qb import make_torrent
from cleanup_ui import Downloads


MOVIE = dict(category="movie", title="海岸/微光", original_title="Dawn at Sea", year=2025,
             media_id="m1", douban_id="12345", imdb_id="tt56789", poster_url="https://poster.invalid/sea.jpg",
             synopsis="渔村的灯塔即将熄灭，离乡多年的摄影师重返海边，陪父亲度过最后一个值守的清晨。",
             directors=[{"name": "夏青"}], genres=["剧情", "冒险"])
LONG = dict(MOVIE, title="在海岸线的尽头等待下一次日出：沿着北太平洋的岛屿寻找失落的灯塔" * 3 + "<img>",
            media_id="m2", douban_id="67890", imdb_id="tt67890", synopsis=MOVIE["synopsis"] * 4,
            poster_url="https://poster.invalid/missing.jpg", original_title="UnbrokenTitle" * 10)


def poster(url):
    if url == MOVIE["poster_url"]:
        return (b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 120 180">'
                b'<rect width="120" height="180" fill="#ffcf9a"/><circle cx="78" cy="85" r="19" fill="#fff3e7"/>'
                b'<path d="M0 93H120V180H0Z" fill="#52949a"/><path d="M0 76Q28 77 55 114L0 137Z" fill="#1d505a"/>'
                b'<path d="M120 105Q73 127 48 137L0 160V180H120Z" fill="#173540"/></svg>', "image/svg+xml")


class Site:
    def __init__(self):
        self.queries = []
        self.payloads = {i: make_torrent(f"sea-{i}.mkv", bytes([i]) * 1024) for i in (10, 11, 12)}

    def detail(self, tid):
        return dict(id=tid, revision=4, media_id="m1", release_name="Dawn.at.Sea.2025.1080p.WEB-DL.H265-G" +
                    str(tid) + (".ExtraLongReleaseName" * 10 if tid == 12 else ""),
                    publication_stage="published", published_at="2025-01-01T00:00:00Z", status="approved",
                    resolution="1080p", video_codec="HEVC", source="WEB-DL", subtitles=["zh", "en"], seeders=9,
                    size_bytes=str(3 * 1024 ** 3), release_scope=None, hdr="HDR10", download_allowed=tid != 10,
                    download_denied_reason="当前不能下载", info_hash=self.payloads[tid][1])

    def page(self, params, page, size):
        self.queries.append((params, page))
        if params.get("q") == "空结果" or params.get("douban_id") == LONG["douban_id"]:
            return dict(items=[], total_pages=1)
        if params["view"] == "media":
            return dict(items=[dict(media=MOVIE, visible_count=5, matched_count=3),
                               dict(media=LONG, visible_count=0, matched_count=0)], total_pages=2)
        ids = [10, 11, 12] if page == 1 else [12]
        return dict(items=[dict(media=MOVIE, versions=[self.detail(tid)]) for tid in ids], total_pages=2)

    def torrent(self, tid):
        return self.payloads[tid][0]


def check(browser, width, output):
    mobile = width <= 800
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, COLA_BROWSE_QB_ROOT="/media",
                                                          COLA_MEDIA_ROOT="", COLA_QB_ROOT=""), \
            patch("app.server.load_poster", poster), ColaServer(("127.0.0.1", 0), Handler) as server:
        root = Path(tmp).resolve()
        (root / "browse" / "影库").mkdir(parents=True)
        os.environ["COLA_BROWSE_ROOT"] = str(root / "browse")
        store = Store(root / "state")
        site, qb = Site(), Downloads(root)
        qb.fixture = ("sample.mkv", b"offline")
        qb.directory_entries = lambda path: ["other.mkv"] if path == "/occupied" else []
        store.save_config(dict(api_key="offline", qb_url=qb.base, qb_user=qb.user, save_path="/downloads"))
        store.add_directory("影库", "/media/影库")
        store.add_directory("电影", "/downloads/电影")
        app = server.application = Application(store, "only-for-tests", lambda _: site, lambda _: qb)
        app.sources.settings.baseline = root / "test-sites.json"
        threading.Thread(target=server.serve_forever, daemon=True).start()
        page = browser.new_page(viewport={"width": width, "height": 844 if mobile else 930},
                                is_mobile=mobile, has_touch=mobile, locale="zh-CN")
        page.set_default_timeout(8000)
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        loc = page.locator
        query = loc("#movie-query input")
        path = loc("#movie-path input")
        first = ".movie-result:first-child wa-button"
        choose = ".movie-version:nth-child(2) wa-button"

        def tap(selector):
            target = loc(selector)
            target.tap() if mobile else target.click()

        def select(selector, value):
            tap(selector)
            tap(f'{selector} wa-option[value="{value}"]')
            expect(loc(selector)).to_have_js_property("value", value)

        def navigate(view):
            if mobile:
                tap("#nav-toggle")
            tap("#nav-" + view)
            expect(loc("#" + view)).to_be_visible()

        def layout(label):
            if output:
                page.wait_for_timeout(260)
                page.screenshot(path=output / f"{width}-movie-{label}.png", animations="disabled")
            overflow = page.evaluate("""() => [document.documentElement, ...document.querySelectorAll(
                '#movies .panel, .movie-result, .movie-version, #movie-download-form, #movie-detail, #movie-release'
            )].filter(e => e.clientWidth && e.scrollWidth > e.clientWidth + 1).map(e => e.id || e.className)""")
            assert not overflow, (width, label, overflow)
            for target in loc(":is(#movies, #movie-dialog) :is(wa-checkbox, wa-button):visible").all():
                assert target.bounding_box()["height"] >= 44, (label, target.inner_text())

        try:
            page.goto(f"http://127.0.0.1:{server.server_port}", wait_until="networkidle")
            loc("#password input").fill("only-for-tests")
            tap("#login-form wa-button")
            expect(loc("#home")).to_be_visible()
            navigate("movies")
            tap("#movie-search")
            expect(query).to_be_focused()

            # All-site search uses only the local fixtures, including the independent group.
            kinds = dict(bao="tv", nova="anime", lemon="movie", dc="", luna="music", retro="anime", bp="private")
            save_private(app.sources.settings.baseline, {key:dict(credential="offline", feeds={}) for key in kinds})
            calls = []
            def catalog(key, token, term, kind, season, number):
                calls.append((key, term, number))
                if key == "nova" and calls.count((key, term, number)) == 1:
                    raise Problem("连接失败或超时")
                if key == "cola":
                    return [], False
                if key == "bp" and number == 1:
                    return [], True
                return [Candidate(str(80 + number), term + " S01E03 1080p", 0 if key=="dc" else 4,
                                  kind=kinds[key], size=1024)], False
            with patch.object(app.sources.catalogs, "search", catalog):
                expect(loc("#movie-mode")).to_have_js_property("value", "all")
                query.fill("PRED-375")
                tap("#movie-search")
                expect(loc("#movie-search-msg")).to_contain_text("已查询 8 站 · 5 条结果 · 1 站失败")
                assert sorted(key for key, _, _ in calls) == sorted([*kinds, "cola"])
                expect(loc("#movie-results")).to_contain_text("暂无可用做种")
                tap('.catalog-more:has-text("重试")')
                expect(loc("#movie-search-msg")).to_contain_text("6 条结果")
                tap('.catalog-more:visible:has-text("加载更多")')
                expect(loc("#movie-search-msg")).to_have_text("已查询 8 站 · 7 条结果")
                layout("all")
                tap('.catalog-group:has-text("BitPorn") .catalog-result wa-button')
                expect(loc("#src-selected")).to_contain_text("BitPorn · #82")
                expect(loc("#src-kind")).to_have_js_property("value", "private")
                expect(loc("#src-verify")).to_have_js_property("checked", False)
                tap("#src-run")
                expect(loc("#src-output")).to_contain_text("选中 1 个候选")
                assert calls[-1] == ("bp", "PRED-375", 2) and not qb.tasks
                audit = read_manifest(make_torrent("PRED-375.restored.mp4", b"offline")[0], 1)
                audit.update(protection=protection("bp"), matched=True, checked=1, hr=None)
                with patch("app.source_flow.Fresh.inspect", return_value=audit):
                    tap(".src-inspect")
                    expect(loc(".src-destination")).to_contain_text("/downloads/PRED-375")
                tap(".src-delivery-browse")
                tap('#folder-list wa-tree-item[data-path="影库"] > span')
                expect(loc("#folder-path")).to_have_text("/media/影库/PRED-375")
                tap("#folder-accept")
                expect(loc(".src-destination")).to_contain_text("/media/影库/PRED-375")
                loc(".src-delivery wa-input input").fill("/media/影库/PRED-375/")
                tap(".src-download-choice")
                expect(loc("#confirm-message")).to_contain_text("/media/影库/PRED-375")
                expect(loc("#confirm-message")).not_to_contain_text("/PRED-375/PRED-375")
                tap("#confirm-cancel")
                assert not qb.tasks
                tap("#src-selected wa-button")
                expect(loc("#src-order-panel")).to_be_visible()
                navigate("movies")
                select("#movie-mode", "title")

            # Finish an obsolete request last. Old results must not replace the new search.
            delayed = []
            page.route("**/api/movies/search", lambda route: delayed.append(route), times=1)
            query.fill("过时")
            with page.expect_request("**/api/movies/search"):
                tap("#movie-search")
            query.fill("空结果")
            tap("#movie-search")
            expect(loc("#movie-search-msg")).to_contain_text("没有匹配")
            with page.expect_response("**/api/movies/search"):
                delayed[0].fulfill(json=dict(items=[MOVIE], page=1, pages=1))
            expect(loc("#movie-results")).to_be_empty()

            select("#movie-mode", "douban")
            query.fill("https://movie.douban.com/subject/12345/")
            loc("#movie-year input").fill("2025")
            select("#movie-resolution", "1080p")
            tap("#movie-zh")
            tap("#movie-seeded")
            tap("#movie-search")
            expect(loc(".movie-result")).to_have_count(1)
            assert site.queries[-1][0] == {"category": "movie", "view": "media", "douban_id": "12345",
                                          "resolution": "1080p", "subtitle": "zh", "seeded": "true", "year": 2025}
            tap("#movie-pages wa-button:last-child")
            expect(loc("#movie-pages span")).to_have_text("2 / 2")
            tap(first)
            expect(loc(".movie-version")).to_have_count(3)
            assert site.queries[-1][0]["seeded"] == "true"
            expect(loc(".movie-version:first-child wa-button")).to_have_js_property("disabled", True)
            expect(loc(".movie-version:first-child")).to_contain_text("当前不能下载")
            expect(loc(".movie-version:first-child")).to_contain_text("3 GiB")
            select("#movie-sort", "size")
            expect(loc(".movie-version")).to_have_count(3)
            assert site.queries[-1][0]["sort"] == "size"
            tap("#movie-version-pages wa-button:last-child")
            expect(loc(".movie-version")).to_have_count(1)
            tap(".movie-version wa-button")
            expect(loc("#movie-notify")).to_have_js_property("disabled", True)
            tap("#movie-back")
            expect(loc("#movie-version-pages span")).to_have_text("2 / 2")
            page.keyboard.press("Escape")
            expect(loc("#movie-dialog")).to_be_hidden()
            select("#movie-mode", "imdb")
            query.fill("tt56789")
            tap("#movie-search")
            expect(loc(".movie-result")).to_have_count(1)
            assert site.queries[-1][0]["imdb_id"] == "tt56789"
            tap("#movie-clear")
            select("#movie-mode", "title")
            query.fill("海岸")
            tap("#movie-search")
            expect(loc(".movie-result")).to_have_count(2)
            page.wait_for_function("document.querySelector('.movie-result img')?.naturalWidth > 0")
            assert abs(loc("#movie-query").bounding_box()["y"] - loc("#movie-mode").bounding_box()["y"]) < 1
            layout("results")
            tap(".movie-result:last-child wa-button")
            expect(loc("#movie-version-msg")).to_contain_text("暂无资源")
            expect(loc("#movie-info img")).to_have_count(0)
            layout("empty")
            page.keyboard.press("Escape")
            expect(loc("#movie-dialog")).to_be_hidden()

            app.notifications.action("save", dict(enabled=True, events=["complete"], token="offline",
                                                  url="http://wxpush.invalid", hide_title=True))
            tap(first)
            expect(loc(".movie-version")).to_have_count(3)
            layout("versions")
            tap(choose)
            expect(path).to_have_value("/downloads/电影/海岸_微光 (2025)/1080p-11")
            expect(loc("#movie-notify")).to_have_js_property("checked", True)
            select("#movie-preset", "0")
            expect(path).to_have_value("/downloads/海岸_微光 (2025)/1080p-11")
            tap("#movie-browse")
            tap('#folder-list wa-tree-item[data-path="影库"] > span')
            tap("#folder-accept")
            expected = "/media/影库/海岸_微光 (2025)/1080p-11"
            expect(path).to_have_value(expected)
            expect(loc("#movie-preset")).to_have_js_property("value", "custom")
            layout("review")
            path.fill("/occupied")
            tap("#movie-submit")
            expect(loc("#movie-submit-msg")).to_contain_text("已有文件")
            assert not qb.tasks
            path.fill(expected)
            tap("#movie-submit")
            expect(loc("#downloads")).to_be_visible()
            expect(loc("#history")).to_contain_text(MOVIE["title"])
            assert store.rows("SELECT save_path,notify,state FROM manual_downloads") == [
                {"save_path": expected, "notify": 1, "state": "sent"}]
            assert not store.rows("SELECT * FROM subscriptions")
            layout("history")
            expect(loc("#history-manual")).to_have_attribute("aria-pressed", "true")
            tap("#history .record .details-button")
            expect(loc("#details-fields")).to_contain_text(expected)
            expect(loc("#details-fields")).to_contain_text("手动下载")
            expect(loc("#details-cleanup")).to_be_empty()
            tap("#details-close")
            tap("#history-subscription")
            expect(loc("#history .record")).to_have_count(0)
            tap("#history-all")
            expect(loc("#history .record")).to_have_count(1)

            navigate("movies")
            query.fill("Dawn at Sea")
            tap("#movie-search")
            tap(first)
            expect(loc(choose)).to_have_js_property("disabled", True)
            tap(".movie-version:last-child wa-button")
            expect(loc("#movie-warning")).to_contain_text("其他版本")
            tap("#movie-notify")
            tap("#movie-submit")
            expect(loc("#confirm-message")).to_contain_text("其他版本")
            tap("#confirm-cancel")
            expect(loc("#movie-submit")).to_have_js_property("disabled", False)
            assert len(qb.tasks) == 1
            tap("#movie-submit")
            tap("#confirm-accept")
            expect(loc("#history .record")).to_have_count(2)
            assert [r["notify"] for r in store.rows("SELECT notify FROM manual_downloads ORDER BY id")] == [1, 0]
            assert len(qb.tasks) == 2 and not errors, errors
            print(width, "movies PASS", flush=True)
        except Exception:
            if output:
                page.screenshot(path=output / f"{width}-movie-failure.png", animations="disabled")
            print(width, errors, flush=True)
            raise
        finally:
            page.context.close()
            server.shutdown()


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
