"""Conservative failover for automatically submitted multi-site episodes.

A qB hash is the unit of observation and handoff, even for partial packs. Never
infer permission to interrupt transfers from a promotion or a site's HR flag.
"""
import json
import time

from . import notifications, pack_meta, replacement
from .cleanup import fingerprint
from .clients import Problem
from .episodes import format_episodes
from .manual_pack import _aliases
from .refill_sources import obligation
from .source_audit import protection
from .source_config import stall_settings
from .source_preview import order_for
from .tracker import speed_history, wait_for_qb

STOPPED = ("pausedDL", "stoppedDL")
ALL_STOPPED = (*STOPPED, "pausedUP", "stoppedUP")
COUNTERS = ("downloaded", "uploaded", "completed", "progress")
IDLE = ("num_seeds", "num_leechs", "dlspeed", "upspeed")


def now():
    return time.time()


def clear_flag(value):
    return type(value) in (int, str) and str(value) == "0"


def check_original_site(flow, site, job):
    """Recheck the item's current obligation without requesting another .torrent."""
    catalogs = flow.preview.catalogs
    _, keys = flow.settings.snapshot()
    token = keys.get(site, {}).get("credential")
    if not token or catalogs.registry.adapter(site) != "nexusphp":
        raise Problem("无法复核原站保种要求，保留原任务")
    url = "https://" + catalogs.registry.sites[site][1] + "/api/v1/detail/" + str(job["torrent_id"])

    def read():
        data = json.loads(catalogs.get(site, url, {"Authorization": "Bearer " + token, "Accept": "application/json"}))
        item = data["data"]["data"]
        if (data["ret"] != 0 or str(item["id"]) != str(job["torrent_id"])
                or item["hash"].lower() != job["hash"] or obligation(site, item.get("hr")) != "clear"):
            raise Problem("原站保种标记或 Hash 已变化，保留原任务")
    catalogs.read(site, read)


def register(db, sub, pick, switch):
    visited = switch.visited if switch else []
    flag = pick["audit"].get("hr")
    cost = "免费" if pick.get("free") is True else pick.get("cost") or ""
    db.execute("""INSERT INTO source_health(hash,subscription_id,hr,cost,visited,previous)
                  VALUES(?,?,?,?,?,?)""", (pick["audit"]["hash"], sub["id"],
               0 if clear_flag(flag) else 1 if str(flag) == "1" else None, cost,
               json.dumps([*visited, pick["site"]]), switch.value if switch else ""))


def chain(health):
    # The first entry is the initial automatic download. Only confirmed live jobs
    # with this history participate in another handoff, never a cancelled candidate.
    try:
        sites = json.loads(health["visited"])
        if (isinstance(sites, list) and sites and all(isinstance(s, str) and s for s in sites)
                and len(set(sites)) == len(sites) and bool(health["previous"]) == (len(sites) > 1)):
            return sites
    except (ValueError, TypeError):
        pass
    raise Problem("无法核对换源次数，保留当前任务")


def reached_limit(db, value, jobs, count, limit):
    # Consume this threshold even when notifications are off. Enabling them later
    # or changing recipients must not replay past events.
    if db.execute("UPDATE source_health SET limit_handled=1 WHERE hash=? AND limit_handled=0", (value,)).rowcount:
        notifications.switch_limit(db, jobs, count, limit)
    return f"已换源 {count} 次，达到上限 {limit} 次，保留当前任务"


def saved_plan(db):
    saved = db.execute("SELECT value FROM settings WHERE key='source_plan'").fetchone()
    return json.loads(saved[0]) if saved else {}


def confirmed(db, value, jobs):
    """Called only after qB confirms the replacement's selection and running state."""
    health = db.execute("SELECT visited,previous FROM source_health WHERE hash=?", (value,)).fetchone()
    count = len(chain(health)) - 1
    limit = stall_settings(saved_plan(db))["switch_limit"]
    db.execute("UPDATE source_health SET switched_at=? WHERE hash=?", (now(), value))
    if count >= limit:
        return reached_limit(db, value, jobs, count, limit)
    return f"已换源 {count}/{limit} 次"


