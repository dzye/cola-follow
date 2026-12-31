"""Cross-site handoff. Never remove a torrent, never replay an uncertain command."""

import json

from fastapi import HTTPException

from . import packs
from .common import now
from .delivery import reserve
from .legacy.clients import Problem
from .protection import floor, settings
from .sites import find_site, permit, snapshot
from .subscriptions import authenticated, fresh_site, releases

COUNTERS = ("downloaded", "uploaded", "completed", "progress")
IDLE = ("num_seeds", "num_leechs", "dlspeed", "upspeed")


def zero(row, k):
    return type(row.get(k)) in (float, int) and row[k] == 0


def idle(row, states=("stalledDL",)):
    return (
        row.get("state") in states
        and all(zero(row, k) for k in COUNTERS + IDLE)
        and all(
            k not in row or zero(row, k)
            for k in ("uploaded_session", "downloaded_session")
        )
        and not row.get("force_start")
        and type(row.get("size")) is int
        and row["size"] > 0
        and row.get("amount_left") == row["size"]
    )


def view(hub, op, p):
    row = packs.owned(hub, op, p)
    if type(row.get("added_on")) is not int or abs(row["added_on"] - p["sent"]) > 120:
        raise Problem("任务身份变化")
    files = hub.qb.files(op["hash"])
    if p.get("layout"):
        packs.mapped(p, files)
    elif (
        len(files) != 1
        or files[0]["index"] != 0
        or files[0]["name"] != p["file"]
        or files[0]["size"] != p["size"]
        or not files[0].get("priority")
    ):
        raise Problem("文件归属已变化")
    if row.get("size") != p["size"]:
        raise Problem("选集大小变化")
    moved = any(
        type(row.get(k)) in (int, float) and row[k] > 0
        for k in COUNTERS + ("downloaded_session", "uploaded_session")
    ) or any(not zero(f, "progress") for f in files)
    return row, moved


def verify(db, sub, old, p, plan, sites):
    user = authenticated(db, sub)
    actual = db.execute("SELECT * FROM operations WHERE id=?", (old["id"],)).fetchone()
    if (
        actual["transferred"]
        or actual["state"] != "accepted"
        or actual["phase"] not in ("active", "switching")
        or actual["last_sample"] is None
        and old["last_sample"] is not None
    ):
        raise Problem("任务状态已变化")
    if settings(db) != plan or user["epoch"] != p["epoch"]:
        raise Problem("策略或凭据已变更")
    rows = snapshot(db)
    for site in sites:
        current = find_site(rows, site["id"])
        if not permit(current, user, True) or current["revision"] != site["revision"]:
            raise Problem("来源授权已变更")
    if db.execute(
        """SELECT 1 FROM records WHERE operation=? AND (pinned OR owner!=? OR kind!='check')""",
        (old["id"], sub["owner"]),
    ).fetchone():
        raise Problem("受保护任务")
    if [
        r[0]
        for r in db.execute(
            "SELECT episode FROM claims WHERE operation=? ORDER BY episode",
            (old["id"],),
        )
    ] != p["selected"]:
        raise Problem("关联已变化")
    return user


def stamp(store, op, msg, moved=False):
    with store.transaction(True) as db:
        db.execute(
            """UPDATE operations SET since=NULL,hits=0,last_sample=NULL,note=?,
        transferred=max(transferred,?) WHERE id=? AND phase='active'""",
            (msg, int(moved), op["id"]),
        )
    return msg


def observe(store, sub, old, plan, interval):
    ts = now()
    version = str((sub["revision"], plan["revision"]))
    last = old["last_sample"]
    reset = (
        last is None
        or ts < last
        or ts - last > interval * 120 + 60
        or old["sampled_plan"] != version
    )
    since = ts if reset else old["since"]
    hits = 1 if reset else old["hits"] + int(ts > last)
    with store.transaction(True) as db:
        db.execute(
            "UPDATE operations SET since=?,hits=?,last_sample=?,sampled_plan=?,note=? WHERE id=?",
            (
                since,
                hits,
                ts,
                version,
                f"零传输停滞 {hits} 次 · {(ts - since) // 60} 分钟",
                old["id"],
            ),
        )
    return hits >= plan["observations"] and ts - since >= plan["minutes"] * 60


