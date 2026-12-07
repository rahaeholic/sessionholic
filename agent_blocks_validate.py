"""에이전트 공통 블록 v1 검증기(의존성 없음). 각 저장소가 schema.json과 함께 복사해 쓴다.

출처: agent-ui-blocks 규격 v1(원본 기준 8dbcfb8). 하던일 복사본에 choice 직접 입력 규격을 먼저 반영했다.
스키마는 같은 폴더의 agent-ui-blocks.schema.json이다. 하던일 중계(holicii_bridge.py)는 validate()만 쓴다.

validate(blocks, schema) -> 오류 문자열 목록(비면 통과). schema.json이 쓰는 키워드만 다룬다:
type, const, enum, required, additionalProperties:false, properties, items, min/maxItems, min/maxLength, pattern, $ref, oneOf(블록 type으로 고름).
"""
from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Optional
import unicodedata

_HERE = Path(__file__).resolve().parent
# 원본 폴더에서는 schema.json, 각 저장소에 복사했을 때는 그 저장소가 둔 이름을 찾는다.
SCHEMA_PATH = next((path for path in (_HERE / "schema.json", _HERE / "agent-ui-blocks.schema.json",
                                      _HERE.parent.parent / "manifest/agent-ui-blocks.schema.json") if path.is_file()),
                   _HERE / "schema.json")
_TYPES = {"string": str, "integer": int, "number": (int, float), "boolean": bool, "object": dict, "array": list}


def load(path: Path = SCHEMA_PATH) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _check(value, rule: dict, schema: dict, where: str, errors: list[str]) -> None:
    if "$ref" in rule:
        rule = schema["$defs"][rule["$ref"].rsplit("/", 1)[1]]
    if "oneOf" in rule:  # 블록 묶음: type으로 고른다
        kind = value.get("type") if isinstance(value, dict) else None
        names = [ref["$ref"].rsplit("/", 1)[1] for ref in rule["oneOf"]]
        if kind not in names:
            errors.append(f"{where}: 알 수 없는 type {kind!r}")
            return
        return _check(value, schema["$defs"][kind], schema, where, errors)
    if "const" in rule and (value != rule["const"] or type(value) is not type(rule["const"])):
        errors.append(f"{where}: {rule['const']!r}이어야 함")
    if "enum" in rule and value not in rule["enum"]:
        errors.append(f"{where}: {value!r}은 허용 값이 아님")
    kind = rule.get("type")
    if kind:
        expected = _TYPES[kind]
        if not isinstance(value, expected) or (kind in ("integer", "number") and isinstance(value, bool)):
            errors.append(f"{where}: {kind}이어야 함")
            return
    if isinstance(value, str):
        if len(value) < rule.get("minLength", 0) or len(value) > rule.get("maxLength", 10 ** 9):
            errors.append(f"{where}: 길이 {len(value)}가 범위를 벗어남")
        if "pattern" in rule and not re.search(rule["pattern"], value):
            errors.append(f"{where}: 형식이 맞지 않음")
    if isinstance(value, list):
        if len(value) < rule.get("minItems", 0) or len(value) > rule.get("maxItems", 10 ** 9):
            errors.append(f"{where}: 항목 {len(value)}개가 범위를 벗어남")
        if "items" in rule:
            for index, item in enumerate(value):
                _check(item, rule["items"], schema, f"{where}[{index}]", errors)
    if isinstance(value, dict) and "properties" in rule:
        for key in rule.get("required", []):
            if key not in value:
                errors.append(f"{where}: {key} 없음")
        for key, item in value.items():
            if key in rule["properties"]:
                _check(item, rule["properties"][key], schema, f"{where}.{key}", errors)
            elif rule.get("additionalProperties") is False:
                errors.append(f"{where}: 모르는 필드 {key}")


