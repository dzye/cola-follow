"""One confirmed version per request. No episode reservations or automatic POST retries."""
import json
import re
import secrets
import threading
import time
from pathlib import PurePosixPath

from . import pack_meta, source_delivery, source_movie
from .clients import Problem, info_hash, valid_path
from .metainfo import verify_torrent
from .notifications import settings
from .replacement import downloader
from .subtitles.config import load as subtitle_settings

PENDING = "正在核对 qBittorrent 是否已接收任务，请勿重复提交。"
DUPLICATE = "相同资源已在下载记录中，请查看原任务。"
ANOTHER = "这部电影已有其他版本。确认下载所选版本并保留原任务吗？"


def _check_detail(detail, media_id, version):
    if (not isinstance(detail, dict) or detail.get("id") != version["id"]
            or detail.get("media_id") != media_id or detail.get("release_scope", False) is not None
            or detail.get("revision") != version["revision"]
            or not version["release_name"] or not isinstance(detail.get("release_name"), str)
            or " ".join(detail["release_name"].split()) != version["release_name"]
            or str(detail.get("size_bytes")) != str(version["size_bytes"])
            or detail.get("status") != "approved" or detail.get("publication_stage") != "published"
            or not detail.get("published_at") or detail.get("publication_sync") in ("pending", "failed")):
        raise Problem("电影资源已变更或暂不可用，请重新查询版本。")
    if detail.get("download_allowed") is not True:
        raise Problem("当前账号无法下载这个版本，请重新选择资源。")
    value = info_hash(detail.get("info_hash"))
    size = str(detail.get("size_bytes"))
    if not value or not re.fullmatch("[0-9]{1,19}", size) or not 0 < int(size) < 2**63:
        raise Problem("无法核实资源哈希或大小，请重新选择版本。")
    return value, int(size)


def _destination(raw):
    if not isinstance(raw, str) or "\\" in raw:
        raise Problem("请填写 qBittorrent 中的电影保存目录。")
    path = valid_path(raw)
    if path == "/" or path != str(PurePosixPath(path)) or any(len(p.encode()) > 255 for p in path.split("/")):
        raise Problem("请为电影选择独立的保存目录，并检查目录名长度。")
    return path


def _notify_available(db):
    cfg = settings(db)
    return cfg["enabled"] and "complete" in cfg["events"]


def _with_folder(path, folder):
    if not folder or PurePosixPath(path).name == folder:
        return path
    return _destination(path + "/" + folder)


def _check_empty(qb, path, *, required):
    entries = qb.directory_entries(path)
    if entries is None and required:
        raise Problem("无法确认空目录，多站下载需要 qBittorrent 5 或更高版本")
    if entries:
        raise Problem("保存目录已有文件，请为此版本选择空目录。")


