"""Operator overrides are staged for a clean restart. Browsing never grants write access."""

import json
import os
import sqlite3
from pathlib import PurePosixPath
from typing import Literal

from cryptography.fernet import Fernet, InvalidToken
from fastapi import APIRouter, HTTPException, Request
from pydantic import Field

from . import attendance, connectors, site_login
from .common import Body, Store, digest, fail, token
from .identity import actor, audit, revision
from .legacy import rss_search
from .legacy.clients import QB, Problem, valid_qb_url
from .legacy.source_clients import xml_channel
from .legacy.source_registry import AUTH
from .sites import Kind, find_site, snapshot
from .watches import validate_rss

router = APIRouter()


def cipher(store, create=False):
    path = store.root / "connections.key"
    if create and not path.exists():
        with os.fdopen(
            os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb"
        ) as f:
            f.write(Fernet.generate_key())
    if path.is_symlink() or path.stat().st_mode & 0o077 or path.stat().st_nlink != 1:
        raise ValueError("invalid key")
    return Fernet(path.read_bytes())


def saved(db, store):
    result = {}
    for r in db.execute("SELECT * FROM connector_overrides WHERE secret IS NOT NULL"):
        try:
            data = json.loads(cipher(store).decrypt(r["secret"]))
            if data["name"] != r["name"]:
                raise ValueError("binding changed")
            result[r["name"]] = data["value"]
        except InvalidToken as exc:
            raise ValueError("bad connection key") from exc
    return result


def merged(base, overrides):
    cfg = {**base, "sites": dict(base.get("sites") or {})}
    for name, v in overrides.items():
        if name == "media":
            cfg["media"] = {**(base.get("media") or {}), **v}
        elif name == "qb":
            cfg["downloader"] = v
        else:
            key = name[5:]
            old = cfg["sites"].get(key, {})
            if (old.get("adapter"), old.get("domain")) != (v["adapter"], v["domain"]):
                old = {}
            cfg["sites"][key] = {**old, **v}
    return cfg


def load(store, provided):
    with store.transaction() as db:
        overrides = saved(db, store)
        base = {} if provided is not None else connectors.configuration()
        hub = (
            provided
            if provided is not None and not overrides
            else connectors.Hub(**merged(base, overrides))
        )
        hub.base_config = base
        hub.applied = {
            r["name"]: r["revision"]
            for r in db.execute("SELECT * FROM connector_overrides")
        }
        hub.interval = (merged(base, overrides).get("downloader") or {}).get(
            "interval", 30
        )
        hub.sync_seconds = (merged(base, overrides).get("downloader") or {}).get(
            "sync_minutes", 0
        ) * 60 or 30
        return hub


def item(db, name):
    return db.execute(
        "SELECT * FROM connector_overrides WHERE name=?", (name,)
    ).fetchone() or dict(revision=0, secret=None)


def impact(db):
    return dict(
        tasks=db.execute(
            "SELECT count(*) FROM operations WHERE client!='sandbox-v1' AND phase NOT IN ('removed','retired')"
        ).fetchone()[0],
        seeds=db.execute(
            "SELECT count(*) FROM seeds WHERE state IN ('active','pending','removing')"
        ).fetchone()[0],
        subscriptions=db.execute(
            "SELECT count(*) FROM subscriptions WHERE status!='removed'"
        ).fetchone()[0],
        pending=[
            r[0][:10]
            for r in db.execute(
                "SELECT id FROM operations WHERE state!='accepted' AND client!='sandbox-v1' ORDER BY rowid LIMIT 30"
            )
        ],
    )


def absolute(path):
    if (
        not path
        or len(path) > 950
        or not path.startswith("/")
        or any(not visible(n) for n in path[1:].split("/"))
    ):
        fail(422, "PATH", "请填写独立的绝对目录，不能包含空段、隐藏目录或上级路径")
    return path


def visible(name):
    return bool(
        name
        and name.isprintable()
        and name.strip() == name
        and not name.startswith(".")
        and "\\" not in name
        and len(name.encode()) <= 255
    )


