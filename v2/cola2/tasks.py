"""Role-scoped projections over the original business records and receiver snapshots."""

import calendar
import json
import logging
import threading
from collections import Counter, defaultdict
from datetime import date, timedelta
from typing import Literal

from fastapi import APIRouter, Query, Request
from pydantic import Field

from . import attendance, delivery, runs
from .attendance import day_at, stamp
from .common import Body, Store, fail, now
from .identity import actor, audit, revision

router = APIRouter()
GOOD = {"success", "handled"}
ISSUE = {"failed", "unknown", "partial", "missed"}
TRANSFER = {
    "paused": "已暂停",
    "downloading": "下载中",
    "uploading": "上传中",
    "seeding": "等待上传",
    "stalled": "等待连接",
    "waiting": "队列中",
    "checking": "校验中",
    "moving": "移动中",
    "error": "下载器报错",
    "missing": "文件缺失",
    "unknown": "等待核对",
}


def personal(db, uid, begin, *, evidence=True):
    plans = []
    for s in db.execute(
        "SELECT * FROM subscriptions WHERE owner=? AND status!='removed'", (uid,)
    ):
        p = json.loads(s["policy"])
        plans.append(
            dict(
                id=s["id"],
                title=s["title"],
                kind="follow",
                enabled=s["status"] == "active",
                interval=p.get("interval", 30) if p.get("automatic") else None,
                revision=s["revision"],
                due=s["due"],
                checked=s["checked"],
                summary=s["summary"],
                start=s["start"],
                season=s["season"],
            )
        )
    events = []
    for c in db.execute(
        """SELECT c.*,s.title FROM checks c JOIN subscriptions s ON s.id=c.subscription AND s.owner=c.owner
                        WHERE c.owner=? AND c.created>=? ORDER BY c.created DESC,c.rowid DESC""",
        (uid, begin),
    ):
        t = c["started"] or c["created"]
        events.append(
            dict(
                id=c["id"],
                object=c["subscription"],
                title=c["title"],
                day=day_at(t).isoformat(),
                kind="follow",
                started=c["started"],
                ended=None if c["outcome"] == "running" else c["created"],
                trigger=c["trigger_kind"] or "unknown",
                summary=c["summary"],
                status=c["outcome"] or "legacy",
                triggered=True,
                conditions=json.loads(c["conditions"] or "{}"),
            )
        )
    groups = {}
    # Full per-episode evidence is only needed when opening one delivery.
    query = (
        delivery.READ
        if evidence
        else """SELECT r.id,r.payload batch,r.title,r.work,r.kind,
      r.created,r.episode,r.site,r.reused,r.cleaned,o.state,o.phase,o.transfer,
      o.client='sandbox-v1' sample FROM visible_records r JOIN operations o ON o.id=r.operation WHERE r.owner=?"""
    )
    for row in db.execute(
        query + """ AND r.created>=? ORDER BY r.created DESC,r.record_seq DESC""",
        (uid, begin),
    ):
        if evidence:
            r = delivery.present(row)
        else:
            r = dict(row)
            r["title"] = r["title"] or delivery.CATALOG.get(r["work"], "历史记录")
            if r["phase"] in ("held", "switching"):
                r["state"] = "unknown"
        # One personal submission can contain multiple episodes, or reuse existing claims.
        key = row["batch"]
        if key not in groups:
            groups[key] = dict(
                id=r["id"],
                title=r["title"],
                day=day_at(r["created"]).isoformat(),
                kind="delivery",
                started=r["created"],
                ended=None,
                trigger="event" if r["kind"] == "check" else "manual",
                site=r["site"],
                status="success",
                triggered=True,
                items=[],
                related=r["kind"] == "check",
            )
        entry = groups[key]
        state = r["transfer"]
        if r["state"] != "accepted" or state == "unknown":
            entry["status"] = "unknown"
        elif state in ("error", "missing"):
            entry["status"] = "failed"
        entry["items"].append(
            dict(
                id=r["id"],
                episode=r["episode"],
                checked=r.get("checked"),
                progress=r.get("progress"),
                **{
                    k: r[k]
                    for k in (
                        "pack",
                        "sample",
                        "selectionProgress",
                        "wholeProgress",
                        "stationStatus",
                        "stationChecked",
                        "cleaned",
                    )
                    if evidence
                },
                reused=r["reused"],
                transfer="已清理"
                if r["cleaned"]
                else "已脱离做种"
                if r["phase"] == "detached"
                else TRANSFER.get(state) or ("模拟已接收" if r["sample"] else "已接收")
                if r["state"] == "accepted"
                else "待核对",
            )
        )
    for g in groups.values():
        counts = Counter(x["reused"] for x in g["items"])
        g["summary"] = " · ".join(
            [
                *(
                    ["历史交付"]
                    if counts[None]
                    else [f"新增 {counts[0]}，复用 {counts[1]}"]
                ),
                *dict.fromkeys(x["transfer"] for x in g["items"]),
            ]
        )
        events.append(g)
    return plans, events


