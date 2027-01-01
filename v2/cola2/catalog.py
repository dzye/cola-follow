import json

from fastapi import APIRouter, Request
from pydantic import Field

from .common import Body, Store, digest, fail, now, token
from .connectors import CATALOG, SAMPLE
from .identity import actor
from .legacy.clients import Problem
from .legacy.source_preview import normalized
from .sites import Kind, find_site, permit, snapshot, supports

router = APIRouter()


class Search(Body):
    query: str = Field(min_length=1, max_length=80)
    sites: list[str] = Field(default_factory=list, max_length=32)
    kind: Kind = "tv"
    season: int = Field(default=1, ge=1, le=999)
    quality: str = Field(default="", pattern=r"^(|2160p|1080p|720p)$")
    year: str = Field(default="", pattern=r"^(|[12][0-9]{3})$")
    freeOnly: bool = False
    page: int = Field(default=1, ge=1, le=100)
    revisions: dict[str, int] = Field(default_factory=dict)


class Selection(Body):
    work: str = Field(max_length=128)


def result(hub, spec, s, item):
    return {
        **item,
        "site": s["id"],
        "label": s["label"],
        "revision": s["revision"],
        "spec": spec,
        "version": hub.version,
    }


def validate(rows, user, hub, item, follow=False):
    site = find_site(rows, item["site"])
    if not permit(site, user, follow):
        fail(403, "SITE_SCOPE", "站点已停用或未授权")
    if site["revision"] != item["revision"] or hub.version != item["version"]:
        fail(409, "STALE_SOURCE", "站点配置已变化，请重新搜索")
    return site


def describe(item):
    return {
        k: item[k]
        for k in (
            "label",
            "title",
            "release",
            "episodes",
            "free",
            "quality",
            "seeds",
            "cost",
            "size",
            "reason",
            "hr",
        )
    }


def mark_history(db, owner, hits):
    """Only match the signed-in user's visible records, never by display title."""
    if not hits:
        return
    hashes = set()
    releases = set()
    for site, rid, info_hash, aliases in db.execute(
        """
        SELECT DISTINCT json_extract(o.proof,'$.site'),json_extract(o.proof,'$.rid'),lower(o.hash),json_extract(o.proof,'$.hashes')
        FROM visible_records r JOIN operations o ON r.operation=o.id WHERE r.owner=?
    """,
        (owner,),
    ):
        if aliases:
            hashes.update(json.loads(aliases))
        elif info_hash:
            hashes.add(info_hash)
        if site and rid:
            releases.add((site, str(rid)))
    for hit in hits:
        hit["hasRecord"] = (
            hit["hash"].lower() in hashes
            if hit["hash"]
            else (hit["site"], hit["rid"]) in releases
        )


