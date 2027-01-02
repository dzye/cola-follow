"""Derive approved schedules and reconcile already submitted downloads offline."""

import json
import re
from copy import deepcopy
from pathlib import PurePosixPath

from . import connections, connectors, watches
from .catalog import Search
from .common import digest, now
from .legacy.episodes import episode_range
from .legacy.source_registry import GROUPS
from .legacy_import import Projection
from .legacy_snapshot import encode, private, require


def completed_layout(p, rows, table, plan, guards):
    # A partially configured or stopped pack still belongs to its original executor.
    h = plan["hash"].lower()
    t = p.index.get(h)
    is_pack = table == "pack_pending"
    if not (
        plan["armed"]
        and t
        and plan["tag"]
        and plan["tag"] in [v.strip() for v in t["tags"].split(",")]
        and not t.get("auto_tmm")
        and 0 <= now() - p.snap["observed"] <= 300
        and t["state"]
        in (
            "downloading",
            "stalledDL",
            "forcedDL",
            "uploading",
            "stalledUP",
            "forcedUP",
        )
        and plan["downloader"]
        and plan["downloader"] == p.snap.get("cleanup" if is_pack else "downloader")
    ):
        return []
    if any(r["hash"].lower() == h and r["previous"] for r in rows["source_health"]):
        return []
    jobs = [r for r in rows["jobs"] if r["hash"].lower() == h]
    wanted = {}
    for job in jobs:
        g = guards.get(job["id"], {})
        eps = [r["n"] for r in rows["episodes"] if r["job_id"] == job["id"]]
        if not (
            len(eps) == 1
            and eps[0] not in wanted
            and job["state"] == "pending"
            and not job["replacing"]
            and job["tried"]
            and abs(job["tried"] - t["added_on"]) <= 120
            and job["save_path"] == t["save_path"]
            and g.get("subscription_id") == plan["subscription_id"]
            and g.get("owner_tag") == plan["tag"]
            and g.get("registered_hash", "").lower() == h
            and not g["legacy"]
            and not g["pending_tag"]
            and g["requested"] is None
            and g["deleted"] is None
        ):
            return []
        wanted[eps[0]] = job
    layout = json.loads(plan["manifest"])
    files = {f["index"]: f for f in t["files"]}
    if len(layout) != len(files) or {e.get("index") for e in layout} != files.keys():
        return []
    selected = set()
    for e in layout:
        f = files[e["index"]]
        ep = e.get("episode")
        chosen = ep in wanted if is_pack else bool(e.get("dest"))
        if f["size"] != e["size"] or chosen != (f["priority"] > 0):
            return []
        if chosen:
            if (
                ep not in wanted
                or ep in selected
                or f["name"] != (e["name"] if is_pack else e["dest"])
                or ".unwanted" in f["name"].split("/")
            ):
                return []
            selected.add(ep)
        elif f["name"] != e["name"]:
            return []
    return jobs if selected == wanted.keys() else []


def receipts(p):
    """A receipt only acknowledges an existing task. Never issue a second add."""
    rows = deepcopy(p.rows)
    accepted = []
    guards = {v["job_id"]: v for v in rows["cleanup_files"]}
    for table in ("manual_downloads", "jobs"):
        for r in rows[table]:
            if r["state"] != "pending":
                continue
            h = r["hash"].lower()
            t = p.index.get(h)
            movie = table == "manual_downloads"
            g = r if movie else guards.get(r["id"], {})
            tag = g.get("tag" if movie else "owner_tag")
            if not (
                t
                and tag
                and tag in [s.strip() for s in t["tags"].split(",")]
                and not t.get("auto_tmm")
                and t["save_path"] == r["save_path"]
                and abs(t["added_on"] - (r.get("tried") or r["created"])) <= 120
                and t["state"]
                in (
                    "downloading",
                    "stalledDL",
                    "forcedDL",
                    "uploading",
                    "stalledUP",
                    "forcedUP",
                    "queuedDL",
                    "queuedUP",
                )
                and 0 <= now() - p.snap["observed"] <= 300
                and t["files"]
            ):
                continue
            if movie:
                if (
                    not r["downloader"]
                    or r["downloader"] != p.snap.get("downloader")
                    or not r["size_bytes"]
                    or sum(f["size"] for f in t["files"]) != r["size_bytes"]
                    or not all(f["priority"] > 0 for f in t["files"])
                ):
                    continue
            else:
                if (
                    r["replacing"]
                    or g.get("legacy")
                    or g.get("requested") is not None
                    or g.get("deleted") is not None
                    or g.get("registered_hash", "").lower() != h
                    or not r["tried"]
                ):
                    continue
                if any(
                    x["hash"].lower() == h
                    for k in ("source_pending", "pack_pending")
                    for x in rows[k]
                ):
                    continue
                if (
                    not g.get("downloader")
                    or g["downloader"] != p.snap.get("cleanup")
                    or len(t["files"]) != 1
                    or t["files"][0]["name"] != g["source_name"]
                    or not t["files"][0]["priority"]
                ):
                    continue
            accepted.append([table, r["id"]])
            r.update(state="sent", actual_path=t["save_path"])
    settled = []
    for table in ("source_pending", "pack_pending"):
        for plan in rows[table][:]:
            jobs = completed_layout(p, rows, table, plan, guards)
            if not jobs:
                continue
            for job in jobs:
                accepted.append(["jobs", job["id"]])
                job.update(state="sent", actual_path=job["save_path"])
            rows[table].remove(plan)
            settled.append([table, digest(plan["hash"])])
    if not accepted:
        return p
    new = Projection(p.source, rows, p.snap, p.bindings)
    new.username = p.username
    new.preview = digest(encode([p.preview, accepted]))
    if "supplement" in p.report:
        new.report["supplement"] = p.report["supplement"]
    new.report["receipts"] = accepted
    new.report["settled"] = settled
    return new


