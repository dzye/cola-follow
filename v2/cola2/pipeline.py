"""One durable, single-writer state machine per physical download and selected episode."""

import json
import logging
import os
from pathlib import Path
from threading import RLock

from fastapi import APIRouter, Query, Request
from pydantic import Field

from . import connections, import_files, import_media, metadata, scraping, subtitles
from .common import Body, Store, fail, now, page
from .identity import actor, audit, revision
from .import_media import Review
from .legacy.clients import Problem
from .legacy.scraper import auth
from .legacy.subtitles import storage
from .media_core import current, encode, finish, plan, start_run

router = APIRouter(prefix="/admin/pipeline")
LABELS = dict(
    settle="等待稳定",
    match="自动选片",
    subtitle="字幕补全",
    publish="写入媒体库",
    verify="核对飞牛收录",
    done="入库完成",
)
TITLE = "下载后自动入库"
STABLE = 60

# Progress for a pack is per selected file, not the entire torrent.
READY = """SELECT DISTINCT o.id,r.episode FROM records r JOIN operations o ON r.operation=o.id
 JOIN users u ON r.owner=u.id
 LEFT JOIN parts a ON a.operation=o.id AND a.episode=r.episode
 WHERE o.client=? AND o.phase='active' AND o.state='accepted' AND r.cleaned IS NULL
 AND (case when json_array_length(o.proof,'$.layout')>0 then a.progress else o.progress end)=1"""


class Settings(Body):
    enabled: bool
    takeover: bool = False


def describe(hub):
    try:
        return import_files.destination(hub)[2], ""
    except Problem as e:
        return "", str(e)
    except Exception:
        return "", "请核对专用挂载、目录与权限"


@router.get("")
def get(req: Request, store: Store, number: int = Query(1, ge=1)):
    hub = req.app.state.hub
    with store.transaction() as db:
        actor(db, req, True)
        p = plan(db, "", "pipeline")
        result = page(
            db,
            """SELECT id,stage,revision,updated,due,attempts,summary,caption FROM import_jobs""",
            (),
            "stage='done',due IS NOT NULL,updated DESC,id",
            number,
            20,
        )
        settings = preferences(db, hub)
        logged = bool(db.execute("SELECT 1 FROM fnos").fetchone())
    _, warning = describe(hub)
    for r in result["items"]:
        r["label"] = LABELS[r["stage"]]
    return dict(
        result,
        settings=settings,
        revision=p["revision"],
        enabled=bool(p["enabled"]),
        warning=warning or ("" if logged else "请先登录飞牛影视"),
        folder=hub.media.get("import_folder", ""),
    )


@router.put("")
def configure(b: Settings, req: Request, store: Store):
    with CONFIG_LOCK:
        return configure_locked(b, req, store)


def configure_locked(b, req, store):
    hub = req.app.state.hub
    with store.transaction() as db:
        actor(db, req, True)
        revision(req, plan(db, "", "pipeline"))
    mark = lib = ""
    if b.enabled:
        if not b.takeover:
            fail(422, "CONFIRM", "请确认已隔离旧版任务并授权独立库写入")
        try:
            _, remote, mark = import_files.destination(hub)
            _, _, lib = import_files.library(store, hub, remote)
        except Problem as exc:
            fail(422, "IMPORT", str(exc))
        except Exception:
            fail(422, "IMPORT", "请检查专用挂载和飞牛影视授权")
    with store.transaction(True) as db:
        actor(db, req, True)
        old = plan(db, "", "pipeline")
        revision(req, old)
        if b.enabled:
            if not db.execute("SELECT 1 FROM fnos").fetchone():
                fail(409, "LOGIN", "请先登录飞牛影视")
            if not old["enabled"]:
                db.execute(
                    "INSERT OR IGNORE INTO import_baseline " + READY, (hub.client,)
                )
        db.execute(
            """INSERT OR REPLACE INTO media_plans(scope,kind,title,revision,policy,enabled,minutes,since,due,binding,summary)
         VALUES('','pipeline',?,?,?,?,1,?,?,?,?)""",
            (
                TITLE,
                old["revision"] + 1,
                encode(dict(library=lib)),
                b.enabled,
                now(),
                now() if b.enabled else None,
                mark,
                "等待新下载" if b.enabled else "已暂停",
            ),
        )
    return dict(ok=True)


