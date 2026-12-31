"""Explicit fnOS Media authorization. No system or media DB is mounted."""

import json
import re
import time
from pathlib import Path
from xml.etree import ElementTree

from ..clients import Problem
from .engine import media

ITEM_TYPES = ("Movie", "TV", "Video")


def library(client, path):
    try:
        matches = {
            row["guid"]
            for row in client.list()
            if any(
                path == Path(p) or Path(p) in path.parents
                for p in row.get("dir_list") or []
                if p and Path(p).is_absolute()
            )
        }
    except Exception:
        raise Problem("无法读取飞牛影视媒体库，请检查服务地址和账号权限") from None
    if len(matches) != 1 or not re.fullmatch(
        r"[a-zA-Z0-9_-]{8,64}", next(iter(matches))
    ):
        raise Problem("无法按完整路径唯一匹配飞牛影视媒体库，请核对账号权限和目录")
    return matches.pop()


def _paths(data):
    if isinstance(data, list):
        for row in data:
            yield from _paths(row)
    elif isinstance(data, dict):
        for key, value in data.items():
            if key in ("path", "file_path", "media_path") and isinstance(value, str):
                yield value
            elif isinstance(value, (dict, list)):
                yield from _paths(value)


def _read(client, endpoint, body=None):
    response = media._request(
        "GET" if body is None else "POST", media.API + endpoint, client.token, body=body
    )
    if response.get("code") != 0:
        raise Problem("飞牛影视条目查询失败，请检查授权和版本")
    return response.get("data") or {}


def lookup(client, lib, wanted, cancelled=None, *, episode=None):
    # A TV item lists paths for the whole series. Only an Episode can
    # acknowledge an individual season/episode in the import pipeline.
    types = ("Episode",) if episode is not None else ITEM_TYPES
    matches = {path: set() for path in wanted}
    ambiguous = set()
    seen = set()
    # API versions differ. Never fall back to a title or filename match.
    for page in range(1, 101):
        data = _read(
            client,
            "/item/list",
            {
                "ancestor_guid": lib,
                "page": page,
                "page_size": 100,
                "tags": {"type": list(types)},
                "sort_column": "create_time",
                "sort_type": "DESC",
            },
        )
        rows = data.get("list") or []
        for row in rows:
            if cancelled is not None and cancelled.is_set():
                raise Problem("已停止")
            guid = row.get("guid", "")
            if not re.fullmatch(r"[a-zA-Z0-9_-]{8,64}", guid) or guid in seen:
                raise Problem("飞牛影视条目识别失败或分页重复，请重试")
            seen.add(guid)
            # Some servers return Directory rows listing their children's
            # physical paths too. Never edit those as if they were films.
            if episode is not None:
                if (
                    row.get("type") != "Episode"
                    or (row.get("season_number"), row.get("episode_number")) != episode
                ):
                    continue
            elif row.get("type") and row["type"] not in types:
                continue
            # The catalog may only expose a directory. File rows bind each
            # physical path to the canonical item used for editing.
            files = _read(client, "/media/itemfile/" + guid)
            paths = set(_paths(files))
            if episode is not None:
                if not isinstance(files, list) or len(files) != 1 or len(paths) != 1:
                    continue
                entry = files[0]
                if (
                    entry.get("item_guid") != guid
                    or (entry.get("season_number"), entry.get("episode_number"))
                    != episode
                ):
                    continue
            if not paths:
                paths = set(_paths(row)) or set(_paths(_read(client, "/item/" + guid)))
            if len(paths) > 1:
                ambiguous.add(guid)
            for path in paths.intersection(matches):
                matches[path].add(guid)
        total = data.get("total")
        if total is not None:
            if len(seen) >= int(total):
                break
            if not rows:
                raise Problem("飞牛影视分页不完整，已停止同步")
        elif len(rows) < 100:
            break
    else:
        raise Problem("飞牛影视条目过多，未完成唯一性检查")
    for ids in matches.values():
        if ids & ambiguous:
            ids.clear()
    return matches


def synchronize(client, host, items, backups, emit, cancelled):
    lib = library(client, host)
    client.scan(lib)
    time.sleep(2)
    matches = lookup(client, lib, items, cancelled)
    saved = 0
    for path, (nfo, poster) in items.items():
        if cancelled.is_set():
            break
        if len(matches[path]) != 1:
            emit("未同步，未找到唯一的完整路径 · " + Path(path).name)
            continue
        guid = next(iter(matches[path]))
        if sum(guid in ids for ids in matches.values()) != 1:
            emit("未同步，多文件对应同一条目 · " + Path(path).name)
            continue
        doc = ElementTree.fromstring(nfo)
        title, plot = doc.findtext("title"), doc.findtext("plot")
        if not title:
            continue
        detail = client.get_edit_detail(guid)
        if not detail or detail.get("item_guid", guid) != guid:
            continue
        updates = {"title": title}
        if plot:
            updates["overview"] = plot
        backups.mkdir(mode=0o700, exist_ok=True)
        (backups / f"{guid}-{time.time_ns()}.json").write_text(
            json.dumps(
                {k: detail.get(k) for k in ("title", "overview", "posters")},
                ensure_ascii=False,
            )
        )
        if poster:
            updates["posters"] = client.upload_image(poster)
        client.save_edit_detail({**detail, **updates, "item_guid": guid})
        time.sleep(1)
        check = client.get_edit_detail(guid)
        if any(check.get(k) != v for k, v in updates.items()):
            emit("飞牛回读不一致 · " + Path(path).name)
            continue
        if poster:
            emit("海报上传及回读通过 · " + Path(path).name)
        saved += 1
    emit(f"飞牛影视回读通过 {saved} / {len(items)}")
    if saved != len(items):
        raise Problem("有条目未同步，待入库后可单独重试同步")
