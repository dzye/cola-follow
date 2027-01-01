"""Personal links are display-only. No filename, tracker or release is sent to TMDB."""

import io
import json
import re
import threading
import time
from typing import Literal
from urllib import error, parse, request
from xml.etree import ElementTree as ET

from fastapi import APIRouter, Request, Response
from PIL import Image
from pydantic import Field

from .common import Body, Store, digest, fail, now, token
from .identity import actor, revision
from .legacy.clients import NoRedirect, Problem
from .media_core import encode, finish, start_run

router = APIRouter()


class Lookup(Body):
    object: str = Field(min_length=1, max_length=100)
    type: Literal["movie", "tv"]
    query: str = Field(default="", max_length=80)
    year: int | None = Field(default=None, ge=1880, le=2200)
    id: int | None = Field(default=None, gt=0, le=999999999999)
    language: Literal["zh-CN", "zh-TW", "en-US"] = "zh-CN"


class Bind(Body):
    object: str
    candidate: str | None = None
    action: Literal["bind", "undo", "clear"]


def fetch(url, key=None):
    headers = {"Authorization": "Bearer " + key} if key else {}
    try:
        with request.build_opener(NoRedirect()).open(
            request.Request(url, headers=headers), timeout=10
        ) as r:
            data = r.read(5 * 1024**2 + 1)
            if len(data) > 5 * 1024**2:
                raise ValueError
            if key:
                return json.loads(data)
            with Image.open(io.BytesIO(data)) as img:
                if img.format != "JPEG" or img.width * img.height > 6000000:
                    raise ValueError
                img.verify()
            return data
    except error.HTTPError as e:
        raise Problem(
            {
                401: "请检查 TMDB 读取令牌",
                404: "未找到对应的 TMDB 条目",
                429: "TMDB 请求过于频繁，请稍后重试",
            }.get(e.code, "TMDB 暂不可用")
        ) from None
    except Exception:
        raise Problem("资料或图片读取失败，保留原始信息") from None


class Library:
    def __init__(self, hub):
        self.hub = hub
        self.cache = {}
        self.calls = 0
        self.lock = threading.Lock()

    def load(self, url, key=None):
        with self.lock:
            if url in self.cache and self.cache[url][0] > time.monotonic():
                return self.cache[url][1]
            self.calls += 1
            data = fetch(url, key)
            if len(self.cache) >= 48:
                self.cache.pop(next(iter(self.cache)))
            self.cache[url] = (time.monotonic() + 3600, data)
            return data

    def lookup(self, b, *, strict=False):
        key = self.hub.media.get("tmdb")
        if not key:
            raise Problem("尚未配置 TMDB 读取令牌")
        q = {"language": b.language}
        if b.id:
            path = f"{b.type}/{b.id}"
        else:
            if not re.fullmatch(
                r"[\w \-·，。！、：‘’（）&'.,!()]+", b.query.strip()
            ) or re.search(r"(?i)passkey|token|https?|magnet|cookie", b.query):
                raise Problem("只填写片名，请勿输入链接、凭据或发布名")
            path = "search/" + b.type
            q.update(query=b.query.strip(), include_adult="false")
            if b.year:
                q["year" if b.type == "movie" else "first_air_date_year"] = b.year
        data = self.load(
            "https://api.themoviedb.org/3/" + path + "?" + parse.urlencode(q), key
        )
        if (
            strict
            and not b.id
            and (
                data.get("total_pages", 1) > 1
                or len(data["results"]) > 8
                or data.get("total_results", 0) > len(data["results"])
            )
        ):
            return []
        result = []
        for x in [data] if b.id else data["results"][:8]:
            title = x.get("title") or x.get("name")
            if not title or type(x.get("id")) is not int or (b.id and x["id"] != b.id):
                continue
            poster = x.get("poster_path") or ""
            result.append(
                dict(
                    id=x["id"],
                    type=b.type,
                    title=str(title)[:180],
                    original=str(
                        x.get("original_title") or x.get("original_name") or ""
                    )[:180],
                    date=str(x.get("release_date") or x.get("first_air_date") or "")[
                        :10
                    ],
                    originalLanguage=str(x.get("original_language") or "")[:20],
                    regions=(
                        x.get("origin_country")
                        or [r["iso_3166_1"] for r in x.get("production_countries", [])]
                    )[:8],
                    genres=[g["name"] for g in x.get("genres", [])][:12],
                    rating=round(x["vote_average"], 1)
                    if x.get("vote_count")
                    and isinstance(x.get("vote_average"), (int, float))
                    and 0 < x["vote_average"] <= 10
                    else None,
                    background=x.get("backdrop_path")
                    if re.fullmatch(
                        r"/[a-zA-Z0-9_-]{1,100}\.jpg", x.get("backdrop_path") or ""
                    )
                    else "",
                    overview=str(x.get("overview") or "")[:2000],
                    poster=poster
                    if re.fullmatch(r"/[a-zA-Z0-9_-]{1,100}\.jpg", poster)
                    else "",
                    language=b.language,
                    source="TMDB",
                    updated=now(),
                )
            )
        return result

    def image(self, path, background=False):
        if not re.fullmatch(r"/[a-zA-Z0-9_-]{1,100}\.jpg", path):
            raise Problem("无有效海报")
        return self.load(
            "https://image.tmdb.org/t/p/" + ("w780" if background else "w342") + path
        )

    def movie(self, stage, video, options, emit):
        results = self.lookup(Lookup(object="movie", type="movie", id=options["id"]))
        if not results:
            raise Problem("电影 ID 无效")
        x = results[0]
        root = ET.Element("movie")
        for tag, val in {
            "title": x["title"],
            "originaltitle": x["original"],
            "year": x["date"][:4],
            "plot": x["overview"],
            "tmdbid": str(x["id"]),
        }.items():
            ET.SubElement(root, tag).text = val
        if options["images"] and x["poster"]:
            (stage / (video.stem + "-poster.jpg")).write_bytes(self.image(x["poster"]))
        (stage / (video.stem + ".nfo")).write_bytes(
            ET.tostring(root, encoding="utf-8", xml_declaration=True)
        )
        emit("TMDB · " + x["title"])


