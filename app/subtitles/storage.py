"""qB paths never come from the browser. Operate on an open parent, never follow symlinks."""
from contextlib import contextmanager
import hashlib
import os
from pathlib import PurePosixPath
import re
import secrets
import stat

from ..clients import Problem
from .media import EP, FORMATS, LIMIT, parse

DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


def mapping():
    local, remote = (os.getenv("COLA_SUBTITLE_"+s, "") for s in ("MEDIA_ROOT", "QB_ROOT"))
    if not all(x.startswith("/") and ".." not in x.split("/") and x.strip("/") for x in (local, remote)):
        raise Problem("请配置字幕专用目录映射")
    return local, PurePosixPath(remote)


def identity():
    local, remote = mapping()
    root = os.stat(local, follow_symlinks=False)
    if not stat.S_ISDIR(root.st_mode):
        raise Problem("字幕目录不可用")
    return digest(repr((local, str(remote), root.st_dev, root.st_ino)).encode())


@contextmanager
def parent(path):
    local, remote = mapping()
    p = PurePosixPath(path)
    if not p.is_relative_to(remote) or ".." in p.parts or p == remote or "\\" in path:
        raise Problem("文件不在授权的字幕目录")
    fd = os.open(local, DIR)
    try:
        for part in p.parent.relative_to(remote).parts:
            child = os.open(part, DIR, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd, p.name
    finally:
        os.close(fd)


@contextmanager
def video(path, size):
    with parent(path) as (fd, name):
        src = os.open(name, READ, dir_fd=fd)
        try:
            st = os.fstat(src)
            if not stat.S_ISREG(st.st_mode) or st.st_size != size:
                raise Problem("文件大小与下载记录不符", "retry")
            yield src, fd, name
        finally:
            os.close(src)


def read(fd, name):
    with os.fdopen(os.open(name, READ, dir_fd=fd), "rb") as f:
        s = os.fstat(f.fileno())
        if not stat.S_ISREG(s.st_mode) or not 0 < s.st_size <= LIMIT:
            raise Problem("无法安全读取字幕文件")
        return f.read(LIMIT+1)


def existing(fd, name, subdir=False):
    stem = PurePosixPath(name).stem.casefold()
    episode = EP.search(stem)
    for entry in os.listdir(fd):
        low = entry.casefold()
        if not subdir and low in ("subs", "subtitles", "字幕", stem):
            sub = os.open(entry, DIR, dir_fd=fd)
            try:
                if existing(sub, name, True):
                    return True
            finally:
                os.close(sub)
        if PurePosixPath(low).suffix[1:] not in FORMATS or low.startswith("."):
            continue
        if not (low.startswith(stem+".") or low.startswith(stem+" ") or
                episode and EP.search(low) and EP.search(low).groups() == episode.groups()):
            continue
        if re.search(r"中文|简英|双语|簡體|繁體|简体|繁体|\b(?:zh|chi|chs|cht|zho)\b", low) or parse(read(fd, entry)):
            return True
    return False


def digest(data):
    return hashlib.sha256(data).hexdigest()


def publish(fd, name, data, replace_hash=None):
    """Link a complete file into place exclusively. Only explicit replacement may rename over owned bytes."""
    temp = ".cola-sub-" + secrets.token_hex(12)
    with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd), "wb") as f:
        try:
            f.write(data)
            f.flush()
            os.fchmod(f.fileno(), 0o644)
            os.fsync(f.fileno())
            if replace_hash:
                if digest(read(fd, name)) != replace_hash:
                    raise Problem("原字幕已修改，保留现有文件")
                os.replace(temp, name, src_dir_fd=fd, dst_dir_fd=fd)
            else:
                os.link(temp, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
        except FileExistsError:
            raise Problem("已有同名字幕，未覆盖") from None
        finally:
            try:
                os.unlink(temp, dir_fd=fd)
            except FileNotFoundError:
                pass


def relocate(row, target=None):
    """Called only for a verified migration/confirmed cleanup. Never claim a user's file."""
    with parent(row["path"]) as (fd, name):
        try:
            data = read(fd, name)
        except FileNotFoundError:
            if not target:
                return
            with parent(target) as (dst, new):
                if digest(read(dst, new)) != row["digest"]:
                    raise Problem("目标字幕已变化")
            return
        if digest(data) != row["digest"]:
            raise Problem("字幕已修改，保留原文件")
        if target:
            with parent(target) as (dst, new):
                publish(dst, new, data)
        if digest(read(fd, name)) == row["digest"]:
            os.unlink(name, dir_fd=fd)
