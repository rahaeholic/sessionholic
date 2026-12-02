from pathlib import Path
import datetime
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import launcher_programs as lp  # noqa: E402

LAUNCHER = ["/bin/zsh", "-lic", "zz"]
FIRST, SECOND = "a" * 32, "b" * 32


def started(text):
    return int(time.mktime(time.strptime(text, lp.LSTART)))


PS = """  501   501     1 Mon Oct 12 15:16:50 2026     /usr/sbin/sshd
  501 57597   501 Mon Oct 12 15:16:52 2026     /bin/zsh -lic zz
  501 57608 57597 Mon Oct 12 15:16:59 2026     /bin/zsh -c _zz_run
  501 57623 57608 Mon Oct 12 15:17:00 2026     /Users/example/.local/bin/claude agents --dangerously-skip-permissions --cwd /Users/example/My Project --mcp-config /x.json
  501 57635 57623 Mon Oct 12 15:17:00 2026     /Users/example/.local/bin/claude daemon run --origin transient
  501 67233   501 Mon Oct 12 17:14:22 2026     /bin/zsh -lic zz
  501 67255 67233 Mon Oct 12 17:14:29 2026     node /opt/homebrew/bin/codex --cd /Users/example/other
  501 67260 67255 Mon Oct 12 17:14:29 2026     /opt/homebrew/lib/node_modules/@openai/codex/vendor/codex --cd /Users/example/other
  501 70000   501 Mon Oct 12 17:30:00 2026     /bin/zsh -lic zz
  501 70001   501 Mon Oct 12 17:30:02 2026     /bin/zsh -lic zz
  502 80000     1 Mon Oct 12 18:00:00 2026     /bin/zsh -lic zz
  502 80001 80000 Mon Oct 12 18:00:01 2026     claude agents --cwd /Users/other/secret
  501 90000   501 Mon Oct 12 19:00:00 2026     /bin/zsh /Users/example/bin/zz-launcher
  501 90001 90000 Mon Oct 12 19:00:03 2026     claude
not a process line
"""


class TableTest(unittest.TestCase):
    def test_session_pane_requires_the_exact_session_and_a_live_pane(self):
        name = "sh-0123456789abcdef"
        command = ["/fixture/tmux"]
        valid = name + " %7 52 0 /dev/ttys007 0\n"
        split = valid + name + " %8 53 0 /dev/ttys007 0\n"
        for code, output, pane_id, expected in (
            (0, valid, None, ("%7", 52, "/dev/ttys007", "0")),
            (0, split, "%7", ("%7", 52, "/dev/ttys007", "0")),
            (0, split, "%8", ("%8", 53, "/dev/ttys007", "0")),
            (0, split, "%9", None),
            (0, "sh-1123456789abcdef %7 52 0 /dev/ttys007 0\n", "%7", None),
            (0, split, None, None),
            (0, name + " %7 x 0 /dev/ttys007 0\n", None, None),
            (0, name + " invalid 52 0 /dev/ttys007 0\n", None, None),
            (0, name + " %7 52 1 /dev/ttys007 0\n", "%7", None),
            (0, "", None, None),
            (1, valid, None, None),
        ):
            with self.subTest(code=code, output=output, pane_id=pane_id), patch.object(lp.subprocess, "run",
                    return_value=subprocess.CompletedProcess([], code, output)) as run:
                self.assertEqual(lp.session_pane(command, name, pane_id), expected)
                self.assertEqual(run.call_args.args[0],
                                 command + ["list-panes", "-s", "-t", "=" + name + ":",
                                            "-F", "#{session_name} #{pane_id} #{pane_pid} #{pane_dead} #{pane_tty} #{synchronize-panes}"])

    def test_ps_rows_are_parsed_in_the_c_locale_and_bad_lines_are_skipped(self):
        commands = []
        rows = lp.table(lambda command: commands.append(command) or PS, uid=501)
        self.assertEqual(commands, [[lp.PS, "-axww", "-o", "uid=,pid=,ppid=,lstart=,command="]])
        self.assertEqual(len(rows), 12, "another user's processes are never read")
        self.assertEqual(rows[1], (57597, 501, started("Mon Oct 12 15:16:52 2026"), "/bin/zsh -lic zz"))


class ExactCodexTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="sh-link-evidence-")
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.native = {"agent": "codex", "home": ".codex-work", "cwd": "/work/project",
                       "id": "019a0000-0000-7000-8000-000000000001"}

    def rollout(self, identifier=None, source="vscode", key=".codex-work"):
        identifier = identifier or self.native["id"]
        path = self.home / key / "sessions/2026/10/21" / ("rollout-now-" + identifier + ".jsonl")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"type": "session_meta", "payload": {
            "id": identifier, "cwd": self.native["cwd"], "source": source}}) + "\n")
        return path

    def read(self, files):
        output = "p20\n" + "".join("f%d\na%s\nn%s\n" % (i, access, path)
                                     for i, (access, path) in enumerate(files))
        with patch.object(lp.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, output)):
            return lp.writable_codex_source({20}, home=self.home)

    def test_a_tui_opened_with_resume_names_its_thread_and_its_saved_rollout_is_exact_evidence(self):
        identifier = self.native["id"]
        self.assertEqual(lp.program_of("/opt/homebrew/bin/codex resume %s --sandbox x --cd /w" % identifier)["sessionId"], identifier)
        self.assertEqual(lp.program_of("codex -m gpt-x resume %s" % identifier)["sessionId"], identifier)
        for command in ("codex resume --last", "codex resume not-a-uuid", "codex --cd /w", "codex exec resume %s" % identifier.upper()):
            self.assertNotIn("sessionId", lp.program_of(command), command)
        opened = int(datetime.datetime(2026, 10, 21, 12, 0).timestamp())
        self.rollout()
        self.assertEqual(lp.resumed_codex_source(identifier, opened, home=self.home), self.native)
        self.assertIsNone(lp.resumed_codex_source(identifier, opened + 5 * 86400, home=self.home), "only around the day it opened")
        self.assertIsNone(lp.resumed_codex_source("bad", opened, home=self.home))
        # The board's describe turns it into exact evidence for the terminal.
        terminal = {"id": FIRST, "createdAt": opened}
        seen = {FIRST: {"program": "codex", "cwd": None, "sessionId": identifier, "pid": 31}}
        with patch("launch.new_session", return_value={"argv": LAUNCHER}), patch.object(lp, "table", return_value=[]), \
                patch.object(lp, "describe", return_value=seen), patch.object(lp, "held_program", return_value=None), \
                patch.object(lp, "resumed_codex_source", wraps=lambda sid, at: lp.rollout_source(
                    self.home / ".codex-work/sessions/2026/10/21" / ("rollout-now-" + sid + ".jsonl"), self.home)):
            reply = lp.launcher_programs({"terminals": [terminal]})["terminals"][FIRST]
        self.assertEqual(reply, {"program": "codex", "pid": 31, "cwd": "/work/project", "nativeSource": self.native})
        # The same id saved in two homes is no evidence.
        self.rollout(key=".codex-other")
        self.assertIsNone(lp.resumed_codex_source(identifier, opened, home=self.home))

    def test_writable_original_is_unique_even_when_subagent_and_read_only_records_are_open(self):
        root = self.rollout()
        child = self.rollout("019a0000-0000-7000-8000-000000000002", {"subagent": {"thread_spawn": {}}})
        other = self.rollout("019a0000-0000-7000-8000-000000000003")
        self.assertEqual(self.read([("u", child), ("r", other), ("u", root), ("w", root)]), self.native)
        self.assertIsNone(self.read([("u", root), ("u", other)]), "two original writers prove no single conversation")

    def test_invalid_paths_metadata_and_failed_reads_never_confirm_a_link(self):
        original = self.rollout()
        original.unlink()
        target = self.rollout(key="other")
        original.symlink_to(target)
        self.assertIsNone(self.read([("u", original), ("u", target)]))
        original.unlink()
        for source in ("exec", {"subagent": {}}, None):
            self.assertIsNone(self.read([("u", self.rollout(source=source))]))
        wrong = self.rollout()
        wrong.write_text(json.dumps({"type": "session_meta", "payload": {
            **self.native, "id": "019a0000-0000-7000-8000-000000000009", "source": "cli"}}))
        self.assertIsNone(self.read([("u", wrong)]))
        wrong.write_text("x" * 65537)
        self.assertIsNone(self.read([("u", wrong)]))

    def test_hold_pane_owns_the_cli_and_embedded_server_without_following_tools_or_daemon(self):
        rows = [(10, 1, 1, "zsh"), (20, 10, 2, "node /bin/codex"),
                (21, 20, 2, "/vendor/codex"), (22, 21, 2, "/vendor/codex app-server"),
                (23, 21, 2, "/vendor/codex app-server daemon"), (30, 21, 3, "bash -c tool"),
                (31, 30, 3, "/vendor/codex"), (40, 1, 2, "/vendor/codex")]
        done = subprocess.CompletedProcess([], 0, "sh-0123456789abcdef %7 10 0 /dev/ttys007 0\n")
        with patch("collector.which", return_value="/fixture/tmux"), patch.object(lp.subprocess, "run", return_value=done) as run, \
                patch.object(lp, "writable_codex_source", return_value=self.native) as read:
            self.assertEqual(lp.held_program("sh-0123456789abcdef", rows),
                             {"program": "codex", "pid": 20, "cwd": "/work/project", "nativeSource": self.native})
            read.assert_called_once_with({20, 21, 22})
            self.assertIn("list-panes", run.call_args.args[0])
            run.return_value = subprocess.CompletedProcess([], 0, "sh-0123456789abcdef %7 10 0 /dev/ttys007 0\nsh-0123456789abcdef %8 40 0 /dev/ttys008 0\n")
            self.assertIsNone(lp.held_program("sh-0123456789abcdef", rows))
            run.side_effect = subprocess.TimeoutExpired("tmux", 3)
            self.assertIsNone(lp.held_program("sh-0123456789abcdef", rows))
            self.assertIsNone(lp.held_program("../other", rows))

    def test_an_ssh_destination_is_named_by_the_board_host_its_alias_reaches_here(self):
        machines = {"bk": "pc.example.ts.net", "beaulink": "pc.example.ts.net", "air15": "air15", "elsewhere": "elsewhere"}
        hosts = {"beaulink": "beaulink", "air15": "air15", "local": None}
        self.assertEqual(lp.ssh_board_host("bk", hosts, machines.get), "beaulink")
        self.assertEqual(lp.ssh_board_host("beaulink", hosts, lambda alias: self.fail("asked")), "beaulink")
        self.assertIsNone(lp.ssh_board_host("elsewhere", hosts, machines.get))
        self.assertIsNone(lp.ssh_board_host("bk", None, machines.get))
        # Never handed to ssh as an option.
        with patch("subprocess.run") as run:
            self.assertIsNone(lp.ssh_hostname("-oProxyCommand=x"))
            self.assertIsNone(lp.ssh_hostname("-v"))
            run.assert_not_called()
        with patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, "user r\nhostname PC.Example.ts.net\n", "")) as run:
            self.assertEqual(lp.ssh_hostname("bk"), "pc.example.ts.net")
            self.assertEqual(run.call_args[0][0], ["ssh", "-G", "bk"])
        # The reply names the board host, or nothing when no board host is that machine.
        terminal = {"id": FIRST, "createdAt": 1}
        seen = {FIRST: {"program": "ssh", "cwd": None, "sshHost": "bk", "pid": 12}}
        with patch("launch.new_session", return_value={"argv": LAUNCHER}), patch.object(lp, "table", return_value=[]), \
                patch.object(lp, "describe", side_effect=lambda *a: {k: dict(v) for k, v in seen.items()}), \
                patch.object(lp, "held_program", return_value=None), patch.object(lp, "ssh_hostname", side_effect=machines.get), \
                patch("subprocess.run", side_effect=AssertionError("this host's real ssh settings were read")):
            reply = lp.launcher_programs({"terminals": [terminal], "sshHosts": {"beaulink": "beaulink"}})
            self.assertEqual(reply["terminals"][FIRST]["sshHost"], "beaulink")
            reply = lp.launcher_programs({"terminals": [terminal], "sshHosts": {"air15": "air15"}})
            self.assertNotIn("sshHost", reply["terminals"][FIRST])

    def test_exact_hold_evidence_overrides_only_the_program_time_description(self):
        terminal = {"id": FIRST, "createdAt": 1, "holdName": "sh-0123456789abcdef"}
        evidence = {"program": "codex", "pid": 20, "cwd": "/work/project", "nativeSource": self.native}
        with patch("launch.new_session", return_value={"argv": LAUNCHER}), \
                patch.object(lp, "table", return_value=[]), patch.object(lp, "held_program", return_value=evidence):
            self.assertEqual(lp.launcher_programs({"terminals": [terminal]})["terminals"][FIRST], evidence)


