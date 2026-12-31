"""Optional entry point inside the paired checkin image. Never imported by the web service."""

import fcntl
import json
import os
import socketserver
import sqlite3
import threading
import time
from contextlib import closing
from datetime import timedelta
from http.server import HTTPServer
from pathlib import Path

from checkin import nas
from checkin.bridge import Ledger, require
from checkin.bridge_server import Receiver, channel

from cola2 import site_login


class CenterScheduler(nas.Scheduler):
    """One original scheduler, extended with a redacted local management socket."""

    def __init__(self, root, ledger):
        super().__init__(root, ledger)
        self.mutex = threading.RLock()
        with closing(nas.connection(self.path)) as db, db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS center_identity(id INTEGER PRIMARY KEY CHECK(id=1),instance TEXT NOT NULL);
            INSERT OR IGNORE INTO center_identity VALUES(1,lower(hex(randomblob(16))));
            CREATE TABLE IF NOT EXISTS center_plans(
                revision INTEGER PRIMARY KEY, changed INTEGER, plan TEXT);
            CREATE TABLE IF NOT EXISTS center_days(day TEXT PRIMARY KEY, complete INTEGER);
            CREATE TABLE IF NOT EXISTS center_events(
                day TEXT,site TEXT,at TEXT,revision INTEGER,
                started INTEGER,finished INTEGER,result TEXT,amount INTEGER,daily INTEGER,
                PRIMARY KEY(day,site));
            """)
            self.capture(db, initial=True)

    def capture(self, db, initial=False):
        moment = nas.clock()
        day = moment.date().isoformat()
        plan = self.dashboard(db)["plan"]
        row = db.execute(
            "SELECT revision,plan FROM center_plans ORDER BY revision DESC LIMIT 1"
        ).fetchone()
        serialized = json.dumps(plan, sort_keys=True)
        if not row or row[1] != serialized:
            rev = db.execute(
                "INSERT INTO center_plans(changed,plan) VALUES(?,?)",
                (int(moment.timestamp()), serialized),
            ).lastrowid
        else:
            rev = row[0]
        if initial:
            # An older execution has no evidence of its original schedule.
            db.execute("""INSERT OR IGNORE INTO center_events(day,site,result)
                        SELECT day,site,result FROM execution""")
            db.execute("""UPDATE center_events AS e SET result=x.result FROM execution x
                   WHERE x.site=e.site AND x.day=e.day AND (e.result='running' OR e.result IS NULL)""")
            db.execute(
                "UPDATE center_events SET result='uncertain' WHERE result='running'"
            )
            # An imported execution already has a result. Restore only independently
            # matched visit evidence, without guessing a schedule or changing locks.
            db.execute("""UPDATE center_events AS e
                   SET finished=v.checked,amount=coalesce(e.amount,v.amount),
                       daily=coalesce(e.daily,v.daily)
                   FROM visits v JOIN execution x ON x.site=v.site AND x.result=v.status
                   WHERE e.site=v.site AND e.result=v.status AND e.day=x.day
                     AND e.started IS NULL AND e.finished IS NULL AND e.revision IS NULL
                     AND date(v.checked,'unixepoch','+8 hours')=e.day""")
        db.execute(
            "INSERT OR IGNORE INTO center_days VALUES(?,?)",
            (day, int(not initial or bool(row) or not plan)),
        )
        for site in nas.SITES:
            item = plan.get(site)
            prev = db.execute(
                "SELECT at,result FROM center_events WHERE day=? AND site=?",
                (day, site),
            ).fetchone()
            if prev and (prev[1] or prev[0] and prev[0] <= moment.strftime("%H:%M")):
                continue
            if item and item["enabled"]:
                db.execute(
                    """INSERT INTO center_events(day,site,at,revision) VALUES(?,?,?,?)
                    ON CONFLICT(day,site) DO UPDATE SET at=excluded.at,revision=excluded.revision
                    WHERE at!=excluded.at""",
                    (day, site, item["time"], rev),
                )
            elif prev:
                db.execute(
                    "DELETE FROM center_events WHERE day=? AND site=?", (day, site)
                )
        # An earlier visit can legitimately prevent a duplicate launch on upgrade.
        db.execute(
            """UPDATE center_events AS e SET result=v.status,finished=v.checked,amount=v.amount,daily=v.daily
                       FROM visits v WHERE e.site=v.site AND e.day=? AND
                       date(v.checked,'unixepoch','+8 hours')=? AND e.result IS NULL""",
            (day, day),
        )
        return rev

    def dispatch(self, msg, nonce):
        with self.mutex:
            if msg.get("op") == "session":
                # A delayed browser sync cannot restore a disabled site's session.
                with closing(nas.connection(self.path)) as db:
                    require(
                        self.dashboard(db)["plan"]
                        .get(msg.get("site"), {})
                        .get("enabled")
                    )
            if msg.get("op") not in ("plan", "forget"):
                return super().dispatch(msg, nonce)
            with closing(nas.connection(self.path)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                self.capture(db)
                result = save_browser_plan(db, msg, nonce)
                self.capture(db)
            self.wake.set()
            return result

    def reserve(self, site, day, *, continuation=False):
        with self.mutex:
            with closing(nas.connection(self.path)) as db, db:
                self.capture(db)
                plan = self.dashboard(db)["plan"].get(site)
                now = nas.clock()
                if (
                    not plan
                    or not plan["enabled"]
                    or plan["time"] > now.strftime("%H:%M")
                    or day != now.date().isoformat()
                ):
                    return False
            if not super().reserve(site, day, continuation=continuation):
                return False
            with closing(nas.connection(self.path)) as db, db:
                db.execute(
                    "UPDATE center_events SET started=?,result='running' WHERE day=? AND site=?",
                    (int(time.time()), day, site),
                )
            return True

    def execute(self, site, day, audit=False, continuation=False):
        super().execute(site, day, audit, continuation)
        if audit:
            return
        with self.mutex, closing(nas.connection(self.path)) as db, db:
            db.execute(
                """UPDATE center_events SET finished=?,result=(
                  SELECT result FROM execution WHERE day=? AND site=?) WHERE day=? AND site=?""",
                (int(time.time()), day, site, day, site),
            )
            db.execute(
                """UPDATE center_events AS e SET amount=v.amount,daily=v.daily
                  FROM visits v WHERE e.day=? AND e.site=? AND v.site=e.site AND v.checked>=e.started
                  AND v.status=e.result""",
                (day, site),
            )

    def tick(self):
        with self.mutex, closing(nas.connection(self.path)) as db, db:
            self.capture(db)
        super().tick()

    def manage(self, request):
        with self.mutex, closing(nas.connection(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE" if request else "BEGIN")
            instance = db.execute("SELECT instance FROM center_identity").fetchone()[0]
            if request:
                require(
                    set(request) == {"site", "revision", "enabled", "time", "instance"}
                )
                if request["instance"] != instance:
                    return {"conflict": True}
                site = request["site"]
                require(site in nas.SITES and type(request["revision"]) is int)
                if self.capture(db) != request["revision"]:
                    return {"conflict": True}
                plan = self.dashboard(db)["plan"]
                require(set(plan) == set(nas.SITES))
                plan[site] = dict(time=request["time"], enabled=request["enabled"])
                nas.plan_ok(plan)
                db.execute(
                    "UPDATE timetable SET enabled=?,at=? WHERE site=?",
                    (request["enabled"], request["time"], site),
                )
                if not request["enabled"]:
                    db.execute("DELETE FROM sessions WHERE site=?", (site,))
                self.capture(db)
                self.wake.set()
            info = self.dashboard(db)
            limit = (nas.clock().date() - timedelta(days=365)).isoformat()
            return dict(
                instance=instance,
                revision=db.execute(
                    "SELECT max(revision) FROM center_plans"
                ).fetchone()[0],
                plan=info["plan"],
                synced=info["synced"],
                checks=info["checks"],
                days=dict(
                    db.execute("SELECT * FROM center_days WHERE day>=?", (limit,))
                ),
                events=[
                    dict(r)
                    for r in db.execute(
                        "SELECT * FROM center_events WHERE day>=?", (limit,)
                    )
                ],
                changes=[
                    dict(revision=r[0], at=r[1], plan=json.loads(r[2]))
                    for r in db.execute(
                        "SELECT * FROM center_plans ORDER BY revision DESC LIMIT 25"
                    )
                ],
            )


def save_browser_plan(db, msg, nonce):
    """Keep browser replay protection, timetable and daily evidence in one commit."""
    now = int(time.time())
    db.execute("DELETE FROM received WHERE stamp < ?", (now - 300,))
    require(
        db.execute("INSERT OR IGNORE INTO received VALUES(?,?)", (nonce, now)).rowcount
        == 1
    )
    if msg["op"] == "plan":
        require(set(msg) == {"op", "plan"})
        nas.plan_ok(msg["plan"])
        for site, item in msg["plan"].items():
            db.execute(
                "INSERT OR REPLACE INTO timetable VALUES (?,?,?)",
                (site, item["enabled"], item["time"]),
            )
            if not item["enabled"]:
                db.execute("DELETE FROM sessions WHERE site=?", (site,))
    else:
        require(set(msg) == {"op", "site"} and msg["site"] in nas.SITES)
        db.execute("DELETE FROM sessions WHERE site=?", (msg["site"],))
        db.execute("UPDATE timetable SET enabled=0 WHERE site=?", (msg["site"],))
    return {"ok": True}


session_gate = threading.Lock()


class Management(socketserver.StreamRequestHandler):
    timeout = 3

    def handle(self):
        try:
            request = json.loads(self.rfile.readline(4096))
            require(isinstance(request, dict))
            if "operation" in request:
                scheduler = self.server.scheduler
                if not session_gate.acquire(False):
                    return
                try:
                    with closing(nas.connection(scheduler.path)) as db:
                        db.execute("PRAGMA query_only=ON")
                        reply = site_login.request_session(
                            db, scheduler.cipher, request
                        )
                except Exception:
                    reply = {"unavailable": True}
                finally:
                    session_gate.release()
            else:
                reply = self.server.scheduler.manage(request)
            self.wfile.write(json.dumps(reply).encode() + b"\n")
        except (OSError, ValueError, TypeError, sqlite3.Error, KeyError):
            return


def main():
    os.umask(0o077)
    root = Path(os.environ["CHECKIN_DATA"])
    path = Path(os.environ["COLA2_ATTENDANCE_SOCKET"])
    require(root.is_absolute() and path.is_absolute() and path.parent.is_dir())
    root.mkdir(mode=0o700, exist_ok=True, parents=True)
    lock = open(root / "center.lock", "a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    server = HTTPServer((os.getenv("CHECKIN_BIND", "0.0.0.0"), 8799), Receiver)
    server.inbound, server.outbound = channel(
        root, Path(os.getenv("CHECKIN_PEER", "/probe/client.pub"))
    )
    server.ledger = Ledger(root)
    server.scheduler = CenterScheduler(root, server.ledger)
    if path.is_socket():
        path.unlink()
    control = socketserver.ThreadingUnixStreamServer(str(path), Management)
    control.scheduler = server.scheduler
    threading.Thread(target=control.serve_forever, daemon=True).start()
    threading.Thread(target=server.scheduler.loop, daemon=True).start()
    server.serve_forever()


if __name__ == "__main__":
    main()
