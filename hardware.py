"""One machine's hardware readings, as one JSON line on standard output.

The board runs it on itself, or sends it over SSH to another machine's Python (as stdin, the
way the collector travels), and keeps nothing there. Standard library only, Python 3.9
compatible. Without arguments it only reads. The policy editor uses the same transport.

CPU use is not measured here: the cumulative busy and total ticks are reported and the board
compares two readings (no second sample or sleep on the machine).
"""
import base64
from contextlib import contextmanager
import hashlib
import json
import os
import re
import stat
import shutil
import subprocess
import sys
import tempfile
import threading
import time

SCHEMA = 1
TIMEOUT = 5
STARTED = time.monotonic()
POLICY_WRITE_SECONDS = 8
POLICY_HANDOFF_SECONDS = 0.5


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


MEMORY_TIGHT = 90  # percent in use from which one more terminal is not opened


def memory_tight(command=run):
    """Percent of memory in use when opening one more terminal here is unsafe (MEMORY_TIGHT, or
    macOS itself reports critical pressure), else None. An unreadable value never blocks."""
    if sys.platform != "darwin":
        return None
    total, level = (command(["/usr/sbin/sysctl", "-n", name]).strip() for name in ("hw.memsize", "kern.memorystatus_vm_pressure_level"))
    used = parse_vm_stat(command(["/usr/bin/vm_stat"]))
    if not total.isdigit() or not int(total) or used is None:
        return None
    percent = min(100, round(used * 100 / int(total)))
    return percent if percent >= MEMORY_TIGHT or level == "4" else None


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
    """Where one observed value is read: a value, or a file (or glob) with json or regex. SQLite is not
    read: an agent that keeps its state there writes what it ran to a log or JSON file instead."""
    if not isinstance(source, dict):
        raise ValueError(where + ": 읽을 곳이 필요합니다.")
    keys = set(source)
    if keys == {"value"}:
        return {"value": policy_text(source["value"], where + ".value")}
    if "sqlite" in keys:
        raise ValueError(where + ".sqlite: SQLite 관측은 지원하지 않습니다.")
    places = keys & {"file", "glob"}
    if len(places) != 1 or "value" in keys:
        raise ValueError(where + ": value·file·glob 중 하나만 쓸 수 있습니다.")
    place = places.pop()
    path = source[place]
    if not isinstance(path, str) or not path.strip() or len(path) > 1024:
        raise ValueError(where + "." + place + ": 경로가 필요합니다.")
    result = {place: path.strip()}
    if keys == {place, "json"}:
        dotted = source["json"]
        if not isinstance(dotted, str) or len(dotted) > 200 or "" in dotted.split("."):
            raise ValueError(where + ".json: 점으로 이은 경로가 필요합니다.")
        result["json"] = dotted
    elif keys in ({place, "regex"}, {place, "regex", "tail"}):
        pattern, tail = source["regex"], source.get("tail", POLICY_DEFAULT_TAIL)
        try:
            expression = re.compile(pattern) if isinstance(pattern, str) and len(pattern) <= 500 else None
        except Exception:  # re.error, and OverflowError or RecursionError from a pattern too large to build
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


def policy_path(home=None, join=os.path.join):
    return join(home or os.path.expanduser("~"), *POLICY_FILE)


def read_policy_file(path):
    """(bytes, modified time) of the policy file, or None when there is none. A pipe or device in
    its place is refused before opening, since reading one could wait forever."""
    try:
        if not stat.S_ISREG(os.stat(path).st_mode):
            raise ValueError("(파일): 일반 파일이어야 합니다.")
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
SOURCE_SECONDS = 1.5  # one observed source at most
OBSERVE_SECONDS = 10  # all observing ends this long after the start: the board stops waiting at 20
MISSING, UNREADABLE, NO_VALUE, BAD_SOURCE, TIMED_OUT = "파일 없음", "읽지 못함", "값 없음", "설정 오류", "시간 초과"
UNFINISHED = []  # readers still blocked when their time ran out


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
    except Exception:  # re.error, OverflowError, RecursionError: a pattern it cannot build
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


