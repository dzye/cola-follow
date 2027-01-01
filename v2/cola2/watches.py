"""Personal searches and shared RSS wakeups. No delivery or downloader access."""

import json
import re
from typing import Annotated, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Request
from pydantic import Field

from . import packs, runs
from .catalog import Search
from .common import Store, digest, fail, now, token
from .identity import actor, revision
from .legacy import rss_search
from .legacy.clients import Problem
from .legacy.source_audit import (
    check_files,
    fetch_manifest,
    protection,
    verify_trackers,
)
from .legacy.source_clients import clean, xml_channel
from .legacy.source_preview import normalized
from .sites import STANDALONE, find_site, permit, snapshot

router = APIRouter(prefix="/me/watches")


class Watch(Search):
    sites: list[str] = Field(min_length=1, max_length=32)
    interval: int = Field(default=30, ge=15, le=1440)
    episodes: list[Annotated[int, Field(ge=1, le=9999)]] = Field(
        default_factory=list, max_length=30
    )
    subscription: str = Field(default="", max_length=128)
    followOrder: bool = False
    verify: bool = False
    page: Literal[1] = 1


def targets(db, uid, spec):
    if spec["kind"] in STANDALONE:
        return [0]
    if not spec["subscription"]:
        return spec["episodes"]
    sub = db.execute(
        "SELECT * FROM subscriptions WHERE owner=? AND id=? AND status!='removed'",
        (uid, spec["subscription"]),
    ).fetchone()
    if (
        not sub
        or sub["season"] != spec["season"]
        or json.loads(sub["policy"])["spec"]["kind"] != spec["kind"]
    ):
        raise Problem("关联订阅不可用")
    covered = {
        r[0]
        for r in db.execute(
            "SELECT episode FROM records WHERE owner=? AND work=? AND season=?",
            (uid, sub["work"], sub["season"]),
        )
    }
    start = sub["start"]
    return [
        i
        for i in range(start, min(9999, max(start, max(covered, default=0) + 1)) + 1)
        if i not in covered
    ][:30]


def signature(spec):
    return digest(
        json.dumps(
            {**spec, "query": normalized(spec["query"]), "interval": 0}, sort_keys=True
        )
    )


@router.post("")
def create(body: Watch, req: Request, store: Store):
    spec = body.model_dump(exclude={"revisions"})
    spec["query"] = body.query.strip()
    spec["episodes"] = sorted(set(body.episodes))
    movie = body.kind in STANDALONE
    if body.kind in ("music", "private") and body.verify:
        fail(422, "MODE", "该分组仅支持搜索监听")
    if (
        not normalized(body.query)
        or len(set(body.sites)) != len(body.sites)
        or (movie and (body.episodes or body.subscription))
        or (not movie and bool(body.episodes) == bool(body.subscription))
    ):
        fail(422, "CONDITIONS", "请输入片名，剧集请选择指定集数或一个缺口订阅")
    if body.followOrder:
        spec["sites"].sort()
    if movie:
        spec["season"] = 1
    sig = signature(spec)
    with store.transaction(True) as db:
        u = actor(db, req)
        rows = snapshot(db)
        for k in body.sites:
            s = find_site(rows, k)
            if s and permit(s, u) and rss_search.categories(s) and body.verify:
                fail(422, "VERIFY", "RSS 搜索站不支持种子核验，请关闭核验或更换站点")
            if (
                not permit(s, u)
                or (s["adapter"] != "sample" or body.kind in ("music", "private"))
                and s["kind"] != body.kind
            ):
                fail(403, "SOURCE", "请重新选择已授权且类型匹配的站点")
        try:
            targets(db, u["id"], spec)
        except (Problem, KeyError):
            fail(422, "SUB", "请重新选择本季订阅")
        wid = token()
        if not db.execute(
            "INSERT OR IGNORE INTO watches(id,owner,signature,spec,due) VALUES(?,?,?,?,?)",
            (wid, u["id"], sig, json.dumps(spec), now()),
        ).rowcount:
            fail(409, "DUPLICATE", "已有相同条件的监听，请查看现有规则")
        return {"id": wid}


