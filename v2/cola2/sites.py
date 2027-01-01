"""Site definitions never include credentials. Each site has one immutable protocol identity."""

from typing import Literal, get_args

from fastapi import APIRouter, Request
from pydantic import Field

from . import attendance, site_login
from .common import Body, Store, fail
from .identity import actor, audit, revision
from .legacy import rss_search
from .legacy.clients import Problem
from .legacy.source_clients import CATEGORIES
from .legacy.source_registry import ADAPTER, GROUPS, SITES, Registry

router = APIRouter()
Kind = Literal["tv", "anime", "movie", "music", "private"]
STANDALONE = ("movie", "music", "private")


class Policy(Body):
    extra_categories: str = Field(default="", max_length=700)
    minutes: int = Field(default=15, ge=15, le=1440)
    seeding: str = Field(default="", max_length=300)
    label: str = Field(min_length=1, max_length=32)
    priority: int = Field(ge=1, le=9999)
    enabled: bool = False
    members: bool = False
    follow: bool = False
    handoff: bool = False
    packs: Literal["off", "full", "partial"] = "off"


class Definition(Policy):
    id: str = Field(pattern=r"^[a-z][a-z0-9_]{1,30}$")
    domain: str = Field(max_length=253)
    adapter: Literal["colapt", "nexusphp", "torznab", "unit3d", "digitalcore"]
    kind: Kind
    category: int = Field(default=0, ge=0, le=999999)


def definition(s):
    key = s["id"]
    base = Registry().entries.get(key)
    if s["kind"] in ("music", "private") and (
        s["follow"] or s["packs"] != "off" or s["handoff"]
    ):
        fail(422, "SEPARATE", "音乐和私有站仅支持独立搜索与监听")
    if s["kind"] == "private" and s["adapter"] != "unit3d":
        fail(422, "SEPARATE", "私有分组请选择 UNIT3D")
    if base and (
        s["domain"] != base["domain"]
        or s["adapter"] != base["adapter"]
        or s["kind"] not in [k for k, v in GROUPS.items() if key in v]
    ):
        fail(422, "IDENTITY", "内置站点身份不匹配")
    cats = {str(s["category"]): s["kind"]} if s["category"] else {}
    if s.get("extra_categories"):
        for raw in s["extra_categories"].split(","):
            n = raw.strip()
            if (
                not n.isascii()
                or not n.isdigit()
                or n.startswith("0")
                or len(n) > 6
                or n in cats
            ):
                fail(
                    422, "CATEGORY", "分类须为不重复的 1 至 6 位正整数，用英文逗号分隔"
                )
            cats[n] = s["kind"]
    return dict(
        id=key,
        label=s["label"],
        domain=s["domain"],
        adapter=s["adapter"],
        kind=base["kind"]
        if base
        else ("tv" if s["adapter"] == "nexusphp" else s["kind"]),
        categories=cats,
        seeding=s.get("seeding", ""),
        minutes=s.get("minutes", 15),
        partial=s["packs"] == "partial",
    )


def registry(rows):
    try:
        return Registry([definition(s) for s in rows if s["adapter"] != "sample"])
    except Problem as exc:
        fail(422, "SITE_INVALID", str(exc))


def snapshot(db):
    return [dict(row) for row in db.execute("SELECT * FROM sites ORDER BY priority,id")]


def supports(site, kind):
    if cats := rss_search.categories(site):
        return kind in cats
    return site["kind"] == kind or (
        (
            (site["id"] == "cola" and site["adapter"] == "colapt")
            or (
                site["adapter"] == "nexusphp"
                and not site.get("category")
                and not site.get("extra_categories")
                and kind in CATEGORIES.get(site["id"], {}).values()
            )
        )
        and site["kind"] in ("tv", "anime")
        and kind in ("tv", "anime")
    )


def source_mode(policy):
    # Restored subscriptions predate the selector. Keep other explicit scopes.
    return policy.get("sourceMode") or (
        "global" if policy.get("restored") else "custom"
    )


def followable(site, kind):
    if kind not in ("tv", "anime") or not supports(site, kind):
        return False
    if rss_search.follow_feed(site):
        return kind == "anime"
    return site["adapter"] in ("nexusphp", "colapt", "sample")


def follow_sources(rows, user, hub, kind, sample):
    if kind not in ("tv", "anime"):
        return {}
    return {
        s["id"]: s["revision"]
        for s in rows
        if permit(s, user, True)
        and followable(s, kind)
        and (s["adapter"] == "sample") == sample
        and (sample or hub.secret(s))
    }


def permit(site, user, follow=False):
    return bool(
        site
        and site["enabled"]
        and (site["members"] or user["role"] == "admin")
        and (not follow or site["follow"])
    )


def find_site(rows, key):
    return next((s for s in rows if s["id"] == key), None)


def capabilities(s, hub):
    sample = s["adapter"] == "sample"
    ready = sample or bool(hub.secret(s))
    rss_only = bool(rss_search.categories(s))
    return {
        "id": s["id"],
        "label": s["label"],
        "kind": s["kind"],
        "supportedKinds": [k for k in get_args(Kind) if supports(s, k)],
        "sample": sample,
        "rssOnly": rss_only,
        "ready": ready,
        "packs": s["packs"],
        "handoff": bool(s["handoff"]),
        "delivery": bool(
            sample
            or ready
            and hub.qb
            and not rss_only
            and s["kind"] not in ("music", "private")
        ),
        "followKinds": [k for k in ("tv", "anime") if followable(s, k)],
        "follow": bool(s["follow"] and any(followable(s, k) for k in ("tv", "anime"))),
        "revision": s["revision"],
    }


