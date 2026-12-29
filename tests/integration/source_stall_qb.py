"""Real local qB transfers and a one-minute stall, then accelerated six-hour cooldowns.

Run python3 tests/integration/wxpush.py --stall for the production defaults with
accelerated policy time, plus the real WXPush relay and simulated WeChat API.

docker --context desktop-linux run --rm --network none --pull=never --cap-drop=ALL \
  --security-opt=no-new-privileges --entrypoint python3 \
  -v "$PWD/app:/test/app:ro" -v "$PWD/tests/integration:/test/checks:ro" \
  -w /test qbittorrentofficial/qbittorrent-nox:latest -B -m checks.source_stall_qb
"""
import json
import os
import tempfile
import time
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from app.clients import QB

from .cleanup_qb import local_downloader, wait_for
from .pack_qb import configure, post
from .source_qb import PORT, Catalog, application, isolated, provision, seed_files, transfer


def half_transfer(root, qb, seed, release):
    # Give the other peer only half the valid pieces. Nothing writes directly to
    # the receiving directory, and no assumptions about loopback speed are needed.
    (name, data), = release.files.items()
    size = len(data) // 2
    source = root / "incomplete-peer"
    source.mkdir()
    (source / name).write_bytes(data[:size] + bytes(size))
    key = release.key
    seed.add(release.raw, str(source))
    wait_for(lambda: (seed.find(key) or {}).get("progress") == .5, "partial peer not ready")
    post(qb, "torrents/addPeers", hashes=key, peers=f"127.0.0.1:{PORT}")
    wait_for(lambda: qb.find(key)["progress"] == .5 and
             qb.find(key)["downloaded"] == seed.find(key)["uploaded"] == size,
             "partial transfer did not settle", 45)
    seed.stop(key)

    def disconnected():
        row = qb.find(key)
        return (row["state"] == "stalledDL" and row["progress"] == .5 and
                row["num_seeds"] == row["num_leechs"] == row["dlspeed"] == 0)

    wait_for(disconnected, "partial transfer did not stall", 45)
    print("PASS partial transfer stalled at", size, "bytes", flush=True)


