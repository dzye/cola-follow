"""Dedicated watched library, exclusive publication and read-only fnOS receipt."""

import hashlib
import json
import os
import re
import stat
import time
from contextlib import contextmanager
from pathlib import Path

from . import scraping, subtitles
from .common import digest
from .import_media import Review, sidecars
from .legacy.clients import Problem
from .legacy.scraper import auth, sync, work
from .legacy.subtitles import storage
from .media_core import encode


def destination(hub):
    cfg = hub.media
    folder = cfg.get("import_folder")
    if not folder or not isinstance(folder, str):
        raise Problem("请在入库设置中选择独立的媒体库目录")
    if cfg.get("import_publish", "directory") not in ("directory", "video_last"):
        raise Problem("入库发布方式仅支持 directory 或 video_last")
    root, host, *identity = scraping.location(hub)
    dest = work.directory(Path(root), folder)
    src = Path(storage.mapping()[0])
    if dest.is_relative_to(src) or src.is_relative_to(dest) or dest.samefile(src):
        raise Problem("入库目录与下载目录必须分离")
    if not os.access(dest, os.W_OK | os.X_OK):
        raise Problem("入库目录不可写")
    if not hub.client or not hub.qb:
        raise Problem("请先连接下载器")
    if not cfg.get("tmdb"):
        raise Problem("请填写 TMDB 读取令牌")
    if not scraping.media.BASE:
        raise Problem("请配置飞牛影视服务地址")
    if not all(
        cfg.get(k) is True for k in ("allow_scrape", "allow_write", "allow_subtitles")
    ) or not (cfg.get("assrt") or cfg.get("subdl")):
        raise Problem("请配置字幕源并授权刮削、字幕与写入")
    st = dest.stat()
    remote = Path(host) / folder
    mark = digest(
        encode(
            [
                hub.client,
                storage.identity(),
                str(dest),
                str(remote),
                identity,
                st.st_dev,
                st.st_ino,
            ]
        )
    )
    if cfg.get("import_publish") == "video_last":
        mark = digest(mark + ":video_last")
    return dest, remote, mark


def library(store, hub, remote):
    with hub.fnos_lock:
        session = auth.ensure(scraping.session(store, hub))
        scraping.remember(store, session)
        client = scraping.media.Client(session["token"])
        rows = client.list()
    # A parent library, additional root or overlapping library could expose a private import.
    overlapping = [
        row
        for row in rows
        if any(
            Path(p).is_relative_to(remote) or remote.is_relative_to(Path(p))
            for p in row.get("dir_list") or []
            if p
        )
    ]
    if len(overlapping) != 1:
        raise Review("入库目录必须唯一对应一个独立飞牛媒体库")
    row = overlapping[0]
    guid = row.get("guid", "")
    if [Path(p) for p in row["dir_list"]] != [remote] or not re.fullmatch(
        r"[a-zA-Z0-9_-]{8,64}", guid
    ):
        raise Review("请使用只有一个根目录且路径完全匹配的飞牛媒体库")
    return client, guid, digest(encode([session["server"], session["uid"], guid]))


@contextmanager
def directory(parent, name):
    child = os.open(name, storage.DIR, dir_fd=parent)
    try:
        yield child
    finally:
        os.close(child)


def write(fd, name, chunks, guard):
    checksum = hashlib.sha256()
    checked = time.monotonic()
    with os.fdopen(
        os.open(
            name, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o644, dir_fd=fd
        ),
        "wb",
    ) as out:
        for chunk in chunks:
            if time.monotonic() - checked >= 2:
                guard()
                checked = time.monotonic()
            out.write(chunk)
            checksum.update(chunk)
        out.flush()
        os.fsync(out.fileno())
        return [out.tell(), checksum.hexdigest()]


def check(parent, manifest, guard):
    with directory(parent, manifest["folder"]) as fd:
        for name, (size, checksum) in manifest["files"].items():
            with os.fdopen(os.open(name, storage.READ, dir_fd=fd), "rb") as f:
                st = os.fstat(f.fileno())
                if (
                    not stat.S_ISREG(st.st_mode)
                    or st.st_size != size
                    or st.st_nlink != 1
                ):
                    raise Review("入库文件已变化，请核对")
                guard()
                actual = hashlib.sha256()
                checked = time.monotonic()
                for chunk in iter(lambda: f.read(1024**2), b""):
                    actual.update(chunk)
                    if time.monotonic() - checked >= 2:
                        guard()
                        checked = time.monotonic()
                if (
                    actual.hexdigest() != checksum
                    or os.fstat(f.fileno()).st_mtime_ns != st.st_mtime_ns
                ):
                    raise Review("入库文件校验不一致，请核对")


