"""Fail-closed, read-only checks for qBittorrent's task-wide file deletion."""
import hashlib
import json
import os
import re
import stat
import time
import unicodedata
from pathlib import Path

from .clients import Problem, info_hash, standard_video_name
from .episodes import episode_range


def _path(value, *, relative=False):
    if (not isinstance(value, str) or not value or value.startswith("/") == relative
            or "\\" in value or any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in value)
            or any(p in ("", ".", "..") for p in value.removeprefix("/").split("/"))):
        raise Problem("清理路径不明确或含非法目录")
    return Path(value)


def _stat(path):
    try:
        entry = path.lstat()
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        raise Problem("无法读取 NAS 文件信息，请检查只读挂载与权限") from None
    if stat.S_ISLNK(entry.st_mode):
        raise Problem("路径含符号链接，已跳过清理")
    return entry


def _directory(path, *, required=True):
    # Never resolve through a symlink, including one above the configured mount.
    for part in (*reversed(path.parents), path):
        entry = _stat(part)
        if entry is None and not required:
            return
        if not entry or not stat.S_ISDIR(entry.st_mode):
            raise Problem("找不到对应的 NAS 目录，请检查只读挂载与路径映射")
    return entry


def _roots():
    if not os.getenv("COLA_QB_ROOT") or not os.getenv("COLA_MEDIA_ROOT"):
        raise Problem("请先配置下载目录映射 COLA_QB_ROOT 和 NAS 只读挂载 COLA_MEDIA_ROOT")
    remote = _path(os.environ["COLA_QB_ROOT"])
    local = _path(os.environ["COLA_MEDIA_ROOT"])
    _directory(local)
    return remote, local


def ready():
    try:
        _roots()
    except Problem as exc:
        return False, str(exc)
    return True, "仅清理可核对归属的单集视频，删除后无法恢复"


def media_path(save_path):
    remote, local = _roots()
    path = _path(save_path)
    if remote not in path.parents:
        raise Problem("下载目录须位于已映射的下载根目录下，请为本剧选择子目录")
    target = local / path.relative_to(remote)
    _directory(target, required=False)
    return target


