#!/usr/bin/env python3
"""하던일 ACP 채팅 상주 데몬: 세션마다 ACP 어댑터(claude-agent-acp, codex-acp)를 stdio JSON-RPC로 붙들고,
보드에는 유닉스 소켓의 줄 단위 JSON으로 상태·대화 기록·patch를 준다.

보드의 자식이 아니다(보드가 double-fork + setsid로 띄운다). 그래서 보드를 다시 시작해도 어댑터와 열린 질문이
살아 있다. 표준 라이브러리와 같은 폴더의 acp_blocks·agent_blocks_validate만 쓴다. Python 3.9 문법.

    python3 acp_host.py serve --dir <stateDir>/acp-host [--adapters <node_modules/.bin>] [--detach]

소켓으로는 실행할 명령을 받지 않는다. 어댑터 명령은 agent 값과 이 데몬의 어댑터 폴더로 만든다. 보드는 env와
cwd만 넘긴다.
"""
import argparse
import collections
import copy
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import select
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import acp_blocks  # noqa: E402

PROTOCOL = 1
ADAPTERS = {"claude": "claude-agent-acp", "codex": "codex-acp"}
CODE_FILES = ("acp_host.py", "acp_blocks.py", "agent_blocks_validate.py", "agent-ui-blocks.schema.json")
MAX_ADAPTERS = 6
ITEMS_LIMIT = 400
PATCH_LIMIT = 2000
RECENT = 64
PING_SECONDS = 15
IDLE_SECONDS = 20 * 60
RELEASE_WAIT = 10
LINE_LIMIT = 1 << 20
KEY = re.compile(r"(claude|codex)-[A-Za-z0-9_.-]{1,128}\Z")
SESSION_ID = re.compile(r"[A-Za-z0-9_.-]{1,128}\Z")
REQUEST_ID = re.compile(r"[A-Za-z0-9_-]{8,100}\Z")
REQUEST_KEY = re.compile(r"k[0-9]{1,12}\Z")
BLOCK_ID = re.compile(r"[A-Za-z0-9_-]{1,40}\Z")
TERMINAL_ID = re.compile(r"[a-f0-9]{32}\Z")
HOME_KEY = re.compile(r"\.codex(?:-[A-Za-z0-9_-]{1,40})?\Z|\.codex-router/[0-9a-f]{16}\Z")

# The ops each state takes; everything else answers code "state" (prompt: "busy" or "terminal").
# get and subscribe work in every state. open/reclaim on a live session, release on a terminal
# one and close on a closed one answer the current session (idempotent). A question stays open
# after its turn (Codex asks asynchronously), so respond is taken while idle too. close ends the
# chat for good: a running turn is cancelled first, and a terminal keeps the conversation.
ALLOWED = {
    "starting": frozenset(),
    "idle": frozenset({"prompt", "cancel", "respond", "config", "release", "open", "reclaim", "close"}),
    "running": frozenset({"cancel", "respond", "config", "release", "open", "reclaim", "close"}),
    "stopped": frozenset({"open", "prompt", "release", "close"}),
    "releasing": frozenset(),
    "closing": frozenset(),
    "terminal": frozenset({"bind", "reclaim", "release", "close"}),
    "closed": frozenset({"close"}),
}
REFUSED = {("prompt", "running"): "busy", ("prompt", "starting"): "busy", ("prompt", "releasing"): "busy",
           ("prompt", "closing"): "busy", ("prompt", "terminal"): "terminal"}
STATE_TEXT = {"busy": "에이전트가 아직 답하고 있습니다. 끝난 뒤 보내 주세요.",
              "terminal": "터미널에서 이어 쓰는 중입니다. 채팅으로 돌아온 뒤 보내 주세요.",
              "state": "지금 상태에서는 할 수 없는 조작입니다."}
# Codex warns once when a new adapter resumes a thread with its default model, before the chosen one is set again.
MODEL_RESUMED = re.compile(r"This session was recorded with model `([^`]{1,100})` but is resuming with `([^`]{1,100})`")
# Meta fields saved in sessions/<key>.json; phase and pending are derived, never saved.
SAVED = ("key", "agent", "sessionId", "cwd", "codexHome", "title", "state", "terminalId", "modes",
         "configOptions", "chosen", "createdAt", "updatedAt", "error")


def code_version():
    digest = hashlib.sha256()
    for name in CODE_FILES:
        digest.update((HERE / name).read_bytes())
    return digest.hexdigest()[:16]


class HostError(Exception):
    def __init__(self, code, message, **extra):
        super().__init__(message)
        self.code, self.extra = code, extra


class Log:
    def __init__(self, path):
        self.path, self.lock = path, threading.Lock()
        if path.exists() and path.stat().st_size > 2 * 1024 * 1024:
            os.replace(str(path), str(path) + ".1")

    def __call__(self, text):
        line = "%s %s\n" % (time.strftime("%Y-%m-%dT%H:%M:%S"), text)
        with self.lock:
            fd = os.open(str(self.path), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as stream:
                stream.write(line)


def private_json(path, value):
    temporary = path.with_name(path.name + ".%d.tmp" % threading.get_ident())
    fd = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False)
    os.replace(str(temporary), str(path))


