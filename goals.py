"""The private, locked store the board's small files share, and the checks of work cards.

The goal list itself was removed on 2026-12-24 with its screens. Subclasses set their own
path and `_read`. Actor metadata is an explicit report or an inference, not an identity.
"""
from contextlib import contextmanager
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import stat
import threading
import time

import settings

STATUSES = ("todo", "in_progress", "waiting", "review", "done")
GOAL_ID = re.compile(r"[a-f0-9]{32}\Z")
NAME = re.compile(r"[A-Za-z0-9_.-]{1,40}\Z")
SESSION_ID = re.compile(r"[A-Za-z0-9_.:-]{1,128}\Z")
MAX_BYTES = 8 * 1024 * 1024
MAX_GOALS = 2000
HISTORY_LIMIT = 100
TEXT_LIMITS = {"title": 240, "completionCriteria": 8000, "current": 2000, "next": 2000,
               "waitingReason": 2000, "evidence": 8000, "project": 240}
FIELDS = set(TEXT_LIMITS) | {"status", "pinned", "archived", "sessions"}


class GoalError(Exception):
    def __init__(self, message, code="invalid_goal", status=400, **details):
        super().__init__(message)
        self.status = status
        self.payload = {"error": message, "code": code, **details}


def _text(value, limit, *, required=False):
    if (not isinstance(value, str) or len(value) > limit
            or any(ord(char) < 32 and char not in "\n\r\t" for char in value)
            or (required and not value.strip())):
        raise GoalError("작업 내용의 형식 또는 길이를 확인해 주세요.")
    return value.strip()


def _actor(value):
    if (not isinstance(value, dict) or set(value) != {"type", "label"}
            or value.get("type") not in ("user", "agent", "inferred")):
        raise GoalError("변경 주체는 사용자·에이전트 보고·추정 중 하나여야 합니다.")
    return {"type": value["type"], "label": _text(value.get("label"), 120, required=True)}


def _sessions(value):
    if not isinstance(value, list) or len(value) > 64:
        raise GoalError("작업에는 세션을 64개까지 연결할 수 있습니다.")
    result, seen = [], set()
    for ref in value:
        if not isinstance(ref, dict) or set(ref) - {"host", "agent", "id", "home", "point"}:
            raise GoalError("연결할 세션 정보를 확인해 주세요.")
        for field, pattern in (("host", NAME), ("agent", NAME), ("id", SESSION_ID)):
            if not isinstance(ref.get(field), str) or not pattern.fullmatch(ref[field]):
                raise GoalError("연결할 세션의 기기·도구·식별자가 필요합니다.")
        home = ref.get("home", "")
        if home is None:
            home = ""
        if (not isinstance(home, str) or len(home) > 128 or any(c.isspace() for c in home)
                or (home and (home.startswith("/") or ".." in home.split("/")
                              or not re.fullmatch(r"[A-Za-z0-9_./-]+", home)))):
            raise GoalError("세션의 계정 홈 식별자를 확인해 주세요.")
        # Existing Claude rows do not carry a home; Codex's default home is explicit.
        home = home or (".codex" if ref["agent"] == "codex" else ".claude" if ref["agent"] == "claude" else "")
        key = (ref["host"], ref["agent"], home, ref["id"])
        if key in seen:
            raise GoalError("같은 세션이 중복 연결되어 있습니다.")
        seen.add(key)
        result.append({"host": ref["host"], "agent": ref["agent"], "id": ref["id"], "home": home,
                       "point": _text(ref.get("point", ""), 1024)})
    return result


def _timestamp(value):
    if not isinstance(value, str) or len(value) > 40 or not value.endswith("Z"):
        raise ValueError("timestamp")
    datetime.fromisoformat(value[:-1] + "+00:00")


class Goals:
    def __init__(self, state_dir):
        # Lazy I/O: a bad goals file must not prevent conversations from starting.
        self.directory = Path(state_dir)
        self.path = self.directory / "goals.json"
        self.lock_path = self.directory / "goals.lock"
        self.lock = threading.Lock()

    @staticmethod
    def _unavailable():
        return GoalError("작업 기록을 안전하게 읽거나 저장하지 못했습니다. 기존 기록은 유지됩니다.",
                         "goals_unavailable", 503)

    @staticmethod
    def _private_file(fd):
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
            raise ValueError("private file")
        return info

    @contextmanager
    def _storage(self, *, write=False):
        with self.lock:
            fd = None
            try:
                directory = settings.safe_path(self.directory, directory=True, private=True, allow_missing=True)
                directory.mkdir(parents=True, exist_ok=True, mode=0o700)
                settings.safe_path(self.lock_path, private=True, allow_missing=True)
                fd = os.open(str(self.lock_path), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
                self._private_file(fd)
                deadline = time.monotonic() + 2
                while True:
                    try:
                        fcntl.flock(fd, (fcntl.LOCK_EX if write else fcntl.LOCK_SH) | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            raise self._unavailable()
                        time.sleep(0.01)
                yield
            except (OSError, ValueError, UnicodeError):
                raise self._unavailable() from None
            finally:
                if fd is not None:
                    os.close(fd)

    def _write(self, data):
        raw = (json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        if len(raw) > MAX_BYTES:
            raise GoalError("작업 기록 저장 한도에 도달했습니다. 기록 파일을 확인해 주세요.", "goals_full", 409)
        settings.safe_path(self.path, private=True, allow_missing=True)
        temporary = self.path.with_name(".goals-" + secrets.token_hex(12) + ".tmp")
        fd = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        finally:
            temporary.unlink(missing_ok=True)

    @staticmethod
    def _id(goal_id):
        if not isinstance(goal_id, str) or not GOAL_ID.fullmatch(goal_id):
            raise GoalError("작업 식별자가 올바르지 않습니다.")

    @staticmethod
    def _find(data, goal_id):
        for goal in data["goals"]:
            if goal["id"] == goal_id:
                return goal
        raise GoalError("작업을 찾지 못했습니다.", "goal_not_found", 404)
