import json
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from .clients import Problem, valid_path
from .subtitles.config import SCHEMA as SUBTITLE_SCHEMA


SCHEMA = """
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
-- Independent of episode and movie history. Claim a hash BEFORE the qB POST.
CREATE TABLE IF NOT EXISTS seed_jobs(
    id INTEGER PRIMARY KEY, site TEXT NOT NULL, rid TEXT NOT NULL, hash TEXT UNIQUE NOT NULL,
    downloader TEXT NOT NULL, mapping TEXT NOT NULL, tag TEXT NOT NULL UNIQUE, path TEXT NOT NULL, size INTEGER NOT NULL,
    created REAL NOT NULL, added INTEGER, days INTEGER NOT NULL, state TEXT NOT NULL,
    UNIQUE(site,rid)
);
-- One-shot movie downloads never reserve episodes or acquire cleanup rights.
CREATE TABLE IF NOT EXISTS manual_downloads(
    id INTEGER PRIMARY KEY, media_id TEXT NOT NULL, title TEXT NOT NULL, year TEXT NOT NULL DEFAULT '',
    torrent_id INTEGER NOT NULL, release_name TEXT NOT NULL, resolution TEXT NOT NULL DEFAULT '',
    release_source TEXT NOT NULL DEFAULT '',
    size_bytes INTEGER, hash TEXT NOT NULL, save_path TEXT NOT NULL, actual_path TEXT NOT NULL DEFAULT '',
    downloader TEXT NOT NULL, tag TEXT NOT NULL, notify INTEGER NOT NULL DEFAULT 0,
    state TEXT NOT NULL CHECK(state IN ('pending','sent','failed')), message TEXT NOT NULL DEFAULT '',
    created REAL NOT NULL, updated REAL NOT NULL, completed REAL
);
CREATE UNIQUE INDEX IF NOT EXISTS manual_hash ON manual_downloads(downloader,hash) WHERE state!='failed';
CREATE INDEX IF NOT EXISTS manual_media ON manual_downloads(media_id,downloader);
CREATE INDEX IF NOT EXISTS manual_history ON manual_downloads(updated DESC,id DESC);
CREATE TABLE IF NOT EXISTS notification_movies(
    movie_id INTEGER PRIMARY KEY REFERENCES manual_downloads(id) ON DELETE CASCADE,
    hash TEXT NOT NULL, complete INTEGER, progress REAL, since REAL, observed REAL,
    stalled INTEGER NOT NULL DEFAULT 0
);
-- State for the read-only qB observer. A null completion flag marks pre-existing
-- downloads whose first trustworthy observation is still outstanding.
CREATE TABLE IF NOT EXISTS notification_jobs(
    job_id INTEGER PRIMARY KEY REFERENCES jobs(id) ON DELETE CASCADE,
    hash TEXT NOT NULL, complete INTEGER, progress REAL, since REAL, observed REAL,
    stalled INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS notification_incidents(
    topic TEXT PRIMARY KEY, failures INTEGER NOT NULL, alerted INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS notification_outbox(
    id INTEGER PRIMARY KEY, time REAL NOT NULL, topic TEXT NOT NULL, title TEXT NOT NULL,
    content TEXT NOT NULL, status TEXT NOT NULL, message TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 0, due REAL
);
CREATE INDEX IF NOT EXISTS notification_due ON notification_outbox(due) WHERE due IS NOT NULL;
CREATE TABLE IF NOT EXISTS download_directories(
    id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, path TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS auth_sessions(
    token_hash TEXT PRIMARY KEY, created REAL NOT NULL, last_seen REAL NOT NULL,
    absolute_expires REAL NOT NULL, idle_ttl INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS auth_failures(
    id INTEGER PRIMARY KEY, remote_ip TEXT NOT NULL, failed_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS auth_failures_window ON auth_failures(remote_ip,failed_at);
CREATE TABLE IF NOT EXISTS agent_tokens(
    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, token_hash TEXT NOT NULL UNIQUE,
    created REAL NOT NULL, last_used REAL, revoked REAL
);
CREATE TABLE IF NOT EXISTS agent_audit(
    id INTEGER PRIMARY KEY AUTOINCREMENT, agent_id INTEGER NOT NULL,
    operation TEXT NOT NULL, target TEXT NOT NULL DEFAULT '', success INTEGER NOT NULL,
    created REAL NOT NULL, FOREIGN KEY(agent_id) REFERENCES agent_tokens(id)
);
CREATE TABLE IF NOT EXISTS agent_media_cache(
    media_id TEXT PRIMARY KEY, media_json TEXT NOT NULL, updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS source_watches(
    id INTEGER PRIMARY KEY AUTOINCREMENT, spec TEXT NOT NULL UNIQUE, active INTEGER NOT NULL DEFAULT 1,
    minutes INTEGER NOT NULL, verify INTEGER NOT NULL, next_check REAL NOT NULL DEFAULT 0,
    pending TEXT NOT NULL DEFAULT '', checked REAL, summary TEXT NOT NULL DEFAULT '{}',
    revision INTEGER NOT NULL DEFAULT 0
);
-- A single, already attempted POST. Only resume by verified ownership and file mapping.
CREATE TABLE IF NOT EXISTS source_pending(
    hash TEXT PRIMARY KEY, subscription_id INTEGER NOT NULL REFERENCES subscriptions(id),
    tag TEXT NOT NULL UNIQUE, downloader TEXT NOT NULL, manifest TEXT NOT NULL,
    manual INTEGER NOT NULL, armed INTEGER NOT NULL DEFAULT 0
);
-- Created only for automatic deliveries. Historical and explicitly selected
-- downloads never acquire automatic stop permission by inference.
CREATE TABLE IF NOT EXISTS source_health(
    hash TEXT PRIMARY KEY, subscription_id INTEGER NOT NULL REFERENCES subscriptions(id),
    hr INTEGER, cost TEXT NOT NULL, visited TEXT NOT NULL, previous TEXT NOT NULL,
    layout TEXT NOT NULL DEFAULT '', transferred INTEGER NOT NULL DEFAULT 0, finished INTEGER NOT NULL DEFAULT 0,
    streak INTEGER NOT NULL DEFAULT 0, switched_at REAL, limit_handled INTEGER NOT NULL DEFAULT 0,
    since REAL, sampled REAL, bytes INTEGER, revision INTEGER, retry_after REAL
);
CREATE INDEX IF NOT EXISTS health_per_sub ON source_health(subscription_id);
CREATE UNIQUE INDEX IF NOT EXISTS one_successor ON source_health(previous) WHERE previous!='';
CREATE TABLE IF NOT EXISTS source_feeds(
    site TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, seen TEXT NOT NULL, checked REAL NOT NULL,
    next_poll REAL NOT NULL, ttl INTEGER, count INTEGER, fresh INTEGER, error TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS subscriptions(
    id INTEGER PRIMARY KEY, media_id TEXT NOT NULL, title TEXT NOT NULL, media_json TEXT NOT NULL,
    season INTEGER NOT NULL, start_ep INTEGER, resolution TEXT NOT NULL, save_path TEXT NOT NULL,
    created REAL NOT NULL, active INTEGER NOT NULL DEFAULT 1, removed INTEGER NOT NULL DEFAULT 0,
    checked REAL, note TEXT NOT NULL DEFAULT '等待首次检查', failed INTEGER NOT NULL DEFAULT 0,
    retry_count INTEGER NOT NULL DEFAULT 0,
    start_mode TEXT NOT NULL DEFAULT 'legacy',
    resolution_mode TEXT NOT NULL DEFAULT 'legacy', locked_resolution TEXT NOT NULL DEFAULT '',
    quality_warning TEXT NOT NULL DEFAULT '', preferred_group TEXT NOT NULL DEFAULT ''
);
CREATE UNIQUE INDEX IF NOT EXISTS live_sub ON subscriptions(media_id, season) WHERE removed=0;
CREATE TABLE IF NOT EXISTS subscription_moves(
    subscription_id INTEGER PRIMARY KEY REFERENCES subscriptions(id),
    save_path TEXT NOT NULL, plan TEXT NOT NULL, state TEXT NOT NULL,
    total INTEGER NOT NULL, done INTEGER NOT NULL, message TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS jobs(
    id INTEGER PRIMARY KEY, media_id TEXT NOT NULL, season INTEGER NOT NULL, torrent_id INTEGER NOT NULL,
    title TEXT NOT NULL, release_name TEXT NOT NULL, label TEXT NOT NULL, hash TEXT NOT NULL,
    save_path TEXT NOT NULL, actual_path TEXT NOT NULL DEFAULT '', layout_warning TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'pending', replacement_json TEXT NOT NULL DEFAULT '', selection_note TEXT NOT NULL DEFAULT '',
    prepare_new INTEGER NOT NULL DEFAULT 0, name_checked INTEGER NOT NULL DEFAULT 0,
    speed_json TEXT NOT NULL DEFAULT '', pack_json TEXT NOT NULL DEFAULT '',
    tried REAL NOT NULL DEFAULT 0, created REAL NOT NULL, updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS episodes(
    media_id TEXT NOT NULL, season INTEGER NOT NULL, n INTEGER NOT NULL,
    job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    PRIMARY KEY(media_id, season, n)
);
CREATE INDEX IF NOT EXISTS episodes_per_job ON episodes(job_id,n);
-- Keep the rejected job as immutable history. The live episodes row remains
-- the sole reservation for its replacement, including after a restart.
CREATE TABLE IF NOT EXISTS episode_retries(
    job_id INTEGER PRIMARY KEY REFERENCES jobs(id), subscription_id INTEGER NOT NULL REFERENCES subscriptions(id),
    n INTEGER NOT NULL, disposition TEXT NOT NULL, created REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS retries_per_season ON episode_retries(subscription_id,n);
-- A verified external pack contributes coverage, never a download/cleanup claim.
CREATE TABLE IF NOT EXISTS manual_episodes(
    media_id TEXT NOT NULL, season INTEGER NOT NULL, n INTEGER NOT NULL,
    hash TEXT NOT NULL, PRIMARY KEY(media_id,season,n)
);
-- Display-only matches from the tracker. Never reserve episodes or own files here.
CREATE TABLE IF NOT EXISTS observed_packs(
    media_id TEXT NOT NULL, season INTEGER NOT NULL, hash TEXT NOT NULL,
    numbers TEXT NOT NULL, PRIMARY KEY(media_id,season,hash)
);
CREATE INDEX IF NOT EXISTS job_queue ON jobs(media_id,season,state);
CREATE INDEX IF NOT EXISTS job_history ON jobs(updated DESC,id DESC);
CREATE INDEX IF NOT EXISTS job_torrent ON jobs(hash);
-- Only in flight while a stopped torrent is being configured. Never persist tracker URLs.
CREATE TABLE IF NOT EXISTS pack_pending(
    hash TEXT PRIMARY KEY, subscription_id INTEGER NOT NULL REFERENCES subscriptions(id),
    tag TEXT NOT NULL UNIQUE, manifest TEXT NOT NULL, downloader TEXT NOT NULL,
    armed INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS cleanup_rules(
    subscription_id INTEGER PRIMARY KEY REFERENCES subscriptions(id),
    days INTEGER NOT NULL, keep INTEGER NOT NULL, seed_hours INTEGER NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1
);
-- A legacy association permits preview only. It never grants deletion authority.
CREATE TABLE IF NOT EXISTS cleanup_files(
    job_id INTEGER PRIMARY KEY REFERENCES jobs(id) ON DELETE CASCADE,
    subscription_id INTEGER NOT NULL REFERENCES subscriptions(id),
    included INTEGER NOT NULL, pinned INTEGER NOT NULL DEFAULT 0, extend_until REAL,
    owner_tag TEXT NOT NULL DEFAULT '', source_name TEXT NOT NULL DEFAULT '',
    downloader TEXT NOT NULL DEFAULT '', registered_hash TEXT NOT NULL DEFAULT '',
    legacy INTEGER NOT NULL DEFAULT 0, piece_length INTEGER, pieces_digest TEXT, snapshot TEXT, reason TEXT NOT NULL DEFAULT '', free_before INTEGER,
    requested REAL, deleted REAL, freed_bytes INTEGER, pack_observed TEXT
);
CREATE INDEX IF NOT EXISTS cleanup_by_sub ON cleanup_files(subscription_id, job_id);
"""


