"""Inside the disconnected container only. All bytes are generated in memory."""

import hashlib
import http.cookiejar
import json
import secrets
import socket
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib import error, parse, request

import uvicorn

from cola2.api import build
from cola2.connectors import Hub
from cola2.legacy.metainfo import torrent_digest
from cola2.legacy.source_clients import Catalogs


def enc(x):
    if isinstance(x, int):
        return b"i" + str(x).encode() + b"e"
    if isinstance(x, list):
        return b"l" + b"".join(enc(v) for v in x) + b"e"
    if isinstance(x, dict):
        return b"d" + b"".join(enc(k) + enc(v) for k, v in sorted(x.items())) + b"e"
    return str(len(x)).encode() + b":" + x


piece = 16384
payload = secrets.token_bytes(piece * 64 + 123)
release = "Harbor.S01E08.1080p"
layout = (
    {
        b"name": b"Harbor.S01",
        b"files": [{b"path": [(release + ".mkv").encode()], b"length": len(payload)}],
    }
    if globals().get("DUAL", False)
    else {b"name": (release + ".mkv").encode(), b"length": len(payload)}
)
handoff = globals().get("HANDOFF", False)
pack = globals().get("PACK", False)
wanted = payload[:-123] if pack else payload
if pack:
    release = "Harbor.S01E08-E10.1080p"
    layout = {
        b"name": b"Harbor.S01",
        b"files": [
            {
                b"path": [f"Harbor.S01E{ep:02d}.1080p.mkv".encode()],
                b"length": piece * 32 if ep != 10 else 123,
            }
            for ep in (8, 9, 10)
        ],
    }
raw = enc(
    {
        b"announce": b"http://harbor.example.org:19888/announce",
        b"info": {
            **layout,
            b"piece length": piece,
            b"private": 1,
            b"pieces": b"".join(
                hashlib.sha1(payload[i : i + piece]).digest()
                for i in range(0, len(payload), piece)
            ),
        },
    }
)
info = torrent_digest(raw)
counts = dict(announce=0, peer=0, bytes_sent=0, adds=0)


