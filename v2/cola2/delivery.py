"""Both personal actions share one durable physical claim per canonical content unit."""

import json
import secrets
import sqlite3
from contextlib import closing
from typing import Annotated, Literal

from fastapi import APIRouter, Header, Query, Request
from pydantic import Field

from . import packs
from .catalog import validate
from .common import Body, Store, digest, fail, now, page, station_key, token
from .connectors import CATALOG, SAMPLE
from .identity import actor
from .legacy.clients import Problem
from .sites import find_site, follow_sources, followable, permit, snapshot, source_mode

router = APIRouter()


class Sandbox:
    def __init__(self, path):
        self.path = path
        with closing(sqlite3.connect(path)) as con:
            con.execute(
                "CREATE TABLE IF NOT EXISTS calls(client TEXT,hash TEXT,tag TEXT,file_index INTEGER)"
            )

    def add(self, op):
        # Count every invocation. Deduplication belongs to the coordinator.
        with closing(sqlite3.connect(self.path)) as con:
            con.execute(
                "INSERT INTO calls VALUES(?,?,?,?)",
                (op["client"], op["hash"], op["id"], op["file_index"]),
            )
            con.commit()

    def confirmed(self, op):
        with closing(sqlite3.connect(self.path)) as con:
            rows = con.execute(
                "SELECT tag,file_index FROM calls WHERE client=? AND hash=?",
                (op["client"], op["hash"]),
            ).fetchall()
        return rows == [(op["id"], op["file_index"])]


TRANSFER = {
    "pausedDL": "paused",
    "stoppedDL": "paused",
    "pausedUP": "paused",
    "stoppedUP": "paused",
    "downloading": "downloading",
    "forcedDL": "downloading",
    "stalledDL": "stalled",
    "queuedDL": "waiting",
    "queuedUP": "waiting",
    "checkingDL": "checking",
    "checkingUP": "checking",
    "checkingResumeData": "checking",
    "moving": "moving",
    "uploading": "uploading",
    "forcedUP": "uploading",
    "stalledUP": "seeding",
    "error": "error",
    "missingFiles": "missing",
    "allocating": "waiting",
}


def whole_progress(row):
    total, done = row.get("total_size"), row.get("completed")
    if type(total) is int and type(done) is int and 0 <= done <= total and total > 0:
        return done / total
    return None


def reconcile(store, sink, op, hub):
    if op["phase"] not in ("active", "starting"):
        return
    proof = json.loads(op["proof"])
    each = {}
    transfer = None
    traffic = False
    try:
        if op["client"] == SAMPLE:
            if not sink.confirmed(op):
                return
            progress = None
        else:
            if proof.get("layout"):
                row = packs.owned(hub, op, proof)
                each = packs.mapped(proof, hub.qb.files(op["hash"]))[0]
                progress = min(each.values())
            else:
                data = hub.transfer_info(op)
                if not data:
                    raise Problem("原任务归属或状态无法确认")
                row, progress = data
            transfer = TRANSFER.get(row.get("state"))
            if not transfer or (op["phase"] == "starting" and transfer == "paused"):
                raise Problem("启动结果尚未确认")
            traffic = any(
                row.get(k, 0) > 0 for k in ("uploaded", "downloaded", "completed")
            )
            if transfer in ("missing", "error"):
                progress = None
                each = {}

    except packs.ERRORS as exc:
        with store.transaction(True) as db:
            if not db.execute(
                "SELECT 1 FROM operations WHERE id=? AND phase=?",
                (op["id"], op["phase"]),
            ).fetchone():
                return
            if getattr(exc, "code", "") == "qb_auth":
                db.execute("UPDATE operations SET lost_count=3 WHERE id=?", (op["id"],))
            if op["transfer"] != "unknown":
                db.execute(
                    "INSERT INTO transfer_log VALUES(?,?,?,NULL)",
                    (op["id"], now(), "unknown"),
                )
            db.execute(
                "UPDATE operations SET state='unknown',transfer='unknown',progress=NULL,idle_from=NULL,lost_count=lost_count+1,checked=? WHERE id=?",
                (now(), op["id"]),
            )
            db.execute(
                "UPDATE operations SET hits=0,last_sample=NULL,since=NULL WHERE id=?",
                (op["id"],),
            )
            db.execute("UPDATE parts SET progress=NULL WHERE operation=?", (op["id"],))
        return
    with store.transaction(True) as db:
        # A delayed status reply cannot reopen a reserved or removed download.
        if not db.execute(
            "SELECT 1 FROM operations WHERE id=? AND phase=?", (op["id"], op["phase"])
        ).fetchone():
            return
        if transfer and transfer != op["transfer"]:
            db.execute(
                "INSERT INTO transfer_log VALUES(?,?,?,?)",
                (op["id"], now(), transfer, progress),
            )
        if transfer in ("missing", "error"):
            db.execute("UPDATE parts SET progress=NULL WHERE operation=?", (op["id"],))
        db.execute(
            """UPDATE operations SET state='accepted',phase='active',progress=?,checked=?,transfer=?,
            transferred=max(transferred,?) WHERE id=?""",
            (
                progress,
                now(),
                transfer,
                int(traffic or any(each.values()) or bool(progress)),
                op["id"],
            ),
        )
        if op["client"] != SAMPLE:
            idle = (
                transfer in ("stalled", "downloading")
                and row.get("dlspeed") == 0
                and progress is not None
                and progress < 1
            )
            since = (
                op["idle_from"]
                if idle
                and op["progress"] == progress
                and now() - (op["checked"] or 0) <= 180
                else None
            )
            db.execute(
                "UPDATE operations SET idle_from=?,lost_count=0 WHERE id=?",
                ((since or now()) if idle else None, op["id"]),
            )
            proof["wholeProgress"] = whole_progress(row)
            completion = row.get("completion_on")
            if (
                not proof.get("added")
                and type(row.get("added_on")) is int
                and abs(row["added_on"] - proof.get("sent", 0)) <= 120
            ):
                proof["added"] = row["added_on"]
            proof["stationKey"] = station_key(
                getattr(hub, "instance", None),
                op["hash"],
                proof.get("added"),
                proof.get("site"),
                proof.get("rid"),
            )
            db.execute(
                "UPDATE operations SET completed=?,proof=? WHERE id=?",
                (
                    completion
                    if progress == 1
                    and type(completion) is int
                    and 0 < completion <= now()
                    else None,
                    json.dumps(proof),
                    op["id"],
                ),
            )
        for ep, value in each.items():
            db.execute(
                "UPDATE parts SET progress=? WHERE operation=? AND episode=?",
                (value, op["id"], ep),
            )


