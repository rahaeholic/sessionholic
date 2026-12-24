"""Optional agent usage (remaining limits) from helper commands on the board host.

Enabled only by the host settings' `usage` section (`provider: "helper"`). Each helper is
a local program that prints one JSON object with `schema_version: 1`:

- Codex: `<python> <resources>/<codexHelper> <codex> --json --accounts <key>...` prints
  `accounts: [{key, status, windows: {five_hour, weekly: {remaining, resets_at}}, credits}]`.
- Claude: `<python> <resources>/<claudeHelper> <claude>` prints
  `{status, usage: {windows: {five_hour, seven_day: {used_percentage, resets_at}}}}`.

Helpers run with a fixed PATH, HOME, USER and LANG only (no keys or tokens), no stdin,
stderr discarded, a 45 second limit and 64KiB of output. Reads happen while a board is
open: a page read refreshes after `intervalSeconds`, a manual refresh after
`manualIntervalSeconds`. A failed read keeps the last good numbers, marked as stale.

Claude is read first on this host's long-lived Claude Code token (`~/.claude/settings.json`
env `CLAUDE_CODE_OAUTH_TOKEN`, the one every machine uses): the usage endpoint needs a
`user:profile` scope that token lacks, so one short Haiku turn through the `claude` CLI (no
settings, hooks, tools or saved session) returns the subscription windows in its
`rate_limit_event`. Being a model turn, it runs at most every CLAUDE_TOKEN_EVERY seconds unless
a refresh is asked for. Only when that fails does the helper (a claude.ai login) answer.

With `accounts` in the settings the answer also has one card per account (`accounts`), what
needs attention (`alerts`) and the last lines of `routingLog` (`routes`); `providers` stays as
it was. A card names its `source`: `codex:<key>`, `claude:personal`, `claude:token` or
`extra:<key>` (an entry of `accountsHelper`'s `accounts` object, each in the shape of its kind's
helper). Helpers may add `credits` and `plan` to a Codex account and `details` to a Claude one:
`{plan, scoped: [{label, remaining}], breakdown: [{key, percent}], extra_usage: bool}`. A value
no helper gave stays null; nothing is estimated in its place. Weekly readings are kept in the
state folder (`history`), and the pace is the decrease actually recorded there in the last 48
hours and since the last reset, never an average assumed from the limit. A card's `at` is when its
value was measured (a helper's `usage.captured_at`, or the token turn), not when the board asked.
`creditHelper` adds `freeCredit` to one card (usage_credit.py), `deadlinesFile` adds `deadlines` (usage_deadlines.py).
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import copy
import json
import os
from pathlib import Path
import re
import subprocess
import threading
import time

SCHEMA_VERSION = 1
TIMEOUT = 45
OUTPUT_LIMIT = 65536
STATUS = {"login_required": "로그인 필요", "mismatch": "계정 불일치", "unavailable": "조회 실패",
          "auth_changed": "인증 변경됨", "skipped": "조회 보류", "not_supported": "구독 잔량 미제공"}
CLAUDE_TOKEN_EVERY = 900
HISTORY_KEEP = 30 * 86400
PACE_WINDOW = 48 * 3600
PACE_MIN = 12 * 3600  # a shorter record says too little about a day
RESET_JUMP = 5  # percent more left than the reading before: the limit started again
WEEK = 7 * 86400
SOON = 86400  # "resets soon"
PLENTY = 20  # percent still left that is worth using before a reset
ROUTES_SHOWN = 6
PARTS = {"claude_duet": "duet", "claude_code": "code"}


def epoch(value):
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() if isinstance(value, str) else None
    except ValueError:
        return None


def pace(rows, now):
    """Percent of the weekly limit used per day, from recorded readings of the last 48 hours: the
    sum of the decreases since the last reset (another reset time, or clearly more left than
    before). None when they span under 12 hours, or when their own week is already over."""
    rows = sorted((r for r in rows if 0 <= now - r["at"] <= PACE_WINDOW), key=lambda r: r["at"])
    for index in range(len(rows) - 1, 0, -1):
        before, after = rows[index - 1], rows[index]
        moved = before.get("reset") and after.get("reset") and abs(after["reset"] - before["reset"]) >= 43200
        if moved or after["weekly"] - before["weekly"] > RESET_JUMP:
            rows = rows[index:]
            break
    if (len(rows) < 2 or rows[-1]["at"] - rows[0]["at"] < PACE_MIN
            or rows[-1].get("reset") and rows[-1]["reset"] <= now):
        return None
    used = sum(max(0.0, before["weekly"] - after["weekly"]) for before, after in zip(rows, rows[1:]))
    span = rows[-1]["at"] - rows[0]["at"]
    return {"perDay": round(used / (span / 86400), 1), "hours": round(span / 3600, 1), "since": int(rows[0]["at"]),
            "from": rows[0]["weekly"], "to": rows[-1]["weekly"]}


def outlook(left, reset, speed, now):
    """(state, when it runs out): empty, runout, gain, save or ok; None without a weekly value.
    runout and gain need a recorded pace."""
    if left is None or not reset or reset <= now:
        return None, None
    days = (reset - now) / 86400
    if left <= 0:
        return "empty", None
    if speed and speed["perDay"] > 0 and left / speed["perDay"] < days:
        return "runout", int(now + left / speed["perDay"] * 86400)
    if speed and reset - now <= SOON and left - speed["perDay"] * days >= PLENTY:
        return "gain", None
    if left < 15 or (not speed and left + 5 < (reset - now) / WEEK * 100):
        return "save", None
    return "ok", None


def token_usage(output):
    """The helper's Claude shape from a `claude -p --output-format stream-json` run: the last
    rate_limit_event's unified windows (utilization 0..1, resetsAt epoch seconds), else None."""
    info = None
    for line in output.decode("utf-8", "replace").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == "rate_limit_event" and isinstance(event.get("rate_limit_info"), dict):
            info = event["rate_limit_info"]
    windows = (info or {}).get("unifiedWindows") if isinstance((info or {}).get("unifiedWindows"), dict) else {}
    found = {}
    for field in ("seven_day", "five_hour"):
        window = windows.get(field)
        used = window.get("utilization") if isinstance(window, dict) else None
        if isinstance(used, bool) or not isinstance(used, (int, float)):
            continue
        resets = window.get("resetsAt")
        found[field] = {"used_percentage": used * 100,
                        "resets_at": datetime.fromtimestamp(resets, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                        if isinstance(resets, int) and not isinstance(resets, bool) and resets > 0 else None}
    if not found:
        return None
    overage = {"rejected": False, "allowed": True}.get(info.get("overageStatus"))
    return {"schema_version": SCHEMA_VERSION, "status": "ready", "usage": {"windows": found},
            **({} if overage is None else {"extra_usage": overage})}


class UsageMeter:
    """Remaining limits from configured helpers, read only while a board is open."""

    def __init__(self, config, runner=None, clock=time.time, threaded=True, home=None, token_reader=None,
                 history=None, credit=None):
        self.resources, self.python = Path(config["resources"]), Path(config["python"])
        self.path, self.home = config["path"], str(home if home is not None else Path.home())
        self.codex_helper, self.codex = config.get("codexHelper"), config.get("codex")
        self.claude_helper, self.claude = config.get("claudeHelper"), config.get("claude")
        self.personal_helper = config.get("personalClaudeHelper")
        self.claude_labels = config.get("claudeLabels", ("개인", "회사"))
        self.accounts = tuple((row["key"], row["label"]) for row in config.get("codexAccounts", ()))
        self.interval, self.manual_interval = config["intervalSeconds"], config["manualIntervalSeconds"]
        self.runner = runner or self.run_helper
        self.token_reader = token_reader or self.read_claude_token
        self.clock, self.threaded = clock, threaded
        self.lock = threading.Lock()
        self.providers, self.fetched_at, self.error = [], None, None
        self.attempted, self.refreshing = 0.0, False
        self.claude_token_value, self.claude_token_at = None, 0.0
        self.cards = tuple(config.get("accounts", ()))
        self.accounts_helper = config.get("accountsHelper")
        self.routing_log = config.get("routingLog")
        self.deadlines_file = config.get("deadlinesFile")
        self.sample_every = config.get("historyIntervalSeconds")
        self.history_path = Path(history) if history else None
        self.history = self.load_history() if self.cards else {}
        self.sources = {}
        self.stopped = threading.Event()
        self.credit, self.second_credit, self.device = credit, None, None
        if credit and config.get("secondCreditAccount"):
            from usage_credit import OrganizationMeter
            self.second_credit = OrganizationMeter({**config, "creditAccount": config["secondCreditAccount"]},
                                            credit.path.with_name("usage-credit-second.json") if credit.path else None,
                                            home=self.home)
            self.second_credit.profile = ["info"]
            self.second_credit.reference = lambda key: self.sources.get(key, {})
            if not self.second_credit.status:
                self.second_credit.status = "login_required"
                self.second_credit.tried = int(self.clock())
        self.api_credit = None
        if (credit and any(c["id"] == "openai-api" and c["kind"] == "api" for c in self.cards)
                and (self.resources / "api_usage.py").is_file()):
            from usage_api import ApiMeter, INTERVAL
            self.api_credit = ApiMeter({**config, "creditAccount": "openai-api", "creditHelper": "api_usage.py",
                                        "creditIntervalSeconds": INTERVAL},
                                       credit.path.with_name("usage-api.json") if credit.path else None,
                                       clock=self.clock, home=self.home)
        if config.get("deviceAccount"):
            from usage_device import DeviceLogin
            self.device = DeviceLogin(self, config["deviceAccount"])

    def after_login(self):
        # Wait out a sample that may have started before credentials were saved.
        while not self.stopped.wait(0.2):
            with self.lock:
                if not self.refreshing:
                    self.refreshing, self.attempted = True, self.clock()
                    break
        else:
            return
        self.collect()

    def start_sampling(self):
        """With `historyIntervalSeconds`, one read that often even while no board is open:
        the pace needs readings from hours nobody was looking."""
        if self.cards and self.sample_every:
            threading.Thread(target=self.sample, daemon=True, name="usage-history").start()

    def sample(self):
        while not self.stopped.wait(60):
            if self.clock() - max(self.attempted, self.fetched_at or 0) >= self.sample_every:
                self.snapshot(refresh=True)

    def helpers(self):
        return [self.resources / name for name in (self.codex_helper, self.personal_helper or self.claude_helper) if name]

    def available(self):
        return self.python.is_file() and any(path.is_file() for path in self.helpers())

    def snapshot(self, refresh=False, force=False):
        with self.lock:
            now = self.clock()
            due = now - self.attempted >= (self.manual_interval if force else self.interval)
            start = (refresh or force) and due and not self.refreshing and self.available()
            if start:
                self.refreshing, self.attempted = True, now
            result = self.public()
        if start:
            if self.threaded:
                threading.Thread(target=self.collect, kwargs={"force": force}, daemon=True).start()
            else:
                self.collect(force=force)
                with self.lock:
                    result = self.public()
        return result

    def public(self):
        if not self.available():
            return {"available": False, "error": "사용량 조회 도구를 확인해 주세요.", "providers": [],
                    "refreshing": False, "fetchedAt": None}
        result = {"available": True, "refreshing": self.refreshing, "fetchedAt": self.fetched_at,
                  "error": self.error, "providers": copy.deepcopy(self.providers)}
        if self.cards:
            accounts = [self.card(card) for card in self.cards]
            for account in accounts:
                if self.api_credit and account["id"] == self.api_credit.account:
                    self.api_credit.attach(account)
                if self.second_credit and account["id"] == self.second_credit.team.account:
                    from usage_credit import attach
                    attach(account, self.second_credit.team.public())
                for reader in (self.credit, self.second_credit):
                    if reader and account["id"] == reader.account:
                        from usage_credit import attach
                        attach(account, reader.public(account["weekly"] if account["status"] == "ready" else None))
            if self.deadlines_file:
                import usage_deadlines
                entries, whole = usage_deadlines.load(self.deadlines_file)
                entries = usage_deadlines.with_screen(entries, accounts)
                rows = usage_deadlines.public(entries, accounts, self.clock(), self.history)
                usage_deadlines.first(accounts, rows, self.clock())
                result.update(deadlines=rows, deadlinesReadable=whole)
            result.update(accounts=accounts, alerts=self.alerts(accounts), routes=self.routes())
        return result

    def run_helper(self, argv):
        try:
            import pwd
            user = pwd.getpwuid(os.getuid()).pw_name
        except (ImportError, KeyError):
            user = os.environ.get("USER", "")
        # A fixed PATH (the CLIs may be scripts) and no API keys or tokens.
        env = {"PATH": self.path, "HOME": self.home, "USER": user, "LANG": "en_US.UTF-8"}
        try:
            done = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, timeout=TIMEOUT, env=env)
        except (OSError, subprocess.TimeoutExpired):
            return None
        if len(done.stdout) > OUTPUT_LIMIT:
            return None
        try:
            value = json.loads(done.stdout.decode("utf-8"))
        except (UnicodeError, ValueError):
            return None
        return value if isinstance(value, dict) and value.get("schema_version") == SCHEMA_VERSION else None

    def read_claude_token(self):
        """Claude usage on this host's long-lived token (module docstring), or None."""
        if not self.claude or not Path(self.claude).is_file():
            return None
        from suggestions import _token
        token = _token(Path(self.home))
        if not token:
            return None
        env = {"PATH": self.path, "HOME": self.home, "LANG": "en_US.UTF-8", "CLAUDE_CODE_OAUTH_TOKEN": token}
        workdir = Path(self.home) / ".local/state/session-board-usage"
        try:
            workdir.mkdir(mode=0o700, parents=True, exist_ok=True)
            done = subprocess.run([str(self.claude), "-p", ".", "--model", "haiku", "--no-session-persistence",
                                   "--tools", "", "--setting-sources", "", "--output-format", "stream-json", "--verbose"],
                                  stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                  timeout=TIMEOUT, env=env, cwd=str(workdir))
        except (OSError, subprocess.TimeoutExpired):
            return None
        if done.returncode or len(done.stdout) > 4 * OUTPUT_LIMIT:
            return None
        return token_usage(done.stdout)

    def claude_by_token(self, force):
        """The token reading, kept CLAUDE_TOKEN_EVERY seconds between automatic reads."""
        now = self.clock()
        if not force and self.claude_token_value is not None and now - self.claude_token_at < CLAUDE_TOKEN_EVERY:
            return self.claude_token_value
        value = self.token_reader()
        if value is not None:
            self.claude_token_value, self.claude_token_at = value, now
        return value

    def collect(self, force=False):
        try:
            results, sources = [], {}
            with ThreadPoolExecutor(max_workers=4 if self.threaded else 1) as pool:
                codex = pool.submit(self.runner, [str(self.python), str(self.resources / self.codex_helper), str(self.codex),
                                                  "--json", "--accounts"] + [key for key, _ in self.accounts]) \
                    if self.codex_helper and (self.resources / self.codex_helper).is_file() else None
                # A failed company lookup must never fall through to a different login.
                helper = self.resources / self.personal_helper if self.personal_helper else None
                personal = pool.submit(self.runner, [str(self.python), str(helper), str(self.claude)]) \
                    if helper and helper.is_file() else None
                extra = pool.submit(self.runner, [str(self.python), str(self.resources / self.accounts_helper)]) \
                    if self.accounts_helper and (self.resources / self.accounts_helper).is_file() else None
                token = self.claude_by_token(force) if self.personal_helper else None
                codex, personal, extra = (job.result() if job else None for job in (codex, personal, extra))
            if self.codex_helper:
                try:
                    results.append(self.codex_provider(codex))
                except (ValueError, TypeError, AttributeError, OverflowError):
                    results.append(self.codex_provider(None))
            if self.personal_helper:
                results.append(self.claude_accounts(personal, token))
                sources.update({"claude:personal": personal, "claude:token": token})
            elif self.claude_helper:
                claude = None
                if (self.resources / self.claude_helper).is_file():
                    claude = self.claude_by_token(force)
                    if claude is None:
                        claude = self.runner([str(self.python), str(self.resources / self.claude_helper), str(self.claude)])
                results.append(self.safe_claude(claude))
                sources["claude:token"] = claude
            if self.cards:
                rows = codex.get("accounts") if isinstance(codex, dict) else None
                for row in rows if isinstance(rows, list) else ():
                    if isinstance(row, dict) and isinstance(row.get("key"), str):
                        sources["codex:" + row["key"]] = row
                rows = extra.get("accounts") if isinstance(extra, dict) else None
                for key, row in rows.items() if isinstance(rows, dict) else ():
                    sources["extra:" + str(key)] = row
                self.keep_sources(sources)
            previous = {item["id"]: item for item in self.providers}
            providers = []
            for item in results:
                if item is None:
                    continue
                if not item.get("rows") and item["status"] != "ready" and previous.get(item["id"], {}).get("status") in ("ready", "stale"):
                    # Keep the last good numbers, clearly marked as earlier ones.
                    kept = copy.deepcopy(previous[item["id"]])
                    kept["status"], kept["note"] = "stale", "이전 조회 값입니다. 최신 조회에 실패했습니다."
                    item = kept
                providers.append(item)
            with self.lock:
                self.providers = providers
                self.fetched_at = int(self.clock())
                self.error = None if providers else "사용량을 확인하지 못했습니다."
        except Exception:
            with self.lock:
                self.error = "사용량을 확인하지 못했습니다."
        finally:
            with self.lock:
                self.refreshing = False

    # ---------- account cards ----------
    def load_history(self):
        found, now = {}, self.clock()
        try:
            lines = self.history_path.read_text().splitlines() if self.history_path else []
        except (OSError, UnicodeError):
            lines = []
        for line in lines:
            try:
                row = json.loads(line)
                if now - row["at"] <= HISTORY_KEEP and isinstance(row["weekly"], (int, float)):
                    found.setdefault(row["id"], []).append({"at": row["at"], "weekly": row["weekly"], "reset": row.get("reset")})
            except (ValueError, KeyError, TypeError):
                continue
        return found

    def keep_sources(self, sources):
        """The new reading of each card, or its last good one marked stale; weekly values go to the history."""
        now, added = int(self.clock()), []
        for card in self.cards:
            name = card.get("source")
            if not name:
                continue
            try:
                value = self.reading(card["kind"], sources.get(name))
            except (ValueError, TypeError, AttributeError, OverflowError):
                value = {"status": "error", "note": "조회 실패"}
            before = self.sources.get(card["id"])
            if value["status"] != "ready" and before and before.get("weekly"):
                self.sources[card["id"]] = {**before, "status": "stale", "note": value["note"]}
                continue
            value["at"] = self.measured_at(name, sources.get(name), now)
            self.sources[card["id"]] = value
            weekly = (value.get("weekly") or {}).get("remaining")
            rows = self.history.setdefault(card["id"], [])
            if weekly is not None and (not rows or value["at"] > rows[-1]["at"]):
                row = {"at": value["at"], "weekly": weekly, "reset": epoch(value["weekly"]["resetsAt"])}
                rows.append(row)
                added.append({"id": card["id"], **row})
        if added and self.history_path:
            try:
                with self.history_path.open("a", encoding="utf-8") as out:
                    out.write("".join(json.dumps(row) + "\n" for row in added))
                self.history_path.chmod(0o600)
            except OSError:
                pass

    def measured_at(self, name, data, now):
        """When this value was measured: a helper may answer with what its CLI had kept."""
        usage = data.get("usage") if isinstance(data, dict) else None
        at = epoch(usage.get("captured_at")) if isinstance(usage, dict) else None
        if at is None and name == "claude:token" and self.claude_token_at:
            at = self.claude_token_at
        return int(at) if at is not None and 0 < at <= now else now

    def reading(self, kind, data):
        """One account's helper answer as a card's values."""
        if not isinstance(data, dict):
            return {"status": "error", "note": "조회 실패"}
        if data.get("status") != "ready":
            return {"status": "error", "note": STATUS.get(data.get("status"), "조회 실패")}
        codex = kind == "codex"
        windows = (data.get("windows") if codex else (data.get("usage") or {}).get("windows")) or {}
        details = data.get("details") if isinstance(data.get("details"), dict) else None

        def window(field):
            value = windows.get(field) or {}
            left = self.remaining(value.get("remaining") if codex else value.get("used_percentage"))
            if left is None:
                return None
            return {"remaining": left if codex else 100 - left, "resetsAt": self.reset(value.get("resets_at"))}

        out = {"status": "ready", "note": None, "weekly": window("weekly" if codex else "seven_day"), "fiveHour": window("five_hour"),
               "credits": self.credits(data.get("credits")) if codex else None, "detailed": codex or details is not None,
               "plan": data.get("plan") if codex else (details or {}).get("plan")}
        out["extraUsage"] = data.get("extra_usage") if isinstance(data.get("extra_usage"), bool) else None
        if details is not None:
            out["scoped"] = [{"label": str(row["label"])[:30], "remaining": self.remaining(row.get("remaining"))}
                             for row in (details.get("scoped") or [])[:4] if isinstance(row, dict) and row.get("label")]
            out["extraUsage"] = details.get("extra_usage") if isinstance(details.get("extra_usage"), bool) else None
            rows = details.get("breakdown")
            if isinstance(rows, list) and out["weekly"]:
                parts = {"duet": 0, "code": 0}
                for row in rows:
                    name = PARTS.get(row.get("key")) if isinstance(row, dict) else None
                    if name:
                        parts[name] += self.remaining(row.get("percent")) or 0
                parts["other"] = max(0, 100 - out["weekly"]["remaining"] - sum(parts.values()))
                out["parts"] = parts
        return out

    def card(self, card):
        base = {"id": card["id"], "kind": card["kind"], "name": card["name"], "use": card.get("use"), "plan": card.get("plan"),
                "status": "unsupported", "note": card.get("note"), "at": None, "weekly": None, "fiveHour": None, "parts": None,
                "scoped": None, "extraUsage": None, "credits": None, "detailed": False, "pace": None, "state": None, "runsOutAt": None}
        if self.device and card.get("source") == "codex:" + self.device.key:
            base.update(deviceLogin=True, signingIn=self.device.running, loginFailed=self.device.failed)
            if not (self.device.home / "auth.json").is_file():
                return {**base, "status": "error", "note": "로그인 필요"}
        if not card.get("source"):
            return base
        value = self.sources.get(card["id"])
        if value is None:
            return {**base, "status": "waiting", "note": "아직 읽지 않았어요"}
        plan = card.get("plan") or (value.get("plan") if isinstance(value.get("plan"), str) else None)
        result = {**base, **copy.deepcopy(value), "plan": plan}
        now, weekly = self.clock(), value.get("weekly") or {}
        result["pace"] = pace(self.history.get(card["id"], ()), now)
        if value["status"] == "ready":  # An earlier value says nothing about today.
            result["state"], result["runsOutAt"] = outlook(weekly.get("remaining"), epoch(weekly.get("resetsAt")), result["pace"], now)
        return result

    @staticmethod
    def alerts(accounts):
        """At most two: the first to run out before its reset, then plenty left just before one."""
        out = sorted((a for a in accounts if a["state"] == "runout"), key=lambda a: a["runsOutAt"])
        out += sorted((a for a in accounts if a["state"] == "gain"),
                      key=lambda a: (epoch((a.get("useFirst") or {}).get("until") or a["weekly"]["resetsAt"]) or 0, -a["weekly"].get("remaining", 0)))
        # One of each kind before a second of the same.
        kinds = [next((a for a in out if a["state"] == kind), None) for kind in ("runout", "gain")]
        first = [a for a in kinds if a]
        return [{"id": a["id"], "kind": a["state"]} for a in (first + [a for a in out if a not in first])[:2]]

    def routes(self):
        """The last choices an outside program logged (`routingLog`, one JSON object a line), newest first."""
        if not self.routing_log:
            return []
        try:
            with open(self.routing_log, "rb") as log:
                log.seek(0, 2)
                log.seek(max(0, log.tell() - OUTPUT_LIMIT))
                lines = log.read().decode("utf-8", "replace").splitlines()
        except OSError:
            return []
        rows = []
        for line in reversed(lines):
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and isinstance(row.get("at"), (int, float)) and not isinstance(row["at"], bool):
                rows.append({"at": int(row["at"]), **{key: row[key][:200] for key in ("target", "model", "reason") if isinstance(row.get(key), str)}})
                if len(rows) == ROUTES_SHOWN:
                    break
        return rows

    @staticmethod
    def remaining(value):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return max(0, min(100, int(round(value))))

    @staticmethod
    def reset(value):
        return value if isinstance(value, str) and len(value) <= 40 and re.fullmatch(r"[0-9T:.+\-Z]+", value) else None

    @staticmethod
    def credits(value):
        if not isinstance(value, dict):
            return None
        if value.get("unlimited") is True:
            return "무제한"
        try:
            return f"{int(round(float(value.get('balance')))):,}"
        except (TypeError, ValueError, OverflowError):
            return None

    def codex_provider(self, data):
        if not isinstance(data, dict) or not isinstance(data.get("accounts"), list):
            return {"id": "codex", "short": "CX", "label": "Codex", "remaining": None, "status": "error",
                    "note": "Codex 사용량을 확인하지 못했습니다.", "rows": []}
        accounts = {item.get("key"): item for item in data["accounts"] if isinstance(item, dict)}
        rows, summary, status = [], None, "error"
        # The first available configured account supplies the summary.
        for key, name in self.accounts:
            account = accounts.get(key) or {}
            if not isinstance(account.get("windows"), dict):
                account = {"status": account.get("status") if account.get("status") != "ready" else "unavailable"}
            ready = account.get("status") == "ready"
            windows = account.get("windows") if ready and isinstance(account.get("windows"), dict) else {}
            if any(windows.get(k) is not None and not isinstance(windows.get(k), dict) for k in ("five_hour", "weekly")):
                ready, windows = False, {}
            entries = [{"label": label, "remaining": self.remaining((windows.get(field) or {}).get("remaining")),
                        "resetsAt": self.reset((windows.get(field) or {}).get("resets_at"))}
                       for field, label in (("five_hour", "5시간"), ("weekly", "주간"))]
            rows.append({"name": name, "status": "ready" if ready else "error",
                         "note": None if ready else STATUS.get(account.get("status"), "조회 실패"),
                         "credits": self.credits(account.get("credits")) if ready else None,
                         "windows": entries if ready else []})
            if ready and status != "ready":
                status = "ready"
                values = [entry["remaining"] for entry in entries if entry["remaining"] is not None]
                summary = min(values) if values else None
        return {"id": "codex", "short": "CX", "label": "Codex", "remaining": summary, "status": status,
                "note": None, "rows": rows}

    def safe_claude(self, data):
        try:
            return self.claude_provider(data)
        except (ValueError, TypeError, AttributeError, OverflowError):
            return self.claude_provider(None)

    def claude_accounts(self, personal, company):
        rows = []
        for name, data in zip(self.claude_labels, (personal, company)):
            item = self.safe_claude(data)
            if item["remaining"] is None:
                rows.append({"name": name, "status": "error", "windows": [], "credits": None,
                             "note": item["note"] or "조회 실패"})
            else:
                rows.append({**item["rows"][0], "name": name})
        remaining = next((w["remaining"] for row in rows for w in row["windows"]
                          if w["remaining"] is not None), None)
        return {"id": "claude", "short": "CC", "label": "Claude Code", "rows": rows,
                "status": "ready" if remaining is not None else "error", "remaining": remaining, "note": None}

    def claude_provider(self, data):
        base = {"id": "claude", "short": "CC", "label": "Claude", "rows": []}
        if not isinstance(data, dict):
            return {**base, "remaining": None, "status": "error", "note": "Claude 사용량을 확인하지 못했습니다."}
        if data.get("status") != "ready":
            return {**base, "remaining": None, "status": "error",
                    "note": STATUS.get(data.get("status"), "조회 실패")}
        windows = ((data.get("usage") or {}).get("windows")) or {}
        entries = []
        # The weekly window leads; the 5-hour one stands in only when no weekly value is given.
        for field, label in (("seven_day", "7일"), ("five_hour", "5시간")):
            window = windows.get(field)
            used = self.remaining((window or {}).get("used_percentage"))
            entries.append({"label": label, "remaining": None if used is None else 100 - used,
                            "resetsAt": self.reset((window or {}).get("resets_at"))})
        values = [entry["remaining"] for entry in entries if entry["remaining"] is not None]
        return {**base, "remaining": values[0] if values else None, "status": "ready", "note": None,
                "rows": [{"name": "Claude Code", "status": "ready", "note": None, "credits": None, "windows": entries}]}
