"""Movie browsing only uses listMedia. No real settings or downloader are needed."""
import json
import unittest
from unittest.mock import patch

from app.clients import Cola, Problem
from app.movies import MovieCatalog, PAGE_SIZE, RESOLUTION_PAGES


WORK = dict(media_id="rc201", category="movie", title="合成海岸", original_title="Synthetic Coast",
            year=2026, douban_id="123456", imdb_id="tt0293801", synopsis="示例简介",
            directors=[{"name_zh": "导演甲", "name": "A"}, {"name": "B"}], genres=["剧情", "悬疑"],
            poster_url="https://images.example.invalid/poster.jpg?sig=private")


def group(number, media=WORK, **changes):
    release = dict(id=number, media_id=media["media_id"], release_name="Demo.Coast.1080p",
                   revision=2, status="approved", publication_stage="published", download_allowed=True,
                   resolution="1080p", source="WEB-DL", hdr="HDR10", video_codec="HEVC", subtitles=["zh"],
                   size_bytes="9007199254740993", seeders=3, published_at="2026-09-18T00:00:00Z",
                   info_hash="private", publisher={"cookie": "private"})
    release.update(changes)
    return dict(media=media, versions=[release], visible_count=7, matched_count=2)


class Site:
    def __init__(self):
        self.pages = {1: [group(1)]}
        self.requests = []

    def page(self, params, number, size):
        self.requests.append((params, number, size))
        return dict(items=self.pages[number], page=number, total_pages=max(self.pages))


