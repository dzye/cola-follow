"""RetroToon. Read attendance with GET. Only submit the free daily gift form."""
import re
from urllib.parse import urljoin, urlsplit

from .core import Observation, Receipt, safe_path, same_origin

HOME = "https://retrotoon.world/index.php"
ATTENDANCE = "/attendance.php"
URL = urljoin(HOME, ATTENDANCE)
OFFER = re.compile(r"Daily Gift Available!\s+You haven['’]t claimed your prize today\.\s+Claim it now!", re.I)
ACTION = "🎁 Claim Daily Reward"
DONE = re.compile(r"^✅ You['’]ve already claimed today['’]s reward\.$")
POINTS = re.compile(r"🎁 Daily reward claimed! — \+([1-9][0-9,]*) Bonus Points")
CHALLENGE = ('input[name*="captcha" i]:visible, iframe[src*="challenges.cloudflare.com"]:visible, '
             '.g-recaptcha:visible, .h-captcha:visible, .cf-turnstile:visible, [role=dialog]:visible')


def _logged_in(page):
    return page.locator('a[href*="logout.php"]:visible').evaluate_all(
        "links => links.some(a => a.origin === location.origin && a.pathname === '/logout.php')"
    )


def _balance(page):
    link = page.locator('a.bonus-link:visible')
    if link.count() != 1 or not safe_path(link.evaluate("a => a.href"), HOME, "/bonus.php"):
        return None
    match = re.fullmatch(r"Bonus:\s*([0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)", link.inner_text().strip())
    return int(match[1].replace(",", "")) if match else None


def _card(page):
    title = page.locator(".rt-section-head:visible").filter(has_text=re.compile(r"^\s*🎁\s*Daily Reward\s*$", re.I))
    return page.locator(".rt-form-card:visible").filter(has=title)


def _received(page):
    card = _card(page)
    return (card.count() == 1 and card.locator("b:visible").filter(has_text=DONE).count() == 1
            and page.locator('input[name="claim"]:visible').count() == 0)


def observe(page, home):
    if home != HOME or not same_origin(page.url, home):
        return Observation("unknown", "站点地址不匹配")
    if page.locator(CHALLENGE).count():
        return Observation("challenge", "需要人工验证")
    if urlsplit(page.url).path.endswith("login.php") or not _logged_in(page):
        return Observation("login", "需要登录")
    if safe_path(page.url, home, ATTENDANCE) and _received(page):
        return Observation("claimed", "每日奖励卡片显示今日已领取", balance=_balance(page))
    if not safe_path(page.url, home, "/index.php"):
        return Observation("unknown", "未确认今日奖励状态")
    warnings = page.locator(".rt-banner--warning:visible").filter(has_text="Daily Gift")
    links = page.get_by_role("link", name="Claim it now!", exact=True)
    if warnings.count() == 1 and links.count() == 1:
        offer = warnings.filter(has_text=OFFER).get_by_role("link", name="Claim it now!", exact=True)
        if offer.count() == 1 and offer.evaluate("a => a.href") == URL:
            return Observation("available", "今日礼物可领取", balance=_balance(page))
    if not warnings.count() and not links.count():
        history = page.get_by_role("link", name="Attendance", exact=True)
        if history.count() == 1 and history.evaluate("a => a.href") == URL:
            return Observation("view", "需要查看每日奖励卡片")
    return Observation("unknown", "未找到明确的每日礼物状态")


def read_attendance(page):
    # A missing banner is not a receipt. Follow only the verified read-only calendar link.
    if observe(page, HOME).status != "view":
        return Observation("unknown", "签到入口已变化")
    page.goto(URL, wait_until="domcontentloaded", timeout=30000)
    state = observe(page, HOME)
    return state if state.status in ("claimed", "challenge", "login") else Observation("unknown", "缺少已领证据")


def _free_form(button, home):
    form = button.locator("xpath=ancestor::form[1]")
    if form.count() != 1 or not safe_path(form.evaluate("f => f.action"), home, ATTENDANCE):
        return False
    # Only accept the observed two-control POST. Never inspect the token value.
    return button.evaluate("""b => {
        const f = b.closest('form');
        if (!f || f.method !== 'post' || f.target || f.innerText.trim() ||
            b.form !== f || b.tagName !== 'INPUT' || b.type !== 'submit' || b.name !== 'claim' ||
            b.value.trim() !== '🎁 Claim Daily Reward' || b.disabled ||
            b.matches('[form],[formaction],[formtarget],[formmethod],[formenctype]')) return false;
        const inputs = Array.from(f.elements);
        return inputs.length === 2 && inputs.includes(b) && inputs.some(el =>
            f.contains(el) && el.matches('input[type="hidden"][name="csrf_token"]:not([disabled])'));
    }""")


def claim(page, home):
    if observe(page, home).status != "available":
        raise ValueError("每日礼物当前不可确认")
    page.goto(URL, wait_until="domcontentloaded", timeout=30000)
    if (not safe_path(page.url, home, ATTENDANCE) or page.locator(CHALLENGE).count()
            or not _logged_in(page) or _received(page)):
        return
    card = _card(page)
    button = card.get_by_role("button", name=ACTION, exact=True)
    if (card.count() != 1 or button.count() != 1 or not button.is_visible()
            or not button.is_enabled() or not _free_form(button, home) or page.locator(CHALLENGE).count()):
        return
    button.click(timeout=10000)


def landing(page):
    if (page.url != URL + "?claimed=1" or not _logged_in(page)
            or page.locator(CHALLENGE).count() or not _received(page)):
        return None
    banners = page.locator(".rt-banner--success:visible").all_inner_texts()
    amounts = [int(m[1].replace(",", "")) for t in banners
               if (m := POINTS.fullmatch(" ".join(t.split())))]
    return amounts[0] if len(amounts) == 1 else None


def confirm(before, after):
    if (before.status != "available" or after.status != "claimed" or not after.amount
            or after.balance is None or after.balance < after.amount):
        return Receipt(False, "未同时核实每日回执和刷新后的签到记录，不再尝试")
    if before.balance is not None and after.balance - before.balance != after.amount:
        return Receipt(False, "奖励与余额增量不符，请核实流水")
    return Receipt(True, "每日奖励回执、签到记录与积分余额相符", after.amount)