def metrics(rows):
    real = [e for e in rows if e["triggered"] and not e.get("related")]
    counts = Counter(e["status"] for e in real)
    return dict(
        total=len(real),
        success=sum(counts[k] for k in GOOD),
        running=counts["running"],
        issues=sum(counts[k] for k in ISSUE),
        other=sum(v for k, v in counts.items() if k not in GOOD | ISSUE | {"running"}),
        expected=sum(not e.get("related") for e in rows),
        done=sum(e["status"] in GOOD and not e.get("related") for e in rows),
        failed=sum(e["status"] in ("failed", "partial") for e in rows),
        unknown=sum(e["status"] == "unknown" for e in rows),
        pending=sum(e["status"] == "pending" for e in rows),
        missed=sum(e["status"] == "missed" for e in rows),
    )


def month_report(first, last, today, days, events):
    end = min(last, today - timedelta(days=1))
    done = expected = full = streak = 0
    gap = False
    cursor = end
    while cursor >= first:
        key = cursor.isoformat()
        rows = events.get(key, [])
        if not days.get(key):
            gap = True
        else:
            complete = sum(r["status"] in GOOD for r in rows)
            done += complete
            expected += len(rows)
            full += int(bool(rows) and complete == len(rows))
        cursor -= timedelta(days=1)
    cursor = end
    while cursor.isoformat() in events and days.get(cursor.isoformat()):
        rows = events[cursor.isoformat()]
        if not rows or not all(r["status"] in GOOD for r in rows):
            break
        streak += 1
        cursor -= timedelta(days=1)
    return dict(
        complete=not gap,
        expected=expected,
        done=done,
        full=full,
        streak=streak,
        boundary=not days.get(cursor.isoformat()),
        through=end.isoformat() if end >= first else None,
        rate=round(100 * done / expected, 1) if expected and not gap else None,
    )


def group_issues(events):
    issues = {}
    restored = set()
    healthy_sites = set()
    for row in events:
        obj = (
            row["kind"],
            row.get(
                "object", row.get("site") if row["kind"] == "attendance" else row["id"]
            ),
        )
        if row["status"] in GOOD:
            if row["kind"] == "attendance":
                healthy_sites.add(obj)
            if row["kind"] in (
                "follow",
                "watch",
                "rss",
                "refill",
                "seed_sync",
                "reclaim",
                "cleanup",
                "metadata",
                "scrape",
                "pipeline",
                "subtitle",
                "notify",
                "system_notify",
            ):
                restored.add(obj)
            continue
        if row["status"] == "failed" and obj in healthy_sites:
            continue
        if row["status"] not in ISSUE or obj in restored:
            continue
        key = (obj, row["summary"])
        if key not in issues:
            issues[key] = dict(row, count=0)
        issues[key]["count"] += 1
    return list(issues.values())