@router.get("")
def listing(req: Request, store: Store):
    with store.transaction() as db:
        user = actor(db, req)
        items = [
            dict(r)
            for r in db.execute(
                """SELECT id,revision,enabled,due,checked,substr(summary,1,72) summary,
            queued,json_extract(spec,'$.query') query,json_extract(spec,'$.kind') kind
            FROM watches WHERE owner=? ORDER BY rowid DESC""",
                (user["id"],),
            )
        ]
        feeds = []
        for s in snapshot(db):
            if not permit(s, user):
                continue
            for channel, url in channels(req.app.state.hub, s):
                r = db.execute(
                    "SELECT checked,due,summary,seen IS NOT NULL baseline FROM feeds WHERE site=? AND fingerprint=?",
                    (s["id"], digest(url)),
                ).fetchone()
                feeds.append(
                    dict(
                        label=s["label"] + channel,
                        **dict(r) if r else {"summary": "等待建立基线"},
                    )
                )
        return dict(items=items, feeds=feeds)


@router.get("/subscriptions")
def options(req: Request, store: Store):
    with store.transaction() as db:
        uid = actor(db, req)["id"]
        return [
            dict(r)
            for r in db.execute(
                """SELECT id,title,season,json_extract(policy,'$.spec.kind') kind
            FROM subscriptions WHERE owner=? AND status!='removed'""",
                (uid,),
            )
        ]


@router.get("/{wid}")
def watch_detail(wid: str, req: Request, store: Store):
    with store.transaction() as db:
        user = actor(db, req)
        r = db.execute(
            "SELECT spec,summary FROM watches WHERE id=? AND owner=?", (wid, user["id"])
        ).fetchone()
        if not r:
            fail(404, "NOT_FOUND", "监听规则不存在")
        row = json.loads(r["spec"])
        row["summary"] = r["summary"]
        rows = snapshot(db)
        sources = [s for s in rows if s["id"] in row["sites"]]
        if not row["followOrder"]:
            sources.sort(key=lambda s: row["sites"].index(s["id"]))
        row["labels"] = [s["label"] if permit(s, user) else "已停用" for s in sources]
        try:
            row["targets"] = targets(db, user["id"], row)
        except packs.ERRORS:
            row["targets"] = []
        return row


@router.post("/{wid}/{action}")
def change(
    wid: str,
    action: Literal["check", "pause", "resume", "remove"],
    req: Request,
    store: Store,
):
    with store.transaction(True) as db:
        u = actor(db, req)
        row = db.execute(
            "SELECT * FROM watches WHERE owner=? AND id=?", (u["id"], wid)
        ).fetchone()
        if not row:
            fail(404, "NOT_FOUND", "监听已移除")
        revision(req, row)
        if action == "remove":
            db.execute("DELETE FROM watches WHERE id=?", (wid,))
        elif action == "check":
            if not row["enabled"]:
                fail(409, "PAUSED", "请先恢复监听")
            db.execute(
                "UPDATE watches SET queued='manual',due=? WHERE id=?", (now(), wid)
            )
        else:
            enabled = action == "resume"
            db.execute(
                "UPDATE watches SET enabled=?,revision=revision+1,queued=NULL,due=? WHERE id=?",
                (enabled, now() if enabled else None, wid),
            )
    return {"queued": action == "check"}


def interested(db, key):
    for r in db.execute(
        """SELECT w.id,w.spec,u.role FROM watches w JOIN users u ON w.owner=u.id WHERE w.enabled AND u.status='active'"""
    ):
        spec = json.loads(r["spec"])
        if key["id"] in spec["sites"] and permit(key, r):
            yield r["id"], normalized(spec["query"])


def followers(db, site):
    for row in db.execute("""SELECT s.id,s.policy,u.role FROM subscriptions s JOIN users u ON u.id=s.owner
        WHERE s.status='active' AND s.due IS NOT NULL AND u.status='active'"""):
        policy = json.loads(row["policy"])
        if (
            policy.get("restored")
            and policy.get("automatic")
            and permit(site, row, True)
            and policy["sources"].get(site["id"]) == site["revision"]
        ):
            yield row["id"], normalized(policy["spec"]["query"])


def channels(hub, site):
    if not hub.secret(site):
        return
    cfg = hub.sites[site["id"]]
    if cfg.get("rss"):
        yield (" · Reader" if site["adapter"] == "nexusphp" else ""), cfg["rss"]
    if (
        site["adapter"] == "nexusphp"
        and cfg.get("rss_bt")
        and cfg["rss_bt"] != cfg.get("rss")
    ):
        yield " · BT", cfg["rss_bt"]


