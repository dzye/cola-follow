"""Admin-only evidence. Never authorizes cleanup."""

import argparse
import json
import os
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field

from .common import Store, digest, fail, now
from .identity import actor
from .legacy.clients import QB
from .legacy_files import file_verdict, signature
from .legacy_snapshot import capture, inventory, private, require

router = APIRouter(prefix="/admin/seed-issues")


class Account(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    site: str = Field(pattern=r"^[A-Za-z0-9_.-]{1,32}$")
    release: int = Field(gt=0)
    observed: int = Field(gt=0)
    match: Literal["hash", "manual", "none"]
    rule: Literal["unknown", "disabled", "partial", "minimum", "remaining"]
    seconds: int | None = Field(default=None, ge=0)
    seeding: bool | None = None
    under_hour: bool = False
    remaining: int | None = Field(default=None, ge=0)
    minimum: int | None = Field(default=None, gt=0)
    hr: bool | None = None
    completed: bool = False
    reference: int | None = Field(default=None, gt=0)


def summarize(trackers):
    result = []
    for row in trackers:
        if (
            not row["url"]
            .lower()
            .startswith(("http://", "https://", "udp://", "ws://", "wss://"))
        ):
            continue
        status = row["status"]
        result.append(
            "unregistered"
            if status in (4, 5)
            and any(
                s in str(row.get("msg")).lower()
                for s in (
                    "unregistered",
                    "not registered",
                    "not exist",
                    "not found",
                    "未注册",
                    "不存在",
                    "已删除",
                )
            )
            else str(status)
        )
    return result


def collect(config):
    snap = capture(config)
    statuses = {
        (r["hash"].lower(), r["added_on"]): summarize(r["trackers"])
        for r in QB(config).seeding_rows()
    }
    for t in snap["tasks"]:
        t["trackers"] = statuses.get((t["hash"], t["added_on"]), [])
    return snap


TRACK = {
    "0": "停用",
    "1": "未联系",
    "2": "正常",
    "3": "连接中",
    "4": "失败",
    "5": "失败",
    "unregistered": "未注册类错误",
}
RULE = {
    "unknown": "要求待核实",
    "disabled": "全站 H&R 未开启",
    "partial": "部分下载，整种待核实",
    "minimum": "条件时长",
    "remaining": "站方剩余",
}


def assess(t, a, observed, instance):
    verdict = file_verdict(t)
    checked = t.get("evidence") or {}
    selected = [f["index"] for f in t["files"] if f["priority"] > 0]
    files = checked.get("files", [])
    verified = bool(
        selected
        and checked.get("signature") == signature(t)
        and [i for i, _, _ in files] == selected
    )
    missing = sum(s == "missing" for _, s, _ in files) if verified else None
    alternate = (
        sum(s == "missing" and alt == "ok" for _, s, alt in files) if verified else None
    )
    trackers = t.get("trackers", [])
    problem = "2" not in trackers or any(
        x not in ("0", "1", "2", "3") for x in trackers
    )
    remaining = None
    stale = now() - observed > 86400
    reason = "缺少站方证据"
    action = "verify"
    if a:
        require(t["added_on"] <= a.observed <= now() + 60)
        require(not a.under_hour or a.seconds is None)
        stale = stale or now() - a.observed > 86400
        if a.rule == "remaining":
            require(a.remaining is not None)
            remaining = a.remaining
        elif a.rule == "minimum" and a.seconds is not None and a.minimum:
            remaining = max(0, a.minimum - a.seconds)
        else:
            require(a.rule != "minimum")
        require(
            (a.remaining is None or a.rule == "remaining")
            and (a.minimum is None or a.rule == "minimum")
        )
        reason = RULE[a.rule]
        if remaining or a.hr or a.rule == "partial":
            action = "blocked"
            reason = "保种尚未达标" if remaining else "需核查 H&R" if a.hr else reason
        elif problem:
            reason = "需核实 Tracker 与发布状态"
        elif a.match != "hash":
            reason = "站方身份待核实"
        elif stale:
            reason = "快照过期，需复核"
        elif (
            remaining == 0
            and a.hr is False
            and a.completed
            and missing == len(selected)
            and not alternate
            and verdict == "files_missing"
        ):
            action = "review"
            reason = "仅复核任务，先查共享引用和额外义务"
        elif remaining == 0:
            reason = "时长已满足，需核实 H&R、文件和其他义务"
        elif a.rule == "disabled":
            reason = "归属与专项义务待核实"
    if (
        verdict == "matched"
        and not problem
        and action != "blocked"
        and not (a and a.match == "none")
    ):
        return None
    return dict(
        id=digest(f"{instance}:{t['hash']}:{t['added_on']}")[:12],
        account=a.model_dump() if a else None,
        qb=t["seeding_time"],
        files=verdict,
        selected=len(selected),
        missing=missing,
        alternate=alternate,
        tracker="、".join(TRACK.get(x, "未知") for x in trackers) or "未采集",
        problem=problem,
        remaining=remaining,
        stale=stale,
        action=action,
        reason=reason,
        can_delete=False,
    )


def report(snap, accounts):
    index = inventory(snap)
    for raw in snap["tasks"]:
        index[raw["hash"].lower()]["trackers"] = raw.get("trackers", [])
    evidence = {}
    for row in accounts:
        key = (row["instance"], row["hash"], row["added_on"])
        require(key not in evidence)
        evidence[key] = Account.model_validate(row["account"])
    items = []
    for h, t in index.items():
        a = evidence.get((snap["instance"], h, t["added_on"]))
        if h != t["hash"] or (
            t["progress"] < 1 and t["state"] not in ("error", "missingFiles") and not a
        ):
            continue
        item = assess(t, a, snap["observed"], snap["instance"])
        if item:
            items.append(item)
    items.sort(
        key=lambda i: (
            i["action"] != "blocked",
            not i["problem"],
            i["action"] == "review",
        )
    )
    return dict(observed=snap["observed"], items=items)


def read_snapshot(req: Request, store: Store):
    with store.transaction() as db:
        actor(db, req, True)
        if os.getenv("COLA2_SEED_SYNC_FILE") and not req.app.state.rehearsal:
            row = db.execute("SELECT * FROM seed_sync").fetchone()
            result = (
                json.loads(row["report"])
                if row["report"]
                else dict(observed=None, items=[])
            )
            result.pop("receipts", None)
            for item in result["items"]:
                if now() - result["observed"] > 86400:
                    item["stale"] = True
                    if item["action"] == "review":
                        item.update(action="verify", reason="同步过期，需复核")
            return dict(**result, sync=dict(summary=row["summary"], due=row["due"]))
    path = os.getenv("COLA2_SEED_AUDIT_FILE")
    if not path:
        return dict(observed=None, items=[])
    try:
        doc = json.loads(private(Path(path)))
        return report(doc["snapshot"], doc.get("accounts", []))
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        OverflowError,
        IndexError,
    ):
        fail(409, "SEED_EVIDENCE", "无法读取做种快照，请检查文件权限、格式和采集时间")


@router.get("")
def listing(req: Request, store: Store):
    data = read_snapshot(req, store)
    items = []
    for row in data["items"]:
        item = {
            k: row[k]
            for k in ("id", "missing", "problem", "action", "remaining", "reason")
        }
        account = row.get("account")
        item["title"] = (
            (
                (f"#{account['reference']} · " if account.get("reference") else "")
                + f"{account['site']} {account['release']}"
            )
            if account
            else row["id"]
        )
        items.append(item)
    return dict(data, items=items)


@router.get("/{key}")
def detail(key: str, req: Request, store: Store):
    data = read_snapshot(req, store)
    for row in data["items"]:
        if row["id"] == key:
            return row
    fail(404, "NOT_FOUND", "此任务已不在异常快照中，请重读快照")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--accounts", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    doc = dict(
        snapshot=collect(json.loads(private(args.config))),
        accounts=json.loads(private(args.accounts)) if args.accounts else [],
    )
    report(doc["snapshot"], doc["accounts"])
    with os.fdopen(
        os.open(args.output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w"
    ) as f:
        json.dump(doc, f)


if __name__ == "__main__":
    main()
