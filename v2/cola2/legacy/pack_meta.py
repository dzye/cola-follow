# Ported from app/ at 7d1cb94. No V1 storage or schedulers.
"""Map complete v1 file lists to episodes before changing any qB file priorities."""

import hashlib
import re
import unicodedata

from .clients import MAX_BYTES, Problem

_MAX_FILES = 20000
_VIDEOS = (
    ".mkv",
    ".mp4",
    ".m4v",
    ".avi",
    ".mov",
    ".ts",
    ".m2ts",
    ".webm",
    ".mpg",
    ".mpeg",
    ".wmv",
    ".flv",
    ".rmvb",
    ".vob",
    ".mts",
    ".ogv",
    ".iso",
)


def _decode(data):
    """Bound input size, nesting and allocations independently of hash verification."""
    pos = 0
    remaining = 200000

    def read(depth):
        nonlocal pos, remaining
        remaining -= 1
        if depth > 32 or remaining < 0:
            raise ValueError
        token = data[pos : pos + 1]
        if token.isdigit():
            colon = data.index(b":", pos, pos + 10)
            length = data[pos:colon]
            if not re.fullmatch(rb"0|[1-9][0-9]*", length):
                raise ValueError
            pos = colon + 1 + int(length)
            if pos > len(data):
                raise ValueError
            return data[colon + 1 : pos]
        pos += 1
        if token == b"i":
            end = data.index(b"e", pos, pos + 21)
            number = data[pos:end]
            if not re.fullmatch(rb"0|-?[1-9][0-9]*", number):
                raise ValueError
            pos = end + 1
            return int(number)
        if token not in (b"d", b"l"):
            raise ValueError
        result = {} if token == b"d" else []
        while data[pos : pos + 1] != b"e":
            if token == b"d":
                key = read(depth + 1)
                if not isinstance(key, bytes) or key in result:
                    raise ValueError
                result[key] = read(depth + 1)
            else:
                result.append(read(depth + 1))
        pos += 1
        return result

    try:
        if not isinstance(data, bytes) or len(data) > MAX_BYTES:
            raise ValueError
        output = read(0)
        if pos != len(data) or not isinstance(output, dict):
            raise ValueError
        return output
    except (ValueError, IndexError):
        raise Problem("合集种子元信息损坏或过于复杂") from None


def _component(part):
    if isinstance(part, bytes) and len(part) <= 255:
        part = part.decode("utf-8", "replace")
    if not isinstance(part, str) or not 1 <= len(part) <= 255:
        raise Problem("合集文件路径无效")
    normalized = unicodedata.normalize("NFKC", part).casefold()
    if (
        normalized != normalized.strip()
        or normalized.endswith((".", ".!qb"))
        or normalized == ".unwanted"
        or any(c in normalized for c in "/\\:\ufffd")
        or any(unicodedata.category(c) in ("Cc", "Cf", "Cs") for c in normalized)
        or len(part.encode()) > 255
    ):
        raise Problem("合集含不安全或保留的文件路径")
    return part


def _attributes(entry):
    if (
        not isinstance(entry, dict)
        or entry.get(b"attr", b"") not in (b"", b"p", b"x")
        or any(b"link" in key.lower() for key in entry)
    ):
        raise Problem("合集含链接或无法识别的文件属性")
    return entry.get(b"attr", b"")


_SEASON = re.compile(
    r"(?<![a-z0-9])s(?:eason)?[ ._-]*([0-9]{1,4})(?=ep?[0-9]|[^a-z0-9]|$)"
    r"|第\s*([0-9]{1,4}|[一二三四五六七八九十]+)\s*季"
)
_EPISODE = re.compile(
    r"(?<![a-z0-9])ep?[ ._-]*([0-9]{1,4})(?![a-z0-9])"
    r"|第\s*([0-9]{1,4})\s*[集话話回]"
    r"|\[\s*([0-9]{1,3})\s*\]"
)
_EXTRA = re.compile(
    r"(?<![a-z])(?:sample|trailer|ncop|nced|ova|oad|special|sp)(?![a-z])|预告|花絮"
)


def _check_season(text, season):
    def replace(match):
        number = match[1] or match[2]
        if not number.isdecimal():
            number = "零一二三四五六七八九十".find(number) if len(number) == 1 else -1
        if int(number) != season:
            raise Problem("合集包含其他季的文件")
        return " "

    text = unicodedata.normalize("NFKC", text).casefold()
    if re.search(
        r"(?:(?<![a-z0-9])s(?:eason)?[ ._-]*|第)\d+\s*[-~–—至+&,、]\s*\d+(?:\b|季)",
        text,
    ):
        raise Problem("合集的季号范围不明确")
    return _SEASON.sub(replace, text)


