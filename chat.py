"""Authenticated board coordinator; clients can choose identities, never host paths."""
import base64
from enum import Enum, auto
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import threading
import time
import unicodedata
import uuid

import instance
from attachments import MAX_ATTACHMENTS
from terminal import ClaudePaneUnavailable, ClaudeSubmitNotStarted, InputNotSent, launcher_claude

MAX_FILE = 20 * 1024 * 1024
REQUEST = re.compile(r'[A-Za-z0-9_-]{8,100}\Z')
STATE_REQUEST = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{7,127}\Z')
CLAUDE_BLOCKED = ('Claude 터미널에 승인·선택 메뉴가 떠 있어 보내지 않았습니다. '
                  '입력이 메뉴 선택으로 처리될 수 있으니 터미널에서 먼저 선택해 주세요.')
# A PC Claude conversation takes input through the board terminal it was resumed in
# (windows_runtime._claude_resume), which opens only while no PC process runs it. A running
# PC background session is attached like a Mac one (windows_runtime.terminal_plan).
CLAUDE_WINDOWS_OPEN = ('보내면 같은 대화의 터미널을 연결합니다. 그 PC의 다른 터미널에서 아직 실행 중이면 '
                       '그 PC의 터미널에서 입력해 주세요.')
CLAUDE_EXTERNAL = ('이 Claude 세션은 보드 밖 터미널에서 실행 중이라 웹에서 입력할 수 없습니다. '
                   '그 터미널에서 입력하거나 백그라운드 세션(claude --bg)으로 실행해 주세요.')
CLAUDE_CONNECTING = 'Claude 세션을 하던일 터미널과 연결하는 중이에요. 잠시 뒤 바로 입력할 수 있어요.'
# A background session takes web input only through a board terminal the user opened.
CLAUDE_OPEN_TERMINAL = '보내려면 먼저 터미널을 여세요.'
CLAUDE_NOT_READY = 'Claude 터미널이 준비되지 않았습니다. 잠시 뒤 다시 보내거나 터미널을 열어 상태를 확인해 주세요.'
# A Claude session whose process ended (not in `claude agents`); its transcript remains.
CLAUDE_RELEASED = '보드가 오래 쉬던 세션을 정리했어요 · 세션 다시 열기로 같은 대화를 이어갈 수 있어요.'
CLAUDE_ENDED = '실행이 끝난 세션이에요 · 세션 다시 열기로 같은 대화를 이어갈 수 있어요.'
CLAUDE_RESUME_UNCONFIRMED = ('세션을 다시 열었지만 같은 대화로 실행되는지 아직 확인하지 못해 보내지 않았습니다. '
                             '잠시 뒤 다시 보내 주세요.')
CONTROL = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]')
CLAUDE_READY_SECONDS = 12
# How long a reopened Claude session (claude --resume) may take to be listed as itself.
CLAUDE_RESUME_SECONDS = 20
CLAUDE_LINK_WINDOW_SECONDS = 120
CLAUDE_PROBE = 160
# Claude Code records a pasted image path as "[Image #1]" in the prompt (before, after or
# instead of the words) and may show a long paste as "[Pasted text #1 +12 lines]".
PASTED_CONTENT_TAG = re.compile(r'</?pasted_content(?:\s+id="[^"<>]*")?\s*>')
CLAUDE_INPUT_TOKEN = re.compile(r'\[(?:Image|Pasted text|Pasted image) #\d+(?: \+\d+ lines?)?\]')
ATTACHMENT_LINE = '첨부 파일:'
ATTACHMENT_ONLY = ('[이미지 첨부]', '[파일 첨부]')


def claude_words(text):
    """A Claude prompt as the board compares it: collapsed, without Claude Code's input
    tokens and without the trailing "첨부 파일: …" lines the board appends for files."""
    lines = CLAUDE_INPUT_TOKEN.sub(' ', PASTED_CONTENT_TAG.sub('', str(text or ''))).split('\n')
    while lines and (not lines[-1].strip() or lines[-1].strip().startswith(ATTACHMENT_LINE)):
        lines.pop()
    words = ' '.join(' '.join(lines).split())
    return '' if words in ATTACHMENT_ONLY else words

# ---------- approval / question menus drawn by the agent TUIs ----------
# "❯ 1. Yes" (Claude Code), "› 1. Yes, proceed (y)" (Codex): optional cursor, number, label.
MENU_OPTION = re.compile(r'^(\s*)([❯›▸▶>])?\s*(\d{1,2})[.)]\s+(\S.*)$')
# The normal input line ("> ", "❯ ", "› Ask Codex…") is hidden while a menu is open.
INPUT_PROMPT = re.compile(r'^\s*[❯›>](?:\s|$)')
BOX_LEAD = re.compile(r'^\s*[─-▟]+')
BOX_TAIL = re.compile(r'\s*[─-▟]+$')
BOX_VERTICAL = frozenset('│┃║╎╏┆┇┊┋▌▐▏▕')
MULTI_MARKS = ('[ ]', '[x]', '[X]', '[✓]', '[✔]', '☐', '☑', '☒', '◯', '◉')
MENU_TAIL = 6
# Claude Code's input line: a prompt with a rule right below it (its box, or the rules around
# it) within the screen's last rows; a message in the transcript has text below it instead.
# Below the box come its status, mode and task lines (six or more on a busy session).
INPUT_TAIL = 20
# A working session's spinner never lets the attach screen go quiet: its input line then says
# it is ready, looked for from this long after the first output.
SETTLE_PROMPT_SECONDS = 1.0
MENU_GAP = 12
QUESTION_LINES = 12
PROMPT_SETTLE = 0.6
PROMPT_KEY_LIMIT = 40
PROMPT_CHANGED = '질문이 바뀌었거나 웹에서 고를 수 없는 메뉴입니다. 다시 확인해 주세요.'
PROMPT_NO_TERMINAL = ('이 세션에는 보드가 연결한 터미널이 없어 질문에 답할 수 없습니다. '
                      '실행 중인 터미널에서 직접 선택해 주세요.')
PROMPT_UNMARKED = ('고른 항목 표시를 화면에서 확인하지 못해 제출하지 않았습니다. '
                   '같은 선택을 다시 보내지 않으니 터미널에서 표시를 확인하고 제출해 주세요.')
PROMPT_BUSY = '다른 입력을 전달하고 있습니다. 잠시 뒤 다시 시도해 주세요.'
TERMINAL_STATE = '보드 터미널 상태를 확인하지 못했습니다. 잠시 뒤 다시 시도해 주세요.'
# Conversation state reads are shared with clients for this many seconds. While the agent works
# a conversation watcher (events.py) reads again 2 s after its last read ended, so a client
# polling every 3 s (web/app.js) is answered from the watcher's newest read, whose changes the
# watcher announces anyway. A lone client's own polls are more than 3 s apart (3 s after its
# last answer), so each of them still reads the host: never a view older than it asked for.
STATE_CACHE_SECONDS = 3
# The watcher's own reads: its last result is then just over 2 s old, so each read asks the
# host again and a change is noticed as soon as before (a longer window would skip every
# other read). A client's read under 2 s old still serves it.
WATCH_CACHE_SECONDS = 2
# Message ids a client recently asked receipts for, per conversation: a conversation
# watcher reads them along, so the client's next read is answered from the cache.
WAITING_SECONDS = 60
WAITING_IDS = 20
WAITING_CONVERSATIONS = 64
# A reader sharing another reader's remote read waits this long (the RPC itself has 20 s).
STATE_SHARE_SECONDS = 30
STATE_UNAVAILABLE = '대화 상태를 확인하지 못했습니다. 잠시 뒤 다시 시도해 주세요.'
# A send slower than this leaves one stderr line with how long each of its steps took, to tell
# slow sends' causes apart: the agent kind and seconds only, never text, a title or a token.
SEND_TIMING_SECONDS = 1.0


class SendTiming:
    """The steps of one send and their seconds; reported only when the whole send was slow."""
    def __init__(self, agent, clock):
        self.agent = agent if agent in ('claude', 'codex') else 'other'
        self.clock = clock
        self.start = self.last = clock()
        self.steps = []

    def mark(self, step):
        now = self.clock()
        self.steps.append((step, now - self.last))
        self.last = now

    def report(self):
        now = self.clock()
        if now - self.start < SEND_TIMING_SECONDS:
            return
        steps = ' '.join('%s=%.2f' % step for step in self.steps + [('rest', now - self.last)])
        sys.stderr.write('%s: 느린 전송 %s %.2fs %s\n' % (instance.current()['brand']['logPrefix'],
                                                        self.agent, now - self.start, steps))


class StateRead:
    """One conversation read in progress. Readers asking for a subset of its receipt ids
    share it instead of starting their own remote read."""
    def __init__(self, ids, epoch, cwd, session_id=None):
        self.ids, self.epoch, self.cwd = frozenset(ids), epoch, cwd
        self.session_id = session_id
        self.done = threading.Event()
        self.response = self.error = None
        self.joined = 0


class SendRejected(ValueError):
    """Validation failed before the native send boundary was entered."""
    def __init__(self, reason, status=400, code=None):
        super().__init__(reason)
        self.status, self.code = status, code


class PromptRejected(ValueError):
    """The menu answer was not delivered. The cursor may have moved."""
    def __init__(self, reason, status=409, code='prompt_changed'):
        super().__init__(reason)
        self.status, self.code = status, code


class _AskRowSubmission(Enum):
    SUBMITTED = auto()
    NOT_SENT = auto()
    UNCONFIRMED = auto()


def _screen_lines(screen):
    """Screen rows without box borders; a border-only rule becomes None (a hard boundary)."""
    lines = []
    for raw in str(screen or '').replace('\r', '').split('\n'):
        raw = raw.rstrip()
        core = raw.strip()
        if core and all('─' <= char <= '▟' or char.isspace() for char in core):
            # "╭────╮" or "────" separates regions; "│      │" is an empty row inside a box.
            lines.append('' if all(char in BOX_VERTICAL or char.isspace() for char in core) else None)
            continue
        lead = BOX_LEAD.match(raw)
        if lead:
            # Same width in spaces, so indentation inside the box keeps its columns.
            raw = ' ' * len(lead.group(0)) + raw[lead.end():]
        lines.append(BOX_TAIL.sub('', raw).rstrip())
    return lines


# Claude Code may take the Enter that follows a paste as a newline in its input (seen now and
# then): this long after the paste, a message still in the input box gets Enter once more.
SUBMIT_CHECK_SECONDS = 0.8
CLAUDE_READ_INTERVAL = 0.7
CLAUDE_READ_SECONDS = 6.0
CLAUDE_RESUBMIT_READ_SECONDS = 4.0
CLAUDE_NOT_DELIVERED = '터미널에 넣었지만 Claude 대화에 들어가지 않았어요. 다시 보내기를 눌러 주세요.'
PASTED_PLACEHOLDER = re.compile(r'\[Pasted text #\d+')


def input_text(screen):
    """The text in Claude Code's input box: its prompt line (a box or rule right above it) and
    the lines after it up to the rule below, or None when no input box shows at the end."""
    raw = str(screen or '').replace('\r', '').split('\n')
    rows = list(zip(raw, _screen_lines(screen)))[-INPUT_TAIL:]
    for index in range(len(rows) - 1, 0, -1):
        line = rows[index][1]
        if line is None or not INPUT_PROMPT.match(line) or not BOX_LEAD.match(rows[index - 1][0]):
            continue
        parts = [INPUT_PROMPT.sub('', line, count=1)]
        for _drawn, after in rows[index + 1:]:
            if after is None:
                return ' '.join(part.strip() for part in parts if part.strip())
            parts.append(after)
        return None
    return None


def still_typed(screen, body):
    """Whether `body` still sits in the input box (as typed, or folded as pasted text)."""
    text = input_text(screen)
    if not text:
        return False
    if PASTED_PLACEHOLDER.search(text):
        return True
    shown, sent = re.sub(r'\s+', '', text), re.sub(r'\s+', '', body)
    return bool(shown) and sent.startswith(shown[:24])


def input_ready(screen):
    """Whether Claude Code's input line shows at the screen's end, with no menu open: a prompt
    between a box or rule line right above it ("───── title ─", "╭───╮", read as drawn) and a
    rule right below it. A message in the transcript has text around it, not both."""
    raw = str(screen or '').replace('\r', '').split('\n')
    rows = [(drawn, line) for drawn, line in zip(raw, _screen_lines(screen))
            if line is None or line.strip()][-INPUT_TAIL:]
    for index in range(1, len(rows) - 1):
        line = rows[index][1]
        if (line is not None and INPUT_PROMPT.match(line) and rows[index + 1][1] is None
                and BOX_LEAD.match(rows[index - 1][0])):
            return parse_menu(screen) is None
    return False


def terminal_model_settings(screen):
    """Only Claude's footer below its input box, never transcript or typed text."""
    if not input_ready(screen): return {}
    rows = str(screen).replace('\r', '').split('\n')[-INPUT_TAIL:]
    borders = [i for i, row in enumerate(rows) if row.strip() and all('─' <= c <= '▟' or c.isspace() for c in row.strip())]
    footer = '\n'.join(rows[borders[-1] + 1:]) if borders else ''
    model = re.search(r'\b(Opus|Sonnet|Haiku|Fable)\b', footer, re.I)
    # "high effort", or a status line's "Opus 5.5 · xhigh" (the level right after the model).
    effort = (re.search(r'\b(low|medium|high|xhigh|max)\s+effort\b', footer, re.I)
              or re.search(r'\b(?:Opus|Sonnet|Haiku|Fable)\b[^·\n]{0,24}·\s*(low|medium|high|xhigh|max)\b', footer, re.I))
    return {**({'model': model[1].lower()} if model else {}), **({'effort': effort[1].lower()} if effort else {})}


# A turn in progress: Claude ("✻ … (12s · esc to interrupt)") and Codex ("Working (5s • esc to
# interrupt)") both say so on screen until it ends; a background Claude session's view shows its
# time and tokens without the key ("(12s · ↓ 3.4k tokens)").
TURN_RUNNING = re.compile(r'esc to (?:interrupt|cancel)|\(\d+[smh](?:\s*\d+[smh])*\s*[·•][^)\n]*\btokens\b', re.I)
SGR = re.compile(r'\x1b\[([0-9;]*)m')


def _typed_after_prompt(line, *, details=False):
    """Whether a prompt line (with its SGR codes) shows typed text after its prompt mark. An empty
    prompt's placeholder is drawn dim (Codex) or grey (Claude), and Claude's cursor cell in
    reverse video; typed text is drawn in the plain colour."""
    dim = grey = reverse = False
    seen_mark = False
    placeholder = typed = False
    position = 0
    for match in list(SGR.finditer(line)) + [None]:
        text = line[position:match.start() if match else len(line)]
        for char in text:
            if not seen_mark:
                seen_mark = char in '❯›>'
                continue
            if not char.isspace() and not reverse:
                if dim or grey:
                    placeholder = True
                else:
                    typed = True
        if match is None:
            break
        position = match.end()
        codes = [int(code) if code.isdigit() else 0 for code in match[1].split(';')] if match[1] else [0]
        index = 0
        while index < len(codes):
            code = codes[index]
            if code == 0:
                dim = grey = reverse = False
            elif code == 2:
                dim = True
            elif code == 22:
                dim = False
            elif code == 7:
                reverse = True
            elif code == 27:
                reverse = False
            elif code == 90:
                grey = True
            elif code in (38, 48) and index + 1 < len(codes):
                shade = None
                if codes[index + 1] == 2 and index + 4 < len(codes):
                    r, g, b = codes[index + 2:index + 5]
                    shade = r if r == g == b else None
                    index += 4
                elif codes[index + 1] == 5 and index + 2 < len(codes):
                    n = codes[index + 2]
                    shade = 128 if n == 8 or 240 <= n <= 250 else None
                    index += 2
                if code == 38:
                    grey = shade is not None and 90 <= shade <= 180
            elif 30 <= code <= 37 or code in (39,) or 91 <= code <= 97:
                grey = False
            index += 1
    return (typed, placeholder) if details else typed


def empty_claude_input(styled):
    """Accept an empty box or a styled placeholder, never an existing draft."""
    plain = SGR.sub('', str(styled or ''))
    if not input_ready(plain):
        return False
    text = input_text(plain)
    if text is None:
        return False
    if not text:
        return True
    rows = styled.replace('\r', '').split('\n')[-INPUT_TAIL:]
    for row in reversed(rows):
        line = SGR.sub('', row)
        if INPUT_PROMPT.match(line):
            prompt_text = INPUT_PROMPT.sub('', line, count=1).strip()
            typed, placeholder = _typed_after_prompt(row, details=True)
            return text == prompt_text and placeholder and not typed
    return False


def screen_at_rest(styled):
    """A TUI waiting at an empty prompt, from its screen with SGR codes (capture-pane -e): no
    turn running, no menu or question, a prompt line near the bottom, and nothing typed after
    it. Anything else (a working turn, an approval, a draft, a screen not understood) is not."""
    styled = str(styled or '').replace('\r', '')
    plain = SGR.sub('', styled)
    rows = [(drawn, SGR.sub('', drawn)) for drawn in styled.split('\n') if SGR.sub('', drawn).strip()][-INPUT_TAIL:]
    if not rows or any(TURN_RUNNING.search(text) for _drawn, text in rows) or parse_menu(plain) is not None:
        return False
    prompt = next((drawn for drawn, text in reversed(rows) if INPUT_PROMPT.match(text)), None)
    return prompt is not None and not _typed_after_prompt(prompt)


# Claude Code's lines below its input box while something runs in the background: "1 shell",
# "↓ to manage", the agents it lists ("◯ general-purpose ...").
CLAUDE_BACKGROUND = re.compile(
    r'↓ to manage|\b\d+ (?:\w+ )?(?:shells?|tasks?|agents?|monitors?|teammates?|workflows?|commands?)\b|^\s*◯\s', re.I)


def claude_background_shown(styled):
    """Whether a Claude screen names background work below its last prompt line (the transcript
    above it may mention any of these). True as well when no prompt line is found."""
    lines = SGR.sub('', str(styled or '')).replace('\r', '').split('\n')
    prompt = next((i for i in range(len(lines) - 1, -1, -1) if INPUT_PROMPT.match(lines[i])), None)
    return prompt is None or any(CLAUDE_BACKGROUND.search(line) for line in lines[prompt + 1:])


# Codex's line above its input box while commands it started still run.
CODEX_BACKGROUND = re.compile(r'\b\d+ background terminals?\b|/ps to view', re.I)


def codex_background_shown(styled):
    """Whether a Codex screen names background commands near its prompt. Words of an answer
    that say the same only keep the run longer."""
    rows = [line for line in SGR.sub('', str(styled or '')).replace('\r', '').split('\n') if line.strip()]
    return any(CODEX_BACKGROUND.search(line) for line in rows[-INPUT_TAIL:])


