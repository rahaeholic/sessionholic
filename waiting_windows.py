"""Windows that wait on a question no listed session shows.

Claude Code asks whether to trust a new folder before its session exists, so a window stopped
there is in no session list; a run opened from a launcher can wait on a permission the same way.
This reads the visible screen of the board's open terminals (and of a private integration's own,
`server.gideon_terminals`) and says which wait, on what question and for which folder.

Trusting is sent only for one exact window at a time and only after its screen, read again now,
shows the same question for the same folder. Nothing here runs on its own.
"""
import hashlib
import re
import threading
import time

from chat import parse_menu
from launch import scrub_text

ID = re.compile(r"[a-f0-9]{32}")
FINGERPRINT = re.compile(r"[0-9a-f]{64}")
CACHE_SECONDS = 8
SETTLE_SECONDS = 0.3
ANSWER_SECONDS = 6
BOT_KEYS = {"gideon:": "기디언"}
FOOTER = "enter to confirm · esc to cancel"
YES = re.compile(r"Yes, I trust this (?:folder|repository|folder and its repository)")


class Changed(ValueError):
    """The window no longer shows the question the person answered. Nothing was sent."""


def _rows(screen):
    return [line.strip() for line in str(screen or "").splitlines() if line.strip()]


def _path(rows):
    """A folder a narrow screen may have wrapped, from the rows it fills."""
    text = "".join(rows)
    return text if text.startswith(("/", "~")) and len(text) <= 1024 else None


def trust_question(screen):
    """Claude Code's folder or repository trust question when it is the last thing on the
    screen: {folder, repository, warnings, chosen, fingerprint}. None for any other screen."""
    rows = _rows(screen)
    if len(rows) < 5 or rows[-1] != FOOTER:
        return None
    no, yes = rows[-3], rows[-2]
    marks = [row.startswith("❯") for row in (no, yes)]
    if no.lstrip("❯ ") != "No, exit" or not YES.fullmatch(yes.lstrip("❯ ")) or sum(marks) != 1:
        return None
    starts = [index for index, row in enumerate(rows) if row in ("Trust this repository?", "Accessing workspace:")]
    if not starts:
        return None
    body = rows[starts[-1]:-3]
    folder = repository = None
    if body[0] == "Trust this repository?":
        opened = next((i for i, row in enumerate(body) if re.match(r"Opened from(?: |$)", row)), None)
        files = next((i for i, row in enumerate(body) if row.startswith("Files here can run code")), None)
        if files is None:
            return None
        repository = _path(body[1:opened if opened is not None else files])
        folder = _path([body[opened][len("Opened from"):].strip(), *body[opened + 1:files]]) if opened is not None else repository
        if repository is None:
            return None
    else:
        check = next((i for i, row in enumerate(body) if row.startswith("Quick safety check")), None)
        if check is None:
            return None
        folder = _path(body[1:check])
        part = next((i for i, row in enumerate(body) if row == "This folder is part of the repository at:"), None)
        if part is not None:
            end = next((i for i, row in enumerate(body) if i > part and row.startswith("Saying yes trusts")), None)
            repository = _path(body[part + 1:end]) if end is not None else None
            if repository is None:
                return None
    if folder is None:
        return None
    return {"kind": "trust", "folder": folder, "repository": repository,
            "warnings": [row.lstrip("⚠ ") for row in body if row.startswith("⚠")][:6],
            "chosen": "yes" if marks[1] else "no",
            "fingerprint": hashlib.sha256("\n".join([*body, yes.lstrip("❯ ")]).encode()).hexdigest()}


def menu_question(screen):
    """Any other numbered question at the bottom of a CLI's screen; a launcher's own menu is not one."""
    rows = _rows(screen)
    if not rows or not re.search(r"\besc to cancel\b", rows[-1], re.I):
        return None
    menu = parse_menu(screen)
    if menu is None:
        return None
    asked = [" ".join(line.split()) for line in str(menu["question"]).splitlines() if line.strip()]
    return {"kind": "permission" if "Do you want to proceed?" in asked else "question",
            "question": scrub_text(asked[-1])[:300] if asked else "",
            "agent": "claude" if re.search(r"tab to amend|Do you want to proceed\?", str(screen)) else None,
            "fingerprint": menu["fingerprint"]}


