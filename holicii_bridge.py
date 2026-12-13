"""라이언 전용 에이전트 진입점: 하던일 /api/holicii* 를 홀릭이 issuer v1(/v1/app/*)로, /api/beuring* 를 뷰링이 PC 앱
프로세스 v1(같은 계약, 라이언 2026-12-02)로 중계한다. 첨부 업로드와 입력 첨부는 뷰링이에서만 연다.

설정 파일 하나(소유자 본인·0600·링크 아님)에 issuer 주소와 토큰을 둔다. 응답은 알려진 칸만 골라 업스트림과 같은
모양으로 돌려준다(하던일 웹과 라이언원 앱이 같은 JSON을 쓴다). 업스트림 4xx는 그 상태와 코드를 보존하고, 연결
실패·잘못된 응답·5xx는 503으로 바꾼다. 업스트림 401은 503으로 바꾼다: 하던일 화면은 401을 '보드 로그인 필요'로
읽어 보드 전체를 잠그기 때문이다(코드는 그대로 전달한다).
"""
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

import agent_blocks_validate


# 홀릭이 ryan-app.mjs와 같은 형식(요청 ID는 UUID, 대화 ID는 rchat_<UUID>, 토큰은 Bearer 값 규칙).
UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
REQUEST_ID = re.compile(UUID + r"\Z")
CHAT_ID = re.compile(r"rchat_" + UUID + r"\Z")
TOKEN = re.compile(r"[A-Za-z0-9_-]{1,200}\Z")
CODE = re.compile(r"[A-Z][A-Z0-9_]{1,100}\Z")
# 업스트림이 보내는 시각은 Date.toISOString() 형식이다.
ISO = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z\Z")
STATES = ("queued", "running", "completed", "unknown", "blocked")
ATTENTION = ("unknown", "blocked", "unread")
STOP_STATES = ("stopping", "stopped", "not_running", "final")  # /v1/app/stop 응답 state(계약의 네 값)
MAX_TEXT_BYTES = 8000  # 업스트림 RYAN_APP_TEXT_TOO_LARGE 기준(앞뒤 공백 제외, UTF-8)
MAX_RESPONSE = 8 * 1024 * 1024
UNAVAILABLE = "HOLICII_UNAVAILABLE"
SCREENS = ("ready", "locked", "unavailable")  # 뷰링이 /v1/health의 screen(화면 작업 가능 여부)
# 에이전트 공통 블록 v1(agent-ui-blocks.schema.json): 답에 실린 blocks와 블록 조작(/v1/app/actions)의 형식.
BLOCK_SCHEMA = agent_blocks_validate.load()
BLOCK_ID = re.compile(r"[A-Za-z0-9_-]{1,40}\Z")
ACTION_ID = re.compile(r"[a-z][a-z0-9_]{0,31}\Z")
MAX_VALUES_BYTES = 20000  # 조작에 실어 보내는 값(폼 입력 등)의 JSON 크기 한도
# 결과 파일(뷰링이 계약 2026-12-04): 끝난 답에 실린 파일 목록과 /v1/app/files/<대화>/<요청>/<파일> 본문 조회.
FILE_ID = re.compile(r"[0-9a-f]{16}\Z")
FILE_KINDS = ("markdown", "text", "csv", "json", "other")
MAX_FILES = 20
MAX_FILE_NAME = 180
MAX_FILE_TEXT = 400000
MAX_UPLOAD_BYTES = 20 * 1024 * 1024
MAX_UPLOAD_NAME = 1024
MAX_ATTACHMENTS = 10
UPLOAD_TIMEOUT = 60


class HoliciiError(Exception):
    """상태 코드와 응답 본문을 그대로 화면에 돌려줄 오류."""

    def __init__(self, status, code):
        super().__init__(code)
        self.status, self.payload = status, {"error": code}


class _NoRedirect(HTTPRedirectHandler):
    # 리다이렉트를 따라가면 토큰이 다른 주소로 갈 수 있다. 3xx는 HTTPError로 받아 503으로 바꾼다.
    def redirect_request(self, *args, **kwargs):
        return None


# 환경 변수의 프록시도 쓰지 않는다(tailnet 주소로 바로 간다).
OPENER = build_opener(ProxyHandler({}), _NoRedirect)


