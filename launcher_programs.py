"""What each "새 세션" terminal ended up running on this host, read from the process table.

A 새 세션 terminal runs this host's launcher (the host settings' `launcher`). Its launcher
process starts when the terminal opens, so the board's creation time names it. A menu launcher
reports the nearest agent CLI or SSH below it. A direct Codex or Claude launch is ambiguous
when another program is recognized below it.
Only `ps` is read; nothing is signalled. A terminal whose launcher cannot
be named exactly (none, or two within the window) reports no program rather than a guess.
"""
import base64
import itertools
import json
import os
from pathlib import Path
import re
import subprocess
import stat
import time
import uuid

# The launcher's process starts a little after the board created the terminal (SSH setup).
BEFORE, AFTER = 3, 15
MAX_TERMINALS = 64  # Also the most --max-terminals accepts: a terminal past it would name no program.
PAIRING_LIMIT = 6  # terminals weighed together at most; more name none
PS = "/bin/ps"
LSTART = "%a %b %d %H:%M:%S %Y"
# Claude's own helpers under the agent view, never a program a person runs.
INTERPRETERS = {"zsh", "bash", "sh", "env", "python3", "python", "node"}
CLAUDE_HELPERS = {"daemon", "bg-pty-host", "bg-spare", "--chrome-native-host", "mcp", "doctor"}
# The process table has lost argv boundaries. Only simple SSH options qualify
# for destination matching.
SSH_FLAGS = set("tTAaqvxXYC46")
SSH_CONFIG_KEYS = {"batchmode", "connecttimeout", "serveraliveinterval", "serveralivecountmax",
                   "stricthostkeychecking", "requesttty", "forwardagent", "compression"}
SSH_CONFIG_VALUE = re.compile(r"[A-Za-z0-9._-]+")
# A host name or alias, never an option (`ssh -G` is asked about it).
SSH_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}")
PANE_ID = re.compile(r"%[0-9]+")


def table(runner=None, uid=None):
    """[(pid, ppid, started_epoch, argv_text)] of this user's processes from `ps`, in the C
    locale and this process's time zone (so `lstart` and `mktime` agree)."""
    uid = os.getuid() if uid is None else uid
    command = [PS, "-axww", "-o", "uid=,pid=,ppid=,lstart=,command="]
    if runner is None:
        env = {"PATH": "/usr/bin:/bin", "LC_ALL": "C", "LANG": "C"}
        if os.environ.get("TZ"):
            env["TZ"] = os.environ["TZ"]
        done = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10, env=env)
        if done.returncode != 0:
            raise RuntimeError("프로세스 목록을 읽지 못했습니다.")
        text = done.stdout.decode("utf-8", "replace")
    else:
        text = runner(command)
    rows = []
    for line in text.splitlines():
        match = re.match(r"\s*(\d+)\s+(\d+)\s+(\d+)\s+(\w{3} \w{3}\s+\d+ \d\d:\d\d:\d\d \d{4})\s+(.*)$", line)
        if not match or int(match[1]) != uid:
            continue
        try:
            started = time.mktime(time.strptime(re.sub(r"\s+", " ", match[4]), LSTART))
        except ValueError:
            continue
        rows.append((int(match[2]), int(match[3]), int(started), match[5].strip()))
    return rows


