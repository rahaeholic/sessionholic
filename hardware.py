"""One machine's hardware readings, as one JSON line on standard output.

The board runs it on itself, or sends it over SSH to another machine's Python (as stdin, the
way the collector travels), and keeps nothing there. Standard library only, Python 3.9
compatible, read-only: it starts no service and needs no privilege.

CPU use is not measured here: the cumulative busy and total ticks are reported and the board
compares two readings (no second sample or sleep on the machine).
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time

SCHEMA = 1
TIMEOUT = 5


def run(argv):
    """A system command's output, or "" when it is missing, fails or takes too long."""
    try:
        done = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=TIMEOUT,
                              env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LC_ALL": "C", "LANG": "C"})
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout.decode("utf-8", "replace") if done.returncode == 0 else ""


def parse_vm_stat(text):
    """Used bytes as Activity Monitor counts them (active + wired + compressed), or None."""
    page = re.search(r"page size of (\d+) bytes", text)
    if not page:
        return None
    pages = {}
    for name, value in re.findall(r'^"?([A-Za-z ]+?)"?:\s+(\d+)\.?$', text, re.M):
        pages[name.strip().lower()] = int(value)
    used = sum(pages.get(name, 0) for name in ("pages active", "pages wired down", "pages occupied by compressor"))
    return used * int(page.group(1)) if used else None


def parse_pmset(text):
    """{percent, charging, power} from `pmset -g batt`, or None without a battery."""
    found = re.search(r"(\d{1,3})%;\s*([^;]+);", text)
    if not found:
        return None
    state = found.group(2).strip().lower()
    # "charging", "finishing charge", "charged", "discharging" or "AC attached; not charging".
    return {"percent": max(0, min(100, int(found.group(1)))), "charging": state in ("charging", "finishing charge"),
            "power": "ac" if "AC Power" in text else "battery"}


def parse_boottime(text, now):
    found = re.search(r"sec = (\d+)", text)
    return max(0, int(now - int(found.group(1)))) if found else None


def mac_ticks():
    """Cumulative {busy, total} CPU ticks from the kernel (host_statistics), or None."""
    try:
        import ctypes
        libc = ctypes.CDLL(None)
        libc.mach_host_self.restype = ctypes.c_uint
        info = (ctypes.c_uint * 4)()  # user, system, idle, nice
        count = ctypes.c_uint(4)
        if libc.host_statistics(libc.mach_host_self(), 3, ctypes.byref(info), ctypes.byref(count)) != 0:
            return None
    except (OSError, AttributeError, ValueError):
        return None
    user, system, idle, nice = list(info)
    return {"busy": user + system + nice, "total": user + system + idle + nice}


def disk(path):
    try:
        usage = shutil.disk_usage(path)
    except OSError:
        return None
    return {"total": usage.total, "free": usage.free}


def macos(command=run, ticks=mac_ticks, now=time.time):
    memory = command(["/usr/sbin/sysctl", "-n", "hw.memsize"]).strip()
    used = parse_vm_stat(command(["/usr/bin/vm_stat"]))
    try:
        load = [round(value, 2) for value in os.getloadavg()]
    except OSError:
        load = None
    data = "/System/Volumes/Data"
    return {"schema": SCHEMA, "system": "macos",
            "cpu": {"model": command(["/usr/sbin/sysctl", "-n", "machdep.cpu.brand_string"]).strip()[:120] or None,
                    "cores": os.cpu_count(), "load": load, "ticks": ticks()},
            "memory": {"total": int(memory), "used": used} if memory.isdigit() and used is not None else None,
            "disk": disk(data if os.path.isdir(data) else "/"),
            "battery": parse_pmset(command(["/usr/bin/pmset", "-g", "batt"])),
            "uptimeSeconds": parse_boottime(command(["/usr/sbin/sysctl", "-n", "kern.boottime"]), now())}