def iso(value):
    return value if isinstance(value, str) and ISO.fullmatch(value) else None


def text(value, limit):
    return value if isinstance(value, str) and len(value) <= limit else ""


def state_of(value):
    return value if value in STATES else "unknown"


def attention_of(value):
    return value if value in ATTENTION else None


def valid_blocks(blocks):
    """스키마를 통과한 비어 있지 않은 블록 목록인가. 검증기가 예상 밖 모양에서 멈춰도 통과시키지 않는다."""
    if not isinstance(blocks, list) or not blocks:
        return False
    try:
        return not agent_blocks_validate.validate(blocks, BLOCK_SCHEMA)
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        return False


def display_blocks(rows):
    """Keep unknown versions as inert text. Never relax action validation."""
    if valid_blocks(rows):
        return rows
    if not isinstance(rows, list) or not 1 <= len(rows) <= 12:
        return []
    known = {item["$ref"].split("/")[-1] for item in BLOCK_SCHEMA["items"]["oneOf"]}
    def convert(row, check):
        if not isinstance(row, dict):
            return None
        kind, version = row.get("type"), row.get("v")
        if not isinstance(kind, str) or type(version) is not int or version < 1:
            return None
        if version > 1 or kind not in known:
            safe = dict(id=row.get("id"), fallback=row.get("fallback"))
            if check:
                return dict(safe, type="metric", v=1, items=[dict(label="", value="")])
            return dict(safe, type="fallback", v=2)
        if kind == "tabs" and isinstance(row.get("tabs"), list):
            return dict(row, tabs=[dict(t, blocks=[convert(b, check) for b in t["blocks"]])
                if isinstance(t, dict) and isinstance(t.get("blocks"), list) else t for t in row["tabs"]])
        return row
    try:
        if valid_blocks([convert(b, True) for b in rows]):
            safe = [convert(b, False) for b in rows]
            return safe if any(b["v"] == 1 for b in safe) else []
    except RecursionError:
        pass
    return []


def file_meta(row):
    """파일 한 건의 알려진 칸(id·name·size·kind). 형식이 틀리면 None."""
    if not isinstance(row, dict):
        return None
    ident, name, size, kind = row.get("id"), row.get("name"), row.get("size"), row.get("kind")
    if not isinstance(ident, str) or not FILE_ID.fullmatch(ident) or not isinstance(name, str) or len(name) > MAX_FILE_NAME or \
            type(size) is not int or size < 0 or kind not in FILE_KINDS:
        return None
    return {"id": ident, "name": name, "size": size, "kind": kind}


def clean_files(rows):
    # 앞에서 20개까지만 보고 형식이 맞는 항목만 남긴다(틀린 항목은 버린다).
    if not isinstance(rows, list):
        return []
    return [item for item in map(file_meta, rows[:MAX_FILES]) if item]


def clean_summary(row):
    item = {"id": row["id"], "title": text(row.get("title"), 200), "state": state_of(row.get("state")),
            "updatedAt": iso(row.get("updatedAt")), "lastReplyAt": iso(row.get("lastReplyAt")),
            "readThrough": iso(row.get("readThrough")), "attention": attention_of(row.get("attention"))}
    if isinstance(row.get("progress"), str) and row["progress"].strip():
        item["progress"] = row["progress"][:1200]
    return item


def clean_list(result, unavailable=UNAVAILABLE):
    rows = result.get("chats")
    if not isinstance(rows, list):
        raise HoliciiError(503, unavailable)
    return {"chats": [clean_summary(row) for row in rows[:200]
                      if isinstance(row, dict) and isinstance(row.get("id"), str) and CHAT_ID.fullmatch(row["id"])]}


def attachment_meta(row):
    if not isinstance(row, dict):
        return None
    name, size = row.get("name"), row.get("size")
    if not isinstance(name, str) or not 0 < len(name) <= MAX_UPLOAD_NAME or "/" in name or "\\" in name or \
            type(size) is not int or not 0 <= size <= MAX_UPLOAD_BYTES:
        return None
    return {"name": name, "size": size}


