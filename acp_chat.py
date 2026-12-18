"""하던일 보드 쪽 ACP 채팅: acp_host 데몬 클라이언트와 기동, 계정 경계 계산, /api/acp-chat/* 처리,
목록 장식, 데몬 목록 감시, 터미널 넘겨받기.

데몬이 세션 상태의 유일한 원본이다. 보드는 목록을 메모리에 받아 두고(감시 스레드), 스냅샷을 만들 때 그 목록으로만
장식한다(소켓 호출 없음). 기존 채팅 경로는 ACP가 가진 세션에 쓰지 못한다(refuse_native_write).
"""
import fcntl
import json
import os
from pathlib import Path
import re
import select
import socket
import subprocess
import sys
import threading
import time

import acp_host

HOST_SCRIPT = Path(__file__).resolve().parent / "acp_host.py"
PREFIX = "/api/acp-chat/"
MAX_STREAMS = 8
TEXT_LIMIT = 32768
REPLY_LIMIT = 64 * 1024 * 1024
OWNED = "ACP 채팅이 쓰고 있는 세션입니다. ACP 채팅 창에서 이어 주세요."
NATIVE_WRITES = ("/api/chat/send", "/api/chat/prompt", "/api/chat/command", "/api/plan", "/api/session/action")
STATUS = {"invalid": 400, "not_found": 404, "busy": 409, "terminal": 409, "state": 409, "closed": 409,
          "capacity": 409, "mode_failed": 409, "adapter_exit": 409, "adapter_error": 409, "in_use": 409, "adapter_missing": 503,
          "adapter_failed": 503, "timeout": 504, "internal": 503}
# ACP chats are opened by hand on the board: listed with 일반 sessions, not the agents' runs.
HUMAN = {"initiator": "human", "initiatorEvidence": "acp-chat"}
MODES = {
    "claude": [{"id": "default", "label": "매번 확인"}, {"id": "acceptEdits", "label": "편집은 자동 허용"},
               {"id": "plan", "label": "계획만"}, {"id": "auto", "label": "자동 판단"},
               {"id": "bypassPermissions", "label": "모두 허용"}],
    "codex": [{"id": "read-only", "label": "읽기 전용"}, {"id": "workspace-write", "label": "작업 폴더 쓰기"},
              {"id": "agent", "label": "에이전트"}, {"id": "agent-full-access", "label": "전체 접근"}],
}


class AcpError(Exception):
    def __init__(self, status, message, code=None, **extra):
        super().__init__(message)
        self.status = status
        self.payload = dict(extra, error=message, **({"code": code} if code else {}))


def unavailable():
    return AcpError(503, "ACP 채팅 연결을 준비하지 못했습니다. 잠시 뒤 다시 시도해 주세요.", "acp_unavailable")


class Lines:
    """Newline-delimited JSON from a socket, with a timeout per read (None: nothing arrived)."""

    def __init__(self, connection):
        self.connection, self.buffer = connection, b""

    def read(self, timeout):
        while b"\n" not in self.buffer:
            if not select.select([self.connection], [], [], timeout)[0]:
                return None
            data = self.connection.recv(1 << 16)
            if not data:
                raise EOFError
            self.buffer += data
            if len(self.buffer) > REPLY_LIMIT:
                raise ValueError("ACP 데몬 응답이 너무 큽니다.")
        line, _, self.buffer = self.buffer.partition(b"\n")
        return json.loads(line)


