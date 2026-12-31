"""Bounded reads of subtitle archives, text and local video metadata."""

import bisect
import ctypes as ct
import json
import math
import re
import subprocess
import sys
from pathlib import PurePosixPath

from ..clients import Problem

FORMATS = ("ass", "srt", "ssa", "vtt")
VIDEO = {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".ts", ".m2ts", ".webm"}
LIMIT = 4 * 1024 * 1024
YEAR = re.compile(r"(?<!\d)(?:19|20)\d\d(?!\d)")
EP = re.compile(r"(?i)(?<![a-z0-9])s(\d{1,3})[ ._-]*e(\d{1,4})(?!\d)")
TIMES = re.compile(
    r"(?m)^(?:Dialogue:[^,\n]*,|[ \t]*)((?:\d{1,3}:)?\d\d:\d\d[.,]\d{1,3})"
    r"[ \t]*(?:-->|,)[ \t]*((?:\d{1,3}:)?\d\d:\d\d[.,]\d{1,3})",
    re.I,
)


def _archive(data):
    """libarchive streams ZIP and both RAR versions without creating paths or executing tools."""
    lib = ct.CDLL(
        "libarchive.dylib" if sys.platform == "darwin" else "libarchive.so.13"
    )
    ptr = ct.c_void_p

    def bind(name, result, *args):
        fn = getattr(lib, "archive_" + name)
        fn.argtypes, fn.restype = args, result
        return fn

    new = bind("read_new", ptr)
    open_mem = bind("read_open_memory", ct.c_int, ptr, ct.c_char_p, ct.c_size_t)
    next_item = bind("read_next_header", ct.c_int, ptr, ct.POINTER(ptr))
    name_of = bind("entry_pathname", ct.c_char_p, ptr)
    size = bind("entry_size", ct.c_int64, ptr)
    kind = bind("entry_filetype", ct.c_uint, ptr)
    read = bind("read_data", ct.c_ssize_t, ptr, ptr, ct.c_size_t)
    free = bind("read_free", ct.c_int, ptr)
    a, entry = new(), ptr()
    if not a:
        raise Problem("无法分配字幕解压缓冲区")
    try:
        for fmt in ("zip", "rar", "rar5"):
            bind("read_support_format_" + fmt, ct.c_int, ptr)(a)
        if open_mem(a, data, len(data)):
            return
        total = 0
        for _ in range(350):
            code = next_item(a, ct.byref(entry))
            if code == 1 or code < -20 or not entry.value:
                break
            raw = name_of(entry) or b""
            try:
                name = raw.decode()
            except UnicodeError:
                name = raw.decode("gb18030", "replace")
            path = PurePosixPath(name.replace("\\", "/"))
            n = size(entry)
            if (
                kind(entry) != 0o100000
                or path.is_absolute()
                or ".." in path.parts
                or not 0 < n <= LIMIT
                or path.suffix[1:].lower() not in FORMATS
            ):
                continue
            total += n
            if total > 32 * 1024**2:
                break
            buf = ct.create_string_buffer(n + 1)
            if read(a, buf, n + 1) == n:
                yield path.name, buf.raw[:n]
    finally:
        free(a)


def files(name, data):
    if data.startswith((b"PK\x03\x04", b"Rar!\x1a\x07")):
        yield from _archive(data)
    elif len(data) <= LIMIT:
        yield PurePosixPath(name).name, data


def seconds(value):
    parts = value.replace(",", ".").split(":")
    return sum(float(v) * 60**i for i, v in enumerate(reversed(parts)))


def parse(raw):
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = raw.decode("utf-16", "replace")
    else:
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            # Big5 can also decode as GB18030 without an exception.
            choices = [raw.decode(enc, "replace") for enc in ("gb18030", "big5")]
            text = max(
                choices,
                key=lambda t: (
                    len(re.findall("[的你不我好是了有個們这麼在]", t))
                    - t.count("�") * 5
                ),
            )
    if (
        "\x00" in text
        or text.count("�") > len(text) / 100
        or re.search(r"(?im)^\[(fonts|graphics)\]", text)
    ):
        return
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    times = [(seconds(a), seconds(b)) for a, b in TIMES.findall(text)]
    if any(a > b or b > 86400 for a, b in times):
        return
    # Some ASS releases have zero-length cues. Exclude them from scoring without retiming the file.
    times = [(start, end) for start, end in times if start < end]
    if len(times) < 5:
        return
    dialogue = re.sub(r"(?im)^Dialogue:(?:[^,\n]*,){9}", "", text)
    dialogue = re.sub(r"\{[^}\n]*\}|<[^>\n]*>", "", dialogue)
    han = len(re.findall("[一-鿿]", dialogue))
    if han < 20 or len(re.findall("[ぁ-ヿ가-힣]", dialogue)) > han / 2:
        return
    simple = len(re.findall("[这们个没说时还为吗来会过对开从见让]", dialogue))
    trad = len(re.findall("[這們個沒說時還為嗎來會過對開從見讓]", dialogue))
    english = (
        len(re.findall(r"[A-Za-z]{2,} [A-Za-z]{2,}", dialogue)) >= len(times) * 0.25
    )
    lang = ("繁" if trad > simple else "简") + ("英" if english else "中")
    fmt = "srt"
    if re.search(r"(?im)^Dialogue:", text):
        fmt = "ssa" if re.search(r"(?im)^\[V4 Styles\]", text) else "ass"
    elif text.lstrip().startswith("WEBVTT"):
        fmt = "vtt"
    return dict(
        lang=lang,
        format=fmt,
        starts=sorted(a for a, _ in times),
        end=max(b for _, b in times),
        data=text.encode("utf-8"),
    )