def owned(db, uid, obj):
    r = db.execute(
        """SELECT title,work,season FROM visible_records WHERE id=? AND owner=?
 UNION ALL SELECT title,work,season FROM subscriptions WHERE id=? AND owner=? AND status!='removed'""",
        (obj, uid, obj, uid),
    ).fetchone()
    if not r:
        fail(404, "MISSING", "未找到相应的订阅或下载记录")
    return r


def link(db, uid, obj):
    r = db.execute(
        "SELECT * FROM metadata_links WHERE owner=? AND object=?", (uid, obj)
    ).fetchone()
    return dict(r) if r else dict(current=None, previous=None, revision=1)


@router.get("/me/metadata/{obj}")
def read(obj: str, req: Request, store: Store):
    with store.transaction() as db:
        uid = actor(db, req)["id"]
        r = owned(db, uid, obj)
        row = link(db, uid, obj)
        return dict(
            title=r["title"],
            season=r["season"],
            current=json.loads(row["current"] or "null"),
            canUndo=bool(row["previous"]),
            revision=row["revision"],
            ready=bool(req.app.state.hub.media.get("tmdb")),
            history=history_for(db, uid, obj),
        )


def history_for(db, uid, obj):
    return [
        dict(r)
        for r in db.execute(
            "SELECT started,status,summary FROM maintenance_runs WHERE owner=? AND object=? AND kind='metadata' ORDER BY rowid DESC LIMIT 5",
            (uid, obj),
        )
    ]


class SeriesSearch(Body):
    query: str = Field(min_length=1, max_length=80)


@router.post("/me/series/search")
def series(b: SeriesSearch, req: Request, store: Store):
    with store.transaction() as db:
        user = actor(db, req)
    try:
        items = req.app.state.hub.library.lookup(
            Lookup(object="series", type="tv", query=b.query)
        )
    except Exception as exc:
        fail(
            422,
            "LOOKUP",
            str(exc) if isinstance(exc, Problem) else "TMDB 查询失败，请稍后重试",
        )
    with store.transaction(True) as db:
        current = actor(db, req)
        if (user["id"], user["epoch"]) != (current["id"], current["epoch"]):
            fail(409, "SESSION", "登录已变化，请重新查询")
        for item in items:
            key = token()
            db.execute(
                "INSERT INTO media_previews VALUES(?,?,?,?)",
                (
                    digest(key),
                    user["id"],
                    now() + 600,
                    encode(dict(series=True, epoch=user["epoch"], item=item)),
                ),
            )
            item["candidate"] = key
    return [
        dict(
            candidate=x["candidate"],
            id=x["id"],
            title=x["title"],
            original=x.get("original", ""),
            date=x.get("date", ""),
            poster=bool(x.get("poster")),
        )
        for x in items
    ]


