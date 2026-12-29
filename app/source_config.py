"""Site registry. Public settings and secrets have separate persistence paths."""
import json
import os
import re
import stat
import tempfile
import threading
from pathlib import Path
from urllib.parse import urlsplit

from .clients import Problem
from .source_registry import Registry, CHECKIN, GROUPS, SITES as BUILTINS

BUILTIN = tuple(BUILTINS)
# Default, inclusive lower/upper bounds, and the corresponding setting label.
STALL_SETTINGS = {
    "stall_minutes": (60, 0, 1440, "停滞等待分钟数"),
    "stall_checks": (3, 2, 100, "连续检测次数"),
    "switch_limit": (2, 1, 63, "最多换源次数"),
    "switch_cooldown_hours": (6, 0, 720, "换源冷却小时数"),
}


def stall_settings(data, previous=None):
    policy = {}
    for key, (default, minimum, maximum, label) in STALL_SETTINGS.items():
        value = data.get(key, (previous or {}).get(key, default))
        if type(value) is not int or not minimum <= value <= maximum:
            raise Problem(f"{label}须为 {minimum} 至 {maximum} 的整数")
        policy[key] = value
    return policy


INITIAL = []
if os.getenv("PTFLOW_SITE_DEFINITIONS"):
    for item in json.loads(Path(os.environ["PTFLOW_SITE_DEFINITIONS"]).read_text()):
        if item.get("id") in BUILTIN or item.get("adapter") != "nexusphp":
            raise ValueError("本地站点定义须为未登记的 NexusPHP 站点")
        INITIAL.append({"partial": False, "kind": "tv", "minutes": 15, "seeding": "", **item})

DEFAULT = Registry(INITIAL)
SITES, PUBLIC = DEFAULT.sites, DEFAULT.public
NEXUS = {k for k in SITES if DEFAULT.adapter(k) == "nexusphp"}


def validate_feed(site, slot, url, registry=DEFAULT):
    adapter = registry.adapter(site)
    try:
        parts = urlsplit(url)
    except ValueError:
        raise Problem("RSS 地址无法识别") from None
    host = registry.sites[site][1]
    hosts = {host, "www." + host} if site == "retro" else {host}
    paths = {"digitalcore": "/api/v1/rss", "torznab": "/rss.php"}
    valid = (re.fullmatch(r"/rss/[a-zA-Z0-9._~-]+/?", parts.path) if adapter == "unit3d"
             else parts.path == paths.get(adapter, "/torrentrss.php") and parts.query)
    if (slot not in registry.slots(site) or parts.scheme != "https" or parts.netloc not in hosts
            or parts.fragment or not valid or not re.fullmatch(r"[!-~]{1,3000}", url)):
        raise Problem("请使用对应站点生成的 HTTPS RSS 地址")


def validate_entry(site, entry, registry=DEFAULT):
    token, feeds = entry.get("credential", ""), entry.get("feeds", {})
    if not isinstance(token, str) or (token and not re.fullmatch(r"[!-~]{1,2048}", token)):
        raise Problem("凭据格式无效")
    if not isinstance(feeds, dict):
        raise Problem("RSS 配置格式无效")
    for slot, url in feeds.items():
        if not isinstance(url, str):
            raise Problem("RSS 地址格式无效")
        validate_feed(site, slot, url, registry)
    return {"credential": token, "feeds": feeds}


def read_private(path, inactive=None, registry=DEFAULT):
    try:
        with path.open("rb") as f:
            props = os.fstat(f.fileno())
            if not stat.S_ISREG(props.st_mode) or props.st_mode & 0o077 or props.st_size > 2000000:
                raise Problem("凭据文件须为仅本人可读的普通文件（权限 600 或 400）")
            bundle = json.load(f)
        if bundle["schema"] != 1:
            raise ValueError
        result = {}
        for x in bundle["sites"]:
            site = next((k for k, (_, host, _) in registry.sites.items() if host == x["domain"]), None)
            if not site:
                if inactive is not None:
                    inactive.append(x)
                continue
            if site in result or x["auth"] != registry.sites[site][2]:
                raise ValueError
            result[site] = validate_entry(site, x, registry)
        return result
    except FileNotFoundError:
        return {}
    except (StopIteration, OSError, KeyError, ValueError, TypeError, AttributeError):
        raise Problem("无法读取站点凭据，请检查权限、域名和文件格式") from None