class AcpChat:
    def __init__(self, board, terminals, workflow, state_dir, security_headers=None, home=None, directory=None,
                 adapters=None):
        self.board, self.terminals, self.workflow = board, terminals, workflow
        self.directory = Path(directory) if directory else Path(state_dir) / "acp-host"
        self.adapters = str(adapters or os.environ.get("SESSIONHOLIC_ACP_ADAPTERS")
                            or Path(state_dir) / "acp-adapters/node_modules/.bin")
        self.home = Path(home) if home else None
        self.security_headers = security_headers or {}
        self.code = acp_host.code_version()
        self.sessions, self.lock, self.start_lock = [], threading.Lock(), threading.Lock()
        self.checked = False
        self.streams = threading.BoundedSemaphore(MAX_STREAMS)
        self.stopped = threading.Event()
        self.on_change = None

    # ---------- daemon ----------
    @property
    def socket_path(self):
        return self.directory / "host.sock"

    def connect(self, request, timeout=30):
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            connection.settimeout(timeout)
            connection.connect(str(self.socket_path))
            connection.sendall((json.dumps(request, ensure_ascii=False) + "\n").encode())
        except BaseException:
            connection.close()
            raise
        return connection

    def call(self, op, timeout=30, **fields):
        connection = self.connect(dict(fields, op=op), timeout)
        try:
            reply = Lines(connection).read(timeout)
        finally:
            connection.close()
        if not isinstance(reply, dict):
            raise ValueError("ACP 데몬 응답이 없습니다.")
        return reply

    def request(self, op, timeout=30, **fields):
        """One daemon op; starts the daemon when none answers. A refusal becomes AcpError."""
        try:
            if not self.checked:
                self.ensure_host()
            try:
                reply = self.call(op, timeout, **fields)
            except (FileNotFoundError, ConnectionRefusedError):
                # Nothing was sent: starting the daemon and sending once more cannot repeat an op.
                self.checked = False
                self.ensure_host()
                reply = self.call(op, timeout, **fields)
        except (OSError, ValueError, EOFError):
            raise unavailable() from None
        if not reply.get("ok"):
            extra = {k: v for k, v in reply.items() if k in ("session", "block", "item", "state", "reason")}
            raise AcpError(STATUS.get(reply.get("code"), 503), str(reply.get("error") or "ACP 채팅 요청을 처리하지 못했습니다."),
                           reply.get("code"), **extra)
        return reply

    def hello(self):
        try:
            return self.call("hello", 5)
        except (OSError, ValueError, EOFError):
            return None

    def ensure_host(self):
        """A daemon of this code answers, else one is started. One with other code is replaced only while it
        holds no adapter (a deploy then takes over at the next quiet moment)."""
        with self.start_lock:
            if self.checked:
                return
            hello = self.hello()
            if hello is not None and hello.get("code") != self.code:
                if hello.get("live") == 0:
                    self.call("shutdown", 5)
                    self._wait_released()
                    hello = None
                else:
                    sys.stderr.write("ACP 데몬 코드가 달라도 열린 채팅이 있어 그대로 씁니다.\n")
            if hello is None:
                self.start_host()
                deadline = time.monotonic() + 10
                while hello is None and time.monotonic() < deadline:
                    time.sleep(0.1)
                    hello = self.hello()
                if hello is None:
                    raise unavailable()
            self.checked = True

    def _wait_released(self):
        """Until the old daemon let go of its lock, so the new one does not step aside for it."""
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            with open(str(self.directory / "host.lock"), "a") as lock:
                try:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return
                except OSError:
                    time.sleep(0.1)

    def start_host(self):
        """Its own session (setsid) and a second fork inside acp_host: no child of the board, so a restart of the
        board's service leaves it and its adapters running."""
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        process = subprocess.Popen([sys.executable, "-I", str(HOST_SCRIPT), "serve", "--dir", str(self.directory),
                                    "--adapters", self.adapters, "--detach"],
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   close_fds=True, start_new_session=True, cwd=str(self.directory))
        try:
            process.wait(10)
        except subprocess.TimeoutExpired:
            pass  # Whether a daemon answers is what counts (ensure_host asks).

    # ---------- list ----------
    def refresh(self):
        try:
            reply = self.call("list", 10)
        except (OSError, ValueError, EOFError):
            return
        if reply.get("ok"):
            with self.lock:
                self.sessions = reply["sessions"]
            if self.on_change is not None:
                self.on_change()

    def start_watch(self, on_change):
        self.on_change = on_change
        threading.Thread(target=self._watch, daemon=True, name="acp-chat-watch").start()

    def _watch(self):
        """Follows the daemon's list. When no daemon answers it starts one only if sessions are on record (after a
        reboot or a crash), never for a board that has none."""
        while not self.stopped.is_set():
            connection = None
            try:
                try:
                    connection = self.connect({"op": "watch", "since": 0}, 60)
                except (FileNotFoundError, ConnectionRefusedError):
                    self.checked = False
                    if not any((self.directory / "sessions").glob("*.json")):
                        self.stopped.wait(5)
                        continue
                    try:
                        self.ensure_host()
                    except AcpError:
                        self.stopped.wait(30)
                    continue
                lines = Lines(connection)
                while not self.stopped.is_set():
                    line = lines.read(1.0)
                    if line is not None and "rev" in line:
                        self.refresh()
            except (OSError, ValueError, EOFError):
                pass
            finally:
                if connection is not None:
                    connection.close()
            self.stopped.wait(2)

    def close(self):
        self.stopped.set()

    def local_host(self):
        return next((host["name"] for host in self.board.hosts if host.get("local")), None)

    def _owned(self):
        with self.lock:
            return {(s["agent"], s["sessionId"]): s for s in self.sessions if s.get("state") != "closed"}

    @staticmethod
    def _row_ids(agent, row):
        return {row.get("id")} if agent == "codex" else {row.get("sessionId"), row.get("id")}

    def decorate(self, snapshot):
        """Adds ACP sessions to the local host's list (board.snapshot() is a copy of its own). A native row of
        the same conversation is marked instead of listed twice."""
        owned = self._owned()
        if not owned:
            return snapshot
        local = self.local_host()
        host = next((row for row in snapshot.get("hosts") or [] if row.get("name") == local), None)
        if host is None:
            return snapshot
        if not isinstance(host.get("data"), dict):
            host["data"] = {"claude": [], "codex": []}
        for (agent, sid), session in owned.items():
            rows = host["data"].setdefault(agent, [])
            mark = {"key": session["key"], "state": session["state"], "terminalId": session.get("terminalId"),
                    "pending": session.get("pending", 0)}
            native = [row for row in rows if isinstance(row, dict) and sid in self._row_ids(agent, row)]
            for row in native:
                row.update(HUMAN, acp=dict(mark))
                # The adapter runs Claude through its SDK; the user still opened this chat by hand.
                if row.get("entrypoint") == "sdk-cli":
                    row["entrypoint"] = "acp"
                if session["state"] != "terminal":
                    # ACP is the writer: its state, not the native runtime observer's. An ACP Codex runs no
                    # app-server of its own, so the observer reads such a conversation "closed".
                    row["phase"], row["runtimeKnown"] = session["phase"], True
                    for field in ("runtimeObservation", "lastKnown", "runtimeReason"):
                        row.pop(field, None)
            if not native:
                rows.append(dict(self._row(agent, sid, session), acp=mark))
        return snapshot

    @staticmethod
    def _row(agent, sid, session):
        """The row listed for a conversation ACP holds that no native row lists (yet)."""
        return {"id": sid, "sessionId": sid, "agent": agent, "home": session.get("codexHome") or ".claude",
                "kind": "acp", "cwd": session["cwd"], "title": session.get("title") or "ACP 채팅",
                "phase": session["phase"], "updatedAt": session.get("updatedAt"),
                "lastSeenAt": session.get("updatedAt"), **HUMAN}

    def listed(self, given):
        """The row decorate() lists for this reference when ACP holds its conversation, else None: display
        marks (읽음·연 시각) of a card the collector has not listed yet name it."""
        if not isinstance(given, dict) or given.get("host") != self.local_host():
            return None
        agent, sid = given.get("agent"), given.get("id")
        if not isinstance(agent, str) or not isinstance(sid, str):
            return None
        session = self._owned().get((agent, sid))
        if session is None or (given.get("home") or ".claude") != (session.get("codexHome") or ".claude"):
            return None
        return dict(self._row(agent, sid, session), host=given["host"])

    def drop_owned(self, rows):
        """recoverySessions rows of a conversation ACP holds are left out (it is listed already)."""
        owned = self._owned()
        if not owned:
            return rows
        local = self.local_host()
        return [row for row in rows if not (row.get("host") == local and any(
            (row.get("agent"), value) in owned for value in self._row_ids(row.get("agent"), row) if value))]

    def owns(self, source):
        if not isinstance(source, dict) or source.get("host") != self.local_host():
            return False
        owned = self._owned()
        ids = self._row_ids(source.get("agent"), source)
        if source.get("agent") == "claude" and not source.get("sessionId"):
            # A Claude row's id may be its process's, not the conversation's: the board's own row says which.
            try:
                ids.add(self.board.source(source).get("sessionId"))
            except ValueError:
                pass
        return any((source.get("agent"), value) in owned for value in ids if value)

    def refuse_native_write(self, path, data):
        """One writer per conversation: the board's terminal chat routes refuse one ACP holds."""
        if not self._owned():
            return None
        if path == "/api/launch":
            with self.workflow.lock:
                saved = self.workflow.plans.get(data.get("planId"))
            source = saved[1] if saved else None
        elif path in NATIVE_WRITES:
            source = data.get("source")
        else:
            return None
        if not self.owns(source):
            return None
        return {"error": OWNED, "code": "acp_owned", "dispatchState": "not_started"}

    # ---------- validation and environment ----------
    def home_path(self):
        return self.home or Path.home()

    @staticmethod
    def key(value):
        if not isinstance(value, str) or not acp_host.KEY.match(value):
            raise AcpError(400, "ACP 채팅 세션을 다시 골라 주세요.", "invalid")
        return value

    @staticmethod
    def request_id(value):
        if not isinstance(value, str) or not acp_host.REQUEST_ID.match(value):
            raise AcpError(400, "요청 식별자가 올바르지 않습니다.", "invalid")
        return value

    def check_cwd(self, value):
        if (not isinstance(value, str) or not value or len(value) > 4096
                or any(ord(char) < 32 for char in value)):
            raise AcpError(400, "작업 폴더를 입력해 주세요.", "invalid")
        path = Path(value)
        if not path.is_absolute() or ".." in path.parts:
            raise AcpError(400, "작업 폴더는 절대 경로로 입력해 주세요.", "invalid")
        resolved = path.resolve()
        if not resolved.is_dir():
            raise AcpError(400, "작업 폴더가 이 기기에 없습니다.", "invalid")
        home = self.home_path().resolve()
        if resolved != home and home not in resolved.parents:
            raise AcpError(400, "홈 폴더 아래의 작업 폴더만 쓸 수 있습니다.", "invalid")
        uid = os.getuid()
        for hidden in ("/tmp/claude-%d" % uid, "/private/tmp/claude-%d" % uid):
            if str(resolved) == hidden or str(resolved).startswith(hidden + "/"):
                raise AcpError(400, "이 폴더에서는 ACP 채팅을 열 수 없습니다.", "invalid")
        return str(resolved)

    def _profiles(self):
        import launch
        try:
            return {profile["id"]: profile for profile in launch.discover_profiles(self.home_path())}
        except ValueError as exc:
            raise AcpError(409, str(exc), "profile")

    def _codex_accounts(self, cwd, profiles):
        """Codex accounts that may run in this folder: available and within the folder's boundary."""
        import launch
        import settings
        config = settings.load(self.home_path())
        accounts = []
        for profile in profiles.values():
            if profile["agent"] != "codex" or not profile["available"]:
                continue
            group = launch.source_environment({"agent": "codex", "cwd": cwd, "home": profile["home"]}, self.home_path())
            if not settings.crosses_boundary("codex", group, profile.get("environment", "default"), config):
                accounts.append({"key": profile["home"], "label": profile.get("label") or profile["home"], "group": group})
        return accounts

    def spawn(self, agent, cwd, codex_home):
        """The adapter's cwd and environment, decided again for every start (an account may be stopped since)."""
        import launch
        cwd = self.check_cwd(cwd)
        profiles = self._profiles()
        home = self.home_path()
        try:
            if agent == "claude":
                profile = profiles.get("claude:default")
                if profile is None or not profile["available"]:
                    raise AcpError(409, (profile or {}).get("reason") or "이 기기의 Claude를 쓸 수 없습니다.", "profile")
                group = launch.source_environment({"agent": "claude", "cwd": cwd, "home": ".claude"}, home)
                return {"cwd": cwd, "env": launch._environment(home, "claude", ".claude", group)}
            if agent != "codex" or not isinstance(codex_home, str) or not acp_host.HOME_KEY.match(codex_home):
                raise AcpError(400, "Codex 계정을 골라 주세요.", "invalid")
            account = next((a for a in self._codex_accounts(cwd, profiles) if a["key"] == codex_home), None)
            if account is None:
                profile = profiles.get("codex:" + codex_home)
                reason = profile["reason"] if profile and not profile["available"] else "이 폴더와 실행 환경 경계가 다른 Codex 계정입니다."
                raise AcpError(409, reason, "boundary")
            env = launch._environment(home, "codex", codex_home, account["group"])
            binary = launch._binary("codex", home)
            if binary:
                env["CODEX_PATH"] = binary  # codex-acp runs this CLI, the same one a terminal resume uses.
            return {"cwd": cwd, "env": env}
        except ValueError as exc:
            raise AcpError(409, str(exc), "boundary")

    def adapter_ready(self, agent):
        return (Path(self.adapters) / acp_host.ADAPTERS[agent]).exists()

    def options(self, cwd):
        profiles = self._profiles()
        claude = profiles.get("claude:default")
        agents = {"claude": {"available": bool(claude and claude["available"]),
                             "reason": None if claude and claude["available"] else
                             (claude or {}).get("reason") or "이 기기에 Claude 설정이 없습니다."},
                  "codex": {"available": False, "reason": None, "accounts": []}}
        reason = None
        if cwd:
            try:
                cwd = self.check_cwd(cwd)
                accounts = self._codex_accounts(cwd, profiles)
            except AcpError as exc:
                reason, accounts = str(exc), []
            except ValueError as exc:
                reason, accounts = str(exc), []
        else:
            accounts = [{"key": p["home"], "label": p.get("label") or p["home"]}
                        for p in profiles.values() if p["agent"] == "codex" and p["available"]]
        agents["codex"]["accounts"] = [{"key": a["key"], "label": a["label"]} for a in accounts]
        agents["codex"]["available"] = bool(accounts)
        if not accounts:
            agents["codex"]["reason"] = reason or "이 폴더에서 쓸 수 있는 Codex 계정이 없습니다."
        for agent, row in agents.items():
            if row["available"] and not self.adapter_ready(agent):
                row.update(available=False, reason="ACP 어댑터가 설치되지 않았습니다.")
            if reason and agent == "claude":
                row.update(available=False, reason=reason)
        available = any(row["available"] for row in agents.values())
        return {"available": available,
                "reason": None if available else reason or next(r["reason"] for r in agents.values() if r["reason"]),
                "agents": agents, "modes": MODES, "recentCwds": self.recent_cwds()}

    def recent_cwds(self):
        local = self.local_host()
        snapshot = self.board.snapshot()
        host = next((row for row in snapshot["hosts"] if row.get("name") == local), None)
        rows = [row for agent in ("claude", "codex") for row in ((host or {}).get("data") or {}).get(agent, [])
                if isinstance(row, dict) and isinstance(row.get("cwd"), str)]
        rows.sort(key=lambda row: row.get("updatedAt") or 0, reverse=True)
        home = str(self.home_path())
        seen = []
        for row in rows:
            if row["cwd"] not in seen and (row["cwd"] + "/").startswith(home + "/"):
                seen.append(row["cwd"])
        return seen[:20]

    def meta(self, key):
        """A session's meta from the list (agent, cwd and account never change), else from the daemon."""
        with self.lock:
            found = next((s for s in self.sessions if s["key"] == key), None)
        return found or self.request("get", key=key)["session"]

    def spawn_of(self, key):
        meta = self.meta(key)
        return meta, self.spawn(meta["agent"], meta["cwd"], meta.get("codexHome"))

    # ---------- HTTP ----------
    def get(self, handler, path, query):
        try:
            if path == PREFIX + "options":
                return handler.send_json(200, self.options(query.get("cwd")))
            if path == PREFIX + "state":
                reply = self.request("get", key=self.key(query.get("session")))
                return handler.send_json(200, {k: reply[k] for k in ("session", "items", "rev")})
            if path == PREFIX + "events":
                return self.events(handler, query)
        except AcpError as exc:
            return handler.send_json(exc.status, exc.payload)
        return handler.send_json(404, {"error": "없는 경로입니다."})

    def post(self, handler, path, data):
        operation = {"create": self.create, "open": self.open, "prompt": self.prompt, "cancel": self.cancel,
                     "action": self.action, "config": self.config, "handoff": self.handoff,
                     "return": self.return_to_chat, "close": self.close_chat}.get(path[len(PREFIX):])
        if operation is None:
            return handler.send_json(404, {"error": "없는 경로입니다."})
        try:
            return handler.send_json(200, operation(data))
        except AcpError as exc:
            return handler.send_json(exc.status, exc.payload)

    def create(self, data):
        agent, request_id = data.get("agent"), self.request_id(data.get("requestId"))
        if agent not in acp_host.ADAPTERS:
            raise AcpError(400, "에이전트를 골라 주세요.", "invalid")
        mode = data.get("mode")
        if mode is not None and (not isinstance(mode, str) or not 0 < len(mode) <= 100):
            raise AcpError(400, "권한 모드가 올바르지 않습니다.", "invalid")
        home = data.get("codexHome") if agent == "codex" else None
        spawn = self.spawn(agent, data.get("cwd"), home)
        reply = self.request("create", 240, agent=agent, cwd=spawn["cwd"], codexHome=home, mode=mode or None,
                             requestId=request_id, spawn=spawn)
        self.refresh()
        return {"session": reply["session"]}

    def open(self, data):
        key = self.key(data.get("session"))
        meta, spawn = self.spawn_of(key)
        if meta["state"] in ("idle", "running"):
            return {"session": meta}
        return {"session": self.request("open", 240, key=key, spawn=spawn)["session"]}

    def prompt(self, data):
        key, request_id, text = self.key(data.get("session")), self.request_id(data.get("requestId")), data.get("text")
        if not isinstance(text, str) or not text.strip() or len(text.encode()) > TEXT_LIMIT:
            raise AcpError(400, "보낼 글은 32KiB 이하로 써 주세요.", "invalid")
        _, spawn = self.spawn_of(key)
        reply = self.request("prompt", 240, key=key, text=text, requestId=request_id, spawn=spawn)
        return {"accepted": reply["accepted"], "session": reply["session"]}

    def cancel(self, data):
        return {"session": self.request("cancel", key=self.key(data.get("session")))["session"]}

    def action(self, data):
        key, request_id = self.key(data.get("session")), self.request_id(data.get("requestId"))
        values = data.get("values", {})
        if not isinstance(values, dict) or not isinstance(data.get("requestKey"), str) \
                or not isinstance(data.get("blockId"), str) or not isinstance(data.get("action"), str):
            raise AcpError(400, "조작 정보가 올바르지 않습니다.", "invalid")
        reply = self.request("respond", key=key, requestKey=data["requestKey"], blockId=data["blockId"],
                             action=data["action"], values=values, requestId=request_id)
        return {k: reply[k] for k in ("item", "block", "session")}

    def close_chat(self, data):
        """Ends the chat for good: a running turn is cancelled and the adapter ends (closed). A terminal it was handed
        to keeps the conversation as a native session."""
        try:
            return {"session": self.request("close", 60, key=self.key(data.get("session")))["session"]}
        finally:
            self.refresh()

    def config(self, data):
        key = self.key(data.get("session"))
        if "modeId" in data:
            reply = self.request("config", 60, key=key, modeId=data["modeId"])
        else:
            reply = self.request("config", 60, key=key, configId=data.get("configId"), value=data.get("value"))
        return {"session": reply["session"]}

    def _terminal(self, terminal_id):
        return next((row for row in self.terminals.list() if row.get("id") == terminal_id), None)

    def handoff(self, data):
        """Terminal takeover: the adapter lets go of the conversation, then the native CLI resumes it."""
        import launch
        key, request_id = self.key(data.get("session")), self.request_id(data.get("requestId"))
        meta = self.meta(key)
        if meta["state"] == "terminal" and meta.get("terminalId"):
            row = self._terminal(meta["terminalId"])
            if row is not None and row.get("alive") and not row.get("closed"):
                return {"terminal": row, "session": meta}
        agent, sid, cwd = meta["agent"], meta["sessionId"], meta["cwd"]
        spawn = self.spawn(agent, cwd, meta.get("codexHome"))
        binary = launch._binary(agent, self.home_path())
        if not binary:
            raise AcpError(409, "이 기기에 %s CLI가 없습니다." % agent, "profile")
        env = {k: v for k, v in spawn["env"].items() if k != "CODEX_PATH"}
        local = self.local_host()
        if agent == "claude":
            argv = [binary, "--resume", sid]
            native = {"host": local, "agent": "claude", "id": sid, "home": None, "cwd": spawn["cwd"],
                      "kind": "interactive", "sessionId": sid}
        else:
            # Without the shared background server: that server keeps the thread loaded (an active
            # writer) for about a minute after the CLI quits, which refused "채팅으로 돌아오기" meanwhile.
            argv = [binary, "resume", sid, "--cd", spawn["cwd"], "--no-daemon"]
            native = {"host": local, "agent": "codex", "id": sid, "home": meta["codexHome"], "cwd": spawn["cwd"]}
        metadata = {"title": meta.get("title") or "ACP 채팅", "host": local, "mode": "resume",
                    "createdAt": int(time.time()), "acpSession": key, "nativeSource": native}
        terminal_key = "acp-chat:%s:%s" % (key, request_id)
        try:
            with self.terminals.reserve(terminal_key):
                self.request("release", 60, key=key)
                try:
                    terminal = self.terminals.create(terminal_key, argv, spawn["cwd"], env, metadata)
                except (ValueError, RuntimeError, OSError) as exc:
                    raise AcpError(409, "터미널을 열지 못했습니다(%s). '채팅으로 돌아오기'로 되돌릴 수 있습니다." % exc,
                                   "terminal_failed")
                session = self.request("bind", key=key, terminalId=terminal["id"])["session"]
        except RuntimeError as exc:
            raise AcpError(409, str(exc), "terminal_full")
        finally:
            self.refresh()
        return {"terminal": terminal, "session": session}

    def return_to_chat(self, data):
        """Back from the terminal: its CLI ends first (one writer), then a new adapter loads the conversation."""
        key = self.key(data.get("session"))
        meta = self.request("get", key=key)["session"]
        if meta["state"] in ("idle", "running"):
            return {"session": meta}
        if meta["state"] != "terminal":
            raise AcpError(409, acp_host.STATE_TEXT["state"], "state", session=meta)
        if meta.get("terminalId"):
            row = self._terminal(meta["terminalId"])
            if row is not None and row.get("alive") and not row.get("closed"):
                try:
                    self.terminals.close_terminal(meta["terminalId"])
                except (ValueError, RuntimeError, OSError) as exc:
                    raise AcpError(409, "터미널을 닫지 못했습니다: %s" % exc, "terminal_open")
                row = self._terminal(meta["terminalId"])
                if row is not None and row.get("alive"):
                    raise AcpError(409, "터미널이 아직 닫히지 않았습니다. 잠시 뒤 다시 시도해 주세요.", "terminal_open")
        spawn = self.spawn(meta["agent"], meta["cwd"], meta.get("codexHome"))
        try:
            return {"session": self.request("reclaim", 240, key=key, spawn=spawn)["session"]}
        finally:
            self.refresh()

    def events(self, handler, query):
        key = self.key(query.get("session"))
        try:
            since = int(query.get("since") or 0)
        except ValueError:
            since = -1
        if since < 0:
            raise AcpError(400, "since가 올바르지 않습니다.", "invalid")
        if not self.streams.acquire(blocking=False):
            return handler.send_json(503, {"error": "실시간 연결이 너무 많습니다. 잠시 뒤 다시 연결합니다.",
                                           "code": "events_busy"}, {"Retry-After": "10"})
        connection = None
        try:
            try:
                if not self.checked:
                    self.ensure_host()
                connection = self.connect({"op": "subscribe", "key": key, "since": since})
                lines = Lines(connection)
                first = lines.read(10)
            except (OSError, ValueError, EOFError):
                raise unavailable() from None
            if not isinstance(first, dict) or not first.get("ok"):
                code = (first or {}).get("code")
                return handler.send_json(STATUS.get(code, 503), {"error": (first or {}).get("error") or "연결하지 못했습니다.",
                                                                 "code": code})
            handler.send_response(200)
            for name, value in self.security_headers.items():
                handler.send_header(name, value)
            handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
            handler.send_header("Cache-Control", "no-store")
            handler.send_header("X-Accel-Buffering", "no")
            handler.end_headers()
            handler.close_connection = True
            if handler.command == "HEAD":
                return None
            handler.connection.settimeout(30)
            handler.stream_write(b": open\n\n")
            while not self.stopped.is_set():
                line = lines.read(1.0)
                if line is None:
                    if handler.peer_closed():
                        break
                    continue
                if "ping" in line:
                    chunk = b": ping\n\n"
                elif line.get("op") == "reset":
                    chunk = b"event: reset\ndata: {}\n\n"
                else:
                    chunk = b"event: patch\ndata: " + json.dumps(line, ensure_ascii=False).encode() + b"\n\n"
                handler.stream_write(chunk)
        except (OSError, ValueError, EOFError):
            pass  # The page or the daemon went away; the page reconnects with since.
        finally:
            if connection is not None:
                connection.close()
            self.streams.release()
        return None
