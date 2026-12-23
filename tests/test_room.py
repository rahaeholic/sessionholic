"""When every terminal is open: which one may end for a session being opened, and what is said when none may."""
import json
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

    def idle_runs(self, min_idle=terminal.RUN_IDLE):
        return [row for row in self.list() if row['idleSeconds'] >= min_idle]

    def idle_bot_runs(self):
        return [row for row in self.idle_runs(terminal.BOT_DONE_IDLE) if row['key'].startswith(terminal.BOT_KEY)]

    def capture(self, identifier, styled=False, touch=True):
        self.touched.append(touch)
        screen = self.screens[identifier]
        return screen.pop(0) if isinstance(screen, list) else screen

    def release_run(self, identifier, min_idle=terminal.RUN_IDLE):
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
            'recent': (dict(idle=29), {}, REST), 'draft': (dict(idle=90), {}, DRAFT),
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


if __name__ == '__main__':
    unittest.main()
