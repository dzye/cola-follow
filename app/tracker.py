import json
import math
import re
import secrets
import threading
import time
from pathlib import PurePosixPath

from . import replacement as guard
from .subtitles.config import remember as remember_names
from . import pack_download, pack_meta
from .clients import Cola, ConnectionStatus, Problem, QB, info_hash
from .cleanup import Cleanup
from .episodes import coverage, format_episodes, linked_season, number, published_time
from .metainfo import verify_torrent
from .move_guard import retry_folder


RESOLUTIONS = ("", "2160p", "1080p", "1080i", "720p", "576p", "576i", "480p", "480i")
UNKNOWN_RESOLUTION = "__unlabeled__"
SLOW_WINDOW = 30 * 60
SLOW_MAX_GAP = 2 * 60 * 60
SLOW_BYTES_PER_SECOND = 32 * 1024
SLOW_MAX_PROGRESS = 0.5
SWITCH_COOLDOWN = 6 * 60 * 60
MAX_SWITCHES = 2


class _ReplacementCancelled(guard.UnsafeReplacement):
    """The original download recovered or no longer needs replacement."""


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


def switch_history(job):
    """1.6.0 counted only slow swaps, but recorded tried hashes for both reasons."""
    health = speed_history(job)
    tried = health.get("tried") if isinstance(health.get("tried"), list) else []
    tried = list(dict.fromkeys(info_hash(value) for value in tried if info_hash(value)))
    count = health.get("switches", health.get("slow_switches", 0))
    last = health.get("last_switch", health.get("last_slow_switch", 0))
    if type(count) is not int or count < 0 or type(last) not in (float, int) or not math.isfinite(last):
        return MAX_SWITCHES, 0, tried
    if tried and "last_switch" not in health:
        last = max(last, job["updated"])
    return max(count, len(tried) - 1), last, tried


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
    elif state == "moving":
        kind = "moving"
    elif state in ("checkingDL", "checkingResumeData", "checkingUP"):
        kind = "checking"
    elif progress is not None and progress >= 1:
        kind = "complete"
    elif state in ("stoppedDL", "pausedDL"):
        kind = "stopped"
    elif state == "queuedDL":
        kind = "queued"
    elif state == "stalledDL":
        kind = "no_seeds" if seeds == 0 else "waiting"
    elif state in ("downloading", "forcedDL", "metaDL", "allocating"):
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


def query_downloads(qb, wanted, progress, *, tagged=None):
    """Fetch one file list per visible pack. Cache only requested members."""
    rows = {}
    # Long seasons would overflow a single WebUI request URL.
    for offset in range(0, len(wanted), 80):
        rows.update(qb.find_many(wanted[offset:offset + 80]))
    result = {value: download_status(rows.get(value)) for value in wanted}
    # A manually re-added movie can have the same hash as a removed task.
    # Keep its ownership check separate from any episode sharing that hash.
    if tagged is None:
        tagged = getattr(progress, "tagged", ())
    for value, tag in tagged:
        tags = str(rows.get(value, {}).get("tags", "")).split(",")
        owned = tag and tag in (item.strip() for item in tags)
        result[value, tag] = result[value] if owned else download_status(None)
    result.update({key: {"kind": "unknown"} for key in progress.file_keys})
    for value in {key[0] for key in progress.file_keys} & rows.keys():
        try:
            files = qb.files(value)
        except Problem:
            continue
        for season in progress.external.get(value, ()):
            try:
                found, complete = pack_meta.completed_episodes(files, season)
                result[value, season] = dict(kind="pack", found=found, complete=complete)
            except Problem:
                continue
        for file in files:
            if (not isinstance(file, dict) or type(file.get("index")) is not int
                    or not isinstance(file.get("name"), str) or type(file.get("size")) is not int):
                continue
            name = file["name"].removesuffix(".!qB")
            key = (value, file["index"], name, file["size"])
            if key not in progress.file_keys or type(file.get("priority")) is not int:
                continue
            if file["priority"] == 0:
                result[key] = {"kind": "stopped"}
            elif file["priority"] in (1, 4, 6, 7):
                status = download_status({**rows[value], "progress": file.get("progress"),
                                          "content_path": name, "dlspeed": None})
                if status["kind"] != "complete" or name == file["name"]:
                    result[key] = status
    return result


def _catalog_identifier(media):
    """Return stable catalog identifiers shared by a media record."""
    result = []
    for key in ("douban_id", "imdb_id"):
        value = str(media.get(key) or "").strip().casefold()
        if value:
            result.append((key, value))
    series = media.get("series") or {}
    if isinstance(series, dict):
        for key in ("series_id", "id"):
            value = str(series.get(key) or "").strip().casefold()
            if value:
                result.append((f"series.{key}", value))
    return result


def related_work_match(anchor, other):
    """Explain whether another catalog entry is the same work as the anchor."""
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
        return False, "片名不一致"
    same_category = anchor.get("category") == other.get("category")
    cross_media_category = {anchor.get("category"), other.get("category")} == {"tv", "anime"}
    if not same_category and not cross_media_category:
        return False, "分类不一致"

    anchor_ids = dict(_catalog_identifier(anchor))
    other_ids = dict(_catalog_identifier(other))
    shared_ids = [key for key, value in anchor_ids.items() if other_ids.get(key) == value]
    conflicting_ids = [key for key, value in anchor_ids.items()
                       if key in other_ids and other_ids[key] != value]
    if shared_ids:
        return True, f"稳定标识一致：{shared_ids[0]}"
    if conflicting_ids:
        return False, f"稳定标识不一致：{conflicting_ids[0]}"

    # COLAPT may rotate a work to a new media record while keeping the same
    # title.  Search-result summaries do not always carry the stable IDs or
    # full cast metadata, so allow a narrow alias match when both catalog
    # records agree on title, category, and year.  Do not use title alone:
    # same-name works from another year must remain isolated.
    anchor_year = str(anchor.get("year") or "").strip()
    other_year = str(other.get("year") or "").strip()
    if anchor_year and other_year and anchor_year == other_year:
        reason = "片名、分类、年份一致" if same_category else "片名、tv/anime分类兼容、年份一致"
        return True, reason

    if not same_category:
        return False, "分类不一致且年份不一致"

    directors_match = bool(director_ids(anchor.get("directors")) & director_ids(other.get("directors")))
    directors_match |= bool(names(anchor.get("directors")) & names(other.get("directors")))
    actor_matches = len(names(anchor.get("actors")) & names(other.get("actors")))
    if directors_match and actor_matches >= 2:
        return True, "导演及至少两位主演一致"
    return False, "缺少共同稳定标识，且导演或主演信息不足"


