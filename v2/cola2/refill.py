"""Independent, per-site opt-in. Observations advance only in scheduled rounds."""

import json
import secrets
from typing import Literal

from fastapi import APIRouter, Request
from pydantic import Field

from . import cleanup, packs, protection, runs, storage
from .common import Body, Store, digest, fail, now, token
from .identity import actor, audit, revision
from .legacy import refill_sources as source
from .legacy.clients import Problem
from .legacy.seeding import ACTIVE, inventory
from .sites import find_site, registry, snapshot

router = APIRouter(prefix="/admin/refill")


class Policy(Body):
    enabled: bool = False
    sites: list[str] = Field(default_factory=list, max_length=32)
    minutes: int = Field(default=5, ge=1, le=1440)
    rounds: int = Field(default=3, ge=1, le=100)
    parallel: int = Field(default=1, ge=1, le=10)
    max_mb: int = Field(default=1000, ge=1, le=1000000)
    min_seeds: int = Field(default=1, ge=1, le=1000000)
    reserve_gb: int = Field(default=50, ge=0, le=1000000)
    days: int = Field(default=0, ge=0, le=3650)
    order: Literal["small", "popular"] = "small"
    free: Literal["prefer", "only", "any"] = "prefer"
    hr: Literal["exclude", "known", "all"] = "exclude"


def due(job, p):
    days = json.loads(job["proof"])["days"]
    if days and p["days"] and job["completed"]:
        return job["completed"] + max(days, p["days"]) * 86400


def settings(db):
    row = dict(db.execute("SELECT * FROM refill").fetchone())
    row["policy"] = Policy.model_validate_json(row["policy"]).model_dump()
    row["observed"] = json.loads(row["observed"])
    return row


def ready(hub):
    try:
        storage.root(hub, True)
        return hub.maintenance.get("allow_refill") is True
    except packs.ERRORS:
        return False


def eligible(s, hub):
    return (
        s
        and s["enabled"]
        and s["kind"] not in ("music", "private")
        and s["adapter"] in ("nexusphp", "colapt")
        and hub.secret(s)
    )


@router.get("")
def get(req: Request, store: Store):
    hub = req.app.state.hub
    with store.transaction() as db:
        actor(db, req, True)
        data = settings(db)
        data.update(
            ready=ready(hub),
            directory=hub.maintenance.get("refill_directory"),
            minimum=protection.settings(db)["minimum"],
            sites=[
                dict(id=s["id"], label=s["label"])
                for s in snapshot(db)
                if eligible(s, hub)
            ],
        )
        data["observed"].pop("_key", None)
        return data


@router.get("/jobs")
def job_list(req: Request, store: Store):
    hub = req.app.state.hub
    with store.transaction() as db:
        actor(db, req, True)
        data = settings(db)
        jobs = db.execute(
            """SELECT * FROM seeds WHERE state IN ('pending','removing') OR id IN (SELECT id FROM seeds ORDER BY rowid DESC LIMIT 20) ORDER BY rowid DESC"""
        )
        return [
            dict(
                id=j["id"],
                site=j["site"],
                created=j["created"],
                client=j["client"][:15],
                state=j["state"],
                note=j["note"],
                due=due(j, data["policy"]),
                canCheck=j["state"] == "pending"
                and j["created"] + 600 <= now()
                and hub.client == j["client"],
            )
            for j in jobs
        ]


@router.patch("")
def save(body: Policy, req: Request, store: Store):
    hub = req.app.state.hub
    with store.transaction(True) as db:
        u = actor(db, req, True)
        revision(req, settings(db))
        rows = snapshot(db)
        if body.enabled and (
            not body.sites
            or not ready(hub)
            or any(not eligible(find_site(rows, k), hub) for k in body.sites)
        ):
            fail(409, "BINDING", "请检查独立下载器、补种目录、站点及补种授权")
        if len(set(body.sites)) != len(body.sites):
            fail(422, "SITE", "请勿重复选择站点")
        db.execute(
            "UPDATE refill SET revision=revision+1,policy=?,observed='{}',due=?,summary='',checked=NULL",
            (
                body.model_dump_json(),
                now() + body.minutes * 60 if body.enabled else None,
            ),
        )
        audit(db, req, u["id"], u["id"], "refill-update")
    return {"saved": True}


