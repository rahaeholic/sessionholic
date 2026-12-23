"""Loopback HTTP + real receipt DB, with fake terminals and no native services."""
import copy
import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, call, patch

import chat
from prompt_receipts import PromptReceiptError
import server
from terminal import InputNotSent


HOST = {'name': 'fixture-local', 'label': 'Fixture', 'local': True}
SESSION_A = '019aaaaa-0000-7000-8000-000000000001'
SESSION_B = '019aaaaa-0000-7000-8000-000000000002'
TERMINAL_ID = 'a' * 32
MENU = '가짜 테스트 질문\n\n계속 진행할까요?\n\n❯ 1. 예\n  2. 아니오\n'
NEXT_MENU = '다음 가짜 질문\n\n어떤 결과를 볼까요?\n\n❯ 1. 요약\n  2. 원문\n'
RID = 'fixture-prompt-integration-001'
ASK_CAPTURE = json.loads((Path(__file__).parent / 'fixtures' / 'claude-ask-text.json').read_text(encoding='utf-8'))

# Question rows from a 76-column Windows Claude Code 2.1.332 capture.
WINDOWS_ASK_TEXT = '테스트 답 abc'
WINDOWS_ASK_EMPTY = '\x1b[2mType something.\x1b[0m'
WINDOWS_ASK_LONG_FIRST = '사과와 배를 한 바구니에 담고 귤은 다른 바구니에 담아 주세요 그리고 포도도'
WINDOWS_ASK_LONG_LAST = '포함해서 과일을 나눠 주세요 그리고 작은 접시를 준비합니다'
WINDOWS_ASK_FOCUSED_ROW = '\x1b[38;2;177;185;249m>\x1b[39m \x1b[38;2;153;153;153m3.\x1b[39m '
WINDOWS_ASK = """\
[ ] 시험

시험 질문

{first}
     사과를 선택합니다.
  2. 배
     배를 선택합니다.
{field}
────────────────────────────────────────────────────────────────────────────
  4. Chat about this

Enter to select · ↑/↓ to navigate · {footer}
───────────────────────────────── AskUserQuestion 도구로 질문 하나만 해 줘 ─
"""
WINDOWS_ASK_BEFORE = WINDOWS_ASK.format(
    first='> 1. 사과',
    field='  \x1b[38;2;153;153;153m3.\x1b[39m \x1b[38;2;153;153;153mType\x1b[39m '
          '\x1b[38;2;153;153;153msomething.\x1b[39m',
    footer='Esc to cancel',
)
WINDOWS_ASK_FOCUSED = WINDOWS_ASK.format(
    first='  1. 사과', field=WINDOWS_ASK_FOCUSED_ROW + WINDOWS_ASK_EMPTY,
    footer='ctrl+g to edit in Notepad · Esc to \x1b[39m\n\x1b[38;2;153;153;153mcancel\x1b[39m',
)
WINDOWS_ASK_FILLED = WINDOWS_ASK_FOCUSED.replace(WINDOWS_ASK_EMPTY, WINDOWS_ASK_TEXT)


def ask_screen(name):
    return '\n'.join(ASK_CAPTURE[name])


