"""The shared model policy: which model and reasoning effort each agent should use, on every surface.

Each machine keeps one file, `~/.config/agent-models/policy.json` (on Windows under
%USERPROFILE%), which the agents read themselves and the board shows. This module checks its
form for the board, its future editor and the tests. Standard library only, Python 3.9
compatible. hardware.py travels alone over SSH, so it carries the same check between the
markers below; tests keep the two copies identical.
"""
import hashlib
import json
import os
import re
import stat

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


def load(home=None, join=os.path.join):
    """{policy, revision, modifiedAt} of the machine's policy file, or None without one.

    ValueError when the file is too large, not JSON or not in the policy's form."""
    found = read_policy_file(policy_path(home, join))
    if found is None:
        return None
    data, modified = found
    return {"policy": parse_policy(data), "revision": policy_revision(data), "modifiedAt": modified}
