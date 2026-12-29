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
from pathlib import PurePosixPath
from urllib import error, parse, request

from .episodes import coverage, episode_range


SITE = "https://www.colapt.com"
USER_AGENT = "ColaFollow/1.0"
MAX_BYTES = 32 * 1024 * 1024


class Problem(Exception):
    def __init__(self, message, code="", status=400):
        super().__init__(message)
        self.code = code
        self.status = status


class ConnectionStatus:
    """Summarise a scanner client's requests without keeping any request data."""

    def __init__(self):
        self.failed = None  # This service may not be needed in the current scan.
        self.immediate = False

    def success(self):
        # A successful search must not erase a failed download in the same cycle.
        if self.failed is None:
            self.failed = False

    def failure(self, *, auth=False):
        self.failed = True
        self.immediate |= auth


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
        self.connection = ConnectionStatus()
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
            response = decode(open_http(self.opener, req, "COLAPT", retry_get=True,
                                        before_attempt=lambda: budget.take(bucket, keyword)), "COLAPT")
            self.connection.success()
            return response
        except Problem as exc:
            if exc.code != "rate_limited":
                self.connection.failure()
            raise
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
            if status == 401 or code in ("authentication_required", "invalid_credentials",
                                         "api_key_scope_denied", "password_change_required"):
                self.connection.failure(auth=True)
            elif status == 408 or status >= 500:
                self.connection.failure()
            hints = {"authentication_required": "请填写 API Key", "invalid_credentials": "API Key 无效",
                     "api_key_scope_denied": "请检查 API Key 的 read 和 download 权限",
                     "permission_denied": "账号没有此资源的权限", "not_found": "资源已下架或不可见",
                     "gone": "资源已移除", "password_change_required": "请先在站点修改密码"}
            raise Problem(f"COLAPT · {hints.get(code, '请求失败')}（HTTP {status}）", code) from None

    def page(self, params, number, size=50):
        response = self.call("/media", {**params, "page": number, "page_size": size, "version_limit": 1})
        if (not isinstance(response, dict) or not isinstance(response.get("items"), list)
                or type(response.get("total_pages")) is not int or response.get("page") != number):
            self.connection.failure()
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
        except Problem:
            self.connection.failure()
            raise
        except error.HTTPError as exc:
            with exc:
                if exc.code == 408 or exc.code >= 500:
                    self.connection.failure()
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


def standard_video_name(title, season, episode, extension):
    safe_title = re.sub(r"[\\/:*?\"<>|\x00-\x1f\x7f]", "_", str(title or "剧集")).strip(" .") or "剧集"
    suffix = f" - S{int(season):02d}E{episode:02d}{extension}"
    limit = 220 - len(suffix.encode("utf-8"))
    short_title = safe_title.encode("utf-8")[:limit].decode("utf-8", "ignore")
    return (short_title or "剧集") + suffix


