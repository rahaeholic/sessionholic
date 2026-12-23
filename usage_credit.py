"""An account's credit that only its web page shows, read by a helper on the board host.

`usage.creditHelper` (a file in `resources`) is run as `<python> <helper> read`, never oftener
than `creditIntervalSeconds`, and as `<python> <helper> login` when the user asks for the window
to sign in with. Both print one JSON object with `schema_version: 1`:

    {status, captured_at, week: {used, limit, resets_at} | null, day: the same | null}

`status` is ready, login_required, check_needed (the page wants a person: nothing is tried
again until the user opens the window), closed (the sign-in window was put away) or unavailable.
A failure doubles the wait up to BACKOFF_MAX; the last good amounts stay, with the time they were
read. The state folder keeps those amounts and times, the last status and when it was tried.
The card named by `creditAccount` carries the answer as `freeCredit`.
"""
from datetime import datetime
import copy
import json
import os
from pathlib import Path
import subprocess
import threading
import time

READ_TIMEOUT, LOGIN_TIMEOUT = 90, 1000
BACKOFF_MAX = 6 * 3600
OLD = 90 * 60
STATUSES = ("ready", "login_required", "check_needed", "closed", "unavailable")


def _epoch(value):
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() if isinstance(value, str) else None
    except ValueError:
        return None


