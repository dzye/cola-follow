"""Temporary, subscription-scoped evidence. Never change site-wide bindings."""

import re

from .legacy.source_preview import CHINESE, RANGE, SEASON, normalized
from .legacy.subtitles.match import prefix
from .metadata import Lookup


def evidence(hub, sub, policy):
    spec = policy["spec"]
    label = spec.get("query", "").strip()
    trusted = hub.media.get("tmdb_ids", {})
    ident = policy.get("seriesId") or trusted.get(sub["work"])
    year_hint = str(spec.get("year") or "")
    if not ident and not (
        policy.get("restored") and re.fullmatch(r"(?:19|20)\d{2}", year_hint)
    ):
        return None
    if not label or not hub.media.get("tmdb") or spec["kind"] not in ("tv", "anime"):
        return None
    # A user-editable poster link is never authority for a download.
    matches = hub.library.lookup(
        Lookup(object=sub["id"], type="tv", query=label), strict=True
    )
    if not ident:
        ids = {
            m["id"]
            for m in matches
            if m["date"][:4] == year_hint
            and normalized(label)
            in {normalized(m.get(k) or "") for k in ("title", "original")}
        }
        if len(ids) != 1:
            return None
        ident = ids.pop()
    item = next((x for x in matches if x["id"] == ident), None)
    if not item or not re.fullmatch(r"(?:19|20)\d\d", item["date"][:4]):
        return None
    year = item["date"][:4]
    if year_hint and year_hint != "0" and year_hint != year:
        return None
    names = {normalized(item[k]) for k in ("title", "original") if item.get(k)}
    if normalized(label) not in names:
        return None
    for other in matches:
        if other["id"] != ident and (not other["date"] or other["date"][:4] == year):
            names.difference_update(
                normalized(other.get(k, "")) for k in ("title", "original")
            )
    names = {n for n in names if len(n) >= 2 and not n.isdecimal()}
    if not names or normalized(label) not in names:
        return None
    work = sub["work"]
    if work.startswith("pending:tmdb:"):
        work = f"{spec['kind']}:tmdb-{ident}"
    if not work.startswith(spec["kind"] + ":") or trusted.get(work, ident) != ident:
        return None
    return dict(work=work, year=year, names=sorted(names), id=ident)


def matches_release(row, spec):
    proof = spec.get("_series")
    if not proof or row.kind != spec["kind"] or row.kind not in ("tv", "anime"):
        return False
    seasons = {int(a or b) for a, b in SEASON.findall(row.title + " " + row.extra)}
    if seasons != {spec["season"]}:
        return False
    years = set(re.findall(r"(?<!\d)(?:19|20)\d{2}(?!\d)", row.title + " " + row.year))
    if years != {proof["year"]}:
        return False
    # Only the leading title field counts, never a mention in a synopsis.
    extra = re.sub(
        r"^(?:\[[^]]{1,24}\]|【[^】]{1,24}】|(?:国漫|动漫|剧集|动画)[:：])\s*",
        "",
        row.extra.strip(),
    )
    first = re.split(r"\s*[/|｜]|\s+第\s*\d+\s*[季集]|\s+[Ss]\d+\b", extra, maxsplit=1)[
        0
    ]
    if not {normalized(first), normalized(prefix(row.title))}.intersection(
        proof["names"]
    ):
        return False
    declared = RANGE.findall(row.title)
    chinese = CHINESE.findall(row.extra)
    if (
        declared
        and chinese
        and {(int(a), int(b or a)) for a, b in declared}
        != {(int(a), int(b or a)) for a, b in chinese}
    ):
        return False
    return True