class Adapter:
    """One adapter process. call() waits for its JSON-RPC answer; the reader thread hands requests
    and notifications to the host."""

    def __init__(self, host, agent, argv, cwd, env):
        self.host, self.agent = host, agent
        self.lock = threading.Lock()
        self.waiting, self.next_id = {}, 0
        self.session, self.early, self.expected, self.alive = None, [], False, True
        with host.adapter_log() as errors:
            self.process = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                            stderr=errors, close_fds=True)
        threading.Thread(target=self._read, daemon=True).start()

    def send(self, message):
        data = (json.dumps(message, ensure_ascii=False) + "\n").encode()
        with self.lock:
            try:
                self.process.stdin.write(data)
                self.process.stdin.flush()
            except (OSError, ValueError):
                pass  # The reader sees the exit and settles every waiter.

    def call(self, method, params, timeout=120):
        with self.lock:
            self.next_id += 1
            ident = self.next_id
            slot = self.waiting[ident] = [threading.Event(), None]
        if not self.alive:
            raise HostError("adapter_exit", "ACP 어댑터가 종료되었습니다.")
        self.send({"jsonrpc": "2.0", "id": ident, "method": method, "params": params})
        if not slot[0].wait(timeout):
            with self.lock:
                self.waiting.pop(ident, None)
            raise HostError("timeout", "ACP 어댑터가 %s에 답하지 않았습니다." % method)
        message = slot[1]
        if message is None:
            raise HostError("adapter_exit", "ACP 어댑터가 종료되었습니다.")
        if "error" in message:
            error = message["error"] if isinstance(message["error"], dict) else {}
            data = error.get("data") if isinstance(error.get("data"), dict) else {}
            if data.get("reason") == "thread_active_writer":
                raise HostError("in_use", "다른 Codex 화면(앱·CLI·확장)이 이 세션을 쓰고 있습니다. 그쪽을 닫고 잠시 뒤 다시 시도해 주세요.")
            raise HostError("adapter_error", "ACP 어댑터 오류: %s" % str(error.get("message") or "알 수 없는 오류")[:300],
                            rpcCode=error.get("code"))
        return message.get("result") if isinstance(message.get("result"), dict) else {}

    def notify(self, method, params):
        self.send({"jsonrpc": "2.0", "method": method, "params": params})

    def respond(self, ident, result):
        self.send({"jsonrpc": "2.0", "id": ident, "result": result})

    def refuse(self, ident, message="Method not supported"):
        self.send({"jsonrpc": "2.0", "id": ident, "error": {"code": -32601, "message": message}})

    def _read(self):
        for raw in self.process.stdout:
            try:
                message = json.loads(raw)
            except ValueError:
                self.host.log("어댑터가 JSON이 아닌 줄을 보냈습니다(%d바이트)." % len(raw))
                continue
            if not isinstance(message, dict):
                continue
            if isinstance(message.get("method"), str):
                self.host.on_message(self, message)
            elif "id" in message:
                with self.lock:
                    slot = self.waiting.pop(message["id"], None)
                if slot is not None:
                    slot[1] = message
                    slot[0].set()
        self.alive = False
        with self.lock:
            waiting, self.waiting = self.waiting, {}
        for slot in waiting.values():
            slot[0].set()
        self.process.wait()
        self.host.on_exit(self)

    def stop(self):
        """Ends the adapter and reaps it."""
        self.expected = True
        try:
            self.process.stdin.close()
        except OSError:
            pass
        for wait, signal_ in ((5, signal.SIGTERM), (3, signal.SIGKILL), (None, None)):
            try:
                self.process.wait(wait)
                return
            except subprocess.TimeoutExpired:
                self.process.send_signal(signal_)


class Session:
    def __init__(self, meta):
        self.meta = meta
        self.items = collections.OrderedDict()
        self.patches = collections.deque()
        self.floor = self.rev = self.counter = 0
        self.last = None
        self.adapter = None
        self.requests = collections.OrderedDict()
        self.prompts = collections.OrderedDict()
        self.answers = collections.OrderedDict()
        self.loading = self.turn = self.active = False
        self.subscribers = 0
        self.touched = time.monotonic()

    def pending(self):
        return sum(1 for request in self.requests.values() if request["status"] == "open")

    def public(self):
        state, pending = self.meta["state"], self.pending()
        phase = ("needs_input" if pending else "working" if state in ("running", "starting", "releasing", "closing") or self.active
                 else "idle")
        meta = {key: copy.deepcopy(self.meta.get(key)) for key in SAVED if key != "chosen"}
        return dict(meta, phase=phase, pending=pending)


def remember(table, key, value):
    table[key] = value
    while len(table) > RECENT:
        table.popitem(last=False)