def candidate(store, hub, sub, old, p, rows, sources, policy):
    start = [s["id"] for s in sources].index(p["site"]) + 1
    for s in sources[start:]:
        if (
            not s["handoff"]
            or s["id"] in p["visited"]
            or policy["sources"][s["id"]] != s["revision"]
            or s["adapter"] != "nexusphp"
        ):
            continue
        try:
            for item in releases(store, hub, sub, rows, s, policy):
                if item["hash"] == old["hash"] or (
                    item["episodes"]
                    and not set(p["selected"]).issubset(item["episodes"])
                ):
                    continue
                if item["hash"]:
                    with store.transaction() as db:
                        if db.execute(
                            "SELECT 1 FROM operations WHERE client=? AND hash=?",
                            (hub.client, item["hash"]),
                        ).fetchone():
                            continue
                fresh_site(store, sub, s)
                choice, raw = hub.prepare(rows, s, item, automatic=True)
                if choice["hash"] == old["hash"] or not set(p["selected"]).issubset(
                    choice["episodes"]
                ):
                    continue
                if choice["episodes"] != p["selected"] and not choice.get("partial"):
                    continue
                size = (
                    sum(
                        f["size"]
                        for f in choice.get("layout", [])
                        if f["episode"] in p["selected"]
                    )
                    or choice["size"]
                )
                if size > p["size"]:
                    continue
                with store.transaction() as db:
                    if db.execute(
                        "SELECT 1 FROM operations WHERE hash=? AND client=?",
                        (choice["hash"], hub.client),
                    ).fetchone():
                        continue
                if hub.qb.find(choice["hash"]):
                    continue
                return s, choice, raw
        except packs.ERRORS:
            continue
    return None


def require_idle(hub, op, p, stopped=False):
    row, moved = view(hub, op, p)
    if moved or not idle(row, packs.STOPPED if stopped else ("stalledDL",)):
        raise Problem("任务已变化，取消换源")
    return row


