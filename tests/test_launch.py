from contextlib import closing
import json
import os
from pathlib import Path
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import launch  # noqa: E402


class LaunchTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="sb-", dir="/tmp")
        self.home = Path(self.temp.name).resolve()
        self.cwd = self.home / "project with spaces; $(false)"
        self.cwd.mkdir()
        self.state = self.home / "state"
        self.binary = patch.object(launch, "_binary", side_effect=lambda agent, home: "/native/" + agent)
        self.binary.start()
        self.git = patch.object(launch, "_git_metadata", return_value={"available": False})
        self.git_mock = self.git.start()
        config = self.home / ".config/sessionholic/config.json"
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({"version": 1, "environments": {"isolated": {
            "label": "격리 환경", "variables": {"GH_CONFIG_DIR": "~/.config/fixture-git/gh", "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_SSH_COMMAND": "ssh -o IdentityAgent=none"}}}, "profiles": [
            {"agent": "codex", "home": key, "environment": "isolated", "label": "Fixture"}
            for key in (".codex-isolated", ".codex-isolated-alpha", ".codex-isolated-beta")],
            "projects": [{"id": "isolated", "label": "Isolated", "root": str(self.home / "Isolated"), "environment": "isolated"}]}))
        self.sockets = []
        self.profile("codex", ".codex")
        self.profile("codex", ".codex-beta")
        self.profile("claude", ".claude")
        self.source = {"host": "local", "agent": "codex", "id": str(uuid.uuid4()),
                       "home": ".codex", "cwd": str(self.cwd), "phase": "idle"}
        self.messages = [{"role": "user", "text": "현재 작업을 이어서 검증해줘.", "ts": 1},
                         {"role": "assistant", "text": "변경 파일을 확인했습니다.", "ts": 2}]

    def tearDown(self):
        for sock in self.sockets:
            sock.close()
        self.git.stop()
        self.binary.stop()
        self.temp.cleanup()

    def profile(self, agent, key, auth=True):
        directory = self.home / key
        directory.mkdir(parents=True, exist_ok=True)
        if agent == "codex" and auth:
            (directory / "auth.json").write_text("fixture: do not read")
        return {"id": "claude:default" if agent == "claude" else "codex:" + key,
                "agent": agent, "home": key, "host": "local", "available": True}

    def daemon(self, key):
        path = self.home / key / launch.SOCKET_REL
        path.parent.mkdir(parents=True, exist_ok=True)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.bind(str(path))
        self.sockets.append(sock)
        return path

    def build(self, target, source=None, messages=None):
        return launch.build_launch(self.source if source is None else source, target,
                                   self.messages if messages is None else messages,
                                   self.state, home=self.home)

    def test_discovery_never_opens_auth_or_runs_native_cli(self):
        original = Path.read_text

        def guarded(path, *args, **kwargs):
            self.assertNotEqual(path.name, "auth.json")
            return original(path, *args, **kwargs)

        with patch.object(Path, "read_text", guarded), patch.object(subprocess, "run") as run:
            profiles = launch.discover_profiles(self.home)
        run.assert_not_called()
        by_id = {row["id"]: row for row in profiles}
        self.assertTrue(by_id["codex:.codex"]["available"])
        self.assertNotIn("codex:.codex-missing", by_id)
        self.assertNotIn("codex:.codex-isolated-alpha", by_id)
        self.assertEqual(by_id["claude:default"]["label"], "기본 환경 · 기본 Claude")
        self.assertNotIn("fixture: do not read", json.dumps(profiles))

    def test_claude_fork_uses_verified_transcript_and_does_not_send_input(self):
        sid, fork = str(uuid.uuid4()), str(uuid.uuid4())
        project = self.home / '.claude/projects/fixture'
        project.mkdir(parents=True)
        (project / (sid + '.jsonl')).write_text(json.dumps({'sessionId': sid, 'cwd': str(self.cwd)}) + '\n')
        source = {'host': 'local', 'agent': 'claude', 'id': 'worker1234', 'sessionId': sid,
                  'home': '.claude', 'cwd': str(self.cwd)}
        result = launch.build_claude_fork(source, fork, self.home)
        self.assertEqual(result['argv'], ['/native/claude', '--resume', sid, '--fork-session', '--session-id', fork])
        self.assertEqual(result['cwd'], str(self.cwd))
        with self.assertRaises(ValueError):
            launch.build_claude_fork({**source, 'cwd': str(self.home)}, fork, self.home)
        with self.assertRaises(ValueError):
            launch.build_claude_fork(source, sid, self.home)

    def test_missing_saved_login_cannot_be_overridden_by_target_flag(self):
        target = self.profile("codex", ".codex-missing", auth=False)
        with self.assertRaisesRegex(ValueError, "로그인 파일"):
            self.build(target)

    def test_disabled_launch_profile_is_visible_and_cannot_be_reenabled_by_client(self):
        path = self.home / '.config/sessionholic/config.json'
        data = json.loads(path.read_text())
        data['version'] = 2
        data['profiles'].append({'agent': 'codex', 'home': '.codex-beta', 'launchEnabled': False})
        path.write_text(json.dumps(data))
        row = next(profile for profile in launch.discover_profiles(self.home) if profile['home'] == '.codex-beta')
        self.assertFalse(row['launchEnabled'])
        self.assertFalse(row['available'])
        self.assertIn('기록 조회', row['reason'])
        target = dict(row, available=True, launchEnabled=True, host='local')
        with self.assertRaisesRegex(ValueError, '새 실행은 중지'):
            self.build(target)
        with self.assertRaisesRegex(ValueError, '새 실행은 중지'):
            launch.start_app_server('.codex-beta', self.home)

    def test_suspended_policy_blocks_launch_without_hiding_history_profiles(self):
        path = self.home / '.config/sessionholic/config.json'
        data = json.loads(path.read_text())
        data['version'] = 2
        data['agentRouter'] = {'accountPolicy': '~/policy.json'}
        path.write_text(json.dumps(data))
        (self.home / 'policy.json').write_text(json.dumps({
            'accounts': {'beta': 'DO-NOT-EXPOSE'}, 'suspended_accounts': ['beta']}))
        self.profile('codex', '.codex-personal-beta')
        self.profile('codex', '.codex-personal-betax')
        profiles = {row['home']: row for row in launch.discover_profiles(self.home)}
        for key in ('.codex-beta', '.codex-personal-beta'):
            self.assertFalse(profiles[key]['available'])
            self.assertFalse(profiles[key]['launchEnabled'])
            self.assertIn('실행 정책에서 중지', profiles[key]['reason'])
        self.assertTrue(profiles['.codex-personal-betax']['available'])
        self.assertNotIn('DO-NOT-EXPOSE', json.dumps(profiles))
        # A policy that cannot be read suspends nothing by name, so every named account stops.
        for broken in ('{"accounts": ', '[1, 2]', None):
            with self.subTest(policy=broken):
                if broken is None:
                    (self.home / 'policy.json').unlink()
                else:
                    (self.home / 'policy.json').write_text(broken)
                profiles = {row['home']: row for row in launch.discover_profiles(self.home)}
                for key in ('.codex-beta', '.codex-personal-beta', '.codex-personal-betax'):
                    self.assertFalse(profiles[key]['launchEnabled'])
                    self.assertIn('정책을 읽지 못해', profiles[key]['reason'])
                self.assertTrue(profiles['.codex']['launchEnabled'], 'the default home names no account')

    def test_profile_scope_describes_environment_not_login_identity(self):
        for key in (".codex-isolated", ".codex-isolated-beta", ".codex-default",
                    ".codex-isolatedish", ".codex-router/0123456789abcdef"):
            self.profile("codex", key)
        profiles = {row["home"]: row for row in launch.discover_profiles(self.home)}
        self.assertEqual(profiles[".codex"]["label"], "기본 환경 · 기본 Codex")
        isolated = profiles[".codex-isolated-beta"]
        standard = profiles[".codex-beta"]
        self.assertEqual(isolated["scope"], "isolated")
        self.assertEqual(isolated["accountLabel"], "Fixture")
        self.assertEqual(standard["scope"], "default")
        self.assertNotEqual(standard["id"], isolated["id"])
        self.assertEqual(profiles[".codex-isolatedish"]["scope"], "default")
        self.assertEqual(profiles[".codex-router/0123456789abcdef"]["scope"], "default")
        for profile in profiles.values():
            self.assertIs(profile["identityVerified"], False)
            self.assertIn("확인하지", profile["identityReason"])

    def test_profile_scope_agrees_with_launch_environment_and_keeps_exact_home(self):
        environment = self.home / "Isolated/work"
        environment.mkdir(parents=True)
        self.profile("codex", ".codex-isolated-beta")
        profiles = {row["home"]: row for row in launch.discover_profiles(self.home)}
        target = dict(profiles[".codex-isolated-beta"], host="local")
        result = self.build(target, dict(self.source, cwd=str(environment)))
        self.assertEqual(target["scope"], "isolated")
        self.assertIn("GH_CONFIG_DIR", result["env"])
        self.assertEqual(result["env"]["CODEX_HOME"], str(self.home / target["home"]))
        standard = dict(profiles[".codex-beta"], host="local")
        # Metadata never authorizes a change across the original home boundary.
        with self.assertRaisesRegex(ValueError, "환경"):
            self.build(dict(standard, scope="isolated"), dict(self.source, cwd=str(environment)))

    def test_profile_metadata_rejects_unrecognized_agent_and_unsafe_home(self):
        for agent, key in (("other", ".codex"), ("codex", "../.codex"),
                           ("claude", ".claude-other"), ("codex", None)):
            with self.subTest(agent=agent, key=key), self.assertRaises(ValueError):
                launch.profile_metadata(agent, key)

    def test_codex_attach_uses_exact_id_home_and_local_daemon(self):
        path = self.daemon(".codex")
        with patch.object(subprocess, "run") as run:
            result = self.build(self.profile("codex", ".codex"))
        run.assert_not_called()
        self.assertEqual(result["mode"], "attach")
        self.assertEqual(result["argv"], ["/native/codex", "resume", self.source["id"],
                                         "--remote", "unix://" + str(path), "--cd", str(self.cwd)])
        self.assertEqual(result["env"]["CODEX_HOME"], str(self.home / ".codex"))
        self.assertNotIn("--no-daemon", result["argv"])
        self.assertNotIn("--last", result["argv"])
        self.assertFalse(self.state.exists())

    def test_codex_native_private_socket_symlink_is_supported(self):
        path = self.home / ".codex" / launch.SOCKET_REL
        path.parent.mkdir(parents=True)
        private = self.home / "runtime"
        private.mkdir(mode=0o700)
        endpoint = private / "daemon.sock"
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.bind(str(endpoint))
        self.sockets.append(sock)
        path.symlink_to(endpoint)
        result = self.build(self.profile("codex", ".codex"))
        self.assertIn("unix://" + str(path), result["argv"])
        private.chmod(0o777)
        with self.assertRaisesRegex(ValueError, "socket"):
            self.build(self.profile("codex", ".codex"))

    def test_codex_attach_rejects_name_or_missing_daemon(self):
        target = self.profile("codex", ".codex")
        with self.assertRaisesRegex(ValueError, "socket"):
            self.build(target)
        self.daemon(".codex")
        with self.assertRaisesRegex(ValueError, "UUID"):
            self.build(target, dict(self.source, id="--last"))

    def saved_thread(self, key='.codex', archived=0):
        database = self.home / key / 'state_5.sqlite'
        with closing(sqlite3.connect(database)) as connection, connection:
            connection.execute('CREATE TABLE threads (id TEXT,cwd TEXT,archived INTEGER)')
            connection.execute('INSERT INTO threads VALUES (?,?,?)', (self.source['id'], str(self.cwd), archived))
        return database

    def test_offline_closed_codex_resumes_same_id_home_without_prompt(self):
        self.saved_thread()
        source = {**self.source, 'phase': 'closed', 'appServer': 'off', 'resume': True}
        with patch.object(subprocess, 'run') as run:
            preview = launch.resume_preview(source, self.home)
            result = self.build(self.profile('codex', '.codex'), source, [])
        self.assertTrue(preview['allowed'])
        self.assertFalse(preview['blockedByBoard'])
        self.assertEqual(result['mode'], 'resume')
        self.assertEqual(result['argv'], ['/native/codex', 'resume', self.source['id'], '--cd', str(self.cwd)])
        self.assertEqual(result['env']['CODEX_HOME'], str(self.home / '.codex'))
        self.assertEqual(result['nativeSource']['id'], self.source['id'])
        self.assertFalse(self.state.exists())
        run.assert_not_called()

    def test_closed_resume_keeps_private_profile_environment_and_live_socket(self):
        profile = self.profile('codex', '.codex-isolated')
        self.saved_thread('.codex-isolated')
        path = self.daemon('.codex-isolated')
        source = {**self.source, 'home': '.codex-isolated', 'phase': 'closed', 'resume': True}
        with patch.object(launch, '_resume_runtime', return_value={
                'allowed': True, 'runtimeKnown': True, 'remoteAvailable': True, 'reason': None}):
            result = self.build(profile, source, [])
        self.assertEqual(result['mode'], 'resume')
        self.assertIn('unix://' + str(path), result['argv'])
        self.assertEqual(result['env']['CODEX_HOME'], str(self.home / '.codex-isolated'))
        self.assertIn('GH_CONFIG_DIR', result['env'])

    def test_closed_resume_rejects_archive_wrong_account_cwd_and_board_close(self):
        database = self.saved_thread()
        source = {**self.source, 'phase': 'closed', 'resume': True}
        for altered in ({'cwd': str(self.home)}, {'home': '.codex-beta'}, {'blockedByBoard': True}):
            with self.subTest(altered=altered):
                self.assertFalse(launch.resume_preview({**source, **altered}, self.home)['allowed'])
        with self.assertRaisesRegex(ValueError, '원본 도구와 계정'):
            self.build(self.profile('codex', '.codex-beta'), source)
        with closing(sqlite3.connect(database)) as connection, connection:
            connection.execute('UPDATE threads SET archived=1')
        self.assertFalse(launch.resume_preview(source, self.home)['allowed'])
        with self.assertRaisesRegex(ValueError, '보관'):
            self.build(self.profile('codex', '.codex'), source)

    def test_remote_resume_preview_rpc_and_attach_revalidate_same_source(self):
        import transfer_worker
        source = {**self.source, 'phase': 'closed', 'resume': True}
        self.saved_thread()
        with patch.object(Path, 'home', return_value=self.home), patch.object(os, 'chdir'), patch.object(os, 'execve') as execute:
            result = transfer_worker.rpc({'op': 'resume_preview', 'args': {'source': source}})
            self.assertTrue(result['allowed'])
            transfer_worker.attach(source)
        self.assertEqual(execute.call_args.args[1], ['/native/codex', 'resume', self.source['id'], '--cd', str(self.cwd)])

    def test_remote_attach_from_non_login_ssh_path_keeps_tool_directories(self):
        import transfer_worker
        source = {**self.source, 'phase': 'closed', 'resume': True}
        self.saved_thread()
        with patch.object(Path, 'home', return_value=self.home), patch.object(os, 'chdir'), \
                patch.object(os, 'execve') as execute, patch.dict(os.environ, {'PATH': '/usr/bin:/bin:/usr/sbin:/sbin'}):
            transfer_worker.attach(source)
        self.assertEqual(execute.call_args.args[2]['PATH'].split(os.pathsep),
                         ['/opt/homebrew/bin', str(self.home / '.local/bin'), '/usr/local/bin',
                          '/usr/bin', '/bin', '/usr/sbin', '/sbin'])

    def test_npm_cli_interpreter_resolves_from_non_login_ssh_path(self):
        # npm installs codex as `#!/usr/bin/env node`; with only the SSH PATH the
        # resumed CLI exited 127 before the terminal was attached.
        tools = self.home / '.local/bin'
        tools.mkdir(parents=True)
        interpreter, cli = tools / 'fixture-node', tools / 'codex'
        interpreter.write_text('#!/bin/sh\nexec /bin/sh "$@"\n')
        cli.write_text('#!/usr/bin/env fixture-node\necho started\n')
        for path in (interpreter, cli):
            path.chmod(0o755)
        minimal = '/usr/bin:/bin:/usr/sbin:/sbin'
        with patch.dict(os.environ, {'PATH': minimal}, clear=True):
            env = launch._environment(self.home, 'codex', '.codex', 'default')
        done = subprocess.run([str(cli)], env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual((done.returncode, done.stdout), (0, 'started\n'))
        before = subprocess.run([str(cli)], env={**env, 'PATH': minimal}, capture_output=True, timeout=10)
        self.assertEqual(before.returncode, 127)
        # A PATH the host already set up keeps its order; only missing directories are added.
        with patch.dict(os.environ, {'PATH': '/opt/homebrew/opt/node@24/bin:/usr/bin:/opt/homebrew/bin'}, clear=True):
            env = launch._environment(self.home, 'codex', '.codex', 'default')
        self.assertEqual(env['PATH'].split(os.pathsep),
                         [str(tools), '/usr/local/bin', '/bin', '/opt/homebrew/opt/node@24/bin', '/usr/bin', '/opt/homebrew/bin'])

    def test_resume_uses_fresh_native_status_instead_of_stale_list_phase(self):
        import transfer_native
        self.saved_thread()
        self.daemon('.codex')
        for status, allowed in [('notLoaded', True), ('idle', True), ('active', False), ('unknown', False)]:
            with self.subTest(status=status), patch.object(transfer_native, '_client') as client:
                rpc = client.return_value.__enter__.return_value
                rpc.call.return_value = {'thread': {'id': self.source['id'], 'cwd': str(self.cwd),
                                                    'status': {'type': status, 'activeFlags': []}}}
                preview = launch.resume_preview(self.source, self.home)
                self.assertIs(preview['allowed'], allowed)
                self.assertTrue(preview['runtimeKnown'])
                rpc.call.assert_called_once_with('thread/read', {'threadId': self.source['id'], 'includeTurns': False})

    def test_resume_rechecks_durable_board_termination_marker_at_execution(self):
        import session_control
        import transfer_native
        self.saved_thread()
        source = {**self.source, 'phase': 'closed', 'resume': True}
        self.assertTrue(launch.resume_preview(source, self.home)['allowed'])
        api = session_control.SessionControl(self.home)
        api.directory.mkdir(mode=0o700, parents=True)
        identity = transfer_native._identity(source)
        session_control._save(api.directory / ('closed-' + session_control._digest(identity) + '.json'),
                              {'source': identity, 'status': 'unconfirmed'})
        preview = launch.resume_preview(source, self.home)
        self.assertFalse(preview['allowed'])
        self.assertTrue(preview['blockedByBoard'])
        with self.assertRaisesRegex(ValueError, '웹보드에서 종료'):
            self.build(self.profile('codex', '.codex'), source, [])

    def test_stale_safe_socket_uses_same_id_local_resume_and_unsafe_socket_is_rejected(self):
        self.saved_thread()
        path = self.daemon('.codex')
        source = {**self.source, 'resume': True}
        preview = launch.resume_preview(source, self.home)
        self.assertTrue(preview['allowed'])
        self.assertFalse(preview['remoteAvailable'])
        result = self.build(self.profile('codex', '.codex'), source, [])
        self.assertNotIn('--remote', result['argv'])
        self.assertEqual(result['argv'][2], source['id'])
        path.unlink()
        path.symlink_to(self.home / 'missing')
        self.assertFalse(launch.resume_preview(source, self.home)['allowed'])

    def test_resume_rejects_native_wrong_cwd_and_timeout_without_fallback(self):
        import transfer_native
        self.saved_thread()
        self.daemon('.codex')
        with patch.object(transfer_native, '_client') as client:
            rpc = client.return_value.__enter__.return_value
            rpc.call.return_value = {'thread': {'id': self.source['id'], 'cwd': str(self.home),
                                                'status': {'type': 'notLoaded'}}}
            self.assertFalse(launch.resume_preview(self.source, self.home)['allowed'])
            rpc.call.side_effect = TimeoutError()
            self.assertFalse(launch.resume_preview(self.source, self.home)['allowed'])

    def test_ended_claude_conversation_resumes_its_own_id_only_when_not_listed(self):
        import transfer_native
        sid = str(uuid.uuid4())
        project = self.home / '.claude/projects/fixture'
        project.mkdir(parents=True)
        (project / (sid + '.jsonl')).write_text(json.dumps({'sessionId': sid, 'cwd': str(self.cwd)}) + '\n')
        source = {'host': 'local', 'agent': 'claude', 'id': sid, 'sessionId': sid, 'home': None,
                  'kind': 'interactive', 'cwd': str(self.cwd), 'phase': 'unknown', 'resume': True}
        other = {'id': 'w0rker99', 'sessionId': str(uuid.uuid4()), 'kind': 'interactive', 'cwd': str(self.cwd)}
        with patch.object(transfer_native, '_claude_run', return_value=json.dumps([other]).encode()):
            preview = launch.resume_preview(source, self.home)
            result = self.build(self.profile('claude', '.claude'), source, [])
        self.assertTrue(preview['allowed'], preview)
        self.assertEqual(result['mode'], 'resume')
        # Its own id: no --fork-session, no new --session-id, no prompt.
        self.assertEqual(result['argv'], ['/native/claude', '--resume', sid])
        self.assertEqual(result['cwd'], str(self.cwd))
        self.assertEqual(result['nativeSource']['sessionId'], sid)
        # A listed run of it (any kind or worker id) is still running: never a second process.
        for listed in ({**other, 'sessionId': sid}, {**other, 'id': sid, 'kind': 'background'}):
            with patch.object(transfer_native, '_claude_run', return_value=json.dumps([listed]).encode()):
                self.assertFalse(launch.resume_preview(source, self.home)['allowed'], listed)
                with self.assertRaisesRegex(ValueError, '실행 중'):
                    self.build(self.profile('claude', '.claude'), source, [])
        # An unreadable list, another folder or conversation, or a board termination refuse it.
        with patch.object(transfer_native, '_claude_run', return_value=b'{}'):
            self.assertFalse(launch.resume_preview(source, self.home)['allowed'])
        with patch.object(transfer_native, '_claude_run', return_value=b'[]'):
            for altered in ({'cwd': str(self.home)}, {'sessionId': str(uuid.uuid4())}, {'sessionId': 'not-a-uuid'}):
                self.assertFalse(launch.resume_preview({**source, **altered}, self.home)['allowed'], altered)
            blocked = launch.resume_preview({**source, 'blockedByBoard': True}, self.home)
            self.assertFalse(blocked['allowed'])
            self.assertTrue(blocked['blockedByBoard'])
            # Without resume an interactive session is still never attached.
            with self.assertRaisesRegex(ValueError, 'interactive'):
                self.build(self.profile('claude', '.claude'), {**source, 'resume': False}, [])

    def test_claude_background_attach_never_uses_resume_or_session_name(self):
        source = dict(self.source, agent="claude", home=".claude", kind="background",
                      id="a1b2c3d4", sessionId=str(uuid.uuid4()), title="ambiguous title")
        result = self.build(self.profile("claude", ".claude"), source)
        self.assertEqual(result["argv"], ["/native/claude", "attach", "a1b2c3d4"])
        with self.assertRaisesRegex(ValueError, "interactive"):
            self.build(self.profile("claude", ".claude"), dict(source, kind="interactive"))

    def test_account_switch_creates_private_handoff_and_new_native_session(self):
        result = self.build(self.profile("codex", ".codex-beta"))
        path = Path(result["handoffPath"])
        self.assertEqual(result["mode"], "handoff")
        self.assertEqual(result["argv"][:3], ["/native/codex", "--cd", str(self.cwd)])
        self.assertIn(str(path), result["argv"][3])
        self.assertNotIn("resume", result["argv"])
        self.assertEqual(result["env"]["CODEX_HOME"], str(self.home / ".codex-beta"))
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        text = path.read_text()
        self.assertIn(self.source["id"], text)
        self.assertIn("현재 작업을 이어서", text)
        self.assertIn("새 세션의 승인으로 승계하지", text)
        self.assertEqual(list(self.state.glob("*.tmp")), [])
        self.assertTrue((self.home / ".codex/auth.json").exists())

    def test_tool_switch_uses_one_literal_prompt_argument(self):
        result = self.build(self.profile("claude", ".claude"))
        self.assertEqual(len(result["argv"]), 2)
        self.assertEqual(result["argv"][0], "/native/claude")
        self.assertEqual(result["cwd"], str(self.cwd))
        self.assertNotIn("CODEX_HOME", result["env"])

    def test_inherited_credentials_and_session_selectors_are_removed(self):
        inherited = {"OPENAI_API_KEY": "fixture", "CODEX_ACCESS_TOKEN": "fixture",
                     "CODEX_THREAD_ID": "other", "ANTHROPIC_API_KEY": "fixture",
                     "CLAUDE_CODE_OAUTH_TOKEN": "fixture", "CLAUDE_CONFIG_DIR": "/other",
                     "CLAUDECODE": "1", "BASH_ENV": "/unexpected", "FIXTURE_LAUNCH_ID": "old"}
        with patch.dict(os.environ, inherited):
            result = self.build(self.profile("claude", ".claude"))
        self.assertTrue(set(inherited).isdisjoint(result["env"]))

    def test_environment_to_default_environment_is_blocked_and_environment_target_isolated(self):
        environment = self.home / "Isolated/work"
        environment.mkdir(parents=True)
        source = dict(self.source, home=".codex-isolated-alpha", cwd=str(environment))
        with self.assertRaisesRegex(ValueError, "환경"):
            self.build(self.profile("codex", ".codex-beta"), source)
        result = self.build(self.profile("codex", ".codex-isolated-beta"), source)
        self.assertEqual(result["env"]["GH_CONFIG_DIR"], str(self.home / ".config/fixture-git/gh"))
        self.assertEqual(result["env"]["GIT_CONFIG_NOSYSTEM"], "1")
        self.assertIn("IdentityAgent=none", result["env"]["GIT_SSH_COMMAND"])

    def test_existing_legacy_environment_session_can_attach_its_exact_home(self):
        environment = self.home / "Isolated/work"
        environment.mkdir(parents=True)
        self.daemon(".codex")
        result = self.build(self.profile("codex", ".codex"), dict(self.source, cwd=str(environment)))
        self.assertEqual(result["mode"], "attach")

    def test_cross_host_and_missing_destination_never_infer_or_copy(self):
        for target in (dict(self.profile("codex", ".codex-beta"), host="remote"),
                       {key: value for key, value in self.profile("codex", ".codex-beta").items() if key != "host"}):
            with self.subTest(target=target), self.assertRaisesRegex(ValueError, "호스트"):
                self.build(target)
        self.git_mock.assert_not_called()
        self.assertFalse(self.state.exists())

    def test_invalid_home_profile_pair_and_cwd_are_rejected(self):
        for target in (dict(self.profile("codex", ".codex"), home="../other"),
                       dict(self.profile("codex", ".codex"), id="codex:.codex-beta")):
            with self.assertRaises(ValueError):
                self.build(target)
        for cwd in ("relative", str(self.home / "missing"), "/tmp\nother"):
            with self.assertRaises(ValueError):
                self.build(self.profile("claude", ".claude"), dict(self.source, cwd=cwd))

    def test_active_or_unknown_source_cannot_handoff(self):
        for phase in ("working", "needs_input", "unknown", None):
            with self.subTest(phase=phase), self.assertRaises(ValueError):
                self.build(self.profile("claude", ".claude"), dict(self.source, phase=phase))
        self.assertFalse(self.state.exists())

    def test_empty_handoff_does_not_start_an_unrelated_session(self):
        for messages in ([], [{"role": "user", "text": ""}], [{"role": "user", "text": 5}]):
            with self.assertRaisesRegex(ValueError, "대화 기록"):
                self.build(self.profile("claude", ".claude"), messages=messages)

    def test_handoff_has_message_and_utf8_size_limits(self):
        messages = [{"role": "user", "text": "row-%03d " % index + "한" * 5000} for index in range(100)]
        result = self.build(self.profile("claude", ".claude"), messages=messages)
        path = Path(result["handoffPath"])
        self.assertLessEqual(path.stat().st_size, launch.MAX_HANDOFF_BYTES)
        text = path.read_text()
        data = json.loads(text[text.index("{\n"):])
        self.assertLessEqual(len(data["messages"]), 80)
        self.assertTrue(data["truncated"])
        self.assertGreater(data["omittedMessages"], 0)
        self.assertIn("row-099", data["messages"][-1]["text"])
        self.assertNotIn("row-000", text)

    def handoff_record(self, messages):
        result = self.build(self.profile("claude", ".claude"), messages=messages)
        path = Path(result["handoffPath"])
        text = path.read_text()
        return path, json.loads(text[text.index("{\n"):])

    def test_handoff_keeps_the_questions_a_tool_heavy_turn_would_push_out(self):
        # 30 turns of one question, ten tool records and one answer: 360 rows, 60 of them
        # conversation. The last 80 rows held only the last seven turns.
        messages = []
        for turn in range(30):
            messages.append({"role": "user", "text": "q-%03d" % turn})
            messages.extend({"role": "tool", "text": "tool %d.%d" % (turn, step)} for step in range(10))
            messages.append({"role": "assistant", "text": "a-%03d" % turn})
        _, data = self.handoff_record(messages)
        talk = [row["text"] for row in data["messages"] if row["role"] in ("user", "assistant")]
        self.assertEqual(len(talk), 60)
        self.assertEqual(talk[0], "q-000")
        self.assertEqual(len(data["messages"]), 360)
        self.assertFalse(data["truncated"])
        self.assertEqual(data["omittedMessages"], 0)

    def test_handoff_trims_tool_output_before_the_conversation(self):
        # 80 questions and answers of 3 KB with a long tool record after each question: over
        # the byte budget, the tool records go first and every question and answer stays.
        messages = []
        for turn in range(40):
            messages.append({"role": "user", "text": "q-%03d " % turn + "한" * 1000})
            messages.append({"role": "tool", "text": "t-%03d " % turn + "x" * 30000})
            messages.append({"role": "assistant", "text": "a-%03d " % turn + "한" * 1000})
        path, data = self.handoff_record(messages)
        self.assertLessEqual(path.stat().st_size, launch.MAX_HANDOFF_BYTES)
        talk = [row["text"] for row in data["messages"] if row["role"] in ("user", "assistant")]
        tools = [row["text"] for row in data["messages"] if row["role"] == "tool"]
        self.assertEqual(len(talk), 80)
        self.assertTrue(talk[0].startswith("q-000 "))
        self.assertTrue(all(len(text.encode("utf-8")) <= launch.TOOL_TEXT_BYTES for text in tools))
        self.assertLess(len(tools), 40)
        if tools:
            self.assertTrue(tools[-1].startswith("t-039 "), "the newest tool records stay")
        self.assertTrue(data["truncated"])
        self.assertEqual(data["omittedMessages"], 40 - len(tools))

    def test_default_environment_profile_is_a_environment_boundary(self):
        source = dict(self.source, home=".codex-isolated")
        with self.assertRaisesRegex(ValueError, "환경"):
            self.build(self.profile("codex", ".codex-beta"), source)
        result = self.build(self.profile("codex", ".codex-isolated-beta"), source)
        self.assertIn("GH_CONFIG_DIR", result["env"])

    def test_handoff_scrubs_tokens_and_private_keys_and_keeps_email_addresses(self):
        secrets = ["sk-proj-" + "a" * 48,
                   "sk-ant-api03-" + "b" * 48, "ghp_" + "c" * 40,
                   "github_pat_" + "d" * 50, "AKIA" + "A" * 16,
                   "Bearer " + "e" * 30, "aws_secret_access_key=" + "f" * 40,
                   "-----BEGIN OPENSSH " + "PRIVATE KEY-----\nfixture-body\n-----END OPENSSH PRIVATE KEY-----",
                   "Sup3rS3cretPw", "glpat-fixtureToken123", "MyRedisPass99", "P@ssw0rd.example"]
        secrets_in_text = secrets[:-4] + ["postgresql://postgres.ref:Sup3rS3cretPw@db.example.invalid:6543/postgres",
                                          "https://oauth2:glpat-fixtureToken123@gitlab.example.invalid/group/repo.git",
                                          "redis://:MyRedisPass99@cache.example.invalid", "password=P@ssw0rd.example"]
        messages = [{"role": "user", "text": "확인할 원문: " + "\n".join(secrets_in_text)}]
        result = self.build(self.profile("claude", ".claude"), messages=messages)
        text = Path(result["handoffPath"]).read_text()
        for secret in secrets:
            self.assertNotIn(secret, text)
        self.assertIn("[redacted]", text)
        kept = self.build(self.profile("claude", ".claude"),
                          messages=[{"role": "user", "text": "person@example.invalid 에 보낼 메일, ssh://git@github.com/o/r.git"}])
        kept_text = Path(kept["handoffPath"]).read_text()
        self.assertIn("person@example.invalid", kept_text)
        self.assertIn("ssh://git@github.com/o/r.git", kept_text, "a user name alone is no secret")
        self.assertIn('"redacted": true', text)
        self.assertIn('"redactedFields": 1', text)

    def test_state_symlink_is_rejected(self):
        other = self.home / "other"
        other.mkdir()
        self.state.symlink_to(other, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "심볼릭"):
            self.build(self.profile("claude", ".claude"))
        self.assertEqual(list(other.iterdir()), [])

    def test_git_collects_metadata_and_stat_without_patch_contents(self):
        self.git.stop()
        env = dict(os.environ, GIT_AUTHOR_NAME="Fixture", GIT_AUTHOR_EMAIL="fixture@example.invalid",
                   GIT_COMMITTER_NAME="Fixture", GIT_COMMITTER_EMAIL="fixture@example.invalid")

        def git(*args):
            subprocess.run(["git", *args], cwd=str(self.cwd), env=env, check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        git("init")
        changed = self.cwd / "work.txt"
        changed.write_text("initial\n")
        git("add", "work.txt")
        git("commit", "-m", "fixture")
        changed.write_text("PRIVATE_FILE_BODY_NOT_FOR_HANDOFF\n")
        result = self.build(self.profile("claude", ".claude"))
        text = Path(result["handoffPath"]).read_text()
        self.assertIn('"available": true', text)
        self.assertIn("work.txt", text)
        self.assertIn("diffStat", text)
        self.assertNotIn("PRIVATE_FILE_BODY_NOT_FOR_HANDOFF", text)


if __name__ == "__main__":
    unittest.main()
