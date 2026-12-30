"""Episode delivery with a durable reservation and one stopped add per infohash."""
import json
import secrets
import sqlite3
import time
from pathlib import PurePosixPath

from . import move_guard, pack_meta, replacement, source_movie, source_stall
from .clients import Problem, standard_video_name, valid_path
from .metainfo import verify_torrent
from .pack_download import _CHECKING, _RUNNING, _STOPPED, check_fresh_path


def layout(pick):
    """Do not use metainfo indices as qB indices. Resolve the latter after the stopped add."""
    files = pick["audit"]["files"]
    entries = []
    for f in files:
        if f["role"] == "填充":
            continue
        if f["size"] <= 0:
            raise Problem("无法安全映射大小为零的文件")
        n = f["episode"] if f["role"] == "视频" else None
        dest = ""
        if n in pick["episodes"]:
            dest = standard_video_name(pick["canonical"], pick["season"], n, PurePosixPath(f["path"]).suffix)
            pack_meta._component(dest)
        entries.append(dict(name=f["path"], size=f["size"], episode=n, dest=dest))
    targets = {e["episode"]: e["dest"] for e in entries if e["dest"]}
    if not targets or set(targets) != set(pick["episodes"]):
        raise Problem("种子文件与指定集号不一致")
    if any(e["dest"] and any(other is not e and other["name"].split("/")[0].casefold() == e["dest"].casefold()
                             for other in entries) for e in entries):
        raise Problem("统一命名与种子内其他文件冲突")
    return entries, [targets[n] for n in pick["episodes"]]


def check_duplicate(db, value):
    if db.execute("""SELECT 1 FROM jobs WHERE hash=?1
                  UNION ALL SELECT 1 FROM manual_downloads WHERE hash=?1 AND state!='failed'
                  UNION ALL SELECT 1 FROM seed_jobs WHERE hash=?1 AND state!='removed'
                  UNION ALL SELECT 1 FROM source_pending WHERE hash=?1
                  UNION ALL SELECT 1 FROM pack_pending WHERE hash=?1""", (value,)).fetchone():
        raise Problem("此 Hash 已登记，保留原任务和选集", status=409)


def available(sub, manual):
    return sub and not sub["removed"] and (manual or (sub["active"] and sub["multi"]))


def reserve(store, qb, sub, pick, manual, entries, path, tag, config, switch=None):
    value = pick["audit"]["hash"]
    now = time.time()
    try:
        with store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute("""SELECT * FROM subscriptions WHERE id=? AND NOT EXISTS
                (SELECT 1 FROM subscription_moves WHERE subscription_id=subscriptions.id)""", (sub["id"],)).fetchone()
            if (not available(current, manual) or store.config() != config
                    or any(current[k] != sub[k] for k in ("media_id", "season", "save_path", "active", "multi", "source_free"))
                    or current["locked_resolution"] and current["locked_resolution"] != pick["lock"]):
                raise Problem("订阅或下载器已变更，请重新核验")
            check_duplicate(db, value)
            if store.manual_overlap(db, sub, pick["episodes"]):
                raise Problem("手动合集已覆盖所选集号")
            if current["resolution_mode"] == "consistent":
                db.execute("UPDATE subscriptions SET locked_resolution=? WHERE id=?", (pick["lock"], sub["id"]))
            # Manual requests on already paused subscriptions may finish while paused.
            mode = 2 if manual and not current["active"] else int(manual)
            db.execute("""INSERT INTO source_pending(hash,subscription_id,tag,downloader,manifest,manual)
                       VALUES(?,?,?,?,?,?)""", (value, sub["id"], tag, replacement.downloader(qb), json.dumps(entries), mode))
            if not manual:
                source_stall.register(db, sub, pick, switch)
            for n in pick["episodes"]:
                jid = db.execute("""INSERT INTO jobs(media_id,season,torrent_id,title,release_name,label,hash,
                          save_path,created,updated,tried,selection_note,multi,source_site,source_kind)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,1,?,?)""",
                    (sub["media_id"], sub["season"], int(pick["id"]), sub["title"], pick["title"], str(n), value,
                     path, now, now, now, "正在核对下载器归属、选集和文件名", pick["site"], pick["kind"])).lastrowid
                # Keep the original reservation until the new stopped task is fully configured.
                if switch is None:
                    db.execute("INSERT INTO episodes VALUES(?,?,?,?)", (sub["media_id"], sub["season"], n, jid))
                db.execute("""INSERT INTO cleanup_files(job_id,subscription_id,included,owner_tag,registered_hash,reason)
                           VALUES(?,?,0,?,?,'多站保种保护')""", (jid, sub["id"], tag, value))
    except sqlite3.IntegrityError:
        raise Problem("资源或集号已有任务，请重新核验", status=409) from None