def plan(p, entries, path, watch_orders):
    cfg = json.loads(private(path)) if path else {}
    require(isinstance(cfg, dict) and not cfg.keys() - {"subscriptions", "watches"})
    choices = cfg.get("subscriptions", {})
    allowed = cfg.get("watches", [])
    require(
        isinstance(choices, dict)
        and isinstance(allowed, list)
        and all(type(i) is int for i in allowed)
    )
    active = {
        str(r["id"]): r
        for r in p.rows["subscriptions"]
        if not r["removed"] and r["active"]
    }
    require(choices.keys() <= active.keys())
    sites = {e["definition"]["id"]: e for e in entries}
    approved = {}
    for k, c in choices.items():
        r = active[k]
        require(
            set(c) - {"colaPacks"} == {"sites", "directory", "interval"}
            and c.get("colaPacks", "off") in ("off", "full", "partial")
            and type(c["interval"]) is int
            and 15 <= c["interval"] <= 1440
        )
        work = p.work(r)
        kind, key = work.split(":", 1)
        order = c["sites"]
        require(
            kind in ("tv", "anime")
            and type(r["start_ep"]) is int
            and r["start_ep"] > 0
            and isinstance(order, list)
            and order
            and len(set(order)) == len(order)
        )
        require("colaPacks" not in c or "cola" in order)
        for site in order:
            e = sites[site]
            require(
                e["enabled"]
                and e["secret"]
                and e["definition"]["adapter"] in ("nexusphp", "colapt")
                and (e["definition"]["kind"] == kind or site in GROUPS.get(kind, []))
            )
        quality = r["locked_resolution"] or r["resolution"]
        require(quality in ("1080p", "2160p", "720p"))
        spec = Search(
            query=r["media"].get("source_query") or r["title"],
            kind=kind,
            season=r["season"],
            sites=order,
            year=str(r["media"].get("year") or ""),
            quality=quality,
            freeOnly=True,
        )
        approved[k] = dict(
            spec=spec.model_dump(),
            quality=quality,
            preferredGroup=r["preferred_group"],
            interval=c["interval"],
            directory=c["directory"],
            key=key,
            mediaId=r["media_id"],
            colaPacks=c.get("colaPacks", "off"),
        )
    subs = {r["id"]: r for r in p.rows["subscriptions"] if not r["removed"]}
    rules = {}
    for r in p.rows["source_watches"]:
        v = json.loads(r["spec"])
        kind = v["kind"]
        sid = int(v["subscription"]) if v.get("subscription") else None
        if sid:
            require(sid in subs)
        order, inherited = watch_orders[r["id"]]
        order = [
            k
            for k in order
            if k in GROUPS.get(kind, []) or sites[k]["definition"]["kind"] == kind
        ]
        follow = v.get("follow", False)
        if follow:
            require(
                sid
                and subs[sid]["season"] == v["season"]
                and subs[sid]["start_ep"]
                and subs[sid]["media"].get("category", "tv") == kind
            )
        eps = sorted(episode_range(v.get("episodes", ""))) if not follow else []
        require(
            len(set(order)) == len(order)
            and (
                not (eps or follow)
                if kind in watches.STANDALONE
                else bool(eps) or follow
            )
        )
        spec = watches.Watch(
            query=v["query"].strip(),
            kind=kind,
            season=v.get("season") or 1,
            quality=(
                subs[sid]["locked_resolution"]
                if sid and subs[sid]["locked_resolution"]
                else v.get("quality") or ""
            ),
            year=str(v.get("year") or ""),
            sites=order,
            followOrder=inherited,
            episodes=eps,
            subscription=p.key("subscriptions", sid) if follow else "",
            interval=r["minutes"],
            verify=bool(r["verify"]),
            freeOnly=v.get("free", False),
        ).model_dump(exclude={"revisions"})
        require(
            watches.normalized(spec["query"])
            and not (kind in ("private", "music") and spec["verify"])
        )
        if inherited:
            spec["sites"].sort()
        enabled = bool(r["active"] and r["id"] in allowed)
        if enabled:
            require(
                all(
                    sites[k]["enabled"]
                    and sites[k]["secret"]
                    and (
                        sites[k]["definition"]["kind"] == kind
                        or k in GROUPS.get(kind, [])
                    )
                    for k in order
                )
            )
        rules[r["id"]] = (spec, enabled)
    require(set(allowed) <= rules.keys())
    feeds = []
    for r in p.rows["source_feeds"]:
        seen = json.loads(r["seen"] or "[]")
        require(
            isinstance(seen, list)
            and len(seen) <= 1000
            and all(re.fullmatch("[0-9a-f]{64}", x) for x in seen)
        )
        urls = (sites.get(r["site"], {}).get("secret") or {}).get("feeds", {})
        if r["fingerprint"] in {digest(url) for url in urls.values()}:
            feeds.append(r)
    require(
        not approved
        or not any(
            p.work(r).startswith("legacy:")
            for t in ("subscriptions", "jobs", "manual_downloads", "manual_episodes")
            for r in p.rows[t]
            if not r.get("removed")
        )
    )
    p.restore = (approved, rules, feeds)
    p.connector_digest = digest(encode(connectors.configuration())) if choices else None
    p.report["continuity"] = dict(
        approved=list(approved),
        held=sorted(active.keys() - approved.keys()),
        watches=len(rules),
        enabled=sum(int(b) for _, b in rules.values()),
        feeds=len(feeds),
        unmatchedFeeds=len(p.rows["source_feeds"]) - len(feeds),
        pending=[
            [name, r["id"]]
            for name in ("manual_downloads", "jobs")
            for r in p.rows[name]
            if r["state"] == "pending"
        ],
    )
    p.preview = digest(encode([p.preview, cfg, p.connector_digest, rules]))


