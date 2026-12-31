"""Explicit admin-only discovery. External tasks never acquire a download or removal claim."""

import json
import re
from pathlib import PurePosixPath as Path

from .common import digest, now
from .legacy.clients import Problem
from .legacy.subtitles import match, media, storage
from .media_core import current, encode, enqueue


def account(hub, uid):
    return uid and uid == hub.media.get("external_owner")


def check(hub, uid, cfg):
    if not account(hub, uid):
        raise Problem("未授权外部字幕监听")
    if not (cfg["tag"].strip() or cfg["category"].strip()):
        raise Problem("请填写外部标签或分类")
    root = Path(hub.media.get("external_root", ""))
    remote = storage.mapping()[1]
    if not root.is_absolute() or ".." in root.parts or not root.is_relative_to(remote):
        raise Problem("外部路径不在字幕专用映射内")
    for part in [hub.path, hub.maintenance.get("refill_directory")]:
        if part and (root.is_relative_to(part) or Path(part).is_relative_to(root)):
            raise Problem("外部路径不能与下载或补种目录重叠")
    return root


def selected(row, root, cfg):
    tags = [t.strip() for t in row.get("tags", "").split(",")]
    path = Path(row.get("save_path", ""))
    return (
        path.is_relative_to(root)
        and ".." not in path.parts
        and not row.get("auto_tmm")
        and not any(t.startswith(("colafollow-", "cola-")) for t in tags)
        and (not cfg["tag"] or cfg["tag"] in tags)
        and (not cfg["category"] or cfg["category"] == row.get("category"))
        and row.get("state")
        in ("uploading", "stalledUP", "pausedUP", "forcedUP", "stoppedUP", "queuedUP")
        and row.get("progress") == 1
        and type(row.get("added_on")) is int
    )


def candidate(hub, row, f, cfg):
    name = f.get("name", "")
    file = Path(name)
    if (
        file.is_absolute()
        or "\\" in name
        or file.suffix.lower() not in media.VIDEO
        or any(x.startswith(".") for x in file.parts)
        or re.search(r"(?i)\bsample\b", name)
        or type(f.get("size")) is not int
        or f["size"] <= 0
        or type(f.get("index")) is not int
        or f.get("priority") not in (1, 4, 6, 7)
        or f.get("progress") != 1
    ):
        return
    v = match.metadata(file.name, {})
    kind = (
        "documentary"
        if re.search("纪录片|记录片|documentary", row["save_path"] + name, re.I)
        else "tv"
        if v["episode"]
        else "movie"
    )
    if kind not in cfg["types"]:
        return
    return dict(
        external=True,
        client=hub.client,
        path=row["save_path"],
        file=name,
        size=f["size"],
        index=f["index"],
        added=row["added_on"],
        hash=row["hash"],
        tag=cfg["tag"],
        category=cfg["category"],
        types=cfg["types"],
        title=v["title"],
        season=v["season"] or 0,
        episode=v["episode"] or 0,
    )


def scan(store, hub, p):
    cfg = json.loads(p["policy"])
    uid = p["scope"]
    root = check(hub, uid, cfg)
    with store.transaction() as db:
        excluded = {
            r[0]
            for r in db.execute(
                "SELECT hash FROM operations UNION SELECT hash FROM seeds"
            )
        }
        known = {
            r[0]
            for r in db.execute(
                "SELECT record FROM subtitle_tasks WHERE owner=?", (uid,)
            )
        }
    found = []
    for row in hub.qb.seeding_rows():
        if any(
            row.get(k) in excluded for k in ("hash", "infohash_v1", "infohash_v2")
        ) or not selected(row, root, cfg):
            continue
        for f in hub.qb.files(row["hash"]):
            obj = candidate(hub, row, f, cfg)
            if obj:
                found.append(obj)
    n = 0
    with store.transaction(True) as db:
        current(db, p)
        db.execute("DELETE FROM external_videos WHERE owner=?", (uid,))
        for obj in found:
            rid = "ext-" + digest(
                encode(
                    [
                        uid,
                        obj["client"],
                        obj["hash"],
                        obj["added"],
                        obj["path"],
                        obj["file"],
                        obj["size"],
                        obj["index"],
                    ]
                )
            )
            db.execute(
                "INSERT OR IGNORE INTO external_videos VALUES(?,?,?,?,?,?,?,?)",
                (
                    uid,
                    rid,
                    obj["title"],
                    obj["season"],
                    obj["episode"],
                    obj["file"],
                    encode(obj),
                    now(),
                ),
            )
            if rid not in known and enqueue(
                db, p, rid, "supplement", dict(operation=rid, title=obj["title"])
            ):
                n += 1
    return ("success" if n else "skipped"), f"核对 {len(found)} 个外部视频，新增 {n} 项"


def locate(hub, r, obj):
    root = check(hub, r["owner"], obj)
    row = hub.qb.find(obj["hash"])
    if not row or not selected(row, root, obj):
        raise Problem("外部任务状态或筛选条件已变化")
    files = hub.qb.files(obj["hash"])
    if not any(candidate(hub, row, f, obj) == obj for f in files):
        raise Problem("外部文件归属已变化")
    return (
        str(Path(obj["path"]) / obj["file"]),
        obj["size"],
        {Path(f["name"]).name.casefold() for f in files},
    )
