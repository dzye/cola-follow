"""COLAPT weekly reward. The daily login credit is only an observation."""
from datetime import datetime, timedelta, timezone
import re
from urllib.parse import urlsplit

from .core import Observation, Receipt, safe_path, same_origin


HOME = "https://www.colapt.com/account/cola"
ZONE = timezone(timedelta(hours=8))
STAMP = "%Y-%m-%d %H:%M:%S"
CHALLENGE = re.compile("验证码|人机验证|安全验证|verify you are human", re.I)
CHALLENGE_FIELDS = ('input[name*="captcha" i]:visible, iframe[src*="challenges.cloudflare.com"]:visible, '
                    '.g-recaptcha:visible, .h-captcha:visible, .cf-turnstile:visible')
DONE = re.compile("本周已|已签到|本周签过|已领取|已领过|下次签到|已签过")
WEEKLY = re.compile(r"^每周签到\s*\+\s*(\d{1,2})\s+.{0,65}?(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\b")


def _rows(items):
    # Match a single visible list item at a time. Never borrow another entry's timestamp.
    rows = []
    for text in items:
        line = " ".join(text.split())
        if not line.startswith("每周签到"):
            continue
        match = WEEKLY.match(line)
        if not match:
            return None
        rows.append((int(match[1]), match[2]))
    return tuple(rows)


def _area(page):
    return page.get_by_role("region", name="核子可乐余额与签到", exact=True)


def _button(scope):
    return scope.get_by_role("button", name="签到领可乐", exact=True)


def _challenge(page):
    return (page.get_by_text(CHALLENGE).first.is_visible() or page.get_by_role("dialog").count() > 0
            or page.locator(CHALLENGE_FIELDS).count() > 0)


def observe(page, home):
    if home != HOME or not same_origin(page.url, home):
        return Observation("unknown", "站点地址不匹配")
    if urlsplit(page.url).path == "/login":
        return Observation("login", "请登录 COLAPT")
    if _challenge(page):
        return Observation("challenge", "需要人工确认")
    if not safe_path(page.url, home, "/account/cola"):
        return Observation("unknown", "未进入核子可乐页面")

    area = _area(page)
    ledger = page.get_by_role("main").get_by_role("region", name="收支记录", exact=True)
    if area.count() != 1 or not area.is_visible() or ledger.count() != 1 or not ledger.is_visible():
        return Observation("unknown", "签到区或收支记录尚未就绪")
    # The weekly label also contains the random reward range.
    weekly = area.locator(".cola-action").filter(has_text="每周签到")
    daily = area.locator(".cola-action").filter(has_text="每日登录")
    if weekly.count() != 1 or daily.count() != 1 or not weekly.is_visible() or not daily.is_visible():
        return Observation("unknown", "签到卡片不明确")

    day = re.search(r"\+\s*(\d+)\s*今日已领", daily.inner_text())
    balance = re.search(r"我的核子可乐\s+([0-9][0-9,]*)\s*个", area.inner_text())
    entries = ledger.get_by_role("listitem").all_inner_texts()
    rows = _rows(entries)
    if not day or not entries or rows is None:
        return Observation("unknown", "每日登录或周签流水尚未确认")
    facts = dict(daily=int(day[1]), balance=int(balance[1].replace(",", "")) if balance else None,
                 rows=rows)
    done = (area.locator(".cola-action.is-done").filter(has_text="每周签到").count() == 1
            or DONE.search(weekly.inner_text()))
    button = _button(weekly)
    count = _button(area).count()
    if done and (not count or (count == 1 and button.count() == 1 and button.is_disabled())):
        return Observation("claimed", "今日登录与本周签到均已领取", **facts)
    if not done and count == button.count() == 1 and button.is_visible() and button.is_enabled():
        return Observation("available", "今日登录已领，本周签到可领取", **facts)
    return Observation("unknown", "周签按钮和领取状态无法确认", **facts)


def claim(page, home):
    if observe(page, home).status != "available" or not safe_path(page.url, HOME, "/account/cola"):
        raise ValueError("未确认本周可领取")
    card = _area(page).locator(".cola-action:not(.is-done)").filter(has_text="每周签到")
    button = _button(card)
    if _challenge(page) or button.count() != 1 or not button.is_visible() or not button.is_enabled():
        raise ValueError("签到页面已变化")
    button.click(timeout=7000)


def confirm(before: Observation, after: Observation) -> Receipt:
    if before.status != "available" or after.status != "claimed":
        return Receipt(False, "未确认周签状态从可领取变为已领取")
    fresh = [row for row in after.rows if row not in before.rows]
    if len(fresh) != 1:
        return Receipt(False, "未找到唯一新增的周签流水")
    amount, stamp = fresh[0]
    try:
        timestamp = datetime.strptime(stamp, STAMP).replace(tzinfo=ZONE)
    except ValueError:
        return Receipt(False, "周签流水时间无效")
    if abs((datetime.now(ZONE) - timestamp).total_seconds()) > 600 or not 1 <= amount <= 30:
        return Receipt(False, "周签流水时间或金额不符")
    if before.balance is not None and after.balance is not None and after.balance - before.balance != amount:
        return Receipt(False, "周签流水与余额变化不一致")
    return Receipt(True, "已核实新增的周签流水", amount)