@router.post("/{jid}/skip")
def skip(jid: str, req: Request, store: Store):
    hub = req.app.state.hub
    with hub.jobs:
        with store.transaction() as db:
            actor(db, req, True)
            j = db.execute(
                "SELECT * FROM seeds WHERE id=? AND state='pending' AND created<=?",
                (jid, now() - 600),
            ).fetchone()
        if not j:
            fail(409, "PENDING", "只有未决满十分钟的任务可以核对跳过")
        try:
            path = storage.directory(hub, j, True)
            proof = json.loads(j["proof"])
            rows = hub.qb.seeding_rows()
            storage.other_tasks(rows, j["hash"], proof["path"])
            if (
                hub.qb.find(j["hash"])
                or any(
                    j["hash"]
                    in (row.get("hash"), row.get("infohash_v1"), row.get("infohash_v2"))
                    or proof["tag"] in row.get("tags", "")
                    or proof["path"] == row.get("save_path")
                    for row in rows
                )
                or not cleanup.missing(path)
                and any(path.iterdir())
            ):
                raise Problem("仍有任务或文件")
        except packs.ERRORS:
            fail(409, "PRESENT", "未能确认原下载器无任务且专属目录为空，继续保留")
        with store.transaction(True) as db:
            actor(db, req, True)
            db.execute(
                "UPDATE seeds SET state='skipped', note='已核对，保留防重记录' WHERE id=?",
                (jid,),
            )
            runs.finish(
                db,
                runs.begin(db, None, "refill", jid, "核对补种", "manual", j["site"]),
                "handled",
                "原任务与文件均不存在，已跳过",
            )
    return {"skipped": True}


def reconcile(store, hub, j):
    p = json.loads(j["proof"])
    row = packs.owned(hub, j, p)
    storage.require(
        type(row.get("added_on")) is int
        and abs(row["added_on"] - j["created"]) <= 120
        and row.get("total_size") == p["size"]
        and row.get("auto_tmm") is False,
        "补种任务身份无法核实",
    )
    p["added"] = row["added_on"]
    done = (
        row.get("completion_on")
        if row.get("completed") == p["size"] and row.get("progress") == 1
        else None
    )
    complete = type(done) is int and 0 < done <= now()
    active = complete and row.get("state") in ACTIVE
    with store.transaction(True) as db:
        db.execute(
            "UPDATE seeds SET proof=?,state='active',completed=?,note=? WHERE id=?",
            (
                json.dumps(p),
                done if complete else None,
                "做种中" if active else "在途、暂停或异常，占用并发",
                j["id"],
            ),
        )
        if j["state"] == "pending":
            runs.finish(
                db,
                runs.begin(db, None, "refill", j["id"], "补种交付", "event", j["site"]),
                "success",
                "原下载器已确认",
            )
    return active


def same(db, guard):
    return guard == (settings(db)["revision"], protection.settings(db), snapshot(db))


def recycle(store, hub, j, guard):
    with store.transaction() as db:
        context = storage.live_context(db)
    snap = storage.inspect(hub, j, context)
    snap["before"] = storage.space(hub, True)
    with store.transaction(True) as db:
        storage.require(
            same(db, guard) and storage.live_context(db) == context, "回收期间策略变化"
        )
        rid = runs.begin(
            db, None, "refill", j["id"], "补种回收", "scheduled", j["site"]
        )
        cleanup.reserve(db, j, None, snap, rid)
    return cleanup.dispatch(store, hub, j, snap, True)