class WaitingWindows:
    def __init__(self, server, sleep=time.sleep, clock=time.monotonic):
        self.server, self.sleep, self.clock = server, sleep, clock
        self.lock, self.reading = threading.Lock(), threading.Lock()
        self.cached = None

    def places(self):
        """(terminals, workflow) of the board, then of the private integration when it has its own."""
        out = [(self.server.terminals, self.server.workflow)]
        own = getattr(self.server, "gideon_terminals", None)
        if own:
            out.append((own[0], own[1]))
        return out

    @staticmethod
    def _open(terminals):
        # Never list(): it also closes idle connections.
        with terminals.lock:
            return [(item.record["id"], str(item.record.get("key") or ""), dict(item.record.get("metadata") or {}),
                     item.last_used_at) for item in terminals.terminals.values()
                    if item.alive and not item.record.get("closed")]

    @staticmethod
    def _look(terminals, identifier):
        screen = terminals.capture(identifier, touch=False)
        return trust_question(screen) or menu_question(screen)

    def list(self):
        with self.reading:
            if self.cached and self.clock() - self.cached[0] < CACHE_SECONDS:
                return self.cached[1]
            windows = []
            for place, (terminals, _workflow) in enumerate(self.places()):
                for identifier, key, info, used in self._open(terminals):
                    try:
                        asked = self._look(terminals, identifier)
                    except (RuntimeError, ValueError, KeyError, OSError):
                        continue
                    if asked is None:
                        continue
                    native = info.get("nativeSource") or {}
                    windows.append({**asked, "id": identifier, "board": place == 0, "host": info.get("host"),
                                    "agent": asked.get("agent") or info.get("program") or info.get("agent") or
                                    ("claude" if asked["kind"] == "trust" else None),
                                    "title": scrub_text(str(info.get("title") or "")),
                                    "bot": next((name for start, name in BOT_KEYS.items() if key.startswith(start)), None),
                                    "session": native.get("sessionId") or native.get("id"),
                                    "since": info.get("createdAt") or used})
            result = {"windows": windows}
            self.cached = (self.clock(), result)
            return result

    def act(self, data):
        """Trust or close one window, if it still asks exactly what the person saw."""
        action, identifier, seen = data.get("action"), data.get("id"), data.get("fingerprint")
        if action not in ("trust", "close"):
            raise ValueError("할 일을 확인해 주세요.")
        if not isinstance(identifier, str) or not ID.fullmatch(identifier) or \
                not isinstance(seen, str) or not FINGERPRINT.fullmatch(seen):
            raise ValueError("창과 물음을 확인해 주세요.")
        with self.lock:
            self.cached = None
            try:
                for terminals, workflow in self.places():
                    if any(row[0] == identifier for row in self._open(terminals)):
                        break
                else:
                    raise Changed("이 창은 이미 닫혔어요.")
                asked = self._look(terminals, identifier)
                if asked is None or asked["fingerprint"] != seen:
                    raise Changed("그사이 물음이 바뀌었거나 사라져서 아무것도 보내지 않았어요.")
                if action == "close":
                    return self._close(terminals, workflow, identifier)
                if asked["kind"] != "trust" or data.get("folder") != asked["folder"]:
                    raise Changed("화면에 적힌 폴더를 묻는 창이 아니라서 보내지 않았어요.")
                return self._trust(terminals, identifier, asked)
            finally:
                self.cached = None

    def _trust(self, terminals, identifier, asked):
        if asked["chosen"] == "no":
            terminals.send_keys(identifier, ["Down"])
            self.sleep(SETTLE_SECONDS)
            asked, before = self._look(terminals, identifier), asked
            if asked is None or asked["fingerprint"] != before["fingerprint"] or asked.get("chosen") != "yes":
                raise Changed("‘믿기’가 골라진 것을 확인하지 못해 보내지 않았어요. 창을 열어 확인해 주세요.")
        terminals.send_keys(identifier, ["Enter"])
        deadline = self.clock() + ANSWER_SECONDS
        while self.clock() < deadline:
            self.sleep(SETTLE_SECONDS)
            try:
                now = self._look(terminals, identifier)
            except (RuntimeError, ValueError, KeyError, OSError):
                break
            if now is None or now["fingerprint"] != asked["fingerprint"]:
                return {"status": "trusted"}
        return {"status": "unconfirmed"}

    @staticmethod
    def _close(terminals, workflow, identifier):
        with terminals.lock:
            info = dict(terminals.terminals[identifier].record.get("metadata") or {})
        terminals.close_terminal(identifier)
        row = {**info, "id": identifier, "closedReason": "user", "closeEffect": "terminal"}
        try:
            workflow.remember_recovery(row)
            workflow.end_hold(row)
        except (RuntimeError, ValueError, OSError):
            return {"status": "closed", "cleanupPending": True}
        return {"status": "closed"}
