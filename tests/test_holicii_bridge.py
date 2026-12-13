"""홀릭이 브리지: 가짜 업스트림(루프백 HTTP 서버)으로만 확인한다. 실제 홀릭이에는 요청하지 않는다."""
import http.server
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import agent_blocks_validate
import holicii_bridge
from holicii_bridge import HoliciiBridge, HoliciiError

REQUEST = "3f2c1d4e-5a6b-4c7d-8e9f-0a1b2c3d4e5f"
OTHER = "11111111-2222-4333-8444-555555555555"
CHAT = "rchat_" + REQUEST
CHOICES = json.loads((Path(__file__).parent / "agent_blocks/examples/choice.json").read_text(encoding="utf-8"))


class ChoiceValidationTest(unittest.TestCase):
    def test_apply_text_and_selected_and_keep_closed_semantics(self):
        block = CHOICES[0]
        for selected, count, answer in (([], 1, "직접 입력: 가"),
                                        (["air", "keep"], 500, "항공으로 500개 긴급 입고, 그대로 두기 · 직접 입력: " + "가" * 500)):
            with self.subTest(selected=selected):
                choice = {**block, "multiple": True, "min": 3, "max": 3}
                values = {"selected": selected, "text": "  " + "가" * count + " "}
                self.assertEqual(agent_blocks_validate.apply_action(choice, "submit", values), f"[선택] {block['question']} → {answer}")
                self.assertEqual((choice["status"], choice["selected"], choice["text"]), ("answered", selected, "가" * count))
                self.assertEqual(agent_blocks_validate.validate([choice]), [])
                with self.assertRaisesRegex(ValueError, "^BLOCK_CLOSED$"):
                    agent_blocks_validate.apply_action(choice, "submit", values)
        legacy = {key: value for key, value in block.items() if key != "free_text"}
        self.assertEqual(agent_blocks_validate.apply_action(legacy, "submit", {"selected": ["keep"]}),
                         f"[선택] {block['question']} → 그대로 두기")
        self.assertNotIn("text", legacy)

    def test_reject_invalid_text_and_invalid_selections_without_updating_the_block(self):
        block = CHOICES[0]
        bad_texts = (None, 3, "", "   ", "가" * 501, "가\n나", "\t가", "가\r", "가\u2028나", "가\u2029나", "\ud800", "가\x7f")
        cases = [(block, {"selected": [], "text": value}) for value in bad_texts]
        cases += [(block, {"selected": picked, "text": "직접 답"}) for picked in (None, [[]], ["unknown"], ["air", "air"], ["air", "keep"])]
        cases += [(choice, {"selected": ["air"], "text": "직접 답"}) for choice in (
            {key: value for key, value in block.items() if key != "free_text"}, {**block, "free_text": False})]
        cases += [({**block, "multiple": True, "min": 2}, {"selected": ["air"]}), (block, {"selected": []})]
        for original, values in cases:
            with self.subTest(values=values):
                choice = dict(original)
                with self.assertRaisesRegex(ValueError, "^VALUES_INVALID$"):
                    agent_blocks_validate.apply_action(choice, "submit", values)
                self.assertEqual(choice, original)

    def test_model_blocks_default_recurses_and_only_server_can_record_text(self):
        base = {key: value for key, value in CHOICES[0].items() if key != "free_text"}
        off, instant = {**base, "id": "off", "free_text": False}, {**base, "id": "instant", "x_instant": True}
        tabs = {"id": "tabs", "type": "tabs", "v": 1, "fallback": "탭 선택",
                "tabs": [{"id": "a", "label": "하나", "blocks": [base, off]},
                         {"id": "b", "label": "둘", "blocks": [{**base, "id": "on", "free_text": True}]}]}
        self.assertEqual(agent_blocks_validate.model_blocks_errors([tabs]), [])
        prepared = agent_blocks_validate.prepare_model_blocks([tabs], "reply-")
        nested = prepared[0]["tabs"][0]["blocks"]
        self.assertEqual([choice["free_text"] for choice in nested], [True, False])
        self.assertIs(prepared[0]["tabs"][1]["blocks"][0]["free_text"], True)
        self.assertNotIn("free_text", base)
        self.assertIs(agent_blocks_validate.with_free_text([instant])[0], instant)
        self.assertNotIn("free_text", instant)
        for text in ("", "모델이 쓴 글"):
            self.assertTrue(any("text" in error for error in agent_blocks_validate.model_blocks_errors([{**base, "text": text}])))
        self.assertEqual(agent_blocks_validate.validate([{**CHOICES[1], "text": "가" * 1000}]), [])
        self.assertTrue(agent_blocks_validate.validate([{**CHOICES[1], "text": "가" * 1001}]))
        self.assertTrue(agent_blocks_validate.validate([{**base, "free_text": 1}]))
        self.assertTrue(agent_blocks_validate.validate([{**base, "v": True}]))


