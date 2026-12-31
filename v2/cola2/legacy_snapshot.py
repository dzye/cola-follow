"""Read only a frozen Cola copy and an explicitly supplied qB inventory."""

import hashlib
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from .common import digest, now
from .legacy.clients import QB
from .legacy_files import inspect_files

# Never copy settings, session material, tracker URLs, request bodies or free-form logs.
FIELDS = {
    "source_watches": "id spec active minutes verify next_check pending checked revision",
    "source_feeds": "site fingerprint seen checked next_poll",
    "subscriptions": "id media_id title season start_ep resolution save_path created active removed checked start_mode resolution_mode locked_resolution preferred_group multi source_free",
    "jobs": "id media_id season torrent_id title release_name label hash save_path actual_path state tried created updated multi source_site source_kind",
    "episodes": "media_id season n job_id",
    "manual_downloads": "id media_id title year torrent_id release_name resolution size_bytes hash save_path actual_path downloader tag state created updated completed source_site source_kind",
    "seed_jobs": "id site rid hash downloader mapping tag path size created added days state",
    "manual_episodes": "media_id season n hash",
    "observed_packs": "media_id season hash numbers",
    "episode_retries": "job_id subscription_id n disposition created",
    "source_pending": "hash subscription_id tag downloader manual armed manifest",
    "pack_pending": "hash subscription_id tag downloader armed manifest",
    "subscription_moves": "subscription_id save_path state total done",
    "cleanup_files": "job_id subscription_id included pinned extend_until owner_tag source_name downloader registered_hash legacy requested deleted freed_bytes pending_tag",
    "cleanup_rules": "subscription_id days keep seed_hours revision",
    "source_health": "hash subscription_id hr previous transferred finished streak switched_at since sampled bytes",
}
OPTIONAL = {
    "start_mode": "legacy",
    "resolution_mode": "legacy",
    "locked_resolution": "",
    "preferred_group": "",
    "multi": 0,
    "source_free": None,
    "source_site": "",
    "source_kind": "",
    "pending_tag": "",
}
TASK = "hash infohash_v1 infohash_v2 save_path tags state progress added_on seeding_time uploaded downloaded auto_tmm".split()
FILE = "index name size priority progress".split()
HASH = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def require(condition, message="迁移证据格式或关联异常"):
    if not condition:
        raise ValueError(message)


def private(path):
    require(
        path.is_absolute()
        and path.resolve() == path
        and path.is_file()
        and path.stat().st_nlink == 1
        and not path.stat().st_mode & 0o077,
        "请提供私有的绝对文件路径",
    )
    return path.read_bytes()


def frozen(path: Path):
    raw = private(path)
    require(
        not any(
            Path(str(path) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")
        ),
        "仅接受已关闭的完整备份",
    )
    with closing(sqlite3.connect(":memory:")) as db:
        # SQLite deserialize cannot open a WAL database in memory. Open the
        # immutable backup read-only instead, then validate its fingerprint again.
        with closing(
            sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
        ) as src:
            src.backup(db)
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        require(
            db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
            and not db.execute("PRAGMA foreign_key_check").fetchone(),
            "旧库完整性检查失败",
        )
        tables = {
            t
            for (t,) in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND sql NOT LIKE 'CREATE VIRTUAL%'"
            )
        }
        require(
            set(FIELDS) - tables <= {"source_health", "source_watches", "source_feeds"},
            "旧库版本不受支持",
        )
        profiles = {}
        if "settings" in tables:
            plan = db.execute(
                "SELECT value FROM settings WHERE key='source_plan'"
            ).fetchone()
            if plan:
                profiles = json.loads(plan[0]).get("profiles", {})
        rows = {}
        for table, fields in FIELDS.items():
            rows[table] = []
            if table not in tables:
                continue
            names = fields.split()
            cols = {r[1] for r in db.execute(f"pragma table_info({table})")}
            require(set(names) - cols <= OPTIONAL.keys(), "旧库字段不完整")
            extras = ["pack_json", "replacement_json"] if table == "jobs" else []
            if table == "subscriptions":
                extras = ["media_json"]
            pick = [n for n in names + extras if n in cols]
            for values in db.execute(
                f"SELECT {','.join(pick)} FROM {table} ORDER BY rowid"
            ):
                row = dict(zip(pick, values))
                for n in set(names) - cols:
                    row[n] = OPTIONAL[n]
                if table == "subscriptions":
                    media = json.loads(row.pop("media_json") or "{}")
                    row["media"] = {
                        k: media[k]
                        for k in ("year", "source_query", "category")
                        if isinstance(media.get(k), (str, int))
                    }
                    order = profiles.get(str(row["id"]), [])
                    require(
                        isinstance(order, list)
                        and all(
                            isinstance(k, str)
                            and re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", k)
                            for k in order
                        ),
                        "旧站序无法识别",
                    )
                    row["order"] = order
                if table == "jobs":
                    pack = json.loads(row.pop("pack_json", "") or "{}")
                    require(isinstance(pack, dict))
                    row["pack"] = (
                        {k: pack.get(k) for k in ("index", "size", "episode", "name")}
                        if pack
                        else {}
                    )
                    row["replacing"] = bool(row.pop("replacement_json", None))
                rows[table].append(row)
    require(raw == private(path), "旧库副本发生变化")
    return hashlib.sha256(raw).hexdigest(), rows


def aliases(t):
    return {
        h.lower()
        for k in ("hash", "infohash_v1", "infohash_v2")
        if (h := t.get(k)) and HASH.fullmatch(h.lower()) and int(h, 16)
    }


def capture(config):
    """Use only login/version and read APIs. No discovery of old credentials."""
    qb = QB(config)
    tasks = []
    for t in {r["hash"]: r for r in qb.find_many().values()}.values():
        tasks.append(
            {**{k: t[k] for k in TASK if k in t}, "files": qb.files(t["hash"])}
        )
    mapping = dict(
        config, media_root=config.get("audit_root", config.get("media_root"))
    )
    for task in tasks:
        task["files"] = [{k: f[k] for k in FILE} for f in task["files"]]
        task["evidence"] = inspect_files(task, mapping)
    base = [qb.base, qb.user]
    return dict(
        instance=config["instance"],
        observed=now(),
        tasks=tasks,
        downloader=digest(encode(base)),
        cleanup=digest(
            encode(base + [config.get("qb_root"), config.get("media_root")])
        ),
    )


def inventory(snapshot):
    require(
        re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", snapshot["instance"])
        and 0 < snapshot["observed"] <= now() + 60
    )
    index = {}
    for raw in snapshot["tasks"]:
        t = {k: raw[k] for k in TASK if k in raw}
        if "evidence" in raw:
            t["evidence"] = raw["evidence"]
        t["hash"] = t["hash"].lower()
        t["files"] = [{k: f[k] for k in FILE} for f in raw["files"]]
        require(
            t["hash"] in aliases(t)
            and 0 <= t["progress"] <= 1
            and t["seeding_time"] >= 0
            and all(
                type(f["index"]) is int
                and f["index"] >= 0
                and f["size"] >= 0
                and 0 <= f["progress"] <= 1
                for f in t["files"]
            )
        )
        require(len({f["index"] for f in t["files"]}) == len(t["files"]))
        for h in aliases(t):
            require(h not in index, "下载器任务别名重复，需重新采集")
            index[h] = t
    return index
