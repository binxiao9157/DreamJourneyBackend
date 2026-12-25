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
) -> dict[str, Any]:
    return {
        "value": value,
        "evidenceMode": evidence_mode,
        "confidence": confidence,
        "sourceTurnIndices": (
            [turn_index] if source_turn_indices is None else source_turn_indices
        ),
    }


def _make_storage_experience(
    summary: str,
    turn_index: int = 1,
    *,
    confidence: float = 0.9,
    polarity: str = "positive",
    current_applicability: str = "historical",
    valid_time_expression: str | None = None,
    facets_extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    mem = _make_experience(
        summary,
        turn_index,
        confidence=confidence,
        polarity=polarity,
        facets_extra=facets_extra,
    )
    mem["qualifiers"]["currentApplicability"] = current_applicability
    mem["qualifiers"]["validTime"]["expression"] = valid_time_expression
    return mem


class TestStorageRefusalWordOrderBinding(unittest.TestCase):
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
        self.assertEqual(source_text[end : end + len(location)], location)
        self.assertEqual(
            bound_memory["_sourceEvidenceRanges"],
            [_make_range(turn_index, source_text, start, end)],
        )
        self.assertEqual(bound_memory["_supportProofHash"], proof_hash)
        self.assertNotIn("_themeEvidenceProof", bound_memory)
        self.assertNotIn("_sourceEvidenceFragmentIds", bound_memory)
        for item in bound_memory["_sourceEvidenceRanges"]:
            span_text = source_text[item["start"] : item["end"]]
            self.assertNotIn(location, span_text)
            self.assertNotIn("别记", span_text)
            self.assertNotIn("不要记", span_text)

    def test_all_word_orders_and_verbs_positive(self) -> None:
        cases = [
            (
                "我把舅舅送的竹笛收进了书架上层的布袋里，存放位置不要记。",
                "我把舅舅送的竹笛收存了。",
                "我把舅舅送的竹笛收进了",
                "书架上层的布袋",
                {"people": [_ev("舅舅")]},
                "positive",
                "historical",
                None,
            ),
            (
                "我把阿姨编的香囊收进了卧室窗台的樟木匣里，不过存放位置别记。",
                "我收存了阿姨编的香囊。",
                "我把阿姨编的香囊收进了",
                "卧室窗台的樟木匣",
                {"relationships": [_ev("阿姨")]},
                "unknown",
                "unknown",
                None,
            ),
            (
                "我把昨天淘的砚台收进了客厅矮柜的纸箱里，位置别记。",
                "我把昨天淘的砚台收起了。",
                "我把昨天淘的砚台收进了",
                "客厅矮柜的纸箱",
                {"time": [_ev("昨天")]},
                "positive",
                "historical",
                "昨天",
            ),
            (
                "  我把表妹画的书签收进了书桌左边的铝盒里，存放位置不要记。  ",
                "我收起了表妹画的书签。",
                "我把表妹画的书签收进了",
                "书桌左边的铝盒",
                {"people": [_ev("表妹")], "relationships": [_ev("表妹")]},
                "positive",
                "historical",
                None,
            ),
            (
                "我把师兄借的指南针收进了阳台工具箱的夹层里，不过存放位置别记。",
                "我把师兄借的指南针收好了。",
                "我把师兄借的指南针收进了",
                "阳台工具箱的夹层",
                {"people": [_ev("师兄")]},
                "unknown",
                "historical",
                None,
            ),
            (
                "我把去年买的老怀表收进了衣柜暗格的丝绒袋里，存放位置不要记。",
                "我收好了去年买的老怀表。",
                "我把去年买的老怀表收进了",
                "衣柜暗格的丝绒袋",
                {"time": [_ev("去年")]},
                "positive",
                "historical",
                "去年",
            ),
        ]
        for (
            text,
            summary,
            excerpt,
            location,
            facets_extra,
            polarity,
            applicability,
            vt_expr,
        ) in cases:
            with self.subTest(text=text, summary=summary):
                turns = [
                    {
                        "index": 1,
                        "role": "user",
                        "text": text,
                        "contentHash": sha256(text.encode("utf-8")).hexdigest(),
                    }
                ]
                mem = _make_storage_experience(
                    summary,
                    1,
                    polarity=polarity,
                    current_applicability=applicability,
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

    def test_multiturn_canonical_shape_positive(self) -> None:
        turn1_text = "我今天早上在小区门口买了一份油条。"
        turn3_text = "我把叔叔寄的铜章收进了书房边柜的铁匣里，存放位置不要记。"
        turns = [
            {
                "index": 1,
                "role": "user",
                "text": turn1_text,
                "contentHash": sha256(turn1_text.encode("utf-8")).hexdigest(),
            },
            {"index": 2, "role": "assistant", "text": "好的。"},
            {
                "index": 3,
                "role": "user",
                "text": turn3_text,
                "contentHash": sha256(turn3_text.encode("utf-8")).hexdigest(),
            },
            {"index": 4, "role": "assistant", "text": "好的。"},
        ]
        mem1 = _make_storage_experience(
            turn1_text,
            1,
            confidence=0.9,
            polarity="positive",
            current_applicability="historical",
            valid_time_expression="今天早上",
            facets_extra={"time": [_ev("今天早上", 1)]},
        )
        mem3 = _make_storage_experience(
            "我把叔叔寄的铜章收存了。",
            3,
            confidence=0.9,
            polarity="positive",
            current_applicability="historical",
            valid_time_expression=None,
            facets_extra={"people": [_ev("叔叔", 3)]},
        )
        review = _make_review(
            [1, 3],
            memory_assessments=[
                {
                    "memoryIndex": 0,
                    "verdict": "supported",
                    "supportingTurnIndices": [1],
                },
                {
                    "memoryIndex": 1,
                    "verdict": "supported",
                    "supportingTurnIndices": [3],
                },
            ],
        )
        mems = _attach_fragment_ids(turns, [mem1, mem3])
        bound, proof_hash = self._bind(turns, mems, review)
        self._assert_full(
            bound[0],
            turn_index=1,
            source_text=turn1_text,
            proof_hash=proof_hash,
        )
        self._assert_storage_excerpt(
            bound[1],
            turn_index=3,
            source_text=turn3_text,
            excerpt="我把叔叔寄的铜章收进了",
            location="书房边柜的铁匣",
            proof_hash=proof_hash,
        )

    def test_object_containing_ba_positive(self) -> None:
        text = "我把木匠修好的拖把收进了阳台角落的铁桶里，存放位置不要记。"
        turns = [{"index": 1, "role": "user", "text": text}]
        for summary in (
            "我把木匠修好的拖把收存了。",
            "我收存了木匠修好的拖把。",
        ):
            with self.subTest(summary=summary):
                mem = _make_storage_experience(
                    summary,
                    1,
                    facets_extra={"people": [_ev("木匠")]},
                )
                mems = _attach_fragment_ids(turns, [mem])
                bound, proof_hash = self._bind(turns, mems, _make_review([1]))
                self._assert_storage_excerpt(
                    bound[0],
                    turn_index=1,
                    source_text=text,
                    excerpt="我把木匠修好的拖把收进了",
                    location="阳台角落的铁桶",
                    proof_hash=proof_hash,
                )

    def test_negative_extra_chars_verbs_and_format(self) -> None:
        text = "我把叔叔送的铜壶收进了客厅茶几的木箱里，存放位置不要记。"
        turns = [{"index": 1, "role": "user", "text": text}]

        # Sanity check: the exact canonical ba-order summary passes.
        good_mem = _make_storage_experience(
            "我把叔叔送的铜壶收存了。",
            1,
            facets_extra={"people": [_ev("叔叔")]},
        )
        good_bound, good_hash = self._bind(
            turns, _attach_fragment_ids(turns, [good_mem]), _make_review([1])
        )
        self._assert_storage_excerpt(
            good_bound[0],
            turn_index=1,
            source_text=text,
            excerpt="我把叔叔送的铜壶收进了",
            location="客厅茶几的木箱",
            proof_hash=good_hash,
        )

        bad_summaries: list[str] = [
            # Bare verb without 存/起/好
            "我收了叔叔送的铜壶。",
            "我把叔叔送的铜壶收了。",
            # Extra complement / trailing / inserted characters
            "我把叔叔送的铜壶收起来了。",
            "我收起来了叔叔送的铜壶。",
            "我把叔叔送的铜壶收存好了。",
            "我收存好了叔叔送的铜壶。",
            "我把叔叔送的铜壶收存起来了。",
            "我把叔叔送的铜壶收好了箱。",
            "我收好了叔叔送的铜壶里。",
            "我把叔叔送的铜壶给收存了。",
            # Non-equivalent or disallowed verbs
            "我把叔叔送的铜壶收进去了。",
            "我把叔叔送的铜壶收下了。",
            "我把叔叔送的铜壶收着了。",
            "我把叔叔送的铜壶保存了。",
            "我把叔叔送的铜壶放好了。",
            "我收存了叔叔送的铜壶的。",
            # Not explicitly completed (missing 了)
            "我把叔叔送的铜壶收存。",
            "我收存叔叔送的铜壶。",
            "我把叔叔送的铜壶收起。",
            "我收好叔叔送的铜壶。",
            # Whitespace, newline, punctuation, malformed structure
            " 我把叔叔送的铜壶收存了。",
            "我把叔叔送的铜壶收存了。 ",
            "我把叔叔送的铜壶收存了。\n",
            "我把叔叔送的铜壶收存了",
            "我把叔叔送的铜壶收存了！",
            "他把叔叔送的铜壶收存了。",
            "我把收存了。",
            "我收存了。",
            "我收存了把叔叔送的铜壶。",
            # Object mismatch / partial object
            "我把铜壶收存了。",
            "我收存了铜壶。",
            "我把叔叔的铜壶收存了。",
            "我把叔叔送的茶壶收存了。",
            "我把叔叔给的铜壶收存了。",
            # Speculation / hedging / negation
            "我好像把叔叔送的铜壶收存了。",
            "我可能收存了叔叔送的铜壶。",
            "我打算把叔叔送的铜壶收存了。",
            "我没把叔叔送的铜壶收存了。",
            # Full/partial location or refusal claim retained
            "我把叔叔送的铜壶收进了客厅茶几的木箱里。",
            "我把叔叔送的铜壶收存在客厅茶几的木箱里。",
            "我把叔叔送的铜壶收存进客厅茶几里。",
            "我把叔叔送的铜壶收存到木箱了。",
            "我把叔叔送的铜壶收存在木箱。",
            "我收存了木箱。",
            "我收存了叔叔送的铜壶在木箱。",
            "我把叔叔送的铜壶收存了，存放位置不要记。",
            "我把叔叔送的铜壶收存了，位置别记。",
            "我收存了叔叔送的铜壶，存放位置不要记。",
            "我把叔叔送的铜壶收存了，但位置没记。",
            "",
        ]
        for bad_summary in bad_summaries:
            with self.subTest(bad_summary=bad_summary):
                mem = _make_storage_experience(
                    bad_summary,
                    1,
                    facets_extra={"people": [_ev("叔叔")]},
                )
                mems = _attach_fragment_ids(turns, [mem])
                bound, proof_hash = self._bind(turns, mems, _make_review([1]))
                self._assert_full(
                    bound[0],
                    turn_index=1,
                    source_text=text,
                    proof_hash=proof_hash,
                )

    def test_negative_structured_fields_source_and_review_guards(self) -> None:
        text = "我把叔叔送的铜壶收进了客厅茶几的木箱里，存放位置不要记。"
        summary = "我把叔叔送的铜壶收存了。"
        turns = [{"index": 1, "role": "user", "text": text}]

        bad_memories: list[dict[str, Any]] = [
            _make_storage_experience(summary, 1, facets_extra={"places": [_ev("客厅")]}),
            _make_storage_experience(summary, 1, facets_extra={"people": [_ev("木箱")]}),
            _make_storage_experience(summary, 1, facets_extra={"people": [_ev("存放位置")]}),
            _make_storage_experience(
                summary,
                1,
                facets_extra={"people": [_ev("叔叔", evidence_mode="inferred")]},
            ),
            _make_storage_experience(
                summary,
                1,
                facets_extra={"people": [_ev("叔叔", source_turn_indices=[1, 3])]},
            ),
            _make_storage_experience(summary, 1, polarity="negative"),
        ]
        place_mem = _make_storage_experience(summary, 1)
        place_mem["qualifiers"]["place"] = "客厅茶几"
        bad_memories.append(place_mem)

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

        # Unsupported review verdict must abstain.
        unsupported_review = _make_review(
            [1],
            memory_assessments=[
                {
                    "memoryIndex": 0,
                    "verdict": "unsupported",
                    "supportingTurnIndices": [],
                }
            ],
        )
        mem = _make_storage_experience(
            summary,
            1,
            facets_extra={"people": [_ev("叔叔")]},
        )
        bound, proof_hash = self._bind(
            turns, _attach_fragment_ids(turns, [mem]), unsupported_review
        )
        self._assert_full(
            bound[0],
            turn_index=1,
            source_text=text,
            proof_hash=proof_hash,
        )

        # Peer memory citing the same turn index must abstain for both.
        peer_mems = _attach_fragment_ids(
            turns,
            [
                _make_storage_experience(summary, 1),
                _make_storage_experience("我收到叔叔送的铜壶。", 1),
            ],
        )
        peer_review = _make_review(
            [1],
            memory_assessments=[
                {"memoryIndex": 0, "verdict": "supported", "supportingTurnIndices": [1]},
                {"memoryIndex": 1, "verdict": "supported", "supportingTurnIndices": [1]},
            ],
        )
        peer_bound, peer_hash = self._bind(turns, peer_mems, peer_review)
        self._assert_full(peer_bound[0], turn_index=1, source_text=text, proof_hash=peer_hash)
        self._assert_full(peer_bound[1], turn_index=1, source_text=text, proof_hash=peer_hash)

        # Source guards: speculative object/location, non-ba source, and >24-char object.
        source_negative_cases = [
            (
                "我把可能丢失的铜壶收进了客厅茶几的木箱里，存放位置不要记。",
                "我把可能丢失的铜壶收存了。",
            ),
            (
                "我把叔叔送的铜壶收进了大概在客厅的木箱里，存放位置不要记。",
                "我把叔叔送的铜壶收存了。",
            ),
            (
                "我收存了叔叔送的铜壶在木箱里，存放位置不要记。",
                "我把叔叔送的铜壶收存了。",
            ),
            (
                f"我把{'甲' * 25}收进了客厅茶几的木箱里，存放位置不要记。",
                f"我把{'甲' * 25}收存了。",
            ),
        ]
        for bad_text, bad_sum in source_negative_cases:
            with self.subTest(bad_text=bad_text):
                bad_turns = [{"index": 1, "role": "user", "text": bad_text}]
                bad_mem = _make_storage_experience(bad_sum, 1)
                bad_bound, bad_hash = self._bind(
                    bad_turns, _attach_fragment_ids(bad_turns, [bad_mem]), _make_review([1])
                )
                self._assert_full(
                    bad_bound[0],
                    turn_index=1,
                    source_text=bad_text,
                    proof_hash=bad_hash,
                )


if __name__ == "__main__":
    unittest.main()
