import io
import queue
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from usage_device import DeviceLogin
from usage_credit import attach, screen
from usage_deadlines import entry, with_screen


class Profile(unittest.TestCase):
    def test_complete_empty_and_incomplete(self):
        config = [entry(dict(account="one", kind="reset", name="주간 초기화 쿠폰",
                             count=1, until="2027-01-01T10:00:00+09:00"))]
        credit = {"at": 1800000000, "status": "ready"}
        card = {"id": "one", "freeCredit": credit}
        self.assertEqual(with_screen(config, [card])[0]["note"], "화면 미확인")
        credit.update(screen({"resets": [{"type": "fable", "count": 2, "until": "2027-03-09T16:59:00+09:00"}]}))
        row, = with_screen(config, [card])
        self.assertEqual((row["resetType"], row["count"], row["source"]), ("fable", 2, "screen"))
        credit.update(screen({"resets": []}))
        self.assertEqual(with_screen(config, [card]), [])
        attach(card, dict(credit, otherAccount=True))
        self.assertEqual(with_screen(config, [card])[0]["source"], "config")

    def test_weekly_parts(self):
        card = {"weekly": {"remaining": 41}}
        attach(card, dict(status="ready", **screen({"duet": 20, "code": 31, "fable": 60, "unknown": "drop"})))
        self.assertEqual(card["parts"], {"duet": 20, "code": 31, "other": 8})
        self.assertEqual(card["scoped"][0]["remaining"], 60)
        self.assertNotIn("unknown", card["freeCredit"]["screen"])

    def test_challenge_is_one_shot(self):
        with tempfile.TemporaryDirectory() as folder, patch("usage_device.subprocess.Popen") as spawn:
            proc = spawn.return_value
            proc.stdout = io.BytesIO(b"\x1b[34mhttps://auth.openai.com/codex/device\x1b[0m\n" +
                                     b"A"*4 + b"-" + b"B"*4 + b"\n")
            proc.returncode = 0
            meter = Mock(home=folder, path="/bin", codex="/fixture")
            login = DeviceLogin(meter, "sample")
            reply = queue.Queue()
            login.run(reply)
            self.assertEqual(reply.get_nowait()["state"], "pending")
            meter.after_login.assert_called_once()
            self.assertFalse(login.running)
            self.assertNotIn("challenge", vars(login))
            self.assertEqual(spawn.call_args.kwargs["env"]["CODEX_HOME"], str(Path(folder, ".codex-sample")))