def mapping():
    local = os.getenv("COLA2_BROWSE_ROOT")
    remote = os.getenv("COLA2_BROWSE_QB_ROOT")
    if not local and not remote:
        return None
    if not local or not remote:
        fail(409, "MAPPING", "请同时配置 NAS 只读挂载和下载器映射目录")
    return absolute(local), absolute(remote)


def browse(path, *, check_only=False):
    roots = mapping()
    if not roots:
        fail(409, "NO_MOUNT", "请配置只读 NAS 挂载及下载器映射")
    local, remote = roots
    dest = absolute(remote + ("/" + path if path else ""))
    try:
        flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
        fd = os.open("/", flags)
        try:
            for part in (local + ("/" + path if path else ""))[1:].split("/"):
                child = os.open(part, flags, dir_fd=fd)
                os.close(fd)
                fd = child
            if check_only:
                return
            with os.scandir(fd) as entries:
                names = sorted(
                    (
                        e.name
                        for e in entries
                        if visible(e.name) and e.is_dir(follow_symlinks=False)
                    ),
                    key=str.casefold,
                )
        finally:
            os.close(fd)
    except OSError:
        fail(409, "MOUNT", "目录不可读取，请检查挂载和权限，不能进入符号链接")
    return dict(path=path, destination=dest, folders=names, root=remote)


@router.get("/admin/download-folders")
def download_folders(req: Request, store: Store, path: str = ""):
    with store.transaction() as db:
        actor(db, req, True)
    root = getattr(req.app.state.hub, "path", None)
    roots = mapping()
    if not root or not roots or not within(root, roots[1]):
        fail(409, "MAPPING", "请检查下载器目录和 NAS 映射")
    target = absolute(root + ("/" + path if path else ""))
    result = browse(target[len(roots[1]) :].lstrip("/"))
    return dict(result, path=path, root=root)


@router.get("/admin/folders")
def folders(req: Request, store: Store, path: str | None = None):
    with store.transaction() as db:
        user = actor(db, req, True)
        if path is None:
            row = db.execute(
                "SELECT path FROM browse_starts WHERE owner=? AND mapping=?",
                (user["id"], digest(str(mapping()))),
            ).fetchone()
            path = row[0] if row else ""
    return browse(path)


class Start(Body):
    path: str
    root: str


@router.put("/admin/folders/start")
def start(body: Start, req: Request, store: Store):
    with store.transaction(True) as db:
        u = actor(db, req, True)
        if browse(body.path)["root"] != body.root:
            fail(409, "MAPPING", "映射已变化，请重新选择")
        db.execute(
            "INSERT OR REPLACE INTO browse_starts VALUES(?,?,?)",
            (u["id"], digest(str(mapping())), body.path),
        )
        audit(db, req, u["id"], u["id"], "browse-start")
    return {"ok": True}


def within(path, root):
    return bool(
        root and (path == root or PurePosixPath(root) in PurePosixPath(path).parents)
    )


def validate_path(path, root):
    if not within(absolute(path), root):
        fail(422, "DIRECTORY", "目录须位于下载器的专用根目录内")
    roots = mapping()
    if roots:
        if not within(path, roots[1]):
            fail(422, "MAPPING", "目录超出 NAS 授权范围")
        browse(path[len(roots[1]) :].lstrip("/"), check_only=True)


class Destination(Body):
    label: str = Field(min_length=1, max_length=40)
    path: str
    members: bool = False


DIRECTORY_NAMES = {
    "movie": {"电影", "影片", "movie", "movies", "films"},
    "tv": {"剧集", "电视剧", "tv", "tv shows", "shows"},
    "anime": {"动画", "动漫", "anime"},
    "music": {"音乐", "music"},
    "private": {"私有站", "private"},
}


def directory_rules(db):
    return {
        kind: dest or "default"
        for kind, dest in db.execute(
            "SELECT kind,destination FROM destination_defaults"
        )
    }


def directory_settings(db):
    dirs = [dict(r) for r in db.execute("SELECT * FROM destinations ORDER BY label")]
    rules = directory_rules(db)
    return dict(
        directories=dirs,
        defaults=rules,
        directoryVersion=digest(json.dumps([dirs, rules], sort_keys=True)),
    )