def claude_draft_absent(styled):
    """Whether a never used Claude window holds no words of its user: its whole input box is empty
    (screen_at_rest reads the prompt line only; a draft may begin on the next) and none is stashed."""
    return empty_claude_input(styled) and 'stash' not in SGR.sub('', str(styled or '')).lower()


def _indent(line):
    return len(line) - len(line.lstrip())


PROMPT_MULTI_LIMIT = 20
PROMPT_TEXT_LIMIT = 256


def choice_mask(numbers):
    """Option numbers 1..20 as one integer (bit n-1 for option n)."""
    return sum(1 << (n - 1) for n in set(numbers))


# Claude Code's AskUserQuestion menu: its options, a free-text "Type something" row, then, below a
# rule, "Chat about this". A multiSelect question marks each row "[ ]"/"[✔]" and has an unnumbered
# row after the last one: "Submit" on the last question, "Next" on any question before it.
# Only this layout lets a rule sit between two options.
ASK_TYPE = re.compile(r'^(?:\[[ xX✓✔]\]\s+)?Type something\.?$')
ASK_CHAT = 'Chat about this'
ASK_SUBMIT = re.compile(r'^\s*([❯›▸▶>])?\s*(?:Submit|Next)\s*$')
ASK_CHECK = re.compile(r'^\[([ xX✓✔])\]\s+')
ASK_TAB_MARK = re.compile('[☐☒]')
ASK_NAVIGATION = ('Enter to select · Tab/Arrow keys to navigate', 'Enter to select · ↑/↓ to navigate')
# tmux may emit colour changes between reverse-video and the cursor cell.
ASK_REVERSE_CELL = r'\x1b\[7m(?:\x1b\[[34]9m)*'
ASK_CURSOR_RESET = r'\x1b\[(?:0(?:;[0-9;]+)?|27)m'
ASK_EMPTY_CURSOR = re.compile(ASK_REVERSE_CELL + 'T' + ASK_CURSOR_RESET + r'ype something\.?(?:\x1b\[[0-9;]*m)*$')
ASK_TEXT_CURSOR = re.compile(ASK_REVERSE_CELL + ' ' + ASK_CURSOR_RESET + r'(?:\x1b\[[0-9;]*m)*$')
ASK_DIM_PLACEHOLDER = re.compile(r'\x1b\[2mType something\.(?:\x1b\[[0-9;]*m)*$')

CODEX_QUESTION = re.compile(r'^Question (\d+/\d+)(?: \(\d+ unanswered\))?(?: · auto-resolves in .+)?$')
CODEX_QUESTION_FOOTER = re.compile(
    r'^(?:tab to add notes\b|tab or esc to clear notes\b|\S+ to submit (?:answer|all)\b|option \d+/\d+\b)')
CODEX_QUESTION_HINT = re.compile(r'^(?:\S+ to interrupt\b|←/→ to navigate questions\b|.+ change question\b)')
CODEX_OTHER = 'None of the above'
CODEX_OTHER_DETAIL = 'Optionally, add details in notes (tab)'
# The Codex textarea hangs these Unicode spaces at soft breaks. Nonbreaking spaces stay visible.
CODEX_WRAP_SPACES = ' \u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2008\u2009\u200a\u205f\u3000'


def _codex_question(screen, styled, text):
    """Read the 0.174 request_user_input overlay. An empty dict means it can't be driven safely."""
    lines = screen.rstrip().split('\n')
    footer = next((i for i in range(max(0, len(lines) - MENU_TAIL), len(lines))
                   if CODEX_QUESTION_FOOTER.match(lines[i].strip())), None)
    if footer is None:
        return None
    header = next((i for i in range(footer - 1, -1, -1) if CODEX_QUESTION.fullmatch(lines[i].strip())), None)
    if header is None:
        return None
    progress = CODEX_QUESTION.fullmatch(lines[header].strip())[1]
    margin = lines[header][:_indent(lines[header])]
    if any(row[:_indent(row)] != margin or not (CODEX_QUESTION_FOOTER.match(row.strip())
           or CODEX_QUESTION_HINT.match(row.strip())) for row in lines[footer:]):
        return None
    hints = ' '.join(row.strip() for row in lines[footer:]).replace(' | ', ' ')
    if not re.search(r'\benter to submit (?:answer|all)\b', hints):
        return {}
    clipped = re.match(r'^option (\d+)/(\d+) ', hints)
    if clipped:
        hints = hints[clipped.end():]
    choosing = hints.startswith('tab to add notes')
    notes = hints.startswith('tab or esc to clear notes')
    if clipped and not (choosing or notes):
        return {}
    body = lines[header + 1:footer]
    editor = None
    if not choosing:
        editor = next((i for i in range(len(body) - 1, -1, -1)
                       if body[i].startswith(margin + '› ') or body[i].rstrip() == margin + '›'), None)
        if editor is None:
            return {}
        # In a very short pane the footer can show notes mode while the editor itself is hidden.
        if notes and MENU_OPTION.fullmatch(body[editor].rstrip()) and not any(
                row.startswith(margin + '› ') and MENU_OPTION.fullmatch(row.rstrip()) for row in body[:editor]):
            editor = None
        else:
            field = body[editor:]
            body = body[:editor]
    option_rows, total = [], 0
    if choosing or notes:
        for i, row in enumerate(body):
            match = MENU_OPTION.fullmatch(row.rstrip())
            if match and match.start(3) == len(margin) + 2 and row.startswith((margin + '› ', margin + '  ')):
                option_rows.append((i, match))
        numbers = [int(match[3]) for _, match in option_rows]
        if not numbers:
            return {}
        first, total = (numbers[0], int(clipped[2])) if clipped else (1, len(numbers))
        if first < 1 or numbers[-1] > total or numbers != list(range(first, first + len(numbers))):
            return {}
    question_rows = body[:option_rows[0][0]] if option_rows else body
    question = '\n'.join(row[len(margin):].rstrip() for row in question_rows).strip()
    if not question:
        return {}
    options, cursors = [], []
    for i, (start, match) in enumerate(option_rows):
        stop = option_rows[i + 1][0] if i + 1 < len(option_rows) else len(body)
        label, *inline = re.split(r' {2,}', match[4], maxsplit=1)
        detail = '\n'.join(inline + [row.strip() for row in body[start + 1:stop] if row.strip()])
        number = int(match[3])
        options.append({'number': number, 'label': label, 'detail': detail})
        if match[2]:
            cursors.append(number)
    if options and len(cursors) != 1:
        return {}
    current = cursors[0] if cursors else None
    if clipped and current != int(clipped[1]):
        return {}
    other = options[-1] if options else None
    if (other and other['number'] == total and other['label'] == CODEX_OTHER
            and ' '.join(other['detail'].split()) == CODEX_OTHER_DETAIL):
        other['extra'] = True
    else:
        other = None
    identity = ['codexQuestion', progress, question, [[o['number'], o['label'], o['detail']] for o in options]]
    if clipped:
        identity.append(total)
    fingerprint = hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()
    menu = {'layout': 'codexQuestion', 'question': f'Question {progress}\n{question}',
            'options': options, 'current': current, 'multi': False, 'fingerprint': fingerprint,
            'textNumber': other['number'] if other and not clipped else current if options else 1}
    if clipped:
        menu['optionCount'] = total
    if notes:
        menu['draft'] = True
    if editor is not None:
        placeholder = 'Add notes' if notes else 'Type your answer (optional)'
        content = field[0][len(margin) + 2:].rstrip(CODEX_WRAP_SPACES)
        continuation = [row[len(margin) + 2:].rstrip(CODEX_WRAP_SPACES)
                        for row in field[1:] if row.strip(CODEX_WRAP_SPACES)]
        empty = content == placeholder and not continuation
        if styled:
            typed, dim = _typed_after_prompt(styled[header + 1 + editor], details=True)
            if empty and dim and not typed:
                menu['textReady'] = True
            # Spaces hanging off a line wrap may be absent from the pane capture.
            # Refuse any difference in the visible text before sending Enter.
            remaining = text
            for i, part in enumerate([content, *continuation]):
                if i and not remaining.startswith(part):
                    unwrapped = remaining.lstrip(CODEX_WRAP_SPACES)
                    if unwrapped != remaining:
                        remaining, part = unwrapped, part.lstrip(CODEX_WRAP_SPACES)
                if not remaining.startswith(part):
                    break
                remaining = remaining[len(part):]
            else:
                if not remaining and typed:
                    menu['textMatches'] = True
        if not empty:
            menu['draft'] = True
    return menu


def _same_prompt_question(before, after, number=None):
    if after is None:
        return False
    if before['fingerprint'] == after['fingerprint']:
        return True
    if (before.get('layout') != 'codexQuestion' or after.get('layout') != 'codexQuestion'
            or before['question'] != after['question']
            or not ('optionCount' in before or 'optionCount' in after)):
        return False
    # Opening notes can change which rows fit. Use the option count and compare all
    # rows shared between the two frames, including the option receiving the answer.
    a = {option['number']: (option['label'], option['detail']) for option in before['options']}
    b = {option['number']: (option['label'], option['detail']) for option in after['options']}
    shared = a.keys() & b.keys()
    return (before.get('optionCount', len(a)) == after.get('optionCount', len(b))
            and (number in shared if number is not None else bool(shared))
            and all(a[key] == b[key] for key in shared))


def _ask_text_matches(rows, text, *, cursorless=False):
    # Claude draws a reverse-video space after the last typed character. The empty
    # field instead draws its cursor over the placeholder's first character.
    cursor = ASK_TEXT_CURSOR.search(rows[-1])
    if not cursor and (not cursorless or any('\x1b[7m' in row for row in rows)):
        return False
    if cursor:
        rows = (*rows[:-1], rows[-1][:cursor.start()])
    plain = [SGR.sub('', row) for row in rows]
    label = MENU_OPTION.match(plain[0])
    if not label:
        return False
    column = label.end(3) + 2  # skip the number's dot and the single space drawn by Claude
    # Word wrapping may consume one space. Long words can also wrap without one.
    for index, row in enumerate(plain):
        part = row[column:]
        if index and not text.startswith(part) and text.startswith(' '):
            text = text[1:]
        if not text.startswith(part):
            return False
        text = text[len(part):]
    return not text


def _ask_lines(lines, raw, styled=(), text=None):
    """(lines, layout): an AskUserQuestion menu's rule and Submit row blanked out so the general
    parser reads one menu, with whether a Submit row was there and holds the cursor; (lines, None)
    for any other screen."""
    last = next((index for index in range(len(lines) - 1, -1, -1) if lines[index]), None)
    if last is None:
        return lines, None
    chat = next((index for index in range(last, max(last - MENU_TAIL, 0) - 1, -1)
                 if lines[index] and MENU_OPTION.match(lines[index])), None)
    if chat is None:
        # Its "Review your answers" step, drawn shorter than the question before it, leaves
        # blank rows below "2. Cancel" on a tall screen: they are read as one.
        texts = [index for index in range(last, -1, -1) if lines[index]][:MENU_TAIL]
        cancel = next((index for index in texts if MENU_OPTION.match(lines[index])), None)
        above = next((index for index in range((cancel or 0) - 1, -1, -1) if lines[index]), None)
        if (cancel is not None and above is not None and MENU_OPTION.match(lines[cancel]).group(4).strip() == 'Cancel'
                and MENU_OPTION.match(lines[above] or '')
                and MENU_OPTION.match(lines[above]).group(4).strip() == 'Submit answers'):
            return lines[:cancel + 1] + [''] + [line for line in lines[cancel + 1:] if line != ''], None
        return lines, None
    chat_row = MENU_OPTION.match(lines[chat])
    if chat_row.group(4).strip() != ASK_CHAT:
        return lines, None
    rule = chat - 1
    while rule >= 0 and lines[rule] == '':
        rule -= 1
    if rule < 0 or lines[rule] is not None:
        return lines, None
    footer = ' '.join(line.strip() for line in lines[chat + 1:] if line)
    has_footer = footer.startswith(ASK_NAVIGATION)
    column = chat_row.start(3)
    typed = rule - 1
    while typed >= 0:
        # The input is drawn without a box. Use its raw rows so a typed box
        # character is not stripped or mistaken for a divider after wrapping.
        raw_row = raw[typed]
        row = (MENU_OPTION.match(raw_row) if has_footer else None) or MENU_OPTION.match(lines[typed] or '')
        if row and row.start(3) == column:
            break
        if lines[typed] is None and not (has_footer and _indent(raw_row) > column):
            return lines, None
        typed -= 1
    if typed < 0 or int(row.group(3)) != int(chat_row.group(3)) - 1:
        return lines, None
    label = row.group(4).strip()
    # Windows ConPTY omits the reverse-video cursor. Its focused field uses ">"
    # and advertises Notepad in the footer, so other layouts still require the cursor cell.
    windows_field = (styled and row.group(2) == '>' and has_footer
                     and ' · ctrl+g to edit in Notepad · ' in footer and SGR.search(styled[typed]))
    dim_placeholder = bool(windows_field and ASK_DIM_PLACEHOLDER.search(styled[typed]))
    matches = (text is not None and not dim_placeholder
               and _ask_text_matches(styled[typed:rule], text, cursorless=bool(windows_field)))
    draft = matches or not ASK_TYPE.match(label)
    if draft and (not has_footer or (not matches and ASK_CHECK.match(label)) or
                  any(not line.strip() or _indent(line) <= column for line in raw[typed + 1:rule])):
        return lines, None
    lines = list(lines)
    lines[rule] = ''
    submit = cursor = False
    if draft:
        # Keep the field's identity stable, and never expose a terminal draft as
        # a selectable label or a detail in the prompt response.
        lines[typed:rule] = [row.string[:row.start(4)] + 'Type something.'] + [''] * (rule - typed - 1)
    else:
        for index in range(typed + 1, rule):
            match = ASK_SUBMIT.match(lines[index] or '')
            if match:
                submit, cursor = True, bool(match.group(1))
                lines[index] = ''
    ready = (styled and not draft and (ASK_EMPTY_CURSOR.search(styled[typed])
                                     or (dim_placeholder and typed + 1 == rule)))
    return lines, {'submit': submit, 'cursor': cursor, 'draft': draft, 'textMatches': matches,
                   'textReady': bool(ready)}


def parse_menu(screen, *, text=None):
    """The numbered selection menu at the bottom of a TUI screen, or None.

    Only a block that ends the screen counts, so numbered lists in an answer above
    the input line are not menus. The fingerprint leaves out the cursor position
    (and an AskUserQuestion menu's check marks, which the answer itself changes).
    """
    screen = str(screen or '').replace('\r', '')
    styled = screen.split('\n') if text is not None else ()
    plain = SGR.sub('', screen) if styled else screen
    codex = _codex_question(plain, styled, text)
    if codex is not None:
        return codex or None
    lines, ask = _ask_lines(_screen_lines(plain), plain.split('\n'), styled, text)
    last = next((index for index in range(len(lines) - 1, -1, -1) if lines[index]), None)
    if last is None:
        return None
    end = None
    for index in range(last, max(last - MENU_TAIL, 0) - 1, -1):
        line = lines[index]
        if not line:
            continue
        if MENU_OPTION.match(line):
            end = index
            break
        if INPUT_PROMPT.match(line):
            return None
    if end is None:
        return None
    found, expected, index = [], None, end
    while index >= 0:
        line = lines[index]
        if line is None or (found and found[-1][0] - index > MENU_GAP):
            return None
        match = MENU_OPTION.match(line) if line else None
        if match:
            number = int(match.group(3))
            if expected is not None and number != expected:
                return None
            found.append((index, match))
            if number == 1:
                break
            expected = number - 1
        index -= 1
    if len(found) < 2 or int(found[-1][1].group(3)) != 1:
        return None
    found.reverse()
    options, cursors = [], []
    for position, (index, match) in enumerate(found):
        column = match.start(3)
        stop = found[position + 1][0] if position + 1 < len(found) else last + 1
        details = []
        for line in lines[index + 1:stop]:
            if not line or not line.strip():
                if position + 1 == len(found):
                    break  # the last option's description is contiguous; hints follow a gap
                continue
            if _indent(line) <= column or INPUT_PROMPT.match(line):
                if position + 1 < len(found):
                    return None  # an unindented row between options: not one menu
                break  # guidance under the last option ("Enter to select")
            details.append(line.strip())
        number = int(match.group(3))
        if match.group(2):
            cursors.append(number)
        options.append({'number': number, 'label': match.group(4).rstrip(), 'detail': '\n'.join(details)})
    groups, current_group, index = [], [], found[0][0] - 1
    while index >= 0 and len(groups) < 2:
        line = lines[index]
        if line is None:
            break
        if line.strip():
            current_group.append(line)
        elif current_group:
            groups.append(current_group)
            current_group = []
        index -= 1
    if current_group and len(groups) < 2:
        groups.append(current_group)
    kept = []  # bottom-up, nearest the options first
    for number, group in enumerate(groups):
        for line in group:
            if len(kept) < QUESTION_LINES:
                kept.append((number, line))
    kept.reverse()
    margin = min((_indent(line) for _, line in kept), default=0)
    rows, previous = [], None
    for number, line in kept:
        if previous is not None and number != previous:
            rows.append('')
        rows.append(line[margin:])
        previous = number
    question = '\n'.join(rows)
    multi = any(o['label'].startswith(MULTI_MARKS) for o in options)
    if ask:
        if ask['cursor']:
            cursors.append(None)  # the cursor is on the Submit row, not an option
        for position, option in enumerate(options):
            check = ASK_CHECK.match(option['label'])
            if check:
                option['label'] = option['label'][check.end():]
                option['checked'] = check.group(1) != ' '
            option['extra'] = position >= len(options) - 2
    # The tab line's "☐ 과일" turns "☒ 과일" once an option of that question is marked.
    hashed = ASK_TAB_MARK.sub('☐', question) if ask else question
    fingerprint = hashlib.sha256(json.dumps(
        [hashed, [[o['number'], o['label'], o['detail']] for o in options]],
        ensure_ascii=False).encode()).hexdigest()
    menu = {'question': question, 'options': options,
            'current': cursors[0] if len(cursors) == 1 else None,
            'multi': multi, 'fingerprint': fingerprint}
    if ask:
        menu.update(layout='ask', submit=ask['submit'], onSubmit=ask['cursor'] and not cursors[:-1])
        if ask['draft']:
            menu['draft'] = True
        if ask['textMatches']:
            menu['textMatches'] = True
        if ask['textReady']:
            menu['textReady'] = True
    return menu


