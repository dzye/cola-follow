"""Offline evidence review. No downloader writes or title-based ownership."""

import re
from collections import Counter
from copy import deepcopy

from .common import digest
from .legacy_import import Projection, identity
from .legacy_snapshot import encode, frozen, require


def works(rows):
    result = {}
    for table in ("subscriptions", "jobs", "manual_episodes", "manual_downloads"):
        for row in rows[table]:
            movie = table == "manual_downloads"
            key = ("movie:" if movie else "series:") + row["media_id"]
            entry = result.setdefault(
                key, dict(categories=set(), subscriptions=[], jobs=[])
            )
            if table == "subscriptions":
                entry["subscriptions"].append(row["id"])
                kind = row["media"].get("category")
                if kind in ("tv", "anime"):
                    entry["categories"].add(kind)
            if movie:
                entry["categories"].add("movie")
            if table in ("jobs", "manual_downloads"):
                entry["jobs"].append(row["id"])
    for key, entry in result.items():
        kinds = entry["categories"] = sorted(entry["categories"])
        value = key.split(":", 1)[1]
        entry["proposal"] = (
            kinds[0] + ":cola." + value
            if len(kinds) == 1 and re.fullmatch(r"[A-Za-z0-9_.-]{1,75}", value)
            else None
        )
    return result


def corroborate(p, backup):
    """Only restore missing evidence from a separately trusted, frozen prior registration."""
    source, old = frozen(backup)
    require(source != p.source)
    guards = {r["job_id"]: r for r in old["cleanup_files"]}
    jobs = {r["id"]: r for r in old["jobs"]}
    rows = deepcopy(p.rows)
    current = {r["job_id"]: r for r in rows["cleanup_files"]}
    restored = {}
    for h, group in p.groups.items():
        if p.targets[h] not in ("observed", "ownership"):
            continue
        for table, r, g, nums, _ in group:
            if table != "jobs" or not g or r["pack"] or g["legacy"]:
                continue
            n = r["id"]
            prior = guards.get(n)
            if (
                not prior
                or prior["legacy"]
                or prior["requested"] is not None
                or prior["deleted"] is not None
            ):
                continue
            if any(
                jobs[n][k] != r[k]
                for k in (
                    "hash",
                    "media_id",
                    "season",
                    "torrent_id",
                    "created",
                    "save_path",
                    "actual_path",
                )
            ):
                continue
            if g["subscription_id"] != prior["subscription_id"]:
                continue
            keys = ("registered_hash", "owner_tag", "downloader")
            if not all(prior[k] and g[k] in ("", prior[k]) for k in keys):
                continue
            if prior["downloader"] != p.snap.get("cleanup"):
                continue
            current[n].update({k: prior[k] for k in keys})
            restored[n] = h
    probe = Projection(p.source, rows, p.snap, p.bindings)
    for n, h in list(restored.items()):
        if probe.targets[h] != "matched":
            current[n].update(
                next(r for r in p.rows["cleanup_files"] if r["job_id"] == n)
            )
            del restored[n]
    final = Projection(p.source, rows, p.snap, p.bindings)
    require(all(final.targets[h] == "matched" for h in restored.values()))
    final.username = p.username
    final.preview = digest(encode([p.preview, source, sorted(restored)]))
    final.report["supplement"] = dict(source=source, jobs=sorted(restored))
    return final


def review(p):
    catalog = works(p.rows)
    require(len(set(p.bindings.values())) == len(p.bindings), "作品映射重复")
    for key, value in p.bindings.items():
        kinds = catalog[key]["categories"]
        require(not kinds or kinds == [value.split(":")[0]], "作品分类不符")
    refs = set()
    for table in p.rows.values():
        for r in table:
            for field in ("hash", "registered_hash", "previous"):
                task = p.index.get(r.get(field, "").lower())
                if task:
                    refs.add(task["hash"])
    counts = Counter()
    external = []
    for h, t in p.index.items():
        if h != t["hash"]:
            continue
        if h in refs:
            kind = p.targets.get(h, "referenced")
        else:
            kind = (
                "orphan_tag"
                if re.search(
                    r"(?:^|,\s*)cola(?:follow)?-[0-9a-f]{32}(?:,|$)", t["tags"]
                )
                else "external"
            )
            external.append(
                dict(
                    id=digest(h)[:16],
                    kind=kind,
                    state=t["state"],
                    complete=t["progress"] == 1,
                )
            )
        counts[kind] += 1
    return dict(
        works=len(catalog),
        mapped=len(p.bindings),
        tasks=dict(counts),
        protected=external,
    )


def ledger(p):
    data = {}
    for table, rows in p.rows.items():
        values = {digest(identity(table, r)): digest(encode(r)) for r in rows}
        require(len(values) == len(rows))
        data[table] = values
    data["bindings"] = {digest(k): digest(v) for k, v in p.bindings.items()}
    data["inventory"] = {
        digest(h): digest(
            encode(
                {k: v for k, v in t.items() if k not in ("uploaded", "seeding_time")}
            )
        )
        for h, t in p.index.items()
        if h == t["hash"]
    }
    return dict(
        instance=digest(
            encode([p.snap.get(k) for k in ("instance", "downloader", "cleanup")])
        ),
        tables=data,
    )


def delta(before, after):
    require(before["instance"] == after["instance"], "下载器实例变化，禁止沿用基线")
    require(before["tables"].keys() == after["tables"].keys())
    result = {}
    for name, a in before["tables"].items():
        b = after["tables"][name]
        if a != b:
            result[name] = dict(
                added=sorted(b.keys() - a.keys()),
                removed=sorted(a.keys() - b.keys()),
                changed=sorted(k for k in a.keys() & b.keys() if a[k] != b[k]),
            )
    return result
