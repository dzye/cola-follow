import binascii
import hmac
import hashlib
import json
import mimetypes
import os
import secrets
import threading
import time
import base64
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .clients import Cola, Problem, QB, valid_path, valid_qb_url
from .cleanup import policy
from .episodes import linked_season, number
from .folders import folder_settings, list_folders, save_folder_start
from .move import Moves
from .manual_downloads import MovieDownloads
from .movies import MovieCatalog
from .notifications import Notifications
from .posters import load_poster
from .progress import DownloadProgress
from .replacement import downloader
from . import retrack
from .state import Store
from .scraper.service import Scraper
from .subtitles.service import Subtitles
from .source_preview import Preview
from .source_watch import Watches
from .source_flow import SourceFlow
from .refill import Refill
from .tracker import RESOLUTIONS, Tracker, public_media, search_media


STATIC = Path(__file__).parent / "static"
ASSETS = {"/": ("index.html", "text/html; charset=utf-8"),
          "/app.js": ("app.js", "text/javascript; charset=utf-8"),
          "/scraper.js": ("scraper.js", "text/javascript; charset=utf-8"),
          "/scraper.css": ("scraper.css", "text/css; charset=utf-8"),
          "/seeding.js": ("seeding.js", "text/javascript; charset=utf-8"),
          "/seeding.css": ("seeding.css", "text/css; charset=utf-8"),
          "/source-admin.js": ("source-admin.js", "text/javascript; charset=utf-8"),
          "/source-monitor.js": ("source-monitor.js", "text/javascript; charset=utf-8"),
          "/sources.js": ("sources.js", "text/javascript; charset=utf-8"),
          "/sources.css": ("sources.css", "text/css; charset=utf-8"),
          "/subtitles.js": ("subtitles.js", "text/javascript; charset=utf-8"),
          "/subtitles.css": ("subtitles.css", "text/css; charset=utf-8"),
          "/movies.js": ("movies.js", "text/javascript; charset=utf-8"),
          "/movies.css": ("movies.css", "text/css; charset=utf-8"),
          "/web-components.js": ("web-components.js", "text/javascript; charset=utf-8"),
          "/icons/register.js": ("icons/register.js", "text/javascript; charset=utf-8"),
          **{f"/icons/{name}.svg": (f"icons/{name}.svg", "image/svg+xml")
             for name in ("check", "chevron-down", "chevron-right", "xmark")},
          "/style.css": ("style.css", "text/css; charset=utf-8")}
PASSWORD_ITERATIONS = 310_000
SESSION_DEFAULT_IDLE = 12 * 60 * 60
SESSION_DEFAULT_ABSOLUTE = 24 * 60 * 60
SESSION_REMEMBER = 7 * 24 * 60 * 60


def field(data, key, maximum=512):
    val = data.get(key, "")
    if not isinstance(val, str) or len(val) > maximum or any(ord(c) < 32 for c in val):
        raise Problem("输入格式有误，请检查填写内容")
    return val


def dashboard_pages(data):
    default_size = data.get("page_size", 10)
    sizes = (10, 20, 50)
    if type(default_size) is not int or default_size not in sizes:
        raise Problem("每页条数无效")
    pages = {}
    for name in ("subscriptions", "history"):
        options = data.get(name, {})
        if not isinstance(options, dict):
            raise Problem("分页参数无效")
        page = options.get("page", 1)
        size = options.get("page_size", default_size)
        if type(page) is not int or page < 1:
            raise Problem("页码无效")
        if type(size) is not int or size not in sizes:
            raise Problem("每页条数无效")
        pages[name] = (page, size, field(options, "query", 160).strip())
    source = data.get("history", {}).get("source", "all")
    if source not in ("all", "subscription", "manual"):
        raise Problem("下载来源无效")
    pages["history_source"] = source
    return pages


def hash_password(password):
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PASSWORD_ITERATIONS)
    encode = lambda value: base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")
    return f"pbkdf2_sha256${PASSWORD_ITERATIONS}${encode(salt)}${encode(digest)}"


def password_matches(password, stored):
    if stored.startswith("pbkdf2_sha256$"):
        try:
            _, iterations, salt_text, digest_text = stored.split("$", 3)
            iterations = int(iterations)
            if not 100_000 <= iterations <= 1_000_000:
                return False
            decode = lambda value: base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
            expected = decode(digest_text)
            actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), decode(salt_text), iterations)
            return hmac.compare_digest(actual, expected)
        except (ValueError, TypeError, binascii.Error):
            return False
    return hmac.compare_digest(password.encode("utf-8"), stored.encode("utf-8"))


