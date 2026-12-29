"""One worker coalesces RSS events and periodic checks. It has no downloader."""
import hashlib
import json
import sqlite3
import threading
import time

from .clients import Problem
from .episodes import format_episodes
from .source_preview import normalized, order_for

FIELDS = ("query", "year", "quality", "kind", "season", "episodes", "subscription", "order", "free")


def compact(result):
    """Persist bounded results, never feed content, credentials or torrent data."""
    choices = []
    for pick in result["choices"]:
        item = {k: pick[k] for k in ("site", "id", "quality", "episodes")}
        if "audit" in pick:
            report = pick["audit"]
            item["audit"] = {key: report[key] for key in ("hash", "count", "size", "matched", "checked", "hr", "protection", "risk")}
        choices.append(item)
    steps = [{k: step[k] for k in ("site", "state", "count", "pages", "rejected")} for step in result["steps"]]
    return dict(choices=choices, steps=steps, missing=result["missing"], excluded=result["excluded"])


class Watches:
    def __init__(self, preview):
        self.preview = preview
        self.store = preview.settings.store
        self.on_match = None
        self.lock = threading.Lock()
        self.wake = threading.Event()

    def status(self):
        watches = self.store.rows("SELECT * FROM source_watches ORDER BY id DESC")
        for w in watches:
            w["spec"] = json.loads(w["spec"])
            w["summary"] = json.loads(w["summary"])
        feeds = self.store.rows("SELECT site,checked,next_poll,ttl,count,fresh,error FROM source_feeds ORDER BY site")
        entries = self.preview.settings.registry.entries
        for f in feeds:
            if f["site"] in entries:
                f["next_poll"] = f["checked"] + 60 * max(entries[f["site"]]["minutes"], f["ttl"] or 0)
        return dict(watches=watches, feeds=feeds, running=self.lock.locked())

    def action(self, data):
        op, wid = data.get("op", "list"), data.get("id")
        if op == "list":
            return self.status()
        if op == "add":
            spec = {k: data[k] for k in FIELDS if k in data}
            minutes = data.get("minutes", 60)
            if type(minutes) is not int or not 15 <= minutes <= 1440:
                raise Problem("定时补缺间隔须为 15 至 1440 分钟")
            if data.get("inherit") is True:
                spec.pop("order", None)
            if "free" in spec and type(spec["free"]) is not bool:
                raise Problem("筛选条件无效")
            spec["follow"] = data.get("follow") is True
            if spec["follow"]:
                spec["episodes"] = ""
            if spec["follow"] and not spec.get("subscription"):
                raise Problem("自动计算缺集需要选择已有订阅")
            plan, _ = self.preview.settings.snapshot()
            prepared = self.preview.prepare(self.resolve(spec), plan)
            spec.update(kind=prepared[0], query=prepared[1], year=prepared[2], season=prepared[3])
            try:
                self.store.write("INSERT INTO source_watches(spec,minutes,verify) VALUES(?,?,?)",
                                 (json.dumps(spec, sort_keys=True), minutes, int(data.get("verify") is True)))
            except sqlite3.IntegrityError:
                raise Problem("已有相同的监听，请检查现有规则") from None
        elif type(wid) is int and op in ("pause", "resume", "remove", "run"):
            if op == "remove":
                self.store.write("DELETE FROM source_watches WHERE id=?", (wid,))
            elif op == "run":
                self.store.write("UPDATE source_watches SET pending='手动' WHERE id=? AND active=1", (wid,))
            else:
                self.store.write("""UPDATE source_watches SET active=?,pending='',next_check=0,
                                    revision=revision+1 WHERE id=?""", (int(op == "resume"), wid))
        else:
            raise Problem("监听操作无效")
        self.wake.set()
        return self.status()

    def resolve(self, spec):
        data = dict(spec)
        sid = spec.get("subscription")
        if sid:
            if not isinstance(sid, str) or not sid.isascii() or not sid.isdigit() or len(sid) > 15:
                raise Problem("订阅编号无效")
            sub = self.store.current(int(sid))
            if not sub or not sub["active"] or self.store.moving(int(sid)):
                raise Problem("订阅暂停、迁移中或已移除")
            if spec.get("follow"):
                start = sub["start_ep"]
                if not start:
                    raise Problem("订阅起点尚未确认，请指定集号")
                args = sub["media_id"], sub["season"]
                held = {r["n"] for r in self.store.rows(
                    """SELECT n FROM episodes WHERE media_id=? AND season=?
                       UNION SELECT n FROM manual_episodes WHERE media_id=? AND season=?""", args + args)}
                # Look for missing history and the next episode even when a feed loses an update.
                last = min(9999, max(start, max(held, default=0) + 1))
                gaps = [n for n in range(start, last + 1) if n not in held][:30]
                data["episodes"] = format_episodes(gaps or [last])
        return data

    def _poll(self, site, slot, url, watchers, now):
        fp = hashlib.sha256(url.encode()).hexdigest()
        old = self.store.rows("SELECT * FROM source_feeds WHERE site=? AND fingerprint=?", (site, fp))
        prev = old[0] if old else {}
        minutes = self.preview.settings.registry.entries[site]["minutes"]
        if prev and prev["checked"] + max(minutes, prev["ttl"] or 0) * 60 > now:
            return
        seen = json.loads(prev["seen"]) if prev.get("seen") else None
        fresh, trigger, error = {}, [], ""
        matched = set()
        count, ttl = prev.get("count"), prev.get("ttl")
        try:
            events, meta = self.preview.catalogs.feed(site, slot, url)
            count, ttl = meta["count"], meta["ttl"]
            if seen is not None:
                fresh = {k: v for k, v in events.items() if k not in seen}
                keywords = [normalized(v) for v in fresh.values()]
                for rule, query in watchers:
                    if not any(query in text for text in keywords):
                        continue
                    if isinstance(rule, int):
                        matched.add(rule)
                    else:
                        trigger.append((rule["id"], rule["revision"]))
            seen = list(dict.fromkeys([*events, *(seen or [])]))[:1000]
        except Problem as exc:
            error = str(exc)
        delay = max(minutes, ttl or 0)
        with self.store.db() as db:
            # Event flags and the watermark must commit together, even across restarts.
            db.executemany("""UPDATE source_watches SET pending='RSS' WHERE id=? AND revision=?
                              AND active=1 AND pending=''""", trigger)
            db.execute("""INSERT OR REPLACE INTO source_feeds
                (site,fingerprint,seen,checked,next_poll,ttl,count,fresh,error) VALUES(?,?,?,?,?,?,?,?,?)""",
                       (site, fp, json.dumps(seen) if seen is not None else "", now, now + delay * 60,
                        ttl, count, len(fresh), error))

        return matched

    def cycle(self, now=None):
        if not self.lock.acquire(blocking=False):
            return
        try:
            now = time.time() if now is None else now
            rows = self.store.rows("SELECT * FROM source_watches WHERE active=1")
            subscriptions = self.store.rows("""SELECT s.* FROM subscriptions s WHERE multi=1 AND active=1
                AND removed=0 AND NOT EXISTS (SELECT 1 FROM subscription_moves WHERE subscription_id=s.id)""")
            if not rows and not subscriptions:
                return
            plan, keys = self.preview.settings.snapshot()
            by_site = {}
            for w in rows:
                try:
                    spec = self.resolve(json.loads(w["spec"]))
                    prepared = self.preview.prepare(spec, plan)
                    query, order = prepared[1], prepared[-1]
                except Problem:
                    continue
                for site in order:
                    if site in plan["enabled"]:
                        by_site.setdefault(site, []).append((w, normalized(query)))
            for sub in subscriptions:
                media = json.loads(sub["media_json"])
                query = normalized(media.get("source_query") or sub["title"])
                kind = "anime" if media.get("category") == "anime" else "tv"
                for site in order_for(plan, kind, str(sub["id"]), self.preview.settings.registry):
                    if site in plan["enabled"] and keys.get(site, {}).get("credential") and query:
                        by_site.setdefault(site, []).append((sub["id"],query))
            matched = set()
            for site, rules in by_site.items():
                feeds = keys.get(site, {}).get("feeds", {})
                # Reader and BT variants cover the same items.
                slot = next((s for s in ("bt", "default", "reader") if s in feeds), None)
                if slot:
                    matched.update(self._poll(site, slot, feeds[slot], rules, now) or ())
            if matched and self.on_match:
                self.on_match(matched)
            due = self.store.rows("""SELECT * FROM source_watches WHERE active=1
                                 AND (next_check<=? OR pending!='') ORDER BY next_check,id""", (now,))
            for w in due:
                if not self.store.rows("SELECT 1 FROM source_watches WHERE active=1 AND id=? AND revision=?",
                                       (w["id"], w["revision"])):
                    continue
                try:
                    spec = self.resolve(json.loads(w["spec"]))
                    result = self.preview.preview(spec, verify=bool(w["verify"]))
                    summary = compact(result)
                except Problem as exc:
                    summary = dict(error=str(exc))
                except Exception:
                    summary = dict(error="监听检查异常，稍后重试")
                summary["reason"] = w["pending"] or "定时"
                due_at = now + w["minutes"] * 60
                if w["pending"] and w["next_check"] > now:
                    due_at = w["next_check"]
                self.store.write("""UPDATE source_watches SET checked=?,next_check=?,summary=?,pending=''
                                 WHERE id=? AND revision=? AND active=1""",
                                 (now, due_at, json.dumps(summary), w["id"], w["revision"]))
        finally:
            self.lock.release()

    def run_forever(self):
        while True:
            self.wake.clear()
            try:
                self.cycle()
            except Exception as exc:
                print(f"多站监听异常（{type(exc).__name__}）", flush=True)
            self.wake.wait(60)