def local_input(fd):
    path = ("/dev/fd/" if sys.platform == "darwin" else "/proc/self/fd/") + str(fd)
    return [
        "-protocol_whitelist",
        "file",
        "-format_whitelist",
        "matroska,webm,mov,mp4,m4a,3gp,3g2,mj2,mpegts,avi,mpeg",
        "-probesize",
        "1M",
        "-analyzeduration",
        "1000000",
        "-i",
        path,
    ]


def probe(fd, *args):
    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                *args,
                "-of",
                "json",
                *local_input(fd),
            ],
            pass_fds=(fd,),
            timeout=95,
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        return json.loads(result.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        raise Problem(
            "无法读取视频，请检查 ffprobe、文件完整性和目录权限", "retry"
        ) from None


def main_audio(streams):
    audio = [
        s
        for s in streams
        if s.get("codec_type") == "audio"
        and not s.get("disposition", {}).get("comment")
        and not re.search(
            r"commentary|评论音轨|解说音轨", s.get("tags", {}).get("title", ""), re.I
        )
    ]
    if not audio:
        return ""
    primary = next(
        (s for s in audio if s.get("disposition", {}).get("default")), audio[0]
    )
    language = primary.get("tags", {}).get("language", "").lower()
    return "" if language in ("und", "unk", "mul") else language


def inspect(fd):
    d = probe(
        fd,
        "-show_entries",
        "format=duration:stream=index,codec_name,codec_type:stream_tags=language,title:stream_disposition=default,comment",
    )
    try:
        duration = float(d["format"]["duration"])
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError
    except (ValueError, KeyError, TypeError):
        raise Problem("视频时长未知，请检查下载状态", "retry") from None
    streams = d.get("streams", [])
    tracks = [s for s in streams if s.get("codec_type") == "subtitle"]
    audio = main_audio(streams)
    note = ""
    for item in tracks:
        tags = item.get("tags", {})
        lang = tags.get("language", "").lower()
        if (
            lang in ("chi", "zho", "zh", "cmn", "yue", "chs", "cht")
            or lang.startswith("zh-")
            or re.search(
                r"中文|简体|簡體|繁体|繁體|简英|中英|chinese|mandarin|simplified|traditional",
                tags.get("title", ""),
                re.I,
            )
        ):
            return duration, tracks, "已有内封中文", audio
        if lang in ("", "und") and item.get("codec_name") in (
            "hdmv_pgs_subtitle",
            "dvd_subtitle",
            "dvb_subtitle",
        ):
            note = "图形字幕语言待确认"
    return duration, tracks, note, audio


def reference(fd, duration, tracks):
    if not tracks:
        return []
    windows = ",".join(f"{int(duration * p)}%+22" for p in (0.22, 0.48, 0.71))
    d = probe(
        fd,
        "-select_streams",
        "s",
        "-read_intervals",
        windows,
        "-show_packets",
        "-show_entries",
        "packet=pts_time,size,stream_index",
    )
    for item in sorted(
        tracks, key=lambda x: x.get("tags", {}).get("language") != "eng"
    ):
        times = [
            float(p["pts_time"])
            for p in d.get("packets", [])
            if "pts_time" in p
            and p["stream_index"] == item["index"]
            and not (
                str(p.get("size")) == "30" and item["codec_name"] == "hdmv_pgs_subtitle"
            )
        ]
        if len(times) >= 5:
            return times
    return []


def compare(starts, refs):
    if not refs:
        return None, ""

    def delta(t):
        i = bisect.bisect_left(starts, t)
        return min(starts[max(i - 1, 0) : i + 1], key=lambda x: abs(x - t)) - t

    hits = sum(abs(delta(t)) <= 0.5 for t in refs)
    ratio = hits / len(refs)
    note = f"时间点吻合 {hits}/{len(refs)}"
    if ratio < 0.7 and len(refs) >= 8:
        offsets = sorted((n / 4 for n in range(-80, 81)), key=abs)
        offset = max(offsets, key=lambda v: sum(abs(delta(t + v)) <= 0.3 for t in refs))
        if abs(offset) > 0.5 and sum(
            abs(delta(t + offset)) <= 0.3 for t in refs
        ) >= 0.8 * len(refs):
            note += f"，可能偏移 {offset:+g} 秒"
    return ratio, note