def _amount(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value < 1e7 else None


def limit_of(value):
    """{used, limit, resetsAt}, or None unless both amounts are there."""
    if not isinstance(value, dict):
        return None
    used, limit = _amount(value.get("used")), _amount(value.get("limit"))
    if used is None or not limit:
        return None
    resets = value.get("resets_at", value.get("resetsAt"))
    return {"used": used, "limit": limit, "resetsAt": resets if _epoch(resets) else None}


def screen(data):
    if not isinstance(data, dict):
        return {}
    result = {k: data[k] for k in ("duet", "code", "fable") if type(data.get(k)) is int and 0 <= data[k] <= 100}
    rows = data.get("resets")
    if isinstance(rows, list) and len(rows) <= 10 and all(
            isinstance(r, dict) and r.get("type") in ("weekly", "fable", "all") and _epoch(r.get("until"))
            and type(r.get("count")) is int and 0 <= r["count"] <= 99 for r in rows):
        result["resets"] = [{k: r[k] for k in ("type", "count", "until")} for r in rows]
    return {"screen": result} if result else {}


def attach(account, credit):
    account["freeCredit"] = credit
    if credit.get("otherAccount") or credit.get("old") or credit.get("status") != "ready":
        credit.pop("screen", None)
        return
    data = credit.get("screen", {})
    if "fable" in data and not any(x["label"] == "페이블" for x in account.get("scoped") or []):
        account["scoped"] = (account.get("scoped") or []) + [{"label": "페이블", "remaining": data["fable"]}]
    if "duet" in data and "code" in data and account.get("weekly") and not account.get("parts"):
        other = 100 - account["weekly"]["remaining"] - data["duet"] - data["code"]
        if other >= -1:
            account["parts"] = {"duet": data["duet"], "code": data["code"], "other": max(0, other)}


class CreditMeter:
    def __init__(self, config, path=None, runner=None, clock=time.time, threaded=True, home=None):
        self.argv = [str(config["python"]), str(Path(config["resources"]) / config["creditHelper"])]
        self.profile = []
        self.account, self.interval = config["creditAccount"], config["creditIntervalSeconds"]
        self.env_path, self.home = config["path"], str(home if home is not None else Path.home())
        self.path = Path(path) if path else None
        self.runner, self.clock, self.threaded = runner or self.run_helper, clock, threaded
        self.lock, self.stopped = threading.Lock(), threading.Event()
        self.busy = None  # "read" or "login" while its helper runs
        self.login_next = False  # asked for during a read: the two never share the window's store
        self.value, self.status, self.tried, self.fails = None, None, 0, 0
        self.load()

    def load(self):
        try:
            data = json.loads(self.path.read_text()) if self.path else {}
            week, at = limit_of(data.get("week")), data.get("at")
            if (week or screen(data.get("screen"))) and isinstance(at, int):
                self.value = {**screen(data.get("screen")), "at": at, "week": week, "day": limit_of(data.get("day"))}
            if data.get("status") in STATUSES and isinstance(data.get("tried"), int) and isinstance(data.get("fails"), int):
                self.status, self.tried, self.fails = data["status"], data["tried"], data["fails"]
        except (OSError, ValueError, AttributeError):
            pass

    def save(self):
        if not self.path:
            return
        temp = self.path.with_suffix(".tmp")
        try:
            with open(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as out:
                json.dump({**(self.value or {}), "status": self.status, "tried": self.tried, "fails": self.fails}, out)
            temp.replace(self.path)
        except OSError:
            pass

    def wait(self):
        """Seconds from the last try to the next; None: only after the user opened the window."""
        if self.status == "check_needed":
            return None
        if self.status == "login_required":
            return BACKOFF_MAX
        return min(BACKOFF_MAX, self.interval * 2 ** min(self.fails, 8))

    def start(self):
        threading.Thread(target=self.loop, daemon=True, name="usage-credit").start()

    def loop(self):
        while not self.stopped.wait(30):
            self.tick()

    def tick(self):
        with self.lock:
            wait = self.wait()
            if self.busy or wait is None or 0 <= self.clock() - self.tried < wait:
                return
            self.busy = "read"
        self.run("read")

    def login(self):
        """Open the helper's sign-in window: one at a time, after a read that is running."""
        with self.lock:
            if self.busy:
                self.login_next = self.busy == "read"
                return
            self.busy = "login"
        if self.threaded:
            threading.Thread(target=self.run, args=("login",), daemon=True, name="usage-credit-login").start()
        else:
            self.run("login")

    def run(self, mode):
        try:
            data = self.runner(self.argv + [mode] + self.profile, READ_TIMEOUT if mode == "read" else LOGIN_TIMEOUT)
        except Exception:
            data = None
        with self.lock:
            try:
                self.take(data if isinstance(data, dict) and data.get("schema_version") == 1 else {}, mode)
                self.save()
            finally:
                self.busy, again, self.login_next = None, self.login_next, False
        if again:
            self.login()

    def take(self, data, mode):
        now = int(self.clock())
        status = data.get("status") if data.get("status") in STATUSES else "unavailable"
        week = limit_of(data.get("week")) if status == "ready" else None
        if status == "closed":
            return  # Nobody signed in: what was known before still stands.
        if status == "ready" and not week and not screen(data.get("screen")):
            status = "unavailable"
        self.status, self.tried = status, now
        if status == "ready":
            at = _epoch(data.get("captured_at"))
            self.value = {**screen(data.get("screen")), "at": int(at) if at and at <= now else now, "week": week, "day": limit_of(data.get("day"))}
        self.fails = 0 if status == "ready" else self.fails + 1

    def public(self, weekly=None):
        """`weekly`: the card's own weekly limit. This credit starts again with it, so another
        reset time means that the window is signed in to some other account."""
        with self.lock:
            now, value = self.clock(), copy.deepcopy(self.value) or {"at": None, "week": None, "day": None}
            mine, reset = _epoch((weekly or {}).get("resetsAt")), _epoch((value["week"] or {}).get("resetsAt"))
            return {**value, "status": self.status or "waiting", "opening": self.busy == "login" or self.login_next,
                    "old": value["at"] is not None and now - value["at"] > OLD,
                    "otherAccount": bool(mine and reset and mine > now and reset > now and abs(mine - reset) > 3600)}

    def run_helper(self, argv, timeout):
        env = {"PATH": self.env_path, "HOME": self.home, "LANG": "en_US.UTF-8"}
        try:
            done = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                  timeout=timeout, env=env)
            return json.loads(done.stdout.decode("utf-8")) if len(done.stdout) <= 4096 else None
        except (OSError, subprocess.TimeoutExpired, UnicodeError, ValueError):
            return None


class OrganizationMeter(CreditMeter):
    """Validate web readings against the independent weekly allowance before saving."""
    reference = staticmethod(lambda key: {})

    def __init__(self, config, path=None, **options):
        super().__init__(config, path, **options)
        self.team = CreditMeter({**config, "creditAccount": "claude-team"},
                                self.path.with_name("usage-credit-team.json") if self.path else None, **options)

    def checked(self, data, label, key):
        if not isinstance(data, dict) or data.get("status") != "ready":
            return data if isinstance(data, dict) else {}
        card = self.reference(key)
        weekly = card.get("weekly") or {}
        reset, actual = _epoch(weekly.get("resetsAt")), _epoch(data.get("resets_at"))
        if (data.get("organization") != label or card.get("status") != "ready"
                or not reset or reset <= self.clock() or actual != reset
                or type(data.get("remaining")) is not int or type(weekly.get("remaining")) not in (int, float)
                or abs(weekly["remaining"] - data["remaining"]) > 3):
            return {"status": "unavailable"}
        return data

    def take(self, data, mode):
        if data.get("status") == "closed":
            return
        super().take(self.checked(data, "personal", self.account), mode)
        with self.team.lock:
            self.team.take(self.checked(data.get("team"), "team", self.team.account), mode)
            self.team.save()
