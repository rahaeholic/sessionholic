"""Loopback browser QA: native chat RPC is synthetic; attachments use the real store.

No credentials, model process, native daemon or SSH is opened. The terminal is
an ordinary local echo PTY, or with --menu-demo a small numbered menu that reads
arrow keys and Enter like the agent TUIs' approval menus. Never use this fixture
as a production server.
"""
import argparse
import base64
import json
import os
from pathlib import Path
import secrets
import sys
import tempfile
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import attachments
import launch
import server
from terminal import TerminalManager

# Drawn like an approval menu ("❯ 1. Yes"), answered with ESC [ A / ESC [ B and Enter.
# After a choice it shows the result and an input line, then asks the next question.
MENU_DEMO = r'''
import os, sys, termios, time, tty
fd = sys.stdin.fileno()
saved = termios.tcgetattr(fd)
options = ['Yes', 'No']

def draw(round_number, current):
    rows = ['\x1b[2J\x1b[H', ' 검증 질문 #%d' % round_number, '', ' 계속 진행할까요?', '']
    for index, label in enumerate(options):
        rows.append((' ❯ ' if index == current else '   ') + '%d. %s' % (index + 1, label))
    rows += ['', ' ↑/↓ 이동 · Enter 선택']
    sys.stdout.write('\n'.join(rows))
    sys.stdout.flush()

try:
    tty.setcbreak(fd)
    round_number, current, pending = 1, 0, b''
    draw(round_number, current)
    while True:
        data = os.read(fd, 64)
        if not data:
            break
        pending += data
        while pending:
            if pending[:3] in (b'\x1b[A', b'\x1bOA'):
                current, pending = max(current - 1, 0), pending[3:]
            elif pending[:3] in (b'\x1b[B', b'\x1bOB'):
                current, pending = min(current + 1, len(options) - 1), pending[3:]
            elif pending[:1] in (b'\r', b'\n'):
                pending = b''
                sys.stdout.write('\x1b[2J\x1b[H 선택 결과: %d. %s (질문 #%d)\n\n> '
                                 % (current + 1, options[current], round_number))
                sys.stdout.flush()
                time.sleep(4)
                termios.tcflush(fd, termios.TCIFLUSH)
                round_number, current = round_number + 1, 0
                break
            elif pending[:1] == b'\x1b' and len(pending) < 3:
                break  # wait for the rest of the arrow sequence
            else:
                pending = pending[1:]
        draw(round_number, current)
finally:
    termios.tcsetattr(fd, termios.TCSADRAIN, saved)
'''


# --ask-demo: Claude Code's AskUserQuestion drawn as it is (two questions, the second multiSelect),
# answered with the same keys: arrows, Enter on an option (a mark for multiSelect), its Submit row,
# then "Review your answers". The transcript holds the matching question record (ASK_RECORD).
ASK_RECORD = {'status': 'open', 'questions': [
    {'header': '배포', 'question': '오늘 배포는 어떻게 할까요?', 'multiSelect': False, 'options': [
        {'label': '지금 바로 배포', 'description': '진행 중인 세션이 잠깐 끊길 수 있음'},
        {'label': '밤 11시에 배포', 'description': '사용이 적은 시간'}]},
    {'header': '확인', 'question': '배포 뒤 무엇을 확인할까요?', 'multiSelect': True, 'options': [
        {'label': '휴대폰 화면에서 질문 카드가 뜨고 눌러서 답이 가는지 확인', 'description': '실제 세션 대신 시험 세션으로'},
        {'label': '테스트 전체', 'description': '약 5분'},
        {'label': '되돌리기 절차', 'description': '백업 폴더 확인'}]}]}
