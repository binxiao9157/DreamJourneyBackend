"""Request-level contract tests for partial-exclusion rules in v8/v6 prompts.

These tests construct actual extraction and support requests via
DeepSeekLiveMemoryOrganizationProxy using generic synthetic transcripts.
They verify prompt versions, request parameters, rule placement, rule clauses,
and stage isolation; they do NOT evaluate live LLM semantic behavior.
"""

import json
import re
import unittest

from app.core.config import Settings
from app.services.deepseek import DeepSeekLiveMemoryOrganizationProxy


def _extract_between(text: str, start_marker: str, end_marker: str) -> str:
    start = text.index(start_marker) + len(start_marker)
    end = text.index(end_marker, start)
    return text[start:end]


class PartialExclusionScopeRequestTests(unittest.TestCase):
    def setUp(self) -> None:
        self.adapter = DeepSeekLiveMemoryOrganizationProxy(Settings())
        self.turns = [
            {"index": 0, "role": "assistant", "text": "可以继续说。"},
            {
                "index": 1,
                "role": "user",
                "text": "我昨天办妥了甲事，不过具体数目不要记。",
            },
            {
                "index": 2,
                "role": "user",
                "text": "我把乙物放进了丙处里的丁盒，具体存放位置别记。",
            },
        ]
        self.memories = [
            {
                "memoryKind": "experience",
                "summary": "我昨天办妥了甲事。",
                "sourceTurnIndices": [1],
            },
            {
                "memoryKind": "experience",
                "summary": "我把乙物收好了。",
                "sourceTurnIndices": [2],
            },
        ]

    def test_versions_and_request_parameters(self) -> None:
        extraction = self.adapter.build_request(turns=self.turns)["json"]
        support = self.adapter.build_support_request(
            turns=self.turns, memories=self.memories
        )["json"]

        self.assertEqual(
            self.adapter.prompt_version,
            "owner-truth-live-memory-organization-v8",
        )
        self.assertEqual(
            self.adapter.support_prompt_version,
            "owner-truth-live-memory-support-v6",
        )
        self.assertEqual((extraction["temperature"], extraction["max_tokens"]), (0.1, 4096))
        self.assertEqual((support["temperature"], support["max_tokens"]), (0, 4096))

    def test_extraction_request_places_general_partial_exclusion_after_5a(self) -> None:
        request = self.adapter.build_request(turns=self.turns)["json"]
        prompt = request["messages"][1]["content"]

        pos_5a = prompt.index("\n5a. ")
        pos_5b = prompt.index("\n5b. ")
        pos_6 = prompt.index("\n6. ")
        self.assertLess(pos_5a, pos_5b)
        self.assertLess(pos_5b, pos_6)

        rule_5b = prompt[pos_5b:pos_6]
        for clause in (
            "局部排除",
            "明确要求不留的属性须全部排除",
            "大类",
            "小类",
            "上位下位",
            "容器",
            "部分数值",
            "模糊说法",
            "不可回带",
            "补写替代值",
            "主文",
            "对象",
            "限定",
            "情绪",
            "附属字段",
            "转述",
            "不包含弃项的自然完整最小事实",
            "动作、对象、人物和已完成",
            "地点不留的收存动作可用不带方向和位置的等义动词概括",
            "禁止留下“收进了”一类悬空谓语",
        ):
            self.assertIn(clause, rule_5b)

        for support_only in (
            "turnAssessments",
            "memoryAssessments",
            "omittedFactBearingTurnIndices",
            "supported",
            "unsupported",
            "superseded",
        ):
            self.assertNotIn(support_only, rule_5b)

        for placeholder in ("甲事", "乙物", "丙处", "丁盒"):
            self.assertNotIn(placeholder, rule_5b)
        self.assertIsNone(re.search(r"\d{2,}", rule_5b))

        serialized_turns = _extract_between(
            prompt, "【结构化对话】\n", "\n\n【不可变证据片段】"
        )
        serialized_evidence = _extract_between(
            prompt, "【不可变证据片段】\n", "\n\n只输出以下严格 JSON："
        )
        parsed_turns = json.loads(serialized_turns)
        parsed_evidence = json.loads(serialized_evidence)
        self.assertEqual(
            [(t["index"], t["role"], t["text"]) for t in parsed_turns],
            [(t["index"], t["role"], t["text"]) for t in self.turns],
        )
        user_turns = [t for t in self.turns if t["role"] == "user"]
        assistant_texts = {t["text"] for t in self.turns if t["role"] == "assistant"}
        self.assertEqual(
            [item["turnIndex"] for item in parsed_evidence],
            [t["index"] for t in user_turns],
        )
        for item in parsed_evidence:
            self.assertTrue(item["evidenceId"])
            self.assertNotIn(item["text"], assistant_texts)

    def test_support_request_places_general_partial_exclusion_after_7a(self) -> None:
        request = self.adapter.build_support_request(
            turns=self.turns, memories=self.memories
        )["json"]
        prompt = request["messages"][1]["content"]

        pos_7a = prompt.index("\n7a. ")
        pos_7b = prompt.index("\n7b. ")
        pos_8 = prompt.index("\n8. ")
        self.assertLess(pos_7a, pos_7b)
        self.assertLess(pos_7b, pos_8)

        rule_7b = prompt[pos_7b:pos_8]
        for clause in (
            "局部排除",
            "支持单独判断",
            "不可凭尚有一部分真实而放行",
            "明确要求不留的属性须全部排除",
            "主文",
            "对象",
            "限定",
            "情绪",
            "附属字段",
            "转述",
            "大类",
            "小类",
            "上位下位",
            "容器",
            "部分数值",
            "模糊说法",
            "回带",
            "补写替代值",
            "“收进了”",
            "悬空谓语",
            "unsupported",
            "不包含弃项的自然完整最小事实",
            "动作、对象、人物和已完成",
            "地点不留的收存动作可用不带方向和位置的等义动词概括",
            "方可支持",
            "无 supported 草案覆盖时按规则7a报漏",
            "不计弃项本身",
            "分页按规则9",
        ):
            self.assertIn(clause, rule_7b)

        for org_only in ("【不可变证据片段】", '"memories": ['):
            self.assertNotIn(org_only, prompt)

        for placeholder in ("甲事", "乙物", "丙处", "丁盒"):
            self.assertNotIn(placeholder, rule_7b)
        self.assertIsNone(re.search(r"\d{2,}", rule_7b))

        serialized_turns = _extract_between(
            prompt, "【整场对话】\n", "\n\n【待复核草案，memoryIndex 按数组下标】"
        )
        serialized_memories = _extract_between(
            prompt, "【待复核草案，memoryIndex 按数组下标】\n", "\n\n输出严格 JSON："
        )
        self.assertEqual(
            [(t["index"], t["role"], t["text"]) for t in json.loads(serialized_turns)],
            [(t["index"], t["role"], t["text"]) for t in self.turns],
        )
        self.assertEqual(json.loads(serialized_memories), self.memories)

    def test_support_request_empty_and_paginated_keep_7b(self) -> None:
        empty_prompt = self.adapter.build_support_request(
            turns=self.turns, memories=[]
        )["json"]["messages"][1]["content"]
        self.assertIn("1c. 草案为空不代表没有事实", empty_prompt)
        self.assertNotIn("9. 本次是分页复核", empty_prompt)
        self.assertLess(empty_prompt.index("\n7a. "), empty_prompt.index("\n7b. "))
        self.assertLess(empty_prompt.index("\n7b. "), empty_prompt.index("\n8. "))

        paginated = [{**self.memories[0], "_atomIds": ["atom-1"]}]
        paginated_prompt = self.adapter.build_support_request(
            turns=self.turns, memories=paginated
        )["json"]["messages"][1]["content"]
        self.assertIn("9. 本次是分页复核", paginated_prompt)
        self.assertIn('"responsibilityAtomIds":["atom-1"]', paginated_prompt)
        self.assertLess(
            paginated_prompt.index("\n7a. "), paginated_prompt.index("\n7b. ")
        )
        self.assertLess(
            paginated_prompt.index("\n7b. "), paginated_prompt.index("\n8. ")
        )

    def test_existing_surrounding_rules_preserved(self) -> None:
        extraction_prompt = self.adapter.build_request(turns=self.turns)["json"][
            "messages"
        ][1]["content"]
        support_prompt = self.adapter.build_support_request(
            turns=self.turns, memories=self.memories
        )["json"]["messages"][1]["content"]

        for marker in ("5. ", "5a. ", "6. "):
            self.assertIn(marker, extraction_prompt)
        for marker in ("7. ", "7a. ", "8. "):
            self.assertIn(marker, support_prompt)
        self.assertIn("明确要求不留", extraction_prompt)
        self.assertIn("也不要计作遗漏", support_prompt)
        self.assertIn("意外漏项报漏", support_prompt)


if __name__ == "__main__":
    unittest.main()
