"""/api/beuring* 라우트(라이언 2026-12-02): 홀릭이와 같은 로그인·CSRF·Origin 검사, 뷰링이 브리지로만 간다. 브리지는 가짜다."""
from types import SimpleNamespace
import unittest
from unittest.mock import Mock
import test_goals_http
from holicii_bridge import HoliciiError

setUpModule = test_goals_http.setUpModule
CHAT = "rchat_3f2c1d4e-5a6b-4c7d-8e9f-0a1b2c3d4e5f"
REQUEST = "3f2c1d4e-5a6b-4c7d-8e9f-0a1b2c3d4e5f"
FILE = "0123456789abcdef"


class BeuringHTTPTest(unittest.TestCase):
    setUp = test_goals_http.GoalsHTTPTest.setUp
    tearDown = test_goals_http.GoalsHTTPTest.tearDown
    request = test_goals_http.GoalsHTTPTest.request

    def fake(self, result=None, side_effect=None):
        self.httpd.beuring = SimpleNamespace(enabled=Mock(return_value=True), call=Mock(return_value=result, side_effect=side_effect))
        self.httpd.holicii = SimpleNamespace(enabled=Mock(return_value=False), call=Mock(side_effect=AssertionError("홀릭이로 가면 안 된다")))
        return self.httpd.beuring

    def test_reads_go_to_the_beuring_bridge_only(self):
        bridge = self.fake({"chats": [], "id": CHAT, "messages": [], "ok": True, "version": "1", "screen": "locked"})
        for path in ("/api/beuring", "/api/beuring?availability=1", "/api/beuring/chat?id=" + CHAT, "/api/beuring/health"):
            self.assertEqual(self.request("GET", path, authenticated=False)[0].status, 401)
        bridge.call.assert_not_called()
        self.assertEqual(self.request("GET", "/api/beuring?availability=1", csrf=False)[1],
                         {"enabled": True, "reachable": True, "screen": "locked"})
        bridge.call.assert_called_with("health", None, {})
        self.assertEqual(self.request("GET", "/api/beuring", csrf=False)[0].status, 200)
        bridge.call.assert_called_with("chats", None, {})
        self.request("GET", "/api/beuring/chat?id=" + CHAT, csrf=False)
        bridge.call.assert_called_with("chat", None, {"id": CHAT})
        self.assertEqual(self.request("GET", "/api/beuring/health", csrf=False)[1]["screen"], "locked")
        bridge.call.assert_called_with("health", None, {})
        self.assertEqual(self.request("GET", "/api/beuring/other")[0].status, 404)

    def test_writes_need_login_csrf_and_same_origin(self):
        body = {"request_id": REQUEST, "text": "합성 업무"}
        bridge = self.fake({"chatId": CHAT, "requestId": REQUEST, "state": "queued", "duplicate": False})
        for path in ("/api/beuring", "/api/beuring/read", "/api/beuring/stop", "/api/beuring/action"):
            self.assertEqual(self.request("POST", path, body, authenticated=False)[0].status, 401)
            self.assertEqual(self.request("POST", path, body, csrf=False)[0].status, 403)
            self.assertEqual(self.request("POST", path, body, extra={"Origin": "https://example.invalid"})[0].status, 403)
        bridge.call.assert_not_called()
        self.assertEqual(self.request("POST", "/api/beuring", body)[1]["chatId"], CHAT)
        bridge.call.assert_called_with("send", body, None)
        bridge.call.return_value = {"requestId": REQUEST, "state": "stopped"}
        self.request("POST", "/api/beuring/stop", {"request_id": REQUEST})
        bridge.call.assert_called_with("stop", {"request_id": REQUEST}, None)
        action = {"request_id": REQUEST, "chat_id": CHAT, "block_id": "ap1", "action": "approve"}
        bridge.call.return_value = {"chatId": CHAT, "requestId": None, "state": None, "duplicate": False, "ok": True}
        self.assertEqual(self.request("POST", "/api/beuring/action", action)[1]["ok"], True)
        bridge.call.assert_called_with("action", action, None)
        bridge.call.return_value = {"readThrough": "2026-12-02T01:00:00.000Z"}
        self.request("POST", "/api/beuring/read", {"chat_id": CHAT, "through": "2026-12-02T01:00:00.000Z"})
        bridge.call.assert_called_with("read", {"chat_id": CHAT, "through": "2026-12-02T01:00:00.000Z"}, None)

    def test_file_route_reads_through_the_beuring_bridge_only(self):
        body = {"id": FILE, "name": "report.md", "kind": "markdown", "size": 6, "text": "# 합성 보고", "truncated": False}
        bridge = self.fake(body)
        path = "/api/beuring/file?id=%s&request=%s&file=%s" % (CHAT, REQUEST, FILE)
        self.assertEqual(self.request("GET", path, authenticated=False)[0].status, 401)
        bridge.call.assert_not_called()
        response, answer = self.request("GET", path, csrf=False)
        self.assertEqual((response.status, answer), (200, body))
        bridge.call.assert_called_with("file", None, {"id": CHAT, "request": REQUEST, "file": FILE})
        # 업스트림의 거절 코드는 그 상태 그대로, 입력 검사 실패는 400이다.
        for status, code in ((404, "FILE_NOT_FOUND"), (415, "FILE_NOT_TEXT"), (503, "BEURING_UNAVAILABLE")):
            bridge.call.side_effect = HoliciiError(status, code)
            response, answer = self.request("GET", path)
            self.assertEqual((response.status, answer), (status, {"error": code}))
        bridge.call.side_effect = ValueError("파일을 다시 선택해 주세요.")
        self.assertEqual(self.request("GET", "/api/beuring/file?id=x")[0].status, 400)
        # 홀릭이에는 이 경로가 없다.
        self.assertEqual(self.request("GET", path.replace("beuring", "holicii"))[0].status, 404)

    def test_pc_off_is_503_with_the_agent_code(self):
        self.fake(side_effect=HoliciiError(503, "BEURING_UNAVAILABLE"))
        # 연결 상태 조회는 PC가 꺼져 있어도 200이다(라이언원이 배너를 띄운다).
        self.assertEqual(self.request("GET", "/api/beuring?availability=1", csrf=False)[1],
                         {"enabled": True, "reachable": False})
        for method, path in (("GET", "/api/beuring/health"), ("GET", "/api/beuring")):
            response, body = self.request(method, path)
            self.assertEqual((response.status, body), (503, {"error": "BEURING_UNAVAILABLE"}))


if __name__ == "__main__":
    unittest.main()
