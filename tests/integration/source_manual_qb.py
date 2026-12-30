"""Hand-picked movie and album transfers for the network-isolated multi-site fixture."""
import hashlib
import json
import secrets
from pathlib import Path
from urllib.parse import urlsplit

from app.clients import Problem
from app.server import Application
from app.source_registry import SITES
from app.state import Store

from .cleanup_qb import wait_for
from .pack_qb import PIECE, encode, post


class Release:
    """Only the site's GET responses are simulated. Both peers receive identical metainfo."""

    def __init__(self, site, files, name="Fixture.Album"):
        self.site = site
        self.host = SITES[site][1]
        self.files = files
        stream = b"".join(files.values())
        self.size = len(stream)
        info = {b"private": 1, b"piece length": PIECE,
                b"pieces": b"".join(hashlib.sha1(stream[i:i+PIECE]).digest()
                                    for i in range(0, self.size, PIECE))}
        if len(files) == 1:
            info.update({b"name": next(iter(files)).encode(), b"length": self.size})
        else:
            info.update({b"name": name.encode(),
                         b"files": [{b"path": name.encode().split(b"/"), b"length": len(data)}
                                    for name, data in files.items()]})
        self.key = hashlib.sha1(encode(info)).hexdigest()
        self.raw = encode({b"announce": f"https://{self.host}/announce/fixture".encode(), b"info": info})

    def get(self, site, url, headers):
        parts = urlsplit(url)
        assert site == self.site and parts.hostname == self.host
        if parts.path == "/download.php":
            assert not headers and parts.query == "downhash=fixture"
            return self.raw
        assert headers["Authorization"] == "Bearer offline-fixture"
        entry = dict(id=71, name="Fixture.2026.1080p" if site == "lemon" else "Fixture.2026.FLAC",
                     category=401, seeders=1, hr=0, hash=self.key, size=self.size, numfiles=len(self.files),
                     download_url="/download.php?downhash=fixture", promotion_info={"down_multiplier": 0})
        if parts.path == "/api/v1/torrents":
            return json.dumps(dict(ret=0, data=dict(data=[entry], meta=dict(last_page=1)))).encode()
        assert parts.path == "/api/v1/detail/71"
        return json.dumps(dict(ret=0, data=dict(data=entry))).encode()


def isolated():
    # Docker Desktop may also provide dormant virtual tunnel interfaces.
    if not __debug__ or not Path("/.dockerenv").exists() or any(
            p.name != "lo" and int((p / "flags").read_text(), 16) & 1
            for p in Path("/sys/class/net").iterdir() if p.is_dir()):
        raise RuntimeError("requires Docker --network none with Python assertions enabled")


def run(root, qb, seed, config, seed_port):
    isolated()
    assert qb.base == config["qb_url"] and qb.base != seed.base
    assert all(urlsplit(client.base).hostname == "127.0.0.1" for client in (qb, seed))
    store = Store(root / "manual-state")
    store.save_config(dict(config, save_path=str(root), api_key=""))
    app = Application(store, "isolated-test")
    app.sources.settings.baseline = root / "empty-baseline"
    movie = Release("lemon", {"Fixture.2026.1080p.mkv": secrets.token_bytes(17 * PIECE + 37)})
    album = Release("luna", {"CD1/01 开场.flac": secrets.token_bytes(7 * PIECE + 41),
                             "CD2/02 终曲.flac": secrets.token_bytes(8 * PIECE + 17),
                             "cover.jpg": secrets.token_bytes(1024)})
    for release, kind, canonical in [(movie, "movie", "测试电影"), (album, "music", "测试专辑")]:
        source, dest = root / ("seed-" + kind), root / ("download-" + kind)
        assert not dest.exists()
        key, site = release.key, release.site
        assert not seed.find(key) and not qb.find(key)
        for name, payload in release.files.items():
            path = source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(payload)
        seed.add(release.raw, str(source))
        wait_for(lambda: (seed.find(key) or {}).get("state") == "stalledUP", "manual seed not ready")
        app.sources.catalogs.get = release.get
        app.action("/api/sources/credentials", dict(site=site, credential="offline-fixture"))
        criteria = dict(kind=kind, query="Fixture", year="2026", canonical=canonical, order=[site], free=True)
        result = app.action("/api/sources/inspect", criteria)
        assert len(result["choices"]) == 1, result["steps"]
        pick = result["choices"][0]
        expected = {"测试电影 (2026).mkv": next(iter(movie.files.values()))} if kind == "movie" else album.files
        assert pick["audit"]["hash"] == key and pick["audit"]["matched"]
        assert pick["names"] == [n for n in expected if not n.endswith(".jpg")]
        assert not qb.find(key) and not dest.exists()
        request = dict(ticket=pick["ticket"], save_path=str(dest))
        if kind == "movie":
            assert pick["folder"] == "测试电影 (2026)"
            dest.mkdir()
            (dest / "existing.nfo").write_text("unchanged")
            dest = dest / pick["folder"]
        else:
            assert not pick["folder"]
        submitted = app.action("/api/sources/download", request)
        assert submitted["state"] in ("sent", "pending"), submitted

        def confirmed():
            app.manual.reconcile()
            job, = store.rows("SELECT * FROM manual_downloads WHERE hash=?", (key,))
            return job if job["state"] == "sent" else None

        job = wait_for(confirmed, "manual submission not confirmed")
        wait_for(lambda: qb.find(key)["state"] == "stalledDL", "manual download not ready")
        task = qb.find(key)
        assert task["downloaded"] == 0 and task["tags"] == job["tag"]
        assert task["save_path"] == job["actual_path"] == job["save_path"] == str(dest)
        assert {f["name"].removesuffix(".!qB") for f in qb.files(key)} == set(expected), job["message"]
        post(qb, "torrents/addPeers", hashes=key, peers=f"127.0.0.1:{seed_port}")
        wait_for(lambda: qb.find(key)["state"] in ("stalledUP", "uploading"), "manual transfer incomplete")
        wait_for(lambda: qb.find(key)["downloaded"] == seed.find(key)["uploaded"] == release.size,
                 "manual transfer byte counters did not settle")
        assert all(f["priority"] and f["progress"] == 1 for f in qb.files(key))
        assert {p.relative_to(dest).as_posix(): p.read_bytes() for p in dest.rglob("*") if p.is_file()} == expected
        if kind == "movie":
            assert (dest.parent / "existing.nfo").read_text() == "unchanged"
            assert not list(dest.parent.glob("*.mkv"))
        assert all((source / n).read_bytes() == data for n, data in release.files.items())
        try:
            app.action("/api/sources/download", request)
        except Problem:
            pass
        else:
            raise AssertionError("reused a spent download ticket")
        assert not app.action("/api/sources/inspect", criteria)["choices"]
        assert qb.find(key)["tags"] == task["tags"] and qb.find(key)["progress"] == 1
        print("PASS manual", site, kind, "bytes", release.size, "files", sorted(expected), flush=True)

    history = store.dashboard(with_sources=True)["history"]
    assert len(history) == 2 and all(row["source"] == "manual" and row["multi"] for row in history)
    assert {(row["source_site"], row["source_kind"], row["hash"]) for row in history} == {
        ("lemon", "movie", movie.key), ("luna", "music", album.key)}
    assert not store.rows("SELECT 1 FROM subscriptions")
