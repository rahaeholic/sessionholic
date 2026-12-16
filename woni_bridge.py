"""Opt-in bridge to the existing Woni API on a registered machine."""
import json
import math
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


MAX_FILE = 100 * 1024 * 1024
ATTACHMENT_ID = re.compile(r"\d{8}-[0-9a-f]{12}\Z")


def validate(data):
    if not isinstance(data, dict) or not {"text", "requestId"} <= set(data) or set(data) - {"text", "requestId", "attachments", "replyTo", "retryOf"}:
        raise ValueError("메시지와 요청 ID를 확인해 주세요.")
    # 실패·중단된 질문 다시 보내기(원이가 그 질문에 잇고, 재시작 때 멈춘 것은 같은 세션에서 이어서 한다)
    if "retryOf" in data and (not isinstance(data["retryOf"], str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", data["retryOf"])):
        raise ValueError("다시 보낼 질문을 확인해 주세요.")
    if not isinstance(data["text"], str) or not 1 <= len(data["text"].strip()) <= 12000:
        raise ValueError("메시지를 확인해 주세요.")
    if not isinstance(data["requestId"], str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,100}", data["requestId"]):
        raise ValueError("요청 ID를 확인해 주세요.")
    files = data.get("attachments", [])
    if (not isinstance(files, list) or len(files) > 10 or
            any(not isinstance(item, str) or not ATTACHMENT_ID.fullmatch(item) for item in files) or len(set(files)) != len(files)):
        raise ValueError("첨부 파일을 다시 확인해 주세요.")
    reply = data.get("replyTo")
    # decisionVersion: 맡긴 일의 결정 카드에 답할 때 그 결정 판(원이 서버가 바뀐 결정에 답하지 못하게 막는다).
    if reply is not None and (not isinstance(reply, dict) or set(reply) - {"decisionVersion"} != {"id", "part"} or
            not isinstance(reply["id"], str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", reply["id"]) or
            reply["part"] not in ("question", "answer") or
            "decisionVersion" in reply and (type(reply["decisionVersion"]) is not int or reply["decisionVersion"] < 1)):
        raise ValueError("답글 대상을 다시 확인해 주세요.")
    return data


def validate_read(data):
    # stream: only that stream was open, so only its answers are read (Ryan 2026-11-11 "최근작업흐름 옆에 1이 뜨는데 클릭해도 안 없어지는데").
    through = data.get("through") if isinstance(data, dict) and set(data) in ({"through"}, {"through", "stream"}) else None
    if isinstance(through, bool) or not isinstance(through, (int, float)) or not math.isfinite(through) or through <= 0:
        raise ValueError("읽은 시각을 확인해 주세요.")
    if "stream" in data and (not isinstance(data["stream"], str) or not re.fullmatch(r"[a-z0-9-]{1,40}", data["stream"])):
        raise ValueError("흐름을 확인해 주세요.")
    return data


def read_through(value):
    return value if not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value) and value >= 0 else None


def stream_marks(value):
    """Woni's per-stream read marks ({stream: time}), only well-formed entries; None when the server sends none."""
    if not isinstance(value, dict):
        return None
    return {key: mark for key, mark in list(value.items())[:200]
            if isinstance(key, str) and re.fullmatch(r"[a-z0-9-]{1,40}", key) and read_through(mark) is not None}


BLOCK_ID = re.compile(r"[A-Za-z0-9_-]{1,40}")
ACTION_ID = re.compile(r"[a-z][a-z0-9_]{0,31}")
MAX_VALUES_BYTES = 20000  # 조작에 실어 보내는 값(폼 입력 등)의 JSON 크기 한도


def validate_action(data):
    # 원이 답에 붙은 공통 블록의 조작: 원이 서버 /v1/actions가 받는 칸만, 받은 그대로 넘긴다(같은 request_id 재전송이
    # 원이에서 같은 조작으로 인정되도록). 형식은 원이 대화·요청 ID 규칙을 따른다(홀릭이의 UUID 규칙과 다르다).
    keys = {"request_id", "chat_id", "block_id", "action"}
    if not isinstance(data, dict) or not keys <= set(data) or set(data) - keys - {"values"}:
        raise ValueError("조작 요청을 확인해 주세요.")
    if not isinstance(data["request_id"], str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,100}", data["request_id"]):
        raise ValueError("요청 ID를 확인해 주세요.")
    if not isinstance(data["chat_id"], str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", data["chat_id"]):
        raise ValueError("대화를 다시 선택해 주세요.")
    if not isinstance(data["block_id"], str) or not BLOCK_ID.fullmatch(data["block_id"]) or \
            not isinstance(data["action"], str) or not ACTION_ID.fullmatch(data["action"]):
        raise ValueError("조작 요청을 확인해 주세요.")
    if "values" in data:
        try:
            size = len(json.dumps(data["values"], ensure_ascii=False, allow_nan=False).encode())
        except (TypeError, ValueError, RecursionError):
            size = None
        if not isinstance(data["values"], dict) or size is None or size > MAX_VALUES_BYTES:
            raise ValueError("입력한 값을 확인해 주세요.")
    return dict(data)


def validate_task_status(data):
    # Exactly what the Woni server's task-status takes; the screen never sends more.
    if not isinstance(data, dict) or set(data) != {"actionId", "status", "expectedEvent", "requestId"}:
        raise ValueError("할 일 상태 요청을 확인해 주세요.")
    if not isinstance(data["actionId"], str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", data["actionId"]):
        raise ValueError("할 일을 다시 선택해 주세요.")
    if data["status"] not in ("done", "open", "reported"):
        raise ValueError("변경할 상태를 확인해 주세요.")
    event = data["expectedEvent"]
    if not isinstance(event, str) or len(event) > 300 or any(ord(c) < 32 or ord(c) == 127 for c in event):
        raise ValueError("할 일 상태 기준을 확인해 주세요.")
    if not isinstance(data["requestId"], str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,100}", data["requestId"]):
        raise ValueError("요청 ID를 확인해 주세요.")
    return data


NOTE_ID = re.compile(r"[A-Za-z0-9_.:-]{1,200}")
EVIDENCE_ID = re.compile(r"[A-Za-z0-9_-]{1,100}")
CHAT_ID = re.compile(r"[A-Za-z0-9_-]{1,100}")
STREAM_ID = re.compile(r"[a-z0-9-]{1,40}")
OFFSET = re.compile(r"[0-9]{1,7}")
READ_QUERY_KEYS = {"notes": {"q", "offset"}, "note": {"id", "offset"},
                   "transcript": {"id", "offset", "format", "q", "evidenceId", "context"},
                   "chats": {"before", "stream", "through", "limit"}, "chat-search": {"q", "offset", "limit"}}
# The Woni server's own bounds: a chat page takes 1-200, a search page 1-50.
READ_LIMITS = {"chats": 200, "chat-search": 50}
CONNECT_ERROR = "원이에 연결하지 못했어요. Air15 연결을 확인해 주세요."


def read_query(operation, query):
    """Query of the note, transcript and chat-history reads: only known keys, each a bounded string."""
    if not isinstance(query, dict) or set(query) - READ_QUERY_KEYS[operation]:
        raise ValueError("원이 요청을 다시 확인해 주세요.")
    query = {key: str(value) if isinstance(value, int) and not isinstance(value, bool) else value for key, value in query.items()}
    if any(not isinstance(value, str) for value in query.values()):
        raise ValueError("원이 요청을 다시 확인해 주세요.")
    if "offset" in query and (not OFFSET.fullmatch(query["offset"]) or int(query["offset"]) > 1000000):
        raise ValueError("페이지 위치를 확인해 주세요.")
    if "q" in query and (len(query["q"]) > 300 or any(ord(c) < 32 or ord(c) == 127 for c in query["q"])):
        raise ValueError("검색어를 확인해 주세요.")
    if "limit" in query and (not re.fullmatch(r"[0-9]{1,3}", query["limit"]) or not 1 <= int(query["limit"]) <= READ_LIMITS[operation]):
        raise ValueError("불러올 개수를 확인해 주세요.")
    if operation == "chats":
        # Earlier chats before one, one stream from its start, or up to a found chat: chat IDs and a stream slug only.
        if any(key in query and not CHAT_ID.fullmatch(query[key]) for key in ("before", "through")):
            raise ValueError("대화를 다시 선택해 주세요.")
        if "stream" in query and not STREAM_ID.fullmatch(query["stream"]):
            raise ValueError("작업 흐름을 다시 선택해 주세요.")
        return query
    if operation == "chat-search":
        if not 1 <= len(query.get("q", "").strip()) <= 100:
            raise ValueError("찾을 말을 1~100자로 적어 주세요.")
        return query
    if operation == "notes":
        return query
    if not NOTE_ID.fullmatch(query.get("id", "")):
        raise ValueError("기록을 다시 선택해 주세요.")
    if operation == "note":
        return query
    if "evidenceId" in query:
        # One passage with its neighbours: nothing that selects a page or a search.
        if set(query) - {"id", "evidenceId", "context"} or not EVIDENCE_ID.fullmatch(query["evidenceId"]) or query.get("context", "1") not in ("0", "1", "2"):
            raise ValueError("원문 구간을 다시 선택해 주세요.")
    elif "context" in query or query.get("format", "passages") != "passages" or "q" in query and "format" not in query:
        # A full page takes only id and offset; a search or the passage list needs format=passages.
        raise ValueError("원이 요청을 다시 확인해 주세요.")
    return query


def pick(row, keys):
    return {key: row[key] for key in keys if key in row}


def clean_tasks(result):
    text = ("id", "kind", "title", "project", "due", "assignee", "requestedBy", "flow", "attention", "taskStatus", "previousStatus", "stateEvent", "quote",
            "requestQuote", "reportQuote", "recordTitle", "recordedAt", "counterpart", "sourceId", "guessBasis", "ownerGuess")
    def clean(row):
        item = {key: row[key] for key in text if isinstance(row.get(key), str)}
        if isinstance(row.get("archived"), bool):
            item["archived"] = row["archived"]
        if isinstance(row.get("autoBasis"), dict):
            item["autoBasis"] = {key: row["autoBasis"][key] for key in ("quote", "source", "at", "reason") if key in row["autoBasis"]}
        return item
    def count(key):
        value = result.get(key)
        return value if type(value) is int and value >= 0 else 0
    output = {key: [clean(row) for row in result.get(key) or [] if isinstance(row, dict)] for key in ("actions", "completedActions", "archivedActions")}
    output["counts"] = {name: count(key) for name, key in (
        ("mine", "actionCount"), ("delegated", "delegatedCount"), ("unassigned", "unassignedCount"), ("followup", "followupCount"),
        ("due", "dueCount"), ("autoDone", "autoDoneCount"), ("completed", "completedActionCount"), ("archived", "archivedCount"))}
    synced = result.get("syncedAt")
    output["syncedAt"] = synced if type(synced) in (int, float) and math.isfinite(synced) else None
    output["error"] = result.get("driveError") if isinstance(result.get("driveError"), str) else ""
    return output


def clean_notes(result):
    output = {"items": [pick(row, ("id", "title", "recordedAt", "preview")) for row in result.get("items") or [] if isinstance(row, dict)],
              "total": result.get("total") if type(result.get("total")) is int else 0,
              "nextOffset": result.get("nextOffset") if type(result.get("nextOffset")) is int else None,
              "query": result.get("query") if isinstance(result.get("query"), str) else "",
              "error": result.get("error") if isinstance(result.get("error"), str) else ""}
    return output


def clean_note(result):
    output = pick(result, ("id", "title", "recordedAt", "text", "nextOffset", "revision"))
    if isinstance(result.get("url"), str) and result["url"].startswith("https://drive.google.com/"):
        output["url"] = result["url"]
    return output


def clean_transcript(result, query):
    segment = ("id", "kind", "label", "text", "start", "end", "speaker", "transcriptDoubt")
    if "evidenceId" in query:
        output = pick(result, segment + ("sourceId", "revision"))
        if isinstance(result.get("context"), list):
            output["context"] = [pick(row, segment) for row in result["context"] if isinstance(row, dict)]
        return output
    if query.get("format") == "passages":
        output = pick(result, ("sourceId", "total", "nextOffset", "query", "label", "revision"))
        output["passages"] = [pick(row, segment + ("position",)) for row in result.get("passages") or [] if isinstance(row, dict)]
        return output
    return pick(result, ("sourceId", "text", "truncated", "offset", "nextOffset", "revision", "label"))


CHAT_KEYS = ("id", "kind", "text", "answer", "status", "progress", "createdAt", "finishedAt", "stream", "streamTitle", "replyTo",
             "retriedBy", "errorKind", "toolsRan")  # 실패·중단 안내와 다시 보내기


NOTICES = ("decision", "deployed", "result", "todo")
NOTICE_STATES = ("open", "resolved")
GIDEON_TASK_ID = re.compile(r"[A-Za-z0-9_.:-]{1,64}")


def notice_fields(row):
    # What kind of alert a chat is, the state of a decision and the Gideon task it concerns. Each field passes only when it
    # is one of the known values, else it is left out: the screen shows a plain alert and no button.
    output = {}
    if isinstance(row.get("notice"), str) and row["notice"] in NOTICES:
        output["notice"] = row["notice"]
    if isinstance(row.get("noticeState"), str) and row["noticeState"] in NOTICE_STATES:
        output["noticeState"] = row["noticeState"]
    if isinstance(row.get("gideonTaskId"), str) and GIDEON_TASK_ID.fullmatch(row["gideonTaskId"]):
        output["gideonTaskId"] = row["gideonTaskId"]
    return output


def clean_chat(chat):
    item = {key: chat[key] for key in CHAT_KEYS if key in chat}
    # 공통 블록(blocks=1로 받은 답): 여기서는 모양만 본다. 스키마 검증은 보드 쪽 checked_blocks가 한다(이 파일은 원격에서
    # 혼자 실행되므로 검증기를 불러오지 않는다). body는 블록과 함께만 싣는다.
    if isinstance(chat.get("blocks"), list) and chat["blocks"] and isinstance(chat.get("body"), str):
        item.update(body=chat["body"], blocks=chat["blocks"])
    item.update(notice_fields(chat))
    if type(chat.get("seq")) is int and chat["seq"] >= 0:
        item["seq"] = chat["seq"]  # the chat's place in Woni's whole list: pages fetched apart are merged by it
    item["attachments"] = [{key: file[key] for key in ("id", "name", "size", "mime") if key in file}
                           for file in (chat.get("attachments") or []) if isinstance(file, dict)]
    return item


def count_of(value):
    return value if type(value) is int and value >= 0 else 0


DELEGATED_STATUSES = ("running", "blocked", "decision", "complete", "stopped")


def clean_delegated(value):
    """원이에게 맡긴 일(앱 '맡긴 일'과 같은 원본). 알려진 칸만, 문자열은 원이 서버의 길이 제한 안에서."""
    if not isinstance(value, dict) or not isinstance(value.get("items"), list):
        return None
    def text(row, key, limit):
        return row[key] if isinstance(row.get(key), str) and len(row[key]) <= limit else ""
    def number(row, key):
        return row[key] if type(row.get(key)) in (int, float) and math.isfinite(row[key]) else None
    items = []
    for row in value["items"][:200]:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not CHAT_ID.fullmatch(row["id"]) \
                or row.get("status") not in DELEGATED_STATUSES:
            continue
        item = {"id": row["id"], "status": row["status"], "title": text(row, "title", 120),
                **{key: text(row, key, 700) for key in ("work", "result", "reason")}, "recovery": text(row, "recovery", 500),
                "nextCheckAt": number(row, "nextCheckAt"), "updatedAt": number(row, "updatedAt"),
                "decisionVersion": count_of(row.get("decisionVersion")), "readVersion": count_of(row.get("readVersion")),
                "jobs": [{"title": text(job, "title", 200), "status": text(job, "status", 20)}
                         for job in (row.get("jobs") or [])[:500] if isinstance(job, dict)]}
        replies = [{"label": text(option, "label", 80), "draft": text(option, "draft", 2000), "detail": text(option, "detail", 300),
                    "recommended": option.get("recommended") is True}
                   for option in (row.get("decisionReplies") or [])[:4] if isinstance(option, dict)]
        replies = [option for option in replies if option["label"].strip() and option["draft"].strip()]
        if replies:
            item["decisionReplies"] = replies
        items.append(item)
    return {"items": items, "unreadDecisions": count_of(value.get("unreadDecisions"))}


def clean_chats(result):
    output = {"chats": [clean_chat(chat) for chat in result.get("chats") or [] if isinstance(chat, dict)],
              "hasMore": result.get("hasMore") is True, "total": count_of(result.get("total"))}
    if result.get("tooFar") is True:
        output["tooFar"] = True  # the found chat is too far back to fetch up to: the screen opens its stream instead
    if isinstance(result.get("streamTitle"), str):
        output["streamTitle"] = result["streamTitle"]
    return output


def clean_chat_search(result):
    hit = ("id", "kind", "status", "createdAt", "finishedAt", "stream", "streamTitle", "question", "snippet")
    def clean(row):
        item = pick(row, hit)
        item.update(notice_fields(row))
        if type(row.get("seq")) is int:
            item["seq"] = row["seq"]
        return item
    return {"q": result.get("q") if isinstance(result.get("q"), str) else "",
            "items": [clean(row) for row in result.get("items") or [] if isinstance(row, dict)],
            "total": count_of(result.get("total")),
            "nextOffset": result.get("nextOffset") if type(result.get("nextOffset")) is int else None,
            "streams": [pick(row, ("id", "title", "count", "lastAt")) for row in result.get("streams") or [] if isinstance(row, dict)]}


def clean_streams(result):
    keys = ("id", "title", "count", "running", "unread", "lastAt", "lastId", "lastText", "lastAnswer", "lastStatus")
    return {"items": [pick(row, keys) for row in result.get("items") or [] if isinstance(row, dict)],
            "total": count_of(result.get("total"))}


def finite(value):
    return value if type(value) in (int, float) and math.isfinite(value) else None


def clipped(row, key, limit):
    return row[key][:limit] if isinstance(row.get(key), str) else ""


def clean_progress(result):
    """원이 개발 진행(/v1/progress, 라이언원 '개발 진행' 카드와 같은 원본): 알려진 칸만, 기디언 작업 ID 규칙을 지킨 행만."""
    view = result.get("progress")
    if not isinstance(view, dict):
        raise RuntimeError(CONNECT_ERROR)
    counts = view.get("counts") if isinstance(view.get("counts"), dict) else {}
    recent = view.get("recent")
    def eta(value):
        if not isinstance(value, dict):
            return None
        out = {key: value[key] for key in ("samples", "median_minutes", "p25_minutes", "p75_minutes")
               if type(value.get(key)) is int and value[key] >= 0}
        out.update({key: finite(value.get(key)) for key in ("started_at", "at")})
        out["label"] = clipped(value, "label", 40)
        return out if len(out) == 7 and None not in out.values() and out["median_minutes"] > 0 else None
    def rows(key, time_key):
        output = []
        for row in (view.get(key) or [])[:200]:
            if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not GIDEON_TASK_ID.fullmatch(row["id"]):
                continue
            item = {"id": row["id"], "title": clipped(row, "title", 300), "reason": clipped(row, "reason", 300), time_key: finite(row.get(time_key))}
            if eta(row.get("eta")):
                item["eta"] = eta(row["eta"])
            if isinstance(row.get("deadline"), str) and len(row["deadline"]) <= 100:
                item["deadline"] = row["deadline"]
            output.append(item)
        return output
    return {"progress": {
        "at": finite(view.get("at")),
        "counts": {**{key: count_of(counts.get(key)) for key in ("decision", "working", "stalled")},
                   **{key: counts[key] if type(counts.get(key)) is int and counts[key] >= 0 else None for key in ("done", "failed")}},
        "recent": {key: count_of(recent.get(key)) for key in ("done", "findings", "cancelled", "failed")} if isinstance(recent, dict) else None,
        "decisions": rows("decisions", "since"), "working": rows("working", "last_progress_at"), "stalled": rows("stalled", "last_progress_at")}}


JUDGMENT_ID = re.compile(r"[a-f0-9]{32}")
PROPOSAL_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
COMPANY = re.compile(r"[^\x00-\x1f\x7f]{1,40}")
EVIDENCE_SOURCES = ("transcript", "summary", "chat", "gmail", "slack", "gideon")
JUDGMENT_QUERY = {"grouped": ("1",), "bucket": ("recent", "past")}
JUDGMENT_NUMBERS = {"days": 3650, "offset": 1000000, "limit": 30}  # 원이 서버 judgment_queue.read의 범위


def judgment_query(query):
    """판단 확인함 읽기: 원이 서버가 받는 칸만, 숫자는 숫자 글자만(서버가 그대로 int()로 읽는다)."""
    if not isinstance(query, dict) or set(query) - set(JUDGMENT_QUERY) - set(JUDGMENT_NUMBERS) - {"company"}:
        raise ValueError("판단 목록 요청을 확인해 주세요.")
    query = {key: str(value) if type(value) is int else value for key, value in query.items()}
    if any(not isinstance(value, str) for value in query.values()) or \
            any(key in query and query[key] not in allowed for key, allowed in JUDGMENT_QUERY.items()):
        raise ValueError("판단 목록 요청을 확인해 주세요.")
    if any(key in query and (not re.fullmatch(r"[0-9]{1,7}", query[key]) or int(query[key]) > top) for key, top in JUDGMENT_NUMBERS.items()):
        raise ValueError("판단 목록의 기간과 페이지를 확인해 주세요.")
    if query.get("company") and not COMPANY.fullmatch(query["company"]):
        raise ValueError("회사를 다시 선택해 주세요.")
    return query


def clean_judgment(result):
    """판단 확인함(/v1/judgment-queue): 카드·회사별 수·원칙 수정안. 형식이 맞지 않는 카드와 수정안은 뺀다."""
    def evidence(value):
        value = value if isinstance(value, dict) else {}
        out = {"source": value["source"] if value.get("source") in EVIDENCE_SOURCES else "",
               "sourceId": clipped(value, "sourceId", 200), "evidenceId": clipped(value, "evidenceId", 100),
               "quote": clipped(value, "quote", 2000), "at": finite(value.get("at"))}
        if isinstance(value.get("sourceUrl"), str) and value["sourceUrl"].startswith("https://") and len(value["sourceUrl"]) <= 2000:
            out["sourceUrl"] = value["sourceUrl"]
        return out
    cards = []
    for row in (result.get("cards") or [])[:30]:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not JUDGMENT_ID.fullmatch(row["id"]) \
                or not isinstance(row.get("day"), str) or not DAY.fullmatch(row["day"]):
            continue
        members = row.get("memberIds", [row["id"]])
        size = row.get("size", 1)
        # 같은 판단 묶음은 구성원 모두에 같은 결정을 보낸다: 목록이 어긋난 카드는 보여 주지 않는다(앱 JudgmentCard와 같은 조건).
        if (not isinstance(members, list) or type(size) is not int or len(members) != size or len(set(members)) != size or row["id"] not in members
                or any(not isinstance(member, str) or not JUDGMENT_ID.fullmatch(member) for member in members) or size > 200):
            continue
        oldest = row.get("oldestDay") if isinstance(row.get("oldestDay"), str) and DAY.fullmatch(row["oldestDay"]) else row["day"]
        cards.append({"id": row["id"], "text": clipped(row, "text", 2000), "company": clipped(row, "company", 40), "day": row["day"],
                      "oldestDay": oldest, "size": size, "memberIds": members, "evidence": evidence(row.get("evidence"))})
    recent = result.get("recent") if isinstance(result.get("recent"), dict) else {}
    company_counts = recent.get("companyCounts") if isinstance(recent.get("companyCounts"), dict) else {}
    proposals = []
    for row in (result.get("principleProposals") or [])[:50]:
        replay = row.get("replay") if isinstance(row, dict) else None
        if (not isinstance(row, dict) or not isinstance(row.get("id"), str) or not PROPOSAL_ID.fullmatch(row["id"])
                or not isinstance(row.get("text"), str) or not row["text"].strip() or not isinstance(replay, dict)
                or any(type(replay.get(key)) is not int or replay[key] < 0 for key in ("n", "before", "after")) or replay["n"] < 1):
            continue
        proposals.append({"id": row["id"], "text": clipped(row, "text", 2000), "reason": clipped(row, "reason", 2000),
                          "misses": count_of(row.get("misses")), "at": finite(row.get("at")),
                          "replay": {key: replay[key] for key in ("n", "before", "after")}, "smallSample": row.get("smallSample") is True})
    day = result.get("day")
    return {"day": day if isinstance(day, str) and DAY.fullmatch(day) else "", "total": count_of(result.get("total")), "cards": cards,
            "recent": {"total": count_of(recent.get("total")), "newYesterday": count_of(recent.get("newYesterday")),
                       "companyCounts": {key: value for key, value in list(company_counts.items())[:20]
                                         if isinstance(key, str) and COMPANY.fullmatch(key) and type(value) is int and value >= 0}},
            "pastTotal": count_of(result.get("pastTotal")),
            "companies": [name for name in (result.get("companies") or [])[:50] if isinstance(name, str) and COMPANY.fullmatch(name)],
            "principleProposals": proposals}


def validate_snooze(data):
    # 판단 '나중에': 원이 서버 judgment_queue.snooze가 받는 칸 그대로(오늘 날짜와 판단 하나).
    if not isinstance(data, dict) or set(data) != {"day", "id"} or not isinstance(data["day"], str) or not DAY.fullmatch(data["day"]) \
            or not isinstance(data["id"], str) or not JUDGMENT_ID.fullmatch(data["id"]):
        raise ValueError("나중에 볼 판단을 확인해 주세요.")
    return data


def validate_correction(data):
    # 판단 '맞아요·고쳐요·아니에요': 원이 서버 correct_learned_memory가 받는 칸 그대로. 원이가 본문으로 같은 요청인지 가리므로 바꾸지 않는다.
    if not isinstance(data, dict) or set(data) != {"requestId", "id", "change", "text"}:
        raise ValueError("판단 교정 요청을 확인해 주세요.")
    if not isinstance(data["requestId"], str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,100}", data["requestId"]):
        raise ValueError("요청 ID를 확인해 주세요.")
    if not isinstance(data["id"], str) or not JUDGMENT_ID.fullmatch(data["id"]) or data["change"] not in ("confirm", "correct", "withdraw"):
        raise ValueError("교정할 판단을 다시 선택해 주세요.")
    text = data["text"]
    if not isinstance(text, str) or len(text) > 400 or any(ord(c) < 32 and c != "\n" or ord(c) == 127 for c in text) \
            or data["change"] == "correct" and not text.strip():
        raise ValueError("고친 판단을 400자 안에서 적어 주세요.")
    return data


def validate_principle(data):
    # 원칙 수정안 결정: 라이언이 누른 것만(자동 승인 경로 없음). approved는 참·거짓만.
    if not isinstance(data, dict) or set(data) != {"id", "approved"} or not isinstance(data["id"], str) \
            or not PROPOSAL_ID.fullmatch(data["id"]) or type(data["approved"]) is not bool:
        raise ValueError("원칙 수정안과 넣을지 여부를 확인해 주세요.")
    return data


def judgment_reply(operation, data, result):
    """판단 쓰기의 답이 보낸 요청의 것인지 확인한다. 아니면 저장 여부를 모르는 것으로 본다(같은 요청으로만 다시 보낸다)."""
    if operation == "judgment-queue" and result.get("snoozed") == 1 and type(result["snoozed"]) is int and result.get("day") == data["day"]:
        return {"day": data["day"], "snoozed": 1}
    item = result.get("item")
    if operation == "learned-memory" and isinstance(item, dict) and item.get("replaces") == data["id"]:
        return {"id": data["id"], "saved": True}
    if operation == "principle-proposal" and result.get("id") == data["id"] and result.get("status") in ("approved", "rejected"):
        return {"id": data["id"], "status": result["status"]}
    raise RuntimeError(CONNECT_ERROR)


HISTORY_CLEANERS = {"chats": clean_chats, "chat-search": clean_chat_search, "streams": clean_streams,
                    "progress": clean_progress, "judgment-queue": clean_judgment}
def validate_dictation(data):
    if (not isinstance(data, dict) or set(data) != {"id", "pcm"} or
            not isinstance(data["id"], str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,80}", data["id"]) or
            not isinstance(data["pcm"], str) or not 0 < len(data["pcm"]) <= 512000):
        raise ValueError("녹음 조각을 확인해 주세요.")
    return data


WRITE_VALIDATORS = {"dictation": validate_dictation, "state": validate, "read": validate_read, "task-status": validate_task_status, "action": validate_action,
                    "judgment-queue": validate_snooze, "learned-memory": validate_correction, "principle-proposal": validate_principle}
WRITE_PATHS = {"dictation": "dictation/chunk", "state": "chat", "read": "read", "task-status": "task-status", "action": "actions",
               "judgment-queue": "judgment-queue", "learned-memory": "learned-memory", "principle-proposal": "principle-proposal"}
JUDGMENT_WRITES = ("judgment-queue", "learned-memory", "principle-proposal")
UNKNOWN_WRITES = ("task-status", "action") + JUDGMENT_WRITES  # 결과 불명이면 같은 요청 ID로만 다시 보내는 쓰기


def local_call(data=None, home=None, operation="state", query=None):
    # A write is a chat message (operation "state"), the shared read mark ("read") or a task status ("task-status").
    if (operation not in ("dictation", "state", "activity", "chat", "worker-result", "read", "tasks", "notes", "note", "transcript", "task-status",
                          "chats", "chat-search", "streams", "action", "progress", "judgment-queue", "learned-memory", "principle-proposal") or
            data is not None and operation not in WRITE_VALIDATORS or
            data is None and operation in ("dictation", "read", "task-status", "action", "learned-memory", "principle-proposal")):
        raise ValueError("원이 요청을 다시 확인해 주세요.")
    query = query or {}
    if operation == "judgment-queue" and data is None:
        query = judgment_query(query)
    elif operation == "chat":
        if set(query) != {"id"} or not isinstance(query["id"], str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", query["id"]):
            raise ValueError("대화를 다시 선택해 주세요.")
    elif operation == "worker-result":
        if set(query) != {"batch", "n"} or not re.fullmatch(r"\d{8}-\d{6}-[0-9a-f]{4}", str(query["batch"])) or str(query["n"]) not in tuple("12345678"):
            raise ValueError("작업 결과를 다시 선택해 주세요.")
    elif operation in READ_QUERY_KEYS:
        query = read_query(operation, query)
    elif query:
        raise ValueError("원이 요청을 다시 확인해 주세요.")
    if data is None and operation in ("chat", "chats"):
        query = {**query, "blocks": "1"}  # 하던일 웹은 공통 블록을 그린다: 답에 body·blocks를 함께 받는다
    config = json.loads(((home or Path.home()) / ".local/share/ryan-one/config.json").read_text())
    token = config["token"] if data is not None else config.get("readToken") or config["token"]
    headers = {"Authorization": "Bearer " + token, "X-Woni-Task-Roles": "1"}
    if data is not None:
        body = json.dumps(WRITE_VALIDATORS[operation](data), ensure_ascii=False).encode()
        headers.update({"Content-Type": "application/json", "X-Woni": "1"})
        request = Request("http://127.0.0.1:18772/v1/" + WRITE_PATHS[operation], data=body, headers=headers)
    else:
        url = "http://127.0.0.1:18772/v1/" + ("state" if operation == "tasks" else operation)
        if operation == "state":
            query = {"view": "chat", "blocks": "1"}
        request = Request(url + ("?" + urlencode(query) if query else ""), headers=headers)
    try:
        with urlopen(request, timeout=15) as response:
            result = json.load(response)
    except HTTPError as exc:
        try:
            payload = json.load(exc)
            message = payload.get("error") if isinstance(payload, dict) else None
        except (ValueError, OSError):
            message = None
        if operation == "state" and data is not None:
            if (not 400 <= exc.code < 500 or exc.code in (408, 409)
                    or not isinstance(message, str) or not message.strip()):
                raise RuntimeError(CONNECT_ERROR) from None  # the chat may have been saved
        if operation == "dictation" and (exc.code >= 500 or exc.code in (408, 429)):
            raise RuntimeError(CONNECT_ERROR) from None
        if operation == "task-status" and exc.code >= 500:
            raise RuntimeError(message or CONNECT_ERROR) from None  # the change may have been saved
        if (operation == "action" or operation in JUDGMENT_WRITES and data is not None) and \
                (exc.code >= 500 or exc.code in (408, 429) or not isinstance(message, str) or not message.strip()):
            raise RuntimeError(CONNECT_ERROR) from None  # 접수됐을 수 있다: 같은 요청으로만 다시 보낸다
        raise ValueError(message or "원이 요청을 처리하지 못했어요.") from None
    except (URLError, OSError, ValueError):
        raise RuntimeError(CONNECT_ERROR) from None
    if operation == "dictation":
        if (not isinstance(result, dict) or result.get("id") != data["id"] or
                not isinstance(result.get("text"), str) or len(result["text"]) > 4096):
            raise RuntimeError(CONNECT_ERROR)
        reply = {"id": data["id"], "text": result["text"]}
        # 엔진이 말소리를 못 찾은 조각(소음·쉼)은 speech=false로 온다. 웹이 건너뛸 수 있게 그대로 넘긴다.
        if isinstance(result.get("speech"), bool):
            if result["speech"] is False and result["text"]:
                raise RuntimeError(CONNECT_ERROR)
            reply["speech"] = result["speech"]
        return reply
    if operation in ("tasks", "notes", "note", "transcript", "task-status", "chats", "chat-search", "streams", "action") + JUDGMENT_WRITES + ("progress",) \
            and not isinstance(result, dict):
        raise RuntimeError(CONNECT_ERROR)
    if operation in JUDGMENT_WRITES and data is not None:
        return judgment_reply(operation, data, result)
    if operation in HISTORY_CLEANERS:
        return HISTORY_CLEANERS[operation](result)
    if operation == "tasks":
        return clean_tasks(result)
    if operation == "notes":
        return clean_notes(result)
    if operation == "note":
        return clean_note(result)
    if operation == "transcript":
        return clean_transcript(result, query)
    if operation == "action":
        # ok가 참·거짓이 아니거나 다른 대화·요청의 결과면 판단하지 않는다(화면은 결과 불명으로 보고 같은 request_id로만 다시 보낸다).
        if not isinstance(result.get("ok"), bool) or result.get("chatId") not in (None, data["chat_id"]) or \
                result.get("requestId") not in (None, data["request_id"]):
            raise RuntimeError(CONNECT_ERROR)
        output = {"ok": result["ok"], "duplicate": result.get("duplicate") is True, "chatId": data["chat_id"],
                  "requestId": data["request_id"], "state": result.get("state") if isinstance(result.get("state"), str) else None}
        if isinstance(result.get("block"), dict):
            output["block"] = result["block"]
        return output
    if operation == "task-status":
        output = pick(result, ("actionId", "taskStatus", "stateEvent", "result"))
        if set(output) != {"actionId", "taskStatus", "stateEvent", "result"} or output["result"] not in ("saved", "unconfirmed"):
            raise RuntimeError(CONNECT_ERROR)  # an answer this screen cannot read is not a verdict on the save
        return output
    if data is None and operation in ("state", "chat"):
        chats = [clean_chat(chat) for chat in (result.get("chats", []) if operation == "state" else [result]) if isinstance(chat, dict)]
        if operation == "chat":
            return chats[0] if chats else {}
        output = {"enabled": True, "chats": chats, "activity": result.get("activity", {})}
        archive = result.get("archiveFollowup")
        if isinstance(archive, dict):
            card = {key: archive[key] for key in ("title", "status", "summary", "evidence", "draft")
                    if isinstance(archive.get(key), str) and 0 < len(archive[key]) <= 300}
            if {"title", "status", "summary"} <= card.keys():
                output["archiveFollowup"] = card
        # The state holds Woni's latest 60 chats; these say whether earlier ones can be fetched with /v1/chats.
        delegated = clean_delegated(result.get("delegatedWork"))
        if delegated is not None:
            output["delegatedWork"] = delegated
        if isinstance(result.get("chatsHasMore"), bool):
            output["chatsHasMore"] = result["chatsHasMore"]
        if type(result.get("chatTotal")) is int and result["chatTotal"] >= 0:
            output["chatTotal"] = result["chatTotal"]
        if read_through(result.get("readThrough")) is not None:
            output["readThrough"] = result["readThrough"]  # 원이앱·하던일이 함께 쓰는 '이 시각까지 끝난 답은 읽음'
            if stream_marks(result.get("streamRead")) is not None:
                output["streamRead"] = stream_marks(result["streamRead"])  # 흐름만 열어 읽은 답: 그 흐름은 이 시각까지 읽음
        return output
    if data is None and operation == "activity":
        def clean_row(row):
            keys = ("id", "text", "stream", "streamTitle", "status", "createdAt", "finishedAt", "progress", "tools", "workers", "workersFailed")
            item = {key: row[key] for key in keys if key in row}
            item["steps"] = [{"tool": step.get("tool", "")} for step in (row.get("steps") or []) if isinstance(step, dict)]
            item["batches"] = [{"id": batch.get("id"), "tasks": [{key: task[key] for key in ("n", "title", "status", "seconds") if key in task}
                                  for task in (batch.get("tasks") or []) if isinstance(task, dict)]}
                               for batch in (row.get("batches") or []) if isinstance(batch, dict)]
            return item
        output = {key: [clean_row(row) for row in (result.get(key) or []) if isinstance(row, dict)] for key in ("running", "recent")}
        output["loose"] = [clean_row({"text": "대화와 연결되지 않은 작업", "status": "running", "batches": [batch]})
                           for batch in (result.get("loose") or []) if isinstance(batch, dict)]
        return output
    if data is None and operation == "worker-result":
        return {key: result[key] for key in ("batch", "n", "text", "truncated") if key in result}
    if operation == "read":
        if read_through(result.get("readThrough")) is None:
            raise ValueError("읽음 표시를 확인하지 못했어요.")
        marks = stream_marks(result.get("streamRead"))
        return {"readThrough": result["readThrough"], **({"streamRead": marks} if marks is not None else {})}
    return {key: result[key] for key in ("id", "status") if key in result}


def checked_blocks(result, operation, data=None):
    """보드 쪽에서만: 답에 실린 공통 블록은 하던일의 스키마 검증(holicii_bridge.valid_blocks)을 통과할 때만 남긴다.
    통과하지 못하면 body·blocks를 함께 빼서 화면이 완전한 답(answer)만 보여 주게 한다. 조작 응답의 block은 누른 그 블록일 때만."""
    if not isinstance(result, dict):
        return result
    from holicii_bridge import valid_blocks, display_blocks
    if operation == "action":
        block = result.get("block")
        if block is not None and not (isinstance(block, dict) and block.get("id") == (data or {}).get("block_id") and valid_blocks([block])):
            result.pop("block", None)
        return result
    if operation not in ("state", "chat", "chats") or data is not None:
        return result
    for chat in [result] if operation == "chat" else result.get("chats") or []:
        if isinstance(chat, dict) and "blocks" in chat:
            blocks = display_blocks(chat["blocks"])
            if blocks and isinstance(chat.get("body"), str):
                chat["blocks"] = blocks
                continue
            chat.pop("blocks", None)
            chat.pop("body", None)
    return result


# Fixed program, with metadata and bytes on stdin. No credentials or file names enter SSH argv.
UPLOAD_PROGRAM = r'''import http.client,json,sys
from pathlib import Path
from urllib.parse import quote_plus
try:
    meta=json.loads(sys.stdin.buffer.readline(16384))
    config=json.loads((Path.home()/'.local/share/ryan-one/config.json').read_text())
    connection=http.client.HTTPConnection('127.0.0.1',18772,timeout=120)
    connection.putrequest('POST','/v1/attachment')
    for key,value in {'Authorization':'Bearer '+config['token'],'X-Woni':'1','X-File-Name':quote_plus(meta['name']),
                      'Content-Type':meta['mime'],'Content-Length':str(meta['size'])}.items(): connection.putheader(key,value)
    connection.endheaders()
    remaining=meta['size']
    while remaining:
        chunk=sys.stdin.buffer.read(min(1048576,remaining))
        if not chunk: raise ValueError('incomplete input')
        connection.send(chunk); remaining-=len(chunk)
    response=connection.getresponse(); raw=response.read(65537)
    if len(raw)>65536: raise ValueError('oversized response')
    result=json.loads(raw)
    if response.status != 200: print(json.dumps({'error':'파일을 원이에 올리지 못했어요. 다시 첨부해 주세요.'}))
    else: print(json.dumps({'attachment':result},ensure_ascii=True))
except Exception:
    print(json.dumps({'error':'파일을 원이에 올리지 못했어요. 연결을 확인해 주세요.'}))
'''


class WoniBridge:
    def __init__(self, hosts, config, state_dir):
        self.hosts = {host["name"]: host for host in hosts}
        self.config, self.state_dir = Path(config), state_dir

    def host(self):
        if not self.config.exists():
            return None
        info = self.config.lstat()
        if not self.config.is_file() or self.config.is_symlink() or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("원이 연결 설정의 소유권과 권한을 확인해 주세요.")
        data = json.loads(self.config.read_text())
        if not isinstance(data, dict) or set(data) != {"host"} or data["host"] not in self.hosts:
            raise ValueError("원이 연결 기기 설정을 확인해 주세요.")
        host = self.hosts[data["host"]]
        if host.get("platform") == "windows":
            raise ValueError("원이 연결 기기를 확인해 주세요.")
        return host

    def call(self, data=None, operation="state", query=None):
        host = self.host()
        if host is None:
            if data is not None or operation != "state":
                raise ValueError("원이가 연결되지 않았어요.")
            return {"enabled": False}
        if data is not None:
            if operation not in WRITE_VALIDATORS:
                raise ValueError("원이 요청을 다시 확인해 주세요.")
            WRITE_VALIDATORS[operation](data)
        if operation == "dictation" and not host.get("local"):
            raise ValueError("이 기기에서는 받아쓰기를 지원하지 않습니다.")
        if host.get("local"):
            return checked_blocks(local_call(data, operation=operation, query=query), operation, data)
        from server import collector_command
        program = ("REMOTE_REQUEST = " + ascii(data) + "\nREMOTE_OPERATION = " + ascii(operation) +
                   "\nREMOTE_QUERY = " + ascii(query) + "\n").encode() + Path(__file__).read_bytes()
        try:
            result = subprocess.run(collector_command(host, [], self.state_dir), input=program,
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=25, check=False)
            if result.returncode or len(result.stdout) > 8 * 1024 * 1024:
                raise RuntimeError()
            payload = json.loads(result.stdout)
        except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError, RuntimeError):
            raise RuntimeError("원이에 연결하지 못했어요. 전송했다면 기존 대화를 확인해 주세요.") from None
        if isinstance(payload, dict) and payload.get("failed"):  # not "error": the task and note replies carry their own error text
            message = payload.get("error") or CONNECT_ERROR
            if payload.get("unknown") and data is not None and (operation in UNKNOWN_WRITES or operation == "state"):
                raise RuntimeError(message)
            raise ValueError(message)
        return checked_blocks(payload, operation, data)

    def upload(self, stream, length, name, mime):
        host = self.host()
        if host is None:
            raise ValueError("원이가 연결되지 않았어요.")
        if not isinstance(length, int) or not 0 < length <= MAX_FILE:
            raise ValueError("파일은 100MB 이하로 첨부해 주세요.")
        if not isinstance(name, str) or not name.strip() or len(name) > 200 or any(ord(c) < 32 for c in name):
            raise ValueError("파일 이름을 확인해 주세요.")
        if not isinstance(mime, str) or not re.fullmatch(r"[\w.+-]+/[\w.+-]+", mime):
            mime = "application/octet-stream"
        if host.get("local"):
            command = [sys.executable, "-I", "-c", UPLOAD_PROGRAM]
        else:
            from server import ssh_command
            remote = shlex.quote(host["python"]) + " -I -c " + shlex.quote(UPLOAD_PROGRAM)
            command = ssh_command(host, remote, self.state_dir)
        try:
            with tempfile.TemporaryFile() as body:
                body.write((json.dumps({"size": length, "name": name, "mime": mime}, ensure_ascii=True) + "\n").encode())
                remaining = length
                while remaining:
                    chunk = stream.read(min(remaining, 1024 * 1024))
                    if not chunk:
                        raise ValueError("파일을 끝까지 받지 못했어요. 다시 첨부해 주세요.")
                    body.write(chunk)
                    remaining -= len(chunk)
                body.seek(0)
                result = subprocess.run(command, stdin=body, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=180, check=False)
            if result.returncode or len(result.stdout) > 65536:
                raise RuntimeError()
            value = json.loads(result.stdout)
            if value.get("error"):
                raise ValueError(value["error"])
            attachment = value.get("attachment")
            if not isinstance(attachment, dict) or not isinstance(attachment.get("id"), str) or not ATTACHMENT_ID.fullmatch(attachment["id"]):
                raise RuntimeError()
            return {"attachment": {key: attachment[key] for key in ("id", "name", "size", "mime") if key in attachment}}
        except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError, RuntimeError):
            raise RuntimeError("파일을 원이에 올리지 못했어요. 연결을 확인해 주세요.") from None


if __name__ == "__main__" and "REMOTE_REQUEST" in globals():
    try:
        print(json.dumps(local_call(REMOTE_REQUEST, operation=REMOTE_OPERATION, query=REMOTE_QUERY), ensure_ascii=True))
    except ValueError as exc:
        print(json.dumps({"failed": True, "error": str(exc)}, ensure_ascii=True))
    except Exception:
        print(json.dumps({"failed": True, "error": CONNECT_ERROR, "unknown": True}, ensure_ascii=True))
