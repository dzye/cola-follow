"""Validate the selected qB file twice. Candidate bodies and paths never come from the UI."""

import json
import os
import re
from pathlib import PurePosixPath
from typing import Literal

from fastapi import APIRouter, Query, Request
from pydantic import Field

from . import external_subtitles, legacy_subtitles, packs
from .common import Body, Store, digest, fail, now, page, token
from .identity import actor
from .legacy.clients import Problem
from .legacy.subtitles import hardsubs, match, media, providers, storage
from .media_core import current, encode, enqueue, finish, plan, start_run

router = APIRouter(prefix="/me/subtitles")


class Policy(Body):
    enabled: bool = False
    sources: list[Literal["assrt", "subdl"]] = Field(
        default=["assrt", "subdl"], min_length=1, max_length=2
    )
    languages: list[Literal["简英", "简中", "繁英", "繁中"]] = Field(
        default=["简英", "简中", "繁英", "繁中"], min_length=1, max_length=4
    )
    formats: list[Literal["ass", "srt", "ssa", "vtt"]] = Field(
        default=["ass", "srt", "ssa", "vtt"], min_length=1, max_length=4
    )
    types: list[Literal["tv", "movie", "anime", "documentary"]] = Field(
        default=["tv", "movie", "anime", "documentary"], min_length=1, max_length=4
    )
    external: bool = False
    tag: str = Field(default="auto-subtitle", max_length=80, pattern="^[^,]*$")
    category: str = Field(default="", max_length=80)
    hardsub: bool = True
    retry: bool = True
    days: int = Field(default=7, ge=1, le=30)


class Command(Body):
    records: list[str] = Field(min_length=1, max_length=100)
    action: Literal["local", "search", "apply", "ignore", "supplement"]
    keyword: str = Field(default="", max_length=80)
    site: Literal["", "assrt", "subdl"] = ""
    choice: str = ""


class Cache:
    def __init__(self, store):
        self.store = store

    def rows(self, sql, args):
        with self.store.transaction() as db:
            return db.execute(sql, args).fetchall()

    def write(self, sql, args):
        with self.store.transaction(True) as db:
            db.execute(sql, args)


def settings(p):
    return Policy(**json.loads(p["policy"])).model_dump()


MANAGED = """SELECT r.id,r.title,r.season,r.episode,r.created,r.release,r.operation,o.hash,o.client,o.proof,
 o.phase,o.state AS delivery,o.transfer,o.completed,case when json_array_length(o.proof,'$.layout')>0 then a.progress else o.progress end AS progress,
 t.state,t.summary,t.checked,t.filename,t.checksum,t.stamp FROM records r JOIN operations o ON o.id=r.operation
 LEFT JOIN parts a ON a.operation=o.id AND a.episode=r.episode LEFT JOIN subtitle_tasks t ON t.record=r.id AND t.owner=r.owner
 WHERE r.owner=? AND r.cleaned IS NULL"""


READ = MANAGED + " AND r.hidden_at IS NULL"

VISIBLE = (
    "SELECT * FROM ("
    + READ
    + """ UNION ALL SELECT r.id,r.title,r.season,r.episode,r.created,r.release,r.id,NULL,NULL,r.proof,
 'active','accepted',NULL,r.created,1,t.state,t.summary,t.checked,t.filename,t.checksum,t.stamp FROM external_videos r
 JOIN users u ON u.id=r.owner AND u.status='active' AND u.role='admin'
 LEFT JOIN subtitle_tasks t ON t.record=r.id AND t.owner=r.owner WHERE r.owner=? ) r WHERE 1=1"""
)


def record(db, uid, rid, *, pipeline=False):
    # A shared import may still depend on a dismissed user's physical record.
    if pipeline:
        row = db.execute(MANAGED + " AND r.id=?", (uid, rid)).fetchone()
    else:
        row = db.execute(VISIBLE + " AND r.id=?", (uid, uid, rid)).fetchone()
    if not row:
        raise Problem("记录不存在或已清理")
    if not pipeline and row["phase"] == "legacy":
        history = legacy_subtitles.evidence(db, uid, row)
        if not history:
            raise Problem("历史下载归属或分集证据不足")
        return dict(row, owner=uid, history=history)
    if (
        row["delivery"] != "accepted"
        or row["phase"] != "active"
        or row["progress"] != 1
    ):
        raise Problem("尚未确认该视频已完成，请先同步下载状态")
    return dict(row, owner=uid)