class Chat:
    @staticmethod
    def model_settings(value):
        from native_chat import model_settings
        if not isinstance(value, dict): return {}
        result = model_settings({**value, 'reasoningEffort': value.get('effort')})
        if value.get('observed') in ('last_response', 'runtime'): result['observed'] = value['observed']
        if isinstance(value.get('next'), dict):
            result['next'] = model_settings({**value['next'], 'reasoningEffort': value['next'].get('effort')})
        return result
    def __init__(self, board, workflow, state_dir):
        self.board, self.workflow = board, workflow
        self.root = Path(state_dir) / 'chat'
        self.boot = None
        self.lock = threading.RLock()
        self.cache = {}
        # state key -> (epoch seconds, the last view read from its host), shown read-only while
        # that host cannot be reached (_stale).
        self.last_good = {}
        self.cache_epoch = 0
        self.read_sequence = 0
        self.upload_gate = threading.BoundedSemaphore(2)
        # Serialises what the board types into one session's terminal (pastes, menu keys):
        # one lock per session (_claude_lock_for), so a slow session never holds up another.
        self.claude_locks = {}
        # Terminals a send opened that were still loading when it gave up.
        self.unsettled = set()
        # Conversations whose attach is being opened ahead of a send (warm), one at a time, so
        # two warm-ups never both pass the room check and push out another connection.
        self.warming = set()
        self.warm_gate = threading.Lock()
        from prompt_receipts import PromptReceipts
        self.prompt_receipts = PromptReceipts(state_dir)
        # state key -> {request id: monotonic expiry}, oldest first.
        self.waiting = {}
        # state key -> the newest remote read in progress (StateRead).
        self.reads = {}
        # Times a send's steps (SendTiming).
        self.clock = time.monotonic
        self.verify_clock = time.monotonic
        self.sleep = time.sleep

    @staticmethod
    def identity(source):
        return {k: source.get(k) for k in ('host', 'agent', 'home', 'id')}

    @classmethod
    def watch_identity(cls, source):
        identity = cls.identity(source)
        if source.get('agent') == 'claude':
            if source.get('sessionId'):
                identity['sessionId'] = source['sessionId']
            if source.get('listedKind'):
                identity['kind'] = source['listedKind']
                if source.get('cwd'):
                    identity['cwd'] = source['cwd']
        return identity

    @classmethod
    def state_key(cls, source):
        # The conversation cache key; event watchers use the same key (events.watch_key).
        return json.dumps(cls.watch_identity(source), sort_keys=True)

    def resolve(self, ref, allow_chat_source=False):
        """The listed source a client reference names, whether or not its host is reachable."""
        if not isinstance(ref, dict):
            raise ValueError('작업을 선택해 주세요.')
        # Ordinary messages stay on the selected source even after a transfer.
        # A fresh destination is accepted only from server-written nativeSource metadata.
        try:
            resolver = getattr(self.workflow, 'resolve_source', self.board.source)
            source = resolver(ref)
            # Found among the board's rows of exactly this agent.
            source.setdefault('agent', ref.get('agent'))
            return source
        except ValueError:
            kind = ref.get('kind') if ref.get('agent') == 'claude' else None
            for terminal in self.workflow.terminals.list():
                native = terminal.get('nativeSource') or terminal.get('metadata', {}).get('nativeSource')
                if (isinstance(native, dict) and self.identity(native) == self.identity(ref or {})
                        and (not kind or native.get('kind') == kind)
                        and (not kind or not ref.get('cwd') or native.get('cwd') == ref['cwd'])
                        and (not ref.get('sessionId') or native.get('sessionId') == ref['sessionId'])):
                    return {**native, 'title': terminal.get('title', '이어가는 작업'),
                            **({'listedKind': kind} if kind else {})}
                selected = terminal.get('chatSource') or terminal.get('metadata', {}).get('chatSource')
                if (allow_chat_source and isinstance(selected, dict) and self.identity(selected) == self.identity(ref)
                        and (not kind or selected.get('kind') == kind)
                        and (not kind or not ref.get('cwd') or selected.get('cwd') == ref['cwd'])
                        and (not ref.get('sessionId') or selected.get('sessionId') == ref['sessionId'])):
                    return {**selected, 'readOnly': True, **({'listedKind': kind} if kind else {})}
            raise

    def source(self, ref, sending=True):
        """The listed source and its host. Sending needs the host's collection to be up; a read
        does not (right after a restart nothing is collected yet, and a host that went away
        still has the conversation last read, see _stale)."""
        source = self.resolve(ref, allow_chat_source=True) if not sending else self.resolve(ref)
        host = next(h for h in self.board.hosts if h['name'] == source['host'])
        if sending and not self.board.state[host['name']]['ok']:
            raise RuntimeError('기기 연결을 다시 확인한 뒤 메시지를 보내 주세요.')
        return source, host

    def rpc(self, host, action, source, _timeout=20, **kwargs):
        return self.workflow.transfers.rpc(host, 'chat', {'action': action, 'source': source, **kwargs}, timeout=_timeout)

    def _direct_session(self, source):
        guard = getattr(self.workflow, 'ensure_direct_session', None)
        if guard is not None:
            guard(source)

    @staticmethod
    def attachment_history(items):
        from launch import scrub_text
        from native_chat import _manifest
        return [{**item, 'name': scrub_text(item['name'])} for item in _manifest(items)]

    @staticmethod
    def receipt(result, request_id):
        status = result.get('delivery') or result.get('status') or 'unknown'
        if status in ('rejected', 'not_delivered'): status = 'failed'
        return {'requestId': request_id, 'status': status,
                'confirmed': result.get('confirmed', False),
                'readbackConfirmed': result.get('readbackConfirmed', False),
                'currentSnapshotConfirmed': result.get('currentSnapshotConfirmed', result.get('readbackConfirmed', False)),
                'acknowledged': result.get('acknowledged', False),
                'turnId': result.get('turnId'),
                'reason': result.get('reason'),
                **({'submitBlocked': True} if result.get('submitBlocked') is True else {}),
                **({'deliveryVerified': result['deliveryVerified']} if 'deliveryVerified' in result else {}),
                **({'responseObserved': result['responseObserved']} if 'responseObserved' in result else {}),
                **({'failureCode': 'server_overloaded'} if status == 'failed' and result.get('confirmed') is True
                   and result.get('failureCode') == 'server_overloaded' else {}),
                'attachments': Chat.attachment_history(result.get('attachments', [])),
                # A Claude send that attached the session's board terminal names it: the screen
                # reads its terminal list then (its marks show the terminal at once).
                **({'terminalId': result['terminalId']} if result.get('terminalId') else {})}

    def state(self, data, watching=False):
        """The conversation view. A watcher read (watching=True) also carries the receipts
        clients recently asked for, so their next read is answered from the cache; a read
        still in progress is shared by readers asking for a subset of its receipts."""
        ref = data.get('source')
        source, host = self.source(ref, sending=False)
        identity = self.identity(source)
        key = self.state_key(source)
        follow = getattr(self.workflow, 'continued_ref', None)
        continued = follow(ref) if callable(follow) else ref
        # Claude Code sent the session this reference names to the background, and its
        # conversation was read from the session it continues in (Workflow.resolve_source).
        followed = (continued is not ref and isinstance(continued, dict) and source.get('agent') == 'claude'
                    and source.get('sessionId') and source.get('sessionId') == continued.get('sessionId')
                    and source.get('sessionId') != (ref.get('sessionId') or ref.get('id')))
        def client_view(view):
            if followed:
                # A screen checks the answer against the session it asked about: it is told
                # that route, and where the conversation runs now.
                asked = {**{k: ref.get(k) for k in ('host', 'agent', 'home', 'id')},
                         **({'sessionId': ref['sessionId']} if ref.get('sessionId') else {})}
                return {**view, 'route': asked, 'continuedIn': self.watch_identity(source)}
            # Legacy clients still receive their original route shape even when
            # the representative was resolved with an exact execution kind.
            return {**view, 'route': identity} if source.get('listedKind') and not ref.get('kind') else view

        request_id = data.get('requestId')
        if request_id is not None and (not isinstance(request_id, str) or not STATE_REQUEST.fullmatch(request_id)):
            raise ValueError('메시지 요청 식별자가 올바르지 않습니다.')
        additional = data.get('requestIds', [])
        if (not isinstance(additional, list) or len(additional) > 20
                or any(not isinstance(identifier, str) or not STATE_REQUEST.fullmatch(identifier) for identifier in additional)):
            raise ValueError('한 번에 확인할 메시지는 올바른 식별자로 20개까지 선택할 수 있습니다.')
        request_ids = list(dict.fromkeys(([request_id] if request_id else []) + additional))
        if len(request_ids) > 20:
            raise ValueError('한 번에 확인할 메시지는 20개까지 선택할 수 있습니다.')
        with self.lock:
            now = time.monotonic()
            if watching:
                # The watcher's own reads never extend how long an id is waited for.
                request_ids = carried = self._waiting_ids(key, now)
            else:
                self._remember(key, request_ids, now)
                # A new read also carries every id still waited on here, so the watcher's
                # read and other clients' reads can share it.
                carried = list(dict.fromkeys(request_ids + self._waiting_ids(key, now)))
            cached = self.cache.get(key)
            fresh = WATCH_CACHE_SECONDS if watching else STATE_CACHE_SECONDS
            if not (cached and self.board.state[host['name']]['ok']
                    and cached[3] == source.get('cwd') and cached[5] == source.get('sessionId') and now - cached[0] < fresh
                    and cached[4].issuperset(request_ids)):
                cached = None
                shared = self.reads.get(key)
                # Shared only when it started after the latest send or terminal input (the same
                # epoch) and carries every id asked for here.
                if (shared is not None and shared.epoch == self.cache_epoch and shared.cwd == source.get('cwd')
                        and shared.session_id == source.get('sessionId')
                        and shared.ids.issuperset(request_ids)):
                    shared.joined += 1
                else:
                    shared = None
                    self.read_sequence += 1
                    sequence, epoch = self.read_sequence, self.cache_epoch
                    read = self.reads[key] = StateRead(carried, epoch, source.get('cwd'), source.get('sessionId'))
        if cached:
            return client_view(self._cached_view(cached[1], request_ids, recheck_pane=True))
        if shared is not None:
            return client_view(self._shared_view(shared, request_ids))
        if watching:
            kwargs = {'requestIds': carried} if carried else {}
        else:
            kwargs = {'requestId': request_id} if request_id else {}
            extra = [identifier for identifier in carried if identifier not in request_ids]
            if additional or extra:
                kwargs['requestIds'] = additional + extra
        try:
            response = self._read_state(source, host, identity, key, carried, kwargs, sequence, epoch)
        except Exception as exc:
            read.error = exc
            raise
        else:
            read.response = response
        finally:
            with self.lock:
                if self.reads.get(key) is read:
                    del self.reads[key]
            read.done.set()
        return client_view(self._cached_view(response, request_ids))

    def _shared_view(self, shared, request_ids):
        """The asked receipts from another reader's read; its failure is this reader's too."""
        if not shared.done.wait(STATE_SHARE_SECONDS):
            raise RuntimeError(STATE_UNAVAILABLE)
        if shared.error is not None:
            raise shared.error
        if shared.response is None:
            raise RuntimeError(STATE_UNAVAILABLE)
        # A send after this reader joined keeps the result out of the cache, not from this reader.
        return self._cached_view(shared.response, request_ids, recheck_pane=True)

    def _read_state(self, source, host, identity, key, request_ids, kwargs, sequence, epoch):
        """One remote read with the receipts of `request_ids`, cached unless a send or a newer
        read came in meanwhile."""
        observations = getattr(self.board, 'runtime_observations', None)
        observation_request = observations.begin() if observations else None
        if not self.board.state[host['name']]['ok']:
            stale = self._stale(key, source, request_ids)
            if stale is not None:
                return stale
        read_source = source
        claude = source.get('agent') == 'claude'
        windows = host.get('platform') == 'windows'
        if claude and not windows and source.get('kind') == 'background' and source.get('sessionId'):
            # The old card may need the resumed process's selector for the host read.
            try:
                read_source = self._resumed_claude_source(source, self._board_terminal(source), windows)
            except (RuntimeError, OSError, ValueError):
                pass
        if claude and not windows:
            if read_source is source and self.board.state[host['name']].get('live'):
                # This row came from the host's resident watch seconds ago: the host may take its
                # phase instead of running `claude agents` for every read (native_chat._listed_row).
                kwargs['liveRow'] = True
            if read_source.get('kind') == 'interactive':
                kwargs['allowMissingTranscript'] = True
        try:
            result = self.rpc(host, 'read', read_source, **kwargs)
        except (RuntimeError, OSError, ValueError) as exc:
            saved_codex = (source.get('phase') in ('closed', 'notLoaded') or source.get('appServer') == 'off'
                           or source.get('state') == 'notLoaded')
            if source.get('agent') != 'codex' or not saved_codex:
                from transfer import WorkerError
                from transfer_native import DEADLINE_EXCEEDED
                # Only a host that could not be reached, or did not answer in time (its helper's
                # own deadline included), shows its last read; a failure the host reported, or a
                # request refused here, is shown as it is.
                late = isinstance(exc, WorkerError) and str(exc) == DEADLINE_EXCEEDED
                reported = isinstance(exc, (ValueError, WorkerError)) and not late
                stale = None if reported else self._stale(key, source, request_ids,
                                                          slow=self.board.state[host['name']]['ok'])
                if stale is not None:
                    return stale
                raise
            # A disconnected daemon does not erase the saved conversation.
            try:
                result = self.board.read(source['host'], 'codex', source['id'], source['home'], fresh=True)
            except (RuntimeError, OSError, ValueError):
                result = {'error': 'unavailable'}
            if result.get('error'):
                result = {'messages': [], 'conversationUnavailable': True,
                          'reason': '앱 서버 연결이 없어 대화 기록을 불러오지 못했습니다. 세션을 다시 열어 확인해 주세요.'}
            result = {**result, 'phase': result.get('phase', 'unknown') if host.get('platform') == 'windows' else 'closed',
                      'runtimeKnown': False, 'capabilities': {'canSend': False}, 'readOnly': True}
        caps = result.get('capabilities', {})
        phase = result.get('phase', 'unavailable')
        if phase == 'notLoaded': phase = 'closed'
        if phase == 'unknown' and not result.get('readOnly') and host.get('platform') != 'windows': phase = 'unavailable'
        from server import scrub_payload
        messages = scrub_payload(result.get('messages', []))
        receipts = []
        for request_id in request_ids:
            if claude:
                receipt = self._claude_receipt(source, request_id,
                                               (result.get('messages') or []) if windows else messages,
                                               result.get('queuedPrompts'), windows)
            else:
                receipt = next((receipt for receipt in result.get('receipts', [])
                                if isinstance(receipt, dict) and receipt.get('requestId') == request_id),
                               {'delivery': 'unknown', 'reason': '전송 결과를 확인하지 못했습니다. 상태를 다시 확인해 주세요.'})
            receipts.append(self.receipt(receipt, request_id))
        for message in messages:
            if not isinstance(message, dict):
                continue
            if windows and claude:
                message.pop('transcriptAt', None)
                message.pop('queuedPrompt', None)
            if isinstance(message.get('attachments'), list):
                from launch import scrub_text
                message['attachments'] = [{**item, 'name': scrub_text(item['name'])}
                                          if isinstance(item, dict) and isinstance(item.get('name'), str) else item
                                          for item in message['attachments']]
        # Recheck the terminal after the host read, which can outlast its process.
        try:
            terminal, terminal_failed = self._board_terminal(source), False
        except (RuntimeError, OSError, ValueError):
            terminal, terminal_failed = None, True
        observe = getattr(self.workflow.terminals, "observe_work", None)
        if terminal and observe and isinstance(messages, list):
            observe(terminal["id"], messages)
        if claude and terminal:
            try:
                live = terminal_model_settings(self._capture_terminal(terminal, touch=False))
                read = result.get('modelSettings') or {}
                # The screen's "opus" does not replace the "claude-opus-5-5" a response recorded.
                if live.get('model') and live['model'] in str(read.get('model') or '').lower():
                    live.pop('model')
                if live:
                    result['modelSettings'] = {**read, **live, 'observed': 'runtime'}
            except (RuntimeError, ValueError, KeyError, OSError):
                pass
        action = None
        if claude:
            supported, reason, action = self._claude_capability(source, terminal, terminal_failed, windows)
        else:
            supported, reason = bool(caps.get('canSend')), caps.get('reason') or result.get('reason')
        capability = {'supported': supported, 'attachments': bool(source.get('cwd')),
                      'reason': None if supported else reason}
        if claude and not supported and reason == CLAUDE_CONNECTING:
            capability['connecting'] = True
        if action:
            # What the user can do to make sending possible ("open_terminal": the board's terminal button).
            capability['action'] = action
        recovery = None
        if not claude and phase in ('closed', 'notLoaded'):
            try:
                preview = self.workflow.resume_preview(source)
                recovery = {'supported': preview.get('allowed') is True,
                            'closedByBoard': preview.get('blockedByBoard') is True,
                            'action': 'resume_session' if preview.get('allowed') else None,
                            'reason': preview.get('reason')}
            except (RuntimeError, ValueError, OSError):
                recovery = {'supported': True, 'closedByBoard': False, 'action': 'refresh_host',
                            'reason': '재개 가능 여부를 확인하지 못했습니다. 기기 연결을 다시 확인해 주세요.'}
            if recovery.get('action') == 'resume_session':
                capability['action'] = 'resume_session'
                capability['reason'] = '연결이 끝난 세션입니다. 같은 대화를 다시 열어 이어갈 수 있습니다.'
            elif recovery.get('reason'):
                capability['reason'] = recovery['reason']
        elif claude and result.get('sessionNotListed') is True and not windows and terminal is None and not terminal_failed:
            # Its process ended; the host read its own transcript (native_chat._saved_claude_row).
            capability['supported'] = False
            recovery = self._claude_recovery(source)
            if recovery.get('action') == 'resume_session':
                capability.update(action='resume_session', reason=recovery['reason'])
            elif recovery.get('reason'):
                capability['reason'] = recovery['reason']
        route = self.watch_identity(source) if claude else identity
        response = {'route': route, 'phase': phase,
                    'capability': capability,
                    'messages': messages,
                    # Rows before these were left out (collector.recent_window, the read's range).
                    'olderOmitted': result.get('olderOmitted') is True,
                    'modelSettings': self.model_settings(result.get('modelSettings')),
                    'receipts': receipts, 'maxAttachmentBytes': MAX_FILE, 'maxAttachments': MAX_ATTACHMENTS,
                    'requiresNativeTerminal': phase == 'needs_input' if claude else
                    result.get('requiresNativeTerminal', phase == 'needs_input'),
                    # A menu on the board terminal's screen; the web may answer it.
                    'prompt': self._screen_prompt(terminal, source) if terminal else None,
                    # A background Claude session can be attached to read its menu.
                    'promptOpenable': bool(claude and source.get('kind') == 'background'
                                           and terminal is None and not terminal_failed)}
        if recovery is not None:
            response['recovery'] = recovery
        if result.get('conversationUnavailable'):
            response['conversationUnavailable'] = True
        if claude and result.get('executionMode') == 'one-shot':
            response.update(executionMode='one-shot',
                            readOnly=True, prompt=None, promptOpenable=False, requiresNativeTerminal=False)
            response['capability'] = {'supported': False, 'attachments': False,
                                      'reason': '일회성 작업은 후속 대화를 받지 않습니다. 요청한 에이전트에서 이어가 주세요.'}
            notice = result.get('historyNotice')
            if (result.get('transcriptAvailability') == 'disabled'
                    and isinstance(notice, dict) and notice.get('code') == 'not_persisted'):
                response.update(historyNotice={'code': 'not_persisted',
                                'message': '대화 기록을 저장하지 않는 일회성 실행입니다. 실행 상태를 확인하고 결과는 요청한 에이전트에서 확인해 주세요.'},
                                transcriptAvailability='disabled')
        bot_lookup = getattr(self.workflow, 'bot_request', None)
        if bot_lookup is not None and bot_lookup(source):
            response.update(readOnly=True, recovery=None, prompt=None, promptOpenable=False)
            response['capability'] = {'supported': False, 'attachments': False,
                                      'reason': '봇 요청입니다. 원래 봇의 권한과 사용 범위로 이어가 주세요.'}
        # Since when the agent works (epoch seconds), for "작업 중 · 12분 34초": Codex sends its
        # running turn's startedAt; Claude, which records no turn start, its newest prompt's
        # time (workingSinceApprox). Nothing while the agent is not working.
        since = result.get('workingSince')
        valid = (phase == 'working' and isinstance(since, (int, float)) and not isinstance(since, bool)
                 and since > 0)
        response['workingSince'] = int(since) if valid else None
        response['workingSinceApprox'] = bool(valid and result.get('workingSinceApprox'))
        # Stable native references let work summaries cite the actual message/turn.
        for field in ('activeTurnId', 'activeFlags', 'turns', 'updatedAt'):
            if field in result:
                response[field] = scrub_payload(result[field])
        if result.get('readOnly'):
            response['readOnly'] = True
        if type(result.get('runtimeKnown')) is bool:
            response['runtimeKnown'] = result['runtimeKnown']
        reason = result.get('runtimeReason')
        if isinstance(reason, str):
            response['runtimeReason'] = scrub_payload(reason[:600])
        reason_code = result.get('runtimeReasonCode')
        if isinstance(reason_code, str) and re.fullmatch(r'[a-z_]{1,80}', reason_code):
            response['runtimeReasonCode'] = reason_code
        # Transport ownership is independent of the native CLI's runtime phase.
        connected_input = bool(claude and terminal and not terminal_failed and response['capability']['supported'])
        if connected_input:
            response['terminalConnection'] = {'connected': True, 'id': terminal['id']}
            if launcher_claude(terminal):
                response['_launcherClaudeTerminal'] = terminal['id']
        if observation_request is not None:
            observed = {**result, 'phase': phase, 'runtimeReason': response.get('runtimeReason')}
            if host.get('platform') != 'windows':
                from runtime_observation import native_result
                observed = native_result(observed, source['agent'])
            annotation = (observations.current(source) if kwargs.get('liveRow') else None)
            if annotation is None:
                if kwargs.get('liveRow'):
                    observed['runtimeKnown'] = False
                annotation = observations.accept(source, observed, observation_request, 90)
            response.update(annotation)
            # A later-started poll/read already won: do not publish the older status.
            accepted = annotation['runtimeObservation']
            response.update(phase=accepted['phase'], runtimeKnown=accepted['known'])
            if not accepted['known']:
                response.update(prompt=None, promptOpenable=False, workingSince=None)
            if not accepted['known'] and not connected_input:
                response.update(capability={**response['capability'], 'supported': False,
                                            'reason': response.get('runtimeReason') or response['capability'].get('reason') or
                                            '현재 실행 상태를 확인하지 못했습니다. 터미널에서 확인해 주세요.'})
            if not kwargs.get('liveRow') and accepted['requestSeq'] != observation_request:
                response.update(readOnly=True, prompt=None, promptOpenable=False, recovery=None,
                                stateReadSuperseded=True,
                                workingSince=None, requiresNativeTerminal=False,
                                capability={'supported': False, 'attachments': False,
                                            'reason': '더 최근 상태가 도착했습니다. 상태를 다시 확인해 주세요.'})
        with self.lock:
            cached = self.cache.get(key)
            # The ids whose receipts this read carries are kept with it: a later read may
            # use it only for a subset of them. A send or a newer read must also prevent
            # an earlier in-flight snapshot from repopulating cache.
            if epoch == self.cache_epoch and (cached is None or sequence > cached[2]):
                if key not in self.cache and len(self.cache) >= 64:
                    self.cache.pop(next(iter(self.cache)))
                self.cache[key] = (time.monotonic(), response, sequence, source.get('cwd'),
                                   frozenset(request_ids), source.get('sessionId'))
            # Newest read last: the least recently read conversation leaves first.
            last = self.last_good.get(key)
            if epoch == self.cache_epoch and (last is None or sequence > last[4]):
                self.last_good.pop(key, None)
                if len(self.last_good) >= 64:
                    self.last_good.pop(next(iter(self.last_good)))
                self.last_good[key] = (time.time(), response, source.get('cwd'), source.get('sessionId'), sequence)
        return response

    def _stale(self, key, source, request_ids, slow=False):
        """The conversation as last read, read-only, while its host cannot be reached, or None
        when none was read for this exact session (a reused Claude id or a moved folder is
        another conversation). Never cached, so the next read asks the host again; its state
        then is unknown, so nothing of the last read's work or actions carries over."""
        with self.lock:
            entry = self.last_good.get(key)
        if entry is None or entry[2:4] != (source.get('cwd'), source.get('sessionId')):
            return None
        at, last = entry[:2]
        known = {receipt['requestId']: receipt for receipt in last.get('receipts', [])}
        receipts = [known.get(request_id) or self.receipt(
            {'delivery': 'unknown', 'reason': '기기에 연결되지 않아 전송 결과를 확인하지 못했습니다.'}, request_id)
            for request_id in request_ids]
        receipts = [{**receipt, 'currentSnapshotConfirmed': False} if 'responseObserved' in receipt else receipt
                    for receipt in receipts]
        capability = {name: value for name, value in last.get('capability', {}).items() if name != 'action'}
        # slow: the host is reachable but did not answer in time (not "not connected").
        capability.update(supported=False, attachments=False,
                          reason='기기가 제때 답하지 않아 마지막으로 읽은 대화를 보여 줍니다. 곧 다시 읽습니다.' if slow
                          else '기기에 연결되지 않아 마지막으로 읽은 대화를 보여 줍니다. 연결되면 다시 읽습니다.')
        observation = last.get('runtimeObservation')
        annotation = {}
        if isinstance(observation, dict):
            annotation = {'runtimeObservation': {**observation, 'known': False, 'phase': 'unknown',
                                                  'reasonCode': 'read_unavailable'},
                          'lastKnown': observation if observation.get('known') else last.get('lastKnown')}
        return {**last, **annotation, 'receipts': receipts, 'capability': capability, 'stale': True, 'staleSince': int(at),
                'phase': 'unavailable', 'workingSince': None, 'recovery': None,
                'runtimeKnown': False, 'runtimeReason': capability['reason'],
                'readOnly': True, 'prompt': None, 'promptOpenable': False}

    def _cached_view(self, response, request_ids, recheck_pane=False):
        """A cached view with only the requested receipts, in the requested order."""
        receipts = {receipt['requestId']: receipt for receipt in response['receipts']}
        view = {**response, 'receipts': [receipts[request_id] for request_id in request_ids]}
        launcher = view.pop('_launcherClaudeTerminal', None)
        if (recheck_pane and launcher and view['capability']['supported']
                and not self.workflow.terminals.claude_pane_available(launcher)):
            view['capability'] = {**view['capability'], 'supported': False, 'reason': CLAUDE_EXTERNAL}
            view['prompt'] = None
            view.pop('terminalConnection', None)
        return view

    def _remember(self, key, request_ids, now):
        """Note ids a client is waiting on (already validated); caller holds self.lock."""
        if not request_ids:
            return
        waiting = self.waiting.pop(key, {})
        for request_id in request_ids:
            waiting.pop(request_id, None)
            waiting[request_id] = now + WAITING_SECONDS
        while len(waiting) > WAITING_IDS:
            waiting.pop(next(iter(waiting)))
        # Most recently asked conversation last; the least recent one is dropped first.
        self.waiting[key] = waiting
        while len(self.waiting) > WAITING_CONVERSATIONS:
            self.waiting.pop(next(iter(self.waiting)))

    def _waiting_ids(self, key, now):
        """Ids still waited on in this conversation, oldest first; caller holds self.lock."""
        waiting = self.waiting.get(key)
        if not waiting:
            return []
        for request_id in [request_id for request_id, expiry in waiting.items() if expiry <= now]:
            del waiting[request_id]
        if not waiting:
            del self.waiting[key]
        return list(waiting)

    def _forget_state(self, source):
        # Terminal input changes what the next read must show; drop the cached view.
        if source.get('agent') == 'claude' and not source.get('sessionId'):
            try:
                source = self.resolve(source)
            except (ValueError, RuntimeError, OSError):
                pass
        with self.lock:
            self.cache_epoch += 1
            if source.get('agent') == 'claude':
                identity = self.watch_identity(source)
                identity.pop('kind', None)
                identity.pop('cwd', None)
                self.cache.pop(json.dumps(identity, sort_keys=True), None)
                for kind in ('interactive', 'background', 'bg'):
                    route = {**identity, 'kind': kind}
                    self.cache.pop(json.dumps(route, sort_keys=True), None)
                    if source.get('cwd'):
                        self.cache.pop(json.dumps({**route, 'cwd': source['cwd']}, sort_keys=True), None)
            else:
                self.cache.pop(self.state_key(source), None)

    # ---------- the board terminal attached to a session ----------
    @staticmethod
    def _same_native(native, source):
        if (not isinstance(native, dict) or native.get('host') != source.get('host')
                or native.get('agent') != source.get('agent')):
            return False
        if source.get('agent') == 'claude':
            from session_recovery import same_claude_conversation
            return same_claude_conversation(native, source)
        if source.get('agent') == 'codex':
            return (source.get('id') is not None and native.get('id') == source.get('id')
                    and (native.get('home') or '') == (source.get('home') or ''))
        return False

    def _board_terminal(self, source):
        fallback = resumed = None
        interactive = source.get('agent') == 'claude' and source.get('kind') == 'interactive'
        kind = source.get('listedKind') or ('interactive' if interactive else None)
        windows_claude = source.get('agent') == 'claude' and any(
            host['name'] == source.get('host') and host.get('platform') == 'windows' for host in self.board.hosts)
        for terminal in self.workflow.terminals.list():
            # A 새 세션 link guessed from start times may name another terminal's session:
            # it is shown as estimated and never receives a paste or a menu answer.
            info = {**(terminal.get('metadata') or {}), **terminal}
            if info.get('linkConfidence') == 'estimated':
                continue
            native = info.get('nativeSource')
            if terminal.get('alive') and not terminal.get('closed') and self._same_native(native, source):
                if not windows_claude and kind and native.get('kind') and native['kind'] != kind:
                    # A resume keeps the original background route on the terminal, but
                    # Claude lists the reopened process as interactive under its own worker ID.
                    if (resumed is None and kind == 'interactive' and native['kind'] == 'background'
                            and info.get('mode') == 'resume' and native.get('sessionId')
                            and native['sessionId'] == self._conversation_uuid(source)):
                        resumed = info
                    continue
                if launcher_claude(info):
                    if not self.workflow.terminals.claude_pane_available(terminal['id']):
                        continue
                    return info
                if not interactive:
                    return info
                if fallback is None:
                    fallback = info
        return fallback or resumed

    def _capture_terminal(self, terminal, **kwargs):
        if launcher_claude(terminal):
            kwargs['claude_input'] = True
        return self.workflow.terminals.capture(terminal['id'], **kwargs)

    def _claude_capability(self, source, terminal, failed, windows=False):
        """(supported, reason, action). Input goes through a live board terminal; for a background
        session without one, sending attaches it first (`_send_claude`)."""
        # A session waiting for the user can still take a reply; a menu on its
        # screen is checked at send time, right before anything is pasted.
        if failed:
            return False, TERMINAL_STATE, None
        if terminal:
            return True, None, None
        if source.get('kind') == 'background':
            return True, None, None
        if self._claude_connecting(source):
            return False, CLAUDE_CONNECTING, None
        if windows:
            # Chat connects it on send (or reports why the PC cannot resume it).
            return False, CLAUDE_WINDOWS_OPEN, 'open_terminal'
        # An interactive session cannot be attached (launch.build_launch), so no button is offered.
        return False, CLAUDE_EXTERNAL, None

    @staticmethod
    def _resumed_claude_source(source, terminal, windows):
        # The matched board terminal keeps the old worker in its route. The reopened
        # process is interactive and must be looked up by its conversation on the host.
        if (not windows and source.get('agent') == 'claude' and source.get('kind') == 'background'
                and source.get('sessionId') and terminal and terminal.get('mode') == 'resume'):
            return {**source, 'id': source['sessionId'], 'kind': 'interactive', 'listedKind': 'interactive'}
        return source

    def _claude_recovery(self, source):
        """The 세션 다시 열기 offer of a Claude session whose process ended (resume_preview on its host)."""
        try:
            preview = self.workflow.resume_preview(source)
        except (RuntimeError, ValueError, OSError):
            return {'supported': True, 'closedByBoard': False, 'action': 'refresh_host',
                    'reason': '다시 열 수 있는지 확인하지 못했습니다. 기기 연결을 다시 확인해 주세요.'}
        allowed = preview.get('allowed') is True
        return {'supported': allowed, 'closedByBoard': preview.get('blockedByBoard') is True,
                'action': 'resume_session' if allowed else None,
                'reason': (CLAUDE_RELEASED if self._run_released(source) else CLAUDE_ENDED) if allowed
                else preview.get('reason')}

    def _run_released(self, source):
        """The board's idle sweep ended this session's run (its kept record says run_ended)."""
        recoveries = getattr(self.workflow, 'recoveries', None)
        try:
            record = recoveries.get(source) if recoveries is not None else None
        except (RuntimeError, ValueError, OSError, KeyError):
            return False
        return isinstance(record, dict) and (record.get('provenance') or {}).get('closure') == 'run_ended'

    def _resume_claude_terminal(self, ref, source, host, request_id):
        """Reopen an ended Claude conversation (`claude --resume <sessionId>`, server plan resume),
        then wait until `claude agents` lists exactly it (interactive, this sessionId and folder)
        again: only then may a message be pasted. The terminal's nativeSource is the request's,
        so this listing is the proof that the resumed process is this conversation."""
        if source.get('sessionId'):
            ref = {**ref, 'sessionId': source['sessionId']}
        plan = self.workflow.plan({'source': ref, 'target': {
            'host': source['host'], 'agent': 'claude', 'account': 'claude:default'}, 'resume': True})
        if not plan.get('allowed'):
            raise SendRejected(plan.get('reason') or CLAUDE_EXTERNAL, 409)
        launch_id = 'chat_resume_' + hashlib.sha256(request_id.encode()).hexdigest()[:40]
        terminal = self.workflow.launch(plan['id'], launch_id)['terminal']
        info = {**(terminal.get('metadata') or {}), **terminal}
        if info.get('linkConfidence') == 'estimated' or not self._same_native(info.get('nativeSource'), source):
            raise SendRejected('같은 Claude 대화의 터미널인지 확인하지 못했습니다.', 409)
        listed = {**source, 'kind': 'interactive'}
        listed.pop('listedKind', None)
        deadline = time.monotonic() + CLAUDE_RESUME_SECONDS
        trusted = False
        while True:
            try:
                current = self.rpc(host, 'capabilities', listed)
                if current.get('kind') == 'interactive' and current.get('cwd') == source.get('cwd'):
                    break
            except (RuntimeError, OSError, ValueError):
                pass
            if not trusted:
                trusted = self._trust_resumed_folder(terminal['id'], source.get('cwd'))
            if time.monotonic() >= deadline:
                raise SendRejected(CLAUDE_RESUME_UNCONFIRMED, 409)
            self.sleep(0.5)
        if not self._settled(terminal['id']):
            self.unsettled.add(terminal['id'])
            raise SendRejected(CLAUDE_NOT_READY, 409)
        return terminal

    def _trust_resumed_folder(self, terminal_id, cwd):
        """Claude asks again on every start whether to trust the home folder ("Yes lasts for this
        session only"), so a reopened conversation from there waits on that gate and never lists.
        Ryan chose (2026-11-30) that the board answers Yes, only on the terminal it just opened
        for this exact conversation and only when the gate names the conversation's own folder."""
        try:
            screen = self.workflow.terminals.capture(terminal_id)
            chosen = claude_home_trust(screen, cwd)
            if chosen == 'no':
                # Enter only after the screen itself shows the cursor on Yes.
                self.workflow.terminals.send_keys(terminal_id, ['Down'])
                self.sleep(0.3)
                chosen = claude_home_trust(self.workflow.terminals.capture(terminal_id), cwd)
            keys = ['Enter'] if chosen == 'yes' else None if chosen else claude_trust_keys(screen, cwd)
            if keys:
                self.workflow.terminals.send_keys(terminal_id, keys)
                return True
        except (RuntimeError, OSError, ValueError):
            pass
        return False

    def _claude_connecting(self, source):
        """A new-session launcher may take a short time to record its exact Claude link."""
        started = source.get('startedAt')
        if isinstance(started, bool) or not isinstance(started, (int, float)):
            return False
        now = time.time()
        if not 0 <= now - started <= CLAUDE_LINK_WINDOW_SECONDS:
            return False
        try:
            terminals = self.workflow.terminals.list()
        except (RuntimeError, OSError, ValueError):
            return False
        for row in terminals:
            metadata = row.get('metadata') or {}
            native = row.get('nativeSource') or metadata.get('nativeSource')
            created = row.get('createdAt')
            program = row.get('program', metadata.get('program'))
            program_at = row.get('programAt', metadata.get('programAt'))
            program_menu = row.get('programMenu', metadata.get('programMenu'))
            typed = row.get('typed', metadata.get('typed'))
            waiting_for_program = (program is None
                                   and typed is True
                                   and (program_menu is True
                                        or program_at is None
                                        or (isinstance(program_at, (int, float))
                                            and not isinstance(program_at, bool)
                                            and program_at < started)))
            if (row.get('mode', metadata.get('mode')) == 'new-session'
                    and row.get('alive') and not row.get('closed') and not native
                    and (program == 'claude' or waiting_for_program)
                    and row.get('host', metadata.get('host')) == source.get('host')
                    and isinstance(created, int) and not isinstance(created, bool)
                    and 0 <= started - created <= CLAUDE_LINK_WINDOW_SECONDS):
                return True
        return False

    # ---------- approval / question menus answered from the web ----------
    @staticmethod
    def _present(menu, terminal, source):
        from launch import scrub_text
        # Display text is redacted like messages; the fingerprint stays the raw screen's.
        return {**menu, 'question': scrub_text(menu['question']),
                'options': [{**option, 'label': scrub_text(option['label']),
                             'detail': scrub_text(option['detail'])} for option in menu['options']],
                'terminalId': terminal['id'], 'agent': source.get('agent')}

    def _screen_prompt(self, terminal, source):
        try:
            menu = parse_menu(self._capture_terminal(terminal, touch=False))
        except (RuntimeError, ValueError, KeyError, OSError):
            return None
        return None if menu is None else self._present(menu, terminal, source)

    def _prompt_terminal(self, source):
        try:
            return self._board_terminal(source)
        except (RuntimeError, OSError, ValueError):
            raise PromptRejected(TERMINAL_STATE, code='terminal_unavailable') from None

    def prompt(self, data):
        action = data.get('action')
        if action not in ('open', 'answer', 'status'):
            raise ValueError('질문 요청 종류가 올바르지 않습니다.')
        request_id = data.get('requestId')
        if (action in ('answer', 'status') or request_id is not None) and (
                not isinstance(request_id, str) or not REQUEST.fullmatch(request_id)):
            raise ValueError('질문 응답 요청 식별자가 필요합니다.')
        source, host = self.source(data.get('source'), sending=action != 'status')
        self._direct_session(source)
        if action == 'status':
            return self._prompt_receipt_call('lookup', source, request_id)
        if action == 'open':
            return self._open_prompt(data.get('source'), source, request_id)
        fingerprint, number = data.get('fingerprint'), data.get('number')
        if not isinstance(fingerprint, str) or not re.fullmatch('[0-9a-f]{64}', fingerprint):
            raise ValueError('질문 식별값이 올바르지 않습니다.')
        if isinstance(number, bool) or not isinstance(number, int):
            raise ValueError('선택지 번호가 올바르지 않습니다.')
        if number <= 0:
            raise PromptRejected('메뉴에 없는 선택지입니다. 질문을 다시 확인해 주세요.')
        numbers = data.get('numbers')
        if numbers is not None:
            # A multiSelect question: the chosen option numbers, and as `number` their bit mask
            # (the receipt's one integer, so a retry with other choices is a different request).
            if (not isinstance(numbers, list) or not 1 <= len(numbers) <= PROMPT_MULTI_LIMIT
                    or any(isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= PROMPT_MULTI_LIMIT for n in numbers)
                    or len(set(numbers)) != len(numbers) or number != choice_mask(numbers)):
                raise ValueError('선택지 번호가 올바르지 않습니다.')
            numbers = sorted(numbers)
        text = data.get('text')
        if 'text' in data and (source['agent'] not in ('claude', 'codex') or numbers is not None
                or not isinstance(text, str) or not 1 <= len(text) <= PROMPT_TEXT_LIMIT
                or text != text.strip() or any(unicodedata.category(c) in ('Cc', 'Cs', 'Zl', 'Zp') for c in text)):
            raise ValueError('직접 입력은 앞뒤 공백 없이 한 줄로 1~256자까지 보낼 수 있습니다.')
        return self._answer_prompt(source, request_id, fingerprint, number, numbers, text)

    def _claude_lock_for(self, source):
        """The input lock of one conversation, made on first use. A listed row (agent id and
        sessionId) and a launched terminal's source (id = sessionId) of the same conversation
        share it, as they share its terminal (_same_native)."""
        key = json.dumps([source.get('host'), source.get('agent'),
                          source.get('home') if source.get('agent') == 'codex' else None,
                          source.get('sessionId') or source.get('id')])
        with self.lock:
            return self.claude_locks.setdefault(key, threading.Lock())

    def _open_prompt(self, ref, source, request_id):
        """Show a menu: attach a background Claude session first when it has no terminal."""
        turn = self._claude_lock_for(source)
        if not turn.acquire(timeout=30):
            raise PromptRejected(PROMPT_BUSY, code='busy')
        try:
            terminal = self._prompt_terminal(source)
            if terminal is None:
                if source.get('agent') != 'claude' or source.get('kind') != 'background':
                    raise PromptRejected(PROMPT_NO_TERMINAL, code='terminal_required')
                try:
                    terminal = self._open_claude_terminal(ref, source, request_id or 'prompt-' + secrets.token_hex(12))
                except SendRejected as exc:
                    raise PromptRejected(str(exc), exc.status, 'terminal_unavailable') from None
                except (ValueError, RuntimeError, OSError) as exc:
                    raise PromptRejected(str(exc) if isinstance(exc, (ValueError, RuntimeError)) else
                                         'Claude 터미널을 열지 못했습니다.', 409, 'terminal_unavailable') from None
        finally:
            turn.release()
        self._forget_state(source)
        return {'prompt': self._screen_prompt(terminal, source)}

    @staticmethod
    def _answer_refusal(menu, fingerprint, number, numbers=None, *, agent, text=None, chat_choice=False):
        if menu is None or menu['fingerprint'] != fingerprint:
            return PROMPT_CHANGED
        options = {option['number']: option for option in menu['options']}
        chosen = numbers if numbers is not None else [number]
        if menu.get('layout') == 'codexQuestion':
            if agent != 'codex' or menu.get('draft') or numbers is not None:
                return PROMPT_CHANGED
            if text is not None:
                other = options.get(menu['textNumber'], {}).get('extra')
                if (other or not options or 'optionCount' in menu) and number != menu['textNumber']:
                    return '이 선택지에는 직접 입력을 보낼 수 없습니다. 질문을 다시 확인해 주세요.'
                if not options:
                    return None
            elif options.get(number, {}).get('extra'):
                return '이 선택지에는 직접 입력으로 답해 주세요.'
        elif text is not None:
            option = options.get(number, {})
            if (agent != 'claude' or menu.get('layout') != 'ask' or menu['multi'] or menu.get('draft')
                    or not option.get('extra') or not ASK_TYPE.fullmatch(option['label'])):
                return '이 선택지에는 직접 입력을 보낼 수 없습니다. 질문을 다시 확인해 주세요.'
        elif chat_choice and menu['multi']:
            if menu.get('submit') and (menu.get('onSubmit') or menu['current'] in options):
                return None
            return '메뉴의 현재 선택 위치를 확인하지 못했습니다. 터미널에서 직접 선택해 주세요.'
        elif not chat_choice and menu.get('layout') == 'ask' and any(options.get(n, {}).get('extra') for n in chosen):
            return '직접 입력이나 대화로 답하기는 터미널에서 선택해 주세요.'
        if numbers is not None:
            if menu.get('layout') != 'ask' or not menu['multi'] or not menu.get('submit'):
                return PROMPT_CHANGED
            # Keys are counted from a marked option or the Submit row; not from "Chat about this".
            if not menu.get('onSubmit') and 'checked' not in options.get(menu['current'], {}):
                return '메뉴의 현재 선택 위치를 확인하지 못했습니다. 터미널에서 직접 선택해 주세요.'
            if any(n not in options or 'checked' not in options[n] for n in numbers):
                return '메뉴에 없는 선택지입니다. 질문을 다시 확인해 주세요.'
            return None
        if menu['multi']:
            return '여러 개를 고르는 메뉴는 웹에서 답할 수 없습니다. 터미널에서 직접 선택해 주세요.'
        if menu['current'] is None:
            return '메뉴의 현재 선택 위치를 확인하지 못했습니다. 터미널에서 직접 선택해 주세요.'
        if (number not in options
                or abs(number - menu['current']) >= PROMPT_KEY_LIMIT):
            return '메뉴에 없는 선택지입니다. 질문을 다시 확인해 주세요.'
        return None

    @staticmethod
    def _multi_keys(menu, numbers):
        """An AskUserQuestion multiSelect menu: Enter on each option whose mark must change (the
        cursor stays on it), then down to the Submit row below the last marked option."""
        def move(start, end):
            return ['Down'] * (end - start) if end > start else ['Up'] * (start - end)
        marked = [option for option in menu['options'] if 'checked' in option]
        submit = max(option['number'] for option in marked) + 1
        position = submit if menu.get('onSubmit') else menu['current']
        keys = []
        for option in marked:
            if option['checked'] != (option['number'] in numbers):
                keys += move(position, option['number']) + ['Enter']
                position = option['number']
        return keys + move(position, submit)

    @staticmethod
    def _marked_as(menu, fingerprint, numbers):
        """The same multiSelect menu with exactly `numbers` marked and the cursor on Submit."""
        return (menu is not None and menu['fingerprint'] == fingerprint and menu.get('onSubmit') is True
                and sorted(o['number'] for o in menu['options'] if o.get('checked')) == numbers)

    def _answer_prompt(self, source, request_id, fingerprint, number, numbers=None, text=None):
        """Move the menu cursor and press Enter, at most once per request id. A multiSelect
        question's marks are set first and seen on screen before its Submit row is pressed."""
        signature = {'text_hash': hashlib.sha256(text.encode()).hexdigest()} if text is not None else {}

        def saved():
            receipt = self._prompt_receipt_call('lookup', source, request_id, fingerprint, number, **signature)
            if receipt['status'] == 'not_found':
                return None
            return self._prompt_receipt_view(receipt)

        previous = saved()
        if previous:
            return previous
        turn = self._claude_lock_for(source)
        if not turn.acquire(timeout=30):
            raise PromptRejected(PROMPT_BUSY, code='busy')
        try:
            previous = saved()
            if previous:
                return previous
            terminal = self._prompt_terminal(source)
            if terminal is None:
                raise PromptRejected(PROMPT_NO_TERMINAL, code='terminal_required')
            try:
                menu = parse_menu(self._capture_terminal(terminal))
            except (RuntimeError, ValueError, KeyError, OSError):
                raise PromptRejected('터미널 화면을 확인하지 못해 선택을 보내지 않았습니다. 다시 시도해 주세요.',
                                     code='terminal_unavailable') from None
            chat_choice = (source['agent'] == 'claude' and text is None and numbers is None and menu is not None
                           and menu.get('layout') == 'ask' and any(
                               option['number'] == number and option.get('extra') and option['label'] == ASK_CHAT
                               for option in menu['options']))
            reason = self._answer_refusal(menu, fingerprint, number, numbers, agent=source['agent'],
                                          text=text, chat_choice=chat_choice)
            if reason is None and numbers is not None and len(self._multi_keys(menu, numbers)) + 1 > PROMPT_KEY_LIMIT:
                reason = '메뉴에 없는 선택지입니다. 질문을 다시 확인해 주세요.'
            if reason:
                raise PromptRejected(reason)
            reservation = self._prompt_receipt_call('reserve', source, request_id, fingerprint, number, terminal, **signature)
            if not reservation['reserved']:
                return self._prompt_receipt_view(reservation)
            staged = text is not None or chat_choice
            codex_text = text is not None and menu.get('layout') == 'codexQuestion'
            if codex_text and not menu['options']:
                keys = []
            elif numbers is None:
                current = menu['current']
                target = number
                if chat_choice and menu['multi']:
                    target += 1  # the unnumbered Submit row sits just above Chat about this
                    current = number if menu['onSubmit'] else target if current == number else current
                keys = ['Down'] * (target - current) if target > current else ['Up'] * (current - target)
                if not staged:
                    keys.append('Enter')
            else:
                keys = self._multi_keys(menu, numbers)
            unmarked = False
            try:
                if keys:
                    self.workflow.terminals.send_keys(terminal['id'], keys)
                sent = True
            except InputNotSent as exc:
                self._prompt_receipt_call('cancel_not_sent', source, request_id, fingerprint, number, terminal, **signature)
                code = 'claude_pane_unavailable' if isinstance(exc, ClaudePaneUnavailable) else 'terminal_unavailable'
                raise PromptRejected(str(exc), code=code) from None
            except (RuntimeError, OSError, ValueError, KeyError):
                sent = False  # the keys may or may not have arrived; never press them again
            if sent and numbers is not None:
                # Submit only once the screen shows exactly these marks; otherwise leave it to the terminal.
                try:
                    if keys:
                        time.sleep(PROMPT_SETTLE)
                    marked = self._marked_as(parse_menu(self._capture_terminal(terminal)), fingerprint, numbers)
                    if marked:
                        self.workflow.terminals.send_keys(terminal['id'], ['Enter'])
                    sent = marked
                    unmarked = not marked
                except (RuntimeError, OSError, ValueError, KeyError):
                    sent = False
            if sent and staged:
                if codex_text:
                    sent = self._submit_codex_text(terminal, menu, number, text, bool(keys))
                else:
                    submission = self._submit_ask_row(terminal, fingerprint, number, text, bool(keys))
                    sent = submission is _AskRowSubmission.SUBMITTED
                    if text is not None and submission is _AskRowSubmission.NOT_SENT:
                        try:
                            cancelled = self.prompt_receipts.cancel_not_sent(
                                source, request_id, fingerprint, number, terminal, **signature)
                        except Exception:
                            # An unconfirmed cancellation must not make the request retryable.
                            cancelled = False
                        if cancelled:
                            raise PromptRejected('입력칸을 화면에서 확인하지 못해 답을 보내지 않았습니다. '
                                                 '다시 보내거나 터미널에서 답해 주세요.', code='prompt_changed')
            after = None
            if sent:
                time.sleep(PROMPT_SETTLE)
                try:
                    if text is not None:
                        screen = self._capture_terminal(terminal, styled=True)
                        after = parse_menu(screen, text=text)
                        if after:
                            after.pop('textMatches', None)
                            after.pop('textReady', None)
                    else:
                        after = parse_menu(self._capture_terminal(terminal))
                except (RuntimeError, ValueError, KeyError, OSError):
                    sent = False
            answered = sent and not _same_prompt_question(menu, after)
            result = {'requestId': request_id, 'number': number,
                      'status': 'answered' if answered else 'unconfirmed',
                      'reason': None if answered else PROMPT_UNMARKED if unmarked else
                      '직접 입력 제출을 화면에서 확인하지 못했습니다. 터미널을 확인해 주세요.' if text is not None else
                      '선택이 반영됐는지 화면에서 확인하지 못했습니다. 같은 선택을 다시 보내지 않으니 터미널을 확인해 주세요.',
                      'prompt': self._present(after, terminal, source) if after else None}
            from prompt_receipts import PromptReceiptError
            try:
                receipt = self.prompt_receipts.finish(source, request_id, fingerprint, number, terminal,
                    status=result['status'], reason_code='screen_changed' if answered else 'delivery_unconfirmed', **signature)
                result['reasonCode'] = receipt['reasonCode']
            except (PromptReceiptError, OSError):
                # The durable reservation still guards this request. Never call a post-send
                # storage failure "not sent" or encourage pressing the choice again.
                result.update(status='unconfirmed', reasonCode='receipt_write_failed',
                              reason='선택 전달 뒤 결과 저장을 확인하지 못했습니다. 전달 상태를 확인하거나 터미널을 확인해 주세요.')
            return result
        finally:
            turn.release()
            self._forget_state(source)

    def _submit_ask_row(self, terminal, fingerprint, number, text, moved):
        """Verify the cursor before pasting, and verify the field before Enter."""
        try:
            if moved:
                time.sleep(PROMPT_SETTLE)
            if text is None:
                focused = parse_menu(self._capture_terminal(terminal))
            else:
                focused = parse_menu(self._capture_terminal(terminal, styled=True), text=text)
            if not focused or focused['fingerprint'] != fingerprint or focused['current'] != number:
                return _AskRowSubmission.NOT_SENT
            if text is not None and not focused.get('textReady'):
                return _AskRowSubmission.NOT_SENT
        except (RuntimeError, OSError, ValueError, KeyError):
            return _AskRowSubmission.NOT_SENT

        if text is not None:
            try:
                self.workflow.terminals.paste(terminal['id'], text, submit=False)
            except InputNotSent:
                return _AskRowSubmission.NOT_SENT
            except Exception:
                return _AskRowSubmission.UNCONFIRMED
        try:
            if text is not None:
                time.sleep(PROMPT_SETTLE)
                filled = parse_menu(self._capture_terminal(terminal, styled=True), text=text)
                if (not filled or filled['fingerprint'] != fingerprint or filled['current'] != number
                        or not filled.get('textMatches')):
                    return _AskRowSubmission.UNCONFIRMED
            self.workflow.terminals.send_keys(terminal['id'], ['Enter'])
            return _AskRowSubmission.SUBMITTED
        except (RuntimeError, OSError, ValueError, KeyError):
            return _AskRowSubmission.UNCONFIRMED

    def _submit_codex_text(self, terminal, before, number, text, moved):
        """Open notes on the verified option, then paste and submit only into that editor."""
        has_options = bool(before['options'])

        def capture():
            menu = parse_menu(self._capture_terminal(terminal, styled=True), text=text)
            if (_same_prompt_question(before, menu, number)
                    and menu['current'] == (number if has_options else None)):
                return menu
            return {}

        try:
            if moved:
                time.sleep(PROMPT_SETTLE)
            focused = capture()
            if has_options:
                if not focused or focused.get('draft'):
                    return False
                self.workflow.terminals.send_keys(terminal['id'], ['Tab'])
                time.sleep(PROMPT_SETTLE)
                focused = capture()
            if not focused.get('textReady'):
                return False
            self.workflow.terminals.paste(terminal['id'], text, submit=False)
            time.sleep(PROMPT_SETTLE)
            if not capture().get('textMatches'):
                return False
            self.workflow.terminals.send_keys(terminal['id'], ['Enter'])
            return True
        except (RuntimeError, OSError, ValueError, KeyError):
            return False

    def _prompt_receipt_call(self, action, *args, **kwargs):
        from prompt_receipts import PromptReceiptError
        try:
            return getattr(self.prompt_receipts, action)(*args, **kwargs)
        except PromptReceiptError as exc:
            raise PromptRejected(str(exc), exc.status, exc.code) from None

    @staticmethod
    def _prompt_receipt_view(receipt):
        return {**{key: value for key, value in receipt.items() if key != 'reserved'},
                'reason': None if receipt['status'] == 'answered' else
                '선택이 반영됐는지 화면에서 확인하지 못했습니다. 같은 선택을 다시 보내지 않으니 터미널을 확인해 주세요.',
                'prompt': None}

    def _open_claude_terminal(self, ref, source, request_id):
        """Attach the exact background session in a board terminal, never a new session.
        Used by the question card's "질문 불러오기" and by sending to a session with no board terminal."""
        if source.get('sessionId'):
            ref = {**ref, 'sessionId': source['sessionId']}
        plan = self.workflow.plan({'source': ref, 'target': {
            'host': source['host'], 'agent': 'claude', 'account': 'claude:default'}})
        if not plan.get('allowed'):
            raise SendRejected(plan.get('reason') or CLAUDE_EXTERNAL, 409)
        launch_id = 'chat_' + hashlib.sha256(request_id.encode()).hexdigest()[:40]
        terminal = self.workflow.launch(plan['id'], launch_id)['terminal']
        info = {**(terminal.get('metadata') or {}), **terminal}
        if (info.get('linkConfidence') == 'estimated' or not self._same_native(info.get('nativeSource'), source)
                or launcher_claude(info) and not self.workflow.terminals.claude_pane_available(terminal['id'])):
            raise SendRejected('같은 Claude 대화의 터미널인지 확인하지 못했습니다.', 409)
        if not self._settled(terminal['id']):
            # A retry finds this terminal; it waits for the attach screen again before a paste.
            self.unsettled.add(terminal['id'])
            raise SendRejected(CLAUDE_NOT_READY, 409)
        return terminal

    def _settled(self, terminal_id):
        """The attach UI redraws while it loads; it is ready once output stops for a moment, or
        (a working session's spinner never stops) once its input line shows (input_ready) a
        moment after the first output. At the limit, what was seen is taken as before."""
        deadline, after, seen, quiet = time.monotonic() + CLAUDE_READY_SECONDS, 0, False, time.monotonic()
        first = looked = None
        shown = False  # The input line on the last look: two looks in a row are needed.
        while time.monotonic() < deadline:
            chunk = self.workflow.terminals.read(terminal_id, after, 0.25)
            now = time.monotonic()
            if chunk['after'] != after:
                after, seen, quiet = chunk['after'], True, now
                first = first or now
            elif seen and now - quiet >= 0.8:
                return True
            if seen and now - first >= SETTLE_PROMPT_SECONDS and (looked is None or now - looked >= 0.5):
                looked = now
                try:
                    ready = input_ready(self.workflow.terminals.capture(terminal_id))
                except (RuntimeError, ValueError, KeyError, OSError):
                    ready = False
                # Two looks half a second apart: a frame drawn halfway is not taken.
                if ready and shown:
                    return True
                shown = ready
            if not chunk.get('alive', True):
                break
        return seen

    def connect(self, data):
        """Prepare this conversation for a send; this endpoint never receives or types input."""
        if not isinstance(data, dict) or set(data) != {'source', 'requestId'}:
            raise ValueError('연결할 세션과 요청 식별자가 필요합니다.')
        request_id = data['requestId']
        if not isinstance(request_id, str) or not REQUEST.fullmatch(request_id):
            raise ValueError('연결 요청 식별자가 올바르지 않습니다.')
        source, host = self.source(data['source'])
        self._direct_session(source)
        # Share Claude's warm/send lock; Codex uses the same per-source serialization.
        turn = self._claude_lock_for(source)
        if not turn.acquire(timeout=30):
            raise ValueError('이 세션의 연결을 준비하고 있습니다. 잠시 뒤 다시 보내 주세요.')
        try:
            terminal = self._board_terminal(source)
            if source['agent'] == 'claude':
                if terminal is None:
                    windows = host.get('platform') == 'windows'
                    background = source.get('kind') == 'background'
                    resume = not windows and not background
                    if not windows and background:
                        # A successful probe still uses the background worker's attach path.
                        try:
                            self.rpc(host, 'capabilities', source)
                        except (RuntimeError, OSError, ValueError):
                            resume = self.rpc(host, 'read', source).get('sessionNotListed') is True
                    if resume:
                        terminal = self._resume_claude_terminal(data['source'], source, host, request_id)
                    else:
                        terminal = self._open_claude_terminal(data['source'], source, request_id)
                elif terminal['id'] in self.unsettled and not self._settled(terminal['id']):
                    raise ValueError(CLAUDE_NOT_READY)
                self.unsettled.discard(terminal['id'])
            else:
                try:
                    current = self.rpc(host, 'capabilities', source)
                except (RuntimeError, OSError, ValueError):
                    if source.get('phase') not in ('closed', 'notLoaded') and source.get('appServer') != 'off':
                        raise
                    current = {}
                if current.get('capabilities', {}).get('canSend'):
                    return {'connected': True, 'source': self.identity(source)}
                if current and current.get('phase') not in ('closed', 'notLoaded'):
                    raise ValueError(current.get('capabilities', {}).get('reason') or '현재 세션에서 입력을 받을 수 없습니다.')
                plan = self.workflow.plan({'source': data['source'], 'target': {
                    'host': source['host'], 'agent': source['agent'], 'account': 'codex:' + source['home']},
                    'resume': True})
                if not plan.get('allowed'):
                    raise ValueError(plan.get('reason') or '이 세션을 다시 연결할 수 없습니다.')
                launch_id = 'chat_connect_' + hashlib.sha256(request_id.encode()).hexdigest()[:40]
                terminal = self.workflow.launch(plan['id'], launch_id)['terminal']
                # A TUI can exist before its native server accepts input. Only read while waiting.
                deadline = time.monotonic() + CLAUDE_READY_SECONDS
                while True:
                    try:
                        ready = self.rpc(host, 'capabilities', source).get('capabilities', {}).get('canSend')
                    except (RuntimeError, OSError, ValueError):
                        ready = False
                    if ready:
                        break
                    if time.monotonic() >= deadline:
                        raise ValueError('연결은 열었지만 아직 입력할 수 없습니다. 잠시 뒤 다시 보내 주세요.')
                    time.sleep(0.25)
            if not self._same_native(terminal.get('nativeSource') or terminal.get('metadata', {}).get('nativeSource'), source):
                raise ValueError('같은 대화의 터미널인지 확인하지 못했습니다.')
            self._forget_state(source)
            return {'connected': True, 'source': self.watch_identity(source), 'terminalId': terminal['id']}
        finally:
            turn.release()

    def warm(self, data):
        """Its user began a message to a Claude background session with no board terminal: its
        attach opens now, as the send would, so the send then pastes at once. Nothing is typed;
        an unused connection closes like any idle one (terminal CLOSE_IDLE). Under the
        session's input lock, so a send pressed meanwhile waits for it and opens no second one."""
        if not isinstance(data, dict) or set(data) != {'source'}:
            raise ValueError('미리 연결할 세션을 확인해 주세요.')
        ref = data['source']
        source, host = self.source(ref)
        # A finished session is not woken by typing (its attach would start it again); its send
        # opens the attach as before.
        if (source.get('agent') != 'claude' or source.get('kind') != 'background' or host.get('platform') == 'windows'
                or source.get('phase') == 'done'):
            return {'warming': False}
        key = self._warm_key(source)
        with self.lock:
            if key in self.warming:
                return {'warming': True}
            self.warming.add(key)

        def run():
            turn = self._claude_lock_for(source)
            if not self.warm_gate.acquire(blocking=False):
                with self.lock:
                    self.warming.discard(key)
                return  # Another warm-up is opening one.
            if not turn.acquire(blocking=False):
                self.warm_gate.release()
                with self.lock:
                    self.warming.discard(key)
                return  # A send is under way: it opens what it needs.
            try:
                if self._board_terminal(source) is not None:
                    return
                terminals = self.workflow.terminals
                live = sum(1 for row in terminals.list() if row.get('alive') and not row.get('closed'))
                if live >= getattr(terminals, 'max_terminals', 16) - 1:
                    return  # Never release another connection for a warm-up; a send still can.
                # A saved background row can outlive its attachable process.
                self.rpc(host, 'capabilities', source)
                self._open_claude_terminal(ref, source, 'warm_' + secrets.token_hex(8))
                self._forget_state(source)
            except (SendRejected, ValueError, RuntimeError, OSError, KeyError):
                pass  # The send opens it then, as before.
            finally:
                turn.release()
                self.warm_gate.release()
                with self.lock:
                    self.warming.discard(key)

        threading.Thread(target=run, name='claude-warm', daemon=True).start()
        return {'warming': True}

    @staticmethod
    def _warm_key(source):
        return json.dumps([source.get('host'), source.get('sessionId') or source.get('id')])

    def _claude_record_path(self, source, request_id, windows=False):
        folder = self.root / 'claude-sends'
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = folder.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError('메시지 전송 기록 경로가 안전하지 않습니다.')
        identity = self.identity(source)
        if windows:
            identity.update(id=source.get('sessionId') or source['id'], home=source.get('home') or '.claude')
        key = hashlib.sha256(json.dumps([identity, request_id], sort_keys=True).encode()).hexdigest()
        return folder / (key + '.json')

    @staticmethod
    def _probe(text):
        # A hash of the collapsed opening text; the message body itself is never stored.
        collapsed = ' '.join(str(text or '').split())[:CLAUDE_PROBE]
        return collapsed, hashlib.sha256(collapsed.encode()).hexdigest()

    def _claude_read_record(self, source, request_id, windows=False):
        try:
            path = self._claude_record_path(source, request_id, windows)
            fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            legacy = self._claude_read_record(source, request_id) if windows else None
            if legacy and self._claude_record_path(source, request_id) != path:
                # A legacy worker-id key cannot prove which Claude conversation it addressed.
                if (source.get('sessionId') or source['id']) != source['id']:
                    return {'receipt': {'delivery': 'unknown'}}
                return legacy
            return None
        except (OSError, ValueError):
            return None
        with os.fdopen(fd, 'rb') as file:
            try:
                record = json.loads(file.read(16384))
            except ValueError:
                return None
        return record if isinstance(record, dict) else None

    @staticmethod
    def _recorded(record, message):
        """Whether a transcript user message (recorded after the send) is the one this
        record sent: its whole opening text as pasted, or its words as Claude Code recorded
        them (an image path becomes "[Image #1]" and its "첨부 파일:" line goes)."""
        text = message.get('text')
        probe, length = record.get('probe'), record.get('probeLength')
        if isinstance(probe, str) and isinstance(length, int):
            # Whole for a short message ("확인" is not "확인해 주세요"); the opening for a long one.
            collapsed = ' '.join(PASTED_CONTENT_TAG.sub('', str(text or '')).split())
            collapsed = collapsed if length < CLAUDE_PROBE else collapsed[:length]
            if hashlib.sha256(collapsed.encode()).hexdigest() == probe:
                return True
        probe, length = record.get('wordsProbe'), record.get('wordsLength')
        if not isinstance(probe, str) or not isinstance(length, int):
            return False
        words = claude_words(text)
        # A short message is compared whole; a long one by its opening, as the transcript
        # may cut it. An attachment-only message has no words but does have its files.
        words = words if length < CLAUDE_PROBE else words[:length]
        if not words and not (message.get('attachments') or ATTACHMENT_LINE in str(text or '')):
            return False
        return hashlib.sha256(words.encode()).hexdigest() == probe

    @classmethod
    def _claude_evidence(cls, record, messages, queued):
        """Find the user message or its enqueue. On PC, report a following reply separately."""
        since = record.get('sentAt', 0) - 5
        prior = record.get('priorMessages')

        def matches(item):
            return (isinstance(item, dict) and isinstance(item.get('ts'), (int, float)) and item['ts'] >= since
                    and cls._recorded(record, item)
                    and (prior is None or cls._claude_message_stamp(item) not in prior))

        if prior is not None:
            matched = observed = False
            for message in messages:
                if not isinstance(message, dict):
                    continue
                if message.get('role') == 'user':
                    matched = matches(message)
                    observed = observed or matched
                elif matched and message.get('role') == 'assistant':
                    return 'reply'
            if observed:
                return 'message'
        elif any(matches(message) for message in messages
                 if isinstance(message, dict) and message.get('role') == 'user'):
            return 'message'
        if isinstance(queued, list) and any(matches(item) for item in queued):
            return 'queue'
        return None

    @staticmethod
    def _claude_message_stamp(message):
        return hashlib.sha256(json.dumps([message.get('messageId'), message.get('ts')]).encode()).hexdigest()

    @staticmethod
    def _conversation_uuid(source):
        value = source.get('sessionId') or source.get('id')
        try:
            return value if isinstance(value, str) and str(uuid.UUID(value)) == value else None
        except ValueError:
            return None

    def _restart_origin(self, source, messages, body):
        if not self.boot or not (conversation := self._conversation_uuid(source)):
            return None
        boot_id, started = self.boot
        previous = [row['transcriptAt'] for row in messages if isinstance(row, dict)
                    and not row.get('queuedPrompt') and row.get('role') in ('user', 'assistant') and row.get('messageId')
                    and type(row.get('transcriptAt')) in (int, float) and 0 < row['transcriptAt'] < started]
        if previous:
            return {'bootId': boot_id, 'platform': 'windows', 'conversationId': conversation,
                    'previousAt': max(previous),
                    'inputHash': hashlib.sha256(body.encode()).hexdigest()}
        return None

    def _record_restart_reply(self, record, source, messages):
        proof = record.get('boardRestart')
        if (not self.boot or not isinstance(proof, dict) or proof.get('bootId') != self.boot[0]
                or proof.get('conversationId') != self._conversation_uuid(source)
                or 'observedAt' in proof or not isinstance(record.get('priorMessages'), list)):
            return False
        observed = time.time()
        now_input = None
        pairs = []
        matching_users = 0
        for message in messages:
            if not isinstance(message, dict):
                continue
            at, role = message.get('transcriptAt'), message.get('role')
            stamped = bool(message.get('messageId')) and type(at) in (float, int) and at <= observed
            if role == 'user':
                now_input = None
                if not message.get('queuedPrompt') and stamped and record['sentAt'] <= at:
                    # The collector hashes the full transcript body before clipping the display text.
                    text = message.get('text')
                    digest = message.get('bodyHash') if message.get('truncated') else (
                        hashlib.sha256(text.encode()).hexdigest() if isinstance(text, str) else None)
                    stamp = self._claude_message_stamp(message)
                    if digest and digest == proof.get('inputHash') and stamp not in record['priorMessages']:
                        now_input = at, stamp
                        matching_users += 1
            elif role == 'assistant' and now_input:
                if stamped and now_input[0] < at:
                    stamp = self._claude_message_stamp(message)
                    if stamp != now_input[1]:
                        pairs.append((*now_input, at, stamp))
                now_input = None
        if matching_users != 1 or len(pairs) != 1:
            return False
        user_at, user_stamp, reply_at, reply_stamp = pairs[0]
        record['boardRestart'] = {**proof, 'userAt': user_at, 'userStamp': user_stamp,
                                  'replyAt': reply_at, 'replyStamp': reply_stamp, 'observedAt': observed}
        return True

    @staticmethod
    def _pc_claude_receipt(receipt):
        receipt.setdefault('responseObserved', False)
        if not receipt.get('readbackConfirmed') and receipt.get('deliveryVerified') is not True:
            receipt.update(delivery='unknown', confirmed=False, deliveryVerified=None)
        return receipt

    def _claude_receipt(self, source, request_id, messages, queued=None, windows=False):
        record = self._claude_read_record(source, request_id, windows)
        if not record:
            receipt = {'delivery': 'unknown', 'reason': '전송 결과를 확인하지 못했습니다. 상태를 다시 확인해 주세요.'}
            return self._pc_claude_receipt(receipt) if windows else receipt
        receipt = dict(record.get('receipt') or {})
        if windows:
            self._pc_claude_receipt(receipt)
            receipt['currentSnapshotConfirmed'] = False
        evidence = self._claude_evidence(record, messages, queued) if record.get('probe') else None
        if evidence:
            receipt.pop('submitBlocked', None)
            self._apply_claude_evidence(receipt, evidence)
        proof = record.get('boardRestart')
        if (windows and evidence == 'reply' and self.boot and isinstance(proof, dict)
                and proof.get('bootId') == self.boot[0] and 'observedAt' not in proof):
            # Re-read under the send lock. A late read must never overwrite a concurrent send.
            lock = self._claude_lock_for(source)
            if lock.acquire(blocking=False):
                try:
                    latest = self._claude_read_record(source, request_id, windows)
                    if latest and self._record_restart_reply(latest, source, messages):
                        from server import private_json
                        proof_receipt = dict(latest['receipt'])
                        proof_receipt.pop('submitBlocked', None)
                        self._apply_claude_evidence(proof_receipt, 'reply')
                        private_json(self._claude_record_path(source, request_id, windows),
                                     {**latest, 'receipt': proof_receipt})
                except (OSError, ValueError):
                    pass  # Runtime response is still useful. A later read can save the proof.
                finally:
                    lock.release()
        return receipt

    @staticmethod
    def _apply_claude_evidence(receipt, evidence):
        if evidence in ('message', 'reply'):
            receipt.update(delivery='accepted', confirmed=True, readbackConfirmed=True,
                           currentSnapshotConfirmed=True, deliveryVerified=True, reason=None)
            if evidence == 'reply':
                receipt['responseObserved'] = True
        elif evidence == 'queue':
            # Delivered, but the conversation does not show it yet: the page keeps its bubble
            # ("대기 중") until the message itself shows (readbackConfirmed only for that).
            if not receipt.get('readbackConfirmed'):
                receipt.update(delivery='queued', confirmed=True, readbackConfirmed=False,
                               deliveryVerified=True, reason=None)

    def _claude_readback(self, host, source, record, seconds):
        deadline = self.verify_clock() + seconds
        while True:
            remaining = deadline - self.verify_clock()
            if remaining <= 0:
                return False
            try:
                result = self.rpc(host, 'read', source, _timeout=remaining)
                if (not isinstance(result, dict) or result.get('error') or result.get('conversationUnavailable')
                        or not isinstance(result.get('messages'), list)):
                    return None
                evidence = self._claude_evidence(record, result['messages'], result.get('queuedPrompts'))
                if evidence:
                    if evidence == 'reply':
                        self._record_restart_reply(record, source, result['messages'])
                    return evidence
                if not isinstance(result.get('queuedPrompts'), list):
                    return None
            except (RuntimeError, OSError, ValueError, TimeoutError, KeyError):
                return None
            remaining = deadline - self.verify_clock()
            if remaining <= 0:
                return False
            self.sleep(min(CLAUDE_READ_INTERVAL, remaining))

    def _verify_claude_delivery(self, host, source, terminal, body, record, receipt):
        started = self.verify_clock()
        outcome = 'unknown'
        repasted = False
        resubmitted = bool(receipt.get('resubmitted'))
        try:
            found = self._claude_readback(host, source, record, CLAUDE_READ_SECONDS)
            if found is False and 'priorMessages' not in record:
                outcome = 'missing'
                screen = self._capture_terminal(terminal)
                if parse_menu(screen):
                    outcome += '→menu'
                elif still_typed(screen, body):
                    self.workflow.terminals.send_keys(terminal['id'], ['Enter'])
                    resubmitted = True
                    found = self._claude_readback(host, source, record, CLAUDE_RESUBMIT_READ_SECONDS)
                    outcome += '→resubmit'
                elif input_text(screen) == '':
                    hold = terminal.get('holdName')
                    if hold and (Path(self.workflow.transfers.hold_waiting) / hold).exists():
                        found = None
                    else:
                        self.workflow.terminals.paste(terminal['id'], body, submit=True)
                        repasted = True
                        if self._confirm_submit(terminal, body):
                            resubmitted = True
                        found = self._claude_readback(host, source, record, CLAUDE_READ_SECONDS)
                        outcome += '→repaste'
                else:
                    found = None
            if found in ('message', 'reply', 'queue'):
                self._apply_claude_evidence(receipt, found)
                outcome = ('ok' if outcome == 'unknown' else outcome + '→ok') + ('(대기열)' if found == 'queue' else '')
            elif found is False and 'priorMessages' not in record:
                receipt.update(delivery='not_delivered', confirmed=False, deliveryVerified=False, reason=CLAUDE_NOT_DELIVERED)
                outcome += '→missing'
        except (RuntimeError, ValueError, KeyError, OSError):
            outcome += '→unknown'
        elapsed = max(0, self.verify_clock() - started)
        receipt.update(repasted=repasted)
        receipt.update(resubmitted=resubmitted, verificationSeconds=round(elapsed, 2))
        sys.stderr.write('%s: Claude 전달 확인 %s %.1f초\n' % (instance.current()['brand']['logPrefix'], outcome, elapsed))

    def _confirm_submit(self, terminal, body):
        """The message still in Claude Code's input box a moment after its Enter (taken as a
        newline): Enter once more. An empty input ignores Enter, so a message the first Enter
        sent is not sent twice. Returns whether it pressed again."""
        self.sleep(SUBMIT_CHECK_SECONDS)
        try:
            screen = self._capture_terminal(terminal)
            if parse_menu(screen) or not still_typed(screen, body):
                return False
            self.workflow.terminals.send_keys(terminal['id'], ['Enter'])
        except (RuntimeError, ValueError, KeyError, OSError):
            return False
        return True

    def _send_claude(self, ref, source, host, request_id, text, ids, manifest, timing=None, require_idle=False):
        windows = host.get('platform') == 'windows'
        timing = timing or SendTiming('claude', self.clock)
        text = text.strip()
        digest = hashlib.sha256(json.dumps([text, ids]).encode()).hexdigest()

        def replay(saved):
            receipt = saved.get('receipt') if saved else None
            # The old transcript probes can match only an opening or normalized words.
            if not isinstance(receipt, dict) or not receipt or not saved.get('digest'):
                raise SendRejected('기존 요청의 메시지와 첨부가 일치하는지 확인할 수 없습니다.', 409)
            if saved['digest'] != digest:
                raise SendRejected('이미 사용한 요청 ID에 다른 메시지나 첨부를 보낼 수 없습니다.', 409)
            if receipt.get('submitBlocked') is True:
                raise ClaudeSubmitNotStarted()
            receipt = {**receipt, 'attachments': manifest}
            return self._pc_claude_receipt(receipt) if windows else receipt

        turn = self._claude_lock_for(source)
        acquired = turn.acquire(timeout=30)
        timing.mark('lock')
        if not acquired:
            with self.lock:
                warming = self._warm_key(source) in self.warming
            raise SendRejected('이 세션의 연결을 여는 중입니다. 잠시 뒤 다시 보내 주세요.' if warming else
                               '다른 메시지를 전달하고 있습니다. 잠시 뒤 다시 보내 주세요.', 409)
        try:
            previous = self._claude_read_record(source, request_id, windows)
            if previous is not None:
                return replay(previous)
            terminal, runtime_source = None, source
            try:
                try:
                    current = self.rpc(host, 'capabilities', source)
                except (RuntimeError, OSError):
                    if windows or source.get('kind') != 'background':
                        raise
                    terminal = self._board_terminal(source)
                    runtime_source = self._resumed_claude_source(source, terminal, windows)
                    if runtime_source is source:
                        raise
                    current = self.rpc(host, 'capabilities', runtime_source)
            except (RuntimeError, OSError):
                raise SendRejected('Claude 세션 상태를 확인하지 못해 보내지 않았습니다. 다시 시도해 주세요.', 409) from None
            timing.mark('capabilities')
            if require_idle and current.get('phase') != 'idle':
                raise SendRejected('해당 대화가 작업 중이거나 상태를 확인하지 못해 보내지 않았습니다.', 409)
            if current.get('phase') == 'done' and source.get('kind') != 'background' and not windows:
                raise SendRejected(CLAUDE_EXTERNAL, 409)
            if terminal is None:
                try:
                    terminal = self._board_terminal(source)
                except (RuntimeError, OSError):
                    raise SendRejected('보드 터미널 상태를 확인하지 못해 보내지 않았습니다. 잠시 뒤 다시 시도해 주세요.', 409) from None
            timing.mark('terminal')
            if terminal is None:
                if source.get('kind') != 'background' and not windows:
                    raise SendRejected(CLAUDE_EXTERNAL, 409)
                # The user pressed 보내기: connect this exact conversation first. A failure
                # here is before any reservation or paste, so the draft stays for a later send.
                try:
                    terminal = self._open_claude_terminal(ref, source, request_id)
                except SendRejected as exc:
                    raise SendRejected(str(exc), exc.status, code='terminal_unavailable') from None
                except (ValueError, RuntimeError, OSError) as exc:
                    raise SendRejected(str(exc) if isinstance(exc, (ValueError, RuntimeError)) else
                                       'Claude 터미널을 열지 못했습니다.', 409, code='terminal_unavailable') from None
                timing.mark('open')
                self._forget_state(source)
            elif terminal['id'] in self.unsettled:
                # Opened by an earlier send that timed out waiting: never paste into a loading screen.
                if not self._settled(terminal['id']):
                    raise SendRejected(CLAUDE_NOT_READY, 409, code='terminal_unavailable')
                timing.mark('settle')
            self.unsettled.discard(terminal['id'])
            try:
                screen = self._capture_terminal(terminal, **({'styled': True} if windows else {}))
            except ClaudePaneUnavailable:
                raise SendRejected(CLAUDE_EXTERNAL, 409) from None
            except (RuntimeError, ValueError, KeyError, OSError):
                raise SendRejected('Claude 터미널 화면을 확인하지 못해 보내지 않았습니다. 다시 시도해 주세요.', 409) from None
            # Enter would confirm the highlighted choice of an open menu.
            plain = SGR.sub('', screen) if windows else screen
            if parse_menu(plain):
                raise SendRejected(CLAUDE_BLOCKED, 409)
            if windows and input_text(plain) and not empty_claude_input(screen):
                raise SendRejected('원래 터미널 입력칸에 입력이 남아 있습니다. 터미널에서 먼저 확인해 주세요.', 409)
            if require_idle:
                try:
                    if self.rpc(host, 'capabilities', runtime_source).get('phase') != 'idle':
                        raise SendRejected('해당 대화의 상태가 바뀌어 보내지 않았습니다.', 409)
                except (RuntimeError, OSError):
                    raise SendRejected('해당 대화의 상태를 확인하지 못해 보내지 않았습니다.', 409) from None
            # A run its host keeps, while this terminal attaches again: keys typed now are dropped.
            hold = terminal.get('holdName')
            if hold and (Path(self.workflow.transfers.hold_waiting) / hold).exists():
                raise SendRejected('실행 기기에 다시 연결하는 중이라 보내지 않았습니다. 연결된 뒤 다시 보내 주세요.', 409)
            lines = [text] if text else []
            for aid in ids:
                record = json.loads((self.root / 'attachments' / (aid + '.json')).read_text())
                lines.append('첨부 파일: ' + record['attachment']['path'])
            body = '\n'.join(lines)
            # ESC and other controls would end the bracketed paste and act as keys.
            if CONTROL.search(body):
                raise SendRejected('메시지에 터미널 제어 문자가 있어 보내지 않았습니다. 일반 텍스트만 보낼 수 있습니다.', 400)
            probe, probe_digest = self._probe(body)
            path = self._claude_record_path(source, request_id, windows)
            base = {'source': self.identity(source), 'requestId': request_id, 'turnId': None,
                    'canRetry': False, 'terminalId': terminal['id']}
            unknown = {**base, 'delivery': 'unknown', 'confirmed': False, 'readbackConfirmed': False,
                       'acknowledged': False,
                       'reason': '전달 결과를 확인하지 못했습니다. 같은 입력을 자동으로 다시 보내지 않습니다.'}
            if windows:
                self._pc_claude_receipt(unknown)
            words = claude_words(body)[:CLAUDE_PROBE]
            record = {'requestId': request_id, 'sentAt': time.time(), 'digest': digest, 'probe': probe_digest,
                      'probeLength': len(probe), 'wordsProbe': hashlib.sha256(words.encode()).hexdigest(),
                      'wordsLength': len(words), 'receipt': unknown}
            if windows:
                if origin := self._restart_origin(source, current.get('messages') or [], body):
                    base['source']['sessionId'] = origin['conversationId']
                    record['boardRestart'] = origin
                # Keep the stamps of matching entries already visible before this send.
                record['priorMessages'] = [
                    self._claude_message_stamp(message)
                    for field in ('messages', 'queuedPrompts')
                    for message in (current.get(field) or [])
                    if isinstance(message, dict) and (field != 'messages' or message.get('role') == 'user')
                    and self._recorded(record, message)]
            # Reserve the request before any byte reaches the CLI (at-most-once).
            try:
                fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            except FileExistsError:
                return replay(self._claude_read_record(source, request_id, windows))
            with os.fdopen(fd, 'w', encoding='utf-8') as file:
                json.dump(record, file)
            # The screen check, the message and its reservation.
            timing.mark('screen')
            from terminal import InputNotSent
            try:
                self.workflow.terminals.paste(terminal['id'], body, submit=True)
                timing.mark('paste')
                receipt = {**base, 'delivery': 'accepted', 'confirmed': True, 'acknowledged': True,
                           'readbackConfirmed': False, 'deliveryVerified': None,
                           'reason': 'Claude 터미널에 입력했습니다. 대화 기록 반영은 아직 확인되지 않았습니다.'}
                if windows:
                    self._pc_claude_receipt(receipt)
                elif self._confirm_submit(terminal, body):
                    receipt['resubmitted'] = True
                timing.mark('submit')
                self._verify_claude_delivery(host, runtime_source, terminal, body, record, receipt)
                timing.mark('verify')
            except InputNotSent as exc:
                path.unlink(missing_ok=True)
                raise SendRejected(str(exc), 409) from None
            except ClaudeSubmitNotStarted as exc:
                receipt = {**unknown, 'submitBlocked': True, 'reason': str(exc)}
            except (RuntimeError, ValueError, OSError):
                receipt = unknown
            from server import private_json
            try:
                private_json(path, {**record, 'receipt': receipt})
            except (OSError, ValueError):
                receipt = {**receipt, 'ledgerPending': True}
            timing.mark('save')
            if receipt.get('submitBlocked'):
                self._forget_state(source)
                raise ClaudeSubmitNotStarted()
            return {**receipt, 'attachments': manifest}
        finally:
            turn.release()

    def upload(self, ref, name, content):
        source, host = self.source(ref)
        self._direct_session(source)
        if not isinstance(name, str) or len(name.encode()) > 512:
            raise ValueError('파일 이름이 너무 깁니다.')
        if not content or len(content) > MAX_FILE:
            raise ValueError('첨부 파일은 1바이트부터 20MiB까지 보낼 수 있습니다.')
        if not self.upload_gate.acquire(blocking=False):
            raise RuntimeError('다른 파일을 전송 중입니다. 완료 뒤 다시 선택해 주세요.')
        try:
            # Fresh native read supplies actual cwd; snapshot cwd cannot drift unnoticed.
            read_source = source
            claude = source.get('agent') == 'claude'
            windows = host.get('platform') == 'windows'
            if claude and not windows and source.get('kind') == 'background' and source.get('sessionId'):
                # Use the resumed process for this read only. The attachment belongs to the original card.
                try:
                    read_source = self._resumed_claude_source(source, self._board_terminal(source), windows)
                except (RuntimeError, OSError, ValueError):
                    pass
            kwargs = {'allowMissingTranscript': True} if claude and read_source.get('kind') == 'interactive' else {}
            current = self.rpc(host, 'read', read_source, **kwargs)
            cwd = current.get('cwd')
            if not cwd or cwd != source.get('cwd') and not claude:
                raise ValueError('실제 세션의 작업 폴더를 확인하지 못했습니다. 목록을 새로 읽어 주세요.')
            args = {'cwd': cwd, 'name': name, 'data': base64.b64encode(content).decode('ascii'),
                    'sha256': hashlib.sha256(content).hexdigest()}
            if windows:
                # A PC stores it only in the work folder it records for this exact session.
                args['source'] = self.watch_identity(source)
            attachment = self.workflow.transfers.rpc(host, 'attachment', args, timeout=60)
            from server import private_json
            attachment_source = self.watch_identity(source)
            attachment_source.pop('kind', None)
            attachment_source.pop('cwd', None)
            record = {'source': attachment_source, 'cwd': cwd, 'attachment': attachment}
            private_json(self.root / 'attachments' / (attachment['id'] + '.json'), record)
            return {'attachment': {**attachment, 'type': attachment.get('mime', 'application/octet-stream')}}
        finally:
            self.upload_gate.release()

    def _prepare_send(self, data):
        source, host = self.source(data.get('source'))
        if type(data.get('recoverReceipt', False)) is not bool or (
                data.get('recoverReceipt') and source.get('agent') != 'codex'):
            raise ValueError('이 세션에서는 같은 요청으로 전송을 복구할 수 없습니다.')
        if type(data.get('requireIdle', False)) is not bool:
            raise ValueError('작업 상태 조건을 확인해 주세요.')
        expected_cwd = (data.get('source') or {}).get('cwd')
        if expected_cwd is not None and (not isinstance(expected_cwd, str) or expected_cwd != source.get('cwd')):
            raise ValueError('선택한 세션의 작업 폴더가 바뀌었습니다. 다시 확인해 주세요.')
        request_id, text = data.get('requestId'), data.get('text', '')
        if not isinstance(request_id, str) or not REQUEST.fullmatch(request_id):
            raise ValueError('메시지 요청 식별자가 필요합니다.')
        if not isinstance(text, str) or len(text.encode()) > 32768:
            raise ValueError('메시지는 32KiB까지 보낼 수 있습니다.')
        ids = data.get('attachments', [])
        if not isinstance(ids, list) or len(ids) > MAX_ATTACHMENTS or len(set(str(i) for i in ids)) != len(ids):
            raise ValueError(f'한 메시지에는 첨부 파일을 {MAX_ATTACHMENTS}개까지 보낼 수 있습니다.')
        if not text.strip() and not ids:
            raise ValueError('메시지나 첨부 파일을 추가해 주세요.')
        manifest = []
        for aid in ids:
            if not isinstance(aid, str) or not re.fullmatch('[a-f0-9]{32}', aid):
                raise ValueError('첨부 식별자가 올바르지 않습니다.')
            path = self.root / 'attachments' / (aid + '.json')
            if path.is_symlink() or not path.is_file():
                raise ValueError('첨부 기록을 확인하지 못했습니다. 다시 선택해 주세요.')
            record = json.loads(path.read_text())
            same = record.get('source') == self.identity(source) and record.get('cwd') == source.get('cwd')
            if source.get('agent') == 'claude':
                from session_recovery import same_claude_conversation
                # Older attachment records lack a transcript id: keep their original
                # exact source+folder rule, but never extend them to a different folder.
                same = same_claude_conversation({**(record.get('source') or {}), 'cwd': record.get('cwd')}, source) or same
            if not same:
                raise ValueError('다른 세션에 올린 파일은 이 메시지에 첨부할 수 없습니다.')
            item = record['attachment']
            manifest.append({'id': item['id'], 'name': item['name'], 'type': item['mime'],
                             'size': item['size'], 'kind': 'image' if item['mime'].startswith('image/') else 'file', 'source': 'sessionholic'})
        return source, host, request_id, text, ids, self.attachment_history(manifest)

    def send(self, data):
        ref = data.get('source') if isinstance(data, dict) else None
        timing = SendTiming(ref.get('agent') if isinstance(ref, dict) else None, self.clock)
        try:
            return self._send(data, timing)
        finally:
            timing.report()

    def _send(self, data, timing):
        try:
            source, host, request_id, text, ids, manifest = self._prepare_send(data)
            self._direct_session(source)
        except (ValueError, RuntimeError, OSError, KeyError) as exc:
            reason = str(exc) if isinstance(exc, (ValueError, RuntimeError)) else '메시지와 첨부 정보를 다시 확인해 주세요.'
            raise SendRejected(reason, 409 if isinstance(exc, RuntimeError) else 400) from None
        timing.mark('prepare')
        require_idle = data.get('requireIdle', False)
        if source.get('agent') == 'claude':
            result = self._send_claude(data.get('source'), source, host, request_id, text, ids, manifest, timing, require_idle)
        else:
            from transfer import WorkerError
            try:
                result = self.rpc(host, 'send', source, requestId=request_id,
                                  input=[{'type': 'text', 'text': text}] if text.strip() else [], attachmentIds=ids,
                                  **({'requireIdle': True} if require_idle else {}))
            except WorkerError as exc:
                # The helper finished and reported a refusal; native_chat keeps every
                # failure after turn/start inside its receipt, so nothing was sent.
                raise SendRejected(str(exc) or '메시지를 보내지 못했습니다. 초안은 유지됩니다.', 409) from None
            except (RuntimeError, OSError):
                # A broken SSH/HTTP response is not evidence that submission failed.
                result = {'delivery': 'unknown', 'reason': '전송 결과를 확인하지 못했습니다. 상태를 다시 확인해 주세요.'}
            timing.mark('send')
        if manifest and not result.get('attachments'):
            result = {**result, 'attachments': manifest}
        receipt = self.receipt(result, request_id)
        if STATE_REQUEST.fullmatch(request_id):
            # The client asks for this receipt next; the watcher's read right after the
            # send carries it, so that question is answered from the cache.
            with self.lock:
                self._remember(self.state_key(source), [request_id], time.monotonic())
        self._forget_state(source)
        return {'status': receipt['status'], 'receipt': receipt}

    def command(self, data):
        """Finite, authenticated controls; slash text never becomes an agent prompt."""
        if (not isinstance(data, dict) or set(data) - {'source', 'command', 'value', 'requestId'}
                or data.get('command') not in ('models', 'model', 'effort', 'compact', 'fork')):
            raise ValueError('지원하는 채팅 명령을 선택해 주세요.')
        source, host = self.source(data.get('source'))
        self._direct_session(source)
        command, value = data['command'], data.get('value')
        if command == 'models':
            if value is not None: raise ValueError('모델 조회에는 인자를 넣지 않습니다.')
            if source['agent'] == 'codex': return self.rpc(host, 'command', source, command=command)
            current = self.state({'source': data['source']}).get('modelSettings') or {}
            return {'current': current, 'models': [
                {'model': 'opus', 'label': 'Opus', 'efforts': ['low', 'medium', 'high', 'xhigh', 'max']},
                {'model': 'sonnet', 'label': 'Sonnet', 'efforts': ['low', 'medium', 'high', 'xhigh', 'max']},
                {'model': 'haiku', 'label': 'Haiku', 'efforts': []}], 'next': {}}
        request_id = data.get('requestId')
        if not isinstance(request_id, str) or not REQUEST.fullmatch(request_id):
            raise ValueError('명령 요청 식별자가 올바르지 않습니다.')
        if source['agent'] == 'codex':
            result = self.rpc(host, 'command', source, command=command, value=value, requestId=request_id)
        elif command == 'fork':
            result = self._claude_fork(source, host, value, request_id)
        else:
            result = self._claude_command(source, host, command, value, request_id, data['source'])
        self._forget_state(source)
        self.board.request_refresh(source['host'], force=True)
        return result

    def new_profile_session(self, data):
        """Open a new session after the user supplies its first task explicitly."""
        if not isinstance(data, dict) or set(data) != {'source', 'model', 'effort', 'prompt', 'requestId'}:
            raise ValueError('새 세션 실행 정보를 확인해 주세요.')
        source, host = self.source(data['source'])
        self._direct_session(source)
        rid, model, effort, prompt = (data[key] for key in ('requestId', 'model', 'effort', 'prompt'))
        if not isinstance(rid, str) or not REQUEST.fullmatch(rid):
            raise ValueError('실행 요청 식별자가 올바르지 않습니다.')
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt.encode()) > 8000:
            raise ValueError('첫 작업을 8KiB 이하로 입력해 주세요.')
        if host.get('platform') == 'windows' and source.get('agent') == 'claude':
            from transfer import windows_literal_argument
            if len(prompt) > 4096 or any(ord(c) < 32 for c in prompt) or not windows_literal_argument(prompt):
                raise ValueError('PC Claude 첫 작업은 한 줄로 입력하고 큰따옴표를 제외해 주세요.')
        lock = self._claude_lock_for(source)
        if not lock.acquire(timeout=1): raise ValueError(PROMPT_BUSY)
        try:
            record_id = 'profile-' + rid
            digest = hashlib.sha256(json.dumps([model, effort, prompt, source.get('cwd')], ensure_ascii=False).encode()).hexdigest()
            prior = self._claude_read_record(source, record_id)
            if prior:
                if prior.get('digest') != digest: raise ValueError('같은 실행 ID에 다른 내용을 사용할 수 없습니다.')
                active = self._claude_read_record(source, 'profile-active')
                if prior['result'].get('status') == 'opened' and active and active.get('requestId') == rid and active.get('status') == 'unknown':
                    from server import private_json
                    private_json(self._claude_record_path(source, 'profile-active'), {'status': 'opened', 'requestId': rid})
                return {**prior['result'], 'requestId': rid}
            active = self._claude_read_record(source, 'profile-active')
            if active and active.get('status') == 'unknown':
                return {'status': 'unknown', 'requestId': active['requestId'],
                        'reason': '이전 실행의 결과가 확인되지 않았습니다. 터미널과 작업 목록을 확인해 주세요.'}
            catalog = self.command({'source': data['source'], 'command': 'models'})
            selected = next((row for row in catalog.get('models', []) if row.get('model') == model), None)
            if not selected or effort not in selected.get('efforts', []):
                raise ValueError('이 계정에서 지원하는 모델과 에포트를 선택해 주세요.')
            identity = {key: source[key] for key in ('host', 'agent', 'id', 'sessionId', 'home', 'cwd', 'kind') if source.get(key) is not None}
            terminals, transfers = self.workflow.terminals, self.workflow.transfers
            key_hash = hashlib.sha256((json.dumps(self.identity(source), sort_keys=True) + rid).encode()).hexdigest()
            key = 'profile:' + key_hash
            unknown = {'status': 'unknown', 'reason': '새 세션의 시작 여부를 확인하지 못했습니다. 작업과 터미널 목록을 확인해 주세요.'}
            from server import private_json
            path = self._claude_record_path(source, record_id)
            active_path = self._claude_record_path(source, 'profile-active')
            with terminals.reserve(key):
                private_json(path, {'digest': digest, 'result': unknown})
                private_json(active_path, {'status': 'unknown', 'requestId': rid})
                try:
                    if host.get('local'):
                        from launch import build_profile_launch
                        from managed_launch import bind, mark_attached
                        spec, profile = build_profile_launch(identity, model, effort, prompt)
                        spec = bind(spec, profile, source['host'], receipt_path=self.root / 'profile-launches' / (key_hash + '.json'))
                    elif host.get('platform') == 'windows':
                        import collector
                        prepared = transfers.rpc(host, 'stage_profile', {'source': identity, 'model': model,
                            'effort': effort, 'prompt': prompt, 'requestId': 'profile-' + key_hash[:32]}, timeout=90)
                        if prepared.get('status') != 'prepared': return {**unknown, 'requestId': rid}
                        native = prepared.get('nativeSource')
                        if (not isinstance(native, dict) or native.get('host') != source['host']
                                or native.get('agent') != source['agent'] or native.get('cwd') != source['cwd']):
                            return {**unknown, 'requestId': rid}
                        spec = {'argv': transfers.windows_terminal(host, prepared), 'cwd': str(Path.home()),
                                'env': collector.tool_env(), 'nativeSource': native, 'connectionMode': 'attach',
                                'initialDelivery': 'accepted' if source['agent'] == 'codex' else None}
                    else:
                        import collector
                        remote_id = 'profile-' + key_hash[:32]
                        prepared = transfers.rpc(host, 'stage_profile', {'source': identity, 'model': model,
                            'effort': effort, 'prompt': prompt, 'requestId': remote_id}, timeout=120)
                        from transfer_worker import handoff_token
                        if prepared.get('token') != handoff_token(remote_id): return {**unknown, 'requestId': rid}
                        argv, hold = transfers.terminal(host, ['-I', transfers.runtime_paths[host['name']], 'handoff', prepared['token']])
                        spec = {'argv': argv, 'cwd': str(Path.home()), 'env': collector.tool_env(), 'holdName': hold,
                                'nativeSource': prepared.get('nativeSource'), 'connectionMode': prepared.get('connectionMode'),
                                'initialDelivery': prepared.get('initialDelivery')}
                    metadata = {'title': '새 작업 · ' + model + ' · ' + effort, 'host': source['host'],
                                'agent': source['agent'], 'mode': spec.get('connectionMode') or 'profile'}
                    if spec.get('nativeSource'): metadata['nativeSource'] = spec['nativeSource']
                    if spec.get('holdName'): metadata['holdName'] = spec['holdName']
                    terminal = terminals.create(key, spec['argv'], spec['cwd'], spec['env'], metadata)
                    if host.get('local') and spec.get('nativeReceiptPath'):
                        mark_attached(spec, terminal['id'])
                    result = {'status': 'opened', 'terminal': terminal, 'nativeSource': spec.get('nativeSource'),
                              'initialDelivery': spec.get('initialDelivery')}
                    private_json(path, {'digest': digest, 'result': result})
                    private_json(active_path, {'status': 'opened', 'requestId': rid})
                    return {**result, 'requestId': rid}
                except (OSError, ValueError, RuntimeError, KeyError):
                    return {**unknown, 'requestId': rid}
        finally:
            lock.release()

    def clear_profile_unknown(self, data):
        if not isinstance(data, dict) or set(data) != {'source', 'requestId'}:
            raise ValueError('확인할 실행을 선택해 주세요.')
        source, _ = self.source(data['source'], sending=False)
        rid = data['requestId']
        if not isinstance(rid, str) or not REQUEST.fullmatch(rid):
            raise ValueError('실행 요청 식별자가 올바르지 않습니다.')
        lock = self._claude_lock_for(source)
        if not lock.acquire(timeout=1): raise ValueError(PROMPT_BUSY)
        try:
            active = self._claude_read_record(source, 'profile-active')
            if not active or active.get('requestId') != rid or active.get('status') != 'unknown':
                raise ValueError('확인 중인 실행이 바뀌었습니다. 새로고침해 주세요.')
            prior = self._claude_read_record(source, 'profile-' + rid)
            if prior and prior.get('result', {}).get('status') == 'opened':
                raise ValueError('터미널이 열린 것으로 확인됐습니다. 같은 요청으로 결과를 다시 확인해 주세요.')
            from server import private_json
            private_json(self._claude_record_path(source, 'profile-active'), {'status': 'cleared', 'requestId': rid})
            return {'ok': True}
        finally:
            lock.release()

    def _claude_fork(self, source, host, value, request_id):
        if value is not None:
            raise ValueError('Claude 분기는 현재까지의 대화만 지원합니다.')
        lock = self._claude_lock_for(source)
        if not lock.acquire(timeout=1): raise ValueError(PROMPT_BUSY)
        try:
            record_id = 'command-' + request_id
            path = self._claude_record_path(source, record_id)
            digest = hashlib.sha256(json.dumps(['fork', None]).encode()).hexdigest()
            prior = self._claude_read_record(source, record_id)
            if prior:
                if prior.get('digest') != digest: raise ValueError('같은 명령 ID에 다른 값을 사용할 수 없습니다.')
                return prior['result']
            current = self.rpc(host, 'capabilities', source)
            if current.get('phase') != 'idle': raise ValueError('원본 대화의 작업이 끝난 뒤 분기해 주세요.')
            fork_id = str(uuid.uuid4())
            identity = {key: source[key] for key in ('host', 'agent', 'id', 'sessionId', 'home', 'cwd', 'kind') if source.get(key) is not None}
            transfers, terminals = self.workflow.transfers, self.workflow.terminals
            if host.get('local'):
                from launch import build_claude_fork
                spec = build_claude_fork(identity, fork_id)
            elif host.get('platform') == 'windows':
                import collector
                remote = transfers.rpc(host, 'claude_fork_plan', {'source': identity, 'forkId': fork_id}, timeout=15)
                spec = {'argv': transfers.windows_terminal(host, remote), 'cwd': str(Path.home()), 'env': collector.tool_env()}
            else:
                import collector
                transfers.rpc(host, 'claude_fork_plan', {'source': identity, 'forkId': fork_id}, timeout=15)
                runtime = transfers.runtime_paths[host['name']]
                argv, hold = transfers.terminal(host, ['-I', runtime, 'claude-fork', json.dumps(identity, ensure_ascii=True), fork_id])
                spec = {'argv': argv, 'cwd': str(Path.home()), 'env': collector.tool_env(), 'holdName': hold}
            key = 'claude-fork:' + hashlib.sha256((json.dumps(self.identity(source), sort_keys=True) + request_id).encode()).hexdigest()
            unknown = {'status': 'unknown', 'reason': '분기 터미널을 열었는지 확인하지 못했습니다. 터미널 목록을 확인해 주세요.'}
            with terminals.reserve(key):
                from server import private_json
                private_json(path, {'digest': digest, 'result': unknown, 'forkId': fork_id})
                metadata = {'title': (source.get('title') or 'Claude 대화') + ' · 분기', 'host': source['host'],
                            'agent': 'claude', 'mode': 'fork', 'forkRequestId': request_id, 'forkId': fork_id}
                if spec.get('holdName'): metadata['holdName'] = spec['holdName']
                try:
                    terminal = terminals.create(key, spec['argv'], spec['cwd'], spec['env'], metadata)
                except (OSError, ValueError, RuntimeError):
                    return unknown
                result = {'status': 'opened', 'id': fork_id, 'terminalId': terminal['id'], 'terminal': terminal,
                          'reason': '분기 터미널을 열었습니다. 첫 입력 뒤 새 대화가 저장됩니다.'}
                try: private_json(path, {'digest': digest, 'result': result, 'forkId': fork_id})
                except OSError: return unknown
                return result
        finally:
            lock.release()

    def _claude_command(self, source, host, command, value, request_id, ref):
        if command == 'model' and value not in ('opus', 'sonnet', 'haiku'):
            raise ValueError('Claude 모델 목록에서 골라 주세요.')
        if command == 'effort' and value not in ('low', 'medium', 'high', 'xhigh', 'max', 'auto'):
            raise ValueError('지원하는 에포트 레벨을 골라 주세요.')
        if command == 'compact' and value is not None: raise ValueError('요약에는 인자를 넣지 않습니다.')
        lock = self._claude_lock_for(source)
        if not lock.acquire(timeout=1): raise ValueError(PROMPT_BUSY)
        try:
            path = self._claude_record_path(source, 'command-' + request_id)
            digest = hashlib.sha256(json.dumps([command, value]).encode()).hexdigest()
            previous = self._claude_read_record(source, 'command-' + request_id)
            if previous:
                if previous.get('digest') != digest: raise ValueError('같은 명령 ID에 다른 값을 사용할 수 없습니다.')
                return previous['result']
            current = self.rpc(host, 'capabilities', source)
            if current.get('phase') != 'idle': raise ValueError('작업이 끝난 뒤 명령을 실행해 주세요.')
            terminal = self._board_terminal(source)
            if terminal is None and source.get('kind') == 'background':
                terminal = self._open_claude_terminal(ref, source, request_id)
            if terminal is None: raise ValueError(CLAUDE_EXTERNAL)
            styled = self._capture_terminal(terminal, styled=True)
            screen = SGR.sub('', styled)
            if parse_menu(screen): raise ValueError(CLAUDE_BLOCKED)
            # Refuse a loading, reconnecting or nonempty editor; no keys clear existing input.
            if not empty_claude_input(styled):
                raise ValueError('Claude 입력창이 비어 있고 준비된 상태에서 다시 시도해 주세요.')
            hold = terminal.get('holdName')
            if hold and (Path(self.workflow.transfers.hold_waiting) / hold).exists():
                raise ValueError('실행 기기에 다시 연결하는 중입니다.')
            unknown = {'status': 'unknown', 'reason': '명령 결과를 확인하지 못했습니다. 자동으로 재실행하지 않습니다.'}
            from server import private_json
            private_json(path, {'digest': digest, 'result': unknown})
            body = '/' + command + (' ' + value if value else '')
            from terminal import InputNotSent
            try:
                self.workflow.terminals.paste(terminal['id'], body, submit=True)
            except InputNotSent as exc:
                path.unlink(missing_ok=True)
                if isinstance(exc, ClaudePaneUnavailable):
                    raise ValueError(CLAUDE_EXTERNAL) from None
                raise ValueError('명령을 전달하지 못했습니다. 입력창 상태를 다시 확인해 주세요.') from None
            except (RuntimeError, ValueError, OSError):
                return unknown
            result = {'status': 'accepted', 'terminalId': terminal['id'],
                      'reason': '요약 명령을 전달했습니다.' if command == 'compact' else '명령을 전달했습니다. 적용 상태를 확인하고 있습니다.'}
            # Native confirmation only. Never infer success merely from a successful paste.
            for attempt in range(8 if command != 'compact' else 1):
                try:
                    time.sleep(SUBMIT_CHECK_SECONDS if attempt == 0 else .2)
                    after = self._capture_terminal(terminal)
                    if parse_menu(after): break
                    if attempt == 0 and still_typed(after, body):
                        # Claude sometimes takes the first Enter as a newline. A second
                        # Enter is allowed only while this exact command remains in its editor.
                        self.workflow.terminals.send_keys(terminal['id'], ['Enter'])
                        result['resubmitted'] = True
                        continue
                    if command == 'compact': break
                    marker = (r'set model to[^\n]*\b' + re.escape(value) + r'\b' if command == 'model'
                              else r'(?:set |changed )?effort(?: level)?(?: to|:)?\s+' + re.escape(value) + r'\b')
                    live = terminal_model_settings(after)
                    if live.get(command) == value or re.search(marker, after, re.I) and not re.search(marker, screen, re.I):
                        result.update(status='confirmed', current={command: live.get(command) or value},
                                      reason='모델을 변경했습니다.' if command == 'model' else '에포트 레벨을 변경했습니다.')
                        break
                except (RuntimeError, ValueError, KeyError, OSError):
                    return unknown
            private_json(path, {'digest': digest, 'result': result})
            return result
        finally:
            lock.release()


