"""NAS-side decisions for a paired browser. The protocol accepts no account identifiers or URLs."""
from datetime import datetime, timezone, timedelta
from pathlib import Path
import secrets
import sqlite3
import time

SITES = ("colapt", "retrotoon", "bitporn", "digitalcore", "lunacd", "lemonhd", "ptsbao", "novahd", "btschool", "carpt", "c411")
ZONE = timezone(timedelta(hours=8))
STATES = ("available", "claimed", "login", "challenge", "visit", "unknown")
FIELDS = {
    "colapt": {"balance", "weeklyAt", "daily", "amount"},
    "retrotoon": {"balance", "amount"}, "bitporn": {"balance", "streak", "amount"},
    "c411": set(),
    "btschool": {"amount"}, "carpt": {"amount"},
    "ptsbao": {"amount"}, "novahd": {"amount"},
    "digitalcore": {"streak"}, "lunacd": {"amount"}, "lemonhd": {"amount"},
}


def require(ok):
    if not ok:
        raise ValueError("invalid check-in message")


def validate(site, state):
    require(site in SITES and type(state) is dict and state.get("status") in STATES)
    require(state.keys() <= (FIELDS[site] | {"status"}))
    for key, value in state.items():
        if key != "status":
            require(type(value) is int and 0 <= value <= 10**12)
    s = state["status"]
    if s in ("login", "challenge", "unknown"):
        require(len(state) == 1)
    if site == "c411":
        require(s in ("visit", "login", "challenge", "unknown"))
    elif s == "visit":
        require(site == "digitalcore" and 1 <= state.get("streak", 0) <= 7)
    if s == "available" and site == "bitporn":
        require(state.get("amount", 0) > 0 and "streak" in state and "balance" in state)


def matches(site, before, after, now):
    if after["status"] != "claimed":
        return False
    amount = after.get("amount", 0)
    if not amount:
        return False
    if site in ("lemonhd", "lunacd", "ptsbao", "novahd", "carpt", "btschool"):
        return True
    if "balance" not in before or after.get("balance") != before["balance"] + amount:
        return False
    if site == "bitporn":
        return after.get("streak") == before["streak"] + 1 and before["amount"] == amount
    if site == "colapt":
        stamp = after.get("weeklyAt", 0)
        return (amount <= 30 and abs(stamp - now) <= 600 and stamp > before.get("weeklyAt", 0)
                and after.get("daily") == before.get("daily"))
    return site == "retrotoon"


class Ledger:
    """Single paired browser. Locks survive process crashes, action tickets do not."""

    def __init__(self, directory):
        folder = Path(directory)
        folder.mkdir(mode=0o700, exist_ok=True, parents=True)
        self.path = folder / "attendance.sqlite3"
        self.pending = {}
        with sqlite3.connect(self.path) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS visits(
                    site TEXT PRIMARY KEY, status TEXT, checked INTEGER,
                    amount INTEGER, streak INTEGER, daily INTEGER);
                CREATE TABLE IF NOT EXISTS locks(
                    site TEXT, period TEXT, status TEXT, PRIMARY KEY (site,period));
                CREATE TABLE IF NOT EXISTS received(id BLOB PRIMARY KEY, stamp INTEGER);
            """)

    def dispatch(self, msg, nonce=None):
        require(type(msg) is dict)
        now = int(time.time())
        clock = datetime.fromtimestamp(now, ZONE)
        date = clock.date().isoformat()
        with sqlite3.connect(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            if nonce is not None:
                db.execute("DELETE FROM received WHERE stamp < ?", (now - 300,))
                require(db.execute("INSERT OR IGNORE INTO received VALUES (?,?)", (nonce, now)).rowcount == 1)
            if msg == {"op": "summary"}:
                result = {}
                for site, status, checked, amount, streak, daily in db.execute("SELECT * FROM visits"):
                    rec = dict(status=status, checked=checked, amount=amount, streak=streak, daily=daily)
                    result[site] = {k: v for k, v in rec.items() if v is not None}
                return {"day": date, "sites": result, "supports": list(SITES)}
            op = msg.get("op")
            site, state = msg.get("site"), msg.get("state")
            validate(site, state)
            period = clock.strftime("%G-W%V") if site == "colapt" else date
            self.pending = {key: value for key, value in self.pending.items() if value[0] + 180 >= now}
            status = state["status"]
            reply = {"action": "skip"}
            if op == "check":
                require(msg.keys() == {"op", "site", "state", "run"} and type(msg["run"]) is bool)
                if status == "claimed" and site != "digitalcore":
                    db.execute("INSERT OR IGNORE INTO locks VALUES (?,?,?)", (site, period, status))
                if status == "available" and msg["run"] and site != "digitalcore":
                    valid = ((site not in ("colapt", "retrotoon") or "balance" in state)
                             and (site != "colapt" or state.get("daily", 0) > 0))
                    if not valid:
                        status = "unknown"
                    elif db.execute("INSERT OR IGNORE INTO locks VALUES (?,?,'attempt')",
                                    (site, period)).rowcount:
                        ticket = secrets.token_hex(16)
                        self.pending[ticket] = (now, site, period, state.copy())
                        status = "pending"
                        reply = {"action": "claim", "ticket": ticket}
                    else:
                        status = "locked"
                elif status == "available" and site == "digitalcore":
                    status = "unknown"
            elif op == "finish":
                require(msg.keys() == {"op", "site", "state", "ticket"} and type(msg["ticket"]) is str)
                ticket = msg["ticket"]
                require(ticket in self.pending and self.pending[ticket][1:3] == (site, period))
                before = self.pending.pop(ticket)[3]
                status = "confirmed" if matches(site, before, state, now) else "uncertain"
                db.execute("UPDATE locks SET status=? WHERE site=? AND period=?", (status, site, period))
            else:
                raise ValueError("unknown operation")
            # Never retain balances, action tickets, HTML or login material in the database.
            amount = state.get("amount") if status in ("confirmed", "claimed") else None
            db.execute("INSERT OR REPLACE INTO visits VALUES (?,?,?,?,?,?)",
                       (site, status, now, amount, state.get("streak"), state.get("daily")))
            db.execute("DELETE FROM locks WHERE period < ? AND site!='colapt'",
                       ((clock.date() - timedelta(days=45)).isoformat(),))
            return {**reply, "status": status}
