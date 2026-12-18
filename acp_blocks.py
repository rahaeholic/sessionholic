"""ACP 어댑터의 질문·승인 요청 ↔ 공통 블록(agent-ui-blocks v1). 순수 함수만 둔다.

acp_host.py(상주 데몬)가 쓰므로 표준 라이브러리와 agent_blocks_validate만 쓴다. Python 3.9 문법.
요청 하나는 블록 목록과 응답을 만드는 데 필요한 plan으로 바뀐다. 블록이 모두 답해지면 result()가 어댑터에 보낼
JSON-RPC 결과를 만든다.
"""
import copy
import re

import agent_blocks_validate

PERMISSION_KINDS = ("allow_once", "allow_always", "reject_once", "reject_always")
PERMISSION_LABELS = {"allow_once": "허용", "allow_always": "항상 허용", "reject_once": "거부", "reject_always": "항상 거부"}
QUESTION = re.compile(r"question_(\d+)\Z")
OPEN = ("open", "pending")


def _cut(value, limit):
    text = value if isinstance(value, str) else ""
    text = text.strip()
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _text(value):
    if isinstance(value, list):
        return " ".join(str(part) for part in value)
    return value if isinstance(value, str) else ""


def permission_request(params):
    """session/request_permission → ([approval 블록], plan). plan["answers"]는 버튼 id → 원래 optionId·kind."""
    call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
    raw = call.get("rawInput") if isinstance(call.get("rawInput"), dict) else {}
    locations = [row.get("path") for row in call.get("locations") or [] if isinstance(row, dict)]
    path = next((value for value in locations if isinstance(value, str) and value), None) \
        or raw.get("file_path") or raw.get("path") or raw.get("cwd")
    rows = []
    for label, value in (("명령", _text(raw.get("command"))), ("설명", raw.get("description")),
                         ("경로", path), ("종류", call.get("kind"))):
        if isinstance(value, str) and value.strip():
            rows.append({"label": label, "value": _cut(value, 300)})
    options = [option for option in params.get("options") or []
               if isinstance(option, dict) and isinstance(option.get("optionId"), str)]
    # The block takes three buttons: allow_once, allow_always and reject_once come first.
    rank = {kind: index for index, kind in enumerate(PERMISSION_KINDS)}
    kept = sorted(sorted(range(len(options)), key=lambda i: rank.get(options[i].get("kind"), len(rank)))[:3])
    actions, answers, used = [], {}, set()
    for number, index in enumerate(kept):
        option = options[index]
        kind = option.get("kind") if option.get("kind") in PERMISSION_LABELS else None
        action = kind if kind and kind not in used else "opt_%d" % number
        used.add(action)
        label = PERMISSION_LABELS[kind] if kind else (_cut(option.get("name"), 30) or "선택 %d" % (number + 1))
        style = "primary" if kind == "allow_once" else "danger" if kind and kind.startswith("reject") else "default"
        actions.append({"id": action, "label": label, "style": style})
        answers[action] = {"optionId": option["optionId"], "kind": kind or "", "label": label}
    title = _cut(call.get("title"), 150) or "도구 실행 승인"
    names = [_cut(option.get("name"), 200) for option in (options[i] for i in kept) if option.get("name")]
    block = {"id": "p", "type": "approval", "v": 1, "title": title, "rows": rows, "status": "pending",
             "actions": actions,
             "fallback": title + " — 승인이 필요합니다." + "".join("\n%s: %s" % (r["label"], r["value"]) for r in rows)}
    if names:
        block["summary"] = _cut("에이전트 선택지: " + " / ".join(names), 1200)
    return [block], {"kind": "permission", "answers": answers}


