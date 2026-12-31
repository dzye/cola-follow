"""Manual, whole-download reclamation. Never infer abandonment from a user count."""

import hmac
import json
from pathlib import Path

from fastapi import APIRouter, Request
from pydantic import Field

from . import cleanup, packs, runs, storage
from .common import Body, Store, fail, now
from .identity import actor, audit
from .legacy.clients import Problem
from .legacy.seeding import ACTIVE, tracker_sites
from .sites import registry

router = APIRouter(prefix="/admin/reclaim")

# All accounts count, including disabled users and paused subscriptions. No
# personal rows, paths, tracker URLs or downloader identifiers leave the server.
QUERY = """SELECT o.*,min(r.title) title,min(r.season) season,min(r.site) label,
 min(r.id) anchor,count(*) refs,max(r.rowid) last_ref,
 max(r.pinned) pinned,max(r.extended) extended,max(r.hidden_at) unused,
 EXISTS(SELECT 1 FROM import_jobs j WHERE j.operation=o.id AND j.stage!='done') importing,
 EXISTS(SELECT 1 FROM media_plans p WHERE p.kind='pipeline' AND p.enabled AND EXISTS(
   SELECT 1 FROM records a WHERE a.operation=o.id AND NOT EXISTS(
    SELECT 1 FROM import_baseline b WHERE b.operation=a.operation AND b.episode=a.episode)
    AND NOT EXISTS(SELECT 1 FROM import_jobs j WHERE j.operation=a.operation AND j.episode=a.episode))) waiting,
 EXISTS(SELECT 1 FROM media_queue q JOIN records a ON a.id=q.object WHERE a.operation=o.id) busy
 FROM operations o JOIN records r ON r.operation=o.id
 WHERE o.client!='sandbox-v1' AND o.phase IN ('active','cleaning','detached')
 AND NOT EXISTS(SELECT 1 FROM records a JOIN subscriptions s ON
 s.work=a.work AND s.season=a.season WHERE a.operation=o.id AND s.status!='removed')
 """
GROUP = """ GROUP BY o.id HAVING count(r.hidden_at)=count(*) AND count(r.cleaned)<count(*)"""


class Confirmation(Body):
    preview: str = Field(pattern=r"^[a-f0-9]{64}$")
    expires: int


def reason(row, proof, hub):
    if row["phase"] == "cleaning":
        return "移除回执待核实，系统只核对，不重发"
    if row["pinned"]:
        return "有永久保留标记"
    if (row["extended"] or 0) > now():
        return "仍在延期保护期内"
    if row["importing"] or row["waiting"] or row["busy"]:
        return "入库或媒体处理尚未完成"
    if row["phase"] != "active":
        return "已脱离做种，无法确认完整任务"
    if row["progress"] != 1 or not row["completed"] or row["state"] != "accepted":
        return "等待下载完成并同步"
    if not hub.qb or row["client"] != hub.client:
        return "未连接原下载器"
    if hub.maintenance.get("allow_cleanup") is not True:
        return "未授权文件清理"
    if proof.get("layout") and hub.maintenance.get("allow_unlink") is not True:
        return "未授权合集写入"
    if (
        proof.get("hr") != 0
        or hub.sites.get(proof.get("site"), {}).get("clear_hr") is not True
    ):
        return "保种义务未解除或无法确认"
    return ""


def names(proof):
    if proof.get("layout"):
        return [f["dest"] for f in proof["layout"] if f["episode"] in proof["selected"]]
    return [proof["file"]]


def allocation(hub, row, proof):
    folder = storage.directory(hub, row, False)
    total = 0
    logical = 0
    for name in names(proof):
        storage.require(name and Path(name).name == name, "文件名异常")
        stat = (folder / name).lstat()
        storage.stamp(stat)
        total += stat.st_blocks * 512
        logical += stat.st_size
    storage.require(logical == proof["size"], "文件大小发生变化")
    return total


@router.get("")
def listing(req: Request, store: Store):
    hub = req.app.state.hub
    with store.transaction() as db:
        actor(db, req, True)
        rows = db.execute(QUERY + GROUP + " ORDER BY unused, o.id").fetchall()
        sites, plan, _ = storage.live_context(db)
    tasks = {}
    if rows and hub.qb:
        try:
            tasks = {t["hash"]: t for t in hub.qb.seeding_rows()}
        except packs.ERRORS:
            pass
    items = []
    for row in rows:
        p = json.loads(row["proof"])
        why = reason(row, p, hub)
        task = tasks.get(row["hash"]) if row["client"] == hub.client else None
        status = "待核对"
        seconds = None
        allocated = None
        try:
            allocated = allocation(hub, row, p)
        except packs.ERRORS:
            why = why or "挂载或文件身份待核对"
        try:
            storage.require(
                task
                and p["tag"] in [v.strip() for v in task["tags"].split(",")]
                and task["save_path"].rstrip("/") == p["path"]
                and task["added_on"] == p["added"],
                "下载器任务身份待核对",
            )
            seconds = task.get("seeding_time")
            matched, working = tracker_sites(
                task.get("trackers"), registry(sites).sites
            )
            storage.require(matched == {p["site"]}, "Tracker 归属待核对")
            if task["state"] in ACTIVE:
                status = "做种中" if p["site"] in working else "做种中，Tracker 异常"
                if (
                    not task.get("total_size")
                    or task.get("completed") != task["total_size"]
                ):
                    status += "（非整种）"
            else:
                status = (
                    "已停止" if task["state"] in ("pausedUP", "stoppedUP") else "未做种"
                )
        except packs.ERRORS:
            why = why or "下载器或 Tracker 待核对"
        items.append(
            dict(
                id=row["id"],
                title=row["title"],
                season=row["season"],
                site=row["label"],
                episodes=p.get("selected", []),
                size=p.get("size"),
                allocated=allocated,
                status=status,
                seconds=seconds,
                reason=why,
                extended=row["extended"],
            )
        )
    with store.transaction() as db:
        actor(db, req, True)
    return dict(items=items, minimum=plan["minimum"], checked=now())


