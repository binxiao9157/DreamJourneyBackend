"""Check the empty Live draft decision without relaxing factual coverage."""
from copy import deepcopy
import unittest

from app.core.config import Settings
from app.services.deepseek import DeepSeekLiveMemoryOrganizationProxy
from app.services.owner_truth_live_memory_contract_errors import LiveMemoryContractFailure
from app.services.owner_truth_live_memory_support import (
    LIVE_MEMORY_SUPPORT_SCHEMA_VERSION,
    validate_live_memory_support_with_coverage,
)


class EmptyDraftReviewTests(unittest.TestCase):
    def setUp(self):
        self.proxy = DeepSeekLiveMemoryOrganizationProxy(Settings())
        self.turns = [{"index": 1, "role": "user", "text": "谁收到第一封信？我问错了，我问的是第二封寄给谁。"}]

    def test_empty_draft_instruction_distinguishes_reasking_from_revising_a_fact(self):
        body = self.proxy.build_support_request(turns=self.turns, memories=[])["json"]
        prompt = body["messages"][1]["content"]
        self.assertIn("只改问法", prompt)
        self.assertIn("仍是 query", prompt)
        self.assertIn("草案为空不代表没有事实", prompt)
        self.assertIn("仍须列入 omittedFactBearingTurnIndices", prompt)
        self.assertEqual(self.proxy.support_prompt_version, "owner-truth-live-memory-support-v4")
        self.assertEqual((body["temperature"], body["max_tokens"]), (0, 4096))

    def test_only_empty_drafts_receive_the_extra_rule(self):
        for extra in ({}, {"_atomIds": ["owned-1"]}):
            memory = dict(memoryKind="knowledge", claim="示例", sourceTurnIndices=[1], **extra)
            text = self.proxy.build_support_prompt(self.turns, [memory])
            self.assertNotIn("只改问法", text)
            self.assertEqual("responsibilityAtomIds" in text, bool(extra))
        self.assertNotIn("只改问法", self.proxy.build_prompt(self.turns))

    def test_empty_review_is_not_a_blanket_exemption(self):
        for text in (self.turns[0]["text"], "我问错了，昨天我实际寄出两封信。", "我没寄出那封信，很遗憾。"):
            for omitted, reason in (([1], "factOmitted"), ([], "factWithoutFinalDraft")):
                with self.subTest(text=text, omitted=omitted):
                    with self.assertRaisesRegex(LiveMemoryContractFailure, reason):
                        self.validate(text, "correction", omitted)

    def test_queries_need_an_explicit_complete_assessment(self):
        for act in ("query", "conversationControl"):
            kept, assessments = self.validate(self.turns[0]["text"], act, [])
            self.assertEqual(kept, [])
            self.assertEqual(assessments, [{"turnIndex": 1, "speechAct": act}])
        with self.assertRaisesRegex(LiveMemoryContractFailure, "coverageIncomplete"):
            self.validate(self.turns[0]["text"], None, [])

    def validate(self, text, act, omitted):
        review = dict(schemaVersion=LIVE_MEMORY_SUPPORT_SCHEMA_VERSION,
                      turnAssessments=[dict(turnIndex=1, speechAct=act)] if act else [],
                      memoryAssessments=[], omittedFactBearingTurnIndices=omitted)
        before = deepcopy(review)
        try:
            return validate_live_memory_support_with_coverage(
                turns=[dict(self.turns[0], text=text)], memories=[], review=review)
        finally:
            self.assertEqual(review, before)
