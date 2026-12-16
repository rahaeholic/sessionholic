import io
import http.server
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from types import SimpleNamespace
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import woni_bridge


class Response:
    def __init__(self, value):
        self.value = json.dumps(value).encode()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def read(self, *args):
        return self.value


class WoniBridgeTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.home = Path(self.temp.name)
        self.woni = self.home / '.local/share/ryan-one'
        self.woni.mkdir(parents=True)
        (self.woni / 'config.json').write_text(json.dumps({'token': 'test-credential'}))
        # A request that passes the checks must be answered by a test's fake, never by the real Woni server.
        guard = patch.object(woni_bridge, 'urlopen', side_effect=AssertionError('real Woni call'))
        guard.start(); self.addCleanup(guard.stop)

    def tearDown(self):
        self.temp.cleanup()

    def test_only_chat_and_activity_are_returned_from_dashboard(self):
        with patch.object(woni_bridge, 'urlopen', return_value=Response({'chats': [{'id': 'a'}], 'activity': {'running': 1}, 'actions': ['private']})) as urlopen:
            result = woni_bridge.local_call(home=self.home)
        self.assertEqual(result, {'enabled': True, 'chats': [{'id': 'a', 'attachments': []}], 'activity': {'running': 1}})
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, 'http://127.0.0.1:18772/v1/state?view=chat&blocks=1')
        self.assertNotIn('test-credential', json.dumps(result))

    def test_dictation_passes_engine_no_speech_flag(self):
        data = {'id': 'chunk-123456', 'pcm': 'AAAA'}
        cases = [({'id': 'chunk-123456', 'text': '', 'speech': False, 'x': 1}, {'id': 'chunk-123456', 'text': '', 'speech': False}),
                 ({'id': 'chunk-123456', 'text': '안녕', 'speech': True}, {'id': 'chunk-123456', 'text': '안녕', 'speech': True}),
                 ({'id': 'chunk-123456', 'text': '안녕'}, {'id': 'chunk-123456', 'text': '안녕'})]
        for engine, expected in cases:
            with patch.object(woni_bridge, 'urlopen', return_value=Response(engine)):
                self.assertEqual(woni_bridge.local_call(data, self.home, operation='dictation'), expected)
        with patch.object(woni_bridge, 'urlopen', return_value=Response({'id': 'chunk-123456', 'text': '글', 'speech': False})):
            with self.assertRaises(RuntimeError):
                woni_bridge.local_call(data, self.home, operation='dictation')

    def test_send_preserves_request_id_and_never_accepts_other_fields(self):
        data = {'text': '안녕', 'requestId': 'request-123456'}
        with patch.object(woni_bridge, 'urlopen', return_value=Response({'status': 'queued'})) as urlopen:
            woni_bridge.local_call(data, self.home)
        self.assertEqual(urlopen.call_args.args[0].full_url, 'http://127.0.0.1:18772/v1/chat')
        self.assertEqual(json.loads(urlopen.call_args.args[0].data), data)
        self.assertEqual(urlopen.call_args.args[0].get_header('X-woni'), '1')
        with self.assertRaises(ValueError):
            woni_bridge.validate({**data, 'reviewId': 'unexpected'})
        self.assertEqual(woni_bridge.validate({**data, 'attachments': ['20261106-012345abcdef']})['text'], '안녕')
        with self.assertRaises(ValueError):
            woni_bridge.validate({**data, 'attachments': ['../unsafe']})

    def test_chat_send_keeps_confirmed_refusals_and_preserves_unknown_outcomes(self):
        data = {'text': '월요일로 정해 줘', 'requestId': 'request-123456',
                'replyTo': {'id': 'w-dec', 'part': 'question', 'decisionVersion': 3}}
        message = '결정 내용이 바뀌었어요. 맡긴 일에서 다시 열어 주세요'
        with self.assertRaises(ValueError) as caught:
            self.call('state', {'error': message}, data=data, status=400)
        self.assertEqual(str(caught.exception), message)
        for status, body in ((503, {'error': '처리 결과를 확인하지 못했어요'}), (500, []), (408, {'error': '응답 지연'}),
                             (409, {'error': '결과 확인 불가'}), (400, {})):
            with self.subTest(status=status, body=body), self.assertRaises(RuntimeError):
                self.call('state', body, data=data, status=status)

    def test_resend_of_a_failed_or_stopped_ask_passes_retry_of_and_its_notice(self):
        # 2026-11-11 재시작 뒤 다시 붙기: 하던일에서도 앱처럼 다시 보내기(retryOf)와 원이 안내(errorKind·toolsRan·retriedBy)를 쓴다.
        data = {'text': '근본원인부터', 'requestId': 'request-123456', 'retryOf': 'chat-stopped'}
        with patch.object(woni_bridge, 'urlopen', return_value=Response({'id': 'request-123456', 'status': 'queued'})) as urlopen:
            woni_bridge.local_call(data, self.home)
        self.assertEqual(json.loads(urlopen.call_args.args[0].data), data)
        for invalid in ('../x', 3, ''):
            with self.assertRaises(ValueError): woni_bridge.validate({**data, 'retryOf': invalid})
        chat = {'id': 'chat-stopped', 'status': 'interrupted', 'errorKind': 'interrupted', 'toolsRan': 12, 'retriedBy': 'r1', 'run': {'pid': 1}}
        with patch.object(woni_bridge, 'urlopen', return_value=Response({'chats': [chat], 'activity': {}})):
            shown = woni_bridge.local_call(home=self.home)['chats'][0]
        self.assertEqual({k: shown[k] for k in ('errorKind', 'toolsRan', 'retriedBy')}, {'errorKind': 'interrupted', 'toolsRan': 12, 'retriedBy': 'r1'})
        self.assertNotIn('run', shown)

    def test_reply_and_read_operations_are_narrowly_validated(self):
        data = {'text': '계속', 'requestId': 'request-123456', 'replyTo': {'id': 'chat-1', 'part': 'answer'}}
        with patch.object(woni_bridge, 'urlopen', return_value=Response({'status': 'queued'})) as urlopen:
            woni_bridge.local_call(data, self.home)
        self.assertEqual(json.loads(urlopen.call_args.args[0].data), data)
        for invalid in ({'id': '../x', 'part': 'answer'}, {'id': 'chat-1', 'part': 'other'}, {'id': 'chat-1', 'part': 'answer', 'extra': True}):
            with self.assertRaises(ValueError): woni_bridge.validate({**data, 'replyTo': invalid})
        with patch.object(woni_bridge, 'urlopen', return_value=Response({'id': 'chat-1', 'text': '질문', 'private': 'x'})):
            self.assertEqual(woni_bridge.local_call(home=self.home, operation='chat', query={'id': 'chat-1'}), {'id': 'chat-1', 'text': '질문', 'attachments': []})
        with self.assertRaises(ValueError): woni_bridge.local_call(home=self.home, operation='chat', query={'id': '../unsafe'})
        with self.assertRaises(ValueError): woni_bridge.local_call(home=self.home, operation='worker-result', query={'batch': 'bad', 'n': '1'})

    def test_shared_read_mark_is_passed_through_and_written_narrowly(self):
        # 원이앱에서 확인한 답이 하던일 원이에 새 답으로 계속 남지 않게, 원이 서버의 읽음 기준을 그대로 쓴다.
        with patch.object(woni_bridge, 'urlopen', return_value=Response({'chats': [], 'activity': {}, 'readThrough': 1794000000.5})):
            self.assertEqual(woni_bridge.local_call(home=self.home)['readThrough'], 1794000000.5)
        with patch.object(woni_bridge, 'urlopen', return_value=Response({'chats': [], 'activity': {}, 'readThrough': 'bad'})):
            self.assertNotIn('readThrough', woni_bridge.local_call(home=self.home))
        with patch.object(woni_bridge, 'urlopen', return_value=Response({'readThrough': 1794000001.0, 'private': 'x'})) as urlopen:
            self.assertEqual(woni_bridge.local_call({'through': 1794000001.0}, self.home, operation='read'), {'readThrough': 1794000001.0})
        request = urlopen.call_args.args[0]
        self.assertEqual((request.full_url, json.loads(request.data), request.get_header('X-woni')),
                         ('http://127.0.0.1:18772/v1/read', {'through': 1794000001.0}, '1'))
        for invalid in ({'through': True}, {'through': '1'}, {'through': -1}, {'through': 1, 'extra': 1}, {}):
            with self.assertRaises(ValueError): woni_bridge.local_call(invalid, self.home, operation='read')
        with self.assertRaises(ValueError): woni_bridge.local_call(home=self.home, operation='read')
        with self.assertRaises(ValueError): woni_bridge.local_call({'through': 1.0}, self.home, operation='activity')

    def test_stream_read_mark_is_passed_and_written_narrowly(self):
        # 라이언 2026-11-11 "최근작업흐름에 옆에 1이 뜨는데 클릭해도 안 없어지는데": 흐름만 열어 읽은 답은 그 흐름의 읽음으로.
        marks = {'won-app': 1794000002.0, '../bad': 1, 'ok-flow': 'x', 'Upper': 3}
        with patch.object(woni_bridge, 'urlopen', return_value=Response({'chats': [], 'activity': {}, 'readThrough': 1794000000.5, 'streamRead': marks})):
            self.assertEqual(woni_bridge.local_call(home=self.home)['streamRead'], {'won-app': 1794000002.0})
        with patch.object(woni_bridge, 'urlopen', return_value=Response({'chats': [], 'activity': {}, 'readThrough': 1794000000.5})):
            self.assertNotIn('streamRead', woni_bridge.local_call(home=self.home))  # 이전 원이 서버
        with patch.object(woni_bridge, 'urlopen', return_value=Response({'readThrough': 1794000001.0, 'streamRead': {'won-app': 1794000003.0}, 'private': 'x'})) as urlopen:
            self.assertEqual(woni_bridge.local_call({'through': 1794000003.0, 'stream': 'won-app'}, self.home, operation='read'),
                             {'readThrough': 1794000001.0, 'streamRead': {'won-app': 1794000003.0}})
        self.assertEqual(json.loads(urlopen.call_args.args[0].data), {'through': 1794000003.0, 'stream': 'won-app'})
        for invalid in ({'through': 1, 'stream': '../x'}, {'through': 1, 'stream': 'A'}, {'through': 1, 'stream': 3}, {'through': 1, 'stream': ''},
                        {'stream': 'won-app'}, {'through': 1, 'stream': 'won-app', 'extra': 1}):
            with self.assertRaises(ValueError): woni_bridge.local_call(invalid, self.home, operation='read')

    def test_activity_removes_unneeded_worker_details(self):
        value = {'running': [{'id': 'chat-1', 'text': '질문', 'steps': [{'tool': '읽기', 'private': 'x'}],
                  'batches': [{'id': '20261106-010101-abcd', 'tasks': [{'n': 1, 'title': '작업', 'status': 'ok', 'pid': 123}]}], 'secret': 'x'}], 'recent': []}
        with patch.object(woni_bridge, 'urlopen', return_value=Response(value)):
            result = woni_bridge.local_call(home=self.home, operation='activity')
        self.assertEqual(result['running'][0]['batches'][0]['tasks'], [{'n': 1, 'title': '작업', 'status': 'ok'}])
        self.assertEqual(result['running'][0]['steps'], [{'tool': '읽기'}])
        self.assertNotIn('secret', result['running'][0])

    def call(self, operation, value, query=None, data=None, status=None):
        if status:
            error = woni_bridge.HTTPError('http://127.0.0.1:18772', status, 'x', {}, io.BytesIO(json.dumps(value).encode()))
            self.addCleanup(error.close)
            patched = patch.object(woni_bridge, 'urlopen', side_effect=error)
        else:
            patched = patch.object(woni_bridge, 'urlopen', return_value=Response(value))
        with patched as urlopen:
            try:
                return woni_bridge.local_call(data, self.home, operation=operation, query=query), urlopen
            finally:
                self.last = urlopen

    def test_tasks_keep_only_listed_task_fields_and_counts(self):
        task = {'id': 'a' * 24, 'kind': 'delegated', 'title': '제목', 'project': 'P', 'due': '2026-11-12', 'assignee': '민수', 'attention': '확인 필요',
                'taskStatus': 'reported', 'previousStatus': 'open', 'stateEvent': 'xxxx:completion-reported', 'quote': '인용', 'requestQuote': '요청',
                'reportQuote': '보고', 'recordTitle': '녹취', 'recordedAt': '2026-11-10', 'counterpart': '상대', 'sourceId': 'src_1',
                'guessBasis': '근거', 'ownerGuess': '추정', 'archived': False,
                'autoBasis': {'quote': 'q', 'source': 's', 'at': 'a', 'reason': 'r', 'extra': 'x'},
                'candidates': [{'id': 'x'}], 'linkedSession': {'id': 'y'}, 'recordSummary': '요약', 'url': 'https://drive.google.com/x',
                'requestedBy': '라이언', 'flow': '라이언 → 민수', 'guessName': 'g', 'source': 'slack', 'status': 'open', 'title2': 'x'}
        original = {'actions': [task, 'bad'], 'completedActions': [{'id': 'b' * 24, 'taskStatus': 'done', 'quote': None, 'archived': 'yes'}],
                    'actionCount': 6, 'delegatedCount': 10, 'unassignedCount': 91, 'followupCount': 1, 'dueCount': True, 'autoDoneCount': 2,
                    'completedActionCount': 282, 'archivedCount': 273, 'syncedAt': 1794269917.5, 'driveError': '',
                    'chats': [{'id': 'private'}], 'sessions': [1], 'working': [1], 'attention': [1], 'decisions': [1]}
        result, urlopen = self.call('tasks', original)
        request = urlopen.call_args.args[0]
        self.assertEqual((request.full_url, request.get_header('Authorization'), request.get_header('X-woni-task-roles')),
                         ('http://127.0.0.1:18772/v1/state', 'Bearer test-credential', '1'))
        self.assertEqual(set(result), {'actions', 'completedActions', 'archivedActions', 'counts', 'syncedAt', 'error'})
        for key in ('candidates', 'linkedSession', 'recordSummary', 'url', 'guessName', 'source', 'status', 'title2'):
            self.assertNotIn(key, result['actions'][0])
        # 누가 누구에게 맡긴 일인지(Ryan One 1.46.0)는 보인다
        self.assertEqual((result['actions'][0]['requestedBy'], result['actions'][0]['flow']), ('라이언', '라이언 → 민수'))
        self.assertEqual(result['actions'][0]['autoBasis'], {'quote': 'q', 'source': 's', 'at': 'a', 'reason': 'r'})
        self.assertEqual(len(result['actions']), 1)
        self.assertEqual(result['actions'][0]['stateEvent'], 'xxxx:completion-reported')
        self.assertEqual(result['completedActions'], [{'id': 'b' * 24, 'taskStatus': 'done'}])  # a missing or malformed field is left out, not guessed
        self.assertEqual(result['archivedActions'], [])
        self.assertEqual(result['counts'], {'mine': 6, 'delegated': 10, 'unassigned': 91, 'followup': 1, 'due': 0,
                                            'autoDone': 2, 'completed': 282, 'archived': 273})
        self.assertEqual((result['syncedAt'], result['error']), (1794269917.5, ''))
        self.assertNotIn('private', json.dumps(result))
        with self.assertRaises(ValueError): woni_bridge.local_call(home=self.home, operation='tasks', query={'x': '1'})
        with self.assertRaises(ValueError): woni_bridge.local_call({'text': '안녕', 'requestId': 'request-123456'}, self.home, operation='tasks')

    def test_notes_and_note_reads_are_bounded_and_filtered(self):
        value = {'items': [{'id': 'n1', 'title': '노트', 'recordedAt': '11월 10일', 'preview': '미리보기', 'evidence': [{'text': 'x'}]}, 3],
                 'total': 586, 'query': '재입고', 'nextOffset': 40, 'syncedAt': 1, 'error': '', 'audio': {'sessionId': 'drive'}}
        result, urlopen = self.call('notes', value, {'q': '재입고', 'offset': '40'})
        self.assertEqual(urlopen.call_args.args[0].full_url, 'http://127.0.0.1:18772/v1/notes?q=%EC%9E%AC%EC%9E%85%EA%B3%A0&offset=40')
        self.assertEqual(result, {'items': [{'id': 'n1', 'title': '노트', 'recordedAt': '11월 10일', 'preview': '미리보기'}],
                                  'total': 586, 'nextOffset': 40, 'query': '재입고', 'error': ''})
        self.assertEqual(self.call('notes', {'items': [], 'total': 0, 'nextOffset': None}, {'offset': 0})[0]['nextOffset'], None)
        for bad in ({'q': 'x' * 301}, {'offset': '-1'}, {'offset': '1000001'}, {'offset': '1.5'}, {'offset': True}, {'q': 'a\nb'}, {'id': 'x'}, {'q': ['a']}):
            with self.assertRaises(ValueError, msg=bad): woni_bridge.local_call(home=self.home, operation='notes', query=bad)
        self.assertEqual(woni_bridge.local_call.__defaults__[2], 'state')
        note = {'id': 'slack-1', 'title': '노트', 'recordedAt': 'r', 'text': '본문', 'nextOffset': None, 'revision': 'rev',
                'url': 'https://drive.google.com/file/d/f/view', 'actions': [1], 'currentActions': [1], 'summary': {}, 'decisions': [], 'audio': {'a': 1}}
        result, urlopen = self.call('note', note, {'id': 'slack-1'})
        self.assertEqual(urlopen.call_args.args[0].full_url, 'http://127.0.0.1:18772/v1/note?id=slack-1')
        self.assertEqual(result, {'id': 'slack-1', 'title': '노트', 'recordedAt': 'r', 'text': '본문', 'nextOffset': None,
                                  'revision': 'rev', 'url': 'https://drive.google.com/file/d/f/view'})
        self.assertNotIn('url', self.call('note', {**note, 'url': 'javascript:alert(1)'}, {'id': 'a.b:c_d-1'})[0])
        for bad in ({}, {'id': ''}, {'id': '../x'}, {'id': 'a' * 201}, {'id': 'a b'}, {'id': 'a', 'q': 'x'}, {'id': 'a', 'offset': 'x'}, {'id': 'a\n'}):
            with self.assertRaises(ValueError, msg=bad): woni_bridge.local_call(home=self.home, operation='note', query=bad)

    def test_transcript_modes_validate_query_and_drop_audio(self):
        row = {'id': 'e1', 'kind': 'transcript', 'label': '전사', 'text': '글', 'start': 3.5, 'end': 9, 'speaker': 'A', 'position': 4,
               'transcriptDoubt': True, 'company': 'c', 'project': 'p', 'segmentId': 's', 'scopeBasis': 'b'}
        page = {'sourceId': 's1', 'text': '원문', 'truncated': False, 'offset': 0, 'nextOffset': None, 'revision': 'r', 'label': '전사 원문', 'audio': {'x': 1}}
        result, _ = self.call('transcript', page, {'id': 's1', 'offset': '100000'})
        self.assertEqual(result, {key: page[key] for key in page if key != 'audio'})
        passages = {'sourceId': 's1', 'passages': [row], 'total': 1, 'nextOffset': None, 'query': '', 'label': '전사 원문', 'revision': 'r', 'audio': {'x': 1}}
        result, urlopen = self.call('transcript', passages, {'id': 's1', 'format': 'passages', 'q': '재입고', 'offset': '100'})
        self.assertIn('format=passages', urlopen.call_args.args[0].full_url)
        self.assertEqual(result['passages'], [{key: row[key] for key in ('id', 'kind', 'label', 'text', 'start', 'end', 'speaker', 'position', 'transcriptDoubt')}])
        self.assertNotIn('audio', result)
        evidence = {**row, 'sourceId': 's1', 'revision': 'r', 'audio': {'x': 1}, 'context': [row, 'bad']}
        result, urlopen = self.call('transcript', evidence, {'id': 's1', 'evidenceId': 'e1', 'context': '2'})
        keys = {'id', 'kind', 'label', 'text', 'start', 'end', 'speaker', 'transcriptDoubt'}
        self.assertEqual(set(result), keys | {'sourceId', 'revision', 'context'})
        self.assertEqual([set(item) for item in result['context']], [keys])
        self.assertEqual(set(self.call('transcript', row, {'id': 's1', 'evidenceId': 'e1', 'context': '0'})[0]), keys)
        for bad in ({}, {'id': 's1', 'format': 'text'}, {'id': 's1', 'q': 'x'}, {'id': 's1', 'context': '1'}, {'id': 's1', 'format': 'passages', 'context': '1'},
                    {'id': 's1', 'evidenceId': 'e1', 'context': '3'}, {'id': 's1', 'evidenceId': 'e1', 'offset': '0'},
                    {'id': 's1', 'evidenceId': 'e1', 'q': 'x'}, {'id': 's1', 'evidenceId': 'e1', 'format': 'passages'},
                    {'id': 's1', 'evidenceId': '../e'}, {'id': 's1', 'evidenceId': 'e' * 101}, {'id': 's1', 'other': '1'}):
            with self.assertRaises(ValueError, msg=bad): woni_bridge.local_call(home=self.home, operation='transcript', query=bad)

    def test_state_passes_the_list_position_and_whether_earlier_chats_exist(self):
        value = {'chats': [{'id': 'c60', 'seq': 60, 'text': '질문', 'streamTitle': '흐름', 'tools': 3}, {'id': 'x', 'seq': '1'}, {'id': 'y', 'seq': True}],
                 'chatTotal': 61, 'chatsHasMore': True, 'activity': {}, 'actions': ['private']}
        result, urlopen = self.call('state', value)
        self.assertEqual(result['chats'], [{'id': 'c60', 'seq': 60, 'text': '질문', 'streamTitle': '흐름', 'attachments': []},
                                           {'id': 'x', 'attachments': []}, {'id': 'y', 'attachments': []}])
        self.assertEqual((result['chatTotal'], result['chatsHasMore']), (61, True))
        older = self.call('state', {'chats': [], 'chatTotal': -1, 'chatsHasMore': 'yes'})[0]
        self.assertNotIn('chatTotal', older); self.assertNotIn('chatsHasMore', older)

    def test_alert_notice_fields_pass_only_known_values_on_every_chat_and_search_path(self):
        # 2026-11-29 알림 유형 배지: notice·noticeState는 허용 목록, gideonTaskId는 작업 번호 형식만 통과하고 어긋나면 키째 버린다.
        good = {'notice': 'decision', 'noticeState': 'resolved', 'gideonTaskId': 'task-1.2_a:B'}
        alert = {'id': 'a1', 'kind': 'alert', 'answer': '결정이 필요해요.', **good}
        state = self.call('state', {'chats': [alert]})[0]['chats'][0]
        self.assertEqual(state, {**alert, 'attachments': []})
        for notice in ('decision', 'deployed', 'result', 'todo'):
            self.assertEqual(self.call('state', {'chats': [{'id': 'a', 'notice': notice}]})[0]['chats'][0]['notice'], notice)
        for state_value in ('open', 'resolved'):
            self.assertEqual(self.call('state', {'chats': [{'id': 'a', 'noticeState': state_value}]})[0]['chats'][0]['noticeState'], state_value)
        # 같은 정리 함수를 쓰는 다른 두 길(한 대화·앞 대화 읽기)과 검색 결과도 같다.
        self.assertEqual(self.call('chat', alert, {'id': 'a1'})[0]['notice'], 'decision')
        (self.woni / 'config.json').write_text(json.dumps({'token': 'write-credential', 'readToken': 'read-credential'}))
        self.assertEqual(self.call('chats', {'chats': [alert]}, {})[0]['chats'][0], {**alert, 'attachments': []})
        hit = {'id': 'a1', 'kind': 'alert', 'createdAt': 1.0, 'snippet': '…결정…', **good}
        self.assertEqual(self.call('chat-search', {'q': '결정', 'items': [hit]}, {'q': '결정'})[0]['items'], [hit])
        # 허용 밖 값은 세 키 모두 버리고, 어떤 모양이 와도 대화 목록 전체가 깨지지 않는다.
        not_text = (None, True, 0, 1.5, ['decision'], {'a': 1})
        not_listed = ('Decision', 'decision ', 'decision\n', '', 'unknown', 'constructor', '__proto__', *not_text)
        for value in not_listed:
            row = {'id': 'x', 'kind': 'alert', 'notice': value, 'noticeState': value}
            self.assertEqual(self.call('state', {'chats': [row]})[0]['chats'], [{'id': 'x', 'kind': 'alert', 'attachments': []}], repr(value))
            self.assertEqual(self.call('chat-search', {'q': 'x', 'items': [row]}, {'q': 'x'})[0]['items'], [{'id': 'x', 'kind': 'alert'}], repr(value))
        for value in (*not_text, ''):
            row = {'id': 'x', 'kind': 'alert', 'gideonTaskId': value}
            self.assertEqual(self.call('state', {'chats': [row]})[0]['chats'], [{'id': 'x', 'kind': 'alert', 'attachments': []}], repr(value))
            self.assertEqual(self.call('chat-search', {'q': 'x', 'items': [row]}, {'q': 'x'})[0]['items'], [{'id': 'x', 'kind': 'alert'}], repr(value))
        for bad_id in ('a/b', 'a b', 'a' * 65, 'task\n', '../task', 'task#1', '작업-1', ' task'):
            row = {'id': 'x', 'notice': 'result', 'gideonTaskId': bad_id}
            self.assertEqual(self.call('state', {'chats': [row]})[0]['chats'], [{'id': 'x', 'notice': 'result', 'attachments': []}], repr(bad_id))
        self.assertEqual(self.call('state', {'chats': [{'id': 'x', 'gideonTaskId': 'a' * 64}]})[0]['chats'][0]['gideonTaskId'], 'a' * 64)
        # 필드가 없는 옛 알림은 키도 없다(웹은 '알림'으로 보인다).
        self.assertEqual(self.call('state', {'chats': [{'id': 'old', 'kind': 'alert'}]})[0]['chats'], [{'id': 'old', 'kind': 'alert', 'attachments': []}])

    def test_archive_card_passes_only_the_shared_card_fields(self):
        card = {'title': '썸머홀릭 콘텐츠 색인', 'status': '확인 필요', 'summary': '직접 처리하고 있나요?',
                'draft': '맥북프로 상태를 먼저 확인해 줘.'}
        result = self.call('state', {'archiveFollowup': {**card, 'private': 'ignored', 'evidence': 'a' * 301}})[0]
        self.assertEqual(result['archiveFollowup'], card)
        self.assertNotIn('archiveFollowup', self.call('state', {'archiveFollowup': {'title': card['title']}})[0])

    def test_delegated_work_passes_known_fields_and_drops_malformed_rows(self):
        # 2026-11-30: 웹 '맡긴 일'도 앱(라이언원 1.60.26)과 같은 원본을 읽는다.
        row = {'id': 'w-1', 'title': '감시', 'status': 'running', 'work': 'log', 'result': '반영됨', 'reason': '계속',
               'recovery': '', 'nextCheckAt': 1796010000.5, 'updatedAt': 1796000000, 'decisionVersion': 0, 'readVersion': 0,
               'jobs': [{'title': '감시', 'status': 'done', 'secret': 'x'}], 'private': 'ignored'}
        decision = {**row, 'id': 'w-2', 'status': 'decision', 'decisionVersion': 3,
                    'decisionReplies': [{'label': '진행', 'draft': '진행해 줘', 'recommended': True, 'x': 1}, {'label': '', 'draft': 'x'}]}
        bad = [{'id': 'a/b', 'status': 'running'}, {'id': 'w-3', 'status': 'unknown'}, 'row']
        result = self.call('state', {'delegatedWork': {'items': [row, decision, *bad], 'unreadDecisions': 1}})[0]['delegatedWork']
        self.assertEqual([item['id'] for item in result['items']], ['w-1', 'w-2'])
        self.assertEqual(result['unreadDecisions'], 1)
        first = result['items'][0]
        self.assertNotIn('private', first)
        self.assertEqual(first['jobs'], [{'title': '감시', 'status': 'done'}])
        self.assertEqual(first['nextCheckAt'], 1796010000.5)
        self.assertNotIn('decisionReplies', first)
        self.assertEqual(result['items'][1]['decisionReplies'], [{'label': '진행', 'draft': '진행해 줘', 'detail': '', 'recommended': True}])
        self.assertEqual(self.call('state', {'delegatedWork': {'items': [{**row, 'work': 'a' * 701}]}})[0]['delegatedWork']['items'][0]['work'], '')
        self.assertNotIn('delegatedWork', self.call('state', {'delegatedWork': 'x'})[0])

    def test_reply_to_a_delegated_decision_carries_its_version(self):
        base = {'text': '진행해 줘', 'requestId': 'request-1234'}
        reply = {'id': 'w-2', 'part': 'question', 'decisionVersion': 3}
        self.assertEqual(woni_bridge.validate({**base, 'replyTo': reply})['replyTo'], reply)
        for bad in ({**reply, 'decisionVersion': 0}, {**reply, 'decisionVersion': '3'}, {**reply, 'decisionVersion': True}, {**reply, 'x': 1}):
            with self.assertRaises(ValueError):
                woni_bridge.validate({**base, 'replyTo': bad})

    def test_chat_history_reads_take_only_known_bounded_keys(self):
        # Ryan One 1.40.0: earlier chats, a stream from its start, a search and the stream list. Reads only, with the read token.
        (self.woni / 'config.json').write_text(json.dumps({'token': 'write-credential', 'readToken': 'read-credential'}))
        page = {'chats': [{'id': 'c1', 'seq': 1, 'text': '앞 질문', 'answer': '답', 'stream': 'fixture-flow', 'streamTitle': '합성 흐름',
                           'steps': [{'tool': 'x'}], 'reference': {'a': 1}}, 'bad'],
                'hasMore': True, 'total': 120, 'streamTitle': '합성 흐름', 'secret': 'x'}
        result, urlopen = self.call('chats', page, {'before': 'c2', 'stream': 'fixture-flow', 'limit': '200'})
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, 'http://127.0.0.1:18772/v1/chats?before=c2&stream=fixture-flow&limit=200&blocks=1')
        self.assertEqual(request.get_method(), 'GET')
        self.assertEqual(request.get_header('Authorization'), 'Bearer read-credential')
        self.assertEqual(result, {'chats': [{'id': 'c1', 'seq': 1, 'text': '앞 질문', 'answer': '답', 'stream': 'fixture-flow',
                                             'streamTitle': '합성 흐름', 'attachments': []}], 'hasMore': True, 'total': 120, 'streamTitle': '합성 흐름'})
        far = self.call('chats', {'chats': [], 'hasMore': True, 'total': 500, 'tooFar': True}, {'through': 'c-9', 'before': 'c-300'})[0]
        self.assertEqual(far, {'chats': [], 'hasMore': True, 'total': 500, 'tooFar': True})
        self.assertNotIn('tooFar', self.call('chats', {'chats': [], 'tooFar': 'yes'}, {})[0])
        search = {'q': '재고', 'items': [{'id': 'c1', 'seq': 1, 'kind': 'chat', 'status': 'complete', 'createdAt': 1.0, 'finishedAt': 2.0,
                                       'stream': 'fixture-flow', 'streamTitle': '합성 흐름', 'question': '재고 확인', 'snippet': '…재고 3개…', 'answer': '전체'}],
                  'total': 21, 'nextOffset': 20, 'streams': [{'id': 'fixture-flow', 'title': '재고 흐름', 'count': 4, 'lastAt': 3.0, 'x': 1}]}
        result, urlopen = self.call('chat-search', search, {'q': '재고', 'offset': '20', 'limit': '20'})
        self.assertEqual(urlopen.call_args.args[0].full_url, 'http://127.0.0.1:18772/v1/chat-search?q=%EC%9E%AC%EA%B3%A0&offset=20&limit=20')
        self.assertEqual(result['items'], [{key: value for key, value in search['items'][0].items() if key != 'answer'}])
        self.assertEqual((result['q'], result['total'], result['nextOffset']), ('재고', 21, 20))
        self.assertEqual(result['streams'], [{'id': 'fixture-flow', 'title': '재고 흐름', 'count': 4, 'lastAt': 3.0}])
        streams = {'items': [{'id': 'fixture-flow', 'title': '합성 흐름', 'count': 3, 'running': 1, 'unread': 2, 'lastAt': 5.0, 'lastId': 'c3',
                              'lastText': '마지막 질문', 'lastAnswer': '마지막 답', 'lastStatus': 'running', 'brief': '비공개'}], 'total': 1, 'readThrough': 4}
        result, urlopen = self.call('streams', streams)
        self.assertEqual(urlopen.call_args.args[0].full_url, 'http://127.0.0.1:18772/v1/streams')
        self.assertEqual(result, {'items': [{key: value for key, value in streams['items'][0].items() if key != 'brief'}], 'total': 1})
        refused = {'chats': [{'before': '../c'}, {'through': 'a b'}, {'before': 'c' * 101}, {'stream': 'Upper'}, {'stream': 'a' * 41},
                             {'stream': 'a/b'}, {'limit': '0'}, {'limit': '201'}, {'limit': '1.5'}, {'limit': True}, {'offset': '0'},
                             {'q': 'x'}, {'id': 'c1'}, {'before': ['c1']}],
                   'chat-search': [{}, {'q': ''}, {'q': '   '}, {'q': 'x' * 101}, {'q': 'a\nb'}, {'q': 'a', 'limit': '51'},
                                   {'q': 'a', 'limit': '0'}, {'q': 'a', 'offset': '-1'}, {'q': 'a', 'stream': 's'}],
                   'streams': [{'q': 'a'}, {'offset': '0'}]}
        for operation, cases in refused.items():
            for bad in cases:
                with self.assertRaises(ValueError, msg=(operation, bad)):
                    woni_bridge.local_call(home=self.home, operation=operation, query=bad)
        for operation in refused:
            with self.assertRaises(ValueError):  # history reads are never writes
                woni_bridge.local_call({'text': 'x', 'requestId': 'request-123456'}, self.home, operation=operation)
        with self.assertRaises(RuntimeError):  # an answer that is not an object is no page
            self.call('streams', ['not', 'a', 'page'])
        with self.assertRaises(ValueError) as caught:  # Woni's own refusal (409) keeps its message
            self.call('chats', {'error': '대화를 찾지 못했어요'}, {'before': 'gone'}, status=409)
        self.assertEqual(str(caught.exception), '대화를 찾지 못했어요')

    def test_unavailable_slack_transcript_keeps_the_server_message(self):
        with self.assertRaises(ValueError) as caught:
            self.call('transcript', {'error': '원문 전사 파일이 없어요'}, {'id': 'slack-1'}, status=409)
        self.assertEqual(str(caught.exception), '원문 전사 파일이 없어요')

    def test_task_status_is_a_narrow_token_write_and_reply_is_filtered(self):
        data = {'actionId': 'a' * 24, 'status': 'done', 'expectedEvent': '', 'requestId': 'request-123456'}
        config = json.loads((self.woni / 'config.json').read_text())
        (self.woni / 'config.json').write_text(json.dumps({**config, 'readToken': 'read-only-credential'}))
        reply = {'actionId': 'a' * 24, 'taskStatus': 'done', 'stateEvent': 'woni:request-123456', 'result': 'saved', 'owner': {'kind': 'mine'}}
        result, urlopen = self.call('task-status', reply, data=data)
        request = urlopen.call_args.args[0]
        self.assertEqual((request.full_url, json.loads(request.data), request.get_header('X-woni'), request.get_header('Authorization')),
                         ('http://127.0.0.1:18772/v1/task-status', data, '1', 'Bearer test-credential'))
        self.assertEqual(result, {key: reply[key] for key in ('actionId', 'taskStatus', 'stateEvent', 'result')})
        # Reads use the read-only credential when there is one.
        self.assertEqual(self.call('notes', {'items': []})[1].call_args.args[0].get_header('Authorization'), 'Bearer read-only-credential')
        self.assertEqual(self.call('tasks', {})[1].call_args.args[0].get_header('Authorization'), 'Bearer read-only-credential')
        for status in ('open', 'reported'):
            self.call('task-status', reply, data={**data, 'status': status, 'expectedEvent': 'xxxx:completion-reported'})
        invalid = ({'status': 'paused'}, {'status': None}, {'actionId': '../x'}, {'actionId': ''}, {'actionId': 'a' * 101}, {'expectedEvent': 'x' * 301},
                   {'expectedEvent': 'a\nb'}, {'expectedEvent': None}, {'requestId': 'short'}, {'requestId': 'bad id 123456'}, {'requestId': 'a' * 101},
                   {'extra': 1})
        for change in invalid:
            with self.assertRaises(ValueError, msg=change): woni_bridge.local_call({**data, **change}, self.home, operation='task-status')
        with self.assertRaises(ValueError): woni_bridge.local_call({key: data[key] for key in ('actionId', 'status', 'requestId')}, self.home, operation='task-status')
        with self.assertRaises(ValueError): woni_bridge.local_call(home=self.home, operation='task-status')
        with self.assertRaises(ValueError): woni_bridge.local_call(data, self.home, operation='notes')
        with self.assertRaises(ValueError): woni_bridge.local_call(data, self.home, operation='task-status', query={'x': '1'})

    def test_task_status_conflict_is_a_refusal_but_unknown_outcomes_are_not(self):
        data = {'actionId': 'a' * 24, 'status': 'done', 'expectedEvent': '', 'requestId': 'request-123456'}
        with self.assertRaises(ValueError) as caught:
            self.call('task-status', {'error': '다른 곳에서 할 일 상태가 바뀌었어요. 새로고침 후 다시 선택해 주세요'}, data=data, status=409)
        self.assertIn('다른 곳에서', str(caught.exception))
        with self.assertRaises(RuntimeError): self.call('task-status', {'error': '처리 결과를 확인하지 못했어요'}, data=data, status=503)
        with self.assertRaises(RuntimeError): self.call('task-status', {'actionId': 'a' * 24}, data=data)
        with self.assertRaises(RuntimeError): self.call('task-status', {**{'actionId': 'a', 'taskStatus': 'done', 'stateEvent': ''}, 'result': 'maybe'}, data=data)
        with self.assertRaises(RuntimeError): self.call('task-status', ['x'], data=data)
        with patch.object(woni_bridge, 'urlopen', side_effect=woni_bridge.URLError('down')):
            with self.assertRaises(RuntimeError): woni_bridge.local_call(data, self.home, operation='task-status')

    def test_new_operations_work_through_a_remote_host(self):
        config = self.home / 'woni.json'
        config.write_text(json.dumps({'host': 'remote'})); config.chmod(0o600)
        bridge = woni_bridge.WoniBridge([{'name': 'remote', 'host': 'example.invalid'}], config, self.home)
        data = {'actionId': 'a' * 24, 'status': 'open', 'expectedEvent': '', 'requestId': 'request-123456'}
        seen = []
        def run(command, **kwargs):
            seen.append(kwargs['input'].decode())
            return SimpleNamespace(returncode=0, stdout=json.dumps(self.remote_reply).encode())
        with patch('server.collector_command', return_value=['ssh', 'x']), patch.object(woni_bridge.subprocess, 'run', side_effect=run):
            self.remote_reply = {'items': [], 'total': 0, 'nextOffset': None, 'query': '', 'error': ''}
            self.assertEqual(bridge.call(operation='notes', query={'q': 'a'})['total'], 0)
            self.assertTrue(seen[0].startswith("REMOTE_REQUEST = None\nREMOTE_OPERATION = 'notes'\nREMOTE_QUERY = {'q': 'a'}\n"))
            self.remote_reply = {'actionId': 'a', 'taskStatus': 'open', 'stateEvent': 'e', 'result': 'saved'}
            self.assertEqual(bridge.call(data, operation='task-status')['result'], 'saved')
            self.assertIn("REMOTE_REQUEST = " + ascii(data) + "\nREMOTE_OPERATION = 'task-status'", seen[1])
            self.remote_reply = {'failed': True, 'error': '다른 곳에서 바뀌었어요'}
            with self.assertRaises(ValueError): bridge.call(data, operation='task-status')
            self.remote_reply = {'failed': True, 'error': woni_bridge.CONNECT_ERROR, 'unknown': True}
            with self.assertRaises(RuntimeError): bridge.call(data, operation='task-status')
            with self.assertRaises(ValueError): bridge.call(operation='notes', query={'q': 'a'})  # a refusal stays a refusal
            with self.assertRaises(ValueError): bridge.call({**data, 'status': 'gone'}, operation='task-status')
        self.assertEqual(len(seen), 5)

    def test_remote_chat_send_keeps_the_unknown_marker_from_the_remote_program(self):
        config = self.home / 'woni.json'
        config.write_text(json.dumps({'host': 'worker'})); config.chmod(0o600)
        bridge = woni_bridge.WoniBridge([{'name': 'worker'}], config, self.home)
        data = {'text': '월요일로 정해 줘', 'requestId': 'request-123456'}
        message = '결정 내용이 바뀌었어요. 맡긴 일에서 다시 열어 주세요'
        refused = SimpleNamespace(returncode=0, stdout=json.dumps({'failed': True, 'error': message}).encode())
        unknown = SimpleNamespace(returncode=0, stdout=json.dumps({'failed': True, 'unknown': True}).encode())
        with patch('server.collector_command', return_value=['ssh', 'x']), patch.object(woni_bridge.subprocess, 'run', side_effect=[refused, unknown]):
            with self.assertRaises(ValueError) as caught:
                bridge.call(data)
            self.assertEqual(str(caught.exception), message)
            with self.assertRaises(RuntimeError):
                bridge.call(data)

    def test_remote_program_runs_the_new_checks_and_reports_unknown_outcomes(self):
        # The program sent over SSH is this file plus the request. Run it the way the remote host does,
        # against a synthetic server on a free port (never the real Woni server).
        answers = {}
        class Handler(http.server.BaseHTTPRequestHandler):
            def reply(self):
                status, value = answers['next']
                data = json.dumps(value).encode()
                self.send_response(status); self.send_header('Content-Length', str(len(data))); self.end_headers(); self.wfile.write(data)
            def do_GET(self):
                self.reply()
            def do_POST(self):
                self.rfile.read(int(self.headers['Content-Length'])); self.reply()
            def log_message(self, *args):
                pass
        httpd = http.server.HTTPServer(('127.0.0.1', 0), Handler)
        worker = threading.Thread(target=httpd.serve_forever, daemon=True); worker.start()
        source = Path(woni_bridge.__file__).read_text()
        self.assertEqual(source.count('http://127.0.0.1:18772/v1/'), 2)
        source = source.replace('http://127.0.0.1:18772/v1/', 'http://127.0.0.1:%d/v1/' % httpd.server_port)
        def remote(operation, query, data=None, status=200, value=None):
            answers['next'] = (status, value or {})
            program = ("REMOTE_REQUEST = " + ascii(data) + "\nREMOTE_OPERATION = " + ascii(operation) + "\nREMOTE_QUERY = " + ascii(query) + "\n" + source)
            done = woni_bridge.subprocess.run([sys.executable, '-I', '-c', program], capture_output=True, timeout=20, env={'HOME': str(self.home)})
            return json.loads(done.stdout)
        data = {'actionId': 'a' * 24, 'status': 'done', 'expectedEvent': '', 'requestId': 'request-123456'}
        try:
            self.assertEqual(remote('note', {'id': '../x'}), {'failed': True, 'error': '기록을 다시 선택해 주세요.'})
            self.assertEqual(remote('tasks', None, value={'actionCount': 2, 'driveError': '동기화 중'})['error'], '동기화 중')
            self.assertNotIn('failed', remote('tasks', None, value={'actionCount': 2, 'driveError': '동기화 중'}))
            refused = remote('task-status', None, data, 409, {'error': '다른 곳에서 바뀌었어요'})
            self.assertEqual(refused, {'failed': True, 'error': '다른 곳에서 바뀌었어요'})
            unknown = remote('task-status', None, data, 503, {'error': '처리 결과를 확인하지 못했어요'})
            self.assertEqual((unknown['failed'], unknown['unknown']), (True, True))
            chat = {'text': '월요일로 정해 줘', 'requestId': 'request-123456'}
            chat_error = '결정 내용이 바뀌었어요. 맡긴 일에서 다시 열어 주세요'
            self.assertEqual(remote('state', None, chat, 400, {'error': chat_error}), {'failed': True, 'error': chat_error})
            self.assertEqual(remote('state', None, chat, 503, {'error': '처리 결과를 확인하지 못했어요'}),
                             {'failed': True, 'error': woni_bridge.CONNECT_ERROR, 'unknown': True})
            saved = {'actionId': 'a' * 24, 'taskStatus': 'done', 'stateEvent': 'woni:x', 'result': 'saved', 'owner': None}
            self.assertEqual(remote('task-status', None, data, 200, saved), {key: saved[key] for key in saved if key != 'owner'})
            self.assertEqual(remote('chats', {'stream': '../x'}), {'failed': True, 'error': '작업 흐름을 다시 선택해 주세요.'})
            page = remote('chats', {'stream': 'fixture-flow', 'limit': '200'}, value={'chats': [{'id': 'c1', 'seq': 4}], 'hasMore': False, 'total': 1})
            self.assertEqual(page, {'chats': [{'id': 'c1', 'seq': 4, 'attachments': []}], 'hasMore': False, 'total': 1})
            self.assertEqual(remote('chat-search', {'q': 'a', 'limit': '20'}, value={'q': 'a', 'items': [], 'total': 0})['total'], 0)
            self.assertEqual(remote('streams', {}, value={'items': [], 'total': 0}), {'items': [], 'total': 0})
        finally:
            httpd.shutdown(); worker.join(); httpd.server_close()

    def test_upload_streams_selected_bytes_with_metadata_and_checks_response(self):
        config = self.home / 'woni.json'
        config.write_text(json.dumps({'host': 'air'})); config.chmod(0o600)
        bridge = woni_bridge.WoniBridge([{'name': 'air', 'local': True}], config, self.home)
        def run(command, **kwargs):
            body = kwargs['stdin']
            metadata = json.loads(body.readline())
            self.assertEqual(metadata, {'size': 5, 'name': '한글.txt', 'mime': 'text/plain'})
            self.assertEqual(body.read(), b'hello')
            self.assertNotIn('한글.txt', str(command))
            return SimpleNamespace(returncode=0, stdout=json.dumps({'attachment': {
                'id': '20261106-012345abcdef', 'name': '한글.txt', 'size': 5, 'mime': 'text/plain', 'path': '/private'}}).encode())
        with patch.object(woni_bridge.subprocess, 'run', side_effect=run):
            result = bridge.upload(io.BytesIO(b'hello'), 5, '한글.txt', 'text/plain')
        self.assertEqual(result['attachment']['id'], '20261106-012345abcdef')
        self.assertNotIn('path', result['attachment'])
        with self.assertRaises(ValueError):
            bridge.upload(io.BytesIO(b'bad'), 4, 'x', 'text/plain')
        with self.assertRaises(ValueError):
            bridge.upload(io.BytesIO(b'x'), woni_bridge.MAX_FILE + 1, 'x', 'text/plain')

    def test_upload_round_trip_through_real_local_http_with_synthetic_server(self):
        observed = {}
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                observed.update(path=self.path, headers=dict(self.headers), body=self.rfile.read(int(self.headers['Content-Length'])))
                data = json.dumps({'id': '20261106-012345abcdef', 'name': 'fixture.txt', 'size': 5, 'mime': 'text/plain'}).encode()
                self.send_response(200); self.send_header('Content-Length', str(len(data))); self.end_headers(); self.wfile.write(data)
            def log_message(self, *args):
                pass
        httpd = http.server.HTTPServer(('127.0.0.1', 0), Handler)
        worker = threading.Thread(target=httpd.serve_forever, daemon=True); worker.start()
        config = self.home / 'woni.json'
        config.write_text(json.dumps({'host': 'air'})); config.chmod(0o600)
        bridge = woni_bridge.WoniBridge([{'name': 'air', 'local': True}], config, self.home)
        program = woni_bridge.UPLOAD_PROGRAM.replace("'127.0.0.1',18772", "'127.0.0.1'," + str(httpd.server_port))
        try:
            with patch.dict(os.environ, {'HOME': str(self.home)}), patch.object(woni_bridge, 'UPLOAD_PROGRAM', program):
                result = bridge.upload(io.BytesIO(b'hello'), 5, 'fixture.txt', 'text/plain')
        finally:
            httpd.shutdown(); worker.join(); httpd.server_close()
        self.assertEqual(observed['path'], '/v1/attachment')
        self.assertEqual(observed['body'], b'hello')
        self.assertEqual(observed['headers']['Authorization'], 'Bearer test-credential')
        self.assertEqual(result['attachment']['name'], 'fixture.txt')

    def test_explicit_private_host_setting_required(self):
        config = self.home / 'woni.json'
        bridge = woni_bridge.WoniBridge([{'name': 'air', 'local': True}], config, self.home)
        self.assertEqual(bridge.call(), {'enabled': False})
        config.write_text(json.dumps({'host': 'air'}))
        config.chmod(0o644)
        with self.assertRaises(ValueError):
            bridge.host()
        config.chmod(0o600)
        self.assertEqual(bridge.host()['name'], 'air')
        config.write_text(json.dumps({'host': 'other'}))
        with self.assertRaises(ValueError):
            bridge.host()



