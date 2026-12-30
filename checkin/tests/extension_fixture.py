"""Offline Chromium checks for the two extension injection functions.

Run python -m checkin.tests.extension_fixture. No extension, profile or site
credentials are loaded. Chromium receives only documents supplied by this test.
"""
import os
from pathlib import Path
import time
from urllib.parse import urljoin

from checkin import probe
from checkin.tests.browser_fixture import AMOUNTS, NEXUS, RT_BUTTON, RT_FIELD, homepage, retro_page

CHROME = Path(__file__).resolve().parents[1] / "runner"
FIELDS = {"amount", "balance", "streak", "daily", "weeklyAt"}
CAPTCHA = '<input name="captcha">'


def invalid_home(site, html):
    if site == "colapt":
        yield html.replace("签到领可乐", "补签")
        yield html.replace("今日已领", "待领取")
        yield html.replace("+14 18天前", "+14</li><li>每日登录 +3 今天")
        yield html.replace("</button>", "</button><button>签到领可乐</button>")
    elif site == "retrotoon":
        yield html.replace("Claim it now!", "Buy now!")
        yield html.replace('href="/attendance.php"', 'href="/attendance.php?action=repair"')
        yield homepage(site, True).replace("Attendance", "Unknown")
    elif site == "bitporn":
        yield html.replace("Claim: +50 BON", "Spin")
        yield html.replace("Claim: +50 BON", "Claim: +50 BON (cost 20 BON)")
        yield html.replace("tomorrow:", "<a href='/shop'>Buy</a> tomorrow:")
    elif site in NEXUS:
        yield html.replace("attendance.php", "attendance.php?action=repair")
        yield html.replace("attendance.php", "https://elsewhere.invalid/attendance.php")
        yield html.replace("nova-userbar-links" if site == "novahd" else "medium", "advertisement")
        if site == "novahd":
            yield html+'<div class="nova-home-panel-head"><a href="attendance.php">今日已签到</a></div>'
            yield html+'<div class="nova-home-calendar"><a class="is-today is-done">30 +7</a></div>'
    else:
        yield html.replace("daily-bonus-status-item", "other")
        yield html.replace('title="Day 3', 'title="Day 4')


def exercise(browser, site):
    home = probe.SITES[site][0]
    calendar = urljoin(home, "/attendance.php")
    receipt = calendar + "?claimed=1"
    script, function = (("weekly.js", "inspectTwo") if site in ("colapt", "retrotoon")
                        else ("sites.js", "inspectFour"))
    source = (CHROME / script).read_text(encoding="utf-8")
    # Capture real DOM clicks. Suppress link navigation and form submission
    # so only the fixture controls the next document, even on regression.
    evaluate = """([site, act]) => {
        %s
        const clicks = [], submits = [];
        function click(e) {
            const el = e.target;
            clicks.push(el.tagName + ':' + (el.name || el.innerText.trim()));
            if (el.closest("a")) e.preventDefault();
        }
        function submit(e) { e.preventDefault(); submits.push(e.submitter.name); }
        document.addEventListener('click', click, true);
        document.addEventListener('submit', submit, true);
        try { return [%s(site, act), clicks, submits]; }
        finally {
            document.removeEventListener('click', click, true);
            document.removeEventListener('submit', submit, true);
        }
    }""" % (source, function)

    context = browser.new_context(offline=True, service_workers="block", accept_downloads=False,
                                  timezone_id="Asia/Shanghai")
    pending, blocked = [], []

    def intercept(route):
        req = route.request
        if (pending and req.resource_type == "document" and req.method == "GET"
                and req.url == pending[0][0]):
            _, body = pending.pop()
            route.fulfill(content_type="text/html; charset=utf-8",
                          body='<!doctype html><meta charset="utf-8"><link rel="icon" href="data:,">' + body)
        else:
            blocked.append(req.resource_type)
            route.abort()

    def show(url, html):
        assert not pending
        pending.append((url, html))
        page.goto(url, wait_until="load")
        assert not pending and page.url == url, site

    def check(status, act=False, target=None, **facts):
        result, clicks, submits = page.evaluate(evaluate, [site, act])
        assert clicks == ([target] if target else []), (site, status, clicks)
        assert submits == (["claim"] if target == "INPUT:claim" else []), (site, submits)
        assert result["status"] == status, (site, status, result["status"])
        assert set(result) <= FIELDS | {"status"} and all(
            type(result[k]) is int for k in result if k != "status"), site
        for key, value in facts.items():
            assert result.get(key) == value, (site, status, key)
        assert not blocked, (site, blocked)
        return result

    try:
        context.route("**/*", intercept)
        page = context.new_page()
        page.set_default_timeout(4000)
        html = homepage(site)
        show(home, html)
        before = check("visit" if site == "digitalcore" else "available")
        page.set_content(html + CAPTCHA)
        check("challenge", act=True)
        for unsafe in invalid_home(site, html):
            page.set_content(unsafe)
            check("unknown", act=True)
        page.set_content(html)

        if site == "digitalcore":
            assert check("visit", act=True, streak=3) == before and "amount" not in before
            show(home, homepage(site, True))
            check("visit", act=True, streak=3)
            return "visit"

        if site == "retrotoon":
            check("available", act=True, balance=0)  # Never click on the homepage.
            form = retro_page()
            show(calendar, form)
            check("available", balance=0)
            page.set_content(form + CAPTCHA)
            check("challenge", act=True)
            for unsafe in (
                form.replace(RT_FIELD, ""), form.replace(RT_BUTTON, ""),
                form.replace(RT_FIELD, RT_FIELD + '<input type="hidden" name="repair">'),
                form.replace(RT_BUTTON, "Costs 20 BON" + RT_BUTTON),
                form.replace('name="claim"', 'name="claim" formaction="/shop"'),
                form.replace('method="post"', 'method="get"'),
            ):
                page.set_content(unsafe)
                check("unknown", act=True)
            page.set_content(form)
            check("sent", act=True, target="INPUT:claim")
            show(receipt, retro_page(done=True, receipt=True))
            check("claimed", act=True, amount=AMOUNTS[site], balance=207)
            show(home, homepage(site, True))
            check("view", act=True)
            show(calendar, retro_page(done=True))
            after = check("claimed", act=True, balance=207)
            assert "amount" not in after, "Calendar alone must not supply a new receipt"
        else:
            if site in NEXUS:
                target = "A:" + NEXUS[site][0]
            else:
                target = "BUTTON:" + ("签到领可乐" if site == "colapt" else "Claim: +50 BON")
            check("sent", act=True, target=target)
            show(home, homepage(site, True))
            after = check("claimed", act=True, amount=AMOUNTS[site])
            if site == "colapt":
                assert before["daily"] == after["daily"] == 3
                assert before["weeklyAt"] < after["weeklyAt"] and abs(time.time() - after["weeklyAt"]) < 60
            elif site == "bitporn":
                assert before["streak"] + 1 == after["streak"] and before["amount"] == after["amount"]
        if site not in NEXUS:
            assert after["balance"] - before["balance"] == AMOUNTS[site], site
        assert check("claimed") == after
        return after["status"]
    finally:
        context.close()


def run():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("CHECKIN_BROWSER", "/usr/bin/chromium"),
                                     headless=True, args=["--disable-background-networking",
                                                          "--host-resolver-rules=MAP * ~NOTFOUND"])
        try:
            return {site: exercise(browser, site) for site in AMOUNTS}
        finally:
            browser.close()


if __name__ == "__main__":
    print(run())
