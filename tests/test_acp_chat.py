"""acp_chat(보드 쪽): 계정 경계·cwd 검증·목록 장식·기존 쓰기 경로 거절과, 실제 데몬(가짜 에이전트)을 둔 /api/acp-chat/* HTTP."""
from contextlib import contextmanager
import http.client
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import acp_chat  # noqa: E402
import launch  # noqa: E402
import server  # noqa: E402
import test_goals_http  # noqa: E402

setUpModule = test_goals_http.setUpModule
FAKE = Path(__file__).resolve().parent / "fake_acp_agent.py"
LOCAL = {"name": "local", "label": "이 기기", "local": True, "python": "/usr/bin/python3", "ssh": None}
SID = "0b5e7a52-3c1d-4e8f-9a2b-6c7d8e9f0a1b"


def fixture_home(root):
    """A home with a default and an isolated Codex account, Claude, and an Isolated project folder."""
    home = root / "home"
    for key in (".codex", ".codex-isolated"):
        (home / key).mkdir(parents=True)
        (home / key / "auth.json").write_text("fixture: do not read")
    (home / ".claude").mkdir()
    (home / "Isolated/app").mkdir(parents=True)
    (home / "plain").mkdir()
    config = home / ".config/sessionholic/config.json"
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({"version": 1, "environments": {"isolated": {
        "label": "격리 환경", "variables": {"GIT_CONFIG_NOSYSTEM": "1"}}}, "profiles": [
        {"agent": "codex", "home": ".codex-isolated", "environment": "isolated", "label": "Fixture"}],
        "projects": [{"id": "isolated", "label": "Isolated", "root": str(home / "Isolated"), "environment": "isolated"}]}))
    config.chmod(0o600)
    return home


def fixture_adapters(root):
    adapters = root / "bin"
    adapters.mkdir()
    for name in ("claude-agent-acp", "codex-acp"):
        (adapters / name).symlink_to(FAKE)
    return adapters


class FakeTerminals:
    def __init__(self):
        self.rows, self.reserved = [], []

    @contextmanager
    def reserve(self, key):
        self.reserved.append(key)
        yield

    def create(self, key, argv, cwd, env, metadata=None):
        row = {"id": secrets.token_hex(16), "key": key, "alive": True, "closed": False, "metadata": metadata,
               "argv": argv, "cwd": cwd, "env": env}
        self.rows.append(row)
        return {k: row[k] for k in ("id", "key", "alive", "closed", "metadata")}

    def list(self):
        return [dict(row) for row in self.rows]

    def close_terminal(self, terminal_id):
        row = next(r for r in self.rows if r["id"] == terminal_id)
        row.update(alive=False, closed=True)
        return {"ok": True}

    def close(self):
        pass


class AcpChatUnitTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="acpu-", dir="/tmp")).resolve()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.home = fixture_home(self.root)
        self.adapters = fixture_adapters(self.root)
        binary = patch.object(launch, "_binary", side_effect=lambda agent, home: "/native/" + agent)
        binary.start()
        self.addCleanup(binary.stop)
        self.snapshot = {"hosts": [{"name": "local", "data": {"claude": [], "codex": []}}]}
        self.board = SimpleNamespace(hosts=[LOCAL], snapshot=lambda: json.loads(json.dumps(self.snapshot)),
                                     source=self.board_source)
        self.workflow = SimpleNamespace(lock=threading.Lock(), plans={})
        self.chat = acp_chat.AcpChat(self.board, None, self.workflow, self.root / "s", home=self.home,
                                     adapters=self.adapters)

    def board_source(self, ref):
        if ref.get("id") == "agent-row":
            return dict(ref, sessionId=SID)
        raise ValueError("목록에서 작업을 다시 선택해 주세요.")

    def test_cwd_must_be_an_existing_absolute_folder_under_home(self):
        self.assertEqual(self.chat.check_cwd(str(self.home / "plain")), str(self.home / "plain"))
        self.assertEqual(self.chat.check_cwd(str(self.home / "plain") + "/"), str(self.home / "plain"))
        for value in ("plain", str(self.home / "plain/../Isolated"), str(self.home / "missing"), "/usr", "",
                      str(self.home) + "/pl\nain", None, 5):
            with self.assertRaises(acp_chat.AcpError, msg=value) as raised:
                self.chat.check_cwd(value)
            self.assertEqual(raised.exception.status, 400)
        (self.home / "link").symlink_to("/usr")
        with self.assertRaises(acp_chat.AcpError):
            self.chat.check_cwd(str(self.home / "link"))

    def test_hidden_claude_scratch_folder_is_refused(self):
        hidden = Path("/private/tmp/claude-%d" % os.getuid())
        if not hidden.is_dir():
            self.skipTest("no scratch folder on this machine")
        chat = acp_chat.AcpChat(self.board, None, self.workflow, self.root / "s", home="/private/tmp")
        with self.assertRaisesRegex(acp_chat.AcpError, "열 수 없습니다"):
            chat.check_cwd(str(hidden))

    def test_codex_accounts_follow_the_folder_boundary(self):
        isolated = self.chat.options(str(self.home / "Isolated/app"))
        self.assertEqual([a["key"] for a in isolated["agents"]["codex"]["accounts"]], [".codex-isolated"])
        plain = self.chat.options(str(self.home / "plain"))
        self.assertEqual(sorted(a["key"] for a in plain["agents"]["codex"]["accounts"]), [".codex", ".codex-isolated"])
        self.assertTrue(plain["agents"]["claude"]["available"])
        self.assertIn("claude", plain["modes"])
        with self.assertRaises(acp_chat.AcpError) as raised:
            self.chat.spawn("codex", str(self.home / "Isolated/app"), ".codex")
        self.assertEqual((raised.exception.status, raised.exception.payload["code"]), (409, "boundary"))
        spawn = self.chat.spawn("codex", str(self.home / "Isolated/app"), ".codex-isolated")
        self.assertEqual(spawn["env"]["CODEX_HOME"], str(self.home / ".codex-isolated"))
        self.assertEqual(spawn["env"]["CODEX_PATH"], "/native/codex")
        self.assertEqual(spawn["env"]["GIT_CONFIG_NOSYSTEM"], "1")
        claude = self.chat.spawn("claude", str(self.home / "plain"), None)
        self.assertEqual(claude["env"]["HOME"], str(self.home))
        self.assertNotIn("CODEX_HOME", claude["env"])
        with self.assertRaises(acp_chat.AcpError):
            self.chat.spawn("codex", str(self.home / "plain"), "../.codex")

    def test_options_report_a_bad_folder_and_missing_adapters(self):
        bad = self.chat.options("/usr")
        self.assertFalse(bad["available"])
        self.assertIn("홈 폴더", bad["reason"])
        (self.adapters / "codex-acp").unlink()
        options = self.chat.options(str(self.home / "plain"))
        self.assertEqual(options["agents"]["codex"]["reason"], "ACP 어댑터가 설치되지 않았습니다.")
        self.assertTrue(options["agents"]["claude"]["available"])

    def session(self, agent="codex", state="idle", **fields):
        return dict({"key": agent + "-" + SID, "agent": agent, "sessionId": SID, "cwd": str(self.home / "plain"),
                     "codexHome": ".codex" if agent == "codex" else None, "title": "합성 대화", "state": state,
                     "terminalId": None, "phase": "working" if state == "running" else "idle", "pending": 0,
                     "updatedAt": 1, "createdAt": 1}, **fields)

    def test_decorate_marks_a_native_row_instead_of_listing_it_twice(self):
        native = {"id": SID, "agent": "codex", "home": ".codex", "phase": "idle", "cwd": "/x", "runtimeKnown": True,
                  "runtimeObservation": {"known": True, "phase": "closed"}, "lastKnown": None, "runtimeReason": None}
        snapshot = {"hosts": [{"name": "local", "data": {"codex": [dict(native)], "claude": []}},
                              {"name": "other", "data": {"codex": [], "claude": []}}]}
        self.chat.sessions = [self.session(state="running", pending=1, phase="needs_input")]
        self.chat.decorate(snapshot)
        rows = snapshot["hosts"][0]["data"]["codex"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["acp"], {"key": "codex-" + SID, "state": "running", "terminalId": None, "pending": 1})
        self.assertEqual(rows[0]["phase"], "needs_input")
        self.assertNotIn("runtimeObservation", rows[0], "the native observer's 'closed' does not override ACP")
        self.assertEqual(rows[0]["initiator"], "human")
        self.assertEqual(snapshot["hosts"][1]["data"]["codex"], [])
        # A conversation the terminal holds keeps the native row's phase.
        self.chat.sessions = [self.session(state="terminal", terminalId="a" * 32)]
        snapshot = {"hosts": [{"name": "local", "data": {"codex": [dict(native, phase="working")], "claude": []}}]}
        self.chat.decorate(snapshot)
        self.assertEqual(snapshot["hosts"][0]["data"]["codex"][0]["phase"], "working")
        self.assertIn("runtimeObservation", snapshot["hosts"][0]["data"]["codex"][0])

    def test_decorate_adds_a_row_when_no_native_row_exists_and_skips_closed(self):
        snapshot = {"hosts": [{"name": "local", "data": None}]}
        self.chat.sessions = [self.session("claude"), dict(self.session("codex", state="closed"), sessionId="other")]
        self.chat.decorate(snapshot)
        data = snapshot["hosts"][0]["data"]
        self.assertEqual(data["codex"], [])
        row = data["claude"][0]
        self.assertEqual((row["id"], row["sessionId"], row["kind"], row["home"], row["acp"]["key"]),
                         (SID, SID, "acp", ".claude", "claude-" + SID))
        import collector
        self.assertEqual(collector.session_category(row), "general")
        claude_native = {"id": "agent-row", "sessionId": SID, "agent": "claude", "kind": "interactive",
                         "entrypoint": "sdk-cli"}
        snapshot = {"hosts": [{"name": "local", "data": {"claude": [claude_native], "codex": []}}]}
        self.chat.decorate(snapshot)
        rows = snapshot["hosts"][0]["data"]["claude"]
        self.assertEqual(len(rows), 1)
        self.assertIn("acp", rows[0])
        self.assertEqual(collector.session_category(rows[0]), "general", "listed with 일반 sessions")

    def test_recovery_rows_and_native_writes_of_an_owned_conversation(self):
        self.chat.sessions = [self.session("claude")]
        rows = [{"host": "local", "agent": "claude", "id": "x", "sessionId": SID},
                {"host": "local", "agent": "codex", "id": SID},
                {"host": "other", "agent": "claude", "id": SID}]
        self.assertEqual(self.chat.drop_owned(rows), rows[1:])
        source = {"host": "local", "agent": "claude", "id": SID}
        for path in acp_chat.NATIVE_WRITES:
            self.assertEqual(self.chat.refuse_native_write(path, {"source": source})["code"], "acp_owned")
        self.assertIsNone(self.chat.refuse_native_write("/api/chat/state", {"source": source}))
        self.assertIsNone(self.chat.refuse_native_write("/api/chat/send", {"source": dict(source, host="other")}))
        self.assertIsNone(self.chat.refuse_native_write("/api/chat/send", {"source": dict(source, id="y")}))
        by_row = {"source": {"host": "local", "agent": "claude", "id": "agent-row"}}
        self.assertEqual(self.chat.refuse_native_write("/api/chat/send", by_row)["code"], "acp_owned",
                         "a row whose id is its process's is matched by the board's own row")
        self.workflow.plans["p1"] = ({}, source, {})
        self.assertEqual(self.chat.refuse_native_write("/api/launch", {"planId": "p1"})["code"], "acp_owned")
        self.assertIsNone(self.chat.refuse_native_write("/api/launch", {"planId": "p2"}))
        self.chat.sessions = []
        self.assertIsNone(self.chat.refuse_native_write("/api/chat/send", {"source": source}))