TABLE = {'id': 'wb1', 'type': 'table', 'v': 1, 'fallback': '합성 표', 'columns': [{'key': 'n', 'label': '수'}], 'rows': [{'n': 1}]}


class WoniBlocksBridgeTest(unittest.TestCase):
    """원이 답의 공통 블록: 조회는 blocks=1로 받아 보드 쪽 스키마 검증을 통과한 것만, 조작은 원이 형식으로 좁게."""
    setUp = WoniBridgeTest.setUp
    tearDown = WoniBridgeTest.tearDown
    call = WoniBridgeTest.call

    def test_mixed_versions_only_fall_back_for_the_unknown_card(self):
        from woni_bridge import checked_blocks
        other = dict(id="z", type="future", v=1, fallback="대체 글", actions=[{"id": "submit"}])
        view = checked_blocks(dict(body="본문", blocks=[TABLE, other]), "chat")
        self.assertEqual(view["blocks"][0], TABLE)
        self.assertEqual(view["blocks"][1], dict(id="z", type="fallback", v=2, fallback="대체 글"))
        self.assertNotIn("block", checked_blocks(dict(block=other), "action", dict(block_id="z")))

    def test_reads_ask_for_blocks_and_keep_only_valid_ones(self):
        rich = {'id': 'c1', 'answer': '답\n\n합성 표', 'body': '답', 'blocks': [TABLE], 'status': 'complete', 'hidden': 'x'}
        broken = {'id': 'c2', 'answer': '답2', 'body': '답2', 'blocks': [{'id': 'z', 'type': 'table'}], 'status': 'complete'}
        no_body = {'id': 'c3', 'answer': '답3', 'blocks': [TABLE]}
        result, urlopen = self.call('chat', rich, {'id': 'c1'})
        self.assertEqual(urlopen.call_args.args[0].full_url, 'http://127.0.0.1:18772/v1/chat?id=c1&blocks=1')
        self.assertEqual((result['body'], result['blocks']), ('답', [TABLE]))
        self.assertNotIn('hidden', result)
        with self.assertRaises(ValueError):
            woni_bridge.local_call(home=self.home, operation='chat', query={'id': 'c1', 'blocks': '1'})  # 화면이 정하지 않는다
        state = self.call('state', {'chats': [rich, broken, no_body]})[0]
        self.assertNotIn('body', state['chats'][2])  # body 없는 블록은 원격에서도 싣지 않는다
        checked = woni_bridge.checked_blocks(state, 'state')
        self.assertEqual([('blocks' in c, 'body' in c) for c in checked['chats']], [(True, True), (False, False), (False, False)])
        self.assertEqual(checked['chats'][1]['answer'], '답2')  # 블록이 빠져도 완전한 답은 남는다
        page = woni_bridge.checked_blocks({'chats': [dict(broken)], 'hasMore': False}, 'chats')
        self.assertNotIn('blocks', page['chats'][0])
        self.assertNotIn('blocks', woni_bridge.checked_blocks(dict(broken), 'chat'))

    def test_action_is_a_narrow_write_and_keeps_refusals_apart_from_unknown_outcomes(self):
        data = {'request_id': 'fixture-act-1', 'chat_id': 'fixture-ask', 'block_id': 'wb1', 'action': 'submit', 'values': {'selected': ['a']}}
        reply = {'ok': True, 'duplicate': False, 'chatId': 'fixture-ask', 'requestId': 'fixture-act-1', 'state': 'queued',
                 'block': {**TABLE}, 'extra': 'x'}
        result, urlopen = self.call('action', reply, data=data)
        request = urlopen.call_args.args[0]
        self.assertEqual((request.full_url, json.loads(request.data), request.get_header('X-woni'), request.get_header('Authorization')),
                         ('http://127.0.0.1:18772/v1/actions', data, '1', 'Bearer test-credential'))
        self.assertEqual(result, {k: v for k, v in reply.items() if k != 'extra'})
        for bad in ({**data, 'request_id': 'short'}, {**data, 'chat_id': '../x'}, {**data, 'block_id': 'x' * 41},
                    {**data, 'action': 'Submit'}, {**data, 'values': []}, {**data, 'other': 1},
                    {k: v for k, v in data.items() if k != 'block_id'}, {**data, 'values': {'t': 'x' * 20001}}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                woni_bridge.validate_action(bad)
        # 원이가 받지 않았다고 확정한 거절(없는 블록·닫힌 블록·틀린 값·대기 초과)은 ValueError(화면 400)다.
        for status in (400, 404, 409):
            with self.subTest(status=status), self.assertRaises(ValueError) as caught:
                self.call('action', {'error': '이미 답한 블록이에요', 'code': 'BLOCK_CLOSED'}, data=data, status=status)
            self.assertEqual(str(caught.exception), '이미 답한 블록이에요')
        # 접수됐을 수 있는 실패는 RuntimeError(화면 409, 같은 request_id로만 다시 보낸다).
        for status, body in ((503, {'error': '처리 결과를 확인하지 못했어요'}), (408, {'error': '지연'}), (429, {'error': '많음'}), (400, {})):
            with self.subTest(status=status), self.assertRaises(RuntimeError):
                self.call('action', body, data=data, status=status)
        for odd in ({'ok': 'yes'}, {'ok': True, 'chatId': 'other'}, {'ok': True, 'requestId': 'fixture-act-2'}, ['x']):
            with self.subTest(odd=odd), self.assertRaises(RuntimeError):
                self.call('action', odd, data=data)
        # 보드 쪽에서는 누른 그 블록이고 스키마를 통과할 때만 블록을 돌려준다.
        self.assertIn('block', woni_bridge.checked_blocks(dict(result), 'action', data))
        self.assertNotIn('block', woni_bridge.checked_blocks({**result, 'block': {**TABLE, 'id': 'wb2'}}, 'action', data))
        self.assertNotIn('block', woni_bridge.checked_blocks({**result, 'block': {'id': 'wb1'}}, 'action', data))

    def test_remote_action_keeps_the_unknown_marker(self):
        config = self.home / 'woni.json'
        config.write_text(json.dumps({'host': 'worker'})); config.chmod(0o600)
        bridge = woni_bridge.WoniBridge([{'name': 'worker'}], config, self.home)
        data = {'request_id': 'fixture-act-1', 'chat_id': 'fixture-ask', 'block_id': 'wb1', 'action': 'submit'}
        replies = [{'failed': True, 'error': '이미 답한 블록이에요'}, {'failed': True, 'unknown': True},
                   {'ok': True, 'duplicate': True, 'chatId': 'fixture-ask', 'requestId': 'fixture-act-1', 'state': 'queued',
                    'block': {'id': 'wb1', 'type': 'table'}}]
        outputs = [SimpleNamespace(returncode=0, stdout=json.dumps(value).encode()) for value in replies]
        with patch('server.collector_command', return_value=['ssh', 'x']), patch.object(woni_bridge.subprocess, 'run', side_effect=outputs) as run:
            with self.assertRaises(ValueError):
                bridge.call(data, operation='action')
            with self.assertRaises(RuntimeError):
                bridge.call(data, operation='action')
            self.assertNotIn('block', bridge.call(data, operation='action'))  # 스키마를 통과하지 못한 블록은 보드가 뺀다
        self.assertIn("REMOTE_OPERATION = 'action'", run.call_args.kwargs['input'].decode())

    # ── 개발 진행·판단 확인함(라이언원 1.60.54 WoniProgress.kt·JudgmentScreen.kt와 같은 원이 서버 원본). 값은 모두 합성이다.
    PROGRESS = {'progress': {
        'at': 1796800000.5, 'counts': {'decision': 1, 'working': 1, 'stalled': 1, 'done': 3, 'failed': 0, 'extra': 9},
        'recent': {'done': 3, 'findings': 1, 'cancelled': 0, 'failed': 0},
        'decisions': [{'id': 'task-a', 'title': '합성 결정', 'reason': '고를 것', 'since': 1796790000.0, 'secret': 'x'}],
        'working': [{'id': 'task-b', 'title': '합성 작업', 'reason': '', 'last_progress_at': 1796799000.0, 'deadline': '오늘',
                     'eta': {'label': '보통 작업', 'samples': 20, 'median_minutes': 30, 'p25_minutes': 15, 'p75_minutes': 50,
                             'started_at': 1796799000.0, 'at': 1796800800.0}},
                    {'id': 'task-c', 'title': '표본 없음', 'eta': {'label': '작은 작업', 'samples': 2}}, {'id': '../bad', 'title': 'x'}],
        'stalled': [{'id': 'task-d', 'title': '합성 멈춤', 'reason': '확인 중', 'last_progress_at': 1796700000.0}],
        'typical': {'small': {}}, 'stall_after_seconds': 10800}}
    CARD = {'id': 'a' * 32, 'text': '합성 판단', 'company': '합성회사', 'day': '2026-12-09', 'oldestDay': '2026-12-01', 'size': 2,
            'memberIds': ['a' * 32, 'b' * 32], 'evidence': {'source': 'summary', 'sourceId': 'note-1', 'evidenceId': 'e' * 32, 'revision': 'r',
                                                           'at': 1796700000.0, 'quote': '합성 근거', 'sourceUrl': 'http://not-https'}}
    PROPOSAL = {'id': '0f0f0f0f-1234-4abc-8def-0123456789ab', 'text': '합성 원칙', 'reason': '합성 이유', 'misses': 2, 'at': 1796700000.0,
                'replay': {'n': 6, 'before': 3, 'after': 5}, 'smallSample': True}
    QUEUE = {'day': '2026-12-09', 'total': 4, 'cards': [CARD], 'pastTotal': 9, 'companies': ['합성회사', '개인', 'bad\n'],
             'recent': {'total': 4, 'companyCounts': {'합성회사': 3, '개인': 1, '': 5}, 'newYesterday': 1},
             'principleProposals': [PROPOSAL, {**PROPOSAL, 'id': 'not-a-uuid'}, {**PROPOSAL, 'replay': {'n': 0, 'before': 0, 'after': 0}}]}

    def test_progress_passes_only_known_fields_and_rows(self):
        result, urlopen = self.call('progress', self.PROGRESS)
        self.assertEqual(urlopen.call_args.args[0].full_url, 'http://127.0.0.1:18772/v1/progress')
        self.assertIsNone(urlopen.call_args.args[0].data)
        view = result['progress']
        self.assertEqual(view['counts'], {'decision': 1, 'working': 1, 'stalled': 1, 'done': 3, 'failed': 0})
        self.assertEqual(view['decisions'], [{'id': 'task-a', 'title': '합성 결정', 'reason': '고를 것', 'since': 1796790000.0}])
        self.assertEqual([row['id'] for row in view['working']], ['task-b', 'task-c'])
        self.assertEqual(view['working'][0]['eta']['at'], 1796800800.0)
        self.assertEqual(view['working'][0]['deadline'], '오늘')
        self.assertNotIn('eta', view['working'][1])  # 표본이 모자란 등급은 예상 끝을 내지 않는다
        self.assertEqual(set(view), {'at', 'counts', 'recent', 'decisions', 'working', 'stalled'})
        # 끝남·실패를 못 읽은 서버(recent None)는 None 그대로: 화면은 '–'로 보여 준다.
        unread, _ = self.call('progress', {'progress': {'counts': {'decision': 0, 'done': None, 'failed': None}, 'recent': None}})
        self.assertEqual((unread['progress']['counts']['done'], unread['progress']['recent']), (None, None))
        with self.assertRaises(ValueError):
            self.call('progress', {}, query={'x': '1'})
        with self.assertRaises(RuntimeError):
            self.call('progress', {'nothing': True})
        with self.assertRaises(ValueError) as caught:
            self.call('progress', {'error': '기디언의 최신 상태를 읽지 못했어요.'}, status=503)
        self.assertEqual(str(caught.exception), '기디언의 최신 상태를 읽지 못했어요.')
        with self.assertRaises(ValueError):
            woni_bridge.local_call({'x': 1}, self.home, operation='progress')

    def test_judgment_queue_read_checks_query_and_cleans_cards_and_proposals(self):
        query = {'grouped': '1', 'bucket': 'past', 'company': '합성회사', 'days': '30', 'offset': 0, 'limit': '1'}
        result, urlopen = self.call('judgment-queue', self.QUEUE, query=query)
        self.assertEqual(urlopen.call_args.args[0].full_url, 'http://127.0.0.1:18772/v1/judgment-queue?grouped=1&bucket=past&'
                         'company=%ED%95%A9%EC%84%B1%ED%9A%8C%EC%82%AC&days=30&offset=0&limit=1')
        card = result['cards'][0]
        self.assertEqual(card['memberIds'], ['a' * 32, 'b' * 32])
        self.assertEqual(card['evidence'], {'source': 'summary', 'sourceId': 'note-1', 'evidenceId': 'e' * 32, 'quote': '합성 근거', 'at': 1796700000.0})
        self.assertEqual(result['recent'], {'total': 4, 'newYesterday': 1, 'companyCounts': {'합성회사': 3, '개인': 1}})
        self.assertEqual(result['companies'], ['합성회사', '개인'])
        self.assertEqual(result['principleProposals'], [{**self.PROPOSAL}])
        self.assertEqual((result['day'], result['total'], result['pastTotal']), ('2026-12-09', 4, 9))
        # 묶음 목록이 어긋난 카드는 보여 주지 않는다(한 번 눌러 일부만 바뀌지 않게).
        for broken in ({**self.CARD, 'size': 3}, {**self.CARD, 'memberIds': ['b' * 32, 'c' * 32]}, {**self.CARD, 'id': 'x' * 32},
                       {**self.CARD, 'day': '12/09'}, {**self.CARD, 'memberIds': ['a' * 32, 'a' * 32]}):
            with self.subTest(broken=broken):
                self.assertEqual(self.call('judgment-queue', {**self.QUEUE, 'cards': [broken]})[0]['cards'], [])
        link = self.call('judgment-queue', {**self.QUEUE, 'cards': [{**self.CARD, 'evidence': {**self.CARD['evidence'], 'source': 'slack',
                                                                                                    'sourceUrl': 'https://example.invalid/x'}}]})[0]
        self.assertEqual(link['cards'][0]['evidence']['sourceUrl'], 'https://example.invalid/x')
        for bad in ({'bucket': 'all'}, {'days': '-1'}, {'days': '3651'}, {'limit': '31'}, {'limit': '1.5'}, {'offset': '9' * 8},
                    {'grouped': 'yes'}, {'company': 'a\nb'}, {'company': 'x' * 41}, {'q': 'a'}, {'days': True}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.call('judgment-queue', {}, query=bad)
        self.assertEqual(self.call('judgment-queue', {}, query={'grouped': '1', 'limit': 0, 'company': ''})[0]['cards'], [])

    def test_judgment_writes_send_exact_bodies_and_check_the_reply(self):
        snooze = {'day': '2026-12-09', 'id': 'a' * 32}
        result, urlopen = self.call('judgment-queue', {'day': '2026-12-09', 'snoozed': 1, 'extra': 1}, data=snooze)
        request = urlopen.call_args.args[0]
        self.assertEqual((request.full_url, json.loads(request.data), request.get_header('X-woni'), request.get_header('Authorization')),
                         ('http://127.0.0.1:18772/v1/judgment-queue', snooze, '1', 'Bearer test-credential'))
        self.assertEqual(result, {'day': '2026-12-09', 'snoozed': 1})
        correction = {'requestId': 'fixture-request-1', 'id': 'a' * 32, 'change': 'correct', 'text': '고친 판단\n둘째 줄'}
        result, urlopen = self.call('learned-memory', {'item': {'id': 'c' * 32, 'replaces': 'a' * 32, 'text': '원문'}, 'vault': {'x': 1}}, data=correction)
        self.assertEqual((urlopen.call_args.args[0].full_url, json.loads(urlopen.call_args.args[0].data)),
                         ('http://127.0.0.1:18772/v1/learned-memory', correction))
        self.assertEqual(result, {'id': 'a' * 32, 'saved': True})
        decision = {'id': self.PROPOSAL['id'], 'approved': True}
        result, urlopen = self.call('principle-proposal', {'id': self.PROPOSAL['id'], 'status': 'approved'}, data=decision)
        self.assertEqual((urlopen.call_args.args[0].full_url, json.loads(urlopen.call_args.args[0].data)),
                         ('http://127.0.0.1:18772/v1/principle-proposal', decision))
        self.assertEqual(result, {'id': self.PROPOSAL['id'], 'status': 'approved'})
        # 다른 요청의 답이거나 읽을 수 없는 답은 저장 여부를 모르는 것(RuntimeError, 화면 409)이다.
        for operation, data, odd in (('judgment-queue', snooze, {'day': '2026-12-10', 'snoozed': 1}), ('judgment-queue', snooze, {'day': '2026-12-09', 'snoozed': True}),
                                     ('learned-memory', correction, {'item': {'replaces': 'b' * 32}}), ('learned-memory', correction, ['x']),
                                     ('principle-proposal', decision, {'id': 'other', 'status': 'approved'}),
                                     ('principle-proposal', decision, {'id': self.PROPOSAL['id'], 'status': 'pending'})):
            with self.subTest(operation=operation, odd=odd), self.assertRaises(RuntimeError):
                self.call(operation, odd, data=data)
        # 원이가 거절한 것(409·400 + 이유)은 ValueError(화면 400), 5xx·408·429·이유 없음은 결과 불명.
        for operation, data in (('judgment-queue', snooze), ('learned-memory', correction), ('principle-proposal', decision)):
            for status in (400, 409):
                with self.subTest(operation=operation, status=status), self.assertRaises(ValueError) as caught:
                    self.call(operation, {'error': '판단 카드가 바뀌었어요. 다시 확인해 주세요'}, data=data, status=status)
                self.assertEqual(str(caught.exception), '판단 카드가 바뀌었어요. 다시 확인해 주세요')
            for status, body in ((503, {'error': '처리 결과를 확인하지 못했어요'}), (408, {'error': '지연'}), (429, {'error': '많음'}), (409, {})):
                with self.subTest(operation=operation, status=status), self.assertRaises(RuntimeError):
                    self.call(operation, body, data=data, status=status)
        # 원칙 결정과 교정은 읽기로 부를 수 없다.
        for operation in ('learned-memory', 'principle-proposal'):
            with self.subTest(operation=operation), self.assertRaises(ValueError):
                woni_bridge.local_call(None, self.home, operation=operation)

    def test_judgment_write_validators_take_only_the_woni_fields(self):
        snooze = {'day': '2026-12-09', 'id': 'a' * 32}
        for bad in ({**snooze, 'extra': 1}, {'id': 'a' * 32}, {**snooze, 'day': '2026-12-9'}, {**snooze, 'id': 'A' * 32}, [snooze]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                woni_bridge.validate_snooze(bad)
        correction = {'requestId': 'fixture-request-1', 'id': 'a' * 32, 'change': 'confirm', 'text': ''}
        self.assertEqual(woni_bridge.validate_correction(correction), correction)
        self.assertEqual(woni_bridge.validate_correction({**correction, 'change': 'withdraw'})['change'], 'withdraw')
        for bad in ({**correction, 'change': 'correct'}, {**correction, 'change': 'correct', 'text': '   '}, {**correction, 'change': 'delete'},
                    {**correction, 'text': 'x' * 401}, {**correction, 'text': 'a\tb'}, {**correction, 'requestId': 'short'},
                    {**correction, 'id': '../x'}, {**correction, 'extra': 1}, {k: v for k, v in correction.items() if k != 'text'}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                woni_bridge.validate_correction(bad)
        decision = {'id': self.PROPOSAL['id'], 'approved': False}
        self.assertEqual(woni_bridge.validate_principle(decision), decision)
        for bad in ({**decision, 'approved': 1}, {**decision, 'approved': 'true'}, {**decision, 'id': 'x'}, {**decision, 'extra': True},
                    {'approved': True}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                woni_bridge.validate_principle(bad)
        # 보드의 WoniBridge.call도 원격으로 보내기 전에 같은 검사를 한다.
        config = self.home / 'woni.json'
        config.write_text(json.dumps({'host': 'worker'})); config.chmod(0o600)
        bridge = woni_bridge.WoniBridge([{'name': 'worker'}], config, self.home)
        with patch.object(woni_bridge.subprocess, 'run', side_effect=AssertionError('sent')):
            with self.assertRaises(ValueError):
                bridge.call({**decision, 'approved': 'yes'}, operation='principle-proposal')

    def test_remote_judgment_writes_keep_refusals_apart_from_unknown_outcomes(self):
        config = self.home / 'woni.json'
        config.write_text(json.dumps({'host': 'worker'})); config.chmod(0o600)
        bridge = woni_bridge.WoniBridge([{'name': 'worker'}], config, self.home)
        decision = {'id': self.PROPOSAL['id'], 'approved': True}
        replies = [{'failed': True, 'error': '이미 결정한 수정안이에요'}, {'failed': True, 'error': woni_bridge.CONNECT_ERROR, 'unknown': True},
                   {'id': self.PROPOSAL['id'], 'status': 'approved'}]
        outputs = [SimpleNamespace(returncode=0, stdout=json.dumps(value).encode()) for value in replies]
        with patch('server.collector_command', return_value=['ssh', 'x']), patch.object(woni_bridge.subprocess, 'run', side_effect=outputs) as run:
            with self.assertRaises(ValueError):
                bridge.call(decision, operation='principle-proposal')
            with self.assertRaises(RuntimeError):
                bridge.call(decision, operation='principle-proposal')
            self.assertEqual(bridge.call(decision, operation='principle-proposal'), {'id': self.PROPOSAL['id'], 'status': 'approved'})
        self.assertIn("REMOTE_OPERATION = 'principle-proposal'", run.call_args.kwargs['input'].decode())

    def test_remote_program_runs_progress_and_judgment_checks(self):
        # 원격 기기에서처럼 이 파일 + 요청을 따로 실행한다(합성 서버, 실제 원이 서버는 부르지 않는다).
        answers = {}
        class Handler(http.server.BaseHTTPRequestHandler):
            def reply(self):
                answers['path'] = self.path
                status, value = answers['next']
                data = json.dumps(value).encode()
                self.send_response(status); self.send_header('Content-Length', str(len(data))); self.end_headers(); self.wfile.write(data)
            def do_GET(self):
                answers['body'] = None; self.reply()
            def do_POST(self):
                answers['body'] = json.loads(self.rfile.read(int(self.headers['Content-Length']))); self.reply()
            def log_message(self, *args):
                pass
        httpd = http.server.HTTPServer(('127.0.0.1', 0), Handler)
        worker = threading.Thread(target=httpd.serve_forever, daemon=True); worker.start()
        source = Path(woni_bridge.__file__).read_text().replace('http://127.0.0.1:18772/v1/', 'http://127.0.0.1:%d/v1/' % httpd.server_port)
        def remote(operation, query, data=None, status=200, value=None):
            answers['next'] = (status, value or {})
            program = ("REMOTE_REQUEST = " + ascii(data) + "\nREMOTE_OPERATION = " + ascii(operation) + "\nREMOTE_QUERY = " + ascii(query) + "\n" + source)
            done = woni_bridge.subprocess.run([sys.executable, '-I', '-c', program], capture_output=True, timeout=20, env={'HOME': str(self.home)})
            return json.loads(done.stdout)
        try:
            self.assertEqual(remote('progress', None, value=self.PROGRESS)['progress']['counts']['decision'], 1)
            self.assertEqual(answers['path'], '/v1/progress')
            page = remote('judgment-queue', {'grouped': '1', 'limit': '1'}, value=self.QUEUE)
            self.assertEqual((page['cards'][0]['id'], answers['path']), ('a' * 32, '/v1/judgment-queue?grouped=1&limit=1'))
            self.assertEqual(remote('judgment-queue', {'days': 'x'}), {'failed': True, 'error': '판단 목록의 기간과 페이지를 확인해 주세요.'})
            correction = {'requestId': 'fixture-request-1', 'id': 'a' * 32, 'change': 'withdraw', 'text': ''}
            self.assertEqual(remote('learned-memory', None, correction, value={'item': {'replaces': 'a' * 32}}), {'id': 'a' * 32, 'saved': True})
            self.assertEqual(answers['body'], correction)
            refused = remote('judgment-queue', None, {'day': '2026-12-09', 'id': 'a' * 32}, 409, {'error': '날짜가 바뀌었어요'})
            self.assertEqual(refused, {'failed': True, 'error': '날짜가 바뀌었어요'})
            unknown = remote('principle-proposal', None, {'id': self.PROPOSAL['id'], 'approved': False}, 503, {'error': '처리 결과를 확인하지 못했어요'})
            self.assertEqual((unknown['failed'], unknown['unknown']), (True, True))
        finally:
            httpd.shutdown(); worker.join(); httpd.server_close()


if __name__ == '__main__':
    unittest.main()