def clean_message(row, attachments=False):
    item = {"requestId": row["requestId"], "text": text(row.get("text"), 100000), "at": iso(row.get("at")),
            "state": state_of(row.get("state"))}
    if isinstance(row.get("progress"), str) and row["progress"].strip():
        item["progress"] = row["progress"][:1200]
    # 실행 중일 때만 처음 시작한 시각을 넣는다(경과 시간 표시용). 구버전 issuer는 보내지 않는다.
    if item["state"] == "running" and iso(row.get("startedAt")):
        item["startedAt"] = row["startedAt"]
    if isinstance(row.get("reply"), str):
        item["reply"] = row["reply"][:400000]
        item["replyAt"] = iso(row.get("replyAt"))
        # 블록(공통 블록 v1)은 검증을 통과할 때만 싣고, body(블록 대체본을 뺀 글)는 블록과 함께만 싣는다.
        # 통과하지 못하면 둘 다 빼서 화면이 완전한 답(reply)만 보여 주게 한다.
        if blocks := display_blocks(row.get("blocks")):
            item["blocks"] = blocks
            if isinstance(row.get("body"), str):
                item["body"] = row["body"][:400000]
    if isinstance(row.get("error"), str) and CODE.fullmatch(row["error"]):
        item["error"] = row["error"]
    # 결과 파일은 끝난 답에만 싣는다. 남는 항목이 없으면 키를 두지 않는다.
    files = clean_files(row.get("files")) if item["state"] == "completed" else []
    if files:
        item["files"] = files
    rows = row.get("attachments")
    if attachments and isinstance(rows, list):
        cleaned = [meta for meta in map(attachment_meta, rows[:MAX_ATTACHMENTS]) if meta]
        if cleaned:
            item["attachments"] = cleaned
    return item


def clean_chat(result, chat_id, unavailable=UNAVAILABLE, attachments=False):
    rows = result.get("messages")
    if result.get("id") != chat_id or not isinstance(rows, list):
        raise HoliciiError(503, unavailable)
    return {"id": chat_id, "title": text(result.get("title"), 200), "state": state_of(result.get("state")),
            "readThrough": iso(result.get("readThrough")), "attention": attention_of(result.get("attention")),
            "messages": [clean_message(row, attachments) for row in rows[:500]
                         if isinstance(row, dict) and isinstance(row.get("requestId"), str) and REQUEST_ID.fullmatch(row["requestId"])]}


def clean_sent(result, data, unavailable=UNAVAILABLE):
    chat, request = result.get("chatId"), result.get("requestId")
    # 접수 결과가 이 요청의 것이 아니면 판단하지 않는다(전송 여부 불명 → 화면이 같은 ID로 다시 확인한다).
    if not isinstance(chat, str) or not CHAT_ID.fullmatch(chat) or request != data["request_id"] or \
            data.get("chat_id") and chat != data["chat_id"]:
        raise HoliciiError(503, unavailable)
    return {"chatId": chat, "requestId": request, "state": state_of(result.get("state")), "duplicate": result.get("duplicate") is True}


def clean_read(result, unavailable=UNAVAILABLE):
    # 답이 아직 없는 대화는 readThrough=null이 정상이다(홀릭이·뷰링이 계약). 그 밖에 시각이 아닌 값만 거부한다.
    value = result.get("readThrough")
    if value is None and "readThrough" in result:
        return {"readThrough": None}
    through = iso(value)
    if through is None:
        raise HoliciiError(503, unavailable)
    return {"readThrough": through}


def clean_stopped(result, data, unavailable=UNAVAILABLE):
    # 이 요청의 결과가 아니거나 모르는 state면 판단하지 않는다(화면은 결과 불명으로 보고 같은 request_id로만 다시 보낸다).
    if result.get("requestId") != data["request_id"] or result.get("state") not in STOP_STATES:
        raise HoliciiError(503, unavailable)
    return {"requestId": data["request_id"], "state": result["state"]}


