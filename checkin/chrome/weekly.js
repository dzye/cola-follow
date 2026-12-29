// Chrome serializes this function by itself for injection into the current tab.
function inspectTwo(site, act = false) {
  const unknown = {status: "unknown"};
  const origin = site === "colapt" ? "https://www.colapt.com" :
    site === "retrotoon" ? "https://retrotoon.world" : null;
  if (!origin || location.origin !== origin || !document.body || window !== window.top) return unknown;

  function visible(el) {
    if (!el.isConnected || el.closest('[hidden], [aria-hidden="true"]')) return false;
    if (el.checkVisibility && !el.checkVisibility({checkOpacity: true, checkVisibilityCSS: true})) return false;
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0 && getComputedStyle(el).visibility === "visible";
  }
  const all = (scope, selector) => Array.from(scope.querySelectorAll(selector)).filter(visible);
  const only = list => list.length === 1 ? list[0] : null;
  const text = el => el.innerText.trim().replace(/\s+/g, " ");
  const disabled = el => el.matches(":disabled") || !!el.closest('[aria-disabled="true"], [inert]');
  const challenge = () => all(document, 'input[name*="captcha" i], iframe[src*="challenges.cloudflare.com"], ' +
    '.g-recaptcha, .h-captcha, .cf-turnstile, [role="dialog"], dialog[open]').length > 0 ||
    (site === "colapt" && /验证码|人机验证|安全验证|verify you are human/i.test(document.body.innerText));
  function number(value) {
    const n = Number(value.replaceAll(",", ""));
    return Number.isSafeInteger(n) ? n : undefined;
  }
  function offer(button, facts) {
    if (act !== true) return {status: "available", ...facts};
    if (challenge() || disabled(button) || !visible(button) ||
        getComputedStyle(button).pointerEvents === "none") return unknown;
    button.click();
    return {status: "sent"};
  }

  if (challenge()) return {status: "challenge"};
  if (site === "colapt") {
    if (location.pathname === "/login") return {status: "login"};
    if (location.href !== origin + "/account/cola") return unknown;
    // The live ledger may use its visible heading via aria-labelledby.
    const namedRegion = label => only(all(document, 'main section, main [role="region"]').filter(el => {
      if (el.getAttribute("aria-label") === label) return true;
      const heading = document.getElementById(el.getAttribute("aria-labelledby") || "");
      return heading && visible(heading) && text(heading) === label;
    }));
    const area = namedRegion("核子可乐余额与签到");
    const ledger = namedRegion("收支记录");
    if (!area || !ledger) return unknown;
    const cards = all(area, ".cola-action");
    const week = only(cards.filter(el => text(el).includes("每周签到")));
    const day = only(cards.filter(el => text(el).includes("每日登录")));
    if (!week || !day || week === day) return unknown;
    const daily = text(day).match(/\+\s*(\d+)\s*今日已领/);
    const rows = all(ledger, 'li, [role="listitem"]');
    if (!daily || !rows.length) return unknown;
    const facts = {daily: Number(daily[1])};
    const balance = text(area).match(/我的核子可乐\s+([0-9][0-9,]*)\s*个/);
    if (balance) facts.balance = number(balance[1]);

    // Never borrow a timestamp from the following entry. COLAPT displays GMT+8.
    let amount;
    for (const row of rows) {
      const line = text(row);
      if (!line.startsWith("每周签到")) continue;
      const entry = line.match(/^每周签到\s*\+\s*(\d{1,2})\s+.{0,65}?(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\b/);
      if (!entry || +entry[1] < 1 || +entry[1] > 30) return unknown;
      const stamp = entry[2].replace(" ", "T");
      const ms = Date.parse(stamp + "+08:00");
      if (!Number.isFinite(ms) || new Date(ms + 28800000).toISOString().slice(0, 19) !== stamp) return unknown;
      if (facts.weeklyAt === undefined || ms / 1000 > facts.weeklyAt) {
        facts.weeklyAt = ms / 1000;
        amount = +entry[1];
      }
    }
    const buttons = all(area, "button").filter(el => text(el) === "签到领可乐");
    const button = only(buttons);
    if (buttons.length && (!button || !week.contains(button))) return unknown;
    const done = week.classList.contains("is-done") || /本周已|已签到|本周签过|已领取|已领过|下次签到|已签过/.test(text(week));
    if (done) {
      if (button && !disabled(button)) return unknown;
      if (amount !== undefined) facts.amount = amount;
      return {status: "claimed", ...facts};
    }
    if (!button || disabled(button) || button.form || button.hasAttribute("formaction")) return unknown;
    return offer(button, facts);
  }

  const links = all(document, "a[href]");
  if (location.pathname.endsWith("login.php") ||
      !links.some(a => a.origin === origin && a.pathname === "/logout.php")) return {status: "login"};
  const facts = {};
  const wallet = only(links.filter(a => a.matches(".bonus-link")));
  if (wallet && wallet.href === origin + "/bonus.php") {
    const m = text(wallet).match(/^Bonus:\s*(\d+|\d{1,3}(?:,\d{3})+)$/);
    if (m) facts.balance = number(m[1]);
  }
  const calendar = origin + "/attendance.php";
  if (location.href === origin + "/index.php") {
    const warnings = all(document, ".rt-banner--warning").filter(el => /Daily Gift/i.test(text(el)));
    const claims = links.filter(el => text(el) === "Claim it now!");
    const pattern = /Daily Gift Available!\s+You haven['’]t claimed your prize today\.\s+Claim it now!/i;
    if (warnings.length || claims.length) {
      if (warnings.length !== 1 || claims.length !== 1 || !warnings[0].contains(claims[0]) ||
          claims[0].href !== calendar || !pattern.test(text(warnings[0]))) return unknown;
      // Only the controller may navigate to the attendance calendar.
      return {status: "available", ...facts};
    }
    const history = only(links.filter(a => text(a) === "Attendance"));
    return history?.href === calendar ? {status: "view", ...facts} : unknown;
  }

  const receipt = location.href === calendar + "?claimed=1";
  if (!receipt && location.href !== calendar) return unknown;
  const card = only(all(document, ".rt-form-card").filter(el =>
    all(el, ".rt-section-head").some(title => /^🎁\s*Daily Reward$/i.test(text(title)))));
  if (!card) return unknown;
  const claimed = all(card, "b").filter(el => /^✅ You['’]ve already claimed today['’]s reward\.$/.test(text(el)));
  const controls = all(document, 'input[name="claim"]');
  if (claimed.length) {
    if (claimed.length !== 1 || controls.length) return unknown;
    if (receipt) {
      const pattern = /^🎁 Daily reward claimed! — \+([1-9]\d*|[1-9]\d{0,2}(?:,\d{3})+) Bonus Points$/;
      const result = only(all(document, ".rt-banner--success").map(el => text(el).match(pattern)).filter(Boolean));
      if (!result || !number(result[1])) return unknown;
      facts.amount = number(result[1]);
    }
    return {status: "claimed", ...facts};
  }
  const button = only(controls);
  if (receipt || !button || !card.contains(button) || button.type !== "submit" || disabled(button) ||
      button.value.trim() !== "🎁 Claim Daily Reward" ||
      button.matches("[form],[formaction],[formtarget],[formmethod],[formenctype]")) return unknown;
  // Validate the two-control form by structure alone. Never read the hidden field's value.
  const form = button.closest("form");
  if (!form || !card.contains(form) || button.form !== form || form.method !== "post" ||
      form.target || form.action !== calendar || text(form)) return unknown;
  const inputs = Array.from(form.elements);
  if (inputs.length !== 2 || !inputs.includes(button) || !inputs.some(el => form.contains(el) &&
      el.matches('input[type="hidden"][name="csrf_token"]:not([disabled])'))) return unknown;
  return offer(button, facts);
}
