"""The credit only a web page shows: how often it is read, what is kept, and what the card says."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import usage_credit
from usage_credit import CreditMeter

NOW = 1_800_000_000
WEEK = {'used': 150.26, 'limit': 500, 'resets_at': '2027-01-17T00:00:00Z'}
DAY = {'used': 75, 'limit': 75, 'resets_at': '2027-01-15T10:00:00Z'}
READY = {'schema_version': 1, 'status': 'ready', 'captured_at': '2027-01-15T08:00:00Z', 'week': WEEK, 'day': DAY}


class Credit(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name, 'usage-credit.json')
        self.now, self.answer, self.calls = float(NOW), READY, []

    def meter(self):
        def runner(argv, timeout):
            self.calls.append(argv[-1])
            return self.answer() if callable(self.answer) else self.answer
        return CreditMeter({'python': '/p', 'resources': '/r', 'path': '/bin', 'creditHelper': 'c.py', 'creditAccount': 'one',
                            'creditIntervalSeconds': 1800}, self.path, runner=runner, clock=lambda: self.now, threaded=False)

    def answered(self, status):
        return {'schema_version': 1, 'status': status}

    def test_reads_once_per_interval_even_across_restarts(self):
        meter = self.meter()
        for _ in range(3):
            meter.tick()
        self.assertEqual(self.calls, ['read'])
        self.now += 1799
        self.meter().tick()
        self.assertEqual(len(self.calls), 1)
        self.now += 1
        self.meter().tick()
        self.assertEqual(len(self.calls), 2)

    def test_failures_wait_longer_and_keep_the_last_amounts(self):
        meter = self.meter()
        meter.tick()
        self.answer = None
        waits = []
        for _ in range(6):
            self.now += 6 * 3600
            meter.tick()
            waits.append(meter.wait())
        self.assertEqual(waits, [3600, 7200, 14400, 21600, 21600, 21600])
        value = meter.public()
        self.assertEqual((value['status'], value['week']['used'], value['at'], value['old']), ('unavailable', 150.26, NOW, True))

    def test_a_check_for_a_person_stops_until_the_window_is_opened(self):
        self.answer = self.answered('check_needed')
        meter = self.meter()
        meter.tick()
        self.now += 90 * 86400
        self.meter().tick()
        self.assertEqual(self.calls, ['read'])
        self.answer = {**READY, 'captured_at': None}
        meter.login()
        self.assertEqual((self.calls, meter.public()['status'], meter.wait()), (['read', 'login'], 'ready', 1800))

    def test_signed_out_and_a_window_put_away(self):
        self.answer = self.answered('login_required')
        meter = self.meter()
        meter.tick()
        self.assertEqual((meter.public()['status'], meter.wait()), ('login_required', 6 * 3600))
        self.answer = self.answered('closed')
        meter.login()
        self.assertEqual((meter.public()['status'], meter.public()['opening']), ('login_required', False))

    def test_signing_in_during_a_read_waits_for_it(self):
        meter = self.meter()

        def reading():
            self.answer = READY
            meter.login()
            self.assertTrue(meter.public()['opening'])
            self.assertEqual(self.calls, ['read'])
            return READY
        self.answer = reading
        meter.tick()
        self.assertEqual(self.calls, ['read', 'login'])
        self.assertFalse(meter.public()['opening'])

    def test_only_amounts_and_times_are_kept(self):
        self.answer = {**READY, 'email': 'someone@example.com', 'week': {**WEEK, 'text': 'page'}}
        self.meter().tick()
        saved = json.loads(self.path.read_text())
        self.assertEqual(set(saved), {'at', 'week', 'day', 'status', 'tried', 'fails'})
        self.assertEqual(set(saved['week']), {'used', 'limit', 'resetsAt'})
        self.assertNotIn('example', self.path.read_text())
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_unclear_amounts_are_not_shown(self):
        for week in (None, {'used': 1}, {'used': '1', 'limit': 2}, {'used': -1, 'limit': 2}, {'used': True, 'limit': 2}, {'used': 1, 'limit': 0}):
            self.assertIsNone(usage_credit.limit_of(week))
        self.assertIsNone(usage_credit.limit_of({'used': 1, 'limit': 2, 'resets_at': 'soon'})['resetsAt'])
        self.answer = {**READY, 'week': None}
        meter = self.meter()
        meter.tick()
        self.assertEqual((meter.public()['status'], meter.public()['day']), ('unavailable', None))

    def test_another_accounts_reset_time_is_told(self):
        meter = self.meter()
        meter.tick()
        self.assertFalse(meter.public({'resetsAt': '2027-01-17T00:10:00Z'})['otherAccount'])
        self.assertFalse(meter.public(None)['otherAccount'])
        self.assertTrue(meter.public({'resetsAt': '2027-01-20T23:00:00Z'})['otherAccount'])


class Card(unittest.TestCase):
    def test_one_card_carries_it_and_the_rest_stay_as_they_were(self):
        from test_usage import AccountCards
        case = AccountCards()
        with tempfile.TemporaryDirectory() as folder:
            meter = case.meter(folder, case.answers())
            before = meter.snapshot(refresh=True)
            self.assertFalse(any('freeCredit' in account for account in before['accounts']))

            class Fixed:
                account = 'one'
                public = staticmethod(lambda weekly: {'weekly': weekly})
            meter.credit = Fixed
            after = meter.snapshot()
            one = after['accounts'][0]
            self.assertEqual(one.pop('freeCredit'), {'weekly': one['weekly']})
            self.assertEqual(after, before)

    def test_settings(self):
        import settings
        base = {'provider': 'helper', 'resources': '~/r', 'python': '~/p', 'claude': '~/c', 'claudeHelper': 'h.py',
                'accounts': [{'id': 'one', 'kind': 'claude', 'source': 'claude:token', 'name': '하나'}, {'id': 'api', 'kind': 'api', 'name': 'API'}]}
        home = Path('/home/someone')
        self.assertNotIn('creditHelper', settings._usage(dict(base), home))
        read = settings._usage({**base, 'creditHelper': 'c.py', 'creditAccount': 'one'}, home)
        self.assertEqual((read['creditHelper'], read['creditAccount'], read['creditIntervalSeconds']), ('c.py', 'one', 1800))
        for wrong in ({'creditHelper': 'c.py'}, {'creditAccount': 'one'}, {'creditHelper': 'c.py', 'creditAccount': 'api'},
                      {'creditHelper': '../c.py', 'creditAccount': 'one'}, {'creditHelper': 'c.py', 'creditAccount': 'one', 'creditIntervalSeconds': 600}):
            with self.assertRaises(ValueError):
                settings._usage({**base, **wrong}, home)


if __name__ == '__main__':
    unittest.main()
