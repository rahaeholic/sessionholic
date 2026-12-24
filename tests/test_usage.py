"""The optional usage provider with fake helpers and fake account names."""
import gzip
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch
import http.client

import server
import settings
from usage import UsageMeter

TOKEN = 'usage-fixture-token-0123456789'
CODEX = {'schema_version': 1, 'accounts': [
    {'key': 'alpha', 'status': 'ready', 'windows': {'five_hour': None,
     'weekly': {'remaining': 68, 'resets_at': '2026-10-14T13:00:00Z'}},
     'credits': {'has_credits': True, 'unlimited': False, 'balance': '1250.4'}},
    {'key': 'beta', 'status': 'login_required', 'windows': {}},
    {'key': 'gamma', 'status': 'skipped'}]}
CLAUDE = {'schema_version': 1, 'status': 'ready', 'usage': {'windows': {
    'five_hour': {'used_percentage': 30, 'resets_at': '2026-10-10T06:29:59Z'},
    'seven_day': {'used_percentage': 16, 'resets_at': '2026-10-14T22:59:59Z'}}}}


def setUpModule():
    # A board under test never reads this user's bot sources (nor, through them, a bot ledger).
    import pathlib
    import shutil
    import tempfile
    from unittest import mock
    folder = tempfile.mkdtemp(prefix="sh-config-")
    patcher = mock.patch.object(server, "CONFIG_DIR", pathlib.Path(folder))
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)
    unittest.addModuleCleanup(shutil.rmtree, folder, True)


def config(folder, **extra):
    return {'provider': 'helper', 'resources': str(folder), 'python': str(Path(folder, 'python3')),
            'path': '/usr/bin:/bin', 'codex': '/fixture/codex', 'codexHelper': 'codex-usage.py',
            'codexAccounts': [{'key': 'alpha', 'label': '알파'}, {'key': 'beta', 'label': '베타'}],
            'claude': '/fixture/claude', 'claudeHelper': 'claude-usage.py',
            'intervalSeconds': 300, 'manualIntervalSeconds': 20, **extra}