def read_source(source, home):
    """{value[, at]} for one observed field, or {error} with a short fixed message. Each source is
    read on its own (a bounded tail or file), so one never takes another's time."""
    try:
        if not isinstance(source, dict) or source.get("invalid"):
            raise SourceError(BAD_SOURCE)
        if "value" in source:
            return {"value": scalar(source["value"])[:MAX_VALUE]}
        places = [key for key in ("file", "glob") if key in source]
        location = source[places[0]] if len(places) == 1 else None
        if not isinstance(location, str) or not location.strip():
            raise SourceError(BAD_SOURCE)
        path = pick(expand(location.strip(), home))
        try:
            mode = os.stat(path).st_mode
        except FileNotFoundError:
            raise SourceError(MISSING) from None
        if not stat.S_ISREG(mode):
            raise SourceError(BAD_SOURCE)  # a pipe or device could keep the reading waiting
        at = None
        if "sqlite" in source:
            raise SourceError(BAD_SOURCE)
        if isinstance(source.get("json"), str) and source["json"]:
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


def read_in_time(source, home, deadline):
    """read_source, given at most SOURCE_SECONDS and never past the deadline: a source still being
    read is left to its daemon thread and only that field shows "시간 초과"."""
    if isinstance(source, dict) and "value" in source:
        return read_source(source, home)  # nothing to read
    left = deadline - time.monotonic()
    if left <= 0:
        return {"error": TIMED_OUT}
    box = {}
    reader = threading.Thread(target=lambda: box.update(result=read_source(source, home)), daemon=True)
    reader.start()
    reader.join(min(SOURCE_SECONDS, left))
    if reader.is_alive():
        UNFINISHED.append(reader)
        return {"error": TIMED_OUT}
    return box.get("result", {"error": UNREADABLE})


def policy_view(data, modified, observe=None):
    head = {"revision": policy_revision(data), "modifiedAt": modified}
    try:
        policy = parse_policy(data, lenient=True)
    except ValueError as exc:
        return dict(head, error=str(exc)[:200])
    for agent in policy["agents"]:
        agent["observed"] = {name: observe(source) for name, source in agent["observed"].items()} if observe else {}
    policy["problems"] = [problem[:200] for problem in policy["problems"][:20]]
    return dict(head, **policy)


def agent_policy(home=None, join=os.path.join, deadline=None):
    """The machine's shared model policy with what each agent last used, or None without the file.

    The policy's own values go out with the result of each observed source it names, never the
    sources' paths or anything else of the files read. A missing, unreadable or wrongly written
    source marks that field only, a wrong agent is left out (its message in `problems`), and only
    a file whose own frame is wrong is one message naming the place. Each source has SOURCE_SECONDS
    and all of them end at the deadline; what was read before it stays, the rest is "시간 초과".
    """
    home = home or os.path.expanduser("~")
    deadline = time.monotonic() + OBSERVE_SECONDS if deadline is None else deadline
    try:
        found = read_policy_file(policy_path(home, join))
    except ValueError as exc:
        return {"error": str(exc)}
    if found is None:
        return None
    return policy_view(*found, observe=lambda source: read_in_time(source, home, deadline))


class PolicyChanged(Exception):
    pass


@contextmanager
def open_editable_policy(path):
    if not stat.S_ISREG(os.lstat(path).st_mode):
        raise OSError("policy must be a regular file")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise OSError("policy must be a regular file")
        yield handle


def policy_stamp(info):
    return info.st_ino, info.st_dev, info.st_mtime_ns, info.st_size


def check_policy_file(path, handle, initial):
    expected = policy_stamp(initial)
    if (policy_stamp(os.fstat(handle.fileno())) != expected or
            policy_stamp(os.stat(path, follow_symlinks=False)) != expected):
        raise PolicyChanged


def read_editable_policy(path, handle):
    initial = os.fstat(handle.fileno())
    data = handle.read(POLICY_MAX_BYTES + 1)
    check_policy_file(path, handle, initial)
    return data, initial