def claude_home_trust(screen, cwd, home=None):
    """'yes' or 'no', the choice under the cursor, on Claude Code's newer trust question for this
    user's home folder ("Trust this folder?", asked on every start there); None for any other
    screen, folder or wording. The whole question must be the last thing on the screen; blanks
    are ignored, since a narrow terminal wraps its lines."""
    if not isinstance(screen, str) or not isinstance(cwd, str) or not cwd or cwd != str(home or Path.home()):
        return None
    at = screen.rfind('Trust this folder?')
    if at < 0:
        return None
    found = re.fullmatch(
        re.escape(re.sub(r'\s', '', 'Trust this folder?' + cwd
                         + 'This is your home folder, so Yes lasts for this session only.'
                         + 'Files here can run code without asking.'))
        + r'(?:Learnmore:https://[!-~]{1,120}?)?(❯?)No,exit(❯?)Yes,Itrustthisfolderentertoconfirm·esctocancel',
        re.sub(r'\s', '', screen[at:]))
    if found is None or bool(found[1]) == bool(found[2]):
        return None
    return 'yes' if found[2] else 'no'


def claude_trust_keys(screen, cwd):
    """Keys that pick "Yes, I trust this folder" on Claude Code's folder trust gate for `cwd`;
    None for any other screen or folder."""
    if not isinstance(screen, str) or not isinstance(cwd, str) or not cwd:
        return None
    lines = [line.strip() for line in screen.splitlines() if line.strip()]
    try:
        at = lines.index('Accessing workspace:')
    except ValueError:
        return None
    if at + 1 >= len(lines) or lines[at + 1] != cwd or 'Quick safety check' not in screen:
        return None
    options = [line for line in lines[at + 2:] if line.lstrip('❯ ').startswith(('No, exit', 'Yes, I trust this folder'))]
    if [o.lstrip('❯ ') for o in options] != ['No, exit', 'Yes, I trust this folder']:
        return None
    if options[1].startswith('❯'):
        return ['Enter']
    if options[0].startswith('❯'):
        return ['Down', 'Enter']
    return None