def _state(entries, files):
    # Once the mapping has been persisted, accept exactly the original or the planned
    # path at each index. This also recovers an interrupted sequence of renames.
    if len(files) != len(entries):
        raise Problem("下载器文件数发生变化")
    actual = {f.get("index"): f for f in files}
    skip, enable, rename = [], [], []
    for e in entries:
        i = e["index"]
        f = actual.get(i)
        if not f or f.get("size") != e["size"] or type(f.get("priority")) is not int or f["priority"] not in (0, 1, 4, 6, 7):
            raise Problem("无法核对文件索引、大小或优先级")
        name = "/".join(pack_meta._qb_path(f.get("name")))
        if name not in (e["name"], e["dest"]):
            raise Problem("下载器文件路径与核验结果不一致")
        if not e["dest"]:
            if f["priority"]:
                skip.append(i)
        elif not f["priority"]:
            enable.append(i)
        elif ".unwanted" in f["name"].split("/"):
            raise Problem("等待下载器恢复选中文件")
        elif name != e["dest"]:
            rename.append((name, e["dest"]))
    return skip, enable, rename


def reconcile(store, qb, sub, value, *, just_added=False, switch=None):
    plans = store.rows("SELECT * FROM source_pending WHERE hash=? AND subscription_id=?", (value, sub["id"]))
    if not plans:
        return True
    plan = plans[0]
    previous = store.rows("SELECT previous FROM source_health WHERE hash=? AND previous!=''", (value,))
    staged = bool(previous and not plan["armed"])
    if staged and not switch:
        # Never repeat an uncertain stop or start a staged task after a process interruption.
        source_stall.cancel(store, value, "换源中断，请核对两份任务，未自动重试")
        raise Problem("换源中断，请核对两份任务，未自动重试")
    jobs = store.rows("""SELECT j.*,coalesce(e.n,CAST(j.label AS INTEGER)) AS n FROM jobs j
                       JOIN cleanup_files c ON c.job_id=j.id LEFT JOIN episodes e ON e.job_id=j.id
                       WHERE j.multi=1 AND j.state='pending' AND (e.n IS NOT NULL OR ?)
                       AND c.owner_tag=? AND c.subscription_id=? AND j.hash=?""", (staged, plan["tag"], sub["id"], value))
    entries = json.loads(plan["manifest"])
    if (not jobs or replacement.downloader(qb) != plan["downloader"]
            or {j["n"] for j in jobs} != {e["episode"] for e in entries if e["dest"]}):
        raise Problem("下载器或预留集号已变更")
    first = jobs[0]
    proof = json.loads(first["speed_json"] or "{}").get("owner") or dict(
        hash=value, tag=plan["tag"], downloader=plan["downloader"])

    def owned(*, allow_missing=False):
        current = store.current(sub["id"])
        if (not available(current, plan["manual"]) or (plan["manual"] == 1 and not current["active"])
                or current["save_path"] != sub["save_path"]
                or store.moving(sub["id"])):
            raise Problem("订阅状态或目录已变更，暂停核对")
        task = qb.find(value)
        if not task:
            if allow_missing:
                return None
            raise Problem("未确认下载器接收，保留占位且不重复添加")
        replacement.verify_task(first, proof, task)
        return task

    configured = False
    for attempt in range(12):
        if attempt:
            time.sleep(.2)
        # qB acknowledges the POST before its task list necessarily contains the hash.
        task = owned(allow_missing=just_added and attempt < 11)
        if not task:
            continue
        state = task.get("state")
        if state in _CHECKING:
            continue
        if state not in _STOPPED and not plan["armed"]:
            raise Problem("任务未保持暂停，未修改文件或选择")
        files = qb.files(value)
        if not files:
            continue
        if "index" not in entries[0]:
            entries = pack_meta.match_files(entries, files)
            for e in entries:
                e["name"] = "/".join(pack_meta._qb_path(e["name"]))
            proof["added"] = task["added_on"]
            with store.db() as db:
                db.execute("UPDATE source_pending SET manifest=? WHERE hash=?", (json.dumps(entries), value))
                db.execute("UPDATE jobs SET speed_json=? WHERE hash=? AND multi=1 AND state='pending'",
                           (json.dumps(dict(owner=proof)), value))
                originals = json.dumps({str(e["index"]): e["name"] for e in entries})
                db.executemany("INSERT OR IGNORE INTO subtitle_meta(job,hash,originals) VALUES(?,?,?)",
                               [(str(j["id"]), value, originals) for j in jobs])
        skip, enable, rename = _state(entries, files)
        if not (skip or enable or rename):
            break
        if plan["armed"]:
            raise Problem("已确认的选集或文件名发生变化，请核对下载器")
        if not configured:
            if rename:
                move_guard.check_rename_conflicts(qb, task, {name for pair in rename for name in pair})
                for root in {task["save_path"], task.get("download_path")} - {"", None}:
                    move_guard.check_dest(qb, root, [[dest, 0, True] for _, dest in rename], {})
            for indices, priority in ((skip, 0), (enable, 1)):
                if indices and owned()["state"] in _STOPPED:
                    qb.set_file_priority(value, indices, priority)
            for old, dest in rename:
                if owned()["state"] not in _STOPPED:
                    raise Problem("任务已启动，停止改名")
                qb.rename_file(value, old, dest)
            configured = True
    else:
        return False
    if staged:
        switch.handoff(value, jobs, owned())
    elif not plan["armed"]:
        store.write("UPDATE source_pending SET armed=1 WHERE hash=?", (value,))
    task = owned()
    started_here = task["state"] in _STOPPED and task.get("progress") != 1
    if started_here:
        if previous:
            if not switch:
                raise Problem("换源启动结果不明，请手动核对费用、保种要求及下载器状态，未重复启动")
            source_stall.confirm_stopped(store, qb, previous[0]["previous"])
            if not source_stall.idle(owned(), source_stall.STOPPED):
                raise Problem("替代任务状态已变化，未自动启动")
        qb.start(value)
    for attempt in range(12):
        if attempt:
            time.sleep(.2)
        task = owned()
        state = task.get("state")
        if state in _CHECKING or state == "moving" or (state in _STOPPED and task.get("progress") != 1):
            continue
        if state not in _RUNNING:
            raise Problem("未能确认下载器已启动")
        try:
            files = qb.files(value)
            if any(_state(entries, files)):
                raise Problem("启动后文件选择异常")
        except Problem as exc:
            # Only the job we just started may be paused here, never a pre-existing task.
            if started_here and source_stall.idle(owned(), ("stalledDL", "downloading")):
                qb.stop(value)
            raise Problem(f"{exc}，请在下载器核对") from None
        break
    else:
        return False
    by_episode = {e["episode"]: e for e in entries if e["dest"]}
    with store.db() as db:
        seen = source_stall.transferred(task) or any(source_stall.transferred(f) for f in files)
        db.execute("UPDATE source_health SET layout=?,transferred=max(transferred,?) WHERE hash=?",
                   (source_stall.layout_id(entries), int(seen), value))
        note = "已核验文件与命名，保种义务待核实"
        if previous:
            status = source_stall.confirmed(db, value, jobs)
            note = status + " · 停滞后已跨站换源，原任务和文件保留 · " + note
        for job in jobs:
            f = by_episode[job["n"]]
            pack = dict(index=f["index"], name=f["dest"], episode=job["n"], size=f["size"], root=sub["save_path"])
            db.execute("""UPDATE jobs SET state='sent',actual_path=save_path,updated=?,name_checked=1,
                       pack_json=?,selection_note=? WHERE id=? AND state='pending'""",
                       (time.time(), json.dumps(pack) if len(entries)>1 else "", note, job["id"]))
            db.execute("UPDATE cleanup_files SET source_name=? WHERE job_id=?", (f["dest"], job["id"]))
        db.execute("DELETE FROM source_pending WHERE hash=?", (value,))
    return True


