import os
import unittest
from datetime import timedelta
from tempfile import TemporaryDirectory
from unittest.mock import patch

from checkin.bridge import Ledger
from checkin.direct import Page
from checkin.http_api import SiteHTTP, check
from checkin.nas import clock, HOMES, Scheduler
from checkin.tests.browser_fixture import homepage, retro_page


class HTTPTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.nas = Scheduler(folder.name, Ledger(folder.name))
        self.now = clock()
        self.day = self.now.date().isoformat()
        self.nas.dispatch(dict(op='plan',plan={s:dict(enabled=True,time='00:00') for s in HOMES}), os.urandom(12))
        self.posts = []
        self.wallet = 20

    def run_site(self, site, handle, audit=False):
        def request(path, *, body=None, csrf=None):
            if body is not None:
                self.posts.append((path, body, csrf))
            return handle(path)
        self.nas.dispatch(dict(op='session', site=site, items=[
            dict(name='session',value='example',httpOnly=True,expires=-1)]), os.urandom(12))
        with patch.object(SiteHTTP, 'request', side_effect=request):
            return check(self.nas, site, self.day, [], audit)

    def cola(self, login, weekly):
        monday = self.now.date() - timedelta(days=self.now.weekday())
        return dict(balance=20+3*login+10*weekly, rules=dict(daily_login_reward=3),
                    today=dict(day=self.day,logged_in=login,login_earned_cola=3*login),
                    week=dict(start=monday.isoformat(), checked_in=weekly,
                              checkin_at=self.now.isoformat() if weekly else None,checkin_earned_cola=10*weekly))

    def test_cola_two_independent_actions_and_locks(self):
        def respond(path):
            if path=='/api/v1/me':
                return dict(session=dict(csrf_token='example'))
            return self.cola(bool(self.posts),len(self.posts)==2)
        self.assertEqual(self.run_site('colapt',respond,True),'available')
        self.assertFalse(self.posts)
        self.assertEqual(self.run_site('colapt',respond),'confirmed')
        self.assertEqual(self.posts, [('/api/v1/me/cola/'+p,b'','example') for p in ('daily-login','checkin')])
        self.assertEqual(self.run_site('colapt',respond),'claimed')
        self.assertFalse(self.nas.reserve_daily(self.day))
        self.assertEqual(self.run_site('colapt',lambda p:self.cola(True,False)),'locked')
        self.assertEqual(len(self.posts),2)

    def test_cola_weekly_done_and_daily_timeout(self):
        def respond(path):
            if path=='/api/v1/me':
                return dict(session=dict(csrf_token='fixture'))
            if path.endswith('/daily-login'):
                raise TimeoutError()
            return self.cola(False,True)
        self.assertEqual(self.run_site('colapt',respond),'unknown')
        self.assertEqual(self.run_site('colapt',respond),'locked')
        self.assertEqual(len(self.posts),1)
        self.assertTrue(self.posts[0][0].endswith('/daily-login'))

    def test_cola_external_claim_during_preflight(self):
        states=iter([self.cola(False,True),dict(session=dict(csrf_token='fixture')),self.cola(True,True)])
        self.assertEqual(self.run_site('colapt',lambda path:next(states)),'claimed')
        self.assertFalse(self.posts)

    def bp(self, done=False, **changes):
        data = dict(enabled=True, claimed=done, streak=int(done), next_day=1,
                    log=[dict(day=self.day,kind='bon',amount=50,streak=1)] if done else [],
                    cycle=[dict(day=1,kind='bon',min=50,max=50)])
        data.update(changes)
        return data

    def test_bitporn_reject_conflicts_draw_and_price(self):
        for data in [self.bp(enabled=False),self.bp(log=[dict(day=self.day)]),
                     *(self.bp(cycle=[dict(self.bp()['cycle'][0],**change)])
                       for change in [dict(kind='draw'),dict(max=60),dict(price=1)])]:
            self.assertEqual(self.run_site('bitporn',lambda p:data),'unknown')
        self.assertFalse(self.posts)

    def test_bitporn_timeout_recheck_and_no_replay(self):
        def respond(path):
            if path=='/api/daily/claim':
                raise TimeoutError()
            if path=='/api/me':
                return dict(bon=70 if self.posts else 20)
            return self.bp(bool(self.posts))
        self.assertEqual(self.run_site('bitporn',respond,True),'available')
        self.assertFalse(self.posts)
        self.assertEqual(self.run_site('bitporn',respond),'confirmed')
        self.assertEqual(self.run_site('bitporn',respond),'claimed')
        self.assertEqual(self.posts,[('/api/daily/claim',b'{}',None)])

    def test_bitporn_stale_wallet_not_confirmed(self):
        def respond(path):
            return dict(bon=20) if path=='/api/me' else self.bp(bool(self.posts))
        self.assertEqual(self.run_site('bitporn',respond),'uncertain')
        self.assertEqual(len(self.posts),1)

    def test_dc_requires_daily_login_confirmation(self):
        for ok in (False,True):
            status=dict(daysInCycle=7,cycleDay=3,claimedToday=ok)
            result=self.run_site('digitalcore',lambda p:dict(user=dict(id=42,dailyLoginBonusStatus=status)))
            self.assertEqual(result,'visit' if ok else 'unknown')
        self.assertFalse(self.posts)

    def test_retro_only_free_and_verified(self):
        for bad in ('<input name="price">','<button>Buy</button>','<input type="password">'):
            page=retro_page().replace('</form>',bad+'</form>')
            self.assertEqual(self.run_site('retrotoon',lambda p:homepage('retrotoon') if p=='/index.php' else page),'unknown')
        self.assertFalse(self.posts)
        def respond(path):
            return homepage('retrotoon',bool(self.posts)) if path=='/index.php' else retro_page(bool(self.posts),True)
        self.assertEqual(self.run_site('retrotoon',respond),'confirmed')
        self.assertEqual(self.run_site('retrotoon',respond),'claimed')
        self.assertEqual(len(self.posts),1)
        self.assertIn(b'csrf_token=offline',self.posts[0][1])

    def test_network_limits_before_connecting(self):
        for path,body in [('/api/daily/claim',b'{}'),('/api/daily/claim',None),('https://elsewhere.invalid',None)]:
            with self.assertRaises(ValueError):
                SiteHTTP('bitporn',[],True).request(path,body=body)
        with patch('http.client.HTTPSConnection') as con:
            con.return_value.getresponse.return_value.status=307
            client=SiteHTTP('bitporn',[],False)
            for _ in range(2):
                with self.assertRaises(ValueError):
                    client.request('/api/daily/claim',body=b'{}')
            self.assertEqual(con.return_value.request.call_count,1)

    def test_nova_news_only(self):
        news='<div class="nova-news-modal"><div class="nova-news-modal-card" role="dialog"></div></div>'
        for html,status in [(news,'available'),(news+'<div role="dialog"></div>','unknown')]:
            self.assertEqual(Page(HOMES['novahd'],homepage('novahd')+html).state()['status'],status)
