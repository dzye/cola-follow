"""Reconcile only finished, selected files. Discovery never changes qB state."""
import json
from pathlib import PurePosixPath
import re

from ..clients import Problem, info_hash
from ..replacement import downloader
from ..tracker import download_status
from .media import EP, VIDEO
from .match import metadata

SUBS = """
SELECT j.*,s.media_json,c.owner_tag FROM jobs j JOIN cleanup_files c ON c.job_id=j.id
JOIN subscriptions s ON s.id=c.subscription_id
WHERE j.state='sent' AND j.replacement_json='' AND j.prepare_new=0 AND s.removed=0
AND c.requested IS NULL AND (j.name_checked OR j.pack_json!='')
AND NOT EXISTS (SELECT 1 FROM subscription_moves m WHERE m.subscription_id=s.id)
AND EXISTS (SELECT 1 FROM episodes e WHERE e.job_id=j.id)"""


def jobs(store, qb, cfg, inventory):
    managed = set()
    meta = {r["job"]: r for r in store.rows("SELECT * FROM subtitle_meta")}
    owner = downloader(qb)
    for j in store.rows(SUBS) + store.rows("SELECT * FROM manual_downloads WHERE state='sent'"):
        value = j["hash"]
        managed.add(value)
        if j.get("source_kind") in ("music", "private"):
            continue
        row = inventory.get(value)
        if not row or row.get("save_path") != (j["actual_path"] or j["save_path"]):
            continue
        if "pack_json" in j:
            proof = json.loads(j["speed_json"] or "{}").get("owner") or {}
            if (proof.get("hash") != value or proof.get("added") != row.get("added_on")
                    or proof.get("downloader") != owner):
                continue
            j["tag"] = proof.get("tag")
            j["job"] = str(j["id"])
            j["media"] = json.loads(j["media_json"])
            j["category"] = "anime" if j["media"].get("category") == "anime" else "tv"
        else:
            if j["downloader"] != owner:
                continue
            j.update(job=f"movie-{j['id']}", category="movie")
        if not j["tag"] or j["tag"] not in [t.strip() for t in row.get("tags", "").split(",")]:
            continue
        m = meta.get(j["job"])
        if m and m["hash"] == value:
            j["originals"] = json.loads(m["originals"])
            if j["category"] == "movie":
                j.update(media=json.loads(m["media"]), opt=m["enabled"])
        yield j, row
    if not cfg["external"]:
        return
    for key, row in inventory.items():
        value = info_hash(row.get("hash"))
        if not value or value != key or any(row.get(k) in managed for k in ("hash", "infohash_v1", "infohash_v2")):
            continue
        tags = [t.strip() for t in row.get("tags", "").split(",")]
        if (any(t.startswith(("colafollow-", "cola-")) for t in tags) or
                cfg["tag"] and cfg["tag"] not in tags or
                cfg["category"] and row.get("category") != cfg["category"]):
            continue
        yield dict(hash=value, job="qb-"+value, category="external", release_name=row.get("name", "")), row


def videos(job, row, entries, owner):
    pack = json.loads(job.get("pack_json") or "null")
    for f in entries:
        name = f.get("name", "")
        p = PurePosixPath(name)
        if (p.is_absolute() or ".." in p.parts or "\\" in name or p.suffix.lower() not in VIDEO or
                any(part.startswith(".") for part in p.parts) or re.search(r"(?i)\bsample\b", name) or
                type(f.get("index")) is not int or type(f.get("size")) is not int or f["size"] <= 0 or
                f.get("priority") not in (1, 4, 6, 7) or f.get("progress") != 1):
            continue
        if pack and any(f[k] != pack[k] for k in ("index", "name", "size")):
            continue
        if not pack and job["category"] in ("tv", "anime") and not str(job["label"]).isdigit() and not EP.search(name):
            continue
        original = job.get("originals", {}).get(str(f["index"]), (pack or {}).get("original", name))
        video = metadata(name, dict(job, original=PurePosixPath(original).stem))
        if job["category"] in ("tv", "anime") and (job["season"] != video["season"] or
                str(job["label"]).isdigit() and int(job["label"]) != video["episode"]):
            continue
        category = job["category"]
        if category == "external":
            category = "tv" if video["episode"] else "movie"
        if re.search("纪录片|记录片|documentary", row["save_path"] + name, re.I):
            category = "documentary"
        if re.search("动漫|anime", row["save_path"], re.I):
            category = "anime"
        if job["category"] == "external" and not video["episode"]:
            video["english"] = video["title"]
        path = str(PurePosixPath(row["save_path"]) / p)
        reserved = [str(PurePosixPath(e["name"]).name).casefold() for e in entries
                    if PurePosixPath(e["name"]).parent == p.parent and PurePosixPath(e["name"]).suffix.lower()
                    in (".srt", ".ass", ".ssa", ".vtt")]
        yield dict(job=job["job"], hash=job["hash"], owner=owner, added=row.get("added_on"),
                   index=f["index"], size=f["size"], video=video, path=path, category=category,
                   base=row["save_path"], reserved=reserved, relative=name)


def discover(store, qb, cfg, requested=None):
    owner = downloader(qb)
    inventory = qb.find_many()
    cache = {}
    known = set()
    if requested is None:
        known = {(r["job"], r["hash"], r["added"]) for r in store.rows("""
            SELECT job,hash,json_extract(detail,'$.added') AS added FROM subtitle_tasks
            WHERE json_extract(detail,'$.owner')=? AND state!='stale'""", (owner,))}
    for job, row in jobs(store, qb, cfg, inventory):
        if requested is not None and job["job"] not in requested:
            continue
        if requested is None and job["category"] != "external" and (
                job["created"] < cfg["since"] or job.get("opt") == 0):
            continue
        if job.get("category") in ("tv", "anime") and (job.get("pack_json") or str(job["label"]).isdigit()):
            if (job["job"], job["hash"], row.get("added_on")) in known:
                continue
        if download_status(row)["kind"] != "complete" and not (
                job.get("pack_json") and download_status(row)["kind"] in ("downloading", "stopped", "stalled", "no_seeds")):
            continue
        value = job["hash"]
        if value not in cache:
            cache[value] = qb.files(value)
        for detail in videos(job, row, cache[value], owner):
            if requested is not None or job.get('opt') == 1 or cfg[detail["category"]]:
                yield detail


def verify(store, qb, cfg, d):
    for current in discover(store, qb, cfg, {d["job"]}):
        if all(current[k] == d[k] for k in ("hash", "owner", "added", "index", "size", "path")):
            return current
    raise Problem("任务归属、文件或下载状态已变化，暂停处理", "stale")
