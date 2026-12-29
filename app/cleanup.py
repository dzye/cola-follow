"""Per-subscription retention. File-scoped pack removal requires a second, writable mount."""
import hashlib
import hmac
import json
import os
import secrets
import threading
import time

from . import cleanup_guard as guard
from . import pack_cleanup
from .clients import Problem, QB, info_hash
from .metainfo import verify_torrent
from .seeding import Seeding

DAY = 86400
LIMITS = {"days": 3650, "keep": 999, "seed_hours": 8760}


def policy(data):
    if not isinstance(data, dict):
        raise Problem("请检查自动清理设置")
    result = {}
    for key, maximum in LIMITS.items():
        value = data.get(key, 0)
        if type(value) is not int or not 0 <= value <= maximum:
            raise Problem("请检查保留天数、集数和最低做种时长")
        result[key] = value
    return result


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def identity(qb):
    return fingerprint([qb.base, qb.user, os.getenv("COLA_QB_ROOT"), os.getenv("COLA_MEDIA_ROOT")])


def verify_content(row, snapshot):
    """Compare the entire file to the original torrent, not just its name and size."""
    if type(row["piece_length"]) is not int or not 0 < row["piece_length"] <= 64 * 1024**2:
        raise Problem("缺少有效的分块信息，已停止清理")
    path = guard.media_path(row["save_path"]) / snapshot["name"]
    digest = hashlib.sha256()
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
            entry = os.fstat(f.fileno())
            if ((entry.st_dev, entry.st_ino) != (snapshot["dev"], snapshot["ino"])
                    or entry.st_size != snapshot["size"] or entry.st_nlink != 1):
                raise Problem("文件已变更，取消清理")
            left = snapshot["size"]
            while left:
                size = min(row["piece_length"], left)
                part = f.read(size)
                if not size or len(part) != size:
                    raise Problem("无法读完整个视频，已停止清理")
                digest.update(hashlib.sha1(part).digest())
                left -= size
    except OSError:
        raise Problem("无法读取视频内容，已停止清理") from None
    if digest.hexdigest() != row["pieces_digest"]:
        raise Problem("视频内容与原始种子不一致，已停止清理")


# Protect the downloader task, including legacy records sharing the same hash.
# A station's HR flag is not evidence that the account has fulfilled its duty.
SOURCE_PROTECTED = """(j.multi!=0 OR EXISTS (
    SELECT 1 FROM jobs other WHERE other.hash=j.hash AND other.multi!=0
) OR j.hash IN (SELECT hash FROM manual_downloads WHERE source_kind!='' AND state!='failed'))"""
SOURCE_REASON = "多站任务保种义务待核实，保留原任务和文件"

# Only the owner of the original reservation can manage its files.
JOBS = f"""SELECT j.id,j.state,j.hash,j.title,j.season,j.label,j.save_path,j.actual_path,
                 j.tried,j.release_name,j.replacement_json,j.prepare_new,j.pack_json,j.torrent_id,c.*,
                 {SOURCE_PROTECTED} AS source_protected,
                 CASE WHEN json_valid(j.speed_json) THEN json_extract(j.speed_json,'$.owner') END AS submission,
                 CASE WHEN j.pack_json!='' THEN EXISTS (
                    SELECT 1 FROM jobs bad WHERE bad.hash=j.hash AND bad.state='invalid'
                 ) ELSE 0 END AS protected_pack,
                 (SELECT COUNT(*) FROM episodes e WHERE e.job_id=j.id) AS episode_count,
                 (SELECT MAX(n) FROM episodes e WHERE e.job_id=j.id) AS episode
          FROM cleanup_files c JOIN jobs j ON j.id=c.job_id """