def sync_transfers(store, hub, sink):
    """Rotate through known operations only. Never add, resume, or change a selection."""
    if not hub.qb or not hub.jobs.acquire(blocking=False):
        return
    try:
        with store.transaction() as db:
            rows = db.execute(
                """SELECT * FROM operations
              WHERE client=? AND phase IN ('active','starting') AND state!='queued'
              AND (checked IS NULL OR checked<=?) AND EXISTS
              (SELECT 1 FROM records r WHERE r.operation=operations.id)
              ORDER BY checked,id LIMIT 12""",
                (hub.client, now() - 30),
            ).fetchall()
        for row in rows:
            reconcile(store, sink, row, hub)
    finally:
        hub.jobs.release()


def authorized(db, proof, hub):
    u = db.execute(
        "SELECT * FROM users WHERE id=? AND status='active' AND epoch=?",
        (proof["owner"], proof["epoch"]),
    ).fetchone()
    site = find_site(snapshot(db), proof["site"])
    return bool(
        u
        and permit(site, u, proof["follow"])
        and site["revision"] == proof["revision"]
        and proof["version"] == hub.version
        and (
            not proof.get("sub")
            or db.execute(
                "SELECT 1 FROM subscriptions WHERE id=? AND status='active' AND revision=?",
                (proof["sub"], proof["subrev"]),
            ).fetchone()
        )
    )


def start_pack(store, hub, op, proof):
    packs.configure(store, hub, op, proof)
    packs.owned(hub, op, proof, True)
    with store.transaction(True) as db:
        if not authorized(db, proof, hub):
            raise Problem("原授权已变更")
        if not db.execute(
            "UPDATE operations SET phase='starting' WHERE id=? AND phase='configuring'",
            (op["id"],),
        ).rowcount:
            raise Problem("请先核对下载器")
    hub.qb.start(op["hash"])
    # qB acknowledges start before its info endpoint reflects the transition.
    packs.wait_for(lambda: packs.inspect(hub, op, proof))


def dispatch(store, sink, oid, hub, raw=None):
    with hub.jobs:
        with store.transaction(True) as db:
            op = db.execute(
                "SELECT * FROM operations WHERE id=? AND state='queued' AND phase='active'",
                (oid,),
            ).fetchone()
            if not op:
                return
            proof = json.loads(op["proof"])
            if proof:
                if not authorized(db, proof, hub):
                    return
            elif not db.execute(
                "SELECT 1 FROM records r JOIN users u ON u.id=r.owner WHERE r.operation=? AND u.status='active'",
                (oid,),
            ).fetchone():
                return
            if op["client"] != SAMPLE and (not raw or op["client"] != hub.client):
                return
            stopped = bool(proof.get("layout") or proof.get("originalFile"))
            if proof:
                proof["sent"] = now()
            db.execute(
                "UPDATE operations SET state='unknown',proof=?,phase=? WHERE id=?",
                (json.dumps(proof), "configuring" if stopped else "active", oid),
            )
        try:
            if op["client"] == SAMPLE:
                sink.add(op)
            elif stopped:
                if not hub.send(op, raw, stopped=True):
                    return
                start_pack(store, hub, op, proof)
            else:
                hub.send(op, raw)
        except (*packs.ERRORS, sqlite3.Error):
            return
        with store.transaction() as db:
            op = db.execute("SELECT * FROM operations WHERE id=?", (oid,)).fetchone()
        reconcile(store, sink, op, hub)


def recover(store, sink, hub):
    # Never initiate a network action on startup, or resend an ambiguous POST.
    with store.transaction(True) as db:
        db.execute("""UPDATE operations SET phase='held',note='交接中断，请核对两份任务'
            WHERE phase IN ('switching','staged')""")
        db.execute(
            "UPDATE switches SET state='held' WHERE state IN ('staging','stopping','starting')"
        )
        db.execute(
            "UPDATE operations SET hits=0,since=NULL,last_sample=NULL WHERE hits>0"
        )
    with store.transaction() as db:
        pending = db.execute(
            "SELECT * FROM operations WHERE client=? AND state!='accepted'", (SAMPLE,)
        ).fetchall()
    for op in pending:
        if op["state"] == "queued":
            dispatch(store, sink, op["id"], hub)
        else:
            reconcile(store, sink, op, hub)