@router.post("/searches")
def search(body: Search, req: Request, store: Store):
    hub = req.app.state.hub
    spec = body.model_dump()
    spec["query"] = body.query.strip()
    if not normalized(spec["query"]) or not spec["query"].isprintable():
        fail(422, "EMPTY", "请填写有效片名")
    spec["_manual"] = True
    if body.kind not in ("tv", "anime"):
        spec["season"] = 0
    with store.transaction() as db:
        user = actor(db, req)
        rows = snapshot(db)
    # No caller can implicitly broadcast keywords to a network site.
    targets = body.sites or [
        s["id"] for s in rows if s["adapter"] == "sample" and permit(s, user)
    ]
    if not targets or len(set(targets)) != len(targets):
        fail(422, "SCOPE", "请选择有效站点")
    for key in targets:
        s = find_site(rows, key)
        if not permit(s, user) or not supports(s, body.kind):
            fail(403, "SITE_SCOPE", "站点未授权或不支持该资源类型")
        if (key in body.revisions or s["adapter"] != "sample") and body.revisions.get(
            key
        ) != s["revision"]:
            fail(409, "STALE_SOURCE", "站点信息已变化，请刷新后再查")
    hits = []
    reports = []
    for s in rows:
        if s["id"] not in targets:
            continue
        report = dict(site=s["id"], label=s["label"], more=False)
        reports.append(report)
        try:
            with store.transaction() as db:
                fresh = find_site(snapshot(db), s["id"])
                if (
                    not permit(fresh, actor(db, req))
                    or fresh["revision"] != s["revision"]
                ):
                    fail(409, "STALE_SOURCE", "站点信息已变化")
            items, report["more"] = hub.lookup(rows, spec, s)
            hits.extend(result(hub, spec, s, item) for item, _ in items)
        except Problem as exc:
            report["error"] = str(exc)
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            OverflowError,
        ):
            report["error"] = "来源响应异常"
    public = []
    with store.transaction(True) as db:
        current = actor(db, req)
        rows = snapshot(db)
        db.execute("DELETE FROM search_results WHERE expires<=?", (now(),))
        mark_history(db, user["id"], hits)
        for item in hits:
            has_record = item.pop("hasRecord")
            validate(rows, current, hub, item)
            key = token()
            db.execute(
                "INSERT INTO search_results VALUES(?,?,?,?,?)",
                (digest(key), user["id"], user["epoch"], now() + 300, json.dumps(item)),
            )
            summary = describe(item)
            for field in ("title", "free"):
                summary.pop(field)
            summary["hasRecord"] = has_record
            summary["episodeCount"] = len(summary.pop("episodes"))
            public.append({**summary, "id": key, "site": item["site"]})
        db.execute(
            """DELETE FROM search_results WHERE owner=? AND rowid NOT IN
        (SELECT rowid FROM search_results WHERE owner=? ORDER BY rowid DESC LIMIT 3200)""",
            (user["id"], user["id"]),
        )
    return {"items": public, "sources": reports}


@router.post("/resource-verifications")
def preview(body: Selection, req: Request, store: Store):
    hub = req.app.state.hub
    with store.transaction() as db:
        u = actor(db, req)
        rows = snapshot(db)
        row = db.execute(
            "SELECT item FROM search_results WHERE digest=? AND owner=? AND epoch=? AND expires>?",
            (digest(body.work), u["id"], u["epoch"], now()),
        ).fetchone()
    if row:
        item = json.loads(row[0])
    elif body.work in CATALOG:
        # Keep existing local-only bookmarks usable; no external lookup here.
        s = find_site(rows, "demo")
        spec = Search(query=CATALOG[body.work], sites=["demo"]).model_dump()
        item = result(hub, spec, s, hub.lookup(rows, spec, s)[0][0][0])
    else:
        fail(410, "EXPIRED", "搜索结果已失效，请重新搜索")
    s = validate(rows, u, hub, item)
    try:
        verified, raw = hub.prepare(rows, s, item)
    except Problem as exc:
        fail(409, "VERIFY", str(exc))
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        fail(502, "BAD_RESPONSE", "站点返回异常，请重新核验")
    ticket = token()
    with store.transaction(True) as db:
        validate(snapshot(db), actor(db, req), hub, item)
        db.execute("DELETE FROM previews WHERE expires<=?", (now(),))
        db.execute(
            "INSERT INTO previews VALUES(?,?,?,?,?,?)",
            (
                digest(ticket),
                u["id"],
                u["epoch"],
                item["work"],
                now() + 300,
                json.dumps(verified),
            ),
        )
    if raw:
        hub.remember(digest(ticket), raw)
    return {
        **describe(verified),
        "verificationId": ticket,
        "season": item["spec"]["season"],
        "expiresIn": 300,
        "sample": verified["client"] == SAMPLE,
        "rule": verified["rule"],
        "partial": verified.get("partial", False),
        "files": [
            dict(episode=f["episode"], name=f["name"], size=f["size"])
            for f in verified.get("layout", [])
            if f["episode"]
        ],
        "follow": bool(
            s["follow"]
            and item["spec"]["kind"] in ("tv", "anime")
            and not item.get("onceOnly")
            and (
                s["adapter"] == "sample"
                or s["adapter"] in ("nexusphp", "colapt")
                and verified["hr"] == 0
            )
        ),
    }