# Namespaced IDs keep the history renderer, detail dialogs, and cleanup joins
# unambiguous even when the two tables have the same numeric primary key.
_SUBSCRIPTION_HISTORY = """
    SELECT id,hash,title,season,label,release_name,save_path,actual_path,layout_warning,state,created,updated,
           replacement_json,selection_note,prepare_new,pack_json,'subscription' AS source,
           NULL AS year,NULL AS resolution,NULL AS release_source,NULL AS size_bytes,NULL AS completed,NULL AS notify,
           NULL AS downloader,NULL AS tag,'' AS message,source_site,source_kind,multi FROM jobs"""
_MOVIE_HISTORY = """
    SELECT 'movie-'||id AS id,hash,title,NULL AS season,'' AS label,release_name,save_path,actual_path,
           '' AS layout_warning,state,created,updated,'' AS replacement_json,'' AS selection_note,
           0 AS prepare_new,'' AS pack_json,'manual' AS source,year,resolution,release_source,size_bytes,completed,notify,
           downloader,tag,message,source_site,source_kind,source_kind!='' AS multi FROM manual_downloads"""


def _dashboard_page(db, name, options, metadata, joins, columns, order, total=None):
    """Page by the base table. Counting all jobs should not require joining their owners."""
    args = {}
    source = "subscriptions s"
    if name == "history":
        kind = (options or {}).get("history_source", "all")
        selects = {"subscription": _SUBSCRIPTION_HISTORY, "manual": _MOVIE_HISTORY}
        union = " UNION ALL ".join(selects.values()) if kind == "all" else selects[kind]
        source = f"({union}) j"
    where = " WHERE s.removed=0" if name == "subscriptions" else ""
    if options is None:
        # Preserve the original read contract for GET /api/dashboard and the MCP client.
        limit = "" if name == "subscriptions" else " LIMIT 50"
    else:
        page, size, query = options[name]
        if query:
            # Literal substring search, including % and _ in release names and paths.
            args["q"] = query
            if name == "subscriptions":
                where += """ AND (instr(lower(s.title),lower(:q)) OR instr(lower(s.save_path),lower(:q)))"""
            else:
                where = """ WHERE j.label=:q OR instr(lower(j.title),lower(:q)) OR instr(lower(j.release_name),lower(:q))
                           OR instr(lower(j.save_path),lower(:q)) OR instr(lower(j.actual_path),lower(:q))
                           OR j.year=:q OR instr(lower(j.resolution),lower(:q))"""
                # Episode membership also covers packs whose labels only list the endpoints.
                ep = re.fullmatch(r"(?:(?:S([0-9]{1,4}))?EP?|第\s*)?([0-9]{1,4})(?:\s*集)?", query, re.I)
                if ep:
                    args.update(season=int(ep[1]) if ep[1] else None, episode=int(ep[2]))
                    where += """ OR ((:season IS NULL OR j.season=:season) AND (EXISTS(
                                  SELECT 1 FROM episodes e WHERE e.job_id=j.id AND e.n=:episode)
                                  OR EXISTS(SELECT 1 FROM episode_retries r WHERE r.job_id=j.id AND r.n=:episode)
                                  OR (j.state IN ('superseded','cancelled') AND j.label=CAST(:episode AS TEXT))))"""
        if query or total is None:
            total = db.execute(f"SELECT COUNT(*) FROM {source}{where}", args).fetchone()[0]
        pages = max(1, (total + size - 1) // size)
        page = min(page, pages)
        metadata[name] = {"page": page, "pages": pages, "total": total, "page_size": size}
        limit = " LIMIT :size OFFSET :offset"
        args.update(size=size, offset=(page - 1) * size)
    sql = f"SELECT {columns} FROM {source} {joins}{where} ORDER BY {order}{limit}"
    return [dict(row) for row in db.execute(sql, args)]


class Store:
    def __init__(self, directory):
        self.root = Path(directory)
        self.root.mkdir(exist_ok=True, parents=True)
        self.file = self.root / "cola.sqlite3"
        with self.db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA + SUBTITLE_SCHEMA)
            for table, additions in {
                "source_health": {"streak": "INTEGER NOT NULL DEFAULT 0", "switched_at": "REAL",
                                  "limit_handled": "INTEGER NOT NULL DEFAULT 0"},
                "subscriptions": {"multi":"INTEGER NOT NULL DEFAULT 0", "source_free":"INTEGER NOT NULL DEFAULT 0"},
                "jobs": {"multi":"INTEGER NOT NULL DEFAULT 0", "source_site":"TEXT NOT NULL DEFAULT 'cola'",
                         "source_kind":"TEXT NOT NULL DEFAULT ''"},
                "manual_downloads": {"source_site":"TEXT NOT NULL DEFAULT 'cola'", "source_kind":"TEXT NOT NULL DEFAULT ''",
                                     "source_layout":"TEXT NOT NULL DEFAULT ''"}
            }.items():
                existing = {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}
                for name, column in additions.items():
                    if name not in existing:
                        db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {column}")
                        if table == "source_health" and name == "switched_at":
                            # Earlier builds wrote a fresh set of jobs on every successful handoff.
                            # Keep those switches in the budget and use their last confirmation time.
                            db.execute("""UPDATE source_health SET switched_at=(SELECT max(updated) FROM jobs
                                          WHERE jobs.hash=source_health.hash AND multi=1)
                                          WHERE previous!='' AND layout!=''""")
            # Existing subscriptions get the initial preset for FUTURE reservations only.
            # Never attach jobs from removed/recreated subscriptions or imported qB tasks.
            db.execute("""INSERT OR IGNORE INTO cleanup_files(job_id,subscription_id,included,legacy)
                SELECT j.id,s.id,j.tried=0,j.tried>0 FROM subscriptions s JOIN jobs j
                ON j.media_id=s.media_id AND j.season=s.season AND j.created>=s.created
                WHERE s.removed=0 AND (j.state='pending' OR (j.state='sent' AND j.tried>0)) AND s.save_path=j.save_path
                AND NOT EXISTS (SELECT 1 FROM cleanup_rules WHERE subscription_id=s.id)""")
            db.execute("""INSERT OR IGNORE INTO cleanup_rules(subscription_id,days,keep,seed_hours)
                          SELECT id,30,0,0 FROM subscriptions WHERE removed=0""")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(subscriptions)")}
            if "start_mode" not in columns:
                # An existing start_ep may be user-selected or computed. Never infer or reset it.
                db.execute("ALTER TABLE subscriptions ADD COLUMN start_mode TEXT NOT NULL DEFAULT 'legacy'")
            if "resolution_mode" not in columns:
                db.execute("ALTER TABLE subscriptions ADD COLUMN resolution_mode TEXT NOT NULL DEFAULT 'legacy'")
            if "locked_resolution" not in columns:
                db.execute("ALTER TABLE subscriptions ADD COLUMN locked_resolution TEXT NOT NULL DEFAULT ''")
            if "quality_warning" not in columns:
                db.execute("ALTER TABLE subscriptions ADD COLUMN quality_warning TEXT NOT NULL DEFAULT ''")
            if "retry_count" not in columns:
                db.execute("ALTER TABLE subscriptions ADD COLUMN retry_count INTEGER NOT NULL DEFAULT 0")
            if "preferred_group" not in columns:
                db.execute("ALTER TABLE subscriptions ADD COLUMN preferred_group TEXT NOT NULL DEFAULT ''")
            job_columns = {row["name"] for row in db.execute("PRAGMA table_info(jobs)")}
            if "pack_json" not in job_columns:
                db.execute("ALTER TABLE jobs ADD COLUMN pack_json TEXT NOT NULL DEFAULT ''")
            if "layout_warning" not in job_columns:
                db.execute("ALTER TABLE jobs ADD COLUMN layout_warning TEXT NOT NULL DEFAULT ''")
            if "replacement_json" not in job_columns:
                db.execute("ALTER TABLE jobs ADD COLUMN replacement_json TEXT NOT NULL DEFAULT ''")
            if "selection_note" not in job_columns:
                db.execute("ALTER TABLE jobs ADD COLUMN selection_note TEXT NOT NULL DEFAULT ''")
            if "prepare_new" not in job_columns:
                db.execute("ALTER TABLE jobs ADD COLUMN prepare_new INTEGER NOT NULL DEFAULT 0")
            if "name_checked" not in job_columns:
                db.execute("ALTER TABLE jobs ADD COLUMN name_checked INTEGER NOT NULL DEFAULT 0")
            if "speed_json" not in job_columns:
                db.execute("ALTER TABLE jobs ADD COLUMN speed_json TEXT NOT NULL DEFAULT ''")
            if "pending_tag" not in {r["name"] for r in db.execute("PRAGMA table_info(cleanup_files)")}:
                db.execute("ALTER TABLE cleanup_files ADD COLUMN pending_tag TEXT NOT NULL DEFAULT ''")
            if "pack_observed" not in {col["name"] for col in db.execute("PRAGMA table_info(cleanup_files)")}:
                db.execute("ALTER TABLE cleanup_files ADD COLUMN pack_observed TEXT")

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.file, timeout=15)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                yield db
        finally:
            db.close()

    def rows(self, sql, args=()):
        with self.db() as db:
            return [dict(row) for row in db.execute(sql, args)]

    def write(self, sql, args=()):
        with self.db() as db:
            return db.execute(sql, args).lastrowid

    def config(self):
        with self.db() as db:
            row = db.execute("SELECT value FROM settings WHERE key='connection'").fetchone()
        return json.loads(row[0]) if row else {}

    def save_config(self, config):
        self.write("INSERT OR REPLACE INTO settings VALUES('connection',?)", (json.dumps(config),))

    def folder_start(self, local, remote):
        rows = self.rows("SELECT value FROM settings WHERE key='folder_start'")
        if not rows:
            return ""
        saved = json.loads(rows[0]["value"])
        return saved["path"] if (saved["local"], saved["remote"]) == (local, remote) else ""

    def save_folder_start(self, local, remote, path):
        if not path:
            self.write("DELETE FROM settings WHERE key='folder_start'")
            return
        value = json.dumps({"local": local, "remote": remote, "path": path})
        self.write("INSERT OR REPLACE INTO settings VALUES('folder_start',?)", (value,))

    def directories(self):
        return self.rows("SELECT id,name,path FROM download_directories ORDER BY name COLLATE NOCASE,id")

    def add_directory(self, name, path):
        try:
            return self.write("INSERT INTO download_directories(name,path) VALUES(?,?)", (name, path))
        except sqlite3.IntegrityError:
            raise Problem("已存在同名下载目录，请换一个名称") from None

    def update_directory(self, directory_id, name, path):
        try:
            with self.db() as db:
                cursor = db.execute("UPDATE download_directories SET name=?,path=? WHERE id=?",
                                    (name, path, directory_id))
                if not cursor.rowcount:
                    raise Problem("找不到这个下载目录")
        except sqlite3.IntegrityError:
            raise Problem("已存在同名下载目录，请换一个名称") from None

    def delete_directory(self, directory_id):
        self.write("DELETE FROM download_directories WHERE id=?", (directory_id,))

    def create_session(self, token_hash, now, idle_ttl, absolute_ttl):
        self.write("""INSERT OR REPLACE INTO auth_sessions(token_hash,created,last_seen,absolute_expires,idle_ttl)
                    VALUES(?,?,?,?,?)""", (token_hash, now, now, now + absolute_ttl, idle_ttl))

    def valid_session(self, token_hash, now):
        with self.db() as db:
            row = db.execute("SELECT last_seen,absolute_expires,idle_ttl FROM auth_sessions WHERE token_hash=?",
                             (token_hash,)).fetchone()
            if not row:
                return False
            if now >= row["absolute_expires"] or now - row["last_seen"] >= row["idle_ttl"]:
                db.execute("DELETE FROM auth_sessions WHERE token_hash=?", (token_hash,))
                return False
            if now - row["last_seen"] >= 60:
                db.execute("UPDATE auth_sessions SET last_seen=? WHERE token_hash=?", (now, token_hash))
            return True

    def delete_session(self, token_hash):
        self.write("DELETE FROM auth_sessions WHERE token_hash=?", (token_hash,))

    def clear_sessions(self):
        self.write("DELETE FROM auth_sessions")

    def clear_expired_sessions(self, now):
        self.write("DELETE FROM auth_sessions WHERE absolute_expires<=? OR last_seen+idle_ttl<=?", (now, now))

    def login_failure_count(self, remote_ip, now):
        with self.db() as db:
            db.execute("DELETE FROM auth_failures WHERE failed_at<=?", (now - 300,))
            row = db.execute("SELECT COUNT(*) AS count FROM auth_failures WHERE remote_ip=? AND failed_at>?",
                             (remote_ip, now - 300)).fetchone()
            return row["count"]

    def add_login_failure(self, remote_ip, now):
        self.write("INSERT INTO auth_failures(remote_ip,failed_at) VALUES(?,?)", (remote_ip, now))

    def clear_login_failures(self, remote_ip):
        self.write("DELETE FROM auth_failures WHERE remote_ip=?", (remote_ip,))

    def clear_all_login_failures(self):
        self.write("DELETE FROM auth_failures")

    def create_agent_token(self, name, token_hash):
        return self.write("INSERT INTO agent_tokens(name,token_hash,created) VALUES(?,?,?)",
                          (name, token_hash, time.time()))

    def agent_tokens(self):
        return self.rows("SELECT id,name,created,last_used FROM agent_tokens WHERE revoked IS NULL ORDER BY id DESC")

    def revoke_agent_token(self, token_id):
        with self.db() as db:
            cursor = db.execute("UPDATE agent_tokens SET revoked=? WHERE id=? AND revoked IS NULL",
                                (time.time(), token_id))
            return bool(cursor.rowcount)

    def authenticate_agent(self, token_hash):
        now = time.time()
        with self.db() as db:
            row = db.execute("SELECT id,last_used FROM agent_tokens WHERE token_hash=? AND revoked IS NULL",
                             (token_hash,)).fetchone()
            if not row:
                return None
            if row["last_used"] is None or now - row["last_used"] >= 60:
                db.execute("UPDATE agent_tokens SET last_used=? WHERE id=?", (now, row["id"]))
            return row["id"]

    def audit_agent(self, agent_id, operation, target, success):
        self.write("INSERT INTO agent_audit(agent_id,operation,target,success,created) VALUES(?,?,?,?,?)",
                   (agent_id, operation, target[:200], bool(success), time.time()))

    def agent_audit(self):
        return self.rows("""SELECT a.operation,a.target,a.success,a.created,t.name
                            FROM agent_audit a JOIN agent_tokens t ON t.id=a.agent_id
                            ORDER BY a.id DESC LIMIT 50""")

    def cache_agent_media(self, media):
        now = time.time()
        with self.db() as db:
            db.execute("DELETE FROM agent_media_cache WHERE updated<?", (now - 86400,))
            db.executemany("INSERT OR REPLACE INTO agent_media_cache(media_id,media_json,updated) VALUES(?,?,?)",
                           ((item["media_id"], json.dumps(item), now) for item in media))

    def cached_agent_media(self, media_id):
        rows = self.rows("SELECT media_json FROM agent_media_cache WHERE media_id=? AND updated>=?",
                         (media_id, time.time() - 86400))
        return json.loads(rows[0]["media_json"]) if rows else None

    def add_sub(self, media, season, start, resolutions, path, cleanup=None, *, start_mode=None, multi=False, free=False, active=True, order=None):
        if start_mode is None:
            # Older clients only sent start (null for future, a number for from).
            start_mode = "future" if start is None else "from"
        if start_mode not in ("future", "latest", "from") or (start_mode == "from") != (start is not None):
            raise Problem("请检查追更方式和起始集，只有从指定集开始时需要填写起始集")
        resolution = ",".join(resolutions)
        try:
            with self.db() as db:
                sid = db.execute("""
                    INSERT INTO subscriptions(media_id,title,media_json,season,start_mode,start_ep,resolution,save_path,created,
                                              resolution_mode,locked_resolution,multi,source_free,active)
                    VALUES (?,?,?,?,?,?,?,?,?, 'consistent', '',?,?,?)
                """, (media["media_id"], media["title"], json.dumps(media), season, start_mode, start,
                      resolution, path, time.time(), multi, free, active)).lastrowid
                if order is not None:
                    current = db.execute("SELECT value FROM settings WHERE key='source_plan'").fetchone()
                    plan = json.loads(current[0]) if current else None
                    if not plan:
                        raise Problem("请先保存多站方案")
                    plan["profiles"][str(sid)] = order
                    plan["revision"] += 1
                    db.execute("UPDATE settings SET value=? WHERE key='source_plan'", (json.dumps(plan),))
                policy = cleanup or {"days": 30, "keep": 0, "seed_hours": 0}
                db.execute("INSERT INTO cleanup_rules(subscription_id,days,keep,seed_hours) VALUES(?,?,?,?)",
                           (sid, policy["days"], policy["keep"], policy["seed_hours"]))
                return sid
        except sqlite3.IntegrityError:
            raise Problem("已经订阅了这部剧的这一季") from None

    def current(self, sub_id):
        rows = self.rows("SELECT * FROM subscriptions WHERE id=? AND removed=0", (sub_id,))
        return rows[0] if rows else None

    def moving(self, sub_id):
        # Keep conflicting changes blocked after partial failure, until reconciled.
        return bool(self.rows("SELECT 1 FROM subscription_moves WHERE subscription_id=?", (sub_id,)))

    def note(self, sub_id, text, failed=False, quality_warning=None, retryable=False):
        self.write("""
            UPDATE subscriptions SET checked=?,note=?,failed=?,quality_warning=COALESCE(?,quality_warning),
                retry_count=CASE WHEN ? THEN retry_count+1 ELSE 0 END
            WHERE id=?
        """, (time.time(), text, failed, quality_warning, retryable, sub_id))

    def lock_resolution(self, sub_id, resolution):
        self.write("""UPDATE subscriptions SET locked_resolution=?
                    WHERE id=? AND resolution_mode='consistent' AND locked_resolution=''""", (resolution, sub_id))

    def observe_packs(self, sub, packs):
        """Keep exact catalog matches across restarts, including paused subscriptions."""
        if not packs:
            return
        with self.db() as db:
            db.executemany("""INSERT INTO observed_packs(media_id,season,hash,numbers)
                SELECT ?,?,?,? WHERE NOT EXISTS (SELECT 1 FROM jobs WHERE hash=? AND pack_json!='')
                ON CONFLICT(media_id,season,hash) DO UPDATE SET numbers=excluded.numbers
                WHERE numbers!=excluded.numbers""",
                ((sub["media_id"], sub["season"], value, json.dumps(sorted(nums)), value)
                 for value, nums in packs.items()))

    def dashboard(self, pages=None, *, with_sources=False):
        """Read both lists, their counts and global action flags from one SQLite snapshot."""
        metadata, result = {}, {}
        with self.db() as db:
            db.execute("BEGIN")
            if pages is not None:
                stats = db.execute("""SELECT COUNT(*) AS count,
                            MAX(s.active AND m.state IS NULL) AS can_check,
                            MAX(CASE WHEN m.state='moving' THEN s.id END) AS moving_id
                        FROM subscriptions s LEFT JOIN subscription_moves m ON m.subscription_id=s.id
                        WHERE s.removed=0""").fetchone()
                result.update(subscription_count=stats["count"], can_check=bool(stats["can_check"]),
                              moving_id=stats["moving_id"], pagination=metadata)
            subs = _dashboard_page(db, "subscriptions", pages, metadata,
                "LEFT JOIN subscription_moves m ON m.subscription_id=s.id",
                """s.id,s.title,s.media_id,s.multi,s.season,s.start_mode,s.start_ep,s.resolution,s.resolution_mode,
                   s.locked_resolution,s.quality_warning,s.preferred_group,s.save_path,s.active,s.checked,s.note,s.failed,s.retry_count,
                   m.save_path AS target,m.state AS move_state,m.total,m.done,m.message,
                   json_extract(m.plan,'$.retention') AS move_retention,
                   coalesce(json_extract(m.plan,'$.manual_count'),0) AS manual_count,
                   coalesce(json_array_length(m.plan,'$.missing'),0) AS missing_count,
                   (SELECT COUNT(*) FROM episodes e JOIN jobs j ON j.id=e.job_id
                    WHERE e.media_id=s.media_id AND e.season=s.season AND j.state!='pending') AS queued""",
                "s.id DESC", total=result.get("subscription_count"))
            retries = {s["id"]: [] for s in subs}
            visible_ids = json.dumps(list(retries))
            for sid, n, state in db.execute("""
                    SELECT DISTINCT s.id,r.n,j.state FROM episode_retries r JOIN subscriptions s ON s.id=r.subscription_id
                    LEFT JOIN episodes e ON e.media_id=s.media_id AND e.season=s.season AND e.n=r.n
                    LEFT JOIN jobs j ON j.id=e.job_id
                    WHERE r.subscription_id IN (SELECT value FROM json_each(?))
                          AND coalesce(j.state,'') NOT IN ('cleaned','cleaning') ORDER BY r.n""", (visible_ids,)):
                retries[sid].append(dict(n=n, state=state))
            for sub in subs:
                sub["retries"] = retries[sub["id"]]
            if with_sources:
                # Read membership for the visible seasons in the same snapshot, independently
                # of the history filter. These private identifiers never go to the browser.
                result["_sources"] = [dict(r) for r in db.execute("""
                    WITH visible AS (SELECT id,media_id,season FROM subscriptions
                                     WHERE id IN (SELECT value FROM json_each(?)))
                    SELECT s.id AS sid,s.season,j.hash,json_group_array(e.n) AS numbers,
                           j.pack_json,j.save_path,
                           CASE WHEN j.pack_json!='' AND json_extract(c.snapshot,'$.detached')=1
                                THEN c.snapshot END AS retained,0 AS external
                    FROM visible s JOIN episodes e ON e.media_id=s.media_id AND e.season=s.season
                    JOIN jobs j ON j.id=e.job_id LEFT JOIN cleanup_files c ON c.job_id=j.id
                    WHERE j.state IN ('sent','existing') AND c.deleted IS NULL AND c.requested IS NULL
                    GROUP BY s.id,j.id
                    UNION ALL
                    SELECT s.id,s.season,m.hash,json_group_array(m.n),'',NULL,NULL,1
                    FROM visible s JOIN manual_episodes m ON m.media_id=s.media_id AND m.season=s.season
                    GROUP BY s.id,m.hash
                    UNION ALL
                    SELECT s.id,s.season,p.hash,
                           (SELECT json_group_array(value) FROM json_each(p.numbers) num WHERE NOT EXISTS (
                              SELECT 1 FROM episode_retries r JOIN jobs bad ON bad.id=r.job_id
                              WHERE r.subscription_id=s.id AND r.n=num.value AND bad.hash=p.hash)),
                           '',NULL,NULL,1
                    FROM visible s JOIN observed_packs p ON p.media_id=s.media_id AND p.season=s.season
                    """, (visible_ids,))]
            # A new subscription to the same show must not inherit the original owner's files.
            history = _dashboard_page(db, "history", pages, metadata,
                """LEFT JOIN cleanup_files c ON c.job_id=j.id
                   LEFT JOIN subscriptions s ON s.id=c.subscription_id AND s.removed=0
                   LEFT JOIN subscription_moves m ON m.subscription_id=s.id""",
                """j.*,
                   s.id AS owner,s.title AS owner_title,s.season AS owner_season,m.state AS move_state""",
                "j.updated DESC,j.id DESC")
        for sub in subs:
            move = {key: sub.pop(key) for key in ("total", "done", "message", "manual_count", "missing_count")}
            move.update(save_path=sub.pop("target"), state=sub.pop("move_state"))
            move["retention"] = sub.pop("move_retention") or "restart"
            if move["state"]:
                sub["move"] = move
        for job in history:
            pack = json.loads(job.pop("pack_json") or "null")
            if pack:
                job["pack"] = {"index": pack["index"], "name": pack["name"], "size": pack["size"]}
            owner = {"id": job.pop("owner"), "title": job.pop("owner_title"), "season": job.pop("owner_season"),
                     "moving": job.pop("move_state") is not None}
            job["subscription"] = owner if owner["id"] is not None else None
        return {**result, "subscriptions": subs, "history": history}

    def covered(self, sub):
        rows = self.rows("""SELECT n FROM episodes WHERE media_id=?1 AND season=?2
                            UNION SELECT n FROM manual_episodes WHERE media_id=?1 AND season=?2""",
                         (sub["media_id"], sub["season"]))
        return {r["n"] for r in rows}

    def rejected(self, sid):
        return self.rows("""SELECT r.n,j.hash,j.torrent_id,j.source_site FROM episode_retries r
                            JOIN jobs j ON j.id=r.job_id WHERE r.subscription_id=?""", (sid,))

    @staticmethod
    def manual_overlap(db, sub, numbers):
        return any(r[0] in numbers for r in db.execute(
            "SELECT n FROM manual_episodes WHERE media_id=? AND season=?", (sub["media_id"], sub["season"])))

    def previous_pending(self, sub, start):
        """Release unsubmitted reservations in the new range. Keep uncertain POSTs covered."""
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            # Before cleanup_files existed, a removed subscription could leave
            # reservations with no association. Never adopt those as our own.
            rows = db.execute("""
                SELECT j.id,j.label,j.hash,j.tried,j.prepare_new,j.replacement_json,j.speed_json
                FROM jobs j LEFT JOIN cleanup_files c ON c.job_id=j.id
                LEFT JOIN subscriptions old ON old.id=c.subscription_id
                WHERE j.media_id=? AND j.season=? AND j.state='pending' AND j.pack_json='' AND j.multi=0
                  AND (old.removed=1 OR (c.job_id IS NULL AND j.created<?))
                  AND EXISTS (SELECT 1 FROM episodes WHERE job_id=j.id AND n>=?)
                  AND EXISTS (SELECT 1 FROM subscriptions WHERE id=? AND removed=0 AND active=1)
                """, (sub["media_id"], sub["season"], sub["created"], start, sub["id"])).fetchall()
            uncertain = []
            for job in rows:
                if job["tried"] or job["prepare_new"] or job["replacement_json"]:
                    uncertain.append(dict(job))
                else:
                    # Cascade only the never-submitted job's episode keys and
                    # retention reservation. It has no download to remove in qB.
                    db.execute("DELETE FROM jobs WHERE id=?", (job["id"],))
            return uncertain

    def reserve(self, sub, release, numbers, hash_value, label):
        now = time.time()
        try:
            with self.db() as db:
                db.execute("BEGIN IMMEDIATE")
                live = db.execute("""SELECT 1 FROM subscriptions WHERE id=? AND active=1 AND removed=0
                    AND save_path=? AND NOT EXISTS (SELECT 1 FROM subscription_moves WHERE subscription_id=?)""",
                    (sub["id"], sub["save_path"], sub["id"])).fetchone()
                if db.execute("SELECT 1 FROM seed_jobs WHERE hash=? AND state IN ('pending','removing')",
                              (hash_value,)).fetchone():
                    return None
                if db.execute("SELECT 1 FROM jobs WHERE hash=? AND multi=1 UNION ALL SELECT 1 FROM manual_downloads WHERE hash=? AND source_kind!='' AND state!='failed'",
                              (hash_value,hash_value)).fetchone():
                    return None
                if not live or self.manual_overlap(db, sub, numbers):
                    return None
                path = sub["save_path"]
                if len(numbers) == 1 and db.execute("""SELECT 1 FROM episode_retries
                        WHERE subscription_id=? AND n=?""", (sub["id"], next(iter(numbers)))).fetchone():
                    path = valid_path(path.rstrip("/") + "/cola-retry-" + secrets.token_hex(16))
                cursor = db.execute("""
                    INSERT INTO jobs(media_id,season,torrent_id,title,release_name,label,hash,save_path,created,updated)
                    VALUES(?,?,?,?,?,?,?,?,?,?)
                """, (sub["media_id"], sub["season"], release["id"], sub["title"], release["release_name"],
                      label, hash_value, path, now, now))
                job_id = cursor.lastrowid
                db.execute("""INSERT INTO cleanup_files(job_id,subscription_id,included)
                              VALUES(?,?,EXISTS(SELECT 1 FROM cleanup_rules WHERE subscription_id=? AND days>0))""",
                           (job_id, sub["id"], sub["id"]))
                db.executemany("INSERT INTO episodes VALUES(?,?,?,?)",
                               ((sub["media_id"], sub["season"], n, job_id) for n in numbers))
                return dict(db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())
        except sqlite3.IntegrityError:
            return None
