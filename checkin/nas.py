"""Cola's NAS attendance scheduler. The paired client has no site action API."""
import json
import os
import re
import sqlite3
import threading
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .bridge import Ledger, ZONE, require

ROOT = Path(__file__).parent
HOMES = json.loads((ROOT / "chrome/stations.json").read_text())
SITES = tuple(HOMES)


def clock():
    return datetime.now(ZONE)


def plan_ok(plan):
    require(type(plan) is dict and plan.keys() == HOMES.keys())
    for item in plan.values():
        require(type(item) is dict and item.keys() == {"enabled", "time"})
        require(type(item["enabled"]) is bool and type(item["time"]) is str and
                re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", item["time"], re.ASCII))


def connection(path):
    return sqlite3.connect(path, timeout=10)


class Scheduler:
    def __init__(self, root, ledger):
        self.ledger = ledger
        self.path = ledger.path
        # Never send this key to the paired browser. Keep it outside the database.
        key = Path(root) / "sessions.key"
        if not key.exists():
            with key.open("xb") as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(AESGCM.generate_key(bit_length=256))
        self.cipher = AESGCM(key.read_bytes())
        with closing(connection(self.path)) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS timetable(site TEXT PRIMARY KEY, enabled INTEGER, at TEXT);
                CREATE TABLE IF NOT EXISTS sessions(site TEXT PRIMARY KEY, sealed BLOB, updated INTEGER);
                CREATE TABLE IF NOT EXISTS execution(site TEXT, day TEXT, result TEXT,
                    PRIMARY KEY(site,day));
                CREATE TABLE IF NOT EXISTS diagnostics(site TEXT PRIMARY KEY, result TEXT, checked INTEGER);
                CREATE TABLE IF NOT EXISTS luna_posts(day TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS cola_daily(day TEXT PRIMARY KEY);
            """)
            # Extend only a complete pre-upgrade plan. New sites require opt-in.
            previous = {r[0] for r in db.execute("SELECT site FROM timetable")}
            if previous == set(SITES[:8]):
                with db:
                    for index, site in enumerate(SITES[8:], 8):
                        db.execute("INSERT OR IGNORE INTO timetable VALUES(?,0,?)",
                                   (site, f"09:{index * 5:02d}"))
        self.wake = threading.Event()

    def dashboard(self, db):
        return dict(plan={k:dict(enabled=bool(b),time=t) for k,b,t in db.execute("SELECT * FROM timetable")},
                    synced=dict(db.execute("SELECT site,updated FROM sessions")),
                    checks={s:dict(status=r,checked=t) for s,r,t in db.execute("SELECT * FROM diagnostics")},
                    today=dict(db.execute("SELECT site,result FROM execution WHERE day=?", (clock().date().isoformat(),))))

    def dispatch(self, msg, nonce):
        op = msg.get("op")
        if op == "summary":
            return self.ledger.dispatch(msg,nonce)
        with closing(connection(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            stamp = int(time.time())
            db.execute("DELETE FROM received WHERE stamp < ?",(stamp-300,))
            require(db.execute("INSERT OR IGNORE INTO received VALUES (?,?)",(nonce,stamp)).rowcount==1)
            if op=="session":
                require(msg.keys()=={"op","site","items"})
                site, items = msg["site"], msg["items"]
                require(type(site) is str and site in HOMES and type(items) is list and 0<len(items)<=32)
                for item in items:
                    require(type(item) is dict and item.keys()=={"name","value","httpOnly","expires"})
                    require(type(item["name"]) is str and re.fullmatch(r"[-A-Za-z0-9_.]{1,100}",item["name"]))
                    require(type(item["value"]) is str and 0<len(item["value"])<=4100 and item["value"].isprintable())
                    require(type(item["httpOnly"]) is bool and type(item["expires"]) is int and
                            (item["expires"]==-1 or stamp<item["expires"]<2**34))
                iv=os.urandom(12)
                sealed=iv+self.cipher.encrypt(iv,json.dumps(items).encode(),site.encode())
                db.execute("INSERT OR REPLACE INTO sessions VALUES(?,?,?)",(site,sealed,stamp))
                return {"ok":True}
            if op=="plan":
                require(msg.keys()=={"op","plan"})
                plan_ok(msg["plan"])
                for site,item in msg["plan"].items():
                    db.execute("INSERT OR REPLACE INTO timetable VALUES(?,?,?)",(site,item["enabled"],item["time"]))
                self.wake.set()
                return {"ok":True}
            if op=="forget":
                require(msg.keys()=={"op","site"} and msg["site"] in HOMES)
                db.execute("DELETE FROM sessions WHERE site=?",(msg["site"],))
                db.execute("UPDATE timetable SET enabled=0 WHERE site=?",(msg["site"],))
                return {"ok":True}
            if msg=={"op":"dashboard"}:
                return self.dashboard(db)
            raise ValueError("unsupported")

    def reserve(self, site, day, *, continuation=False):
        # The first scheduler pass after an upgrade must not re-run today's visits.
        with closing(connection(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row=db.execute("SELECT status,checked FROM visits WHERE site=?",(site,)).fetchone()
            seen=row and datetime.fromtimestamp(row[1],ZONE).date().isoformat()==day
            if continuation:
                if not (site=="lunacd" and seen and row[0]=="uncertain" and db.execute(
                        "SELECT 1 FROM locks WHERE site=? AND period=? AND status='uncertain'",(site,day)).fetchone()):
                    return False
            elif seen:
                return False
            if not db.execute("SELECT 1 FROM sessions WHERE site=?",(site,)).fetchone():
                return False
            db.execute("DELETE FROM execution WHERE day<date(?,'-45 days')",(day,))
            return db.execute("INSERT OR IGNORE INTO execution VALUES(?,?,'running')",(site,day)).rowcount==1

    def may_act(self, site, day):
        with closing(connection(self.path)) as db:
            return clock().date().isoformat()==day and bool(db.execute(
                "SELECT 1 FROM timetable JOIN sessions USING(site) WHERE site=? AND enabled=1",(site,)).fetchone())

    def reserve_daily(self, day):
        if not self.may_act("colapt",day):
            return False
        with closing(connection(self.path)) as db, db:
            return db.execute("INSERT OR IGNORE INTO cola_daily VALUES(?)",(day,)).rowcount==1

    def reserve_post(self, day):
        if not self.may_act("lunacd",day):
            return False
        with closing(connection(self.path)) as db, db:
            return db.execute("INSERT OR IGNORE INTO luna_posts VALUES(?)",(day,)).rowcount==1

    def execute(self, site, day, audit=False, continuation=False):
        result="error"
        try:
            from . import direct, http_api
            with closing(connection(self.path)) as db:
                record=db.execute("SELECT sealed FROM sessions WHERE site=?",(site,)).fetchone()
            if not record:
                result="login"
                return
            raw=record[0]
            items=json.loads(self.cipher.decrypt(raw[:12],raw[12:],site.encode()))
            if site in direct.DIRECT:
                result=direct.check(self,site,day,items,audit,continuation)
            elif not continuation:
                result=http_api.check(self,site,day,items,audit)
        except Exception:
            # Request errors may contain URLs, form content or session data.
            result="error"
        finally:
            with closing(connection(self.path)) as db, db:
                db.execute("INSERT OR REPLACE INTO diagnostics VALUES(?,?,?)",(site,result,int(time.time())))
                if not audit:
                    db.execute("UPDATE execution SET result=? WHERE site=? AND day=?",(result,site,day))

    def tick(self):
        with closing(connection(self.path)) as db:
            schedule=self.dashboard(db)["plan"]
        for site,item in sorted(schedule.items(),key=lambda e:e[1]["time"]):
            now=clock()
            day=now.date().isoformat()
            if item["enabled"] and item["time"]<=now.strftime("%H:%M") and self.reserve(site,day):
                self.execute(site,day)

    def loop(self):
        while True:
            try:
                self.tick()
            except Exception:
                pass
            self.wake.wait(30)
            self.wake.clear()
