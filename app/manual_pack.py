"""Read-only identification of external, completed torrents for an explicit move."""
import json
from pathlib import PurePosixPath

from . import move_guard, pack_meta
from .clients import Problem, info_hash
from .episodes import coverage, format_episodes
from .tracker import Tracker


def _aliases(row):
    # qB may supply an all-zero placeholder for the missing half of a hybrid hash.
    return sorted({value for key in ("hash", "infohash_v1", "infohash_v2")
                   if (value := info_hash(row.get(key))) and value.strip("0")})


def _external_ids(store, sub, aliases, episodes):
    """Only an existing, never submitted observation by this subscription may follow."""
    hashes = json.dumps(aliases)
    with store.db() as db:
        db.execute("BEGIN")
        if db.execute("""WITH aliases AS (SELECT value FROM json_each(?))
                SELECT 1 FROM pack_pending WHERE lower(hash) IN aliases
                UNION ALL
                SELECT 1 FROM manual_episodes WHERE lower(hash) IN aliases AND (media_id<>? OR season<>?)
                UNION ALL
                SELECT 1 FROM subscription_moves m, json_each(m.plan,'$.tasks') t
                WHERE m.subscription_id<>? AND lower(json_extract(t.value,'$.hash')) IN aliases LIMIT 1""",
                (hashes, sub["media_id"], sub["season"], sub["id"])).fetchone():
            raise Problem("该合集已由其他任务预订或正在迁移")
        jobs = db.execute("""WITH aliases AS (SELECT value FROM json_each(?))
            SELECT j.*, c.subscription_id,c.owner_tag,c.registered_hash,c.pending_tag,c.requested,c.deleted,c.legacy
            FROM jobs j LEFT JOIN cleanup_files c ON c.job_id=j.id
            WHERE lower(j.hash) IN aliases OR lower(c.registered_hash) IN aliases
                OR (j.replacement_json<>'' AND CASE WHEN json_valid(j.replacement_json)
                    THEN lower(json_extract(j.replacement_json,'$.new_hash')) IN aliases ELSE 1 END)
            ORDER BY j.id""", (hashes,))
        ids = []
        for job in jobs:
            if (job["state"] != "existing" or job["subscription_id"] != sub["id"]
                    or job["media_id"] != sub["media_id"] or job["season"] != sub["season"]
                    or job["tried"] or job["prepare_new"] or job["replacement_json"] or job["pack_json"]
                    or job["speed_json"] not in ("", "{}") or job["legacy"]
                    or job["owner_tag"] or job["registered_hash"] or job["pending_tag"]
                    or job["requested"] is not None or job["deleted"] is not None):
                raise Problem("该合集关联了其他订阅或可乐追剧的下载任务")
            covered = {r["n"] for r in db.execute("SELECT n FROM episodes WHERE job_id=?", (job["id"],))}
            if not covered or not covered.issubset(episodes):
                raise Problem("该合集的实际选集与下载记录不一致")
            ids.append(job["id"])
        return ids


def _selection(files, season, declared, content):
    # selected_episodes() deliberately falls back to all episodes when uncertain.
    # That is safe for deduplication but must never authorize a move.
    if not isinstance(files, list) or not 2 <= len(files) <= pack_meta._MAX_FILES:
        raise Problem("无法确认手动合集的文件清单")
    found, selected, indices, names = set(), set(), set(), set()
    entries, file_ids = [], []
    for f in files:
        if not isinstance(f, dict):
            raise Problem("手动合集的文件清单不完整")
        name, index, size, priority, progress = (f.get(k) for k in ("name", "index", "size", "priority", "progress"))
        parts = pack_meta._qb_path(name)
        if (type(index) is not int or not 0 <= index < 2**31 or index in indices
                or type(size) is not int or not 0 < size < 2**63 or move_guard.key(name) in names
                or type(priority) is not int or priority not in (0, 1, 4, 6, 7)
                or type(progress) not in (float, int) or not 0 <= progress <= 1
                or (priority and (progress != 1 or "/".join(parts) != name))
                or not PurePosixPath(name).is_relative_to(content)):
            raise Problem("手动合集文件索引、路径、优先级或完成状态异常")
        indices.add(index)
        names.add(move_guard.key(name))
        entries.append([name, size, bool(priority)])
        file_ids.append([name, index, priority])
        if parts[-1].lower().endswith(pack_meta._VIDEOS):
            n = pack_meta._video_episode(parts, season)
            if n not in declared or n in found:
                raise Problem("手动合集的集号重复或与站点标注不符")
            found.add(n)
            if priority:
                selected.add(n)
        else:
            for part in parts:
                pack_meta._check_season(part, season)
    if not selected or found != declared:
        raise Problem("手动合集的集数与站点标注无法一一对应")
    return sorted(selected), sorted(entries), [[i, p] for _, i, p in sorted(file_ids)]