def program_of(command):
    """{"program", "cwd"} for an agent CLI's (or an SSH connection's) command line, else None."""
    words = command.split()
    if not words:
        return None
    name = Path(words[0]).name
    rest = words[1:]
    if name == "node" and rest and Path(rest[0]).name in ("codex", "codex.js"):
        name, rest = "codex", rest[1:]
    if name == "claude":
        if rest[:1] == ["agents"]:
            # `ps` joins arguments with spaces, so a folder runs until the next option.
            found = re.search(r"\s--cwd(?:=|\s+)(.+?)(?=\s+-|$)", command)
            cwd = found[1].strip() if found else None
            return {"program": "claude-agents", "cwd": cwd if cwd and cwd.startswith("/") else None}
        if rest[:1] and rest[0] in CLAUDE_HELPERS:
            return None
        return {"program": "claude", "cwd": None}
    if name == "codex":
        if rest[:2] == ["app-server", "daemon"] or rest[:1] == ["app-server"]:
            return None
        found = {"program": "codex", "cwd": None}
        # `codex [-m M] resume <id>`: the launcher opened a thread it made on the shared daemon.
        if "resume" in rest[:4] and rest.index("resume") + 1 < len(rest):
            try:
                identifier = str(uuid.UUID(rest[rest.index("resume") + 1]))
            except ValueError:
                identifier = None
            if identifier == rest[rest.index("resume") + 1]:
                found["sessionId"] = identifier
        return found
    # SSH is work of its own, never a menu. Only a remote command or shell can own a session.
    if name == "ssh":
        found, words = {"program": "ssh", "cwd": None}, iter(rest)
        for word in words:
            if not word.startswith("-"):
                host = word.rsplit("@", 1)[-1]
                # SSH can parse options after a destination. A non-option here
                # starts the remote command, whose remaining arguments do not matter.
                if SSH_NAME.fullmatch(host) and not next(words, "").startswith("-"):
                    found["sshHost"] = host
                    # zz's PC launch names the Claude conversation it starts (--session-id in its payload).
                    session = remote_claude_session(command)
                    if session:
                        found["claudeSessionId"] = session
                break
            if word.startswith("-o"):
                option = word[2:] or next(words, "")
                key, _, value = option.partition("=")
                if key.lower() not in SSH_CONFIG_KEYS or not SSH_CONFIG_VALUE.fullmatch(value):
                    return found
            elif not word[1:] or not set(word[1:]) <= SSH_FLAGS:
                return found
        return found
    return None


REMOTE_PAYLOAD = re.compile(r"\s--payload\s+([A-Za-z0-9+/]{8,8192}={0,2})(?=[\s;]|$)")


def remote_claude_session(command):
    """The conversation ID zz gave the Claude it starts on a PC (`start-project.py --payload`), or None."""
    found = REMOTE_PAYLOAD.findall(command)
    if len(found) != 1:
        return None
    try:
        data = json.loads(base64.b64decode(found[0], validate=True).decode())
    except (ValueError, UnicodeDecodeError):
        return None
    args = data.get("args") if isinstance(data, dict) else None
    if data.get("agent") != "CLAUDE" or not isinstance(args, list) or args.count("--session-id") != 1:
        return None
    index = args.index("--session-id")
    value = args[index + 1] if index + 1 < len(args) else None
    try:
        return value if isinstance(value, str) and str(uuid.UUID(value)) == value else None
    except ValueError:
        return None


