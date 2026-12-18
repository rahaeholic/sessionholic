"""Loopback browser QA for the ACP chat window (web/acp-chat.js). Never a production server.

The real board (server.make_server) serves web/ and a real TerminalManager runs an echo PTY for the
handoff terminal. /api/acp-chat/* is answered here by a synthetic engine that follows the HTTP contract
of the ACP design (sections 5-8, 12): items and patches with a per-session rev, SSE patch/reset,
question (choice) and approval blocks, cancel, config, handoff/return, open of a stopped session.
No model, adapter, account or SSH is touched.

    python3 tests/acp_chat_preview_fixture.py --port 8795
    (the access token is in <state-dir>/access.json; the path is printed)

Prompt words drive the reply: "질문" asks three questions (single + free text, multiple, single),
"승인" asks for a permission, "느리게" streams a long answer slowly, "끊기" drops the live stream.
"""
import argparse
import copy
import hmac
import json
import os
from pathlib import Path
import secrets
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlparse
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import launch
import server
from terminal import TerminalManager

ANSWER = ("확인했습니다. 지금 상태를 정리하면 다음과 같습니다.\n\n"
          "1. **테스트**: 단위 테스트 788개가 모두 통과했습니다.\n"
          "2. **화면**: 휴대폰 폭(360px)에서 입력창과 카드가 겹치지 않습니다.\n\n"
          "```sh\nnode --test tests/test_acp_chat_frontend.cjs\n```\n\n다음으로 무엇을 할까요?")
SLOW = "천천히 답을 쓰고 있습니다. " * 30

CLAUDE_MODES = {"currentModeId": "default", "availableModes": [
    {"id": "default", "name": "Default"}, {"id": "acceptEdits", "name": "Accept Edits"},
    {"id": "plan", "name": "Plan"}, {"id": "auto", "name": "Auto"}, {"id": "bypassPermissions", "name": "Bypass Permissions"}]}
CODEX_MODES = {"currentModeId": "agent", "availableModes": [
    {"id": "read-only", "name": "Read Only"}, {"id": "workspace-write", "name": "Workspace Write"},
    {"id": "agent", "name": "Agent"}, {"id": "agent-full-access", "name": "Agent (full access)"}]}


def claude_config():
    return [{"id": "model", "name": "Model", "category": "model", "type": "select", "currentValue": "opus",
             "options": [{"value": "opus", "name": "Opus"}, {"value": "sonnet", "name": "Sonnet"}, {"value": "haiku", "name": "Haiku"}]},
            {"id": "effort", "name": "Effort", "category": "thought_level", "type": "select", "currentValue": "high",
             "options": [{"value": "low", "name": "Low"}, {"value": "medium", "name": "Medium"}, {"value": "high", "name": "High"}, {"value": "max", "name": "Max"}]},
            {"id": "mode", "name": "Mode", "category": "mode", "type": "select", "currentValue": "default", "options": []}]


def codex_config():
    return [{"id": "model", "name": "Model", "category": "model", "type": "select", "currentValue": "gpt-6-luna",
             "options": [{"value": "gpt-6-luna", "name": "gpt-6-luna"}, {"value": "gpt-6.2-sol", "name": "gpt-6.2-sol"}]},
            {"id": "reasoning_effort", "name": "Reasoning effort", "category": "thought_level", "type": "select", "currentValue": "medium",
             "options": [{"value": "low", "name": "low"}, {"value": "medium", "name": "medium"}, {"value": "high", "name": "high"}]}]