@router.get("")
def listing(
    req: Request, store: Store, number: int = Query(1, ge=1), recordId: str = ""
):
    with store.transaction() as db:
        uid = actor(db, req)["id"]
        data = page(
            db,
            VISIBLE + (" AND r.id=?" if recordId else ""),
            (uid, uid, recordId) if recordId else (uid, uid),
            "r.created DESC,r.id DESC",
            number,
            10,
        )
        for i, r in enumerate(data["items"]):
            item = {
                k: r[k]
                for k in (
                    "id",
                    "title",
                    "season",
                    "episode",
                    "state",
                    "summary",
                )
            }
            item["external"] = r["id"].startswith("ext-")
            item["ready"] = (
                r["delivery"] == "accepted"
                and r["phase"] == "active"
                and r["progress"] == 1
            )
            if r["phase"] == "legacy":
                history = legacy_subtitles.evidence(db, uid, r)
                item["ready"] = bool(history)
                item["checkOnly"] = bool(history and history[2] == "observed")
                if not history:
                    item["blockedReason"] = legacy_subtitles.blocked_reason(
                        db, r["operation"]
                    )
            queued = db.execute(
                "SELECT started,due,attempts FROM media_queue WHERE scope=? AND kind='subtitle' AND object=?",
                (uid, r["id"]),
            ).fetchone()
            item["queue"] = dict(queued) if queued else None
            item["choiceCount"] = db.execute(
                "SELECT COUNT(*) FROM subtitle_choices WHERE record=? AND owner=? AND expires>?",
                (r["id"], uid, now()),
            ).fetchone()[0]
            data["items"][i] = item
        return data


@router.get("/{rid}/choices")
def choices(rid: str, req: Request, store: Store):
    with store.transaction() as db:
        uid = actor(db, req)["id"]
        if not db.execute(VISIBLE + " AND r.id=?", (uid, uid, rid)).fetchone():
            fail(404, "NOT_FOUND", "记录不存在或已清理")
        return [
            dict(id=x["id"], **json.loads(x["meta"]))
            for x in db.execute(
                "SELECT id,meta FROM subtitle_choices WHERE record=? AND owner=? AND expires>? ORDER BY rowid",
                (rid, uid, now()),
            )
        ]


@router.post("/test/{source}")
def test_source(source: Literal["assrt", "subdl"], req: Request, store: Store):
    hub = req.app.state.hub
    with store.transaction(True) as db:
        uid = actor(db, req)["id"]
        rid = start_run(db, uid, "subtitle", source, "测试 " + providers.SITES[source])
    try:
        if not hub.media.get(source):
            raise Problem("字幕源未配置密钥")
        msg = hub.providers.test(source, hub.media[source])
    except Exception as e:
        msg = str(e) if isinstance(e, Problem) else "服务返回异常，请检查额度"
        with store.transaction(True) as db:
            finish(db, rid, "failed", msg)
        fail(422, "SOURCE", msg)
    with store.transaction(True) as db:
        finish(db, rid, "success", msg)
    return {"summary": msg}


@router.post("")
def queue(b: Command, req: Request, store: Store):
    if b.action in ("apply", "search") and len(b.records) != 1:
        fail(422, "COUNT", "请逐个操作")
    if b.keyword and not re.fullmatch(r"[\w .·()（）-]+", b.keyword):
        fail(422, "KEYWORD", "关键词仅填写片名或季集")
    with store.transaction(True) as db:
        uid = actor(db, req)["id"]
        p = plan(db, uid, "subtitle")
        n = 0
        for rid in dict.fromkeys(b.records):
            try:
                r = record(db, uid, rid)
            except Problem as e:
                if len(b.records) == 1:
                    fail(409, "RECORD", str(e))
                continue
            if (
                r.get("history")
                and r["history"][2] == "observed"
                and b.action in ("apply", "search")
            ):
                fail(409, "RECORD", "历史任务仅允许本地检查")
            if b.action == "apply" and not choice(db, uid, rid, b.choice):
                fail(409, "STALE", "候选已失效，请重新查询")
            db.execute(
                "DELETE FROM media_queue WHERE kind='subtitle' AND scope=? AND object=? AND attempts>0 AND started IS NULL",
                (uid, rid),
            )
            enqueue(
                db,
                p,
                rid,
                b.action,
                dict(
                    title=r["title"],
                    operation=r["operation"],
                    site=b.site,
                    choice=b.choice,
                    keyword=b.keyword,
                ),
                True,
            )
            n += 1
        return dict(queued=n)


