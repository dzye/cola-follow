# Ported from app/ at 7d1cb94. No V1 storage or schedulers.
import re
from datetime import datetime


def number(value, maximum=9999):
    if type(value) not in (str, int) or not re.fullmatch(r"[0-9]{1,4}", str(value)):
        return None
    result = int(value)
    return result if result <= maximum else None


def episode_range(value):
    """Read the site's inclusive ranges, including disjoint ranges such as 1-3,5."""
    result = set()
    for part in re.split(r"[,，、]", str(value or "")):
        match = re.fullmatch(
            r"\s*E?(\d{1,4})(?:\s*[-–—~至]\s*E?(\d{1,4}))?\s*", part, re.I
        )
        if not match:
            return set()
        first = int(match[1])
        last = int(match[2] or first)
        if not 1 <= first <= last <= 9999:
            return set()
        result.update(range(first, last + 1))
    return result


def linked_season(media):
    series = media.get("series") or {}
    return number(series.get("season_number"))


def coverage(release, media, season):
    scope = release.get("release_scope") or {}
    linked = linked_season(media)
    if scope:
        if scope.get("category") not in (None, "tv", "anime") or scope.get(
            "anime_type"
        ) in ("movie", "ova", "special"):
            return set()
        raw_season = (
            str(scope["season"]).strip() if scope.get("season") is not None else ""
        )
        match = re.fullmatch(r"S?(\d{1,4})", raw_season, re.I)
        if raw_season and not match:
            return set()
        declared = int(match[1]) if match else linked
        if declared is not None and declared != season:
            return set()
        if declared is not None:
            if scope.get("episodes"):
                return episode_range(scope["episodes"])
            if scope.get("scope") == "complete":
                total = number(media.get("episode_count"))
                return set(range(1, total + 1)) if total else set()
            if scope.get("scope") == "multiple":
                return set()
        elif scope.get("scope") in ("multiple", "complete"):
            return set()

    # Legacy releases without usable scope require an unambiguous single episode.
    title = release.get("release_name") or ""
    if re.search(
        r"完整|全集|全季|合集|\b(?:complete|pack)\b|(?:E\d+|第?\d+集?)\s*[-~–至]\s*(?:S\d+)?E?\d",
        title,
        re.I,
    ):
        return set()
    seasons = {
        int(x)
        for x in re.findall(r"(?<![a-z0-9])S(\d{1,4})(?=E\d|[^a-z0-9]|$)", title, re.I)
    }
    seasons.update(int(x) for x in re.findall(r"第\s*(\d{1,4})\s*季", title))
    if seasons != {season} and (seasons or linked != season):
        return set()
    episodes = re.findall(r"(?<![a-z])EP?(\d{1,4})(?=[^a-z0-9]|$|E\d)", title, re.I)
    episodes += re.findall(r"第\s*(\d{1,4})\s*集", title)
    if len(episodes) != 1 or not int(episodes[0]):
        return set()
    if re.search(r"(?:E\d+|第\d+集)\s*[,，+&、]\s*(?:E|第)?\d", title, re.I):
        return set()
    return {int(episodes[0])}


def published_time(value):
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.timestamp() if parsed.tzinfo else None
    except (ValueError, TypeError, AttributeError, OverflowError):
        return None


def format_episodes(values):
    groups = []
    start = end = None
    for n in sorted(set(values)):
        if end is not None and n != end + 1:
            groups.append(str(start) if start == end else f"{start}–{end}")
            start = None
        if start is None:
            start = n
        end = n
    if start is not None:
        groups.append(str(start) if start == end else f"{start}–{end}")
    return "、".join(groups)