ASK_DEMO = r"""
import json, os, sys, termios, time, tty
record = json.loads(sys.argv[1])
fd = sys.stdin.fileno(); saved = termios.tcgetattr(fd)
questions = record['questions']
answers = [None] * len(questions)
step, cursor, marks = 0, 0, set()

def draw():
    rows = ['\x1b[2J\x1b[H', '─' * 50]
    tabs = '  '.join(('☒ ' if answers[i] is not None or (i == step and marks) else '☐ ') + q['header'] for i, q in enumerate(questions))
    rows += ['←  ' + tabs + '  ✔ Submit  →', '']
    if step == len(questions):
        rows += ['Review your answers', '']
        for q, a in zip(questions, answers):
            rows += [' ● ' + q['question'], '   → ' + a]
        rows += ['', ('❯ ' if cursor == 0 else '  ') + '1. Submit answers', ('❯ ' if cursor == 1 else '  ') + '2. Cancel']
    else:
        q = questions[step]; multi = q['multiSelect']
        rows += [q['question'], '']
        labels = [o['label'] for o in q['options']] + ['Type something' if multi else 'Type something.']
        for i, label in enumerate(labels):
            box = ('[✔] ' if i in marks else '[ ] ') if multi else ''
            rows.append(('❯ ' if cursor == i else '  ') + '%d. %s%s' % (i + 1, box, label))
            if i < len(q['options']):
                rows.append(('       ' if multi else '     ') + q['options'][i]['description'])
        if multi:
            rows.append(('❯ ' if cursor == len(labels) else '  ') + ('   Submit' if step == len(questions) - 1 else '   Next'))
        rows += ['─' * 50, '  %d. Chat about this' % (len(labels) + 1), '', 'Enter to select · ↑/↓ to navigate · Esc to cancel']
    sys.stdout.write('\n'.join(rows)); sys.stdout.flush()

def last():
    if step == len(questions):
        return 1
    q = questions[step]
    return len(q['options']) + (1 if q['multiSelect'] else 0)

try:
    tty.setcbreak(fd); draw(); pending = b''
    while True:
        data = os.read(fd, 64)
        if not data:
            break
        pending += data
        while pending:
            if pending[:3] in (b'\x1b[A', b'\x1bOA'):
                cursor, pending = max(cursor - 1, 0), pending[3:]
            elif pending[:3] in (b'\x1b[B', b'\x1bOB'):
                cursor, pending = min(cursor + 1, last()), pending[3:]
            elif pending[:1] in (b'\r', b'\n'):
                pending = pending[1:]
                if step == len(questions):
                    sys.stdout.write('\x1b[2J\x1b[H 답을 보냈습니다: ' + ' / '.join(answers) + '\n\n> '); sys.stdout.flush()
                    time.sleep(3600)
                q = questions[step]
                if not q['multiSelect']:
                    if cursor < len(q['options']):
                        answers[step] = q['options'][cursor]['label']; step, cursor = step + 1, 0
                elif cursor == last():
                    answers[step] = ', '.join(q['options'][i]['label'] for i in sorted(marks)); step, cursor, marks = step + 1, 0, set()
                elif cursor < len(q['options']):
                    marks ^= {cursor}
            elif pending[:1] == b'\x1b' and len(pending) < 3:
                break
            else:
                pending = pending[1:]
        draw()
finally:
    termios.tcsetattr(fd, termios.TCSADRAIN, saved)
"""

def working_turn(now):
    """A long running turn: a question, runs of tool records and a progress note."""
    tools = [('$ npm test -- --watch=false', 'command'), ('Read · web/app.js', 'read'),
             ('$ rg -n "renderMessages" web tests', 'command'), ('파일 수정 · web/app.js', 'edit'),
             ('$ npm test -- --watch=false', 'command'), ('웹 검색 · scroll anchoring overflow-anchor', 'search'),
             ('github get_issue', 'mcp')]
    later = [('파일 수정 · web/app.js, web/style.css, tests/test_frontend.cjs', 'edit'),
             ('$ node tests/test_frontend.cjs && node tests/test_message_format.cjs && '
              'python3 -m unittest discover -s tests 2>&1 | tail -20', 'command')]
    rows = [{'role': 'user', 'text': '테스트가 실패하는 원인을 찾아서 고쳐 줘.', 'ts': now - 754}]
    rows += [{'role': 'tool', 'text': text, 'ts': None, 'toolKind': kind} for text, kind in tools]
    rows.append({'role': 'assistant', 'text': '원인을 찾았습니다. 스크롤 위치를 숫자로만 되돌리고 있었어요. 고친 뒤 다시 확인합니다.',
                 'ts': None})
    rows += [{'role': 'tool', 'text': text, 'ts': None, 'toolKind': kind} for text, kind in later]
    return rows


