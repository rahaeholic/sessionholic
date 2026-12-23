"""Windows runtime routing; every transport here is synthetic."""
import base64
import copy
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
import types
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import chat
import server
import terminal
import transfer
from transfer import Transfers
import test_goals_http as http_fixture

HOST = {'name': 'example-pc', 'label': '예제 PC', 'local': False, 'ssh': 'example-pc',
        'python': 'python.exe', 'platform': 'windows'}
SID = '019aaaaa-0000-7000-8000-000000000009'
REF = {'host': HOST['name'], 'agent': 'codex', 'home': '.codex', 'id': SID}
CLAUDE_REF = {'host': HOST['name'], 'agent': 'claude', 'home': '.claude',
              'id': '019aaaaa-0000-7000-8000-000000000010'}
ROW = {**REF, 'cwd': r'C:\Example\project', 'phase': 'idle', 'title': '예제 PC 작업'}
CLAUDE_ROW = {**CLAUDE_REF, 'cwd': r'C:\Example\project', 'phase': 'unknown', 'kind': 'interactive',
              'sessionId': CLAUDE_REF['id'], 'title': '예제 PC Claude 작업'}
READ = {'phase': 'idle', 'messages': [{'role': 'assistant', 'messageId': 'answer-one', 'text': '예제 PC 결과'}],
        'readOnly': True, 'runtimeKnown': True}
REASON = server.WINDOWS_READ_ONLY
LAUNCHER = {'label': 'PC 새 세션', 'choices': [
    {'label': 'Codex · 예제', 'command': ['C:\\Tools\\codex.exe', '--cd', 'C:\\Example\\project'], 'cwd': 'C:\\Example\\project'},
    {'label': "Claude · it's", 'command': ['C:\\Tools\\claude.exe']}]}


def decoded(argv):
    command = argv[-1]
    prefix = 'powershell.exe -NoProfile -EncodedCommand '
    assert command.startswith(prefix), command
    return base64.b64decode(command[len(prefix):]).decode('utf-16le')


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


class WindowsConfigurationTest(unittest.TestCase):
    def load(self, rows):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'hosts.json'
            path.write_text(json.dumps(rows))
            return server.load_hosts(path)

    def test_only_a_pc_takes_literal_new_session_choices(self):
        pc = {'name': 'example-pc', 'ssh': 'example-pc', 'platform': 'windows', 'launcher': LAUNCHER}
        self.assertEqual(self.load([pc])[0]['launcher'], {'label': 'PC 새 세션', 'choices': LAUNCHER['choices']})
        self.assertEqual(self.load([{**pc, 'launcher': {'choices': LAUNCHER['choices'][1:]}}])[0]['launcher']['label'], '새 세션')
        with self.assertRaisesRegex(ValueError, 'Windows 기기에만'):
            self.load([{'name': 'example-mac', 'ssh': 'example-mac', 'launcher': LAUNCHER}])
        choice = LAUNCHER['choices'][0]
        for bad in ({'choices': []}, {'choices': [choice] * 13}, {'choices': [choice], 'extra': 1},
                    {'choices': [{**choice, 'command': ['codex.exe']}]},
                    {'choices': [{**choice, 'command': ['\\\\server\\share\\codex.exe']}]},
                    {'choices': [{**choice, 'command': [choice['command'][0], 'say "hi"']}]},
                    {'choices': [{**choice, 'command': [choice['command'][0], 'line\nbreak']}]},
                    {'choices': [{**choice, 'cwd': 'relative'}]},
                    {'choices': [{**choice, 'label': ''}]},
                    {'choices': [{**choice, 'run': 'x'}]}):
            with self.assertRaisesRegex(ValueError, '새 세션 선택지 형식'):
                self.load([{**pc, 'launcher': bad}])

    def test_every_powershell_single_quote_is_doubled_and_altered_arguments_are_refused(self):
        import transfer
        # PowerShell also ends a single-quoted string at ‘ ’ ‚ ‛.
        self.assertEqual(transfer.ps_quote("Ryan’s ‘x’ ‚y‛ 'z' $a `b; c"), "'Ryan’’s ‘‘x’’ ‚‚y‛‛ ''z'' $a `b; c'")
        launcher = server.windows_launcher_setting({'label': 'Ryan’s PC', 'choices': [
            {'label': 'Codex ’; Start-Process calc; ’', 'command': ['C:\\Tools\\codex.exe', 'it’s']},
            {'label': 'two', 'command': ['C:\\Tools\\codex.exe']}]})
        script = decoded([transfer.windows_encoded_command(transfer.windows_launcher_script(launcher))])
        self.assertIn("Write-Host 'Ryan’’s PC'", script)
        self.assertIn("Label='Codex ’’; Start-Process calc; ’’'", script)
        self.assertIn("Args=@('it’’s')", script)
        choice = LAUNCHER['choices'][0]
        for argument in ('C:\\My Folder\\', 'say "hi"'):
            with self.assertRaisesRegex(ValueError, '새 세션 선택지 형식'):
                server.windows_launcher_setting({'choices': [{**choice, 'command': [choice['command'][0], argument]}]})
        server.windows_launcher_setting({'choices': [{**choice, 'command': [choice['command'][0], 'C:\\Folder\\']}]})
        # A label or folder is no program argument: any name a PC allows.
        server.windows_launcher_setting({'label': '"PC" 메뉴', 'choices': [
            {**choice, 'label': 'Codex "main"', 'cwd': 'C:\\Example Folder\\Projects\\'}]})
        long = [{**choice, 'command': [choice['command'][0]] + ['x' * 300] * 4} for _ in range(12)]
        with self.assertRaisesRegex(ValueError, '너무 많거나 깁니다'):
            server.windows_launcher_setting({'choices': long})
        # A PC folder named with a curly quote stays one literal path in the terminal command.
        spec = {'argv': ['C:\\Tools\\claude.exe', '--resume', SID], 'cwd': 'C:\\Projects\\b’; whoami; ’', 'env': {}}
        script = decoded(Transfers([HOST], Path(tempfile.mkdtemp())).windows_terminal(HOST, spec))
        self.assertIn("Set-Location -LiteralPath 'C:\\Projects\\b’’; whoami; ’’'; & ", script)
        for argv in (['C:\\Tools\\codex.exe', '--cd', 'C:\\My Folder\\'], ['C:\\Tools\\codex.exe', 'a"b']):
            with self.assertRaisesRegex(ValueError, '연결 정보'):
                Transfers([HOST], Path(tempfile.mkdtemp())).windows_terminal(HOST, {**spec, 'argv': argv})

    def test_existing_mac_shape_and_posix_command_remain_unchanged(self):
        mac = {'name': 'example-mac', 'label': '예제 Mac', 'local': False,
               'ssh': 'example-mac', 'python': '/usr/bin/python3'}
        self.assertEqual(self.load([mac]), [mac])
        command = server.collector_command(mac, ['snapshot'])
        self.assertTrue(command[-1].startswith('PATH='))
        self.assertIn('/usr/bin/python3 -I - snapshot', command[-1])
        self.assertNotIn('EncodedCommand', command[-1])

    def test_windows_python_bare_or_absolute_executable_is_accepted(self):
        for executable in ('python.exe', r'C:\Python312\python.exe', r'C:\Program Files\Python\python.exe'):
            with self.subTest(executable=executable):
                self.assertEqual(self.load([{**HOST, 'python': executable}])[0]['python'], executable)
        self.assertEqual(self.load([HOST])[0]['platform'], 'windows')

    def test_windows_python_arguments_relative_paths_and_metacharacters_are_rejected(self):
        invalid = ['python.exe -c x', 'py -3', '/usr/bin/python3', r'bin\python.exe',
                   r'C:python.exe', r'\\server\share\python.exe', r'C:\..\python.exe',
                   r'C:\Python\python.exe & echo x', "C:\\O'Brien\\python.exe", 'python.exe\n']
        for executable in invalid:
            with self.subTest(executable=executable):
                with self.assertRaises(ValueError):
                    self.load([{**HOST, 'python': executable}])

    def test_unknown_platform_and_local_windows_are_rejected(self):
        for changes in ({'platform': 'unknown'}, {'local': True}, {'platform': 3}):
            with self.subTest(changes=changes):
                with self.assertRaises(ValueError):
                    self.load([{**HOST, **changes}])

    def test_windows_command_is_encoded_powershell_and_separate_literal_arguments(self):
        command = server.collector_command({**HOST, 'python': r'C:\Program Files\Python\python.exe'},
                                           ['read', 'codex', SID, '.codex'])
        self.assertIn('--', command)
        self.assertEqual(command[-2], HOST['ssh'])
        remote = command[-1]
        self.assertIn('-NoProfile', remote)
        self.assertIn('-NonInteractive', remote)
        encoded = re.search(r'-EncodedCommand\s+([A-Za-z0-9+/=]+)', remote)
        self.assertIsNotNone(encoded)
        script = base64.b64decode(encoded.group(1)).decode('utf-16-le')
        self.assertIn("'C:\\Program Files\\Python\\python.exe'", script)
        for argument in ('read', 'codex', SID, '.codex'):
            self.assertIn("'" + argument + "'", script)
        self.assertNotIn('PATH=', script)
        self.assertNotIn('exec ', script)

    def test_remote_windows_stdin_is_standalone_collector_without_posix_prelude(self):
        with patch.object(server, 'remote_program', side_effect=AssertionError('POSIX prelude used')), \
                patch.object(server.subprocess, 'run', return_value=SimpleNamespace(returncode=0, stdout=b'{"codex":[],"claude":[]}')) as run:
            result = server.run_collector(HOST, ['snapshot'], 30)
        self.assertEqual(result, {'codex': [], 'claude': []})
        stdin = run.call_args.kwargs['input']
        self.assertEqual(stdin, (Path(server.__file__).parent / 'windows_collector.py').read_bytes())
        self.assertNotIn(b"m.INJECTED=", stdin)
        self.assertNotIn(b"sys.modules['settings']", stdin)
        self.assertEqual(run.call_args.kwargs['timeout'], 30)

    def test_windows_watch_is_rejected_before_process_spawn(self):
        with patch.object(server.subprocess, 'Popen', side_effect=AssertionError('watch spawned')):
            with self.assertRaises((ValueError, RuntimeError)):
                server.start_watch(HOST, 'a' * 16)

    def test_windows_host_does_not_start_posix_resident_watcher(self):
        board = server.Board([HOST], 60, runner=lambda *_: {}, streamer=lambda *_: None)
        board.state[HOST['name']].update(ok=True, paused=False)
        entered = threading.Event()
        original = board.live_wanted
        def wanted(now):
            entered.set()
            return original(now)
        with patch.object(board, 'live_wanted', side_effect=wanted), \
                patch.object(server, 'HostStream', side_effect=AssertionError('POSIX watcher constructed')) as stream:
            try:
                board.viewer_joined()
                self.assertTrue(entered.wait(1))
            finally:
                board.close_live()
            stream.assert_not_called()


class WindowsRoutingTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.board = server.Board([HOST], 60, runner=lambda *_: self.fail('unexpected native collection'), live=False)
        self.board.state[HOST['name']].update(ok=True, data={'codex': [copy.deepcopy(ROW)], 'claude': [copy.deepcopy(CLAUDE_ROW)]})
        # The read made at the moment of closing a Codex run: the same rows, just now.
        self.board.poll = lambda host: self.board.state[host['name']].update(fetchedAt=int(time.time()))
        self.terms = SimpleNamespace(list=lambda: [], reserve=Mock(side_effect=AssertionError('terminal reserved')))
        self.flow = server.Workflow(self.board, self.terms, self.root)
        self.flow.profiles = Mock(return_value=[])

    def tearDown(self):
        self.temporary.cleanup()

    def test_existing_codex_accounts_allow_attach_but_new_session_is_unavailable(self):
        with patch.object(self.flow.transfers, 'rpc', side_effect=AssertionError('remote helper invoked')):
            result = self.flow.capabilities()['hosts'][0]
        self.assertEqual(result['platform'], 'windows', "the terminal's keys follow the host")
        self.assertFalse(result['newSession']['available'])
        codex = next(agent for agent in result['agents'] if agent['id'] == 'codex')
        self.assertTrue(all(account['available'] for account in codex['accounts']))

    def test_app_server_stays_unsupported_and_new_session_needs_the_hosts_choices(self):
        with patch.object(self.flow.transfers, 'rpc', side_effect=AssertionError('write RPC')):
            with self.assertRaisesRegex(ValueError, REASON):
                self.flow.start_app_server({'host': HOST['name'], 'home': '.codex'})
            with self.assertRaisesRegex(ValueError, '새 세션 선택지가 기기 설정에 없습니다'):
                self.flow.new_session({'host': HOST['name'], 'requestId': 'fixture-launch-0001'})
        self.terms.reserve.assert_not_called()

    def test_new_session_opens_the_hosts_menu_in_a_board_terminal(self):
        host = self.board.hosts[0]
        host['launcher'] = server.windows_launcher_setting(LAUNCHER)
        created = []
        reserve = Mock()
        reserve.return_value.__enter__ = Mock(return_value=None)
        reserve.return_value.__exit__ = Mock(return_value=False)
        self.terms.reserve = reserve
        self.terms.create = lambda key, argv, cwd, env, meta: created.append((key, argv, meta)) or {'id': 'fixture-term'}
        with patch.object(self.flow.transfers, 'rpc', side_effect=AssertionError('no helper for a PC menu')), \
                patch.object(self.flow.transfers, 'launcher', side_effect=AssertionError('no Mac launcher read')):
            status = self.flow.new_session_status(host)
            result = self.flow.new_session({'host': HOST['name'], 'requestId': 'fixture-launch-0002'})
            again = self.flow.new_session({'host': HOST['name'], 'requestId': 'fixture-launch-0002'})
        self.assertEqual(status, {'available': True, 'label': 'PC 새 세션', 'reason': None})
        self.assertEqual((result, again), ({'terminal': {'id': 'fixture-term'}, 'mode': 'new-session'},) * 2)
        self.assertEqual(len(created), 1, 'a repeated request opens no second terminal')
        key, argv, meta = created[0]
        self.assertEqual((meta['title'], meta['host'], meta['mode']), ('PC 새 세션', HOST['name'], 'new-session'))
        self.assertEqual(argv[-2:-1], [HOST['ssh']])
        self.assertIn('-tt', argv)
        script = decoded(argv)
        self.assertIn("Write-Host 'PC 새 세션'", script)
        self.assertIn("@{Label='Codex · 예제'; Exe='C:\\Tools\\codex.exe'; Args=@('--cd', 'C:\\Example\\project'); "
                      "Cwd='C:\\Example\\project'}", script)
        self.assertIn("@{Label='Claude · it''s'; Exe='C:\\Tools\\claude.exe'; Args=@(); Cwd=''}", script)
        self.assertIn("Read-Host '선택'", script)
        self.assertNotIn(HOST['label'], script)
        # Restore the actual menu metadata and exercise input with fake tmux I/O.
        state = self.root / 'menu-terminals'
        state.mkdir()
        menu_id = 'f' * 32
        socket = 'fixture-windows-menu'
        saved = state / 'sessions.json'
        saved.write_text(json.dumps([{'id': menu_id, 'name': 'sb-' + menu_id, 'key': key,
                                      'socket': socket, 'metadata': meta}]), encoding='utf-8')
        self.board.state[HOST['name']]['data']['codex'] = [{**ROW, 'startedAt': meta['createdAt'] + 1}]
        self.board.state[HOST['name']]['data']['claude'] = []
        manager = terminal.TerminalManager(state_dir=state, socket_name=socket)
        self.addCleanup(manager.close)
        self.flow.terminals = manager
        with patch.object(manager, '_live_names', return_value={'sb-' + menu_id}), \
                patch.object(manager, '_run', return_value=SimpleNamespace(returncode=0)), \
                patch.object(manager, '_attach'), patch.object(terminal.time, 'sleep'):
            self.assertNotIn('nativeSource', self.flow.linked_terminals()[0])
            manager.send_keys(menu_id, ['Up'])
            row = self.flow.linked_terminals()[0]
            self.assertTrue(row['typed'])
            self.assertNotIn('nativeSource', row)
            manager.paste(menu_id, '1', submit=True)
            self.assertNotIn('nativeSource', self.flow.linked_terminals()[0])
            self.assertNotIn('nativeSource', json.loads(saved.read_text())[0]['metadata'])

        host['launcher'] = server.windows_launcher_setting({'choices': LAUNCHER['choices'][:1]})
        manager.close()
        records = json.loads(saved.read_text())
        legacy_id = 'd' * 32
        legacy_metadata = {key: value for key, value in meta.items() if key != 'windowsSingleChoice'}
        records.append({'id': legacy_id, 'name': 'sb-' + legacy_id, 'key': 'legacy-menu',
                        'socket': socket, 'metadata': legacy_metadata})
        saved.write_text(json.dumps(records), encoding='utf-8')
        restored = terminal.TerminalManager(state_dir=state, socket_name=socket)
        self.addCleanup(restored.close)
        self.flow.terminals = restored
        with patch.object(restored, '_live_names', return_value={'sb-' + menu_id, 'sb-' + legacy_id}):
            rows = self.flow.linked_terminals()
            self.assertEqual({row['id'] for row in rows}, {menu_id, legacy_id})
            for row in rows:
                self.assertNotIn('nativeSource', row)
        for record in json.loads(saved.read_text()):
            self.assertNotIn('nativeSource', record['metadata'])
        self.flow.terminals = self.terms
        self.flow.new_session({'host': HOST['name'], 'requestId': 'fixture-launch-one'})
        _, one_argv, one_meta = created[-1]
        one = decoded(one_argv)
        self.assertNotIn('Read-Host', one)
        self.assertIn("& $c.Exe @($c.Args)", one)
        row = {**one_meta, 'id': 'e' * 32, 'alive': True, 'typed': False}
        self.board.state[HOST['name']]['data']['codex'] = [{**ROW, 'startedAt': one_meta['createdAt'] + 1}]
        self.terms.list = lambda: [row]
        self.terms.link_native = Mock(return_value=True)
        self.flow.linked_terminals()
        self.terms.link_native.assert_called_once_with('e' * 32, {**REF, 'cwd': ROW['cwd']}, confidence='estimated')
        self.board.state[HOST['name']]['ok'] = False
        self.assertFalse(self.flow.new_session_status(host, online=False)['available'])
        with self.assertRaisesRegex(RuntimeError, '연결할 수 없어'):
            self.flow.new_session({'host': HOST['name'], 'requestId': 'fixture-launch-0003'})

    def test_a_session_already_open_in_another_board_terminal_reconnects_to_it(self):
        native = {'host': HOST['name'], 'agent': 'codex', 'id': SID, 'home': '.codex', 'cwd': ROW['cwd']}
        live = {'id': 'f' * 32, 'key': 'another-route', 'alive': True, 'closed': False, 'mode': 'handoff', 'nativeSource': native}
        self.terms.list = lambda: [live]
        target = {'host': HOST['name'], 'agent': 'codex', 'account': 'codex:.codex'}
        with patch.object(self.flow.transfers, 'rpc', side_effect=AssertionError('no PC plan for a terminal already open')), \
                patch.object(server.shutil, 'which', return_value='/fixture/tmux'):
            plan = self.flow.plan({'source': REF, 'target': target})
            self.assertEqual((plan['mode'], plan['reconnectId']), ('reconnect', 'f' * 32))
            result = self.flow.launch(plan['id'], 'request-reconnect-0001')
        self.assertEqual((result['terminal']['id'], result['reused']), ('f' * 32, True))
        self.terms.reserve.assert_not_called()
        # Linked only by its start time (the screen's choice), or ended: a plan of its own as before.
        for row in ({**live, 'linkConfidence': 'estimated'}, {**live, 'alive': False}):
            self.terms.list = lambda row=row: [row]
            with patch.object(self.flow.transfers, 'rpc', return_value={'argv': ['fixture'], 'cwd': ROW['cwd']}), \
                    patch.object(server.shutil, 'which', return_value='/fixture/tmux'):
                self.assertEqual(self.flow.plan({'source': REF, 'target': target})['mode'], 'attach')

    def test_unused_codex_connections_close_only_when_their_session_is_idle_done_or_gone(self):
        # This is the detached Mac cleanup contract. A PC's direct SSH TUI is
        # retained until its native run lifetime can be proved independently.
        self.board.hosts = [{**host, 'platform': 'macos'} for host in self.board.hosts]
        native = {'host': HOST['name'], 'agent': 'codex', 'id': SID, 'home': '.codex', 'cwd': ROW['cwd']}
        released = []
        self.terms.idle_codex_attaches = lambda: [{'id': 'a' * 32, 'host': HOST['name'], 'nativeSource': native}]
        self.terms.release_codex_attach = lambda tid: released.append(tid) or {'id': tid, 'host': HOST['name']}
        self.board.state[HOST['name']]['fetchedAt'] = int(time.time())
        with patch.object(self.flow, 'end_hold') as end:
            for phase, closes in (('working', False), ('needs_input', False), ('unknown', False), (None, False),
                                  ('idle', True), ('done', True)):
                self.board.state[HOST['name']]['data']['codex'][0]['phase'] = phase
                self.assertEqual(self.flow.close_idle_codex_attaches(), ['a' * 32] if closes else [], phase)
            self.assertEqual(end.call_count, 2)
            # A bounded list's omission is not proof that a native session ended.
            self.board.state[HOST['name']]['data']['codex'] = []
            self.assertEqual(self.flow.close_idle_codex_attaches(), [])
            # A list the board stopped reading (nobody watching) is not current, though it read ok.
            for fetched in (int(time.time()) - self.flow.CODEX_RELEASE_LIST_AGE - 60, None):
                self.board.state[HOST['name']]['fetchedAt'] = fetched
                self.assertEqual(self.flow.close_idle_codex_attaches(), [], fetched)
            self.board.state[HOST['name']]['fetchedAt'] = int(time.time())
            self.board.state[HOST['name']]['ok'] = False
            self.assertEqual(self.flow.close_idle_codex_attaches(), [])
        self.assertEqual(len(released), 2)

    def test_unused_runs_close_only_resting_at_an_empty_prompt_on_two_sweeps_and_not_at_work(self):
        self.board.hosts = [{**host, 'platform': 'macos'} for host in self.board.hosts]
        native = {'host': HOST['name'], 'agent': 'codex', 'id': SID, 'home': '.codex', 'cwd': ROW['cwd']}
        rest = '\x1b[0m› \x1b[2mImplement {feature}\x1b[0m\n'
        screens = {'a' * 32: rest, 'b' * 32: rest}
        rows = [{'id': 'a' * 32, 'host': HOST['name'], 'mode': 'new-session', 'nativeSource': native},
                {'id': 'b' * 32, 'host': HOST['name'], 'mode': 'new-session', 'program': 'ssh'}]
        released, looks = [], []
        self.terms.idle_runs = lambda: [row for row in rows if row['id'] not in released]
        self.terms.release_run = lambda tid: released.append(tid) or {'id': tid, 'host': HOST['name']}

        def capture(tid, styled=False, touch=True):
            looks.append((styled, touch))
            return screens[tid]
        self.terms.capture = capture
        self.board.state[HOST['name']]['fetchedAt'] = int(time.time())
        clock = [1000.0]
        with patch.object(self.flow, 'end_hold') as end, patch.object(server.time, 'monotonic', lambda: clock[0]):
            # A session at work or waiting keeps its run; the SSH one (no session) waits a sweep.
            for phase in ('working', 'needs_input', 'unknown'):
                self.board.state[HOST['name']]['data']['codex'][0]['phase'] = phase
                self.assertEqual(self.flow.close_idle_runs(), [], phase)
            self.board.state[HOST['name']]['data']['codex'][0]['phase'] = 'idle'
            self.assertEqual(self.flow.close_idle_runs(), [], 'the first resting look only notes it')
            # Something typed meanwhile starts the count again.
            screens['b' * 32] = '\x1b[0m› 빌드 고쳐줘\x1b[0m\n'
            clock[0] += self.flow.RUN_REST_SECONDS
            self.assertEqual(self.flow.close_idle_runs(), ['a' * 32])
            screens['b' * 32] = rest
            clock[0] += self.flow.RUN_REST_SECONDS - 1
            self.assertEqual(self.flow.close_idle_runs(), [])
            clock[0] += self.flow.RUN_REST_SECONDS
            self.assertEqual(self.flow.close_idle_runs(), ['b' * 32])
            self.assertEqual(end.call_count, 2)
        self.assertTrue(looks and all(look == (True, False) for look in looks), 'the sweep reads colours, never as a use')
        # Its host's list not current (or not ok): the run of a named session is left alone.
        released.clear()
        self.flow.runs_at_rest.clear()
        clock[0] += 1
        for fetched, ok in ((int(time.time()) - self.flow.CODEX_RELEASE_LIST_AGE - 60, True), (int(time.time()), False)):
            self.board.state[HOST['name']].update(fetchedAt=fetched, ok=ok)
            with patch.object(server.time, 'monotonic', lambda: clock[0]):
                self.flow.close_idle_runs()
            self.assertNotIn('a' * 32, self.flow.runs_at_rest)

    def codex_sweep(self, collected=None, screen=None, host=None, running=False):
        """A board nobody watches: its list is an hour old and only a sweep may have it read.
        Returns (what two sweeps closed, how often the host was collected)."""
        host = {**HOST, 'platform': 'macos', 'local': True, **(host or {})}
        self.board.hosts = [host]
        native = {'host': HOST['name'], 'agent': 'codex', 'id': SID, 'home': '.codex', 'cwd': ROW['cwd']}
        rest = '\x1b[0m› \x1b[2mImplement {feature}\x1b[0m\n'
        released, reads, clock = [], [], [1000.0]
        self.terms.idle_runs = lambda: [] if released else [
            {'id': 'a' * 32, 'host': HOST['name'], 'mode': 'new-session', 'program': 'codex', 'nativeSource': native}]
        self.terms.release_run = lambda tid: released.append(tid) or {'id': tid, 'host': HOST['name']}
        self.terms.capture = lambda tid, styled=False, touch=True: rest if screen is None else screen
        state = self.board.state[HOST['name']]
        state.update(ok=True, fetchedAt=int(time.time()) - 3600, refreshing=running)

        def refresh(name=None, force=False):
            self.assertFalse(force, 'an ordinary collection, never a full one')
            self.assertFalse(self.board.lock._is_owned(), 'a list read at the same time is never held up')
            reads.append(name)
            state.update({'ok': True, 'fetchedAt': int(time.time()), 'refreshing': False, **(collected or {})})
            return True
        closed = []
        with patch.object(self.flow, 'end_hold'), patch.object(self.board, 'request_refresh', refresh), \
                patch.object(self.flow, 'CODEX_LIST_WAIT', 0.2), \
                patch.object(server.time, 'monotonic', lambda: clock.__setitem__(0, clock[0] + .01) or clock[0]):
            for _sweep in range(2):
                closed.append(self.flow.close_idle_runs())
                clock[0] += self.flow.RUN_REST_SECONDS
                if len(closed) == 1 and state['ok'] and not state['refreshing']:
                    state['fetchedAt'] = int(time.time()) - 3600  # nobody watched meanwhile either
        return closed, len(reads)

    def test_a_codex_run_nobody_watches_closes_on_a_list_the_sweep_has_read_once(self):
        self.assertEqual(self.codex_sweep(), ([[], ['a' * 32]], 2))

    def test_the_sweep_leaves_a_codex_run_whose_work_began_since_the_list_was_read(self):
        row = self.board.state[HOST['name']]['data']['codex'][0]
        again = self.board.poll
        self.board.poll = lambda host: (again(host), row.update(phase='working'))
        self.assertEqual(self.codex_sweep()[0], [[], []])

    def test_the_sweep_reads_an_old_list_only_for_a_codex_run_its_screen_would_let_go(self):
        dim = '\x1b[0m› \x1b[2mImplement {feature}\x1b[0m\n'
        for name, screen in (('draft', '\x1b[0m› 아직 안 보낸 글\x1b[0m\n'), ('turn', '• Working (12s • esc to interrupt)\n' + dim),
                             ('menu', '실행할까요?\n› 1. Yes\n  2. No\n'), ('unknown', '알 수 없는 화면\n'),
                             ('background', '  1 background terminal running · /ps to view\n' + dim)):
            with self.subTest(name):
                self.assertEqual(self.codex_sweep(screen=screen), ([[], []], 0))
        with self.subTest('pinned'), patch.object(self.flow, 'pinned_sources', return_value=[REF]):
            self.assertEqual(self.codex_sweep(), ([[], []], 0))
        with self.subTest('another machine'):
            self.assertEqual(self.codex_sweep(host={'local': False}), ([[], []], 0))
        self.terms.idle_runs = lambda: []
        with patch.object(self.board, 'request_refresh') as refresh:
            self.assertEqual(self.flow.close_idle_runs(), [])
        refresh.assert_not_called()

    def test_a_failed_late_or_busy_list_leaves_the_codex_run_to_the_next_sweep(self):
        old = int(time.time()) - 3600
        for name, collected in (('failed', {'ok': False, 'fetchedAt': old}), ('late', {'fetchedAt': old, 'refreshing': True}),
                                ('refused', {'fetchedAt': old})):
            with self.subTest(name):
                closed, _reads = self.codex_sweep(collected)
                self.assertEqual(closed, [[], []])
                self.assertEqual(self.flow.runs_at_rest, {})
        for phase in ('working', 'needs_input', 'unknown', None):
            with self.subTest(phase=phase):
                self.board.state[HOST['name']]['data']['codex'][0]['phase'] = phase
                self.assertEqual(self.codex_sweep()[0], [[], []])

    def test_the_sweep_shares_a_real_collection_and_never_holds_up_a_reader(self):
        native = {'host': HOST['name'], 'agent': 'codex', 'id': SID, 'home': '.codex', 'cwd': ROW['cwd']}
        entered, let_go, runs = threading.Event(), threading.Event(), []
        host = {**HOST, 'platform': 'macos', 'local': True}

        def runner(_host, args, _timeout):
            runs.append(args)
            entered.set()
            let_go.wait(5)
            return {'claude': [], 'codex': [dict(ROW)], 'tmux': []}
        board = server.Board([host], 120, runner=runner)
        self.flow.board = board
        answers = []
        sweep = threading.Thread(target=lambda: answers.append(self.flow.codex_list_current(HOST['name'], {})))
        sweep.start()
        self.assertTrue(entered.wait(5))
        began = time.monotonic()
        self.assertTrue(board.snapshot()['hosts'][0]['refreshing'])
        board.request_refresh(HOST['name'])
        self.assertLess(time.monotonic() - began, 1)
        let_go.set()
        sweep.join(5)
        self.assertEqual((answers, runs), ([True], [['snapshot']]))
        self.assertEqual(board.source(native)['id'], SID)

    def test_board_sweep_keeps_a_pinned_claude_run_and_waits_six_hours_for_another(self):
        self.board.hosts = [{**host, 'platform': 'macos'} for host in self.board.hosts]
        other = '019aaaaa-0000-7000-8000-000000000011'
        def claude(sid):
            return {'host': HOST['name'], 'agent': 'claude', 'id': sid, 'home': None, 'cwd': CLAUDE_ROW['cwd'],
                    'kind': 'interactive', 'sessionId': sid}
        pinned, unpinned = claude(CLAUDE_REF['id']), claude(other)
        self.board.state[HOST['name']]['data']['claude'] = [
            {**CLAUDE_ROW, 'phase': 'idle'}, {**CLAUDE_ROW, 'id': other, 'sessionId': other, 'phase': 'idle'}]
        codex = {'host': HOST['name'], 'agent': 'codex', 'id': SID, 'home': '.codex', 'cwd': ROW['cwd']}
        rest = '\x1b[0m› \x1b[2mImplement {feature}\x1b[0m\n'
        hours = 3600
        rows = [{'id': 'a' * 32, 'host': HOST['name'], 'mode': 'new-session', 'program': 'claude',
                 'nativeSource': pinned, 'idleSeconds': 48 * hours},
                {'id': 'b' * 32, 'host': HOST['name'], 'mode': 'resume', 'agent': 'claude',
                 'nativeSource': unpinned, 'idleSeconds': 4 * hours},
                {'id': 'c' * 32, 'host': HOST['name'], 'mode': 'new-session', 'nativeSource': codex,
                 'idleSeconds': 4 * hours}]
        released = []
        self.terms.idle_runs = lambda: [row for row in rows if row['id'] not in {tid for tid, _ in released}]
        self.terms.release_run = lambda tid, min_idle=None: released.append((tid, min_idle)) or {'id': tid, 'host': HOST['name']}
        self.terms.capture = lambda tid, styled=False, touch=True: rest
        self.board.state[HOST['name']]['fetchedAt'] = int(time.time())
        # Pinned on the board (a pin keeps the host, agent, worker id and conversation, no cwd).
        self.flow.session_pinned.mark({key: pinned[key] for key in ('host', 'agent', 'id', 'home', 'sessionId')},
                                      int(time.time()))
        clock = [1000.0]
        def sweep():
            self.flow.close_idle_runs()
            clock[0] += self.flow.RUN_REST_SECONDS
            return self.flow.close_idle_runs()
        self.flow.transfers.rpc = lambda *args, **kwargs: {
            'phase': 'idle', 'claudeStatus': 'idle', 'messages': [{'ts': int(time.time()) - 48 * hours}]}
        with patch.object(self.flow, 'end_hold'), patch.object(server.time, 'monotonic', lambda: clock[0]):
            # Three hours unused closes the Codex run as before; neither Claude run yet.
            self.assertEqual(sweep(), ['c' * 32])
            self.assertEqual(released, [('c' * 32, None)])
            rows[1]['idleSeconds'] = terminal.CLAUDE_RUN_IDLE - 1
            self.assertEqual(sweep(), [])
            # Six hours unused closes the unpinned Claude run (checked again then); the pinned one never.
            rows[1]['idleSeconds'] = terminal.CLAUDE_RUN_IDLE
            self.assertEqual(sweep(), ['b' * 32])
            self.assertEqual(released[-1], ('b' * 32, terminal.CLAUDE_RUN_IDLE))
            rows[0]['idleSeconds'] = 30 * 24 * hours
            self.assertEqual(sweep(), [])
            # A pin store it cannot read closes no run that names a session.
            released.clear()
            rows[1]['nativeSource'] = unpinned
            with patch.object(self.flow.session_pinned, 'sources', side_effect=server.GoalError('x', 'session_pinned')):
                self.assertEqual(sweep(), [])
        self.assertTrue(terminal.CLAUDE_RUN_IDLE == 6 * hours > terminal.RUN_IDLE)

    def test_an_unused_claude_run_closes_only_when_its_host_says_it_is_over(self):
        self.board.hosts = [{**host, 'platform': 'macos'} for host in self.board.hosts]
        sid, hour = CLAUDE_REF['id'], 3600
        native = {'host': HOST['name'], 'agent': 'claude', 'id': sid, 'home': None, 'cwd': CLAUDE_ROW['cwd'],
                  'kind': 'interactive', 'sessionId': sid}
        self.board.state[HOST['name']]['data']['claude'] = [{**CLAUDE_ROW, 'phase': 'idle'}]
        self.board.state[HOST['name']]['fetchedAt'] = int(time.time())
        rest = '⏺ 2 shells 이야기\n❯\xa0\x1b[2m다음 일\x1b[0m\n────\n'
        row = {'id': 'a' * 32, 'host': HOST['name'], 'mode': 'new-session', 'program': 'claude',
               'nativeSource': native, 'idleSeconds': 7 * hour}
        clock, released = [1000.0], []
        self.terms.idle_runs = lambda: [row]
        self.terms.release_run = lambda tid, min_idle=None: released.append(min_idle) or {'id': tid, 'host': HOST['name']}
        over = {'phase': 'idle', 'claudeStatus': 'idle', 'messages': [{'ts': int(time.time()) - 7 * hour}]}
        self_trust = ' Trust this folder?\n /srv/project\n ❯ No, exit\n   Yes, I trust this folder\n enter to confirm · esc to cancel\n'
        clean = rest + '  ⏵⏵ bypass permissions on (shift+tab to cycle)\n'

        def closes(seen=over, screen=clean):
            self.flow.runs_at_rest.clear()
            self.terms.capture = lambda tid, styled=False, touch=True: screen
            self.flow.transfers.rpc = Mock(side_effect=seen) if isinstance(seen, Exception) else Mock(return_value=seen)
            first = self.flow.close_idle_runs()
            clock[0] += self.flow.RUN_REST_SECONDS
            return first, self.flow.close_idle_runs()
        with patch.object(self.flow, 'end_hold'), patch.object(server.time, 'monotonic', lambda: clock[0]):
            for name, seen in {
                    'background command': {**over, 'claudeStatus': 'shell'}, 'busy': {**over, 'claudeStatus': 'busy', 'phase': 'working'},
                    'question': {**over, 'claudeStatus': 'waiting', 'phase': 'needs_input'},
                    'ended': {**over, 'phase': 'closed', 'claudeStatus': None},
                    'older host': {k: v for k, v in over.items() if k != 'claudeStatus'},
                    'queued': {**over, 'queuedPrompts': [{'text': 'x', 'ts': int(time.time()) - 6.5 * hour}]},
                    'queued, no time': {**over, 'queuedPrompts': [{'text': 'x'}]},
                    'talked lately': {**over, 'messages': [{'ts': int(time.time()) - 5 * hour}]},
                    'no time': {**over, 'messages': [{'text': 'x'}]}, 'no message': {**over, 'messages': []},
                    'nothing': None, 'error': {**over, 'error': 'x'}, 'offline': RuntimeError('x')}.items():
                with self.subTest(name):
                    self.assertEqual(closes(seen), ([], []))
            for footer in ('  ⏵⏵ bypass permissions on · 1 shell · ↓ to manage\n', '  ⏺ main\n  ◯ general-purpose  검색 중  1m 50s\n',
                           '  2 background tasks\n'):
                with self.subTest(footer):
                    self.assertEqual(closes(screen=rest + footer), ([], []))
            for screen in ('❯ 보내지 않은 글\n────\n', 'Do you want to proceed?\n❯ 1. Yes\n  2. No\n', ''):
                with self.subTest(screen):
                    self.assertEqual(closes(screen=screen), ([], []))
            row['nativeSource'] = None
            self.assertEqual(closes(), ([], []), 'a Claude run whose session is not known')
            row['nativeSource'] = native
            self.assertEqual(released, [])
            self.assertEqual(closes({**over, 'queuedPrompts': [{'text': '지난 글', 'ts': int(time.time()) - 8 * hour}]}),
                             ([], ['a' * 32]))
            self.assertEqual(released, [terminal.CLAUDE_RUN_IDLE])
            # Nobody watching the board: its list is old, but the session itself was asked.
            self.board.state[HOST['name']]['fetchedAt'] = int(time.time()) - 9 * hour
            self.assertEqual(closes(), ([], ['a' * 32]))
            self.assertEqual(closes({**over, 'claudeStatus': 'busy', 'phase': 'working'}), ([], []))
            # A window opened and never used has no message: its window and process count instead.
            new = {'phase': 'idle', 'claudeStatus': 'idle', 'messages': [], 'conversationUnavailable': True,
                   'neverPrompted': True, 'startedAt': time.time() - 7 * hour}
            hint = '────\n❯\xa0\x1b[2mTry "fix typecheck errors"\x1b[0m\n────\n  ⏵⏵ bypass permissions on (shift+tab to cycle)\n'
            row['createdAt'] = int(time.time()) - 7 * hour
            self.assertEqual(closes(new, hint), ([], ['a' * 32]))
            for name, seen in {'transcript not found': {k: v for k, v in new.items() if k != 'neverPrompted'},
                               'process is newer': {**new, 'startedAt': time.time() - 5 * hour},
                               'no process time': {**new, 'startedAt': None}, 'queued': {**new, 'queuedPrompts': [{'text': 'x', 'ts': 1}]},
                               'background command': {**new, 'claudeStatus': 'shell'}, 'question': {**new, 'phase': 'needs_input'},
                               'has a message': {**new, 'messages': [{'ts': 1}]}, 'error': {**new, 'error': 'x'}}.items():
                with self.subTest(name):
                    self.assertEqual(closes(seen, hint), ([], []))
            for name, screen in {'draft': hint.replace('\x1b[2mTry "fix typecheck errors"\x1b[0m', '쓰다 만 글'),
                                 'draft from its second line': '────\n❯\xa0\n  쓰다 만 글\n────\n  ⏵⏵ bypass permissions on\n',
                                 'stashed draft': '  › Stashed (auto-restores after submit)\n' + hint,
                                 'trust question': self_trust, 'agents': hint + '  1 shell\n'}.items():
                with self.subTest(name):
                    self.assertEqual(closes(new, screen), ([], []))
            for opened in (int(time.time()) - 5 * hour, None):
                row['createdAt'] = opened
                self.assertEqual(closes(new, hint), ([], []), opened)
            row['createdAt'], row['idleSeconds'] = int(time.time()) - 7 * hour, 5 * hour
            self.assertEqual(closes(new, hint), ([], []), 'its screen was used lately')
            row['idleSeconds'], row['key'] = 25 * hour, 'gideon:' + 'c' * 64
            self.assertEqual(closes(new, hint), ([], []), 'a review window that never began')
            del row['key'], row['createdAt']
            row['idleSeconds'] = 7 * hour
            with patch.object(self.flow, 'pinned_sources', return_value=[native]):
                row['createdAt'] = int(time.time()) - 7 * hour
                self.assertEqual(closes(new, hint), ([], []), 'pinned')
            # A Gideon window: six hours once its result is recorded, else a day (unknown counts as no).
            row['key'] = 'gideon:' + 'b' * 64
            day = {**over, 'messages': [{'ts': int(time.time()) - 25 * hour}]}
            bridge = types.ModuleType('sessionholic_bridge')
            with patch.dict(sys.modules, {'sessionholic_bridge': bridge}):
                for name, answer in {'recorded': Mock(return_value=True), 'not recorded': Mock(return_value=False),
                                     'not understood': Mock(return_value='yes'), 'failed': Mock(side_effect=OSError('x'))}.items():
                    with self.subTest(name):
                        bridge.gideon_result_recorded = answer
                        row['idleSeconds'] = 7 * hour
                        self.assertEqual(closes()[1], ['a' * 32] if name == 'recorded' else [])
                        answer.assert_called_with(row['key'])
                        row['idleSeconds'] = 25 * hour
                        self.assertEqual(closes()[1], ['a' * 32] if name == 'recorded' else [], 'its last message is recent')
                        self.assertEqual(closes(day)[1], ['a' * 32])
                del bridge.gideon_result_recorded  # An older overlay.
                row['idleSeconds'] = 7 * hour
                self.assertEqual(closes(), ([], []))
            self.assertEqual(released[-1], 24 * hour)

    def test_an_auto_closed_conversation_is_noted_unless_it_was_a_one_line_trial(self):
        store = self.flow.session_auto_closed = Mock()
        native = {'host': HOST['name'], 'agent': 'claude', 'id': CLAUDE_REF['id'], 'sessionId': CLAUDE_REF['id']}
        said = lambda *texts: {'messages': [{'role': 'user', 'text': text} for text in texts] + [{'role': 'assistant', 'text': '네'}]}
        for seen in (said('시험입니다. 한 줄로 답해.'), said(), {}):
            self.flow.note_auto_closed(native, seen)
        store.mark.assert_not_called()
        for count, seen in enumerate((said('할 일\n1. 하나'), said('가' * 301), said('하나', '둘')), 1):
            self.flow.note_auto_closed(native, seen)
            self.assertEqual(store.mark.call_count, count)
        store.mark.side_effect = OSError('x')
        self.flow.note_auto_closed(native, said('하나', '둘'))

    def test_a_run_the_sweep_ended_is_kept_as_a_run_ended_not_a_closed_view(self):
        native = {'host': HOST['name'], 'agent': 'claude', 'id': CLAUDE_REF['id'], 'home': None,
                  'cwd': CLAUDE_ROW['cwd'], 'kind': 'interactive', 'sessionId': CLAUDE_REF['id']}
        run = {'id': 'd' * 32, 'mode': 'new-session', 'closed': True, 'closedReason': 'released',
               'nativeSource': native, 'linkConfidence': 'exact'}
        self.assertEqual(server.Workflow._recovery_entry(run)[2], 'run_released')
        view = {**run, 'id': 'e' * 32, 'mode': 'attach'}
        self.assertEqual(server.Workflow._recovery_entry(view)[2], 'released')
        self.flow.remember_recovery(run)
        origin = self.flow.recoveries.get(native)['provenance']
        self.assertEqual((origin['closedReason'], origin['closure']), ('run_released', 'run_ended'))
        # Kept for 세션 다시 열기, never taken as the user's own termination.
        from launch import SavedSessionMissing
        missing = transfer.WorkerError('gone', SavedSessionMissing.transfer_stage)
        self.assertFalse(self.flow._forget_missing(self.flow.recoveries.get(native), missing, now=time.time() + 10 ** 6))
        self.board.state[HOST['name']]['data']['claude'] = []  # its process ended: no longer listed
        self.assertTrue(self.flow.resolve_source(native)['recoverySource'])

    def test_spare_connections_close_with_their_held_run(self):
        released = []
        self.terms.spare_attaches = lambda: [{'id': 'c' * 32}]
        self.terms.release_spare_attach = lambda tid: released.append(tid) or {'id': tid, 'host': HOST['name']}
        with patch.object(self.flow, 'end_hold') as end:
            self.assertEqual(self.flow.close_spare_attaches(), ['c' * 32])
        end.assert_called_once()
        self.terms.release_spare_attach = lambda tid: None  # Used again since it was named.
        self.assertEqual(self.flow.close_spare_attaches(), [])

    def test_same_windows_session_can_plan_terminal_without_reserving_it(self):
        with patch.object(self.flow.transfers, 'rpc', return_value={'argv': ['fixture'], 'cwd': ROW['cwd']}) as rpc, \
                patch.object(server.shutil, 'which', return_value='/fixture/tmux'):
            result = self.flow.plan({'source': REF, 'target': {'host': HOST['name'], 'agent': 'codex', 'account': 'codex:.codex'}})
        self.assertTrue(result['allowed'])
        self.assertEqual(result['mode'], 'attach')
        self.assertEqual(rpc.call_args.args[1], 'terminal_plan')
        self.assertNotIn('prepare', rpc.call_args.args[2])
        self.terms.reserve.assert_not_called()

    def test_only_explicit_terminal_attach_prepares_the_stored_pc_session(self):
        spec = {'argv': ['fixture'], 'cwd': ROW['cwd'], 'connectionMode': 'attach'}
        with patch.object(self.flow.transfers, 'rpc', return_value=spec) as rpc, \
                patch.object(self.flow.transfers, 'windows_terminal', return_value=['fixture-ssh']):
            self.flow.remote_attach(HOST, ROW)
        rpc.assert_called_once_with(HOST, 'terminal_plan', {'source': ROW, 'prepare': True, 'takeover': True}, timeout=20)

    def test_a_pc_run_is_replaced_only_while_no_board_terminal_shows_the_session(self):
        spec = {'argv': ['fixture'], 'cwd': ROW['cwd'], 'connectionMode': 'resume'}
        # This board's terminal of the session is open: the PC run stays, whatever it is.
        self.terms.list = lambda: [{'alive': True, 'closed': False, 'nativeSource': dict(ROW)}]
        with patch.object(self.flow.transfers, 'rpc', return_value=spec) as rpc, \
                patch.object(self.flow.transfers, 'windows_terminal', return_value=['fixture-ssh']):
            self.flow.remote_attach(HOST, ROW)
        self.assertIs(rpc.call_args.args[2]['takeover'], False)
        # Closed or another session's terminals leave the session without one.
        self.terms.list = lambda: [{'alive': False, 'closed': True, 'nativeSource': dict(ROW)},
                                   {'alive': True, 'closed': False, 'nativeSource': {**ROW, 'id': 'other-session'}}]
        with patch.object(self.flow.transfers, 'rpc', return_value=spec) as rpc, \
                patch.object(self.flow.transfers, 'windows_terminal', return_value=['fixture-ssh']):
            self.flow.remote_attach(HOST, ROW)
        self.assertIs(rpc.call_args.args[2]['takeover'], True)

    def test_a_plan_replacing_a_pc_run_left_without_its_terminal_asks_first(self):
        spec = {'argv': ['fixture'], 'cwd': ROW['cwd'], 'resumed': True, 'replaces': True}
        with patch.object(self.flow.transfers, 'rpc', return_value=spec) as rpc, \
                patch.object(server.shutil, 'which', return_value='/fixture/tmux'):
            result = self.flow.plan({'source': REF, 'target': {'host': HOST['name'], 'agent': 'codex', 'account': 'codex:.codex'}})
        self.assertIs(rpc.call_args.args[2]['takeover'], True)
        self.assertNotIn('prepare', rpc.call_args.args[2])
        # A warning keeps the screen from opening it without a confirmation.
        self.assertTrue(result['allowed'])
        self.assertTrue(any('남아 있던' in warning for warning in result['warnings']))

    def test_a_pc_codex_terminal_carries_what_its_plan_says_of_permissions(self):
        spec = {'argv': ['fixture'], 'cwd': ROW['cwd'], 'connectionMode': 'attach', 'settle': True, 'restricted': True}
        with patch.object(self.flow.transfers, 'rpc', return_value=spec), \
                patch.object(self.flow.transfers, 'windows_terminal', return_value=['fixture-ssh']):
            attached = self.flow.remote_attach(HOST, ROW)
            self.assertEqual((attached['windowsSettle'], attached['windowsRestricted']), (True, True))
            with patch.object(self.flow.transfers, 'rpc', return_value={'argv': ['fixture'], 'cwd': ROW['cwd']}):
                plain = self.flow.remote_attach(HOST, ROW)
        self.assertEqual((plain['windowsSettle'], plain['windowsRestricted']), (False, False))

    def test_the_settled_permissions_of_a_pc_terminal_reach_its_screen(self):
        from transfer import WINDOWS_SETTLE_SECONDS
        notes = []
        self.terms.note_permissions = lambda tid, notice: notes.append((tid, notice))
        class Inline:  # the background thread, run here
            def __init__(self, target, name, daemon):
                self.target = target
            def start(self):
                self.target()
        cases = [({'settled': True, 'restricted': False}, [('t' * 32, None)]),
                 ({'settled': True, 'restricted': True}, [('t' * 32, server.PERMISSIONS_RESTRICTED)]),
                 ({'settled': False, 'reason': '확인 실패'}, [('t' * 32, server.PERMISSIONS_UNCONFIRMED)]),
                 ({'settled': None}, []),  # nothing recorded on the PC: nothing to say
                 (RuntimeError('PC 응답을 확인하지 못했습니다.'), [('t' * 32, server.PERMISSIONS_UNCONFIRMED)])]
        for answer, expected in cases:
            notes.clear()
            rpc = Mock(side_effect=answer) if isinstance(answer, Exception) else Mock(return_value=answer)
            with self.subTest(answer=answer), patch.object(self.flow.transfers, 'rpc', rpc), \
                    patch.object(server.threading, 'Thread', Inline):
                self.flow.settle_windows_terminal(HOST, ROW, 't' * 32)
                rpc.assert_called_once_with(HOST, 'terminal_settle', {'source': ROW}, timeout=WINDOWS_SETTLE_SECONDS)
                self.assertEqual(notes, expected)

    def test_terminal_settle_reaches_the_pc_with_its_longer_time(self):
        from transfer import WINDOWS_SETTLE_SECONDS
        envelope = json.dumps({'ok': True, 'result': {'settled': True}}).encode()
        with patch('transfer.subprocess.run', return_value=SimpleNamespace(returncode=0, stdout=envelope)) as run:
            self.flow.transfers.rpc(HOST, 'terminal_settle', {'source': ROW}, timeout=WINDOWS_SETTLE_SECONDS)
            self.assertEqual(run.call_args.kwargs['timeout'], WINDOWS_SETTLE_SECONDS)
            self.flow.transfers.rpc(HOST, 'chat', {'action': 'read', 'source': ROW}, timeout=WINDOWS_SETTLE_SECONDS)
            self.assertEqual(run.call_args.kwargs['timeout'], 30)

    def test_a_pc_conversation_resumed_in_a_board_terminal_is_reopened_not_resumed_again(self):
        import hashlib
        target = {'host': HOST['name'], 'agent': 'claude', 'account': 'claude:default'}
        with patch.object(self.flow.transfers, 'rpc', return_value={'argv': ['fixture'], 'cwd': ROW['cwd'], 'resumed': True}) as rpc, \
                patch.object(server.shutil, 'which', return_value='/fixture/tmux'):
            first = self.flow.plan({'source': CLAUDE_REF, 'target': target})
            self.assertEqual((first['mode'], first['allowed']), ('attach', True))
            self.assertIn('PC에 저장된 대화', first['summary'])
            # It now runs in that terminal, so the PC would refuse a second resume.
            key = hashlib.sha256(json.dumps([self.flow.route_identity(self.board.source(CLAUDE_REF)), target],
                                            sort_keys=True).encode()).hexdigest()
            native = self.flow.native_of(self.board.source(CLAUDE_REF))
            terminals = [{'alive': True, 'key': key + ':fixture', 'nativeSource': native}]
            self.terms.list = lambda: terminals
            rpc.side_effect = ValueError('이 Claude 세션은 PC 터미널에서 실행 중입니다.')
            again = self.flow.plan({'source': CLAUDE_REF, 'target': target})
            terminals[0] = {**terminals[0], 'nativeSource': {**native, 'sessionId': 'different-transcript'}}
            wrong = self.flow.plan({'source': CLAUDE_REF, 'target': target})
            self.assertFalse(wrong['allowed'])
            self.assertIs(rpc.call_args.args[2]['takeover'], False)
        self.assertEqual((again['mode'], again['allowed']), ('reconnect', True))
        self.assertEqual(rpc.call_count, 2)

    def test_cross_host_or_account_plan_remains_unsupported(self):
        with self.assertRaisesRegex(ValueError, server.ELSEWHERE_UNSUPPORTED):
            self.flow.plan({'source': REF, 'target': {'host': HOST['name'], 'agent': 'codex', 'account': 'codex:.codex-other'}})

    def test_windows_runtime_uses_stdin_and_does_not_install_posix_worker(self):
        envelope = json.dumps({'ok': True, 'result': READ}).encode()
        with patch('transfer.subprocess.run', return_value=SimpleNamespace(returncode=0, stdout=envelope)) as run, \
                patch.object(self.flow.transfers, '_exchange', side_effect=AssertionError('POSIX runtime installed')):
            result = self.flow.transfers.rpc(HOST, 'chat', {'action': 'read', 'source': ROW}, timeout=20)
        self.assertEqual(result, READ)
        self.assertIn(b'windows_runtime', run.call_args.kwargs['input'])
        self.assertNotIn(SID, ' '.join(run.call_args.args[0]))
        self.assertEqual(run.call_args.kwargs['timeout'], 20)
        self.assertFalse(self.flow.transfers.runtime_installed)

    def test_mobile_model_commands_reach_the_windows_helper_through_chat_service(self):
        service = chat.Chat(self.board, self.flow, self.root)
        result = {'models': [{'model': 'fixture-model', 'efforts': ['high']}], 'next': {}}
        envelope = json.dumps({'ok': True, 'result': result}).encode()
        with patch('transfer.subprocess.run', return_value=SimpleNamespace(returncode=0, stdout=envelope)) as run, \
                patch.object(self.board, 'request_refresh'), \
                patch.object(self.flow.transfers, '_exchange', side_effect=AssertionError('POSIX worker')):
            for command, value in [('models', None), ('model', 'fixture-model'), ('effort', 'high')]:
                reply = service.command({'source': REF, 'command': command, 'value': value,
                                         'requestId': 'model-request-1234'})
                self.assertEqual(reply, result)
                program = run.call_args.kwargs['input'].decode()
                request = next(line for line in program.splitlines() if line.startswith(' result=m.handle('))
                self.assertIn('"action": "command"', request)
                self.assertIn('"command": "' + command + '"', request)
                self.assertNotIn(SID, ' '.join(run.call_args.args[0]))
        self.assertEqual(run.call_count, 3)


    def test_the_program_sent_to_a_pc_reads_the_conversation_with_its_model_and_effort(self):
        # Every request carries windows_collector and windows_runtime on stdin (nothing is
        # installed on the PC): that very program runs here, on a synthetic PC home.
        home = self.root.resolve() / 'pc-home'
        folder = home / '.claude/projects/example'
        folder.mkdir(parents=True)
        (folder / (CLAUDE_REF['id'] + '.jsonl')).write_text(''.join(json.dumps(entry) + '\n' for entry in [
            {'type': 'user', 'message': {'content': '예제 요청'}},
            {'type': 'assistant', 'effort': 'xhigh',
             'message': {'model': 'claude-opus-5-5', 'content': [{'type': 'text', 'text': '예제 답변'}]}}]))
        real, programs = subprocess.run, []

        def run_here(argv, **kwargs):
            programs.append(kwargs['input'])
            return real([sys.executable, '-I', '-'], input=kwargs['input'], capture_output=True,
                        timeout=kwargs['timeout'], env={**os.environ, 'HOME': str(home), 'USERPROFILE': str(home)})
        service = chat.Chat(self.board, self.flow, self.root)
        with patch('transfer.subprocess.run', side_effect=run_here):
            result = service.state({'source': CLAUDE_REF})
        self.assertEqual(len(programs), 1)
        self.assertEqual(result['modelSettings'], {'model': 'claude-opus-5-5', 'effort': 'xhigh', 'observed': 'last_response'})
        self.assertEqual([message['text'] for message in result['messages']], ['예제 요청', '예제 답변'])
        self.assertIs(result['olderOmitted'], False)

    def test_unsupported_operations_rejected_before_transport(self):
        for operation in ('profiles', 'start_app_server', 'stage_handoff'):
            with patch('transfer.subprocess.run', side_effect=AssertionError('unexpected transport')):
                with self.assertRaisesRegex(ValueError, REASON):
                    self.flow.transfers.rpc(HOST, operation, {'source': ROW})
        # An upload is not one of them any more: it is checked as an upload (the next test).
        with patch('transfer.subprocess.run', side_effect=AssertionError('unexpected transport')):
            with self.assertRaisesRegex(ValueError, '첨부 파일 정보'):
                self.flow.transfers.rpc(HOST, 'attachment', {'source': ROW})

    def test_an_upload_is_checked_before_transport_and_only_base64_enters_the_program(self):
        upload = {'source': ROW, 'cwd': ROW['cwd'], 'name': 'shot.png', 'sha256': '0' * 64, 'data': 'AAAA'}
        too_long = 'A' * (((20 * 1024 * 1024 + 2) // 3) * 4 + 4)
        for change in ({'data': "AAAA'),print('x')#"}, {'data': 'AAA'}, {'data': None}, {'data': too_long},
                       {'cwd': None}, {'name': 3}, {'sha256': None}, {'source': {**ROW, 'id': '../outside'}}):
            with self.subTest(change=str(change)[:40]), \
                    patch('transfer.subprocess.run', side_effect=AssertionError('unexpected transport')):
                with self.assertRaises(ValueError):
                    self.flow.transfers.rpc(HOST, 'attachment', {**upload, **change}, timeout=60)
        # A well-formed upload goes, with the caller's wait rather than a read's 30 seconds.
        envelope = json.dumps({'ok': True, 'result': {'id': '0' * 32}}).encode()
        with patch('transfer.subprocess.run', return_value=SimpleNamespace(returncode=0, stdout=envelope)) as run:
            self.assertEqual(self.flow.transfers.rpc(HOST, 'attachment', upload, timeout=60), {'id': '0' * 32})
        self.assertEqual(run.call_args.kwargs['timeout'], 60)
        self.assertIn(b"DATA=[\n'AAAA',\n]\n", run.call_args.kwargs['input'])

    def test_text_capability_comes_from_native_runtime(self):
        service = chat.Chat(self.board, self.flow, self.root)
        with patch.object(self.flow.transfers, 'rpc', return_value={**READ, 'readOnly': False, 'capabilities': {'canSend': True}}):
            result = service.state({'source': REF})
        self.assertTrue(result['capability']['supported'])
        self.assertTrue(result['capability']['attachments'])
        self.assertEqual(result['messages'], READ['messages'])

    def test_wrong_scope_rejected_before_transport(self):
        service = chat.Chat(self.board, self.flow, self.root)
        with patch.object(self.flow.transfers, 'rpc', side_effect=AssertionError('wrong scope RPC')):
            for reference in ({**REF, 'host': 'not-registered'}, {**REF, 'home': '.codex-other'}):
                with self.assertRaises(ValueError): service.state({'source': reference})

    def test_unknown_runtime_remains_explicit(self):
        service = chat.Chat(self.board, self.flow, self.root)
        with patch.object(self.flow.transfers, 'rpc', return_value={**READ, 'phase': 'unknown', 'runtimeKnown': False}):
            result = service.state({'source': REF})
        self.assertEqual(result['phase'], 'unknown')
        self.assertFalse(result['runtimeKnown'])

    def test_one_shot_claude_without_persistence_is_readable_status_not_missing_history(self):
        service = chat.Chat(self.board, self.flow, self.root)
        native = {'phase': 'working', 'runtimeKnown': True, 'messages': [], 'readOnly': True,
                  'executionMode': 'one-shot', 'transcriptAvailability': 'disabled',
                  'historyNotice': {'code': 'not_persisted', 'message': 'native notice'}}
        with patch.object(self.flow.transfers, 'rpc', return_value=native):
            result = service.state({'source': CLAUDE_REF})
        self.assertEqual(result['historyNotice']['code'], 'not_persisted')
        self.assertEqual(result['executionMode'], 'one-shot')
        self.assertEqual(result['messages'], [])
        self.assertFalse(result['capability']['supported'])
        self.assertFalse(result['capability']['attachments'])
        self.assertNotIn('action', result['capability'])
        self.assertFalse(result['promptOpenable'])
        self.assertFalse(result['requiresNativeTerminal'])
        self.assertIn('일회성', result['capability']['reason'])

    def test_one_shot_with_saved_messages_preserves_history_without_terminal_advice(self):
        for persistence in ({}, {'transcriptAvailability': 'disabled'}):
            with self.subTest(persistence=persistence):
                service = chat.Chat(self.board, self.flow, self.root)
                native = {**READ, 'phase': 'working', 'runtimeKnown': True, 'readOnly': True,
                          'executionMode': 'one-shot', **persistence}
                with patch.object(self.flow.transfers, 'rpc', return_value=native):
                    result = service.state({'source': CLAUDE_REF})
                self.assertEqual(result['messages'], READ['messages'])
                self.assertEqual(result['executionMode'], 'one-shot')
                self.assertNotIn('historyNotice', result)
                self.assertNotIn('transcriptAvailability', result)
                self.assertFalse(result['capability']['supported'])
                self.assertFalse(result['capability']['attachments'])
                self.assertNotIn('action', result['capability'])
                self.assertIsNone(result['prompt'])
                self.assertFalse(result['promptOpenable'])

    def test_text_send_is_once_and_a_file_goes_to_the_pc_with_its_session(self):
        service = chat.Chat(self.board, self.flow, self.root)
        with patch.object(self.flow.transfers, 'rpc', return_value={'delivery': 'accepted', 'confirmed': True}) as rpc:
            result = service.send({'source': REF, 'requestId': 'fixture-send-0001', 'text': '합성 입력', 'attachments': []})
        self.assertEqual(result['status'], 'accepted')
        self.assertEqual(rpc.call_count, 1)
        self.assertEqual(rpc.call_args.args[2]['action'], 'send')
        # The PC stores the file and names its own path; the message then carries its ID.
        identifier, calls = 'f' * 32, []
        stored = {'id': identifier, 'name': 'shot.png', 'size': 7, 'sha256': '0' * 64, 'mime': 'image/png',
                  'relativePath': '.sessionholic-attachments/' + identifier + '/shot.png',
                  'path': 'C:\\Example\\project\\.sessionholic-attachments\\' + identifier + '\\shot.png'}

        def remote(host, op, args, timeout=30):
            calls.append((op, args, timeout))
            if op == 'attachment':
                return dict(stored)
            return {**READ, 'cwd': ROW['cwd']} if args['action'] == 'read' else {'delivery': 'accepted', 'confirmed': True}
        with patch.object(self.flow.transfers, 'rpc', side_effect=remote):
            uploaded = service.upload(REF, 'shot.png', b'fixture')['attachment']
            result = service.send({'source': REF, 'requestId': 'fixture-send-0002', 'text': '', 'attachments': [identifier]})
        self.assertEqual(uploaded['path'], stored['path'])
        op, args, timeout = calls[1]
        self.assertEqual((op, timeout, args['cwd'], args['name']), ('attachment', 60, ROW['cwd'], 'shot.png'))
        self.assertEqual(args['source'], {'host': HOST['name'], 'agent': 'codex', 'home': '.codex', 'id': SID})
        self.assertEqual(base64.b64decode(args['data']), b'fixture')
        self.assertEqual((calls[2][1]['action'], calls[2][1]['attachmentIds'], calls[2][1]['input']), ('send', [identifier], []))
        self.assertEqual(result['status'], 'accepted')
        self.assertEqual([item['name'] for item in result['receipt']['attachments']], ['shot.png'])

    def test_the_program_sent_to_a_pc_stores_an_upload_in_the_sessions_own_folder(self):
        # Both programs (a fresh read naming the Claude session's folder, then the upload, which
        # the PC checks against its own record) run here on a synthetic PC home.
        home, project = self.root.resolve() / 'pc-home', self.root.resolve() / 'pc-project'
        (project / '.git').mkdir(parents=True)
        folder = home / '.claude/projects/example'
        folder.mkdir(parents=True)
        (folder / (CLAUDE_REF['id'] + '.jsonl')).write_text(''.join(json.dumps(entry) + '\n' for entry in [
            {'type': 'user', 'cwd': str(project), 'message': {'content': '예제 요청'}},
            {'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': '예제 답변'}]}}]))
        self.board.state[HOST['name']]['data']['claude'][0]['cwd'] = str(project)
        real, programs = subprocess.run, []

        def run_here(argv, **kwargs):
            programs.append((argv, kwargs['input'], kwargs['timeout']))
            return real([sys.executable, '-I', '-'], input=kwargs['input'], capture_output=True,
                        timeout=kwargs['timeout'], env={**os.environ, 'HOME': str(home), 'USERPROFILE': str(home)})
        content = b'\x89PNG\r\n\x1a\n' + os.urandom(3 * 1024 * 1024)
        service = chat.Chat(self.board, self.flow, self.root)
        with patch('transfer.subprocess.run', side_effect=run_here):
            uploaded = service.upload(CLAUDE_REF, '화면 1.png', content)['attachment']
        self.assertEqual(len(programs), 2, 'a fresh read, then the upload')
        path = Path(uploaded['path'])
        self.assertEqual(path, project / '.sessionholic-attachments' / uploaded['id'] / '화면 1.png')
        self.assertEqual(path.read_bytes(), content)
        self.assertEqual((uploaded['type'], uploaded['size']), ('image/png', len(content)))
        self.assertIn('.sessionholic-attachments/', (project / '.git/info/exclude').read_text().splitlines())
        argv, program, timeout = programs[1]
        self.assertEqual(timeout, 60)
        self.assertNotIn('화면', ' '.join(argv))
        # The file rides as short base64 lines, never inside the request's single JSON line.
        lines = program.decode('ascii').split('\n')
        data = lines[lines.index('DATA=[') + 1:lines.index(']')]
        self.assertGreater(len(data), 1)
        self.assertTrue(all(len(line) <= transfer.WINDOWS_DATA_LINE + 3 for line in data))
        self.assertEqual(base64.b64decode(''.join(line[1:-2] for line in data)), content)
        request = next(line for line in lines if line.startswith(' result=m.handle('))
        self.assertTrue(request.endswith(',DATA)'))
        self.assertLess(len(request), 4096)
        # The PC refuses a folder its record does not name for the session.
        elsewhere = self.root.resolve() / 'elsewhere'
        elsewhere.mkdir()
        with patch('transfer.subprocess.run', side_effect=run_here):
            with self.assertRaisesRegex(transfer.WorkerError, '작업 폴더'):
                self.flow.transfers.rpc(HOST, 'attachment', {
                    'source': CLAUDE_REF, 'cwd': str(elsewhere), 'name': 'x.txt', 'sha256': '0' * 64, 'data': 'AAAA'}, timeout=60)
        self.assertEqual(list(elsewhere.iterdir()), [])

    def test_windows_terminal_quotes_literal_args_and_preserves_profile(self):
        spec = {'argv': [r'C:\Program Files\Codex\codex.exe', 'resume', SID, '--remote', 'unix://C:/profile/app.sock'],
                'cwd': "C:/Work/O'Brien $(literal)", 'env': {'CODEX_HOME': 'C:/Users/example/.codex-personal'}}
        command = self.flow.transfers.windows_terminal(HOST, spec)
        self.assertIn('-tt', command)
        script = base64.b64decode(command[-1].split()[-1]).decode('utf-16le')
        self.assertIn("'C:/Work/O''Brien $(literal)'", script)
        self.assertIn("$env:CODEX_HOME='C:/Users/example/.codex-personal'", script)
        self.assertIn("'" + SID + "'", script)
        with self.assertRaises(ValueError):
            self.flow.transfers.windows_terminal(HOST, {**spec, 'env': {'TOKEN': 'value'}})
        # A running PC Claude background session: `claude attach <job id>` as literal arguments.
        attach = {'argv': ['C:/Users/example/.local/bin/claude.exe', 'attach', SID[:8]], 'cwd': 'C:/Work', 'env': {}}
        script = base64.b64decode(self.flow.transfers.windows_terminal(HOST, attach)[-1].split()[-1]).decode('utf-16le')
        self.assertIn("& 'C:/Users/example/.local/bin/claude.exe' 'attach' '" + SID[:8] + "'; exit $LASTEXITCODE", script)


