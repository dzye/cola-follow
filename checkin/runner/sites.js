// Chrome injects only this function into the isolated world of the current tab.
function inspectFour(site, act = false) {
  const home = new Map([
    ['ptsbao', 'https://ptsbao.club/'],
    ['novahd', 'https://pt.novahd.top/'],
    ['bitporn', 'https://bitporn.eu/'],
    ['digitalcore', 'https://digitalcore.club/'],
    ['lunacd', 'https://www.lunacd.cc/index.php'],
    ['lemonhd', 'https://lemonhd.net/index.php'],
  ]).get(site)
  const unknown = { status: 'unknown' }
  const text = node => (node.innerText || '').replace(/\s+/g, ' ').trim()
  const isVisible = node => {
    if (!node.isConnected || node.closest('[hidden], [inert], [aria-hidden="true"]')) return false
    const rect = node.getBoundingClientRect()
    return rect.width > 0 && rect.height > 0 &&
      node.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true })
  }
  const visible = (selector, root = document) => [...root.querySelectorAll(selector)].filter(isVisible)
  let target

  function bitporn() {
    const wallets = visible('a[href="/bon"][aria-label^="BON:"]')
    if (wallets.length !== 1 || wallets[0].href !== home + 'bon') return unknown
    const number = /^(?:[0-9]{1,12}|[1-9][0-9]{0,2}(?:,[0-9]{3}){1,3})$/
    const wallet = text(wallets[0])
    const label = wallets[0].getAttribute('aria-label')
    if (!label.startsWith('BON: ') || !number.test(wallet) || !number.test(label.slice(5))) return unknown
    const balance = Number(wallet.replaceAll(',', ''))
    if (balance !== Number(label.slice(5).replaceAll(',', ''))) return unknown

    const claim = /^Claim(?:ed)?\b/i
    const buttons = visible('button, [role="button"]').filter(node =>
      claim.test(text(node)) || claim.test(node.getAttribute('aria-label') || ''))
    if (buttons.length !== 1) return unknown
    const button = buttons[0]
    const card = button.parentElement
    if (!button.matches('button[type="button"]') || card?.tagName !== 'DIV' || !isVisible(card) ||
        button.form || button.hasAttribute('formaction') ||
        button.hasAttribute('aria-labelledby') ||
        (button.hasAttribute('aria-label') && button.getAttribute('aria-label') !== text(button)) ||
        visible('button, a, input, [role="button"]', card).length !== 1) return unknown

    // Paid games and gifts share the surrounding panel. Match the entire direct parent.
    const match = /^([0-9]{1,6})-day streak tomorrow: \+[1-9][0-9]{0,8} BON (Claim(?:ed today)?: \+([1-9][0-9]{0,8}) BON)$/.exec(text(card))
    if (!match || match[2] !== text(button)) return unknown
    const streak = Number(match[1])
    const amount = Number(match[3])
    if (match[2].startsWith('Claimed today:')) {
      return button.disabled && streak > 0 ? { status: 'claimed', amount, balance, streak } : unknown
    }
    if (button.matches(':disabled')) return unknown
    target = button
    return { status: 'available', amount, balance, streak }
  }

  function digitalcore() {
    const items = visible('.status-row--daily-bonus .daily-bonus-status-item')
    if (items.length !== 1) return unknown
    const day = /^DAILY LOGIN STREAK Day ([1-7]) of 7 [0-9,]+p weekly total$/i.exec(text(items[0]))
    const title = items[0].getAttribute('title')
    if (!day || (title && !title.startsWith('Day ' + day[1] + ' of 7 '))) return unknown
    // Neither the weekly total nor the next claim is a receipt.
    return { status: 'visit', streak: Number(day[1]) }
  }

  function nexus(origin) {
    const nova = site === 'novahd'
    const bar = nova ? '.nova-userbar-top .nova-userbar-welcome' : '#info_block'
    if (!visible(bar + ' a[href*="logout.php"]').some(a =>
      a.origin === origin && a.pathname === '/logout.php')) return { status: 'login' }
    // NovaHD also links every past calendar date to attendance.php. Never use those links.
    const header = nova ? '.nova-userbar-top .nova-userbar-links > a' : '#info_block span.medium > a'
    const links = visible((nova ? header : 'a') + '[href*="attendance.php"]')
    if (links.length !== 1) return unknown
    const link = links[0]
    if (!link.matches(header) || link.href !== origin + '/attendance.php' ||
        (link.target && link.target !== '_self') || link.matches('[onclick], [download], [ping]')) return unknown
    let label = text(link).normalize('NFKC').toLowerCase()
    if (label.startsWith('[') && label.endsWith(']')) label = label.slice(1, -1).trim()
    if (['attend get bonus', '签到得魔力', '簽到得魔力'].includes(label)) {
      if (nova) {
        const panels = visible('.nova-home-panel-head a')
        const today = visible('.nova-home-calendar .is-today')
        if (panels.some(a => /今日已[签簽]/.test(text(a))) ||
            today.some(a => a.matches('.is-done') || /\+\d|已[签簽]/.test(text(a)))) return unknown
        if (document.readyState !== 'complete' && (document.readyState !== 'interactive' ||
            today.length !== 1 || !/^\d{1,2}\s*今天$/.test(text(today[0])) ||
            !panels.some(a => text(a)==='去签到' && a.href===link.href))) return unknown
      }
      target = link
      return { status: 'available' }
    }
    const done = /^(?:attend got\s*:|签到已得|簽到已得)\s*([0-9]{1,9})\s*,\s*(?:card|补签卡|補簽卡)\s*:\s*[0-9]{1,9}$/.exec(label)
    return done ? { status: 'claimed', amount: Number(done[1]) } : unknown
  }

  function read() {
    const url = new URL(location.href)
    if (!home || window.top !== window || url.origin !== new URL(home).origin ||
        url.username || url.password) return unknown
    if (visible('input[name*="captcha" i], input[name="imagestring"], iframe[src*="challenges.cloudflare.com"], .g-recaptcha, .h-captcha, .cf-turnstile, [role="dialog"], dialog[open]').length) {
      return { status: 'challenge' }
    }
    if (['/login', '/login.php', '/takelogin.php'].includes(url.pathname) ||
        visible('input[type="password"]').length) return { status: 'login' }
    if (url.href !== home) return unknown
    if (site==='novahd' && document.readyState==='loading') return unknown
    if (site === 'digitalcore') return digitalcore()
    const state = site === 'bitporn' ? bitporn() : nexus(url.origin)
    if (state.status === 'available' && (target.closest('[aria-disabled="true"]') ||
        getComputedStyle(target).pointerEvents === 'none')) return unknown
    return state
  }

  try {
    const before = read()
    if (act !== true || before.status !== 'available') return before
    const original = target
    const current = read()
    if (original !== target || current.status !== 'available' || current.amount !== before.amount ||
        current.streak !== before.streak || current.balance !== before.balance) return unknown
    target.click()
    return { status: 'sent' }
  } catch {
    return unknown
  }
}