class FakeNative:
    def __init__(self, rows):
        self.rows = {row['id']: row for row in rows}
        self.messages = {row['id']: [
            {'role': 'user', 'text': '휴대폰에서 한글과 이미지를 함께 보낼 수 있게 해줘.', 'ts': time.time() - 20,
             'attachments': [{'id': None, 'name': '이미지 첨부', 'type': 'image/*', 'size': None,
                              'kind': 'image', 'source': 'native'}]},
            {'role': 'tool', 'text': '검증용 파일 읽기\n선택한 텍스트와 펼친 기록은 상태 갱신 중에도 유지됩니다.', 'ts': time.time() - 15},
            {'role': 'assistant', 'text': (
                '**검증 화면**입니다. 실제 모델 호출 없이 메시지 접수 상태를 확인할 수 있습니다.\n\n'
                '아래 문구를 복사해 보세요.\n\n'
                '> 미리보기 화면의 안내 문구를 쉽게 바꿔주세요.\n>\n'
                '> 제목은 **작업 미리보기**로 바꾸고, 휴대폰에서도 잘 읽히게 해주세요.\n\n'
                '코드의 기호와 들여쓰기는 그대로 복사됩니다.\n\n'
                '```python\nif a > b:\n    print("값 확인")\n```\n\n'
                '- 입력창은 줄바꿈에 맞춰 늘어납니다.\n'
                '- [프로젝트 문서](https://example.com/docs)를 참고하세요.'
            ), 'ts': time.time() - 10},
        ] for row in rows}
        now = time.time()
        # A working session shows a long turn: many tool records (folded into one line on the
        # board) and "작업 중 · 12분 34초" counted from workingSince.
        self.since = {}
        for row in rows:
            if row['phase'] == 'working':
                self.messages[row['id']] += working_turn(now)
                self.since[row['id']] = int(now) - 754
        self.receipts = {}
        self.pending = {row['id']: 0 for row in rows}
        self.running = {row['id']: 'running-' + row['id'] for row in rows if row['phase'] == 'working'}
        self.lock = threading.RLock()

    def add_tool_records(self, seconds):
        """--live-tools: a working session gets one more tool record every `seconds`."""
        count = 0
        while count < 60:
            time.sleep(seconds)
            with self.lock:
                for identifier, row in self.rows.items():
                    if row['phase'] == 'working':
                        count += 1
                        self.messages[identifier].append({'role': 'tool', 'text': f'$ npm test -- --shard={count}',
                                                          'ts': None, 'toolKind': 'command'})

    def claude_paste(self, identifier, text):
        """--claude-paste-demo: what the board pasted, recorded the way Claude Code records
        it: each image path becomes "[Image #N]" before the words (its "첨부 파일:" line goes)
        and an image block; other files keep their line. Two answers follow while the
        session stays "working", like a background agent that keeps running tools."""
        lines = text.split('\n')
        images, files = 0, []
        while lines and lines[-1].startswith('첨부 파일: '):
            path = lines.pop()[len('첨부 파일: '):]
            if path.lower().endswith(('.png', '.jpg', '.jpeg', '.gif', '.webp')):
                images += 1
            else:
                files.insert(0, '첨부 파일: ' + path)
        words = '\n'.join(lines + files)
        row = {'role': 'user', 'text': ''.join('[Image #%d]' % (index + 1) for index in range(images)) + words,
               'ts': time.time()}
        if images:
            row['attachments'] = [{'id': None, 'name': '이미지', 'type': 'image/*', 'size': None,
                                   'kind': 'image', 'source': 'native'}] * images
        with self.lock:
            self.messages[identifier].append(row)
        for delay, answer in ((3, '보내 주신 내용을 확인했습니다.'), (6, '이어서 정리했습니다. 도구 실행은 계속됩니다.')):
            timer = threading.Timer(delay, self.answer, args=(identifier, answer))
            timer.daemon = True
            timer.start()

    def answer(self, identifier, text):
        with self.lock:
            self.messages[identifier].append({'role': 'assistant', 'text': text, 'ts': time.time()})

    def finish(self, identifier, request_id, text):
        with self.lock:
            self.messages[identifier].append({'role': 'assistant', 'text': '검증 응답: ' + text, 'ts': time.time()})
            self.pending[identifier] -= 1
            if self.pending[identifier]:
                return
            # The running turn ends only after every input it absorbed was answered.
            turn_id = self.running.pop(identifier, None)
            self.rows[identifier]['phase'] = 'idle'
            self.since.pop(identifier, None)
            for message in self.messages[identifier]:
                if message.get('turnId') == turn_id:
                    message['turnStatus'] = 'completed'
            for receipt in self.receipts.values():
                if receipt.get('turnId') == turn_id:
                    receipt['delivery'] = 'completed'

    def rpc(self, host, command, payload, timeout=20):
        if command == 'attachment':
            return attachments.store(payload['cwd'], payload['name'], base64.b64decode(payload['data']), payload['sha256'])
        if command != 'chat':
            raise ValueError('검증 RPC 범위 밖입니다.')
        source = payload['source']
        row = self.rows[source['id']]
        action = payload['action']
        with self.lock:
            if action == 'capabilities':
                return {'phase': row['phase'], 'cwd': row['cwd'], 'kind': row.get('kind')}
            if action == 'read':
                supported = row['agent'] == 'codex'
                ids = list(dict.fromkeys(([payload['requestId']] if payload.get('requestId') else []) + payload.get('requestIds', [])))
                return {'phase': row['phase'], 'cwd': row['cwd'], 'messages': list(self.messages[row['id']]),
                        'receipts': [{**self.receipts.get(identifier, {'delivery': 'unknown'}), 'requestId': identifier} for identifier in ids],
                        'capabilities': {'canSend': supported, 'reason': None if supported else 'Claude 입력은 보드가 연결한 터미널로 전달합니다.'},
                        'workingSince': self.since.get(row['id'])}
            if action == 'receipt':
                return self.receipts.get(payload['requestId'], {'delivery': 'unknown'})
            if action != 'send':
                raise ValueError('검증 RPC 작업이 올바르지 않습니다.')
            rid = payload['requestId']
            if rid in self.receipts:
                return self.receipts[rid]
            if row['agent'] != 'codex':
                return {'delivery': 'failed', 'reason': '검증 Claude는 터미널만 지원합니다.'}
            text = '\n'.join(item['text'] for item in payload.get('input', []) if item['type'] == 'text')
            sent_files = []
            for aid in payload.get('attachmentIds', []):
                record = attachments.resolve(row['cwd'], aid)
                kind = 'image' if record['mime'] in ('image/png', 'image/jpeg', 'image/gif', 'image/webp') else 'file'
                sent_files.append({'id': record['id'], 'name': record['name'], 'type': record['mime'],
                                   'size': record['size'], 'kind': kind, 'source': 'sessionholic'})
                if kind == 'file':
                    text += '\n첨부 파일: ' + record['path']
            # Like native turn/start: a running turn absorbs the input, otherwise a new turn starts.
            joined = row['phase'] == 'working'
            turn_id = self.running.setdefault(row['id'], 'running-' + row['id']) if joined else rid
            self.running[row['id']] = turn_id
            self.messages[row['id']].append({'role': 'user', 'text': text, 'ts': time.time(), 'clientId': rid,
                                             'turnId': turn_id, 'turnStatus': 'inProgress', 'attachments': sent_files})
            self.receipts[rid] = {'delivery': 'accepted', 'confirmed': True, 'turnId': turn_id,
                                  'readbackConfirmed': True, 'currentSnapshotConfirmed': True,
                                  'acknowledged': True, 'attachments': sent_files}
            if not joined:
                self.since[row['id']] = int(time.time())
            row['phase'] = 'working'
            self.pending[row['id']] += 1
            timer = threading.Timer(8 if joined else 5, self.finish, args=(row['id'], rid, text))
            timer.daemon = True
            timer.start()
            if '[unknown]' in text:
                return {'delivery': 'unknown', 'confirmed': False}
            return self.receipts[rid]


