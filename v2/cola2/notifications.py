"""Recipients are bound by the operator, never inferred from another account."""

import json
from collections import defaultdict

from pydantic import Field

from .common import Body, digest, now, token
from .legacy import wxpush
from .legacy.clients import Problem
from .media_core import ADMIN_EVENTS, EVENTS, encode, enqueue, target


class Policy(Body):
    enabled: bool = False
    hide: bool = True
    events: list[str] = Field(default_factory=list, max_length=20)


def configured(hub, scope):
    dest = target(hub, scope)
    if not dest or not dest.get("token"):
        raise Problem(
            "请先为此账号单独配置 WXPush 通道" if scope else "请先配置系统 WXPush 通道"
        )
    url = wxpush.endpoint(dest.get("url"))
    for other, c in hub.media["wxpush"].items():
        if (
            other != (scope or "system")
            and c.get("token") == dest["token"]
            and wxpush.endpoint(c.get("url")) == url
        ):
            raise Problem("WXPush 目标重复，请配置独立通道")
    return url, dest["token"]


def personal(db, uid):
    rows = db.execute(
        """SELECT r.id,r.operation,r.title,r.work,r.episode,r.season,r.movie_notify,o.state,o.transfer,o.idle_from,
 CASE WHEN json_array_length(o.proof,'$.layout')>0 THEN p.progress ELSE o.progress END progress
 FROM visible_records r JOIN operations o ON o.id=r.operation LEFT JOIN parts p ON p.operation=o.id AND p.episode=r.episode
 WHERE r.owner=? AND r.cleaned IS NULL AND o.phase='active'""",
        (uid,),
    )
    for r in rows:
        if r["state"] == "accepted":
            yield "sent", r["id"], r
            if r["progress"] == 1 and (r["episode"] or r["movie_notify"]):
                yield "complete", r["id"], r
            if r["idle_from"] and now() - r["idle_from"] >= 1800:
                yield "stalled", r["operation"] + ":" + str(r["idle_from"]), r
        if r["transfer"] in ("missing", "error"):
            yield "error", r["id"], r
    for r in db.execute(
        """SELECT DISTINCT j.id,r.title,r.work,r.episode,r.season FROM import_jobs j
 JOIN visible_records r ON r.operation=j.operation AND r.episode=j.episode
 WHERE j.stage='done' AND j.receipt IS NOT NULL AND r.created<=j.updated AND r.owner=? AND r.cleaned IS NULL""",
        (uid,),
    ):
        yield "imported", r["id"], r
    for r in db.execute(
        """SELECT DISTINCT r.work,r.season,r.title,s.candidate,s.state FROM switches s JOIN visible_records r ON r.operation IN (s.previous,s.candidate)
 WHERE r.owner=? AND (s.finished IS NOT NULL OR s.state='held')""",
        (uid,),
    ):
        yield (
            "switch",
            r["candidate"] + r["state"],
            dict(
                r, episode=0, result="已切换" if r["state"] == "complete" else "需核对"
            ),
        )
    for r in db.execute(
        "SELECT * FROM maintenance_runs WHERE owner=? AND kind IN ('watch','cleanup','subtitle') AND ended>=?",
        (uid, now() - 86400),
    ):
        if r["kind"] == "watch" and "命中 " not in r["summary"]:
            continue
        k = r["kind"]
        if k == "subtitle":
            if r["status"] == "failed":
                k = "failed"
            else:
                k = json.loads(r["conditions"]).get("outcome")
            if k not in ("saved", "review", "missing", "failed"):
                continue
        yield k, r["id"], dict(title=r["title"], work=r["id"], season=0, episode=0)


