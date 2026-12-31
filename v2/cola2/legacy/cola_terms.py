"""COLAPT advertises a fraction, not a boolean download permission."""

from datetime import datetime, timezone


def free_status(row):
    promo = row.get("promotion")
    if not isinstance(promo, dict):
        return None
    rate = promo.get("download")
    if not isinstance(rate, dict):
        return None
    num, den = rate.get("num"), rate.get("den")
    if type(num) is not int or type(den) is not int or den <= 0 or num < 0:
        return None
    if num:
        return False
    try:
        current = datetime.now(timezone.utc)
        end = datetime.fromisoformat(promo["ends_at"])
        if end <= current:
            return False
        if (
            promo.get("starts_at")
            and datetime.fromisoformat(promo["starts_at"]) > current
        ):
            return False
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    return True


def protection_flag(row):
    flags = [row.get("hit_and_run"), row.get("seed_guard")]
    if any(flag is True for flag in flags):
        return 1
    if all(flag is False for flag in flags):
        return 0
    return None
