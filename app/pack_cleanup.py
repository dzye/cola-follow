"""File-scoped retention for selected episodes sharing an isolated qBittorrent task."""
import hashlib
import json
import os
import re
import stat
import time
from contextlib import contextmanager
from pathlib import Path

from . import cleanup_guard as guard
from . import pack_meta
from .clients import Problem, info_hash
from .folders import _open_directory

WRITE_ROOT = "COLA_PACK_WRITE_ROOT"


def _mounts():
    if not os.getenv(WRITE_ROOT):
        raise Problem("合集仅记录完成时间。请将同一媒体目录另行挂载为可写，并设置 COLA_PACK_WRITE_ROOT")
    remote, media = guard._roots()
    writable = guard._path(os.environ[WRITE_ROOT])
    if writable == media or not os.path.samestat(guard._directory(media), guard._directory(writable)):
        raise Problem("COLA_PACK_WRITE_ROOT 须单独挂载 COLA_MEDIA_ROOT 对应的同一目录")
    if os.statvfs(writable).f_flag & os.ST_RDONLY:
        raise Problem("COLA_PACK_WRITE_ROOT 为只读挂载，不能清理合集")
    return remote, media, writable


def write_hint():
    try:
        _mounts()
    except Problem as exc:
        return str(exc)
    except OSError:
        return "无法确认 COLA_PACK_WRITE_ROOT 挂载是否可写"
    return ""


def _entry(row):
    try:
        entry = json.loads(row["pack_json"])
    except (ValueError, TypeError):
        raise Problem("无法读取合集文件记录") from None
    if (not isinstance(entry, dict) or type(entry.get("index")) is not int or entry["index"] < 0
            or type(entry.get("size")) is not int or entry["size"] <= 0
            or type(entry.get("episode")) is not int or entry["episode"] != row["episode"]
            or not entry.get("name") or entry["name"] != row["source_name"]
            or str(guard._path(entry.get("root")) / row["owner_tag"]) != row["save_path"]
            or row["actual_path"] != row["save_path"] or row["legacy"]):
        raise Problem("合集文件、剧集或专属目录记录不符")
    name = guard._path(entry["name"], relative=True)
    if (any(pack_meta._component(p).startswith(".") for p in name.parts)
            or not name.name.lower().endswith(pack_meta._VIDEOS)):
        raise Problem("合集文件路径不明确")
    return entry


def submission(row):
    """The per-submission nonce is independent of permission to delete shared media."""
    if row.get("submission") is None:
        return None
    try:
        owner = json.loads(row["submission"])
    except (ValueError, TypeError):
        raise Problem("合集提交记录异常") from None
    if (not isinstance(owner, dict) or owner.get("hash") != row["hash"] or owner.get("tag") != row["owner_tag"]
            or type(owner.get("added")) is not int or owner["added"] <= 0 or not owner.get("downloader")):
        raise Problem("合集的提交记录与任务归属不符")
    return owner


def _verify_submission(row, qb, current):
    owner = submission(row)
    if owner is None:
        return  # Legacy jobs still require the exact cleanup tag, path and downloader mapping.
    from .replacement import downloader, verify_task
    if owner["downloader"] != downloader(qb):
        raise Problem("合集的下载器与原提交记录不符")
    if current is None:
        if _json(row["snapshot"]).get("added_on") != owner["added"]:
            raise Problem("合集脱离时的任务添加时间与原记录不符")
    else:
        verify_task(row, owner, current)


def _selection(files, entries, *, allow_partial=False):
    if not isinstance(files, list) or not files:
        raise Problem("无法读取合集文件清单")
    found, indices, paths, complete = {}, set(), set(), set()
    for file in files:
        if not isinstance(file, dict):
            raise Problem("合集文件清单格式错误")
        index, priority, size = (file.get(k) for k in ("index", "priority", "size"))
        path = guard._path(file.get("name"), relative=True)
        key = guard._key(path)
        if (type(index) is not int or index < 0 or index in indices or key in paths
                or type(priority) is not int or priority not in (0, 1, 4, 6, 7) or type(size) is not int or size < 0):
            raise Problem("合集文件索引、路径或下载优先级异常")
        paths.add(key)
        indices.add(index)
        if priority:
            if type(file.get("progress")) not in (int, float) or not 0 <= file["progress"] <= 1:
                raise Problem("无法核对合集文件完成进度")
            if file["progress"] == 1:
                complete.add(index)
            elif not allow_partial:
                raise Problem("请等待合集全部已选文件下载完成")
            found[index] = (str(path).removesuffix(".!qB") if allow_partial else str(path), size)
    expected = {e["index"]: (e["name"], e["size"]) for e in entries}
    if found != expected or len(expected) != len(entries):
        raise Problem("合集实际选集、文件名或大小已变化，已停止清理")
    return complete