def question_blocks(prefix=""):
    return [
        {"id": "q0", "type": "choice", "v": 1, "title": "색상", "question": prefix + "선호하는 색상은 무엇인가요?", "status": "open",
         "multiple": False, "free_text": True, "fallback": "선호하는 색상은 무엇인가요?",
         "options": [{"id": "blue", "label": "파랑", "effect": "기본 강조색과 같은 색"}, {"id": "green", "label": "초록", "effect": "완료 표시와 같은 색"}]},
        {"id": "q1", "type": "choice", "v": 1, "title": "확인 범위", "question": "배포 전에 무엇을 확인할까요? (여러 개)", "status": "open",
         "multiple": True, "free_text": True, "fallback": "배포 전에 무엇을 확인할까요?",
         "options": [{"id": "unit", "label": "단위 테스트"}, {"id": "e2e", "label": "화면 시험"}, {"id": "rollback", "label": "되돌리기 절차"}]},
        {"id": "q2", "type": "choice", "v": 1, "title": "시각", "question": "언제 배포할까요?", "status": "open",
         "multiple": False, "free_text": False, "fallback": "언제 배포할까요?",
         "options": [{"id": "now", "label": "지금 바로"}, {"id": "night", "label": "밤 11시", "effect": "사용이 적은 시간"}]},
    ]


def approval_block(agent):
    command = "npm test -- --watch=false" if agent == "claude" else "rm -rf build && npm run build"
    return [{"id": "p", "type": "approval", "v": 1, "title": "Bash 명령 실행", "status": "pending",
             "summary": "에이전트가 아래 명령을 실행하려고 합니다.",
             "rows": [{"label": "명령", "value": command}, {"label": "경로", "value": "/Users/example/project"}, {"label": "종류", "value": "execute"}],
             "actions": [{"id": "allow_once", "label": "허용", "style": "primary"}, {"id": "allow_always", "label": "항상 허용"},
                         {"id": "reject_once", "label": "거부", "style": "danger"}],
             "fallback": "명령 실행 승인 요청"}]


