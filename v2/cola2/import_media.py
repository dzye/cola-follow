"""Resolve a managed video without handing a downloader path to a remote service."""

import json
import os
import re
from pathlib import Path
from xml.etree import ElementTree as ET

from . import metadata, subtitles
from .legacy.clients import Problem
from .legacy.source_preview import normalized
from .legacy.subtitles import hardsubs, match, media, storage


class Review(Problem):
    """Requires human intervention before another attempt."""


def resolve(hub, r, work):
    proof = json.loads(r["proof"])
    kind = "movie" if proof.get("media_type") == "movie" else "tv"
    if (kind == "movie") != (r["episode"] == 0):
        raise Review("作品类型与集数不一致")
    library = hub.library
    trusted = hub.media.get("tmdb_ids", {}).get(work)
    ident = trusted
    if not ident:
        release = r["release"]
        query = match.prefix(release) or match.prefix(r["title"])
        years = set(re.findall(r"(?<!\d)(?:19|20)\d{2}(?!\d)", release))
        if proof.get("year"):
            years.add(str(proof["year"]))
        if (
            not normalized(query)
            or len(query) > 80
            or len(years) > 1
            or (not years and kind == "movie")
            or re.search(r"(?i)token|passkey|cookie|magnet|http|[/\\@=]", query)
        ):
            raise Review("片名或年份无法确认，请配置可信 TMDB 映射")
        year = next(iter(years), "")

        def exact(item):
            return (not year or item["date"][:4] == year) and normalized(query) in {
                normalized(item["title"]),
                normalized(item["original"]),
            }

        rows = library.lookup(
            metadata.Lookup(
                object=r["id"], type=kind, query=query, year=int(year) if year else None
            ),
            strict=True,
        )
        matches = [i["id"] for i in rows if exact(i)]
        if len(matches) != 1:
            raise Review("未唯一匹配片名和年份，请配置可信 TMDB 映射")
        ident = matches[0]
    details = library.lookup(metadata.Lookup(object=r["id"], type=kind, id=ident))
    if not details or (not trusted and not exact(details[0])):
        raise Review("TMDB 详情与匹配结果不一致")
    item = details[0]
    if item["date"] and not re.fullmatch(
        r"[0-9]{4}(?:-[0-9]{2}-[0-9]{2})?", item["date"]
    ):
        raise Review("TMDB 年份格式无效")
    if kind == "tv":
        s, e = r["season"], r["episode"]
        ep = library.load(
            f"https://api.themoviedb.org/3/tv/{ident}/season/{s}/episode/{e}?language=zh-CN",
            hub.media["tmdb"],
        )
        if (
            (ep.get("season_number"), ep.get("episode_number")) != (s, e)
            or not ep.get("id")
            or not ep.get("name")
        ):
            raise Review("TMDB 季集不符，已停止入库")
        item = dict(
            item,
            season=s,
            episode=e,
            episodeId=ep["id"],
            episodeTitle=ep["name"],
            plot=ep.get("overview") or "",
            aired=ep.get("air_date") or "",
        )
    return item


def sidecars(hub, x, stem, job):
    movie = x["type"] == "movie"
    root = ET.Element("movie" if movie else "episodedetails")
    fields = (
        dict(
            title=x["title"],
            originaltitle=x["original"],
            year=x["date"][:4],
            plot=x["overview"],
            tmdbid=x["id"],
        )
        if movie
        else dict(
            title=x["episodeTitle"],
            showtitle=x["title"],
            season=x["season"],
            episode=x["episode"],
            aired=x["aired"],
            plot=x["plot"],
            tmdbid=x["episodeId"],
        )
    )
    for tag, value in fields.items():
        ET.SubElement(root, tag).text = str(value)
    result = {stem + ".nfo": ET.tostring(root, encoding="utf-8", xml_declaration=True)}
    if x["poster"]:
        result[stem + "-poster.jpg"] = hub.library.image(x["poster"])
    if job["subtitle"]:
        result[stem + ".zh." + job["format"]] = job["subtitle"]
    return result


def local_caption(fd, name):
    # Only attach exact-stem sidecars. Do not borrow another release of the same episode.
    stem = Path(name).stem.casefold()
    options = []
    for entry in sorted(os.listdir(fd)):
        if (
            not entry.casefold().startswith(stem + ".")
            or Path(entry).suffix[1:].lower() not in media.FORMATS
        ):
            continue
        sub = media.parse(storage.read(fd, entry))
        if sub:
            options.append(sub)
    if options:
        return min(options, key=lambda x: subtitles.Policy().languages.index(x["lang"]))
    if storage.existing(fd, name):
        raise Review("有其他外挂字幕，请核对并放置同名中文字幕")


def caption(hub, r, stamp, x):
    path, size, _ = subtitles.locate(hub, r)
    cfg = subtitles.Policy().model_dump()
    with storage.video(path, size) as (src, fd, name):
        if subtitles.stamp(src, r) != stamp:
            raise Review("视频已变化，停止补全")
        v = match.metadata(
            name,
            dict(
                title=x["title"],
                release_name=r["release"],
                season=r["season"],
                label=r["episode"],
                media=dict(
                    original_title=x["original"], tmdb_id=x["id"], year=x["date"][:4]
                ),
            ),
        )
        if (v["episode"] or 0) != r["episode"] or (
            r["episode"] and v["season"] != r["season"]
        ):
            raise Review("文件季集与下载记录不符")
        if not x["original"]:
            v["english"] = x["title"]
        local = local_caption(fd, name)
        if local:
            return local, "已有外挂" + local["lang"]
        duration, tracks, note, audio = media.inspect(src)
        if not note:
            note = hardsubs.detect(src, duration)
        if note:
            if "待确认" in note:
                raise Review(note)
            return {}, "已有内封或内嵌中文"
        if re.search(
            r"硬字幕|内嵌中[字文]|中英双字|hardsub|(?<![a-z])(?:chs|cht)(?![a-z])",
            name + " " + r["release"],
            re.I,
        ):
            raise Review("疑似硬字幕，请核对后再处理")
        refs = media.reference(src, duration, tracks)
        v["english_audio"] = subtitles.english_audio(audio, x)
    options = subtitles.candidates(hub, cfg, {}, v, duration, refs)
    if not options:
        raise Problem("暂未找到合适字幕")
    best = options[0]
    if best["score"] < subtitles.AUTO_SCORE:
        raise Review("字幕低于 85 分，请在个人字幕页确认并保存后重试")
    return best, f"{best['lang']} · {best['score']} 分"