def duplicate(db, hub, key):
    reserved = db.execute(
        "SELECT canonical FROM legacy_hashes WHERE hash=?", (key,)
    ).fetchone()
    if reserved:
        return reserved
    return db.execute(
        "SELECT id FROM operations WHERE client=? AND hash=? UNION SELECT id FROM seeds WHERE client=? AND hash=?",
        (hub.client, key, hub.client, key),
    ).fetchone()


def capacity(store, hub, key, p, guard):
    """Count a managed in-flight task once, reserve remaining bytes across sites."""
    rows = hub.qb.seeding_rows()
    reg = registry(guard[2]).sites
    stats, _, _ = inventory(hub.qb, registry=reg, rows=rows)
    by_hash = {r["hash"]: r for r in rows}
    with store.transaction() as db:
        jobs = db.execute(
            "SELECT * FROM seeds WHERE client=? AND state IN ('active','pending','removing')",
            (hub.client,),
        ).fetchall()
    busy = uncounted = reserved = 0
    for j in jobs:
        obj = by_hash.get(j["hash"])
        size = json.loads(j["proof"])["size"]
        left = obj and obj.get("amount_left")
        reserved += (
            left if type(left) is int and left >= 0 and j["state"] == "active" else size
        )
        if j["site"] != key:
            continue
        storage.require(j["state"] == "active" and obj, "原下载器任务待核对，暂停新增")
        own = inventory(hub.qb, registry=reg, rows=[obj])[0][key]
        if not own["healthy"]:
            busy += 1
            uncounted += int(not own["downloading"])
    st = stats[key]
    transit = uncounted + st["downloading"]
    gap = max(0, guard[1]["minimum"] - st["healthy"] - transit)
    summary = f"健康 {st['healthy']}，在途或占用 {transit}，缺口 {gap}"
    return min(p["parallel"] - busy, gap), reserved, summary


def submit(store, hub, s, p, guard, limit):
    k = s["id"]
    client = hub.catalog(guard[2])
    secret = hub.secret(s)

    def current():
        with store.transaction() as db:
            return same(db, guard)

    rows = source.candidates(client, k, secret, p)
    count = 0
    for candidate in rows[:30]:
        if count >= limit:
            break
        if not current():
            raise Problem("补种策略已经变化")
        key = candidate.digest.lower()
        if key:
            with store.transaction() as db:
                if duplicate(db, hub, key):
                    continue
            if hub.qb.find(key):
                continue
        room, reserved, _ = capacity(store, hub, k, p, guard)
        if room <= 0:
            break
        needed = p["reserve_gb"] * 10**9 + reserved + candidate.size
        if storage.available(hub) < needed:
            if count:
                break
            raise Problem("补种目录预留空间不足")
        key, raw = source.download(client, k, secret, candidate, p, current)
        if hub.qb.find(key):
            continue
        room, reserved, _ = capacity(store, hub, k, p, guard)
        if room <= 0:
            break
        needed = p["reserve_gb"] * 10**9 + reserved + candidate.size
        oid = token()
        path, local = storage.root(hub, True)
        storage.require(
            not (local / oid).exists()
            and not (local / oid).is_symlink()
            and storage.available(hub) >= needed,
            "补种目录冲突或空间不足",
        )
        proof = dict(
            site=k,
            version=hub.version,
            tag="cola-" + secrets.token_hex(16),
            path=path + "/" + oid,
            size=candidate.size,
            days=p["days"] if source.obligation(k, candidate.hr) == "clear" else 0,
            hr=0 if source.obligation(k, candidate.hr) == "clear" else None,
        )
        with store.transaction(True) as db:
            storage.require(same(db, guard), "站点或策略变化")
            if duplicate(db, hub, key):
                continue
            db.execute(
                "INSERT INTO seeds(id,client,hash,site,proof,created,state,note) VALUES(?,?,?,?,?,?,'pending','提交回执待核实')",
                (oid, hub.client, key, k, json.dumps(proof), now()),
            )
            job = db.execute("SELECT * FROM seeds WHERE id=?", (oid,)).fetchone()
        try:
            hub.qb.add(
                raw, proof["path"], stopped=False, tag=proof["tag"], keep_seeding=True
            )
            reconcile(store, hub, job)
        except packs.ERRORS:
            return "unknown", "提交回执待核实，本站暂停新增"
        count += 1
    return (
        ("success", f"新增 {count} 份独立补种")
        if count
        else ("skipped", "近期无合格候选，已过滤体积、费用、保种、人数及重复任务")
    )


