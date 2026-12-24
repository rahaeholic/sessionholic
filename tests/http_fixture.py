import http.client
import json
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server


def setUpModule():
    # A board under test never reads this user's bot sources (nor, through them, a bot ledger).
    import pathlib
    import shutil
    import tempfile
    from unittest import mock
    folder = tempfile.mkdtemp(prefix="sh-config-")
    patcher = mock.patch.object(server, "CONFIG_DIR", pathlib.Path(folder))
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)
    unittest.addModuleCleanup(shutil.rmtree, folder, True)


class BoardHTTPTest(unittest.TestCase):
    """A synthetic board over HTTP, shared by the route tests; it has no tests of its own."""
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.board = server.Board([], 60, runner=lambda *args: self.fail("native collector called"), live=False)
        terminals = SimpleNamespace(list=lambda: [], close=lambda: None)
        self.httpd = server.make_server("127.0.0.1", 0, self.board, "fixture-token", state_dir=self.temp.name, terminals=terminals)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.httpd.server_address[1]
        response, result = self.request("POST", "/login", {"token": "fixture-token"}, authenticated=False)
        self.cookie = response.getheader("Set-Cookie").split(";", 1)[0]
        self.csrf = result["csrfToken"]

    def tearDown(self):
        self.httpd.shutdown()
        self.thread.join(timeout=2)
        self.httpd.server_close()
        self.temp.cleanup()

    def request(self, method, path, body=None, authenticated=True, csrf=True, extra=None):
        headers = {"Content-Type": "application/json"}
        if authenticated:
            headers["Cookie"] = self.cookie
            if csrf:
                headers["X-CSRF-Token"] = self.csrf
        headers.update(extra or {})
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        connection.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers)
        response = connection.getresponse()
        data = response.read()
        connection.close()
        return response, json.loads(data)
