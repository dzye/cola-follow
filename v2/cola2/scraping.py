"""Only an explicitly mounted v2 library may be inspected or changed."""

import json
import os
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Request
from pydantic import Field

from .common import Body, Store, digest, fail, now, token
from .identity import actor
from .legacy.clients import Problem
from .legacy.scraper import auth, work
from .legacy.scraper.engine import media
from .media_core import binding, current, encode, enqueue, finish, plan, start_run

router = APIRouter(prefix="/admin/scrape")


class Options(Body):
    kind: Literal["check", "trial", "jav", "tmdb", "match", "translate", "sync"] = (
        "check"
    )
    folder: str = Field(min_length=1, max_length=256)
    recursive: bool = False
    images: bool = True
    translate: bool = False
    sync: bool = False
    settle: int = Field(default=10, ge=1, le=1440)
    id: int | None = Field(default=None, ge=1, le=999999999999)


class Confirm(Body):
    preview: str


class Login(Body):
    username: str = Field(min_length=1, max_length=256)
    password: str = Field(min_length=1, max_length=2048)


def location(hub):
    cfg = hub.media
    root = Path(cfg.get("scraper_root", ""))
    host = Path(cfg.get("host", ""))
    if (
        not root.is_absolute()
        or root == Path("/")
        or root.resolve() != root
        or not root.is_dir()
        or not host.is_absolute()
        or host == Path("/")
        or ".." in host.parts
    ):
        raise Problem("请配置刮削专用挂载、宿主路径及卷标识")
    marker = root / ".cola2-volume"
    if (
        not work.usable(marker)
        or marker.stat().st_size > 512
        or not cfg.get("volume")
        or marker.read_text().strip() != cfg["volume"]
    ):
        raise Problem("媒体卷标识不符，请核对挂载")
    st = root.stat()
    return str(root), str(host), cfg["volume"], st.st_dev, st.st_ino, media.BASE


def private(store):
    folder = store.root / "media"
    folder.mkdir(mode=0o700, exist_ok=True)
    if folder.is_symlink() or folder.stat().st_mode & 0o077:
        raise Problem("请检查私有工作区权限")
    return folder


def validate(hub, o):
    root, host, *_ = location(hub)
    root = Path(root)
    selected = work.directory(root, o["folder"])
    k = o["kind"]
    if k != "check" and hub.media.get("allow_scrape") is not True:
        raise Problem("未授权在线刮削")
    if k in ("tmdb", "jav", "translate") and hub.media.get("allow_write") is not True:
        raise Problem("未授权写入元数据")
    if k in ("tmdb", "jav", "translate") and not os.access(selected, os.W_OK):
        raise Problem(
            f"刮削目录 {Path(host) / o['folder']} 不可写，请检查容器挂载和目录权限"
        )
    if k == "tmdb" and (not o.get("id") or not hub.media.get("tmdb")):
        raise Problem("请配置 TMDB 读取令牌并填写电影 ID")
    if k in ("tmdb", "trial") and o["recursive"]:
        raise Problem("指定电影或试刮只能选择单片目录")
    if (o["sync"] or k in ("match", "sync")) and not media.BASE:
        raise Problem("未配置飞牛影视服务")
    if o["sync"] and k not in ("jav", "tmdb", "translate", "sync"):
        raise Problem("此操作不支持同步")
    return root, selected, host


def inventory(hub, o):
    root, selected, host = validate(hub, o)
    items = []
    videos = []

    def unreadable(err):
        raise Problem("部分目录不可读取")

    for path, dirs, files in os.walk(selected, onerror=unreadable):
        dirs[:] = (
            sorted(
                d for d in dirs if work.visible(d) and not (Path(path) / d).is_symlink()
            )
            if o["recursive"]
            else []
        )
        for name in sorted(files):
            if not work.visible(name):
                continue
            file = Path(path) / name
            s = file.lstat()
            if file.is_symlink():
                raise Problem("目录包含符号链接，请另选目录")
            items.append(
                (
                    str(file.relative_to(root)),
                    s.st_dev,
                    s.st_ino,
                    s.st_size,
                    s.st_mtime_ns,
                )
            )
            if len(items) > 50000:
                raise Problem("文件过多，请缩小范围")
            if work.is_video(name):
                work.snapshot(file)
                videos.append(str(file.relative_to(root)))
    if o["kind"] in ("tmdb", "trial") and len(videos) != 1:
        raise Problem("请选择恰好有一个视频的目录")
    return digest(encode((location(hub), items))), videos