POLICY_PRUNER = """
import sys, os
if sys.stdin.buffer.read(1) == b"1":
    for path in sys.argv[1:]:
        try:
            os.unlink(path)
        except OSError:
            pass
"""


def copy_windows_dacl(source, destination):
    try:
        if not stat.S_ISREG(os.lstat(source).st_mode):
            return
    except FileNotFoundError:
        return

    import ctypes
    import struct
    from ctypes import wintypes

    dacl_information = 0x00000004
    auto_inherit_req = 0x0100  # SE_DACL_AUTO_INHERIT_REQ
    auto_inherited = 0x0400  # SE_DACL_AUTO_INHERITED
    dacl_flags = 0x000C | auto_inherit_req | auto_inherited | 0x1000  # PRESENT, DEFAULTED, PROTECTED
    insufficient_buffer = 122

    security = ctypes.WinDLL("advapi32", use_last_error=True)
    get_info = security.GetFileSecurityW
    set_info = security.SetFileSecurityW
    get_info.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p,
                         wintypes.DWORD, ctypes.POINTER(wintypes.DWORD))
    set_info.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p)
    get_info.restype = set_info.restype = wintypes.BOOL

    def read_descriptor(path):
        needed = wintypes.DWORD()
        get_info(path, dacl_information, None, 0, ctypes.byref(needed))
        if ctypes.get_last_error() != insufficient_buffer or not needed.value:
            raise ctypes.WinError()
        descriptor = ctypes.create_string_buffer(needed.value)
        if not get_info(path, dacl_information, descriptor, len(descriptor), ctypes.byref(needed)):
            raise ctypes.WinError()
        return descriptor

    def dacl_state(descriptor):
        # SECURITY_DESCRIPTOR_RELATIVE stores Control at byte 2 and the DACL offset at byte 16.
        control = struct.unpack_from("<H", descriptor, 2)[0]
        offset = struct.unpack_from("<I", descriptor, 16)[0]
        acl = None
        if offset:
            revision, _, _, count = struct.unpack_from("<BBHH", descriptor, offset)
            start = end = offset + 8  # ACL header
            for _ in range(count):
                end += struct.unpack_from("<H", descriptor, end + 2)[0]  # ACE_HEADER.AceSize
            acl = (revision, descriptor[start:end])
        return control & dacl_flags, acl

    descriptor = read_descriptor(source)
    expected = dacl_state(descriptor)
    # SetFileSecurity writes the supplied DACL without walking the parent hierarchy.
    # Windows expects AUTO_INHERIT_REQ on input to retain AUTO_INHERITED on disk (KB102102).
    if expected[0] & auto_inherited:
        control = struct.unpack_from("<H", descriptor, 2)[0]
        struct.pack_into("<H", descriptor, 2, control | auto_inherit_req)
    if not set_info(destination, dacl_information, descriptor):
        raise ctypes.WinError()
    if dacl_state(read_descriptor(destination)) != expected:
        raise OSError("Windows did not preserve the policy DACL")


