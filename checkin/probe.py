"""Single-run browser verification. No daemon, no saved login data, no arbitrary URLs."""
import argparse
from dataclasses import dataclass, replace
from pathlib import Path

from . import bitporn, colapt, digitalcore, nexus, retrotoon
from .core import Observation, Receipt

SITES = {
    "colapt": (colapt.HOME, colapt),
    "retrotoon": (retrotoon.HOME, retrotoon),
    "bitporn": (bitporn.HOME, bitporn),
    "digitalcore": (digitalcore.HOME, digitalcore),
    "ptsbao": (nexus.BAO, nexus),
    "novahd": (nexus.NOVA, nexus),
    "lunacd": (nexus.HOMES[0], nexus),
    "lemonhd": (nexus.HOMES[1], nexus),
}


@dataclass(frozen=True)
class Outcome:
    status: str
    detail: str
    amount: int | None = None
    streak: int | None = None
    daily: int | None = None


def read_home(page, name):
    """Open the home page once. Poll rendering locally without reloading."""
    home, _ = SITES[name]
    page.goto(home, wait_until="domcontentloaded", timeout=35000)
    return read_current(page, name)


def read_current(page, name):
    home, adapter = SITES[name]
    for _ in range(10):
        obs = adapter.observe(page, home)
        if adapter is retrotoon and obs.status == "view":
            return retrotoon.read_attendance(page)
        if obs.status not in ("unknown", "login") or page.locator('input[type="password"]:visible').count():
            return obs
        page.wait_for_timeout(600)
    return obs


def check_once(page, name, before, directory, *, allow_claim=False, log=None):
    """A lock represents an attempted action, even when a response was lost."""
    home, adapter = SITES[name]
    if not allow_claim or before.status != "available" or adapter is digitalcore:
        return Outcome(before.status, before.detail, before.amount, before.streak, before.daily)
    if adapter.observe(page, home) != before:
        return Outcome("changed", "提交前页面状态发生变化，本次跳过")
    directory = Path(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        (directory / (name + ".attempt")).touch(mode=0o600, exist_ok=False)
    except FileExistsError:
        return Outcome("locked", "已有操作记录，本次只核查，不重复提交")
    landing = None
    try:
        adapter.claim(page, home)
        page.wait_for_timeout(2400)
        if adapter is retrotoon:
            landing = retrotoon.landing(page)
    except Exception:
        # A timeout can happen after the service has committed. Never replay.
        if log:
            log(name, "action-uncertain")
    try:
        after = read_home(page, name)
        if log:
            log(name, "refresh-" + after.status)
        # The one-time award amount and the persistent calendar state are independent.
        if adapter is retrotoon and after.status == "claimed":
            after = replace(after, amount=landing)
        receipt = adapter.confirm(before, after)
    except Exception:
        receipt = Receipt(False, "刷新核对失败，未重试提交")
    return Outcome("confirmed" if receipt.confirmed else "uncertain",
                   receipt.detail, receipt.amount, daily=before.daily)


def open_pages(context, names):
    pages = {}
    for name in names:
        home, _ = SITES[name]
        page = context.new_page()
        page.set_default_timeout(7500)
        pages[name] = page
        try:
            page.goto(home, wait_until="domcontentloaded", timeout=30000)
        except Exception:
            # Keep each tab accessible for the person signing in.
            continue
    pages[names[0]].bring_to_front()
    return pages


def inspect_pages(pages):
    result = {}
    for name, page in pages.items():
        try:
            result[name] = read_current(page, name)
        except Exception:
            result[name] = Observation("unknown", "无法确认当前页面")
    return result


def verify(browser, context, pages, launch, *, directory, claim_sites=(), log=lambda *_: None):
    """Check each login before and after restarting Chromium, isolating site failures."""
    initial = inspect_pages(pages)
    for name, state in initial.items():
        log(name, "initial-" + state.status)
    # Playwright keeps all cookies in its ordinary browser context. Only carry
    # the state across this restart in memory, never through files or logs.
    state = context.storage_state()
    browser.close()
    browser = launch()
    results = {}
    try:
        ctx = browser.new_context(storage_state=state, accept_downloads=False, locale="en-US",
                                  timezone_id="Asia/Shanghai")
        del state
        for name, old in initial.items():
            if old.status in ("login", "challenge", "unknown"):
                results[name] = Outcome(old.status, old.detail)
                continue
            page = ctx.new_page()
            page.set_default_timeout(7500)
            try:
                before = read_home(page, name)
                log(name, "reopened-" + before.status)
                if old != before:
                    results[name] = Outcome("changed", "重开页面状态变化，未提交")
                    continue
                results[name] = check_once(page, name, before, directory, allow_claim=name in claim_sites, log=log)
            except Exception:
                results[name] = Outcome("uncertain", "浏览器读取异常，请核实站点记录")
            finally:
                if not page.is_closed():
                    page.close()
    finally:
        browser.close()
    return results


def main():
    parser = argparse.ArgumentParser(description="在独立浏览器中核对签到，默认只查看状态")
    parser.add_argument("sites", choices=tuple(SITES), nargs="+")
    parser.add_argument("--claim", choices=tuple(SITES), action="append", default=[],
                        help="仅领取指定站点的免费奖励，多个站点可重复此选项")
    parser.add_argument("--attempts", type=Path, default=Path("data/checkin-trial"))
    args = parser.parse_args()
    if set(args.claim) - set(args.sites) or len(set(args.sites)) != len(args.sites):
        parser.error("站点不能重复，领取范围必须包含在本轮登录的站点中")
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        def launch():
            return pw.chromium.launch(headless=False)
        browser = launch()
        context = browser.new_context(accept_downloads=False, locale="en-US", timezone_id="Asia/Shanghai")
        pages = open_pages(context, args.sites)
        input("请在各标签页登录并回到首页。请勿自行领取，准备好后回车继续，Ctrl+C 取消。")
        results = verify(browser, context, pages, launch, directory=args.attempts, claim_sites=args.claim)
        for name, outcome in results.items():
            print(name, outcome)


if __name__ == "__main__":
    main()