def layout_id(entries):
    return fingerprint(sorted((e["index"], e["dest"] or e["name"], e["size"], bool(e["dest"]))
                              for e in entries))


def zero(row, field):
    return type(row.get(field)) in (int, float) and row[field] == 0


def transferred(row):
    return any(type(row.get(k)) in (int, float) and row[k] > 0
               for k in (*COUNTERS, "downloaded_session", "uploaded_session"))


def idle(row, states=("stalledDL",)):
    return (row.get("state") in states and all(zero(row, k) for k in (*COUNTERS, *IDLE))
            and not transferred(row) and type(row.get("size")) is int and row["size"] > 0
            and row.get("amount_left") == row["size"] and not row.get("force_start"))


def cancel(store, value, message):
    """Discard only an unarmed staging claim. Keep its hash and any qB task as evidence."""
    with store.db() as db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("""DELETE FROM source_pending WHERE hash=? AND armed=0 AND hash IN
                     (SELECT hash FROM source_health WHERE previous!='')""", (value,)).rowcount:
            db.execute("""UPDATE jobs SET state='cancelled',selection_note=?,updated=?
                          WHERE hash=? AND multi=1 AND state='pending'""",
                       ("换源已取消，保留候选及原任务 · " + message, time.time(), value))
            db.execute("""UPDATE jobs SET selection_note=? WHERE state='sent' AND multi=1
                          AND hash=(SELECT previous FROM source_health WHERE hash=?)""",
                       ("换源已取消，请核对下载器，不再自动提交其他候选", value))


def owned(qb, job, row):
    owner = speed_history(job).get("owner")
    if (not isinstance(owner, dict) or owner.get("hash") != job["hash"]
            or owner.get("downloader") != replacement.downloader(qb)
            or not owner.get("added") or not owner.get("tag")
            or not row or row.get("tags") != owner["tag"]):
        raise Problem("无法确认下载器和原任务归属")
    replacement.verify_task(job, owner, row)
    return row


def confirm_stopped(store, qb, value):
    jobs = store.rows("SELECT * FROM jobs WHERE hash=? AND state='superseded' AND multi=1 LIMIT 1", (value,))
    if not jobs:
        raise Problem("原任务记录不明，请核对下载器")
    row = owned(qb, jobs[0], qb.find(value))
    if not idle(row, STOPPED):
        # Only called immediately after this scan's stop, never on restart.
        if transferred(row) and row["state"] in ALL_STOPPED:
            qb.start(value)
        raise Problem("原任务停止状态或传输量已变化，请核对后再启动替代任务")


def check_files(store, qb, health):
    files = qb.files(health["hash"])
    layout = []
    for f in files:
        if transferred(f):
            store.write("UPDATE source_health SET transferred=1 WHERE hash=?", (health["hash"],))
            raise Problem("原任务文件已有进度，保留原任务")
        if not zero(f, "progress") or type(f.get("priority")) is not int or type(f.get("index")) is not int:
            raise Problem("原任务文件已有进度或选择状态不明")
        layout.append((f["index"], "/".join(pack_meta._qb_path(f.get("name"))), f.get("size"), f["priority"] > 0))
    if not layout or fingerprint(sorted(layout)) != health["layout"]:
        raise Problem("原任务文件或选集已变化，保留原任务")


def snapshot(store, health):
    rows = store.rows("""SELECT j.*,c.owner_tag,c.registered_hash,c.subscription_id,e.n
        FROM jobs j LEFT JOIN cleanup_files c ON c.job_id=j.id
        LEFT JOIN episodes e ON e.job_id=j.id AND e.season=j.season AND e.media_id=j.media_id
        WHERE j.hash=? ORDER BY j.id""", (health["hash"],))
    if not rows or any(r["state"] != "sent" or not r["multi"] or r["n"] is None
                        or str(r["n"]) != r["label"] or r["subscription_id"] != health["subscription_id"]
                        or r["registered_hash"] != health["hash"] or r["source_site"] != rows[0]["source_site"]
                        or r["actual_path"] != r["save_path"] or r["prepare_new"] or r["replacement_json"]
                        for r in rows):
        raise Problem("原任务存在其他归属、集号变化或未完成操作")
    return rows