class Engine:
    def __init__(self, terminals, workspace, host="local"):
        self.lock = threading.Condition()
        self.sessions = {}
        self.terminals = terminals
        self.workspace = workspace
        self.host = host
        self.list_rev = 0
        self.on_list = lambda: None
        self.drops = set()

    # --- model -------------------------------------------------------------------
    def meta(self, s):
        pending = sum(1 for i in s["items"].values() if i["type"] == "request" and i["status"] == "open")
        state = s["state"]
        phase = "needs_input" if state == "running" and pending else "working" if state in ("running", "starting", "releasing") else "idle"
        return {k: copy.deepcopy(s[k]) for k in ("key", "agent", "sessionId", "cwd", "codexHome", "title", "state", "terminalId",
                                                 "modes", "configOptions", "createdAt", "error")} | {
            "phase": phase, "pending": pending, "updatedAt": s["updatedAt"]}

    def new(self, agent, cwd, title, codex_home=None, state="idle"):
        sid = str(uuid.uuid4())
        key = f"{agent}-{sid}"
        s = {"key": key, "agent": agent, "sessionId": sid, "cwd": cwd, "codexHome": codex_home if agent == "codex" else None,
             "title": title, "state": state, "terminalId": None, "error": None, "createdAt": int(time.time()),
             "updatedAt": int(time.time()), "modes": copy.deepcopy(CLAUDE_MODES if agent == "claude" else CODEX_MODES),
             "configOptions": claude_config() if agent == "claude" else codex_config(),
             "items": {}, "order": [], "rev": 0, "patches": [], "serial": 100, "requests": {}, "answered": {}}
        self.sessions[key] = s
        return s

    def push(self, s, patch):
        s["rev"] += 1
        patch = {"rev": s["rev"], **patch}
        s["patches"].append(patch)
        del s["patches"][:-2000]
        s["updatedAt"] = int(time.time())
        self.lock.notify_all()
        return patch

    def upsert(self, s, item):
        if item["id"] not in s["items"]:
            s["order"].append(item["id"])
        s["items"][item["id"]] = item
        self.push(s, {"op": "upsert", "item": copy.deepcopy(item)})

    def append(self, s, item_id, text):
        s["items"][item_id]["text"] += text
        self.push(s, {"op": "append", "id": item_id, "text": text})

    def set_state(self, s, state, error=None):
        s["state"] = state
        s["error"] = error
        self.push(s, {"op": "meta", "session": self.meta(s)})
        self.list_changed()

    def list_changed(self):
        self.list_rev += 1
        threading.Thread(target=self.on_list, daemon=True).start()

    def next_id(self, s, prefix):
        s["serial"] += 1
        return f"{prefix}{s['serial']}"

    # --- scripted agent turn -----------------------------------------------------
    def stream(self, s, text, delay):
        with self.lock:
            item = {"id": self.next_id(s, "a"), "type": "agent", "text": ""}
            self.upsert(s, item)
        for index in range(0, len(text), 3):
            time.sleep(delay)
            with self.lock:
                if s["state"] != "running":
                    return False
                self.append(s, item["id"], text[index:index + 3])
        return True

    def turn(self, key, text):
        s = self.sessions[key]
        with self.lock:
            self.upsert(s, {"id": self.next_id(s, "h"), "type": "thought", "text": "요청을 읽고 어떤 순서로 확인할지 정하고 있습니다.\n먼저 테스트 상태를 봅니다."})
            self.upsert(s, {"id": "plan", "type": "plan", "entries": [
                {"content": "현재 상태 확인", "status": "completed"}, {"content": "테스트 실행", "status": "in_progress"},
                {"content": "결과 정리", "status": "pending"}]})
            tool = {"id": "t:" + uuid.uuid4().hex[:8], "type": "tool", "title": "npm test -- --watch=false", "status": "in_progress",
                    "kind": "execute", "detail": "> sessionholic@1.0.0 test\n> node --test\n\nℹ pass 788"}
            self.upsert(s, tool)
        time.sleep(1.2)
        with self.lock:
            if s["state"] != "running":
                return
            self.upsert(s, {**tool, "status": "completed"})
        if "끊기" in text:
            with self.lock:
                self.drops.add(key)
                self.lock.notify_all()
        if "질문" in text or "승인" in text:
            with self.lock:
                rkey = uuid.uuid4().hex[:12]
                kind = "question" if "질문" in text else "permission"
                blocks = question_blocks() if kind == "question" else approval_block(s["agent"])
                self.upsert(s, {"id": "r:" + rkey, "type": "request", "kind": kind, "status": "open", "blocks": blocks})
                s["requests"][rkey] = threading.Event()
                self.push(s, {"op": "meta", "session": self.meta(s)})
                self.list_changed()
            s["requests"][rkey].wait(600)
            with self.lock:
                if s["state"] != "running":
                    return
                answer = s["answered"].get(rkey, "")
            if not self.stream(s, f"답을 받았습니다 ({answer}). 그대로 진행합니다.\n\n" + ANSWER, 0.03):
                return
        else:
            if not self.stream(s, SLOW if "느리게" in text else ANSWER, 0.12 if "느리게" in text else 0.03):
                return
        with self.lock:
            self.upsert(s, {"id": "plan", "type": "plan", "entries": [
                {"content": "현재 상태 확인", "status": "completed"}, {"content": "테스트 실행", "status": "completed"},
                {"content": "결과 정리", "status": "completed"}]})
            self.set_state(s, "idle")

    # --- HTTP contract -----------------------------------------------------------
    def get(self, path, query):
        if path == "/api/acp-chat/options":
            return {"available": True, "reason": None, "agents": {
                "claude": {"available": True, "reason": None},
                "codex": {"available": True, "reason": None, "accounts": [
                    {"key": ".codex", "label": "기본 환경 · 검증 계정"}, {"key": ".codex-sample", "label": "격리 환경 · sample"}]}}}
        if path == "/api/acp-chat/state":
            with self.lock:
                s = self.find(query)
                return {"session": self.meta(s), "items": [copy.deepcopy(s["items"][i]) for i in s["order"]], "rev": s["rev"]}
        raise LookupError

    def find(self, data):
        s = self.sessions.get(str(data.get("session") or ""))
        if not s:
            raise KeyError("세션을 찾지 못했습니다.")
        return s

    def post(self, path, data):
        name = path.rsplit("/", 1)[-1]
        with self.lock:
            if name == "create":
                if data.get("agent") not in ("claude", "codex"):
                    raise ValueError("에이전트를 고르세요.")
                cwd = str(data.get("cwd") or "")
                if not cwd.startswith("/") or not Path(cwd).is_dir():
                    raise ValueError("작업 폴더는 이 기기에 있는 절대 경로여야 합니다.")
                for s in self.sessions.values():
                    if s.get("requestId") == data.get("requestId"):
                        return {"session": self.meta(s)}
                s = self.new(data["agent"], cwd, "새 ACP 채팅", data.get("codexHome"), state="starting")
                s["requestId"] = data.get("requestId")
                if data.get("mode"):
                    s["modes"]["currentModeId"] = data["mode"]
                self.list_changed()
                threading.Timer(0.8, self.started, args=(s["key"],)).start()
                return {"session": self.meta(s)}
            s = self.find(data)
            if name == "prompt":
                if s["state"] not in ("idle", "stopped"):
                    raise PermissionError("busy")
                text = str(data.get("text") or "").strip()
                self.upsert(s, {"id": self.next_id(s, "u"), "type": "user", "text": text})
                if s["title"] == "새 ACP 채팅":
                    s["title"] = text[:40]
                self.set_state(s, "running")
                threading.Thread(target=self.turn, args=(s["key"], text), daemon=True).start()
                return {"session": self.meta(s)}
            if name == "cancel":
                for rkey, event in s["requests"].items():
                    item = s["items"].get("r:" + rkey)
                    if item and item["status"] == "open":
                        item["status"] = "expired"
                        for block in item["blocks"]:
                            block["status"] = "expired"
                        self.upsert(s, item)
                    event.set()
                if s["state"] == "running":
                    self.upsert(s, {"id": self.next_id(s, "n"), "type": "notice", "tone": "info", "text": "사용자가 중지했습니다."})
                    self.set_state(s, "idle")
                return {"session": self.meta(s)}
            if name == "action":
                return self.action(s, data)
            if name == "config":
                if "modeId" in data:
                    s["modes"]["currentModeId"] = data["modeId"]
                else:
                    for option in s["configOptions"]:
                        if option["id"] == data.get("configId"):
                            option["currentValue"] = data.get("value")
                self.push(s, {"op": "meta", "session": self.meta(s)})
                return {"session": self.meta(s)}
            if name == "open":
                if s["state"] == "stopped":
                    s["state"] = "starting"
                    self.push(s, {"op": "meta", "session": self.meta(s)})
                    threading.Timer(0.6, self.started, args=(s["key"],)).start()
                return {"session": self.meta(s)}
            if name == "handoff":
                if s["state"] == "terminal":
                    return {"session": self.meta(s), "terminal": self.terminal_row(s)}
                for event in s["requests"].values():
                    event.set()
                s["state"] = "terminal"
                terminal = self.terminals.create(
                    "acp-" + s["key"] + "-" + self.next_id(s, "t"), [sys.executable, "-u", "-c", ECHO], self.workspace,
                    {"PATH": os.environ["PATH"], "LANG": "en_US.UTF-8"},
                    {"mode": "resume", "host": self.host, "title": s["title"], "acpSession": s["key"],
                     "nativeSource": self.native(s)})
                s["terminalId"] = terminal["id"]
                self.push(s, {"op": "meta", "session": self.meta(s)})
                self.list_changed()
                return {"session": self.meta(s), "terminal": terminal}
            if name == "return":
                if s["terminalId"]:
                    try:
                        self.terminals.close_terminal(s["terminalId"])
                    except (KeyError, ValueError, RuntimeError, OSError):
                        pass
                s["terminalId"] = None
                if s["state"] == "terminal":
                    self.upsert(s, {"id": self.next_id(s, "n"), "type": "notice", "tone": "info", "text": "터미널에서 채팅으로 돌아왔습니다."})
                    self.set_state(s, "idle")
                return {"session": self.meta(s)}
        raise LookupError

    def native(self, s):
        return {"host": self.host, "agent": s["agent"], "id": s["sessionId"],
                "home": s["codexHome"] if s["agent"] == "codex" else ".claude", "cwd": s["cwd"]}

    def terminal_row(self, s):
        return next((t for t in self.terminals.list() if t.get("id") == s["terminalId"]), None)

    def started(self, key):
        with self.lock:
            s = self.sessions[key]
            if s["state"] == "starting":
                self.set_state(s, "idle")

    def action(self, s, data):
        rkey = str(data.get("requestKey") or "")
        item = s["items"].get("r:" + rkey)
        if not item:
            raise KeyError("요청을 찾지 못했습니다.")
        block = next((b for b in item["blocks"] if b["id"] == data.get("blockId")), None)
        if not block:
            raise KeyError("블록을 찾지 못했습니다.")
        values = data.get("values") or {}
        if block["status"] not in ("open", "pending"):
            raise PermissionError("closed")
        if block["type"] == "choice":
            block.update(status="answered", selected=list(values.get("selected") or []))
            if values.get("text"):
                block["text"] = values["text"]
        else:
            allowed = str(data.get("action")).startswith("allow")
            label = next((a["label"] for a in block["actions"] if a["id"] == data.get("action")), "")
            block.update(status="approved" if allowed else "rejected", result=label)
        if all(b["status"] not in ("open", "pending") for b in item["blocks"]):
            item["status"] = "answered"
            s["answered"][rkey] = ", ".join(
                ", ".join(b.get("selected") or []) + (f" · {b['text']}" if b.get("text") else "") if b["type"] == "choice" else b.get("result", "")
                for b in item["blocks"])
            s["requests"][rkey].set()
        self.upsert(s, item)
        self.push(s, {"op": "meta", "session": self.meta(s)})
        self.list_changed()
        return {"block": copy.deepcopy(block), "request": copy.deepcopy(item)}

    def rows(self):
        """Section 8 rows for the local host's list (closed sessions are not listed)."""
        out = {"claude": [], "codex": []}
        with self.lock:
            for s in self.sessions.values():
                meta = self.meta(s)
                out[s["agent"]].append({"id": s["sessionId"], "sessionId": s["sessionId"], "agent": s["agent"],
                                        "home": s["codexHome"] if s["agent"] == "codex" else ".claude", "kind": "acp", "initiator": "human",
                                        "cwd": s["cwd"], "title": s["title"], "phase": meta["phase"],
                                        "updatedAt": s["updatedAt"], "lastSeenAt": s["updatedAt"],
                                        "acp": {"key": s["key"], "state": s["state"], "terminalId": s["terminalId"], "pending": meta["pending"]}})
        return out


