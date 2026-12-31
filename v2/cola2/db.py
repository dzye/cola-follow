"""Local-only storage. No discovery of legacy volumes or DATA_DIR."""

import fcntl
import os
import secrets
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_ID = 0x434F4C32
MIGRATIONS = sorted(Path(__file__).with_name("migrations").glob("*.sql"))


class Unavailable(Exception):
    pass


class Database:
    def __init__(self, root: Path):
        self.root = root
        self.file = root / "cola2.sqlite3"
        self.setup = root / "setup-code"
        self.lock = None
        self.reason = "STARTING"

    @contextmanager
    def transaction(self, write=False):
        with closing(
            sqlite3.connect(
                self.file.as_uri() + "?mode=rw",
                uri=True,
                timeout=5,
                isolation_level=None,
            )
        ) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            if not write:
                db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()

    def start(self):
        if self.root.is_symlink():
            raise Unavailable("INVALID_VOLUME")
        self.root.mkdir(exist_ok=True, mode=0o700)
        # Fail closed before opening a database, including SQLite sidecars.
        allowed = {
            "writer.lock",
            "connections.key",
            "setup-code",
            "cola2.sqlite3",
            "cola2.sqlite3-wal",
            "cola2.sqlite3-shm",
            "cola2.sqlite3-journal",
            "sandbox.sqlite3",
            "sandbox.sqlite3-journal",
        }
        for item in self.root.iterdir():
            if item.name == "media" and not item.is_symlink() and item.is_dir():
                continue
            if (
                item.name not in allowed
                or item.is_symlink()
                or not item.is_file()
                or item.stat().st_nlink != 1
            ):
                raise Unavailable("INVALID_VOLUME")
        self.lock = open(self.root / "writer.lock", "a")
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as err:
            raise Unavailable("WRITER_BUSY") from err
        if sqlite3.sqlite_version_info < (3, 51, 3):
            raise Unavailable("SQLITE_VERSION")
        if self.file.exists() and self.file.stat().st_size:
            with self.file.open("rb") as f:
                header = f.read(72)
            if len(header) != 72 or int.from_bytes(header[68:72], "big") != APP_ID:
                raise Unavailable("UNKNOWN_DATABASE")
        with closing(sqlite3.connect(self.file, isolation_level=None)) as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if not 0 <= version <= len(MIGRATIONS):
                raise Unavailable("SCHEMA_VERSION")
            db.execute("PRAGMA foreign_keys=ON")
            for i, path in enumerate(MIGRATIONS, 1):
                if i > version:
                    db.executescript(
                        "BEGIN IMMEDIATE;\n"
                        + path.read_text()
                        + f"\nPRAGMA application_id={APP_ID}; PRAGMA user_version={i}; COMMIT;"
                    )
            if (
                db.execute("PRAGMA quick_check").fetchone()[0] != "ok"
                or db.execute("PRAGMA foreign_key_check").fetchone()
            ):
                raise Unavailable("INTEGRITY")
            if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                raise Unavailable("WAL_REQUIRED")
            if db.execute("SELECT 1 FROM users LIMIT 1").fetchone():
                self.setup.unlink(missing_ok=True)
            elif not self.setup.exists():
                with os.fdopen(
                    os.open(self.setup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
                    "w",
                ) as f:
                    f.write(secrets.token_urlsafe(24) + "\n")
        self.reason = None

    def close(self):
        if self.lock:
            self.lock.close()
        self.reason = "STOPPED"
