"""Persistent tmux terminals with bounded, in-memory PTY output.

Only trusted server code supplies commands. Browser clients use opaque IDs. Closing
an HTTP connection or this process never kills the command owned by tmux.
"""
from __future__ import annotations

import base64
import copy
from contextlib import contextmanager, nullcontext
import fcntl
import json
import math
import os
from pathlib import Path, PureWindowsPath
import pty
import re
import secrets
import select
import shlex
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import termios
import threading
import time
import uuid

try:
    import instance
except ModuleNotFoundError as missing:
    # `python3 -I terminal.py --launch` inside tmux runs only _launch(), which needs no names.
    if missing.name != "instance":
        raise
    instance = None

ID = re.compile(r"^[0-9a-f]{32}$")
SOCKET = re.compile(r"^[A-Za-z0-9_-]{1,60}$")
BUFFER_LIMIT = 1024 * 1024
# A read with new output answers no sooner than this after it began, or once this much gathered
# (TerminalSession.read): a streaming screen was dozens of reads a second.
READ_GATHER_SECONDS = 0.08
INTERACTIVE_GATHER_SECONDS = 0.012
INTERACTIVE_WINDOW_SECONDS = 0.25
READ_GATHER_BYTES = 32 * 1024
INPUT_LIMIT = 32 * 1024
MAX_TERMINALS = 16
# A board connection to an existing session left unused this long may be released
# for a new terminal; the session itself keeps running.
RELEASE_IDLE = 60
# Unused this long, a Claude connection is closed even with room to spare; sending to the
# session (or 질문 불러오기) attaches it again.
CLOSE_IDLE = 600
# A 새 세션 terminal left at its launcher's menu (nothing chosen, nothing typed), or showing
# Claude's agent view, is closed after this long unused (Terminals.idle_launchers). One that
# runs Claude, Codex or an SSH connection never is; nor is one whose program was not read
# within LAUNCHER_PROGRAM_FRESH (the board reads it every minute or five).
LAUNCHER_MENU_IDLE = 600
LAUNCHER_AGENTS_IDLE = 1800
LAUNCHER_PROGRAM_FRESH = 900
# A Codex connection (attach) unused this long may be closed when its session is not working
# or waiting (Terminals.idle_codex_attaches): only the board's TUI client ends, the thread
# stays on its project's server. It is never closed just to make room (_release_idle).
CODEX_ATTACH_IDLE = 1800
# A terminal that runs its own CLI (RUN_MODES: Claude, Codex, or a session on another host over
# SSH) unused this long is named for a screen check (Terminals.idle_runs): the board closes it
# only when it rests at an empty prompt and the session it names is not at work.
RUN_IDLE = 3 * 3600
# A run of Claude Code is the session itself: closing its tmux ends the process and it leaves
# `claude agents`. The board's own sweep (server close_idle_runs) leaves a pinned session's run
# alone and closes another Claude run only after this long both unused and without a message,
# with nothing left in its background; a closed one can be opened again from its transcript
# (세션 다시 열기). idle_runs' own default stays RUN_IDLE.
CLAUDE_RUN_IDLE = 6 * 3600
# A bot's window whose answer is recorded waits for nobody (Terminals.idle_bot_runs).
BOT_KEY = "gideon:"
BOT_DONE_IDLE = 900
RUN_MODES = ("new-session", "resume", "handoff", "transfer")
ACTIVITY_SAVE_INTERVAL = 30
ACTIVITY_RECONNECT_GRACE = 300
# After a look on other tmux servers told nothing (_elsewhere), the next one waits this long.
LOOK_AGAIN_SECONDS = 600
# Closed rows kept, the oldest forgotten first. The user's own closes are kept longer:
# they stop an automatic resume of that session. Any other close is history only.
CLOSED_KEEP = 40
USER_CLOSED_KEEP = 200
# A closed terminal's last output stays readable this long; then its buffer is freed,
# and only rows closed at least this long are forgotten.
CLOSED_OUTPUT_SECONDS = 1800
# Ids of forgotten rows kept for their input receipts to be pruned (take_forgotten).
FORGOTTEN_LIMIT = 1000
HISTORY_LIMIT = 20000
SCROLL_LIMIT = 200
WHEEL_LIMIT = 40
KEY_NAMES = frozenset(("Up", "Down", "Tab", "Enter", "Escape"))
KEY_LIMIT = 40
# Evaluated by tmux immediately before dispatch. A launcher's own pane PID can
# stay alive after its foreground Claude child has exited or left the tty.
CLAUDE_FOREGROUND = """
kill -0 "$1" 2>/dev/null || exit 1
fields=$(/bin/ps -p "$1" -o tty=,pgid=,tpgid=,stat=) || exit 1
tty=${2#/dev/}
set -f
set -- $fields
[ "$#" -eq 4 ] && [ "$1" = "$tty" ] && [ "$2" -gt 0 ] && [ "$2" = "$3" ] || exit 1
case "$4" in [TtZ]*) exit 1;; esac
"""
# One display-message call; scroll_position is empty outside copy-mode, so the
# fields are split on an explicit separator rather than on whitespace.
PANE_FORMAT = ("#{alternate_on}|#{mouse_any_flag}|#{mouse_sgr_flag}|#{pane_width}|#{pane_height}"
               "|#{pane_in_mode}|#{scroll_position}|#{history_size}")
PANE_FIELDS = ("alternate", "mouse", "sgr", "width", "height", "inMode", "position", "history")
def socket_dir():
    """Where tmux keeps this user's server sockets (`-L name`). A socket file stays after its
    server ends (tmux 3.7): whoever ends a server it started removes the file too."""
    return Path(os.environ.get("TMUX_TMPDIR") or "/tmp") / ("tmux-%d" % os.getuid())


def socket_live(path):
    """Whether a tmux server answers on the socket file `path` (a refused connection: none)."""
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    probe.settimeout(0.5)
    try:
        probe.connect(str(path))
        return True
    except OSError:
        return False
    finally:
        probe.close()


DEFAULT_STATE = instance.path("stateDir") / "terminals" if instance is not None else None
# The board's own tmux server (`tmux -L <name>`); each saved row records the socket it was
# created on, so a renamed socket never turns live sessions into closed records.
DEFAULT_SOCKET = instance.current()["names"]["tmuxSocket"] if instance is not None else None
LOG_PREFIX = instance.current()["brand"]["logPrefix"] if instance is not None else None


class InputNotSent(RuntimeError):
    """tmux refused the paste before any byte reached the CLI."""


class ClaudePaneUnavailable(InputNotSent):
    def __init__(self, message="연결된 Claude 창을 확인하지 못해 보내지 않았습니다. 터미널에서 직접 입력해 주세요."):
        super().__init__(message)


class ClaudeSubmitNotStarted(RuntimeError):
    """The body was pasted, and the guarded submit Enter was refused."""
    def __init__(self):
        super().__init__("Claude 창에 본문은 붙여넣었지만 제출 Enter는 보내지 않았습니다. 다시 붙여넣기 전에 터미널을 확인해 주세요.")


CLAUDE_SYNC_UNAVAILABLE = "tmux 창의 pane 동기화를 끈 뒤 웹 입력을 다시 시도해 주세요."


def launcher_claude(metadata):
    return (metadata.get("mode") == "new-session"
            and (metadata.get("nativeSource") or {}).get("agent") == "claude")


def _metadata(value):
    if not isinstance(value, dict):
        raise ValueError("터미널 정보가 올바르지 않습니다.")
    for key, item in value.items():
        if not isinstance(key, str):
            raise ValueError("터미널 정보가 올바르지 않습니다.")
        if key not in ("nativeSource", "chatSource"):
            if not isinstance(item, (str, int, bool, type(None))):
                raise ValueError("터미널 정보가 올바르지 않습니다.")
            continue
        required = {"host", "agent", "id", "home", "cwd"}
        if (not isinstance(item, dict) or not required <= item.keys()
                or not item.keys() <= required | {"kind", "sessionId"}
                or any(not isinstance(v, (str, type(None))) for v in item.values())
                or not re.fullmatch(r"[A-Za-z0-9_.-]{1,40}", item.get("host") or "")
                or item.get("agent") not in ("codex", "claude")
                or not isinstance(item.get("cwd"), str)
                or not (item["cwd"].startswith("/") or PureWindowsPath(item["cwd"]).is_absolute())
                or "\0" in item["cwd"] or len(item["cwd"].encode()) > 4096
                or item.get("kind") not in (None, "interactive", "background")):
            raise ValueError("Native 세션 정보가 올바르지 않습니다.")
        if item["agent"] == "codex":
            try:
                valid_id = str(uuid.UUID(item["id"])) == item["id"]
            except (ValueError, TypeError, AttributeError):
                valid_id = False
            valid_home = re.fullmatch(r"(?:\.codex(?:-[A-Za-z0-9_-]{1,40})?|\.codex-router/[0-9a-f]{16})", item["home"] or "")
        else:
            valid_id = re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{3,127}", item["id"] or "")
            valid_home = item["home"] in (None, ".claude")
        if (not valid_id or not valid_home or ("sessionId" in item and
                (item["agent"] != "claude" or not re.fullmatch(r"[0-9A-Za-z-]{8,64}", item["sessionId"] or "")))):
            raise ValueError("Native 세션 정보가 올바르지 않습니다.")
    if len(json.dumps(value, ensure_ascii=False).encode()) > 8192:
        raise ValueError("터미널 정보가 너무 큽니다.")
    return copy.deepcopy(value)


