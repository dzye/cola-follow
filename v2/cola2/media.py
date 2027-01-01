"""One durable queue per business, no network calls in SQLite transactions."""

import json
import logging
import os
import shutil
import threading
from typing import Literal

from fastapi import APIRouter, Request
from pydantic import Field

from . import external_subtitles, metadata, notifications, pipeline, scraping, subtitles
from .common import Body, Store, fail, now
from .identity import actor, revision
from .legacy.clients import Problem
from .legacy.scraper.engine.scripts.media_ext import is_real_video
from .legacy.subtitles import hardsubs, providers
from .media_core import (
    ADMIN_EVENTS,
    EVENTS,
    SYSTEM,
    TITLES,
    binding,
    current,
    encode,
    enqueue,
    finish,
    history,
    plan,
    start_run,
)

router = APIRouter()
for module in (metadata, scraping, subtitles, pipeline):
    router.include_router(module.router)


class MovieTarget(Body):
    id: int = Field(ge=1, le=999999999999)
    torrent: str = Field(pattern=r"^[a-f0-9]{40}(?:[a-f0-9]{24})?$")
    filename: str = Field(min_length=1, max_length=255)


class Scan(Body):
    enabled: bool = False
    minutes: int = Field(default=30, ge=1, le=10080)
    folder: str = Field(default="", max_length=256)
    images: bool = True
    translate: bool = False
    sync: bool = False
    takeover: bool = False
    settle: int = Field(default=10, ge=1, le=1440)
    movie: MovieTarget | None = None


Kind = Literal["metadata", "subtitle", "scrape", "notify", "system_notify"]


def scope_for(db, req, kind):
    u = actor(db, req, kind in SYSTEM)
    return "" if kind in SYSTEM else u["id"]


def options(cfg):
    movie = cfg.get("movie")
    return scraping.Options(
        **{k: cfg[k] for k in ("folder", "images", "translate", "sync", "settle")},
        kind="tmdb" if movie else "jav",
        id=movie["id"] if movie else None,
        recursive=not movie,
    ).model_dump()


def model(kind):
    return {
        "metadata": metadata.Policy,
        "subtitle": subtitles.Policy,
        "scrape": Scan,
    }.get(kind, notifications.Policy)


def readiness(hub, scope, kind):
    try:
        if kind == "metadata" and not hub.media.get("tmdb"):
            return "尚未配置 TMDB 读取令牌"
        if kind.endswith("notify"):
            notifications.configured(hub, scope)
        else:
            binding(hub, scope, kind)
    except (Problem, OSError, ValueError) as e:
        return str(e) if isinstance(e, Problem) else "请核对挂载路径与权限"
    return ""


@router.get("/media/{kind}/history/{rid}")
def log_detail(kind: Kind, rid: str, req: Request, store: Store):
    with store.transaction() as db:
        scope = scope_for(db, req, kind)
        row = db.execute(
            """SELECT d.detail FROM maintenance_runs r JOIN media_detail d ON r.id=d.run
            WHERE r.id=? AND r.owner IS ? AND r.kind=? AND r.started>=?""",
            (rid, scope or None, kind, now() - 30 * 86400),
        ).fetchone()
        if not row:
            fail(404, "NOT_FOUND", "日志不存在或已过期")
        return dict(detail=row[0])


def verified_writer(req):
    gate = req.app.state.writer_gate
    if gate is None:
        return False
    try:
        owner = gate.read()
        if (
            owner["writer"] == "v2"
            and owner["generation"] == req.app.state.writer_generation
        ):
            return True
    except (OSError, ValueError, KeyError, TypeError):
        pass
    fail(409, "WRITER_FENCED", "无法核验新版写入锁，请检查新旧版交接状态")


