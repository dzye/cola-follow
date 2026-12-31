import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import test_handover

from cola2.api import build
from cola2.fence import Fence
from cola2.snapshot import run


class Release(unittest.IsolatedAsyncioTestCase):
    async def test_missing_gate(self):
        with (
            TemporaryDirectory() as d,
            patch.dict(os.environ, COLA2_PROFILE="production", COLA2_WRITER_DIR=""),
        ):
            path = Path(d) / "empty"
            app = build(path)
            async with app.router.lifespan_context(app):
                self.assertEqual(app.state.store.reason, "WRITER_FENCED")
                self.assertFalse(path.exists())

    def set_volume(self):
        cut = test_handover.Cutover("test_atomic")
        cut.addCleanup = self.addCleanup
        cut.setUp()
        with Fence(cut.gate) as lock:
            cut.activate(lock)
        self.data = cut.f.target
        self.gate = cut.gate
        self.root = cut.f.root
        self.cfg = self.root / "connectors.json"
        self.cfg.write_text(
            json.dumps(
                {
                    "downloader": dict(
                        allow_add=True,
                        qb_url="http://127.0.0.1:1",
                        qb_user="",
                        qb_pass="",
                        instance="fake",
                        directory="/downloads",
                    )
                }
            )
        )
        self.cfg.chmod(0o600)
        self.backup = self.root / "backup"

    def save(self):
        run("backup", self.data, self.backup, self.gate, self.cfg)

    def test_offline_restore(self):
        self.set_volume()
        with Fence(self.gate), self.assertRaises(BlockingIOError):
            self.save()
        with Fence(self.data), self.assertRaises(BlockingIOError):
            self.save()
        self.save()
        target = self.root / "restore"
        run("restore", self.backup, target)
        self.assertEqual(
            (target / "data/connections.key").read_bytes(),
            (self.data / "connections.key").read_bytes(),
        )
        with self.assertRaises(ValueError):
            run("restore", self.backup, target)
        (self.backup / "connectors.json").write_text("{}")
        with self.assertRaises(ValueError):
            run("restore", self.backup, self.root / "bad")
        self.assertFalse((self.root / "bad").exists())

    def test_bad_key(self):
        self.set_volume()
        (self.data / "connections.key").write_bytes(b"bad")
        with self.assertRaises(ValueError):
            self.save()
        self.assertFalse(self.backup.exists())

    async def test_wrong_mapping(self):
        self.set_volume()
        with patch.dict(
            os.environ,
            COLA2_PROFILE="production",
            COLA2_WRITER_DIR=str(self.gate),
            COLA2_CONNECTORS_FILE=str(self.cfg),
            COLA2_BROWSE_ROOT=str(self.root),
            COLA2_BROWSE_QB_ROOT="/wrong",
        ):
            app = build(self.data)
            async with app.router.lifespan_context(app):
                self.assertEqual(app.state.store.reason, "PRODUCTION_CONFIG")
                self.assertFalse((self.data / "sandbox.sqlite3").exists())
