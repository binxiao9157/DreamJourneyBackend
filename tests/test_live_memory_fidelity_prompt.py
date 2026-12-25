"""Structural contract tests for DeepSeekLiveMemoryOrganizationProxy prompts.

These tests verify prompt versions, role separation, immutable evidence catalog
projection, schema/protocol constraints, and compact v8/v6 rule clauses using
synthetic transcripts. They do NOT verify LLM semantic extraction/review quality.

Note: Request-envelope construction methods (e.g. prepared HTTP/JSON payload
builders) and their parameter names/signatures are not present in prompts.txt,
so this module tests build_prompt and build_support_prompt directly along with
Settings() instantiation.
"""

import json
import unittest

from app.core.config import Settings
from app.services.deepseek import DeepSeekLiveMemoryOrganizationProxy


def _extract_between(text: str, start_marker: str, end_marker: str) -> str:
    start = text.index(start_marker) + len(start_marker)
    end = text.index(end_marker, start)
    return text[start:end]


class TestDeepSeekLiveMemoryPrompts(unittest.TestCase):
    def setUp(self) -> None:
        self.proxy_cls = DeepSeekLiveMemoryOrganizationProxy
        self.turns = [
            {"index": 0, "role": "assistant", "text": "有什么想记录的吗？"},
            {"index": 1, "role": "user", "text": "我昨天借了甲一本书，不过编号别记。"},
            {"index": 2, "role": "assistant", "text": "还有补充吗？"},
            {
                "index": 3,
                "role": "user",
                "text": "我说错了，是乙借的，我只是帮忙送去，差点没赶上但最后送到了。",
            },
            {
                "index": 4,
                "role": "user",
                "text": "同事说他有些着急，我一边觉得安稳，一边又有点担心。",
            },
        ]
        self.drafts = [
            {
                "memoryKind": "experience",
                "summary": "昨天乙借了书，我负责送去，最后送到了。",
                "sourceTurnIndices": [1, 3],
                "factType": "event",
                "dimensions": ["lifeEvents"],
                "predicate": "occurred",
                "object": None,
                "qualifiers": {
                    "polarity": "positive",
                    "strengthExpression": None,
                    "superlativeAsserted": False,
                    "currentApplicability": "historical",
                    "validTime": {
                        "start": None,
                        "end": None,
                        "precision": "unknown",
                        "expression": "昨天",
                    },
                    "place": None,
                    "scenario": None,
                },
                "facets": {
                    "people": [],
                    "time": [],
                    "places": [],
                    "relationships": [],
                    "emotions": [],
                    "values": [],
                    "personality": [],
                    "habits": [],
                    "goals": [],
                    "identity": [],
                    "reflections": [],
                    "confidence": 0.9,
                },
            }
        ]

    def test_versions_settings_and_contract_flags(self) -> None:
        settings = Settings()
        self.assertIsInstance(settings, Settings)
        self.assertTrue(self.proxy_cls.supports_prepared_request)
        self.assertEqual(self.proxy_cls.model, "deepseek-v4-flash")
        self.assertEqual(
            self.proxy_cls.prompt_version,
            "owner-truth-live-memory-organization-v8",
        )
        self.assertEqual(
            self.proxy_cls.support_prompt_version,
            "owner-truth-live-memory-support-v6",
        )
        self.assertEqual(
            self.proxy_cls.relation_prompt_version,
            "owner-truth-live-memory-relation-v1",
        )
        self.assertEqual(self.proxy_cls.maximum_memory_count, 8)

    def test_build_prompt_roles_evidence_and_schema(self) -> None:
        prompt = self.proxy_cls.build_prompt(self.turns)

        serialized_turns = _extract_between(
            prompt, "【结构化对话】\n", "\n\n【不可变证据片段】"
        )
        serialized_evidence = _extract_between(
            prompt, "【不可变证据片段】\n", "\n\n只输出以下严格 JSON："
        )
        parsed_turns = json.loads(serialized_turns)
        parsed_evidence = json.loads(serialized_evidence)

        self.assertEqual(parsed_turns, self.turns)
        user_turns = [t for t in self.turns if t["role"] == "user"]
        assistant_texts = {t["text"] for t in self.turns if t["role"] == "assistant"}
        self.assertEqual(
            [item["turnIndex"] for item in parsed_evidence],
            [t["index"] for t in user_turns],
        )
        for item in parsed_evidence:
            self.assertTrue(item["evidenceId"])
            self.assertNotIn(item["text"], assistant_texts)
            self.assertEqual(set(item.keys()), {"evidenceId", "turnIndex", "text"})

        # Template placeholders must cite the first role=user turn (index 1), not assistant index 0.
        self.assertIn('"sourceTurnIndices":[1]', prompt)
        self.assertNotIn('"sourceTurnIndices":[0]', prompt)

        for token in (
            f"最多输出 {self.proxy_cls.maximum_memory_count} 条",
            '{"memories":[]}',
            "evidenceFragmentIds",
            "role=user",
            "role=assistant",
            "ownerStated",
            "inferred",
            "factType",
            "dimensions",
            "predicate",
            "qualifiers",
            "strengthExpression",
            "superlativeAsserted",
            "currentApplicability",
            "validTime",
            "affect",
            "experiencer",
            "emotionExpression",
            "reporter",
            "people/time/places/relationships/emotions/values/personality/habits/goals/identity/reflections",
        ):
            self.assertIn(token, prompt)

    def test_build_prompt_v8_rules_and_stage_independence(self) -> None:
        prompt = self.proxy_cls.build_prompt(self.turns)

        for clause in (
            "生成前先分清“整件不留”和“只不留属性”",
            "明确要求不留",
            "其他独立有据",
            "拒记的具体值不得出现在主文、对象、限定、情绪、附属字段或转述中",
            "仍按规则3保留不可变 evidenceFragmentIds",
            "勿因删值补写新事实或替代值",
            "同轮多件独立有据事实时须逐项提取，勿只保留一部分而漏掉其余项",
            "改口或补充更正后，旧稿不得单独成卡",
            "仅保留最终事实及其依据轮次",
            "行动人（未指明保留原状，不借邻近主语）",
            "想做、差点做、差点没做、最终未做或实际做成",
            "并列的不同体验者、各自情绪、程度词与各自证据须分别保留",
            "不同程度勿共用同一概括限定",
            "避免遗漏及长期状态、动机或爱好推断",
            "每个附属字段逐个核对原话依据",
            "无据留空/null/unknown",
        ):
            self.assertIn(clause, prompt)

        for support_only_token in (
            "turnAssessments",
            "memoryAssessments",
            "omittedFactBearingTurnIndices",
            "supported",
            "unsupported",
            "superseded",
        ):
            self.assertNotIn(support_only_token, prompt)

    def test_build_support_prompt_non_empty_non_paginated(self) -> None:
        prompt = self.proxy_cls.build_support_prompt(self.turns, self.drafts)

        serialized_turns = _extract_between(
            prompt, "【整场对话】\n", "\n\n【待复核草案，memoryIndex 按数组下标】"
        )
        serialized_memories = _extract_between(
            prompt, "【待复核草案，memoryIndex 按数组下标】\n", "\n\n输出严格 JSON："
        )
        self.assertEqual(json.loads(serialized_turns), self.turns)
        self.assertEqual(json.loads(serialized_memories), self.drafts)

        self.assertIn("1c. 先看原话，再看草案", prompt)
        self.assertNotIn("9. 本次是分页复核", prompt)
        self.assertNotIn("responsibilityAtomIds", prompt)
        self.assertNotIn("omittedOwnedAtomIds", prompt)

        for token in (
            "turnAssessments",
            "memoryAssessments",
            "omittedFactBearingTurnIndices",
            "role=user",
            "role=assistant",
            "sourceTurnIndices",
            "supportingTurnIndices",
            "assertion",
            "correction",
            "timeSupplement",
            "query",
            "quotedSpeech",
            "ambiguous",
            "conversationControl",
            "supported",
            "unsupported",
            "superseded",
            "uncertain",
        ):
            self.assertIn(token, prompt)

    def test_build_support_prompt_v6_rules_and_stage_independence(self) -> None:
        prompt = self.proxy_cls.build_support_prompt(self.turns, self.drafts)

        for clause in (
            "逐项独立核对原话各命题，不沿用草案自报",
            "先分清“整件不留”与“只不留属性”",
            "明确要求不留",
            "前者出现草案判 unsupported 且不报漏",
            "也不要计作遗漏",
            "含拒记具体值的草案判 unsupported（不计拒记值本身为遗漏）",
            "已去净拒记值且无补写新事实的其余有据草案照常核证",
            "每项遗漏都应报",
            "即使同轮只保留一部分有效稿",
            "任一其他独立有据事实或",
            "其余独立有据事件无任何 supported 草案覆盖，须将该 turnIndex 放入 omittedFactBearingTurnIndices",
            "意外漏项报漏",
            "改口旧稿单独成卡判 superseded",
            "补充更正后逐命题核对行动人（未指明保留原状，不借邻近主语）",
            "想做、差点做、差点没做、最终未做或实际做成",
            "保留并列的不同体验者、各自情绪、程度词与各自证据",
            "不同程度勿共用同一概括限定",
            "避免遗漏及长期状态、动机或爱好推断",
            "每个附属字段逐个核证",
            "禁止补写新事实",
        ):
            self.assertIn(clause, prompt)

        for org_only_token in ("【不可变证据片段】", '"memories": ['):
            self.assertNotIn(org_only_token, prompt)

    def test_build_support_prompt_empty_memories(self) -> None:
        prompt = self.proxy_cls.build_support_prompt(self.turns, [])
        self.assertIn("1c. 草案为空不代表没有事实", prompt)
        self.assertNotIn("9. 本次是分页复核", prompt)
        self.assertNotIn("responsibilityAtomIds", prompt)

    def test_build_support_prompt_paginated_atom_scope(self) -> None:
        paginated_drafts = [
            {**self.drafts[0], "_atomIds": ["atom-b", "atom-a"]},
            {**self.drafts[0], "_atomIds": ["atom-a", "atom-c"]},
        ]
        prompt = self.proxy_cls.build_support_prompt(self.turns, paginated_drafts)
        self.assertIn("9. 本次是分页复核", prompt)
        self.assertIn(
            '"responsibilityAtomIds":["atom-b", "atom-a", "atom-c"]', prompt
        )
        self.assertIn('"omittedOwnedAtomIds":[]', prompt)
        self.assertNotIn("1c. 先看原话，再看草案", prompt)


if __name__ == "__main__":
    unittest.main()
