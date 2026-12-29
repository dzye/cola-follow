import json
import os
import re
import shutil
import threading
import time
from collections import deque
from pathlib import Path

from .. import cleanup_guard, pack_cleanup
from ..clients import Problem
from . import auth, sync, work
from .engine import media


def number(value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise Problem(f"请输入 {low} 到 {high} 之间的整数")
    return value


class Scraper:
    def __init__(self, store, media_lock):
        self.store = store
        self.folder = store.root.resolve() / "scraper"
        self.file = self.folder / "settings.json"
        self.media_lock = media_lock
        self.lock = threading.RLock()
        self.stop = threading.Event()
        self.lines = deque(maxlen=200)
        self.status = "尚未运行"
        self.busy = False
        self.last = 0
        self.host = os.getenv("COLA_SCRAPER_HOST_ROOT") or os.getenv("COLA_QB_ROOT", "")
        self.endpoint = os.getenv("XIEYIN_FNOS_API", "").rstrip("/")
        self.config = dict(scan="番剧", interval=30, settle=10, translate=True, images=True,
                           sync=True, enabled=False, token="", account="", blocked=False, endpoint="", host=self.host)
        self.invalid = False
        try:
            saved = json.loads(self.file.read_text())
            if saved.get("endpoint") != self.endpoint or saved.get("host") != self.host:
                saved.update(token="", account="", blocked=False, endpoint="", enabled=False, host=self.host)
            self.config.update(saved)
        except FileNotFoundError:
            pass
        except (OSError, ValueError, AttributeError):
            self.invalid = True

    def _save(self, *, reset_timer=True, **changes):
        self.folder.mkdir(mode=0o700, exist_ok=True)
        cfg = {**self.config, **changes}
        tmp = self.file.with_suffix(".tmp")
        with tmp.open("w") as out:
            os.fchmod(out.fileno(), 0o600)
            json.dump(cfg, out, ensure_ascii=False)
        tmp.replace(self.file)
        self.config = cfg
        if reset_timer:
            self.last = 0

    def _authorized(self):
        return bool(self.config["token"] or self.config["account"]) and not self.config["blocked"]

    def _stored(self):
        return auth.unseal(self.folder, self.config["account"], self.endpoint, self.host)

    def _client(self):
        if not self.config["account"]:
            return media.Client(self.config["token"])
        try:
            current = self._stored()
            renewed = auth.ensure(current)
            client = media.Client(renewed["token"])
            if renewed is not current:
                with self.lock:
                    self._save(account=auth.seal(self.folder, renewed), reset_timer=False)
                self._emit("飞牛影视已自动重新登录")
            return client
        except auth.SignInRequired:
            with self.lock:
                self._save(enabled=False, blocked=True)
            raise

    def _authorize(self, data):
        if not self.host.startswith("/") or not self.endpoint or media.BASE.rstrip("/") != self.endpoint:
            raise Problem("请在容器中设置媒体宿主路径和影视服务地址")
        if data.get("remember") is not True:
            raise Problem("请确认加密保存影视登录信息以便自动重登")
        session = auth.login(self.endpoint, self.host, data.get("username"), data.get("password"))
        sync.library(media.Client(session["token"]), Path(self.host) / self.config["scan"])
        self._save(account=auth.seal(self.folder, session), token="", blocked=False, endpoint=self.endpoint)
        self.status = "影视登录成功，已核对媒体库路径"

    def _forget(self):
        session = None
        if self.config["account"]:
            try:
                session = self._stored()
            except Problem:
                pass
        self._save(token="", account="", blocked=False, enabled=False)
        self.status = "已清除本机授权。请在飞牛影视中核对设备会话。"
        if session:
            try:
                auth.logout(session)
            except Problem:
                pass

    def _state(self):
        settings = {k: self.config[k] for k in ("enabled", "scan", "interval", "settle", "translate", "images", "sync")}
        return dict(settings=settings, host=self.host, endpoint=self.endpoint,
                    authorized=self._authorized(), automatic=bool(self.config["account"]),
                    blocked=self.config["blocked"], busy=self.busy, last=self.last,
                    status=self.status, lines=list(self.lines), write_error=("请核对媒体只读和可写挂载。当前只能预览和体检。" if pack_cleanup.write_hint() else ""),
                    tools=all(shutil.which(tool) for tool in ("curl", "ffprobe")))

    def _emit(self, line):
        with self.lock:
            self.lines.append(line[:400])

    def _run(self, options):
        result = "预览完成" if options["preview"] else "任务完成"
        try:
            self.folder.mkdir(mode=0o700, exist_ok=True)
            needs_login = options["kind"] == "match" or (not options["preview"] and options["sync"])
            client = self._client() if needs_login else None
            work.execute(options, self.folder, self.media_lock, self._emit, self.stop, client,
                         store=self.store)
        except Problem as error:
            result = str(error)
        except Exception as error:
            result = "执行失败，请检查媒体挂载和运行环境"
            self._emit(type(error).__name__)
        finally:
            with self.lock:
                self.status = "已停止" if self.stop.is_set() else result
                self.busy = False

    def _start(self, data, auto=False):
        if self.busy:
            raise Problem("已有刮削任务正在运行")
        kind = data.get("kind")
        if kind not in work.KINDS:
            raise Problem("请选择刮削任务")
        cfg = self.config
        preview = kind in ("check", "match", "trial") or data.get("write") is not True
        if not preview and data.get("confirm") != "WRITE":
            raise Problem("需要确认写入")
        if (kind == "match" or (not preview and (kind == "sync" or cfg["sync"]))) and not self._authorized():
            raise Problem("请先登录飞牛影视")
        if not preview and kind != "sync":
            pack_cleanup._mounts()
        folder = data.get("folder", "")
        work.directory(cleanup_guard._roots()[1], folder)
        tmdb_id = data.get("tmdb_id", "")
        if tmdb_id and (kind != "tmdb" or not re.fullmatch(r"[0-9]{1,12}", str(tmdb_id))
                        or data.get("recursive") is True):
            raise Problem("指定 TMDB ID 时请只选一个电影目录")
        if not preview and not folder and kind != "check":
            raise Problem("请指定一个子目录，不能对整个根目录写入")
        if kind == "trial" and (not folder or data.get("recursive") is True):
            raise Problem("试刮请指定一个单视频目录")
        if kind == "sync" and preview:
            raise Problem("同步任务请直接确认同步")
        options = dict(kind=kind, preview=preview, auto=auto, folder=folder, host=self.host,
                       recursive=data.get("recursive") is True, tmdb_id=str(tmdb_id),
                       translate=cfg["translate"], settle=cfg["settle"], images=cfg["images"],
                       sync=kind == "sync" or cfg["sync"])
        self.lines.clear()
        self.stop.clear()
        self.busy = True
        self.status = ("定时扫描" if auto else "执行中") + " · " + (folder or "媒体根目录")
        threading.Thread(target=self._run, args=(options,), daemon=True, name="cola-scrape-job").start()

    def action(self, action, data):
        try:
            with self.lock:
                if self.invalid:
                    raise Problem("刮削配置无法读取，已暂停，请核对 settings.json")
                if action == "state":
                    return self._state()
                if action == "stop":
                    self.stop.set()
                    return self._state()
                if action == "browse":
                    root = cleanup_guard._roots()[1]
                    folder = work.directory(root, data.get("folder", ""))
                    return {"folders": sorted(p.name for p in folder.iterdir()
                                              if work.visible(p.name) and not p.is_symlink() and p.is_dir())}
                if self.busy:
                    raise Problem("请等待当前任务结束")
                if action == "start":
                    self._start(data)
                elif action == "authorize":
                    self._authorize(data)
                elif action == "forget":
                    self._forget()
                elif action == "save":
                    scan = data.get("scan")
                    if not scan:
                        raise Problem("定时扫描必须选择子目录")
                    work.directory(cleanup_guard._roots()[1], scan)
                    fields = ("enabled", "translate", "images", "sync")
                    if not all(type(data.get(k)) is bool for k in fields):
                        raise Problem("设置项不完整")
                    if data["enabled"]:
                        pack_cleanup._mounts()
                        if not self._authorized() and (data["sync"] or self.endpoint):
                            raise Problem("请先登录飞牛影视，再接管定时任务")
                        if not self.config["enabled"] and data.get("takeover") is not True:
                            raise Problem("请先确认原定时任务已停止")
                    self._save(scan=scan, interval=number(data.get("interval"), 1, 10080),
                               settle=number(data.get("settle"), 1, 1440), **{k: data[k] for k in fields})
                else:
                    raise Problem("未知刮削操作")
                return self._state()
        except OSError:
            raise Problem("媒体目录不存在、含符号链接或无访问权限") from None

    def tick(self):
        with self.lock:
            cfg = self.config
            if self.invalid or self.busy or not cfg["enabled"] or time.time() - self.last < cfg["interval"] * 60:
                return
            self.last = time.time()
            self._start({"kind": "jav", "folder": cfg["scan"], "write": True, "confirm": "WRITE",
                         "recursive": True}, auto=True)

    def run_forever(self):
        while True:
            try:
                self.tick()
            except Exception as exc:
                with self.lock:
                    self.status = str(exc) if isinstance(exc, Problem) else "定时任务已跳过，请检查挂载和权限"
            time.sleep(5)