class Schedule(Body):
    sourceMode: Literal["global", "custom"] | None = None
    preferredGroup: str | None = Field(
        default=None, max_length=48, pattern=r"^[A-Za-z0-9_.-]*$"
    )
    automatic: bool = False
    interval: int = Field(default=30, ge=15, le=1440)
    switch: bool = False


class DestinationRef(Body):
    id: str = Field(min_length=1, max_length=64)
    revision: int = Field(ge=1)


class SelectedFolder(Body):
    path: str = Field(min_length=1, max_length=950)


class Choice(Schedule):
    destination: DestinationRef | SelectedFolder | None = None
    verificationId: str = Field(min_length=20, max_length=128)
    episode: int = Field(ge=0, le=9999)
    episodes: list[int] | None = Field(default=None, min_length=1, max_length=1000)
    multi: bool = False
    sources: dict[str, int] | None = Field(default=None, min_length=1, max_length=32)
    notify: bool = False


def reserve(db, u, item, numbers, kind, hub, sub=None, previous=None):
    oid = token()
    sample = item["client"] == SAMPLE
    season = item["spec"]["season"]
    candidate = (
        digest(f"{item['work']}:{season}:{numbers}:{item['site']}")
        if sample
        else item["hash"]
    )
    if any(
        db.execute("SELECT 1 FROM legacy_hashes WHERE hash=?", (key,)).fetchone()
        for key in item.get("hashes", [candidate])
    ):
        fail(409, "LEGACY_HASH", "旧下载器已登记此任务，禁止再次提交")
    if db.execute(
        "SELECT 1 FROM legacy_import WHERE NOT EXISTS (SELECT 1 FROM handover)"
    ).fetchone():
        fail(409, "REHEARSAL", "演练卷禁止新增传输")
    if (
        not sample
        and db.execute(
            """SELECT 1 FROM legacy_coverage WHERE work LIKE 'legacy:%'
        UNION ALL SELECT 1 FROM subscriptions WHERE work LIKE 'legacy:%' AND status!='removed' LIMIT 1"""
        ).fetchone()
    ):
        fail(409, "LEGACY_MAPPING", "历史作品尚未全部映射，请核对后重新生成接管卷")
    layout = item.get("layout", [])
    if layout and not item["partial"] and numbers != item["episodes"]:
        fail(409, "WHOLE", "此来源要求整包下载，不能只提交缺失集")
    from .connections import item as override
    from .connections import validate_path

    if not sample and override(db, "qb")["revision"] != getattr(hub, "applied", {}).get(
        "qb", 0
    ):
        fail(409, "PENDING", "下载器设置已变化，重启新版服务后再提交")
    suffix = (json.loads(sub["policy"]) if sub else item).get("folder", "")
    if not sample:
        validate_path(hub.path + suffix, hub.path)
    original = None
    if sub and not sample:
        naming = json.loads(sub["policy"])
        if naming.get("sourceMode") or naming.get("restored"):
            label = naming.get("fileTitle") or sub["title"]
            if layout:
                layout = packs.named_layout(layout, label, season)
            elif item.get("file") and len(numbers) == 1:
                original = item["file"]
                item = dict(
                    item, file=packs.destination(label, season, numbers[0], original)
                )
    chosen = {f["episode"]: f["size"] for f in layout if f["episode"] in numbers}
    if layout and sorted(chosen) != numbers:
        fail(409, "LAYOUT", "选集与文件不匹配")
    proof = dict(
        owner=u["id"],
        epoch=u["epoch"],
        site=item["site"],
        revision=item["revision"],
        version=hub.version,
        follow=kind != "once",
        quality=item["quality"],
        media_type=item["spec"].get("kind", "tv"),
        year=item["spec"].get("year", ""),
        tag="cola-" + secrets.token_hex(16),
        file=item.get("file"),
        bundle=item.get("bundle"),
        hashes=item.get("hashes"),
        cost=item.get("cost", "免费"),
        originalFile=original,
        size=sum(chosen.values()) if layout else item["size"],
        path="" if sample else hub.path + suffix + "/" + oid,
        folder=suffix,
        sub=sub and sub["id"],
        generation=sub and json.loads(sub["policy"]).get("generation"),
        subrev=sub and sub["revision"],
        layout=layout,
        selected=numbers,
        hr=item["hr"],
        rule=item.get("rule", ""),
        rid=item["rid"],
        visited=[item["site"]],
        changes=0,
        last_change=0,
        automatic=bool(
            kind == "check" and sub and json.loads(sub["policy"]).get("switch")
        ),
        sent=now(),
    )
    if previous:
        old = json.loads(previous["proof"])
        proof.update(
            history=old.get("history", [])
            + [
                dict(
                    at=now(),
                    source=old["site"],
                    target=item["site"],
                    hits=previous["hits"],
                    minutes=max(0, previous["elapsed"]),
                )
            ],
            visited=old["visited"] + [item["site"]],
            changes=old["changes"] + 1,
            last_change=now(),
            automatic=True,
        )
    if db.execute(
        "SELECT 1 FROM seeds WHERE client=? AND hash=?", (item["client"], candidate)
    ).fetchone():
        fail(409, "HASH_CONFLICT", "已有独立任务，不能重复添加")
    try:
        db.execute(
            """INSERT INTO operations(id,client,hash,file_index,state,proof,phase)
            VALUES(?,?,?,?,'queued',?,?)""",
            (
                oid,
                item["client"],
                candidate,
                numbers[0] - 1 if sample else 0,
                json.dumps(proof),
                "staged" if previous else "active",
            ),
        )
    except sqlite3.IntegrityError:
        fail(
            409, "HASH_CONFLICT", "该种子已有任务，不能改变其选集，请为缺集选择其他来源"
        )
    for ep in numbers:
        db.execute(
            "INSERT INTO parts(operation,episode,bytes) VALUES(?,?,?)",
            (oid, ep, chosen.get(ep, item["size"])),
        )
    return oid