def site_result(store, key, problem=None):
    """Observe existing queries only. A notification failure never changes search results."""
    import logging

    from .media_core import plan

    try:
        with store.transaction(True) as db:
            p = plan(db, "", "system_notify")
            if not p["enabled"]:
                return
            events = json.loads(p["policy"])["events"]
            if not {"site_error", "site_recovered"}.intersection(events):
                return
            last = db.execute(
                "SELECT failures FROM site_health WHERE site=? AND revision=?",
                (key, p["revision"]),
            ).fetchone()
            n = last[0] if last else 0
            if problem and ("冷却" in str(problem) or problem.code == "rate_limited"):
                return
            auth = problem and (
                problem.code
                in (
                    "authentication_required",
                    "invalid_credentials",
                    "api_key_scope_denied",
                    "password_change_required",
                    "site_auth",
                )
                or "HTTP 401" in str(problem)
                or "HTTP 403" in str(problem)
            )
            count = (3 if auth else min(n + 1, 3)) if problem else 0
            if n == count:
                return
            db.execute(
                "INSERT OR REPLACE INTO site_health VALUES(?,?,?)",
                (key, p["revision"], count),
            )
            event = (
                "site_error"
                if count == 3
                else "site_recovered"
                if n == 3 and count == 0
                else None
            )
            if event in events:
                label = ADMIN_EVENTS[event]
                enqueue(
                    db,
                    p,
                    token(),
                    "send",
                    dict(title=label, content=label + " · " + key),
                )
    except Exception as exc:
        logging.getLogger(__name__).warning("Site observation: %s", type(exc).__name__)


def system(db):
    for r in db.execute(
        """SELECT * FROM maintenance_runs WHERE owner IS NULL AND kind IN ('scrape','refill')
 AND ended>=? AND object NOT IN ('preview','fnos') AND status!='skipped'""",
        (now() - 86400,),
    ):
        yield (
            r["kind"],
            r["id"],
            dict(
                work=r["kind"],
                title="",
                season=0,
                episode=0,
                result="完成" if r["status"] == "success" else "需核对",
            ),
        )
    r = db.execute(
        "SELECT COUNT(*),SUM(lost_count>=3),SUM(lost_count>0) FROM operations WHERE phase='active' AND client!='sandbox-v1'"
    ).fetchone()
    if r[0] and r[1] == r[0]:
        state = "connection"
    elif r[0] and not r[2]:
        state = "recovered"
    else:
        return
    last = db.execute("SELECT event FROM media_seen WHERE kind='connection'").fetchone()
    if last and last[0] == state:
        return
    db.execute("DELETE FROM media_seen WHERE kind='connection'")
    db.execute("INSERT INTO media_seen VALUES('','connection',?,?)", (state, now()))
    if last or state == "connection":
        yield state, str(now()), dict(work=state, title="", season=0, episode=0)


def observe(db, p, cfg, baseline=False):
    uid = p["scope"]
    groups = defaultdict(list)
    for event, key, r in personal(db, uid) if uid else system(db):
        if event not in cfg["events"]:
            continue
        ident = digest(event + ":" + key)
        if (
            not db.execute(
                "INSERT OR IGNORE INTO media_seen VALUES(?,?,?,?)",
                (uid, p["kind"], ident, now()),
            ).rowcount
            or baseline
        ):
            continue
        groups[
            event,
            r["work"],
            r["season"],
            "" if event in ("sent", "complete", "imported") else key,
        ].append((ident, r))
    for (event, _, season, _), items in groups.items():
        r = items[0][1]
        label = (EVENTS if uid else ADMIN_EVENTS)[event]
        count = len(items)
        text = label
        if not cfg["hide"] and uid:
            text += " · " + r["title"][:100]
            if season:
                text += " 第" + str(season) + "季"
        if "result" in r.keys():
            text += " · " + r["result"]
        if count > 1:
            text += f" · 共 {count} 项"
        enqueue(
            db,
            p,
            digest(encode([x[0] for x in items])),
            "send",
            dict(title=label, content=text, count=count),
        )


def send(hub, p, d):
    url, key = configured(hub, p["scope"])
    wxpush.send_wxpush(url, key, "Cola · " + d["title"], d["content"])
    return "success", "WXPush 已受理" + (
        f" · 合并 {d['count']} 项" if d.get("count", 0) > 1 else ""
    )
