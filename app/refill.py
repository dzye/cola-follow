"""One scheduled writer. Dashboard refreshes never count towards the threshold."""
import json
import secrets
import sqlite3
import threading
import time
from pathlib import PurePosixPath

from . import refill_sources as sources, refill_retention
from .cleanup import fingerprint, identity
from .clients import Problem, info_hash, valid_path
from .replacement import downloader
from .seeding import inventory, validate
from .source_config import SITES


DEFAULTS = dict(minutes=5, consecutive=3, parallel=1, max_mb=1000, reserve_gb=50,
                min_seeds=1, order="small", free="prefer", hr="exclude", days=0,
                directory="", auto_enabled=False, enabled=[], revision=0)
LIMITS = dict(minutes=(1, 1440), consecutive=(1, 100), parallel=(1, 10), max_mb=(1, 1000000),
              reserve_gb=(0, 1000000), min_seeds=(1, 1000000), days=(0, 3650))


def validate_policy(data, sites=SITES):
    # Pre-switch policies can retain their station choices, but never grant permission.
    if isinstance(data, dict) and "auto_enabled" not in data:
        data = dict(data, auto_enabled=False)
    if not isinstance(data, dict) or set(data) != set(DEFAULTS):
        raise Problem("补种配置不完整，请刷新后重试")
    if type(data["auto_enabled"]) is not bool:
        raise Problem("自动补种总开关须为布尔值")
    for key, (low, high) in LIMITS.items():
        if type(data[key]) is not int or not low <= data[key] <= high:
            raise Problem("请检查补种参数的取值范围")
    enabled, path = data["enabled"], data["directory"]
    if (not isinstance(enabled, list) or any(not isinstance(s, str) or s not in sites for s in enabled)
            or len(set(enabled)) != len(enabled) or type(data["revision"]) is not int
            or data["free"] not in ("only", "prefer", "any") or data["order"] not in ("small", "popular")
            or data["hr"] not in ("exclude", "known", "all")):
        raise Problem("补种站点或筛选条件无效")
    if not isinstance(path, str) or (enabled and not path.strip()):
        raise Problem("请设置 qBittorrent 的独立保种目录")
    if path:
        path = valid_path(path)
        if (path == "/" or path != str(PurePosixPath(path)) or "\\" in path or len(path.encode()) > 900
                or any(len(part.encode()) > 255 for part in path.split("/"))):
            raise Problem("保种目录须为有效的独立子目录")
    return dict(data, directory=path)


def aliases(row):
    return {h for key in ("hash", "infohash_v1", "infohash_v2")
            if (h := info_hash(row.get(key))) and h.strip("0")}


def owned(job, row):
    added = row.get("added_on")
    return (job["hash"] in aliases(row) and type(added) is int and abs(added - job["created"]) < 120
            and (job["added"] is None or job["added"] == added)
            and not row.get("auto_tmm") and row.get("save_path") == job["path"]
            and job["tag"] in [t.strip() for t in str(row.get("tags", "")).split(",")])


