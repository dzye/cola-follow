"""Browse one explicitly shared NAS directory without opening media files."""
import os
from contextlib import contextmanager

from .clients import Problem


def _valid_name(name):
    return (bool(name) and name not in (".", "..") and "\\" not in name and name == name.rstrip()
            and not any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in name))


def _visible(name):
    return not name.startswith(".") and _valid_name(name)


def _root(key):
    value = os.getenv(key, "").rstrip("/")
    if not value:
        raise Problem("尚未授权 NAS 目录。请在 Docker 中只读挂载一个文件夹，并设置 COLA_BROWSE_ROOT 和 COLA_BROWSE_QB_ROOT。")
    if not value.startswith("/") or not all(map(_valid_name, value[1:].split("/"))):
        raise Problem(f"请检查 {key}，需要指定一个文件夹的绝对路径")
    return value


def _roots():
    # Browsing is independent of the mapping used to verify cleanup jobs.
    return _root("COLA_BROWSE_ROOT"), _root("COLA_BROWSE_QB_ROOT")


def folder_settings(store):
    # Dashboard polling must not open or enumerate the NAS.
    try:
        local, remote = _roots()
    except Problem:
        return {"folder_browsing": False, "folder_root": "", "folder_start": ""}
    return {"folder_browsing": True, "folder_root": remote,
            "folder_start": store.folder_start(local, remote)}


@contextmanager
def _open_directory(parts):
    # Anchor each lookup to the previous directory, even if a name is swapped
    # for a symlink between listing a folder and opening it.
    flags = os.O_DIRECTORY | os.O_NOFOLLOW
    traverse = flags | getattr(os, "O_PATH", os.O_RDONLY)
    fd = os.open("/", traverse)
    try:
        for index, part in enumerate(parts):
            mode = traverse if index < len(parts) - 1 else flags | os.O_RDONLY
            child = os.open(part, mode, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _browse_directory(local, remote, path):
    parts = path.split("/") if path else []
    length = len(remote) + (1 + len(path) if path else 0)
    if length > 1024 or not all(map(_visible, parts)):
        raise Problem("请选择授权范围内的文件夹")
    try:
        with _open_directory(local[1:].split("/") + parts) as fd:
            yield fd, length
    except PermissionError:
        raise Problem("无法读取此目录，请检查 Cola 容器用户的目录读取和进入权限") from None
    except OSError:
        raise Problem("目录不可用，请检查只读挂载，或刷新后重新选择。不能打开符号链接。") from None


def save_folder_start(store, root, path):
    local, remote = _roots()
    if root != remote:
        raise Problem("目录映射已更改，请刷新后重新选择。")
    with _browse_directory(local, remote, path) as (fd, _):
        if not os.access(".", os.X_OK, dir_fd=fd):
            raise PermissionError
    store.save_folder_start(local, remote, path)
    return {"message": "已设置浏览起点" if path else "已恢复到授权根目录",
            "folder_root": remote, "folder_start": path}


def list_folders(path):
    local, remote = _roots()
    with _browse_directory(local, remote, path) as (fd, length), os.scandir(fd) as entries:
        names = [entry.name for entry in entries
                 if length + 1 + len(entry.name) <= 1024 and _visible(entry.name)
                 and entry.is_dir(follow_symlinks=False)]
    return {"root": remote, "folders": sorted(names, key=str.casefold)}