class AcpChatWatchTest(unittest.TestCase):
    """After a crash or a reboot the socket file may be left behind with no daemon behind it."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="acpw-", dir="/tmp")).resolve()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.directory = self.root / "s/acp-host"
        self.directory.mkdir(parents=True)
        stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        stale.bind(str(self.directory / "host.sock"))
        stale.close()
        self.changed = threading.Event()
        board = SimpleNamespace(hosts=[LOCAL])
        self.chat = acp_chat.AcpChat(board, None, None, self.root / "s", adapters=self.root / "bin")
        self.addCleanup(self.chat.close)

    def test_sessions_on_record_start_the_daemon_again(self):
        (self.directory / "sessions").mkdir()
        record = {"key": "claude-" + SID, "agent": "claude", "sessionId": SID, "cwd": str(self.root), "codexHome": None,
                  "title": "합성", "state": "idle", "terminalId": None, "modes": None, "configOptions": [],
                  "chosen": {"mode": None, "config": {}}, "createdAt": 1, "updatedAt": 1, "error": None}
        (self.directory / "sessions" / ("claude-" + SID + ".json")).write_text(json.dumps(record))
        self.chat.start_watch(self.changed.set)
        self.assertTrue(self.changed.wait(15))
        self.addCleanup(self.stop_daemon)
        self.assertEqual([(s["key"], s["state"]) for s in self.chat.sessions], [("claude-" + SID, "stopped")])

    def stop_daemon(self):
        self.chat.close()
        pid = self.chat.hello()["pid"]
        self.chat.call("shutdown", 5)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.05)
        os.kill(pid, 9)

    def test_no_record_starts_no_daemon(self):
        self.chat.start_watch(self.changed.set)
        self.assertFalse(self.changed.wait(1.5))
        self.assertIsNone(self.chat.hello())


class AcpChatHTTPTest(unittest.TestCase):
    """A real daemon, started by the board as it would be (detached), with the fake agent as its adapters."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="acph-", dir="/tmp")).resolve()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.home = fixture_home(self.root)
        self.adapters = fixture_adapters(self.root)
        self.work = self.home / "plain"
        for patcher in (patch.object(launch, "_binary", side_effect=lambda agent, home: "/native/" + agent),
                        patch.dict(os.environ, {"SESSIONHOLIC_ACP_NODE": sys.executable})):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.board = server.Board([LOCAL], 60, runner=lambda *args: {"ok": False}, live=False)
        self.terminals = FakeTerminals()
        self.httpd = server.make_server("127.0.0.1", 0, self.board, "fixture-token", state_dir=self.root / "s",
                                        terminals=self.terminals, push=False)
        self.chat = self.httpd.acp_chat
        self.chat.home, self.chat.adapters = self.home, str(self.adapters)
        self.addCleanup(self.stop_daemon)
        thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        thread.start()

        def close():
            self.httpd.shutdown()
            thread.join(timeout=2)
            self.httpd.server_close()
        self.addCleanup(close)
        self.port = self.httpd.server_address[1]
        response, result = self.request("POST", "/login", {"token": "fixture-token"}, authenticated=False)
        self.cookie = response.getheader("Set-Cookie").split(";", 1)[0]
        self.csrf = result["csrfToken"]

    def stop_daemon(self):
        hello = self.chat.hello()
        if hello is None:
            return
        self.chat.call("shutdown", 5)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                os.kill(hello["pid"], 0)
            except ProcessLookupError:
                return
            time.sleep(0.05)
        os.kill(hello["pid"], 9)

    def request(self, method, path, body=None, authenticated=True, csrf=True):
        headers = {"Content-Type": "application/json"}
        if authenticated:
            headers["Cookie"] = self.cookie
            if csrf:
                headers["X-CSRF-Token"] = self.csrf
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        connection.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers)
        response = connection.getresponse()
        data = response.read()
        connection.close()
        return response, json.loads(data)

    def ok(self, method, path, body=None):
        response, result = self.request(method, path, body)
        self.assertEqual(response.status, 200, result)
        return result

    def state(self, key):
        return self.ok("GET", "/api/acp-chat/state?session=" + key)

    def wait(self, key, predicate, timeout=10):
        deadline = time.monotonic() + timeout
        while True:
            state = self.state(key)
            if predicate(state):
                return state
            self.assertLess(time.monotonic(), deadline, state["session"])
            time.sleep(0.05)

    def create(self):
        result = self.ok("POST", "/api/acp-chat/create", {"agent": "claude", "cwd": str(self.work),
                                                          "requestId": "create-h001"})
        return result["session"]

    def test_writes_need_login_and_csrf(self):
        self.assertEqual(self.request("GET", "/api/acp-chat/options", authenticated=False)[0].status, 401)
        response, result = self.request("POST", "/api/acp-chat/create", {"agent": "claude"}, csrf=False)
        self.assertEqual((response.status, result["code"]), (403, "csrf_expired"))
        self.assertIsNone(self.chat.hello(), "no refused request starts the daemon")

    def test_chat_from_create_to_terminal_and_back(self):
        options = self.ok("GET", "/api/acp-chat/options?cwd=" + str(self.work))
        self.assertTrue(options["agents"]["claude"]["available"])
        session = self.create()
        key = session["key"]
        self.assertEqual((session["state"], session["cwd"]), ("idle", str(self.work)))
        self.assertEqual(self.chat.hello()["live"], 1)
        # The daemon is no child of this process.
        self.assertNotEqual(os.getppid(), self.chat.hello()["pid"])
        with self.assertRaises(ChildProcessError):
            os.waitpid(self.chat.hello()["pid"], os.WNOHANG)

        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        connection.request("GET", "/api/acp-chat/events?session=%s&since=%d" % (key, self.state(key)["rev"]),
                           headers={"Cookie": self.cookie})
        events = connection.getresponse()
        self.assertEqual(events.status, 200)
        self.assertEqual(events.getheader("Content-Type"), "text/event-stream; charset=utf-8")
        self.ok("POST", "/api/acp-chat/prompt", {"session": key, "text": "echo hi", "requestId": "prompt-h001"})
        text = ""
        while '"state": "idle"' not in text:
            line = events.fp.readline().decode()
            self.assertTrue(line, text)
            text += line
        self.assertIn("event: patch", text)
        self.assertIn('"op": "append"', text)
        connection.close()

        snapshot = self.ok("GET", "/api/snapshot")
        rows = snapshot["hosts"][0]["data"]["claude"]
        self.assertEqual([row["acp"]["key"] for row in rows], [key])

        refused, body = self.request("POST", "/api/chat/send", {"source": {"host": "local", "agent": "claude",
                                                                           "id": session["sessionId"]}, "text": "x"})
        self.assertEqual((refused.status, body["code"]), (409, "acp_owned"))

        self.ok("POST", "/api/acp-chat/prompt", {"session": key, "text": "permit", "requestId": "prompt-h002"})
        state = self.wait(key, lambda s: s["session"]["pending"] == 1)
        request = next(i for i in state["items"] if i["type"] == "request")
        answer = self.ok("POST", "/api/acp-chat/action", {"session": key, "requestKey": request["id"][2:], "blockId": "p",
                                                          "action": "allow_once", "requestId": "permit-h001"})
        self.assertEqual(answer["block"]["status"], "approved")
        response, closed = self.request("POST", "/api/acp-chat/action", {
            "session": key, "requestKey": request["id"][2:], "blockId": "p", "action": "reject_once",
            "requestId": "permit-h002"})
        self.assertEqual((response.status, closed["code"], closed["block"]["status"]), (409, "closed", "approved"))
        self.wait(key, lambda s: s["session"]["state"] == "idle")

        self.ok("POST", "/api/acp-chat/config", {"session": key, "configId": "model", "value": "haiku"})
        handed = self.ok("POST", "/api/acp-chat/handoff", {"session": key, "requestId": "handoff-h001"})
        self.assertEqual(handed["session"]["state"], "terminal")
        terminal = self.terminals.rows[0]
        self.assertEqual(handed["terminal"]["id"], terminal["id"])
        self.assertEqual(handed["session"]["terminalId"], terminal["id"])
        self.assertEqual(terminal["argv"], ["/native/claude", "--resume", session["sessionId"]])
        self.assertEqual(terminal["metadata"]["nativeSource"]["sessionId"], session["sessionId"])
        self.assertEqual(terminal["metadata"]["acpSession"], key)
        self.assertEqual(self.chat.hello()["live"], 0)
        again = self.ok("POST", "/api/acp-chat/handoff", {"session": key, "requestId": "handoff-h002"})
        self.assertEqual((again["terminal"]["id"], len(self.terminals.rows)), (terminal["id"], 1))
        response, body = self.request("POST", "/api/acp-chat/prompt", {"session": key, "text": "echo x",
                                                                       "requestId": "prompt-h003"})
        self.assertEqual((response.status, body["code"]), (409, "terminal"))

        back = self.ok("POST", "/api/acp-chat/return", {"session": key})
        self.assertEqual((back["session"]["state"], back["session"]["terminalId"]), ("idle", None))
        self.assertTrue(terminal["closed"])
        items = self.state(key)["items"]
        self.assertEqual([i["text"] for i in items if i["type"] == "agent"][:2], ["hi", "permission:allow-once"])
        config = next(o for o in back["session"]["configOptions"] if o["id"] == "model")
        self.assertEqual(config["currentValue"], "haiku")

    def test_codex_terminal_runs_without_the_shared_server_and_a_held_thread_keeps_the_terminal(self):
        session = self.ok("POST", "/api/acp-chat/create", {"agent": "codex", "codexHome": ".codex",
                                                           "cwd": str(self.work), "requestId": "create-h005"})["session"]
        key, sid = session["key"], session["sessionId"]
        self.ok("POST", "/api/acp-chat/handoff", {"session": key, "requestId": "handoff-h004"})
        self.assertEqual(self.terminals.rows[0]["argv"],
                         ["/native/codex", "resume", sid, "--cd", str(self.work), "--no-daemon"])
        held = self.work / ".fake-acp" / (sid + ".writer")
        held.write_text("")
        response, result = self.request("POST", "/api/acp-chat/return", {"session": key})
        self.assertEqual((response.status, result["code"]), (409, "in_use"))
        self.assertEqual(self.state(key)["session"]["state"], "terminal")
        held.unlink()
        self.assertEqual(self.ok("POST", "/api/acp-chat/return", {"session": key})["session"]["state"], "idle")

    def test_a_card_only_acp_lists_takes_read_and_opened_marks(self):
        # Right after a create the card is the row ACP lists; the native list has none yet. The page marks it
        # read and opened at once: both were refused (400) since the board looked only at its own list.
        session = self.create()
        sid = session["sessionId"]
        row = self.ok("GET", "/api/snapshot")["hosts"][0]["data"]["claude"][0]
        self.assertEqual(row["kind"], "acp")
        source = {"host": "local", "agent": "claude", "id": sid, "home": ".claude", "sessionId": sid}
        self.ok("POST", "/api/session/seen", {"source": source, "updatedAt": row["updatedAt"]})
        self.ok("POST", "/api/session/opened", {"source": source})
        row = self.ok("GET", "/api/snapshot")["hosts"][0]["data"]["claude"][0]
        self.assertEqual(row["seenAt"], row["updatedAt"])
        self.assertIsInstance(row["openedAt"], int)
        for other in (dict(source, id=SID, sessionId=SID), dict(source, home=".codex"), dict(source, id=[sid])):
            response, _ = self.request("POST", "/api/session/opened", {"source": other})
            self.assertEqual(response.status, 400, other)

    def test_close_ends_the_chat_and_hands_the_conversation_back(self):
        session = self.create()
        key, sid = session["key"], session["sessionId"]
        self.ok("POST", "/api/acp-chat/prompt", {"session": key, "text": "hang", "requestId": "prompt-h101"})
        self.wait(key, lambda s: s["session"]["state"] == "running")
        closed = self.ok("POST", "/api/acp-chat/close", {"session": key})["session"]
        self.assertEqual(closed["state"], "closed")
        self.assertEqual(self.chat.hello()["live"], 0)
        self.assertEqual(self.ok("POST", "/api/acp-chat/close", {"session": key})["session"]["state"], "closed")
        for path, body in (("/api/acp-chat/prompt", {"session": key, "text": "echo x", "requestId": "prompt-h102"}),
                           ("/api/acp-chat/open", {"session": key})):
            response, result = self.request("POST", path, body)
            self.assertEqual((response.status, result["code"]), (409, "state"), path)
        self.assertEqual((self.ok("GET", "/api/snapshot")["hosts"][0]["data"] or {}).get("claude", []), [],
                         "its card leaves the list")
        response, result = self.request("POST", "/api/chat/send", {"source": {"host": "local", "agent": "claude", "id": sid},
                                                                   "text": "x"})
        self.assertNotEqual(result.get("code"), "acp_owned")
        retained = [{"host": "local", "agent": "claude", "id": sid, "sessionId": sid}]
        self.assertEqual(self.chat.drop_owned(retained), retained, "이전 목록의 행은 더 빼지 않는다")

    def test_close_after_a_handoff_leaves_the_terminal_running(self):
        key = self.create()["key"]
        self.ok("POST", "/api/acp-chat/handoff", {"session": key, "requestId": "handoff-h101"})
        self.assertEqual(self.ok("POST", "/api/acp-chat/close", {"session": key})["session"]["state"], "closed")
        self.assertFalse(self.terminals.rows[0]["closed"])

    def test_a_question_in_an_acp_chat_wakes_the_phone_once(self):
        def listed(*claude):
            self.board.runner = lambda host, command, timeout: {"codex": [], "claude": list(claude), "tmux": [], "errors": []}
            self.board.poll(LOCAL)
        listed()
        service = self.httpd.push
        sent = []
        service.enabled, service.vapid = True, SimpleNamespace(available=lambda: True, authorization=lambda endpoint: "vapid")
        service.sender = lambda endpoint, headers: (sent.append(headers["Urgency"]), (201, {}, b""))[1]
        device = service.subscribe({"subscription": {"endpoint": "https://fcm.googleapis.com/fcm/send/fixture"}})["id"]
        session = self.create()
        key, sid = session["key"], session["sessionId"]
        self.assertEqual(service.step(), [], "the first look is a baseline")
        self.ok("POST", "/api/acp-chat/prompt", {"session": key, "text": "permit", "requestId": "prompt-h103"})
        self.wait(key, lambda s: s["session"]["pending"] == 1)
        deadline = time.monotonic() + 5
        while not any(s["pending"] for s in self.chat._owned().values()) and time.monotonic() < deadline:
            time.sleep(0.05)
        events = service.step()
        self.assertEqual([(e["kind"], e["row"]["acp"]["key"]) for e in events], [("needs_input", key)])
        self.assertEqual(sent, ["high"])
        notices = service.pending_for(device, retain=True)["notifications"]
        self.assertEqual([(n["kind"], n["body"].split(" · ")[0]) for n in notices], [("needs_input", "답이 필요해요")])
        self.assertEqual(service.step(), [])
        # The native row appears under its own id (Claude's SDK process): the same question does not ask again.
        listed({"id": "worker-1", "sessionId": sid, "kind": "interactive", "entrypoint": "sdk-cli", "cwd": str(self.work),
                "phase": "idle", "updatedAt": int(time.time()), "startedAt": int(time.time())})
        rows = self.ok("GET", "/api/snapshot")["hosts"][0]["data"]["claude"]
        self.assertEqual([(r["id"], r["phase"]) for r in rows], [("worker-1", "needs_input")])
        self.assertEqual(service.step(), [])
        self.assertEqual(sent, ["high"])

    def test_a_codex_question_notifies_although_the_native_observer_reads_the_thread_closed(self):
        session = self.ok("POST", "/api/acp-chat/create", {"agent": "codex", "codexHome": ".codex", "cwd": str(self.work),
                                                           "requestId": "create-h101"})["session"]
        key, sid = session["key"], session["sessionId"]
        native = {"id": sid, "home": ".codex", "source": "cli", "cwd": str(self.work), "title": "t", "phase": "closed",
                  "updatedAt": int(time.time())}
        self.board.runner = lambda host, command, timeout: {"codex": [native], "claude": [], "tmux": [], "errors": []}
        self.board.poll(LOCAL)
        service = self.httpd.push
        sent = []
        service.enabled, service.vapid = True, SimpleNamespace(available=lambda: True, authorization=lambda endpoint: "vapid")
        service.sender = lambda endpoint, headers: (sent.append(headers["Urgency"]), (201, {}, b""))[1]
        service.subscribe({"subscription": {"endpoint": "https://fcm.googleapis.com/fcm/send/fixture"}})
        service.step()
        self.ok("POST", "/api/acp-chat/prompt", {"session": key, "text": "permit", "requestId": "prompt-h104"})
        self.wait(key, lambda s: s["session"]["pending"] == 1)
        deadline = time.monotonic() + 5
        while not any(s["pending"] for s in self.chat._owned().values()) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual([e["kind"] for e in service.step()], ["needs_input"])
        self.assertEqual(sent, ["high"])

    def test_input_validation_at_the_http_boundary(self):
        session = self.create()
        key = session["key"]
        cases = [
            ("/api/acp-chat/create", {"agent": "claude", "cwd": "/usr", "requestId": "create-h002"}),
            ("/api/acp-chat/create", {"agent": "claude", "cwd": str(self.work), "requestId": "short"}),
            ("/api/acp-chat/create", {"agent": "gemini", "cwd": str(self.work), "requestId": "create-h003"}),
            ("/api/acp-chat/prompt", {"session": "../x", "text": "a", "requestId": "prompt-h004"}),
            ("/api/acp-chat/prompt", {"session": key, "text": "x" * 33000, "requestId": "prompt-h005"}),
            ("/api/acp-chat/prompt", {"session": key, "text": "   ", "requestId": "prompt-h006"}),
            ("/api/acp-chat/action", {"session": key, "requestKey": "k1", "blockId": "p", "action": "a",
                                      "values": [], "requestId": "answer-h001"}),
        ]
        for path, body in cases:
            response, result = self.request("POST", path, body)
            self.assertEqual(response.status, 400, (path, body, result))
        response, result = self.request("GET", "/api/acp-chat/state?session=claude-nothing")
        self.assertEqual((response.status, result["code"]), (404, "not_found"))
        self.assertEqual(self.request("POST", "/api/acp-chat/other", {})[0].status, 404)
        boundary = self.request("POST", "/api/acp-chat/create", {"agent": "codex", "codexHome": ".codex",
                                                                 "cwd": str(self.home / "Isolated/app"),
                                                                 "requestId": "create-h004"})
        self.assertEqual((boundary[0].status, boundary[1]["code"]), (409, "boundary"))
        self.chat.streams = threading.BoundedSemaphore(1)
        self.chat.streams.acquire()
        response, result = self.request("GET", "/api/acp-chat/events?session=" + key)
        self.assertEqual((response.status, result["code"]), (503, "events_busy"))

    def test_a_daemon_of_other_code_is_replaced_only_while_idle(self):
        key = self.create()["key"]
        first = self.chat.hello()
        self.chat.code, self.chat.checked = "0" * 16, False
        self.state(key)
        self.assertEqual(self.chat.hello()["pid"], first["pid"], "an open chat keeps its daemon")
        self.ok("POST", "/api/acp-chat/handoff", {"session": key, "requestId": "handoff-h003"})
        self.chat.checked = False
        state = self.state(key)
        self.assertNotEqual(self.chat.hello()["pid"], first["pid"])
        self.assertEqual(state["session"]["state"], "terminal", "the record outlives its daemon")


if __name__ == "__main__":
    unittest.main()