def ssh_hostname(alias):
    """The machine this host's SSH settings reach for `alias` (`ssh -G`), or None."""
    if not isinstance(alias, str) or not SSH_NAME.fullmatch(alias):
        return None
    try:
        out = subprocess.run(["ssh", "-G", alias], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    for line in out.splitlines():
        key, _, value = line.partition(" ")
        if key == "hostname":
            return value.strip().lower() or None
    return None


def ssh_board_host(destination, ssh_hosts, resolve=None):
    """The board host ({name: its SSH alias}) whose alias reaches the same machine as an SSH
    run's destination here: `bk` and `beaulink` differ only in name. None when none does."""
    if not isinstance(destination, str) or not isinstance(ssh_hosts, dict):
        return None
    resolve = resolve or ssh_hostname
    pairs = sorted((name, alias) for name, alias in ssh_hosts.items()
                   if isinstance(name, str) and isinstance(alias, str))
    for name, alias in pairs:
        if destination in (name, alias):
            return name
    target = resolve(destination)
    return next((name for name, alias in pairs if target and resolve(alias) == target), None)


def describe(terminals, launcher, rows):
    """{terminal id: {"program", "cwd", "pid"}, {"program": None, "launcher": True} (its launcher,
    nothing chosen below it) or {"program": None} (no launcher named)} for the given terminals."""
    expected = " ".join(launcher)
    children = {}
    for pid, ppid, _, _ in rows:
        children.setdefault(ppid, []).append(pid)
    by_pid = {pid: (ppid, started, command) for pid, ppid, started, command in rows}
    # A script launcher shows its interpreter first (`/bin/zsh /path/launcher`).
    launchers = [(pid, started) for pid, _, started, command in rows
                 if command == expected or (command.endswith(" " + expected)
                                            and Path(command.split()[0]).name in INTERPRETERS)]
    named = [(terminal["id"], terminal["createdAt"]) for terminal in terminals[:MAX_TERMINALS]
             if isinstance(terminal.get("id"), str) and re.fullmatch(r"[0-9a-f]{32}", terminal["id"])
             and type(terminal.get("createdAt")) is int]
    window = {identifier: {pid for pid, started in launchers if created - BEFORE <= started <= created + AFTER}
              for identifier, created in named}
    owned = {}
    # Terminals whose windows share a launcher are weighed together. As many launchers as
    # terminals that pair up in only one way: each takes its own (a launcher slow to start or
    # two started in the other order may pair two ways, and then names neither). Otherwise
    # (one ended, one is another program's) only a launcher that a single terminal could have
    # opened, and the only one in its window, names it.
    left = [identifier for identifier, _ in named]
    while left:
        group, queue = set(), [left[0]]
        while queue:
            identifier = queue.pop()
            if identifier in group:
                continue
            group.add(identifier)
            queue.extend(other for other in left if other not in group and window[other] & window[identifier])
        left = [identifier for identifier in left if identifier not in group]
        members = sorted((created, identifier) for identifier, created in named if identifier in group)
        pids = sorted({pid for identifier in group for pid in window[identifier]})
        if len(pids) == len(members) <= PAIRING_LIMIT:
            pairings = [order for order in itertools.permutations(pids)
                        if all(pid in window[identifier] for pid, (_, identifier) in zip(order, members))]
            if len(pairings) == 1:
                owned.update({identifier: [pid] for pid, (_, identifier) in zip(pairings[0], members)})
                continue
        for _, identifier in members:
            if len(window[identifier]) == 1:
                pid = next(iter(window[identifier]))
                if all(pid not in window[other] for other in group if other != identifier):
                    owned[identifier] = [pid]
    result = {}
    for identifier, _ in named:
        matches = owned.get(identifier, [])
        if len(matches) != 1:
            result[identifier] = {"program": None}
            continue
        root = matches[0]
        root_program = program_of(by_pid[root][2])
        found, seen = None, {root}
        queue = sorted(children.get(root, []))
        while queue:
            pid = queue.pop(0)
            if pid in seen:
                continue
            seen.add(pid)
            program = program_of(by_pid[pid][2])
            if program is not None:
                found = {**program, "pid": pid}
                break
            queue.extend(sorted(children.get(pid, [])))
        if found is not None and root_program is not None and root_program["program"] in ("codex", "claude"):
            result[identifier] = {"program": None}
            continue
        if found is None and root_program is not None:
            found = {**root_program, "pid": root}
        # Its own launcher, with nothing chosen below it yet: the menu still waits.
        result[identifier] = found or {"program": None, "launcher": True}
    return result


def launcher_programs(args):
    from launch import new_session
    try:
        launcher = new_session()["argv"]
    except ValueError:
        return {"terminals": {}}
    terminals = args.get("terminals") if isinstance(args, dict) else None
    if not isinstance(terminals, list):
        raise ValueError("터미널 목록 형식이 올바르지 않습니다.")
    if os.name == "nt":
        return {"terminals": {}}
    rows = table()
    result = describe(terminals, launcher, rows)
    for terminal in terminals[:MAX_TERMINALS]:
        identifier = terminal.get("id")
        if identifier not in result:
            continue
        # A time-derived Claude PID describes the program but cannot authorize terminal input.
        hold = terminal.get("holdName")
        exact = held_program(hold, rows) if hold else pane_program(terminal.get("panePid"), rows)
        if not hold and exact and (exact["program"] == "claude" or exact.get("claudeSessionId")):
            exact["paneId"] = terminal.get("paneId")
        if exact and exact.get("program") != "claude" and not exact.get("nativeSource") and not exact.get("claudeSessionId"):
            exact = None
        if exact and exact.get("sshHost"):
            board = ssh_board_host(exact["sshHost"], args.get("sshHosts"))
            exact = {**exact, "sshHost": board} if board else {key: value for key, value in exact.items()
                                                               if key not in ("sshHost", "claudeSessionId")}
        resumed = result[identifier].get("sessionId") if result[identifier].get("program") == "codex" else None
        source = None if exact or not resumed else resumed_codex_source(resumed, terminal.get("createdAt"))
        if exact:
            result[identifier] = exact
        elif source:
            result[identifier] = {"program": "codex", "pid": result[identifier].get("pid"), "cwd": source["cwd"],
                                  "nativeSource": source}
        elif result[identifier].get("sshHost"):
            # Named by the board host it reaches, so the board looks for its session there.
            board = ssh_board_host(result[identifier]["sshHost"], args.get("sshHosts"))
            result[identifier] = {**result[identifier], "sshHost": board} if board else \
                {key: value for key, value in result[identifier].items() if key != "sshHost"}
    return {"terminals": result}


def session_pane(command, name, pane_id=None):
    """Read a live pane's ID, PID, tty and effective synchronization in this exact session."""
    try:
        done = subprocess.run(command + ["list-panes", "-s", "-t", "=" + name + ":",
                                         "-F", "#{session_name} #{pane_id} #{pane_pid} #{pane_dead} #{pane_tty} #{synchronize-panes}"],
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=3, text=True)
        panes = done.stdout.splitlines()
        if done.returncode or (pane_id is None and len(panes) != 1):
            return None
        for line in panes:
            fields = line.split()
            if len(fields) != 6:
                continue
            owner, identifier, pid, dead, tty, sync = fields
            if (owner == name and PANE_ID.fullmatch(identifier) and dead == "0" and tty.startswith("/dev/")
                    and (pane_id is None or identifier == pane_id) and re.fullmatch(r"[1-9][0-9]{0,9}", pid)):
                return identifier, int(pid), tty, sync
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    return None


def pane_program(pane_pid, rows):
    """A unique first CLI in the pane's process tree. Stop before its helpers and tools."""
    if type(pane_pid) is not int or pane_pid <= 0:
        return None
    by_pid = {pid: command for pid, _, _, command in rows}
    children = {}
    for pid, parent, _, _ in rows:
        children.setdefault(parent, []).append(pid)
    queue, seen, found = [pane_pid], set(), None
    while queue and len(seen) < 128:
        pid = queue.pop(0)
        if pid in seen or pid not in by_pid:
            continue
        seen.add(pid)
        program = program_of(by_pid[pid])
        if program:
            if found is not None:
                return None
            found = {**program, "pid": pid, "paneVerified": True}
        else:
            queue.extend(children.get(pid, []))
    return None if queue else found


def held_program(hold, rows):
    """Find the first CLI of the exact hold and preserve Codex's rollout check."""
    if not isinstance(hold, str) or not re.fullmatch(r"sh-[0-9a-f]{16}", hold):
        return None
    from transfer_worker import HOLD_SOCKET
    from collector import which
    tmux = which("tmux")
    if not tmux:
        return None
    pane = session_pane([tmux, "-L", HOLD_SOCKET, "-f", "/dev/null"], hold)
    program = pane_program(pane[1], rows) if pane else None
    if program and program["program"] == "claude":
        return {**program, "paneId": pane[0]}
    if not program or program["program"] != "codex":
        return program
    try:
        by_pid = {pid: command for pid, _, _, command in rows}
        children = {}
        for pid, parent, _, _ in rows:
            children.setdefault(parent, []).append(pid)
        # The Node wrapper, native TUI and its embedded app-server can own the writer.
        # Do not descend through command tools, MCP servers or independently launched agents.
        first = program["pid"]
        queue, pids = [first], set()
        while queue and len(pids) < 8:
            pid = queue.pop(0)
            pids.add(pid)
            for child in children.get(pid, []):
                command = by_pid[child]
                words = command.split()
                if (program_of(command) or {}).get("program") == "codex" or (
                        Path(words[0]).name == "codex" and words[1:2] == ["app-server"]
                        and words[2:3] != ["daemon"]):
                    if child not in pids:
                        queue.append(child)
        if queue:
            return None
        source = writable_codex_source(pids)
        if source:
            return {"program": "codex", "pid": first, "cwd": source["cwd"], "nativeSource": source}
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    return None


def writable_codex_source(pids, home=None):
    """Only metadata from one writable, user-owned interactive rollout is evidence."""
    home = Path.home() if home is None else Path(home)
    done = subprocess.run(["/usr/sbin/lsof", "-a", "-p", ",".join(str(pid) for pid in sorted(pids)), "-Ffan"],
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=5, text=True)
    if done.returncode or len(done.stdout) > 2 * 1024 * 1024:
        return None
    paths, access = set(), None
    for line in done.stdout.splitlines():
        if line.startswith("f"):
            access = None
        elif line.startswith("a"):
            access = line[1:]
        elif line.startswith("n") and access in ("w", "u") and line.endswith(".jsonl"):
            paths.add(line[1:])
    if len(paths) > 32:
        return None
    sources = {}
    for name in paths:
        source = rollout_source(Path(name), home)
        if source:
            sources[json.dumps(source, sort_keys=True)] = source
    return next(iter(sources.values())) if len(sources) == 1 else None


def rollout_source(path, home):
    """{"agent", "id", "home", "cwd"} from one user-owned interactive rollout's session_meta, or None."""
    from launch import HOME_KEY
    try:
        parts = path.relative_to(home).parts
        position = parts.index("sessions")
        key = "/".join(parts[:position])
        if not HOME_KEY.fullmatch(key) or not path.name.startswith("rollout-"):
            return None
        if any(p.is_symlink() for p in (path, *path.parents) if p != home and home in p.parents):
            return None
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW)) as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                return None
            line = stream.readline(65537)
        if len(line) > 65536:
            return None
        record = json.loads(line)
        meta = record.get("payload") if record.get("type") == "session_meta" else None
        if not isinstance(meta, dict) or meta.get("source") not in ("cli", "vscode"):
            return None
        identifier = str(uuid.UUID(meta.get("id")))
        cwd = meta.get("cwd")
        if (identifier != meta.get("id") or not path.name.endswith("-" + identifier + ".jsonl")
                or not isinstance(cwd, str) or not cwd.startswith("/") or "\0" in cwd):
            return None
        return {"agent": "codex", "id": identifier, "home": key, "cwd": cwd}
    except (OSError, ValueError, TypeError, AttributeError, UnicodeError):
        return None


def resumed_codex_source(session_id, opened, home=None):
    """The thread a launcher made on the shared daemon and opened with `codex resume <id>` (zz):
    its rollout, saved before the TUI started, in one Codex home's sessions folder of the day the
    terminal opened (or the day before or after). Exactly one match, else None."""
    from datetime import datetime, timedelta
    home = Path.home() if home is None else Path(home)
    try:
        identifier = str(uuid.UUID(session_id))
        day = datetime.fromtimestamp(int(opened))
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    found = {}
    for folder in sorted(home.glob(".codex*")):
        for offset in (-1, 0, 1):
            date = day + timedelta(days=offset)
            for path in (folder / "sessions" / date.strftime("%Y/%m/%d")).glob("rollout-*-" + identifier + ".jsonl"):
                source = rollout_source(path, home)
                if source and source["id"] == identifier:
                    found[json.dumps(source, sort_keys=True)] = source
    return next(iter(found.values())) if len(found) == 1 else None
