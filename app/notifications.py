"""Independent WXPush delivery. Neither the observer nor the sender controls qB."""
from collections import defaultdict
from http.client import HTTPException
import json
import re
import threading
import time
from urllib import error, parse, request

from .clients import NoRedirect, Problem
from .episodes import format_episodes
from .progress import DownloadProgress
from .replacement import downloader
from .tracker import query_downloads, switch_history

EVENTS = ("sent", "complete", "stalled", "replacement_failed", "site_error", "qb_error")
DEFAULT = dict(enabled=False, url="", token="", events=list(EVENTS[1:]), hide_title=False)
DELAYS = (60, 300, 900)
POLL_SECONDS = 60


def endpoint(value):
    # WXPush accepts an authorization header. No credentials, query or custom
    # redirect target belong in the saved address or in a user-visible error.
    if isinstance(value, str) and len(value) <= 512 and value.isascii() and re.fullmatch(
            r"https?://(?:[a-zA-Z0-9._-]+|\[[0-9a-fA-F:]+\])(?::[0-9]{1,5})?(?:/wxsend)?/?", value):
        try:
            parts = parse.urlsplit(value)
            if parts.hostname and parts.port != 0:
                return f"{parts.scheme}://{parts.netloc.lower()}"
        except ValueError:
            pass
    raise Problem("请填写 WXPush 服务地址，例如 http://wxpush:3939，不要包含密钥或其他路径")


def send_wxpush(url, token, title, content):
    payload = json.dumps(dict(title=title, content=content), ensure_ascii=False).encode()
    if not isinstance(token, str) or not re.fullmatch(r"[!-~]{1,512}", token):
        raise Problem("请填写有效的 WXPush API Token")
    req = request.Request(endpoint(url) + "/wxsend", data=payload,
                          headers={"Content-Type": "application/json", "Authorization": "Bearer " + token})
    opener = request.build_opener(NoRedirect(), request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=6) as response:
            result = json.loads(response.read(4096))
            if response.status == 200 and isinstance(result, dict) and re.fullmatch(
                    r"Successfully sent messages to [1-9][0-9]* user\(s\)\. First response: ok", str(result.get("msg"))):
                return
    except error.HTTPError as exc:
        with exc:
            if exc.code in (401, 403):
                raise Problem("WXPush 拒绝访问，请检查 API Token") from None
            if exc.code == 500:
                try:
                    detail = exc.read(2048)
                except (OSError, HTTPException):
                    detail = b""
                if b"Failed to get access token" in detail:
                    raise Problem("WXPush 无法获取微信访问令牌，请核对测试号配置") from None
                if b"Failed to send messages" in detail:
                    raise Problem("微信未受理，请核对关注状态、OpenID 和模板 ID") from None
            transient = exc.code in (408, 429) or exc.code >= 500
            raise Problem(f"WXPush 请求失败（HTTP {exc.code}）", "retry" if transient else "") from None
    except (OSError, HTTPException):
        raise Problem("无法连接 WXPush，请检查地址和容器网络", "retry") from None
    except (ValueError, RecursionError):
        pass
    raise Problem("未收到 WXPush 的有效成功回执，请检查服务地址和版本")


def settings(db):
    row = db.execute("SELECT value FROM settings WHERE key='wxpush'").fetchone()
    return json.loads(row[0]) if row else DEFAULT.copy()


def enqueue(db, topic, title, content):
    now = time.time()
    db.execute("""INSERT INTO notification_outbox(time,topic,title,content,status,due)
                  VALUES(?,?,?,?,'待发送',?)""", (now, topic, title, content, now))


def cancel(db, topic):
    db.execute("DELETE FROM notification_outbox WHERE topic=? AND due IS NOT NULL", (topic,))


def safe_title(job, cfg, fallback):
    title = str(job["title"])
    if cfg["hide_title"] or re.search(r"[:/@?=&\\\x00-\x1f]|cookie|token|passkey|secret|[a-z0-9_-]{28,}", title, re.I):
        return fallback
    return title[:50]


def show(job, cfg, numbers):
    return f"{safe_title(job, cfg, '订阅剧集')} 第{job['season']}季 第{format_episodes(numbers)}集"


