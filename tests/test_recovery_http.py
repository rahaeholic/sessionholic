"""Loopback recovery API + temporary native DB; no real CLI, SSH or session starts."""
import copy
import http.client
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from urllib.parse import parse_qs, urlencode, urlsplit
from unittest.mock import Mock, patch

import collector
import launch
import native_chat
import server
from events import chat_ref, watch_key
from push import PushService
from session_recovery import RecoveryError, RetainedSessions, RecoverySessions


HOST = {'name': 'fixture-local', 'label': 'Fixture', 'local': True}
SID = '019aaaaa-0000-7000-8000-000000000001'


class RecoveryFixtureTerminals:
    def __init__(self, records=()):
        self.records = list(records)
        self.creates = 0
        self.inputs = 0

    def list(self):
        return copy.deepcopy(self.records)

    def create(self, *args, **kwargs):
        self.creates += 1
        raise AssertionError('recovery lookup started a terminal')

    def write(self, *args, **kwargs):
        self.inputs += 1
        raise AssertionError('recovery lookup sent input')

    def send_keys(self, *args, **kwargs):
        self.inputs += 1
        raise AssertionError('recovery lookup sent keys')


class RecoveryHttpTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.state = self.root / 'state'
        self.home = self.root / 'native-home'
        self.account = self.home / '.codex'
        self.account.mkdir(parents=True)
        self.project = self.home / 'fixture-project'
        self.project.mkdir()
        self.db = self.account / 'state_5.sqlite'
        with sqlite3.connect(self.db) as db:
            db.execute('CREATE TABLE threads (id TEXT PRIMARY KEY,cwd TEXT,archived INTEGER)')
            db.execute('INSERT INTO threads VALUES (?,?,0)', (SID, str(self.project)))
        self.native = {'host': HOST['name'], 'agent': 'codex', 'id': SID,
                       'home': '.codex', 'cwd': str(self.project)}
        self.ref = {key: self.native[key] for key in ('host', 'agent', 'id', 'home')}
        self.calls = []
        self.httpd = self.thread = None
        self.addCleanup(self.close_server)
        config = patch.object(server, 'CONFIG_DIR', self.root / 'unused-config')
        config.start(); self.addCleanup(config.stop)
        logs = patch.object(server.Handler, 'log_request', lambda *_: None)
        logs.start(); self.addCleanup(logs.stop)
        messages = patch.object(server.Handler, 'log_message', lambda *_: None)
        messages.start(); self.addCleanup(messages.stop)
        terminal = {'id': 'a' * 32, 'nativeSource': self.native, 'mode': 'attach', 'closed': True,
                    'alive': False, 'closedReason': 'released', 'title': 'fixture saved work',
                    'updatedAt': 100, 'openedAt': 200}
        self.start_server([terminal])

    def start_server(self, records=()):
        # The source is deliberately outside the current bounded snapshot. Only the
        # server-held locator and its exact native DB row may bring it back.
        self.board = server.Board([HOST], 60, runner=lambda *_: {'codex': [], 'claude': []}, live=False)
        self.board.poll(HOST)
        self.terms = RecoveryFixtureTerminals(records)
        self.flow = server.Workflow(self.board, self.terms, self.state)
        def rpc(host, operation, args=None, timeout=30):
            self.calls.append((host['name'], operation, copy.deepcopy(args), timeout))
            if operation != 'recover_session':
                raise AssertionError('unexpected native operation: ' + operation)
            return launch.recover_saved_session(args['source'], self.home)
        self.flow.transfers.rpc = rpc
        self.httpd = server.make_server('127.0.0.1', 0, self.board, 'fixture-recovery-token',
            terminals=self.terms, workflow=self.flow, state_dir=self.state, push=False, automatic_work=False)
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        self.thread.start()
        self.port = self.httpd.server_address[1]

    def close_server(self):
        if self.httpd is not None:
            self.httpd.shutdown()
            self.thread.join(2)
            self.httpd.server_close()
            self.httpd = None

    def request(self, method, path, body=None, *, authorized=True):
        connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        headers = {'Authorization': 'Bearer fixture-recovery-token'} if authorized else {}
        if method == 'POST':
            headers.update({'Content-Type': 'application/json', 'X-CSRF-Token': self.httpd.csrf})
        try:
            connection.request(method, path, json.dumps(body) if body is not None else None, headers)
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def recover(self, ref=None, **kwargs):
        return self.request('GET', '/api/session/recover?' + urlencode(self.ref if ref is None else ref), **kwargs)

    def snapshot(self):
        code, snapshot = self.request('GET', '/api/snapshot')
        self.assertEqual(code, 200)
        return snapshot

    def assert_no_execution(self):
        self.assertEqual(self.terms.creates, 0)
        self.assertEqual(self.terms.inputs, 0)
        self.assertTrue(all(call[1] == 'recover_session' for call in self.calls))

    def test_claude_board_display_contract_matches_shared_fixtures(self):
        for path in sorted(Path(__file__).with_name('parity').glob('*.json')):
            for case in json.loads(path.read_text(encoding='utf-8')):
                with self.subTest(case=case['name']):
                    server.TERMINAL_MARK_CACHE.clear()
                    snapshot = case['snapshot']
                    recoveries = snapshot['recoverySessions']
                    expected = case['expected']
                    self.terms.records = copy.deepcopy(case['terminals'])
                    with patch.object(self.board, 'snapshot', side_effect=lambda: copy.deepcopy(snapshot)), \
                            patch.object(self.board, 'version', snapshot['version']), \
                            patch.object(self.httpd, 'boot_id', snapshot['bootId']), \
                            patch.object(server.Handler, 'recovery_sessions',
                                         side_effect=lambda: (copy.deepcopy(recoveries), None)):
                        result = self.snapshot()
                        status, terminals = self.request('GET', '/api/terminals')
                    self.assertEqual(status, 200)
                    self.assertEqual(len(result['hosts']), len(snapshot['hosts']))
                    for actual_host, input_host, fields in zip(result['hosts'], snapshot['hosts'], expected['claude']):
                        rows = actual_host['data']['claude']
                        self.assertEqual([{key: row[key] for key in ('boardSource', 'boardDuplicateOf')}
                                          for row in rows], fields)
                        self.assertEqual([{key: row[key] for key in original}
                                          for row, original in zip(rows, input_host['data']['claude'])],
                                         input_host['data']['claude'])
                    self.assertEqual([row['boardRecovery'] for row in result['recoverySessions']], expected['recoveries'])
                    self.assertEqual([{key: row[key] for key in original}
                                      for row, original in zip(result['recoverySessions'], recoveries)], recoveries)
                    self.assertEqual({row['id']: row.get('boardLauncher') for row in terminals['terminals']},
                                     expected['launchers'])
                    self.assertEqual({row['id']: row.get('boardTerminalMark') for row in terminals['terminals']},
                                     expected['terminalMarks'])
                    self.assertEqual([{key: val for key, val in row.items() if key not in ('boardLauncher', 'boardTerminalMark')}
                                      for row in terminals['terminals']], case['terminals'])
                    self.assertEqual(self.terms.records, case['terminals'])
                    self.assert_no_execution()
                    alias = expected.get('notificationAlias')
                    if alias:
                        host = snapshot['hosts'][0]
                        row = host['data']['claude'][1]
                        key = PushService.row_key(host, 'claude', row)
                        notice = PushService.notice(SimpleNamespace(clock=lambda: 100),
                            {'row': row, 'host': host, 'key': key, 'kind': 'needs_input'})
                        self.assertEqual(parse_qs(urlsplit(notice['url']).query), {'session': [alias['key']]})

    def test_terminal_marks_reuse_the_last_decision_until_the_board_or_a_terminal_changes(self):
        server.TERMINAL_MARK_CACHE.clear()
        row = {'agent': 'codex', 'id': 'codex-1', 'home': '.codex-fixture', 'cwd': '/fixture/c'}
        state = {'version': 7, 'hosts': [{'name': 'fixture-host', 'data': {'codex': [row], 'claude': []}}]}
        calls = []
        board = SimpleNamespace(version=7, snapshot=lambda: calls.append(1) or copy.deepcopy(state))
        terminal = {'id': 'a' * 32, 'alive': True, 'mode': 'attach',
                    'nativeSource': {'host': 'fixture-host', 'agent': 'codex', 'home': '.codex-fixture', 'id': 'codex-1', 'cwd': '/fixture/c'}}
        first = server.annotate_board_terminal_marks(board, [terminal], 'boot')
        self.assertEqual(first[0]['boardTerminalMark']['listedRows'], [['fixture-host', 'codex', 0, 0]])
        server.annotate_board_terminal_marks(board, [dict(terminal)], 'boot')
        self.assertEqual(len(calls), 1, 'same board version and terminal fields: no new snapshot')
        board.version = 8
        state['hosts'][0]['data']['codex'] = []
        self.assertEqual(server.annotate_board_terminal_marks(board, [terminal], 'boot')[0]['boardTerminalMark']['listedRows'], [])
        moved = {**terminal, 'nativeSource': {**terminal['nativeSource'], 'id': 'codex-2'}}
        server.annotate_board_terminal_marks(board, [moved], 'boot')
        self.assertEqual(len(calls), 3)

    def test_mixed_claude_rows_preserve_recovery_and_exact_launcher_in_both_orders(self):
        position = [HOST['name'], 'claude', 0]
        for interactive_index in (0, 1):
            with self.subTest(interactive_index=interactive_index):
                sid = '11111111-1111-4111-8111-%012d' % interactive_index
                active = {'agent': 'claude', 'id': '', 'sessionId': sid, 'kind': 'interactive', 'cwd': '/fixture/work'}
                background = {**active, 'id': 'background-worker-%d' % interactive_index, 'kind': 'background'}
                rows = [active, background] if interactive_index == 0 else [background, active]
                hidden = {**rows[1], 'host': HOST['name'], 'id': rows[1]['id'] or sid}
                with patch.object(self.board, 'runner', return_value={'codex': [], 'claude': rows}):
                    self.assertTrue(self.board.poll(HOST))
                self.flow.recoveries.remember(hidden, closed_reason='released')
                self.terms.records = [{'id': 'b' * 32, 'alive': True, 'mode': 'new-session', 'linkConfidence': 'exact',
                                       'nativeSource': {**active, 'host': HOST['name'], 'id': sid}}]
                snapshot = self.snapshot()
                self.assertEqual(snapshot['hosts'][0]['data']['claude'][1]['boardDuplicateOf'], position)
                recovery = next(row for row in snapshot['recoverySessions']
                                if row.get('sessionId') == sid and row['id'] == hidden['id'])
                self.assertEqual(recovery['boardRecovery'], {'listedRow': position, 'retainedAction': 'merge'})
                status, result = self.recover(hidden)
                self.assertEqual((status, result['session']['id']), (200, hidden['id']))
                status, result = self.request('GET', '/api/terminals')
                self.assertEqual(status, 200)
                # Listing a terminal can record its recovery, publishing a newer snapshot.
                current = self.snapshot()
                self.assertEqual(result['terminals'][0]['boardLauncher'], {
                    'bootId': current['bootId'], 'snapshotVersion': current['version'],
                    'listedRow': [HOST['name'], 'claude', interactive_index],
                })
                self.assertEqual(self.calls, [])
                self.assert_no_execution()

    def test_shared_claude_key_keeps_both_execution_kinds_exact(self):
        for interactive_index in (0, 1):
            with self.subTest(interactive_index=interactive_index):
                sid = '22222222-2222-4222-8222-%012d' % interactive_index
                active = {'agent': 'claude', 'id': sid, 'sessionId': sid, 'kind': 'interactive', 'cwd': '/fixture/work',
                          'state': 'idle'}
                background = {**active, 'kind': 'background', 'state': 'working'}
                rows = [active, background] if interactive_index == 0 else [background, active]
                collected = collector.claude_session_rows(rows, [], {}, transcripts={})
                for row in collected:
                    row['runtimeReadToken'] = 'a' * 16 + ':%d' % (interactive_index + 1)
                stream = SimpleNamespace(name=HOST['name'], stopping=False, delivered=False)
                with patch.dict(self.board.streams, {HOST['name']: stream}):
                    self.assertTrue(self.board.apply_live(stream, {'claude': collected, 'codex': []}))
                snapshot = self.snapshot()
                phases = {'background': 'working', 'interactive': 'idle'}
                self.assertEqual({row['kind']: row['phase'] for row in snapshot['hosts'][0]['data']['claude']}, phases)
                self.assertEqual({row['kind']: row['runtimeObservation']['phase']
                                  for row in snapshot['hosts'][0]['data']['claude']}, phases)
                ref = {'host': HOST['name'], 'agent': 'claude', 'id': sid, 'sessionId': sid}
                representative = rows[0]['kind']
                self.assertEqual(self.board.source(ref)['kind'], representative)
                kinds = ('background', 'interactive')
                resolved = [self.board.source({**ref, 'kind': kind}) for kind in kinds]
                self.assertEqual(tuple(row['kind'] for row in resolved), kinds)
                keys = [self.httpd.chat.state_key(row) for row in resolved]
                self.assertNotEqual(*keys)
                self.assertEqual(keys, [watch_key(chat_ref(self.httpd.chat.watch_identity(row))) for row in resolved])
                with patch.object(native_chat.native, '_claude_binary', return_value='fixture-claude'), \
                        patch.object(native_chat.native, '_claude_run', return_value=json.dumps(rows)):
                    self.assertEqual(native_chat._agents_row(ref, self.home, 0, resolved[1]), active)
                    self.assertEqual(native_chat._agents_row(ref, self.home, 0, resolved[0]), background)
                launcher = {'id': 'b' * 32, 'alive': True, 'mode': 'new-session', 'linkConfidence': 'exact',
                            'nativeSource': {**active, 'host': HOST['name']}}
                attach = {'id': 'c' * 32, 'alive': True, 'mode': 'attach', 'linkConfidence': 'exact',
                          'nativeSource': {**background, 'host': HOST['name']}}
                self.terms.records = [launcher]
                status, body = self.request('GET', '/api/terminals')
                self.assertEqual(status, 200)
                self.assertEqual(body['terminals'][0]['boardLauncher']['listedRow'],
                                 [HOST['name'], 'claude', interactive_index])
                rpc_kinds = []

                def read_state(host, operation, args, timeout):
                    self.assertEqual((operation, args['action']), ('chat', 'read'))
                    kind = args['source']['kind']
                    rpc_kinds.append(kind)
                    return {'phase': phases[kind], 'runtimeKnown': True, 'messages': [], 'capabilities': {}}

                self.terms.records = []
                legacy_ref = {key: value for key, value in ref.items() if key != 'sessionId'}
                for recovery_present in (True, False):
                    with self.subTest(recovery_present=recovery_present), \
                            patch.object(self.flow.recoveries, 'get', wraps=self.flow.recoveries.get) as recover, \
                            patch.object(self.flow.transfers, 'rpc', side_effect=read_state):
                        if not recovery_present:
                            recover.return_value = None
                        for source in (legacy_ref, ref):
                            code, state = self.request('POST', '/api/chat/state', {'source': source})
                            self.assertEqual(code, 200)
                            self.assertEqual(state['phase'], phases[representative])
                            self.assertEqual(state['route'], {**legacy_ref, 'home': None})
                        recover.assert_not_called()
                        self.assertEqual(rpc_kinds.pop(), representative)
                        self.httpd.chat._forget_state(resolved[1])

                for terminals in ([attach, launcher], [launcher, attach]):
                    self.terms.records = terminals
                    with patch.object(self.flow.transfers, 'rpc', side_effect=read_state), \
                            patch.object(self.terms, 'claude_pane_available', create=True, return_value=True), \
                            patch.object(self.terms, 'capture', create=True, return_value='') as capture:
                        for terminal in (attach, launcher):
                            kind = terminal['nativeSource']['kind']
                            capture.reset_mock()
                            code, state = self.request('POST', '/api/chat/state', {'source': {**ref, 'kind': kind}})
                            self.assertEqual(code, 200)
                            self.assertEqual(state['phase'], phases[kind])
                            self.assertEqual(state['route']['kind'], kind)
                            self.assertEqual(state['route']['sessionId'], sid)
                            self.assertEqual(state['runtimeObservation']['phase'], phases[kind])
                            self.assertEqual(state['terminalConnection']['id'], terminal['id'])
                            self.assertTrue(capture.call_args_list)
                            self.assertTrue(all(call.args[0] == terminal['id'] for call in capture.call_args_list))
                    self.assertTrue(all(key in self.httpd.chat.cache for key in keys))
                    self.httpd.chat._forget_state(resolved[1])
                    self.assertTrue(all(key not in self.httpd.chat.cache for key in keys))
                self.assertEqual(tuple(rpc_kinds), kinds * 2)
                self.assert_no_execution()

    def test_recovery_tracks_claude_uuid_when_an_old_worker_id_is_reused(self):
        sid = '11111111-1111-4111-8111-111111111112'
        row = {'agent': 'claude', 'id': 'fixture-current-worker', 'sessionId': sid,
               'kind': 'interactive', 'cwd': '/fixture/right'}
        saved = {**row, 'host': HOST['name'], 'id': 'fixture-worker'}
        reused = {**row, 'id': saved['id'], 'sessionId': '11111111-1111-4111-8111-111111111113'}
        self.flow.recoveries.remember(saved, closed_reason='released')
        for index, rows in ((0, [row]), (1, [reused, row]), (0, [row, reused])):
            with self.subTest(index=index, count=len(rows)):
                collected = collector.claude_session_rows(rows, [], {}, transcripts={})
                with patch.object(self.board, 'runner', return_value={'codex': [], 'claude': collected}):
                    self.assertTrue(self.board.poll(HOST))
                result = self.snapshot()
                recovery = next(item for item in result['recoverySessions']
                                if item['id'] == saved['id'] and item.get('sessionId') == sid)
                self.assertEqual(recovery['closedReason'], 'released')
                self.assertEqual(recovery['boardRecovery'], {'listedRow': [HOST['name'], 'claude', index],
                                                            'retainedAction': 'hide'})
        self.assert_no_execution()

    def test_launcher_preserves_folder_when_non_uuid_worker_is_reused(self):
        row = {'agent': 'claude', 'id': 'fixture-worker', 'sessionId': 'fixture-transcript',
               'kind': 'interactive', 'cwd': '/fixture/right'}
        wrong = {**row, 'cwd': '/fixture/wrong'}
        background = {**row, 'kind': 'background'}
        ref = {**row, 'host': HOST['name']}
        self.terms.records = [{'id': 'd' * 32, 'alive': True, 'mode': 'new-session', 'linkConfidence': 'exact', 'nativeSource': ref}]
        for index, rows in ((2, [wrong, background, row]), (0, [row, background, wrong])):
            with self.subTest(index=index):
                with patch.object(self.board, 'runner', return_value={'codex': [], 'claude': rows}):
                    self.assertTrue(self.board.poll(HOST))
                for lookup in (self.board.source, self.httpd.chat.resolve):
                    self.assertEqual(lookup(ref)['cwd'], '/fixture/right')
                    self.assertEqual(lookup({**ref, 'cwd': wrong['cwd']})['cwd'], '/fixture/wrong')
                right = self.board.source(ref)
                wrong_row = self.board.source({**ref, 'cwd': wrong['cwd']})
                self.assertNotEqual(self.httpd.chat.state_key(right), self.httpd.chat.state_key(wrong_row))
                with patch.object(native_chat.native, '_claude_binary', return_value='fixture-claude'), \
                        patch.object(native_chat.native, '_claude_run', return_value=json.dumps(rows)):
                    self.assertEqual(native_chat._agents_row(ref, self.home, 0, right), row)
                status, body = self.request('GET', '/api/terminals')
                self.assertEqual(status, 200)
                self.assertEqual(body['terminals'][0]['boardLauncher']['listedRow'], [HOST['name'], 'claude', index])
        self.assert_no_execution()

    def test_plan_in_live_and_retained_lists(self):
        raw = {'id': '', 'sessionId': SID, 'kind': 'interactive', 'cwd': '/fixture/work', 'pid': 9}
        rows = collector.claude_session_rows([raw], [], {}, transcripts={})
        with patch.object(self.httpd.claude_plans, 'launch_plan', return_value='max'), \
                patch.object(self.board, 'runner', return_value={'codex': [], 'claude': rows}):
            self.assertTrue(self.board.poll(HOST))
        snapshot = self.snapshot()
        self.assertEqual(snapshot['hosts'][0]['data']['claude'][0]['claudePlan'], 'max')
        code, page = self.request('GET', '/api/session/retained')
        self.assertEqual(code, 200)
        for records in (snapshot['recoverySessions'], page['sessions']):
            row = next(r for r in records if r.get('sessionId') == SID)
            self.assertEqual(row['claudePlan'], 'max')
            self.assertTrue(all('claudePlan' not in r for r in records if r['agent'] == 'codex'))

    def test_duplicate_interactive_pids_share_retained_mark(self):
        sid = '33333333-3333-4333-8333-333333333333'
        raw = {'id': '', 'sessionId': sid, 'kind': 'interactive', 'cwd': '/fixture/work'}
        saved = {**raw, 'host': HOST['name'], 'agent': 'claude', 'id': sid}
        self.flow.recoveries.remember(saved, closed_reason='released')
        for pids in ((9, 10), (10, 9)):
            with self.subTest(pids=pids):
                rows = collector.claude_session_rows([{**raw, 'pid': pid} for pid in pids], [], {}, transcripts={})
                with patch.object(self.board, 'runner', return_value={'codex': [], 'claude': rows}):
                    self.assertTrue(self.board.poll(HOST))
                snapshot = self.snapshot()
                actual = snapshot['hosts'][0]['data']['claude']
                self.assertEqual([(row['id'], row['pid']) for row in actual], [('', pid) for pid in pids])
                representative = [HOST['name'], 'claude', 0]
                self.assertEqual(actual[1]['boardDuplicateOf'], representative)
                recovery = next(row for row in snapshot['recoverySessions'] if row['id'] == sid)
                self.assertEqual(recovery['closedReason'], 'released')
                self.assertEqual(recovery['boardRecovery'], {'listedRow': representative, 'retainedAction': 'merge'})
                self.assertEqual(self.board.source(saved)['pid'], pids[0])
                self.assert_no_execution()

    def test_recover_authentication_and_untrusted_browser_references_never_reach_native(self):
        self.assertEqual(self.recover(authorized=False)[0], 401)
        for change in ({'id': '019aaaaa-0000-7000-8000-000000000099'}, {'home': '.codex-other'},
                       {'home': '../.codex'}, {'cwd': str(self.root / 'browser-chosen-folder')}):
            with self.subTest(change=change):
                code, _body = self.recover({**self.ref, **change})
                self.assertEqual(code, 400)
        self.assertEqual(self.calls, [])
        self.assert_no_execution()

    def test_authenticated_lookup_uses_only_the_stored_source_and_never_executes_browser_options(self):
        before = self.db.read_bytes()
        code, data = self.recover({**self.ref, 'argv': 'browser arbitrary command', 'resume': '1'})
        self.assertEqual(code, 200)
        actual = data['session']
        self.assertEqual({key: actual[key] for key in self.native}, self.native)
        self.assertEqual((actual['phase'], actual['runtimeKnown'], actual['recoverySource']), ('unknown', False, True))
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0], (HOST['name'], 'recover_session', {'source': self.native}, 20))
        self.assertEqual(self.db.read_bytes(), before)
        self.assert_no_execution()

    def test_outside_list_opened_and_seen_posts_keep_display_marks_without_another_native_read(self):
        self.assertEqual(self.recover()[0], 200)
        self.calls.clear()
        before = int(time.time())
        code, opened = self.request('POST', '/api/session/opened', {'source': self.ref})
        self.assertEqual(code, 200)
        self.assertGreaterEqual(opened['openedAt'], before)
        code, seen = self.request('POST', '/api/session/seen', {'source': self.ref, 'updatedAt': 9999})
        self.assertEqual((code, seen['seenAt']), (200, 100))
        snapshot = self.snapshot()
        self.assertEqual(snapshot['hosts'][0]['data']['codex'], [])
        recovered = snapshot['recoverySessions'][0]
        self.assertEqual((recovered['id'], recovered['seenAt'], recovered['openedAt']), (SID, 100, opened['openedAt']))
        self.assertEqual(self.calls, [])
        self.assert_no_execution()

    def test_recent_recovery_hides_removed_tidied_terminated_and_unreadable_display_metadata(self):
        for suffix, flag in ((2, 'removed'), (3, 'tidied'), (4, 'terminated')):
            source = {**self.native, 'id': '019aaaaa-0000-7000-8000-%012d' % suffix}
            self.flow.recoveries.remember({**source, 'title': flag, 'openedAt': 200,
                **({'explicitTermination': True} if flag == 'terminated' else {})})
            if flag == 'removed':
                self.httpd.session_removed.mark(source, 300)
            elif flag == 'tidied':
                self.httpd.session_tidied.mark(source, 300)
        by_id = {row['id']: row for row in self.snapshot()['recoverySessions']}
        self.assertEqual(len(by_id), 3)
        self.assertEqual(by_id['019aaaaa-0000-7000-8000-000000000002']['removedAt'], 300)
        self.assertEqual(by_id['019aaaaa-0000-7000-8000-000000000003']['tidiedAt'], 300)
        self.assertTrue(by_id[SID]['retained'])
        for store in (self.httpd.session_removed, self.httpd.session_tidied):
            with self.subTest(metadata=store.NAME):
                original = store.path.read_bytes()
                store.path.write_bytes(b'fixture-corrupt-display-metadata')
                self.assertEqual(self.snapshot()['recoverySessions'], [])
                store.path.write_bytes(original)
        self.assertEqual(self.calls, [])
        self.assert_no_execution()

    def test_retained_initiator_distinguishes_a_terminal_link_from_observed_evidence(self):
        observed = {**self.native, 'id': '019aaaaa-0000-7000-8000-000000000010',
                    'initiator': 'human', 'initiatorEvidence': 'explicit'}
        self.board.runner = lambda *_: {'codex': [observed], 'claude': []}
        self.board.poll(HOST)
        self.board.runner = lambda *_: {'codex': [], 'claude': []}
        self.board.poll(HOST)

        rows = {row['id']: row for row in self.snapshot()['recoverySessions']}
        self.assertEqual((rows[SID]['initiator'], rows[SID]['initiatorEvidence']), ('human', 'terminal-link'))
        self.assertEqual((rows[observed['id']]['initiator'], rows[observed['id']]['initiatorEvidence']),
                         ('human', 'explicit'))
        self.assert_no_execution()

    def test_slack_origin_blocks_direct_operations_after_leaving_collection(self):
        envelope = '[슬랙 요청]\n- 요청자: 예제\n- 작업 번호: 12\n[처리 원칙] 봇 정책\n[요청]\n합성 요청'
        observed = collector.codex_row(
            {**self.native, 'source': 'exec', 'first_user_message': envelope},
            '.codex', None, 'Fixture', set(), [])
        self.assertEqual(observed.get('botOriginEvidence'), 'request_envelope')
        self.board.runner = lambda *_: {'codex': [observed], 'claude': []}
        self.board.poll(HOST)
        self.assertIsNone(self.flow.bot_request(self.ref))
        with self.assertRaises(ValueError) as listed:
            self.flow.ensure_direct_session(self.ref)
        self.assertIn('원래 봇에서 이어가 주세요.', str(listed.exception))

        # Collection can temporarily omit the first message. The existing
        # listed guard uses the current row, while retention must keep the proof.
        partial = {key: value for key, value in observed.items() if not key.startswith('botOrigin')}
        self.board.runner = lambda *_: {'codex': [partial], 'claude': []}
        self.board.poll(HOST)
        self.flow.ensure_direct_session(self.ref)

        self.board.runner = lambda *_: {'codex': [], 'claude': []}
        self.board.poll(HOST)
        with self.assertRaises(ValueError):
            self.board.source(self.ref)
        source = self.flow.resolve_source(self.ref, verify=True)
        self.assertTrue(source['recoverySource'])

        with self.subTest(path='direct guard'):
            with self.assertRaises(ValueError) as retained:
                self.flow.ensure_direct_session(source)
            self.assertEqual(str(retained.exception), str(listed.exception))
        requests = (
            ('/api/chat/send', {'source': self.ref, 'requestId': 'retained-bot-send', 'text': '합성 입력'}),
            ('/api/chat/connect', {'source': self.ref, 'requestId': 'retained-bot-connect'}),
            ('/api/plan', {'source': self.ref, 'target': {
                'host': HOST['name'], 'agent': 'codex', 'account': 'codex:.codex'}}),
            (f"/api/terminal/{'a' * 32}/input", {'requestId': 'retained-bot-input', 'text': '합성 입력'}),
        )
        with patch.object(self.httpd.chat, 'rpc', return_value={'delivery': 'confirmed'}) as dispatch:
            for path, body in requests:
                with self.subTest(path=path):
                    code, result = self.request('POST', path, body)
                    self.assertEqual((code, result.get('error')), (400, str(listed.exception)))
            dispatch.assert_not_called()
        self.assert_no_execution()
        with self.subTest(path='retained display'):
            row = next(row for row in self.snapshot()['recoverySessions'] if row['id'] == SID)
            self.assertEqual(row.get('botOriginEvidence'), 'request_envelope')
            self.assertEqual(collector.session_category(row), 'bot')

    def test_ordinary_retained_session_still_allows_direct_operations(self):
        # A legacy locator has no origin fields. A collected ordinary row may
        # carry presentation metadata without bot origin.
        for presentation in ({}, {'source': 'cli', 'initiator': 'human'}):
            with self.subTest(presentation=presentation):
                self.flow.recoveries.remember({**self.native, **presentation})
                record = self.flow.recoveries.get(self.ref)
                self.assertNotIn('botOrigin', record.get('presentation', {}))
                source = self.flow.resolve_source(self.ref, verify=True)
                self.assertTrue(source['recoverySource'])
                self.flow.ensure_direct_session(source)

    def test_direct_operations_refuse_unreadable_retained_catalog(self):
        with patch.object(self.flow.recoveries, 'get', side_effect=RecoveryError()):
            with self.assertRaises(RecoveryError):
                self.flow.ensure_direct_session(self.native)

    def test_direct_operations_refuse_ambiguous_retained_identity(self):
        worker = {'host': HOST['name'], 'agent': 'claude', 'id': 'fixture-worker',
                  'cwd': str(self.project), 'kind': 'background'}
        for session_id in (SID, '019aaaaa-0000-7000-8000-000000000002'):
            self.flow.recoveries.remember({**worker, 'sessionId': session_id})
        self.assertIsNone(self.flow.recoveries.get(worker))
        with self.assertRaises(RecoveryError):
            self.flow.ensure_direct_session(worker)
        self.flow.ensure_direct_session({**worker, 'sessionId': SID})

    def test_pages_hold_old_released_and_listed_rows_with_bounded_work_and_display_marks(self):
        old = {**self.native, 'id': '019aaaaa-0000-7000-8000-000000000023', 'source': 'cli',
               'title': 'fixture from collection only', 'updatedAt': 3}
        self.board.runner = lambda *_: {'codex': [old], 'claude': []}
        self.board.poll(HOST)
        self.board.runner = lambda *_: {'codex': [], 'claude': []}
        self.board.poll(HOST)
        # More than both the old visible cap and the old retention count.
        observations = [({**self.native, 'id': '019aaaaa-0000-7000-8000-%012d' % (100 + index)}, None, 'released')
                        for index in range(510)]
        self.flow.recoveries.remember_many(observations)
        snapshot = self.snapshot()
        self.assertEqual(len(snapshot['recoverySessions']), RetainedSessions.PAGE_SIZE)
        self.assertEqual(snapshot['hosts'][0]['data']['codex'], [])
        self.assertEqual(self.request('GET', '/api/session/retained?after=abc')[0], 400)
        self.assertEqual(self.request('GET', '/api/session/retained?after=1', authorized=False)[0], 401)

        old_ref = {**self.ref, 'id': old['id']}
        self.assertEqual(self.request('POST', '/api/session/remove',
                                      {'source': old_ref, 'removed': True})[0], 200)
        visible_state = self.snapshot()
        self.assertNotEqual(snapshot['retainedDisplayVersion'], visible_state['retainedDisplayVersion'])
        found = {row['id']: row for row in visible_state['recoverySessions']}
        after = visible_state['retainedNextCursor']
        while after:
            with patch.object(self.flow.recoveries, '_decode', wraps=self.flow.recoveries._decode) as decoded:
                code, page = self.request('GET', '/api/session/retained?' + urlencode({'after': after}))
                self.assertLessEqual(decoded.call_count, RetainedSessions.PAGE_SIZE)
            self.assertEqual(code, 200)
            self.assertEqual(page['displayVersion'], visible_state['retainedDisplayVersion'])
            self.assertTrue(found.keys().isdisjoint(row['id'] for row in page['sessions']))
            found.update({row['id']: row for row in page['sessions']})
            last_cursor, after = after, page['nextCursor']
        self.assertEqual(len(found), 512)
        self.assertEqual(found[SID]['closedReason'], 'released')
        self.assertEqual(found[old['id']]['source'], 'cli')
        self.assertIsInstance(found[old['id']]['removedAt'], int)
        self.assertEqual(self.request('POST', '/api/session/remove',
                                      {'source': old_ref, 'removed': False})[0], 200)
        _, page = self.request('GET', '/api/session/retained?' + urlencode({'after': last_cursor}))
        self.assertIsNone(next(row for row in page['sessions'] if row['id'] == old['id'])['removedAt'])
        self.assertEqual(self.calls, [])
        self.close_server()
        self.start_server()
        self.assertIsNotNone(self.flow.recoveries.get(old_ref))

    def test_initial_page_keeps_conversations_the_idle_sweep_ended_lately_with_their_own_title(self):
        now, day = int(time.time()), 86400
        store = self.httpd.session_auto_closed

        def ended(n, days_ago=0, opener=None, **fields):
            sid = 'cccccccc-0000-4000-8000-%012d' % n
            ref = {'host': self.native['host'], 'agent': 'claude', 'id': sid, 'sessionId': sid, 'home': None,
                   'cwd': '/Users/example', 'kind': 'interactive'}
            listed = {**ref, 'title': '대화 제목 %d' % n, 'account': 'personal', 'entrypoint': 'cli', 'initiator': 'unknown', **fields}
            self.flow.recoveries.remember_many([(listed, None, None)], listed=True)
            self.flow.remember_recovery({'id': '%032x' % n, 'title': 'zz', 'account': '기본', 'mode': 'new-session', 'closed': True,
                                         'closedReason': 'released', 'nativeSource': ref, 'linkConfidence': 'exact'})
            if opener:
                self.httpd.session_openers.set(ref, opener)
            store.mark(ref, now - days_ago * day)
            return ref

        helper, mine = ended(1, opener='보조 프로그램'), ended(2)
        self.httpd.session_opened.mark(mine, 100)
        nobody, removed, old, gideon = ended(3), ended(4, opener='보조 프로그램'), ended(5, 8, opener='보조 프로그램'), ended(6, opener='보조 프로그램')
        self.httpd.session_removed.mark(removed, now)
        self.flow.recoveries.remember_many([({**self.native, 'id': '019aaaaa-0000-7000-8000-%012d' % (100 + i)}, None, None)
                                            for i in range(60)])
        with patch.object(server.Handler, 'retained_gideon_origins', return_value={'ok': True, 'sessions': [{'source': {**gideon, 'home': '.claude'}}]}):
            kept = {row['id']: row for row in self.snapshot()['recoverySessions'] if row.get('retainedForUser')}
            self.assertEqual(set(kept), {helper['id'], mine['id']})
            row = kept[helper['id']]
            self.assertEqual((row['title'], row['account'], row['openedBy'], row['closedReason'], row['terminalId']),
                             ('대화 제목 1', 'personal', '보조 프로그램', 'run_released', '%032x' % 1))
            many = [ended(100 + i, opener='보조 프로그램')['id'] for i in range(server.Handler.AUTO_CLOSED_LIMIT + 5)]
            kept = [row['id'] for row in self.snapshot()['recoverySessions'] if row.get('retainedForUser')]
            self.assertLessEqual(len(set(kept) - {mine['id']}), server.Handler.AUTO_CLOSED_LIMIT)
            self.assertIn(mine['id'], kept, 'one the user opened never gives way')
        self.assertEqual(self.calls, [])

    def test_a_start_reads_this_computers_list_once_without_a_page(self):
        board = Mock(hosts=[{'name': 'here', 'local': True}, {'name': 'there', 'local': False}])
        server.collect_local_once(board)
        board.request_refresh.assert_called_once_with('here')

    def test_initial_page_includes_two_exact_manually_opened_conversations_from_one_project(self):
        def source(n, **fields):
            return {**self.native, 'id': '019aaaaa-0000-7000-8000-%012d' % n, **fields}

        opened = source(21, title='같은 프로젝트', source='vscode', initiator='unknown')
        linked = source(22, title='같은 프로젝트')
        removed = source(23)
        tidied = source(24)
        ended = source(25, explicitTermination=True)
        gideon = source(26)
        agent = source(27, source='exec')
        bot = source(28, originator='hermes')
        automated = source(29, openedAt=100)
        sources = (opened, linked, removed, tidied, ended, gideon, agent, bot)
        for ref in (*sources, automated):
            self.flow.recoveries.remember({**ref, 'openedAt': 100}, closed_reason='released')
        for ref in sources:
            self.httpd.session_opened.mark(ref, 100)
        self.httpd.session_labels.set(opened, '같은 프로젝트')
        self.httpd.session_removed.mark(removed, 120)
        self.httpd.session_tidied.mark(tidied, 120)
        self.flow.recoveries.remember_many([(source(100 + i), None, None) for i in range(450)])
        _, cursor = self.flow.recoveries.page()

        with patch.object(server.Handler, 'retained_gideon_origins',
                          return_value={'ok': True, 'sessions': [{'source': gideon}]}):
            snapshot = self.snapshot()
            self.assertEqual(snapshot['retainedNextCursor'], cursor)
            self.assertTrue(snapshot['retainedUserCatalog']['ok'])
            rows = snapshot['recoverySessions']
            self.assertEqual(len(rows), RetainedSessions.PAGE_SIZE + 2)
            self.assertEqual(len({(r['host'], r['agent'], r['home'], r['id']) for r in rows}), len(rows))
            kept = {row['id']: row for row in rows if row.get('retainedForUser')}
            self.assertEqual(set(kept), {opened['id'], linked['id']})
            self.assertEqual((kept[opened['id']]['initiator'], kept[linked['id']]['initiatorEvidence']),
                             ('unknown', 'terminal-link'))
            for row in kept.values():
                self.assertEqual((row['userOpenedAt'], row['lastSeenAt']), (100, 100))
                self.assertEqual((row['phase'], row['runtimeKnown']), ('unknown', False))
            code, page = self.request('GET', '/api/session/retained?' + urlencode({'after': cursor}))
            self.assertEqual(code, 200)
            self.assertEqual(len(page['sessions']), RetainedSessions.PAGE_SIZE)
            self.assertEqual(page['displayVersion'], snapshot['retainedDisplayVersion'])
            self.httpd.session_removed.mark(linked, 130)
            self.assertNotIn(linked['id'], {row['id'] for row in self.snapshot()['recoverySessions']})

        self.board.changed(force=True)
        with patch.object(server.Handler, 'retained_gideon_origins', return_value={'ok': False, 'sessions': []}):
            snapshot = self.snapshot()
            self.assertTrue(snapshot['retainedCatalog']['ok'])
            self.assertFalse(snapshot['retainedUserCatalog']['ok'])
            self.assertEqual(len(snapshot['recoverySessions']), RetainedSessions.PAGE_SIZE)
        self.assertEqual(self.calls, [])
        self.assert_no_execution()

    def test_retained_manual_view_close_survives_restart_without_a_terminal_row(self):
        current = {'id': 'b' * 32, 'nativeSource': self.native, 'mode': 'attach',
                   'alive': True, 'host': HOST['name'], 'openedAt': 100}
        self.terms.records = [current]

        def close(tid):
            self.assertEqual(tid, current['id'])
            current.update(closed=True, alive=False, closedReason='user', closeEffect='view')

        self.terms.close_terminal = close
        code, result = self.request('POST', '/api/terminal/' + current['id'] + '/close', {})
        self.assertEqual((code, result.get('ok')), (200, True))
        self.close_server()
        self.start_server()
        row = self.snapshot()['recoverySessions'][0]
        self.assertEqual((row['id'], row['closedReason'], row['retained']), (SID, 'view_closed', True))
        self.assert_no_execution()

    def test_legacy_migration_keeps_exact_identity_and_close_markers_without_reimport(self):
        state = self.root / 'migration-state'
        legacy = RecoverySessions(state)
        implicit = {**self.native, 'id': '019aaaaa-0000-7000-8000-000000000034'}
        explicit = {**self.native, 'id': '019aaaaa-0000-7000-8000-000000000035'}
        ambiguous = {**self.native, 'id': '019aaaaa-0000-7000-8000-000000000036'}
        legacy.remember(self.native, 'a' * 32, 'released')
        legacy.remember(implicit, 'b' * 32, 'user')
        legacy.remember({**explicit, 'explicitTermination': True}, 'c' * 32, 'user')
        legacy.remember(ambiguous, 'd' * 32, 'user')
        before = legacy.path.read_bytes()
        catalog = RetainedSessions(state)
        self.assertEqual(catalog.page()[0][0]['source'], self.native)
        for source, tid in ((implicit, 'b'), (explicit, 'c'), (ambiguous, 'e')):
            catalog.remember(source, tid * 32, 'view_closed')
        self.assertEqual(catalog.get(implicit)['provenance']['closedReason'], 'view_closed')
        self.assertEqual(catalog.get(explicit)['provenance']['closure'], 'explicit_termination')
        self.assertEqual(catalog.get(ambiguous)['provenance']['closure'], 'legacy_user_close')
        self.assertEqual(catalog.get(ambiguous)['provenance']['terminalId'], 'd' * 32)
        catalog.remember_many([(explicit, None, None), (ambiguous, None, None)], listed=True)
        self.assertEqual({row['source']['id'] for row in catalog.page()[0]}, {SID, implicit['id']})
        self.assertEqual(legacy.path.read_bytes(), before)
        self.assertTrue(catalog.forget(self.ref))
        self.assertIsNone(RetainedSessions(state).get(self.ref))

    def test_hidden_marks_migrate_once_and_stop_evicting_older_user_choices(self):
        from session_labels import SessionRemoved, SessionSeen

        state = self.root / 'removed-migration'
        old = SessionSeen(state)
        old.path = state / 'session-removed.json'
        old.lock_path = state / 'session-removed.lock'
        old.mark(self.native, 1)
        before = old.path.read_bytes()
        with patch('session_labels.MAX_SEEN', 2):
            removed = SessionRemoved(state)
            for i in range(10, 15):
                removed.mark({**self.native, 'id': '019aaaaa-0000-7000-8000-%012d' % i}, i)
        snapshot = {'hosts': [{'name': HOST['name'], 'data': {'codex': [self.native]}}]}
        def removed_at():
            return SessionRemoved(state).decorate(snapshot)['hosts'][0]['data']['codex'][0]['removedAt']
        self.assertEqual(removed_at(), 1)
        self.assertTrue(removed.unmark(self.native))
        self.assertIsNone(removed_at())
        self.assertEqual(old.path.read_bytes(), before)

    def test_corrupt_locator_store_cannot_authorize_native_lookup_or_resurface_recent_work(self):
        self.flow.recoveries.path.write_bytes(b'fixture-corrupt-recovery-locators')
        code, _data = self.recover()
        self.assertNotEqual(code, 200)
        snapshot = self.snapshot()
        self.assertEqual(snapshot['recoverySessions'], [])
        self.assertFalse(snapshot['retainedCatalog']['ok'])
        self.assertEqual(self.calls, [])
        self.assert_no_execution()

    def test_snapshot_does_not_cache_a_transient_catalog_read_failure(self):
        from session_recovery import RecoveryError

        self.snapshot()
        self.snapshot()  # Warm the snapshot cache before forcing a fresh response.
        self.board.changed(force=True)
        with patch.object(self.flow.recoveries, 'page', side_effect=RecoveryError()):
            self.assertFalse(self.snapshot()['retainedCatalog']['ok'])
        recovered = self.snapshot()
        self.assertTrue(recovered['retainedCatalog']['ok'])
        self.assertEqual(recovered['recoverySessions'][0]['id'], SID)

    def test_recovery_locator_survives_http_reload_and_server_restart_after_terminal_trim(self):
        initial = self.snapshot()
        self.assertEqual([row['id'] for row in initial['recoverySessions']], [SID])
        self.assertEqual([row['id'] for row in self.snapshot()['recoverySessions']], [SID])
        self.close_server()
        self.start_server()  # The old display-only terminal history has been trimmed away.
        restarted = self.snapshot()
        self.assertNotEqual(restarted['bootId'], initial['bootId'])
        self.assertEqual(self.terms.records, [])
        self.assertEqual([row['id'] for row in restarted['recoverySessions']], [SID])
        code, result = self.recover()
        self.assertEqual((code, result['session']['id'], result['session']['cwd']), (200, SID, str(self.project)))
        self.assert_no_execution()


    def test_kept_work_is_found_by_its_saved_or_board_title(self):
        def found(text):
            code, body = self.request('GET', '/api/session/retained?' + urlencode({'q': text}))
            self.assertEqual(code, 200)
            self.assertIsNone(body['nextCursor'])
            return [row['id'] for row in body['sessions']]
        self.snapshot()
        self.assertEqual(found('SAVED  work'), [SID])
        self.assertEqual((found('100%'), found('_')), ([], []))
        self.httpd.session_labels.set(self.native, '새 이름')
        self.assertEqual(found('새 이름'), [SID])
        self.assertEqual(self.request('GET', '/api/session/retained?' + urlencode({'q': 'x' * 101}))[0], 400)
        self.assertEqual(self.request('GET', '/api/session/retained?' + urlencode({'q': 'saved', 'after': 'x'}))[0], 400)
        self.assert_no_execution()

    def test_a_name_search_reaches_every_kept_record_page_by_page(self):
        import unicodedata
        store, seen = self.flow.recoveries, []
        for n in range(135):
            store.remember({**self.native, 'id': '019aaaaa-0000-7000-8000-%012d' % (n + 100), 'updatedAt': 1000 + n // 7,
                            'title': unicodedata.normalize('NFD', '정산 %d' % n) if n % 2 else '정산   %d' % n}, 'b' * 32)
        after, pages = None, 0
        while True:
            code, body = self.request('GET', '/api/session/retained?' + urlencode({'q': '정산 ', **({'after': after} if after else {})}))
            self.assertEqual(code, 200)
            seen += [row['id'] for row in body['sessions']]; after = body['nextCursor']; pages += 1
            if not after:
                break
        self.assertEqual((len(seen), len(set(seen)), pages), (135, 135, 3))
        ended = {**self.native, 'id': '019bbbbb-0000-7000-8000-000000000001', 'title': '정산 끝낸 것'}
        store.remember({**ended, 'explicitTermination': True})
        body = self.request('GET', '/api/session/retained?' + urlencode({'q': '정산 끝낸'}))[1]
        self.assertEqual([row['id'] for row in body['sessions']], [ended['id']], 'a terminated one is found too')
        self.assertNotIn(ended['id'], [row['source']['id'] for row in store.page()[0]], 'and stays out of the older pages')

    def test_waiting_windows_are_answered_only_by_a_person_at_the_screen(self):
        calls = []
        self.httpd.waiting_windows = SimpleNamespace(list=lambda: {'windows': []}, act=lambda data: calls.append(data) or {'status': 'closed'})
        self.assertEqual(self.request('GET', '/api/waiting-windows'), (200, {'windows': []}))
        self.assertIn(self.request('GET', '/api/waiting-windows', authorized=False)[0], (401, 403))
        connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        self.addCleanup(connection.close)
        connection.request('POST', '/api/waiting-windows', '{"action": "close"}', {
            'Authorization': 'Bearer fixture-recovery-token', 'Content-Type': 'application/json',
            'X-CSRF-Token': self.httpd.csrf, 'X-Board-Program': 'fixture'})
        self.assertEqual((connection.getresponse().status, calls), (403, []))
        self.assertEqual(self.request('POST', '/api/waiting-windows', {'action': 'close'})[0], 200)
        self.assertEqual(calls, [{'action': 'close'}])


if __name__ == '__main__':
    unittest.main()