def validate(blocks, schema: Optional[dict] = None, *, model_authored: bool = False) -> list[str]:
    """model_authored=True면 서버 전용 블록과 choice의 답변 글을 거절한다."""
    schema = schema or load()
    errors: list[str] = []
    _check(blocks, schema, schema, "blocks", errors)
    if errors:
        return errors
    seen: set[str] = set()

    def walk(items):
        for block in items:
            if block["id"] in seen:
                errors.append(f"id 중복: {block['id']}")
            seen.add(block["id"])
            if model_authored and block["type"] in schema["x-server-only"]:
                errors.append(f"{block['type']} 블록은 서버만 만들 수 있음")
            if model_authored and block["type"] == "choice" and "text" in block:
                errors.append("choice의 text는 서버만 기록할 수 있음")
            for tab in block.get("tabs", []):
                walk(tab["blocks"])
    walk(blocks)
    return errors


# ---- 조작 처리에 쓰는 도우미(서버용) ---------------------------------------------

def assign_ids(blocks: list, prefix: str) -> list:
    """모델이 준 id를 버리고 서버가 대화 안에서 고유한 id를 붙인다(탭 안 블록 포함)."""
    counter = [0]

    def walk(items):
        for block in items:
            counter[0] += 1
            block["id"] = f"{prefix}b{counter[0]}"
            for tab in block.get("tabs", []):
                walk(tab["blocks"])
    walk(blocks)
    return blocks


def find(blocks: list, block_id: str) -> Optional[dict]:
    for block in blocks or []:
        if block.get("id") == block_id:
            return block
        for tab in block.get("tabs", []):
            found = find(tab.get("blocks"), block_id)
            if found:
                return found
    return None


def _num(value) -> str:
    return f"{int(value):,}" if float(value).is_integer() else f"{value:,}"


def form_errors(block: dict, values) -> dict[str, str]:
    """form 블록의 검증 규칙으로 값을 다시 검사한다. {필드 id: 오류 문구}. 비면 통과."""
    values = values if isinstance(values, dict) else {}
    errors: dict[str, str] = {}
    known = {field["id"] for field in block["fields"]}
    for key in values:
        if key not in known:
            errors[key] = "모르는 입력 칸입니다."
    for field in block["fields"]:
        key, kind, value = field["id"], field["kind"], values.get(field["id"])
        empty = value is None or value == "" or (kind == "checkbox" and value is False)
        if empty:
            if field.get("required"):
                errors[key] = "꼭 입력해 주세요."
            continue
        if kind in ("number", "slider"):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                errors[key] = "숫자로 입력해 주세요."
            elif "min" in field and value < field["min"]:
                errors[key] = f"{_num(field['min'])} 이상으로 입력해 주세요."
            elif "max" in field and value > field["max"]:
                errors[key] = f"{_num(field['max'])} 이하로 입력해 주세요."
        elif kind == "checkbox":
            if not isinstance(value, bool):
                errors[key] = "선택 여부를 확인해 주세요."
        elif not isinstance(value, str) or len(value) > 4000:
            errors[key] = "입력 값을 확인해 주세요."
        elif kind == "select":
            if value not in {option["id"] for option in field.get("options", [])}:
                errors[key] = "목록에서 골라 주세요."
        elif kind == "date" and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            errors[key] = "날짜를 확인해 주세요."
        elif kind == "time" and not re.fullmatch(r"\d{2}:\d{2}", value):
            errors[key] = "시각을 확인해 주세요."
        elif kind == "datetime" and not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", value):
            errors[key] = "날짜와 시각을 확인해 주세요."
        elif kind in ("text", "longtext"):
            if len(value) < field.get("min_length", 0):
                errors[key] = f"{field['min_length']}자 이상 입력해 주세요."
            elif len(value) > field.get("max_length", 4000):
                errors[key] = f"{field['max_length']}자 이하로 입력해 주세요."
            elif field.get("pattern") and not re.fullmatch(field["pattern"], value):
                errors[key] = "형식을 확인해 주세요."
    return errors


