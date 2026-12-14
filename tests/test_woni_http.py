from types import SimpleNamespace
import http.client
import json
import unittest
from unittest.mock import Mock
import test_goals_http

setUpModule = test_goals_http.setUpModule


class WoniHTTPTest(unittest.TestCase):
    setUp = test_goals_http.GoalsHTTPTest.setUp
    tearDown = test_goals_http.GoalsHTTPTest.tearDown
    request = test_goals_http.GoalsHTTPTest.request

    def test_only_authenticated_csrf_checked_requests_can_send(self):
        self.httpd.woni = SimpleNamespace(host=Mock(return_value={'name': 'fixture'}),
                                          call=Mock(return_value={'enabled': True, 'chats': []}))
        data = {'text': '합성 메시지', 'requestId': 'request-fixture'}
        self.assertEqual(self.request('GET', '/api/woni', authenticated=False)[0].status, 401)
        self.assertEqual(self.request('POST', '/api/woni', data, csrf=False)[0].status, 403)
        self.assertEqual(self.request('POST', '/api/woni', data, extra={'Origin': 'https://example.invalid'})[0].status, 403)
        self.httpd.woni.call.assert_not_called()
        self.assertEqual(self.request('GET', '/api/woni?availability=1')[1], {'enabled': True})
        self.assertEqual(self.request('POST', '/api/woni', data)[0].status, 200)
        self.httpd.woni.call.assert_called_once_with(data)

    def test_task_and_note_reads_require_login_and_forward_only_their_query(self):
        secret = 'client_secret=abcdefgh12345678'
        self.httpd.woni = SimpleNamespace(host=Mock(return_value={'name': 'fixture'}),
                                          call=Mock(return_value={'items': [{'question': secret, 'lastText': secret, 'lastAnswer': secret}],
                                                                  'title': secret, 'text': secret, 'error': '', 'label': secret}))
        paths = {'/api/woni/tasks': ('tasks', {}), '/api/woni/notes?q=%EC%9E%AC%EC%9E%85%EA%B3%A0&offset=40': ('notes', {'q': '재입고', 'offset': '40'}),
                 '/api/woni/note?id=slack-1&offset=0': ('note', {'id': 'slack-1', 'offset': '0'}),
                 '/api/woni/transcript?id=s1&format=passages&q=a': ('transcript', {'id': 's1', 'format': 'passages', 'q': 'a'}),
                 '/api/woni/transcript?id=s1&evidenceId=e1&context=1': ('transcript', {'id': 's1', 'evidenceId': 'e1', 'context': '1'}),
                 '/api/woni/chats?before=c2&stream=fixture-flow&limit=40': ('chats', {'before': 'c2', 'stream': 'fixture-flow', 'limit': '40'}),
                 '/api/woni/chat-search?q=%EC%9E%AC%EA%B3%A0&offset=0&limit=20': ('chat-search', {'q': '재고', 'offset': '0', 'limit': '20'}),
                 '/api/woni/streams': ('streams', {})}
        for path in paths:
            self.assertEqual(self.request('GET', path, authenticated=False)[0].status, 401)
        self.httpd.woni.call.assert_not_called()
        for path, (operation, query) in paths.items():
            response, body = self.request('GET', path, csrf=False)
            self.assertEqual(response.status, 200, path)
            self.httpd.woni.call.assert_called_with(operation=operation, query=query)
            # Scrubbed like every other Woni reply: text, title and error, and no other key.
            self.assertEqual((body['title'], body['text'], body['label']), ('[redacted]', '[redacted]', secret))
            # A found question and a stream's last question are chat text excerpts: scrubbed on those two reads.
            scrubbed = operation in ('chat-search', 'streams')
            self.assertEqual(body['items'][0]['question'] == '[redacted]', scrubbed, path)
            self.assertEqual(body['items'][0]['lastText'] == '[redacted]', scrubbed, path)
            self.assertEqual(body['items'][0]['lastAnswer'], secret)
        self.assertEqual(self.request('GET', '/api/woni/other')[0].status, 404)

    def test_read_errors_keep_the_bridge_messages_and_status(self):
        self.httpd.woni = SimpleNamespace(call=Mock(side_effect=ValueError('원문 전사 파일이 없어요')))
        response, body = self.request('GET', '/api/woni/transcript?id=slack-1')
        self.assertEqual((response.status, body), (400, {'error': '원문 전사 파일이 없어요'}))
        self.httpd.woni.call.side_effect = RuntimeError('원이에 연결하지 못했어요. Air15 연결을 확인해 주세요.')
        response, body = self.request('GET', '/api/woni/tasks')
        self.assertEqual((response.status, body), (409, {'error': '원이에 연결하지 못했어요. Air15 연결을 확인해 주세요.'}))

    def test_task_status_needs_csrf_and_forwards_body_with_its_own_operation(self):
        data = {'actionId': 'a' * 24, 'status': 'done', 'expectedEvent': '', 'requestId': 'request-123456'}
        reply = {'actionId': 'a' * 24, 'taskStatus': 'done', 'stateEvent': 'woni:request-123456', 'result': 'saved'}
        self.httpd.woni = SimpleNamespace(call=Mock(return_value=reply))
        self.assertEqual(self.request('POST', '/api/woni/task-status', data, authenticated=False)[0].status, 401)
        self.assertEqual(self.request('POST', '/api/woni/task-status', data, csrf=False)[0].status, 403)
        self.assertEqual(self.request('POST', '/api/woni/task-status', data, extra={'Origin': 'https://example.invalid'})[0].status, 403)
        self.httpd.woni.call.assert_not_called()
        response, body = self.request('POST', '/api/woni/task-status', data)
        self.assertEqual((response.status, body), (200, reply))
        self.httpd.woni.call.assert_called_with(data, operation='task-status')
        self.httpd.woni.call.side_effect = ValueError('다른 곳에서 할 일 상태가 바뀌었어요. 새로고침 후 다시 선택해 주세요')
        response, body = self.request('POST', '/api/woni/task-status', data)
        self.assertEqual((response.status, body['error'][:6]), (400, '다른 곳에서'))
        self.httpd.woni.call.side_effect = RuntimeError('원이에 연결하지 못했어요. Air15 연결을 확인해 주세요.')
        self.assertEqual(self.request('POST', '/api/woni/task-status', data)[0].status, 409)

    def test_attachment_requires_login_csrf_and_forwards_only_bounded_file(self):
        self.httpd.woni = SimpleNamespace(upload=Mock(side_effect=lambda stream, length, name, mime:
            {'attachment': {'id': '20261106-012345abcdef', 'name': name, 'size': length, 'body': stream.read(length).decode()}}))
        def send(headers):
            connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
            connection.request('POST', '/api/woni/attachment', body=b'hello', headers=headers)
            response = connection.getresponse(); response.read(); connection.close()
            return response.status
        base = {'Content-Type': 'application/octet-stream', 'X-File-Name': 'fixture.txt'}
        self.assertEqual(send(base), 401)
        self.assertEqual(send({**base, 'Cookie': self.cookie}), 403)
        self.httpd.woni.upload.assert_not_called()
        self.assertEqual(send({**base, 'Cookie': self.cookie, 'X-CSRF-Token': self.csrf}), 200)
        args = self.httpd.woni.upload.call_args.args
        self.assertEqual(args[1:], (5, 'fixture.txt', 'application/octet-stream'))

    def test_block_action_needs_csrf_and_forwards_body_with_its_own_operation(self):
        data = {'request_id': 'fixture-act-1', 'chat_id': 'fixture-ask', 'block_id': 'wb1', 'action': 'submit', 'values': {'selected': ['a']}}
        reply = {'ok': True, 'duplicate': False, 'chatId': 'fixture-ask', 'requestId': 'fixture-act-1', 'state': 'queued'}
        self.httpd.woni = SimpleNamespace(call=Mock(return_value=reply))
        self.assertEqual(self.request('POST', '/api/woni/action', data, authenticated=False)[0].status, 401)
        self.assertEqual(self.request('POST', '/api/woni/action', data, csrf=False)[0].status, 403)
        self.assertEqual(self.request('POST', '/api/woni/action', data, extra={'Origin': 'https://example.invalid'})[0].status, 403)
        self.httpd.woni.call.assert_not_called()
        response, body = self.request('POST', '/api/woni/action', data)
        self.assertEqual((response.status, body), (200, reply))
        self.httpd.woni.call.assert_called_with(data, operation='action')
        # 확정 거절은 400(새로 누를 수 있다), 결과 불명은 409(같은 request_id로만 다시 보낸다).
        self.httpd.woni.call.side_effect = ValueError('이미 답한 블록이에요')
        self.assertEqual(self.request('POST', '/api/woni/action', data)[0].status, 400)
        self.httpd.woni.call.side_effect = RuntimeError('원이에 연결하지 못했어요. Air15 연결을 확인해 주세요.')
        self.assertEqual(self.request('POST', '/api/woni/action', data)[0].status, 409)

    def test_progress_and_judgment_reads_require_login_and_forward_only_their_query(self):
        self.httpd.woni = SimpleNamespace(call=Mock(return_value={'progress': None, 'cards': []}))
        paths = {'/api/woni/progress': ('progress', {}),
                 '/api/woni/judgment-queue?grouped=1&bucket=recent&company=%ED%95%A9%EC%84%B1&days=0&limit=1':
                     ('judgment-queue', {'grouped': '1', 'bucket': 'recent', 'company': '합성', 'days': '0', 'limit': '1'})}
        for path in paths:
            self.assertEqual(self.request('GET', path, authenticated=False)[0].status, 401)
        self.httpd.woni.call.assert_not_called()
        for path, (operation, query) in paths.items():
            response, _ = self.request('GET', path, csrf=False)
            self.assertEqual(response.status, 200, path)
            self.httpd.woni.call.assert_called_with(operation=operation, query=query)

    def test_judgment_writes_need_csrf_and_forward_body_with_their_own_operation(self):
        bodies = {'judgment-queue': {'day': '2026-12-09', 'id': 'a' * 32},
                  'learned-memory': {'requestId': 'fixture-request-1', 'id': 'a' * 32, 'change': 'confirm', 'text': ''},
                  'principle-proposal': {'id': '0f0f0f0f-1234-4abc-8def-0123456789ab', 'approved': False}}
        for operation, data in bodies.items():
            path = '/api/woni/' + operation
            with self.subTest(operation=operation):
                self.httpd.woni = SimpleNamespace(call=Mock(return_value={'ok': 1}))
                self.assertEqual(self.request('POST', path, data, authenticated=False)[0].status, 401)
                self.assertEqual(self.request('POST', path, data, csrf=False)[0].status, 403)
                self.assertEqual(self.request('POST', path, data, extra={'Origin': 'https://example.invalid'})[0].status, 403)
                self.httpd.woni.call.assert_not_called()
                self.assertEqual(self.request('POST', path, data)[0].status, 200)
                self.httpd.woni.call.assert_called_with(data, operation=operation)
                # 확정 거절은 400(새로 누를 수 있다), 결과 불명은 409(같은 요청으로만 다시 보낸다).
                self.httpd.woni.call.side_effect = ValueError('판단 카드가 바뀌었어요')
                self.assertEqual(self.request('POST', path, data)[0].status, 400)
                self.httpd.woni.call.side_effect = RuntimeError('원이에 연결하지 못했어요. Air15 연결을 확인해 주세요.')
                self.assertEqual(self.request('POST', path, data)[0].status, 409)


class DictationHTTPTest(unittest.TestCase):
    setUp = test_goals_http.GoalsHTTPTest.setUp
    tearDown = test_goals_http.GoalsHTTPTest.tearDown
    request = test_goals_http.GoalsHTTPTest.request

    def test_chunk(self):
        path = "/api/dictation/chunk"
        data = {"id": "fixture1", "pcm": "AAAA"*128000}
        result = {"id": "fixture1", "text": ""}
        self.httpd.woni = SimpleNamespace(call=Mock(return_value=result))
        self.assertEqual(self.request("POST", path, data)[0].status, 403)
        self.httpd.air15_dictation = True
        self.assertEqual(self.request("POST", path, data, csrf=False)[0].status, 403)
        self.assertEqual(self.request("POST", path, data, authenticated=False)[0].status, 401)
        self.httpd.woni.call.assert_not_called()
        self.assertEqual(self.request("POST", path, data)[1], result)
        self.httpd.woni.call.assert_called_once_with(data, operation="dictation")
        self.httpd.woni.call.side_effect = RuntimeError()
        self.assertEqual(self.request("POST", path, data)[0].status, 503)
