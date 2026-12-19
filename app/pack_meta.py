"""Map complete v1 file lists to episodes before changing any qB file priorities."""
import hashlib
import re
import unicodedata

from .clients import MAX_BYTES, Problem


_MAX_FILES = 20000
_VIDEOS = (".mkv", ".mp4", ".m4v", ".avi", ".mov", ".ts", ".m2ts", ".webm",
           ".mpg", ".mpeg", ".wmv", ".flv", ".rmvb", ".vob", ".mts", ".ogv", ".iso")


def _decode(data):
    """Bound input size, nesting and allocations independently of hash verification."""
    pos = 0
    remaining = 200000

    def read(depth):
        nonlocal pos, remaining
        remaining -= 1
        if depth > 32 or remaining < 0:
            raise ValueError
        token = data[pos:pos + 1]
        if token.isdigit():
            colon = data.index(b":", pos, pos + 10)
            length = data[pos:colon]
            if not re.fullmatch(rb"0|[1-9][0-9]*", length):
                raise ValueError
            pos = colon + 1 + int(length)
            if pos > len(data):
                raise ValueError
            return data[colon + 1:pos]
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
        while data[pos:pos + 1] != b"e":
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
    if (normalized != normalized.strip() or normalized.endswith((".", ".!qb"))
            or normalized == ".unwanted" or any(c in normalized for c in "/\\:\ufffd")
            or any(unicodedata.category(c) in ("Cc", "Cf", "Cs") for c in normalized)
            or len(part.encode()) > 255):
        raise Problem("合集含不安全或保留的文件路径")
    return part


def _attributes(entry):
    if (not isinstance(entry, dict) or entry.get(b"attr", b"") not in (b"", b"p", b"x")
            or any(b"link" in key.lower() for key in entry)):
        raise Problem("合集含链接或无法识别的文件属性")
    return entry.get(b"attr", b"")


_SEASON = re.compile(r"(?<![a-z0-9])s(?:eason)?[ ._-]*([0-9]{1,4})(?=ep?[0-9]|[^a-z0-9]|$)"
                     r"|第\s*([0-9]{1,4}|[一二三四五六七八九十]+)\s*季")
_EPISODE = re.compile(r"(?<![a-z0-9])ep?[ ._-]*([0-9]{1,4})(?![a-z0-9])"
                      r"|第\s*([0-9]{1,4})\s*[集话話回]"
                      r"|\[\s*([0-9]{1,3})\s*\]")
_EXTRA = re.compile(r"(?<![a-z])(?:sample|trailer|ncop|nced|ova|oad|special|sp)(?![a-z])|预告|花絮")


def _check_season(text, season):
    def replace(match):
        number = match[1] or match[2]
        if not number.isdecimal():
            number = "零一二三四五六七八九十".find(number) if len(number) == 1 else -1
        if int(number) != season:
            raise Problem("合集包含其他季的文件")
        return " "

    text = unicodedata.normalize("NFKC", text).casefold()
    if re.search(r"(?:(?<![a-z0-9])s(?:eason)?[ ._-]*|第)\d+\s*[-~–—至+&,、]\s*\d+(?:\b|季)", text):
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
    if re.search(r"(?<![a-z0-9])\d{1,3}\s*[-~–—至+&,、]\s*$", stem[:match.start()]):
        return None
    tail = stem[match.end():].lstrip(" ._-~–—至+&,、/[]()")
    if re.match(r"(?:第\s*)?\d", tail) and not re.match(
            r"(?:(?:19|20)\d\d\b|(?:480|576|720|1080|2160|4320)[pi]|[48]k|(?:8|10|12)bit)", tail):
        return None
    return int(match[1] or match[2] or match[3])


def _video_episode(parts, season):
    if any(p.casefold() == ".pad" or p.lower().startswith("_____padding_file") for p in parts):
        raise Problem("合集视频与填充文件路径冲突")
    for parent in parts[:-1]:
        _check_season(parent, season)
    return _episode(_check_season(parts[-1].rsplit(".", 1)[0], season))