def switch_limit(db, jobs, count, limit):
    """Queue one private, per-torrent message in the caller's handoff transaction."""
    cfg = settings(db)
    if not cfg["enabled"] or "replacement_failed" not in cfg["events"]:
        return
    subject = show(jobs[0], cfg, [job["n"] for job in jobs])
    if len(subject) > 100:
        subject = f"{safe_title(jobs[0], cfg, '订阅剧集')} 第{jobs[0]['season']}季 共{len(jobs)}集"
    enqueue(db, f"replacement_failed:limit:{min(j['id'] for j in jobs)}",
            subject + " · 自动换源已达上限",
            f"已跨站换源 {count} 次，上限 {limit} 次。保留当前任务，若仍停滞请检查下载器和站点保种要求。")


def movie_subject(job, cfg):
    title = safe_title(job, cfg, "")
    if not title:
        return "电影"
    year = str(job["year"])
    if re.fullmatch(r"[0-9]{4}", year):
        title += f"（{year}）"
    return "电影 · " + title


def movie_content(job, content):
    # Do not send free-form release names, file names or paths to WeChat.
    parts = []
    if re.fullmatch(r"[0-9]{3,4}[pi]", job["resolution"]):
        parts.append(job["resolution"])
    if job["release_source"] in {"Blu-ray Disc", "Remux", "BDRip", "Encode", "WEB-DL", "WEBRip",
                                 "HDTV", "TVRip", "DVD", "DVDRip"}:
        parts.append(job["release_source"])
    if job["size_bytes"]:
        parts.append(f"{job['size_bytes'] / 1024**3:.2f} GiB")
    return " · ".join([*parts, content])


# A job belongs to a current subscription, is still reserved for that episode,
# and isn't being moved, replaced or cleaned. External matches never qualify.
WATCH = """
    SELECT j.id,j.hash,j.title,j.season,j.label,j.pack_json,j.speed_json,j.updated,c.subscription_id,
           n.job_id,n.hash AS known_hash,n.complete,n.progress,n.since,n.observed,n.stalled
    FROM jobs j JOIN cleanup_files c ON c.job_id=j.id JOIN subscriptions s ON s.id=c.subscription_id
    LEFT JOIN notification_jobs n ON n.job_id=j.id
    WHERE j.state='sent' AND s.removed=0 AND j.replacement_json='' AND c.deleted IS NULL
      AND c.requested IS NULL AND coalesce(json_extract(c.snapshot,'$.detached'),0)=0
      AND NOT EXISTS (SELECT 1 FROM subscription_moves WHERE subscription_id=s.id)
      AND EXISTS (SELECT 1 FROM episodes e WHERE e.media_id=j.media_id AND e.season=j.season
                  AND e.n=CAST(j.label AS INTEGER) AND e.job_id=j.id)
      AND (n.complete IS NOT 1 OR n.hash!=j.hash)
"""


# A movie has no subscription, cleanup claim, or episode. Its completion time
# is recorded even when WXPush is disabled or the user declined this alert.
WATCH_MOVIES = """
    SELECT m.id,m.hash,m.title,m.year,m.notify,m.updated,m.downloader,m.tag,m.resolution,m.release_source,m.size_bytes,
           n.movie_id AS job_id,n.hash AS known_hash,n.complete,n.progress,n.since,n.observed,n.stalled
    FROM manual_downloads m LEFT JOIN notification_movies n ON n.movie_id=m.id
    WHERE m.state='sent' AND m.source_kind NOT IN ('music','private') AND m.completed IS NULL AND m.downloader!='' AND m.tag!=''
"""


