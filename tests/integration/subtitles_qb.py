"""Run as checks.subtitles_qb with the same isolated command as movie_qb."""
import os
from pathlib import Path
import tempfile
from unittest.mock import patch

from app.server import Application, Store
from app.subtitles import config, hardsubs, media
from .cleanup_qb import local_downloader, make_torrent, complete


def run(root, qb, conn):
    dest = root / "media"
    dest.mkdir()
    stem = "Ocean.Test.2024.1080p.BluRay-TEST"
    video = dest/(stem+".mkv")
    data = os.urandom(262144)
    torrent, value = make_torrent(video.name, data)
    qb.add(torrent, str(dest))
    complete(qb, value, video, data)
    qb.call("torrents/addTags", f"hashes={value}&tags=auto-subtitle".encode(), "application/x-www-form-urlencoded")
    db = Store(root/"state")
    db.save_config(conn)
    app = Application(db, "offline")
    service = app.subtitles
    service.providers.search = lambda *args: iter([dict(site="assrt", id="1", group="test", lang="简中",
                                                        title="Ocean Test", release=stem+".srt", names=[])])
    body = "".join(f"{s}\n00:00:{s:02},000 --> 00:00:{s:02},900\n这是我们的测试字幕\n\n"
                   for s in range(1, 20)).encode()
    service.providers.download = lambda *args: body
    with patch.dict(os.environ, COLA_SUBTITLE_MEDIA_ROOT=str(dest), COLA_SUBTITLE_QB_ROOT=str(dest)), \
            patch.object(config, "ready", return_value=True), patch.object(media, "inspect", return_value=(20, [], "")), \
            patch.object(hardsubs, "available", return_value=True), patch.object(hardsubs, "detect", return_value=""):
        service.action("save", dict(enabled=True, sources=["assrt"], assrt="offline", external=True))
        assert service.enqueue(config.load(db)) == 1
        assert service.work()
        print(service.listing({})["tasks"][0]["message"])
        assert video.with_suffix(".zh-CN.srt").read_bytes() == body
        assert not service.work()
    assert qb.find(value)["state"] in ("stalledUP", "uploading")
    assert qb.find(value)["progress"] == 1 and qb.find(value)["tags"] == "auto-subtitle"
    assert video.read_bytes() == data
    print("PASS real qB tagged video still seeding with new sidecar, no duplicate download")


if __name__ == "__main__":
    up = {f.parent.name for f in Path("/sys/class/net").glob("*/flags") if int(f.read_text(), 16) & 1}
    if not Path("/.dockerenv").exists() or not __debug__ or up != {"lo"}:
        raise SystemExit("Requires isolated --network none container")
    with tempfile.TemporaryDirectory() as tmp:
        with local_downloader(Path(tmp)) as session:
            run(Path(tmp), *session)
