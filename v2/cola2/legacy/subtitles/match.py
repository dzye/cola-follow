"""Validate identity before spending download quota, then rank the *actual* archive member."""

import re
import unicodedata
from pathlib import PurePosixPath

from .media import EP, YEAR, compare, files, parse


def norm(text):
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", text).casefold())


def prefix(text):
    text = re.sub(r"^\s*(?:\[[^]]+\]|【[^】]+】)[. ]*", "", text)
    return (
        re.split(
            r"(?i)(?<!\d)(?:19|20)\d\d(?!\d)|\bS\d+E?\d*|\d{3,4}p\b|blu[ .-]?ray|web[- .]dl",
            text,
        )[0]
        .replace(".", " ")
        .strip(" -_")
    )


def metadata(name, job):
    stem = PurePosixPath(name).stem
    release = job.get("release_name") or stem
    original = job.get("original") or stem
    match = EP.search(stem)
    episode = (
        int(match[2])
        if match
        else int(job["label"])
        if str(job.get("label", "")).isdigit()
        else None
    )
    season = int(match[1]) if match else job.get("season")
    if episode and not season:
        episode = None
    m = job.get("media", {})
    year = YEAR.search(original) or YEAR.search(release)
    title = job.get("title") or prefix(original) or prefix(release)
    english = m.get("original_title") or prefix(release) or prefix(original)
    return dict(
        title=title,
        english=english,
        year=str(m.get("year") or job.get("year") or (year[0] if year else "")),
        episode=episode,
        season=season,
        original=original,
        release=release,
        imdb_id=m.get("imdb_id"),
        tmdb_id=m.get("tmdb_id"),
    )


def cut(text):
    return {
        k
        for k, pat in {
            "extended": r"extended|加长|加長",
            "director": r"director.?s.cut|导演剪辑",
            "fan": r"fan.cut|白星",
            "theatrical": r"theatrical|院线|剧场版",
        }.items()
        if re.search(pat, text, re.I)
    }


def source(name):
    for k, pat in (
        ("BD", r"blu[ ._-]?ray|bd(rip|remux|mv|\d{3,4}p)"),
        ("WEB", r"\bweb\b|webrip|webdl"),
        ("TV", r"hdtv"),
        ("CAM", r"\bcam\b|hdcam|telesync"),
    ):
        if re.search(pat, name, re.I):
            return k
    return ""


def eligible(v, x, member=""):
    text = " ".join((x["title"], x["release"], member))
    years = set(YEAR.findall(member) or YEAR.findall(x["release"]))
    if not v["episode"] and v["year"] and years and v["year"] not in years:
        return False
    aliases = {norm(t) for t in (v["title"], v["english"], v.get("keyword", ""))} - {""}
    labels = [norm(prefix(t)) for t in (x["title"], x["release"], member)]
    # A short name occurring inside another film's title is insufficient evidence.
    if not any(
        a == label or len(a) > 6 and a in label for a in aliases for label in labels
    ):
        return False
    original = v["original"] + " " + v["release"]
    if cut(original) != cut(text):
        return False
    if v["episode"]:
        want = (v["season"], v["episode"])
        episodes = EP.findall(member) or EP.findall(x["release"])
        if episodes:
            return {(int(a), int(b)) for a, b in episodes} == {want}
        if member and re.search(r"(?i)(?:\bep?|第)\s*0*\d+", member):
            return False
        return (str(x.get("season")), str(x.get("episode"))) == tuple(map(str, want))
    return not EP.search(text)


def rank(v, item, body, name, refs, duration, cfg):
    original = v["original"] + " " + v["release"]
    candidate = item["release"] + " " + name
    note = []
    a, b = source(original), source(name) or source(item["release"])
    groups = set(re.findall(r"-(\w{2,20})(?=[ .]|$)", original, re.ASCII))
    group = any(
        g.lower() not in ("dl", "ray", "rip", "hd", "dts")
        and re.search(r"-" + re.escape(g) + r"(?:[ .]|$)", candidate, re.I)
        for g in groups
    )
    resolution = set(re.findall(r"\d{3,4}p", original.lower())) & set(
        re.findall(r"\d{3,4}p", candidate.lower())
    )
    version = bool(a and a == b)
    ratio, timing = compare(body["starts"], refs)
    language = body["lang"]
    score = (
        45
        + 10 * version
        + 10 * group
        + 5 * bool(resolution)
        + (5 - cfg["languages"].index(language))
    )
    if version:
        note.append(a + " 片源一致")
    elif a and b:
        note.append("片源不同")
    if group:
        note.append("压制组一致")
    if ratio is not None:
        score += round(25 * ratio)
        note.append(timing)
    else:
        note.append("无参照时间轴")
        if (
            version
            and group
            and resolution
            and 0.85 * duration <= body["end"] <= duration + 5
        ):
            score += 20
    if body["end"] < duration * 0.8:
        note.append("字幕结束过早")
    exact = norm(prefix(item["release"])) in {norm(v["title"]), norm(v["english"])} or (
        norm(item["title"]) in {norm(v["title"]), norm(v["english"])} - {""}
    )
    if not exact:
        note.append("片名需复核")
    if not v["episode"] and (not v["year"] or v["year"] not in YEAR.findall(candidate)):
        exact = False
        note.append("年份需复核")
    if (
        not exact
        or not version
        or (ratio is not None and ratio < 0.7)
        or body["end"] < duration * 0.8
    ):
        score = min(score, 84)
    return score, " · ".join(note)


def matches(video, item, blob, duration, refs, cfg):
    members = list(files(item["release"], blob))
    for name, raw in members:
        if video["episode"] and len(members) > 1 and not EP.search(name):
            continue
        if not eligible(video, item, name):
            continue
        body = parse(raw)
        if (
            not body
            or body["format"] not in cfg["formats"]
            or body["lang"] not in cfg["languages"]
            or body["end"] > duration + 30
        ):
            continue
        score, reason = rank(video, item, body, name, refs, duration, cfg)
        yield dict(
            site=item["site"],
            remote=item["id"],
            name=name[:300],
            group=item["group"][:80],
            score=score,
            reason=reason,
            lang=body["lang"],
            format=body["format"],
            data=body["data"],
        )
