"""The board's machines' hardware, read only while someone looks (설정 `hardware`).

Each machine is read in its own thread (`runner(host)` returns hardware.py's JSON), so a slow
or sleeping one never holds up the rest. A failed read keeps the last good numbers, marked as
earlier ones, and waits longer before the next try. CPU use is the share of busy ticks between
two readings of the same machine.
"""
import copy
import datetime
import re
import threading
import time

MAX_BACKOFF = 8  # a failing machine is read at most every interval × 8
MAX_CPU_WINDOW = 3600  # CPU use is shown only from two readings at most an hour apart


def _count(value, limit=1 << 62):
    return value if type(value) is int and 0 <= value <= limit else None


def _share(part, whole):
    return round(100 * part / whole) if part is not None and whole else None


MAX_AGENTS = 16
MAX_CHOICES = 64
FIELD_ERRORS = ("파일 없음", "읽지 못함", "값 없음", "설정 오류", "시간 초과")
AGENT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,39}\Z")
OBSERVED_FIELDS = ("model", "effort", "at")
REVISION = re.compile(r"[0-9a-f]{16}\Z")
SURFACE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}\Z")


def _text(value, limit=120):
    """Trimmed text, never with a lone surrogate (it could not be sent as UTF-8), or None."""
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()[:limit].encode("utf-8", "replace").decode("utf-8")


def _timestamp(value):
    """Epoch seconds from a file time, a number of seconds or milliseconds, or an ISO time; else None.
    An ISO time without a zone is read in the board's local time."""
    try:
        if isinstance(value, str):
            text = value.strip()
            if re.fullmatch(r"\d{9,13}(\.\d+)?", text):
                value = float(text)
            else:
                parsed = datetime.datetime.fromisoformat(text.replace("Z", "+00:00").replace(" ", "T", 1))
                value = (parsed if parsed.tzinfo else parsed.astimezone()).timestamp()
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not value > 0:
            return None
        seconds = value / 1000 if value > 1e11 else value
        return int(seconds) if seconds < 1e10 else None
    except (ValueError, OverflowError, OSError):  # a strange time is no time, never a failed reading
        return None


def _field(raw):
    """{value[, at]} or {error}; anything else is no field."""
    if not isinstance(raw, dict):
        return None
    if "error" in raw:
        return {"error": raw["error"] if raw["error"] in FIELD_ERRORS else "읽지 못함"}
    value = _text(raw.get("value"))
    if value is None:
        return None
    field = {"value": value}
    at = raw.get("at")
    if isinstance(at, (str, int, float)) and not isinstance(at, bool):
        field["at"] = at.strip()[:120] if isinstance(at, str) else at
    return field


def _same(left, right):
    return left.strip().lower() == right.strip().lower()


def _texts(raw, limit, pattern=None):
    values = raw if isinstance(raw, list) else []
    texts = [_text(value) for value in values if pattern is None or (isinstance(value, str) and pattern.match(value))]
    return list(dict.fromkeys(text for text in texts if text))[:limit]


def _agent(row):
    """One agent of the policy as the page shows it, or None when it is not one."""
    if not isinstance(row, dict):
        return None
    agent_id = row.get("id") if isinstance(row.get("id"), str) and AGENT_ID.match(row["id"]) else None
    label, model = _text(row.get("label")), _text(row.get("model"))
    if agent_id is None or label is None or model is None:
        return None
    fallback = row.get("fallback") if isinstance(row.get("fallback"), dict) else {}
    fallback = {"model": _text(fallback.get("model")), "effort": _text(fallback.get("effort"))}
    fields = row.get("observed") if isinstance(row.get("observed"), dict) else {}
    item = {"id": agent_id, "label": label, "note": _text(row.get("note")),
            "surfaces": _texts(row.get("surfaces"), 16, SURFACE), "model": model, "effort": _text(row.get("effort")),
            "fallback": fallback if fallback["model"] else None,
            "observed": {name: _field(fields.get(name)) for name in OBSERVED_FIELDS}}
    observed = item["observed"]["model"]
    ran = observed["value"] if observed and "value" in observed else None
    on_fallback = bool(ran and item["fallback"] and not _same(ran, model) and _same(ran, item["fallback"]["model"]))
    # Any model other than the set one is a mismatch; running the set fallback is also told apart.
    item["usingFallback"] = on_fallback
    item["mismatch"] = bool(ran and not _same(ran, model))
    # A time the agent's own record gives, then the observed model's stamp (a log's time or the file's).
    at = item["observed"]["at"]
    stamp = _timestamp(at["value"]) if at and "value" in at else None
    if stamp is None and ran:
        stamp = _timestamp(observed.get("at"))
    item["observedAt"] = stamp
    return item