def clean_action(result, data, unavailable=UNAVAILABLE):
    # ok가 참·거짓이 아니거나 다른 대화의 결과면 판단하지 않는다(화면은 결과 불명으로 보고 같은 request_id로만 다시 보낸다).
    chat = result.get("chatId")
    if not isinstance(result.get("ok"), bool) or chat is not None and chat != data["chat_id"]:
        raise HoliciiError(503, unavailable)
    # requestId는 보낸 request_id가 아니라 이 조작이 새로 시작한 차례다(없을 수 있다).
    started = result.get("requestId")
    item = {"chatId": data["chat_id"], "requestId": started if isinstance(started, str) and REQUEST_ID.fullmatch(started) else None,
            "state": result.get("state") if result.get("state") in STATES else None,
            "duplicate": result.get("duplicate") is True, "ok": result["ok"]}
    # 갱신된 블록은 누른 그 블록이고 스키마를 통과할 때만 돌려준다(아니면 화면이 대화를 다시 읽어 맞춘다).
    block = result.get("block")
    if isinstance(block, dict) and block.get("id") == data["block_id"] and valid_blocks([block]):
        item["block"] = block
    return item


def clean_file(result, file_id, unavailable=UNAVAILABLE):
    # 요청한 파일의 응답이 아니거나 형식이 틀리면 판단하지 않는다.
    meta, body, truncated = file_meta(result), result.get("text"), result.get("truncated")
    if meta is None or meta["id"] != file_id or not isinstance(body, str) or len(body) > MAX_FILE_TEXT or \
            not isinstance(truncated, bool):
        raise HoliciiError(503, unavailable)
    return {**meta, "text": body, "truncated": truncated}


def clean_health(result, unavailable=UNAVAILABLE):
    # ok가 참일 때만 연결된 것으로 본다. 모르는 screen 값은 화면 작업 불가로 읽는다.
    if result.get("ok") is not True:
        raise HoliciiError(503, unavailable)
    version = result.get("version")
    return {"ok": True, "version": version if isinstance(version, str) and len(version) <= 100 else "",
            "screen": result.get("screen") if result.get("screen") in SCREENS else "unavailable"}


def validate_send(data, attachments=False):
    allowed = {"request_id", "chat_id", "text"}
    if attachments:
        allowed.add("attachments")
    if not isinstance(data, dict) or not {"request_id", "text"} <= set(data) or set(data) - allowed:
        raise ValueError("업무 내용과 요청 ID를 확인해 주세요.")
    if not isinstance(data["request_id"], str) or not REQUEST_ID.fullmatch(data["request_id"]):
        raise ValueError("요청 ID를 확인해 주세요.")
    chat = data.get("chat_id")
    if chat is not None and (not isinstance(chat, str) or not CHAT_ID.fullmatch(chat)):
        raise ValueError("대화를 다시 선택해 주세요.")
    if not isinstance(data["text"], str) or not data["text"].strip():
        raise ValueError("업무 내용을 적어 주세요.")
    if len(data["text"].strip().encode()) > MAX_TEXT_BYTES:
        raise ValueError("업무 내용이 너무 길어요. 나눠서 보내 주세요.")
    # 본문은 받은 그대로 넘긴다(같은 요청 ID의 재전송이 업스트림에서 같은 요청으로 인정되도록).
    body = {"request_id": data["request_id"], "text": data["text"], **({"chat_id": chat} if chat else {})}
    if "attachments" in data:
        ids = data["attachments"]
        if not isinstance(ids, list) or len(ids) > MAX_ATTACHMENTS or \
                any(not isinstance(ident, str) or not REQUEST_ID.fullmatch(ident) for ident in ids) or \
                len(set(ids)) != len(ids):
            raise ValueError("첨부 파일을 다시 선택해 주세요.")
        body["attachments"] = ids
    return body


def validate_read(data):
    if not isinstance(data, dict) or set(data) != {"chat_id", "through"}:
        raise ValueError("읽음 표시 요청을 확인해 주세요.")
    if not isinstance(data["chat_id"], str) or not CHAT_ID.fullmatch(data["chat_id"]):
        raise ValueError("대화를 다시 선택해 주세요.")
    if iso(data["through"]) is None:
        raise ValueError("읽은 시각을 확인해 주세요.")
    return dict(data)


def validate_stop(data):
    if not isinstance(data, dict) or set(data) != {"request_id"}:
        raise ValueError("중지 요청을 확인해 주세요.")
    if not isinstance(data["request_id"], str) or not REQUEST_ID.fullmatch(data["request_id"]):
        raise ValueError("요청 ID를 확인해 주세요.")
    return dict(data)


