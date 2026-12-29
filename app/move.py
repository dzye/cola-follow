"""Move a subscription through qBittorrent, without touching media or recreating torrents."""
import hmac
import json
import secrets
import threading
import time
from pathlib import PurePosixPath

from . import manual_pack, move_guard as guard
from .cleanup import JOBS as CLEANUP_JOBS, SOURCE_PROTECTED, fingerprint, identity
from .clients import Problem, info_hash
from .tracker import speed_history


UNKNOWN_PATH = "未确认迁移结果，请在 qBittorrent 核对实际保存目录"
PROTECTED = "多站任务保种义务待核实，暂不可迁移原任务。可仅修改后续下载目录"


# The reservation link is stable even if the user removes and re-adds the same
# season. Never select tasks by title, directory, or the last 50 dashboard rows.
JOBS = """SELECT j.id,j.hash,j.label,j.save_path,j.actual_path,j.state,j.tried,
                 j.replacement_json,j.prepare_new,j.speed_json,c.owner_tag,c.registered_hash,c.requested
          FROM jobs j JOIN cleanup_files c ON c.job_id=j.id
          WHERE c.subscription_id=? AND j.state NOT IN ('invalid','superseded','cancelled') ORDER BY j.id"""


class Moves:
    def __init__(self, tracker):
        self.tracker = tracker
        self.store = tracker.store
        self.lock = tracker.cleanup.lock
        self.secret = secrets.token_bytes(32)
        self.choices = {}
        # A POST may have succeeded just before a restart. Require a fresh
        # inventory and explicit retry instead of blindly replaying it.
        self.store.write("""UPDATE subscription_moves SET state='failed',
            message='服务已重启，请核对 qBittorrent 后重试，将跳过已迁移的任务'
            WHERE state='moving'""")

    @staticmethod
    def _public(item):
        return {k: item[k] for k in ("hash", "name", "label", "source", "selected", "total")}

    def _candidates(self, sid):
        with self.lock:
            sub, config = self.store.current(sid), self.store.config()
            if not sub or self.store.moving(sid):
                raise Problem("订阅不存在或正在迁移")
        if not config.get("api_key"):
            raise Problem("请先配置 COLAPT 连接")
        items = manual_pack.discover(self.store, sub, self.tracker.site_factory(config["api_key"]),
                                     self.tracker.qb_factory(config))
        items = [item for item in items if not self._protected(item["aliases"])]
        with self.lock:
            if (self.store.current(sid) != sub or self.store.config() != config or self.store.moving(sid)):
                raise Problem("订阅或连接已变化，请重新查找手动合集", status=409)
            now = time.monotonic()
            self.choices = {s: v for s, v in self.choices.items() if v[0] > now}
            # The browser receives a short-lived handle, never an editable task description.
            choices = {secrets.token_hex(24): item for item in items}
            self.choices[sid] = (now + 900, fingerprint(config), choices)
            return {"candidates": [dict(self._public(item), token=token) for token, item in choices.items()]}

    def _protected(self, aliases):
        return bool(self.store.rows("""WITH aliases AS (SELECT value FROM json_each(?))
            SELECT 1 FROM jobs WHERE multi!=0 AND hash IN aliases
            UNION ALL SELECT 1 FROM manual_downloads
            WHERE source_kind!='' AND state!='failed' AND hash IN aliases LIMIT 1""",
            (json.dumps(aliases),)))

    def _selected(self, sid, config, choices):
        if not choices:
            return []
        expires, signature, options = self.choices.get(sid, (0, None, {}))
        if time.monotonic() >= expires or signature != fingerprint(config):
            raise Problem("手动合集列表已过期，请重新查找", status=409)
        selected, seen = [], set()
        for choice in choices:
            if not isinstance(choice, dict) or not isinstance(choice.get("token"), str):
                raise Problem("请重新选择手动合集")
            item = options.get(choice["token"])
            if not item or item["hash"] != choice.get("hash") or item["hash"] in seen:
                raise Problem("手动合集选择已变化，请重新查找", status=409)
            seen.add(item["hash"])
            selected.append(item)
        return selected

    def _snapshot(self, sid, future_only=False):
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
        if future_only:
            # Detached packs and missing tasks have no bearing on a path for new reservations.
            if any(j["prepare_new"] or j["replacement_json"] for j in jobs):
                raise Problem("本季正在换源，请待原任务处理完成后再修改目录")
            return sub["save_path"], jobs, moves, config, self.tracker.cleanup.move_preview(sid)
        if self.store.rows(f"""SELECT 1 FROM jobs j JOIN cleanup_files c ON c.job_id=j.id
                           WHERE c.subscription_id=? AND j.state NOT IN ('invalid','cleaned','superseded','cancelled')
                           AND {SOURCE_PROTECTED} LIMIT 1""", (sid,)):
            raise Problem(PROTECTED)
        packs = self.store.rows(CLEANUP_JOBS + " WHERE c.subscription_id=? AND j.pack_json!='' ORDER BY j.id", (sid,))
        protected = {r["hash"] for r in packs if r["protected_pack"]}
        if protected:
            packs = [r for r in packs if r["hash"] not in protected]
            jobs = [j for j in jobs if j["hash"] not in protected]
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

    def _manual_task(self, qb, inventory, item, target, old):
        value, label = item["hash"], item["label"]
        row = inventory.get(value)
        allowed = {item["source"], target} if old else {item["source"]}
        if not row or guard.directory(row.get("save_path")) not in allowed:
            raise Problem("手动合集已移除或保存位置发生变化，请核对 qBittorrent")
        if self._protected(manual_pack._aliases(row)):
            raise Problem(PROTECTED)
        manual_pack.verify(self.store, qb, row, item)
        if self.store.rows("""SELECT 1 FROM episodes e JOIN jobs j ON j.id=e.job_id
                            WHERE e.media_id=? AND e.season=? AND j.state='pending'
                            AND e.n IN (SELECT value FROM json_each(?)) LIMIT 1""",
                           (item["media_id"], item["season"], json.dumps(item["episodes"]))):
            raise Problem("手动合集与待提交集数重叠，请先核对下载任务")
        source = guard.directory(row["save_path"])
        task = dict(id="manual-" + value, label=label, hash=value, added=item["added"], tag="",
                    source=source, files=item["files"], complete=True, progress=1,
                    seeding=row["state"] in guard.SEEDING - guard.STOPPED or bool(old and old["seeding"]),
                    manual=item)
        guard.check_task(row, task)
        task["proof"] = guard.manual_paths(task, target)
        if old and task["proof"] != old["proof"]:
            raise Problem("手动合集的原文件已变化，不能继续迁移")
        return task

    def _plan(self, qb, snapshot, target, *, future_only, skip_missing, manual):
        source, jobs, moves, config, _ = snapshot
        previous = json.loads(moves[0]["plan"]) if moves else None
        downloader = fingerprint([config.get("qb_url"), config.get("qb_user")])
        version = fingerprint([source, jobs, downloader])
        if previous and previous["version"] != version:
            raise Problem("下载器或订阅任务已变化，请先核对原迁移记录")
        prior = {t["id"]: t for t in previous["tasks"]} if previous else {}
        pending, tasks, missing = [], [], []
        skipped = external = 0
        inventory = None
        for job in jobs:
            if future_only:
                if job["state"] == "pending" and not job["tried"] and job["requested"] is None:
                    pending.append(job["id"])
                continue
            if job["state"] == "cleaned":
                skipped += 1
                continue
            if job["state"] == "existing":
                external += not any(job["id"] in item["existing_ids"] for item in manual)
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
            if not row and value and job["state"] == "sent" and job["tried"]:
                if skip_missing and job["id"] not in prior:
                    missing.append({"id": job["id"], "label": label})
                    continue
                raise Problem(f"第 {label} 集在 qBittorrent 中找不到。可勾选跳过缺失任务，或仅修改后续下载目录")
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
            elif job["save_path"] != source and guard.retry_folder(job["save_path"]):
                task["retry_folder"] = guard.retry_folder(job["save_path"])
            guard.check_task(row, task)
            task["progress"] = row["progress"]
            task["files"] = guard.files(qb, canonical, task)
            if old and any(task[k] != old[k] for k in ("hash", "added", "files")):
                raise Problem(f"第 {label} 集的任务或文件清单已变化，请核对 qBittorrent")
            tasks.append(task)
        if previous and missing != previous.get("missing", []):
            raise Problem("缺失任务清单已变化，请核对后结束原迁移再重新预览", status=409)
        for item in manual:
            if inventory is None:
                inventory = qb.find_many()
            tasks.append(self._manual_task(qb, inventory, item, target, prior.get("manual-" + item["hash"])))
        # A user who changed only future downloads can consolidate the old files later.
        if not previous and guard.directory(source) == target and all(
                t["source"] == guard.destination(t, target) for t in tasks):
            raise Problem("新目录与当前目录相同，且没有需要移动的任务")
        if tasks:
            rows = {r.get("hash"): r for r in inventory.values()}
            guard.check_conflicts(qb, rows.values(), tasks, target)
        return dict(version=version, target=target, tasks=tasks, pending=pending, skipped=skipped,
                    external=external, missing=missing, skip_missing=skip_missing, future_only=future_only,
                    manual_count=len(manual))

    def action(self, data):
        sid, action = data.get("id"), data.get("action")
        if type(sid) is not int or not 0 < sid < 2**63 or action not in (
                "candidates", "preview", "start", "retry", "abandon"):
            raise Problem("请检查订阅编号和迁移操作")
        if action == "candidates":
            return self._candidates(sid)
        if action == "abandon":
            return self._abandon(sid, data.get("save_path"))
        future, skip = data.get("future_only", False), data.get("skip_missing", False)
        choices = data.get("manual", [])
        if type(future) is not bool or type(skip) is not bool or not isinstance(choices, list):
            raise Problem("请检查迁移范围和手动合集选项")
        if future and (skip or choices or data.get("retention", "keep") != "keep"):
            raise Problem("仅修改后续下载目录时，不能迁移已有任务或更改清理计划")
        with self.lock:
            snapshot = self._snapshot(sid, future)
            if snapshot[2] and (future or skip or choices):
                raise Problem("请先重试或结束原有迁移", status=409)
            manual = self._selected(sid, snapshot[3], choices)
        source, _, moves, config, cleanup = snapshot
        previous = json.loads(moves[0]["plan"]) if moves else {}
        if action == "retry":
            if not moves:
                raise Problem("没有需要重试的迁移")
            target = moves[0]["save_path"]
            if data.get("save_path") != target:
                raise Problem("迁移目标已变化，请刷新后再操作", status=409)
            retention = previous.get("retention", "restart")
            manual = [t["manual"] for t in previous["tasks"] if "manual" in t]
            skip = bool(previous.get("missing"))
            if data.get("retention", retention) != retention:
                raise Problem("重试不能更改清理设置，请重新预览迁移", status=409)
        else:
            if previous.get("manual_count") or previous.get("missing"):
                raise Problem("含手动合集或跳过任务的迁移只能重试或结束，请先核对原操作", status=409)
            target = guard.directory(data.get("save_path"))
            retention = "keep" if future else data.get("retention", "restart")
        if retention not in ("restart", "keep", "disable"):
            raise Problem("请选择有效的迁移后清理方式")
        if target == "/":
            raise Problem("请为本剧选择子目录")
        qb = None if future else self.tracker.qb_factory(config)
        plan = self._plan(qb, snapshot, target, future_only=future, skip_missing=skip, manual=manual)
        plan["retention"] = retention
        # Downloads may advance while the user reads the confirmation dialog.
        stable = {**plan, "tasks": [dict(t, progress=None) for t in plan["tasks"]]}
        token = hmac.digest(self.secret, fingerprint([sid, cleanup, stable]).encode(), "sha256").hex()
        total = len(plan["tasks"])
        done = sum(t["source"] == guard.destination(t, target) for t in plan["tasks"])
        if action == "preview":
            return dict(token=token, source=source, save_path=target, total=total, already=done,
                        cleanup=cleanup, retention=retention,
                        future_only=future, missing=[r["label"] for r in plan["missing"]],
                        manual=[self._public(item) for item in manual],
                        pending=len(plan["pending"]), skipped=plan["skipped"], external=plan["external"])
        if action == "start":
            supplied = data.get("token")
            if not isinstance(supplied, str) or not hmac.compare_digest(token.encode(), supplied.encode()):
                raise Problem("迁移计划已变化，请重新预览", status=409)
        # Network I/O above runs outside the lock. Recheck the reservation
        # set and any competing claims before making the first change.
        with self.lock:
            if snapshot != self._snapshot(sid, future):
                raise Problem("订阅、清理计划或下载任务已变化，请重新预览", status=409)
            if self.store.rows("SELECT 1 FROM subscription_moves WHERE state='moving'"):
                raise Problem("另一条订阅正在迁移，请稍后重试", status=409)
            if future:
                self._finish(sid, plan)
                return {"message": "已修改后续下载目录，原任务和清理计划保持不变"}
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

    def _verify_manual(self, task, qb, row, target):
        if "manual" not in task:
            return
        manual_pack.verify(self.store, qb, row, task["manual"])
        current = dict(task, source=guard.directory(row.get("save_path")))
        if guard.manual_paths(current, target) != task["proof"]:
            raise Problem("手动合集的文件已变化，无法确认迁移")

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
                self._verify_manual(task, qb, row, dest)
                self._checkpoint(sid, plan, task, row)
                if self._protected(manual_pack._aliases(row)):
                    raise Problem(PROTECTED)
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
                self._verify_manual(task, qb, row, dest)
            with self.lock:
                self._finish(sid, plan)
        except Exception as exc:
            message = str(exc) if isinstance(exc, Problem) else "未能确认所有任务，请检查 qBittorrent 后重试"
            self.store.write("UPDATE subscription_moves SET state='failed',message=? WHERE subscription_id=?",
                             (message, sid))

    @staticmethod
    def _save_paths(db, task, path):
        saved = path or task["source"]
        if "manual" in task:
            item = task["manual"]
            if path:
                db.executemany("""UPDATE jobs SET actual_path=? WHERE id=? AND state='existing'
                                  AND id IN (SELECT job_id FROM cleanup_files WHERE subscription_id=?)""",
                               ((path, jid, item["subscription_id"]) for jid in item["existing_ids"]))
                # The external pack remains outside the download and cleanup queues.
                db.executemany("""INSERT OR IGNORE INTO manual_episodes(media_id,season,n,hash)
                                  VALUES(?,?,?,?)""",
                               ((item["media_id"], item["season"], n, task["hash"]) for n in item["episodes"]))
            return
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
        # A failed POST may have succeeded. When offline, mark the path unknown.
        # An external task can only contribute coverage after a fresh file check,
        # even when qB accepted the move but we lost its response.
        uncertain = requests[confirmed] if confirmed < len(requests) else None
        for task in tasks:
            if "manual" not in task and task is not uncertain:
                continue
            paths[task["id"]] = ""
            try:
                qb = self.tracker.qb_factory(self.store.config())
                current = qb.find(task["hash"])
                guard.check_task(current, {**task, "seeding": False})
                path = guard.directory(current.get("save_path"))
                if (path in (task["source"], guard.destination(task, target))
                        and guard.files(qb, task["hash"], task) == task["files"]):
                    self._verify_manual(task, qb, current, path)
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
        moved_ids = [member["id"] for task in plan["tasks"] if "manual" not in task
                     for member in (task["pack"]["members"] if "pack" in task else [task])]
        with self.store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE subscriptions SET save_path=? WHERE id=?", (target, sid))
            for task in plan["tasks"]:
                self._save_paths(db, task, guard.destination(task, target))
            if not plan["future_only"]:
                self.tracker.cleanup.apply_move(db, sid, plan["retention"], moved_ids)
            for jid in plan["pending"]:
                path = db.execute("SELECT save_path FROM jobs WHERE id=?", (jid,)).fetchone()[0]
                folder = guard.retry_folder(path)
                dest = guard.directory(str(PurePosixPath(target) / folder)) if folder else target
                db.execute("UPDATE jobs SET save_path=? WHERE id=?", (dest, jid))
            # Old inode/path proofs must never authorize deletion at the new
            # location. The next cleanup cycle must attest each file again.
            db.executemany("UPDATE cleanup_files SET snapshot=NULL WHERE job_id=?",
                           ((jid,) for jid in moved_ids))
            db.execute("DELETE FROM subscription_moves WHERE subscription_id=?", (sid,))
        if not plan["future_only"]:
            self.tracker.wake.set()
