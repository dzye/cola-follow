"""Offline movie selection, real qBittorrent 5 and an isolated SQLite database.

docker run --rm --network none --pull=never --entrypoint python3 \
  -v "$PWD/app:/test/app:ro" -v "$PWD/tests/integration:/test/checks:ro" \
  -w /test qbittorrentofficial/qbittorrent-nox:latest -B -m checks.movie_qb
"""
import hashlib
from pathlib import Path
import re
import secrets
import tempfile
from urllib.parse import urlencode

from app.clients import Problem
from app.server import Application
from app.state import Store
from .cleanup_qb import complete, local_downloader, make_torrent, wait_for
from .pack_qb import encode


def multifile(files):
    piece = 64 * 1024
    stream = b"".join(files.values())
    info = {b"name": b"Movie.fixture", b"private": 1, b"piece length": piece,
            b"pieces": b"".join(hashlib.sha1(stream[i:i + piece]).digest() for i in range(0, len(stream), piece)),
            b"files": [{b"length": len(data), b"path": name.encode().split(b"/")} for name, data in files.items()]}
    return encode({b"info": info}), hashlib.sha1(encode(info)).hexdigest()


class OfflineMovies:
    media = dict(media_id="rc123", category="movie", title="合成电影", year=2026, douban_id="123456")

    def __init__(self, files, existing):
        self.issued = []
        self.sources = {1: make_torrent("Existing.mkv", existing), 2: multifile(files),
                        3: make_torrent("Alternative.mkv", secrets.token_bytes(131072))}
        self.sizes = {1: len(existing), 2: sum(map(len, files.values())), 3: 131072}

    def page(self, params, number, size):
        assert params["category"] == "movie" and number == 1
        ids = [1] if params["view"] == "media" else self.sources.keys()
        return dict(page=1, total_pages=1, items=[dict(media=self.media, versions=[self.detail(i)],
                                                       visible_count=3, matched_count=3) for i in ids])

    def detail(self, tid):
        return dict(id=tid, media_id=self.media["media_id"], release_name=f"Fixture.2026.Version.{tid}",
                    status="approved", publication_stage="published", revision=1, seeders=1, resolution="1080p",
                    published_at="2026-09-18T00:00:00Z", release_scope=None, download_allowed=True,
                    info_hash=self.sources[tid][1], size_bytes=str(self.sizes[tid]))

    def torrent(self, tid):
        self.issued.append(tid)
        return self.sources[tid][0]


