"""Contracts shared by the browser checks. Never put page text or credentials in reports."""
from dataclasses import dataclass
from urllib.parse import urlsplit


@dataclass(frozen=True)
class Observation:
    status: str
    detail: str = ""
    amount: int | None = None
    daily: int | None = None
    balance: int | None = None
    streak: int | None = None
    rows: tuple = ()


@dataclass(frozen=True)
class Receipt:
    confirmed: bool
    detail: str
    amount: int | None = None


def same_origin(url: str, home: str) -> bool:
    try:
        actual, expected = urlsplit(url), urlsplit(home)
        return bool(expected.hostname and actual.scheme == expected.scheme == "https"
                    and actual.hostname == expected.hostname and actual.port in (None, 443)
                    and expected.port in (None, 443)
                    and actual.username is None and actual.password is None)
    except (ValueError, TypeError):
        return False


def safe_path(url: str, home: str, path: str) -> bool:
    if not same_origin(url, home):
        return False
    actual = urlsplit(url)
    return actual.path == path and not actual.query and not actual.fragment