def _question_options(prop):
    if prop.get("type") == "array":
        items = prop.get("items") if isinstance(prop.get("items"), dict) else {}
        choices = items.get("anyOf") or items.get("oneOf")
    else:
        choices = prop.get("oneOf")
    if not isinstance(choices, list):
        return None
    options, values, other = [], {}, None
    for choice in choices:
        if not isinstance(choice, dict) or "const" not in choice:
            return None
        option_id = str(choice["const"])
        if option_id in values:
            return None
        values[option_id] = choice["const"]
        option = {"id": option_id, "label": _cut(choice.get("title"), 75) or _cut(option_id, 75)}
        if _cut(choice.get("description"), 150):
            option["effect"] = _cut(choice["description"], 150)
        options.append(option)
        codex = (choice.get("_meta") or {}).get("codex") if isinstance(choice.get("_meta"), dict) else None
        if isinstance(codex, dict) and codex.get("isOther"):
            other = option_id
    return (options, values, other) if len(options) >= 2 else None


def _questions(properties):
    """question_N 모양이면 [(N, 질문 property 이름, 직접 입력 property 이름 | None)], 아니면 None."""
    questions = {name: int(QUESTION.match(name).group(1)) for name in properties if QUESTION.match(name)}
    if not questions:
        return None
    custom = {}
    for name, prop in properties.items():
        if name in questions:
            continue
        codex = ((prop.get("_meta") or {}).get("codex") if isinstance(prop.get("_meta"), dict) else None) or {}
        owner = codex.get("questionId") if codex.get("role") == "user_note" else None
        if owner is None:
            owner = next((q for q in questions if name in (q + "_custom", q + "_note")), None)
        if owner not in questions or owner in custom or prop.get("type", "string") != "string":
            return None
        custom[owner] = name
    return sorted(((number, name, custom.get(name)) for name, number in questions.items()))


def elicitation_request(params):
    """elicitation/create(form) → (블록 목록, plan). 질문 모양이면 choice 블록들, 그 밖은 form 블록 하나.
    나타낼 수 있는 칸이 없으면 블록 목록이 비어 있다(호출한 쪽이 decline으로 답한다)."""
    schema = params.get("requestedSchema") if isinstance(params.get("requestedSchema"), dict) else {}
    properties = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    properties = {name: prop for name, prop in properties.items() if isinstance(name, str) and isinstance(prop, dict)}
    message = _cut(params.get("message"), 2000)
    questions = _questions(properties)
    blocks, plan = [], {"kind": "question", "questions": []}
    for number, name, custom in questions or []:
        prop = properties[name]
        found = _question_options(prop)
        if found is None:
            blocks = []
            break
        options, values, other = found
        description, header = _cut(prop.get("description"), 300), _cut(prop.get("title"), 150)
        question = description or header or message or "질문"
        block = {"id": "q%d" % number, "type": "choice", "v": 1, "question": _cut(question, 300),
                 "options": options, "status": "open",
                 "fallback": question + "\n" + "\n".join("- " + option["label"] for option in options)}
        if description and header:
            block["title"] = header
        if prop.get("type") == "array":
            block["multiple"] = True
        if custom:
            block["free_text"] = True
        blocks.append(block)
        plan["questions"].append({"block": block["id"], "property": name, "multiple": prop.get("type") == "array",
                                  "custom": custom, "values": values, "other": other})
    if blocks:
        return blocks, plan
    return _form(properties, schema, message)