class DirectoryRules(Body):
    defaults: dict[Kind, str]


@router.put("/admin/destination-defaults")
def save_defaults(body: DirectoryRules, req: Request, store: Store):
    with store.transaction(True) as db:
        user = actor(db, req, True)
        current = directory_settings(db)
        revision(req, {"revision": current["directoryVersion"]})
        valid = {d["id"] for d in current["directories"]} | {"auto", "default"}
        if (
            set(body.defaults) != DIRECTORY_NAMES.keys()
            or not set(body.defaults.values()) <= valid
        ):
            fail(422, "DIRECTORY", "请为每个资源类型选择有效目录")
        db.execute("DELETE FROM destination_defaults")
        db.executemany(
            "INSERT INTO destination_defaults(kind,destination) VALUES (?,?)",
            (
                (kind, None if dest == "default" else dest)
                for kind, dest in body.defaults.items()
                if dest != "auto"
            ),
        )
        audit(db, req, user["id"], user["id"], "directory-defaults")
    return {"ok": True}


def suggested_directories(rows, rules):
    # Never reveal an inaccessible preset, or substitute a different folder
    # for an explicit mapping the current account cannot access.
    visible_ids = {r["id"] for r in rows}
    result = {}
    for kind, names in DIRECTORY_NAMES.items():
        if kind in rules:
            if rules[kind] in visible_ids:
                result[kind] = rules[kind]
            continue
        matches = [
            r["id"]
            for r in rows
            if r["label"].strip().casefold() in names
            or PurePosixPath(r["path"]).name.casefold() in names
        ]
        if len(matches) == 1:
            result[kind] = matches[0]
    return result


@router.get("/destinations")
def choices(req: Request, store: Store):
    hub = req.app.state.hub
    with store.transaction() as db:
        admin = actor(db, req)["role"] == "admin"
        rows = [
            r
            for r in db.execute(
                "SELECT * FROM destinations WHERE members OR ? ORDER BY label", (admin,)
            )
            if within(r["path"], getattr(hub, "path", None))
        ]
        root = getattr(hub, "path", None) if admin else None
        roots = mapping() if root else None
        defaults = suggested_directories(rows, directory_rules(db))
        paths = {r["id"]: r["path"] for r in rows}
    # Do not hold the database snapshot while checking NAS directories.
    for key in set(defaults.values()):
        try:
            validate_path(paths[key], hub.path)
        except HTTPException:
            defaults = {kind: d for kind, d in defaults.items() if d != key}
    return dict(
        items=[
            dict(id=r["id"], label=r["label"], revision=r["revision"]) for r in rows
        ],
        defaults=defaults,
        interval=hub.interval,
        defaultPath=root,
        browseRoot=root if roots and within(root, roots[1]) else None,
    )


def resolve(db, u, hub, ref):
    if not ref:
        return ""
    if "path" in ref:
        if u["role"] != "admin":
            fail(403, "DIRECTORY", "请使用管理员授权的目录")
        if not mapping():
            fail(409, "NO_MOUNT", "NAS 目录映射不可用，请重新选择")
        validate_path(ref["path"], getattr(hub, "path", None))
        return ref["path"][len(hub.path) :]
    row = db.execute("SELECT * FROM destinations WHERE id=?", (ref["id"],)).fetchone()
    if (
        not row
        or row["revision"] != ref["revision"]
        or not (row["members"] or u["role"] == "admin")
    ):
        fail(409, "DIRECTORY", "下载目录已变更或未授权，请重新选择")
    validate_path(row["path"], getattr(hub, "path", None))
    return row["path"][len(hub.path) :]


