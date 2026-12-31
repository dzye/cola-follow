"""Scoped execution journal. Only curated display data is persisted here."""

import json
import os

from .attendance import day_at
from .common import now, token


def begin(db, owner, kind, obj, title, trigger, site=None, conditions=None):
    rid = token()
    db.execute(
        "INSERT INTO maintenance_runs VALUES(?,?,?,?,?,?,?,?,NULL,'running','执行中',?)",
        (
            rid,
            owner,
            kind,
            obj,
            title,
            site,
            trigger,
            now(),
            json.dumps(conditions or {}, ensure_ascii=False),
        ),
    )
    return rid


def finish(db, rid, state, summary):
    db.execute(
        "UPDATE maintenance_runs SET ended=?,status=?,summary=? WHERE id=?",
        (now(), state, summary, rid),
    )


def projection(db, owner, start):
    events = []
    for row in db.execute(
        "SELECT * FROM maintenance_runs WHERE owner IS ? AND started>=? ORDER BY started DESC,rowid DESC",
        (owner, start),
    ):
        e = dict(row)
        e.pop("owner")
        e.update(
            day=day_at(e["started"]).isoformat(),
            triggered=True,
            related=(
                e["kind"] == "cleanup"
                and e["trigger"] == "scheduled"
                and bool(e["site"])
            )
            or (
                e["kind"] == "refill"
                and e["trigger"] != "manual"
                and e["object"] != e["site"]
            ),
            conditions=json.loads(e["conditions"]),
        )
        events.append(e)
    plans = []
    if owner:
        for row in db.execute("SELECT * FROM watches WHERE owner=?", (owner,)):
            spec = json.loads(row["spec"])
            plans.append(
                dict(
                    id=row["id"],
                    title=spec["query"],
                    kind="watch",
                    enabled=bool(row["enabled"]),
                    revision=row["revision"],
                    due=row["due"],
                    checked=row["checked"],
                    summary=row["summary"],
                    interval=spec["interval"],
                )
            )
        for row in db.execute(
            """SELECT c.*,s.title FROM cleanup_rules c JOIN subscriptions s ON c.sub=s.id WHERE s.owner=? AND s.status!='removed'""",
            (owner,),
        ):
            plans.append(
                dict(
                    id=row["sub"],
                    title=row["title"],
                    kind="cleanup",
                    enabled=bool(row["days"]),
                    revision=row["revision"],
                    due=row["due"],
                    checked=row["checked"],
                    summary=row["summary"],
                    interval=60,
                )
            )
    else:
        if os.getenv("COLA2_SEED_SYNC_FILE"):
            sync = db.execute("SELECT * FROM seed_sync").fetchone()
            plans.append(
                dict(
                    id="seed_sync",
                    title="站方保种同步",
                    kind="seed_sync",
                    enabled=True,
                    revision=1,
                    due=sync["due"],
                    checked=sync["checked"],
                    summary=sync["summary"],
                    interval=sync["minutes"],
                )
            )
        row = db.execute("SELECT * FROM refill").fetchone()
        p = json.loads(row["policy"])
        if p:
            plans.append(
                dict(
                    id="refill",
                    kind="refill",
                    title="自动补种",
                    enabled=p["enabled"],
                    revision=row["revision"],
                    due=row["due"],
                    checked=row["checked"],
                    summary=row["summary"],
                    interval=p["minutes"],
                )
            )
    for p in db.execute("SELECT * FROM media_plans WHERE scope=?", (owner or "",)):
        plans.append(
            dict(
                id=p["kind"],
                kind=p["kind"],
                title=p["title"],
                enabled=bool(p["enabled"]),
                revision=p["revision"],
                due=p["due"],
                checked=p["checked"],
                summary=p["summary"],
                interval=p["minutes"],
            )
        )
    return plans, events
