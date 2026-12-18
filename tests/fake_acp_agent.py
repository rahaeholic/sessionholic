#!/usr/bin/env python3
"""시험용 가짜 ACP 에이전트(stdio JSON-RPC). 실행 이름(claude-agent-acp | codex-acp)으로 Claude·Codex 모양을 고른다.

FAKE_ACP_STORE 폴더에 세션별 대화를 남겨 session/load가 다시 보여 주고, FAKE_ACP_LOG에 받은 메시지를 한 줄씩 적는다.
프롬프트 글이 동작을 정한다: "echo <글>", "permit", "hang", "hang-permit", "ask-claude", "ask-codex", "form",
"tool", "crash".
Codex는 진짜 codex-acp처럼 턴의 모델을 기록해 두고, 다른 모델로 session/load하면 Codex의 경고를 보낸다: 클라이언트가
session.notices를 선언했으면 notice로, 아니면 "Warning: …" 답글로.
"""
import json
import os
from pathlib import Path
import sys
import threading
import uuid

AGENT = "codex" if "codex" in Path(sys.argv[0]).name else "claude"
STORE = Path(os.environ.get("FAKE_ACP_STORE") or ".fake-acp")
STORE.mkdir(exist_ok=True)
LOG = os.environ.get("FAKE_ACP_LOG")
lock = threading.Lock()
waiting, cancelled, counter = {}, threading.Event(), [0]
config, client = {}, {}


def send(message):
    with lock:
        sys.stdout.write(json.dumps(message) + "\n")
        sys.stdout.flush()


def log(entry):
    if LOG:
        with lock, open(LOG, "a") as stream:
            stream.write(json.dumps(dict(entry, agent=AGENT, pid=os.getpid())) + "\n")


def update(sid, body):
    send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": body}})


def chunk(sid, text, kind="agent_message_chunk"):
    update(sid, {"sessionUpdate": kind, "content": {"type": "text", "text": text}})


def ask(method, params):
    with lock:
        counter[0] += 1
        ident = counter[0]
        slot = waiting[ident] = [threading.Event(), None]
    send({"jsonrpc": "2.0", "id": ident, "method": method, "params": params})
    slot[0].wait()
    return slot[1].get("result")


def modes():
    names = (["default", "acceptEdits", "plan", "bypassPermissions"] if AGENT == "claude"
             else ["read-only", "workspace-write", "agent", "agent-full-access"])
    return {"currentModeId": "bypassPermissions" if AGENT == "claude" else "agent",
            "availableModes": [{"id": name, "name": name} for name in names]}


def options():
    return [{"id": "model", "name": "Model", "category": "model", "type": "select",
             "currentValue": config.get("model", "default"),
             "options": [{"value": "default", "name": "Default"}, {"value": "haiku", "name": "Haiku"}]}]


def history(sid, row=None):
    path = STORE / (sid + ".json")
    rows = json.loads(path.read_text()) if path.exists() else []
    if row is not None:
        rows.append(row)
        path.write_text(json.dumps(rows))
    return rows


CLAUDE_QUESTIONS = {"type": "object", "properties": {
    "question_0": {"type": "string", "title": "색상", "description": "선호하는 색상은?",
                   "oneOf": [{"const": "Red", "title": "Red"}, {"const": "Blue", "title": "Blue"}]},
    "question_0_custom": {"type": "string", "title": "Other"},
    "question_1": {"type": "array", "title": "과일", "description": "과일을 모두 고르세요",
                   "items": {"anyOf": [{"const": "Apple", "title": "Apple"}, {"const": "Pear", "title": "Pear"}]}},
    "question_1_custom": {"type": "string", "title": "Other"}}}
CODEX_QUESTION = {"type": "object", "properties": {
    "question_0": {"title": "Which color?", "type": "string",
                   "oneOf": [{"const": "Red", "title": "Red"},
                             {"const": "None of the above", "title": "None of the above", "_meta": {"codex": {"isOther": True}}}]},
    "question_0_note": {"type": "string", "title": "Additional answer or note",
                        "_meta": {"codex": {"questionId": "question_0", "role": "user_note"}}}}}
PERMISSION = {"toolCall": {"toolCallId": "tc1", "title": "`ls`", "kind": "execute", "rawInput": {"command": "ls"}},
              "options": [{"optionId": "allow-once", "name": "Yes", "kind": "allow_once"},
                          {"optionId": "allow-with-updates", "name": "Yes, always", "kind": "allow_always"},
                          {"optionId": "reject", "name": "No", "kind": "reject_once"}]}


