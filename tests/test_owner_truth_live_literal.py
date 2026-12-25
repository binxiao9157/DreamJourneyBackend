from __future__ import annotations

import copy
from hashlib import sha256
import unittest
from typing import Any

from app.async_effects.owner_truth_candidate_extraction_worker import (
    ModelAssistedOwnerTruthLiveConversationExtractor,
)
from test_owner_truth_live_transfer import (
    _attach_fragment_ids,
    _expected_proof_hash,
    _make_experience,
    _make_range,
    _make_review,
)


def _ev(
    value: Any,
    turn_index: int = 1,
    *,
    evidence_mode: str = "ownerStated",
    confidence: Any = 1.0,
    source_turn_indices: list[Any] | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "value": value,
        "evidenceMode": evidence_mode,
        "confidence": confidence,
        "sourceTurnIndices": (
            [turn_index] if source_turn_indices is None else source_turn_indices
        ),
    }
    if extra:
        item.update(extra)
    return item


def _make_rich_experience(
    summary: str,
    turn_index: int,
    *,
    confidence: float = 0.95,
    polarity: str = "positive",
    current_applicability: str = "historical",
    valid_time_expression: str | None = None,
    valid_time_start: str | None = None,
    valid_time_end: str | None = None,
    valid_time_precision: str = "unknown",
    facets_extra: dict[str, Any] | None = None,
    dimensions: list[str] | None = None,
) -> dict[str, Any]:
    mem = _make_experience(
        summary,
        turn_index,
        confidence=confidence,
        polarity=polarity,
        precision=valid_time_precision,
        facets_extra=facets_extra,
    )
    mem["qualifiers"]["currentApplicability"] = current_applicability
    mem["qualifiers"]["validTime"]["expression"] = valid_time_expression
    mem["qualifiers"]["validTime"]["start"] = valid_time_start
    mem["qualifiers"]["validTime"]["end"] = valid_time_end
    if dimensions is not None:
        mem["dimensions"] = dimensions
    return mem


