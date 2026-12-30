"""One isolated NAS browser context per site. No desktop browser or remote debugging endpoint."""
import sys
import time
from urllib.parse import urljoin, urlsplit
from .bridge import validate
from .nas import HOMES, ROOT

# The Debian NAS bridge uses system cryptography and the image's Playwright installation.
if sys.version_info[:2]==(3,11):
    sys.path.append('/usr/local/lib/python3.11/site-packages')

RUNNER=ROOT/'runner'


def inspect(page,site,act=False):
    weekly=site in ('colapt','retrotoon')
    code=(RUNNER/('weekly.js' if weekly else 'sites.js')).read_text()
    fn='inspectTwo' if weekly else 'inspectFour'
    result=page.evaluate("([site,act])=>{"+code+"\nreturn "+fn+"(site,act)}",[site,act])
    if not act:
        if site=='retrotoon' and result.get('status')=='view':
            validate(site,{**result,'status':'claimed'})
        else:
            validate(site,result)
    return result


def read(page,site):
    home=HOMES[site]
    page.goto(home,wait_until='domcontentloaded',timeout=35000)
    # Login forms can have their own image challenge. Never run attendance OCR there.
    if (urlsplit(page.url).path in ('/login.php','/login','/takelogin.php')
            and page.locator('input[type=password]:visible').count()):
        return {'status':'login'}
    for _ in range(48):
        state=inspect(page,site)
        if state['status'] not in ('unknown','login') or page.locator('input[type=password]:visible').count():
            break
        page.wait_for_timeout(500)
    if site=='retrotoon' and state['status'] in ('available','view'):
        page.goto(urljoin(home,'/attendance.php'),wait_until='domcontentloaded')
        card=inspect(page,site)
        if card['status']=='available' and (state['status']!='available' or state.get('balance')!=card.get('balance')):
            return {'status':'unknown'}
        return card
    return state


def perform(nas,page,site,day,audit,continuation):
    if site not in ('colapt','novahd','digitalcore','bitporn','retrotoon') or continuation:
        return 'locked'
    before=read(page,site)
    if audit or not nas.may_act(site,day):
        return before['status']
    decision=nas.ledger.dispatch(dict(op='check',site=site,state=before,run=before['status']=='available'))
    if decision['action']!='claim':
        return decision['status']
    after={'status':'unknown'}
    try:
        if inspect(page,site)==before and nas.may_act(site,day):
            receipt=None
            if site=='novahd':
                page.goto(urljoin(HOMES[site],'/attendance.php'),wait_until='domcontentloaded',timeout=30000)
            else:
                inspect(page,site,True)
                page.wait_for_timeout(2600)
                if site=='retrotoon':
                    receipt=inspect(page,site).get('amount')
            after=read(page,site)
            if receipt and after['status']=='claimed':
                after['amount']=receipt
    except Exception:
        # Never replay a submission, even on timeout.
        pass
    return nas.ledger.dispatch(dict(op='finish',site=site,ticket=decision['ticket'],state=after))['status']


def check(nas,site,day,items,audit,continuation):
    from playwright.sync_api import sync_playwright
    import os
    origin=urlsplit(HOMES[site])
    with sync_playwright() as p:
        browser=p.chromium.launch(executable_path=os.getenv('CHECKIN_BROWSER','/usr/bin/chromium'),
                                  headless=True,args=['--disable-dev-shm-usage','--disable-background-networking'])
        ctx=browser.new_context(locale='en-US',timezone_id='Asia/Shanghai',service_workers='block',accept_downloads=False)
        try:
            ctx.add_cookies([dict(item,domain=origin.hostname,path='/',secure=True) for item in items
                             if item['expires']==-1 or item['expires']>time.time()])
            page=ctx.new_page()
            page.set_default_timeout(15000)
            return perform(nas,page,site,day,audit,continuation)
        finally:
            ctx.close()
            browser.close()