def _candidate(store, sub, qb, row, declared):
    value, aliases = info_hash(row.get("hash")), _aliases(row)
    name, added, tags = row.get("name"), row.get("added_on"), row.get("tags")
    if (value not in aliases or type(added) is not int or added <= 0 or not isinstance(name, str) or not name.strip()
            or not isinstance(tags, str) or any(t.strip().casefold().startswith(("cola-", "colafollow-"))
                                               for t in tags.split(","))
            or row.get("auto_tmm") is not False
            or not isinstance(row.get("state"), str) or row["state"] not in move_guard.SEEDING
            or type(row.get("progress")) not in (int, float) or row["progress"] != 1):
        raise Problem("手动合集已受管理、尚未下载完成或无法确认归属")
    source = move_guard.directory(row.get("save_path"))
    content = PurePosixPath(move_guard.directory(row.get("content_path")))
    if not content.is_relative_to(source):
        raise Problem("手动合集的内容路径与保存目录不一致")
    pack_meta._check_season(name, sub["season"])
    episodes, files, ids = _selection(qb.files(value), sub["season"], declared, content.relative_to(source))
    observed = _external_ids(store, sub, aliases, episodes)
    return dict(hash=value, aliases=aliases, added=added, name=name, source=source,
                subscription_id=sub["id"], media_id=sub["media_id"], season=sub["season"],
                scope=sorted(declared), episodes=episodes, label=format_episodes(episodes),
                selected=sum(entry[2] for entry in files), total=len(files), files=files, file_ids=ids,
                existing_ids=observed, tags=sorted(t.strip() for t in tags.split(",") if t.strip()))


def discover(store, sub, site, qb):
    """Use the exact work + season + torrent hash. A similar filename is never proof."""
    media = json.loads(sub["media_json"])
    if media.get("media_id") != sub["media_id"] or media.get("category") not in ("tv", "anime"):
        raise Problem("订阅缺少可核实的站点作品信息")
    inventory, ambiguous = {}, set()
    for row in qb.find_many().values():
        if not isinstance(row, dict):
            continue
        for alias in _aliases(row):
            if inventory.setdefault(alias, row) != row:
                ambiguous.add(alias)
    if not inventory:
        return []
    tracker = Tracker(store)
    matches = {}
    for work, release in tracker.listings(site, media):
        if (release.get("status") != "approved" or release.get("publication_stage") != "published"
                or not isinstance(release.get("release_scope"), dict)):
            continue
        declared = coverage(release, work, sub["season"])
        if len(declared) < 2:
            continue
        key = info_hash(release.get("info_hash"))
        if not key:
            try:
                detail = tracker.detail(site, release)
            except Problem as exc:
                if exc.code in ("not_found", "gone"):
                    continue
                raise
            scope = detail["release_scope"]
            if (detail["media_id"] != sub["media_id"] or detail["status"] not in (None, "approved")
                    or detail["publication_stage"] not in (None, "published")
                    or (scope is not None and (not isinstance(scope, dict)
                                              or coverage(detail, work, sub["season"]) != declared))):
                continue
            key = info_hash(detail.get("info_hash"))
        row = inventory.get(key)
        if row and not ambiguous.intersection(_aliases(row)) and (canonical := info_hash(row.get("hash"))):
            if matches.setdefault(canonical, (row, declared))[1] != declared:
                ambiguous.add(canonical)
    candidates = []
    for value, (row, declared) in matches.items():
        if value in ambiguous:
            continue
        try:
            candidates.append(_candidate(store, sub, qb, row, declared))
        except Problem as exc:
            if exc.code:
                raise
    return candidates


def verify(store, qb, row, item):
    """Recheck the server-side selection, including aliases and priorities, without site requests."""
    sub = store.current(item["subscription_id"])
    if not sub or not row or info_hash(row.get("hash")) != item["hash"]:
        raise Problem("手动合集或订阅已变化，请重新核对")
    current = _candidate(store, sub, qb, row, set(item["scope"]))
    # The caller checks source and destination independently, including a lost POST response.
    if any(item.get(k) != v for k, v in current.items() if k != "source"):
        raise Problem("手动合集的归属、文件或选集已变化，请重新核对")
