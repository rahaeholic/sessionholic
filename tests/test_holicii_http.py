"""/api/holicii*와 /api/beuring* 라우트를 목 또는 루프백 업스트림으로 검증한다."""
from contextlib import closing
import http.client
import json
from pathlib import Path
import socket
from types import SimpleNamespace
import unittest
from unittest.mock import Mock
from urllib.parse import quote
import test_goals_http
from test_holicii_bridge import FakeUpstream, OTHER, REQUEST
from holicii_bridge import HoliciiError

setUpModule = test_goals_http.setUpModule
CHAT = "rchat_3f2c1d4e-5a6b-4c7d-8e9f-0a1b2c3d4e5f"
UPLOAD_PATH = "/api/beuring/upload"
PC_UPLOAD_PATH = "/v1/app/uploads"
FILE_NAME = "한글 자료.pdf"
FILE_BYTES = b"%PDF\x00\xff"


class HoliciiHTTPTest(unittest.TestCase):
    setUp = test_goals_http.GoalsHTTPTest.setUp
    tearDown = test_goals_http.GoalsHTTPTest.tearDown
    request = test_goals_http.GoalsHTTPTest.request

    def fake(self, result=None, side_effect=None):
        self.httpd.holicii = SimpleNamespace(enabled=Mock(return_value=True), call=Mock(return_value=result, side_effect=side_effect))
        return self.httpd.holicii

    def test_reads_need_login_and_forward_only_their_query(self):
        bridge = self.fake({"chats": [], "id": CHAT, "messages": []})
        for path in ("/api/holicii", "/api/holicii?availability=1", "/api/holicii/chat?id=" + CHAT):
            self.assertEqual(self.request("GET", path, authenticated=False)[0].status, 401)
        bridge.call.assert_not_called(); bridge.enabled.assert_not_called()
        self.assertEqual(self.request("GET", "/api/holicii?availability=1", csrf=False)[1], {"enabled": True})
        bridge.call.assert_not_called()
        self.assertEqual(self.request("GET", "/api/holicii", csrf=False)[0].status, 200)
        bridge.call.assert_called_with("chats", None, {})
        self.assertEqual(self.request("GET", "/api/holicii/chat?id=" + CHAT, csrf=False)[0].status, 200)
        bridge.call.assert_called_with("chat", None, {"id": CHAT})
        self.assertEqual(self.request("GET", "/api/holicii/other")[0].status, 404)

    def test_writes_need_login_csrf_and_same_origin(self):
        body = {"request_id": "3f2c1d4e-5a6b-4c7d-8e9f-0a1b2c3d4e5f", "text": "합성 업무"}
        bridge = self.fake({"chatId": CHAT, "requestId": body["request_id"], "state": "queued", "duplicate": False})
        for path in ("/api/holicii", "/api/holicii/read", "/api/holicii/stop", "/api/holicii/action"):
            self.assertEqual(self.request("POST", path, body, authenticated=False)[0].status, 401)
            self.assertEqual(self.request("POST", path, body, csrf=False)[0].status, 403)
            self.assertEqual(self.request("POST", path, body, extra={"Origin": "https://example.invalid"})[0].status, 403)
        bridge.call.assert_not_called()
        response, answer = self.request("POST", "/api/holicii", body)
        self.assertEqual((response.status, answer["chatId"]), (200, CHAT))
        bridge.call.assert_called_with("send", body, None)
        read = {"chat_id": CHAT, "through": "2026-11-30T05:01:00.000Z"}
        bridge.call.return_value = {"readThrough": read["through"]}
        self.assertEqual(self.request("POST", "/api/holicii/read", read)[1], {"readThrough": read["through"]})
        bridge.call.assert_called_with("read", read, None)
        stop = {"request_id": body["request_id"]}
        bridge.call.return_value = {"requestId": stop["request_id"], "state": "stopping"}
        self.assertEqual(self.request("POST", "/api/holicii/stop", stop)[1], {"requestId": stop["request_id"], "state": "stopping"})
        bridge.call.assert_called_with("stop", stop, None)
        # 공통 블록 조작: 같은 검사를 거쳐 브리지의 action으로 넘긴다. 블록 표시 능력(blocks=1)은 조회 쿼리로 전한다.
        action = {"request_id": body["request_id"], "chat_id": CHAT, "block_id": "ap1", "action": "approve"}
        bridge.call.return_value = {"chatId": CHAT, "requestId": None, "state": None, "duplicate": False, "ok": True}
        self.assertEqual(self.request("POST", "/api/holicii/action", action)[1], bridge.call.return_value)
        bridge.call.assert_called_with("action", action, None)
        self.request("GET", "/api/holicii/chat?id=" + CHAT + "&blocks=1", csrf=False)
        bridge.call.assert_called_with("chat", None, {"id": CHAT, "blocks": "1"})

    def test_upstream_status_is_kept_and_local_refusals_are_400(self):
        self.fake(side_effect=HoliciiError(409, "RYAN_APP_REQUEST_CONFLICT"))
        response, body = self.request("POST", "/api/holicii", {"request_id": "x", "text": "a"})
        self.assertEqual((response.status, body), (409, {"error": "RYAN_APP_REQUEST_CONFLICT"}))
        self.fake(side_effect=HoliciiError(404, "RYAN_APP_MESSAGE_NOT_FOUND"))
        response, body = self.request("POST", "/api/holicii/stop", {"request_id": "x"})
        self.assertEqual((response.status, body), (404, {"error": "RYAN_APP_MESSAGE_NOT_FOUND"}))
        self.fake(side_effect=HoliciiError(503, "HOLICII_UNAVAILABLE"))
        response, body = self.request("GET", "/api/holicii")
        self.assertEqual((response.status, body), (503, {"error": "HOLICII_UNAVAILABLE"}))
        self.fake(side_effect=ValueError("요청 ID를 확인해 주세요."))
        response, body = self.request("POST", "/api/holicii", {"text": "a"})
        self.assertEqual((response.status, body["error"]), (400, "요청 ID를 확인해 주세요."))

    def test_answers_are_scrubbed_like_other_bridges(self):
        secret = "client_secret=abcdefgh12345678"
        self.fake({"id": CHAT, "title": secret, "messages": [{"requestId": "r", "text": secret, "reply": "답"}]})
        body = self.request("GET", "/api/holicii/chat?id=" + CHAT)[1]
        self.assertEqual((body["title"], body["messages"][0]["text"], body["messages"][0]["reply"]), ("[redacted]", "[redacted]", "답"))

    def test_progress_is_scrubbed_too(self):
        # 진행 문구에는 웹 검색어 원문이 들어간다(뷰링이). 목록·상세 모두 가린다.
        secret = "웹 검색 중: api_key=abcdefgh12345678"
        self.fake({"id": CHAT, "title": "t", "progress": secret,
                   "chats": [{"id": CHAT, "title": "t", "progress": secret}],
                   "messages": [{"requestId": "r", "text": "a", "state": "running", "progress": secret}]})
        body = self.request("GET", "/api/holicii/chat?id=" + CHAT)[1]
        self.assertNotIn("abcdefgh12345678", json.dumps(body, ensure_ascii=False))
        self.assertIn("[redacted]", body["messages"][0]["progress"])
        body = self.request("GET", "/api/holicii")[1]
        self.assertNotIn("abcdefgh12345678", json.dumps(body, ensure_ascii=False))


