"""Offline backup and restore to a fresh private staging directory only."""

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from . import connections, connectors
from .db import APP_ID, MIGRATIONS, Database
from .fence import Fence


def require(ok):
    if not ok:
        raise ValueError("invalid snapshot, volume, permissions or generation")


def private(path, directory=False):
    require(
        path.is_absolute()
        and path.resolve() == path
        and not path.stat().st_mode & 0o077
    )
    require(
        path.is_dir() if directory else path.is_file() and path.stat().st_nlink == 1
    )


def hashes(root):
    out = {}
    for path in sorted(root.rglob("*")):
        require(not path.is_symlink())
        if path.is_dir():
            continue
        require(path.is_file() and path.stat().st_nlink == 1)
        if path != root / "manifest.json":
            with path.open("rb") as f:
                out[str(path.relative_to(root))] = hashlib.file_digest(
                    f, "sha256"
                ).hexdigest()
    return out


def check(root):
    store = Database(root / "data")
    for path in (
        store.root / "connections.key",
        root / "connectors.json",
        root / "owner.json",
    ):
        private(path)
    state = json.loads((root / "owner.json").read_text())
    config = json.loads((root / "connectors.json").read_text())
    with closing(
        sqlite3.connect(store.file.as_uri() + "?mode=ro&immutable=1", uri=True)
    ) as db:
        db.row_factory = sqlite3.Row
        require(db.execute("pragma application_id").fetchone()[0] == APP_ID)
        require(db.execute("pragma user_version").fetchone()[0] == len(MIGRATIONS))
        require(db.execute("pragma integrity_check").fetchall()[0][0] == "ok")
        require(not db.execute("pragma foreign_key_check").fetchone())
        row = db.execute(
            "select generation from handover join legacy_import using(owner)"
        ).fetchone()
        require(state["writer"] == "v2" and row and row[0] == state["generation"])
        connections.cipher(store)
        hub = connectors.Hub(**connections.merged(config, connections.saved(db, store)))
        require(hub.qb and hub.sites)


def snapshot(data, gate, config, target):
    private(data, True)
    private(gate, True)
    private(config)
    require(
        data != gate
        and not target.is_relative_to(data)
        and not target.is_relative_to(gate)
    )
    with Fence(gate) as lock, Fence(data):
        state = lock.read()
        require(state["writer"] == "v2")
        store = Database(data)
        private(data / "connections.key")
        hashes(data)
        require(
            {p.name for p in data.iterdir()}
            <= {
                "writer.lock",
                "connections.key",
                "media",
                "cola2.sqlite3",
                "cola2.sqlite3-wal",
                "cola2.sqlite3-shm",
            }
        )
        dest = target / "data"
        dest.mkdir(mode=0o700)
        with (
            closing(sqlite3.connect(store.file.as_uri() + "?mode=ro", uri=True)) as src,
            closing(sqlite3.connect(dest / store.file.name)) as dst,
        ):
            src.backup(dst)
        shutil.copy2(data / "connections.key", dest / "connections.key")
        if (data / "media").exists():
            shutil.copytree(data / "media", dest / "media", symlinks=True)
        shutil.copy2(config, target / "connectors.json")
        (target / "owner.json").write_text(json.dumps(state))
        (target / "owner.json").chmod(0o600)
        check(target)
        (target / "manifest.json").write_text(
            json.dumps({"format": 1, "files": hashes(target)}, sort_keys=True)
        )


def run(action, source, dest, gate=None, config=None):
    private(source, True)
    if action == "backup":
        require(gate and config and not dest.is_relative_to(gate))
    private(dest.parent, True)
    require(
        not dest.exists() and not dest.is_symlink() and not dest.is_relative_to(source)
    )
    with tempfile.TemporaryDirectory(dir=dest.parent) as staging:
        target = Path(staging) / "bundle"
        if action == "backup":
            target.mkdir(mode=0o700)
            snapshot(source, gate, config, target)
            (target / "manifest.json").chmod(0o600)
        elif action == "restore":
            private(source / "manifest.json")
            manifest = json.loads((source / "manifest.json").read_text())
            require(manifest == {"format": 1, "files": hashes(source)})
            shutil.copytree(source, target, symlinks=True)
            require(hashes(target) == manifest["files"])
            check(target)
        else:
            raise ValueError(action)
        # Reserve a new path exclusively. Never rename over an existing volume.
        dest.mkdir(mode=0o700)
        target.rename(dest)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("action", choices=["backup", "restore"])
    p.add_argument("source", type=Path)
    p.add_argument("dest", type=Path)
    p.add_argument("--gate", type=Path)
    p.add_argument("--config", type=Path)
    a = p.parse_args()
    if a.action == "backup" and not (a.gate and a.config):
        p.error("backup requires --gate and --config")
    os.umask(0o077)
    run(**vars(a))
    print(a.action, "OK")


if __name__ == "__main__":
    main()