@router.post("/admin/destinations")
@router.put("/admin/destinations/{key}")
def save_directory(body: Destination, req: Request, store: Store, key: str = ""):
    with store.transaction(True) as db:
        u = actor(db, req, True)
        if not visible(body.label):
            fail(422, "LABEL", "请输入有效目录名称")
        cfg = merged(req.app.state.hub.base_config, saved(db, store))
        root = (cfg.get("downloader") or {}).get("directory")
        if "downloader" not in cfg and not item(db, "qb")["revision"]:
            root = getattr(req.app.state.hub, "path", None)
        validate_path(body.path, root)
        try:
            if key:
                existing_directory(db, key, req)
                db.execute(
                    "UPDATE destinations SET label=?,path=?,members=?,revision=revision+1 WHERE id=?",
                    (body.label, body.path, body.members, key),
                )
            else:
                db.execute(
                    "INSERT INTO destinations VALUES(?,?,?,?,1)",
                    (token(), body.label, body.path, body.members),
                )
        except sqlite3.IntegrityError:
            fail(409, "EXISTS", "目录名或路径已存在")
        audit(db, req, u["id"], u["id"], "directory-save")
    return {"ok": True}


def existing_directory(db, key, req):
    row = db.execute("SELECT * FROM destinations WHERE id=?", (key,)).fetchone()
    if not row:
        fail(404, "NOT_FOUND", "目录不存在")
    revision(req, row)


@router.delete("/admin/destinations/{key}")
def remove(key: str, req: Request, store: Store):
    with store.transaction(True) as db:
        u = actor(db, req, True)
        existing_directory(db, key, req)
        db.execute("DELETE FROM destinations WHERE id=?", (key,))
        audit(db, req, u["id"], u["id"], "directory-remove")
    return {"ok": True}


def check_binding(cfg, s):
    return site_login.binding(cfg["sites"], s)


@router.post("/admin/connections/{key}/session")
def verify_session(key: str, req: Request, store: Store):
    with store.transaction() as db:
        actor(db, req, True)
        site = find_site(snapshot(db), key)
        if not site or not site_login.paired(site):
            fail(404, "SITE", "未绑定签到站点")
    try:
        ok = req.app.state.receiver.account(store, key)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        fail(409, "SESSION", "无法核实登录态，请检查接收器连接和浏览器同步状态")
    if not ok:
        fail(409, "SESSION", "未确认账号登录，请在浏览器重新登录并同步")
    return dict(message="站点已确认登录，未执行签到")


@router.get("/admin/connections")
def settings(req: Request, store: Store):
    hub = req.app.state.hub
    with store.transaction() as db:
        actor(db, req, True)
        cfg = merged(hub.base_config, saved(db, store))

        def status(name):
            r = item(db, name)
            return dict(
                revision=r["revision"],
                override=bool(r["secret"]),
                pending=hub.applied.get(name, 0) != r["revision"],
            )

        qb = cfg.get("downloader") or {}
        roots = mapping()
        return dict(
            qb={
                **status("qb"),
                **{
                    k: qb.get(k, "")
                    for k in ("instance", "qb_url", "qb_user", "directory")
                },
                "allow_add": bool(qb.get("allow_add")),
                "sync_minutes": qb.get("sync_minutes", 1),
                "interval": qb.get("interval", 30),
                "password": bool(qb.get("qb_pass")),
            },
            **directory_settings(db),
            mapping=roots and roots[1],
            impact=impact(db),
        )


@router.get("/admin/connections/sites/{key}")
def site_settings(key: str, req: Request, store: Store):
    hub = req.app.state.hub
    with store.transaction() as db:
        actor(db, req, True)
        s = find_site(snapshot(db), key)
        if not s or s["adapter"] == "sample":
            fail(404, "NOT_FOUND", "站点不存在")
        name = "site:" + key
        r = item(db, name)
        status = dict(
            revision=r["revision"],
            override=bool(r["secret"]),
            pending=hub.applied.get(name, 0) != r["revision"],
        )
        binding = check_binding(merged(hub.base_config, saved(db, store)), s)
        receiver = req.app.state.receiver
        sessions = attendance.login_state(db, receiver)
        return dict(
            impact=impact(db),
            site={
                **status,
                "id": s["id"],
                "label": s["label"],
                "domain": s["domain"],
                "adapter": s["adapter"],
                "auth": (
                    "Torznab API Key" if s["adapter"] == "torznab" else "RSS Passkey"
                )
                if rss_search.categories(s)
                else AUTH[s["adapter"]],
                "session": site_login.session_view(s, sessions, bool(receiver.path)),
                "works": binding.get("works", {}),
                "series": binding.get("series", {}),
                "configured": bool(binding.get("token")),
                "rss": bool(binding.get("rss")),
                "rss_bt": bool(binding.get("rss_bt")),
            },
        )


