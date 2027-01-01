"""The UI only sees validated snapshots. No login or claim API crosses this boundary."""

import json
import os
import socket
import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Request
from pydantic import Field, model_validator

from .common import Body, Store, fail, now
from .identity import actor, audit

router = APIRouter()
ZONE = timezone(timedelta(hours=8))
LABELS = {
    "colapt": "COLAPT",
    "ptsbao": "烧包",
    "novahd": "NovaHD",
    "lemonhd": "LemonHD",
    "lunacd": "LunaCD",
    "retrotoon": "RetroToon",
    "digitalcore": "DigitalCore",
    "bitporn": "BitPorn",
    "btschool": "BTSCHOOL",
    "carpt": "CarPT",
    "c411": "C411（每日访问）",
}
STATUSES = {
    "confirmed": ("success", "领取成功"),
    "claimed": ("handled", "站点确认已处理"),
    "visit": ("handled", "已确认当日访问"),
    "login": ("failed", "登录失效，请在配对端重新同步"),
    "challenge": ("failed", "需要额外验证，请到站点处理"),
    "unclear": ("failed", "验证信息不清，未提交"),
    "locked": ("unknown", "已有防重锁，请核对原回执"),
    "available": ("skipped", "尚未领取"),
    "error": ("unknown", "请求异常，请核对站点记录"),
    "running": ("running", "正在执行"),
    "pending": ("unknown", "等待回执"),
    "unknown": ("unknown", "站点状态不明"),
    "uncertain": ("unknown", "未能确认回执，不再提交"),
}
Time = Annotated[str, Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")]
Site = Annotated[str, Field(pattern="^(" + "|".join(LABELS) + ")$")]
Stamp = Annotated[int, Field(ge=0, lt=10**11)]
Result = Annotated[str, Field(pattern="^(" + "|".join(STATUSES) + ")$")]


class Plan(Body):
    enabled: bool
    time: Time


class Change(Body):
    revision: int
    at: Stamp
    plan: dict[Site, Plan]


class Receipt(Body):
    day: str
    site: Site
    at: Time | None
    revision: int | None
    started: Stamp | None
    finished: Stamp | None
    result: Result | None
    amount: int | None
    daily: int | None


class Diagnostic(Body):
    status: Result
    checked: Stamp


class Snapshot(Body):
    instance: str = Field(pattern=r"^[0-9a-f]{32}$")
    revision: int
    plan: dict[Site, Plan]
    synced: dict[Site, Stamp]
    checks: dict[Site, Diagnostic]
    days: dict[str, int]
    events: list[Receipt]
    changes: list[Change]

    @model_validator(mode="after")
    def validate_days(self):
        seen = set()
        for key, value in self.days.items():
            if date.fromisoformat(key).isoformat() != key or value not in (0, 1):
                raise ValueError("day")
        for e in self.events:
            if (e.day, e.site) in seen or date.fromisoformat(
                e.day
            ).isoformat() != e.day:
                raise ValueError("duplicate day")
            seen.add((e.day, e.site))
        return self


class Client:
    def __init__(self):
        self.path = os.environ.get("COLA2_ATTENDANCE_SOCKET")
        self.lock = threading.Lock()

    def exchange(self, command):
        path = Path(self.path)
        if (
            not path.is_absolute()
            or path.is_symlink()
            or not path.is_socket()
            or path.stat().st_mode & 0o077
        ):
            raise ValueError("socket")
        with socket.socket(socket.AF_UNIX) as conn:
            conn.settimeout(
                130
                if command.get("operation") == "seeds"
                else 18
                if command.get("operation")
                else 3
            )
            conn.connect(str(path))
            conn.sendall(json.dumps(command).encode() + b"\n")
            with conn.makefile("rb") as stream:
                return json.loads(stream.readline(2**20))

    def account(self, store, key, ids=None):
        from .site_login import IDENTITIES

        with store.transaction() as db:
            data = login_state(db, self)
        name = IDENTITIES[key][0]
        if not data.get("synced", {}).get(name) or not data["plan"].get(name, {}).get(
            "enabled"
        ):
            raise ValueError("unpaired")
        op = "verify" if ids is None else "seeds"
        response = self.exchange(
            dict(
                operation=op, key=key, ids=sorted(ids or []), instance=data["instance"]
            )
        )
        if op == "verify":
            return response.get("valid") is True
        return {int(k): v for k, v in response["records"].items() if int(k) in ids}

    def sync(self, store, command=None, req=None):
        if not self.path:
            if req:
                fail(409, "NOT_LINKED", "未接入签到接收器，请先完成独立配对")
            return
        with self.lock:
            if req:
                with store.transaction() as db:
                    actor(db, req, True)
            try:
                data = self.exchange(command or {})
                if data == {"conflict": True}:
                    fail(412, "VERSION_CONFLICT", "接收器计划已变更，请刷新后重试")
                snapshot = Snapshot.model_validate(data)
                if command:
                    if snapshot.instance != command["instance"]:
                        raise ValueError("different receiver")
                    saved = snapshot.plan[command["site"]]
                    if (saved.enabled, saved.time) != (
                        command["enabled"],
                        command["time"],
                    ) or (not saved.enabled and command["site"] in snapshot.synced):
                        raise ValueError("missing receipt")
                payload = snapshot.model_dump_json()
            except (ValueError, OSError, KeyError, TypeError, RecursionError):
                with store.transaction(True) as db:
                    db.execute("""INSERT INTO receiver_cache VALUES(1,NULL,NULL,1)
                    ON CONFLICT(id) DO UPDATE SET unavailable=1""")
                if req:
                    fail(
                        503,
                        "RECEIVER_OFFLINE",
                        "无法确认接收器回执，请刷新核对。不会自动重发",
                    )
                return
            with store.transaction(True) as db:
                db.execute(
                    "INSERT OR REPLACE INTO receiver_cache VALUES(1,?,?,0)",
                    (now(), payload),
                )
                if req:
                    user = actor(db, req, True)
                    if command:
                        audit(
                            db,
                            req,
                            user["id"],
                            user["id"],
                            "attendance-plan-" + command["site"],
                        )
            return {"revision": snapshot.revision}


@router.post("/system/attendance/sync")
def sync(req: Request, store: Store):
    with store.transaction() as db:
        actor(db, req, True)
    return req.app.state.receiver.sync(store, req=req)


@router.patch("/system/attendance/{site}")
def save(site: str, body: Plan, req: Request, store: Store):
    with store.transaction() as db:
        actor(db, req, True)
        row = db.execute("SELECT * FROM receiver_cache WHERE id=1").fetchone()
        if site not in LABELS:
            fail(404, "SITE", "不支持此站点签到")
        if not row or row["unavailable"] or not row["payload"]:
            fail(409, "OFFLINE", "请先刷新接收器回执")
        snapshot = json.loads(row["payload"])
        if set(snapshot["plan"]) != set(LABELS):
            fail(409, "UNPAIRED", "请先从配对扩展保存初始计划并同步登录状态")
        if str(snapshot["revision"]) != req.headers.get("if-match"):
            fail(412, "VERSION_CONFLICT", "计划已变更，请刷新后重试")
    return req.app.state.receiver.sync(
        store,
        dict(
            site=site,
            instance=snapshot["instance"],
            revision=snapshot["revision"],
            **body.model_dump(),
        ),
        req,
    )


def day_at(ts):
    return datetime.fromtimestamp(ts, ZONE).date()


def stamp(day, at):
    return int(datetime.fromisoformat(day + "T" + at).replace(tzinfo=ZONE).timestamp())


def interpret(e, today, ts, offline):
    day, site = e["day"], e["site"]
    scheduled = stamp(day, e["at"]) if e["at"] else None
    result = e["result"]
    unit = {"colapt": " 可乐", "bitporn": " BON", "retrotoon": " 积分"}.get(
        site, " 魔力"
    )
    reward = ""
    if result:
        status, message = STATUSES[result]
        if site == "colapt" and e["daily"]:
            status, message = "handled", "已确认当日登录"
            reward = str(e["daily"]) + unit
        elif site == "colapt" and status in ("success", "handled"):
            status, message = "unknown", "缺少当日登录证据"
        elif status in ("success", "handled") and e["amount"]:
            reward = str(e["amount"]) + unit
        if offline and status == "running":
            status, message = "unknown", "接收器断联，执行结果待核对"
    elif day > today:
        status, message = "forecast", "预计执行"
    elif scheduled and scheduled > ts:
        status, message = "pending", "未到点"
    elif offline:
        status, message = "unknown", "接收器断联，请核对回执"
    else:
        status, message = "missed", "未见执行，请核对接收器和登录状态"
    return dict(
        id=f"attendance-{day}-{site}",
        kind="attendance",
        title=LABELS[site],
        site=site,
        day=day,
        scheduled=scheduled,
        started=e["started"],
        ended=e["finished"],
        status=status,
        summary=message,
        reward=reward,
        trigger="scheduled",
        revision=e["revision"],
        triggered=bool(result),
        weekly=(str(e["amount"]) + unit if e["amount"] else STATUSES[result][1])
        if site == "colapt" and result
        else None,
    )


def load(db, client, ts):
    row = db.execute("SELECT * FROM receiver_cache WHERE id=1").fetchone()
    data = json.loads(row["payload"]) if row and row["payload"] else {}
    checked = row and row["checked"]
    online = bool(
        client.path and checked and not row["unavailable"] and checked >= ts - 120
    )
    linked = set(data.get("plan", {})) == set(LABELS)
    today = day_at(ts).isoformat()
    info = dict(
        online=online,
        configured=bool(client.path),
        linked=linked,
        checked=checked,
        revision=data.get("revision"),
        labels=LABELS,
        changes=data.get("changes", []),
    )
    plans = []
    events = [interpret(e, today, ts, not online) for e in data.get("events", [])]
    current = {r["site"]: r for r in events if r["day"] == today}
    for site, plan in data.get("plan", {}).items():
        check = data["checks"].get(site)
        at = stamp(today, plan["time"])
        if at <= ts or current.get(site, {}).get("triggered"):
            at += 86400
        plans.append(
            dict(
                id=site,
                title=LABELS[site],
                kind="attendance",
                **plan,
                synced=data["synced"].get(site),
                due=at if plan["enabled"] else None,
                summary=STATUSES[check["status"]][1] if check else "",
                checked=check and check["checked"],
            )
        )
    return info, plans, events, data.get("days", {})


def login_state(db, client):
    row = db.execute("SELECT * FROM receiver_cache WHERE id=1").fetchone()
    if (
        client.path
        and row
        and row["checked"]
        and not row["unavailable"]
        and row["checked"] >= now() - 120
    ):
        return json.loads(row["payload"])
    return {}
