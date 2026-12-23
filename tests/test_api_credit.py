import unittest
from usage_credit import OrganizationMeter
from usage_api import ApiMeter, INTERVAL
import usage_deadlines as deadlines
from datetime import datetime

NOW=datetime.fromisoformat('2026-12-24T00:00:00+09:00')
BENEFIT=dict(status='ready', organization='Personal', read_at=NOW.isoformat(), expires_at='2027-01-01T23:59:59+09:00',
             left_usd=7.5, granted_usd=10, used_usd=2.5, other_usd=12)
CFG=dict(python='/bin/python', resources='.', path='/bin', creditAccount='sample', creditIntervalSeconds=1800,creditHelper='sample.py')


class MeterTest(unittest.TestCase):
    def test_identity_and_amounts(self):
        c=ApiMeter(CFG,clock=NOW.timestamp)
        for row in [dict(organization='Other'),dict(left_usd=10),dict(read_at='invalid'),dict(expires_at='2025-01-01T00:00:00Z')]:
            c.take({**BENEFIT,**row},'read')
            self.assertIsNone(c.value)
        c.take(BENEFIT,'read')
        self.assertEqual(c.wait(),INTERVAL)
        card=dict(id='api',name='API')
        c.attach(card)
        out=deadlines.public(deadlines.with_screen([], [card]),[card],NOW.timestamp())
        self.assertEqual(out[0]['left'],'$7.50')
        self.assertEqual(out[0]['name'],'무료 크레딧')
        c.take(dict(BENEFIT,granted_usd=10,used_usd=10,left_usd=0),'read')
        c.attach(card)
        self.assertFalse(deadlines.with_screen([], [card]))

    def test_identity_reset_and_tolerance(self):
        c=OrganizationMeter(CFG,clock=NOW.timestamp)
        reset='2026-12-24T08:00:00+09:00'
        c.reference=lambda _:dict(status="ready",weekly=dict(remaining=24,resetsAt=reset))
        data=dict(status='ready',organization='personal',remaining=21,resets_at=reset,screen=dict(resets=[]))
        for changes in [dict(remaining=20),dict(organization='team'),dict(resets_at='2026-12-24T08:01:00+09:00')]:
            c.take({**data,**changes},'read')
            self.assertIsNone(c.value)
        c.take(data,'read')
        self.assertEqual(c.public()['status'],'ready')
        self.assertIsNone(c.team.value)