def _task(qb, row, entries, seed_hours, detached):
    value, tag, path = row["hash"], row["owner_tag"], guard._path(row["save_path"])
    current = qb.find(value)
    if detached:
        if current is not None:
            raise Problem("已脱离的合集重新出现在下载器中，已停止清理")
        _verify_submission(row, qb, None)
        guard._check_exclusive(qb, path, value, tag, None, exclusive_dir=True)
        return None
    if (not isinstance(current, dict) or not guard._owner_matches(current, tag)
            or value not in {info_hash(current.get(k)) for k in ("hash", "infohash_v1", "infohash_v2")}
            or current.get("save_path") != str(path) or current.get("auto_tmm")):
        raise Problem("合集任务、专属标签或目录已变化")
    _verify_submission(row, qb, current)
    content = guard._path(current.get("content_path"))
    if ((content != path and path not in content.parents)
            or any(not (path / e["name"]).is_relative_to(content) for e in entries)):
        raise Problem("合集内容路径与实际选集不符")
    added, completed = current.get("added_on"), current.get("completion_on")
    if (current.get("state") not in ("uploading", "stalledUP", "queuedUP", "pausedUP", "stoppedUP", "forcedUP")
            or type(current.get("progress")) not in (int, float) or current["progress"] != 1
            or current.get("amount_left", 0) != 0 or type(added) is not int or type(completed) is not int
            or not 0 < added <= completed <= time.time() + 300):
        raise Problem("请等待合集全部已选文件完成并结束移动和校验")
    seeded = current.get("seeding_time", 0)
    if type(seeded) is not int or seeded < seed_hours * 3600:
        raise Problem("合集未达到最低做种时间")
    _selection(qb.files(value), entries)
    guard._check_exclusive(qb, path, value, tag, current, exclusive_dir=True)
    return added, completed, seeded


def _attributes(entry):
    if not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1:
        raise Problem("合集视频不是独立普通文件，可能存在硬链接")
    return dict(dev=entry.st_dev, ino=entry.st_ino, size=entry.st_size,
                mtime_ns=entry.st_mtime_ns, ctime_ns=entry.st_ctime_ns)


@contextmanager
def _parent(row, entry, *, writable=False):
    """Traverse from / with openat and O_NOFOLLOW. Never use a joined path for mutation."""
    try:
        remote, media, write = _mounts() if writable else (*guard._roots(), None)
        relative = Path(row["save_path"]).relative_to(remote) / Path(entry["name"]).parent
        with _open_directory((media / relative).parts[1:]) as source:
            parent = os.fstat(source)
            if parent.st_dev != guard._directory(media).st_dev:
                raise Problem("合集目录跨文件系统，拒绝清理")
            if write is None:
                yield source
                return
            with _open_directory((write / relative).parts[1:]) as dest:
                if (not os.path.samestat(parent, os.fstat(dest)) or os.fstatvfs(dest).f_flag & os.ST_RDONLY
                        or not os.access(".", os.W_OK | os.X_OK, dir_fd=dest)):
                    raise Problem("合集读写挂载对应目录不一致或目录不可写")
                yield dest
    except (OSError, ValueError):
        raise Problem("无法安全访问合集文件或目录，请核对挂载、权限和符号链接") from None