ECHO = "import sys\nprint('검증용 터미널 · 모델 호출 없음 (claude --resume 자리)', flush=True)\nfor line in sys.stdin:\n print('받은 입력: '+line.rstrip(), flush=True)\n"


def seed(engine, workspace):
    """Sessions in each state, so every screen can be opened without driving a turn."""
    e = engine
    with e.lock:
        a = e.new("claude", str(workspace), "ACP 채팅 화면 점검 · 지난 대화")
        e.upsert(a, {"id": "u1", "type": "user", "text": "휴대폰에서도 이 세션을 이어서 보고 싶어. 테스트 상태를 정리해 줘."})
        e.upsert(a, {"id": "h2", "type": "thought", "text": "테스트를 먼저 돌리고 결과를 요약합니다."})
        e.upsert(a, {"id": "t:seed1", "type": "tool", "title": "npm test -- --watch=false", "status": "completed", "kind": "execute",
                     "detail": "ℹ pass 788\nℹ fail 0"})
        e.upsert(a, {"id": "t:seed2", "type": "tool", "title": "Read web/acp-chat.js", "status": "failed", "kind": "read"})
        e.upsert(a, {"id": "a3", "type": "agent", "text": ANSWER})
        b = e.new("codex", str(workspace), "배포 질문 · Codex 질문 카드", codex_home=".codex", state="running")
        e.upsert(b, {"id": "u1", "type": "user", "text": "배포 계획을 세우기 전에 나에게 질문해 줘."})
        e.upsert(b, {"id": "r:seedq", "type": "request", "kind": "question", "status": "open", "blocks": question_blocks()})
        b["requests"]["seedq"] = threading.Event()
        c = e.new("claude", str(workspace), "명령 실행 승인 · Claude 승인 카드", state="running")
        e.upsert(c, {"id": "u1", "type": "user", "text": "테스트를 돌려 줘."})
        e.upsert(c, {"id": "t:seed3", "type": "tool", "title": "npm test -- --watch=false", "status": "pending", "kind": "execute"})
        e.upsert(c, {"id": "r:seedp", "type": "request", "kind": "permission", "status": "open", "blocks": approval_block("claude")})
        c["requests"]["seedp"] = threading.Event()
        d = e.new("claude", str(workspace), "쉬는 세션 · 열면 다시 붙임", state="stopped")
        e.upsert(d, {"id": "u1", "type": "user", "text": "어제 하던 일 이어서."})
        e.upsert(d, {"id": "a2", "type": "agent", "text": "어제 작업은 여기까지 했습니다."})
    for key, rkey in ((b["key"], "seedq"), (c["key"], "seedp")):
        threading.Thread(target=resume_seed, args=(engine, key, rkey), daemon=True).start()
    return a, b, c, d