def windows():
    import ctypes
    from ctypes import wintypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class Memory(ctypes.Structure):
        _fields_ = [("dwLength", wintypes.DWORD), ("dwMemoryLoad", wintypes.DWORD),
                    ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

    class Power(ctypes.Structure):
        _fields_ = [("ACLineStatus", ctypes.c_ubyte), ("BatteryFlag", ctypes.c_ubyte),
                    ("BatteryLifePercent", ctypes.c_ubyte), ("SystemStatusFlag", ctypes.c_ubyte),
                    ("BatteryLifeTime", wintypes.DWORD), ("BatteryFullLifeTime", wintypes.DWORD)]

    status = Memory()
    status.dwLength = ctypes.sizeof(Memory)
    memory = ({"total": status.ullTotalPhys, "used": status.ullTotalPhys - status.ullAvailPhys}
              if kernel32.GlobalMemoryStatusEx(ctypes.byref(status)) else None)
    idle, kernel, user = wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME()
    ticks = None
    if kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
        value = lambda f: (f.dwHighDateTime << 32) | f.dwLowDateTime  # noqa: E731
        total = value(kernel) + value(user)  # kernel time includes idle time
        ticks = {"busy": total - value(idle), "total": total}
    kernel32.GetTickCount64.restype = ctypes.c_ulonglong
    power = Power()
    battery = None
    if kernel32.GetSystemPowerStatus(ctypes.byref(power)) and power.BatteryFlag not in (128, 255) \
            and power.BatteryLifePercent <= 100:
        battery = {"percent": int(power.BatteryLifePercent), "charging": bool(power.BatteryFlag & 8),
                   "power": {1: "ac", 0: "battery"}.get(power.ACLineStatus)}  # 255: unknown
    model = None
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as key:
            model = str(winreg.QueryValueEx(key, "ProcessorNameString")[0]).strip()[:120] or None
    except OSError:
        pass
    return {"schema": SCHEMA, "system": "windows",
            "cpu": {"model": model, "cores": os.cpu_count(), "load": None, "ticks": ticks},
            "memory": memory, "disk": disk(os.environ.get("SystemDrive", "C:") + "\\"), "battery": battery,
            "uptimeSeconds": int(kernel32.GetTickCount64() // 1000)}


# --- shared model policy check: kept identical in agent_models.py and hardware.py (tests compare) ---
POLICY_FILE = (".config", "agent-models", "policy.json")
POLICY_VERSION = 1
POLICY_MAX_BYTES = 64 * 1024
POLICY_MAX_AGENTS = 16
POLICY_MAX_CHOICES = 64
POLICY_MAX_SURFACES = 16
POLICY_MAX_TEXT = 120
POLICY_DEFAULT_TAIL = 256 * 1024
POLICY_MAX_TAIL = 1024 * 1024
POLICY_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,39}\Z")
POLICY_SURFACE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}\Z")
POLICY_AGENT_KEYS = ("id", "label", "note", "surfaces", "model", "effort", "fallback", "observed")
POLICY_OBSERVED = ("model", "effort", "at")


def policy_text(value, where, required=True):
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > POLICY_MAX_TEXT:
        raise ValueError(where + ": 1~120자 문자열이 필요합니다.")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:  # a lone surrogate from a JSON escape is no text
        raise ValueError(where + ": 1~120자 문자열이 필요합니다.") from None
    return value.strip()


def policy_source(source, where):
    """Where one observed value is read: a value, a file (or glob) with json or regex, or a sqlite SELECT."""
    if not isinstance(source, dict):
        raise ValueError(where + ": 읽을 곳이 필요합니다.")
    keys = set(source)
    if keys == {"value"}:
        return {"value": policy_text(source["value"], where + ".value")}
    places = keys & {"file", "glob", "sqlite"}
    if len(places) != 1 or "value" in keys:
        raise ValueError(where + ": value·file·glob·sqlite 중 하나만 쓸 수 있습니다.")
    place = places.pop()
    path = source[place]
    if not isinstance(path, str) or not path.strip() or len(path) > 1024:
        raise ValueError(where + "." + place + ": 경로가 필요합니다.")
    result = {place: path.strip()}
    if place == "sqlite":
        query = source.get("query")
        if keys != {"sqlite", "query"} or not isinstance(query, str) or len(query) > 2000:
            raise ValueError(where + ": sqlite에는 query만 함께 씁니다.")
        statement = query.strip().rstrip(";").strip()
        if not re.match(r"(?is)select\b", statement) or ";" in statement:
            raise ValueError(where + ".query: SELECT 한 문장만 쓸 수 있습니다.")
        result["query"] = statement
    elif keys == {place, "json"}:
        dotted = source["json"]
        if not isinstance(dotted, str) or len(dotted) > 200 or "" in dotted.split("."):
            raise ValueError(where + ".json: 점으로 이은 경로가 필요합니다.")
        result["json"] = dotted
    elif keys in ({place, "regex"}, {place, "regex", "tail"}):
        pattern, tail = source["regex"], source.get("tail", POLICY_DEFAULT_TAIL)
        try:
            expression = re.compile(pattern) if isinstance(pattern, str) and len(pattern) <= 500 else None
        except re.error:
            expression = None
        if expression is None or ("value" not in expression.groupindex and expression.groups < 1):
            raise ValueError(where + ".regex: 값을 담을 그룹이 있는 정규식이 필요합니다.")
        if type(tail) is not int or not 0 < tail <= POLICY_MAX_TAIL:
            raise ValueError(where + ".tail: 1~1048576 바이트여야 합니다.")
        result.update(regex=pattern, tail=tail)
    else:
        raise ValueError(where + ": json 또는 regex가 필요합니다.")
    return result


def policy_agent(agent, where, seen, lenient, problems):
    """One agent, checked. With lenient a wrongly written observed source becomes {"invalid": true}
    (its reader marks that field) and its message joins problems."""
    if not isinstance(agent, dict) or set(agent) - set(POLICY_AGENT_KEYS):
        raise ValueError(where + ": " + "·".join(POLICY_AGENT_KEYS) + "만 쓸 수 있습니다.")
    agent_id = agent.get("id")
    if not isinstance(agent_id, str) or not POLICY_ID.match(agent_id) or agent_id in seen:
        raise ValueError(where + ".id: 겹치지 않는 영문·숫자 이름(40자 이하)이 필요합니다.")
    row = {"id": agent_id, "label": policy_text(agent.get("label"), where + ".label")}
    if "note" in agent:
        row["note"] = policy_text(agent["note"], where + ".note")
    surfaces = agent.get("surfaces", [])
    if not isinstance(surfaces, list) or len(surfaces) > POLICY_MAX_SURFACES or not all(
            isinstance(surface, str) and POLICY_SURFACE.match(surface) for surface in surfaces):
        raise ValueError(where + ".surfaces: 소문자 이름 16개 이하의 목록이어야 합니다.")
    row["surfaces"] = list(dict.fromkeys(surfaces))
    row["model"] = policy_text(agent.get("model"), where + ".model")
    row["effort"] = policy_text(agent.get("effort"), where + ".effort", required=False)
    if "fallback" in agent:
        fallback = agent["fallback"]
        if not isinstance(fallback, dict) or set(fallback) - {"model", "effort"}:
            raise ValueError(where + ".fallback: model·effort만 쓸 수 있습니다.")
        row["fallback"] = {"model": policy_text(fallback.get("model"), where + ".fallback.model"),
                           "effort": policy_text(fallback.get("effort"), where + ".fallback.effort", required=False)}
    observed = agent.get("observed", {})
    if not isinstance(observed, dict) or set(observed) - set(POLICY_OBSERVED):
        raise ValueError(where + ".observed: model·effort·at만 쓸 수 있습니다.")
    row["observed"] = {}
    for name in POLICY_OBSERVED:
        if name not in observed:
            continue
        try:
            row["observed"][name] = policy_source(observed[name], where + ".observed." + name)
        except ValueError as exc:
            if not lenient:
                raise
            problems.append(str(exc))
            row["observed"][name] = {"invalid": True}
    seen.add(agent_id)
    return row


def validate_policy(policy, lenient=False):
    """The shared model policy, checked and tidied; a ValueError names the first wrong place, never a value.

    lenient is for reading on a machine: the file's own frame (version, keys, agents list) must hold,
    but a wrong choice or agent is left out and a wrong observed source marked, each message kept in
    `problems`, so one mistake never hides the rest. An editor checks strictly."""
    if not isinstance(policy, dict) or type(policy.get("version")) is not int or policy["version"] != POLICY_VERSION:
        raise ValueError("version: 1이어야 합니다.")
    if set(policy) - {"version", "choices", "agents"}:
        raise ValueError("(최상위): version·choices·agents만 쓸 수 있습니다.")
    choices = policy.get("choices", {})
    if not isinstance(choices, dict) or set(choices) - {"models", "efforts"}:
        raise ValueError("choices: models·efforts만 쓸 수 있습니다.")
    agents = policy.get("agents")
    if not isinstance(agents, list):
        raise ValueError("agents: 16개 이하의 목록이어야 합니다.")
    problems, tidy = [], {}
    for name in ("models", "efforts"):
        values = choices.get(name, [])
        if not isinstance(values, list) or len(values) > POLICY_MAX_CHOICES:
            raise ValueError("choices." + name + ": 64개 이하의 목록이어야 합니다.")
        texts = []
        for index, value in enumerate(values):
            try:
                texts.append(policy_text(value, "choices.%s[%d]" % (name, index)))
            except ValueError as exc:
                if not lenient:
                    raise
                problems.append(str(exc))
        tidy[name] = list(dict.fromkeys(texts))
    if len(agents) > POLICY_MAX_AGENTS:
        if not lenient:
            raise ValueError("agents: 16개 이하의 목록이어야 합니다.")
        problems.append("agents: 앞의 16개만 읽습니다.")
    rows, seen = [], set()
    for index, agent in enumerate(agents[:POLICY_MAX_AGENTS]):
        try:
            rows.append(policy_agent(agent, "agents[%d]" % index, seen, lenient, problems))
        except ValueError as exc:
            if not lenient:
                raise
            problems.append(str(exc))
    result = {"version": POLICY_VERSION, "choices": tidy, "agents": rows}
    if lenient:
        result["problems"] = problems
    return result


def policy_revision(data):
    """The first 16 hex digits of the file's sha256: what an editor compares before it writes."""
    return hashlib.sha256(data).hexdigest()[:16]


def read_policy_file(path):
    """(bytes, modified time) of the policy file, or None when there is none."""
    try:
        with open(path, "rb") as handle:
            return handle.read(POLICY_MAX_BYTES + 1), int(os.fstat(handle.fileno()).st_mtime)
    except FileNotFoundError:
        return None


def parse_policy(data, lenient=False):
    """The checked policy from the file's bytes; ValueError when too large, not JSON or not in form."""
    if len(data) > POLICY_MAX_BYTES:
        raise ValueError("(파일): 64KB 이하여야 합니다.")
    try:
        policy = json.loads(data.decode("utf-8-sig"))
    except ValueError:
        raise ValueError("(파일): JSON 형식이 아닙니다.") from None
    return validate_policy(policy, lenient)
# --- end of shared model policy check ---


MAX_VALUE = 120
MAX_JSON_BYTES = 4 * 1024 * 1024
SQLITE_SECONDS = 2
READ_SECONDS = 6  # all observed sources together: the board waits 20 s for the whole machine
MISSING, UNREADABLE, NO_VALUE, BAD_SOURCE, TIMED_OUT = "파일 없음", "읽지 못함", "값 없음", "설정 오류", "시간 초과"


class SourceError(Exception):
    """One field's failure, shown as that field's short message only."""


def expand(path, home, join=os.path.join):
    """`~`, `~/…` or `~\\…` from the given home; other paths unchanged."""
    if path == "~":
        return home
    if path.startswith(("~/", "~\\")):
        return join(home, path[2:])
    return path


def pick(path):
    """The path itself, or with a wildcard the most recently modified match (rotated logs)."""
    if not any(char in path for char in "*?["):
        return path
    import glob
    newest, latest = None, None
    for candidate in glob.glob(path):
        try:
            modified = os.path.getmtime(candidate)
        except OSError:
            continue
        if os.path.isfile(candidate) and (latest is None or modified > latest):
            newest, latest = candidate, modified
    if newest is None:
        raise SourceError(MISSING)
    return newest


def scalar(value):
    """A single value as text: a section, list or null is never shown."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str) and value.strip():
        return value.strip().encode("utf-8", "replace").decode("utf-8")  # no lone surrogate goes out
    raise SourceError(NO_VALUE)


def modified_at(path):
    try:
        return int(os.path.getmtime(path))
    except OSError:
        return None


def read_bytes(path, limit, tail=False):
    try:
        with open(path, "rb") as handle:
            if tail:
                size = os.fstat(handle.fileno()).st_size
                handle.seek(max(0, size - limit))
                return handle.read(limit)
            data = handle.read(limit + 1)
    except FileNotFoundError:
        raise SourceError(MISSING) from None
    except OSError:
        raise SourceError(UNREADABLE) from None
    if len(data) > limit:
        raise SourceError(UNREADABLE)
    return data


def from_json(path, dotted):
    try:
        value = json.loads(read_bytes(path, MAX_JSON_BYTES).decode("utf-8-sig"))
    except ValueError:
        raise SourceError(UNREADABLE) from None
    for part in dotted.split("."):
        if isinstance(value, dict) and part in value:
            value = value[part]
        elif isinstance(value, list) and part.isdigit() and int(part) < len(value):
            value = value[int(part)]
        else:
            raise SourceError(NO_VALUE)
    return scalar(value)


def from_regex(path, pattern, tail):
    try:
        expression = re.compile(pattern)
    except (re.error, TypeError):
        raise SourceError(BAD_SOURCE) from None
    if "value" not in expression.groupindex and expression.groups < 1:
        raise SourceError(BAD_SOURCE)
    last = None
    for last in expression.finditer(read_bytes(path, tail, tail=True).decode("utf-8", "replace")):
        pass
    if last is None:
        raise SourceError(NO_VALUE)
    value = scalar(last.group("value" if "value" in expression.groupindex else 1))
    at = last.group("at") if "at" in expression.groupindex else None
    return value, at.strip() if isinstance(at, str) and at.strip() else None


def sqlite_uri(path):
    """A read-only URI that leaves no file behind: a WAL database with no -wal file (no writer since
    its last close) is opened immutable, since a read-only open would create -wal and -shm there."""
    from pathlib import Path
    uri = Path(os.path.abspath(path)).as_uri() + "?mode=ro"
    with open(path, "rb") as handle:
        header = handle.read(100)
    if not header.startswith(b"SQLite format 3\x00") or header[18:20] != b"\x02\x02":
        return uri  # a rollback-journal database: reading creates nothing
    wal, shm = os.path.exists(path + "-wal"), os.path.exists(path + "-shm")
    if not wal:
        return uri + "&immutable=1"
    if not shm:
        raise SourceError(UNREADABLE)  # reading would have to create -shm
    return uri


def from_sqlite(path, query, deadline):
    """The first column of the first row of one SELECT, on a read-only connection within a time limit
    (its own, and what is left of all the sources' time)."""
    import sqlite3
    statement = query.strip().rstrip(";").strip()
    if not re.match(r"(?is)select\b", statement) or ";" in statement:
        raise SourceError(BAD_SOURCE)
    if not os.path.isfile(path):
        raise SourceError(MISSING)
    limit = min(time.monotonic() + SQLITE_SECONDS, deadline)
    if limit <= time.monotonic():
        raise SourceError(TIMED_OUT)
    allowed = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION}
    connection = None
    try:
        connection = sqlite3.connect(sqlite_uri(path), uri=True, timeout=max(0.0, min(1.0, limit - time.monotonic())))
        connection.set_authorizer(lambda action, *_: sqlite3.SQLITE_OK if action in allowed else sqlite3.SQLITE_DENY)
        connection.set_progress_handler(lambda: 1 if time.monotonic() > limit else 0, 1000)
        row = connection.execute(statement).fetchone()
    except (sqlite3.Error, OSError):
        raise SourceError(TIMED_OUT if time.monotonic() > limit else UNREADABLE) from None
    finally:
        if connection is not None:
            connection.close()
    if not row:
        raise SourceError(NO_VALUE)
    return scalar(row[0])


def read_source(source, home, deadline=None):
    """{value[, at]} for one observed field, or {error} with a short fixed message."""
    try:
        if not isinstance(source, dict) or source.get("invalid"):
            raise SourceError(BAD_SOURCE)
        if deadline is not None and time.monotonic() >= deadline and "value" not in source:
            raise SourceError(TIMED_OUT)
        deadline = time.monotonic() + READ_SECONDS if deadline is None else deadline
        if "value" in source:
            return {"value": scalar(source["value"])[:MAX_VALUE]}
        places = [key for key in ("sqlite", "file", "glob") if key in source]
        location = source[places[0]] if len(places) == 1 else None
        if not isinstance(location, str) or not location.strip():
            raise SourceError(BAD_SOURCE)
        path = pick(expand(location.strip(), home))
        at = None
        if "sqlite" in source:
            if not isinstance(source.get("query"), str):
                raise SourceError(BAD_SOURCE)
            value = from_sqlite(path, source["query"], deadline)
        elif isinstance(source.get("json"), str) and source["json"]:
            value = from_json(path, source["json"])
        elif isinstance(source.get("regex"), str):
            tail = source.get("tail", POLICY_DEFAULT_TAIL)
            if type(tail) is not int or not 0 < tail <= POLICY_MAX_TAIL:
                raise SourceError(BAD_SOURCE)
            value, at = from_regex(path, source["regex"], tail)
        else:
            raise SourceError(BAD_SOURCE)
        result = {"value": value[:MAX_VALUE]}
        stamp = at[:MAX_VALUE] if at else modified_at(path)
        if stamp is not None:
            result["at"] = stamp
        return result
    except SourceError as exc:
        return {"error": str(exc)}
    except Exception:  # one field's failure never stops the machine's reading
        return {"error": UNREADABLE}


def agent_policy(home=None, join=os.path.join):
    """The machine's shared model policy with what each agent last used, or None without the file.

    The policy's own values go out with the result of each observed source it names, never the
    sources' paths or anything else of the files read. A missing, unreadable, slow or wrongly
    written source marks that field only, a wrong agent is left out (its message in `problems`),
    and only a file whose own frame is wrong is one message naming the place. All the sources
    share READ_SECONDS so the machine's reading always arrives.
    """
    home = home or os.path.expanduser("~")
    found = read_policy_file(join(home, *POLICY_FILE))
    if found is None:
        return None
    data, modified = found
    head = {"revision": policy_revision(data), "modifiedAt": modified}
    try:
        policy = parse_policy(data, lenient=True)  # a wrong agent or source never hides the rest
    except ValueError as exc:
        return dict(head, error=str(exc)[:200])
    deadline = time.monotonic() + READ_SECONDS
    agents = []
    for agent in policy["agents"]:
        row = {key: value for key, value in agent.items() if key != "observed"}
        row["observed"] = {name: read_source(source, home, deadline) for name, source in agent["observed"].items()}
        agents.append(row)
    return dict(head, version=policy["version"], choices=policy["choices"], agents=agents,
                problems=[problem[:200] for problem in policy["problems"][:20]])


def main():
    try:
        result = windows() if os.name == "nt" else macos() if sys.platform == "darwin" else {"error": "unsupported"}
    except Exception as exc:  # one line of JSON either way; the board shows its own message
        result = {"error": type(exc).__name__}
    if "error" not in result:
        try:
            policy = agent_policy()
        except Exception:  # the hardware reading stands without the agents
            policy = {"error": "(파일): 읽지 못했습니다."}
        if policy is not None:
            result["agentPolicy"] = policy
    print(json.dumps(result, ensure_ascii=True, separators=(",", ":")))


if __name__ == "__main__":
    main()
