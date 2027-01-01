"""Verify a single v2-owned physical object. No paths from HTTP clients."""

import hashlib
import json
import os
import re
import stat
from pathlib import Path, PurePosixPath
from urllib.parse import urlencode

from . import packs
from .common import now
from .legacy import pack_meta
from .legacy.clients import Problem, valid_path
from .legacy.seeding import inventory
from .legacy.source_audit import read_manifest, verify_trackers
from .protection import settings
from .sites import registry, snapshot


def require(ok, reason):
    if not ok:
        raise Problem(reason)


def root(hub, seed):
    m = hub.maintenance
    require(hub.qb and hub.client, "未连接原下载器")
    base = valid_path(m.get("refill_directory", "") if seed else hub.path)
    require(base != "/" and str(PurePosixPath(base)) == base, "请配置独立目录")
    if seed:
        a, b = PurePosixPath(base), PurePosixPath(hub.path)
        require(
            a != b and a not in b.parents and b not in a.parents,
            "补种与个人下载目录不能重叠",
        )
    local = Path(m.get("refill_mount" if seed else "media_mount", ""))
    require(
        local.is_absolute()
        and local != Path("/")
        and local.resolve(strict=True) == local
        and local.is_dir(),
        "无法确认独立挂载",
    )
    if seed and m.get("media_mount"):
        media = Path(m["media_mount"]).resolve()
        require(
            media != local
            and local not in media.parents
            and media not in local.parents,
            "补种和个人挂载不能重叠",
        )
    marker = local / ".cola2-volume"
    volume = m.get("refill_volume" if seed else "media_volume")
    require(
        volume
        and not marker.is_symlink()
        and marker.is_file()
        and marker.stat().st_size < 256
        and marker.read_text().strip() == volume,
        "卷标记不匹配",
    )
    return base, local


def directory(hub, obj, seed):
    base, local = root(hub, seed)
    proof = json.loads(obj["proof"])
    suffix = proof.get("folder", "")
    if suffix:
        require(
            not seed
            and suffix.startswith("/")
            and all(
                part
                and not part.startswith(".")
                and part.isprintable()
                and chr(92) not in part
                for part in suffix[1:].split("/")
            ),
            "目录预设无效",
        )
        base += suffix
        for part in suffix[1:].split("/"):
            child = local / part
            require(
                not child.is_symlink()
                and child.is_dir()
                and child.stat().st_dev == local.stat().st_dev,
                "目录映射或挂载已变化",
            )
            local = child
    require(
        re.fullmatch("[A-Za-z0-9_-]{43}", obj["id"])
        and obj["client"] == hub.client
        and json.loads(obj["proof"])["path"] == base + "/" + obj["id"],
        "原实例或目录映射已变化",
    )
    path = local / obj["id"]
    require(
        not path.is_symlink()
        and (
            not path.exists()
            or path.is_dir()
            and path.stat().st_dev == local.stat().st_dev
        ),
        "非独立同卷目录",
    )
    return path


def space(hub, seed):
    _, local = root(hub, seed)
    st = os.statvfs(local)
    return st.f_bavail * st.f_frsize


def available(hub):
    base, _ = root(hub, True)
    hub.qb.login()
    raw = hub.qb.call("app/getFreeSpaceAtPath?" + urlencode({"path": base})).strip()
    require(re.fullmatch(rb"[0-9]{1,20}", raw), "无法确认补种空间")
    return min(int(raw), space(hub, True))


def stamp(st):
    require(stat.S_ISREG(st.st_mode) and st.st_nlink == 1, "文件非独占或含链接")
    return [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns]


def fingerprint(path):
    require(not path.is_symlink() and path.is_file(), "原视频缺失或路径异常")
    return stamp(path.lstat())