def run(root, qb, config):
    base = Path(config["save_path"])
    files = {"Movie.1080p.mkv": secrets.token_bytes(1024**2 + 127), "Subs/Movie.zh.srt": b"fixture"}
    original = secrets.token_bytes(1024**2)
    site = OfflineMovies(files, original)
    store = Store(root / "state")
    store.save_config(config)
    app = Application(store, "offline", lambda _: site)
    # Only exercise the local outbox. No background senders or external clients.
    app.action("/api/notifications/save", dict(enabled=True, events=["complete"], token="fixture",
                                                url="http://offline.invalid"))
    movie, = app.action("/api/movies/search", {"query": "合成电影"})["items"]
    selected = {"media_id": movie["media_id"]}
    versions = app.action("/api/movies/versions", selected)
    assert [v["id"] for v in versions["items"]] == [1, 2, 3] and versions["notify_available"]

    def submit(tid, path, **options):
        return app.action("/api/movies/download", dict(selected, torrent_id=tid, save_path=str(path),
                                                       revision=1, **options))

    def reject(tid, path, status):
        try:
            submit(tid, path)
        except Problem as exc:
            assert exc.status == status, str(exc)
        else:
            raise AssertionError("Should have rejected this selection")

    previous = base / "already-seeding" / "1080p-2"
    previous.mkdir(parents=True)
    torrent, old_hash = site.sources[1]
    qb.add(torrent, str(previous))
    complete(qb, old_hash, previous / "Existing.mkv", original)
    target = base / "新电影 (2026)" / "1080p"
    assert not target.exists() and qb.directory_entries(str(target)) == []
    assert "Existing.mkv" in qb.directory_entries(str(previous))
    reject(1, target, 409)
    reject(2, previous, 400)
    assert not site.issued and not store.rows("SELECT id FROM manual_downloads")
    print("PASS existing qB hash and non-empty directory rejected before torrent request", flush=True)

    def check_submission(result, tid, path):
        value = site.sources[tid][1]
        assert result["state"] in ("sent", "pending"), result
        wait_for(lambda: (qb.find(value) or {}).get("state") == "stalledDL", "offline movie absent")

        def confirmed():
            app.manual.reconcile()
            row, = store.rows("SELECT * FROM manual_downloads WHERE torrent_id=?", (tid,))
            return row if row["state"] == "sent" else None

        job = wait_for(confirmed, "qB task not confirmed")
        task = qb.find(value)
        assert task["save_path"] == job["actual_path"] == str(path)
        assert task["tags"] == job["tag"] and re.fullmatch(r"colafollow-[a-f0-9]{32}", job["tag"])
        assert not task["auto_tmm"]
        return value

    result = submit(2, target, notify=True)
    value = check_submission(result, 2, target)
    assert {f["name"]: f["size"] for f in qb.files(value) if f["priority"]} == {k: len(v) for k, v in files.items()}
    app.notifications.observe()
    assert not store.rows("SELECT id FROM notification_outbox")
    reject(2, base / "duplicate", 409)
    alternate = base / "alternate"
    alternate.mkdir()
    (alternate / "Other.mkv").write_bytes(b"unrelated")
    assert submit(3, alternate)["confirm"] and site.issued == [2]
    assert qb.find(site.sources[3][1]) is None
    print("PASS new nested directory, tagged movie and subtitle, duplicate and confirmation checks", flush=True)

    # Supply the synthetic files and let qB verify hashes and enter seeding.
    qb.stop(value)
    wait_for(lambda: qb.find(value)["state"] == "stoppedDL", "movie did not stop")
    for name, data in files.items():
        path = target / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    qb.call("torrents/recheck", urlencode({"hashes": value}).encode(), "application/x-www-form-urlencoded")
    wait_for(lambda: qb.find(value)["progress"] == 1, "movie recheck failed")
    qb.start(value)
    wait_for(lambda: qb.find(value)["state"] in ("stalledUP", "uploading"), "movie not seeding")
    check_submission(submit(3, alternate, allow_another=True), 3, alternate / "合成电影 (2026)")
    assert (alternate / "Other.mkv").read_bytes() == b"unrelated"
    assert not (alternate / "Alternative.mkv").exists()
    assert site.issued == [2, 3]
    app.notifications.observe()
    app.notifications.observe()
    notice, = store.rows("SELECT title,topic FROM notification_outbox")
    assert notice["topic"].startswith("complete:movie:") and "合成电影" in notice["title"]

    def history():
        view = app.action("/api/dashboard", {"history": {"source": "manual"}})
        assert not view["subscriptions"] and view["pagination"]["history"]["total"] == 2
        movie = next(job for job in view["history"] if job["id"] == result["id"])
        return movie if movie["download"] else None

    movie = wait_for(history, "movie status was not refreshed")
    assert movie["source"] == "manual" and movie["download"]["kind"] == "complete" and movie["completed"]
    assert not movie["cleanup"] and not movie["subscription"] and not {"hash", "tag", "downloader"} & movie.keys()
    assert not app.action("/api/dashboard", {"history": {"source": "subscription"}})["history"]
    assert not store.rows("SELECT id FROM jobs") and not store.rows("SELECT job_id FROM cleanup_files")
    assert qb.find(old_hash)["state"] in ("stalledUP", "uploading") and not qb.find(old_hash)["tags"]
    assert (previous / "Existing.mkv").read_bytes() == original
    assert qb.find(value)["state"] in ("stalledUP", "uploading")
    assert all((target / name).read_bytes() == data for name, data in files.items())
    assert len(qb.all_for_cleanup()) == 3
    print("PASS two movie records, one queued completion, both original seeds intact, no subscription", flush=True)


if __name__ == "__main__":
    up = {dev.parent.name for dev in Path("/sys/class/net").glob("*/flags") if int(dev.read_text(), 16) & 1}
    if not __debug__ or not Path("/.dockerenv").exists() or up != {"lo"}:
        raise SystemExit("Run in a fresh --network none container with assertions enabled.")
    with tempfile.TemporaryDirectory(dir="/tmp") as folder:
        with local_downloader(Path(folder)) as downloader:
            run(Path(folder), *downloader)
