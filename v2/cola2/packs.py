"""Stopped qB staging, exact file proofs and per-episode progress."""

import json
import time
from pathlib import PurePosixPath

from .legacy import pack_meta
from .legacy.clients import Problem, standard_video_name

STOPPED = ("stoppedDL", "pausedDL")
ERRORS = (
    Problem,
    OSError,
    ValueError,
    TypeError,
    AttributeError,
    KeyError,
    IndexError,
    OverflowError,
)


def destination(title, season, episode, name):
    return pack_meta._component(
        standard_video_name(title, season, episode, PurePosixPath(name).suffix)
    )


def named_layout(entries, title, season):
    paths = {entry["name"].split("/")[0].casefold() for entry in entries}
    result = []
    for entry in entries:
        name = entry["name"]
        dest = (
            destination(title, season, entry["episode"], name)
            if entry["episode"]
            else name
        )
        if dest != name and dest.casefold() in paths:
            raise Problem("统一文件名存在冲突")
        paths.add(dest.casefold())
        result.append(dict(entry, dest=dest))
    return result


def shape(report, item, site, season):
    files = report["files"]
    if len(files) > 2000 or any(
        f["role"] not in ("视频", "辅助", "样片") or not f["size"] for f in files
    ):
        raise Problem("合集含分卷、异常文件或无法核对的季号")
    videos = [f for f in files if f["role"] == "视频"]
    if not videos or any(not f["episode"] for f in videos):
        raise Problem("合集正片缺少可核对的集号")
    numbers = sorted(f["episode"] for f in videos)
    if len(set(numbers)) != len(numbers) or (
        item["episodes"] and numbers != item["episodes"]
    ):
        raise Problem("正片文件与声明集号不一致")
    if site["packs"] == "off" or item["spec"]["kind"] == "movie":
        raise Problem("此站点未开启合集")
    partial = (
        site["packs"] == "partial" and type(report["hr"]) is int and report["hr"] == 0
    )
    if not partial and len(videos) != len(files):
        raise Problem("本站或保种规则不允许跳过非正片文件")
    if len(numbers) > 1000:
        raise Problem("单份合集最多核验 1000 集")
    label = item["work"].partition(":")[2]
    layout = named_layout(
        [dict(name=f["path"], size=f["size"], episode=f["episode"]) for f in files],
        label,
        season,
    )
    return dict(layout=layout, partial=partial, episodes=numbers)


def matches_task(row, op, proof):
    if row.get("hash") != op["hash"]:
        return False
    ids = proof.get("hashes")
    if not ids:
        return True
    return row.get("infohash_v2") == ids[0] and (row.get("infohash_v1") or "") == (
        ids[2] if len(ids) == 3 else ""
    )


def owned(hub, op, proof, stopped=False):
    if not hub.qb or hub.client != op["client"]:
        raise Problem("下载器实例不匹配")
    row = hub.qb.find(op["hash"])
    if (
        not row
        or not matches_task(row, op, proof)
        or proof["tag"] not in [t.strip() for t in row.get("tags", "").split(",")]
        or row.get("save_path", "").rstrip("/") != proof["path"]
        or row.get("auto_tmm")
        or (proof.get("added") is not None and proof["added"] != row.get("added_on"))
        or (stopped and row.get("state") not in STOPPED)
    ):
        raise Problem("任务状态、标签或目录不匹配")
    return row


def wait_for(read):
    for i in range(30):
        try:
            return read()
        except Problem:
            if i == 29:
                raise
            time.sleep(0.1)


