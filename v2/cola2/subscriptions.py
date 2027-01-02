"""Explicit checks and an opt-in local poller share the same dispatch gate."""

import json
import logging
import re
import threading
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import Field

from . import packs
from .catalog import Search, result
from .common import Body, Store, digest, fail, now, page, token
from .connectors import CATALOG, SAMPLE
from .delivery import (
    Schedule,
    allow_switch,
    attach,
    dispatch,
    reconcile,
    save_subscription,
)
from .identity import actor, revision
from .legacy import rss_search
from .legacy.clients import Problem
from .legacy.source_preview import normalized
from .legacy.subtitles.match import prefix
from .metadata import Lookup
from .series_identity import evidence
from .sites import find_site, follow_sources, followable, permit, snapshot, source_mode

router = APIRouter()


class Reservation(Body):
    candidate: str = Field(min_length=20, max_length=128)
    # Omitted for automatic selection. A pinned source must match its displayed revision.
    sources: dict[str, int] | None = Field(default=None, min_length=1, max_length=32)
    kind: Literal["tv", "anime"] = "tv"
    season: int = Field(default=1, ge=1, le=999)
    start: int = Field(default=1, ge=1, le=9999)
    quality: Literal["720p", "1080p", "2160p"] = "1080p"
    automatic: bool = True
    interval: int = Field(default=30, ge=15, le=1440)


def mapped(hub, kind, ident):
    return {
        w
        for w, i in hub.media.get("tmdb_ids", {}).items()
        if i == ident and w.startswith(kind + ":")
    }


@router.post("/me/series", status_code=201)
def reserve_series(body: Reservation, req: Request, store: Store):
    hub = req.app.state.hub
    with store.transaction(True) as db:
        u = actor(db, req)
        row = db.execute(
            "DELETE FROM media_previews WHERE owner=? AND id=? AND expires>? RETURNING body",
            (u["id"], digest(body.candidate), now()),
        ).fetchone()
        data = json.loads(row[0]) if row else {}
        if not data.get("series") or data.get("epoch") != u["epoch"]:
            fail(409, "PREVIEW", "候选已失效，请重新搜索")
        item = data["item"]
        title = item["title"].strip()
        if not title or len(title) > 80:
            fail(422, "TITLE", "站点搜索片名需要 1 至 80 个字符")
        ident = item["id"]
        if db.execute(
            """SELECT 1 FROM subscriptions s LEFT JOIN metadata_links m ON m.owner=s.owner AND m.object=s.id
        WHERE s.owner=? AND s.season=? AND s.status!='removed' AND
        (json_extract(s.policy,'$.seriesId')=? OR (json_extract(m.current,'$.type')='tv' AND json_extract(m.current,'$.id')=?))""",
            (u["id"], body.season, ident, ident),
        ).fetchone():
            fail(409, "ALREADY_SUBSCRIBED", "你已订阅本季")
        sources = follow_sources(snapshot(db), u, hub, body.kind, False)
        if body.sources is not None:
            if any(sources.get(k) != v for k, v in body.sources.items()):
                fail(409, "SOURCE", "追更站点已变更或不可用，请刷新后重选")
            sources = body.sources
        spec = Search(
            query=title,
            kind=body.kind,
            season=body.season,
            sites=list(sources),
            revisions=sources,
            quality=body.quality,
            freeOnly=True,
        ).model_dump()
        keys = mapped(hub, body.kind, ident)
        work = next(iter(keys)) if len(keys) == 1 else f"pending:tmdb:{ident}"
        previous = db.execute(
            """SELECT work FROM subscriptions WHERE owner=? AND season=? AND status='removed'
            AND json_extract(policy,'$.seriesId')=? AND json_extract(policy,'$.spec.kind')=?
            ORDER BY created DESC LIMIT 1""",
            (u["id"], body.season, ident, body.kind),
        ).fetchone()
        if (
            previous
            and not keys
            and hub.media.get("tmdb_ids", {}).get(previous["work"], ident) == ident
        ):
            work = previous["work"]
        policy = dict(
            seriesId=ident,
            sourceMode="custom" if body.sources else "global",
            generation=token(),
            fileTitle=title,
            folder="",
            interval=body.interval,
            switch=False,
            sources=sources,
            spec=spec,
            quality=body.quality,
            preferredGroup="",
            site=next(iter(sources), ""),
            version=hub.follow_version(sources),
            automatic=body.automatic,
        )
        sub = save_subscription(db, u, work, body.season, body.start, title, policy)
        db.execute(
            """INSERT INTO metadata_links VALUES(?,?,?,NULL,1) ON CONFLICT DO UPDATE SET current=excluded.current, previous=NULL,revision=revision+1""",
            (u["id"], sub["id"], json.dumps(item)),
        )
        return {"id": sub["id"]}