def _single_info(data):
    """Read bounded bencode metadata without assuming a release name is a file name."""
    budget = 16384

    def read(pos, depth=0):
        nonlocal budget
        budget -= 1
        if depth > 32 or budget < 0:
            raise ValueError
        token = data[pos:pos + 1]
        if token.isdigit():
            colon = data.index(b":", pos, pos + 12)
            length = data[pos:colon]
            if not length.isdigit():
                raise ValueError
            end = colon + 1 + int(length)
            if end > len(data):
                raise ValueError
            return data[colon + 1:end], end
        if token == b"i":
            end = data.index(b"e", pos + 1, pos + 24)
            return int(data[pos + 1:end]), end + 1
        if token not in (b"d", b"l"):
            raise ValueError
        result = {} if token == b"d" else []
        pos += 1
        while data[pos:pos + 1] != b"e":
            item, pos = read(pos, depth + 1)
            if token == b"d":
                if not isinstance(item, bytes) or item in result:
                    raise ValueError
                result[item], pos = read(pos, depth + 1)
            else:
                result.append(item)
        return result, pos + 1

    try:
        root, end = read(0)
        info = root[b"info"]
        if end != len(data) or not isinstance(info, dict) or b"file tree" in info:
            raise ValueError
        entry, name = info, info[b"name"]
        if (not isinstance(name, bytes) or info.get(b"name.utf-8", name) != name
                or len(_path(name.decode("utf-8"), relative=True).parts) != 1):
            raise ValueError
        if b"files" in info:
            # qB NoSubfolder removes the top-level directory, never inner directories.
            files = info[b"files"]
            if b"length" in info or not isinstance(files, list) or len(files) != 1:
                raise ValueError
            entry = files[0]
            parts = entry[b"path"]
            if not isinstance(parts, list) or len(parts) != 1 or entry.get(b"path.utf-8", parts) != parts:
                raise ValueError
            name = parts[0]
        if (not isinstance(name, bytes) or type(entry[b"length"]) is not int or entry[b"length"] <= 0
                or b"symlink path" in entry or entry.get(b"attr") or info.get(b"attr")):
            raise ValueError
        piece_length, pieces = info[b"piece length"], info[b"pieces"]
        if (type(piece_length) is not int or not 0 < piece_length <= 64 * 1024 * 1024
                or not isinstance(pieces, bytes)
                or len(pieces) != ((entry[b"length"] + piece_length - 1) // piece_length) * 20):
            raise ValueError
        return name.decode("utf-8"), piece_length, pieces
    except (IndexError, ValueError, TypeError, KeyError):
        raise Problem("只支持文件归属明确的单视频种子，合集、附属文件或不明格式已跳过") from None


def proof(torrent_bytes):
    """Fingerprint the sequence of v1 SHA-1 piece digests, including the final short piece."""
    _, piece_length, pieces = _single_info(torrent_bytes)
    return piece_length, hashlib.sha256(pieces).hexdigest()


def source_name(torrent_bytes):
    name, _, _ = _single_info(torrent_bytes)
    _names(name, None)
    return name


def _names(source, job):
    video = _path(source, relative=True)
    if (len(video.parts) != 1 or source.startswith(".")
            or video.suffix.lower() not in {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".ts", ".m2ts", ".webm"}):
        raise Problem("文件名无法确认为单个视频")
    if job is None:
        return {source}
    episodes = episode_range(job.get("label"))
    if len(episodes) != 1 or type(job.get("season")) is not int:
        raise Problem("只允许清理单集任务")
    standard = standard_video_name(job.get("title"), job["season"], episodes.pop(), video.suffix)
    return {source, standard}


def _key(name):
    return unicodedata.normalize("NFC", str(name)).casefold()


def candidate(torrent_bytes, save_path, job=None):
    """Before submission, exclude pre-existing data under either possible name."""
    directory = media_path(save_path)
    name, _, _ = _single_info(torrent_bytes)
    names = {_key(n + suffix) for n in _names(name, job) for suffix in ("", ".!qB")}
    try:
        if _stat(directory) and any(_key(path.name) in names for path in directory.iterdir()):
            raise Problem("下载目录已有同名文件，不能纳入清理")
    except OSError:
        raise Problem("无法检查下载目录中的已有文件") from None
    return name


def _owner_matches(row, tag):
    raw = row.get("tags")
    if not isinstance(raw, str):
        return False
    owners = [t.strip() for t in raw.split(",") if t.strip().casefold().startswith("cola-")]
    return owners == ([] if tag is None else [tag])


def _check_exclusive(qb, target, hash_value, tag, current, *, exclusive_dir=False):
    # Check also torrents saved higher up with a nested file under this series.
    getter = getattr(qb, "all_for_cleanup", None)
    if exclusive_dir and not getter:
        raise Problem("无法核对完整下载任务清单，已保留整个合集")
    items = getter() if getter else list(qb.find_many().values())
    found = False
    if not isinstance(items, list):
        raise Problem("无法核对下载器完整任务列表")
    remote, local = _roots()
    checked = {remote}
    target_key = _key(target)
    directory = _directory(media_path(str(target))) if exclusive_dir else None

    def check_other(path):
        if _key(path) == target_key or (exclusive_dir and _key(path).startswith(target_key + "/")):
            raise Problem("文件被其他任务共用")
        # A sibling path may reach the same data through a symlink. Check only
        # paths within our mapped root, without following any links.
        if remote in path.parents:
            for part in (*reversed(path.parents), path):
                if remote in part.parents and part not in checked:
                    entry = _stat(local / part.relative_to(remote))
                    if directory and entry and os.path.samestat(entry, directory):
                        raise Problem("合集目录被其他任务共用")
                    checked.add(part)

    for row in items:
        if not isinstance(row, dict) or not info_hash(row.get("hash")):
            raise Problem("下载器任务信息不完整，无法排除文件共用")
        aliases = {info_hash(row.get(k)) for k in ("hash", "infohash_v1", "infohash_v2")}
        if hash_value in aliases:
            if (current is None or (getter and found) or not _owner_matches(row, tag)
                    or any(row.get(key) != current.get(key) for key in
                           ("hash", "save_path", "content_path", "added_on", "completion_on", "progress"))):
                raise Problem("下载器任务信息或专属标签已变化")
            found = True
            continue
        if tag and tag in [t.strip() for t in str(row.get("tags", "")).split(",")]:
            raise Problem("清理标签被多个任务使用")
        if row.get("content_path"):
            check_other(_path(row["content_path"]))
        roots = [_path(row.get("save_path"))]
        if row.get("download_path"):
            roots.append(_path(row["download_path"]))
        for root in roots:
            check_other(root)
        roots = [r for r in roots if target_key.startswith(_key(r) + "/")]
        if not roots:
            continue
        files = qb.files(row["hash"])
        if not files:
            raise Problem("同目录任务的文件清单未知")
        for entry in files:
            name = _path(entry.get("name") if isinstance(entry, dict) else None, relative=True)
            for root in roots:
                check_other(root / name)
    if not found and current is not None:
        raise Problem("下载任务已变化，请重新核对")


def inspect_target(qb, job, tag, seed_hours, snapshot=None):
    """Bind the approved job to the same qB task and physical file on every recheck."""
    if not isinstance(tag, str) or not re.fullmatch(r"cola-[0-9a-f]{32}", tag):
        raise Problem("下载任务缺少有效的专属标签")
    return _inspect(qb, job, tag, seed_hours, snapshot)


def legacy_snapshot(qb, job):
    """Preview an untagged historical task. This does not grant deletion authority."""
    return _inspect(qb, job, None, 0, None)


def _inspect(qb, job, tag, seed_hours, snapshot):
    value = info_hash(job.get("hash"))
    if (not value or type(seed_hours) is not int or seed_hours < 0
            or job.get("state") != "sent" or job.get("prepare_new") or job.get("replacement_json")):
        raise Problem("任务归属不明或正在换源")
    path = job.get("save_path")
    directory = media_path(path)
    names = _names(job.get("source_name"), job)
    row = qb.find(value)
    if (not isinstance(row, dict)
            or value not in {info_hash(row.get(k)) for k in ("hash", "infohash_v1", "infohash_v2")}
            or not _owner_matches(row, tag)):
        raise Problem("下载任务或专属标签不匹配")
    if row.get("save_path") != path or job.get("actual_path") != path:
        raise Problem("下载任务保存目录已变更")
    if job.get("submission") is not None:
        # Newer submissions also have an ownership proof independent of the
        # cleanup mount. A manual re-add can have the same hash and timestamp.
        from .replacement import downloader, verify_task
        try:
            owner = json.loads(job["submission"])
        except (TypeError, ValueError):
            raise Problem("无法核对原任务标记") from None
        if (not isinstance(owner, dict) or not isinstance(owner.get("tag"), str) or not owner["tag"]
                or owner.get("downloader") != downloader(qb) or owner.get("hash") != value):
            raise Problem("下载器或原任务标记已变化")
        verify_task(job, {**owner, "cleanup_tag": tag}, row)
    if (row.get("state") not in ("uploading", "stalledUP", "queuedUP", "pausedUP", "stoppedUP", "forcedUP")
            or type(row.get("progress")) not in (float, int) or row["progress"] != 1):
        raise Problem("下载未完成或正在校验、移动")
    added, completed = row.get("added_on"), row.get("completion_on")
    if (type(added) is not int or type(completed) is not int
            or not 0 < added <= completed <= time.time() + 300):
        raise Problem("无法确认下载任务的添加或完成时间")
    seeded = row.get("seeding_time")
    if seed_hours and (type(seeded) is not int or seeded < seed_hours * 3600):
        raise Problem("未达到最低做种时间")
    files = qb.files(value)
    if not isinstance(files, list) or len(files) != 1 or not isinstance(files[0], dict):
        raise Problem("任务包含多个文件或清单不明确")
    file = files[0]
    name, size = file.get("name"), file.get("size")
    if (not isinstance(name, str) or name not in names or type(size) is not int or size <= 0
            or file.get("progress") != 1 or file.get("priority") == 0
            or row.get("total_size", size) != size or row.get("amount_left", 0) != 0):
        raise Problem("文件名、大小或进度不符")
    target = Path(path) / name
    if row.get("content_path") != str(target):
        raise Problem("下载器内容路径与文件清单不一致")
    _check_exclusive(qb, target, value, tag, row)
    parent = _directory(directory)
    entry = _stat(directory / name)
    if (not entry or not stat.S_ISREG(entry.st_mode) or entry.st_size != size
            or entry.st_dev != parent.st_dev or entry.st_nlink != 1):
        raise Problem("NAS 文件缺失、大小不符或存在硬链接")
    result = {"name": name, "size": size, "hash": value, "added_on": added, "completed_at": completed,
              "directory": str(directory), "parent_dev": parent.st_dev, "parent_ino": parent.st_ino,
              "dev": entry.st_dev, "ino": entry.st_ino, "mtime_ns": entry.st_mtime_ns, "ctime_ns": entry.st_ctime_ns}
    if snapshot is not None and snapshot != result:
        raise Problem("下载任务或 NAS 文件已变化，已停止清理")
    return result


def free_bytes(save_path):
    directory = media_path(save_path)
    _directory(directory)
    try:
        stats = os.statvfs(directory)
    except OSError:
        raise Problem("无法读取 NAS 可用空间") from None
    return stats.f_bavail * stats.f_frsize


def missing(save_path, snapshot):
    directory = media_path(save_path)
    parent = _directory(directory)
    if (not isinstance(snapshot, dict) or snapshot.get("directory") != str(directory)
            or (parent.st_dev, parent.st_ino) != (snapshot.get("parent_dev"), snapshot.get("parent_ino"))):
        raise Problem("NAS 目录已变化，无法确认删除结果")
    name = _path(snapshot.get("name"), relative=True)
    if len(name.parts) != 1:
        raise Problem("待核对的文件名无效")
    return _stat(directory / name) is None