class QB:
    def __init__(self, config):
        self.base = valid_qb_url(config["qb_url"])
        self.connection = ConnectionStatus()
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
            response = open_http(self.opener, req, "qBittorrent")
            self.connection.success()
            return response
        except Problem:
            self.connection.failure()
            raise
        except error.HTTPError as exc:
            with exc:
                if exc.code == 404 and path.startswith("app/getDirectoryContent?"):
                    return b"[]"  # A new save directory is created by setLocation.
                if exc.code in (401, 403):
                    self.connection.failure(auth=True)
                elif exc.code == 408 or exc.code >= 500 or path in ("auth/login", "app/version"):
                    self.connection.failure()
                raise Problem(f"qBittorrent 返回 HTTP {exc.code}，请检查 WebUI 地址、权限或任务状态", "qb_error") from None

    def login(self):
        if self.logged_in:
            return
        if self.user or self.password:
            data = parse.urlencode({"username": self.user, "password": self.password}).encode()
            result = self.call("auth/login", data, "application/x-www-form-urlencoded").strip()
            if result not in (b"", b"Ok."):
                self.connection.failure(auth=result == b"Fails.")
                raise Problem("qBittorrent 登录失败，请核对用户名和密码")
        version = self.call("app/version").decode("ascii", "replace").strip()
        if not re.fullmatch(r"v?\d+\.\d+[\w.\-+]*", version):
            self.connection.failure()
            raise Problem("未识别出 qBittorrent WebUI，请检查地址和登录设置")
        self.version = tuple(int(part) for part in re.match(r"v?(\d+)\.(\d+)", version).groups())
        self.logged_in = True

    def find(self, hash_value):
        return next(iter(self.find_many([hash_value]).values()), None)

    def find_many(self, hashes=None):
        self.login()
        suffix = "?" + parse.urlencode({"hashes": "|".join(hashes)}) if hashes else ""
        try:
            items = decode(self.call("torrents/info" + suffix), "qBittorrent")
        except Problem:
            self.connection.failure()
            raise
        if not isinstance(items, list):
            self.connection.failure()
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

    def all_for_cleanup(self):
        """Ownership checks must also see invalid rows, not just indexed hashes."""
        self.login()
        rows = decode(self.call("torrents/info"), "qBittorrent")
        if not isinstance(rows, list) or not all(isinstance(r, dict) and info_hash(r.get("hash")) for r in rows):
            raise Problem("无法核对全部下载任务，已跳过清理")
        return rows

    def seeding_rows(self):
        """Request trackers in bulk where supported. Older qB ignores includeTrackers."""
        self.login()
        rows = decode(self.call("torrents/info?includeTrackers=true"), "qBittorrent")
        if not isinstance(rows, list) or not all(isinstance(r, dict) and info_hash(r.get("hash")) for r in rows):
            raise Problem("无法核对全部做种任务")
        for row in rows:
            if "trackers" not in row:
                path = "torrents/trackers?" + parse.urlencode({"hash": row["hash"]})
                row["trackers"] = decode(self.call(path), "qBittorrent")
        return rows

    def files(self, hash_value):
        self.login()
        items = decode(self.call("torrents/files?" + parse.urlencode({"hash": hash_value})), "qBittorrent")
        if not isinstance(items, list):
            raise Problem("qBittorrent 文件清单格式异常", "qb_error")
        return items

    def set_file_priority(self, hash_value, indices, priority):
        """Submit one batch of file indices. qB applies changes asynchronously."""
        if not hash_value or info_hash(hash_value) != hash_value:
            raise Problem("文件优先级对应的任务编号无效", "qb_error")
        if (not isinstance(indices, (list, tuple, set, frozenset)) or not indices
                or any(type(i) is not int or not 0 <= i <= 2**31 - 1 for i in indices)
                or len(set(indices)) != len(indices)):
            raise Problem("qBittorrent 文件索引无效", "qb_error")
        if type(priority) is not int or priority not in (0, 1, 6, 7):
            raise Problem("qBittorrent 文件优先级无效", "qb_error")
        data = parse.urlencode({"hash": hash_value, "id": "|".join(map(str, sorted(indices))),
                                "priority": priority}).encode()
        self.login()
        result = self.call("torrents/filePrio", data, "application/x-www-form-urlencoded")
        if result.strip().lower().startswith(b"fails"):
            raise Problem("qBittorrent 未接受文件优先级设置", "qb_error")

    def directory_entries(self, path):
        self.login()
        if self.version < (5, 0):
            return None
        entries = decode(self.call("app/getDirectoryContent?" + parse.urlencode({"dirPath": path})), "qBittorrent")
        if not isinstance(entries, list) or not all(isinstance(s, str) for s in entries):
            raise Problem("无法核对 qBittorrent 目标目录")
        return [PurePosixPath(s).name for s in entries]

    def set_location(self, hash_value, path):
        if not hash_value or info_hash(hash_value) != hash_value:
            raise Problem("拒绝迁移无效的任务编号")
        data = parse.urlencode({"hashes": hash_value, "location": valid_path(path)}).encode()
        self.login()
        result = self.call("torrents/setLocation", data, "application/x-www-form-urlencoded")
        if result.strip().lower().startswith(b"fails"):
            raise Problem("qBittorrent 未接受迁移，请检查目标目录和写入权限")

    def download_limit(self):
        """Return the effective global download limit in bytes/s, or fail closed."""
        self.login()
        value = self.call("transfer/downloadLimit").strip()
        if not re.fullmatch(rb"\d+", value):
            raise Problem("qBittorrent 未返回可确认的下载限速", "qb_error")
        return int(value)

    def stop(self, hash_value):
        self.login()
        endpoint = "torrents/stop" if self.version >= (5, 0) else "torrents/pause"
        self.call(endpoint, parse.urlencode({"hashes": hash_value}).encode(), "application/x-www-form-urlencoded")

    def start(self, hash_value):
        self.login()
        endpoint = "torrents/start" if self.version >= (5, 0) else "torrents/resume"
        self.call(endpoint, parse.urlencode({"hashes": hash_value}).encode(), "application/x-www-form-urlencoded")

    def remove_without_files(self, hash_value):
        self.login()
        self.call("torrents/delete", parse.urlencode({"hashes": hash_value, "deleteFiles": "false"}).encode(),
                  "application/x-www-form-urlencoded")

    def export_torrent(self, hash_value):
        self.login()
        return self.call("torrents/export?" + parse.urlencode({"hash": hash_value}))

    def mark_for_cleanup(self, hash_value, tag):
        if not hash_value or info_hash(hash_value) != hash_value or not re.fullmatch(r"cola-[a-f0-9]{32}", tag):
            raise Problem("历史任务标识无效")
        self.login()
        self.call("torrents/addTags", parse.urlencode({"hashes": hash_value, "tags": tag}).encode(),
                  "application/x-www-form-urlencoded")

    def remove_with_files(self, hash_value):
        # Absolutely no lists, partial hashes or qB's special "all" value.
        if not hash_value or info_hash(hash_value) != hash_value:
            raise Problem("拒绝清理无效的任务编号")
        self.login()
        result = self.call("torrents/delete", parse.urlencode({"hashes": hash_value, "deleteFiles": "true"}).encode(),
                           "application/x-www-form-urlencoded")
        if result.strip().lower().startswith(b"fails"):
            raise Problem("下载器未接受清理请求")

    def rename_file(self, hash_value, old_path, new_path):
        payload = parse.urlencode({"hash": hash_value, "oldPath": old_path, "newPath": new_path}).encode()
        result = self.call("torrents/renameFile", payload, "application/x-www-form-urlencoded")
        if result.strip().lower().startswith(b"fails"):
            raise Problem("qBittorrent 未接受文件重命名", "qb_error")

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

    def standardize_video(self, hash_value, title, season, label, *, verify=None):
        """Rename videos only when every file maps unambiguously to one episode."""
        episodes = episode_range(label)
        if not episodes:
            return "季集范围不明确，未自动重命名"
        try:
            files = self.files(hash_value)
        except Problem:
            return "qB 未返回文件清单，视频文件名未统一"
        video_exts = {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".ts", ".m2ts", ".webm"}
        videos = [entry.get("name") for entry in files if isinstance(entry, dict)
                  and isinstance(entry.get("name"), str)
                  and os.path.splitext(entry["name"])[1].lower() in video_exts]
        if len(videos) != len(episodes):
            return "视频文件与集数无法一一对应，未自动重命名"
        # External subtitle/sidecar names can depend on the old video name.
        if any(isinstance(entry, dict) and str(entry.get("name", "")).lower().endswith(
                (".srt", ".ass", ".ssa", ".sub", ".vtt")) for entry in files):
            return "种子含外置字幕，未自动修改视频文件名"
        renames, mapped = [], set()
        for name in videos:
            old = name.replace("\\", "/")
            path = PurePosixPath(old)
            if path.is_absolute() or ".." in path.parts:
                return "视频文件路径异常，未自动重命名"
            found = episodes if len(episodes) == 1 else coverage({"release_name": path.name}, {}, int(season))
            if len(found) != 1 or not found.issubset(episodes) or found & mapped:
                return "视频文件与集数无法一一对应，未自动重命名"
            episode = next(iter(found))
            mapped.add(episode)
            new = standard_video_name(title, season, episode, os.path.splitext(path.name)[1])
            renames.append((old, new))
        if mapped != episodes:
            return "视频文件与集数无法一一对应，未自动重命名"
        names = {str(entry.get("name", "")).replace("\\", "/") for entry in files if isinstance(entry, dict)}
        if any(new in names and new != old for old, new in renames):
            return "目标文件名已在种子中使用，未自动重命名"
        try:
            current_torrent = self.find(hash_value)
            if not current_torrent:
                return "找不到下载任务，视频文件名未统一"
            from .move_guard import check_rename_conflicts
            try:
                check_rename_conflicts(self, current_torrent, set(path for pair in renames for path in pair))
            except Problem:
                return "无法排除与其他下载任务共用文件或目标文件名冲突，未自动重命名"
            for old, new in renames:
                if old == new:
                    continue
                if verify:
                    verify(self.find(hash_value))
                self.rename_file(hash_value, old, new)
                # qB moves files asynchronously. Only report success after it reflects the new path.
                for _ in range(3):
                    current = {str(entry.get("name", "")).replace("\\", "/") for entry in self.files(hash_value)
                               if isinstance(entry, dict)}
                    if new in current and old not in current:
                        break
                    time.sleep(0.2)
                else:
                    return "视频文件重命名未确认，请检查 qBittorrent"
            return ""
        except Problem:
            pass
        return "视频文件重命名未确认，请检查 qBittorrent"

    def free_space_at(self, path):
        self.login()
        raw = self.call("app/getFreeSpaceAtPath?" + parse.urlencode({"path": valid_path(path)})).strip()
        if not re.fullmatch(rb"[0-9]{1,20}", raw):
            raise Problem("无法确认补种目录剩余空间")
        return int(raw)

    def add(self, torrent, save_path, stopped=False, tag=None, *, keep_seeding=False):
        self.login()
        boundary = secrets.token_hex(24)
        body = bytearray()
        fields = [("savepath", save_path), ("autoTMM", "false"),
                  ("paused", "true" if stopped else "false"), ("stopped", "true" if stopped else "false")]
        if keep_seeding:
            fields.extend([("ratioLimit", "-1"), ("seedingTimeLimit", "-1"), ("inactiveSeedingTimeLimit", "-1")])
        if self.version >= (5, 0):
            fields.append(("contentLayout", "NoSubfolder"))
        if tag:
            if not re.fullmatch(r"(?:cola|colafollow)-[a-f0-9]{32}", tag):
                raise Problem("任务归属标记无效")
            fields.append(("tags", tag))
        for key, value in fields:
            body.extend(f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode())
        body.extend(f'--{boundary}\r\nContent-Disposition: form-data; name="torrents"; filename="episode.torrent"\r\nContent-Type: application/x-bittorrent\r\n\r\n'.encode())
        body.extend(torrent)
        body.extend(f"\r\n--{boundary}--\r\n".encode())
        response = self.call("torrents/add", bytes(body), "multipart/form-data; boundary=" + boundary)
        if response.strip().lower().startswith(b"fails"):
            raise Problem("qBittorrent 未接受该种子，将在下次检查时核对")

    def add_stopped(self, torrent, save_path):
        self.add(torrent, save_path, stopped=True)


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