def save_admin_password(store, value):
    target = store.root / "admin-password"
    temporary = store.root / "admin-password.tmp"
    with temporary.open("w", encoding="utf-8") as out:
        out.write(value + "\n")
    os.chmod(temporary, 0o600)
    os.replace(temporary, target)


def admin_password(store):
    specified = os.getenv("ADMIN_PASSWORD")
    if specified:
        return specified
    path = store.root / "admin-password"
    try:
        with path.open("x") as out:
            password = secrets.token_urlsafe(16)
            out.write(password + "\n")
        store.clear_sessions()
        store.clear_all_login_failures()
        print(f"可乐追剧 · 首次管理密码 {password}", flush=True)
        return password
    except FileExistsError:
        password = path.read_text().strip()
        if not password:
            raise RuntimeError("管理密码文件为空，请设置 ADMIN_PASSWORD")
        return password


class Application:
    def __init__(self, store, password, site_factory=Cola, qb_factory=QB):
        self.store, self.password = store, password
        self.password_from_env = bool(os.getenv("ADMIN_PASSWORD"))
        self.tracker = Tracker(store, site_factory, qb_factory)
        self.notifications = self.tracker.alerts = Notifications(store, qb_factory)
        self.sources = Preview(store, site_factory)
        self.watches = Watches(self.sources)
        self.movies = MovieCatalog()
        self.manual = MovieDownloads(store, qb_factory, self.movies)
        self.flow = self.tracker.multisite = SourceFlow(self.sources, self.tracker, self.manual)
        self.flow.watch = self.watches
        self.watches.on_match = self.tracker.rss_match
        self.notifications.reconcile_movies = self.manual.reconcile
        self.cleanup = self.tracker.cleanup
        self.seeding = self.cleanup.seeding
        self.refill = Refill(self.seeding, self.sources)
        self.moves = Moves(self.tracker)
        self.scraper = Scraper(store, self.cleanup.lock)
        self.subtitles = Subtitles(store, qb_factory, self.cleanup.lock)
        self.site_factory, self.qb_factory = site_factory, qb_factory
        self.results = {}
        self.lock = threading.Lock()

    @staticmethod
    def token_hash(token):
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def new_session(self, idle_ttl, absolute_ttl):
        token = secrets.token_urlsafe(32)
        now = time.time()
        self.store.create_session(self.token_hash(token), now, idle_ttl, absolute_ttl)
        return token, absolute_ttl

    def login(self, key, password, remember=False):
        with self.lock:
            now = time.time()
            if self.store.login_failure_count(key, now) >= 12:
                raise Problem("密码尝试过多，请在五分钟后重试", status=429)
            if not password_matches(password, self.password):
                self.store.add_login_failure(key, now)
                raise Problem("管理密码不正确")
            self.store.clear_login_failures(key)
            if not self.password_from_env and not self.password.startswith("pbkdf2_sha256$"):
                encoded = hash_password(self.password)
                save_admin_password(self.store, encoded)
                self.password = encoded
        self.store.clear_expired_sessions(time.time())
        idle_ttl = SESSION_REMEMBER if remember else SESSION_DEFAULT_IDLE
        absolute_ttl = SESSION_REMEMBER if remember else SESSION_DEFAULT_ABSOLUTE
        return self.new_session(idle_ttl, absolute_ttl)

    def authenticated(self, token):
        if not token or len(token) > 128:
            return False
        return self.store.valid_session(self.token_hash(token), time.time())

    def logout(self, token):
        if token:
            self.store.delete_session(self.token_hash(token))

    def change_password(self, current, new):
        if self.password_from_env:
            raise Problem("管理密码由 ADMIN_PASSWORD 环境变量控制，请修改该变量")
        if len(new) < 12:
            raise Problem("新密码至少需要 12 个字符，建议使用容易记住的长句")
        with self.lock:
            if not password_matches(current, self.password):
                raise Problem("当前管理密码不正确")
            encoded = hash_password(new)
            save_admin_password(self.store, encoded)
            self.password = encoded
            self.store.clear_sessions()
            return self.new_session(SESSION_DEFAULT_IDLE, SESSION_DEFAULT_ABSOLUTE)

    def dashboard(self, pages=None):
        config = self.store.config()
        visible = {k: config.get(k, "") for k in ("qb_url", "qb_user", "save_path")}
        visible.update({"interval": config.get("interval", 15), "has_key": bool(config.get("api_key")),
                        "has_pass": bool(config.get("qb_pass"))})
        result = self.store.dashboard(pages, with_sources=True)
        self.cleanup.dashboard(result)
        self.subtitles.dashboard(result["history"])
        current = None
        for job in result["history"]:
            job["source_label"] = self.sources.settings.registry.sites.get(job["source_site"], (job["source_site"],))[0]
            original = job.pop("downloader")
            if job["source"] == "manual":
                if config and current is None:
                    current = downloader(self.qb_factory(config))
                job["other_downloader"] = original != current
        progress = DownloadProgress(result)
        statuses, checked, failed = self.tracker.download_statuses(config, progress)
        progress.apply(result["subscriptions"], statuses, failed or not config)
        for job in result["history"]:
            value = job.pop("hash")
            tag = job.pop("tag")
            key = (value, tag) if job["source"] == "manual" else value
            job["download"] = (statuses.get(key) if job["state"] in ("sent", "existing")
                               and not job.get("other_downloader") else None)
            if job.get("pack") and job["state"] == "sent":
                if (job["cleanup"] or {}).get("detached"):
                    job["download"] = {"kind": "complete", "progress": 1, "filename": job["pack"]["name"]}
                elif job["download"] and job["download"]["kind"] != "missing":
                    pack = job["pack"]
                    job["download"] = statuses.get((value, pack["index"], pack["name"], pack["size"]),
                                                   {"kind": "unknown"})
            job["download_checked"] = checked
            job["download_stale"] = failed and not (job["cleanup"] or {}).get("detached")
            replacement, preparing = job.pop("replacement_json"), job.pop("prepare_new")
            job["reselecting"] = bool(replacement or preparing)
        return {**result, **self.tracker.status(), "configured": bool(config),
                "seeding_notice": self.seeding.notice(),
                **folder_settings(self.store),
                "settings": visible, "directories": self.store.directories(),
                "agent_tokens": self.store.agent_tokens(), "agent_audit": self.store.agent_audit(),
                "mcp_port": int(os.getenv("MCP_PORT", "8788"))}

    def agent_token_action(self, data):
        action = field(data, "action", 16)
        if action == "create":
            name = field(data, "name", 80).strip()
            if not name:
                raise Problem("请填写 Agent 名称")
            token = "cola_mcp_" + secrets.token_urlsafe(32)
            token_id = self.store.create_agent_token(name, self.token_hash(token))
            return {"id": token_id, "token": token, "message": "令牌已创建，只显示这一次"}
        if action == "revoke":
            token_id = data.get("id")
            if type(token_id) is not int or not self.store.revoke_agent_token(token_id):
                raise Problem("找不到这个有效令牌")
            return {"message": "令牌已撤销"}
        raise Problem("未知的令牌操作")

    def subscribe_media(self, media, data):
        season = number(data.get("season"))
        mode = field(data, "mode", 16) if "mode" in data else None
        start = None if data.get("start") is None else number(data.get("start"))
        resolutions = data.get("resolutions")
        if (season is None or (data.get("start") is not None and not start)
                or not isinstance(resolutions, list) or len(resolutions) > len(RESOLUTIONS) - 1
                or any(type(value) is not str or value not in RESOLUTIONS[1:] for value in resolutions)):
            raise Problem("请检查季号、起始集和清晰度选择")
        linked = linked_season(media)
        if linked is not None and linked != season:
            raise Problem("季号与站点作品信息不一致，请重新选择作品")
        resolutions = sorted(set(resolutions), key=RESOLUTIONS[1:].index)
        sub_id = self.store.add_sub(media, season, start, resolutions, valid_path(field(data, "save_path", 1024)),
                                    cleanup=policy(data["cleanup"]) if "cleanup" in data else None,
                                    start_mode=mode)
        self.tracker.wake.set()
        return sub_id

    def directory_action(self, data):
        action = field(data, "action", 16)
        if action == "delete":
            directory_id = data.get("id")
            if type(directory_id) is not int:
                raise Problem("下载目录编号无效")
            self.store.delete_directory(directory_id)
            return {"message": "下载目录已删除；已有订阅路径不受影响"}
        name = field(data, "name", 80).strip()
        path = valid_path(field(data, "path", 1024))
        if not name:
            raise Problem("请填写目录名称")
        if action == "add":
            self.store.add_directory(name, path)
            return {"message": "下载目录已添加"}
        if action == "update":
            directory_id = data.get("id")
            if type(directory_id) is not int:
                raise Problem("下载目录编号无效")
            self.store.update_directory(directory_id, name, path)
            return {"message": "下载目录已更新"}
        raise Problem("未知的下载目录操作")

    def connection(self, data):
        old = self.store.config()
        url = valid_qb_url(field(data, "qb_url", 1024))
        user = field(data, "qb_user").strip()
        password = field(data, "qb_pass", 2048)
        if old.get("qb_url") == url and old.get("qb_user") == user and not password:
            password = old.get("qb_pass", "")
        key = field(data, "api_key", 2048).strip() or old.get("api_key", "")
        if key and (not key.isascii() or any(c.isspace() for c in key)):
            raise Problem("请填写有效的 COLAPT API Key")
        interval = number(data.get("interval"), 1440)
        if not interval or interval < 1:
            raise Problem("检查间隔须为 1 至 1440 分钟")
        config = {"api_key": key, "qb_url": url, "qb_user": user, "qb_pass": password,
                  "interval": interval, "save_path": valid_path(field(data, "save_path", 1024))}
        if key:
            self.site_factory(key).page({"view": "torrents", "category": "tv"}, 1, 1)
        downloader = self.qb_factory(config)
        downloader.login()
        with self.cleanup.lock:
            current = self.store.config()
            switched = any(current.get(k) != config[k] for k in ("qb_url", "qb_user"))
            refill_reset = False
            if switched:
                if self.store.rows("SELECT 1 FROM subscription_moves"):
                    raise Problem("请先完成目录迁移，再切换下载器地址或账号", status=409)
                if self.tracker.scanning:
                    raise Problem("正在检查订阅，请等本次检查结束后再切换下载器地址或账号", status=409)
                policy = self.refill.policy()
                refill_reset = policy["auto_enabled"] or bool(policy["enabled"])
                if refill_reset:
                    self.refill.save(dict(minimum=self.seeding.minimum(),
                                          policy=dict(policy, auto_enabled=False, enabled=[])))
            self.store.save_config(config)
            self.seeding.latest = None
            self.refill.streak.clear()
            self.refill.wake.set()
            if current.get("api_key") != key:
                self.movies.clear()
        self.tracker.wake.set()
        message = "已验证站点读取与下载器连接，设置已保存" if key else "已验证下载器连接，单站模式需配置 COLAPT API Key"
        if refill_reset:
            message += "。下载器地址或账号已变更，自动补种已关闭，请在做种监控重新选择站点"
        if getattr(downloader, "version", (0, 0)) < (5, 0):
            message += "。当前 qBittorrent 版本不支持按任务控制子目录；如需所有集直接放入所选目录，请在 qB 下载设置中关闭“创建子文件夹”（会影响其他任务）"
        return {"message": message}

    def action(self, route, data):
        if route.startswith("/api/scraper/"):
            return self.scraper.action(route.removeprefix("/api/scraper/"), data)
        if route.startswith("/api/subtitles/"):
            return self.subtitles.action(route.removeprefix("/api/subtitles/"), data)
        if route == "/api/seeding":
            return {**self.seeding.refresh(), **self.refill.status()}
        if route == "/api/seeding/abandon":
            return self.refill.abandon(data.get("id"))
        if route == "/api/seeding/save":
            return self.refill.save(data)
        if route == "/api/sources/watch":
            return self.watches.action(data)
        if route.startswith("/api/sources/"):
            op = route.removeprefix("/api/sources/")
            if op in ("inspect", "subscribe", "follow", "download"):
                return getattr(self.flow, op)(data)
            return self.sources.action(op, data)
        if route == "/api/dashboard":
            return self.dashboard(dashboard_pages(data))
        if route == "/api/cleanup":
            return self.cleanup.action(data)
        if route == "/api/retrack":
            return retrack.request(self.tracker, data)
        if route == "/api/agent-token":
            return self.agent_token_action(data)
        if route == "/api/settings":
            return self.connection(data)
        if route in ("/api/notifications", "/api/notifications/save", "/api/notifications/test"):
            return self.notifications.action(route.rsplit("/", 1)[-1], data)
        if route == "/api/directory":
            return self.directory_action(data)
        if route == "/api/folders":
            return list_folders(field(data, "path", 1024))
        if route == "/api/folder-start":
            if "root" not in data or "path" not in data:
                raise Problem("请选择浏览起点")
            return save_folder_start(self.store, field(data, "root", 1024), field(data, "path", 1024))
        cfg = self.store.config()
        if not cfg:
            raise Problem("请先在连接设置中保存 COLAPT 和 qBittorrent 的信息")
        if route == "/api/move":
            return self.moves.action(data)
        if route in ("/api/search", "/api/subscribe") or route.startswith("/api/movies/"):
            if not cfg.get("api_key"):
                raise Problem("单站目录需要 COLAPT API Key，也可直接使用多站搜索")
        if route == "/api/movies/search":
            return self.movies.search(self.site_factory(cfg["api_key"]), data)
        if route == "/api/movies/versions":
            return self.manual.versions(self.site_factory(cfg["api_key"]), cfg, data)
        if route == "/api/movies/download":
            return self.manual.submit(self.site_factory(cfg["api_key"]), cfg, data)
        if route == "/api/search":
            query = field(data, "query", 160).strip()
            page = number(data.get("page", 1))
            if not query or not page:
                raise Problem("请填写剧名")
            found, pages = search_media(self.site_factory(cfg["api_key"]), query, page)
            with self.lock:
                self.results.update((m["media_id"], m) for m in found)
                while len(self.results) > 1000:
                    self.results.pop(next(iter(self.results)))
            return {"items": [public_media(m) for m in found], "pages": pages}
        if route == "/api/subscribe":
            with self.lock:
                media = self.results.get(field(data, "media_id"))
            if not media:
                raise Problem("搜索结果已过期，请重新搜索并选择剧集")
            self.subscribe_media(media, data)
            return {"message": "已添加订阅，正在安排首次检查"}
        if route == "/api/subscription":
            action = data.get("action")
            sub_id = data.get("id")
            if type(sub_id) is not int or not self.store.current(sub_id):
                raise Problem("找不到这个订阅")
            with self.cleanup.lock:
                if self.store.moving(sub_id):
                    raise Problem("请先完成该订阅的目录迁移", status=409)
                if action == "remove" and self.store.rows(
                        "SELECT 1 FROM source_pending WHERE subscription_id=?", (sub_id,)):
                    raise Problem("多站任务仍待下载器确认，请先核对")
                if action in ("pause", "resume"):
                    with self.store.db() as db:
                        db.execute("UPDATE subscriptions SET active=? WHERE id=?", (action == "resume", sub_id))
                        db.execute("UPDATE source_health SET since=NULL,sampled=NULL,streak=0,retry_after=NULL WHERE subscription_id=?", (sub_id,))
                    if action == "resume":
                        self.tracker.wake.set()
                elif action == "remove":
                    self.store.write("UPDATE subscriptions SET removed=1,active=0 WHERE id=?", (sub_id,))
                else:
                    raise Problem("未知的订阅操作")
            return {}
        if route == "/api/check":
            self.tracker.wake.set()
            return {"message": "已安排检查"}
        raise Problem("找不到这个接口", status=404)