def _file(row, entry, *, digest=False, writable=False, expected=None):
    name = Path(entry["name"]).name
    with _parent(row, entry, writable=writable) as parent:
        directory = os.fstat(parent)
        pack = guard._directory(guard.media_path(row["save_path"]))
        attrs = _attributes(os.stat(name, dir_fd=parent, follow_symlinks=False))
        if attrs["dev"] != directory.st_dev or attrs["size"] != entry["size"]:
            raise Problem("合集文件大小或所在文件系统不符")
        result = dict(**attrs, parent_dev=directory.st_dev, parent_ino=directory.st_ino,
                      pack_dev=pack.st_dev, pack_ino=pack.st_ino)
        if digest:
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            with os.fdopen(os.open(name, flags, dir_fd=parent), "rb") as video:
                if _attributes(os.fstat(video.fileno())) != attrs:
                    raise Problem("合集视频文件已被替换")
                result["sha256"] = (hashlib.file_digest(video, "sha256").hexdigest() if expected
                                    else pack_meta.verify_pack_content(entry, video))
                if (_attributes(os.fstat(video.fileno())) != attrs
                        or _attributes(os.stat(name, dir_fd=parent, follow_symlinks=False)) != attrs):
                    raise Problem("读取过程中合集视频发生变化")
        elif expected:
            result["sha256"] = expected.get("sha256")
        return result


def retained_file_present(row):
    """Read-only progress check for a verified sibling after detaching a pack."""
    try:
        snap = _json(row["retained"])
        pack = _json(row["pack_json"])
        if (snap.get("detached") is not True or snap.get("hash") != row["hash"]
                or snap.get("name") != pack.get("name") or snap.get("index") != pack.get("index")
                or snap.get("size") != pack.get("size")):
            return False
        guard.media_path(row["save_path"])
        guard._path(pack.get("name"), relative=True)
        return all(snap.get(k) == v for k, v in _file(row, pack).items())
    except (Problem, OSError):
        return False


def _json(snapshot):
    try:
        value = json.loads(snapshot) if snapshot else {}
    except (TypeError, ValueError):
        value = None
    if not isinstance(value, dict):
        raise Problem("合集安全快照异常，请手动核对")
    return value


def retained_since(row, snap):
    """Earlier observations only count for the same completed, subsequently verified file."""
    completed = snap["completed_at"]
    if not row.get("pack_observed") or not row["pack_json"]:
        return completed
    seen = _json(row["pack_observed"])
    stamp = seen.get("time")
    attrs = seen.get("attrs")
    keys = {"dev", "ino", "size", "mtime_ns", "ctime_ns", "parent_dev", "parent_ino", "pack_dev", "pack_ino"}
    if (type(stamp) is not int or not snap["added_on"] <= stamp < completed
            or seen.get("added_on") != snap["added_on"]):
        return completed
    if isinstance(attrs, dict) and attrs.keys() == keys and all(snap.get(k) == v for k, v in attrs.items()):
        return stamp
    # Only use the prior clock after the moved video has a fresh verified snapshot.
    if (seen.get("sha256") and seen["sha256"] == snap.get("sha256")
            and seen.get("hash") == snap["hash"] and seen.get("index") == snap["index"]):
        return stamp
    return completed


def move_observations(db, sid, mode, moved_ids=None):
    """Invalidate observations only for moved files, never for skipped packs."""
    rows = db.execute("""SELECT c.job_id,c.pack_observed,c.snapshot,j.pack_json
                         FROM cleanup_files c JOIN jobs j ON j.id=c.job_id
                         WHERE c.subscription_id=? AND c.pack_observed IS NOT NULL
                         AND j.pack_json!='' AND j.state='sent'
                         AND (?2 IS NULL OR c.job_id IN (SELECT value FROM json_each(?2)))""",
                      (sid, None if moved_ids is None else json.dumps(moved_ids))).fetchall()
    for row in rows:
        seen = None
        if mode == "keep" and row["snapshot"]:
            snap = _json(row["snapshot"])
            stamp = retained_since(dict(row), snap)
            if stamp < snap["completed_at"] and snap.get("sha256"):
                seen = json.dumps(dict(time=stamp, added_on=snap["added_on"], hash=snap["hash"],
                                       index=snap["index"], sha256=snap["sha256"]))
        db.execute("UPDATE cleanup_files SET pack_observed=? WHERE job_id=?", (seen, row["job_id"]))


