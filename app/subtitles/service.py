"""Durable subtitle queue. The worker holds the cleanup lock only at the file commit boundary."""
import json
import os
import re
from pathlib import PurePosixPath
import shutil
import threading
import time

from .. import notifications
from ..clients import Problem
from ..cleanup import fingerprint
from ..replacement import downloader
from . import config, hardsubs, jobs, media, storage
from .match import eligible, matches
from .providers import Providers, SITES

STATES = dict(queued="等待检查", running="处理中", exists="已有中文", saved="已保存", review="待确认",
              missing="暂无字幕", error="处理异常", ignored="已忽略", stale="任务已变化", cleaned="已清理")
DELAYS = (2, 6, 12, 24)


class Subtitles:
    def __init__(self, store, qb_factory, lock):
        self.store, self.factory, self.lock = store, qb_factory, lock
        self.providers = Providers(store)
        self.wake = threading.Event()
        self.config_lock = threading.RLock()
        self.blobs = {}
        self.last_error = ""

    def settings(self):
        cfg = config.load(self.store)
        return {**{k: v for k, v in cfg.items() if k not in SITES},
                "keys": {s: bool(cfg[s] or config.environment(s)) for s in SITES},
                "stored": {s: bool(cfg[s]) for s in SITES},
                "environment": {s: bool(config.environment(s)) for s in SITES},
                "quota": self.providers.quota.copy(), "errors": self.providers.errors.copy(),
                "probe": bool(shutil.which("ffprobe")), "ocr": hardsubs.available(),
                "ready": config.ready(), "error": self.last_error}

    def dashboard(self, history):
        if not history:
            return
        rows = self.store.rows(f"""SELECT job,hash,state FROM subtitle_tasks WHERE job IN
                    ({','.join('?' for _ in history)}) ORDER BY updated""", [str(j["id"]) for j in history])
        states = {(r["job"], r["hash"]): STATES[r["state"]] for r in rows}
        for j in history:
            j["subtitle_status"] = states.get((str(j["id"]), j["hash"]), "")

    def qb(self):
        cfg = self.store.config()
        if not cfg:
            raise Problem("请先配置下载器")
        return self.factory(cfg)

    @staticmethod
    def search_args(data):
        q, s = data.get("keyword", ""), data.get("site", "")
        if not isinstance(q, str) or len(q) > 160 or s not in ("", *SITES):
            raise Problem("请检查搜索条件")
        return dict(keyword=q.strip(), site=s, force=True)

    def action(self, action, data):
        if action == "settings":
            return self.settings()
        if action == "save":
            with self.config_lock:
                previous = config.load(self.store)
                config.save(self.store, data)
                current = config.load(self.store)
                if any(current[s] != previous[s] for s in (*SITES, "sources")):
                    self.store.write("""UPDATE subtitle_tasks SET due=?,state='queued',revision=revision+1
                        WHERE state='error' AND due IS NULL AND json_extract(command,'$.manual')=0
                        AND created>=?""", (time.time(), time.time()-current["days"]*86400))
            self.wake.set()
            return self.settings()
        if action == "test":
            s = data.get("site")
            if not isinstance(s, str) or s not in SITES:
                raise Problem("未知字幕服务")
            key = config.credential(config.load(self.store), s, data.get("key", ""))
            if not key:
                raise Problem("请填写密钥")
            return {"message": self.providers.test(s, key)}
        if action == "list":
            return self.listing(data)
        if action == "scan":
            if not config.ready():
                raise Problem("请先检查字幕服务目录与 ffprobe")
            selected = data.get("jobs")
            if not isinstance(selected, list) or not 1 <= len(selected) <= 100:
                raise Problem("请在下载记录选择最多 100 条任务")
            cfg = config.load(self.store)
            search = self.search_args(data) if data.get("force") is True else {}
            count = self.enqueue(cfg, {str(k) for k in selected}, **search)
            if not count:
                raise Problem("没有符合条件的已完成视频，请检查文件选择、下载状态和归属标签")
            self.wake.set()
            return {"message": f"已核对 {count} 个视频"}
        tid = data.get("task")
        if type(tid) is not int or action not in ("ignore", "search", "use", "check"):
            raise Problem("请选择有效的字幕任务")
        cmd = {"manual": True}
        if action == "search":
            cmd.update(self.search_args(data))
        if action == "check":
            cmd["local_only"] = True
        with self.lock, self.store.db() as db:
            if action == "use":
                cid = data.get("choice")
                if type(cid) is not int or not db.execute(
                        "SELECT 1 FROM subtitle_choices WHERE id=? AND task=? AND expires>?", (cid, tid, time.time())).fetchone():
                    raise Problem("候选已过期，请重新搜索")
                cmd["choice"] = cid
            ignore = action == "ignore"
            if not db.execute("""UPDATE subtitle_tasks SET state=?,message='',command=?,revision=revision+1,
                            updated=?,due=?,attempts=0 WHERE id=? AND state!='cleaned'
                            AND (? OR (due IS NULL AND state IN ('exists','review','missing','error')))""",
                              ("ignored" if ignore else "queued", json.dumps(cmd), time.time(),
                               None if ignore else time.time(), tid, action != "check")).rowcount:
                raise Problem("字幕任务已失效")
        self.wake.set()
        return {"message": "已忽略" if ignore else "已加入字幕队列"}

    def listing(self, data):
        job, page = str(data.get("job", "")), data.get("page", 1)
        if type(page) is not int or not 1 <= page <= 100000:
            raise Problem("页码无效")
        rows = self.store.rows("""SELECT id,job,state,message,due,detail FROM subtitle_tasks
                      WHERE (?='' OR job=?) ORDER BY updated DESC,id DESC LIMIT 21 OFFSET ?""",
                               (job, job, (page-1)*20))
        for r in rows[:20]:
            d = json.loads(r.pop("detail"))
            r.update(file=PurePosixPath(d["path"]).name, status=STATES[r["state"]], external=r["job"].startswith("qb-"))
            r["choices"] = [{"id": c["id"], **json.loads(c["meta"])} for c in self.store.rows(
                "SELECT id,meta FROM subtitle_choices WHERE task=? AND expires>? ORDER BY id", (r["id"], time.time()))]
        return {"tasks": rows[:20], "more": len(rows) > 20, "error": self.last_error}

    def enqueue(self, cfg, requested=None, force=False, site='', keyword=''):
        count = 0
        for d in jobs.discover(self.store, self.qb(), cfg, requested):
            now = time.time()
            uid = fingerprint([d[k] for k in ("job", "hash", "owner", "added", "index", "size")])
            cmd = json.dumps(dict(manual=requested is not None, force=force, site=site, keyword=keyword))
            with self.store.db() as db:
                db.execute("""INSERT OR IGNORE INTO subtitle_tasks(uid,job,hash,detail,state,created,updated,due,command)
                        VALUES(?,?,?,?,'queued',?,?,?,?)""",
                           (uid, d["job"], d["hash"], json.dumps(d), now, now, now, cmd))
                if requested is not None:
                    states = ("missing", "error", "stale", "exists") + (("saved", "ignored", "review") if force else ())
                    db.execute(f"""UPDATE subtitle_tasks SET detail=?,command=?,state='queued',attempts=0,due=?,
                             updated=?,revision=revision+1 WHERE uid=? AND state IN ({','.join('?' for _ in states)})""",
                               (json.dumps(d), cmd, now, now, uid, *states))
            count += 1
        return count

    def candidates(self, cfg, cmd, d, duration, refs):
        v = dict(d["video"], keyword=cmd.get("keyword", ""))
        options, seen, errors = [], set(), []
        for site in cfg["sources"]:
            key = config.credential(cfg, site)
            if not key or cmd.get("site") and site != cmd["site"]:
                continue
            attempted = 0
            try:
                items = self.providers.search(site, key, v, cmd.get("keyword", ""), bool(cmd.get("force")))
                for item in items:
                    ident = site, item["id"]
                    if ident in seen or not any(eligible(v, item, n) for n in item["names"] or [""]):
                        continue
                    seen.add(ident)
                    attempted += 1
                    try:
                        if ident not in self.blobs:
                            blob = self.providers.download(item, key)
                            if sum(map(len, self.blobs.values())) + len(blob) > 64*1024**2:
                                self.blobs.clear()
                            self.blobs[ident] = blob
                        options.extend(matches(v, item, self.blobs[ident], duration, refs, cfg))
                    except Problem as e:
                        if e.code in ("auth", "quota"):
                            raise
                        errors.append(e)
                    if attempted >= 3 or (not cmd.get("force") and any(x["score"] >= 85 for x in options)):
                        break
            except Problem as e:
                errors.append(e)
            if not cmd.get("force") and any(x["score"] >= 85 for x in options):
                break
        if not options and errors:
            raise errors[0]
        if not options and not any(config.credential(cfg, s) for s in cfg["sources"] if not cmd.get("site") or s == cmd["site"]):
            raise Problem("所选字幕服务未启用或未配置密钥", "auth")
        options.sort(key=lambda x: (-x["score"], cfg["languages"].index(x["lang"]), cfg["formats"].index(x["format"])))
        unique = {}
        for x in options:
            unique.setdefault(storage.digest(x["data"]), x)
        return list(unique.values())[:8]

    def commit(self, task, d, choice, cfg, manual=False):
        # Network verification happens before the final short critical section.
        if choice["site"] not in cfg["sources"] or not config.credential(cfg, choice["site"]):
            raise Problem("字幕服务已停用，请重新选择")
        latest = jobs.verify(self.store, self.qb(), cfg, d)
        path = PurePosixPath(d["path"])
        suffix = ".zh-CN." if choice["lang"].startswith("简") else ".zh-TW."
        target = path.with_suffix(suffix + choice["format"])
        if target.name.casefold() in latest["reserved"]:
            raise Problem("同名文件属于种子，禁止覆盖")
        with self.lock, self.config_lock, self.store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            if config.load(self.store) != cfg or not db.execute(
                    "SELECT 1 FROM subtitle_tasks WHERE id=? AND revision=?", (task["id"], task["revision"])).fetchone():
                raise Problem("字幕设置或任务已更改", "stale")
            if d["job"].isdigit() and not db.execute("""SELECT 1 FROM jobs j JOIN cleanup_files c ON c.job_id=j.id
                JOIN subscriptions s ON s.id=c.subscription_id WHERE j.id=? AND j.hash=? AND j.state='sent'
                AND s.removed=0 AND j.save_path=? AND j.replacement_json='' AND c.requested IS NULL
                AND NOT EXISTS (SELECT 1 FROM subscription_moves WHERE subscription_id=s.id)""",
                    (d["job"], d["hash"], d["base"])).fetchone():
                raise Problem("迁移、清理或换源中，已取消写入", "stale")
            old = db.execute("SELECT * FROM subtitle_files WHERE task=?", (task["id"],)).fetchone()
            mapping = storage.identity()
            if old and old["mapping"] != mapping:
                raise Problem("字幕目录映射已更改，请核对原文件")
            if old and not manual:
                raise Problem("已有已管理的字幕，请手动更换")
            with storage.video(d["path"], d["size"]) as (_, fd, name):
                if not manual and storage.existing(fd, name):
                    raise Problem("已存在外挂字幕，取消写入")
                same = old and old["path"] == str(target)
                if old and not same:
                    if PurePosixPath(old["path"]).parent != path.parent or storage.digest(
                            storage.read(fd, PurePosixPath(old["path"]).name)) != old["digest"]:
                        raise Problem("原字幕已变化，禁止替换")
                storage.publish(fd, target.name, choice["data"], old["digest"] if same else None)
                if old and not same:
                    storage.relocate(old)
                db.execute("""INSERT INTO subtitle_files VALUES(?,?,?,?,?,?,?) ON CONFLICT(task) DO UPDATE SET
                           path=excluded.path,digest=excluded.digest,site=excluded.site,lang=excluded.lang,remote=excluded.remote""",
                           (task["id"], str(target), mapping, storage.digest(choice["data"]), choice["site"], choice["lang"], choice["remote"]))
        return "saved", f"{SITES[choice['site']]} · {choice['lang']} · {choice['score']} 分 · {target.name}"

    def check_picture(self, src, duration, refresh):
        # Remember only complete negative scans, so provider retries don't repeatedly decode a film.
        stat = os.fstat(src)
        key = "ocr:v1:" + fingerprint([stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns])
        if refresh:
            self.store.write("DELETE FROM subtitle_search_cache WHERE key=?", (key,))
        elif self.store.rows("SELECT 1 FROM subtitle_search_cache WHERE key=? AND expires>?", (key, time.time())):
            return ""
        note = hardsubs.detect(src, duration)
        if not note:
            self.store.write("INSERT OR REPLACE INTO subtitle_search_cache VALUES(?,?,?)",
                             (key, time.time() + 30*86400, "[]"))
        return note

    def inspect_local(self, src, fd, name, cfg, *, force=False, refresh=False):
        if not force and storage.existing(fd, name):
            return None, [], "已有外挂中文"
        duration, tracks, note = media.inspect(src)
        if not force and not note and cfg["hardsub"]:
            note = self.check_picture(src, duration, refresh)
        return duration, tracks, note

    def process(self, task, cfg):
        d, cmd = json.loads(task["detail"]), json.loads(task["command"])
        if "choice" in cmd:
            rows = self.store.rows("SELECT * FROM subtitle_choices WHERE task=? AND id=? AND expires>?",
                                   (task["id"], cmd["choice"], time.time()))
            if not rows:
                raise Problem("候选字幕已过期")
            choice = dict(json.loads(rows[0]["meta"]), data=rows[0]["body"])
            return self.commit(task, d, choice, cfg, True)
        jobs.verify(self.store, self.qb(), cfg, d)
        with storage.video(d["path"], d["size"]) as (src, fd, name):
            duration, tracks, note = self.inspect_local(src, fd, name, cfg, force=cmd.get("force"),
                                                        refresh=cmd.get("local_only"))
            if not cmd.get("force"):
                if note:
                    return ("review" if "待确认" in note else "exists"), note
                marked = " ".join((d["video"]["original"], d["video"]["release"]))
                if re.search(r"硬字幕|内嵌中[字文]|中英双字|hardsub|(?<![a-z])(?:chs|cht)(?![a-z])", marked, re.I):
                    return "review", "片名标注可能含硬字幕，请确认后手动搜索"
                if cmd.get("local_only"):
                    return "missing", "本地未检出中文字幕，未搜索字幕站"
            refs = media.reference(src, duration, tracks)
        choices = self.candidates(cfg, cmd, d, duration, refs)
        with self.store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM subtitle_tasks WHERE id=? AND revision=?", (task["id"], task["revision"])).fetchone():
                return "stale", "任务已变化"
            db.execute("DELETE FROM subtitle_choices WHERE task=?", (task["id"],))
            for x in choices:
                db.execute("INSERT INTO subtitle_choices(task,meta,body,expires) VALUES(?,?,?,?)",
                           (task["id"], json.dumps({k: v for k, v in x.items() if k != "data"}), x["data"], time.time()+86400))
        if not choices:
            return "missing", "暂无符合季集、版本和语种要求的字幕"
        if choices[0]["score"] < 85 or cmd.get("force"):
            return "review", "请核对候选字幕后手动选择"
        return self.commit(task, d, choices[0], cfg)

    def work(self):
        cfg = config.load(self.store)
        with self.store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""SELECT * FROM subtitle_tasks t WHERE due<=? AND
                NOT EXISTS (SELECT 1 FROM subscription_moves m JOIN cleanup_files c
                  ON m.subscription_id=c.subscription_id WHERE c.job_id=CAST(t.job AS INTEGER))
                AND
                (? OR json_extract(command,'$.manual')=1) ORDER BY json_extract(command,'$.manual') DESC,due,id LIMIT 1""",
                             (time.time(), cfg["enabled"])).fetchone()
            if not row:
                return False
            db.execute("UPDATE subtitle_tasks SET state='running',updated=? WHERE id=?", (time.time(), row["id"]))
        code = ""
        try:
            state, message = self.process(row, cfg)
        except Problem as exc:
            state, message, code = "stale" if exc.code == "stale" else "error", str(exc), exc.code
        except Exception as exc:
            state, message, code = "error", f"检查目录权限、字幕格式和下载连接（{type(exc).__name__}）", "retry"
        now, due = time.time(), None
        count = row["attempts"]
        cmd = json.loads(row["command"])
        if cfg["retry"] and not (cmd.get("force") or cmd.get("local_only")) and (
                state == "missing" or code in ("retry", "quota")):
            start = row["created"]
            due = (start + DELAYS[count]*3600 if count < len(DELAYS) else now + 86400)
            due = max(now+300, due)
            if code == "quota":
                due = now + 1800
            if due > start + cfg["days"]*86400:
                due = None
        with self.store.db() as db:
            changed = db.execute("""UPDATE subtitle_tasks SET state=?,message=?,updated=?,due=?,attempts=attempts+1
                                 WHERE id=? AND revision=?""", (state, message, now, due, row["id"], row["revision"]))
            wx = notifications.settings(db)
            if changed.rowcount and not cmd.get("local_only") and wx["enabled"] and state in cfg["events"] and row["state"] != state:
                title = notifications.safe_title(json.loads(row["detail"])["video"], wx, "视频")
                topic = f"subtitle-{row['hash']}-{state}"
                subject = "字幕" + STATES[state]
                # Never send raw filenames, release strings or provider errors.
                content = title if wx["hide_title"] or state != "saved" else title + " · " + message.rsplit(" · ", 1)[0]
                # Coalesce consecutive episodes of one pack before the sender wakes up.
                if not db.execute("""UPDATE notification_outbox SET content=substr(content||char(10)||?,1,1300)
                                   WHERE topic=? AND due>? AND attempts=0""", (content, topic, now)).rowcount:
                    notifications.enqueue(db, topic, subject, content)
                    db.execute("UPDATE notification_outbox SET due=? WHERE id=last_insert_rowid()", (now+60,))
        return True

    def reconcile(self):
        # The existing move and deletion state machines are the only authority for file lifecycle.
        with self.lock:
            rows = self.store.rows("""SELECT t.id,t.hash,t.detail,j.state,j.save_path,j.actual_path,f.path,f.digest,f.mapping
                FROM subtitle_tasks t JOIN jobs j ON t.job=CAST(j.id AS TEXT) AND t.hash=j.hash
                JOIN cleanup_files c ON c.job_id=j.id LEFT JOIN subtitle_files f ON t.id=f.task
                WHERE NOT EXISTS (SELECT 1 FROM subscription_moves m WHERE m.subscription_id=c.subscription_id)
                AND t.state NOT IN ('cleaned','stale') AND (j.state='cleaned' OR
                  (j.state='sent' AND json_extract(t.detail,'$.base')!=j.save_path AND j.actual_path=j.save_path))""")
            for r in rows:
                d = json.loads(r["detail"])
                cleaned = r["state"] == "cleaned"
                try:
                    if not cleaned:
                        d["base"] = r["save_path"]
                        d["path"] = str(PurePosixPath(d["base"]) / d["relative"])
                        with storage.video(d["path"], d["size"]):
                            pass
                    if r["path"]:
                        if r["mapping"] != storage.identity() or d["owner"] != downloader(self.qb()):
                            raise Problem("原字幕目录或下载器已变更")
                        target = None if cleaned else str(PurePosixPath(d["path"]).with_name(PurePosixPath(r["path"]).name))
                        storage.relocate(r, target)
                    with self.store.db() as db:
                        if cleaned:
                            db.execute("DELETE FROM subtitle_files WHERE task=?", (r["id"],))
                            db.execute("UPDATE subtitle_tasks SET state='cleaned',due=NULL,message='',revision=revision+1 WHERE id=?", (r["id"],))
                        else:
                            if r["path"]:
                                db.execute("UPDATE subtitle_files SET path=? WHERE task=?", (target, r["id"]))
                            db.execute("UPDATE subtitle_tasks SET detail=?,revision=revision+1 WHERE id=?", (json.dumps(d), r["id"]))
                except (Problem, OSError):
                    self.store.write("""UPDATE subtitle_tasks SET state='stale',due=NULL,revision=revision+1,
                                      message='字幕已修改、目录不可用或目标冲突，保留文件，请核对' WHERE id=?""", (r["id"],))
            self.store.write("""UPDATE subtitle_tasks SET state='stale',due=NULL,revision=revision+1,message='已换源'
                 WHERE state!='stale' AND EXISTS(SELECT 1 FROM jobs j WHERE j.id=CAST(subtitle_tasks.job AS INTEGER)
                 AND CAST(j.id AS TEXT)=subtitle_tasks.job AND j.hash!=subtitle_tasks.hash)""")

    def run_forever(self):
        next_poll = 0
        while True:
            self.wake.clear()
            try:
                if time.monotonic() >= next_poll:
                    next_poll = time.monotonic()+60
                    cfg = config.load(self.store)
                    self.store.write("DELETE FROM subtitle_choices WHERE expires<?", (time.time(),))
                    self.store.write("DELETE FROM subtitle_search_cache WHERE expires<?", (time.time(),))
                    self.reconcile()
                    if cfg["enabled"] and config.ready() and self.store.config():
                        self.enqueue(cfg)
                    self.last_error = ""
                if self.work():
                    continue
            except Exception as exc:
                self.last_error = f"字幕检查暂不可用（{type(exc).__name__}）"
            self.wake.wait(15)
