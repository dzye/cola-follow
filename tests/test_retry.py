import io
import json
import socket
import sqlite3
import ssl
import tempfile
import unittest
from contextlib import closing
from unittest.mock import patch
from urllib import error

from app.clients import Cola, Problem, QB
from app.state import SCHEMA, Store


class RetryTests(unittest.TestCase):
    def setUp(self):
        self.site = Cola("test-api-key")

    @patch("app.clients.time.sleep")
    @patch("app.clients.budget.take")
    def test_search_retries_transient_network_failure_and_counts_requests(self, take, sleep):
        response = {"items": [], "page": 1, "total_pages": 0}
        effects = [error.URLError(TimeoutError("TLS handshake timed out")),
                   error.URLError(ConnectionResetError("connection reset")),
                   io.BytesIO(json.dumps(response).encode())]
        with patch.object(self.site.opener, "open", side_effect=effects) as opened:
            self.assertEqual(self.site.page({"view": "media", "q": "test"}, 1), response)
        self.assertEqual(opened.call_count, 3)
        self.assertEqual(take.call_count, 3)
        self.assertEqual(sleep.call_count, 2)
        self.assertTrue(all(call.args[0].get_method() == "GET" for call in opened.call_args_list))

    @patch("app.clients.time.sleep")
    @patch("app.clients.budget.take")
    def test_torrent_download_retries_get_without_reissuing_link_or_leaking_key(self, _take, _sleep):
        signed = "https://www.colapt.com/downloads/signed-token?sig=secret"
        calls = []
        def respond(req, timeout):
            calls.append((req.get_method(), dict(req.header_items())))
            if req.get_method() == "POST":
                return io.BytesIO(json.dumps({"download_url": signed}).encode())
            if len(calls) == 2:
                raise error.URLError(TimeoutError("temporary handshake failure"))
            return io.BytesIO(b"d1:x1:ye")

        with patch.object(self.site.opener, "open", side_effect=respond):
            self.assertEqual(self.site.torrent(1), b"d1:x1:ye")
        self.assertEqual([item[0] for item in calls], ["POST", "GET", "GET"])
        self.assertIn("X-api-key", calls[0][1])
        self.assertTrue(all("X-api-key" not in headers for _, headers in calls[1:]))

    @patch("app.clients.time.sleep")
    @patch("app.clients.budget.take")
    def test_post_is_not_retried_and_error_does_not_expose_secret(self, _take, sleep):
        with patch.object(self.site.opener, "open", side_effect=error.URLError(
                TimeoutError("sensitive signed-url and test-api-key"))) as opened:
            with self.assertRaises(Problem) as raised:
                self.site.call("/torrents/1/download-links", method="POST")
        self.assertEqual(opened.call_count, 1)
        sleep.assert_not_called()
        self.assertEqual(raised.exception.code, "colapt_network")
        self.assertNotIn("signed-url", str(raised.exception))
        self.assertNotIn("test-api-key", str(raised.exception))

    @patch("app.clients.time.sleep")
    def test_qb_submit_is_not_retried_after_timeout(self, sleep):
        qb = QB({"qb_url": "http://127.0.0.1:8080", "qb_user": "", "qb_pass": ""})
        qb.logged_in = True
        with patch.object(qb.opener, "open", side_effect=error.URLError(TimeoutError("timed out"))) as opened:
            with self.assertRaises(Problem):
                qb.add(b"torrent data", "/downloads")
        self.assertEqual(opened.call_count, 1)
        sleep.assert_not_called()

    @patch("app.clients.time.sleep")
    @patch("app.clients.budget.take")
    def test_certificate_and_permanent_dns_errors_are_not_retried(self, _take, sleep):
        issues = (ssl.SSLCertVerificationError(1, "certificate invalid"),
                  socket.gaierror(socket.EAI_NONAME, "name not found"))
        for issue in issues:
            with self.subTest(issue=type(issue).__name__):
                with patch.object(self.site.opener, "open", side_effect=error.URLError(issue)) as opened:
                    with self.assertRaises(Problem) as raised:
                        self.site.page({"view": "media"}, 1)
                self.assertEqual(opened.call_count, 1)
                self.assertEqual(raised.exception.code, "network")
        sleep.assert_not_called()

    def test_existing_subscription_and_pending_job_survive_database_upgrade(self):
        with tempfile.TemporaryDirectory() as directory:
            database = f"{directory}/cola.sqlite3"
            old_schema = SCHEMA.replace("    retry_count INTEGER NOT NULL DEFAULT 0,\n", "")
            with closing(sqlite3.connect(database)) as db:
                db.executescript(old_schema)
                db.execute("""INSERT INTO subscriptions
                    (id,media_id,title,media_json,season,start_ep,resolution,save_path,created)
                    VALUES(1,'series','Example','{}',2,1,'1080p','/downloads/Example',1)""")
                db.execute("""INSERT INTO jobs
                    (media_id,season,torrent_id,title,release_name,label,hash,save_path,created,updated)
                    VALUES('series',2,10,'Example','release','2','hash','/downloads/Example',1,1)""")
                db.commit()
            store = Store(directory)
            self.assertEqual(store.current(1)["title"], "Example")
            self.assertEqual(store.current(1)["retry_count"], 0)
            self.assertEqual(store.dashboard()["history"][0]["state"], "pending")


if __name__ == "__main__":
    unittest.main()