def normalize_policy(raw):
    """The shared model policy a machine sent, checked again here: its revision and time, the
    choices, each well-formed agent with what it last ran, or the one message of a policy not in form."""
    if not isinstance(raw, dict):
        return None
    revision = raw.get("revision")
    policy = {"revision": revision if isinstance(revision, str) and REVISION.match(revision) else None,
              "modifiedAt": _count(raw.get("modifiedAt"))}
    if raw.get("error") is not None:
        return dict(policy, error=_text(raw.get("error"), 200) or "읽지 못했습니다.", choices=None, agents=[], problems=[])
    choices = raw.get("choices") if isinstance(raw.get("choices"), dict) else {}
    agents, seen = [], set()
    for row in (raw.get("agents") if isinstance(raw.get("agents"), list) else [])[:MAX_AGENTS]:
        item = _agent(row)
        if item is not None and item["id"] not in seen:
            seen.add(item["id"])
            agents.append(item)
    problems = raw.get("problems") if isinstance(raw.get("problems"), list) else []
    return dict(policy, error=None, choices={name: _texts(choices.get(name), MAX_CHOICES) for name in ("models", "efforts")},
                agents=agents, problems=[text for text in (_text(p, 200) for p in problems[:20]) if text])


def normalize(raw):
    """The fields the page shows, checked: a machine's output is only data."""
    if not isinstance(raw, dict) or raw.get("schema") != 1 or raw.get("system") not in ("macos", "windows"):
        raise ValueError("기기 정보 형식이 올바르지 않습니다.")
    cpu = raw.get("cpu") if isinstance(raw.get("cpu"), dict) else {}
    load = cpu.get("load")
    load = [round(float(v), 2) for v in load] if (isinstance(load, list) and len(load) == 3 and all(
        isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v < 10000 for v in load)) else None
    ticks = cpu.get("ticks") if isinstance(cpu.get("ticks"), dict) else {}
    ticks = {"busy": _count(ticks.get("busy")), "total": _count(ticks.get("total"))}
    model = cpu.get("model")
    memory = raw.get("memory") if isinstance(raw.get("memory"), dict) else {}
    total, used = _count(memory.get("total")), _count(memory.get("used"))
    disk = raw.get("disk") if isinstance(raw.get("disk"), dict) else {}
    disk_total, free = _count(disk.get("total")), _count(disk.get("free"))
    battery = raw.get("battery")
    if isinstance(battery, dict) and type(battery.get("percent")) is int and 0 <= battery["percent"] <= 100:
        battery = {"percent": battery["percent"], "charging": battery.get("charging") is True,
                   "power": battery.get("power") if battery.get("power") in ("ac", "battery") else None}
    else:
        battery = None
    agents = {}
    if "agentPolicy" in raw:  # only machines with a policy file carry the key
        agents["agentPolicy"] = normalize_policy(raw["agentPolicy"])
    return {"system": raw["system"],
            "cpu": {"model": model[:120] if isinstance(model, str) and model.strip() else None,
                    "cores": _count(cpu.get("cores"), 4096), "load": load,
                    "ticks": ticks if None not in ticks.values() and ticks["busy"] <= ticks["total"] else None},
            "memory": {"total": total, "used": used, "percent": _share(used, total)} if total and used is not None
            and used <= total else None,
            "disk": {"total": disk_total, "free": free, "percent": _share(disk_total - free, disk_total)}
            if disk_total and free is not None and free <= disk_total else None,
            "battery": battery, "uptimeSeconds": _count(raw.get("uptimeSeconds")), **agents}