class PackCleanup:
    def __init__(self, store, jobs_sql, check_owner):
        self.store, self.jobs_sql, self.check_owner = store, jobs_sql, check_owner

    def observe_partial(self, row, qb, current):
        """qB only timestamps the whole torrent. Record early finishes without authorizing deletion."""
        value, tag = row["hash"], row["owner_tag"]
        added = current.get("added_on")
        if (current.get("state") not in ("downloading", "stalledDL", "forcedDL", "queuedDL", "pausedDL", "stoppedDL")
                or current.get("save_path") != row["save_path"] or current.get("auto_tmm")
                or type(added) is not int or abs(added - row["tried"]) > 120
                or info_hash(current.get("hash")) != value or not guard._owner_matches(current, tag)):
            return
        jobs = self.store.rows(self.jobs_sql + " WHERE j.hash=? AND c.owner_tag=?", (value, tag))
        entries = [_entry(j) for j in jobs]
        complete = _selection(qb.files(value), entries, allow_partial=True)
        for job, entry in zip(jobs, entries):
            self.check_owner(job, qb)
            _verify_submission(job, qb, current)
            if job["snapshot"] or job["requested"] or not job["included"]:
                continue
            observed = None
            if entry["index"] in complete:
                try:
                    attrs = _file(job, entry)
                except Problem:
                    continue  # May still be in qB's temporary directory.
                old = _json(job["pack_observed"])
                if old.get("attrs") == attrs and old.get("added_on") == added:
                    continue
                observed = json.dumps(dict(time=int(time.time()), added_on=added, attrs=attrs))
            if job["pack_observed"] != observed:
                self.store.write("""UPDATE cleanup_files SET pack_observed=? WHERE job_id=? AND owner_tag=?
                                  AND snapshot IS NULL AND requested IS NULL AND included=1""",
                                 (observed, job["id"], tag))

    def _group(self, row, qb, seed_hours, *, preparing=False, verified=None, retaining=False):
        tag, value = row["owner_tag"], row["hash"]
        if not re.fullmatch(r"cola-[0-9a-f]{32}", tag) or not value or value != info_hash(value):
            raise Problem("合集缺少可靠的专属标签或任务编号")
        jobs = self.store.rows(self.jobs_sql + " WHERE j.hash=? OR c.owner_tag=? ORDER BY j.id", (value, tag))
        if row not in jobs:
            raise Problem("合集清理记录已变化，请刷新后重试")
        entries, live = [], []
        detached = _json(row["snapshot"]).get("detached") is True
        if retaining and (not detached or not row["requested"] or row["state"] != "cleaning"):
            raise Problem("无法确认合集已安全脱离，保留待核实状态")
        for job in jobs:
            if (any(job[k] != row[k] for k in ("subscription_id", "owner_tag", "hash", "save_path", "torrent_id"))
                    or submission(job) != submission(row)):
                raise Problem("存在共用合集的其他下载记录")
            entries.append(_entry(job))
            if job["deleted"] and job["state"] == "cleaned" and detached:
                continue
            restoring = retaining and job["id"] == row["id"]
            self.check_owner({**job, "state": "sent"} if restoring else job, qb)
            snap = _json(job["snapshot"])
            if ((job["requested"] and not restoring) or snap.get("detaching")
                    or (snap.get("detached") is True) != detached):
                raise Problem("合集上次清理尚未确认，请手动核对")
            live.append((job, entries[-1], snap))
        if verified is not None and set(verified) != {job["id"] for job, _, _ in live}:
            raise Problem("合集成员已变化，停止清理")
        group = hashlib.sha256(json.dumps([tag, row["subscription_id"], entries], sort_keys=True).encode()).hexdigest()
        task = _task(qb, row, entries, seed_hours, detached)
        results = {}
        for job, entry, old in live:
            jid = job["id"]
            if detached:
                added, completed, seeded = (old.get(k) for k in ("added_on", "completed_at", "seed_seconds"))
                if type(seeded) is not int or seeded < seed_hours * 3600:
                    raise Problem("脱离下载器前的做种时间不足，已保留文件")
            else:
                added, completed, seeded = task
            if type(added) is not int or abs(added - job["tried"]) > 120:
                raise Problem("合集任务添加时间不符，无法确认归属")
            target = jid == row["id"]
            if not (target or preparing):
                continue
            proof = verified[jid] if verified else old
            digest = (not verified and ((preparing and (target or not detached)) or retaining or not old))
            attrs = _file(job, entry, digest=digest, writable=preparing, expected=proof)
            snap = dict(**attrs, group=group, hash=value, index=entry["index"], name=entry["name"],
                        added_on=added, completed_at=completed)
            if detached:
                snap.update(detached=True, seed_seconds=seeded)
            if ((old and old != snap) or (verified and proof != snap) or not snap.get("sha256")):
                raise Problem("合集文件、目录或内容指纹已变化，已停止清理")
            results[jid] = snap
        return live, results, task

    def inspect(self, row, qb, seed_hours):
        return self._group(row, qb, seed_hours)[1][row["id"]]

    def verify_retain(self, row, qb):
        """Release no claims until the detached task is absent and the original video is intact."""
        self._group(row, qb, 0, retaining=True)

    def prepare(self, row, qb, seed_hours):
        """Hash outside the policy lock. Recheck all path and task identities under the lock."""
        return self._group(row, qb, seed_hours, preparing=True)[1]

    def _persist(self, live, snapshots):
        with self.store.db() as db:
            for job, _, _ in live:
                new = json.dumps(snapshots[job["id"]])
                changed = db.execute("""UPDATE cleanup_files SET snapshot=? WHERE job_id=? AND owner_tag=?
                                      AND snapshot IS ? AND requested IS NULL AND EXISTS
                                      (SELECT 1 FROM subscriptions WHERE id=subscription_id AND removed=0)""",
                                     (new, job["id"], job["owner_tag"], job["snapshot"]))
                if changed.rowcount != 1:
                    raise Problem("合集发生变化，已停止清理")
                job["snapshot"] = new

    def detach(self, row, qb, seed_hours, verified, *, protect=None):
        live, snapshots, task = self._group(row, qb, seed_hours, preparing=True, verified=verified)
        if task is not None:
            if protect:
                protect(qb, row["hash"])
            # Claim once *before* the non-idempotent request. A crash in this narrow
            # window leaves all files protected and cannot detach a re-added torrent.
            for snap in snapshots.values():
                snap.update(detaching=True, seed_seconds=task[2])
            self._persist(live, snapshots)
            try:
                qb.remove_without_files(row["hash"])
            except Problem:
                pass  # An acknowledgement may have been lost. Verify actual absence.
            for attempt in range(16):
                if qb.find(row["hash"]) is None:
                    break
                time.sleep(.2)
            _task(qb, row, [], seed_hours, True)
            for snap in snapshots.values():
                del snap["detaching"]
                snap["detached"] = True
            self._persist(live, snapshots)
            # Recheck every surviving member after qB has relinquished the task.
            # A changed sibling could invalidate a latest-episode guarantee.
            for job, entry, _ in live:
                bound = snapshots[job["id"]]
                attrs = _file(job, entry, writable=True, expected=bound)
                if any(bound[k] != v for k, v in attrs.items()):
                    raise Problem("脱离下载器时合集文件已变化，已保留文件")
        return {**row, "snapshot": json.dumps(snapshots[row["id"]])}

    @staticmethod
    def unlink(row, qb):
        snap, entry = _json(row["snapshot"]), _entry(row)
        if snap.get("detached") is not True:
            raise Problem("未确认合集安全脱离，拒绝删除")
        _task(qb, row, [], 0, True)
        name = Path(entry["name"]).name
        with _parent(row, entry, writable=True) as parent:
            directory = os.fstat(parent)
            pack = guard._directory(guard.media_path(row["save_path"]))
            if ((directory.st_dev, directory.st_ino) != (snap["parent_dev"], snap["parent_ino"])
                    or (pack.st_dev, pack.st_ino) != (snap["pack_dev"], snap["pack_ino"])):
                raise Problem("合集目录已被替换")
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            with os.fdopen(os.open(name, flags, dir_fd=parent), "rb") as video:
                attrs = _attributes(os.fstat(video.fileno()))
                if (any(snap.get(k) != v for k, v in attrs.items())
                        or _attributes(os.stat(name, dir_fd=parent, follow_symlinks=False)) != attrs):
                    raise Problem("合集文件已被替换")
                os.unlink(name, dir_fd=parent)

    @staticmethod
    def missing(row, snap):
        entry = _entry(row)
        with _parent(row, entry) as parent:
            directory = os.fstat(parent)
            pack = guard._directory(guard.media_path(row["save_path"]))
            if (snap.get("detached") is not True or entry["name"] != snap.get("name")
                    or (pack.st_dev, pack.st_ino) != (snap["pack_dev"], snap["pack_ino"])
                    or (directory.st_dev, directory.st_ino) != (snap["parent_dev"], snap["parent_ino"])):
                raise Problem("合集目录或文件记录已变化")
            try:
                os.stat(Path(entry["name"]).name, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                return True
            return False