def install(db, store, p):
    approved, rules, feeds = p.restore
    if approved:
        config = connectors.configuration()
        require(digest(encode(config)) == p.connector_digest)
        hub = connectors.Hub(**connections.merged(config, connections.saved(db, store)))
        require(hub.qb)
        for k, c in approved.items():
            sid = p.key("subscriptions", int(k))
            path = c["directory"]
            connections.validate_path(path, hub.path)
            require(str(PurePosixPath(path)) == path)
            order = c["spec"]["sites"]
            sources = {}
            for site in order:
                if site == "cola":
                    require(
                        hub.sites[site].get("media", {}).get(c["mediaId"])
                        == c["spec"]["kind"] + ":" + c["key"]
                    )
                    if c["colaPacks"] != "off":
                        require(
                            db.execute(
                                "UPDATE sites SET packs=? WHERE id='cola' AND packs IN ('off',?)",
                                (c["colaPacks"], c["colaPacks"]),
                            ).rowcount
                            == 1
                        )
                else:
                    require(c["key"] in hub.sites[site].get("series", {}).values())
                db.execute(
                    "UPDATE sites SET follow=1 WHERE id=? AND enabled=1", (site,)
                )
                sources[site] = db.execute(
                    "SELECT revision FROM sites WHERE id=? AND follow=1", (site,)
                ).fetchone()[0]
            policy = dict(
                colaPacks=c["colaPacks"],
                restored=True,
                automatic=True,
                generation=p.key("resume", k),
                version=hub.follow_version(sources),
                sources=sources,
                site=order[0],
                folder=path[len(hub.path) :],
                switch=False,
                **{x: c[x] for x in ("spec", "quality", "interval", "preferredGroup")},
            )
            require(
                db.execute(
                    "UPDATE subscriptions SET policy=?,due=?,summary='已核验来源，等待首次追更' WHERE id=? AND status='active'",
                    (encode(policy), now() + 60, sid),
                ).rowcount
                == 1
            )
    for r in p.rows["source_watches"]:
        spec, enabled = rules[r["id"]]
        wid = p.key("source_watches", r["id"])
        due = now() if r["pending"] else int(r["next_check"])
        db.execute(
            "INSERT INTO watches(id,owner,signature,spec,enabled,due,queued,checked,summary) VALUES(?,?,?,?,?,?,?,?,?)",
            (
                wid,
                p.owner,
                watches.signature(spec),
                encode(spec),
                enabled,
                due if enabled else None,
                ("manual" if r["pending"] == "手动" else "event")
                if enabled and r["pending"]
                else None,
                r["checked"],
                "旧监听已恢复" if enabled else "旧监听暂停",
            ),
        )
        db.execute(
            "UPDATE legacy_rows SET target=? WHERE source_table='source_watches' AND old_key=?",
            (wid, encode([r["id"]])),
        )
    for r in feeds:
        db.execute(
            "INSERT INTO feeds VALUES(?,?,?,?,?,?)",
            (
                r["site"],
                r["fingerprint"],
                r["seen"] or None,
                r["checked"],
                r["next_poll"],
                "沿用旧频道进度",
            ),
        )