class Handler(BaseHTTPRequestHandler):
    server_version = "ColaFollow/1.0"
    sys_version = ""

    def log_message(self, *args):
        pass

    @property
    def app(self):
        return self.server.application

    def token(self):
        jar = cookies.SimpleCookie()
        try:
            jar.load(self.headers.get("Cookie", ""))
        except cookies.CookieError:
            return ""
        return jar["cola_session"].value if "cola_session" in jar else ""

    def respond(self, status, data, mime="application/json; charset=utf-8", cookie=None):
        if not isinstance(data, bytes):
            data = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self' 'sha256-yYIgsiHB3r/LLWR5MWfzB67GFhHFO3SzvuJcHaMqxLE='; img-src 'self' data:; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(data)

    def session_cookie(self, token, max_age):
        secure = "; Secure" if self.headers.get("X-Forwarded-Proto") == "https" else ""
        return f"cola_session={token}; HttpOnly; SameSite=Strict; Path=/; Max-Age={max_age}{secure}"

    def do_GET(self):
        route = urlsplit(self.path).path
        if route in ASSETS:
            filename, mime = ASSETS[route]
            self.respond(200, (STATIC / filename).read_bytes(), mime)
        elif route.startswith("/vendor/webawesome/"):
            asset = (STATIC / route.lstrip("/")).resolve()
            try:
                asset.relative_to(STATIC.resolve())
            except ValueError:
                self.respond(404, {"error": "页面不存在"})
                return
            if asset.is_file():
                mime = mimetypes.guess_type(asset.name)[0] or "application/octet-stream"
                self.respond(200, asset.read_bytes(), mime)
            else:
                self.respond(404, {"error": "页面不存在"})
        elif route == "/healthz":
            self.respond(200, {"ok": True})
        elif route == "/api/session":
            self.respond(200, {"authenticated": self.app.authenticated(self.token())})
        elif route == "/api/movies/poster":
            if not self.app.authenticated(self.token()):
                self.respond(401, {"error": "请登录管理页"})
                return
            mid = parse_qs(urlsplit(self.path).query).get("media_id", [""])[0]
            poster = load_poster(self.app.movies.poster_url(mid))
            if poster:
                self.respond(200, *poster)
            else:
                self.respond(404, {"error": "暂无海报"})
        elif route == "/api/dashboard" and self.app.authenticated(self.token()):
            self.respond(200, self.app.dashboard())
        elif route == "/api/dashboard":
            self.respond(401, {"error": "请登录管理页"})
        else:
            self.respond(404, {"error": "页面不存在"})

    def do_POST(self):
        try:
            route = urlsplit(self.path).path
            if self.headers.get("X-Cola-Request") != "1" or self.headers.get_content_type() != "application/json":
                raise Problem("无效的页面请求", status=403)
            length = int(self.headers.get("Content-Length", 0))
            if not 0 < length <= (524288 if route == "/api/sources/define" else 16384):
                raise Problem("请求大小有误")
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise Problem("请求格式有误")
            if route == "/api/login":
                remember = data.get("remember") is True
                token, max_age = self.app.login(self.client_address[0], field(data, "password", 2048), remember)
                self.respond(200, {"ok": True}, cookie=self.session_cookie(token, max_age))
            elif not self.app.authenticated(self.token()):
                raise Problem("请重新登录管理页", status=401)
            elif route == "/api/logout":
                self.app.logout(self.token())
                self.respond(200, {}, cookie=self.session_cookie("", 0))
            elif route == "/api/password":
                if data.get("new_password") != data.get("confirm_password"):
                    raise Problem("两次输入的新密码不一致")
                token, max_age = self.app.change_password(
                    field(data, "current_password", 128), field(data, "new_password", 128))
                self.respond(200, {"message": "管理密码已更新，其他登录会话已退出"},
                             cookie=self.session_cookie(token, max_age))
            else:
                self.respond(200, self.app.action(route, data))
        except Problem as exc:
            self.respond(exc.status, {"error": str(exc)})
        except (ValueError, UnicodeError):
            self.respond(400, {"error": "输入格式有误"})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            print(f"页面请求出错（{type(exc).__name__}）", flush=True)
            self.respond(500, {"error": "处理请求时出错，请检查容器日志"})