def run(root, qb, seed, config):
    catalog = Catalog()
    app = application(root, config, catalog)
    provision(app)
    plan = app.sources.settings.snapshot()[0]
    # Give the fourth offline catalog a synthetic TV category. This makes the cap
    # distinguishable from simply exhausting the list of eligible candidates.
    catalog.items["luna"] = {}
    fourth = dict(app.sources.settings.registry.entries["luna"], categories={"402": "tv", "401": "music"})
    app.action("/api/sources/define", dict(revision=plan["revision"], bundle=dict(schema=1, sites=[fourth])))
    app.action("/api/sources/credentials", dict(site="luna", credential="offline-fixture"))
    plan = app.sources.settings.snapshot()[0]
    defaults = os.environ.get("COLA_TEST_STALL_DEFAULTS") == "1"
    assert [plan[k] for k in ("stall_minutes", "stall_checks", "switch_limit", "switch_cooldown_hours")] == [60, 3, 2, 6]
    if not defaults:
        app.action("/api/sources/save", dict(plan, stall_minutes=1))
    # No sender loop is started. Optionally dispatch once to the loopback test server.
    app.action("/api/notifications/save", dict(enabled=True, events=["replacement_failed"],
               url="http://127.0.0.1:3939", token="fake-api-token-for-testing", hide_title=True))
    # The subscription deliberately swaps the second and third stations of the TV profile.
    sid = app.action("/api/sources/subscribe", dict(
        kind="tv", query="Fixture", canonical="统一片名", year="2026", season=1, start=1,
        quality="1080p", order=["bao", "lemon", "nova", "luna"], free=True, save_path=str(root / "shows")))["id"]
    groups = [[1], [2], [3], [4, 5]]
    primary = [catalog.publish("bao", 70 + ns[0], ns, shared=len(ns) > 1) for ns in groups]
    complete, partial, single, pack = primary
    app.tracker.cycle(config)
    assert catalog.queries == ["bao"], app.store.current(sid)["note"]
    # The metadata budget is four items per site per scan. Publish item five on
    # the next scan, then explicitly start a fresh observation window.
    restricted = catalog.publish("bao", 76, [6])
    catalog.items["bao"][76][0]["hr"] = 1
    app.tracker.cycle(config)
    assert catalog.queries == ["bao", "bao"], app.store.current(sid)["note"]
    for action in ("pause", "resume"):
        app.action("/api/subscription", dict(id=sid, action=action))
    for release in [*primary, restricted]:
        wait_for(lambda: (qb.find(release.key) or {}).get("state") == "stalledDL", "initial add failed")
    seed_files(root, seed, [complete])
    transfer(app, qb, seed, [(complete, [1])])
    half_transfer(root, qb, seed, partial)

    # Reuse identical source IDs across all stations. Only the hashes identify the actual tasks.
    fallback = [catalog.publish("lemon", 70 + ns[0], ns, shared=len(ns) > 1) for ns in groups]
    restricted_alternative = catalog.publish("lemon", 76, [6])
    next_single, waiting_pack = fallback[2:]
    last_pack = catalog.publish("nova", 74, groups[3], shared=True)
    unused_pack = catalog.publish("luna", 74, groups[3], shared=True)
    seed_files(root, seed, [next_single, last_pack])
    old = {r.key: qb.find(r.key) for r in [*primary, restricted]}
    assert all(old[r.key]["downloaded"] == old[r.key]["uploaded"] == 0 for r in (single, pack, restricted))
    protected = {complete.key, partial.key, restricted.key}
    stopped, forbidden = [], []
    call = QB.call

    def observed(client, route, data=None, content_type=None):
        # Pass the actual requests through. Detect even a transient stop/resume
        # that would not show up in a final snapshot of the protected tasks.
        if data is not None and client.base == qb.base and route != "torrents/add":
            params = parse_qs(data.decode())
            h = (params.get("hashes") or params.get("hash") or [""])[0]
            if (route == "torrents/addPeers" and client is qb
                    and h in {next_single.key, last_pack.key} and params.get("peers") == [f"127.0.0.1:{PORT}"]):
                return call(client, route, data, content_type)
            if (route not in {"torrents/start", "torrents/stop", "torrents/renameFile", "torrents/filePrio"}
                    or not h or h == "all" or not protected.isdisjoint(h.split("|"))):
                # Tracker.cycle records exceptions as scan failures. Keep a separate
                # assertion outside that boundary so even an attempted write fails.
                forbidden.append(route)
                raise AssertionError(route)
            if route == "torrents/stop":
                stopped.append(h)
        return call(client, route, data, content_type)

    def tasks():
        return {r["hash"] for r in qb.all_for_cleanup()}

    def alerts():
        return app.store.rows("SELECT id,title,content,status,attempts FROM notification_outbox ORDER BY id")

    def scan(at):
        # Only the failover policy's clock is accelerated. Both qB clients,
        # their byte counters and the store use normal time.
        with patch("app.source_stall.now", return_value=at):
            app.tracker.cycle(config)
        sub = app.store.current(sid)
        assert not sub["failed"], sub["note"]
        assert not forbidden, forbidden

    with patch.object(QB, "call", observed):
        if defaults:
            start = int(time.time())
            for offset in (0, 900, 1800, 2700, 3599):
                scan(start + offset)
                assert not stopped and tasks() == set(old) and not alerts()
            print("PASS default policy did not switch before 60 minutes", flush=True)
            app = application(root, config, catalog)
            before = after = start + 3600
            scan(after)
        else:
            app.tracker.cycle(config)
            start = time.monotonic()
            time.sleep(30)
            app.tracker.cycle(config)
            assert not forbidden and not stopped and tasks() == set(old)
            print("PASS no early switch after 30 seconds", flush=True)
            app = application(root, config, catalog)
            time.sleep(max(0, start + 62 - time.monotonic()))
            before = time.time()
            app.tracker.cycle(config)
            after = time.time()
        print("stall scan", app.store.current(sid)["note"], flush=True)
        assert sorted(stopped) == sorted([single.key, pack.key]), stopped
        expected = set(old) | {r.key for r in fallback[2:]}
        assert tasks() == expected, app.store.current(sid)["note"]
        for original, replacement, ns in zip(primary[2:], fallback[2:], groups[2:]):
            task, new = qb.find(original.key), qb.find(replacement.key)
            assert task["state"] == "stoppedDL" and task["downloaded"] == 0
            assert task["tags"] == old[original.key]["tags"] != new["tags"]
            assert task["save_path"] == old[original.key]["save_path"] != new["save_path"]
            assert Path(new["save_path"]).is_relative_to(root / "shows")
            assert all(new[k] == -1 for k in ("ratio_limit", "seeding_time_limit", "inactive_seeding_time_limit"))
            prior = app.store.rows("SELECT state,label FROM jobs WHERE hash=? ORDER BY label", (original.key,))
            assert [(j["state"], int(j["label"])) for j in prior] == [("superseded", n) for n in ns], prior
        transfer(app, qb, seed, [(next_single, groups[2])])
        protected.add(next_single.key)
        wait_for(lambda: qb.find(waiting_pack.key)["state"] == "stalledDL", "second station not stalled")
        assert not alerts()
        cooldown = 6 * 3600
        # Keep sampling every 15 minutes. Check the boundary just before the
        # earliest possible switch timestamp, then beyond its latest possible time.
        for offset in range(0, cooldown, 900):
            scan(after + offset)
            assert tasks() == expected and len(stopped) == 2 and not alerts()
        scan(before + cooldown - 1)
        assert tasks() == expected and len(stopped) == 2 and not alerts()
        print("PASS six-hour cooldown blocked the second switch", flush=True)
        app = application(root, config, catalog)
        second = after + cooldown + 1
        scan(second)
        expected.add(last_pack.key)
        assert tasks() == expected and len(stopped) == 3 and stopped[-1] == waiting_pack.key
        prior = qb.find(waiting_pack.key)
        assert prior["state"] == "stoppedDL" and prior["downloaded"] == prior["uploaded"] == 0
        assert prior["save_path"] != qb.find(last_pack.key)["save_path"]
        notice, = alerts()
        body = notice["title"] + notice["content"]
        assert "上限" in body and notice["status"] == "待发送" and notice["attempts"] == 0
        assert all(value not in body for value in ("统一片名", "offline-fixture", "fake-api-token-for-testing", last_pack.key))
        print("PASS second switch at six hours and one queued pack alert", flush=True)

        # Keep the final pack stalled beyond another cooldown. A valid fourth
        # candidate remains available, including across an application restart.
        app = application(root, config, catalog)
        wait_for(lambda: qb.find(last_pack.key)["state"] == "stalledDL", "third station not stalled")
        for offset in range(0, cooldown + 901, 900):
            scan(second + offset)
            assert tasks() == expected and len(stopped) == 3 and alerts() == [notice]
        # A read-only check proves that station four really qualifies for this pack.
        candidate = app.flow.alternative(app.store.current(sid), qb, set(groups[3]), ["luna"], "免费", last_pack.size)
        assert candidate and candidate[1] == unused_pack.raw
        assert qb.find(unused_pack.key) is None
        transfer(app, qb, seed, [(last_pack, groups[3])])
        protected.add(last_pack.key)
        scan(second + cooldown + 1800)
        assert not forbidden, forbidden
        assert tasks() == expected and len(stopped) == 3 and alerts() == [notice]
        print("PASS cap survived restart, no fourth job, no duplicate notification", flush=True)
        assert app.store.covered(app.store.current(sid)) == set(range(1, 7))
        assert not app.store.rows("SELECT 1 FROM source_pending")
        for release in (complete, partial, restricted):
            task = qb.find(release.key)
            assert all(task[k] == old[release.key][k] for k in
                       ("tags", "save_path", "added_on", "downloaded", "progress", "state"))
        assert qb.find(complete.key)["state"] in ("stalledUP", "uploading")
        assert qb.find(partial.key)["state"] == "stalledDL"
        assert qb.find(restricted_alternative.key) is None
        assert "H&R" in app.store.rows("SELECT selection_note FROM jobs WHERE hash=?", (restricted.key,))[0]["selection_note"]
        print("PASS freeleech H&R item preserved at zero bytes with another source available", flush=True)
        assert (root / "shows" / "统一片名 - S01E01.mkv").read_bytes() == next(iter(complete.files.values()))
        if os.environ.get("COLA_TEST_WXPUSH") == "1":
            assert app.notifications.deliver_one()
            delivered, = alerts()
            assert delivered["status"] == "已受理" and delivered["attempts"] == 1, delivered["status"]
            assert not app.notifications.deliver_one()
            print("PASS one switch-limit alert accepted by loopback WXPush", flush=True)
    print("PASS subscription priority, restart, single and pack fallback, partial and seeding tasks preserved",
          flush=True)


def main():
    isolated()
    with tempfile.TemporaryDirectory(dir="/tmp") as folder:
        root = Path(folder)
        with local_downloader(root / "recipient") as (qb, cfg), local_downloader(root / "source") as (seed, _):
            assert qb.base == cfg["qb_url"] and qb.base != seed.base
            for client, port in ((seed, PORT), (qb, PORT + 1)):
                assert urlsplit(client.base).hostname == "127.0.0.1"
                configure(client, port, temporary=client is qb)
                post(client, "app/setPreferences", json=json.dumps(dict(queueing_enabled=False)))
                assert not json.loads(client.call("app/preferences"))["queueing_enabled"]
            run(root, qb, seed, dict(cfg, api_key="", interval=15))


if __name__ == "__main__":
    main()
