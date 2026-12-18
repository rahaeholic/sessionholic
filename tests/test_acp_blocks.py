import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import acp_blocks  # noqa: E402
import agent_blocks_validate  # noqa: E402

CLAUDE_PERMISSION = {
    "sessionId": "s",
    "toolCall": {"toolCallId": "t1", "title": "`ls -la`", "kind": "execute",
                 "rawInput": {"command": "ls -la", "description": "List files"}, "locations": [{"path": "/work/a"}]},
    "options": [{"optionId": "allow-once", "name": "Yes", "kind": "allow_once"},
                {"optionId": "allow-with-updates", "name": "Yes, and allow access to ls commands", "kind": "allow_always"},
                {"optionId": "reject", "name": "No", "kind": "reject_once"}],
}
CODEX_PERMISSION = {
    "sessionId": "s",
    "toolCall": {"toolCallId": "c1", "title": "Run pwd", "kind": "execute", "rawInput": {"command": ["pwd"], "cwd": "/work"}},
    "options": [{"optionId": "allow_once", "name": "Yes, proceed", "kind": "allow_once"},
                {"optionId": "accept_execpolicy_amendment", "name": "Yes, and don't ask again for commands that start with pwd",
                 "kind": "allow_always"},
                {"optionId": "cancel", "name": "No, and tell Codex what to do differently", "kind": "reject_once"}],
}
CLAUDE_QUESTIONS = {
    "mode": "form", "sessionId": "s", "toolCallId": "t2", "message": "Please answer the following questions.",
    "requestedSchema": {"type": "object", "properties": {
        "question_0": {"type": "string", "title": "색상", "description": "선호하는 색상은 무엇인가요?",
                       "oneOf": [{"const": "Red", "title": "Red", "description": "빨강"},
                                 {"const": "Blue", "title": "Blue", "description": "파랑"}]},
        "question_0_custom": {"type": "string", "title": "Other", "description": "직접 입력"},
        "question_1": {"type": "array", "title": "과일", "description": "좋아하는 과일을 모두 고르세요",
                       "items": {"anyOf": [{"const": "Apple", "title": "Apple"}, {"const": "Pear", "title": "Pear"},
                                           {"const": "Fig", "title": "Fig"}]}},
        "question_1_custom": {"type": "string", "title": "Other"},
    }},
}
CODEX_QUESTION = {
    "mode": "form", "sessionId": "s", "message": "Which color? (+1 more)",
    "requestedSchema": {"type": "object", "description": "Codex keeps working while you answer", "properties": {
        "question_0": {"title": "Which color?", "type": "string",
                       "oneOf": [{"const": "Red", "title": "Red"}, {"const": "None of the above", "title": "None of the above",
                                                                     "_meta": {"codex": {"isOther": True}}}]},
        "question_0_note": {"type": "string", "title": "Additional answer or note",
                            "_meta": {"codex": {"questionId": "question_0", "role": "user_note"}}},
    }},
    "_meta": {"codex": {"delivery": "async"}},
}
GENERIC_FORM = {
    "mode": "form", "message": "배포 설정을 입력해 주세요",
    "requestedSchema": {"type": "object", "required": ["name"], "properties": {
        "name": {"type": "string", "title": "이름", "maxLength": 20},
        "count": {"type": "integer", "title": "개수", "minimum": 1},
        "confirm": {"type": "boolean", "title": "확인"},
        "region": {"type": "string", "enum": ["kr", "jp"]},
        "tags": {"type": "array"},
    }},
}


class PermissionTest(unittest.TestCase):
    def test_claude_and_codex_permissions_become_valid_approval_blocks(self):
        for params in (CLAUDE_PERMISSION, CODEX_PERMISSION):
            blocks, plan = acp_blocks.permission_request(params)
            self.assertEqual(agent_blocks_validate.validate(blocks), [])
            self.assertEqual([a["id"] for a in blocks[0]["actions"]], ["allow_once", "allow_always", "reject_once"])
            self.assertEqual([a["label"] for a in blocks[0]["actions"]], ["허용", "항상 허용", "거부"])
            self.assertIn("에이전트 선택지", blocks[0]["summary"])
        blocks, _ = acp_blocks.permission_request(CODEX_PERMISSION)
        self.assertIn({"label": "명령", "value": "pwd"}, blocks[0]["rows"])
        self.assertIn({"label": "경로", "value": "/work"}, blocks[0]["rows"])

    def test_answer_selects_the_original_option_id(self):
        blocks, plan = acp_blocks.permission_request(CLAUDE_PERMISSION)
        block, _ = acp_blocks.answer(blocks[0], plan, "allow_always", {})
        self.assertEqual(block["status"], "approved")
        self.assertEqual(agent_blocks_validate.validate([block]), [])
        self.assertEqual(acp_blocks.result(plan, [block], "allow_always"),
                         {"outcome": {"outcome": "selected", "optionId": "allow-with-updates"}})
        rejected, _ = acp_blocks.answer(blocks[0], plan, "reject_once", {})
        self.assertEqual(rejected["status"], "rejected")
        with self.assertRaisesRegex(ValueError, "BLOCK_CLOSED"):
            acp_blocks.answer(block, plan, "reject_once", {})
        with self.assertRaisesRegex(ValueError, "ACTION_INVALID"):
            acp_blocks.answer(blocks[0], plan, "nope", {})

    def test_four_options_keep_allow_once_allow_always_reject_once_in_their_order(self):
        params = dict(CLAUDE_PERMISSION, options=[
            {"optionId": "never", "name": "Never", "kind": "reject_always"},
            {"optionId": "a", "name": "Yes", "kind": "allow_once"},
            {"optionId": "b", "name": "No", "kind": "reject_once"},
            {"optionId": "c", "name": "Always", "kind": "allow_always"}])
        blocks, plan = acp_blocks.permission_request(params)
        self.assertEqual(agent_blocks_validate.validate(blocks), [])
        self.assertEqual([a["id"] for a in blocks[0]["actions"]], ["allow_once", "reject_once", "allow_always"])
        self.assertNotIn("never", [answer["optionId"] for answer in plan["answers"].values()])

    def test_cancelled_and_expired(self):
        blocks, plan = acp_blocks.permission_request(CLAUDE_PERMISSION)
        self.assertEqual(acp_blocks.cancelled(plan), {"outcome": {"outcome": "cancelled"}})
        expired = acp_blocks.expire(blocks)
        self.assertEqual(expired[0]["status"], "expired")
        self.assertEqual(agent_blocks_validate.validate(expired), [])


