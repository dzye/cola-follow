"""Real transfers between two throwaway qBittorrent 5 profiles, with offline PT responses.

docker --context desktop-linux run --rm --network none --pull=never --cap-drop=ALL \
  --security-opt=no-new-privileges --entrypoint python3 \
  -v "$PWD/app:/test/app:ro" -v "$PWD/tests/integration:/test/checks:ro" \
  -w /test qbittorrentofficial/qbittorrent-nox:latest -B -m checks.source_qb
"""
import json
import secrets
import tempfile
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from app.server import Application
from app.source_registry import SITES
from app.state import Store

from .cleanup_qb import local_downloader, wait_for
from .pack_qb import PIECE, configure, post
from .source_manual_qb import Release, isolated, run as manual

SITES_IN_ORDER = ["bao", "nova", "lemon"]
PORT = 39101


class Catalog:
    """Emulate only HTTP responses, including two unrelated releases with identical numeric IDs."""
    def __init__(self):
        self.items = {site: {} for site in SITES_IN_ORDER}
        self.events = {}
        self.queries = []

    def publish(self, site, rid, numbers, *, name="Fixture", shared=False):
        group = "UB" if site == "bao" else "Second"
        title = f"{name}.2026.S01E{numbers[0]:02d}"
        if len(numbers) > 1:
            title += f"-E{numbers[-1]:02d}"
        title += f".1080p-{group}"
        files = {}
        for n in numbers:
            prefix = "Disc/Season 01/" if shared else ""
            path = f"{prefix}{name}.S01E{n:02d}.1080p-{group}.mkv"
            files[path] = secrets.token_bytes(6 * PIECE + (n * 701 if shared else 0))
        release = Release(site, files, title)
        entry = dict(id=rid, name=title, category=406 if site == "lemon" else 402,
                     seeders=2, hash=release.key, size=release.size, numfiles=len(files),
                     hr=0, promotion_info=dict(down_multiplier=0), download_url=f"/download.php?downhash=test-{rid}")
        self.items[site][rid] = entry, release
        return release

    def get(self, site, url, headers):
        parts = urlsplit(url)
        assert parts.hostname == SITES[site][1]
        if parts.path == "/torrentrss.php":
            item = self.events.get(site, "Old")
            return f"<rss><channel><item><guid>{item}</guid><title>{item}</title></item></channel></rss>".encode()
        if parts.path == "/download.php":
            assert not headers
            rid = int(parse_qs(parts.query)["downhash"][0].split("-")[1])
            return self.items[site][rid][1].raw
        assert headers["Authorization"] == "Bearer offline-fixture"
        if parts.path == "/api/v1/torrents":
            query = parse_qs(parts.query)["filter[title]"][0]
            self.queries.append(site)
            rows = [entry for entry, _ in self.items[site].values() if query in entry["name"]]
            data = dict(data=rows, meta=dict(last_page=1))
        else:
            assert parts.path.startswith("/api/v1/detail/")
            data = dict(data=self.items[site][int(parts.path.split("/")[-1])][0])
        return json.dumps(dict(ret=0, data=data)).encode()


def application(root, config, catalog):
    store = Store(root / "state")
    store.save_config(config)
    app = Application(store, "offline-test")
    app.sources.settings.baseline = root / "missing"
    app.sources.catalogs.get = catalog.get
    return app


def provision(app):
    for site in SITES_IN_ORDER:
        app.action("/api/sources/credentials", dict(site=site, credential="offline-fixture",
                   feeds={"bt": f"https://{SITES[site][1]}/torrentrss.php?test=1"}))
    plan = app.sources.settings.snapshot()[0]
    plan["profiles"]["tv"] = SITES_IN_ORDER
    app.action("/api/sources/save", plan)


def seed_files(root, seed, releases):
    for item in releases:
        source = root / "seeding" / item.key
        for name, payload in item.files.items():
            path = source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(payload)
        seed.add(item.raw, str(source))
    for item in releases:
        wait_for(lambda: (seed.find(item.key) or {}).get("state") == "stalledUP", "seed not ready")