def publish(hub, job, r, dest, guard, remember):
    path, size, _ = subtitles.locate(hub, r)
    x = json.loads(job["metadata"])
    stem = re.sub(r'[\\/:*?"<>|\x00-\x1f]', " ", x["title"]).strip(" .")[:45] or "TMDB"
    if x["date"]:
        stem += f" ({x['date'][:4]})"
    if x["type"] == "tv":
        stem += f" S{x['season']:02d}E{x['episode']:02d}"
    folder = stem + " - " + job["id"][:16]
    video = stem + Path(path).suffix.lower()
    with work._open_directory(dest.parts[1:]) as parent:
        if folder in os.listdir(parent):
            # Crash after rename but before the next queue commit.
            if not job["manifest"]:
                raise Review("目标目录已存在，未覆盖")
            check(parent, json.loads(job["manifest"]), guard)
            return
        files = sidecars(hub, x, stem, job)
        space = os.fstatvfs(parent)
        if (
            space.f_bavail * space.f_frsize
            < size + sum(map(len, files.values())) + 512 * 1024**2
        ):
            raise Problem("入库空间不足，需额外保留 512 MiB")
        guard()
        # A fixed name makes an interrupted copy visible for inspection. Never
        # recursively remove it or create another full copy on restart.
        # Some SMB mounts deny renaming a non-empty directory. In this
        # explicit mode reserve the final folder and expose the video last.
        video_last = hub.media.get("import_publish") == "video_last"
        tmp = folder if video_last else ".cola2-" + job["id"]
        pending = ".cola2-" + job["id"] + ".part" if video_last else video
        try:
            os.mkdir(tmp, 0o700, dir_fd=parent)
        except FileExistsError:
            raise Review("发现上次中断的临时目录，请核对后再重试") from None
        with directory(parent, tmp) as fd:
            owned = os.fstat(fd)
        published = False
        try:
            with directory(parent, tmp) as fd, storage.video(path, size) as (src, _, _):
                if not os.path.samestat(owned, os.fstat(fd)):
                    raise Review("临时目录已变化")
                if subtitles.stamp(src, r) != job["stamp"]:
                    raise Review("源视频已变化")
                sums = {n: write(fd, n, [data], guard) for n, data in files.items()}
                sums[video] = write(
                    fd, pending, iter(lambda: os.read(src, 1024**2), b""), guard
                )
                if (
                    sums[video][0] != size
                    or subtitles.stamp(src, r) != job["stamp"]
                    or subtitles.locate(hub, r)[:2] != (path, size)
                ):
                    raise Review("复制期间下载状态或文件变化")
                with storage.video(path, size) as (again, _, _):
                    if subtitles.stamp(again, r) != job["stamp"]:
                        raise Review("源视频已替换")
                os.fchmod(fd, 0o755)
                os.fsync(fd)
                guard()
                remember(encode(dict(folder=folder, video=video, files=sums)))
                guard()
                if not os.path.samestat(
                    owned, os.stat(tmp, dir_fd=parent, follow_symlinks=False)
                ):
                    raise Review("目标目录冲突，未覆盖")
                if video_last:
                    if video in os.listdir(fd):
                        raise Review("目标视频已存在，未覆盖")
                    os.rename(pending, video, src_dir_fd=fd, dst_dir_fd=fd)
                else:
                    if folder in os.listdir(parent):
                        raise Review("目标目录冲突，未覆盖")
                    os.rename(tmp, folder, src_dir_fd=parent, dst_dir_fd=parent)
                published = True
                if video_last:
                    os.fsync(fd)
                os.fsync(parent)
        finally:
            if not published:
                with directory(parent, tmp) as fd:
                    if not os.path.samestat(owned, os.fstat(fd)):
                        raise Review("临时目录已变化，需人工核对")
                    for n in (*files, pending):
                        try:
                            os.unlink(n, dir_fd=fd)
                        except FileNotFoundError:
                            pass
                os.rmdir(tmp, dir_fd=parent)


def receipt(client, guid, dest, remote, job, guard, stop):
    manifest = json.loads(job["manifest"])
    path = str(remote / manifest["folder"] / manifest["video"])
    episode = None
    if job["episode"]:
        metadata = json.loads(job["metadata"])
        episode = (metadata["season"], job["episode"])
    ids = sync.lookup(client, guid, {path}, stop, episode=episode)[path]
    if len(ids) > 1:
        raise Review("飞牛存在多个同路径条目，请核对")
    if not ids:
        raise Problem("等待飞牛按完整路径收录")
    with work._open_directory(dest.parts[1:]) as parent:
        check(parent, manifest, guard)
    return ids.pop()
