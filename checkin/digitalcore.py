"""DigitalCore displays a login streak, not a receipt for a new award."""
import re
from urllib.parse import urlsplit

from .core import Observation, Receipt, safe_path, same_origin


HOME = "https://digitalcore.club/"
STATUS = ".status-row--daily-bonus .daily-bonus-status-item:visible"
CHALLENGE = ('input[name*="captcha" i]:visible, iframe[src*="challenges.cloudflare.com"]:visible, '
             '.g-recaptcha:visible, .h-captcha:visible, .cf-turnstile:visible')


def observe(page, home):
    if home != HOME or not same_origin(page.url, home):
        return Observation("unknown", "站点地址不匹配")
    if page.locator(CHALLENGE).count():
        return Observation("challenge", "需要手动验证")
    if urlsplit(page.url).path == "/login" or page.locator('input[type="password"]:visible').count():
        return Observation("login", "请登录 DigitalCore")
    if not safe_path(page.url, home, "/"):
        return Observation("unknown", "未在站点首页")
    item = page.locator(STATUS)
    if item.count() == 1:
        text = " ".join(item.inner_text().split())
        match = re.fullmatch(r"DAILY LOGIN STREAK Day ([1-7]) of 7 [0-9,]+p weekly total", text, re.I)
        title = item.get_attribute("title")
        if match and (not title or title.startswith(f"Day {match[1]} of 7 ")):
            return Observation("visit", f"连续登录第 {match[1]}/7 天，未核实奖励到账", streak=int(match[1]))
    return Observation("unknown", "未确认首页连续登录天数")


def claim(page, home):
    raise ValueError("DigitalCore 仅核对连续登录状态")


def confirm(before: Observation, after: Observation) -> Receipt:
    return Receipt(False, "连续登录天数不代表奖励已到账")