class Switch:
    def __init__(self, flow, sub, qb, config, health, jobs):
        self.flow, self.store, self.qb = flow, flow.store, qb
        self.sub, self.config, self.health = sub, config, health
        self.jobs, self.value = jobs, health["hash"]
        self.numbers = {j["n"] for j in jobs}
        self.visited = chain(health)
        self.stamp = flow.stamp()

    def original(self):
        row = self.qb.find(self.value)
        for job in self.jobs:
            owned(self.qb, job, row)
            if row["tags"] != job["owner_tag"]:
                raise Problem("任务归属标签已变化")
        if transferred(row):
            self.store.write("UPDATE source_health SET transferred=1 WHERE hash=?", (self.value,))
        if not idle(row):
            raise Problem("原任务状态或传输量已变化，取消换源")
        aliases = json.dumps(_aliases(row))
        if self.store.rows("""WITH aliases AS (SELECT value FROM json_each(?))
            SELECT 1 FROM jobs WHERE hash IN aliases AND hash!=?
            UNION ALL SELECT 1 FROM manual_episodes WHERE hash IN aliases
            UNION ALL SELECT 1 FROM manual_downloads WHERE hash IN aliases AND state!='failed'
            UNION ALL SELECT 1 FROM seed_jobs WHERE hash IN aliases AND state!='removed'
            UNION ALL SELECT 1 FROM pack_pending WHERE hash IN aliases
            UNION ALL SELECT 1 FROM source_pending WHERE hash IN aliases LIMIT 1""", (aliases, self.value)):
            raise Problem("其他记录共用此任务，保留原任务")
        return row

    def verify(self):
        current = self.store.current(self.sub["id"])
        if (not current or not current["active"] or not current["multi"] or self.store.moving(current["id"])
                or any(current[k] != self.sub[k] for k in ("save_path", "source_free", "locked_resolution"))
                or self.store.config() != self.config or self.flow.stamp() != self.stamp
                or snapshot(self.store, self.health) != self.jobs
                or not self.store.rows("""SELECT 1 FROM source_health WHERE hash=? AND transferred=0
                                      AND since=? AND sampled=? AND revision=? AND streak=?
                                      AND visited=? AND switched_at IS ?""",
                    (self.value, self.health["since"], self.health["sampled"], self.health["revision"],
                     self.health["streak"], self.health["visited"], self.health["switched_at"]))):
            raise Problem("订阅、方案或传输记录已变化，取消换源")
        check_files(self.store, self.qb, self.health)
        return self.original()

    def run(self, plan):
        from . import source_delivery
        job = self.jobs[0]
        site = job["source_site"]
        registry = self.flow.settings.registry
        order = order_for(plan, job["source_kind"], str(self.sub["id"]), registry)
        if self.stamp[0] != plan["revision"]:
            raise Problem("站点方案已更新，等待重新检查")
        if site not in order or site not in plan["enabled"] or self.visited[-1] != site:
            return "原站已停用或移出当前方案，保留原任务"
        order = [s for s in order[order.index(site)+1:] if s not in self.visited]
        if not order:
            return "没有后续优先级站点，保留原任务"
        original = self.verify()
        alternative = self.flow.alternative(self.sub, self.qb, self.numbers, order, self.health["cost"], original["size"])
        if not alternative:
            return "后续站点未找到同画质、计费安全且覆盖全部选集的候选，保留原任务"
        check_original_site(self.flow, site, job)
        pick, raw = alternative
        prepared = source_delivery.preflight(self.qb, self.sub["save_path"], pick, raw, isolated=True)
        self.target = registry.sites[pick["site"]][0]
        with self.flow.tracker.cleanup.lock, self.flow.settings.lock:
            self.verify()
            source_delivery.deliver(self.store, self.qb, self.sub, pick, raw, False, self.config,
                                    prepared, switch=self)
        status = "，已达换源上限" if len(self.visited) >= plan["switch_limit"] else ""
        return f"已切换至{self.target}，原任务停止并保留{status}"

    def handoff(self, value, jobs, candidate):
        """The new hash is already confirmed stopped, named and selected."""
        if not idle(candidate, STOPPED) or {j["n"] for j in jobs} != self.numbers:
            raise Problem("替代任务状态或选集不符")
        self.verify()
        try:
            self.qb.stop(self.value)
        except Problem:
            pass  # An ambiguous reply is not permission to send a second stop.
        stopped = wait_for_qb(self.qb, self.value, lambda r: not r or r["state"] in ALL_STOPPED)
        owned(self.qb, self.jobs[0], stopped)
        if stopped["state"] not in ALL_STOPPED:
            raise Problem("未确认原任务停止，请核对下载器")
        try:
            if not idle(stopped, STOPPED):
                raise Problem("停止时发现传输或状态变化，取消换源")
            check_files(self.store, self.qb, self.health)
            with self.store.db() as db:
                db.execute("BEGIN IMMEDIATE")
                if not db.execute("UPDATE source_pending SET armed=1 WHERE hash=? AND armed=0", (value,)).rowcount:
                    raise Problem("替代任务预留已变化")
                for job in jobs:
                    changed = db.execute("""UPDATE episodes SET job_id=? WHERE media_id=? AND season=? AND n=?
                        AND job_id IN (SELECT id FROM jobs WHERE hash=? AND state='sent' AND multi=1)""",
                        (job["id"], job["media_id"], job["season"], job["n"], self.value))
                    if changed.rowcount != 1:
                        raise Problem("原任务集号已变化")
                count = db.execute("""UPDATE jobs SET state='superseded',selection_note=?,updated=?
                            WHERE hash=? AND state='sent' AND multi=1""",
                            (f"零传输停滞，已切换至{self.target}，保留原任务和文件", time.time(), self.value)).rowcount
                if count != len(jobs):
                    raise Problem("原任务归属已变化")
        except Exception:
            # Only undo our own confirmed stop. No fallback may start on this path.
            row = owned(self.qb, self.jobs[0], self.qb.find(self.value))
            if transferred(stopped) or transferred(row):
                self.store.write("UPDATE source_health SET transferred=1 WHERE hash=?", (self.value,))
            if row["state"] in ALL_STOPPED:
                self.qb.start(self.value)
            raise