def _form(properties, schema, message):
    required = set(schema.get("required") or []) if isinstance(schema.get("required"), list) else set()
    fields, mapping = [], {}
    for name, prop in properties.items():
        if len(fields) == 12:
            break
        field_id = "f%d" % (len(fields) + 1)
        kind, values = prop.get("type"), None
        choices = prop.get("enum") if isinstance(prop.get("enum"), list) else (
            [c.get("const") for c in prop["oneOf"] if isinstance(c, dict)] if isinstance(prop.get("oneOf"), list) else None)
        field = {"id": field_id, "label": _cut(prop.get("title"), 60) or _cut(name, 60), "kind": "text"}
        if choices:
            titles = [c.get("title") for c in prop["oneOf"]] if isinstance(prop.get("oneOf"), list) else []
            values = {"o%d" % i: value for i, value in enumerate(choices)}
            field.update(kind="select", options=[{"id": "o%d" % i, "label": _cut(titles[i] if i < len(titles) else None, 75)
                                                  or _cut(str(value), 75)} for i, value in enumerate(choices)])
        elif kind == "string":
            if isinstance(prop.get("minLength"), int):
                field["min_length"] = prop["minLength"]
            if isinstance(prop.get("maxLength"), int):
                field["max_length"] = prop["maxLength"]
        elif kind in ("number", "integer"):
            field["kind"] = "number"
            for key, target in (("minimum", "min"), ("maximum", "max")):
                if isinstance(prop.get(key), (int, float)) and not isinstance(prop.get(key), bool):
                    field[target] = prop[key]
        elif kind == "boolean":
            field["kind"] = "checkbox"
        else:
            continue
        if name in required:
            field["required"] = True
        if _cut(prop.get("description"), 120):
            field["hint"] = _cut(prop["description"], 120)
        fields.append(field)
        mapping[field_id] = {"property": name, "type": kind, "values": values}
    if not fields:
        return [], {"kind": "form", "fields": {}}
    block = {"id": "f", "type": "form", "v": 1, "fields": fields, "status": "open",
             "fallback": message or "입력이 필요합니다."}
    if message:
        block["title"] = _cut(message, 150)
    return [block], {"kind": "form", "fields": mapping}


def answer(block, plan, action, values):
    """블록 하나의 조작을 복사본에 적용해 (새 블록, 기록 글)을 돌려준다. 받을 수 없으면 ValueError(코드)."""
    if block.get("status") not in OPEN:
        raise ValueError("BLOCK_CLOSED")
    updated = copy.deepcopy(block)
    if block["type"] != "approval":
        return updated, agent_blocks_validate.apply_action(updated, action, values)
    chosen = plan["answers"].get(action)
    if chosen is None:
        raise ValueError("ACTION_INVALID")
    updated["status"] = "rejected" if chosen["kind"].startswith("reject") else "approved"
    updated["result"] = chosen["label"]
    return updated, "[%s] %s" % (chosen["label"], block["title"])


def answered(blocks):
    return all(block.get("status") not in OPEN for block in blocks)


def result(plan, blocks, action=None):
    """모든 블록이 답해진 요청의 JSON-RPC 결과. 승인은 마지막에 누른 버튼(action)으로 정한다."""
    if plan["kind"] == "permission":
        return {"outcome": {"outcome": "selected", "optionId": plan["answers"][action]["optionId"]}}
    by_id = {block["id"]: block for block in blocks}
    content = {}
    if plan["kind"] == "question":
        for question in plan["questions"]:
            block = by_id[question["block"]]
            picked = [question["values"][option] for option in block.get("selected") or []]
            text = block.get("text") or ""
            if question["multiple"]:
                content[question["property"]] = picked
            elif picked:
                content[question["property"]] = picked[0]
            elif text and question["other"] is not None:
                content[question["property"]] = question["values"][question["other"]]
            if text and question["custom"]:
                content[question["custom"]] = text
        return {"action": "accept", "content": content}
    submitted = by_id["f"].get("values") or {}
    for field_id, field in plan["fields"].items():
        value = submitted.get(field_id)
        if value is None or value == "":
            continue
        if field["values"] is not None:
            value = field["values"][value]
        elif field["type"] == "integer" and isinstance(value, float) and value.is_integer():
            value = int(value)
        content[field["property"]] = value
    return {"action": "accept", "content": content}


def cancelled(plan):
    """취소된 요청에 보낼 결과."""
    if plan["kind"] == "permission":
        return {"outcome": {"outcome": "cancelled"}}
    return {"action": "cancel"}


def expire(blocks):
    """열린 블록을 expired로 바꾼 복사본."""
    return [dict(block, status="expired") if block.get("status") in OPEN else block for block in blocks]