def choice(db, uid, rid, key):
    return db.execute(
        "SELECT * FROM subtitle_choices WHERE record=? AND owner=? AND id=? AND expires>?",
        (rid, uid, key, now()),
    ).fetchone()


def discover(db, p, cfg, hub):
    if cfg.get("external"):
        enqueue(db, p, "external", "scan", {"title": "外部视频检查"})
    remaining = 100
    for r in db.execute(
        READ
        + """ AND r.created>=? AND t.state IS NULL AND ((o.phase='active' AND o.state='accepted') OR o.phase='legacy')
 AND (case when json_array_length(o.proof,'$.layout')>0 then a.progress else o.progress end)=1
 AND coalesce(json_extract(o.proof,'$.media_type'),'tv') IN (SELECT value FROM json_each(?))
 AND NOT EXISTS(SELECT 1 FROM media_plans m WHERE m.kind='pipeline' AND m.enabled=1
  AND o.client=? AND NOT EXISTS(SELECT 1 FROM import_baseline b WHERE b.operation=r.operation AND b.episode=r.episode))
 AND NOT EXISTS(SELECT 1 FROM media_queue q WHERE q.kind='subtitle' AND q.object=r.id) ORDER BY r.created""",
        (p["scope"], p["since"], encode(cfg["types"]), hub.client),
    ):
        if r["phase"] == "legacy" and not legacy_subtitles.evidence(db, p["scope"], r):
            continue
        if json.loads(r["proof"]).get("media_type", "tv") in cfg["types"]:
            enqueue(
                db,
                p,
                r["id"],
                "supplement",
                dict(title=r["title"], operation=r["operation"]),
            )
            remaining -= 1
            if not remaining:
                break


def locate(hub, r):
    if r["phase"] == "legacy":
        return legacy_subtitles.resolve(hub, r)
    proof = json.loads(r["proof"])
    if proof.get("external"):
        return external_subtitles.locate(hub, r, proof)
    if proof.get("layout"):
        row = packs.owned(hub, r, proof)
        files = hub.qb.files(r["hash"])
        progress = packs.mapped(proof, files)[0].get(r["episode"])
        f = next((f for f in proof["layout"] if f["episode"] == r["episode"]), None)
        if not f:
            raise Problem("未选择这一集")
        name, size = f["dest"], f["size"]
    else:
        result = hub.transfer_info(r)
        if not result:
            raise Problem("无法确认视频归属")
        row, progress = result
        name, size = proof["file"], proof["size"]
        files = [{"name": name}]
    if progress != 1 or row.get("state") not in (
        "uploading",
        "stalledUP",
        "forcedUP",
        "pausedUP",
        "stoppedUP",
        "queuedUP",
        "downloading",
        "stalledDL",
        "forcedDL",
    ):
        raise Problem("下载状态不稳定，请稍后核对")
    if (
        PurePosixPath(name).suffix.lower() not in media.VIDEO
        or PurePosixPath(name).is_absolute()
    ):
        raise Problem("仅处理已选正片")
    return (
        str(PurePosixPath(proof["path"]) / name),
        size,
        {PurePosixPath(f["name"]).name.casefold() for f in files},
    )


def stamp(src, r):
    st = os.fstat(src)
    if st.st_nlink != 1:
        raise Problem("视频存在其他硬链接，已暂停")
    return digest(
        encode(
            [
                r["operation"],
                r["hash"],
                storage.identity(),
                st.st_dev,
                st.st_ino,
                st.st_size,
                st.st_mtime_ns,
            ]
        )
    )