@router.post("/me/metadata/search")
def search(b: Lookup, req: Request, store: Store):
    with store.transaction(True) as db:
        u = actor(db, req)
        r = owned(db, u["id"], b.object)
        version = link(db, u["id"], b.object)["revision"]
        rid = start_run(db, u["id"], "metadata", b.object, r["title"] + " · 查询资料")
    try:
        items = req.app.state.hub.library.lookup(b)
    except Exception as e:
        msg = str(e) if isinstance(e, Problem) else "TMDB 返回格式异常"
        with store.transaction(True) as db:
            finish(db, rid, "failed", msg)
        fail(422, "LOOKUP", msg)
    with store.transaction(True) as db:
        finish(
            db,
            rid,
            "success" if items else "skipped",
            f"找到 {len(items)} 条候选，未修改原记录",
        )
        for item in items:
            key = token()
            db.execute(
                "INSERT INTO media_previews VALUES(?,?,?,?)",
                (
                    digest(key),
                    u["id"],
                    now() + 600,
                    encode(
                        dict(
                            object=b.object,
                            item=item,
                            epoch=u["epoch"],
                            revision=version,
                        )
                    ),
                ),
            )
            item["candidate"] = key
    return [
        dict(
            candidate=x["candidate"],
            id=x["id"],
            title=x["title"],
            original=x.get("original", ""),
            date=x.get("date", ""),
            poster=bool(x.get("poster")),
            type=x["type"],
        )
        for x in items
    ]


@router.get("/me/metadata/{obj}/candidate")
def candidate_detail(obj: str, candidate: str, req: Request, store: Store):
    with store.transaction() as db:
        user = actor(db, req)
        owned(db, user["id"], obj)
        row = db.execute(
            "SELECT body FROM media_previews WHERE id=? AND owner=? AND expires>?",
            (digest(candidate), user["id"], now()),
        ).fetchone()
        data = json.loads(row[0]) if row else {}
        if (
            data.get("object") != obj
            or data.get("epoch") != user["epoch"]
            or data.get("revision") != link(db, user["id"], obj)["revision"]
        ):
            fail(409, "PREVIEW", "候选已失效，请重新查询")
        return data["item"]


@router.post("/me/metadata")
def save(b: Bind, req: Request, store: Store):
    with store.transaction(True) as db:
        u = actor(db, req)
        r = owned(db, u["id"], b.object)
        old = link(db, u["id"], b.object)
        revision(req, old)
        previous = old["current"] or "null"
        value = None
        if b.action == "bind":
            row = db.execute(
                "DELETE FROM media_previews WHERE id=? AND owner=? AND expires>? RETURNING body",
                (digest(b.candidate or ""), u["id"], now()),
            ).fetchone()
            data = json.loads(row[0]) if row else {}
            if (
                data.get("object") != b.object
                or data.get("epoch") != u["epoch"]
                or data.get("revision") != old["revision"]
            ):
                fail(409, "PREVIEW", "候选已失效，请重新查询")
            value = encode(data["item"])
        elif b.action == "undo":
            if not old["previous"]:
                fail(409, "STALE", "没有可撤销的变更")
            value, previous = old["previous"], None
        db.execute(
            "INSERT OR REPLACE INTO metadata_links VALUES(?,?,?,?,?)",
            (u["id"], b.object, value, previous, old["revision"] + 1),
        )
        rid = start_run(db, u["id"], "metadata", b.object, r["title"] + " · 影视资料")
        finish(
            db,
            rid,
            "success",
            {"bind": "已锁定资料", "undo": "已撤销上次更改", "clear": "已恢复原始显示"}[
                b.action
            ],
        )
    return {"ok": True}


