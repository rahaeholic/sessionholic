#!/usr/bin/env python3
"""Session board server: poll each host's collector and serve a token-protected page.

Binds to 127.0.0.1 only. Remote access goes through Tailscale Serve, never a public funnel.
Standard library only and Python 3.9 compatible so it can later run on POSIX host as is.
"""
from __future__ import annotations

import argparse
import base64
import copy
from contextlib import contextmanager
import errno
import fcntl
import gzip
import hashlib
import html
import shutil
import hmac
import ipaddress
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import select
import shlex
import stat
import subprocess
import sys
import threading
import time
import traceback
import uuid
from urllib.parse import parse_qs, urlparse, unquote
import instance
import settings
from termination_jobs import Jobs as TerminationJobs, terminal_stamp
from goals import GoalError, Goals
from work_service import WorkService
from session_labels import BoardPreferences, FavoriteCategories, SavedPrompts, SessionAutoClosed, SessionLabels, SessionOpened, SessionOpeners, SessionPinned, SessionRemoved, SessionSeen, SessionTidied, SessionUserInput, reference as label_reference

HERE = Path(__file__).resolve().parent
WEB = HERE / "web"
COLLECTOR = HERE / "collector.py"
WINDOWS_COLLECTOR = HERE / "windows_collector.py"
HARDWARE = HERE / "hardware.py"
CLI_MAINTENANCE = HERE / "cli_maintenance.py"
WINDOWS_READ_ONLY = "이 Windows 작업은 아직 지원하지 않습니다. 기존 세션의 대화·터미널·종료 기능을 사용해 주세요."
# A session opens only with its own host, agent and account (attach, resume or reconnect).
ELSEWHERE_UNSUPPORTED = "다른 기기·계정으로 이어가기는 더 이상 지원하지 않습니다."
# A PC Codex terminal's permissions, as its screen states them (windows_runtime terminal_settle).
PERMISSIONS_RESTRICTED = ("이 대화는 '승인 없이 · 제한된 샌드박스'라 커넥터 쓰기처럼 승인이 필요한 작업이 거절됩니다. "
                          "필요하면 Codex 화면의 /permissions에서 바꿔 주세요.")
PERMISSIONS_UNCONFIRMED = ("PC 대화의 실행 권한이 터미널 연결 뒤에도 그대로인지 확인하지 못했습니다. "
                           "Codex 화면의 /permissions에서 확인해 주세요.")
# Installation names (instance.json); without one these are the public names.
NAMES = instance.current()
BRAND = NAMES["brand"]
CONFIG_DIR = instance.path("configDir")
DEFAULT_HOSTS = instance.path("defaultHosts")
STATE_DIR = instance.path("stateDir")
TOKEN_FILE = instance.path("tokenFile")
COOKIE = NAMES["names"]["cookie"]
SSH_FALLBACK_NAME = NAMES["names"]["sshFallback"]
LOG_PREFIX = BRAND["logPrefix"]
THREAD_PREFIX = BRAND["threadPrefix"]
ONCE_TTL = 120
INTERNAL_ERROR = "서버 내부 오류가 발생했습니다. 다시 시도해 주세요."
NAME = re.compile(r"^[A-Za-z0-9_.-]{1,40}$")
PYTHON_PATH = re.compile(r"^/[A-Za-z0-9_./-]{1,120}$")
SESSION_ID = re.compile(r"^[0-9A-Za-z-]{8,64}$")
HOME_KEY = re.compile(r"^\.codex(-[A-Za-z0-9_-]{1,40})?$|^\.codex-router/[0-9a-f]{16}$")
STATIC = re.compile(r"^(?:(?:vendor/)?[a-z0-9_-]{1,40}\.(?:html|js|css|svg|png|webmanifest)|vendor/d2coding-(?:regular|bold)\.woff2)$")
REMOTE_PATH = "/opt/homebrew/bin:$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin"
SOCKET_PATH_LIMIT = 104
CONTROL_PREFIX = re.compile(r"^/[A-Za-z0-9_./+@-]+$")
SSH_FALLBACK_ROOT = Path("/tmp")
TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
         ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml", ".png": "image/png",
         ".webmanifest": "application/manifest+json", ".woff2": "font/woff2"}
# Static and JSON responses are gzip-compressed for clients that accept it, from this size.
GZIP_MIN = 1024
COMPRESSIBLE = frozenset((".html", ".js", ".css", ".svg", ".webmanifest", ".json"))
IMMUTABLE = "public, max-age=31536000, immutable"
# Always revalidated: the page names every other asset's version, and the worker URL is fixed.
REVALIDATED = ("index.html", "sw.js")
ASSET_META = re.compile(r'(<meta\b[^>]*?\bname="sessionholic-assets"[^>]*?\bcontent=")([^"]*)(")')
# The installation's browser names for app.js and theme-init.js (storage prefix, history key, titles).
INSTANCE_META = re.compile(r'(<meta\b[^>]*?\bname="sessionholic-instance"[^>]*?\bcontent=")([^"]*)(")')
# Page text named by the instance: (brand key, element pattern with the text in group 2, attribute?).
# A value equal to the public default leaves the page as is; a changed value whose element is
# missing stops rendering rather than serving public names.
_WORDMARK = '<div class="wordmark"><img class="brand-icon" src="/icon.svg" alt="" /> '
PAGE_TEXT = (
    ("shortName", re.compile(r'(<meta name="apple-mobile-web-app-title" content=")([^"]*)(")'), True),
    ("title", re.compile(r"(<title>)([^<]*)(</title>)"), False),
    ("shortName", re.compile("(" + re.escape(_WORDMARK) + ")([^<]*)(</div>)"), False),
    ("loginHeadline", re.compile("(" + re.escape(_WORDMARK) + r"[^<]*</div>\s*<h1>)([^<]*)(</h1>)"), False),
    ("loginLead", re.compile("(" + re.escape(_WORDMARK) + r"[^<]*</div>\s*<h1>[^<]*</h1>\s*<p>)([^<]*)(</p>)"), False),
    ("shortName", re.compile(r'(<span class="home-label">)([^<]*)(</span>)'), False),
)
TOKEN_HELP = re.compile(r"(<summary>접속 토큰 찾기</summary>\s*<p>)(.*?)(</p>)", re.S)
# Public product metadata, served only while brand.publicMeta is true.
PUBLIC_META = (re.compile(r'\n[ \t]*<meta name="application-name" content="[^"]*" />'),
               re.compile(r'\n[ \t]*<meta name="description" content="[^"]*" />'))
MANIFEST_TEXT = (("id", "web", "manifestId"), ("name", "brand", "manifestName"),
                 ("short_name", "brand", "shortName"), ("description", "brand", "description"))
# The service worker's cache is `<cachePrefix>shell-<sha8 of the asset sources>`, so any
# asset change installs a new worker that drops the older caches with the same prefix.
SW_CACHE = re.compile(r'^(const CACHE = )("[^"\n]*")(;)$', re.M)
SW_PREFIX = re.compile(r'(\.filter\(\(key\) => key\.startsWith\()("[^"\n]*")(\) && key !== CACHE\))')
SW_HEADER = re.compile(r"^(// )(Sessionholic)( caches only public static assets\.)", re.M)
SW_PRIVATE_SUBJECT = "A private PWA"
RENDERED = ("manifest.webmanifest", "sw.js")
# The app icons an installation may replace with its own (instance brand.iconDir).
ICON_FILES = ("icon.svg", "icon-192.png", "icon-512.png", "icon-maskable-512.png")
ICON_LIMIT = 2 * 1024 * 1024
ASSET_REF = re.compile(r'\b(src|href)="(/[^"?#]*)"')
# A stalled event-stream reader is dropped after this many seconds of a blocked write.
STREAM_WRITE_TIMEOUT = 30
# Board identity of resident watchers: in their shell command and their lock file name.
BOARD_ID = re.compile(r"^[0-9a-f]{8,32}$")
# Reads `<byte length>\n<program>` from stdin and runs it; the rest of stdin stays for pings.
WATCH_LOADER = ('import sys;b=sys.stdin.buffer;n=int(b.readline());'
                'exec(compile(b.read(n),"<collector>","exec"),{"__name__":"__main__"})')
# A watcher line (one full snapshot) longer than this ends the stream.
WATCH_LINE_LIMIT = 16 * 1024 * 1024
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; script-src 'self'; "
                               "connect-src 'self'; manifest-src 'self'; worker-src 'self'; "
                               "frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
}


def windows_launcher_setting(value):
    """`{label, choices: [{label, command, cwd}]}`: each command a program on a PC drive
    (C:\\…, not a network share) and literal arguments (no control characters, nothing
    PowerShell 5.1 would pass on altered), each cwd a folder on a PC drive (any name: it is
    not an argument). The whole menu must fit one remote command line."""
    from transfer import WINDOWS_COMMAND_LIMIT, windows_encoded_command, windows_launcher_script, windows_literal_argument
    bad = ValueError("PC 새 세션 선택지 형식이 올바르지 않습니다.")
    text = lambda v, limit: isinstance(v, str) and 0 < len(v) <= limit and not any(ord(c) < 32 for c in v)
    absolute = lambda v: text(v, 1024) and re.fullmatch(r"[A-Za-z]:[\\/].*", v) is not None
    # Only a program and its arguments pass through PowerShell's native argument quoting.
    argument = lambda v, limit: text(v, limit) and windows_literal_argument(v)
    if not isinstance(value, dict) or set(value) - {"label", "choices"}:
        raise bad
    label, choices = value.get("label", "새 세션"), value.get("choices")
    if not text(label, 64) or not isinstance(choices, list) or not 1 <= len(choices) <= 12:
        raise bad
    result = []
    for choice in choices:
        if (not isinstance(choice, dict) or set(choice) - {"label", "command", "cwd"} or not text(choice.get("label"), 64)
                or not isinstance(choice.get("command"), list) or not 1 <= len(choice["command"]) <= 16
                or not absolute(choice["command"][0]) or not argument(choice["command"][0], 1024)
                or not all(argument(arg, 4096) for arg in choice["command"][1:])
                or "cwd" in choice and not absolute(choice["cwd"])):
            raise bad
        result.append({"label": choice["label"], "command": list(choice["command"]),
                       **({"cwd": choice["cwd"]} if "cwd" in choice else {})})
    launcher = {"label": label, "choices": result}
    if len(windows_encoded_command(windows_launcher_script(launcher))) > WINDOWS_COMMAND_LIMIT:
        raise ValueError("PC 새 세션 선택지가 너무 많거나 깁니다.")
    return launcher


def load_hosts(path):
    hosts = []
    path = settings.safe_path(path, allow_missing=True)
    if not Path(path).exists() and Path(path) == DEFAULT_HOSTS:
        return [{"name": "local", "label": "이 기기", "local": True, "python": "/usr/bin/python3", "ssh": None}]
    if Path(path).is_symlink() or Path(path).stat().st_size > 65536:
        raise ValueError("기기 설정 파일이 안전하지 않거나 너무 큽니다.")
    rows = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(rows, list) or not 1 <= len(rows) <= 16:
        raise ValueError("기기 설정은 1~16개 항목의 JSON 목록이어야 합니다.")
    for row in rows:
        if (not isinstance(row, dict) or set(row) - {"name", "label", "local", "ssh", "python", "platform", "monitorOnly", "launcher"}
                or type(row.get("local", False)) is not bool or type(row.get("monitorOnly", False)) is not bool
                or not isinstance(row.get("name"), str)
                or not isinstance(row.get("python") or "/usr/bin/python3", str)
                or not isinstance(row.get("label", row["name"]), str)
                or len(row.get("label", row["name"]).encode()) > 256):
            raise ValueError("기기 설정 형식이 올바르지 않습니다.")
        platform = row.get("platform", "posix")
        if platform not in ("posix", "windows") or platform == "windows" and row.get("local"):
            raise ValueError("기기의 운영체제 설정을 확인해 주세요.")
        name, python = row.get("name", ""), row.get("python") or ("python.exe" if platform == "windows" else "/usr/bin/python3")
        if not NAME.fullmatch(name):
            raise ValueError("기기 이름이 올바르지 않습니다.")
        if not row.get("local") and (not isinstance(row.get("ssh"), str) or not NAME.fullmatch(row["ssh"])):
            raise ValueError("SSH 별칭이 올바르지 않습니다.")
        valid_python = PYTHON_PATH.fullmatch(python) if platform != "windows" else (
            python == "python.exe" or re.fullmatch(r"[A-Za-z]:[\\/][A-Za-z0-9_ .\\/-]{1,220}[\\/]python\.exe", python, re.I)
            and ".." not in re.split(r"[\\/]", python))
        if not valid_python:
            raise ValueError("Python 실행 경로가 올바르지 않습니다.")
        hosts.append({"name": name, "label": row.get("label") or name, "local": bool(row.get("local")),
                      "ssh": row.get("ssh"), "python": python})
        if platform == "windows":
            hosts[-1]["platform"] = "windows"
        if "launcher" in row:
            # A Mac reads its own config.json launcher; a PC's 새 세션 choices live here.
            if platform != "windows":
                raise ValueError("기기 설정의 새 세션 선택지는 Windows 기기에만 둘 수 있습니다.")
            hosts[-1]["launcher"] = windows_launcher_setting(row["launcher"])
        if row.get("monitorOnly"):
            # Only its hardware is read (설정 `hardware`): no sessions, terminals or launches.
            if row.get("local"):
                raise ValueError("이 보드의 기기는 모니터링 전용으로 둘 수 없습니다.")
            hosts[-1]["monitorOnly"] = True
    if len({h["name"] for h in hosts}) != len(hosts):
        raise ValueError("기기 이름이 중복됩니다.")
    if sum(bool(h["local"]) for h in hosts) > 1:
        raise ValueError("로컬 기기는 한 항목만 등록할 수 있습니다.")
    if all(h.get("monitorOnly") for h in hosts):
        raise ValueError("세션을 수집할 기기가 하나 이상 있어야 합니다.")
    return hosts


def _control_prefix(directory):
    prefix = str(directory) + "/cm-"
    if not CONTROL_PREFIX.fullmatch(prefix) or len(os.fsencode(prefix)) + 40 + 17 >= SOCKET_PATH_LIMIT:
        return None
    return prefix


def ssh_control_dir(state_dir):
    """`<state_dir>/ssh`, or a private `/tmp/<instance name>-<uid>` when that is too long.

    ssh expands %C to a 40 character hash and first binds a master socket at
    `<path>.<16 random characters>`, so that longest form must fit the macOS
    104 byte socket path (including NUL). Paths ssh would re-tokenize are refused.
    A typical home such as /Users/<name>/.local/state/sessionholic is too long
    for names over five characters, hence the short per-user fallback.
    """
    if not state_dir:
        return None
    preferred = Path(state_dir).expanduser().absolute() / "ssh"
    if _control_prefix(preferred):
        return preferred
    fallback = SSH_FALLBACK_ROOT / ("%s-%d" % (SSH_FALLBACK_NAME, os.getuid()))
    return fallback if _control_prefix(fallback) else None


def ssh_control_path(state_dir):
    """Pure path rule for shared SSH connections: `<socket dir>/cm-%C`, or None."""
    directory = ssh_control_dir(state_dir)
    return _control_prefix(directory) + "%C" if directory else None


def prepare_ssh_control_dir(state_dir):
    """Create the private socket folder; a failure only disables connection sharing."""
    directory = ssh_control_dir(state_dir)
    if directory is None:
        return
    try:
        directory.mkdir(mode=0o700, exist_ok=True)
        info = os.lstat(directory)
        if stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid():
            os.chmod(directory, 0o700)
    except OSError:
        pass


def ssh_control_options(state_dir):
    """`ssh -o` options reusing one connection per host for 60 idle seconds, or [].

    Without a state folder, a prepared 0700 socket folder owned by this user, or a
    path within the socket limit, ssh runs exactly as before without sharing.
    """
    path = ssh_control_path(state_dir)
    if path is None:
        return []
    try:
        info = os.lstat(Path(path).parent)
    except OSError:
        return []
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        return []
    return ["-o", "ControlMaster=auto", "-o", "ControlPersist=60", "-o", "ControlPath=" + path]


def ssh_command(host, remote, state_dir=None):
    return (["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6", "-o", "ServerAliveInterval=5"]
            + ssh_control_options(state_dir) + ["--", host["ssh"], remote])


def collector_command(host, args, state_dir=None):
    """Local hosts run the file; SSH hosts read it from stdin so nothing is left on the remote."""
    if host["local"]:
        return [sys.executable, "-I", str(COLLECTOR)] + list(args)
    if host.get("platform") == "windows":
        from transfer import ps_quote as quote
        script = "$ErrorActionPreference='Stop'; $env:PYTHONIOENCODING='utf-8'; & " + " ".join(
            quote(str(value)) for value in [host.get("python") or "python.exe", "-I", "-"] + list(args)) + "; exit $LASTEXITCODE"
        encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
        return ssh_command(host, "powershell.exe -NoProfile -NonInteractive -EncodedCommand " + encoded, state_dir)
    remote = (f"PATH={REMOTE_PATH} {shlex.quote(host['python'])} -I - "
              + " ".join(shlex.quote(a) for a in args))
    return ssh_command(host, remote, state_dir)


def remote_prelude():
    """Modules for a remote Python's stdin, from this reviewed bundle rather than a remote
    Python path: `instance` carrying the board's names (the remote host never reads its own
    instance file), then `settings` and the optional `agent_router` adapter. Sources are
    ASCII literals: Python 3.9 rejects a UTF-8 character split across its 8KiB read of a
    long stdin line."""
    names = (HERE / "instance.py").read_text(encoding="utf-8")
    module = (HERE / "settings.py").read_text(encoding="utf-8")
    router = (HERE / "agent_router.py").read_text(encoding="utf-8")
    return ("import types,sys\nm=types.ModuleType('instance')\nm.INJECTED=" + ascii(instance.remote_blob())
            + "\nexec(" + ascii(names) + ",m.__dict__)\nsys.modules['instance']=m\n"
            "m=types.ModuleType('settings')\nexec(" + ascii(module) + ",m.__dict__)\nsys.modules['settings']=m\n"
            "m=types.ModuleType('agent_router')\nexec(" + ascii(router) + ",m.__dict__)\nsys.modules['agent_router']=m\n")


def remote_program():
    """The collector as one self-contained program for a remote Python's stdin."""
    return (b"from __future__ import annotations\n" + remote_prelude().encode()
            + COLLECTOR.read_bytes().replace(b"from __future__ import annotations\n", b"", 1))


def watch_command(host, board_id, state_dir=None):
    """`collector.py watch` for one host. A remote watcher reads its program from stdin as
    `<byte length>\\n<program>` and keeps reading stdin for pings, so nothing is left on disk."""
    if host.get("platform") == "windows":
        raise ValueError("Windows 기기는 제한된 주기의 목록 수집을 사용합니다.")
    if not isinstance(board_id, str) or not BOARD_ID.fullmatch(board_id):
        raise ValueError("보드 식별자가 올바르지 않습니다.")
    args = ["watch", "--board", board_id]
    if host["local"]:
        return [sys.executable, "-I", str(COLLECTOR)] + args
    remote = (f"PATH={REMOTE_PATH} {shlex.quote(host['python'])} -I -c {shlex.quote(WATCH_LOADER)} "
              + " ".join(args))
    return ssh_command(host, remote, state_dir)


def start_watch(host, board_id, state_dir=None):
    """(process, bytes to write first) of one host's watcher; its stderr is forwarded to
    this log in a few lines (HostStream, forward_watch_errors).

    A remote watcher's program is read before ssh starts: a file that cannot be read
    leaves no ssh process behind."""
    command = watch_command(host, board_id, state_dir)
    preface = None
    if not host["local"]:
        program = remote_program()
        preface = str(len(program)).encode() + b"\n" + program
    process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return process, preface


WATCH_ERROR_LINES = 20
WATCH_ERROR_WINDOW = 600


def forward_watch_errors(name, stream):
    """A watcher's stderr (watch_log lines: an error's type and first line, or ssh's own
    words) into this log, at most WATCH_ERROR_LINES per WATCH_ERROR_WINDOW seconds; the
    rest is read and dropped so the pipe never fills."""
    from launch import scrub_text
    sent = []
    try:
        for raw in iter(lambda: stream.readline(4096), b""):
            now = time.monotonic()
            sent = [moment for moment in sent if now - moment < WATCH_ERROR_WINDOW]
            if len(sent) >= WATCH_ERROR_LINES:
                continue
            text = scrub_text(raw.decode("utf-8", "replace").strip())[:300]
            if text:
                sent.append(now)
                sys.stderr.write(f"{LOG_PREFIX}: 상주 수집기 {name}: {text}\n")
    except (OSError, ValueError):
        pass
    finally:
        try:
            stream.close()
        except OSError:
            pass


