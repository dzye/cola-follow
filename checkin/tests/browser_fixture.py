"""Run python -m checkin.tests.browser_fixture with an isolated Chromium.

Every document is synthetic. Both browser offline mode and a fail-closed
context route are installed before any page is created.
"""
from datetime import datetime
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urljoin

from checkin import colapt, probe, retrotoon

LOGOUT = '<a href="/logout.php">Logout</a>'
BUTTON = '<button type="button" onclick="console.log(\'fixture-claim\')">{}</button>'
NEXUS = {
    "ptsbao": ("[签到得魔力]", "[签到已得15, 补签卡: 0]"),
    "novahd": ("[签到得魔力]", "[签到已得7, 补签卡: 0]"),
    "lunacd": ("[Attend get bonus]", "[Attend got: 10, card: 0]"),
    "lemonhd": ("[签到得魔力]", "[签到已得100, 补签卡: 0]"),
}
AMOUNTS = {"ptsbao": 15, "novahd": 7, "colapt": 17, "retrotoon": 207, "bitporn": 50, "digitalcore": None,
           "lunacd": 10, "lemonhd": 100}
RT_BUTTON = '<input class="rt-btn rt-btn--primary" type="submit" name="claim" value="🎁 Claim Daily Reward">'
RT_FIELD = '<input type="hidden" name="csrf_token" value="offline">'


def retro_page(done=False, receipt=False):
    content = ("<b>✅ You’ve already claimed today’s reward.</b> Come back tomorrow!" if done else
               f'<form method="post">{RT_FIELD}{RT_BUTTON}</form>')
    banner = ('<div class="rt-banner rt-banner--success">🎁<br>Daily reward claimed! — +207 Bonus Points</div>'
              if receipt else "")
    return LOGOUT + banner + f"""
        <a class="bonus-link" href="bonus.php">Bonus: {207 if done else 0}</a>
        <div class="rt-banner rt-banner--success">Welcome gift</div>
        <div class="rt-form-card"><div class="rt-section-head">🌞 TOON ATTENDANCE</div>
        <button onclick="console.log('unexpected')">Repair</button></div>
        <div class="rt-form-card"><div class="rt-section-head">🎁 Daily Reward</div>
        {content}<div>Your day resets at midnight</div></div>"""


def homepage(name, done=False):
    if name == "colapt":
        stamp = datetime.now(colapt.ZONE).strftime(colapt.STAMP)
        row = f"<li>每周签到 +17 刚刚 <time>{stamp} GMT+8</time></li>" if done else ""
        action = "本周已领" if done else BUTTON.format("签到领可乐")
        return f"""<main><section class="cola-hero" aria-label="核子可乐余额与签到">
            <p>我的核子可乐 <span>{85 if done else 68}</span> 个</p>
            <div class="cola-action{' is-done' if done else ''}">
              <p class="cola-action-name">每周签到 <span>随机 1–30 个</span></p>{action}
            </div>
            <div class="cola-action is-done"><p>每日登录</p><p>+3 今日已领</p></div>
            </section><section aria-label="收支记录"><h2>收支记录</h2>
            <ul>{row}<li>每日登录 +3 今天</li>
            <li>每周签到 +14 18天前 2026-01-10 15:15:34 GMT+8</li></ul></section></main>"""
    if name == "novahd":
        return (f'<div class="nova-userbar-top"><div class="nova-userbar-welcome">{LOGOUT}</div>'
                f'<div class="nova-userbar-links"><a href="attendance.php">{NEXUS[name][int(done)]}</a></div>'
                '</div><div class="nova-home-calendar"><a href="attendance.php">1 未签到</a></div>')
    if name in NEXUS:
        return (f'<div id="info_block">{LOGOUT}<span class="medium">'
                f'<a href="attendance.php">{NEXUS[name][int(done)]}</a></span></div>')
    if name == "retrotoon":
        header = LOGOUT + '<a href="attendance.php">Attendance</a>'
        if done:
            return header + '<a class="bonus-link" href="bonus.php">Bonus: 207</a>'
        return header + """<a class="bonus-link" href="bonus.php">Bonus: 0</a>
            <div class="rt-banner rt-banner--warning">Daily Gift Available!
            You haven't claimed your prize today. <a href="/attendance.php">Claim it now!</a></div>"""
    if name == "bitporn":
        balance = "50" if done else "0"
        action = ('<button type="button" disabled>Claimed today: +50 BON</button>'
                  if done else BUTTON.format("Claim: +50 BON"))
        return f"""<a href="/bon" aria-label="BON: {balance}">{balance}</a>
            <div><div><span>{int(done)}-day streak</span> tomorrow: +60 BON</div>{action}</div>
            <button type="button" onclick="console.log('unexpected')">Spin</button>"""
    if name == "digitalcore":
        return """<div class="status-row--daily-bonus">
            <div class="daily-bonus-status-item" title="Day 3 of 7 total">
            DAILY LOGIN STREAK Day 3 of 7 1,500p weekly total</div></div>"""
    raise ValueError(name)