def _private_directory(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink() or path.stat().st_uid != os.getuid():
        raise ValueError("터미널 상태 경로가 안전하지 않습니다.")
    path.chmod(0o700)


def _private_json(path, value):
    temporary = path.with_name(path.name + "." + secrets.token_hex(6) + ".tmp")
    fd = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(str(temporary), str(path))
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


class TerminalsFull(RuntimeError):
    """Every terminal the board may keep open is open, and none was a spare connection."""


class _Terminal:
    def __init__(self, record, buffer_limit):
        self.record = record
        self.limit = buffer_limit
        self.output = bytearray()
        self.offset = 0
        self.condition = threading.Condition()
        self.interactive_until = 0.0
        self.io_lock = threading.Lock()
        self.process = None
        self.fd = None
        self.tty = None
        self.generation = 0
        self.alive = not record.get("closed", False)
        # When this process saw it close (monotonic); a row loaded closed closed long ago.
        self.closed_at = None if self.alive else float("-inf")
        self.epoch = secrets.token_hex(16)
        self.bracketed_paste = None
        self.mode_tail = b""
        self.scrolled = False
        # Set when a new attach client starts: the first input then also leaves any
        # copy-mode, whose in-memory flag a gateway restart would have lost.
        self.attached_fresh = False
        # Last actual browser use. The manager restores its age from activity.json;
        # reconnect_until protects returning browsers without resetting that age.
        self.touched = time.monotonic()
        self.last_used_at = int(time.time())
        self.reconnect_until = 0
        self.work_at = 0  # host message time, never the time a reader saw it
        self.use_recorded = False  # its age came from activity.json, not from this start

    def interactive(self):
        with self.condition:
            self.interactive_until = time.monotonic() + INTERACTIVE_WINDOW_SECONDS
            self.condition.notify_all()

    def append(self, data):
        with self.condition:
            modes = self.mode_tail + data
            for match in re.finditer(rb"\x1b(?:c|\[\?([0-9;]{1,64})([hl]))", modes):
                if match.group(1) is None:
                    self.bracketed_paste = False
                elif b"2004" in match.group(1).split(b";"):
                    self.bracketed_paste = match.group(2) == b"h"
            self.mode_tail = modes[-72:]
            self.output.extend(data)
            self.offset += len(data)
            if len(self.output) > self.limit:
                del self.output[:-self.limit]
            self.condition.notify_all()

    def read(self, after, wait, epoch=None, *, binary=False):
        started = time.monotonic()
        deadline = started + wait
        with self.condition:
            changed_epoch = epoch is not None and epoch != self.epoch
            while after == self.offset and self.alive and not changed_epoch:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self.condition.wait(remaining)
            # A TUI drawing streams in many small writes, and a reader asks again at once: new
            # output gathers until READ_GATHER_SECONDS from this read's start (or a buffer's
            # worth), so a stream is a few reads a second, not dozens. A read that waited long
            # (a key's echo) is past that and answers at once.
            gather = min(started + READ_GATHER_SECONDS, deadline)
            while (self.alive and not changed_epoch and self.offset - len(self.output) <= after < self.offset
                   and self.offset - after < READ_GATHER_BYTES):
                now = time.monotonic()
                if now < self.interactive_until:
                    gather = min(gather, started + INTERACTIVE_GATHER_SECONDS)
                remaining = gather - now
                if remaining <= 0:
                    break
                self.condition.wait(remaining)
            start = self.offset - len(self.output)
            reset = changed_epoch or after < start or after > self.offset
            begin = start if reset else after
            data = bytes(self.output[begin - start:])
            return {"after": self.offset, "data": data if binary else base64.b64encode(data).decode("ascii"),
                    "reset": reset, "alive": self.alive, "epoch": self.epoch,
                    **({"bracketedPaste": self.bracketed_paste} if self.bracketed_paste is not None else {})}


class TerminalManager:
    def __init__(self, state_dir=None, socket_name=None, tmux=None,
                 max_terminals=MAX_TERMINALS, buffer_limit=BUFFER_LIMIT):
        socket_name = DEFAULT_SOCKET if socket_name is None else socket_name
        if not isinstance(socket_name, str) or not SOCKET.fullmatch(socket_name):
            raise ValueError("터미널 소켓 이름이 올바르지 않습니다.")
        self.tmux = tmux or shutil.which("tmux")
        self.socket_name = socket_name
        self.state_dir = Path(state_dir) if state_dir is not None else DEFAULT_STATE
        _private_directory(self.state_dir)
        self.state_path = self.state_dir / "sessions.json"
        self.activity_path = self.state_dir / "activity.json"
        self._activity_flushed = time.monotonic()
        self._activity_persistence_available = True
        self.max_terminals = max_terminals
        self.buffer_limit = buffer_limit
        self.lock = threading.RLock()
        self.terminals = {}
        self.reservations = set()
        self._closed = False
        self._warned = set()
        # Unrecorded rows looked for on this user's other tmux servers (_elsewhere), once each,
        # and when to look again after a look that told nothing (a server that does not answer
        # holds the listing for its timeout, so not on every listing).
        self._looked = set()
        self._look_again = 0.0
        self.socket_dir = socket_dir()
        # One list-sessions answer for the _exists calls of a listing (_listing), as
        # (thread ident, names): only the listing thread uses it.
        self._live = None
        # Rows _trim_closed forgot whose input receipts may remain (take_forgotten).
        self._forgotten = []
        # Told (without arguments) when a terminal is created, closed, attached or
        # detached. They may run under self.lock: a listener never calls back in here.
        self._listeners = []
        lock_path = self.state_dir / ".lock"
        try:
            self._lock_fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            if os.fstat(self._lock_fd).st_uid != os.getuid():
                raise OSError("unsafe lock owner")
            os.fchmod(self._lock_fd, 0o600)
            fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            if hasattr(self, "_lock_fd"):
                os.close(self._lock_fd)
            raise RuntimeError("다른 보드가 같은 터미널 상태 경로를 사용 중이거나 경로가 안전하지 않습니다.") from None
        try:
            self._load()
            try:
                self._load_activity()
            except (OSError, ValueError, RuntimeError):
                # This optional usage ledger is not a native identity/control
                # receipt. Keep the board available and preserve the bad file.
                self._activity_persistence_available = False
                for item in self.terminals.values():
                    item.reconnect_until = time.monotonic() + ACTIVITY_RECONNECT_GRACE
                sys.stderr.write("터미널 사용 기록을 읽지 못해 이번 시작 시점부터 미사용 시간을 확인합니다. 기존 파일은 유지합니다.\n")
        except BaseException:
            os.close(self._lock_fd)
            raise

    def add_listener(self, callback):
        self._listeners.append(callback)

    def remove_listener(self, callback):
        self._listeners.remove(callback)

    def _changed(self):
        """The terminal list may have changed; a listener's failure never fails the change."""
        for callback in list(self._listeners):
            try:
                callback()
            except Exception:
                pass

    def _command(self, *args):
        if not self.tmux:
            raise RuntimeError("tmux가 설치되어 있지 않습니다.")
        return [self.tmux, "-L", self.socket_name, "-f", "/dev/null"] + list(args)

    def _run(self, *args, stdout=subprocess.DEVNULL, **kwargs):
        if "input" not in kwargs:
            kwargs["stdin"] = subprocess.DEVNULL
        try:
            return subprocess.run(self._command(*args),
                                  stdout=stdout, stderr=subprocess.DEVNULL,
                                  timeout=10, **kwargs)
        except (OSError, subprocess.TimeoutExpired):
            raise RuntimeError("터미널 실행기에 연결하지 못했습니다.") from None

    def _foreign(self, terminal):
        """True for a row created on another tmux socket: this board cannot see or end it."""
        socket = terminal.record.get("socket")
        return socket is not None and socket != self.socket_name

    @staticmethod
    def _unrecorded(terminal):
        """A row saved before sockets were recorded: its socket is not known yet. It is
        looked up on this board's socket and joins it only once found there."""
        return "socket" not in terminal.record

    def _elsewhere(self, terminal):
        """Whether an unrecorded row's tmux session runs on another live tmux server of this
        user (an earlier socket name): True, False, or None when that cannot be told."""
        name = terminal.record.get("name")
        if not self.tmux or not isinstance(name, str) or not name:
            return None
        try:
            paths = [path for path in self.socket_dir.iterdir() if path.name != self.socket_name]
        except FileNotFoundError:
            return False  # No socket folder: no tmux server of this user runs.
        except OSError:
            return None
        for path in paths:
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue  # Its socket went meanwhile.
            except OSError:
                return None
            if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid() or not SOCKET.fullmatch(path.name):
                continue
            if not socket_live(path):
                continue
            try:
                found = subprocess.run([self.tmux, "-L", path.name, "has-session", "-t", "=" + name],
                                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=3)
            except (OSError, subprocess.SubprocessError):
                return None
            if found.returncode == 0:
                return True
            said = found.stderr.decode("utf-8", "replace")
            if "can't find session" not in said and "no server running" not in said:
                return None  # Not an answer about the session (another tmux version, an error).
        return False

    def _unrecorded_message(self):
        return ("이 터미널은 소켓 기록 없이 저장됐고 현재 tmux 소켓(%s)에서 찾지 못했습니다. "
                "이전 소켓 이름에서 열린 터미널일 수 있어 종료로 기록하지 않았습니다." % self.socket_name)

    def _adopt(self, terminal):
        """Record this socket on an unrecorded row found on it; the caller holds self.lock."""
        if not self._unrecorded(terminal):
            return
        terminal.record["socket"] = self.socket_name
        try:
            self._save()
        except (ValueError, RuntimeError, OSError):
            terminal.record.pop("socket", None)
            raise

    def _exists(self, terminal):
        if terminal.record.get("closed", False) or self._foreign(terminal):
            return False
        live = self._live
        if live is not None and live[0] == threading.get_ident():
            return terminal.record["name"] in live[1]
        return self._run("has-session", "-t", "=" + terminal.record["name"]).returncode == 0

    def _live_names(self):
        """The session names on this board's tmux socket, in one call. None when the answer
        is unclear: each terminal is then asked on its own (has-session), as before."""
        try:
            done = subprocess.run(self._command("list-sessions", "-F", "#{session_name}"),
                                  stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, timeout=10)
        except (OSError, RuntimeError, subprocess.TimeoutExpired):
            return None
        if done.returncode == 0:
            return set(done.stdout.decode("utf-8", "replace").split())
        message = done.stderr.decode("utf-8", "replace")
        # No server on the socket (or no socket yet) is no sessions.
        if "no server running" in message or "No such file or directory" in message:
            return set()
        return None

    @contextmanager
    def _listing(self):
        """Answer the _exists calls inside from one list-sessions call instead of one tmux
        process per terminal, all while self.lock is held; the caller holds self.lock."""
        if self._live is not None or not any(not t.record.get("closed", False) and not self._foreign(t)
                                             for t in self.terminals.values()):
            yield
            return
        names = self._live_names()
        self._live = None if names is None else (threading.get_ident(), names)
        try:
            yield
        finally:
            self._live = None

    def _load(self):
        if not self.state_path.exists():
            return
        if self.state_path.is_symlink() or self.state_path.stat().st_uid != os.getuid():
            raise ValueError("터미널 상태 파일이 안전하지 않습니다.")
        self.state_path.chmod(0o600)
        try:
            rows = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise RuntimeError("터미널 상태 파일을 읽지 못했습니다.") from None
        if not isinstance(rows, list):
            raise RuntimeError("터미널 상태 파일 형식이 올바르지 않습니다.")
        for row in rows:
            if (not isinstance(row, dict) or not ID.fullmatch(str(row.get("id", "")))
                    or row.get("name") != "sb-" + row["id"] or not isinstance(row.get("key"), str)
                    or not isinstance(row.get("metadata"), dict)
                    or ("closed" in row and not isinstance(row["closed"], bool))
                    or ("closedReason" in row and row["closedReason"] not in ("user", "connection_ended", "released"))
                    or ("closedAt" in row and type(row["closedAt"]) is not int)
                    or ("socket" in row and (not isinstance(row["socket"], str)
                                             or not SOCKET.fullmatch(row["socket"])))):
                raise RuntimeError("터미널 상태 파일 형식이 올바르지 않습니다.")
            try:
                row["metadata"] = _metadata(row["metadata"])
            except ValueError:
                raise RuntimeError("터미널 상태 파일 형식이 올바르지 않습니다.") from None
            # A row without "socket" was saved before sockets were recorded. It is not
            # given this socket here: it may belong to the socket of an earlier name.
            self.terminals[row["id"]] = _Terminal(row, self.buffer_limit)

    def _save(self):
        _private_json(self.state_path, [t.record for t in self.terminals.values()])

    def _load_activity(self):
        try:
            fd = os.open(str(self.activity_path), os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            data = {"version": 1, "lastUsed": {}}
        except OSError:
            raise ValueError("터미널 사용 기록 경로가 안전하지 않습니다.") from None
        else:
            with os.fdopen(fd, encoding="utf-8") as stream:
                info = os.fstat(stream.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                        or info.st_nlink != 1 or info.st_size > 2 * 1024 * 1024):
                    raise ValueError("터미널 사용 기록 경로가 안전하지 않습니다.")
                os.fchmod(stream.fileno(), 0o600)
                try:
                    data = json.load(stream)
                except ValueError:
                    raise RuntimeError("터미널 사용 기록을 읽지 못했습니다.") from None
        if (not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1
                or not isinstance(data.get("lastUsed"), dict) or len(data["lastUsed"]) > 10000
                or any(not isinstance(key, str) or not ID.fullmatch(key) or type(stamp) is not int or stamp < 0
                       for key, stamp in data["lastUsed"].items())):
            raise ValueError("터미널 사용 기록 형식이 올바르지 않습니다.")
        now, wall, seed = time.monotonic(), int(time.time()), False
        for identifier, item in self.terminals.items():
            stamp = data["lastUsed"].get(identifier)
            item.use_recorded = stamp is not None
            if stamp is None:
                stamp = wall; seed = True
            item.last_used_at = min(stamp, wall)
            item.touched = now - max(0, wall - stamp)
            if not item.record.get("closed", False):
                item.reconnect_until = now + ACTIVITY_RECONNECT_GRACE
        if seed or not self.activity_path.exists():
            self._persist_activity(force=True)

    def _persist_activity(self, force=False):
        if not self._activity_persistence_available:
            return
        now = time.monotonic()
        if not force and now - self._activity_flushed < ACTIVITY_SAVE_INTERVAL:
            return
        self._activity_flushed = now
        try:
            _private_json(self.activity_path, {"version": 1, "lastUsed": {
                identifier: item.last_used_at for identifier, item in self.terminals.items()}})
        except (OSError, ValueError, RuntimeError):
            pass  # Housekeeping persistence never blocks a live input/read.

    def observe_work(self, terminal_id, messages):
        """Cache only the newest instruction/reply timestamp, independent of view activity."""
        stamp = max((m["ts"] for m in messages if isinstance(m, dict)
                     and m.get("role") in ("user", "assistant") and type(m.get("ts")) in (int, float)
                     and 0 < m["ts"] <= time.time()), default=0)
        with self.lock:
            item = self.terminals.get(terminal_id)
            if item and item.record["metadata"].get("mode") in RUN_MODES:
                item.work_at = max(item.work_at, stamp)

    @staticmethod
    def _work_idle(terminal, now):
        age = now - terminal.touched
        if terminal.work_at:
            age = min(age, time.time() - terminal.work_at)
        return max(0, age)

    @staticmethod
    def _idle_seconds(terminal, now, recorded=False):
        """`recorded`: a use on record before a restart is believed at once. A browser that kept
        its terminal open until then left a stamp at most ACTIVITY_SAVE_INTERVAL old."""
        return 0 if now < terminal.reconnect_until and not (recorded and terminal.use_recorded) else TerminalManager._work_idle(terminal, now)

    @staticmethod
    def _public(terminal):
        # A reply can finish well after the last input. Passive observation never resets the clock.
        idle = int(TerminalManager._work_idle(terminal, time.monotonic())) if isinstance(terminal.touched, (int, float)) else None
        return {**copy.deepcopy(terminal.record["metadata"]), "id": terminal.record["id"], "key": terminal.record["key"],
                "metadata": copy.deepcopy(terminal.record["metadata"]), "alive": terminal.alive,
                "closed": terminal.record.get("closed", False), "closedReason": terminal.record.get("closedReason"),
                "closedAt": terminal.record.get("closedAt"), "idleSeconds": idle, "lastUsedAt": terminal.last_used_at}

    def _get(self, terminal_id):
        if self._closed:
            raise RuntimeError("터미널 연결 관리자가 종료되었습니다.")
        if not isinstance(terminal_id, str) or not ID.fullmatch(terminal_id):
            raise ValueError("터미널 ID가 올바르지 않습니다.")
        terminal = self.terminals.get(terminal_id)
        if terminal is None:
            raise KeyError("터미널을 찾을 수 없습니다.")
        return terminal

    def _use(self, terminal_id, *, viewing=False):
        """A terminal a browser reads, types into or resizes; marks it recently used."""
        terminal = self._get(terminal_id)
        if viewing:
            meta = terminal.record["metadata"]
            if meta.get("mode") in RUN_MODES and (meta.get("mode") != "new-session" or
                                                  meta.get("program") in ("claude", "codex", "ssh")):
                return terminal
        now = time.monotonic()
        first_after_idle = now - terminal.touched >= ACTIVITY_SAVE_INTERVAL
        terminal.touched = now
        terminal.last_used_at = int(time.time())
        terminal.reconnect_until = 0
        self._persist_activity(force=first_after_idle)
        return terminal

    @contextmanager
    def reserve(self, key):
        """Reserve capacity before a launch can submit its first model input."""
        with self.lock:
            if self._closed:
                raise RuntimeError("터미널 연결 관리자가 종료되었습니다.")
            taken = key in self.reservations
            if taken or not self._make_room(len(self.reservations), key):
                live = sum(self._exists(t) for t in self.terminals.values())
                raise (RuntimeError if taken else TerminalsFull)("열린 터미널 %d개가 가득 찼습니다. 세션 목록의 '터미널'에서 쓰지 않는 "
                                   "터미널을 닫은 뒤 다시 실행해 주세요." % live)
            self.reservations.add(key)
        try:
            yield
        finally:
            with self.lock:
                self.reservations.discard(key)

    def create(self, key, argv, cwd, env, metadata=None):
        """Create once per stable key; a dead saved command is never rerun implicitly."""
        if not isinstance(key, str) or not key or len(key) > 1024:
            raise ValueError("터미널 키가 올바르지 않습니다.")
        if (not isinstance(argv, (list, tuple)) or not argv
                or any(not isinstance(arg, str) or "\0" in arg for arg in argv)
                or not os.path.isabs(argv[0])):
            raise ValueError("터미널 명령이 올바르지 않습니다.")
        if not isinstance(cwd, (str, Path)) or not Path(cwd).is_absolute() or not Path(cwd).is_dir():
            raise ValueError("작업 경로가 올바르지 않습니다.")
        if (not isinstance(env, dict) or any(not isinstance(k, str) or not isinstance(v, str)
                or not k or "=" in k or "\0" in k or "\0" in v for k, v in env.items())):
            raise ValueError("터미널 환경이 올바르지 않습니다.")
        metadata = _metadata({} if metadata is None else metadata)
        with self.lock:
            if self._closed:
                raise RuntimeError("터미널 연결 관리자가 종료되었습니다.")
            for terminal in self.terminals.values():
                if terminal.record["key"] == key:
                    if self._foreign(terminal):
                        raise RuntimeError(self._foreign_message(terminal))
                    terminal.alive = self._exists(terminal)
                    if not terminal.alive:
                        if self._unrecorded(terminal) and not terminal.record.get("closed", False):
                            raise RuntimeError(self._unrecorded_message())
                        raise RuntimeError("이 터미널의 CLI가 종료되었습니다. 새 작업으로 시작하세요.")
                    self._adopt(terminal)
                    self._attach(terminal)
                    self._use(terminal.record["id"])
                    return self._public(terminal)
            if not self._make_room(len(self.reservations - {key}), key):
                raise RuntimeError("열 수 있는 터미널 수를 초과했습니다.")
            terminal_id = secrets.token_hex(16)
            record = {"id": terminal_id, "name": "sb-" + terminal_id, "key": key,
                      "metadata": dict(metadata), "socket": self.socket_name}
            terminal = _Terminal(record, self.buffer_limit)
            terminal.touched = time.monotonic()
            launch_path = self.state_dir / (terminal_id + ".launch.json")
            launch_env = dict(env)
            launch_env.setdefault("TERM", "xterm-256color")
            _private_json(launch_path, {"argv": list(argv), "cwd": str(cwd), "env": launch_env})
            try:
                # The option applies to panes created after it, so it precedes new-session
                # in one command list on this board-only tmux socket.
                done = self._run("set-option", "-g", "history-limit", str(HISTORY_LIMIT), ";",
                                 "new-session", "-d", "-s", record["name"], "-c", str(cwd),
                                 "-x", "120", "-y", "30",
                                 sys.executable, "-I", str(Path(__file__).resolve()),
                                 "--launch", str(launch_path))
                if done.returncode != 0:
                    raise RuntimeError("터미널을 시작하지 못했습니다.")
                self.terminals[terminal_id] = terminal
                self._save()
                if not self._started(terminal, launch_path):
                    terminal.alive = False
                    launch_path.unlink(missing_ok=True)
                    raise RuntimeError("CLI가 시작 직후 종료되었거나 실행하지 못했습니다.")
                self._attach(terminal)
            except BaseException:
                # A successfully started tmux command remains available after a gateway error.
                if terminal_id not in self.terminals:
                    launch_path.unlink(missing_ok=True)
                raise
            self._persist_activity(force=True)
            return self._public(terminal)

    def _started(self, terminal, launch_path):
        # The envelope disappears immediately before exec. This checks process
        # startup only; authentication and the model connection remain native CLI UI.
        deadline = time.monotonic() + 3
        while launch_path.exists():
            if not self._exists(terminal) or time.monotonic() >= deadline:
                return False
            time.sleep(0.02)
        time.sleep(0.075)
        return self._exists(terminal)

    def _attach(self, terminal):
        with terminal.io_lock:
            if terminal.record.get("closed", False):
                terminal.alive = False
                return
            if terminal.process is not None and terminal.process.poll() is None:
                return
            if not self._exists(terminal):
                terminal.alive = False
                return
            self._configure(terminal)
            # A copy-mode left behind by an earlier gateway would capture the keys.
            self._cancel_mode(terminal)
            attach_env = dict(os.environ)
            attach_env.pop("TMUX", None)
            attach_env.pop("TMUX_PANE", None)
            attach_env["TERM"] = "xterm-256color"
            master, slave = pty.openpty()
            try:
                terminal.tty = os.ttyname(slave)
                fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 120, 0, 0))
                process = subprocess.Popen(self._command("attach-session", "-t", "=" + terminal.record["name"]),
                                           stdin=slave, stdout=slave, stderr=slave,
                                           env=attach_env, start_new_session=True, close_fds=True)
            except BaseException as exc:
                os.close(master)
                if isinstance(exc, OSError):
                    raise RuntimeError("터미널 화면을 연결하지 못했습니다.") from None
                raise
            finally:
                os.close(slave)
            terminal.process, terminal.fd = process, master
            terminal.generation += 1
            generation = terminal.generation
            terminal.alive = True
            terminal.attached_fresh = True
            threading.Thread(target=self._reader, args=(terminal, process, master, generation), daemon=True).start()
        self._changed()

    def _configure(self, terminal):
        # No prefix key: Ctrl+B (and every key after it) belongs to the CLI, never to this
        # board's own tmux client, which Ctrl+B d would otherwise detach.
        target = self._pane_target(terminal)
        done = self._run("set-option", "-t", target, "status", "off", ";",
                         "set-option", "-t", target, "prefix", "None", ";",
                         "set-option", "-t", target, "prefix2", "None")
        if done.returncode != 0:
            raise RuntimeError("터미널 화면 설정을 적용하지 못했습니다.")

    def _reader(self, terminal, process, descriptor, generation):
        try:
            poller = select.poll()
            poller.register(descriptor, select.POLLIN)
            while True:
                if not poller.poll(500):
                    if process.poll() is not None:
                        break
                    continue
                chunk = os.read(descriptor, 65536)
                if not chunk:
                    break
                terminal.append(chunk)
        except (OSError, ValueError):
            pass
        finally:
            try:
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.terminate()
                    try:
                        process.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
            finally:
                with terminal.io_lock:
                    try:
                        os.close(descriptor)
                    except OSError:
                        pass
                    if terminal.generation == generation:
                        terminal.fd = None
                        with terminal.condition:
                            # Free the PTY before probing tmux, which may need another FD.
                            try:
                                terminal.alive = self._exists(terminal)
                            except (RuntimeError, OSError):
                                terminal.alive = False
                            terminal.condition.notify_all()

    def read(self, terminal_id, after=0, wait=20, epoch=None, fresh=False, *, binary=False):
        if isinstance(after, bool) or not isinstance(after, int) or after < 0:
            raise ValueError("출력 위치가 올바르지 않습니다.")
        if isinstance(wait, bool) or not isinstance(wait, (int, float)) or not 0 <= wait <= 20:
            raise ValueError("대기 시간이 올바르지 않습니다.")
        if epoch is not None and (not isinstance(epoch, str) or not ID.fullmatch(epoch)):
            raise ValueError("출력 식별자가 올바르지 않습니다.")
        if not isinstance(fresh, bool):
            raise ValueError("화면 재연결 요청이 올바르지 않습니다.")
        with self.lock:
            terminal = self._use(terminal_id, viewing=True)
            self._attach(terminal)
        with terminal.condition:
            stale = (epoch is not None and epoch != terminal.epoch
                     or after < terminal.offset - len(terminal.output) or after > terminal.offset)
        redraw = (fresh or stale) and terminal.alive
        if redraw:
            # ANSI history was drawn at past sizes. A new viewer starts with a
            # full tmux repaint, never a truncated escape or a differently wrapped replay.
            with terminal.io_lock:
                with terminal.condition:
                    after, epoch = terminal.offset, terminal.epoch
                if terminal.fd is not None and terminal.tty:
                    done = self._run("refresh-client", "-t", terminal.tty)
                    if done.returncode != 0:
                        raise RuntimeError("터미널 화면을 다시 그리지 못했습니다.")
        result = terminal.read(after, wait, epoch, binary=binary)
        with terminal.io_lock:
            if terminal.fd is not None:
                try:
                    rows, cols, _, _ = struct.unpack("HHHH", fcntl.ioctl(terminal.fd, termios.TIOCGWINSZ, b"\0" * 8))
                    result.update(cols=cols, rows=rows)
                except OSError:
                    pass
        if redraw:
            result["reset"] = True
            result["redrawn"] = True
        return result

    def write(self, terminal_id, text, *, direct=True):
        if not isinstance(text, str):
            raise ValueError("입력 형식이 올바르지 않습니다.")
        data = text.encode("utf-8")
        if len(data) > INPUT_LIMIT:
            raise ValueError("입력은 32KiB 이하여야 합니다.")
        with self.lock:
            terminal = self._use(terminal_id)
            metadata = terminal.record["metadata"]
            # Only the explicit terminal key stream follows the attached client's
            # active pane. Older clients used the same route for keys and drafts.
            if not direct and launcher_claude(metadata) and metadata.get("linkConfidence") == "exact":
                raise ClaudePaneUnavailable("Claude 창 연결을 확인했습니다. 화면을 새로고침한 뒤 다시 입력해 주세요.")
            self._attach(terminal)
            self._typed(terminal)
        self._leave_scroll(terminal)
        # Keep exact publication and the legacy write ordered even if the
        # launcher is identified while the client is attaching.
        with (self.lock if not direct and metadata.get("mode") == "new-session" else nullcontext()), terminal.io_lock:
            current = terminal.record["metadata"]
            if not direct and launcher_claude(current) and current.get("linkConfidence") == "exact":
                raise ClaudePaneUnavailable("Claude 창 연결을 확인했습니다. 화면을 새로고침한 뒤 다시 입력해 주세요.")
            if (terminal.record.get("closed", False) or terminal.fd is None
                    or terminal.process.poll() is not None):
                raise RuntimeError("터미널 연결이 종료되었습니다.")
            # A full PTY input queue must not tie up an HTTP worker indefinitely.
            deadline = time.monotonic() + 2
            sent = 0
            poller = select.poll()
            poller.register(terminal.fd, select.POLLOUT)
            while sent < len(data):
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not poller.poll(max(1, int(remaining * 1000))):
                    raise RuntimeError("터미널 입력 대기 시간이 초과되었습니다.")
                try:
                    sent += os.write(terminal.fd, data[sent:sent + 1024])
                except OSError:
                    raise RuntimeError("터미널에 입력하지 못했습니다.") from None
        return {"ok": True}

    @staticmethod
    def _pane_target(terminal):
        # The colon forces tmux to resolve the name as a session, even if a window shares it.
        return "=" + terminal.record["name"] + ":"

    def _cancel_mode(self, terminal, target=None):
        # Outside a mode tmux answers "not in a mode" and sends nothing to the CLI.
        try:
            self._run("send-keys", "-t", target or self._pane_target(terminal), "-X", "cancel")
        except RuntimeError:
            pass

    def _leave_scroll(self, terminal):
        # Keys typed while tmux shows history would drive copy-mode instead of the CLI.
        if terminal.scrolled or terminal.attached_fresh:
            terminal.scrolled = terminal.attached_fresh = False
            self._cancel_mode(terminal)

    def _pane(self, terminal):
        """Live pane flags; _run discards stdout, so this is its own bounded call."""
        try:
            done = subprocess.run(self._command("display-message", "-p", "-t", self._pane_target(terminal), PANE_FORMAT),
                                  stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            raise RuntimeError("터미널 상태를 확인하지 못했습니다.") from None
        values = done.stdout.decode("ascii", "replace").strip().split("|")
        if done.returncode != 0 or len(values) != len(PANE_FIELDS):
            raise RuntimeError("터미널 상태를 확인하지 못했습니다.")
        try:
            return {key: int(value or 0) for key, value in zip(PANE_FIELDS, values)}
        except ValueError:
            raise RuntimeError("터미널 상태를 확인하지 못했습니다.") from None

    def scroll(self, terminal_id, lines):
        """Scroll the view: wheel events for a full-screen mouse app, tmux history otherwise.

        A remote TUI on the alternate screen leaves tmux no history to show, so it
        receives the wheel events a local terminal would send. History scrolling
        itself never reaches the CLI.
        """
        if isinstance(lines, bool) or not isinstance(lines, int) or not 0 < abs(lines) <= SCROLL_LIMIT:
            raise ValueError("스크롤 범위가 올바르지 않습니다.")
        with self.lock:
            terminal = self._use(terminal_id)
        if terminal.record.get("closed", False) or not terminal.alive:
            raise RuntimeError("터미널 연결이 종료되었습니다.")
        terminal.interactive()
        pane = self._pane(terminal)
        # A held run's client draws on the main screen (no alternate one), so its mouse modes
        # alone say a full-screen app wants the wheel.
        if pane["mouse"] and (pane["alternate"] or terminal.record["metadata"].get("holdName")):
            return self._wheel(terminal, pane, lines)
        target = self._pane_target(terminal)
        if lines < 0:
            if not pane["history"]:
                # Nothing above the screen: an empty copy-mode would only trap input.
                return {"ok": True, "mode": "history", "position": 0}
            # -e leaves history automatically once the view returns to the bottom.
            done = self._run("copy-mode", "-e", "-t", target, ";",
                             "send-keys", "-t", target, "-X", "-N", str(-lines), "scroll-up")
            if done.returncode != 0:
                raise RuntimeError("터미널 기록을 스크롤하지 못했습니다.")
            terminal.scrolled = True
        elif pane["inMode"]:
            # Outside history there is nothing below the live screen to scroll to.
            self._run("send-keys", "-t", target, "-X", "-N", str(lines), "scroll-down")
        try:
            after = self._pane(terminal)
        except RuntimeError:
            return {"ok": True, "mode": "history", "position": None}
        terminal.scrolled = bool(after["inMode"])
        return {"ok": True, "mode": "history", "position": after["position"] if after["inMode"] else 0}

    def _wheel(self, terminal, pane, lines):
        # One wheel notch per three lines at the pane centre, in the app's mouse encoding.
        count = min(max(math.ceil(abs(lines) / 3), 1), WHEEL_LIMIT)
        button = 64 if lines < 0 else 65
        x, y = max(pane["width"] // 2, 1), max(pane["height"] // 2, 1)
        if pane["sgr"]:
            event = "\x1b[<%d;%d;%dM" % (button, x, y)
        else:
            event = "\x1b[M" + chr(32 + button) + chr(32 + min(x, 223)) + chr(32 + min(y, 223))
        with terminal.io_lock:
            if pane["inMode"]:
                self._cancel_mode(terminal)
            terminal.scrolled = False
            done = self._run("send-keys", "-t", self._pane_target(terminal), "-l", event * count)
        if done.returncode != 0:
            raise RuntimeError("터미널 화면을 스크롤하지 못했습니다.")
        return {"ok": True, "mode": "app", "position": None}

    def _claude_pane(self, terminal):
        from launcher_programs import PANE_ID, pane_program, session_pane, table

        metadata = terminal.record["metadata"]
        identifier, pid = metadata.get("claudePaneId"), metadata.get("claudePanePid")
        if (not launcher_claude(metadata) or terminal.record.get("closed") or not terminal.alive or self._foreign(terminal)
                or metadata.get("holdName") or metadata.get("linkConfidence") != "exact"
                or not isinstance(identifier, str) or not PANE_ID.fullmatch(identifier)
                or type(pid) is not int or pid <= 0):
            raise ClaudePaneUnavailable()
        try:
            pane = session_pane(self._command(), terminal.record["name"], identifier)
            if pane and pane[3] != "0":
                raise ClaudePaneUnavailable(CLAUDE_SYNC_UNAVAILABLE)
            program = pane_program(pane[1], table()) if pane else None
            # A PC Claude zz started over SSH: its pane runs that SSH connection, which ends with it.
            expected = "ssh" if metadata.get("claudePaneProgram") == "ssh" else "claude"
            if program and program["program"] == expected and program["pid"] == pid:
                check = subprocess.run(["/bin/sh", "-c", CLAUDE_FOREGROUND, "sh", str(pid), pane[2]],
                                       stdin=subprocess.DEVNULL, capture_output=True, timeout=3)
                if check.returncode == 0:
                    return pane[:2]
        except ClaudePaneUnavailable:
            raise
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
            pass
        raise ClaudePaneUnavailable()

    def _prepare_claude_pane(self, terminal):
        target, _ = self._claude_pane(terminal)
        self._cancel_mode(terminal, target)
        return self._claude_pane(terminal)

    def _run_for_claude_pane(self, terminal, pane, command, *, multiline=False):
        target, root_pid = pane
        owner = "#{==:#{session_name}," + terminal.record["name"] + "}"
        process = "#{&&:#{==:#{pane_pid}," + str(root_pid) + "},#{==:#{pane_dead},0}}"
        condition = "#{&&:" + owner + "," + process + "}"
        body = shlex.join(command)
        # send-keys may fan out even with an explicit %pane_id. Read the
        # effective pane option in tmux's queue immediately before dispatch.
        body = shlex.join(("if-shell", "-F", "-t", target, "#{==:#{synchronize-panes},0}", body,
                           "display-message -p synchronized-panes"))
        if multiline:
            body = shlex.join(("if-shell", "-F", "-t", target, "#{bracket_paste_flag}", body,
                               "display-message -p unsafe-paste"))
        changed = "display-message -p changed-pane"
        body = shlex.join(("if-shell", "-F", "-t", target, condition, body, changed))
        check = shlex.join(("/bin/sh", "-c", CLAUDE_FOREGROUND, "sh",
                            str(terminal.record["metadata"]["claudePanePid"]), "#{pane_tty}"))
        # Wait for the foreground check and then resolve pane membership/root
        # again, since the shell check itself gives tmux time to process a respawn.
        done = self._run("if-shell", "-t", target, check, body, changed,
                         stdout=subprocess.PIPE)
        if done.returncode != 0 or done.stdout.strip() == b"changed-pane":
            raise ClaudePaneUnavailable()
        if done.stdout.strip() == b"unsafe-paste":
            raise ClaudePaneUnavailable("Claude 창의 여러 줄 붙여넣기 모드를 확인하지 못해 초안을 보내지 않았습니다.")
        if done.stdout.strip() == b"synchronized-panes":
            raise ClaudePaneUnavailable(CLAUDE_SYNC_UNAVAILABLE)

    def claude_pane_available(self, terminal_id):
        try:
            with self.lock:
                terminal = self._get(terminal_id)
            self._claude_pane(terminal)
            return True
        except (RuntimeError, ValueError, KeyError):
            return False

    def capture(self, terminal_id, styled=False, touch=True, claude_input=False):
        """Visible screen text of the live pane (no history). `styled` keeps its colour and
        attribute codes (SGR), which tell a prompt's grey placeholder from typed text. A look by
        the board with touch=False does not count as input."""
        with self.lock:
            terminal = self._use(terminal_id) if touch else self._get(terminal_id)
        if terminal.record.get("closed", False) or not terminal.alive:
            raise RuntimeError("터미널 연결이 종료되었습니다.")
        target = self._claude_pane(terminal)[0] if claude_input else self._pane_target(terminal)
        try:
            done = subprocess.run(self._command("capture-pane", "-p", *(["-e"] if styled else []),
                                                "-t", target),
                                  stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            raise RuntimeError("터미널 화면을 확인하지 못했습니다.") from None
        if done.returncode != 0:
            raise RuntimeError("터미널 화면을 확인하지 못했습니다.")
        return done.stdout.decode("utf-8", "replace")

    def send_keys(self, terminal_id, keys):
        """Press named navigation keys (a menu answer) in one tmux call; never text."""
        if (not isinstance(keys, (list, tuple)) or not keys or len(keys) > KEY_LIMIT
                or any(not isinstance(key, str) or key not in KEY_NAMES for key in keys)):
            raise ValueError("보낼 수 없는 키 입력입니다.")
        with self.lock:
            terminal = self._use(terminal_id)
            self._typed(terminal)
        if terminal.record.get("closed", False) or not terminal.alive:
            raise RuntimeError("터미널 연결이 종료되었습니다.")
        with terminal.io_lock:
            if launcher_claude(terminal.record["metadata"]):
                pane = self._prepare_claude_pane(terminal)
                self._run_for_claude_pane(terminal, pane, ("send-keys", "-t", pane[0], *keys))
            else:
                self._leave_scroll(terminal)
                done = self._run("send-keys", "-t", self._pane_target(terminal), *keys)
                if done.returncode != 0:
                    raise InputNotSent("터미널에 키를 보내지 못했습니다.")
        return {"ok": True}

    def scroll_end(self, terminal_id):
        with self.lock:
            terminal = self._use(terminal_id)
        terminal.interactive()
        self._leave_scroll(terminal)
        return {"ok": True}

    def paste(self, terminal_id, text, submit=True, *, require_claude_pane=False):
        """Paste text as one bracketed paste (when the CLI asked for it), then Enter."""
        if not isinstance(text, str) or not text or "\0" in text:
            raise ValueError("입력 형식이 올바르지 않습니다.")
        data = text.encode("utf-8")
        if len(data) > INPUT_LIMIT:
            raise ValueError("입력은 32KiB 이하여야 합니다.")
        with self.lock:
            try:
                terminal = self._use(terminal_id)
            except (KeyError, RuntimeError):
                if require_claude_pane:
                    raise ClaudePaneUnavailable() from None
                raise
            pinned = require_claude_pane or launcher_claude(terminal.record["metadata"])
            if not pinned:
                self._attach(terminal)
            self._typed(terminal)
        if not pinned and (terminal.record.get("closed", False) or not terminal.alive):
            raise InputNotSent("터미널 연결이 종료되었습니다.")
        buffer = "sh-" + secrets.token_hex(8)
        with terminal.io_lock:
            if pinned:
                try:
                    done = self._run("load-buffer", "-b", buffer, "-", input=data)
                    if done.returncode != 0:
                        raise InputNotSent("터미널에 붙여넣지 못했습니다.")
                    pane = self._prepare_claude_pane(terminal)
                    self._run_for_claude_pane(terminal, pane, ("paste-buffer", "-p", "-r", "-d", "-b", buffer,
                                                             "-t", pane[0]),
                                              multiline=b"\n" in data or b"\r" in data)
                except (RuntimeError, ValueError):
                    try:
                        self._run("delete-buffer", "-b", buffer)
                    except RuntimeError:
                        pass
                    raise
            else:
                self._leave_scroll(terminal)
                target = self._pane_target(terminal)
                done = self._run("load-buffer", "-b", buffer, "-", ";",
                                 "paste-buffer", "-p", "-d", "-b", buffer, "-t", target, input=data)
                if done.returncode != 0:
                    # load-buffer may have succeeded; never leave the message text in tmux.
                    self._run("delete-buffer", "-b", buffer)
                    raise InputNotSent("터미널에 붙여넣지 못했습니다.")
            if submit:
                # Let the TUI finish its paste handling before the separate Enter key (sooner, a
                # TUI may take the Enter as part of the paste: a newline).
                time.sleep(0.3)
                if pinned:
                    try:
                        pane = self._claude_pane(terminal)
                        self._run_for_claude_pane(terminal, pane, ("send-keys", "-t", pane[0], "Enter"))
                    except ClaudePaneUnavailable as exc:
                        raise ClaudeSubmitNotStarted() from exc
                else:
                    done = self._run("send-keys", "-t", target, "Enter")
                    if done.returncode != 0:
                        raise RuntimeError("붙여넣은 뒤 Enter를 보내지 못했습니다.")
        return {"ok": True}

    def resize(self, terminal_id, cols, rows):
        if (isinstance(cols, bool) or isinstance(rows, bool) or not isinstance(cols, int)
                or not isinstance(rows, int) or not 2 <= cols <= 500 or not 2 <= rows <= 300):
            raise ValueError("터미널 크기가 올바르지 않습니다.")
        with self.lock:
            terminal = self._use(terminal_id)
            self._attach(terminal)
        with terminal.io_lock:
            if terminal.record.get("closed", False) or terminal.fd is None:
                raise RuntimeError("터미널 연결이 종료되었습니다.")
            try:
                size = struct.pack("HHHH", rows, cols, 0, 0)
                if fcntl.ioctl(terminal.fd, termios.TIOCGWINSZ, b"\0" * 8) == size:
                    return {"ok": True}
                fcntl.ioctl(terminal.fd, termios.TIOCSWINSZ, size)
                # The detached attach client has no controlling terminal, so
                # this PTY ioctl alone does not notify tmux on macOS.
                os.killpg(terminal.process.pid, signal.SIGWINCH)
            except OSError:
                raise RuntimeError("터미널 크기를 변경하지 못했습니다.") from None
        return {"ok": True}

    def link_chat(self, terminal_id, source):
        """Persist an explicitly selected transcript, without granting native input/cleanup identity."""
        with self.lock:
            terminal = self._get(terminal_id)
            previous = terminal.record["metadata"]
            if (terminal.record.get("closed") or not terminal.alive or previous.get("mode") != "new-session"
                    or previous.get("linkConfidence") == "exact" or not isinstance(source, dict)
                    or source.get("host") != previous.get("host")
                    or previous.get("program") in ("codex", "claude") and source.get("agent") != previous["program"]):
                raise ValueError("이 터미널의 채팅 연결을 다시 확인해 주세요.")
            terminal.record["metadata"] = _metadata({**previous, "chatSource": source})
            try:
                self._save()
            except BaseException:
                terminal.record["metadata"] = previous
                raise
            result = self._public(terminal)
        self._changed()
        return result

    def link_native(self, terminal_id, native, confidence="exact", claude_pane=None, claude_pane_program="claude"):
        """Exact host-owned evidence can correct a new launcher's estimate, never an exact binding."""
        with self.lock:
            if confidence not in ("exact", "estimated"):
                raise ValueError("세션 연결 근거를 확인해 주세요.")
            terminal = self._get(terminal_id)
            previous = terminal.record["metadata"]
            correction = (confidence == "exact" and previous.get("linkConfidence") == "estimated"
                          and (previous.get("nativeSource") == native or previous.get("mode") == "new-session"
                               and isinstance(native, dict) and native.get("host") in (
                                   previous.get("host"), previous.get("programHost") if claude_pane_program == "ssh" else None)))
            if claude_pane is not None:
                from launcher_programs import PANE_ID
                from session_recovery import same_claude_conversation
                pane_id, pid = claude_pane
                if (confidence != "exact" or previous.get("mode") != "new-session" or native.get("agent") != "claude"
                        or not isinstance(pane_id, str) or not PANE_ID.fullmatch(pane_id)
                        or type(pid) is not int or pid <= 0 or claude_pane_program not in ("claude", "ssh")
                        or claude_pane_program == "ssh" and (previous.get("program") != "ssh"
                                                             or native.get("host") != previous.get("programHost"))):
                    raise ValueError("Claude 창 연결 근거를 확인해 주세요.")
                backfill = (previous.get("linkConfidence") == "exact" and not previous.get("claudePaneId")
                            and same_claude_conversation(previous.get("nativeSource"), native))
                if backfill:
                    native = previous["nativeSource"]
            else:
                backfill = False
            if previous.get("nativeSource") and not correction and not backfill:
                return False
            metadata = {**previous, "nativeSource": native, "linkConfidence": confidence}
            if claude_pane is not None:
                metadata.update(claudePaneId=pane_id, claudePanePid=pid,
                                claudePaneProgram="ssh" if claude_pane_program == "ssh" else None)
            metadata = _metadata(metadata)
            terminal.record["metadata"] = metadata
            try:
                self._save()
            except BaseException:
                terminal.record["metadata"] = previous
                raise
        self._changed()
        return True

    def relink_continued(self, terminal_id, native, successor):
        """Claude Code sent this terminal's session to the background: the conversation goes on
        under a new id, shown by this same terminal. Only the binding the caller read is
        replaced, by the listed successor its host's own records name (Workflow.follow_continued)."""
        with self.lock:
            terminal = self._get(terminal_id)
            previous = terminal.record["metadata"]
            if (terminal.record.get("closed") or not terminal.alive or previous.get("linkConfidence") == "estimated"
                    or not isinstance(native, dict) or previous.get("nativeSource") != native
                    or native.get("agent") != "claude" or native.get("kind") != "interactive"
                    or not isinstance(successor, dict) or successor.get("agent") != "claude"
                    or successor.get("kind") != "background" or successor.get("host") != native.get("host")
                    or successor.get("cwd") != native.get("cwd") or not successor.get("sessionId")):
                return False
            metadata = _metadata({**previous, "nativeSource": successor,
                                  "continuedFrom": native.get("sessionId") or native.get("id")})
            terminal.record["metadata"] = metadata
            try:
                self._save()
            except BaseException:
                terminal.record["metadata"] = previous
                raise
        self._changed()
        return True

    def unlink_estimated_native(self, terminal_id, native):
        """Clear only the estimate still matching the observed native source."""
        with self.lock:
            terminal = self._get(terminal_id)
            previous = terminal.record["metadata"]
            if (previous.get("linkConfidence") != "estimated" or not previous.get("nativeSource")
                    or previous["nativeSource"] != native):
                return False
            metadata = dict(previous)
            del metadata["nativeSource"], metadata["linkConfidence"]
            terminal.record["metadata"] = metadata
            try:
                self._save()
            except BaseException:
                terminal.record["metadata"] = previous
                raise
        self._changed()
        return True

    def hold_native_link(self, terminal_id):
        """Persist a new launcher's decision to stop attempting automatic links."""
        with self.lock:
            terminal = self._get(terminal_id)
            previous = terminal.record["metadata"]
            if previous.get("mode") != "new-session" or previous.get("nativeSource") or previous.get("linkHold"):
                return False
            terminal.record["metadata"] = _metadata({**previous, "linkHold": True})
            try:
                self._save()
            except BaseException:
                terminal.record["metadata"] = previous
                raise
        self._changed()
        return True

    def list(self):
        with self.lock, self._listing():
            result = []
            changed, adopted = [], []
            released = self._trim_closed()
            now = time.monotonic()
            for terminal in self.terminals.values():
                terminal.alive = self._exists(terminal)
                # Only Claude connections, which the board opens itself to send or answer;
                # a Codex connection the user opened closes only when room is needed.
                if (terminal.alive and self._releasable(terminal) and terminal.record["metadata"].get("agent") == "claude"
                        and self._idle_seconds(terminal, now) >= CLOSE_IDLE):
                    try:
                        self._end(terminal, "released")
                        released = True
                    except (RuntimeError, ValueError, OSError):
                        pass
                    terminal.alive = self._exists(terminal)
                if self._foreign(terminal):
                    # Another socket's session is not visible here, not ended: no tombstone.
                    self._warn_foreign(terminal)
                elif self._unrecorded(terminal):
                    # Found on this socket, the row joins it. Not found, it may still run on
                    # the socket of an earlier name: neither a socket nor a tombstone, unless
                    # no other live tmux server of this user has it either (looked once per
                    # start): then it ended, and is closed here like any ended terminal.
                    if terminal.alive:
                        terminal.record["socket"] = self.socket_name
                        adopted.append(terminal)
                    elif terminal.record["id"] not in self._looked and now >= self._look_again:
                        found = self._elsewhere(terminal)
                        if found is None:
                            self._look_again = now + LOOK_AGAIN_SECONDS  # Every row waits.
                        else:
                            self._looked.add(terminal.record["id"])
                        if found is False:
                            terminal.record["socket"] = self.socket_name
                            terminal.record["closed"] = True
                            terminal.record["closedReason"] = "connection_ended"
                            terminal.record["closedAt"] = int(time.time())
                            terminal.closed_at = now
                            changed.append(terminal)
                            adopted.append(terminal)
                elif not terminal.alive and not terminal.record.get("closed", False):
                    # A generated tmux session that ended is never restarted by
                    # this ID. Persist that fact before input receipts are pruned.
                    terminal.record["closed"] = True
                    terminal.record["closedReason"] = "connection_ended"
                    terminal.record["closedAt"] = int(time.time())
                    terminal.closed_at = now
                    changed.append(terminal)
                result.append(self._public(terminal))
            if changed or adopted:
                try:
                    self._save()
                except (ValueError, RuntimeError, OSError):
                    for terminal in changed:
                        terminal.record.pop("closed", None)
                        terminal.record.pop("closedReason", None)
                        terminal.record.pop("closedAt", None)
                    for terminal in adopted:
                        terminal.record.pop("socket", None)
                        self._looked.discard(terminal.record["id"])
                    raise
            if released:
                self._changed()
            return result

    def list_linked(self, link):
        """Apply observed links before another operation can change the terminal rows."""
        with self.lock:
            records = self.list()
            if link(records):
                return [self._public(terminal) for terminal in self.terminals.values()]
            return records

    def _foreign_message(self, terminal):
        return ("이 터미널은 다른 tmux 소켓(%s)에서 열려 이 보드(%s)에서 다룰 수 없습니다. "
                "인스턴스의 tmux 소켓 이름을 확인해 주세요." % (terminal.record["socket"], self.socket_name))

    def _warn_foreign(self, terminal):
        if terminal.record["id"] in self._warned:
            return
        self._warned.add(terminal.record["id"])
        sys.stderr.write("%s: 터미널 %s의 기록 tmux 소켓(%s)이 현재 소켓(%s)과 달라 종료로 기록하지 않았습니다.\n"
                         % (LOG_PREFIX or "terminal", terminal.record["id"][:8], terminal.record["socket"],
                            self.socket_name))

    def detach(self, terminal_id):
        """Stop only this gateway's tmux client; never send keys or kill-session."""
        with self.lock:
            terminal = self._get(terminal_id)
        with terminal.io_lock:
            process = terminal.process
            if process is not None and process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=2)
        self._changed()
        return {"ok": True}

    def launcher_pane(self, terminal_id):
        from launcher_programs import session_pane

        with self.lock:
            terminal = self._get(terminal_id)
            if (terminal.record.get("closed") or self._foreign(terminal)
                    or terminal.record["metadata"].get("mode") != "new-session"):
                return None
            name = terminal.record["name"]
        pane = session_pane(self._command(), name)
        return pane[:2] if pane else None

    def set_program(self, terminal_id, info):
        """Record what a 새 세션 terminal runs (read from its host); never its identity or command."""
        program = info.get("program") if isinstance(info, dict) else None
        if program not in (None, "claude-agents", "claude", "codex", "ssh"):
            raise ValueError("실행 프로그램 정보가 올바르지 않습니다.")
        cwd = info.get("cwd")
        cwd = cwd if isinstance(cwd, str) and cwd.startswith("/") and len(cwd) <= 4096 and "\0" not in cwd else None
        # The host an SSH run went to (its destination as typed), so its session is looked for there.
        ssh_host = info.get("sshHost") if program == "ssh" else None
        ssh_host = ssh_host if isinstance(ssh_host, str) and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}", ssh_host) else None
        ssh_session = info.get("claudeSessionId") if ssh_host else None
        ssh_session = ssh_session if isinstance(ssh_session, str) and re.fullmatch(r"[0-9a-f-]{36}", ssh_session) else None
        # Its host named its launcher and nothing runs below it: the launcher's menu still waits.
        menu = program is None and info.get("launcher") is True
        with self.lock:
            terminal = self._get(terminal_id)
            if terminal.record.get("closed", False) or terminal.record["metadata"].get("mode") != "new-session":
                return False
            previous = terminal.record["metadata"]
            terminal.record["metadata"] = _metadata({**previous, "program": program, "programCwd": cwd,
                                                     "programHost": ssh_host, "programSessionId": ssh_session,
                                                     "programMenu": menu, "programAt": int(time.time())})
            try:
                self._save()
            except BaseException:
                terminal.record["metadata"] = previous
                raise
        if ((previous.get("program"), previous.get("programCwd"), previous.get("programHost"), previous.get("programMenu"))
                != (program, cwd, ssh_host, menu)):
            self._changed()
        return True

    def note_permissions(self, terminal_id, notice):
        """What the board found of the permissions a terminal's run keeps (a PC Codex thread's,
        after its TUI joined): a sentence for its screen, or None when there is nothing to say."""
        if notice is not None and (not isinstance(notice, str) or not notice or len(notice) > 500):
            raise ValueError("권한 안내 문구가 올바르지 않습니다.")
        with self.lock:
            terminal = self._get(terminal_id)
            previous = terminal.record["metadata"]
            if previous.get("permissionNotice") == notice:
                return False
            terminal.record["metadata"] = _metadata({**previous, "permissionNotice": notice})
            try:
                self._save()
            except BaseException:
                terminal.record["metadata"] = previous
                raise
        self._changed()
        return True

    def note_user_input(self, terminal_id):
        """The user, not a program acting for him, typed into this terminal: kept with it, also
        while its conversation is not known yet. Returns its nativeSource, if known."""
        with self.lock:
            terminal = self.terminals.get(terminal_id)
            if terminal is None:
                return None
            metadata = terminal.record["metadata"]
            if not metadata.get("userInput"):
                terminal.record["metadata"] = metadata = {**metadata, "userInput": True}
                try:
                    self._save()
                except (ValueError, RuntimeError, OSError):
                    pass  # Kept in memory: saved with the next change.
            return metadata.get("nativeSource")

    def _typed(self, terminal):
        """A 새 세션 terminal someone typed into (a menu choice included) is never taken for an
        untouched menu (idle_launchers); the caller holds self.lock. Saving is best effort."""
        terminal.interactive()
        metadata = terminal.record["metadata"]
        if metadata.get("mode") != "new-session" or metadata.get("typed"):
            return
        terminal.record["metadata"] = {**metadata, "typed": True}
        try:
            self._save()
        except (ValueError, RuntimeError, OSError):
            pass  # Kept in memory: saved with the next change.

    def idle_launchers(self):
        """IDs of 새 세션 terminals left unused that run nothing of their own: a launcher still
        at its menu (its host named it, nothing runs below it, nobody typed into it) after
        LAUNCHER_MENU_IDLE, or Claude's agent view (the sessions it lists run under Claude's
        daemon, not under it) after LAUNCHER_AGENTS_IDLE. Never one running Claude, Codex or an
        SSH connection, one whose program is unknown or not read lately, or one being opened."""
        now, wall = time.monotonic(), time.time()
        found = []
        with self.lock:
            for terminal in self.terminals.values():
                metadata = terminal.record["metadata"]
                read = metadata.get("programAt")
                if (metadata.get("mode") != "new-session" or terminal.record.get("closed", False)
                        or terminal.record["key"] in self.reservations or self._unrecorded(terminal)
                        or self._foreign(terminal) or type(read) is not int or wall - read > LAUNCHER_PROGRAM_FRESH):
                    continue
                idle = self._idle_seconds(terminal, now)
                if metadata.get("program") == "claude-agents" and idle >= LAUNCHER_AGENTS_IDLE:
                    found.append(terminal.record["id"])
                elif (metadata.get("program") is None and metadata.get("programMenu") is True
                        and not metadata.get("typed") and idle >= LAUNCHER_MENU_IDLE):
                    found.append(terminal.record["id"])
        return found

    def idle_codex_attaches(self):
        """Rows of Codex connections (attach) unused for CODEX_ATTACH_IDLE; the caller ends one
        only when its session is not working or waiting (release_codex_attach)."""
        now = time.monotonic()
        with self.lock:
            return [self._public(t) for t in self.terminals.values()
                    if self._releasable(t) and t.record["metadata"].get("agent") == "codex"
                    and self._idle_seconds(t, now) >= CODEX_ATTACH_IDLE and self._exists(t)]

    def release_codex_attach(self, terminal_id):
        """End one connection idle_codex_attaches named, if it still is one; its row, else None."""
        with self.lock:
            if terminal_id not in {row["id"] for row in self.idle_codex_attaches()}:
                return None
            terminal = self._get(terminal_id)
            self._end(terminal, "released")
            row = self._public(terminal)
        self._changed()
        return row

    def release_launcher(self, terminal_id):
        """End one terminal idle_launchers named, if it still is one; its row (the caller ends
        its held run on a remote host), else None."""
        with self.lock:
            if terminal_id not in self.idle_launchers():
                return None
            terminal = self._get(terminal_id)
            self._end(terminal, "released")
            row = self._public(terminal)
        self._changed()
        return row

    def idle_runs(self, min_idle=RUN_IDLE, recorded=False):
        """Rows of terminals that run their own CLI (RUN_MODES) unused for RUN_IDLE; the caller
        ends one only when its screen rests at an empty prompt and the session it names is not
        at work (release_run). A 새 세션 terminal counts once its program was read as Claude,
        Codex or an SSH connection: its menu and Claude's agent view are idle_launchers'."""
        if type(min_idle) not in (int, float) or not math.isfinite(min_idle) or min_idle < 60:
            raise ValueError('min_idle must be at least 60 seconds')
        now = time.monotonic()
        with self.lock:
            rows = []
            for terminal in self.terminals.values():
                metadata = terminal.record["metadata"]
                if (metadata.get("mode") not in RUN_MODES or terminal.record.get("closed", False)
                        or terminal.record["key"] in self.reservations or self._unrecorded(terminal)
                        or self._foreign(terminal) or self._idle_seconds(terminal, now, recorded) < min_idle
                        or (metadata.get("mode") == "new-session"
                            and metadata.get("program") not in ("claude", "codex", "ssh"))):
                    continue
                if self._exists(terminal):
                    rows.append(self._public(terminal))
            return rows

    def idle_bot_runs(self):
        """idle_runs' rows of a bot's own windows, already after BOT_DONE_IDLE: the caller ends
        one that early only when the bot's records hold its answer."""
        return [row for row in self.idle_runs(min_idle=BOT_DONE_IDLE) if str(row.get("key") or "").startswith(BOT_KEY)]

    def release_run(self, terminal_id, min_idle=RUN_IDLE, recorded=False):
        """End one terminal idle_runs named, if it still is one (nobody used it meanwhile); its
        row (the caller ends its held run on a remote host), else None."""
        with self.lock:
            if terminal_id not in {row["id"] for row in self.idle_runs(min_idle=min_idle, recorded=recorded)}:
                return None
            terminal = self._get(terminal_id)
            if recorded and terminal.record["metadata"].get("userInput"):
                return None
            self._end(terminal, "released")
            row = self._public(terminal)
        self._changed()
        return row

    def release_handed(self, terminal_id):
        """End the window of a session another one carries on (session_handover.release decided it
        may go); its row, or None when it is gone, being opened or not this board's."""
        with self.lock:
            terminal = self._get(terminal_id)
            if (terminal.record.get("closed", False) or terminal.record["key"] in self.reservations
                    or self._unrecorded(terminal) or self._foreign(terminal)):
                return None
            self._end(terminal, "released")
            row = self._public(terminal)
        self._changed()
        return row

    def spare_attaches(self):
        """Rows of board connections (attach) unused for CLOSE_IDLE whose session has another
        live board terminal: the one running it stays, else the one used last. Closing a
        connection ends only this board's view, never the session."""
        now = time.monotonic()
        with self.lock:
            groups = {}
            for terminal in self.terminals.values():
                native = terminal.record["metadata"].get("nativeSource")
                if (not isinstance(native, dict) or terminal.record.get("closed", False)
                        or self._unrecorded(terminal) or self._foreign(terminal)):
                    continue
                key = (native.get("host"), native.get("agent"), native.get("home") or "", native.get("id"),
                       native.get('cwd'), native.get('sessionId') if native.get('agent') == 'claude' else None)
                groups.setdefault(key, []).append(terminal)
            spare = []
            for group in groups.values():
                group = [terminal for terminal in group if self._exists(terminal)] if len(group) > 1 else []
                if len(group) < 2:
                    continue
                keep = (next((terminal for terminal in group if not self._releasable(terminal)), None)
                        or max(group, key=lambda terminal: terminal.touched))
                spare += [self._public(terminal) for terminal in group if terminal is not keep
                          and self._releasable(terminal) and self._idle_seconds(terminal, now) >= CLOSE_IDLE]
            return spare

    def release_spare_attach(self, terminal_id):
        """End one connection spare_attaches named, if it still is one; its row, else None."""
        with self.lock:
            if terminal_id not in {row["id"] for row in self.spare_attaches()}:
                return None
            terminal = self._get(terminal_id)
            self._end(terminal, "released")
            row = self._public(terminal)
        self._changed()
        return row

    def close_terminal(self, terminal_id):
        """Stop one generated tmux session; retain its key as a closed record."""
        with self.lock:
            terminal = self._get(terminal_id)
            metadata = terminal.record["metadata"]
            prior = metadata.get("closeEffect")
            # A thin TUI can share a daemon. Killing this tmux is never proof that
            # its native conversation/turn ended.
            metadata["closeEffect"] = "view" if metadata.get("mode") == "attach" else "terminal"
            try:
                self._end(terminal, "user")
            except BaseException:
                if prior is None:
                    metadata.pop("closeEffect", None)
                else:
                    metadata["closeEffect"] = prior
                raise
        self._changed()
        return {"ok": True}

    def _end(self, terminal, reason):
        """Kill one generated tmux session and save its tombstone; the caller holds self.lock."""
        with terminal.io_lock:
            if not terminal.record.get("closed", False):
                if self._foreign(terminal):
                    raise RuntimeError(self._foreign_message(terminal))
                unrecorded = self._unrecorded(terminal)
                if self._exists(terminal):
                    done = self._run("kill-session", "-t", "=" + terminal.record["name"])
                    if done.returncode != 0 and self._exists(terminal):
                        raise RuntimeError("터미널을 닫지 못했습니다.")
                elif unrecorded:
                    # Possibly alive on an earlier socket: like a foreign row, never tombstoned.
                    raise RuntimeError(self._unrecorded_message())
                terminal.record["closed"] = True
                terminal.record["closedReason"] = reason
                terminal.record["closedAt"] = int(time.time())
                terminal.closed_at = time.monotonic()
                if unrecorded:
                    terminal.record["socket"] = self.socket_name
                try:
                    self._save()
                except (ValueError, RuntimeError, OSError):
                    terminal.record.pop("closed", None)
                    terminal.record.pop("closedReason", None)
                    terminal.record.pop("closedAt", None)
                    if unrecorded:
                        terminal.record.pop("socket", None)
                    raise
            with terminal.condition:
                terminal.alive = False
                terminal.condition.notify_all()
            # Wait only for our attach client, never for the reader (which
            # needs io_lock). Writes and resizes check the tombstone under
            # this same lock, including requests queued before the close.
            process = terminal.process
            if process is not None and process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=2)

    def _make_room(self, reserved, keep):
        """Whether one more terminal fits, releasing idle connections to existing sessions
        for it; the caller holds self.lock."""
        with self._listing():
            live = sum(self._exists(t) for t in self.terminals.values())
        # Releasing asks tmux itself: a session may have ended since the count.
        while live + reserved >= self.max_terminals:
            if not self._release_idle(keep):
                return False
            live -= 1
        return True

    preserve_before_trim = None

    def _trim_closed(self):
        """Free the output of rows closed CLOSED_OUTPUT_SECONDS ago and forget the oldest of
        them past CLOSED_KEEP (USER_CLOSED_KEEP for the user's own closes); the caller holds
        self.lock. Whether a row was forgotten (the list changed)."""
        now = time.monotonic()
        settled = []
        for terminal in self.terminals.values():
            if (not terminal.record.get("closed", False) or terminal.closed_at is None
                    or now - terminal.closed_at < CLOSED_OUTPUT_SECONDS):
                continue
            if terminal.output:
                with terminal.condition:
                    terminal.output = bytearray()
            settled.append(terminal)
        # Oldest close first; a row saved before close times were kept counts as oldest.
        settled.sort(key=lambda t: t.record.get("closedAt", 0))
        user = [t for t in settled if t.record.get("closedReason") == "user"]
        other = [t for t in settled if t.record.get("closedReason") != "user"]
        forget = user[:max(0, len(user) - USER_CLOSED_KEEP)] + other[:max(0, len(other) - CLOSED_KEEP)]
        if not forget:
            return False
        try:
            if self.preserve_before_trim is not None:
                self.preserve_before_trim([self._public(terminal) for terminal in forget])
        except (OSError, ValueError, RuntimeError):
            return False  # Keep the terminal's evidence if its locator could not be saved.
        before = dict(self.terminals)
        for terminal in forget:
            del self.terminals[terminal.record["id"]]
        try:
            self._save()
        except (ValueError, RuntimeError, OSError):
            # Not saved: kept as they were until a later listing saves.
            self.terminals = before
            return False
        self._forgotten = (self._forgotten + [t.record["id"] for t in forget])[-FORGOTTEN_LIMIT:]
        return True

    def take_forgotten(self):
        """Closed rows (as {"id", "closed"}) forgotten since the last call, for their input
        receipts to be pruned; give them back (restore_forgotten) when that fails."""
        with self.lock:
            taken, self._forgotten = self._forgotten, []
        return [{"id": terminal_id, "closed": True} for terminal_id in taken]

    def restore_forgotten(self, rows):
        with self.lock:
            self._forgotten = ([row["id"] for row in rows] + self._forgotten)[-FORGOTTEN_LIMIT:]

    def _releasable(self, terminal):
        """A board connection to an existing session ("attach"), not one being launched."""
        metadata = terminal.record["metadata"]
        return (metadata.get("mode") == "attach" and metadata.get("launchMode") in (None, "attach")
                and terminal.record["key"] not in self.reservations and not terminal.record.get("closed", False)
                and not self._unrecorded(terminal) and not self._foreign(terminal))

    def _release_idle(self, keep):
        """Close the least recently used board connection to an existing session.

        Only an "attach" connection is chosen: closing it stops this board's client,
        not the session (as "연결 닫기" does), and its "released" tombstone does not
        count as the user ending the session. A terminal that runs its own CLI, one in
        use within RELEASE_IDLE seconds, or one being launched is never released.
        """
        now = time.monotonic()
        # A Codex connection is a TUI its user opened and may be working in (the board never
        # opens one by itself, unlike a Claude connection): it is not closed to make room.
        idle = [t for t in self.terminals.values()
                if self._releasable(t) and t.record["key"] != keep
                and t.record["metadata"].get("agent") != "codex"
                and self._idle_seconds(t, now) >= RELEASE_IDLE and self._exists(t)]
        if not idle:
            return False
        self._end(min(idle, key=lambda t: t.touched), "released")
        self._changed()
        return True

    def close(self):
        with self.lock:
            if self._closed:
                return
            self._persist_activity(force=True)
            try:
                for terminal_id in list(self.terminals):
                    self.detach(terminal_id)
            finally:
                self._closed = True
                fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
                os.close(self._lock_fd)