def handoff(store, hub, sub, old, p, plan, rows, original, target, choice, raw):
    sites = [original, target]

    def recheck():
        with store.transaction() as db:
            verify(db, sub, old, p, plan, sites)
        hub.detail(rows, original, {**p, "hash": old["hash"]})
        hub.recheck(rows, target, choice)

    recheck()
    require_idle(hub, old, p)
    with store.transaction(True) as db:
        u = verify(db, sub, old, p, plan, sites)
        previous = dict(
            db.execute("SELECT * FROM operations WHERE id=?", (old["id"],)).fetchone()
        )
        previous.update(elapsed=(now() - previous["since"]) // 60)
        oid = reserve(db, u, choice, p["selected"], "check", hub, sub, previous)
        db.execute(
            "INSERT INTO switches VALUES(?,?,?,NULL,'staging')", (old["id"], oid, now())
        )
        db.execute(
            "UPDATE operations SET phase='switching',note='换源交接中，若中断请核对两份任务' WHERE id=?",
            (old["id"],),
        )
        db.execute("UPDATE operations SET state='unknown' WHERE id=?", (oid,))
        new = db.execute("SELECT * FROM operations WHERE id=?", (oid,)).fetchone()
    proof = json.loads(new["proof"])
    stop_sent = started = False
    try:
        if not hub.send(new, raw, stopped=True):
            raise Problem("目标任务已存在")
        packs.configure(store, hub, new, proof)
        recheck()
        require_idle(hub, new, proof, True)
        require_idle(hub, old, p)
        with store.transaction(True) as db:
            verify(db, sub, old, p, plan, sites)
            db.execute("UPDATE switches SET state='stopping' WHERE candidate=?", (oid,))
        floor(hub.qb, rows, plan["minimum"], old["hash"])
        require_idle(hub, old, p)
        with store.transaction() as db:
            verify(db, sub, old, p, plan, sites)
        require_idle(hub, new, proof, True)
        stop_sent = True
        hub.qb.stop(old["hash"])
        packs.wait_for(lambda: packs.owned(hub, old, p, True))
        recheck()
        require_idle(hub, new, proof, True)
        require_idle(hub, old, p, True)
        with store.transaction(True) as db:
            verify(db, sub, old, p, plan, sites)
            db.execute("UPDATE switches SET state='starting' WHERE candidate=?", (oid,))
        started = True
        hub.qb.start(new["hash"])

        def confirmed():
            row, _ = view(hub, new, proof)
            if row.get("state") not in (
                "queuedDL",
                "downloading",
                "stalledDL",
                "forcedDL",
                "uploading",
                "stalledUP",
                "forcedUP",
            ):
                raise Problem("启动待核对")

        packs.wait_for(confirmed)
        require_idle(hub, old, p, True)
        msg = "已跨站换源 · " + original["label"] + " → " + target["label"]
        with store.transaction(True) as db:
            db.execute(
                "UPDATE claims SET operation=? WHERE operation=?", (oid, old["id"])
            )
            db.execute(
                "UPDATE records SET operation=?,site=?,release=? WHERE operation=?",
                (oid, target["label"], choice["release"], old["id"]),
            )
            db.execute(
                "UPDATE operations SET phase='retired',note='已停用，保留文件' WHERE id=?",
                (old["id"],),
            )
            db.execute(
                "UPDATE operations SET phase='active',state='accepted',note=? WHERE id=?",
                (msg, oid),
            )
            db.execute(
                "UPDATE switches SET state='complete',finished=? WHERE candidate=?",
                (now(), oid),
            )
        return msg
    except (*packs.ERRORS, HTTPException):
        uncertain = started
        if stop_sent and not started:
            uncertain = True
            try:
                packs.owned(hub, new, proof, True)
                row, moved = view(hub, old, p)
                if moved:
                    with store.transaction(True) as db:
                        db.execute(
                            "UPDATE operations SET transferred=1 WHERE id=?",
                            (old["id"],),
                        )
                if row["state"] in packs.STOPPED:
                    hub.qb.start(old["hash"])

                    def restored():
                        current, _ = view(hub, old, p)
                        if current["state"] not in (
                            "downloading",
                            "stalledDL",
                            "uploading",
                            "stalledUP",
                        ):
                            raise Problem("恢复状态待核对")

                    packs.wait_for(restored)
                    uncertain = False
            except packs.ERRORS:
                pass
        msg = "换源未决，核对两份任务" if uncertain else "换源已取消，保留原任务"
        with store.transaction(True) as db:
            db.execute(
                "UPDATE switches SET state=?,finished=? WHERE candidate=?",
                ("held" if uncertain else "cancelled", now(), oid),
            )
            db.execute(
                "UPDATE operations SET phase=?,note=?,hits=0,since=NULL,last_sample=NULL WHERE id=?",
                ("held" if uncertain else "active", msg, old["id"]),
            )
            db.execute(
                "UPDATE operations SET phase=?,note=? WHERE id=?",
                ("held" if uncertain else "cancelled", msg, oid),
            )
        return msg


def monitor(store, hub, sink, sub, policy, rows, sources):
    if not hub.qb:
        return []
    with store.transaction() as db:
        plan = settings(db)
        ops = db.execute(
            """SELECT * FROM operations WHERE phase='active' AND state='accepted' AND transferred=0
          AND client=? AND json_extract(proof,'$.sub')=? AND json_extract(proof,'$.automatic')=1""",
            (hub.client, sub["id"]),
        ).fetchall()
    messages = []
    for old in ops:
        p = json.loads(old["proof"])
        original = find_site(sources, p["site"])
        if (
            not plan["minutes"]
            or p.get("generation") != policy.get("generation")
            or not original
            or not original["handoff"]
            or p["version"] != hub.version
            or p.get("hr") != 0
            or policy["sources"][original["id"]] != original["revision"]
            or min(p["selected"]) < sub["start"]
        ):
            stamp(store, old, "自动换源关闭或条件变化")
            continue
        try:
            with hub.jobs:
                with store.transaction() as db:
                    verify(db, sub, old, p, plan, [original])
                row, moved = view(hub, old, p)
                if moved:
                    stamp(store, old, "已发生传输，禁止自动换源", True)
                    continue
                if not idle(row):
                    stamp(store, old, "")
                    continue
                if not observe(store, sub, old, plan, policy.get("interval", 30)):
                    continue
                if p["changes"] >= plan["limit_count"]:
                    messages.append(stamp(store, old, "已到换源上限"))
                    continue
                if now() - p["last_change"] < plan["cooldown"] * 3600:
                    messages.append("换源冷却中")
                    continue
                try:
                    floor(hub.qb, rows, plan["minimum"], old["hash"])
                except packs.ERRORS:
                    messages.append(
                        stamp(store, old, "做种数不足或无法核实，保留原任务")
                    )
                    continue
                found = candidate(store, hub, sub, old, p, rows, sources, policy)
                if found:
                    messages.append(
                        handoff(store, hub, sub, old, p, plan, rows, original, *found)
                    )
                else:
                    messages.append("未找到符合条件的后续来源")
        except (*packs.ERRORS, HTTPException):
            messages.append(stamp(store, old, "换源条件不满足，保留原任务"))
    return messages
