"""Serve catalog artwork without sharing the administrator's credentials or IP."""
import re
import threading
from functools import lru_cache
from http.client import HTTPException
from urllib import request
from urllib.parse import urljoin, urlsplit

from .clients import NoRedirect, SITE

_SLOTS = threading.BoundedSemaphore(4)
_LIMIT = 1536 * 1024


def load_poster(value):
    # Never fetch a URL supplied by the browser. Only selected HTTPS image
    # origins in COLAPT metadata are supported, without redirects or proxies.
    if not value or len(value) > 2048 or re.search(r"[\\\s\x00-\x1f\x7f]", value):
        return None
    try:
        parts = urlsplit(urljoin(SITE, value))
        if (parts.scheme != "https" or parts.query or parts.fragment
                or not re.fullmatch(r"(?:www\.)?colapt\.com|image\.tmdb\.org|img\d*\.doubanio\.com",
                                    parts.netloc, re.I)
                or not re.fullmatch(r"/[\w./-]+\.(?:jpe?g|webp|png)", parts.path, re.ASCII | re.I)
                or ".." in parts.path):
            return None
        url = parts.geturl()
        if parts.netloc == "image.tmdb.org":
            url = re.sub(r"/t/p/(?:original|w\d+)/", "/t/p/w342/", url)
        with _SLOTS:
            return _fetch(url)
    except (OSError, HTTPException, ValueError):
        return None


@lru_cache(maxsize=24)
def _fetch(url):
    opener = request.build_opener(NoRedirect(), request.ProxyHandler({}))
    with opener.open(url, timeout=5) as res:
        image = res.read(_LIMIT + 1)
        if res.status != 200 or len(image) > _LIMIT:
            return None
    if image.startswith(b"\xff\xd8\xff"):
        return image, "image/jpeg"
    if image.startswith(b"\x89PNG\r\n\x1a\n"):
        return image, "image/png"
    if image.startswith(b"RIFF") and image[8:12] == b"WEBP":
        return image, "image/webp"
    return None
