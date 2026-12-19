import json
import math
import re
import secrets
import threading
import time
from pathlib import PurePosixPath

from .clients import Cola, Problem, QB, info_hash
from .cleanup import Cleanup
from .episodes import coverage, format_episodes, linked_season, number, published_time
from .metainfo import verify_torrent


RESOLUTIONS = ("", "2160p", "1080p", "1080i", "720p", "576p", "576i", "480p", "480i")
UNKNOWN_RESOLUTION = "__unlabeled__"
SLOW_WINDOW = 30 * 60
SLOW_MAX_GAP = 2 * 60 * 60
SLOW_BYTES_PER_SECOND = 32 * 1024
SLOW_MAX_PROGRESS = 0.5
SLOW_COOLDOWN = 6 * 60 * 60
SLOW_MAX_SWITCHES = 2


def resolution_key(release):
    value = release.get("resolution")
    return value if isinstance(value, str) and value in RESOLUTIONS[1:] else UNKNOWN_RESOLUTION


def resolution_rank(release):
    value = resolution_key(release)
    return RESOLUTIONS[1:].index(value) if value in RESOLUTIONS[1:] else len(RESOLUTIONS)


def resolution_label(value):
    if value == UNKNOWN_RESOLUTION:
        return "未标注清晰度"
    return "4K（2160p）" if value == "2160p" else value


def release_group(release):
    value = release.get("release_group")
    if isinstance(value, str) and value.strip():
        return value.strip()
    # Older history did not store the structured group, but release names often end in -GROUP.
    match = re.search(r"-([a-z][a-z0-9]{1,31})(?:\.(?:mkv|mp4|avi))?$",
                      str(release.get("release_name") or ""), re.I)
    return match.group(1) if match else ""


def seed_count(release):
    value = release.get("seeders")
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and value.isdecimal():
        return int(value)
    return None


def speed_history(job):
    try:
        data = json.loads(job.get("speed_json") or "{}")
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def wait_for_qb(qb, hash_value, ready):
    """Allow qB's asynchronous task changes to appear before the next phase."""
    current = None
    for attempt in range(8):
        current = qb.find(hash_value)
        if ready(current):
            return current
        if attempt < 7:
            time.sleep(0.25)
    return current


def download_status(item):
    if item is None:
        return {"kind": "missing", "progress": None, "seeds": None}
    progress = item.get("progress")
    if type(progress) not in (int, float) or not math.isfinite(progress) or not 0 <= progress <= 1:
        progress = None
    seeds = item.get("num_complete")
    seeds = seeds if type(seeds) is int and seeds >= 0 else None
    state = item.get("state", "")
    if state in ("error", "missingFiles"):
        kind = "error"
    elif progress is not None and progress >= 1:
        kind = "complete"
    elif state in ("stoppedDL", "pausedDL"):
        kind = "stopped"
    elif state == "queuedDL":
        kind = "queued"
    elif state in ("checkingDL", "checkingResumeData", "checkingUP"):
        kind = "checking"
    elif state == "stalledDL":
        kind = "no_seeds" if seeds == 0 else "waiting"
    elif state in ("downloading", "forcedDL", "metaDL", "allocating", "moving"):
        kind = "downloading"
    else:
        kind = "unknown"
    content_path = item.get("content_path")
    filename = PurePosixPath(content_path).name if isinstance(content_path, str) else ""
    if PurePosixPath(filename).suffix.lower() not in {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".ts", ".m2ts", ".webm"}:
        filename = ""
    speed = item.get("dlspeed")
    speed = speed if type(speed) is int and speed >= 0 else None
    return {"kind": kind, "progress": progress, "seeds": seeds, "filename": filename, "speed": speed}


def related_work(anchor, other):
    """Match duplicate catalog entries only with corroborating people and exact title."""
    def title(value):
        return re.sub(r"[\W_]+", "", str(value or ""), flags=re.UNICODE).casefold()
    def names(people):
        result = set()
        for person in people or []:
            if not isinstance(person, dict):
                continue
            name = str(person.get("name_zh") or person.get("name") or "")
            chinese = re.search(r"[\u3400-\u9fff]{2,8}", name)
            normalized = title(chinese.group(0) if chinese else name)
            if normalized:
                result.add(normalized)
        return result
    def director_ids(people):
        return {p.get("id") for p in people or [] if isinstance(p, dict) and p.get("id")}
    if not title(anchor.get("title")) or title(anchor.get("title")) != title(other.get("title")):
        return False
    if anchor.get("category") != other.get("category"):
        return False
    directors_match = bool(director_ids(anchor.get("directors")) & director_ids(other.get("directors")))
    directors_match |= bool(names(anchor.get("directors")) & names(other.get("directors")))
    return directors_match and len(names(anchor.get("actors")) & names(other.get("actors"))) >= 2


def search_media(site, query, page):
    data = site.page({"view": "media", "q": query, "category": "tv,anime"}, page, size=25)
    media = []
    for item in data["items"]:
        row = item.get("media") or {}
        installment = row.get("series") or {}
        if (row.get("category") not in ("tv", "anime") or not row.get("media_id")
                or not row.get("title") or installment.get("installment_type") == "movie"):
            continue
        media.append({k: row.get(k) for k in ("media_id", "title", "original_title", "year",
                     "category", "episode_count", "douban_id", "imdb_id", "series")})
    return media, data["total_pages"]