class WindowsAskCaptureTest(unittest.TestCase):
    def test_focus_and_typed_text_keep_the_same_question_fingerprint(self):
        fingerprint = chat.parse_menu(chat.SGR.sub('', WINDOWS_ASK_BEFORE))['fingerprint']
        for screen, expected in (
                (WINDOWS_ASK_BEFORE, (1, False, False, False)),
                (WINDOWS_ASK_FOCUSED, (3, True, False, False)),
                (WINDOWS_ASK_FILLED, (3, False, True, True))):
            with self.subTest(expected=expected):
                menu = chat.parse_menu(screen, text=WINDOWS_ASK_TEXT)
                self.assertEqual(menu['layout'], 'ask')
                self.assertEqual(menu['fingerprint'], fingerprint)
                self.assertEqual(
                    (menu['current'], *(menu.get(key, False) for key in ('textReady', 'textMatches', 'draft'))),
                    expected,
                )
                self.assertNotIn(WINDOWS_ASK_TEXT, json.dumps(menu, ensure_ascii=False))

    def test_placeholder_is_recognized_only_when_dimmed_and_focused(self):
        text = 'Type something.'
        plain_input = WINDOWS_ASK_FOCUSED.replace(WINDOWS_ASK_EMPTY, text)
        for screen, ready, matches in (
                (WINDOWS_ASK_FOCUSED, True, False),
                (WINDOWS_ASK_BEFORE, False, False),
                (WINDOWS_ASK_FOCUSED.replace(WINDOWS_ASK_FOCUSED_ROW, '  3. '), False, False),
                (plain_input, False, True)):
            with self.subTest(ready=ready, matches=matches):
                menu = chat.parse_menu(screen, text=text)
                self.assertEqual(menu.get('textReady', False), ready)
                self.assertEqual(menu.get('textMatches', False), matches)

    def test_cursorless_readback_uses_exact_text_with_existing_wrap_rules(self):
        wrapped = WINDOWS_ASK_FILLED.replace(
            WINDOWS_ASK_TEXT, WINDOWS_ASK_LONG_FIRST + '\n     ' + WINDOWS_ASK_LONG_LAST)
        for joiner in ('', ' '):
            text = WINDOWS_ASK_LONG_FIRST + joiner + WINDOWS_ASK_LONG_LAST
            self.assertTrue(chat.parse_menu(wrapped, text=text)['textMatches'])
            for changed in (text[:-1], text + ' 더', text.replace('사과와', '딸기와')):
                with self.subTest(changed=changed):
                    self.assertNotIn('textMatches', chat.parse_menu(wrapped, text=changed))
        text = ASK_CAPTURE['text']
        mac_screen = ask_screen('filled-style').replace('\x1b[7m \x1b[0m', '')
        mac_screen = mac_screen.replace(text, '\x1b[7m' + text[0] + '\x1b[0m' + text[1:])
        self.assertNotIn('textMatches', chat.parse_menu(mac_screen, text=text))


class FixtureTerminals:
    """Only a screen and a fake key counter; no tmux or child processes."""
    def __init__(self, native):
        self.rows = [{'id': TERMINAL_ID, 'alive': True, 'closed': False, 'nativeSource': native}]
        self.screens, self.keys, self.captures, self.pastes = [], [], [], []
        self.keys_error = None

    def list(self):
        return copy.deepcopy(self.rows)

    def capture(self, terminal_id, styled=False, touch=True):
        self.captures.append(terminal_id)
        screen = self.screens.pop(0) if self.screens else '> '
        return screen if styled else chat.SGR.sub('', screen)

    def paste(self, terminal_id, text, submit=True):
        self.pastes.append((terminal_id, text, submit))
        return {'ok': True}

    def send_keys(self, terminal_id, keys):
        self.keys.append((terminal_id, list(keys)))
        if self.keys_error is not None:
            raise self.keys_error
        return {'ok': True}


class PromptReceiptsHttpTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.project = self.root / 'fixture-project'
        self.project.mkdir()
        self.row = {'agent': 'claude', 'id': 'worker-a1', 'sessionId': SESSION_A, 'home': None,
                    'kind': 'background', 'cwd': str(self.project), 'phase': 'idle', 'title': 'fixture'}
        self.board = server.Board([HOST], 60, runner=lambda *_: {'codex': [], 'claude': [self.row]}, live=False)
        self.board.poll(HOST)
        self.terms = FixtureTerminals(self.source())
        self.flow = server.Workflow(self.board, self.terms, self.root)
        config = patch.object(server, 'CONFIG_DIR', self.root / 'unused-config')
        config.start(); self.addCleanup(config.stop)
        settle = patch.object(chat, 'PROMPT_SETTLE', 0)
        settle.start(); self.addCleanup(settle.stop)
        logs = patch.object(server.Handler, 'log_message', lambda *_: None)
        logs.start(); self.addCleanup(logs.stop)
        requests = patch.object(server.Handler, 'log_request', lambda *_: None)
        requests.start(); self.addCleanup(requests.stop)
        self.httpd = server.make_server('127.0.0.1', 0, self.board, 'fixture-http-token',
            terminals=self.terms, workflow=self.flow, state_dir=self.root, push=False, automatic_work=False)
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)
        rpc = patch.object(self.flow.transfers, 'rpc', side_effect=AssertionError('native RPC used'))
        rpc.start(); self.addCleanup(rpc.stop)
        self.port = self.httpd.server_address[1]
        self.fingerprint = chat.parse_menu(MENU)['fingerprint']

    def close_server(self):
        self.httpd.shutdown()
        self.thread.join(2)
        self.httpd.server_close()

    def source(self):
        return {'host': HOST['name'], **self.row}

    def ref(self):
        return {key: self.source()[key] for key in ('host', 'agent', 'home', 'id', 'sessionId')}

    def switch_session(self, session_id):
        self.row['sessionId'] = session_id
        self.board.poll(HOST)
        self.terms.rows = [{'id': TERMINAL_ID, 'alive': True, 'closed': False, 'nativeSource': self.source()}]

    def restart_chat(self):
        self.httpd.chat = chat.Chat(self.board, self.flow, self.root)

    def auth(self):
        return {'Authorization': 'Bearer fixture-http-token', 'X-CSRF-Token': self.httpd.csrf}

    def post(self, action='status', *, headers=None, request_id=RID, **changes):
        body = {'source': self.ref(), 'action': action, 'requestId': request_id}
        if action == 'answer':
            body.update(fingerprint=self.fingerprint, number=1)
        body.update(changes)
        connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            connection.request('POST', '/api/chat/prompt', json.dumps(body),
                {'Content-Type': 'application/json', **(self.auth() if headers is None else headers)})
            response = connection.getresponse()
            raw = response.read()
            body = json.loads(raw) if response.getheader('Content-Type', '').startswith('application/json') else {'body': raw.decode('utf-8')}
            return response.status, body
        finally:
            connection.close()

    def test_status_keeps_existing_authentication_csrf_origin_and_host_guards(self):
        ledger = self.httpd.chat.prompt_receipts
        with patch.object(ledger, 'lookup', wraps=ledger.lookup) as lookup:
            self.assertEqual(self.post(headers={})[0], 401)
            self.assertEqual(self.post(headers={'Authorization': 'Bearer fixture-http-token'})[0], 403)
            self.assertEqual(self.post(headers={**self.auth(), 'X-CSRF-Token': 'old-server-token'})[0], 403)
            self.assertEqual(self.post(headers={**self.auth(), 'Origin': 'https://evil.invalid'})[0], 403)
            self.assertEqual(self.post(headers={**self.auth(), 'Host': 'evil.invalid'})[0], 421)
            lookup.assert_not_called()
            code, result = self.post()
            self.assertEqual((code, result['status']), (200, 'not_found'))
            lookup.assert_called_once()
        self.assertEqual(self.terms.keys, [])
        self.assertEqual(self.terms.captures, [])

    def test_text_posts_once_and_returns_the_next_question_from_claude_captures(self):
        text = ASK_CAPTURE['text']
        self.fingerprint = chat.parse_menu(ask_screen('before'))['fingerprint']
        self.terms.screens = [ask_screen(name) for name in ('before', 'focused-style', 'filled-style', 'next')]
        code, data = self.post('answer', number=3, text=text)
        self.assertEqual((code, data['status'], data['number']), (200, 'answered', 3))
        self.assertTrue(data['prompt']['question'].endswith('What size?'))
        self.assertEqual(self.terms.pastes, [(TERMINAL_ID, text, False)])
        self.assertEqual(self.terms.keys, [(TERMINAL_ID, ['Down', 'Down']), (TERMINAL_ID, ['Enter'])])
        self.assertNotIn(text, json.dumps(data, ensure_ascii=False))
        self.restart_chat()
        self.assertEqual(self.post('answer', number=3, text=text)[1]['status'], 'answered')
        self.assertEqual(self.post()[1]['status'], 'answered')
        for payload in ({'text': text + '!'}, {}):
            code, data = self.post('answer', number=3, **payload)
            self.assertEqual((code, data['code']), (409, 'prompt_request_conflict'))
        self.assertEqual(len(self.terms.pastes), 1)
        self.assertEqual(len(self.terms.keys), 2)
        receipt_files = list((self.root / 'prompt-receipts').iterdir())
        self.assertTrue(receipt_files)
        for path in receipt_files:
            self.assertNotIn(text.encode(), path.read_bytes())

    def test_text_can_be_retried_when_the_field_is_not_ready(self):
        for platform, before, focused, filled, text in (
                ('mac', *(ask_screen(name) for name in ('before', 'focused-style', 'filled-style')),
                 ASK_CAPTURE['text']),
                ('windows', WINDOWS_ASK_BEFORE, WINDOWS_ASK_FOCUSED, WINDOWS_ASK_FILLED, WINDOWS_ASK_TEXT)):
            with self.subTest(platform=platform):
                self.fingerprint = chat.parse_menu(chat.SGR.sub('', before))['fingerprint']
                request_id = f'fixture-not-ready-{platform}'
                self.terms.screens = [before, chat.SGR.sub('', focused)]
                self.terms.keys.clear()
                self.terms.pastes.clear()
                code, data = self.post('answer', request_id=request_id, number=3, text=text)
                self.assertEqual((code, data.get('code')), (409, 'prompt_changed'))
                self.assertIn('답을 보내지 않았습니다.', data['error'])
                self.assertEqual(self.terms.keys, [(TERMINAL_ID, ['Down', 'Down'])])
                self.assertEqual(self.terms.pastes, [])
                self.assertEqual(self.post(request_id=request_id)[1]['status'], 'not_found')

                self.terms.screens = [before, focused, filled, ask_screen('next')]
                code, retry = self.post('answer', request_id=f'{request_id}-retry', number=3, text=text)
                self.assertEqual((code, retry['status']), (200, 'answered'))
                self.assertEqual(self.terms.pastes, [(TERMINAL_ID, text, False)])
                self.assertEqual(self.terms.keys[-1], (TERMINAL_ID, ['Enter']))

    def test_text_failure_respects_the_paste_boundary(self):
        text = ASK_CAPTURE['text']
        before, focused, filled = (ask_screen(name) for name in ('before', 'focused-style', 'filled-style'))
        self.fingerprint = chat.parse_menu(before)['fingerprint']
        cases = (
            ('capture', 2, RuntimeError('fixture capture failed'), True),
            ('paste', 1, InputNotSent('fixture paste not sent'), True),
            ('paste', 1, RuntimeError('fixture paste outcome unknown'), False),
            ('send_keys', 2, InputNotSent('fixture Enter not sent'), False),
            ('capture', 4, RuntimeError('fixture confirmation failed'), False),
        )
        for index, (method, fail_on, error, refused) in enumerate(cases):
            with self.subTest(method=method, fail_on=fail_on, error=error):
                request_id = f'fixture-boundary-{index}'
                self.terms.pastes.clear()
                self.terms.keys.clear()
                self.terms.screens = [before, focused, filled]
                original = getattr(self.terms, method)
                with patch.object(self.terms, method) as action:
                    def fail_at_stage(*args, **kwargs):
                        if action.call_count == fail_on:
                            raise error
                        return original(*args, **kwargs)

                    action.side_effect = fail_at_stage
                    code, result = self.post('answer', request_id=request_id, number=3, text=text)
                    self.assertEqual(action.call_count, fail_on)
                expected = ((409, 'prompt_changed', 'not_found') if refused
                            else (200, 'delivery_unconfirmed', 'unconfirmed'))
                self.assertEqual((code, result.get('code', result.get('reasonCode')),
                                  self.post(request_id=request_id)[1]['status']), expected)
                if refused:
                    self.assertEqual(self.terms.keys, [(TERMINAL_ID, ['Down', 'Down'])])
                    self.assertEqual(self.terms.pastes, [])

    def test_text_stays_unconfirmed_if_cancelling_the_reservation_fails(self):
        before = ask_screen('before')
        self.fingerprint = chat.parse_menu(before)['fingerprint']
        for index, error in enumerate((None, PromptReceiptError())):
            with self.subTest(error=error):
                request_id = f'fixture-cancel-failure-{index}'
                self.terms.screens = [before, ask_screen('next')]
                with patch.object(self.httpd.chat.prompt_receipts, 'cancel_not_sent',
                                  return_value=False, side_effect=error) as cancel:
                    code, result = self.post('answer', request_id=request_id, number=3, text=ASK_CAPTURE['text'])
                cancel.assert_called_once()
                self.assertEqual((code, result['status'], result['reasonCode']),
                                 (200, 'unconfirmed', 'delivery_unconfirmed'))
                self.assertEqual(self.post(request_id=request_id)[1]['reasonCode'], 'delivery_unconfirmed')
        self.assertEqual(self.terms.pastes, [])
        self.assertEqual(self.terms.keys, [(TERMINAL_ID, ['Down', 'Down'])] * 2)

    def test_text_never_submits_if_the_field_or_text_is_not_verified(self):
        text = ASK_CAPTURE['text']
        self.fingerprint = chat.parse_menu(ask_screen('before'))['fingerprint']
        for i, (focused, filled, pastes) in enumerate((
                (ask_screen('next'), ask_screen('filled-style'), 0),
                (chat.SGR.sub('', ask_screen('focused-style')), ask_screen('filled-style'), 0),
                (ask_screen('focused-style'), ask_screen('focused-style'), 1),
                (ask_screen('focused-style'), ask_screen('filled-style').replace('한글', '다른 글'), 1),
                (ask_screen('focused-style'), ask_screen('filled-style').replace(text, text + ' '), 1),
                (ask_screen('focused-style'), ask_screen('filled-style').replace('❯', ' '), 1))):
            with self.subTest(case=i):
                self.terms.pastes.clear()
                self.terms.keys.clear()
                self.terms.screens = [ask_screen('before'), focused, filled]
                request_id = f'fixture-readback-{i:04d}'
                code, data = self.post('answer', request_id=request_id, number=3, text=text)
                self.assertEqual(self.terms.keys, [(TERMINAL_ID, ['Down', 'Down'])])
                self.assertEqual(len(self.terms.pastes), pastes)
                if not pastes:
                    self.assertEqual((code, data.get('code')), (409, 'prompt_changed'))
                    self.assertEqual(self.post(request_id=request_id)[1]['status'], 'not_found')
                    continue
                self.assertEqual((code, data['status'], data['reasonCode']),
                                 (200, 'unconfirmed', 'delivery_unconfirmed'))
                self.assertEqual(self.post(request_id=request_id)[1]['status'], 'unconfirmed')
                self.assertEqual(self.post('answer', request_id=request_id, number=3, text=text)[1]['status'], 'unconfirmed')
                self.assertEqual(len(self.terms.pastes), pastes)

    def test_windows_claude_text_pastes_between_moving_down_and_submitting(self):
        self.fingerprint = chat.parse_menu(chat.SGR.sub('', WINDOWS_ASK_BEFORE))['fingerprint']
        self.terms.screens = [WINDOWS_ASK_BEFORE, WINDOWS_ASK_FOCUSED, WINDOWS_ASK_FILLED, ask_screen('next')]
        with patch.object(self.terms, 'send_keys', wraps=self.terms.send_keys) as keys, \
                patch.object(self.terms, 'paste', wraps=self.terms.paste) as paste:
            interaction = Mock()
            interaction.attach_mock(keys, 'keys')
            interaction.attach_mock(paste, 'paste')
            code, data = self.post('answer', number=3, text=WINDOWS_ASK_TEXT)
        self.assertEqual((code, data['status'], data['reasonCode']), (200, 'answered', 'screen_changed'))
        self.assertEqual(data['prompt']['fingerprint'], chat.parse_menu(ask_screen('next'))['fingerprint'])
        self.assertEqual(interaction.mock_calls, [
            call.keys(TERMINAL_ID, ['Down', 'Down']),
            call.paste(TERMINAL_ID, WINDOWS_ASK_TEXT, submit=False),
            call.keys(TERMINAL_ID, ['Enter']),
        ])

    def test_text_readback_matches_visual_wrapping_on_a_narrow_terminal(self):
        text = ASK_CAPTURE['wrapped-text']
        self.fingerprint = chat.parse_menu(ask_screen('before'))['fingerprint']
        self.terms.screens = [ask_screen(name) for name in ('before', 'focused-style', 'wrapped-style', 'next')]
        code, data = self.post('answer', number=3, text=text)
        self.assertEqual((code, data['status']), (200, 'answered'))
        self.assertEqual(self.terms.pastes, [(TERMINAL_ID, text, False)])
        self.assertEqual(self.terms.keys[-1], (TERMINAL_ID, ['Enter']))

    def test_text_readback_for_both_footers_and_box_drawing_answers(self):
        source_text = ASK_CAPTURE['text']
        for single in (True, False):
            for text, displayed in ((source_text, source_text), ('───', '───'),
                                    ('답변───', '답변───'), ('─' * 48, '─' * 40 + '\n     ' + '─' * 8),
                                    ('───', '──'), ('───', '─── ')):
                with self.subTest(single=single, text=text, displayed=displayed):
                    def screen(name):
                        value = ask_screen(name)
                        if single:
                            value = '\n'.join(line for line in value.split('\n') if '✔ Submit' not in line)
                            value = value.replace('Tab/Arrow keys to navigate', '↑/↓ to navigate')
                        return value.replace(source_text, displayed)

                    self.fingerprint = chat.parse_menu(screen('before'))['fingerprint']
                    self.terms.screens = [screen(name) for name in ('before', 'focused-style', 'filled-style', 'next')]
                    self.terms.pastes.clear()
                    self.terms.keys.clear()
                    request_id = f'fixture-render-{single}-{len(text)}-{len(displayed)}'
                    code, result = self.post('answer', request_id=request_id, number=3, text=text)
                    matches = displayed.replace('\n     ', '') == text
                    expected = 'answered' if matches else 'unconfirmed'
                    self.assertEqual((code, result['status']), (200, expected))
                    self.assertEqual(self.terms.pastes, [(TERMINAL_ID, text, False)])
                    keys = [(TERMINAL_ID, ['Down', 'Down'])]
                    if matches:
                        keys.append((TERMINAL_ID, ['Enter']))
                    self.assertEqual(self.terms.keys, keys)
                    if matches and displayed != source_text:
                        draft = chat.parse_menu(chat.SGR.sub('', screen('filled-style')))
                        self.assertTrue(draft['draft'])
                        self.assertEqual(draft['fingerprint'], self.fingerprint)

    def test_text_validation_refuses_wrong_rows_and_controls_before_input(self):
        text = ASK_CAPTURE['text']
        for illegal in (None, '', ' ', '한글\n답변', '한글\r답변', '한글\x1b', '한글\u2028', '한' * 257):
            with self.subTest(illegal=illegal):
                self.assertEqual(self.post('answer', text=illegal)[0], 400)
        self.assertEqual(self.post('answer', text=text, numbers=[1])[0], 400)
        self.terms.screens = [MENU, ask_screen('before'), ask_screen('before')]
        self.assertEqual(self.post('answer', number=1, text=text)[0], 409)
        self.fingerprint = chat.parse_menu(ask_screen('before'))['fingerprint']
        self.assertEqual(self.post('answer', number=1, text=text)[0], 409)
        self.assertEqual(self.post('answer', number=4, text=text)[0], 409)
        self.assertEqual(self.terms.keys, [])
        self.assertEqual(self.terms.pastes, [])
        self.assertEqual(self.post()[1]['status'], 'not_found')

    def test_offline_status_reads_saved_receipt_without_terminal_attach_input_or_native_rpc(self):
        ledger = self.httpd.chat.prompt_receipts
        ledger.reserve(self.source(), RID, self.fingerprint, 1, self.terms.rows[0])
        ledger.finish(self.source(), RID, self.fingerprint, 1, self.terms.rows[0], status='answered')
        self.restart_chat()
        self.board.state[HOST['name']]['ok'] = False
        with patch.object(self.terms, 'list', side_effect=AssertionError('terminal list used')), \
                patch.object(self.terms, 'capture', side_effect=AssertionError('screen read')), \
                patch.object(self.terms, 'send_keys', side_effect=AssertionError('input sent')), \
                patch.object(self.flow, 'launch', side_effect=AssertionError('terminal attached')), \
                patch.object(self.board, 'poll', side_effect=AssertionError('native collection used')):
            code, result = self.post()
        self.assertEqual((code, result['status'], result['number']), (200, 'answered', 1))

    def test_http_retry_after_chat_restart_returns_receipt_without_replaying_any_old_prompt(self):
        self.terms.screens = [MENU, NEXT_MENU]
        code, first = self.post('answer')
        self.assertEqual((code, first['status']), (200, 'answered'))
        self.assertEqual(first['prompt']['fingerprint'], chat.parse_menu(NEXT_MENU)['fingerprint'])
        self.restart_chat()
        self.terms.rows = []
        with patch.object(self.terms, 'capture', side_effect=AssertionError('past screen replayed')):
            code, replay = self.post('answer')
        self.assertEqual((code, replay['status'], replay['prompt']), (200, 'answered', None))
        self.assertEqual(len(self.terms.keys), 1)

    def test_reused_worker_keeps_each_conversation_receipt_separate_and_never_replays_prompt(self):
        self.terms.screens = [MENU, '> ']
        self.assertEqual(self.post('answer')[1]['status'], 'answered')
        self.switch_session(SESSION_B)
        self.terms.screens = [MENU, MENU]
        self.assertEqual(self.post('answer')[1]['status'], 'unconfirmed')
        captures = len(self.terms.captures)
        for session_id, expected in ((SESSION_A, 'answered'), (SESSION_B, 'unconfirmed')):
            self.switch_session(session_id)
            code, replay = self.post('answer')
            self.assertEqual((code, replay['status'], replay['prompt']), (200, expected, None))
            self.assertEqual(self.post()[1]['status'], expected)
        self.assertEqual(len(self.terms.keys), 2)
        self.assertEqual(len(self.terms.captures), captures)

    def test_post_send_storage_failure_is_unconfirmed_and_the_saved_reservation_survives_restart(self):
        self.terms.screens = [MENU, '> ']
        with patch.object(self.httpd.chat.prompt_receipts, 'finish', side_effect=PromptReceiptError()):
            code, result = self.post('answer')
        self.assertEqual((code, result['status'], result['reasonCode']), (200, 'unconfirmed', 'receipt_write_failed'))
        self.assertNotIn('dispatchState', result)
        self.restart_chat()
        self.terms.rows = []
        code, retry = self.post('answer')
        self.assertEqual((code, retry['status'], retry['prompt']), (200, 'unconfirmed', None))
        self.assertEqual(self.post()[1]['reasonCode'], 'reserved')
        self.assertEqual(len(self.terms.keys), 1)

    def test_http_conflicting_payload_is_409_without_extra_keys_even_after_terminal_disappears(self):
        self.terms.screens = [MENU, '> ']
        self.assertEqual(self.post('answer')[0], 200)
        self.restart_chat()
        self.terms.rows = []
        for changes in ({'number': 2}, {'fingerprint': 'f' * 64}):
            code, result = self.post('answer', **changes)
            self.assertEqual((code, result['code']), (409, 'prompt_request_conflict'))
            self.assertNotIn('dispatchState', result)
        self.assertEqual(len(self.terms.keys), 1)

    def test_changed_terminal_identity_is_refused_without_creating_a_reservation(self):
        for changes in ({'sessionId': SESSION_B}, {'host': 'another-host'}, {'home': '.claude-other'}):
            with self.subTest(changes=changes):
                self.terms.rows = [{'id': TERMINAL_ID, 'alive': True, 'closed': False,
                                    'nativeSource': {**self.source(), **changes}}]
                code, result = self.post('answer')
                self.assertEqual((code, result['code']), (409, 'terminal_required'))
                self.assertEqual(self.post()[1]['status'], 'not_found')
        self.assertEqual(self.terms.keys, [])
        self.assertEqual(self.terms.captures, [])

    def test_same_transcript_in_another_folder_still_checks_the_current_question(self):
        self.terms.rows[0]['nativeSource']['cwd'] = str(self.root / 'worktree')
        self.terms.screens = [NEXT_MENU]
        code, result = self.post('answer')
        self.assertEqual((code, result['code']), (409, 'prompt_changed'))
        self.assertEqual(self.terms.keys, [])
        self.assertEqual(self.httpd.chat.prompt_receipts.lookup(self.source(), RID)['status'], 'not_found')
        self.terms.screens = [MENU, NEXT_MENU]
        code, result = self.post('answer')
        self.assertEqual((code, result['status']), (200, 'answered'))
        self.assertEqual(len(self.terms.keys), 1)

    def test_uncertain_key_transport_exception_never_turns_into_a_safe_resend(self):
        self.terms.screens = [MENU]
        self.terms.keys_error = ValueError('fixture exception after fake delivery')
        code, first = self.post('answer')
        self.assertEqual((code, first['status']), (200, 'unconfirmed'))
        self.restart_chat()
        self.terms.keys_error = None
        code, replay = self.post('answer')
        self.assertEqual((code, replay['status'], replay['prompt']), (200, 'unconfirmed', None))
        self.assertEqual(len(self.terms.keys), 1)


if __name__ == '__main__':
    unittest.main()