class Host:
    def __init__(self, directory, adapters, node=None, log=None):
        self.directory, self.adapters = Path(directory), Path(adapters)
        self.sessions_dir = self.directory / "sessions"
        self.sessions_dir.mkdir(mode=0o700, exist_ok=True)
        self.node = node
        self.log = log or (lambda text: None)
        self.lock = threading.RLock()
        self.changed = threading.Condition(self.lock)
        self.sessions, self.creates = {}, collections.OrderedDict()
        self.list_rev, self.spawning, self.stopping = 1, 0, False
        self.idle_seconds = IDLE_SECONDS
        self.code = code_version()
        self._load_records()

    # ---------- records ----------
    def _load_records(self):
        for path in sorted(self.sessions_dir.glob("*.json")):
            try:
                meta = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(meta, dict) or not KEY.match(str(meta.get("key"))) or path.stem != meta["key"]:
                    raise ValueError
            except (OSError, ValueError):
                self.log("세션 기록을 읽지 못했습니다: %s" % path.name)
                continue
            # No adapter outlives the daemon that started it.
            if meta.get("state") in ("starting", "idle", "running"):
                meta["state"] = "stopped"
            elif meta.get("state") == "releasing":
                meta.update(state="terminal", terminalId=None)
            elif meta.get("state") == "closing":
                meta["state"] = "closed"
            meta.setdefault("chosen", {"mode": None, "config": {}})
            session = Session({key: meta.get(key) for key in SAVED})
            self.sessions[meta["key"]] = session
            self._save(session)

    def _save(self, session):
        private_json(self.sessions_dir / (session.meta["key"] + ".json"),
                     {key: session.meta.get(key) for key in SAVED})

    def adapter_log(self):
        path = self.directory / "adapters.log"
        if path.exists() and path.stat().st_size > 8 * 1024 * 1024:
            os.replace(str(path), str(path) + ".1")
        return os.fdopen(os.open(str(path), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600), "ab")

    # ---------- patches (the caller holds self.lock) ----------
    def _patch(self, session, patch):
        session.rev += 1
        patch["rev"] = session.rev
        session.patches.append(patch)
        while len(session.patches) > PATCH_LIMIT:
            session.floor = session.patches.popleft()["rev"]
        session.touched = time.monotonic()
        self.changed.notify_all()

    def _upsert(self, session, item, new=False):
        if new:
            session.last = item["id"]
        session.items[item["id"]] = item
        while len(session.items) > ITEMS_LIMIT:
            session.items.popitem(last=False)
        session.meta["updatedAt"] = int(time.time())
        self._patch(session, {"op": "upsert", "item": copy.deepcopy(item)})

    def _new_id(self, session, prefix):
        session.counter += 1
        return "%s%d" % (prefix, session.counter)

    def _text(self, session, kind, text):
        if not text:
            return
        last = session.items.get(session.last) if session.last else None
        if last is not None and last["type"] == kind:
            last["text"] += text
            self._patch(session, {"op": "append", "id": last["id"], "text": text})
        else:
            self._upsert(session, {"id": self._new_id(session, {"user": "u", "agent": "a", "thought": "h"}[kind]),
                                   "type": kind, "text": text}, new=True)

    def _notice(self, session, text, tone="info"):
        self._upsert(session, {"id": self._new_id(session, "n"), "type": "notice", "tone": tone, "text": text}, new=True)

    def _meta(self, session, **changes):
        session.meta.update(changes)
        session.meta["updatedAt"] = int(time.time())
        self._patch(session, {"op": "meta", "session": session.public()})
        self.list_rev += 1
        self._save(session)

    def _clear(self, session):
        """Before session/load replays the conversation: every reader starts again from a reset."""
        session.items.clear()
        session.patches.clear()
        session.last = None
        session.rev += 1
        session.floor = session.rev
        self.changed.notify_all()

    # ---------- adapter messages ----------
    def on_message(self, adapter, message):
        with self.lock:
            session = adapter.session
            if session is None:
                adapter.early.append(message)
                return
            if session.adapter is not adapter:
                if "id" in message:
                    adapter.refuse(message["id"], "Session is no longer attached")
                return
            try:
                if "id" in message:
                    self._request(session, adapter, message)
                elif message["method"] == "session/update":
                    self._update(session, message.get("params") or {})
            except (KeyError, TypeError, ValueError, AttributeError) as exc:
                self.log("어댑터 메시지 형식을 처리하지 못했습니다: %s %s" % (message.get("method"), type(exc).__name__))
                if "id" in message:
                    adapter.refuse(message["id"], "Malformed request")

    def _attach(self, session, adapter):
        session.adapter, adapter.session = adapter, session
        early, adapter.early = adapter.early, []
        for message in early:
            self.on_message(adapter, message)

    def _update(self, session, params):
        update = params.get("update") or {}
        kind = update.get("sessionUpdate")
        content = update.get("content") if isinstance(update.get("content"), dict) else {}
        text = content.get("text") if content.get("type") == "text" and isinstance(content.get("text"), str) else ""
        if kind == "agent_message_chunk":
            self._text(session, "agent", text)
        elif kind == "agent_thought_chunk":
            self._text(session, "thought", text)
        elif kind == "user_message_chunk":
            # Live turns already hold the prompt as a user item; only a replay brings them.
            if session.loading:
                self._text(session, "user", text)
        elif kind in ("tool_call", "tool_call_update"):
            ident = "t:" + str(update["toolCallId"])[:200]
            item = copy.deepcopy(session.items.get(ident)) or {"id": ident, "type": "tool", "title": "", "status": "pending",
                                                              "kind": "other", "detail": ""}
            for field in ("title", "status", "kind"):
                if isinstance(update.get(field), str):
                    item[field] = update[field][:300]
            raw = update.get("rawInput") if isinstance(update.get("rawInput"), dict) else {}
            detail = acp_blocks._text(raw.get("command")) or raw.get("description") or raw.get("file_path") or ""
            if not detail:
                paths = [row.get("path") for row in update.get("locations") or [] if isinstance(row, dict)]
                detail = next((p for p in paths if isinstance(p, str)), "")
            if isinstance(detail, str) and detail:
                item["detail"] = detail[:500]
            self._upsert(session, item, new=ident not in session.items)
        elif kind == "plan":
            entries = [{"content": str(entry.get("content", ""))[:500], "status": str(entry.get("status", "pending"))}
                       for entry in update.get("entries") or [] if isinstance(entry, dict)]
            self._upsert(session, {"id": "plan", "type": "plan", "entries": entries}, new="plan" not in session.items)
        elif kind == "notice":
            title = update.get("title") if isinstance(update.get("title"), str) else ""
            detail = update.get("description") if isinstance(update.get("description"), str) else ""
            moved = MODEL_RESUMED.search(title)
            text = ("이 대화는 %s 모델로 기록됐는데 %s 모델로 다시 열었어요." % moved.groups() if moved
                    else ": ".join(part.strip() for part in (title, detail) if part.strip()))
            if text:
                self._notice(session, text[:2000], "error" if update.get("severity") == "error" else "info")
        elif kind == "current_mode_update":
            modes = dict(session.meta.get("modes") or {}, currentModeId=str(update["currentModeId"]))
            self._meta(session, modes=modes)
        elif kind == "config_option_update":
            if isinstance(update.get("configOptions"), list):
                self._meta(session, configOptions=update["configOptions"])
        elif kind == "session_info_update":
            changes = {}
            if isinstance(update.get("title"), str) and update["title"].strip():
                changes["title"] = update["title"].strip()[:200]
            status = (((update.get("_meta") or {}).get("codex") or {}).get("threadStatus") or {}).get("type")
            if status in ("active", "idle") and (status == "active") != session.active:
                session.active = status == "active"
                self._meta(session, **changes)
            elif changes:
                self._meta(session, **changes)

    def _request(self, session, adapter, message):
        method, params = message["method"], message.get("params") or {}
        if method == "session/request_permission":
            blocks, plan = acp_blocks.permission_request(params)
        elif method == "elicitation/create" and params.get("mode", "form") == "form":
            blocks, plan = acp_blocks.elicitation_request(params)
            if not blocks:
                adapter.respond(message["id"], {"action": "decline"})
                self._notice(session, "에이전트가 보낸 입력 요청을 이 화면에서 나타낼 수 없어 거절했습니다.", "error")
                return
        else:
            adapter.refuse(message["id"])
            return
        key = self._new_id(session, "k")
        request = {"key": key, "rpc": message["id"], "adapter": adapter, "plan": plan, "blocks": blocks,
                   "status": "open", "kind": plan["kind"]}
        session.requests[key] = request
        closed = [k for k, r in session.requests.items() if r["status"] != "open"]
        for old in closed[:max(0, len(closed) - RECENT)]:
            del session.requests[old]
        self._upsert(session, self._request_item(request), new=True)
        self._meta(session)

    @staticmethod
    def _request_item(request):
        return {"id": "r:" + request["key"], "type": "request", "kind": request["kind"], "status": request["status"],
                "blocks": copy.deepcopy(request["blocks"])}

    def _close_requests(self, session, status):
        """Ends every open request: cancelled ones are answered, expired ones can no longer be."""
        closed = False
        for request in session.requests.values():
            if request["status"] != "open":
                continue
            if status == "cancelled" and request["adapter"].alive:
                request["adapter"].respond(request["rpc"], acp_blocks.cancelled(request["plan"]))
            request.update(status=status, blocks=acp_blocks.expire(request["blocks"]))
            self._upsert(session, self._request_item(request))
            closed = True
        if closed:
            self._meta(session)

    def on_exit(self, adapter):
        with self.lock:
            session = adapter.session
            if session is None or session.adapter is not adapter:
                return
            session.adapter, session.turn, session.active = None, False, False
            self._close_requests(session, "expired")
            if session.meta["state"] in ("starting", "idle", "running"):
                error = None
                if not adapter.expected:
                    error = "ACP 어댑터가 예기치 않게 종료되었습니다(종료 코드 %s)." % adapter.process.returncode
                    self._notice(session, error, "error")
                self._meta(session, state="stopped", error=error)
            self.log("어댑터 종료: %s (%s)" % (session.meta["key"], adapter.process.returncode))

    # ---------- validation ----------
    def _session(self, key):
        if not isinstance(key, str) or not KEY.match(key) or key not in self.sessions:
            raise HostError("not_found", "ACP 채팅 세션을 찾지 못했습니다.")
        return self.sessions[key]

    @staticmethod
    def _allow(session, op):
        state = session.meta["state"]
        if op not in ALLOWED[state]:
            code = REFUSED.get((op, state), "state")
            raise HostError(code, STATE_TEXT[code], state=state, session=session.public())

    @staticmethod
    def _request_id(value):
        if not isinstance(value, str) or not REQUEST_ID.match(value):
            raise HostError("invalid", "요청 식별자가 올바르지 않습니다.")
        return value

    @staticmethod
    def _spawn_spec(spawn):
        if not isinstance(spawn, dict):
            raise HostError("invalid", "실행 환경이 필요합니다.")
        cwd, env = spawn.get("cwd"), spawn.get("env")
        if not isinstance(cwd, str) or not os.path.isabs(cwd) or "\0" in cwd or not os.path.isdir(cwd):
            raise HostError("invalid", "작업 폴더가 올바르지 않습니다.")
        if (not isinstance(env, dict) or len(env) > 256 or sum(len(k) + len(v) for k, v in env.items()
                                                               if isinstance(k, str) and isinstance(v, str)) > 131072
                or any(not isinstance(k, str) or not isinstance(v, str) or not k or "=" in k or "\0" in k + v
                       for k, v in env.items())):
            raise HostError("invalid", "실행 환경 변수가 올바르지 않습니다.")
        return cwd, env

    # ---------- adapter lifecycle ----------
    def _spawn(self, agent, spawn):
        cwd, env = self._spawn_spec(spawn)
        program = self.adapters / ADAPTERS[agent]
        if not program.exists():
            raise HostError("adapter_missing", "ACP 어댑터가 설치되지 않았습니다. scripts/install-acp-adapters.sh로 설치해 주세요.")
        node = self.node or ("/opt/homebrew/bin/node" if os.access("/opt/homebrew/bin/node", os.X_OK)
                             else shutil.which("node", path=env.get("PATH")))
        if not node:
            raise HostError("adapter_missing", "node를 찾지 못했습니다.")
        with self.lock:
            live = sum(1 for s in self.sessions.values() if s.adapter is not None and s.adapter.alive)
            if live + self.spawning >= MAX_ADAPTERS:
                raise HostError("capacity", "동시에 열 수 있는 ACP 채팅(%d개)이 모두 쓰이고 있습니다." % MAX_ADAPTERS)
            self.spawning += 1
        adapter = None
        try:
            adapter = Adapter(self, agent, [node, str(program)], cwd, env)
            init = adapter.call("initialize", {
                "protocolVersion": 1,
                # notices: an adapter's warnings arrive as notices, not as English lines in the agent's reply.
                "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False,
                                       "elicitation": {"form": {}}, "session": {"notices": {}}},
                "clientInfo": {"name": "sessionholic", "version": "1"}}, 60)
            adapter.capabilities = init.get("agentCapabilities") if isinstance(init.get("agentCapabilities"), dict) else {}
            return adapter
        except (HostError, OSError) as exc:
            if adapter is not None:
                adapter.stop()
            if isinstance(exc, OSError):
                raise HostError("adapter_failed", "ACP 어댑터를 시작하지 못했습니다.")
            raise
        finally:
            with self.lock:
                self.spawning -= 1

    def _apply_chosen(self, session, adapter):
        """A new adapter starts at the defaults: the user's mode and options are set again. A mode that cannot be
        set fails the start: the adapter's default may allow more than the user chose."""
        chosen = session.meta.get("chosen") or {}
        sid = session.meta["sessionId"]
        for config_id, value in (chosen.get("config") or {}).items():
            try:
                result = adapter.call("session/set_config_option", {"sessionId": sid, "configId": config_id, "value": value})
                if isinstance(result.get("configOptions"), list):
                    with self.lock:
                        session.meta["configOptions"] = result["configOptions"]
            except HostError as exc:
                with self.lock:
                    self._notice(session, "설정 %s을(를) 다시 적용하지 못했습니다: %s" % (config_id, exc), "error")
        if chosen.get("mode"):
            try:
                adapter.call("session/set_mode", {"sessionId": sid, "modeId": chosen["mode"]})
            except HostError as exc:
                raise HostError("mode_failed", "권한 모드(%s)를 적용하지 못해 열지 않았습니다: %s" % (chosen["mode"], exc))
            with self.lock:
                session.meta["modes"] = dict(session.meta.get("modes") or {}, currentModeId=chosen["mode"])

    def _wait_started(self, session):
        deadline = time.monotonic() + 180
        while session.meta["state"] == "starting" and time.monotonic() < deadline:
            self.changed.wait(1)

    def _load(self, key, spawn, op):
        """open (stopped → idle) and reclaim (terminal → idle): a new adapter loads the session."""
        with self.lock:
            session = self._session(key)
            self._wait_started(session)
            self._allow(session, op)
            if session.meta["state"] in ("idle", "running"):
                return session.public()
            before = session.meta["state"]
            self._meta(session, state="starting", error=None, terminalId=None if op == "reclaim" else
                       session.meta.get("terminalId"))
        adapter = None
        try:
            adapter = self._spawn(session.meta["agent"], spawn)
            with self.lock:
                self._clear(session)
                session.loading = True
                self._attach(session, adapter)
            result = adapter.call("session/load", {"sessionId": session.meta["sessionId"], "cwd": session.meta["cwd"],
                                                   "mcpServers": []}, 180)
            with self.lock:
                session.loading = False
                if isinstance(result.get("modes"), dict):
                    session.meta["modes"] = result["modes"]
                if isinstance(result.get("configOptions"), list):
                    session.meta["configOptions"] = result["configOptions"]
            self._apply_chosen(session, adapter)
            with self.lock:
                if session.adapter is not adapter:
                    raise HostError("adapter_exit", "ACP 어댑터가 시작 직후 종료되었습니다.")
                self._meta(session, state="idle")
                return session.public()
        except HostError as exc:
            with self.lock:
                session.loading = False
                if adapter is not None and session.adapter is adapter:
                    session.adapter = None
                self._meta(session, state="stopped" if before == "stopped" else before, error=str(exc))
            if adapter is not None:
                adapter.stop()
            raise

    # ---------- ops ----------
    def op_hello(self, request):
        with self.lock:
            live = sum(1 for s in self.sessions.values() if s.adapter is not None and s.adapter.alive)
        return {"protocol": PROTOCOL, "code": self.code, "live": live, "pid": os.getpid()}

    def op_list(self, request):
        with self.lock:
            return {"rev": self.list_rev, "sessions": [s.public() for s in self.sessions.values()
                                                       if s.meta["state"] != "closed"]}

    def op_get(self, request):
        with self.lock:
            session = self._session(request.get("key"))
            return {"session": session.public(), "items": copy.deepcopy(list(session.items.values())), "rev": session.rev}

    def op_create(self, request):
        agent, cwd, home = request.get("agent"), request.get("cwd"), request.get("codexHome")
        mode, request_id = request.get("mode"), self._request_id(request.get("requestId"))
        if agent not in ADAPTERS:
            raise HostError("invalid", "에이전트를 골라 주세요.")
        if agent == "codex" and (not isinstance(home, str) or not HOME_KEY.match(home)):
            raise HostError("invalid", "Codex 계정을 골라 주세요.")
        if agent == "claude":
            home = None
        if mode is not None and (not isinstance(mode, str) or not 0 < len(mode) <= 100):
            raise HostError("invalid", "권한 모드가 올바르지 않습니다.")
        spawn_cwd, _ = self._spawn_spec(request.get("spawn"))
        if cwd != spawn_cwd:
            raise HostError("invalid", "작업 폴더가 올바르지 않습니다.")
        with self.lock:
            entry = self.creates.get(request_id)
            owner = entry is None
            if owner:
                entry = {"done": threading.Event(), "result": None, "error": None}
                remember(self.creates, request_id, entry)
        if not owner:
            entry["done"].wait(240)
            if entry["error"] is not None:
                raise entry["error"]
            if entry["result"] is None:
                raise HostError("busy", "같은 요청을 처리하고 있습니다.")
            return entry["result"]
        adapter = None
        try:
            adapter = self._spawn(agent, request["spawn"])
            created = adapter.call("session/new", {"cwd": cwd, "mcpServers": []}, 120)
            sid = created.get("sessionId")
            if not isinstance(sid, str) or not SESSION_ID.match(sid):
                raise HostError("adapter_error", "ACP 어댑터가 세션 id를 주지 않았습니다.")
            now = int(time.time())
            meta = {"key": "%s-%s" % (agent, sid), "agent": agent, "sessionId": sid, "cwd": cwd, "codexHome": home,
                    "title": None, "state": "starting", "terminalId": None,
                    "modes": created.get("modes") if isinstance(created.get("modes"), dict) else None,
                    "configOptions": created.get("configOptions") if isinstance(created.get("configOptions"), list) else [],
                    "chosen": {"mode": mode, "config": {}}, "createdAt": now, "updatedAt": now, "error": None}
            session = Session(meta)
            with self.lock:
                self.sessions[meta["key"]] = session
                self._attach(session, adapter)
                self._meta(session)
            if mode:
                try:
                    self._apply_chosen(session, adapter)
                except HostError:
                    with self.lock:
                        del self.sessions[meta["key"]]
                        session.adapter = None
                        self.list_rev += 1
                        self.changed.notify_all()
                    (self.sessions_dir / (meta["key"] + ".json")).unlink()
                    adapter.stop()
                    raise
            with self.lock:
                if session.adapter is adapter:
                    self._meta(session, state="idle")
                entry["result"] = {"session": session.public()}
            self.log("세션 생성: %s" % meta["key"])
            return entry["result"]
        except HostError as exc:
            with self.lock:
                self.creates.pop(request_id, None)
            if adapter is not None and adapter.session is None:
                adapter.stop()
            entry["error"] = exc
            raise
        finally:
            entry["done"].set()

    def op_open(self, request):
        return {"session": self._load(request.get("key"), request.get("spawn"), "open")}

    def op_reclaim(self, request):
        return {"session": self._load(request.get("key"), request.get("spawn"), "reclaim")}

    def op_prompt(self, request):
        key, text, request_id = request.get("key"), request.get("text"), self._request_id(request.get("requestId"))
        if not isinstance(text, str) or not text.strip() or len(text.encode()) > 32768:
            raise HostError("invalid", "보낼 글은 32KiB 이하로 써 주세요.")
        with self.lock:
            session = self._session(key)
            if request_id in session.prompts:
                return session.prompts[request_id]
            self._wait_started(session)
            stopped = session.meta["state"] == "stopped"
        if stopped:
            self._load(key, request.get("spawn"), "open")
        with self.lock:
            if request_id in session.prompts:
                return session.prompts[request_id]
            self._allow(session, "prompt")
            if session.meta["state"] != "idle":
                raise HostError("state", STATE_TEXT["state"], state=session.meta["state"], session=session.public())
            adapter = session.adapter
            self._upsert(session, {"id": self._new_id(session, "u"), "type": "user", "text": text}, new=True)
            session.turn = True
            title = session.meta.get("title") or text.strip().splitlines()[0][:80]
            self._meta(session, state="running", title=title, error=None)
            result = {"accepted": True, "session": session.public()}
            remember(session.prompts, request_id, result)
        threading.Thread(target=self._run_prompt, args=(session, adapter, text), daemon=True).start()
        return result

    def _run_prompt(self, session, adapter, text):
        try:
            result = adapter.call("session/prompt", {"sessionId": session.meta["sessionId"],
                                                     "prompt": [{"type": "text", "text": text}]}, None)
            error = None
        except HostError as exc:
            result, error = {}, exc
        with self.lock:
            if session.adapter is not adapter:
                return
            session.turn = False
            reason = result.get("stopReason")
            if error is not None and error.code != "adapter_exit":
                self._notice(session, str(error), "error")
            elif reason == "cancelled":
                self._notice(session, "중지했습니다.")
            elif reason in ("max_tokens", "max_turn_requests", "refusal"):
                self._notice(session, {"max_tokens": "답이 길이 한도에 닿아 멈췄습니다.",
                                       "max_turn_requests": "한 턴의 요청 한도에 닿아 멈췄습니다.",
                                       "refusal": "에이전트가 이 요청을 거절했습니다."}[reason], "error")
            if session.meta["state"] == "running":
                self._meta(session, state="idle")
            self.changed.notify_all()

    def op_cancel(self, request):
        with self.lock:
            session = self._session(request.get("key"))
            self._allow(session, "cancel")
            if session.adapter is not None and (session.turn or session.active):
                session.adapter.notify("session/cancel", {"sessionId": session.meta["sessionId"]})
            self._close_requests(session, "cancelled")
            return {"session": session.public()}

    def op_respond(self, request):
        key, request_key, block_id = request.get("key"), request.get("requestKey"), request.get("blockId")
        action, values, request_id = request.get("action"), request.get("values"), self._request_id(request.get("requestId"))
        if (not isinstance(request_key, str) or not REQUEST_KEY.match(request_key) or not isinstance(block_id, str)
                or not BLOCK_ID.match(block_id) or not isinstance(action, str) or len(action) > 40
                or not isinstance(values if values is not None else {}, dict)):
            raise HostError("invalid", "조작 정보가 올바르지 않습니다.")
        with self.lock:
            session = self._session(key)
            if request_id in session.answers:
                return session.answers[request_id]
            pending = session.requests.get(request_key)
            block = next((b for b in pending["blocks"] if b["id"] == block_id), None) if pending else None
            if block is None:
                raise HostError("not_found", "이 질문을 찾지 못했습니다. 화면을 새로 읽어 주세요.")
            if pending["status"] != "open" or block.get("status") not in acp_blocks.OPEN:
                raise HostError("closed", "이미 답했거나 닫힌 질문입니다.", block=copy.deepcopy(block),
                                item=self._request_item(pending))
            try:
                updated, _ = acp_blocks.answer(block, pending["plan"], action, values or {})
            except ValueError as exc:
                raise HostError("invalid", "선택이나 입력을 확인해 주세요.", reason=str(exc), block=copy.deepcopy(block))
            pending["blocks"] = [updated if b["id"] == block_id else b for b in pending["blocks"]]
            if acp_blocks.answered(pending["blocks"]):
                pending["status"] = "answered"
                pending["adapter"].respond(pending["rpc"], acp_blocks.result(pending["plan"], pending["blocks"], action))
            item = self._request_item(pending)
            self._upsert(session, item)
            session.last = None  # What the agent says after an answer is a new message.
            self._meta(session)
            result = {"item": item, "block": copy.deepcopy(updated), "session": session.public()}
            remember(session.answers, request_id, result)
            return result

    def op_config(self, request):
        mode, config_id, value = request.get("modeId"), request.get("configId"), request.get("value")
        if mode is not None:
            if not isinstance(mode, str) or not 0 < len(mode) <= 100:
                raise HostError("invalid", "권한 모드가 올바르지 않습니다.")
        elif (not isinstance(config_id, str) or not 0 < len(config_id) <= 100
              or not (isinstance(value, bool) or isinstance(value, str) and len(value) <= 200)):
            raise HostError("invalid", "설정 값이 올바르지 않습니다.")
        with self.lock:
            session = self._session(request.get("key"))
            self._allow(session, "config")
            adapter, sid = session.adapter, session.meta["sessionId"]
        if mode is not None:
            adapter.call("session/set_mode", {"sessionId": sid, "modeId": mode})
            with self.lock:
                chosen = dict(session.meta.get("chosen") or {}, mode=mode)
                self._meta(session, chosen=chosen, modes=dict(session.meta.get("modes") or {}, currentModeId=mode))
                return {"session": session.public()}
        result = adapter.call("session/set_config_option", {"sessionId": sid, "configId": config_id, "value": value})
        with self.lock:
            chosen = dict(session.meta.get("chosen") or {})
            chosen["config"] = dict(chosen.get("config") or {}, **{config_id: value})
            changes = {"chosen": chosen}
            if isinstance(result.get("configOptions"), list):
                changes["configOptions"] = result["configOptions"]
            self._meta(session, **changes)
            return {"session": session.public()}

    def op_release(self, request):
        return self._let_go(request.get("key"), "release", "releasing", "terminal")

    def op_close(self, request):
        return self._let_go(request.get("key"), "close", "closing", "closed")

    def _let_go(self, key, op, passing, end):
        """release (→ terminal) and close (→ closed): the turn and open questions are cancelled, the adapter ends."""
        with self.lock:
            session = self._session(key)
            self._allow(session, op)
            if session.meta["state"] == end:
                return {"session": session.public()}
            adapter = session.adapter
            running = session.turn
            if adapter is not None:
                adapter.expected = True
                if running or session.active:
                    adapter.notify("session/cancel", {"sessionId": session.meta["sessionId"]})
            self._close_requests(session, "cancelled")
            self._meta(session, state=passing)
            deadline = time.monotonic() + RELEASE_WAIT
            while session.turn and time.monotonic() < deadline:
                self.changed.wait(0.5)
        if adapter is not None and adapter.alive:
            try:
                adapter.call("session/close", {"sessionId": session.meta["sessionId"]}, 5)
            except HostError:
                pass  # Not every adapter has session/close; ending the process is what counts.
        if adapter is not None:
            adapter.stop()
        with self.lock:
            session.adapter, session.turn, session.active = None, False, False
            self._meta(session, state=end, terminalId=None)
            return {"session": session.public()}

    def op_bind(self, request):
        terminal = request.get("terminalId")
        if not isinstance(terminal, str) or not TERMINAL_ID.match(terminal):
            raise HostError("invalid", "터미널 id가 올바르지 않습니다.")
        with self.lock:
            session = self._session(request.get("key"))
            self._allow(session, "bind")
            self._meta(session, terminalId=terminal)
            return {"session": session.public()}

    def op_shutdown(self, request):
        threading.Thread(target=self.shutdown, daemon=True).start()
        return {}

    def shutdown(self):
        with self.lock:
            self.stopping = True
            adapters = [s.adapter for s in self.sessions.values() if s.adapter is not None]
            self.changed.notify_all()
        for adapter in adapters:
            adapter.stop()
        if self.on_shutdown is not None:
            self.on_shutdown()

    on_shutdown = None

    def reap_idle(self):
        """Adapters left alone this long end; the next open loads the session again."""
        while not self.stopping:
            time.sleep(min(60, max(1, self.idle_seconds / 4)))
            now = time.monotonic()
            with self.lock:
                idle = [s for s in self.sessions.values() if s.meta["state"] == "idle" and s.adapter is not None
                        and not s.turn and not s.active and not s.subscribers and not s.pending()
                        and now - s.touched >= self.idle_seconds]
                for session in idle:
                    session.adapter.expected = True
            for session in idle:
                adapter = session.adapter
                if adapter is not None:
                    adapter.stop()

    # ---------- streams ----------
    def stream_subscribe(self, write, request):
        since = request.get("since", 0)
        if type(since) is not int or since < 0:
            raise HostError("invalid", "since가 올바르지 않습니다.")
        with self.lock:
            session = self._session(request.get("key"))
            session.subscribers += 1
        try:
            write({"ok": True, "rev": session.rev})
            sent = since
            while not self.stopping:
                with self.lock:
                    lines = self._pending_lines(session, sent)
                    if not lines:
                        self.changed.wait(PING_SECONDS)
                        lines = self._pending_lines(session, sent)
                    if lines and lines[-1].get("rev") is not None:
                        sent = lines[-1]["rev"]
                    elif lines:
                        sent = session.rev
                    session.touched = time.monotonic()
                for line in lines or [{"ping": 1}]:
                    write(line)
        finally:
            with self.lock:
                session.subscribers -= 1
                session.touched = time.monotonic()

    @staticmethod
    def _pending_lines(session, sent):
        if sent < session.floor or sent > session.rev:
            return [{"op": "reset"}]
        return [patch for patch in session.patches if patch["rev"] > sent]

    def stream_watch(self, write, request):
        sent = request.get("since", 0)
        if type(sent) is not int:
            raise HostError("invalid", "since가 올바르지 않습니다.")
        write({"ok": True, "rev": self.list_rev})
        sent = self.list_rev if sent == 0 else sent
        while not self.stopping:
            with self.lock:
                if self.list_rev == sent:
                    self.changed.wait(PING_SECONDS)
                rev = self.list_rev
            if rev != sent:
                sent = rev
                write({"rev": rev})
            else:
                write({"ping": 1})

    OPS = ("hello", "list", "get", "create", "open", "prompt", "cancel", "respond", "config", "release", "bind",
           "reclaim", "close", "shutdown")

    def handle(self, connection):
        def write(value):
            connection.sendall((json.dumps(value, ensure_ascii=False) + "\n").encode())
        try:
            connection.settimeout(30)
            reader = connection.makefile("rb")
            line = reader.readline(LINE_LIMIT + 1)
            try:
                if len(line) > LINE_LIMIT:
                    raise HostError("invalid", "요청이 너무 큽니다.")
                try:
                    request = json.loads(line)
                except ValueError:
                    raise HostError("invalid", "요청 형식이 올바르지 않습니다.")
                op = request.get("op") if isinstance(request, dict) else None
                connection.settimeout(PING_SECONDS * 4)
                if op == "subscribe":
                    return self.stream_subscribe(write, request)
                if op == "watch":
                    return self.stream_watch(write, request)
                if op not in self.OPS:
                    raise HostError("invalid", "모르는 요청입니다.")
                connection.settimeout(None)
                result = getattr(self, "op_" + op)(request)
                write(dict(result, ok=True))
            except HostError as exc:
                write(dict(exc.extra, ok=False, code=exc.code, error=str(exc)))
            except OSError:
                raise
            except Exception as exc:  # noqa: BLE001 - one bad request never ends the daemon.
                self.log("요청 처리 실패: %s %s" % (type(exc).__name__, str(exc)[:300]))
                write({"ok": False, "code": "internal", "error": "ACP 데몬이 요청을 처리하지 못했습니다."})
        except OSError:
            pass  # The board went away; nothing to answer.
        finally:
            connection.close()


