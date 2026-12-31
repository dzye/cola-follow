"""Opt-in TMDB check for a public movie. No Cola store, downloader or notification."""

import io
import os
import re
import stat
import tempfile
from pathlib import Path
from xml.etree import ElementTree

from PIL import Image

from cola2.connectors import Hub
from cola2.legacy.clients import Problem
from cola2.metadata import Library, Lookup


def read_token(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise Problem(
            "请先在 ~/.config/cola/tmdb-read-token 保存个人读取令牌"
        ) from None
    with os.fdopen(fd, "rb") as stream:
        st = os.fstat(fd)
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_uid != os.getuid()
            or st.st_mode & 0o077
            or st.st_nlink != 1
        ):
            raise Problem("请使用本人所有的独立普通文件，权限设为 600")
        raw = stream.read(4097)
    if len(raw) > 4096 or not re.fullmatch(
        rb"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+){2}", raw.strip()
    ):
        raise Problem("请只保存 API Read Access Token，不含 Bearer 前缀")
    return raw.strip().decode("ascii")


def check(token):
    lib = Library(Hub(media={"tmdb": token}))
    hits = lib.lookup(Lookup(object="lab", type="movie", query="The Matrix", year=1999))
    if not any(item["id"] == 603 for item in hits):
        raise Problem("按片名和年份检索未命中测试电影")
    movie = lib.lookup(Lookup(object="lab", type="movie", id=603))
    if not movie or movie[0]["date"][:4] != "1999" or not movie[0]["overview"]:
        raise Problem("测试条目的年份或简介不完整")
    poster = lib.image(movie[0]["poster"])
    with Image.open(io.BytesIO(poster)) as img:
        img.load()
    calls = lib.calls
    with tempfile.TemporaryDirectory(prefix="cola2-tmdb-") as tmp:
        root = Path(tmp)
        lib.movie(root, root / "lab.mkv", {"id": 603, "images": True}, lambda _: None)
        doc = ElementTree.parse(root / "lab.nfo")
        if (
            doc.findtext("tmdbid") != "603"
            or doc.findtext("title") != movie[0]["title"]
            or doc.findtext("plot") != movie[0]["overview"]
            or (root / "lab-poster.jpg").read_bytes() != poster
            or lib.calls != calls
        ):
            raise Problem("缓存、海报或 NFO 复核未通过")


if __name__ == "__main__":
    try:
        check(read_token(Path.home() / ".config/cola/tmdb-read-token"))
    except Problem as exc:
        raise SystemExit(str(exc)) from None
    except Exception:
        raise SystemExit("TMDB 验证未完成，请检查网络、令牌与图片服务") from None
    print("TMDB 片名搜索、ID 详情、海报、缓存与临时 NFO 已通过")