AUTO_SCORE = 85


def english_audio(audio, linked):
    language = audio or (linked or {}).get("originalLanguage") or ""
    return bool(re.fullmatch(r"en(?:g)?(?:[-_].+)?", language, re.I))


def candidates(hub, cfg, cmd, v, duration, refs):
    v = dict(v, keyword=cmd.get("keyword", ""))
    options, seen, errors = [], set(), []
    force = cmd.get("manual", False)
    # A subtitle track or an English release title does not identify the audio.
    bilingual = v.get("english_audio") and cfg["languages"][0] == "简英"

    def enough():
        return not force and any(
            x["score"] >= AUTO_SCORE and (not bilingual or x["lang"] == "简英")
            for x in options
        )

    active = False
    for site in cfg["sources"]:
        key = hub.media.get(site)
        if not key or cmd.get("site") and site != cmd["site"]:
            continue
        active = True
        attempted = 0
        try:
            for item in hub.providers.search(site, key, v, v["keyword"], force):
                ident = (site, item["id"])
                if ident in seen or not any(
                    match.eligible(v, item, n) for n in item["names"] or [""]
                ):
                    continue
                seen.add(ident)
                attempted += 1
                try:
                    options.extend(
                        match.matches(
                            v,
                            item,
                            hub.providers.download(item, key),
                            duration,
                            refs,
                            cfg,
                        )
                    )
                except Problem as e:
                    if e.code in ("auth", "quota"):
                        raise
                    errors.append(e)
                if attempted >= 3 or enough():
                    break
        except Problem as e:
            errors.append(e)
        if enough():
            break
    if not options and errors:
        raise errors[0]
    if not active:
        raise Problem("所选字幕源未启用或未配置密钥", "auth")
    options.sort(
        key=lambda x: (
            cfg["languages"].index(x["lang"])
            if bilingual and x["score"] >= AUTO_SCORE
            else len(cfg["languages"]),
            -x["score"],
            cfg["languages"].index(x["lang"]),
            cfg["formats"].index(x["format"]),
        )
    )
    unique = {}
    for x in options:
        unique.setdefault(storage.digest(x["data"]), x)
    return list(unique.values())[:8]


def save(store, hub, p, q, r, x, expected):
    if r.get("history") and r["history"][2] != "matched":
        return "review", "历史任务仅允许检查，未写入字幕"
    if hub.media.get("allow_subtitles") is not True:
        raise Problem("未授权写入字幕")
    if not hub.media.get(x["site"]) or x["site"] not in settings(p)["sources"]:
        raise Problem("字幕来源已变化")
    with hub.jobs:
        path, size, reserved = locate(hub, r)
        target = (
            PurePosixPath(path)
            .with_suffix(
                (".zh-CN." if x["lang"].startswith("简") else ".zh-TW.") + x["format"]
            )
            .name
        )
        if target.casefold() in reserved:
            raise Problem("目标属于种子文件")
        with (
            storage.video(path, size) as (src, fd, name),
            store.transaction(True) as db,
        ):
            current(db, p)
            fresh = record(db, p["scope"], r["id"])
            if fresh["operation"] != r["operation"] or stamp(src, fresh) != expected:
                raise Problem("视频或映射已变化，请重新搜索")
            if db.execute(
                "SELECT 1 FROM records WHERE operation=? AND owner!=? AND cleaned IS NULL",
                (r["operation"], p["scope"]),
            ).fetchone():
                raise Problem("共享下载仅允许检查，不写入字幕")
            old = fresh["filename"]
            if old and (
                q["action"] != "apply" or fresh["stamp"] != expected or old != target
            ):
                raise Problem("保留已有托管字幕，仅允许确认替换同一文件")
            if not old and storage.existing(fd, name):
                raise Problem("已有外挂中文，未覆盖")
            storage.publish(fd, target, x["data"], fresh["checksum"] if old else None)
            msg = f"{providers.SITES[x['site']]} · {x['lang']} · {x['score']} 分 · {target}"
            db.execute(
                "INSERT OR REPLACE INTO subtitle_tasks VALUES(?,?,?,?,?,?,?,?)",
                (
                    p["scope"],
                    r["id"],
                    "saved",
                    msg,
                    now(),
                    expected,
                    target,
                    storage.digest(x["data"]),
                ),
            )
            db.execute("DELETE FROM subtitle_choices WHERE record=?", (r["id"],))
            return "saved", msg