def owned(db, uid, sid):
    sub = db.execute(
        "SELECT * FROM subscriptions WHERE id=? AND owner=? AND status!='removed'",
        (sid, uid),
    ).fetchone()
    if not sub:
        fail(404, "NOT_FOUND", "订阅不存在")
    return sub


def authenticated(db, sub):
    fresh = owned(db, sub["owner"], sub["id"])
    if fresh["revision"] != sub["revision"] or fresh["status"] != "active":
        fail(409, "PAUSED", "订阅已变更或暂停")
    user = db.execute(
        "SELECT * FROM users WHERE id=? AND status='active'", (fresh["owner"],)
    ).fetchone()
    if not user:
        fail(403, "DISABLED", "账号已停用")
    return user


def check(store, hub, sink, sub, trigger="manual"):
    if not hub.scanner.acquire(blocking=False):
        fail(409, "BUSY", "已有追更检查正在执行，请稍后再试")
    run_id = token()
    try:
        with store.transaction(True) as db:
            authenticated(db, sub)
            policy = json.loads(sub["policy"])
            if policy.get("legacy"):
                fail(409, "LEGACY", "历史订阅需重新核验来源后再追更")
            conditions = dict(
                start=sub["start"],
                season=sub["season"],
                revision=sub["revision"],
                interval=policy.get("interval", 30),
                quality=policy.get("quality", ""),
            )
            db.execute(
                """INSERT INTO checks(id,owner,subscription,created,summary,started,trigger_kind,outcome,conditions)
             VALUES(?,?,?,?,?,?,?,'running',?)""",
                (
                    run_id,
                    sub["owner"],
                    sub["id"],
                    now(),
                    "正在检查",
                    now(),
                    trigger,
                    json.dumps(conditions),
                ),
            )
        try:
            return scan(store, hub, sink, sub, run_id)
        except Exception as exc:
            message = (
                exc.detail["message"]
                if isinstance(exc, HTTPException)
                else "检查中断，请核对已交付记录"
            )
            with store.transaction(True) as db:
                db.execute(
                    "UPDATE checks SET created=?,summary=?,outcome='unknown' WHERE id=?",
                    (now(), message, run_id),
                )
            raise
    finally:
        hub.scanner.release()


def fresh_site(store, sub, site):
    with store.transaction() as db:
        u = authenticated(db, sub)
        fresh = find_site(snapshot(db), site["id"])
        if not permit(fresh, u, True) or fresh["revision"] != site["revision"]:
            raise Problem("站点已停用或变更")
    return fresh