def preflight(qb, root, pick, raw, *, isolated=False):
    value = pick["audit"]["hash"]
    verify_torrent(raw, value)
    entries, names = layout(pick)
    if names != pick["names"]:
        raise Problem("命名计划发生变化")
    tag = "colafollow-" + secrets.token_hex(16)
    path = root
    if len(entries) > 1 or isolated:
        folder = tag if len(entries) > 1 else "cola-retry-" + secrets.token_hex(16)
        path = valid_path(path.rstrip("/") + "/" + folder)
        check_fresh_path(path)
    listing = qb.directory_entries(path)
    if listing is None:
        raise Problem("需要能核对目录内容的 qBittorrent 5 或更高版本")
    used = {name.removesuffix(".!qB").casefold() for name in listing}
    paths = list(dict.fromkeys(names + [e["name"] for e in entries]))
    if ((len(entries)>1 or isolated) and used) or any(name.casefold() in used for name in paths):
        raise Problem("目标目录已存在同名文件，未覆盖")
    source_movie.check_destination(qb, path, value, paths)
    return entries, path, tag


def deliver(store, qb, sub, pick, raw, manual, config, prepared=None, *, switch=None):
    value = pick["audit"]["hash"]
    entries, path, tag = prepared or preflight(qb, sub["save_path"], pick, raw)
    if qb.find(value) is not None:
        raise Problem("下载器已有此种子，未改动原任务")
    reserve(store, qb, sub, pick, manual, entries, path, tag, config, switch)
    try:
        qb.add(raw, path, stopped=True, tag=tag, keep_seeding=True)
    except Problem:
        pass  # A lost POST response must never trigger a second add.
    try:
        if reconcile(store, qb, sub, value, just_added=True, switch=switch):
            return dict(state="sent", message="已按核验结果命名并确认启动")
    except Problem as exc:
        if switch:
            source_stall.cancel(store, value, str(exc))
            raise
        store.write("UPDATE jobs SET selection_note=? WHERE hash=? AND multi=1 AND state='pending'", (str(exc), value))
        return dict(state="pending", message="待核对 · " + str(exc))
    if switch:
        source_stall.cancel(store, value, "替代任务未确认，已保留原任务")
        raise Problem("替代任务未确认，请核对下载器")
    return dict(state="pending", message="等待下载器确认选集、命名和启动")