class MovieCatalogTests(unittest.TestCase):
    def setUp(self):
        self.catalog, self.site = MovieCatalog(), Site()

    def search(self, **options):
        return self.catalog.search(self.site, {"query": "海岸", **options})

    def versions(self, **options):
        return self.catalog.versions(self.site, {"media_id": "rc201", **options})

    def test_search_whitelist_and_matching_movie_group_not_first_release(self):
        self.site.pages[2] = [None, {"media": None}, group(2, dict(WORK, category="tv")),
                              group(3, dict(WORK, year=2020)), group(4)]
        result = self.search(query=" 海岸 ", year="2026", page=2, resolution="1080p", subtitle="zh", seeded=True)
        self.assertEqual(self.site.requests, [(dict(view="media", q="海岸", year=2026, category="movie",
                                                   resolution="1080p", subtitle="zh", seeded="true"), 2, PAGE_SIZE)])
        self.assertEqual((result["page"], result["pages"]), (2, 2))
        movie, = result["items"]
        self.assertEqual((movie["directors"], movie["genres"], movie["summary"]), ("导演甲、B", "剧情、悬疑", "示例简介"))
        self.assertEqual((movie["visible_count"], movie["matched_count"]), (7, 2))
        self.assertEqual(movie["poster_url"], "/api/movies/poster?media_id=rc201")
        self.assertEqual(self.catalog.poster_url("rc201"), WORK["poster_url"])
        self.assertEqual(self.catalog.poster_url("missing"), "")
        self.assertNotIn("private", json.dumps(result))
        self.assertNotIn("versions", movie)
        with self.assertRaises(Problem):
            self.catalog.selection("rc201", 4)

    def test_external_id_filters_and_empty_works_are_preserved(self):
        for mode, query, key in [("douban", "https://movie.douban.com/subject/123456/?from=demo", "douban_id"),
                                 ("imdb", "https://www.imdb.com/title/tt0293801/", "imdb_id"),
                                 ("douban", "123456", "douban_id"), ("imdb", "TT0293801", "imdb_id")]:
            self.site.pages[1] = [group(1, {**WORK, key: None}),
                                  dict(media=WORK, visible_count=0, matched_count=0, versions=[])]
            movie, = self.search(query=query, mode=mode)["items"]
            self.assertEqual(movie["matched_count"], 0)
            self.assertEqual(self.site.requests[-1][0], {"category": "movie", "view": "media", key: WORK[key]})

    def test_site_pagination_and_exact_identity_even_with_shared_ids(self):
        self.search()
        self.site.pages[1] = [group(1, dict(WORK, media_id="rc999"))]
        self.site.pages[2] = [group(2, media_id="rc999"), group(3, dict(WORK, category="anime")),
                              group(4, publication_stage="draft"), group(5, status="withdrawn"),
                              group(6, release_scope={"season": "1"}), group(7), group(7)]
        self.assertIn("下一页", self.versions()["message"])
        for sort in ("seeders", "size", "latest"):
            result = self.versions(sort=sort, page=2)
            item, = result["items"]
            self.assertEqual((item["id"], item["revision"], item["size_bytes"]), (7, 2, "9007199254740993"))
            self.assertNotIn("private", json.dumps(item))
            params, page, size = self.site.requests[-1]
            self.assertEqual((params["view"], params["sort"], params["direction"], page, size),
                             ("torrents", sort, "desc", 2, PAGE_SIZE))
            self.assertEqual(params["douban_id"], "123456")
            self.assertNotIn("media_id", params)
            self.assertNotIn("q", params)
        self.assertEqual(len(self.site.requests), 5)
        for number in [1, 2, 3, 4, 5, 6, 8, True, "7"]:
            with self.assertRaises(Problem):
                self.catalog.selection("rc201", number)

    def test_fallback_identifiers_only_from_catalog_and_strict_filters(self):
        for ids in [dict(douban_id=None), dict(douban_id=None, imdb_id=None)]:
            work = dict(WORK, **ids)
            self.site.pages[1] = [group(1, work)]
            self.search()
            self.site.pages[1] = [group(1, work, seeders=None), group(2, work, seeders=0),
                                  group(3, work, resolution="720p"), group(4, work, subtitles=None),
                                  group(5, work), group(6, dict(work, media_id="other"))]
            result = self.versions(seeded=True, resolution="1080p", subtitle="zh", douban_id="spoof", q="伪造")
            self.assertEqual([item["id"] for item in result["items"]], [5])
            params = self.site.requests[-1][0]
            self.assertNotIn("douban_id", params)
            if work["imdb_id"]:
                self.assertEqual(params["imdb_id"], "tt0293801")
            else:
                self.assertEqual((params["q"], params["year"]), ("合成海岸", 2026))

    def test_real_client_version_limit_does_not_hide_siblings(self):
        site = Cola("offline")
        with patch.object(site, "call", side_effect=[
                {"items": [group(3)], "page": 1, "total_pages": 1},
                {"items": [group(3), group(4)], "page": 1, "total_pages": 1}]) as api:
            self.catalog.search(site, {"query": "海岸"})
            result = self.catalog.versions(site, {"media_id": "rc201"})
            self.assertEqual([v["id"] for v in result["items"]], [3, 4])
            self.assertEqual([(call.args[1]["view"], call.args[1]["version_limit"]) for call in api.call_args_list],
                             [("media", 1), ("torrents", 1)])

    def test_resolution_sort_across_pages_and_only_showing_selected_page_is_authorized(self):
        self.search()
        self.site.pages = {1: [group(n, size_bytes="1") for n in range(1, PAGE_SIZE + 1)],
                           2: [group(44, resolution="2160p"), group(45, resolution="1080i"),
                               group(46, resolution=None)]}
        first = self.versions(sort="resolution")
        self.assertEqual(first["pages"], 2)
        self.assertEqual([item["id"] for item in first["items"][:2]], [44, 45])
        with self.assertRaises(Problem):
            self.catalog.selection("rc201", 46)
        second = self.versions(sort="resolution", page=2)
        self.assertEqual([v["id"] for v in second["items"]], [PAGE_SIZE - 1, PAGE_SIZE, 46])
        self.assertEqual(self.catalog.selection("rc201", 46)[1]["id"], 46)

    def test_huge_resolution_result_stays_pageable_and_explains_bound(self):
        self.search()
        last = RESOLUTION_PAGES + 10
        self.site.pages[last] = [group(91), group(92, resolution="2160p")]
        result = self.versions(sort="resolution", page=last)
        self.assertIn("每页", result["message"])
        self.assertEqual((result["page"], result["pages"]), (last, last))
        self.assertEqual([v["id"] for v in result["items"]], [92, 91])
        self.assertEqual([page for _, page, _ in self.site.requests], [1, last])

    def test_cache_copies_permissions_and_expiry(self):
        movie, = self.search()["items"]
        movie["title"] = "spoof"
        self.site.pages[1] = [group(1, seeders=None), group(2, download_allowed=False,
                            download_denied_reason="https://example.invalid/token?private"), group(3, revision=None)]
        result = self.versions()
        self.assertNotIn("private", json.dumps(result))
        self.assertIsNone(result["items"][0]["seeders"])
        result["items"][0]["subtitles"].clear()
        result["items"][1]["download_allowed"] = True
        selected, release = self.catalog.selection("rc201", 1)
        self.assertEqual((selected["title"], release["subtitles"]), ("合成海岸", ["zh"]))
        for rid in (2, 3):
            with self.assertRaises(Problem):
                self.catalog.selection("rc201", rid)
        with patch("app.movies.RESULT_TTL", 0):
            self.assertEqual(self.catalog.poster_url("rc201"), "")
            with self.assertRaises(Problem):
                self.catalog.selection("rc201", 1)

    def test_bounded_cache_and_credential_change(self):
        self.search()
        self.site.pages[1] = [group(1), group(2)]
        with patch("app.movies.VERSION_LIMIT", 1):
            self.versions()
        with self.assertRaises(Problem):
            self.catalog.selection("rc201", 1)
        self.catalog.clear()
        self.assertEqual(self.catalog.poster_url("rc201"), "")
        with self.assertRaises(Problem):
            self.catalog.selection("rc201", 2)
        with patch.object(self.site, "page", side_effect=lambda *a, **kw: self.catalog.clear() or
                          dict(items=[group(1)], total_pages=1)):
            with self.assertRaises(Problem):
                self.search()

    def test_invalid_parameters_do_not_spend_site_budget(self):
        for data in (dict(query=" "), dict(mode="douban", query="not-id"), dict(mode="imdb", query="12345"),
                     dict(page=0), dict(page=True), dict(year="202"), dict(resolution="8k"), dict(subtitle="en"),
                     dict(seeded="true"), dict(query="a\n"), dict(query=["title"])):
            with self.subTest(data=data), self.assertRaises(Problem):
                self.search(**data)
        for data in (dict(sort="popularity"), dict(media_id=[]), dict(media_id="unknown")):
            with self.subTest(data=data), self.assertRaises(Problem):
                self.versions(**data)
        self.assertFalse(self.site.requests)