def releases(store, hub, sub, rows, s, policy):
    seen = set()
    candidates = []
    feed = rss_search.follow_feed(s)
    if feed and (policy["spec"]["kind"] != "anime" or not s["follow"]):
        return []
    rejected = set()
    for number in range(1, 4):
        fresh_site(store, sub, s)
        spec = {
            **policy["spec"],
            "quality": policy["quality"],
            "freeOnly": True,
            "page": number,
        }
        if feed:
            spec.update(
                _feed=True,
                _start=sub["start"],
                _skip=policy.get("_covered", set()),
                _round=now() // (60 * max(15, policy.get("interval", 30))),
            )
        hits, more = hub.lookup(rows, spec, s)
        spec.pop("_skip", None)
        spec.pop("_round", None)
        for item, _ in hits:
            if item["rid"] in seen:
                continue
            seen.add(item["rid"])
            if feed and item["reason"]:
                rejected.add(item["reason"])
            if (
                (
                    not sub["work"].startswith("pending:tmdb:")
                    and item["work"] != sub["work"]
                )
                or item["reason"]
                or item["quality"] != policy["quality"]
                or item["hr"] != 0
            ):
                continue
            if s["adapter"] == "colapt" and (
                not item["episodes"]
                or (len(item["episodes"]) > 1 and policy.get("colaPacks") == "off")
            ):
                continue
            candidates.append(result(hub, spec, s, item))
        if not more:
            break
    if rejected and not candidates:
        policy.setdefault("_notes", []).append(
            s["label"]
            + "跳过"
            + str(len(seen))
            + "条（"
            + "、".join(sorted(rejected)[:2])
            + "）"
        )
    group = policy.get("preferredGroup") or ""
    return sorted(
        candidates,
        key=lambda i: (
            not preferred(i, group),
            len(i["episodes"]) != 1,
            -i["seeds"],
            i["rid"],
        ),
    )


def preferred(item, group):
    if group and item.get("releaseGroup"):
        return item["releaseGroup"].casefold() == group.casefold()
    title = item["release"].casefold().removesuffix(".mkv").removesuffix(".mp4")
    return not group or title.endswith("-" + group.casefold())


def historical_gaps(start, existing):
    # The local high-water mark, not episode_count (which includes future episodes).
    return sorted(
        set(range(start, min(10000, max(existing, default=start)))) - existing
    )


def deliver(store, hub, sink, sub, site, selected, eps, raw, linked_only=False):
    with store.transaction(True) as db:
        current = authenticated(db, sub)
        fresh = find_site(snapshot(db), site["id"])
        if not permit(fresh, current, True) or fresh["revision"] != site["revision"]:
            fail(409, "STALE", "站点授权已变化")
        prior = {
            r[0]
            for r in db.execute(
                "SELECT episode FROM records WHERE owner=? AND work=? AND season=?",
                (current["id"], sub["work"], sub["season"]),
            )
        }
        numbers = sorted(set(eps) - prior)
        if not numbers:
            return 0, 0
        key = digest(sub["id"] + ":" + str(numbers[0]))
        _, oid, count = attach(
            db, current, selected, numbers, "check", key, key, hub, sub
        )
        if linked_only and count:
            raise Problem("原任务已变化")
    if oid:
        dispatch(store, sink, oid, hub, raw)
    return count, len(numbers) - count


def reconcile_pending(store, hub, sink, sub):
    # A lost receipt never grants permission to add, configure, or start again.
    with hub.jobs:
        with store.transaction() as db:
            authenticated(db, sub)
            jobs = db.execute(
                """SELECT * FROM operations WHERE client=? AND state='unknown'
                 AND phase IN ('active','starting') AND json_extract(proof,'$.sub')=?
                 ORDER BY checked LIMIT 30""",
                (hub.client, sub["id"]),
            ).fetchall()
        for job in jobs:
            proof = json.loads(job["proof"])
            if (
                proof.get("generation") == json.loads(sub["policy"]).get("generation")
                and proof["version"] == hub.version
            ):
                reconcile(store, sink, job, hub)


def priorities(gaps):
    ordered = sorted(gaps)
    return set(ordered if len(ordered) <= 30 else ordered[:29] + ordered[-1:])


