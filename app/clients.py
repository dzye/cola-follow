import http.cookiejar
import json
import os
import re
import secrets
import socket
import ssl
import threading
import time
from collections import deque
from http.client import HTTPException
from urllib import error, parse, request


SITE = "https://www.colapt.com"
USER_AGENT = "ColaFollow/1.0"
MAX_BYTES = 32 * 1024 * 1024


class Problem(Exception):
    def __init__(self, message, code="", status=400):
        super().__init__(message)
        self.code = code
        self.status = status


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def network_problem(label, exc):
    # Never expose exception text: it can contain a signed torrent URL.
    reason = exc.reason if isinstance(exc, error.URLError) else exc
    if isinstance(reason, ssl.SSLCertVerificationError):
        return Problem(f"{label}证书验证失败，请检查 NAS 时间和证书", "network")
    if isinstance(reason, socket.gaierror) and reason.errno != socket.EAI_AGAIN:
        return Problem(f"无法解析{label}地址，请检查 NAS 的 DNS 设置", "network")
    if isinstance(reason, ValueError):
        return Problem(f"无法连接{label}，请检查服务地址", "network")
    code = "colapt_network" if label.startswith("COLAPT") else "network_transient"
    if isinstance(reason, TimeoutError):
        return Problem(f"连接{label}超时，请检查 NAS 网络", code)
    return Problem(f"无法连接{label}，请检查 NAS 网络", code)


def open_http(opener, req, label, retry_get=False, before_attempt=None):
    # Only GETs opted in by the caller are repeated. In particular, a timed-out
    # qBittorrent POST might have succeeded and must never be submitted twice.
    delays = (0, 0.5, 1.5) if retry_get and req.get_method() == "GET" else (0,)
    timeout = 8 if len(delays) > 1 else 22
    for index, delay in enumerate(delays):
        if delay:
            time.sleep(delay)
        if before_attempt:
            before_attempt()
        try:
            with opener.open(req, timeout=timeout) as response:
                data = response.read(MAX_BYTES + 1)
                if len(data) > MAX_BYTES:
                    raise Problem(f"{label}应答超过大小限制")
                return data
        except error.HTTPError:
            raise
        except (OSError, ValueError, HTTPException) as exc:
            problem = network_problem(label, exc)
            if problem.code not in ("colapt_network", "network_transient") or index == len(delays) - 1:
                raise problem from None


def decode(data, label):
    try:
        return json.loads(data)
    except (ValueError, UnicodeError):
        raise Problem(f"{label}未返回有效 JSON，请核对服务地址") from None


class Budget:
    def __init__(self):
        self.lock = threading.Lock()
        self.hits = {"read": deque(), "download": deque(), "search": deque()}
        self.until = 0

    def take(self, bucket, keyword):
        limits = [(bucket, 55 if bucket == "read" else 105)]
        if keyword:
            limits.append(("search", 25))
        while True:
            with self.lock:
                now = time.monotonic()
                if now < self.until:
                    raise Problem("COLAPT 请求限流，将在冷却后重试", "rate_limited")
                delay = 0
                for name, maximum in limits:
                    hits = self.hits[name]
                    while hits and now - hits[0] >= 60:
                        hits.popleft()
                    if len(hits) >= maximum:
                        delay = max(delay, 60 - (now - hits[0]))
                if delay <= 0:
                    for name, _ in limits:
                        self.hits[name].append(now)
                    return
            time.sleep(delay + 0.02)

    def cool_down(self, seconds):
        with self.lock:
            self.until = max(self.until, time.monotonic() + seconds)


budget = Budget()