def station(store, hub, s, p, guard, n):
    k = s["id"]
    minimum = guard[1]["minimum"]
    if not minimum:
        return "skipped", "下限为 0，暂停补种与回收", 0
    if not ready(hub) or not eligible(s, hub):
        return "failed", "请核对站点授权、下载器和独立目录", 0
    with store.transaction() as db:
        jobs = db.execute(
            "SELECT * FROM seeds WHERE site=? AND state IN ('active','pending','removing')",
            (k,),
        ).fetchall()
    blocked = False
    for j in jobs:
        if j["state"] == "removing":
            return "unknown", "正在回收，暂停新增", 0
        try:
            active = reconcile(store, hub, j)
        except packs.ERRORS:
            with store.transaction(True) as db:
                db.execute(
                    "UPDATE seeds SET note='原下载器回执或归属待核对' WHERE id=?",
                    (j["id"],),
                )
            return "unknown", "原下载器回执或归属待核对，暂停新增", 0
        if active and due(j, p) and due(j, p) <= now():
            try:
                if not recycle(store, hub, j, guard):
                    return "unknown", "补种回收回执待核实，暂停新增", 0
            except packs.ERRORS:
                blocked = True
                with store.transaction(True) as db:
                    db.execute(
                        "UPDATE seeds SET note='回收受阻，请检查下限、保种义务与独立文件' WHERE id=?",
                        (j["id"],),
                    )
    need, _, summary = capacity(store, hub, k, p, guard)
    if blocked:
        summary += " · 回收受保护"
    if need <= 0:
        return "success", summary, 0
    n += 1
    if n < p["rounds"]:
        return "success", summary + f" · 连续 {n}/{p['rounds']} 轮", n
    status, note = submit(store, hub, s, p, guard, need)
    return status, summary + " · " + note, 0


def tick(store, hub):
    with store.transaction() as db:
        data = settings(db)
        p = data["policy"]
        if not p["enabled"] or not data["due"] or data["due"] > now():
            return
        guard = (data["revision"], protection.settings(db), snapshot(db))
    fingerprint = digest(json.dumps(guard) + str(hub.client) + hub.version)
    observed = (
        data["observed"]
        if data["observed"].get("_key") == fingerprint
        else {"_key": fingerprint}
    )
    summaries = []
    for k in p["sites"]:
        s = find_site(guard[2], k)
        with store.transaction(True) as db:
            if not same(db, guard):
                return
            rid = runs.begin(
                db,
                None,
                "refill",
                k,
                "自动补种 · " + (s["label"] if s else k),
                "scheduled",
                k,
            )
        try:
            with hub.jobs:
                if not s:
                    raise Problem("站点已移除")
                status, note, observed[k] = station(
                    store, hub, s, p, guard, observed.get(k, 0)
                )
        except packs.ERRORS as exc:
            status, note, observed[k] = (
                "failed",
                str(exc)
                if isinstance(exc, Problem)
                else "补种检查失败，请核对站点、文件和下载器",
                0,
            )
        summaries.append(k + " " + note)
        with store.transaction(True) as db:
            runs.finish(db, rid, status, note)
    with store.transaction(True) as db:
        if same(db, guard):
            db.execute(
                "UPDATE refill SET observed=?,due=?,checked=?,summary=?",
                (
                    json.dumps(observed),
                    now() + p["minutes"] * 60,
                    now(),
                    " · ".join(summaries) or "未授权站点",
                ),
            )