def validate_action(data):
    if not isinstance(data, dict) or not {"request_id", "chat_id", "block_id", "action"} <= set(data) or \
            set(data) - {"request_id", "chat_id", "block_id", "action", "values"}:
        raise ValueError("조작 요청을 확인해 주세요.")
    if not isinstance(data["request_id"], str) or not REQUEST_ID.fullmatch(data["request_id"]):
        raise ValueError("요청 ID를 확인해 주세요.")
    if not isinstance(data["chat_id"], str) or not CHAT_ID.fullmatch(data["chat_id"]):
        raise ValueError("대화를 다시 선택해 주세요.")
    if not isinstance(data["block_id"], str) or not BLOCK_ID.fullmatch(data["block_id"]) or \
            not isinstance(data["action"], str) or not ACTION_ID.fullmatch(data["action"]):
        raise ValueError("조작 요청을 확인해 주세요.")
    if "values" in data:
        values = data["values"]
        try:
            size = len(json.dumps(values, ensure_ascii=False, allow_nan=False).encode())
        except (TypeError, ValueError, RecursionError):
            size = None
        if not isinstance(values, dict) or size is None or size > MAX_VALUES_BYTES:
            raise ValueError("입력한 값을 확인해 주세요.")
    # 받은 그대로 넘긴다(같은 요청 ID의 재전송이 업스트림에서 같은 조작으로 인정되도록).
    return dict(data)


def valid_url(value):
    if not isinstance(value, str) or len(value) > 300:
        return False
    try:
        parts = urlsplit(value)
        host, port = parts.hostname, parts.port
    except ValueError:
        return False
    if not host or parts.username or parts.password or parts.query or parts.fragment or parts.path not in ("", "/"):
        return False
    if parts.scheme == "https":
        return True
    # 평문 http는 같은 기기 안(시험용 가짜 업스트림)에서만 허용한다. 토큰이 네트워크에 평문으로 나가지 않게.
    try:
        return parts.scheme == "http" and (host == "localhost" or ipaddress.ip_address(host).is_loopback)
    except ValueError:
        return False


