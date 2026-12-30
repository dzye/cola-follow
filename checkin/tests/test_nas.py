import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checkin.bridge import Ledger
from checkin.nas import Scheduler, SITES, clock, connection
from contextlib import closing


class NasTests(unittest.TestCase):
    def setUp(self):
        root=TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root=Path(root.name)
        self.ledger=Ledger(self.root)
        self.nas=Scheduler(self.root,self.ledger)
        self.day=clock().date().isoformat()
        self.plan={site:dict(enabled=True,time="00:00") for site in SITES}
        self.send(op='plan',plan=self.plan)

    def send(self,**msg):
        return self.nas.dispatch(msg,os.urandom(12))

    def sync(self,site="lunacd"):
        self.send(op="session",site=site,items=[dict(name="session",value="private-fixture",httpOnly=True,expires=-1)])

    def test_skip_completed_and_reserve_before_launch(self):
        self.sync()
        self.sync('lemonhd')
        self.ledger.dispatch(dict(op="check",site="lemonhd",run=False,state=dict(status='claimed',amount=2)))
        with patch('checkin.direct.check',return_value='unknown') as check:
            self.nas.tick()
            Scheduler(self.root,self.ledger).tick()
            self.assertEqual(check.call_count,1)
            self.assertEqual(check.call_args.args[1],"lunacd")
        self.assertFalse(self.nas.reserve("lemonhd",self.day))
        self.assertNotIn('private-fixture',str(self.send(op="dashboard")))
        self.assertNotIn(b'private-fixture',self.ledger.path.read_bytes())

    def test_old_uncertainty_needs_explicit_continuation(self):
        self.sync()
        first=self.ledger.dispatch(dict(op='check',site='lunacd',run=True,state=dict(status='available')))
        self.ledger.dispatch(dict(op='finish',site='lunacd',ticket=first["ticket"],state=dict(status='unknown')))
        self.assertFalse(self.nas.reserve("lunacd",self.day))
        self.assertTrue(self.nas.reserve("lunacd",self.day,continuation=True))
        self.assertFalse(self.nas.reserve("lunacd",self.day,continuation=True))
        self.assertTrue(self.nas.reserve_post(self.day))
        self.assertFalse(Scheduler(self.root,self.ledger).reserve_post(self.day))
        self.assertFalse(self.nas.reserve("novahd",self.day,continuation=True))

    def test_no_remote_claim_or_unapproved_domain(self):
        for op in ['finish','check','continue-luna','audit']:
            with self.assertRaises(ValueError):
                self.send(op=op)
        with self.assertRaises(ValueError):
            self.sync("untrusted")
        with self.assertRaises(ValueError):
            self.send(op="plan",plan={**self.plan,"lunacd":dict(enabled=True,time="24:00")})
        self.sync()
        self.send(op="forget",site="lunacd")
        self.assertFalse(self.nas.reserve_post(self.day))
        self.assertNotIn('lunacd',self.send(op="dashboard")['synced'])

    def test_concurrent_schedulers(self):
        from concurrent.futures import ThreadPoolExecutor
        self.sync()
        with ThreadPoolExecutor(max_workers=8) as pool:
            self.assertEqual(sum(pool.map(lambda _:self.nas.reserve('lunacd',self.day),range(12))),1)