@router.get("/media/{kind}")
def info(kind: Kind, req: Request, store: Store):
    hub = req.app.state.hub
    with store.transaction() as db:
        scope = scope_for(db, req, kind)
        p = plan(db, scope, kind)
        cfg = model(kind)(**json.loads(p["policy"])).model_dump()
        cfg["enabled"] = bool(p["enabled"])
        result = dict(
            policy=cfg,
            revision=p["revision"],
            due=p["due"],
            history=history(db, scope, kind),
            pending=db.execute(
                "SELECT COUNT(*) FROM media_queue WHERE kind=? AND scope=?",
                (kind, scope),
            ).fetchone()[0],
        )
        if kind == "metadata":
            admin = actor(db, req)["role"] == "admin"
            result.update(
                admin=admin,
                cache=len(hub.library.cache) if admin else None,
                calls=hub.library.calls if admin else None,
            )
        elif kind == "scrape":
            result.update(
                writer_verified=verified_writer(req),
                fnos=bool(db.execute("SELECT 1 FROM fnos").fetchone()),
                endpoint=scraping.media.BASE,
                host=hub.media.get("host", ""),
                write=hub.media.get("allow_write") is True,
            )
        elif kind == "subtitle":
            result.update(
                sources=[s for s in providers.SITES if hub.media.get(s)],
                external=bool(
                    external_subtitles.account(hub, scope)
                    and actor(db, req)["role"] == "admin"
                ),
                ocr=hub.ocr,
                write=hub.media.get("allow_subtitles") is True,
            )
        else:
            result["events"] = EVENTS if scope else ADMIN_EVENTS
    result["warning"] = readiness(hub, scope, kind)
    return result


@router.get("/admin/scrape/folders")
def folders(req: Request, store: Store, folder: str = ""):
    with store.transaction() as db:
        actor(db, req, True)
    try:
        root = scraping.Path(scraping.location(req.app.state.hub)[0])
        selected = scraping.work.directory(root, folder)
        return sorted(
            str(f.relative_to(root))
            for f in selected.iterdir()
            if scraping.work.visible(f.name) and not f.is_symlink() and f.is_dir()
        )[:300]
    except (Problem, OSError, ValueError):
        fail(422, "MOUNT", "无法读取所选目录，请检查挂载")


@router.get("/admin/scrape/scan-directory")
def scan_directory(req: Request, store: Store, folder: str = ""):
    with store.transaction() as db:
        actor(db, req, True)
    hub = req.app.state.hub
    try:
        root, host, *_ = scraping.location(hub)
        selected = scraping.work.directory(scraping.Path(root), folder)
        writable = bool(folder and os.access(selected, os.W_OK | os.X_OK))
        return dict(
            path=str(scraping.Path(host) / folder),
            writable=writable,
            children=folders(req, store, folder),
        )
    except Problem as exc:
        fail(422, "MOUNT", str(exc))
    except (OSError, ValueError):
        fail(422, "MOUNT", "目录不存在或无法读取，请返回上一级重新选择")


