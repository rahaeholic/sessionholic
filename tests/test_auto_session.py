import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import auto_session


class Opener:
    def __init__(self, reply):
        self.reply, self.requests = reply, []

    def open(self, request, timeout):
        self.requests.append(request)
        if isinstance(self.reply, Exception):
            raise self.reply
        return io.BytesIO(self.reply if isinstance(self.reply, bytes) else json.dumps(self.reply).encode())


class AutoSessionTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.folder = self.home / ".config/session-board"
        self.folder.mkdir(parents=True)
        self.key = self.home / "key"
        self.key.write_text("k" * 40)
        self.key.chmod(0o600)
        self.write()

    def write(self, **changes):
        (self.folder / "auto-session.json").write_text(json.dumps({"url": "http://127.0.0.1:9/mcp", "keyFile": str(self.key), **changes}))

    def run_with(self, reply, **data):
        opener = Opener(reply)
        return auto_session.start({"task": "할 일", "requestId": "request-1", **data}, self.home, opener), opener

    def test_off_without_a_safe_local_connection(self):
        self.assertTrue(auto_session.available(self.home))
        for url in ("https://127.0.0.1/mcp", "http://example.com/mcp", "http://a@127.0.0.1/mcp", "http://127.0.0.1/mcp?x=1", 3):
            self.write(url=url)
            self.assertFalse(auto_session.available(self.home))
        self.write()
        self.key.chmod(0o644)
        self.assertFalse(auto_session.available(self.home))
        self.key.chmod(0o600)
        link = self.home / "link"
        os.symlink(self.key, link)
        self.write(keyFile=str(link))
        self.assertFalse(auto_session.available(self.home))
        (self.folder / "auto-session.json").unlink()
        with self.assertRaisesRegex(ValueError, "연결되지"):
            self.run_with({})

    def test_one_call_with_only_the_task(self):
        inner = {"state": "started", "key": "h|codex|.codex|abc", "difficulty": "보통", "agent": "codex", "account": "a", "usage": {"x": 1}}
        for result in ({"structuredContent": inner}, {"structuredContent": {"result": inner}}, {"content": [{"type": "text", "text": json.dumps(inner)}]}):
            out, opener = self.run_with({"result": result})
            self.assertEqual(out["source"], {"host": "h", "agent": "codex", "home": ".codex", "id": "abc"})
            self.assertEqual((out["state"], out["difficulty"]), ("started", "보통"))
            self.assertNotIn("usage", out)
            sent = json.loads(opener.requests[0].data)["params"]
            self.assertEqual(sent, {"name": "work_new", "arguments": {"request_id": "web-request-1", "task": "할 일"}})

    def test_an_unknown_result_is_never_called_a_failure(self):
        for reply in (urllib.error.URLError("x"), TimeoutError(), b"<html>", {}, {"result": {"isError": True, "content": []}}, {"result": {"structuredContent": {"state": 3}}}):
            out, _ = self.run_with(reply)
            self.assertEqual(out["state"], "unconfirmed")
            self.assertNotIn("k" * 40, json.dumps(out))

    def test_refuses_a_bad_request(self):
        for data in ({"task": " "}, {"task": "가" * 9000}, {"task": 1}, {"requestId": "x"}, {"requestId": "a/../../b1"}, {"preset": "max"}):
            with self.assertRaises(ValueError):
                self.run_with({}, **data)


if __name__ == "__main__":
    unittest.main()