class Tracker(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if not self.path.startswith(("/announce?", "/idle?")):
            self.send_error(404)
            return
        counts["announce"] += 1
        body = enc(
            {
                b"interval": 30,
                b"complete": 1,
                b"incomplete": 1,
                b"peers": socket.inet_aton("127.0.0.1") + struct.pack("!H", 19777),
            }
        )
        if "/idle?" in self.path:
            body = enc(
                {b"interval": 30, b"complete": 0, b"incomplete": 1, b"peers": b""}
            )
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


content = {bytes.fromhex(info): payload}


def seed(sock):
    # Minimal loopback seeder for the randomly generated private torrent only.
    while True:
        conn, _ = sock.accept()
        with conn:
            conn.settimeout(15)
            stream = conn.makefile("rb")
            try:
                greeting = stream.read(68)
                key = greeting[28:48]
                if key not in content:
                    continue
                stream_bytes = content[key]
                counts["peer"] += 1
                conn.sendall(greeting[:20] + bytes(8) + key + secrets.token_bytes(20))

                def send(msg):
                    conn.sendall(struct.pack("!I", len(msg)) + msg)

                send(
                    b"\x05"
                    + (b"\xff" * 8 if len(stream_bytes) > piece else b"")
                    + b"\x80"
                )
                send(b"\x01")
                while True:
                    size = struct.unpack("!I", stream.read(4))[0]
                    if size > 65536:
                        break
                    msg = stream.read(size)
                    if msg[:1] == b"\x06":
                        index, offset, length = struct.unpack("!III", msg[1:])
                        begin = index * piece + offset
                        assert length <= piece and begin + length <= len(stream_bytes)
                        send(b"\x07" + msg[1:9] + stream_bytes[begin : begin + length])
                        counts["bytes_sent"] += length
            except (OSError, struct.error):
                pass
            finally:
                stream.close()


def fixture(client, key, url, headers):
    assert key == "harbor" and parse.urlsplit(url).hostname == "harbor.example.org"
    path = parse.urlsplit(url).path
    if path == "/download.php":
        return raw
    item = dict(
        id=8,
        category=402,
        name=release,
        hash=info,
        size=len(payload),
        numfiles=3 if pack else 1,
        seeders=1,
        hr=0,
        promotion_info={"down_multiplier": 0},
    )
    assert path in ("/api/v1/torrents", "/api/v1/detail/8")
    data = (
        [item]
        if path.endswith("/torrents")
        else dict(
            item, download_url="https://harbor.example.org/download.php?downhash=8"
        )
    )
    return json.dumps(
        dict(ret=0, data=dict(data=data, meta=dict(last_page=1)))
    ).encode()


origin = "http://127.0.0.1:18779"


def browser():
    opener = request.build_opener(
        request.ProxyHandler({}),
        request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
    )

    def call(path, body=None, key=None, expect=200, method=None, rev=None):
        headers = {
            "Origin": origin,
            "X-Cola-Request": "v2",
            "Content-Type": "application/json",
        }
        if rev:
            headers["If-Match"] = str(rev)
        if key:
            headers["Idempotency-Key"] = key
        req = request.Request(
            origin + "/api/v2/" + path,
            None if body is None else json.dumps(body).encode(),
            headers,
            method=method,
        )
        try:
            r = opener.open(req, timeout=15)
        except error.HTTPError as e:
            r = e
        with r:
            data = json.load(r)
            assert r.status == expect, (
                path,
                r.status,
                data.get("code"),
                data.get("message"),
            )
            return data

    return call


def flow(hub, root, dual):
    admin, member = browser(), browser()
    pw = secrets.token_urlsafe(22)
    user = dict(username="Owner", password=pw)
    admin(
        "bootstrap/claim",
        dict(user, code=(root / "setup-code").read_text().strip()),
        expect=201,
    )
    admin("sessions", user)
    admin(
        "admin/sites",
        dict(
            id="harbor",
            label="Harbor",
            domain="harbor.example.org",
            adapter="nexusphp",
            category=402,
            kind="tv",
            priority=1,
            enabled=True,
            members=True,
            follow=True,
            handoff=handoff,
            packs="partial" if pack else "off",
        ),
        expect=201,
    )
    code = admin("admin/users", dict(username="reader"), expect=201)["code"]
    member("activations/redeem", dict(code=code, password=pw))
    member("sessions", dict(username="reader", password=pw))

    nested = globals().get("MAINTENANCE") in ("shared-single", "shared-pack")
    if nested:
        import os

        os.environ.update(
            COLA2_BROWSE_ROOT="/tmp/receive", COLA2_BROWSE_QB_ROOT="/tmp/receive"
        )
        Path("/tmp/receive/Series").mkdir()
        probe = admin(
            "admin/connections/qb",
            dict(
                action="test",
                instance="lab",
                qb_url=hub.qb.base,
                qb_user=hub.qb.user,
                qb_pass=hub.qb.password,
                directory=hub.path,
            ),
            rev="0",
        )
        assert "qBittorrent" in probe["message"]
        admin(
            "admin/destinations",
            dict(label="Series", path="/tmp/receive/Series", members=True),
        )
        (destination,) = admin("destinations")["items"]

    def submit(api, action, request_key="lab-request-08"):
        item = api(
            "searches", dict(query="Harbor", sites=["harbor"], revisions={"harbor": 1})
        )["items"][0]
        ticket = api("resource-verifications", dict(work=item["id"]))
        assert not ticket["sample"]
        body = dict(verificationId=ticket["verificationId"], episode=8)
        if nested and api is admin:
            body["destination"] = {k: destination[k] for k in ("id", "revision")}
        if pack:
            assert ticket["episodes"] == [8, 9, 10] and ticket["partial"]
            body["episodes"] = [8, 9]
        row = api("me/" + action, body, request_key)
        again = api("me/" + action, body, request_key)
        assert row["id"] == again["id"]
        return row["id"]

    if globals().get("MAINTENANCE"):
        return exercise_maintenance(hub, root, admin, member, submit)
    rid = submit(admin, "subscriptions" if dual else "deliveries")
    assert member("me/records")["total"] == 0
    member("me/records/" + rid, expect=404)
    mid = submit(member, "subscriptions")
    assert mid != rid
    for _ in range(80):
        row = admin("me/records/" + rid + "/reconcile", {})
        if row.get("progress") == 1:
            break
        time.sleep(0.4)
    job = hub.qb.find(info)
    if not job or row.get("progress") != 1:
        print(
            counts,
            row.get("state"),
            row.get("progress"),
            job and job["state"],
            job and job["progress"],
        )
        print(json.loads(hub.qb.call("torrents/trackers?hash=" + info))[-1].get("msg"))
        raise RuntimeError("transfer incomplete")
    # qB serves file and torrent status on separate refresh cycles.
    initial = {k: job[k] for k in ("progress", "downloaded", "state")}
    for _ in range(40):
        if job["progress"] == 1 and job["downloaded"] >= len(wanted):
            break
        time.sleep(0.25)
        job = hub.qb.find(info)
    assert job["progress"] == 1 and job["downloaded"] >= len(wanted), (
        initial,
        job["progress"],
        job["downloaded"],
        job["state"],
        counts,
    )
    assert counts["adds"] == 1 and len(hub.qb.find_many()) == 1
    assert counts["bytes_sent"] >= len(wanted)
    if pack:
        files = hub.qb.files(info)
        assert len(files) == 3 and sorted(
            (f["priority"] > 0, f["progress"]) for f in files
        ) == [(False, 0), (True, 1), (True, 1)], files
        assert job["size"] == len(wanted)
    for api, key in [(admin, rid), (member, mid)]:
        assert api("me/records")["total"] == (2 if pack else 1)
        out = api("me/records/" + key + "/reconcile", {})
        assert out["state"] == "accepted" and out["progress"] == 1
    assert (
        admin("me/subscriptions")["total"] == int(dual)
        and member("me/subscriptions")["total"] == 1
    )
    return [(admin, rid), (member, mid)], dict(
        directory_wrapper=dual,
        subscriptions=1 + int(dual),
        **counts,
        size=len(payload),
        qb_version=hub.qb.call("app/version").decode(),
        qb_downloaded=job["downloaded"],
        qb_progress=job["progress"],
        first_torrent_snapshot=initial,
        physical_tasks=1,
        personal_records=4 if pack else 2,
        selected_bytes=len(wanted),
        skipped=1 if pack else 0,
        other_record_status=404,
        replays=2,
        expected_sha256=hashlib.sha256(wanted).hexdigest(),
    )


def exercise_switch(api, member, hub):
    from cola2.switching import idle

    sheets = {}
    for name in ("harbor", "haven"):
        media = secrets.token_bytes(piece)
        action = "announce" if name == "haven" else "idle"
        seed = enc(
            {
                b"announce": f"http://{name}.example.org:19888/{action}".encode(),
                b"info": {
                    b"name": name.encode(),
                    b"private": 1,
                    b"piece length": piece,
                    b"pieces": hashlib.sha1(media).digest(),
                    b"files": [
                        {
                            b"path": [f"Harbor.S01E{ep}.1080p.mkv".encode()],
                            b"length": piece // 2,
                        }
                        for ep in [11, 12]
                    ],
                },
            }
        )
        sheets[name] = seed, torrent_digest(seed)
        if name == "haven":
            content[bytes.fromhex(sheets[name][1])] = media

    def follow_fixture(client, key, url, headers):
        host = key + ".example.org"
        parts = parse.urlsplit(url)
        assert parts.hostname == host
        seed, digest = sheets[key]
        if parts.path == "/download.php":
            return seed
        item = dict(
            id=11,
            category=402,
            name="Harbor.S01E11-E12.1080p",
            hash=digest,
            size=piece,
            numfiles=2,
            seeders=1,
            hr=0,
            promotion_info={"down_multiplier": 0},
        )
        data = (
            [item]
            if parts.path.endswith("/torrents")
            else dict(item, download_url=f"https://{host}/download.php?downhash=11")
        )
        return json.dumps(
            dict(ret=0, data=dict(data=data, meta=dict(last_page=1)))
        ).encode()

    api(
        "admin/sites",
        dict(
            id="haven",
            label="Haven",
            domain="haven.example.org",
            adapter="nexusphp",
            category=402,
            kind="tv",
            priority=2,
            enabled=True,
            members=True,
            follow=True,
            packs="partial",
            handoff=True,
        ),
        expect=201,
    )
    limits = api(
        "admin/protection",
        dict(minimum=1, minutes=1, observations=2, limit_count=2, cooldown=6),
        method="PATCH",
        rev=1,
    )
    sub = api("me/subscriptions")["items"][0]
    path = "me/subscriptions/" + sub["id"]
    api(
        path,
        dict(
            start=8,
            automatic=True,
            switch=True,
            interval=15,
            sources={"harbor": 1, "haven": 1},
        ),
        method="PATCH",
        rev=1,
    )
    before = api("admin/protection/inspect", {})
    healthy = next(r["healthy"] for r in before["items"] if r["id"] == "harbor")
    assert healthy == 0, before
    old = sheets["harbor"][1]
    new = sheets["haven"][1]
    with patch.object(Catalogs, "get", follow_fixture):
        initial = api(path + "/check", {}, rev=2)
        assert initial["added"] == 2, initial
        for i in range(40):
            if idle(hub.qb.find(old)):
                break
            time.sleep(0.3)
        else:
            raise AssertionError(
                {
                    k: v
                    for k, v in hub.qb.find(old).items()
                    if isinstance(v, (int, float)) or k == "state"
                }
            )
        api(path + "/check", {}, rev=2)
        assert not hub.qb.find(new)
        # Advance only the sampling clock. HTTP, qB and all command receipts are real.
        with patch("cola2.switching.now", return_value=int(time.time()) + 65):
            blocked = api(path + "/check", {}, rev=2)
        assert "做种数不足" in blocked["summary"], blocked
        assert not hub.qb.find(new) and idle(hub.qb.find(old))
        api(
            "admin/protection",
            dict(minimum=0, minutes=1, observations=2, limit_count=2, cooldown=6),
            method="PATCH",
            rev=limits["revision"],
        )
        api(path + "/check", {}, rev=2)
        with patch("cola2.switching.now", return_value=int(time.time()) + 65):
            changed = api(path + "/check", {}, rev=2)
        personal = [api("me/records/" + r["id"]) for r in api("me/records")["items"]]
        assert "已跨站换源" in changed["summary"], (
            changed,
            [(r["note"], r["phase"]) for r in personal],
        )
        assert [r["site"] for r in personal if r["episode"] > 10] == ["Haven", "Haven"]
        assert member("me/records")["total"] == 2
        assert (
            hub.qb.find(old)["state"] == "stoppedDL"
            and hub.qb.find(old)["downloaded"] == 0
        )
        for _ in range(90):
            replacement = hub.qb.find(new)
            if replacement["progress"] == 1 and replacement["downloaded"] >= piece:
                break
            time.sleep(0.4)
        assert replacement["progress"] == 1 and replacement["downloaded"] >= piece, (
            replacement["progress"],
            replacement["downloaded"],
            counts,
        )
        assert counts["bytes_sent"] >= len(wanted) + piece
        ref = next(r for r in personal if r["episode"] == 11)
        api("me/records/" + ref["id"] + "/reconcile", {})
        completed = [
            api("me/records/" + r["id"])
            for r in api("me/records")["items"]
            if r["episode"] > 10
        ]
        assert len(completed) == 2 and all(
            r["progress"] == 1 and r["history"][0]["hits"] >= 2 for r in completed
        )
        assert hub.qb.find(info)["progress"] == 1
        assert counts["adds"] == 3
        for _ in range(20):
            after = api("admin/protection/inspect", {})
            by_site = {r["id"]: r["healthy"] for r in after["items"]}
            if by_site.get("haven") == 1:
                break
            time.sleep(0.25)
        assert by_site["harbor"] == 0 and by_site["haven"] == 1, after
        return dict(
            peer_bytes_total=counts["bytes_sent"],
            replacement_sha256=hashlib.sha256(content[bytes.fromhex(new)]).hexdigest(),
            replacement_progress=hub.qb.find(new)["progress"],
            replacement_downloaded=hub.qb.find(new)["downloaded"],
            healthy_before=healthy,
            blocked_at_minimum_one=True,
            healthy_after=by_site,
            original_preserved=True,
            previous=hub.qb.find(old)["state"],
            replacement=hub.qb.find(new)["state"],
            episodes=[11, 12],
            tasks_after=len(hub.qb.find_many()),
            adds_total=counts["adds"],
            sampling_clock_offset=65,
            member_records=2,
        )


def reclaim_shared(db, hub, admin, member, submit, rid, videos):
    from cola2 import cleanup

    root = "admin/reclaim"
    admin("me/records/" + rid + "/reconcile", {})
    submit(member, "subscriptions")
    member(root, expect=403)

    def leave(api):
        (sub,) = api("me/subscriptions")["items"]
        api("me/subscriptions/" + sub["id"], method="DELETE", rev=sub["revision"])
        for row in api("me/records")["items"]:
            api("me/records/" + row["id"], method="DELETE")

    leave(admin)
    assert not admin(root)["items"]
    leave(member)
    (item,) = admin(root)["items"]
    assert (
        item["size"] == len(wanted)
        and item["allocated"] > 0
        and "做种中" in item["status"]
        and not item["reason"]
    ), item["reason"]
    path = root + "/" + item["id"] + "/"
    member(path + "preview", {}, expect=403)

    def protection(minimum):
        old = admin("admin/protection")
        body = {
            k: old[k] for k in ("minutes", "observations", "limit_count", "cooldown")
        }
        admin(
            "admin/protection",
            dict(body, minimum=minimum),
            method="PATCH",
            rev=old["revision"],
        )

    def preview():
        p = admin(path + "preview", {})
        assert p["size"] == len(wanted) and p["files"] == len(videos)
        assert p["healthyAfter"] == p["minimum"] == 0
        return dict(preview=p["preview"], expires=p["expires"])

    protection(1)
    assert "下限" in admin(path + "preview", {}, expect=409)["message"]
    protection(0)
    stale = preview()
    submit(member, "subscriptions", "rejoin-shared")
    assert not admin(root)["items"]
    admin(path + "confirm", stale, expect=409)
    leave(member)
    admin(path + "confirm", stale, expect=412)
    confirm = preview()
    member(path + "confirm", confirm, expect=403)
    assert b"".join(f.read_bytes() for f in videos) == wanted and hub.qb.find(info)
    assert counts.get("destructive_calls", 0) == 0
    admin(path + "confirm", confirm)
    for _ in range(40):
        cleanup.tick(db, hub)
        if not admin(root)["items"]:
            break
        time.sleep(0.25)
    assert not admin(root)["items"]
    assert not hub.qb.find(info) and all(not f.exists() for f in videos)
    admin(path + "confirm", confirm, expect=409)
    assert counts["destructive_calls"] == 1 and counts["adds"] == 1
    (event,) = admin("system/tasks?kind=reclaim&view=history")["items"]
    assert event["status"] == "success" and str(len(wanted)) in event["summary"]
    assert not member("me/tasks?kind=reclaim")["total"]
    with db.transaction() as con:
        assert (
            con.execute(
                "SELECT count(*) FROM records WHERE cleaned IS NULL"
            ).fetchone()[0]
            == 0
        )
        assert con.execute("SELECT count(*) FROM claims").fetchone()[0] == len(videos)
        assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert not con.execute("PRAGMA foreign_key_check").fetchall()
    return dict(
        confirmed=True,
        allocated=item["allocated"],
        seeding=item["status"],
        floor_blocked=True,
        rejoin_blocked=True,
        stale_after_leave=412,
        member_forbidden=403,
        removed_files=len(videos),
        physical_removals=1,
        remaining_tasks=len(hub.qb.find_many()),
        summary=event["summary"],
    )


def shared_cleanup(db, hub, owner, member, submit, rid, videos, task):
    """Join after preview, expire the owner's rule, then both users opt out."""
    from cola2 import cleanup

    def subscription(api):
        (row,) = api("me/subscriptions")["items"]
        return "me/subscriptions/" + row["id"]

    def intact():
        assert len(hub.qb.find_many()) == counts["adds"] == 1
        assert counts.get("destructive_calls", 0) == 0
        current = hub.qb.find(info)
        assert current["state"] in ("stalledUP", "uploading")
        assert current["progress"] == 1
        assert current["added_on"] == task["added_on"]
        assert b"".join(v.read_bytes() for v in videos) == wanted
        with db.transaction() as con:
            assert con.execute("SELECT count(*) FROM removals").fetchone()[0] == 0

    owner("me/records/" + rid + "/reconcile", {})
    a = subscription(owner)
    policy = dict(days=1, latest=0, hours=0, history=True)
    rule = "me/cleanup/rules/" + a.split("/")[-1] + "/"
    rule_token = owner(rule + "preview", policy)["preview"]
    owner(rule + "save", dict(policy, preview=rule_token))
    path = "me/cleanup/" + rid + "/"
    stale = owner(path + "preview", {})["preview"]
    mid = submit(member, "subscriptions")
    b = subscription(member)
    assert a != b and rid != mid
    for api, other, other_sub in ((owner, mid, b), (member, rid, a)):
        api("me/records/" + other, method="DELETE", expect=404)
        api(other_sub, method="DELETE", rev=1, expect=404)
        api("me/cleanup/" + other + "/delete", dict(preview=stale), expect=404)
        for item in api("me/cleanup")["items"]:
            assert (
                "共享" in item["reason"] and not api("me/cleanup/" + item["id"])["path"]
            )
            api("me/cleanup/" + item["id"] + "/preview", {}, expect=409)
    assert (
        owner(path + "delete", dict(preview=stale), expect=409)["code"] == "PROTECTED"
    )
    intact()

    with patch.object(cleanup, "now", return_value=task["completion_on"] + 2 * 86400):
        cleanup.tick(db, hub)
    with db.transaction() as con:
        run = con.execute(
            "SELECT status, summary FROM maintenance_runs WHERE kind='cleanup' AND trigger='scheduled' ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        assert run and run["status"] == "skipped" and "共享" in run["summary"]
    intact()
    member("me/records/" + mid + "/protection", {"pinned": True}, method="PATCH")
    owner(a, method="DELETE", rev=1)
    assert owner("me/subscriptions")["total"] == 0
    assert not owner("me/cleanup")["rules"]
    assert subscription(member) == b
    assert owner("me/records")["total"] == len(videos)
    intact()
    # Exercise both orders. Dismissing a secondary record must not unlock the
    # original downloader's still-visible record.
    first, second = (member, owner) if pack else (owner, member)
    for api in (first, second):
        for row in api("me/records")["items"]:
            key = "me/records/" + row["id"]
            assert api(key, method="DELETE")["deleted"]
            api(key, expect=404)
            api(key, method="DELETE", expect=404)
            api("me/cleanup/" + row["id"] + "/delete", dict(preview=stale), expect=404)
        assert api("me/records")["total"] == 0 and not api("me/cleanup")["items"]
        if api is first:
            assert second("me/records")["total"] == len(videos)
            for item in second("me/cleanup")["items"]:
                assert "共享" in item["reason"]
                second(
                    "me/cleanup/" + item["id"] + "/delete",
                    dict(preview=stale),
                    expect=409,
                )
        intact()
    assert subscription(member) == b
    member(b, method="DELETE", rev=1)
    assert member("me/subscriptions")["total"] == 0
    cleanup.tick(db, hub)
    intact()
    with db.transaction() as con:
        assert con.execute(
            "SELECT count(*) FROM records WHERE hidden_at IS NOT NULL"
        ).fetchone()[0] == 2 * len(videos)
        assert con.execute("SELECT count(*) FROM claims").fetchone()[0] == len(videos)
        assert (
            con.execute("SELECT count(*) FROM records WHERE pinned").fetchone()[0] == 1
        )
        assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert not con.execute("PRAGMA foreign_key_check").fetchall()
    # A fresh subscription after both users leave reuses the same physical files.
    again = submit(owner, "subscriptions", "lab-request-rejoin")
    assert again not in (rid, mid)
    rows = owner("me/records")["items"]
    assert len(rows) == len(videos) and all(
        owner("me/records/" + row["id"])["reused"] for row in rows
    )
    (default_rule,) = owner("me/cleanup")["rules"]
    assert default_rule["days"] == default_rule["revision"] == 0
    assert member("me/records")["total"] == member("me/subscriptions")["total"] == 0
    for row in rows:
        owner("me/cleanup/" + row["id"] + "/preview", {}, expect=409)
        owner("me/records/" + row["id"], method="DELETE")
    (sub,) = owner("me/subscriptions")["items"]
    owner(a, method="DELETE", rev=sub["revision"])
    assert owner("me/subscriptions")["total"] == owner("me/records")["total"] == 0
    intact()
    return dict(
        confirmed=True,
        rejoined_episodes=len(rows),
        adds=counts["adds"],
        physical_tasks=1,
        selected_files=len(videos),
        bytes_retained=len(wanted),
        records_dismissed=3 * len(videos),
        other_profile=404,
        stale_confirmation=409,
        simulated_expiry="skipped",
        first_dismissal="member" if pack else "owner",
        retained_pin=True,
        remaining_subscriptions=0,
        destructive_calls=0,
        seeding=True,
    )


def exercise_maintenance(hub, root, api, member, submit):
    from cola2 import cleanup, refill
    from cola2.db import Database

    mode = globals()["MAINTENANCE"]
    db = Database(root)
    seed_only = mode == "refill"
    settings = api("admin/protection")
    api(
        "admin/protection",
        dict(
            minimum=1 if seed_only else 0,
            minutes=60,
            observations=3,
            limit_count=2,
            cooldown=6,
        ),
        method="PATCH",
        rev=settings["revision"],
    )
    if seed_only:
        api(
            "admin/refill",
            dict(
                enabled=True,
                sites=["harbor"],
                rounds=1,
                reserve_gb=0,
                free="only",
                days=1,
            ),
            method="PATCH",
            rev=1,
        )
        with db.transaction(True) as c:
            c.execute("UPDATE refill SET due=1")
        refill.tick(db, hub)
        assert counts["adds"] == 1, api("admin/refill")["summary"]
    else:
        rid = submit(api, "subscriptions")
    for _ in range(100):
        task = hub.qb.find(info)
        if (
            task
            and task["progress"] == 1
            and task["completion_on"] > 0
            and task["state"] in ("stalledUP", "uploading")
        ):
            break
        time.sleep(0.3)
    assert task and task["progress"] == 1
    folder = Path(task["save_path"])
    if mode in ("shared-single", "shared-pack"):
        assert folder.parent == Path("/tmp/receive/Series")
    else:
        assert folder.parent == Path("/tmp/refill" if seed_only else "/tmp/receive")
    videos = sorted(folder.glob("*.mkv"))
    assert b"".join(v.read_bytes() for v in videos) == wanted
    proof = dict(
        mode=mode,
        mapped_directory=folder.parent.name == "Series",
        adds=counts["adds"],
        bytes_verified=len(wanted),
        version=list(hub.qb.version),
    )
    if mode in ("reclaim-single", "reclaim-pack"):
        proof.update(reclaim_shared(db, hub, api, member, submit, rid, videos))
        return [], proof
    if mode in ("shared-single", "shared-pack"):
        proof.update(shared_cleanup(db, hub, api, member, submit, rid, videos, task))
        return [], proof
    if seed_only:
        with db.transaction(True) as c:
            c.execute("UPDATE refill SET due=1")
        refill.tick(db, hub)
        state = api("admin/refill")
        assert (
            api("admin/refill/jobs")[0]["state"] == "active" and counts["adds"] == 1
        ), state["summary"]
        assert api("me/records")["total"] == 0
        assert api("system/tasks?kind=refill")["total"] >= 2
        # Advance only the refill decision clock. One healthy torrent cannot be recycled at floor 1.
        future = task["completion_on"] + 86401
        with patch.object(refill, "now", return_value=future):
            refill.tick(db, hub)
            assert hub.qb.find(info) and videos[0].exists()
            assert "回收受阻" in api("admin/refill/jobs")[0]["note"]
        # A separately generated reference is external to Cola, and must survive recycling.
        ref = raw.replace(b"S01E08", b"S01E07")
        key = torrent_digest(ref)
        content[bytes.fromhex(key)] = payload
        external = Path("/tmp/reference")
        external.mkdir()
        witness = external / "Harbor.S01E07.1080p.mkv"
        witness.write_bytes(payload)
        hub.qb.add(ref, str(external), keep_seeding=True)
        for _ in range(80):
            if api("admin/protection/inspect", {})["items"][-1]["healthy"] >= 2:
                break
            time.sleep(0.25)
        else:
            raise AssertionError("reference tracker not ready")
        with patch.object(refill, "now", return_value=future + 3600):
            refill.tick(db, hub)
        for _ in range(30):
            cleanup.tick(db, hub)
            if api("admin/refill/jobs")[0]["state"] == "removed":
                break
            time.sleep(0.2)
        assert api("admin/refill/jobs")[0]["state"] == "removed", api("admin/refill")[
            "summary"
        ]
        assert (
            hub.qb.find(key)
            and witness.read_bytes() == payload
            and not hub.qb.find(info)
            and not videos[0].exists()
        )
        assert counts["adds"] == 2
        proof.update(
            confirmed=True,
            personal_records=0,
            seed_state="removed",
            simulated_expiry=True,
            floor_blocked=True,
            external_control_added=1,
            external_control_unchanged=True,
        )
    else:
        api("me/records/" + rid + "/reconcile", {})
        record = next(i for i in api("me/cleanup")["items"] if i["episode"] == 8)
        endpoint = "me/cleanup/" + record["id"] + "/"
        view = api(endpoint + "preview", {})
        assert videos[0].exists() and hub.qb.find(info)
        api(endpoint + "delete", dict(preview=view["preview"]))
        for _ in range(25):
            cleanup.tick(db, hub)
            if api("me/records/" + record["id"])["cleaned"]:
                break
            time.sleep(0.2)
        assert (
            not hub.qb.find(info)
            and not videos[0].exists()
            and api("me/records/" + record["id"])["cleaned"]
        )
        if pack:
            assert videos[1].read_bytes() == wanted[len(wanted) // 2 :]
        proof.update(
            confirmed=True,
            removed_episodes=[8],
            retained_episodes=[9] if pack else [],
            tasks=len(hub.qb.find_many()),
            events=api("me/tasks?kind=cleanup")["total"],
        )
    return [], proof


def main(password):
    # Docker Desktop also creates down, unaddressed tunnel interfaces.
    assert not Path("/proc/net/route").read_text().splitlines()[1:]
    assert all(
        line.split()[-1] == "lo"
        for line in Path("/proc/net/if_inet6").read_text().splitlines()
    )
    assert all(
        name == "lo"
        or Path(f"/sys/class/net/{name}/operstate").read_text().strip() == "down"
        for _, name in socket.if_nameindex()
    )
    root = Path("/tmp/cola2-lab")
    assert not root.exists()

    def new_hub():
        hub = Hub(
            sites=dict(
                harbor=dict(
                    domain="harbor.example.org",
                    adapter="nexusphp",
                    token="lab",
                    works={"8": "harbor", "11": "harbor"},
                ),
                haven=dict(
                    domain="haven.example.org",
                    adapter="nexusphp",
                    token="lab",
                    works={"11": "harbor"},
                ),
            ),
            downloader=dict(
                allow_add=True,
                instance="lab",
                qb_url="http://127.0.0.1:18080",
                qb_user="admin",
                qb_pass=password,
                directory="/tmp/receive",
            ),
        )
        if globals().get("MAINTENANCE"):
            for name in ("receive", "refill"):
                folder = Path("/tmp") / name
                folder.mkdir()
                (folder / ".cola2-volume").write_text(name)
            hub.maintenance = dict(
                allow_cleanup=True,
                allow_refill=True,
                allow_unlink=True,
                refill_directory="/tmp/refill",
                refill_volume="refill",
                media_volume="receive",
                media_mount="/tmp/receive",
                refill_mount="/tmp/refill",
            )
            hub.sites["harbor"]["clear_hr"] = True
        real = hub.qb.call

        def counted(path, *args):
            if path in ("torrents/delete", "torrents/stop", "torrents/pause"):
                counts["destructive_calls"] = counts.get("destructive_calls", 0) + 1
            if path == "torrents/add":
                counts["adds"] += 1
            return real(path, *args)

        hub.qb.call = counted
        return hub

    hub = new_hub()
    assert not hub.qb.find_many()
    tracker = ThreadingHTTPServer(("127.0.0.1", 19888), Tracker)
    sock = socket.create_server(("127.0.0.1", 19777))

    def start(hub):
        server = uvicorn.Server(
            uvicorn.Config(
                build(root, hub=hub),
                host="127.0.0.1",
                port=18779,
                access_log=False,
                log_level="error",
            )
        )
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        for _ in range(100):
            if server.started:
                break
            time.sleep(0.05)
        assert server.started

        def stop():
            server.should_exit = True
            thread.join(8)
            assert not thread.is_alive()

        return stop

    with patch.object(Catalogs, "get", fixture):
        for f in (tracker.serve_forever, lambda: seed(sock)):
            threading.Thread(target=f, daemon=True).start()
        stop = start(hub)
        sessions, proof = flow(hub, root, globals().get("DUAL", False))
        stop()
        if globals().get("MAINTENANCE"):
            print(json.dumps(proof))
            return
        # Reopen the same database with a new application and fresh WebUI login.
        fresh = new_hub()
        stop = start(fresh)
        for api, rid in sessions:
            row = api("me/records/" + rid + "/reconcile", {})
            assert row["state"] == "accepted" and row["progress"] == 1
            assert api("me/records")["total"] == (2 if pack else 1)
        assert len(fresh.qb.find_many()) == 1 and counts["adds"] == 1
        if handoff:
            proof["handoff"] = exercise_switch(sessions[0][0], sessions[1][0], fresh)
        stop()
        print(json.dumps(dict(proof, reopened=True)))


if __name__ == "__main__" and "PASSWORD" in globals():
    main(globals()["PASSWORD"])