def configure(req, store, kind, b):
    hub = req.app.state.hub
    cfg = b.model_dump()
    with store.transaction(True) as db:
        scope = scope_for(db, req, kind)
        p = plan(db, scope, kind)
        revision(req, p)
        if (
            kind.endswith("notify")
            and not set(b.events) <= (EVENTS if scope else ADMIN_EVENTS).keys()
        ):
            fail(422, "EVENTS", "请重新选择通知事件")
        mark = ""
        if b.enabled:
            try:
                mark = binding(hub, scope, kind, movie=cfg.get("movie"))
                if kind == "metadata":
                    if not hub.media.get("tmdb") or not hub.media.get("tmdb_ids"):
                        raise Problem("请先配置 TMDB 读取令牌和可信作品 ID 映射")
                elif kind == "scrape":
                    if not verified_writer(req) and not b.takeover:
                        raise Problem("请先确认旧版自动刮削已停用")
                    if not b.folder:
                        raise Problem("请先选择扫描子目录")
                    try:
                        scraping.validate(hub, options(cfg))
                    except (OSError, ValueError):
                        raise Problem(
                            "扫描目录不存在或无法访问，请重新选择媒体卷下的目录"
                        ) from None
                    if b.movie:
                        if not hub.qb or not hub.client:
                            raise Problem("电影计划需要已配置的下载器")
                        if not scraping.work.visible(
                            b.movie.filename
                        ) or not is_real_video(b.movie.filename):
                            raise Problem("请填写一个视频文件名，不含路径")
                        if b.translate:
                            raise Problem("电影计划使用 TMDB 中文资料，请关闭番号补译")
                    if (b.sync or scraping.media.BASE) and not db.execute(
                        "SELECT 1 FROM fnos"
                    ).fetchone():
                        raise Problem("请先授权飞牛影视")
                elif kind == "subtitle":
                    if b.external:
                        actor(db, req, True)
                        external_subtitles.check(hub, scope, cfg)
                    if not shutil.which("ffprobe") or not os.access(
                        subtitles.storage.mapping()[0], os.W_OK | os.R_OK | os.X_OK
                    ):
                        raise Problem("请检查 ffprobe 和字幕专用挂载的读写权限")
                    if (
                        not hub.qb
                        or not any(hub.media.get(s) for s in b.sources)
                        or hub.media.get("allow_subtitles") is not True
                    ):
                        raise Problem("自动字幕需要下载器、有效字幕源和写入授权")
                else:
                    notifications.configured(hub, scope)
                    if not b.events:
                        raise Problem("请至少选择一种事件")
            except Problem as e:
                fail(422, "SETTINGS", str(e))
            except (OSError, ValueError):
                fail(422, "SETTINGS", "无法验证媒体路径或权限")
        minutes = cfg.get("minutes", 1)
        db.execute(
            """INSERT OR REPLACE INTO media_plans(scope,kind,title,revision,policy,enabled,minutes,since,due,binding)
        VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (
                scope,
                kind,
                TITLES[kind],
                p["revision"] + 1,
                encode(cfg),
                b.enabled,
                minutes,
                now(),
                now() + 60 * minutes if b.enabled else None,
                mark,
            ),
        )
        db.execute(
            "DELETE FROM media_queue WHERE scope=? AND kind=? AND started IS NULL",
            (scope, kind),
        )
        if kind == "subtitle":
            db.execute("DELETE FROM external_videos WHERE owner=?", (scope,))
            db.execute("DELETE FROM subtitle_choices WHERE owner=?", (scope,))
        if kind == "scrape":
            hub.cancel_scrape.set()
        if kind.endswith("notify") and b.enabled:
            notifications.observe(db, plan(db, scope, kind), cfg, True)
    return {"ok": True}


@router.put("/media/metadata")
def save_metadata(b: metadata.Policy, req: Request, store: Store):
    return configure(req, store, "metadata", b)


@router.put("/media/subtitle")
def save_sub(b: subtitles.Policy, req: Request, store: Store):
    return configure(req, store, "subtitle", b)


@router.put("/media/scrape")
def save_scan(b: Scan, req: Request, store: Store):
    return configure(req, store, "scrape", b)


@router.put("/media/{kind}")
def save_notify(
    kind: Literal["notify", "system_notify"],
    b: notifications.Policy,
    req: Request,
    store: Store,
):
    return configure(req, store, kind, b)


@router.post("/media/{kind}/test")
def test_notify(kind: Literal["notify", "system_notify"], req: Request, store: Store):
    with store.transaction(True) as db:
        scope = scope_for(db, req, kind)
        return {
            "id": enqueue(
                db,
                plan(db, scope, kind),
                "test",
                "test",
                {
                    "binding": binding(req.app.state.hub, scope, kind),
                    "title": "通道测试",
                    "content": "这是一条测试消息，不含个人资料。",
                },
                True,
            )
        }


def schedule(store, hub):
    with store.transaction(True) as db:
        db.execute("DELETE FROM media_previews WHERE expires<=?", (now(),))
        db.execute("DELETE FROM subtitle_choices WHERE expires<=?", (now(),))
        db.execute("DELETE FROM subtitle_search_cache WHERE expires<=?", (now(),))
        db.execute(
            "DELETE FROM media_detail WHERE run IN (SELECT id FROM maintenance_runs WHERE started<?)",
            (now() - 30 * 86400,),
        )
        db.execute(
            "DELETE FROM maintenance_runs WHERE kind IN ('notify','system_notify') AND ended<?",
            (now() - 30 * 86400,),
        )
        for p in db.execute(
            "SELECT * FROM media_plans WHERE enabled AND kind!='pipeline' AND due<=?",
            (now(),),
        ).fetchall():
            cfg = json.loads(p["policy"])
            db.execute(
                "UPDATE media_plans SET due=?,checked=? WHERE kind=? AND scope=?",
                (now() + p["minutes"] * 60, now(), p["kind"], p["scope"]),
            )
            try:
                current(db, p)
                if (
                    binding(hub, p["scope"], p["kind"], movie=cfg.get("movie"))
                    != p["binding"]
                ):
                    raise Problem("连接或挂载已变化，请重新确认设置")
                if p["kind"] == "metadata":
                    metadata.discover(db, p, cfg, hub)
                elif p["kind"] == "scrape":
                    o = options(cfg)
                    enqueue(
                        db,
                        p,
                        "library",
                        o["kind"],
                        dict(options=o, movie=cfg.get("movie")),
                    )
                elif p["kind"] == "subtitle":
                    subtitles.discover(db, p, cfg, hub)
                else:
                    notifications.observe(db, p, cfg)
            except (Problem, ValueError, OSError):
                rid = start_run(
                    db, p["scope"], p["kind"], "config", p["title"], "scheduled"
                )
                finish(db, rid, "failed", "授权或挂载已变化，计划已暂停")
                db.execute(
                    "UPDATE media_plans SET enabled=0,due=NULL,revision=revision+1 WHERE scope=? AND kind=?",
                    (p["scope"], p["kind"]),
                )


LABELS = {
    "check": "目录体检",
    "trial": "临时试刮",
    "jav": "番号刮削",
    "tmdb": "电影刮削",
    "match": "飞牛核对",
    "sync": "飞牛同步",
    "translate": "补译 NFO",
    "local": "本地检查",
    "search": "在线搜索",
    "apply": "保存字幕",
    "supplement": "补字幕",
    "ignore": "无需字幕",
}


def process(store, hub, kind):
    with store.transaction(True) as db:
        row = db.execute(
            "SELECT * FROM media_queue WHERE kind=? AND started IS NULL AND due<=? ORDER BY due,rowid LIMIT 1",
            (kind, now()),
        ).fetchone()
        if not row:
            return False
        q = dict(row)
        uid = q["scope"]
        p = plan(db, uid, kind)
        data = json.loads(q["payload"])
        if q["revision"] != p["revision"] or (not data["manual"] and not p["enabled"]):
            db.execute("DELETE FROM media_queue WHERE id=?", (q["id"],))
            return True
        if kind == "scrape":
            hub.cancel_scrape.clear()
        title = " · ".join(filter(None, [LABELS.get(q["action"]), data.get("title")]))
        rid = q["started"] = start_run(
            db,
            uid,
            kind,
            q["object"],
            title,
            "manual"
            if data["manual"]
            else "scheduled"
            if kind in ("metadata", "scrape") or q["action"] == "scan"
            else "event",
            dict(attempt=q["attempts"] + 1),
        )
        db.execute("UPDATE media_queue SET started=? WHERE id=?", (rid, q["id"]))
    state = "failed"
    outcome = code = ""
    try:
        with store.transaction() as db:
            current(db, p)
        if data.get("binding") and binding(hub, uid, kind) != data["binding"]:
            raise Problem("通道已变化，取消本次测试")
        if (
            not data["manual"]
            and binding(hub, uid, kind, movie=data.get("movie")) != p["binding"]
        ):
            raise Problem("连接或挂载已改变，请重新核对")
        if kind == "metadata":
            state, msg = metadata.execute(store, hub, p, q, data)
        elif kind == "scrape":
            state, msg = scraping.execute(store, hub, p, q, data)
        elif kind == "subtitle" and q["action"] == "scan":
            state, msg = external_subtitles.scan(store, hub, p)
        elif kind == "subtitle":
            outcome, msg = subtitles.execute(store, hub, p, q, data)
            state = {
                "missing": "skipped",
                "review": "partial",
                "ignored": "handled",
                "exists": "skipped",
            }.get(outcome, "success")
        else:
            state, msg = notifications.send(hub, p, data)
    except Problem as exc:
        code, msg = exc.code, str(exc)
    except Exception as exc:
        logging.getLogger(__name__).warning("%s: %s", kind, type(exc).__name__)
        msg = (
            "文件或目录不可用，请核对挂载、权限与下载状态"
            if isinstance(exc, OSError)
            else "执行中断，请核对连接及业务状态"
        )
        state = "unknown"
    with store.transaction(True) as db:
        delay = 0
        attempt = q["attempts"]
        valid = plan(db, uid, kind)["revision"] == p["revision"]
        if valid and kind == "subtitle" and q["action"] != "scan":
            if not outcome:
                outcome = "failed"
            db.execute(
                """INSERT INTO subtitle_tasks(owner,record,state,summary,checked) VALUES(?,?,?,?,?)
        ON CONFLICT(record) DO UPDATE SET state=excluded.state,summary=excluded.summary,checked=excluded.checked""",
                (uid, q["object"], outcome, msg, now()),
            )
            db.execute(
                "UPDATE maintenance_runs SET conditions=json_set(conditions,'$.outcome',?) WHERE id=?",
                (outcome, rid),
            )
            if outcome == "ignored":
                db.execute(
                    "DELETE FROM subtitle_choices WHERE record=?", (q["object"],)
                )
            cfg = subtitles.settings(p)
            if (
                not data["manual"]
                and cfg["retry"]
                and (outcome == "missing" or code in ("retry", "quota"))
            ):
                delay = (
                    1800 if code == "quota" else (2, 6, 12, 24)[min(attempt, 3)] * 3600
                )
                if (
                    now() + delay
                    > data.setdefault("first", now()) + cfg["days"] * 86400
                ):
                    delay = 0
        if (
            valid
            and kind.endswith("notify")
            and not data["manual"]
            and code == "retry"
            and attempt < 3
        ):
            delay = (60, 300, 900)[attempt]
        if delay:
            db.execute(
                "UPDATE media_queue SET due=?,attempts=attempts+1,started=NULL,payload=? WHERE id=?",
                (now() + delay, encode(data), q["id"]),
            )
            msg += f" · {delay // 60} 分钟后重试"
        else:
            db.execute("DELETE FROM media_queue WHERE id=?", (q["id"],))
        finish(db, rid, state, msg)
        db.execute(
            "UPDATE media_plans SET summary=?,checked=? WHERE scope=? AND kind=? AND revision=?",
            (msg, now(), uid, kind, p["revision"]),
        )
    return True


def start(store, hub):
    if hub.media.get("wxpush", {}).get("system"):
        hub.site_observer = lambda key, problem=None: notifications.site_result(
            store, key, problem
        )
    hub.library = metadata.Library(hub)
    hub.providers = providers.Providers(subtitles.Cache(store))
    hub.cancel_scrape = threading.Event()
    hub.fnos_lock = threading.Lock()
    hub.ocr = hardsubs.available()
    with store.transaction(True) as db:
        db.execute(
            "UPDATE maintenance_runs SET status='unknown',ended=?,summary='执行中断，需核对，未自动重复' WHERE status='running' AND kind IN ('metadata','subtitle','scrape','notify','system_notify','pipeline')",
            (now(),),
        )
        db.execute("DELETE FROM media_queue WHERE started IS NOT NULL")
    stop = threading.Event()

    def loop(kind):
        while not stop.wait(1 if kind else 10):
            try:
                if kind == "pipeline":
                    pipeline.tick(store, hub, stop)
                elif kind:
                    with store.transaction() as db:
                        pending = db.execute(
                            "SELECT 1 FROM media_queue WHERE kind=? AND started IS NULL AND due<=? LIMIT 1",
                            (kind, now()),
                        ).fetchone()
                    if pending:
                        process(store, hub, kind)
                else:
                    schedule(store, hub)
            except Exception as e:
                logging.getLogger(__name__).warning(
                    "media worker %s: %s", kind, type(e).__name__
                )

    threads = [
        threading.Thread(target=loop, args=(k,), daemon=True, name="cola2-" + k)
        for k in (*TITLES, "pipeline", "")
    ]
    for t in threads:
        t.start()

    def end():
        stop.set()
        hub.cancel_scrape.set()
        for t in threads:
            t.join()

    return end
