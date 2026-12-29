"""Selective multi-file downloads. Never start a torrent with an unverified selection."""
import json
import os
import secrets
import sqlite3
import time
from pathlib import PurePosixPath

from . import cleanup_guard as guard
from . import move_guard, pack_meta, replacement
from .cleanup import identity
from .clients import Problem, info_hash, standard_video_name, valid_path
from .episodes import format_episodes
from .metainfo import verify_torrent


_STOPPED = {"pausedDL", "stoppedDL", "pausedUP", "stoppedUP"}
_CHECKING = {"checkingResumeData", "checkingDL", "checkingUP", "allocating"}
_RUNNING = {"queuedDL", "stalledDL", "downloading", "forcedDL", "queuedUP", "stalledUP",
            "uploading", "forcedUP", "stoppedUP", "pausedUP"}


def prepare(site, release, value, season, nums):
    data = site.torrent(release["id"])
    verify_torrent(data, value)
    return data, pack_meta.manifest(data, season, nums, require_pieces=True)


def check_fresh_path(path):
    """The random download directory must not be an existing directory or a link."""
    if not guard.ready()[0]:
        return False
    try:
        target = guard.media_path(path)
    except Problem:
        if path.startswith(os.environ["COLA_QB_ROOT"].rstrip("/") + "/"):
            raise
        return False
    if os.path.lexists(target):
        raise Problem("下载专属目录已存在，已停止添加")
    return True


