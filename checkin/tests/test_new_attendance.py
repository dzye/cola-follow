import os
import unittest
from tempfile import TemporaryDirectory
from unittest.mock import patch, Mock

from checkin.bridge import Ledger, SITES as SUPPORTED, validate
from checkin.direct import Client, Page, check
from checkin.nas import HOMES, Scheduler, clock, connection

HEADER = '<div id="info_block"><a href="logout.php">退出</a><span class="medium">'
CAR = '<a href="attendance.php">[签到得魔力]</a>'
BT = '<a href="index.php?action=addbonus">签到</a>'


class NewAttendance(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = folder.name
        self.ledger = Ledger(self.root)
        self.nas = Scheduler(self.root, self.ledger)
        self.day = clock().date().isoformat()
        self.nas.may_act = lambda site, day: True

    def exercise(self, site, pages):
        client = Client(site, [])
        client.request = Mock(side_effect=[Page(client.home, text) for text in pages])
        with patch('checkin.direct.Client', return_value=client):
            result = check(self.nas, site, self.day, [], False, False)
        return result, [c.args[0] for c in client.request.call_args_list]

    def test_upgrade_preserves_plan_and_locks(self):
        self.assertEqual(set(SUPPORTED), set(HOMES))
        old = list(HOMES)[:8]
        with connection(self.ledger.path) as db:
            db.executemany("insert into timetable values(?,1,'07:11')", [(s,) for s in old])
            db.execute("insert into locks values('lunacd',?,'attempt')", (self.day,))
        for _ in range(2):
            scheduler = Scheduler(self.root, self.ledger)
            plan = scheduler.dispatch(dict(op='dashboard'), os.urandom(12))['plan']
            self.assertEqual(set(plan), set(HOMES))
            self.assertTrue(all(plan[s] == dict(enabled=True, time='07:11') for s in old))
            self.assertEqual(plan['c411'], dict(enabled=False, time='09:50'))
            with connection(self.ledger.path) as db:
                self.assertEqual(db.execute('select count(*) from locks').fetchone()[0], 1)

    def test_carpt_skip_or_confirm(self):
        receipt = HEADER + CAR.replace('签到得魔力', '签到已得10, 补签卡: 0')
        result, urls = self.exercise('carpt', [HEADER + CAR, receipt, receipt])
        self.assertEqual(result, 'confirmed')
        self.assertEqual(urls, [HOMES['carpt'], 'https://carpt.net/attendance.php', HOMES['carpt']])
        self.assertEqual(self.exercise('carpt', [receipt]), ('claimed', [HOMES['carpt']]))
        self.assertEqual(self.ledger.dispatch({'op':'summary'})['sites']['carpt']['amount'], 10)

    def test_btschool_one_fixed_action_and_amount(self):
        result, urls = self.exercise('btschool', [HEADER + BT, HEADER + '今天签到您获得<b>40</b>魔力值'])
        self.assertEqual(result, 'confirmed')
        self.assertEqual(urls, [HOMES['btschool'], HOMES['btschool'] + '?action=addbonus'])
        self.assertEqual(self.exercise('btschool', [HEADER + BT])[0], 'locked')
        for html in [HEADER, HEADER + BT*2, HEADER + BT.replace('addbonus','buy'), HEADER + BT.replace('index.php','https://invalid.example/index.php')]:
            self.assertEqual(Page(HOMES['btschool'], html).state()['status'], 'unknown')

    def test_btschool_missing_receipt_is_uncertain(self):
        self.assertEqual(self.exercise('btschool', [HEADER + BT, HEADER, HEADER])[0], 'uncertain')
        self.assertEqual(self.exercise('btschool', [HEADER + BT])[0], 'locked')

    def test_visit_only(self):
        for state in [dict(status='claimed'), dict(status='available'), dict(status='visit',amount=3)]:
            with self.assertRaises(ValueError):
                validate('c411',state)
        for text, status in [('<title>Connexion - C411</title>', 'login'), ('unknown','unknown'),
                             ('cf-turnstile','challenge'), ('Menu du compte Modifier le profil','visit')]:
            self.assertEqual(self.exercise('c411', [text]), (status, [HOMES['c411']]))
        for target, fields in [(HOMES['c411'],{}),('https://c411.org/shop',None)]:
            with self.assertRaises(ValueError):
                Client('c411',[]).request(target,fields)

    def test_generic_shell_needs_protected_route(self):
        url = HOMES['c411']
        shell = Page(url,'<title>C411 - Tracker BitTorrent francophone</title>')
        self.assertEqual(shell.state()['status'], 'unknown')
        for anonymous, status in [(shell,'unknown'),(Page(url,''),'unknown'),(Page(url,None),'visit')]:
            with patch.object(Client,'request',side_effect=[shell,anonymous]):
                result = check(self.nas,'c411',self.day,[dict(name='session',value='fixture',expires=-1)],True,False)
            self.assertEqual(result,status)