def serve(directory, adapters, detach=False):
    directory = Path(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.chmod(0o700)
    if detach:
        # The board's child (already in its own session, setsid) forks once more and returns, so
        # this daemon is no child of the board and a restart of the board's service leaves it.
        if os.fork():
            os._exit(0)
        null = os.open(os.devnull, os.O_RDWR)
        for fd in (0, 1):
            os.dup2(null, fd)
        os.dup2(os.open(str(directory / "host.log"), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600), 2)
    lock = open(str(directory / "host.lock"), "a")
    try:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno in (errno.EAGAIN, errno.EACCES):
            return 0  # Another daemon already serves this folder.
        raise
    log = Log(directory / "host.log")
    path = directory / "host.sock"
    if path.exists() or path.is_symlink():
        path.unlink()
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    previous = os.umask(0o177)
    try:
        listener.bind(str(path))
    finally:
        os.umask(previous)
    path.chmod(0o600)
    listener.listen(32)
    host = Host(directory, adapters, node=os.environ.get("SESSIONHOLIC_ACP_NODE") or None, log=log)
    if os.environ.get("SESSIONHOLIC_ACP_IDLE"):
        host.idle_seconds = float(os.environ["SESSIONHOLIC_ACP_IDLE"])
    stop = threading.Event()

    def finish():
        stop.set()
        try:
            path.unlink()
        except OSError:
            pass
        try:
            listener.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    host.on_shutdown = finish
    signal.signal(signal.SIGTERM, lambda *args: threading.Thread(target=host.shutdown, daemon=True).start())
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    threading.Thread(target=host.reap_idle, daemon=True).start()
    log("시작: pid %d, code %s" % (os.getpid(), host.code))
    while not stop.is_set():
        try:
            readable, _, _ = select.select([listener], [], [], 1.0)
            if not readable:
                continue
            connection, _ = listener.accept()
        except OSError:
            if stop.is_set():
                break
            continue
        threading.Thread(target=host.handle, args=(connection,), daemon=True).start()
    log("종료: pid %d" % os.getpid())
    listener.close()
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="하던일 ACP 채팅 상주 데몬")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("serve")
    run.add_argument("--dir", required=True)
    run.add_argument("--adapters")
    run.add_argument("--detach", action="store_true")
    args = parser.parse_args(argv)
    directory = Path(args.dir).expanduser().absolute()
    adapters = args.adapters or os.environ.get("SESSIONHOLIC_ACP_ADAPTERS") or str(
        directory.parent / "acp-adapters/node_modules/.bin")
    return serve(directory, adapters, detach=args.detach)


if __name__ == "__main__":
    sys.exit(main())
