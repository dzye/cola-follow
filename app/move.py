"""Move a subscription through qBittorrent, without touching media or recreating torrents."""
import hmac
import json
import secrets
import threading
import time
from pathlib import PurePosixPath

from . import move_guard as guard
from .cleanup import JOBS as CLEANUP_JOBS, fingerprint, identity
from .clients import Problem, info_hash
from .tracker import speed_history


UNKNOWN_PATH = "未确认迁移结果，请在 qBittorrent 核对实际保存目录"


# The reservation link is stable even if the user removes and re-adds the same
# season. Never select tasks by title, directory, or the last 50 dashboard rows.
JOBS = """SELECT j.id,j.hash,j.label,j.save_path,j.actual_path,j.state,j.tried,
                 j.replacement_json,j.prepare_new,j.speed_json,c.owner_tag,c.registered_hash,c.requested
          FROM jobs j JOIN cleanup_files c ON c.job_id=j.id
          WHERE c.subscription_id=? ORDER BY j.id"""


class Moves:
    def __init__(self, tracker):
        self.tracker = tracker
        self.store = tracker.store
        self.lock = tracker.cleanup.lock
        self.secret = secrets.token_bytes(32)
        # A POST may have succeeded just before a restart. Require a fresh
        # inventory and explicit retry instead of blindly replaying it.
        self.store.write("""UPDATE subscription_moves SET state='failed',
            message='服务已重启，请核对 qBittorrent 后重试，将跳过已迁移的任务'
            WHERE state='moving'""")

    def _snapshot(self, sid):
        sub = self.store.current(sid)
        if not sub:
            raise Problem("找不到这个订阅")
        if sid in self.tracker.scanning:
            raise Problem("正在检查该订阅，请等本次检查结束后再迁移", status=409)
        moves = self.store.rows("SELECT * FROM subscription_moves WHERE subscription_id=?", (sid,))
        if moves and moves[0]["state"] == "moving":
            raise Problem("该订阅正在迁移，请勿重复提交", status=409)
        config = self.store.config()
        if self.store.rows("SELECT 1 FROM pack_pending WHERE subscription_id=? LIMIT 1", (sid,)):
            raise Problem("合集选集或提交尚未确认，请等下载器确认后再迁移")
        jobs = self.store.rows(JOBS, (sid,))
        # Bind new ownership evidence without adding fields to the fingerprint
        # of a suspended 1.6.0 move or including unrelated speed samples.
        for job in jobs:
            owner = speed_history(job).get("owner")
            del job["speed_json"]
            if owner is not None:
                job["owner"] = owner
        packs = self.store.rows(CLEANUP_JOBS + " WHERE c.subscription_id=? AND j.pack_json!='' ORDER BY j.id", (sid,))
        if packs:
            jobs = guard.group_packs(jobs, packs)
            if self.store.rows("""WITH owned AS (
                    SELECT j.hash, c.owner_tag FROM jobs j JOIN cleanup_files c ON c.job_id=j.id
                    WHERE c.subscription_id=? AND j.pack_json!='' AND j.state!='cleaned')
                SELECT 1 FROM jobs j JOIN cleanup_files c ON c.job_id=j.id
                WHERE c.subscription_id!=? AND
                    (j.hash IN (SELECT hash FROM owned) OR c.owner_tag IN (SELECT owner_tag FROM owned))
                LIMIT 1""", (sid, sid)):
                raise Problem("其他订阅共用该合集的任务或标签，无法安全迁移")
        return sub["save_path"], jobs, moves, config, self.tracker.cleanup.move_preview(sid)

    def _plan(self, qb, snapshot, target):
        source, jobs, moves, config, _ = snapshot
        previous = json.loads(moves[0]["plan"]) if moves else None
        if not previous and guard.directory(source) == target:
            raise Problem("新目录与当前目录相同")
        downloader = fingerprint([config.get("qb_url"), config.get("qb_user")])
        version = fingerprint([source, jobs, downloader])
        if previous and previous["version"] != version:
            raise Problem("下载器或订阅任务已变化，请先核对原迁移记录")
        prior = {t["id"]: t for t in previous["tasks"]} if previous else {}
        pending, tasks = [], []
        skipped = external = 0
        inventory = None
        for job in jobs:
            if job["state"] == "cleaned":
                skipped += 1
                continue
            if job["state"] == "existing":
                external += 1
                continue
            if (job["state"] not in ("pending", "sent") or job["replacement_json"]
                    or job["prepare_new"] or job["requested"] is not None):
                raise Problem(f"第 {job['label']} 集正在清理或换源，请处理完再迁移")
            if job["state"] == "pending" and not job["tried"]:
                pending.append(job["id"])
                continue
            if inventory is None:
                inventory = qb.find_many()
            value = info_hash(job["hash"])
            row = inventory.get(value)
            label = job["label"]
            if not value or not row:
                raise Problem(f"第 {label} 集在 qBittorrent 中找不到，请先核对任务或等待提交确认")
            if job.get("pack") and job["pack"]["downloader"] and job["pack"]["downloader"] != identity(qb):
                raise Problem("合集的下载器或目录映射已改变，请先核对归属")
            canonical, added = info_hash(row.get("hash")), row.get("added_on")
            if (not canonical or value not in {info_hash(row.get(k)) for k in ("hash", "infohash_v1", "infohash_v2")}
                    or not job["tried"] or type(added) is not int or abs(added - job["tried"]) > 120
                    or (job["owner_tag"] and job["registered_hash"] != value)):
                raise Problem(f"第 {label} 集与原提交记录不符，请先核对任务归属")
            current = guard.directory(row.get("save_path"))
            old = prior.get(job["id"])
            allowed = {guard.directory(job["actual_path"] or job["save_path"])}
            if "pack" not in job:
                allowed.add(target)
            if old:
                allowed.update((old["source"], guard.destination(old, previous["target"])))
            if current not in allowed:
                raise Problem(f"第 {label} 集在 qBittorrent 中的目录与记录不符，请先核对")
            task = dict(id=job["id"], label=label, hash=canonical, added=added, tag=job["owner_tag"],
                        progress=old["progress"] if old else 0, source=current,
                        seeding=row.get("state") in guard.SEEDING - guard.STOPPED or bool(old and old["seeding"]),
                        complete=row.get("progress") == 1 or bool(old and old["complete"]))
            if "owner" in job:
                proof = job["owner"]
                if (not isinstance(proof, dict) or proof.get("downloader") != downloader
                        or proof.get("hash") != value or proof.get("added", added) != added
                        or not isinstance(proof.get("tag"), str) or not proof["tag"]):
                    raise Problem(f"第 {label} 集下载器或任务归属与提交记录不符")
                task["submission_tag"] = proof["tag"]
            if "pack" in job:
                task["pack"] = job["pack"]
            guard.check_task(row, task)
            task["progress"] = row["progress"]
            task["files"] = guard.files(qb, canonical, task)
            if old and any(task[k] != old[k] for k in ("hash", "added", "files")):
                raise Problem(f"第 {label} 集的任务或文件清单已变化，请核对 qBittorrent")
            tasks.append(task)
        if tasks:
            rows = {r.get("hash"): r for r in inventory.values()}
            guard.check_conflicts(qb, rows.values(), tasks, target)
        return dict(version=version, target=target, tasks=tasks, pending=pending, skipped=skipped, external=external)

    def action(self, data):
        sid, action = data.get("id"), data.get("action")
        if type(sid) is not int or not 0 < sid < 2**63 or action not in ("preview", "start", "retry", "abandon"):
            raise Problem("请检查订阅编号和迁移操作")
        if action == "abandon":
            return self._abandon(sid, data.get("save_path"))
        with self.lock:
            snapshot = self._snapshot(sid)
        source, _, moves, config, cleanup = snapshot
        if action == "retry":
            if not moves:
                raise Problem("没有需要重试的迁移")
            target = moves[0]["save_path"]
            if data.get("save_path") != target:
                raise Problem("迁移目标已变化，请刷新后再操作", status=409)
            retention = json.loads(moves[0]["plan"]).get("retention", "restart")
            if data.get("retention", retention) != retention:
                raise Problem("重试不能更改清理设置，请重新预览迁移", status=409)
        else:
            target = guard.directory(data.get("save_path"))
            retention = data.get("retention", "restart")
        if retention not in ("restart", "keep", "disable"):
            raise Problem("请选择有效的迁移后清理方式")
        if target == "/":
            raise Problem("请为本剧选择子目录")
        qb = self.tracker.qb_factory(config)
        plan = self._plan(qb, snapshot, target)
        plan["retention"] = retention
        # Downloads may advance while the user reads the confirmation dialog.
        stable = {**plan, "tasks": [dict(t, progress=None) for t in plan["tasks"]]}
        token = hmac.digest(self.secret, fingerprint([sid, cleanup, stable]).encode(), "sha256").hex()
        total = len(plan["tasks"])
        done = sum(t["source"] == guard.destination(t, target) for t in plan["tasks"])
        if action == "preview":
            return dict(token=token, source=source, save_path=target, total=total, already=done,
                        cleanup=cleanup, retention=retention,
                        pending=len(plan["pending"]), skipped=plan["skipped"], external=plan["external"])
        if action == "start":
            supplied = data.get("token")
            if not isinstance(supplied, str) or not hmac.compare_digest(token.encode(), supplied.encode()):
                raise Problem("迁移计划已变化，请重新预览", status=409)
        # Network I/O above runs outside the lock. Recheck the reservation
        # set and any competing claims before making the first change.
        with self.lock:
            if snapshot != self._snapshot(sid):
                raise Problem("订阅、清理计划或下载任务已变化，请重新预览", status=409)
            if self.store.rows("SELECT 1 FROM subscription_moves WHERE state='moving'"):
                raise Problem("另一条订阅正在迁移，请稍后重试", status=409)
            self.store.write("""INSERT OR REPLACE INTO subscription_moves
                (subscription_id,save_path,plan,state,total,done,message) VALUES(?,?,?,'moving',?,?,'正在核对下载任务')""",
                (sid, target, json.dumps(plan), total, done))
            if not total:
                self._finish(sid, plan)
                return {"message": "已更新订阅和待提交任务的保存目录"}
        threading.Thread(target=self._run, args=(sid, plan, qb), daemon=True, name="cola-move").start()
        return {"message": "已开始迁移，可在追剧台查看进度"}

    @staticmethod
    def _wait(qb, task, target):
        start = time.monotonic()
        while True:
            current = qb.find(task["hash"])
            ready = guard.check_task(current, task, allow_busy=True)
            if ready and guard.directory(current.get("save_path")) == target:
                return current
            if time.monotonic() - start > (20 if ready else 86400):
                raise Problem("尚未确认新目录，请检查 qBittorrent 的移动状态、磁盘空间和目录权限")
            time.sleep(0.5 if time.monotonic() - start < 10 else 3)

    def _checkpoint(self, sid, plan, task, row):
        # A later episode can finish while an earlier one is moving. Record
        # stronger guarantees before the POST, even if its response is lost.
        baseline = dict(progress=row["progress"], complete=row["progress"] == 1,
                        seeding=row["state"] in guard.SEEDING - guard.STOPPED)
        if any(task[k] != v for k, v in baseline.items()):
            task.update(baseline)
            self.store.write("UPDATE subscription_moves SET plan=? WHERE subscription_id=?",
                             (json.dumps(plan), sid))

    def _run(self, sid, plan, qb):
        target, tasks = plan["target"], plan["tasks"]
        known = {t["hash"]: t for t in tasks}
        done = sum(t["source"] == guard.destination(t, target) for t in tasks)
        try:
            for task in tasks:
                dest = guard.destination(task, target)
                if task["source"] == dest:
                    continue
                value = task["hash"]
                inventory = qb.find_many()
                row = inventory.get(value)
                guard.check_task(row, task)
                if (guard.directory(row.get("save_path")) != task["source"]
                        or guard.files(qb, value, task) != task["files"]):
                    raise Problem("任务路径或文件清单已变化，请先核对 qBittorrent")
                self._checkpoint(sid, plan, task, row)
                rows = {r.get("hash"): r for r in inventory.values()}
                guard.check_conflicts(qb, rows.values(), [task], target, known)
                self.store.write("UPDATE subscription_moves SET message=? WHERE subscription_id=?",
                                 (f"正在迁移第 {task['label']} 集", sid))
                # Conflict checks may involve many remote calls. Read the
                # actual pre-move state again after they finish.
                row = qb.find(value)
                guard.check_task(row, task)
                if (guard.directory(row.get("save_path")) != task["source"]
                        or ("pack" in task and guard.files(qb, value, task) != task["files"])):
                    raise Problem("任务路径或选集已变化，请先核对 qBittorrent")
                self._checkpoint(sid, plan, task, row)
                qb.set_location(value, dest)
                arrived = self._wait(qb, task, dest)
                self._checkpoint(sid, plan, task, arrived)
                done += 1
                self.store.write("UPDATE subscription_moves SET done=? WHERE subscription_id=?", (done, sid))
            # qB can report the destination before entering a delayed recheck.
            self.store.write("UPDATE subscription_moves SET message='正在复核文件和下载状态' WHERE subscription_id=?", (sid,))
            time.sleep(1.5)
            inspected = {}
            for task in tasks:
                dest = guard.destination(task, target)
                row = qb.find(task["hash"])
                guard.check_task(row, task)
                self._checkpoint(sid, plan, task, row)
                if (guard.directory(row.get("save_path")) != dest or guard.files(qb, task["hash"], task) != task["files"]
                        or (task["complete"] and row.get("content_path")
                            and not PurePosixPath(row["content_path"]).is_relative_to(dest))):
                    raise Problem(f"第 {task['label']} 集的新位置或文件清单未通过核对")
                if task["complete"]:
                    guard.check_dest(qb, dest, task["files"], inspected, completed=True)
            with self.lock:
                self._finish(sid, plan)
        except Exception as exc:
            message = str(exc) if isinstance(exc, Problem) else "未能确认所有任务，请检查 qBittorrent 后重试"
            self.store.write("UPDATE subscription_moves SET state='failed',message=? WHERE subscription_id=?",
                             (message, sid))

    @staticmethod
    def _save_paths(db, task, path):
        saved = path or task["source"]
        for member in task["pack"]["members"] if "pack" in task else [task]:
            meta = None
            if "pack" in task:
                meta = json.dumps(dict(member["meta"], root=str(PurePosixPath(saved).parent)))
            db.execute("""UPDATE jobs SET save_path=?,actual_path=?,pack_json=COALESCE(?,pack_json),
                          layout_warning=CASE WHEN ?='' THEN ? WHEN layout_warning=? THEN ''
                                              ELSE layout_warning END WHERE id=?""",
                       (saved, path, meta, path, UNKNOWN_PATH, UNKNOWN_PATH, member["id"]))

    def _abandon(self, sid, target):
        """Reconcile the one possibly unacknowledged POST, even after a restart."""
        query = "SELECT * FROM subscription_moves WHERE subscription_id=?"
        rows = self.store.rows(query, (sid,))
        if not rows or rows[0]["state"] != "failed" or rows[0]["save_path"] != target:
            raise Problem("迁移状态已变化，请刷新后再操作", status=409)
        move = rows[0]
        tasks = json.loads(move["plan"])["tasks"]
        requests = [t for t in tasks if t["source"] != guard.destination(t, target)]
        confirmed = move["done"] - (len(tasks) - len(requests))
        paths = {t["id"]: t["source"] for t in tasks}
        for task in requests[:confirmed]:
            paths[task["id"]] = guard.destination(task, target)
        if confirmed < len(requests):
            task = requests[confirmed]
            # Never hold the policy lock (or a DB transaction) across network I/O.
            # A failed POST may actually have moved the files. When offline,
            # preserve the requested source but mark the actual path unknown.
            paths[task["id"]] = ""
            try:
                qb = self.tracker.qb_factory(self.store.config())
                current = qb.find(task["hash"])
                guard.check_task(current, {**task, "seeding": False})
                path = guard.directory(current.get("save_path"))
                if (path in (task["source"], guard.destination(task, target))
                        and guard.files(qb, task["hash"], task) == task["files"]):
                    paths[task["id"]] = path
            except Problem:
                pass
        with self.lock, self.store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            latest = db.execute(query, (sid,)).fetchone()
            if not latest or dict(latest) != move:
                raise Problem("迁移状态已变化，请刷新后再操作", status=409)
            for task in tasks:
                self._save_paths(db, task, paths[task["id"]])
            db.execute("""UPDATE subscriptions SET active=0,note='迁移已结束，已暂停追更和自动清理，请在 qBittorrent 核对文件位置'
                          WHERE id=?""", (sid,))
            db.execute("UPDATE cleanup_rules SET days=0,revision=revision+1 WHERE subscription_id=?", (sid,))
            db.execute("""UPDATE cleanup_files SET included=0,snapshot=NULL,pack_observed=NULL
                          WHERE subscription_id=? AND requested IS NULL""", (sid,))
            db.execute("DELETE FROM subscription_moves WHERE subscription_id=?", (sid,))
        return {"message": "迁移已结束，追更已暂停，自动清理已关闭。请核对 qBittorrent 中的实际位置。"}

    def _finish(self, sid, plan):
        target = plan["target"]
        with self.store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE subscriptions SET save_path=? WHERE id=?", (target, sid))
            for task in plan["tasks"]:
                self._save_paths(db, task, guard.destination(task, target))
            self.tracker.cleanup.apply_move(db, sid, plan["retention"])
            db.executemany("UPDATE jobs SET save_path=? WHERE id=?", ((target, jid) for jid in plan["pending"]))
            # Old inode/path proofs must never authorize deletion at the new
            # location. The next cleanup cycle must attest each file again.
            db.executemany("UPDATE cleanup_files SET snapshot=NULL WHERE job_id=?",
                           ((member["id"],) for t in plan["tasks"]
                            for member in (t["pack"]["members"] if "pack" in t else [t])))
            db.execute("DELETE FROM subscription_moves WHERE subscription_id=?", (sid,))
        self.tracker.wake.set()