def _launch(path):
    """Private one-use envelope keeps argv and environment out of tmux's argv."""
    path = Path(path)
    if path.is_symlink() or path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o077:
        raise ValueError("unsafe launch envelope")
    data = json.loads(path.read_text(encoding="utf-8"))
    path.unlink()
    os.chdir(data["cwd"])
    # Preserve only this new tmux session's identity, never the gateway's parent pane.
    for name in ("TMUX", "TMUX_PANE"):
        data["env"].pop(name, None)
        if name in os.environ:
            data["env"][name] = os.environ[name]
    os.execve(data["argv"][0], data["argv"], data["env"])


HOLD_RETRY = (2, 5, 10, 20, 30)
HOLD_BACK = 8  # attached again this long (past SSH's 6 s connect wait): the board takes sends again
HOLD_SETTLED = 60  # a connection that lasted this long starts the waits over
HOLD_FIRST_GRACE = 15  # an SSH that fails this soon after opening never ran the step


# Modes a run turned on through the dropped connection (mouse reports, bracketed paste) are
# off while the board terminal waits, so a wheel or a paste does not print escape codes.
HOLD_RESET = "\x1b[?1000l\x1b[?1002l\x1b[?1003l\x1b[?1006l\x1b[?2004l\x1b[?25h"


def _hold_waiting(path, waiting):
    """The mark the board reads while this terminal reconnects (a Claude send waits for it)."""
    if not path:
        return
    path = Path(path)
    try:
        if waiting:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            path.touch(mode=0o600)
        else:
            path.unlink(missing_ok=True)
    except OSError:
        pass