class QuestionTest(unittest.TestCase):
    def test_claude_questions_single_multiple_and_custom(self):
        blocks, plan = acp_blocks.elicitation_request(CLAUDE_QUESTIONS)
        self.assertEqual(agent_blocks_validate.validate(blocks), [])
        self.assertEqual(plan["kind"], "question")
        first, second = blocks
        self.assertEqual((first["id"], first["title"], first["question"]), ("q0", "색상", "선호하는 색상은 무엇인가요?"))
        self.assertTrue(first["free_text"])
        self.assertNotIn("multiple", first)
        self.assertTrue(second["multiple"])
        first, _ = acp_blocks.answer(first, plan, "submit", {"selected": ["Blue"], "text": "남색 계열"})
        second, _ = acp_blocks.answer(second, plan, "submit", {"selected": ["Apple", "Fig"]})
        self.assertEqual(agent_blocks_validate.validate([first, second]), [])
        self.assertTrue(acp_blocks.answered([first, second]))
        self.assertEqual(acp_blocks.result(plan, [first, second]), {"action": "accept", "content": {
            "question_0": "Blue", "question_0_custom": "남색 계열", "question_1": ["Apple", "Fig"]}})

    def test_custom_text_alone_is_sent_without_a_choice(self):
        blocks, plan = acp_blocks.elicitation_request(CLAUDE_QUESTIONS)
        first, _ = acp_blocks.answer(blocks[0], plan, "submit", {"selected": [], "text": "초록"})
        second, _ = acp_blocks.answer(blocks[1], plan, "submit", {"selected": ["Pear"]})
        self.assertEqual(acp_blocks.result(plan, [first, second])["content"],
                         {"question_0_custom": "초록", "question_1": ["Pear"]})

    def test_codex_note_and_other_option(self):
        blocks, plan = acp_blocks.elicitation_request(CODEX_QUESTION)
        self.assertEqual(agent_blocks_validate.validate(blocks), [])
        self.assertEqual(blocks[0]["question"], "Which color?")
        self.assertTrue(blocks[0]["free_text"])
        block, _ = acp_blocks.answer(blocks[0], plan, "submit", {"selected": [], "text": "보라"})
        self.assertEqual(acp_blocks.result(plan, [block])["content"],
                         {"question_0": "None of the above", "question_0_note": "보라"})
        self.assertEqual(acp_blocks.cancelled(plan), {"action": "cancel"})

    def test_invalid_choice_is_refused(self):
        blocks, plan = acp_blocks.elicitation_request(CLAUDE_QUESTIONS)
        with self.assertRaisesRegex(ValueError, "VALUES_INVALID"):
            acp_blocks.answer(blocks[0], plan, "submit", {"selected": ["Green"]})
        with self.assertRaisesRegex(ValueError, "VALUES_INVALID"):
            acp_blocks.answer(blocks[0], plan, "submit", {"selected": ["Red", "Blue"]})

    def test_generic_form(self):
        blocks, plan = acp_blocks.elicitation_request(GENERIC_FORM)
        self.assertEqual(agent_blocks_validate.validate(blocks), [])
        self.assertEqual(plan["kind"], "form")
        fields = {field["label"]: field for field in blocks[0]["fields"]}
        self.assertEqual([fields[name]["kind"] for name in ("이름", "개수", "확인", "region")],
                         ["text", "number", "checkbox", "select"])
        self.assertNotIn("tags", fields)
        block, _ = acp_blocks.answer(blocks[0], plan, "submit",
                                     {fields["이름"]["id"]: "web", fields["개수"]["id"]: 2.0,
                                      fields["region"]["id"]: "o1", fields["확인"]["id"]: True})
        self.assertEqual(acp_blocks.result(plan, [block]), {"action": "accept", "content": {
            "name": "web", "count": 2, "region": "jp", "confirm": True}})
        with self.assertRaisesRegex(ValueError, "VALUES_INVALID"):
            acp_blocks.answer(blocks[0], plan, "submit", {})

    def test_question_with_unknown_extra_property_falls_back_to_a_form(self):
        params = {"mode": "form", "message": "m", "requestedSchema": {"properties": {
            "question_0": {"type": "string", "oneOf": [{"const": "a"}, {"const": "b"}]},
            "comment": {"type": "string"}}}}
        blocks, plan = acp_blocks.elicitation_request(params)
        self.assertEqual(plan["kind"], "form")
        self.assertEqual(agent_blocks_validate.validate(blocks), [])

    def test_nothing_representable_gives_no_blocks(self):
        blocks, _ = acp_blocks.elicitation_request({"requestedSchema": {"properties": {"x": {"type": "object"}}}})
        self.assertEqual(blocks, [])


if __name__ == "__main__":
    unittest.main()