def run_collector(host, args, timeout, state_dir=None):
    stdin = None
    if not host["local"]:
        # Remote stdin remains a single self-contained program.
        stdin = WINDOWS_COLLECTOR.read_bytes() if host.get("platform") == "windows" else remote_program()
    try:
        done = subprocess.run(collector_command(host, args, state_dir), input=stdin, capture_output=True,
                              timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError("응답 시간 초과") from None
    except OSError:
        raise RuntimeError("수집기를 실행하지 못했습니다") from None
    if done.returncode != 0:
        error = RuntimeError("SSH 연결 실패" if done.returncode == 255 else f"수집기 오류 (exit {done.returncode})")
        # For the log only (Board.poll), scrubbed and cut: the last thing the collector or ssh said.
        from launch import scrub_text
        tail = (done.stderr or b"").decode("utf-8", "replace").strip().splitlines()
        error.detail = scrub_text(tail[-1])[:300] if tail else ""
        raise error
    try:
        result = json.loads(done.stdout)
    except ValueError:
        raise RuntimeError("수집기 응답 형식 오류") from None
    if not isinstance(result, dict):
        raise RuntimeError("수집기 응답 형식 오류")
    if args and args[0] == "snapshot" and result.get("error"):
        raise RuntimeError("세션 목록을 읽지 못했습니다. 마지막 기록은 유지됩니다.")
    return result


def run_hardware(host, state_dir=None, timeout=20, policy_edit=None):
    """Run the same hardware helper here or over SSH, on a Mac or Windows alike."""
    args = []
    if policy_edit is not None:
        # Base64 keeps the request a single literal argument in both shells, including PowerShell.
        args = ["edit-agent-policy", base64.b64encode(json.dumps(policy_edit, ensure_ascii=False).encode()).decode("ascii")]
    if host["local"]:
        command, stdin = [sys.executable, "-I", str(HARDWARE), *args], None
    else:
        command, stdin = collector_command(host, args, state_dir), HARDWARE.read_bytes()
    try:
        done = subprocess.run(command, input=stdin, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        if policy_edit is not None:
            return {"status": 504}
        raise RuntimeError("응답 시간 초과") from None
    except OSError:
        if policy_edit is not None:
            return {"status": 503}
        raise RuntimeError("기기 정보를 읽지 못했습니다") from None
    if done.returncode != 0:
        if policy_edit is not None:
            return {"status": 504 if done.returncode == 124 else 503}
        raise RuntimeError("SSH 연결 실패" if done.returncode == 255 else "기기 정보를 읽지 못했습니다")
    try:
        result = json.loads(done.stdout)
    except ValueError:
        if policy_edit is not None:
            return {"status": 503}
        raise ValueError("기기 정보 형식이 올바르지 않습니다.") from None
    if policy_edit is not None:
        return result if isinstance(result, dict) else {"status": 503}
    if not isinstance(result, dict) or result.get("error"):
        raise ValueError("기기 정보를 읽지 못했습니다.")
    return result


def run_cli_status(host, state_dir=None, timeout=20):
    """Only the sidecar's snapshot reader; HTTP never invokes its updater."""
    if host["local"]:
        command, stdin = [sys.executable, "-I", str(CLI_MAINTENANCE), "snapshot"], None
    else:
        command, stdin = collector_command(host, [], state_dir), CLI_MAINTENANCE.read_bytes()
    try:
        done = subprocess.run(command, input=stdin, capture_output=True, timeout=timeout)
        if done.returncode:
            raise RuntimeError("CLI 상태 연결 실패")
        return json.loads(done.stdout)
    except (OSError, subprocess.TimeoutExpired, ValueError):
        raise RuntimeError("CLI 상태를 읽지 못했습니다") from None


def scrub_payload(value):
    from launch import scrub_text
    if isinstance(value, list):
        return [scrub_payload(item) for item in value]
    if isinstance(value, dict):
        # progress: 에이전트 진행 문구(웹 검색어 원문이 들어갈 수 있다). ask: 대화 기록의 Claude 질문.
        return {key: scrub_text(item) if key in ("text", "title", "snippet", "account", "error", "progress") and isinstance(item, str)
                else scrub_ask(item) if key == "ask" else scrub_payload(item) for key, item in value.items()}
    return value


def scrub_ask(ask):
    """A transcript's AskUserQuestion record (collector.ask_questions) with every text redacted
    like messages, or None when it is not that shape (an older or foreign host)."""
    from launch import scrub_text
    if not isinstance(ask, dict) or ask.get('status') not in ('open', 'answered', 'declined'):
        return None
    questions = ask.get('questions')
    if not isinstance(questions, list) or not 1 <= len(questions) <= 4:
        return None
    out = []
    for question in questions:
        if (not isinstance(question, dict) or not isinstance(question.get('question'), str)
                or not isinstance(question.get('options'), list) or not 1 <= len(question['options']) <= 8):
            return None
        options = []
        for option in question['options']:
            if not isinstance(option, dict) or not isinstance(option.get('label'), str):
                return None
            options.append({'label': scrub_text(option['label'][:400]),
                            'description': scrub_text(str(option.get('description') or '')[:400])})
        shown = {'header': scrub_text(str(question.get('header') or '')[:400]),
                 'question': scrub_text(question['question'][:400]),
                 'multiSelect': question.get('multiSelect') is True, 'options': options}
        if isinstance(question.get('answer'), str):
            shown['answer'] = scrub_text(question['answer'][:400])
        out.append(shown)
    return {'status': ask['status'], 'questions': out}


# A write to a client that already left.
CLIENT_GONE = (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)
SOCKET_DISCONNECTED = {errno.EPIPE, errno.ECONNRESET, errno.ECONNABORTED, errno.ENOTCONN}
if sys.platform == "darwin":
    SOCKET_DISCONNECTED.add(errno.EPROTOTYPE)


class RequestBodyDisconnected(ConnectionAbortedError):
    """Client socket closed while reading an HTTP request body."""
# launchd appends this server's stdout and stderr to files it never rotates (every request
# writes a line); past this size such a file is rotated (rotate_own_logs), checked this often.
LOG_ROTATE_BYTES = 20 * 1024 * 1024
LOG_ROTATE_SECONDS = 1800
# What <name>.1 keeps of a rotated log: its end.
LOG_KEEP_BYTES = 5 * 1024 * 1024
# Held while a line goes through LogStream and while rotate_own_logs copies and empties that
# file: a line written between the copy and the truncation would be in neither.
LOG_LOCK = threading.RLock()


class LogStream:
    """sys.stdout or sys.stderr whose writes wait for a rotation in progress (main installs
    it). Only writes through it wait: a child process that inherited the descriptor does not."""
    def __init__(self, stream):
        self.stream = stream

    def write(self, text):
        with LOG_LOCK:
            return self.stream.write(text)

    def writelines(self, lines):
        with LOG_LOCK:
            return self.stream.writelines(lines)

    def flush(self):
        with LOG_LOCK:
            return self.stream.flush()

    def __getattr__(self, name):
        return getattr(self.stream, name)


def rotate_own_logs(state_dir, limit=LOG_ROTATE_BYTES):
    """A *.log file in the state folder that is this process's stdout or stderr (same file),
    opened for append and over `limit`, keeps its last LOG_KEEP_BYTES in <name>.1 (replacing
    the previous copy) and is emptied in place: an append-only writer simply goes on at the
    new end. A copy that fails (a full disk) is removed and the log is emptied anyway, so
    the rotation frees space rather than taking more. Returns the names rotated; anything
    unclear (another file, no append mode) is left alone."""
    rotated = []
    try:
        candidates = [path for path in Path(state_dir).glob("*.log") if path.is_file() and not path.is_symlink()]
    except OSError:
        return rotated
    for fd, stream in ((1, sys.stdout), (2, sys.stderr)):
        try:
            info = os.fstat(fd)
            append = fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_APPEND
        except OSError:
            continue
        if not stat.S_ISREG(info.st_mode) or not append or info.st_size <= limit:
            continue
        for path in candidates:
            try:
                same = os.path.samestat(os.stat(path), info)
            except OSError:
                continue
            if not same:
                continue
            kept = path.with_name(path.name + ".1")
            with LOG_LOCK:
                try:
                    stream.flush()
                except (OSError, ValueError):
                    pass
                try:
                    with open(path, "rb") as source, open(kept, "wb") as target:
                        source.seek(max(0, info.st_size - LOG_KEEP_BYTES))
                        shutil.copyfileobj(source, target)
                except OSError:
                    try:
                        kept.unlink()
                    except OSError:
                        pass
                try:
                    os.ftruncate(fd, 0)
                    rotated.append(path.name)
                except OSError:
                    pass
            break
    return rotated


def unavailable_message(exc, usual="실행 연결을 준비하지 못했어요. 설정을 확인해 주세요."):
    """What a 503 says: a full disk by name (state writes fail with it), else the usual."""
    if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
        return "보드 기기의 디스크가 가득 차 상태를 저장하지 못했어요. 디스크 공간을 확보해 주세요."
    return usual


def rotate_logs_forever(state_dir, every=LOG_ROTATE_SECONDS):
    while True:
        for name in rotate_own_logs(state_dir):
            sys.stderr.write(f"{LOG_PREFIX}: 로그 {name}이 {LOG_ROTATE_BYTES // (1024 * 1024)}MB를 넘어 {name}.1로 옮기고 비웠습니다.\n")
        time.sleep(every)


def log_failure(context, exc):
    """Record where an unexpected error happened without echoing payload text."""
    frames = "".join(traceback.format_tb(exc.__traceback__))
    sys.stderr.write(f"{LOG_PREFIX}: {context} 중 예상하지 못한 오류 ({type(exc).__name__})\n{frames}")


def accepts_gzip(header):
    """True when Accept-Encoding lists gzip with a non-zero quality."""
    for item in (header or "").split(","):
        name, _, params = item.partition(";")
        if name.strip().lower() != "gzip":
            continue
        quality = 1.0
        for param in params.split(";"):
            key, _, value = param.partition("=")
            if key.strip().lower() == "q":
                try:
                    quality = float(value.strip())
                except ValueError:
                    quality = 0.0
        return quality > 0
    return False


def etag_matches(header, etag):
    for item in (header or "").split(","):
        item = item.strip()
        if item.startswith("W/"):
            item = item[2:]
        if item in ("*", etag):
            return True
    return False


def _fill(text, pattern, value, what):
    """Replace group 2 of the one match of `pattern`; anything else is an error."""
    found = list(pattern.finditer(text))
    if len(found) != 1:
        raise ValueError("화면 파일에서 %s 위치를 찾지 못했습니다. 설치 파일을 확인해 주세요." % what)
    return text[:found[0].start(2)] + value + text[found[0].end(2):]


def _help_html(text, current):
    """Escaped help lines in place of `current`; `code` spans become <code>, and a
    multi-line paragraph keeps its source indentation."""
    def line(value):
        return "".join(html.escape(part, quote=False) if index % 2 == 0
                       else "<code>%s</code>" % html.escape(part, quote=False)
                       for index, part in enumerate(value.split("`")))
    lines = [line(value) for value in text.split("\n")]
    if "\n" not in current:
        return " ".join(lines)
    indent = re.match(r"[ \t]*", current.split("\n", 1)[1]).group(0)
    return "\n" + "".join(indent + value + "\n" for value in lines) + current[current.rfind("\n") + 1:]


def page_names(names=None):
    """What app.js and theme-init.js read from the page's instance meta."""
    names = names if names is not None else NAMES
    return {"title": names["brand"]["title"], "shortName": names["brand"]["shortName"],
            "storagePrefix": names["web"]["storagePrefix"], "historyKey": names["web"]["historyKey"],
            "cachePrefix": names["web"]["cachePrefix"], "attachmentsDir": names["remote"]["attachmentsDir"]}


def render_page(text, names=None):
    """index.html with this installation's names (before asset versions are filled in)."""
    names = names if names is not None else NAMES
    brand, public = names["brand"], instance.defaults()["brand"]
    for key, pattern, attribute in PAGE_TEXT:
        if brand[key] != public[key]:
            text = _fill(text, pattern, html.escape(brand[key], quote=attribute), key)
    if brand["loginTokenHelp"] != public["loginTokenHelp"]:
        found = list(TOKEN_HELP.finditer(text))
        current = found[0].group(2) if len(found) == 1 else ""
        text = _fill(text, TOKEN_HELP, _help_html(brand["loginTokenHelp"], current), "loginTokenHelp")
    if not brand["publicMeta"]:
        for pattern in PUBLIC_META:
            text, count = pattern.subn("", text)
            if count != 1:
                raise ValueError("화면 파일에서 공개 메타데이터 위치를 찾지 못했습니다. 설치 파일을 확인해 주세요.")
    filled = html.escape(json.dumps(page_names(names), ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                         quote=True)
    if INSTANCE_META.search(text):
        text = _fill(text, INSTANCE_META, filled, "sessionholic-instance")
    elif page_names(names) != page_names(instance.defaults()):
        raise ValueError("화면 파일에 인스턴스 이름 메타가 없습니다. 설치 파일을 확인해 주세요.")
    return text


def render_manifest(text, names=None):
    """manifest.webmanifest with this installation's id, names and description."""
    names = names if names is not None else NAMES
    public = instance.defaults()
    for field, section, key in MANIFEST_TEXT:
        if names[section][key] != public[section][key]:
            pattern = re.compile(r'^([ \t]*"%s":[ \t]*)("(?:[^"\\\n]|\\.)*")' % field, re.M)
            text = _fill(text, pattern, json.dumps(names[section][key], ensure_ascii=False), "manifest " + field)
    return text


def shell_cache_name(sources, names=None):
    """`<cachePrefix>shell-<sha8>` over the asset sources (path -> sha8 of the file)."""
    names = names if names is not None else NAMES
    digest = hashlib.sha256(json.dumps(sources, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return names["web"]["cachePrefix"] + "shell-" + digest[:8]


def render_service_worker(text, cache, names=None):
    """sw.js with its cache name and the prefix of the older caches it removes."""
    names = names if names is not None else NAMES
    public = instance.defaults()
    if SW_CACHE.search(text):
        text = _fill(text, SW_CACHE, json.dumps(cache), "CACHE")
    elif names["web"]["cachePrefix"] != public["web"]["cachePrefix"]:
        raise ValueError("화면 파일에서 CACHE 위치를 찾지 못했습니다. 설치 파일을 확인해 주세요.")
    if names["web"]["cachePrefix"] != public["web"]["cachePrefix"]:
        text = _fill(text, SW_PREFIX, json.dumps(names["web"]["cachePrefix"]), "cachePrefix")
    if not names["brand"]["publicMeta"]:
        text = _fill(text, SW_HEADER, SW_PRIVATE_SUBJECT, "service worker header")
    return text


class StaticAssets:
    """Public web files with their hashes and gzip bodies, cached by (name, mtime_ns, size).

    Only public assets are cached. index.html, manifest.webmanifest and sw.js are rendered
    with this installation's names (and the page with the current asset versions), so their
    hashes are taken over the rendered bytes.
    """
    def __init__(self, root=WEB, names=None):
        self.root = Path(root)
        self.names = names if names is not None else NAMES
        self.lock = threading.Lock()
        self.files, self.rendered, self.page = {}, {}, None

    @staticmethod
    def build(name, body):
        digest = hashlib.sha256(body).hexdigest()
        packed = None
        if Path(name).suffix in COMPRESSIBLE and len(body) >= GZIP_MIN:
            packed = gzip.compress(body, compresslevel=9, mtime=0)
            if len(packed) >= len(body):
                packed = None
        return {"body": body, "gzip": packed, "sha8": digest[:8], "etag": digest[:16]}

    def icon_override(self, name):
        """This installation's own icon file (brand.iconDir) for one of ICON_FILES, else None:
        a regular file owned by this user, through no link, at most ICON_LIMIT bytes."""
        folder = self.names["brand"].get("iconDir") if name in ICON_FILES else None
        if not folder:
            return None
        try:
            path = instance.safe_path(Path(folder).expanduser() / name)
            info = path.stat()
        except (ValueError, OSError):
            return None
        return path if stat.S_ISREG(info.st_mode) and 0 < info.st_size <= ICON_LIMIT else None

    def source(self, name):
        """One file exactly as installed (an icon: this installation's own, when it has one)."""
        if not STATIC.fullmatch(name):
            return None
        path = self.icon_override(name) or self.root / name
        try:
            info = path.stat()
        except OSError:
            return None
        if not stat.S_ISREG(info.st_mode):
            return None
        key = (str(path), info.st_mtime_ns, info.st_size)
        with self.lock:
            cached = self.files.get(name)
        if cached and cached[0] == key:
            return cached[1]
        try:
            body = path.read_bytes()
        except OSError:
            return None
        entry = self.build(name, body)
        with self.lock:
            self.files[name] = (key, entry)
        return entry

    def file(self, name):
        """One file as served: the manifest and the service worker carry this installation's names."""
        entry = self.source(name)
        if entry is None or name not in RENDERED:
            return entry
        cache = shell_cache_name(self.sources(), self.names) if name == "sw.js" else None
        key = (entry["etag"], cache)
        with self.lock:
            cached = self.rendered.get(name)
        if cached and cached[0] == key:
            return cached[1]
        text = entry["body"].decode("utf-8")
        body = (render_service_worker(text, cache, self.names) if name == "sw.js"
                else render_manifest(text, self.names))
        rendered = self.build(name, body.encode("utf-8"))
        with self.lock:
            self.rendered[name] = (key, rendered)
        return rendered

    def names_served(self):
        names = []
        for folder, prefix in ((self.root, ""), (self.root / "vendor", "vendor/")):
            try:
                names.extend(prefix + item for item in sorted(os.listdir(folder)) if STATIC.fullmatch(prefix + item))
            except OSError:
                continue
        return names

    def sources(self):
        """{"/app.js": "<sha8>", ...} of the installed files, before any rendering."""
        result = {}
        for name in self.names_served():
            entry = self.source(name)
            if entry is not None:
                result["/" + name] = entry["sha8"]
        return result

    def manifest(self):
        """{"/app.js": "<sha8>", ...} for every servable file under web/, as served."""
        result = {}
        for name in self.names_served():
            entry = self.file(name)
            if entry is not None:
                result["/" + name] = entry["sha8"]
        return result

    def index(self):
        template = self.source("index.html")
        if template is None:
            return None
        manifest = self.manifest()
        key = (template["etag"], tuple(sorted(manifest.items())))
        with self.lock:
            if self.page is not None and self.page[0] == key:
                return self.page[1]
        text = render_page(template["body"].decode("utf-8"), self.names)
        filled = html.escape(json.dumps(manifest, sort_keys=True, separators=(",", ":")), quote=True)
        text = ASSET_META.sub(lambda match: match.group(1) + filled + match.group(3), text, count=1)

        def versioned(match):
            path = match.group(2)
            if path in manifest and path[1:] not in REVALIDATED:
                return '%s="%s?v=%s"' % (match.group(1), path, manifest[path])
            return match.group(0)
        entry = self.build("index.html", ASSET_REF.sub(versioned, text).encode("utf-8"))
        with self.lock:
            self.page = (key, entry)
        return entry

    def check(self):
        """Render the page, manifest and worker once; a missing or unfillable file is an error."""
        for name in RENDERED:
            if self.file(name) is None:
                raise ValueError("화면 파일 %s을 찾지 못했습니다. 설치 파일을 확인해 주세요." % name)
        if self.index() is None:
            raise ValueError("화면 파일 index.html을 찾지 못했습니다. 설치 파일을 확인해 주세요.")
        # The public names leave sw.js as it is, but its cache name always follows the
        # assets: a worker without its one CACHE line would keep serving an old shell.
        if len(SW_CACHE.findall(self.source("sw.js")["body"].decode("utf-8"))) != 1:
            raise ValueError("화면 파일 sw.js에서 CACHE 위치를 찾지 못했습니다. 설치 파일을 확인해 주세요.")


class HostStream:
    """One host's resident `collector.py watch` process.

    Its own thread starts the process, reads its JSON lines and hands snapshots to the
    board; the board's live manager pings it and ends it. It stays registered on the
    board until its process is gone, so a host never has two watchers at once.
    """
    def __init__(self, board, host):
        self.board, self.host, self.name = board, host, host["name"]
        self.process = None
        self.write_lock = threading.Lock()
        self.began = time.monotonic()
        self.last_line = self.began
        self.next_ping = self.began + board.live_ping
        self.delivered = False
        self.stopping = False
        self.thread = threading.Thread(target=self.run, daemon=True, name=THREAD_PREFIX + "-live-" + self.name)

    def send(self, line, wait=False):
        """Write one control line; a busy or closed pipe skips it."""
        if not (self.write_lock.acquire(timeout=1.0) if wait else self.write_lock.acquire(blocking=False)):
            return False
        try:
            process = self.process
            if process is None or process.stdin is None:
                return False
            process.stdin.write(line)
            process.stdin.flush()
            return True
        except (OSError, ValueError):
            return False
        finally:
            self.write_lock.release()

    def run(self):
        reason = "eof"
        hello = False
        from collector import WATCH_PROTO
        try:
            process, preface = self.board.streamer(self.host)
            with self.write_lock:
                self.process = process
            errors = getattr(process, "stderr", None)
            if errors is not None:
                threading.Thread(target=forward_watch_errors, args=(self.name, errors), daemon=True,
                                 name=THREAD_PREFIX + "-live-err-" + self.name).start()
            if self.stopping:
                return
            if preface:
                with self.write_lock:
                    process.stdin.write(preface)
                    process.stdin.flush()
            while True:
                line = process.stdout.readline(WATCH_LINE_LIMIT)
                if not line:
                    break
                if not line.endswith(b"\n"):
                    reason = "overflow"
                    break
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(message, dict):
                    continue
                self.last_line = time.monotonic()
                if message.get('type') == 'hello':
                    if type(message.get('proto')) is not int or message['proto'] != WATCH_PROTO:
                        reason = 'protocol'
                        break
                    hello = True
                    continue
                if not hello:
                    reason = 'protocol'
                    break
                if message.get("type") == "snapshot" and isinstance(message.get("data"), dict):
                    self.board.apply_live(self, message["data"])
                elif message.get("type") == "busy":
                    # The same board's previous watcher still holds that host.
                    reason = "busy"
                    break
        except Exception as exc:
            reason = "error"
            if not isinstance(exc, (OSError, ValueError)):
                log_failure("상주 수집기 연결", exc)
        finally:
            self.reap()
            self.board.stream_ended(self, reason)

    def reap(self):
        """stdin EOF lets the watcher say bye; then terminate, then kill. Never left running."""
        process = self.process
        if process is None:
            return
        with self.write_lock:
            self.close_input(process)
        for action in (None, "terminate", "kill"):
            try:
                if action:
                    getattr(process, action)()
                process.wait(timeout=self.board.live_exit_wait)
                break
            except subprocess.TimeoutExpired:
                continue
            except OSError:
                break
        try:
            if process.stdout is not None:
                process.stdout.close()
        except (OSError, ValueError):
            pass

    def end(self, force=False):
        """Make a silent watcher's output end; its thread then reaps it as a failure."""
        process = self.process
        if process is not None:
            try:
                process.kill() if force else process.terminate()
            except OSError:
                pass

    @staticmethod
    def close_input(process):
        try:
            if process.stdin is not None:
                process.stdin.close()
        except (OSError, ValueError):
            pass

    def stop(self):
        """An intended stop: not a failure, no fallback collection."""
        self.stopping = True
        process = self.process
        if process is not None:
            if self.write_lock.acquire(blocking=False):
                try:
                    self.close_input(process)
                finally:
                    self.write_lock.release()
            else:
                # Still sending its program: closing that pipe would wait for the write.
                self.end()
        for force in (None, False, True):
            if force is not None:
                self.end(force)
            if self.thread.ident is not None:
                self.thread.join(self.board.live_exit_wait)
            if not self.thread.is_alive():
                return


def _copy_snapshot(value):
    """Copy the JSON tree on publication without a memo lookup per scalar."""
    if type(value) is dict:
        return {k: _copy_snapshot(v) for k, v in value.items()}
    if type(value) is list:
        return [_copy_snapshot(v) for v in value]
    if value is None or type(value) in (str, int, float, bool):
        return value
    return copy.deepcopy(value)


class Board:
    """Visible-client driven collection.

    Hosts are collected in parallel, one collection per host at a time. A failed
    host is paused and retried automatically after an increasing backoff, or at
    once on an explicit refresh.

    While an event stream is open, each host also runs one resident watcher that
    prints a full snapshot whenever something changes; those snapshots take the same
    `changed()` path. The watchers stop a grace period after the last stream closes.
    """
    # A host that failed is tried again after these (seconds): a reconnected laptop shows as
    # connected within five minutes at most, while one that stays away costs one ssh attempt.
    RETRY_BACKOFF = (90, 180, 300)
    # Resident watcher restarts, apart from the one-shot collection backoff above.
    STREAM_BACKOFF = (5, 30, 120, 600)
    # Three failed watchers in a row, each within STREAM_HEALTHY of its start: pause it this long.
    STREAM_TRIP = 900
    STREAM_HEALTHY = 60.0

    def __init__(self, hosts, interval, runner=None, state_dir=None, streamer=None, live=True):
        self.hosts, self.interval = hosts, max(interval, 60)
        self.clock = time.time
        from runtime_observation import RuntimeObservations
        self.runtime_observations = RuntimeObservations(clock=lambda: self.clock())
        self.observation_revision = 0
        self.runtime_tokens = {}
        self.lock = threading.RLock()
        # Lock order: a host lock, then save_lock, then self.lock, then a change
        # listener's own lock; never the reverse.
        self.host_locks = {h["name"]: threading.Lock() for h in hosts}
        self.save_lock = threading.Lock()
        self.state = {h["name"]: {"name": h["name"], "label": h["label"], "ok": False,
                     "error": "아직 수집하지 않았어요", "data": None, "fetchedAt": None,
                     "durationMs": None, "paused": False, "refreshing": False, "live": False} for h in hosts}
        self.reads, self.attempted, self.backoff = {}, {}, {}
        self.state_dir = Path(state_dir) if state_dir else None
        self.runner = runner or (lambda host, args, timeout: run_collector(host, args, timeout, self.state_dir))
        # Resident watchers run on a real board, or with a streamer a caller hands in;
        # a board with its own runner (a fixture) never starts host processes by itself.
        if streamer is None and runner is None and live:
            streamer = lambda host: start_watch(host, self.live_board_id(), self.state_dir)  # noqa: E731
        self.streamer = streamer
        self.streams, self.stream_backoff, self.live_at, self.live_saved = {}, {}, {}, {}
        self.viewers, self.viewers_left = 0, None
        self.live_manager, self.live_closed, self.board_id = None, False, None
        self.live_wake = threading.Event()
        # Seconds; instance values so a test can shorten them.
        self.live_grace, self.live_ping, self.live_silence = 60.0, 10.0, 30.0
        self.live_tick, self.live_exit_wait = 0.5, 2.0
        # Kept reads are saved to conversations.json together, this long after the first
        # unsaved one (save_reads_later), never by the request that read them.
        self.reads_save_delay, self.reads_dirty, self.reads_saver = 5.0, False, None
        if self.state_dir:
            self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            prepare_ssh_control_dir(self.state_dir)
            try:
                cached = json.loads((self.state_dir / "snapshot.json").read_text())
                for row in cached.get("hosts", []):
                    if row["name"] in self.state and row.get("data"):
                        self.state[row["name"]].update(data=row["data"], fetchedAt=row.get("fetchedAt"),
                            error="저장된 목록 · 연결 확인 전")
            except (OSError, ValueError, KeyError, TypeError):
                pass
            try:
                saved_reads = json.loads((self.state_dir / "conversations.json").read_text())
                for entry in saved_reads[-128:]:
                    self.reads[tuple(entry["key"])] = (entry["at"], entry["data"])
            except (OSError, ValueError, KeyError, TypeError):
                pass
        # `version` rises within this process only when the published host state changes.
        self.version, self.listeners = 0, []
        self.retain_listed = None
        # The newest version a change other than a resident watcher's made (changed).
        self.urgent_version = 0
        self.signature = self.state_signature()

    def state_signature(self):
        with self.lock:
            from runtime_observation import semantic
            return hashlib.sha256(json.dumps(semantic(self.state), sort_keys=True, ensure_ascii=False,
                                             default=str).encode()).digest()

    def add_listener(self, callback):
        with self.lock:
            self.listeners.append(callback)

    def remove_listener(self, callback):
        with self.lock:
            self.listeners.remove(callback)

    def changed(self, force=False, live=False):
        """Announce host changes, or a committed board-only display change. A resident
        watcher's snapshot (live) may wait to be announced with the next ones; any other
        change (a collection that finished, a refresh, a label) is announced at once."""
        with self.lock:
            signature = self.state_signature()
            if signature == self.signature and not force:
                return
            self.signature = signature
            self.version += 1
            if not live:
                self.urgent_version = self.version
            for callback in list(self.listeners):
                try:
                    callback(self.version)
                except Exception as exc:
                    log_failure("변경 알림", exc)

    def start(self):
        # Kept for old callers; no background polling without a visible client.
        return None

    def poll(self, host, full=False):
        """One-shot collection; `full` also asks Codex to scan and repair its rollouts."""
        name = host["name"]
        # Only one collection per host; other hosts are collected concurrently.
        with self.host_locks[name]:
            started = self.clock()
            observation_request = self.runtime_observations.begin()
            update = {"ok": False, "paused": True, "error": "수집 결과를 처리하지 못했습니다."}
            detail = ""
            try:
                with self.lock:
                    self.state[name]["refreshing"] = True
                    self.attempted[name] = started
                    self.changed()
                data = scrub_payload(self.runner(host, ["snapshot", "--full"] if full else ["snapshot"], 45))
                update = {"ok": True, "paused": False, "error": None, "data": data,
                          "fetchedAt": int(self.clock())}
            except RuntimeError as exc:
                update = {"ok": False, "paused": True, "error": str(exc)}
                detail = getattr(exc, "detail", "")
            except Exception as exc:
                log_failure("기기 수집", exc)
            finally:
                # Every outcome clears `refreshing`, so manual retry is never blocked.
                finished = self.clock()
                update.update(durationMs=int((finished - started) * 1000), refreshing=False)
                with self.lock:
                    if self.live_at.get(name, started) > started:
                        # A resident watcher delivered newer data while this one ran.
                        update = {"ok": True, "durationMs": update["durationMs"], "refreshing": False}
                        self.state[name].update(durationMs=update["durationMs"], refreshing=False)
                    else:
                        if update.get('ok'):
                            if self.retain_listed is not None:
                                self.retain_listed(name, update["data"])
                            update['data'] = self.merge_sources(name, update['data'])
                            if host.get('platform') != 'windows':
                                update['data'] = self.annotate_mac(name, update['data'], observation_request)
                            else:
                                for agent in ('claude', 'codex'):
                                    if ((update['data'].get('sourceStatus') or {}).get(agent) or {}).get('ok') is False:
                                        self.runtime_observations.reject_scope(name, agent, observation_request)
                                        for row in update['data'].get(agent, []):
                                            source = {**row, 'host': name, 'agent': agent}
                                            annotation = self.runtime_observations.accept(source, {}, observation_request, 0)
                                            row.update(annotation)
                                            accepted = annotation['runtimeObservation']
                                            row.update(phase=accepted['phase'], runtimeKnown=accepted['known'])
                                        continue
                                    for row in update['data'].get(agent, []):
                                        source = {**row, 'host': name, 'agent': agent}
                                        annotation = self.runtime_observations.accept(source, row, observation_request,
                                                                                     max(120, 2 * self.interval + 15))
                                        row.update(annotation)
                                        accepted = annotation['runtimeObservation']
                                        row.update(phase=accepted['phase'], runtimeKnown=accepted['known'])
                        self.state[name].update(update)
                        self.log_collection(name, update, detail)
                        if update["ok"]:
                            self.backoff.pop(name, None)
                        else:
                            failures = self.backoff.get(name, (0, 0))[0] + 1
                            delay = self.RETRY_BACKOFF[min(failures, len(self.RETRY_BACKOFF)) - 1]
                            self.backoff[name] = (failures, finished + delay)
                    self.changed()
            self.persist("snapshot.json", self.snapshot)
            return update["ok"]

    def annotate_mac(self, name, data, request_seq, live=False):
        """Only new adapter read tokens renew live leases; heartbeat/cached parts do not."""
        from runtime_observation import native_result
        for agent in ('claude', 'codex'):
            failed = ((data.get('sourceStatus') or {}).get(agent) or {}).get('ok') is False
            if failed:
                self.runtime_observations.reject_scope(name, agent, request_seq)
            for row in data.get(agent, []):
                source = {**row, 'host': name, 'agent': agent, 'id': self._listed_id(row, agent)}
                key = self.runtime_observations.key(source)
                token = row.get('runtimeReadToken')
                if live and (not isinstance(token, str) or not re.fullmatch(r'[a-f0-9]{16}:\d{1,12}', token)):
                    continue  # Legacy watcher: no new currentness claim.
                if live and not failed and self.runtime_tokens.get(key) == token:
                    annotation = self.runtime_observations.current(source)
                else:
                    result = {} if failed else native_result(row, agent)
                    annotation = self.runtime_observations.accept(source, result, request_seq,
                                                                  max(135, 2 * self.interval + 15))
                    self.runtime_tokens[key] = token
                    self.observation_revision += 1
                if annotation:
                    row.update(annotation)
                    accepted = annotation['runtimeObservation']
                    row.update(phase=accepted['phase'], runtimeKnown=accepted['known'])
        while len(self.runtime_tokens) > 4096:
            self.runtime_tokens.pop(next(iter(self.runtime_tokens)))
        return data

    def merge_sources(self, name, data):
        """Preserve one failed adapter's last rows; a successful empty list clears them.

        This does not renew any runtime observation on the preserved rows.
        """
        result = copy.deepcopy(data)
        previous = self.state[name].get('data') or {}
        for agent in ('claude', 'codex', 'tmux'):
            if ((result.get('sourceStatus') or {}).get(agent) or {}).get('ok') is not False:
                continue
            if agent in previous:
                result[agent] = copy.deepcopy(previous[agent])
            if agent == 'tmux':
                continue
            for row in result[agent]:
                row.update(runtimeKnown=False, phase='unknown', runtimeReason='수집에 실패해 마지막 목록을 보여 줍니다.')
                prior = row.get('runtimeObservation')
                if isinstance(prior, dict):
                    row['lastKnown'] = prior if prior.get('known') else row.get('lastKnown')
                    row['runtimeObservation'] = {**prior, 'known': False, 'phase': 'unknown',
                                                 'reasonCode': 'source_read_failed', 'evidence': 'unsupported'}
        return result

    def log_collection(self, name, update, detail=""):
        """One line when a host's collection starts failing, fails differently or recovers;
        the caller holds self.lock. Repeats of the same failure are not written again."""
        logged = getattr(self, "logged_errors", None)
        if logged is None:
            logged = self.logged_errors = {}
        error = None if update.get("ok") else str(update.get("error") or "")
        if error == logged.get(name):
            return
        if error is None:
            sys.stderr.write(f"{LOG_PREFIX}: 기기 수집 복구 {name} ({update.get('durationMs', 0)}ms)\n")
            logged.pop(name, None)
            return
        logged[name] = error
        sys.stderr.write(f"{LOG_PREFIX}: 기기 수집 실패 {name} ({update.get('durationMs', 0)}ms): {error}"
                         + (f" — {detail}" if detail else "") + "\n")

    def persist(self, filename, build):
        """State files are only a cache; a failed write never changes a collection result.
        Written often (every collection, every 30 seconds of a resident watcher), so not
        synced to disk: a crash at worst brings back an older list or fewer saved reads."""
        if not self.state_dir:
            return
        with self.save_lock:
            try:
                private_json(self.state_dir / filename, build(), durable=False)
            except Exception as exc:
                sys.stderr.write(f"{LOG_PREFIX}: 상태 파일 {filename} 저장 실패 ({type(exc).__name__})\n")

    def save_reads_later(self):
        """A kept read changed the conversation cache: one background write a few seconds
        later saves it with every read made meanwhile. Rewriting the whole file (megabytes)
        on each read cost the reading request that time. A write still pending when the
        process is killed is lost; conversations.json is only a cache (a restarted board
        shows a saved read only while its host is unreachable, and reads it again otherwise),
        and a clean shutdown (close_live) writes it."""
        if not self.state_dir:
            return
        with self.lock:
            self.reads_dirty = True
            if self.reads_saver is not None:
                return
            saver = self.reads_saver = threading.Thread(target=self._save_reads_soon, daemon=True,
                                                        name=THREAD_PREFIX + "-reads")
        try:
            saver.start()
        except RuntimeError:
            with self.lock:
                self.reads_saver = None
            self.flush_reads()

    def _save_reads_soon(self):
        time.sleep(self.reads_save_delay)
        with self.lock:
            # Cleared before writing: a read kept during the write starts the next saver.
            self.reads_saver = None
        # A deferred write never brings back a state folder removed since the read.
        if self.state_dir.is_dir():
            self.flush_reads()

    def flush_reads(self):
        """Write conversations.json now if a kept read changed it since the last write.
        Through persist: the same save_lock as snapshot.json, so the two writes take turns."""
        def saved_reads():
            with self.lock:
                self.reads_dirty = False
                return [{"key": list(k), "at": v[0], "data": v[1]} for k, v in self.reads.items()]
        with self.lock:
            if not self.reads_dirty:
                return
        self.persist("conversations.json", saved_reads)

    def request_refresh(self, host_name=None, force=False, full=True):
        if host_name is not None and not isinstance(host_name, str):
            raise ValueError("기기 이름 형식이 올바르지 않습니다.")
        if host_name is not None and host_name not in self.state:
            raise ValueError("등록되지 않은 기기입니다.")
        queued, asked = [], []
        with self.lock:
            now = self.clock()
            for host in self.hosts:
                name = host["name"]
                row = self.state[name]
                if host_name and name != host_name:
                    continue
                stream = self.streams.get(name)
                if row["live"] and stream is not None and not stream.stopping:
                    # A resident watcher keeps this host current; a manual refresh asks it to read now.
                    if force and full:
                        asked.append(stream)
                    continue
                delay = 5 if force else self.interval
                if row["refreshing"] or now - self.attempted.get(name, 0) < delay:
                    continue
                # A paused host retries by itself only after its backoff; explicit refresh skips it.
                if row["paused"] and not force and now < self.backoff.get(name, (0, 0))[1]:
                    continue
                row["refreshing"] = True
                queued.append(host)
            if queued:
                self.changed()
        asked = [stream for stream in asked if stream.send(b"refresh\n", wait=True)]
        self.start_polls(queued, full=force and full)
        return bool(queued or asked)

    def start_polls(self, queued, full=False):
        for host in queued:
            try:
                threading.Thread(target=self.poll, args=(host, full), daemon=True,
                                 name=THREAD_PREFIX + "-collect-" + host["name"]).start()
            except RuntimeError:
                with self.lock:
                    self.state[host["name"]].update(refreshing=False, error="수집을 시작하지 못했습니다.")
                    self.changed()

    # ---------- resident watchers ----------
    def live_board_id(self):
        """This board's watcher identity, kept in the state folder so a restarted board
        meets its own previous watchers' locks instead of running beside them."""
        with self.lock:
            if self.board_id:
                return self.board_id
        value = None
        if self.state_dir:
            path = self.state_dir / "board-id"
            for _ in range(2):
                try:
                    descriptor = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW)
                    with os.fdopen(descriptor, "r", encoding="utf-8") as stream:
                        text = stream.read(64).strip()
                    value = text if BOARD_ID.fullmatch(text) else None
                    break
                except FileNotFoundError:
                    try:
                        descriptor = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                            stream.write(secrets.token_hex(8) + "\n")
                    except FileExistsError:
                        continue
                    except OSError:
                        break
                except (OSError, UnicodeError):
                    break
        with self.lock:
            self.board_id = self.board_id or value or secrets.token_hex(8)
            return self.board_id

    def viewer_joined(self):
        """An event stream opened: watchers start (once per host) while anyone watches."""
        start = None
        with self.lock:
            self.viewers += 1
            self.viewers_left = None
            if self.streamer is None or self.live_closed:
                return
            if self.live_manager is None:
                start = self.live_manager = threading.Thread(target=self.manage_live, daemon=True,
                                                             name=THREAD_PREFIX + "-live")
        if start is not None:
            try:
                start.start()
            except RuntimeError:
                with self.lock:
                    self.live_manager = None
        self.live_wake.set()

    def viewer_left(self):
        with self.lock:
            self.viewers = max(0, self.viewers - 1)
            if not self.viewers:
                self.viewers_left = time.monotonic()
        self.live_wake.set()

    def live_wanted(self, now):
        """Caller holds self.lock."""
        return not self.live_closed and (self.viewers > 0 or (
            self.viewers_left is not None and now - self.viewers_left < self.live_grace))

    def manage_live(self):
        """Start, ping, stop and replace watchers; process work happens outside self.lock."""
        try:
            while True:
                starts, stops, pings, silent = [], [], [], []
                with self.lock:
                    now = time.monotonic()
                    wanted = self.live_wanted(now)
                    for host in self.hosts:
                        name = host["name"]
                        stream = self.streams.get(name)
                        if stream is not None:
                            if not wanted:
                                if not stream.stopping:
                                    stream.stopping = True
                                    stops.append(stream)
                            elif now - stream.last_line >= self.live_silence:
                                silent.append((stream, now - stream.last_line >= self.live_silence + 5))
                            elif now >= stream.next_ping:
                                stream.next_ping = now + self.live_ping
                                pings.append(stream)
                        elif (wanted and host.get("platform") != "windows" and not self.state[name]["paused"]
                              and now >= self.stream_backoff.get(name, (0, 0.0))[1]):
                            # A paused host waits for a successful one-shot collection first.
                            self.streams[name] = HostStream(self, host)
                            starts.append(self.streams[name])
                    if not wanted and not self.streams:
                        self.live_manager = None
                        return
                for stream in stops:
                    stream.stop()
                for stream in starts:
                    try:
                        stream.thread.start()
                    except RuntimeError:
                        with self.lock:
                            if self.streams.get(stream.name) is stream:
                                del self.streams[stream.name]
                for stream, force in silent:
                    stream.end(force)
                for stream in pings:
                    stream.send(b"ping\n")
                self.live_wake.wait(self.live_tick)
                self.live_wake.clear()
        except BaseException:
            with self.lock:
                if self.live_manager is threading.current_thread():
                    self.live_manager = None
            raise

    def apply_live(self, stream, data):
        """A watcher's snapshot through the same state path as a one-shot collection.

        The host lock is not taken: a one-shot collection may hold it for many seconds.
        """
        data = scrub_payload(data)
        save = False
        with self.lock:
            if self.streams.get(stream.name) is not stream or stream.stopping or self.live_closed:
                return False
            stream.delivered = True
            row = self.state[stream.name]
            if self.retain_listed is not None:
                self.retain_listed(stream.name, data)
            data = self.merge_sources(stream.name, data)
            data = self.annotate_mac(stream.name, data, self.runtime_observations.begin(), live=True)
            now = self.clock()
            self.live_at[stream.name] = now
            from runtime_observation import semantic
            same = (isinstance(row["data"], dict) and semantic({k: v for k, v in row["data"].items() if k != "collectedAt"})
                    == semantic({k: v for k, v in data.items() if k != "collectedAt"}))
            row['data'] = data  # Metadata renewals must invalidate the response body cache too.
            if not (same and row["ok"] and row["live"] and not row["paused"] and row["error"] is None):
                row.update(data=data, ok=True, paused=False, error=None, fetchedAt=int(now), live=True)
                self.backoff.pop(stream.name, None)
                # A failure logged by a one-shot collection is over: the watcher delivers.
                self.log_collection(stream.name, {"ok": True, "durationMs": 0})
                self.changed(live=True)
            moment = time.monotonic()
            if moment - self.live_saved.get(stream.name, moment - 30) >= 30:
                self.live_saved[stream.name] = moment
                save = True
        if save:
            self.persist("snapshot.json", self.snapshot)
        return True

    def stream_ended(self, stream, reason):
        """A watcher's process is gone. An unintended end backs off its restart and
        falls back to one one-shot collection while someone is watching."""
        fallback = None
        with self.lock:
            if self.streams.get(stream.name) is not stream:
                return
            del self.streams[stream.name]
            row = self.state[stream.name]
            if row["live"]:
                row["live"] = False
                self.changed()
            now = time.monotonic()
            if not stream.stopping and not self.live_closed:
                sys.stderr.write(f"{LOG_PREFIX}: 상주 수집기 종료 {stream.name} ({reason}, "
                                 f"{int(now - stream.began)}초 실행, 전달 {'있음' if stream.delivered else '없음'})\n")
                failures = self.stream_backoff.get(stream.name, (0, 0.0))[0]
                failures = 1 if stream.delivered and now - stream.began >= self.STREAM_HEALTHY else failures + 1
                delay = self.STREAM_BACKOFF[min(failures, len(self.STREAM_BACKOFF)) - 1]
                if failures >= 3:
                    delay = max(delay, self.STREAM_TRIP)
                self.stream_backoff[stream.name] = (failures, now + delay)
                if self.live_wanted(now) and not row["refreshing"]:
                    paused_until = self.backoff.get(stream.name, (0, 0))[1]
                    if not row["paused"] or self.clock() >= paused_until:
                        row["refreshing"] = True
                        self.changed()
                        fallback = stream.host
        self.live_wake.set()
        if stream.delivered:
            self.persist("snapshot.json", self.snapshot)
        if fallback is not None:
            self.start_polls([fallback])

    def close_live(self):
        """Server shutdown: stop every watcher and its manager, and save reads still pending."""
        with self.lock:
            self.live_closed = True
            streams = list(self.streams.values())
            manager = self.live_manager
            for stream in streams:
                stream.stopping = True
        self.live_wake.set()
        for stream in streams:
            stream.stop()
        if manager is not None and manager is not threading.current_thread() and manager.ident is not None:
            manager.join(5)
        self.flush_reads()

    def snapshot(self):
        with self.lock:
            return {"serverTime": int(time.time()), "interval": self.interval, "version": self.version,
                    "hosts": _copy_snapshot(list(self.state.values()))}

    @staticmethod
    def _listed_id(row, agent):
        identifier = row.get("id")
        sid = row.get("sessionId")
        if (not identifier and agent == "claude" and row.get("kind") == "interactive"
                and isinstance(sid, str) and SESSION_ID.fullmatch(sid)):
            return sid
        return identifier

    def source(self, ref):
        if not isinstance(ref, dict):
            raise ValueError("작업을 선택해 주세요.")
        host = self.state.get(ref.get("host"))
        if not host:
            raise ValueError("등록되지 않은 기기입니다.")
        agent = ref.get("agent")
        if agent not in ("claude", "codex"):
            raise ValueError("지원하지 않는 에이전트입니다.")
        with self.lock:
            identifier = ref.get("id")
            rows = (host.get("data") or {}).get(agent, [])
            matches = [row for row in rows if identifier and self._listed_id(row, agent) == identifier
                       and (agent != "codex" or row.get("home") == ref.get("home"))]
            kind = ref.get("kind") if agent == "claude" else None
            if agent == "claude" and len(matches) > 1:
                home = ref.get("home") or ".claude"
                matches = [row for row in matches if (row.get("home") or ".claude") == home
                           and (not ref.get("sessionId") or row.get("sessionId") == ref["sessionId"])]
            if kind:
                matches = [row for row in matches if row.get("kind") == kind]
                if ref.get("cwd"):
                    matches = [row for row in matches if row.get("cwd") == ref["cwd"]]
            shared_conversation = False
            if agent == "claude" and len(matches) > 1:
                # Multiple processes may publish the same route for one conversation.
                # A legacy selector opens the first row of that conversation.
                first = matches[0]
                transcript = first.get("sessionId") or identifier
                if (not isinstance(transcript, str) or not CLAUDE_TRANSCRIPT_UUID.fullmatch(transcript)
                        or any((row.get("sessionId") or identifier) != transcript
                               or row.get("cwd") != first.get("cwd")
                               for row in matches[1:])):
                    raise ValueError("같은 식별자의 작업이 여러 개입니다. 목록에서 다시 선택해 주세요.")
                shared_conversation = any(row.get("kind") != first.get("kind") for row in matches[1:])
            if matches:
                result = {**copy.deepcopy(matches[0]), "id": identifier, "host": host["name"],
                          "hostLabel": host["label"], "online": host["ok"], "fetchedAt": host["fetchedAt"]}
                if kind:
                    result["listedKind"] = kind
                elif shared_conversation and result.get("kind"):
                    result["listedKind"] = result["kind"]
                return result
        raise ValueError("목록에서 작업을 다시 선택해 주세요.")

    def read(self, host_name, agent, session_id, home, fresh=False):
        host = next((h for h in self.hosts if h["name"] == host_name), None)
        if host is None or agent not in ("claude", "codex") or not SESSION_ID.fullmatch(session_id or ""):
            raise ValueError("요청 형식이 올바르지 않습니다.")
        if agent == "codex" and not HOME_KEY.fullmatch(home or ""):
            raise ValueError("Codex home 형식이 올바르지 않습니다.")
        key = (host_name, agent, session_id, home)
        with self.lock:
            cached = self.reads.get(key)
            paused = self.state[host_name]["paused"]
            if cached and not fresh and (paused or time.time() - cached[0] < 60):
                return {**cached[1], "fetchedAt": int(cached[0]), "stale": not self.state[host_name]["ok"]}
            if paused and not fresh:
                raise RuntimeError("기기 연결을 다시 확인한 뒤 대화를 읽어 주세요.")
        args = ["read", agent, session_id] + ([home] if agent == "codex" else [])
        result = scrub_payload(self.runner(host, args, 30))
        # Queue evidence is for the chat verifier only, never browser reads or the read cache.
        result.pop("queuedPrompts", None)
        import collector
        # The host already sent its window; this only bounds what any host may send.
        rows = result.get("messages")
        result["messages"], dropped = collector.recent_window(rows if isinstance(rows, list) else [])
        result["olderOmitted"] = dropped or result.get("olderOmitted") is True
        fetched = time.time()
        with self.lock:
            # Only a read that is kept makes room: a failed one never pushes a good one out.
            if not result.get("error"):
                if len(self.reads) >= 128 and key not in self.reads:
                    self.reads.pop(next(iter(self.reads)))
                self.reads[key] = (fetched, result)
        if not result.get("error"):
            self.save_reads_later()
        return {**result, "fetchedAt": int(fetched), "stale": False}


class DictationTraces:
    """The board's mic as the device that used it saw it: one JSON line per listening with
    event names, timings, counts, lengths and codes, never what was said (strings are short
    ASCII codes only). Kept to about 1 MB plus the previous file, owner-only."""
    LIMIT = 1_000_000
    EVENTS = 400
    CODE = re.compile(r"[A-Za-z0-9_.:+-]{0,48}")

    def __init__(self, state_dir):
        self.path = Path(state_dir).expanduser().absolute() / "dictation-trace.jsonl"
        self.lock = threading.Lock()

    @classmethod
    def scalar(cls, value):
        if value is None or isinstance(value, bool):
            return value
        if isinstance(value, int) and -10**9 <= value <= 10**9:
            return value
        if isinstance(value, str) and cls.CODE.fullmatch(value):
            return value
        raise ValueError("음성 입력 기록 형식이 올바르지 않습니다.")

    @classmethod
    def fields(cls, value, limit=24):
        if not isinstance(value, dict) or len(value) > limit:
            raise ValueError("음성 입력 기록 형식이 올바르지 않습니다.")
        clean = {}
        for key, item in value.items():
            if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z]{1,16}", key):
                raise ValueError("음성 입력 기록 형식이 올바르지 않습니다.")
            clean[key] = cls.scalar(item)
        return clean

    def record(self, data, agent=""):
        if not isinstance(data, dict) or not set(data) <= {"env", "events", "outcome"} or \
                not isinstance(data.get("events"), list) or len(data["events"]) > self.EVENTS:
            raise ValueError("음성 입력 기록 형식이 올바르지 않습니다.")
        line = {"at": int(time.time()), "agent": re.sub(r"[^\x20-\x7e]", "", str(agent or ""))[:240],
                "env": self.fields(data.get("env") or {}), "outcome": self.scalar(data.get("outcome")),
                "events": [self.fields(event, 12) for event in data["events"]]}
        text = json.dumps(line, ensure_ascii=True, separators=(",", ":")) + "\n"
        with self.lock:
            directory = self.path.parent
            if directory.is_symlink() or self.path.is_symlink():
                raise ValueError("상태 경로는 심볼릭 링크를 사용할 수 없습니다.")
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            if self.path.exists() and self.path.stat().st_size + len(text) > self.LIMIT:
                os.replace(self.path, self.path.with_name(self.path.name + ".1"))
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="ascii") as stream:
                stream.write(text)
        return {"ok": True}


def private_json(path, value, durable=True):
    """Replace `path` with `value` as owner-only JSON in one step. `durable` (the default) syncs
    the new file before it replaces the old one, and the folder after, so a record written to
    be acted on once (a send or command receipt, a handoff or transfer marker) is not found
    empty or missing after a crash; a cache written often passes False."""
    path = Path(path)
    if path.parent.is_symlink() or path.is_symlink():
        raise ValueError("상태 경로는 심볼릭 링크를 사용할 수 없습니다.")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.parent.stat().st_uid != os.getuid():
        raise ValueError("상태 경로 소유자를 확인해 주세요.")
    path.parent.chmod(0o700)
    temp = path.with_name(path.name + "." + secrets.token_hex(6))
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(value, stream, ensure_ascii=False)
            if durable:
                stream.flush()
                os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)
    if durable:
        folder = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(folder)
        except OSError as exc:
            # The file is in place; a file system that cannot sync a folder only loses that.
            if exc.errno != errno.EINVAL:
                raise
        finally:
            os.close(folder)


class LaunchFailure(RuntimeError):
    def __init__(self, recovery):
        super().__init__("대상 실행 준비 뒤 터미널 연결을 완료하지 못했습니다. 대상 작업이 이미 시작됐을 수 있습니다.")
        self.recovery = recovery


class Workflow:
    """Only server-discovered identities become native terminal launch commands."""
    def __init__(self, board, terminals, state_dir=STATE_DIR):
        self.board, self.terminals, self.state_dir = board, terminals, Path(state_dir)
        self.goals = Goals(state_dir)
        # The board's pins (make_server shares its own store): close_idle_runs keeps their runs.
        self.session_pinned = SessionPinned(state_dir)
        self.plans, self.requests = {}, {}
        from session_recovery import RetainedSessions
        self.recoveries = RetainedSessions(state_dir)
        # Keep a poll's observation and capture ordered with forgetting missing records.
        self.recovery_observation = threading.Lock()
        # self.lock guards these dictionaries only; remote work runs outside it. A request id
        # in flight (inflight: id -> (signature, Event)) is run once and waited for by repeats,
        # and one route's launch at a time (route_locks) keeps its terminal reused, not doubled.
        self.lock = threading.RLock()
        self.inflight, self.route_locks = {}, {}
        from transfer import Transfers
        self.transfers = Transfers(board.hosts, state_dir)
        # What 새 세션 terminals run, read from their host at most once a minute.
        self.program_lock, self.program_busy, self.program_asked = threading.Lock(), set(), {}
        # (host, earlier Claude conversation id) -> the background session it continues in (follow_continued).
        self.continued = {}
        # Terminal id -> when the sweep first found its unused run resting at an empty prompt
        # (close_idle_runs); a sweep that finds it otherwise forgets it.
        self.runs_at_rest = {}
        # prune_recoveries: when each saved locator (by its native identity) was last asked of its host.
        self.recovery_asked = {}
        self.recovery_sweep_cursor = None
        self.room_lock = threading.Lock()  # one opening at a time looks for a run to end (reserve_room)
        self.retained_collection_keys = {}
        self.last_terminal_locators = None

    # How long a repeat of a request id waits for the same request still running.
    REQUEST_WAIT = 660

    def _begin(self, request_id, signature):
        """(True, result) for a request id already answered (its signature must match);
        otherwise this call owns the request (False, None) until _finish. A repeat while it
        runs waits for it rather than running a second launch."""
        while True:
            with self.lock:
                if request_id in self.requests:
                    previous, result = self.requests[request_id]
                    if previous != signature:
                        raise ValueError("이미 사용한 요청입니다.")
                    return True, result
                running = self.inflight.get(request_id)
                if running is None:
                    self.inflight[request_id] = (signature, threading.Event())
                    return False, None
                if running[0] != signature:
                    raise ValueError("이미 사용한 요청입니다.")
            if not running[1].wait(self.REQUEST_WAIT):
                raise RuntimeError("같은 실행 요청을 아직 처리하고 있어요. 잠시 뒤 터미널 목록을 확인해 주세요.")

    def _finish(self, request_id, signature, result=None, record=True):
        """Settle an owned request: its result is kept for repeats (record), or it is
        released unanswered (a refusal before anything ran may be tried again)."""
        with self.lock:
            if record:
                self.requests[request_id] = (signature, result)
                if len(self.requests) > 256:
                    self.requests.pop(next(iter(self.requests)))
            running = self.inflight.pop(request_id, None)
        if running is not None:
            running[1].set()
        if isinstance(result, dict) and isinstance(result.get("terminal"), dict):
            self.remember_recovery({**result["terminal"], 'openedAt': int(time.time())})

    @staticmethod
    def _recovery_entry(terminal):
        info = {**(terminal.get("metadata") or {}), **terminal}
        native = info.get("nativeSource")
        if not isinstance(native, dict) or info.get("linkConfidence") == "estimated":
            return
        source = {**native, **{key: info[key] for key in ("title", "account", "hostLabel", "updatedAt", "openedAt")
                             if key in info}}
        reason = info.get("closedReason")
        if reason == "user" and info.get("closeEffect") in ("view", "terminal"):
            reason = "view_closed"
        from terminal import RUN_MODES
        if reason == "released" and info.get("mode") in RUN_MODES:
            # The board's sweep ended a run of its own CLI (close_idle_runs), not just a view.
            reason = "run_released"
        return source, info.get("id"), reason

    def remember_recovery(self, terminal):
        """Keep only server-written exact identities; this never changes launch success."""
        entry = self._recovery_entry(terminal)
        if entry is None:
            return
        try:
            key = self.recoveries.state_key()
            self.recoveries.remember(*entry)
            if entry[2] and self.recoveries.state_key() != key:
                self.board.changed(force=True)
        except (ValueError, RuntimeError, OSError):
            pass

    def capture_recoveries(self, records=None):
        try:
            terminals = records if records is not None else self.terminals.list()
            entries = [entry for terminal in terminals if (entry := self._recovery_entry(terminal)) is not None]
            if entries == self.last_terminal_locators:
                return
            changed = self.recoveries.remember_many(entries)
            self.last_terminal_locators = entries
            if changed:
                self.board.changed(force=True)
        except (ValueError, RuntimeError, OSError):
            pass

    def retain_listed(self, host, data):
        from session_recovery import ORIGIN_FIELDS
        if getattr(self, "claude_plans", None) is not None:
            self.claude_plans.observe(host, data)
        entries = []
        for agent in ("codex", "claude"):
            if ((data.get("sourceStatus") or {}).get(agent) or {}).get("ok") is False:
                continue
            for row in data.get(agent, []):
                if row.get("linkConfidence") == "estimated":
                    continue
                native = {key: row[key] for key in ("id", "home", "cwd", "kind", "sessionId", "title",
                                                   "account", "updatedAt", *ORIGIN_FIELDS) if row.get(key) is not None}
                if agent == "claude" and not native.get("id") and native.get("kind") == "interactive":
                    native["id"] = native.get("sessionId")
                entries.append(({**native, "host": host, "agent": agent}, None, None))
        entries.sort(key=lambda entry: entry[0].get("updatedAt") if type(entry[0].get("updatedAt")) is int else 0)
        # A resident heartbeat republishes the same locators. It requires no SQLite I/O.
        if self.retained_collection_keys.get(host) == entries:
            return
        try:
            self.recoveries.remember_many(entries, listed=True)
        except (ValueError, RuntimeError, OSError):
            return  # A private catalog failure must not discard a fresh host snapshot.
        self.retained_collection_keys[host] = entries

    def preserve_terminal_locators(self, terminals):
        # Called before trimming saved terminal rows, including the first list after a restart.
        self.recoveries.remember_many(
            [entry for terminal in terminals if (entry := self._recovery_entry(terminal)) is not None])

    def resolve_source(self, ref, verify=False):
        """Resolve a listed source, or recheck an exact identity this board kept before.

        A browser cannot promote an arbitrary ID/cwd into a runnable source. The saved
        reference supplies the selector, and its owning host verifies it before a plan.
        """
        try:
            source = self.board.source(ref)
            if isinstance(ref, dict) and ref.get("sessionId") and source.get("sessionId") != ref["sessionId"]:
                raise ValueError("원래 대화의 식별자가 변경되었습니다.")
            return source
        except ValueError as original:
            if not isinstance(ref, dict):
                raise
            # Only a session listed no more is followed to the one its conversation continues in.
            continued = self.continued_ref(ref)
            if continued is not ref:
                try:
                    source = self.board.source(continued)
                    if source.get("sessionId") == continued.get("sessionId"):
                        return source
                except ValueError:
                    pass
            record = self.recoveries.get(ref)
            if record is None:
                raise original
        source = dict(record["source"])
        if ref.get("agent") == "claude" and ref.get("kind"):
            if source.get("kind") != ref["kind"] or ref.get("cwd") and source.get("cwd") != ref["cwd"]:
                raise ValueError("원래 대화의 실행 방식이 변경되었습니다.")
            source["listedKind"] = ref["kind"]
        if record.get("provenance", {}).get("closure") in ("explicit_termination", "legacy_user_close"):
            raise ValueError("이 작업의 종료 의도를 확인하지 못했습니다. 원래 기록에서 명시적으로 선택해 주세요.")
        host = next((h for h in self.board.hosts if h["name"] == source["host"]), None)
        if host is None:
            raise ValueError("등록되지 않은 기기입니다.")
        online = self.board.state.get(host["name"], {}).get("ok") is True
        if verify:
            if not online:
                raise RuntimeError("기기가 다시 연결되면 원래 작업을 확인할 수 있습니다.")
            from transfer import WorkerError
            try:
                result = self.transfers.rpc(host, "recover_session", {"source": source}, timeout=20)
            except WorkerError as exc:
                if self._forget_missing(record, exc):
                    from session_recovery import RecoveryError
                    raise RecoveryError("원래 대화 기록이 기기에 남아 있지 않아 목록에서 정리했습니다.",
                                        "recovery_session_gone", 410) from None
                raise
            fresh = result.get("source") if isinstance(result, dict) else None
            if not isinstance(fresh, dict) or any(fresh.get(k) != source.get(k) for k in ("agent", "id")):
                raise ValueError("원래 세션의 신원을 확인하지 못했습니다.")
            def home(row):
                return (row.get("home") or ".claude") if row.get("agent") == "claude" else row.get("home")
            if home(fresh) != home(source) or fresh.get("cwd") != source.get("cwd"):
                raise ValueError("원래 세션의 계정이나 작업 폴더가 변경되었습니다.")
            if source.get("sessionId") and fresh.get("sessionId") != source["sessionId"]:
                raise ValueError("원래 대화의 식별자가 변경되었습니다.")
            source.update({k: fresh[k] for k in ("phase", "runtimeKnown", "runtimeReason", "kind", "sessionId", "readOnly", "canRead")
                           if k in fresh})
        source.update({k: record[k] for k in ("title", "account", "updatedAt", "openedAt") if k in record})
        return {**source, "hostLabel": host.get("label", host["name"]), "online": online,
                "fetchedAt": self.board.state.get(host["name"], {}).get("fetchedAt"),
                "phase": source.get("phase", "unknown"), "runtimeKnown": source.get("runtimeKnown", False),
                "recoverySource": True}

    @contextmanager
    def _route(self, key):
        """One launch per route (source and target) at a time; other routes run alongside."""
        with self.lock:
            entry = self.route_locks.setdefault(key, [threading.Lock(), 0])
            entry[1] += 1
        try:
            with entry[0]:
                yield
        finally:
            with self.lock:
                entry[1] -= 1
                if not entry[1] and self.route_locks.get(key) is entry:
                    del self.route_locks[key]

    # Only provisional launch locators are eligible for cleanup on a native miss.
    # Observed conversations and closed connections remain in the historical catalog.
    RECOVERY_SWEEP = 600        # seconds between sweeps (start_hold_sweep's loop; a list read never asks a host)
    RECOVERY_RECHECK = 6 * 3600  # an unlisted locator that still resolves is asked again after this
    RECOVERY_GRACE = 3600       # a locator opened more recently may belong to a run still starting
    RECOVERY_BATCH = 4          # host lookups per sweep

    def _forget_missing(self, record, error, now=None):
        """Forget `record` only when its host reported the saved conversation absent
        (`recover-missing`), the locator is past its grace and no terminal record would save
        it again. A changed folder or account, a timeout or an offline host keeps it."""
        from launch import SavedSessionMissing
        if getattr(error, "stage", None) != SavedSessionMissing.transfer_stage:
            return False
        now = time.time() if now is None else now
        origin = record.get("provenance", {})
        if origin.get("kind") == "listed-native" or origin.get("closure") in ("connection", "run_ended"):
            return False  # A previously closed connection or run stays until the user hides it.
        if now - (record.get("openedAt") or now) < self.RECOVERY_GRACE:
            return False
        held = record.get("provenance", {}).get("terminalId")
        try:
            with self.recovery_observation:
                if held and any(terminal.get("id") == held for terminal in self.terminals.list()):
                    return False
                return self.recoveries.forget(record["source"], expected=record)
        except (ValueError, RuntimeError, OSError):
            return False

    def prune_recoveries(self, now=None):
        """Ask hosts about saved locators that left the list; forget the ones whose saved
        conversation is gone. Read-only on the hosts (`recover_session`). Returns how many
        were forgotten."""
        from transfer import WorkerError
        now = time.time() if now is None else now
        forgotten = asked = 0
        try:
            records, next_cursor = self.recoveries.page(self.recovery_sweep_cursor, sweep=True)
        except (ValueError, RuntimeError, OSError):
            return 0
        self.recovery_sweep_cursor = next_cursor
        self.recovery_asked = {key: at for key, at in self.recovery_asked.items() if now - at < self.RECOVERY_RECHECK}
        for record in records:
            if asked >= self.RECOVERY_BATCH:
                break
            source = record["source"]
            if now - (record.get("openedAt") or now) < self.RECOVERY_GRACE:
                continue
            key = json.dumps([source.get(k) for k in ("host", "agent", "home", "id")])
            if now - self.recovery_asked.get(key, 0) < self.RECOVERY_RECHECK:
                continue
            host = next((h for h in self.board.hosts if h["name"] == source["host"]), None)
            if host is None or self.board.state.get(host["name"], {}).get("ok") is not True:
                continue
            try:
                self.board.source(source)
                continue  # listed: the list shows it, nothing to recover
            except ValueError:
                pass
            asked += 1
            self.recovery_asked[key] = now
            try:
                self.transfers.rpc(host, "recover_session", {"source": source}, timeout=20)
            except WorkerError as exc:
                if self._forget_missing(record, exc, now):
                    forgotten += 1
                    self.recovery_asked.pop(key, None)
            except (ValueError, RuntimeError, OSError):
                pass
        if forgotten:
            sys.stderr.write("목록에서 빠진 대화 %d건은 원본 대화가 기기에 없어 정리했습니다.\n" % forgotten)
        return forgotten

    PROGRAM_REFRESH = 60   # seconds between launcher reads on one host
    PROGRAM_STALE = 300    # a named program is read again after this long (the launcher may switch)

    def describe_launchers(self, terminals=None):
        """Name what each 새 세션 terminal runs (`launcher_programs` on its host), in the background:
        a list read never waits on SSH. A change is saved on the terminal and announced."""
        if getattr(self.terminals, "set_program", None) is None:
            return
        if terminals is None:
            try:
                terminals = self.terminals.list()
            except (RuntimeError, OSError, ValueError):
                return
        self.follow_continued(terminals)
        now = time.time()
        live, due = {}, {}
        for terminal in terminals:
            if (terminal.get("mode") != "new-session" or not terminal.get("alive") or terminal.get("closed")
                    or type(terminal.get("createdAt")) is not int):
                continue
            # Every live one is sent, so a launcher is weighed against all of them; only those due are saved.
            live.setdefault(terminal.get("host"), []).append({"id": terminal["id"], "createdAt": terminal["createdAt"],
                **({"holdName": terminal["holdName"]} if terminal.get("holdName") else {})})
            seen = terminal.get("programAt")
            program = terminal.get("program")
            confirming = (program == "claude" and not terminal.get("claudePaneId")
                          or program == "ssh" and terminal.get("programSessionId") and not terminal.get("claudePaneId")
                          or program == "codex" and terminal.get("linkConfidence") != "exact"
                          and terminal.get("holdName"))
            if type(seen) is int and now - seen < (self.PROGRAM_STALE if terminal.get("program") and not confirming else self.PROGRAM_REFRESH):
                continue
            due.setdefault(terminal.get("host"), set()).add(terminal["id"])
        for name, wanted in due.items():
            rows = live[name]
            host = next((h for h in self.board.hosts if h["name"] == name), None)
            if host is None or host.get("platform") == "windows" or not self.board.state.get(name, {}).get("ok"):
                continue
            with self.program_lock:
                if name in self.program_busy or now - self.program_asked.get(name, 0) < self.PROGRAM_REFRESH:
                    continue
                self.program_busy.add(name)
                self.program_asked[name] = now
            try:
                threading.Thread(target=self._describe_host, args=(host, rows, wanted), daemon=True,
                                 name=THREAD_PREFIX + "-launcher-" + name).start()
            except RuntimeError:
                with self.program_lock:
                    self.program_busy.discard(name)

    def follow_continued(self, terminals):
        """Keep a board terminal on its Claude conversation after Claude Code sent the session to
        the background (the conversation gets a new id; the old one is listed no more). The
        terminal is re-linked only to the one listed background row, in the same folder, that
        the host's records say continues it (collector.claude_continued_from)."""
        relink = getattr(self.terminals, "relink_continued", None)
        if relink is None:
            return
        continued = {}
        for terminal in terminals:
            info = {**(terminal.get("metadata") or {}), **terminal}
            native = info.get("nativeSource")
            if (isinstance(info.get("continuedFrom"), str) and isinstance(native, dict)
                    and native.get("agent") == "claude" and native.get("kind") == "background"):
                # A closed terminal still names where the conversation went.
                continued[(native.get("host"), info["continuedFrom"])] = native
                continue
            if (not info.get("alive") or info.get("closed") or info.get("linkConfidence") == "estimated"
                    or not isinstance(native, dict) or native.get("agent") != "claude"
                    or native.get("kind") != "interactive"):
                continue
            earlier = native.get("sessionId") or native.get("id")
            status = self.board.state.get(native.get("host")) or {}
            data = status.get("data") or {}
            # A failed collection keeps old rows for display. They prove nothing about now.
            if (not earlier or not status.get("ok")
                    or ((data.get("sourceStatus") or {}).get("claude") or {}).get("ok") is False):
                continue
            rows = [row for row in data.get("claude") or [] if isinstance(row, dict)]
            if any(row.get("sessionId") == earlier for row in rows):
                continue
            found = [row for row in rows if row.get("continuedFrom") == earlier and row.get("kind") == "background"
                     and row.get("cwd") == native.get("cwd")
                     and isinstance(row.get("sessionId"), str) and SESSION_ID.fullmatch(row["sessionId"])
                     and isinstance(row.get("id"), str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{3,127}", row["id"])]
            if len(found) != 1:
                continue
            successor = {"host": native["host"], "agent": "claude", "id": found[0]["id"], "home": native.get("home"),
                         "cwd": native["cwd"], "kind": "background", "sessionId": found[0]["sessionId"]}
            try:
                if relink(info["id"], native, successor):
                    continued[(native["host"], earlier)] = successor
            except (RuntimeError, OSError, ValueError, KeyError):
                continue
        self.continued = continued

    def continued_ref(self, ref):
        """A reference to a Claude session that was sent to the background names the session
        its conversation continues in (follow_continued): an open screen, a saved title and a
        link keep working on the same conversation."""
        if not isinstance(ref, dict) or ref.get("agent") != "claude":
            return ref
        continued = getattr(self, "continued", None) or {}
        native = next((continued[key] for key in ((ref.get("host"), ref.get("sessionId")), (ref.get("host"), ref.get("id")))
                       if key[1] and key in continued), None)
        if native is None:
            return ref
        return {key: native[key] for key in ("host", "agent", "id", "home", "cwd", "kind", "sessionId") if native.get(key)}

    def _describe_host(self, host, rows, wanted=None):
        try:
            asked = {row["id"] for row in rows} if wanted is None else set(wanted)
            if host.get("local"):
                launcher_pane = getattr(self.terminals, "launcher_pane", None)
                if launcher_pane is not None:
                    rows = [dict(row) for row in rows]
                    for row in rows:
                        if row["id"] not in asked:
                            continue
                        try:
                            pane = launcher_pane(row["id"])
                        except (RuntimeError, OSError, ValueError, KeyError):
                            continue
                        if pane is not None:
                            row["paneId"], row["panePid"] = pane
            pane_targets = {row["id"]: row for row in rows if row.get("holdName") or row.get("panePid")}
            # The board's SSH aliases are matched on that host, whose own SSH settings name the machines.
            ssh_hosts = {h["name"]: h["ssh"] for h in self.board.hosts if isinstance(h.get("ssh"), str)}
            result = self.transfers.rpc(host, "launcher_programs", {"terminals": rows, "sshHosts": ssh_hosts}, timeout=15)
            for identifier, info in (result.get("terminals") or {}).items():
                if identifier in asked and isinstance(info, dict):
                    try:
                        if not self.terminals.set_program(identifier, info):
                            continue
                        native = info.get("nativeSource")
                        if isinstance(native, dict) and native.get("agent") == "codex":
                            native = self._native_of(host["name"], "codex", native)
                            if native is not None:
                                self.terminals.link_native(identifier, native, confidence="exact")
                        elif (info.get("program") == "claude" and info.get("paneVerified") is True
                              and identifier in pane_targets):
                            from launcher_programs import PANE_ID
                            pane_id, pid = info.get("paneId"), info.get("pid")
                            target = pane_targets[identifier]
                            if (isinstance(pane_id, str) and PANE_ID.fullmatch(pane_id)
                                    and (target.get("holdName") or target.get("paneId") == pane_id)):
                                native = self._launcher_claude_source(host["name"], pid)
                                if native is not None:
                                    self.terminals.link_native(identifier, native, confidence="exact",
                                                               claude_pane=(pane_id, pid))
                        elif (info.get("program") == "ssh" and info.get("paneVerified") is True
                              and identifier in pane_targets and isinstance(info.get("sshHost"), str)):
                            # zz started this PC Claude with a conversation ID of its own: the PC's
                            # listed row with that ID is the run this pane's SSH connection carries.
                            from launcher_programs import PANE_ID
                            pane_id, pid = info.get("paneId"), info.get("pid")
                            target = pane_targets[identifier]
                            if (isinstance(pane_id, str) and PANE_ID.fullmatch(pane_id) and not target.get("holdName")
                                    and target.get("paneId") == pane_id):
                                native = self._launcher_claude_session(info["sshHost"], info.get("claudeSessionId"))
                                if native is not None:
                                    self.terminals.link_native(identifier, native, confidence="exact",
                                                               claude_pane=(pane_id, pid), claude_pane_program="ssh")
                    except (RuntimeError, OSError, ValueError, KeyError):
                        continue
        except (RuntimeError, OSError, ValueError, KeyError, AttributeError):
            pass
        finally:
            with self.program_lock:
                self.program_busy.discard(host["name"])

    def _launcher_claude_session(self, host, session_id):
        if not isinstance(session_id, str) or not SESSION_ID.fullmatch(session_id):
            return None
        status = self.board.state.get(host) or {}
        data = status.get("data") or {}
        if not status.get("ok") or ((data.get("sourceStatus") or {}).get("claude") or {}).get("ok") is False:
            return None
        matches = [row for row in data.get("claude") or [] if row.get("kind") == "interactive"
                   and row.get("sessionId") == session_id]
        if len(matches) == 1:
            row = matches[0]
            return self._native_of(host, "claude", {**row, "id": row["sessionId"]})
        return None

    def _launcher_claude_source(self, host, pid):
        if type(pid) is not int or pid <= 0:
            return None
        status = self.board.state.get(host) or {}
        data = status.get("data") or {}
        # A failed collection retains old rows for display. They cannot prove process ownership.
        if not status.get("ok") or ((data.get("sourceStatus") or {}).get("claude") or {}).get("ok") is False:
            return None
        matches = [row for row in data.get("claude") or [] if row.get("kind") == "interactive"
                   and type(row.get("pid")) is int and row["pid"] == pid
                   and isinstance(row.get("sessionId"), str) and SESSION_ID.fullmatch(row["sessionId"])]
        if len(matches) == 1:
            row = matches[0]
            return self._native_of(host, "claude", {**row, "id": row["sessionId"]})
        return None

    def profiles(self):
        from launch import discover_profiles
        return discover_profiles()

    def capabilities(self):
        import auto_session
        from launch import profile_metadata
        profiles = self.profiles()
        hosts = []
        for host in self.board.hosts:
            status = self.board.state[host["name"]]
            accounts = profiles if host["local"] else []
            if not host["local"] and status["ok"] and host.get("platform") != "windows":
                try:
                    accounts = self.transfers.profiles(host)
                except (RuntimeError, OSError, ValueError):
                    # Existing same-account attach stays available if transfer setup is unavailable.
                    accounts = []
            if not host["local"]:
                for agent in ("claude", "codex"):
                    for row in (status.get("data") or {}).get(agent, []):
                        key = "claude:default" if agent == "claude" else "codex:" + row["home"]
                        if not any(p["id"] == key for p in accounts):
                            home = row.get("home", ".claude")
                            try:
                                presentation = profile_metadata(agent, home)
                            except ValueError:
                                presentation = {"label": row.get("account") or "현재 계정 설정"}
                            accounts.append({**presentation, "id": key, "agent": agent,
                                             "home": home, "available": True})
            if host.get("platform") == "windows":
                # Opening and resuming a PC session is decided by the PC (terminal_plan); launching
                # a new one is the host's 새 세션 menu.
                accounts = [{**p, "available": True, "launchEnabled": False, "reason": None} for p in accounts]
            hosts.append({"name": host["name"], "label": host["label"], "online": status["ok"],
                # The terminal's keys follow the host (⌘ and ⌥ mean Windows keys there).
                **({"platform": "windows"} if host.get("platform") == "windows" else {}),
                # The board's own host: its terminals never depend on a connection to another.
                **({"local": True, "autoSession": auto_session.available()} if host["local"] else {}),
                "newSession": self.new_session_status(host, status["ok"]),
                "agents": [{"id": agent, "label": "Claude Code" if agent == "claude" else "Codex",
                    "accounts": [{k: p.get(k) for k in ("id", "label", "available", "reason", "home",
                        "scope", "scopeLabel", "scopeDescription", "accountKey", "accountLabel",
                        "identityVerified", "identityReason", "environment")} for p in accounts if p["agent"] == agent]}
                    for agent in ("claude", "codex")]})
        return {"hosts": hosts, "terminal": {"available": bool(shutil.which("tmux", path=collector_path())),
                "reason": "터미널 연결에는 tmux가 필요합니다."}}

    def new_session_status(self, host, online=True):
        """Whether this host's launcher can open "새 세션", read from that host's own settings."""
        if host.get("platform") == "windows":
            if not host.get("launcher"):
                return {"available": False, "label": None, "reason": "이 PC의 새 세션 선택지가 기기 설정에 없습니다."}
            if not online:
                return {"available": False, "label": None, "reason": "기기에 연결할 수 없습니다."}
            return {"available": True, "label": host["launcher"]["label"], "reason": None}
        if host["local"]:
            from launch import new_session_status
            return new_session_status()
        if not online:
            return {"available": False, "label": None, "reason": "기기에 연결할 수 없습니다."}
        try:
            return self.transfers.launcher(host)
        except (RuntimeError, OSError, ValueError):
            return {"available": False, "label": None, "reason": "이 기기의 새 세션 설정을 확인하지 못했습니다."}

    def start_app_server(self, payload):
        """Start one Codex account's app-server on its host, then read that host again.

        Its sessions were listed from the state DB; reading and sending need the daemon.
        The host starts it with that account's own launch variables (`codex app-server
        daemon start`, nothing when it already runs) and never sends anything to a model."""
        if not isinstance(payload, dict):
            raise ValueError("앱 서버 요청 형식이 올바르지 않습니다.")
        host = next((h for h in self.board.hosts if h["name"] == payload.get("host")), None)
        key = payload.get("home")
        if host is None or not isinstance(key, str) or not HOME_KEY.fullmatch(key):
            raise ValueError("기기와 Codex 계정을 확인해 주세요.")
        if host.get("platform") == "windows":
            raise ValueError(WINDOWS_READ_ONLY)
        if host["local"]:
            from launch import start_app_server
            result = start_app_server(key)
        else:
            if not self.board.state[host["name"]]["ok"]:
                raise RuntimeError("기기에 연결할 수 없어 앱 서버를 켜지 않았어요.")
            from transfer import WorkerError
            try:
                # A first start installs the daemon package on that host.
                result = self.transfers.rpc(host, "start_app_server", {"home": key}, timeout=150)
            except WorkerError as exc:
                raise ValueError(str(exc)) from None
            if not isinstance(result, dict) or type(result.get("started")) is not bool:
                raise RuntimeError("기기의 앱 서버 시작 결과를 확인하지 못했습니다.")
        self.board.request_refresh(host["name"], force=True)
        return {"ok": True, "started": result["started"]}

    LAUNCHER_REUSE_SECONDS = 600

    def waiting_launcher(self, host, preset):
        """The newest 새 세션 terminal on `host` still at its launcher's menu (its host named the
        launcher with nothing below it, and nobody typed into it), opened within
        LAUNCHER_REUSE_SECONDS with the same preset; else None. A PC's menu is never read (its
        program is not named), so it is never reused."""
        if host.get("platform") == "windows":
            return None
        try:
            rows = self.terminals.list()
        except (RuntimeError, OSError, ValueError):
            return None
        now = time.time()
        waiting = [row for row in rows
                   if row.get("mode") == "new-session" and row.get("host") == host["name"] and row.get("alive")
                   and not row.get("closed") and row.get("program") is None and row.get("programMenu") is True
                   and not row.get("typed") and not row.get("ownRequest")
                   and (row.get("preset") or None) == (preset or None)
                   and type(row.get("createdAt")) is int and 0 <= now - row["createdAt"] < self.LAUNCHER_REUSE_SECONDS]
        return max(waiting, key=lambda row: row["createdAt"]) if waiting else None

    def new_session(self, payload):
        """Open a host's own launcher in a new board terminal. The launcher, not the board,
        chooses the project, agent and account, so nothing else is decided here."""
        if not isinstance(payload, dict):
            raise ValueError("새 세션 요청 형식이 올바르지 않습니다.")
        host_name, request_id = payload.get("host"), payload.get("requestId")
        if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,100}", request_id):
            raise ValueError("실행 요청 식별자가 필요합니다.")
        from launch import LAUNCH_PRESETS, launch_preset
        preset = launch_preset(payload.get("preset"))
        host = next((h for h in self.board.hosts if h["name"] == host_name), None)
        if host is None:
            raise ValueError("새 세션을 열 기기를 선택해 주세요.")
        fresh = payload.get("fresh", False)
        if type(fresh) is not bool:
            raise ValueError("새 세션 요청 형식이 올바르지 않습니다.")
        if host.get("platform") == "windows" and not host.get("launcher"):
            raise ValueError("이 PC의 새 세션 선택지가 기기 설정에 없습니다.")
        if host.get("platform") == "windows":
            preset = None  # A PC's launcher choices are its own commands: no preset reaches them.
        signature = ("new-session", host["name"], preset)
        done, result = self._begin(request_id, signature)
        if done:
            return result
        settled = False
        try:
            if not host["local"] and not self.board.state[host["name"]]["ok"]:
                raise RuntimeError("기기에 연결할 수 없어 새 세션을 열지 않았어요.")
            # `fresh`: a program answers the menu itself, so it takes only the window this request
            # makes, and that window is never handed to another press (ownRequest).
            waiting = None if fresh else self.waiting_launcher(host, preset)
            if waiting is not None:
                # Pressed again while one still waits at its menu: that one opens, not a second.
                result = {"terminal": waiting, "mode": "new-session", "reused": True}
                self._finish(request_id, signature, result)
                settled = True
                return result
            key = "new-session:" + request_id
            with self.reserve_room(key):
                if host["local"]:
                    from launch import new_session
                    spec = new_session(preset=preset)
                    label = spec["label"]
                elif host.get("platform") == "windows":
                    import collector
                    label = host["launcher"]["label"]
                    spec = {"argv": self.transfers.windows_launcher(host, host["launcher"]), "cwd": str(Path.home()),
                            "env": collector.tool_env()}
                else:
                    # Asked fresh: the host's settings decide, and its helper path is then known.
                    status = self.transfers.launcher(host, refresh=True)
                    if not status["available"]:
                        raise ValueError(status["reason"] or "이 기기에는 새 세션 실행 명령이 설정되지 않았습니다.")
                    import collector
                    label = status["label"] or "새 세션"
                    argv, hold = self.transfers.terminal(host, ["-I", self.transfers.runtime_paths[host["name"]], "new-session"]
                                                         + (["--preset", preset] if preset else []))
                    spec = {"argv": argv, "holdName": hold, "cwd": str(Path.home()), "env": collector.tool_env()}
                metadata = {"title": label + (" · " + LAUNCH_PRESETS[preset]["label"] if preset and LAUNCH_PRESETS[preset]["label"] else ""),
                            "host": host["name"], "mode": "new-session", "createdAt": int(time.time()),
                            **({"preset": preset} if preset else {}), **({"ownRequest": True} if fresh else {})}
                if host.get("platform") == "windows":
                    metadata["windowsSingleChoice"] = len(host["launcher"]["choices"]) == 1
                if spec.get("holdName"):
                    metadata["holdName"] = spec["holdName"]
                terminal = self.terminals.create(key, spec["argv"], spec["cwd"], spec["env"], metadata)
            result = {"terminal": terminal, "mode": "new-session"}
            self._finish(request_id, signature, result)
            settled = True
            return result
        finally:
            if not settled:
                self._finish(request_id, signature, record=False)

    def bind_terminal_chat(self, terminal_id, ref):
        """A user-selected read association never proves which native run a launcher owns."""
        row = next((t for t in self.terminals.list() if t.get("id") == terminal_id), None)
        if (row is None or not row.get("alive") or row.get("closed") or row.get("mode") != "new-session"
                or row.get("linkConfidence") == "exact"):
            raise ValueError("이 터미널의 채팅 연결을 다시 확인해 주세요.")
        source = self.board.source(ref)
        agent = ref.get("agent")
        native = self._native_of(source["host"], agent, source)
        if (native is None or native["host"] != row.get("host")
                or row.get("program") in ("codex", "claude") and agent != row["program"]):
            raise ValueError("이 터미널과 같은 기기·프로그램의 대화를 선택해 주세요.")
        return {"terminal": self.terminals.link_chat(terminal_id, native)}

    HOLD_SWEEP_SECONDS = 300
    HOLD_SWEEP_FIRST = 180  # after a start
    HOLD_GRACE_SECONDS = 120  # a hold younger than this may belong to a terminal being created
    # A terminal that ended by itself (a connection it could not take back) may have left its
    # run going: kept this long, as is a hold no terminal record names any more.
    HOLD_KEEP_SECONDS = 24 * 3600
    # An unused Codex connection is closed only on a list of its host read this recently.
    CODEX_RELEASE_LIST_AGE = 300
    CODEX_FRESH_WAIT = 6  # for the read made at the moment of closing
    CODEX_LIST_WAIT = 20  # for the one read the sweep asks for when that list is older
    # An unused run closes once its screen rested at an empty prompt on sweeps this far apart.
    RUN_REST_SECONDS = 300
    # A Gideon window whose review result is not known to be recorded keeps the longer limit.
    GIDEON_RUN_IDLE = 24 * 3600

    def end_hold(self, terminal, wait=False, timeout=12):
        """The run a closed terminal kept on its host ends too, in the background (a remote
        call never runs under a lock). Returns True when its host is offline now: the sweep
        ends it once the host is back."""
        hold = terminal.get("holdName") or (terminal.get("metadata") or {}).get("holdName")
        host = next((h for h in self.board.hosts if h["name"] == terminal.get("host")), None)
        if not hold or host is None or host.get("local"):
            return False
        if not self.board.state[host["name"]]["ok"]:
            return True
        def end():
            try:
                result = self.transfers.rpc(host, "hold_kill", {"name": hold}, timeout=timeout)
                return not isinstance(result, dict) or result.get("alive") is not False
            except (RuntimeError, OSError, ValueError):
                return True  # The sweep may end it later; never report completion yet.
        if wait:
            return end()
        threading.Thread(target=end, daemon=True).start()
        return False

    def hold_ends(self, host, item):
        """Whether the sweep ends a hold this board made on `host`: its terminal was closed by
        its user or released by the board; a terminal that ended by itself, or none at all,
        only after HOLD_KEEP_SECONDS. Read afresh per host (a host's calls can be slow)."""
        terminal = None
        for row in self.terminals.list():
            if (row.get("holdName") or (row.get("metadata") or {}).get("holdName")) == item["name"]:
                terminal = row
        if terminal is not None and not terminal.get("closed"):
            return False
        if item["age"] < self.HOLD_GRACE_SECONDS:
            return False
        if terminal is not None and terminal.get("closedReason") in ("user", "released"):
            return True
        # Its user pressed Ctrl+C while it waited to attach again (terminal.py _hold_ended).
        if (Path(self.transfers.hold_waiting) / (item["name"] + ".ended")).exists():
            return True
        if terminal is not None and isinstance(terminal.get("closedAt"), int):
            return time.time() - terminal["closedAt"] >= self.HOLD_KEEP_SECONDS
        return item["age"] >= self.HOLD_KEEP_SECONDS

    def sweep_holds(self):
        """End held runs no open board terminal names (see hold_ends); only this board's."""
        for host in self.board.hosts:
            with self.transfers.lock:
                held = bool(self.transfers.hold_support.get(host["name"]))
            if host.get("local") or host.get("platform") == "windows" or not held or not self.board.state[host["name"]]["ok"]:
                continue
            try:
                holds = self.transfers.rpc(host, "hold_list", {}, timeout=12).get("holds", [])
            except (RuntimeError, OSError, ValueError, AttributeError):
                continue
            for item in holds if isinstance(holds, list) else []:
                if not isinstance(item, dict) or not isinstance(item.get("age"), int) or not self.transfers.holds_mine(item.get("name")):
                    continue
                try:
                    ends = self.hold_ends(host, item)
                except (RuntimeError, OSError, ValueError):
                    return  # No terminal list: end nothing.
                if not ends:
                    continue
                try:
                    self.transfers.rpc(host, "hold_kill", {"name": item["name"]}, timeout=12)
                    sys.stderr.write("남은 실행 보관을 정리했습니다: %s %s\n" % (host["name"], item["name"]))
                except (RuntimeError, OSError, ValueError):
                    continue
                try:
                    (Path(self.transfers.hold_waiting) / (item["name"] + ".ended")).unlink(missing_ok=True)
                except OSError:
                    pass

    LEFTOVER_SWEEP_SECONDS = 3600

    def sweep_leftovers(self):
        """Have each Mac (this board's own included) end what tests left there (see
        transfer_worker.sweep_leftovers); said in the log when something was."""
        for host in self.board.hosts:
            if host.get("platform") == "windows" or (not host.get("local") and not self.board.state[host["name"]]["ok"]):
                continue
            try:
                if host.get("local"):
                    from transfer_worker import sweep_leftovers
                    result = sweep_leftovers()
                else:
                    result = self.transfers.rpc(host, "leftovers", {}, timeout=20)
            except (RuntimeError, OSError, ValueError):
                continue
            if isinstance(result, dict) and (result.get("processes") or result.get("sockets")):
                sys.stderr.write("테스트가 남긴 실행 %s개와 tmux 소켓 파일 %s개를 정리했습니다: %s\n"
                                 % (result.get("processes", 0), result.get("sockets", 0), host["name"]))

    def close_idle_launchers(self):
        """End 새 세션 terminals left unused that run nothing of their own (a launcher still at
        its menu, Claude's agent view: terminals.idle_launchers), with the run each kept on its
        host. One that runs Claude, Codex or an SSH connection never is. Returns their IDs."""
        idle = getattr(self.terminals, "idle_launchers", None)
        if idle is None:
            return []
        closed = []
        for terminal_id in idle():
            try:
                row = self.terminals.release_launcher(terminal_id)
            except (RuntimeError, OSError, ValueError, KeyError):
                continue
            if row is None:
                continue
            self.end_hold(row)
            sys.stderr.write("쓰지 않는 새 세션 터미널을 정리했습니다: %s %s\n"
                             % (row.get("host"), row.get("program") or "menu"))
            closed.append(terminal_id)
        return closed

    def codex_list_current(self, name, asked=None):
        """Whether this host's list was read lately enough to end a Codex run by its phase.

        The list is read only while someone watches the board, so with `asked` (this sweep's
        answers by host) an old one of this Mac is read once more: the board's ordinary
        collection, shared with one already running, waited for CODEX_LIST_WAIT without any
        lock. One that fails or is late is not current: the run waits for the next sweep."""
        def current():
            row = self.board.state.get(name) or {}
            fetched = row.get("fetchedAt")
            return bool(row.get("ok") and isinstance(fetched, (int, float))
                        and time.time() - fetched <= self.CODEX_RELEASE_LIST_AGE)
        if current() or asked is None:
            return current()
        if name not in asked:
            asked[name] = False
            if any(h["name"] == name and h.get("local") and h.get("platform") != "windows" for h in self.board.hosts):
                try:
                    self.board.request_refresh(name)
                except (RuntimeError, OSError, ValueError):
                    return False
                until = time.monotonic() + self.CODEX_LIST_WAIT
                while (self.board.state.get(name) or {}).get("refreshing") and time.monotonic() < until:
                    time.sleep(0.1)
                asked[name] = not (self.board.state.get(name) or {}).get("refreshing") and current()
        return asked[name]

    def close_idle_codex_attaches(self):
        """Release unused Mac connections only with a fresh listed resting phase.

        Missing rows prove nothing. Windows has no detached-run guarantee and is skipped.
        """
        idle = getattr(self.terminals, "idle_codex_attaches", None)
        if idle is None:
            return []
        closed, asked = [], {}
        for row in idle():
            native = row.get("nativeSource")
            # A list the board stopped reading (nobody watching) is not current, though it read ok.
            if not isinstance(native, dict) or not self.codex_list_current(native.get("host"), asked):
                continue
            try:
                phase = self.board.source(native).get("phase")
            except ValueError:
                continue  # A bounded list does not prove that the native run ended.
            owner = next((h for h in self.board.hosts if h["name"] == native.get("host")), {})
            if owner.get("platform") == "windows":
                continue  # Its SSH TUI has no detached-run lifetime guarantee.
            if phase not in ("idle", "done", "closed"):
                continue
            try:
                ended = self.terminals.release_codex_attach(row["id"])
            except (RuntimeError, OSError, ValueError, KeyError):
                continue
            if ended is None:
                continue
            self.remember_recovery(ended)
            self.end_hold(ended)
            sys.stderr.write("쓰지 않는 Codex 연결을 정리했습니다: %s %s\n" % (ended.get("host"), str(native.get("id"))[:8]))
            closed.append(row["id"])
        return closed

    def close_spare_attaches(self):
        """End connections (attach) left unused whose session has another live board terminal
        (terminals.spare_attaches): only this board's second view of it ends. Returns their IDs."""
        spare = getattr(self.terminals, "spare_attaches", None)
        if spare is None:
            return []
        closed = []
        for row in spare():
            name = row.get('host') or (row.get('nativeSource') or {}).get('host')
            if any(h['name'] == name and h.get('platform') == 'windows' for h in self.board.hosts):
                continue
            try:
                ended = self.terminals.release_spare_attach(row["id"])
            except (RuntimeError, OSError, ValueError, KeyError):
                continue
            if ended is None:
                continue
            self.remember_recovery(ended)
            self.end_hold(ended)
            sys.stderr.write("같은 세션의 남는 연결을 정리했습니다: %s\n" % ended.get("host"))
            closed.append(row["id"])
        return closed

    def close_idle_runs(self):
        """End terminals running their own CLI left unused for hours (terminals.idle_runs) whose
        screen rests at an empty prompt on two sweeps RUN_REST_SECONDS apart: no turn running, no
        question, nothing typed (chat.screen_at_rest). A session it names must be idle, done or
        no longer listed on a list of its host read lately (codex_list_current); one at work or waiting keeps it. A
        session on another host over SSH names none: its screen decides. A Claude session is asked
        itself instead of the list (claude_run_over). The board's sweep looking never counts as a
        use. Returns their IDs."""
        idle = getattr(self.terminals, "idle_runs", None)
        if idle is None:
            return []
        from chat import claude_background_shown, claude_draft_absent, codex_background_shown, screen_at_rest
        from terminal import BOT_DONE_IDLE, CLAUDE_RUN_IDLE
        now, closed, resting = time.monotonic(), [], set()
        pins, asked = None, {}
        # A bot's window whose answer its own records hold is over: it waits BOT_DONE_IDLE, not hours.
        bots = getattr(self.terminals, "idle_bot_runs", list)()
        his = self.user_wrote()
        openers = self.opened_by() if getattr(self, "session_openers", None) else None
        answered = {row["id"]: row for row in bots if not his(row) and self.gideon_result_recorded(row["key"])}
        for row in [*answered.values(), *(row for row in idle() if row["id"] not in answered)]:
            native = row.get("nativeSource")
            managed = openers is not None and not str(row.get("key") or "").startswith("gideon:")
            if his(row) or managed and not openers(native):
                continue
            name = row.get('host') or (native or {}).get('host')
            if any(h['name'] == name and h.get('platform') == 'windows' for h in self.board.hosts):
                continue
            # A Claude run is its session: a pinned one stays, another only after CLAUDE_RUN_IDLE.
            claude = (row.get("program") == "claude" or row.get("agent") == "claude"
                      or (isinstance(native, dict) and native.get("agent") == "claude"))
            if isinstance(native, dict):
                if pins is None:
                    pins = self.pinned_sources()
                if pins is False or any(self.same_pinned(pin, native) for pin in pins):
                    continue
            if claude and (not isinstance(row.get("idleSeconds"), int) or not isinstance(native, dict)
                           or row["idleSeconds"] < (BOT_DONE_IDLE if row["id"] in answered else CLAUDE_RUN_IDLE)):
                continue  # One whose session is not known cannot be asked what it still runs.
            gideon = str(row.get("key") or "").startswith("gideon:")
            claude_idle = CLAUDE_RUN_IDLE
            if row["id"] in answered:
                claude_idle = BOT_DONE_IDLE
            elif claude and gideon and not self.gideon_result_recorded(row["key"]):
                claude_idle = self.GIDEON_RUN_IDLE
                if row["idleSeconds"] < claude_idle:
                    continue
            # A Claude session is asked directly below (claude_run_over): the list is read only
            # while someone watches the board, so overnight it would keep every run.
            if isinstance(native, dict) and not claude:
                if not self.codex_list_current(native.get("host")):
                    # Read again only for a run its screen would let go (looked at again below).
                    try:
                        screen = self.terminals.capture(row["id"], styled=True, touch=False)
                    except (RuntimeError, OSError, ValueError, KeyError):
                        continue
                    if (not screen_at_rest(screen) or codex_background_shown(screen)
                            or not self.codex_list_current(native.get("host"), asked)):
                        continue
                try:
                    phase = self.board.source(native).get("phase")
                except ValueError:
                    continue
                owner = next((h for h in self.board.hosts if h["name"] == native.get("host")), {})
                if owner.get("platform") == "windows":
                    continue
                if phase not in ("idle", "done", "closed"):
                    continue
            try:
                screen = self.terminals.capture(row["id"], styled=True, touch=False)
            except (RuntimeError, OSError, ValueError, KeyError):
                continue
            if not screen_at_rest(screen) or not claude and codex_background_shown(screen):
                continue
            seen = None
            if claude:
                seen = None if claude_background_shown(screen) else self.claude_run_over(
                    native, claude_idle, None if gideon else row.get("createdAt"))
                if seen is None or seen.get("neverPrompted") and not claude_draft_absent(screen):
                    continue
            if managed and claude and (not self.answered_and_idle(seen, claude_idle) or not claude_draft_absent(screen)):
                continue
            resting.add(row["id"])
            if now - self.runs_at_rest.setdefault(row["id"], now) < self.RUN_REST_SECONDS:
                continue
            if isinstance(native, dict) and not claude and not self.codex_rests_now(native, self.CODEX_LIST_WAIT):
                continue
            if managed:
                if not claude:
                    from terminal import RUN_IDLE
                    if not self.run_at_rest(row, native, RUN_IDLE):
                        continue
                current = self.pinned_sources()
                if (current is False or self.user_wrote()(row) or not self.opened_by()(native)
                        or any(self.same_pinned(pin, native) for pin in current)):
                    continue
            try:
                ended = (self.terminals.release_run(row["id"], min_idle=claude_idle) if claude or row["id"] in answered
                         else self.terminals.release_run(row["id"]))
            except (RuntimeError, OSError, ValueError, KeyError):
                continue
            if ended is None:
                continue
            resting.discard(row["id"])
            if claude and not gideon:
                self.note_auto_closed(native, seen)
            self.remember_recovery(ended)
            self.end_hold(ended)
            self.note_release(row, "answered" if row["id"] in answered else "idle")
            sys.stderr.write("쓰지 않고 쉬는 실행 터미널을 정리했습니다: %s %s\n"
                             % (ended.get("host"), ended.get("program") or ended.get("mode")))
            closed.append(row["id"])
        self.runs_at_rest = {key: value for key, value in self.runs_at_rest.items() if key in resting}
        return closed

    # Making room for a session being opened (reserve_room): a window a program opened for the user
    # may end once unused this long. The whole look is bounded: the one asking waits for it.
    PROGRAM_RUN_IDLE = 600  # the longest unused goes first; it opens again in seconds
    ROOM_SECONDS = 8
    RELEASE_LOG_BYTES = 1024 * 1024

    @contextmanager
    def reserve_room(self, key):
        """terminals.reserve for opening or reopening a session. When every terminal is open, one
        that is safe to open again later ends first (end_one_run); when none is, the error
        says what holds them. The terminals the user opened never end this way. Below the limit
        too, nothing opens while this machine is nearly out of memory (hardware.memory_tight)."""
        from hardware import memory_tight
        from terminal import TerminalsFull
        with self.room_lock:
            used = memory_tight()
            if used is not None:
                raise TerminalsFull("메모리가 거의 차서(%d%% 사용) 새 터미널을 열지 않았습니다. 세션 목록의 '터미널'에서 쓰지 않는 "
                                    "터미널을 닫거나 잠시 뒤 다시 실행해 주세요." % used)
            held = self.terminals.reserve(key)
            try:
                held.__enter__()
            except TerminalsFull as exc:
                if self.end_one_run(key) is None:
                    raise TerminalsFull("%s 자동으로 닫을 수 있는 것이 없었어요: %s." % (exc, self.held_by())) from None
                held = self.terminals.reserve(key)
                held.__enter__()
        try:
            yield
        finally:
            held.__exit__(None, None, None)

    def room_rows(self):
        """(order, row) of the runs that may end for another, the longest unused first: a bot's
        whose answer is recorded, then a program's unused for PROGRAM_RUN_IDLE. One the user
        wrote into himself is his."""
        from terminal import BOT_DONE_IDLE, BOT_KEY
        opened_by, his, found = self.opened_by(), self.user_wrote(), []
        for row in self.terminals.idle_runs(min_idle=min(BOT_DONE_IDLE, self.PROGRAM_RUN_IDLE), recorded=True):
            if his(row):
                continue
            if str(row.get("key") or "").startswith(BOT_KEY):
                if row["idleSeconds"] >= BOT_DONE_IDLE and self.gideon_result_recorded(row["key"]):
                    found.append((0, row))
            elif opened_by(row.get("nativeSource")) and row["idleSeconds"] >= self.PROGRAM_RUN_IDLE:
                found.append((1, row))
        return sorted(found, key=lambda item: (item[0], -item[1]["idleSeconds"]))

    def opened_by(self):
        store = getattr(self, "session_openers", None)
        try:
            return store.opened_by() if store is not None else lambda source: None
        except (GoalError, ValueError, OSError, RuntimeError):
            return lambda source: None

    def user_wrote(self):
        """Whether the user himself wrote into a run's terminal or conversation. When the record
        cannot be read, every run counts as his."""
        store = getattr(self, "session_user_input", None)
        try:
            used = store.used() if store is not None else lambda source: False
        except (GoalError, ValueError, OSError, RuntimeError):
            return lambda row: True
        return lambda row: bool(row.get("userInput")) or used(row.get("nativeSource"))

    def codex_rests_now(self, native, wait=None):
        """Whether a Codex session is not working, by its host's list read again just now: the
        kept list may be minutes old, and work that began since shows only there."""
        name, asked = native.get("host"), time.time()
        host = next((h for h in self.board.hosts if h["name"] == name), None)
        if host is None:
            return False
        try:
            reading = threading.Thread(target=self.board.poll, args=(host,), daemon=True)
            reading.start()
        except RuntimeError:
            return False
        reading.join(wait or self.CODEX_FRESH_WAIT)
        row = self.board.state.get(name) or {}
        # A resident watcher that delivered meanwhile is newer still (Board.poll keeps its answer).
        if reading.is_alive() or not row.get("ok") or not (row.get("live") or (row.get("fetchedAt") or 0) >= int(asked)):
            return False
        try:
            return self.board.source(native).get("phase") in ("idle", "done", "closed")
        except ValueError:
            return False

    def end_one_run(self, wanted):
        """End the first of room_rows that is at rest, asked now; its row, or None."""
        from terminal import BOT_DONE_IDLE
        until, pins = time.monotonic() + self.ROOM_SECONDS, self.pinned_sources()
        for order, row in self.room_rows() if pins is not False else []:
            if time.monotonic() >= until:
                break
            minimum = self.PROGRAM_RUN_IDLE if order else BOT_DONE_IDLE
            native = row.get("nativeSource")
            if (not isinstance(native, dict) or any(self.same_pinned(pin, native) for pin in pins)
                    or not self.run_at_rest(row, native, minimum)):
                continue
            # A pin or personal input may have arrived during the host read.
            current = self.pinned_sources()
            if (current is False or any(self.same_pinned(pin, native) for pin in current)
                    or self.user_wrote()(row) or (order and not self.opened_by()(native))):
                continue
            try:
                ended = self.terminals.release_run(row["id"], min_idle=minimum, recorded=True)
            except (RuntimeError, OSError, ValueError, KeyError):
                continue
            if ended is None:
                continue
            store = getattr(self, "session_auto_closed", None)
            if order and store is not None and native.get("agent") == "claude":
                try:
                    store.mark(native, int(time.time()))
                except (GoalError, ValueError, RuntimeError, OSError):
                    pass
            self.remember_recovery(ended)
            self.end_hold(ended)
            self.note_release(row, "room", wanted)
            sys.stderr.write("새로 여는 세션의 자리를 만들려고 쉬는 터미널을 닫았습니다: %s %s\n"
                             % (ended.get("host"), str(native.get("id"))[:8]))
            return ended
        return None

    def run_at_rest(self, row, native, minimum):
        """Whether a run of this Mac may end now: its screen rests at an empty input box before
        and after its session itself said it is idle with nothing in the background."""
        from chat import claude_background_shown, claude_draft_absent, codex_background_shown, screen_at_rest
        host = next((h for h in self.board.hosts if h["name"] == native.get("host")), None)
        if host is None or not host.get("local") or host.get("platform") == "windows":
            return False
        claude = native.get("agent") == "claude"
        def resting():
            try:
                screen = self.terminals.capture(row["id"], styled=True, touch=False)
            except (RuntimeError, OSError, ValueError, KeyError):
                return False
            return screen_at_rest(screen) and (claude_draft_absent(screen) and not claude_background_shown(screen)
                                               if claude else not codex_background_shown(screen))
        if not resting():
            return False
        if claude:
            seen = self.claude_run_over(native, minimum, row.get("createdAt"))
            if seen is None or seen.get("neverPrompted"):
                return False
        else:
            if not self.codex_rests_now(native):
                return False
            try:
                seen = self.transfers.rpc(host, "chat", {"action": "read", "source": native}, timeout=self.ROOM_SECONDS)
            except (RuntimeError, OSError, ValueError, KeyError):
                return False
        try:
            listed = self.board.source(native)
        except (KeyError, ValueError):
            return False
        if (listed.get("phase") not in ("idle", "done", "closed") or listed.get("backgroundShellRunning")
                or not self.answered_and_idle(seen, minimum)):
            return False
        observe = getattr(self.terminals, "observe_work", None)
        if observe:
            observe(row["id"], seen["messages"])
        return resting()

    @staticmethod
    def answered_and_idle(seen, minimum):
        """Only a finished reply with no later or still queued instruction can free a seat."""
        if (not isinstance(seen, dict) or seen.get("phase") not in ("idle", "done", "closed")
                or any(seen.get(k) for k in ("error", "activeFlags", "activeTurnId", "backgroundShellRunning",
                                              "pendingWork", "followUp", "requiresInput", "workingSince"))):
            return False
        messages = seen.get("messages")
        if not isinstance(messages, list) or not messages or not isinstance(messages[-1], dict):
            return False
        last = messages[-1]
        if (last.get("role") != "assistant" or last.get("phase") == "commentary"
                or last.get("turnStatus") not in (None, "completed")):
            return False
        end = last.get("ts")
        if type(end) not in (int, float) or not 0 < end <= time.time() - minimum:
            return False
        turns = seen.get("turns") or []
        if turns and (not isinstance(turns, list) or not isinstance(turns[-1], dict)
                      or turns[-1].get("status") != "completed"
                      or turns[-1].get("id") != last.get("turnId")):
            return False
        queued = seen.get("queuedPrompts") or []
        return (isinstance(queued, list)
                and all(isinstance(m, dict) and type(m.get("ts")) in (int, float)
                        and 0 < m["ts"] <= end for m in queued)
                and not any(isinstance(m, dict) and m.get("role") == "user"
                            and type(m.get("ts")) in (int, float) and m["ts"] > end for m in messages))

    def held_by(self):
        """What the open terminals are, in a few words, for the one whose session found no room."""
        from terminal import BOT_KEY
        opened_by, pins, count = self.opened_by(), self.pinned_sources() or [], {}
        for row in self.terminals.list():
            if not row.get("alive") or row.get("closed"):
                continue
            native = row.get("nativeSource")
            try:
                phase = self.board.source(native).get("phase") if isinstance(native, dict) else None
            except ValueError:
                phase = None
            if phase == "working":
                what = "작업 중"
            elif phase == "needs_input":
                what = "입력 대기"
            elif not isinstance(native, dict):
                what = "대화를 확인하지 못한 창"
            elif any(self.same_pinned(pin, native) for pin in pins):
                what = "상단 고정"
            elif str(row.get("key") or "").startswith(BOT_KEY):
                what = "봇이 연 세션"
            elif opened_by(native):
                what = opened_by(native) + " 세션(휴식 시간 또는 완료 상태 확인 필요)"
            else:
                what = "직접 연 세션"
            count[what] = count.get(what, 0) + 1
        return ", ".join("%s %d개" % item for item in sorted(count.items(), key=lambda item: -item[1])) or "확인하지 못함"

    def note_release(self, row, why, wanted=None):
        """One line per run the board ended by itself: which conversation, how long unused, why
        ("answered", "idle", "room"). No text of the conversation. Best effort."""
        native = row.get("nativeSource") if isinstance(row.get("nativeSource"), dict) else {}
        line = {"at": int(time.time()), "why": why, "terminal": row.get("id"), "title": str(row.get("title") or "")[:120],
                "openedBy": self.opened_by()(native), "idleMinutes": (row.get("idleSeconds") or 0) // 60,
                "session": {key: native.get(key) for key in ("host", "agent", "id", "sessionId", "home") if native.get(key)},
                **({"for": wanted} if wanted else {})}
        path = Path(self.state_dir) / "auto-released.jsonl"
        try:
            if path.exists() and path.stat().st_size > self.RELEASE_LOG_BYTES:
                os.replace(path, str(path) + ".1")
            with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600), "w") as out:
                out.write(json.dumps(line, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def claude_run_over(self, native, min_idle, opened=None):
        """The conversation, when its host says, asked now, that this Claude session is idle with no
        background command ("shell" is not "idle") and its last message is `min_idle` old. The
        transcript's file time is not used: Claude Code also writes to it without a message.
        A session its host knows was never prompted (neverPrompted) has no message to date: its
        window (`opened`) and its process must both be `min_idle` old. Anything not told: None."""
        host = next((h for h in self.board.hosts if h["name"] == native.get("host")), None)
        if host is None:
            return None
        try:
            seen = self.transfers.rpc(host, "chat", {"action": "read", "source": native, "allowMissingTranscript": True}, timeout=20)
        except (RuntimeError, OSError, ValueError, KeyError):
            return None
        if (not isinstance(seen, dict) or seen.get("error") or seen.get("phase") != "idle"
                or seen.get("claudeStatus") != "idle"):
            return None
        messages = seen.get("messages")
        if seen.get("conversationUnavailable"):
            since = (opened, seen.get("startedAt"))
            new = seen.get("neverPrompted") is True and not messages and not seen.get("queuedPrompts") and all(
                type(at) in (int, float) and at > 0 and time.time() - at >= min_idle for at in since)
            return seen if new else None
        last = messages[-1].get("ts") if isinstance(messages, list) and messages and isinstance(messages[-1], dict) else None
        if type(last) not in (int, float) or last <= 0 or time.time() - last < min_idle:
            return None
        # Every prompt ever queued is listed, taken or not: one newer than the last message may still wait.
        queued = seen.get("queuedPrompts") or []
        over = isinstance(queued, list) and all(
            isinstance(item, dict) and type(item.get("ts")) in (int, float) and 0 < item["ts"] <= last for item in queued)
        return seen if over else None

    @staticmethod
    def gideon_result_recorded(key):
        """Whether Gideon's own records hold the result of the review this window ran. The
        private overlay answers; without it, or on any failure, the result is not known."""
        try:
            from sessionholic_bridge import gideon_result_recorded
            return gideon_result_recorded(key) is True
        except Exception as exc:  # The sweep only waits longer.
            sys.stderr.write("기디언 결과 기록을 확인하지 못했습니다: %s\n" % type(exc).__name__)
            return False

    def note_auto_closed(self, native, seen):
        """Remember a conversation the sweep ended, for the first list (retained_user_sessions).
        A one-line trial (one short line sent, nothing after) is not worth a place there."""
        store = getattr(self, "session_auto_closed", None)
        sent = [m for m in seen.get("messages") or [] if isinstance(m, dict) and m.get("role") == "user"]
        text = str(sent[0].get("text") or "").strip() if len(sent) == 1 else ""
        if store is None or not sent or (len(sent) == 1 and "\n" not in text and len(text) <= 300):
            return
        try:
            store.mark(native, int(time.time()))
        except (GoalError, ValueError, RuntimeError, OSError):
            pass

    def pinned_sources(self):
        """The pinned sessions' sources, or False when the pin store cannot be read (the
        sweep then closes no run that names a session)."""
        store = getattr(self, "session_pinned", None)
        if store is None:
            return []
        try:
            return store.sources()
        except (GoalError, ValueError, OSError, RuntimeError):
            return False

    @classmethod
    def same_pinned(cls, pin, native):
        """A pin names this run's session (keeping a run, so a near match counts): for Claude
        its worker id or conversation on the same host (a pin keeps no cwd), else its thread."""
        if (not isinstance(pin, dict) or not isinstance(native, dict) or pin.get("agent") != native.get("agent")
                or pin.get("host") != native.get("host")):
            return False
        if native.get("agent") == "claude":
            names = {native.get("id"), native.get("sessionId")} - {None, ""}
            return bool(names & ({pin.get("id"), pin.get("sessionId")} - {None, ""}))
        return cls.identity(pin) == cls.identity(native)

    def start_hold_sweep(self):
        def run():
            time.sleep(self.HOLD_SWEEP_FIRST)
            swept = recovered = None
            while True:
                try:
                    self.close_idle_launchers()
                    self.close_idle_codex_attaches()
                    self.close_spare_attaches()
                    self.close_idle_runs()
                except Exception as exc:  # The sweep never stops the board.
                    sys.stderr.write("새 세션 터미널 정리에 실패했습니다: %s\n" % type(exc).__name__)
                try:
                    self.sweep_holds()
                except Exception as exc:  # The sweep never stops the board.
                    sys.stderr.write("실행 보관 정리에 실패했습니다: %s\n" % type(exc).__name__)
                if swept is None or time.monotonic() - swept >= self.LEFTOVER_SWEEP_SECONDS:
                    swept = time.monotonic()
                    try:
                        self.sweep_leftovers()
                    except Exception as exc:
                        sys.stderr.write("테스트 잔여물 정리에 실패했습니다: %s\n" % type(exc).__name__)
                if recovered is None or time.monotonic() - recovered >= self.RECOVERY_SWEEP:
                    recovered = time.monotonic()
                    try:
                        self.prune_recoveries()
                    except Exception as exc:  # The sweep never stops the board.
                        sys.stderr.write("목록에서 빠진 대화 정리에 실패했습니다: %s\n" % type(exc).__name__)
                time.sleep(self.HOLD_SWEEP_SECONDS)
        threading.Thread(target=run, name="hold-sweep", daemon=True).start()

    LINK_WINDOW = 1800  # a launcher's first session counts within 30 minutes of its terminal

    def linked_terminals(self):
        observe = getattr(self.terminals, "list_linked", None)
        if observe is not None:
            return observe(self._link_observed_sessions)
        records = self.terminals.list()
        return self.terminals.list() if self._link_observed_sessions(records) else records

    def link_new_sessions(self):
        if getattr(self.terminals, "link_native", None) is None:
            return
        try:
            self.linked_terminals()
        except (RuntimeError, OSError, ValueError):
            pass

    def _link_observed_sessions(self, terminals):
        """Estimate a "새 세션" link after observing Codex, Claude, or SSH to a known board host.
        Match the earliest unclaimed interactive session for that agent or SSH destination,
        or persist a hold on further estimates if another terminal shares that candidate.
        Only other hosts allow 30 seconds of clock difference. If a confirmed program
        contradicts an estimate, discard it. After a removal, recompute holds from a
        fresh list and leave new estimates for the next observation."""
        record = getattr(self.terminals, "link_native", None)
        if record is None:
            return
        unlink = getattr(self.terminals, "unlink_estimated_native", None)
        hold = getattr(self.terminals, "hold_native_link", None)
        windows_hosts = {h["name"] for h in self.board.hosts if not h.get("local") and h.get("platform") == "windows"}

        def session_host(terminal):
            program = terminal.get("program")
            origin = terminal.get("host")
            if origin in windows_hosts:
                # This terminal may outlive changes to the PC's launcher settings.
                if terminal.get("windowsSingleChoice") is not True:
                    return None
                if program is None:
                    return origin
            if program in ("codex", "claude"):
                return origin
            if program != "ssh":
                return None
            target = terminal.get("programHost")
            return next((h["name"] for h in self.board.hosts if target and h["name"] != origin
                         and target in (h["name"], h.get("ssh"))), None)

        released = False
        deferred = set()
        for terminal in terminals:
            if terminal.get("mode") != "new-session" or not terminal.get("alive") or terminal.get("closed"):
                continue
            host = session_host(terminal)
            origin = terminal.get("host")
            program = terminal.get("program")
            native = terminal.get("nativeSource")
            if not native or unlink is None or program is None or terminal.get("linkConfidence") != "estimated":
                continue
            wrong_host = native["host"] != host if host else program == "ssh" and native["host"] == origin
            wrong_agent = program in ("codex", "claude") and native["agent"] != program
            if not (wrong_host or wrong_agent or program == "claude-agents"):
                continue
            deferred.add(terminal["id"])
            try:
                if unlink(terminal["id"], native):
                    released = True
            except (KeyError, ValueError, RuntimeError, OSError):
                pass
        if released:
            # A released claim must be visible when deciding which candidates overlap.
            terminals = self.terminals.list()
        changed = released
        pending = []
        unresolved_ssh = []
        for terminal in terminals:
            if terminal.get("mode") != "new-session" or not terminal.get("alive") or terminal.get("closed"):
                continue
            if terminal.get("nativeSource") and terminal["id"] not in deferred:
                continue
            host = session_host(terminal)
            origin = terminal.get("host")
            program = terminal.get("program")
            # Unobserved launchers and Windows menus still compete for sessions
            # on their own host, even when they cannot claim one themselves.
            candidate_host = host or (origin if program is None else None)
            if type(terminal.get("createdAt")) is int:
                if candidate_host:
                    pending.append((terminal, candidate_host, bool(host) and not terminal.get("linkHold")))
                elif program == "ssh":
                    unresolved_ssh.append(terminal)
        claimable_hosts = {host for _, host, can_link in pending if can_link}
        if not claimable_hosts:
            return changed
        # An SSH whose destination is unconfirmed can still own a session on
        # another host. Count it for ambiguity without letting it claim one.
        pending.extend((terminal, host, False) for terminal in unresolved_ssh
                       for host in claimable_hosts if host != terminal.get("host"))
        taken = {json.dumps(self.identity(t["nativeSource"]), sort_keys=True) for t in terminals
                 if isinstance(t.get("nativeSource"), dict)}
        local_hosts = {h["name"] for h in self.board.hosts if h.get("local")}
        found = []
        for terminal, host, can_link in sorted(pending, key=lambda item: item[0]["createdAt"]):
            data = (self.board.state.get(host) or {}).get("data") or {}
            opened = terminal["createdAt"]
            earliest = opened if host in local_hosts else opened - 30
            candidates = []
            program = terminal.get("program")
            for agent in ("codex", "claude"):
                if program in ("codex", "claude") and agent != program:
                    continue
                for row in data.get(agent) or []:
                    native = self._native_of(host, agent, row)
                    started = row.get("startedAt")
                    if (native is None or type(started) is not int
                            or not earliest <= started <= opened + self.LINK_WINDOW
                            or json.dumps(self.identity(native), sort_keys=True) in taken):
                        continue
                    candidates.append((started, native))
            found.append((terminal, candidates, can_link))
        # A session that could be either of two terminals still waiting on its host (both opened
        # before it started) is neither's: start times cannot tell them apart, and a wrong link
        # shows another conversation beside the terminal and opens the wrong one from its card.
        shared = {}
        for _terminal, candidates, _can_link in found:
            for _started, native in candidates:
                key = json.dumps(self.identity(native), sort_keys=True)
                shared[key] = shared.get(key, 0) + 1
        for terminal, candidates, can_link in found:
            if not can_link:
                continue
            candidates = [item for item in candidates
                          if json.dumps(self.identity(item[1]), sort_keys=True) not in taken]
            if not candidates:
                continue
            native = min(candidates, key=lambda item: item[0])[1]
            key = json.dumps(self.identity(native), sort_keys=True)
            terminal_id = terminal["id"]
            try:
                # Neither a later candidate nor a later observation resolves this ambiguity.
                if shared[key] > 1:
                    if hold is not None and hold(terminal_id):
                        changed = True
                    continue
                if not released and terminal_id not in deferred and record(terminal_id, native, confidence="estimated"):
                    taken.add(key)
                    changed = True
            except (KeyError, ValueError, RuntimeError, OSError):
                continue
        return changed

    @staticmethod
    def _native_of(host, agent, row):
        """A listed row as a terminal's native session, or None for rows that never count."""
        cwd = row.get("cwd")
        from pathlib import PureWindowsPath
        if not isinstance(cwd, str) or not (cwd.startswith("/") or PureWindowsPath(cwd).drive and PureWindowsPath(cwd).is_absolute()):
            return None
        if agent == "codex":
            if row.get("source") not in (None, "cli", "vscode") or not HOME_KEY.match(row.get("home") or ""):
                return None
            try:
                identifier = str(uuid.UUID(str(row.get("id"))))
            except ValueError:
                return None
            return {"host": host, "agent": "codex", "id": identifier, "home": row["home"], "cwd": cwd}
        identifier = row.get("id")
        if (row.get("kind") == "background" or not isinstance(identifier, str)
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{3,127}", identifier)):
            return None
        native = {"host": host, "agent": "claude", "id": identifier, "home": None, "cwd": cwd}
        if row.get("kind") == "interactive":
            native["kind"] = "interactive"
        if isinstance(row.get("sessionId"), str) and re.fullmatch(r"[0-9A-Za-z-]{8,64}", row["sessionId"]):
            native["sessionId"] = row["sessionId"]
        return native

    @staticmethod
    def identity(row):
        return {k: row.get(k) for k in ("host", "agent", "id", "home")}

    @classmethod
    def route_identity(cls, row):
        ref = cls.identity(row)
        if row.get('cwd'):
            ref['cwd'] = row['cwd']
        if row.get('agent') == 'claude' and row.get('sessionId'):
            ref['sessionId'] = row['sessionId']
        return ref

    @classmethod
    def same_native(cls, left, right):
        if not isinstance(left, dict) or not isinstance(right, dict):
            return False
        a, b = cls.identity(left), cls.identity(right)
        if a.get('agent') == b.get('agent') == 'claude':
            from session_recovery import same_claude_conversation
            return same_claude_conversation(left, right)
        return a == b and left.get('cwd') == right.get('cwd')

    @classmethod
    def native_of(cls, source):
        """A terminal's nativeSource; a Claude row also names its conversation (sessionId), so
        the board can match the listed row exactly (a worker id can be reused)."""
        native = {**cls.identity(source), "cwd": source.get("cwd"), "kind": source.get("kind")}
        session_id = source.get("sessionId")
        if source.get("agent") == "claude" and isinstance(session_id, str) and re.fullmatch(r"[0-9A-Za-z-]{8,64}", session_id):
            native["sessionId"] = session_id
        return native

    def bot_request(self, source):
        service = getattr(self, "bot_requests", None)
        if service is None:
            return None
        # On the way of every read, send and notification: the last list at once, never a wait
        # for a bot's ledger to be read (BotRequests.requests_now).
        now = getattr(service, "requests_now", None)
        for request in (now() if now else service.snapshot().get("requests", [])):
            native = request.get("nativeRef")
            if isinstance(native, dict) and self.identity({**native, "host": request.get("host")}) == self.identity(source):
                return request
        return None

    def ensure_direct_session(self, source):
        try:
            listed = self.board.source(source)
        except ValueError:
            listed = None
        owns = getattr(getattr(self, "bot_requests", None), "owns", None)
        blocked = ((listed or {}).get("botOrigin") == "slack"
                   or self.bot_request(source) or (owns is not None and owns(source)))
        if not blocked and listed is None:
            ref = self.identity(source)
            if ref["agent"] == "claude" and source.get("sessionId"):
                ref["sessionId"] = source["sessionId"]
            record = self.recoveries.get(ref, require_unambiguous=True)
            blocked = record and record.get("presentation", {}).get("botOrigin") == "slack"
        if blocked:
            raise ValueError("봇을 통해 받은 요청입니다. 요청자의 권한과 사용 범위를 유지하도록 원래 봇에서 이어가 주세요.")

    def ensure_direct_terminal(self, terminal_id):
        for terminal in self.terminals.list():
            if terminal.get("id") != terminal_id or terminal.get("linkConfidence") == "estimated":
                continue
            native = terminal.get("nativeSource") or (terminal.get("metadata") or {}).get("nativeSource")
            if isinstance(native, dict):
                self.ensure_direct_session(native)
            return

    def resume_preview(self, source):
        host = next(h for h in self.board.hosts if h["name"] == source["host"])
        if not self.board.state[host["name"]]["ok"]:
            return {"allowed": False, "blockedByBoard": False,
                    "reason": "기기가 다시 연결되면 같은 세션을 열 수 있습니다."}
        # Only the native termination marker proves board termination intent.
        # Legacy tmux/TUI tombstones never prove a native conversation ended.
        selector = {key: source.get(key) for key in ("host", "agent", "id", "home", "cwd", "kind", "sessionId", "phase")}
        result = self.transfers.rpc(host, "resume_preview", {"source": selector}, timeout=12)
        if not isinstance(result, dict) or type(result.get("allowed")) is not bool:
            raise RuntimeError("원본 세션의 재개 가능 여부를 확인하지 못했습니다.")
        return result

    def plan(self, payload):
        source = self.resolve_source(payload.get("source"), verify=True)
        self.ensure_direct_session(source)
        target = payload.get("target")
        if not isinstance(target, dict) or target.get("agent") not in ("claude", "codex"):
            raise ValueError("이어갈 에이전트와 계정을 선택해 주세요.")
        target = {key: target.get(key) for key in ("host", "agent", "account")}
        if any(not isinstance(value, str) for value in target.values()):
            raise ValueError("기기·에이전트·계정을 선택해 주세요.")
        host = next((h for h in self.board.hosts if h["name"] == target.get("host")), None)
        if host is None:
            raise ValueError("등록되지 않은 기기입니다.")
        current = "claude:default" if source["agent"] == "claude" else "codex:" + source["home"]
        same = source["host"] == target["host"] and source["agent"] == target["agent"] and current == target.get("account")
        if not same:
            # Another host (transfer) or another agent/account (handoff) is no longer offered.
            raise ValueError(ELSEWHERE_UNSUPPORTED)
        source_host = next(h for h in self.board.hosts if h["name"] == source["host"])
        windows = source_host.get("platform") == "windows"
        # A kept (unlisted) session on its own Mac host reopens as itself; resume_preview refuses
        # one still running. An interactive Claude one is unlisted once its process ended (a
        # background one is attached as before).
        resume = payload.get("resume") is True or bool(
            source.get("recoverySource") and source_host.get("platform") != "windows"
            and (source["agent"] == "codex" or source.get("kind") == "interactive"))
        # A Claude conversation whose process ended reopens on its own Mac host (launch resume_preview).
        if resume and source["agent"] != "codex" and windows:
            raise ValueError("같은 기기·계정의 세션만 다시 열 수 있습니다.")
        resume = resume or (source["agent"] == "codex" and source.get("phase") in ("closed", "notLoaded"))
        allowed, reason, profile = True, None, None
        warnings = []
        if host["local"]:
            profile = next((p for p in self.profiles() if p["id"] == target.get("account") and p["agent"] == target["agent"]), None)
            if not profile or not profile.get("available"):
                allowed, reason = False, (profile or {}).get("reason") or "이 계정의 저장된 로그인을 확인해 주세요."
        else:
            profile = {"id": current, "agent": source["agent"], "home": source.get("home", ".claude"), "label": source.get("account") or "현재 계정", "available": True}
        if not source["online"]:
            allowed, reason = False, "원본 기기의 연결을 확인한 뒤 다시 시도해 주세요."
        windows_resumed = False
        route_key = hashlib.sha256(json.dumps([self.route_identity(source), target], sort_keys=True).encode()).hexdigest()
        existing = next((item for item in self.terminals.list()
                         if item.get("alive") and not item.get("closed")
                         and item.get("key", "").split(":")[0] == route_key
                         and (source["agent"] != "claude"
                              or (item.get("linkConfidence") != "estimated"
                                  and self.same_native(item.get("nativeSource"), source)))), None)
        if existing is None:
            # The session already runs in another board terminal linked to it exactly (an earlier
            # handoff's or a resume's new run): that one opens again, never a second connection
            # to it. A 새 세션 terminal linked only by its start time is the screen's choice to open.
            existing = next((item for item in self.terminals.list()
                             if item.get("alive") and not item.get("closed") and item.get("linkConfidence") != "estimated"
                             and isinstance(item.get("nativeSource"), dict)
                             and self.same_native(item["nativeSource"], source)), None)
        if (source["agent"] == "claude" and source.get("kind") != "background" and not windows and not existing
                and not resume):
            allowed, reason = False, "이 Claude 세션은 기존 터미널에서 실행 중입니다. 백그라운드 세션만 직접 연결할 수 있어요."
        if allowed and resume:
            preview = self.resume_preview(source)
            allowed, reason = preview["allowed"], preview.get("reason")
        elif allowed and windows and not existing:
            # A PC conversation resumed in an open board terminal now runs there: that one is reopened.
            try:
                spec = self.transfers.rpc(host, "terminal_plan", {"source": source, "takeover": self.windows_takeover(source)}, timeout=12)
                windows_resumed = spec.get("resumed") is True
                if spec.get("replaces") is True:
                    warnings.append("보드 연결이 끊긴 채 PC에 남아 있던 이 대화의 실행을 닫고 같은 대화를 다시 엽니다. 대화 기록은 그대로 유지됩니다.")
            except (ValueError, RuntimeError, OSError) as exc:
                allowed, reason = False, str(exc)
        if not shutil.which("tmux", path=collector_path()):
            allowed, reason = False, "이 기기에 tmux를 설치한 뒤 터미널을 열 수 있어요."
        mode = "resume" if resume else "attach"
        summary = ("같은 기기·계정에서 저장된 대화를 다시 엽니다. 메시지는 보내지 않습니다." if resume else
                   "기존 작업의 터미널에 연결합니다.")
        if windows_resumed:
            summary = "PC에 저장된 대화를 그 PC의 터미널에서 다시 엽니다. 메시지는 보내지 않습니다."
        if allowed and existing:
            mode, summary = "reconnect", "이미 열어 둔 터미널에 다시 연결합니다."
        plan = {"id": secrets.token_hex(16), "mode": mode, "allowed": allowed,
                "reason": reason, "summary": summary,
                "warnings": warnings, "source": self.route_identity(source), "target": target,
                "expiresAt": int(time.time()) + 180}
        if mode == "reconnect" and existing is not None and existing.get("id"):
            plan["reconnectId"] = existing["id"]
        with self.lock:
            self.plans = {k: v for k, v in self.plans.items() if v[0]["expiresAt"] > time.time()}
            if len(self.plans) >= 64:
                self.plans.pop(next(iter(self.plans)))
            self.plans[plan["id"]] = (plan, source, profile)
        return plan

    def _link_handoff_goals(self, result):
        """Native launch results identify both ends; time-based new-session links do not."""
        terminal = result.get("terminal") or {}
        mode = terminal.get("launchMode") or terminal.get("mode")
        if (mode not in ("handoff", "transfer") or not terminal.get("sourceKey")
                or not terminal.get("nativeSource") or terminal.get("linkConfidence") == "estimated"):
            return result
        try:
            source = json.loads(terminal["sourceKey"])
            count = self.goals.link_sessions(source, terminal["nativeSource"], actor_label=BRAND["shortName"])
            if getattr(self, "work", None) is not None:
                self.work.link_sessions(source, terminal["nativeSource"])
            if count:
                result["goalLinksUpdated"] = count
            result.pop("goalLinkWarning", None)
        except (GoalError, ValueError, TypeError):
            # The native launch may already be running: never report that it failed or
            # encourage another launch just because optional goal metadata could not save.
            result["goalLinkWarning"] = "세션은 준비됐지만 작업 연결을 저장하지 못했습니다. 작업 상세에서 세션을 연결해 주세요."
        return result

    def launch(self, plan_id, request_id):
        if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,100}", request_id):
            raise ValueError("실행 요청 식별자가 필요합니다.")
        done, result = self._begin(request_id, plan_id)
        if done:
            if isinstance(result, LaunchFailure):
                raise result
            return self._link_handoff_goals(result)
        settled = False
        try:
            result = self._launch(plan_id, request_id)
            settled = True
            return result
        except LaunchFailure:
            settled = True
            raise
        finally:
            if not settled:
                self._finish(request_id, plan_id, record=False)

    def _launch(self, plan_id, request_id):
        """One owned launch request; its result (or LaunchFailure) is settled with _finish."""
        with self.lock:
            saved = self.plans.get(plan_id)
        if not saved or saved[0]["expiresAt"] <= time.time():
            raise ValueError("선택이 만료됐어요. 실행 설정을 다시 확인해 주세요.")
        plan, source, profile = saved
        if plan["mode"] not in ("attach", "resume", "reconnect"):
            raise ValueError(ELSEWHERE_UNSUPPORTED)
        if not plan["allowed"]:
            raise ValueError(plan["reason"])
        key_base = hashlib.sha256(json.dumps([plan["source"], plan["target"]], sort_keys=True).encode()).hexdigest()
        with self._route(key_base):
            # The route may have been busy for a while: the plan is checked again.
            if plan["expiresAt"] <= time.time():
                raise ValueError("선택이 만료됐어요. 실행 설정을 다시 확인해 주세요.")
            rows = self.terminals.list()
            previous = [item for item in rows if item.get("key", "").split(":")[0] == key_base]
            same_claude = (source["agent"] == "claude" and plan["target"] ==
                           {"host": source["host"], "agent": "claude", "account": "claude:default"})
            live = next((item for item in reversed(previous) if item.get("alive") and not item.get("closed")
                         and (not same_claude or (item.get("linkConfidence") != "estimated"
                                                 and self.same_native(item.get("nativeSource"), source)))), None)
            if live is None and plan["mode"] == "reconnect" and plan.get("reconnectId"):
                # The session's own terminal on another route (plan): that one, while it lives.
                live = next((item for item in rows if item.get("id") == plan["reconnectId"]
                             and item.get("alive") and not item.get("closed")
                             and item.get("linkConfidence") != "estimated"
                             and self.same_native(item.get('nativeSource'), source)), None)
            if live:
                # Settled once linked: a waiting repeat never changes it while it is answered.
                result = self._link_handoff_goals({"terminal": live, "mode": plan["mode"], "reused": True})
                self._finish(request_id, plan_id, result)
                return result
            if plan["mode"] == "reconnect":
                raise RuntimeError("열어 둔 터미널이 종료됐어요. 실행 설정을 다시 확인해 주세요.")
            # A new explicit launch after a completed CLI is separate from reconnect.
            key = key_base + (":" + plan_id if previous else "")
            with self.reserve_room(key):
                # Re-validate cached identity, and refresh original status at the transition boundary.
                host = next(h for h in self.board.hosts if h["name"] == source["host"])
                if not self.board.poll(host):
                    raise RuntimeError("원본 기기에 연결할 수 없어 실행하지 않았어요.")
                fresh = self.resolve_source(plan["source"], verify=True)
                if (fresh.get("cwd") != source.get("cwd") or (source.get("agent") == "claude"
                        and source.get("sessionId") and fresh.get("sessionId") != source["sessionId"])):
                    raise ValueError("원래 작업 폴더나 대화가 변경되었습니다. 다시 확인해 주세요.")
                source = fresh
                self.ensure_direct_session(source)
                if plan["mode"] == "resume":
                    preview = self.resume_preview(source)
                    if not preview["allowed"]:
                        raise ValueError(preview.get("reason") or "이 세션은 다시 열 수 없습니다.")
                    source = {**source, "resume": True}
                if host["local"]:
                    from launch import build_launch
                    spec = build_launch(source, {**profile, "host": source["host"]}, [], self.state_dir)
                    from managed_launch import bind
                    spec = bind(spec, profile, source["host"], receipt_path=self.state_dir / "native-launches" / (key_base + ".json"))
                else:
                    spec = self.remote_attach(host, source)
                metadata = {"title": source.get("title") or "작업", "host": plan["target"]["host"], "agent": profile["agent"],
                            "account": profile["label"], "sourceKey": json.dumps(plan["source"], sort_keys=True), "mode": plan["mode"]}
                if spec.get("connectionMode"):
                    metadata.update(mode=spec["connectionMode"], launchMode=plan["mode"])
                native_source = spec.get("nativeSource")
                if plan["mode"] in ("attach", "resume"):
                    native_source = self.native_of(source)
                if native_source:
                    metadata["nativeSource"] = native_source
                if spec.get("holdName"):
                    metadata["holdName"] = spec["holdName"]
                if spec.get("windowsRestricted"):
                    metadata["permissionNotice"] = PERMISSIONS_RESTRICTED
                try:
                    terminal = self.terminals.create(key, spec["argv"], spec["cwd"], spec["env"], metadata)
                    if spec.get("nativeReceiptPath"):
                        from managed_launch import mark_attached
                        mark_attached(spec, terminal["id"])
                except (RuntimeError, ValueError, OSError) as exc:
                    # Preparation can start a native turn before the TUI connects.
                    # Retain an explicit recovery result instead of rerunning it.
                    recovery = {"targetStarted": None, "host": plan["target"]["host"],
                                "destinationCwd": spec["cwd"]}
                    if native_source:
                        recovery["nativeSource"] = native_source
                    try:
                        opened = next((t for t in self.terminals.list() if t.get("key") == key), None)
                    except (RuntimeError, OSError):
                        opened = None
                    if opened:
                        recovery["terminal"] = opened
                    failure = LaunchFailure(recovery)
                    self._finish(request_id, plan_id, failure)
                    raise failure from exc
                if spec.get("windowsSettle"):
                    self.settle_windows_terminal(host, source, terminal["id"])
                result = self._link_handoff_goals({"terminal": terminal, "mode": plan["mode"]})
                self._finish(request_id, plan_id, result)
                return result

    def windows_takeover(self, source):
        """A PC run can be considered for replacement only if it has no live board terminal."""
        if source.get("agent") == "claude":
            return False  # Leave a live Claude run at its original terminal when it cannot be attached.
        return not any(item.get("alive") and not item.get("closed") and self.same_native(item.get("nativeSource"), source)
                       for item in self.terminals.list())

    def settle_windows_terminal(self, host, source, terminal_id):
        """In the background: the PC keeps the permissions its plan recorded while the terminal's
        TUI joins (windows_runtime terminal_settle); the terminal's screen says what it found."""
        def settle():
            from transfer import WINDOWS_SETTLE_SECONDS
            try:
                result = self.transfers.rpc(host, "terminal_settle", {"source": source},
                                            timeout=WINDOWS_SETTLE_SECONDS)
            except (OSError, RuntimeError, ValueError):
                result = {"settled": False}
            if not isinstance(result, dict) or result.get("settled") is None:
                return
            if result.get("settled") is not True:
                notice = PERMISSIONS_UNCONFIRMED
            else:
                notice = PERMISSIONS_RESTRICTED if result.get("restricted") is True else None
            try:
                self.terminals.note_permissions(terminal_id, notice)
            except (OSError, RuntimeError, ValueError):
                pass
        threading.Thread(target=settle, name="windows-settle", daemon=True).start()

    def remote_attach(self, host, source):
        # The owning helper resolves binaries and explicit environment settings.
        # No configuration values or credentials cross back into an SSH command.
        if host.get("platform") == "windows":
            spec = self.transfers.rpc(host, "terminal_plan", {"source": source, "prepare": True,
                                                               "takeover": self.windows_takeover(source)}, timeout=20)
            if source["agent"] == "claude" and not self.same_native(spec.get("nativeSource"), source):
                raise ValueError("같은 PC Claude 대화의 연결인지 확인하지 못했습니다.")
            import collector
            return {"argv": self.transfers.windows_terminal(host, spec), "cwd": str(Path.home()),
                    "env": collector.tool_env(), "connectionMode": spec.get("connectionMode") or "attach",
                    "nativeSource": self.native_of(source),
                    "windowsSettle": spec.get("settle") is True, "windowsRestricted": spec.get("restricted") is True}
        profiles = self.transfers.profiles(host, refresh=True)
        identity = "claude:default" if source["agent"] == "claude" else "codex:" + source["home"]
        profile = next((p for p in profiles if p.get("id") == identity and p.get("available")), None)
        if profile is None:
            raise ValueError("원격 기기의 원본 실행 프로필을 확인하지 못했습니다.")
        selector = {key: source.get(key) for key in ("host", "agent", "id", "home", "cwd", "kind", "sessionId", "phase", "resume")}
        import collector
        argv, hold = self.transfers.terminal(host, ["-I", self.transfers.runtime_paths[host["name"]],
                                                    "attach", json.dumps(selector, ensure_ascii=False)])
        return {"argv": argv, "holdName": hold, "cwd": str(Path.home()), "env": collector.tool_env()}


def collect_local_once(board):
    """This computer's list is read once at a start: until a page opens nothing else reads it,
    and a program that only looks (GET /api/snapshot) would be told it was never read."""
    for host in board.hosts:
        if host.get("local"):
            board.request_refresh(host["name"])


def collector_path():
    return os.pathsep.join(["/opt/homebrew/bin", str(Path.home() / ".local/bin"), "/usr/local/bin", os.environ.get("PATH", "")])


def load_token(path=TOKEN_FILE):
    path = settings.safe_path(path, private=True, allow_missing=True)
    settings.safe_path(path.parent, directory=True, private=True, allow_missing=True)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not path.exists():
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as stream:
            stream.write(secrets.token_urlsafe(32) + "\n")
    descriptor = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "r", encoding="utf-8") as incoming:
        info = os.fstat(incoming.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("접속 토큰의 소유자와 비공개 권한을 확인해 주세요.")
        value = incoming.read(513).strip()
    if not value or len(value) > 512 or any(char.isspace() or ord(char) < 32 for char in value):
        raise ValueError("접속 토큰 파일 형식이 올바르지 않습니다.")
    return value


def load_tailscale_user(path):
    """Read one private, owner-controlled Serve login; never log its contents."""
    path = settings.safe_path(path, private=True)
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError("Tailscale 사용자 파일은 심볼릭 링크를 사용할 수 없습니다.")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            metadata = os.fstat(stream.fileno())
            if (metadata.st_uid != os.getuid() or metadata.st_mode & 0o077
                    or not stat.S_ISREG(metadata.st_mode)):
                raise ValueError("Tailscale 사용자 파일은 현재 사용자 소유의 비공개 일반 파일이어야 합니다.")
            raw = stream.read(4097)
            value = raw.strip()
    except (OSError, UnicodeError):
        raise ValueError("Tailscale 사용자 파일을 읽지 못했습니다.") from None
    if not value or len(raw) > 4096 or any(char.isspace() or ord(char) < 32 for char in value):
        raise ValueError("Tailscale 사용자 파일에는 허용할 로그인 하나를 적어 주세요.")
    return value


def host_allowed(value):
    """Reject DNS-rebinding style Host headers; only loopback and tailnet names are served."""
    value = value or ""
    host = value.split("]")[0] + "]" if value.startswith("[") else value.rsplit(":", 1)[0]
    return host in ("127.0.0.1", "localhost", "[::1]") or host.endswith(".ts.net")


def display_stores(server):
    """The stores a snapshot is decorated with, in order, then the shared preferences, the
    saved prompts and the favorites' category names."""
    return (server.session_labels, server.session_seen, server.session_tidied, server.session_removed,
            server.session_opened, server.session_pinned, server.session_openers, server.session_handover,
            server.claude_plans, server.preferences, server.prompts,
            server.favorite_categories)


def history_candidates(server, refresh=True):
    """Only registered, recently collected owners; a hidden row is not proof of termination."""
    from session_history import DAY, key
    status = server.session_history.status()
    if not status['policy']['enabled']:
        return [], set()
    now = time.time()
    if refresh:
        for host in server.board.hosts:
            if host.get('monitorOnly') or host.get('platform') == 'windows':
                continue
            state = server.board.state.get(host['name']) or {}
            if now - (state.get('fetchedAt') or 0) > 300:
                server.board.poll(host)
    snapshot = server.board.snapshot()
    try:
        protected = {(s['host'], s['agent'], s.get('home'), s['id']) for s in server.session_pinned.sources()}
    except GoalError:
        raise ValueError('고정 세션 정보를 확인하지 못해 정리를 미뤘습니다.') from None
    candidates, seen = [], set()
    for owner in snapshot['hosts']:
        if not owner.get('ok') or now - (owner.get('fetchedAt') or 0) > 300:
            continue
        config = next(h for h in server.board.hosts if h['name'] == owner['name'])
        if config.get('monitorOnly') or config.get('platform') == 'windows':
            continue
        for agent in ('codex', 'claude'):
            for row in (owner.get('data') or {}).get(agent, []):
                sid = row.get('id') or row.get('sessionId')
                if not sid:
                    continue
                source = {field: row.get(field) for field in ('home', 'cwd', 'kind', 'sessionId', 'title')}
                source.update(host=owner['name'], agent=agent, id=sid)
                pinned = (owner['name'], agent, row.get('home'), sid) in protected
                if pinned or row.get('phase') not in ('closed', 'done'):
                    protected.add((owner['name'], agent, row.get('home'), sid))
                    if any(r['key'] == key(source) and r['state'] not in ('deleted', 'uncertain') for r in status['records']):
                        seen.add(key(source))
                        candidates.append(source)
                if pinned or row.get('phase') not in ('closed', 'done'):
                    continue
                changed = row.get('updatedAt')
                if not isinstance(changed, (int, float)) or now - changed < status['policy']['idleDays'] * DAY:
                    continue
                seen.add(key(source))
                candidates.append(source)
    # A row can disappear from the native picker after archive; its stable identity remains.
    for record in status['records']:
        source = record['source']
        owner = server.board.state.get(source['host']) or {}
        if (record['key'] not in seen and record['state'] not in ('deleted', 'uncertain')
                and owner.get('ok') and now - (owner.get('fetchedAt') or 0) <= 300
                and (source['host'], source['agent'], source.get('home'), source['id']) not in protected):
            candidates.append(source)
    return candidates, protected


def history_rpc(server, source, args):
    from contextlib import ExitStack
    from history_native import DeleteRefused, _deletion_guard
    from transfer import WorkerError
    deleting = args['action'] == 'delete'
    # The board knows whether its own helper was invoked. Never turn failures after
    # that boundary into a retry, except for the helper's explicit pre-delete proof.
    with _deletion_guard(deleting) as attempt, ExitStack() as held:
        host = next((h for h in server.board.hosts if h['name'] == source['host']), None)
        if deleting:
            if host is None or host.get('monitorOnly') or host.get('platform') == 'windows':
                raise ValueError('지원하는 원본 기기가 아닙니다.')
            if not server.board.poll(host):
                raise ValueError('원본 기기를 다시 확인하지 못했습니다.')
        owner = server.board.state.get(source['host']) or {}
        if (host is None or host.get('monitorOnly') or host.get('platform') == 'windows'
                or not owner.get('ok') or time.time() - (owner.get('fetchedAt') or 0) > (30 if deleting else 300)):
            raise ValueError('기기의 현재 상태를 확인하지 못했습니다.')
        if deleting:
            pins = held.enter_context(server.session_pinned.protection())
            if any(s['host'] == source['host'] and s['agent'] == source['agent'] and s.get('home') == source.get('home')
                   and s['id'] in (args.get('family') or []) for s in pins):
                raise ValueError('고정한 원본이므로 삭제 요청을 보내지 않았습니다.')
            snapshot = server.board.snapshot()
            for owner in snapshot['hosts']:
                if owner['name'] != source['host']:
                    continue
                for row in (owner.get('data') or {}).get(source['agent'], []):
                    if ((row.get('id') or row.get('sessionId')) in (args.get('family') or [])
                            and row.get('home') == source.get('home')
                            and row.get('phase') not in ('closed', 'done')):
                        raise ValueError('사용 중인 세션입니다.')
        try:
            attempt['dispatched'] = True
            return server.workflow.transfers.rpc(host, 'session_history', args, timeout=50)
        except WorkerError as exc:
            if deleting and exc.stage == DeleteRefused.transfer_stage:
                raise DeleteRefused('원본 기기가 삭제 요청 전 상태 변경을 확인했습니다.') from None
            raise


# A snapshot field each display store adds; a body is kept only when every one read.
STORE_FIELDS = ("sessionLabels", "sessionSeen", "sessionTidied", "sessionRemoved", "sessionOpened", "retainedCatalog", "retainedUserCatalog",
                "favoriteCategories", "sessionOpeners", "sessionHandover",
                "sessionPinned", "quickReplyPreferences", "savedPrompts")


CLAUDE_TRANSCRIPT_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def board_display_source(row):
    agent = row.get("agent")
    source = {"host": row.get("host"), "agent": agent, "id": Board._listed_id(row, agent),
              "home": row.get("home") or (".claude" if agent == "claude" else None)}
    if agent == "claude" and row.get("sessionId"):
        source["sessionId"] = row["sessionId"]
    return source


def claude_display_conversation(source):
    transcript = source.get("sessionId") or source["id"]
    if (source["agent"] == "claude" and source["host"] and isinstance(source["home"], str)
            and isinstance(transcript, str)
            and CLAUDE_TRANSCRIPT_UUID.fullmatch(transcript)):
        return source["host"], source["home"], transcript
    return None


def board_recovery_identity(source):
    host, agent, home, identifier = (source[key] for key in ("host", "agent", "home", "id"))
    if (not isinstance(host, str) or not host or not isinstance(identifier, str) or not identifier
            or not isinstance(home, str) or not home or agent not in ("codex", "claude")
            or agent == "claude" and home != ".claude"):
        return None
    return host, agent, home, identifier


def board_listed_rows(snapshot, agents):
    first_by_conversation = {}
    for host in snapshot["hosts"]:
        for agent in agents:
            for index, row in enumerate((host.get("data") or {}).get(agent, [])):
                position = (host["name"], agent, index)
                source = board_display_source({**row, "host": host["name"], "agent": agent})
                conversation = claude_display_conversation(source)
                first = first_by_conversation.setdefault(conversation, position) if conversation else position
                yield position, row, source, first if first != position else None


def annotate_board_snapshot(snapshot, recoveries):
    """Add display decisions to the HTTP snapshot's own copy."""
    listed_by_identity, listed_by_conversation, representatives = {}, {}, {}
    for position, row, source, duplicate_of in board_listed_rows(snapshot, ("claude", "codex")):
        if duplicate_of is None:
            representatives[position] = row, source
        if source["agent"] == "claude":
            row["boardSource"] = source
            row["boardDuplicateOf"] = duplicate_of
            conversation = claude_display_conversation(source)
            if conversation:
                listed_by_conversation[conversation] = duplicate_of or position
        identity = board_recovery_identity(source)
        if identity:
            listed_by_identity.setdefault(identity, []).append((position, row, source, duplicate_of))

    missing = object()

    def same_place(row, listed, conversation, listed_source):
        return (row.get("cwd", missing) == listed.get("cwd", missing)
                or conversation and conversation == claude_display_conversation(listed_source))

    for row in recoveries:
        source = board_display_source(row)
        identity = board_recovery_identity(source)
        conversation = claude_display_conversation(source)
        matches = listed_by_identity.get(identity, [])
        position, action = None, "add"
        if matches:
            action = "hide"
            compatible = set()
            for listed_position, listed, listed_source, duplicate_of in matches:
                same_transcript = source.get("sessionId") == listed_source.get("sessionId")
                if ((same_transcript or not source.get("sessionId"))
                        and (not row.get("cwd") or same_place(row, listed, conversation, listed_source))):
                    compatible.add(duplicate_of or listed_position)
            if len(compatible) == 1:
                position = next(iter(compatible))
                representative, listed_source = representatives[position]
                if ((source["agent"] == "claude" or len(matches) == 1)
                        and source.get("sessionId") == listed_source.get("sessionId")
                        and same_place(row, representative, conversation, listed_source)):
                    action = "merge"
        if position is None and identity and conversation in listed_by_conversation:
            position, action = listed_by_conversation[conversation], "hide"
        row["boardRecovery"] = {"listedRow": position, "retainedAction": action}


def board_launcher_matches(source, native, row, listed):
    conversation = claude_display_conversation(source)
    if conversation and conversation == claude_display_conversation(listed):
        return True
    identity = board_recovery_identity(source)
    return (bool(identity) and identity == board_recovery_identity(listed)
            and (native.get("cwd") or None) == (row.get("cwd") or None)
            and source.get("sessionId") == listed.get("sessionId"))


def annotate_board_launchers(board, records, boot_id):
    launchers = []
    for index, record in enumerate(records):
        info = {**(record.get("metadata") or {}), **record}
        native = info.get("nativeSource")
        if (info.get("mode") == "new-session" and isinstance(native, dict)
                and native.get("agent") == "claude" and native.get("kind") == "interactive"):
            launchers.append((index, native, info.get("linkConfidence")))
    if not launchers:
        return records

    snapshot = board.snapshot()
    listed_by_host = {}
    for position, row, source, _ in board_listed_rows(snapshot, ("claude",)):
        if row.get("kind") == "interactive" and not row.get("recoverySource") and not row.get("nativeSource"):
            listed_by_host.setdefault(source["host"], []).append((position, row, source))
    result = list(records)
    for index, native, confidence in launchers:
        source = board_display_source(native)
        host = source["host"]
        rows = listed_by_host.get(host, ()) if confidence == "exact" and isinstance(host, str) else ()
        matches = [position for position, row, listed in rows if board_launcher_matches(source, native, row, listed)]
        result[index] = {**records[index], "boardLauncher": {
            "bootId": boot_id, "snapshotVersion": snapshot["version"],
            "listedRow": matches[0] if len(matches) == 1 else None,
        }}
    return result


WEB_SELECTOR_ID = re.compile(r"[0-9A-Za-z-]{8,64}")
WEB_CONVERSATION_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def web_source_of(row):
    """web/app.js sourceOf: the selector fields the card rules compare."""
    source = {"host": row.get("host"), "agent": row.get("agent"), "id": row.get("id")}
    if row.get("home"):
        source["home"] = row["home"]
    if row.get("agent") == "claude" and row.get("sessionId"):
        source["sessionId"] = row["sessionId"]
        if (not source["id"] and row.get("kind") == "interactive" and isinstance(row["sessionId"], str)
                and WEB_SELECTOR_ID.fullmatch(row["sessionId"])):
            source["id"] = row["sessionId"]
    return source


def web_chat_key(source):
    return (source.get("host"), source.get("agent"), source.get("home") or "", source.get("id"))


def web_recovery_identity(row):
    source = web_source_of(row)
    host, agent, home, identifier = source["host"], source["agent"], source.get("home"), source["id"]
    if (agent not in ("codex", "claude") or not isinstance(host, str) or not host
            or not isinstance(identifier, str) or not identifier
            or agent == "codex" and not home or agent == "claude" and home and home != ".claude"):
        return None
    return host, agent, home or ".claude", identifier


def web_same_recovery_source(a, b):
    key = web_recovery_identity(a)
    return (bool(key) and key == web_recovery_identity(b)
            and (a.get("agent") != "claude" or not a.get("sessionId") or a.get("sessionId") == b.get("sessionId")))


def web_same_claude_conversation(a, b):
    transcript = a.get("sessionId") or a.get("id")
    return (a.get("agent") == "claude" and b.get("agent") == "claude" and bool(a.get("host"))
            and a.get("host") == b.get("host") and (a.get("home") or ".claude") == (b.get("home") or ".claude")
            and isinstance(transcript, str) and bool(WEB_CONVERSATION_UUID.fullmatch(transcript))
            and transcript == (b.get("sessionId") or b.get("id")))


def web_terminal_estimated(info):
    return (info.get("linkConfidence") == "estimated"
            or info.get("mode") == "new-session" and bool(info.get("nativeSource")) and info.get("linkConfidence") != "exact")


def web_parsed_source_key(info):
    try:
        source = json.loads(info.get("sourceKey") or "null")
    except (TypeError, ValueError):
        return None
    return source if isinstance(source, dict) else None


def web_terminal_matches_detail(info, card):
    """web/app.js terminalMatchesDetail."""
    if web_terminal_estimated(info):
        return False
    source = info.get("nativeSource")
    if not source:
        source = web_parsed_source_key(info)
        if not source or not isinstance(source.get("cwd"), str) or not source["cwd"]:
            return False
    if not isinstance(source, dict):
        return False
    if web_same_claude_conversation(source, card):
        return True
    if (source.get("cwd") or None) != (card.get("cwd") or None):
        return False
    return (web_same_recovery_source(source, card)
            and (card.get("agent") != "claude" or not card.get("sessionId") or source.get("sessionId") == card.get("sessionId")))


def web_terminal_card_rank(info, card):
    """The order web/app.js terminalForSession prefers a live terminal for a card in:
    0 its proven runtime, 1 its runtime by selector only, 2 launched from it; None: not its terminal."""
    key = web_chat_key(web_source_of(card))
    native = info.get("nativeSource")
    if isinstance(native, dict) and native.get("host") and (
            web_chat_key(native) == key
            or native.get("kind") == "interactive" and web_terminal_matches_detail(info, card)):
        return 0 if web_terminal_matches_detail(info, card) else 1
    launched = web_parsed_source_key(info)
    if launched is not None and web_chat_key(launched) == key and not (isinstance(native, dict) and native.get("host")):
        return 2
    return None


TERMINAL_MARK_FIELDS = ("alive", "closed", "mode", "linkConfidence", "nativeSource", "sourceKey")
TERMINAL_MARK_CACHE = {}


def annotate_board_terminal_marks(board, records, boot_id):
    """Which listed cards show each live terminal as "터미널 열림" (web terminalForSession
    moved here, as the launcher decision was): a client of this snapshot version uses it."""
    alive = [index for index, record in enumerate(records)
             if isinstance(record, dict) and record.get("alive") is not False and not record.get("closed")]
    if not alive:
        return records
    infos = [{**(records[index].get("metadata") or {}), **records[index]} for index in alive]
    # Each page asks every second: while the board state and these terminals' fields are the same,
    # the last decision stands (no copy of the whole listing under the board lock).
    key = (id(board), getattr(board, "version", None), boot_id, json.dumps(
        [{field: info.get(field) for field in TERMINAL_MARK_FIELDS} for info in infos], sort_keys=True, default=str))
    cached = TERMINAL_MARK_CACHE.get("value")
    if cached and cached[0] == key:
        version, marks = cached[1]
    else:
        snapshot = board.snapshot()
        cards = [(position, {**row, "host": position[0], "agent": position[1]})
                 for position, row, _, duplicate_of in board_listed_rows(snapshot, ("claude", "codex"))
                 if not (position[1] == "claude" and duplicate_of is not None)]
        version = snapshot["version"]
        marks = [[[*position, rank] for position, card in cards
                  for rank in (web_terminal_card_rank(info, card),) if rank is not None] for info in infos]
        if key[1] is not None:
            TERMINAL_MARK_CACHE["value"] = (key, (version, marks))
    result = list(records)
    for index, rows in zip(alive, marks):
        result[index] = {**records[index], "boardTerminalMark": {
            "bootId": boot_id, "snapshotVersion": version, "listedRows": copy.deepcopy(rows)}}
    return result


class SnapshotResponses:
    """The /api/snapshot body, kept while nothing it is made of changed: each open page asks
    every few seconds, and a body was a copy of every host's list per store, six store reads
    and a serialization.

    A body depends on, and is kept under (key):
    - the board's published host state: Board.version (every change of it goes through
      Board.changed, which counts a version only when the state differs), which also covers
      `interval` and `version` in the body;
    - each display store and the shared preferences: their file and lock file (state_key; a
      write is a new file, so one by this process or another is seen);
    - this server process's bootId;
    - the state folder still being safe to read (checked on every answer, not kept).
    `serverTime` is stamped on each answer, never kept. A body in which any store could not
    be read is not kept, so it is read again until it reads."""
    def __init__(self):
        self.lock = threading.Lock()
        self.key = self.rest = self.packed = None
        self.build = (None, threading.Lock())

    @staticmethod
    def key_of(server):
        """The key of what a body would be now, or None when the state folder is not safe."""
        from session_labels import _lstat_key

        try:
            settings.safe_path(server.session_labels.directory, directory=True, private=True, allow_missing=True)
        except ValueError:
            return None
        recovery = getattr(getattr(server, "workflow", None), "recoveries", None)
        recovery_key = (recovery.state_key(), _lstat_key(server.session_labels.directory / "bot-owners.json")) if recovery is not None else None
        recovery_key = recovery_key, getattr(getattr(server, "session_auto_closed", None), "state_key", tuple)()
        return (server.board.version, getattr(server.board, 'observation_revision', 0), server.boot_id, recovery_key) + tuple(store.state_key() for store in display_stores(server))

    def body(self, handler, gzip_ok):
        """(JSON body, its gzip when the client takes it, else None): the bytes
        send_json(200, handler.snapshot()) sends. The caller has linked new sessions."""
        # Taken before the body is made: a change meanwhile only makes the next answer a new body.
        key = self.key_of(handler.server)
        if key is None:
            return self._body(handler, gzip_ok, None)
        # Only peers reading the same revision wait for serialization and gzip.
        # Never wait under the cache lock or reuse a key after a state change.
        with self.lock:
            if self.build[0] != key:
                self.build = (key, threading.Lock())
            guard = self.build[1]
        with guard:
            return self._body(handler, gzip_ok, self.key_of(handler.server))

    def _body(self, handler, gzip_ok, key):
        with self.lock:
            rest = self.rest if key is not None and key == self.key else None
            packed = self.packed
        if rest is not None:
            now = int(time.time())
            body = b'{"serverTime": %d, ' % now + rest
        else:
            snapshot = handler.decorated_snapshot()
            body = json.dumps(snapshot, ensure_ascii=False).encode()
            now = snapshot.get("serverTime")
            head = b'{"serverTime": %d, ' % now if type(now) is int else None
            if (key is not None and head is not None and body.startswith(head)
                    and all(snapshot.get(field, {}).get("ok") is True for field in STORE_FIELDS)):
                with self.lock:
                    self.key, self.rest, self.packed = key, body[len(head):], None
        if not gzip_ok or len(body) < GZIP_MIN:
            return body, None
        if packed is not None and packed[:2] == (key, now) and key is not None:
            return body, packed[2]
        compressed = gzip.compress(body, compresslevel=1, mtime=0)
        with self.lock:
            if key is not None and key == self.key:
                # Several pages asking within the same second share one compression.
                self.packed = (key, now, compressed)
        return body, compressed


class Handler(BaseHTTPRequestHandler):
    # A stalled HTTP client must eventually return its accepted socket to the server.
    timeout = 30
    server_version = BRAND["serverVersion"]
    responded = False

    # ---------- plumbing ----------
    def send_response(self, code, message=None):
        self.responded = True
        super().send_response(code, message)

    def guarded(self, route):
        """An unexpected error becomes one generic JSON 500 without details.

        It never claims a dispatch state: a chat send may already have started.
        """
        self.responded = False
        try:
            route()
        except RequestBodyDisconnected:
            self.disconnected("request")
        except CLIENT_GONE as exc:
            if self.responded:
                self.disconnected("response")
            else:
                log_failure(f"{self.command} {urlparse(self.path).path} 처리", exc)
                self.close_connection = True
        except Exception as exc:
            log_failure(f"{self.command} {urlparse(self.path).path} 처리", exc)
            if self.responded:
                self.close_connection = True
                return
            try:
                self.send_json(500, {"error": INTERNAL_ERROR})
            except OSError:
                self.close_connection = True

    def disconnected(self, phase):
        self.close_connection = True
        path = urlparse(self.path).path
        if path in ("/api/chat/send", "/api/chat/state"):
            sys.stderr.write(f"{self.log_date_time_string()} {self.command} {path} disconnected {phase}\n")

    def note_chat_refusal(self, code, data):
        """Why a chat read/send was refused: 11/26 a run of /api/chat/state 409s left only
        the status, so the cause could not be found afterwards."""
        path = urlparse(getattr(self, "path", "") or "").path
        if path not in ("/api/chat/send", "/api/chat/state"):
            return
        from launch import scrub_text
        exc = sys.exc_info()[1]
        reason = " ".join(scrub_text(str(data.get("error") or "")).split())[:160]
        sys.stderr.write("%s %s %s refused %s code=%s type=%s reason=%s\n" % (
            self.log_date_time_string(), self.command, path, code, data.get("code") or "-",
            type(exc).__name__ if exc is not None else "-", reason or "-"))

    def parse_request(self):
        self.started = time.monotonic()
        return super().parse_request()

    def log_request(self, code="-", size="-"):
        # The path, the status and the time to the answer; never the query string, which
        # may carry a one-time login code.
        took = int((time.monotonic() - getattr(self, "started", time.monotonic())) * 1000)
        sys.stderr.write("%s %s %s %s %dms\n" % (self.log_date_time_string(), getattr(self, "command", None) or "-",
                                                 urlparse(getattr(self, "path", "") or "").path,
                                                 getattr(code, "value", code), took))

    def log_message(self, fmt, *args):
        # Log the path only; query strings may carry a one-time login code.
        sys.stderr.write("%s %s %s\n" % (self.log_date_time_string(), self.command, urlparse(self.path).path))

    def accepts_gzip(self):
        return accepts_gzip(self.headers.get("Accept-Encoding") if self.headers else None)

    def send_body(self, code, body, content_type, extra=None, compress=False):
        headers = {**SECURITY_HEADERS, **(extra or {})}
        if compress:
            headers["Vary"] = "Accept-Encoding"
            if len(body) >= GZIP_MIN and self.accepts_gzip():
                body = gzip.compress(body, compresslevel=6, mtime=0)
                headers["Content-Encoding"] = "gzip"
        try:
            self.send_response(code)
            for key, value in headers.items():
                self.send_header(key, value)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except OSError as exc:
            if isinstance(exc, CLIENT_GONE) or exc.errno in SOCKET_DISCONNECTED:
                self.disconnected("response")
                return
            raise

    def send_terminal_events(self, terminal_id, after, wait, epoch, fresh):
        media = "application/vnd.hadeon.terminal.v1+octet-stream"
        binary = self.headers.get("Accept", "").strip().lower() == media
        options = {"epoch": epoch, "fresh": fresh}
        if binary:
            options["binary"] = True
        result = self.server.terminals.read(terminal_id, after, wait, **options)
        if not binary:
            return self.send_json(200, result)
        fields = ("after", "epoch", "cols", "rows", "alive", "reset", "redrawn", "bracketedPaste")
        meta = json.dumps({k: result[k] for k in fields if k in result}, separators=(",", ":")).encode()
        body = len(meta).to_bytes(4, "big") + meta + result["data"]
        return self.send_body(200, body, media, {"Cache-Control": "no-store", "Vary": "Accept"})

    def send_json(self, code, data, extra=None):
        if code >= 400 and isinstance(data, dict):
            self.note_chat_refusal(code, data)
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_body(code, body, "application/json; charset=utf-8", {"Cache-Control": "no-store", **(extra or {})},
                       compress=True)

    def send_holicii(self, operation, data=None, query=None, agent="holicii"):
        """홀릭이·뷰링이 중계: 업스트림 4xx는 그 상태·코드 그대로, 연결 실패는 503(holicii_bridge). 입력 검사 실패는 바깥에서 400."""
        from holicii_bridge import HoliciiError
        try:
            result = getattr(self.server, agent).call(operation, data, query)
        except HoliciiError as exc:
            return self.send_json(exc.status, exc.payload)
        return self.send_json(200, scrub_payload(result))

    def upload_beuring(self):
        from holicii_bridge import MAX_UPLOAD_BYTES, MAX_UPLOAD_NAME, REQUEST_ID, UPLOAD_TIMEOUT
        # 거절한 업로드의 본문을 다음 요청으로 읽지 않는다.
        self.close_connection = True
        if not self.authorized():
            return self.send_json(401, {"error": "로그인이 필요합니다."})
        if not hmac.compare_digest(self.headers.get("X-CSRF-Token", "").encode(), self.server.csrf.encode()):
            return self.send_json(403, {"error": "보안 연결을 갱신한 뒤 다시 시도해 주세요.", "code": "csrf_expired"})
        lengths = self.headers.get_all("Content-Length") or []
        if self.headers.get_all("Transfer-Encoding") or len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,12}", lengths[0]):
            return self.send_json(400, {"error": "파일 전송 크기를 확인해 주세요."})
        length = int(lengths[0])
        if length > MAX_UPLOAD_BYTES:
            return self.send_json(413, {"error": "BODY_TOO_LARGE"})
        types = self.headers.get_all("Content-Type") or []
        if len(types) != 1 or types[0].strip().lower() != "application/octet-stream":
            return self.send_json(415, {"error": "파일 전송 형식을 확인해 주세요."})
        names = self.headers.get_all("X-File-Name") or []
        ids = self.headers.get_all("X-Upload-Id") or []
        if len(names) != 1 or not names[0].isascii() or re.search(r"%(?![0-9a-fA-F]{2})", names[0]):
            return self.send_json(400, {"error": "파일 이름을 확인해 주세요."})
        try:
            name = unquote(names[0], errors="strict")
        except UnicodeDecodeError:
            name = ""
        if not 0 < len(name) <= MAX_UPLOAD_NAME:
            return self.send_json(400, {"error": "파일 이름을 확인해 주세요."})
        if len(ids) != 1 or not REQUEST_ID.fullmatch(ids[0]):
            return self.send_json(400, {"error": "업로드 ID를 확인해 주세요."})
        if not self.server.beuring_upload_gate.acquire(blocking=False):
            return self.send_json(503, {"error": "다른 파일을 올리고 있어요. 잠시 뒤 다시 시도해 주세요."})
        try:
            self.connection.settimeout(UPLOAD_TIMEOUT)
            try:
                body = self.rfile.read(length)
            except OSError:
                body = None
            if body is None or len(body) != length:
                return self.send_json(400, {"error": "파일을 끝까지 받지 못했어요."})
            return self.send_holicii("upload", body, {"X-File-Name": names[0], "X-Upload-Id": ids[0]}, agent="beuring")
        except ValueError as exc:
            return self.send_json(400, {"error": str(exc)})
        finally:
            self.server.beuring_upload_gate.release()

    def send_not_modified(self, extra):
        try:
            self.send_response(304)
            for key, value in {**SECURITY_HEADERS, **extra}.items():
                self.send_header(key, value)
            self.end_headers()
        except OSError as exc:
            if isinstance(exc, CLIENT_GONE) or exc.errno in SOCKET_DISCONNECTED:
                self.disconnected("response")
                return
            raise

    def tailscale_authorized(self):
        """Trust identity headers only from the opted-in loopback HTTPS Serve route.

        The local Serve process and other processes of this OS user are trusted.
        Serve replaces client-supplied Tailscale identity headers before proxying.
        """
        expected = self.server.tailscale_user
        if expected is None:
            return False
        for name in ("Host", "X-Forwarded-Proto", "Tailscale-User-Login"):
            if len(self.headers.get_all(name, [])) != 1:
                return False
        try:
            local = ipaddress.ip_address(self.client_address[0]).is_loopback
            hostname = urlparse("//" + self.headers["Host"]).hostname or ""
        except ValueError:
            return False
        return (local and hostname.endswith(".ts.net")
                and self.headers["X-Forwarded-Proto"] == "https"
                and hmac.compare_digest(self.headers["Tailscale-User-Login"].encode(), expected.encode()))

    def authorized(self):
        if self.tailscale_authorized():
            return True
        jar = cookies.SimpleCookie()
        try:
            jar.load(self.headers.get("Cookie") or "")
        except cookies.CookieError:
            return False
        name = self.server.cookie_name
        given = jar[name].value if name in jar else ""
        header = self.headers.get("Authorization") or ""
        if header.startswith("Bearer "):
            return hmac.compare_digest(header[7:].encode(), self.server.token.encode())
        with self.server.auth_lock:
            return self.server.sessions.get(given, 0) > time.time()

    def session_cookie(self, clear=False):
        secure = "; Secure" if self.headers.get("X-Forwarded-Proto") == "https" else ""
        value = "" if clear else secrets.token_urlsafe(32)
        if not clear:
            with self.server.auth_lock:
                now = time.time()
                self.server.sessions = {k: v for k, v in self.server.sessions.items() if v > now}
                if len(self.server.sessions) >= 64:
                    self.server.sessions.pop(next(iter(self.server.sessions)))
                self.server.sessions[value] = now + 86400
        return f"{self.server.cookie_name}={value}; HttpOnly; SameSite=Strict; Path=/; Max-Age={0 if clear else 86400}{secure}"

    def origin_allowed(self):
        origin = self.headers.get("Origin")
        if not origin:
            return self.headers.get("Sec-Fetch-Site") not in ("cross-site", "same-site")
        parsed = urlparse(origin)
        return parsed.scheme in ("http", "https") and parsed.netloc == self.headers.get("Host")

    DISCARD_LIMIT = 1024 * 1024

    def discard_body(self, length):
        """Read a refused body that is not huge before answering, then close: a socket closed
        with the body unread resets the connection, and the client sees that instead of the
        answer. A larger one, or one that stalls, only closes."""
        self.close_connection = True
        if not 0 < length <= self.DISCARD_LIMIT:
            return
        previous = self.connection.gettimeout()
        try:
            self.connection.settimeout(5)
            while length > 0:
                chunk = self.rfile.read(min(length, 65536))
                if not chunk:
                    break
                length -= len(chunk)
        except OSError:
            pass
        finally:
            try:
                self.connection.settimeout(previous)
            except OSError:
                pass

    def json_body(self):
        if self.headers.get_content_type() != "application/json":
            raise ValueError("JSON 요청만 사용할 수 있습니다.")
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ValueError("요청 크기가 올바르지 않습니다.") from None
        limit = 524288 if getattr(self, "path", "") == "/api/dictation/chunk" else 65536
        if not 0 < length <= limit:
            self.discard_body(length)
            raise ValueError("요청이 비었거나 너무 큽니다.")
        try:
            body = self.rfile.read(length)
        except OSError as exc:
            if isinstance(exc, CLIENT_GONE) or exc.errno in SOCKET_DISCONNECTED:
                raise RequestBodyDisconnected("request body disconnected") from exc
            raise
        if len(body) != length:
            raise RequestBodyDisconnected("incomplete request body")
        try:
            data = json.loads(body)
        except (ValueError, UnicodeError):
            raise ValueError("요청 형식이 올바르지 않습니다.") from None
        if not isinstance(data, dict):
            raise ValueError("객체 형식의 요청이 필요합니다.")
        return data

    # ---------- routes ----------
    def observe_work(self, source, conversation):
        # No work list on this board (it answers 410): nothing reads what would be observed,
        # and each read would rewrite the whole work file.
        if not getattr(self.server, "work_list", True):
            return
        if not isinstance(source, dict) or not all(source.get(k) for k in ("host", "agent", "id")):
            return
        try:
            self.server.work.observe(source, conversation)
        except (GoalError, OSError, ValueError):
            # Optional organization cannot turn a successful conversation read into a failure.
            self.server.work.health = {"state": "limited", "message": "작업 요약의 최신 내용을 저장하지 못했습니다."}

    def session_control(self, path, data):
        self.control_dispatched = False
        ref = data.get("source")
        cleanup_only = data.get("cleanupOnly", False)
        if type(cleanup_only) is not bool or (cleanup_only and (path != "/api/session/action" or data.get("action") != "terminate")):
            raise ValueError("종료 후 정리 요청을 확인해 주세요.")
        if cleanup_only and (not isinstance(data.get("requestId"), str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,100}", data["requestId"])):
            raise ValueError("종료 요청 식별자를 확인해 주세요.")
        if cleanup_only:
            # An archived native row may already have left the bounded list. Only
            # a server-kept locator and its native receipt authorize later cleanup.
            record = self.server.workflow.recoveries.get(ref)
            job = self.server.termination_jobs.get(data.get("requestId"))
            if job:
                if any(ref.get(k) is not None and job["source"].get(k) != ref[k]
                       for k in ("host", "agent", "id", "home", "cwd", "sessionId")):
                    raise ValueError("기존 종료 요청의 대상과 다릅니다.")
                source = dict(job["source"])
            elif record:
                source = dict(record["source"])
            else:
                source = self.server.board.source(ref)
            source["online"] = self.server.board.state.get(source["host"], {}).get("ok") is True
        else:
            source = self.server.board.source(ref)
        source["agent"] = ref.get("agent")
        source["home"] = source.get("home") or (".codex" if source["agent"] == "codex" else ".claude")
        if path == "/api/session/archive":
            archived = data.get("archived", True)
            if type(archived) is not bool:
                raise ValueError("보관 여부를 확인해 주세요.")
            return self.server.work.archive_session(source, archived)
        self.server.workflow.ensure_direct_session(source)
        if path == "/api/session/preview":
            pending = self.server.termination_jobs.pending(source)
            if pending:
                return {"termination": self.server.termination_jobs.view(pending), "capabilities": {}}
        if not source.get("online") and not cleanup_only:
            raise RuntimeError("기기에 연결할 수 없습니다. 마지막 실행 상태를 유지합니다.")
        host = next(h for h in self.server.board.hosts if h["name"] == source["host"])
        selector = {key: source.get(key) for key in ("agent", "id", "home", "cwd", "kind", "sessionId", "phase")}
        args = {"source": selector}
        action = path == "/api/session/action"
        if action:
            if (data.get("action") not in ("interrupt", "terminate")
                    or not isinstance(data.get("requestId"), str)
                    or not re.fullmatch(r"[A-Za-z0-9_-]{8,100}", data["requestId"])
                    or (not cleanup_only and (not isinstance(data.get("targetProof"), str) or len(data["targetProof"]) > 4096
                    or not re.fullmatch(r"[A-Za-z0-9_-]+\.[a-f0-9]{64}", data["targetProof"])))):
                raise ValueError("실행 대상과 요청 정보를 다시 확인해 주세요.")
            args.update({key: data[key] for key in ("action", "requestId")})
            if cleanup_only:
                args["receiptOnly"] = True
            else:
                args["targetProof"] = data["targetProof"]
                if data["action"] == "terminate":
                    # Persist the trusted locator BEFORE native dispatch, so a
                    # lost response/restart can still look up that receipt safely.
                    native = self.server.workflow.native_of(source)
                    if source["agent"] == "codex":
                        native.pop("kind", None)
                    self.server.workflow.recoveries.remember(native)
                    args["cleanupTerminals"] = []
                    for row in self.server.terminals.list():
                        info = {**(row.get("metadata") or {}), **row}
                        if (info.get("host") == source["host"] and
                                (not info.get("closed") or info.get("holdName")) and
                                self.server.workflow.same_native(info.get("nativeSource"), source)):
                            args["cleanupTerminals"].append(info["id"])
        if action and data["action"] == "terminate":
            stamps = {}
            if not cleanup_only:
                for row in self.server.terminals.list():
                    info = {**(row.get("metadata") or {}), **row}
                    if info["id"] in args.get("cleanupTerminals", []):
                        stamps[info["id"]] = terminal_stamp(info)
            stored_source = {key: source.get(key) for key in ("host", "agent", "home", "id", "cwd", "kind", "sessionId", "phase")}
            self.control_dispatched = True  # From the durable claim onward an error is uncertain.
            return self.server.termination_jobs.submit(stored_source, data["requestId"], stamps,
                                                       initial=None if cleanup_only else args)
        try:
            self.control_dispatched = action
            result = self.server.workflow.transfers.rpc(host, "control_execute" if action else "control_preview",
                                                       args, timeout=12 if action else 8)
        except (RuntimeError, OSError):
            raise RuntimeError("세션 제어 결과를 확인하지 못했습니다. 현재 실행 상태를 확인해 주세요. 요청은 자동으로 다시 보내지 않습니다.") from None
        if not isinstance(result, dict) or (action and type(result.get("confirmed")) is not bool):
            raise RuntimeError("세션 제어 결과를 확인하지 못했습니다. 요청은 자동으로 다시 보내지 않습니다.")
        if action and result.get("confirmed"):
            self.server.chat._forget_state(source)
            self.server.board.request_refresh(host["name"], force=False)
        return result

    def session_seen(self, data):
        """A listed session was looked at as of its update time: every device then shows it read."""
        if not isinstance(data, dict) or set(data) != {'source', 'updatedAt'} or type(data['updatedAt']) is not int:
            raise ValueError('읽은 세션과 시점을 확인해 주세요.')
        source = self.readable_source(data['source'])
        # Never ahead of the exact source: a later change stays unread.
        at = min(data['updatedAt'], int(source.get('updatedAt') or 0))
        result, changed = self.server.session_seen.mark(source, at)
        if changed:
            self.server.board.changed(force=True)
        return result

    def session_tidy(self, data):
        """목록에서 정리 (tidied: true) or 목록에 다시 표시 (false); the session itself is untouched."""
        if not isinstance(data, dict) or set(data) != {'source', 'tidied'} or type(data['tidied']) is not bool:
            raise ValueError('정리할 세션과 동작을 확인해 주세요.')
        source = self.readable_source(data['source'])
        if data['tidied']:
            result, changed = self.server.session_tidied.mark(source, int(time.time()))
        else:
            changed = self.server.session_tidied.unmark(source)
            result = {'seenAt': None}
        if changed:
            self.server.board.changed(force=True)
        return {'tidiedAt': result['seenAt']}

    def session_remove(self, data):
        """목록에서 지우기 (removed: true) or 목록에 다시 표시 (false); the session itself is untouched."""
        if not isinstance(data, dict) or set(data) != {'source', 'removed'} or type(data['removed']) is not bool:
            raise ValueError('지울 세션과 동작을 확인해 주세요.')
        source = self.readable_source(data['source'])
        if data['removed']:
            result, changed = self.server.session_removed.mark(source, int(time.time()))
        else:
            changed = self.server.session_removed.unmark(source)
            result = {'seenAt': None}
        if changed:
            self.server.board.changed(force=True)
        # The snapshot version that carries this (a screen keeps its own choice until then).
        return {'removedAt': result['seenAt'], 'version': self.server.board.version}

    def session_opened(self, data):
        """A listed session's conversation was opened now: the list orders older sessions by
        it. Not announced (the opening screen already knows): other devices see it with their
        next snapshot, rather than every device reading one again for each opening."""
        if not isinstance(data, dict) or set(data) != {'source'}:
            raise ValueError('연 세션을 확인해 주세요.')
        source = self.readable_source(data['source'])
        at = int(time.time())
        result, _changed = self.server.session_opened.mark(source, at)
        try:
            store = self.server.workflow.recoveries
            if store.get(source) is not None:
                store.remember({**source, 'openedAt': at})
        except (ValueError, RuntimeError, OSError):
            pass  # Optional recovery metadata cannot undo a successful display mark.
        return {'openedAt': result['seenAt']}

    def session_pin(self, data):
        if not isinstance(data, dict) or set(data) != {'source', 'pinned'} or type(data['pinned']) is not bool:
            raise ValueError('상단에 고정할 세션과 동작을 확인해 주세요.')
        source = self.listed_source(data['source'])
        if data['pinned']:
            result, changed = self.server.session_pinned.mark(source, int(time.time()))
        else:
            changed = self.server.session_pinned.unmark(source)
            result = {'seenAt': None}
        if changed:
            self.server.board.changed(force=True)
        return {'pinnedAt': result['seenAt'], 'version': self.server.board.version}

    def tidy_after_close(self, native, ended=True):
        """Only confirmed execution termination tidies a card; closing a view does not."""
        if not ended or not isinstance(native, dict):
            return
        try:
            source = self.listed_source({key: native.get(key) for key in ('host', 'agent', 'id', 'home', 'kind', 'sessionId')
                                         if native.get(key) is not None})
            _result, changed = self.server.session_tidied.mark(source, int(time.time()))
        except (GoalError, ValueError, KeyError, RuntimeError, OSError):
            return
        if changed:
            self.server.board.changed(force=True)

    def session_label(self, data):
        if set(data) != {'source', 'title'}:
            raise ValueError('세션과 보드 표시 제목을 확인해 주세요.')
        source = self.listed_source(data['source'])
        self.server.workflow.ensure_direct_session(source)
        result = self.server.session_labels.set(source, data['title'])
        self.server.board.changed(force=True)
        return result

    def session_opener(self, data):
        """A program that opened this session for the user names itself (None forgets it)."""
        if set(data) != {'source', 'name'}:
            raise ValueError('세션과 연 프로그램 이름을 확인해 주세요.')
        result = self.server.session_openers.set(self.listed_source(data['source']), data['name'])
        self.server.board.changed(force=True)
        return result

    def session_handover(self, data):
        """Another session carries this one on: end its own window (action "release"), or name the
        session that does (action "link", with its target)."""
        import session_handover
        action = data.get('action')
        if (action not in ('release', 'link') or set(data) != {'source', 'action'} | ({'target'} if action == 'link' else set())):
            raise ValueError('이어서 할 세션과 동작을 확인해 주세요.')
        source = self.readable_source(data['source'])
        self.server.workflow.ensure_direct_session(source)
        if action == 'release':
            return session_handover.release(self.server, source)
        result = self.server.session_handover.link(source, self.listed_source(data['target']))
        self.server.board.changed(force=True)
        return {'handedTo': result['target'], 'at': result['at']}

    def listed_source(self, given):
        """The one listed row a browser's session reference names (a Claude conversation by
        its sessionId when it has no worker id), refusing a changed or ambiguous one."""
        if isinstance(given, dict) and given.get('agent') == 'codex' and not given.get('home'):
            raise ValueError('Codex 세션의 계정 홈을 확인해 주세요.')
        ref = label_reference(given)
        session_id = (given.get('sessionId') or None) if ref['agent'] == 'claude' else None
        selector = {**ref, 'sessionId': session_id} if session_id else ref
        board = self.server.board
        with board.lock:
            board.source(selector)  # Validate the registered host and listed native selector.
            host = board.state[ref['host']]
            matches = []
            for row in (host.get('data') or {}).get(ref['agent'], []):
                if session_id and row.get('sessionId') != session_id:
                    continue
                candidate = {**copy.deepcopy(row), 'host': ref['host'], 'agent': ref['agent']}
                try:
                    if label_reference(candidate) == ref:
                        matches.append(candidate)
                except GoalError:
                    continue
            if len(matches) != 1:
                raise ValueError('세션의 계정 홈 또는 중복 식별자를 확인해 주세요. 목록에서 다시 선택해 주세요.')
            source = {**matches[0], **ref, 'hostLabel': host['label'], 'online': host['ok'], 'fetchedAt': host['fetchedAt']}
            if ref['agent'] == 'claude' and session_id != (source.get('sessionId') or None):
                raise ValueError('Claude 세션의 대화 식별자가 바뀌었습니다. 목록에서 다시 선택해 주세요.')
        return source

    def readable_source(self, given):
        """Display marks may name an exact, eligible locator outside the collected list."""
        try:
            return self.listed_source(given)
        except ValueError as original:
            if not isinstance(given, dict):
                raise
            held = self.server.acp_chat.listed(given)
            if held is not None:
                return held
            ref = label_reference(given)
            if ref["agent"] == "claude" and given.get("sessionId"):
                ref["sessionId"] = given["sessionId"]
            record = self.server.workflow.recoveries.get(ref)
            if record is None or record["provenance"]["closure"] in ("explicit_termination", "legacy_user_close"):
                raise original
            return {**record["source"], **{key: record[key] for key in ("title", "updatedAt", "openedAt") if key in record}}

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        self.guarded(self.route_get)

    def do_POST(self):
        self.guarded(self.route_post)

    def route_get(self):
        if not host_allowed(self.headers.get("Host")):
            return self.send_body(421, b"misdirected", "text/plain; charset=utf-8")
        url = urlparse(self.path)
        if url.path == "/login":
            return self.login_once(parse_qs(url.query).get("once", [""])[0])
        if url.path.startswith("/api/"):
            if not self.authorized():
                return self.send_json(401, {"error": "로그인이 필요합니다."})
            query = {k: v[0] for k, v in parse_qs(url.query).items()}
            if url.path == "/api/events":
                return self.stream_events(query)
            if url.path.startswith("/api/acp-chat/"):
                return self.server.acp_chat.get(self, url.path, query)
            try:
                if url.path == "/api/goals":
                    return self.send_json(200, self.server.goals.snapshot())
                if url.path == "/api/preferences":
                    preferences = self.server.preferences.snapshot()
                    if getattr(self.server, "air15_dictation", False):
                        preferences = {**preferences, "air15Dictation": True}
                    return self.send_json(200, preferences)
                if url.path == "/api/prompts":
                    return self.send_json(200, self.server.prompts.snapshot())
                if url.path == "/api/session-history":
                    return self.send_json(200, self.server.session_history.status())
                if url.path == "/api/session-history/conversation":
                    return self.send_json(200, self.server.session_history.conversation(query.get('key'), query.get('offset', 0)))
                if url.path in ("/api/history/message", "/api/history/search"):
                    if not self.server.history_gate.acquire(blocking=False):
                        return self.send_json(429, {"error": "기록을 읽고 있습니다. 잠시 뒤 다시 시도해 주세요."})
                    try:
                        result = self.history_message(query) if url.path.endswith('/message') else self.history_search(query)
                        return self.send_json(200, result)
                    finally:
                        self.server.history_gate.release()
                if url.path == "/api/history/questions":
                    if not self.server.questions_gate.acquire(blocking=False):
                        return self.send_json(429, {"error": "질문 목록을 읽고 있습니다. 잠시 뒤 다시 시도해 주세요."})
                    try:
                        return self.send_json(200, self.history_questions(query))
                    finally:
                        self.server.questions_gate.release()
                if url.path == "/api/work":
                    if not getattr(self.server, "work_list", True):
                        # Only a screen from before the work tab was retired asks for this: it is
                        # told to reload instead of being sent the list (and the store read for it).
                        return self.send_json(410, {"error": "작업 탭은 없어졌습니다. 화면을 새로고침해 주세요.", "code": "retired"})
                    return self.send_json(200, self.server.work.snapshot())
                if url.path == "/api/bot-requests":
                    return self.send_json(200, scrub_payload(self.server.bot_requests.snapshot()))
                if url.path == "/api/woni":
                    if query.get("availability") == "1":
                        return self.send_json(200, {"enabled": self.server.woni.host() is not None})
                    return self.send_json(200, scrub_payload(self.server.woni.call()))
                if url.path in ("/api/woni/activity", "/api/woni/chat", "/api/woni/worker-result", "/api/woni/tasks",
                                "/api/woni/notes", "/api/woni/note", "/api/woni/transcript",
                                "/api/woni/chats", "/api/woni/chat-search", "/api/woni/streams",
                                "/api/woni/progress", "/api/woni/judgment-queue"):
                    operation = url.path.rsplit("/", 1)[-1]
                    result = scrub_payload(self.server.woni.call(operation=operation, query=query))
                    if operation in ("chat-search", "streams") and isinstance(result, dict):
                        # A found question and a stream's last question are excerpts of chat text, scrubbed like it.
                        from launch import scrub_text
                        for row in result.get("items") or []:
                            for key in ("question", "lastText"):
                                if isinstance(row, dict) and isinstance(row.get(key), str):
                                    row[key] = scrub_text(row[key])
                    return self.send_json(200, result)
                if url.path == "/api/holicii":
                    if query.get("availability") == "1":
                        return self.send_json(200, {"enabled": self.server.holicii.enabled()})
                    return self.send_holicii("chats", query=query)
                if url.path == "/api/holicii/chat":
                    return self.send_holicii("chat", query=query)
                # 뷰링이(BEAULINK PC 앱 프로세스, 라이언 2026-12-02): 홀릭이와 같은 계약에 PC 연결 확인(health)만 더한다.
                if url.path == "/api/beuring":
                    if query.get("availability") == "1":
                        # 라이언원은 이 한 번의 조회로 PC 연결(reachable)과 화면 상태(screen)까지 읽는다.
                        # PC가 꺼져 있어도 200이다(설정은 있고 연결만 안 된 것: "PC 연결 안 됨" 배너).
                        body = {"enabled": self.server.beuring.enabled()}
                        if body["enabled"]:
                            try:
                                health = self.server.beuring.call("health", None, {})
                                body.update(reachable=True, screen=health.get("screen", "unavailable"))
                            except Exception:
                                body["reachable"] = False
                        return self.send_json(200, body)
                    return self.send_holicii("chats", query=query, agent="beuring")
                if url.path == "/api/beuring/chat":
                    return self.send_holicii("chat", query=query, agent="beuring")
                if url.path == "/api/beuring/file":
                    # 답에 실린 결과 파일의 본문(글로 볼 수 있는 것만). 뷰링이 전용이다.
                    return self.send_holicii("file", query=query, agent="beuring")
                if url.path == "/api/beuring/health":
                    return self.send_holicii("health", query=query, agent="beuring")
                if url.path == "/api/bot-requests/conversation":
                    # A listed request's conversation, watch-only: a bounded read-only read,
                    # at most two at once. Nothing is sent to, or resumed in, the bot.
                    if not self.server.bot_conversation_gate.acquire(blocking=False):
                        return self.send_json(429, {"error": "봇 대화를 읽고 있습니다. 잠시 뒤 다시 시도해 주세요."})
                    try:
                        result = self.server.bot_requests.conversation(query.get("source"), query.get("request"),
                                                                       read_native=self.bot_native_messages)
                    finally:
                        self.server.bot_conversation_gate.release()
                    return self.send_json(200, scrub_payload(result))
                if url.path == "/api/push":
                    return self.send_json(200, self.server.push.status(query.get("id")))
                if url.path == "/api/push/pending":
                    # Only this board's service worker reads (and so clears) a device's queue:
                    # a cross-site request cannot add this header without a preflight.
                    if self.headers.get("X-Board-Push") != "1":
                        return self.send_json(403, {"error": "이 보드의 알림에서만 읽을 수 있습니다."})
                    if self.command != "GET":
                        # HEAD runs this route too; it would clear the queue without a body to show.
                        return self.send_json(405, {"error": "알림 내용은 GET으로만 읽을 수 있습니다."})
                    if query.get("v") not in (None, "2"):
                        raise ValueError("알림 읽기 버전이 올바르지 않습니다.")
                    retain = query.get("v") == "2"
                    result = self.server.push.pending_for(query.get("id"), retain=retain)
                    return self.send_json(200, {**result, **({"csrfToken": self.server.csrf} if retain else {})})
                goal_match = re.fullmatch(r"/api/goals/([a-f0-9]{32})", url.path)
                if goal_match:
                    return self.send_json(200, self.server.goals.get(goal_match[1]))
                if url.path == "/api/snapshot":
                    if query.get("refresh") == "1":
                        self.server.board.request_refresh(query.get('host'))
                    return self.send_snapshot()
                if url.path == "/api/session/retained":
                    from session_recovery import RecoveryError
                    try:
                        display_version = self.retained_display_version()
                        rows, next_cursor = self.find_retained(query["q"], query.get("after")) if "q" in query \
                            else self.recovery_sessions(query.get("after"))
                    except RecoveryError as exc:
                        return self.send_json(exc.status, exc.payload)
                    return self.send_json(200, {"sessions": rows, "nextCursor": next_cursor,
                                                "displayVersion": display_version})
                if url.path == "/api/session/recover":
                    from session_recovery import RecoveryError
                    try:
                        source = self.server.workflow.resolve_source(query, verify=True)
                    except RecoveryError as exc:
                        return self.send_json(exc.status, exc.payload)
                    return self.send_json(200, {"session": scrub_payload(source)})
                if url.path == "/api/read":
                    result = self.server.board.read(query.get("host"), query.get("agent"), query.get("id"), query.get("home"))
                    self.observe_work(query, result)
                    return self.send_json(200, result)
                if url.path == "/api/waiting-windows":
                    return self.send_json(200, self.server.waiting_windows.list())
                if url.path == "/api/usage" and self.server.usage is not None:
                    # ?peek=1: the kept values only; a program that watches them starts no reading.
                    return self.send_json(200, self.server.usage.snapshot(refresh=parse_qs(url.query).get("peek") != ["1"]))
                if url.path == "/api/hardware" and getattr(self.server, "hardware", None) is not None:
                    return self.send_json(200, self.server.hardware.snapshot(refresh=True))
                if url.path == "/api/cli-status" and getattr(self.server, "cli_monitor", None) is not None:
                    return self.send_json(200, self.server.cli_monitor.snapshot(refresh=True))
                if url.path == "/api/capabilities":
                    result = self.server.workflow.capabilities()
                    served = self.server.assets.manifest()
                    return self.send_json(200, {**result, "csrfToken": self.server.csrf,
                                               "authMode": "tailscale" if self.tailscale_authorized() else "token",
                                               # The screen served now: an older open page offers a reload.
                                               "webVersion": served.get("/app.js"),
                                               # Every screen file: a deploy of woni.js or style.css alone is a newer screen too.
                                               "webAssets": served,
                                               # The page asks for suggested replies only when this board makes them.
                                               "suggestedReplies": self.server.suggestions.enabled})
                if url.path == "/api/terminals":
                    # Read before the list: a change in between is announced with a newer
                    # version, so the client reads again rather than missing it.
                    version = self.server.events.terminals_version
                    workflow = self.server.workflow
                    with workflow.recovery_observation:
                        records = workflow.linked_terminals()
                        workflow.capture_recoveries(records)
                        result = {"terminals": records, "version": version}
                        # Rows the terminal list forgot (old closes) still may have receipts.
                        take = getattr(self.server.terminals, "take_forgotten", None)
                        forgotten = take() if take else []
                        try:
                            self.server.terminal_inputs.prune_all_closed(records, wait=False, forgotten=forgotten)
                        except (ValueError, RuntimeError, OSError):
                            if forgotten:
                                self.server.terminals.restore_forgotten(forgotten)
                            result["inputCleanupPending"] = True
                    workflow.describe_launchers(records)
                    result["terminals"] = annotate_board_terminal_marks(
                        self.server.board, annotate_board_launchers(self.server.board, records, self.server.boot_id),
                        self.server.boot_id)
                    return self.send_json(200, result)
                match = re.fullmatch(r"/api/terminal/([a-f0-9]{32})/events", url.path)
                if match:
                    after = int(query.get("after", "0"))
                    wait = min(max(float(query.get("wait", "20")), 0), 20)
                    if after < 0:
                        raise ValueError("출력 위치가 올바르지 않습니다.")
                    fresh = query.get("fresh", "0")
                    if fresh not in ("0", "1"):
                        raise ValueError("화면 재연결 요청이 올바르지 않습니다.")
                    return self.send_terminal_events(match[1], after, wait, query.get("epoch"), fresh == "1")
            except GoalError as exc:
                return self.send_json(exc.status, exc.payload)
            except (ValueError, KeyError) as exc:
                return self.send_json(400, {"error": str(exc) if isinstance(exc, ValueError) else "터미널을 찾지 못했어요."})
            except RuntimeError as exc:
                return self.send_json(409, {"error": str(exc)})
            except (OSError, ImportError) as exc:
                if self.responded:
                    raise
                return self.send_json(503, {"error": unavailable_message(exc)})
            return self.send_json(404, {"error": "없는 경로입니다."})
        return self.static(url.path, url.query)

    @staticmethod
    def history_number(value, limit=2 ** 40):
        if value is None: return 0
        if not isinstance(value, str) or not re.fullmatch(r'[0-9]{1,13}', value) or int(value) > limit:
            raise ValueError('대화 기록 위치가 올바르지 않습니다.')
        return int(value)

    @staticmethod
    def history_native(source, offset=0):
        return {"agent": source["agent"], "id": source.get('sessionId') or source['id'] if source['agent'] == 'claude' else source['id'],
                "home": source.get('home') or ('.claude' if source['agent'] == 'claude' else '.codex'), "offset": offset}

    def bot_native_messages(self, host, native):
        """A bot's Codex session read as the board reads any session (its cache and window):
        its rows, and whether rows before them were left out."""
        result = self.server.board.read(host, native.get("agent"), native.get("id"), native.get("home"))
        if not isinstance(result, dict) or result.get("error"):
            raise RuntimeError("대화를 읽지 못했습니다.")
        return {"messages": result.get("messages") or [], "olderOmitted": result.get("olderOmitted") is True}

    def history_read(self, source, payload):
        host = next((host for host in self.server.board.hosts if host['name'] == source['host']), None)
        if host is None: raise ValueError('등록된 기기를 선택해 주세요.')
        result = self.server.board.runner(host, ['history', json.dumps(payload, ensure_ascii=True, separators=(',', ':'))], 20)
        if (not isinstance(result, dict) or result.get('readOnly') is not True or
                not isinstance(result.get('results'), list) or len(result['results']) != len(payload['sources']) or
                len(json.dumps(result, ensure_ascii=True)) > 2 * 1024 * 1024):
            raise RuntimeError('저장 기록 응답을 확인하지 못했습니다.')
        for expected, row in zip(payload['sources'], result['results']):
            if not isinstance(row, dict) or row.get('source') != expected:
                raise RuntimeError('다른 대화의 기록 응답을 거절했습니다.')
        return scrub_payload(result)['results']

    def history_message(self, query):
        if set(query) - {'host', 'agent', 'id', 'home', 'sessionId', 'bodyHash', 'offset', 'textOffset', 'recent'}:
            raise ValueError('메시지 읽기 형식이 올바르지 않습니다.')
        digest = query.get('bodyHash')
        if query.get('recent') not in (None, '0', '1'): raise ValueError('메시지 읽기 범위를 확인해 주세요.')
        if not isinstance(digest, str) or not re.fullmatch(r'[a-f0-9]{64}', digest):
            raise ValueError('전체 내용을 읽을 메시지를 다시 선택해 주세요.')
        source = self.listed_source({key: query[key] for key in ('host', 'agent', 'id', 'home', 'sessionId') if key in query})
        offset, text_offset = self.history_number(query.get('offset')), self.history_number(query.get('textOffset'))
        result = self.history_read(source, {'sources': [self.history_native(source, offset)], 'bodyHash': digest,
                                           'textOffset': text_offset, 'recent': query.get('recent') == '1'})[0]
        if result.get('bodyHash') is not None and (result.get('bodyHash') != digest or result.get('textOffset') != text_offset or
                not isinstance(result.get('text'), str) or len(result['text']) > 65536):
            raise RuntimeError('메시지 본문 응답이 일치하지 않습니다.')
        return {**result, 'readOnly': True}

    def history_questions(self, query):
        """The user's own messages of one listed session, newest first (collector.history_questions):
        each one's body hash, record offset, time, length and a one-line snippet. `before` goes on
        to older ones where the last read stopped."""
        if set(query) - {'host', 'agent', 'id', 'home', 'sessionId', 'before'}:
            raise ValueError('질문 목록 읽기 형식이 올바르지 않습니다.')
        source = self.listed_source({key: query[key] for key in ('host', 'agent', 'id', 'home', 'sessionId') if key in query})
        native = {key: value for key, value in self.history_native(source).items() if key != 'offset'}
        if query.get('before') is not None:
            native['before'] = self.history_number(query.get('before'))
        result = self.history_read(source, {'sources': [native], 'questions': True})[0]
        if result.get('error'):
            raise RuntimeError(result['error'] if isinstance(result['error'], str) else '질문 목록을 읽지 못했습니다.')
        questions, before = result.get('questions'), result.get('before')
        if (not isinstance(questions, list) or len(questions) > 300 or not isinstance(result.get('complete'), bool) or
                not (before is None or type(before) is int and before >= 0) or
                any(not isinstance(item, dict) or not re.fullmatch(r'[a-f0-9]{64}', str(item.get('bodyHash'))) or
                    not isinstance(item.get('snippet'), str) or len(item['snippet']) > 300 or
                    type(item.get('recordOffset')) is not int or item['recordOffset'] < 0 or
                    not (item.get('ts') is None or type(item.get('ts')) is int) or type(item.get('fullLength')) is not int
                    for item in questions)):
            raise RuntimeError('질문 목록 응답을 확인하지 못했습니다.')
        return {'questions': [{key: item.get(key) for key in ('bodyHash', 'snippet', 'recordOffset', 'ts', 'fullLength')}
                              for item in questions],
                'complete': result['complete'], 'before': before, 'readOnly': True}

    def history_search(self, query):
        if set(query) - {'q', 'cursor', 'includeRemoved'}:
            raise ValueError('본문 검색 형식이 올바르지 않습니다.')
        text = query.get('q', '').strip()
        if (not 2 <= len(text) <= 160 or any(ord(char) < 32 or 0xd800 <= ord(char) <= 0xdfff for char in text) or
                query.get('includeRemoved') not in (None, '0', '1')):
            raise ValueError('본문 검색은 2~160자로 입력해 주세요.')
        snapshot = self.snapshot()
        sources = []
        for host in snapshot.get('hosts', []):
            for agent in ('codex', 'claude'):
                for row in (host.get('data') or {}).get(agent, []):
                    sid = row.get('id') or row.get('sessionId')
                    if not isinstance(sid, str) or not SESSION_ID.fullmatch(sid): continue
                    if row.get('removedAt') and query.get('includeRemoved') != '1': continue
                    source = {**row, 'host': host['name'], 'agent': agent, 'id': sid,
                              'hostLabel': host.get('label') or host['name'], 'online': bool(host.get('ok'))}
                    if agent == 'codex' and not HOME_KEY.fullmatch(source.get('home') or ''): continue
                    sources.append(source)
        sources.sort(key=lambda row: (row['host'], row['agent'], row.get('home') or '', row['id'], row.get('sessionId') or ''))
        catalog = hashlib.sha256(json.dumps([{**self.history_native(row), 'host': row['host']} for row in sources], sort_keys=True).encode()).hexdigest()[:16]
        query_hash = hashlib.sha256(text.encode()).hexdigest()[:16]
        index, offset = 0, 0
        cursor = query.get('cursor')
        if cursor:
            if not re.fullmatch(r'[A-Za-z0-9_-]{1,500}', cursor): raise ValueError('검색 위치가 올바르지 않습니다.')
            try: position = json.loads(base64.urlsafe_b64decode(cursor + '=' * (-len(cursor) % 4)))
            except (ValueError, UnicodeError): raise ValueError('검색 위치가 올바르지 않습니다.') from None
            if (not isinstance(position, dict) or set(position) != {'catalog', 'query', 'index', 'offset'} or
                    position.get('catalog') != catalog or position.get('query') != query_hash):
                raise GoalError('대화 목록이나 검색어가 바뀌었습니다. 검색을 다시 시작해 주세요.', 'history_catalog_changed', 409)
            index, offset = position.get('index'), position.get('offset')
            if type(index) is not int or not 0 <= index <= len(sources) or type(offset) is not int or not 0 <= offset <= 2 ** 40:
                raise ValueError('검색 위치가 올바르지 않습니다.')
        hits, errors, skipped = [], [], 0
        if index >= len(sources): return {'hits': [], 'errors': [], 'cursor': None, 'scanned': index, 'total': len(sources), 'readOnly': True}
        first = sources[index]
        batch = []
        for row in sources[index:index + 3]:
            if row['host'] != first['host']: break
            batch.append(row)
        refs = [self.history_native(row, offset if at == 0 else 0) for at, row in enumerate(batch)]
        try:
            if not first['online']: raise RuntimeError('기기에 연결되지 않았습니다.')
            results = self.history_read(first, {'query': text, 'sources': refs})
        except (ValueError, RuntimeError, OSError):
            results = [{'error': '기기에 연결하거나 저장 기록을 확인한 뒤 다시 검색해 주세요.', 'complete': True, 'hits': []} for _ in batch]
        advance, next_offset = 0, 0
        blocked = False
        for source, result in zip(batch, results):
            identity = {key: source[key] for key in ('host', 'agent', 'id', 'home', 'sessionId') if key in source}
            found = result.get('hits')
            if not isinstance(found, list) or len(found) > 20: raise RuntimeError('검색 결과 형식을 확인하지 못했습니다.')
            for match in found:
                if (not isinstance(match, dict) or not re.fullmatch(r'[a-f0-9]{64}', str(match.get('bodyHash') or '')) or
                        match.get('role') not in ('user', 'assistant') or not isinstance(match.get('snippet'), str) or len(match['snippet']) > 240 or
                        type(match.get('recordOffset')) is not int or match['recordOffset'] < 0):
                    raise RuntimeError('검색 결과를 확인하지 못했습니다.')
                hits.append({**match, 'source': identity, 'title': source.get('displayTitle') or source.get('title') or '제목 없는 대화',
                             'hostLabel': source['hostLabel']})
            if result.get('error'):
                errors.append({'source': identity, 'error': result['error']})
            skipped += result.get('skipped', 0) if type(result.get('skipped')) is int else 0
            if not blocked:
                if result.get('complete') is True or result.get('error'): advance += 1
                else:
                    if type(result.get('nextOffset')) is not int or result['nextOffset'] <= refs[advance]['offset']:
                        raise RuntimeError('검색 위치가 진행되지 않아 중단했습니다.')
                    next_offset = result['nextOffset']; blocked = True
        index += advance
        position = {'catalog': catalog, 'query': query_hash, 'index': index, 'offset': next_offset}
        encoded = base64.urlsafe_b64encode(json.dumps(position, separators=(',', ':')).encode()).decode().rstrip('=') if index < len(sources) else None
        return {'hits': hits, 'errors': errors, 'cursor': encoded, 'scanned': index, 'total': len(sources), 'skipped': skipped, 'readOnly': True}

    def snapshot(self):
        """The board's snapshot with this server process's bootId."""
        # A "새 세션" terminal's session may have appeared in this snapshot.
        self.server.workflow.link_new_sessions()
        return self.decorated_snapshot()

    def decorated_snapshot(self):
        """Board.snapshot() (a copy of its own, so decorated in place) with each display store's
        fields, this server process's bootId, the shared preferences and the saved prompts'
        revision (a page reads their bodies from /api/prompts when it changes)."""
        snapshot = self.server.acp_chat.decorate(self.server.board.snapshot())
        for store in display_stores(self.server)[:-3]:
            snapshot = store.decorate(snapshot, in_place=True)
        try:
            preferences = self.server.preferences.snapshot()
        except GoalError as exc:
            preferences = {"ok": False, **exc.payload}
        try:
            categories = self.server.favorite_categories.snapshot()
        except GoalError as exc:
            categories = {"ok": False, **exc.payload}
        try:
            prompts = self.server.prompts.summary()
        except GoalError as exc:
            prompts = {"ok": False, **exc.payload}
        display_version = self.retained_display_version()
        try:
            recoveries, next_cursor = self.recovery_sessions()
            retained_status = {"ok": True}
        except (ValueError, RuntimeError, OSError):
            recoveries, next_cursor, retained_status = [], None, {"ok": False}
        try:
            kept = self.retained_user_sessions(snapshot, recoveries) if retained_status["ok"] else []
            kept_status = {"ok": retained_status["ok"]}
        except (GoalError, ValueError, RuntimeError, OSError):
            kept, kept_status = [], {"ok": False}
        # Keep the cursor anchored to the ordinary indexed page for existing clients.
        recoveries.extend(kept)
        annotate_board_snapshot(snapshot, recoveries)
        return {**snapshot, "bootId": self.server.boot_id, "quickReplyPreferences": preferences,
                "savedPrompts": prompts, "favoriteCategories": categories,
                "recoverySessions": recoveries, "retainedNextCursor": next_cursor,
                "retainedUserCatalog": kept_status,
                "retainedDisplayVersion": display_version, "retainedCatalog": retained_status}

    def retained_display_version(self):
        stores = (self.server.session_removed, self.server.session_tidied, self.server.claude_plans)
        return hashlib.sha256(repr(tuple(store.state_key() for store in stores)).encode()).hexdigest()

    def recovery_sessions(self, after=None):
        """One indexed page of locators and display marks, without contacting hosts."""
        records, next_cursor = self.server.workflow.recoveries.page(after)
        return self.server.acp_chat.drop_owned(self.decorate_recoveries(records)), next_cursor

    def find_retained(self, text, after=None):
        """Kept conversations by name: the saved title, or any the board shows for it."""
        needle = " ".join(str(text or "").split()).lower()
        named = []
        for store in (self.server.session_labels, self.server.session_labels.initial_titles):
            named += [label["source"] for label in store.named(needle)] if needle else []
        origins = self.retained_gideon_origins({}) if needle else {}
        tasks = origins.get("tasks") or {}
        named += [row["source"] for row in origins.get("sessions") or [] if isinstance(row.get("source"), dict)
                  and needle in str(row.get("taskTitle") or (tasks.get(row.get("taskId")) or {}).get("title") or "").lower()]
        records, next_cursor = self.server.workflow.recoveries.search(text, named, after)
        return self.server.acp_chat.drop_owned(self.decorate_recoveries(records)), next_cursor

    def decorate_recoveries(self, records):
        hosts = {h["name"]: {"name": h["name"], "data": {"claude": [], "codex": []}}
                 for h in self.server.board.hosts}
        for record in records:
            source, origin = record["source"], record["provenance"]
            if source["host"] not in hosts:
                continue
            presentation = record.get("presentation") or ({"initiator": "human", "initiatorEvidence": "terminal-link"}
                           if origin.get("kind") == "terminal-native" else {})
            row = {**source, **presentation, **{key: record[key] for key in ("title", "account", "openedAt", "updatedAt")
                                if key in record}, "terminalId": origin.get("terminalId"),
                   "closedReason": origin.get("closedReason"), "lastSeenAt": record["openedAt"],
                   "retained": True, "phase": "unknown", "runtimeKnown": False}
            hosts[source["host"]]["data"][source["agent"]].append(row)
        decorated = {"hosts": list(hosts.values())}
        for store in display_stores(self.server)[:-3]:
            decorated = store.decorate(decorated, in_place=True)
        # An unreadable hide store cannot authorize resurfacing a record.
        if any(decorated.get(key, {}).get("ok") is False for key in ("sessionRemoved", "sessionTidied")):
            from session_recovery import RecoveryError
            raise RecoveryError("이전 작업의 목록 표시 상태를 확인하지 못했습니다.")
        labels = {h["name"]: h.get("label", h["name"]) for h in self.server.board.hosts}
        return [{**row, "hostLabel": labels[host["name"]]}
                for host in decorated["hosts"] for agent in ("codex", "claude") for row in host["data"][agent]]

    def retained_gideon_origins(self, snapshot):
        """The public server has no Gideon integration; the private overlay supplies ownership."""
        if "gideonSessions" in snapshot:
            return snapshot["gideonSessions"]
        if getattr(self.server, "gideon_service", None) is None:
            return {"ok": not bool(os.environ.get("GIDEON_DB")), "sessions": []}
        try:
            from sessionholic_bridge import session_origins
        except ImportError:
            return {"ok": False, "sessions": []}
        return session_origins(self.server, snapshot)

    AUTO_CLOSED_DAYS, AUTO_CLOSED_LIMIT = 7, 20

    def retained_user_sessions(self, snapshot, first_page):
        """Fill the initial sidebar from exact, explicitly opened conversations beyond the page."""
        from collector import session_category
        from session_labels import _row_key
        from session_recovery import RecoveryError

        sources = self.server.session_opened.sources()
        # Conversations the idle sweep ended lately stay findable too, when the user or a
        # program acting for them (openedBy) used them: a few days, a bounded number.
        auto = getattr(self.server, "session_auto_closed", None)
        ended = auto.recent(self.AUTO_CLOSED_DAYS * 86400, self.AUTO_CLOSED_LIMIT) if auto is not None else {}
        sources = sources + [source for source, _at in ended.values()]
        if not sources:
            return []
        records = self.server.workflow.recoveries.visible_for_sources(sources)
        if not records:
            return []
        origins = self.retained_gideon_origins(snapshot)
        if not isinstance(origins, dict) or origins.get("ok") is not True:
            raise RecoveryError("기디언 소유 대화를 확인하지 못했습니다.")

        def owner_key(row):
            if row.get("agent") == "claude":
                return (row.get("host"), "claude", row.get("home") or ".claude", row.get("sessionId"))
            return (row.get("host"), row.get("agent"), row.get("home"), row.get("id"))

        gideon = {owner_key(record["source"]) for record in origins.get("sessions", [])}
        live = {owner_key({**row, "host": host["name"], "agent": agent})
                for host in snapshot["hosts"] for agent in ("codex", "claude")
                for row in (host.get("data") or {}).get(agent, [])}
        initial = {_row_key(row): row for row in first_page}
        rows = self.decorate_recoveries(records)
        bots = self.server.bot_requests
        extra, promoted = [], []
        def used(row):
            closed = ended.get(_row_key(row)) if row.get("userOpenedAt") or row.get("openedBy") else None
            return max(row.get("userOpenedAt") or 0, closed[1] if closed else 0)

        for row in sorted(rows, key=lambda r: (used(r), _row_key(r) or ""), reverse=True):
            if (not used(row) or row.get("removedAt") is not None or row.get("tidiedAt") is not None
                    or owner_key(row) in gideon or session_category(row) == "bot" or bots.owns(row)
                    or row.get("initiator") == "agent" or row.get("initiatorEvidence") == "subagent"
                    or row.get("parentSessionId") or row.get("agentRole") or row.get("source") == "exec"
                    or row.get("entrypoint") == "sdk-cli" or row.get("executionMode") == "one-shot"):
                continue
            key = _row_key(row)
            if owner_key(row) in live:
                continue
            if key in initial:
                promoted.append(key)
            elif len(extra) < self.server.workflow.recoveries.PAGE_SIZE:
                extra.append({**row, "retainedForUser": True})
        for key in promoted:
            initial[key]["retainedForUser"] = True
        return extra

    def send_snapshot(self):
        """send_json(200, self.snapshot()), served by SnapshotResponses while nothing in it changed."""
        started = time.monotonic()
        self.server.workflow.link_new_sessions()
        linked = time.monotonic()
        body, packed = self.server.snapshot_responses.body(self, self.accepts_gzip())
        elapsed = time.monotonic() - started
        if elapsed >= 2:
            print(f"snapshot slow link_ms={int((linked-started)*1000)} body_ms={int((elapsed-linked+started)*1000)} "
                  f"bytes={len(body)}", file=sys.stderr, flush=True)
        extra = {"Cache-Control": "no-store", "Vary": "Accept-Encoding"}
        if packed is not None:
            extra["Content-Encoding"] = "gzip"
        self.send_body(200, packed or body, "application/json; charset=utf-8", extra)

    def stream_events(self, query):
        """Server-sent events; the same cookie login as other reads, no CSRF for a GET."""
        from events import chat_ref
        ref = chat_ref(query)
        if ref is not None:
            # Same sources as /api/chat/state. An offline host may still be followed:
            # its watcher backs off until the host is reachable again. The watcher follows
            # the server's identity of the listed source, never the query's spelling.
            try:
                resolved = self.server.chat.resolve(ref)
                ref = self.server.chat.watch_identity(resolved)
            except ValueError as exc:
                return self.send_json(400, {"error": str(exc)})
            except (RuntimeError, OSError):
                return self.events_unavailable()
        hub = self.server.events
        try:
            stream = hub.open(ref)
        except RuntimeError:
            # The conversation watcher could not be started.
            return self.events_unavailable()
        if stream is None:
            if hub.closed:
                return self.events_unavailable()
            # Only this answer means "every stream or watcher place is taken".
            return self.send_json(503, {"error": "실시간 연결이 너무 많습니다. 잠시 뒤 다시 연결합니다.",
                                        "code": "events_busy"}, {"Retry-After": "10"})
        watching = False
        try:
            self.send_response(200)
            for key, value in SECURITY_HEADERS.items():
                self.send_header(key, value)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            self.close_connection = True
            if self.command == "HEAD":
                return
            self.connection.settimeout(STREAM_WRITE_TIMEOUT)
            # Counted outside the hub lock: resident watchers run while anyone watches.
            self.server.board.viewer_joined()
            watching = True
            hub.pump(stream, self.stream_write, self.peer_closed)
        finally:
            hub.close_stream(stream)
            if watching:
                self.server.board.viewer_left()

    def events_unavailable(self):
        return self.send_json(503, {"error": "실시간 연결을 준비하지 못했습니다. 잠시 뒤 다시 연결합니다.",
                                    "code": "events_unavailable"}, {"Retry-After": "10"})

    # What a terminal emulator sends by itself: focus, mouse, cursor position, device and colour reports.
    TERMINAL_REPORTS = re.compile(r"(?:\x1b\[[IO]|\x1b\[<[\d;]+[Mm]|\x1b\[M...|\x1b\[[?>]?[\d;]*(?:[cRn]|\$y)"
                                  r"|\x1b\][\d;]+[^\x07\x1b]*(?:\x07|\x1b\\)|\x1bP[^\x1b]*\x1b\\)+", re.S)

    def note_user_input(self, source=None, terminal=None, text=None):
        """The user wrote into this session or terminal himself. A program acting for him names
        itself (X-Board-Program) and is not noted. Never stops the input itself."""
        if self.headers.get("X-Board-Program"):
            return
        try:
            if terminal is not None:
                if not text or self.TERMINAL_REPORTS.fullmatch(text):
                    return
                source = self.server.terminals.note_user_input(terminal)
            if isinstance(source, dict):
                key = (source.get("host"), source.get("agent"), source.get("sessionId") or source.get("id"))
                noted, now = self.server.user_input_noted, int(time.time())
                if now - noted.get(key, 0) < 60:
                    return  # Keys come one by one; the record needs one.
                self.server.session_user_input.mark(source, now)
                if len(noted) > 1000:
                    noted.clear()
                noted[key] = now
        except (GoalError, ValueError, RuntimeError, OSError, KeyError, AttributeError) as exc:
            log_failure("직접 보낸 기록", exc)

    def follow_closely(self, data):
        """After a successful send or menu answer, its conversation watcher reads quickly again."""
        try:
            # The watcher follows the server's identity of the source, as in stream_events.
            self.server.events.boost(self.server.chat.watch_identity(self.server.chat.resolve(data.get("source"))))
        except (ValueError, RuntimeError, OSError):
            # No longer listed: there is no watcher to speed up.
            pass
        except Exception as exc:
            # The board input already succeeded; a watcher hint never changes that reply.
            log_failure("대화 감시 간격 조정", exc)

    def stream_write(self, data):
        self.wfile.write(data)
        self.wfile.flush()

    def peer_closed(self):
        """An event-stream client sends nothing after its request, so readable means gone."""
        try:
            poller = select.poll()
            poller.register(self.connection, select.POLLIN)
            readable = poller.poll(0)
        except (OSError, ValueError):
            return True
        return bool(readable)

    def route_post(self):
        from chat import PromptRejected, SendRejected
        from terminal import ClaudeSubmitNotStarted
        path = urlparse(self.path).path
        not_started = {"dispatchState": "not_started"} if path in ("/api/chat/send", "/api/session/action") else {}
        if not host_allowed(self.headers.get("Host")):
            if not_started:
                return self.send_json(421, {"error": "접속 주소를 확인해 주세요.", **not_started})
            return self.send_body(421, b"misdirected", "text/plain; charset=utf-8")
        if not self.origin_allowed():
            return self.send_json(403, {"error": "이 보드에서 요청해 주세요.", **not_started})
        if path == "/api/beuring/upload":
            return self.upload_beuring()
        if path == "/api/woni/attachment":
            if not self.authorized():
                return self.send_json(401, {"error": "로그인이 필요합니다."})
            if not hmac.compare_digest(self.headers.get("X-CSRF-Token", "").encode(), self.server.csrf.encode()):
                return self.send_json(403, {"error": "보안 연결을 갱신한 뒤 다시 시도해 주세요.", "code": "csrf_expired"})
            try:
                from woni_bridge import MAX_FILE
                length = int(self.headers.get("Content-Length") or 0)
                if self.headers.get("Transfer-Encoding") or not 0 < length <= MAX_FILE:
                    raise ValueError("파일은 100MB 이하로 첨부해 주세요.")
                if self.headers.get_content_type() != "application/octet-stream":
                    raise ValueError("파일 전송 형식을 확인해 주세요.")
                name = unquote(self.headers.get("X-File-Name", ""), errors="strict")
                mime = self.headers.get("X-File-Mime", "application/octet-stream")
                self.connection.settimeout(120)
                if not self.server.woni_upload_gate.acquire(blocking=False):
                    raise RuntimeError("다른 파일을 올리고 있어요. 잠시 뒤 다시 시도해 주세요.")
                try:
                    return self.send_json(200, self.server.woni.upload(self.rfile, length, name, mime))
                finally:
                    self.server.woni_upload_gate.release()
            except (ValueError, UnicodeError) as exc:
                return self.send_json(400, {"error": str(exc)[:300]})
            except (RuntimeError, OSError):
                return self.send_json(503, {"error": "파일을 원이에 올리지 못했어요. 다시 첨부해 주세요."})
        if path == "/api/chat/upload":
            if not self.authorized():
                return self.send_json(401, {"error": "로그인이 필요합니다."})
            if not hmac.compare_digest(self.headers.get("X-CSRF-Token", "").encode(), self.server.csrf.encode()):
                return self.send_json(403, {"error": "보안 연결을 갱신한 뒤 다시 시도해 주세요.", "code": "csrf_expired"})
            upload_id, stage = secrets.token_hex(4), "validate"
            def trace_upload(step):
                # A short-lived diagnostic id, never a filename, session id or file bytes.
                took = int((time.monotonic() - self.started) * 1000)
                sys.stderr.write(f"{self.log_date_time_string()} attachment {upload_id} {step} {took}ms\n")
            trace_upload("start")
            try:
                from chat import MAX_FILE
                length = int(self.headers.get("Content-Length") or 0)
                if self.headers.get("Transfer-Encoding") or not 0 < length <= MAX_FILE:
                    raise ValueError("첨부 파일은 20MiB까지 보낼 수 있습니다.")
                if self.headers.get_content_type() != "application/octet-stream":
                    raise ValueError("파일 전송 형식이 올바르지 않습니다.")
                raw_source, raw_name = self.headers.get("X-Chat-Source", ""), self.headers.get("X-File-Name", "")
                if len(raw_source) > 4096 or len(raw_name) > 2048:
                    raise ValueError("파일 정보가 너무 깁니다.")
                source = json.loads(unquote(raw_source))
                # Validate the destination before reading an upload body.
                self.server.chat.source(source)
                self.connection.settimeout(30)
                if not self.server.upload_gate.acquire(blocking=False):
                    raise RuntimeError("다른 파일을 전송 중입니다.")
                try:
                    stage = "receive"
                    trace_upload(stage)
                    content = self.rfile.read(length)
                    if len(content) != length:
                        raise ValueError("파일을 끝까지 받지 못했습니다.")
                    stage = "store"
                    trace_upload(stage)
                    result = self.server.chat.upload(source, unquote(raw_name), content)
                    stage = "stored"
                    trace_upload(stage)
                    return self.send_json(200, result)
                finally:
                    self.server.upload_gate.release()
            except ValueError as exc:
                from launch import scrub_text
                return self.send_json(400, {"error": scrub_text(str(exc))[:300] or "파일 또는 대상 정보를 확인해 주세요."})
            except KeyError:
                return self.send_json(400, {"error": "파일 또는 대상 정보가 올바르지 않습니다. 20MiB 이하 파일을 다시 선택해 주세요."})
            except RuntimeError as exc:
                from launch import scrub_text
                return self.send_json(409, {"error": scrub_text(str(exc))[:300] or "기기 연결을 확인해 주세요."})
            except OSError:
                return self.send_json(409, {"error": "파일 전송을 확인하지 못했습니다. 기기 연결을 확인해 주세요."})
            finally:
                trace_upload("end:" + stage)
        try:
            data = self.json_body()
        except ValueError as exc:
            return self.send_json(400, {"error": str(exc), **not_started})
        if path == "/login":
            token = str(data.get("token") or "")
            if not token or not hmac.compare_digest(token.encode(), self.server.token.encode()):
                time.sleep(0.5)
                return self.send_json(403, {"error": "토큰이 맞지 않습니다."})
            return self.send_json(200, {"ok": True, "csrfToken": self.server.csrf}, {"Set-Cookie": self.session_cookie()})
        if not self.authorized():
            return self.send_json(401, {"error": "로그인이 필요합니다.", **not_started})
        if not hmac.compare_digest(self.headers.get("X-CSRF-Token", "").encode(), self.server.csrf.encode()):
            return self.send_json(403, {"error": "보안 연결을 갱신한 뒤 다시 시도해 주세요.",
                                        "code": "csrf_expired", **not_started})
        try:
            if path == "/api/dictation/chunk":
                if not getattr(self.server, "air15_dictation", False):
                    return self.send_json(403, {"error": "받아쓰기가 연결되지 않았어요."})
                try:
                    return self.send_json(200, self.server.woni.call(data, operation="dictation"))
                except (RuntimeError, OSError):
                    return self.send_json(503, {"error": "Air15 받아쓰기 연결을 확인해 주세요."})
            if path.startswith("/api/acp-chat/"):
                return self.server.acp_chat.post(self, path, data)
            refusal = self.server.acp_chat.refuse_native_write(path, data)
            if refusal is not None:
                return self.send_json(409, refusal)
            if path == "/api/session-history/policy":
                return self.send_json(200, self.server.session_history.policy(data))
            if path == "/api/session-history/preserve":
                if set(data) != {'key', 'preserved'}:
                    raise ValueError('보존할 대화를 다시 선택해 주세요.')
                return self.send_json(200, self.server.session_history.preserve(data['key'], data['preserved']))
            if path == "/api/bot-requests/refresh":
                return self.send_json(200, scrub_payload(self.server.bot_requests.snapshot(force=True)))
            if path == "/api/woni":
                return self.send_json(200, scrub_payload(self.server.woni.call(data)))
            if path == "/api/woni/read":
                return self.send_json(200, scrub_payload(self.server.woni.call(data, operation="read")))
            if path == "/api/woni/task-status":
                return self.send_json(200, scrub_payload(self.server.woni.call(data, operation="task-status")))
            if path in ("/api/woni/judgment-queue", "/api/woni/learned-memory", "/api/woni/principle-proposal"):
                # 판단 확인함(나중에·교정)과 원칙 수정안 결정. 확정 거절은 400, 결과 불명은 409(같은 요청으로만 다시 보낸다).
                return self.send_json(200, scrub_payload(self.server.woni.call(data, operation=path.rsplit("/", 1)[-1])))
            if path == "/api/woni/action":
                # 원이 답의 공통 블록 조작. 확정 거절은 400, 결과 불명(전달됐을 수 있음)은 409로 나간다(원이 쓰기와 같은 규칙).
                return self.send_json(200, scrub_payload(self.server.woni.call(data, operation="action")))
            if path == "/api/holicii":
                return self.send_holicii("send", data)
            if path == "/api/holicii/read":
                return self.send_holicii("read", data)
            if path == "/api/holicii/stop":
                return self.send_holicii("stop", data)
            if path == "/api/holicii/action":
                return self.send_holicii("action", data)
            if path == "/api/beuring":
                return self.send_holicii("send", data, agent="beuring")
            if path == "/api/beuring/read":
                return self.send_holicii("read", data, agent="beuring")
            if path == "/api/beuring/stop":
                return self.send_holicii("stop", data, agent="beuring")
            if path == "/api/beuring/action":
                return self.send_holicii("action", data, agent="beuring")
            if path == "/api/push/subscribe":
                return self.send_json(200, self.server.push.subscribe(data))
            if path == "/api/push/unsubscribe":
                return self.send_json(200, self.server.push.unsubscribe(data))
            if path == "/api/push/test":
                return self.send_json(200, self.server.push.test(data))
            if path == "/api/push/ack":
                if self.headers.get("X-Board-Push") != "1":
                    return self.send_json(403, {"error": "이 보드의 알림에서만 확인할 수 있습니다."})
                return self.send_json(200, self.server.push.acknowledge(data))
            work_match = re.fullmatch(r"/api/work/([a-f0-9]{32})", path)
            if work_match:
                return self.send_json(200, self.server.work.update(work_match[1], data))
            if path in ("/api/session/preview", "/api/session/action", "/api/session/archive"):
                return self.send_json(200, self.session_control(path, data))
            if path == "/api/preferences/quick-replies":
                if set(data) != {"quickReplies", "revision"}:
                    raise ValueError('빠른 답장과 설정 버전을 확인해 주세요.')
                result = self.server.preferences.set_quick_replies(data['quickReplies'], data['revision'])
                self.server.board.changed(force=True)
                return self.send_json(200, result)
            if path == "/api/favorite-categories":
                if set(data) != {"changes"}:
                    raise ValueError('바꿀 즐겨찾기 카테고리를 확인해 주세요.')
                result = self.server.favorite_categories.change(data['changes'])
                self.server.board.changed(force=True)
                return self.send_json(200, result)
            if path == "/api/prompts":
                if set(data) != {"prompts", "revision"}:
                    raise ValueError('저장 프롬프트와 설정 버전을 확인해 주세요.')
                result = self.server.prompts.set_prompts(data['prompts'], data['revision'])
                self.server.board.changed(force=True)
                return self.send_json(200, result)
            if path == "/api/session/label":
                return self.send_json(200, self.session_label(data))
            if path == "/api/session-handover":
                return self.send_json(200, self.session_handover(data))
            if path == "/api/session-opener":
                return self.send_json(200, self.session_opener(data))
            if path == "/api/session/seen":
                return self.send_json(200, self.session_seen(data))
            if path == "/api/session/tidy":
                return self.send_json(200, self.session_tidy(data))
            if path == "/api/session/remove":
                return self.send_json(200, self.session_remove(data))
            if path == "/api/session/opened":
                return self.send_json(200, self.session_opened(data))
            if path == "/api/session/pin":
                return self.send_json(200, self.session_pin(data))
            if path == "/api/diagnostics/dictation":
                return self.send_json(200, self.server.dictation_traces.record(data, self.headers.get("User-Agent", "")))
            if path == "/api/goals":
                return self.send_json(201, self.server.goals.save(data))
            goal_match = re.fullmatch(r"/api/goals/([a-f0-9]{32})", path)
            if goal_match:
                return self.send_json(200, self.server.goals.save(data, goal_match[1]))
            if path == "/logout":
                jar = cookies.SimpleCookie(self.headers.get("Cookie") or "")
                if self.server.cookie_name in jar:
                    with self.server.auth_lock:
                        self.server.sessions.pop(jar[self.server.cookie_name].value, None)
                return self.send_json(200, {"ok": True}, {"Set-Cookie": self.session_cookie(clear=True)})
            if path == "/api/refresh":
                host = data.get("host")
                if host is not None and not isinstance(host, str):
                    raise ValueError("기기 이름 형식이 올바르지 않습니다.")
                # A caller waiting for a session it just opened asks for the quick read (full: false).
                self.server.board.request_refresh(host, force=True, **({"full": False} if data.get("full") is False else {}))
                if data.get("snapshot") is False:
                    return self.send_json(200, {"ok": True})
                return self.send_snapshot()
            if path == "/api/waiting-windows":
                # Only the person at the screen answers these: a program names itself.
                if self.headers.get("X-Board-Program"):
                    return self.send_json(403, {"error": "이 물음은 화면에서 직접 눌러야 답할 수 있습니다."})
                from waiting_windows import Changed
                try:
                    return self.send_json(200, self.server.waiting_windows.act(data))
                except Changed as exc:
                    return self.send_json(409, {"error": str(exc), "code": "window_changed", "dispatchState": "not_started"})
            if path == "/api/usage/refresh" and self.server.usage is not None:
                return self.send_json(200, self.server.usage.snapshot(force=True))
            if path == "/api/usage/device-login" and getattr(self.server.usage, "device", None):
                if self.headers.get("X-Board-Program") or not self.headers.get("Origin") or not self.origin_allowed():
                    return self.send_json(403, {"error": "사용량 화면에서 직접 로그인해 주세요."})
                return self.send_json(200, self.server.usage.device.begin())
            if path == "/api/usage/credit-login" and getattr(self.server.usage, "credit", None) is not None:
                if self.headers.get("X-Board-Program"):
                    return self.send_json(403, {"error": "로그인 창은 화면에서 직접 열어 주세요."})
                credit = self.server.usage.credit
                if data.get("account"):
                    credit = next((c for c in (credit, self.server.usage.second_credit, getattr(self.server.usage, "api_credit", None))
                                   if c and c.account == data["account"]), None)
                    if not credit:
                        return self.send_json(400, {"error": "계정을 확인해 주세요."})
                credit.login()
                return self.send_json(200, self.server.usage.snapshot())
            if path == "/api/hardware/refresh" and getattr(self.server, "hardware", None) is not None:
                return self.send_json(200, self.server.hardware.snapshot(force=True))
            if path == "/api/hardware/agent-policy" and getattr(self.server, "hardware", None) is not None:
                status, result = self.server.hardware.edit_policy(data)
                return self.send_json(status, result)
            if path == "/api/cli-status/refresh" and getattr(self.server, "cli_monitor", None) is not None:
                return self.send_json(200, self.server.cli_monitor.snapshot(force=True))
            if path == "/api/chat/state":
                result = self.server.chat.state(data)
                self.observe_work(result.get("route") or data.get("source"), result)
                return self.send_json(200, result)
            if path == "/api/chat/suggestions":
                return self.send_json(200, self.server.suggestions.request(data))
            if path == "/api/chat/warm":
                return self.send_json(200, self.server.chat.warm(data))
            if path == "/api/chat/connect":
                return self.send_json(200, self.server.chat.connect(data))
            if path == "/api/chat/send":
                self.note_user_input(data.get("source"))
                result = self.server.chat.send(data)
                self.follow_closely(data)
                return self.send_json(200, result)
            if path == "/api/chat/prompt":
                if data.get("action") == "answer":
                    self.note_user_input(data.get("source"))
                result = self.server.chat.prompt(data)
                if data.get("action") == "answer":
                    self.follow_closely(data)
                return self.send_json(200, result)
            if path == "/api/chat/command":
                if data.get("requestId"):  # Without one it only reads the choices.
                    self.note_user_input(data.get("source"))
                result = self.server.chat.command(data)
                self.follow_closely(data)
                return self.send_json(200, result)
            if path == "/api/chat/profile-session":
                return self.send_json(200, self.server.chat.new_profile_session(data))
            if path == "/api/chat/profile-clear":
                return self.send_json(200, self.server.chat.clear_profile_unknown(data))
            if path == "/api/batch/get":
                return self.send_json(200, self.server.batch_jobs.get(data.get('source')))
            if path == "/api/batch/start":
                return self.send_json(200, self.server.batch_jobs.start(data.get('source'), data.get('record')))
            if path == "/api/batch/control":
                return self.send_json(200, self.server.batch_jobs.control(data.get('source'), data.get('action'), data.get('requestId')))
            if path == "/api/batch/check":
                return self.send_json(200, self.server.batch_jobs.check(data.get('source')))
            if path == "/api/plan":
                return self.send_json(200, self.server.workflow.plan(data))
            if path == "/api/launch":
                return self.send_json(200, self.server.workflow.launch(data.get("planId"), data.get("requestId")))
            if path == "/api/auto-session":
                import auto_session
                return self.send_json(200, auto_session.start(data))
            if path == "/api/new-session":
                return self.send_json(200, self.server.workflow.new_session(data))
            if path == "/api/app-server":
                return self.send_json(200, self.server.workflow.start_app_server(data))
            match = re.fullmatch(r"/api/terminal/([a-f0-9]{32})/conversation", path)
            if match:
                return self.send_json(200, self.server.workflow.bind_terminal_chat(match[1], data.get("source")))
            match = re.fullmatch(r"/api/terminal/([a-f0-9]{32})/(input|resize|scroll|scroll-end|detach|close)", path)
            if match:
                tid, action = match.groups()
                if action in ("input", "close"):
                    self.server.workflow.ensure_direct_terminal(tid)
                if action == "input":
                    request_id = data.get("requestId")
                    if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,100}", request_id):
                        raise ValueError("입력 요청 식별자가 필요합니다.")
                    text = data.get("text")
                    if not isinstance(text, str) or len(text.encode()) > 32768:
                        raise ValueError("입력이 비었거나 너무 깁니다.")
                    terminals = self.server.terminals
                    self.note_user_input(terminal=tid, text=text)
                    from terminal import InputNotSent
                    if "claudePasteSubmit" in data:
                        from chat import CONTROL
                        submit = data["claudePasteSubmit"]
                        if type(submit) is not bool or not text or CONTROL.search(text):
                            raise ValueError("Claude 붙여넣기에는 일반 텍스트만 보낼 수 있습니다.")
                        try:
                            receipt = self.server.terminal_inputs.submit(
                                tid, request_id, text,
                                lambda identifier, body: terminals.paste(identifier, body, submit=submit,
                                                                         require_claude_pane=True),
                                operation="claude-submit" if submit else "claude-paste")
                        except InputNotSent as exc:
                            raise SendRejected(str(exc), 409, code="claude_pane_unavailable") from None
                        return self.send_json(200, receipt)
                    try:
                        # The explicit key stream is the only route that follows the
                        # active pane of a terminal already linked to Claude.
                        direct = data.get("directKeys") is True
                        self.server.terminal_inputs.submit(
                            tid, request_id, text,
                            lambda identifier, body: terminals.write(identifier, body, direct=direct),
                            operation="direct-keys" if direct else None)
                    except InputNotSent as exc:
                        raise SendRejected(str(exc), 409, code="claude_pane_unavailable") from None
                elif action == "resize":
                    self.server.terminals.resize(tid, data.get("cols"), data.get("rows"))
                elif action == "scroll":
                    # mode "app" (wheel events to a full-screen TUI) or "history" (tmux copy-mode).
                    return self.send_json(200, self.server.terminals.scroll(tid, data.get("lines")))
                elif action == "scroll-end":
                    self.server.terminals.scroll_end(tid)
                elif action == "close":
                    row = next((t for t in self.server.terminals.list() if t.get("id") == tid), None)
                    self.server.terminals.close_terminal(tid)
                    if row is not None:
                        info = {**(row.get("metadata") or {}), **row}
                        self.server.workflow.remember_recovery({**info, "closedReason": "user",
                            "closeEffect": "view" if info.get("mode") == "attach" else "terminal"})
                    hold_pending = bool(row) and self.server.workflow.end_hold(row)
                    # Closing a tmux/TUI alone never proves native execution ended.
                    try:
                        self.server.terminal_inputs.prune_closed(tid, self.server.terminals.list())
                    except (ValueError, RuntimeError, OSError):
                        # Closing the CLI succeeded even if optional receipt cleanup failed.
                        return self.send_json(200, {"ok": True, "inputCleanupPending": True,
                                                    **({"remoteCleanupPending": True} if hold_pending else {})})
                    if hold_pending:
                        return self.send_json(200, {"ok": True, "remoteCleanupPending": True})
                else:
                    self.server.terminals.detach(tid)
                return self.send_json(200, {"ok": True})
        except GoalError as exc:
            return self.send_json(exc.status, exc.payload)
        except ClaudeSubmitNotStarted as exc:
            # Only the submit phase was stopped. The pasted body stays reserved.
            return self.send_json(409, {"error": str(exc), "code": "claude_submit_not_started",
                                        "dispatchState": "not_started", "phase": "submit", "draftPasted": True})
        except SendRejected as exc:
            # A refusal with a code (e.g. "terminal_required") lets the composer act on it at once.
            payload = {"error": str(exc), "dispatchState": "not_started"}
            if exc.code:
                payload["code"] = exc.code
            return self.send_json(exc.status, payload)
        except PromptRejected as exc:
            # No answer was delivered. The cursor may have moved before the refusal.
            payload = {"error": str(exc), "code": exc.code}
            if exc.code == "claude_pane_unavailable":
                payload["dispatchState"] = "not_started"
            return self.send_json(exc.status, payload)
        except LaunchFailure as exc:
            return self.send_json(409, {"error": str(exc), "recovery": exc.recovery})
        except (ValueError, KeyError) as exc:
            safe = {"dispatchState": "not_started"} if (path == "/api/chat/profile-session" or path == "/api/session/action" and not getattr(self, "control_dispatched", False)) else {}
            return self.send_json(400, {"error": str(exc) if isinstance(exc, ValueError) else "터미널을 찾지 못했어요.", **safe})
        except RuntimeError as exc:
            safe = {"dispatchState": "not_started"} if path == "/api/session/action" and not getattr(self, "control_dispatched", False) else {}
            return self.send_json(409, {"error": str(exc), **safe})
        except (OSError, ImportError) as exc:
            if self.responded:
                raise
            return self.send_json(503, {"error": unavailable_message(exc, "실행 연결을 준비하지 못했어요. 원래 작업은 유지됩니다.")})
        return self.send_json(404, {"error": "없는 경로입니다."})

    def login_once(self, code):
        """One-time code from `--open`; the long-lived token itself never appears in a URL."""
        with self.server.once_lock:
            expected, expires = self.server.once
            valid = (bool(code) and bool(expected) and time.time() < expires
                     and hmac.compare_digest(code.encode(), expected.encode()))
            if valid:
                self.server.once = ("", 0)
        if not valid:
            return self.send_body(403, "로그인 링크가 만료됐습니다. 토큰으로 로그인하세요.".encode(), "text/plain; charset=utf-8")
        self.send_response(303)
        for key, value in SECURITY_HEADERS.items():
            self.send_header(key, value)
        self.send_header("Set-Cookie", self.session_cookie())
        self.send_header("Location", "/")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def static(self, path, query=""):
        pane = path == "/pane"
        name = "index.html" if path in ("/", "", "/pane") else path.lstrip("/")
        assets = self.server.assets
        entry = assets.index() if name == "index.html" else assets.file(name)
        if entry is None:
            return self.send_body(404, b"not found", "text/plain; charset=utf-8")
        # Only a URL naming the current content hash may be kept without revalidation.
        immutable = name not in REVALIDATED and parse_qs(query).get("v", [""])[0] == entry["sha8"]
        packed = entry["gzip"] if self.accepts_gzip() else None
        etag = '"%s%s"' % (entry["etag"], "-gz" if packed else "")
        extra = {"Cache-Control": IMMUTABLE if immutable else "no-cache", "ETag": etag, "Vary": "Accept-Encoding"}
        if pane:
            # Only the pane entry can be embedded, and only by this installation.
            # The normal entry and every API retain DENY / frame-ancestors 'none'.
            extra["Content-Security-Policy"] = SECURITY_HEADERS["Content-Security-Policy"].replace(
                "frame-ancestors 'none'", "frame-ancestors 'self'")
            extra["X-Frame-Options"] = "SAMEORIGIN"
        if name == "sw.js":
            extra["Service-Worker-Allowed"] = "/"
        if etag_matches(self.headers.get("If-None-Match"), etag):
            return self.send_not_modified(extra)
        if packed:
            extra["Content-Encoding"] = "gzip"
        self.send_body(200, packed or entry["body"], TYPES[Path(name).suffix], extra)


def cleanup_terminated_session(server, source, receipt):
    """Only a confirmed native termination reaches here. Failures remain visible;
    a retry reads the same receipt and repeats only these idempotent steps."""
    outcome = {"closed": [], "failed": [], "unverified": [], "remotePending": [],
               "list": "pending", "complete": False}
    workflow = server.workflow
    try:
        rows = server.terminals.list()
    except (ValueError, RuntimeError, OSError):
        return {**outcome, "terminalScanPending": True}
    targets = receipt.get("cleanupTerminals", [])
    stamps = receipt.get("terminalStamps", {})
    if not isinstance(targets, list) or len(targets) > 64:
        return {**outcome, "terminalScanPending": True}
    # A newer connection must not be closed or hidden by an old termination.
    for row in rows:
        info = {**(row.get("metadata") or {}), **row}
        if (info.get("host") == source["host"] and not info.get("closed")
                and workflow.same_native(info.get("nativeSource"), source)
                and info.get("linkConfidence") != "estimated"
                and (info["id"] not in targets or info["id"] in stamps and stamps[info["id"]] != terminal_stamp(info))):
            return {**outcome, "superseded": True, "unverified": [info["id"]]}
    deadline = time.monotonic() + 12
    for row in rows:
        info = {**(row.get("metadata") or {}), **row}
        if info["id"] in targets and (info.get("host") != source["host"] or
                not workflow.same_native(info.get("nativeSource"), source)):
            outcome["unverified"].append(info["id"])
            continue
        if not workflow.same_native(info.get("nativeSource"), source):
            continue
        if info.get("host") != source["host"]:
            continue
        if info["id"] not in targets:
            if not info.get("closed"):
                outcome["unverified"].append(info["id"])
            continue
        if info.get("linkConfidence") == "estimated":
            if not info.get("closed"):
                outcome["unverified"].append(info["id"])
            continue
        # IDs were captured by the board BEFORE native dispatch and persisted
        # in its receipt. Remote/local clock skew cannot select a later TUI.
        try:
            workflow.ensure_direct_terminal(info["id"])
            server.terminals.close_terminal(info["id"])
            outcome["closed"].append(info["id"])
        except (ValueError, KeyError, RuntimeError, OSError):
            outcome["failed"].append(info["id"])
            continue
        remaining = deadline - time.monotonic()
        if (remaining <= 0 and info.get("holdName")) or workflow.end_hold(info, wait=True, timeout=max(.1, remaining)):
            outcome["remotePending"].append(info["id"])
        try:
            server.terminal_inputs.prune_closed(info["id"], server.terminals.list())
        except (ValueError, RuntimeError, OSError):
            outcome["inputCleanupPending"] = True
    # An estimated/changed/new terminal is outside the confirmed termination
    # target. Keep it open for review, but do not trap a finished session in
    # an endlessly retryable cleanup: another read cannot prove that link.
    if outcome["failed"] or outcome["remotePending"]:
        return outcome
    try:
        # Use the already verified source, even after archive removed its row.
        stamp = int(time.time())
        removed, changed = server.session_removed.mark(source, stamp)
        # Optional legacy tidy follows the required durable removed write.
        try:
            _tidy, tidy_changed = server.session_tidied.mark(source, stamp)
            changed = changed or tidy_changed
        except (GoalError, ValueError, RuntimeError, OSError):
            pass
        if changed:
            server.board.changed(force=True)
        outcome.update(list="done", complete=True, removedAt=removed["seenAt"], version=server.board.version)
    except (GoalError, ValueError, RuntimeError, OSError):
        pass
    return outcome


def run_termination_job(server, job, initial):
    source = job["source"]
    server.workflow.ensure_direct_session(source)
    host = next((h for h in server.board.hosts if h["name"] == source["host"]), None)
    if host is None:
        raise ValueError("등록된 기기를 찾지 못했습니다.")
    if server.board.state.get(source["host"], {}).get("ok") is not True:
        server.board.request_refresh(host["name"], force=False)
        raise RuntimeError("기기 연결 확인 중")
    args = initial or {"source": {k: source.get(k) for k in ("agent", "id", "home", "cwd", "kind", "sessionId", "phase")},
                       "action": "terminate", "requestId": job["requestId"], "receiptOnly": True,
                       "sealMissing": True, "verifyCleanup": True}
    result = server.workflow.transfers.rpc(host, "control_execute", args, timeout=20)
    if not isinstance(result, dict):
        raise ValueError("종료 응답 형식을 확인하지 못했습니다.")
    if result.get("requestId") and result["requestId"] != job["requestId"]:
        return {"confirmed": False, "applied": False, "reconcileCode": "superseded",
                "reason": "이미 처리한 확인 정보입니다. 현재 상태를 다시 확인한 뒤 요청해 주세요."}
    if result.get("confirmed") and result.get("cleanupEligible") is not False:
        server.chat._forget_state(source)
        result = {**result, "cleanup": cleanup_terminated_session(server, source,
                    {**result, "terminalStamps": job["terminals"]})}
        if result["cleanup"].get("complete"):
            try:
                native = server.workflow.native_of(source)
                if source["agent"] == "codex":
                    native.pop("kind", None)
                server.workflow.recoveries.remember({**native, "explicitTermination": True})
            except (ValueError, RuntimeError, OSError):
                result["cleanup"]["recoveryNotePending"] = True
        server.board.request_refresh(host["name"], force=False)
    return result


class BoardHTTPServer(ThreadingHTTPServer):
    def server_bind(self):
        # Only loopback needs no PTR lookup. A slow resolver would block startup before listen().
        if self.server_address[0] not in ("127.0.0.1", "::1"):
            return super().server_bind()
        from socketserver import TCPServer
        TCPServer.server_bind(self)
        self.server_name, self.server_port = "localhost", self.server_address[1]

    # A page asks for its styles, scripts and first reads at once, and Tailscale Serve opens an
    # upstream connection for each: socketserver's backlog of 5 reset the rest (a 502, and a
    # page without its stylesheet that scrolls as one long sheet).
    request_queue_size = 128

    def server_close(self):
        batch_jobs = getattr(self, "batch_jobs", None)
        if batch_jobs is not None:
            batch_jobs.close()
        jobs = getattr(self, "termination_jobs", None)
        if jobs is not None:
            jobs.close()
        history = getattr(self, "session_history", None)
        if history is not None:
            history.stop.set()
        work = getattr(self, "work", None)
        if work is not None:
            work.close()
        push = getattr(self, "push", None)
        if push is not None:
            push.close()
        # Open event streams and conversation watchers end instead of outliving the server.
        events = getattr(self, "events", None)
        if events is not None:
            events.close()
        board = getattr(self, "board", None)
        if board is not None and hasattr(board, "close_live"):
            board.close_live()
        acp_chat = getattr(self, "acp_chat", None)
        if acp_chat is not None:
            acp_chat.close()
        manager = getattr(self, "terminals", None)
        if manager is not None and hasattr(manager, "close"):
            manager.close()
        super().server_close()


def make_server(bind, port, board, token, terminals=None, workflow=None, state_dir=STATE_DIR, max_terminals=None,
                tailscale_user=None, usage=None, automatic_work=False, push=True, hardware=None, work_list=True, cli_monitor=None, termination_worker=False,
                suggested_replies=False):
    """`usage` (usage.UsageMeter) serves /api/usage; without it the routes stay 404.
    `work_list` False answers GET /api/work as retired (the screen no longer has the tab).
    `suggested_replies` turns on POST /api/chat/suggestions (suggestions.py); off, it answers "off"."""
    if bind not in ("127.0.0.1", "::1"):
        raise ValueError("서버는 loopback에서만 실행할 수 있습니다.")
    if tailscale_user is not None and (not isinstance(tailscale_user, str) or not tailscale_user
            or len(tailscale_user) > 4096 or any(char.isspace() or ord(char) < 32 for char in tailscale_user)):
        raise ValueError("허용할 Tailscale 로그인 하나가 필요합니다.")
    from terminal import MAX_TERMINALS, TerminalManager
    server = BoardHTTPServer((bind, port), Handler)
    server.daemon_threads = True
    server.board, server.token, server.tailscale_user = board, token, tailscale_user
    server.usage = usage
    server.hardware = hardware
    server.cli_monitor = cli_monitor
    from suggestions import Suggestions
    server.suggestions = Suggestions(Path(state_dir) / "suggestions.json", enabled=suggested_replies)
    server.goals = Goals(state_dir)
    server.session_labels = SessionLabels(state_dir)
    server.preferences = BoardPreferences(state_dir)
    server.prompts = SavedPrompts(state_dir)
    server.favorite_categories = FavoriteCategories(state_dir)
    server.session_seen = SessionSeen(state_dir)
    server.session_pinned = SessionPinned(state_dir)
    server.session_openers = SessionOpeners(state_dir)
    from claude_plans import ClaudePlans
    server.claude_plans = ClaudePlans(state_dir, getattr(board, "hosts", ()), usage)
    from session_handover import SessionHandover
    server.session_handover = SessionHandover(state_dir)
    server.session_auto_closed = SessionAutoClosed(state_dir)
    server.session_user_input = SessionUserInput(state_dir)
    server.session_tidied = SessionTidied(state_dir)
    server.session_removed = SessionRemoved(state_dir)
    server.session_opened = SessionOpened(state_dir)
    server.user_input_noted = {}
    from waiting_windows import WaitingWindows
    server.waiting_windows = WaitingWindows(server)
    server.snapshot_responses = SnapshotResponses()
    server.dictation_traces = DictationTraces(state_dir)
    server.cookie_name = COOKIE + "_" + str(server.server_address[1])
    server.once, server.once_lock = ("", 0), threading.Lock()
    server.sessions, server.auth_lock = {}, threading.Lock()
    server.csrf = secrets.token_urlsafe(32)
    # Names this server process (and so its CSRF token): a client that sees another
    # bootId reads /api/capabilities again instead of sending a token from before a restart.
    server.boot_id = secrets.token_urlsafe(12)
    server.boot_at = round(time.time(), 6)
    with board.runtime_observations.lock:
        board.runtime_observations.boot_id = server.boot_id
        board.runtime_observations.records.clear()
        board.runtime_observations.failures.clear()
    server.upload_gate = threading.BoundedSemaphore(2)
    server.history_gate = threading.BoundedSemaphore(2)
    # 질문 목록 reads (one per conversation opened) never wait behind 전체 보기 or a search.
    server.questions_gate = threading.BoundedSemaphore(2)
    server.bot_conversation_gate = threading.BoundedSemaphore(2)
    server.assets = StaticAssets(WEB)
    try:
        server.terminals = terminals if terminals is not None else TerminalManager(state_dir=Path(state_dir) / "terminals", max_terminals=max_terminals or MAX_TERMINALS)
        from terminal_input import TerminalInputs
        server.terminal_inputs = TerminalInputs(state_dir)
    except BaseException:
        server.server_close()
        raise
    server.workflow = workflow if workflow is not None else Workflow(board, server.terminals, state_dir)
    server.workflow.claude_plans = server.claude_plans
    if hasattr(board, "retain_listed") and hasattr(server.workflow, "retain_listed"):
        with board.lock:
            board.retain_listed = server.workflow.retain_listed
            for host, row in board.state.items():
                if row.get("data") is not None:
                    board.retain_listed(host, row["data"])
    if hasattr(server.terminals, "preserve_before_trim"):
        server.terminals.preserve_before_trim = server.workflow.preserve_terminal_locators
    server.workflow.capture_recoveries()
    server.workflow.goals = server.goals
    server.workflow.session_pinned = server.session_pinned
    server.workflow.session_auto_closed = server.session_auto_closed
    server.workflow.session_openers = server.session_openers
    server.workflow.session_user_input = server.session_user_input
    from session_history import Histories
    server.session_history = Histories(state_dir, lambda source, args: history_rpc(server, source, args))
    server.work = WorkService(board, server.goals, state_dir)
    server.work_list = work_list
    server.workflow.work = server.work
    from bot_requests import BotRequests
    server.bot_requests = BotRequests(board.hosts, CONFIG_DIR / "bot-sources.json", state_dir)
    server.workflow.bot_requests = server.bot_requests
    from woni_bridge import WoniBridge
    server.woni = WoniBridge(board.hosts, CONFIG_DIR / "woni.json", state_dir)
    try:
        server.air15_dictation = ((Path.home() / ".local/share/ryan-recall/asr-v2/nano.py").is_file()
                                  and bool((server.woni.host() or {}).get("local")))
    except (ValueError, OSError):
        server.air15_dictation = False
    server.woni_upload_gate = threading.BoundedSemaphore(2)
    from holicii_bridge import HoliciiBridge
    server.holicii = HoliciiBridge(CONFIG_DIR / "holicii.json")
    server.beuring = HoliciiBridge(CONFIG_DIR / "beuring.json", name="뷰링이", unavailable="BEURING_UNAVAILABLE",
                                  health=True, attachments=True)
    server.beuring_upload_gate = threading.BoundedSemaphore(1)
    from chat import Chat
    server.chat = Chat(board, server.workflow, state_dir)
    server.chat.boot = (server.boot_id, server.boot_at)
    from acp_chat import AcpChat
    server.acp_chat = AcpChat(board, server.terminals, server.workflow, state_dir, SECURITY_HEADERS)
    server.acp_chat.start_watch(lambda: board.changed(force=True))
    from batch_jobs import BatchJobs
    server.batch_jobs = BatchJobs(state_dir, server.chat)
    server.termination_jobs = TerminationJobs(state_dir, lambda job, initial: run_termination_job(server, job, initial))
    from events import EventHub
    # Also announces the terminal list: what the board's terminals report, and while
    # anyone follows the stream, terminals that ended on their own.
    server.events = EventHub(board, server.chat, boot_id=server.boot_id, terminals=server.terminals)
    from push import PushService

    def push_category(host, row):
        """The list's 일반/에이전트/봇 split: only 일반 sessions notify."""
        import collector
        source = {"host": host.get("name"), "agent": row.get("agent"), "id": row.get("id"), "home": row.get("home")}
        try:
            if server.workflow.bot_request(source):
                return "bot"
        except (RuntimeError, OSError, ValueError):
            return "unknown"
        return collector.session_category(row)
    # Board.snapshot() hands the push watcher a copy of its own: its titles are set in place.
    server.push = PushService(board, state_dir, classify=push_category,
                              labels=lambda snapshot: server.session_labels.decorate(snapshot, in_place=True),
                              log_prefix=LOG_PREFIX, enabled=push, woni=server.woni.call,
                              sessions=lambda: server.acp_chat.decorate(board.snapshot()))
    if push:
        server.push.start()
    if automatic_work:
        server.work.start()
    if termination_worker:
        server.termination_jobs.start()
    server.batch_jobs.start_worker()
    return server


def issue_login_link(httpd, ttl=ONCE_TTL):
    """Arm one single-use, short-lived login code; the long-lived token never enters a URL."""
    code = secrets.token_urlsafe(24)
    with httpd.once_lock:
        httpd.once = (code, time.time() + ttl)
    return f"http://127.0.0.1:{httpd.server_address[1]}/login?once={code}"


def main(argv=None):
    from launcher_programs import MAX_TERMINALS as CEILING
    from terminal import MAX_TERMINALS
    parser = argparse.ArgumentParser(description=BRAND["title"])
    parser.add_argument("--port", type=int, default=8790)
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--hosts", default=str(DEFAULT_HOSTS))
    parser.add_argument("--interval", type=int, default=60, help="보이는 화면의 기기별 최소 수집 간격(초)")
    parser.add_argument("--max-terminals", type=int, choices=range(1, CEILING + 1), default=MAX_TERMINALS, help="동시에 유지할 보드 터미널 수(1~%d)" % CEILING)
    parser.add_argument("--local-only", action="store_true", help="이 기기만 수집·검증")
    parser.add_argument("--state-dir", type=Path, default=STATE_DIR)
    parser.add_argument("--no-live", action="store_true",
                        help="상주 수집기를 쓰지 않고 화면 요청 때만 일회성으로 수집")
    # The automatic work tab is retired: its off-screen conversation reads are opt-in.
    parser.add_argument("--auto-work", action="store_true", help="화면 밖 자동 작업 관찰을 켬(기본 꺼짐)")
    parser.add_argument("--no-auto-work", action="store_true", help="화면 밖 자동 작업 관찰을 끔(기본값, 이전 설정 호환)")
    parser.add_argument("--no-termination-worker", action="store_true", help="종료 결과 자동 재확인을 끔(검수용)")
    parser.add_argument("--no-history-retention", action="store_true", help="대화 자동 보존·정리 실행을 끔(검수용 서버 등)")
    parser.add_argument("--no-push", action="store_true", help="폰 알림을 끔(구독이 있어도 화면 밖 수집과 발송을 하지 않음)")
    parser.add_argument("--tailscale-user-file", type=Path,
                        help="비공개 파일에 적힌 Tailscale 사용자에게 HTTPS Serve 자동 인증 허용")
    parser.add_argument("--open", action="store_true",
                        help=f"{ONCE_TTL // 60}분 동안 한 번만 쓸 수 있는 로그인 링크를 표준 출력에 표시")
    args = parser.parse_args(argv)
    if args.bind != "127.0.0.1":
        parser.error("127.0.0.1만 허용합니다. 원격 접속은 Tailscale Serve를 사용하세요.")
    try:
        config = settings.load()
        for folder in dict.fromkeys((CONFIG_DIR, TOKEN_FILE.parent)):
            settings.safe_path(folder, directory=True, private=True, allow_missing=True)
        args.state_dir = settings.safe_path(args.state_dir, directory=True, private=True, allow_missing=True)
        for filename in ("snapshot.json", "conversations.json"):
            settings.safe_path(args.state_dir / filename, private=True, allow_missing=True)
        tailscale_user = load_tailscale_user(args.tailscale_user_file) if args.tailscale_user_file else None
        hosts = load_hosts(args.hosts)
        token = load_token()
        # The page, manifest and worker carry this installation's names: fail before serving.
        StaticAssets(WEB).check()
    except ValueError as exc:
        parser.error(str(exc))
    if args.local_only:
        hosts = [h for h in hosts if h["local"]]
    # A monitoring-only machine never reaches the board: no sessions, launches or notices.
    board = Board([h for h in hosts if not h.get("monitorOnly")], max(args.interval, 60), state_dir=args.state_dir,
                  live=not args.no_live)
    meter = None
    if config["usage"] is not None:
        from usage import UsageMeter
        credit = None
        if "creditHelper" in config["usage"]:
            from usage_credit import CreditMeter
            credit = CreditMeter(config["usage"], Path(args.state_dir) / "usage-credit.json" if args.state_dir else None)
        meter = UsageMeter(config["usage"], history=Path(args.state_dir) / "usage-history.jsonl" if args.state_dir else None, credit=credit)
    hardware = None
    if config["hardware"] is not None:
        from hardware_monitor import HardwareMonitor
        hardware = HardwareMonitor(hosts, lambda host: run_hardware(host, args.state_dir),
                                   interval=config["hardware"]["intervalSeconds"],
                                   manual_interval=config["hardware"]["manualIntervalSeconds"],
                                   editor=lambda host, edit: run_hardware(host, args.state_dir, timeout=16, policy_edit=edit))
    from cli_monitor import CliMonitor
    cli_monitor = CliMonitor(hosts, lambda host: run_cli_status(host, args.state_dir))
    httpd = make_server(args.bind, args.port, board, token, state_dir=args.state_dir,
                        max_terminals=args.max_terminals, tailscale_user=tailscale_user, usage=meter, hardware=hardware,
                        cli_monitor=cli_monitor, termination_worker=not args.no_termination_worker,
                        automatic_work=args.auto_work and not args.no_auto_work, push=not args.no_push,
                        work_list=args.auto_work and not args.no_auto_work, suggested_replies=config["suggestedReplies"])
    collecting = "화면을 열 때와 알림을 받는 기기가 있을 때 수집합니다." if not args.no_push else "화면을 열 때만 수집합니다."
    print(f"{LOG_PREFIX}: http://127.0.0.1:{args.port}/ · {collecting}"
          f" · board-start {httpd.boot_id} {httpd.boot_at:.6f}", file=sys.stderr, flush=True)
    if args.open:
        print(issue_login_link(httpd), flush=True)
        print(f"표준 출력의 일회용 로그인 링크를 {ONCE_TTL // 60}분 안에 개인 브라우저에서 여세요. 한 번만 사용할 수 있습니다.",
              file=sys.stderr)
    if args.state_dir:
        # From here every line this process logs waits for a rotation of its file in progress.
        sys.stdout, sys.stderr = LogStream(sys.stdout), LogStream(sys.stderr)
        threading.Thread(target=rotate_logs_forever, args=(args.state_dir,), daemon=True,
                         name=THREAD_PREFIX + "-logs").start()
    httpd.workflow.start_hold_sweep()
    collect_local_once(board)
    if not args.no_history_retention:
        httpd.session_history.start(lambda: history_candidates(httpd))
    if meter is not None:
        meter.start_sampling()
        if meter.credit:
            meter.credit.start()
        if meter.second_credit:
            meter.second_credit.start()
        if meter.api_credit:
            meter.api_credit.start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
