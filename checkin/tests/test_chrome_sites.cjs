const { test } = require('node:test')
const assert = require('node:assert/strict')
const vm = require('node:vm')
const fs = require('node:fs')
const path = require('node:path')

// Exercise the serialized function alone, like chrome.scripting.executeScript.
const source = fs.readFileSync(path.join(__dirname, '../runner/sites.js'), 'utf8')
const injected = vm.runInNewContext(source + '\ninspectFour.toString()')
const run = new vm.Script('(' + injected + ')(site, act)')

function element(innerText, attrs = {}) {
  return {
    innerText, attrs, isConnected: true, clicks: 0, disabled: false,
    click() { this.clicks++ },
    getAttribute(key) { return this.attrs[key] ?? null },
    hasAttribute(key) { return key in this.attrs },
    getBoundingClientRect() { return { width: 50, height: 20 } },
    checkVisibility() { return !this.hidden },
    closest() { return null },
    matches(selector) {
      if (selector === ':disabled') return this.disabled
      if (selector === 'button[type="button"]') return this.attrs.type === 'button'
      if (selector === '#info_block span.medium > a') return !!this.header
      if (selector === '.nova-userbar-top .nova-userbar-links > a') return !!this.header
      if (selector === '.is-done') return !!this.done
      return selector.split(', ').some(part => this.hasAttribute(part.slice(1, -1)))
    },
  }
}

function page(site, href, selectors) {
  const window = {}
  window.top = window
  const document = {
    get readyState() { return selectors.readyState || 'complete' },
    querySelectorAll(selector) {
      if (selector.includes('captcha')) return selectors.challenge || []
      return selectors[selector] || []
    },
  }
  return (act = false) => ({ ...run.runInNewContext({
    site, act, document, window, URL, location: { href },
    getComputedStyle: node => ({ pointerEvents: node.pointerEvents || 'auto' }),
  }) })
}

test('NovaHD interactive home needs a matching header, panel and unsigned day', () => {
  const origin='https://pt.novahd.top'
  const href=origin+'/attendance.php'
  const header=Object.assign(element('[签到得魔力]'),{header:true,href})
  const panel=Object.assign(element('去签到'),{href})
  const date=element('30\n今天')
  const selectors={
    readyState:'loading',
    '.nova-userbar-top .nova-userbar-welcome a[href*="logout.php"]':[Object.assign(element('退出'),{origin,pathname:'/logout.php'})],
    '.nova-userbar-top .nova-userbar-links > a[href*="attendance.php"]':[header],
    '.nova-home-panel-head a':[panel],
    '.nova-home-calendar .is-today':[date],
  }
  const inspect=page('novahd',origin+'/',selectors)
  assert.equal(inspect(true).status,'unknown')
  selectors.readyState='interactive'
  assert.equal(inspect().status,'available')
  panel.href=href+'?repair=1'
  assert.equal(inspect(true).status,'unknown')
  panel.href=href
  date.hidden=true
  assert.equal(inspect(true).status,'unknown')
  date.hidden=false
  date.done=true
  assert.equal(inspect(true).status,'unknown')
  selectors.readyState='complete'
  assert.equal(inspect(true).status,'unknown')
  date.done=false
  panel.innerText='今日已签到'
  assert.equal(inspect(true).status,'unknown')
  assert.equal(header.clicks,0)
  panel.innerText='去签到'
  selectors.readyState='interactive'
  assert.equal(inspect(true).status,'sent')
  assert.equal(header.clicks,1)
  assert.equal(panel.clicks+date.clicks,0)
})

function bitporn(action = 'Claim: +50 BON', done = false, url = 'https://bitporn.eu/') {
  const wallet = element(done ? '50' : '0', { 'aria-label': done ? 'BON: 50' : 'BON: 0' })
  wallet.href = 'https://bitporn.eu/bon'
  const button = element(action, { type: 'button' })
  button.disabled = done
  const card = element((done ? 1 : 0) + '-day streak\ntomorrow: +60 BON\n' + action)
  card.tagName = 'DIV'
  card.querySelectorAll = () => [button]
  button.parentElement = card
  const spin = element('Spin', { type: 'button' })
  const selectors = {
    'a[href="/bon"][aria-label^="BON:"]': [wallet],
    'button, [role="button"]': [spin, button],
  }
  return { inspect: page('bitporn', url, selectors), button, card, spin, wallet, selectors }
}

test('BitPorn sends one free claim only for strict true and recognizes the disabled receipt', () => {
  const { inspect, button, spin } = bitporn()
  const before = { status: 'available', balance: 0, amount: 50, streak: 0 }
  assert.deepEqual(inspect(), before)
  assert.deepEqual(inspect('true'), before)
  assert.equal(button.clicks, 0)
  assert.deepEqual(inspect(true), { status: 'sent' })
  assert.equal(button.clicks, 1)
  assert.equal(spin.clicks, 0)
  const done = bitporn('Claimed today: +50 BON', true)
  assert.deepEqual(done.inspect(true), { status: 'claimed', balance: 50, streak: 1, amount: 50 })
  done.button.disabled = false
  assert.deepEqual(done.inspect(true), { status: 'unknown' })
  done.button.hidden = true
  assert.deepEqual(done.inspect(true), { status: 'unknown' })
  assert.equal(done.button.clicks, 0)
})