def observe(store, health, row, plan, interval):
    """Only consecutive, comparable samples count. Traffic is a permanent veto."""
    ts = now()
    previous = health["sampled"]
    seen = bool(health["transferred"] or transferred(row))
    amount = row.get("downloaded")
    waiting = (row.get("state") == "stalledDL" and zero(row, "dlspeed")
               and type(amount) is int and amount >= 0 and row.get("progress") != 1)
    eligible = waiting and (seen or idle(row))
    reset = (not eligible or previous is None or not 0 <= ts-previous <= max(120, 2*interval*60)
             or plan["revision"] != health["revision"] or amount != health["bytes"])
    if not eligible:
        since, streak = None, 0
    elif reset or not health["streak"] or health["since"] is None:
        since, streak = ts, 1
    else:
        since, streak = health["since"], health["streak"] + int(ts > previous)
    sample = dict(since=since, sampled=ts, streak=streak, bytes=amount, transferred=int(seen),
                  revision=plan["revision"], retry_after=None if reset else health["retry_after"],
                  finished=int(row.get("progress") == 1 and row.get("amount_left") == 0))
    # A pause/resume while qB was answering invalidates this observation.
    # Even a stale sample may provide evidence that a transfer took place.
    with store.db() as db:
        changed = db.execute("""UPDATE source_health SET since=:since,sampled=:sampled,streak=:streak,
                bytes=:bytes,finished=:finished,transferred=max(transferred,:transferred),
                revision=:revision,retry_after=:retry_after WHERE hash=:hash AND sampled IS :previous
                AND streak=:old_streak AND revision IS :old_revision""",
                dict(sample, hash=health["hash"], previous=previous, old_streak=health["streak"],
                     old_revision=health["revision"]))
        if not changed.rowcount:
            if seen:
                db.execute("UPDATE source_health SET transferred=1 WHERE hash=?", (health["hash"],))
            return False
    health.update(sample)
    return (since is not None and streak >= plan["stall_checks"]
            and ts-since >= plan["stall_minutes"]*60)