class TestLiteralAttachedEvidenceBinding(unittest.TestCase):
    def _bind(
        self,
        turns: list[dict[str, Any]],
        memories: list[dict[str, Any]],
        review: dict[str, Any],
    ) -> tuple[list[dict[str, Any]], str]:
        turns_snapshot = copy.deepcopy(turns)
        memories_snapshot = copy.deepcopy(memories)
        review_snapshot = copy.deepcopy(review)
        expected_hash = _expected_proof_hash(review, memories)
        bound = ModelAssistedOwnerTruthLiveConversationExtractor._bind_support_proof(
            turns=turns,
            memories=memories,
            review=review,
        )
        self.assertEqual(turns, turns_snapshot)
        self.assertEqual(memories, memories_snapshot)
        self.assertEqual(review, review_snapshot)
        return bound, expected_hash

    def _assert_full(
        self,
        bound_memory: dict[str, Any],
        *,
        turn_index: int,
        source_text: str,
        proof_hash: str,
    ) -> None:
        leading = len(source_text) - len(source_text.lstrip())
        trailing = len(source_text.rstrip())
        self.assertEqual(
            bound_memory["_sourceEvidenceRanges"],
            [_make_range(turn_index, source_text, leading, trailing)],
        )
        self.assertEqual(bound_memory["_supportProofHash"], proof_hash)

    def _assert_transfer_redacted(
        self,
        bound_memory: dict[str, Any],
        *,
        turn_index: int,
        source_text: str,
        before: str,
        amount: str,
        after: str,
        proof_hash: str,
    ) -> None:
        before_start = source_text.index(before)
        before_end = before_start + len(before)
        after_start = source_text.index(after, before_end + len(amount))
        after_end = after_start + len(after)
        self.assertEqual(source_text[before_end:after_start], amount)
        self.assertEqual(
            bound_memory["_sourceEvidenceRanges"],
            [
                _make_range(turn_index, source_text, before_start, before_end),
                _make_range(turn_index, source_text, after_start, after_end),
            ],
        )
        self.assertEqual(bound_memory["_supportProofHash"], proof_hash)
        self.assertNotIn("_themeEvidenceProof", bound_memory)
        self.assertNotIn("_sourceEvidenceFragmentIds", bound_memory)
        for item in bound_memory["_sourceEvidenceRanges"]:
            span_text = source_text[item["start"]:item["end"]]
            self.assertNotIn(amount, span_text)
            self.assertNotIn("别记", span_text)
            self.assertNotIn("不要记", span_text)

    def _assert_storage_excerpt(
        self,
        bound_memory: dict[str, Any],
        *,
        turn_index: int,
        source_text: str,
        excerpt: str,
        location: str,
        proof_hash: str,
    ) -> None:
        start = source_text.index(excerpt)
        end = start + len(excerpt)
        self.assertEqual(source_text[end:end + len(location)], location)
        self.assertEqual(
            bound_memory["_sourceEvidenceRanges"],
            [_make_range(turn_index, source_text, start, end)],
        )
        self.assertEqual(bound_memory["_supportProofHash"], proof_hash)
        self.assertNotIn("_themeEvidenceProof", bound_memory)
        self.assertNotIn("_sourceEvidenceFragmentIds", bound_memory)
        for item in bound_memory["_sourceEvidenceRanges"]:
            span_text = source_text[item["start"]:item["end"]]
            self.assertNotIn(location, span_text)
            self.assertNotIn("别记", span_text)
            self.assertNotIn("不要记", span_text)

    def test_transfer_positive_structured_fields_and_historical_time(self) -> None:
        cases = [
            (
                "我前天给孙师傅转了680元修表尾款，不过转账金额别记。",
                "我前天给孙师傅转了修表尾款。",
                "我前天给孙师傅转了",
                "680元",
                "修表尾款",
                {"people": [_ev("孙师傅")], "time": [_ev("前天")]},
                "前天",
                None,
            ),
            (
                "我前天晚上给表姐林静转了640元钢琴调音费，不过转账金额别记。",
                "我前天晚上给表姐林静转了一笔钢琴调音费。",
                "我前天晚上给表姐林静转了",
                "640元",
                "钢琴调音费",
                {
                    "people": [_ev("林静")],
                    "relationships": [_ev("表姐")],
                    "time": [_ev("前天晚上")],
                },
                "前天晚上",
                [
                    {"memoryIndex": 0, "verdict": "supported", "supportingTurnIndices": [1]},
                    {"memoryIndex": 1, "verdict": "supported", "supportingTurnIndices": [1]},
                ],
            ),
            (
                "我昨天在公司给维修员周师傅转了320元门禁卡费，但转账金额不要记。",
                "我昨天在公司给维修员周师傅转了一笔门禁卡费。",
                "我昨天在公司给维修员周师傅转了",
                "320元",
                "门禁卡费",
                {
                    "people": [_ev("周师傅")],
                    "places": [_ev("公司")],
                    "time": [_ev("昨天")],
                },
                "昨天",
                None,
            ),
            (
                "我昨天给打印店钱老板转了1元复印费，不过转账金额别记。",
                "我昨天给打印店钱老板转了一笔复印费。",
                "我昨天给打印店钱老板转了",
                "1元",
                "复印费",
                {
                    "people": [_ev("钱老板", confidence=1)],
                    "time": [_ev("昨天", confidence=0.85)],
                },
                None,
                None,
            ),
            (
                "  我前天下午给木匠陆师傅转了520元餐椅加固费，不过转账金额别记。  ",
                "我前天下午给木匠陆师傅转了餐椅加固费。",
                "我前天下午给木匠陆师傅转了",
                "520元",
                "餐椅加固费",
                {"people": [_ev("陆师傅")], "time": [_ev("前天下午")]},
                "前天下午",
                None,
            ),
        ]
        for text, summary, before, amount, after, facets_extra, vt_expr, mas in cases:
            with self.subTest(text=text):
                turns = [
                    {
                        "index": 1,
                        "role": "user",
                        "text": text,
                        "contentHash": sha256(text.encode("utf-8")).hexdigest(),
                    },
                    {"index": 2, "role": "assistant", "text": "好的。"},
                ]
                mem = _make_rich_experience(
                    summary,
                    1,
                    valid_time_expression=vt_expr,
                    facets_extra=facets_extra,
                )
                review = _make_review([1], memory_assessments=mas)
                mems = _attach_fragment_ids(turns, [mem])
                bound, proof_hash = self._bind(turns, mems, review)
                self._assert_transfer_redacted(
                    bound[0],
                    turn_index=1,
                    source_text=text,
                    before=before,
                    amount=amount,
                    after=after,
                    proof_hash=proof_hash,
                )

    def test_storage_positive_structured_fields_and_verbs(self) -> None:
        cases = [
            (
                "我把姑姑留下的玉佩收进了卧室书桌的绒布盒里，不过存放位置别记。",
                "我收起了姑姑留下的玉佩。",
                "我把姑姑留下的玉佩收进了",
                "卧室书桌的绒布盒",
                {"people": [_ev("姑姑")], "relationships": [_ev("姑姑")]},
                None,
            ),
            (
                "我把外公送的钢笔收进了书房抽屉的铁盒里，存放位置不要记。",
                "我收好了外公送的钢笔。",
                "我把外公送的钢笔收进了",
                "书房抽屉的铁盒",
                {"people": [_ev("外公")]},
                None,
            ),
            (
                "  我把昨天买的折扇收进了阳台储物柜的布袋里，位置别记。  ",
                "我收起了昨天买的折扇。",
                "我把昨天买的折扇收进了",
                "阳台储物柜的布袋",
                {"time": [_ev("昨天")]},
                "昨天",
            ),
        ]
        for text, summary, excerpt, location, facets_extra, vt_expr in cases:
            with self.subTest(text=text):
                turns = [
                    {
                        "index": 1,
                        "role": "user",
                        "text": text,
                        "contentHash": sha256(text.encode("utf-8")).hexdigest(),
                    }
                ]
                mem = _make_rich_experience(
                    summary,
                    1,
                    valid_time_expression=vt_expr,
                    facets_extra=facets_extra,
                )
                mems = _attach_fragment_ids(turns, [mem])
                bound, proof_hash = self._bind(turns, mems, _make_review([1]))
                self._assert_storage_excerpt(
                    bound[0],
                    turn_index=1,
                    source_text=text,
                    excerpt=excerpt,
                    location=location,
                    proof_hash=proof_hash,
                )

    def test_storage_wrong_location_draft_not_stripped(self) -> None:
        text = "我把爷爷留下的铜铃收进了书房抽屉的木盒里，存放位置不要记。"
        wrong_summary = "我把爷爷留下的铜铃收进了书房抽屉的木盒里。"
        turns = [{"index": 1, "role": "user", "text": text}]

        for review in (
            _make_review(
                [1],
                memory_assessments=[
                    {"memoryIndex": 0, "verdict": "unsupported", "supportingTurnIndices": []}
                ],
            ),
            _make_review([1]),
        ):
            with self.subTest(review=review):
                mem = _make_rich_experience(
                    wrong_summary,
                    1,
                    facets_extra={"people": [_ev("爷爷")]},
                )
                mems = _attach_fragment_ids(turns, [mem])
                bound, proof_hash = self._bind(turns, mems, review)
                self._assert_full(
                    bound[0],
                    turn_index=1,
                    source_text=text,
                    proof_hash=proof_hash,
                )

    def test_transfer_negative_attached_and_review_guards(self) -> None:
        text = "我前天给孙师傅转了680元修表尾款，不过转账金额别记。"
        summary = "我前天给孙师傅转了修表尾款。"
        turns = [{"index": 1, "role": "user", "text": text}]

        bad_memories: list[dict[str, Any]] = [
            # Historical time guards
            _make_rich_experience(summary, 1, current_applicability="unknown", valid_time_expression="前天"),
            _make_rich_experience(summary, 1, current_applicability="current", valid_time_expression="前天"),
            _make_rich_experience(summary, 1, valid_time_expression="昨天"),
            _make_rich_experience(summary, 1, valid_time_expression="前天", valid_time_start="2026-12-21"),
            _make_rich_experience(summary, 1, valid_time_expression="前天", valid_time_end="2026-12-21"),
            _make_rich_experience(summary, 1, valid_time_expression="前天", valid_time_precision="day"),
            _make_rich_experience(summary, 1, valid_time_expression="孙师傅"),
            _make_rich_experience(summary, 1, valid_time_expression=""),
            # Facet provenance & shape guards
            _make_rich_experience(summary, 1, facets_extra={"people": [_ev("孙师傅", evidence_mode="inferred")]}),
            _make_rich_experience(summary, 1, facets_extra={"people": [_ev("孙师傅", source_turn_indices=[3])]}),
            _make_rich_experience(summary, 1, facets_extra={"people": [_ev("孙师傅", source_turn_indices=[1, 3])]}),
            _make_rich_experience(summary, 1, facets_extra={"people": [_ev("孙师傅", source_turn_indices=[True])]}),
            _make_rich_experience(summary, 1, facets_extra={"people": [_ev("孙师傅", confidence=True)]}),
            _make_rich_experience(summary, 1, facets_extra={"people": [_ev("孙师傅", confidence=float("nan"))]}),
            _make_rich_experience(summary, 1, facets_extra={"people": [_ev("孙师傅", confidence=1.5)]}),
            _make_rich_experience(summary, 1, facets_extra={"people": [_ev("孙师傅", confidence=-0.1)]}),
            _make_rich_experience(summary, 1, facets_extra={"people": [_ev("孙师傅", extra={"note": "x"})]}),
            _make_rich_experience(summary, 1, facets_extra={"people": ["孙师傅"]}),
            # Hallucinated, cross-gap, refused-amount, wrong-facet, extra-dimension
            _make_rich_experience(summary, 1, facets_extra={"people": [_ev("李师傅")]}),
            _make_rich_experience(summary, 1, facets_extra={"people": [_ev("转了修表")]}),
            _make_rich_experience(summary, 1, facets_extra={"people": [_ev("680元")]}),
            _make_rich_experience(summary, 1, facets_extra={"time": [_ev("孙师傅")]}),
            _make_rich_experience(summary, 1, facets_extra={"emotions": [_ev("修表")]}),
            _make_rich_experience(summary, 1, facets_extra={"reflections": [_ev("尾款")]}),
            _make_rich_experience(summary, 1, facets_extra={"goals": [_ev("修表尾款")]}),
            _make_rich_experience(summary, 1, dimensions=["lifeEvents", "finance"]),
            _make_rich_experience(summary, 1, dimensions=["finance"]),
        ]
        extra_vt = _make_rich_experience(summary, 1, valid_time_expression="前天")
        extra_vt["qualifiers"]["validTime"]["tz"] = "UTC"
        bad_memories.append(extra_vt)

        extra_top = _make_rich_experience(summary, 1)
        extra_top["extraNote"] = "备注"
        bad_memories.append(extra_top)

        for mem in bad_memories:
            with self.subTest(mem=mem):
                mems = _attach_fragment_ids(turns, [mem])
                bound, proof_hash = self._bind(turns, mems, _make_review([1]))
                self._assert_full(
                    bound[0],
                    turn_index=1,
                    source_text=text,
                    proof_hash=proof_hash,
                )

        # Unsupported or mixed-turn memoryAssessments must abstain on transfer.
        for review in (
            _make_review(
                [1],
                memory_assessments=[
                    {"memoryIndex": 0, "verdict": "unsupported", "supportingTurnIndices": []}
                ],
            ),
            _make_review(
                [1],
                memory_assessments=[
                    {"memoryIndex": 0, "verdict": "unsupported", "supportingTurnIndices": [1]}
                ],
            ),
            _make_review(
                [1],
                memory_assessments=[
                    {"memoryIndex": 0, "verdict": "supported", "supportingTurnIndices": [1, 3]}
                ],
            ),
        ):
            with self.subTest(review=review):
                mem = _make_rich_experience(
                    summary,
                    1,
                    facets_extra={"people": [_ev("孙师傅")], "time": [_ev("前天")]},
                    valid_time_expression="前天",
                )
                mems = _attach_fragment_ids(turns, [mem])
                bound, proof_hash = self._bind(turns, mems, review)
                self._assert_full(
                    bound[0],
                    turn_index=1,
                    source_text=text,
                    proof_hash=proof_hash,
                )

    def test_transfer_negative_after_time_place_prefix_and_bare_amount_refusal(self) -> None:
        rent_text = "我昨天给房东林阿姨转了2600元三月房租，不过转账金额别记。"
        rent_summary = "我昨天给房东林阿姨转了一笔三月房租。"
        rent_turns = [{"index": 1, "role": "user", "text": rent_text}]
        for mem in (
            _make_rich_experience(rent_summary, 1, valid_time_expression="三月"),
            _make_rich_experience(rent_summary, 1, facets_extra={"time": [_ev("三月")]}),
        ):
            with self.subTest(mem=mem):
                mems = _attach_fragment_ids(rent_turns, [mem])
                bound, proof_hash = self._bind(rent_turns, mems, _make_review([1]))
                self._assert_full(bound[0], turn_index=1, source_text=rent_text, proof_hash=proof_hash)

        place_text = "我昨天在公司给维修员周师傅转了320元门禁卡费，但转账金额不要记。"
        place_summary = "我昨天在公司给维修员周师傅转了一笔门禁卡费。"
        place_turns = [{"index": 1, "role": "user", "text": place_text}]
        for mem in (
            _make_rich_experience(place_summary, 1, valid_time_expression="在公司"),
            _make_rich_experience(place_summary, 1, facets_extra={"time": [_ev("在公司")]}),
        ):
            with self.subTest(mem=mem):
                mems = _attach_fragment_ids(place_turns, [mem])
                bound, proof_hash = self._bind(place_turns, mems, _make_review([1]))
                self._assert_full(bound[0], turn_index=1, source_text=place_text, proof_hash=proof_hash)

        # Numeric-only value from "1月" must abstain even when amount differs.
        jan_text = "我1月给孙师傅转了680元复印费，不过转账金额别记。"
        jan_summary = "我1月给孙师傅转了一笔复印费。"
        jan_turns = [{"index": 1, "role": "user", "text": jan_text}]
        jan_mem = _make_rich_experience(jan_summary, 1, facets_extra={"people": [_ev("1")]})
        jan_bound, jan_hash = self._bind(jan_turns, _attach_fragment_ids(jan_turns, [jan_mem]), _make_review([1]))
        self._assert_full(jan_bound[0], turn_index=1, source_text=jan_text, proof_hash=jan_hash)

        # Protected negative matching test_owner_truth_live_transfer.py bare "但金额别记。".
        bare_text = "我前天给孙师傅转了680元修表尾款，但金额别记。"
        bare_summary = "我前天给孙师傅转了修表尾款。"
        bare_turns = [{"index": 1, "role": "user", "text": bare_text}]
        bare_mem = _make_rich_experience(
            bare_summary,
            1,
            facets_extra={"people": [_ev("孙师傅")], "time": [_ev("前天")]},
            valid_time_expression="前天",
        )
        bare_bound, bare_hash = self._bind(bare_turns, _attach_fragment_ids(bare_turns, [bare_mem]), _make_review([1]))
        self._assert_full(bare_bound[0], turn_index=1, source_text=bare_text, proof_hash=bare_hash)

    def test_storage_negative_attached_and_summary_guards(self) -> None:
        text = "我把姑姑留下的玉佩收进了卧室书桌的绒布盒里，不过存放位置别记。"
        summary = "我收起了姑姑留下的玉佩。"
        turns = [{"index": 1, "role": "user", "text": text}]

        bad_memories: list[dict[str, Any]] = [
            _make_rich_experience(summary, 1, facets_extra={"places": [_ev("卧室")]}),
            _make_rich_experience(summary, 1, facets_extra={"places": [_ev("玉佩")]}),
            _make_rich_experience(summary, 1, facets_extra={"people": [_ev("卧室")]}),
            _make_rich_experience(summary, 1, facets_extra={"people": [_ev("我把")]}),
            _make_rich_experience(summary, 1, facets_extra={"people": [_ev("姑姑", evidence_mode="inferred")]}),
            _make_rich_experience(summary, 1, facets_extra={"people": [_ev("姑姑", source_turn_indices=[1, 3])]}),
            _make_rich_experience(summary, 1, facets_extra={"people": [_ev("叔叔")]}),
            _make_rich_experience(summary, 1, facets_extra={"emotions": [_ev("玉佩")]}),
            _make_rich_experience(summary, 1, current_applicability="unknown", valid_time_expression="昨天"),
            _make_rich_experience(summary, 1, valid_time_expression="昨天"),
            _make_rich_experience(summary, 1, dimensions=["lifeEvents", "belongings"]),
            _make_rich_experience("我收了姑姑留下的玉佩。", 1),
            _make_rich_experience("我把姑姑留下的玉佩收起来了。", 1),
        ]
        for mem in bad_memories:
            with self.subTest(mem=mem):
                mems = _attach_fragment_ids(turns, [mem])
                bound, proof_hash = self._bind(turns, mems, _make_review([1]))
                self._assert_full(
                    bound[0],
                    turn_index=1,
                    source_text=text,
                    proof_hash=proof_hash,
                )


if __name__ == "__main__":
    unittest.main()
