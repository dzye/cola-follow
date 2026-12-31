"""Opt-in, read-only seed observer. Persist only the admin projection."""

import json
import logging
import os
import threading
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from . import runs, seed_issues, seed_sources
from .common import now, station_key
from .legacy.clients import QB, decode
from .legacy_files import inspect_files
from .legacy_snapshot import FILE, private, require

ENV = "COLA2_SEED_SYNC_FILE"
TITLE = "站方保种同步"


class Binding(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    site: Literal["cola", "dc", "bao", "nova", "lemon", "luna", "retro", "bp"]
    release: int = Field(gt=0)
    hash: str = Field(pattern="^[a-f0-9]{40}([a-f0-9]{24})?$")
    added_on: int = Field(gt=0)
    instance: str
    reference: int | None = Field(default=None, gt=0)
    match: Literal["hash", "manual"] = "manual"
    minimum: int | None = Field(default=None, gt=0)
    disabled: bool = False


def download_snapshot(cfg, bindings):
    qb = QB(cfg)
    found = qb.find_many([b.hash for b in bindings])
    tasks = []
    for b in bindings:
        row = found.get(b.hash)
        if not row or row["added_on"] != b.added_on or row["hash"] != b.hash:
            continue
        t = {
            k: row[k]
            for k in (
                "hash",
                "added_on",
                "state",
                "progress",
                "save_path",
                "seeding_time",
            )
        }
        t["files"] = [{k: f[k] for k in FILE} for f in qb.files(b.hash)]
        t["evidence"] = inspect_files(t, dict(cfg, media_root=cfg["audit_root"]))
        try:
            t["trackers"] = seed_issues.summarize(
                decode(qb.call("torrents/trackers?hash=" + b.hash), "qBittorrent")
            )
        except Exception:
            t["trackers"] = []
        tasks.append(t)
    require(tasks)
    return dict(instance=cfg["instance"], observed=now(), tasks=tasks)


def refresh(config, shared=None):
    bindings = [Binding.model_validate(r) for r in config["bindings"]]
    cfg = config["qb"]
    require(
        0 < len(bindings) <= 100
        and len({b.hash for b in bindings}) == len(bindings)
        and len({(b.site, b.release) for b in bindings}) == len(bindings)
        and all(b.instance == cfg["instance"] for b in bindings)
    )
    snap = download_snapshot(cfg, bindings)
    tasks = {t["hash"]: t for t in snap["tasks"]}
    accounts = []
    receipts = {}
    details = []
    matched = 0
    for site in sorted({b.site for b in bindings}):
        group = [b for b in bindings if b.site == site]
        try:
            ids = {b.release for b in group}
            if shared:
                records = shared(site, ids)
            else:
                records = seed_sources.read_site(site, config["cookies"][site], ids)
        except Exception:
            records = None
        count = 0
        observed = now()
        for b in group:
            if b.hash not in tasks:
                continue
            data = (records or {}).get(b.release)
            a = dict(
                site=site,
                release=b.release,
                reference=b.reference,
                observed=observed,
                match=b.match if data else "none",
                rule="unknown",
            )
            if data:
                a.update(data)
                if b.match == "hash":
                    key = station_key(b.instance, b.hash, b.added_on, b.site, b.release)
                    receipts[key] = dict(
                        at=observed,
                        active=data.get("seeding"),
                        partial=data.get("rule") == "partial",
                        seconds=data.get("seconds"),
                    )
                count += 1
                if (
                    b.minimum
                    and data.get("completed")
                    and not data.get("rule")
                    and not data.get("hr")
                ):
                    a.update(rule="minimum", minimum=b.minimum)
                if b.disabled and a["rule"] == "unknown" and not a.get("hr"):
                    a["rule"] = "disabled"
            accounts.append(
                dict(instance=b.instance, hash=b.hash, added_on=b.added_on, account=a)
            )
        matched += count
        details.append(
            f"{site} {count}/{len(group)}"
            + (
                "（登录或响应异常）"
                if records is None
                else "（待处理清单无对应项，单种时长未知）"
                if site == "retro" and not count
                else ""
            )
        )
    result = seed_issues.report(snap, accounts)
    result["receipts"] = receipts
    problems = sum(i["problem"] for i in result["items"])
    summary = (
        f"站方匹配 {matched}/{len(bindings)} · 下载器 {len(tasks)}/{len(bindings)} · Tracker 异常或未知 {problems} · "
        + "，".join(details)
    )
    status = (
        "failed"
        if not matched
        else "partial"
        if matched < len(bindings) or problems
        else "success"
    )
    return result, status, summary


def tick(store, receiver=None):
    path = os.getenv(ENV)
    if not path:
        return
    with store.transaction(True) as db:
        row = db.execute("SELECT * FROM seed_sync").fetchone()
        if (row["due"] or 0) > now():
            return
        rid = runs.begin(db, None, "seed_sync", "seed_sync", TITLE, "scheduled")
        db.execute(
            "UPDATE seed_sync SET due=?,summary='正在同步'",
            (now() + row["minutes"] * 60,),
        )
    minutes = row["minutes"]
    result = None
    try:
        config = json.loads(private(Path(path)))
        interval = config.get("minutes", 360)
        require(type(interval) is int and 30 <= interval <= 1440)
        minutes = interval
        shared = None
        if receiver and receiver.path:

            def shared(site, ids):
                return receiver.account(store, site, ids)
        elif config.get("session_source") == "paired":
            raise ValueError("receiver required")
        result, status, summary = refresh(config, shared)
    except Exception:
        status, summary = "failed", "同步失败，请检查私有配置、任务绑定和下载器连接"
    with store.transaction(True) as db:
        runs.finish(db, rid, status, summary)
        db.execute(
            "UPDATE seed_sync SET due=?,checked=?,minutes=?,summary=?,report=?",
            (
                now() + minutes * 60,
                now(),
                minutes,
                summary,
                json.dumps(result) if result else None,
            ),
        )


def start(store, receiver):
    if not os.getenv(ENV):
        return None
    with store.transaction(True) as db:
        db.execute(
            "UPDATE seed_sync SET summary='上次同步中断，等待下次执行' WHERE summary='正在同步'"
        )
    stop = threading.Event()

    def loop():
        if receiver.path:
            receiver.sync(store)
        while not stop.is_set():
            try:
                tick(store, receiver)
            except Exception:
                logging.getLogger(__name__).warning("保种同步调度异常")
            stop.wait(30)

    worker = threading.Thread(target=loop, name="cola2-seed-sync", daemon=True)
    worker.start()

    def end():
        stop.set()
        worker.join()

    return end