def mapped(proof, files, final=True):
    entries = proof["layout"]
    if len(files) != len(entries):
        raise Problem("合集文件数变化")
    by_index = {f["index"]: f for f in files}
    if len(by_index) != len(files):
        raise Problem("文件索引冲突")
    result = {}
    skip = []
    renames = []
    for f in entries:
        row = by_index.get(f["index"])
        if not row or type(row["index"]) is not int or row["size"] != f["size"]:
            raise Problem("文件索引或大小不符")
        path = "/".join(pack_meta._qb_path(row["name"]))
        if path not in (f["name"], f["dest"]):
            raise Problem("文件路径不符")
        priority = row.get("priority")
        progress = row.get("progress")
        if (
            type(priority) is not int
            or priority not in (0, 1, 4, 6, 7)
            or type(progress) not in (int, float)
            or not 0 <= progress <= 1
        ):
            raise Problem("无法核对文件优先级或进度")
        if f["episode"] in proof["selected"]:
            if not priority or ".unwanted" in row["name"].split("/"):
                raise Problem("已选正片被禁用")
            if path != f["dest"]:
                renames.append((row["name"], f["dest"]))
            result[f["episode"]] = progress
        elif priority:
            skip.append(f["index"])
    if sorted(result) != proof["selected"] or final and (skip or renames):
        raise Problem("实际选集或统一文件名不符")
    return result, skip, renames


def configure(store, hub, op, proof):
    """Only change a stopped, never-started task. Pin indices before the first mutation."""

    def read():
        row = owned(hub, op, proof, True)
        if any(
            row.get(k) != 0 for k in ("downloaded", "completed", "uploaded", "progress")
        ):
            raise Problem("候选已传输，停止配置")
        return row, hub.qb.files(op["hash"])

    row, files = wait_for(read)
    if (
        type(row.get("added_on")) is not int
        or abs(row["added_on"] - proof["sent"]) > 120
    ):
        raise Problem("任务添加时间不符")
    if "added" not in proof:
        proof["added"] = row["added_on"]
        if proof.get("layout"):
            entries = pack_meta.match_files(proof["layout"], files)
            for f in entries:
                f["name"] = "/".join(pack_meta._qb_path(f["name"]))
            proof["layout"] = entries
        with store.transaction(True) as db:
            db.execute(
                "UPDATE operations SET proof=? WHERE id=?",
                (json.dumps(proof), op["id"]),
            )
            for f in proof.get("layout", []):
                db.execute(
                    "UPDATE parts SET file_index=? WHERE operation=? AND episode=?",
                    (f["index"], op["id"], f["episode"]),
                )
    if not proof.get("layout"):
        if proof.get("originalFile"):

            def single():
                _, actual = read()
                if (
                    len(actual) != 1
                    or actual[0].get("index") != 0
                    or actual[0].get("size") != proof["size"]
                    or actual[0].get("priority") not in (1, 4, 6, 7)
                    or actual[0].get("progress") != 0
                ):
                    raise Problem("单集文件状态变化")
                return actual[0]["name"]

            name = single()
            if name != proof["file"]:
                if name != proof["originalFile"]:
                    raise Problem("单集原始文件名不符")
                hub.qb.rename_file(op["hash"], name, proof["file"])

                def confirmed():
                    if single() != proof["file"]:
                        raise Problem("单集统一命名未确认")
                    return True

                wait_for(confirmed)
            return
        if (
            len(files) != 1
            or files[0]["name"] != proof["file"]
            or files[0]["size"] != proof["size"]
            or files[0]["index"] != 0
            or not files[0].get("priority")
        ):
            raise Problem("替换任务文件不符")
        return
    _, skip, renames = mapped(proof, files, False)
    if skip:
        hub.qb.set_file_priority(op["hash"], skip, 0)
    for old, new in renames:
        _, actual = read()
        _, _, remaining = mapped(proof, actual, False)
        if (old, new) in remaining:
            hub.qb.rename_file(op["hash"], old, new)
    wait_for(lambda: mapped(proof, read()[1]))


def inspect(hub, op, proof):
    row = owned(hub, op, proof)
    if row.get("state") not in (
        "queuedDL",
        "downloading",
        "stalledDL",
        "forcedDL",
        "uploading",
        "forcedUP",
        "stalledUP",
        "queuedUP",
    ) and not (
        row.get("state") in ("pausedUP", "stoppedUP") and row.get("progress") == 1
    ):
        raise Problem("下载器未启动或已暂停")
    if not proof.get("layout"):
        if not hub.transfer_info(op):
            raise Problem("单集启动后文件归属已变化")
        return {}
    return mapped(proof, hub.qb.files(op["hash"]))[0]