class ProgramTest(unittest.TestCase):
    def test_the_paired_launcher_itself_can_be_the_program(self):
        terminal = {"id": FIRST, "createdAt": 1000}
        for command, program in (("/opt/example/codex", "codex"),
                                 ("node /opt/example/codex", "codex"),
                                 ("/opt/example/claude", "claude"),
                                 ("/usr/bin/ssh pc", "ssh")):
            with self.subTest(command=command):
                args = command.split()
                launcher = args[1:] if args[0] == "node" else args
                rows = [(20, 1, 1001, command)]
                result = lp.describe([terminal], launcher, rows)[FIRST]
                self.assertEqual((result["program"], result.get("pid")), (program, 20))
                self.assertEqual(result.get("sshHost"), "pc" if program == "ssh" else None)

    def test_agent_clis_are_named_and_claude_helpers_are_not(self):
        cases = {
            "/Users/example/.local/bin/claude agents --cwd /Users/example/project": {"program": "claude-agents", "cwd": "/Users/example/project"},
            "/Users/example/.local/bin/claude agents --cwd=relative": {"program": "claude-agents", "cwd": None},
            "claude": {"program": "claude", "cwd": None},
            "/x/claude daemon run": None, "claude bg-pty-host --bg-pty-host x": None, "claude bg-spare": None,
            "node /opt/homebrew/bin/codex resume 019a": {"program": "codex", "cwd": None},
            "/opt/homebrew/bin/codex app-server --listen unix://": None,
            "/bin/zsh -lic zz": None, "": None,
        }
        for command, expected in cases.items():
            with self.subTest(command=command):
                self.assertEqual(lp.program_of(command), expected)

    def test_each_terminal_names_its_own_launcher_and_the_first_cli_below_it(self):
        rows = lp.table(lambda command: PS, uid=501)
        terminals = [{"id": FIRST, "createdAt": started("Mon Oct 12 15:16:51 2026")},
                     {"id": SECOND, "createdAt": started("Mon Oct 12 17:14:21 2026")},
                     {"id": "c" * 32, "createdAt": started("Mon Oct 12 17:30:00 2026")},
                     {"id": "d" * 32, "createdAt": started("Mon Oct 12 09:00:00 2026")},
                     {"id": "f" * 32, "createdAt": started("Mon Oct 12 18:00:00 2026")},
                     {"id": "../x", "createdAt": 1}, {"id": "e" * 32, "createdAt": "soon"}]
        result = lp.describe(terminals, LAUNCHER, rows)
        self.assertEqual(result[FIRST], {"program": "claude-agents", "cwd": "/Users/example/My Project", "pid": 57623})
        self.assertEqual(result[SECOND], {"program": "codex", "cwd": None, "pid": 67255})
        # Two launchers in the same window, or none: no guess.
        self.assertEqual(result["c" * 32], {"program": None})
        self.assertEqual(result["d" * 32], {"program": None})
        self.assertEqual(result["f" * 32], {"program": None}, "another user's launcher never names this terminal")
        self.assertEqual(set(result), {FIRST, SECOND, "c" * 32, "d" * 32, "f" * 32})
        # Only behind an interpreter: another command ending in the launcher path never matches.
        other = lp.describe([{"id": "a" * 32, "createdAt": started("Mon Oct 12 19:00:00 2026")}], ["bin/zz-launcher"],
                            [(1, 0, started("Mon Oct 12 19:00:00 2026"), "vim /Users/example/bin/zz-launcher"),
                             (2, 1, started("Mon Oct 12 19:00:01 2026"), "claude")])
        self.assertEqual(other["a" * 32], {"program": None})
        self.assertEqual(lp.program_of("claude agents --cwd /Users/example/p -- extra"), {"program": "claude-agents", "cwd": "/Users/example/p"})
        # A script launcher appears behind its interpreter.
        script = lp.describe([{"id": "a" * 32, "createdAt": started("Mon Oct 12 19:00:00 2026")}], ["/Users/example/bin/zz-launcher"], rows)
        self.assertEqual(script["a" * 32], {"program": "claude", "cwd": None, "pid": 90001})

    def test_terminals_opened_close_together_never_share_a_launcher(self):
        opened = started("Mon Oct 12 15:16:51 2026")
        first, second = {"id": FIRST, "createdAt": opened}, {"id": SECOND, "createdAt": opened + 10}
        launcher = lambda pid, after: (pid, 1, opened + after, "/bin/zsh -lic zz")
        program = lambda pid, parent, after: (pid, parent, opened + after, "claude")
        # Each launcher started after its own terminal: both are named, though the windows overlap.
        rows = [launcher(10, 1), program(11, 10, 2), launcher(20, 11), program(21, 20, 12)]
        self.assertEqual(lp.describe([first, second], LAUNCHER, rows),
                         {FIRST: {"program": "claude", "cwd": None, "pid": 11}, SECOND: {"program": "claude", "cwd": None, "pid": 21}})
        # A launcher slow to start (SSH) still belongs to the terminal opened first.
        late = [launcher(10, 8), program(11, 10, 9), launcher(20, 16), program(21, 20, 17)]
        self.assertEqual(lp.describe([first, second], LAUNCHER, late),
                         {FIRST: {"program": "claude", "cwd": None, "pid": 11}, SECOND: {"program": "claude", "cwd": None, "pid": 21}})
        # Two launchers that started in the other order (SSH delays) pair up two ways: neither is named.
        swapped = [launcher(10, 10), program(11, 10, 11), launcher(20, 6), program(21, 20, 7)]
        self.assertEqual(lp.describe([first, {**second, "createdAt": opened + 5}], LAUNCHER, swapped),
                         {FIRST: {"program": None}, SECOND: {"program": None}})
        # The first one's launcher is gone: the one left could be either's, so it names neither.
        self.assertEqual(lp.describe([first, second], LAUNCHER, rows[2:]),
                         {FIRST: {"program": None}, SECOND: {"program": None}})
        # A launcher only one terminal could have opened still names it.
        self.assertEqual(lp.describe([first, {**second, "createdAt": opened + 30}], LAUNCHER,
                                     [launcher(20, 31), program(21, 20, 32)]),
                         {FIRST: {"program": None}, SECOND: {"program": "claude", "cwd": None, "pid": 21}})
        # Two terminals opened in the same second: their launchers name neither.
        self.assertEqual(lp.describe([first, {**second, "createdAt": opened}], LAUNCHER, rows[2:]),
                         {FIRST: {"program": None}, SECOND: {"program": None}})

    def test_a_launcher_at_its_menu_and_one_running_ssh_are_told_apart(self):
        opened = started("Mon Oct 12 15:16:51 2026")
        terminal = {"id": FIRST, "createdAt": opened}
        launcher = (10, 1, opened + 1, "/bin/zsh -lic zz")
        # Nothing chosen yet: only the launcher's own interpreters below it.
        menu = [launcher, (11, 10, opened + 1, "/usr/bin/python3 /Users/example/.config/zz/ag.py")]
        self.assertEqual(lp.describe([terminal], LAUNCHER, menu), {FIRST: {"program": None, "launcher": True}})
        # A PC session the launcher opened: SSH is work of its own, never a menu.
        remote = menu + [(12, 11, opened + 9, "ssh -t -o BatchMode=yes beaulink powershell")]
        self.assertEqual(lp.describe([terminal], LAUNCHER, remote),
                         {FIRST: {"program": "ssh", "cwd": None, "sshHost": "beaulink", "pid": 12}})
        self.assertEqual(lp.program_of("/usr/bin/ssh -t host"), {"program": "ssh", "cwd": None, "sshHost": "host"})
        # Option values are no destination; a login is not part of the host; nothing named, nothing claimed.
        self.assertEqual(lp.program_of("ssh -tt -o ConnectTimeout=10 me@pc.local cmd --payload x")["sshHost"], "pc.local")
        self.assertNotIn("sshHost", lp.program_of("ssh -tt -p 22 -i /k/id me@pc.local cmd --payload x"))
        self.assertNotIn("sshHost", lp.program_of("ssh -o BatchMode=yes"))
        self.assertNotIn("sshHost", lp.program_of("ssh 'bad;host' cmd"))
        # No launcher named: no claim either way.
        self.assertEqual(lp.describe([terminal], LAUNCHER, []), {FIRST: {"program": None}})

    def test_zz_pc_claude_launch_names_its_conversation(self):
        import base64
        sid = "019a0000-0000-4000-8000-0000000000aa"
        def command(data):
            payload = base64.b64encode(json.dumps(data).encode()).decode()
            return ("ssh -t -o BatchMode=yes -o ConnectTimeout=10 beaulink python.exe "
                    "C:/Users/example/Projects/agent-config/scripts/windows/start-project.py --payload "
                    + payload + "; exit $LASTEXITCODE")
        claude = {"project": "example-project", "agent": "CLAUDE", "args": ["--dangerously-skip-permissions", "--session-id", sid]}
        self.assertEqual(lp.program_of(command(claude))["claudeSessionId"], sid)
        for other in ({**claude, "agent": "CODEX"}, {**claude, "args": ["--dangerously-skip-permissions"]},
                      {**claude, "args": ["--session-id", sid.upper()]}, {**claude, "args": ["--session-id"]},
                      {**claude, "args": ["--session-id", sid, "--session-id", sid]}):
            self.assertNotIn("claudeSessionId", lp.program_of(command(other)))
        self.assertNotIn("claudeSessionId", lp.program_of("ssh -t beaulink cmd --payload !!notbase64!!"))
        # The pane's own SSH run keeps its conversation, named by the board host it reaches.
        terminal = {"id": FIRST, "createdAt": 1, "paneId": "%3", "panePid": 10}
        seen = {"program": "ssh", "cwd": None, "sshHost": "bk", "claudeSessionId": sid, "pid": 12, "paneVerified": True}
        with patch("launch.new_session", return_value={"argv": LAUNCHER}), patch.object(lp, "table", return_value=[]), \
                patch.object(lp, "describe", return_value={FIRST: {"program": "ssh", "cwd": None, "sshHost": "bk", "pid": 12}}), \
                patch.object(lp, "pane_program", return_value=dict(seen)), \
                patch.object(lp, "ssh_hostname", side_effect={"bk": "pc.example", "beaulink": "pc.example"}.get):
            reply = lp.launcher_programs({"terminals": [terminal], "sshHosts": {"beaulink": "beaulink"}})["terminals"][FIRST]
            self.assertEqual((reply["sshHost"], reply["claudeSessionId"], reply["paneId"], reply["pid"]), ("beaulink", sid, "%3", 12))
            reply = lp.launcher_programs({"terminals": [terminal], "sshHosts": {"air15": "air15"}})["terminals"][FIRST]
            self.assertNotIn("claudeSessionId", reply)

    def test_ssh_destination_requires_allowlisted_options_before_it(self):
        for key, value in (("BatchMode", "yes"), ("ConnectTimeout", "10"),
                           ("ServerAliveInterval", "30"), ("ServerAliveCountMax", "3"),
                           ("StrictHostKeyChecking", "accept-new"), ("RequestTTY", "force"),
                           ("ForwardAgent", "no"), ("Compression", "yes")):
            for form in ("-o {}={}", "-o{}={}"):
                with self.subTest(key=key, form=form):
                    command = "ssh -tTAaqvxXYC46 " + form.format(key.swapcase(), value) + " fixture-pc codex --flag"
                    self.assertEqual(lp.program_of(command)["sshHost"], "fixture-pc")
        for options in ("-J relay", "-l user", "-p22", "-i/key", "-L port", "-N", "--", "-toBatchMode=yes",
                        "-o RequestTTY=", "-oBatchMode", "-o User=test", "-oBatchMode=yes=again",
                        "-oConnectTimeout=10,20", "-o BatchMode=yes!"):
            with self.subTest(options=options):
                self.assertNotIn("sshHost", lp.program_of(f"ssh {options} fixture-pc"))
        self.assertNotIn("sshHost", lp.program_of("ssh fixture-pc -t codex"))
        self.assertEqual(lp.program_of("ssh fixture-pc codex -t")["sshHost"], "fixture-pc")

    def test_a_host_without_a_launcher_reports_nothing(self):
        with patch("launch.new_session", side_effect=ValueError("no launcher")):
            self.assertEqual(lp.launcher_programs({"terminals": []}), {"terminals": {}})
        with patch("launch.new_session", return_value={"argv": LAUNCHER}), self.assertRaises(ValueError):
            lp.launcher_programs({"terminals": "x"})


