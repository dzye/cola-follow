import hashlib

from .clients import Problem


def torrent_digest(data, digest=hashlib.sha1):
    """Hash the original bencoded info dictionary without decoding and re-encoding it."""
    def string_at(pos):
        colon = data.index(b":", pos, pos + 12)
        size = data[pos:colon]
        if not size.isdigit():
            raise ValueError
        end = colon + 1 + int(size)
        if end > len(data):
            raise ValueError
        return colon + 1, end

    def skip(pos, depth):
        if depth > 80:
            raise ValueError
        token = data[pos:pos + 1]
        if token.isdigit():
            return string_at(pos)[1]
        if token == b"i":
            end = data.index(b"e", pos + 1, pos + 30)
            int(data[pos + 1:end])
            return end + 1
        if token not in (b"d", b"l"):
            raise ValueError
        pos += 1
        while data[pos:pos + 1] != b"e":
            if token == b"d":
                pos = string_at(pos)[1]
            pos = skip(pos, depth + 1)
        return pos + 1

    try:
        if not data.startswith(b"d"):
            raise ValueError
        pos, actual = 1, None
        while data[pos:pos + 1] != b"e":
            start_key, end_key = string_at(pos)
            end_value = skip(end_key, 0)
            if data[start_key:end_key] == b"info":
                if actual is not None or data[end_key:end_key + 1] != b"d":
                    raise ValueError
                actual = digest(memoryview(data)[end_key:end_value]).hexdigest()
            pos = end_value
        if pos != len(data) - 1 or actual is None:
            raise ValueError
        return actual
    except (ValueError, IndexError):
        raise Problem("种子内容与站点哈希不符或文件损坏，本次没有提交给下载器") from None


def verify_torrent(data, expected):
    if torrent_digest(data, hashlib.sha1 if len(expected) == 40 else hashlib.sha256) != expected:
        raise Problem("种子内容与站点哈希不符或文件损坏，本次没有提交给下载器")