def main(argv=None):
    parser = argparse.ArgumentParser(description='실제 모델 없는 메시지·첨부 검증 보드')
    parser.add_argument('--port', type=int, default=8794)
    parser.add_argument('--state-dir', type=Path)
    parser.add_argument('--token-file', type=Path)
    parser.add_argument('--tailscale-user-file', type=Path)
    parser.add_argument('--menu-demo', action='store_true',
                        help='보드 터미널을 방향키·Enter로 답하는 번호 메뉴로 실행하고 Claude 백그라운드 세션을 추가')
    parser.add_argument('--ask-demo', action='store_true',
                        help='보드 터미널을 Claude Code의 AskUserQuestion 화면(질문 2개, 둘째는 여러 개 고르기)으로 실행하고 '
                             '같은 질문 기록이 있는 Claude 백그라운드 세션을 추가')
    parser.add_argument('--live-tools', type=float, metavar='SECONDS',
                        help='작업 중인 세션에 이 간격(초)마다 도구 실행 기록을 하나씩 추가')
    parser.add_argument('--claude-paste-demo', action='store_true',
                        help='작업 중인 Claude 백그라운드 세션을 추가하고, 보드 터미널에 보낸 메시지를 '
                             'Claude Code처럼("[Image #1]본문") 대화 기록에 남긴 뒤 답변 두 개를 추가')
    args = parser.parse_args(argv)
    if not 0 <= args.port <= 65535:
        parser.error('포트는 0~65535 범위여야 합니다.')
    directory = args.state_dir.expanduser().absolute() if args.state_dir else Path(tempfile.mkdtemp(prefix='sessionholic-chat-qa-'))
    if directory.is_symlink():
        parser.error('검증 상태 경로는 심볼릭 링크일 수 없습니다.')
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    if directory.stat().st_uid != os.getuid():
        parser.error('검증 상태 폴더의 소유자가 다릅니다.')
    directory.chmod(0o700)
    token = args.token_file.expanduser().read_text().strip() if args.token_file else secrets.token_urlsafe(32)
    if not token:
        parser.error('접속 토큰이 비어 있습니다.')
    if not args.token_file:
        server.private_json(directory / 'access.json', {'token': token})
    tailscale_user = server.load_tailscale_user(args.tailscale_user_file) if args.tailscale_user_file else None
    now = int(time.time())
    rows = []
    sessions = [
        ('codex', '.codex-isolated', '실제 세션 입력 · 한글과 첨부 검증', 'idle', 'interactive'),
        ('codex', '.codex-isolated', '진행 중인 작업 · 실행 중 입력 검증', 'working', 'interactive'),
        ('claude', '.claude', 'Claude · 터미널 입력과 첨부 경로 검증', 'needs_input', 'interactive'),
    ]
    if args.menu_demo or args.ask_demo:
        # No board terminal until "질문 불러오기" attaches it (promptOpenable).
        sessions.append(('claude', '.claude', 'Claude 백그라운드 · 질문 응답 검증', 'needs_input', 'background'))
    if args.claude_paste_demo:
        # Sending needs a board terminal the user opens from the composer ("터미널 열기").
        sessions.append(('claude', '.claude', 'Claude 백그라운드 · 이미지 전송 기록 검증', 'working', 'background'))
    for index, (agent, home, title, phase, kind) in enumerate(sessions, 1):
        cwd = directory / ('workspace-' + str(index))
        cwd.mkdir(exist_ok=True, mode=0o700)
        rows.append({'id': f'019aaaaa-0000-7000-8000-{index:012d}', 'agent': agent, 'home': home,
                     'title': title, 'phase': phase, 'cwd': str(cwd), 'kind': kind,
                     'account': '검증 계정', 'project': '메시지 검증', 'updatedAt': now - index,
                     'snippet': '모델·SSH 호출 없는 검증용 세션입니다.'})
    fake = FakeNative(rows)
    if args.ask_demo:
        # Earlier questions: one answered (a choice and several picks), one declined; then the open one.
        answered = {'status': 'answered', 'questions': [
            {**ASK_RECORD['questions'][0], 'answer': '밤 11시에 배포'},
            {**ASK_RECORD['questions'][1], 'answer': '테스트 전체, 되돌리기 절차'}]}
        fake.messages[rows[-1]['id']] += [
            {'role': 'tool', 'text': '질문 · 오늘 배포는 어떻게 할까요?', 'ts': None, 'toolKind': 'question', 'ask': answered},
            {'role': 'assistant', 'text': '밤 11시에 배포하고 테스트 전체와 되돌리기 절차를 확인하겠습니다.', 'ts': None},
            {'role': 'tool', 'text': '질문 · 오늘 배포는 어떻게 할까요?', 'ts': None, 'toolKind': 'question',
             'ask': {**ASK_RECORD, 'status': 'declined'}},
            {'role': 'user', 'text': '[Request interrupted by user for tool use]', 'ts': None},
            {'role': 'tool', 'text': '질문 · 오늘 배포는 어떻게 할까요?', 'ts': None, 'toolKind': 'question', 'ask': ASK_RECORD}]
    if args.live_tools:
        threading.Thread(target=fake.add_tool_records, args=(max(args.live_tools, 1.0),), daemon=True).start()
    hosts = [{'name': 'local', 'label': '입력 검증용', 'local': True}]

    def runner(host, command, timeout):
        if command[0] == 'snapshot':
            return {'codex': [row for row in rows if row['agent'] == 'codex'],
                    'claude': [row for row in rows if row['agent'] == 'claude'], 'tmux': [], 'errors': []}
        return {'messages': fake.messages[command[2]]}

    board = server.Board(hosts, 60, runner, state_dir=directory)
    board.poll(hosts[0])
    manager = TerminalManager(state_dir=directory / 'terminals', socket_name='sb-browser-' + secrets.token_hex(6))
    flow = server.Workflow(board, manager, directory)
    def profiles():
        result = []
        for key, scope, scope_label, account in [
                ('.codex-isolated', 'environment', '격리 환경', '기본 Codex'),
                ('.codex-isolated-sample', 'environment', '격리 환경', 'sample'),
                ('.codex-sample', 'default', '기본 환경', 'sample')]:
            result.append({'id': 'codex:' + key, 'agent': 'codex', 'home': key,
                           'label': scope_label + ' · ' + account, 'available': True,
                           'scope': scope, 'environment': 'default', 'scopeLabel': scope_label, 'accountLabel': account,
                           'identityVerified': False})
        result.append({'id': 'claude:default', 'agent': 'claude', 'home': '.claude',
                       'label': '검증 Claude', 'available': True})
        return result
    flow.profiles = profiles
    flow.transfers.rpc = fake.rpc
    if args.claude_paste_demo:
        paste = manager.paste

        def recorded_paste(terminal_id, text, submit=True):
            result = paste(terminal_id, text, submit)
            terminal = next((item for item in manager.list() if item.get('id') == terminal_id), {})
            native = terminal.get('nativeSource') or terminal.get('metadata', {}).get('nativeSource') or {}
            if native.get('agent') == 'claude' and native.get('id') in fake.rows:
                fake.claude_paste(native['id'], text)
            return result
        manager.paste = recorded_paste
    echo ="import sys\nprint('검증용 실제 PTY · 모델 호출 없음',flush=True)\nfor line in sys.stdin:\n print('받은 입력: '+line.rstrip(),flush=True)\n"
    program = ASK_DEMO if args.ask_demo else MENU_DEMO if args.menu_demo else echo
    extra = [json.dumps(ASK_RECORD, ensure_ascii=False)] if args.ask_demo else []
    launch.build_launch = lambda *a, **kw: {'argv': [sys.executable, '-u', '-c', program, *extra], 'cwd': str(directory), 'env': {'PATH': os.environ['PATH'], 'LANG': 'en_US.UTF-8'}}
    httpd = server.make_server('127.0.0.1', args.port, board, token, terminals=manager, workflow=flow,
                              state_dir=directory, tailscale_user=tailscale_user)
    print(f'메시지 검증용 보드: http://127.0.0.1:{httpd.server_address[1]}/ · 상태 경로: {directory}', flush=True)
    try:
        httpd.serve_forever()
    finally:
        httpd.server_close()
        manager.close()


if __name__ == '__main__':
    main()