def resume_seed(engine, key, rkey):
    s = engine.sessions[key]
    s["requests"][rkey].wait()
    with engine.lock:
        if s["state"] != "running":
            return
        answer = s["answered"].get(rkey, "")
    if engine.stream(s, f"답을 받았습니다 ({answer}). 이어서 진행합니다.\n\n" + ANSWER, 0.03):
        with engine.lock:
            engine.set_state(s, "idle")


def install(engine, board):
    """Answer /api/acp-chat/* inside the real handler, after its own auth and CSRF checks."""
    Handler = server.Handler
    route_get, route_post = Handler.route_get, Handler.route_post
    snapshot = board.snapshot

    def decorated():
        data = snapshot()
        rows = engine.rows()
        for host in data["hosts"]:
            if host["name"] == engine.host and isinstance(host.get("data"), dict):
                for agent in ("claude", "codex"):
                    host["data"][agent] = rows[agent] + list(host["data"].get(agent) or [])
        return data
    board.snapshot = decorated
    engine.on_list = lambda: board.changed(force=True)

    def get(self):
        url = urlparse(self.path)
        if not url.path.startswith("/api/acp-chat/"):
            return route_get(self)
        if not self.authorized():
            return self.send_json(401, {"error": "로그인이 필요합니다."})
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        if url.path == "/api/acp-chat/events":
            return events(self, query)
        return answer(self, lambda: engine.get(url.path, query))

    def post(self):
        path = urlparse(self.path).path
        if not path.startswith("/api/acp-chat/"):
            return route_post(self)
        if not self.origin_allowed():
            return self.send_json(403, {"error": "이 보드에서 요청해 주세요."})
        if not self.authorized():
            return self.send_json(401, {"error": "로그인이 필요합니다."})
        if not hmac.compare_digest(self.headers.get("X-CSRF-Token", "").encode(), self.server.csrf.encode()):
            return self.send_json(403, {"error": "보안 연결을 갱신한 뒤 다시 시도해 주세요.", "code": "csrf_expired"})
        try:
            data = self.json_body()
        except ValueError as exc:
            return self.send_json(400, {"error": str(exc)})
        return answer(self, lambda: engine.post(path, data))

    def answer(self, call):
        try:
            return self.send_json(200, call())
        except LookupError as exc:
            message = exc.args[0] if exc.args and isinstance(exc.args[0], str) else "없는 경로입니다."
            return self.send_json(404, {"error": message})
        except PermissionError as exc:
            code = str(exc)
            text = {"busy": "답을 쓰는 중이라 지금은 보낼 수 없습니다.", "closed": "이미 닫힌 카드입니다."}.get(code, code)
            return self.send_json(409, {"error": text, "code": code})
        except ValueError as exc:
            return self.send_json(400, {"error": str(exc)})

    def events(self, query):
        try:
            s = engine.find(query)
            since = int(query.get("since") or 0)
        except (KeyError, ValueError):
            return self.send_json(404, {"error": "세션을 찾지 못했습니다."})
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.close_connection = True
        key = s["key"]
        try:
            with engine.lock:
                oldest = s["patches"][0]["rev"] if s["patches"] else s["rev"] + 1
                if since < oldest - 1 and since < s["rev"]:
                    self.wfile.write(b"event: reset\ndata: {}\n\n")
                    since = s["rev"]
            last_beat = time.monotonic()
            while True:
                with engine.lock:
                    if key in engine.drops:
                        engine.drops.discard(key)
                        return
                    if s["rev"] <= since:
                        engine.lock.wait(1.0)
                    out = [p for p in s["patches"] if p["rev"] > since]
                for patch in out:
                    self.wfile.write(b"event: patch\ndata: " + json.dumps(patch, ensure_ascii=False).encode() + b"\n\n")
                    since = patch["rev"]
                if out:
                    self.wfile.flush()
                if time.monotonic() - last_beat > 15:
                    self.wfile.write(b": heartbeat\n\n")
                    self.wfile.flush()
                    last_beat = time.monotonic()
                if self.peer_closed():
                    return
        except OSError:
            return

    Handler.route_get, Handler.route_post = get, post