class Connection(Body):
    action: Literal["rss_bt", "rss", "test", "save", "restore"]
    confirm: bool = False
    instance: str = Field(default="", max_length=80)
    qb_url: str = Field(default="", max_length=512)
    qb_user: str = Field(default="", max_length=128)
    qb_pass: str = Field(default="", max_length=512)
    directory: str = ""
    sync_minutes: int = Field(default=1, ge=1, le=1440)
    interval: int = Field(default=30, ge=15, le=1440)
    allow_add: bool = False
    credential: str = Field(default="", max_length=4096)
    rss: str = Field(default="", max_length=3000)
    works: dict[str, str] | None = Field(default=None, max_length=2000)
    media: dict[str, str] | None = Field(default=None, max_length=2000)
    series: dict[str, str] | None = Field(default=None, max_length=2000)
    rss_bt: str = Field(default="", max_length=3000)
    clearBT: bool = False
    clearRSS: bool = False
    query: str = Field(default="", max_length=80)


def candidate(body, name, cfg, rows):
    if name == "qb":
        url = valid_qb_url(body.qb_url)
        old = cfg.get("downloader") or {}
        same = (url, body.qb_user) == (old.get("qb_url"), old.get("qb_user"))
        if not body.instance.strip():
            fail(422, "INSTANCE", "请填写下载器实例名称")
        if not body.qb_pass and not (same and old.get("qb_pass")):
            fail(422, "PASSWORD", "地址或账号变化后请重新填写密码")
        path = absolute(body.directory)
        if mapping():
            validate_path(path, path)
        return dict(
            instance=body.instance,
            qb_url=url,
            qb_user=body.qb_user,
            qb_pass=body.qb_pass or old.get("qb_pass", ""),
            directory=path,
            allow_add=body.allow_add,
            interval=body.interval,
            sync_minutes=body.sync_minutes,
        )
    site = find_site(rows, name[5:]) if name.startswith("site:") else None
    if not site or site["adapter"] == "sample":
        fail(404, "SITE", "未找到可配置站点")
    old = cfg["sites"].get(site["id"], {})
    if (old.get("domain"), old.get("adapter")) != (site["domain"], site["adapter"]):
        old = {}
    secret = body.credential or old.get("token")
    if not secret or not secret.isprintable():
        fail(422, "TOKEN", "请填写站点凭据")
    if (
        rss_search.categories(site)
        and site["adapter"] == "nexusphp"
        and not rss_search.valid_key(secret)
    ):
        fail(422, "TOKEN", "请填写本站 RSS 链接中的 32 位 Passkey")
    rss = "" if body.clearRSS else body.rss or old.get("rss", "")
    if rss and body.action != "test":
        validate_rss(site, rss)
    bt = "" if body.clearBT else body.rss_bt or old.get("rss_bt", "")
    if bt and body.action != "test":
        if site["adapter"] != "nexusphp" or bt == rss:
            fail(422, "RSS", "BT 地址仅用于 NexusPHP，且不能与 Reader 重复")
        validate_rss(site, bt)
    result = dict(
        token=secret, rss=rss, rss_bt=bt, adapter=site["adapter"], domain=site["domain"]
    )
    for field in ("works", "series", "media"):
        rules = getattr(body, field)
        if rules is None and field == "media":
            rules = old.get(field)
        if rules is not None:
            if any(
                not key.strip()
                or not key.isprintable()
                or len(key) > 300
                or "://" in key
                for key in rules
            ):
                fail(422, "MAPPING", "请检查作品编号或分集模板")
            result[field] = rules
    return result


def check_switch(db, cfg, next_cfg):
    old = cfg.get("downloader") or {}
    new = next_cfg.get("downloader") or {}
    if any(
        old.get(k) != new.get(k)
        for k in ("instance", "qb_url", "qb_user", "directory", "allow_add")
    ):
        stats = impact(db)
        if (
            stats["tasks"]
            or stats["seeds"]
            or stats["pending"]
            or stats["subscriptions"]
        ):
            fail(409, "IN_USE", "存在任务或订阅，禁止切换下载器，需先核对旧实例")
        if any(
            not within(r[0], new.get("directory"))
            for r in db.execute("SELECT path FROM destinations")
        ):
            fail(409, "IN_USE", "请先处理新根目录外的目录预设")
        return True
    return False


