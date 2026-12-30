import json
import os
import re
import shutil
import time

from ..clients import Problem
from .media import FORMATS
from .storage import mapping
from .providers import SITES

SCHEMA = """
CREATE TABLE IF NOT EXISTS subtitle_settings(id INTEGER PRIMARY KEY, config TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS subtitle_tasks(
 id INTEGER PRIMARY KEY, uid TEXT UNIQUE NOT NULL, job TEXT NOT NULL, hash TEXT NOT NULL,
 detail TEXT NOT NULL, state TEXT NOT NULL, message TEXT NOT NULL DEFAULT '',
 created REAL NOT NULL, updated REAL NOT NULL, due REAL, attempts INTEGER NOT NULL DEFAULT 0,
 command TEXT NOT NULL DEFAULT '{}', revision INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS sub_task_due ON subtitle_tasks(due) WHERE due IS NOT NULL;
CREATE INDEX IF NOT EXISTS sub_task_job ON subtitle_tasks(job,hash);
CREATE TABLE IF NOT EXISTS subtitle_files(
 task INTEGER PRIMARY KEY REFERENCES subtitle_tasks(id), path TEXT UNIQUE NOT NULL,
 mapping TEXT NOT NULL, digest TEXT NOT NULL, site TEXT NOT NULL, lang TEXT NOT NULL, remote TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS subtitle_search_cache(key TEXT PRIMARY KEY, expires REAL, payload TEXT);
CREATE TABLE IF NOT EXISTS subtitle_choices(
 id INTEGER PRIMARY KEY AUTOINCREMENT, task INTEGER NOT NULL REFERENCES subtitle_tasks(id),
 meta TEXT NOT NULL, body BLOB NOT NULL, expires REAL NOT NULL);
CREATE INDEX IF NOT EXISTS sub_choice_task ON subtitle_choices(task,expires);
CREATE TABLE IF NOT EXISTS subtitle_meta(
 job TEXT PRIMARY KEY, hash TEXT NOT NULL, originals TEXT NOT NULL DEFAULT '{}', media TEXT NOT NULL DEFAULT '{}',
 enabled INTEGER);
"""
DEFAULT = dict(enabled=False, movie=True, tv=True, anime=True, documentary=True, external=False, hardsub=True,
               tag="auto-subtitle", category="", retry=True, days=7, sources=list(SITES), languages=["简英", "简中", "繁英", "繁中"],
               formats=list(FORMATS), assrt="", subdl="", events=["saved", "error"], since=0)


def load(store):
    rows = store.rows("SELECT config FROM subtitle_settings WHERE id=1")
    return {**DEFAULT, **(json.loads(rows[0]["config"]) if rows else {})}


def environment(site):
    return os.getenv("ASSRT_TOKEN" if site == "assrt" else "SUBDL_API_KEY", "").strip()


def credential(cfg, site, value=""):
    if site not in SITES or not isinstance(value, str):
        raise Problem("请检查字幕服务设置")
    key = value.strip() or cfg[site] or environment(site)
    if key and not re.fullmatch(r"[!-~]{6,256}", key):
        raise Problem("字幕密钥格式错误")
    return key


def save(store, data):
    cfg = load(store)
    for k in ("movie", "tv", "anime", "documentary", "external", "enabled", "retry", "hardsub"):
        if k in data:
            if type(data[k]) is not bool:
                raise Problem("请检查字幕开关")
            cfg[k] = data[k]
    for k in SITES:
        if data.get("clear_"+k) is True:
            cfg[k] = ""
        elif data.get(k):
            cfg[k] = credential(cfg, k, data[k])
    for k in ("tag", "category"):
        if k in data:
            if not isinstance(data[k], str) or not re.fullmatch(r"[^,\x00-\x1f]{0,80}", data[k]):
                raise Problem("请指定单个标签或分类")
            cfg[k] = data[k].strip()
    if cfg["external"] and not (cfg["tag"] or cfg["category"]):
        raise Problem("外部任务须指定标签或分类")
    for k, allowed in (("sources", SITES), ("languages", DEFAULT["languages"]), ("formats", FORMATS),
                       ("events", ("saved", "review", "missing", "error"))):
        items = data.get(k, cfg[k])
        if (not isinstance(items, list) or any(not isinstance(v, str) or v not in allowed for v in items)
                or len(set(items)) != len(items) or (not items and k not in ("events", "sources"))):
            raise Problem("请检查字幕来源、语言和格式选择")
        cfg[k] = items
    days = data.get("days", cfg["days"])
    if type(days) is not int or not 1 <= days <= 30:
        raise Problem("重试期限应为 1 至 30 天")
    cfg["days"] = days
    if cfg["enabled"]:
        if not any(credential(cfg, site) for site in cfg["sources"]):
            raise Problem("请先在连接设置中启用并配置字幕服务")
        if not cfg["since"]:
            cfg["since"] = time.time()
        if not ready():
            raise Problem("请检查字幕目录读写权限和 ffprobe")
    else:
        cfg["since"] = 0
    store.write("INSERT OR REPLACE INTO subtitle_settings VALUES(1,?)", (json.dumps(cfg),))


def ready():
    try:
        local, _ = mapping()
        return bool(shutil.which("ffprobe") and os.path.isdir(local) and not os.path.islink(local)
                    and os.access(local, os.R_OK | os.W_OK | os.X_OK))
    except Problem:
        return False


def remember(store, qb, job):
    """Snapshot file indexes before qB renames videos. Never interrupt the original download."""
    if not hasattr(qb, "files"):
        return
    try:
        entries = {str(f["index"]): f["name"] for f in qb.files(job["hash"])}
        store.write("""INSERT INTO subtitle_meta(job,hash,originals) VALUES(?,?,?)
                    ON CONFLICT(job) DO UPDATE SET originals=excluded.originals,hash=excluded.hash
                    WHERE hash!=excluded.hash OR originals='{}'""",
                    (str(job["id"]), job["hash"], json.dumps(entries)))
    except (Problem, TypeError, KeyError, ValueError, OSError):
        return