class UsageMeterTest(unittest.TestCase):
    def meter(self, outputs, now=None):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder)
        for name in ('codex-usage.py', 'claude-usage.py', 'python3'):
            Path(folder, name).write_text('')
        calls, clock = [], [now or 1000.0]
        def runner(argv):
            calls.append(argv)
            return outputs.pop(0) if outputs else None
        meter = UsageMeter(config(folder), runner=runner, clock=lambda: clock[0], threaded=False)
        return meter, calls, clock, folder

    def test_snapshot_converts_helpers_into_remaining_shares(self):
        meter, calls, _, folder = self.meter([CODEX, CLAUDE])
        data = meter.snapshot(refresh=True)
        self.assertEqual(calls[0], [str(Path(folder, 'python3')), str(Path(folder, 'codex-usage.py')), '/fixture/codex',
                                    '--json', '--accounts', 'alpha', 'beta'])
        self.assertEqual(calls[1], [str(Path(folder, 'python3')), str(Path(folder, 'claude-usage.py')), '/fixture/claude'])
        codex, claude = data['providers']
        self.assertEqual((codex['short'], codex['remaining'], codex['status']), ('CX', 68, 'ready'))
        self.assertEqual([row['name'] for row in codex['rows']], ['알파', '베타'])
        self.assertEqual(codex['rows'][0]['credits'], '1,250')
        self.assertEqual(codex['rows'][0]['windows'][0]['remaining'], None)
        self.assertEqual(codex['rows'][1]['note'], '로그인 필요')
        self.assertEqual(codex['rows'][1]['windows'], [])
        # The summary follows the weekly window even when the 5-hour one has less left.
        self.assertEqual((claude['short'], claude['remaining']), ('CC', 84))
        self.assertEqual([(w['label'], w['remaining']) for w in claude['rows'][0]['windows']], [('7일', 84), ('5시간', 70)])
        self.assertIsNotNone(data['fetchedAt'])

    def test_separate_claude_accounts(self):
        meter, calls, _, _ = self.meter([None, CLAUDE])
        meter.personal_helper = "personal_usage.py"
        (meter.resources / meter.personal_helper).touch()
        meter.token_reader = lambda: None
        first = meter.snapshot(refresh=True)["providers"][1]
        self.assertEqual([(r["name"], r["status"]) for r in first["rows"]],
                         [("개인", "ready"), ("회사", "error")])
        self.assertEqual(first["remaining"], 84)
        self.assertEqual(len(calls), 2)
        other = meter.claude_accounts({"status": "ready", "usage": "bad"}, CLAUDE)
        self.assertEqual(other["rows"][0]["windows"], [])
        self.assertEqual(other["rows"][1]["windows"][0]["remaining"], 84)

    def test_claude_summary_uses_the_5_hour_window_only_without_a_weekly_value(self):
        five_only = {'schema_version': 1, 'status': 'ready', 'usage': {'windows': {
            'five_hour': {'used_percentage': 30, 'resets_at': None}, 'seven_day': None}}}
        meter, _, _, _ = self.meter([CODEX, five_only])
        claude = meter.snapshot(refresh=True)['providers'][1]
        self.assertEqual(claude['remaining'], 70)
        self.assertEqual([w['remaining'] for w in claude['rows'][0]['windows']], [None, 70])

    def test_reads_are_spaced_and_failures_keep_marked_last_good_values(self):
        meter, calls, clock, _ = self.meter([CODEX, CLAUDE, None, {'schema_version': 1, 'status': 'unavailable'}])
        meter.snapshot(refresh=True)
        meter.snapshot(refresh=True)
        self.assertEqual(len(calls), 2, 'a second read within five minutes reuses the cache')
        clock[0] += 10
        meter.snapshot(force=True)
        self.assertEqual(len(calls), 2, 'manual refresh is spaced too')
        clock[0] += 400
        data = meter.snapshot(refresh=True)
        self.assertEqual(len(calls), 4)
        codex, claude = data['providers']
        self.assertEqual((codex['status'], codex['remaining']), ('stale', 68))
        self.assertIn('이전 조회', codex['note'])
        self.assertEqual((claude['status'], claude['remaining']), ('stale', 84))
        clock[0] += 25
        meter.snapshot(force=True)
        self.assertEqual(len(calls), 6, 'a manual refresh after its own interval reads again')
        # A second failure in a row still keeps the last good numbers.
        codex, claude = meter.snapshot()['providers']
        self.assertEqual((codex['status'], codex['remaining']), ('stale', 68))
        self.assertEqual((claude['status'], claude['remaining']), ('stale', 84))

    def test_one_missing_helper_does_not_disable_others(self):
        meter, calls, _, folder = self.meter([CODEX])
        Path(folder, 'claude-usage.py').unlink()
        data = meter.snapshot(refresh=True)
        self.assertTrue(data['available'])
        self.assertEqual([p['status'] for p in data['providers']], ['ready', 'error'])
        self.assertEqual(len(calls), 1)

    def test_malformed_primary_account_keeps_second_account(self):
        meter, _, _, _ = self.meter([])
        data = meter.codex_provider({'accounts': [
            {'key': 'alpha', 'status': 'ready', 'windows': {'weekly': 1}},
            {'key': 'beta', 'status': 'ready', 'windows': {'weekly': {'remaining': 0}}}]})
        self.assertEqual([r['status'] for r in data['rows']], ['error', 'ready'])
        self.assertEqual(data['remaining'], 0)

    def test_missing_helpers_are_unavailable_and_never_run(self):
        meter = UsageMeter(config('/nonexistent/helpers'), runner=lambda argv: self.fail('ran'), threaded=False)
        data = meter.snapshot(refresh=True, force=True)
        self.assertEqual((data['available'], data['providers']), (False, []))

    def test_one_configured_helper_runs_alone(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder)
        for name in ('claude-usage.py', 'python3'):
            Path(folder, name).write_text('')
        settings_like = {key: value for key, value in config(folder).items()
                         if key not in ('codex', 'codexHelper', 'codexAccounts')}
        calls = []
        meter = UsageMeter(settings_like, runner=lambda argv: calls.append(argv) or CLAUDE, threaded=False)
        self.assertEqual([p['id'] for p in meter.snapshot(refresh=True)['providers']], ['claude'])
        self.assertEqual(len(calls), 1)

    def test_helper_runner_is_bounded_and_passes_no_secrets(self):
        meter = UsageMeter(config('/nonexistent'), home='/fixture/home')
        with patch('usage.subprocess.run') as run:
            run.return_value = subprocess.CompletedProcess([], 0, stdout=b'{"schema_version": 1, "status": "ready"}')
            with patch.dict(os.environ, {'ANTHROPIC_API_KEY': 'fixture', 'OPENAI_API_KEY': 'fixture'}):
                self.assertEqual(meter.run_helper(['x'])['status'], 'ready')
            env = run.call_args.kwargs['env']
            self.assertEqual(set(env), {'PATH', 'HOME', 'USER', 'LANG'})
            self.assertEqual((env['PATH'], env['HOME']), ('/usr/bin:/bin', '/fixture/home'))
            self.assertEqual(run.call_args.kwargs['timeout'], 45)
            self.assertEqual(run.call_args.kwargs['stdin'], subprocess.DEVNULL)
            self.assertEqual(run.call_args.kwargs['stderr'], subprocess.DEVNULL)
            run.return_value = subprocess.CompletedProcess([], 0, stdout=b'x' * 70000)
            self.assertIsNone(meter.run_helper(['x']))
            run.return_value = subprocess.CompletedProcess([], 0, stdout=b'{"schema_version": 2}')
            self.assertIsNone(meter.run_helper(['x']))


