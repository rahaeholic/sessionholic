"""Freeze the first verified local Claude plan by native conversation, across resumes."""
import copy
import hashlib
import json
from pathlib import Path
import threading

from session_history import _read, _save
from usage import epoch
from usage_credit import OLD


def measured_plan(meter, started):
    """Use existing measurements only. The two organizations must be distinguishable."""
    try:
        reader = meter.second_credit
        sources = {c["id"]: c.get("source") for c in meter.cards}
        if (not meter.personal_helper or sources[reader.account] != "claude:token"
                or sources[reader.team.account] != "extra:team"):
            return "unknown"
        settings = (Path(meter.home) / ".claude/settings.json").stat()
        changed = max(settings.st_mtime, settings.st_ctime)
        now = meter.clock()
        profile = meter.history[reader.account][-1]
        team = meter.history[reader.team.account][-1]
        personal = reader.public()
        seat = reader.team.public()
        if not (changed < started <= now and changed < profile["at"] and
                all(0 <= now - r["at"] <= OLD for r in (profile, team, personal, seat)) and
                personal["status"] == seat["status"] == "ready"):
            return "unknown"
        # The personal screen supplies its own reset. The team screen is verified
        # against a separate seat meter and need not display a credit balance.
        maximum = epoch(personal["week"]["resetsAt"])
        other = team["reset"]
        if maximum == other or min(maximum, other) <= now:
            return "unknown"
        return {maximum: "max", other: "team"}.get(profile["reset"], "unknown")
    except (AttributeError, IndexError, KeyError, OSError, TypeError, ValueError, OverflowError):
        return "unknown"


def session_key(host, row):
    sid = row.get("sessionId")
    if isinstance(sid, str) and sid:
        return hashlib.sha256((host + "\0" + sid).encode()).hexdigest()


def default_profile(row):
    return not row.get("account") and row.get("home") in (None, "", ".claude")


class ClaudePlans:
    def __init__(self, state_dir, hosts, meter):
        self.path = Path(state_dir) / "claude-plans.json"
        self.hosts = {h["name"] for h in hosts if h.get("local")}
        self.meter = meter
        self.lock = threading.Lock()
        self.plans = {}
        self.writable = True
        try:
            records = json.loads(_read(self.path, 16 << 20))
            if not isinstance(records, dict) or any(v not in ("max", "team", "unknown") for v in records.values()):
                raise ValueError
            self.plans = records
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            self.writable = False  # Never overwrite an unreadable launch record.

    def state_key(self):
        return len(self.plans)

    def launch_plan(self, row):
        pid = row.get("pid")
        if type(pid) is not int or pid <= 0:
            return "unknown"
        try:
            path = Path(self.meter.home) / ".claude/sessions" / f"{pid}.json"
            native = json.loads(path.read_bytes())
            started = native["startedAt"] / 1000
            if (native["pid"] == pid and native["sessionId"] == row["sessionId"]
                    and native["kind"] == "interactive" and native["entrypoint"] == "cli"
                    and int(started) == row.get("startedAt")):
                return measured_plan(self.meter, started)
        except (AttributeError, KeyError, OSError, TypeError, ValueError, OverflowError):
            pass
        return "unknown"

    def observe(self, host, data):
        if (host not in self.hosts or not self.writable or
                ((data.get("sourceStatus") or {}).get("claude") or {}).get("ok") is False):
            return
        with self.lock:
            added = {}
            for row in data.get("claude", []):
                if not default_profile(row) or row.get("linkConfidence") == "estimated":
                    continue
                key = session_key(host, row)
                if key and key not in self.plans and row.get("pid"):
                    plan = self.launch_plan(row)
                    added[key] = plan if added.get(key, plan) == plan else "unknown"
            if added:
                try:
                    self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    records = {**self.plans, **added}
                    _save(self.path, json.dumps(records).encode())
                    self.plans = records
                except OSError:
                    pass

    def decorate(self, snapshot, in_place=False):
        result = snapshot if in_place else copy.deepcopy(snapshot)
        plans = self.plans
        for host in result["hosts"]:
            if host["name"] in self.hosts:
                for row in (host.get("data") or {}).get("claude", []):
                    if default_profile(row):
                        row["claudePlan"] = plans.get(session_key(host["name"], row), "unknown")
        return result
