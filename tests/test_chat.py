import base64
from contextlib import closing
import hashlib
import http.client
import json
import os
from pathlib import Path
import secrets
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import time
import unittest
from urllib.parse import quote
from unittest.mock import Mock, patch

import attachments
import chat
import managed_launch
import server
import terminal

SID = '019aaaaa-0000-7000-8000-000000000001'
HOST = {'name':'local','label':'Local','local':True}
REF = {'host':'local','agent':'codex','home':'.codex','id':SID}
CLAUDE_SID = '019bbbbb-0000-7000-8000-000000000002'
CLAUDE_REF = {'host':'local','agent':'claude','home':None,'id':'bg12345678'}
TERMINAL_ID = 'a' * 32
CODEX_TERMINAL_ID = 'c' * 32

# Screens in the shapes Claude Code and Codex draw (wording from their binaries).
CLAUDE_PERMISSION = """\
● 빌드 폴더를 지우겠습니다.

 Bash command

   rm -rf build
   Remove build dir

 Do you want to proceed?
 ❯ 1. Yes
   2. Yes, and don't ask again for rm commands in /work
   3. No, and tell Claude what to do differently (esc)
"""
CLAUDE_BOXED = """\
> 빌드 폴더 정리해줘

╭──────────────────────────────────────────────────────────╮
│ Bash command                                             │
│                                                          │
│   rm -rf build                                           │
│   Remove build dir                                       │
│                                                          │
│ Do you want to proceed?                                  │
│ ❯ 1. Yes                                                 │
│   2. Yes, and don't ask again for rm commands in /work   │
│   3. No, and tell Claude what to do differently (esc)    │
╰──────────────────────────────────────────────────────────╯
"""
CLAUDE_QUESTION = """\
● 질문이 있습니다.

 ☐ 방식

어떤 방식으로 할까요?

❯ 1. 옵션 A
     A 설명
  2. 옵션 B
     B 설명
     둘째 줄 설명
  3. Type something.

Enter to select · Tab/Arrow keys to navigate · Esc to cancel
"""
# Claude Code's AskUserQuestion as drawn (synthetic text): two questions, a rule above "Chat about this".
ASK_SINGLE = """\
────────────────────────────────────────────────────────────
←  ☐ 색  ☐ 과일  ✔ Submit  →

무슨 색?

❯ 1. 빨강
     따뜻함
  2. 파랑
     차가움
  3. Type something.
────────────────────────────────────────────────────────────
  4. Chat about this

Enter to select · Tab/Arrow keys to navigate · Esc to cancel
─────────────────────── 합성 세션 제목 ─
"""
# Its multiSelect question on a narrow screen: a long label wraps, Submit is an unnumbered row.
ASK_MULTI = """\
────────────────────────────────────────────────────────────
←  ☒ 색  ☐ 과일  ✔ Submit  →

어떤 과일들?

❯ 1. [ ] 사과와 배를 섞은 아주 긴 이름의 과일 바구니를 새로
         만들기
         이틀 걸림
  2. [ ] 배
         시원함
  3. [ ] 귤
         새콤함
  4. [ ] Type something
     Submit
────────────────────────────────────────────────────────────
  5. Chat about this

Enter to select · ↑/↓ to navigate · Esc to cancel
─────────────────────── 합성 세션 제목 ─
"""

# The same multiSelect question before the last one: its unnumbered row reads "Next", not "Submit".
ASK_MULTI_NEXT = ASK_MULTI.replace('     Submit', '     Next')


def ask_marked(screen, checked, on_submit=True):
    """ASK_MULTI with these options marked and the cursor on Submit (or kept on option 1)."""
    for number in checked:
        screen = screen.replace('%d. [ ]' % number, '%d. [✔]' % number)
    if checked:
        screen = screen.replace('☐ 과일', '☒ 과일')  # as Claude Code draws the tab once one is marked
    if on_submit:
        screen = screen.replace('❯ 1.', '  1.').replace('     Submit', '❯    Submit').replace('     Next', '❯    Next')
    return screen


# Its last step, drawn shorter than the question before it on a tall screen.
ASK_REVIEW = """\
────────────────────────────────────────────────────────────
←  ☒ 색  ☒ 과일  ✔ Submit  →

Review your answers

 ● 무슨 색?
   → 파랑

❯ 1. Submit answers
  2. Cancel







─────────────────────── 합성 세션 제목 ─
"""
CODEX_APPROVAL = """\
• Ran ls
  └ build

  Would you like to run the following command?

  $ rm -rf build

› 1. Yes, proceed (y)
  2. Yes, and don't ask again for commands that start with `rm` (p)
  3. No, and tell Codex what to do differently (esc)

  Press enter to confirm or esc to cancel
"""
# Codex rust-v0.174.0 request_user_input_{options,options_notes_visible,freeform}.snap
# and approval_overlay__tests__network_exec_prompt.snap, with right padding removed.
CODEX_QUESTION = """\
  Question 1/1 (1 unanswered)
  Choose an option.

  › 1. Option 1           First choice.
    2. Option 2           Second choice.
    3. Option 3           Third choice.
    4. None of the above  Optionally, add details in notes (tab)

  tab to add notes | enter to submit answer | esc to interrupt
"""
CODEX_FREEFORM = """\
  Question 1/1 (1 unanswered)
  Share details.

  › Type your answer (optional)




  enter to submit answer | esc to interrupt
"""
CODEX_NETWORK_APPROVAL = """\
  Do you want to approve network access to "example.com"?

  Reason: network request blocked

› 1. Yes, just this once (y)
  2. Yes, and allow this host for this conversation (a)
  3. Yes, and allow this host in the future (p)
  4. No, and tell Codex what to do differently (esc)

  Press enter to confirm or esc to cancel
"""


def codex_notes(question, field):
    return question.split('  tab to add notes', 1)[0] + (
        f'  › {field}\n\n\n\n\n\n  tab or esc to clear notes | enter to submit answer\n')


# Codex rust-v0.174.0 request_user_input_hidden_options_footer.snap, without right padding.
CODEX_CLIPPED_QUESTION = """\
  Question 1/1 (1 unanswered)
  What would you like to do next?

    2. Run tests      Pick a crate and run its tests.
    3. Review a diff  Summarize or review current changes.
  › 4. Refactor       Tighten structure and remove dead code.

  option 4/5 | tab to add notes | enter to submit answer | esc to interrupt
"""


ANSWER_WITH_LIST = """\
● 다음 단계 후보입니다.

  1. 테스트 추가
  2. 문서 정리
  3. 배포 확인

  원하는 번호를 알려 주세요.

────────────────────────────────────────
>
────────────────────────────────────────
  ? for shortcuts
"""
DEMO_MENU = """\
 검증 질문 #1

 계속 진행할까요?

 ❯ 1. Yes
   2. No

 ↑/↓ 이동 · Enter 선택
"""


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


class MenuParserTest(unittest.TestCase):
    def options(self, menu):
        return [(o['number'], o['label'], o['detail']) for o in menu['options']]

    def test_claude_permission_menu(self):
        menu = chat.parse_menu(CLAUDE_PERMISSION)
        self.assertEqual(menu['question'], '  rm -rf build\n  Remove build dir\n\nDo you want to proceed?')
        self.assertEqual(self.options(menu), [
            (1, 'Yes', ''), (2, "Yes, and don't ask again for rm commands in /work", ''),
            (3, 'No, and tell Claude what to do differently (esc)', '')])
        self.assertEqual(menu['current'], 1)
        self.assertFalse(menu['multi'])
        self.assertEqual(set(menu), {'question', 'options', 'current', 'multi', 'fingerprint'})
        expected = hashlib.sha256(json.dumps(
            [menu['question'], [list(option) for option in self.options(menu)]], ensure_ascii=False).encode()).hexdigest()
        self.assertEqual(menu['fingerprint'], expected)

    def test_box_borders_are_removed_and_the_frame_bounds_the_question(self):
        menu = chat.parse_menu(CLAUDE_BOXED)
        plain = chat.parse_menu(CLAUDE_PERMISSION)
        self.assertEqual(menu['question'], plain['question'])
        self.assertEqual(self.options(menu), self.options(plain))
        self.assertEqual(menu['fingerprint'], plain['fingerprint'])
        self.assertEqual(menu['current'], 1)
        # Only the frame's own rows count: the user's earlier input above it is not the question.
        framed = '> 빌드 폴더 정리해줘\n╭──────────────╮\n│ 계속할까요?  │\n│ ❯ 1. 예      │\n│   2. 아니요  │\n╰──────────────╯\n'
        menu = chat.parse_menu(framed)
        self.assertEqual(menu['question'], '계속할까요?')
        self.assertEqual(self.options(menu), [(1, '예', ''), (2, '아니요', '')])

    def test_claude_question_with_descriptions_and_guidance_below(self):
        menu = chat.parse_menu(CLAUDE_QUESTION)
        # Only the indentation common to every kept row is removed.
        self.assertEqual(menu['question'], ' ☐ 방식\n\n어떤 방식으로 할까요?')
        self.assertEqual(self.options(menu), [(1, '옵션 A', 'A 설명'), (2, '옵션 B', 'B 설명\n둘째 줄 설명'),
                                              (3, 'Type something.', '')])
        self.assertEqual(menu['current'], 1)
        self.assertFalse(menu['multi'])

    def test_codex_approval(self):
        menu = chat.parse_menu(CODEX_APPROVAL)
        self.assertEqual(menu['question'], 'Would you like to run the following command?\n\n$ rm -rf build')
        self.assertEqual([o['label'] for o in menu['options']], [
            'Yes, proceed (y)', "Yes, and don't ask again for commands that start with `rm` (p)",
            'No, and tell Codex what to do differently (esc)'])
        self.assertEqual(menu['current'], 1)
        network = chat.parse_menu(CODEX_NETWORK_APPROVAL)
        self.assertEqual(network['options'][-1]['label'], 'No, and tell Codex what to do differently (esc)')
        self.assertNotIn('textNumber', network)

    def test_codex_question_fingerprint_stays_across_cursor_and_notes_changes(self):
        menu = chat.parse_menu(CODEX_QUESTION)
        moved = CODEX_QUESTION.replace('› 1.', '  1.').replace('  4.', '› 4.')
        focused = chat.parse_menu(codex_notes(moved, '\x1b[2mAdd notes\x1b[0m'), text='다른 안')
        filled = chat.parse_menu(codex_notes(moved, '다른 안'), text='다른 안')
        self.assertEqual((menu['layout'], menu['current'], menu['textNumber']), ('codexQuestion', 1, 4))
        self.assertEqual(self.options(menu)[:2], [(1, 'Option 1', 'First choice.'), (2, 'Option 2', 'Second choice.')])
        self.assertTrue(menu['options'][-1]['extra'])
        self.assertEqual(focused['current'], 4)
        self.assertTrue(focused['textReady'])
        self.assertTrue(filled['textMatches'])
        self.assertTrue(filled['draft'])
        self.assertNotIn('다른 안', json.dumps(filled, ensure_ascii=False))
        self.assertEqual({focused['fingerprint'], filled['fingerprint'], chat.parse_menu(moved)['fingerprint']},
                         {menu['fingerprint']})
        for screen in (CODEX_QUESTION.replace('1/1', '2/2'),
                       CODEX_QUESTION.replace('First choice.', 'Changed description.')):
            self.assertNotEqual(chat.parse_menu(screen)['fingerprint'], menu['fingerprint'])

    def test_codex_freeform_and_unsupported_footers(self):
        menu = chat.parse_menu(CODEX_FREEFORM)
        self.assertEqual((menu['options'], menu['current'], menu['textNumber']), ([], None, 1))
        self.assertIsNone(chat.parse_menu(CODEX_FREEFORM.replace('enter to submit', '⌃j to submit')))
        self.assertIsNone(chat.parse_menu(CODEX_QUESTION + '\n› Ask Codex to do anything\n'))

    def test_codex_clipped_options_use_the_visible_numbers_and_verified_cursor(self):
        screen = CODEX_CLIPPED_QUESTION
        menu = chat.parse_menu(screen)
        self.assertEqual([row['number'] for row in menu['options']], [2, 3, 4])
        self.assertEqual((menu['current'], menu['textNumber'], menu['optionCount']), (4, 4, 5))
        wrapped = screen.replace('option 4/5 | ', 'option 4/5\n  ')
        self.assertEqual(chat.parse_menu(wrapped)['fingerprint'], menu['fingerprint'])
        full_number_range = CODEX_QUESTION.replace('tab to add notes', 'option 1/4 | tab to add notes')
        self.assertEqual(chat.parse_menu(full_number_range)['textNumber'], 1)
        for changed in (screen.replace('option 4/5', 'option 3/5'),
                        screen.replace('option 4/5', 'option 4/3'),
                        screen.replace('3. Review', '1. Review'), screen.replace('› 4.', '  4.')):
            self.assertIsNone(chat.parse_menu(changed))

    def test_codex_paste_matching_ignores_only_breakable_whitespace_at_wraps(self):
        lines = '첫 부분\n    둘째 부분\n    마지막'
        screen = CODEX_FREEFORM.replace('Type your answer (optional)', lines)
        for first, second in ((' ', ' '), ('\u3000', ' '), (' \u3000', '\u2003\u3000')):
            with self.subTest(first=first, second=second):
                text = f'첫 부분{first}둘째 부분{second}마지막'
                self.assertTrue(chat.parse_menu(screen, text=text)['textMatches'])
        for changed in ('첫 부분\u00a0둘째 부분 마지막', '첫 부분\u2007둘째 부분 마지막',
                        '첫 부분\u202f둘째 부분 마지막', '첫\u3000부분 둘째 부분 마지막',
                        '첫 부분 둘째 부분 마지막과 나머지'):
            with self.subTest(changed=changed):
                self.assertNotIn('textMatches', chat.parse_menu(screen, text=changed))

    def test_cursor_position_is_not_part_of_the_fingerprint(self):
        first = chat.parse_menu(CODEX_APPROVAL)
        moved = chat.parse_menu(CODEX_APPROVAL.replace('› 1. Yes', '  1. Yes').replace('  2. Yes', '› 2. Yes'))
        self.assertEqual(moved['current'], 2)
        self.assertEqual(moved['fingerprint'], first['fingerprint'])
        changed = chat.parse_menu(CODEX_APPROVAL.replace('rm -rf build', 'rm -rf dist'))
        self.assertNotEqual(changed['fingerprint'], first['fingerprint'])

    def test_without_exactly_one_cursor_current_is_unknown(self):
        bare = CLAUDE_PERMISSION.replace('❯ 1.', '  1.')
        self.assertIsNone(chat.parse_menu(bare)['current'])
        both = CLAUDE_PERMISSION.replace('   2. Yes,', ' ❯ 2. Yes,')
        self.assertIsNone(chat.parse_menu(both)['current'])

    def test_multi_select_labels(self):
        for mark in ('[ ]', '[x]', '☐', '☒', '◯', '◉'):
            with self.subTest(mark=mark):
                screen = CLAUDE_QUESTION.replace('1. 옵션 A', '1. ' + mark + ' 옵션 A')
                self.assertTrue(chat.parse_menu(screen)['multi'])
        # The "☐ 방식" header above the options is not an option label.
        self.assertFalse(chat.parse_menu(CLAUDE_QUESTION)['multi'])

    def test_ask_user_question_menu_reads_across_its_rule_and_leaves_extra_rows_out(self):
        menu = chat.parse_menu(ASK_SINGLE)
        self.assertEqual(menu['question'], '←  ☐ 색  ☐ 과일  ✔ Submit  →\n\n무슨 색?')
        self.assertEqual(self.options(menu), [(1, '빨강', '따뜻함'), (2, '파랑', '차가움'),
                                              (3, 'Type something.', ''), (4, 'Chat about this', '')])
        self.assertEqual([o['extra'] for o in menu['options']], [False, False, True, True])
        self.assertEqual((menu['current'], menu['multi'], menu['layout'], menu['submit'], menu['onSubmit']),
                         (1, False, 'ask', False, False))
        # Elsewhere a rule still ends a menu.
        self.assertIsNone(chat.parse_menu(ASK_SINGLE.replace('Chat about this', 'Something else')))
        self.assertIsNone(chat.parse_menu(ASK_SINGLE.replace('Type something.', 'Other')
                         .replace('Tab/Arrow keys to navigate', 'Pick one')))
        draft = chat.parse_menu(ASK_SINGLE.replace('Type something.', '작성 중인 답변'))
        self.assertTrue(draft['draft'])
        self.assertEqual(draft['fingerprint'], menu['fingerprint'])
        self.assertEqual(self.options(draft), self.options(menu))

    def test_ask_user_question_multi_select_marks_and_submit_row(self):
        menu = chat.parse_menu(ASK_MULTI)
        self.assertEqual(self.options(menu)[:3], [(1, '사과와 배를 섞은 아주 긴 이름의 과일 바구니를 새로', '만들기\n이틀 걸림'),
                                                  (2, '배', '시원함'), (3, '귤', '새콤함')])
        self.assertEqual([o.get('checked') for o in menu['options']], [False, False, False, False, None])
        self.assertEqual((menu['current'], menu['multi'], menu['submit'], menu['onSubmit']), (1, True, True, False))
        marked = chat.parse_menu(ask_marked(ASK_MULTI, [1, 3]))
        self.assertEqual([o.get('checked') for o in marked['options']], [True, False, True, False, None])
        self.assertEqual((marked['current'], marked['onSubmit']), (None, True))
        # Marks and the cursor are not part of the question: the fingerprint stays while answering.
        self.assertEqual(marked['fingerprint'], menu['fingerprint'])
        # Before the last question the row reads "Next"; it is the same Submit row, never an option's detail.
        first = chat.parse_menu(ASK_MULTI_NEXT)
        self.assertEqual(self.options(first), self.options(menu))
        self.assertEqual((first['current'], first['multi'], first['layout'], first['submit'], first['onSubmit']),
                         (1, True, 'ask', True, False))
        on_next = chat.parse_menu(ask_marked(ASK_MULTI_NEXT, [2]))
        self.assertEqual((on_next['current'], on_next['onSubmit'], on_next['fingerprint']), (None, True, first['fingerprint']))

    def test_ask_user_question_review_step_reads_past_blank_rows(self):
        menu = chat.parse_menu(ASK_REVIEW)
        self.assertEqual(self.options(menu), [(1, 'Submit answers', ''), (2, 'Cancel', '')])
        self.assertEqual(menu['current'], 1)
        self.assertNotIn('layout', menu)

    def test_question_records_are_redacted_and_checked_before_the_web_sees_them(self):
        secret = 'ghp_' + 'a' * 36
        ask = {'status': 'answered', 'questions': [{'header': secret, 'question': '키 ' + secret + '?', 'multiSelect': True,
            'options': [{'label': secret, 'description': secret}], 'answer': secret, 'extra': 'dropped'}], 'more': 1}
        shown = server.scrub_ask(ask)
        self.assertNotIn(secret, json.dumps(shown))
        self.assertEqual(shown['questions'][0]['options'], [{'label': '[redacted]', 'description': '[redacted]'}])
        self.assertEqual(set(shown), {'status', 'questions'})
        self.assertNotIn('extra', shown['questions'][0])
        for bad in (None, {'status': 'other', 'questions': ask['questions']}, {'status': 'open', 'questions': []},
                    {'status': 'open', 'questions': [{'question': 1, 'options': []}]}):
            with self.subTest(bad=bad):
                self.assertIsNone(server.scrub_ask(bad))
        # Every reply that carries transcript rows (state, /api/read) redacts them through scrub_payload.
        rows = server.scrub_payload({'messages': [{'role': 'tool', 'text': 'x', 'ask': ask},
                                                  {'role': 'tool', 'text': 'y', 'ask': {'status': 'open', 'questions': 'x'}}]})
        self.assertEqual(rows['messages'][0]['ask'], shown)
        self.assertIsNone(rows['messages'][1]['ask'])

    def test_answer_lists_and_input_prompts_are_not_menus(self):
        self.assertIsNone(chat.parse_menu(ANSWER_WITH_LIST))
        for prompt in ('> ', '❯ ', '› Ask Codex to do anything'):
            with self.subTest(prompt=prompt):
                screen = '● 후보\n\n  1. 첫째\n  2. 둘째\n\n' + prompt + '\n'
                self.assertIsNone(chat.parse_menu(screen))
        # A cursor-less list followed by more than six lines of answer text.
        far = '  1. 첫째\n  2. 둘째\n' + ''.join('설명 %d\n' % i for i in range(7))
        self.assertIsNone(chat.parse_menu(far))
        for screen in ('', '\n\n', '> ', '❯ 1. Yes\n', '❯ 1. Yes\n  3. No\n', '  2. Yes\n❯ 3. No\n',
                       '❯ 1. Yes\n────\n  2. No\n', '❯ 1. Yes\n설명 없는 줄\n  2. No\n'):
            with self.subTest(screen=screen):
                self.assertIsNone(chat.parse_menu(screen))

    def test_guidance_lines_below_the_menu_are_allowed_within_six_lines(self):
        hints = '\n'.join(['', '안내 1', '안내 2', '안내 3', '안내 4', '안내 5'])
        self.assertIsNotNone(chat.parse_menu(CLAUDE_PERMISSION.rstrip('\n') + '\n' + hints))
        self.assertIsNone(chat.parse_menu(CLAUDE_PERMISSION.rstrip('\n') + '\n' + hints + '\n안내 6'))
        menu = chat.parse_menu(DEMO_MENU)
        self.assertEqual(menu['question'], '검증 질문 #1\n\n계속 진행할까요?')
        self.assertEqual(self.options(menu), [(1, 'Yes', ''), (2, 'No', '')])

    def test_question_is_two_blocks_and_twelve_lines_at_most(self):
        long_block = '\n'.join('줄 %02d' % i for i in range(20))
        screen = '맨 위 블록\n\n' + long_block + '\n\n❯ 1. 예\n  2. 아니요\n'
        question = chat.parse_menu(screen)['question'].split('\n')
        self.assertEqual(question, ['줄 %02d' % i for i in range(8, 20)])
        screen = '셋째\n\n둘째\n\n첫째\n❯ 1. 예\n  2. 아니요\n'
        self.assertEqual(chat.parse_menu(screen)['question'], '둘째\n\n첫째')

    def test_a_screen_rests_only_at_an_empty_prompt_with_no_turn_running(self):
        # As tmux capture-pane -e draws them: Codex's placeholder dim, Claude's grey after its
        # reverse-video cursor cell.
        codex = ('• 수정했습니다.\n\n\x1b[0m› \x1b[2mImplement {feature}\x1b[0m\n\n'
                 '  \x1b[2m100% context left\x1b[0m\n')
        claude = ('● 끝났습니다.\n\n────────────\n❯ \x1b[7mT\x1b[27m\x1b[38;2;153;153;153mry "fix lint errors"\x1b[39m\n'
                  '────────────\n  Opus 5.5 · xhigh\n')
        self.assertTrue(chat.screen_at_rest(codex))
        self.assertTrue(chat.screen_at_rest(claude))
        self.assertTrue(chat.screen_at_rest(codex.replace('\x1b[2m', '\x1b[90m')), 'bright black is grey too')
        self.assertTrue(chat.screen_at_rest(codex.replace('\x1b[2m', '\x1b[38;5;244m')))
        self.assertTrue(chat.screen_at_rest('\x1b[0m› \x1b[0m\n'), 'an empty prompt without a placeholder')
        # Typed and left there: never closed (the draft would be lost).
        self.assertFalse(chat.screen_at_rest(codex.replace('\x1b[2mImplement {feature}', '빌드 고쳐줘')))
        self.assertFalse(chat.screen_at_rest(claude.replace('\x1b[7mT\x1b[27m\x1b[38;2;153;153;153mry "fix lint errors"\x1b[39m',
                                                             '빌드 고쳐줘\x1b[7m \x1b[27m')))
        self.assertFalse(chat.screen_at_rest(codex.replace('\x1b[2m', '\x1b[38;2;230;230;230m')), 'bright text is typed')
        # A turn running, a question or approval, no prompt, nothing on screen.
        self.assertFalse(chat.screen_at_rest('• Working (12s • esc to interrupt)\n\n' + codex))
        self.assertFalse(chat.screen_at_rest('✻ Thinking… (3s · esc to interrupt)\n' + claude))
        self.assertFalse(chat.screen_at_rest('✢ Running… (1m 12s · ↓ 3.4k tokens)\n' + claude), 'a background view')
        self.assertTrue(chat.screen_at_rest('● 토큰 수(tokens)를 셌습니다.\n' + claude), 'a word in the transcript')
        self.assertFalse(chat.screen_at_rest(CLAUDE_PERMISSION))
        self.assertFalse(chat.screen_at_rest('Windows PowerShell\nPS C:\\Users\\example> \n'))
        self.assertFalse(chat.screen_at_rest(''))


class ChatTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.project = self.root / 'project'; self.project.mkdir()
        self.source = {**REF,'cwd':str(self.project),'phase':'idle','title':'Fixture'}
        self.calls = []
        self.board = server.Board([HOST],60,runner=lambda *a:{'codex':[self.source],'claude':[]})
        self.board.poll(HOST)
        class Terms:
            def list(self): return []
        self.flow = server.Workflow(self.board, Terms(), self.root)
        def rpc(host,op,args,timeout):
            self.calls.append((host['name'],op,args))
            if op=='attachment': return attachments.receive(args)
            if args['action']=='read':
                return {'cwd':str(self.project),'phase':'idle','capabilities':{'canSend':True},
                        'messages':[{'role':'assistant','text':'준비 완료'}],
                        'receipts':[{'requestId':args['requestId'],'delivery':'accepted','confirmed':True,'turnId':'t1'}] if args.get('requestId') else []}
            return {'delivery':'accepted','confirmed':True,'acknowledged':True,'turnId':'t1'}
        self.flow.transfers.rpc=rpc
        self.chat=chat.Chat(self.board,self.flow,self.root)
    def tearDown(self): self.temp.cleanup()
    def test_connect_locks_do_not_mix_codex_accounts_or_agents(self):
        lock = self.chat._claude_lock_for(REF)
        self.assertIs(lock, self.chat._claude_lock_for(dict(REF)))
        self.assertIsNot(lock, self.chat._claude_lock_for({**REF, 'home': '.codex-other'}))
        self.assertIsNot(lock, self.chat._claude_lock_for({**REF, 'agent': 'claude'}))
    def test_connect_resumes_only_the_same_codex_account_and_never_sends_input(self):
        self.source['phase'] = 'closed'; self.board.poll(HOST)
        row = {'id': CODEX_TERMINAL_ID, 'nativeSource': dict(self.source), 'alive': True}
        with patch.object(self.chat, 'rpc', side_effect=[
                {'phase': 'closed', 'capabilities': {'canSend': False}},
                {'phase': 'idle', 'capabilities': {'canSend': True}}]) as rpc, \
             patch.object(self.flow, 'plan', return_value={'id': 'reconnect-plan', 'allowed': True}) as plan, \
             patch.object(self.flow, 'launch', return_value={'terminal': row}) as launch:
            result = self.chat.connect({'source': REF, 'requestId': 'connect-0001'})
        self.assertEqual(plan.call_args.args[0], {'source': REF, 'target': {
            'host': 'local', 'agent': 'codex', 'account': 'codex:.codex'}, 'resume': True})
        self.assertEqual(result['terminalId'], CODEX_TERMINAL_ID)
        self.assertTrue(result['connected'])
        self.assertEqual([call.args[1] for call in rpc.call_args_list], ['capabilities', 'capabilities'])
        self.assertEqual(launch.call_count, 1)
        self.assertEqual(self.calls, [])

    def test_connect_reuses_a_ready_codex_runtime_and_refuses_native_blocked_states(self):
        with patch.object(self.chat, 'rpc', return_value={'capabilities': {'canSend': True}}), \
             patch.object(self.flow, 'plan', side_effect=AssertionError('already connected')):
            self.assertTrue(self.chat.connect({'source': REF, 'requestId': 'connect-0001'})['connected'])
        with patch.object(self.chat, 'rpc', return_value={'phase': 'needs_input', 'capabilities': {'canSend': False}}), \
             patch.object(self.flow, 'plan', side_effect=AssertionError('never bypass approval')):
            with self.assertRaises(ValueError): self.chat.connect({'source': REF, 'requestId': 'connect-0002'})

    def test_connect_keeps_resume_policy_and_never_receives_message_content(self):
        with patch.object(self.chat, 'rpc', return_value={'phase': 'closed', 'capabilities': {'canSend': False}}), \
             patch.object(self.flow, 'plan', return_value={'allowed': False, 'reason': '웹보드에서 종료한 세션입니다.'}), \
             patch.object(self.flow, 'launch', side_effect=AssertionError('must not launch')):
            with self.assertRaisesRegex(ValueError, '종료한 세션'):
                self.chat.connect({'source': REF, 'requestId': 'connect-0001'})
        with patch.object(self.chat, 'source', side_effect=AssertionError('validate before resolving')):
            for extra in ({'text': 'do not send'}, {'target': {'host': 'another'}}, {'attachments': ['file']}):
                with self.assertRaises(ValueError):
                    self.chat.connect({'source': REF, 'requestId': 'connect-0001', **extra})

    def test_connect_waits_for_codex_readiness_without_sending_or_relaunching(self):
        row = {'id': CODEX_TERMINAL_ID, 'nativeSource': dict(self.source), 'alive': True}
        with patch.object(self.chat, 'rpc', return_value={'phase': 'closed', 'capabilities': {'canSend': False}}) as rpc, \
             patch.object(self.flow, 'plan', return_value={'id': 'p', 'allowed': True}), \
             patch.object(self.flow, 'launch', return_value={'terminal': row}) as launch, \
             patch.object(chat, 'CLAUDE_READY_SECONDS', 0):
            with self.assertRaisesRegex(ValueError, '아직 입력할 수 없습니다'):
                self.chat.connect({'source': REF, 'requestId': 'connect-0001'})
        self.assertEqual(launch.call_count, 1)
        self.assertTrue(all(call.args[1] == 'capabilities' for call in rpc.call_args_list))
    def test_runtime_metadata_is_explicit_and_independent_of_readonly(self):
        for readonly, known in ((False, True), (True, False)):
            with self.subTest(readonly=readonly), patch.object(self.chat, 'rpc', return_value={
                    'phase': 'working' if known else 'unknown', 'messages': [],
                    'readOnly': readonly, 'runtimeKnown': known, 'runtimeReason': '합성 관측 이유'}):
                self.chat.cache.clear()
                result = self.chat.state({'source': REF})
            self.assertIs(result['runtimeKnown'], known)
            self.assertEqual(result['runtimeReason'], '합성 관측 이유')
        with patch.object(self.chat, 'rpc', return_value={'phase': 'idle', 'messages': []}):
            self.chat.cache.clear()
            result = self.chat.state({'source': REF})
            self.assertTrue(result['runtimeKnown'])
            self.assertEqual(result['runtimeObservation']['evidence'], 'project_app_server')

    def test_runtime_read_failure_reason_code_survives_the_saved_conversation_fallback(self):
        with patch.object(self.chat, 'rpc', return_value={'phase': 'unknown', 'messages': [],
                'readOnly': True, 'runtimeKnown': False, 'runtimeReasonCode': 'server_status_unavailable',
                'runtimeReason': '합성 서버 읽기 실패'}):
            result = self.chat.state({'source': REF})
        self.assertEqual(result['runtimeReasonCode'], 'server_status_unavailable')
        self.assertFalse(result['capability']['supported'])

    def test_stale_read_does_not_carry_confirmed_runtime(self):
        with patch.object(self.chat, 'rpc', return_value={'phase': 'working', 'messages': [], 'runtimeKnown': True}):
            self.chat.state({'source': REF})
        self.board.state['local']['ok'] = False
        result = self.chat.state({'source': REF})
        self.assertTrue(result['stale'])
        self.assertFalse(result['runtimeKnown'])
    def test_offline_app_server_keeps_saved_read_after_runtime_becomes_unknown(self):
        self.source.update(phase='unknown', appServer='off', runtimeKnown=False)
        self.board.poll(HOST)
        with patch.object(self.chat, 'rpc', side_effect=RuntimeError('offline')), \
             patch.object(self.flow, 'resume_preview', return_value={'allowed': False, 'reason': 'offline'}), \
             patch.object(self.board, 'read', return_value={'error': 'app_server_off'}):
            result = self.chat.state({'source': REF})
        self.assertTrue(result['conversationUnavailable'])
        self.assertTrue(result['readOnly'])
        self.assertFalse(result['runtimeKnown'])
        self.assertFalse(result['capability']['supported'])
    def test_upload_bytes_exact_and_bound_to_session(self):
        raw=b'\x00\xfffile\r\n'
        result=self.chat.upload(REF,'한글 파일.bin',raw)['attachment']
        self.assertEqual(Path(result['path']).read_bytes(),raw)
        self.assertEqual(result['sha256'],hashlib.sha256(raw).hexdigest())
        response=self.chat.send({'source':REF,'requestId':'request-0001','text':'확인','attachments':[result['id']]})
        self.assertEqual(response['status'],'accepted')
        self.assertEqual(response['receipt']['turnId'],'t1')
        self.assertEqual(self.calls[-1][2]['attachmentIds'],[result['id']])
        self.board.state['local']['data']['codex'].append({**self.source,'id':SID[:-1]+'2'})
        with self.assertRaises(ValueError):
            self.chat.send({'source':{**REF,'id':SID[:-1]+'2'},'requestId':'request-0002','text':'x','attachments':[result['id']]})
    def test_client_paths_and_hosts_are_not_destinations(self):
        with self.assertRaises(ValueError): self.chat.upload({**REF,'host':'evil'},'file',b'X')
        result=self.chat.upload({**REF,'cwd':'/evil'},'safe.txt',b'X')['attachment']
        self.assertTrue(result['path'].startswith(str(self.project.resolve())))
    def test_a_slow_codex_send_reports_its_host_request_as_one_step(self):
        import contextlib, io
        ticks = iter(range(1000))
        self.chat.clock = lambda: next(ticks) * 1.5
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.chat.send({'source':REF,'requestId':'request-0001','text':'개인 메시지'})
        lines = [line for line in err.getvalue().splitlines() if ': 느린 전송 ' in line]
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].endswith(' codex 4.50s prepare=1.50 send=1.50 rest=1.50'), lines[0])
    def test_cwd_drift_blocks_upload(self):
        self.source['cwd']='/changed'
        self.board.poll(HOST)
        with self.assertRaises(ValueError): self.chat.upload(REF,'file',b'X')
    def test_send_with_reviewed_folder_rejects_a_changed_folder_before_rpc(self):
        with self.assertRaises(chat.SendRejected):
            self.chat.send({'source': {**REF, 'cwd': '/wrong'}, 'requestId': 'request-0001', 'text': 'hello'})
        self.assertEqual(self.calls, [])
        self.assertEqual(self.chat.send({'source': {**REF, 'cwd': str(self.project)}, 'requestId': 'request-0002', 'text': 'hello'})['status'], 'accepted')
    def test_transport_failure_is_unknown_not_retry(self):
        self.flow.transfers.rpc=lambda *a,**k: (_ for _ in ()).throw(RuntimeError('timeout'))
        result=self.chat.send({'source':REF,'requestId':'request-0001','text':'hello'})
        self.assertEqual(result['status'],'unknown')
    def test_helper_refusal_is_a_known_pre_send_rejection(self):
        import transfer
        refusal=transfer.WorkerError('실제 세션의 작업 폴더가 변경되었습니다. 목록을 다시 읽어 주세요.')
        self.flow.transfers.rpc=lambda *a,**k: (_ for _ in ()).throw(refusal)
        with self.assertRaises(chat.SendRejected) as caught:
            self.chat.send({'source':REF,'requestId':'request-0001','text':'hello'})
        self.assertEqual(caught.exception.status,409)
        self.assertIn('작업 폴더가 변경', str(caught.exception))
    def test_attachment_receipt_survives_transport_unknown_without_claiming_delivery(self):
        uploaded=self.chat.upload(REF,'fixture.txt',b'fixture')['attachment']
        self.flow.transfers.rpc=lambda *a,**k: (_ for _ in ()).throw(RuntimeError('timeout'))
        result=self.chat.send({'source':REF,'requestId':'request-0001','text':'hello','attachments':[uploaded['id']]})
        receipt=result['receipt']
        self.assertEqual(receipt['status'],'unknown')
        self.assertFalse(receipt['confirmed'])
        self.assertFalse(receipt['readbackConfirmed'])
        self.assertFalse(receipt['acknowledged'])
        self.assertEqual(receipt['attachments'][0]['name'],'fixture.txt')
        self.assertNotIn('path',receipt['attachments'][0])
        self.assertNotIn('sha256',receipt['attachments'][0])
    def test_receipt_preserves_acknowledged_and_readback_separately(self):
        receipt=self.chat.receipt({'delivery':'accepted','confirmed':True,'acknowledged':True,'readbackConfirmed':False,
                                   'queueId':'legacy-worker-field'},'request-0001')
        self.assertTrue(receipt['acknowledged'])
        self.assertFalse(receipt['readbackConfirmed'])
        self.assertEqual(receipt['status'],'accepted')
        self.assertEqual(set(receipt),{'requestId','status','confirmed','readbackConfirmed','currentSnapshotConfirmed',
                                       'acknowledged','turnId','reason','attachments'})
        self.assertEqual(self.chat.receipt({'delivery':'rejected'},'request-0001')['status'],'failed')
        # A Claude send that attached its board terminal names it, for the screen's terminal list.
        self.assertEqual(self.chat.receipt({'delivery':'accepted','terminalId':TERMINAL_ID},'request-0001')['terminalId'],TERMINAL_ID)
    def test_receipt_exposes_only_a_confirmed_allowlisted_native_failure_code(self):
        result = {'delivery': 'failed', 'confirmed': True, 'failureCode': 'server_overloaded'}
        self.assertEqual(self.chat.receipt(result, 'request-0001')['failureCode'], 'server_overloaded')
        self.assertNotIn('failureCode', self.chat.receipt({**result, 'failureCode': 'private diagnostic'}, 'request-0001'))
        self.assertNotIn('failureCode', self.chat.receipt({**result, 'confirmed': False}, 'request-0001'))
        self.assertNotIn('failureCode', self.chat.receipt({**result, 'delivery': 'completed'}, 'request-0001'))

    def test_batch_receipts_use_one_read_and_plain_cache_hits_show_no_receipts(self):
        def rpc(host,op,args,timeout):
            self.calls.append((host['name'],op,args))
            return {'messages':[], 'receipts':[{'requestId':identifier,'delivery':'accepted','confirmed':True,
                    'readbackConfirmed':False,'currentSnapshotConfirmed':False} for identifier in args.get('requestIds',[])]}
        self.flow.transfers.rpc=rpc
        ids=['request-0001','request-0002']
        result=self.chat.state({'source':REF,'requestIds':ids})
        self.assertEqual([r['requestId'] for r in result['receipts']],ids)
        self.assertTrue(all(not r['currentSnapshotConfirmed'] for r in result['receipts']))
        self.assertEqual(len(self.calls),1)
        self.assertEqual(self.calls[0][2]['action'],'read')
        # The same read answers a plain view from the cache, without anyone's receipts.
        self.assertEqual(self.chat.state({'source':REF})['receipts'],[])
        self.assertEqual(len(self.calls),1)
        for ids in (['invalid'], ['request-'+str(i) for i in range(21)], None):
            with self.assertRaises(ValueError):self.chat.state({'source':REF,'requestIds':ids})
        self.assertEqual(len(self.calls),1)
    def test_state_accepts_native_ids_without_broadening_web_send_ids(self):
        ids=['native.request:000','n'*128]
        response=self.chat.state({'source':REF,'requestId':ids[0],'requestIds':ids})
        self.assertEqual([r['requestId'] for r in response['receipts']],ids)
        self.assertEqual(self.calls[-1][2]['requestIds'],ids)
        for identifier in ids:
            with self.assertRaises(chat.SendRejected):
                self.chat.send({'source':REF,'requestId':identifier,'text':'fixture'})
        for invalid in ('n'*129,'../outside','/absolute-path'):
            with self.assertRaises(ValueError):
                self.chat.state({'source':REF,'requestIds':[invalid]})
        self.assertEqual(len(self.calls),1)
    def test_state_never_forwards_worker_queue_fields(self):
        # An older worker may still return queue snapshots; the board no longer shows a board-side queue.
        result={'phase':'working','capabilities':{'canSend':True,'canQueue':True,'canSteer':True},
                'messages':[{'role':'user','text':'본문'}],'queue':[{'id':'PRIVATE-QUEUE'}],
                'queuedMessages':[{'queueId':'queue-1','text':'PRIVATE queued body'}],
                'queueState':{'available':True,'complete':True,'total':1,'truncated':False,'reason':'PRIVATE'}}
        self.flow.transfers.rpc=lambda *a,**k:result
        state=self.chat.state({'source':REF,'requestId':'request-0001'})
        self.assertEqual(set(state),{'route','phase','capability','messages','olderOmitted','receipts','maxAttachmentBytes','maxAttachments','requiresNativeTerminal',
                                     'prompt','promptOpenable','workingSince','workingSinceApprox','modelSettings',
                                     'runtimeKnown','runtimeReason','runtimeObservation','lastKnown'})
        self.assertIs(state['olderOmitted'],False)
        self.assertIsNone(state['prompt'])
        self.assertFalse(state['promptOpenable'])
        self.assertEqual(set(state['capability']),{'supported','attachments','reason'})
        self.assertTrue(state['capability']['supported'])
        self.assertNotIn('PRIVATE',json.dumps(state))
        self.assertNotIn('queueId',state['receipts'][0])
        self.assertFalse(hasattr(chat.Chat,'queue_history'))
    def test_state_passes_the_whole_window_and_whether_older_rows_were_left_out(self):
        rows=[{'role':'tool' if i%4 else 'user','text':'합성 %d'%i,'ts':i} for i in range(300)]
        result={'phase':'idle','capabilities':{'canSend':True},'messages':rows,'olderOmitted':True}
        self.flow.transfers.rpc=lambda *a,**k:result
        state=self.chat.state({'source':REF})
        self.assertEqual(len(state['messages']),300)
        self.assertIs(state['olderOmitted'],True)
        for value in (False,None,'yes',1):
            result['olderOmitted']=value; self.chat.cache.clear()
            self.assertIs(self.chat.state({'source':REF})['olderOmitted'],False)
    def test_state_says_since_when_the_agent_works_only_while_it_works(self):
        result={'phase':'working','capabilities':{'canSend':True},'messages':[],'workingSince':1791334800}
        self.flow.transfers.rpc=lambda *a,**k:result
        def read(**changes):
            result.update(changes); self.chat.cache.clear()
            state=self.chat.state({'source':REF})
            return state['workingSince'],state['workingSinceApprox']
        self.assertEqual(read(),(1791334800,False))
        self.assertEqual(read(workingSinceApprox=True),(1791334800,True))
        self.assertEqual(read(phase='needs_input'),(None,False))
        self.assertEqual(read(phase='working',workingSince=True),(None,False))
        self.assertEqual(read(workingSince='1791334800'),(None,False))
        result.pop('workingSince'); self.assertEqual(read(),(None,False))
    def test_message_attachment_names_are_scrubbed_and_raw_native_fields_stay_metadata(self):
        token='ghp_'+'c'*40
        result={'phase':'idle','capabilities':{'canSend':True},'messages':[{'role':'user','text':'owner@example.com 에게',
                'attachments':[{'source':'native','kind':'image','name':token+' 사진.png','id':None}]}]}
        self.flow.transfers.rpc=lambda *a,**k:result
        state=self.chat.state({'source':REF})
        self.assertEqual(state['messages'][0]['attachments'][0]['name'],'[redacted] 사진.png')
        self.assertNotIn(token,json.dumps(state))
        # An email address is not a secret: it stays readable.
        self.assertEqual(state['messages'][0]['text'],'owner@example.com 에게')
    def test_state_is_exact_cached_and_offline_stops(self):
        first=self.chat.state({'source':REF})
        second=self.chat.state({'source':REF})
        self.assertEqual(first['route'],REF)
        self.assertEqual(len(self.calls),1)
        self.board.state['local']['ok']=False
        # A host that went away: the conversation as last read, read-only, with no remote call.
        self.chat.cache.clear()
        stale=self.chat.state({'source':REF,'requestId':'request-0009'})
        self.assertEqual(len(self.calls),1)
        self.assertEqual((stale['stale'],stale['readOnly'],stale['capability']['supported']),(True,True,False))
        self.assertIn('마지막으로 읽은 대화',stale['capability']['reason'])
        self.assertIn('연결되지 않아',stale['capability']['reason'])
        self.assertEqual(stale['messages'],first['messages'])
        self.assertEqual(stale['receipts'][0]['status'],'unknown')
        # Sending still needs the host.
        with self.assertRaises(RuntimeError): self.chat.source(REF)
    def test_a_read_before_the_first_collection_asks_the_host(self):
        # Right after a restart nothing is collected yet: a read still asks the host.
        self.board.state['local']['ok']=False
        self.assertEqual(self.chat.state({'source':REF})['route'],REF)
        self.assertEqual(len(self.calls),1)
        # It cannot be reached and nothing was read before: the read fails as before.
        self.chat.cache.clear()
        self.chat.last_good.clear()
        self.flow.transfers.rpc=lambda *a,**k:(_ for _ in ()).throw(RuntimeError('fixture: unreachable'))
        with self.assertRaises(RuntimeError): self.chat.state({'source':REF})
    def test_stale_read_is_only_for_an_unreachable_host_and_the_same_session(self):
        from transfer import WorkerError
        working={'cwd':str(self.project),'phase':'working','workingSince':1791334800,'capabilities':{'canSend':True},
                 'messages':[{'role':'assistant','text':'진행 중'}]}
        self.flow.transfers.rpc=lambda *a,**k:working
        first=self.chat.state({'source':REF})
        self.assertEqual(first['phase'],'working')
        fail=lambda exc:(lambda *a,**k:(_ for _ in ()).throw(exc))
        # Unreachable: the last read, with nothing of its work or actions carried over.
        self.chat.cache.clear()
        self.flow.transfers.rpc=fail(RuntimeError('fixture: unreachable'))
        stale=self.chat.state({'source':REF})
        self.assertEqual((stale['stale'],stale['phase'],stale['workingSince'],stale['recovery']),(True,'unavailable',None,None))
        self.assertNotIn('action',stale['capability'])
        self.assertEqual(stale['messages'],first['messages'])
        # Reachable but late (its helper's own deadline): the last read too, saying it was late.
        from transfer_native import DEADLINE_EXCEEDED
        self.chat.cache.clear()
        self.flow.transfers.rpc=fail(WorkerError(DEADLINE_EXCEEDED))
        late=self.chat.state({'source':REF})
        self.assertEqual((late['stale'],late['messages']),(True,first['messages']))
        self.assertIn('제때 답하지 않아',late['capability']['reason'])
        # A failure the host reported is shown as it is.
        self.chat.cache.clear()
        self.flow.transfers.rpc=fail(WorkerError('fixture: reported'))
        with self.assertRaises(WorkerError): self.chat.state({'source':REF})
        # The same id in another folder is another conversation: it has no last read.
        self.chat.cache.clear()
        self.flow.transfers.rpc=fail(RuntimeError('fixture: unreachable'))
        moved=self.root/'moved'; moved.mkdir()
        self.source['cwd']=str(moved); self.board.poll(HOST)
        with self.assertRaises(RuntimeError) as caught: self.chat.state({'source':REF})
        self.assertEqual(str(caught.exception),'fixture: unreachable')
    def test_receipt_lookup_answers_plain_reads_from_cache_without_receipts(self):
        receipt=self.chat.state({'source':REF,'requestId':'request-0001'})
        self.assertEqual(receipt['receipts'][0]['requestId'],'request-0001')
        plain=self.chat.state({'source':REF})
        self.assertEqual(plain['receipts'],[])
        self.assertEqual(plain['messages'],receipt['messages'])
        # The cached view itself keeps its receipt for the next request that asks for it.
        self.assertEqual(self.chat.state({'source':REF,'requestId':'request-0001'})['receipts'],receipt['receipts'])
        self.assertEqual(len(self.calls),1)
        self.assertEqual(self.calls[0][2]['requestId'],'request-0001')
        self.chat.cache.clear()
        self.chat.state({'source':REF})
        self.assertEqual([args['action'] for _,_,args in self.calls],['read','read'])
        self.assertNotIn('requestId',self.calls[1][2])
    def test_combined_missing_or_other_request_receipt_remains_unknown(self):
        for result in ({'messages':[]}, {'messages':[],'receipts':[{'requestId':'different-request','delivery':'completed','confirmed':True}]}):
            with self.subTest(result=result):
                calls=[]
                self.chat.cache.clear()
                self.flow.transfers.rpc=lambda *a,**k: calls.append((a,k)) or result
                response=self.chat.state({'source':REF,'requestId':'request-0001'})
                self.assertEqual(response['receipts'][0]['status'],'unknown')
                self.assertFalse(response['receipts'][0]['confirmed'])
                self.assertEqual(len(calls),1)
    def receipt_rpc(self):
        """Codex reads that answer every asked id, numbering the reads."""
        def rpc(host,op,args,timeout):
            self.calls.append((host['name'],op,args))
            if args.get('action')!='read':
                return {'delivery':'accepted','confirmed':True,'acknowledged':True,'turnId':'t1'}
            ids=([args['requestId']] if args.get('requestId') else [])+args.get('requestIds',[])
            return {'cwd':str(self.project),'phase':'idle','capabilities':{'canSend':True},
                    'messages':[{'role':'assistant','text':'read %d'%len(self.calls)}],
                    'receipts':[{'requestId':i,'delivery':'accepted','confirmed':True} for i in dict.fromkeys(ids)]}
        self.flow.transfers.rpc=rpc

    def test_watcher_read_carries_the_receipts_clients_wait_for(self):
        self.receipt_rpc()
        key=chat.Chat.state_key(self.source)
        import events
        self.assertEqual(events.watch_key(chat.Chat.identity(self.source)),key)
        self.chat.state({'source':REF,'requestId':'request-000a','requestIds':['request-000a']})
        self.chat.state({'source':REF,'requestIds':['request-000b']})
        self.assertEqual(self.chat._waiting_ids(key,time.monotonic()),['request-000a','request-000b'])
        self.chat.cache.clear()
        watched=self.chat.state({'source':REF},watching=True)
        # One remote read asks for every waiting id; no single requestId is sent for the watcher.
        self.assertEqual(self.calls[-1][2]['requestIds'],['request-000a','request-000b'])
        self.assertNotIn('requestId',self.calls[-1][2])
        self.assertEqual([r['requestId'] for r in watched['receipts']],['request-000a','request-000b'])
        reads=len(self.calls)
        # A subset is answered from the cache: only the asked receipts, in the asked order.
        both=self.chat.state({'source':REF,'requestId':'request-000b','requestIds':['request-000b','request-000a']})
        self.assertEqual([r['requestId'] for r in both['receipts']],['request-000b','request-000a'])
        self.assertTrue(all(r['status']=='accepted' for r in both['receipts']))
        one=self.chat.state({'source':REF,'requestIds':['request-000a']})
        self.assertEqual([r['requestId'] for r in one['receipts']],['request-000a'])
        self.assertEqual(self.chat.state({'source':REF})['receipts'],[])
        self.assertEqual(one['messages'],watched['messages'])
        self.assertEqual([r['requestId'] for r in watched['receipts']],['request-000a','request-000b'])
        self.assertEqual(len(self.calls),reads)
        # The watcher's own reads never keep an id waiting.
        expiry=dict(self.chat.waiting[key])
        self.chat.state({'source':REF},watching=True)
        self.assertEqual(self.chat.waiting[key],expiry)
        self.assertEqual(len(self.calls),reads)
        # An id outside the cached set is a new remote read, which replaces the cache. It also
        # carries the ids still waited on (asked ids first), so the watcher and other clients share it.
        fresh=self.chat.state({'source':REF,'requestIds':['request-000c']})
        self.assertEqual(len(self.calls),reads+1)
        self.assertEqual(self.calls[-1][2]['requestIds'],['request-000c','request-000b','request-000a'])
        self.assertEqual([r['requestId'] for r in fresh['receipts']],['request-000c'])
        again=self.chat.state({'source':REF,'requestIds':['request-000a']})
        self.assertEqual([r['requestId'] for r in again['receipts']],['request-000a'])
        self.assertEqual(len(self.calls),reads+1)
        # A stale cache is never used, even for a covered subset.
        cached=self.chat.cache[key]
        self.chat.cache[key]=(cached[0]-chat.STATE_CACHE_SECONDS,)+cached[1:]
        self.chat.state({'source':REF,'requestIds':['request-000a']})
        self.assertEqual(len(self.calls),reads+2)

    def test_clients_share_a_read_for_three_seconds_while_the_watcher_reads_again_after_two(self):
        key=chat.Chat.state_key(self.source)
        def age(seconds):
            cached=self.chat.cache[key]
            self.chat.cache[key]=(cached[0]-seconds,)+cached[1:]
        self.chat.state({'source':REF},watching=True)
        reads=len(self.calls)
        age(2.5)
        # A client polling every 3 s takes the watcher's newest read.
        self.chat.state({'source':REF})
        self.assertEqual(len(self.calls),reads)
        # The watcher's own next read (2 s after its last ended) asks the host again.
        self.chat.state({'source':REF},watching=True)
        self.assertEqual(len(self.calls),reads+1)
        age(3.01)
        self.chat.state({'source':REF})
        self.assertEqual(len(self.calls),reads+2)

    def test_waiting_ids_expire_are_bounded_and_only_valid(self):
        key=chat.Chat.state_key(self.source)
        with patch.object(chat,'WAITING_SECONDS',-1):
            self.chat.state({'source':REF,'requestIds':['request-old1']})
        self.assertEqual(self.chat._waiting_ids(key,time.monotonic()),[])
        self.assertNotIn(key,self.chat.waiting)
        for invalid in (['../outside'],['request-'+str(i) for i in range(21)]):
            with self.assertRaises(ValueError):self.chat.state({'source':REF,'requestIds':invalid})
        self.assertNotIn(key,self.chat.waiting)
        ids=['request-%04d'%i for i in range(25)]
        self.chat.state({'source':REF,'requestIds':ids[:20]})
        self.chat.state({'source':REF,'requestIds':ids[20:]})
        # At most the 20 most recently asked ids are kept for one conversation.
        self.assertEqual(self.chat._waiting_ids(key,time.monotonic()),ids[5:])
        self.chat.state({'source':REF,'requestIds':[ids[5]]})
        self.assertEqual(self.chat._waiting_ids(key,time.monotonic())[-1],ids[5])
        self.chat.cache.clear()
        self.chat.state({'source':REF},watching=True)
        self.assertEqual(len(self.calls[-1][2]['requestIds']),20)

    def test_watcher_read_right_after_a_send_answers_the_receipt_read(self):
        self.receipt_rpc()
        self.chat.state({'source':REF})
        self.chat.send({'source':REF,'requestId':'request-0001','text':'hello'})
        sends=len(self.calls)
        # The send dropped the cached view; the watcher's next read carries the new receipt.
        self.chat.state({'source':REF},watching=True)
        self.assertEqual(self.calls[-1][2]['requestIds'],['request-0001'])
        receipt=self.chat.state({'source':REF,'requestId':'request-0001','requestIds':['request-0001']})
        self.assertEqual(receipt['receipts'][0]['requestId'],'request-0001')
        self.assertEqual(receipt['receipts'][0]['status'],'accepted')
        self.assertEqual(len(self.calls),sends+1)
        # Send ids the state route would refuse are never waited on.
        self.chat.send({'source':REF,'requestId':'_request-0002','text':'hello'})
        self.assertNotIn('_request-0002',self.chat.waiting[chat.Chat.state_key(self.source)])

    def test_cwd_change_bypasses_cached_state(self):
        self.chat.state({'source':REF})
        changed=self.root/'changed';changed.mkdir()
        self.source['cwd']=str(changed)
        self.board.poll(HOST)
        self.chat.state({'source':REF})
        self.assertEqual(len(self.calls),2)
        self.assertEqual(self.calls[-1][2]['source']['cwd'],str(changed))
    def test_read_started_before_send_cannot_repopulate_cache(self):
        started,release=threading.Event(),threading.Event()
        original=self.flow.transfers.rpc
        results=[]
        def rpc(host,op,args,timeout):
            if args.get('action')=='read' and not started.is_set():
                started.set()
                if not release.wait(3): raise RuntimeError('fixture read did not release')
                return {'phase':'idle','messages':[{'role':'assistant','text':'before-send'}]}
            result=original(host,op,args,timeout)
            if args.get('action')=='read':
                result['messages']=[{'role':'assistant','text':'after-send'}]
            return result
        self.flow.transfers.rpc=rpc
        worker=threading.Thread(target=lambda:results.append(self.chat.state({'source':REF})))
        worker.start()
        try:
            self.assertTrue(started.wait(3))
            self.chat.send({'source':REF,'requestId':'request-0001','text':'hello'})
        finally:
            release.set();worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertEqual(results[0]['messages'][0]['text'],'before-send')
        fresh=self.chat.state({'source':REF})
        self.assertEqual(fresh['messages'][0]['text'],'after-send')
    def test_older_overlapping_read_cannot_replace_newer_cache(self):
        started,release=threading.Event(),threading.Event()
        results=[]
        def rpc(host,op,args,timeout):
            if not started.is_set():
                started.set()
                if not release.wait(3): raise RuntimeError('fixture read did not release')
                text='older'
            else:
                text='newer'
            return {'phase':'idle','messages':[{'role':'assistant','text':text}]}
        self.flow.transfers.rpc=rpc
        worker=threading.Thread(target=lambda:results.append(self.chat.state({'source':REF})))
        worker.start()
        try:
            self.assertTrue(started.wait(3))
            # Asks for a receipt the first read does not carry, so it reads on its own.
            self.assertEqual(self.chat.state({'source':REF,'requestId':'request-0009'})['messages'][0]['text'],'newer')
        finally:
            release.set();worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertEqual(results[0]['messages'][0]['text'],'older')
        self.assertEqual(self.chat.state({'source':REF})['messages'][0]['text'],'newer')
    def test_selected_terminal_chat_survives_list_eviction_but_is_not_a_send_identity(self):
        ref = {**REF, 'id': SID[:-1] + '3'}
        selected = {**ref, 'cwd': str(self.project)}
        self.flow.terminals.list = lambda: [{'chatSource': selected, 'linkConfidence': 'estimated',
                                            'nativeSource': {**self.source}}]
        self.assertEqual(self.chat.state({'source': ref})['route'], ref)
        self.assertTrue(all(args['action'] == 'read' for _, _, args in self.calls))
        with self.assertRaises(ValueError): self.chat.source(ref, sending=True)
        with self.assertRaises(ValueError): self.chat.state({'source': {**ref, 'home': '.codex-other'}})

    def test_native_terminal_identity_supports_new_destination(self):
        ref={**REF,'id':SID[:-1]+'3'}
        self.flow.terminals.list=lambda:[{'nativeSource':{**ref,'cwd':str(self.project)}}]
        self.assertEqual(self.chat.state({'source':ref})['route'],ref)
        with self.assertRaises(ValueError): self.chat.state({'source':{**ref,'home':'.codex-other'}})
    def test_file_count_text_size_and_missing_attachment(self):
        for fields in ({'attachments':['a'*32]*33},{'text':'x'*32769},{'attachments':['b'*32]}):
            with self.assertRaises(ValueError):
                self.chat.send({'source':REF,'requestId':'request-0001','text':'ok',**fields})

    def test_32_files_cross_the_coordinator_without_losing_receipt_metadata(self):
        files = [self.chat.upload(REF, f'file-{n}.txt', b'fixture')['attachment'] for n in range(32)]
        result = self.chat.send({'source': REF, 'requestId': 'request-32-files', 'text': '확인',
                                 'attachments': [file['id'] for file in files]})
        self.assertEqual(len(result['receipt']['attachments']), 32)
        self.assertEqual(len(self.calls[-1][2]['attachmentIds']), 32)
        self.assertEqual(self.chat.state({'source': REF})['maxAttachments'], 32)

    def codex_terminal(self, metadata=False, **native):
        terms = FakeTerminals()
        source = {**REF, 'cwd': str(self.project), **native}
        row = {'id': CODEX_TERMINAL_ID, 'alive': True, 'closed': False}
        row.update({'metadata': {'nativeSource': source}} if metadata else {'nativeSource': source})
        terms.rows.append(row)
        terms.screen = CODEX_APPROVAL
        self.flow.terminals = terms
        self.chat.cache.clear()
        return terms

    def test_codex_board_terminal_matches_exact_id_and_home(self):
        for metadata in (False, True):
            with self.subTest(metadata=metadata):
                self.codex_terminal(metadata)
                state = self.chat.state({'source': REF})
                self.assertEqual(state['prompt']['agent'], 'codex')
                self.assertEqual(state['prompt']['terminalId'], CODEX_TERMINAL_ID)
                self.assertEqual(state['prompt']['current'], 1)
                self.assertFalse(state['promptOpenable'])
        for native in ({'home': '.codex-other'}, {'home': None}, {'id': SID[:-1] + '9'}, {'host': 'other'},
                       {'agent': 'claude'}):
            with self.subTest(native=native):
                terms = self.codex_terminal(**native)
                state = self.chat.state({'source': REF})
                self.assertIsNone(state['prompt'])
                self.assertFalse(state['promptOpenable'])
                self.assertNotIn('capture', terms.log)
        for change in ({'alive': False}, {'closed': True}):
            with self.subTest(change=change):
                terms = self.codex_terminal()
                terms.rows[0].update(change)
                self.assertIsNone(self.chat.state({'source': REF})['prompt'])
                self.assertNotIn('capture', terms.log)
        same = chat.Chat._same_native
        codex = {'host': 'local', 'agent': 'codex', 'id': SID}
        self.assertTrue(same({**codex, 'home': None}, codex))
        self.assertTrue(same({**codex, 'home': ''}, {**codex, 'home': None}))
        self.assertFalse(same({**codex, 'id': None}, {**codex, 'id': None}))
        self.assertFalse(same({**codex, 'sessionId': SID, 'id': 'other'}, codex))
        # A failing terminal list never breaks the Codex chat view.
        terms = self.codex_terminal()
        terms.list = lambda: (_ for _ in ()).throw(RuntimeError('fixture'))
        state = self.chat.state({'source': REF})
        self.assertIsNone(state['prompt'])
        self.assertTrue(state['capability']['supported'])

    def test_codex_menu_is_answered_through_its_board_terminal(self):
        terms = self.codex_terminal()
        fingerprint = chat.parse_menu(CODEX_APPROVAL)['fingerprint']
        self.assertEqual(self.chat.prompt({'source': REF, 'action': 'open'})['prompt']['fingerprint'], fingerprint)
        terms.screens = [CODEX_APPROVAL, '› Ask Codex to do anything\n']
        with patch.object(chat.time, 'sleep'):
            result = self.chat.prompt({'source': REF, 'action': 'answer', 'fingerprint': fingerprint,
                                       'number': 2, 'requestId': 'answer-0001'})
        self.assertEqual(result['status'], 'answered')
        self.assertIsNone(result['prompt'])
        self.assertEqual(terms.keys, [(CODEX_TERMINAL_ID, ['Down', 'Enter'])])
        # The host chat RPC was never asked to send anything.
        self.assertNotIn('send', [args.get('action') for _, _, args in self.calls])
        self.flow.terminals = FakeTerminals()
        with self.assertRaises(chat.PromptRejected) as caught:
            self.chat.prompt({'source': REF, 'action': 'open'})
        self.assertEqual(caught.exception.code, 'terminal_required')

    def test_codex_question_text_uses_tab_then_verified_paste_and_receipt(self):
        terms = self.codex_terminal()
        terms.screen = CODEX_QUESTION
        menu = self.chat.prompt({'source': REF, 'action': 'open'})['prompt']
        moved = CODEX_QUESTION.replace('› 1.', '  1.').replace('  4.', '› 4.')
        text = '다른 방법으로 진행해 주세요'
        terms.screens = [CODEX_QUESTION, moved, codex_notes(moved, '\x1b[2mAdd notes\x1b[0m'),
                         codex_notes(moved, text), '› Ask Codex to do anything\n']
        payload = {'source': REF, 'action': 'answer', 'fingerprint': menu['fingerprint'],
                   'number': menu['textNumber'], 'requestId': 'answer-codex-01', 'text': text}
        with patch.object(chat.time, 'sleep'):
            result = self.chat.prompt(payload)
        self.assertEqual(result['status'], 'answered')
        self.assertEqual(terms.keys, [(CODEX_TERMINAL_ID, keys) for keys in (['Down'] * 3, ['Tab'], ['Enter'])])
        self.assertEqual(terms.pastes, [(CODEX_TERMINAL_ID, text, False)])
        before = list(terms.log)
        self.assertEqual(self.chat.prompt(payload)['status'], 'answered')
        self.assertEqual(self.chat.prompt({'source': REF, 'action': 'status',
                                           'requestId': payload['requestId']})['status'], 'answered')
        with self.assertRaises(chat.PromptRejected):
            self.chat.prompt({**payload, 'text': '다른 입력'})
        self.assertEqual(terms.log, before)

    def test_codex_freeform_and_notes_without_other_accept_text(self):
        text = '첫 번째 줄에   이어지는 답'
        question = CODEX_QUESTION.replace('    4. None of the above  Optionally, add details in notes (tab)\n', '')
        for i, (screen, focused, filled, keys) in enumerate((
            (CODEX_FREEFORM, CODEX_FREEFORM.replace('Type your answer (optional)',
                '\x1b[2mType your answer (optional)\x1b[0m'),
             CODEX_FREEFORM.replace('Type your answer (optional)', '첫 번째 줄에\n    이어지는 답'), [['Enter']]),
            (question, codex_notes(question, '\x1b[2mAdd notes\x1b[0m'), codex_notes(question, text),
             [['Tab'], ['Enter']]),
        )):
            with self.subTest(i=i), patch.object(chat.time, 'sleep'):
                terms = self.codex_terminal()
                menu = chat.parse_menu(screen)
                terms.screens = [screen, *([screen] if i else []), focused, filled, '› Ready\n']
                result = self.chat.prompt({'source': REF, 'action': 'answer', 'fingerprint': menu['fingerprint'],
                                           'number': 1, 'requestId': f'answer-codex-free-{i}', 'text': text})
                self.assertEqual(result['status'], 'answered')
                self.assertEqual(terms.keys, [(CODEX_TERMINAL_ID, press) for press in keys])
                self.assertEqual(terms.pastes, [(CODEX_TERMINAL_ID, text, False)])

    def test_codex_clipped_question_sends_verified_text_across_changed_option_windows(self):
        shown = CODEX_CLIPPED_QUESTION
        focused = codex_notes(shown.replace('  option 4/5 | ', '  '), '\x1b[2mAdd notes\x1b[0m')
        focused = focused.replace('    2. Run tests      Pick a crate and run its tests.\n', '')
        focused = focused.replace('  tab or esc', '  option 4/5 | tab or esc')
        full = shown.replace('    2. Run tests', '    1. Discuss\n    2. Run tests')
        full = full.replace('  option 4/5 | ', '    5. Ship it\n\n  ')
        narrow = focused.replace('    3. Review a diff  Summarize or review current changes.\n', '')
        left, right = '가' * 62, '나' * 62
        text = f'{left}\u3000{right}'
        filled = narrow.replace('\x1b[2mAdd notes\x1b[0m', f'{left}\n    {right}')
        for i, (initial, editor, after, status, pasted, submitted) in enumerate((
            (shown, focused, '› Ready\n', 'answered', True, True),
            (full, focused, '› Ready\n', 'answered', True, True),
            (shown, focused, filled, 'unconfirmed', True, True),
            (shown, focused.replace('Tighten structure', 'Change structure'), '', 'unconfirmed', False, False),
            (shown, focused.replace('option 4/5', 'option 4/6'), '', 'unconfirmed', False, False),
            (shown, focused.replace('Question 1/1', 'Question 2/2'), '', 'unconfirmed', False, False),
            (shown, focused.replace('  › \x1b[2mAdd notes\x1b[0m\n', ''), '', 'unconfirmed', False, False),
        )):
            with self.subTest(i=i), patch.object(chat.time, 'sleep'):
                terms = self.codex_terminal()
                terms.screen = initial
                menu = self.chat.prompt({'source': REF, 'action': 'open'})['prompt']
                terms.screens = [initial, initial, editor, filled, after]
                payload = {'source': REF, 'action': 'answer', 'fingerprint': menu['fingerprint'],
                           'number': 4, 'requestId': f'answer-codex-clipped-{i}', 'text': text}
                result = self.chat.prompt(payload)
                self.assertEqual(result['status'], status)
                self.assertEqual(terms.pastes, [(CODEX_TERMINAL_ID, text, False)] if pasted else [])
                keys = [['Tab'], ['Enter']] if submitted else [['Tab']]
                self.assertEqual(terms.keys, [(CODEX_TERMINAL_ID, press) for press in keys])
                self.assertEqual(self.chat.prompt(payload)['status'], status)
                self.assertEqual(len(terms.keys), len(keys))

    def test_codex_text_rejects_approval_stale_wrong_option_and_bad_input(self):
        terms = self.codex_terminal()
        terms.screen = CODEX_QUESTION
        question = chat.parse_menu(CODEX_QUESTION)['fingerprint']
        payload = {'source': REF, 'action': 'answer', 'fingerprint': question, 'number': 4,
                   'requestId': 'answer-codex-02', 'text': '직접 입력'}
        for change in ({'number': 2}, {'fingerprint': '0' * 64}, {'text': 'a\nb'},
                       {'text': 'x' * 257}, {'text': ' trailing'}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.chat.prompt({**payload, **change})
        terms.screen = CODEX_NETWORK_APPROVAL
        with self.assertRaises(chat.PromptRejected):
            self.chat.prompt({**payload, 'fingerprint': chat.parse_menu(terms.screen)['fingerprint']})
        self.assertEqual(terms.keys, [])
        self.assertEqual(terms.pastes, [])

    def test_codex_text_never_submits_a_terminal_draft_or_unverified_paste(self):
        text = '직접 입력'
        menu = chat.parse_menu(CODEX_FREEFORM)
        for i, (focused, pasted) in enumerate((
            (CODEX_FREEFORM, False),  # The placeholder words are a typed draft, without dim styling.
            (CODEX_FREEFORM.replace('Type your answer (optional)',
                                    '\x1b[2mType your answer (optional)\x1b[0m'), True),
        )):
            with self.subTest(pasted=pasted), patch.object(chat.time, 'sleep'):
                terms = self.codex_terminal()
                terms.screens = [CODEX_FREEFORM, focused, CODEX_FREEFORM.replace('Type your answer (optional)', '다른 값')]
                payload = {'source': REF, 'action': 'answer', 'fingerprint': menu['fingerprint'],
                           'number': 1, 'requestId': f'answer-codex-draft-{i}', 'text': text}
                self.assertEqual(self.chat.prompt(payload)['status'], 'unconfirmed')
                self.assertEqual(terms.keys, [])
                self.assertEqual(terms.pastes, [(CODEX_TERMINAL_ID, text, False)] if pasted else [])


def wait_for(predicate, timeout=3):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.005)
    raise AssertionError('condition was not reached')


