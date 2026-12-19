"""Exercise missing singles, a manual pack and future-only paths in an offline qBittorrent.

docker run --rm --network none --pull=never --entrypoint python3 \
  -v "$PWD/app:/test/app:ro" -v "$PWD/tests/integration:/test/checks:ro" \
  -w /test qbittorrentofficial/qbittorrent-nox:latest -B -m checks.manual_move_qb
"""

import os
import secrets
import tempfile
import time
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs

from app.clients import Problem
from app.server import Application
from app.state import Store
from .cleanup_qb import local_downloader, make_torrent, wait_for
from .pack_qb import OfflineSite


class Site(OfflineSite):
    """First publish the pack, then remove it and offer E01–E05 as singles."""

    def __init__(self):
        super().__init__(shared=False)
        self.singles, self.torrents, self.requests = [], {}, []
        for n in range(1, 6):
            name = f"Cola.S01E{n:02d}.1080p.Single.mkv"
            self.torrents[n], value = make_torrent(name, secrets.token_bytes(256 * 1024))
            self.singles.append(dict(self.release, id=n, release_name=name, info_hash=value,
                                     release_scope={"category": "tv", "season": "1", "episodes": str(n)}))
        self.versions = [self.release]

    def page(self, params, number, size=50):
        return {"items": [{"media": self.media, "versions": self.versions}], "total_pages": 1}

    def detail(self, rid):
        return self.release if rid == self.release["id"] else self.singles[rid - 1]

    def torrent(self, rid):
        self.requests.append(rid)
        return self.torrents[rid]


def seed_manual(qb, site, source):
    folder = source / site.release["release_name"]
    folder.mkdir(parents=True)
    for name, data in site.files.items():
        (folder / name).write_bytes(data)

    # A manual add keeps the torrent's own subfolder, unlike Cola's flat layout.
    call = qb.call

    def original_layout(endpoint, data=None, content_type=None):
        if endpoint == "torrents/add":
            data = data.replace(b"\r\nNoSubfolder\r\n", b"\r\nOriginal\r\n", 1)
        return call(endpoint, data, content_type)

    with patch.object(qb, "call", original_layout):
        qb.add(site.data, str(source))
    wait_for(lambda: (qb.find(site.key) or {}).get("state") == "stalledUP", "manual pack did not seed")
    before = qb.find(site.key)
    assert before["content_path"] == str(folder) and before["progress"] == 1
    return before