def _hold_quiet(quiet, saved=None):
    """No echo while waiting (keys typed then are dropped anyway); the saved modes back after."""
    try:
        if quiet:
            saved = termios.tcgetattr(0)
            modes = list(saved)
            modes[3] &= ~termios.ECHO
            termios.tcsetattr(0, termios.TCSANOW, modes)
            return saved
        if saved is not None:
            termios.tcsetattr(0, termios.TCSANOW, saved)
    except (termios.error, OSError, ValueError):
        pass
    return None


def _hold_ended(path):
    """Its user stopped this terminal reconnecting (Ctrl+C): the board's sweep ends the run on
    that host once the host is back, as for a terminal closed from the board."""
    if not path:
        return
    try:
        Path(path).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        Path(path).with_name(Path(path).name + ".ended").touch(mode=0o600)
    except OSError:
        pass


def _hold_loop(spec, run=subprocess.call, sleep=time.sleep, clock=time.monotonic, out=None, timer=threading.Timer):
    """A board terminal whose run another host keeps in its own tmux: reconnect after a
    dropped connection (SSH exit 255) by attaching again, never starting anything. Any other
    exit (the run ended, Ctrl+C, a refusal) ends the terminal with that code."""
    out = out or sys.stdout
    wait_path = spec.get("wait")
    argv, attempt, opened = spec["first"], 0, clock()
    try:
        while True:
            started, back = clock(), None
            if argv is not spec["first"]:
                # Still marked while connecting and a moment after: a send then could be
                # split or dropped. Attached that long, the board takes sends again.
                back = timer(HOLD_BACK, _hold_waiting, (wait_path, False))
                back.daemon = True
                back.start()
            try:
                code = run(argv)
            except KeyboardInterrupt:
                # Ctrl+C while attaching again (the terminal is not raw yet): as while waiting.
                if back is not None:
                    back.cancel()
                    _hold_ended(wait_path)
                return 130
            if back is not None:
                back.cancel()
            if code != 255:
                return code if code >= 0 else 1
            if argv is spec["first"] and clock() - opened < HOLD_FIRST_GRACE:
                return 255  # The connection never came up: report it, no loop.
            if clock() - started >= HOLD_SETTLED:
                attempt = 0
            wait = HOLD_RETRY[min(attempt, len(HOLD_RETRY) - 1)]
            attempt += 1
            _hold_waiting(wait_path, True)
            try:
                termios.tcflush(0, termios.TCIFLUSH)
            except (termios.error, OSError, ValueError):
                pass
            out.write(HOLD_RESET + "\r\n[하던 일] 기기 연결이 끊겼습니다. 실행은 그 기기에서 계속되고, "
                      "%d초 뒤 다시 연결합니다… (Ctrl+C를 누르면 다시 연결하지 않고, 기기가 연결되면 그 기기의 "
                      "실행도 끝냅니다)\r\n" % wait)
            out.flush()
            saved = _hold_quiet(True)
            try:
                sleep(wait)
            except KeyboardInterrupt:
                _hold_ended(wait_path)
                return 130
            finally:
                _hold_quiet(False, saved)
            try:
                # Keys typed while away never reach the run.
                termios.tcflush(0, termios.TCIFLUSH)
            except (termios.error, OSError, ValueError):
                pass
            argv = spec["again"]
    finally:
        _hold_waiting(wait_path, False)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--hold-loop":
        try:
            spec = json.loads(sys.argv[2])
            if not (isinstance(spec, dict) and all(isinstance(spec.get(k), list) and spec[k]
                                                   and all(isinstance(a, str) for a in spec[k]) for k in ("first", "again"))
                    and isinstance(spec.get("wait", ""), str)):
                raise ValueError("hold loop")
            # A stopped (Ctrl+Z) loop would leave the terminal frozen; SSH keeps its own keys.
            signal.signal(signal.SIGTSTP, signal.SIG_IGN)
        except ValueError:
            print("터미널 명령을 시작하지 못했습니다.", file=sys.stderr)
            sys.exit(1)
        try:
            sys.exit(_hold_loop(spec))
        except KeyboardInterrupt:
            sys.exit(130)
    if len(sys.argv) == 3 and sys.argv[1] == "--launch":
        try:
            _launch(sys.argv[2])
        except Exception:
            # Never print the envelope, environment, argv or a traceback into the PTY.
            print("터미널 명령을 시작하지 못했습니다.", file=sys.stderr)
            sys.exit(1)
    else:
        sys.exit("This module is started by the session board.")