def check_single(data, season, episode):
    """Never let a multi-episode v1 release bypass the stopped selection path."""
    info = _decode(data).get(b"info")
    if not isinstance(info, dict) or b"files" not in info:
        return
    files = info[b"files"]
    if not isinstance(files, list) or not 1 <= len(files) <= _MAX_FILES:
        raise Problem("单集种子的文件清单异常", "scope_mismatch")
    try:
        videos = 0
        for entry in files:
            _attributes(entry)
            path = entry.get(b"path")
            if not isinstance(path, list) or not path or entry.get(b"path.utf-8", path) != path:
                raise Problem("单集种子的文件路径不明确")
            parts = [_component(part) for part in path]
            if parts[-1].lower().endswith(_VIDEOS):
                videos += 1
                number = _video_episode(parts, season)
                if videos > 1 or (number is not None and number != episode):
                    raise Problem("标为单集的种子含多个视频或其他集数，已跳过")
    except Problem as exc:
        raise Problem(str(exc), "scope_mismatch") from None


def _add_proofs(info, videos, total, require_pieces):
    # v1 hashes cover the concatenation of *all* files, including padding. Exclude
    # boundary pieces shared with another file which might never be downloaded.
    length, pieces = info.get(b"piece length"), info.get(b"pieces")
    if (type(length) is not int or not 0 < length < 2**31 or not isinstance(pieces, bytes)
            or len(pieces) != ((total + length - 1) // length) * 20):
        if require_pieces:
            raise Problem("合集种子的分片表不完整")
        return
    for entry, offset in videos:
        end = offset + entry["size"]
        first = (offset + length - 1) // length
        last = (end + length - 1) // length if end == total else end // length
        if first < last:
            entry["proof"] = {
                "start": first * length - offset, "stop": min(last * length, total) - offset,
                "piece_length": length,
                "digest": hashlib.sha256(memoryview(pieces)[20 * first:20 * last]).hexdigest(),
            }


def verify_pack_content(entry, video):
    """Verify every entirely contained v1 piece and fingerprint all bytes in one pass."""
    error = "合集分片无法验证，已停止自动清理"
    proof = entry.get("proof") if isinstance(entry, dict) else None
    if not isinstance(proof, dict):
        raise Problem(error)
    size = entry.get("size")
    start, stop, length = (proof.get(k) for k in ("start", "stop", "piece_length"))
    if (any(type(x) is not int for x in (start, stop, length, size))
            or not 0 <= start < stop <= size < 2**63 or not 0 < length < 2**31
            or start >= length or size - stop >= length or (stop < size and (stop - start) % length)
            or (stop - start + length - 1) // length > MAX_BYTES // 20):
        raise Problem(error)
    fingerprint, digest = hashlib.sha256(), hashlib.sha256()

    def consume(count, piece=None):
        while count:
            block = video.read(min(count, 1024 * 1024))
            if not block:
                raise Problem(error)
            fingerprint.update(block)
            if piece is not None:
                piece.update(block)
            count -= len(block)

    try:
        video.seek(0)
        consume(start)
        for pos in range(start, stop, length):
            piece = hashlib.sha1()
            consume(min(length, stop - pos), piece)
            digest.update(piece.digest())
        consume(size - stop)
        if video.read(1) or digest.hexdigest() != proof.get("digest"):
            raise Problem(error)
    except (OSError, ValueError):
        raise Problem(error) from None
    return fingerprint.hexdigest()


def manifest(data: bytes, season: int, episodes: set[int], *, require_pieces=False) -> list[dict]:
    """Return all real files in v1 order, including sidecars for explicit deselection."""
    info = _decode(data).get(b"info")
    files = info.get(b"files") if isinstance(info, dict) else None
    if (not isinstance(files, list) or not 1 <= len(files) <= _MAX_FILES
            or b"length" in info or b"file tree" in info or b"meta version" in info
            or _attributes(info) == b"p"):
        raise Problem("需要可核对完整文件清单的 v1 多文件种子")
    root = _component(info.get(b"name"))
    if info.get(b"name.utf-8", info[b"name"]) != info[b"name"]:
        raise Problem("合集存在不同的顶层目录名")
    _check_season(root, season)
    rows, found, paths = [], set(), []
    videos, total = [], 0
    for entry in files:
        attr = _attributes(entry)
        size, path = entry.get(b"length"), entry.get(b"path")
        if (type(size) is not int or not 0 < size < 2**63 or not isinstance(path, list)
                or not 1 <= len(path) <= 64 or entry.get(b"path.utf-8", path) != path):
            raise Problem("合集文件大小或路径无效")
        offset = total
        total += size
        parts = [_component(p) for p in path]
        name = "/".join(parts)
        if len(name.encode()) > 4096:
            raise Problem("合集文件路径过长")
        video = name.lower().endswith(_VIDEOS)
        # qB hides padding files. Never infer priority indexes from their positions.
        if attr == b"p" or parts[0] == ".pad":
            if video or (attr != b"p" and parts != [".pad", str(size)]):
                raise Problem("合集填充文件标记不明确")
            continue
        paths.append(tuple(unicodedata.normalize("NFC", name).casefold().split("/")))
        episode = None
        if video:
            episode = _video_episode(parts, season)
            if not episode or episode not in episodes or episode in found:
                raise Problem("合集视频的集号不明确、重复或超出站点标注范围")
            found.add(episode)
        rows.append({"name": name, "size": size, "episode": episode})
        if video:
            videos.append((rows[-1], offset))
    if not found or found != episodes:
        raise Problem("合集视频与站点标注的集数无法一一对应")
    # Sorting by component puts a file immediately before any children of that path.
    paths.sort()
    if any(a == b[:len(a)] for a, b in zip(paths, paths[1:])):
        raise Problem("合集文件路径重复或发生冲突")
    _add_proofs(info, videos, total, require_pieces)
    return rows


def _qb_path(name):
    if not isinstance(name, str) or len(name) > 4356:
        raise Problem("qBittorrent 文件路径无效")
    parts = name.removesuffix(".!qB").split("/")
    if ".unwanted" in parts[:-1]:
        parts.remove(".unwanted")
    return [_component(p) for p in parts]


def completed_episodes(files, season):
    """A pack's overall 100% only covers selected files. Verify videos individually."""
    if not isinstance(files, list) or not 1 <= len(files) <= _MAX_FILES:
        raise Problem("无法核对合集文件")
    found, complete, indices = set(), set(), set()
    for row in files:
        if not isinstance(row, dict):
            raise Problem("合集文件信息不完整")
        parts = _qb_path(row.get("name"))
        if not parts[-1].lower().endswith(_VIDEOS) or _EXTRA.search(parts[-1].casefold()):
            continue
        n = _video_episode(parts, season)
        index, size, priority, progress = (row.get(k) for k in ("index", "size", "priority", "progress"))
        if (not n or n in found or type(index) is not int or index < 0 or index in indices
                or type(size) is not int or size <= 0 or type(priority) is not int or priority not in (0, 1, 4, 6, 7)
                or type(progress) not in (int, float) or not 0 <= progress <= 1):
            raise Problem("无法确认合集集号或文件进度")
        found.add(n)
        indices.add(index)
        if priority and progress == 1 and "/".join(parts) == row["name"]:
            complete.add(n)
    return found, complete


def selected_episodes(qb_files, season, episodes) -> set[int]:
    """Use external file priorities only if every declared episode maps uniquely."""
    declared = set(episodes)
    if not isinstance(qb_files, list) or not 1 <= len(qb_files) <= _MAX_FILES:
        return declared
    selected, found = set(), set()
    try:
        for row in qb_files:
            if not isinstance(row, dict):
                return declared
            parts = _qb_path(row.get("name"))
            if not parts[-1].lower().endswith(_VIDEOS):
                continue
            number = _video_episode(parts, season)
            priority, progress = row.get("priority"), row.get("progress")
            if (not number or number in found or number not in declared
                    or type(priority) is not int or priority not in (0, 1, 4, 6, 7)
                    or (not priority and (type(progress) not in (int, float) or not 0 <= progress <= 1))):
                return declared
            found.add(number)
            if priority or progress == 1:
                selected.add(number)
    except Problem:
        return declared
    return selected if found == declared else declared


def match_files(manifest, qb_files) -> list[dict]:
    """Match the entire list with either no root or one common root, never by position."""
    error = "qBittorrent 文件清单与合集无法唯一对应"
    if (not isinstance(manifest, list) or not isinstance(qb_files, list) or not qb_files
            or len(qb_files) != len(manifest) or len(qb_files) > _MAX_FILES):
        raise Problem(error)
    expected = set()
    for entry in manifest:
        if (not isinstance(entry, dict) or not isinstance(entry.get("name"), str)
                or entry["name"] in expected or type(entry.get("size")) is not int or entry["size"] <= 0):
            raise Problem(error)
        expected.add(entry["name"])
    actual, indexes = {}, set()
    for row in qb_files:
        if not isinstance(row, dict):
            raise Problem(error)
        name, size, index = row.get("name"), row.get("size"), row.get("index")
        if (type(size) is not int or type(index) is not int or not 0 <= index < 2**31 or index in indexes):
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