def save_private(path, entries, inactive=(), registry=DEFAULT):
    payload = {"schema": 1, "sites": list(inactive) + [
        dict(domain=registry.sites[k][1], auth=registry.sites[k][2], **v) for k, v in entries.items()
    ]}
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as out:
        try:
            json.dump(payload, out)
            out.flush()
            os.fsync(out.fileno())
            os.replace(out.name, path)
        finally:
            Path(out.name).unlink(missing_ok=True)


class SourceSettings:
    def __init__(self, store):
        self.store = store
        self.lock = threading.RLock()
        self.baseline = Path(os.getenv("PTFLOW_SITES_FILE") or
                             os.path.expanduser("~/.config/ptflow/sites.private.json"))
        self.overrides = store.root / "source-overrides.private.json"

        rows = store.rows("SELECT value FROM settings WHERE key='source_definitions'")
        self.definitions = json.loads(rows[0]["value"]) if rows else {}
        self.registry = self.build(self.definitions)

    @staticmethod
    def build(definitions):
        initial = {v["id"]: v for v in INITIAL}
        if initial.keys() & definitions.keys():
            baseline = Registry(INITIAL)
            baseline.merge(definitions.values())
        return Registry({**initial, **definitions}.values())

    def snapshot(self):
        with self.lock:
            secrets = read_private(self.baseline, registry=self.registry)
            if key := self.store.config().get("api_key"):
                secrets.setdefault("cola", {"credential": key, "feeds": {}})
            for k, patch in read_private(self.overrides, registry=self.registry).items():
                entry = secrets.setdefault(k, {"credential": "", "feeds": {}})
                if patch["credential"]:
                    entry["credential"] = patch["credential"]
                entry["feeds"].update(patch["feeds"])
            rows = self.store.rows("SELECT value FROM settings WHERE key='source_plan'")
            plan = json.loads(rows[0]["value"]) if rows else {
                "enabled": list(BUILTIN), "order": self.registry.public.copy(), "profiles": {}, "revision": 0}
            plan.update(stall_settings(plan))
            plan["order"] = [k for k in plan["order"] if k in self.registry.public]
            plan["order"].extend(k for k in self.registry.public if k not in plan["order"])
            plan["enabled"] = [k for k in plan["enabled"] if k in self.registry.sites]
            plan["profiles"] = {k: [s for s in v if s in self.registry.sites] for k, v in plan["profiles"].items()
                                if any(s in self.registry.sites for s in v)}
            return plan, secrets

    def public(self):
        with self.lock:
            return self._public()

    def _public(self):
        from .source_audit import protection
        plan, secrets = self.snapshot()
        sites = []
        for k, (label, host, auth) in self.registry.sites.items():
            entry = secrets.get(k, {})
            sites.append(dict(id=k, label=label, host=host, auth=auth, slots=self.registry.slots(k), custom=k not in BUILTIN,
                              rule=protection(k, registry=self.registry)["rule"], definition=self.registry.entries[k].copy(),
                              checkin=CHECKIN.get(k, "未适配签到"),
                              configured=bool(entry.get("credential")), feeds=list(entry.get("feeds", {}))))
        subs = self.store.rows("SELECT id,title,season,locked_resolution,media_json,multi,source_free,active,start_ep,save_path FROM subscriptions WHERE removed=0 ORDER BY id")
        for sub in subs:
            media = json.loads(sub.pop("media_json"))
            sub.update(query=media.get("source_query") or sub["title"], multi=bool(sub["multi"]), free=bool(sub.pop("source_free")), native=bool(media.get("source_query")))
            sub.update(kind="anime" if media.get("category") == "anime" else "tv", year=str(media.get("year") or ""))
        ids = {str(s["id"]) for s in subs}
        plan["profiles"] = {k: v for k, v in plan["profiles"].items() if k in GROUPS or k in ids}
        cfg = self.store.config()
        return dict(save_path=cfg.get("save_path",""), connected=bool(cfg.get("qb_url")),
                    plan=plan, groups=self.registry.groups, default_order=self.registry.public, sites=sites, subscriptions=subs)

    def define(self, data):
        with self.lock:
            plan, _ = self.snapshot()
            if plan["revision"] != data.get("revision"):
                raise Problem("配置已更新，请重新载入", status=409)
            bundle = data.get("bundle")
            if not isinstance(bundle, dict) or bundle.get("schema") != 1 or set(bundle) - {"schema", "sites", "order", "profiles"}:
                raise Problem("请使用站点管理导出的配置")
            items = bundle.get("sites")
            if not isinstance(items, list) or not items or len(items) > 64:
                raise Problem("请选择 1 至 64 个站点")
            # Validate the entire import, including immutable identities, before any write.
            trial = self.build(self.definitions)
            trial.merge(items)
            definitions = {**self.definitions, **{item["id"]: item for item in items}}
            registry = self.build(definitions)
            for path in (self.baseline, self.overrides):
                read_private(path, registry=registry)
            if "order" in bundle:
                order = registry.order("global", bundle["order"])
                plan["order"] = order + [s for s in plan["order"] if s not in order]
            if "profiles" in bundle:
                profiles = bundle["profiles"]
                if not isinstance(profiles, dict) or set(profiles) - GROUPS.keys():
                    raise Problem("导入仅支持类型方案")
                plan["profiles"] = {k: v for k, v in plan["profiles"].items() if k not in GROUPS}
                for kind, seq in profiles.items():
                    plan["profiles"][kind] = registry.order(kind, seq)
            plan["revision"] += 1
            with self.store.db() as db:
                db.executemany("INSERT OR REPLACE INTO settings VALUES(?,?)", [
                    ("source_definitions", json.dumps(definitions)), ("source_plan", json.dumps(plan))])
            self.registry, self.definitions = registry, definitions
            return self.public()

    def configure(self, data):
        with self.lock:
            plan, _ = self.snapshot()
            if plan["revision"] != data.get("revision"):
                raise Problem("方案已更新，请重新载入后再保存", status=409)
            order = self.registry.order("global", data.get("order"))
            profiles, enabled = data.get("profiles"), data.get("enabled")
            if (set(order) != set(self.registry.public) or not isinstance(enabled, list)
                    or any(k not in list(self.registry.sites) for k in enabled) or not isinstance(profiles, dict)):
                raise Problem("站点配置无效")
            ids = {str(r["id"]) for r in self.store.rows("SELECT id FROM subscriptions WHERE removed=0")}
            for kind, seq in profiles.items():
                if kind not in GROUPS and kind not in ids:
                    raise Problem("方案或订阅不存在")
                self.registry.order(kind, seq)
            value = dict(order=order, profiles=profiles, enabled=enabled,
                         revision=plan["revision"] + 1, **stall_settings(data, plan))
            self.store.write("INSERT OR REPLACE INTO settings VALUES('source_plan',?)", (json.dumps(value),))
            return self.public()

    def credentials(self, data):
        site = data.get("site")
        if site not in list(self.registry.sites):
            raise Problem("请选择站点")
        with self.lock:
            inactive = []
            overrides = read_private(self.overrides, inactive, self.registry)
            if data.get("reset") is True:
                overrides.pop(site, None)
            else:
                changes = validate_entry(site, data, self.registry)
                if not changes["credential"] and not changes["feeds"]:
                    raise Problem("请输入要更新的凭据或 RSS")
                old = overrides.get(site, {})
                overrides[site] = dict(credential=changes["credential"] or old.get("credential", ""),
                                       feeds={**old.get("feeds", {}), **changes["feeds"]})
            save_private(self.overrides, overrides, inactive, self.registry)
            return self.public()
