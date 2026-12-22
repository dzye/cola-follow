"""Read-only checks for moving an entire qBittorrent torrent, including sidecars."""
import os
import re
import stat
import unicodedata
from pathlib import PurePosixPath

from . import cleanup_guard, pack_cleanup
from .clients import Problem, info_hash, valid_path
from .episodes import format_episodes
from .folders import _open_directory, _root


SEEDING = {"uploading", "stalledUP", "queuedUP", "forcedUP", "pausedUP", "stoppedUP"}
STOPPED = {"pausedUP", "stoppedUP", "pausedDL", "stoppedDL"}
DOWNLOADING = {"downloading", "stalledDL", "queuedDL", "forcedDL", "pausedDL", "stoppedDL"}
BUSY = {"moving", "checkingDL", "checkingUP", "checkingResumeData", "allocating"}


def directory(path):
    if (not isinstance(path, str) or "\\" in path
            or any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in path)):
        raise Problem("请填写有效的 qBittorrent 绝对目录")
    return str(PurePosixPath(valid_path(path)))


def key(path):
    return unicodedata.normalize("NFC", str(path)).casefold()


def group_packs(jobs, rows):
    """Each qB task moves once. Require one consistent ownership record per selected file."""
    packs, labels, members, proofs = {}, {}, set(), {}
    for row in rows:
        value, tag = row["hash"], row["owner_tag"]
        if row["state"] == "cleaned" and row["deleted"]:
            continue
        snap = pack_cleanup._json(row["snapshot"])
        if snap.get("detached") or snap.get("detaching"):
            raise Problem("合集已脱离下载器或尚未确认移除，无法安全迁移剩余文件")
        if row["state"] != "sent" or not row["tried"] or row["prepare_new"] or row["replacement_json"]:
            raise Problem("合集选集或提交尚未确认，请等下载器确认后再迁移")
        if row["requested"] is not None or row["deleted"] is not None:
            raise Problem("合集正在清理或结果尚未确认，请处理完再迁移")
        if (not re.fullmatch(r"cola-[a-f0-9]{32}", tag) or not value or info_hash(value) != value
                or row["registered_hash"] != value or row["episode_count"] != 1
                or str(row["episode"]) != row["label"]):
            raise Problem("合集归属或集号记录不符，无法安全迁移")
        meta = pack_cleanup._entry(row)
        owner = pack_cleanup.submission(row)
        if proofs.setdefault(value, owner) != owner:
            raise Problem("合集内多集的提交记录不一致，请核对归属")
        pack = packs.setdefault(value, {"tag": tag, "torrent_id": row["torrent_id"], "tried": row["tried"],
                                        "path": row["save_path"], "downloader": row["downloader"], "members": []})
        if (tag != pack["tag"] or row["save_path"] != pack["path"] or row["tried"] != pack["tried"]
                or row["torrent_id"] != pack["torrent_id"] or row["downloader"] != pack["downloader"]):
            raise Problem("合集的下载任务、标签或保存目录不一致，请核对归属")
        pack["members"].append({"id": row["id"], "meta": meta})
        labels.setdefault(value, []).append(row["episode"])
        members.add(row["id"])
    if not packs:
        return jobs
    grouped = []
    for job in jobs:
        pack = packs.get(job["hash"])
        if not pack:
            grouped.append(job)
        elif job["id"] not in members:
            raise Problem("其他记录共用该合集任务，无法安全迁移")
        elif job["id"] == pack["members"][0]["id"]:
            grouped.append(dict(job, pack=pack, label=format_episodes(labels[job["hash"]])))
    return grouped


def retry_folder(path):
    name = PurePosixPath(path).name
    return name if re.fullmatch(r"cola-retry-[0-9a-f]{32}", name) else ""


def destination(task, target):
    if task.get("retry_folder"):
        return directory(str(PurePosixPath(target) / task["retry_folder"]))
    if "pack" not in task:
        return target
    return directory(str(PurePosixPath(target) / task["tag"]))


