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
