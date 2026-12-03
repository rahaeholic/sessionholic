"""/api/holicii* 라우트: 로그인·CSRF·Origin 검사와 상태 보존. 브리지는 가짜(Mock)로 바꿔 실제 설정·홀릭이를 쓰지 않는다."""
from types import SimpleNamespace
import json
import unittest
from unittest.mock import Mock
import test_goals_http
from holicii_bridge import HoliciiError

setUpModule = test_goals_http.setUpModule
CHAT = "rchat_3f2c1d4e-5a6b-4c7d-8e9f-0a1b2c3d4e5f"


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


if __name__ == "__main__":
    unittest.main()
