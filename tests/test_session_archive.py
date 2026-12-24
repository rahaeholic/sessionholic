"""The old work-screen, batch and profile APIs are gone; the archive button the app still has keeps working."""
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import http.client
from types import SimpleNamespace
import server

SOURCE = {"host": "fixture", "agent": "codex", "home": ".codex", "id": "fixture-source"}
ROW = {"id": "fixture-source", "home": ".codex", "title": "예제 작업", "phase": "working", "updatedAt": 100}
GONE = [("GET", "/api/goals"), ("GET", "/api/goals/" + "0" * 32), ("POST", "/api/goals"), ("POST", "/api/goals/" + "0" * 32),
        ("GET", "/api/work"), ("POST", "/api/work/" + "0" * 32), ("POST", "/api/batch/get"), ("POST", "/api/batch/start"),
        ("POST", "/api/batch/control"), ("POST", "/api/batch/check"), ("POST", "/api/chat/profile-session"),
        ("POST", "/api/chat/profile-clear")]


def setUpModule():
    # A board under test never reads this user's bot sources (nor, through them, a bot ledger).
    folder = tempfile.TemporaryDirectory()
    patcher = patch.object(server, "CONFIG_DIR", Path(folder.name))
    patcher.start()
    unittest.addModuleCleanup(folder.cleanup)
    unittest.addModuleCleanup(patcher.stop)


class SessionArchiveTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        # Files the removed features left behind: kept byte for byte.
        self.kept = {name: ("보관 " + name).encode() for name in ("goals.json", "batch-jobs.sqlite")}
        for name, raw in self.kept.items():
            (self.root / name).write_bytes(raw)
            os.chmod(self.root / name, 0o600)
        self.board = server.Board([], 60, runner=lambda *args: self.fail("native collector called"), live=False)
        snapshot = {"version": 1, "hosts": [{"name": "fixture", "ok": True, "data": {"codex": [ROW], "claude": []}}]}
        for name, value in (("snapshot", snapshot), ("source", dict(SOURCE))):
            patcher = patch.object(self.board, name, side_effect=lambda *a, value=value, **k: json.loads(json.dumps(value)))
            patcher.start(); self.addCleanup(patcher.stop)
        self.httpd = server.make_server("127.0.0.1", 0, self.board, "fixture-token", state_dir=self.temp.name, push=False,
                                        terminals=SimpleNamespace(list=lambda: [], close=lambda: None))
        thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": .01}, daemon=True)
        thread.start()
        self.addCleanup(lambda: (self.httpd.shutdown(), thread.join(2), self.httpd.server_close()))

    def request(self, method, path, body=None, headers=None):
        client = http.client.HTTPConnection("127.0.0.1", self.httpd.server_address[1], timeout=5)
        client.request(method, path, json.dumps(body or {}) if method == "POST" else None, headers if headers is not None else
                       {"Content-Type": "application/json", "Authorization": "Bearer fixture-token", "X-CSRF-Token": self.httpd.csrf})
        response = client.getresponse(); raw = response.read(); client.close()
        return response.status, json.loads(raw)

    def cards(self):
        return self.httpd.work.store.snapshot()["goals"]

    def test_removed_routes_answer_404_and_leave_their_files_alone(self):
        for method, path in GONE:
            with self.subTest(method=method, path=path):
                self.assertEqual(self.request(method, path, {"source": SOURCE, "title": "x"})[0], 404)
        self.assertEqual({name: (self.root / name).read_bytes() for name in self.kept}, self.kept)
        self.assertFalse((self.root / "automatic-work.json").exists())

    def test_no_background_worker_of_the_removed_features_runs(self):
        names = " ".join(thread.name for thread in threading.enumerate())
        self.assertNotIn("work-observer", names)
        self.assertNotIn("batch", names)

    def test_archive_and_restore_from_the_app_button(self):
        self.assertEqual(self.request("POST", "/api/session/archive", {"source": SOURCE, "archived": True}),
                         (200, {"archived": True, "changed": 1, "executionChanged": False}))
        self.assertEqual([card["archived"] for card in self.cards()], [True])
        self.httpd.work.store.sync(self.board.snapshot())
        self.assertEqual([card["archived"] for card in self.cards()], [True])
        self.assertEqual(self.request("POST", "/api/session/archive", {"source": SOURCE, "archived": False})[0], 200)
        self.assertEqual([card["archived"] for card in self.cards()], [False])
        self.assertEqual(self.request("POST", "/api/session/archive", {"source": SOURCE, "archived": "true"})[0], 400)
        self.assertEqual(self.request("POST", "/api/session/archive", {"source": SOURCE}, headers={"Content-Type": "application/json"})[0], 401)

    def test_a_handover_links_the_card_and_a_broken_card_file_never_fails_the_launch(self):
        self.request("POST", "/api/session/archive", {"source": SOURCE, "archived": True})
        target = {**SOURCE, "id": "fixture-target"}
        result = {"mode": "handoff", "terminal": {"mode": "handoff", "sourceKey": json.dumps(SOURCE), "nativeSource": target}}
        estimated = {**result, "terminal": {**result["terminal"], "linkConfidence": "estimated"}}
        flow = self.httpd.workflow
        flow._link_handoff_work(estimated)
        self.assertEqual(len(self.cards()[0]["sessions"]), 1)
        self.assertIs(flow._link_handoff_work(result), result)
        self.assertIn("fixture-target", [ref["id"] for card in self.cards() for ref in card["sessions"] if card["archived"]])
        path = self.root / "automatic-work.json"
        path.write_text("invalid")
        self.assertIs(flow._link_handoff_work(result), result)
        self.assertEqual(path.read_text(), "invalid")


if __name__ == "__main__":
    unittest.main()
