"""Inspect the configured v2 instance only. A floor never grants deletion rights."""

from fastapi import APIRouter, Request
from pydantic import Field

from . import packs
from .common import Body, Store, fail, now
from .identity import actor, audit, revision
from .legacy.clients import Problem
from .legacy.seeding import inventory
from .sites import registry, snapshot

router = APIRouter()


class Limits(Body):
    minimum: int = Field(ge=0, le=9999)
    minutes: int = Field(ge=0, le=1440)
    observations: int = Field(ge=2, le=100)
    limit_count: int = Field(ge=1, le=63)
    cooldown: int = Field(ge=0, le=720)


def settings(db):
    return dict(db.execute("SELECT * FROM protection").fetchone())


@router.get("/admin/protection")
def policy(req: Request, store: Store):
    with store.transaction() as db:
        actor(db, req, True)
        return {**settings(db), "ready": bool(req.app.state.hub.qb)}


@router.patch("/admin/protection")
def save(body: Limits, req: Request, store: Store):
    with store.transaction(True) as db:
        u = actor(db, req, True)
        revision(req, settings(db))
        db.execute(
            """UPDATE protection SET minimum=:minimum,minutes=:minutes,observations=:observations,
        limit_count=:limit_count,cooldown=:cooldown,revision=revision+1""",
            body.model_dump(),
        )
        audit(db, req, u["id"], u["id"], "protection-update")
        return settings(db)


def floor(qb, rows, minimum, key):
    if not minimum:
        return
    stats, affected, _ = inventory(qb, target=key, registry=registry(rows).sites)
    if any(stats[s]["healthy"] < minimum for s in affected):
        raise Problem("做种数低于保护下限，保留原任务")


@router.post("/admin/protection/inspect")
def inspect(req: Request, store: Store):
    hub = req.app.state.hub
    with store.transaction() as db:
        actor(db, req, True)
        rows = snapshot(db)
        plan = settings(db)
    if not hub.qb:
        fail(409, "OFFLINE", "未接入独立下载器")
    try:
        with hub.jobs:
            stats, _, unknown = inventory(hub.qb, registry=registry(rows).sites)
    except packs.ERRORS:
        fail(502, "SEED_STATUS", "无法完整核实下载器或 Tracker，维持保护")
    with store.transaction() as db:
        actor(db, req, True)
    enabled = {s["id"] for s in rows}
    return dict(
        unknown=unknown,
        checked=now(),
        minimum=plan["minimum"],
        items=[
            dict(s, gap=max(0, plan["minimum"] - s["healthy"]))
            for s in stats.values()
            if s["id"] in enabled or s["total"]
        ],
    )


class Pin(Body):
    pinned: bool


@router.patch("/me/records/{rid}/protection")
def retain(rid: str, body: Pin, req: Request, store: Store):
    with store.transaction(True) as db:
        u = actor(db, req)
        row = db.execute(
            """SELECT o.id,o.phase FROM visible_records r JOIN operations o ON r.operation=o.id
        WHERE r.id=? AND r.owner=?""",
            (rid, u["id"]),
        ).fetchone()
        if not row:
            fail(404, "NOT_FOUND", "记录不存在")
        if (
            row["phase"] in ("cleaning", "removed")
            or db.execute("SELECT cleaned FROM records WHERE id=?", (rid,)).fetchone()[
                0
            ]
        ):
            fail(409, "CLEANUP", "已移除或正在核对清理结果")
        if row["phase"] in ("switching", "held"):
            fail(409, "BUSY", "换源交接中或未决，已保护原任务")
        db.execute("UPDATE records SET pinned=? WHERE id=?", (body.pinned, rid))
        db.execute(
            "UPDATE operations SET hits=0,since=NULL,last_sample=NULL WHERE id=?",
            (row["id"],),
        )
        return {"pinned": body.pinned}