class HardwareMonitor:
    def __init__(self, hosts, runner, interval=30, manual_interval=10, clock=time.time, threaded=True):
        self.hosts = [{"name": h["name"], "label": h.get("label") or h["name"]} for h in hosts]
        self.runner, self.interval, self.manual_interval = runner, interval, manual_interval
        self.clock, self.threaded = clock, threaded
        self.by_name = {h["name"]: h for h in hosts}
        self.lock = threading.Lock()
        self.state = {h["name"]: {"data": None, "fetchedAt": None, "attemptedAt": None, "failures": 0,
                                  "refreshing": False, "error": None, "cpuPercent": None} for h in hosts}

    def snapshot(self, refresh=False, force=False):
        now = self.clock()
        due = []
        with self.lock:
            for host in self.hosts:
                row = self.state[host["name"]]
                if row["refreshing"] or not (refresh or force):
                    continue
                # A refresh the user asks for (a machine that just woke, say) skips the backoff.
                spacing = self.manual_interval if force else \
                    self.interval * min(2 ** row["failures"], MAX_BACKOFF) if row["failures"] else self.interval
                if row["attemptedAt"] is None or now - row["attemptedAt"] >= spacing:
                    row.update(refreshing=True, attemptedAt=now)
                    due.append(host["name"])
        for name in due:
            if self.threaded:
                threading.Thread(target=self._read, args=(name,), daemon=True, name="hardware-" + name).start()
            else:
                self._read(name)
        return self.public()

    def _read(self, name):
        try:
            data, error = normalize(self.runner(self.by_name[name])), None
        except Exception as exc:  # any failure is that machine's status, never the board's
            data, error = None, exc
        with self.lock:
            row = self.state[name]
            row["refreshing"] = False
            if data is None:
                row["failures"] += 1
                row["error"] = ("연결하지 못했습니다. 잠자기·오프라인이면 깨어난 뒤 다시 읽습니다."
                                if isinstance(error, (RuntimeError, OSError)) else "기기 정보를 읽지 못했습니다.")
                return
            previous = row["data"] or {}
            before = previous.get("cpu", {}).get("ticks")
            after = data["cpu"]["ticks"]
            row["cpuPercent"] = None
            # Ticks across a restart, or over more than an hour, are not "now".
            restarted = (previous.get("uptimeSeconds") is not None and data["uptimeSeconds"] is not None
                         and data["uptimeSeconds"] < previous["uptimeSeconds"])
            recent = row["fetchedAt"] is not None and self.clock() - row["fetchedAt"] <= MAX_CPU_WINDOW
            if (before and after and recent and not restarted
                    and after["total"] > before["total"] and after["busy"] >= before["busy"]):
                row["cpuPercent"] = max(0, min(100, _share(after["busy"] - before["busy"], after["total"] - before["total"])))
            row.update(data=data, fetchedAt=int(self.clock()), failures=0, error=None)

    def public(self):
        with self.lock:
            hosts = []
            for host in self.hosts:
                row = self.state[host["name"]]
                data = copy.deepcopy(row["data"])
                status = "pending" if data is None and not row["failures"] else \
                    "offline" if data is None else "stale" if row["failures"] else "ready"
                item = {"name": host["name"], "label": host["label"], "status": status,
                        "refreshing": row["refreshing"], "fetchedAt": row["fetchedAt"], "error": row["error"]}
                if data is not None:
                    cpu = data["cpu"]
                    cpu.pop("ticks", None)
                    cpu["percent"] = row["cpuPercent"]
                    item.update(data)
                hosts.append(item)
            return {"available": True, "refreshing": any(h["refreshing"] for h in hosts), "hosts": hosts}
