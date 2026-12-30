"""Verified naming for a single video or a complete album, without changing torrent bytes."""
import json
import re
import time
from pathlib import PurePosixPath

from . import move_guard, pack_meta, replacement
from .cleanup import fingerprint
from .clients import Problem
from .source_audit import read_manifest
from .subtitles.config import remember


def movie_names(canonical, year, kind, audit):
    files = audit["files"]
    if (not isinstance(canonical, str) or not canonical.strip() or not canonical.isprintable()
            or not isinstance(year, str) or not re.fullmatch(r"(?:19[0-9]{2}|20[0-9]{2})?", year)):
        raise Problem("请核对作品名称与年份")
    if kind == "music":
        tracks = [f["path"] for f in files if f["role"] == "音频" and f["size"]]
        if not tracks:
            raise Problem("专辑未找到可识别的音轨")
        return tracks
    videos = [f for f in files if f["role"] == "视频" and f["size"]]
    if kind not in ("movie", "private") or len(videos) != 1 or any(
            f["role"] in ("季号冲突", "分卷") or {"bdmv", "video_ts"}.intersection(f["path"].casefold().split("/"))
            for f in files):
        raise Problem("无法确定单一正片，已跳过原盘、合集或分卷资源")
    stem = re.sub(r'[\\/:*?"<>|\x00-\x1f\x7f]', "_", canonical).strip(" .")
    source = videos[0]["path"]
    suffix = (f" ({year})" if year and not stem.endswith(f"({year})") else "") + PurePosixPath(source).suffix
    stem = stem.encode("utf-8")[:220 - len(suffix.encode("utf-8"))].decode("utf-8", "ignore").rstrip(" .")
    if not stem:
        raise Problem("片名无效，请重新填写")
    name = pack_meta._component(stem + suffix)
    if source != name:
        if any(f["path"].lower().endswith((".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx", ".sup")) for f in files):
            raise Problem("资源含外置字幕，无法安全单独重命名正片")
        if any(move_guard.key(f["path"].split("/")[0]) == move_guard.key(name) for f in files):
            raise Problem("统一文件名与现有文件或目录冲突")
    return [name]


def single_folder(kind, audit, names):
    """Only standalone videos need a wrapper. A one-entry files list still has a root."""
    if kind not in ("movie", "private") or not audit.get("single_file"):
        return ""
    return pack_meta._component(PurePosixPath(names[0]).stem)


def prepare(pick, raw):
    """Bind the preview's names to the exact freshly retrieved payload."""
    audit = read_manifest(raw, 1)
    if audit["hash"] != pick["audit"]["hash"] or audit["size"] != pick["audit"]["size"]:
        raise Problem("种子哈希或大小已变化，请重新选源")
    kind = pick["kind"]
    title, year = pick["canonical"], str(pick.get("year") or "")
    names = movie_names(title, year, kind, audit)
    if names != pick["names"]:
        raise Problem("预演文件名已变化，请重新选源")
    mid = "pt:" + kind + ":" + fingerprint([move_guard.key(title.strip()), year])
    movie = dict(media_id=mid, title=title, year=year)
    version = dict(id=int(pick["id"]), release_name=pick["title"], resolution=pick["quality"], source=pick["site"])
    layout = ""
    if kind != "music":
        old = next(f["path"] for f in audit["files"] if f["role"] == "视频" and f["size"])
        if old != names[0]:
            files = [(f["path"], f["size"]) for f in audit["files"] if f["role"] != "填充"]
            layout = json.dumps(dict(old=old, new=names[0], root=audit["root"], files=fingerprint(sorted(files))))
    paths = [f["path"] for f in audit["files"] if f["role"] != "填充"]
    if layout:
        paths.append(names[0])
    return movie, version, layout, paths, single_folder(kind, audit, names)


def check_destination(qb, path, value, paths):
    # An empty target directory can already be reserved by a stopped task.
    rows = qb.all_for_cleanup() if hasattr(qb, "all_for_cleanup") else list(qb.find_many().values())
    if any(value in (row.get("hash"), row.get("infohash_v1"), row.get("infohash_v2")) for row in rows):
        raise Problem("下载器中已存在该资源，未重复提交")
    task = dict(hash=value, source=path, files=[[p, None, True] for p in paths])
    move_guard.check_conflicts(qb, rows, [task], path)


def rename(store, qb, job, task):
    """Only rename an unmodified, independently owned task. Never stop, restart or adopt it."""
    plan = json.loads(job["source_layout"])
    value = job["hash"]
    owner = dict(tag=job["tag"], added=task.get("added_on"))
    claim = dict(hash=value, tried=job["created"], save_path=job["save_path"])
    replacement.verify_task(claim, owner, task)
    files = move_guard.files(qb, value)
    target = pack_meta._component(plan["new"])
    if not all(selected and type(size) is int for _, size, selected in files):
        raise Problem("文件选择或大小已变化")
    for prefix in ("", plan["root"] + "/"):
        if not all(name.startswith(prefix) for name, _, _ in files):
            continue
        actual = [(name[len(prefix):].removesuffix(".!qB"), size) for name, size, _ in files]
        if fingerprint(sorted(actual)) == plan["files"]:
            old = prefix + plan["old"]
            break
    else:
        raise Problem("下载器文件清单已变化")
    if not any(n.removesuffix(".!qB") == old for n, _, _ in files):
        raise Problem("找不到已核验的原始文件")
    move_guard.check_rename_conflicts(qb, task, {old, target})
    for root in {job["save_path"], task.get("download_path")} - {"", None}:
        move_guard.check_dest(qb, root, [[target, 0, True]], {})
    remember(store, qb, dict(hash=value, id=f"movie-{job['id']}"))
    replacement.verify_task(claim, owner, qb.find(value))
    if move_guard.files(qb, value) != files:
        raise Problem("文件清单已变化，已保留原名称")
    qb.rename_file(value, old, target)
    for i in range(6):
        if i:
            time.sleep(.2)
        names = {name.removesuffix(".!qB") for name, _, _ in move_guard.files(qb, value)}
        if target in names and old not in names:
            return
    raise Problem("下载器尚未确认文件名")