def execute(store, hub, p, q, d):
    uid, rid = p["scope"], q["object"]
    cfg = settings(p)
    with store.transaction() as db:
        r = record(db, uid, rid)
        if r["operation"] != d["operation"]:
            raise Problem("记录已换源，需重新核对")
        if q["action"] == "ignore":
            return "ignored", "已标为无需字幕"
        if q["action"] == "apply":
            item = choice(db, uid, rid, d["choice"])
            if not item:
                raise Problem("候选已失效")
        link = db.execute(
            "SELECT current FROM metadata_links WHERE owner=? AND object=?", (uid, rid)
        ).fetchone()
    if q["action"] == "apply":
        return save(
            store,
            hub,
            p,
            q,
            r,
            dict(json.loads(item["meta"]), data=item["body"]),
            item["stamp"],
        )
    path, size, _ = locate(hub, r)
    force = q["action"] == "search"
    with storage.video(path, size) as (src, fd, name):
        expected = stamp(src, r)
        if not force and storage.existing(fd, name):
            return "exists", "已有外挂中文"
        duration, tracks, note, audio = media.inspect(src)
        if not force:
            if not note and cfg["hardsub"]:
                cache = Cache(store)
                k = "ocr:" + expected
                if q["action"] == "local" or not cache.rows(
                    "SELECT 1 FROM subtitle_search_cache WHERE key=? AND expires>?",
                    (k, now()),
                ):
                    note = hardsubs.detect(src, duration)
                    if not note:
                        cache.write(
                            "INSERT OR REPLACE INTO subtitle_search_cache VALUES(?,?,?)",
                            (k, now() + 30 * 86400, "[]"),
                        )
            if note:
                return ("review" if "待确认" in note else "exists"), note
            if re.search(
                r"硬字幕|内嵌中[字文]|中英双字|hardsub|(?<![a-z])(?:chs|cht)(?![a-z])",
                name + " " + r["release"],
                re.I,
            ):
                return "review", "片名可能含硬字幕，请人工确认"
            if r.get("history") and r["history"][2] == "observed":
                return "review", "历史任务仅允许检查，未检出中文字幕"
            if q["action"] == "local":
                return "missing", "本地未检出中文字幕，未请求字幕站"
        refs = media.reference(src, duration, tracks)
        m = json.loads(link[0] or "null") if link else None
        v = match.metadata(
            name,
            dict(
                title=r["title"],
                release_name=r["release"],
                season=r["season"],
                label=r["episode"],
                year=json.loads(r["proof"]).get("year"),
                media={
                    "original_title": m["original"],
                    "tmdb_id": m["id"],
                    "year": m["date"][:4],
                }
                if m
                else {},
            ),
        )
        v["english_audio"] = english_audio(audio, m)
        if v["episode"] and (v["season"], v["episode"]) != (r["season"], r["episode"]):
            raise Problem("文件季集与下载记录不符")
        if any(
            re.search(r"(?i)passkey|cookie|https?://|magnet:|token=", str(t))
            for t in [v["title"], v["english"]]
        ):
            raise Problem("片名可能含敏感信息")
    choices = candidates(hub, cfg, d, v, duration, refs)
    with store.transaction(True) as db:
        current(db, p)
        db.execute("DELETE FROM subtitle_choices WHERE record=?", (rid,))
        for x in choices:
            db.execute(
                "INSERT INTO subtitle_choices VALUES(?,?,?,?,?,?,?)",
                (
                    token(),
                    uid,
                    rid,
                    expected,
                    encode({k: v for k, v in x.items() if k != "data"}),
                    x["data"],
                    now() + 86400,
                ),
            )
    if not choices:
        return "missing", "暂无符合季集、版本和语种要求的字幕"
    if force or choices[0]["score"] < AUTO_SCORE:
        return "review", "请核对候选字幕后手动选择"
    return save(store, hub, p, q, r, choices[0], expected)