def turn(sid, text):
    if text.startswith("echo "):
        reply = text[5:]
        for char in reply:
            chunk(sid, char)
        return reply, "end_turn"
    if text in ("permit", "hang-permit"):
        result = ask("session/request_permission", dict(PERMISSION, sessionId=sid))
        outcome = result["outcome"]
        if text == "hang-permit":
            cancelled.wait(20)
            return "", "cancelled"
        reply = "permission:" + (outcome.get("optionId") or outcome["outcome"])
    elif text == "ask-claude":
        result = ask("elicitation/create", {"mode": "form", "sessionId": sid, "message": "Please answer.",
                                            "requestedSchema": CLAUDE_QUESTIONS})
        reply = "answer:" + json.dumps(result, sort_keys=True)
    elif text == "ask-codex":
        def later():
            result = ask("elicitation/create", {"mode": "form", "sessionId": sid, "message": "Which color?",
                                                "requestedSchema": CODEX_QUESTION, "_meta": {"codex": {"delivery": "async"}}})
            update(sid, {"sessionUpdate": "session_info_update", "_meta": {"codex": {"threadStatus": {"type": "active"}}}})
            late = "late:" + json.dumps(result, sort_keys=True)
            chunk(sid, late)
            history(sid, ["agent", late])
            update(sid, {"sessionUpdate": "session_info_update", "_meta": {"codex": {"threadStatus": {"type": "idle"}}}})
        threading.Thread(target=later, daemon=True).start()
        reply = "asked"
    elif text == "form":
        result = ask("elicitation/create", {"mode": "form", "sessionId": sid, "message": "설정", "requestedSchema": {
            "type": "object", "required": ["name"], "properties": {"name": {"type": "string", "title": "이름"}}}})
        reply = "form:" + json.dumps(result, sort_keys=True)
    elif text == "hang":
        chunk(sid, "working")
        cancelled.wait(20)
        return "working", "cancelled" if cancelled.is_set() else "end_turn"
    elif text == "tool":
        update(sid, {"sessionUpdate": "tool_call", "toolCallId": "x1", "title": "Read file", "kind": "read",
                     "status": "in_progress", "locations": [{"path": "/work/a.txt"}]})
        update(sid, {"sessionUpdate": "tool_call_update", "toolCallId": "x1", "status": "completed"})
        update(sid, {"sessionUpdate": "plan", "entries": [{"content": "읽기", "status": "completed", "priority": "high"}]})
        reply = "done"
    elif text == "crash":
        chunk(sid, "bye")
        os._exit(3)
    else:
        reply = "ok"
    chunk(sid, reply)
    return reply, "end_turn"


def prompt(message):
    params = message["params"]
    sid = params["sessionId"]
    text = "".join(part.get("text", "") for part in params["prompt"])
    cancelled.clear()
    (STORE / (sid + ".model")).write_text(config.get("model", "default"))
    history(sid, ["user", text])
    reply, reason = turn(sid, text)
    if reply:
        history(sid, ["agent", reply])
    send({"jsonrpc": "2.0", "id": message["id"], "result": {"stopReason": reason}})


def handle(message):
    method, ident, params = message.get("method"), message.get("id"), message.get("params") or {}
    if method == "initialize":
        client.update(params.get("clientCapabilities") or {})
        result = {"protocolVersion": 1, "agentCapabilities": {"loadSession": True}}
    elif method == "session/new":
        sid = str(uuid.uuid4())
        history(sid, None)
        result = {"sessionId": sid, "modes": modes(), "configOptions": options()}
    elif method == "session/load" and (STORE / (params["sessionId"] + ".writer")).exists():
        # Another Codex client still holds the thread (codex-acp's thread_active_writer refusal).
        send({"jsonrpc": "2.0", "id": ident, "error": {"code": -32600, "message": "in use",
                                                         "data": {"reason": "thread_active_writer"}}})
        return
    elif method == "session/load":
        sid = params["sessionId"]
        for role, text in history(sid):
            chunk(sid, text, "user_message_chunk" if role == "user" else "agent_message_chunk")
        recorded = STORE / (sid + ".model")
        if AGENT == "codex" and recorded.exists() and recorded.read_text() != config.get("model", "default"):
            warning = ("This session was recorded with model `%s` but is resuming with `%s`. Consider switching back "
                       "to `%s` as it may affect Codex performance." % (recorded.read_text(), "default", recorded.read_text()))
            if isinstance((client.get("session") or {}).get("notices"), dict):
                update(sid, {"sessionUpdate": "notice", "severity": "warning", "title": warning})
            else:
                chunk(sid, "Warning: %s\n\n" % warning)
        result = {"modes": modes(), "configOptions": options()}
    elif method == "session/set_mode" and params["modeId"] not in [m["id"] for m in modes()["availableModes"]]:
        send({"jsonrpc": "2.0", "id": ident, "error": {"code": -32602, "message": "unknown mode"}})
        return
    elif method == "session/set_mode":
        update(params["sessionId"], {"sessionUpdate": "current_mode_update", "currentModeId": params["modeId"]})
        result = {}
    elif method == "session/set_config_option":
        config[params["configId"]] = params["value"]
        result = {"configOptions": options()}
    elif method == "session/close":
        result = {}
    elif method == "session/prompt":
        threading.Thread(target=prompt, args=(message,), daemon=True).start()
        return
    else:
        send({"jsonrpc": "2.0", "id": ident, "error": {"code": -32601, "message": "unknown"}})
        return
    send({"jsonrpc": "2.0", "id": ident, "result": result})


def main():
    for line in sys.stdin:
        message = json.loads(line)
        log({"in": message})
        if "method" in message and "id" in message:
            handle(message)
        elif message.get("method") == "session/cancel":
            cancelled.set()
        elif "id" in message:
            with lock:
                slot = waiting.pop(message["id"], None)
            if slot is not None:
                slot[1] = message
                slot[0].set()


if __name__ == "__main__":
    main()