def verify_bytes(folder, entries, info):
    # Hash the exact concatenation in metainfo order. Missing boundary bytes are not guessed.
    require(
        b"file tree" not in info, "清理程序尚不能逐块复核 v2 文件，已保留原任务和文件"
    )
    length = info[b"piece length"]
    pieces = info[b"pieces"]
    processed = 0
    block = hashlib.sha1()
    marks = {}
    skipping = False
    for f in entries:
        name = f["name"]
        require(
            Path(name).name == name
            and name not in ("", ".", "..")
            and name not in marks,
            "暂不支持嵌套或同名文件",
        )
        file = folder / name
        if not f["selected"]:
            require(
                (skipping or processed % length == 0) and not file.exists(),
                "缺少跨文件分块证据，保留合集",
            )
            skipping = True
            processed += f["size"]
            continue
        require(not skipping or processed % length == 0, "缺少跨文件分块证据，保留合集")
        skipping = False
        mark = fingerprint(file)
        require(
            mark[2] == f["size"] and mark[0] == folder.stat().st_dev,
            "文件大小或磁盘已变化",
        )
        with os.fdopen(os.open(file, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
            require(mark == stamp(os.fstat(stream.fileno())), "原文件已变化")
            remaining = f["size"]
            while remaining:
                amount = min(1024 * 1024, length - processed % length, remaining)
                data = stream.read(amount)
                require(len(data) == amount, "文件不完整")
                block.update(data)
                processed += amount
                remaining -= amount
                if not processed % length:
                    i = 20 * (processed // length)
                    require(block.digest() == pieces[i - 20 : i], "文件分块不匹配")
                    block = hashlib.sha1()
        require(fingerprint(file) == mark, "文件核验期间发生变化")
        marks[name] = mark
    if not skipping and processed % length:
        require(block.digest() == pieces[-20:], "尾部分块不匹配")
    require(set(os.listdir(folder)) == set(marks), "目录含未授权文件，停止清理")
    return marks


def other_tasks(rows, key, path):
    for t in rows:
        if t.get("hash") == key:
            continue
        other = t.get("content_path") or t.get("save_path")
        require(
            other and other.startswith("/") and ".." not in other.split("/"),
            "无法核对其他任务目录",
        )
        a, b = PurePosixPath(other), PurePosixPath(path)
        require(
            a != b and a not in b.parents and b not in a.parents, "目录与其他任务重叠"
        )


def live_context(db):
    pending = [
        r[0]
        for r in db.execute("""SELECT hash FROM operations WHERE phase='cleaning'
            UNION SELECT hash FROM seeds WHERE state='removing'""")
    ]
    return snapshot(db), settings(db), sorted(pending)


def inspect(hub, obj, context, episode=None, hours=0, detached=None):
    seed = episode is None
    p = json.loads(obj["proof"])
    key = obj["hash"]
    require(hub.maintenance.get("allow_cleanup") is True, "尚未授权文件清理")
    folder = directory(hub, obj, seed)
    require(
        p["hr"] == 0 and hub.sites.get(p["site"], {}).get("clear_hr") is True,
        "保种义务未确认",
    )
    require(
        re.fullmatch("[0-9a-f]{40}", key)
        and p.get("added")
        and p.get("version") == hub.version,
        "原任务身份或站点授权已变化",
    )
    pack = bool(p.get("layout"))
    if pack:
        require(
            hub.maintenance.get("allow_unlink") is True and os.access(folder, os.W_OK),
            "合集未授权同卷写入",
        )
    rows, plan, pending = context
    reg = registry(rows).sites
    tasks = hub.qb.seeding_rows()
    other_tasks(tasks, key, p["path"])
    if detached:
        require(
            pack and not hub.qb.find(key) and detached["hours"] >= hours * 3600,
            "已脱离合集的状态或做种时长不满足",
        )
        name = next((f["dest"] for f in p["layout"] if f["episode"] == episode), None)
        require(
            name in detached["marks"]
            and fingerprint(folder / name) == detached["marks"][name],
            "脱离后原视频已变化",
        )
        return {**detached, "names": [name], "detached": True}
    row = packs.owned(hub, obj, p)
    require(
        row.get("auto_tmm") is False
        and row.get("progress") == 1
        and row.get("amount_left") == 0
        and row.get("state")
        in ("uploading", "stalledUP", "forcedUP", "pausedUP", "stoppedUP", "queuedUP"),
        "原任务未完成或正在变更",
    )
    require(
        type(row.get("seeding_time")) is int and row["seeding_time"] >= hours * 3600,
        "最低做种时长未满足",
    )
    require(
        row.get("completion_on") == obj["completed"] and 0 < obj["completed"] <= now(),
        "完成时间待核实",
    )
    stats, sites, _ = inventory(
        hub.qb, exclude=pending, target=key, registry=reg, rows=tasks
    )
    require(sites == {p["site"]}, "原 Tracker 不匹配或涉及多站")
    require(
        all(stats[s]["healthy"] >= plan["minimum"] for s in sites),
        "扣除待移除任务后低于做种下限",
    )
    raw = hub.qb.call("torrents/export?hash=" + key)
    report = read_manifest(raw, 1)
    require(report["hash"] == key, "原种子身份不符")
    verify_trackers(raw, p["site"], reg)
    files = hub.qb.files(key)
    if pack:
        progress = packs.mapped(p, files)[0]
        require(episode in progress and min(progress.values()) == 1, "选集尚未全部完成")
    elif not seed:
        require(
            len(files) == 1
            and report["files"][0]["role"] == "视频"
            and files[0]["name"] == p["file"]
            and files[0]["size"] == p["size"],
            "不是独立托管正片",
        )
    entries = []
    names = []
    require(len(files) == report["count"], "实际文件清单不符")
    for f in report["files"]:
        original = f["path"]
        entry = next((v for v in p.get("layout", []) if v["name"] == original), None)
        require(not pack or entry, "原种子清单已变化")
        selected = not pack or entry["episode"] in p["selected"]
        name = entry["dest"] if pack and selected else original
        if selected:
            require(
                any(
                    t["name"] == name
                    and t["size"] == f["size"]
                    and t["progress"] == 1
                    and t["priority"] > 0
                    for t in files
                ),
                "文件进度、名称或大小不符",
            )
            if not pack or entry["episode"] == episode:
                names.append(name)
        entries.append(dict(name=name, size=f["size"], selected=selected))
    require(names and (seed or len(names) == 1), "未找到目标视频")
    marks = verify_bytes(folder, entries, pack_meta._decode(raw)[b"info"])
    # The full hash pass can take minutes. Refresh external status before reserving.
    fresh = hub.qb.seeding_rows()
    other_tasks(fresh, key, p["path"])
    current, affected, _ = inventory(
        hub.qb, exclude=pending, target=key, registry=reg, rows=fresh
    )
    require(
        affected == sites
        and all(current[s]["healthy"] >= plan["minimum"] for s in sites),
        "做种下限或 Tracker 已变化",
    )
    confirmed = packs.owned(hub, obj, p)
    require(
        all(
            row.get(k) == confirmed.get(k)
            for k in ("progress", "completion_on", "amount_left", "auto_tmm")
        )
        and confirmed.get("state")
        in ("uploading", "stalledUP", "forcedUP", "pausedUP", "stoppedUP", "queuedUP")
        and confirmed["seeding_time"] >= hours * 3600
        and hub.qb.files(key) == files,
        "下载器状态或文件已变化",
    )
    return dict(
        names=names,
        marks=marks,
        hours=confirmed["seeding_time"],
        pack=pack,
        detached=False,
        healthy_after=current[p["site"]]["healthy"],
    )


def remove(hub, obj, snap, seed):
    # Called only after a durable pending reservation. Never called by recovery.
    key = obj["hash"]
    folder = directory(hub, obj, seed)
    for name in snap["names"]:
        require(fingerprint(folder / name) == snap["marks"][name], "原文件已变化")
    if snap.get("reclaim"):
        require(set(os.listdir(folder)) == set(snap["names"]), "目录内容变化，停止回收")
    if not snap["detached"]:
        packs.owned(hub, obj, json.loads(obj["proof"]))
        hub.qb.call(
            "torrents/delete",
            urlencode(
                {"hashes": key, "deleteFiles": "false" if snap["pack"] else "true"}
            ).encode(),
            "application/x-www-form-urlencoded",
        )
    if snap["pack"]:

        def detached():
            require(not hub.qb.find(key), "整包停止做种回执待确认")

        packs.wait_for(detached)
        other_tasks(hub.qb.seeding_rows(), key, json.loads(obj["proof"])["path"])
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if snap.get("reclaim"):
                require(
                    set(os.listdir(fd)) == set(snap["names"]), "目录内容变化，停止回收"
                )
            for name in snap["names"]:
                require(
                    stamp(os.stat(name, dir_fd=fd, follow_symlinks=False))
                    == snap["marks"][name],
                    "视频发生变化",
                )
                os.unlink(name, dir_fd=fd)
        finally:
            os.close(fd)