def transfer(app, qb, seed, choices, title="统一片名"):
    """Check selected files and physical piece boundaries, never write on the receiving side."""
    assert not app.store.rows("SELECT * FROM source_pending"), app.store.rows(
        "SELECT label,state,selection_note FROM jobs WHERE state='pending'")
    checks = []
    for release, numbers in choices:
        key, files = release.key, release.files
        jobs = app.store.rows("SELECT * FROM jobs WHERE hash=? ORDER BY CAST(label AS INTEGER)", (key,))
        assert [int(row["label"]) for row in jobs] == numbers, app.store.rows("SELECT note FROM subscriptions")
        assert all(row["state"] == "sent" and row["source_site"] == release.site and row["name_checked"]
                   for row in jobs), jobs
        wait_for(lambda: qb.find(key)["state"] == "stalledDL", "recipient not running")
        task = qb.find(key)
        assert task["downloaded"] == 0 and task["tags"].startswith("colafollow-")
        dest = Path(task["save_path"])
        assert all(job["actual_path"] == str(dest) for job in jobs)
        rows = qb.files(key)
        assert len(rows) == len(files)
        offset, pieces, expected = 0, set(), {}
        for f, (original, payload) in zip(rows, files.items()):
            n = int(original.split("S01E")[-1].split(".")[0])
            if n in numbers:
                name = f"{title} - S01E{n:02d}.mkv"
                assert f["priority"] and f["name"].removesuffix(".!qB") == name, f
                assert not (dest / name).exists()
                expected[name] = payload
                pieces.update(range(offset // PIECE, (offset + len(payload) - 1) // PIECE + 1))
            else:
                assert f["priority"] == 0, f
            offset += len(payload)
        actual = sum(min(PIECE, offset - i * PIECE) for i in pieces)
        checks.append((release, numbers, dest, expected, actual))
        post(qb, "torrents/addPeers", hashes=key, peers=f"127.0.0.1:{PORT}")
    for release, numbers, dest, expected, actual in checks:
        key = release.key
        try:
            wait_for(lambda: qb.find(key)["state"] in ("stalledUP", "uploading"), "transfer did not complete", 45)
            wait_for(lambda: qb.find(key)["downloaded"] == seed.find(key)["uploaded"] == actual,
                     "piece byte counters did not settle")
        except TimeoutError:
            for client in (qb, seed):
                task = client.find(key)
                print("expected", actual, {k: task.get(k) for k in
                      ("state", "size", "progress", "downloaded", "uploaded", "num_seeds", "num_leechs")},
                      client.files(key), flush=True)
            raise
        assert qb.find(key)["progress"] == 1
        assert {f["name"] for f in qb.files(key) if f["priority"]} == set(expected)
        for name, data in expected.items():
            assert (dest / name).read_bytes() == data
        if len(release.files) > 1:
            assert {p.name for p in dest.rglob("*") if p.is_file() and p.suffix == ".mkv"} == set(expected)
        print("PASS", release.site, numbers, "selected bytes", sum(map(len, expected.values())),
              "wire payload", actual, "total", release.size, flush=True)


def series(root, qb, seed, config):
    catalog = Catalog()
    app = application(root, config, catalog)
    provision(app)
    dest = str(root / "episodes")
    # Start with actual files for E1/E3/E6 downloaded through the manual search path.
    existing = [(catalog.publish("lemon", 100 + n, [n]), [n]) for n in (1, 3, 6)]
    seed_files(root, seed, [release for release, _ in existing])
    ids = set()
    for release, numbers in existing:
        criteria = dict(query="Fixture", canonical="统一片名", year="2026", kind="tv", season=1,
                        quality="1080p", free=True, order=["lemon"], episodes=str(numbers[0]))
        result = app.action("/api/sources/inspect", criteria)
        pick, = result["choices"]
        assert pick["audit"]["hash"] == release.key and not qb.find(release.key)
        reply = app.action("/api/sources/download", dict(ticket=pick["ticket"], save_path=dest))
        ids.add(reply["subscription"])
    sid, = ids
    assert not app.store.current(sid)["active"]
    transfer(app, qb, seed, existing)
    saved = {n[0]: (Path(dest) / f"统一片名 - S01E{n[0]:02d}.mkv").read_bytes() for _, n in existing}
    app.action("/api/subscription", dict(id=sid, action="resume"))
    app.watches.cycle(1)
    assert not app.tracker.rss_due
    pack = catalog.publish("bao", 77, [1, 2, 3, 4], shared=True)
    single = catalog.publish("nova", 77, [5])
    seed_files(root, seed, [pack, single])
    catalog.queries.clear()
    app.tracker.cycle(config)
    note = app.store.current(sid)["note"]
    print("periodic", catalog.queries, note, flush=True)
    assert catalog.queries == SITES_IN_ORDER and "待补第 7 集" in note
    transfer(app, qb, seed, [(pack, [2, 4]), (single, [5])])
    assert app.store.covered(app.store.current(sid)) == set(range(1, 7))
    for n, payload in saved.items():
        assert (Path(dest) / f"统一片名 - S01E{n:02d}.mkv").read_bytes() == payload
    # A low-priority RSS event must still try the high-priority station first.
    app = application(root, config, catalog)
    catalog.queries.clear()
    latest = catalog.publish("bao", 78, [7])
    catalog.publish("nova", 78, [7])
    seed_files(root, seed, [latest])
    catalog.events["nova"] = "Fixture S01E07"
    app.watches.cycle(90001)
    assert app.tracker.rss_due == {sid}
    app.tracker.cycle(config, only=app.tracker.rss_due)
    assert catalog.queries == ["bao"], catalog.queries
    transfer(app, qb, seed, [(latest, [7])])

    def ready():
        sub, = app.dashboard()["subscriptions"]
        return sub if sub["downloaded_episodes"] == list(range(1, 8)) else None

    wait_for(ready, "dashboard did not count all downloaded episodes", 30)
    before = qb.find_many()
    app.tracker.cycle(config)
    assert len(app.store.rows("SELECT * FROM jobs")) == 7
    assert not app.store.rows("SELECT * FROM source_pending")
    assert set(qb.find_many()) == set(before)
    assert all(qb.find(item.key)["progress"] == 1 for item in [pack, single, latest])
    app.action("/api/subscription", dict(id=sid, action="pause"))
    catalog.queries.clear()
    app.tracker.cycle(config)
    assert not catalog.queries
    print("PASS original files intact, restart, RSS priority, dashboard 1-7, no duplicates, pause", flush=True)


def long_season(root, qb, seed, config):
    catalog = Catalog()
    app = application(root, config, catalog)
    provision(app)
    release = catalog.publish("bao", 81, list(range(1, 33)), name="Archive")
    seed_files(root, seed, [release])
    sid = app.action("/api/sources/subscribe", dict(
        kind="tv", query="Archive", canonical="长合集", year="2026", season=1, start=2, quality="1080p",
        free=True, save_path=str(root / "season")))["id"]
    app.tracker.cycle(config)
    wanted = list(range(2, 33))
    assert app.store.covered(app.store.current(sid)) == set(wanted), app.store.current(sid)["note"]
    assert catalog.queries == ["bao"]
    transfer(app, qb, seed, [(release, wanted)], "长合集")
    app.tracker.cycle(config)
    assert len(app.store.rows("SELECT id FROM jobs")) == len(wanted)
    assert qb.files(release.key)[0]["priority"] == 0
    print("PASS 31 requested episodes in a 32-episode season, one task, no missing middle episode", flush=True)


def main():
    isolated()
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        with local_downloader(root / "recipient") as (qb, cfg), local_downloader(root / "source") as (seed, _):
            config = dict(cfg, api_key="", interval=15)
            configure(seed, PORT)
            configure(qb, PORT + 1, temporary=True)
            for client in (seed, qb):
                post(client, "app/setPreferences", json=json.dumps(dict(queueing_enabled=False)))
                assert not json.loads(client.call("app/preferences"))["queueing_enabled"]
            series(root, qb, seed, config)
            long_season(root / "long", qb, seed, config)
            manual(root, qb, seed, config, PORT)
            print("PASS isolated multi-site transfers", flush=True)


if __name__ == "__main__":
    main()
