"""Resolve imported videos for subtitles only. Never promote a download claim."""

import json
from pathlib import PurePosixPath

from .common import digest
from .legacy.clients import Problem
from .legacy.subtitles.media import VIDEO
from .legacy_files import file_verdict, segments
from .legacy_import import standard
from .legacy_snapshot import encode


def evidence(db, uid, r):
    entry = db.execute(
        """SELECT i.source,t.verdict,t.snapshot FROM legacy_tasks t
        JOIN legacy_import i ON i.owner=? JOIN records r ON r.operation=t.operation
        WHERE r.id=? AND r.owner=i.owner AND r.request_key='legacy:'||r.id
        AND NOT EXISTS (SELECT 1 FROM legacy_coverage c WHERE c.work=r.work AND c.season=r.season
        AND c.episode=r.episode AND c.reason IN ('external','conflict'))""",
        (uid, r["id"]),
    ).fetchone()
    if not entry or entry["verdict"] not in ("matched", "observed"):
        return None
    source = entry["source"]
    proof = json.loads(r["proof"])
    if (
        proof.get("legacy") is not True
        or proof.get("owner") != uid
        or digest(encode([source, "task", r["hash"]])) != r["operation"]
        or r["progress"] != 1
    ):
        return None
    task = json.loads(entry["snapshot"])
    if not task or task["hash"].lower() != r["hash"] or file_verdict(task) != "matched":
        return None
    for table, item in db.execute(
        "SELECT source_table,evidence FROM legacy_rows WHERE target=? AND source_table IN ('jobs','manual_downloads')",
        (r["operation"],),
    ):
        old = json.loads(item)
        n = r["episode"]
        if digest(encode([source, table, old["id"], n])) != r["id"]:
            continue
        if (
            old["title"] != r["title"]
            or old.get("season", 0) != r["season"]
            or (old["actual_path"] or old["save_path"]) != task["save_path"]
        ):
            return None
        videos = [
            f
            for f in task["files"]
            if f["priority"] > 0 and PurePosixPath(f["name"]).suffix.lower() in VIDEO
        ]
        pack = old.get("pack")
        if pack:
            videos = [
                f
                for f in videos
                if n == pack["episode"]
                and f["index"] == pack["index"]
                and f["size"] == pack["size"]
            ]
        elif entry["verdict"] == "observed" or len(videos) > 1:
            videos = [f for f in videos if n and standard(f["name"], old, n)]
        if len(videos) == 1:
            return task, videos[0], entry["verdict"]
    return None


def resolve(hub, r):
    task, f, _ = r["history"]
    if (
        not hub.qb
        or not hub.instance
        or r["client"] != "legacy-" + digest(hub.instance)
    ):
        raise Problem("历史下载器实例不一致")
    live = hub.qb.find(r["hash"])
    if (
        not live
        or any(
            live.get(k) != task[k] for k in ("hash", "save_path", "added_on", "tags")
        )
        or live.get("auto_tmm")
    ):
        raise Problem("历史任务身份或目录已变化")
    files = hub.qb.files(r["hash"])
    fields = ("index", "name", "size", "priority", "progress")

    def signature(rows):
        return sorted(tuple(row[k] for k in fields) for row in rows)

    if (
        live.get("progress") != 1
        or live.get("state") not in ("uploading", "forcedUP", "stalledUP")
        or signature(files) != signature(task["files"])
    ):
        raise Problem("历史任务状态或选集已变化")
    try:
        segments(task["save_path"], True)
        segments(f["name"], False)
    except ValueError as exc:
        raise Problem("历史文件路径不安全") from exc
    return (
        str(PurePosixPath(task["save_path"]) / f["name"]),
        f["size"],
        {PurePosixPath(x["name"]).name.casefold() for x in files},
    )


def blocked_reason(db, operation):
    row = db.execute(
        "SELECT verdict,snapshot FROM legacy_tasks WHERE operation=?", (operation,)
    ).fetchone()
    if row:
        verdict, snapshot = row
        if verdict == "observed" and json.loads(snapshot):
            verdict = file_verdict(json.loads(snapshot))
        return {
            "files_missing": "迁移时未找到原文件",
            "instance_changed": "下载器身份待核对",
            "external_pack": "外部合集未认领",
            "existing_history": "仅有历史记录",
            "invalid_history": "旧任务已失效",
        }.get(verdict, "历史归属待核对")
    return "缺少历史快照"
