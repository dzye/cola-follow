import json
import math
import threading
import time
from pathlib import PurePosixPath

from .clients import Cola, Problem, QB, info_hash
from .episodes import coverage, format_episodes, linked_season, number, published_time
from .metainfo import verify_torrent


RESOLUTIONS = ("", "2160p", "1080p", "1080i", "720p", "576p", "576i", "480p", "480i")
UNKNOWN_RESOLUTION = "__unlabeled__"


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
        self.site_factory = site_factory
        self.qb_factory = qb_factory
        self.wake = threading.Event()
        self.status_lock = threading.Lock()
        self.running = False
        self.next_check = None
        self.details = {}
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
        detail = {k: full.get(k) for k in ("id", "media_id", "release_scope", "release_name",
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
            data = site.torrent(job["torrent_id"])
            verify_torrent(data, job["hash"])
            if not self.active(sub):
                return False
            self.store.write("UPDATE jobs SET tried=?,updated=? WHERE id=?", (time.time(), time.time(), job["id"]))
            qb.add(data, job["save_path"])
            was_tried = True
            existing = qb.find(job["hash"])
        if existing is None:
            return False
        flatten = getattr(qb, "flatten_files", None)
        layout_warning = flatten(job["hash"], job["title"], job["season"], job["label"]) if flatten else ""
        self.store.write("UPDATE jobs SET state=?,actual_path=?,layout_warning=?,updated=? WHERE id=?",
                         ("sent" if was_tried else "existing", existing.get("save_path") or "",
                          layout_warning, time.time(), job["id"]))
        return True

    def scan(self, sub, site, qb):
        media = json.loads(sub["media_json"])
        key = (sub["media_id"], sub["season"])
        completed, waiting, unknown, overlapping = 0, 0, 0, 0
        unavailable = set()
        errors, temporary_errors = [], []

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

        for job in self.store.rows("SELECT * FROM jobs WHERE media_id=? AND season=? AND state='pending' ORDER BY id", key):
            if not self.active(sub):
                return
            if len(temporary_errors) >= 2:
                break
            dispatch(job)

        candidates = []
        baseline = 0
        consistent = sub.get("resolution_mode", "legacy") == "consistent"
        preferences = [value for value in sub["resolution"].split(",") if value in RESOLUTIONS[1:]] if consistent else []
        for work, release in self.listings(site, media):
            if release.get("status") != "approved" or release.get("publication_stage") != "published":
                continue
            nums = coverage(release, work, sub["season"])
            if not nums:
                unknown += 1
                continue
            if sub["start_ep"] is None:
                stamp = published_time(release.get("published_at"))
                if stamp is None or stamp <= sub["created"]:
                    baseline = max(baseline, max(nums))
                    continue
            if release.get("download_allowed") is not True or release["id"] in unavailable:
                continue
            quality = release.get("resolution")
            if consistent and preferences and quality not in preferences:
                continue
            if not consistent and sub["resolution"] and quality != sub["resolution"]:
                continue
            candidates.append((nums, release))

        start = sub["start_ep"]
        if start is None:
            start = baseline + 1
            self.store.write("UPDATE subscriptions SET start_ep=? WHERE id=? AND start_ep IS NULL", (start, sub["id"]))

        known = self.store.covered(sub)
        quality_candidates = list(candidates)
        waiting_for_start = False
        if consistent:
            locked = sub.get("locked_resolution", "")
            if not locked:
                start_candidates = []
                for nums, release in candidates:
                    wanted = {n for n in nums if n >= start} - known
                    if start in wanted and wanted == nums:
                        start_candidates.append((nums, release))
                if start_candidates:
                    start_candidates.sort(key=lambda pair: (resolution_rank(pair[1]),
                                                            -(pair[1].get("seeders") or 0), pair[1]["id"]))
                    locked = resolution_key(start_candidates[0][1])
                    self.store.lock_resolution(sub["id"], locked)
                    sub["locked_resolution"] = locked
                else:
                    waiting_for_start = True
                    candidates = []
            if not waiting_for_start:
                candidates = [(nums, release) for nums, release in candidates
                              if resolution_key(release) == locked]
        # Prefer single episodes, then the most seeded edition, with stable ordering.
        candidates.sort(key=lambda pair: (len(pair[0]), min(pair[0]), -(pair[1].get("seeders") or 0), pair[1]["id"]))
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
                if detail["media_id"] != sub["media_id"]:
                    continue
                hash_value = info_hash(detail.get("info_hash"))
            if not hash_value:
                raise Problem("种子缺少可核对的哈希值，稍后重试")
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
        parts.extend(dict.fromkeys(errors))
        if temporary_errors:
            parts.append(f"{len(temporary_errors)} 个任务暂未获取种子，下次检查将自动重试（{temporary_errors[0]}）")
        quality_warning = ""
        if waiting_for_start:
            parts.append(f"等待第 {start} 集的可用版本，以锁定本季清晰度")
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