@router.post("/{key}/retry")
def retry(key: str, req: Request, store: Store):
    with store.transaction(True) as db:
        actor(db, req, True)
        p = plan(db, "", "pipeline")
        j = db.execute("SELECT * FROM import_jobs WHERE id=?", (key,)).fetchone()
        if not j:
            fail(404, "NOT_FOUND", "任务不存在")
        revision(req, j)
        if (
            not p["enabled"]
            or j["binding"] != p["binding"] + json.loads(p["policy"])["library"]
        ):
            fail(409, "CHANGED", "请先恢复原入库配置")
        if j["due"] is not None or j["stage"] == "done":
            fail(409, "STATE", "只能重试待处理的任务")
        db.execute(
            "UPDATE import_jobs SET due=?,updated=?,attempts=0,revision=revision+1,summary='已安排重试' WHERE id=?",
            (now(), now(), key),
        )
    return dict(ok=True)


def discover(db, p, hub):
    db.execute(
        """INSERT OR IGNORE INTO import_jobs(id,operation,episode,binding,stage,due,updated,summary)
    SELECT lower(hex(randomblob(16))),id,episode,?,'settle',?,?,'等待视频稳定' FROM ("""
        + READY
        + """
    AND u.status='active' AND NOT EXISTS(SELECT 1 FROM import_baseline b WHERE b.operation=o.id AND b.episode=r.episode)
    AND NOT EXISTS(SELECT 1 FROM import_jobs j WHERE j.operation=o.id AND j.episode=r.episode))""",
        (
            p["binding"] + json.loads(p["policy"])["library"],
            now() + STABLE,
            now(),
            hub.client,
        ),
    )
    db.execute(
        "UPDATE media_plans SET checked=?,due=? WHERE kind='pipeline'",
        (now(), now() + 60),
    )


def record(db, job):
    row = db.execute(
        """SELECT r.id,r.owner,r.work FROM records r JOIN users u ON u.id=r.owner
    WHERE r.operation=? AND r.episode=? AND r.cleaned IS NULL AND u.status='active' ORDER BY r.rowid LIMIT 1""",
        (job["operation"], job["episode"]),
    ).fetchone()
    if not row:
        raise Review("原下载已清理、换源或账号已停用")
    return subtitles.record(db, row["owner"], row["id"], pipeline=True), row["work"]


def advance(store, hub, p, job, stop):
    dest, remote, mark = import_files.destination(hub)
    expected = json.loads(p["policy"])["library"]
    stage = job["stage"]

    def guard():
        if (
            stop.is_set()
            or mark != p["binding"]
            or import_files.destination(hub)[2] != mark
            or job["binding"] != mark + expected
        ):
            raise Review("计划或挂载已变化")
        with store.transaction() as db:
            current(db, p)
            if stage != "verify":
                record(db, job)

    guard()
    if stage != "verify":
        with store.transaction() as db:
            r, work = record(db, job)
        path, size, _ = subtitles.locate(hub, r)
        with storage.video(path, size) as (src, _, _):
            stamp = subtitles.stamp(src, r)
            if now() - os.fstat(src).st_mtime < STABLE:
                raise Problem("视频仍在变化，等待稳定")
            if job["stamp"] and stamp != job["stamp"]:
                raise Review("源文件已变化，停止处理")
    if stage == "settle":
        return "match", "视频已稳定", dict(stamp=stamp)
    if stage == "match":
        x = import_media.resolve(hub, r, work)
        return "subtitle", "TMDB 匹配成功", dict(metadata=encode(x))
    if stage == "subtitle":
        sub, caption = import_media.caption(hub, r, stamp, json.loads(job["metadata"]))
        return (
            "publish",
            caption,
            dict(subtitle=sub.get("data"), format=sub.get("format"), caption=caption),
        )
    client, guid, identity = import_files.library(store, hub, remote)
    if identity != expected:
        raise Review("飞牛账号或媒体库已变化")
    if stage == "publish":

        def remember(manifest):
            with store.transaction(True) as db:
                current(db, p)
                record(db, job)
                db.execute(
                    "UPDATE import_jobs SET manifest=? WHERE id=?",
                    (manifest, job["id"]),
                )

        import_files.publish(hub, job, r, dest, guard, remember)
        return "verify", "文件已发布，等待飞牛收录", dict(subtitle=None)
    receipt = import_files.receipt(client, guid, dest, remote, job, guard, stop)
    guard()
    return "done", "飞牛已按完整路径收录，文件校验通过", dict(receipt=receipt)