class ColaServer(ThreadingHTTPServer):
    # A cold page load requests dozens of self-hosted component modules in parallel.
    request_queue_size = 128


def serve(app, host, port):
    server = ColaServer((host, port), Handler)
    server.application = app
    threading.Thread(target=app.scraper.run_forever, daemon=True, name="cola-scraper").start()
    threading.Thread(target=app.watches.run_forever, daemon=True, name="source-watches").start()
    threading.Thread(target=app.subtitles.run_forever, daemon=True, name="cola-subtitles").start()
    app.notifications.start()
    threading.Thread(target=app.refill.run_forever, daemon=True, name="cola-seeding").start()
    threading.Thread(target=app.tracker.run_forever, daemon=True, name="cola-poller").start()
    threading.Thread(target=app.cleanup.run_forever, daemon=True, name="cola-cleanup").start()
    print(f"可乐追剧已启动，端口 {port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    os.umask(0o077)
    store = Store(os.getenv("DATA_DIR", "/data"))
    application = Application(store, admin_password(store))
    from .mcp_server import start_mcp
    mcp_port = int(os.getenv("MCP_PORT", "8788"))
    start_mcp(application, os.getenv("MCP_BIND", "0.0.0.0"), mcp_port)
    print(f"Agent MCP 已启动，端口 {mcp_port}；请在管理页创建访问令牌", flush=True)
    serve(application, os.getenv("BIND", "0.0.0.0"), int(os.getenv("PORT", "8787")))