class WorkflowTest(unittest.TestCase):
    def test_claude_link_uses_the_unique_interactive_pid_on_the_launcher_host(self):
        import collector
        import server
        from unittest.mock import Mock

        sid = "019a0000-0000-7000-8000-000000000001"
        raw = {"kind": "interactive", "sessionId": sid, "pid": 42, "cwd": "/work/project"}
        host = {"name": "remote-mac", "local": False}
        other = {"name": "laptop", "local": True}
        rows = [{"id": FIRST, "createdAt": 100, "holdName": "sh-0123456789abcdef"}]
        board = Mock(hosts=[other, host])
        terminals = Mock()
        with tempfile.TemporaryDirectory() as directory:
            flow = server.Workflow(board, terminals, directory)
            for name, listed, info, fresh, linked in (
                ("match", [raw], {"program": "claude", "pid": 42, "paneVerified": True, "paneId": "%7"}, True, True),
                ("worker id", [{**raw, "id": "worker-42"}], {"program": "claude", "pid": 42, "paneVerified": True, "paneId": "%7"}, True, True),
                ("different pid", [{**raw, "pid": 41}], {"program": "claude", "paneVerified": True, "pid": 42, "paneId": "%7"}, True, False),
                ("duplicate", [raw, {**raw, "sessionId": sid[:-1] + "2"}], {"program": "claude", "paneVerified": True, "pid": 42, "paneId": "%7"}, True, False),
                ("background", [{**raw, "kind": "background"}], {"program": "claude", "paneVerified": True, "pid": 42, "paneId": "%7"}, True, False),
                ("invalid sessionId", [{**raw, "sessionId": ""}], {"program": "claude", "paneVerified": True, "pid": 42, "paneId": "%7"}, True, False),
                ("missing pane", [raw], {"program": "claude", "pid": 42, "paneVerified": True}, True, False),
                ("missing pid", [raw], {"program": "claude", "paneVerified": True, "paneId": "%7"}, True, False),
                ("unverified pid", [raw], {"program": "claude", "pid": 42}, True, False),
                ("no pane target", [raw], {"program": "claude", "pid": 42, "paneVerified": True, "paneId": "%7"}, True, False),
                ("failed collection", [raw], {"program": "claude", "paneVerified": True, "pid": 42, "paneId": "%7"}, False, False),
            ):
                with self.subTest(name=name):
                    board.state = {
                        host["name"]: {"ok": True, "data": {
                            "claude": [collector.claude_row(item, {}, []) for item in listed],
                            "sourceStatus": {"claude": {"ok": fresh}}}},
                        other["name"]: {"ok": True, "data": {"claude": [collector.claude_row(raw, {}, [])]}},
                    }
                    terminals.reset_mock()
                    with patch.object(flow.transfers, "rpc", return_value={"terminals": {FIRST: info}}):
                        flow._describe_host(host, [{"id": FIRST, "createdAt": 100}] if name == "no pane target" else rows)
                    terminals.set_program.assert_called_once_with(FIRST, info)
                    if linked:
                        terminals.link_native.assert_called_once_with(FIRST, {
                            "host": host["name"], "agent": "claude", "id": sid, "home": None,
                            "cwd": raw["cwd"], "kind": "interactive", "sessionId": sid,
                        }, confidence="exact", claude_pane=("%7", 42))
                    else:
                        terminals.link_native.assert_not_called()

    def test_a_terminal_follows_its_claude_session_to_the_one_listed_background_successor(self):
        import server
        from unittest.mock import Mock

        old, new = "11111111-abcd-1234-abcd-123456789abc", "22222222-abcd-1234-abcd-123456789abc"
        native = {"host": "laptop", "agent": "claude", "id": old, "home": None, "cwd": "/work/project",
                  "kind": "interactive", "sessionId": old}
        successor = {**native, "id": new[:8], "kind": "background", "sessionId": new}
        row = {"id": new[:8], "sessionId": new, "kind": "background", "cwd": "/work/project", "continuedFrom": old}
        record = {"id": FIRST, "alive": True, "closed": False, "mode": "new-session", "linkConfidence": "exact",
                  "nativeSource": native}
        ref = {"host": "laptop", "agent": "claude", "id": old, "kind": "interactive", "sessionId": old}
        board = Mock(hosts=[{"name": "laptop", "local": True}])
        with tempfile.TemporaryDirectory() as directory:
            for name, listed, fresh, terminal, linked in (
                ("continued", [row], True, record, True),
                ("still listed", [row, {"sessionId": old, "kind": "interactive", "cwd": "/work/project"}], True, record, False),
                ("not named by the host", [{**row, "continuedFrom": None}], True, record, False),
                ("another folder", [{**row, "cwd": "/work/other"}], True, record, False),
                ("two successors", [row, {**row, "id": "33333333", "sessionId": "33333333-abcd-1234-abcd-123456789abc"}], True, record, False),
                ("an interactive successor", [{**row, "kind": "interactive"}], True, record, False),
                ("failed collection", [row], False, record, False),
                ("estimated link", [row], True, {**record, "linkConfidence": "estimated"}, False),
                ("closed terminal", [row], True, {**record, "alive": False, "closed": True}, False),
            ):
                with self.subTest(name=name):
                    terminals = Mock()
                    terminals.relink_continued.return_value = True
                    flow = server.Workflow(board, terminals, directory)
                    board.state = {"laptop": {"ok": True, "data": {"claude": listed, "sourceStatus": {"claude": {"ok": fresh}}}}}
                    flow.follow_continued([terminal])
                    if linked:
                        terminals.relink_continued.assert_called_once_with(FIRST, native, successor)
                        self.assertEqual(flow.continued_ref(ref), {k: v for k, v in successor.items() if v})
                        self.assertEqual(flow.continued_ref({**ref, "host": "other"})["id"], old)
                        self.assertEqual(flow.continued_ref({**ref, "agent": "codex"})["id"], old)
                    else:
                        terminals.relink_continued.assert_not_called()
                        self.assertEqual(flow.continued_ref(ref), ref)
            # After a restart, and after the terminal closed, its record still names the move.
            terminals = Mock()
            flow = server.Workflow(board, terminals, directory)
            flow.follow_continued([{**record, "alive": False, "closed": True, "nativeSource": successor, "continuedFrom": old}])
            terminals.relink_continued.assert_not_called()
            self.assertEqual(flow.continued_ref(ref)["sessionId"], new)
            # Listed again (resumed by hand), the earlier session is itself; listed no more, it is followed.
            board.source.side_effect = lambda value: {**value, "listed": True}
            self.assertEqual(flow.resolve_source(ref)["sessionId"], old)

            def only_successor(value):
                if value.get("sessionId") != new:
                    raise ValueError("unlisted")
                return {**value, "listed": True}
            board.source.side_effect = only_successor
            self.assertEqual(flow.resolve_source(ref)["sessionId"], new)

    def test_pc_claude_over_ssh_links_by_the_conversation_zz_named(self):
        import collector
        import server
        from unittest.mock import Mock

        sid = "019a0000-0000-4000-8000-0000000000aa"
        raw = {"kind": "interactive", "sessionId": sid, "pid": 7000, "cwd": "C:\\Users\\example\\Projects\\project"}
        local = {"name": "air15", "local": True}
        rows = [{"id": FIRST, "createdAt": 100, "paneId": "%4", "panePid": 10}]
        board = Mock(hosts=[local, {"name": "beaulink", "platform": "windows"}])
        terminals = Mock()
        terminals.launcher_pane.return_value = ("%4", 10)
        info = {"program": "ssh", "cwd": None, "sshHost": "beaulink", "claudeSessionId": sid, "pid": 12,
                "paneVerified": True, "paneId": "%4"}
        with tempfile.TemporaryDirectory() as directory:
            flow = server.Workflow(board, terminals, directory)
            for name, listed, reply, fresh, linked in (
                ("match", [raw], info, True, True),
                ("other conversation", [{**raw, "sessionId": sid[:-1] + "b"}], info, True, False),
                ("two rows", [raw, {**raw, "pid": 7001}], info, True, False),
                ("background", [{**raw, "kind": "background"}], info, True, False),
                ("no conversation named", [raw], {k: v for k, v in info.items() if k != "claudeSessionId"}, True, False),
                ("other pane", [raw], {**info, "paneId": "%5"}, True, False),
                ("unverified", [raw], {**info, "paneVerified": False}, True, False),
                ("failed collection", [raw], info, False, False),
            ):
                with self.subTest(name=name):
                    board.state = {"beaulink": {"ok": True, "data": {
                        "claude": [collector.claude_row(item, {}, []) for item in listed],
                        "sourceStatus": {"claude": {"ok": fresh}}}}, "air15": {"ok": True, "data": {}}}
                    terminals.reset_mock()
                    with patch.object(flow.transfers, "rpc", return_value={"terminals": {FIRST: reply}}):
                        flow._describe_host(local, [{"id": FIRST, "createdAt": 100}])
                    if linked:
                        terminals.link_native.assert_called_once_with(FIRST, {
                            "host": "beaulink", "agent": "claude", "id": sid, "home": None, "cwd": raw["cwd"],
                            "kind": "interactive", "sessionId": sid}, confidence="exact", claude_pane=("%4", 12),
                            claude_pane_program="ssh")
                    else:
                        terminals.link_native.assert_not_called()

    def test_host_owned_exact_evidence_is_recorded_and_unconfirmed_holds_are_read_after_a_minute(self):
        import server
        from unittest.mock import Mock
        native = {"agent": "codex", "home": ".codex-work", "cwd": "/work/project",
                  "id": "019a0000-0000-7000-8000-000000000001", "host": "untrusted-helper-host"}
        row = {"id": FIRST, "mode": "new-session", "alive": True, "host": "laptop", "createdAt": 100,
               "holdName": "sh-0123456789abcdef", "program": "codex", "programAt": int(time.time()) - 65,
               "linkConfidence": "estimated"}
        board = Mock(hosts=[{"name": "laptop"}], state={"laptop": {"ok": True}})
        terminals = Mock()
        terminals.list.return_value = [row]
        evidence = {"program": "codex", "cwd": "/work/project", "nativeSource": native}
        with tempfile.TemporaryDirectory() as directory:
            flow = server.Workflow(board, terminals, directory)
            with patch.object(flow.transfers, "rpc", return_value={"terminals": {FIRST: evidence}}):
                rows = [{"id": FIRST, "createdAt": 100, "holdName": row["holdName"]}]
                flow._describe_host(board.hosts[0], rows)
            terminals.link_native.assert_called_once_with(FIRST, {**native, "host": "laptop"}, confidence="exact")
            with patch.object(flow, "_describe_host") as describe:
                flow.describe_launchers()
                for _ in range(50):
                    if describe.called:
                        break
                    time.sleep(0.02)
                describe.assert_called_once_with(board.hosts[0], rows, {FIRST})

    def test_reads_run_in_the_background_once_a_minute_per_host_and_save_the_program(self):
        import server

        class Terminals:
            def __init__(self):
                self.saved, self.rows = [], [
                    {"id": FIRST, "mode": "new-session", "alive": True, "host": "laptop", "createdAt": 100},
                    {"id": SECOND, "mode": "attach", "alive": True, "host": "laptop", "createdAt": 100},
                    {"id": "c" * 32, "mode": "new-session", "alive": True, "host": "pc", "createdAt": 100},
                ]

            def list(self):
                return self.rows

            def set_program(self, identifier, info):
                self.saved.append((identifier, info))
                return True

        class Board:
            hosts = [{"name": "laptop", "label": "노트북"}, {"name": "pc", "label": "PC", "platform": "windows"}]
            state = {"laptop": {"ok": True}, "pc": {"ok": True}}

        with tempfile.TemporaryDirectory() as directory:
            terminals = Terminals()
            flow = server.Workflow(Board(), terminals, directory)
            done = threading.Event()
            calls = []

            def rpc(host, op, args, timeout):
                calls.append((host["name"], op, args))
                done.set()
                return {"terminals": {FIRST: {"program": "claude-agents", "cwd": "/p"}, "f" * 32: {"program": "codex"}}}
            with patch.object(flow.transfers, "rpc", side_effect=rpc):
                flow.describe_launchers()
                self.assertTrue(done.wait(3))
                for _ in range(50):
                    if terminals.saved:
                        break
                    time.sleep(0.02)
                flow.describe_launchers()
        self.assertEqual(calls, [("laptop", "launcher_programs", {"terminals": [{"id": FIRST, "createdAt": 100}], "sshHosts": {}})])
        self.assertEqual(terminals.saved, [(FIRST, {"program": "claude-agents", "cwd": "/p"})])


if __name__ == "__main__":
    unittest.main()