def manual_paths(task, target):
    """Require a mapped, same-filesystem move. Never merge an external pack into existing contents."""
    source = PurePosixPath(task["source"])
    dest = PurePosixPath(target)
    for remote_key, local_key in (("COLA_QB_ROOT", "COLA_MEDIA_ROOT"),
                                  ("COLA_BROWSE_QB_ROOT", "COLA_BROWSE_ROOT")):
        try:
            root, local = _root(remote_key), _root(local_key)
        except Problem:
            continue
        if source.is_relative_to(root) and dest.is_relative_to(root):
            break
    else:
        raise Problem("手动合集仅支持已映射的同盘迁移，请核对原目录和新目录的 NAS 映射")
    base = PurePosixPath(directory(local))
    src = base / source.relative_to(root)
    dst = base / dest.relative_to(root)
    if dest == PurePosixPath(root) or any(
            dest.is_relative_to(source / PurePosixPath(name).parts[0])
            for name, _, _ in task["files"]):
        raise Problem("请为手动合集选择独立目录，不能移入合集自身")
    try:
        # Find the filesystem of the deepest existing destination ancestor without
        # creating anything. O_NOFOLLOW also protects missing descendants of links.
        parent = dst
        while True:
            try:
                with _open_directory(parent.parts[1:]) as fd:
                    device = os.fstat(fd).st_dev
                    children = {key(name) for name in os.listdir(fd)} if parent == dst else set()
                break
            except FileNotFoundError:
                if parent == base:
                    raise
                parent = parent.parent
        proof = {}
        for name, size, selected in task["files"]:
            part = PurePosixPath(name)
            if src != dst and key(part.parts[0]) in children:
                raise Problem("手动合集目标目录已存在同名文件或文件夹，请选择空目录")
            try:
                with _open_directory((src / part.parent).parts[1:]) as fd:
                    entry = os.stat(part.name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                if not selected:
                    continue
                raise Problem("手动合集的已选文件缺失，请核对 NAS 文件和挂载") from None
            if (not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1 or
                    (selected and entry.st_size != size)):
                raise Problem("手动合集含链接或文件大小不符，已停止迁移")
            if entry.st_dev != device:
                raise Problem("为保护做种，手动合集仅支持同盘迁移")
            proof[name] = [entry.st_dev, entry.st_ino, entry.st_size, entry.st_mtime_ns]
        return proof
    except OSError:
        raise Problem("无法安全核对手动合集，请检查 NAS 访问权限、挂载或符号链接") from None


def files(qb, value, task=None):
    entries = qb.files(value)
    if not entries:
        raise Problem("qBittorrent 未返回文件清单，请稍后重试")
    result = []
    pack = task and task.get("pack")
    indices, selected, names = set(), {}, set()
    for entry in entries:
        name = entry.get("name") if isinstance(entry, dict) else None
        if (not isinstance(name, str) or not name or "\\" in name or any(ord(c) < 32 for c in name)
                or any(part in ("", ".", "..") for part in name.split("/"))):
            raise Problem("qBittorrent 文件路径不明确，无法安全迁移")
        result.append([name, entry.get("size"), entry.get("priority") != 0])
        if pack:
            index, size, priority = (entry.get(k) for k in ("index", "size", "priority"))
            if (type(index) is not int or index < 0 or index in indices or key(name) in names
                    or type(size) is not int or size < 0 or type(priority) is not int or priority not in (0, 1, 4, 6, 7)):
                raise Problem("合集文件索引、大小或优先级异常")
            names.add(key(name))
            indices.add(index)
            if priority:
                if task["complete"] and entry.get("progress") != 1:
                    raise Problem("合集已选文件未保持完成状态")
                selected[index] = (name, size)
    if pack:
        expected = {m["meta"]["index"]: (m["meta"]["name"], m["meta"]["size"]) for m in pack["members"]}
        if len(expected) != len(pack["members"]) or selected != expected:
            raise Problem("合集的实际选集、文件名或大小已变化，无法安全迁移")
    return sorted(result, key=lambda entry: entry[0])


def check_task(row, task, *, allow_busy=False):
    label = task["label"]
    if not row:
        raise Problem(f"第 {label} 集在 qBittorrent 中找不到，请先核对下载任务")
    tags = {t.strip() for t in str(row.get("tags", "")).split(",")}
    if (info_hash(row.get("hash")) != task["hash"] or row.get("added_on") != task["added"]
            or any(tag and tag not in tags for tag in (task["tag"], task.get("submission_tag")))):
        raise Problem(f"第 {label} 集的任务或归属标记已变化，请核对 qBittorrent")
    if row.get("auto_tmm"):
        raise Problem(f"第 {label} 集启用了自动管理，请先在 qBittorrent 中切换为手动管理")
    state = row.get("state")
    if state in BUSY and allow_busy:
        return False
    if state not in SEEDING | DOWNLOADING:
        raise Problem(f"第 {label} 集状态异常或正在移动、校验，请先核对 qBittorrent")
    if "pack" in task:
        if not cleanup_guard._owner_matches(row, task["tag"]):
            raise Problem("合集专属标签不唯一，请先核对任务归属")
        current = PurePosixPath(directory(row.get("save_path")))
        if current.name != task["tag"]:
            raise Problem("合集保存目录与专属标签不符")
        if task["complete"]:
            content = PurePosixPath(directory(row.get("content_path")))
            if not content.is_relative_to(current) or any(
                    not (current / m["meta"]["name"]).is_relative_to(content) for m in task["pack"]["members"]):
                raise Problem("合集内容路径与选集不符")
    if task["complete"] and (row.get("progress") != 1 or state not in SEEDING):
        raise Problem(f"第 {label} 集未保持下载完成状态，请核对文件和做种状态")
    progress = row.get("progress")
    if type(progress) not in (int, float) or not task["progress"] <= progress <= 1:
        raise Problem(f"第 {label} 集下载进度降低或无法确认，请先核对 qBittorrent")
    if task["seeding"] and state not in SEEDING - STOPPED:
        raise Problem(f"第 {label} 集做种已停止，请在 qBittorrent 中核对并恢复做种")
    return True


def check_dest(qb, target, entries, cache, *, completed=False):
    """Check actual directory entries when available, even if no torrent owns them."""
    for name, size, selected in entries:
        path = PurePosixPath(target) / name
        parent = str(path.parent)
        if parent not in cache:
            names = qb.directory_entries(parent) if hasattr(qb, "directory_entries") else None
            for remote_key, local_key in (("COLA_QB_ROOT", "COLA_MEDIA_ROOT"),
                                          ("COLA_BROWSE_QB_ROOT", "COLA_BROWSE_ROOT")):
                remote, local = os.getenv(remote_key), os.getenv(local_key)
                if not remote or not local or not path.parent.is_relative_to(remote):
                    continue
                if not local.startswith("/") or ".." in PurePosixPath(local).parts:
                    raise Problem("请核对 NAS 只读目录映射")
                parts = PurePosixPath(local).parts[1:] + path.parent.relative_to(remote).parts
                try:
                    with _open_directory(parts) as fd:
                        names = (names or []) + os.listdir(fd)
                except FileNotFoundError:
                    names = names or []
                except OSError:
                    raise Problem("无法检查目标目录，请核对 NAS 权限、目录映射或符号链接") from None
            cache[parent] = None if names is None else {key(n) for n in names}
        visible = cache[parent]
        if visible is None:
            continue
        if completed:
            # qB's listing omits hidden files. Skipped files in a pack need
            # not exist even when the torrent reports 100%.
            if selected and size and not path.name.startswith(".") and key(path.name) not in visible:
                raise Problem(f"未能在目标目录确认「{path.name}」，请检查 qBittorrent")
        elif any(key(path.name + suffix) in visible for suffix in ("", ".!qB")):
            raise Problem(f"目标目录已存在同名文件「{path.name}」，请换一个目录")


def check_conflicts(qb, rows, tasks, target, known=None):
    """Detect shared source files and overlapping destinations across save roots."""
    owned, paths, inspected = set(), set(), {}
    reserved, tags = {}, {}
    for task in tasks:
        if "pack" not in task and not task.get("retry_folder"):
            continue
        dest = destination(task, target)
        if "pack" in task:
            tags[task["tag"]] = task["hash"]
        for path in {task["source"], dest}:
            normalized = key(path)
            if any(normalized == p or normalized.startswith(p + "/") or p.startswith(normalized + "/")
                   for p in reserved):
                raise Problem("合集专属目录冲突，请更换迁移目录")
            reserved[normalized] = task["hash"]
        if task["source"] != dest:
            # Never merge with an unrelated directory, even if no video name collides.
            check_dest(qb, target, [[task.get("retry_folder") or task["tag"], 0, True]], inspected)

    def check_reserved(value, path):
        if not reserved:
            return
        normalized = key(path)
        if any(value != owner and (normalized == p or normalized.startswith(p + "/"))
               for p, owner in reserved.items()):
            raise Problem("合集专属目录被其他下载任务共用")

    for task in tasks:
        if task["hash"] in owned:
            raise Problem("多条记录共用同一下载任务，请先核对")
        owned.add(task["hash"])
        dest = destination(task, target)
        for name, _, _ in task["files"]:
            names = {key(PurePosixPath(root) / (name + suffix))
                     for root in (task["source"], dest) for suffix in ("", ".!qB")}
            for path in names:
                check_reserved(task["hash"], path)
            if names & paths:
                raise Problem(f"多条任务共用「{name}」，无法安全迁移")
            paths.update(names)
        if task["source"] != dest:
            check_dest(qb, dest, task["files"], inspected)

    parents = {str(parent) for path in paths for parent in PurePosixPath(path).parents}
    if paths & parents:
        raise Problem("任务的文件名与目录名冲突，请换一个目录")
    occupied = paths | parents
    for row in rows:
        value = info_hash(row.get("hash"))
        if tags and any(tag.strip() in tags and tags[tag.strip()] != value
                        for tag in str(row.get("tags", "")).split(",")):
            raise Problem("合集归属标签被多个任务使用")
        if value in owned:
            continue
        if not value or not row.get("save_path"):
            raise Problem("无法核对 qBittorrent 其他任务的保存位置")
        if key(row.get("content_path", "")) in paths:
            raise Problem("文件被其他下载任务共用，请先核对 qBittorrent")
        roots = {key(directory(row[k])) for k in ("save_path", "download_path") if row.get(k)}
        for path in roots | {row.get("content_path", "")}:
            check_reserved(value, path)
        if roots & paths:
            raise Problem("目标与其他下载任务的目录冲突")
        if roots & parents:
            # The batch has already checked its own file lists. Avoid querying
            # every sibling again for each episode on a large season.
            if not reserved and known and value in known and row.get("added_on") == known[value]["added"]:
                continue
            for name, _, _ in files(qb, value):
                for root in roots:
                    check_reserved(value, PurePosixPath(root) / name)
                if any(key(PurePosixPath(root) / name) in occupied for root in roots):
                    raise Problem(f"「{name}」与其他下载任务共用文件，请先核对 qBittorrent")


def check_rename_conflicts(qb, row, names):
    """Check source and destination names against save roots and incomplete data roots."""
    value = info_hash(row.get("hash"))
    if not value or not row.get("save_path"):
        raise Problem("文件所属任务不明确")
    rows = qb.all_for_cleanup() if hasattr(qb, "all_for_cleanup") else list(qb.find_many().values())
    own = [item for item in rows if info_hash(item.get("hash")) == value]
    if not own or any(own[0].get(k) != row.get(k) for k in ("save_path", "download_path", "added_on", "tags")):
        raise Problem("下载任务已变化")
    tags = {t.strip() for t in str(row.get("tags", "")).split(",")
            if t.strip().casefold().startswith(("cola-", "colafollow-"))}
    for other in rows:
        if (info_hash(other.get("hash")) != value
                and tags.intersection(t.strip() for t in str(other.get("tags", "")).split(","))):
            raise Problem("任务归属标记被多个下载任务使用")
    entries = [[name, None, True] for name in names]
    for root in {row["save_path"], row.get("download_path")} - {"", None}:
        root = directory(root)
        check_conflicts(qb, rows, [dict(hash=value, source=root, files=entries)], root)
