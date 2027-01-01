"""Validate BEP 52 metadata and expose qB's non-padding files in tree order."""

from hashlib import sha256

from . import pack_meta
from .clients import Problem
from .metainfo import torrent_digest

BLOCK = 16384


def check_layer(root, size, length, layers):
    count = (size + length - 1) // length
    layer = layers.get(root)
    if not isinstance(layer, bytes) or len(layer) != count * 32:
        raise Problem("v2 种子缺少完整的文件分片校验表")
    zero = bytes(32)
    unit = BLOCK
    while unit < length:
        zero = sha256(zero + zero).digest()
        unit *= 2
    while len(layer) > 32:
        if len(layer) % 64:
            layer += zero
        layer = b"".join(
            sha256(layer[i : i + 64]).digest() for i in range(0, len(layer), 64)
        )
        zero = sha256(zero + zero).digest()
    if layer != root:
        raise Problem("v2 文件分片校验表与文件根哈希不一致")


def normalize(meta, raw):
    info = meta[b"info"]
    length = info.get(b"piece length")
    layers = meta.get(b"piece layers", {})
    if (
        info.get(b"meta version") != 2
        or not isinstance(layers, dict)
        or type(length) is not int
        or not BLOCK <= length < 2**31
        or length & (length - 1)
    ):
        raise Problem("v2 种子的版本、分片大小或校验表异常")
    checked = {}
    entries = []

    def visit(node, path):
        if not isinstance(node, dict) or not node or list(node) != sorted(node):
            raise Problem("v2 文件树为空、顺序错误或结构异常")
        if b"" not in node:
            for key, child in node.items():
                pack_meta._component(key)
                visit(child, path + [key])
            return
        if not path or len(node) != 1 or len(entries) >= 20000 or path[0] == b".pad":
            raise Problem("v2 文件树包含冲突路径、保留目录或过多文件")
        leaf = node[b""]
        if pack_meta._attributes(leaf) == b"p":
            raise Problem("v2 文件树不能包含显式填充文件")
        size = leaf.get(b"length")
        root = leaf.get(b"pieces root")
        if (
            type(size) is not int
            or not 0 <= size < 2**63
            or (
                size
                and (not isinstance(root, bytes) or len(root) != 32 or not any(root))
            )
            or (not size and b"pieces root" in leaf)
        ):
            raise Problem("v2 文件大小或文件根哈希异常")
        if size > length:
            if root not in checked:
                check_layer(root, size, length, layers)
                checked[root] = size
            elif checked[root] != size:
                raise Problem("v2 文件大小与分片校验表冲突")
        entries.append({b"path": path, b"length": size})

    visit(info.get(b"file tree"), [])
    if layers.keys() != checked.keys():
        raise Problem("v2 分片校验表包含未知文件")
    single = len(entries) == 1 and entries[0][b"path"] == [info[b"name"]]
    v2 = torrent_digest(raw, sha256)
    ids = [v2, v2[:40]]
    extra = {}
    if any(k in info for k in (b"pieces", b"files", b"length")):
        if (b"files" in info) == (b"length" in info):
            raise Problem("混合种子的 v1 文件清单不完整")
        single = b"length" in info
        files = (
            [{b"path": [info[b"name"]], b"length": info[b"length"]}]
            if single
            else info[b"files"]
        )
        if not isinstance(files, list) or len(files) > 40000:
            raise Problem("混合种子的 v1 文件清单异常")
        offset = index = 0
        for file in files:
            attr = pack_meta._attributes(file)
            size, path = file.get(b"length"), file.get(b"path")
            if (
                type(size) is not int
                or not isinstance(path, list)
                or not path
                or path != file.get(b"path.utf-8", path)
            ):
                raise Problem("混合种子的文件路径或大小异常")
            if attr == b"p":
                if (
                    not size
                    or size != (-offset) % length
                    or path[0] != b".pad"
                    or len(path) < 2
                ):
                    raise Problem("混合种子的填充文件未正确对齐")
                for part in path:
                    pack_meta._component(part)
            else:
                if (
                    offset % length
                    or index >= len(entries)
                    or entries[index] != {b"path": path, b"length": size}
                ):
                    raise Problem("混合种子的 v1 和 v2 文件路径、大小或顺序不一致")
                index += 1
            offset += size
        if index != len(entries):
            raise Problem("混合种子的 v1 和 v2 文件数不一致")
        pack_meta._add_proofs(info, [], offset, True)
        extra = dict(paddedSize=offset, paddedCount=len(files))
        ids.append(torrent_digest(raw))
    return entries, dict(
        hash=v2[:40],
        hashes=ids,
        single_file=single,
        pieces=sum((f[b"length"] + length - 1) // length for f in entries),
        **extra,
    )