def reserve(store, sub, release, value, entries, wanted, qb):
    tag = "cola-" + secrets.token_hex(16)
    path = valid_path(sub["save_path"].rstrip("/") + "/" + tag)
    mapped = check_fresh_path(path)
    now = time.time()
    downloader = identity(qb)
    try:
        with store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            rule = db.execute("""SELECT r.days FROM subscriptions s JOIN cleanup_rules r ON r.subscription_id=s.id
                WHERE s.id=? AND s.active=1 AND s.removed=0 AND s.save_path=?
                AND NOT EXISTS(SELECT 1 FROM subscription_moves WHERE subscription_id=s.id)""",
                (sub["id"], sub["save_path"])).fetchone()
            if not rule:
                raise Problem("订阅已变化，取消添加合集")
            if db.execute("SELECT 1 FROM seed_jobs WHERE hash=? AND state IN ('pending','removing')",
                          (value,)).fetchone():
                raise Problem("自动补种任务待核实，请稍后重试")
            if db.execute("""SELECT 1 FROM jobs WHERE hash=?1 AND multi=1
                           UNION ALL SELECT 1 FROM manual_downloads WHERE hash=?1 AND source_kind!='' AND state!='failed'""",
                          (value,)).fetchone():
                raise Problem("多站任务已登记此种子，保留原选集")
            if store.manual_overlap(db, sub, wanted):
                raise Problem("已由手动合集覆盖，请重新检查缺集")
            db.execute("""INSERT INTO pack_pending(hash,subscription_id,tag,manifest,downloader)
                          VALUES(?,?,?,?,?)""", (value, sub["id"], tag, json.dumps(entries), downloader))
            for entry in entries:
                episode = entry["episode"]
                if episode not in wanted:
                    continue
                meta = {**entry, "index": None, "root": sub["save_path"]}
                cursor = db.execute("""INSERT INTO jobs(media_id,season,torrent_id,title,release_name,
                            label,hash,save_path,pack_json,created,updated,selection_note)
                        VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (sub["media_id"], sub["season"], release["id"], sub["title"], release["release_name"],
                     str(episode), value, path, json.dumps(meta), now, now, "正在核对合集文件选择"))
                jid = cursor.lastrowid
                db.execute("INSERT INTO episodes VALUES(?,?,?,?)", (sub["media_id"], sub["season"], episode, jid))
                db.execute("""INSERT INTO cleanup_files(job_id,subscription_id,included,owner_tag,registered_hash,
                            source_name,downloader,reason) VALUES(?,?,?,?,?,?,?,?)""",
                    (jid, sub["id"], int(mapped and rule["days"] > 0), tag, value, entry["name"],
                     downloader if mapped else "", "" if mapped else "提交时无法验证合集目录归属，不自动清理"))
    except sqlite3.IntegrityError:
        raise Problem("已存在同一合集或集号的预订，等待下一次核对") from None


def _owned(task, row, tag):
    if (row["hash"] not in {info_hash(task.get(k)) for k in ("hash", "infohash_v1", "infohash_v2")}
            or not guard._owner_matches(task, tag) or task.get("save_path") != row["save_path"]
            or task.get("auto_tmm") or type(task.get("added_on")) is not int
            or abs(task["added_on"] - row["tried"]) > 120):
        raise Problem("合集任务、专属标签或目录不匹配，未修改下载器")
    if row.get("speed_json"):
        try:
            owner = json.loads(row["speed_json"]).get("owner")
        except (AttributeError, TypeError, ValueError):
            owner = None
        if (not isinstance(owner, dict) or owner.get("added") != task["added_on"]
                or owner.get("tag") != tag or owner.get("hash") != row["hash"]):
            raise Problem("合集任务添加时间或标记已变化，未修改下载器")


def _layout(entries, files, wanted, row):
    """Pin the full qB index mapping before the first rename, including skipped files."""
    mapped = pack_meta.match_files(entries, files)
    roots = {}
    for entry in mapped:
        parts = pack_meta._qb_path(entry["name"])
        entry["name"] = "/".join(parts)
        roots.setdefault(move_guard.key(parts[0]), set()).add(entry["index"])
    for entry in mapped:
        n = entry["episode"]
        if n not in wanted:
            continue
        ext = PurePosixPath(entry["name"]).suffix
        dest = pack_meta._component(standard_video_name(row["title"], row["season"], n, ext))
        owners = roots.setdefault(move_guard.key(dest), set())
        if owners and (owners != {entry["index"]} or entry["name"] != dest):
            raise Problem("合集统一命名与其他文件或目录冲突，未启动下载")
        owners.add(entry["index"])
        if dest != entry["name"]:
            entry["original"] = entry["name"]
            entry["name"] = dest
    return mapped


def _mapped_files(entries, files):
    # Already armed reservations made by older versions retain their original paths.
    if "index" not in entries[0]:
        return pack_meta.match_files(entries, files), []
    if not isinstance(files, list) or len(files) != len(entries):
        raise Problem("合集文件数量已变化")
    actual = {}
    for f in files:
        if (not isinstance(f, dict) or type(f.get("index")) is not int or f["index"] in actual
                or type(f.get("size")) is not int):
            raise Problem("合集文件索引或大小无效")
        actual[f["index"]] = f
    rename = []
    for entry in entries:
        f = actual.get(entry["index"])
        if not f or f["size"] != entry["size"]:
            raise Problem("合集文件索引或大小已变化")
        name = "/".join(pack_meta._qb_path(f["name"]))
        if name != entry["name"]:
            if name != entry.get("original"):
                raise Problem("合集文件路径与已核验的选集不符")
            rename.append((name, entry["name"]))
        if ".unwanted" in f["name"].split("/") and f.get("priority"):
            raise Problem("已选视频仍在下载器的忽略目录中，等待下次检查")
    return entries, rename


def _selection(entries, files, wanted):
    mapped, rename = _mapped_files(entries, files)
    selected = {f["episode"]: f for f in mapped if f["episode"] in wanted}
    if selected.keys() != wanted:
        raise Problem("合集没有完整覆盖所需集号")
    priorities = {f["index"]: f.get("priority") for f in files}
    if any(type(p) is not int or p not in (0, 1, 4, 6, 7) for p in priorities.values()):
        raise Problem("无法核对合集中文件的下载优先级")
    skip = [f["index"] for f in mapped if f["episode"] not in wanted and priorities[f["index"]] != 0]
    enable = [f["index"] for f in selected.values() if priorities[f["index"]] == 0]
    for entry in selected.values():
        entry["name"] = entry["name"].removesuffix(".!qB")
        if not enable and ".unwanted" in entry["name"].split("/"):
            raise Problem("已选视频仍在下载器的忽略目录中，等待下次检查")
    return selected, skip, enable, rename


def _rename(qb, row, tag, task, rename):
    move_guard.check_rename_conflicts(qb, task, {name for pair in rename for name in pair})
    for root in {task["save_path"], task.get("download_path")} - {"", None}:
        move_guard.check_dest(qb, root, [[dest, 0, True] for _, dest in rename], {})
    for old, dest in rename:
        current = qb.find(row["hash"])
        if not current:
            raise Problem("合集任务不可见，已停止改名")
        _owned(current, row, tag)
        if current.get("state") not in _STOPPED or current.get("download_path") != task.get("download_path"):
            raise Problem("合集未保持暂停或临时目录变化，已停止改名")
        qb.rename_file(row["hash"], old, dest)


def _release_unsubmitted(store, plan, jobs):
    """A vanished source must not reserve missing episodes forever. Never release an armed pack."""
    with store.db() as db:
        db.execute("BEGIN IMMEDIATE")
        removed = db.execute("DELETE FROM pack_pending WHERE hash=? AND tag=? AND armed=0",
                             (plan["hash"], plan["tag"]))
        if removed.rowcount != 1:
            raise Problem("合集提交状态已变化，请重新核对")
        for job in jobs:
            removed = db.execute("""DELETE FROM jobs WHERE id=? AND hash=? AND state='pending'
                                AND pack_json!='' AND tried=? AND actual_path='' AND EXISTS (
                                SELECT 1 FROM cleanup_files WHERE job_id=jobs.id AND owner_tag=?
                                AND requested IS NULL AND snapshot IS NULL)""",
                                 (job["id"], plan["hash"], job["tried"], plan["tag"]))
            if removed.rowcount != 1:
                raise Problem("合集提交记录已变化，已保留原记录")


def previous_pending(store, sub, start):
    """Removed subscriptions may leave reservations. Never adopt or start their torrents."""
    old = store.rows("""SELECT p.* FROM pack_pending p JOIN subscriptions s ON p.subscription_id=s.id
                        WHERE s.removed=1 AND s.media_id=? AND s.season=?""", (sub["media_id"], sub["season"]))
    uncertain = set()
    for plan in old:
        jobs = store.rows("""SELECT j.*,e.n FROM jobs j JOIN cleanup_files c ON c.job_id=j.id
                            JOIN episodes e ON e.job_id=j.id WHERE c.owner_tag=?""", (plan["tag"],))
        relevant = {job["n"] for job in jobs if job["n"] >= start}
        if not relevant:
            continue
        if plan["armed"] or any(job["tried"] for job in jobs):
            uncertain.update(relevant)
        else:
            _release_unsubmitted(store, plan, jobs)
    return uncertain


def deliver(store, sub, site, qb, value, data=None):
    """Resume the same stopped task even after a lost add/priority/start acknowledgement."""
    pending = store.rows("SELECT * FROM pack_pending WHERE hash=? AND subscription_id=?", (value, sub["id"]))
    if not pending:
        raise Problem("无法核对合集预订")
    plan = pending[0]
    tag = plan["tag"]
    jobs = store.rows("""SELECT j.*,c.subscription_id,c.registered_hash,e.n FROM jobs j
                      JOIN cleanup_files c ON c.job_id=j.id LEFT JOIN episodes e ON e.job_id=j.id
                      WHERE c.owner_tag=?""", (tag,))
    if (not jobs or identity(qb) != plan["downloader"] or any(
            job["subscription_id"] != sub["id"] or job["registered_hash"] != value or job["hash"] != value
            or job["state"] != "pending" or not job["pack_json"] or str(job["n"]) != job["label"]
            or job["save_path"] != sub["save_path"].rstrip("/") + "/" + tag for job in jobs)):
        raise Problem("下载器或合集预订已变化，未启动任务")
    row = jobs[0]
    wanted = {int(job["label"]) for job in jobs}
    entries = json.loads(plan["manifest"])
    task = qb.find(value)
    if not task:
        if plan["armed"] or "index" in entries[0]:
            raise Problem("已选集的任务暂时不可见，请核对下载器")
        if row["tried"] and time.time() - row["tried"] < 120:
            return False
        check_fresh_path(row["save_path"])
        if data is None:
            try:
                data = site.torrent(row["torrent_id"])
            except Problem as exc:
                if exc.code in ("not_found", "gone", "permission_denied") and qb.find(value) is None:
                    _release_unsubmitted(store, plan, jobs)
                    raise Problem("未提交的合集已不可用，重新匹配其他版本", "pack_unavailable") from None
                raise
            verify_torrent(data, value)
        tried = time.time()
        with store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("""SELECT 1 FROM pack_pending p JOIN subscriptions s ON p.subscription_id=s.id
                              WHERE p.tag=? AND p.armed=0 AND s.id=? AND s.removed=0 AND s.active=1
                              AND s.save_path=? AND NOT EXISTS (
                                  SELECT 1 FROM subscription_moves WHERE subscription_id=s.id)""",
                              (tag, sub["id"], sub["save_path"])).fetchone():
                return False
            changed = db.execute("""UPDATE jobs SET tried=? WHERE hash=? AND state='pending' AND id IN
                                 (SELECT job_id FROM cleanup_files WHERE owner_tag=?)""", (tried, value, tag))
            if changed.rowcount != len(jobs):
                raise Problem("合集预订已变化，未提交下载器")
        row["tried"] = tried
        qb.add(data, row["save_path"], stopped=True, tag=tag)
    configured = renamed = False
    for i in range(18):
        if i:
            time.sleep(.2)
        task = qb.find(value)
        if not task or task.get("state") in _CHECKING:
            continue
        _owned(task, row, tag)
        stopped = task.get("state") in _STOPPED
        if not stopped and not plan["armed"]:
            qb.stop(value)
            raise Problem("下载器未保持合集暂停，无法安全设置文件优先级")
        try:
            files = qb.files(value)
            if not files and stopped:
                continue
            if not plan["armed"] and "index" not in entries[0]:
                entries = _layout(entries, files, wanted, row)
                owner = dict(hash=value, added=task["added_on"], tag=tag, downloader=replacement.downloader(qb))
                row["speed_json"] = json.dumps(dict(owner=owner))
                with store.db() as db:
                    changed = db.execute("""UPDATE pack_pending SET manifest=? WHERE tag=? AND armed=0
                                          AND manifest=?""", (json.dumps(entries), tag, plan["manifest"]))
                    if changed.rowcount != 1:
                        raise Problem("合集预订已变化，请重新检查")
                    db.execute("UPDATE jobs SET speed_json=? WHERE id IN (SELECT job_id FROM cleanup_files WHERE owner_tag=?)",
                               (row["speed_json"], tag))
            selected, skip, enable, rename = _selection(entries, files, wanted)
            if plan["armed"] and (skip or enable or rename or any(
                    json.loads(j["pack_json"]) != dict(selected[j["n"]], root=sub["save_path"]) for j in jobs)):
                raise Problem("已确认的合集选集发生变化，请在下载器中核对")
        except Problem:
            if not stopped:
                qb.stop(value)
            raise
        if not skip and not enable:
            if rename:
                if not renamed:
                    _rename(qb, row, tag, task, rename)
                    renamed = True
                continue
            break
        if not configured:
            if skip:
                qb.set_file_priority(value, skip, 0)
            if enable:
                qb.set_file_priority(value, enable, 1)
            configured = True
    else:
        raise Problem("合集选集或统一命名尚未核实，等待下次检查")
    # Persist the approved selection before start. A retry may observe it already running.
    proof = json.dumps({"owner": {"hash": value, "added": task["added_on"], "tag": tag,
                                   "downloader": replacement.downloader(qb)}})
    row["speed_json"] = proof
    if not plan["armed"]:
        with store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            for job in jobs:
                f = selected[int(job["label"])]
                meta = dict(f, root=sub["save_path"])
                db.execute("UPDATE jobs SET pack_json=?,speed_json=? WHERE id=?", (json.dumps(meta), proof, job["id"]))
                db.execute("UPDATE cleanup_files SET source_name=? WHERE job_id=?", (f["name"], job["id"]))
            db.execute("UPDATE pack_pending SET armed=1 WHERE tag=?", (tag,))
    live = store.current(sub["id"])
    if not live or not live["active"] or live["save_path"] != sub["save_path"] or store.moving(sub["id"]):
        return False
    if stopped:
        qb.start(value)
    # A successful HTTP response does not prove that qB accepted the start.
    for i in range(12):
        if i:
            time.sleep(.2)
        current = qb.find(value)
        if not current:
            continue
        _owned(current, row, tag)
        state = current.get("state")
        if state in _CHECKING or state in ("stoppedDL", "pausedDL", "moving"):
            continue
        if state not in _RUNNING or (state in _STOPPED and current.get("progress") != 1):
            raise Problem("合集下载状态异常，尚未确认启动")
        try:
            actual, skip, enable, rename = _selection(entries, qb.files(value), wanted)
            if actual != selected or skip or enable or rename:
                raise Problem("启动后合集文件选择发生变化")
        except Problem as exc:
            qb.stop(value)
            raise Problem(f"{exc}，已请求暂停合集") from None
        break
    else:
        raise Problem("等待下载器确认合集已启动")
    note = "合集已选第 " + format_episodes(wanted) + " 集"
    if "index" in entries[0]:
        note += "，已统一命名"
    with store.db() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""UPDATE jobs SET state='sent',actual_path=save_path,updated=?,selection_note=?,name_checked=1,speed_json=?
                    WHERE state='pending' AND id IN (SELECT job_id FROM cleanup_files WHERE owner_tag=?)""",
                   (time.time(), note, proof, tag))
        db.execute("DELETE FROM pack_pending WHERE tag=?", (tag,))
    return True
