"""NexusPHP attendance for the supported NexusPHP sites. Opening attendance.php can claim."""
import re
from unicodedata import normalize
from urllib.parse import urljoin, urlsplit

from .core import Observation, Receipt, safe_path, same_origin


HOMES = ("https://www.lunacd.cc/index.php", "https://lemonhd.net/index.php")
BAO, NOVA = "https://ptsbao.club/", "https://pt.novahd.top/"
ATTENDANCE = 'a[href*="attendance.php"]:visible'
LOGOUT = '#info_block a[href*="logout.php"]:visible'
HEADER = "#info_block span.medium > "
CHALLENGE = (
    'input[name*="captcha" i]:visible, input[name="imagestring"]:visible, '
    'iframe[src*="challenges.cloudflare.com"]:visible, .g-recaptcha:visible, '
    '.h-captcha:visible, .cf-turnstile:visible'
)


def _label(text):
    label = " ".join(normalize("NFKC", text).split()).casefold()
    if label.startswith("[") and label.endswith("]"):
        label = label[1:-1].strip()
    if label in ("attend get bonus", "签到得魔力", "簽到得魔力"):
        return Observation("available", "今日可签到")
    match = re.fullmatch(
        r"(?:attend got\s*:|签到已得|簽到已得)\s*([0-9]{1,9})\s*,\s*"
        r"(?:card|补签卡|補簽卡)\s*:\s*[0-9]{1,9}", label,
    )
    if match:
        return Observation("claimed", "首页显示今日已签到", amount=int(match[1]))
    return Observation("unknown", "未识别首页签到文字，已跳过")


def observe(page, home):
    """Read only the homepage. Pending and already signed use the same link."""
    if home not in (*HOMES, BAO, NOVA) or not same_origin(page.url, home):
        return Observation("unknown", "站点地址不匹配")
    if page.locator(CHALLENGE).count():
        return Observation("challenge", "需要手动验证")
    if urlsplit(page.url).path in ("/login.php", "/takelogin.php"):
        return Observation("login", "需要登录")
    if not safe_path(page.url, home, urlsplit(home).path):
        return Observation("unknown", "未在站点首页")
    nova = home == NOVA
    logout = '.nova-userbar-top .nova-userbar-welcome a[href*="logout.php"]:visible' if nova else LOGOUT
    if not page.locator(logout).evaluate_all(
        "links => links.some(a => a.origin === location.origin && a.pathname === '/logout.php')"
    ):
        return Observation("login", "未确认登录状态")
    header = '.nova-userbar-top .nova-userbar-links > ' if nova else HEADER
    link = page.locator(header + ATTENDANCE)
    if (not nova and page.locator(ATTENDANCE).count() != 1) or link.count() != 1:
        return Observation("unknown", "首页没有唯一的签到入口")
    # Validate the resolved target so a different document base cannot change the origin.
    target = link.evaluate("a => a.href")
    if not safe_path(target, home, "/attendance.php") or target != urljoin(home, "/attendance.php"):
        return Observation("unknown", "签到链接不匹配，已跳过")
    state = _label(link.inner_text())
    if nova and state.status == "available" and page.locator('.nova-home-panel-head a:visible').filter(
            has_text=re.compile("今日已[签簽]")).count():
        return Observation("unknown", "首页签到状态冲突，跳过")
    return state


def claim(page, home):
    if observe(page, home).status != "available":
        raise ValueError("未确认今日可签，未访问签到页")
    # One navigation only. Never reload this page, follow a repair link, or submit a form.
    page.goto(urljoin(home, "/attendance.php"), wait_until="domcontentloaded", timeout=30000)


def confirm(before: Observation, after: Observation) -> Receipt:
    if before.status == "available" and after.status == "claimed" and after.amount is not None:
        return Receipt(True, "首页已从待签到变为已签到", amount=after.amount)
    return Receipt(False, "没有确认新的签到记录，不重复提交")
