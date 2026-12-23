"""새 세션 "자동": 첫 지시를 이 기기의 작업 배정 서비스(MCP `work_new`)에 그대로 맡긴다.

계정·모델·난이도는 그 서비스가 정하고, 보드는 고르지 않는다. 연결은
~/.config/session-board/auto-session.json({"url": 이 기기 주소, "keyFile": 소유자만 읽는 파일})에 있을 때만 켜진다.
"""
import json
import os
import re
import stat
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

TIMEOUT = 60
MAX_REPLY = 262144
MAX_TASK = 24000
SHOWN = ("state", "reason", "agent", "account", "account_reason", "model", "difficulty", "resumable")


def connection(home=None):
    """(url, key). 설정이 없거나 안전하지 않으면 None."""
    try:
        config = json.loads((Path(home or Path.home()) / ".config/session-board/auto-session.json").read_text())
        url, path = config["url"], Path(config["keyFile"]).expanduser()
        parts = urlsplit(url if isinstance(url, str) else "")
        if parts.scheme != "http" or parts.hostname != "127.0.0.1" or parts.username or parts.query:
            return None
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), encoding="ascii") as f:
            info = os.fstat(f.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                return None
            key = f.read(512).strip()
        return (url, key) if re.fullmatch(r"[\x21-\x7e]{16,}", key) else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def available(home=None):
    return connection(home) is not None


def start(data, home=None, opener=None):
    """같은 requestId로 다시 부르면 새로 열지 않고 진행 상태를 준다."""
    if not isinstance(data, dict) or set(data) - {"task", "requestId"}:
        raise ValueError("새 세션 요청 형식이 올바르지 않습니다.")
    task, request_id = data.get("task"), data.get("requestId")
    if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,90}", request_id):
        raise ValueError("실행 요청 식별자가 필요합니다.")
    if not isinstance(task, str) or not task.strip():
        raise ValueError("첫 지시를 적어 주세요.")
    if len(task.encode()) > MAX_TASK:
        raise ValueError("첫 지시가 너무 깁니다. 나눠서 보내 주세요.")
    target = connection(home)
    if target is None:
        raise ValueError("이 기기에는 자동 배정이 연결되지 않았습니다.")
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "work_new", "arguments": {"request_id": "web-" + request_id, "task": task}}}
    request = urllib.request.Request(target[0], json.dumps(body).encode(), {
        "Authorization": "Bearer " + target[1], "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream"})
    opener = opener or urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=TIMEOUT) as response:
            reply = json.loads(response.read(MAX_REPLY))
        result = reply["result"]
        if result.get("isError"):
            raise KeyError("isError")
        got = result.get("structuredContent") or json.loads(result["content"][0]["text"])
        got = got.get("result", got) if "state" not in got else got
        state = got["state"]
        if not isinstance(state, str):
            raise TypeError("state")
    except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError):
        # 이미 열렸을 수 있다. 같은 요청으로 다시 확인하게 하고, 새로 열라고 하지 않는다.
        return {"state": "unconfirmed", "reason": "결과를 확인하지 못했어요. 같은 내용으로 다시 누르면 새로 열지 않고 이어서 확인해요."}
    out = {name: got[name] for name in SHOWN if isinstance(got.get(name), (str, bool))}
    parts = str(got.get("key") or "").split("|")
    if len(parts) == 4:
        out["source"] = dict(zip(("host", "agent", "home", "id"), parts))
    return out