@router.get("/sources")
def visible(req: Request, store: Store):
    with store.transaction() as db:
        u = actor(db, req)
        return {
            "items": [
                capabilities(s, req.app.state.hub) for s in snapshot(db) if permit(s, u)
            ]
        }


@router.get("/admin/sites")
def list_sites(req: Request, store: Store):
    with store.transaction() as db:
        actor(db, req, True)
        receiver = req.app.state.receiver
        sessions = attendance.login_state(db, receiver)
        items = []
        for site in snapshot(db):
            source = capabilities(site, req.app.state.hub)
            item = {
                k: site[k]
                for k in (
                    "id",
                    "label",
                    "priority",
                    "enabled",
                    "members",
                    "adapter",
                    "domain",
                    "packs",
                    "handoff",
                )
            }
            item.update(
                {
                    k: source[k]
                    for k in (
                        "supportedKinds",
                        "followKinds",
                        "sample",
                        "ready",
                        "delivery",
                        "follow",
                    )
                }
            )
            session = site_login.session_view(site, sessions, bool(receiver.path))
            if session:
                item["session"] = {k: session[k] for k in ("state", "seed")}
            items.append(item)
        return dict(items=items)


@router.get("/admin/site-templates")
def site_templates(req: Request, store: Store):
    with store.transaction() as db:
        actor(db, req, True)
        templates = [
            dict(
                id=k,
                label=v[0],
                domain=v[1],
                adapter=ADAPTER.get(k, "nexusphp"),
                kind=kind,
            )
            for kind in ("tv", "movie", "anime", "music", "private")
            for k, v in SITES.items()
            if k in GROUPS[kind]
        ]
        templates.extend(
            dict(
                id=key,
                label=label,
                domain=domain,
                adapter=adapter,
                kind="tv",
                category=cats["tv"] if adapter == "nexusphp" else 0,
                rssOnly=True,
            )
            for key, (label, domain, adapter, cats) in rss_search.SOURCES.items()
        )
        return templates


@router.get("/admin/sites/{key}")
def site_detail(key: str, req: Request, store: Store):
    with store.transaction() as db:
        actor(db, req, True)
        site = find_site(snapshot(db), key)
        if not site:
            fail(404, "NOT_FOUND", "站点不存在")
        return dict(
            site,
            sample=site["adapter"] == "sample",
            rssOnly=bool(rss_search.categories(site)),
        )


def validate_site(rows, s):
    if cats := rss_search.categories(s):
        if (
            s["kind"] != "tv"
            or s["category"] != (cats["tv"] if s["adapter"] == "nexusphp" else 0)
            or s.get("extra_categories")
        ):
            fail(422, "CATEGORY", "请使用本站 RSS 模板，分类由站点自动匹配")
        if s["handoff"] or s["packs"] != "off":
            fail(422, "RSS_ONLY", "本站 RSS 追更只支持动画单集，不支持合集或换源")
    if not s["label"].strip() or not s["label"].isprintable():
        fail(422, "LABEL", "请填写有效站名")
    if any(
        x["id"] != s["id"] and x["label"].casefold() == s["label"].casefold()
        for x in rows
    ):
        fail(409, "SITE_LABEL", "站名已占用")
    if s["adapter"] == "sample":
        if any(c in s["label"] for c in "/:="):
            fail(422, "LABEL", "站名不得包含链接或凭据")
    elif s["domain"].endswith(".invalid"):
        fail(422, "DOMAIN", "请填写有效站点域名")
    if s["adapter"] == "sample":
        s["packs"] = "partial"
    elif s["packs"] != "off" and (
        s["adapter"] not in ("colapt", "nexusphp") or s["kind"] == "movie"
    ):
        fail(422, "PACK", "只有 COLAPT 和 NexusPHP 剧集及动画可开启合集")
    if s["handoff"] and (
        s["adapter"] != "nexusphp" or s["kind"] == "movie" or not s["follow"]
    ):
        fail(422, "HANDOFF", "请先确认该站允许追更和暂停零传输任务")
    registry([x for x in rows if x["id"] != s["id"]] + [s])


@router.post("/admin/sites", status_code=201)
def create(body: Definition, req: Request, store: Store):
    with store.transaction(True) as db:
        u = actor(db, req, True)
        rows = snapshot(db)
        if find_site(rows, body.id):
            fail(409, "SITE_ID", "站点 ID 已占用，请编辑原站点")
        s = body.model_dump()
        validate_site(rows, s)
        db.execute(
            """INSERT INTO sites(id,label,domain,adapter,kind,category,priority,enabled,members,follow,packs,handoff,extra_categories,minutes,seeding)
        VALUES(:id,:label,:domain,:adapter,:kind,:category,:priority,:enabled,:members,:follow,:packs,:handoff,:extra_categories,:minutes,:seeding)""",
            s,
        )
        audit(db, req, u["id"], u["id"], "site-create")
        return {"id": body.id}


@router.patch("/admin/sites/{key}")
def edit(key: str, body: Policy, req: Request, store: Store):
    with store.transaction(True) as db:
        u = actor(db, req, True)
        rows = snapshot(db)
        old = find_site(rows, key)
        if not old:
            fail(404, "NOT_FOUND", "未找到该站点")
        revision(req, old)
        s = {**old, **body.model_dump(exclude_unset=True)}
        validate_site(rows, s)
        db.execute(
            """UPDATE sites SET label=:label,priority=:priority,enabled=:enabled,members=:members,
        follow=:follow,packs=:packs,handoff=:handoff,extra_categories=:extra_categories,minutes=:minutes,seeding=:seeding,revision=revision+1 WHERE id=:id""",
            s,
        )
        audit(db, req, u["id"], u["id"], "site-edit")
        return {"revision": old["revision"] + 1}