class HoliciiBridge:
    """에이전트 하나의 중계. 기본값은 홀릭이다(기존 동작 그대로). health=True면 /v1/health 조회를 연다."""

    def __init__(self, config, opener=OPENER, name="홀릭이", unavailable=UNAVAILABLE, health=False, attachments=False):
        self.config, self.opener = Path(config), opener
        self.name, self.unavailable, self.health = name, unavailable, health
        self.attachments = attachments

    def settings(self):
        if not self.config.exists():
            return None
        info = self.config.lstat()
        if not self.config.is_file() or self.config.is_symlink() or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError(f"{self.name} 연결 설정의 소유권과 권한을 확인해 주세요.")
        try:
            data = json.loads(self.config.read_text())
        except ValueError:
            raise ValueError(f"{self.name} 연결 설정을 확인해 주세요.") from None
        if not isinstance(data, dict) or set(data) != {"url", "token"} or not valid_url(data["url"]) or \
                not isinstance(data["token"], str) or not TOKEN.fullmatch(data["token"]):
            raise ValueError(f"{self.name} 연결 설정을 확인해 주세요.")
        return data

    def enabled(self):
        return self.settings() is not None

    def call(self, operation, data=None, query=None):
        query = query or {}
        if operation == "chats" and data is None and not query:
            method, path, body = "GET", "/v1/app/chats", None
        elif operation == "chat" and data is None:
            # blocks=1: 화면이 공통 블록을 그릴 줄 안다고 알린다(규격의 능력 알림). 그대로 업스트림에 전한다.
            if set(query) - {"blocks"} != {"id"} or not isinstance(query["id"], str) or not CHAT_ID.fullmatch(query["id"]) or \
                    query.get("blocks", "1") != "1":
                raise ValueError("대화를 다시 선택해 주세요.")
            method, path, body = "GET", "/v1/app/chats/" + query["id"] + ("?blocks=1" if "blocks" in query else ""), None
        elif operation == "file" and data is None:
            if set(query) != {"id", "request", "file"} or not all(isinstance(value, str) for value in query.values()) or \
                    not CHAT_ID.fullmatch(query["id"]) or not REQUEST_ID.fullmatch(query["request"]) or \
                    not FILE_ID.fullmatch(query["file"]):
                raise ValueError("파일을 다시 선택해 주세요.")
            method, path, body = "GET", "/v1/app/files/%s/%s/%s" % (query["id"], query["request"], query["file"]), None
        elif operation == "send" and not query:
            method, path, body = "POST", "/v1/app/messages", validate_send(data, self.attachments)
        elif operation == "upload" and self.attachments and isinstance(data, bytes) and set(query) == {"X-File-Name", "X-Upload-Id"}:
            method, path, body = "POST", "/v1/app/uploads", data
        elif operation == "read" and not query:
            method, path, body = "POST", "/v1/app/read", validate_read(data)
        elif operation == "stop" and not query:
            method, path, body = "POST", "/v1/app/stop", validate_stop(data)
        elif operation == "action" and not query:
            method, path, body = "POST", "/v1/app/actions", validate_action(data)
        elif operation == "health" and self.health and data is None and not query:
            method, path, body = "GET", "/v1/health", None
        else:
            raise ValueError(f"{self.name} 요청을 다시 확인해 주세요.")
        settings = self.settings()
        code = self.unavailable
        if settings is None:
            if operation == "upload":
                raise HoliciiError(503, code)
            raise ValueError(f"{self.name}가 연결되지 않았어요.")
        if operation == "upload":
            result = self.request(settings, method, path, body, upload_headers=query)
            upload_id, meta = query["X-Upload-Id"], attachment_meta(result)
            if result.get("id") != upload_id or meta is None or meta["size"] != len(body):
                raise HoliciiError(503, code)
            return {"id": upload_id, **meta}
        result = self.request(settings, method, path, body)
        if operation == "chats":
            return clean_list(result, code)
        if operation == "chat":
            return clean_chat(result, query["id"], code, self.attachments)
        if operation == "send":
            return clean_sent(result, body, code)
        if operation == "stop":
            return clean_stopped(result, body, code)
        if operation == "action":
            return clean_action(result, body, code)
        if operation == "health":
            return clean_health(result, code)
        if operation == "file":
            return clean_file(result, query["file"], code)
        return clean_read(result, code)

    def request(self, settings, method, path, body, *, upload_headers=None):
        headers = {"Authorization": "Bearer " + settings["token"], "Accept": "application/json"}
        payload = None
        if upload_headers is not None:
            payload = body
            headers.update(upload_headers)
            headers["Content-Type"] = "application/octet-stream"
            headers["Content-Length"] = str(len(body))
        elif body is not None:
            payload = json.dumps(body, ensure_ascii=False).encode()
            headers["Content-Type"] = "application/json"
        request = Request(settings["url"].rstrip("/") + path, data=payload, headers=headers, method=method)
        try:
            with self.opener.open(request, timeout=UPLOAD_TIMEOUT if upload_headers is not None else 15) as response:
                raw = response.read(MAX_RESPONSE + 1)
        except HTTPError as exc:
            code = None
            try:
                answer = json.loads(exc.read(65536))
                code = answer.get("error") if isinstance(answer, dict) else None
            except (ValueError, OSError, http.client.HTTPException):
                pass
            finally:
                exc.close()
            code = code if isinstance(code, str) and CODE.fullmatch(code) else None
            if 400 <= exc.code < 500 and exc.code != 401:
                raise HoliciiError(exc.code, code or self.unavailable.replace("_UNAVAILABLE", "_REQUEST_REFUSED")) from None
            raise HoliciiError(503, code or self.unavailable) from None
        except (URLError, OSError, ValueError, http.client.HTTPException):
            raise HoliciiError(503, self.unavailable) from None
        if len(raw) > MAX_RESPONSE:
            raise HoliciiError(503, self.unavailable)
        try:
            result = json.loads(raw)
        except ValueError:
            raise HoliciiError(503, self.unavailable) from None
        if not isinstance(result, dict):
            raise HoliciiError(503, self.unavailable)
        return result