def main(argv=None):
    parser = argparse.ArgumentParser(description="모델 호출 없는 ACP 채팅 화면 검증 보드")
    parser.add_argument("--port", type=int, default=8795)
    parser.add_argument("--state-dir", type=Path)
    args = parser.parse_args(argv)
    directory = args.state_dir.expanduser().absolute() if args.state_dir else Path(tempfile.mkdtemp(prefix="sessionholic-acp-qa-"))
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    directory.chmod(0o700)
    workspace = directory / "workspace"
    workspace.mkdir(exist_ok=True, mode=0o700)
    token = secrets.token_urlsafe(32)
    server.private_json(directory / "access.json", {"token": token})
    now = int(time.time())
    native = {"id": "019aaaaa-0000-7000-8000-000000000009", "agent": "codex", "home": ".codex", "phase": "idle", "cwd": str(workspace),
              "title": "기존 터미널 세션 (ACP 아님)", "project": "검증", "source": "cli", "account": "검증 계정", "updatedAt": now - 600, "kind": "interactive",
              "snippet": "모델 호출 없는 검증용 세션입니다."}

    def runner(host, command, timeout):
        if command[0] == "snapshot":
            return {"codex": [native], "claude": [], "tmux": [], "errors": []}
        return {"messages": [{"role": "user", "text": "검증용 기존 대화", "ts": now - 600}]}
    hosts = [{"name": "local", "label": "ACP 검증용", "local": True}]
    board = server.Board(hosts, 60, runner, state_dir=directory)
    board.poll(hosts[0])
    manager = TerminalManager(state_dir=directory / "terminals", socket_name="sb-browser-" + secrets.token_hex(6))
    flow = server.Workflow(board, manager, directory)
    flow.profiles = lambda: [{"id": "claude:default", "agent": "claude", "home": ".claude", "label": "검증 Claude", "available": True},
                             {"id": "codex:.codex", "agent": "codex", "home": ".codex", "label": "검증 Codex", "available": True}]
    launch.new_session_status = lambda: {"available": True, "label": "검증용 실행 메뉴", "reason": None}
    launch.build_launch = lambda *a, **kw: {"argv": [sys.executable, "-u", "-c", ECHO], "cwd": str(workspace),
                                            "env": {"PATH": os.environ["PATH"], "LANG": "en_US.UTF-8"}}
    engine = Engine(manager, str(workspace))
    seed(engine, workspace)
    install(engine, board)
    httpd = server.make_server("127.0.0.1", args.port, board, token, terminals=manager, workflow=flow, state_dir=directory)
    print(f"ACP 채팅 검증용 보드: http://127.0.0.1:{httpd.server_address[1]}/ · 상태 경로: {directory}", flush=True)
    try:
        httpd.serve_forever()
    finally:
        httpd.server_close()
        manager.close()


if __name__ == "__main__":
    main()