class Tracker:
    def __init__(self, store, site_factory=Cola, qb_factory=QB):
        self.store = store
        self.cleanup = Cleanup(store, qb_factory)
        self.scanning = set()
        self.site_factory = site_factory
        self.qb_factory = qb_factory
        self.wake = threading.Event()
        self.status_lock = threading.Lock()
        self.running = False
        self.next_check = None
        self.details = {}
        self.prepared_torrents = {}
        self.download_lock = threading.Lock()
        self.download_cache = {}
        self.download_checked = 0
        self.download_attempted = 0
        self.download_refreshing = False
        self.download_failed = False

    def status(self):
        with self.status_lock:
            return {"running": self.running, "next_check": self.next_check}

    def download_statuses(self, config, hashes):
        """Refresh qB's visible status off the dashboard request path."""
        wanted = tuple(sorted(set(filter(None, hashes))))
        if not config or not wanted:
            return {}, 0, False
        with self.download_lock:
            missing = not set(wanted).issubset(self.download_cache)
            if not self.download_refreshing and (time.time() - self.download_attempted > 12
                                                   or (missing and not self.download_failed)):
                self.download_refreshing = True
                self.download_attempted = time.time()
                def refresh():
                    try:
                        rows = self.qb_factory(config).find_many(wanted)
                        updated = {value: download_status(rows.get(value)) for value in wanted}
                        with self.download_lock:
                            self.download_cache = updated
                            self.download_checked = time.time()
                            self.download_failed = False
                    except Exception:
                        with self.download_lock:
                            self.download_failed = True
                    finally:
                        with self.download_lock:
                            self.download_refreshing = False
                threading.Thread(target=refresh, daemon=True, name="cola-qb-status").start()
            return dict(self.download_cache), self.download_checked, self.download_failed

    def run_forever(self):
        while True:
            self.wake.clear()
            with self.status_lock:
                self.running, self.next_check = True, None
            config = {}
            try:
                config = self.store.config()
                if config:
                    self.cycle(config)
            except Exception as exc:
                # No request URLs, credentials or torrent contents belong in logs.
                print(f"检查调度失败（{type(exc).__name__}）", flush=True)
            delay = (config.get("interval", 15) * 60)
            with self.status_lock:
                self.running, self.next_check = False, time.time() + delay if config else None
            self.wake.wait(delay)

    def cycle(self, config):
        site = self.site_factory(config["api_key"])
        qb = self.qb_factory(config)
        subs = self.store.rows("SELECT * FROM subscriptions WHERE active=1 AND removed=0 ORDER BY checked IS NOT NULL,checked,id")
        for sub in subs:
            try:
                self.scan(sub, site, qb)
            except Problem as exc:
                retryable = exc.code in ("colapt_network", "network_transient", "rate_limited")
                message = f"{exc} · 下次检查将自动重试" if retryable else str(exc)
                self.store.note(sub["id"], message, True, retryable=retryable)
                if exc.code == "rate_limited":
                    break
            except Exception as exc:
                self.store.note(sub["id"], f"检查未完成（{type(exc).__name__}），下次将重试", True)

    def detail(self, site, release):
        key = (release["id"], release.get("revision"))
        cached = self.details.get(key)
        if cached and time.monotonic() - cached[0] < 600:
            return cached[1]
        full = site.detail(release["id"])
        if not isinstance(full, dict) or full.get("id") != release["id"]:
            raise Problem("COLAPT 种子详情与列表不一致")
        # Store only metadata used by this scanner. File lists can be large.
        detail = {k: full.get(k) for k in ("id", "media_id", "release_scope", "release_name", "release_group",
                  "info_hash", "resolution", "download_allowed", "status", "publication_stage", "published_at")}
        if len(self.details) >= 1500:
            self.details.pop(next(iter(self.details)))
        self.details[key] = (time.monotonic(), detail)
        return detail

    def listings(self, site, media):
        query = {"view": "torrents", "category": media["category"], "sort": "latest"}
        series = media.get("series") or {}
        if media.get("douban_id"):
            query["douban_id"] = media["douban_id"]
        elif media.get("imdb_id"):
            query["imdb_id"] = media["imdb_id"]
        elif series.get("series_id") or series.get("id"):
            query["series_id"] = series.get("series_id") or series["id"]
        else:
            query["q"] = media["title"]
        seen = set()
        page = 1
        while True:
            result = site.page(query, page)
            for item in result["items"]:
                work = item.get("media") or {}
                if work.get("media_id") != media["media_id"]:
                    continue
                for version in item.get("versions", []):
                    release_id = version.get("id")
                    if type(release_id) is not int or release_id in seen:
                        continue
                    if version.get("media_id") not in (None, media["media_id"]):
                        continue
                    seen.add(release_id)
                    release = version
                    if "release_scope" not in version:
                        try:
                            detail = self.detail(site, version)
                        except Problem as exc:
                            if exc.code in ("not_found", "gone"):
                                continue
                            raise
                        if detail["media_id"] != media["media_id"]:
                            continue
                        release = {**version, **detail}
                    yield work, release
            if page >= result["total_pages"]:
                break
            page += 1

    def related_listings(self, site, media, anchor, season):
        """Find explicitly scoped releases in corroborated duplicate catalog entries."""
        if not anchor:
            return
        query = {"view": "torrents", "category": media["category"], "sort": "latest", "q": media["title"]}
        page, seen = 1, set()
        while True:
            result = site.page(query, page)
            for item in result["items"]:
                work = item.get("media") or {}
                if work.get("media_id") == media["media_id"] or not related_work(anchor, work):
                    continue
                for release in item.get("versions", []):
                    scope = release.get("release_scope") or {}
                    if (type(release.get("id")) is not int or release["id"] in seen
                            or release.get("media_id") != work.get("media_id")
                            or number(str(scope.get("season", "")).removeprefix("S").removeprefix("s")) != season):
                        continue
                    seen.add(release["id"])
                    nums = coverage(release, work, season)
                    if nums:
                        yield nums, release
            if page >= result["total_pages"]:
                break
            page += 1

    def replacement_note(self, job_id, message):
        self.store.write("UPDATE jobs SET selection_note=? WHERE id=?", (message, job_id))

    def observe_slow(self, job, current, qb):
        """Measure completed bytes over time; an instant speed is too noisy to switch on."""
        health = speed_history(job)
        now = time.time()
        state = current.get("state")
        progress = current.get("progress")
        completed = current.get("completed")
        local_limit = current.get("dl_limit")
        eligible = (state in ("downloading", "stalledDL") and type(progress) in (int, float)
                    and math.isfinite(progress) and 0 <= progress < SLOW_MAX_PROGRESS
                    and type(completed) is int and completed >= 0
                    and type(local_limit) is int and local_limit <= 0 and hasattr(qb, "download_limit"))
        if eligible:
            try:
                eligible = qb.download_limit() == 0
            except Problem:
                eligible = False
        sample = health.get("sample")
        if not eligible:
            health.pop("sample", None)
            slow = False
        else:
            valid = (isinstance(sample, dict) and sample.get("hash") == job["hash"]
                     and type(sample.get("start")) in (int, float) and type(sample.get("last")) in (int, float)
                     and type(sample.get("bytes")) is int and sample["bytes"] <= completed
                     and 0 <= now - sample["last"] <= SLOW_MAX_GAP and sample["start"] <= now)
            if not valid:
                sample = {"hash": job["hash"], "start": now, "last": now, "bytes": completed}
            elapsed = now - sample["start"]
            instant = current.get("dlspeed")
            slow = (elapsed >= SLOW_WINDOW and (completed - sample["bytes"]) / elapsed < SLOW_BYTES_PER_SECOND
                    and type(instant) is int and 0 <= instant < 2 * SLOW_BYTES_PER_SECOND)
            if elapsed >= SLOW_WINDOW and not slow:
                sample = {"hash": job["hash"], "start": now, "last": now, "bytes": completed}
            sample["last"] = now
            health["sample"] = sample
        self.store.write("UPDATE jobs SET speed_json=? WHERE id=?", (json.dumps(health), job["id"]))
        job["speed_json"] = json.dumps(health)
        return slow

    def plan_replacement(self, job, candidate, site, qb, reason="no_seeds"):
        """Verify the alternative before stopping the original; persist each later step."""
        target_hash = info_hash(candidate.get("info_hash"))
        if not target_hash or target_hash == job["hash"] or qb.find(target_hash):
            return False
        data = site.torrent(candidate["id"])
        verify_torrent(data, target_hash)
        self.prepared_torrents[(candidate["id"], target_hash)] = (time.monotonic(), data)
        replacement = {"phase": "stopping", "reason": reason, "old_hash": job["hash"], "new_hash": target_hash,
                       "new_id": candidate["id"], "new_name": candidate["release_name"], "backups": []}
        note = "原任务持续低速，正在安全尝试做种更多的版本" if reason == "slow" else "原任务长期没有做种，正在安全更换版本"
        with self.store.db() as db:
            changed = db.execute("""UPDATE jobs SET replacement_json=?,selection_note=? WHERE id=? AND hash=?
                                   AND state='sent' AND replacement_json=''""",
                                 (json.dumps(replacement), note, job["id"], job["hash"]))
            if not changed.rowcount:
                return False
        job["replacement_json"] = json.dumps(replacement)
        return True

    def continue_replacement(self, job, sub, qb):
        """Resume an interrupted replacement without running two torrents for an episode."""
        try:
            replacement = json.loads(job["replacement_json"])
        except (ValueError, TypeError):
            self.replacement_note(job["id"], "更换记录异常，保留原任务，请检查")
            return
        old_hash = replacement.get("old_hash")
        if old_hash != job["hash"] or not info_hash(replacement.get("new_hash")):
            self.replacement_note(job["id"], "更换记录异常，保留原任务，请检查")
            return

        def save(phase, note=None):
            replacement["phase"] = phase
            self.store.write("UPDATE jobs SET replacement_json=?,selection_note=? WHERE id=?",
                             (json.dumps(replacement), note or "正在安全更换版本", job["id"]))

        if not self.active(sub):
            return
        old = qb.find(old_hash)
        phase = replacement.get("phase")
        if phase == "stopping":
            if not old:
                self.replacement_note(job["id"], "原任务已不在下载器中，未自动提交替代版本")
                return
            progress = old.get("progress")
            if type(progress) in (int, float) and progress >= 1:
                if replacement.get("stop_requested") and old.get("state") in ("stoppedUP", "pausedUP"):
                    qb.start(old_hash)
                self.store.write("UPDATE jobs SET replacement_json='',selection_note=? WHERE id=?",
                                 ("原任务已完成，无需更换", job["id"]))
                return
            if old.get("state") in ("stoppedDL", "pausedDL") and not replacement.get("stop_requested"):
                self.store.write("UPDATE jobs SET replacement_json='',selection_note=? WHERE id=?",
                                 ("原任务已停止，未自动更换", job["id"]))
                return
            if old.get("state") not in ("stoppedDL", "pausedDL"):
                if replacement.get("reason") == "slow":
                    instant = old.get("dlspeed")
                    if (old.get("state") not in ("downloading", "stalledDL")
                            or type(progress) not in (int, float) or not 0 <= progress < SLOW_MAX_PROGRESS
                            or type(instant) is not int or not 0 <= instant < 2 * SLOW_BYTES_PER_SECOND):
                        self.store.write("UPDATE jobs SET replacement_json='',selection_note=? WHERE id=?",
                                         ("原任务状态或速度已变化，取消本次更换", job["id"]))
                        return
                    if (type(old.get("dl_limit")) is not int or old["dl_limit"] > 0
                            or not hasattr(qb, "download_limit") or qb.download_limit() != 0):
                        self.store.write("UPDATE jobs SET replacement_json='',selection_note=? WHERE id=?",
                                         ("下载器存在限速或状态未知，未按低速更换", job["id"]))
                        return
                else:
                    if old.get("state") != "stalledDL":
                        self.store.write("UPDATE jobs SET replacement_json='',selection_note=? WHERE id=?",
                                         ("原任务已恢复活动，无需更换", job["id"]))
                        return
                    if old.get("num_complete") != 0 or old.get("num_seeds") != 0 or old.get("dlspeed") != 0:
                        self.store.write("UPDATE jobs SET replacement_json='',selection_note=? WHERE id=?",
                                         ("原任务已有可用连接，已取消更换", job["id"]))
                        return
                if not self.active(sub):
                    return
                replacement["stop_requested"] = True
                save("stopping", "正在停止原任务并确认状态")
                qb.stop(old_hash)
                old = wait_for_qb(qb, old_hash,
                                  lambda row: row and row.get("state") in ("stoppedDL", "pausedDL"))
                if not old or old.get("state") not in ("stoppedDL", "pausedDL"):
                    return
            if type(old.get("progress")) not in (int, float) or old["progress"] >= 1:
                qb.start(old_hash)
                self.store.write("UPDATE jobs SET replacement_json='',selection_note=? WHERE id=?",
                                 ("原任务已完成或进度未知，已停止更换", job["id"]))
                return
            files = qb.files(old_hash)
            paths = [str(entry.get("name") or "").replace("\\", "/") for entry in files if isinstance(entry, dict)]
            if not paths or len(paths) > 50 or any(not p or PurePosixPath(p).is_absolute()
                                                   or ".." in PurePosixPath(p).parts for p in paths):
                self.replacement_note(job["id"], "原任务文件路径无法安全确认，已保留任务")
                return
            # Do not rename shared files belonging to another torrent.
            all_items = qb.find_many()
            others = {str(row.get("hash") or ""): row for row in all_items.values() if isinstance(row, dict)}
            old_paths = {p.casefold() for p in paths}
            for other_hash, row in others.items():
                same_torrent = old_hash in {str(row.get(key) or "").lower() for key in ("hash", "infohash_v1", "infohash_v2")}
                if not other_hash or same_torrent or row.get("save_path") != old.get("save_path"):
                    continue
                if old_paths & {str(entry.get("name") or "").replace("\\", "/").casefold()
                                for entry in qb.files(other_hash) if isinstance(entry, dict)}:
                    self.replacement_note(job["id"], "原文件被其他任务共用，已保留任务，未自动更换")
                    return
            backups = []
            backup_token = secrets.token_hex(6)
            for index, path in enumerate(paths):
                part = PurePosixPath(path)
                backup = f".cola-incomplete-{old_hash[:12]}-{backup_token}-{index}{part.suffix}"
                backup_path = str(part.parent / backup) if str(part.parent) != "." else backup
                if backup_path.casefold() in old_paths:
                    self.replacement_note(job["id"], "保留文件名冲突，未自动更换")
                    return
                backups.append({"old": path, "new": backup_path})
            replacement["backups"] = backups
            save("backing_up", "原任务已停止，正在保留已有文件")
            phase = "backing_up"
        if phase == "backing_up":
            if not old:
                self.replacement_note(job["id"], "原任务已不在下载器中，未自动提交替代版本")
                return
            if old.get("state") not in ("stoppedDL", "pausedDL"):
                self.replacement_note(job["id"], "原任务不再处于停止状态，已暂停更换")
                return
            for mapping in replacement.get("backups", []):
                if not self.active(sub):
                    return
                names = {str(item.get("name") or "").replace("\\", "/") for item in qb.files(old_hash)
                         if isinstance(item, dict)}
                if mapping["new"] in names and mapping["old"] not in names:
                    continue
                if mapping["old"] not in names or mapping["new"] in names:
                    self.replacement_note(job["id"], "原任务文件状态不明确，未自动更换")
                    return
                qb.rename_file(old_hash, mapping["old"], mapping["new"])
                names = {str(item.get("name") or "").replace("\\", "/") for item in qb.files(old_hash)
                         if isinstance(item, dict)}
                if mapping["new"] not in names or mapping["old"] in names:
                    return
            save("removing", "已有文件已保留，正在移除原下载任务")
            phase = "removing"
        if phase == "removing":
            if old:
                if old.get("state") not in ("stoppedDL", "pausedDL"):
                    self.replacement_note(job["id"], "原任务不再处于停止状态，已暂停更换")
                    return
                if not self.active(sub):
                    return
                qb.remove_without_files(old_hash)
                if wait_for_qb(qb, old_hash, lambda row: row is None):
                    return
            # The episode reservation stays on the same job throughout the swap.
            health = speed_history(job)
            tried = health.get("tried") if isinstance(health.get("tried"), list) else []
            health["tried"] = list(dict.fromkeys([value for value in tried if info_hash(value)]
                                                  + [old_hash, replacement["new_hash"]]))[-20:]
            health.pop("sample", None)
            if replacement.get("reason") == "slow":
                count = health.get("slow_switches")
                health["slow_switches"] = (count if type(count) is int and count >= 0 else 0) + 1
                health["last_slow_switch"] = time.time()
            note = ("原任务持续低速，已尝试做种更多的版本；原文件已保留，实际速度仍需观察"
                    if replacement.get("reason") == "slow" else "已自动选用有做种的其他版本；原任务已有文件已保留")
            self.store.write("""UPDATE jobs SET torrent_id=?,release_name=?,hash=?,state='pending',tried=0,prepare_new=1,name_checked=0,
                                actual_path='',layout_warning='',replacement_json='',selection_note=?,speed_json=?,updated=?
                                WHERE id=? AND hash=?""",
                             (replacement["new_id"], replacement["new_name"], replacement["new_hash"],
                              note, json.dumps(health), time.time(), job["id"], old_hash))

    def active(self, sub):
        current = self.store.current(sub["id"])
        return current and current["active"]

    def deliver(self, job, site, qb, sub):
        existing = qb.find(job["hash"])
        was_tried = bool(job["tried"])
        if not existing:
            # A timed-out POST may already have committed in qBittorrent.
            if was_tried and time.time() - job["tried"] < 120:
                return False
            prepared = self.prepared_torrents.pop((job["torrent_id"], job["hash"]), None)
            data = prepared[1] if prepared and time.monotonic() - prepared[0] < 600 else site.torrent(job["torrent_id"])
            verify_torrent(data, job["hash"])
            if not self.active(sub):
                return False
            self.store.write("UPDATE jobs SET tried=?,updated=? WHERE id=?", (time.time(), time.time(), job["id"]))
            tag = self.cleanup.register(job, data, qb)
            if tag:
                qb.add(data, job["save_path"], stopped=bool(job.get("prepare_new")), tag=tag)
            elif job.get("prepare_new"):
                if not hasattr(qb, "add_stopped"):
                    raise Problem("下载器不支持安全准备替代任务", "qb_error")
                qb.add_stopped(data, job["save_path"])
            else:
                qb.add(data, job["save_path"])
            was_tried = True
            existing = (wait_for_qb(qb, job["hash"], lambda row: row is not None)
                        if job.get("prepare_new") else qb.find(job["hash"]))
        if existing is None:
            return False
        flatten = getattr(qb, "standardize_video", None) or getattr(qb, "flatten_files", None)
        layout_warning = flatten(job["hash"], job["title"], job["season"], job["label"]) if flatten and was_tried else ""
        if job.get("prepare_new"):
            if layout_warning:
                self.store.write("UPDATE jobs SET layout_warning=?,selection_note=? WHERE id=?",
                                 (layout_warning, "替代任务已停止，等待安全确认文件名", job["id"]))
                return False
            current = qb.find(job["hash"])
            if not current or current.get("state") in ("error", "missingFiles"):
                raise Problem("替代任务状态异常，未自动启动", "qb_error")
            if current.get("state") in ("stoppedDL", "pausedDL"):
                if not self.active(sub):
                    return False
                qb.start(job["hash"])
                current = wait_for_qb(qb, job["hash"], lambda row: row and row.get("state") not in
                                      ("stoppedDL", "pausedDL", "checkingResumeData"))
            if current and current.get("state") in ("error", "missingFiles"):
                raise Problem("替代任务状态异常，未自动确认", "qb_error")
            if not current or current.get("state") in ("stoppedDL", "pausedDL", "checkingResumeData"):
                return False
        self.store.write("UPDATE jobs SET state=?,actual_path=?,layout_warning=?,name_checked=?,prepare_new=0,updated=? WHERE id=?",
                         ("sent" if was_tried else "existing", existing.get("save_path") or "",
                          layout_warning, bool(was_tried), time.time(), job["id"]))
        return True

    def scan(self, sub, site, qb):
        # A cycle can have queued this subscription before a move finished.
        # Claim the scan under the same short lock as the migration, never
        # holding that lock across site requests or file transfers.
        sid = sub["id"]
        with self.cleanup.lock:
            sub = self.store.current(sid)
            if not sub or not sub["active"] or sid in self.scanning or self.store.moving(sid):
                return
            self.scanning.add(sid)
        try:
            self._scan(sub, site, qb)
        finally:
            with self.cleanup.lock:
                self.scanning.discard(sid)

    def _scan(self, sub, site, qb):
        media = json.loads(sub["media_json"])
        key = (sub["media_id"], sub["season"])
        start_mode = sub.get("start_mode", "legacy")
        start = sub["start_ep"]
        completed, waiting, unknown, overlapping = 0, 0, 0, 0
        unavailable = set()
        errors, temporary_errors = [], []

        # Resume interrupted swaps before issuing any new torrent for the episode.
        replacing = self.store.rows("SELECT * FROM jobs WHERE media_id=? AND season=? AND replacement_json!=''", key)
        for job in replacing:
            try:
                self.continue_replacement(job, sub, qb)
            except Problem as exc:
                self.replacement_note(job["id"], f"更换暂未完成：{exc}；下次检查继续")

        def dispatch(job):
            nonlocal completed, waiting
            try:
                if self.deliver(job, site, qb, sub):
                    completed += 1
                else:
                    waiting += 1
            except Problem as exc:
                if exc.code in ("not_found", "gone", "permission_denied"):
                    # find() already confirmed the downloader had no matching task.
                    unavailable.add(job["torrent_id"])
                    self.store.write("DELETE FROM jobs WHERE id=? AND state='pending'", (job["id"],))
                    errors.append(str(exc))
                elif exc.code == "colapt_network":
                    # Keep the reservation and let other episodes make progress.
                    temporary_errors.append(str(exc))
                else:
                    raise

        def retry_pending(first):
            # A removed subscription can leave pending jobs for this season. Preserve
            # their history, but don't submit earlier episodes under the new selection.
            # An interrupted replacement must still finish its recovery.
            pending = self.store.rows("""
                SELECT j.* FROM jobs j WHERE j.media_id=? AND j.season=? AND j.state='pending'
                AND (j.prepare_new=1 OR ? IS NULL OR NOT EXISTS (
                    SELECT 1 FROM episodes e WHERE e.media_id=j.media_id AND e.season=j.season
                    AND e.job_id=j.id AND e.n<?))
                ORDER BY j.id""", (*key, first, first))
            for job in pending:
                if not self.active(sub):
                    return False
                if len(temporary_errors) >= 2:
                    break
                dispatch(job)
            return True

        if start_mode == "legacy" or start is not None:
            if not retry_pending(None if start_mode == "legacy" else start):
                return

        candidates, observed_releases = [], []
        anchor = None
        baseline = 0
        include_latest = start_mode == "latest"
        consistent = sub.get("resolution_mode", "legacy") == "consistent"
        preferences = [value for value in sub["resolution"].split(",") if value in RESOLUTIONS[1:]] if consistent else []

        def consider(nums, release):
            nonlocal baseline
            # Find the highest episode at subscription time, even if it has no usable
            # version yet. Keep its candidates for the inclusive first scan.
            if start is None:
                stamp = published_time(release.get("published_at"))
                if stamp is None or stamp <= sub["created"]:
                    baseline = max(baseline, max(nums))
                    if not include_latest:
                        return
            if release.get("download_allowed") is not True:
                return
            quality = release.get("resolution")
            if consistent and preferences and quality not in preferences:
                return
            if not consistent and sub["resolution"] and quality != sub["resolution"]:
                return
            candidates.append((nums, release))

        for work, release in self.listings(site, media):
            if anchor is None:
                anchor = work
            if release.get("status") != "approved" or release.get("publication_stage") != "published":
                continue
            nums = coverage(release, work, sub["season"])
            if not nums:
                unknown += 1
                continue
            observed_releases.append((nums, release))
            consider(nums, release)

        related = list(self.related_listings(site, media, anchor, sub["season"])) if anchor else []
        for nums, release in related:
            observed_releases.append((nums, release))
            # Different catalog entries are used only for unambiguous single episodes.
            if len(nums) != 1:
                continue
            if release.get("status") != "approved" or release.get("publication_stage") != "published":
                continue
            consider(nums, release)

        if start is None:
            start = max(1, baseline) if include_latest else baseline + 1
            self.store.write("UPDATE subscriptions SET start_ep=? WHERE id=? AND start_ep IS NULL", (start, sub["id"]))
            if start_mode != "legacy" and not retry_pending(start):
                return

        known = self.store.covered(sub)
        if unavailable:
            candidates = [(nums, release) for nums, release in candidates if release["id"] not in unavailable]
        quality_candidates = list(candidates)
        no_seed = [(nums, release) for nums, release in candidates if seed_count(release) == 0]
        unknown_seed = [(nums, release) for nums, release in candidates if seed_count(release) is None]
        candidates = [(nums, release) for nums, release in candidates if (seed_count(release) or 0) > 0]
        waiting_for_start = False
        lock_start = start
        if consistent:
            locked = sub.get("locked_resolution", "")
            if not locked:
                # A previous subscription may have already queued the current episode.
                # Keep the saved start, but lock quality on the next uncovered episode.
                if start_mode != "legacy":
                    while lock_start in known:
                        lock_start += 1
                start_candidates = []
                for nums, release in candidates:
                    wanted = {n for n in nums if n >= start} - known
                    if lock_start in wanted and wanted == nums:
                        start_candidates.append((nums, release))
                if start_candidates:
                    start_candidates.sort(key=lambda pair: (resolution_rank(pair[1]),
                                                            -seed_count(pair[1]), pair[1]["id"]))
                    locked = resolution_key(start_candidates[0][1])
                    self.store.lock_resolution(sub["id"], locked)
                    sub["locked_resolution"] = locked
                else:
                    waiting_for_start = True
                    candidates = []
            if not waiting_for_start:
                candidates = [(nums, release) for nums, release in candidates
                              if resolution_key(release) == locked]
        preferred = sub.get("preferred_group", "")
        if not preferred:
            for old in self.store.rows("SELECT release_name FROM jobs WHERE media_id=? AND season=? ORDER BY id", key):
                preferred = release_group(old)
                if preferred:
                    break
        if not preferred:
            # Prefer the group that can currently cover the most wanted episodes.
            groups = {}
            for nums, release in candidates:
                group = release_group(release)
                if group and nums == ({n for n in nums if n >= start} - known):
                    entry = groups.setdefault(group.casefold(), {"name": group, "episodes": set(), "seeds": 0})
                    entry["episodes"].update(nums)
                    entry["seeds"] += seed_count(release)
            if groups:
                first = min(n for item in groups.values() for n in item["episodes"])
                eligible_groups = [item for item in groups.values() if first in item["episodes"]]
                preferred = min(eligible_groups, key=lambda item: (-len(item["episodes"]), -item["seeds"],
                                                                    item["name"].casefold()))["name"]
        if preferred and not sub.get("preferred_group"):
            self.store.write("UPDATE subscriptions SET preferred_group=? WHERE id=? AND preferred_group=''",
                             (preferred, sub["id"]))
            sub["preferred_group"] = preferred

        # Replace only app-submitted single-episode tasks with a verified seeded alternative.
        # A period of inactivity prevents switching just because a tracker briefly reports zero.
        submitted = self.store.rows("""SELECT * FROM jobs WHERE media_id=? AND season=? AND state='sent'
                                       AND replacement_json='' ORDER BY id""", key)
        for job in submitted:
            if not self.active(sub):
                return
            nums = self.store.rows("SELECT n FROM episodes WHERE job_id=?", (job["id"],))
            if len(nums) != 1:
                continue
            try:
                current = qb.find(job["hash"])
                if (current and not job.get("name_checked") and current.get("progress") == 1
                        and hasattr(qb, "standardize_video")):
                    warning = qb.standardize_video(job["hash"], job["title"], job["season"], job["label"])
                    self.store.write("UPDATE jobs SET name_checked=1,layout_warning=? WHERE id=?", (warning, job["id"]))
                if not current:
                    continue
                progress, last = current.get("progress"), current.get("last_activity")
                no_seeds = (current.get("state") == "stalledDL" and type(progress) in (int, float)
                            and 0 <= progress < 1 and current.get("num_complete") == 0
                            and current.get("num_seeds") == 0 and current.get("dlspeed") == 0
                            and type(last) in (int, float) and last > 0 and time.time() - last >= 1800)
                slow = False if no_seeds else self.observe_slow(job, current, qb)
                if not no_seeds and not slow:
                    if str(job.get("selection_note") or "").startswith("下载持续偏慢，暂无"):
                        self.replacement_note(job["id"], "")
                    continue
                reason = "slow" if slow else "no_seeds"
                episode = nums[0]["n"]
                # A manually added pack can already include this episode. Never add a third copy.
                overlap_hashes = [info_hash(release.get("info_hash")) for covered, release in observed_releases
                                  if episode in covered and info_hash(release.get("info_hash"))
                                  and info_hash(release.get("info_hash")) != job["hash"]]
                if overlap_hashes and hasattr(qb, "find_many") and qb.find_many(overlap_hashes):
                    self.replacement_note(job["id"], "下载器已有其他任务包含此集；为避免重复，未自动更换")
                    continue
                options = [release for covered, release in quality_candidates
                           if covered == {episode} and (seed_count(release) or 0) > 0
                           and release.get("id") != job["torrent_id"]
                           and (not consistent or resolution_key(release) == sub.get("locked_resolution"))]
                if not options:
                    options = [release for covered, release in related
                               if covered == {episode} and release.get("status") == "approved"
                               and release.get("publication_stage") == "published"
                               and release.get("download_allowed") is True and (seed_count(release) or 0) > 0
                               and (not consistent or resolution_key(release) == sub.get("locked_resolution"))
                               and (consistent or not sub["resolution"] or release.get("resolution") == sub["resolution"])]
                if slow:
                    health = speed_history(job)
                    count, last_switch = health.get("slow_switches", 0), health.get("last_slow_switch", 0)
                    if (type(count) is not int or count < 0 or count >= SLOW_MAX_SWITCHES
                            or type(last_switch) not in (int, float) or time.time() - last_switch < SLOW_COOLDOWN):
                        continue
                    current_counts = [seed_count(release) for covered, release in observed_releases
                                      if episode in covered and (release.get("id") == job["torrent_id"]
                                      or info_hash(release.get("info_hash")) == job["hash"])]
                    current_counts = [value for value in current_counts if value is not None]
                    tried = health.get("tried") if isinstance(health.get("tried"), list) else []
                    if current_counts:
                        minimum = max(3, 2 * max(current_counts))
                        options = [release for release in options if seed_count(release) >= minimum
                                   and info_hash(release.get("info_hash")) not in tried]
                    else:
                        options = []
                    if not options:
                        self.replacement_note(job["id"], "下载持续偏慢，暂无做种明显更多的单集版本；继续当前任务")
                        continue
                    options.sort(key=lambda release: (-seed_count(release),
                                 0 if preferred and release_group(release).casefold() == preferred.casefold() else 1,
                                 release["id"]))
                else:
                    options.sort(key=lambda release: (0 if preferred and release_group(release).casefold()
                                                       == preferred.casefold() else 1,
                                                       -seed_count(release), release["id"]))
                for candidate in options:
                    if self.plan_replacement(job, candidate, site, qb, reason):
                        self.continue_replacement(job, sub, qb)
                        fresh = self.store.rows("SELECT * FROM jobs WHERE id=?", (job["id"],))[0]
                        if fresh["state"] == "pending" and self.active(sub):
                            dispatch(fresh)
                        break
            except Problem as exc:
                self.replacement_note(job["id"], f"自动重选暂未完成：{exc}；下次检查继续")
        # Keep the preferred group when seed availability is comparable; otherwise
        # favor the better seeded option without claiming it guarantees speed.
        peak_seeds = {}
        for nums, release in candidates:
            if nums == ({n for n in nums if n >= start} - known):
                for n in nums:
                    peak_seeds[n] = max(peak_seeds.get(n, 0), seed_count(release))
        def candidate_rank(pair):
            nums, release = pair
            seeds = seed_count(release)
            best = max((peak_seeds.get(n, 0) for n in nums), default=0)
            same_group = preferred and release_group(release).casefold() == preferred.casefold()
            comparable = same_group and 2 * seeds >= best
            return (min(nums), 0 if comparable else 1, len(nums), -seeds, release["id"])
        candidates.sort(key=candidate_rank)
        foreign_coverage = []
        if candidates and hasattr(qb, "find_many"):
            qb_hashes = set(qb.find_many())
            managed = {row["hash"] for row in self.store.rows("SELECT hash FROM jobs WHERE media_id=? AND season=?", key)}
            foreign_coverage = [(covered, info_hash(version.get("info_hash")))
                                for covered, version in observed_releases
                                if info_hash(version.get("info_hash")) in qb_hashes
                                and info_hash(version.get("info_hash")) not in managed]
        foreign_blocked = set()
        for nums, release in candidates:
            if not self.active(sub):
                return
            if len(temporary_errors) >= 2:
                break
            wanted = {n for n in nums if n >= start} - known
            if not wanted:
                continue
            if wanted != nums:
                overlapping += 1
                continue
            hash_value = info_hash(release.get("info_hash"))
            if not hash_value:
                detail = self.detail(site, release)
                if detail["media_id"] != (release.get("media_id") or sub["media_id"]):
                    continue
                hash_value = info_hash(detail.get("info_hash"))
            if not hash_value:
                raise Problem("种子缺少可核对的哈希值，稍后重试")
            conflicts = set().union(*(covered for covered, other_hash in foreign_coverage
                                      if other_hash != hash_value)) if foreign_coverage else set()
            if wanted & conflicts:
                foreign_blocked.update(wanted & conflicts)
                continue
            job = self.store.reserve(sub, release, nums, hash_value, format_episodes(nums))
            if job:
                dispatch(job)
                if job["torrent_id"] not in unavailable:
                    known.update(nums)
        parts = [f"已确认 {completed} 个下载任务" if completed else "没有待提交的新集"]
        if waiting:
            parts.append(f"{waiting} 个任务等待下载器确认")
        if overlapping:
            parts.append(f"{overlapping} 个合集中含旧集，已跳过")
        if unknown:
            parts.append(f"{unknown} 个版本的季集不匹配或不明确")
        if foreign_blocked:
            parts.append(f"第 {format_episodes(foreign_blocked)} 集在下载器中已有其他任务，已避免重复")
        no_seed_episodes = set().union(*(nums for nums, _ in no_seed)) if no_seed else set()
        unknown_seed_episodes = set().union(*(nums for nums, _ in unknown_seed)) if unknown_seed else set()
        available_episodes = set().union(*(nums for nums, _ in candidates)) if candidates else set()
        no_seed_episodes = {n for n in no_seed_episodes if n >= start} - known - available_episodes
        unknown_seed_episodes = {n for n in unknown_seed_episodes if n >= start} - known - available_episodes
        if no_seed_episodes:
            parts.append(f"第 {format_episodes(no_seed_episodes)} 集暂无有做种的可选版本")
        if unknown_seed_episodes:
            parts.append(f"第 {format_episodes(unknown_seed_episodes)} 集做种人数未知，等待确认")
        parts.extend(dict.fromkeys(errors))
        if temporary_errors:
            parts.append(f"{len(temporary_errors)} 个任务暂未获取种子，下次检查将自动重试（{temporary_errors[0]}）")
        quality_warning = ""
        if waiting_for_start:
            parts.append(f"等待第 {lock_start} 集有做种的版本，以锁定本季清晰度")
        elif consistent:
            alternatives = {}
            matching = set()
            for nums, release in quality_candidates:
                wanted = {n for n in nums if n >= start} - known
                if not wanted or wanted != nums:
                    continue
                quality = resolution_key(release)
                for episode in wanted:
                    if quality == sub["locked_resolution"]:
                        matching.add(episode)
                    else:
                        alternatives.setdefault(episode, set()).add(quality)
            missing = sorted(set(alternatives) - matching)
            if missing:
                details = []
                for episode in missing[:5]:
                    other = sorted(alternatives[episode], key=lambda value: RESOLUTIONS[1:].index(value)
                                   if value in RESOLUTIONS[1:] else len(RESOLUTIONS))
                    labels = "/".join(resolution_label(value) for value in other)
                    details.append(f"第 {episode} 集有 {labels}")
                more = f"，另有 {len(missing) - len(details)} 集" if len(missing) > len(details) else ""
                quality_warning = (f"{'、'.join(details)}{more}；本季已锁定 {resolution_label(sub['locked_resolution'])}，"
                                   "不会自动切换清晰度，等待锁定档。")
                parts.append(quality_warning)
        self.store.note(sub["id"], " · ".join(parts), bool(errors or temporary_errors), quality_warning,
                        retryable=bool(temporary_errors) and not errors)


def public_media(media):
    return {"id": media["media_id"], "title": media["title"], "year": media["year"],
            "original_title": media["original_title"], "season": linked_season(media),
            "episodes": number(media.get("episode_count")), "category": media["category"]}