@router.post("/admin/connections/{name}")
def change(name: str, body: Connection, req: Request, store: Store):
    if name == "media":
        fail(422, "MEDIA", "请通过自动入库页面修改媒体配置")
    hub = req.app.state.hub
    with store.transaction() as db:
        actor(db, req, True)
        revision(req, item(db, name))
        overrides = saved(db, store)
        cfg = merged(hub.base_config, overrides)
        rows = snapshot(db)
    try:
        if body.action in ("rss", "rss_bt"):
            site = find_site(rows, name[5:]) if name.startswith("site:") else None
            if not site or site["adapter"] == "sample":
                fail(422, "SITE", "请先选择站点")
            bt = body.action == "rss_bt"
            if bt and site["adapter"] != "nexusphp":
                fail(422, "RSS", "该站点不支持 BT 频道")
            rss = getattr(body, body.action) or check_binding(cfg, site).get(
                body.action
            )
            if not rss or (body.clearBT if bt else body.clearRSS):
                fail(422, "RSS", "请填写 RSS 地址")
            validate_rss(site, rss)
            client = hub.catalog(rows)
            xml_channel(
                client.read(site["id"], lambda: client.get(site["id"], rss, {}))
            )
            return dict(message="RSS 验证通过")
        if body.action == "restore":
            if name not in overrides:
                fail(409, "BASE", "当前没有覆盖配置")
            del overrides[name]
        else:
            overrides[name] = candidate(body, name, cfg, rows)
        next_cfg = merged(hub.base_config, overrides)
        check = connectors.Hub(**next_cfg)
        if body.action == "test":
            v = overrides[name]
            if name == "qb":
                qb = QB(v)
                qb.login()
                return dict(
                    message="已连接 qBittorrent "
                    + ".".join(map(str, qb.version))
                    + "，未提交下载"
                    + ("，旧版接口请先验证兼容性" if qb.version < (5, 0) else "")
                )
            if not body.query.strip():
                fail(422, "QUERY", "请填写用于测试的搜索词")
            site = find_site(rows, name[5:])
            check.catalog(rows).search(
                site["id"], v["token"], body.query, site["kind"], 1, 1
            )
            return dict(message="搜索验证通过")
        if name == "qb":
            if not body.confirm:
                fail(409, "CONFIRM", "请确认影响范围后再保存")
            with store.transaction() as db:
                check_switch(db, cfg, next_cfg)
            if next_cfg.get("downloader"):
                QB(next_cfg["downloader"]).login()
    except (Problem, ValueError, TypeError, KeyError, OSError):
        fail(
            422,
            "CONNECTION",
            "请核对下载器地址、账号和密码"
            if name == "qb"
            else "请核对站点凭据、RSS 域名与订阅地址",
        )
    if not body.confirm:
        fail(409, "CONFIRM", "请确认影响范围后再保存")
    with store.transaction(True) as db:
        user = actor(db, req, True)
        revision(req, item(db, name))
        if name == "qb":
            if check_switch(db, cfg, next_cfg):
                db.execute(
                    "UPDATE refill SET policy='{}',observed='{}',revision=revision+1,due=NULL,checked=NULL,summary=''"
                )
        elif rows != snapshot(db):
            fail(409, "SITE", "站点已变化，请重新检查")
        blob = (
            None
            if name not in overrides
            else cipher(store, True).encrypt(
                json.dumps(dict(name=name, value=overrides[name])).encode()
            )
        )
        db.execute(
            "INSERT INTO connector_overrides VALUES(?,1,?) ON CONFLICT(name) DO UPDATE SET revision=revision+1,secret=excluded.secret",
            (name, blob),
        )
        audit(db, req, user["id"], user["id"], "connection-" + body.action + "-" + name)
    return dict(message="已保存，重启新版服务后生效")
