import base64
import ctypes
import hashlib
import http.client
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import agent_models  # noqa: E402
import hardware  # noqa: E402
import hardware_monitor  # noqa: E402
import server  # noqa: E402
import settings  # noqa: E402

VM_STAT = """Mach Virtual Memory Statistics: (page size of 16384 bytes)
Pages free:                                    94167.
Pages active:                                 711969.
Pages inactive:                               705509.
Pages wired down:                             223291.
Pages occupied by compressor:                  10000.
"Translation faults":                     3615555772.
"""


def reading(busy, total, **fields):
    return {"schema": 1, "system": "macos", "cpu": {"model": "Fixture M1", "cores": 8, "load": [1.5, 1.25, 1.0],
            "ticks": {"busy": busy, "total": total}}, "memory": {"total": 16 * 2 ** 30, "used": 4 * 2 ** 30},
            "disk": {"total": 1000, "free": 250}, "battery": None, "uptimeSeconds": 3600, **fields}


class ReadingTest(unittest.TestCase):
    def test_mac_outputs_are_read_as_activity_monitor_and_pmset_report_them(self):
        self.assertEqual(hardware.parse_vm_stat(VM_STAT), (711969 + 223291 + 10000) * 16384)
        self.assertIsNone(hardware.parse_vm_stat("no header"))
        cases = {
            "Now drawing from 'AC Power'\n -InternalBattery-0 (id=1)\t80%; AC attached; not charging present: true":
                {"percent": 80, "charging": False, "power": "ac"},
            "Now drawing from 'AC Power'\n -InternalBattery-0 (id=1)\t42%; charging; 1:02 remaining present: true":
                {"percent": 42, "charging": True, "power": "ac"},
            "Now drawing from 'Battery Power'\n -InternalBattery-0 (id=1)\t55%; discharging; 3:20 remaining present: true":
                {"percent": 55, "charging": False, "power": "battery"},
            "Now drawing from 'AC Power'": None,
        }
        for text, expected in cases.items():
            with self.subTest(text=text[:40]):
                self.assertEqual(hardware.parse_pmset(text), expected)
        self.assertEqual(hardware.parse_boottime("{ sec = 1000, usec = 5 } Sun Oct  4", 4600), 3600)
        self.assertIsNone(hardware.parse_boottime("", 1))

    def test_a_mac_reading_uses_only_fixed_system_commands_and_the_kernel_ticks(self):
        seen = []
        outputs = {"hw.memsize": "17179869184\n", "machdep.cpu.brand_string": "Fixture M1\n",
                   "kern.boottime": "{ sec = 1000, usec = 0 }\n"}

        def command(argv):
            seen.append(argv)
            if argv[0] == "/usr/bin/vm_stat":
                return VM_STAT
            if argv[0] == "/usr/bin/pmset":
                return ""
            return outputs[argv[-1]]
        result = hardware.macos(command=command, ticks=lambda: {"busy": 5, "total": 20}, now=lambda: 4600)
        self.assertEqual(result["system"], "macos")
        self.assertEqual(result["cpu"]["model"], "Fixture M1")
        self.assertEqual(result["cpu"]["ticks"], {"busy": 5, "total": 20})
        self.assertEqual(result["memory"], {"total": 17179869184, "used": (711969 + 223291 + 10000) * 16384})
        self.assertIsNone(result["battery"])
        self.assertEqual(result["uptimeSeconds"], 3600)
        self.assertTrue(all(argv[0].startswith("/usr/") for argv in seen), seen)

    @unittest.skipUnless(sys.platform == "darwin", "a real Mac reading")
    def test_this_mac_reads_itself_as_one_json_line(self):
        done = subprocess.run([sys.executable, "-I", str(Path(hardware.__file__))], capture_output=True, timeout=30)
        result = json.loads(done.stdout)
        self.assertEqual(result["system"], "macos")
        self.assertGreater(result["memory"]["total"], 0)
        self.assertGreaterEqual(result["cpu"]["ticks"]["total"], result["cpu"]["ticks"]["busy"])
        self.assertEqual(done.stdout.count(b"\n"), 1)


class MemoryTightTest(unittest.TestCase):
    def percent(self, active, level='1', total='1000000', vm=None):
        vm = vm or 'Mach Virtual Memory Statistics: (page size of 1000 bytes)\nPages active: %d.\nPages wired down: 100.\nPages occupied by compressor: 100.\n' % active
        with mock.patch.object(hardware.sys, 'platform', 'darwin'):
            return hardware.memory_tight(lambda argv: vm if argv[0].endswith('vm_stat') else total if argv[-1] == 'hw.memsize' else level)

    def test_only_a_nearly_full_machine_or_critical_pressure_blocks(self):
        self.assertIsNone(self.percent(500))
        self.assertIsNone(self.percent(690, level='2'))
        self.assertEqual(self.percent(700), 90)
        self.assertEqual(self.percent(500, level='4'), 70)

    def test_an_unreadable_value_never_blocks(self):
        self.assertIsNone(self.percent(900, total=''))
        self.assertIsNone(self.percent(900, vm='?'))


class MonitorTest(unittest.TestCase):
    def test_a_read_started_before_an_edit_cannot_restore_the_old_policy(self):
        host = {"name": "fixture", "label": "시험 기기"}
        original, updated = {"revision": "1" * 16}, {"revision": "2" * 16}
        entered, resume = threading.Event(), threading.Event()

        def run(_):
            entered.set()
            if not resume.wait(3):
                raise AssertionError("fixture reader did not resume")
            return reading(1, 2, agentPolicy=original)

        monitor = hardware_monitor.HardwareMonitor([host], run, threaded=False,
            editor=lambda host, edit: {"status": 200, "agentPolicy": updated})
        worker = threading.Thread(target=lambda: monitor.snapshot(refresh=True))
        worker.start()
        try:
            self.assertTrue(entered.wait(3))
            status, data = monitor.edit_policy({"host": "fixture", "revision": original["revision"],
                                               "agentId": "a", "model": "m", "effort": "high"})
            self.assertEqual((status, data["revision"]), (200, updated["revision"]))
        finally:
            resume.set()
            worker.join(4)
        shown = monitor.public()["hosts"][0]
        self.assertEqual((shown["status"], shown["agentPolicy"]["revision"]), ("ready", updated["revision"]))

    def test_a_successful_policy_edit_returns_the_worker_warning(self):
        host = {"name": "fixture", "label": "시험 기기"}
        policy = {"revision": "2" * 16}
        warning = "Windows 정책 파일의 권한을 복사하지 못했어요."
        monitor = hardware_monitor.HardwareMonitor([host], None, threaded=False,
            editor=lambda host, edit: {"status": 200, "agentPolicy": policy, "warning": warning})

        status, result = monitor.edit_policy({"host": "fixture", "revision": "1" * 16,
                                              "agentId": "a", "model": "m", "effort": "high"})
        self.assertEqual((status, result["revision"], result["warning"]), (200, policy["revision"], warning))

    def monitor(self, outputs, hosts=None):
        clock = [1000.0]
        calls = []

        def runner(host):
            calls.append(host["name"])
            value = outputs.pop(0)
            if isinstance(value, Exception):
                raise value
            return value
        hosts = hosts or [{"name": "laptop", "label": "노트북"}]
        return hardware_monitor.HardwareMonitor(hosts, runner, interval=30, manual_interval=10,
                                                clock=lambda: clock[0], threaded=False), clock, calls

    def test_cpu_use_is_the_busy_share_between_two_readings_and_ticks_stay_private(self):
        monitor, clock, calls = self.monitor([reading(100, 1000), reading(400, 2000)])
        self.assertEqual(monitor.snapshot()["hosts"][0]["status"], "pending", "nothing is read without a look")
        self.assertEqual(calls, [])
        first = monitor.snapshot(refresh=True)["hosts"][0]
        self.assertEqual((first["status"], first["cpu"]["percent"]), ("ready", None), "one reading has no share yet")
        self.assertNotIn("ticks", first["cpu"])
        self.assertEqual(first["memory"]["percent"], 25)
        self.assertEqual(first["disk"]["percent"], 75)
        monitor.snapshot(refresh=True)
        self.assertEqual(len(calls), 1, "spaced by the interval")
        clock[0] += 30
        second = monitor.snapshot(refresh=True)["hosts"][0]
        self.assertEqual(second["cpu"]["percent"], 30)

    def test_cpu_use_is_not_shown_across_a_restart_or_after_a_long_gap(self):
        monitor, clock, _ = self.monitor([reading(100, 1000), reading(150, 1200, uptimeSeconds=60),
                                          reading(250, 1400, uptimeSeconds=90), reading(900, 9000, uptimeSeconds=4000)])
        monitor.snapshot(refresh=True)
        clock[0] += 30
        restarted = monitor.snapshot(refresh=True)["hosts"][0]
        self.assertIsNone(restarted["cpu"]["percent"], "ticks before a restart are not compared")
        clock[0] += 30
        self.assertEqual(monitor.snapshot(refresh=True)["hosts"][0]["cpu"]["percent"], 50)
        clock[0] += 3601
        self.assertIsNone(monitor.snapshot(refresh=True)["hosts"][0]["cpu"]["percent"], "an hour's average is not now")
        # A Windows power line it cannot tell is neither mains nor battery.
        unknown = hardware_monitor.normalize(reading(1, 2, battery={"percent": 50, "charging": False, "power": None}))
        self.assertEqual(unknown["battery"], {"percent": 50, "charging": False, "power": None})

    def test_a_failure_keeps_the_last_numbers_marked_and_waits_longer(self):
        monitor, clock, calls = self.monitor([reading(1, 10), RuntimeError("SSH 연결 실패"), RuntimeError("x"), reading(2, 20)])
        monitor.snapshot(refresh=True)
        clock[0] += 30
        stale = monitor.snapshot(refresh=True)["hosts"][0]
        self.assertEqual(stale["status"], "stale")
        self.assertEqual(stale["memory"]["total"], 16 * 2 ** 30)
        self.assertIn("연결하지 못했습니다", stale["error"])
        clock[0] += 30
        monitor.snapshot(refresh=True)
        self.assertEqual(len(calls), 2, "a failing machine waits interval × 2")
        monitor.snapshot(force=True)
        self.assertEqual(len(calls), 3, "a manual refresh (a machine that just woke) skips the backoff")
        clock[0] += 60
        monitor.snapshot(refresh=True)
        self.assertEqual(len(calls), 3, "then interval × 4")
        clock[0] += 60
        recovered = monitor.snapshot(refresh=True)["hosts"][0]
        self.assertEqual((recovered["status"], recovered["error"]), ("ready", None))
        self.assertEqual(len(calls), 4)

    def test_an_unreachable_machine_is_offline_and_bad_output_is_refused(self):
        monitor, clock, _ = self.monitor([RuntimeError("SSH 연결 실패"), {"schema": 1, "system": "linux"}])
        offline = monitor.snapshot(refresh=True)["hosts"][0]
        self.assertEqual(offline["status"], "offline")
        self.assertNotIn("cpu", offline)
        clock[0] += 60
        refused = monitor.snapshot(refresh=True)["hosts"][0]
        self.assertEqual((refused["status"], refused["error"]), ("offline", "기기 정보를 읽지 못했습니다."))
        bad = reading(5, 1, memory={"total": 10, "used": 20}, battery={"percent": 300}, uptimeSeconds=-1)
        normalized = hardware_monitor.normalize(bad)
        self.assertIsNone(normalized["cpu"]["ticks"], "busy above total is no reading")
        self.assertIsNone(normalized["memory"])
        self.assertIsNone(normalized["battery"])
        self.assertIsNone(normalized["uptimeSeconds"])

    def test_a_manual_refresh_reads_again_sooner(self):
        monitor, clock, calls = self.monitor([reading(1, 10), reading(2, 20)])
        monitor.snapshot(refresh=True)
        clock[0] += 10
        monitor.snapshot(refresh=True)
        self.assertEqual(len(calls), 1)
        monitor.snapshot(force=True)
        self.assertEqual(len(calls), 2)


class AgentPolicyTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        (self.home / ".config/agent-models").mkdir(parents=True)
        self.path = self.home / ".config/agent-models/policy.json"

    def write(self, agents, **policy):
        self.path.write_text(json.dumps({"version": 1, "agents": agents, **policy}))
        return hardware.agent_policy(str(self.home))

    def observed(self, source):
        result = self.write([{"id": "a", "label": "A", "model": "m", "observed": {"model": source}}])
        self.assertNotIn("error", result)
        return result["agents"][0]["observed"]["model"]

    def test_no_policy_file_leaves_the_reading_as_it_was(self):
        self.assertIsNone(hardware.agent_policy(str(self.home)))
        self.assertIsNone(agent_models.load(str(self.home)))
        self.assertNotIn("agentPolicy", hardware_monitor.normalize(reading(1, 2)))
        monitor = hardware_monitor.HardwareMonitor([{"name": "m", "label": "M"}], lambda host: reading(1, 2),
                                                   clock=lambda: 1000.0, threaded=False)
        self.assertEqual(set(monitor.snapshot(refresh=True)["hosts"][0]),
                         {"name", "label", "status", "refreshing", "fetchedAt", "error", "system", "cpu", "memory",
                          "disk", "battery", "uptimeSeconds"})
        (self.home / ".config/sessionholic").mkdir(parents=True)
        (self.home / ".config/sessionholic/agents.json").write_text('{"agents": []}')
        with mock.patch.object(hardware, "STARTED", time.monotonic()), \
                mock.patch.object(hardware, "macos", return_value=reading(1, 2)), \
                mock.patch.object(hardware, "windows", return_value=reading(1, 2)), \
                mock.patch.object(hardware.os.path, "expanduser", return_value=str(self.home)), \
                mock.patch("builtins.print") as printed:
            hardware.main()
        self.assertEqual(json.loads(printed.call_args.args[0]), reading(1, 2), "only the shared policy file is read")

    def test_home_paths_on_a_mac_and_on_windows(self):
        import ntpath
        import posixpath
        self.assertEqual(hardware.expand("~/.codex/config.toml", "/home/u", posixpath.join), "/home/u/.codex/config.toml")
        self.assertEqual(hardware.expand("~\\.codex\\config.toml", "C:\\Users\\example", ntpath.join),
                         "C:\\Users\\example\\.codex\\config.toml")
        self.assertEqual(hardware.expand("D:\\logs\\run.log", "C:\\Users\\example", ntpath.join), "D:\\logs\\run.log")
        self.assertEqual(hardware.expand("~user/x", "/home/u"), "~user/x")
        windows = "C:\\Users\\example\\.config\\agent-models\\policy.json"
        self.assertEqual(agent_models.policy_path("C:\\Users\\example", ntpath.join), windows)
        with mock.patch.object(hardware.os, "path", ntpath), \
                mock.patch.object(ntpath, "expanduser", return_value="C:\\Users\\example"), \
                mock.patch.object(hardware.os, "lstat", side_effect=FileNotFoundError) as stat:
            self.assertEqual(hardware.edit_policy({})["status"], 409)
        stat.assert_called_once_with(windows)
        self.assertEqual(agent_models.policy_path("/home/u", posixpath.join), "/home/u/.config/agent-models/policy.json")
        seen = []
        with mock.patch.object(hardware, "read_policy_file", lambda path: seen.append(path)):
            self.assertIsNone(hardware.agent_policy("C:\\Users\\example", ntpath.join))
        self.assertEqual(seen, [windows])

    def test_policy_keeps_the_five_previous_files_and_preserves_other_keys_and_order(self):
        shown = self.write([
            {"label": "첫째", "id": "a", "effort": "medium", "fallback": {"model": "backup"},
             "model": "old", "observed": {"model": {"value": "old"}}},
            {"id": "b", "label": "둘째", "model": "old", "surfaces": ["app", "app"]},
        ], choices={"efforts": ["medium", "high"], "models": ["old", "새 모델"]})
        history = []
        for index in range(7):
            before = self.path.read_bytes()
            history.append(before)
            request = {"revision": shown["revision"], "agentId": "a",
                       "model": "old" if index % 2 else "새 모델", "effort": "medium" if index % 2 else "high"}
            result = hardware.edit_policy(request, str(self.home))
            self.assertEqual(result["status"], 200)
            shown = result["agentPolicy"]
            original, current = json.loads(before), json.loads(self.path.read_bytes())
            original["agents"][0].update(model=request["model"], effort=request["effort"])
            self.assertEqual(json.dumps(current), json.dumps(original), "the key and array order stays intact")
            self.assertEqual(shown["revision"], agent_models.policy_revision(self.path.read_bytes()))
        self.assertEqual([path.read_bytes() for path in sorted(self.path.parent.glob("policy.json.bak-*"))], history[-5:])
        self.assertEqual(list(self.path.parent.glob(".policy-*")), [])
        same = hardware.edit_policy({**request, "revision": shown["revision"]}, str(self.home))
        self.assertEqual(same["agentPolicy"]["revision"], shown["revision"])
        self.assertEqual(len(list(self.path.parent.glob("policy.json.bak-*"))), 5)

    def test_windows_attempts_policy_dacl_copy_only_between_backup_and_replace(self):
        for copy_error in (None, PermissionError("fixture DACL failure")):
            with self.subTest(copy_error=copy_error):
                self.write([{"id": "a", "label": "A", "model": "old"}])
                path = str(self.path)
                before = self.path.read_bytes()
                updated = before.replace(b'"old"', b'"new"')
                write = hardware.PolicyWrite(time.monotonic() + 10)
                operations = mock.Mock()
                operations.attach_mock(mock.Mock(wraps=os.rename), "backup")
                operations.attach_mock(mock.Mock(side_effect=copy_error), "copy")
                operations.attach_mock(mock.Mock(wraps=os.replace), "replace")
                with mock.patch.object(hardware, "copy_windows_dacl", operations.copy), \
                        mock.patch.object(hardware.os, "rename", operations.backup), \
                        mock.patch.object(hardware.os, "replace", operations.replace), \
                        mock.patch.object(hardware.os, "name", "nt"):
                    result = hardware.replace_policy(path, before, updated, 0o600, write)

                self.assertEqual(result["status"], 200)
                self.assertEqual("warning" in result, copy_error is not None)
                self.assertEqual(self.path.read_bytes(), updated)
                staged, _ = operations.replace.call_args.args
                backup_temp, backup = operations.backup.call_args.args
                self.assertEqual(operations.mock_calls, [
                    mock.call.backup(backup_temp, backup),
                    mock.call.copy(path, staged),
                    mock.call.replace(staged, path),
                ])
                self.assertNotEqual(backup_temp, staged)
                self.assertEqual(Path(backup).read_bytes(), before)
                self.assertEqual(list(self.path.parent.glob(".policy-*")), [])

    def test_windows_dacl_copy_preserves_inherited_aces_and_verifies_readback(self):
        def ace(flags, account):
            sid = struct.pack("<BB6sI", 1, 1, b"\x00" * 5 + b"\x05", account)
            return struct.pack("<BBHI", 0, flags, 8 + len(sid), 0x120089) + sid

        def descriptor(control, *aces):
            entries = b"".join(aces)
            acl = struct.pack("<BBHHH", 2, 0, 8 + len(entries), len(aces), 0) + entries
            return struct.pack("<BBHIIII", 1, 0, control, 0, 0, 0, 20) + acl

        explicit, original_inherited, folder_inherited = ace(0, 20), ace(0x10, 19), ace(0x10, 18)
        paths = [str(self.path), str(self.path.with_suffix(".staged"))]
        self.path.write_text("{}")
        for control, changed in (
                (0x8004, None), (0x8404, None), (0x9004, None), (0x9404, None),
                (0x8404, "ace"), (0x8404, "control")):
            with self.subTest(control=hex(control), changed=changed):
                entries = (explicit,) if control & 0x1000 else (explicit, original_inherited)
                source = descriptor(control, *entries)
                staged = descriptor(0x8404, folder_inherited)
                readback = source
                if changed == "ace":
                    readback = descriptor(control, explicit, folder_inherited)
                elif changed == "control":
                    readback = descriptor(control ^ 0x0400, *entries)
                events = []

                def get_info(path, flags, buffer, size, needed):
                    self.assertEqual(flags, 4)
                    value = source if path == paths[0] else staged
                    needed._obj.value = len(value)
                    if not size:
                        return False
                    events.append(("read", path))
                    ctypes.memmove(buffer, value, len(value))
                    return True

                def set_info(path, flags, buffer):
                    nonlocal staged
                    events.append(("write", path))
                    self.assertEqual(flags, 4)
                    request_control = control | (0x0100 if control & 0x0400 else 0)
                    self.assertEqual(buffer.raw, descriptor(request_control, *entries))
                    self.assertEqual(staged, descriptor(0x8404, folder_inherited))
                    staged = readback
                    return True

                security = mock.Mock()
                security.GetFileSecurityW.side_effect = get_info
                security.SetFileSecurityW.side_effect = set_info
                with mock.patch.object(ctypes, "WinDLL", create=True, return_value=security), \
                        mock.patch.object(ctypes, "get_last_error", create=True, return_value=122):
                    if changed:
                        with self.assertRaisesRegex(OSError, "did not preserve"):
                            hardware.copy_windows_dacl(*paths)
                    else:
                        hardware.copy_windows_dacl(*paths)
                self.assertEqual(events, [("read", paths[0]), ("write", paths[1]), ("read", paths[1])])

    @unittest.skipUnless(os.name == "nt", "requires the Windows file security APIs")
    def test_windows_save_keeps_explicit_ace_and_inheritance(self):
        def icacls(path, *args):
            subprocess.run(["icacls.exe", str(path), *args], check=True, capture_output=True, timeout=10)

        def dacl(path):
            snapshot = self.home / "acl.txt"
            icacls(path, "/save", str(snapshot))
            return snapshot.read_text(encoding="utf-16-le").splitlines()[1]

        for kind in ("inherited", "protected", "moved"):
            with self.subTest(kind=kind):
                self.path.unlink(missing_ok=True)
                shown = self.write([{"id": "a", "label": "A", "model": "old"}],
                                   choices={"models": ["old", "new"], "efforts": ["high"]})
                inherited = dacl(self.path)
                source = self.path
                if kind == "protected":
                    icacls(source, "/inheritance:d")
                elif kind == "moved":
                    former_parent = self.home / "former-parent"
                    former_parent.mkdir()
                    icacls(former_parent, "/grant", "*S-1-5-19:(OI)(CI)(R)")
                    source = former_parent / self.path.name
                    source.write_bytes(self.path.read_bytes())
                icacls(source, "/grant", "*S-1-5-20:(R)")
                if kind == "moved":
                    before_move = dacl(source)
                    os.replace(source, self.path)
                    self.assertEqual(dacl(self.path), before_move)
                    self.assertRegex(before_move, r"\(A;ID;[^)]*;;;(?:LS|S-1-5-19)\)")
                expected = dacl(self.path)
                self.assertNotEqual(inherited, expected)
                request = {"revision": shown["revision"], "agentId": "a", "model": "new", "effort": "high"}
                previous_backups = set(self.path.parent.glob("policy.json.bak-*"))

                result = hardware.edit_policy(request, str(self.home))

                self.assertEqual(result["status"], 200)
                self.assertNotIn("warning", result)
                self.assertEqual(dacl(self.path), expected)
                backup, = set(self.path.parent.glob("policy.json.bak-*")) - previous_backups
                self.assertEqual(dacl(backup), inherited)

    @unittest.skipIf(os.name == "nt", "POSIX file modes")
    def test_posix_policy_edit_keeps_file_modes_without_copying_windows_dacl(self):
        shown = self.write([{"id": "a", "label": "A", "model": "old"}],
                           choices={"models": ["old", "new"], "efforts": ["high"]})
        self.path.chmod(0o640)
        request = {"revision": shown["revision"], "agentId": "a", "model": "new", "effort": "high"}
        with mock.patch.object(hardware, "copy_windows_dacl") as copy_dacl:
            result = hardware.edit_policy(request, str(self.home))

        copy_dacl.assert_not_called()
        self.assertEqual(result["status"], 200)
        self.assertNotIn("warning", result)
        backup, = self.path.parent.glob("policy.json.bak-*")
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o640)
        self.assertEqual(backup.stat().st_mode & 0o777, 0o640)

    def test_edit_detects_external_changes_between_open_read_and_replace(self):
        rename, open_file, path_stat = os.rename, os.open, os.stat
        for count, change_at in ((0, "publish"), (5, "publish"), (5, "open"), (5, "last stat")):
            with self.subTest(backups=count, change_at=change_at):
                shown = self.write([{"id": "a", "label": "A", "model": "old"},
                                    {"id": "b", "label": "B", "model": "old"}],
                                   choices={"models": ["old", "new", "out"], "efforts": ["high"]})
                saved = self.policy_backup_fixture(count)
                external = json.loads(self.path.read_bytes())
                external["agents"][1]["model"] = "out"
                external_bytes = json.dumps(external).encode()
                other = self.path.with_suffix(".external")
                other.write_bytes(external_bytes)
                opens = checks = 0

                def publish_backup(source, destination):
                    rename(source, destination)
                    if change_at == "publish" and Path(destination).name.startswith("policy.json.bak-"):
                        os.replace(other, self.path)

                def open_policy(path, flags, *args):
                    nonlocal opens
                    fd = open_file(path, flags, *args)
                    if path == str(self.path):
                        opens += 1
                        if change_at == "open" and opens == 2:
                            os.replace(other, self.path)
                    return fd

                def stat_policy(path, *args, **kwargs):
                    nonlocal checks
                    if path == str(self.path) and kwargs.get("follow_symlinks") is False:
                        checks += 1
                        if change_at == "last stat" and checks == 3:
                            os.replace(other, self.path)
                    return path_stat(path, *args, **kwargs)

                request = {"revision": shown["revision"], "agentId": "a", "model": "new", "effort": "high"}
                with mock.patch.object(hardware.os, "rename", side_effect=publish_backup), \
                        mock.patch.object(hardware.os, "open", side_effect=open_policy), \
                        mock.patch.object(hardware.os, "stat", side_effect=stat_policy):
                    result = hardware.edit_policy(request, str(self.home))
                self.assertFalse(other.exists(), "the external write must run")
                self.assertEqual(result["status"], 409)
                self.assertEqual(result["agentPolicy"]["revision"], agent_models.policy_revision(external_bytes))
                self.assertEqual(self.path.read_bytes(), external_bytes)
                self.assert_policy_backups(saved)

    def test_failed_edit_leaves_preexisting_backups_in_place(self):
        replace, rename = os.replace, os.rename
        for count, failure, expected in ((0, "replace", 503), (4, "replace", 503), (5, "replace", 503),
                                         (6, "replace", 503), (5, "publish", 503), (5, "deadline", 504)):
            with self.subTest(backups=count, failure=failure):
                shown = self.write([{"id": "a", "label": "A", "model": "old"}],
                                   choices={"models": ["old", "new"], "efforts": ["high"]})
                saved = self.policy_backup_fixture(count)
                before = self.path.read_bytes()
                expired = False

                def fail_replace(source, destination):
                    self.assertTrue(all(path.read_bytes() == data for path, data in saved.items()))
                    if failure == "replace":
                        raise PermissionError("fixture policy cannot be replaced")
                    replace(source, destination)

                def publish_archive(source, destination):
                    nonlocal expired
                    self.assertNotIn(Path(source), saved)
                    if failure == "publish":
                        raise PermissionError("fixture backup cannot be published")
                    rename(source, destination)
                    expired = failure == "deadline"

                request = {"revision": shown["revision"], "agentId": "a", "model": "new", "effort": "high"}
                with mock.patch.object(hardware.os, "replace", side_effect=fail_replace), \
                        mock.patch.object(hardware.os, "rename", side_effect=publish_archive), \
                        mock.patch.object(hardware.time, "monotonic", side_effect=lambda: 11 if expired else 1):
                    result = hardware.edit_policy(request, str(self.home), deadline=10)
                self.assertEqual(result["status"], expected)
                self.assertEqual(self.path.read_bytes(), before)
                self.assert_policy_backups(saved)

    def run_policy_command(self, request, injection):
        wrapper = self.home / "hardware_fixture.py"
        wrapper.write_text(
            "import runpy, sys\n"
            f"command = runpy.run_path({str(server.HARDWARE)!r})['policy_edit_command']\n"
            f"exec({injection!r}, command.__globals__)\n"
            "command(sys.argv[2])\n", encoding="utf-8")
        with mock.patch.object(server, "HARDWARE", wrapper), \
                mock.patch.dict(os.environ, {"HOME": str(self.home), "USERPROFILE": str(self.home)}):
            return server.run_hardware({"local": True}, timeout=4, policy_edit=request)

    def test_watchdog_cleans_uncommitted_files_without_moving_existing_backups(self):
        for stage in ("temp sync", "final read"):
            with self.subTest(stage=stage):
                shown = self.write([{"id": "a", "label": "A", "model": "old"}],
                                   choices={"models": ["old", "new"], "efforts": ["high"]})
                saved = self.policy_backup_fixture(5)
                before = self.path.read_bytes()
                marker = self.home / "timeout-stage-entered"
                marker.unlink(missing_ok=True)
                result = self.run_policy_command(
                    {"revision": shown["revision"], "agentId": "a", "model": "new", "effort": "high"},
                    f"""
POLICY_WRITE_SECONDS = 0.75
stage = {stage!r}
def pause():
    with open({str(marker)!r}, "w"):
        pass
    time.sleep(2)
if stage == "temp sync":
    os.fsync = lambda fd: pause()
original_read = read_editable_policy
def read_editable_policy(path, handle):
    if stage == "final read" and len([name for name in os.listdir(os.path.dirname(path))
                                      if name.startswith("policy.json.bak-")]) == 6:
        pause()
    return original_read(path, handle)
""")
                self.assertTrue(marker.exists(), "the watchdog must fire at the intended stage")
                self.assertEqual(result["status"], 504)
                self.assertEqual(self.path.read_bytes(), before)
                self.assert_policy_backups(saved)

    def test_committed_policy_is_reported_before_slow_or_failed_pruning(self):
        marker = self.home / "release-pruning"
        attempted = self.home / "pruning-attempted"
        for failure in (False, True):
            with self.subTest(failure=failure):
                marker.unlink(missing_ok=True)
                attempted.unlink(missing_ok=True)
                shown = self.write([{"id": "a", "label": "A", "model": "old"}],
                                   choices={"models": ["old", "new"], "efforts": ["high"]})
                saved = self.policy_backup_fixture(5)
                before = self.path.read_bytes()
                # The pruner outlives the request. Release it only after checking the response.
                intervention = (
                    "import time\n"
                    "for _ in range(400):\n"
                    f"    if os.path.exists({str(marker)!r}): break\n"
                    "    time.sleep(0.01)\n"
                    "else: sys.exit(1)\n"
                    f"with open({str(attempted)!r}, 'w'): pass\n"
                    + ("raise PermissionError('fixture pruning failed')\n" if failure else "")
                )
                intervention = "".join("    " + line for line in intervention.splitlines(keepends=True))
                result = self.run_policy_command(
                    {"revision": shown["revision"], "agentId": "a", "model": "new", "effort": "high"},
                    f"POLICY_WRITE_SECONDS = 0.75\n"
                    f"POLICY_PRUNER = POLICY_PRUNER.replace('    for path', {intervention!r} + '    for path')\n")
                self.assertEqual(result["status"], 200)
                self.assertEqual(result["agentPolicy"]["revision"], agent_models.policy_revision(self.path.read_bytes()))
                self.assertEqual(json.loads(self.path.read_bytes())["agents"][0]["model"], "new")
                backups = sorted(self.path.parent.glob("policy.json.bak-*"))
                self.assertEqual([path.read_bytes() for path in backups], [*saved.values(), before])
                self.assertEqual(list(self.path.parent.glob(".policy-*")), [])

                marker.touch()
                oldest = next(iter(saved))
                deadline = time.monotonic() + 2
                while (not attempted.exists() or (not failure and oldest.exists())) and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(attempted.exists())
                self.assertEqual(oldest.exists(), failure)
                self.assertEqual(len(list(self.path.parent.glob("policy.json.bak-*"))), 6 if failure else 5)

    def policy_backup_fixture(self, count):
        for existing in self.path.parent.glob("policy.json.bak-*"):
            existing.unlink()
        for index in range(count):
            path = self.path.parent / f"policy.json.bak-{10**18 + index}"
            path.write_bytes(f"earlier policy {index}".encode())
        return {path: path.read_bytes() for path in sorted(self.path.parent.glob("policy.json.bak-*"))}

    def assert_policy_backups(self, expected):
        self.assertEqual({path: path.read_bytes() for path in self.path.parent.glob("policy.json.bak-*")}, expected)
        self.assertEqual(list(self.path.parent.glob(".policy-*")), [])

    def test_policy_failures_do_not_replace_the_original(self):
        shown = self.write([{"id": "a", "label": "A", "model": "old"}],
                           choices={"models": ["old", "new"], "efforts": ["high"]})
        before = self.path.read_bytes()
        request = {"revision": shown["revision"], "agentId": "a", "model": "new", "effort": "high"}
        for changed, status in (({"model": "other"}, 400), ({"effort": "none"}, 400), ({"agentId": "missing"}, 400),
                                ({"revision": "0" * 16}, 409)):
            self.assertEqual(hardware.edit_policy({**request, **changed}, str(self.home))["status"], status)
            self.assertEqual(self.path.read_bytes(), before)
        with mock.patch.object(hardware.os, "replace", side_effect=PermissionError):
            self.assertEqual(hardware.edit_policy(request, str(self.home))["status"], 503)
        self.assertEqual(hardware.edit_policy(request, str(self.home), deadline=0)["status"], 504)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(list(self.path.parent.glob("policy.json.bak-*")), [])
        self.assertEqual(list(self.path.parent.glob(".policy-*")), [])
        broken = json.loads(before)
        broken["agents"][0]["observed"] = {"model": {"file": "~/log", "regex": "("}}
        self.path.write_text(json.dumps(broken))
        before = self.path.read_bytes()
        result = hardware.edit_policy({**request, "revision": agent_models.policy_revision(before)}, str(self.home))
        self.assertEqual(result["status"], 400)
        self.assertEqual(self.path.read_bytes(), before)

    def test_concurrent_policy_writes_hold_the_revision_check_and_replace_together(self):
        shown = self.write([{"id": "a", "label": "A", "model": "old"}],
                           choices={"models": ["old", "new"], "efforts": ["high"]})
        request = {"revision": shown["revision"], "agentId": "a", "model": "new", "effort": "high"}
        entered, resume = threading.Event(), threading.Event()
        replace = hardware.replace_policy
        first = {}

        def pause(*args):
            entered.set()
            if not resume.wait(3):
                raise AssertionError("fixture writer did not resume")
            return replace(*args)

        with mock.patch.object(hardware, "replace_policy", side_effect=pause):
            worker = threading.Thread(target=lambda: first.update(hardware.edit_policy(request, str(self.home))))
            worker.start()
            try:
                self.assertTrue(entered.wait(3))
                self.assertEqual(hardware.edit_policy(request, str(self.home))["status"], 423)
            finally:
                resume.set()
                worker.join(4)
        self.assertEqual(first["status"], 200)
        self.assertEqual(hardware.edit_policy(request, str(self.home))["status"], 409)

    def test_the_policy_values_revision_and_time_go_out_with_what_each_agent_ran(self):
        (self.home / "settings.json").write_text(json.dumps({"agent": {"runs": [{"effort": "high"}], "token": "never-sent"}}))
        log = self.home / "logs"
        log.mkdir()
        (log / "run-1.log").write_text("2026-01-01T00:00:00Z model=old-model\n")
        (log / "run-2.log").write_text("2026-12-01T09:00:00Z model=model-b\n2026-12-02T10:00:00Z model=model-c\n")
        os.utime(log / "run-1.log", (1000, 1000))
        os.utime(log / "run-2.log", (2000, 2000))
        (self.home / "plain.log").write_text("using model-x\nusing model-y\n")
        (self.home / "last-run.json").write_text(json.dumps({"finishedAt": 1765000000}))
        result = self.write([{
            "id": "first", "label": "첫째", "note": "예시", "surfaces": ["slack", "app", "slack"],
            "model": " model-a ", "effort": "high", "fallback": {"model": "model-f"},
            "observed": {"model": {"file": "~/logs/run-*.log", "regex": r"(?P<at>\S+Z) model=(?P<value>\S+)"},
                         "effort": {"file": "~/settings.json", "json": "agent.runs.0.effort"},
                         "at": {"file": "~/last-run.json", "json": "finishedAt"}},
        }, {
            "id": "second", "label": "둘째", "model": "model-y",
            "observed": {"model": {"glob": "~/plain.log", "regex": r"using (\S+)", "tail": 14}, "effort": {"value": "low"}},
        }], choices={"models": ["model-a", "model-y", "model-a"], "efforts": ["low", "high"]})
        data = self.path.read_bytes()
        self.assertEqual(result["revision"], hashlib.sha256(data).hexdigest()[:16])
        self.assertEqual(result["modifiedAt"], int(self.path.stat().st_mtime))
        self.assertEqual((result["version"], result["choices"]), (1, {"models": ["model-a", "model-y"], "efforts": ["low", "high"]}))
        first, second = result["agents"]
        self.assertEqual({k: first[k] for k in ("id", "label", "note", "surfaces", "model", "effort", "fallback")},
                         {"id": "first", "label": "첫째", "note": "예시", "surfaces": ["slack", "app"], "model": "model-a",
                          "effort": "high", "fallback": {"model": "model-f", "effort": None}})
        self.assertEqual(first["observed"]["model"], {"value": "model-c", "at": "2026-12-02T10:00:00Z"},
                         "the newest rotated log, its last match and its own time")
        self.assertEqual(first["observed"]["effort"]["value"], "high")
        self.assertEqual(first["observed"]["at"]["value"], "1765000000")
        self.assertEqual(second["observed"]["model"], {"value": "model-y", "at": int((self.home / "plain.log").stat().st_mtime)})
        self.assertEqual(second["observed"]["effort"], {"value": "low"})
        sent = json.dumps(result)
        for private in ("never-sent", "logs/run", "last-run", "finishedAt", str(self.home)):
            self.assertNotIn(private, sent, "only values go out, never the sources or the rest of a file")
        self.assertEqual(self.observed({"file": "~/settings.json", "json": "agent"}), {"error": "값 없음"}, "no whole section")
        self.assertEqual(self.observed({"file": "~/plain.log", "regex": r"using (\S+)", "tail": 8}), {"error": "값 없음"},
                         "only the file's tail is read")
        (self.home / "long.json").write_text(json.dumps({"m": "x" * 300}))
        self.assertEqual(self.observed({"file": "~/long.json", "json": "m"})["value"], "x" * 120)

    def test_a_source_that_fails_at_reading_marks_only_its_field(self):
        (self.home / "broken.json").write_text("{not json")
        (self.home / "log.txt").write_text("model=a\n")
        cases = [
            ({"file": "~/broken.json", "json": "a"}, "읽지 못함"),
            ({"file": "~/missing.json", "json": "a"}, "파일 없음"),
            ({"file": "~/missing-*.log", "regex": "(x)"}, "파일 없음"),
            ({"file": "~/log.txt", "regex": "other=(\\w+)"}, "값 없음"),
        ]
        for source, message in cases:
            with self.subTest(source=source):
                self.assertEqual(self.observed(source), {"error": message})
        result = self.write([{"id": "ok", "label": "정상", "model": "m",
                              "observed": {"model": {"file": "~/log.txt", "regex": "model=(\\w+)"},
                                           "effort": {"file": "~/broken.json", "json": "a"}}}])
        self.assertEqual(result["agents"][0]["observed"]["model"]["value"], "a")
        self.assertEqual(result["agents"][0]["observed"]["effort"], {"error": "읽지 못함"})
        with mock.patch.object(hardware, "from_json", side_effect=MemoryError):
            self.assertEqual(self.observed({"file": "~/broken.json", "json": "a"}), {"error": "읽지 못함"})

    def test_a_policy_not_in_form_is_one_message_naming_the_place(self):
        agent = {"id": "a", "label": "A", "model": "m"}
        cases = [
            ({"version": 2, "agents": []}, "version"),
            ({"version": True, "agents": []}, "version"),
            ({"version": 1}, "agents"),
            ({"version": 1, "agents": [agent] * 2}, "agents[1].id"),
            ({"version": 1, "agents": [dict(agent, id=str(n)) for n in range(17)]}, "agents:"),
            ({"version": 1, "agents": [dict(agent, model="")]}, "agents[0].model"),
            ({"version": 1, "agents": [dict(agent, model="x" * 121)]}, "agents[0].model"),
            ({"version": 1, "agents": [dict(agent, surfaces=["Slack"])]}, "agents[0].surfaces"),
            ({"version": 1, "agents": [dict(agent, other=1)]}, "agents[0]:"),
            ({"version": 1, "agents": [dict(agent, fallback={"effort": "low"})]}, "agents[0].fallback.model"),
            ({"version": 1, "agents": [dict(agent, observed={"model": {"file": "~/x", "regex": "(unclosed"}})]},
             "agents[0].observed.model.regex"),
            ({"version": 1, "agents": [dict(agent, observed={"model": {"file": "~/x", "regex": "no group"}})]},
             "agents[0].observed.model.regex"),
            ({"version": 1, "agents": [dict(agent, observed={"model": {"file": "~/x", "regex": "(a)", "tail": 2 << 20}})]},
             "agents[0].observed.model.tail"),
            ({"version": 1, "agents": [dict(agent, observed={"model": {"file": "~/x", "regex": "(a){999999999999999999999}"}})]},
             "agents[0].observed.model.regex"),
            ({"version": 1, "agents": [dict(agent, observed={"model": {"sqlite": "~/x.db", "query": "SELECT model FROM runs"}})]},
             "agents[0].observed.model.sqlite"),
            ({"version": 1, "agents": [dict(agent, observed={"model": {"file": "~/x"}})]}, "agents[0].observed.model:"),
            ({"version": 1, "agents": [dict(agent, observed={"model": {"file": "~/x", "glob": "~/y", "json": "m"}})]},
             "agents[0].observed.model:"),
            ({"version": 1, "agents": [dict(agent, observed={"when": {"value": "x"}})]}, "agents[0].observed:"),
            ({"version": 1, "choices": {"models": [1]}, "agents": []}, "choices.models[0]"),
        ]
        for policy, place in cases:
            with self.subTest(place=place, policy=str(policy)[:80]):
                with self.assertRaises(ValueError) as caught:
                    agent_models.validate_policy(policy)
                message = str(caught.exception)
                self.assertTrue(message.startswith(place), message)
                self.path.write_text(json.dumps(policy))
                result = hardware.agent_policy(str(self.home))
                if place in ("version", "agents"):  # the file's own frame: one message for the file
                    self.assertEqual((result["error"], result["revision"]), (message, hashlib.sha256(
                        self.path.read_bytes()).hexdigest()[:16]))
                    self.assertNotIn("agents", result)
                    continue
                # On the machine a wrong agent is left out and a wrong source marked, each named in problems.
                self.assertNotIn("error", result)
                if ".observed.model" in place:
                    self.assertEqual(result["agents"][0]["model"], "m")
                    self.assertEqual(result["agents"][0]["observed"]["model"], {"error": "설정 오류"})
                    self.assertEqual(result["problems"], [message])
                elif place == "agents:":
                    self.assertEqual((len(result["agents"]), result["problems"]), (16, ["agents: 앞의 16개만 읽습니다."]))
                else:
                    self.assertEqual(result["problems"], [message])
                    self.assertEqual(len(result["agents"]), 1 if place == "agents[1].id" else 0)
        mixed = {"version": 1, "agents": [
            {"id": "good", "label": "정상", "model": "m1", "observed": {"model": {"value": "m1"}}},
            {"id": "typo", "label": "오타", "model": "m2", "observed": {"model": {"file": "~/x", "regex": "(unclosed"},
                                                                   "effort": {"value": "high"}}}]}
        self.path.write_text(json.dumps(mixed))
        good, typo = hardware.agent_policy(str(self.home))["agents"]
        self.assertEqual((good["observed"]["model"], typo["model"]), ({"value": "m1"}, "m2"))
        self.assertEqual(typo["observed"], {"model": {"error": "설정 오류"}, "effort": {"value": "high"}},
                         "a wrongly written source marks only its own field")
        for text, message in (("{", "(파일): JSON 형식이 아닙니다."), (" " * (64 * 1024 + 1), "(파일): 64KB 이하여야 합니다.")):
            self.path.write_text(text)
            self.assertEqual(hardware.agent_policy(str(self.home))["error"], message)
            with self.assertRaises(ValueError):
                agent_models.load(str(self.home))
        secret = {"version": 1, "agents": [dict(agent, label="token-abc " * 20)]}
        self.path.write_text(json.dumps(secret))
        self.assertNotIn("token-abc", json.dumps(hardware.agent_policy(str(self.home))), "a message never repeats a value")

    def test_one_wrong_agent_or_source_never_hides_the_rest(self):
        good = {"id": "good", "label": "정상", "model": "m1", "observed": {"model": {"value": "m1"}}}
        rows = [good,
                {"id": "nolabel", "model": "m2"},
                {"id": "bad id", "label": "공백", "model": "m3"},
                {"id": "mixed", "label": "섞임", "model": "m4",
                 "observed": {"model": {"value": "fixture-model", "file": "~/x.json", "json": "m"}, "effort": {"value": 12},
                              "at": {"value": "1765000000"}}},
                dict(good, label="같은 id")]
        for order in (rows, list(reversed(rows))):
            with self.subTest(first=order[0].get("id")):
                self.path.write_text(json.dumps({"version": 1, "agents": order}))
                result = hardware.agent_policy(str(self.home))
                self.assertNotIn("error", result)
                by_id = {a["id"]: a for a in result["agents"]}
                self.assertEqual(sorted(by_id), ["good", "mixed"])
                self.assertEqual(by_id["good"]["observed"]["model"], {"value": "m1"})
                self.assertEqual(by_id["mixed"]["observed"], {"model": {"error": "설정 오류"}, "effort": {"error": "설정 오류"},
                                                              "at": {"value": "1765000000"}},
                                 "a source the shared check refuses is never read as a value")
                self.assertEqual(len(result["problems"]), 5)
                self.assertTrue(all(p.startswith("agents[") for p in result["problems"]), result["problems"])
                with self.assertRaises(ValueError):
                    agent_models.validate_policy({"version": 1, "agents": order})
                shown = hardware_monitor.normalize(reading(1, 2, agentPolicy=result))["agentPolicy"]
                self.assertEqual([a["id"] for a in shown["agents"]], [a["id"] for a in result["agents"]])
                self.assertEqual(shown["problems"], result["problems"])

    def test_the_two_copies_of_the_check_are_the_same(self):
        def block(module):
            text = Path(module.__file__).read_text(encoding="utf-8")
            start = text.index("# --- shared model policy check")
            return text[start:text.index("# --- end of shared model policy check ---", start)]
        self.assertEqual(block(hardware), block(agent_models))
        example = json.loads((Path(hardware.__file__).parent / "examples/agent-models-policy.json").read_text())
        policies = [example, {"version": 1, "agents": []},
                    {"version": 1, "agents": [{"id": "a", "label": "A", "model": "m", "observed": {"at": {"value": "1"}}}]},
                    {"version": 1, "agents": [{"id": "a", "label": "A", "model": "m", "surfaces": ["web"] * 17}]}, []]
        for policy in policies:
            with self.subTest(policy=str(policy)[:60]):
                outcomes = []
                for module in (hardware, agent_models):
                    try:
                        outcomes.append(module.validate_policy(policy))
                    except ValueError as exc:
                        outcomes.append(str(exc))
                self.assertEqual(outcomes[0], outcomes[1])
        self.path.write_text(json.dumps(example))
        loaded, sent = agent_models.load(str(self.home)), hardware.agent_policy(str(self.home))
        self.assertEqual((loaded["revision"], loaded["modifiedAt"]), (sent["revision"], sent["modifiedAt"]))
        self.assertEqual([{k: v for k, v in a.items() if k != "observed"} for a in loaded["policy"]["agents"]],
                         [{k: v for k, v in a.items() if k != "observed"} for a in sent["agents"]])

    def test_a_slow_or_wrong_source_never_costs_another_its_value(self):
        (self.home / "model.json").write_text(json.dumps({"model": "verified-model"}))
        (self.home / "run.log").write_text("model=m\n")
        slow_calls = []
        real = hardware.from_regex

        def slow(path, pattern, tail):
            slow_calls.append(path)
            time.sleep(0.4)
            return real(path, pattern, tail)
        regex = {"file": "~/run.log", "regex": "model=(\\w+)"}
        overflow = {"file": "~/run.log", "regex": "(a){999999999999999999999}"}
        rows = [{"id": "slow%d" % n, "label": "느림", "model": "m", "observed": {"model": regex}} for n in range(3)]
        rows.append({"id": "json", "label": "JSON", "model": "verified-model",
                     "observed": {"model": {"file": "~/model.json", "json": "model"}, "effort": {"value": "high"}}})
        rows.append({"id": "bad", "label": "잘못된 정규식", "model": "m",
                     "observed": {"model": overflow, "effort": {"file": "~/model.json", "json": "model"}}})
        for order in (rows, list(reversed(rows))):
            with self.subTest(first=order[0]["id"]), mock.patch.object(hardware, "from_regex", slow):
                result = self.write(order)
                self.assertNotIn("error", result)
                by_id = {a["id"]: a for a in result["agents"]}
                self.assertEqual(sorted(by_id), ["bad", "json", "slow0", "slow1", "slow2"])
                self.assertEqual(by_id["json"]["observed"]["model"]["value"], "verified-model",
                                 "slow sources before or after it never take its value")
                self.assertEqual({by_id["slow%d" % n]["observed"]["model"]["value"] for n in range(3)}, {"m"})
                self.assertEqual(by_id["bad"]["observed"], {"model": {"error": "설정 오류"},
                                                            "effort": {"value": "verified-model", "at": mock.ANY}})
                self.assertEqual(result["problems"], ["agents[%d].observed.model.regex: 값을 담을 그룹이 있는 정규식이 필요합니다."
                                                      % order.index(rows[-1])])
                shown = hardware_monitor.normalize(reading(1, 2, agentPolicy=result))["agentPolicy"]
                self.assertEqual(len(shown["agents"]), 5)
        self.assertEqual(len(slow_calls), 6, "the overflowing pattern is never run")
        self.assertEqual(hardware.read_source(overflow, str(self.home)), {"error": "설정 오류"},
                         "even unchecked, a pattern it cannot build marks only its field")

    def slow_reads(self, seconds, only=None):
        """read_bytes made slow (for paths ending in `only`, or all), the way a slow disk or share reads."""
        real = hardware.read_bytes

        def slow(path, limit, tail=False):
            if only is None or str(path).endswith(only):
                time.sleep(seconds)
            return real(path, limit, tail)
        return mock.patch.object(hardware, "read_bytes", slow)

    def test_pipes_between_good_sources_keep_the_machine_ready(self):
        # Review sample: three JSON pipes (a writer would answer after 7 s) between two good JSON files.
        (self.home / "good.json").write_text(json.dumps({"model": "verified-model"}))
        rows = [{"id": "front", "label": "앞", "model": "verified-model",
                 "observed": {"model": {"file": "~/good.json", "json": "model"}}}]
        for n in range(3):
            os.mkfifo(str(self.home / ("pipe%d.json" % n)))
            rows.append({"id": "pipe%d" % n, "label": "파이프", "model": "m",
                         "observed": {"model": {"file": "~/pipe%d.json" % n, "json": "model"}}})
        rows.append(dict(rows[0], id="back", label="뒤"))
        self.write(rows)
        host = {"name": "local", "label": "로컬", "local": True}
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            started = time.monotonic()
            raw = server.run_hardware(host)  # the board's own path and its 20 s limit
            elapsed = time.monotonic() - started
        self.assertLess(elapsed, 10)
        monitor = hardware_monitor.HardwareMonitor([host], lambda h: raw, clock=lambda: 1000.0, threaded=False)
        shown = monitor.snapshot(refresh=True)["hosts"][0]
        self.assertEqual(shown["status"], "ready")
        self.assertIsNotNone(shown["cpu"]["model"])
        by_id = {a["id"]: a for a in shown["agentPolicy"]["agents"]}
        self.assertEqual((by_id["front"]["observed"]["model"]["value"], by_id["back"]["observed"]["model"]["value"]),
                         ("verified-model", "verified-model"))
        self.assertEqual({by_id["pipe%d" % n]["observed"]["model"]["error"] for n in range(3)}, {"설정 오류"},
                         "a pipe is refused before it is opened")
        os.unlink(str(self.path))
        os.mkfifo(str(self.path))
        started = time.monotonic()
        self.assertEqual(hardware.agent_policy(str(self.home)), {"error": "(파일): 일반 파일이어야 합니다."})
        self.assertLess(time.monotonic() - started, 1)

    def test_many_slow_reads_keep_completed_fields_in_order_before_the_deadline(self):
        # Review sample: every read 0.55 s late across 42 fields of 14 agents (23 s in a row).
        (self.home / "run.log").write_text("model=m\n")
        (self.home / "good.json").write_text(json.dumps({"model": "verified-model", "effort": "high"}))
        rows = [{"id": "front", "label": "앞", "model": "verified-model",
                 "observed": {"model": {"file": "~/good.json", "json": "model"},
                              "effort": {"file": "~/good.json", "json": "effort"},
                              "at": {"file": "~/run.log", "regex": "model=(\\w+)"}}}]
        rows += [{"id": "a%d" % n, "label": "A", "model": "m",
                  "observed": {name: {"file": "~/run.log", "regex": "model=(\\w+)"} for name in ("model", "effort", "at")}}
                 for n in range(13)]
        self.write(rows)
        printed = []
        with self.slow_reads(0.55), mock.patch.object(hardware, "STARTED", time.monotonic()), \
                mock.patch.object(hardware.os.path, "expanduser", return_value=str(self.home)), \
                mock.patch("builtins.print", side_effect=printed.append):
            started = time.monotonic()
            hardware.main()  # the hardware first, then the observing until STARTED + 10 s
            elapsed = time.monotonic() - started
        self.assertLess(elapsed, hardware.OBSERVE_SECONDS, "the policy must not add a post-deadline wait")
        output = json.loads(printed[0])
        self.assertIsNotNone(output["cpu"]["ticks"])
        fields = [field for agent in output["agentPolicy"]["agents"] for field in agent["observed"].values()]
        self.assertEqual(len(fields), 42)
        read = [field for field in fields if "value" in field]
        self.assertGreater(len(read), 10)
        self.assertEqual(fields[:len(read)], read, "completed reads stay in order")
        self.assertEqual({field["error"] for field in fields[len(read):]}, {"시간 초과"})
        self.assertEqual(output["agentPolicy"]["agents"][0]["observed"]["model"]["value"], "verified-model")

    def test_policy_observation_already_past_deadline_keeps_hardware_and_skips_policy_thread(self):
        printed = []
        result = reading(1, 2)
        with mock.patch.object(hardware, "STARTED", time.monotonic() - hardware.OBSERVE_SECONDS - 0.01), \
                mock.patch.object(hardware, "macos", return_value=result), \
                mock.patch.object(hardware, "agent_policy") as observe, \
                mock.patch("builtins.print", side_effect=printed.append):
            hardware.main()
        observe.assert_not_called()
        output = json.loads(printed[0])
        self.assertEqual(output["cpu"]["ticks"], {"busy": 1, "total": 2})
        self.assertEqual(output["agentPolicy"], {"error": "시간 초과"})

    def test_one_slow_source_costs_only_its_own_field(self):
        (self.home / "slow.json").write_text(json.dumps({"model": "late"}))
        (self.home / "good.json").write_text(json.dumps({"model": "verified-model"}))
        slow = {"id": "slow", "label": "느림", "model": "m", "observed": {"model": {"file": "~/slow.json", "json": "model"}}}
        good = [{"id": "g%d" % n, "label": "정상", "model": "verified-model",
                 "observed": {"model": {"file": "~/good.json", "json": "model"}}} for n in range(2)]
        for order in ([slow] + good, good + [slow], [good[0], slow, good[1]]):
            with self.subTest(slow_at=order.index(slow)), self.slow_reads(3, only="slow.json"):
                self.write(order)
                started = time.monotonic()
                result = hardware.agent_policy(str(self.home))
                self.assertLess(time.monotonic() - started, hardware.SOURCE_SECONDS + 1)
                by_id = {a["id"]: a["observed"]["model"] for a in result["agents"]}
                self.assertEqual(by_id, {"slow": {"error": "시간 초과"}, "g0": {"value": "verified-model", "at": mock.ANY},
                                         "g1": {"value": "verified-model", "at": mock.ANY}})

    def test_a_reader_still_blocked_never_holds_the_exit(self):
        self.write([{"id": "stuck", "label": "멈춤", "model": "m", "observed": {"model": {"file": "~/x.json", "json": "m"}}}])
        (self.home / "x.json").write_text("{}")
        # hardware.py run as a script, with one file whose reading blocks for a minute.
        code = ("import builtins, runpy, time\nreal = builtins.open\n"
                "def slow(name, *args, **kwargs):\n"
                "    if str(name).endswith('x.json'):\n        time.sleep(60)\n"
                "    return real(name, *args, **kwargs)\n"
                "builtins.open = slow\nrunpy.run_path(%r, run_name='__main__')") % hardware.__file__
        started = time.monotonic()
        done = subprocess.run([sys.executable, "-c", code], capture_output=True, timeout=30,
                              env=dict(os.environ, HOME=str(self.home)))
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(done.returncode, 0)
        output = json.loads(done.stdout)
        self.assertEqual(output["agentPolicy"]["agents"][0]["observed"]["model"], {"error": "시간 초과"})
        self.assertIn("cpu", output)

    def test_a_slow_policy_file_never_costs_the_machine_its_reading(self):
        # Review sample: only the policy file's os.stat, or only its open, takes 21 s (the board waits 20).
        (self.home / "good.json").write_text(json.dumps({"model": "verified-model"}))
        self.write([{"id": "a", "label": "A", "model": "verified-model",
                     "observed": {"model": {"file": "~/good.json", "json": "model"}}}])
        template = ("import builtins, os, runpy, time\nreal = %s\n"
                    "def slow(name, *args, **kwargs):\n"
                    "    if str(name).endswith('policy.json'):\n        time.sleep(21)\n"
                    "    return real(name, *args, **kwargs)\n"
                    "%s = slow\nrunpy.run_path(%r, run_name='__main__')")
        runs = {}
        started = time.monotonic()
        for target in ("os.stat", "builtins.open"):
            runs[target] = subprocess.Popen([sys.executable, "-c", template % (target, target, hardware.__file__)],
                                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                            env=dict(os.environ, HOME=str(self.home)))
        for target, run in runs.items():
            with self.subTest(slow=target):
                stdout, _ = run.communicate(timeout=30)
                elapsed = time.monotonic() - started
                self.assertLess(elapsed, 15, "well inside the board's 20 s")
                self.assertEqual(run.returncode, 0)
                raw = json.loads(stdout)
                monitor = hardware_monitor.HardwareMonitor([{"name": "m", "label": "M"}], lambda host: raw,
                                                           clock=lambda: 1000.0, threaded=False)
                shown = monitor.snapshot(refresh=True)["hosts"][0]
                self.assertEqual(shown["status"], "ready")
                self.assertIsNotNone(shown["cpu"]["model"])
                self.assertIsNotNone(shown["memory"])
                self.assertEqual((shown["agentPolicy"]["error"], shown["agentPolicy"]["agents"]), ("시간 초과", []),
                                 "only the agents part is marked")

    def test_text_that_is_not_utf8_never_reaches_the_page(self):
        (self.home / "odd.json").write_text('{"m": "model-\\ud800x"}')
        value = self.observed({"file": "~/odd.json", "json": "m"})["value"]
        value.encode("utf-8")
        self.assertEqual(value, "model-?x")
        self.path.write_text('{"version": 1, "agents": [{"id": "a", "label": "\\udc80", "model": "m"},'
                             ' {"id": "b", "label": "B", "model": "m"}]}')
        result = hardware.agent_policy(str(self.home))
        self.assertEqual([a["id"] for a in result["agents"]], ["b"])
        self.assertEqual(result["problems"], ["agents[0].label: 1~120자 문자열이 필요합니다."])
        raw = {"revision": "0123456789abcdef", "agents": [{"id": "a", "label": "\udc80x", "model": "m\ud800",
                                                           "observed": {"model": {"value": "\ud800"}}}],
               "problems": ["\ud800"]}
        shown = hardware_monitor.normalize(reading(1, 2, agentPolicy=raw))
        json.dumps(shown, ensure_ascii=False).encode("utf-8")

    def test_a_failure_outside_the_policy_keeps_the_hardware_reading(self):
        with mock.patch.object(hardware, "STARTED", time.monotonic()), \
                mock.patch.object(hardware, "macos", return_value=reading(1, 2)), \
                mock.patch.object(hardware, "windows", return_value=reading(1, 2)), \
                mock.patch.object(hardware, "agent_policy", side_effect=RuntimeError), \
                mock.patch("builtins.print") as printed:
            hardware.main()
        output = json.loads(printed.call_args.args[0])
        self.assertEqual((output["system"], output["agentPolicy"]), ("macos", {"error": "(파일): 읽지 못했습니다."}))

    def test_the_board_checks_the_policy_and_flags_a_model_other_than_the_set_one(self):
        def agent(agent_id, model, observed, fallback=None, **extra):
            row = {"id": agent_id, "label": agent_id.upper(), "model": model, "observed": {"model": observed, **extra}}
            return dict(row, fallback={"model": fallback, "effort": None}) if fallback else row
        raw = {"revision": "0123456789abcdef", "modifiedAt": 1765000000, "version": 1,
               "choices": {"models": ["a", "a", 3], "efforts": "bad"},
               "agents": [
                   agent("same", "Model-A", {"value": " model-a", "at": 1765000000}),
                   agent("differs", "model-a", {"value": "model-b", "at": "2026-12-01T00:00:00Z"}),
                   agent("fallback", "model-a", {"value": "model-f"}, fallback="model-f"),
                   agent("unread", "model-a", {"error": "secret text here"}),
                   agent("stamped", "m", {"value": "m", "at": 1}, at={"value": "1765000000123"}),
                   agent("odd", "m", {"value": "m", "at": 10 ** 400}, at={"value": "0001-01-01T00:00:00"}),
                   agent("same", "dup", {"value": "dup"}),
                   {"id": "", "label": "x", "model": "m"}, {"id": "nomodel", "label": "x"}, "row",
                   {"id": "x" * 80, "label": "long", "model": "m"}, {"id": "bad id", "label": "space", "model": "m"},
                   {"id": "surf", "label": "S", "model": "m", "surfaces": ["web", "Bad", 3, "web"], "observed": "bad"}]}
        policy = hardware_monitor.normalize(reading(1, 2, agentPolicy=raw))["agentPolicy"]
        self.assertEqual((policy["revision"], policy["modifiedAt"], policy["error"]), ("0123456789abcdef", 1765000000, None))
        self.assertEqual(policy["choices"], {"models": ["a"], "efforts": []})
        by_id = {a["id"]: a for a in policy["agents"]}
        self.assertEqual(list(by_id), ["same", "differs", "fallback", "unread", "stamped", "odd", "surf"])
        self.assertEqual([by_id[k]["mismatch"] for k in by_id], [False, True, True, False, False, False, False],
                         "a fallback run differs from the set model too")
        self.assertEqual([by_id[k]["usingFallback"] for k in by_id], [False, False, True, False, False, False, False])
        self.assertEqual(by_id["same"]["observedAt"], 1765000000)
        self.assertEqual(by_id["differs"]["observedAt"], 1796083200)
        self.assertIsNone(by_id["unread"]["observedAt"])
        self.assertEqual(by_id["unread"]["observed"]["model"], {"error": "읽지 못함"}, "only fixed messages")
        self.assertEqual(by_id["stamped"]["observedAt"], 1765000000, "the agent's own time, in milliseconds")
        self.assertIsNone(by_id["odd"]["observedAt"], "a strange time is no time")
        self.assertEqual(by_id["surf"]["surfaces"], ["web"])
        self.assertEqual(by_id["surf"]["observed"], {"model": None, "effort": None, "at": None})
        for strange in ("0001-01-01T00:00:00", "0001-01-01T00:00:00+00:00", 10 ** 400, float("nan"), "어제", -5):
            with self.subTest(strange=strange):
                self.assertIsNone(hardware_monitor._timestamp(strange))
        broken = hardware_monitor.normalize(reading(1, 2, agentPolicy={"revision": "nothex", "error": "agents[0].id: x"}))
        self.assertEqual(broken["agentPolicy"], {"revision": None, "modifiedAt": None, "error": "agents[0].id: x",
                                                 "choices": None, "agents": [], "problems": []})
        self.assertEqual(broken["memory"]["total"], 16 * 2 ** 30)
        monitor = hardware_monitor.HardwareMonitor([{"name": "m", "label": "M"}], lambda host: reading(1, 2, agentPolicy=raw),
                                                   clock=lambda: 1000.0, threaded=False)
        self.assertEqual(monitor.snapshot(refresh=True)["hosts"][0]["agentPolicy"], policy)

    def test_the_example_is_a_valid_policy(self):
        example = json.loads((Path(hardware.__file__).parent / "examples/agent-models-policy.json").read_text())
        checked = agent_models.validate_policy(example)
        self.assertGreaterEqual(len(checked["agents"]), 2)


