"""One machine's hardware readings, as one JSON line on standard output.

The board runs it on itself, or sends it over SSH to another machine's Python (as stdin, the
way the collector travels), and keeps nothing there. Standard library only, Python 3.9
compatible, read-only: it starts no service and needs no privilege.

CPU use is not measured here: the cumulative busy and total ticks are reported and the board
compares two readings (no second sample or sleep on the machine).
"""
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


AGENTS_FILE = (".config", "sessionholic", "agents.json")
MAX_AGENTS = 16
MAX_VALUE = 120
MAX_CONFIG_BYTES = 64 * 1024
MAX_JSON_BYTES = 4 * 1024 * 1024
DEFAULT_TAIL = 256 * 1024
MAX_TAIL = 1024 * 1024
SQLITE_SECONDS = 2
FIELDS = {"configured": ("model", "effort"), "observed": ("model", "effort", "at")}
MISSING, UNREADABLE, NO_VALUE, BAD_SOURCE = "파일 없음", "읽지 못함", "값 없음", "설정 오류"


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
        return value.strip()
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


def from_sqlite(path, query):
    """The first column of the first row of one SELECT, on a read-only connection within a time limit."""
    import sqlite3
    from pathlib import Path
    statement = query.strip().rstrip(";").strip()
    if not re.match(r"(?is)select\b", statement) or ";" in statement:
        raise SourceError(BAD_SOURCE)
    if not os.path.isfile(path):
        raise SourceError(MISSING)
    allowed = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION}
    deadline = time.monotonic() + SQLITE_SECONDS
    connection = None
    try:
        connection = sqlite3.connect(Path(os.path.abspath(path)).as_uri() + "?mode=ro", uri=True, timeout=1)
        connection.set_authorizer(lambda action, *_: sqlite3.SQLITE_OK if action in allowed else sqlite3.SQLITE_DENY)
        connection.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 1000)
        row = connection.execute(statement).fetchone()
    except sqlite3.Error:
        raise SourceError(UNREADABLE) from None
    finally:
        if connection is not None:
            connection.close()
    if not row:
        raise SourceError(NO_VALUE)
    return scalar(row[0])


def read_source(source, home):
    """{value[, at]} for one configured field, or {error} with a short fixed message."""
    try:
        if not isinstance(source, dict):
            raise SourceError(BAD_SOURCE)
        if "value" in source:
            return {"value": scalar(source["value"])[:MAX_VALUE]}
        location = source.get("sqlite") or source.get("file") or source.get("glob")
        if not isinstance(location, str) or not location.strip():
            raise SourceError(BAD_SOURCE)
        path = pick(expand(location.strip(), home))
        at = None
        if "sqlite" in source:
            if not isinstance(source.get("query"), str):
                raise SourceError(BAD_SOURCE)
            value = from_sqlite(path, source["query"])
        elif isinstance(source.get("json"), str) and source["json"]:
            value = from_json(path, source["json"])
        elif isinstance(source.get("regex"), str):
            tail = source.get("tail", DEFAULT_TAIL)
            if type(tail) is not int or not 0 < tail <= MAX_TAIL:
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


def agents(home=None, join=os.path.join):
    """The agents the machine's own agents.json describes, or None when it has none.

    Only the fields the file names are read, each on its own: a missing or broken source marks
    that field, never the rest. Nothing else of the files it points to is sent.
    """
    home = home or os.path.expanduser("~")
    path = join(home, *AGENTS_FILE)
    try:
        config = json.loads(read_bytes(path, MAX_CONFIG_BYTES).decode("utf-8-sig"))
    except SourceError as exc:
        if str(exc) == MISSING:
            return None
        return {"agents": [], "agentsError": UNREADABLE}
    except ValueError:
        return {"agents": [], "agentsError": UNREADABLE}
    rows = config.get("agents") if isinstance(config, dict) else None
    if not isinstance(rows, list):
        return {"agents": [], "agentsError": BAD_SOURCE}
    found = []
    for row in rows[:MAX_AGENTS]:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not isinstance(row.get("label"), str):
            continue
        item = {"id": row["id"][:40], "label": row["label"][:MAX_VALUE]}
        if isinstance(row.get("note"), str) and row["note"].strip():
            item["note"] = row["note"].strip()[:MAX_VALUE]
        for group, names in FIELDS.items():
            sources = row.get(group) if isinstance(row.get(group), dict) else {}
            item[group] = {name: read_source(sources[name], home) for name in names if name in sources}
        found.append(item)
    return {"agents": found}


def main():
    try:
        result = windows() if os.name == "nt" else macos() if sys.platform == "darwin" else {"error": "unsupported"}
    except Exception as exc:  # one line of JSON either way; the board shows its own message
        result = {"error": type(exc).__name__}
    if "error" not in result:
        try:
            result.update(agents() or {})
        except Exception:  # the hardware reading stands without the agents
            result.update(agents=[], agentsError=UNREADABLE)
    print(json.dumps(result, ensure_ascii=True, separators=(",", ":")))


if __name__ == "__main__":
    main()