class Cola:
    def __init__(self, key):
        self.key = key
        self.opener = request.build_opener(NoRedirect(), request.ProxyHandler({}))

    def call(self, path, params=None, method="GET"):
        bucket = "read" if method == "GET" else "download"
        keyword = bool(params and params.get("q"))
        url = SITE + "/api/v1" + path
        if params:
            url += "?" + parse.urlencode(params)
        req = request.Request(url, method=method, headers={
            "X-API-Key": self.key,
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        })
        try:
            return decode(open_http(self.opener, req, "COLAPT", retry_get=True,
                                    before_attempt=lambda: budget.take(bucket, keyword)), "COLAPT")
        except error.HTTPError as exc:
            status = exc.code
            with exc:
                try:
                    code = json.loads(exc.read(8192))["error"]["code"]
                except (ValueError, KeyError, TypeError):
                    code = ""
                if code == "rate_limited" or status == 429:
                    retry = exc.headers.get("Retry-After", "60")
                    budget.cool_down(int(retry) if retry.isdigit() else 60)
                    raise Problem("COLAPT 请求限流，将在冷却后重试", "rate_limited") from None
            hints = {"authentication_required": "请填写 API Key", "invalid_credentials": "API Key 无效",
                     "api_key_scope_denied": "请检查 API Key 的 read 和 download 权限",
                     "permission_denied": "账号没有此资源的权限", "not_found": "资源已下架或不可见",
                     "gone": "资源已移除", "password_change_required": "请先在站点修改密码"}
            raise Problem(f"COLAPT · {hints.get(code, '请求失败')}（HTTP {status}）", code) from None

    def page(self, params, number, size=50):
        response = self.call("/media", {**params, "page": number, "page_size": size, "version_limit": 1})
        if (not isinstance(response, dict) or not isinstance(response.get("items"), list)
                or type(response.get("total_pages")) is not int or response.get("page") != number):
            raise Problem("COLAPT 媒体列表格式异常，已停止本轮检查")
        return response

    def detail(self, torrent_id):
        return self.call(f"/torrents/{int(torrent_id)}")

    def torrent(self, torrent_id):
        signed = self.call(f"/torrents/{int(torrent_id)}/download-links", method="POST").get("download_url", "")
        url = parse.urlsplit(signed)
        if (url.scheme != "https" or url.netloc.lower() not in {"www.colapt.com", "colapt.com"}
                or not url.path.startswith("/downloads/")):
            raise Problem("站点返回了无法识别的种子下载地址")
        try:
            data = open_http(self.opener, request.Request(signed, headers={"User-Agent": USER_AGENT}),
                             "COLAPT 种子服务", retry_get=True)
        except error.HTTPError as exc:
            with exc:
                raise Problem(f"种子下载失败（HTTP {exc.code}），下次将重新签发链接") from None
        if not data.startswith(b"d"):
            raise Problem("站点没有返回种子文件，请检查账号下载权限")
        return data


def valid_qb_url(url):
    url = url.strip().rstrip("/")
    try:
        parts = parse.urlsplit(url)
        valid = (parts.scheme in ("http", "https") and parts.hostname and not parts.username
                 and not parts.password and not parts.query and not parts.fragment)
        _ = parts.port
    except ValueError:
        valid = False
    if not valid or any(char.isspace() for char in url):
        raise Problem("请填写 qBittorrent WebUI 的完整 HTTP 或 HTTPS 地址")
    return url


def valid_path(path):
    path = path.strip()
    if (not path.startswith("/") or path.startswith("//") or ".." in path.split("/")
            or any(ord(char) < 32 for char in path) or len(path) > 1024):
        raise Problem("请填写下载器可写的绝对目录，例如 /downloads/电视剧")
    return path.rstrip("/") or "/"


def info_hash(value):
    value = str(value or "").lower()
    return value if re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", value) else ""