@router.post("/preview")
def preview(b: Options, req: Request, store: Store):
    hub = req.app.state.hub
    o = b.model_dump()
    if b.kind == "sync":
        o["sync"] = True
    with store.transaction(True) as db:
        u = actor(db, req, True)
        p = plan(db, "", "scrape")
        rid = start_run(db, "", "scrape", "preview", "刮削范围预览")
    try:
        stamp, videos = inventory(hub, o)
        title = ""
        if b.kind == "tmdb":
            from .metadata import Lookup

            found = hub.library.lookup(Lookup(object="movie", type="movie", id=b.id))
            if not found:
                raise Problem("未找到对应电影")
            title = found[0]["title"] + " " + found[0]["date"]
    except Exception as e:
        msg = str(e) if isinstance(e, Problem) else "无法读取目录或电影资料"
        with store.transaction(True) as db:
            finish(db, rid, "failed", msg)
        fail(422, "PREVIEW", msg)
    key = token()
    with store.transaction(True) as db:
        finish(db, rid, "success", f"范围内 {len(videos)} 个视频，未写入")
        db.execute(
            "INSERT INTO media_previews VALUES(?,?,?,?)",
            (
                digest(key),
                u["id"],
                now() + 300,
                encode(
                    dict(
                        options=o, stamp=stamp, revision=p["revision"], epoch=u["epoch"]
                    )
                ),
            ),
        )
    return dict(preview=key, videos=videos[:20], total=len(videos), title=title)


@router.post("/run")
def run(b: Confirm, req: Request, store: Store):
    with store.transaction(True) as db:
        u = actor(db, req, True)
        row = db.execute(
            "DELETE FROM media_previews WHERE owner=? AND id=? AND expires>? RETURNING body",
            (u["id"], digest(b.preview), now()),
        ).fetchone()
        data = json.loads(row[0]) if row else {}
        p = plan(db, "", "scrape")
        if (
            "options" not in data
            or data["epoch"] != u["epoch"]
            or data["revision"] != p["revision"]
        ):
            fail(409, "STALE", "预览已过期或设置已变化")
        return {
            "id": enqueue(
                db,
                p,
                "library",
                data["options"]["kind"],
                dict(data, actor=u["id"]),
                True,
            )
        }


@router.post("/stop")
def stop(req: Request, store: Store):
    with store.transaction(True) as db:
        actor(db, req, True)
        db.execute("DELETE FROM media_queue WHERE kind='scrape' AND started IS NULL")
        req.app.state.hub.cancel_scrape.set()
        finish(
            db,
            start_run(db, "", "scrape", "library", "停止刮削"),
            "handled",
            "已请求停止，已写入内容保留",
        )
    return {"ok": True}


def session(store, hub):
    with store.transaction() as db:
        row = db.execute("SELECT session FROM fnos").fetchone()
    if not row:
        raise Problem("请先登录飞牛影视")
    return auth.unseal(private(store) / "fnos", row[0], media.BASE, location(hub)[1])


def remember(store, s):
    value = auth.seal(private(store) / "fnos", s)
    with store.transaction(True) as db:
        db.execute("INSERT OR REPLACE INTO fnos VALUES(1,?)", (value,))


@router.post("/login")
def login(b: Login, req: Request, store: Store):
    hub = req.app.state.hub
    with store.transaction(True) as db:
        actor(db, req, True)
        rid = start_run(db, "", "scrape", "fnos", "飞牛影视授权")
    try:
        with hub.fnos_lock:
            if not media.BASE:
                raise Problem("未配置飞牛影视服务")
            remember(
                store, auth.login(media.BASE, location(hub)[1], b.username, b.password)
            )
            with store.transaction(True) as db:
                db.execute("""UPDATE media_plans SET enabled=0,due=NULL,revision=revision+1,
                 summary='飞牛授权已更新，请重新确认独立库' WHERE kind='pipeline' AND enabled""")
    except Exception as e:
        msg = str(e) if isinstance(e, Problem) else "影视授权未保存，请检查私有目录"
        with store.transaction(True) as db:
            finish(db, rid, "failed", msg)
        fail(422, "AUTH", msg)
    with store.transaction(True) as db:
        finish(db, rid, "success", "已保存加密授权")
    return {"ok": True}


@router.delete("/login")
def logout(req: Request, store: Store):
    hub = req.app.state.hub
    with store.transaction() as db:
        actor(db, req, True)
    hub.cancel_scrape.set()
    with hub.fnos_lock:
        try:
            auth.logout(session(store, hub))
        except Exception:
            msg = "已撤销本地授权，远端注销未确认"
        else:
            msg = "已注销飞牛影视"
        with store.transaction(True) as db:
            actor(db, req, True)
            db.execute("DELETE FROM fnos")
            db.execute(
                "DELETE FROM media_queue WHERE kind='scrape' AND started IS NULL"
            )
            db.execute(
                "UPDATE media_plans SET enabled=0,revision=revision+1,due=NULL WHERE kind IN ('scrape','pipeline')"
            )
            finish(
                db, start_run(db, "", "scrape", "fnos", "注销飞牛影视"), "handled", msg
            )
    return {"ok": True}


def completed(hub, settle):
    result = {}
    if not hub.qb:
        return result
    for row in hub.qb.seeding_rows():
        if (
            row.get("progress") != 1
            or not 0 < row.get("completion_on", 0) <= now() - settle * 60
        ):
            continue
        for f in hub.qb.files(row["hash"]):
            if (
                f.get("progress") == 1
                and f.get("priority")
                and not Path(f["name"]).is_absolute()
                and ".." not in Path(f["name"]).parts
            ):
                result[str(Path(row["save_path"]) / f["name"])] = f["size"]
    return result


