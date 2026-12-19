"""Move real, synthetic seeding tasks across filesystems in a disposable container.

docker run --rm --network none --pull=never --entrypoint python3 \
  --tmpfs /tmp/cola-move/media/archive:size=64m \
  -v "$PWD/app:/test/app:ro" -v "$PWD/tests/integration:/test/checks:ro" \
  -w /test qbittorrentofficial/qbittorrent-nox:latest -B -m checks.move_qb
"""

import json
import os
import secrets
import time
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

from app.clients import Problem
from app.server import Application
from app.state import Store
from .cleanup_qb import complete, local_downloader, make_torrent, wait_for


def run(root, qb, config):
    media = Path(config["save_path"])
    os.environ.update(COLA_QB_ROOT=str(media), COLA_MEDIA_ROOT=str(media))
    title = "迁移测试"
    source = media / "incoming" / title
    target = media / "archive" / "已下载 & 收藏" / title
    source.mkdir(parents=True)
    target.mkdir(parents=True)
    assert source.stat().st_dev != target.stat().st_dev

    # A different torrent and a separate file share the source directory.
    neighbor = source / "other.mkv"
    sentinel = secrets.token_bytes(65536)
    neighbor.write_bytes(sentinel)
    other_torrent, other_hash = make_torrent(neighbor.name, sentinel)
    qb.add_stopped(other_torrent, str(source))
    wait_for(lambda: qb.find(other_hash) and qb.files(other_hash), "missing unrelated task")
    sidecar = source / "unrelated.txt"
    sidecar.write_text("leave me here")

    store = Store(root / "state")
    store.save_config(config)
    app = Application(store, "isolated-test")
    sid = app.subscribe_media({"media_id": "offline", "title": title, "category": "tv"},
                              {"season": 1, "mode": "from", "start": 1,
                               "save_path": str(source), "resolutions": []})
    torrents = {}

    class OfflineSite:
        def torrent(self, torrent_id):
            return torrents[torrent_id]

    def reserve(episode):
        release = f"Test.S01E{episode:02d}.1080p"
        payload = secrets.token_bytes(4 * 1024**2)
        torrents[episode], value = make_torrent(release + ".mkv", payload)
        job = store.reserve(store.current(sid), {"id": episode, "release_name": release},
                            {episode}, value, str(episode))
        return job, payload

    def send(job):
        if not app.tracker.deliver(job, OfflineSite(), qb, store.current(sid)):
            wait_for(lambda: qb.find(job["hash"]), "submitted torrent never appeared")
            job = store.rows("SELECT * FROM jobs WHERE id=?", (job["id"],))[0]
            assert app.tracker.deliver(job, OfflineSite(), qb, store.current(sid))
        return qb.find(job["hash"])

    history = {}
    for episode in (1, 2):
        job, data = reserve(episode)
        send(job)
        name = f"{title} - S01E{episode:02d}.mkv"
        complete(qb, job["hash"], source / name, data)
        history[job["hash"]] = (name, data, qb.find(job["hash"]))

    # qB can keep incomplete data elsewhere. Moving the final save path must
    # preserve partial pieces, the separate download path and the stopped state.
    scratch = media / "incomplete"
    scratch.mkdir()
    prefs = {"temp_path_enabled": True, "temp_path": str(scratch)}
    qb.call("app/setPreferences", urlencode({"json": json.dumps(prefs)}).encode(),
            "application/x-www-form-urlencoded")
    partial, payload = reserve(3)
    partial_hash = partial["hash"]
    send(partial)
    qb.stop(partial_hash)
    wait_for(lambda: qb.find(partial_hash)["state"] == "stoppedDL", "partial task did not stop")
    path = scratch / f"{title} - S01E03.mkv"
    assert qb.find(partial_hash)["content_path"] == str(path)
    half = payload[:len(payload) // 2]
    path.write_bytes(half)
    qb.call("torrents/recheck", urlencode({"hashes": partial_hash}).encode(),
            "application/x-www-form-urlencoded")
    wait_for(lambda: qb.find(partial_hash)["progress"] == 0.5 and qb.find(partial_hash)["state"] == "stoppedDL",
             "qB did not recognize half of episode 3")
    pending, _ = reserve(4)

    def schedule():
        app.cleanup.cycle()
        items = app.action("/api/cleanup", {"id": sid, "action": "list"})["items"]
        return {item["id"]: item["cleanup"]["due_at"] for item in items
                if item["cleanup"]["state"] == "scheduled"}

    before = schedule()
    assert len(before) == 2, before
    request = {"id": sid, "save_path": str(target)}
    # A plain file in the destination doesn't show up in torrents/info.
    conflict = target / next(iter(history.values()))[0]
    conflict.write_bytes(sentinel)
    try:
        app.action("/api/move", {**request, "action": "preview"})
    except Problem as exc:
        assert "同名" in str(exc), str(exc)
        assert conflict.read_bytes() == sentinel
    else:
        raise AssertionError("preview accepted a conflicting file")
    conflict.unlink()

    managed = {*history, partial_hash}
    assert all(qb.find(h)["save_path"] == str(source) for h in managed)

    def finished():
        sub = app.dashboard()["subscriptions"][0]
        if sub.get("move"):
            assert sub["move"]["state"] != "failed", sub["move"]
            return False
        return sub["save_path"] == str(target)

    # Simulate a move finishing after both original cleanup deadlines. Only
    # Cola's retention clock advances, never the qB process or system clock.
    now = max(before.values()) + 60
    with patch("app.cleanup.time", wraps=time) as clock:
        clock.time.return_value = now
        plan = app.action("/api/move", {**request, "action": "preview"})
        assert plan["total"] == 3 and plan["pending"] == 1 and not plan["already"], plan
        assert plan["cleanup"]["overdue"] == 2 and plan["retention"] == "restart", plan
        assert store.current(sid)["save_path"] == str(source)
        app.action("/api/move", {**request, "action": "start", "token": plan["token"]})
        wait_for(finished, "migration never completed", timeout=60)
        after = schedule()
        assert set(after) == set(before) and min(after.values()) >= now + 30 * 86400, after
        print("PASS overdue episodes still present after cleanup with a new 30-day window")
    assert store.covered(store.current(sid)) == {1, 2, 3, 4}
    assert set(qb.find_many()) == managed | {other_hash}
    task = qb.find(partial_hash)
    assert task["progress"] == 0.5 and task["state"] == "stoppedDL", task
    assert task["save_path"] == str(target) and task["download_path"] == str(scratch)
    assert task["content_path"] == str(path) and path.read_bytes() == half
    print(path.name, task["state"], task["progress"], "preserved partial data in download path")
    for value, (name, data, old) in history.items():
        task = qb.find(value)
        assert task["save_path"] == str(target) and task["content_path"] == str(target / name)
        assert task["progress"] == 1 and task["state"] in ("stalledUP", "uploading"), task
        assert all(old[k] == task[k] for k in ("hash", "tags", "name", "added_on", "completion_on"))
        assert task["seeding_time"] >= old["seeding_time"]
        assert qb.files(value)[0]["name"] == name
        assert not (source / name).exists() and (target / name).read_bytes() == data
        print(name, task["state"], task["progress"], "unchanged hash, times, tags and bytes")
    assert neighbor.read_bytes() == sentinel and qb.find(other_hash)["save_path"] == str(source)
    assert sidecar.read_text() == "leave me here"
    assert {entry.name for entry in target.iterdir()} == {name for name, _, _ in history.values()}
    assert schedule() == after

    # Finish the existing partial task in qB's staging area. Its automatic
    # final move should now use the new location, without a second setLocation.
    complete(qb, partial_hash, path, payload)
    assert qb.find(partial_hash)["content_path"] == str(target / path.name)
    assert not path.exists() and (target / path.name).read_bytes() == payload

    rows = {r["hash"]: r for r in Store(root / "state").dashboard()["history"]}
    assert all(rows[h]["actual_path"] == rows[h]["save_path"] == str(target) for h in managed)
    queued = rows[pending["hash"]]
    assert queued["state"] == "pending" and queued["save_path"] == str(target)
    assert not queued["actual_path"]
    queued_job = store.rows("SELECT * FROM jobs WHERE id=?", (pending["id"],))[0]
    assert send(queued_job)["save_path"] == str(target)
    future, _ = reserve(5)
    assert send(future)["save_path"] == str(target)
    print("PASS conflict, preview, cross-device move, seeding, intact neighbors, cleanup, pending and future tasks")


if __name__ == "__main__":
    root = Path("/tmp/cola-move")
    up = {dev.parent.name for dev in Path("/sys/class/net").glob("*/flags") if int(dev.read_text(), 16) & 1}
    if (not __debug__ or not Path("/.dockerenv").exists() or up != {"lo"}
            or not (root / "media/archive").is_mount() or (root / "state").exists()):
        raise SystemExit("Use the isolated Docker command at the top of this file.")
    with local_downloader(root) as downloader:
        run(root, *downloader)