class Refill:
    def __init__(self, monitor, preview):
        self.monitor, self.preview = monitor, preview
        self.store, self.lock = monitor.store, monitor.policy_lock
        self.running = threading.Lock()
        self.wake = threading.Event()
        self.streak, self.messages = {}, {}
        monitor.settings = preview.settings
        self.monitor.interval = self.policy()["minutes"] * 60

    def _bindings(self, enabled):
        connection = self.store.config()
        registry = self.preview.settings.registry
        return {s: fingerprint([connection.get("qb_url"), connection.get("qb_user"),
                                registry.sites[s][1], registry.adapter(s)])
                for s in enabled if s in registry.sites}

    def policy(self):
        rows = self.store.rows("SELECT value FROM settings WHERE key='seed_refill'")
        if not rows:
            base = self.store.config().get("save_path", "").rstrip("/")
            return dict(DEFAULTS, directory=base + "/保种" if base else "", enabled=[])
        data = json.loads(rows[0]["value"])
        bindings = data.pop("bindings", {})
        data["enabled"] = [s for s, value in self._bindings(data["enabled"]).items() if bindings.get(s) == value]
        return validate_policy(data, self.monitor.sites)

    def status(self):
        with self.lock:
            policy = self.policy()
            return dict(policy=policy, stations=[
                dict(id=k, label=v[0], risk="item" if k in sources.ITEM_FLAGS else sources.obligation(k, None), streak=self.streak.get(k, 0),
                     message=self.messages.get(k, "")) for k, v in self.monitor.sites.items()],
                recent=self.store.rows("""SELECT id,site,rid,path,size,created,state,days FROM seed_jobs
                    WHERE state='pending' OR id IN (SELECT id FROM seed_jobs ORDER BY id DESC LIMIT 20)
                    ORDER BY id DESC"""))

    def save(self, data):
        value = validate(data.get("minimum"))
        with self.lock:
            old = self.policy()
            cfg = validate_policy(data.get("policy", old), self.monitor.sites)
            if cfg["revision"] != old["revision"]:
                raise Problem("补种设置已更新，请刷新后再保存", status=409)
            if cfg["enabled"] and not self.store.config().get("qb_url"):
                raise Problem("请先配置 qBittorrent，再启用自动补种")
            cfg["revision"] += 1
            stored = dict(cfg, bindings=self._bindings(cfg["enabled"]))
            with self.store.db() as db:
                db.execute("INSERT OR REPLACE INTO settings VALUES('seed_minimum',?)", (str(value),))
                db.execute("INSERT OR REPLACE INTO settings VALUES('seed_refill',?)", (json.dumps(stored),))
            self.streak.clear()
            self.messages.clear()
            self.monitor.interval = cfg["minutes"] * 60
            self.wake.set()
            return dict(minimum=value, **self.status())

    def _current(self, cfg, config, floor):
        return (cfg["auto_enabled"] and floor > 0 and self.policy() == cfg
                and self.store.config() == config and self.monitor.minimum() == floor)

    def _jobs(self, qb, rows):
        key = downloader(qb)
        tasks = {h: r for r in rows for h in aliases(r)}
        jobs = self.store.rows("SELECT * FROM seed_jobs WHERE downloader=? AND state IN ('pending','active','removing')", (key,))
        for job in jobs:
            row = tasks.get(job["hash"])
            if job["state"] == "pending" and row and owned(job, row):
                job.update(state="active", added=row["added_on"])
                self.store.write("UPDATE seed_jobs SET state='active',added=? WHERE id=? AND state='pending'",
                                 (job["added"], job["id"]))
            elif job["state"] == "removing" and not row:
                self.store.write("UPDATE seed_jobs SET state='removed' WHERE id=?", (job["id"],))
                job["state"] = "removed"
        return jobs, tasks

    def abandon(self, job_id):
        """Release a missing, unacknowledged submission. Keep its hash reserved forever."""
        if type(job_id) is not int:
            raise Problem("补种编号无效")
        with self.lock:
            config = self.store.config()
            if not config.get("qb_url"):
                raise Problem("请先连接原下载器核对任务")
            qb = self.monitor.qb_factory(config)
            jobs = self.store.rows("""SELECT * FROM seed_jobs
                WHERE id=? AND downloader=? AND state='pending'""", (job_id, downloader(qb)))
            if not jobs or time.time() - jobs[0]["created"] < 600:
                raise Problem("请在原下载器提交 10 分钟后核对待确认任务")
            job = jobs[0]
            rows = qb.seeding_rows()
            inventory(qb, rows=rows, registry=self.monitor.sites)
            if (qb.find(job["hash"]) is not None or any(job["hash"] in aliases(row)
                    or job["tag"] in str(row.get("tags")) or job["path"] == row.get("save_path") for row in rows)
                    or qb.directory_entries(job["path"]) != []):
                raise Problem("仍有对应任务或文件，不能解除待核实状态")
            self.store.write("UPDATE seed_jobs SET state='abandoned' WHERE id=? AND state='pending'", (job_id,))
            self.streak.pop(job["site"], None)
            self.messages.pop(job["site"], None)
            return {"message": "已跳过原资源，下轮重新检查缺口"}

    def _capacity(self, qb, site, cfg, floor):
        rows = qb.seeding_rows()
        stat = inventory(qb, rows=rows, registry=self.monitor.sites)[0][site]
        jobs, tasks = self._jobs(qb, rows)
        busy = uncounted = 0
        reserved = 0
        for job in jobs:
            current = tasks.get(job["hash"])
            if job["state"] == "pending":
                if job["site"] == site:
                    raise Problem("上次提交待核实，暂停新增，请检查 qB 任务")
                reserved += job["size"]
            elif job["state"] == "active" and current:
                left = current.get("amount_left")
                reserved += left if type(left) is int and left >= 0 else job["size"]
                if job["site"] == site:
                    own = inventory(qb, rows=[current], registry=self.monitor.sites)[0][site]
                    if not own["healthy"]:
                        busy += 1
                        uncounted += int(not own["downloading"])
        gap = floor - stat["healthy"] - stat["downloading"] - uncounted
        if gap <= 0:
            if uncounted:
                raise Problem("已有补种任务尚未正常做种，请核对 qB 和 Tracker")
            raise Problem("已达标或在途任务已覆盖缺口")
        if busy >= cfg["parallel"]:
            raise Problem("补种任务已达并发上限，请等待完成或核对 Tracker")
        remaining = qb.free_space_at(cfg["directory"]) - cfg["reserve_gb"] * 10**9 - reserved
        if remaining <= 0:
            raise Problem("剩余空间不足，已暂停补种")
        return remaining, tasks

    def _submit(self, qb, site, row, value, raw, cfg, config, floor, token):
        tag = "cola-" + secrets.token_hex(16)
        path = valid_path(f"{cfg['directory']}/{site}/{tag}")
        if qb.directory_entries(path) != []:
            raise Problem("无法确认补种专属目录为空")
        with self.lock, self.preview.settings.lock:
            if not self._current(cfg, config, floor) or self._token(site) != token:
                raise Problem("配置已变化，取消提交")
            space, hashes = self._capacity(qb, site, cfg, floor)
            if row.size > space:
                raise Problem("下载后剩余空间不足")
            if value in hashes or qb.find(value) is not None:
                return False
            days = cfg["days"] if sources.obligation(site, row.hr) == "clear" else 0
            with self.store.db() as db:
                db.execute("BEGIN IMMEDIATE")
                if db.execute("""SELECT 1 FROM jobs WHERE hash=? UNION ALL SELECT 1 FROM manual_downloads
                    WHERE hash=? UNION ALL SELECT 1 FROM pack_pending WHERE hash=?
                    UNION ALL SELECT 1 FROM manual_episodes WHERE hash=?""", (value,)*4).fetchone():
                    return False
                try:
                    db.execute("""INSERT INTO seed_jobs(site,rid,hash,downloader,mapping,tag,path,size,created,days,state)
                                VALUES(?,?,?,?,?,?,?,?,?,?,'pending')""",
                               (site, row.rid, value, downloader(qb), identity(qb), tag, path, row.size, time.time(), days))
                except sqlite3.IntegrityError:
                    return False
            try:
                qb.add(raw, path, tag=tag, keep_seeding=True)
            except Problem:
                pass  # A lost reply is not permission to retry.
            self._jobs(qb, qb.seeding_rows())
            if self.store.rows("SELECT 1 FROM seed_jobs WHERE hash=? AND state='pending'", (value,)):
                raise Problem("已请求下载，等待 qB 核实，不会重复提交")
            return True

    def _token(self, site):
        token = self.preview.settings.snapshot()[1].get(site, {}).get("credential")
        if not token:
            raise Problem("请在多站选源的站点管理中配置凭据")
        return token

    def _fill(self, qb, site, cfg, config, floor):
        if site not in sources.MANDATORY | sources.ITEM_FLAGS and cfg["hr"] != "all":
            return "本站无法确认 H&R，按设置跳过"
        if site in sources.MANDATORY and cfg["hr"] == "exclude":
            return "本站有常规保种要求，按 H&R 设置跳过"
        token = self._token(site)
        space, tasks = self._capacity(qb, site, cfg, floor)

        def current():
            return self._current(cfg, config, floor) and self._token(site) == token

        if not current():
            return "配置已变化，取消补种"
        catalogs = self.preview.catalogs
        choices = sources.candidates(catalogs, site, token, cfg)
        previous = self.store.rows("""SELECT site,rid,hash FROM seed_jobs
            UNION ALL SELECT NULL,NULL,hash FROM jobs UNION ALL SELECT NULL,NULL,hash FROM manual_downloads
            UNION ALL SELECT NULL,NULL,hash FROM manual_episodes""")
        known = {j["hash"] for j in previous} | set(tasks)
        tried = {j["rid"] for j in previous if j["site"] == site}
        submitted = inspected = 0
        message = "没有符合大小、做种数、免费和 H&R 条件的新资源"
        for row in choices:
            if inspected >= max(4, cfg["parallel"]) or submitted >= cfg["parallel"]:
                break
            if row.size > space:
                message = "下载后剩余空间不足，已跳过"
                continue
            if row.rid in tried or info_hash(row.digest) in known:
                continue
            if submitted:
                try:
                    space, _ = self._capacity(qb, site, cfg, floor)
                except Problem:
                    break
                if row.size > space:
                    continue
            tried.add(row.rid)
            inspected += 1
            try:
                value, raw = sources.download(catalogs, site, token, row, cfg, current)
            except Problem as exc:
                if not current():
                    break
                message = str(exc)
                continue
            if value in known:
                continue
            known.add(value)
            if self._submit(qb, site, row, value, raw, cfg, config, floor, token):
                submitted += 1
                space -= row.size
                if submitted >= floor:
                    break
        return f"本轮已补种 {submitted} 个" if submitted else message

    def cycle(self):
        if not self.running.acquire(blocking=False):
            return
        try:
            cfg, config, floor = self.policy(), self.store.config(), self.monitor.minimum()
            if not config.get("qb_url"):
                self.streak.clear()
                return
            snapshot = self.monitor.refresh()
            if snapshot["error"] or not floor or not cfg["auto_enabled"] or not cfg["enabled"]:
                self.streak.clear()
                self.messages.clear()
                return
            qb = self.monitor.qb_factory(config)
            jobs, tasks = self._jobs(qb, qb.seeding_rows())
            for item in snapshot["sites"]:
                site = item["id"]
                if site not in cfg["enabled"]:
                    continue
                with self.lock:
                    if not self._current(cfg, config, floor):
                        return
                    gap = floor - item["healthy"] - item["downloading"]
                    hits = min(self.streak.get(site, 0) + 1, cfg["consecutive"]) if gap > 0 else 0
                    self.streak[site] = hits
                message = "在途任务已覆盖缺口" if item["healthy"] < floor else "已达标"
                if hits:
                    message = f"连续不足 {hits}/{cfg['consecutive']} 次"
                try:
                    if hits >= cfg["consecutive"]:
                        message = self._fill(qb, site, cfg, config, floor)
                    elif item["healthy"] > floor:
                        for job in jobs:
                            if job["site"] == site and refill_retention.due(job, tasks.get(job["hash"]), cfg, self.monitor.sites):
                                refill_retention.expire(self, qb, job, cfg, config, floor)
                                message = "已提交到期补种清理，结果见补种记录"
                                break
                except Problem as exc:
                    message = str(exc)
                except Exception:
                    message = "补种检查失败，请检查站点和下载器"
                with self.lock:
                    if self._current(cfg, config, floor):
                        self.messages[site] = message
        except Exception as exc:
            self.streak.clear()
            print(f"做种监控检查失败（{type(exc).__name__}）", flush=True)
        finally:
            self.running.release()

    def run_forever(self):
        while True:
            self.wake.clear()
            self.cycle()
            self.wake.wait(self.monitor.interval)