class UsageRouteTest(unittest.TestCase):
    def serve(self, usage=None):
        board = server.Board([{'name': 'local', 'label': 'Local', 'local': True}], 60,
                             lambda host, args, timeout: {'claude': [], 'codex': [], 'errors': []})
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        httpd = server.make_server('127.0.0.1', 0, board, TOKEN, state_dir=Path(state.name), usage=usage)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        return httpd

    def request(self, httpd, method, path, headers=None, body=None):
        connection = http.client.HTTPConnection('127.0.0.1', httpd.server_address[1], timeout=10)
        self.addCleanup(connection.close)
        connection.request(method, path, body=body, headers={'Host': '127.0.0.1', **(headers or {})})
        response = connection.getresponse()
        return response, response.read()

    def test_loopback_bind_needs_no_reverse_dns(self):
        with patch("socket.getfqdn", side_effect=AssertionError("unexpected reverse DNS")):
            httpd = self.serve()
            self.assertEqual(httpd.server_port, httpd.socket.getsockname()[1])

    def test_routes_are_absent_without_a_provider(self):
        httpd = self.serve()
        auth = {'Authorization': 'Bearer ' + TOKEN}
        self.assertEqual(self.request(httpd, 'GET', '/api/usage', auth)[0].status, 404)
        response, _ = self.request(httpd, 'POST', '/api/usage/refresh',
                                   {**auth, 'X-CSRF-Token': httpd.csrf, 'Content-Type': 'application/json'}, b'{}')
        self.assertEqual(response.status, 404)

    def test_usage_reply_is_compressed_like_other_json_and_refresh_is_forced(self):
        reply = {'available': True, 'refreshing': False, 'fetchedAt': 1, 'error': None,
                 'providers': [{'id': 'codex', 'note': '사용량 ' * 300}]}
        meter = UsageMeter(config('/nonexistent'))
        httpd = self.serve(meter)
        auth = {'Authorization': 'Bearer ' + TOKEN}
        with patch.object(meter, 'snapshot', return_value=reply) as snapshot:
            response, data = self.request(httpd, 'GET', '/api/usage', {**auth, 'Accept-Encoding': 'gzip'})
            self.assertEqual((response.status, response.getheader('Content-Encoding')), (200, 'gzip'))
            self.assertEqual(json.loads(gzip.decompress(data)), reply)
            snapshot.assert_called_once_with(refresh=True)
            response, data = self.request(httpd, 'POST', '/api/usage/refresh',
                                          {**auth, 'X-CSRF-Token': httpd.csrf, 'Content-Type': 'application/json'}, b'{}')
            self.assertEqual(response.status, 200)
            snapshot.assert_called_with(force=True)

    def test_only_the_screen_opens_the_credit_sign_in_window(self):
        class Credit:
            opened = 0

            def login(self):
                self.opened += 1
        meter = UsageMeter(config('/nonexistent'))
        httpd = self.serve(meter)
        headers = {'Authorization': 'Bearer ' + TOKEN, 'X-CSRF-Token': httpd.csrf, 'Content-Type': 'application/json'}
        ask = lambda **extra: self.request(httpd, 'POST', '/api/usage/credit-login', {**headers, **extra}, b'{}')[0].status
        self.assertEqual(ask(), 404, 'a board without a credit helper has no such route')
        meter.credit = Credit()
        self.assertEqual((ask(**{'X-Board-Program': 'robot'}), meter.credit.opened), (403, 0))
        self.assertEqual((ask(), meter.credit.opened), (200, 1))

    def test_device_login_requires_a_board_origin_and_never_enters_usage(self):
        meter = UsageMeter(config('/nonexistent'))
        httpd = self.serve(meter)
        meter.device = type("Fake", (), {"begin": lambda self: {"challenge": "fixture"}})()
        headers = {'Authorization': 'Bearer ' + TOKEN, 'X-CSRF-Token': httpd.csrf, 'Content-Type': 'application/json'}
        ask = lambda **extra: self.request(httpd, 'POST', '/api/usage/device-login', {**headers, **extra}, b'{}')
        self.assertEqual(ask()[0].status, 403)
        headers["Origin"] = "http://127.0.0.1"
        self.assertEqual(ask(**{'X-Board-Program': 'robot'})[0].status, 403)
        response, body = ask()
        self.assertEqual(response.status, 200)
        self.assertIn("no-store", response.getheader("Cache-Control"))
        self.assertIn(b"challenge", body)
        self.assertNotIn(b"challenge", self.request(httpd, 'GET', '/api/usage', headers)[1])

    def test_settings_section_builds_the_meter(self):
        with tempfile.TemporaryDirectory(dir='/tmp') as folder:
            home = Path(folder).resolve()
            path = settings.config_path(home)
            path.parent.mkdir(parents=True, mode=0o700)
            path.write_text(json.dumps({'version': 2, 'usage': {
                'provider': 'helper', 'resources': '~/helpers', 'python': '/usr/bin/python3',
                'codex': '/fixture/codex', 'codexHelper': 'codex-usage.py',
                'codexAccounts': [{'key': 'alpha', 'label': '알파'}], 'intervalSeconds': 600}}))
            path.chmod(0o600)
            section = settings.load(home)['usage']
            meter = UsageMeter(section, home=home)
            self.assertEqual((meter.resources, meter.interval, meter.manual_interval), (home / 'helpers', 600, 20))
            self.assertEqual(meter.helpers(), [home / 'helpers/codex-usage.py'])


