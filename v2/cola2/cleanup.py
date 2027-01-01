"""Preview, claim, dispatch once, and reconcile personal removals and refill recycling."""

import hmac
import json
import secrets
from typing import Literal

from fastapi import APIRouter, Request
from pydantic import Field

from . import packs, runs, storage
from .common import Body, Store, fail, now, token
from .identity import actor
from .legacy.clients import Problem
from .subscriptions import owned

router = APIRouter(prefix="/me/cleanup")


class Rule(Body):
    days: int = Field(ge=0, le=3650)
    latest: int = Field(ge=0, le=999)
    hours: int = Field(ge=0, le=8760)
    history: bool = False
    preview: str = ""


class Confirm(Body):
    preview: str = ""


class Extend(Body):
    days: int = Field(ge=1, le=3650)


# A restart invalidates previews. A caller cannot mint a confirmation from GET data.
_PREVIEW_KEY = secrets.token_bytes(32)


def signature(value):
    return hmac.digest(
        _PREVIEW_KEY,
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode(),
        "sha256",
    ).hex()


def missing(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    return False


def rule(db, sid):
    row = db.execute("SELECT * FROM cleanup_rules WHERE sub=?", (sid,)).fetchone()
    return (
        dict(row)
        if row
        else dict(sub=sid, revision=0, days=0, hours=0, latest=0, cutoff=0)
    )


def entries(db, uid, hub, override=None):
    subs = {
        (r["work"], r["season"]): dict(r)
        for r in db.execute(
            "SELECT * FROM subscriptions WHERE owner=? AND status!='removed'", (uid,)
        )
    }
    rules = {s["id"]: rule(db, s["id"]) for s in subs.values()}
    if override:
        rules[override["sub"]] = override
    rows = db.execute(
        """SELECT r.*,r.rowid seq,o.completed,o.phase,o.client,o.proof,o.state,o.progress,
     EXISTS(SELECT 1 FROM records b WHERE b.operation=o.id AND (b.owner!=r.owner OR (b.id!=r.id AND b.episode=r.episode))) shared,
     m.created pending,m.checked lastCheck FROM records r JOIN operations o ON o.id=r.operation
     LEFT JOIN removals m ON m.target=o.id AND m.state='pending' AND m.record=r.id
     WHERE r.owner=? AND r.hidden_at IS NULL ORDER BY r.episode DESC,r.created DESC""",
        (uid,),
    ).fetchall()
    latest = {}
    result = []
    for r in rows:
        p = json.loads(r["proof"])
        sub = subs.get((r["work"], r["season"]), {})
        sid = sub.get("id")
        policy = rules.get(sid, {})
        days = policy.get("days", 0)
        ep = r["episode"]
        completed = r["completed"]
        recent = latest.setdefault(sid, set())
        if completed:
            recent.add(ep)
        due = (
            max(r["extended"] or 0, completed + 86400 * days)
            if days and completed
            else None
        )
        reason = ""
        path = ""
        if r["cleaned"]:
            reason = "已清理，保留历史覆盖"
        elif r["pending"]:
            reason = "移除回执待核实"
        elif r["phase"] not in ("active", "detached"):
            reason = "任务交接或移除中"
        elif r["shared"] or p.get("owner") != uid:
            reason = "共享或非本人托管任务，保留文件"
        elif r["client"] == "sandbox-v1":
            reason = "本地模拟，无实际文件"
        else:
            name = p.get("file") or next(
                (f["dest"] for f in p.get("layout", []) if f["episode"] == ep), ""
            )
            path = p.get("path", "") + "/" + name
            if r["pinned"]:
                reason = "永久保留"
            elif r["state"] != "accepted" or r["progress"] != 1 or not completed:
                reason = "等待全部完成并核对下载器"
            elif (
                p.get("hr") != 0
                or hub.sites.get(p.get("site"), {}).get("clear_hr") is not True
            ):
                reason = "保种义务未确认"
            elif len(recent) <= policy.get("latest", 0):
                reason = "保护最新集"
            elif hub.maintenance.get("allow_cleanup") is not True:
                reason = "未授权清理挂载"
            elif p.get("layout") and hub.maintenance.get("allow_unlink") is not True:
                reason = "未授权合集写入"
        auto = ""
        if not days:
            auto = "自动清理已关闭"
        elif r["seq"] <= policy["cutoff"]:
            auto = "未纳入历史"
        elif r["kind"] == "once" or p.get("sub") != sid:
            auto = "非本季托管订阅"
        elif len(json.loads(sub["policy"]).get("sources", {})) != 1:
            auto = "多站订阅不自动清理"
        if auto:
            due = None
        result.append(
            dict(
                id=r["id"],
                sub=sid,
                episode=ep,
                season=r["season"],
                title=r["title"],
                site=r["site"],
                operation=r["operation"],
                path=path,
                reason=reason,
                auto=auto,
                due=due,
                completed=completed,
                cleaned=r["cleaned"],
                pending=r["pending"],
                lastCheck=r["lastCheck"],
                pinned=bool(r["pinned"]),
                hours=policy.get("hours", 0),
                revision=policy.get("revision", 0),
                affected=p.get("selected", [])
                if path and r["phase"] != "detached"
                else [],
            )
        )
    return result, [
        dict(**rules[s["id"]], title=s["title"], season=s["season"])
        for s in subs.values()
    ]


@router.get("")
def listing(req: Request, store: Store):
    with store.transaction() as db:
        items, rules = entries(db, actor(db, req)["id"], req.app.state.hub)
        columns = (
            "id",
            "title",
            "season",
            "episode",
            "site",
            "reason",
            "auto",
            "due",
            "pending",
            "lastCheck",
            "pinned",
        )
        return dict(
            items=[{k: i[k] for k in columns} for i in items if not i["cleaned"]],
            rules=[
                {
                    k: r[k]
                    for k in (
                        "sub",
                        "title",
                        "season",
                        "revision",
                        "days",
                        "latest",
                        "hours",
                        "summary",
                    )
                    if k in r
                }
                for r in rules
            ],
        )


@router.get("/{rid}")
def file_detail(rid: str, req: Request, store: Store):
    with store.transaction() as db:
        return entry(db, actor(db, req)["id"], req.app.state.hub, rid)


@router.post("/rules/{sid}/{action}")
def policy(
    sid: str, action: Literal["preview", "save"], body: Rule, req: Request, store: Store
):
    with store.transaction(action == "save") as db:
        uid = actor(db, req)["id"]
        sub = owned(db, uid, sid)
        old = rule(db, sid)
        cutoff = (
            0
            if body.history
            else old["cutoff"]
            if old["days"]
            else db.execute(
                "SELECT coalesce(max(rowid),0) FROM records WHERE owner=?", (uid,)
            ).fetchone()[0]
        )
        new = dict(
            sub=sid,
            revision=old["revision"] + 1,
            days=body.days,
            hours=body.hours,
            latest=body.latest,
            cutoff=cutoff,
        )
        items = [
            i for i in entries(db, uid, req.app.state.hub, new)[0] if i["sub"] == sid
        ]
        sig = signature([uid, sub["revision"], new, items])
        if action == "save":
            if sig != body.preview:
                fail(412, "CHANGED", "规则或文件状态发生变化，请重新预览")
            db.execute(
                """INSERT OR REPLACE INTO cleanup_rules(sub,revision,days,latest,hours,cutoff,due)
                 VALUES(:sub,:revision,:days,:latest,:hours,:cutoff,:due)""",
                {**new, "due": now() if new["days"] else None},
            )
        return dict(items=items, preview=sig)


def entry(db, uid, hub, rid, *, recheck=False):
    item = next((i for i in entries(db, uid, hub)[0] if i["id"] == rid), None)
    if not item and recheck:
        raise Problem("记录已变化，保留文件")
    if not item:
        fail(404, "NOT_FOUND", "文件记录不存在")
    return item


@router.post("/{rid}/extend")
def extend(rid: str, body: Extend, req: Request, store: Store):
    with store.transaction(True) as db:
        item = entry(db, actor(db, req)["id"], req.app.state.hub, rid)
        if not item["due"] or item["cleaned"] or item["pending"]:
            fail(409, "NO_DUE", "该记录没有可延期的清理计划")
        due = max(item["due"], now()) + body.days * 86400
        if due > 253402300799:
            fail(422, "RANGE", "延期超出范围")
        db.execute("UPDATE records SET extended=? WHERE id=?", (due, rid))
        return dict(due=due)


def reserve(db, obj, item, snap, rid):
    oid = obj["id"]
    if item:
        db.execute("UPDATE operations SET phase='cleaning' WHERE id=?", (oid,))
    else:
        db.execute(
            "UPDATE seeds SET state='removing',note='正在回收，等待核实' WHERE id=?",
            (oid,),
        )
    db.execute(
        "INSERT INTO removals VALUES(?,?,?,?,NULL,'pending',?,?)",
        (token(), oid, item and item["id"], now(), json.dumps(snap), rid),
    )
    runs.finish(db, rid, "unknown", "移除回执待核实，不会重发")


def settle(store, hub, oid, retain=False):
    with store.transaction() as db:
        r = db.execute(
            "SELECT * FROM removals WHERE target=? AND state='pending'", (oid,)
        ).fetchone()
        if not r:
            return False
        seed = not r["record"]
        obj = db.execute(
            "SELECT * FROM seeds WHERE id=?"
            if seed
            else "SELECT * FROM operations WHERE id=?",
            (oid,),
        ).fetchone()
    snap = json.loads(r["snapshot"])
    with store.transaction(True) as db:
        db.execute("UPDATE removals SET checked=? WHERE id=?", (now(), r["id"]))
    folder = storage.directory(hub, obj, seed)
    task = hub.qb.find(obj["hash"])
    absent = not task and all(missing(folder / n) for n in snap["names"])
    if not absent:
        if snap.get("reclaim") or not retain or r["created"] + 60 > now():
            return False
        if task:
            if snap["detached"]:
                return False
            packs.owned(hub, obj, json.loads(obj["proof"]))
        elif not snap["pack"]:
            return False
        if any(
            storage.fingerprint(folder / n) != snap["marks"][n] for n in snap["names"]
        ):
            return False
    size = sum(snap["marks"][n][2] for n in snap["names"])
    note = "核对后永久保留，已发请求无法撤回"
    if absent:
        try:
            delta = storage.space(hub, seed) - snap["before"]
        except packs.ERRORS:
            delta = None
        note = f"已移除 {size} 字节 · 可用空间变化 " + (
            f"{delta:+} 字节" if delta is not None else "未知"
        )
        if delta is None or delta < size * 0.9:
            note += "，请核对回收站、快照及同期写入"
    with store.transaction(True) as db:
        db.execute(
            "UPDATE removals SET state=? WHERE id=?",
            ("done" if absent else "kept", r["id"]),
        )
        if seed:
            db.execute(
                "UPDATE seeds SET state='removed',note=? WHERE id=?", (note, oid)
            )
        elif snap.get("reclaim"):
            # Shared removals settle only after every selected file is absent.
            db.execute(
                "UPDATE records SET cleaned=? WHERE operation=? AND cleaned IS NULL",
                (now(), oid),
            )
            db.execute(
                "UPDATE operations SET phase='removed',transfer=NULL WHERE id=?", (oid,)
            )
        else:
            db.execute(
                "UPDATE records SET pinned=?,cleaned=? WHERE id=?",
                (not absent, now() if absent else None, r["record"]),
            )
            phase = "active" if task else "detached" if snap["pack"] else "removed"
            db.execute(
                "UPDATE operations SET phase=?,transfer=CASE WHEN ?='active' THEN transfer ELSE NULL END WHERE id=?",
                (phase, phase, oid),
            )
        runs.finish(db, r["run"], "success" if absent else "handled", note)
    return True


def dispatch(store, hub, obj, snap, seed=False):
    try:
        storage.remove(hub, obj, snap, seed)
    except packs.ERRORS:
        pass
    try:
        return settle(store, hub, obj["id"])
    except packs.ERRORS:
        return False


def process(store, hub, uid, record, *, req=None, confirm=None, expected=None):
    with store.transaction() as db:
        item = entry(db, uid, hub, record, recheck=req is None)
        storage.require(not item["reason"], item["reason"])
        if not req:
            storage.require(
                item == expected and item["due"] and item["due"] <= now(),
                "计划或到期时间已变化",
            )
        obj = db.execute(
            "SELECT * FROM operations WHERE id=?", (item["operation"],)
        ).fetchone()
        context = storage.live_context(db)
        previous = None
        if obj["phase"] == "detached":
            previous = json.loads(
                db.execute(
                    "SELECT snapshot FROM removals WHERE target=? ORDER BY rowid DESC",
                    (obj["id"],),
                ).fetchone()[0]
            )
    snap = storage.inspect(hub, obj, context, item["episode"], item["hours"], previous)
    sig = signature([item, snap["marks"], context[1]["revision"]])
    if req and confirm is None:
        with store.transaction() as db:
            actor(db, req)
            storage.require(
                entry(db, uid, hub, record, recheck=True) == item
                and storage.live_context(db) == context,
                "检查期间计划或权限已变化",
            )
        return dict(item=item, preview=sig)
    if req and sig != confirm:
        fail(412, "STALE", "原文件或保护条件变化，请重新预览")
    snap["before"] = storage.space(hub, False)
    with store.transaction(True) as db:
        if req:
            actor(db, req)
        storage.require(
            db.execute(
                "SELECT 1 FROM users WHERE id=? AND status='active'", (uid,)
            ).fetchone()
            and entry(db, uid, hub, record, recheck=True) == item
            and storage.live_context(db) == context,
            "计划或保护条件已变化",
        )
        rid = runs.begin(
            db,
            uid,
            "cleanup",
            record,
            item["title"]
            + (f" · 第 {item['episode']} 集" if item["episode"] else " · 电影"),
            "manual" if req else "scheduled",
            item["site"],
        )
        reserve(db, obj, item, snap, rid)
    return dict(confirmed=dispatch(store, hub, obj, snap))


@router.post("/{rid}/{action}")
def manual(
    rid: str,
    action: Literal["preview", "delete", "retain"],
    body: Confirm,
    req: Request,
    store: Store,
):
    hub = req.app.state.hub
    with hub.jobs:
        with store.transaction() as db:
            uid = actor(db, req)["id"]
            item = entry(db, uid, hub, rid)
        try:
            if action == "retain":
                if not item["pending"] or not settle(
                    store, hub, item["operation"], True
                ):
                    fail(409, "PENDING", "需满 60 秒并确认原任务与文件状态")
                return dict(confirmed=True)
            return process(
                store,
                hub,
                uid,
                rid,
                req=req,
                confirm=body.preview if action == "delete" else None,
            )
        except packs.ERRORS as exc:
            reason = (
                str(exc) if isinstance(exc, Problem) else "请核对下载器、挂载与文件身份"
            )
            if action == "delete":
                with store.transaction(True) as db:
                    runs.finish(
                        db,
                        runs.begin(
                            db,
                            uid,
                            "cleanup",
                            rid,
                            item["title"],
                            "manual",
                            item["site"],
                        ),
                        "failed",
                        reason,
                    )
            fail(409, "PROTECTED", reason)


def tick(store, hub):
    with store.transaction() as db:
        pending = db.execute(
            "SELECT target FROM removals WHERE state='pending'"
        ).fetchall()
        due = db.execute(
            """SELECT c.*,s.owner,s.title FROM cleanup_rules c JOIN subscriptions s ON c.sub=s.id JOIN users u ON u.id=s.owner
            WHERE days>0 AND c.due<=? AND s.status!='removed' AND u.status='active'""",
            (now(),),
        ).fetchall()
    for r in pending:
        try:
            with hub.jobs:
                settle(store, hub, r[0])
        except packs.ERRORS:
            pass
    for plan in due:
        sid, uid = plan["sub"], plan["owner"]
        with store.transaction(True) as db:
            if not db.execute(
                "UPDATE cleanup_rules SET due=? WHERE sub=? AND revision=?",
                (now() + 3600, sid, plan["revision"]),
            ).rowcount:
                continue
            items = [
                i
                for i in entries(db, uid, hub)[0]
                if i["sub"] == sid
                and i["due"]
                and i["due"] <= now()
                and not i["cleaned"]
                and not i["pending"]
            ]
            rid = runs.begin(
                db, uid, "cleanup", sid, plan["title"] + " · 到期检查", "scheduled"
            )
        reasons = []
        done = uncertain = 0
        for item in items:
            if item["reason"]:
                reasons.append(item["reason"])
                continue
            try:
                with hub.jobs:
                    if process(store, hub, uid, item["id"], expected=item)["confirmed"]:
                        done += 1
                    else:
                        uncertain += 1
            except packs.ERRORS as exc:
                reasons.append(
                    str(exc) if isinstance(exc, Problem) else "原文件或挂载无法核对"
                )
        summary = f"到期 {len(items)}，确认移除 {done}，待核实 {uncertain}" + "".join(
            " · " + x for x in dict.fromkeys(reasons)
        )
        with store.transaction(True) as db:
            runs.finish(
                db,
                rid,
                "partial"
                if uncertain
                else "skipped"
                if reasons and not done
                else "success",
                summary,
            )
            db.execute(
                "UPDATE cleanup_rules SET checked=?,summary=? WHERE sub=? AND revision=?",
                (now(), summary, sid, plan["revision"]),
            )