class HostsTest(unittest.TestCase):
    def load(self, rows):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "hosts.json"
            path.write_text(json.dumps(rows))
            return server.load_hosts(path)

    def test_a_monitoring_only_machine_is_marked_and_never_the_only_or_local_one(self):
        local = {"name": "board", "label": "보드", "local": True}
        watched = {"name": "office", "label": "사무실", "ssh": "office", "monitorOnly": True}
        hosts = self.load([local, watched])
        self.assertNotIn("monitorOnly", hosts[0])
        self.assertTrue(hosts[1]["monitorOnly"])
        for rows in ([watched], [local, {**watched, "monitorOnly": "yes"}], [{**local, "monitorOnly": True}, watched]):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                self.load(rows)

    def test_a_remote_reading_sends_only_the_helper_over_ssh(self):
        host = {"name": "office", "label": "사무실", "local": False, "ssh": "office", "python": "/usr/bin/python3"}
        done = subprocess.CompletedProcess([], 0, stdout=json.dumps(reading(1, 2)).encode())
        with mock.patch.object(server.subprocess, "run", return_value=done) as run:
            self.assertEqual(server.run_hardware(host)["system"], "macos")
        self.assertEqual(run.call_args.kwargs["input"], server.HARDWARE.read_bytes())
        self.assertEqual(run.call_args.args[0][:2], ["ssh", "-o"])
        for code, kind in ((255, RuntimeError), (1, RuntimeError)):
            with mock.patch.object(server.subprocess, "run", return_value=subprocess.CompletedProcess([], code, stdout=b"")), \
                    self.assertRaises(kind):
                server.run_hardware(host)
        with mock.patch.object(server.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout=b'{"error":"X"}')), \
                self.assertRaises(ValueError):
            server.run_hardware(host)

    def test_policy_edit_uses_the_configured_mac_and_windows_ssh_command(self):
        import shlex
        edit = {"revision": "0" * 16, "agentId": "a", "model": '새 "모델" $ &', "effort": "high"}
        for platform, python in (("macos", "/opt/python bin/python3"), ("windows", r"C:\Program Files\Python\python.exe")):
            host = {"name": "fixture", "local": False, "ssh": "ssh-fixture", "python": python, "platform": platform}
            result = {"status": 409, "agentPolicy": None}
            done = subprocess.CompletedProcess([], 0, stdout=json.dumps(result).encode())
            with self.subTest(platform=platform), mock.patch.object(server.subprocess, "run", return_value=done) as run:
                self.assertEqual(server.run_hardware(host, timeout=16, policy_edit=edit), result)
                command = run.call_args.args[0]
                self.assertEqual((command[0], command[-2]), ("ssh", "ssh-fixture"))
                self.assertEqual(run.call_args.kwargs["input"], server.HARDWARE.read_bytes())
                self.assertEqual(run.call_args.kwargs["timeout"], 16)
                if platform == "windows":
                    remote = base64.b64decode(command[-1].split()[-1]).decode("utf-16le")
                    self.assertIn(f"& '{python}' '-I' '-' 'edit-agent-policy' ", remote)
                    argument = remote.split("'")[-2]
                else:
                    remote = shlex.split(command[-1])
                    self.assertEqual(remote[1:5], [python, "-I", "-", "edit-agent-policy"])
                    argument = remote[-1]
                self.assertEqual(json.loads(base64.b64decode(argument)), edit)
        with mock.patch.object(server.subprocess, "run", side_effect=subprocess.TimeoutExpired([], 16)):
            self.assertEqual(server.run_hardware(host, timeout=16, policy_edit=edit), {"status": 504})

    def test_the_settings_section_is_opt_in_and_bounded(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            folder = home / ".config/sessionholic"
            folder.mkdir(parents=True, mode=0o700)
            path = folder / "config.json"

            def load(section):
                path.write_text(json.dumps({"version": 2, "profiles": [], "environments": {}, "projects": [],
                                            **({"hardware": section} if section is not None else {})}))
                path.chmod(0o600)
                return settings.load(home)["hardware"]
            self.assertIsNone(load(None))
            self.assertEqual(load({}), {"intervalSeconds": 30, "manualIntervalSeconds": 10})
            for bad in ({"intervalSeconds": 10}, {"manualIntervalSeconds": 1}, {"other": 1}):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    load(bad)


class RouteTest(unittest.TestCase):
    TOKEN = "fixture-hardware-token"

    def serve(self, hardware):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        board = server.Board([{"name": "local", "label": "로컬", "local": True}], 60,
                             runner=lambda host, args, timeout: {"codex": [], "claude": [], "errors": []})
        httpd = server.make_server("127.0.0.1", 0, board, self.TOKEN, state_dir=temp.name, push=False, hardware=hardware)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        return httpd.server_address[1]

    def request(self, port, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        connection.request(method, path, body, {"Authorization": "Bearer " + self.TOKEN, **(headers or {})})
        response = connection.getresponse()
        data = response.read()
        connection.close()
        return response.status, data

    def test_routes_exist_only_with_a_monitor_and_need_a_login(self):
        self.assertEqual(self.request(self.serve(None), "GET", "/api/hardware")[0], 404)
        monitor = mock.Mock()
        monitor.snapshot.return_value = {"available": True, "refreshing": False, "hosts": []}
        port = self.serve(monitor)
        status, data = self.request(port, "GET", "/api/hardware")
        self.assertEqual((status, json.loads(data)["available"]), (200, True))
        self.assertEqual(monitor.snapshot.call_args.kwargs, {"refresh": True})
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        connection.request("GET", "/api/hardware")
        self.assertEqual(connection.getresponse().status, 401)
        connection.close()

    def test_edit_route_protects_the_write_and_reloads_the_committed_or_conflicting_policy(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(agent_models.policy_path(folder))
            path.parent.mkdir(parents=True)
            original = {"version": 1, "choices": {"models": ["old", "새 모델"], "efforts": ["medium", "high"]},
                        "agents": [{"id": "a", "label": "A", "model": "old", "effort": "medium",
                                    "observed": {"model": {"value": "old"}}},
                                   {"id": "b", "label": "B", "model": "old"}]}
            before = json.dumps(original).encode()
            path.write_bytes(before)
            host = {"name": "local", "local": True}
            monitor = hardware_monitor.HardwareMonitor([host], lambda _: reading(1, 2, agentPolicy=hardware.agent_policy(folder)),
                threaded=False, editor=lambda host, data: server.run_hardware(host, timeout=16, policy_edit=data))
            port = self.serve(monitor)
            endpoint = "/api/hardware/agent-policy"
            login_status, login = self.request(port, "POST", "/login", json.dumps({"token": self.TOKEN}),
                                               {"Content-Type": "application/json"})
            self.assertEqual(login_status, 200)
            revision = json.loads(self.request(port, "GET", "/api/hardware")[1])["hosts"][0]["agentPolicy"]["revision"]
            request = {"host": "local", "revision": revision, "agentId": "a", "model": "새 모델", "effort": "high"}
            headers = {"Content-Type": "application/json", "X-CSRF-Token": json.loads(login)["csrfToken"]}

            def edit(fields=None, overrides=None):
                status, reply = self.request(port, "POST", endpoint, json.dumps({**request, **(fields or {})}),
                                             {**headers, **(overrides or {})})
                return status, json.loads(reply)

            for changed, overrides, expected in (
                    ({}, {"Authorization": ""}, 401), ({}, {"X-CSRF-Token": "wrong"}, 403),
                    ({}, {"Origin": "https://wrong.test"}, 403), ({"model": "outside"}, {}, 400),
                    ({"host": "unlisted"}, {}, 400), ({"revision": "0" * 16}, {}, 409)):
                with self.subTest(changed=changed, status=expected), mock.patch.dict(os.environ, {"HOME": folder}):
                    self.assertEqual(edit(changed, overrides)[0], expected)
                    self.assertEqual(path.read_bytes(), before)
            with mock.patch.dict(os.environ, {"HOME": folder}):
                status, saved = edit()
                self.assertEqual(status, 200)
                self.assertEqual(saved["revision"], agent_models.policy_revision(path.read_bytes()))
                self.assertEqual(saved["agentPolicy"]["agents"][0]["observed"]["model"]["value"], "old")
                current = json.loads(path.read_bytes())
                original["agents"][0].update(model="새 모델", effort="high")
                self.assertEqual(current, original)
                self.assertEqual([p.read_bytes() for p in path.parent.glob("policy.json.bak-*")], [before])
                self.assertEqual(edit()[0], 409)
            data = json.loads(self.request(port, "GET", "/api/hardware")[1])
            self.assertEqual(data["hosts"][0]["agentPolicy"]["revision"], saved["revision"])


def setUpModule():
    # A board under test never reads this user's bot sources (nor, through them, a bot ledger).
    import shutil
    folder = tempfile.mkdtemp(prefix="sh-config-")
    patcher = mock.patch.object(server, "CONFIG_DIR", Path(folder))
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)
    unittest.addModuleCleanup(shutil.rmtree, folder, True)


if __name__ == "__main__":
    unittest.main()