class QB:
    def __init__(self, config):
        self.base = valid_qb_url(config["qb_url"])
        self.user = config["qb_user"]
        self.password = config["qb_pass"]
        self.opener = request.build_opener(NoRedirect(), request.ProxyHandler({}),
                                           request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self.logged_in = False
        self.version = (0, 0)

    def call(self, path, data=None, content_type=None):
        req = request.Request(self.base + "/api/v2/" + path, data=data, headers={"Referer": self.base + "/"})
        if content_type:
            req.add_header("Content-Type", content_type)
        try:
            return open_http(self.opener, req, "qBittorrent")
        except error.HTTPError as exc:
            with exc:
                raise Problem(f"qBittorrent 返回 HTTP {exc.code}，请检查 WebUI 地址、权限或任务状态", "qb_error") from None

    def login(self):
        if self.logged_in:
            return
        if self.user or self.password:
            data = parse.urlencode({"username": self.user, "password": self.password}).encode()
            result = self.call("auth/login", data, "application/x-www-form-urlencoded").strip()
            if result not in (b"", b"Ok."):
                raise Problem("qBittorrent 登录失败，请核对用户名和密码")
        version = self.call("app/version").decode("ascii", "replace").strip()
        if not re.fullmatch(r"v?\d+\.\d+[\w.\-+]*", version):
            raise Problem("未识别出 qBittorrent WebUI，请检查地址和登录设置")
        self.version = tuple(int(part) for part in re.match(r"v?(\d+)\.(\d+)", version).groups())
        self.logged_in = True

    def find(self, hash_value):
        return next(iter(self.find_many([hash_value]).values()), None)

    def find_many(self, hashes=None):
        self.login()
        suffix = "?" + parse.urlencode({"hashes": "|".join(hashes)}) if hashes else ""
        items = decode(self.call("torrents/info" + suffix), "qBittorrent")
        if not isinstance(items, list):
            raise Problem("qBittorrent 任务列表格式异常")
        result = {}
        wanted = {value.lower() for value in hashes} if hashes else None
        for row in items:
            if not isinstance(row, dict):
                continue
            for key in ("hash", "infohash_v1", "infohash_v2"):
                value = str(row.get(key) or "").lower()
                if value and (wanted is None or value in wanted):
                    result[value] = row
        return result

    def flatten_files(self, hash_value, title, season, label):
        """Move nested torrent entries to its save-path root via qB's API."""
        self.login()
        try:
            files = decode(self.call("torrents/files?" + parse.urlencode({"hash": hash_value})), "qBittorrent")
        except Problem:
            return "qB 未返回种子文件清单，内部目录未整理"
        if not isinstance(files, list):
            return "qB 返回的种子文件清单格式异常，内部目录未整理"

        nested = []
        root_names = set()
        for item in files:
            name = item.get("name") if isinstance(item, dict) else None
            if not isinstance(name, str) or not name:
                continue
            normalized = name.replace("\\", "/")
            parts = [part for part in normalized.split("/") if part not in ("", ".")]
            if len(parts) > 1:
                nested.append((normalized, parts))
            elif parts:
                root_names.add(parts[0])
        if not nested:
            return ""

        episode_numbers = "-".join(re.findall(r"\d+", str(label))) or "X"
        safe_title = re.sub(r"[\\/:*?\"<>|\x00-\x1f\x7f]", "_", str(title or "剧集")).strip(" .") or "剧集"
        tag = f"{safe_title} - S{int(season):02d}E{episode_numbers}"
        warnings = 0
        for old_path, parts in nested:
            safe_parts = [re.sub(r"[\\/:*?\"<>|\x00-\x1f\x7f]", "_", part).strip(" .") or "_"
                          for part in parts]
            original_name = safe_parts[-1]
            extension = os.path.splitext(original_name)[1]
            context = " - ".join(safe_parts[:-1])
            stem = original_name[:-len(extension)] if extension else original_name
            new_name = f"{tag} - {context} - {stem}{extension}"
            new_name = _limit_filename(new_name, 220)
            base, suffix = new_name, 2
            while new_name in root_names:
                new_name = _limit_filename(f"{base.rsplit(extension, 1)[0]} ({suffix}){extension}", 220)
                suffix += 1
            root_names.add(new_name)
            try:
                payload = parse.urlencode({"hash": hash_value, "oldPath": old_path, "newPath": new_name}).encode()
                response = self.call("torrents/renameFile", payload, "application/x-www-form-urlencoded")
                if response.strip().lower().startswith(b"fails"):
                    warnings += 1
            except Problem:
                warnings += 1
        if warnings:
            return f"有 {warnings} 个文件未能展平；请检查 qBittorrent 中此任务的文件路径"
        return ""

    def add(self, torrent, save_path):
        self.login()
        boundary = secrets.token_hex(24)
        body = bytearray()
        fields = [("savepath", save_path), ("autoTMM", "false"),
                  ("paused", "false"), ("stopped", "false")]
        if self.version >= (5, 0):
            fields.append(("contentLayout", "NoSubfolder"))
        for key, value in fields:
            body.extend(f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode())
        body.extend(f'--{boundary}\r\nContent-Disposition: form-data; name="torrents"; filename="episode.torrent"\r\nContent-Type: application/x-bittorrent\r\n\r\n'.encode())
        body.extend(torrent)
        body.extend(f"\r\n--{boundary}--\r\n".encode())
        response = self.call("torrents/add", bytes(body), "multipart/form-data; boundary=" + boundary)
        if response.strip().lower().startswith(b"fails"):
            raise Problem("qBittorrent 未接受该种子，将在下次检查时核对")


def _limit_filename(value, max_bytes):
    extension = os.path.splitext(value)[1]
    stem = value[:-len(extension)] if extension else value
    budget = max(1, max_bytes - len(extension.encode("utf-8")))
    result, size = [], 0
    for char in stem:
        encoded = char.encode("utf-8")
        if size + len(encoded) > budget:
            break
        result.append(char)
        size += len(encoded)
    return "".join(result) + extension