def attach(db, u, item, numbers, kind, key, payload, hub, sub=None):
    season = item["spec"]["season"]
    work = item["work"]
    numbers = sorted(numbers)
    claims = {}
    for coverage in db.execute(
        "SELECT episode,reason FROM legacy_coverage WHERE work=? AND season=?",
        (work, season),
    ):
        if coverage["episode"] in numbers and coverage["reason"] != "matched":
            fail(409, "LEGACY_REVIEW", "旧任务或外部选集待核对，已阻止重复下载")
    for old in db.execute(
        """SELECT c.episode,o.* FROM claims c JOIN operations o ON o.id=c.operation
        WHERE c.work=? AND c.season=?""",
        (work, season),
    ):
        ep = old["episode"]
        if ep not in numbers:
            continue
        if old["phase"] == "legacy":
            # Never infer equivalence from a title or a matching episode alone.
            verified = db.execute(
                """SELECT 1 FROM legacy_tasks t JOIN legacy_hashes h ON h.canonical=?
                WHERE t.operation=? AND t.verdict='matched' AND h.hash=?""",
                (old["hash"], old["id"], item.get("hash", "")),
            ).fetchone()
            if (
                not verified
                or old["state"] != "accepted"
                or old["progress"] != 1
                or old["transfer"] not in ("seeding", "uploading")
            ):
                fail(409, "LEGACY_REVIEW", "旧任务已占用该集，需核对版本与做种状态")
            claims[ep] = old["id"]
            continue
        proof = json.loads(old["proof"])
        if (
            old["client"] != item["client"]
            or proof.get("quality", item["quality"]) != item["quality"]
            or old["phase"]
            in (
                "switching",
                "held",
                "retired",
                "staged",
                "cleaning",
                "detached",
                "removed",
            )
        ):
            fail(409, "INCOMPATIBLE", "已有交付需要核对，不能重复添加")
        claims[ep] = old["id"]
    missing = [n for n in numbers if n not in claims]
    oid = None
    if missing:
        oid = reserve(db, u, item, missing, kind, hub, sub)
        for ep in missing:
            db.execute("INSERT INTO claims VALUES(?,?,?,?)", (work, season, ep, oid))
            claims[ep] = oid
    ids = []
    for ep in numbers:
        rid = token()
        db.execute(
            """INSERT INTO records(id,owner,operation,kind,work,season,episode,created,request_key,payload,title,release,site,reused)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                rid,
                u["id"],
                claims[ep],
                kind,
                work,
                season,
                ep,
                now(),
                key if not ids else "part:" + digest(key + ":" + str(ep)),
                payload,
                sub["title"] if sub else item["title"],
                item["release"],
                item["label"],
                int(ep not in missing),
            ),
        )
        ids.append(rid)
    return ids[0], oid, len(missing)


def site_can_switch(db, key):
    return db.execute("SELECT handoff FROM sites WHERE id=?", (key,)).fetchone()[0]


def allow_switch(rows, sources):
    return sum(bool(s["handoff"]) for s in rows if s["id"] in sources) >= 2


def subscribe_rule(db, u, item, body, hub=None):
    if item.get("onceOnly") or item["spec"]["kind"] in ("music", "private"):
        fail(422, "ONCE", "此资源仅支持单次下载")
    if item["spec"]["kind"] == "movie":
        fail(422, "MOVIE", "电影只支持单次下载")
    if item["client"] != SAMPLE and item["hr"] != 0:
        fail(409, "PROTECTION", "保种状态不明确，无法自动追更")
    spec = item["spec"]
    spec = dict(spec)
    spec.pop("_manual", None)
    sources = {item["site"]: item["revision"]}
    if body.sourceMode:
        available = follow_sources(
            snapshot(db), u, hub, spec["kind"], item["client"] == SAMPLE
        )
        if body.sourceMode == "custom":
            requested = body.sources or sources
            if any(available.get(k) != v for k, v in requested.items()):
                fail(409, "SOURCE", "追更站点不可用或授权已变化，请刷新")
            sources = dict(requested)
        else:
            sources = available
        if item["site"] not in sources:
            fail(422, "SOURCE", "首次下载站点必须包含在追更来源中")
        spec = dict(spec, sites=list(sources), revisions=sources)
    elif body.multi:
        for s in snapshot(db):
            if (
                s["id"] in spec["sites"]
                and followable(s, spec["kind"])
                and (s["adapter"] == "sample") == (item["client"] == SAMPLE)
                and permit(s, u, True)
                and spec["revisions"].get(s["id"]) == s["revision"]
            ):
                sources[s["id"]] = s["revision"]
    if body.switch and (
        not body.automatic
        or not allow_switch(snapshot(db), sources)
        or not site_can_switch(db, item["site"])
    ):
        fail(422, "SWITCH", "自动换源需开启自动检查，原站和至少一个备用站需授权换源")
    policy = {
        "sourceMode": body.sourceMode,
        "generation": token(),
        "fileTitle": (item["title"] if item.get("mediaId") else spec.get("query"))
        or item["title"],
        "folder": item.get("folder", ""),
        "interval": body.interval,
        "switch": body.switch,
        "sources": sources,
        "spec": spec,
        "quality": item["quality"],
        "preferredGroup": body.preferredGroup
        if body.preferredGroup is not None
        else item.get("releaseGroup", ""),
        "site": item["site"],
        "version": hub.follow_version(sources) if hub else item["version"],
        "automatic": body.automatic,
    }
    return save_subscription(
        db, u, item["work"], spec["season"], body.episode, item["title"], policy
    )


def save_subscription(db, u, work, season, start, title, policy):
    sid = token()
    previous = db.execute(
        "SELECT * FROM subscriptions WHERE owner=? AND work=? AND season=?",
        (u["id"], work, season),
    ).fetchone()
    if previous:
        if previous["status"] != "removed":
            fail(409, "ALREADY_SUBSCRIBED", "你已订阅本季")
        sid = previous["id"]
    db.execute(
        """INSERT INTO subscriptions(id,owner,work,season,start,created,title,policy,status,due)
      VALUES(?,?,?,?,?,?,?,?,'active',?) ON CONFLICT(id) DO UPDATE SET
      status='active',revision=revision+1,start=excluded.start,created=excluded.created,checked=NULL,summary='',
      title=excluded.title,policy=excluded.policy,due=excluded.due""",
        (
            sid,
            u["id"],
            work,
            season,
            start,
            now(),
            title,
            json.dumps(policy),
            now() + policy["interval"] * 60 if policy["automatic"] else None,
        ),
    )
    return db.execute("SELECT * FROM subscriptions WHERE id=?", (sid,)).fetchone()


def submit(store, req, kind, body, key):
    hub = req.app.state.hub
    numbers = sorted(body.episodes or [body.episode])
    if (
        numbers[0] != body.episode
        or len(set(numbers)) != len(numbers)
        or key.startswith("part:")
    ):
        fail(422, "SELECTION", "起始集必须是选集的第一集，且不能重复")
    if (
        body.sourceMode is None
        and body.sources is None
        and body.destination is None
        and not body.notify
        and body.episodes is None
        and not body.switch
        and body.interval == 30
    ):
        payload = digest(
            json.dumps(
                dict(
                    verificationId=body.verificationId,
                    episode=body.episode,
                    automatic=body.automatic,
                    multi=body.multi,
                ),
                separators=(",", ":"),
            )
        )
    else:
        payload = digest(
            body.model_dump_json(
                exclude={"sourceMode", "sources"}
                if body.sourceMode is None and body.sources is None
                else set()
            )
        )
    raw = None
    new = False
    ticket = digest(body.verificationId)
    with store.transaction() as db:
        u = actor(db, req)
        current = db.execute(
            "SELECT item FROM previews WHERE digest=? AND owner=? AND epoch=? AND expires>?",
            (ticket, u["id"], u["epoch"], now()),
        ).fetchone()
        prior = db.execute(
            "SELECT 1 FROM records WHERE owner=? AND kind=? AND request_key=?",
            (u["id"], kind, key),
        ).fetchone()
        rows = snapshot(db)
    if current and not prior:
        item = json.loads(current["item"])
        site = validate(rows, u, hub, item, kind == "subscription")
        if item["client"] != SAMPLE:
            try:
                hub.recheck(rows, site, item)
            except Problem as exc:
                fail(409, "STALE", str(exc))
            except (ValueError, AttributeError, KeyError, TypeError, OSError):
                fail(502, "VERIFY", "重新核验失败，未提交下载")
    with store.transaction(True) as db:
        u = actor(db, req)
        prev = db.execute(
            "SELECT * FROM records WHERE owner=? AND kind=? AND request_key=?",
            (u["id"], kind, key),
        ).fetchone()
        if prev:
            if prev["payload"] != payload:
                fail(409, "KEY_CONFLICT", "请求标识已用于其他内容")
            if prev["hidden_at"] is not None:
                fail(410, "HISTORY_REMOVED", "该请求已处理，个人下载记录已删除")
            rid = prev["id"]
        else:
            ticket = digest(body.verificationId)
            selection = db.execute(
                "DELETE FROM previews WHERE digest=? AND owner=? AND epoch=? RETURNING *",
                (ticket, u["id"], u["epoch"]),
            ).fetchone()
            if not selection or selection["expires"] <= now():
                fail(410, "TICKET_EXPIRED", "核验已失效，请重新选择资源")
            item = json.loads(selection["item"])
            site = validate(snapshot(db), u, hub, item, kind == "subscription")
            if not set(numbers).issubset(item["episodes"]):
                fail(422, "EPISODE", "集号与已核验资源不符")
            if kind == "subscription" and site["adapter"] not in (
                "nexusphp",
                "sample",
                "colapt",
            ):
                fail(422, "FOLLOW", "此协议暂不支持自动交付")
            if body.destination:
                from .connections import resolve

                if item["client"] == SAMPLE:
                    fail(422, "SAMPLE", "样本不使用实际目录")
                item["folder"] = resolve(db, u, hub, body.destination.model_dump())
            sub = (
                subscribe_rule(db, u, item, body, hub)
                if kind == "subscription"
                else None
            )
            rid, oid, new = attach(db, u, item, numbers, kind, key, payload, hub, sub)
            if body.notify:
                db.execute(
                    "UPDATE records SET movie_notify=1 WHERE owner=? AND payload=?",
                    (u["id"], payload),
                )
            if item["client"] != SAMPLE:
                raw = hub.take(ticket)
                if new and not raw:
                    fail(410, "TICKET_EXPIRED", "核验缓存已失效，请重新选择资源")
    if new:
        dispatch(store, req.app.state.sink, oid, hub, raw)
    result = record(rid, req, store)
    result["episodes"] = numbers
    with store.transaction() as db:
        owner = actor(db, req)
        states = {
            r[0]
            for r in db.execute(
                "SELECT o.state FROM records r JOIN operations o ON r.operation=o.id WHERE r.owner=? AND r.payload=? AND r.kind=?",
                (owner["id"], payload, kind),
            )
        }
        if "unknown" in states:
            result["state"] = "unknown"
        elif "queued" in states:
            result["state"] = "queued"
    return result


Key = Annotated[str, Header(alias="Idempotency-Key", min_length=8, max_length=100)]


@router.post("/me/deliveries")
def once(body: Choice, req: Request, store: Store, key: Key):
    return submit(store, req, "once", body, key)


@router.post("/me/subscriptions")
def subscribe(body: Choice, req: Request, store: Store, key: Key):
    return submit(store, req, "subscription", body, key)


# The table never joins receipts, import jobs, legacy snapshots or change history.
RECORD_LIST = """SELECT r.id,r.work,r.title,r.season,r.episode,r.site,r.created,
 r.cleaned,o.phase,o.state,o.transfer,o.client='sandbox-v1' AS sample,
 CASE WHEN json_array_length(o.proof,'$.layout')>0 THEN p.progress ELSE o.progress END progress
 FROM visible_records r JOIN operations o ON r.operation=o.id
 LEFT JOIN parts p ON p.operation=o.id AND p.episode=r.episode WHERE r.owner=?"""


def record_status(r):
    if r["cleaned"]:
        return "cleaned"
    if r["phase"] in ("held", "switching"):
        return "unknown"
    if r["phase"] in ("configuring", "cleaning", "detached"):
        return r["phase"]
    if r["phase"] == "legacy" and r["transfer"] in ("paused", "seeding"):
        return "legacy_" + r["transfer"]
    if r["state"] != "accepted":
        return r["state"]
    return r["transfer"] or ("sample" if r["sample"] else "accepted")


def record_summary(r):
    status = record_status(r)
    item = {k: r[k] for k in ("id", "season", "episode", "site", "created")}
    item.update(title=r["title"] or CATALOG.get(r["work"], "历史记录"), status=status)
    if (
        status in ("downloading", "paused", "waiting", "stalled")
        and r["progress"] is not None
        and r["progress"] < 1
    ):
        item["progress"] = r["progress"]
    return item


READ = """SELECT r.id,r.kind,r.work,r.season,r.episode,r.created,r.payload AS batch,o.state,o.transfer,r.reused,r.title,r.release,r.site,
 o.progress selectionProgress,json_extract(o.proof,'$.wholeProgress') wholeProgress,
 (SELECT json_extract(report,'$.receipts.' || json_extract(o.proof,'$.stationKey')) FROM seed_sync WHERE id=1) receipt,
 CASE WHEN json_array_length(o.proof,'$.layout')>0 THEN p.progress ELSE o.progress END progress,
 (SELECT substr(j.id,1,8)||' · '||j.summary FROM import_jobs j WHERE j.operation=r.operation AND j.episode=r.episode) AS importStatus,
 r.pinned,r.cleaned,CASE WHEN json_extract(o.proof,'$.owner')=r.owner THEN o.note ELSE '' END note,
 CASE WHEN json_extract(o.proof,'$.owner')=r.owner THEN json_extract(o.proof,'$.history') END history,o.phase,o.checked,o.transferred,
 json_extract(o.proof,'$.hr') hr,json_extract(o.proof,'$.rule') rule,
 (json_array_length(o.proof,'$.layout')>0 OR json_extract(o.proof,'$.pack')=1) AS pack,
 (SELECT json_extract(t.snapshot,'$.seeding_time') FROM legacy_tasks t WHERE t.operation=o.id AND t.verdict='matched' AND json_extract(o.proof,'$.owner')=r.owner) seedSeconds,
 json_extract(o.proof,'$.changes') changes,
 (json_extract(o.proof,'$.owner')=r.owner AND o.phase='configuring') canResume,
 o.client='sandbox-v1' AS sample FROM visible_records r JOIN operations o ON r.operation=o.id LEFT JOIN parts p ON p.operation=o.id AND p.episode=r.episode WHERE r.owner=?"""


def station_status(receipt):
    if not receipt:
        return "unknown"
    if not 0 <= now() - receipt["at"] <= 86400:
        return "stale"
    if receipt.get("partial"):
        return "partial"
    if receipt.get("active") is True:
        return "confirmed"
    if receipt.get("active") is False:
        return "inactive"
    if (receipt.get("seconds") or 0) > 0:
        return "history"
    return "unknown"


def present(row):
    out = dict(row)
    out["title"] = out["title"] or CATALOG.get(out["work"], "历史记录")
    if "policy" in out:
        policy = json.loads(out.pop("policy"))
        out["sample"] = out["work"] in CATALOG
        if policy.get("legacy"):
            out.update(legacy=True, startMode=policy["startMode"])
        out["advance"] = bool(policy.get("seriesId"))
        out["sourceMode"] = source_mode(policy)
        out["sources"] = list(policy.get("sources", {}))
        out["category"] = policy.get("spec", {}).get("kind", "tv")
        out["query"] = policy.get("spec", {}).get("query", "")
        out["automatic"] = policy.get("automatic", False)
        out["quality"] = policy.get("quality", "")
        out["interval"] = policy.get("interval", 30)
        out["switch"] = policy.get("switch", False)
    else:
        raw = out.pop("receipt", None)
        receipt = json.loads(raw) if raw else None
        out["stationStatus"] = station_status(receipt)
        out["stationChecked"] = receipt["at"] if receipt else None
        if (
            out["state"] != "accepted"
            or out["phase"] not in ("active", "legacy")
            or out["cleaned"]
            or out["transfer"] in ("missing", "error", "unknown", "checking")
        ):
            out["wholeProgress"] = out["selectionProgress"] = None
            out["stationStatus"] = "unknown"
            out["stationChecked"] = None
        if out["phase"] == "legacy":
            out["legacy"] = True
        else:
            out.pop("seedSeconds", None)
        out.pop("batch", None)
        out["history"] = json.loads(out["history"] or "[]")
        for flag in ("canResume", "pinned", "pack", "sample"):
            out[flag] = bool(out[flag])
        if out["phase"] in ("held", "switching"):
            out.update(state="unknown", progress=None)
        out["protection"] = (
            "已清理，保留历史覆盖"
            if out["cleaned"]
            else "移除回执待核实"
            if out["phase"] == "cleaning"
            else "已脱离整包做种"
            if out["phase"] == "detached"
            else "已锁定保留"
            if out["pinned"]
            else "原任务待核对，保留文件"
            if out["state"] != "accepted"
            else "有 H&R 要求"
            if out["hr"] == 1
            else "保种规则待确认"
            if out["hr"] != 0
            else "已有传输，保留做种"
            if out["transferred"]
            else "保留原任务"
        )
        if out.get("legacy"):
            out["protection"] = "保留旧任务与文件，禁止自动清理"
    return out


@router.get("/admin/migration")
def migration_summary(req: Request, store: Store):
    with store.transaction() as db:
        user = actor(db, req, True)
        row = db.execute(
            "SELECT report FROM legacy_import WHERE owner=?", (user["id"],)
        ).fetchone()
        if not row:
            fail(404, "NOT_FOUND", "没有旧库演练记录")
        return json.loads(row[0])


@router.post("/me/records/{rid}/reconcile")
def check_record(rid: str, req: Request, store: Store):
    hub = req.app.state.hub
    with hub.jobs:
        op = owned_operation(req, store, rid)
        reconcile(store, req.app.state.sink, op, hub)
    return record(rid, req, store)


def owned_operation(req, store, rid, *, resume=False):
    with store.transaction() as db:
        u = actor(db, req)
        op = db.execute(
            "SELECT o.* FROM operations o JOIN visible_records r ON r.operation=o.id WHERE r.id=? AND r.owner=?",
            (rid, u["id"]),
        ).fetchone()
        if not op:
            fail(404, "NOT_FOUND", "记录不存在")
        if resume:
            proof = json.loads(op["proof"])
            if (
                op["phase"] != "configuring"
                or proof.get("owner") != u["id"]
                or not authorized(db, proof, req.app.state.hub)
            ):
                fail(409, "LOCKED", "当前任务或授权不允许继续选集")
        return op


@router.post("/me/records/{rid}/continue")
def continue_pack(rid: str, req: Request, store: Store):
    hub = req.app.state.hub
    with hub.jobs:
        op = owned_operation(req, store, rid, resume=True)
        proof = json.loads(op["proof"])
        with store.transaction() as db:
            rows = snapshot(db)
        try:
            hub.detail(
                rows, find_site(rows, proof["site"]), {**proof, "hash": op["hash"]}
            )
            start_pack(store, hub, op, proof)
        except packs.ERRORS:
            fail(409, "STOPPED", "无法确认免费状态、原任务或选集，请核对下载器")
        reconcile(store, req.app.state.sink, owned_operation(req, store, rid), hub)
    return record(rid, req, store)


@router.delete("/me/records/{rid}")
def dismiss_record(rid: str, req: Request, store: Store):
    # Only the personal projection changes. Keep the physical reference, pins,
    # coverage and request key even after the last user dismisses their history.
    with store.transaction(True) as db:
        uid = actor(db, req)["id"]
        row = db.execute(
            """SELECT o.phase FROM visible_records r JOIN operations o ON o.id=r.operation
               WHERE r.owner=? AND r.id=?""",
            (uid, rid),
        ).fetchone()
        if not row:
            fail(404, "NOT_FOUND", "记录不存在")
        if row["phase"] in ("cleaning", "configuring", "switching", "held"):
            fail(409, "BUSY", "请先核对清理、选集或换源结果，再删除记录")
        db.execute(
            "UPDATE records SET hidden_at=? WHERE id=? AND owner=?", (now(), rid, uid)
        )
        db.execute(
            """DELETE FROM media_queue WHERE scope=? AND object=?
               AND kind IN ('subtitle','metadata') AND started IS NULL""",
            (uid, rid),
        )
        return {"deleted": True}


@router.get("/me/records/{rid}")
def record(rid: str, req: Request, store: Store):
    with store.transaction() as db:
        u = actor(db, req)
        row = db.execute(READ + " AND r.id=?", (u["id"], rid)).fetchone()
        if not row:
            fail(404, "NOT_FOUND", "记录不存在")
        item = present(row)
        item["status"] = record_status(item)
        library_details(db, u["id"], [item], False)
        return item


def library_details(db, owner, items, subscriptions, *, titles_only=False):
    """Use only visible same-season links. Explicit clears override inheritance."""
    if not items:
        return
    keys = json.dumps([[x["work"], x["season"]] for x in items])
    scope = """WITH wanted(work,season) AS (
        SELECT DISTINCT value->>0,value->>1 FROM json_each(?)
    ), library AS (
        SELECT id,work,season,episode,cleaned FROM visible_records
        JOIN wanted USING(work,season) WHERE owner=?
        UNION ALL
        SELECT id,work,season,NULL,NULL FROM subscriptions
        JOIN wanted USING(work,season) WHERE owner=? AND status!='removed'
    ) """
    args = (keys, owner, owner)
    counts = {}
    if subscriptions:
        for r in db.execute(
            scope
            + """SELECT work,season,count(DISTINCT episode) AS recorded FROM library
            WHERE episode>0 AND cleaned IS NULL GROUP BY work,season""",
            args,
        ):
            counts[r["work"], r["season"]] = r["recorded"]
    direct, shared = {}, {}
    for r in db.execute(
        scope
        + """SELECT work,season,object,current,revision FROM library
        JOIN metadata_links ON object=library.id WHERE owner=? ORDER BY revision DESC,object""",
        (*args, owner),
    ):
        key = r["work"], r["season"]
        m = json.loads(r["current"] or "null")
        direct[r["object"]] = None
        if not m:
            continue
        info = (
            dict(title=m["title"])
            if titles_only
            else dict(
                object=r["object"],
                title=m["title"],
                year=m["date"][:4],
                poster=bool(m["poster"]),
                revision=r["revision"],
                genres=m.get("genres", [])[:3],
                rating=m.get("rating"),
                overview=m.get("overview", "")[:180],
                original=m.get("original", ""),
            )
        )
        direct[r["object"]] = info
        # Do not guess when same-season links disagree.
        shared.setdefault(key, {}).setdefault((m["type"], m["id"]), info)
    for item in items:
        key = item["work"], item["season"]
        if subscriptions:
            item["recordedEpisodes"] = counts.get(key, 0)
        candidates = shared.get(key, {})
        fallback = next(iter(candidates.values())) if len(candidates) == 1 else None
        if info := direct.get(item["id"], fallback):
            if titles_only:
                item["title"] = info["title"]
            else:
                item["metadata"] = info


@router.get("/me/records")
def records(
    req: Request,
    store: Store,
    number: int = Query(1, alias="page", ge=1, le=1000000),
    pageSize: int = Query(20, ge=1, le=50),
):
    with store.transaction() as db:
        uid = actor(db, req)["id"]
        data = page(
            db, RECORD_LIST, (uid,), "r.created DESC,r.id DESC", number, pageSize
        )
        library_details(db, uid, data["items"], False, titles_only=True)
        return dict(
            items=[record_summary(r) for r in data["items"]],
            total=data["total"],
            nextPage=data["nextPage"],
        )


SUB_READ = """SELECT id,work,season,start,created,title,policy,status,summary,checked,revision,due
 FROM subscriptions WHERE owner=? AND status!='removed'"""


@router.get("/me/subscriptions/{sid}")
def subscription_detail(sid: str, req: Request, store: Store):
    with store.transaction() as db:
        u = actor(db, req)
        row = db.execute(SUB_READ + " AND id=?", (u["id"], sid)).fetchone()
        if not row:
            fail(404, "NOT_FOUND", "订阅不存在")
        sub = present(row)
        if sub["sourceMode"] == "global":
            sub["sources"] = list(
                follow_sources(
                    snapshot(db), u, req.app.state.hub, sub["category"], sub["sample"]
                )
            )
        library_details(db, u["id"], [sub], True)
        return sub


@router.get("/me/subscriptions")
def listing(
    req: Request,
    store: Store,
    number: int = Query(1, alias="page", ge=1, le=1000000),
    pageSize: int = Query(20, ge=1, le=50),
    shelf: bool = False,
):
    with store.transaction() as db:
        uid = actor(db, req)["id"]
        data = page(db, SUB_READ, (uid,), "created DESC,id DESC", number, pageSize)
        items = [present(r) for r in data["items"]]
        library_details(db, uid, items, True)
        keys = ("id", "title", "season", "start", "status", "recordedEpisodes")
        if not shelf:
            keys += (
                "legacy",
                "startMode",
                "advance",
                "quality",
                "automatic",
                "interval",
                "due",
                "revision",
            )
        for item in items:
            if not shelf:
                item["editable"] = item["sourceMode"] == "global" or bool(
                    item["sources"]
                )
            if "metadata" in item:
                item["metadata"] = {
                    k: item["metadata"][k]
                    for k in ("object", "title", "year", "poster", "revision", "rating")
                }
        fields = (*keys, "metadata") if shelf else (*keys, "metadata", "editable")
        return dict(
            items=[{k: r[k] for k in fields if k in r} for r in items],
            total=data["total"],
            nextPage=data["nextPage"],
        )


@router.get("/me/tasks/summary")
def summary(req: Request, store: Store):
    with store.transaction() as db:
        u = actor(db, req)
        return dict(
            db.execute(
                """SELECT state,count(*) FROM visible_records r JOIN operations o ON o.id=r.operation
          WHERE owner=? GROUP BY state""",
                (u["id"],),
            ).fetchall()
        )


@router.get("/system/tasks/summary")
def system(req: Request, store: Store):
    with store.transaction() as db:
        actor(db, req, True)
        return dict(
            db.execute(
                "SELECT state,count(*) FROM operations WHERE phase NOT IN ('retired','cancelled') GROUP BY state"
            ).fetchall()
        )
