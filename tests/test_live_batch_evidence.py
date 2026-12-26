"""Live batch boundaries: global evidence ids, the last statement and literal preference scopes."""
from copy import deepcopy
import json
import unittest

from app.core.config import Settings
from app.services.deepseek import DeepSeekLiveMemoryOrganizationProxy
from app.services.owner_truth_live_memory_contract_errors import LiveMemoryContractFailure
from app.services.owner_truth_live_memory_support import (
    LIVE_MEMORY_SUPPORT_SCHEMA_VERSION,
    build_live_memory_evidence_catalog,
    validate_live_memory_support_with_coverage,
)


def user(index, text):
    return dict(index=index, role="user", text=text)


def validate(turns, draft, acts, omitted=()):
    proof = dict(
        schemaVersion=LIVE_MEMORY_SUPPORT_SCHEMA_VERSION,
        turnAssessments=[dict(turnIndex=i, speechAct=act) for i, act in acts],
        memoryAssessments=[dict(memoryIndex=i, verdict="supported", supportingTurnIndices=m["sourceTurnIndices"])
                           for i, m in enumerate(draft)],
        omittedFactBearingTurnIndices=list(omitted),
    )
    before = deepcopy((turns, draft, proof))
    try:
        return validate_live_memory_support_with_coverage(turns=turns, memories=draft, review=proof)[0]
    finally:
        if before != (turns, draft, proof):
            raise AssertionError("review mutated its inputs")


class BatchEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.proxy = DeepSeekLiveMemoryOrganizationProxy(Settings())
        self.turns = [
            user(43, "我说过几个名字？"),
            dict(index=44, role="assistant", text="会不会是银河？"),
            user(49, "那最后一个呢？"),
            user(57, "最后我的工作室名字是松针。"),
            dict(index=60, role="assistant", text="收到了。"),
        ]
        self.acts = [(43, "query"), (49, "query"), (57, "assertion")]

    def review_prompt(self, memories):
        body = self.proxy.build_support_request(turns=self.turns, memories=memories)["json"]
        prompt = body["messages"][1]["content"]
        example = json.loads(prompt.split("输出严格 JSON：\n", 1)[1].split("\n\n规则：", 1)[0])
        return prompt, example

    def test_empty_draft_cannot_teach_local_numbers_or_invent_memory_zero(self):
        prompt, example = self.review_prompt([])
        self.assertEqual(example["memoryAssessments"], [])
        self.assertEqual(example["turnAssessments"][0]["turnIndex"], 43)
        self.assertIn("[43,49,57]", prompt)
        self.assertIn("不得按批内位置", prompt)

    def test_nonempty_support_example_cites_the_actual_source_not_first_question(self):
        prompt, example = self.review_prompt([dict(memoryKind="knowledge", claim="我的工作室叫松针。",
                                                   sourceTurnIndices=[57])])
        self.assertIn("[43,49,57]", prompt)
        self.assertEqual(example["memoryAssessments"][0]["supportingTurnIndices"], [57])
        self.assertIn("限定词", prompt)

    def test_last_user_is_not_last_message_or_an_automatic_fact(self):
        for last in ("最后我的工作室名字是松针。", "最后的名字是什么？", "到这里吧，谢谢。"):
            turns = deepcopy(self.turns)
            turns[-2]["text"] = last
            prompt = self.proxy.build_prompt(turns)
            self.assertIn("末条用户 index=57", prompt)
            self.assertIn("纯提问或纯告别", prompt)
            self.assertIn("限定词", prompt)
            self.assertNotIn("末条用户 index=60", prompt)

    def test_wrong_numbers_still_rejected_and_true_queries_can_remain_empty(self):
        turns = self.turns[:3]
        with self.assertRaisesRegex(LiveMemoryContractFailure, "evidenceInvalid"):
            validate(turns, [], [(1, "query"), (2, "query")])
        self.assertEqual(validate(turns, [], self.acts[:2]), [])

    def test_omission_still_requires_refinement_even_if_provider_forgot_to_flag_it(self):
        for omitted, reason in (([57], "factOmitted"), ([], "factWithoutFinalDraft")):
            with self.assertRaisesRegex(LiveMemoryContractFailure, reason):
                validate(self.turns, [], self.acts, omitted)

    def test_bound_preference_scope_cannot_borrow_a_similar_word_from_other_turns(self):
        for actual, invented in (("长场交通", "长途交通"), ("夜班出行", "早班出行")):
            turns = [user(11, f"我的{actual}偏好是坐火车。"), user(13, f"我的{actual}偏好仍然是坐火车。"),
                     user(17, f"{invented}有哪些选择？")]
            acts = [(11, "assertion"), (13, "assertion"), (17, "query")]
            draft = dict(memoryKind="knowledge", claim=f"我的{actual}偏好是坐火车。", factType="preference",
                         object="坐火车", qualifiers={"scenario": actual}, sourceTurnIndices=[11, 13],
                         _sourceEvidenceFragmentIds=[f["evidenceId"] for f in build_live_memory_evidence_catalog(turns[:2])])
            self.assertEqual(validate(turns, [draft], acts), [draft])
            for claim_scope, field in ((invented, invented), (actual, invented), (invented, actual)):
                wrong = dict(draft, claim=f"我的{claim_scope}偏好是坐火车。", qualifiers={"scenario": field})
                with self.subTest(actual=actual, claim=claim_scope, field=field):
                    with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
                        validate(turns, [wrong], acts)

    def test_nullable_object_uses_the_bound_sentence_without_inventing_an_object(self):
        turns = [user(21, "我的夜班出行偏好是骑车。"), user(23, "我的夜班出行偏好仍然是骑车。")]
        acts = [(21, "assertion"), (23, "assertion")]
        draft = dict(memoryKind="knowledge", claim="我的夜班出行偏好是骑车。", factType="preference",
                     object=None, qualifiers={"scenario": "夜班出行"}, sourceTurnIndices=[21, 23])
        self.assertEqual(validate(turns, [draft], acts), [draft])
        for label, field in (("早班出行", "早班出行"), ("早班出行", "夜班出行"), ("夜班出行", "早班出行")):
            wrong = dict(draft, claim=f"我的{label}偏好是骑车。", qualifiers={"scenario": field})
            with self.subTest(label=label, field=field):
                with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
                    validate(turns, [wrong], acts)

    def test_different_qualifier_granularity_is_not_a_one_character_substitution(self):
        turns = [user(1, "我的周末出行偏好是骑车。")]
        draft = dict(memoryKind="knowledge", claim="周末出行我偏好骑车。", object="骑车",
                     factType="preference", qualifiers={"scenario": "周末"}, sourceTurnIndices=[1])
        self.assertEqual(validate(turns, [draft], [(1, "assertion")]), [draft])
