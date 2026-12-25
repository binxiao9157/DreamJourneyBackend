"""Live retrieval questions are not episodes of the user's life."""
import unittest

from app.core.config import Settings
from app.services.deepseek import DeepSeekLiveMemoryOrganizationProxy
from app.services.owner_truth_live_memory_contract_errors import LiveMemoryContractFailure
from app.services.owner_truth_live_memory_support import (
    LIVE_MEMORY_SUPPORT_SCHEMA_VERSION,
    validate_live_memory_support_with_coverage,
)


class LiveQueryIntentTests(unittest.TestCase):
    def setUp(self):
        self.proxy = DeepSeekLiveMemoryOrganizationProxy(Settings())
        self.turns = [dict(index=1, role="user", text="哪班车？不，我问的是上周的。")]
        self.draft = dict(memoryKind="experience", summary="我问的是上周的车。", sourceTurnIndices=[1])

    def test_extraction_separates_reasking_from_reporting_a_past_question(self):
        body = self.proxy.build_request(turns=self.turns)["json"]
        prompt = body["messages"][1]["content"]
        self.assertIn("更正提问", prompt)
        self.assertIn("定位线索", prompt)
        self.assertIn("独立陈述", prompt)
        self.assertIn("过去向他人提问", prompt)
        self.assertEqual(self.proxy.prompt_version, "owner-truth-live-memory-organization-v8")
        self.assertEqual((body["temperature"], body["max_tokens"]), (0.1, 4096))

    def test_examine_source_before_nonempty_draft_and_preserve_real_facts(self):
        request = self.proxy.build_support_request(turns=self.turns, memories=[self.draft])
        prompt = request["json"]["messages"][1]["content"]
        self.assertIn("先看原话", prompt)
        self.assertIn("query", prompt)
        self.assertIn("unsupported", prompt)
        self.assertIn("独立陈述", prompt)
        self.assertIn("过去向他人提问", prompt)
        self.assertIn("omittedFactBearingTurnIndices", prompt)
        self.assertEqual(self.proxy.support_prompt_version, "owner-truth-live-memory-support-v6")
        for drafts in ([], [dict(self.draft, _atomIds=["a1"])]):
            other = self.proxy.build_support_prompt(self.turns, drafts)
            self.assertNotIn("先看原话", other)

    def review(self, text, act, decisions, omitted=()):
        review = dict(schemaVersion=LIVE_MEMORY_SUPPORT_SCHEMA_VERSION,
                      turnAssessments=[dict(turnIndex=1, speechAct=act)],
                      memoryAssessments=[dict(memoryIndex=i, verdict=v,
                                              supportingTurnIndices=[1] if v == "supported" else [])
                                         for i, (_, v) in enumerate(decisions)],
                      omittedFactBearingTurnIndices=list(omitted))
        return validate_live_memory_support_with_coverage(
            turns=[dict(self.turns[0], text=text)],
            memories=[m for m, _ in decisions], review=review)[0]

    def test_reject_question_and_keep_independent_statement_in_same_turn(self):
        for fact in ("我昨晚问过司机何时发车。", "我没上车，最后走回了家。", "我记错了，坐的是晚班车。"):
            with self.subTest(fact=fact):
                memory = dict(self.draft, summary=fact)
                text = self.turns[0]["text"] + fact
                self.assertEqual(self.review(text, "assertion", [(self.draft, "unsupported"),
                                                                (memory, "supported")]), [memory])
                with self.assertRaisesRegex(LiveMemoryContractFailure, "factOmitted"):
                    self.review(text, "assertion", [(self.draft, "unsupported")], [1])

    def test_query_draft_must_not_be_supported_or_resurrected(self):
        text = self.turns[0]["text"]
        self.assertEqual(self.review(text, "query", [(self.draft, "unsupported")]), [])
        with self.assertRaisesRegex(LiveMemoryContractFailure, "evidenceInvalid"):
            self.review(text, "query", [(self.draft, "supported")])

    def test_provider_votes_cannot_turn_a_question_to_the_assistant_into_a_fact(self):
        draft = dict(self.draft, event="我2019年毕业", summary="我2019年毕业")
        for text in ("你不记得我是哪年毕业的吗？", "你忘了我哪年毕业", "你想不起我的学校吗",
                     "你不知道我几岁吗？", "我问过你哪年毕业吗？", "你不记得我的毕业学校了"):
            with self.subTest(text=text):
                self.assertEqual(self.review(text, "assertion", [(draft, "supported")]), [])
        for fact in ("我不记得自己哪年毕业。", "我问过老师“我哪年毕业？”", "我忘了哪年毕业。"):
            memory = dict(self.draft, summary=fact)
            self.assertEqual(self.review(fact, "assertion", [(memory, "supported")]), [memory])
