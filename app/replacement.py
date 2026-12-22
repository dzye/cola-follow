"""Prove qB task ownership and file isolation before automatic source changes."""
import re
import secrets
from pathlib import PurePosixPath

from . import move_guard
from .cleanup import fingerprint, identity
from .clients import Problem, info_hash


class UnsafeReplacement(Problem):
    """No automatic retry of a destructive step if its preconditions have changed."""


def downloader(qb):
    return fingerprint([qb.base, qb.user])


def ownership(store, job, sub, qb, health):
    rows = store.rows("""SELECT owner_tag, registered_hash, downloader FROM cleanup_files
                         WHERE job_id=? AND subscription_id=? AND requested IS NULL""", (job["id"], sub["id"]))
    expected = sub["save_path"]
    if job["save_path"] != expected and move_guard.retry_folder(job["save_path"]):
        expected = expected.rstrip("/") + "/" + move_guard.retry_folder(job["save_path"])
    if (not rows or job["save_path"] != expected
            or job["actual_path"] and job["actual_path"] != job["save_path"]):
        raise UnsafeReplacement("原订阅或目录已变化，请核对下载记录")
    registered = rows[0]
    proof = health.get("owner")
    if proof is None:
        # Before 1.6.1 only tasks registered for cleanup had a unique owner tag.
        # Never infer ownership from the hash, path and a similar timestamp alone.
        if not registered["owner_tag"] or registered["downloader"] != identity(qb):
            raise UnsafeReplacement("历史任务缺少可核对的归属标记，已保留原任务")
        proof = dict(tag=registered["owner_tag"], hash=registered["registered_hash"], downloader=downloader(qb))
    if (not isinstance(proof, dict) or proof.get("downloader") != downloader(qb)
            or proof.get("hash") != job["hash"] or not info_hash(job["hash"])
            or not re.fullmatch(r"(?:cola|colafollow)-[0-9a-f]{32}", str(proof.get("tag")))
            or (registered["owner_tag"] and registered["registered_hash"] != job["hash"])):
        raise UnsafeReplacement("下载器或任务归属已变化，请核对 qBittorrent")
    # A user can explicitly register an older tracked job for cleanup later.
    return {**proof, "cleanup_tag": registered["owner_tag"]}


def verify_task(job, owner, row):
    added = row.get("added_on") if row else None
    tags = [t.strip() for t in str(row.get("tags", "")).split(",")
            if t.strip().casefold().startswith(("cola-", "colafollow-"))] if row else []
    expected = {owner["tag"], owner.get("cleanup_tag") or owner["tag"]}
    if (not row or not info_hash(row.get("hash"))
            or job["hash"] not in {info_hash(row.get(k)) for k in ("hash", "infohash_v1", "infohash_v2")}
            or not job["tried"] or type(added) is not int or added <= 0 or abs(added - job["tried"]) > 120
            or added != owner.get("added", added) or set(tags) != expected
            or row.get("save_path") != job["save_path"] or row.get("auto_tmm")):
        raise UnsafeReplacement("任务、归属标记、添加时间或目录与提交记录不符，请核对 qBittorrent")


def file_names(qb, value):
    try:
        return [name for name, _, _ in move_guard.files(qb, value)]
    except Problem as exc:
        if exc.code:
            raise
        raise UnsafeReplacement("无法确认原任务文件清单，已取消换源") from exc


def backup_plan(qb, value):
    paths = file_names(qb, value)
    if len(paths) > 50:
        raise UnsafeReplacement("原任务文件过多，已保留原任务")
    token = secrets.token_hex(6)
    backups = []
    for index, path in enumerate(paths):
        part = PurePosixPath(path)
        backup = f".cola-incomplete-{value[:12]}-{token}-{index}{part.suffix}"
        backups.append({"old": path, "new": str(part.with_name(backup))})
    return backups


def check_files(qb, job, owner, row, backups, phase):
    """Check both the final and temporary save roots, including nested torrents."""
    verify_task(job, owner, row)
    value = info_hash(row["hash"])
    if not backups:
        raise UnsafeReplacement("换源文件清单缺失，请核对 qBittorrent")
    names = set(file_names(qb, value))
    for pair in backups:
        old, new = pair["old"], pair["new"]
        if ((old in names) == (new in names) or len(names) != len(backups)
                or (phase == "stopping" and new in names) or (phase == "removing" and old in names)):
            raise UnsafeReplacement("原任务文件已变化，请核对 qBittorrent")
    try:
        paths = [name for pair in backups for name in (pair["old"], pair["new"])]
        move_guard.check_rename_conflicts(qb, row, paths)
    except Problem as exc:
        if exc.code:
            raise
        raise UnsafeReplacement("无法排除与其他任务共用文件，已取消换源") from exc
    return names