class FakeUpstream:
    """경로별로 (상태, 본문)을 정해 두고, 받은 요청을 기록한다."""

    def __init__(self):
        self.routes, self.seen = {}, []
        owner = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def handle_one(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                content_type = self.headers.get("Content-Type")
                owner.seen.append({"method": self.command, "path": self.path, "auth": self.headers.get("Authorization"),
                                   "type": content_type, "body": json.loads(body) if body and content_type == "application/json" else None,
                                   "raw": body, "headers": dict(self.headers)})
                status, value, headers = owner.routes.get((self.command, self.path), (404, {"error": "NOT_FOUND"}, {}))
                raw = value if isinstance(value, bytes) else json.dumps(value).encode()
                self.send_response(status)
                for key, item in {"Content-Type": "application/json", **headers}.items():
                    self.send_header(key, item)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            do_GET = do_POST = handle_one

            def log_message(self, *args):
                pass

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d" % self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def route(self, method, path, value, status=200, headers=None):
        self.routes[(method, path)] = (status, value, headers or {})

    def close(self):
        self.httpd.shutdown(); self.httpd.server_close()


class HoliciiBridgeTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.upstream = FakeUpstream(); self.addCleanup(self.upstream.close)
        self.config = Path(self.temp.name) / "holicii.json"
        self.write_config({"url": self.upstream.url, "token": "test-token_1"})
        self.bridge = HoliciiBridge(self.config)

    def write_config(self, value, mode=0o600):
        self.config.write_text(json.dumps(value)); self.config.chmod(mode)

    def test_list_detail_send_and_read_keep_the_upstream_shape(self):
        summary = {"id": CHAT, "title": "네이버 브랜드위크 회신", "state": "running", "updatedAt": "2026-11-30T05:00:00.000Z",
                   "lastReplyAt": None, "readThrough": None, "attention": None, "progress": "자료를 확인하는 중", "secret": "x"}
        self.upstream.route("GET", "/v1/app/chats", {"chats": [summary, {"id": "not-a-chat"}, "row"], "extra": 1})
        listed = self.bridge.call("chats")
        self.assertEqual(listed, {"chats": [{key: summary[key] for key in summary if key != "secret"}]})
        self.assertEqual(self.upstream.seen[-1]["auth"], "Bearer test-token_1")

        message = {"requestId": REQUEST, "text": "이번 행사 들어갈 만해?", "at": "2026-11-30T04:59:00.000Z", "state": "completed",
                   "reply": "**두 상품**은 바로 진행할 수 있어요.", "replyAt": "2026-11-30T05:01:00.000Z", "tool": "hidden"}
        blocked = {"requestId": OTHER, "text": "이어서", "at": "2026-11-30T05:02:00.000Z", "state": "blocked", "error": "NATIVE_HERMES_NOT_STARTED"}
        self.upstream.route("GET", "/v1/app/chats/" + CHAT, {"id": CHAT, "title": "t", "state": "blocked", "readThrough": None,
                                                             "attention": "blocked", "messages": [message, blocked]})
        chat = self.bridge.call("chat", query={"id": CHAT})
        self.assertEqual(chat["messages"][0], {key: message[key] for key in message if key != "tool"})
        self.assertEqual(chat["messages"][1]["error"], "NATIVE_HERMES_NOT_STARTED")
        self.assertEqual((chat["attention"], chat["readThrough"]), ("blocked", None))

        self.upstream.route("POST", "/v1/app/messages", {"chatId": CHAT, "requestId": REQUEST, "state": "queued", "duplicate": False})
        sent = self.bridge.call("send", {"request_id": REQUEST, "text": "  새 업무  "})
        self.assertEqual(sent, {"chatId": CHAT, "requestId": REQUEST, "state": "queued", "duplicate": False})
        # 본문은 받은 그대로(공백 포함) 넘긴다: 같은 request_id 재전송이 같은 요청으로 인정되도록.
        self.assertEqual(self.upstream.seen[-1]["body"], {"request_id": REQUEST, "text": "  새 업무  "})
        self.assertEqual(self.upstream.seen[-1]["type"], "application/json")

        self.upstream.route("POST", "/v1/app/read", {"readThrough": "2026-11-30T05:01:00.000Z"})
        self.assertEqual(self.bridge.call("read", {"chat_id": CHAT, "through": "2026-11-30T05:01:00.000Z"}),
                         {"readThrough": "2026-11-30T05:01:00.000Z"})
        self.assertEqual(self.upstream.seen[-1]["body"], {"chat_id": CHAT, "through": "2026-11-30T05:01:00.000Z"})
        # 답이 아직 없는 대화는 readThrough=null이 정상 응답이다(PC·홀릭이 계약). 503으로 바꾸지 않는다.
        self.upstream.route("POST", "/v1/app/read", {"readThrough": None})
        self.assertEqual(self.bridge.call("read", {"chat_id": CHAT, "through": "2026-11-30T05:01:00.000Z"}), {"readThrough": None})

    def chat_with(self, **fields):
        message = {"requestId": REQUEST, "text": "예산 올려 줘", "at": "2026-12-03T11:40:00.000Z", "state": "completed",
                   "reply": "완전한 답(블록 대체본 포함)", "replyAt": "2026-12-03T11:41:00.000Z", **fields}
        self.upstream.route("GET", "/v1/app/chats/" + CHAT, {"id": CHAT, "title": "t", "state": "completed", "messages": [message]})
        self.upstream.route("GET", "/v1/app/chats/" + CHAT + "?blocks=1", {"id": CHAT, "title": "t", "state": "completed", "messages": [message]})
        return message

    def test_valid_blocks_and_body_pass_through_and_the_screen_capability_is_forwarded(self):
        examples = sorted((Path(__file__).parent / "agent_blocks/examples").glob("*.json"))
        extra = json.loads((Path(__file__).parent / "agent_blocks/extra.json").read_text(encoding="utf-8"))
        groups = [json.loads(path.read_text(encoding="utf-8")) for path in examples] + list(extra.values())
        self.assertEqual(len(examples), 8)
        self.assertEqual({block["type"] for group in groups for block in group},
                         {"approval", "receipt", "draft", "choice", "form", "progress", "table", "chart", "metric", "list", "tasks", "tabs", "media"})
        for blocks in groups:
            self.chat_with(body="블록을 뺀 글", blocks=blocks)
            message = self.bridge.call("chat", query={"id": CHAT, "blocks": "1"})["messages"][0]
            self.assertEqual((message["reply"], message["body"], message["blocks"]), ("완전한 답(블록 대체본 포함)", "블록을 뺀 글", blocks))
            self.assertEqual(self.upstream.seen[-1]["path"], "/v1/app/chats/" + CHAT + "?blocks=1")
        # 화면이 알리지 않으면 지금처럼 쿼리 없이 읽는다. 다른 값·다른 쿼리는 받지 않는다.
        self.bridge.call("chat", query={"id": CHAT})
        self.assertEqual(self.upstream.seen[-1]["path"], "/v1/app/chats/" + CHAT)
        for query in ({"id": CHAT, "blocks": "0"}, {"id": CHAT, "blocks": "1", "x": "1"}, {"blocks": "1"}):
            with self.assertRaises(ValueError):
                self.bridge.call("chat", query=query)
        # body가 없으면 blocks만 싣는다(화면은 reply를 쓴다).
        self.chat_with(blocks=groups[0])
        self.assertNotIn("body", self.bridge.call("chat", query={"id": CHAT})["messages"][0])

    def test_mixed_versions_keep_known_approval_and_strip_unknown_actions(self):
        good = json.loads((Path(__file__).parent / "agent_blocks/examples/approval.json").read_text(encoding="utf-8"))[0]
        future = dict(good, id="future", v=2)
        self.chat_with(body="본문", blocks=[good, future])
        message = self.bridge.call("chat", query={"id": CHAT, "blocks": "1"})["messages"][0]
        self.assertEqual(message["body"], "본문")
        self.assertEqual(message["blocks"], [good, {"type": "fallback", "v": 2, "id": "future", "fallback": good["fallback"]}])
        self.assertFalse(holicii_bridge.valid_blocks(message["blocks"]))
        self.assertFalse(holicii_bridge.display_blocks([good, dict(good, v=2)]))

    def test_invalid_blocks_drop_blocks_and_body_and_keep_the_reply(self):
        good = json.loads((Path(__file__).parent / "agent_blocks/examples/approval.json").read_text(encoding="utf-8"))[0]
        broken = [
            [{**good, "type": "hologram"}], [{**good, "v": 2}], [{**good, "color": "red"}], [{key: good[key] for key in good if key != "fallback"}],
            [good, dict(good)], [{**good, "status": "maybe"}], [good] * 13, [], "blocks", {"id": "b1"}, [None], [["nested"]],
            [{"id": "t", "type": "tabs", "v": 1, "fallback": "f", "tabs": [{"id": "a", "label": "a", "blocks": [None]}, {"id": "b", "label": "b", "blocks": [good]}]}],
        ]
        for blocks in broken:
            self.chat_with(body="블록을 뺀 글", blocks=blocks)
            message = self.bridge.call("chat", query={"id": CHAT, "blocks": "1"})["messages"][0]
            self.assertEqual(message["reply"], "완전한 답(블록 대체본 포함)")
            self.assertNotIn("blocks", message, blocks)
            self.assertNotIn("body", message, blocks)
        # 블록 없이 body만 온 답, 답이 아직 없는 글의 블록도 싣지 않는다.
        self.chat_with(body="블록을 뺀 글")
        self.assertNotIn("body", self.bridge.call("chat", query={"id": CHAT})["messages"][0])
        self.upstream.route("GET", "/v1/app/chats/" + CHAT, {"id": CHAT, "messages": [
            {"requestId": REQUEST, "text": "a", "state": "running", "blocks": [good], "body": "b"}]})
        self.assertEqual(set(self.bridge.call("chat", query={"id": CHAT})["messages"][0]), {"requestId", "text", "at", "state"})

    def test_action_is_validated_relayed_and_the_answer_is_cleaned(self):
        good = json.loads((Path(__file__).parent / "agent_blocks/examples/approval.json").read_text(encoding="utf-8"))[0]
        body = {"request_id": REQUEST, "chat_id": CHAT, "block_id": "ap1", "action": "approve"}
        updated = {**good, "status": "running", "actions": []}
        self.upstream.route("POST", "/v1/app/actions", {"ok": True, "block": updated, "requestId": OTHER, "state": "queued", "ledger": "hidden"})
        self.assertEqual(self.bridge.call("action", body),
                         {"chatId": CHAT, "requestId": OTHER, "state": "queued", "duplicate": False, "ok": True, "block": updated})
        self.assertEqual((self.upstream.seen[-1]["method"], self.upstream.seen[-1]["path"], self.upstream.seen[-1]["body"]), ("POST", "/v1/app/actions", body))
        # 값은 받은 그대로 넘긴다(서버가 블록의 규칙으로 다시 검사한다).
        form = {**body, "block_id": "fm1", "action": "submit", "values": {"qty": 500, "way": "air", "ok": True, "tags": ["a"]}}
        self.upstream.route("POST", "/v1/app/actions", {"ok": True, "chatId": CHAT, "duplicate": True})
        self.assertEqual(self.bridge.call("action", form), {"chatId": CHAT, "requestId": None, "state": None, "duplicate": True, "ok": True})
        self.assertEqual(self.upstream.seen[-1]["body"], form)
        answered = CHOICES[1]
        choice = {**body, "block_id": answered["id"], "action": "submit",
                  "values": {"selected": answered["selected"], "text": answered["text"]}}
        self.upstream.route("POST", "/v1/app/actions", {"ok": True, "block": answered})
        self.assertEqual(self.bridge.call("action", choice)["block"], answered)
        self.assertEqual(self.upstream.seen[-1]["body"], choice)
        # 돌려준 블록이 검증에 실패하거나 누른 블록이 아니면 block만 뺀다.
        for block in ({**updated, "status": "maybe"}, {**updated, "id": "other"}, "block", {**updated, "v": 2}):
            self.upstream.route("POST", "/v1/app/actions", {"ok": False, "block": block, "requestId": "not-a-uuid", "state": "odd"})
            self.assertEqual(self.bridge.call("action", body), {"chatId": CHAT, "requestId": None, "state": None, "duplicate": False, "ok": False})
        # ok가 없거나 다른 대화의 결과면 판단하지 않는다(화면은 같은 요청 ID로 다시 보낸다).
        for answer in ({}, {"ok": "yes"}, {"ok": True, "chatId": "rchat_" + OTHER}):
            self.upstream.route("POST", "/v1/app/actions", answer)
            with self.assertRaises(HoliciiError) as caught:
                self.bridge.call("action", body)
            self.assertEqual((caught.exception.status, caught.exception.payload), (503, {"error": "HOLICII_UNAVAILABLE"}))
        self.upstream.route("POST", "/v1/app/actions", {"error": "RYAN_APP_BLOCK_CLOSED"}, 409)
        with self.assertRaises(HoliciiError) as caught:
            self.bridge.call("action", body)
        self.assertEqual((caught.exception.status, caught.exception.payload), (409, {"error": "RYAN_APP_BLOCK_CLOSED"}))
        # 형식이 어긋난 요청은 업스트림에 보내지 않는다.
        count = len(self.upstream.seen)
        for bad in (None, {}, {**body, "extra": 1}, {**body, "request_id": "x"}, {**body, "chat_id": "chat"}, {**body, "block_id": "a b"},
                    {**body, "block_id": "x" * 41}, {**body, "action": "Approve"}, {**body, "action": "run script"}, {**body, "values": ["a"]},
                    {**body, "values": None}, {**body, "values": {"text": "가" * 7000}}, {**body, "values": {"n": float("nan")}},
                    {key: body[key] for key in body if key != "block_id"}):
            with self.assertRaises(ValueError):
                self.bridge.call("action", bad)
        with self.assertRaises(ValueError):
            self.bridge.call("action", body, {"id": CHAT})
        self.assertEqual(len(self.upstream.seen), count)

    def test_upstream_4xx_keeps_status_and_code_but_401_becomes_503(self):
        body = {"request_id": REQUEST, "chat_id": CHAT, "text": "다른 내용"}
        for status, code in ((409, "RYAN_APP_REQUEST_CONFLICT"), (404, "RYAN_APP_CHAT_NOT_FOUND"), (413, "RYAN_APP_TEXT_TOO_LARGE"), (429, "RATE_LIMIT")):
            self.upstream.route("POST", "/v1/app/messages", {"error": code}, status)
            with self.assertRaises(HoliciiError) as caught:
                self.bridge.call("send", body)
            self.assertEqual((caught.exception.status, caught.exception.payload), (status, {"error": code}))
        # 하던일 화면은 401을 '보드 로그인 필요'로 읽어 보드를 잠근다. 홀릭이 토큰 거절은 503으로 바꾸고 코드만 남긴다.
        self.upstream.route("GET", "/v1/app/chats", {"error": "AUTH_REQUIRED"}, 401)
        with self.assertRaises(HoliciiError) as caught:
            self.bridge.call("chats")
        self.assertEqual((caught.exception.status, caught.exception.payload), (503, {"error": "AUTH_REQUIRED"}))
        # 코드 형식이 아니면 상태만 보존한다.
        self.upstream.route("GET", "/v1/app/chats", {"error": "<script>"}, 400)
        with self.assertRaises(HoliciiError) as caught:
            self.bridge.call("chats")
        self.assertEqual((caught.exception.status, caught.exception.payload), (400, {"error": "HOLICII_REQUEST_REFUSED"}))

    def test_connection_failures_bad_answers_5xx_and_redirects_are_503(self):
        def unavailable(operation="chats", data=None, query=None):
            with self.assertRaises(HoliciiError) as caught:
                self.bridge.call(operation, data, query)
            self.assertEqual(caught.exception.status, 503)
            return caught.exception.payload
        self.upstream.route("GET", "/v1/app/chats", {"error": "INTERNAL_ERROR"}, 500)
        self.assertEqual(unavailable(), {"error": "INTERNAL_ERROR"})
        self.upstream.route("GET", "/v1/app/chats", b"not json")
        self.assertEqual(unavailable(), {"error": "HOLICII_UNAVAILABLE"})
        self.upstream.route("GET", "/v1/app/chats", ["list"])
        unavailable()
        self.upstream.route("GET", "/v1/app/chats", {"chats": "nope"})
        unavailable()
        # 다른 대화의 상세나 이 요청이 아닌 접수 결과는 판단하지 않는다.
        self.upstream.route("GET", "/v1/app/chats/" + CHAT, {"id": "rchat_" + OTHER, "messages": []})
        unavailable("chat", query={"id": CHAT})
        self.upstream.route("POST", "/v1/app/messages", {"chatId": CHAT, "requestId": OTHER, "state": "queued"})
        unavailable("send", {"request_id": REQUEST, "text": "a"})
        self.upstream.route("POST", "/v1/app/read", {"readThrough": 5})
        unavailable("read", {"chat_id": CHAT, "through": "2026-11-30T05:01:00.000Z"})
        # 리다이렉트는 따라가지 않는다(토큰이 다른 주소로 가지 않게).
        self.upstream.route("GET", "/v1/app/chats", {}, 302, {"Location": self.upstream.url + "/elsewhere"})
        before = len(self.upstream.seen)
        unavailable()
        self.assertEqual([item["path"] for item in self.upstream.seen[before:]], ["/v1/app/chats"])
        # 닫힌 포트: 연결 실패.
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0)); port = probe.getsockname()[1]
        self.write_config({"url": "http://127.0.0.1:%d" % port, "token": "test-token_1"})
        self.assertEqual(unavailable(), {"error": "HOLICII_UNAVAILABLE"})

    def test_invalid_requests_are_refused_before_any_upstream_call(self):
        bad = [("send", {"request_id": "request-123456", "text": "a"}, None),
               ("send", {"request_id": REQUEST.upper(), "text": "a"}, None),
               ("send", {"request_id": REQUEST, "text": "   "}, None),
               ("send", {"request_id": REQUEST, "text": "가" * 2700}, None),  # 8000바이트 초과(UTF-8 3바이트)
               ("send", {"request_id": REQUEST, "text": "a", "chat_id": "rchat_x"}, None),
               ("send", {"request_id": REQUEST, "text": "a", "extra": 1}, None),
               ("read", {"chat_id": CHAT, "through": 1764478800}, None),
               ("read", {"chat_id": CHAT, "through": "2026-11-30"}, None),
               ("read", {"chat_id": CHAT}, None),
               ("chat", None, {"id": "../v1/app/chats"}),
               ("chat", None, {"id": CHAT, "x": "1"}),
               ("chats", None, {"x": "1"}),
               ("other", None, None)]
        for operation, data, query in bad:
            with self.assertRaises(ValueError, msg=(operation, data, query)):
                self.bridge.call(operation, data, query)
        self.assertEqual(self.upstream.seen, [])
        # 한도 안(한글 2,666자 = 7,998바이트)은 통과한다.
        self.upstream.route("POST", "/v1/app/messages", {"chatId": CHAT, "requestId": REQUEST, "state": "queued", "duplicate": False})
        self.assertLessEqual(len(("가" * 2666).encode()), holicii_bridge.MAX_TEXT_BYTES)
        self.assertEqual(self.bridge.call("send", {"request_id": REQUEST, "text": "가" * 2666})["chatId"], CHAT)

    def test_attachments_are_enabled_only_on_the_beuring_bridge(self):
        body = {"request_id": REQUEST, "text": "내용", "attachments": [OTHER]}
        with self.assertRaises(ValueError):
            self.bridge.call("send", body)
        with self.assertRaises(ValueError):
            self.bridge.call("upload", b"doc", {"X-File-Name": "doc.txt", "X-Upload-Id": OTHER})
        beuring = HoliciiBridge(self.config, attachments=True)
        for ids in (None, OTHER, [REQUEST.upper()], [True], [{}], [OTHER, OTHER],
                    [f"aaaaaaaa-bbbb-4ccc-8ddd-{i:012x}" for i in range(11)]):
            with self.subTest(ids=ids), self.assertRaises(ValueError):
                beuring.call("send", {**body, "attachments": ids})
        self.assertEqual(self.upstream.seen, [])

    def test_attachment_metadata_is_filtered_and_limited(self):
        row = {"requestId": REQUEST, "attachments": [
            {"name": "자료.txt", "size": 0, "path": "hidden"},
            {"name": "x", "size": True}, {"name": "x", "size": -1}, {"name": "x", "size": 1.0},
            {"name": "", "size": 1}, {"name": "a" * 1025, "size": 1}, {"name": "x", "size": 20 * 1024 * 1024 + 1},
            {"name": "folder/file.txt", "size": 1}, {"name": "x", "size": "1"},
            {"name": "끝.txt", "size": 10}, {"name": "제외.txt", "size": 5},
        ]}
        self.assertNotIn("attachments", holicii_bridge.clean_message(row))
        self.assertEqual(holicii_bridge.clean_message(row, attachments=True)["attachments"],
                         [{"name": "자료.txt", "size": 0}, {"name": "끝.txt", "size": 10}])
        self.assertNotIn("attachments", holicii_bridge.clean_message({**row, "attachments": [None]}, attachments=True))

    def test_stop_forwards_request_id_and_keeps_the_contract_states(self):
        for state in ("stopping", "stopped", "not_running", "final"):
            self.upstream.route("POST", "/v1/app/stop", {"requestId": REQUEST, "state": state, "extra": 1})
            self.assertEqual(self.bridge.call("stop", {"request_id": REQUEST}), {"requestId": REQUEST, "state": state})
            self.assertEqual(self.upstream.seen[-1]["body"], {"request_id": REQUEST})
            self.assertEqual(self.upstream.seen[-1]["auth"], "Bearer test-token_1")
        # 없는 메시지(404)·형식 오류(400)·요청 많음(429)은 상태와 코드를 그대로 전달한다.
        for status, code in ((404, "RYAN_APP_MESSAGE_NOT_FOUND"), (400, "RYAN_APP_REQUEST_INVALID"), (429, "RATE_LIMIT")):
            self.upstream.route("POST", "/v1/app/stop", {"error": code}, status)
            with self.assertRaises(HoliciiError) as caught:
                self.bridge.call("stop", {"request_id": REQUEST})
            self.assertEqual((caught.exception.status, caught.exception.payload), (status, {"error": code}))
        # 401·5xx·다른 요청의 결과·모르는 state·연결 실패는 503이다.
        for value, status in (({"error": "AUTH_REQUIRED"}, 401), ({"error": "INTERNAL_ERROR"}, 500),
                              ({"requestId": OTHER, "state": "stopping"}, 200), ({"requestId": REQUEST, "state": "cancelled"}, 200),
                              ({"requestId": REQUEST}, 200)):
            self.upstream.route("POST", "/v1/app/stop", value, status)
            with self.assertRaises(HoliciiError) as caught:
                self.bridge.call("stop", {"request_id": REQUEST})
            self.assertEqual(caught.exception.status, 503, value)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0)); port = probe.getsockname()[1]
        self.write_config({"url": "http://127.0.0.1:%d" % port, "token": "test-token_1"})
        with self.assertRaises(HoliciiError) as caught:
            self.bridge.call("stop", {"request_id": REQUEST})
        self.assertEqual(caught.exception.payload, {"error": "HOLICII_UNAVAILABLE"})

    def test_invalid_stop_requests_are_refused_before_any_upstream_call(self):
        for data, query in (({}, None), ({"request_id": "x"}, None), ({"request_id": REQUEST.upper()}, None),
                            ({"request_id": REQUEST, "chat_id": CHAT}, None), (None, None), ({"request_id": REQUEST}, {"x": "1"})):
            with self.assertRaises(ValueError, msg=data):
                self.bridge.call("stop", data, query)
        self.assertEqual(self.upstream.seen, [])

    def test_started_at_is_kept_only_for_running_messages(self):
        started = "2026-12-01T05:00:00.000Z"
        rows = [{"requestId": REQUEST, "text": "a", "at": started, "state": "running", "startedAt": started},
                {"requestId": OTHER, "text": "b", "at": started, "state": "queued", "startedAt": started},
                {"requestId": "aaaaaaaa-bbbb-4ccc-8ddd-000000000001", "text": "c", "at": started, "state": "running", "startedAt": "어제"},
                {"requestId": "aaaaaaaa-bbbb-4ccc-8ddd-000000000002", "text": "d", "at": started, "state": "unknown",
                 "error": "RYAN_APP_STOPPED", "startedAt": started}]
        self.upstream.route("GET", "/v1/app/chats/" + CHAT, {"id": CHAT, "title": "t", "state": "running", "messages": rows})
        messages = self.bridge.call("chat", query={"id": CHAT})["messages"]
        self.assertEqual([item.get("startedAt") for item in messages], [started, None, None, None])
        self.assertEqual(messages[3]["error"], "RYAN_APP_STOPPED")

    def test_config_file_is_owner_only_regular_and_well_formed(self):
        self.assertTrue(self.bridge.enabled())
        missing = HoliciiBridge(Path(self.temp.name) / "none.json")
        self.assertFalse(missing.enabled())
        with self.assertRaises(ValueError):
            missing.call("chats")
        self.config.chmod(0o644)
        with self.assertRaises(ValueError):
            self.bridge.enabled()
        self.config.chmod(0o600)
        link = Path(self.temp.name) / "link.json"
        os.symlink(self.config, link)
        with self.assertRaises(ValueError):
            HoliciiBridge(link).enabled()
        for value in ({"url": self.upstream.url}, {"url": self.upstream.url, "token": "t", "extra": 1},
                      {"url": "http://example.invalid", "token": "t"},  # 평문 http는 루프백만
                      {"url": "https://user:pw@example.invalid", "token": "t"},
                      {"url": "https://example.invalid/v1", "token": "t"},
                      {"url": "ftp://example.invalid", "token": "t"},
                      {"url": "https://example.invalid", "token": "has space"}):
            self.write_config(value)
            with self.assertRaises(ValueError, msg=value):
                self.bridge.enabled()
        self.config.write_text("{")
        with self.assertRaises(ValueError):
            self.bridge.enabled()
        self.write_config({"url": "https://example.invalid", "token": "t"})
        self.assertTrue(self.bridge.enabled())
        self.assertEqual(self.upstream.seen, [])


if __name__ == "__main__":
    unittest.main()