@router.get("/me/poster/{obj}")
def poster(
    obj: str, req: Request, store: Store, candidate: str = "", background: bool = False
):
    with store.transaction() as db:
        u = actor(db, req)
        if obj != "series" or not candidate:
            owned(db, u["id"], obj)
        if candidate:
            row = db.execute(
                "SELECT body FROM media_previews WHERE id=? AND owner=? AND expires>?",
                (digest(candidate), u["id"], now()),
            ).fetchone()
            data = json.loads(row[0]) if row else {}
            item = (
                data.get("item")
                if (
                    data.get("object") == obj
                    or (obj == "series" and data.get("series"))
                )
                and data.get("epoch") == u["epoch"]
                else None
            )
        else:
            item = json.loads(link(db, u["id"], obj)["current"] or "null")
    image_key = "background" if background else "poster"
    if item and item.get(image_key) and req.app.state.hub.media.get("tmdb"):
        try:
            return Response(
                req.app.state.hub.library.image(item[image_key], background),
                media_type="image/jpeg",
            )
        except Problem:
            pass
    fail(404, "POSTER", "暂无海报")


class Policy(Body):
    enabled: bool = False
    language: Literal["zh-CN", "zh-TW", "en-US"] = "zh-CN"
    scope: Literal["records", "subscriptions", "both"] = "subscriptions"
    minutes: int = Field(default=60, ge=15, le=1440)


def discover(db, p, cfg, hub):
    from .media_core import enqueue

    uid = p["scope"]
    for collection in ("subscriptions", "records"):
        if cfg["scope"] not in (collection, "both"):
            continue
        clause = (
            " AND status!='removed'"
            if collection == "subscriptions"
            else " AND cleaned IS NULL AND hidden_at IS NULL"
        )
        for row in db.execute(
            "SELECT id,title,work,season FROM "
            + collection
            + " WHERE owner=? AND created>=?"
            + clause,
            (uid, p["since"]),
        ):
            tmdb = hub.media["tmdb_ids"].get(row["work"])
            if (
                not tmdb
                or not row["work"].partition(":")[2]
                or db.execute(
                    "SELECT 1 FROM metadata_links WHERE owner=? AND object=?",
                    (uid, row["id"]),
                ).fetchone()
            ):
                continue
            if db.execute(
                "INSERT OR IGNORE INTO media_seen VALUES(?,?,?,?)",
                (uid, "metadata", row["id"], now()),
            ).rowcount:
                enqueue(
                    db,
                    p,
                    row["id"],
                    "lookup",
                    dict(
                        title=row["title"],
                        work=row["work"],
                        id=tmdb,
                        language=cfg["language"],
                        type="tv" if row["season"] else "movie",
                    ),
                )


def execute(store, hub, p, q, d):
    from .media_core import current

    obj = q["object"]
    uid = p["scope"]
    result = hub.library.lookup(
        Lookup(object=obj, type=d["type"], id=d["id"], language=d["language"])
    )
    if not result:
        raise Problem("指定 TMDB ID 不可用，请手动核对")
    with store.transaction(True) as db:
        current(db, p)
        row = owned(db, uid, obj)
        if (
            row["work"] != d["work"]
            or not db.execute(
                "INSERT OR IGNORE INTO metadata_links VALUES(?,?,?,NULL,2)",
                (uid, obj, encode(result[0])),
            ).rowcount
        ):
            return "skipped", "已保留手动关联"
    return "success", "已按可信 TMDB ID 补全资料"


@router.post("/admin/metadata/{action}")
def diagnostics(action: Literal["api", "image", "clear"], req: Request, store: Store):
    lib = req.app.state.hub.library
    with store.transaction(True) as db:
        actor(db, req, True)
        rid = start_run(
            db,
            "",
            "scrape",
            "tmdb",
            {"api": "测试资料服务", "image": "测试海报", "clear": "清除资料缓存"}[
                action
            ],
        )
    try:
        if action == "clear":
            with lib.lock:
                lib.cache.clear()
            msg = "已清除资料与图片缓存，保留关联"
        else:
            item = lib.lookup(Lookup(object="sample", type="movie", id=550))
            if not item:
                raise Problem("未找到测试条目")
            msg = "TMDB 测试条目可用"
            if action == "image":
                lib.image(item[0]["poster"])
                msg = "测试海报可用"
    except Exception as e:
        msg = str(e) if isinstance(e, Problem) else "公开测试条目读取失败"
        with store.transaction(True) as db:
            finish(db, rid, "failed", msg)
        fail(422, "TEST", msg)
    with store.transaction(True) as db:
        finish(db, rid, "success", msg)
    return {"summary": msg}