def check_gift_guards(page):
    for message in ("You have not checked in today", "10 members checked in today",
                    "You signed in today", "Daily gift already claimed yesterday"):
        page.set_content(LOGOUT + f'<div class="rt-banner">{message}</div>')
        assert retrotoon.observe(page, retrotoon.HOME).status == "unknown", message
    for extra, attrs in [
        ('<input type="hidden" name="action" value="buy">', ""),
        ('<input type="hidden" name="repair" value="1">', ""),
        ('<label>Costs 20 BON</label>', ""),
        ("", 'form="shop"'), ("", 'formaction="/repair"'), ("", 'formmethod="get"'),
    ]:
        page.set_content('<form id="shop" action="/shop"></form><form method="post" action="/attendance.php">'
                         + RT_FIELD + extra + RT_BUTTON.replace("<input ", f"<input {attrs} ") + "</form>")
        assert not retrotoon._free_form(page.get_by_role("button"), retrotoon.HOME), (extra, attrs)


def exercise(browser, name, directory):
    home, adapter = probe.SITES[name]
    attendance = urljoin(home, "/attendance.php")
    requests, claims, blocked = [], [], []

    def intercept(route):
        request = route.request
        if request.method == "GET" and request.resource_type == "document" and request.url == home:
            requests.append("home")
            body = homepage(name, bool(claims))
        elif (request.method == "GET" and request.resource_type == "document"
              and request.url == attendance and (name in NEXUS or name == "retrotoon")):
            requests.append("attendance")
            if name in NEXUS:
                claims.append("navigation")
                body = "Attendance recorded"
            else:
                body = retro_page(bool(claims))
        elif name == "retrotoon" and request.method == "POST" and request.url == attendance:
            claims.append("post")
            requests.append("post")
            body = '<script>location.replace("/attendance.php?claimed=1")</script>'
        elif name == "retrotoon" and request.method == "GET" and request.url == attendance + "?claimed=1":
            requests.append("receipt")
            body = retro_page(done=True, receipt=True)
        else:
            blocked.append(request.resource_type)
            return route.abort()
        route.fulfill(content_type="text/html; charset=utf-8",
                      body='<!doctype html><meta charset="utf-8"><link rel="icon" href="data:,">' + body)

    context = browser.new_context(offline=True, service_workers="block", accept_downloads=False,
                                  timezone_id="Asia/Shanghai")
    try:
        context.route("**/*", intercept)
        page = context.new_page()
        page.set_default_timeout(3000)
        page.on("console", lambda m: claims.append("click") if m.text == "fixture-claim"
                else blocked.append("unexpected button") if m.text == "unexpected" else None)
        first = probe.read_home(page, name)
        initial = "visit" if name == "digitalcore" else "available"
        assert first.status == initial, (name, first)
        assert probe.check_once(page, name, first, directory).status == initial
        # A challenge appearing after observation also invalidates a stale offer.
        page.set_content(homepage(name) + '<input name="captcha">')
        challenge = adapter.observe(page, home)
        assert challenge.status == "challenge", (name, challenge)
        assert probe.check_once(page, name, challenge, directory, allow_claim=True).status == "challenge"
        if initial == "available":
            assert probe.check_once(page, name, first, directory, allow_claim=True).status == "changed"
        assert not (directory / f"{name}.attempt").exists()
        assert requests == ["home"] and not claims and not blocked, name
        if name == "retrotoon":
            check_gift_guards(page)
        page.set_content(homepage(name))
        result = probe.check_once(page, name, first, directory, allow_claim=True)
        if name == "digitalcore":
            assert (result.status, result.streak, result.amount) == ("visit", 3, None)
            assert probe.read_home(page, name) == first
            assert not claims and not (directory / f"{name}.attempt").exists()
        else:
            assert (result.status, result.amount) == ("confirmed", AMOUNTS[name]), (name, result)
            after = adapter.observe(page, home)
            assert after.status == "claimed", (name, after)
            if name == "colapt":
                assert (after.daily, after.balance, len(after.rows)) == (3, 85, 2)
            if name == "bitporn":
                assert (after.balance, after.streak) == (50, 1)
            # Use a fresh lock directory to ensure the claimed UI alone prevents a repeat.
            skipped = probe.check_once(page, name, after, directory / "repeat", allow_claim=True)
            assert skipped.status == "claimed" and not (directory / "repeat").exists()
            if name == "retrotoon":
                assert after.balance == 207
                page.goto(home, wait_until="domcontentloaded")
            page.set_content(homepage(name))
            assert probe.check_once(page, name, first, directory, allow_claim=True).status == "locked"
            expected = "navigation" if name in NEXUS else "post" if name == "retrotoon" else "click"
            assert claims == [expected], (name, claims)
        expected = ["home", "attendance", "home"] if name in NEXUS else ["home", "home"]
        if name == "retrotoon":
            expected = ["home", "attendance", "post", "receipt", "home", "attendance", "home"]
        assert requests == expected and not blocked, (name, requests, blocked)
        return result.status
    finally:
        context.close()


def run():
    from playwright.sync_api import sync_playwright
    with TemporaryDirectory() as tmp, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("CHECKIN_BROWSER", "/usr/bin/chromium"),
                                     headless=True, args=["--disable-background-networking",
                                                          "--host-resolver-rules=MAP * ~NOTFOUND"])
        try:
            return {name: exercise(browser, name, Path(tmp)) for name in AMOUNTS}
        finally:
            browser.close()


if __name__ == "__main__":
    print(run())
