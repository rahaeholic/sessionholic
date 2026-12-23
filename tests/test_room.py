"""When every terminal is open: which one may end for a session being opened, and what is said when none may."""
import json
import secrets
import shutil
import subprocess
from pathlib import Path
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server
import terminal
from session_labels import SessionAutoClosed, SessionOpeners, SessionUserInput

HOST = {'name': 'mac', 'label': '맥', 'local': True}
def box(typed='', above='끝났어요.', below='  ⏵⏵ auto mode on (shift+tab to cycle)'):
    rule = '─' * 60
    return '\n'.join((above, rule, '\x1b[0m❯ ' + typed + '\x1b[0m', rule, below, ''))


REST, DIM, DRAFT = box(), box('\x1b[2m테스트를 돌려 줘'), box('아직 안 보낸 글')
MINUTE = 60


def sid(number):
    return '019aaaaa-0000-7000-8000-%012d' % number


def native(number, agent='claude'):
    return {'host': 'mac', 'agent': agent, 'id': sid(number), 'cwd': '/work', 'home': '.' + agent,
            **({'kind': 'interactive', 'sessionId': sid(number)} if agent == 'claude' else {})}


class Terminals:
    """A full board: `limit` open windows, idle_runs and release_run as TerminalManager's."""
    def __init__(self):
        self.rows, self.screens, self.limit, self.released, self.touched = [], {}, 0, [], []

    def add(self, number, idle, agent='claude', key=None, source=True, screen=REST):
        row = {'id': '%032x' % number, 'key': key or 'new-session:%d' % number, 'title': '작업 %d' % number, 'host': 'mac',
               'mode': 'new-session', 'agent': agent, 'program': agent, 'alive': True, 'closed': False,
               'idleSeconds': idle * MINUTE, 'nativeSource': native(number, agent) if source else None}
        self.rows.append(row)
        self.screens[row['id']] = screen
        self.limit = len(self.rows)
        return row

    def list(self):
        return [row for row in self.rows if row['id'] not in self.released]

    def idle_runs(self, min_idle=terminal.RUN_IDLE, recorded=False):
        return [row for row in self.list() if row['idleSeconds'] >= min_idle]

    def idle_bot_runs(self):
        return [row for row in self.idle_runs(terminal.BOT_DONE_IDLE) if row['key'].startswith(terminal.BOT_KEY)]

    def capture(self, identifier, styled=False, touch=True):
        self.touched.append(touch)
        screen = self.screens[identifier]
        return screen.pop(0) if isinstance(screen, list) else screen

    def release_run(self, identifier, min_idle=terminal.RUN_IDLE, recorded=False):
        if identifier not in {row['id'] for row in self.idle_runs(min_idle)}:
            return None
        self.released.append(identifier)
        return {**next(row for row in self.rows if row['id'] == identifier), 'closed': True}

    @contextmanager
    def reserve(self, _key):
        if len(self.list()) >= self.limit:
            raise terminal.TerminalsFull('열린 터미널 %d개가 가득 찼습니다.' % self.limit)
        yield


class RoomTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root, self.terms, self.phases, self.said = Path(temp.name), Terminals(), {}, {}
        board = SimpleNamespace(hosts=[HOST], state={'mac': {'ok': True, 'fetchedAt': time.time()}}, changed=lambda **_: None,
                                source=lambda ref: {'phase': self.phases.get(ref['id'], 'idle')},
                                poll=lambda host: self.polled())
        self.flow = server.Workflow(board, self.terms, self.root)
        self.flow.session_openers = SessionOpeners(self.root)
        self.flow.session_user_input = SessionUserInput(self.root)
        self.polled = lambda: board.state['mac'].update(fetchedAt=time.time())
        self.flow.session_auto_closed = SessionAutoClosed(self.root)
        self.flow.transfers = SimpleNamespace(rpc=self.read)
        self.done = set()
        for name, value in (('gideon_result_recorded', self.done.__contains__), ('remember_recovery', lambda _: None)):
            patcher = patch.object(self.flow, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def read(self, _host, _call, data, timeout=None):
        number = data['source']['id']
        return {'phase': 'idle', 'claudeStatus': 'idle', 'messages': [{'role': 'assistant', 'text': '끝', 'ts': time.time() - 90 * MINUTE}],
                **self.said.get(number, {})}

    def program(self, *numbers):
        for number in numbers:
            source = native(number)
            self.flow.session_openers.set({k: source[k] for k in ('host', 'agent', 'id', 'home', 'sessionId')}, '비서')

    def open(self):
        with self.flow.reserve_room('new-session:wanted'):
            return self.terms.released[-1:] and int(self.terms.released[-1], 16)

    def log(self):
        path = self.root / 'auto-released.jsonl'
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_a_board_with_room_ends_nothing(self):
        self.terms.add(1, 600)
        self.terms.limit = 2
        self.program(1)
        self.open()
        self.assertEqual((self.terms.released, self.terms.touched), ([], []))

    def test_a_bots_answered_window_goes_first_then_the_programs_longest_unused(self):
        self.terms.add(1, 45)
        self.terms.add(2, 300)
        self.terms.add(3, 20, key='gideon:done')
        self.terms.add(4, 9000)  # The user's own, however long unused.
        self.program(1, 2)
        self.done.add('gideon:done')
        self.assertEqual([self.open() for _ in range(1)], [3])
        self.terms.limit = 3
        self.assertEqual(self.open(), 2)
        self.terms.limit = 2
        self.assertEqual(self.open(), 1)
        self.terms.limit = 1
        with self.assertRaisesRegex(terminal.TerminalsFull, '직접 연 세션 1개'):
            self.open()
        self.assertTrue(self.terms.touched and not any(self.terms.touched), 'looking is never a use')
        self.assertEqual([(row['why'], row['openedBy'], row['idleMinutes'], row['for']) for row in self.log()],
                         [('room', None, 20, 'new-session:wanted'), ('room', '비서', 300, 'new-session:wanted'), ('room', '비서', 45, 'new-session:wanted')])
        self.assertEqual((self.root / 'auto-released.jsonl').stat().st_mode & 0o777, 0o600)
        self.assertNotIn('끝', (self.root / 'auto-released.jsonl').read_text())
        self.assertEqual({source['id'] for source, _ in self.flow.session_auto_closed.recent(60, 9).values()}, {sid(1), sid(2)})

    def test_what_is_never_closed(self):
        now = time.time()
        cases = {
            'recent': (dict(idle=9), {}, REST), 'draft': (dict(idle=90), {}, DRAFT),
            'menu': (dict(idle=90), {}, '실행할까요?\n❯ 1. Yes\n  2. No\n'), 'turn': (dict(idle=90), {}, box(above='✻ Working… (12s · esc to interrupt)')),
            'background': (dict(idle=90), {}, box(below='  1 shell · ↓ to manage')),
            'typed while asked': (dict(idle=90), {}, [REST, DRAFT]),
            'working': (dict(idle=90), {'phase': 'working', 'claudeStatus': 'busy'}, REST),
            'shell': (dict(idle=90), {'claudeStatus': 'shell'}, REST), 'waits': (dict(idle=90), {'phase': 'needs_input'}, REST),
            'answered lately': (dict(idle=90), {'messages': [{'role': 'assistant', 'text': '끝', 'ts': now - 60}]}, REST),
            'queued': (dict(idle=90), {'queuedPrompts': [{'ts': now}]}, REST),
            'not told': (dict(idle=90), {'error': 'x'}, REST), 'no conversation': (dict(idle=90, source=False), {}, REST)}
        for number, (name, (row, said, screen)) in enumerate(cases.items(), 1):
            with self.subTest(name):
                self.terms.__init__()
                self.terms.add(number, screen=screen, **row)
                self.program(number)
                self.said[sid(number)] = said
                with self.assertRaises(terminal.TerminalsFull):
                    self.open()
                self.assertEqual(self.terms.released, [])
        with self.subTest('pinned'), patch.object(self.flow, 'pinned_sources', return_value=[native(50)]):
            self.terms.__init__()
            self.terms.add(50, 90)
            self.program(50)
            with self.assertRaisesRegex(terminal.TerminalsFull, '상단 고정 1개'):
                self.open()
        for name, value in (('pins unreadable', False),):
            with self.subTest(name), patch.object(self.flow, 'pinned_sources', return_value=value):
                with self.assertRaises(terminal.TerminalsFull):
                    self.open()
        with self.subTest('a bot whose answer is not recorded'):
            self.terms.__init__()
            self.terms.add(60, 9000, key='gideon:open')
            with self.assertRaisesRegex(terminal.TerminalsFull, '봇이 연 세션 1개'):
                self.open()

    def test_an_unsafe_one_is_passed_over_and_a_suggestion_is_not_a_draft(self):
        self.terms.add(1, 300, screen=DRAFT)
        self.terms.add(2, 60, screen=DIM)
        self.program(1, 2)
        self.assertEqual(self.open(), 2)

    def test_with_none_unused_for_long_the_longest_unused_over_ten_minutes_goes(self):
        for number, idle in enumerate((9, 12, 25, 14), 1):
            self.terms.add(number, idle)
        self.said.update({sid(n): {'messages': [{'role': 'assistant', 'text': '끝', 'ts': time.time() - 11 * MINUTE}]} for n in range(1, 5)})
        self.program(1, 2, 3, 4)
        for limit, number in ((4, 3), (3, 4), (2, 2)):
            self.terms.limit = limit
            self.assertEqual(self.open(), number)
        self.terms.limit = 1
        with self.assertRaises(terminal.TerminalsFull):
            self.open()

    def test_one_the_user_wrote_into_is_his(self):
        self.terms.add(1, 300)
        self.terms.add(2, 200)
        self.terms.rows[1]['userInput'] = True  # Keys in its terminal.
        self.terms.add(3, 100, key='gideon:done')
        self.terms.add(4, 60)
        self.program(1, 2, 4)
        self.done.add('gideon:done')
        for number in (1, 3):
            self.flow.session_user_input.mark(native(number), int(time.time()))  # A message from the chat.
        self.assertEqual(self.open(), 4)
        self.terms.limit = 3
        with patch.object(self.flow.session_user_input, 'used', side_effect=OSError), self.assertRaises(terminal.TerminalsFull):
            self.open()

    def test_a_codex_run_is_asked_again_at_the_moment_of_closing(self):
        self.terms.add(1, 90, agent='codex')
        source = native(1, 'codex')
        self.flow.session_openers.set({k: source[k] for k in ('host', 'agent', 'id', 'home')}, '비서')
        keep, state = self.polled, self.flow.board.state['mac']
        def began():
            keep()
            self.phases[sid(1)] = 'working'
        cases = {'began since': began, 'read failed': lambda: state.update(ok=False), 'not newer': lambda: state.update(ok=True, fetchedAt=time.time() - 60)}
        for name, self.polled in cases.items():
            with self.subTest(name), self.assertRaises(terminal.TerminalsFull):
                self.open()
            self.phases.clear()
        self.polled = lambda: (keep(), state.update(ok=True))
        self.assertEqual(self.open(), 1)

    def test_room_requires_a_finished_reply_for_either_agent(self):
        old, recent = time.time() - 1200, time.time() - 15
        answer = dict(role='assistant', text='done', ts=old)
        for agent in ('codex', 'claude'):
            self.terms.__init__()
            self.terms.add(71, 90, agent=agent)
            ref = native(71, agent)
            self.flow.session_openers.set({k: ref[k] for k in ('host', 'agent', 'id', 'home')}, '비서')
            for data in (dict(messages=[dict(answer, ts=recent)]),
                         dict(messages=[dict(answer, role='user')]),
                         dict(messages=[dict(answer, phase='commentary')]),
                         dict(messages=[dict(answer, turnStatus='interrupted')]),
                         dict(messages=[dict(role='user', ts=recent), answer]),
                         dict(activeFlags=['waitingOnApproval']), dict(pendingWork=True),
                         dict(followUp=True), dict(backgroundShellRunning=True),
                         dict(queuedPrompts=[dict(ts=recent)])):
                self.said[sid(71)] = data
                with self.subTest(agent=agent, data=data), self.assertRaises(terminal.TerminalsFull):
                    self.open()
            self.said[sid(71)] = dict(messages=[answer])
            self.assertEqual(self.open(), 71)

    def test_new_pin_during_host_read_blocks_release(self):
        self.terms.add(80, 90)
        self.program(80)
        with patch.object(self.flow, 'pinned_sources', side_effect=[[], [native(80)], [native(80)]]):
            with self.assertRaises(terminal.TerminalsFull):
                self.open()
        self.assertFalse(self.terms.released)

    def test_nothing_opens_or_ends_while_memory_is_nearly_full(self):
        from terminal import TerminalsFull
        with patch('hardware.memory_tight', return_value=93), patch.object(self.flow, 'end_one_run') as ended:
            with self.assertRaisesRegex(TerminalsFull, '메모리가 거의 차서.93% 사용'):
                with self.flow.reserve_room('new-session:x'):
                    self.fail('opened')
        ended.assert_not_called()

    def test_what_holds_the_terminals_is_said(self):
        self.terms.add(1, 5)
        self.terms.add(2, 5)
        self.terms.add(3, 5)
        self.terms.add(4, 5, source=False)
        self.program(3)
        self.phases[sid(1)] = 'working'
        with self.assertRaises(terminal.TerminalsFull) as caught:
            self.open()
        said = str(caught.exception)
        for part in ('가득 찼습니다', '작업 중 1개', '직접 연 세션 1개', '비서 세션', '대화를 확인하지 못한 창 1개'):
            self.assertIn(part, said)
        self.assertLess(len(said), 300)

    def test_the_sweep_ends_a_bots_answered_window_after_fifteen_minutes(self):
        self.terms.add(1, 16, key='gideon:done')
        self.terms.add(2, 14, key='gideon:done')
        self.terms.add(3, 16, key='gideon:open')
        self.terms.add(4, 100)
        self.terms.add(5, 100)
        self.program(5)
        self.done.add('gideon:done')
        clock = [1000.0]
        with patch.object(server.time, 'monotonic', lambda: clock[0]):
            self.assertEqual(self.flow.close_idle_runs(), [], 'the first resting look only notes it')
            clock[0] += self.flow.RUN_REST_SECONDS
            self.assertEqual([int(i, 16) for i in self.flow.close_idle_runs()], [1])
            clock[0] += self.flow.RUN_REST_SECONDS
            self.assertEqual(self.flow.close_idle_runs(), [])
        self.assertEqual([row['why'] for row in self.log()], ['answered'])



@unittest.skipUnless(shutil.which('tmux'), 'tmux')
class FullBoardRestartTest(unittest.TestCase):
    """A real board with all 24 terminals open, right after it started again."""
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root, self.socket = Path(temp.name), 'sb-room-%s' % secrets.token_hex(4)
        self.addCleanup(subprocess.run, ['tmux', '-L', self.socket, 'kill-server'], capture_output=True)
        (self.root / 'screen').write_text('지난 답\n' * 60 + DIM.rstrip())  # an input box at the bottom; tmux drops a line's last spaces
        self.first = self.board()
        self.ids = [self.first.create('new-session:%d' % n, ['/bin/sh', '-c', 'cat %s; exec sleep 600' % (self.root / 'screen')], str(self.root),
                                      {'PATH': '/usr/bin:/bin', 'TERM': 'xterm-256color'},
                                      {'title': '작업 %d' % n, 'host': 'mac', 'mode': 'new-session', 'agent': 'claude', 'program': 'claude',
                                       'nativeSource': native(n), 'linkConfidence': 'exact'})['id'] for n in range(24)]

    def board(self):
        made = terminal.TerminalManager(state_dir=self.root / 'terminals', socket_name=self.socket, max_terminals=24)
        self.addCleanup(made.close)
        return made

    def restarted(self, minutes, unrecorded=()):
        """The board started again: terminal n was last used minutes[n] ago, by the record."""
        self.first.close()
        now = int(time.time())
        (self.root / 'terminals/activity.json').write_text(json.dumps({'version': 1, 'lastUsed': {
            identifier: now - minutes.get(n, 1) * MINUTE for n, identifier in enumerate(self.ids) if n not in unrecorded}}))
        terms = self.board()
        flow = server.Workflow(SimpleNamespace(hosts=[HOST], state={'mac': {'ok': True}}, changed=lambda **_: None,
                                               source=lambda ref: {'phase': 'idle'}), terms, self.root)
        flow.session_openers = SessionOpeners(self.root)
        flow.session_user_input = SessionUserInput(self.root)
        for n in range(24):
            if n != 5:  # The user's own.
                flow.session_openers.set({k: native(n)[k] for k in ('host', 'agent', 'id', 'home', 'sessionId')}, '비서')
        flow.transfers = SimpleNamespace(rpc=lambda _host, _call, data, timeout=None: {
            'phase': 'idle', 'claudeStatus': 'idle', 'messages': [{'role': 'assistant', 'text': '끝', 'ts': time.time() - 11 * MINUTE}]})
        patcher = patch.object(flow, 'remember_recovery', lambda _: None)
        patcher.start()
        self.addCleanup(patcher.stop)
        return terms, flow

    def test_right_after_a_restart_the_longest_unused_goes_and_the_limit_stays(self):
        terms, flow = self.restarted({3: 12, 5: 500, 7: 25, 9: 400}, unrecorded={9})
        self.assertEqual(sum(row['alive'] and not row['closed'] for row in terms.list()), 24)
        for number in (7, 3):
            with flow.reserve_room('new-session:next-%d' % number):
                terms.create('new-session:next-%d' % number, ['/bin/sh', '-c', 'exec sleep 600'], str(self.root), {'PATH': '/usr/bin:/bin'}, {'mode': 'new-session'})
            rows = {row['id']: row for row in terms.list()}
            self.assertTrue(rows[self.ids[number]]['closed'])
            self.assertEqual(sum(row['alive'] and not row['closed'] for row in rows.values()), 24)
        with self.assertRaises(terminal.TerminalsFull):
            with flow.reserve_room('new-session:last'):
                pass
        rows = {row['id']: row for row in terms.list()}
        self.assertFalse(rows[self.ids[5]]['closed'] or rows[self.ids[9]]['closed'], "the user's own, and one with no use on record")

if __name__ == '__main__':
    unittest.main()