def tick(store, hub, stop):
    with store.transaction() as db:
        p = plan(db, "", "pipeline")
        if not p["enabled"] or (
            p["due"] > now()
            and not db.execute(
                "SELECT 1 FROM import_jobs WHERE due<=? LIMIT 1", (now(),)
            ).fetchone()
        ):
            return
    mark, warning = describe(hub)
    with store.transaction(True) as db:
        current(db, p)
        if mark != p["binding"]:
            msg = warning or "挂载或下载器已变化，请重新确认"
            db.execute(
                "UPDATE media_plans SET enabled=0,revision=revision+1,due=NULL,summary=? WHERE kind='pipeline'",
                (msg,),
            )
            finish(
                db,
                start_run(db, "", "pipeline", "config", TITLE, "scheduled"),
                "failed",
                msg,
            )
            return
        if p["due"] <= now():
            discover(db, p, hub)
        job = db.execute(
            "SELECT * FROM import_jobs WHERE due<=? ORDER BY due,rowid LIMIT 1",
            (now(),),
        ).fetchone()
        if not job:
            return
        rid = start_run(
            db,
            "",
            "pipeline",
            job["id"],
            TITLE + " · " + LABELS[job["stage"]],
            "scheduled",
        )
    suspend = False
    try:
        stage, msg, fields = advance(store, hub, p, job, stop)
        due = None if stage == "done" else now()
        attempts = 0
        status = "success"
    except Exception as exc:
        suspend = isinstance(exc, auth.SignInRequired)
        stage = job["stage"]
        attempts = job["attempts"] + 1
        fields = {}
        delay = (60, 180, 600, 1800, 3600, 10800)
        due = (
            None
            if isinstance(exc, (Review, auth.SignInRequired)) or attempts > len(delay)
            else now() + delay[attempts - 1]
        )
        status = "failed" if due is None else "skipped"
        msg = (
            str(exc)
            if isinstance(exc, Problem)
            else "服务或文件暂不可用，请检查连接与权限"
        )
        logging.getLogger(__name__).info("Import %s: %s", stage, type(exc).__name__)
    with store.transaction(True) as db:
        if stop.is_set() or plan(db, "", "pipeline")["revision"] != p["revision"]:
            finish(db, rid, "skipped", "计划已暂停或变化，保留进度")
            return
        finish(db, rid, status, msg)
        if suspend:
            db.execute(
                "UPDATE media_plans SET enabled=0,revision=revision+1,due=NULL WHERE kind='pipeline'"
            )
        fields.update(
            stage=stage, due=due, summary=msg, attempts=attempts, updated=now()
        )
        db.execute(
            "UPDATE import_jobs SET revision=revision+1,"
            + ",".join(f"{k}=?" for k in fields)
            + " WHERE id=?",
            (*fields.values(), job["id"]),
        )
        db.execute(
            "UPDATE media_plans SET summary=?,checked=? WHERE kind='pipeline'",
            (msg, now()),
        )
        if stage == "done":
            db.execute(
                """UPDATE media_plans SET due=? WHERE kind='notify' AND enabled AND scope IN
             (SELECT owner FROM records WHERE operation=? AND episode=? AND cleaned IS NULL)
             AND EXISTS(SELECT 1 FROM json_each(policy,'$.events') WHERE value='imported')""",
                (now(), job["operation"], job["episode"]),
            )


