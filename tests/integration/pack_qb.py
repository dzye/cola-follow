"""Real qBittorrent selective downloads and per-file cleanup, isolated from user data.

Run from the repo root in a disposable container. Both qB processes and their
only peer connection live inside it. Docker allocates a fresh scratch volume.

(
  volume=$(docker volume create --label cola-pack-fixture) || exit 1
  trap 'docker volume rm "$volume" >/dev/null' EXIT
  docker run --rm --network none --pull=never --entrypoint python3 \
    -v "$volume:/media-ro:ro" -v "$volume:/media-rw" \
    -v "$PWD/app:/test/app:ro" -v "$PWD/tests/integration:/test/checks:ro" \
    -w /test qbittorrentofficial/qbittorrent-nox:latest -B -m checks.pack_qb
)
"""

import hashlib
import json
import os
import re
import secrets
import tempfile
from pathlib import Path
from urllib.parse import urlencode

from app.clients import QB
from app.server import Application
from app.state import Store
from .cleanup_qb import bencode, local_downloader, wait_for


PIECE = 64 * 1024


def encode(value):
    if isinstance(value, list):
        return b"l" + b"".join(map(encode, value)) + b"e"
    if isinstance(value, dict):
        return b"d" + b"".join(encode(k) + encode(v) for k, v in sorted(value.items())) + b"e"
    return bencode(value)


class OfflineSite:
    media = {"media_id": "fixture", "title": "Cola", "category": "tv", "series": {"season_number": 1}}

    def __init__(self, shared):
        # A non-aligned E03 start also needs the last fragment of E02.
        length = 64 * PIECE + 1234 if shared else 4 * PIECE
        self.files = {f"Cola.S01E{n:02d}.1080p.mkv": secrets.token_bytes(length) for n in range(1, 5)}
        payload = b"".join(self.files.values())
        info = {
            b"name": b"Cola.S01E01-E04.1080p", b"piece length": PIECE, b"private": 1,
            b"files": [{b"path": [name.encode()], b"length": len(data)} for name, data in self.files.items()],
            b"pieces": b"".join(hashlib.sha1(payload[i:i + PIECE]).digest() for i in range(0, len(payload), PIECE)),
        }
        self.data = encode({b"info": info})
        self.key = hashlib.sha1(encode(info)).hexdigest()
        self.release = {"id": 11, "media_id": self.media["media_id"], "release_name": info[b"name"].decode(),
                        "resolution": "1080p", "info_hash": self.key, "status": "approved", "seeders": 1,
                        "publication_stage": "published", "download_allowed": True,
                        "release_scope": {"category": "tv", "season": "1", "episodes": "E01-E04"}}

    def page(self, params, page, size=50):
        return {"items": [{"media": self.media, "versions": [self.release]}], "total_pages": 1}

    def detail(self, rid):
        assert rid == self.release["id"]
        return self.release

    def torrent(self, rid):
        assert rid == self.release["id"]
        return self.data


class CheckedQB(QB):
    """Check the actual downloader's state before each WebUI mutation."""

    def set_file_priority(self, key, indices, priority):
        assert self.find(key)["state"] == "stoppedDL"
        assert priority == 0 and sorted(indices) == list(range(self.first - 1))
        assert [row["priority"] for row in self.files(key)] == [1] * 4
        super().set_file_priority(key, indices, priority)

    def start(self, key):
        assert self.find(key)["state"] == "stoppedDL"
        self.verify_files(key)
        super().start(key)

    def verify_files(self, key):
        rows = self.files(key)
        expected = [(i, name, int(i + 1 >= self.first)) for i, name in enumerate(self.names)]
        assert [(f["index"], f["name"], f["priority"]) for f in rows] == expected, rows
        return rows


def post(qb, endpoint, **params):
    qb.call(endpoint, urlencode(params).encode(), "application/x-www-form-urlencoded")