class AccountCards(unittest.TestCase):
    """One card per account: what was read, what was not, the recorded pace and what needs attention."""

    DAY = 86400
    NOW = 1_800_000_000

    def iso(self, at):
        from datetime import datetime, timezone
        return datetime.fromtimestamp(at, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')

    def claude(self, used, days, **extra):
        return {'schema_version': 1, 'status': 'ready', 'usage': {'windows': {'five_hour': None,
                'seven_day': {'used_percentage': used, 'resets_at': self.iso(self.NOW + days * self.DAY)}}}, **extra}

    def meter(self, folder, answers, **extra):
        for name in ('codex-usage.py', 'claude-usage.py', 'personal.py', 'extra.py', 'python3'):
            Path(folder, name).write_text('')
        self.now = [float(self.NOW)]
        cards = [{'id': 'one', 'kind': 'claude', 'source': 'claude:personal', 'name': '하나', 'use': '집'},
                 {'id': 'two', 'kind': 'claude', 'source': 'claude:token', 'name': '둘'},
                 {'id': 'cx', 'kind': 'codex', 'source': 'codex:alpha', 'name': '코덱스'},
                 {'id': 'far', 'kind': 'codex', 'source': 'extra:far', 'name': '먼 곳'},
                 {'id': 'api', 'kind': 'api', 'name': 'API', 'note': '못 읽어요'}]
        meter = UsageMeter(config(folder, personalClaudeHelper='personal.py', accountsHelper='extra.py', accounts=cards, **extra),
                           runner=lambda argv: answers.get(Path(argv[1]).name), clock=lambda: self.now[0], threaded=False,
                           token_reader=lambda: answers.get('token'), history=Path(folder, 'history.jsonl'))
        return meter

    def answers(self):
        details = {'plan': 'max', 'scoped': [{'label': '페이블', 'remaining': 11}], 'extra_usage': False,
                   'breakdown': [{'key': 'claude_code', 'percent': 51}, {'key': 'claude_duet', 'percent': 14}, {'key': 'chat', 'percent': 1}]}
        return {'codex-usage.py': {'schema_version': 1, 'accounts': [{**CODEX['accounts'][0], 'plan': 'plus',
                    'windows': {'weekly': {'remaining': 74, 'resets_at': self.iso(self.NOW + 5 * self.DAY)}}}]},
                'personal.py': self.claude(67, 4, details=details), 'token': self.claude(72, 0.9),
                'extra.py': {'schema_version': 1, 'accounts': {'far': {'status': 'login_required'}}}}

    def test_cards_add_to_the_answer_and_leave_the_providers_alone(self):
        with tempfile.TemporaryDirectory() as folder:
            answers = self.answers()
            data = self.meter(folder, answers).snapshot(refresh=True)
            self.assertEqual([p['id'] for p in data['providers']], ['codex', 'claude'])
            self.assertEqual([r['name'] for r in data['providers'][0]['rows']], ['알파', '베타'])
            one, two, cx, far, api = data['accounts']
            self.assertEqual((one['weekly']['remaining'], one['plan'], one['scoped'][0]['remaining'], one['extraUsage']), (33, 'max', 11, False))
            self.assertEqual(one['parts'], {'duet': 14, 'code': 51, 'other': 2})
            self.assertEqual((two['weekly']['remaining'], two['parts'], two['scoped'], two['detailed']), (28, None, None, False))
            self.assertEqual((cx['credits'], cx['plan'], cx['fiveHour']), ('1,250', 'plus', None))
            self.assertEqual((far['status'], far['note'], far['weekly']), ('error', '로그인 필요', None))
            self.assertEqual((api['status'], api['note'], api['weekly']), ('unsupported', '못 읽어요', None))

    def test_a_board_without_cards_answers_as_before(self):
        with tempfile.TemporaryDirectory() as folder:
            meter = UsageMeter(config(folder), runner=lambda argv: None, threaded=False)
            for name in ('codex-usage.py', 'python3'):
                Path(folder, name).write_text('')
            self.assertEqual(set(meter.snapshot()), {'available', 'refreshing', 'fetchedAt', 'error', 'providers'})

    def test_a_failed_read_keeps_the_last_card_marked_stale(self):
        with tempfile.TemporaryDirectory() as folder:
            answers = self.answers()
            meter = self.meter(folder, answers)
            meter.snapshot(refresh=True)
            answers['personal.py'] = None
            self.now[0] += 400
            one = meter.snapshot(refresh=True)['accounts'][0]
            self.assertEqual((one['status'], one['weekly']['remaining'], one['at'], one['note']), ('stale', 33, self.NOW, '조회 실패'))

    def test_an_earlier_value_says_nothing_about_today(self):
        with tempfile.TemporaryDirectory() as folder:
            answers = self.answers()
            reset = self.NOW + 4 * self.DAY
            Path(folder, 'history.jsonl').write_text(json.dumps({'id': 'one', 'at': self.NOW - self.DAY, 'weekly': 90, 'reset': reset}) + '\n')
            meter = self.meter(folder, answers)
            self.assertEqual(meter.snapshot(refresh=True)['accounts'][0]['state'], 'runout')
            answers['personal.py'] = None
            self.now[0] += 400
            data = meter.snapshot(refresh=True)
            self.assertEqual((data['accounts'][0]['status'], data['accounts'][0]['state'], data['accounts'][0]['runsOutAt']), ('stale', None, None))
            self.assertNotIn('one', [alert['id'] for alert in data['alerts']])

    def test_a_card_says_when_its_own_value_was_measured(self):
        with tempfile.TemporaryDirectory() as folder:
            answers = self.answers()
            answers['personal.py']['usage']['captured_at'] = self.iso(self.NOW - 1500)
            meter = self.meter(folder, answers)
            one, two = meter.snapshot(refresh=True)['accounts'][:2]
            self.assertEqual((one['at'], two['at']), (self.NOW - 1500, self.NOW))
            self.now[0] += 400
            data = meter.snapshot(refresh=True)
            self.assertEqual((data['accounts'][1]['at'], data['fetchedAt']), (self.NOW, self.NOW + 400), 'the token turn is kept 15 minutes')

    def test_pace_is_the_recorded_decrease_and_says_nothing_too_early(self):
        from usage import pace
        reset, now = self.NOW + 3 * self.DAY, self.NOW
        def rows(*pairs, at=reset):
            return [{'at': now - hours * 3600, 'weekly': weekly, 'reset': at} for hours, weekly in pairs]
        self.assertIsNone(pace(rows((11, 60), (0, 40)), now))
        self.assertEqual(pace(rows((24, 60), (12, 50), (0, 40)), now)['perDay'], 20.0)
        self.assertEqual(pace(rows((90, 100), (24, 31), (0, 31)), now)['perDay'], 0.0, 'only the last 48 hours count')
        across = rows((24, 10), (14, 6), at=now - 12 * 3600) + rows((6, 98), (0, 95), at=now + 6 * self.DAY)
        self.assertIsNone(pace(across, now), 'six hours since the reset; the days before it say nothing')
        after = rows((40, 10), at=now - 30 * 3600) + rows((24, 98), (0, 88), at=now + 6 * self.DAY)
        self.assertEqual(pace(after, now)['perDay'], 10.0, 'only since the reset')
        self.assertIsNone(pace(rows((24, 10), (6, 100), (0, 97)), now), 'the limit started again at the same reset time')
        self.assertIsNone(pace(rows((24, 60), (0, 40), at=now - 60), now), 'that week is over')

    def test_states_and_the_two_alerts(self):
        from usage import outlook
        now, day = self.NOW, self.DAY
        self.assertEqual(outlook(33, now + 4 * day, {'perDay': 30}, now), ('runout', now + int(1.1 * day)))
        self.assertEqual(outlook(28, now + 0.9 * day, {'perDay': 3}, now)[0], 'gain')
        self.assertEqual(outlook(28, now + 0.9 * day, None, now)[0], 'ok', 'no gain without a record')
        self.assertEqual(outlook(30, now + 4.5 * day, None, now)[0], 'save', 'less left than time, and no record yet')
        self.assertEqual(outlook(74, now + 5 * day, {'perDay': 2}, now)[0], 'ok')
        self.assertEqual(outlook(0, now + day, None, now)[0], 'empty')
        self.assertEqual(outlook(50, now - 1, None, now), (None, None))
        row = lambda i, state, out=None, reset='2027-01-01': {'id': i, 'state': state, 'runsOutAt': out, 'weekly': {'resetsAt': reset}}
        alerts = UsageMeter.alerts([row('a', 'runout', 9), row('b', 'gain'), row('c', 'runout', 5), row('d', 'ok')])
        self.assertEqual(alerts, [{'id': 'c', 'kind': 'runout'}, {'id': 'b', 'kind': 'gain'}])
        first = {**row('e', 'gain', reset='2027-01-05'), 'useFirst': {'name': 'r', 'until': '2026-12-25T16:59:00+09:00'}}
        self.assertEqual(UsageMeter.alerts([row('b', 'gain'), first])[0]['id'], 'e', 'a reset that ends sooner than any limit')

    def test_history_is_private_kept_across_restarts_and_never_repeats_a_cached_reading(self):
        with tempfile.TemporaryDirectory() as folder:
            answers = self.answers()
            meter = self.meter(folder, answers)
            meter.snapshot(refresh=True)
            self.now[0] += 400  # the token reading is kept 15 minutes
            meter.snapshot(refresh=True)
            path = Path(folder, 'history.jsonl')
            ids = [json.loads(line)['id'] for line in path.read_text().splitlines()]
            self.assertEqual((ids.count('one'), ids.count('two')), (2, 1))
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            path.write_text(path.read_text() + 'broken\n{"id": "one"}\n')
            self.assertEqual(len(self.meter(folder, answers).history['one']), 2)

    def test_routes_show_the_last_choices_and_nothing_else_from_the_log(self):
        with tempfile.TemporaryDirectory() as folder:
            log = Path(folder, 'routes.jsonl')
            log.write_text(''.join(json.dumps({'at': i, 'target': '하나', 'model': 'm', 'reason': '이유', 'task': 'DO_NOT_EXPOSE'}) + '\n'
                                   for i in range(1, 9)) + 'broken\n')
            routes = self.meter(folder, self.answers(), routingLog=str(log)).snapshot()['routes']
            self.assertEqual([r['at'] for r in routes], [8, 7, 6, 5, 4, 3])
            self.assertNotIn('DO_NOT_EXPOSE', json.dumps(routes))
            self.assertEqual(self.meter(folder, self.answers(), routingLog=str(log) + 'x').snapshot()['routes'], [])

    def test_settings_check_the_cards(self):
        base = {'provider': 'helper', 'resources': '~/helpers', 'python': '/usr/bin/python3', 'codex': '/fixture/codex',
                'codexHelper': 'codex-usage.py', 'codexAccounts': [{'key': 'alpha', 'label': '알파'}]}
        good = {'id': 'a', 'kind': 'codex', 'source': 'codex:alpha', 'name': '알파'}
        home = Path('/fixture')
        self.assertEqual(settings._usage({**base, 'accounts': [good], 'routingLog': '~/r.jsonl'}, home)['accounts'], [good])
        for bad in ([], [good, good], [{**good, 'source': 'file:/etc'}], [{**good, 'kind': 'api'}], [{**good, 'kind': 'x'}],
                    [{'id': 'b', 'kind': 'claude', 'name': '이름'}], [{**good, 'extra': 1}]):
            with self.assertRaises(ValueError):
                settings._usage({**base, 'accounts': bad}, home)


class QuickRefresh(unittest.TestCase):
    def test_a_quick_refresh_reads_at_once_without_the_full_scan(self):
        host = {'name': 'fixture', 'label': 'Fixture', 'local': True}
        board = server.Board([host], 120, runner=lambda *a: {})
        now = [10_000.0]
        board.clock = lambda: now[0]
        polls = []
        board.start_polls = lambda queued, full=False: (polls.append((len(queued), full)), [board.state[h['name']].update(refreshing=False) for h in queued],
                                                        board.attempted.update({h['name']: now[0] for h in queued}))
        board.request_refresh('fixture')
        now[0] += 6
        board.request_refresh('fixture')
        board.request_refresh('fixture', force=True, full=False)
        now[0] += 6
        board.request_refresh('fixture', force=True)
        self.assertEqual(polls, [(1, False), (0, False), (1, False), (1, True)])


class ClaudeTokenTest(unittest.TestCase):
    """Claude on the host's long-lived token: one short CLI turn's rate_limit_event."""

    STREAM = b'\n'.join([
        b'{"type":"system","subtype":"init"}', b'not json',
        json.dumps({'type': 'rate_limit_event', 'rate_limit_info': {'status': 'allowed', 'unifiedWindows': {
            'seven_day': {'utilization': 0.31, 'resetsAt': 1794438000, 'status': 'allowed'},
            'five_hour': {'utilization': 0.075, 'resetsAt': 1794222000}}}}).encode(),
        b'{"type":"result","subtype":"success"}'])

    def test_the_last_rate_limit_event_becomes_the_helper_shape(self):
        import usage
        value = usage.token_usage(self.STREAM)
        self.assertEqual(value['status'], 'ready')
        self.assertEqual(value['usage']['windows']['seven_day'], {'used_percentage': 31.0, 'resets_at': '2026-11-11T23:00:00Z'})
        self.assertAlmostEqual(value['usage']['windows']['five_hour']['used_percentage'], 7.5)
        self.assertIsNone(usage.token_usage(b'{"type":"result"}\n'), 'no event, no reading')
        self.assertIsNone(usage.token_usage(json.dumps({'type': 'rate_limit_event', 'rate_limit_info': {
            'unifiedWindows': {'seven_day': {'utilization': True}}}}).encode()))
        provider = UsageMeter(config('/nonexistent')).claude_provider(value)
        self.assertEqual(provider['remaining'], 69)
        self.assertEqual([w['remaining'] for w in provider['rows'][0]['windows']], [69, 92])

    def meter(self, token_values, now=1000.0):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder)
        for name in ('codex-usage.py', 'claude-usage.py', 'python3'):
            Path(folder, name).write_text('')
        helper_calls, token_calls, clock = [], [], [now]

        def runner(argv):
            helper_calls.append(argv)
            return CLAUDE if 'claude-usage.py' in argv[1] else None

        def token_reader():
            token_calls.append(clock[0])
            return token_values.pop(0) if token_values else None
        meter = UsageMeter(config(folder, codexHelper=None), runner=runner, clock=lambda: clock[0], threaded=False,
                           token_reader=token_reader)
        return meter, helper_calls, token_calls, clock

    def test_the_token_answers_first_and_the_helper_only_when_it_cannot(self):
        import usage
        reading = usage.token_usage(self.STREAM)
        meter, helper_calls, token_calls, clock = self.meter([reading])
        claude = next(p for p in meter.snapshot(refresh=True)['providers'] if p['id'] == 'claude')
        self.assertEqual((claude['status'], claude['remaining']), ('ready', 69))
        self.assertEqual(helper_calls, [], 'the claude.ai login helper is not asked')
        # A long-lived token that cannot answer (no token, CLI failure): the helper still can.
        meter, helper_calls, token_calls, clock = self.meter([])
        claude = next(p for p in meter.snapshot(refresh=True)['providers'] if p['id'] == 'claude')
        self.assertEqual(claude['status'], 'ready')
        self.assertEqual(len(helper_calls), 1)

    def test_automatic_reads_are_spaced_and_a_refresh_asks_again(self):
        import usage
        reading = usage.token_usage(self.STREAM)
        meter, helper_calls, token_calls, clock = self.meter([reading, reading, reading])
        meter.snapshot(refresh=True)
        clock[0] += 400
        meter.snapshot(refresh=True)
        self.assertEqual(len(token_calls), 1, 'a page read inside 15 minutes reuses the reading')
        clock[0] += 30
        meter.snapshot(force=True)
        self.assertEqual(len(token_calls), 2, 'a refresh asks again')
        clock[0] += usage.CLAUDE_TOKEN_EVERY + 1
        meter.snapshot(refresh=True)
        self.assertEqual(len(token_calls), 3)

    def test_the_cli_turn_runs_on_the_token_without_settings_tools_or_a_saved_session(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            (home / '.claude').mkdir()
            (home / '.claude/settings.json').write_text(json.dumps({'env': {'CLAUDE_CODE_OAUTH_TOKEN': 'tok'}}))
            cli = home / 'claude'
            cli.write_text('#!/bin/sh\n')
            meter = UsageMeter(config('/nonexistent', claude=str(cli)), home=home)
            with patch('usage.subprocess.run', return_value=subprocess.CompletedProcess([], 0, self.STREAM, b'')) as run:
                self.assertEqual(meter.read_claude_token()['status'], 'ready')
            argv, kwargs = run.call_args.args[0], run.call_args.kwargs
            self.assertEqual(argv[:3], [str(cli), '-p', '.'])
            for flag, value in (('--model', 'haiku'), ('--tools', ''), ('--setting-sources', ''), ('--output-format', 'stream-json')):
                self.assertEqual(argv[argv.index(flag) + 1], value)
            self.assertIn('--no-session-persistence', argv)
            self.assertEqual(kwargs['env']['CLAUDE_CODE_OAUTH_TOKEN'], 'tok')
            self.assertEqual(sorted(kwargs['env']), ['CLAUDE_CODE_OAUTH_TOKEN', 'HOME', 'LANG', 'PATH'])
            with patch('usage.subprocess.run', return_value=subprocess.CompletedProcess([], 1, b'', b'')):
                self.assertIsNone(meter.read_claude_token())
            (home / '.claude/settings.json').write_text('{}')
            with patch('usage.subprocess.run') as run:
                self.assertIsNone(meter.read_claude_token(), 'no token, no call')
                run.assert_not_called()


if __name__ == '__main__':
    unittest.main()
