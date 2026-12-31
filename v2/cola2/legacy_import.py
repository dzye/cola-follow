"""Projection of historical evidence. No calls to a downloader or site."""

import re
from collections import Counter, defaultdict
from pathlib import PurePosixPath

from .common import digest, station_key
from .delivery import TRANSFER
from .legacy.clients import standard_video_name
from .legacy.episodes import episode_range
from .legacy_files import file_verdict
from .legacy_snapshot import HASH, encode, inventory, require


def identity(table, r):
    keys = {
        "source_feeds": "site",
        "episodes": "media_id season n",
        "manual_episodes": "media_id season n",
        "observed_packs": "media_id season hash",
        "cleanup_files": "job_id",
        "episode_retries": "job_id",
        "subscription_moves": "subscription_id",
        "cleanup_rules": "subscription_id",
        "source_pending": "hash",
        "pack_pending": "hash",
        "source_health": "hash",
    }
    return encode([r[k] for k in keys.get(table, "id").split()])


NOTES = {
    "renamed": "疑似目录改名 · 候选位置大小一致，待人工确认，禁止复用",
    "files_missing": "已选文件缺失 · 保留防重，禁止复用",
    "size_mismatch": "文件大小不符 · 保留防重，禁止复用",
    "unverified": "缺少可靠文件证据 · 禁止复用",
    "inactive_seed": "未在做种 · 暂停复用并保留防重",
    "incomplete": "下载未完成 · 暂停复用并保留防重",
    "observed": "仅关联快照 · 旧任务缺少归属凭据，禁止接管",
    "instance_changed": "仅关联快照 · 下载器指纹变化，禁止接管",
    "external_pack": "原任务已缺失 · 保留外部合集覆盖，禁止重投",
    "invalid_history": "失效历史 · 保留原集号，不占用替代任务",
    "existing_history": "旧版已有记录 · 下载器未找到原任务，保留防重",
}


def standard(name, row, n):
    ext = PurePosixPath(name).suffix
    return ext.lower() in {
        ".mkv",
        ".mp4",
        ".m4v",
        ".avi",
        ".mov",
        ".ts",
        ".m2ts",
        ".webm",
    } and name == standard_video_name(row["title"], row["season"], n, ext)


def renamed(row, source, name, nums):
    return (
        not row["pack"]
        and len(nums) == 1
        and episode_range(row["label"]) == set(nums)
        and source
        and not source.startswith(".")
        and "/" not in source
        and "\\" not in source
        and PurePosixPath(source).suffix == PurePosixPath(name).suffix
        and standard(name, row, nums[0])
    )


def observation(row, task, guard, snap, nums):
    # No delivery or control rights. Verify the entire historical file set.
    if (
        not nums
        or task["state"] not in ("stalledUP", "uploading", "forcedUP")
        or task["progress"] != 1
    ):
        return "ownership"
    files = task["files"]
    if (
        len(files) != len(nums)
        or any(f["priority"] <= 0 or f["progress"] != 1 for f in files)
        or not all(sum(standard(f["name"], row, n) for f in files) == 1 for n in nums)
    ):
        return "ownership"
    if guard["owner_tag"] and guard["owner_tag"] not in [
        t.strip() for t in task["tags"].split(",")
    ]:
        return "ownership"
    if (
        guard["registered_hash"]
        and guard["registered_hash"].lower() != row["hash"].lower()
    ):
        return "ownership"
    if guard["downloader"] and guard["downloader"] != snap.get("cleanup"):
        return "instance_changed"
    return "observed"


def external_file(task, season, ep):
    if not task or file_verdict(task) != "matched":
        return False
    return (
        sum(
            f["priority"] > 0
            and f["progress"] == 1
            and re.findall(r"(?i)S(\d+)E(\d+)", PurePosixPath(f["name"]).name)
            == [(f"{season:02}", f"{ep:02}")]
            for f in task["files"]
        )
        == 1
    )


