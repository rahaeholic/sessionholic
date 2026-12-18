"""acp_host 데몬을 실제 유닉스 소켓으로 띄우고 가짜 stdio 에이전트(fake_acp_agent.py)로 프로토콜 경계를 시험한다."""
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
FAKE = Path(__file__).resolve().parent / "fake_acp_agent.py"


class HostHarness:
    """A daemon in the foreground on a short /tmp path (AF_UNIX paths are limited to 104 bytes)."""

    def __init__(self):
        self.root = Path(tempfile.mkdtemp(prefix="acp-", dir="/tmp"))
        self.directory = self.root / "acp-host"
        self.adapters = self.root / "bin"
        self.store, self.work = self.root / "store", self.root / "work"
        for path in (self.adapters, self.store, self.work):
            path.mkdir()
        for name in ("claude-agent-acp", "codex-acp"):
            (self.adapters / name).symlink_to(FAKE)
        self.log = self.root / "fake.log"
        self.process = None

    def env(self):
        return {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.root),
                "FAKE_ACP_STORE": str(self.store), "FAKE_ACP_LOG": str(self.log)}

    def spawn(self):
        return {"cwd": str(self.work), "env": self.env()}

    def start(self, extra_env=None):
        env = dict(os.environ, SESSIONHOLIC_ACP_NODE=sys.executable, **(extra_env or {}))
        self.process = subprocess.Popen([sys.executable, str(ROOT / "acp_host.py"), "serve", "--dir", str(self.directory),
                                         "--adapters", str(self.adapters)], env=env,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                return self.call("hello")
            except OSError:
                time.sleep(0.05)
        raise AssertionError("daemon did not start")

    def stop(self):
        if self.process is not None and self.process.poll() is None:
            try:
                self.call("shutdown")
                self.process.wait(10)
            except (OSError, subprocess.TimeoutExpired):
                self.process.kill()
                self.process.wait()
        self.process = None

    def cleanup(self):
        self.stop()
        shutil.rmtree(self.root, ignore_errors=True)

    def connect(self, request, timeout=30):
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        connection.settimeout(timeout)
        try:
            connection.connect(str(self.directory / "host.sock"))
        except OSError:
            connection.close()
            raise
        connection.sendall((json.dumps(request) + "\n").encode())
        return connection

    def call(self, op, timeout=30, **fields):
        connection = self.connect(dict(fields, op=op), timeout)
        try:
            return json.loads(connection.makefile("rb").readline())
        finally:
            connection.close()

    def fake_log(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]


class Stream:
    def __init__(self, harness, **request):
        self.connection = harness.connect(request, timeout=20)
        self.reader = self.connection.makefile("rb")
        self.first = json.loads(self.reader.readline())

    def next(self):
        return json.loads(self.reader.readline())

    def until(self, predicate, limit=500):
        seen = []
        for _ in range(limit):
            line = self.next()
            seen.append(line)
            if predicate(line):
                return seen
        raise AssertionError("not seen: %r" % seen[-5:])

    def close(self):
        self.connection.close()


class AcpHostTest(unittest.TestCase):
    def setUp(self):
        self.h = HostHarness()
        self.addCleanup(self.h.cleanup)
        hello = self.h.start()
        self.assertEqual((hello["ok"], hello["protocol"], hello["live"]), (True, 1, 0))

    def create(self, agent="claude", request_id="create-0001", **fields):
        fields.setdefault("codexHome", ".codex-work" if agent == "codex" else None)
        result = self.h.call("create", 60, agent=agent, cwd=str(self.h.work), requestId=request_id,
                             spawn=self.h.spawn(), **fields)
        self.assertTrue(result["ok"], result)
        return result["session"]

    def get(self, key):
        result = self.h.call("get", key=key)
        self.assertTrue(result["ok"], result)
        return result

    def wait(self, key, predicate, timeout=10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            state = self.get(key)
            if predicate(state):
                return state
            time.sleep(0.05)
        raise AssertionError("timed out: %r" % state["session"])

    def prompt(self, key, text, request_id):
        result = self.h.call("prompt", key=key, text=text, requestId=request_id, spawn=self.h.spawn())
        self.assertTrue(result["ok"], result)
        return result

    def idle(self, key):
        return self.wait(key, lambda s: s["session"]["state"] == "idle" and not s["session"]["pending"])

    def agent_texts(self, state):
        return [item["text"] for item in state["items"] if item["type"] == "agent"]

    def open_request(self, key):
        state = self.wait(key, lambda s: s["session"]["pending"] > 0)
        return next(item for item in state["items"] if item["type"] == "request" and item["status"] == "open")

    def responses(self):
        """The fake's received JSON-RPC answers to its own requests (they carry no method)."""
        return [entry["in"] for entry in self.h.fake_log() if "method" not in entry["in"]]

    def test_create_is_idempotent_and_lists_the_session(self):
        session = self.create()
        self.assertEqual((session["state"], session["phase"], session["agent"]), ("idle", "idle", "claude"))
        self.assertTrue(session["key"].startswith("claude-"))
        self.assertEqual(session["modes"]["currentModeId"], "bypassPermissions")
        again = self.create()
        self.assertEqual(again["key"], session["key"])
        starts = [e for e in self.h.fake_log() if e["in"].get("method") == "initialize"]
        self.assertEqual(len(starts), 1)
        listed = self.h.call("list")
        self.assertEqual([s["key"] for s in listed["sessions"]], [session["key"]])
        self.assertEqual(self.h.call("hello")["live"], 1)
        record = json.loads((self.h.directory / "sessions" / (session["key"] + ".json")).read_text())
        self.assertNotIn("env", json.dumps(record))
        self.assertEqual(oct((self.h.directory / "host.sock").stat().st_mode & 0o777), "0o600")

    def test_create_with_mode_sets_it(self):
        session = self.create(mode="default")
        state = self.wait(session["key"], lambda s: s["session"]["modes"]["currentModeId"] == "default")
        self.assertEqual(state["session"]["state"], "idle")

    def test_a_mode_that_cannot_be_set_fails_the_create(self):
        result = self.h.call("create", 60, agent="claude", cwd=str(self.h.work), requestId="create-mode1",
                             spawn=self.h.spawn(), mode="nope")
        self.assertEqual(result["code"], "mode_failed")
        self.assertEqual(self.h.call("list")["sessions"], [])
        self.assertEqual(self.h.call("hello")["live"], 0)
        self.assertEqual(list((self.h.directory / "sessions").iterdir()), [])

    def test_prompt_streams_character_patches(self):
        key = self.create()["key"]
        stream = Stream(self.h, op="subscribe", key=key, since=self.get(key)["rev"])
        self.addCleanup(stream.close)
        self.prompt(key, "echo hello", "prompt-0001")
        seen = stream.until(lambda p: p.get("op") == "meta" and p["session"]["state"] == "idle")
        appended = "".join(p["text"] for p in seen if p.get("op") == "append")
        first = next(p for p in seen if p.get("op") == "upsert" and p["item"]["type"] == "agent")
        self.assertEqual(first["item"]["text"] + appended, "hello")
        self.assertEqual(appended, "ello")
        states = [p["session"]["state"] for p in seen if p.get("op") == "meta"]
        self.assertEqual((states[0], states[-1]), ("running", "idle"))
        revs = [p["rev"] for p in seen if "rev" in p]
        self.assertEqual(revs, sorted(revs))
        state = self.get(key)
        self.assertEqual([i["type"] for i in state["items"]], ["user", "agent"])
        self.assertEqual(self.agent_texts(state), ["hello"])
        self.assertEqual(state["session"]["title"], "echo hello")
        # The same requestId is the same prompt, never a second turn.
        again = self.prompt(key, "echo hello", "prompt-0001")
        self.assertTrue(again["accepted"])
        self.assertEqual(len([i for i in self.get(key)["items"] if i["type"] == "user"]), 1)

    def test_claude_questions_single_multiple_and_custom(self):
        key = self.create()["key"]
        self.prompt(key, "ask-claude", "prompt-0002")
        request = self.open_request(key)
        self.assertEqual(request["kind"], "question")
        self.assertEqual([b["id"] for b in request["blocks"]], ["q0", "q1"])
        self.assertEqual(self.get(key)["session"]["phase"], "needs_input")
        request_key = request["id"][2:]
        first = self.h.call("respond", key=key, requestKey=request_key, blockId="q0", action="submit",
                            values={"selected": [], "text": "초록"}, requestId="answer-0001")
        self.assertTrue(first["ok"], first)
        self.assertEqual((first["block"]["status"], first["item"]["status"]), ("answered", "open"))
        self.assertEqual(self.responses(), [])
        retry = self.h.call("respond", key=key, requestKey=request_key, blockId="q0", action="submit",
                            values={"selected": ["Red"]}, requestId="answer-0001")
        self.assertEqual(retry, first)
        other = self.h.call("respond", key=key, requestKey=request_key, blockId="q0", action="submit",
                            values={"selected": ["Red"]}, requestId="answer-0002")
        self.assertEqual((other["ok"], other["code"], other["block"]["text"]), (False, "closed", "초록"))
        second = self.h.call("respond", key=key, requestKey=request_key, blockId="q1", action="submit",
                             values={"selected": ["Apple", "Pear"]}, requestId="answer-0003")
        self.assertEqual(second["item"]["status"], "answered")
        state = self.idle(key)
        reply = json.loads(self.agent_texts(state)[-1][len("answer:"):])
        self.assertEqual(reply, {"action": "accept", "content": {"question_0_custom": "초록",
                                                                 "question_1": ["Apple", "Pear"]}})
        self.assertEqual(len(self.responses()), 1)

    def test_codex_async_question_is_answered_after_the_turn(self):
        key = self.create("codex")["key"]
        self.prompt(key, "ask-codex", "prompt-0003")
        request = self.open_request(key)
        state = self.wait(key, lambda s: s["session"]["state"] == "idle")
        self.assertEqual(state["session"]["phase"], "needs_input")
        answer = self.h.call("respond", key=key, requestKey=request["id"][2:], blockId="q0", action="submit",
                             values={"selected": [], "text": "보라"}, requestId="answer-0004")
        self.assertTrue(answer["ok"], answer)
        state = self.wait(key, lambda s: any(t.startswith("late:") for t in self.agent_texts(s)))
        late = json.loads(next(t for t in self.agent_texts(state) if t.startswith("late:"))[5:])
        self.assertEqual(late["content"], {"question_0": "None of the above", "question_0_note": "보라"})
        self.wait(key, lambda s: s["session"]["phase"] == "idle")

    def test_permission_allow_and_reject(self):
        key = self.create()["key"]
        for number, (action, option) in enumerate((("allow_once", "allow-once"), ("reject_once", "reject"))):
            self.prompt(key, "permit", "prompt-p%04d" % number)
            request = self.open_request(key)
            self.assertEqual(request["kind"], "permission")
            result = self.h.call("respond", key=key, requestKey=request["id"][2:], blockId="p", action=action,
                                 values={}, requestId="permit-%04d" % number)
            self.assertEqual(result["block"]["status"], "approved" if action.startswith("allow") else "rejected")
            state = self.idle(key)
            self.assertEqual(self.agent_texts(state)[-1], "permission:" + option)
        bad = self.h.call("respond", key=key, requestKey=request["id"][2:], blockId="p", action="allow_once",
                          values={}, requestId="permit-9999")
        self.assertEqual(bad["code"], "closed")

    def test_cancel_answers_open_requests_as_cancelled(self):
        key = self.create()["key"]
        self.prompt(key, "hang-permit", "prompt-0004")
        request = self.open_request(key)
        result = self.h.call("cancel", key=key)
        self.assertTrue(result["ok"], result)
        state = self.idle(key)
        item = next(i for i in state["items"] if i["id"] == request["id"])
        self.assertEqual((item["status"], item["blocks"][0]["status"]), ("cancelled", "expired"))
        self.assertEqual([r["result"] for r in self.responses()], [{"outcome": {"outcome": "cancelled"}}])
        self.assertTrue(any(e["in"].get("method") == "session/cancel" for e in self.h.fake_log()))
        self.assertEqual(state["items"][-1]["text"], "중지했습니다.")
        late = self.h.call("respond", key=key, requestKey=request["id"][2:], blockId="p", action="allow_once",
                           values={}, requestId="permit-late1")
        self.assertEqual(late["code"], "closed")

    def test_release_bind_reclaim_and_forbidden_transitions(self):
        key = self.create()["key"]
        self.prompt(key, "echo hi", "prompt-0005")
        self.idle(key)
        self.h.call("config", key=key, configId="model", value="haiku")
        self.h.call("config", key=key, modeId="default")
        self.assertEqual(self.h.call("bind", key=key, terminalId="a" * 32)["code"], "state")
        released = self.h.call("release", key=key)
        self.assertEqual(released["session"]["state"], "terminal")
        self.assertEqual(self.h.call("hello")["live"], 0)
        self.assertEqual(self.h.call("release", key=key)["session"]["state"], "terminal")
        refused = self.h.call("prompt", key=key, text="echo x", requestId="prompt-0006", spawn=self.h.spawn())
        self.assertEqual((refused["code"], refused["state"]), ("terminal", "terminal"))
        self.assertEqual(self.h.call("open", key=key, spawn=self.h.spawn())["code"], "state")
        self.assertEqual(self.h.call("cancel", key=key)["code"], "state")
        bound = self.h.call("bind", key=key, terminalId="b" * 32)
        self.assertEqual(bound["session"]["terminalId"], "b" * 32)
        log_before = len(self.h.fake_log())
        back = self.h.call("reclaim", 60, key=key, spawn=self.h.spawn())
        self.assertEqual((back["session"]["state"], back["session"]["terminalId"]), ("idle", None))
        state = self.get(key)
        self.assertEqual([(i["type"], i["text"]) for i in state["items"]], [("user", "echo hi"), ("agent", "hi")])
        later = [e["in"] for e in self.h.fake_log()[log_before:] if "method" in e["in"]]
        methods = [m["method"] for m in later]
        self.assertLess(methods.index("session/load"), methods.index("session/set_config_option"))
        self.assertLess(methods.index("session/load"), methods.index("session/set_mode"))
        self.assertEqual(state["session"]["modes"]["currentModeId"], "default")
        self.assertEqual(self.h.call("reclaim", key=key, spawn=self.h.spawn())["session"]["state"], "idle")

    def test_release_while_running_cancels_the_turn(self):
        key = self.create()["key"]
        self.prompt(key, "hang", "prompt-0007")
        self.wait(key, lambda s: s["session"]["state"] == "running")
        started = time.monotonic()
        released = self.h.call("release", key=key)
        self.assertEqual(released["session"]["state"], "terminal")
        self.assertLess(time.monotonic() - started, 9)

    def test_close_cancels_the_turn_ends_the_adapter_and_takes_nothing_after(self):
        key = self.create()["key"]
        self.prompt(key, "hang-permit", "prompt-0101")
        request = self.open_request(key)
        started = time.monotonic()
        closed = self.h.call("close", key=key)
        self.assertEqual((closed["session"]["state"], closed["session"]["pending"]), ("closed", 0))
        self.assertLess(time.monotonic() - started, 9)
        self.assertEqual(self.h.call("hello")["live"], 0)
        state = self.get(key)
        self.assertEqual(next(i for i in state["items"] if i["id"] == request["id"])["status"], "cancelled")
        self.assertEqual(self.h.call("close", key=key)["session"]["state"], "closed", "closing again answers closed")
        self.assertEqual(self.h.call("list")["sessions"], [])
        refused = self.h.call("prompt", key=key, text="echo x", requestId="prompt-0102", spawn=self.h.spawn())
        self.assertEqual((refused["code"], refused["state"]), ("state", "closed"))
        for op in ("open", "reclaim"):
            self.assertEqual(self.h.call(op, key=key, spawn=self.h.spawn())["code"], "state", op)
        self.assertEqual(self.h.call("release", key=key)["code"], "state")
        self.h.stop()
        self.h.start()
        self.assertEqual(self.get(key)["session"]["state"], "closed", "a closed chat stays closed")

    def test_a_chat_handed_to_the_terminal_can_be_closed(self):
        key = self.create()["key"]
        self.h.call("release", key=key)
        self.h.call("bind", key=key, terminalId="c" * 32)
        closed = self.h.call("close", key=key)
        self.assertEqual((closed["session"]["state"], closed["session"]["terminalId"]), ("closed", None))

    def test_a_close_cut_short_by_a_daemon_exit_comes_back_closed(self):
        key = self.create()["key"]
        self.h.stop()
        record = self.h.directory / "sessions" / (key + ".json")
        meta = json.loads(record.read_text())
        record.write_text(json.dumps(dict(meta, state="closing")))
        self.h.start()
        self.assertEqual(self.get(key)["session"]["state"], "closed")

    def test_codex_model_warning_on_reopen_is_a_korean_notice(self):
        # The new adapter resumes the thread with its default model before the chosen one is set again: Codex
        # warns once. Told as an agent reply it was an English line in the chat.
        key = self.create("codex")["key"]
        self.h.call("config", key=key, configId="model", value="haiku")
        self.prompt(key, "echo hi", "prompt-0103")
        self.idle(key)
        self.h.call("release", key=key)
        self.assertEqual(self.h.call("reclaim", 60, key=key, spawn=self.h.spawn())["session"]["state"], "idle")
        state = self.get(key)
        self.assertEqual(self.agent_texts(state), ["hi"])
        notices = [item for item in state["items"] if item["type"] == "notice"]
        self.assertEqual([(n["text"], n["tone"]) for n in notices],
                         [("이 대화는 haiku 모델로 기록됐는데 default 모델로 다시 열었어요.", "info")])
        model = next(o for o in state["session"]["configOptions"] if o["id"] == "model")
        self.assertEqual(model["currentValue"], "haiku", "the chosen model is set again after the load")

    def test_reconnected_board_sees_the_open_request(self):
        key = self.create()["key"]
        stream = Stream(self.h, op="subscribe", key=key, since=0)
        self.prompt(key, "permit", "prompt-0008")
        stream.until(lambda p: p.get("op") == "upsert" and p["item"]["type"] == "request")
        stream.close()
        request = self.open_request(key)
        again = Stream(self.h, op="subscribe", key=key, since=0)
        self.addCleanup(again.close)
        seen = again.until(lambda p: p.get("op") == "upsert" and p["item"]["id"] == request["id"])
        self.assertEqual(seen[-1]["item"]["status"], "open")
        answer = self.h.call("respond", key=key, requestKey=request["id"][2:], blockId="p", action="allow_once",
                             values={}, requestId="permit-0010")
        self.assertTrue(answer["ok"])
        self.idle(key)

    def test_subscribe_since_out_of_range_resets(self):
        key = self.create()["key"]
        stream = Stream(self.h, op="subscribe", key=key, since=10 ** 6)
        self.addCleanup(stream.close)
        self.assertEqual(stream.next(), {"op": "reset"})
        self.prompt(key, "echo z", "prompt-0009")
        stream.until(lambda p: p.get("op") == "append" or (p.get("op") == "upsert" and p["item"]["type"] == "agent"))

    def test_adapter_crash_stops_the_session_and_open_loads_it_again(self):
        key = self.create()["key"]
        self.prompt(key, "echo a", "prompt-0010")
        self.idle(key)
        self.prompt(key, "crash", "prompt-0011")
        state = self.wait(key, lambda s: s["session"]["state"] == "stopped")
        self.assertIn("종료", state["session"]["error"])
        self.assertEqual(state["items"][-1]["tone"], "error")
        self.assertEqual(self.h.call("hello")["live"], 0)
        opened = self.h.call("open", 60, key=key, spawn=self.h.spawn())
        self.assertEqual(opened["session"]["state"], "idle")
        self.assertEqual(self.agent_texts(self.get(key))[0], "a")
        # A prompt on a stopped session opens it first.
        self.prompt(key, "crash", "prompt-0012")
        self.wait(key, lambda s: s["session"]["state"] == "stopped")
        self.prompt(key, "echo b", "prompt-0013")
        self.assertEqual(self.agent_texts(self.idle(key))[-1], "b")

    def test_adapter_crash_expires_open_requests(self):
        key = self.create()["key"]
        self.prompt(key, "permit", "prompt-0014")
        request = self.open_request(key)
        pid = next(e["pid"] for e in self.h.fake_log())
        os.kill(pid, 9)
        state = self.wait(key, lambda s: s["session"]["state"] == "stopped")
        item = next(i for i in state["items"] if i["id"] == request["id"])
        self.assertEqual((item["status"], item["blocks"][0]["status"]), ("expired", "expired"))
        self.assertEqual(state["session"]["phase"], "idle")

    def test_tool_and_plan_items(self):
        key = self.create()["key"]
        self.prompt(key, "tool", "prompt-0015")
        state = self.idle(key)
        tool = next(i for i in state["items"] if i["type"] == "tool")
        self.assertEqual((tool["id"], tool["status"], tool["detail"]), ("t:x1", "completed", "/work/a.txt"))
        plan = next(i for i in state["items"] if i["type"] == "plan")
        self.assertEqual(plan["entries"], [{"content": "읽기", "status": "completed"}])

    def test_daemon_restart_keeps_sessions_as_stopped(self):
        key = self.create()["key"]
        self.prompt(key, "echo r", "prompt-0016")
        self.idle(key)
        self.h.stop()
        self.h.start()
        state = self.get(key)
        self.assertEqual((state["session"]["state"], state["items"]), ("stopped", []))
        self.h.call("open", 60, key=key, spawn=self.h.spawn())
        self.assertEqual(self.agent_texts(self.get(key)), ["r"])

    def test_input_validation(self):
        spawn = self.h.spawn()
        cases = [
            dict(op="create", agent="gpt", cwd=str(self.h.work), requestId="create-x001", spawn=spawn),
            dict(op="create", agent="claude", cwd="/elsewhere", requestId="create-x002", spawn=spawn),
            dict(op="create", agent="claude", cwd="/no/such/dir", requestId="create-x003",
                 spawn={"cwd": "/no/such/dir", "env": {}}),
            dict(op="create", agent="claude", cwd=str(self.h.work), requestId="create-x004",
                 spawn={"cwd": str(self.h.work), "env": {"A": 1}}),
            dict(op="create", agent="claude", cwd=str(self.h.work), requestId="bad", spawn=spawn),
            dict(op="create", agent="codex", cwd=str(self.h.work), requestId="create-x005", spawn=spawn, codexHome="../x"),
            dict(op="argv", argv=["/bin/sh"]),
        ]
        for case in cases:
            op = case.pop("op")
            self.assertEqual(self.h.call(op, **case)["code"], "invalid", case)
        self.assertEqual(self.h.call("get", key="claude-missing")["code"], "not_found")
        key = self.create()["key"]
        long = self.h.call("prompt", key=key, text="x" * 40000, requestId="prompt-long", spawn=spawn)
        self.assertEqual(long["code"], "invalid")
        self.assertEqual(self.h.call("respond", key=key, requestKey="k1", blockId="p", action="x", values=[],
                                     requestId="answer-x001")["code"], "invalid")
        connection = self.h.connect({"op": "hello"})
        connection.close()
        raw = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        raw.connect(str(self.h.directory / "host.sock"))
        raw.sendall(b"not json\n")
        self.assertEqual(json.loads(raw.makefile("rb").readline())["code"], "invalid")
        raw.close()
        self.assertEqual(self.h.call("hello")["ok"], True)

    def test_missing_adapter_is_reported(self):
        (self.h.adapters / "codex-acp").unlink()
        result = self.h.call("create", agent="codex", codexHome=".codex", cwd=str(self.h.work), requestId="create-m001",
                             spawn=self.h.spawn())
        self.assertEqual(result["code"], "adapter_missing")


class IdleReapTest(unittest.TestCase):
    def test_idle_adapter_is_stopped_and_reopened(self):
        h = HostHarness()
        self.addCleanup(h.cleanup)
        h.start({"SESSIONHOLIC_ACP_IDLE": "1"})
        created = h.call("create", 60, agent="claude", cwd=str(h.work), requestId="create-i001", spawn=h.spawn())
        key = created["session"]["key"]
        deadline = time.monotonic() + 10
        while h.call("get", key=key)["session"]["state"] != "stopped":
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.1)
        self.assertIsNone(h.call("get", key=key)["session"]["error"])
        self.assertEqual(h.call("hello")["live"], 0)



class NoticeTest(unittest.TestCase):
    def test_other_notices_are_shown_as_they_came(self):
        sys.path.insert(0, str(ROOT))
        import acp_host
        directory = Path(tempfile.mkdtemp(prefix="acpn-", dir="/tmp"))
        self.addCleanup(shutil.rmtree, directory, True)
        host = acp_host.Host(directory, directory)
        session = acp_host.Session({"key": "codex-x1", "state": "idle"})
        for update in ({"severity": "warning", "title": "Config warning", "description": "unknown key `foo`"},
                       {"severity": "error", "title": "Hook blocked the turn"}, {"severity": "info", "title": " "}):
            with host.lock:  # as on_message holds it
                host._update(session, {"update": dict(update, sessionUpdate="notice")})
        self.assertEqual([(i["type"], i["text"], i["tone"]) for i in session.items.values()],
                         [("notice", "Config warning: unknown key `foo`", "info"),
                          ("notice", "Hook blocked the turn", "error")])


if __name__ == "__main__":
    unittest.main()