def _episode(stem):
    # Only parse the basename. A folder, torrent title or position is not an episode.
    if _EXTRA.search(stem):
        return None
    if re.fullmatch(r"\s*[0-9]{1,3}\s*", stem):
        return int(stem)
    matches = list(_EPISODE.finditer(stem))
    if len(matches) != 1:
        return None
    match = matches[0]
    # Reject ranges, joined numbers and fractional episodes, but allow years and 1080p.
    if re.search(r"(?<![a-z0-9])\d{1,3}\s*[-~–—至+&,、]\s*$", stem[: match.start()]):
        return None
    tail = stem[match.end() :].lstrip(" ._-~–—至+&,、/[]()")
    if re.match(r"(?:第\s*)?\d", tail) and not re.match(
        r"(?:(?:19|20)\d\d\b|(?:480|576|720|1080|2160|4320)[pi]|[48]k|(?:8|10|12)bit)",
        tail,
    ):
        return None
    return int(match[1] or match[2] or match[3])


def _video_episode(parts, season):
    if any(
        p.casefold() == ".pad" or p.lower().startswith("_____padding_file")
        for p in parts
    ):
        raise Problem("合集视频与填充文件路径冲突")
    for parent in parts[:-1]:
        _check_season(parent, season)
    return _episode(_check_season(parts[-1].rsplit(".", 1)[0], season))


def _add_proofs(info, videos, total, require_pieces):
    # v1 hashes cover the concatenation of *all* files, including padding. Exclude
    # boundary pieces shared with another file which might never be downloaded.
    length, pieces = info.get(b"piece length"), info.get(b"pieces")
    if (
        type(length) is not int
        or not 0 < length < 2**31
        or not isinstance(pieces, bytes)
        or len(pieces) != ((total + length - 1) // length) * 20
    ):
        if require_pieces:
            raise Problem("合集种子的分片表不完整")
        return
    for entry, offset in videos:
        end = offset + entry["size"]
        first = (offset + length - 1) // length
        last = (end + length - 1) // length if end == total else end // length
        if first < last:
            entry["proof"] = {
                "start": first * length - offset,
                "stop": min(last * length, total) - offset,
                "piece_length": length,
                "digest": hashlib.sha256(
                    memoryview(pieces)[20 * first : 20 * last]
                ).hexdigest(),
            }


def _qb_path(name):
    if not isinstance(name, str) or len(name) > 4356:
        raise Problem("qBittorrent 文件路径无效")
    parts = name.removesuffix(".!qB").split("/")
    if ".unwanted" in parts[:-1]:
        parts.remove(".unwanted")
    return [_component(p) for p in parts]


def match_files(manifest, qb_files) -> list[dict]:
    """Match the entire list with either no root or one common root, never by position."""
    error = "qBittorrent 文件清单与合集无法唯一对应"
    if (
        not isinstance(manifest, list)
        or not isinstance(qb_files, list)
        or not qb_files
        or len(qb_files) != len(manifest)
        or len(qb_files) > _MAX_FILES
    ):
        raise Problem(error)
    expected = set()
    for entry in manifest:
        if (
            not isinstance(entry, dict)
            or not isinstance(entry.get("name"), str)
            or entry["name"] in expected
            or type(entry.get("size")) is not int
            or entry["size"] <= 0
        ):
            raise Problem(error)
        expected.add(entry["name"])
    actual, indexes = {}, set()
    for row in qb_files:
        if not isinstance(row, dict):
            raise Problem(error)
        name, size, index = row.get("name"), row.get("size"), row.get("index")
        if (
            type(size) is not int
            or type(index) is not int
            or not 0 <= index < 2**31
            or index in indexes
        ):
            raise Problem(error)
        path = "/".join(_qb_path(name))
        if path in actual:
            raise Problem(error)
        actual[path] = row
        indexes.add(index)

    root = next(iter(actual)).split("/", 1)[0] + "/"
    for prefix in ("", root):
        result = []
        for entry in manifest:
            row = actual.get(prefix + entry["name"])
            if row is None or row["size"] != entry["size"]:
                break
            result.append({**entry, "name": row["name"], "index": row["index"]})
        if len(result) == len(actual):
            return result
    raise Problem(error)
