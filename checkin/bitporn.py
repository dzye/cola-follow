"""Free daily streak reward only. Never enter the bonus shop or games."""
import re
from urllib.parse import urlsplit

from .core import Observation, Receipt, safe_path, same_origin


HOME = "https://bitporn.eu/"
WALLET = 'a[href="/bon"][aria-label^="BON:"]:visible'
CHALLENGE = ('input[name*="captcha" i]:visible, iframe[src*="challenges.cloudflare.com"]:visible, '
             '.g-recaptcha:visible, .h-captcha:visible, .cf-turnstile:visible, [role="dialog"]:visible')
NUMBER = r"(?:[0-9]{1,12}|[1-9][0-9]{0,2}(?:,[0-9]{3}){1,3})"
STREAK = re.compile(r"(?:^|\s)([0-9]{1,6})-day streak(?=\s|$)")
CLAIM = re.compile(r"^Claim: \+([1-9][0-9]{0,8}) BON$")
CLAIMED = re.compile(r"^Claimed today: \+([1-9][0-9]{0,8}) BON$")
CARD = re.compile(r"([0-9]{1,6})-day streak tomorrow: \+[1-9][0-9]{0,8} BON (.+)")


def _balance(link):
    if link.count() != 1 or not safe_path(link.evaluate("a => a.href"), HOME, "/bon"):
        return None
    label = re.fullmatch("BON: (" + NUMBER + ")", link.get_attribute("aria-label") or "")
    value = link.inner_text().strip()
    if not label or not re.fullmatch(NUMBER, value):
        return None
    balance = int(label[1].replace(",", ""))
    return balance if balance == int(value.replace(",", "")) else None


def _button(page, name):
    return page.locator('button[type="button"]:visible').and_(page.get_by_role("button", name=name))


def _card_amount(button, streak, *, claimed=False):
    if button.count() != 1 or not button.is_visible():
        return None
    if not (button.is_disabled() if claimed else button.is_enabled()):
        return None
    label = (CLAIMED if claimed else CLAIM).fullmatch(" ".join(button.inner_text().split()))
    card = button.locator("xpath=parent::div")
    if not label or card.count() != 1:
        return None
    # The surrounding dashboard also contains spins, paid offers, gifts and a raffle.
    match = CARD.fullmatch(" ".join(card.inner_text().split()))
    if not match or int(match[1]) != streak or match[2] != label[0]:
        return None
    if card.locator('button:visible, a:visible, input:visible, [role="button"]:visible').count() != 1:
        return None
    return int(label[1])


def observe(page, home):
    if home != HOME or not same_origin(page.url, home):
        return Observation("unknown", "站点地址不匹配")
    if page.locator(CHALLENGE).count():
        return Observation("challenge", "需要人工确认")
    if urlsplit(page.url).path == "/login" or page.locator('input[type="password"]:visible').count():
        return Observation("login", "请登录 BitPorn")
    if not safe_path(page.url, home, "/"):
        return Observation("unknown", "未在站点首页")
    balance = _balance(page.locator(WALLET))
    label = page.get_by_text(STREAK).filter(visible=True)
    if balance is None or label.count() != 1:
        return Observation("unknown", "余额或连续签到天数不明确")
    days = STREAK.findall(label.inner_text())
    if len(days) != 1:
        return Observation("unknown", "连续签到天数不明确")
    streak = int(days[0])
    if page.get_by_role("button", name=re.compile(r"^Claim(?:ed)?\b", re.I)).count() != 1:
        return Observation("unknown", "未确认唯一的免费签到按钮")
    amount = _card_amount(_button(page, CLAIM), streak)
    if amount is not None:
        return Observation("available", "今日免费签到可领取", amount=amount, balance=balance, streak=streak)
    amount = _card_amount(_button(page, CLAIMED), streak, claimed=True)
    if amount is not None and streak > 0:
        return Observation("claimed", "首页明确显示今日已领取", amount=amount, balance=balance, streak=streak)
    return Observation("unknown", "未确认今日签到卡片状态")


def claim(page, home):
    state = observe(page, home)
    if state.status != "available":
        raise ValueError("未确认今日免费签到可领取")
    button = _button(page, re.compile(rf"^Claim: \+{state.amount} BON$"))
    if (_card_amount(button, state.streak) != state.amount or page.locator(CHALLENGE).count()
            or not safe_path(page.url, HOME, "/")):
        raise ValueError("签到卡片已变化")
    button.click(timeout=7000)


def confirm(before: Observation, after: Observation) -> Receipt:
    if (before.status == "available" and after.status == "claimed"
            and before.amount is not None and before.amount > 0 and after.amount == before.amount
            and before.streak is not None and after.streak == before.streak + 1
            and before.balance is not None and after.balance == before.balance + before.amount):
        return Receipt(True, "连续签到增加一天，BON 余额增量与奖励相符", before.amount)
    return Receipt(False, "签到状态、连续天数或 BON 余额变化未能互相印证，不重复提交")