def run(root, qb, config):
    media, site = Path(config["save_path"]), Site()
    os.environ.update(COLA_QB_ROOT=str(media), COLA_MEDIA_ROOT=str(media))
    old, other = media / "电视剧" / "Cola", media / "Other"
    target, future = media / "动漫" / "Cola", media / "后续" / "Cola"
    old.mkdir(parents=True)
    store = Store(root / "state")
    store.save_config(config)

    def application():
        return Application(Store(root / "state"), "isolated-test",
                           site_factory=lambda _: site, qb_factory=lambda _: qb)

    app = application()
    sid = store.add_sub(site.media, 1, 1, [], str(old))
    sub = store.current(sid)
    for n, release in enumerate(site.singles[:3], 1):
        value = release["info_hash"]
        job = store.reserve(sub, release, {n}, value, str(n))
        if not app.tracker.deliver(job, site, qb, sub):
            wait_for(lambda: qb.find(value), "single task not registered")
            assert app.tracker.deliver(store.rows("SELECT * FROM jobs WHERE id=?", (job["id"],))[0],
                                       site, qb, sub)
        qb.remove_without_files(value)
        wait_for(lambda: not qb.find(value), "single still in downloader")
    assert site.requests == [1, 2, 3]
    before = seed_manual(qb, site, other)
    files = qb.files(site.key)
    assert len(files) == 4 and all(f["priority"] and f["progress"] == 1 for f in files)
    sentinel = secrets.token_bytes(4096)
    personal = Path(before["content_path"]) / "private-notes.txt"
    personal.write_bytes(sentinel)
    neighbor = other / "unrelated.txt"
    neighbor.write_bytes(sentinel)
    neighbor_torrent, neighbor_hash = make_torrent(neighbor.name, sentinel)
    qb.add(neighbor_torrent, str(other))
    wait_for(lambda: (qb.find(neighbor_hash) or {}).get("state") == "stalledUP", "neighbor did not seed")
    sidecar = old / "leave-in-place.srt"
    sidecar.write_bytes(sentinel)

    def history():
        return store.rows("SELECT id,label,hash,state,actual_path,save_path FROM jobs ORDER BY id")

    def check_downloaded(submitted):
        # Hide every history row: subscription progress must have its own sources.
        def ready():
            page = app.dashboard({"subscriptions": (1, 10, ""), "history": (1, 10, "no-matching-history")})
            assert not page["history"]
            row, = page["subscriptions"]
            assert row["id"] == sid and row["queued"] == submitted, row
            assert row["download_status"] in ("checking", "ready"), row
            return row if row["download_status"] == "ready" else None

        row = wait_for(ready, "subscription download count did not settle")
        assert row["downloaded"] == 4 and row["downloaded_episodes"] == [1, 2, 3, 4], row

    original = history()
    assert len(original) == 3 and all(row["state"] == "sent" for row in original)
    assert store.covered(sub) == {1, 2, 3}

    def move(action, path, **options):
        return app.action("/api/move", dict(action=action, id=sid, save_path=str(path), **options))

    def finished(path):
        moves = store.rows("SELECT state,message FROM subscription_moves WHERE subscription_id=?", (sid,))
        assert not moves or moves[0]["state"] != "failed", moves
        return not moves and store.current(sid)["save_path"] == str(path)

    def check_seed():
        now = qb.find(site.key)
        assert now["save_path"] == str(target) and now["progress"] == 1 and now["state"] == "stalledUP", now
        assert now["seeding_time"] >= before["seeding_time"]
        for k in ("hash", "added_on", "completion_on", "name", "tags", "downloaded"):
            assert now[k] == before[k], k
        assert [(f["name"], f["priority"], f["progress"]) for f in qb.files(site.key)] == [
            (f["name"], f["priority"], 1) for f in files]
        for f in files:
            assert not (other / f["name"]).exists()
            assert (target / f["name"]).read_bytes() == site.files[Path(f["name"]).name]
        assert neighbor.read_bytes() == sidecar.read_bytes() == personal.read_bytes() == sentinel
        assert not (target / personal.relative_to(other)).exists()
        assert qb.find(neighbor_hash)["save_path"] == str(other)
        assert qb.find(neighbor_hash)["state"] == "stalledUP"

    # Check every WebUI mutation, including changes that might otherwise go
    # unnoticed if the same torrent were subsequently resumed or recreated.
    call = qb.call
    writes = []

    def record(path, data=None, content_type=None):
        if data is not None:
            writes.append(path)
            assert path == "torrents/setLocation", path
            assert parse_qs(data.decode()) == {"hashes": [site.key], "location": [str(target)]}
        return call(path, data, content_type)

    with patch.object(qb, "call", record):
        # A scan can see this pack even before the user opts in to moving it.
        app.tracker.scan(store.current(sid), site, qb)
        check_downloaded(3)
        assert not writes and history() == original and store.covered(sub) == {1, 2, 3}
        try:
            move("preview", target)
        except Problem as exc:
            assert "1" in str(exc) and "找不到" in str(exc), str(exc)
        else:
            raise AssertionError("missing history silently skipped")
        preview = move("preview", target, skip_missing=True)
        assert preview["total"] == 0 and not preview["manual"] and preview["missing"] == ["1", "2", "3"]
        found = app.action("/api/move", {"id": sid, "action": "candidates"})["candidates"]
        assert len(found) == 1 and found[0]["hash"] == site.key, found
        selected = [{"hash": site.key, "token": found[0]["token"]}]
        options = dict(skip_missing=True, manual=selected)
        conflict = media / "occupied" / files[0]["name"]
        conflict.parent.mkdir(parents=True)
        conflict.write_bytes(sentinel)
        try:
            move("preview", media / "occupied", **options)
        except Problem:
            assert conflict.read_bytes() == sentinel
        else:
            raise AssertionError("overwriting a file was permitted")
        plan = move("preview", target, **options)
        assert plan["total"] == 1 and len(plan["manual"]) == 1 and not writes
        assert qb.find(site.key)["save_path"] == str(other)
        move("start", target, token=plan["token"], **options)
        wait_for(lambda: finished(target), "manual pack did not finish moving")
        assert writes == ["torrents/setLocation"] and history() == original
        assert store.covered(store.current(sid)) == {1, 2, 3, 4}
        check_downloaded(3)
        check_seed()
        print("PASS manual E01–E04 moved once, missing singles kept, other files intact, still seeding")

        app = application()
        cleanup = store.rows("SELECT * FROM cleanup_files ORDER BY job_id")
        with patch.object(qb, "call", side_effect=AssertionError("future-only queried qB")):
            preview = move("preview", future, future_only=True)
            assert preview["future_only"] and preview["total"] == 0
            move("start", future, future_only=True, token=preview["token"])
            assert finished(future)
        assert history() == original and store.rows("SELECT * FROM cleanup_files ORDER BY job_id") == cleanup
        with patch("app.cleanup.time", wraps=time) as clock:
            clock.time.return_value = time.time() + 40 * 86400
            app.cleanup.cycle()
        assert not store.rows("SELECT 1 FROM cleanup_files WHERE registered_hash=? OR requested IS NOT NULL",
                              (site.key,))
        check_seed()
        assert writes == ["torrents/setLocation"]
        print("PASS future-only mode left qB untouched, manual torrent stayed outside cleanup")

    # After a restart the site no longer advertises this pack. E04 is only in
    # that external task, while E01–03 still have the old submission records.
    site.versions = site.singles
    app = application()
    check_downloaded(3)
    app.tracker.scan(store.current(sid), site, qb)
    fifth = site.singles[4]["info_hash"]
    wait_for(lambda: qb.find(fifth), "new E05 not submitted")
    app.tracker.scan(store.current(sid), site, qb)
    assert qb.find(fifth)["save_path"] == str(future) and qb.find(fifth)["progress"] < 1
    check_downloaded(4)
    assert site.requests == [1, 2, 3, 5], site.requests
    assert set(qb.find_many()) == {site.key, neighbor_hash, fifth}
    assert history()[:3] == original and [r["label"] for r in history()] == ["1", "2", "3", "5"]
    check_seed()
    print("PASS E01–E04 counted through migration and restart, E05 submitted once but not counted yet")


if __name__ == "__main__":
    up = {dev.parent.name for dev in Path("/sys/class/net").glob("*/flags") if int(dev.read_text(), 16) & 1}
    if not __debug__ or not Path("/.dockerenv").exists() or up != {"lo"}:
        raise SystemExit("Run in a disposable --network none container with assertions enabled.")
    with tempfile.TemporaryDirectory(dir="/tmp") as folder:
        root = Path(folder)
        with local_downloader(root) as downloader:
            run(root, *downloader)
