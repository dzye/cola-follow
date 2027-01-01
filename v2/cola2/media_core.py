"""Shared plan revisions and durable one-at-a-time work claims."""

import json

from . import runs
from .common import digest, fail, now, token
from .legacy.clients import Problem

TITLES = {
    "metadata": "影视资料",
    "subtitle": "自动字幕",
    "scrape": "媒体刮削",
    "notify": "消息通知",
    "system_notify": "系统通知",
}
SYSTEM = {"scrape", "system_notify"}
EVENTS = {
    "sent": "下载已提交",
    "complete": "下载完成",
    "imported": "飞牛入库完成",
    "stalled": "下载停滞",
    "switch": "换源结果",
    "error": "下载异常",
    "watch": "监听命中",
    "cleanup": "文件清理",
    "saved": "字幕已保存",
    "review": "字幕待确认",
    "missing": "暂无字幕",
    "failed": "字幕异常",
}
ADMIN_EVENTS = {
    "site_error": "站点连接异常",
    "site_recovered": "站点连接恢复",
    "scrape": "媒体刮削",
    "refill": "自动补种",
    "connection": "下载器连接异常",
    "recovered": "下载器连接恢复",
}


def encode(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True)


def plan(db, scope, kind):
    row = db.execute(
        "SELECT * FROM media_plans WHERE scope=? AND kind=?", (scope, kind)
    ).fetchone()
    return (
        dict(row)
        if row
        else dict(
            scope=scope,
            kind=kind,
            revision=1,
            policy="{}",
            enabled=False,
            minutes=1,
            since=0,
            due=None,
            binding="",
        )
    )


def target(hub, scope):
    return hub.media.get("wxpush", {}).get(scope or "system") or {}


def binding(hub, scope, kind, *, movie=None):
    if kind.endswith("notify"):
        return digest(encode(target(hub, scope)))
    if kind == "metadata":
        return digest(encode([hub.media.get("tmdb"), hub.media.get("tmdb_ids")]))
    if kind == "scrape":
        from .scraping import location

        if movie:
            return digest(encode([location(hub), hub.client, movie]))
        return digest(encode(location(hub)))
    from .legacy.subtitles.storage import identity

    return identity()


def current(db, p):
    if (
        p["scope"]
        and not db.execute(
            "SELECT 1 FROM users WHERE id=? AND status='active'", (p["scope"],)
        ).fetchone()
    ):
        raise Problem("账号已停用")
    if plan(db, p["scope"], p["kind"])["revision"] != p["revision"]:
        raise Problem("设置已变化，请重新核对")


def enqueue(db, p, obj, action, payload, manual=False):
    key = token()
    result = db.execute(
        """INSERT OR IGNORE INTO media_queue(id,scope,kind,revision,object,action,payload,due)
 VALUES(?,?,?,?,?,?,?,?)""",
        (
            key,
            p["scope"],
            p["kind"],
            p["revision"],
            obj,
            action,
            encode(dict(payload, manual=manual)),
            now(),
        ),
    )
    if not result.rowcount:
        if manual:
            fail(409, "BUSY", "此任务已排队或正在执行")
        return None
    return key


def history(db, scope, kind):
    rows = db.execute(
        """SELECT r.id,r.title,r.started,r.status,r.summary, EXISTS(SELECT 1 FROM media_detail d WHERE d.run=r.id) AS hasDetail FROM maintenance_runs r
 WHERE r.owner IS ? AND kind=? AND started>=? ORDER BY started DESC,r.rowid DESC LIMIT 10""",
        (scope or None, kind, now() - 30 * 86400),
    )
    return [dict(r) for r in rows]


def start_run(db, scope, kind, obj, title, trigger="manual", conditions=None):
    return runs.begin(
        db, scope or None, kind, obj, title, trigger, conditions=conditions
    )


def finish(db, rid, state, msg, detail=None):
    runs.finish(db, rid, state, msg)
    if detail:
        db.execute("INSERT OR REPLACE INTO media_detail VALUES(?,?)", (rid, detail))