def ordered_sites(rows, policy):
    if source_mode(policy) == "global":
        return rows
    by_id = {site["id"]: site for site in rows}
    return [by_id[key] for key in policy["sources"] if key in by_id]


def identify(store, hub, sub, policy, cache):
    # Resolve one canonical work across all eligible sites before claiming episodes.
    with store.transaction() as db:
        u = authenticated(db, sub)
        rows = snapshot(db)
    spec = policy["spec"]
    ident = policy["seriesId"]
    keys = mapped(hub, spec["kind"], ident)
    if not keys:
        allowed = follow_sources(rows, u, hub, spec["kind"], False)
        years = set()
        for site in ordered_sites(rows, policy):
            if site["id"] not in allowed or (
                source_mode(policy) == "custom"
                and policy["sources"].get(site["id"]) != site["revision"]
            ):
                continue
            try:
                hits = releases(store, hub, sub, rows, site, policy)
            except packs.ERRORS:
                if not spec.get("_series"):
                    fail(502, "LOOKUP", "追更站点查询失败，暂不关联作品")
                cache[(site["id"], site["revision"])] = None
                continue
            cache[(site["id"], site["revision"])] = hits
            for hit in hits:
                if spec.get("_series", {}).get("work") == hit["work"]:
                    keys.add(hit["work"])
                    continue
                if hit["work"] in hub.media.get("tmdb_ids", {}) or normalized(
                    prefix(hit["release"])
                ) != normalized(spec["query"]):
                    continue
                keys.add(hit["work"])
                years.update(re.findall(r"(?<!\d)(?:19|20)\d{2}(?!\d)", hit["release"]))
        if len(keys) != 1 or len(years) > 1:
            return None
    if (
        keys
        and not mapped(hub, spec["kind"], ident)
        and keys != {spec.get("_series", {}).get("work")}
    ):
        query = Lookup(object=sub["id"], query=spec["query"], type="tv")
        try:
            candidates = hub.library.lookup(query, strict=True)
        except Exception:
            fail(502, "LOOKUP", "TMDB 核验失败，稍后将重新检查")
        matches = [
            m
            for m in candidates
            if normalized(spec["query"])
            in (normalized(m["title"]), normalized(m["original"]))
        ]
        if (
            len(matches) != 1
            or matches[0]["id"] != ident
            or (years and matches[0]["date"][:4] not in years)
        ):
            return None
    if len(keys) != 1:
        return None
    work = keys.pop()
    with store.transaction(True) as db:
        authenticated(db, sub)
        if db.execute(
            "SELECT 1 FROM subscriptions WHERE owner=? AND work=? AND season=?",
            (u["id"], work, sub["season"]),
        ).fetchone():
            fail(409, "DUPLICATE", "该作品已有订阅历史，请核对原订阅")
        db.execute("UPDATE subscriptions SET work=? WHERE id=?", (work, sub["id"]))
        return owned(db, u["id"], sub["id"])