class MovieDownloads:
    def __init__(self, store, qb_factory, catalog):
        self.store, self.qb_factory, self.catalog = store, qb_factory, catalog
        self.lock = threading.Lock()
        self.submitting = set()
        self.layout_lock = threading.Lock()

    def versions(self, site, config, data):
        result = self.catalog.versions(site, data)
        key = downloader(self.qb_factory(config))
        with self.store.db() as db:
            ids = {r[0] for r in db.execute("""SELECT torrent_id FROM manual_downloads
                    WHERE downloader=? AND media_id=? AND state!='failed'""", (key, data["media_id"]))}
            enabled = _notify_available(db)
        subs = subtitle_settings(self.store)
        return {**result, "subtitle_available": subs["enabled"], "subtitle_default": subs["movie"], "items": [dict(v, downloaded=v["id"] in ids) for v in result["items"]],
                "other_versions": bool(ids), "notify_available": enabled}

    @staticmethod
    def _check_existing(db, key, media_id, value, path, allow_another, notify, *, kind=""):
        if db.execute("""SELECT 1 FROM manual_downloads WHERE downloader=? AND hash=? AND state!='failed'
                         UNION ALL SELECT 1 FROM jobs WHERE hash=? AND (state='pending' OR multi=1)
                         UNION ALL SELECT 1 FROM seed_jobs WHERE hash=? AND state IN ('pending','removing')""",
                      (key, value, value, value)).fetchone():
            raise Problem(DUPLICATE, status=409)
        if db.execute("""SELECT 1 FROM manual_downloads WHERE downloader=? AND state!='failed'
                        AND (save_path=? OR actual_path=?) UNION ALL
                        SELECT 1 FROM subscriptions WHERE removed=0 AND save_path=?""",
                      (key, path, path, path)).fetchone():
            raise Problem("保存目录已被其他任务使用，请为这个版本选择独立目录。")
        if kind:
            source_delivery.check_duplicate(db, value)
        if notify and not _notify_available(db):
            raise Problem("微信下载完成提醒未启用，请检查通知设置或取消勾选。")
        return not allow_another and db.execute("""SELECT 1 FROM manual_downloads
                WHERE downloader=? AND media_id=? AND state!='failed'""", (key, media_id)).fetchone() is not None

    def submit(self, site, config, data):
        mid, tid, revision = data.get("media_id"), data.get("torrent_id"), data.get("revision")
        notify, another = data.get("notify", False), data.get("allow_another", False)
        if (not isinstance(mid, str) or not 0 < len(mid) <= 512 or type(tid) is not int or tid <= 0
                or type(revision) is not int or type(notify) is not bool or type(another) is not bool):
            raise Problem("请选择有效的电影和资源版本。")
        path = _destination(data.get("save_path"))
        movie, version = self.catalog.selection(mid, tid)
        if version["revision"] != revision:
            raise Problem("资源版本已更新，请重新选择。")
        # Concurrent clicks should not even spend two signed-link requests.
        with self.lock:
            if mid in self.submitting:
                raise Problem("这部电影正在提交，请在下载记录中核对。", status=409)
            self.submitting.add(mid)
        try:
            choice = data.get("subtitle")
            if choice is not None and type(choice) is not bool:
                raise Problem("字幕选项无效")
            return self._submit(site, config, movie, version, path, notify, another, choice)
        finally:
            with self.lock:
                self.submitting.remove(mid)

    def submit_source(self, config, pick, raw, path, *, notify=False, subtitle=None, another=False):
        if (type(notify) is not bool or type(another) is not bool or (subtitle is not None and type(subtitle) is not bool)
                or not re.fullmatch(r"[1-9][0-9]{0,18}", str(pick.get("id", "")))
                or int(pick["id"]) >= 2**63):
            raise Problem("多站下载选项或资源编号无效")
        kind = pick["kind"]
        if kind != "movie":
            notify = subtitle = False
        path = _destination(path)
        movie, version, layout, paths, folder = source_movie.prepare(pick, raw)
        path = _with_folder(path, folder)
        audit = pick["audit"]
        return self._queue(config, movie, version, path, notify, another, subtitle, audit["hash"], audit["size"],
                           lambda: raw, source_site=pick["site"], kind=kind, layout=layout, paths=paths)

    def _submit(self, site, config, movie, version, path, notify, another, choice=None):
        mid, tid = movie["media_id"], version["id"]
        value, size = _check_detail(site.detail(tid), mid, version)
        # A saved library root is never an exclusive movie destination.
        if path in {config.get("save_path"), *(item["path"] for item in self.store.directories())}:
            path = _with_folder(path, version["folder"])
        return self._queue(config, movie, version, path, notify, another, choice, value, size, lambda: site.torrent(tid))

    def _queue(self, config, movie, version, path, notify, another, choice, value, size, fetch, *,
               source_site="cola", kind="", layout="", paths=()):
        mid, tid = movie["media_id"], version["id"]
        qb = self.qb_factory(config)
        key = downloader(qb)
        args = key, mid, value, path, another, notify
        with self.store.db() as db:
            if self._check_existing(db, *args, kind=kind):
                return {"confirm": True, "message": ANOTHER}
        if qb.find(value) is not None:
            raise Problem("qBittorrent 中已有相同资源，原任务保持不变。", status=409)
        # A custom COLAPT path may be a populated parent. Only the signed
        # torrent tells us whether the user-selected path is the final one.
        resolve_folder = not kind and PurePosixPath(path).name not in (version["folder"], version["version_folder"])
        if not resolve_folder:
            _check_empty(qb, path, required=bool(kind))
        if kind:
            source_movie.check_destination(qb, path, value, paths)
        torrent = fetch()
        verify_torrent(torrent, value)
        if resolve_folder:
            info = pack_meta._decode(torrent)[b"info"]
            if b"length" in info and b"files" in info:
                raise Problem("种子文件结构冲突，无法确定作品目录。")
            if b"length" in info:
                path = _with_folder(path, version["folder"])
                args = key, mid, value, path, another, notify
            _check_empty(qb, path, required=False)
        # Recheck after network I/O. Only the winner of this transaction may POST.
        if qb.find(value) is not None:
            raise Problem("qBittorrent 中已有相同资源，原任务保持不变。", status=409)
        now = time.time()
        tag = "colafollow-" + secrets.token_hex(16)
        with self.store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            if self.store.config() != config:
                raise Problem("连接设置已更改，请重新搜索。")
            if self._check_existing(db, *args, kind=kind):
                return {"confirm": True, "message": ANOTHER}
            row_id = db.execute("""INSERT INTO manual_downloads
                (media_id,title,year,torrent_id,release_name,resolution,release_source,size_bytes,hash,save_path,
                 downloader,tag,notify,state,message,created,updated,source_site,source_kind,source_layout)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'pending',?,?,?,?,?,?)""",
                (mid, movie["title"], str(movie.get("year") or ""), tid, version["release_name"],
                 version["resolution"], version["source"], size, value, path, key, tag, notify, PENDING, now, now,
                 source_site, kind, layout)).lastrowid
            meta = {k: movie.get(k) for k in ("imdb_id", "original_title", "year", "tmdb_id")}
            db.execute("INSERT OR REPLACE INTO subtitle_meta(job,hash,media,enabled) VALUES(?,?,?,?)",
                       (f"movie-{row_id}", value, json.dumps(meta), choice))
        job = dict(id=row_id, tag=tag, created=now, hash=value, save_path=path, source_layout=layout)
        try:
            if kind:
                qb.add(torrent, path, tag=tag, keep_seeding=True)
            else:
                qb.add(torrent, path, tag=tag)
        except Problem:
            # Even a failed HTTP response may have followed a committed add.
            pass
        try:
            item = qb.find(value)
        except Problem:
            item = None
        return self._confirm(job, item, qb)

    def _confirm(self, job, item, qb):
        if not job.get("source_layout"):
            return self._finish(job, item, qb)
        # A slow POST can overlap the observer. Only the first observer may rename.
        with self.layout_lock:
            current = self.store.rows("SELECT state,message FROM manual_downloads WHERE id=? AND tag=?",
                                      (job["id"], job["tag"]))[0]
            if current["state"] != "pending":
                return dict(id=f"movie-{job['id']}", **current)
            return self._finish(job, item, qb)

    def _finish(self, job, item, qb):
        result = {"id": "movie-" + str(job["id"]), "state": "pending", "message": PENDING}
        actual = ""
        if item is None:
            if time.time() - job["created"] < 120:
                return result
            result.update(state="failed", message="未在 qBittorrent 中找到提交的任务，请核对后重新选择下载。")
        elif job["tag"] not in [t.strip() for t in str(item.get("tags") or "").split(",")]:
            result.update(state="failed", message="下载器已有同一资源，但任务标记不符，未接管原任务。")
        else:
            actual = item.get("save_path") or ""
            result.update(state="sent", message="已提交给 qBittorrent。")
            if job.get("source_layout"):
                try:
                    source_movie.rename(self.store, qb, job, item)
                    result["message"] += "已统一正片文件名。"
                except Problem as exc:
                    result["message"] += f"统一命名未确认，请核对下载器。{exc}"
        self.store.write("""UPDATE manual_downloads SET state=?,message=?,actual_path=?,updated=?
                         WHERE id=? AND tag=? AND state='pending'""",
                         (result["state"], result["message"], actual, time.time(), job["id"], job["tag"]))
        return result

    def reconcile(self):
        """Resolve uncertain adds after a restart or timeout. Never issue another add."""
        rows = self.store.rows("""SELECT id,hash,tag,created,downloader,save_path,source_layout FROM manual_downloads
                                  WHERE state='pending' AND created<=?""", (time.time() - 10,))
        if not rows:
            return
        config = self.store.config()
        if not config:
            return
        qb = self.qb_factory(config)
        key = downloader(qb)
        pending = [row for row in rows if row["downloader"] == key]
        for i in range(0, len(pending), 80):
            batch = pending[i:i+80]
            items = qb.find_many([r["hash"] for r in batch])
            for job in batch:
                self._confirm(job, items.get(job["hash"]), qb)