class Cleanup:
    def __init__(self, store, qb_factory=QB):
        self.store, self.qb_factory = store, qb_factory
        self.lock = threading.RLock()
        self.seeding = Seeding(store, qb_factory, self.lock)
        self.secret = secrets.token_bytes(32)
        self.packs = pack_cleanup.PackCleanup(store, JOBS, self._check_owner)

    def register(self, job, torrent, qb):
        """Register before the first add. A retry must never take ownership of a pre-existing file."""
        if not self.store.rows(f"""SELECT 1 FROM cleanup_files c JOIN jobs j ON j.id=c.job_id
                                WHERE j.id=? AND NOT {SOURCE_PROTECTED}""", (job["id"],)):
            return None
        if not guard.ready()[0]:
            self.store.write("""UPDATE cleanup_files SET included=0,legacy=1,reason='提交时未配置只读挂载，需手动纳入'
                                WHERE job_id=? AND owner_tag=''""", (job["id"],))
            return None
        try:
            source = guard.candidate(torrent, job["save_path"], job)
            length, digest = guard.proof(torrent)
        except Problem as exc:
            self.store.write("UPDATE cleanup_files SET reason=?,owner_tag='',snapshot=NULL WHERE job_id=?",
                             (str(exc), job["id"]))
            return None
        tag = "cola-" + secrets.token_hex(16)
        self.store.write("""UPDATE cleanup_files SET source_name=?,piece_length=?,pieces_digest=?,registered_hash=?,
                            owner_tag=?,downloader=?,snapshot=NULL,reason='',legacy=0 WHERE job_id=?""",
                         (source, length, digest, job["hash"], tag, identity(qb), job["id"]))
        return tag

    def _rows(self, sid):
        return self.store.rows(JOBS + " WHERE c.subscription_id=? ORDER BY episode DESC,j.id DESC", (sid,))

    def _rule(self, sid):
        if type(sid) is not int:
            raise Problem("订阅编号无效")
        result = self.store.rows("""SELECT r.* FROM cleanup_rules r JOIN subscriptions s ON s.id=r.subscription_id
                                  WHERE s.id=? AND s.removed=0""", (sid,))
        if not result:
            raise Problem("订阅已移除或不存在")
        return result[0]

    @staticmethod
    def _check_owner(row, qb):
        if row["source_protected"]:
            raise Problem(SOURCE_REASON)
        if (row["state"] != "sent" or not row["tried"] or row["prepare_new"] or row["replacement_json"]
                or row["episode_count"] != 1 or str(row["episode"]) != row["label"]
                or not row["owner_tag"] or row["registered_hash"] != row["hash"]
                or row["downloader"] != identity(qb)):
            raise Problem("任务归属、下载器或文件映射已变化，已跳过")

    def _inspect(self, row, qb, seed_hours=0):
        self._check_owner(row, qb)
        if row["pack_json"]:
            return self.packs.inspect(row, qb, seed_hours)
        snap = guard.inspect_target(qb, row, row["owner_tag"], seed_hours,
                                    json.loads(row["snapshot"]) if row["snapshot"] else None)
        if abs(snap["added_on"] - row["tried"]) > 120:
            raise Problem("任务添加时间不符，无法确认归属")
        return snap

    def _reason(self, row, reason):
        self.store.write("""UPDATE cleanup_files SET reason=? WHERE job_id=? AND owner_tag=? AND requested IS NULL
                            AND EXISTS(SELECT 1 FROM jobs WHERE id=job_id AND save_path=?)""",
                         (reason, row["id"], row["owner_tag"], row["save_path"]))

    def _observe(self, row, qb, partial=None):
        """Persist the real completion timestamp. Never start the clock at submission or page load."""
        if row["requested"] or not row["owner_tag"] or row["state"] != "sent":
            return
        if row["snapshot"] and not row["reason"]:
            return
        try:
            self._check_owner(row, qb)
            if not row["snapshot"]:
                if row["pack_json"] and partial is not None and row["hash"] in partial:
                    return
                current = qb.find(row["hash"])
                if current and current.get("progress") != 1:
                    if row["pack_json"] and partial is not None:
                        partial.add(row["hash"])
                        self.packs.observe_partial(row, qb, current)
                    return
            snap = self._inspect(row, qb)
            self.store.write("""UPDATE cleanup_files SET snapshot=?,reason='' WHERE job_id=? AND owner_tag=?
                                AND requested IS NULL AND snapshot IS ?
                                AND EXISTS(SELECT 1 FROM jobs WHERE id=job_id AND save_path=?)""",
                             (json.dumps(snap), row["id"], row["owner_tag"], row["snapshot"], row["save_path"]))
        except Problem as exc:
            self._reason(row, str(exc))

    @staticmethod
    def _latest(rows, keep):
        # Only completed episodes count. Pending higher-numbered jobs cannot evict watched files.
        return set(sorted({r["episode"] for r in rows if not r["source_protected"] and r["snapshot"] and r["state"] == "sent"
                           and r["episode_count"] == 1 and not r["replacement_json"]}, reverse=True)[:keep])

    def _status(self, row, rule, protected, ready):
        snap = json.loads(row["snapshot"]) if row["snapshot"] else {}
        pinned = bool(row["pinned"])
        included = bool(row["included"]) and not row["source_protected"]
        version = fingerprint([rule, row, protected])
        due = (max(pack_cleanup.retained_since(row, snap) + rule["days"] * DAY, row["extend_until"] or 0)
               if snap and rule["days"] else None)
        state, reason = "scheduled", ""
        eligible = (not row["source_protected"] and not included and row["state"] == "sent"
                    and not row["requested"] and not row["replacement_json"]
                    and row["episode_count"] == 1 and bool(row["legacy"] or row["owner_tag"])
                    and (not row["pack_json"] or (bool(row["downloader"]) and not row["legacy"])))
        if row["state"] == "invalid":
            state, reason = "invalid", "错误资源已排除，不再自动清理"
        elif row["source_protected"]:
            state, reason = "unmanaged", SOURCE_REASON
        elif row["deleted"]:
            state = "deleted"
            if not row["freed_bytes"]:
                reason = "文件已移除，未确认空间增加，请检查回收站或快照"
            elif row["freed_bytes"] < snap["size"] * .9:
                reason = "可用空间增量小于文件大小的 90%，请检查回收站、快照和同期写入"
        elif row["requested"]:
            state = "unverified" if row["reason"] else "deleting"
            reason = row["reason"]
        elif row["state"] == "existing":
            state, reason = "unmanaged", "下载器原有任务，永久跳过"
        elif row["protected_pack"]:
            state, reason = "unmanaged", "合集含已排除的集数，保留原任务和文件"
            eligible = False
        elif row["episode_count"] != 1:
            state, reason = "unmanaged", "多集共用一个任务，不自动清理"
        elif not included:
            state, reason = "unmanaged", row["reason"] or "历史记录默认保留"
        elif not rule["days"]:
            state = "disabled"
        elif pinned:
            state = "pinned"
        elif row["replacement_json"] or row["prepare_new"]:
            state, reason = "blocked", "正在更换下载任务"
        elif row["reason"]:
            state, reason = "blocked", row["reason"]
        elif row["pack_json"] and snap.get("detaching"):
            state, reason = "blocked", "未确认合集已安全脱离下载器，文件已保留，请手动核对"
        elif row["pack_json"] and (hint := pack_cleanup.write_hint()):
            state, reason = "blocked", hint
        elif not snap or row["state"] != "sent":
            state = "waiting"
        elif protected:
            state, reason = "protected", "保留最新 %d 集" % rule["keep"]
        retrack = None
        if (row["state"] in ("sent", "existing", "cleaned") and row["episode_count"] == 1
                and str(row["episode"]) == row["label"] and not row["replacement_json"] and not row["prepare_new"]
                and not snap.get("detaching") and (not row["requested"] or row["deleted"])
                and info_hash(row["hash"]).strip("0")):
            retrack = {"torrent_id": row["torrent_id"],
                       "can_remove": bool(not row["source_protected"] and row["state"] == "sent" and not row["pack_json"]
                                          and row["tried"] and (row["owner_tag"] or row["submission"]))}
        return {"subscription_id": row["subscription_id"], "state": state, "reason": reason, "retrack": retrack,
                "protected_pack": bool(row["protected_pack"]),
                "detached": bool(row["pack_json"] and snap.get("detached") is True),
                "pinned": pinned, "version": version, "eligible_history": eligible,
                "due_at": due if included and not row["protected_pack"] else None, "size": snap.get("size"), "filename": snap.get("name"),
                "deleted_at": row["deleted"], "freed_bytes": row["freed_bytes"],
                "can_manage": state in ("waiting", "scheduled", "protected", "pinned", "blocked"),
                "can_delete": state == "scheduled" and ready and not (
                    row["pack_json"] and (row["extend_until"] or 0) > time.time())}

    def _plan(self, rows, rule, ready=None):
        if ready is None:
            ready = guard.ready()[0]
        latest = self._latest(rows, rule["keep"])
        return {row["id"]: self._status(row, rule, row["episode"] in latest, ready) for row in rows}

    @staticmethod
    def _summary(rule, plan):
        planned = [c for c in plan.values() if c["state"] == "scheduled"]
        return {**policy(rule), "next_at": min((c["due_at"] for c in planned), default=None),
                "planned_bytes": sum(c["size"] for c in planned)}

    def dashboard(self, result):
        result["cleanup_ready"], result["cleanup_hint"] = guard.ready()
        result["pack_cleanup_hint"] = pack_cleanup.write_hint() if result["cleanup_ready"] else ""
        # The web form previews scope in qBittorrent's namespace, never the local mount.
        result["cleanup_qb_root"] = os.getenv("COLA_QB_ROOT") if result["cleanup_ready"] else None
        if "pagination" in result:
            self._page(result)
            return

        # Unpaged API clients still receive whole-season summaries.
        by_sub = {}
        for row in self.store.rows(JOBS + """ WHERE c.subscription_id IN (SELECT id FROM subscriptions WHERE removed=0)
                                      OR (c.requested IS NOT NULL AND j.id IN (
                                          SELECT id FROM jobs ORDER BY updated DESC,id DESC LIMIT 50))"""):
            by_sub.setdefault(row["subscription_id"], []).append(row)
        rules = {r["subscription_id"]: r for r in self.store.rows("SELECT * FROM cleanup_rules")}
        states = {}
        for sub in result["subscriptions"]:
            sid = sub["id"]
            plan = self._plan(by_sub.pop(sid, []), rules[sid], result["cleanup_ready"] and not sub.get("move"))
            sub["cleanup"] = self._summary(rules[sid], plan)
            states.update(plan)
        for sid, rows in by_sub.items():
            if sid in rules:
                states.update(self._plan([r for r in rows if r["requested"]], rules[sid], False))
        for job in result["history"]:
            job["cleanup"] = states.get(job["id"])

    def _page(self, result):
        """Load file details only for this page. Season summaries are requested on demand."""
        jobs = {j["id"]: j for j in result["history"]}
        subs = {s["id"]: s for s in result["subscriptions"]}
        if not jobs and not subs:
            return
        marks = ",".join("?" for _ in jobs)
        protected = set()
        with self.store.db() as db:
            db.execute("BEGIN")
            rows = [dict(row) for row in db.execute(JOBS + f" WHERE c.job_id IN ({marks})", tuple(jobs))] if jobs else []
            owners = set(subs).union(r["subscription_id"] for r in rows)
            ids = ",".join("?" for _ in owners) or "NULL"
            rules = {r["subscription_id"]: dict(r) for r in db.execute(
                f"SELECT * FROM cleanup_rules WHERE subscription_id IN ({ids})", tuple(owners))}
            keep = {r["subscription_id"] for r in rows if rules.get(r["subscription_id"], {}).get("keep")}
            if keep:
                # Match _latest over the entire season, including episodes outside the search.
                # Only return the protected job IDs present on this page.
                owners_sql = ",".join("?" for _ in keep)
                protected = {r[0] for r in db.execute(f"""
                    WITH ranked AS (
                        SELECT c.job_id, r.keep,
                               DENSE_RANK() OVER (PARTITION BY c.subscription_id ORDER BY MAX(e.n) DESC) AS position
                        FROM cleanup_files c JOIN cleanup_rules r ON r.subscription_id=c.subscription_id
                        JOIN jobs j ON j.id=c.job_id JOIN episodes e ON e.job_id=c.job_id
                        WHERE c.subscription_id IN ({owners_sql}) AND c.snapshot IS NOT NULL AND c.snapshot!=''
                              AND j.state='sent' AND j.replacement_json='' AND NOT {SOURCE_PROTECTED}
                        GROUP BY c.subscription_id, c.job_id HAVING COUNT(*)=1
                    )
                    SELECT job_id FROM ranked WHERE position<=keep AND job_id IN ({marks})
                """, (*keep, *jobs))}
        for sid, sub in subs.items():
            sub["cleanup"] = policy(rules[sid])
        for job in jobs.values():
            job["cleanup"] = None
        for row in rows:
            job = jobs[row["id"]]
            owner = job["subscription"]
            rule = rules.get(row["subscription_id"])
            if not rule or (not owner and not row["requested"]):
                continue
            ready = result["cleanup_ready"] and bool(owner) and not owner["moving"]
            job["cleanup"] = self._status(row, rule, row["id"] in protected, ready)

    def _list(self, sid, summary_only=False):
        rule = self._rule(sid)
        rows = self._rows(sid)
        plan = self._plan(rows, rule)
        if summary_only:
            return {"cleanup": self._summary(rule, plan)}
        return {"cleanup": self._summary(rule, plan),
                "items": [{"id": r["id"], "label": r["label"], "release_name": r["release_name"],
                           "save_path": r["save_path"], "actual_path": r["actual_path"], "pack": bool(r["pack_json"]),
                           "cleanup": plan[r["id"]]} for r in rows]}

    def move_preview(self, sid):
        """Report the old schedule without claiming files or triggering cleanup."""
        rule, rows = self._rule(sid), self._rows(sid)
        plan = self._plan(rows, rule)
        now = time.time()
        due = [c["due_at"] for c in plan.values() if c["state"] == "scheduled"]
        unknown = sum(plan[r["id"]]["state"] in ("waiting", "blocked") and r["state"] == "sent"
                      for r in rows)
        return {**policy(rule), "overdue": sum(at <= now for at in due),
                "soon": sum(now < at <= now + 7 * DAY for at in due), "unknown": unknown,
                "version": fingerprint([rule, [c["version"] for c in plan.values()]])}

    @staticmethod
    def apply_move(db, sid, mode, moved_ids=None):
        """Apply retention atomically with the path change, before cleanup can resume."""
        if mode == "disable":
            db.execute("UPDATE cleanup_rules SET days=0,revision=revision+1 WHERE subscription_id=?", (sid,))
            db.execute("UPDATE cleanup_files SET included=0 WHERE subscription_id=? AND requested IS NULL", (sid,))
        elif mode == "restart":
            days = db.execute("SELECT days FROM cleanup_rules WHERE subscription_id=?", (sid,)).fetchone()[0]
            if days:
                # Keep any longer manual extensions and pins. A task still downloading
                # will get its full window from its actual completion, if later.
                db.execute("""UPDATE cleanup_files SET extend_until=MAX(COALESCE(extend_until,0),?)
                              WHERE subscription_id=? AND included=1 AND requested IS NULL AND deleted IS NULL
                              AND job_id IN (SELECT id FROM jobs WHERE state='sent' OR tried>0)
                              AND (?3 IS NULL OR job_id IN (SELECT value FROM json_each(?3)))""",
                           (time.time() + days * DAY, sid, None if moved_ids is None else json.dumps(moved_ids)))
        elif mode != "keep":
            raise Problem("请选择迁移后的保留方式")
        pack_cleanup.move_observations(db, sid, mode, moved_ids)

    def _history_proof(self, row, qb):
        """Read-only until a preview explicitly containing this file is accepted."""
        if not row["legacy"]:
            return {"snapshot": json.dumps(self._inspect(row, qb))}
        if not row["tried"] or not info_hash(row["hash"]) or row["label"] != str(row["episode"]):
            raise Problem("无法确认历史任务来源")
        torrent = qb.export_torrent(row["hash"])
        verify_torrent(torrent, row["hash"])
        name = guard.source_name(torrent)
        length, digest = guard.proof(torrent)
        # After a lost tag acknowledgement, accept only our persisted nonce.
        # Re-read the original torrent and file even when that tag is present.
        prior = row["pending_tag"]
        job = {**row, "source_name": name}
        if prior and prior in [t.strip() for t in str((qb.find(row["hash"]) or {}).get("tags", "")).split(",")]:
            snap = guard.inspect_target(qb, job, prior, 0)
        else:
            snap = guard.legacy_snapshot(qb, job)
        if abs(snap["added_on"] - row["tried"]) > 120:
            raise Problem("历史下载时间与本次提交不符")
        return {"snapshot": json.dumps(snap), "source_name": name, "registered_hash": row["hash"],
                "piece_length": length, "pieces_digest": digest, "downloader": identity(qb)}

    def _configure(self, sid, data):
        new = policy(data)
        history = data.get("include_history", False)
        if type(history) is not bool or (history and not new["days"]):
            raise Problem("历史清理选项无效")
        if history and not guard.ready()[0]:
            raise Problem("请先完成 NAS 只读目录映射")
        rule, rows = self._rule(sid), self._rows(sid)
        now = time.time()
        # A shorter window must show already-completed jobs even before the first hourly scan.
        earlier = new["days"] and any(new[k] < rule[k] for k in LIMITS)
        if earlier and guard.ready()[0]:
            qb = self.qb_factory(self.store.config())
            for row in rows:
                if (not row["source_protected"] and row["included"] and row["owner_tag"]
                        and row["state"] == "sent" and not row["protected_pack"]
                        and not row["snapshot"] and not row["pinned"]):
                    try:
                        row["snapshot"] = json.dumps(self._inspect(row, qb))
                    except Problem:
                        pass  # Still explicitly listed as unverified below.
        previous = self._plan(rows, rule)
        added, skipped = {}, 0
        if history:
            qb = self.qb_factory(self.store.config())
            for row in rows:
                if not previous[row["id"]]["eligible_history"]:
                    continue
                try:
                    added[row["id"]] = self._history_proof(row, qb)
                except Problem:
                    skipped += 1
                    continue
                row.update(**added[row["id"]], included=1, reason="")
        changed = self._plan(rows, new)
        affected = []
        for row in rows:
            c = changed[row["id"]]
            unverified = earlier and c["state"] in ("waiting", "blocked") and row["owner_tag"]
            if row["id"] in added or unverified or (c["state"] == "scheduled" and c["due_at"] <= now):
                protection = ""
                if c["pinned"]:
                    protection = "永久保留"
                elif c["state"] == "protected":
                    protection = c["reason"]
                elif unverified:
                    protection = "待核实，恢复后可能立即到期"
                affected.append({"id": row["id"], "label": row["label"], "size": c["size"],
                                 "due_at": c["due_at"], "name": c["filename"] or row["source_name"],
                                 "save_path": row["save_path"],
                                 "protection": protection})
        # A changed rule, job, file identity or newly due item invalidates confirmation.
        payload = fingerprint([sid, rule, new, history, rows, affected])
        token = hmac.new(self.secret, payload.encode(), "sha256").hexdigest()
        if data["action"] == "preview":
            conditions = [f"每集下载完成后保留 {new['days']} 天"]
            if new["keep"]:
                conditions.append(f"保留最新 {new['keep']} 集")
            if new["seed_hours"]:
                conditions.append(f"做种至少 {new['seed_hours']} 小时")
            message = "，".join(conditions) + "。" if new["days"] else "已下载和后续下载的剧集都会保留。"
            if history:
                message += f"本次纳入 {len(added)} 条历史任务。"
                if skipped:
                    message += f"另有 {skipped} 条未通过核验，已跳过。"
            return {"token": token, "affected": affected, "message": message}
        supplied = data.get("token")
        if not isinstance(supplied, str) or not hmac.compare_digest(token.encode(), supplied.encode()):
            raise Problem("计划已变化，请重新预览后再保存", status=409)
        # Only after explicit confirmation may a verified historical job get an ownership tag.
        for row in rows:
            if row["id"] not in added or not row["legacy"]:
                continue
            tag = row["pending_tag"] or "cola-" + secrets.token_hex(16)
            # A crash or a failed POST must not install an unverified owner.
            self.store.write("UPDATE cleanup_files SET pending_tag=? WHERE job_id=? AND included=0",
                             (tag, row["id"]))
            try:
                qb.mark_for_cleanup(row["hash"], tag)
            except Problem:
                # The tag can be committed even when its acknowledgement was lost.
                current = qb.find(row["hash"])
                if not current or tag not in [t.strip() for t in str(current.get("tags", "")).split(",")]:
                    raise
            self._inspect({**row, "owner_tag": tag}, qb)
            self.store.write("""UPDATE cleanup_files SET owner_tag=?,source_name=?,piece_length=?,pieces_digest=?,
                    registered_hash=?,downloader=?,legacy=0,pending_tag='' WHERE job_id=? AND included=0""",
                    (tag, row["source_name"], row["piece_length"], row["pieces_digest"], row["hash"],
                     row["downloader"], row["id"]))
        with self.store.db() as db:
            db.execute("""UPDATE cleanup_rules SET days=?,keep=?,seed_hours=?,revision=revision+1
                          WHERE subscription_id=?""", (new["days"], new["keep"], new["seed_hours"], sid))
            if not new["days"]:
                db.execute("UPDATE cleanup_files SET included=0 WHERE subscription_id=? AND requested IS NULL", (sid,))
            if earlier:
                db.executemany("""UPDATE cleanup_files SET snapshot=? WHERE job_id=? AND owner_tag=?
                                  AND snapshot IS NULL AND included=1 AND requested IS NULL""",
                               ((r["snapshot"], r["id"], r["owner_tag"]) for r in rows if r["snapshot"]))
            for jid, proof in added.items():
                db.execute("""UPDATE cleanup_files SET snapshot=?,included=1,reason='' WHERE job_id=?
                              AND subscription_id=? AND requested IS NULL""", (proof["snapshot"], jid, sid))
        return {"message": "清理设置已保存" if new["days"] else "已关闭自动清理，历史文件会保留"}

    def _current(self, sid, jid, version=None):
        rows = self._rows(sid)
        row = next((r for r in rows if r["id"] == jid), None)
        if type(jid) is not int or not row:
            raise Problem("找不到这集的清理计划")
        rule = self._rule(sid)
        status = self._status(row, rule, row["episode"] in self._latest(rows, rule["keep"]), guard.ready()[0])
        if version is not None and version != status["version"]:
            raise Problem("清理计划已变化，请刷新后再操作", status=409)
        return row, rule, status

    def action(self, data):
        sid, action = data.get("id"), data.get("action")
        if action in ("list", "summary"):
            return self._list(sid, summary_only=action == "summary")
        with self.lock:
            if type(sid) is int and self.store.moving(sid):
                raise Problem("请先完成该订阅的目录迁移", status=409)
            if action in ("preview", "save"):
                return self._configure(sid, data)
            version = data.get("version")
            if not isinstance(version, str):
                raise Problem("请重新读取清理记录")
            row, rule, c = self._current(sid, data.get("job_id"), version)
            if action == "retain":
                if c["state"] != "unverified" or time.time() - row["requested"] < 60:
                    raise Problem("清理请求未满一分钟或状态已变化，请稍后重新核对")
                # Only release a claim after the user confirms the old request
                # has settled AND the original torrent and file still match.
                qb = self.qb_factory(self.store.config())
                if row["pack_json"]:
                    self.packs.verify_retain(row, qb)
                else:
                    self._inspect({**row, "state": "sent"}, qb)
                with self.store.db() as db:
                    changed = db.execute("""UPDATE cleanup_files SET requested=NULL,free_before=NULL,
                                           reason='',pinned=1 WHERE job_id=? AND requested=? AND deleted IS NULL""",
                                         (row["id"], row["requested"]))
                    if not changed.rowcount:
                        raise Problem("清理状态已变化，请重新核对", status=409)
                    db.execute("UPDATE jobs SET state='sent',updated=? WHERE id=? AND state='cleaning'",
                               (time.time(), row["id"]))
                return {"message": "已核对合集已移除且原视频仍在，已设为永久保留。" if row["pack_json"]
                        else "已核对原任务和文件，解除待核实状态并设为永久保留。"}
            if action == "delete":
                if not c["can_delete"]:
                    if row["pack_json"] and c["state"] == "blocked" and c["reason"]:
                        raise Problem(c["reason"])
                    raise Problem("该集当前受保护或不满足删除条件")
            elif not c["can_manage"]:
                raise Problem("不能修改该集的清理计划")
            elif action in ("pin", "unpin"):
                self.store.write("UPDATE cleanup_files SET pinned=? WHERE job_id=?", (action == "pin", row["id"]))
                return {"message": "已永久保留这一集" if action == "pin" else "已恢复按计划清理"}
            elif action == "extend":
                days = data.get("days")
                if c["pinned"] or not c["due_at"] or type(days) is not int or not 1 <= days <= 3650:
                    raise Problem("请填写有效的延期天数")
                self.store.write("UPDATE cleanup_files SET extend_until=? WHERE job_id=?",
                                 (max(time.time(), c["due_at"]) + days * DAY, row["id"]))
                return {"message": f"已延期 {days} 天"}
            else:
                raise Problem("未知清理操作")
        return self._delete(row, rule, version, self.qb_factory(self.store.config()))

    def _verify_keep(self, row, keep, qb):
        # A cached completion is insufficient if the user has since removed the newer video.
        if not keep:
            return
        for newer in self._rows(row["subscription_id"]):
            if not newer["snapshot"] or newer["state"] != "sent" or newer["episode"] <= row["episode"]:
                continue
            try:
                self._inspect(newer, qb)
            except Problem:
                continue
            keep -= 1
            if not keep:
                return
        raise Problem("较新剧集的文件不足或无法确认，已保留这一集")

    def _delete(self, row, rule, version, qb, *, automatic=False):
        if row["source_protected"]:
            raise Problem(SOURCE_REASON)
        # No policy lock during the potentially long read. A pin, pause of cleanup, or
        # subscription removal made while hashing must win over a pending deletion.
        try:
            # Avoid rehashing protected videos on every hourly pass. This early
            # check can only veto. Recount under the lock just before removal.
            if automatic and not (row["pack_json"] and json.loads(row["snapshot"]).get("detached")):
                self.seeding.protect(qb, row["hash"])
            if row["pack_json"]:
                verified = self.packs.prepare(row, qb, rule["seed_hours"])
            else:
                snap = self._inspect(row, qb, rule["seed_hours"])
                verify_content(row, snap)
        except Problem as exc:
            self._reason(row, str(exc))
            raise
        with self.lock:
            if self.store.moving(row["subscription_id"]):
                raise Problem("目录迁移尚未完成，取消清理", status=409)
            latest, _, state = self._current(row["subscription_id"], row["id"], version)
            if not state["can_delete"] or identity(self.qb_factory(self.store.config())) != row["downloader"]:
                raise Problem("清理条件已变化，取消删除")
            try:
                self._verify_keep(latest, rule["keep"], qb)
                if row["pack_json"]:
                    row = self.packs.detach(latest, qb, rule["seed_hours"], verified,
                                            protect=self.seeding.protect if automatic else None)
                else:
                    self._inspect(latest, qb, rule["seed_hours"])
                    if automatic:
                        self.seeding.protect(qb, latest["hash"])
                before = guard.free_bytes(row["save_path"])
            except Problem as exc:
                self._reason(row, str(exc))
                raise
            # Claim once, before issuing a non-idempotent request. After a restart we
            # only reconcile it, never retry a deletion against a re-added task.
            with self.store.db() as db:
                claimed = db.execute("""UPDATE jobs SET state='cleaning',updated=? WHERE id=? AND state='sent'
                    AND hash=? AND replacement_json='' AND prepare_new=0 AND multi=0
                    AND EXISTS(SELECT 1 FROM subscriptions WHERE id=? AND removed=0)""",
                    (time.time(), row["id"], row["hash"], row["subscription_id"]))
                if not claimed.rowcount:
                    raise Problem("下载任务已变化，取消清理")
                requested = time.time()
                db.execute("UPDATE cleanup_files SET requested=?,free_before=?,reason='' WHERE job_id=?",
                           (requested, before, row["id"]))
            try:
                if row["pack_json"]:
                    self.packs.unlink(row, qb)
                else:
                    qb.remove_with_files(row["hash"])
            except Problem:
                # A timeout does not tell us if the server accepted the request.
                pass
        row = {**row, "free_before": before, "requested": requested}
        return self._reconcile(row, qb, wait=True)

    def _reconcile(self, row, qb, wait=False):
        snap = json.loads(row["snapshot"])
        reason = "未确认任务和文件均已移除，请手动核对。系统不会重复发出删除请求。"
        for attempt in range(16 if wait else 1):
            if attempt:
                time.sleep(.2)
            try:
                if identity(qb) != row["downloader"]:
                    break
                if qb.find(row["hash"]) is not None:
                    continue
                missing = self.packs.missing(row, snap) if row["pack_json"] else guard.missing(row["save_path"], snap)
                if not missing:
                    continue
                # Only a measurement in the same short window can be attributed to this operation.
                gain = max(0, guard.free_bytes(row["save_path"]) - row["free_before"]) if wait else None
                # qB may release a few KiB of metadata before the video blocks.
                if wait and (attempt < 2 or (attempt < 15 and gain < snap["size"] * .9)):
                    continue
                now = time.time()
                with self.store.db() as db:
                    changed = db.execute("""UPDATE cleanup_files SET deleted=?,freed_bytes=?,reason=''
                                          WHERE job_id=? AND requested=? AND deleted IS NULL""",
                                        (now, gain, row["id"], row["requested"]))
                    if not changed.rowcount:
                        return {"message": "清理状态已变化，请刷新后核对"}
                    db.execute("UPDATE jobs SET state='cleaned',updated=? WHERE id=?", (now, row["id"]))
                if gain is None or gain < snap["size"] * .9:
                    return {"message": "文件已删除，暂未确认对应空间已全部回收"}
                return {"message": "已删除这一集的视频，记录已保留" if row["pack_json"] else "已删除任务和文件，记录已保留"}
            except Problem:
                break
        self.store.write("UPDATE cleanup_files SET reason=? WHERE job_id=? AND requested=? AND deleted IS NULL",
                         (reason, row["id"], row["requested"]))
        return {"message": reason}

    def cycle(self):
        if not guard.ready()[0]:
            return
        config = self.store.config()
        if not config:
            return
        qb = self.qb_factory(config)
        for sub in self.store.rows("""SELECT s.id FROM subscriptions s JOIN cleanup_rules r ON s.id=r.subscription_id
                                     WHERE s.removed=0 AND (r.days>0 OR EXISTS (
                                         SELECT 1 FROM cleanup_files c WHERE c.subscription_id=s.id
                                         AND c.requested IS NOT NULL AND c.deleted IS NULL)) AND NOT EXISTS
                                     (SELECT 1 FROM subscription_moves m WHERE m.subscription_id=s.id)"""):
            sid = sub["id"]
            partial = set()
            for row in self._rows(sid):
                if row["source_protected"] or not row["included"] or row["deleted"]:
                    continue
                if row["requested"]:
                    if time.time() - row["requested"] > 60:
                        self._reconcile(row, qb)
                elif not row["pinned"] and not row["protected_pack"]:
                    self._observe(row, qb, partial)
            try:
                rule = self._rule(sid)
            except Problem:
                continue
            rows = self._rows(sid)
            plan = self._plan(rows, rule)
            for row in rows:
                c = plan[row["id"]]
                if c["can_delete"] and c["due_at"] <= time.time():
                    try:
                        if row["pack_json"]:
                            # Detaching a sibling persists a new snapshot for every selected episode.
                            row, rule, c = self._current(sid, row["id"])
                            if not c["can_delete"] or c["due_at"] > time.time():
                                continue
                        self._delete(row, rule, c["version"], qb, automatic=True)
                    except Problem:
                        # Re-read all eligibility data on the next cycle.
                        continue

    def run_forever(self):
        while True:
            try:
                self.cycle()
            except Exception as exc:
                print(f"自动清理检查失败（{type(exc).__name__}）", flush=True)
            time.sleep(3600)