def scan(store, hub, sink, sub, run_id):
    from .switching import monitor

    policy = json.loads(sub["policy"])
    if not hub.accepts_follow(policy):
        fail(409, "POLICY", "接入配置已变化，请重新核验并订阅")
    cache = {}
    try:
        proof = evidence(hub, sub, policy)
    except (Problem, ValueError, KeyError, TypeError, OSError):
        proof = None
    if proof:
        policy["spec"]["_series"] = proof
    waiting = False
    if policy.get("seriesId"):
        if sub["work"].startswith("pending:tmdb:"):
            resolved = identify(store, hub, sub, policy, cache)
            waiting = resolved is None
            sub = resolved or sub
        elif (
            hub.media.get("tmdb_ids", {}).get(sub["work"], policy["seriesId"])
            != policy["seriesId"]
        ):
            fail(409, "IDENTITY", "作品映射已变化，请重新核对")
    with store.transaction() as db:
        u = authenticated(db, sub)
        rows = snapshot(db)
        existing = {
            r[0]
            for r in db.execute(
                "SELECT episode FROM records WHERE owner=? AND work=? AND season=?",
                (u["id"], sub["work"], sub["season"]),
            )
        }
        blocked = {
            row[0]
            for row in db.execute(
                "SELECT episode FROM legacy_coverage WHERE work=? AND season=? AND reason!='matched'",
                (sub["work"], sub["season"]),
            )
        } - existing
    if hub.qb:
        reconcile_pending(store, hub, sink, sub)
    if source_mode(policy) == "global":
        policy["sources"] = follow_sources(
            rows, u, hub, policy["spec"]["kind"], sub["work"] in CATALOG
        )
        policy["spec"].update(
            sites=list(policy["sources"]), revisions=policy["sources"]
        )
    sources = [s for s in ordered_sites(rows, policy) if s["id"] in policy["sources"]]
    added = linked = failed = 0
    notes = []
    if policy.get("switch") and policy.get("automatic"):
        notes = monitor(store, hub, sink, sub, policy, rows, sources)
    if not sources:
        failed += 1
        notes.append("没有可用追更站点，请核对站点授权和凭据")
    if blocked:
        notes.append(
            "历史或外部记录待核对，已保护集号 "
            + "、".join(map(str, sorted(blocked)[:12]))
        )
        existing.update(blocked)
    policy["_covered"] = existing
    groups = []
    unavailable = {key for key, hits in cache.items() if hits is None}
    for site in sources:
        if (site["id"], site["revision"]) in unavailable:
            failed += 1
            notes.append(site["label"] + "查询失败")
    if waiting and sources:
        notes.append("等待可核验的资源，请核对站点作品映射或同名作品")
    for s in [] if waiting else sources:
        if (s["id"], s["revision"]) in unavailable:
            continue
        if s["revision"] != policy["sources"][s["id"]]:
            failed += 1
            notes.append(s["label"] + "设置已变更，请重新选择站点")
            continue
        try:
            hits = cache.get((s["id"], s["revision"]))
            results = (
                releases(store, hub, sub, rows, s, policy)
                if hits is None
                else [hit for hit in hits if hit["work"] == sub["work"]]
            )
        except packs.ERRORS:
            failed += 1
            notes.append(s["label"] + "查询或核验失败")
            continue
        groups.append((s, results))
    # Choose the first 29 gaps and the newest across sites, then expand a
    # verified pack as one unit. A distinct bare season has to be probed first.
    targets = priorities(
        {
            n
            for _, items in groups
            for i in items
            for n in i["episodes"]
            if n >= sub["start"]
        }
        - existing
    )
    with store.transaction() as db:
        reserved = {
            r[0]
            for r in db.execute(
                "SELECT hash FROM operations WHERE client=?", (hub.client,)
            )
        }
    attempts = set()
    for s, results in groups:
        for chosen in results:
            if chosen["episodes"] and not targets.intersection(chosen["episodes"]):
                continue
            sample = s["adapter"] == "sample"
            selected = {**chosen, "client": SAMPLE if sample else hub.client}
            try:
                raw = None
                if not chosen["episodes"]:
                    if chosen["hash"] in reserved:
                        # Reuse the proven manifest for cross-account claims without fetching the torrent.
                        with store.transaction() as db:
                            entry = db.execute(
                                """SELECT o.proof FROM operations o JOIN claims c ON c.operation=o.id
                                   WHERE o.client=? AND o.hash=? AND c.work=? AND c.season=? LIMIT 1""",
                                (
                                    hub.client,
                                    chosen["hash"],
                                    sub["work"],
                                    sub["season"],
                                ),
                            ).fetchone()
                        if not entry:
                            continue
                        selected["episodes"] = [
                            f["episode"]
                            for f in json.loads(entry[0]).get("layout", [])
                            if f["episode"]
                        ]
                        if not selected["episodes"]:
                            continue
                if not selected["episodes"]:
                    if len(attempts) >= 30:
                        continue
                    attempts.add((s["id"], chosen["rid"]))
                    fresh_site(store, sub, s)
                    selected, raw = hub.prepare(rows, s, chosen, automatic=True)
                wanted = {
                    n for n in selected["episodes"] if n >= sub["start"]
                } - existing
                if not wanted:
                    continue
                with store.transaction() as db:
                    claimed = {
                        r[0]
                        for r in db.execute(
                            "SELECT episode FROM claims WHERE work=? AND season=?",
                            (sub["work"], sub["season"]),
                        )
                    }
                shared = sorted(wanted & claimed)
                if shared:
                    _, n = deliver(
                        store, hub, sink, sub, s, selected, shared, None, True
                    )
                    linked += n
                    existing.update(shared)
                missing = sorted(wanted - claimed)
                if not missing:
                    continue
                if sample:
                    for ep in missing[: max(0, 30 - added - linked)]:
                        new_count, reused = deliver(
                            store, hub, sink, sub, s, selected, [ep], None
                        )
                        added += new_count
                        linked += reused
                        existing.add(ep)
                    continue
                if chosen["hash"] and chosen["hash"] in reserved:
                    notes.append("同种已有任务，未改动原选集")
                    continue
                if not raw:
                    fresh_site(store, sub, s)
                    selected, raw = hub.prepare(rows, s, chosen, automatic=True)
                fresh_site(store, sub, s)
                hub.recheck(rows, s, selected)
                new_count, reused = deliver(
                    store, hub, sink, sub, s, selected, missing, raw
                )
                added += new_count
                linked += reused
                existing.update(missing)
                reserved.add(selected["hash"])
                if not preferred(chosen, policy.get("preferredGroup")):
                    notes.append("偏好组无可用版本，已使用同画质其他组")
                notes.append(
                    s["label"]
                    + " 第 "
                    + "、".join(map(str, missing[:8]))
                    + (" 等" if len(missing) > 8 else "")
                    + " 集"
                )
            except packs.ERRORS:
                failed += 1
            except HTTPException as exc:
                if exc.detail.get("code") not in (
                    "HASH_CONFLICT",
                    "INCOMPATIBLE",
                    "WHOLE",
                ):
                    raise
                failed += 1
    notes.extend(policy.get("_notes", []))
    remaining = historical_gaps(sub["start"], existing)
    if remaining:
        notes.insert(
            0,
            f"历史缺集 {len(remaining)} 集（登记）："
            + "、".join(map(str, remaining[:20]))
            + ("…" if len(remaining) > 20 else ""),
        )
    message = f"新增 {added} 集，关联 {linked} 集，异常 {failed} 项"
    if notes:
        message += " · " + "、".join(dict.fromkeys(notes))[:240]
    with store.transaction(True) as db:
        authenticated(db, sub)
        db.execute(
            "UPDATE subscriptions SET checked=?,summary=?,due=? WHERE id=?",
            (
                now(),
                message,
                now() + policy.get("interval", 30) * 60
                if policy["automatic"]
                else None,
                sub["id"],
            ),
        )
        db.execute(
            "UPDATE checks SET created=?,summary=?,outcome=? WHERE id=?",
            (
                now(),
                message,
                ("partial" if added or linked else "failed") if failed else "success",
                run_id,
            ),
        )
    return dict(
        summary=message, added=added, linked=linked, failed=failed, gaps=remaining
    )


