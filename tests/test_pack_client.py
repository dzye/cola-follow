import unittest
from unittest.mock import Mock
from urllib.parse import parse_qs

from app.clients import Problem, QB


class FilePriorityTests(unittest.TestCase):
    def setUp(self):
        self.qb = QB({"qb_url": "http://127.0.0.1:8080", "qb_user": "", "qb_pass": ""})
        self.qb.login = Mock()
        self.qb.call = Mock(return_value=b"")
        self.key = "a" * 40

    def test_batch_uses_qb_indices_not_list_offsets(self):
        self.qb.set_file_priority(self.key, [7, 0, 4], 0)
        self.qb.login.assert_called_once_with()
        self.qb.call.assert_called_once()
        path, body, encoding = self.qb.call.call_args.args
        self.assertEqual(path, "torrents/filePrio")
        self.assertEqual(encoding, "application/x-www-form-urlencoded")
        self.assertEqual(parse_qs(body.decode()), {"hash": [self.key], "id": ["0|4|7"], "priority": ["0"]})

    def test_invalid_requests_do_not_touch_downloader(self):
        for key in (None, "", "all", "a" * 39, self.key + "|" + self.key):
            with self.subTest(key=key), self.assertRaises(Problem):
                self.qb.set_file_priority(key, [0], 1)
        for indices in (None, 0, "", "0|1", [], [-1], [2**31], [0, 0], [False], [0, "1"], [1.0]):
            with self.subTest(indices=indices), self.assertRaises(Problem):
                self.qb.set_file_priority(self.key, indices, 0)
        for priority in (True, None, "0", 0.0, -1, 2, 5, 8):
            with self.subTest(priority=priority), self.assertRaises(Problem):
                self.qb.set_file_priority(self.key, [1], priority)
        self.qb.login.assert_not_called()
        self.qb.call.assert_not_called()

    def test_qb_rejection_is_not_retried(self):
        self.qb.call.return_value = b"Fails."
        with self.assertRaises(Problem):
            self.qb.set_file_priority(self.key, (2,), 1)
        self.qb.call.assert_called_once()
