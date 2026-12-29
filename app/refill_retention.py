"""Only expire explicitly enrolled, whole, independently verified refill torrents."""
import hashlib
import os
import stat
import time
from pathlib import Path

from . import cleanup_guard as guard, pack_meta
from .clients import Problem
from .cleanup import identity
from .folders import _open_directory
from .seeding import ACTIVE, tracker_sites
from .source_audit import read_manifest


def check(qb, job, manifest):
    row = qb.find(job["hash"])
    path = guard._path(job["path"])
    if (not row or row.get("hash") != job["hash"] or row.get("added_on") != job["added"]
            or row.get("state") not in ACTIVE or row.get("progress") != 1 or row.get("amount_left") != 0
            or row.get("save_path") != job["path"] or row.get("auto_tmm") or row.get("tags") != job["tag"]
            or row.get("download_path") or job["mapping"] != identity(qb)
            or path.name != job["tag"] or path.parent.name != job["site"]
            or type(row.get("completion_on")) is not int or not job["added"] <= row["completion_on"] <= time.time()
            or row["completion_on"] + job["days"] * 86400 > time.time()
            or guard._path(row.get("content_path")) not in (path, *[path / f["path"] for f in manifest])):
        raise Problem("补种任务状态、路径或归属已变化，已保留")
    guard._check_exclusive(qb, path, job["hash"], job["tag"], row, exclusive_dir=True)
    files = qb.files(job["hash"])
    if (not files or len(files) != len(manifest) or any(
            f.get("name") != source["path"] or f.get("size") != source["size"] or f.get("progress") != 1
            or not f.get("priority") for f, source in zip(files, manifest))):
        raise Problem("补种文件清单已变化，已保留")
    return row["completion_on"]


def physical(job, files, info=None):
    folder = guard.media_path(job["path"])
    directories = {}
    for f in files:
        path = Path(f["path"])
        for parent in path.parents:
            directories.setdefault(parent, set()).add(path.name)
            path = parent
    stamps = []
    digest, offset, piece = hashlib.sha1(), 0, 0
    for directory, names in directories.items():
        with _open_directory((folder / directory).parts[1:]) as fd:
            if set(os.listdir(fd)) != names:
                raise Problem("保种目录存在额外或缺失文件，已保留")
    for f in files:
        local = folder / f["path"]
        with _open_directory(local.parent.parts[1:]) as parent:
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            with os.fdopen(os.open(local.name, flags, dir_fd=parent), "rb") as stream:
                entry = os.fstat(stream.fileno())
                if not stat.S_ISREG(entry.st_mode) or entry.st_size != f["size"] or entry.st_nlink != 1:
                    raise Problem("补种文件有链接或大小变化，已保留")
                stamps.append((entry.st_dev, entry.st_ino, entry.st_mtime_ns, entry.st_ctime_ns))
                left = entry.st_size
                while info and left:
                    block = stream.read(min(1024 * 1024, info[b"piece length"] - offset, left))
                    if not block:
                        raise Problem("读取补种内容失败")
                    digest.update(block)
                    left -= len(block)
                    offset += len(block)
                    if offset == info[b"piece length"]:
                        if digest.digest() != info[b"pieces"][piece:piece + 20]:
                            raise Problem("补种分片不匹配，已保留")
                        digest, offset, piece = hashlib.sha1(), 0, piece + 20
    if info and offset and digest.digest() != info[b"pieces"][piece:]:
        raise Problem("补种末尾分片不匹配，已保留")
    return stamps


def expire(service, qb, job, cfg, config, floor):
    value = job["hash"]
    service.monitor.protect(qb, value)
    raw = qb.export_torrent(value)
    report = read_manifest(raw, 1)
    files = report["files"]
    if (report["hash"] != value or report["size"] != job["size"]
            or any(f["role"] == "填充" for f in files)):
        raise Problem("补种内容无法完整核验，已保留")
    completed = check(qb, job, files)
    stamps = physical(job, files, pack_meta._decode(raw)[b"info"])
    with service.lock:
        if (not service._current(cfg, config, floor) or check(qb, job, files) != completed
                or physical(job, files) != stamps):
            raise Problem("保种设置或文件发生变化，已保留")
        with service.store.db() as db:
            if db.execute("""SELECT 1 FROM jobs WHERE hash=? UNION ALL SELECT 1 FROM manual_downloads
                    WHERE hash=? UNION ALL SELECT 1 FROM manual_episodes WHERE hash=?""", (value,)*3).fetchone():
                raise Problem("补种与其他下载记录共用，已保留")
        service.monitor.protect(qb, value)
        with service.store.db() as db:
            if db.execute("UPDATE seed_jobs SET state='removing' WHERE id=? AND state='active'",
                          (job["id"],)).rowcount != 1:
                return
        qb.remove_with_files(value)
        if qb.find(value) is None:
            service.store.write("UPDATE seed_jobs SET state='removed' WHERE id=?", (job["id"],))


def due(job, row, cfg, sites):
    return (cfg["days"] and job["days"] and job["state"] == "active" and row
            and tracker_sites(row.get("trackers"), sites) == ({job["site"]}, {job["site"]})
            and type(row.get("completion_on")) is int and row["completion_on"] > 0
            and row["completion_on"] + max(cfg["days"], job["days"]) * 86400 <= time.time())
