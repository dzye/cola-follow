"""Explicitly reject a single episode. A missing qB task alone never triggers this."""
import json
import time

from . import replacement
from .clients import Problem, info_hash
from .manual_pack import _aliases
from .tracker import wait_for_qb


def _check_exclusive(store, row, current):
    if not current or not info_hash(current.get("hash")).strip("0"):
        raise Problem("无法确认原任务。若已手动删除，请选择保留任务和文件")
    aliases = _aliases(current)
    marks = ",".join("?" for _ in aliases)
    if store.rows(f"""SELECT 1 FROM jobs WHERE id<>? AND hash IN ({marks})
                      UNION ALL SELECT 1 FROM manual_episodes WHERE hash IN ({marks})
                      UNION ALL SELECT 1 FROM manual_downloads WHERE source_kind!='' AND state!='failed'
                        AND hash IN ({marks})
                      UNION ALL SELECT 1 FROM pack_pending WHERE hash IN ({marks})""",
                  (row["id"], *aliases, *aliases, *aliases, *aliases)):
        raise Problem("其他记录共用该任务，请选择保留原任务和文件")


def _remove_task(tracker, sub, row):
    store = tracker.store
    qb = tracker.qb_factory(store.config())
    current = qb.find(row["hash"])
    _check_exclusive(store, row, current)
    try:
        health = {"owner": json.loads(row["submission"])} if row["submission"] else {}
    except (TypeError, ValueError):
        raise Problem("提交记录异常，无法确认任务归属，请保留原任务和文件") from None
    proof = replacement.ownership(store, row, sub, qb, health)
    replacement.verify_task(row, proof, current)
    try:
        qb.remove_without_files(row["hash"])
    except Problem:
        # A lost response is ambiguous. Only check the result, never resend.
        pass
    if wait_for_qb(qb, row["hash"], lambda task: task is None) is not None:
        raise Problem("尚未确认任务已移除，请核对下载器。任务已删除时请选择保留原任务和文件")


def request(tracker, data):
    sid, jid, version = data.get("id"), data.get("job_id"), data.get("version")
    disposition, check = data.get("disposition", "keep"), data.get("check", True)
    if (type(sid) is not int or type(jid) is not int or not isinstance(version, str)
            or disposition not in ("keep", "task", "files") or type(check) is not bool):
        raise Problem("请重新选择要追踪的单集和原任务处理方式")
    store, cleanup = tracker.store, tracker.cleanup

    def subscription():
        sub = store.current(sid)
        if not sub or store.moving(sid) or sid in tracker.scanning:
            raise Problem("订阅已移除、正在检查或正在迁移，请稍后刷新", status=409)
        return sub

    with cleanup.lock:
        sub = subscription()
        row, rule, status = cleanup._current(sid, jid, version)
        if row["source_protected"] and disposition != "keep":
            raise Problem("多站任务保种义务待核实，重新追踪时请保留原任务和文件")
        options = status["retrack"]
        if not options or (disposition != "keep" and not options["can_remove"]):
            raise Problem("不能按此方式处理该记录。合集和外部任务只能保留")
        if disposition == "files" and not status["can_delete"]:
            raise Problem("未通过单集清理检查，请保留原文件")
        if row["pack_json"] and store.rows("""SELECT 1 FROM cleanup_files c JOIN jobs j ON j.id=c.job_id
                WHERE j.hash=? AND c.requested IS NOT NULL AND c.deleted IS NULL""", (row["hash"],)):
            raise Problem("合集清理尚未确认，请先核对清理结果")

    if disposition == "files":
        # Reuse the exact cleanup policy, content proof, one-shot claim and
        # reconciliation. Do not hold the settings lock while reading a video.
        qb = tracker.qb_factory(store.config())
        _check_exclusive(store, row, qb.find(row["hash"]))
        cleanup._delete(row, rule, version, qb)

    with cleanup.lock:
        sub = subscription()
        if disposition == "files":
            row, _, status = cleanup._current(sid, jid)
            if status["state"] != "deleted" or not status["retrack"]:
                raise Problem("未确认任务和文件已删除，暂未重新追踪，请先核对清理结果")
        else:
            cleanup._current(sid, jid, version)
            if disposition == "task":
                _remove_task(tracker, sub, row)
        n, now = row["episode"], time.time()
        with store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            removed = db.execute("""DELETE FROM episodes WHERE job_id=? AND media_id=? AND season=? AND n=?""",
                                 (jid, sub["media_id"], sub["season"], n))
            changed = db.execute("""UPDATE jobs SET state='invalid', updated=?, selection_note='已标为错误资源'
                                    WHERE id=? AND state=? AND hash=? AND torrent_id=? AND replacement_json=''""",
                                 (now, jid, row["state"], row["hash"], row["torrent_id"]))
            if removed.rowcount != 1 or changed.rowcount != 1:
                raise Problem("下载记录已变化，请刷新后核对", status=409)
            db.execute("INSERT INTO episode_retries VALUES(?,?,?,?,?)", (jid, sid, n, disposition, now))
            db.execute("UPDATE cleanup_files SET included=0 WHERE job_id=?", (jid,))
            db.execute("DELETE FROM manual_episodes WHERE media_id=? AND season=? AND n=? AND hash=?",
                       (sub["media_id"], sub["season"], n, info_hash(row["hash"])))
        if not sub["active"]:
            note = "订阅已暂停，恢复后继续匹配"
        elif check:
            tracker.wake.set()
            note = "已安排检查"
        else:
            note = "下次检查时继续匹配"
        return {"message": f"第 {n} 集已排除错误资源，{note}"}
