"""뷰링이 브리지(라이언 2026-12-02): 홀릭이 브리지와 같은 코드를 에이전트 설정만 바꿔 쓴다. 가짜 업스트림으로만 확인한다."""
import json
from pathlib import Path
import socket
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from holicii_bridge import HoliciiBridge, HoliciiError
from test_holicii_bridge import CHAT, REQUEST, FakeUpstream

FILE = "0123456789abcdef"


class BeuringBridgeTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.upstream = FakeUpstream(); self.addCleanup(self.upstream.close)
        self.config = Path(self.temp.name) / "beuring.json"
        self.config.write_text(json.dumps({"url": self.upstream.url, "token": "test-token_2"})); self.config.chmod(0o600)
        self.bridge = HoliciiBridge(self.config, name="뷰링이", unavailable="BEURING_UNAVAILABLE", health=True)

    def test_health_reports_pc_and_screen_state(self):
        self.upstream.route("GET", "/v1/health", {"ok": True, "version": "1.0.0", "screen": "ready", "pid": 1})
        self.assertEqual(self.bridge.call("health"), {"ok": True, "version": "1.0.0", "screen": "ready"})
        self.assertEqual(self.upstream.seen[-1]["auth"], "Bearer test-token_2")
        self.upstream.route("GET", "/v1/health", {"ok": True, "version": "1.0.0", "screen": "locked"})
        self.assertEqual(self.bridge.call("health")["screen"], "locked")
        # 모르는 screen 값은 화면 작업 불가로 읽는다.
        self.upstream.route("GET", "/v1/health", {"ok": True, "screen": "asleep", "version": 3})
        self.assertEqual(self.bridge.call("health"), {"ok": True, "version": "", "screen": "unavailable"})

    def test_health_failure_is_unavailable_with_the_agent_code(self):
        for value, status in (({"ok": False}, 200), ({}, 200), ({"error": "INTERNAL_ERROR"}, 500), ({"error": "AUTH_REQUIRED"}, 401)):
            self.upstream.route("GET", "/v1/health", value, status)
            with self.assertRaises(HoliciiError) as caught:
                self.bridge.call("health")
            self.assertEqual(caught.exception.status, 503)
            self.assertIn(caught.exception.payload["error"], ("BEURING_UNAVAILABLE", "INTERNAL_ERROR", "AUTH_REQUIRED"))
        self.upstream.route("GET", "/v1/health", {"ok": False})
        with self.assertRaises(HoliciiError) as caught:
            self.bridge.call("health")
        self.assertEqual(caught.exception.payload, {"error": "BEURING_UNAVAILABLE"})
        # PC가 꺼져 연결되지 않으면 503 BEURING_UNAVAILABLE(대기열 없음).
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0)); port = probe.getsockname()[1]
        self.config.write_text(json.dumps({"url": "http://127.0.0.1:%d" % port, "token": "test-token_2"}))
        for operation in ("health", "chats"):
            with self.assertRaises(HoliciiError) as caught:
                self.bridge.call(operation)
            self.assertEqual((caught.exception.status, caught.exception.payload), (503, {"error": "BEURING_UNAVAILABLE"}))

    def test_same_contract_and_codes_as_holicii(self):
        self.upstream.route("POST", "/v1/app/messages", {"chatId": CHAT, "requestId": REQUEST, "state": "queued", "duplicate": False})
        self.assertEqual(self.bridge.call("send", {"request_id": REQUEST, "text": "광고 점검"})["chatId"], CHAT)
        self.assertEqual(self.upstream.seen[-1]["body"], {"request_id": REQUEST, "text": "광고 점검"})
        self.upstream.route("POST", "/v1/app/stop", {"requestId": REQUEST, "state": "stopping"})
        self.assertEqual(self.bridge.call("stop", {"request_id": REQUEST}), {"requestId": REQUEST, "state": "stopping"})
        # 코드가 없는 4xx는 에이전트 이름의 거절 코드로 바꾼다.
        self.upstream.route("POST", "/v1/app/read", b"", 409)
        with self.assertRaises(HoliciiError) as caught:
            self.bridge.call("read", {"chat_id": CHAT, "through": "2026-12-02T01:00:00.000Z"})
        self.assertEqual((caught.exception.status, caught.exception.payload), (409, {"error": "BEURING_REQUEST_REFUSED"}))
        self.upstream.route("GET", "/v1/app/chats", {"chats": "x"})
        with self.assertRaises(HoliciiError) as caught:
            self.bridge.call("chats")
        self.assertEqual(caught.exception.payload, {"error": "BEURING_UNAVAILABLE"})

    def test_completed_messages_carry_only_well_formed_files(self):
        good = {"id": FILE, "name": "report.md", "size": 1200, "kind": "markdown"}
        other = {"id": "f" * 16, "name": "가" * 180, "size": 0, "kind": "other", "path": "버려지는 칸"}
        bad = [{**good, "id": "ABCDEF0123456789"}, {**good, "id": FILE + "0"}, {**good, "name": "가" * 181}, {**good, "name": 3},
               {**good, "size": -1}, {**good, "size": True}, {**good, "size": 1.5}, {**good, "kind": "pdf"}, "x", None]
        second = "11111111-2222-4333-8444-555555555555"
        third = "22222222-3333-4444-8555-666666666666"
        fourth = "33333333-4444-4555-8666-777777777777"
        self.upstream.route("GET", "/v1/app/chats/" + CHAT, {"id": CHAT, "messages": [
            {"requestId": REQUEST, "text": "정리", "state": "completed", "reply": "끝", "files": [good, *bad, other]},
            {"requestId": second, "text": "정리", "state": "running", "files": [good]},
            {"requestId": third, "text": "정리", "state": "completed", "reply": "끝", "files": bad},
            {"requestId": fourth, "text": "정리", "state": "completed", "reply": "끝", "files": [bad[0]] * 20 + [good]}]})
        messages = self.bridge.call("chat", None, {"id": CHAT})["messages"]
        self.assertEqual(messages[0]["files"], [good, {key: other[key] for key in ("id", "name", "size", "kind")}])
        # 끝나지 않은 답, 남는 항목이 없는 답, 앞 20개 밖의 항목은 싣지 않는다.
        for message in messages[1:]:
            self.assertNotIn("files", message)
        self.upstream.route("GET", "/v1/app/chats/" + CHAT, {"id": CHAT, "messages": [
            {"requestId": REQUEST, "text": "정리", "state": "completed", "reply": "끝", "files": "x"}]})
        self.assertNotIn("files", self.bridge.call("chat", None, {"id": CHAT})["messages"][0])

    def test_file_is_validated_relayed_and_cleaned(self):
        path = "/v1/app/files/%s/%s/%s" % (CHAT, REQUEST, FILE)
        query = {"id": CHAT, "request": REQUEST, "file": FILE}
        body = {"id": FILE, "name": "report.csv", "kind": "csv", "size": 9, "text": "a,b\n1,2\n", "truncated": False}
        self.upstream.route("GET", path, {**body, "path": "버려지는 칸"})
        self.assertEqual(self.bridge.call("file", None, query), body)
        self.assertEqual((self.upstream.seen[-1]["method"], self.upstream.seen[-1]["path"], self.upstream.seen[-1]["auth"]),
                         ("GET", path, "Bearer test-token_2"))
        # 형식이 틀린 요청은 업스트림으로 가지 않는다.
        seen = len(self.upstream.seen)
        for wrong in ({}, {"id": CHAT, "request": REQUEST}, {**query, "extra": "1"}, {**query, "id": REQUEST},
                      {**query, "request": CHAT}, {**query, "file": "../" + FILE}, {**query, "file": FILE.upper()},
                      {**query, "file": FILE + "/x"}, {**query, "file": None}):
            with self.assertRaisesRegex(ValueError, "파일을 다시 선택해 주세요"):
                self.bridge.call("file", None, wrong)
        with self.assertRaises(ValueError):
            self.bridge.call("file", {"id": CHAT}, query)
        self.assertEqual(len(self.upstream.seen), seen)
        # 업스트림의 4xx 코드는 그 상태 그대로 전한다.
        for status, code in ((404, "FILE_NOT_FOUND"), (415, "FILE_NOT_TEXT")):
            self.upstream.route("GET", path, {"error": code}, status)
            with self.assertRaises(HoliciiError) as caught:
                self.bridge.call("file", None, query)
            self.assertEqual((caught.exception.status, caught.exception.payload), (status, {"error": code}))
        # 다른 파일의 응답이거나 형식이 틀린 200은 503이다.
        for wrong in ({**body, "id": "f" * 16}, {**body, "text": 3}, {**body, "text": "가" * 400001}, {**body, "truncated": "no"},
                      {**body, "kind": "pdf"}, {**body, "size": "9"}, {key: body[key] for key in body if key != "name"}, {}):
            self.upstream.route("GET", path, wrong)
            with self.assertRaises(HoliciiError) as caught:
                self.bridge.call("file", None, query)
            self.assertEqual((caught.exception.status, caught.exception.payload), (503, {"error": "BEURING_UNAVAILABLE"}))
        self.upstream.route("GET", path, {**body, "text": "가" * 400000, "truncated": True})
        self.assertEqual(len(self.bridge.call("file", None, query)["text"]), 400000)

    def test_messages_name_the_agent_and_holicii_has_no_health(self):
        self.config.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "뷰링이 연결 설정의 소유권"):
            self.bridge.call("chats")
        self.config.unlink()
        with self.assertRaisesRegex(ValueError, "뷰링이가 연결되지 않았어요"):
            self.bridge.call("health")
        self.assertFalse(self.bridge.enabled())
        holicii = HoliciiBridge(Path(self.temp.name) / "holicii.json")
        with self.assertRaisesRegex(ValueError, "홀릭이 요청을 다시 확인해 주세요"):
            holicii.call("health")


if __name__ == "__main__":
    unittest.main()