@router.get("/me/checks")
def history(req: Request, store: Store):
    with store.transaction() as db:
        return page(
            db,
            "SELECT c.created,c.summary,s.title FROM checks c JOIN subscriptions s ON c.subscription=s.id WHERE c.owner=?",
            (actor(db, req)["id"],),
            "c.created DESC,c.rowid DESC",
            1,
            20,
        )


@router.post("/me/subscriptions/{sid}/check")
def manual(sid: str, req: Request, store: Store):
    with store.transaction() as db:
        sub = owned(db, actor(db, req)["id"], sid)
        revision(req, sub)
    return check(store, req.app.state.hub, req.app.state.sink, sub)


class EditRule(Schedule):
    start: int = Field(ge=1, le=9999)
    automatic: bool
    sources: dict[str, int] = Field(default_factory=dict, max_length=32)


@router.patch("/me/subscriptions/{sid}")
def update(sid: str, body: EditRule, req: Request, store: Store):
    hub = req.app.state.hub
    with store.transaction(True) as db:
        user = actor(db, req)
        sub = owned(db, user["id"], sid)
        revision(req, sub)
        policy = json.loads(sub["policy"])
        if not hub.accepts_follow(policy):
            fail(409, "LEGACY", "来源身份已变化，请移除后重新核验并订阅")
        rows = snapshot(db)
        local = sub["work"] in CATALOG
        if body.sourceMode == "global":
            body.sources = follow_sources(
                rows, user, hub, policy["spec"]["kind"], local
            )
        if not body.sources:
            fail(422, "SOURCE", "请至少选择一个可用追更站点")
        for key, rev in body.sources.items():
            site = find_site(rows, key)
            if not permit(site, user, True) or not followable(
                site, policy["spec"]["kind"]
            ):
                fail(403, "SOURCE", "站点未授权追更")
            if site["revision"] != rev:
                fail(412, "STALE", "站点设置已变化，请刷新")
            if (local and (site["adapter"] != "sample" or body.start > 12)) or (
                not local and (site["adapter"] == "sample" or not hub.secret(site))
            ):
                fail(422, "SOURCE", "起点或来源与订阅不兼容")
        if body.switch and (
            not body.automatic or not allow_switch(rows, body.sources) or local
        ):
            fail(422, "SWITCH", "自动换源需要自动检查和至少两个获准换源的站点")
        if body.preferredGroup is not None:
            policy["preferredGroup"] = body.preferredGroup
        policy.update(
            sourceMode=body.sourceMode or "custom",
            sources=body.sources,
            version=hub.follow_version(body.sources),
            automatic=body.automatic,
            interval=body.interval,
            switch=body.switch,
        )
        policy["spec"].update(sites=list(body.sources), revisions=body.sources)
        due = (
            now() + policy.get("interval", 30) * 60
            if body.automatic and sub["status"] == "active"
            else None
        )
        db.execute(
            "UPDATE subscriptions SET start=?,policy=?,revision=revision+1,due=?,summary='' WHERE id=?",
            (body.start, json.dumps(policy), due, sid),
        )
        return {"revision": sub["revision"] + 1}