def scan(flow, sub, qb, config, notes, problems):
    store = flow.store
    plan, _ = flow.settings.snapshot()
    if not plan["stall_minutes"]:
        return
    items = store.rows("""SELECT h.* FROM source_health h WHERE subscription_id=? AND layout!='' AND finished=0
                      AND NOT EXISTS (SELECT 1 FROM source_health successor WHERE successor.previous=h.hash)
                      AND EXISTS (SELECT 1 FROM jobs j WHERE j.hash=h.hash AND j.state='sent' AND j.multi=1)
                      ORDER BY h.sampled,h.hash""", (sub["id"],))
    for offset in range(0, len(items), 80):
        batch = items[offset:offset+80]
        try:
            rows = qb.find_many([h["hash"] for h in batch])
        except Problem:
            store.write("UPDATE source_health SET since=NULL,sampled=NULL,streak=0,retry_after=NULL WHERE subscription_id=?", (sub["id"],))
            problems.append("未能确认下载状态，停滞计时已重置")
            return
        for h in batch:
            value = h["hash"]
            row = rows.get(value) or {}
            try:
                had_stall = h["since"] is not None
                if not observe(store, h, row, plan, config.get("interval", 15)):
                    if had_stall and h["since"] is None and row.get("state") in (
                            "downloading", "stalledUP", "uploading", "forcedUP"):
                        store.write("""UPDATE jobs SET selection_note='已恢复传输，保留任务并继续保种保护'
                                       WHERE hash=? AND multi=1 AND state='sent' AND selection_note LIKE '%停滞%'""", (value,))
                    continue
                jobs = snapshot(store, h)
                site = jobs[0]["source_site"]
                registry = flow.settings.registry
                if site not in registry.sites:
                    continue
                label = registry.sites[site][0] + " 第 " + format_episodes([j["n"] for j in jobs]) + " 集停滞"
                count = len(chain(h)) - 1
                if h["transferred"] or obligation(site, h["hr"]) != "clear":
                    reason = "已有传输" if h["transferred"] else "H&R 标记存在或未知"
                    message = f"{label} · {reason}，保留原任务并核对保种义务。"+protection(site, h["hr"], registry)["rule"]
                elif count >= plan["switch_limit"]:
                    # Also covers a user lowering the limit on a running subscription.
                    with store.db() as db:
                        db.execute("BEGIN IMMEDIATE")
                        if (saved_plan(db).get("revision", 0) != plan["revision"]
                                or not db.execute("""SELECT 1 FROM source_health h JOIN subscriptions s
                                    ON h.subscription_id=s.id WHERE h.hash=? AND h.sampled=? AND h.transferred=0
                                    AND s.active=1 AND s.multi=1 AND s.removed=0""", (value, h["sampled"])).fetchone()):
                            continue
                        message = label + " · " + reached_limit(db, value, jobs, count, plan["switch_limit"])
                elif count and h["switched_at"] is None:
                    message = label + " · 无法核对上次换源时间，保留当前任务"
                elif count and h["sampled"] < h["switched_at"] + plan["switch_cooldown_hours"]*3600:
                    message = f"{label} · 已换源 {count}/{plan['switch_limit']} 次，仍在 {plan['switch_cooldown_hours']} 小时冷却期"
                elif h["retry_after"] and h["sampled"] < h["retry_after"]:
                    continue
                else:
                    store.write("UPDATE source_health SET retry_after=? WHERE hash=?",
                                (h["sampled"] + max(60, plan["stall_minutes"]*60), value))
                    switch = Switch(flow, sub, qb, config, h, jobs)
                    message = label + " · " + switch.run(plan)
                notes.append(message)
            except Problem as exc:
                message = "停滞换源待核对 · " + str(exc)
                problems.append(message)
            store.write("""UPDATE jobs SET selection_note=? WHERE hash=? AND multi=1 AND state='sent'
                           AND selection_note!=?""", (message, value, message))
