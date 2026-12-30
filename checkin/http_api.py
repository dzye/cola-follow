"""Cola's fixed HTTPS routes. Every mutation is a single request, never a redirect or a retry."""
import http.client
import json
import time
from datetime import date, datetime, timedelta
from http.cookies import SimpleCookie
from urllib.parse import urlsplit

from .bridge import ZONE, validate
from .nas import HOMES

READ = {
    'bitporn': {'/api/daily', '/api/me'},
    'colapt': {'/api/v1/me', '/api/v1/me/cola'},
    'digitalcore': {'/api/v1/status?timeSinceLastCheck=0'},
    'retrotoon': {'/index.php', '/attendance.php', '/attendance.php?claimed=1'},
}
WRITE = {
    'bitporn': {'/api/daily/claim'},
    'colapt': {'/api/v1/me/cola/daily-login', '/api/v1/me/cola/checkin'},
    'retrotoon': {'/attendance.php'},
}


class LoginRequired(Exception):
    pass


class SiteHTTP:
    def __init__(self, site, items, audit):
        self.site = site
        self.home = HOMES[site]
        self.host = urlsplit(self.home).hostname
        self.audit = audit
        self.sent = set()
        self.jar = {c['name']: c['value'] for c in items if c['expires'] == -1 or c['expires'] > time.time()}

    def request(self, path, *, body=None, csrf=None):
        post = body is not None
        if post:
            if self.audit or path not in WRITE.get(self.site, ()) or path in self.sent:
                raise ValueError('write forbidden')
            self.sent.add(path)
        elif path not in READ[self.site]:
            raise ValueError('read forbidden')
        html = self.site == 'retrotoon'
        headers = {'Cookie': '; '.join(k+'='+v for k,v in self.jar.items()),
                   'User-Agent': 'Cola/0.3 NAS attendance', 'Accept-Encoding': 'identity',
                   'Accept': 'text/html' if html else 'application/json',
                   'Cache-Control': 'no-store', 'Referer': self.home}
        if self.site == 'bitporn':
            headers['X-Locale'] = 'en'
        if post:
            headers['Origin'] = 'https://' + self.host
            if html:
                headers['Referer'] = headers['Origin'] + '/attendance.php'
                headers['Content-Type'] = 'application/x-www-form-urlencoded'
            elif self.site == 'colapt':
                if not csrf:
                    raise ValueError('missing session confirmation')
                headers['X-CSRF-Token'] = csrf
            else:
                headers['Content-Type'] = 'application/json'
        connection = http.client.HTTPSConnection(self.host,timeout=22)
        try:
            connection.request('POST' if post else 'GET',path,body,headers)
            res = connection.getresponse()
            for name,value in res.getheaders():
                if name.lower() == 'set-cookie':
                    jar = SimpleCookie()
                    jar.load(value)
                    self.jar.update({k:v.value for k,v in jar.items()})
            if res.status == 401 or (res.status in (302,303) and '/login' in res.getheader('Location','')):
                raise LoginRequired()
            if html and post and res.status in (302,303) and res.getheader('Location') in (
                    'attendance.php?claimed=1','/attendance.php?claimed=1','https://retrotoon.world/attendance.php?claimed=1'):
                return self.request('/attendance.php?claimed=1')
            if res.status != 200:
                raise ValueError('unexpected response')
            content = res.read(3_000_001)
            if len(content) > 3_000_000:
                raise ValueError('response limit')
            if html:
                return content.decode('utf-8','replace')
            data = json.loads(content)
            if not isinstance(data,dict):
                raise ValueError('unexpected schema')
            return data
        finally:
            connection.close()


def number(value, low=0):
    return type(value) is int and low <= value <= 2**53-1


def cola_state(info,day):
    today,week = info['today'],info['week']
    start = date.fromisoformat(day)
    monday = start - timedelta(days=start.weekday())
    if today['day'] != day or week['start'] != monday.isoformat() or not number(info['balance']):
        return {'status':'unknown'}
    daily = today['login_earned_cola']
    if today['logged_in'] is not True or not number(daily,1):
        return {'status':'unknown'}
    result = dict(status='available',balance=info['balance'],daily=daily)
    if week['checked_in'] is True:
        stamp = datetime.fromisoformat(week['checkin_at'].replace('Z','+00:00'))
        amount = week['checkin_earned_cola']
        if not stamp.tzinfo or not monday <= stamp.astimezone(ZONE).date() <= start or not number(amount,1) or amount>30:
            return {'status':'unknown'}
        result.update(status='claimed',amount=amount,weeklyAt=int(stamp.timestamp()))
    elif week['checked_in'] is not False or week.get('checkin_at') or week['checkin_earned_cola']!=0:
        return {'status':'unknown'}
    return result