class PolicyWrite:
    def __init__(self, deadline, background=False):
        self.deadline = deadline
        self.background = background
        self.gate = threading.Lock()
        self.pending = set()
        self.open_temp = None
        self.result = None
        self.old_backups = ()
        self.pruner = None

    def check_time(self):
        if time.monotonic() >= self.deadline:
            raise TimeoutError

    def temp(self, path, data, mode):
        with self.gate:
            self.check_time()
            handle = tempfile.NamedTemporaryFile(dir=os.path.dirname(path), prefix=".policy-", delete=False, buffering=0)
            self.pending.add(handle.name)
            self.open_temp = handle
        try:
            if handle.write(data) != len(data):
                raise OSError("incomplete policy write")
            os.chmod(handle.name, mode)
            os.fsync(handle.fileno())
        finally:
            with self.gate:
                handle.close()
                self.open_temp = None
        return handle.name

    def publish_backup(self, staged, backup):
        with self.gate:
            self.check_time()
            os.rename(staged, backup)
            self.pending.remove(staged)
            self.pending.add(backup)

    def prepare_pruning(self, old_backups):
        self.old_backups = old_backups
        if self.background and old_backups:
            # The detached worker waits for a commit signal. Its file I/O never holds the SSH pipes open.
            options = {"creationflags": subprocess.DETACHED_PROCESS} if os.name == "nt" else {"start_new_session": True}
            try:
                self.pruner = subprocess.Popen([sys.executable, "-I", "-c", POLICY_PRUNER, *old_backups],
                    stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **options)
            except OSError:
                pass  # retention is best effort after a successful save

    def commit(self, staged, path, result):
        with self.gate:
            self.check_time()
            os.replace(staged, path)
            self.result = result
            self.pending.clear()

    def forget_pending(self):
        for path in self.pending:
            try:
                os.unlink(path)
            except OSError:
                pass
        self.pending.clear()

    def timeout(self):
        with self.gate:
            if self.result is None:
                if self.open_temp is not None:
                    try:
                        self.open_temp.close()
                    except OSError:
                        pass
                self.forget_pending()
                os._exit(124)

    def finish(self):
        if self.pruner is not None:
            try:
                with self.pruner.stdin as signal:
                    if self.result is not None:
                        signal.write(b"1")
            except OSError:
                pass
        elif self.result is not None and not self.background:
            for path in self.old_backups:
                try:
                    os.unlink(path)
                except OSError:
                    pass


def replace_policy(path, data, updated, mode, write):
    folder, name = os.path.split(path)
    prefix = name + ".bak-"
    staged = write.temp(path, updated, mode)
    backup_temp = write.temp(path, data, mode)
    modified = int(os.stat(staged).st_mtime)
    with os.scandir(folder) as entries:
        backups = sorted(entry.name for entry in entries if entry.name.startswith(prefix)
                         and re.fullmatch(r"[0-9]{19}", entry.name[len(prefix):])
                         and entry.is_file(follow_symlinks=False))
    result = {"status": 200, "agentPolicy": policy_view(updated, modified)}
    last = int(backups[-1][len(prefix):]) if backups else 0
    destination = os.path.join(folder, prefix + str(max(time.time_ns(), last + 1)))
    write.publish_backup(backup_temp, destination)
    write.prepare_pruning([os.path.join(folder, old) for old in backups[:-4]])

    # Keep the Windows API outside the watchdog gate and before the final revision check.
    if os.name == "nt":
        write.check_time()
        try:
            copy_windows_dacl(path, staged)
        except OSError:
            result["warning"] = "Windows 정책 파일의 권한을 복사하지 못했어요."

    with open_editable_policy(path) as handle:
        current, info = read_editable_policy(path, handle)
        if current != data:
            raise PolicyChanged
        check_policy_file(path, handle, info)
    # A tool that ignores the board lock can still write between this last check and replace.
    # The read handle is closed before replacement so Windows can rename the policy.
    write.commit(staged, path, result)
    return result


def policy_conflict(path):
    try:
        with open_editable_policy(path) as handle:
            data, info = read_editable_policy(path, handle)
    except (OSError, PolicyChanged):
        return {"status": 409, "agentPolicy": None}
    return {"status": 409, "agentPolicy": policy_view(data, int(info.st_mtime))}


def edit_policy(request, home=None, deadline=None, write=None):
    if write is None:
        write = PolicyWrite(time.monotonic() + POLICY_WRITE_SECONDS if deadline is None else deadline)
    path = policy_path(home, os.path.join)  # USERPROFILE on Windows
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return {"status": 503}
        # The OS releases this lock even if the worker times out or its SSH session dies.
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(path + ".lock", flags, 0o600), "r+b") as lock:
            if not stat.S_ISREG(os.fstat(lock.fileno()).st_mode):
                return {"status": 503}
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return {"status": 423}
            try:
                return edit_locked_policy(path, request, write)
            finally:
                with write.gate:
                    write.forget_pending()
                if not write.background:
                    write.finish()
    except PolicyChanged:
        return policy_conflict(path)
    except FileNotFoundError:
        return {"status": 409, "agentPolicy": None}
    except TimeoutError:
        return {"status": 504}
    except (ValueError, RecursionError):
        return {"status": 400, "reason": "policy"}
    except OSError:
        return write.result or {"status": 503}