def validate_rss(site, url):
    parts = urlsplit(url)
    path = {"digitalcore": "/api/v1/rss", "torznab": "/rss.php"}.get(
        site["adapter"], "/torrentrss.php"
    )
    if rss_search.categories(site) and site["adapter"] == "torznab":
        path = "/api"
    valid = (
        re.fullmatch(r"/rss/[a-zA-Z0-9._~-]+/?", parts.path)
        if site["adapter"] == "unit3d"
        else parts.path == path and parts.query
    )
    if (
        not valid
        or parts.scheme != "https"
        or parts.netloc
        not in (
            {site["domain"], "www." + site["domain"]}
            if site["id"] == "retro"
            else {site["domain"]}
        )
        or parts.fragment
        or not re.fullmatch(r"[!-~]{1,3000}", url)
    ):
        raise Problem("RSS 地址无效")


def feed(store, hub, site, rows, url, channel=""):
    key = site["id"]
    stamp = digest(url)
    with store.transaction() as db:
        old = db.execute(
            "SELECT * FROM feeds WHERE site=? AND fingerprint=?", (key, stamp)
        ).fetchone()
        if (
            old
            and old["due"] > now()
            or find_site(snapshot(db), key) != site
            or not (any(interested(db, site)) or any(followers(db, site)))
        ):
            return
    with store.transaction(True) as db:
        rid = runs.begin(
            db,
            None,
            "rss",
            key,
            "共享 RSS · " + site["label"] + channel,
            "scheduled",
            key,
        )
    status = "success"
    seen = old and old["seen"]
    wake = set()
    ttl = site.get("minutes", 15)
    try:
        validate_rss(site, url)
        client = hub.catalog(rows)
        ch = client.read(key, lambda: xml_channel(client.get(key, url, {})))
        ttl = max(ttl, min(525600, int(ch.findtext("ttl") or "15")))
        prior = json.loads(seen or "[]")
        entries = {}
        aliases = {}
        for item in ch.findall("item")[:1000]:
            title = item.findtext("title") or ""
            guid = item.findtext("guid") or title + (item.findtext("pubDate") or "")
            if not item.findtext("guid"):
                old_key = guid
                guid = clean(title) + "|" + (item.findtext("pubDate") or "")
                aliases[digest(guid)] = digest(old_key)
            if guid:
                entries[digest(guid)] = normalized(
                    title + " " + clean(item.findtext("description") or "")
                )
        prior_set = set(prior)
        fresh = {
            i for i in entries if i not in prior_set and aliases.get(i) not in prior_set
        }
        if seen is not None:
            wake = set(entries.values()) if not prior else {entries[i] for i in fresh}
        summary = "已建立基线" if seen is None else f"新增 {len(fresh)} 条"
        seen = json.dumps(list(dict.fromkeys([*entries, *prior]))[:1000])
    except packs.ERRORS:
        status = "failed"
        summary = "RSS 不可用，请核对链接和站点授权"
    with store.transaction(True) as db:
        if site != find_site(snapshot(db), key):
            runs.finish(db, rid, "skipped", "站点已变化，放弃本轮结果")
            return
        runs.finish(db, rid, status, summary)
        db.execute(
            "INSERT OR REPLACE INTO feeds VALUES(?,?,?,?,?,?)",
            (key, stamp, seen, now(), now() + 60 * ttl, summary),
        )
        for sid, q in followers(db, site):
            if q and any(q in x for x in wake):
                db.execute(
                    "UPDATE subscriptions SET due=min(due,?) WHERE id=?", (now(), sid)
                )
        for wid, q in interested(db, site):
            if any(q in x for x in wake):
                db.execute(
                    "UPDATE watches SET queued=coalesce(queued,'event'),due=? WHERE id=?",
                    (now(), wid),
                )