def configure(qb, port, temporary=False):
    qb.login()
    prefs = dict(listen_port=port, dht=False, pex=False, lsd=False, upnp=False,
                 incomplete_files_ext=temporary, use_unwanted_folder=temporary)
    post(qb, "app/setPreferences", json=json.dumps(prefs))
    current = json.loads(qb.call("app/preferences"))
    assert all(current[k] == v for k, v in prefs.items()), {k: current.get(k) for k in prefs}


def run(root, config, source, first):
    shared = first == 3
    site = OfflineSite(shared)
    key, files = site.key, site.files
    qb = CheckedQB(config)
    qb.first = first
    qb.names = [name if n < first else f"Cola - S01E{n:02d}.mkv"
                for n, name in enumerate(files, 1)]
    expected_data = dict(zip(qb.names, files.values()))
    configure(qb, 39102, temporary=shared)
    seed = root / "seed"
    seed.mkdir(parents=True)
    for name, data in files.items():
        (seed / name).write_bytes(data)
    source.add(site.data, str(seed))
    wait_for(lambda: (source.find(key) or {}).get("state") == "stalledUP", "loopback seed not ready")

    path = Path("/media-rw") / root.name
    path.mkdir()
    store = Store(root / "state")
    store.save_config({**config, "save_path": str(path)})
    app = Application(store, "isolated-test")
    sid = store.add_sub(site.media, 1, first, [], str(path))
    app.tracker.scan(store.current(sid), site, qb)
    jobs = store.rows("SELECT * FROM jobs ORDER BY label")
    wanted = list(range(first, 5))
    assert [j["label"] for j in jobs] == list(map(str, wanted)), store.current(sid)["note"]
    assert all(j["state"] == "sent" for j in jobs), [j["selection_note"] for j in jobs]
    assert store.covered(store.current(sid)) == set(wanted)
    wait_for(lambda: qb.find(key)["state"] == "stalledDL", "start did not resume download")
    task = qb.find(key)
    assert re.fullmatch(r"cola-[a-f0-9]{32}", task["tags"])
    dest = path / task["tags"]
    assert task["content_path"] == task["save_path"] == str(dest), task
    for n, job in zip(wanted, jobs):
        name = qb.names[n - 1]
        meta = json.loads(job["pack_json"])
        assert job["hash"] == key and job["actual_path"] == job["save_path"] == str(dest)
        assert (meta["episode"], meta["index"], meta["name"], meta["size"], meta["root"]) == (
            n, n - 1, name, len(expected_data[name]), str(path)), meta
    qb.verify_files(key)
    length = len(files[qb.names[0]])
    expected = length * len(wanted) + (length * (first - 1)) % PIECE
    assert task["downloaded"] == 0 and task["size"] == expected, task
    post(qb, "torrents/addPeers", hashes=key, peers="127.0.0.1:39101")
    wait_for(lambda: qb.find(key)["state"] in ("stalledUP", "uploading"), "loopback transfer did not complete")
    wait_for(lambda: qb.find(key)["downloaded"] == source.find(key)["uploaded"] == expected,
             "completed byte counters did not settle")
    rows = qb.verify_files(key)
    assert qb.find(key)["content_path"] == str(dest)
    for entry in rows:
        name = entry["name"]
        if entry["priority"]:
            assert entry["progress"] == 1 and (dest / name).read_bytes() == expected_data[name]
        else:
            assert entry["progress"] < 1 and not any(p.name.startswith(name) for p in dest.rglob("*"))
    print("PASS scan and loopback transfer", [(f["name"], f["priority"], f["progress"]) for f in rows],
          "bytes", expected, "disk", [p.name for p in dest.rglob("*")], flush=True)

    def check_progress(expected):
        def ready():
            sub, = app.dashboard()["subscriptions"]
            assert sub["download_status"] != "unavailable", sub
            return sub if sub["download_status"] == "ready" else None

        sub = wait_for(ready, "season progress did not settle")
        assert sub["downloaded_episodes"] == expected and sub["downloaded"] == len(expected), sub

    check_progress(wanted)
    if first == 4:
        return

    neighbor = dest / "Unrelated.S01E05.mkv"
    sentinel = secrets.token_bytes(65536)
    neighbor.write_bytes(sentinel)
    app.cleanup.cycle()

    def plans():
        items = app.cleanup.action({"action": "list", "id": sid})["items"]
        return {int(item["label"]): item["cleanup"] for item in items}

    before = plans()
    assert all(p["can_delete"] for p in before.values()), before
    # A shared task moves once. Exercise 1.6.1's explicit retention selection
    # together with separate per-episode ownership and revalidated file paths.
    target = path / "archive"
    target.mkdir()
    request = {"id": sid, "save_path": str(target), "retention": "keep"}
    preview = app.action("/api/move", {**request, "action": "preview"})
    assert preview["total"] == 1 and preview["retention"] == "keep", preview
    app.action("/api/move", {**request, "action": "start", "token": preview["token"]})

    def moved():
        rows = store.rows("SELECT state,message FROM subscription_moves WHERE subscription_id=?", (sid,))
        assert not rows or rows[0]["state"] != "failed", rows
        return not rows and store.current(sid)["save_path"] == str(target)

    wait_for(moved, "selected torrent did not finish moving")
    assert neighbor.read_bytes() == sentinel and not (dest / qb.names[2]).exists()
    dest = target / task["tags"]
    assert qb.find(key)["save_path"] == str(dest)
    assert (dest / qb.names[2]).read_bytes() == expected_data[qb.names[2]]
    app.cleanup.cycle()
    updated = plans()
    assert all(p["can_delete"] and p["due_at"] == before[n]["due_at"] for n, p in updated.items()), updated
    before = updated
    print("PASS single move of a shared task, both deadlines preserved", flush=True)
    app.cleanup.action({"action": "delete", "id": sid, "job_id": jobs[0]["id"], "version": before[3]["version"]})
    assert qb.find(key) is None
    assert not (dest / qb.names[2]).exists()
    assert (dest / qb.names[3]).read_bytes() == expected_data[qb.names[3]]
    assert neighbor.read_bytes() == sentinel
    after = plans()
    assert after[3]["state"] == "deleted" and after[4]["detached"] and after[4]["can_delete"], after
    check_progress([4])
    print("E03 file size", length, "observed free space increase", after[3]["freed_bytes"], flush=True)
    app.tracker.scan(store.current(sid), site, qb)
    assert store.covered(store.current(sid)) == {3, 4} and qb.find(key) is None
    print("PASS removed E03 only, retained E04, unrelated file and coverage", flush=True)


if __name__ == "__main__":
    up = {dev.parent.name for dev in Path("/sys/class/net").glob("*/flags") if int(dev.read_text(), 16) & 1}
    if not __debug__ or not Path("/.dockerenv").exists() or up != {"lo"}:
        raise SystemExit("Run in a fresh --network none container with assertions enabled.")
    ro, rw = Path("/media-ro"), Path("/media-rw")
    assert ro.is_mount() and rw.is_mount() and ro.samefile(rw) and not any(ro.iterdir())
    assert os.statvfs(ro).f_flag & os.ST_RDONLY and not os.statvfs(rw).f_flag & os.ST_RDONLY
    os.environ.update(COLA_QB_ROOT=str(rw), COLA_MEDIA_ROOT=str(ro), COLA_PACK_WRITE_ROOT=str(rw))
    with tempfile.TemporaryDirectory(dir="/tmp") as folder:
        root = Path(folder)
        with local_downloader(root / "recipient") as (_, config), local_downloader(root / "source") as (source, _):
            configure(source, 39101)
            for first in (4, 3):
                run(root / f"from-{first}", config, source, first)