CONFIG_LOCK = RLock()
SERVICES = ("tmdb", "assrt", "subdl")
GRANTS = ("allow_write", "allow_scrape", "allow_subtitles")


class ImportSettings(Body):
    import_folder: str = Field(min_length=1, max_length=256)
    tmdb: str = Field(default="", max_length=2048)
    assrt: str = Field(default="", max_length=512)
    subdl: str = Field(default="", max_length=512)
    allow_write: bool
    allow_scrape: bool
    allow_subtitles: bool


def preferences(db, hub):
    return dict(
        revision=connections.item(db, "media")["revision"],
        host=hub.media.get("host", ""),
        **{k: bool(hub.media.get(k)) for k in SERVICES + GRANTS},
    )


@router.put("/settings")
def save_settings(b: ImportSettings, req: Request, store: Store):
    hub = req.app.state.hub
    with CONFIG_LOCK:
        with store.transaction(True) as db:
            uid = actor(db, req, True)["id"]
            old = connections.item(db, "media")
            revision(req, old)
            if plan(db, "", "pipeline")["enabled"]:
                fail(409, "ACTIVE", "请先暂停自动入库再修改配置")
            try:
                root = Path(scraping.location(hub)[0])
                target = scraping.work.directory(root, b.import_folder)
                src = Path(storage.mapping()[0])
                if (
                    target.is_relative_to(src)
                    or src.is_relative_to(target)
                    or target.samefile(src)
                ):
                    raise Problem("请选择与下载目录分离的目录")
                if not os.access(target, os.W_OK | os.X_OK):
                    raise Problem("该目录不可写，请选择可写的媒体库目录")
            except Problem as e:
                fail(422, "MOUNT", str(e))
            except (ValueError, OSError):
                fail(422, "MOUNT", "请检查目录是否存在、挂载和访问权限")
            value = connections.saved(db, store).get("media", {})
            for k, v in b.model_dump().items():
                if k in SERVICES:
                    if not v.strip():
                        continue
                    v = v.strip()
                    if not v.isascii() or not v.isprintable() or " " in v:
                        fail(422, "KEY", f"请检查 {k} 密钥，不能含空格或特殊控制字符")
                value[k] = v
            secret = connections.cipher(store, True).encrypt(
                json.dumps(dict(name="media", value=value)).encode()
            )
            rev = old["revision"] + 1
            db.execute(
                "INSERT OR REPLACE INTO connector_overrides(name,revision,secret) VALUES('media',?,?)",
                (rev, secret),
            )
            audit(db, req, uid, uid, "import_settings")
        hub.media = {**hub.media, **value}
        hub.applied["media"] = rev
    return dict(revision=rev)


@router.post("/check")
def check_settings(req: Request, store: Store):
    hub = req.app.state.hub
    with store.transaction() as db:
        actor(db, req, True)
        revision(req, connections.item(db, "media"))
    cfg = hub.media
    results = {}

    def check(label, action):
        try:
            action()
            results[label] = "通过"
        except Problem as e:
            results[label] = str(e)
        except Exception:
            results[label] = "检测失败，请检查连接与权限"

    check("入库条件", lambda: import_files.destination(hub))
    if cfg.get("import_folder"):
        check(
            "飞牛独立媒体库",
            lambda: import_files.library(
                store, hub, Path(scraping.location(hub)[1]) / cfg["import_folder"]
            ),
        )
    for key, label in zip(SERVICES, ("TMDB", "ASSRT", "SubDL")):
        if not cfg.get(key):
            results[label] = "未配置"
        elif key == "tmdb":
            check(
                label,
                lambda: metadata.fetch(
                    "https://api.themoviedb.org/3/configuration", cfg["tmdb"]
                ),
            )
        else:
            check(label, lambda: hub.providers.test(key, cfg[key]))
    return dict(results=results)