class Notifications:
    def __init__(self, store, qb_factory):
        self.store, self.qb_factory = store, qb_factory
        self.wake = threading.Event()
        self.reconcile_movies = None

    def action(self, action, data):
        with self.store.db() as db:
            if action == "save":
                db.execute("BEGIN IMMEDIATE")
            old = settings(db)
            if action == "notifications":
                history = [dict(r) for r in db.execute("""SELECT time,title,status,message
                            FROM notification_outbox ORDER BY id DESC LIMIT 10""")]
                return {**{k: old[k] for k in ("enabled", "url", "events", "hide_title")},
                        "has_token": bool(old["token"]), "history": history}
            enabled, hidden = data.get("enabled", False), data.get("hide_title", False)
            events = data.get("events", [])
            if (type(enabled) is not bool or type(hidden) is not bool or not isinstance(events, list)
                    or any(event not in EVENTS for event in events)):
                raise Problem("通知设置格式有误")
            if enabled and not events and action == "save":
                raise Problem("请至少选择一个通知事件")
            url = endpoint(data.get("url")) if data.get("url") or enabled or action == "test" else ""
            token = data.get("token", "")
            if token == "" and url == old["url"]:
                token = old["token"]
            if url and (not isinstance(token, str) or not re.fullmatch(r"[!-~]{1,512}", token)):
                raise Problem("请填写 WXPush API Token，更换服务地址时需重新填写")
            if action == "save":
                cfg = dict(enabled=enabled, hide_title=hidden, events=list(dict.fromkeys(events)),
                           url=url, token=token if url else "")
                if cfg != old:
                    # Never replay messages to another recipient or under a new privacy policy.
                    db.execute("DELETE FROM notification_outbox WHERE due IS NOT NULL")
                    db.execute("INSERT OR REPLACE INTO settings VALUES('wxpush',?)", (json.dumps(cfg),))
                    if not old["enabled"] or not enabled:
                        db.execute("DELETE FROM notification_jobs")
                        db.execute("DELETE FROM notification_movies")
                        db.execute("DELETE FROM notification_incidents")
                        if enabled:
                            db.execute("""INSERT INTO notification_jobs(job_id,hash)
                                          SELECT id,hash FROM jobs WHERE state='sent' OR prepare_new=1""")
                            db.execute("""INSERT INTO notification_movies(movie_id,hash)
                                          SELECT id,hash FROM manual_downloads WHERE state='sent' AND completed IS NULL""")
                    else:
                        # Newly selected events start from today's state, even after
                        # weeks of running with only connection alerts enabled.
                        added = set(events) - set(old["events"])
                        if added.intersection(("sent", "stalled", "complete")):
                            db.execute("""INSERT OR IGNORE INTO notification_jobs(job_id,hash)
                                          SELECT id,hash FROM jobs WHERE state='sent' OR prepare_new=1""")
                            db.execute("""INSERT OR IGNORE INTO notification_movies(movie_id,hash)
                                          SELECT id,hash FROM manual_downloads WHERE state='sent' AND completed IS NULL""")
                        if "complete" in added:
                            db.execute("UPDATE notification_jobs SET complete=NULL WHERE complete=0")
                            db.execute("UPDATE notification_movies SET complete=NULL WHERE complete=0")
                        if "stalled" in added:
                            db.execute("UPDATE notification_jobs SET stalled=0,progress=NULL,since=NULL")
                            db.execute("UPDATE notification_movies SET stalled=0,progress=NULL,since=NULL")
                        for event in set(old["events"]) - set(events):
                            db.execute("DELETE FROM notification_incidents WHERE topic=? OR topic LIKE ?",
                                       (event, event + ":%"))
                db.commit()
                self.wake.set()
                return {"message": "微信通知设置已保存"}
        # Test exactly the unsaved form. No queue retries for a manual test.
        title = "可乐追剧 · 测试通知"
        try:
            send_wxpush(url, token, title, "这是一条连接测试，收到此消息说明 WXPush 已接通。")
        except Problem as exc:
            self.record_test(title, "失败", str(exc))
            raise
        self.record_test(title, "已受理", "")
        return {"message": "微信接口已受理，请在手机上确认是否收到。"}

    def record_test(self, title, status, message):
        self.store.write("""INSERT INTO notification_outbox(time,topic,title,content,status,message)
                            VALUES(?,'test',?,'',?,?)""", (time.time(), title, status, message))

    def service(self, kind, failed, *, immediate=False):
        name = {"qb_error": "qBittorrent", "site_error": "COLAPT"}[kind]
        reason = "请核对账号或授权信息。" if immediate else "连续三轮连接失败，请检查服务及网络。"
        self.incident(kind, failed, immediate, name + " 连接异常", reason)

    def replacement(self, job, reason, *, immediate=True):
        self.incident("replacement_failed", bool(reason), immediate, "自动换源失败", reason, job)

    def incident(self, event, failed, immediate, title, reason, job=None):
        topic = event if job is None else f"{event}:{job['id']}"
        with self.store.db() as db:
            # Bound lock contention on the scanner. Only the sender makes HTTP calls.
            db.execute("PRAGMA busy_timeout=30")
            db.execute("BEGIN IMMEDIATE")
            cfg = settings(db)
            if not cfg["enabled"] or event not in cfg["events"]:
                return
            row = db.execute("SELECT * FROM notification_incidents WHERE topic=?", (topic,)).fetchone()
            if not failed:
                if row:
                    db.execute("DELETE FROM notification_incidents WHERE topic=?", (topic,))
                    cancel(db, topic)
                return
            if row and row["alerted"]:
                return
            count = row["failures"] + 1 if row else 1
            alert = immediate or count >= 3
            db.execute("INSERT OR REPLACE INTO notification_incidents VALUES(?,?,?)", (topic, count, alert))
            if alert:
                if job is not None:
                    title = show(job, cfg, [int(job["label"])]) + " · " + title
                enqueue(db, topic, title, reason)

    def start(self):
        for target, name in ((self.observe_loop, "cola-notify-poll"), (self.send_loop, "cola-wxpush")):
            threading.Thread(target=target, name=name, daemon=True).start()

    def observe_loop(self):
        while True:
            self.wake.clear()
            if self.reconcile_movies is not None:
                try:
                    self.reconcile_movies()
                except Exception as exc:
                    print(f"电影任务核对暂不可用（{type(exc).__name__}）", flush=True)
            try:
                self.observe()
            except Exception as exc:
                print(f"通知进度检查暂不可用（{type(exc).__name__}）", flush=True)
            self.wake.wait(POLL_SECONDS)

    def send_loop(self):
        while True:
            try:
                if self.deliver_one():
                    continue
            except Exception as exc:
                print(f"通知发送暂不可用（{type(exc).__name__}）", flush=True)
            time.sleep(5)

    def deliver_one(self):
        with self.store.db() as db:
            # Read the queued message and its destination from one snapshot.
            # A concurrent save may discard this queue and change the recipient.
            db.execute("BEGIN")
            row = db.execute("""SELECT * FROM notification_outbox WHERE due<=?
                                ORDER BY due,id LIMIT 1""", (time.time(),)).fetchone()
            cfg = settings(db)
            if not row or not cfg["enabled"]:
                return False
        attempts = row["attempts"]
        due, status, message = None, "已受理", ""
        try:
            send_wxpush(cfg["url"], cfg["token"], row["title"], row["content"])
        except Problem as exc:
            message = str(exc)
            status = "失败"
            if exc.code == "retry" and attempts < len(DELAYS):
                status, due = "等待重试", time.time() + DELAYS[attempts]
        self.store.write("""UPDATE notification_outbox SET due=?,status=?,message=?,attempts=attempts+1
                            WHERE id=? AND time=?""", (due, status, message, row["id"], row["time"]))
        return True

    def observe(self):
        with self.store.db() as db:
            cfg = settings(db)
            db.execute("DELETE FROM notification_outbox WHERE time<? AND due IS NULL",
                       (time.time() - 30 * 86400,))
            events = set(cfg["events"]) if cfg["enabled"] else set()
            jobs = []
            if events.intersection(("sent", "complete", "stalled")):
                jobs = [dict(r) for r in db.execute(WATCH) if r["label"].isdecimal()]
            movies = [dict(r) for r in db.execute(WATCH_MOVIES)]
        if not jobs and not movies:
            return
        connection = self.store.config()
        statuses = {}
        if not connection:
            movies = []
        wants_status = bool(events.intersection(("complete", "stalled")))
        if (movies or wants_status) and connection:
            # Reuse the exact qB file checks used by the dashboard, without
            # relying on its pagination, cached results or an open browser.
            history = [dict(state="sent", hash=j["hash"], cleanup=None,
                            pack=json.loads(j["pack_json"] or "null")) for j in jobs if wants_status]
            try:
                qb = self.qb_factory(connection)
                if movies:
                    owner = downloader(qb)
                    movies = [m for m in movies if m["downloader"] == owner]
                    history.extend(dict(state="sent", hash=m["hash"], cleanup=None, tag=m["tag"], source="manual")
                                   for m in movies)
                progress = DownloadProgress({"history": history, "_sources": []})
                if progress.hashes:
                    statuses = query_downloads(qb, sorted(progress.hashes), progress)
            except Problem:
                # A confirmed submission is still valid when qB is unreachable.
                # Do not infer either completion or a stalled transfer.
                pass
        now = time.time()
        with self.store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            if settings(db) != cfg or self.store.config() != connection:
                return
            # Discard observations made stale by a move, swap, retry or cleanup.
            groups = defaultdict(list)
            if jobs:
                live = {(j["id"], j["hash"], j["updated"]) for j in db.execute(WATCH)}
                for job in jobs:
                    if (job["id"], job["hash"], job["updated"]) in live:
                        self.sample(db, job, statuses, now, groups)
            if movies:
                def identity(movie):
                    return movie["id"], movie["hash"], movie["updated"], movie["downloader"], movie["tag"]

                observed = {identity(m) for m in movies}
                for movie in db.execute(WATCH_MOVIES).fetchall():
                    if identity(movie) in observed:
                        self.sample(db, dict(movie), statuses, now, groups, movie=True)
            labels = {
                "sent": ("已提交下载", "qBittorrent 已确认接收下载任务。"),
                "complete": ("下载完成", "qBittorrent 已确认下载完成。"),
                "stalled": ("下载停滞", "下载任务已连续 30 分钟没有进展，请检查下载记录。"),
            }
            for (event, group), members in groups.items():
                if event not in events:
                    continue
                result, content = labels[event]
                if "season" in members[0]:
                    subject = show(members[0], cfg, [int(job["label"]) for job in members])
                else:
                    subject = movie_subject(members[0], cfg)
                    content = movie_content(members[0], content)
                enqueue(db, f"{event}:{group}", subject + " · " + result, content)

    @staticmethod
    def sample(db, job, statuses, now, groups, *, movie=False):
        jid, value = job["id"], job["hash"]
        group = f"movie:{jid}" if movie else job["subscription_id"]
        transfer = f"{group}:{value}"
        topic = f"stalled:{transfer}"
        new = job["job_id"] is None
        swapped = not new and value != job["known_hash"]
        if new and (movie or not switch_history(job)[0]):
            groups["sent", group].append(job)
        if swapped:
            cancel(db, f"stalled:{group}:{job['known_hash']}")
        previous = 0 if new or swapped else job["complete"]
        complete = previous
        stalled = False if swapped else bool(job["stalled"])
        task = statuses.get((value, job["tag"]) if movie else value, {})
        status = task
        if not movie and job["pack_json"]:
            pack = json.loads(job["pack_json"])
            status = statuses.get((value, pack["index"], pack["name"], pack["size"]), {})
        kind = status.get("kind")
        progress = since = None
        if kind == "complete":
            complete = 1
            if previous == 0 and (not movie or job["notify"]):
                groups["complete", group].append(job)
            stalled = False
            cancel(db, topic)
            if movie:
                db.execute("UPDATE manual_downloads SET completed=? WHERE id=?", (now, jid))
                db.execute("DELETE FROM notification_movies WHERE movie_id=?", (jid,))
                return
            cancel(db, f"replacement_failed:{jid}")
            db.execute("DELETE FROM notification_incidents WHERE topic=?", (f"replacement_failed:{jid}",))
        elif kind in ("downloading", "waiting", "no_seeds", "queued", "stopped"):
            complete = 0
            # A pack can make progress on a different selected episode. Watch
            # the whole transfer for stalls and its individual files for completion.
            if kind in ("downloading", "waiting", "no_seeds") and task.get("speed") == 0:
                progress = task.get("progress")
            if progress is not None and not swapped and progress == job["progress"]:
                if job["observed"] is not None and 0 <= now - job["observed"] <= POLL_SECONDS * 3:
                    since = job["since"]
            else:
                stalled = False
                cancel(db, topic)
            if progress is not None:
                since = now if since is None else since
                if not stalled and now - since >= 1800:
                    stalled = True
                    groups["stalled", transfer].append(job)
        if not new and not swapped and not status:
            return
        sample = (jid, value, complete, progress, since, now, stalled)
        if movie:
            db.execute("""INSERT OR REPLACE INTO notification_movies
                          (movie_id,hash,complete,progress,since,observed,stalled) VALUES(?,?,?,?,?,?,?)""", sample)
        else:
            db.execute("""INSERT OR REPLACE INTO notification_jobs
                          (job_id,hash,complete,progress,since,observed,stalled) VALUES(?,?,?,?,?,?,?)""", sample)