class StateShareTest(unittest.TestCase):
    """One remote conversation read at a time: a reader asking for a subset of the receipts
    of a read in progress, started after the latest send, waits for it instead of reading."""
    setUp = ChatTest.setUp
    tearDown = ChatTest.tearDown
    receipt_rpc = ChatTest.receipt_rpc
    RID = 'request-0001'

    def gated_reads(self, failure=None):
        """Codex reads that wait at a gate; the first one may fail with `failure`."""
        gate, self.started = threading.Event(), []
        self.addCleanup(gate.set)
        self.receipt_rpc()
        answer = self.flow.transfers.rpc
        def rpc(host, op, args, timeout):
            if args.get('action') == 'read':
                self.started.append(args)
                if not gate.wait(5):
                    raise RuntimeError('fixture gate was not opened')
                if failure is not None and len(self.started) == 1:
                    raise failure
            return answer(host, op, args, timeout)
        self.flow.transfers.rpc = rpc
        self.key = chat.Chat.state_key(self.source)
        return gate

    def run_reads(self, *reads):
        """Start each read in its own thread once the previous one has started or joined a read."""
        results, threads = {}, []
        def read(name, data, watching):
            try:
                results[name] = self.chat.state(data, watching=watching)
            except Exception as exc:
                results[name] = exc
        for name, data, watching, ready in reads:
            thread = threading.Thread(target=read, args=(name, data, watching), daemon=True)
            thread.start()
            threads.append(thread)
            wait_for(ready)
        return results, threads

    def joined(self, count):
        return lambda: self.key in self.chat.reads and self.chat.reads[self.key].joined == count

    def finish(self, gate, threads):
        gate.set()
        for thread in threads:
            thread.join(3)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(self.chat.reads, {})

    def share_after_send(self, leader):
        gate = self.gated_reads()
        self.chat.send({'source': REF, 'requestId': self.RID, 'text': 'hello'})
        browser = ('browser', {'source': REF, 'requestId': self.RID, 'requestIds': [self.RID]}, False)
        watcher = ('watcher', {'source': REF}, True)
        first, second = (watcher, browser) if leader == 'watcher' else (browser, watcher)
        results, threads = self.run_reads(first + (lambda: len(self.started) == 1,),
                                          second + (self.joined(1),))
        self.finish(gate, threads)
        # One remote read for the receipt both asked for right after the send.
        self.assertEqual(len(self.started), 1)
        self.assertIn(self.RID, [self.started[0].get('requestId')] + self.started[0].get('requestIds', []))
        self.assertEqual([r['requestId'] for r in results['browser']['receipts']], [self.RID])
        self.assertEqual(results['browser']['receipts'][0]['status'], 'accepted')
        self.assertEqual([r['requestId'] for r in results['watcher']['receipts']], [self.RID])
        self.assertEqual(results['watcher']['messages'], results['browser']['messages'])
        # The shared read is the cached view for the next reader.
        self.assertEqual(self.chat.state({'source': REF, 'requestId': self.RID})['receipts'][0]['status'], 'accepted')
        self.assertEqual(len(self.started), 1)

    def test_watcher_read_right_after_a_send_is_shared_by_the_browser_read(self):
        self.share_after_send('watcher')

    def test_browser_read_right_after_a_send_is_shared_by_the_watcher_read(self):
        self.share_after_send('browser')

    def test_a_read_started_before_a_send_is_not_shared(self):
        gate = self.gated_reads()
        results, threads = self.run_reads(('before', {'source': REF}, False, lambda: len(self.started) == 1))
        self.chat.send({'source': REF, 'requestId': self.RID, 'text': 'hello'})
        more, others = self.run_reads(('after', {'source': REF, 'requestId': self.RID}, False,
                                       lambda: len(self.started) == 2))
        self.finish(gate, threads + others)
        self.assertNotIn('requestIds', self.started[0])
        self.assertEqual(self.started[1]['requestId'], self.RID)
        self.assertEqual([r['requestId'] for r in more['after']['receipts']], [self.RID])
        self.assertEqual(results['before']['receipts'], [])
        # Only the read started after the send is cached.
        self.assertIn(self.RID, self.chat.cache[self.key][4])

    def test_a_read_missing_an_asked_id_starts_one_carrying_every_waiting_id(self):
        gate = self.gated_reads()
        results, threads = self.run_reads(
            ('a', {'source': REF, 'requestIds': ['request-000a']}, False, lambda: len(self.started) == 1),
            ('b', {'source': REF, 'requestIds': ['request-000b']}, False, lambda: len(self.started) == 2),
            # Waits on both ids: the newer read carries them and is shared.
            ('watcher', {'source': REF}, True, self.joined(1)))
        self.finish(gate, threads)
        self.assertEqual(len(self.started), 2)
        self.assertEqual(self.started[1]['requestIds'], ['request-000b', 'request-000a'])
        self.assertEqual([r['requestId'] for r in results['b']['receipts']], ['request-000b'])
        self.assertEqual([r['requestId'] for r in results['watcher']['receipts']], ['request-000a', 'request-000b'])
        self.assertTrue(all(r['status'] == 'accepted' for r in results['watcher']['receipts']))

    def test_a_failed_read_fails_the_readers_waiting_for_it_with_the_same_error(self):
        failure = RuntimeError('기기 연결을 다시 확인한 뒤 메시지를 보내 주세요.')
        gate = self.gated_reads(failure)
        results, threads = self.run_reads(('leader', {'source': REF}, False, lambda: len(self.started) == 1),
                                          ('follower', {'source': REF}, True, self.joined(1)))
        self.finish(gate, threads)
        self.assertIs(results['leader'], failure)
        self.assertIs(results['follower'], failure)
        self.assertEqual(len(self.started), 1)
        # Nothing was cached or left registered: the next read asks the host again.
        self.assertEqual(self.chat.state({'source': REF})['phase'], 'idle')
        self.assertEqual(len(self.started), 2)

    def test_a_waiting_reader_gives_up_after_its_own_timeout(self):
        gate = self.gated_reads()
        results, threads = self.run_reads(('leader', {'source': REF}, False, lambda: len(self.started) == 1))
        with patch.object(chat, 'STATE_SHARE_SECONDS', 0.05):
            with self.assertRaises(RuntimeError) as caught:
                self.chat.state({'source': REF}, watching=True)
        self.assertEqual(str(caught.exception), chat.STATE_UNAVAILABLE)
        self.finish(gate, threads)
        self.assertEqual(len(self.started), 1)
        self.assertEqual(results['leader']['phase'], 'idle')


class ChatHttpTest(ChatTest):
    def test_batch_start_and_profile_start_require_auth_and_csrf(self):
        for path, owner, method in [('/api/batch/start', self.httpd.batch_jobs, 'start'),
                                    ('/api/chat/profile-session', self.chat, 'new_profile_session')]:
            with self.subTest(path=path), patch.object(owner, method, return_value={'ok': True}) as called:
                def request(headers):
                    client = http.client.HTTPConnection('127.0.0.1', self.port, timeout=3)
                    client.request('POST', path, json.dumps({'source': REF}), {'Content-Type': 'application/json', **headers})
                    response = client.getresponse(); response.read(); client.close(); return response.status
                self.assertEqual(request({}), 401)
                self.assertEqual(request({'Authorization': 'Bearer synthetic'}), 403)
                self.assertEqual(request({'Authorization': 'Bearer synthetic', 'X-CSRF-Token': self.httpd.csrf,
                                          'Origin': 'https://evil.example'}), 403)
                called.assert_not_called()
                self.assertEqual(request({'Authorization': 'Bearer synthetic', 'X-CSRF-Token': self.httpd.csrf}), 200)
                called.assert_called_once()
    def test_connect_route_requires_auth_csrf_origin_and_has_no_message_body(self):
        calls = []
        self.chat.connect = lambda data: calls.append(data) or {'connected': True}
        def request(headers):
            client = http.client.HTTPConnection('127.0.0.1', self.port, timeout=3)
            client.request('POST', '/api/chat/connect', json.dumps(payload), {'Content-Type': 'application/json', **headers})
            response = client.getresponse(); response.read(); client.close(); return response.status
        payload = {'source': REF, 'requestId': 'connect-0001'}
        self.assertEqual(request({}), 401)
        auth = {'Authorization': 'Bearer synthetic'}
        self.assertEqual(request(auth), 403)
        auth['X-CSRF-Token'] = self.httpd.csrf
        self.assertEqual(request({**auth, 'Origin': 'https://evil.example'}), 403)
        self.assertEqual(calls, [])
        self.assertEqual(request(auth), 200)
        self.assertEqual(calls, [payload])
    def test_command_route_requires_auth_csrf_origin_and_preserves_authoritative_source(self):
        calls = []
        self.chat.command = lambda data: calls.append(data) or {'status': 'configured'}
        def request(headers, body):
            client = http.client.HTTPConnection('127.0.0.1', self.port, timeout=3)
            client.request('POST', '/api/chat/command', json.dumps(body), {'Content-Type': 'application/json', **headers})
            response = client.getresponse(); response.read(); client.close(); return response.status
        payload = {'source': REF, 'command': 'effort', 'value': 'high', 'requestId': 'control-0001'}
        self.assertEqual(request({}, payload), 401)
        auth = {'Authorization': 'Bearer synthetic'}
        self.assertEqual(request(auth, payload), 403)
        auth['X-CSRF-Token'] = self.httpd.csrf
        self.assertEqual(request({**auth, 'Origin': 'https://evil.example'}, payload), 403)
        self.assertEqual(calls, [])
        self.assertEqual(request(auth, payload), 200)
        self.assertEqual(calls, [payload])
    def setUp(self):
        super().setUp()
        self.httpd=server.make_server('127.0.0.1',0,self.board,'synthetic',terminals=self.flow.terminals,
                                      workflow=self.flow,state_dir=self.root)
        self.httpd.chat=self.chat
        threading.Thread(target=self.httpd.serve_forever,daemon=True).start()
        self.port=self.httpd.server_address[1]
    def tearDown(self):
        self.httpd.shutdown(); self.httpd.server_close();super().tearDown()
    def upload_request(self,headers,content=b'File'):
        c=http.client.HTTPConnection('127.0.0.1',self.port,timeout=3)
        c.request('POST','/api/chat/upload',content,{'Content-Type':'application/octet-stream',
            'X-Chat-Source':quote(json.dumps(REF)), 'X-File-Name':quote('메모.txt'),**headers})
        r=c.getresponse(); body=r.read();c.close();return r.status,body
    def test_binary_endpoint_auth_csrf_origin_and_readback(self):
        self.assertEqual(self.upload_request({})[0],401)
        auth={'Authorization':'Bearer synthetic'}
        self.assertEqual(self.upload_request(auth)[0],403)
        auth['X-CSRF-Token']=self.httpd.csrf
        self.assertEqual(self.upload_request({**auth,'Origin':'https://evil.example'})[0],403)
        code,data=self.upload_request(auth,b'\x00\xffnative file')
        self.assertEqual(code,200)
        self.assertEqual(Path(json.loads(data)['attachment']['path']).read_bytes(),b'\x00\xffnative file')
    def test_binary_endpoint_caps_length_before_read(self):
        auth={'Authorization':'Bearer synthetic','X-CSRF-Token':self.httpd.csrf,
              'Content-Length':str(chat.MAX_FILE+1)}
        self.assertEqual(self.upload_request(auth,b'')[0],400)
    def test_upload_expired_token_and_storage_refusal_remain_distinguishable(self):
        code, body = self.upload_request({'Authorization': 'Bearer synthetic', 'X-CSRF-Token': 'old'})
        self.assertEqual(code, 403)
        self.assertEqual(json.loads(body)['code'], 'csrf_expired')
        with patch.object(self.chat, 'upload', side_effect=ValueError('실제 작업 폴더를 확인하지 못했습니다.')):
            code, body = self.upload_request({'Authorization': 'Bearer synthetic', 'X-CSRF-Token': self.httpd.csrf})
        self.assertEqual(code, 400)
        self.assertIn('작업 폴더', json.loads(body)['error'])
        self.assertNotIn('20MiB', json.loads(body)['error'])
    def post(self, path, body, timeout=5):
        with closing(http.client.HTTPConnection('127.0.0.1', self.port, timeout=timeout)) as conn:
            conn.request('POST', path, json.dumps(body), {'Content-Type': 'application/json',
                         'Authorization': 'Bearer synthetic', 'X-CSRF-Token': self.httpd.csrf})
            response = conn.getresponse()
            return response.status, json.loads(response.read())
    def test_codex_chat_waits_for_a_slow_daemon_and_reports_expiry_before_dispatch(self):
        import collector
        import launch
        import native_chat
        import transfer
        from test_collector import FakeDaemon
        from test_native_chat import FakeClient

        client = FakeClient({'id': SID, 'cwd': str(self.project), 'turns': [], 'status': {'type': 'idle'},
                             'canAcceptDirectInput': True, 'source': 'cli'})
        release = threading.Event()

        class SlowDaemon(FakeDaemon):
            delay = 4

            def answer(self, conn, message):
                method, params = message['method'], message['params']
                if method == 'initialize':
                    return super().answer(conn, message)
                if method == 'thread/read' and not client.thread['turns']:
                    release.wait(self.delay)
                self.send(conn, {'id': message['id'], 'result': client.call(method, params)})

        fixture_parent = Path('/tmp').resolve()
        with tempfile.TemporaryDirectory(dir=fixture_parent) as folder:
            socket_path = Path(folder) / REF['home'] / launch.SOCKET_REL
            socket_path.parent.mkdir(parents=True)
            daemon = SlowDaemon(socket_path)
            transfers = self.flow.transfers
            try:
                env = {**collector.tool_env(), 'HOME': folder}
                with patch.object(collector, 'tool_env', return_value=env), \
                     patch.object(transfers, 'rpc', type(transfers).rpc.__get__(transfers)):
                    status, state = self.post('/api/chat/state', {'source': REF}, timeout=25)
                    self.assertEqual((status, state.get('phase')), (200, 'idle'), state)
                    status, sent = self.post('/api/chat/send', {'source': REF, 'requestId': 'slow-send-01',
                                                               'text': 'fixture'}, timeout=25)
                    self.assertEqual((status, sent.get('status')), (200, 'accepted'), sent)
                    self.assertTrue(sent['receipt']['readbackConfirmed'])

                    client.thread['turns'].clear()
                    client.thread['status'] = {'type': 'idle'}
                    daemon.delay = 15
                    started = time.monotonic()
                    status, refused = self.post('/api/chat/send', {'source': REF, 'requestId': 'slow-send-02',
                                                                  'text': 'fixture'}, timeout=25)
                    self.assertGreaterEqual(time.monotonic() - started, 9.5)
                    self.assertEqual((status, refused.get('dispatchState')), (409, 'not_started'), refused)
                    self.assertIn('Codex 응답이 늦어 메시지를 보내지 않았습니다', refused['error'])
                    self.assertNotIn('timed out', refused['error'])
                    identity = native_chat.native._identity(REF)
                    receipt_key = native_chat._ledger_key(identity, 'slow-send-02')
                    receipt_dir = native_chat.ledger_root(folder) / 'chat-receipts'
                    self.assertEqual(list(receipt_dir.glob(receipt_key + '.*')), [])

                    # Only the worker's first fsync is delayed, after bootstrap has installed it.
                    marker = 'sys.argv=[str(path)];'
                    delayed_fsync = (
                        'original_fsync = os.fsync\n'
                        'def delay_first_fsync(fd):\n'
                        ' os.fsync = original_fsync\n'
                        ' time.sleep(1.5)\n'
                        ' original_fsync(fd)\n'
                        'os.fsync = delay_first_fsync\n'
                    )
                    self.assertIn(marker, transfer.BOOTSTRAP)
                    bootstrap = transfer.BOOTSTRAP.replace(marker, delayed_fsync + marker, 1)
                    send = {'source': REF, 'requestId': 'slow-save-01', 'text': 'fixture'}
                    daemon.delay = 9
                    with patch.object(transfer, 'BOOTSTRAP', bootstrap):
                        status, refused = self.post('/api/chat/send', send, timeout=25)
                    self.assertEqual((status, refused.get('dispatchState')), (409, 'not_started'), refused)
                    self.assertEqual(refused['error'], native_chat.SEND_DEADLINE_EXCEEDED)
                    key = native_chat._ledger_key(identity, send['requestId'])
                    record = json.loads((receipt_dir / (key + '.json')).read_text())
                    self.assertTrue(record['notStarted'])
                    self.assertEqual(record['receipt']['delivery'], 'rejected')

                    # With a fresh budget, replay must still refuse without a second write.
                    daemon.delay = 0
                    self.assertEqual(self.post('/api/chat/send', send), (409, refused))
            finally:
                release.set()
                daemon.close()
        self.assertEqual(sum(method == 'turn/start' for method, _ in client.calls), 1)

    def test_terminal_attachment_input_requires_a_verified_claude_pane_and_deduplicates_submit(self):
        path = '/api/terminal/' + TERMINAL_ID + '/input'
        body = {'requestId': 'attachment-paste-01', 'text': '첨부 파일: "/fixture/file.txt"',
                'claudePasteSubmit': True}
        terms = self.httpd.terminals
        with patch.object(terms, 'paste', create=True, side_effect=terminal.ClaudePaneUnavailable()) as paste, \
                patch.object(terms, 'write', create=True) as raw:
            status, data = self.post(path, body)
            self.assertEqual((status, data['code'], data['dispatchState']),
                             (409, 'claude_pane_unavailable', 'not_started'))
            paste.assert_called_once()
            # The definite refusal released its reservation. The same request can now send once.
            paste.reset_mock(side_effect=True)
            self.assertEqual(self.post(path, body)[0], 200)
            paste.side_effect = terminal.ClaudePaneUnavailable()
            status, data = self.post(path, body)
            self.assertEqual((status, data['delivery'], data['deduplicated']), (200, 'accepted', True))
            self.assertEqual(self.post(path, {**body, 'claudePasteSubmit': False})[0], 400)
            paste.assert_called_once_with(TERMINAL_ID, body['text'], submit=True, require_claude_pane=True)
            raw.assert_not_called()
    def test_prompt_route_answers_and_reports_refusals_with_a_code(self):
        terms=self.codex_terminal()
        fingerprint=chat.parse_menu(CODEX_APPROVAL)['fingerprint']
        answer={'source':REF,'action':'answer','fingerprint':fingerprint,'number':1}
        status,data=self.post('/api/chat/state',{'source':REF})
        self.assertEqual(status,200)
        self.assertEqual(data['prompt']['fingerprint'],fingerprint)
        status,data=self.post('/api/chat/prompt',{**answer,'fingerprint':'f'*64,'requestId':'answer-0001'})
        self.assertEqual((status,data['code']),(409,'prompt_changed'))
        self.assertEqual(data['error'],chat.PROMPT_CHANGED)
        status,data=self.post('/api/chat/prompt',{**answer,'number':True,'requestId':'answer-0001'})
        self.assertEqual(status,400)
        self.assertNotIn('code',data)
        self.assertEqual(terms.keys,[])
        terms.screens=[CODEX_APPROVAL,'']
        with patch.object(chat.time,'sleep'):
            status,data=self.post('/api/chat/prompt',{**answer,'requestId':'answer-0002'})
        self.assertEqual(status,200)
        self.assertEqual((data['status'],data['prompt']),('answered',None))
        self.assertEqual(terms.keys,[(CODEX_TERMINAL_ID,['Enter'])])
        # The terminal scroll route returns the scroll mode instead of a bare ok.
        self.httpd.terminals=terms
        status,data=self.post('/api/terminal/'+CODEX_TERMINAL_ID+'/scroll',{'lines':-3})
        self.assertEqual((status,data),(200,{'ok':True,'mode':'app','position':None}))


class FakeTerminals:
    """Board terminal manager boundary: no tmux, no CLI, only recorded calls."""
    def __init__(self):
        self.rows, self.pastes, self.log, self.keys = [], [], [], []
        self.paste_error = self.keys_error = self.capture_error = None
        self.chunks = [{'after': 0, 'alive': True}]
        self.screen = '> '
        self.screens = []  # captured in order first, then `screen`
    def list(self):
        return [json.loads(json.dumps(row)) for row in self.rows]
    def paste(self, terminal_id, text, submit=True):
        self.log.append('paste')
        self.pastes.append((terminal_id, text, submit))
        if self.paste_error:
            raise self.paste_error
        return {'ok': True}
    def capture(self, terminal_id, styled=False, touch=True):
        self.log.append('capture')
        if self.capture_error:
            raise self.capture_error
        return self.screens.pop(0) if self.screens else self.screen
    def send_keys(self, terminal_id, keys):
        self.log.append('keys')
        if self.keys_error:
            raise self.keys_error
        self.keys.append((terminal_id, list(keys)))
        return {'ok': True}
    def scroll(self, terminal_id, lines):
        return {'ok': True, 'mode': 'app', 'position': None}
    def read(self, terminal_id, after=0, wait=20, epoch=None):
        self.log.append('read')
        time.sleep(min(wait, 0.02))
        return dict(self.chunks.pop(0) if len(self.chunks) > 1 else self.chunks[0])