def run(store, hub, wid):
    with store.transaction(True) as db:
        r = db.execute(
            """SELECT w.*,u.role,u.epoch FROM watches w JOIN users u ON u.id=w.owner WHERE w.id=? AND enabled AND w.due<=? AND u.status='active'""",
            (wid, now()),
        ).fetchone()
        if not r:
            return
        spec = json.loads(r["spec"])
        uid = r["owner"]
        rows = snapshot(db)
        sites = [s for s in rows if s["id"] in spec["sites"]]
        if not spec["followOrder"]:
            sites.sort(key=lambda s: spec["sites"].index(s["id"]))
        try:
            needed = targets(db, uid, spec)
        except packs.ERRORS:
            needed = []
        rid = runs.begin(
            db,
            uid,
            "watch",
            wid,
            spec["query"],
            r["queued"] or "scheduled",
            conditions={**spec, "targets": needed},
        )
        db.execute(
            "UPDATE watches SET queued=NULL,due=? WHERE id=?",
            (now() + spec["interval"] * 60, wid),
        )

    def current(db):
        return db.execute(
            """SELECT 1 FROM watches w JOIN users u ON u.id=w.owner WHERE w.id=? AND w.enabled AND w.revision=? AND u.epoch=? AND u.status='active'""",
            (wid, r["revision"], r["epoch"]),
        ).fetchone() and rows == snapshot(db)

    def guard(*_):
        with store.transaction() as db:
            if not current(db):
                raise Problem("条件变化")

    missing = set(needed)
    notes = []
    errors = 0
    for s in sites:
        if not missing:
            break
        k = s["id"]
        if not permit(s, r):
            notes.append("来源已停用或未授权")
            errors += 1
            continue
        try:
            guard()
            pairs, more = hub.lookup(rows, spec, s)
            found = set()
            for item, raw in pairs:
                eps = missing & (
                    {0} if spec["kind"] in STANDALONE else set(item["episodes"])
                )
                if not eps:
                    continue
                if raw and spec["verify"]:
                    guard()
                    client = hub.catalog(rows)

                    def detail_check(detail):
                        guard()
                        if detail.get("download_allowed") is False:
                            raise Problem("站点授权变化")
                        if (
                            spec["freeOnly"]
                            and s["adapter"] == "nexusphp"
                            and str(
                                (detail.get("promotion_info") or {}).get(
                                    "down_multiplier"
                                )
                            )
                            not in ("0", "0.0")
                        ):
                            raise Problem("免费状态变化")

                    report, data = client.read(
                        k,
                        lambda: fetch_manifest(
                            client,
                            k,
                            hub.secret(s),
                            raw,
                            spec["season"],
                            before_download=detail_check,
                        ),
                    )
                    verify_trackers(data, k, client.registry.sites)
                    movie = spec["kind"] in STANDALONE
                    report["protection"] = protection(k, report["hr"], client.registry)
                    if not report["matched"] or check_files(
                        report,
                        spec["kind"],
                        set() if movie else eps,
                        set() if movie else set(item["episodes"]),
                    ):
                        errors += 1
                        notes.append(s["label"] + " 文件、种子身份或选集限制不符")
                        continue
                found.update(eps)
                missing -= eps
                if not missing:
                    break
            reason = (
                "命中 "
                + (
                    ",".join(map(str, sorted(found)))
                    if spec["kind"] not in STANDALONE
                    else "资源"
                )
                if found
                else "未匹配集数、版本或费用条件"
            )
            notes.append(s["label"] + " " + reason + ("（仅首页）" if more else ""))
        except packs.ERRORS:
            errors += 1
            notes.append(s["label"] + " 查询或核验失败，请检查授权和资源")
    if missing:
        notes.append(
            "缺口 " + ",".join(map(str, sorted(missing)))
            if spec["kind"] not in STANDALONE
            else "暂无匹配资源"
        )
    status = (
        "partial"
        if errors and missing != set(needed)
        else "failed"
        if errors or not needed
        else "success"
    )
    summary = " · ".join(notes) or "请检查关联订阅和集数范围"
    with store.transaction(True) as db:
        if not current(db):
            runs.finish(db, rid, "skipped", "设置或授权已变化，丢弃本轮结果")
        else:
            db.execute(
                "UPDATE watches SET summary=?,checked=? WHERE id=?",
                (summary, now(), wid),
            )
            runs.finish(db, rid, status, summary)


def tick(store, hub):
    with store.transaction() as db:
        rows = snapshot(db)
    for s in rows:
        if s["enabled"]:
            for channel, url in channels(hub, s):
                feed(store, hub, s, rows, url, channel)
    with store.transaction() as db:
        ids = db.execute(
            "SELECT id FROM watches WHERE enabled AND due<=? ORDER BY due LIMIT 32",
            (now(),),
        ).fetchall()
    for row in ids:
        run(store, hub, row[0])
