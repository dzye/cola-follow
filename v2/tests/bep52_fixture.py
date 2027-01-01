"""Tiny private synthetic torrents. All payload bytes are generated locally."""

import hashlib


def metadata(hybrid=False, single=False):
    tree, files, pieces = {}, [], b""
    for name in [b"track.flac"] if single else [b"a.flac", b"b.flac", b"c.flac"]:
        data = name * 3
        tree[name] = {
            b"": {b"length": len(data), b"pieces root": hashlib.sha256(data).digest()}
        }
        files.append({b"path": [name], b"length": len(data)})
        if not single:
            pad = 16384 - len(data)
            files.append(
                {b"path": [b".pad", str(pad).encode()], b"attr": b"p", b"length": pad}
            )
            data += bytes(pad)
        pieces += hashlib.sha1(data).digest()
    info = {
        b"name": b"track.flac" if single else b"Test",
        b"file tree": tree,
        b"meta version": 2,
        b"piece length": 16384,
        b"private": 1,
    }
    if hybrid:
        info[b"pieces"] = pieces
        if single:
            info[b"length"] = len(data)
        else:
            info[b"files"] = files
    return {
        b"info": info,
        b"piece layers": {},
        b"announce": b"https://blue.example.org/announce",
    }