def match(row, task, guard, snap, episodes):
    movie = "tag" in row
    if (
        row["state"] != "sent"
        or row.get("replacing")
        or guard.get("requested") is not None
        or guard.get("deleted") is not None
    ):
        return "unsettled"
    if not task:
        return "missing"
    path = row["actual_path"] or row["save_path"]
    if (
        not path.startswith("/")
        or path != task["save_path"]
        or abs((row.get("tried") or row["created"]) - task["added_on"]) > 120
    ):
        return "location"
    if (
        not movie
        and guard
        and not row["pack"]
        and (
            not guard["owner_tag"]
            or guard["legacy"]
            or (guard["downloader"] and guard["downloader"] != snap.get("cleanup"))
        )
    ):
        return observation(row, task, guard, snap, episodes)
    if not movie and (
        not guard
        or guard["legacy"]
        or guard["registered_hash"].lower() != row["hash"].lower()
    ):
        return "ownership"
    tag = row["tag"] if movie else guard["owner_tag"]
    instance = row["downloader"] if movie else guard["downloader"]
    if (
        (instance and instance != snap.get("downloader" if movie else "cleanup"))
        or not tag
        or tag not in [v.strip() for v in task["tags"].split(",")]
    ):
        return "ownership"
    if TRANSFER.get(task["state"], "unknown") in (
        "error",
        "missing",
        "unknown",
        "moving",
        "checking",
    ):
        return "unsettled"
    selected = [f for f in task["files"] if f["priority"] > 0]
    if (
        not selected
        or not episodes
        or (task["progress"] == 1 and any(f["progress"] != 1 for f in selected))
    ):
        return "selection"
    if movie:
        if (
            not row["size_bytes"]
            or sum(f["size"] for f in selected) != row["size_bytes"]
        ):
            return "selection"
    else:
        pack = row["pack"]
        if pack and episodes != [pack["episode"]]:
            return "selection"
        if not pack and (len(selected) != 1 or len(episodes) != 1):
            return "selection"
        if not any(
            (
                f["name"] == guard["source_name"]
                or renamed(row, guard["source_name"], f["name"], episodes)
            )
            and (
                not pack or (pack["index"] == f["index"] and pack["size"] == f["size"])
            )
            for f in selected
        ):
            return "selection"
    return "matched"


def seed_verdict(r, task, snap):
    if r["state"] != "active":
        return "unsettled"
    if not task:
        return "missing"
    if (
        not r["tag"]
        or r["tag"] not in [v.strip() for v in task["tags"].split(",")]
        or r["downloader"] != snap.get("downloader")
        or r["mapping"] != snap.get("cleanup")
        or task.get("auto_tmm")
        or r["path"] != task["save_path"]
        or r["added"] != task["added_on"]
        or abs(r["created"] - task["added_on"]) > 120
    ):
        return "ownership"
    if sum(f["size"] for f in task["files"]) != r["size"]:
        return "selection"
    if task["state"] not in TRANSFER or task["state"] in ("error", "missingFiles"):
        return "unsettled"
    return file_verdict(task)