def change(req, store, sid, action):
    with store.transaction(True) as db:
        sub = owned(db, actor(db, req)["id"], sid)
        revision(req, sub)
        return change_owned(db, sub, action)


def change_owned(db, sub, action):
    sid = sub["id"]
    policy = json.loads(sub["policy"])
    if action == "resume" and (not policy or policy.get("legacy")):
        fail(409, "LEGACY", "旧体验订阅需重新核验并订阅")
    if (
        action == "resume"
        and sub["status"] != "paused"
        or action == "pause"
        and sub["status"] != "active"
    ):
        fail(409, "STATUS", "状态已变化")
    if action == "remove":
        db.execute("DELETE FROM cleanup_rules WHERE sub=?", (sid,))
    state = {"pause": "paused", "resume": "active", "remove": "removed"}[action]
    due = (
        now() + policy.get("interval", 30) * 60
        if state == "active" and policy["automatic"]
        else None
    )
    db.execute(
        "UPDATE subscriptions SET status=?,revision=revision+1,due=? WHERE id=?",
        (state, due, sid),
    )
    return {"status": state}


@router.post("/me/subscriptions/{sid}/pause")
def pause(sid: str, req: Request, store: Store):
    return change(req, store, sid, "pause")


@router.post("/me/subscriptions/{sid}/resume")
def resume(sid: str, req: Request, store: Store):
    return change(req, store, sid, "resume")