class WindowsHTTPTest(unittest.TestCase):
    request = http_fixture.GoalsHTTPTest.request
    tearDown = http_fixture.GoalsHTTPTest.tearDown

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.board = server.Board([HOST], 60, runner=lambda *_: self.fail('unexpected native collector'), live=False)
        self.board.state[HOST['name']].update(ok=True, data={'codex': [copy.deepcopy(ROW)], 'claude': []})
        self.httpd = server.make_server('127.0.0.1', 0, self.board, 'fixture-token', state_dir=self.temp.name,
                                       terminals=SimpleNamespace(list=lambda: [], close=lambda: None))
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.httpd.server_address[1]
        response, result = self.request('POST', '/login', {'token': 'fixture-token'}, authenticated=False)
        self.cookie = response.getheader('Set-Cookie').split(';', 1)[0]
        self.csrf = result['csrfToken']

    def test_external_windows_preview_routes_to_native_control(self):
        preview = {'phase': 'idle', 'targetProof': 'aaa.' + 'a' * 64,
                   'capabilities': {'terminate': {'supported': True}}}
        with patch.object(self.httpd.workflow.transfers, 'rpc', return_value=preview) as rpc:
            response, result = self.request('POST', '/api/session/preview', {'source': REF})
        self.assertEqual(response.status, 200)
        self.assertEqual(result, preview)
        self.assertEqual(rpc.call_args.args[1], 'control_preview')

    def test_external_terminate_dispatches_once_and_archive_remains_separate(self):
        receipt = {'confirmed': True, 'applied': True, 'status': 'terminated'}
        with patch.object(self.httpd.workflow.transfers, 'rpc', return_value=receipt) as rpc, \
                patch.object(self.board, 'request_refresh'):
            response, result = self.request('POST', '/api/session/action', {'source': REF, 'action': 'terminate',
                                            'requestId': 'fixture-control-0001', 'targetProof': 'aaa.' + 'a' * 64})
            self.assertEqual(response.status, 200)
            self.assertEqual({key: result[key] for key in receipt}, receipt)
            self.assertTrue(result['cleanup']['complete'])
            self.assertEqual(rpc.call_count, 1)
            self.assertEqual(rpc.call_args.args[1], 'control_execute')
            response, result = self.request('POST', '/api/session/archive', {'source': REF, 'archived': True})
        self.assertEqual(response.status, 200)
        self.assertFalse(result['executionChanged'])


if __name__ == '__main__':
    unittest.main()