def related_work(anchor, other):
    """Match duplicate catalog entries without weakening the title/category guard."""
    return related_work_match(anchor, other)[0]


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
        self.alerts = None
        self.multisite = None
        self.cleared_replacements = set()
        self.cleanup = Cleanup(store, qb_factory)
        self.scanning = set()
        self.site_factory = site_factory
        self.qb_factory = qb_factory
        self.wake = threading.Event()
        self.status_lock = threading.Lock()
        self.rss_due = set()
        self.running = False
        self.next_check = None
        self.details = {}
        self.prepared_torrents = {}
        self.download_lock = threading.Lock()
        self.download_cache = {}
        self.download_client = None
        self.download_checked = 0
        self.download_attempted = 0
        self.download_refreshing = False
        self.download_failed = False

    def status(self):
        with self.status_lock:
            return {"running": self.running, "next_check": self.next_check}

    def download_statuses(self, config, progress):
        """Refresh qB's visible status off the dashboard request path."""
        wanted = tuple(sorted(filter(None, progress.hashes)))
        if not config or not (wanted or progress.retained):
            return {}, 0, False
        with self.download_lock:
            client = (config.get("qb_url"), config.get("qb_user"))
            if self.download_client != client:
                self.download_client = client
                self.download_cache = {}
                self.download_checked = self.download_attempted = 0
                self.download_failed = False
            cached = self.download_cache.keys()
            missing = not (progress.hashes <= cached and progress.file_keys <= cached
                           and getattr(progress, "tagged", set()) <= cached
                           and progress.retained.keys() <= cached)
            if not self.download_refreshing and (time.time() - self.download_attempted > 12
                                                   or (missing and not self.download_failed)):
                self.download_refreshing = True
                self.download_attempted = time.time()

                def refresh():
                    updated = {}
                    try:
                        progress.check_retained(updated)
                        if wanted:
                            updated.update(query_downloads(self.qb_factory(config), wanted, progress))
                    except Exception:
                        with self.download_lock:
                            if self.download_client == client:
                                self.download_cache.update(updated)
                                self.download_failed = True
                    else:
                        with self.download_lock:
                            if self.download_client == client:
                                self.download_cache = updated
                                self.download_checked = time.time()
                                self.download_failed = False
                    finally:
                        with self.download_lock:
                            self.download_refreshing = False

                threading.Thread(target=refresh, daemon=True, name="cola-qb-status").start()
            return dict(self.download_cache), self.download_checked, self.download_failed

    def rss_match(self, ids):
        with self.status_lock:
            self.rss_due.update(ids)

    def run_forever(self):
        deadline = 0
        while True:
            with self.status_lock:
                full = self.wake.is_set() or time.monotonic() >= deadline
                if full:
                    self.wake.clear()
                ids, self.rss_due = self.rss_due, set()
            if not full and not ids:
                self.wake.wait(max(0, min(5, deadline - time.monotonic())))
                continue
            with self.status_lock:
                self.running, self.next_check = True, None
            config = {}
            try:
                config = self.store.config()
                if config:
                    self.cycle(config, only=None if full else ids)
            except Exception as exc:
                # No request URLs, credentials or torrent contents belong in logs.
                print(f"检查调度失败（{type(exc).__name__}）", flush=True)
            # RSS checks must not advance other subscriptions or postpone the regular scan.
            if full:
                deadline = time.monotonic() + config.get("interval", 15) * 60
            with self.status_lock:
                self.running = False
                self.next_check = time.time() + max(0, deadline - time.monotonic()) if config else None

    def cycle(self, config, *, only=None):
        site = self.site_factory(config["api_key"]) if config.get("api_key") else None
        qb = self.qb_factory(config)
        subs = self.store.rows("SELECT * FROM subscriptions WHERE active=1 AND removed=0 ORDER BY checked IS NOT NULL,checked,id")
        if self.multisite and only is None:
            self.multisite.recover_manual(qb)
        limited = False
        for sub in subs:
            if only is not None and (not sub["multi"] or sub["id"] not in only):
                continue
            if limited and not sub["multi"]:
                continue
            try:
                self.scan(sub, site, qb, config=config)
            except Problem as exc:
                retryable = exc.code in ("colapt_network", "network_transient", "rate_limited")
                message = f"{exc} · 下次检查将自动重试" if retryable else str(exc)
                self.store.note(sub["id"], message, True, retryable=retryable)
                if exc.code == "rate_limited" and not sub["multi"]:
                    limited = True
            except Exception as exc:
                self.store.note(sub["id"], f"检查未完成（{type(exc).__name__}），下次将重试", True)
        # Clients also see failures handled locally during a pack or swap. Count
        # at most once per service, regardless of subscriptions or HTTP retries.
        for kind, client in (("site_error", site), ("qb_error", qb)):
            result = getattr(client, "connection", None)
            if isinstance(result, ConnectionStatus) and result.failed is not None:
                client.connection = ConnectionStatus()
                if self.alerts is not None:
                    try:
                        self.alerts.service(kind, result.failed, immediate=result.immediate)
                    except Exception:
                        pass  # The notification store must never interrupt a scan.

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

    def related_listings(self, site, media, anchor, season, diagnostics=None):
        """Find explicitly scoped releases in corroborated duplicate catalog entries."""
        if not anchor:
            return
        category = media["category"]
        # COLAPT can reclassify an animated work between tv and anime when its
        # catalog record is refreshed. Search both compatible categories, then
        # let related_work_match apply the title/year guard.
        query = {"view": "torrents", "category": "tv,anime" if category in ("tv", "anime") else category,
                 "sort": "latest", "q": media["title"]}
        page, seen = 1, set()
        while True:
            result = site.page(query, page)
            for item in result["items"]:
                work = item.get("media") or {}
                if work.get("media_id") == media["media_id"]:
                    continue
                matched, reason = related_work_match(anchor, work)
                if diagnostics is not None and work.get("media_id"):
                    diagnostics.append((work["media_id"], reason))
                if not matched:
                    continue
                for release in item.get("versions", []):
                    if (type(release.get("id")) is not int or release["id"] in seen
                            or (work.get("media_id")
                                and release.get("media_id") not in (None, work.get("media_id")))):
                        continue
                    # A media-list version is only a summary.  The related-catalog
                    # path must apply the same permission/publication/hash checks as
                    # direct listings; otherwise a newly published episode can be
                    # found but discarded because those fields are absent.  The
                    # release scope is included here too: without it, checking the
                    # season before enrichment incorrectly drops valid single episodes.
                    required = ("media_id", "info_hash", "download_allowed", "status", "publication_stage",
                                "published_at", "release_scope")
                    if any(key not in release for key in required):
                        try:
                            detail = self.detail(site, release)
                        except Problem as exc:
                            if exc.code in ("not_found", "gone"):
                                continue
                            raise
                        if work.get("media_id") and detail["media_id"] != work.get("media_id"):
                            continue
                        release = {**release, **detail}
                    scope = release.get("release_scope") or {}
                    if number(str(scope.get("season", "")).removeprefix("S").removeprefix("s")) != season:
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
        if job.get("multi"):
            return False
        """Verify the alternative before stopping the original; persist each later step."""
        target_hash = info_hash(candidate.get("info_hash"))
        if not target_hash or target_hash == job["hash"] or qb.find(target_hash):
            return False
        data = site.torrent(candidate["id"])
        verify_torrent(data, target_hash)
        pack_meta.check_single(data, job["season"], int(job["label"]))
        self.prepared_torrents[(candidate["id"], target_hash)] = (time.monotonic(), data)
        replacement = {"phase": "stopping", "downloader": guard.downloader(qb),
                       "reason": reason, "old_hash": job["hash"], "new_hash": target_hash,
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
        """Resume an interrupted replacement. Return only safe, fixed alert text and urgency."""
        try:
            replacement = json.loads(job["replacement_json"])
        except (ValueError, TypeError):
            replacement = None
        old_hash = job["hash"]
        if (not isinstance(replacement, dict) or replacement.get("old_hash") != old_hash
                or not info_hash(replacement.get("new_hash"))
                or replacement.get("phase") not in ("stopping", "backing_up", "removing")):
            self.replacement_note(job["id"], "更换记录异常，保留原任务，请检查")
            return "请核对换源记录", True
        if not self.active(sub):
            return
        if replacement.get("downloader", guard.downloader(qb)) != guard.downloader(qb):
            self.replacement_note(job["id"], "换源尚未完成，请切回原下载器继续")
            return "请切回原下载器继续换源", True
        try:
            owner = guard.ownership(self.store, job, sub, qb, speed_history(job))
            return self._replace(job, sub, qb, replacement, owner)
        except guard.UnsafeReplacement as exc:
            # Undo only our own stop and only before any rename was attempted.
            # Never start a manually stopped or re-added torrent.
            if replacement.get("phase") == "stopping" and replacement.get("stop_requested"):
                try:
                    owner = guard.ownership(self.store, job, sub, qb, speed_history(job))
                    current = qb.find(old_hash)
                    guard.verify_task(job, owner, current)
                    if current.get("state") in ("stoppedDL", "pausedDL", "stoppedUP", "pausedUP"):
                        qb.start(old_hash)
                except guard.UnsafeReplacement:
                    pass
            self.prepared_torrents.pop((replacement["new_id"], replacement["new_hash"]), None)
            self.store.write("UPDATE jobs SET replacement_json='',selection_note=? WHERE id=? AND hash=?",
                             (str(exc), job["id"], old_hash))
            if isinstance(exc, _ReplacementCancelled):
                return None, True
            return "安全核验未通过，请检查下载任务和文件", True

    def _replace(self, job, sub, qb, replacement, owner):
        old_hash = job["hash"]

        def save(phase, note):
            replacement["phase"] = phase
            self.store.write("UPDATE jobs SET replacement_json=?,selection_note=? WHERE id=?",
                             (json.dumps(replacement), note, job["id"]))

        def stopped():
            current = qb.find(old_hash)
            guard.verify_task(job, owner, current)
            if (current.get("state") not in ("stoppedDL", "pausedDL")
                    or type(current.get("progress")) not in (int, float) or not 0 <= current["progress"] < 1):
                raise guard.UnsafeReplacement("原任务状态变化，已停止更换，请核对 qBittorrent")
            return current

        old = qb.find(old_hash)
        phase = replacement["phase"]
        if phase == "stopping":
            guard.verify_task(job, owner, old)
            progress = old.get("progress")
            if type(progress) not in (int, float) or not 0 <= progress < 1:
                if type(progress) in (int, float) and progress == 1:
                    raise _ReplacementCancelled("原任务已完成，已停止更换")
                raise guard.UnsafeReplacement("原任务已完成或进度未知，已停止更换")
            backups = replacement.get("backups") or guard.backup_plan(qb, old_hash)
            if old.get("state") in ("stoppedDL", "pausedDL"):
                if not replacement.get("stop_requested"):
                    raise guard.UnsafeReplacement("原任务已停止，未自动更换")
            else:
                # Check *before* stopping and again after qB confirms the asynchronous stop.
                guard.check_files(qb, job, owner, old, backups, "stopping")
                old = qb.find(old_hash)
                guard.verify_task(job, owner, old)
                progress = old.get("progress")
                if replacement.get("reason") == "slow":
                    instant = old.get("dlspeed")
                    if (old.get("state") not in ("downloading", "stalledDL")
                            or type(progress) not in (int, float) or not 0 <= progress < SLOW_MAX_PROGRESS
                            or type(instant) is not int or not 0 <= instant < 2 * SLOW_BYTES_PER_SECOND):
                        raise _ReplacementCancelled("原任务状态或速度已变化，取消本次更换")
                    if (type(old.get("dl_limit")) is not int or old["dl_limit"] > 0
                            or not hasattr(qb, "download_limit") or qb.download_limit() != 0):
                        raise _ReplacementCancelled("下载器存在限速或状态未知，未按低速更换")
                elif (old.get("state") != "stalledDL" or old.get("num_complete") != 0
                      or old.get("num_seeds") != 0 or old.get("dlspeed") != 0
                      or type(progress) not in (int, float) or not 0 <= progress < 1):
                    raise _ReplacementCancelled("原任务已恢复活动或状态变化，已取消更换")
                if not self.active(sub):
                    return
                replacement.update(stop_requested=True, backups=backups)
                save("stopping", "正在停止原任务并确认状态")
                qb.stop(old_hash)
                old = wait_for_qb(qb, old_hash,
                                  lambda row: row and row.get("state") in ("stoppedDL", "pausedDL", "stoppedUP", "pausedUP"))
                if not old or old.get("state") not in ("stoppedDL", "pausedDL", "stoppedUP", "pausedUP"):
                    return "多次未能确认原任务停止，请检查下载器", False
            replacement["backups"] = backups
            phase = "backing_up"
        if phase == "backing_up":
            backups = replacement["backups"]
            names = guard.check_files(qb, job, owner, stopped(), backups, replacement["phase"])
            for mapping in backups:
                if mapping["new"] in names:
                    continue
                if not self.active(sub):
                    return
                stopped()
                if replacement["phase"] == "stopping":
                    save("backing_up", "原任务已停止，正在保留已有文件")
                qb.rename_file(old_hash, mapping["old"], mapping["new"])
                names = set(guard.file_names(qb, old_hash))
                if mapping["new"] not in names or mapping["old"] in names:
                    return "多次未能确认文件保留结果，请检查下载器", False
            save("removing", "已有文件已保留，正在移除原下载任务")
            phase = "removing"
        if phase == "removing":
            if old:
                guard.check_files(qb, job, owner, stopped(), replacement["backups"], phase)
                if not self.active(sub):
                    return
                stopped()
                replacement["remove_requested"] = True
                save("removing", "正在确认移除原下载任务")
                qb.remove_without_files(old_hash)
                if wait_for_qb(qb, old_hash, lambda row: row is None):
                    return "多次未能确认原任务移除，请检查下载器", False
            elif not replacement.get("remove_requested"):
                raise guard.UnsafeReplacement("原任务已不在下载器中，未自动提交替代版本")
            # The episode reservation stays on the same job throughout the swap.
            health = speed_history(job)
            count, _, tried = switch_history(job)
            health["tried"] = list(dict.fromkeys(tried + [old_hash, replacement["new_hash"]]))[-20:]
            health["switches"] = count + 1
            health["last_switch"] = time.time()
            health.pop("owner", None)
            health["replacement_downloader"] = owner["downloader"]
            health.pop("sample", None)
            if replacement.get("reason") == "slow":
                health["slow_switches"] = health.get("slow_switches", 0) + 1
                health["last_slow_switch"] = health["last_switch"]
            note = ("原任务持续低速，已尝试做种更多的版本；原文件已保留，实际速度仍需观察"
                    if replacement.get("reason") == "slow" else "已自动选用有做种的其他版本；原任务已有文件已保留")
            # The reservation and user protections survive. Ownership and
            # content proofs belong only to the task that was just removed.
            with self.store.db() as db:
                changed = db.execute("""UPDATE jobs SET torrent_id=?,release_name=?,hash=?,state='pending',
                    tried=0,prepare_new=1,name_checked=0,actual_path='',layout_warning='',replacement_json='',
                    selection_note=?,speed_json=?,updated=? WHERE id=? AND hash=?""",
                    (replacement["new_id"], replacement["new_name"], replacement["new_hash"],
                     note, json.dumps(health), time.time(), job["id"], old_hash))
                if changed.rowcount:
                    db.execute("""UPDATE cleanup_files SET owner_tag='',pending_tag='',registered_hash='',source_name='',downloader='',
                        piece_length=NULL,pieces_digest=NULL,snapshot=NULL,reason='' WHERE job_id=?""", (job["id"],))

    def active(self, sub):
        current = self.store.current(sub["id"])
        return current and current["active"]

    def deliver(self, job, site, qb, sub):
        if job.get("multi"):
            raise Problem("多站任务不能通过单站编号重新取种")
        health = speed_history(job)
        proof = health.get("owner", {})
        if not isinstance(proof, dict):
            raise Problem("下载记录异常，请核对任务归属")
        previous = proof.get("downloader") or health.get("replacement_downloader")
        if previous and previous != guard.downloader(qb):
            raise Problem("任务已向另一台下载器提交，请核对 qBittorrent 设置")
        existing = qb.find(job["hash"])
        was_tried = bool(job["tried"])
        if not existing:
            # A timed-out POST may already have committed in qBittorrent.
            if was_tried and time.time() - job["tried"] < 120:
                return False
            prepared = self.prepared_torrents.pop((job["torrent_id"], job["hash"]), None)
            data = prepared[1] if prepared and time.monotonic() - prepared[0] < 600 else site.torrent(job["torrent_id"])
            verify_torrent(data, job["hash"])
            if job["label"].isdecimal():
                pack_meta.check_single(data, job["season"], int(job["label"]))
            else:
                raise Problem("旧版待提交合集需重新核对选集", "scope_mismatch")
            if not job["prepare_new"] and job["save_path"] != sub["save_path"] and retry_folder(job["save_path"]):
                pack_download.check_fresh_path(job["save_path"])
            # Claim only this subscription's live reservation. A removal and a
            # new scan may have released it while the torrent was in flight.
            job["tried"] = time.time()
            with self.store.db() as db:
                claimed = db.execute("""UPDATE jobs SET tried=?,updated=? WHERE id=? AND hash=? AND state='pending'
                    AND EXISTS (SELECT 1 FROM cleanup_files c JOIN subscriptions s ON s.id=c.subscription_id
                                WHERE c.job_id=jobs.id AND s.id=? AND s.active=1 AND s.removed=0)""",
                    (job["tried"], job["tried"], job["id"], job["hash"], sub["id"]))
                if not claimed.rowcount:
                    return False
            # A task can be tracked even without NAS cleanup permission. Keep
            # its tag separate from the "cola-" prefix reserved for deletion.
            tag = self.cleanup.register(job, data, qb) or "colafollow-" + secrets.token_hex(16)
            health.pop("replacement_downloader", None)
            health["owner"] = dict(hash=job["hash"], downloader=guard.downloader(qb), tag=tag)
            self.store.write("UPDATE jobs SET speed_json=? WHERE id=?", (json.dumps(health), job["id"]))
            qb.add(data, job["save_path"], stopped=bool(job.get("prepare_new")), tag=tag)
            was_tried = True
            existing = (wait_for_qb(qb, job["hash"], lambda row: row is not None)
                        if job.get("prepare_new") else qb.find(job["hash"]))
        if existing is None:
            return False
        if was_tried:
            try:
                proof = guard.ownership(self.store, job, sub, qb, health)
                guard.verify_task(job, proof, existing)
            except guard.UnsafeReplacement as exc:
                # An add timeout followed by a user's manual add must not grant
                # us permission to rename or resume their task.
                self.replacement_note(job["id"], str(exc))
                was_tried = False
            else:
                proof["added"] = existing["added_on"]
                health["owner"] = {k: v for k, v in proof.items() if k != "cleanup_tag"}
                self.store.write("UPDATE jobs SET speed_json=? WHERE id=?", (json.dumps(health), job["id"]))
        layout_warning = ""
        if was_tried and hasattr(qb, "standardize_video"):
            remember_names(self.store, qb, job)
            layout_warning = qb.standardize_video(job["hash"], job["title"], job["season"], job["label"],
                                                  verify=lambda row: guard.verify_task(job, proof, row))
        if job.get("prepare_new") and was_tried:
            if layout_warning:
                self.store.write("UPDATE jobs SET layout_warning=?,selection_note=? WHERE id=?",
                                 (layout_warning, "替代任务已停止，等待安全确认文件名", job["id"]))
                return False
            current = qb.find(job["hash"])
            if not current or current.get("state") in ("error", "missingFiles"):
                raise Problem("替代任务状态异常，未自动启动", "qb_error")
            guard.verify_task(job, proof, current)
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
        with self.store.db() as db:
            confirmed = db.execute("""UPDATE jobs SET state=?,actual_path=?,layout_warning=?,name_checked=?,
                prepare_new=0,updated=? WHERE id=? AND hash=? AND state='pending'
                AND EXISTS (SELECT 1 FROM cleanup_files WHERE job_id=jobs.id AND subscription_id=?)""",
                ("sent" if was_tried else "existing", existing.get("save_path") or "", layout_warning,
                 bool(was_tried), time.time(), job["id"], job["hash"], sub["id"]))
            if confirmed.rowcount:
                job["state"] = "sent" if was_tried else "existing"
            return bool(confirmed.rowcount)

    def scan(self, sub, site, qb, *, config=None):
        # A cycle can have queued this subscription before a move finished.
        # Claim the scan under the same short lock as the migration, never
        # holding that lock across site requests or file transfers.
        sid = sub["id"]
        with self.cleanup.lock:
            # A settings change between scans invalidates the old cycle's
            # client. Saving settings wakes the scheduler for a fresh cycle.
            if config is not None:
                current = self.store.config()
                if any(current.get(k) != config.get(k) for k in ("qb_url", "qb_user")):
                    return
            sub = self.store.current(sid)
            if not sub or not sub["active"] or sid in self.scanning or self.store.moving(sid):
                return
            self.scanning.add(sid)
        # An interrupted swap can advance through several phases in a single
        # scan. Report only the final outcome, outside the scanner's locks.
        outcomes = {}
        try:
            if sub.get("multi"):
                if not self.multisite:
                    raise Problem("多站追更服务未就绪")
                self.multisite.scan(sub, qb, config or self.store.config())
            elif site is None:
                raise Problem("单站追更缺少 COLAPT API Key，请配置或启用多站追更")
            else:
                self._scan(sub, site, qb, outcomes)
        finally:
            with self.cleanup.lock:
                self.scanning.discard(sid)
            if self.alerts is not None:
                for job, reason, immediate in outcomes.values():
                    try:
                        # A selection note remains visible after recovery. Clear
                        # once, including after a restart, not on every scan.
                        if reason:
                            self.cleared_replacements.discard(job["id"])
                        elif job["id"] in self.cleared_replacements:
                            continue
                        self.alerts.replacement(job, reason, immediate=immediate)
                        if not reason:
                            self.cleared_replacements.add(job["id"])
                    except Exception:
                        pass

    def _scan(self, sub, site, qb, outcomes):
        media = json.loads(sub["media_json"])
        # Episodes deduplicate across subscriptions. Only jobs reserved by
        # this subscription can be retried, renamed or replaced by this scan.
        owned = " FROM jobs j JOIN cleanup_files c ON c.job_id=j.id WHERE c.subscription_id=? AND j.multi=0"
        owner_id = (sub["id"],)
        start_mode = sub.get("start_mode", "legacy")
        start = sub["start_ep"]
        completed, waiting, unknown = 0, 0, 0
        unavailable = set()
        errors, temporary_errors = [], []

        def resume(job):
            result = self.continue_replacement(job, sub, qb)
            if result is not None:
                outcomes[job["id"]] = (job, *result)

        # Resume interrupted swaps before issuing any new torrent for the episode.
        replacing = self.store.rows("SELECT j.*" + owned + " AND j.replacement_json!=''", owner_id)
        for job in replacing:
            try:
                resume(job)
            except Problem as exc:
                self.replacement_note(job["id"], f"更换暂未完成：{exc}；下次检查继续")
                outcomes[job["id"]] = (job, "多次未能完成换源，请检查下载器", False)

        def dispatch(job):
            nonlocal completed, waiting
            try:
                if self.deliver(job, site, qb, sub):
                    completed += 1
                    if job["prepare_new"]:
                        reason = None if job["state"] == "sent" else "替代任务归属无法确认，请检查下载器"
                        outcomes[job["id"]] = (job, reason, True)
                else:
                    waiting += 1
                    if job["prepare_new"]:
                        outcomes[job["id"]] = (job, "多次未能确认替代任务启动，请检查下载器", False)
            except Problem as exc:
                if job["prepare_new"]:
                    outcomes[job["id"]] = (job, "替代任务未能启动，请检查下载器", isinstance(exc, guard.UnsafeReplacement))
                if exc.code in ("not_found", "gone", "permission_denied", "scope_mismatch") and not job["prepare_new"]:
                    # find() already confirmed the downloader had no matching task.
                    if exc.code != "scope_mismatch" or job["label"].isdecimal():
                        unavailable.add(job["torrent_id"])
                    self.store.write("""DELETE FROM jobs WHERE id=? AND state='pending' AND hash=?
                        AND EXISTS (SELECT 1 FROM cleanup_files WHERE job_id=jobs.id AND subscription_id=?)""",
                        (job["id"], job["hash"], sub["id"]))
                    errors.append(str(exc))
                elif exc.code == "colapt_network":
                    # Keep the reservation and let other episodes make progress.
                    temporary_errors.append(str(exc))
                else:
                    raise

        def dispatch_pack(value, data=None, rid=None):
            nonlocal completed, waiting
            try:
                if pack_download.deliver(self.store, sub, site, qb, value, data):
                    completed += 1
                else:
                    waiting += 1
            except Problem as exc:
                if exc.code == "pack_unavailable":
                    unavailable.add(rid)
                    return
                errors.append(f"合集待重试：{exc}")
                self.store.write("""UPDATE jobs SET selection_note=? WHERE hash=? AND state='pending'
                                  AND pack_json!=''""", (str(exc), value))

        for pending in self.store.rows("""SELECT DISTINCT p.hash, j.torrent_id FROM pack_pending p
                                         JOIN cleanup_files c ON c.owner_tag=p.tag JOIN jobs j ON j.id=c.job_id
                                         WHERE p.subscription_id=?""", (sub["id"],)):
            if self.active(sub):
                dispatch_pack(pending["hash"], rid=pending["torrent_id"])

        candidates, observed_releases = [], []
        # Keep the saved media record as the identity anchor even when the old
        # catalog temporarily has no visible releases. Never rewrite its ID:
        # jobs, episode coverage, and cleanup ownership use that historical key.
        anchor = media
        related_diagnostics = []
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
            if release.get("status") != "approved" or release.get("publication_stage") != "published":
                continue
            nums = coverage(release, work, sub["season"])
            if not nums:
                unknown += 1
                continue
            observed_releases.append((nums, release))
            consider(nums, release)

        direct_packs = [(nums, release) for nums, release in observed_releases if len(nums) > 1]
        related = list(self.related_listings(site, media, anchor, sub["season"], related_diagnostics))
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

        for job in self.store.previous_pending(sub, start):
            # The old POST may have succeeded without an acknowledgement.
            # Only observe it. Never resend, rename, resume or claim its files.
            if job["prepare_new"] or job["replacement_json"]:
                errors.append(f"旧订阅第 {job['label']} 集换源未完成，请核对 qBittorrent")
                continue
            prior = speed_history(job).get("owner")
            if prior and (not isinstance(prior, dict) or prior.get("downloader") != guard.downloader(qb)):
                errors.append(f"旧订阅第 {job['label']} 集下载器已变化，请核对原 qBittorrent")
                continue
            found = qb.find(job["hash"])
            if not found:
                errors.append(f"旧订阅第 {job['label']} 集提交结果未确认，暂不重复下载，请核对 qBittorrent")
                continue
            self.store.write("""UPDATE jobs SET state='existing',actual_path=?,updated=?
                                WHERE id=? AND state='pending' AND tried=? AND hash=?""",
                             (found.get("save_path") or "", time.time(), job["id"], job["tried"], job["hash"]))
        uncertain = pack_download.previous_pending(self.store, sub, start)
        if uncertain:
            errors.append(f"旧订阅中第 {format_episodes(uncertain)} 集的合集提交结果待核对，已避免重复提交")
        first = None if start_mode == "legacy" else start
        pending_singles = self.store.rows("SELECT j.*" + owned + """
            AND j.state='pending' AND j.pack_json=''
            AND (j.prepare_new=1 OR ? IS NULL OR NOT EXISTS (
                SELECT 1 FROM episodes e WHERE e.job_id=j.id AND e.n<?))
            ORDER BY j.id""", (*owner_id, first, first))
        can_select = hasattr(qb, "set_file_priority")
        prepared = {}

        def torrent_hash(release):
            value = info_hash(release.get("info_hash"))
            if not value:
                detail = self.detail(site, release)
                if detail["media_id"] != (release.get("media_id") or sub["media_id"]):
                    raise Problem("种子作品不匹配")
                value = info_hash(detail.get("info_hash"))
                release["info_hash"] = value
            if not value:
                raise Problem("种子缺少可核对的哈希值，稍后重试")
            return value

        # Existing tasks are read-only here. Resolve their actual file selection,
        # including unselected files in packs created on an earlier scan.
        present, selected_by_hash = set(), {}
        inventory = None
        if hasattr(qb, "find_many") and (candidates or pending_singles):
            inventory = qb.find_many()
            present = set(inventory)
        # A retained bad task can still be seeding. Ignore only its rejected
        # episodes when calculating coverage, never modify its file selection.
        rejected_ids, rejected_hashes, retry_numbers = {}, {}, set()
        for bad in self.store.rejected(sub["id"]):
            retry_numbers.add(bad["n"])
            if bad["source_site"] == "cola":
                rejected_ids.setdefault(bad["torrent_id"], set()).add(bad["n"])
            value = info_hash(bad["hash"])
            rejected_hashes.setdefault(value, set()).add(bad["n"])
            task = (inventory or {}).get(value, {})
            for key in ("hash", "infohash_v1", "infohash_v2"):
                alias = info_hash(task.get(key))
                if alias.strip("0"):
                    rejected_hashes.setdefault(alias, set()).add(bad["n"])

        def excluded(release):
            value = info_hash(release.get("info_hash"))
            return rejected_ids.get(release["id"], set()) | rejected_hashes.get(value, set())

        def usable(nums, release):
            if not retry_numbers.intersection(nums):
                return True
            if nums <= excluded(release):
                return False
            try:
                torrent_hash(release)
            except Problem as exc:
                errors.append(f"无法核对第 {format_episodes(nums)} 集的资源：{exc}")
                return False
            return not nums <= excluded(release)

        if present:
            for nums, release in observed_releases:
                if max(nums) < start:
                    continue
                value = info_hash(release.get("info_hash"))
                if not value:
                    try:
                        value = torrent_hash(release)
                    except Problem:
                        continue
                if value not in present:
                    continue
                selected = nums
                if len(nums) > 1 and hasattr(qb, "files"):
                    try:
                        selected = pack_meta.selected_episodes(qb.files(value), sub["season"], nums)
                    except Problem:
                        pass  # An unreadable file list could still contain all declared episodes.
                selected_by_hash.setdefault(value, set()).update(selected - excluded(release))
        # Only reuse hashes from this work's listings or normal scan. Older packs
        # may predate the start episode. Do not fetch extra site details for them.
        if direct_packs and hasattr(qb, "find_many"):
            if inventory is None:
                try:
                    inventory = qb.find_many()
                except Problem:
                    inventory = {}  # A display-only lookup cannot block tracking.
            packs, ambiguous = {}, set()
            for nums, release in direct_packs:
                value = info_hash(release.get("info_hash"))
                if value.strip("0") and value in inventory:
                    canonical = info_hash(inventory[value].get("hash")) or value
                    visible = nums - excluded(release)
                    if packs.setdefault(canonical, visible) != visible:
                        ambiguous.add(canonical)
            self.store.observe_packs(sub, {k: v for k, v in packs.items() if k not in ambiguous})
        owners = {}
        for value, selected in selected_by_hash.items():
            for n in selected:
                owners.setdefault(n, set()).add(value)
        # An explicitly verified pack may disappear from the site's listings.
        # Keep it in the same guard used by pending retries and automatic swaps.
        for row in self.store.rows("SELECT n,hash FROM manual_episodes WHERE media_id=? AND season=?",
                                   (sub["media_id"], sub["season"])):
            owners.setdefault(row["n"], set()).add(row["hash"])
        occupied = set(owners)

        for job in pending_singles:
            if not self.active(sub):
                return
            if len(temporary_errors) >= 2:
                break
            # A pack may have been added between reserving the single and retrying.
            # Still allow acknowledgement of the exact task if qB already has it.
            if (job["label"].isdecimal() and owners.get(int(job["label"]), set()) - {job["hash"]}
                    and job["hash"] not in present):
                waiting += 1
                continue
            dispatch(job)
        known = self.store.covered(sub)
        if retry_numbers:
            candidates = [(nums, release) for nums, release in candidates if usable(nums, release)]

        def needed(nums, release):
            return {n for n in nums if n >= start} - known - excluded(release)

        def check_pack(nums, release):
            rid = release["id"]
            if rid in unavailable:
                return False
            if rid not in prepared:
                try:
                    value = torrent_hash(release)
                    if value in present:
                        return False
                    prepared[rid] = (value, *pack_download.prepare(site, release, value, sub["season"], nums))
                except Problem as exc:
                    unavailable.add(rid)
                    errors.append(f"第 {format_episodes(nums)} 集合集暂不可用：{exc}")
                    return False
            return True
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
                    existing_singles = {next(iter(nums)) for nums, release in candidates if len(nums) == 1
                                        and info_hash(release.get("info_hash")) in present}
                    while lock_start in known or (lock_start in occupied and lock_start not in existing_singles):
                        lock_start += 1
                start_candidates = []
                for nums, release in candidates:
                    wanted = needed(nums, release)
                    if lock_start in wanted and (len(nums) == 1 or can_select):
                        start_candidates.append((nums, release))
                start_candidates.sort(key=lambda pair: (resolution_rank(pair[1]), len(pair[0]) > 1,
                                                        -len({n for n in pair[0] if n >= start} - known),
                                                        len(pair[0]), -seed_count(pair[1]), pair[1]["id"]))
                for nums, release in start_candidates:
                    if len(nums) > 1 and not check_pack(nums, release):
                        continue
                    locked = resolution_key(release)
                    self.store.lock_resolution(sub["id"], locked)
                    sub["locked_resolution"] = locked
                    break
                else:
                    waiting_for_start = True
                    candidates = []
            if not waiting_for_start:
                candidates = [(nums, release) for nums, release in candidates
                              if resolution_key(release) == locked]
        preferred = sub.get("preferred_group", "")
        if not preferred:
            for old in self.store.rows("SELECT j.release_name" + owned + " ORDER BY j.id", owner_id):
                preferred = release_group(old)
                if preferred:
                    break
        if not preferred:
            # Prefer the group that can currently cover the most wanted episodes.
            groups = {}
            for nums, release in candidates:
                group = release_group(release)
                wanted = needed(nums, release)
                if group and wanted and release["id"] not in unavailable:
                    entry = groups.setdefault(group.casefold(), {"name": group, "episodes": set(), "seeds": 0})
                    entry["episodes"].update(wanted)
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
        submitted = self.store.rows("SELECT j.*" + owned + """
                                    AND j.state='sent' AND j.replacement_json='' AND j.pack_json='' ORDER BY j.id""", owner_id)
        for job in submitted:
            if not self.active(sub):
                return
            nums = self.store.rows("SELECT n FROM episodes WHERE job_id=?", (job["id"],))
            if len(nums) != 1:
                continue
            replacing_now = False
            try:
                current = qb.find(job["hash"])
                if (current and not job.get("name_checked") and current.get("progress") == 1
                        and hasattr(qb, "standardize_video")):
                    proof = guard.ownership(self.store, job, sub, qb, speed_history(job))
                    guard.verify_task(job, proof, current)
                    remember_names(self.store, qb, job)
                    warning = qb.standardize_video(job["hash"], job["title"], job["season"], job["label"],
                                                   verify=lambda row: guard.verify_task(job, proof, row))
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
                    if (job.get("selection_note") and
                            (progress == 1 or (current.get("state") in ("downloading", "forcedDL") and
                                               type(current.get("dlspeed")) is int and current["dlspeed"] > 0))):
                        outcomes[job["id"]] = (job, None, True)
                    if str(job.get("selection_note") or "").startswith("下载持续偏慢，暂无"):
                        self.replacement_note(job["id"], "")
                    continue
                replacing_now = True
                count, last_switch, tried = switch_history(job)
                if count >= MAX_SWITCHES:
                    self.replacement_note(job["id"], "本集自动换源已达两次上限，请手动检查下载任务")
                    outcomes[job["id"]] = (job, "已到自动换源次数上限，请手动检查下载任务", True)
                    continue
                if last_switch and time.time() - last_switch < SWITCH_COOLDOWN:
                    continue
                proof = guard.ownership(self.store, job, sub, qb, speed_history(job))
                guard.verify_task(job, proof, current)
                reason = "slow" if slow else "no_seeds"
                episode = nums[0]["n"]
                # A manually added pack can already include this episode. Never add a third copy.
                if owners.get(episode, set()) - {job["hash"]}:
                    self.replacement_note(job["id"], "下载器已有其他任务包含此集；为避免重复，未自动更换")
                    outcomes[job["id"]] = (job, "其他任务已包含本集，请核对下载任务", True)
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
                options = [release for release in options if info_hash(release.get("info_hash")) not in tried
                           and usable({episode}, release)]
                if slow:
                    current_counts = [seed_count(release) for covered, release in observed_releases
                                      if episode in covered and (release.get("id") == job["torrent_id"]
                                      or info_hash(release.get("info_hash")) == job["hash"])]
                    current_counts = [value for value in current_counts if value is not None]
                    if current_counts:
                        minimum = max(3, 2 * max(current_counts))
                        options = [release for release in options if seed_count(release) >= minimum]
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
                        resume(job)
                        fresh = self.store.rows("SELECT * FROM jobs WHERE id=?", (job["id"],))[0]
                        if fresh["state"] == "pending" and self.active(sub):
                            dispatch(fresh)
                        break
            except guard.UnsafeReplacement as exc:
                self.replacement_note(job["id"], str(exc))
                if replacing_now and job["id"] not in outcomes:
                    outcomes[job["id"]] = (job, "安全核验未通过，请检查下载任务和文件", True)
            except Problem as exc:
                self.replacement_note(job["id"], f"自动重选暂未完成：{exc}；下次检查继续")
                if replacing_now and job["id"] not in outcomes:
                    outcomes[job["id"]] = (job, "多次未能完成换源，请检查下载记录", False)
        # Keep the preferred group when seed availability is comparable; otherwise
        # favor the better seeded option without claiming it guarantees speed.
        peak_seeds = {}
        for nums, release in candidates:
            for n in needed(nums, release):
                peak_seeds[n] = max(peak_seeds.get(n, 0), seed_count(release))
        def candidate_rank(pair):
            nums, release = pair
            wanted = needed(nums, release)
            seeds = seed_count(release)
            best = max((peak_seeds.get(n, 0) for n in wanted), default=0)
            same_group = preferred and release_group(release).casefold() == preferred.casefold()
            comparable = same_group and 2 * seeds >= best
            # Prefer independent singles, then cover remaining holes with the fewest large packs.
            return (len(nums) > 1, min(wanted, default=0), 0 if comparable else 1,
                    -len(wanted), len(nums), -seeds, release["id"])
        candidates.sort(key=candidate_rank)
        foreign_blocked = {n for n in occupied if n >= start} - known
        for nums, release in candidates:
            if not self.active(sub):
                return
            if len(temporary_errors) >= 2:
                break
            wanted = needed(nums, release)
            if not wanted:
                continue
            if len(nums) > 1:
                if not can_select:
                    errors.append("下载器不支持合集选集，等待单集版本")
                    continue
                wanted -= occupied
                if not wanted or not check_pack(nums, release):
                    continue
                value, data, entries = prepared.pop(release["id"])
                if qb.find(value):
                    errors.append(f"下载器已有该合集，未改动原有选择，待核对第 {format_episodes(wanted)} 集")
                    continue
                try:
                    pack_download.reserve(self.store, sub, release, value, entries, wanted, qb)
                except Problem as exc:
                    errors.append(str(exc))
                    continue
                known.update(wanted)
                dispatch_pack(value, data, release["id"])
                continue
            hash_value = torrent_hash(release)
            if owners.get(next(iter(wanted)), set()) - {hash_value}:
                continue
            job = self.store.reserve(sub, release, nums, hash_value, format_episodes(nums))
            if job:
                dispatch(job)
                if job["torrent_id"] not in unavailable:
                    known.update(nums)
        parts = [f"已确认 {completed} 个下载任务" if completed else "没有待提交的新集"]
        if waiting:
            parts.append(f"{waiting} 个任务等待下载器确认")
        if unknown:
            parts.append(f"{unknown} 个版本的季集不匹配或不明确")
        foreign_blocked -= known
        if foreign_blocked:
            parts.append(f"下载器已有任务可能包含第 {format_episodes(foreign_blocked)} 集，已避免重复")
        highest = max((max(nums) for nums, _ in observed_releases), default=0)
        gaps = set(range(start, highest + 1)) - known - occupied
        if gaps:
            shown = format_episodes(sorted(gaps)[:40]) if len(gaps) > 40 else format_episodes(gaps)
            more = f" 等 {len(gaps)}" if len(gaps) > 40 else ""
            parts.append(f"第 {shown}{more} 集未提交，下次检查继续匹配")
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
        if not completed and related_diagnostics:
            unique = []
            for media_id, reason in related_diagnostics:
                item = f"{media_id}：{reason}"
                if item not in unique:
                    unique.append(item)
            if unique:
                shown = "；".join(unique[:3])
                more = f"；另有 {len(unique) - 3} 个目录" if len(unique) > 3 else ""
                parts.append(f"关联目录核对：{shown}{more}")
        quality_warning = ""
        if waiting_for_start:
            parts.append(f"等待第 {lock_start} 集有做种的版本，以锁定本季清晰度")
        elif consistent:
            alternatives = {}
            matching = set()
            for nums, release in quality_candidates:
                wanted = needed(nums, release)
                if not wanted:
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