def collapse(events):
    result = []
    buckets = {}
    for row in events:
        if (
            row["kind"] == "follow"
            and row["trigger"] == "scheduled"
            and row["status"] == "success"
            and row["summary"] == "新增 0 集，关联 0 集，异常 0 项"
        ):
            key = (
                row["object"],
                row["day"],
                row["started"] // 3600,
                row["conditions"].get("revision"),
            )
            if key in buckets:
                buckets[key]["count"] += 1
                buckets[key]["first"] = row["started"]
                continue
            row = buckets[key] = dict(row, count=1)
        result.append(row)
    return result


def run_summary(row):
    keys = (
        "id",
        "day",
        "title",
        "kind",
        "status",
        "trigger",
        "started",
        "scheduled",
        "count",
        "summary",
        "reward",
    )
    item = {k: row[k] for k in keys if k in row}
    if row.get("items"):
        episodes = sorted({i["episode"] for i in row["items"] if i["episode"] > 0})
        item.update(episodes=episodes[:3], episodeCount=len(episodes))
    if len(item.get("summary") or "") > 72:
        item["summary"] = item["summary"][:71] + "…"
    return item


@router.get("/{scope}/tasks/detail")
@router.get("/{scope}/tasks")
def center(
    scope: Literal["me", "system"],
    req: Request,
    store: Store,
    day: date | None = None,
    site: str = "",
    kind: str = "",
    status: str = "",
    trigger: str = "",
    q: str = Query("", max_length=80),
    page: int = Query(1, ge=1, le=100000),
    view: Literal["overview", "calendar", "plans", "history", "issues"] = "history",
    onlyDay: bool = False,
    runId: str = "",
    runKind: str = "",
):
    expand = req.url.path.endswith("/detail")
    system = scope == "system"
    ts = now()
    today = day_at(ts)
    day = day or today
    if abs((day - today).days) > 800:
        fail(422, "RANGE", "日期超出可查询范围")
    first = day.replace(day=1)
    last = day.replace(day=calendar.monthrange(day.year, day.month)[1])
    info = report = shared = None
    days = {}
    with store.transaction() as db:
        uid = actor(db, req, system)["id"]
        policy = dict(db.execute("SELECT * FROM task_policy").fetchone())
        oldest = (today - timedelta(days=policy["daily"])).isoformat()
        detail = (today - timedelta(days=policy["detail"])).isoformat()
        if system:
            shared = dict(
                db.execute("""SELECT state,COUNT(*) FROM operations
                      WHERE phase NOT IN ('retired','cancelled','removed','detached') GROUP BY state""").fetchall()
            )
            info, plans, events, days = attendance.load(db, req.app.state.receiver, ts)
            if site:
                plans = [p for p in plans if p["id"] == site]
            days = {k: v for k, v in days.items() if k >= oldest}
        else:
            plans, events = personal(
                db,
                uid,
                stamp(oldest, "00:00"),
                evidence=expand and runKind == "delivery",
            )
        extra, logs = runs.projection(
            db, None if system else uid, stamp(oldest, "00:00")
        )
        plans.extend(extra)
        events.extend(logs)
    plans.sort(key=lambda p: p.get("due") or 10**12)
    # Only forecast future dates, never reconstruct yesterday from today's timetable.
    for plan in plans:
        if not plan["due"] or plan["kind"] == "attendance" and not info["online"]:
            continue
        cursor = max(today + timedelta(days=1), first - timedelta(days=6))
        while cursor <= last + timedelta(days=6):
            key = cursor.isoformat()
            if plan["kind"] == "attendance":
                events.append(
                    dict(
                        id=plan["id"] + key,
                        site=plan["id"],
                        title=plan["title"],
                        kind="attendance",
                        day=key,
                        scheduled=stamp(key, plan["time"]),
                        triggered=False,
                        status="forecast",
                        trigger="scheduled",
                        summary="预计执行",
                    )
                )
            elif plan["interval"]:
                start = stamp(key, "00:00")
                step = plan["interval"] * 60
                at = (
                    plan["due"]
                    + max(0, (start - plan["due"] + step - 1) // step) * step
                )
                if at < start + 86400:
                    events.append(
                        dict(
                            id=plan["id"] + key,
                            title=plan["title"],
                            kind=plan["kind"],
                            day=key,
                            scheduled=at,
                            triggered=False,
                            status="forecast",
                            trigger="scheduled",
                            summary="预计首次检查",
                        )
                    )
            cursor += timedelta(days=1)
    sites = sorted({e["site"] for e in events if e.get("site")})
    events = [
        e for e in events if e["day"] >= oldest and (not site or e.get("site") == site)
    ]

    def order(e):
        return (e["day"], e.get("started") or e.get("ended") or e.get("scheduled") or 0)

    events.sort(key=order, reverse=True)
    by_day = defaultdict(list)
    for e in events:
        by_day[e["day"]].append(e)
    if system:
        report = month_report(
            first,
            last,
            today,
            days,
            {
                k: [e for e in v if e["kind"] == "attendance"]
                for k, v in by_day.items()
                if any(e["kind"] == "attendance" for e in v)
            },
        )

    def matches(e):
        return (
            (not kind or e["kind"] == kind)
            and (not status or e["status"] == status)
            and (not trigger or e["trigger"] == trigger)
            and q.casefold() in (e["title"] + " " + e["summary"]).casefold()
        )

    filtered = [e for e in events if matches(e)]
    visible = defaultdict(list)
    for e in filtered:
        visible[e["day"]].append(e)

    def cell(d, source):
        key = d.isoformat()
        items = source.get(key, [])
        known = key >= oldest and (
            not system
            or (
                bool(days.get(key)) if d <= today else info["linked"] and info["online"]
            )
        )
        return dict(
            day=key,
            known=known or any(e["kind"] != "attendance" for e in items),
            forecast=d > today,
            **metrics(items),
        )

    grid = [
        cell(first + timedelta(days=i), visible)
        for i in range(-first.weekday(), (last - first).days + 7 - last.weekday())
    ]
    trend = [cell(today - timedelta(days=i), by_day) for i in range(6, -1, -1)]
    unresolved = group_issues([e for e in events if e["day"] <= today.isoformat()])
    history = [
        e
        for e in filtered
        if e["triggered"] and (e["day"] >= detail or e["status"] in ISSUE)
    ]
    records = (
        [e for e in unresolved if matches(e)] if view == "issues" else collapse(history)
    )
    if onlyDay:
        records = [e for e in records if e["day"] == day.isoformat()]
    offset = 20 * (page - 1)
    daily_rows = [
        e
        for e in visible[day.isoformat()]
        if e["day"] >= detail or e["status"] in ISSUE
    ]
    recent = collapse([e for e in history if not e.get("related")])[:6]
    if expand:
        candidates = (
            daily_rows
            if view == "calendar"
            else recent + unresolved[:3]
            if view == "overview"
            else records
        )
        for row in candidates:
            if row["id"] == runId and row["kind"] == runKind:
                return row
        fail(404, "NOT_FOUND", "任务已变化或记录不存在，请刷新列表")
    if info and view != "plans":
        info.pop("changes", None)
        info.pop("revision", None)
        if view == "overview":
            info.pop("labels", None)
    result = dict(receiver=info)
    if view == "plans":
        return dict(**result, plans=plans, retention=policy if system else None)
    if view == "overview":
        upcoming = [
            dict(id=p["id"], kind=p["kind"], title=p["title"], due=p["due"])
            for p in plans
            if p.get("due") and (p["kind"] != "attendance" or info["online"])
        ]
        return dict(
            **result,
            today=today.isoformat(),
            asOf=ts,
            shared=shared,
            plans=upcoming[:4],
            trend=trend,
            attendanceToday=dict(
                known=bool(days.get(today.isoformat())),
                **metrics(
                    [e for e in by_day[today.isoformat()] if e["kind"] == "attendance"]
                ),
            )
            if system
            else None,
            issues=[run_summary(e) for e in unresolved[:3]],
            issueCount=len(unresolved),
            recent=[run_summary(e) for e in recent],
        )
    if view == "calendar":
        return dict(
            **result,
            sites=sites,
            today=today.isoformat(),
            day=day.isoformat(),
            calendar=grid,
            report=report,
            detailFrom=detail,
            details=[run_summary(e) for e in daily_rows],
        )
    return dict(
        **result,
        sites=sites,
        items=[run_summary(e) for e in records[offset : offset + 20]],
        total=len(records),
        nextPage=page + 1 if len(records) > offset + 20 else None,
    )


@router.get("/me/records/{rid}/timeline")
def timeline(rid: str, req: Request, store: Store):
    with store.transaction() as db:
        uid = actor(db, req)["id"]
        record = db.execute(
            "SELECT operation,created FROM visible_records WHERE id=? AND owner=?",
            (rid, uid),
        ).fetchone()
        if not record:
            fail(404, "NOT_FOUND", "记录不存在")
        detail = db.execute("SELECT detail FROM task_policy").fetchone()[0]
        first = stamp((day_at(now()) - timedelta(days=detail)).isoformat(), "00:00")
        return [
            dict(at=t, transfer=TRANSFER[state])
            for t, state in db.execute(
                """
            SELECT at,transfer FROM transfer_log WHERE operation=? AND at>=?
            ORDER BY at DESC,rowid DESC LIMIT 30""",
                (record["operation"], max(first, record["created"])),
            )
            if state in TRANSFER
        ]


class Retention(Body):
    detail: int = Field(ge=1, le=365)
    daily: int = Field(ge=1, le=365)


@router.post("/system/history/preview")
@router.patch("/system/history")
def retention(body: Retention, req: Request, store: Store):
    with store.transaction(req.method == "PATCH") as db:
        user = actor(db, req, True)
        policy = db.execute("SELECT * FROM task_policy").fetchone()
        revision(req, policy)
        if body.detail > body.daily:
            fail(422, "PERIOD", "明细保留天数不能超过日汇总")
        limit = stamp(
            (day_at(now()) - timedelta(days=body.detail)).isoformat(), "00:00"
        )
        count, first = db.execute(
            "SELECT COUNT(*),MIN(at) FROM transfer_log WHERE at<? AND transfer NOT IN ('unknown','missing','error')",
            (limit,),
        ).fetchone()
        if req.method == "PATCH":
            db.execute(
                "UPDATE task_policy SET detail=?,daily=?,revision=revision+1",
                (body.detail, body.daily),
            )
            audit(db, req, user["id"], user["id"], "task-retention")
        return dict(count=count, first=first)


def start(store, hub, sink, receiver):
    with store.transaction(True) as db:
        db.execute(
            "UPDATE checks SET outcome='unknown',summary='上次检查中断，请核对交付结果' WHERE outcome='running'"
        )
    stop = threading.Event()

    def loop():
        next_sync = 0
        while not stop.is_set():
            try:
                receiver.sync(store)
                with store.transaction(True) as db:
                    days = db.execute("SELECT detail FROM task_policy").fetchone()[0]
                    limit = stamp(
                        (day_at(now()) - timedelta(days=days)).isoformat(), "00:00"
                    )
                    db.execute(
                        "DELETE FROM transfer_log WHERE at<? AND transfer NOT IN ('unknown','missing','error')",
                        (limit,),
                    )
            except Exception as exc:
                logging.getLogger(__name__).warning(
                    "History sync: %s", type(exc).__name__
                )
            if stop.wait(30):
                return
            if now() < next_sync:
                continue
            next_sync = now() + getattr(hub, "sync_seconds", 30)
            try:
                delivery.sync_transfers(store, hub, sink)
            except Exception as exc:
                logging.getLogger(__name__).warning(
                    "Transfer sync: %s", type(exc).__name__
                )

    worker = threading.Thread(target=loop, name="cola2-observer", daemon=True)
    worker.start()

    def end():
        stop.set()
        worker.join()

    return end