@router.delete("/me/subscriptions/{sid}")
def remove(sid: str, req: Request, store: Store):
    return change(req, store, sid, "remove")


def tick(store, hub, sink):
    if hub.scanner.locked():
        return
    with store.transaction(True) as db:
        sub = db.execute(
            """SELECT s.* FROM subscriptions s JOIN users u ON s.owner=u.id
        WHERE s.status='active' AND u.status='active' AND s.due<=? ORDER BY s.due LIMIT 1""",
            (now(),),
        ).fetchone()
        if not sub:
            return
        policy = json.loads(sub["policy"])
        db.execute(
            "UPDATE subscriptions SET due=? WHERE id=?",
            (now() + policy.get("interval", 30) * 60, sub["id"]),
        )
    try:
        check(store, hub, sink, sub, "scheduled")
    except HTTPException as exc:
        with store.transaction(True) as db:
            db.execute(
                "UPDATE subscriptions SET checked=?,summary=? WHERE id=? AND revision=?",
                (now(), exc.detail["message"], sub["id"], sub["revision"]),
            )


def start_worker(store, hub, sink):
    stop = threading.Event()

    def loop():
        while not stop.wait(30):
            try:
                tick(store, hub, sink)
            except Exception as exc:
                # Never include a connector URL, token or response in the log.
                logging.getLogger(__name__).error(
                    "Subscription poll failed (%s)", type(exc).__name__
                )

    worker = threading.Thread(target=loop, name="cola2-follow", daemon=True)
    worker.start()

    def end():
        stop.set()
        worker.join()

    return end


def restore_bindings(store, hub):
    """Recover only provable site additions. Never re-sign an unknown policy."""
    with store.transaction(True) as db:
        historical = {hub.version: set(hub.sites)}
        keys = set(hub.sites)
        base = hub.base_config.get("sites") or {}
        for row in db.execute(
            "SELECT action FROM audit WHERE action LIKE 'connection-save-site:%' ORDER BY id DESC"
        ):
            key = row[0].split(":", 1)[1]
            if key not in keys or key in base or hub.applied.get("site:" + key) != 1:
                continue
            keys.remove(key)
            historical[hub.binding_version(keys)] = keys.copy()

        aliases = {}
        for sub in db.execute(
            "SELECT policy FROM subscriptions WHERE status!='removed'"
        ):
            p = json.loads(sub["policy"])
            v = p.get("version")
            scope = tuple(sorted(p.get("sources") or {}))
            if not v or v.startswith("follow:") or not scope or p.get("legacy"):
                continue
            encoded = json.dumps(scope)
            row = db.execute(
                "SELECT binding FROM follow_bindings WHERE original=? AND scope=?",
                (v, encoded),
            ).fetchone()
            if row:
                aliases[v, scope] = row[0]
                continue
            if v not in historical or not set(scope) <= historical[v]:
                continue
            binding = hub.follow_version(scope)
            db.execute(
                "INSERT INTO follow_bindings VALUES(?,?,?)", (v, encoded, binding)
            )
            aliases[v, scope] = binding
        hub.follow_aliases = aliases
        # Leave pauses and future schedules alone unless the last poll failed
        # at this exact gate. Give the deployment health checks time to complete.
        failed = db.execute("""SELECT id,policy FROM subscriptions WHERE status='active'
            AND due IS NOT NULL AND summary='接入配置已变化，请重新核验并订阅'""").fetchall()
        for sub in failed:
            p = json.loads(sub["policy"])
            if p.get("automatic") and hub.accepts_follow(p):
                db.execute(
                    "UPDATE subscriptions SET due=min(due,?) WHERE id=?",
                    (now() + 120, sub["id"]),
                )