def apply_action(block: dict, action: str, values) -> str:
    """모델이 만든 블록의 조작을 블록에 반영하고, 에이전트에게 넘길 글을 돌려준다. 받을 수 없으면 ValueError(코드).
    승인·초안·진행 중지는 여기서 다루지 않는다(서버 전용 경로)."""
    kind, values = block["type"], values if isinstance(values, dict) else {}
    if kind == "choice" and action == "submit":
        if block["status"] != "open":
            raise ValueError("BLOCK_CLOSED")
        picked = values.get("selected")
        labels = {option["id"]: option["label"] for option in block["options"]}
        if not isinstance(picked, list) or any(not isinstance(item, str) or item not in labels for item in picked) \
                or len(set(picked)) != len(picked):
            raise ValueError("VALUES_INVALID")
        text = ""
        if "text" in values:
            raw = values["text"]
            if block.get("free_text") is not True or not isinstance(raw, str) \
                    or any(unicodedata.category(char) in ("Cc", "Cs", "Zl", "Zp") for char in raw):
                raise ValueError("VALUES_INVALID")
            text = raw.strip()
            if not 1 <= len(text) <= 500:
                raise ValueError("VALUES_INVALID")
        low, high = (block.get("min", 1), block.get("max", len(labels))) if block.get("multiple") else (1, 1)
        if len(picked) > high or (not text and len(picked) < max(1, low)):
            raise ValueError("VALUES_INVALID")
        answer = ", ".join(labels[item] for item in picked)
        block.update(status="answered", selected=picked)
        if text:
            block["text"] = text
            answer = f"{answer} · 직접 입력: {text}" if answer else f"직접 입력: {text}"
        return f"[선택] {block['question']} → {answer}"
    if kind == "form" and action == "submit":
        if block["status"] != "open":
            raise ValueError("BLOCK_CLOSED")
        if form_errors(block, values):
            raise ValueError("VALUES_INVALID")
        block.update(status="submitted", values=values)
        parts = []
        for field in block["fields"]:
            value = values.get(field["id"])
            if value is None or value == "":
                continue
            if field["kind"] == "select":
                value = next(option["label"] for option in field["options"] if option["id"] == value)
            elif field["kind"] == "checkbox":
                value = "예" if value else "아니오"
            parts.append(f"{field['label']}: {value}{field.get('unit', '') if field['kind'] in ('number', 'slider') else ''}")
        return f"[입력] {block.get('title') or '입력'} → " + ", ".join(parts)
    if kind in ("list", "table"):
        rows = block["items"] if kind == "list" else block["rows"]
        index = values.get("row") if kind == "table" else next((i for i, item in enumerate(rows) if item["id"] == values.get("item")), None)
        offered = block.get("row_actions", []) if kind == "table" else (rows[index].get("actions", []) if isinstance(index, int) else [])
        label = next((item["label"] for item in offered if item["id"] == action), None)
        if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < len(rows) or label is None:
            raise ValueError("VALUES_INVALID")
        target = rows[index]["title"] if kind == "list" else ", ".join(str(rows[index].get(column["key"], "")) for column in block["columns"][:3])
        return f"[{label}] {target}"
    if kind == "tasks" and action == "toggle":
        item = next((item for item in block["items"] if item["id"] == values.get("item")), None)
        if item is None or not isinstance(values.get("done"), bool):
            raise ValueError("VALUES_INVALID")
        item["done"] = values["done"]
        return f"[할 일 {'완료' if item['done'] else '다시 열기'}] {item['title']}"
    raise ValueError("ACTION_INVALID")


MODEL_BLOCKS = 8          # 한 답에 모델이 실을 수 있는 블록 수(탭 안 포함)
MODEL_BLOCKS_CHARS = 60000
_RISKY_PATTERN = re.compile(r"\([^()]*[*+}][^()]*\)\s*[*+{]")  # (a+)+ 같은 겹친 반복: 검사 시간이 폭증한다