class Projection:
    def __init__(self, source, rows, snapshot, bindings):
        self.source = source
        self.rows = rows
        self.snap = snapshot
        self.index = inventory(snapshot)
        self.bindings = bindings
        self.owner = self.key("admin")
        self.client = "legacy-" + digest(snapshot["instance"])
        self.coverage = defaultdict(set)
        self.groups = defaultdict(list)
        self.targets = {}
        self.hashes = {h: t["hash"] for h, t in self.index.items()}
        for table, items in rows.items():
            for r in items:
                for field in ("hash", "registered_hash", "previous"):
                    h = r.get(field, "").lower()
                    if h and HASH.fullmatch(h):
                        self.hashes.setdefault(h, h)
        external = set()
        self.retries = {r["job_id"]: r["n"] for r in rows["episode_retries"]}
        for r in rows["manual_episodes"]:
            if external_file(self.index.get(r["hash"].lower()), r["season"], r["n"]):
                external.add(self.place(r, r["n"]))
            self.coverage[self.place(r, r["n"])].add("external")
        pending = {
            self.canonical(r)
            for name in ("source_pending", "pack_pending", "seed_jobs")
            for r in rows[name]
        }
        moves = {r["subscription_id"] for r in rows["subscription_moves"]}
        guards = {r["job_id"]: r for r in rows["cleanup_files"]}
        episodes = defaultdict(list)
        for e in rows["episodes"]:
            episodes[e["job_id"]].append(e)
        for name in ("jobs", "manual_downloads"):
            for r in rows[name]:
                movie = name == "manual_downloads"
                guard = {} if movie else guards.get(r["id"], {})
                nums = [0] if movie else []
                if not movie:
                    for e in episodes[r["id"]]:
                        require(
                            (r["media_id"], r["season"]) == (e["media_id"], e["season"])
                        )
                        nums.append(e["n"])
                h = self.canonical(r) or self.key("unknown", name, r["id"])
                task = self.index.get(r["hash"].lower())
                reason = match(r, task, guard, snapshot, nums)
                if (
                    not task
                    and not movie
                    and not r["replacing"]
                    and guard.get("requested") is None
                    and guard.get("deleted") is None
                ):
                    if r["state"] == "invalid" and not nums and r["id"] in self.retries:
                        reason = "invalid_history"
                    if r["state"] == "existing" and nums:
                        reason = "existing_history"
                    if (
                        r["state"] == "sent"
                        and nums
                        and all(self.place(r, n) in external for n in nums)
                    ):
                        reason = "external_pack"
                if h in pending or guard.get("subscription_id") in moves:
                    reason = "unsettled"
                for n in nums:
                    self.coverage[self.place(r, n)].add(h)
                self.groups[h].append((name, r, guard, nums, reason))
        for h, group in self.groups.items():
            reasons = [g[-1] for g in group if g[-1] != "matched"]
            places = [self.place(r, n) for _, r, _, nums, _ in group for n in nums]
            if (
                (len(group) > 1 and any(reason in NOTES for reason in reasons))
                or len({p[:2] for p in places}) > 1
                or len(set(places)) != len(places)
                or any(
                    len(self.coverage[p]) > 1
                    and not (
                        reasons == ["external_pack"]
                        and self.coverage[p] == {"external", h}
                    )
                    for p in places
                )
            ):
                reasons.insert(0, "conflict")
            if not reasons:
                files = self.index[h]["files"]
                chosen = {f["index"] for f in files if f["priority"] > 0}
                packs = [r["pack"]["index"] for _, r, _, _, _ in group if r.get("pack")]
                if (
                    packs
                    and (
                        len(packs) != len(group)
                        or len(set(packs)) != len(group)
                        or set(packs) != chosen
                    )
                ) or (not packs and len(group) > 1):
                    reasons.append("selection")
            self.targets[h] = reasons[0] if reasons else file_verdict(self.index[h])
        self.seed_status = {
            r["id"]: seed_verdict(r, self.index.get(r["hash"].lower()), snapshot)
            for r in rows["seed_jobs"]
        }
        self.report = dict(
            files=dict(
                Counter(
                    file_verdict(t) for h, t in self.index.items() if t["hash"] == h
                )
            ),
            fileReview=[
                dict(table=name, id=r["id"], reason=file_verdict(self.index[h]))
                for h, group in self.groups.items()
                if h in self.index and file_verdict(self.index[h]) != "matched"
                for name, r, *_ in group
            ],
            protectedHistory=[
                dict(table=name, id=r["id"], reason=self.targets[h])
                for h, group in self.groups.items()
                if self.targets[h] in NOTES
                for name, r, *_ in group
            ],
            independentSeeds=dict(Counter(self.seed_status.values())),
            review=[
                dict(table=name, id=r["id"], reason=self.targets[h])
                for h, group in self.groups.items()
                if self.targets[h] != "matched" and self.targets[h] not in NOTES
                for name, r, *_ in group
            ]
            + [
                dict(table="seed_jobs", id=k, reason=v)
                for k, v in self.seed_status.items()
                if v != "matched"
            ],
            rows={t: len(v) for t, v in rows.items()},
            tasks=dict(Counter(self.targets.values())),
            subscriptions=dict(Counter(self.status(r) for r in rows["subscriptions"])),
            transfers=dict(
                Counter(
                    self.index[h]["state"]
                    for h in self.groups
                    if self.targets[h] == "matched"
                )
            ),
            records=sum(
                max(1, len(nums))
                for group in self.groups.values()
                for _, _, _, nums, _ in group
            ),
            reservedHashes=len(self.hashes),
            coverage=len(self.coverage),
            bindings=len(bindings),
        )

    def key(self, *items):
        return digest(encode([self.source, *items]))

    def canonical(self, r):
        return self.hashes.get(r["hash"].lower())

    def work(self, r):
        key = r["media_id"]
        kind = "movie" if "tag" in r else "series"
        value = self.bindings.get(kind + ":" + key)
        if value is None:
            return "legacy:" + self.key(kind, key)
        require(
            re.fullmatch(r"(movie|tv|anime):[A-Za-z0-9_.-]{1,80}", value)
            and (value.startswith("movie:") == (kind == "movie")),
            "作品映射不匹配",
        )
        return value

    def place(self, r, n):
        return (self.work(r), r.get("season", 0), n)

    @staticmethod
    def status(r):
        return "removed" if r["removed"] else "active" if r["active"] else "paused"

    def write(self, db):
        refs = {}
        db.executemany("INSERT INTO legacy_hashes VALUES(?,?)", self.hashes.items())
        for r in self.rows["subscriptions"]:
            sid = self.key("subscriptions", r["id"])
            refs["subscriptions", r["id"]] = sid
            status = self.status(r)
            work = self.work(r)
            # Preserve every removed generation without occupying the live subscription key.
            if status == "removed":
                work += ":" + sid
            policy = dict(
                legacy=True,
                startMode=r["start_mode"],
                automatic=False,
                quality=r["locked_resolution"] or r["resolution"],
                version=None,
                spec=dict(
                    query=r["media"].get("source_query", ""),
                    kind=r["media"].get("category", "tv"),
                ),
                sources={},
            )
            db.execute(
                """INSERT INTO subscriptions(id,owner,work,season,start,created,checked,title,status,policy,summary)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    sid,
                    self.owner,
                    work,
                    r["season"],
                    r["start_ep"] if r["start_ep"] is not None else 0,
                    r["created"],
                    r["checked"],
                    r["title"],
                    status,
                    encode(policy),
                    "旧库只读 · 未启用调度",
                ),
            )
        for h, group in self.groups.items():
            self.operation(db, h, group, refs)
        for place, keys in self.coverage.items():
            reason = (
                "external"
                if "external" in keys
                else "conflict"
                if len(keys) > 1
                else self.targets[next(iter(keys))]
            )
            db.execute("INSERT INTO legacy_coverage VALUES(?,?,?,?)", (*place, reason))
            if reason == "matched":
                db.execute(
                    "INSERT INTO claims VALUES(?,?,?,?)",
                    (*place, self.key("task", next(iter(keys)))),
                )
        for table, items in self.rows.items():
            for r in items:
                target = refs.get((table, r.get("id")))
                if table == "episodes":
                    target = refs["jobs", r["job_id"]]
                if table == "seed_jobs":
                    target = self.key(table, r["id"])
                    task = self.index.get(r["hash"].lower())
                    db.execute(
                        """INSERT INTO seeds(id,client,hash,site,proof,created,state,note) VALUES(?,?,?,?,?,?,'legacy','旧库只读，保留原状态')""",
                        (
                            target,
                            self.client,
                            r["hash"].lower(),
                            r["site"],
                            encode(
                                dict(
                                    state=r["state"],
                                    snapshot=task,
                                    verdict=self.seed_status[r["id"]],
                                    days=r["days"],
                                )
                            ),
                            r["created"],
                        ),
                    )
                db.execute(
                    "INSERT INTO legacy_rows VALUES(?,?,?,?)",
                    (table, identity(table, r), target, encode(r)),
                )

    def operation(self, db, h, group, refs):
        oid = self.key("task", h)
        task = self.index.get(h)
        verdict = self.targets[h]
        ok = verdict == "matched"
        observed = self.snap["observed"]
        proof = dict(
            owner=self.owner, legacy=True, pack=any(r.get("pack") for _, r, *_ in group)
        )
        if ok:
            files = task["files"]
            size = sum(f["size"] for f in files)
            if size:
                proof["wholeProgress"] = (
                    sum(f["progress"] * f["size"] for f in files) / size
                )
            identities = {
                (r.get("source_site"), r.get("torrent_id")) for _, r, *_ in group
            }
            if len(identities) == 1:
                site, release = identities.pop()
                proof["stationKey"] = station_key(
                    self.snap["instance"],
                    task["hash"],
                    task.get("added_on"),
                    site,
                    release,
                )
        db.execute(
            """INSERT INTO operations(id,client,hash,file_index,state,proof,phase,progress,transfer,checked,note)
            VALUES(?,?,?,-1,?,?,'legacy',?,?,?,?)""",
            (
                oid,
                self.client,
                h,
                "accepted" if ok else "unknown",
                encode(proof),
                task["progress"]
                if ok or verdict in ("observed", "instance_changed")
                else None,
                TRANSFER[task["state"]]
                if ok or verdict in ("observed", "instance_changed")
                else None,
                observed,
                "旧库只读 · 已核对下载器快照"
                if ok
                else NOTES.get(verdict, "旧库只读 · 归属或状态待核对，禁止重投"),
            ),
        )
        db.execute(
            "INSERT INTO legacy_tasks VALUES(?,?,?,?)",
            (oid, verdict, observed, encode(task)),
        )
        for table, r, g, nums, _ in group:
            refs[table, r["id"]] = oid
            for n in nums or [
                self.retries[r["id"]] if verdict == "invalid_history" else 0
            ]:
                rid = self.key(table, r["id"], n)
                db.execute(
                    """INSERT INTO records(id,owner,operation,kind,work,season,episode,created,request_key,payload,title,release,site,pinned,extended,cleaned)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        rid,
                        self.owner,
                        oid,
                        "once" if table == "manual_downloads" else "subscription",
                        *self.place(r, n),
                        r["created"],
                        "legacy:" + rid,
                        rid,
                        r["title"],
                        r["release_name"],
                        r["source_site"] or "旧版",
                        g.get("pinned", 0),
                        g.get("extend_until"),
                        g.get("deleted"),
                    ),
                )
                db.execute(
                    "INSERT OR IGNORE INTO import_baseline VALUES(?,?)", (oid, n)
                )