def edit_locked_policy(path, request, write):
    with open_editable_policy(path) as handle:
        data, info = read_editable_policy(path, handle)
    if policy_revision(data) != request["revision"]:
        raise PolicyChanged
    policy = parse_policy(data, lenient=True)
    if (request["model"] not in policy["choices"]["models"] or
            request["effort"] not in policy["choices"]["efforts"]):
        return {"status": 400, "reason": "choice"}
    raw = json.loads(data.decode("utf-8-sig"))
    agent = next((row for row in raw["agents"] if isinstance(row, dict) and row.get("id") == request["agentId"]), None)
    if agent is None:
        return {"status": 400, "reason": "agent"}
    same = agent.get("model") == request["model"] and agent.get("effort") == request["effort"]
    agent.update(model=request["model"], effort=request["effort"])
    validate_policy(raw)
    if same:
        return {"status": 200, "agentPolicy": policy_view(data, int(info.st_mtime))}
    updated = (json.dumps(raw, ensure_ascii=False, indent=2) + "\n").encode("utf-8", "backslashreplace")
    if len(updated) > POLICY_MAX_BYTES:
        updated = json.dumps(raw, ensure_ascii=False, separators=(",", ":")).encode("utf-8", "backslashreplace")
    if len(updated) > POLICY_MAX_BYTES:
        return {"status": 400, "reason": "policy"}
    return replace_policy(path, data, updated, stat.S_IMODE(info.st_mode) & 0o777, write)


def policy_edit_command(encoded):
    write = PolicyWrite(time.monotonic() + POLICY_WRITE_SECONDS, background=True)
    watchdog = threading.Timer(POLICY_WRITE_SECONDS, write.timeout)
    watchdog.start()
    try:
        request = json.loads(base64.b64decode(encoded))
        result = edit_policy(request, write=write)
    finally:
        watchdog.cancel()
    try:
        print(json.dumps(result, ensure_ascii=True), flush=True)
    finally:
        write.finish()


def policy_in_time(deadline):
    """agent_policy, all of it (the policy file's stat, open, read and parse too) on a daemon thread
    that the hardware reading waits for only until the deadline; past it the agents part alone is
    "시간 초과" and the machine's own numbers still go out."""
    left = deadline - time.monotonic()
    if left <= 0:
        return {"error": TIMED_OUT}
    box = {}

    def observe():
        try:
            box["policy"] = agent_policy(deadline=deadline - POLICY_HANDOFF_SECONDS)
        except Exception:  # the hardware reading stands without the agents
            box["policy"] = {"error": "(파일): 읽지 못했습니다."}
    worker = threading.Thread(target=observe, daemon=True)
    worker.start()
    worker.join(max(0.0, deadline - time.monotonic()))
    if worker.is_alive():
        UNFINISHED.append(worker)
        return {"error": TIMED_OUT}
    return box.get("policy")


def main():
    del UNFINISHED[:]  # only this reading's own readers decide how it exits
    try:
        result = windows() if os.name == "nt" else macos() if sys.platform == "darwin" else {"error": "unsupported"}
    except Exception as exc:  # one line of JSON either way; the board shows its own message
        result = {"error": type(exc).__name__}
    if "error" not in result:
        policy = policy_in_time(STARTED + OBSERVE_SECONDS)
        if policy is not None:
            result["agentPolicy"] = policy
    print(json.dumps(result, ensure_ascii=True, separators=(",", ":")))


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "edit-agent-policy":
        policy_edit_command(sys.argv[2])
    else:
        main()
        if any(reader.is_alive() for reader in UNFINISHED):
            sys.stdout.flush()
            os._exit(0)  # a reader blocked in the system never holds the exit
