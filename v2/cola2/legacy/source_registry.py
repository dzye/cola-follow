# Ported from app/ at 7d1cb94. No V1 storage or schedulers.
"""Non-secret station definitions. An identity never changes host or protocol."""

import re
from copy import deepcopy

from .clients import Problem

SITES = {
    "cola": ("COLAPT", "www.colapt.com", "x-api-key"),
    "bao": ("烧包", "ptsbao.club", "bearer"),
    "nova": ("NovaHD", "pt.novahd.top", "bearer"),
    "lemon": ("LemonHD", "lemonhd.net", "bearer"),
    "luna": ("LunaCD", "www.lunacd.cc", "bearer"),
    "retro": ("RetroToon", "retrotoon.world", "torznab_passkey"),
    "dc": ("DigitalCore", "digitalcore.club", "x-api-key"),
    "bp": ("BitPorn", "bitporn.eu", "bearer"),
}
GROUPS = {
    "tv": ["cola", "bao", "nova", "lemon"],
    "anime": ["retro", "lemon", "cola", "bao", "nova"],
    "movie": ["cola", "lemon", "dc"],
    "music": ["luna"],
    "private": ["bp"],
}
AUTH = {
    "nexusphp": "bearer",
    "torznab": "torznab_passkey",
    "digitalcore": "x-api-key",
    "unit3d": "bearer",
    "colapt": "x-api-key",
}
ADAPTER = {"cola": "colapt", "retro": "torznab", "dc": "digitalcore", "bp": "unit3d"}
CHECKIN = {
    "bao": "飞牛 首页签到",
    "nova": "飞牛 首页签到",
    "cola": "飞牛 每周奖励",
    "retro": "飞牛 每日礼物",
    "dc": "飞牛 登录记录",
    "bp": "飞牛 免费签到",
    "lemon": "飞牛 首页签到",
    "luna": "飞牛 首页签到",
}
FIELDS = {
    "id",
    "label",
    "domain",
    "adapter",
    "categories",
    "seeding",
    "minutes",
    "partial",
    "kind",
}
HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")


def validate(item):
    if not isinstance(item, dict) or set(item) != FIELDS:
        raise Problem("站点定义包含未知字段，请勿导入凭据")
    for key in ("id", "label", "domain", "adapter", "seeding", "kind"):
        value = item.get(key, "")
        if not isinstance(value, str) or (value and not value.isprintable()):
            raise Problem("请检查站点字段")
    site, label, host = (item.get(k, "") for k in ("id", "label", "domain"))
    if (
        not re.fullmatch("[a-z][a-z0-9_]{1,30}", site)
        or site in GROUPS
        or site in ("global", "constructor")
    ):
        raise Problem("站点 ID 须以小写字母开头，使用 2 至 31 位小写字母、数字或下划线")
    if (
        len(host) > 253
        or not HOST.fullmatch(host)
        or host.endswith((".local", ".localhost", ".internal", ".lan", ".home.arpa"))
    ):
        raise Problem("请填写公网域名，不含协议、端口或路径")
    if not label.strip() or len(label) > 32 or len(item.get("seeding", "")) > 300:
        raise Problem("站名限 1 至 32 字，保种说明限 300 字")
    for field in (label, item.get("seeding", "")):
        if re.search(r"://|passkey|token[=:]|api[_-]?key|[a-z0-9_-]{32,}", field, re.I):
            raise Problem("公开说明中不能包含链接或密钥")
    if type(item.get("minutes")) is not int or not 15 <= item["minutes"] <= 1440:
        raise Problem("RSS 间隔须为 15 至 1440 分钟的整数")
    adapter, cats = item.get("adapter"), item.get("categories", {})
    if (
        adapter not in AUTH
        or (adapter == "colapt" and site != "cola")
        or type(item.get("partial")) is not bool
    ):
        raise Problem("请选择支持的站点协议和保种选项")
    if (
        not isinstance(cats, dict)
        or len(cats) > 100
        or any(
            not re.fullmatch(r"[1-9][0-9]{0,5}", k)
            or v not in ("tv", "movie", "anime", "music")
            for k, v in cats.items()
        )
    ):
        raise Problem("分类编号须为正整数，且只可映射到剧集、电影、动画或音乐")
    if cats and adapter != "nexusphp":
        raise Problem("该协议不支持 NexusPHP 分类映射")
    if site not in SITES:
        if adapter == "nexusphp" and not cats:
            raise Problem("请至少填写一项分类编号")
        if item["kind"] not in GROUPS or (
            adapter == "nexusphp" and item["kind"] != "tv"
        ):
            raise Problem("请选择资源分组")
    if site in ("dc", "bp") and item["partial"]:
        raise Problem("此站不允许部分选集")


class Registry:
    def __init__(self, entries=()):
        self.sites, self.groups = SITES.copy(), deepcopy(GROUPS)
        self.entries = {}
        for key, (label, host, _) in SITES.items():
            self.entries[key] = dict(
                id=key,
                label=label,
                domain=host,
                adapter=ADAPTER.get(key, "nexusphp"),
                categories={},
                seeding="",
                minutes=15,
                partial=key not in ("bp", "dc"),
                kind=next(g for g, ids in GROUPS.items() if key in ids),
            )
        self.merge(entries)
        self.public = [k for k in self.sites if k not in self.groups["private"]]

    def merge(self, entries):
        seen = set()
        for entry in entries:
            validate(entry)
            key = entry["id"]
            if key in seen:
                raise Problem("站点 ID 重复")
            seen.add(key)
            old = self.entries.get(key)
            if old and any(
                entry.get(k) != old[k] for k in ("domain", "adapter", "kind")
            ):
                raise Problem("已有站点的域名、协议和分组身份不可更换，请另建站点")
            host = entry["domain"]
            if any(
                host.removeprefix("www.") == h.removeprefix("www.") and k != key
                for k, (_, h, _) in self.sites.items()
            ):
                raise Problem("该域名已有站点")
            self.sites[key] = entry["label"], host, AUTH[entry["adapter"]]
            self.entries[key] = entry
            if not old or entry["categories"]:
                targets = set(entry["categories"].values()) or {entry["kind"]}
                for kind, group in self.groups.items():
                    if kind in targets and key not in group:
                        group.append(key)
                    if kind not in targets and key in group:
                        group.remove(key)
        if not all(self.groups.values()):
            raise Problem("修改后有资源类型没有可选站点，请保留至少一个对应分类")
        if len(self.entries) > 64:
            raise Problem("最多支持 64 个站点")

    def adapter(self, key):
        return self.entries[key]["adapter"]

    def slots(self, key):
        return {"colapt": [], "nexusphp": ["reader", "bt"]}.get(
            self.adapter(key), ["default"]
        )

    def order(self, kind, seq):
        allowed = self.groups["private"] if kind == "private" else self.public
        if (
            not isinstance(seq, list)
            or not seq
            or any(k not in allowed for k in seq)
            or len(set(seq)) != len(seq)
        ):
            raise Problem("站点顺序必须非空、不重复，独立分组须单独使用")
        return seq