class BeuringHTTPTest(unittest.TestCase):
    setUp = test_goals_http.GoalsHTTPTest.setUp
    tearDown = test_goals_http.GoalsHTTPTest.tearDown
    request = test_goals_http.GoalsHTTPTest.request

    def fake_pc(self):
        upstream = FakeUpstream()
        self.addCleanup(upstream.close)
        self.configure_pc(upstream.url)
        return upstream

    def configure_pc(self, url):
        config = Path(self.temp.name) / "bridge.json"
        config.write_text(json.dumps({"url": url, "token": "test-token_1"}))
        config.chmod(0o600)
        self.httpd.beuring.config = config
        self.httpd.holicii.config = config

    def upload(self, body=FILE_BYTES, *, extra=None, duplicate=None, partial=False):
        headers = {"Cookie": self.cookie, "X-CSRF-Token": self.csrf, "Content-Type": "application/octet-stream",
                   "Content-Length": str(len(body)), "X-File-Name": quote(FILE_NAME), "X-Upload-Id": OTHER}
        headers.update(extra or {})
        with closing(http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)) as connection:
            connection.putrequest("POST", UPLOAD_PATH)
            for key, value in headers.items():
                if value is not None:
                    connection.putheader(key, value)
            if duplicate:
                connection.putheader(duplicate, headers[duplicate])
            connection.endheaders(body)
            if partial:
                connection.sock.shutdown(socket.SHUT_WR)
            response = connection.getresponse()
            return response.status, json.loads(response.read())

    def test_upload_relay_preserves_bytes_headers_and_retry_id(self):
        upstream = self.fake_pc()
        expected = {"id": OTHER, "name": FILE_NAME, "size": len(FILE_BYTES)}
        upstream.route("POST", PC_UPLOAD_PATH, {**expected, "path": "hidden"})
        self.assertEqual(self.upload(), (200, expected))
        retry_name = quote("다른 이름.pdf")
        self.assertEqual(self.upload(extra={"X-File-Name": retry_name}), (200, expected))
        self.assertEqual(len(upstream.seen), 2)
        for seen, name in zip(upstream.seen, (quote(FILE_NAME), retry_name)):
            self.assertEqual((seen["method"], seen["path"], seen["type"], seen["auth"], seen["raw"]),
                             ("POST", PC_UPLOAD_PATH, "application/octet-stream", "Bearer test-token_1", FILE_BYTES))
            headers = {key.lower(): value for key, value in seen["headers"].items()}
            self.assertEqual((headers["x-file-name"], headers["x-upload-id"], headers["content-length"]),
                             (name, OTHER, str(len(FILE_BYTES))))
            self.assertNotIn("transfer-encoding", headers)
        limit = 20 * 1024 * 1024
        for body in (b"", b"x" * limit):
            upstream.route("POST", PC_UPLOAD_PATH, {**expected, "size": len(body)})
            self.assertEqual(self.upload(body), (200, {**expected, "size": len(body)}))
            self.assertEqual(upstream.seen[-1]["raw"], body)

    def test_upload_rejects_bad_requests_before_the_pc(self):
        upstream = self.fake_pc()
        for extra, status in (
            ({"Cookie": None}, 401), ({"X-CSRF-Token": None}, 403), ({"Origin": "https://example.invalid"}, 403),
            ({"Content-Length": None}, 400), ({"Content-Length": "-1"}, 400), ({"Content-Length": "6.0"}, 400),
            ({"Content-Length": str(20 * 1024 * 1024 + 1)}, 413), ({"Transfer-Encoding": "chunked"}, 400),
            ({"Transfer-Encoding": ""}, 400), ({"Content-Type": "text/plain"}, 415),
            ({"X-File-Name": None}, 400), ({"X-File-Name": "%ZZ"}, 400), ({"X-File-Name": "%FF"}, 400),
            ({"X-File-Name": "a" * 1025}, 400), ({"X-Upload-Id": None}, 400),
            ({"X-Upload-Id": REQUEST.upper()}, 400), ({"X-Upload-Id": "x"}, 400),
        ):
            with self.subTest(extra=extra):
                self.assertEqual(self.upload(b"", extra={"Content-Length": "0", **extra})[0], status)
        for header in ("Content-Length", "X-File-Name", "X-Upload-Id"):
            self.assertEqual(self.upload(duplicate=header)[0], 400)
        self.assertEqual(self.upload(extra={"Content-Length": str(len(FILE_BYTES) + 1)}, partial=True)[0], 400)
        with self.httpd.beuring_upload_gate:
            self.assertEqual(self.upload()[0], 503)
        self.assertEqual(upstream.seen, [])
        self.assertEqual(self.request("POST", "/api/holicii/upload", {})[0].status, 404)
        self.assertEqual(upstream.seen, [])

    def test_upload_preserves_pc_errors_and_rejects_bad_pc_responses(self):
        upstream = self.fake_pc()
        for status, code in ((409, "RYAN_APP_UPLOAD_CONFLICT"), (413, "BODY_TOO_LARGE"),
                             (404, "RYAN_APP_UPLOAD_NOT_FOUND"), (401, "AUTH_REQUIRED")):
            upstream.route("POST", PC_UPLOAD_PATH, {"error": code}, status)
            self.assertEqual(self.upload(), (503 if status == 401 else status, {"error": code}))
        valid = {"id": OTHER, "name": FILE_NAME, "size": len(FILE_BYTES)}
        for bad in ({}, {**valid, "id": REQUEST}, {**valid, "name": ""}, {**valid, "name": "folder/file.pdf"}, {**valid, "size": True},
                    {**valid, "size": len(FILE_BYTES) + 1}):
            upstream.route("POST", PC_UPLOAD_PATH, bad)
            self.assertEqual(self.upload(), (503, {"error": "BEURING_UNAVAILABLE"}))
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        self.configure_pc("http://127.0.0.1:%d" % port)
        self.assertEqual(self.upload(), (503, {"error": "BEURING_UNAVAILABLE"}))

    def test_send_and_chat_pass_attachments_only_for_beuring(self):
        upstream = self.fake_pc()
        message_path = "/v1/app/messages"
        upstream.route("POST", message_path, {"chatId": CHAT, "requestId": REQUEST, "state": "queued"})
        body = {"chat_id": CHAT, "text": " 두 칸 ", "request_id": REQUEST}
        for ids in ([OTHER], []):
            with self.subTest(ids=ids):
                sent = {**body, "attachments": ids}
                self.assertEqual(self.request("POST", "/api/beuring", sent)[0].status, 200)
                self.assertEqual(upstream.seen[-1]["body"], sent)
        expected_wire = json.dumps({"request_id": REQUEST, "text": body["text"], "chat_id": CHAT},
                                   ensure_ascii=False).encode()
        self.assertEqual(self.request("POST", "/api/beuring", body)[0].status, 200)
        self.assertEqual(upstream.seen[-1]["raw"], expected_wire)
        upstream.route("POST", message_path, {"error": "RYAN_APP_UPLOAD_NOT_FOUND"}, 404)
        response, payload = self.request("POST", "/api/beuring", {**body, "attachments": [OTHER]})
        self.assertEqual((response.status, payload), (404, {"error": "RYAN_APP_UPLOAD_NOT_FOUND"}))
        before = len(upstream.seen)
        self.assertEqual(self.request("POST", "/api/beuring", {**body, "attachments": "x"})[0].status, 400)
        self.assertEqual(self.request("POST", "/api/holicii", {**body, "attachments": [OTHER]})[0].status, 400)
        self.assertEqual(len(upstream.seen), before)
        upstream.route("GET", "/v1/app/chats/" + CHAT, {"id": CHAT, "messages": [
            {"requestId": REQUEST, "attachments": [{"name": FILE_NAME, "size": 6, "path": "hidden", "id": OTHER}]},
        ]})
        response, payload = self.request("GET", "/api/beuring/chat?id=" + CHAT)
        self.assertEqual(response.status, 200)
        self.assertEqual(payload["messages"][0]["attachments"], [{"name": FILE_NAME, "size": 6}])
        self.assertNotIn("attachments", self.request("GET", "/api/holicii/chat?id=" + CHAT)[1]["messages"][0])


if __name__ == "__main__":
    unittest.main()