def bitporn_state(client, day):
    data = client.request('/api/daily')
    if data.get('enabled') is not True or not number(data.get('streak')):
        return {'status':'unknown'}
    result = dict(streak=data['streak'])
    log = data.get('log')
    if not isinstance(log, list):
        return {'status':'unknown'}
    if data.get('claimed') is True:
        result['status']='claimed'
        if (log and log[0].get('day')==day and log[0].get('kind')=='bon'
                and number(log[0].get('amount'),1) and log[0].get('streak')==data['streak']):
            result['amount']=log[0]['amount']
    elif data.get('claimed') is False:
        # Only the free fixed BON reward. No draw, purchase, conversion or repair.
        if any(date.fromisoformat(row['day']) >= date.fromisoformat(day) for row in log):
            return {'status':'unknown'}
        n=data.get('next_day')
        if not number(n,1) or n>len(data['cycle']):
            return {'status':'unknown'}
        row=data['cycle'][n-1]
        if (set(row)!={'day','kind','min','max'} or row.get('day')!=n or row.get('kind')!='bon' or not number(row.get('min'),1)
                or row['min']!=row.get('max')):
            return {'status':'unknown'}
        result.update(status='available',amount=row['min'])
    else:
        return {'status':'unknown'}
    balance=client.request('/api/me').get('bon')
    if not number(balance):
        return {'status':'unknown'}
    return dict(result,balance=balance)


def dc_state(client):
    data=client.request('/api/v1/status?timeSinceLastCheck=0')
    user=data.get('user') or {}
    if not user.get('id'):
        return {'status':'login'}
    state=user.get('dailyLoginBonusStatus') or {}
    if (state.get('claimedToday') is True and state.get('daysInCycle')==7
            and number(state.get('cycleDay'),1) and state['cycleDay']<=7):
        return dict(status='visit',streak=state['cycleDay'])
    return {'status':'unknown'}


def check(nas,site,day,items,audit):
    if site=='retrotoon':
        from .http_retro import Retro
    client=SiteHTTP(site,items,audit)
    def active():
        return not audit and nas.may_act(site,day)
    def post(path,body=b'',csrf=None):
        if not active():
            raise ValueError('plan changed')
        return client.request(path,body=body,csrf=csrf)
    try:
        if site=='digitalcore':
            before=dc_state(client)
        elif site=='bitporn':
            before=bitporn_state(client,day)
        elif site=='retrotoon':
            retro=Retro(client)
            before=retro.read()
        elif site=='colapt':
            info=client.request('/api/v1/me/cola')
            today=info['today']
            if (today.get('day')==day and today.get('logged_in') is False
                    and today.get('login_earned_cola')==0 and number(info['rules']['daily_login_reward'],1)):
                if not active():
                    return 'available'
                csrf=client.request('/api/v1/me')['session']['csrf_token']
                info=client.request('/api/v1/me/cola')
                if info['today']==today:
                    if not csrf or not nas.reserve_daily(day):
                        return 'locked'
                    try:
                        post('/api/v1/me/cola/daily-login',csrf=csrf)
                    except Exception:
                        pass
                    info=client.request('/api/v1/me/cola')
            before=cola_state(info,day)
            # A prior weekly payment is still a lock, but isn't today's income.
            if before['status']=='claimed' and datetime.fromtimestamp(before['weeklyAt'],ZONE).date().isoformat()!=day:
                before.pop('amount')
        else:
            raise ValueError('unknown site')
        validate(site,before)
    except LoginRequired:
        before={'status':'login'}
    if not active():
        return before['status']
    decision=nas.ledger.dispatch(dict(op='check',site=site,state=before,run=before['status']=='available'))
    if decision['action']!='claim':
        return decision['status']
    after={'status':'unknown'}
    try:
        if site=='colapt':
            csrf=client.request('/api/v1/me')['session']['csrf_token']
            if cola_state(client.request('/api/v1/me/cola'),day)==before:
                try:
                    post('/api/v1/me/cola/checkin',csrf=csrf)
                except Exception:
                    pass
                after=cola_state(client.request('/api/v1/me/cola'),day)
        elif site=='bitporn' and bitporn_state(client,day)==before:
            try:
                post('/api/daily/claim',b'{}')
            except Exception:
                pass
            after=bitporn_state(client,day)
        elif site=='retrotoon' and active():
            after=retro.claim(post)
        validate(site,after)
    except Exception:
        after={'status':'unknown'}
    return nas.ledger.dispatch(dict(op='finish',site=site,ticket=decision['ticket'],state=after))['status']
