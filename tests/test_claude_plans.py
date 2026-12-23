import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from claude_plans import ClaudePlans, measured_plan
from usage_credit import OLD


class PlanTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        path = self.root / '.claude'
        (path / 'sessions').mkdir(parents=True)
        settings = path / 'settings.json'
        settings.touch()
        self.started = int(settings.stat().st_ctime) + 2
        now = self.started + 2
        self.maximum, self.team = now + 100, now + 200
        self.screen = dict(status='ready', at=now, week={
            'resetsAt': datetime.fromtimestamp(self.maximum, timezone.utc).isoformat()})
        self.profile = dict(reset=self.maximum, at=now)
        self.meter = SimpleNamespace(home=self.root, clock=lambda: now, personal_helper=True,
            cards=[dict(id='default', source='claude:token'), dict(id='seat', source='extra:team')],
            history={'default': [self.profile], 'seat': [dict(at=now, reset=self.team)]},
            second_credit=SimpleNamespace(account='default', public=lambda: self.screen,
                team=SimpleNamespace(account='seat', public=lambda: dict(at=now, status='ready'))))
        self.row = dict(pid=42, kind='interactive', entrypoint='cli', sessionId='fixture', startedAt=self.started)
        (path / 'sessions/42.json').write_text(json.dumps(dict(self.row, startedAt=self.started * 1000)))
        self.hosts = [dict(name='local', local=True)]
        self.store = ClaudePlans(self.root, self.hosts, self.meter)

    def test_requires_unique_fresh_match(self):
        for reset, expected in [(self.maximum, 'max'), (self.team, 'team'), (0, 'unknown')]:
            self.profile['reset'] = reset
            self.assertEqual(measured_plan(self.meter, self.started), expected)
        self.profile['reset'] = self.maximum
        self.meter.history['seat'][0]['reset'] = self.maximum
        self.assertEqual(measured_plan(self.meter, self.started), 'unknown')
        self.meter.history['seat'][0]['reset'] = self.team
        self.screen['at'] -= OLD + 1
        self.assertEqual(measured_plan(self.meter, self.started), 'unknown')

    def test_wrong_profile_or_launch_is_unknown(self):
        self.assertEqual(measured_plan(self.meter, self.started - 3), 'unknown')
        self.assertEqual(self.store.launch_plan(dict(self.row, sessionId='other')), 'unknown')
        self.assertEqual(self.store.launch_plan(dict(self.row, startedAt=1)), 'unknown')
        self.meter.cards[0]['source'] = 'different'
        self.assertEqual(self.store.launch_plan(self.row), 'unknown')

    def test_frozen_after_restart_and_resume(self):
        data = dict(claude=[self.row, dict(self.row, account='other'), dict(self.row, sessionId='other')])
        self.store.observe('local', data)
        self.profile['reset'] = self.team
        store = ClaudePlans(self.root, self.hosts, self.meter)
        self.row.update(id='new-worker', pid=99)
        store.observe('local', data)
        snapshot = dict(hosts=[dict(name=h, data=data) for h in ['local', 'remote']])
        snapshot['hosts'][1]['data'] = dict(claude=[dict(self.row)])
        local, remote = store.decorate(snapshot)['hosts']
        self.assertEqual([r.get('claudePlan') for r in local['data']['claude']], ['max', None, 'unknown'])
        self.assertNotIn('claudePlan', remote['data']['claude'][0])
        self.assertNotIn('fixture', store.path.read_text())