def candidate(db, req, hub, oid):
    admin = actor(db, req, True)
    row = db.execute(QUERY + " AND o.id=?" + GROUP, (oid,)).fetchone()
    storage.require(row, "资源仍在使用或已移除，请刷新列表")
    p = json.loads(row["proof"])
    why = reason(row, p, hub)
    storage.require(not why, why)
    ctx = storage.live_context(db)
    site = next((s for s in ctx[0] if s["id"] == p["site"]), None)
    storage.require(
        site and site["enabled"] and site["revision"] == p["revision"], "站点授权已变化"
    )
    state = [
        admin["id"],
        admin["epoch"],
        oid,
        row["hash"],
        row["proof"],
        row["completed"],
        row["anchor"],
        row["refs"],
        row["last_ref"],
        row["unused"],
        row["extended"],
        ctx,
    ]
    return row, ctx, state


def check(store, req, oid, body=None):
    hub = req.app.state.hub
    with store.transaction() as db:
        row, ctx, state = candidate(db, req, hub, oid)
    if body and not now() < body.expires <= now() + 300:
        fail(412, "STALE", "确认已过期，请重新检查")
    p = json.loads(row["proof"])
    # inspect verifies the entire selected manifest, including pack boundaries.
    snap = storage.inspect(hub, row, ctx, p["selected"][0])
    snap["names"] = sorted(snap["marks"])
    snap["reclaim"] = True
    storage.require(
        sorted(names(p)) == snap["names"]
        and len(snap["names"]) == len(p["selected"])
        and sum(mark[2] for mark in snap["marks"].values()) == p["size"],
        "托管文件与选集范围不符",
    )
    snap["before"] = storage.space(hub, False)
    with store.transaction(True) as db:
        _, _, current = candidate(db, req, hub, oid)
        storage.require(current == state, "检查期间使用情况或保护规则已变化")
        expires = body.expires if body else now() + 300
        signature = cleanup.signature(
            ["reclaim", state, snap["marks"], snap["healthy_after"], expires]
        )
        if body is None:
            return dict(
                preview=signature,
                expires=expires,
                files=len(snap["names"]),
                size=p["size"],
                seconds=snap["hours"],
                healthyAfter=snap["healthy_after"],
                minimum=ctx[1]["minimum"],
                episodes=p["selected"],
            )
        # Expiry is checked at confirmation start. Full-file verification may take longer than five minutes.
        if not hmac.compare_digest(signature, body.preview):
            fail(412, "STALE", "确认已过期或文件、引用、保护条件发生变化，请重新检查")
        run = runs.begin(
            db,
            None,
            "reclaim",
            oid,
            "共享资源回收 · " + row["title"],
            "manual",
            p["site"],
            dict(
                files=len(snap["names"]),
                bytes=p["size"],
                minimum=ctx[1]["minimum"],
                healthyAfter=snap["healthy_after"],
            ),
        )
        cleanup.reserve(db, row, {"id": row["anchor"]}, snap, run)
        audit(db, req, state[0], state[0], "reclaim:" + run)
    confirmed = cleanup.dispatch(store, hub, row, snap)
    with store.transaction() as db:
        summary = db.execute(
            "SELECT summary FROM maintenance_runs WHERE id=?", (run,)
        ).fetchone()[0]
    return dict(confirmed=confirmed, summary=summary)


def execute(req, store, oid, body=None):
    with store.transaction() as db:
        actor(db, req, True)
    try:
        with req.app.state.hub.jobs:
            return check(store, req, oid, body)
    except packs.ERRORS as exc:
        msg = str(exc) if isinstance(exc, Problem) else "无法核对下载器、挂载或文件身份"
        fail(409, "PROTECTED", msg)


@router.post("/{oid}/preview")
def preview(oid: str, req: Request, store: Store):
    return execute(req, store, oid)


@router.post("/{oid}/confirm")
def confirm(oid: str, body: Confirmation, req: Request, store: Store):
    return execute(req, store, oid, body)