class ChatClaudeTest(unittest.TestCase):
    """Claude input is typed by the board into its own attached terminal, never by the host RPC."""
    def setUp(self):
        # The check for a message left in the input box waits no real time here.
        submit = patch.object(chat, 'SUBMIT_CHECK_SECONDS', 0); submit.start(); self.addCleanup(submit.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.project = self.root / 'project'; self.project.mkdir()
        # Same shape as collector.claude_row: Claude rows carry no profile home.
        self.row = {'agent': 'claude', 'id': CLAUDE_REF['id'], 'sessionId': CLAUDE_SID, 'kind': 'background',
                    'cwd': str(self.project), 'phase': 'idle', 'title': 'Claude fixture'}
        self.board = server.Board([HOST], 60, runner=lambda *a: {'codex': [], 'claude': [self.row]})
        self.board.poll(HOST)
        self.terms = FakeTerminals()
        self.flow = server.Workflow(self.board, self.terms, self.root)
        self.phase, self.messages, self.calls, self.model_settings = 'idle', [], [], None
        def rpc(host, op, args, timeout):
            self.calls.append((op, args.get('action')))
            if op == 'attachment':
                return attachments.receive(args)
            if args['action'] == 'send':
                raise AssertionError('Claude input must never use the host send RPC')
            if args['action'] == 'capabilities':
                return {'phase': self.phase, 'kind': self.row['kind'], 'cwd': str(self.project)}
            return {'phase': self.phase, 'runtimeKnown': self.phase in ('idle', 'working', 'needs_input', 'done', 'closed'),
                    'cwd': str(self.project), 'messages': list(self.messages),
                    'requiresNativeTerminal': True, **({'modelSettings': dict(self.model_settings)} if self.model_settings else {}),
                    'capabilities': {'canSend': False, 'reason': 'Claude 입력은 보드가 연결한 터미널로 전달합니다.'}}
        self.flow.transfers.rpc = rpc
        self.chat = chat.Chat(self.board, self.flow, self.root)

    def kind(self, value):
        self.row['kind'] = value
        self.board.poll(HOST)

    def terminal(self, **native):
        row = {'id': TERMINAL_ID, 'alive': True, 'closed': False,
               'nativeSource': {'host': 'local', 'agent': 'claude', 'id': CLAUDE_REF['id'], 'home': '.claude',
                                'cwd': str(self.project), 'sessionId': CLAUDE_SID, **native}}
        self.terms.rows.append(row)
        return row

    def records(self):
        folder = self.root / 'chat' / 'claude-sends'
        return sorted(folder.glob('*.json')) if folder.exists() else []

    def control(self, command, value=None, request='control-0001'):
        return self.chat.command({'source': CLAUDE_REF, 'command': command, 'value': value, 'requestId': request})

    def test_state_reads_model_and_menu_without_marking_terminal_used(self):
        self.terminal(kind="background")
        with patch.object(self.terms, "capture", wraps=self.terms.capture) as capture:
            self.chat.state({"source": CLAUDE_REF})
        self.assertGreaterEqual(capture.call_count, 2)
        self.assertTrue(all(c.kwargs.get("touch") is False for c in capture.call_args_list))

    def test_a_reference_to_a_session_sent_to_the_background_reads_and_sends_where_it_continues(self):
        old = '1' + CLAUDE_SID[1:]
        ref = {'host': HOST['name'], 'agent': 'claude', 'id': old, 'home': '.claude', 'sessionId': old}
        with self.assertRaises(ValueError):
            self.chat.state({'source': ref})
        self.terminal(kind='background')
        self.flow.continued = {(HOST['name'], old): {'host': HOST['name'], 'agent': 'claude', 'id': CLAUDE_REF['id'],
                                                     'home': None, 'cwd': str(self.project), 'kind': 'background',
                                                     'sessionId': CLAUDE_SID}}
        self.messages = [{'role': 'assistant', 'text': '이어진 답'}]
        view = self.chat.state({'source': ref})
        # The screen that asked about the earlier session accepts the answer as that session's.
        self.assertEqual(view['route'], ref)
        self.assertEqual(view['continuedIn']['sessionId'], CLAUDE_SID)
        self.assertEqual(view['messages'][0]['text'], '이어진 답')
        self.assertEqual(self.chat.source(ref)[0]['sessionId'], CLAUDE_SID)
        self.assertNotIn('continuedIn', self.chat.state({'source': CLAUDE_REF}))

    def test_workerless_interactive_chat_requires_an_exact_terminal(self):
        self.row.update(id='', kind='interactive', status='idle', runtimeReadToken='a' * 16 + ':1')
        stream = SimpleNamespace(name=HOST['name'], stopping=False)
        self.board.streams[stream.name] = stream
        self.board.apply_live(stream, {'claude': [self.row], 'codex': []})
        ref = {'host': HOST['name'], 'agent': 'claude', 'id': CLAUDE_SID, 'sessionId': CLAUDE_SID}
        terminal = self.terminal(id=CLAUDE_SID, kind='interactive', home=None)
        terminal['linkConfidence'] = 'estimated'
        state = self.state(source=ref)
        self.assertEqual(state['phase'], 'idle')
        self.assertTrue(state['runtimeKnown'])
        self.assertEqual(state['capability']['reason'], chat.CLAUDE_EXTERNAL)
        self.assertEqual(self.rejected(source=ref), chat.CLAUDE_EXTERNAL)
        self.assertEqual(self.terms.pastes, [])

        terminal['linkConfidence'] = 'exact'
        self.terms.screen = '──────────\n❯ \n──────────'
        state = self.state(source=ref)
        self.assertTrue(state['capability']['supported'])
        self.assertEqual(state['terminalConnection'], {'connected': True, 'id': TERMINAL_ID})
        self.messages = [{'role': 'user', 'text': '안녕하세요', 'ts': time.time()}]
        result = self.send(source=ref)
        self.assertTrue(result['receipt']['deliveryVerified'])
        self.assertEqual(self.terms.pastes, [(TERMINAL_ID, '안녕하세요', True)])

    def test_first_prompt_attachment_matches_advertised_support(self):
        self.row.update(kind='interactive', status='idle')
        self.board.poll(HOST)
        self.terminal(id=CLAUDE_SID, kind='interactive', home=None)
        self.terms.screen = '──────────\n❯ \n──────────'

        with patch.object(self.chat, 'rpc', wraps=self.chat.rpc) as rpc:
            state = self.chat.state({'source': CLAUDE_REF})
            self.assertTrue(state['capability']['attachments'])
            uploaded = self.chat.upload(CLAUDE_REF, '첫 파일.txt', b'fixture')

        self.assertEqual(uploaded['attachment']['name'], '첫 파일.txt')
        read_calls = [call for call in rpc.call_args_list if call.args[1] == 'read']
        self.assertEqual(len(read_calls), 2)
        self.assertTrue(read_calls[0].kwargs.get('allowMissingTranscript'))
        self.assertTrue(read_calls[1].kwargs.get('allowMissingTranscript'))

    def test_interactive_new_session_shows_connecting_only_during_exact_link_window(self):
        self.row.update(id='', kind='interactive', status='idle', startedAt=1000,
                        runtimeReadToken='a' * 16 + ':1')
        stream = SimpleNamespace(name=HOST['name'], stopping=False)
        self.board.streams[stream.name] = stream
        self.board.apply_live(stream, {'claude': [self.row], 'codex': []})
        ref = {'host': HOST['name'], 'agent': 'claude', 'id': CLAUDE_SID, 'sessionId': CLAUDE_SID}
        launcher = {'id': TERMINAL_ID, 'host': HOST['name'], 'mode': 'new-session', 'program': 'claude',
                    'createdAt': 999, 'alive': True, 'closed': False}
        self.terms.rows = [launcher]

        with patch.object(chat.time, 'time', return_value=1010):
            state = self.state(source=ref)
        self.assertFalse(state['capability']['supported'])
        self.assertEqual(state['capability']['reason'], chat.CLAUDE_CONNECTING)
        self.assertTrue(state['capability']['connecting'])
        self.assertEqual(self.rejected(source=ref), chat.CLAUDE_EXTERNAL)
        self.assertEqual(self.terms.pastes, [])

        # Exact linkage immediately restores normal input capability.
        self.terminal(id=CLAUDE_SID, kind='interactive', home=None)
        with patch.object(chat.time, 'time', return_value=1010):
            state = self.state(source=ref)
        self.assertTrue(state['capability']['supported'])

        self.terms.rows = [launcher]
        with patch.object(chat.time, 'time', return_value=1121):
            state = self.state(source=ref)
        self.assertEqual(state['capability']['reason'], chat.CLAUDE_EXTERNAL)

        self.terms.rows = [{**launcher, 'host': 'another-host'}]
        with patch.object(chat.time, 'time', return_value=1010):
            state = self.state(source=ref)
        self.assertEqual(state['capability']['reason'], chat.CLAUDE_EXTERNAL)

    def test_interactive_new_session_menu_before_program_refresh_shows_connecting(self):
        self.row.update(id='', kind='interactive', status='idle', startedAt=1000,
                        runtimeReadToken='a' * 16 + ':1')
        stream = SimpleNamespace(name=HOST['name'], stopping=False)
        self.board.streams[stream.name] = stream
        self.board.apply_live(stream, {'claude': [self.row], 'codex': []})
        ref = {'host': HOST['name'], 'agent': 'claude', 'id': CLAUDE_SID, 'sessionId': CLAUDE_SID}
        launcher = {'id': TERMINAL_ID, 'host': HOST['name'], 'mode': 'new-session', 'program': None,
                    'programMenu': True, 'typed': True, 'createdAt': 999, 'alive': True, 'closed': False}
        self.terms.rows = [launcher]

        with patch.object(chat.time, 'time', return_value=1010):
            state = self.state(source=ref)
        self.assertFalse(state['capability']['supported'])
        self.assertEqual(state['capability']['reason'], chat.CLAUDE_CONNECTING)
        self.assertTrue(state['capability']['connecting'])
        self.assertEqual(self.rejected(source=ref), chat.CLAUDE_EXTERNAL)
        self.assertEqual(self.terms.pastes, [])

        # An unrelated launcher program does not claim the new Claude session.
        self.terms.rows = [{**launcher, 'program': 'codex'}]
        with patch.object(chat.time, 'time', return_value=1010):
            state = self.state(source=ref)
        self.assertFalse(state['capability'].get('connecting', False))
        self.assertEqual(state['capability']['reason'], chat.CLAUDE_EXTERNAL)

        # Exact linkage restores normal input capability.
        self.terminal(id=CLAUDE_SID, kind='interactive', home=None)
        with patch.object(chat.time, 'time', return_value=1010):
            state = self.state(source=ref)
        self.assertTrue(state['capability']['supported'])

    def test_interactive_new_session_unread_launcher_shows_connecting_only_if_typed(self):
        self.row.update(id='', kind='interactive', status='idle', startedAt=1015,
                        runtimeReadToken='a' * 16 + ':1')
        stream = SimpleNamespace(name=HOST['name'], stopping=False)
        self.board.streams[stream.name] = stream
        self.board.apply_live(stream, {'claude': [self.row], 'codex': []})
        ref = {'host': HOST['name'], 'agent': 'claude', 'id': CLAUDE_SID, 'sessionId': CLAUDE_SID}
        launcher = {'id': TERMINAL_ID, 'host': HOST['name'], 'mode': 'new-session',
                    'createdAt': 1000, 'alive': True, 'closed': False, 'typed': True}
        self.terms.rows = [launcher]

        with patch.object(chat.time, 'time', return_value=1020):
            state = self.state(source=ref)
        self.assertTrue(state['capability']['connecting'])
        self.assertEqual(state['capability']['reason'], chat.CLAUDE_CONNECTING)

        # A launcher read after Claude started with no menu did not launch this Claude session.
        self.terms.rows = [{**launcher, 'programAt': 1016, 'programMenu': False}]
        with patch.object(chat.time, 'time', return_value=1020):
            state = self.state(source=ref)
        self.assertFalse(state['capability'].get('connecting', False))
        self.assertEqual(state['capability']['reason'], chat.CLAUDE_EXTERNAL)

        self.terms.rows = [{key: value for key, value in launcher.items() if key != 'typed'}]
        with patch.object(chat.time, 'time', return_value=1020):
            state = self.state(source=ref)
        self.assertFalse(state['capability'].get('connecting', False))
        self.assertEqual(state['capability']['reason'], chat.CLAUDE_EXTERNAL)

    def test_new_launcher_proves_its_pane_before_claude_chat_can_paste(self):
        import launcher_programs as lp

        own = {**self.row, 'id': '', 'kind': 'interactive', 'pid': 32}
        outside = {**own, 'id': 'external-worker', 'pid': 52,
                   'sessionId': '019bbbbb-0000-7000-8000-000000000003'}
        self.board.runner = lambda *_: {'claude': [outside, own], 'codex': []}
        self.board.poll(HOST)
        def ref(row):
            return {'host': HOST['name'], 'agent': 'claude', 'id': row['id'] or row['sessionId'],
                    'sessionId': row['sessionId']}

        argv = '/bin/zsh -lic zz'
        outside_tree = [(50, 1, 102, argv), (52, 50, 103, 'claude')]
        owned_tree = [(30, 1, 116, argv), (31, 30, 117, 'python3 router'), (32, 31, 118, 'claude')]
        rpc = self.flow.transfers.rpc
        for name, remote, hold, tree, panes, exact in (
            ('local delayed', False, None, outside_tree + owned_tree, '30\n', True),
            ('remote held', True, 'sh-0123456789abcdef', owned_tree + outside_tree, '30\n', True),
            ('external only', False, None, outside_tree + owned_tree[:2], '30\n', False),
            ('remote no hold', True, None, outside_tree + owned_tree, '30\n', False),
            ('multiple panes', False, None, outside_tree + owned_tree, '30\n50\n', False),
            ('multiple first CLIs', True, 'sh-0123456789abcdef', outside_tree + owned_tree + [
                (33, 31, 118, 'codex')], '30\n', False),
        ):
            with self.subTest(name=name), tempfile.TemporaryDirectory(dir=self.root) as folder:
                host = {**HOST, 'local': not remote}
                meta = {'host': HOST['name'], 'mode': 'new-session', 'createdAt': 100,
                        'linkConfidence': 'estimated',
                        'nativeSource': {**ref(outside), 'home': None, 'kind': 'interactive', 'cwd': str(self.project)}}
                manager = terminal.TerminalManager(state_dir=folder, socket_name='sb-fixture-proof', tmux='/fixture/tmux')
                try:
                    record = {'id': TERMINAL_ID, 'name': 'sb-' + TERMINAL_ID, 'key': 'fixture',
                              'socket': manager.socket_name, 'metadata': meta}
                    item = manager.terminals[TERMINAL_ID] = terminal._Terminal(record, 1024)
                    self.flow.terminals = manager
                    rows = [{'id': TERMINAL_ID, 'createdAt': 100, **({'holdName': hold} if hold else {})}]
                    def transfer(host, op, args, timeout):
                        return lp.launcher_programs(args) if op == 'launcher_programs' else rpc(host, op, args, timeout)
                    def tmux_run(command, **kwargs):
                        if command[0] == '/bin/sh':
                            return subprocess.CompletedProcess(command, 0, '')
                        output = ''.join(f"{hold or record['name']} %{i} {pid} 0 /dev/ttys001 0\n"
                                         for i, pid in enumerate(panes.splitlines()))
                        return subprocess.CompletedProcess(command, 0, output)

                    with patch.object(self.flow.transfers, 'rpc', side_effect=transfer), \
                            patch('launch.new_session', return_value={'argv': argv.split()}), \
                            patch('collector.which', return_value='/fixture/tmux'), \
                            patch.object(lp, 'table', return_value=tree), \
                            patch.object(lp.subprocess, 'run', side_effect=tmux_run) as tmux, \
                            patch.object(manager, 'list', side_effect=lambda: [manager._public(item)]), \
                            patch.object(manager, 'capture', return_value='──────────\n❯ \n──────────'), \
                            patch.object(manager, 'paste', return_value={'ok': True}) as paste:
                        self.flow._describe_host(host, rows)
                        saved = item.record['metadata']
                        self.assertEqual(saved['linkConfidence'], 'exact' if exact else 'estimated')
                        self.assertEqual(saved['nativeSource']['sessionId'], (own if exact else outside)['sessionId'])
                        self.assertFalse(self.state(source=ref(outside))['capability']['supported'])
                        self.assertEqual(self.rejected(source=ref(outside)), chat.CLAUDE_EXTERNAL)
                        paste.assert_not_called()
                        self.assertEqual(saved.get('claudePaneId'), '%0' if exact else None)
                        self.assertEqual(saved.get('claudePanePid'), 32 if exact else None)
                        self.assertEqual(self.state(source=ref(own))['capability']['supported'], exact and not remote)
                        if exact and not remote:
                            self.messages = [{'role': 'user', 'text': '안녕하세요', 'ts': time.time()}]
                            result = self.send(source=ref(own), rid=f'pane-{name.split()[0]}-fixture')
                            self.assertTrue(result['receipt']['deliveryVerified'])
                            paste.assert_called_once_with(TERMINAL_ID, '안녕하세요', submit=True)
                        if remote:
                            self.assertEqual(self.rejected(source=ref(own)), chat.CLAUDE_EXTERNAL)
                            paste.assert_not_called()
                        if remote and not hold:
                            tmux.assert_not_called()
                        else:
                            target = hold if remote else record['name']
                            self.assertTrue(any('=' + target + ':' in call.args[0] for call in tmux.call_args_list))
                finally:
                    manager.close()

    @unittest.skipUnless(shutil.which('tmux'), 'tmux is required')
    def test_claude_chat_and_menu_stay_in_the_verified_pane(self):
        import launcher_programs as lp

        folder = self.root
        socket = 'sb-test-' + secrets.token_hex(5)
        manager = terminal.TerminalManager(state_dir=folder / 'pane-records', socket_name=socket)
        self.addCleanup(manager.close)
        self.flow.terminals = manager
        command = [shutil.which('tmux'), '-L', socket, '-f', '/dev/null']

        def tmux(*args):
            return subprocess.run(command + list(args), capture_output=True, text=True, timeout=5, check=True).stdout

        fixture = folder / 'pane-fixture.py'
        fixture.write_text(
            "import os, sys, tty\n"
            "tty.setraw(0)\n"
            "os.write(1, b'\\x1b[?2004h')\n"
            "with open(sys.argv[1], 'wb', buffering=0) as log:\n"
            "    while True:\n"
            "        data = os.read(0, 4096)\n"
            "        log.write(data)\n"
            "        if b'~off' in data:\n"
            "            os.write(1, b'\\x1b[?2004l')\n"
            "        if b'!' in data:\n"
            "            print(" + repr(CLAUDE_PERMISSION.replace('\n', '\r\n')) + ", end='', flush=True)\n"
        )
        target = '=sb-' + TERMINAL_ID + ':'
        own_log, decoy_log, replacement_log = (folder / name for name in ('own', 'decoy', 'replacement'))
        own, pid = tmux('new-session', '-dP', '-x', '120', '-y', '30', '-F', '#{pane_id} #{pane_pid}',
                        '-s', 'sb-' + TERMINAL_ID, sys.executable, '-u', str(fixture), str(own_log)).split()
        self.addCleanup(tmux, 'kill-server')
        record = {'id': TERMINAL_ID, 'name': 'sb-' + TERMINAL_ID, 'key': 'fixture',
                  'socket': socket, 'metadata': {'host': HOST['name'], 'mode': 'new-session'}}
        manager.terminals[TERMINAL_ID] = terminal._Terminal(record, 1024)
        self.row.update(kind='interactive', pid=int(pid))
        self.board.poll(HOST)
        # Simulate the exact metadata written by the previous version.
        manager.link_native(TERMINAL_ID, self.flow._native_of(HOST['name'], 'claude', self.row))
        self.assertFalse(self.state()['capability']['supported'])
        self.assertEqual(self.rejected(rid='pane-unverified-01'), chat.CLAUDE_EXTERNAL)
        httpd = server.make_server('127.0.0.1', 0, self.board, 'synthetic', terminals=manager,
                                   workflow=self.flow, state_dir=self.root)
        httpd.chat = self.chat
        self.addCleanup(httpd.server_close)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.shutdown)
        rpc, program_of = self.flow.transfers.rpc, lp.program_of

        def post_json(path, payload):
            with closing(http.client.HTTPConnection('127.0.0.1', httpd.server_port, timeout=5)) as client:
                client.request('POST', path, json.dumps(payload),
                               {'Content-Type': 'application/json', 'Authorization': 'Bearer synthetic',
                                'X-CSRF-Token': httpd.csrf})
                response = client.getresponse()
                return response.status, json.loads(response.read())

        def post_terminal(identifier, payload):
            return post_json('/api/terminal/' + identifier + '/input', payload)

        def post_draft(identifier, request, draft, submit):
            return post_terminal(identifier, {'requestId': request, 'text': draft, 'claudePasteSubmit': submit})

        def transfer(host, op, args, timeout):
            return lp.launcher_programs(args) if op == 'launcher_programs' else rpc(host, op, args, timeout)

        def program(argv):
            return {'program': 'claude', 'cwd': None} if str(fixture) in argv else program_of(argv)

        def wait_for(ready):
            for _ in range(100):
                if ready():
                    return
                time.sleep(.02)
            self.fail('tmux fixture did not reach the expected state')

        with patch.object(lp, 'program_of', side_effect=program), \
                patch('launch.new_session', return_value={'argv': ['/bin/zsh', '-lic', 'zz']}), \
                patch.object(self.flow.transfers, 'rpc', side_effect=transfer):
            self.flow._describe_host(HOST, [{'id': TERMINAL_ID, 'createdAt': int(time.time())}])
            saved = json.loads(manager.state_path.read_text())[0]['metadata']
            self.assertEqual((saved['linkConfidence'], saved['claudePaneId'], saved['claudePanePid']),
                             ('exact', own, int(pid)))
            decoy = tmux('split-window', '-hP', '-F', '#{pane_id}', '-t', target,
                         sys.executable, '-u', str(fixture), str(decoy_log)).strip()
            wait_for(lambda: decoy_log.exists() and own_log.exists())
            self.assertEqual(tmux('display-message', '-p', '-t', target, '#{pane_id}').strip(), decoy)
            self.assertTrue(self.state()['capability']['supported'])
            for index, raw in enumerate(('stale draft', '\r', '\x1b[200~stale attachment\x1b[201~')):
                status, rejected = post_terminal(TERMINAL_ID, {'requestId': f'stale-draft-{index}', 'text': raw})
                self.assertEqual((status, rejected['code'], rejected['dispatchState']),
                                 (409, 'claude_pane_unavailable', 'not_started'))
            self.assertEqual((own_log.read_bytes(), decoy_log.read_bytes()), (b'', b''))
            tmux('set-option', '-w', '-t', own, 'synchronize-panes', 'on')
            status, refused = post_json('/api/chat/send', {
                'source': CLAUDE_REF, 'requestId': 'sync-chat-01', 'text': 'synchronized chat'})
            self.assertEqual((status, refused.get('dispatchState')), (409, 'not_started'))
            for submit in (True, False):
                status, refused = post_draft(TERMINAL_ID, f'sync-draft-{submit}', 'synchronized draft', submit)
                self.assertEqual((status, refused.get('dispatchState')), (409, 'not_started'))
            self.assertFalse(self.state()['capability']['supported'])
            self.assertEqual((own_log.read_bytes(), decoy_log.read_bytes()), (b'', b''))
            self.assertEqual(tmux('display-message', '-p', '-t', own, '#{synchronize-panes}').strip(), '1')
            tmux('set-option', '-w', '-t', own, 'synchronize-panes', 'off')
            run_tmux = manager._run

            def synchronize_before_dispatch(command):
                def run(*args, **kwargs):
                    if args[0] == 'if-shell' and command in args[-2]:
                        tmux('set-option', '-p', '-t', own, 'synchronize-panes', 'on')
                    return run_tmux(*args, **kwargs)
                return run

            with patch.object(manager, '_run', side_effect=synchronize_before_dispatch('paste-buffer')):
                status, refused = post_draft(TERMINAL_ID, 'sync-before-paste', 'no input', True)
            self.assertEqual((status, refused['dispatchState']), (409, 'not_started'))
            self.assertEqual((own_log.read_bytes(), decoy_log.read_bytes()), (b'', b''))
            tmux('set-option', '-pu', '-t', own, 'synchronize-panes')
            self.messages = [{'role': 'user', 'text': 'pane fixture', 'ts': time.time()}]
            attachment = self.chat.upload(CLAUDE_REF, 'memo.txt', b'fixture')['attachment']
            self.assertTrue(self.send(text='pane fixture', attachments=[attachment['id']])['receipt']['deliveryVerified'])
            sent = ('\x1b[200~pane fixture\n첨부 파일: ' + attachment['path'] + '\x1b[201~\r').encode()
            wait_for(lambda: own_log.read_bytes().endswith(sent))
            self.assertEqual(decoy_log.read_bytes(), b'')
            self.assertEqual(own_log.read_bytes(), sent)
            # The active decoy is still bracketed. Only the original pane's mode is relevant.
            tmux('send-keys', '-t', own, '-l', '~off')
            wait_for(lambda: tmux('display-message', '-p', '-t', own, '#{bracket_paste_flag}').strip() == '0')
            self.assertEqual(tmux('display-message', '-p', '-t', decoy, '#{bracket_paste_flag}').strip(), '1')
            before = own_log.read_bytes()
            status, refused = post_draft(TERMINAL_ID, 'draft-multiline', 'draft\nAttachment: "/fixture/note.txt"', False)
            self.assertEqual((status, refused['dispatchState']), (409, 'not_started'))
            self.assertIn('여러 줄 붙여넣기', refused['error'])
            self.assertEqual(own_log.read_bytes(), before)
            for submit, draft in ((False, 'draft Attachment: "/fixture/note.txt"'), (True, 'plain draft')):
                self.assertEqual(post_draft(TERMINAL_ID, f'draft-{submit}', draft, submit)[0], 200)
                before += draft.encode() + (b'\r' if submit else b'')
                wait_for(lambda: own_log.read_bytes() == before)
                self.assertEqual(decoy_log.read_bytes(), b'')
            with patch.object(manager, '_run', side_effect=synchronize_before_dispatch('send-keys')):
                status, blocked_submit = post_draft(TERMINAL_ID, 'sync-after-paste', 'only body', True)
            self.assertEqual((status, blocked_submit['dispatchState'], blocked_submit['phase'], blocked_submit['draftPasted']),
                             (409, 'not_started', 'submit', True))
            before += b'only body'
            wait_for(lambda: own_log.read_bytes() == before)
            self.assertEqual(decoy_log.read_bytes(), b'')
            tmux('set-option', '-pu', '-t', own, 'synchronize-panes')
            self.assertEqual(post_draft(TERMINAL_ID, 'sync-after-paste', 'only body', True), (409, blocked_submit))
            tmux('send-keys', '-t', own, '-l', '!')
            wait_for(lambda: 'Do you want to proceed?' in tmux('capture-pane', '-p', '-t', own))
            fingerprint = chat.parse_menu(tmux('capture-pane', '-p', '-t', own))['fingerprint']
            before_menu = own_log.read_bytes()
            tmux('set-option', '-w', '-t', own, 'synchronize-panes', 'on')
            answer = {'action': 'answer', 'source': CLAUDE_REF, 'requestId': 'pane-answer-01',
                      'fingerprint': fingerprint, 'number': 2}
            status, _ = post_json('/api/chat/prompt', answer)
            self.assertEqual(status, 409)
            self.assertEqual((own_log.read_bytes(), decoy_log.read_bytes()), (before_menu, b''))
            tmux('set-option', '-w', '-t', own, 'synchronize-panes', 'off')
            with patch.object(manager, '_run', side_effect=synchronize_before_dispatch('send-keys')):
                status, refused = post_json('/api/chat/prompt', answer)
            self.assertEqual((status, refused['dispatchState']), (409, 'not_started'))
            self.assertEqual((own_log.read_bytes(), decoy_log.read_bytes()), (before_menu, b''))
            tmux('set-option', '-pu', '-t', own, 'synchronize-panes')
            self.assertEqual(post_json('/api/chat/prompt', answer)[0], 200)
            self.assertRegex(own_log.read_bytes(), rb'!\x1b[\[O]B\r$')
            self.assertEqual(decoy_log.read_bytes(), b'')
            self.assertTrue(self.state()['capability']['supported'])

            def replace_before_enter(*args, **kwargs):
                if args[0] == 'if-shell' and 'send-keys' in args[-2]:
                    wait_for(lambda: own_log.read_bytes().endswith(b'paste with no submit'))
                    tmux('respawn-pane', '-k', '-t', own, sys.executable, '-u', str(fixture), str(replacement_log))
                return run_tmux(*args, **kwargs)

            with patch.object(manager, '_run', side_effect=replace_before_enter), \
                    self.assertRaises(terminal.ClaudeSubmitNotStarted):
                manager.paste(TERMINAL_ID, 'paste with no submit')
            wait_for(replacement_log.exists)
            # A warm conversation cache must also report the missing pane.
            self.assertFalse(self.chat.state({'source': CLAUDE_REF})['capability']['supported'])
            self.assertFalse(self.state()['capability']['supported'])
            self.assertEqual(self.rejected(rid='pane-replaced-01'), chat.CLAUDE_EXTERNAL)
            with self.assertRaises(chat.PromptRejected):
                self.answer(2, fingerprint, rid='pane-replaced-02')
            self.assertEqual(decoy_log.read_bytes(), b'')
            self.assertEqual(replacement_log.read_bytes(), b'')
            status, receipt = post_draft(TERMINAL_ID, 'draft-True', 'plain draft', True)
            self.assertEqual((status, receipt['delivery'], receipt['deduplicated']), (200, 'accepted', True))
            self.assertEqual(replacement_log.read_bytes(), b'')
            status, _ = post_terminal(TERMINAL_ID, {'requestId': 'manual-keys', 'text': 'manual', 'directKeys': True})
            self.assertEqual(status, 200)
            wait_for(lambda: decoy_log.read_bytes() == b'manual')
            self.assertEqual(replacement_log.read_bytes(), b'')

            # Replace the process after the last Python check, at each guarded tmux dispatch.
            for action in ('paste-buffer', 'send-keys'):
                with self.subTest(action=action):
                    identifier = secrets.token_hex(16)
                    name = 'sb-' + identifier
                    original, replacement = (folder / (action + suffix) for suffix in ('-own', '-replacement'))
                    pane, pane_pid = tmux('new-session', '-dP', '-F', '#{pane_id} #{pane_pid}', '-s', name,
                                         sys.executable, '-u', str(fixture), str(original)).split()
                    meta = {'host': HOST['name'], 'mode': 'new-session'}
                    manager.terminals[identifier] = terminal._Terminal(
                        {'id': identifier, 'name': name, 'key': action, 'socket': socket, 'metadata': meta}, 1024)
                    manager.link_native(identifier, saved['nativeSource'], claude_pane=(pane, int(pane_pid)))
                    wait_for(original.exists)

                    def replace_before_dispatch(*args, **kwargs):
                        if args[0] == 'if-shell' and action in args[-2]:
                            tmux('respawn-pane', '-k', '-t', pane, sys.executable, '-u', str(fixture), str(replacement))
                        return run_tmux(*args, **kwargs)

                    with patch.object(manager, '_run', side_effect=replace_before_dispatch):
                        if action == 'paste-buffer':
                            status, refused = post_draft(identifier, 'draft-race', 'race payload', False)
                            self.assertEqual((status, refused['code'], refused['dispatchState']),
                                             (409, 'claude_pane_unavailable', 'not_started'))
                        else:
                            with self.assertRaises(terminal.ClaudePaneUnavailable):
                                manager.send_keys(identifier, ['Down', 'Enter'])
                    wait_for(replacement.exists)
                    self.assertEqual(original.read_bytes(), b'')
                    self.assertEqual(replacement.read_bytes(), b'')

            launcher = folder / 'launcher-fixture.py'
            launcher.write_text(
                "import os, pty, signal, subprocess, sys\n"
                "from pathlib import Path\n"
                "os.setpgid(0, 0)\n"
                "signal.signal(signal.SIGTTOU, signal.SIG_IGN)\n"
                "os.tcsetpgrp(0, os.getpgrp())\n"
                "prefix = sys.argv[1]\n"
                "argv = [sys.executable, '-u', " + repr(str(fixture)) + ", prefix + '.child']\n"
                "if prefix.endswith('/separate-tty'):\n"
                "    pid, master = pty.fork()\n"
                "    if not pid:\n"
                "        os.execv(sys.executable, argv)\n"
                "    Path(prefix + '.pid').write_text(str(pid))\n"
                "else:\n"
                "    child = subprocess.Popen(argv)\n"
                "    Path(prefix + '.pid').write_text(str(child.pid))\n"
                "    child.wait()\n"
                "with open(prefix + '.launcher', 'wb', buffering=0) as log:\n"
                "    while True:\n"
                "        log.write(os.read(0, 4096))\n"
            )
            for phase in ('paste', 'menu', 'submit', 'chat-submit', 'separate-tty'):
                with self.subTest(phase=phase):
                    identifier = secrets.token_hex(16)
                    name = 'sb-' + identifier
                    prefix = folder / phase
                    child_pid, child_log, parent_log = (prefix.with_suffix(suffix) for suffix in ('.pid', '.child', '.launcher'))
                    argv = shlex.join([sys.executable, '-u', str(launcher), str(prefix)]) + '; exit $?'
                    pane, root_pid = tmux('new-session', '-dP', '-F', '#{pane_id} #{pane_pid}',
                                          '-s', name, '/bin/sh', '-c', argv).split()
                    wait_for(lambda: child_log.exists() and child_pid.exists() and child_pid.stat().st_size)
                    pid = int(child_pid.read_text())
                    self.assertNotEqual(pid, int(root_pid))
                    meta = {'host': HOST['name'], 'mode': 'new-session'}
                    manager.terminals[identifier] = terminal._Terminal(
                        {'id': identifier, 'name': name, 'key': phase, 'socket': socket, 'metadata': meta}, 1024)
                    manager.link_native(identifier, saved['nativeSource'], claude_pane=(pane, pid))
                    if phase == 'separate-tty':
                        fields = subprocess.check_output(['/bin/ps', '-p', str(pid), '-o', 'tty=,pgid=,tpgid='],
                                                         text=True).split()
                        self.assertEqual(fields[1], fields[2])
                        self.assertNotEqual('/dev/' + fields[0], tmux('display-message', '-p', '-t', pane, '#{pane_tty}').strip())
                        self.chat._forget_state(self.row | {'host': HOST['name']})
                        for _ in range(2):
                            status, state = post_json('/api/chat/state', {'source': CLAUDE_REF})
                            self.assertEqual((status, state['capability']['supported']), (200, False))
                        status, refused = post_draft(identifier, 'other-tty-input', 'no bytes', True)
                        self.assertEqual((status, refused['dispatchState']), (409, 'not_started'))
                        self.assertEqual((child_log.read_bytes(), parent_log.read_bytes()), (b'', b''))
                        continue
                    self.assertTrue(manager.claude_pane_available(identifier))
                    if phase == 'paste':
                        self.assertEqual(post_draft(identifier, 'launcher-ready', 'ready', True)[0], 200)
                        wait_for(lambda: child_log.read_bytes() == b'\x1b[200~ready\x1b[201~\r')
                    if phase == 'menu':
                        tmux('send-keys', '-t', pane, '-l', '!')
                        wait_for(lambda: chat.parse_menu(tmux('capture-pane', '-p', '-t', pane)) is not None)
                        menu = chat.parse_menu(tmux('capture-pane', '-p', '-t', pane))
                    dispatch = 'paste-buffer' if phase == 'paste' else 'send-keys'
                    fired = []

                    def exit_child_before_dispatch(*args, **kwargs):
                        if args[0] == 'if-shell' and dispatch in args[-2]:
                            os.kill(pid, signal.SIGTERM)
                            wait_for(parent_log.exists)
                            fired.append(True)
                            self.assertEqual(tmux('display-message', '-p', '-t', pane,
                                                  '#{pane_id} #{pane_pid} #{pane_dead}').split(),
                                             [pane, root_pid, '0'])
                        return run_tmux(*args, **kwargs)

                    def send_draft():
                        if phase == 'chat-submit':
                            return post_json('/api/chat/send', {'source': CLAUDE_REF,
                                                                 'requestId': 'launcher-chat-race', 'text': 'draft'})
                        return post_draft(identifier, 'launcher-race', 'draft', phase == 'submit')

                    with patch.object(manager, '_run', side_effect=exit_child_before_dispatch):
                        if phase == 'menu':
                            status, failed = post_json('/api/chat/prompt', {'action': 'answer', 'source': CLAUDE_REF,
                                'requestId': 'launcher-menu', 'fingerprint': menu['fingerprint'], 'number': 2})
                            self.assertEqual((status, failed['code'], failed['dispatchState']),
                                             (409, 'claude_pane_unavailable', 'not_started'))
                            self.assertEqual(child_log.read_bytes(), b'!')
                        else:
                            status, failed = send_draft()
                            self.assertEqual(status, 409)
                            if phase == 'paste':
                                self.assertEqual((failed['code'], failed['dispatchState']),
                                                 ('claude_pane_unavailable', 'not_started'))
                            else:
                                self.assertEqual((failed['code'], failed['dispatchState'], failed['phase'], failed['draftPasted']),
                                                 ('claude_submit_not_started', 'not_started', 'submit', True))
                                self.assertEqual(child_log.read_bytes(), b'\x1b[200~draft\x1b[201~')
                                if phase == 'submit':
                                    from terminal_input import TerminalInputs
                                    httpd.terminal_inputs = TerminalInputs(self.root)
                                self.assertEqual(send_draft(), (409, failed))
                                self.assertEqual(child_log.read_bytes(), b'\x1b[200~draft\x1b[201~')
                                if phase == 'chat-submit':
                                    status, snapshot = post_json('/api/chat/state', {
                                        'source': CLAUDE_REF, 'requestId': 'launcher-chat-race'})
                                    self.assertEqual(status, 200)
                                    self.assertIs(snapshot['receipts'][0]['submitBlocked'], True)
                    self.assertEqual(fired, [True])
                    self.assertFalse(manager.claude_pane_available(identifier))
                    self.assertEqual(parent_log.read_bytes(), b'')
            self.assertEqual(tmux('list-buffers', '-F', '#{buffer_name}').strip(), '')

    @unittest.skipUnless(shutil.which('tmux'), 'tmux is required')
    def test_hold_window_name_collision_cannot_authorize_foreign_claude_input(self):
        import launcher_programs as lp

        hold, other = 'sh-0123456789abcdef', 'sh-1123456789abcdef'
        socket_name = 'sb-test-' + secrets.token_hex(5)
        command = [shutil.which('tmux'), '-L', socket_name, '-f', '/dev/null']
        with tempfile.TemporaryDirectory(prefix='sh-hold-', dir='/tmp') as tmp, \
                patch.dict(os.environ, {'TMUX_TMPDIR': tmp}):
            def tmux(*args):
                return subprocess.run(command + list(args), capture_output=True, text=True, timeout=5, check=True)

            pane = tmux('new-session', '-dP', '-F', '#{pane_id} #{pane_pid}', '-s', hold, '-n', 'own', '/bin/cat')
            try:
                decoy = tmux('new-session', '-dP', '-F', '#{pane_pid}', '-s', other, '-n', hold, '/bin/cat')
                pane_id, pid = pane.stdout.split()
                own_pid, outside_pid = int(pid), int(decoy.stdout)
                own = {**self.row, 'kind': 'interactive', 'id': '', 'pid': own_pid}
                outside = {**own, 'id': 'external-worker', 'pid': outside_pid,
                           'sessionId': '019bbbbb-0000-7000-8000-000000000003'}
                self.board.runner = lambda *_: {'claude': [outside, own], 'codex': []}
                self.board.poll(HOST)
                owned_ref = {'host': HOST['name'], 'agent': 'claude', 'id': CLAUDE_SID, 'sessionId': CLAUDE_SID}
                other_ref = {**owned_ref, 'id': outside['id'], 'sessionId': outside['sessionId']}
                tree = [(outside_pid, 1, 102, 'claude'), (own_pid, 1, 103, 'claude')]
                host = {**HOST, 'local': False}
                rpc = self.flow.transfers.rpc
                manager = terminal.TerminalManager(state_dir=Path(tmp) / 'records',
                                                   socket_name='sb-fixture-hold-collision')
                try:
                    self.flow.terminals = manager
                    def transfer(host, op, args, timeout):
                        return lp.launcher_programs(args) if op == 'launcher_programs' else rpc(host, op, args, timeout)
                    with patch('transfer_worker.HOLD_SOCKET', socket_name), \
                            patch('launch.new_session', return_value={'argv': ['/bin/zsh', '-lic', 'zz']}), \
                            patch.object(lp, 'table', return_value=tree), \
                            patch.object(self.flow.transfers, 'rpc', side_effect=transfer), \
                            patch.object(manager, 'list', side_effect=lambda: [manager._public(item)]), \
                            patch.object(manager, 'capture', return_value='──────────\n❯ \n──────────'), \
                            patch.object(manager, 'paste') as paste:
                        for present in (True, False):
                            if not present:
                                tmux('kill-session', '-t', '=' + hold)
                            record = {'id': TERMINAL_ID, 'name': 'sb-' + TERMINAL_ID, 'key': 'fixture',
                                      'socket': manager.socket_name, 'metadata': {
                                          'host': HOST['name'], 'mode': 'new-session', 'holdName': hold}}
                            item = manager.terminals[TERMINAL_ID] = terminal._Terminal(record, 1024)
                            held = lp.held_program(hold, tree)
                            self.assertEqual(held, {'program': 'claude', 'cwd': None, 'pid': own_pid,
                                                    'paneVerified': True, 'paneId': pane_id} if present else None)
                            self.flow._describe_host(host, [{'id': TERMINAL_ID, 'createdAt': 100, 'holdName': hold}])
                            saved = item.record['metadata']
                            self.assertEqual(saved.get('linkConfidence'), 'exact' if present else None)
                            self.assertEqual((saved.get('nativeSource') or {}).get('id'), CLAUDE_SID if present else None)
                            self.assertEqual(saved.get('claudePaneId'), pane_id if present else None)
                            self.assertFalse(self.state(source=owned_ref)['capability']['supported'])
                            self.assertEqual(self.rejected(source=owned_ref), chat.CLAUDE_EXTERNAL)
                            self.assertFalse(self.state(source=other_ref)['capability']['supported'])
                            self.assertEqual(self.rejected(source=other_ref), chat.CLAUDE_EXTERNAL)
                            paste.assert_not_called()
                finally:
                    manager.close()
            finally:
                tmux('kill-server')

    def test_delivery_readback_and_recovery_scenarios(self):
        empty = '─' * 20 + '\n❯ \n' + '─' * 20
        typed = '─' * 20 + '\n❯ 안녕하세요\n' + '─' * 20
        for mode in ('user', 'queue', 'typed', 'repaste', 'missing', 'error', 'old', 'menu', 'hold'):
            with self.subTest(mode=mode):
                self.terms.rows, self.terms.pastes, self.terms.keys = [], [], []
                terminal = self.terminal()
                self.terms.screens = ['> ', empty, typed if mode == 'typed' else CLAUDE_PERMISSION if mode == 'menu' else empty, empty]
                now = [0.0]
                self.chat.verify_clock = lambda: now[0]
                self.chat.sleep = lambda seconds: now.__setitem__(0, now[0] + seconds)
                if mode == 'hold':
                    terminal['holdName'] = 'held'
                    hold_dir = self.root / 'holds'; hold_dir.mkdir(exist_ok=True)
                    hold_file = hold_dir / 'held'
                    hold_file.unlink(missing_ok=True)
                    self.flow.transfers.hold_waiting = str(hold_dir)
                    original_paste = self.terms.paste
                    def paste(*args, **kwargs):
                        value = original_paste(*args, **kwargs)
                        hold_file.touch()
                        return value
                else:
                    paste = self.terms.paste
                def rpc(host, action, source, **kwargs):
                    if action == 'capabilities': return {'phase': 'idle'}
                    if mode == 'error': raise TimeoutError('fixture')
                    if mode == 'old': return {'messages': []}
                    evidence = (mode in ('user', 'queue') or mode == 'typed' and bool(self.terms.keys)
                                or mode == 'repaste' and len(self.terms.pastes) > 1)
                    row = {'ts': time.time(), 'text': '<pasted_content id="abc">안녕하세요</pasted_content id="abc">'}
                    return {'messages': [{**row, 'role': 'user'}] if evidence and mode == 'user' else [],
                            'queuedPrompts': [row] if evidence and mode != 'user' else []}
                with patch.object(self.chat, 'rpc', side_effect=rpc), patch.object(self.terms, 'paste', side_effect=paste):
                    result = self.send(rid='delivery-' + mode)
                    before = len(self.terms.pastes)
                    again = self.send(rid='delivery-' + mode)
                receipt = result['receipt']
                self.assertEqual(len(self.terms.pastes), before)
                self.assertEqual(again['status'], result['status'])
                if mode == 'user':
                    self.assertEqual(result['status'], 'accepted')
                    self.assertTrue(receipt['deliveryVerified'])
                    self.assertTrue(receipt['readbackConfirmed'])
                elif mode in ('queue', 'typed', 'repaste'):
                    # Only in Claude's queue: delivered, yet not in the conversation, so the page
                    # keeps its bubble ("대기 중") rather than dropping it as recorded.
                    self.assertEqual(result['status'], 'queued')
                    self.assertTrue(receipt['deliveryVerified'])
                    self.assertFalse(receipt['readbackConfirmed'])
                elif mode in ('missing', 'menu'):
                    self.assertEqual((result['status'], receipt['confirmed'], receipt['deliveryVerified']), ('failed', False, False))
                    self.assertTrue(receipt['reason'])
                else:
                    self.assertEqual(result['status'], 'accepted')
                    self.assertIsNone(receipt['deliveryVerified'])
                self.assertEqual(len(self.terms.pastes), 2 if mode in ('repaste', 'missing') else 1)
                self.assertEqual(len(self.terms.keys), 1 if mode == 'typed' else 0)
                saved = self.chat._claude_read_record(self.chat.resolve(CLAUDE_REF), 'delivery-' + mode)
                self.assertEqual(saved['receipt']['repasted'], mode in ('repaste', 'missing'))
                self.assertIn('verificationSeconds', saved['receipt'])

    def test_late_queue_reconciles_failed_receipt_and_stays_internal(self):
        self.terminal()
        self.chat.verify_clock = lambda: 1
        self.chat.sleep = lambda _: None
        with patch.object(self.chat, '_claude_readback', return_value=False), \
             patch.object(self.terms, 'capture', side_effect=['> ', '> ', CLAUDE_PERMISSION]):
            self.assertEqual(self.send()['status'], 'failed')
        queued = [{'ts': time.time(), 'text': '<pasted_content>안녕하세요</pasted_content>'}]
        with patch.object(self.chat, 'rpc', return_value={'phase': 'idle', 'messages': [], 'queuedPrompts': queued}):
            state = self.state(requestIds=['request-0001'])
        self.assertNotIn('queuedPrompts', state)
        self.assertEqual(state['receipts'][0]['status'], 'queued')
        self.assertTrue(state['receipts'][0]['deliveryVerified'])
        self.assertFalse(state['receipts'][0]['readbackConfirmed'])
        # Claude took it from the queue: the conversation shows it now.
        shown = [{'role': 'user', 'ts': time.time(), 'text': '안녕하세요'}]
        with patch.object(self.chat, 'rpc', return_value={'phase': 'working', 'messages': shown, 'queuedPrompts': []}):
            later = self.state(requestIds=['request-0001'])
        self.assertEqual(later['receipts'][0]['status'], 'accepted')
        self.assertTrue(later['receipts'][0]['readbackConfirmed'])

    def test_tagged_comparison_matches_both_probes(self):
        text = '가나다 줄\n둘째 줄'
        probe, digest = self.chat._probe(text)
        record = {'probe': digest, 'probeLength': len(probe), 'wordsProbe': digest, 'wordsLength': len(probe)}
        self.assertTrue(self.chat._recorded(record, {'text': '<pasted_content id="a">' + text + '</pasted_content id="a">'}))
        self.assertEqual(chat.claude_words('[Image #1] <pasted_content>' + text + '</pasted_content>'), '가나다 줄 둘째 줄')

    def test_fork_opens_one_terminal_and_replays_receipt_without_sending(self):
        from contextlib import nullcontext
        spec = {'argv': ['/native/claude'], 'cwd': str(self.project), 'env': {}}
        with patch('launch.build_claude_fork', return_value=spec), \
             patch.object(self.terms, 'reserve', return_value=nullcontext(), create=True), \
             patch.object(self.terms, 'create', return_value={'id': TERMINAL_ID}, create=True) as create:
            first = self.control('fork', request='fork-0001')
            again = self.control('fork', request='fork-0001')
        self.assertEqual(first, again)
        self.assertEqual(first['status'], 'opened')
        create.assert_called_once()
        self.assertFalse(self.terms.pastes)

    def test_fork_refuses_busy_and_does_not_repeat_unknown_dispatch(self):
        from contextlib import nullcontext
        self.phase = 'working'
        with self.assertRaisesRegex(ValueError, '작업이 끝난'):
            self.control('fork', request='fork-0002')
        self.phase = 'idle'
        spec = {'argv': ['/native/claude'], 'cwd': str(self.project), 'env': {}}
        with patch('launch.build_claude_fork', return_value=spec), \
             patch.object(self.terms, 'reserve', return_value=nullcontext(), create=True), \
             patch.object(self.terms, 'create', side_effect=OSError('fixture'), create=True) as create:
            self.assertEqual(self.control('fork', request='fork-0003')['status'], 'unknown')
            self.assertEqual(self.control('fork', request='fork-0003')['status'], 'unknown')
        create.assert_called_once()

    def test_profile_session_is_idempotent_and_uses_explicit_prompt(self):
        from contextlib import nullcontext
        spec = {'argv': ['/native/claude', 'first task'], 'cwd': str(self.project), 'env': {}, 'mode': 'profile'}
        data = {'source': CLAUDE_REF, 'model': 'sonnet', 'effort': 'high', 'prompt': 'first task', 'requestId': 'profile-0001'}
        with patch.object(self.chat, 'command', return_value={'models': [{'model': 'sonnet', 'efforts': ['high']}]}), \
             patch('launch.build_profile_launch', return_value=(spec, {'agent': 'claude', 'home': '.claude'})) as build, \
             patch('managed_launch.bind', return_value=spec), \
             patch.object(self.terms, 'reserve', return_value=nullcontext(), create=True), \
             patch.object(self.terms, 'create', return_value={'id': TERMINAL_ID}, create=True) as create:
            first = self.chat.new_profile_session(data)
            again = self.chat.new_profile_session(data)
        self.assertEqual(first, again)
        self.assertEqual(first['status'], 'opened')
        self.assertEqual(build.call_args.args[1:], ('sonnet', 'high', 'first task'))
        create.assert_called_once()

    def test_unknown_profile_requires_explicit_clear_before_a_new_request(self):
        from contextlib import nullcontext
        data = {'source': CLAUDE_REF, 'model': 'sonnet', 'effort': 'high', 'prompt': 'first task', 'requestId': 'profile-0002'}
        with patch.object(self.chat, 'command', return_value={'models': [{'model': 'sonnet', 'efforts': ['high']}]}), \
             patch('launch.build_profile_launch', side_effect=OSError('fixture')) as build, \
             patch.object(self.terms, 'reserve', return_value=nullcontext(), create=True):
            first = self.chat.new_profile_session(data)
            blocked = self.chat.new_profile_session({**data, 'requestId': 'profile-0003'})
            self.assertEqual(first['status'], 'unknown')
            self.assertEqual(blocked['requestId'], 'profile-0002')
            build.assert_called_once()
            self.chat.clear_profile_unknown({'source': CLAUDE_REF, 'requestId': 'profile-0002'})
            self.chat.new_profile_session({**data, 'requestId': 'profile-0003'})
            self.assertEqual(build.call_count, 2)

    def test_moved_claude_keeps_live_terminal_and_previous_attachments(self):
        self.board.hosts = [{**HOST, 'platform': 'windows'}]
        self.kind('interactive')
        terminal = self.terminal()
        file = self.chat.upload(CLAUDE_REF, 'before.png', b'\x89PNG\r\n\x1a\nfixture')['attachment']
        moved = self.root / 'worktree'; moved.mkdir()
        self.project = moved
        self.row['cwd'] = str(moved)
        self.board.poll(self.board.hosts[0]); self.chat._forget_state(CLAUDE_REF)
        state = self.state()
        self.assertTrue(state['capability']['supported'])
        self.assertEqual(self.chat._board_terminal(self.row | {'host': 'local'})['id'], terminal['id'])
        result = self.send(text='previous file', attachments=[file['id']])
        self.assertEqual(result['status'], 'unknown')
        self.assertIn(file['path'], self.terms.pastes[-1][1])
        fresh = self.chat.upload(CLAUDE_REF, 'after.png', b'\x89PNG\r\n\x1a\nfixture')['attachment']
        self.assertTrue(fresh['path'].startswith(str(moved.resolve())))
        self.row['sessionId'] = '019aaaaa-0000-7000-8000-000000000009'
        self.board.poll(self.board.hosts[0])
        with self.assertRaises(ValueError):
            self.chat._prepare_send({'source': CLAUDE_REF, 'requestId': 'other-session', 'text': '', 'attachments': [file['id']]})

    def test_upload_uses_fresh_claude_folder_while_list_is_stale(self):
        old = self.project
        self.project = self.root / 'new-worktree'; self.project.mkdir()
        file = self.chat.upload(CLAUDE_REF, 'fresh.png', b'\x89PNG\r\n\x1a\nfixture')['attachment']
        self.assertTrue(file['path'].startswith(str(self.project.resolve())))
        self.assertEqual(self.row['cwd'], str(old))

    def test_resumed_claude_upload_from_original_card_can_be_sent_from_same_card(self):
        import native_chat
        from transfer import WorkerError

        terminal = self.terminal(kind='background')
        terminal['mode'] = 'resume'
        original_ref = dict(terminal['nativeSource'])
        self.row.update(id='resumed-worker', kind='interactive', status='idle')
        self.board.poll(HOST)
        resumed_ref = {**original_ref, 'id': self.row['id'], 'kind': 'interactive'}
        base_rpc = self.flow.transfers.rpc

        def rpc(host, op, args, timeout):
            if op == 'chat':
                try:
                    return native_chat.handle(args, home=self.root, timeout=timeout)
                except ValueError as exc:
                    raise WorkerError(str(exc)) from exc
            return base_rpc(host, op, args, timeout)

        with patch('transfer_native._claude_binary', return_value='fixture-claude'), \
                patch('transfer_native._claude_run', return_value=json.dumps([self.row])), \
                patch.object(self.flow.transfers, 'rpc', side_effect=rpc):
            fresh = self.chat.upload(resumed_ref, 'fresh.txt', b'new card')['attachment']
            self.assertEqual(Path(fresh['path']).read_bytes(), b'new card')

            uploaded = self.chat.upload(original_ref, 'original.txt', b'original card')['attachment']
            self.assertEqual(Path(uploaded['path']).read_bytes(), b'original card')
            record_path = self.root / 'chat' / 'attachments' / (uploaded['id'] + '.json')
            self.assertEqual(json.loads(record_path.read_text())['source'],
                             {**self.chat.identity(original_ref), 'sessionId': CLAUDE_SID})

            result = self.send(source=original_ref, text='', attachments=[uploaded['id']])
            self.assertEqual(result['status'], 'accepted')
            self.assertEqual(self.terms.pastes, [(TERMINAL_ID, '첨부 파일: ' + uploaded['path'], True)])

    def test_background_upload_keeps_original_host_read_without_a_mac_resume(self):
        terminal = self.terminal(kind='background')
        source = self.chat.resolve(CLAUDE_REF)
        for platform, mode, lookup_error in (
            ('darwin', 'attach', None),
            ('darwin', 'resume', OSError('fixture terminal lookup failed')),
            ('windows', 'resume', None),
        ):
            with self.subTest(platform=platform, mode=mode, lookup_error=lookup_error):
                terminal['mode'] = mode
                with patch.dict(self.board.hosts[0], platform=platform), \
                        patch.object(self.terms, 'list', wraps=self.terms.list, side_effect=lookup_error), \
                        patch.object(self.flow.transfers, 'rpc', wraps=self.flow.transfers.rpc) as rpc:
                    uploaded = self.chat.upload(CLAUDE_REF, 'note.txt', b'fixture')['attachment']
                self.assertEqual(Path(uploaded['path']).read_bytes(), b'fixture')
                self.assertEqual(rpc.call_args_list[0].args[1:],
                                 ('chat', {'action': 'read', 'source': source}))
                if platform == 'windows':
                    self.assertEqual(rpc.call_args_list[1].args[2]['source'], self.chat.watch_identity(source))

    def test_legacy_attachment_without_transcript_keeps_only_its_original_folder(self):
        file = self.chat.upload(CLAUDE_REF, 'legacy.txt', b'fixture')['attachment']
        path = self.root / 'chat' / 'attachments' / (file['id'] + '.json')
        record = json.loads(path.read_text()); record['source'].pop('sessionId')
        path.write_text(json.dumps(record))
        data = {'source': CLAUDE_REF, 'requestId': 'legacy-file', 'text': '', 'attachments': [file['id']]}
        self.chat._prepare_send(data)
        self.row['cwd'] = str(self.root / 'moved')
        self.board.poll(HOST)
        with self.assertRaises(ValueError):
            self.chat._prepare_send(data)

    def test_only_a_conversation_read_from_a_live_host_lets_the_host_skip_claude_agents(self):
        seen, original = [], self.flow.transfers.rpc
        def rpc(host, op, args, timeout):
            if op == 'chat':
                seen.append((args['action'], args.get('liveRow')))
            return original(host, op, args, timeout)
        self.flow.transfers.rpc = rpc
        self.chat.state({'source': CLAUDE_REF})
        # The host's resident watch delivers its rows: the read says so.
        self.board.state['local']['live'] = True
        self.chat._forget_state(CLAUDE_REF)
        self.chat.state({'source': CLAUDE_REF})
        # Upload's check of the real folder never takes the listed row.
        self.chat.upload(CLAUDE_REF, 'note.txt', b'fixture')
        self.assertEqual(seen, [('read', None), ('read', True), ('read', None)])

    def test_model_command_uses_one_native_slash_without_prompt_send_or_automatic_enter(self):
        self.terminal()
        ready = '──────────\n❯ \n──────────\n  Sonnet · medium effort\n'
        self.terms.screens = [ready, 'Set model to Opus\n' + ready.replace('Sonnet', 'Opus')]
        result = self.control('model', 'opus')
        self.assertEqual(result['status'], 'confirmed')
        self.assertEqual(result['current'], {'model': 'opus'})
        self.assertEqual(self.terms.pastes, [(TERMINAL_ID, '/model opus', True)])
        self.assertEqual(self.terms.keys, [])
        self.assertEqual(self.control('model', 'opus'), result)
        self.assertEqual(len(self.terms.pastes), 1)
        with self.assertRaisesRegex(ValueError, '같은'): self.control('model', 'sonnet')

    def test_compact_accepts_colored_placeholder_but_refuses_typed_draft(self):
        self.terminal()
        placeholder = ('──────────\n❯ \x1b[7mT\x1b[27m\x1b[38;2;153;153;153mry "fix lint errors"\x1b[39m\n──────────\n')
        self.terms.screen = placeholder
        with patch.object(chat, 'SUBMIT_CHECK_SECONDS', 0):
            result = self.control('compact')
        self.assertEqual(result['status'], 'accepted')
        self.assertEqual(self.terms.pastes, [(TERMINAL_ID, '/compact', True)])
        for draft in ['❯ user text', '❯ \x1b[7mx\x1b[27m', '❯ first\nsecond']:
            self.terms.screen = '──────────\n' + draft + '\n──────────\n'
            with self.assertRaises(ValueError):
                self.control('compact', request='draft-' + str(len(draft)).zfill(8))
        self.assertEqual(len(self.terms.pastes), 1)

    def test_commands_refuse_menus_existing_input_busy_and_invalid_values(self):
        self.terminal()
        for screen in [CLAUDE_PERMISSION, '──────────\n❯ already typed\n──────────\n', 'loading...']:
            self.terms.screen = screen
            with self.assertRaises(ValueError): self.control('compact')
        self.terms.screen = '──────────\n❯ \n──────────\n'
        self.phase = 'working'
        with self.assertRaisesRegex(ValueError, '끝난'): self.control('compact')
        self.phase = 'idle'
        for command, value in [('model', 'opus\n/clear'), ('effort', 'ultra'), ('compact', 'unexpected')]:
            with self.assertRaises(ValueError): self.control(command, value)
        self.assertEqual(self.terms.pastes, [])

    def test_lost_compact_result_is_not_repeated_and_no_success_is_inferred(self):
        self.terminal()
        self.terms.screen = '──────────\n❯ \n──────────\n'
        self.terms.paste_error = OSError('fixture response lost')
        result = self.control('compact')
        self.assertEqual(result['status'], 'unknown')
        self.assertEqual(self.control('compact'), result)
        self.assertEqual(len(self.terms.pastes), 1)
        self.assertEqual(self.terms.keys, [])

    def test_compact_gets_second_enter_only_when_that_exact_command_remains_typed(self):
        self.terminal()
        self.terms.screens = ['──────────\n❯ \n──────────\n', '──────────\n❯ /compact\n──────────\n']
        with patch.object(chat, 'SUBMIT_CHECK_SECONDS', 0): result = self.control('compact')
        self.assertTrue(result['resubmitted'])
        self.assertEqual(self.terms.keys, [(TERMINAL_ID, ['Enter'])])
        self.assertEqual(self.control('compact'), result)
        self.assertEqual(len(self.terms.keys), 1)

    def test_model_footer_does_not_take_values_from_transcript_or_typed_input(self):
        before = 'Opus · max effort is an example\n──────────\n❯ Sonnet high effort\n──────────\n ready\n'
        self.assertEqual(chat.terminal_model_settings(before), {})
        footer = '──────────\n❯ \n──────────\n  Opus · high effort\n'
        self.assertEqual(chat.terminal_model_settings(footer), {'model': 'opus', 'effort': 'high'})
        self.terminal(); self.terms.screen = footer
        self.assertEqual(self.chat.state({'source': CLAUDE_REF})['modelSettings'], {'model': 'opus', 'effort': 'high', 'observed': 'runtime'})

    def test_model_footer_reads_a_status_line_and_keeps_the_full_model_id(self):
        # A status line draws "Opus 5.5 · xhigh · 5h 12% · 주간 30%" with no word "effort".
        line = '──────────\n❯ \n──────────\n  Opus 5.5 · xhigh · 5h 12% · 주간 30%\n'
        self.assertEqual(chat.terminal_model_settings(line), {'model': 'opus', 'effort': 'xhigh'})
        self.assertEqual(chat.terminal_model_settings(line.replace('Opus 5.5', 'Fable 5.1').replace('xhigh', 'max')),
                         {'model': 'fable', 'effort': 'max'})
        self.assertEqual(chat.terminal_model_settings(line.replace(' · xhigh', '')), {'model': 'opus'})
        self.terminal(); self.terms.screen = line
        self.model_settings = {'model': 'claude-opus-5-5', 'effort': 'high', 'observed': 'last_response'}
        # The screen's newer effort counts; its "opus" does not replace the response's full id.
        self.assertEqual(self.state()['modelSettings'], {'model': 'claude-opus-5-5', 'effort': 'xhigh', 'observed': 'runtime'})
        self.terms.screen = line.replace('Opus 5.5', 'Sonnet 5.5')
        self.assertEqual(self.state()['modelSettings'], {'model': 'sonnet', 'effort': 'xhigh', 'observed': 'runtime'})

    def send(self, rid='request-0001', text='안녕하세요', **extra):
        return self.chat.send({'source': CLAUDE_REF, 'requestId': rid, 'text': text, **extra})

    def test_batch_send_does_not_paste_into_an_active_claude_session(self):
        self.phase = 'working'
        with self.assertRaises(chat.SendRejected): self.send(requireIdle=True)
        self.assertEqual(self.terms.pastes, [])

    def state(self, **extra):
        self.chat.cache.clear()
        return self.chat.state({'source': CLAUDE_REF, **extra})

    def rejected(self, **kwargs):
        with self.assertRaises(chat.SendRejected) as caught:
            self.send(**kwargs)
        self.assertEqual(caught.exception.status, 409)
        return str(caught.exception)

    def test_input_ready_reads_claude_codes_input_line_not_a_transcript_message(self):
        ruled = '답변 끝\n✻ Cooked for 3s\n───── title ─\n❯ \n──────────\n  Opus · xhigh\n  ⏵⏵ bypass permissions on'
        boxed = '답변 끝\n╭──────────╮\n│ >        │\n╰──────────╯\n  ? for shortcuts'
        self.assertTrue(chat.input_ready(ruled))
        self.assertTrue(chat.input_ready(boxed))
        # A busy session lists its status, mode and tasks below the box (six lines and more).
        busy = ruled + '\n  ⏺ 1 background task\n  ◯ task one\n  ◯ task two\n  ◯ task three\n  ◯ task four'
        self.assertTrue(chat.input_ready(busy))
        # A message in the transcript has text below it, not a rule; nor a message or a quote
        # with a rule below and no box or rule above (no input box drawn).
        self.assertFalse(chat.input_ready('> 사용자 메시지\n답변 첫 줄\n답변 둘째 줄'))
        self.assertFalse(chat.input_ready('> 사용자 메시지\n──────────\n  Opus · xhigh'))
        self.assertFalse(chat.input_ready('❯ 사용자 메시지\n──────────\n  ⏵⏵ bypass'))
        self.assertFalse(chat.input_ready('답변\n> 인용문\n──────────\n다음'))
        # An open menu is not an input line.
        self.assertFalse(chat.input_ready('Do you want to proceed?\n❯ 1. Yes\n  2. No\n──────────'))
        self.assertFalse(chat.input_ready(''))

    def test_a_working_sessions_attach_is_ready_once_its_input_line_shows(self):
        # Its spinner never stops: waiting for quiet alone took the whole limit (about 14s sends).
        counter = iter(range(1, 10000))
        self.terms.read = lambda terminal_id, after=0, wait=20, epoch=None: (
            time.sleep(0.02), {'after': next(counter), 'alive': True})[1]
        self.terms.screen = '✻ Working…\n──────────\n❯ \n──────────\n  Opus'
        started = time.monotonic()
        self.assertTrue(self.chat._settled(TERMINAL_ID))
        self.assertLess(time.monotonic() - started, 3)
        # Without an input line it waits as before, and at the limit takes what it saw.
        self.terms.screen = '✻ Working…\n> 사용자 메시지\n답변'
        with patch.object(chat, 'CLAUDE_READY_SECONDS', 1.5):
            started = time.monotonic()
            self.assertTrue(self.chat._settled(TERMINAL_ID))
            self.assertGreaterEqual(time.monotonic() - started, 1.4)

    def ended_claude_session(self, kind='interactive'):
        """A session whose process ended: its host reads only its saved transcript
        (native_chat sessionNotListed), and `claude agents` lists it again once resumed."""
        self.kind(kind)
        base, listed = self.flow.transfers.rpc, {'now': False}
        def rpc(host, op, args, timeout):
            if op == 'chat' and args.get('action') == 'read' and not listed['now']:
                self.calls.append((op, 'read'))
                return {'phase': 'closed', 'sessionNotListed': True, 'runtimeKnown': True, 'cwd': str(self.project),
                        'messages': [{'role': 'user', 'text': 'saved fixture'}], 'requiresNativeTerminal': True,
                        'capabilities': {'canSend': False}}
            if op == 'chat' and args.get('action') == 'capabilities' and not listed['now']:
                raise RuntimeError('정확한 원본 Claude 세션을 확인하지 못했습니다.')
            return base(host, op, args, timeout)
        self.flow.transfers.rpc = rpc
        return listed

    def test_unlisted_background_state_preserves_terminal_and_windows_capabilities(self):
        listed = self.state()
        sendable = {'supported': True, 'attachments': True, 'reason': None}
        self.assertEqual(listed['capability'], sendable)
        self.assertNotIn('recovery', listed)
        self.ended_claude_session('background')
        with patch.object(self.flow, 'resume_preview', side_effect=RuntimeError('fixture preview failed')):
            state = self.state()
        self.assertFalse(state['capability']['supported'])
        self.assertEqual(state['recovery']['action'], 'refresh_host')
        self.assertEqual(state['capability']['reason'], state['recovery']['reason'])
        with patch.object(self.flow, 'resume_preview', side_effect=AssertionError('no resume preview')):
            with patch.object(self.terms, 'list', side_effect=RuntimeError('fixture terminal state')):
                state = self.state()
            self.assertEqual(state['capability'], {'supported': False, 'attachments': True,
                                                   'reason': chat.TERMINAL_STATE})
            self.assertNotIn('recovery', state)
            with patch.dict(self.board.hosts[0], platform='windows'):
                state = self.state()
            self.assertEqual(state['capability'], sendable)
            self.assertNotIn('recovery', state)
            self.terminal(kind='background')
            state = self.state()
            self.assertEqual(state['capability'], sendable)
            self.assertNotIn('recovery', state)

    def test_drafting_does_not_attach_an_unlisted_background_claude_session(self):
        self.ended_claude_session('background')
        with patch.object(self.chat, '_open_claude_terminal') as attach:
            self.chat.warm({'source': CLAUDE_REF})
            wait_for(lambda: not self.chat.warming)
        attach.assert_not_called()

    def test_a_terminal_that_closes_during_claude_read_needs_resume(self):
        for kind, terminal_kind, mode in (('background', 'background', 'attach'),
                                           ('background', 'background', 'resume'),
                                           ('interactive', 'interactive', 'resume'),
                                           ('interactive', 'background', 'resume')):
            with self.subTest(kind=kind, terminal_kind=terminal_kind, mode=mode):
                self.kind(kind)
                self.terms.rows.clear()
                terminal = self.terminal(kind=terminal_kind)
                terminal['mode'] = mode

                def rpc(host, op, args, timeout):
                    self.assertEqual((op, args['action']), ('chat', 'read'))
                    self.assertTrue(terminal['alive'])
                    terminal.update(alive=False, closed=True)
                    return {'phase': 'closed', 'sessionNotListed': True, 'runtimeKnown': True, 'messages': []}

                self.assertEqual(self.state()['terminalConnection']['id'], TERMINAL_ID)
                with patch.object(self.flow.transfers, 'rpc', side_effect=rpc), \
                        patch.object(self.flow, 'resume_preview', return_value={'allowed': True}):
                    state = self.state()
                self.assertEqual(state['phase'], 'closed')
                self.assertFalse(state['capability']['supported'])
                self.assertEqual(state['capability']['action'], 'resume_session')
                self.assertTrue(state['recovery']['supported'])
                self.assertEqual(state['recovery']['action'], 'resume_session')
                self.assertNotIn('terminalConnection', state)

    def test_interactive_card_requires_a_matching_resume_for_a_background_terminal(self):
        self.kind('interactive')
        for mode, native, terminal, supported in (
            ('resume', {}, {}, True),
            ('attach', {}, {}, False),
            ('resume', {'sessionId': '019ccccc-0000-7000-8000-000000000009'}, {}, False),
            ('resume', {'id': CLAUDE_SID, 'sessionId': None}, {}, False),
            ('resume', {}, {'linkConfidence': 'estimated'}, False),
            ('resume', {}, {'alive': False}, False),
        ):
            with self.subTest(mode=mode, native=native, terminal=terminal):
                self.terms.rows.clear()
                self.terminal(kind='background', **native).update(mode=mode, **terminal)
                self.assertIs(self.state()['capability']['supported'], supported)
        self.terms.rows.clear()
        self.terminal(kind='background').update(mode='resume')
        exact = self.terminal(kind='interactive')
        exact['id'] = 'e' * 32
        self.assertEqual(self.state()['terminalConnection']['id'], exact['id'])

    def test_ended_claude_session_offers_resume_and_send_reopens_the_exact_conversation_first(self):
        listed = self.ended_claude_session()
        record = {'provenance': {'kind': 'terminal-native', 'closure': 'run_ended', 'closedReason': 'run_released'}}
        with patch.object(self.flow, 'resume_preview', return_value={'allowed': True}), \
                patch.object(self.flow.recoveries, 'get', return_value=record):
            state = self.state()
        self.assertEqual(state['phase'], 'closed')
        self.assertEqual(state['messages'][0]['text'], 'saved fixture')
        self.assertEqual(state['recovery']['action'], 'resume_session')
        self.assertTrue(state['recovery']['supported'])
        self.assertEqual(state['capability']['action'], 'resume_session')
        self.assertEqual(state['capability']['reason'], chat.CLAUDE_RELEASED)
        with patch.object(self.flow, 'resume_preview', return_value={'allowed': True}), \
                patch.object(self.flow.recoveries, 'get', return_value=None):
            self.assertEqual(self.state()['capability']['reason'], chat.CLAUDE_ENDED)
        # A session the board ended on purpose, or one still running, is not offered.
        for preview in ({'allowed': False, 'blockedByBoard': True, 'reason': 'ended'},
                        {'allowed': False, 'reason': '아직 실행 중입니다.'}):
            with patch.object(self.flow, 'resume_preview', return_value=preview):
                state = self.state()
            self.assertNotEqual(state['capability'].get('action'), 'resume_session')
            self.assertNotEqual(state['recovery'].get('action'), 'resume_session')

        # 보내기: chat connect reopens it (plan resume), waits for `claude agents` to list it again
        # as this conversation, and only then does the send paste into that terminal.
        plans, looks = [], []
        def plan(payload):
            plans.append(payload)
            return {'id': 'plan-resume', 'allowed': True}
        def launch(plan_id, request_id):
            terminal = self.terminal(kind='interactive')
            terminal['mode'] = 'resume'
            return {'terminal': terminal, 'mode': 'resume'}
        base = self.flow.transfers.rpc
        def rpc(host, op, args, timeout):
            if op == 'chat' and args.get('action') == 'capabilities' and not listed['now']:
                looks.append(args['source'].get('sessionId'))
                if len(looks) >= 2:
                    listed['now'] = True  # the resumed process registered itself
            return base(host, op, args, timeout)
        self.flow.transfers.rpc = rpc
        with patch.object(self.flow, 'plan', side_effect=plan), patch.object(self.flow, 'launch', side_effect=launch), \
                patch.object(self.chat, '_settled', return_value=True), patch.object(self.chat, 'sleep', lambda seconds: None):
            connected = self.chat.connect({'source': CLAUDE_REF, 'requestId': 'connect-0001'})
            self.assertTrue(connected['connected'])
            self.assertEqual(connected['terminalId'], TERMINAL_ID)
            self.assertEqual(self.terms.pastes, [], 'connect never types')
            self.assertIs(plans[0]['resume'], True)
            self.assertEqual(plans[0]['source']['sessionId'], CLAUDE_SID)
            self.assertEqual(looks, [CLAUDE_SID, CLAUDE_SID])
            self.terms.screen = '──────────\n❯ \n──────────'
            self.send()
        self.assertEqual([paste[0] for paste in self.terms.pastes], [TERMINAL_ID])

    def test_resumed_claude_waiting_on_the_folder_trust_gate_is_answered_only_for_its_own_folder(self):
        listed = self.ended_claude_session()
        cwd = str(self.project)
        gate = ('Accessing workspace:\n\n ' + cwd + '\n\n Quick safety check: Is this a project you created or one you trust?\n'
                ' Security guide\n\n ❯ No, exit\n   Yes, I trust this folder\n\n Enter to confirm · Esc to cancel\n')
        self.assertEqual(chat.claude_trust_keys(gate, cwd), ['Down', 'Enter'])
        self.assertEqual(chat.claude_trust_keys(gate.replace('❯ No', '  No').replace('   Yes', ' ❯ Yes'), cwd), ['Enter'])
        self.assertIsNone(chat.claude_trust_keys(gate, cwd + '/other'), 'another folder is never trusted')
        self.assertIsNone(chat.claude_trust_keys('❯ 1. 예\n  2. 아니요\n', cwd))
        def launch(plan_id, request_id):
            terminal = self.terminal(kind='interactive')
            terminal['mode'] = 'resume'
            return {'terminal': terminal, 'mode': 'resume'}
        base = self.flow.transfers.rpc
        def rpc(host, op, args, timeout):
            if op == 'chat' and args.get('action') == 'capabilities' and not listed['now'] and self.terms.keys:
                listed['now'] = True  # registers only after the gate was answered
            return base(host, op, args, timeout)
        self.flow.transfers.rpc = rpc
        self.terms.screen = gate
        with patch.object(self.flow, 'plan', return_value={'id': 'plan-resume', 'allowed': True}), \
                patch.object(self.flow, 'launch', side_effect=launch), \
                patch.object(self.chat, '_settled', return_value=True), patch.object(self.chat, 'sleep', lambda seconds: None):
            connected = self.chat.connect({'source': CLAUDE_REF, 'requestId': 'connect-0001'})
        self.assertTrue(connected['connected'])
        self.assertEqual(self.terms.keys, [(TERMINAL_ID, ['Down', 'Enter'])], 'answered once')
        self.assertEqual(self.terms.pastes, [])

    HOME_GATE = ('─────\n Trust this folder?\n %s\n This is your home folder, so Yes lasts for this session only.\n'
                 ' Files here can run code without asking. Learn more: https://code.claude.com/docs/en/permissions\n'
                 ' ❯ No, exit\n   Yes, I trust this folder\n enter to confirm · esc to cancel\n')

    def test_the_newer_home_folder_trust_question_is_known_only_when_it_is_exactly_that(self):
        home, trust = '/Users/example', chat.claude_home_trust
        gate = self.HOME_GATE % home
        on_yes = gate.replace('❯ No', '  No').replace('   Yes', ' ❯ Yes')
        self.assertEqual((trust(gate, home, home), trust(on_yes, home, home)), ('no', 'yes'))
        self.assertEqual(trust(gate.replace('so Yes lasts', 'so Yes\n lasts').replace('en/permissions', 'en/\n permissions'), home, home),
                         'no', 'a narrow terminal wraps it')
        self.assertEqual(trust('지난 대화 Trust this folder?\n' + gate, home, home), 'no')
        for name, screen in {
                'another folder': self.HOME_GATE % (home + '/project'),
                'repository': gate.replace('Trust this folder?', 'Trust this repository?').replace('this folder', 'this repository'),
                'not the home wording': gate.replace('This is your home folder, so Yes lasts for this session only.\n', ''),
                'one more line': gate.replace(' Files here', " An earlier Yes doesn't cover it.\n Files here"),
                'another choice': gate.replace(' enter to', '   Yes, always\n enter to'),
                'no cursor': gate.replace('❯', ' '), 'two cursors': gate.replace('   Yes', ' ❯ Yes'),
                'something after it': gate + '❯ \n', 'half drawn': gate[:-30],
                'permission': 'Do you want to proceed?\n❯ 1. Yes\n  2. No\n', 'empty': ''}.items():
            with self.subTest(name):
                self.assertIsNone(trust(screen, home, home))
        self.assertIsNone(trust(self.HOME_GATE % (home + '/project'), home + '/project', home), 'only the home folder')
        self.assertIsNone(trust(None, home, home))

    def test_the_home_question_gets_enter_only_after_the_screen_shows_yes(self):
        home = str(Path.home())
        gate = self.HOME_GATE % home
        on_yes = gate.replace('❯ No', '  No').replace('   Yes', ' ❯ Yes')
        for name, screens, keys, answered in (
                ('moves then confirms', [gate, on_yes], [['Down'], ['Enter']], True),
                ('already on yes', [on_yes], [['Enter']], True),
                ('did not move', [gate, gate], [['Down']], False),
                ('became something else', [gate, '❯ 1. 예\n  2. 아니요\n'], [['Down']], False)):
            with self.subTest(name):
                self.terms.keys.clear()
                with patch.object(self.terms, 'capture', side_effect=screens), patch.object(self.chat, 'sleep', lambda seconds: None):
                    self.assertIs(self.chat._trust_resumed_folder(TERMINAL_ID, home), answered)
                self.assertEqual([sent for _tid, sent in self.terms.keys], keys)
        self.terms.keys.clear()
        with patch.object(self.terms, 'capture', return_value=self.HOME_GATE % '/srv/project'):
            self.assertFalse(self.chat._trust_resumed_folder(TERMINAL_ID, '/srv/project'))
        self.assertEqual(self.terms.keys, [])

    def test_resumed_claude_that_is_not_listed_as_the_same_conversation_gets_no_message(self):
        self.ended_claude_session()
        launched = []
        def launch(plan_id, request_id):
            launched.append(request_id)
            terminal = self.terminal(kind='interactive')
            return {'terminal': terminal, 'mode': 'resume'}
        with patch.object(self.flow, 'plan', return_value={'id': 'plan-resume', 'allowed': True}), \
                patch.object(self.flow, 'launch', side_effect=launch), \
                patch.object(chat, 'CLAUDE_RESUME_SECONDS', 0.05), patch.object(self.chat, 'sleep', lambda s: time.sleep(0.01)):
            with self.assertRaisesRegex(chat.SendRejected, '같은 대화로 실행되는지'):
                self.chat.connect({'source': CLAUDE_REF, 'requestId': 'connect-0001'})
        self.assertEqual(len(launched), 1)
        self.assertEqual(self.terms.pastes, [])
        # A refused plan (running elsewhere, ended by the board) opens nothing.
        self.terms.rows.clear()
        with patch.object(self.flow, 'plan', return_value={'id': 'p', 'allowed': False, 'reason': '아직 실행 중입니다.'}), \
                patch.object(self.flow, 'launch', side_effect=AssertionError('no launch')):
            with self.assertRaisesRegex(chat.SendRejected, '아직 실행 중'):
                self.chat.connect({'source': CLAUDE_REF, 'requestId': 'connect-0002'})
        self.assertEqual(self.terms.pastes, [])

    def test_chat_connect_serializes_claude_attach_and_never_pastes(self):
        entered, release = threading.Event(), threading.Event()
        results = []
        def attach(*args):
            entered.set(); self.assertTrue(release.wait(3)); return self.terminal()
        with patch.object(self.chat, '_open_claude_terminal', side_effect=attach) as opened:
            first = threading.Thread(target=lambda: results.append(self.chat.connect({'source': CLAUDE_REF, 'requestId': 'connect-0001'})))
            second = threading.Thread(target=lambda: results.append(self.chat.connect({'source': CLAUDE_REF, 'requestId': 'connect-0002'})))
            first.start(); self.assertTrue(entered.wait(3)); second.start(); release.set()
            first.join(3); second.join(3)
        self.assertEqual(opened.call_count, 1)
        self.assertEqual(len(results), 2)
        self.assertTrue(all(result['terminalId'] == TERMINAL_ID for result in results))
        self.assertEqual((self.terms.pastes, self.records()), ([], []))
        self.chat.unsettled.add(TERMINAL_ID)
        with patch.object(self.chat, '_settled', return_value=False), self.assertRaisesRegex(ValueError, chat.CLAUDE_NOT_READY):
            self.chat.connect({'source': CLAUDE_REF, 'requestId': 'connect-0003'})
        self.assertEqual(self.terms.pastes, [])

    def test_starting_a_message_opens_a_background_sessions_attach_once(self):
        opened, gate = [], threading.Event()
        def attach(ref, source, request_id):
            opened.append(request_id)
            gate.wait(3)
            return {'id': TERMINAL_ID}
        with patch.object(self.chat, '_open_claude_terminal', side_effect=attach):
            self.assertEqual(self.chat.warm({'source': CLAUDE_REF}), {'warming': True})
            # Again while it opens: no second attach.
            self.assertEqual(self.chat.warm({'source': CLAUDE_REF}), {'warming': True})
            # A send pressed meanwhile waits on the same lock instead of opening another.
            wait_for(lambda: self.chat._claude_lock_for(self.chat.resolve(CLAUDE_REF)).locked())
            gate.set()
            wait_for(lambda: not self.chat.warming)
        self.assertEqual(len(opened), 1)
        self.assertTrue(opened[0].startswith('warm_'))
        # A board terminal already there, an interactive session, a full board: nothing opens.
        with patch.object(self.chat, '_open_claude_terminal', side_effect=AssertionError('no warm-up')):
            self.terminal()
            self.chat.warm({'source': CLAUDE_REF}); wait_for(lambda: not self.chat.warming)
            self.terms.rows.clear()
            self.terms.rows.extend({'id': '%032x' % index, 'alive': True, 'closed': False} for index in range(15))
            self.chat.warm({'source': CLAUDE_REF}); wait_for(lambda: not self.chat.warming)
            self.terms.rows.clear()
            # A finished session is not woken by typing.
            self.row['phase'] = 'done'; self.board.poll(HOST)
            self.assertEqual(self.chat.warm({'source': CLAUDE_REF}), {'warming': False})
            self.row['phase'] = 'idle'
            self.kind('interactive')
            self.assertEqual(self.chat.warm({'source': CLAUDE_REF}), {'warming': False})
        with self.assertRaises(ValueError):
            self.chat.warm({'source': CLAUDE_REF, 'text': 'x'})

    def test_a_send_waiting_on_a_warm_up_says_so(self):
        source = self.chat.resolve(CLAUDE_REF)
        held = SimpleNamespace(acquire=lambda *args, **kwargs: False, release=lambda: None)
        self.chat.warming.add(self.chat._warm_key(source))
        try:
            with patch.object(self.chat, '_claude_lock_for', return_value=held):
                self.assertIn('연결을 여는 중', self.rejected())
                self.chat.warming.clear()
                self.assertIn('다른 메시지를 전달하고', self.rejected())
        finally:
            self.chat.warming.clear()

    def test_a_warm_up_never_holds_up_a_send_in_progress(self):
        lock = self.chat._claude_lock_for(self.chat.resolve(CLAUDE_REF))
        lock.acquire()
        try:
            with patch.object(self.chat, '_open_claude_terminal', side_effect=AssertionError('the send opens it')):
                self.chat.warm({'source': CLAUDE_REF})
                wait_for(lambda: not self.chat.warming)
        finally:
            lock.release()

    def test_state_capability_follows_board_terminal_background_and_needs_input(self):
        self.kind('interactive')
        state = self.state()
        self.assertFalse(state['capability']['supported'])
        self.assertEqual(state['capability']['reason'], chat.CLAUDE_EXTERNAL)
        # An interactive session cannot be attached, so no "open the terminal" action is offered.
        self.assertNotIn('action', state['capability'])
        for key in ('queuedMessages', 'queueState'):
            self.assertNotIn(key, state)
        for native in ({'host': 'other'}, {'id': 'other12345', 'sessionId': 'other12345'}, {'agent': 'codex'}):
            with self.subTest(native=native):
                self.terms.rows = []
                self.terminal(**native)
                self.assertFalse(self.state()['capability']['supported'])
        for change in ({'alive': False}, {'closed': True}):
            with self.subTest(change=change):
                self.terms.rows = []
                self.terminal().update(change)
                self.assertFalse(self.state()['capability']['supported'])
        # A board-created terminal may carry the exact native session id instead of the agents row id.
        for native in ({}, {'id': CLAUDE_SID}, {'id': 'other12345', 'sessionId': CLAUDE_SID}):
            with self.subTest(native=native):
                self.terms.rows = []
                self.terminal(**native)
                state = self.state()
                self.assertTrue(state['capability']['supported'])
                self.assertIsNone(state['capability']['reason'])
                self.assertNotIn('action', state['capability'])
                self.assertFalse(state['requiresNativeTerminal'])
        self.terms.rows = []
        self.kind('background')
        # A background session without a board terminal takes input too: sending attaches it.
        capability = self.state()['capability']
        self.assertTrue(capability['supported'])
        self.assertIsNone(capability['reason'])
        self.assertNotIn('action', capability)
        # A session waiting for the user still takes a reply; menus are checked at send time.
        self.phase = 'needs_input'
        self.terminal()
        state = self.state()
        self.assertTrue(state['capability']['supported'])
        self.assertIsNone(state['capability']['reason'])
        self.assertTrue(state['requiresNativeTerminal'])
        self.phase = 'idle'
        with patch.object(self.terms, 'list', side_effect=RuntimeError('fixture terminal state')):
            state = self.state()
        self.assertFalse(state['capability']['supported'])
        self.assertNotIn('fixture', state['capability']['reason'])
        self.assertEqual([action for _, action in self.calls], ['read'] * 12)

    def test_unknown_native_phase_keeps_only_the_exact_connected_terminal_input(self):
        self.addCleanup(self.board.hosts[0].pop, 'platform', None)
        self.board.hosts[0]['platform'] = 'windows'
        self.kind('interactive'); self.phase = 'unknown'
        row = self.terminal()
        state = self.state()
        self.assertFalse(state['runtimeKnown']); self.assertEqual(state['phase'], 'unknown')
        self.assertTrue(state['capability']['supported'])
        self.assertEqual(state['terminalConnection'], {'connected': True, 'id': TERMINAL_ID})
        self.assertIsNone(state['prompt'])
        self.assertEqual(self.send(text='첫 줄\n둘째 줄')['status'], 'unknown')
        self.assertEqual(self.terms.pastes, [(TERMINAL_ID, '첫 줄\n둘째 줄', True)])
        for change in ({'alive': False}, {'closed': True}, {'linkConfidence': 'estimated'},
                       {'nativeSource': {**row['nativeSource'], 'sessionId': 'different-session'}}):
            with self.subTest(change=change):
                self.terms.rows = [{**row, **change}]
                state = self.state()
                self.assertFalse(state['capability']['supported'])
                self.assertNotIn('terminalConnection', state)

    def test_connected_claude_terminal_never_overrides_a_superseded_state_read(self):
        self.terminal()
        observations = self.board.runtime_observations
        accept = observations.accept
        def newer(source, result, request, lease):
            accept(source, {**result, 'runtimeKnown': True, 'phase': 'working'}, request + 1, lease)
            return accept(source, result, request, lease)
        with patch.object(observations, 'accept', side_effect=newer):
            state = self.state()
        self.assertTrue(state['stateReadSuperseded'])
        self.assertFalse(state['capability']['supported'])

    def test_working_followup_uses_existing_terminal_without_waiting_for_idle_or_opening_another(self):
        self.phase = 'working'; self.terminal()
        with patch.object(self.chat, '_settled', side_effect=AssertionError('existing terminal needs no startup wait')), patch.object(self.chat, '_open_claude_terminal', side_effect=AssertionError('no duplicate terminal')):
            self.assertEqual(self.send(text='작업 중 추가 요청')['status'], 'accepted')
        self.assertEqual(self.terms.pastes, [(TERMINAL_ID, '작업 중 추가 요청', True)])

    def test_send_pastes_into_board_terminal_once_and_stores_no_body(self):
        self.kind('interactive')
        self.terminal()
        result = self.send(text='  첫 줄\n둘째 줄  ')
        self.assertEqual(result['status'], 'accepted')
        receipt = result['receipt']
        self.assertTrue(receipt['confirmed'])
        self.assertTrue(receipt['acknowledged'])
        self.assertFalse(receipt['readbackConfirmed'])
        self.assertEqual(self.terms.pastes, [(TERMINAL_ID, '첫 줄\n둘째 줄', True)])
        self.assertEqual(self.calls, [('chat', 'capabilities'), ('chat', 'read')])
        records = self.records()
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].stat().st_mode & 0o777, 0o600)
        self.assertEqual((records[0].parent.stat().st_mode & 0o777), 0o700)
        saved = records[0].read_text()
        for private in ('첫 줄', '둘째', '\\uccab'):
            self.assertNotIn(private, saved)
        self.assertEqual(json.loads(saved)['receipt']['delivery'], 'accepted')
        # Same request: the saved receipt answers; nothing reaches the CLI again, even after a restart.
        self.assertEqual(self.send(text='  첫 줄\n둘째 줄  ')['status'], 'accepted')
        restarted = chat.Chat(self.board, self.flow, self.root)
        self.assertEqual(restarted.send({'source': CLAUDE_REF, 'requestId': 'request-0001', 'text': '첫 줄\n둘째 줄'}), result)
        self.assertEqual(len(self.terms.pastes), 1)
        self.assertEqual(self.calls, [('chat', 'capabilities'), ('chat', 'read')])

    def test_reused_claude_request_rejects_a_changed_body_or_attachment_list(self):
        self.terminal()
        files = [self.chat.upload(CLAUDE_REF, 'fixture.txt', content)['attachment']['id']
                 for content in (b'one', b'two', b'three')]
        text = 'x' * chat.CLAUDE_PROBE + ' 원래 끝'
        original = self.send(text=text, attachments=files[:2])
        for body, ids in ((text + ' 변경', files[:2]), (text, files[1:]), (text, files[:2][::-1]), (text, [])):
            with self.subTest(attachments=len(ids)):
                with self.assertRaises(chat.SendRejected) as rejected:
                    self.send(text=body, attachments=ids)
                self.assertEqual(rejected.exception.status, 409)
        self.assertEqual(self.send(text=text, attachments=files[:2]), original)
        self.assertEqual(len(self.terms.pastes), 1)

    def test_legacy_claude_request_without_full_fingerprint_cannot_replay_a_receipt(self):
        self.terminal()
        self.send(text='기존 입력')
        path, = self.records()
        record = json.loads(path.read_text())
        record.pop('digest', None)
        path.write_text(json.dumps(record))
        with self.assertRaises(chat.SendRejected) as rejected:
            self.send(text='기존 입력')
        self.assertEqual(rejected.exception.status, 409)
        self.assertEqual(len(self.terms.pastes), 1)
        self.assertEqual(json.loads(path.read_text()), record)

    def test_claude_reservation_race_checks_the_saved_fingerprint_before_replay(self):
        self.terminal()
        original = self.send(text='기존 입력')
        path, = self.records()
        saved = json.loads(path.read_text())
        with patch.object(self.chat, '_claude_read_record', side_effect=[None, saved]):
            with self.assertRaises(chat.SendRejected) as rejected:
                self.send(text='다른 입력')
            self.assertEqual(rejected.exception.status, 409)
        with patch.object(self.chat, '_claude_read_record', side_effect=[None, saved]):
            self.assertEqual(self.send(text='기존 입력'), original)
        self.assertEqual(len(self.terms.pastes), 1)

    def test_a_slow_send_leaves_one_line_of_its_step_times_and_nothing_of_the_message(self):
        import contextlib, io, instance
        self.kind('interactive')
        self.terminal()
        mark = instance.current()['brand']['logPrefix'] + ': 느린 전송 '
        def sent(text, rid, clock):
            self.chat.clock = clock
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(self.send(rid=rid, text=text)['status'], 'accepted')
            return [line for line in err.getvalue().splitlines() if line.startswith(mark)]
        # Each step takes half a second on this clock.
        ticks = iter(range(1000))
        lines = sent('개인 메시지 본문', 'request-0001', lambda: next(ticks) * 0.5)
        self.assertEqual(len(lines), 1)
        words = lines[0][len(mark):].split(' ')
        self.assertEqual(words[:2], ['claude', '5.00s'])
        self.assertEqual([word.split('=')[0] for word in words[2:]],
                         ['prepare', 'lock', 'capabilities', 'terminal', 'screen', 'paste', 'submit', 'verify', 'save', 'rest'])
        for private in ('개인', '본문', self.row['title'], TERMINAL_ID, CLAUDE_REF['id'], CLAUDE_SID, 'local'):
            self.assertNotIn(private, lines[0])
        # A send under one second says nothing.
        self.assertEqual(sent('다음 메시지', 'request-0002', lambda: 7.0), [])

    def test_a_message_left_in_the_input_box_after_its_enter_gets_enter_once_more(self):
        # Claude Code took the Enter after the paste as a newline: the message sits in the box.
        self.kind('interactive')
        self.terminal()
        top, rule = '─' * 20 + ' plan ─', '─' * 40
        typed = '\n'.join(['답변 끝', top, '❯ 이 내용 스킬 업데이트하고싶어.', '  제안해봐 어떻게 하면 좋을지.', '  ', rule, '  Opus'])
        self.terms.screens = ['> ', typed]
        result = self.send(text='이 내용 스킬 업데이트하고싶어. 제안해봐 어떻게 하면 좋을지.')
        self.assertEqual(result['status'], 'accepted')
        self.assertEqual(self.terms.keys, [(TERMINAL_ID, ['Enter'])])
        self.assertTrue(json.loads(self.records()[0].read_text())['receipt']['resubmitted'])
        # Sent (the box is empty again): nothing more is pressed.
        self.terms.screens = ['> ', '\n'.join(['답변 끝', top, '❯ ', rule, '  Opus'])]
        self.send(rid='request-0002', text='다음 메시지')
        self.assertEqual(len(self.terms.keys), 1)

    def test_a_terminal_still_loading_from_an_earlier_send_is_waited_for_before_a_paste(self):
        self.terminal()
        self.chat.unsettled.add(TERMINAL_ID)
        with patch.object(self.chat, '_settled', return_value=False) as waited:
            with self.assertRaises(chat.SendRejected) as caught:
                self.send(rid='request-0011', text='아직 로딩 중')
        waited.assert_called_once_with(TERMINAL_ID)
        self.assertEqual((caught.exception.code, self.terms.pastes, self.records()), ('terminal_unavailable', [], []))
        with patch.object(self.chat, '_settled', return_value=True):
            self.assertEqual(self.send(rid='request-0012', text='이제 준비됨')['status'], 'accepted')
        self.assertNotIn(TERMINAL_ID, self.chat.unsettled)
        self.assertEqual(self.terms.pastes, [(TERMINAL_ID, '이제 준비됨', True)])

    def test_background_without_terminal_attaches_it_once_then_pastes(self):
        # 보내기 on a background session with no board terminal attaches that exact session
        # first. A failed attach is refused before any reservation, so the draft stays.
        with patch.object(self.chat, '_open_claude_terminal',
                          side_effect=chat.SendRejected('Claude 터미널이 준비되지 않았습니다.', 409)) as failing:
            with self.assertRaises(chat.SendRejected) as caught:
                self.send(rid='request-0002', text='백그라운드 확인')
        self.assertEqual((caught.exception.status, caught.exception.code), (409, 'terminal_unavailable'))
        failing.assert_called_once()
        self.assertEqual((self.terms.pastes, self.records()), ([], []))
        with patch.object(self.chat, '_open_claude_terminal', side_effect=RuntimeError('열린 터미널 4개가 가득 찼습니다.')):
            with self.assertRaises(chat.SendRejected) as caught:
                self.send(rid='request-0003', text='백그라운드 확인')
        self.assertEqual((str(caught.exception), caught.exception.code), ('열린 터미널 4개가 가득 찼습니다.', 'terminal_unavailable'))
        self.assertEqual((self.terms.pastes, self.records()), ([], []))
        opened = []

        def attach(ref, source, request_id):
            opened.append((ref['id'], source['kind'], request_id))
            return self.terminal()
        with patch.object(self.chat, '_open_claude_terminal', side_effect=attach):
            result = self.send(rid='request-0004', text='  백그라운드 확인  ')
            self.assertEqual(result['status'], 'accepted')
            # The attached terminal is used from then on; nothing opens a second one.
            self.assertEqual(self.send(rid='request-0005', text='두 번째')['status'], 'accepted')
        self.assertEqual(opened, [(CLAUDE_REF['id'], 'background', 'request-0004')])
        self.assertEqual(self.terms.pastes, [(TERMINAL_ID, '백그라운드 확인', True), (TERMINAL_ID, '두 번째', True)])
        self.assertEqual(len(self.records()), 2)
        # An interactive session still cannot be attached and is refused as before.
        self.terms.rows = []
        self.kind('interactive')
        with patch.object(self.chat, '_open_claude_terminal', side_effect=AssertionError('interactive is never attached')):
            with self.assertRaises(chat.SendRejected) as caught:
                self.send(rid='request-0006', text='대화형')
        self.assertEqual(str(caught.exception), chat.CLAUDE_EXTERNAL)

    def test_question_card_attach_failures_type_nothing(self):
        # "질문 불러오기" still attaches a background session; its failures reach the card.
        cases = [({'allowed': False, 'reason': '연결 계획을 만들 수 없습니다.'}, None, '연결 계획을 만들 수 없습니다.'),
                 ({'allowed': True, 'id': 'plan-1'}, RuntimeError('터미널 실행 실패'), '터미널 실행 실패'),
                 ({'allowed': True, 'id': 'plan-1'}, None, '준비되지 않았습니다')]
        self.terms.chunks = [{'after': 0, 'alive': False}]
        for plan, error, reason in cases:
            with self.subTest(reason=reason):
                native = self.flow.native_of(self.chat.resolve(CLAUDE_REF))
                launch = {'side_effect': error} if error else {
                    'return_value': {'terminal': {'id': TERMINAL_ID, 'nativeSource': native}}}
                with patch.object(self.flow, 'plan', return_value=plan), patch.object(self.flow, 'launch', **launch):
                    with self.assertRaises(chat.PromptRejected) as caught:
                        self.chat.prompt({'source': CLAUDE_REF, 'action': 'open', 'requestId': 'prompt-0003'})
                self.assertIn(reason, str(caught.exception))
                self.assertEqual(caught.exception.code, 'terminal_unavailable')
                self.assertEqual((self.terms.pastes, self.terms.keys), ([], []))
                self.assertEqual(self.records(), [])

    def test_interactive_without_board_terminal_is_external_and_not_reserved(self):
        self.kind('interactive')
        with patch.object(self.flow, 'plan') as plan:
            self.assertEqual(self.rejected(), chat.CLAUDE_EXTERNAL)
        plan.assert_not_called()
        self.assertEqual(self.terms.pastes, [])
        self.assertEqual(self.records(), [])
        # Nothing was reserved, so the same request can be delivered once the board owns a terminal.
        self.terminal()
        self.assertEqual(self.send()['status'], 'accepted')
        self.assertEqual(len(self.terms.pastes), 1)

    def test_a_held_terminal_attaching_again_takes_no_send_until_it_is_back(self):
        row = self.terminal()
        row['holdName'] = 'sh-0123456789abcdef'
        waiting = Path(self.flow.transfers.hold_waiting) / row['holdName']
        waiting.parent.mkdir(parents=True)
        waiting.touch()
        self.assertIn('다시 연결하는 중', self.rejected())
        self.assertEqual(self.terms.pastes, [])
        self.assertEqual(self.records(), [], 'nothing reserved: the same request goes once it is back')
        waiting.unlink()
        self.assertEqual(self.send()['status'], 'accepted')
        self.assertEqual(len(self.terms.pastes), 1)

    def test_a_windows_claude_background_session_is_attached_like_a_mac_one(self):
        # A running PC background session attaches by its job id (windows_runtime.terminal_plan):
        # 보내기, the question card and a slash command open that exact session first.
        self.board.hosts[0]['platform'] = 'windows'
        try:
            state = self.state()
            self.assertEqual((state['capability']['supported'], state['capability']['reason']), (True, None))
            self.assertNotIn('action', state['capability'])
            self.assertTrue(state['capability']['attachments'], 'a PC session takes files as well')
            self.assertTrue(state['promptOpenable'])
            opened = []

            def attach(ref, source, request_id):
                opened.append((ref['id'], source['kind'], request_id))
                return self.terminal()
            with patch.object(self.chat, '_open_claude_terminal', side_effect=attach):
                self.assertEqual(self.send(rid='request-0004', text='PC 확인')['status'], 'unknown')
                self.assertEqual(self.send(rid='request-0005', text='두 번째')['status'], 'unknown')
            self.assertEqual(opened, [(CLAUDE_REF['id'], 'background', 'request-0004')])
            self.assertEqual(self.terms.pastes, [(TERMINAL_ID, 'PC 확인', True), (TERMINAL_ID, '두 번째', True)])
            # Waiting for the user with that terminal open: it still takes a reply.
            self.phase = 'needs_input'
            self.assertTrue(self.state()['capability']['supported'])
            # The question card attaches through the same plan as the terminal button.
            self.terms.rows = []
            self.terms.chunks = [{'after': 10, 'alive': True}, {'after': 25, 'alive': True}, {'after': 25, 'alive': True}]
            self.terms.screen = CLAUDE_QUESTION
            with patch.object(self.flow, 'plan', return_value={'allowed': True, 'id': 'plan-1'}) as plan, \
                    patch.object(self.flow, 'launch', side_effect=lambda *a: {'terminal': self.terminal()}):
                result = self.chat.prompt({'source': CLAUDE_REF, 'action': 'open', 'requestId': 'prompt-0001'})
            self.assertEqual(plan.call_args.args[0]['target'], {'host': HOST['name'], 'agent': 'claude', 'account': 'claude:default'})
            self.assertEqual(result['prompt']['terminalId'], TERMINAL_ID)
            # Sending also resumes a stored PC conversation, through the same checked plan.
            self.terms.rows = []
            self.kind('interactive')
            self.terms.screen = ''
            with patch.object(self.chat, '_open_claude_terminal', side_effect=attach):
                self.assertEqual(self.send(rid='request-0006', text='대화형')['status'], 'unknown')
            self.assertEqual(opened[-1], (CLAUDE_REF['id'], 'interactive', 'request-0006'))
            self.assertEqual(len(self.terms.pastes), 3)
        finally:
            self.board.hosts[0].pop('platform')

    def test_a_windows_claude_conversation_takes_input_through_its_resumed_board_terminal(self):
        self.board.hosts[0]['platform'] = 'windows'
        self.kind('interactive')
        try:
            # No terminal yet: its terminal button resumes it on the PC (or says it still runs there).
            state = self.state()
            self.assertEqual(state['capability'], {'supported': False, 'attachments': True,
                                                   'reason': chat.CLAUDE_WINDOWS_OPEN, 'action': 'open_terminal'})
            self.assertFalse(state['promptOpenable'])
            with patch.object(self.flow, 'plan', return_value={'allowed': False, 'reason': '원본 PC에서 실행 중입니다.'}) as plan:
                with self.assertRaises(chat.SendRejected) as caught:
                    self.send()
            self.assertEqual(plan.call_args.args[0]['source']['sessionId'], CLAUDE_SID)
            self.assertEqual((str(caught.exception), caught.exception.code), ('원본 PC에서 실행 중입니다.', 'terminal_unavailable'))
            self.assertEqual((self.terms.pastes, self.records()), ([], []))
            # Resumed in a board terminal: the text is pasted there, like a Mac session.
            self.terminal(kind='interactive')
            state = self.state()
            self.assertTrue(state['capability']['supported'])
            self.assertTrue(state['capability']['attachments'], 'a PC session takes files as well')
            result = self.send()
            self.assertEqual(result['status'], 'unknown')
            self.assertTrue(result['receipt']['acknowledged'])
            self.assertFalse(result['receipt']['readbackConfirmed'])
            self.assertEqual(len(self.terms.pastes), 1)
            self.assertNotIn(('chat', 'send'), self.calls)
            # A menu on that screen is still answered only from what it shows.
            self.terms.screen = CLAUDE_PERMISSION
            self.assertEqual(self.rejected(rid='request-0002'), chat.CLAUDE_BLOCKED)
            self.assertIsNotNone(self.state()['prompt'])
        finally:
            self.board.hosts[0].pop('platform')

    def test_a_new_session_terminal_linked_by_start_time_never_takes_a_paste(self):
        # A 새 세션 terminal linked by start time may run another session: it is shown, not typed into.
        self.kind('interactive')
        self.terminal()['linkConfidence'] = 'estimated'
        with patch.object(self.flow, 'plan') as plan:
            self.assertEqual(self.rejected(), chat.CLAUDE_EXTERNAL)
        plan.assert_not_called()
        self.assertEqual(self.terms.pastes, [])
        self.assertEqual(self.records(), [])
        self.assertFalse(self.state()['capability']['supported'])

    def test_selection_menu_on_screen_or_unknown_state_never_types_into_terminal(self):
        self.terminal()
        self.phase = 'needs_input'
        # The same parse_menu that feeds the web answers decides the block, with or without a cursor.
        for menu in ('Do you want to proceed?\n❯ 1. Yes\n  2. No', CLAUDE_PERMISSION, CLAUDE_BOXED, CLAUDE_QUESTION,
                     CLAUDE_PERMISSION.replace('❯ 1.', '  1.'), '│ ❯ 1. Yes, allow once │\n│   2. No │'):
            with self.subTest(menu=menu):
                self.terms.screen = menu
                with patch.object(self.flow, 'plan') as plan:
                    self.assertEqual(self.rejected(), chat.CLAUDE_BLOCKED)
                plan.assert_not_called()
                self.assertEqual(self.terms.pastes, [])
                self.assertEqual(self.records(), [])
        with patch.object(self.terms, 'capture', side_effect=RuntimeError('fixture capture')):
            self.assertNotIn('fixture', self.rejected())
        self.assertEqual(self.terms.pastes, [])
        self.phase = 'idle'
        self.flow.transfers.rpc = lambda *a, **k: (_ for _ in ()).throw(RuntimeError('fixture host offline'))
        self.assertNotIn('fixture', self.rejected())
        self.assertEqual(self.terms.pastes, [])
        self.assertEqual(self.records(), [])

    def test_terminal_control_characters_are_rejected_before_any_paste(self):
        self.terminal()
        for text in ('앞\x1b[201~뒤', '종료\x03', '지우기\x7f'):
            with self.subTest(text=repr(text)):
                with self.assertRaises(chat.SendRejected) as caught:
                    self.send(rid='request-ctrl-' + str(len(text)), text=text)
                self.assertEqual(caught.exception.status, 400)
        self.assertEqual(self.terms.pastes, [])
        self.assertEqual(self.records(), [])
        self.assertEqual(self.send(rid='request-tabs', text='첫 줄\n\t둘째 줄')['status'], 'accepted')

    def test_waiting_session_without_menu_takes_a_reply(self):
        self.terminal()
        self.phase = 'needs_input'
        self.terms.screen = '● 작업을 마쳤습니다. 다음에 무엇을 할까요?\n\n> '
        self.assertEqual(self.send(text='다음 단계 진행해')['status'], 'accepted')
        self.assertEqual(self.terms.pastes, [(TERMINAL_ID, '다음 단계 진행해', True)])
        self.assertEqual(self.terms.log[-3:], ['capture', 'paste', 'capture'])
        # A numbered list in the answer above the input line is not a menu (the old regex
        # blocked any "> 1." on screen; only a menu ending the screen blocks now).
        self.terms.screen = ANSWER_WITH_LIST.replace('  1. 테스트', '> 1. 테스트')
        self.assertEqual(self.send(rid='request-0002', text='2번')['status'], 'accepted')
        self.assertEqual(len(self.terms.pastes), 2)

    def test_input_not_sent_releases_reservation_and_rejects(self):
        self.terminal()
        self.terms.paste_error = terminal.InputNotSent('터미널에 붙여넣지 못했습니다.')
        self.assertEqual(self.rejected(), '터미널에 붙여넣지 못했습니다.')
        self.assertEqual(self.records(), [])
        self.terms.paste_error = None
        self.assertEqual(self.send()['status'], 'accepted')
        self.assertEqual(len(self.terms.pastes), 2)
        self.assertEqual(len(self.records()), 1)

    def test_paste_failure_after_reservation_is_unknown_and_never_resent(self):
        self.terminal()
        self.terms.paste_error = RuntimeError('fixture private enter failure')
        result = self.send()
        self.assertEqual(result['status'], 'unknown')
        self.assertFalse(result['receipt']['confirmed'])
        self.assertFalse(result['receipt']['acknowledged'])
        self.assertNotIn('fixture private', json.dumps(result))
        self.terms.paste_error = None
        self.assertEqual(self.send()['status'], 'unknown')
        self.assertEqual(len(self.terms.pastes), 1)
        self.assertEqual(len(self.records()), 1)
        self.assertEqual(self.state(requestId='request-0001')['receipts'][0]['status'], 'unknown')

    def test_watcher_read_serves_the_local_ledger_receipt_from_cache(self):
        self.terminal()
        self.chat.cache.clear()
        self.send()
        self.messages = [{'role': 'user', 'text': '안녕하세요', 'ts': int(time.time())}]
        watched = self.chat.state({'source': CLAUDE_REF}, watching=True)
        self.assertEqual([r['requestId'] for r in watched['receipts']], ['request-0001'])
        reads = self.calls.count(('chat', 'read'))
        receipt = self.chat.state({'source': CLAUDE_REF, 'requestId': 'request-0001'})['receipts'][0]
        self.assertEqual(self.calls.count(('chat', 'read')), reads)
        # The Claude receipt is still the board's own ledger judgment against the read messages.
        self.assertEqual(receipt['status'], 'accepted')
        self.assertTrue(receipt['readbackConfirmed'])
        self.assertEqual(receipt, watched['receipts'][0])
        missing = self.chat.state({'source': CLAUDE_REF, 'requestId': 'request-9999'})['receipts'][0]
        self.assertEqual(self.calls.count(('chat', 'read')), reads + 1)
        self.assertEqual(missing['status'], 'unknown')

    def test_windows_restart_receipt_preserves_same_second_transcript_order(self):
        from windows_collector import _claude_rows

        self.chat.boot = ('a' * 16, 1700000000.125)
        source = {**CLAUDE_REF, 'sessionId': CLAUDE_SID}
        old = {'type': 'assistant', 'uuid': 'old', 'timestamp': '2023-11-14T22:13:19.750Z',
               'message': {'content': '이전 응답'}}
        origin = self.chat._restart_origin(source, _claude_rows([old]), '익명 입력')
        self.assertIsNotNone(origin)
        same_second_after_boot = {**old, 'timestamp': '2023-11-14T22:13:20.250Z'}
        self.assertIsNone(self.chat._restart_origin(source, _claude_rows([same_second_after_boot]), '익명 입력'))
        self.kind('interactive')
        self.terminal(kind='interactive')
        pairs = (
            (1700000001.25, 1700000002000, 1700000003000),
            (1700000004.25, 1700000004500, 1700000004750),
        )
        fixture_rpc = self.flow.transfers.rpc

        def rpc(host, op, args, timeout):
            result = fixture_rpc(host, op, args, timeout)
            if args['action'] == 'capabilities':
                return {**result, 'messages': _claude_rows([old])}
            if expect_reply:
                now[0] = 1700000006.0
                return {**result, 'messages': _claude_rows(entries)}
            return result

        with patch.dict(self.board.hosts[0], platform='windows'), patch.object(self.flow.transfers, 'rpc', rpc):
            for index, (sent, user_at, reply_at) in enumerate(pairs):
                request_id = f'request-00{index:02}'
                path = self.chat._claude_record_path(source, request_id, windows=True)
                now = [sent]
                entries = [old, {'type': 'user', 'uuid': 'user', 'timestamp': user_at,
                                 'message': {'content': '익명 입력'}},
                           {'type': 'assistant', 'uuid': 'reply', 'timestamp': reply_at,
                            'message': {'content': '익명 답변'}}]
                expect_reply = index == 0
                with patch.object(chat.time, 'time', side_effect=lambda: now[0]):
                    sent_receipt = self.send(rid=request_id, text='익명 입력')['receipt']
                    self.assertIs(sent_receipt['responseObserved'], expect_reply)
                    if expect_reply:
                        receipt = sent_receipt
                    else:
                        expect_reply = True
                        state = self.state(requestId=request_id)
                        receipt = state['receipts'][0]
                        messages = state['messages'][-2:]
                        self.assertEqual([row['ts'] for row in messages], [user_at // 1000, reply_at // 1000])
                        self.assertTrue(all('transcriptAt' not in row for row in messages))
                self.assertTrue(receipt['readbackConfirmed'])
                self.assertTrue(receipt['responseObserved'])
                record = json.loads(path.read_text())
                proof = record['boardRestart']
                self.assertEqual((proof['userAt'], proof['replyAt']), (user_at / 1000, reply_at / 1000))
        self.assertEqual(len(self.terms.pastes), 2)
        record['boardRestart'] = origin

        queue = {'type': 'attachment', 'uuid': 'queued', 'timestamp': 1700000004500,
                 'attachment': {'type': 'queued_command', 'origin': {'kind': 'human'}, 'prompt': '익명 입력'}}
        early_user = {**entries[1], 'timestamp': 1700000004125}
        same_time_reply = {**entries[2], 'timestamp': entries[1]['timestamp']}
        cases = ([early_user, entries[2]], [entries[1], same_time_reply, entries[2]], [queue, entries[2]],
                 [entries[1], {**queue, 'attachment': {**queue['attachment'], 'prompt': '다른 입력'}}, entries[2]])
        for transcript in cases:
            with patch.object(chat.time, 'time', return_value=1700000006.0):
                self.assertFalse(self.chat._record_restart_reply(record, source, _claude_rows(transcript)))

    def test_windows_restart_receipt_uses_full_collector_fingerprint(self):
        from windows_collector import _claude_messages

        self.chat.boot = ('a' * 16, 1700000000.125)
        self.kind('interactive')
        self.terminal(kind='interactive')
        source = {**CLAUDE_REF, 'sessionId': CLAUDE_SID}
        text = '가' * 3997 + '나  다'
        old = {'type': 'assistant', 'uuid': 'old', 'timestamp': 1700000000000,
               'message': {'content': '이전 응답'}}
        user = {'type': 'user', 'uuid': 'user', 'timestamp': 1700000001500,
                'message': {'content': f'<pasted_content>{text}</pasted_content>'}}
        other = {**user, 'uuid': 'other', 'message': {'content': text[:-1] + '라'}}
        reply = {'type': 'assistant', 'uuid': 'reply', 'timestamp': 1700000001750,
                 'message': {'content': '익명 답변'}}
        fixture_rpc = self.flow.transfers.rpc

        def rpc(host, op, args, timeout):
            result = fixture_rpc(host, op, args, timeout)
            if args['action'] == 'capabilities':
                return {**result, 'messages': _claude_messages([old])}
            now[0] = 1700000002.0
            return {**result, 'messages': _claude_messages(entries)}

        cases = (([old, user, reply], True), ([old, other, reply], False), ([old, user, other, reply], False))
        with patch.dict(self.board.hosts[0], platform='windows'), patch.object(self.flow.transfers, 'rpc', rpc):
            for index, (entries, proven) in enumerate(cases):
                with self.subTest(proven=proven, transcript=index):
                    request_id = f'request-long-{index}'
                    now = [1700000001.25]
                    with patch.object(chat.time, 'time', side_effect=lambda: now[0]):
                        self.send(rid=request_id, text=text)
                    path = self.chat._claude_record_path(source, request_id, windows=True)
                    proof = json.loads(path.read_text())['boardRestart']
                    self.assertEqual('observedAt' in proof, proven)
                    if proven:
                        self.assertEqual(proof['inputHash'], _claude_messages(entries)[1]['bodyHash'])

    def test_receipt_readback_matches_collapsed_opening_text_of_new_user_message(self):
        self.terminal()
        long_tail = '가' * 300
        self.send(text='안녕  하세요\n확인 ' + long_tail)
        same, now = '안녕 하세요 확인 ' + long_tail, int(time.time())
        cases = [([{'role': 'user', 'text': same, 'ts': now}], True),
                 ([{'role': 'user', 'text': same[:200] + ' 원본 기록에서 잘린 뒷부분', 'ts': now}], True),
                 ([{'role': 'assistant', 'text': same, 'ts': now}], False),
                 ([{'role': 'user', 'text': same, 'ts': now - 60}], False),
                 ([{'role': 'user', 'text': same, 'ts': None}], False),
                 ([{'role': 'user', 'text': '다른 메시지', 'ts': now}], False)]
        for index, (messages, confirmed) in enumerate(cases):
            with self.subTest(case=index):
                self.messages = messages
                receipt = self.state(requestId='request-0001')['receipts'][0]
                self.assertEqual(receipt['status'], 'accepted')
                self.assertTrue(receipt['confirmed'])
                self.assertIs(receipt['readbackConfirmed'], confirmed)
                self.assertIs(receipt['currentSnapshotConfirmed'], confirmed)
        missing = self.state(requestId='request-9999')['receipts'][0]
        self.assertEqual(missing['status'], 'unknown')
        self.assertFalse(missing['confirmed'])
        self.assertEqual(len(self.terms.pastes), 1)

    def test_receipt_readback_matches_the_words_claude_code_recorded_for_an_image(self):
        # The board pastes "본문\n첨부 파일: <경로>"; Claude Code records the image path as
        # "[Image #1]" (before, after or instead of the words) and drops the line.
        self.terminal()
        uploaded = self.chat.upload(CLAUDE_REF, 'shot.png', b'\x89PNG\r\n\x1a\nfixture')['attachment']
        self.send(text='코덱스로 이어서 하려는데 여기서 막힘', attachments=[uploaded['id']])
        self.send(rid='request-0002', text='', attachments=[uploaded['id']])
        image = {'id': None, 'name': '이미지', 'type': 'image/*', 'size': None, 'kind': 'image', 'source': 'native'}
        now = int(time.time())
        cases = [('request-0001', '[Image #1]코덱스로 이어서 하려는데 여기서 막힘', [image], True),
                 ('request-0001', '[Image #1] 코덱스로   이어서 하려는데\n여기서 막힘', [image], True),
                 ('request-0001', '코덱스로 이어서 하려는데 여기서 막힘 [Image #1]', [image], True),
                 ('request-0001', '코덱스로 이어서 하려는데 여기서 막힘\n첨부 파일: ' + uploaded['path'], [], True),
                 ('request-0001', '[Image #1]코덱스로 이어서 하려는데 여기서 막힘 그리고 더', [image], False),
                 ('request-0001', '[Image #1]다른 메시지', [image], False),
                 ('request-0002', '[Image #1]', [image], True),
                 ('request-0002', '[이미지 첨부]', [image], True),
                 ('request-0002', '[Pasted text #1 +12 lines]', [], False)]
        for index, (rid, text, files, confirmed) in enumerate(cases):
            with self.subTest(case=index):
                self.messages = [{'role': 'user', 'text': text, 'ts': now, 'attachments': files}]
                receipt = self.state(requestId=rid)['receipts'][0]
                self.assertEqual(receipt['status'], 'accepted')
                self.assertIs(receipt['readbackConfirmed'], confirmed)
        # Only hashes of the words are kept, never the words or the path.
        saved = ''.join(path.read_text() for path in self.records())
        self.assertNotIn('코덱스', saved)
        self.assertNotIn(uploaded['path'], saved)

    def test_unknown_paste_result_is_accepted_once_the_transcript_shows_the_message(self):
        self.terminal()
        self.terms.paste_error = RuntimeError('fixture enter failure')
        self.assertEqual(self.send(text='확인해 주세요')['status'], 'unknown')
        now = int(time.time())
        self.messages = [{'role': 'user', 'text': '다른 메시지', 'ts': now}]
        self.assertEqual(self.state(requestId='request-0001')['receipts'][0]['status'], 'unknown')
        self.messages = [{'role': 'user', 'text': '확인해 주세요', 'ts': now - 60}]
        self.assertEqual(self.state(requestId='request-0001')['receipts'][0]['status'], 'unknown',
                         'a message from before the send is not this one')
        self.messages = [{'role': 'user', 'text': '확인해 주세요', 'ts': now}]
        receipt = self.state(requestId='request-0001')['receipts'][0]
        self.assertEqual(receipt['status'], 'accepted')
        self.assertTrue(receipt['confirmed'])
        self.assertTrue(receipt['readbackConfirmed'])
        self.assertEqual(len(self.terms.pastes), 1, 'and nothing was sent again')
        # A short message is matched whole: a longer one that starts the same is another message.
        self.assertEqual(self.send(rid='request-0002', text='확인')['status'], 'unknown')
        self.messages = [{'role': 'user', 'text': '확인해 주세요', 'ts': now}]
        self.assertEqual(self.state(requestId='request-0002')['receipts'][0]['status'], 'unknown')
        self.messages = [{'role': 'user', 'text': '확인', 'ts': now}]
        self.assertEqual(self.state(requestId='request-0002')['receipts'][0]['status'], 'accepted')

    def test_attachment_paths_are_pasted_as_separate_lines(self):
        self.terminal()
        uploaded = self.chat.upload(CLAUDE_REF, 'memo.txt', b'fixture')['attachment']
        result = self.send(text='파일 확인', attachments=[uploaded['id']])
        self.assertEqual(self.terms.pastes[0][1], '파일 확인\n첨부 파일: ' + uploaded['path'])
        self.assertEqual(result['receipt']['attachments'][0]['name'], 'memo.txt')
        self.assertNotIn('path', result['receipt']['attachments'][0])
        self.assertNotIn(uploaded['path'], self.records()[0].read_text())
        self.send(rid='request-0002', text='', attachments=[uploaded['id']])
        self.assertEqual(self.terms.pastes[1][1], '첨부 파일: ' + uploaded['path'])

    def test_a_windows_claude_session_takes_a_file_the_pc_stored_as_its_windows_path_line(self):
        # The PC stores the upload itself (windows_attachments) and names its own path; the paste
        # carries that path, backslashes and all, as a Mac session's line.
        self.board.hosts[0]['platform'] = 'windows'
        uploads, original = [], self.flow.transfers.rpc

        def rpc(host, op, args, timeout):
            if op != 'attachment':
                return original(host, op, args, timeout)
            uploads.append({key: value for key, value in args.items() if key != 'data'})
            stored = attachments.receive(args)
            return {**stored, 'path': 'C:\\Users\\example\\project\\' + stored['relativePath'].replace('/', '\\')}
        self.flow.transfers.rpc = rpc
        try:
            self.terminal()
            self.assertTrue(self.state()['capability']['attachments'])
            uploaded = self.chat.upload(CLAUDE_REF, 'shot.png', b'\x89PNG\r\n\x1a\nfixture')['attachment']
            self.assertEqual(uploads[0]['source'], {'host': 'local', 'agent': 'claude', 'home': None,
                                                   'id': CLAUDE_REF['id'], 'sessionId': CLAUDE_SID})
            self.assertEqual(uploads[0]['cwd'], str(self.project))
            result = self.send(text='PC 화면 확인', attachments=[uploaded['id']])
            self.assertEqual(result['status'], 'unknown')
            self.assertEqual(self.terms.pastes, [(TERMINAL_ID, 'PC 화면 확인\n첨부 파일: ' + uploaded['path'], True)])
            self.assertTrue(uploaded['path'].startswith('C:\\Users\\example\\project\\.'))
            self.assertEqual(result['receipt']['attachments'][0]['name'], 'shot.png')
        finally:
            self.board.hosts[0].pop('platform')

    # ---------- menus answered from the web ----------
    def answer(self, number, fingerprint=None, rid='answer-0001', source=CLAUDE_REF):
        if fingerprint is None:
            fingerprint = chat.parse_menu(CLAUDE_PERMISSION)['fingerprint']
        return self.chat.prompt({'source': source, 'action': 'answer', 'fingerprint': fingerprint,
                                 'number': number, 'requestId': rid})

    def refused(self, *args, **kwargs):
        with self.assertRaises(chat.PromptRejected) as caught:
            self.answer(*args, **kwargs)
        self.assertEqual(caught.exception.status, 409)
        return caught.exception

    def test_state_reports_the_board_terminal_menu_and_whether_one_can_be_opened(self):
        state = self.state()
        self.assertIsNone(state['prompt'])
        self.assertTrue(state['promptOpenable'])
        self.terminal()
        self.terms.screen = CLAUDE_PERMISSION
        state = self.state()
        self.assertFalse(state['promptOpenable'])
        prompt = state['prompt']
        self.assertEqual(prompt['terminalId'], TERMINAL_ID)
        self.assertEqual(prompt['agent'], 'claude')
        self.assertEqual(prompt['current'], 1)
        self.assertFalse(prompt['multi'])
        self.assertEqual(prompt['fingerprint'], chat.parse_menu(CLAUDE_PERMISSION)['fingerprint'])
        self.assertEqual([o['number'] for o in prompt['options']], [1, 2, 3])
        self.assertEqual(set(prompt), {'question', 'options', 'current', 'multi', 'fingerprint', 'terminalId', 'agent'})
        # Displayed text is redacted like messages, while the fingerprint stays the screen's.
        secret = CLAUDE_PERMISSION.replace('rm -rf build', 'curl -H "Authorization: Bearer abcdefghijklmnop"')
        self.terms.screen = secret
        prompt = self.state()['prompt']
        self.assertIn('[redacted]', prompt['question'])
        self.assertNotIn('abcdefghijklmnop', json.dumps(prompt))
        self.assertEqual(prompt['fingerprint'], chat.parse_menu(secret)['fingerprint'])
        for screen, error in (('● 완료했습니다.\n\n> ', None), (CLAUDE_PERMISSION, RuntimeError('fixture capture'))):
            with self.subTest(screen=screen[:8], error=error):
                self.terms.screen, self.terms.capture_error = screen, error
                state = self.state()
                self.assertIsNone(state['prompt'])
                self.assertTrue(state['capability']['supported'])
        self.terms.capture_error = None
        self.terms.rows = []
        self.kind('interactive')
        state = self.state()
        self.assertIsNone(state['prompt'])
        self.assertFalse(state['promptOpenable'])
        self.kind('background')
        with patch.object(self.terms, 'list', side_effect=RuntimeError('fixture terminal state')):
            state = self.state()
        self.assertIsNone(state['prompt'])
        self.assertFalse(state['promptOpenable'])
        self.assertEqual(self.terms.keys, [])

    def test_open_attaches_a_background_session_once_then_reads_its_menu(self):
        self.terms.chunks = [{'after': 10, 'alive': True}, {'after': 25, 'alive': True}, {'after': 25, 'alive': True}]
        self.terms.screen = CLAUDE_QUESTION
        def launch(plan_id, request_id):
            self.terms.log.append('launch')
            return {'terminal': self.terminal()}
        with patch.object(self.flow, 'plan', return_value={'allowed': True, 'id': 'plan-1'}) as plan, \
                patch.object(self.flow, 'launch', side_effect=launch) as launched:
            self.assertTrue(self.state()['promptOpenable'])
            result = self.chat.prompt({'source': CLAUDE_REF, 'action': 'open', 'requestId': 'prompt-0001'})
            launched.assert_called_once_with('plan-1', 'chat_' + hashlib.sha256(b'prompt-0001').hexdigest()[:40])
            self.assertEqual(result['prompt']['terminalId'], TERMINAL_ID)
            self.assertEqual(result['prompt']['options'][0]['detail'], 'A 설명')
            self.assertEqual(self.terms.log[-1], 'capture')
            # The attached terminal is reused; a request id is optional for opening.
            again = self.chat.prompt({'source': CLAUDE_REF, 'action': 'open'})
            self.assertEqual(again['prompt']['fingerprint'], result['prompt']['fingerprint'])
            plan.assert_called_once()
            launched.assert_called_once()
            self.assertFalse(self.state()['promptOpenable'])
        self.terms.screen = '> '
        self.assertEqual(self.chat.prompt({'source': CLAUDE_REF, 'action': 'open'}), {'prompt': None})
        self.assertEqual(self.terms.keys, [])
        self.assertEqual(self.terms.pastes, [])

    def test_open_without_an_attachable_terminal_is_refused(self):
        self.kind('interactive')
        with patch.object(self.flow, 'plan') as plan:
            with self.assertRaises(chat.PromptRejected) as caught:
                self.chat.prompt({'source': CLAUDE_REF, 'action': 'open'})
        plan.assert_not_called()
        self.assertEqual((caught.exception.status, caught.exception.code), (409, 'terminal_required'))
        self.kind('background')
        with patch.object(self.flow, 'plan', return_value={'allowed': False, 'reason': '연결 계획 거절'}):
            with self.assertRaises(chat.PromptRejected) as caught:
                self.chat.prompt({'source': CLAUDE_REF, 'action': 'open', 'requestId': 'prompt-0002'})
        self.assertEqual(str(caught.exception), '연결 계획 거절')
        self.assertEqual(caught.exception.code, 'terminal_unavailable')
        for data in ({'action': 'close'}, {'action': 'open', 'requestId': 'bad id'},
                     {'action': 'answer', 'fingerprint': 'f' * 64, 'number': 1}):
            with self.subTest(data=data), self.assertRaises(ValueError) as caught:
                self.chat.prompt({'source': CLAUDE_REF, **data})
            self.assertNotIsInstance(caught.exception, chat.PromptRejected)

    def test_answer_moves_the_cursor_presses_enter_and_confirms_on_the_next_screen(self):
        self.terminal()
        cases = [  # screen before, number, keys, screen after, status
            (CLAUDE_PERMISSION, 3, ['Down', 'Down', 'Enter'], '● 삭제했습니다.\n\n> ', 'answered'),
            (CLAUDE_PERMISSION, 1, ['Enter'], '', 'answered'),
            (CLAUDE_PERMISSION.replace('❯ 1.', '  1.').replace('   2. Yes,', ' ❯ 2. Yes,'), 1, ['Up', 'Enter'],
             '> ', 'answered'),
            (CLAUDE_PERMISSION, 2, ['Down', 'Enter'], CLAUDE_QUESTION, 'answered'),
            (CLAUDE_PERMISSION, 2, ['Down', 'Enter'], CLAUDE_PERMISSION.replace('❯ 1.', '  1.').replace('   2. Yes,', ' ❯ 2. Yes,'),
             'unconfirmed'),
        ]
        for index, (before, number, keys, after, status) in enumerate(cases):
            with self.subTest(case=index):
                self.terms.screens = [before, after]
                with patch.object(chat.time, 'sleep') as sleep:
                    result = self.answer(number, rid='answer-%04d' % index)
                sleep.assert_called_once_with(0.6)
                self.assertEqual(self.terms.keys[-1], (TERMINAL_ID, keys))
                self.assertEqual(result['status'], status)
                self.assertEqual(result['requestId'], 'answer-%04d' % index)
                self.assertEqual(result['number'], number)
                expected = chat.parse_menu(after)
                if expected is None:
                    self.assertIsNone(result['prompt'])
                    self.assertIsNone(result['reason'])
                else:
                    self.assertEqual(result['prompt']['fingerprint'], expected['fingerprint'])
                    self.assertEqual(result['prompt']['terminalId'], TERMINAL_ID)
        self.assertEqual(chat.PROMPT_SETTLE, 0.6)
        self.assertIsNotNone(result['reason'])
        self.assertEqual(self.terms.pastes, [])

    def test_same_request_id_returns_the_saved_answer_without_pressing_again(self):
        self.terminal()
        self.terms.screens = [CLAUDE_PERMISSION, '> ']
        with patch.object(chat.time, 'sleep'):
            first = self.answer(2)
            log = list(self.terms.log)
            self.assertEqual(self.answer(2), first)
        self.assertEqual(len(self.terms.keys), 1)
        self.assertEqual(self.terms.log, log)
        with self.assertRaises(ValueError) as caught:
            self.answer(3)
        self.assertEqual(caught.exception.code, 'prompt_request_conflict')
        self.assertEqual(len(self.terms.keys), 1)
        # Durable receipts remain after later questions; no memory eviction re-enables input.
        with patch.object(chat.time, 'sleep'):
            for rid in ('answer-0002', 'answer-0003'):
                self.terms.screens = [CLAUDE_PERMISSION, '> ']
                self.answer(1, rid=rid)
        self.assertEqual(self.chat.prompt({'source': CLAUDE_REF, 'action': 'status',
                                         'requestId': 'answer-0001'})['status'], 'answered')

    def test_answer_receipt_survives_chat_restart_and_terminal_disappearance(self):
        self.terminal()
        self.terms.screens = [CLAUDE_PERMISSION, '> ']
        with patch.object(chat.time, 'sleep'):
            self.assertEqual(self.answer(2)['status'], 'answered')
        self.chat = chat.Chat(self.board, self.flow, self.root)
        self.terms.rows = []
        self.assertEqual(self.answer(2)['status'], 'answered')
        self.assertEqual(self.chat.prompt({'source': CLAUDE_REF, 'action': 'status',
                                          'requestId': 'answer-0001'})['status'], 'answered')
        self.assertEqual(len(self.terms.keys), 1)

    def test_prompt_status_is_readonly_even_offline_and_never_attaches(self):
        self.board.state['local']['ok'] = False
        with patch.object(self.chat, '_prompt_terminal', side_effect=AssertionError('terminal lookup')), \
             patch.object(self.flow, 'launch', side_effect=AssertionError('launch')):
            receipt = self.chat.prompt({'source': CLAUDE_REF, 'action': 'status', 'requestId': 'answer-0001'})
        self.assertEqual(receipt['status'], 'not_found')
        self.assertEqual(self.terms.keys, [])

    def test_finish_failure_keeps_durable_reservation_and_never_retries(self):
        from prompt_receipts import PromptReceiptError
        self.terminal()
        self.terms.screens = [CLAUDE_PERMISSION, '> ']
        with patch.object(chat.time, 'sleep'), \
             patch.object(self.chat.prompt_receipts, 'finish', side_effect=PromptReceiptError()):
            result = self.answer(2)
        self.assertEqual((result['status'], result['reasonCode']), ('unconfirmed', 'receipt_write_failed'))
        self.chat = chat.Chat(self.board, self.flow, self.root)
        self.assertEqual(self.answer(2)['status'], 'unconfirmed')
        self.assertEqual(len(self.terms.keys), 1)

    def test_changed_or_unanswerable_menus_never_press_keys(self):
        self.terminal()
        fingerprint = chat.parse_menu(CLAUDE_PERMISSION)['fingerprint']
        cases = [
            (CLAUDE_PERMISSION.replace('rm -rf build', 'rm -rf src'), 1, '질문이 바뀌었거나'),
            ('● 완료했습니다.\n\n> ', 1, '질문이 바뀌었거나'),
            (CLAUDE_PERMISSION, 4, '없는 선택지'),
            (CLAUDE_PERMISSION, 0, '없는 선택지'),
            (CLAUDE_PERMISSION.replace('❯ 1.', '  1.'), 2, '현재 선택 위치'),
        ]
        for screen, number, reason in cases:
            with self.subTest(reason=reason, number=number):
                self.terms.screen = screen
                exc = self.refused(number, fingerprint)
                self.assertIn(reason, str(exc))
                self.assertEqual(exc.code, 'prompt_changed')
        multi = CLAUDE_QUESTION.replace('1. 옵션 A', '1. [ ] 옵션 A')
        self.terms.screen = multi
        self.assertIn('여러 개', str(self.refused(1, chat.parse_menu(multi)['fingerprint'])))
        self.terms.screen = CLAUDE_PERMISSION
        self.terms.capture_error = RuntimeError('fixture capture')
        exc = self.refused(1)
        self.assertEqual(exc.code, 'terminal_unavailable')
        self.assertNotIn('fixture', str(exc))
        self.terms.capture_error = None
        for value in ('F' * 64, 'f' * 63, None, 64):
            with self.subTest(fingerprint=value), self.assertRaises(ValueError):
                self.chat.prompt({'source': CLAUDE_REF, 'action': 'answer', 'fingerprint': value,
                                  'number': 1, 'requestId': 'answer-0001'})
        for value in (True, 1.0, '1', None):
            with self.subTest(number=value), self.assertRaises(ValueError):
                self.answer(value)
        self.assertEqual(self.terms.keys, [])
        self.assertNotIn('keys', self.terms.log)
        # Nothing was stored for refused requests: the same id answers once the menu matches.
        with patch.object(chat.time, 'sleep'):
            self.terms.screens = [CLAUDE_PERMISSION, '> ']
            self.assertEqual(self.answer(1)['status'], 'answered')
        self.terms.rows = []
        self.assertEqual(self.refused(1, rid='answer-0099').code, 'terminal_required')
        self.assertEqual(len(self.terms.keys), 1)

    def multi(self, numbers, rid='answer-0101'):
        return self.chat.prompt({'source': CLAUDE_REF, 'action': 'answer', 'requestId': rid,
                                 'fingerprint': chat.parse_menu(ASK_MULTI)['fingerprint'],
                                 'number': chat.choice_mask(numbers), 'numbers': numbers})

    def test_ask_user_question_single_choice_uses_the_menu_keys_and_requires_text_for_its_input_row(self):
        self.terminal()
        fingerprint = chat.parse_menu(ASK_SINGLE)['fingerprint']
        self.terms.screen = ASK_SINGLE
        self.assertIn('터미널에서', str(self.refused(3, fingerprint)))
        self.assertEqual(self.terms.keys, [])
        with patch.object(chat.time, 'sleep'):
            self.terms.screens = [ASK_SINGLE, ASK_MULTI]
            result = self.answer(2, fingerprint)
        self.assertEqual(result['status'], 'answered')
        self.assertEqual(self.terms.keys, [(TERMINAL_ID, ['Down', 'Enter'])])
        # The next question comes back as the new menu.
        self.assertEqual(result['prompt']['fingerprint'], chat.parse_menu(ASK_MULTI)['fingerprint'])

    def test_chat_about_this_checks_its_cursor_across_single_and_multi_menus(self):
        self.terminal()
        for i, (before, number, arrows) in enumerate((
                (ASK_SINGLE, 4, ['Down'] * 3),
                (ASK_MULTI, 5, ['Down'] * 5),
                (ask_marked(ASK_MULTI, [1]), 5, ['Down']))):
            with self.subTest(before=before), patch.object(chat.time, 'sleep'):
                focused = before.replace('❯ ', '  ').replace(f'  {number}. Chat', f'❯ {number}. Chat')
                self.terms.screens = [before, focused, '> ']
                self.terms.keys.clear()
                result = self.answer(number, chat.parse_menu(before)['fingerprint'], rid=f'answer-chat-{i}')
                self.assertEqual((result['status'], result['prompt']), ('answered', None))
                self.assertEqual(self.terms.keys, [(TERMINAL_ID, arrows), (TERMINAL_ID, ['Enter'])])
        self.terms.keys.clear()
        self.terms.screens = [ASK_SINGLE, ASK_MULTI]
        with patch.object(chat.time, 'sleep'):
            result = self.answer(4, chat.parse_menu(ASK_SINGLE)['fingerprint'], rid='answer-chat-changed')
        self.assertEqual(result['status'], 'unconfirmed')
        self.assertEqual(self.terms.keys, [(TERMINAL_ID, ['Down'] * 3)])

    def test_ask_user_question_multi_select_marks_first_and_submits_only_what_the_screen_shows(self):
        self.terminal()
        with patch.object(chat.time, 'sleep'):
            self.terms.screens = [ASK_MULTI, ask_marked(ASK_MULTI, [1, 3]), ASK_REVIEW]
            result = self.multi([3, 1])
        self.assertEqual(result['status'], 'answered')
        self.assertEqual(result['number'], 0b101)
        self.assertEqual(self.terms.keys, [(TERMINAL_ID, ['Enter', 'Down', 'Down', 'Enter', 'Down', 'Down']),
                                           (TERMINAL_ID, ['Enter'])])
        # A mark already set in the terminal is left alone; from Submit the cursor goes up.
        self.terms.keys = []
        with patch.object(chat.time, 'sleep'):
            self.terms.screens = [ask_marked(ASK_MULTI, [1]), ask_marked(ASK_MULTI, [1, 2]), ASK_REVIEW]
            self.assertEqual(self.multi([1, 2], rid='answer-0102')['status'], 'answered')
        self.assertEqual(self.terms.keys, [(TERMINAL_ID, ['Up', 'Up', 'Up', 'Enter', 'Down', 'Down', 'Down']),
                                           (TERMINAL_ID, ['Enter'])])

    def test_ask_user_question_multi_select_before_the_last_question_presses_next(self):
        self.terminal()
        with patch.object(chat.time, 'sleep'):
            self.terms.screens = [ASK_MULTI_NEXT, ask_marked(ASK_MULTI_NEXT, [2]), ASK_SINGLE]
            result = self.multi([2])
        self.assertEqual(result['status'], 'answered')
        self.assertEqual(self.terms.keys, [(TERMINAL_ID, ['Down', 'Enter', 'Down', 'Down', 'Down']),
                                           (TERMINAL_ID, ['Enter'])])
        # The next question comes back as the new menu.
        self.assertEqual(result['prompt']['fingerprint'], chat.parse_menu(ASK_SINGLE)['fingerprint'])

    def test_ask_user_question_multi_select_never_submits_unseen_marks_or_repeats(self):
        self.terminal()
        with patch.object(chat.time, 'sleep'):
            self.terms.screens = [ASK_MULTI, ask_marked(ASK_MULTI, [1])]
            result = self.multi([1, 3])
        self.assertEqual(result['status'], 'unconfirmed')
        self.assertEqual(result['reason'], chat.PROMPT_UNMARKED)
        self.assertEqual(len(self.terms.keys), 1, 'Submit is not pressed')
        self.terms.screen = ASK_MULTI
        self.assertEqual(self.multi([1, 3])['status'], 'unconfirmed')
        self.assertEqual(len(self.terms.keys), 1, 'the same request is never pressed again')
        for numbers, number in (([1, 1], 1), ([1], 2), ([], 0), ([0], 0), ([True], 1)):
            with self.subTest(numbers=numbers), self.assertRaises(ValueError):
                self.chat.prompt({'source': CLAUDE_REF, 'action': 'answer', 'requestId': 'answer-0199',
                                  'fingerprint': 'a' * 64, 'number': number or 1, 'numbers': numbers})
        self.terms.screen = ASK_MULTI
        self.assertIn('터미널에서', str(self.assertRaisesPrompt(lambda: self.multi([4], rid='answer-0103'))))
        # Numbers for a menu that is not a multiSelect question, or plain numbers for one, are refused.
        self.terms.screen = ASK_SINGLE
        self.assertRaisesPrompt(lambda: self.chat.prompt({'source': CLAUDE_REF, 'action': 'answer', 'requestId': 'answer-0104',
            'fingerprint': chat.parse_menu(ASK_SINGLE)['fingerprint'], 'number': 3, 'numbers': [1, 2]}))
        self.terms.screen = ASK_MULTI
        self.assertIn('여러 개', str(self.refused(1, chat.parse_menu(ASK_MULTI)['fingerprint'], rid='answer-0105')))
        # The cursor on "Chat about this" (one row below Submit) is not a place keys are counted from.
        self.terms.screen = ASK_MULTI.replace('❯ 1.', '  1.').replace('  5. Chat', '❯ 5. Chat')
        self.assertIn('현재 선택 위치', str(self.assertRaisesPrompt(lambda: self.multi([1], rid='answer-0106'))))
        self.assertEqual(len(self.terms.keys), 1)

    def assertRaisesPrompt(self, call):
        with self.assertRaises(chat.PromptRejected) as caught:
            call()
        return caught.exception

    def test_keys_refused_by_tmux_may_retry_but_an_unknown_delivery_never_repeats(self):
        self.terminal()
        self.terms.screen = CLAUDE_PERMISSION
        self.terms.keys_error = terminal.InputNotSent('터미널에 키를 보내지 못했습니다.')
        exc = self.refused(2)
        self.assertEqual((str(exc), exc.code), ('터미널에 키를 보내지 못했습니다.', 'terminal_unavailable'))
        self.assertEqual(self.chat.prompt({'source': CLAUDE_REF, 'action': 'status',
                                         'requestId': 'answer-0001'})['status'], 'not_found')
        self.terms.keys_error = RuntimeError('fixture tmux timeout')
        with patch.object(chat.time, 'sleep') as sleep:
            result = self.answer(2)
        sleep.assert_not_called()
        self.assertEqual(result['status'], 'unconfirmed')
        self.assertNotIn('fixture', json.dumps(result))
        self.terms.keys_error = None
        self.assertEqual(self.answer(2), result)
        self.assertEqual(self.terms.keys, [])
        # A confirmation capture that fails after the keys were sent is unconfirmed too.
        self.terms.screens = [CLAUDE_PERMISSION]
        with patch.object(self.terms, 'capture', side_effect=[CLAUDE_PERMISSION, RuntimeError('fixture')]), \
                patch.object(chat.time, 'sleep'):
            self.assertEqual(self.answer(2, rid='answer-0002')['status'], 'unconfirmed')
        self.assertEqual(len(self.terms.keys), 1)

    def test_answer_waits_for_a_terminal_send_and_clears_the_cached_state(self):
        self.terminal()
        self.terms.screen = CLAUDE_PERMISSION
        self.assertIsNotNone(self.chat.state({'source': CLAUDE_REF})['prompt'])
        reads = len(self.calls)
        self.chat.state({'source': CLAUDE_REF})
        self.assertEqual(len(self.calls), reads)
        self.terms.screens = [CLAUDE_PERMISSION, '> ']
        with patch.object(chat.time, 'sleep'):
            self.answer(1)
        self.terms.screen = '> '
        self.assertIsNone(self.chat.state({'source': CLAUDE_REF})['prompt'])
        self.assertEqual(len(self.calls), reads + 1)
        source = self.chat.source(CLAUDE_REF)[0]
        lock = self.chat._claude_lock_for(source)
        self.assertTrue(lock.acquire(blocking=False))
        lock.release()
        # One session's input lock only: another session's is its own.
        self.assertIs(self.chat._claude_lock_for(source), lock)
        self.assertIsNot(self.chat._claude_lock_for({**source, 'id': 'another-session', 'sessionId': None}), lock)
        # The same conversation named by a launched terminal's source (id = sessionId) shares it.
        conversation = {'host': 'h', 'agent': 'claude', 'id': 'agent-1234', 'sessionId': 'conversation-0001'}
        launched = {'host': 'h', 'agent': 'claude', 'home': '.claude', 'id': 'conversation-0001', 'sessionId': 'conversation-0001'}
        self.assertIs(self.chat._claude_lock_for(conversation), self.chat._claude_lock_for(launched))
        # A paste or another answer in progress on this session holds its terminal input lock.
        busy = Mock(acquire=Mock(return_value=False))
        with patch.object(self.chat, '_claude_lock_for', return_value=busy):
            self.terms.screen = CLAUDE_PERMISSION
            exc = self.refused(1, rid='answer-0002')
            self.assertEqual(exc.code, 'busy')
            with self.assertRaises(chat.PromptRejected):
                self.chat.prompt({'source': CLAUDE_REF, 'action': 'open'})
            busy.acquire.assert_called_with(timeout=30)
        self.assertEqual(len(self.terms.keys), 1)


@unittest.skipUnless(shutil.which('tmux'), 'tmux fixture requires installed tmux')
class MenuDemoTmuxTest(unittest.TestCase):
    """The --menu-demo program in a unique tmux server, read and answered through Chat."""
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        project = root / 'project'
        project.mkdir()
        socket = 'sb-test-' + secrets.token_hex(8)
        self.manager = terminal.TerminalManager(state_dir=root / 'terminals', socket_name=socket, max_terminals=1)
        # This unique test socket is the only server this fixture may stop.
        # tmux keeps the socket file of an ended server (cleanups run last first).
        self.addCleanup(lambda: (terminal.socket_dir() / socket).unlink(missing_ok=True))
        self.addCleanup(subprocess.run, [shutil.which('tmux'), '-L', socket, 'kill-server'],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
        self.addCleanup(self.manager.close)
        codex = {**REF, 'cwd': str(project), 'phase': 'needs_input', 'title': 'Menu fixture'}
        claude = {'agent': 'claude', 'id': CLAUDE_REF['id'], 'sessionId': CLAUDE_SID, 'kind': 'background',
                  'cwd': str(project), 'phase': 'needs_input', 'title': 'Claude menu fixture'}
        board = server.Board([HOST], 60, runner=lambda *a: {'codex': [codex], 'claude': [claude]})
        board.poll(HOST)
        self.flow = server.Workflow(board, self.manager, root)
        self.flow.transfers.rpc = lambda *a, **k: {'phase': 'needs_input', 'cwd': str(project), 'messages': [],
                                                   'capabilities': {'canSend': True}}
        self.chat = chat.Chat(board, self.flow, root)
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            'chat_preview_fixture_for_test', str(Path(__file__).with_name('chat_preview_fixture.py')))
        fixture = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(fixture)
        self.demo = {'argv': [sys.executable, '-u', '-c', fixture.MENU_DEMO], 'cwd': str(project),
                     'env': {'PATH': os.environ.get('PATH', ''), 'LANG': 'en_US.UTF-8'}}

    def wait_prompt(self, predicate, source=REF):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            self.chat.cache.clear()
            prompt = self.chat.state({'source': source})['prompt']
            if predicate(prompt):
                return prompt
            time.sleep(0.1)
        self.fail('the demo menu did not reach the expected screen')

    def test_background_claude_menu_opens_through_the_real_attach_path(self):
        # The fixture's "질문 불러오기": plan, launch, nativeSource metadata, settle, capture.
        self.flow.profiles = lambda: [{'id': 'claude:default', 'agent': 'claude', 'home': '.claude',
                                       'label': 'Fixture Claude', 'available': True}]
        state = self.chat.state({'source': CLAUDE_REF})
        self.assertTrue(state['promptOpenable'])
        self.assertIsNone(state['prompt'])
        with patch('launch.build_launch', return_value=self.demo), \
                patch('launch.source_environment', return_value='default'):
            result = self.chat.prompt({'source': CLAUDE_REF, 'action': 'open', 'requestId': 'prompt-0001'})
        prompt = result['prompt']
        self.assertEqual((prompt['agent'], prompt['current']), ('claude', 1))
        self.assertEqual(prompt['question'], '검증 질문 #1\n\n계속 진행할까요?')
        native = self.manager.list()[0]['nativeSource']
        self.assertEqual((native['id'], native['kind']), (CLAUDE_REF['id'], 'background'))
        self.assertEqual(self.manager.list()[0]['id'], prompt['terminalId'])
        state = self.chat.state({'source': CLAUDE_REF})
        self.assertFalse(state['promptOpenable'])
        self.assertEqual(state['prompt']['fingerprint'], prompt['fingerprint'])
        result = self.chat.prompt({'source': CLAUDE_REF, 'action': 'answer', 'fingerprint': prompt['fingerprint'],
                                   'number': 1, 'requestId': 'answer-0001'})
        self.assertEqual(result['status'], 'answered')
        self.assertIn('선택 결과: 1. Yes (질문 #1)', self.manager.capture(prompt['terminalId']))

    def test_demo_menu_is_read_answered_with_arrow_keys_and_asks_again(self):
        created = self.manager.create('menu-demo', self.demo['argv'], self.demo['cwd'], self.demo['env'],
                                      {'nativeSource': {**REF, 'cwd': self.demo['cwd']}})
        self.tid = created['id']
        prompt = self.wait_prompt(lambda value: value is not None)
        self.assertEqual(prompt['question'], '검증 질문 #1\n\n계속 진행할까요?')
        self.assertEqual([(o['number'], o['label']) for o in prompt['options']], [(1, 'Yes'), (2, 'No')])
        self.assertEqual((prompt['current'], prompt['multi'], prompt['agent']), (1, False, 'codex'))
        self.assertEqual(prompt['terminalId'], self.tid)
        result = self.chat.prompt({'source': REF, 'action': 'answer', 'fingerprint': prompt['fingerprint'],
                                   'number': 2, 'requestId': 'answer-0001'})
        self.assertEqual((result['status'], result['prompt']), ('answered', None))
        self.assertIn('선택 결과: 2. No (질문 #1)', self.manager.capture(self.tid))
        following = self.wait_prompt(lambda value: value is not None and value['fingerprint'] != prompt['fingerprint'])
        self.assertIn('#2', following['question'])
        self.assertEqual(following['current'], 1)


class ManagedLaunchTest(unittest.TestCase):
    def test_managed_codex_launch_modes_keep_the_three_second_initialize_timeout(self):
        import launch
        from test_collector import FakeDaemon

        methods = []

        class SlowInitialize(FakeDaemon):
            def answer(self, conn, message):
                methods.append(message['method'])
                if message['method'] == 'initialize':
                    time.sleep(4)
                super().answer(conn, message)

        profile = {'agent': 'codex', 'home': '.codex'}
        with tempfile.TemporaryDirectory(dir=Path('/tmp').resolve()) as folder:
            home = Path(folder)
            path = home / profile['home'] / launch.SOCKET_REL
            path.parent.mkdir(parents=True)
            with closing(SlowInitialize(path)):
                for mode in ('profile', 'transfer', 'handoff'):
                    with self.subTest(mode=mode):
                        spec = {'mode': mode, 'argv': ['codex', 'fixture'], 'cwd': folder,
                                'model': 'fixture-model', 'effort': 'high'}
                        receipt = home / (mode + '.json')
                        started = time.monotonic()
                        with self.assertRaises(socket.timeout):
                            managed_launch.bind(spec, profile, 'fixture', home=home, receipt_path=receipt)
                        self.assertGreaterEqual(time.monotonic() - started, 2.8)
                        self.assertFalse(receipt.exists())
        self.assertEqual(methods, ['initialize'] * 3)

    def test_profile_permissions_are_confirmed_before_first_prompt_and_resume(self):
        class Client:
            def __init__(self, response): self.response, self.calls = response, []
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def call(self, method, args):
                self.calls.append((method, args))
                if method == 'model/list': return {'data': [{'model': 'fixture-model', 'supportedReasoningEfforts': [{'reasoningEffort': 'high'}]}]}
                if method == 'thread/start': return {'thread': {'id': SID, 'cwd': '/tmp/fixture'}, 'model': 'fixture-model', 'reasoningEffort': 'high', **self.response}
                if method == 'thread/read': return {'thread': {'id': SID, 'turns': [{'id': 't1'}]}}
                return {'turn': {'id': 't1'}}
        base = {'mode': 'profile', 'argv': ['codex', 'prompt'], 'cwd': '/tmp/fixture',
                'model': 'fixture-model', 'effort': 'high'}
        for sandbox, kind in [('danger-full-access', 'dangerFullAccess'), ('workspace-write', 'workspaceWrite'), ('read-only', 'readOnly')]:
            spec = {**base, 'sandbox': sandbox, 'approvalPolicy': 'never'}
            for response, valid in [({'sandbox': {'type': kind}, 'approvalPolicy': 'never'}, True),
                                    ({'sandbox': {'type': 'externalSandbox'}, 'approvalPolicy': 'never'}, False),
                                    ({'sandbox': {'type': kind}, 'approvalPolicy': 'on-request'}, False)]:
                with self.subTest(sandbox=sandbox, response=response), tempfile.TemporaryDirectory() as folder:
                    client = Client(response)
                    with patch('transfer_native._socket_path', return_value=Path('/tmp/control.sock')), \
                         patch('native_chat._client', return_value=client), patch('managed_launch.ensure_app_server'):
                        receipt = Path(folder) / 'receipt.json'
                        if valid:
                            out = managed_launch.bind(spec, {'agent': 'codex', 'home': '.codex'}, 'fixture', receipt_path=receipt)
                            reopened = managed_launch.bind(spec, {'agent': 'codex', 'home': '.codex'}, 'fixture', receipt_path=receipt)
                            self.assertEqual(out['argv'], ['codex', 'resume', SID, '--remote', 'unix:///tmp/control.sock', '--cd', '/tmp/fixture', '-s', sandbox, '-a', 'never'])
                            self.assertEqual(out['argv'], reopened['argv'])
                        else:
                            with self.assertRaisesRegex(ValueError, '확인하지 못했습니다'):
                                managed_launch.bind(spec, {'agent': 'codex', 'home': '.codex'}, 'fixture', receipt_path=receipt)
                            self.assertNotIn('turn/start', [method for method, _ in client.calls])
                        params = dict(client.calls)['thread/start']
                        self.assertEqual((params['sandbox'], params['approvalPolicy']), (sandbox, 'never'))

        client = Client({})
        with tempfile.TemporaryDirectory() as folder, patch('transfer_native._socket_path', return_value=Path('/tmp/control.sock')), \
             patch('native_chat._client', return_value=client), patch('managed_launch.ensure_app_server'):
            out = managed_launch.bind(base, {'agent': 'codex', 'home': '.codex'}, 'fixture', receipt_path=Path(folder) / 'receipt.json')
        self.assertEqual(dict(client.calls)['thread/start'], {'cwd': '/tmp/fixture', 'historyMode': 'legacy',
                         'model': 'fixture-model', 'config': {'model_reasoning_effort': 'high'}})
        self.assertEqual(out['argv'], ['codex', 'resume', SID, '--remote', 'unix:///tmp/control.sock', '--cd', '/tmp/fixture'])

    def test_profile_applies_model_and_effort_to_new_native_session_and_first_turn(self):
        class Client:
            def __init__(self): self.calls = []
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def call(self, method, args):
                self.calls.append((method, args))
                if method == 'model/list': return {'data': [{'model': 'fixture-model', 'supportedReasoningEfforts': [{'reasoningEffort': 'high'}]}]}
                if method == 'thread/start': return {'thread': {'id': SID, 'cwd': '/tmp/fixture'}, 'model': 'fixture-model', 'reasoningEffort': 'high'}
                if method == 'thread/read': return {'thread': {'id': SID, 'turns': [{'id': 't1'}]}}
                return {'turn': {'id': 't1'}}
        client = Client()
        spec = {'mode': 'profile', 'argv': ['codex', 'user first task'], 'cwd': '/tmp/fixture', 'env': {},
                'model': 'fixture-model', 'effort': 'high'}
        with tempfile.TemporaryDirectory() as folder, patch('transfer_native._socket_path', return_value=Path('/tmp/control.sock')), \
             patch('native_chat._client', return_value=client), patch('managed_launch.ensure_app_server'):
            out = managed_launch.bind(spec, {'agent': 'codex', 'home': '.codex'}, 'fixture', receipt_path=Path(folder) / 'receipt.json')
        calls = dict(client.calls)
        self.assertEqual(calls['thread/start']['config'], {'model_reasoning_effort': 'high'})
        self.assertEqual((calls['thread/start']['model'], calls['turn/start']['model'], calls['turn/start']['effort']),
                         ('fixture-model', 'fixture-model', 'high'))
        self.assertEqual(calls['turn/start']['input'], [{'type': 'text', 'text': 'user first task'}])
        self.assertEqual(out['nativeSource']['id'], SID)
        self.assertNotIn('user first task', out['argv'])
    def test_new_codex_prompt_is_native_once_and_tui_only_attaches(self):
        class Client:
            def __init__(self): self.calls=[]
            def __enter__(self):return self
            def __exit__(self,*a):pass
            def call(self,method,args):
                self.calls.append((method,args))
                if method=='thread/start': return {'thread':{'id':SID,'cwd':'/tmp/fixture'}}
                if method=='thread/read': return {'thread':{'id':SID,'turns':[{'id':'t1'}]}}
                return {'turn':{'id':'t1'}}
        client=Client()
        spec={'mode':'transfer','argv':['codex','--cd','/tmp/fixture','prompt'], 'cwd':'/tmp/fixture','env':{}}
        with tempfile.TemporaryDirectory() as folder, patch('transfer_native._socket_path',return_value=Path('/home/.codex/control.sock')),patch('native_chat._client',return_value=client):
            receipt=Path(folder)/'receipt.json'
            out=managed_launch.bind(spec,{'agent':'codex','home':'.codex'},'remote',receipt_path=receipt)
            reopened=managed_launch.bind(spec,{'agent':'codex','home':'.codex'},'remote',receipt_path=receipt)
            # The first prompt goes straight to turn/start; no board-side queue is involved.
            self.assertEqual([method for method,_ in client.calls],['thread/start','turn/start','thread/read'])
            self.assertEqual(client.calls[0],('thread/start',{'cwd':'/tmp/fixture','historyMode':'legacy'}))
            self.assertEqual(client.calls[1][1]['input'],[{'type':'text','text':'prompt'}])
            self.assertEqual(json.loads(receipt.read_text())['delivery'],'accepted')
            self.assertEqual(out['nativeSource']['id'],SID)
            self.assertEqual(out['argv'],reopened['argv'])
            self.assertNotIn('prompt',out['argv'])
            self.assertEqual(out['connectionMode'],'attach')
            self.assertEqual(receipt.stat().st_mode & 0o777,0o600)
    def test_unknown_initial_prompt_survives_terminal_reopen_without_resend(self):
        class Client:
            def __init__(self):self.calls=[]
            def __enter__(self):return self
            def __exit__(self,*a):pass
            def call(self,method,args):
                self.calls.append(method)
                if method=='thread/start': return {'thread':{'id':SID,'cwd':'/tmp/fixture'}}
                raise OSError('response lost')
        client=Client()
        spec={'mode':'handoff','argv':['codex','prompt'],'cwd':'/tmp/fixture','env':{}}
        with tempfile.TemporaryDirectory() as folder, patch('transfer_native._socket_path',return_value=Path('/home/.codex/control.sock')),patch('native_chat._client',return_value=client):
            receipt=Path(folder)/'receipt.json'
            out=managed_launch.bind(spec,{'agent':'codex','home':'.codex'},'remote',receipt_path=receipt)
            managed_launch.mark_attached(out,'terminal1')
            self.assertNotIn('terminalId',json.loads(receipt.read_text()))
            again=managed_launch.bind(spec,{'agent':'codex','home':'.codex'},'remote',receipt_path=receipt)
            self.assertEqual(client.calls,['thread/start','turn/start'])
            self.assertEqual(out['nativeSource'],again['nativeSource'])
    def test_codex_bind_without_app_server_starts_nothing_when_it_cannot_start_one(self):
        # A board-local handoff also goes through bind: no daemon and no way to start one
        # refuses before any thread or first prompt exists.
        spec={'mode':'handoff','argv':['codex','prompt'],'cwd':'/tmp/fixture','env':{}}
        with tempfile.TemporaryDirectory() as folder, patch('managed_launch.app_server_running',return_value=False),patch('native_chat._client') as client, patch('subprocess.run') as run:
            with self.assertRaisesRegex(ValueError,'앱 서버를 시작하지 못했습니다'):
                managed_launch.bind(spec,{'agent':'codex','home':'.codex'},'remote',receipt_path=Path(folder)/'receipt.json')
            client.assert_not_called(); run.assert_not_called()
            self.assertFalse((Path(folder)/'receipt.json').exists())
    def test_claude_fixed_uuid_and_attach_unchanged(self):
        spec={'mode':'handoff','argv':['claude','prompt'],'cwd':'/tmp','env':{}}
        out=managed_launch.bind(spec,{'agent':'claude','home':'.claude'},'remote')
        self.assertEqual(out['argv'][1:3],['--session-id',out['nativeSource']['id']])
        spec['mode']='attach'; self.assertIs(managed_launch.bind(spec,{},'remote'),spec)