def walk(blocks: list):
    for block in blocks or []:
        yield block
        for tab in block.get("tabs", []) if isinstance(block, dict) else []:
            yield from walk(tab.get("blocks"))


def with_free_text(blocks: list) -> list:
    """직접 입력을 지원하는 서버에서 새 choice의 기본값을 켠다(탭 안 포함)."""
    for block in walk(blocks):
        if block["type"] == "choice" and block.get("x_instant") is not True:
            block.setdefault("free_text", True)
    return blocks


def model_blocks_errors(blocks, schema: Optional[dict] = None) -> list[str]:
    """모델이 만든 블록 묶음을 받아도 되는지. 통과하면 빈 목록."""
    if not isinstance(blocks, list) or not blocks:
        return ["blocks는 비어 있지 않은 목록이어야 함"]
    schema = schema or load()
    errors = validate(blocks, schema, model_authored=True)
    if errors:
        return errors
    every = list(walk(blocks))
    if len(every) > MODEL_BLOCKS:
        errors.append(f"블록은 {MODEL_BLOCKS}개까지")
    if len(json.dumps(blocks, ensure_ascii=False)) > MODEL_BLOCKS_CHARS:
        errors.append("블록 전체가 너무 큼")
    for block in every:
        kind = block["type"]
        if kind in schema["x-server-only"]:
            errors.append(f"{kind} 블록은 서버만 만들 수 있음")
        if kind == "choice" and (block["status"] != "open" or len({o["id"] for o in block["options"]}) != len(block["options"])):
            errors.append("choice는 status=open, 선택지 id는 서로 달라야 함")
        if kind == "form":
            if block["status"] != "open" or len({f["id"] for f in block["fields"]}) != len(block["fields"]):
                errors.append("form은 status=open, 입력 칸 id는 서로 달라야 함")
            for field in block["fields"]:
                pattern = field.get("pattern")
                if pattern is None:
                    continue
                try:
                    re.compile(pattern)
                    risky = len(pattern) > 200 or _RISKY_PATTERN.search(pattern)
                except re.error:
                    risky = True
                if risky:
                    errors.append(f"form 입력 칸 {field['id']}의 pattern을 쓸 수 없음(200자 이하, 겹친 반복 금지)")
                if field["kind"] == "select" and not field.get("options"):
                    errors.append(f"form 입력 칸 {field['id']}에 options가 필요함")
        if kind in ("list", "tasks") and len({i["id"] for i in block["items"]}) != len(block["items"]):
            errors.append(f"{kind} 항목 id는 서로 달라야 함")
    return errors


def prepare_model_blocks(blocks: list, prefix: str, clean=lambda text: text) -> list:
    """검사를 통과한 모델 블록을 저장용으로 다듬는다: 모든 글에 clean(비밀값 가림 등)을 적용하고, 서버가 처리할 수 없는
    중지 버튼을 끄고, choice 직접 입력 기본값을 적용하고, id를 서버가 다시 붙인다."""
    def scrub(value):
        if isinstance(value, str):
            return clean(value)
        if isinstance(value, list):
            return [scrub(item) for item in value]
        if isinstance(value, dict):
            return {key: (item if key in ("id", "type", "kind", "key", "pattern", "url", "status", "format", "align", "style")
                          else scrub(item)) for key, item in value.items()}
        return value
    blocks = scrub(blocks)
    for block in walk(blocks):
        if block["type"] == "progress":
            block["can_stop"] = False
    return assign_ids(with_free_text(blocks), prefix)


if __name__ == "__main__":
    import sys
    failed = 0
    for name in sys.argv[1:]:
        found = validate(json.loads(Path(name).read_text(encoding="utf-8")))
        print(("실패 " if found else "통과 ") + name, *found[:5], sep="\n  " if found else "")
        failed += bool(found)
    sys.exit(1 if failed else 0)