def movie_ready(hub, o, target, selected, host):
    """Only a stable completed file from this specific downloader job is eligible."""
    if not hub.qb or target["id"] != o["id"]:
        raise Problem("电影计划与下载器或作品不匹配")
    name = target["filename"]
    key = target["torrent"]
    row = hub.qb.find(key)
    if not row:
        return None
    if key not in (row.get("hash"), row.get("infohash_v1"), row.get("infohash_v2")):
        raise Problem("下载器返回了其他任务")
    if Path(row["save_path"]) != Path(host) / o["folder"]:
        raise Problem("电影下载路径与所选目录不一致")
    if (
        row.get("progress") != 1
        or row.get("state")
        not in (
            "uploading",
            "stalledUP",
            "queuedUP",
            "forcedUP",
            "stoppedUP",
            "pausedUP",
        )
        or not 0 < row.get("completion_on", 0) <= now() - o["settle"] * 60
    ):
        return None
    files = hub.qb.files(row["hash"])
    matches = [f for f in files if f["name"] == name]
    if (
        len(matches) != 1
        or matches[0].get("priority") not in (1, 4, 6, 7)
        or matches[0].get("progress") != 1
    ):
        raise Problem("指定视频未选中或尚未下载完成")
    if inventory(hub, o)[1] != [str(Path(o["folder"]) / name)]:
        raise Problem("电影目录与绑定文件不一致")
    stamp = work.snapshot(selected / name)
    if stamp[2] != matches[0]["size"]:
        raise Problem("电影文件大小与下载器不一致")
    if now() - stamp[3] / 1e9 < o["settle"] * 60:
        return None
    return stamp


def execute(store, hub, p, q, data):
    o = data["options"]
    root, selected, host = validate(hub, o)
    target = data.get("movie")
    fingerprint = binding(hub, "", "scrape", movie=target)

    def guard():
        if (
            hub.cancel_scrape.is_set()
            or binding(hub, "", "scrape", movie=target) != fingerprint
        ):
            raise Problem("已停止或媒体挂载变化")
        with store.transaction() as db:
            current(db, p)
            if (
                data["manual"]
                and not db.execute(
                    "SELECT 1 FROM users WHERE id=? AND epoch=? AND role='admin' AND status='active'",
                    (data["actor"], data["epoch"]),
                ).fetchone()
            ):
                raise Problem("操作权限已变化")

    guard()
    if target or (not data["manual"] and o["kind"] == "tmdb"):
        if (
            not target
            or data["manual"]
            or o["kind"] != "tmdb"
            or o["recursive"]
            or fingerprint != p["binding"]
        ):
            raise Problem("电影计划已变化，请重新核对")
        expected = movie_ready(hub, o, target, selected, host)
        if not expected:
            return "skipped", "等待指定电影下载完成并稳定"
        if any(f.suffix.lower() == ".nfo" for f in selected.iterdir()):
            return "skipped", "目录已有 NFO，未覆盖或重复同步"

    def check_before_publish():
        if target and movie_ready(hub, o, target, selected, host) != expected:
            raise Problem("电影文件或下载状态已变化，停止写入")
        guard()

    if data["manual"] and inventory(hub, o)[0] != data["stamp"]:
        raise Problem("文件在预览后变化，请重新预览")
    client = None
    if o["sync"] or q["action"] == "match":
        with hub.fnos_lock:
            try:
                s = auth.ensure(session(store, hub))
                remember(store, s)
                client = media.Client(s["token"])
            except auth.SignInRequired:
                with store.transaction(True) as db:
                    db.execute("DELETE FROM fnos")
                    db.execute(
                        "UPDATE media_plans SET enabled=0,due=NULL,revision=revision+1 WHERE kind IN ('scrape','pipeline')"
                    )
                raise
    log = []

    def emit(line):
        log.append(line[:300])
        del log[:-200]

    def publish_log():
        with store.transaction(True) as db:
            db.execute(
                "INSERT OR REPLACE INTO media_detail VALUES(?,?)",
                (q["started"], "\n".join(log)),
            )

    try:
        work.execute(
            dict(o, host=host, auto=not data["manual"], preview=False),
            private(store),
            hub.jobs,
            emit,
            hub.cancel_scrape,
            client,
            root=root,
            writable=root if o["kind"] in ("jav", "tmdb", "translate") else None,
            completed=lambda mins: completed(hub, mins),
            movie=hub.library.movie,
            guard=check_before_publish if target else guard,
        )
    except Problem:
        if hub.cancel_scrape.is_set():
            return "unknown", "已中止，请核对已写入的内容"
        if any(
            line.startswith("写入 ") and not line.startswith("写入 0 ") for line in log
        ):
            return "partial", "已有本地写入，其他步骤未完成，请查看日志"
        raise
    finally:
        publish_log()
    if hub.cancel_scrape.is_set():
        return "unknown", "已中止，请核对已写入的内容"
    return "success", log[-1] if log else "检查完成"