test('BitPorn rejects games, conflicting balances, paid or changing cards and duplicate controls', () => {
  for (const label of ['Claim gift', 'Claim: +0 BON', 'Buy', 'Claim: +5 BON for 1 BON', 'Claimed today: +50 BON']) {
    const { inspect, button } = bitporn(label)
    assert.deepEqual(inspect(true), { status: 'unknown' })
    assert.equal(button.clicks, 0)
  }
  for (const change of [
    f => { f.wallet.attrs['aria-label'] = 'BON: 100' },
    f => { f.button.disabled = true },
    f => { f.button.attrs['aria-label'] = 'Buy' },
    f => { f.card.innerText += '\nEnter raffle' },
    f => { f.card.querySelectorAll = () => [f.button, f.spin] },
    f => { f.selectors['button, [role="button"]'].push(element('Claim gift')) },
    f => {
      const first = f.card.innerText
      let reads = 0
      Object.defineProperty(f.card, 'innerText', { get: () => reads++ ? 'Spin' : first })
    },
  ]) {
    const f = bitporn()
    change(f)
    assert.deepEqual(f.inspect(true), { status: 'unknown' })
    assert.equal(f.button.clicks + f.spin.clicks, 0)
  }
})

test('DigitalCore returns only the current login day, never weekly or future points', () => {
  const item = element('DAILY LOGIN STREAK\nDay 1 of 7\n1,000p weekly total',
    { title: 'Day 1 of 7 - 1,000p weekly total. Next claim: 75p.' })
  const inspect = page('digitalcore', 'https://digitalcore.club/', {
    '.status-row--daily-bonus .daily-bonus-status-item': [item],
  })
  assert.deepEqual(inspect(true), { status: 'visit', streak: 1 })
  item.attrs.title = 'Day 2 of 7 total'
  assert.deepEqual(inspect(), { status: 'unknown' })
  assert.equal(item.clicks, 0)
})

for (const [site, origin, pending, done, amount] of [
  ['lunacd', 'https://www.lunacd.cc', '[Attend get bonus]', '[Attend got: 10, card: 0]', 10],
  ['lemonhd', 'https://lemonhd.net', '[签到得魔力]', '[签到已得100，补签卡：0]', 100],
]) {
  test(site + ' uses only the unique header link for a pending attendance', () => {
    const logout = Object.assign(element('Logout'), { origin, pathname: '/logout.php' })
    const link = Object.assign(element(pending), { header: true, href: origin + '/attendance.php' })
    const links = [link]
    const inspect = page(site, origin + '/index.php', {
      '#info_block a[href*="logout.php"]': [logout],
      'a[href*="attendance.php"]': links,
    })
    assert.deepEqual(inspect(), { status: 'available' })
    assert.deepEqual(inspect(true), { status: 'sent' })
    link.innerText = done
    assert.deepEqual(inspect(true), { status: 'claimed', amount })
    link.innerText = '补签'
    assert.deepEqual(inspect(true), { status: 'unknown' })
    link.innerText = pending
    links.push(element(pending))
    assert.deepEqual(inspect(true), { status: 'unknown' })
    links.pop()
    for (const change of [
      { href: 'https://other.invalid/attendance.php' }, { href: link.href + '?repair=1' },
      { attrs: { onclick: 'other' } }, { header: false }, { target: '_blank' }, { pointerEvents: 'none' },
    ]) {
      const original = { ...link }
      Object.assign(link, change)
      assert.deepEqual(inspect(true), { status: 'unknown' })
      Object.assign(link, original, { target: '', pointerEvents: '' })
    }
    logout.hidden = true
    assert.deepEqual(inspect(true), { status: 'login' })
    assert.equal(link.clicks, 1)
  })
}

test('Exact home is required and visible challenges and logins prevent actions', () => {
  for (const url of ['http://bitporn.eu/', 'https://bitporn.eu.invalid/', 'https://bitporn.eu/shop',
    'https://bitporn.eu/?next=shop', 'https://bitporn.eu/#shop', 'https://bitporn.eu:444/']) {
    const f = bitporn(undefined, false, url)
    assert.deepEqual(f.inspect(true), { status: 'unknown' })
    assert.equal(f.button.clicks, 0)
  }
  const f = bitporn()
  f.selectors['input[type="password"]'] = [element('')]
  assert.deepEqual(f.inspect(true), { status: 'login' })
  f.selectors.challenge = [element('')]
  assert.deepEqual(f.inspect(true), { status: 'challenge' })
  assert.equal(f.button.clicks, 0)
})
