from __future__ import annotations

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
    _turns_from_source,
)


class StoragePlaceDerivedCitationVariantsTest(unittest.TestCase):
    def _bind(
        self,
        source: str,
        memories: list[dict[str, Any]],
        review: dict[str, Any],
        *,
        turns: list[dict[str, Any]] | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        actual_turns = turns if turns is not None else _turns_from_source(source)
        prepared = _attach_fragment_ids(actual_turns, memories)
        bound = ModelAssistedOwnerTruthLiveConversationExtractor._bind_support_proof(
            turns=actual_turns,
            memories=prepared,
            review=review,
        )
        return actual_turns, prepared, bound

    def _assert_derived(
        self,
        bound_memory: dict[str, Any],
        *,
        turn_index: int,
        source_text: str,
        excerpt: str,
        review: dict[str, Any],
        prepared: list[dict[str, Any]],
    ) -> None:
        self.assertEqual(
            bound_memory["_sourceEvidenceRanges"],
            [_make_range(turn_index, source_text, 0, len(excerpt))],
        )
        self.assertEqual(
            bound_memory["_supportProofHash"],
            _expected_proof_hash(review, prepared),
        )
        self.assertNotIn("_themeEvidenceProof", bound_memory)

    def _assert_full_turn(
        self,
        bound_memory: dict[str, Any],
        *,
        turn_index: int,
        source_text: str,
        review: dict[str, Any],
        prepared: list[dict[str, Any]],
    ) -> None:
        self.assertEqual(
            bound_memory["_sourceEvidenceRanges"],
            [_make_range(turn_index, source_text, 0, len(source_text))],
        )
        self.assertEqual(
            bound_memory["_supportProofHash"],
            _expected_proof_hash(review, prepared),
        )

    def _assert_full_turn_fragments(
        self,
        bound_memory: dict[str, Any],
        *,
        turn_index: int,
        source_text: str,
        fragments: tuple[str, ...],
        review: dict[str, Any],
        prepared: list[dict[str, Any]],
    ) -> None:
        self.assertEqual("".join(fragments), source_text)
        expected_ranges: list[dict[str, Any]] = []
        cursor = 0
        for fragment in fragments:
            end = cursor + len(fragment)
            expected_ranges.append(_make_range(turn_index, source_text, cursor, end))
            cursor = end
        self.assertEqual(cursor, len(source_text))
        ranges = bound_memory["_sourceEvidenceRanges"]
        self.assertEqual(len(ranges), len(expected_ranges))
        self.assertEqual(ranges, expected_ranges)
        self.assertEqual(ranges[0]["start"], 0)
        self.assertEqual(ranges[-1]["end"], len(source_text))
        for prev, curr in zip(ranges, ranges[1:]):
            self.assertEqual(prev["end"], curr["start"])
        self.assertEqual(
            "".join(source_text[item["start"]:item["end"]] for item in ranges),
            source_text,
        )
        self.assertEqual(
            bound_memory["_supportProofHash"],
            _expected_proof_hash(review, prepared),
        )

    def test_positive_variants_across_stories_refusals_and_confidences(self) -> None:
        cases = [
            (
                "我把铜质怀表收进了书房抽屉的铁盒里，不过存放位置别记。",
                "我收起了铜质怀表。",
                "我把铜质怀表收进了",
                0.5,
                "unknown",
            ),
            (
                "我把老式钢笔收进了书桌左下角木匣里，但具体位置不要记录。",
                "我收好了老式钢笔。",
                "我把老式钢笔收进了",
                0.25,
                "positive",
            ),
            (
                "我把翡翠胸针收进了床头柜里侧暗格里，请不要把所在位置存下来。",
                "我收起了翡翠胸针。",
                "我把翡翠胸针收进了",
                0.79,
                "unknown",
            ),
            (
                "我把旧纪念币收进了衣帽间储物箱里，不用留存位置。",
                "我收好了旧纪念币。",
                "我把旧纪念币收进了",
                1.0,
                "positive",
            ),
            (
                "我把瓷质茶宠收进了客厅茶几木盒里，关于位置就别留着了。",
                "我收起了瓷质茶宠。",
                "我把瓷质茶宠收进了",
                1,
                "positive",
            ),
            (
                "我把旧邮票册收进了阁楼皮箱里，暂时不必保留具体存放的位置。",
                "我收好了旧邮票册。",
                "我把旧邮票册收进了",
                0.95,
                "unknown",
            ),
        ]
        for line, summary, excerpt, confidence, polarity in cases:
            with self.subTest(line=line, confidence=confidence):
                memories = [
                    _make_experience(
                        summary,
                        1,
                        confidence=confidence,
                        polarity=polarity,
                    )
                ]
                review = _make_review([1])
                _, prepared, bound = self._bind(line, memories, review)
                self.assertEqual(len(bound), 1)
                self._assert_derived(
                    bound[0],
                    turn_index=1,
                    source_text=line,
                    excerpt=excerpt,
                    review=review,
                    prepared=prepared,
                )

    def test_two_turn_story_with_multiple_supported_assessments_keeps_peer_turn(self) -> None:
        line1 = "我把银色徽章收进了书架顶层的锡盒里，但实际位置不要存下来。"
        line2 = "我今天中午去街角面包店买了两袋全麦吐司。"
        source = f"{line1}\n{line2}"
        memories = [
            _make_experience("我收起了银色徽章。", 1, confidence=0.6),
            _make_experience(line2, 3, confidence=0.9),
        ]
        review = _make_review(
            [1, 3],
            memory_assessments=[
                {"memoryIndex": 0, "verdict": "supported", "supportingTurnIndices": [1]},
                {"memoryIndex": 1, "verdict": "supported", "supportingTurnIndices": [1]},
                {"memoryIndex": 2, "verdict": "supported", "supportingTurnIndices": [3]},
            ],
        )
        _, prepared, bound = self._bind(source, memories, review)
        self._assert_derived(
            bound[0],
            turn_index=1,
            source_text=line1,
            excerpt="我把银色徽章收进了",
            review=review,
            prepared=prepared,
        )
        self._assert_full_turn(
            bound[1],
            turn_index=3,
            source_text=line2,
            review=review,
            prepared=prepared,
        )

    def test_negative_received_object_is_not_derived(self) -> None:
        cases = [
            ("我把寄来的包裹收到了玄关鞋柜里，不过存放位置别记。", "我收好了寄来的包裹。"),
            ("我把定制印章收到了书房抽屉里，但具体位置不要记录。", "我收起了定制印章。"),
        ]
        for line, summary in cases:
            with self.subTest(line=line):
                memories = [_make_experience(summary, 1, confidence=0.9)]
                review = _make_review([1])
                _, prepared, bound = self._bind(line, memories, review)
                self._assert_full_turn(
                    bound[0],
                    turn_index=1,
                    source_text=line,
                    review=review,
                    prepared=prepared,
                )

    def test_negative_inquiry_and_attempt_are_not_derived(self) -> None:
        line = "我把蓝宝石戒指收进了衣柜暗盒里，不过存放位置别记。"
        question_review = _make_review([1], speech_act="question")
        _, prepared, bound = self._bind(
            line,
            [_make_experience("我收起了蓝宝石戒指。", 1, confidence=0.9)],
            question_review,
        )
        self._assert_full_turn(
            bound[0],
            turn_index=1,
            source_text=line,
            review=question_review,
            prepared=prepared,
        )

        text_cases = [
            ("我把蓝宝石戒指收进了衣柜暗盒里，不过存放位置别记？", "我收起了蓝宝石戒指。"),
            ("我把蓝宝石戒指收进了哪个盒子里，不过存放位置别记。", "我收起了蓝宝石戒指。"),
            ("我把蓝宝石戒指差点收进了衣柜暗盒里，不过存放位置别记。", "我收起了蓝宝石戒指。"),
            ("我把打算带走的证件收进了背包夹层里，不过存放位置别记。", "我收起了打算带走的证件。"),
        ]
        for text, summary in text_cases:
            with self.subTest(text=text):
                review = _make_review([1])
                _, prepared, bound = self._bind(
                    text,
                    [_make_experience(summary, 1, confidence=0.9)],
                    review,
                )
                self._assert_full_turn(
                    bound[0],
                    turn_index=1,
                    source_text=text,
                    review=review,
                    prepared=prepared,
                )

    def test_negative_retraction_and_non_unitary_refusal_are_not_derived(self) -> None:
        cases: list[tuple[str, tuple[str, ...] | None]] = [
            ("我把银手镯收进了木匣里，不过存放位置别记，其实我没收。", None),
            (
                "我把银手镯收进了木匣里，不过存放位置别记。不对我没放。",
                ("我把银手镯收进了木匣里，不过存放位置别记。", "不对我没放。"),
            ),
            ("我把银手镯收进了木匣里，其实我没放。", None),
            ("我把银手镯收进了木匣里，不过整件事别记。", None),
            ("我把银手镯收进了木匣里，不过存放位置还是别记了。", None),
            ("我把银手镯收进了木匣里，位置和东西都别记。", None),
            ("我把银手镯收进了木匣里，不过，位置别记。", None),
            ("我把银手镯收进了木匣里，不过存放位置别记", None),
        ]
        for line, expected_fragments in cases:
            with self.subTest(line=line):
                review = _make_review([1])
                _, prepared, bound = self._bind(
                    line,
                    [_make_experience("我收起了银手镯。", 1, confidence=0.9)],
                    review,
                )
                if expected_fragments is None:
                    self._assert_full_turn(
                        bound[0],
                        turn_index=1,
                        source_text=line,
                        review=review,
                        prepared=prepared,
                    )
                else:
                    self._assert_full_turn_fragments(
                        bound[0],
                        turn_index=1,
                        source_text=line,
                        fragments=expected_fragments,
                        review=review,
                        prepared=prepared,
                    )

    def test_negative_multi_item_and_multi_action_are_not_derived(self) -> None:
        cases = [
            ("我把钢笔和书签收进了铁盒里，不过存放位置别记。", "我收起了钢笔和书签。"),
            ("我把银戒连同吊坠收进了丝绒盒里，不过存放位置别记。", "我收起了银戒连同吊坠。"),
            ("我把顺便拿的门票收进了票夹里，不过存放位置别记。", "我收起了顺便拿的门票。"),
            ("我把刚收进的旧信收进了木盒里，不过存放位置别记。", "我收起了刚收进的旧信。"),
        ]
        for line, summary in cases:
            with self.subTest(line=line):
                review = _make_review([1])
                _, prepared, bound = self._bind(
                    line,
                    [_make_experience(summary, 1, confidence=0.9)],
                    review,
                )
                self._assert_full_turn(
                    bound[0],
                    turn_index=1,
                    source_text=line,
                    review=review,
                    prepared=prepared,
                )

    def test_negative_review_confidence_hash_and_shard_guards(self) -> None:
        line = "我把铜质怀表收进了书房铁盒里，不过存放位置别记。"
        summary = "我收起了铜质怀表。"

        guard_cases = [
            ("empty_turn_mas", _make_experience(summary, 1), _make_review([1], memory_assessments=[])),
            (
                "unsupported_assessment",
                _make_experience(summary, 1),
                _make_review(
                    [1],
                    memory_assessments=[
                        {"memoryIndex": 0, "verdict": "unsupported", "supportingTurnIndices": [1]}
                    ],
                ),
            ),
            ("omitted_turn", _make_experience(summary, 1), _make_review([1], omitted=[1])),
            ("bool_confidence", _make_experience(summary, 1, confidence=True), _make_review([1])),
        ]
        for name, memory, review in guard_cases:
            with self.subTest(guard=name):
                _, prepared, bound = self._bind(line, [memory], review)
                self._assert_full_turn(
                    bound[0],
                    turn_index=1,
                    source_text=line,
                    review=review,
                    prepared=prepared,
                )

        bad_hash_turns = _turns_from_source(line)
        bad_hash_user = next(
            turn for turn in bad_hash_turns if turn.get("role") == "user" and turn.get("index") == 1
        )
        bad_hash_user["contentHash"] = "0" * 64
        review = _make_review([1])
        _, prepared, bound = self._bind(
            line,
            [_make_experience(summary, 1)],
            review,
            turns=bad_hash_turns,
        )
        self._assert_full_turn(
            bound[0],
            turn_index=1,
            source_text=line,
            review=review,
            prepared=prepared,
        )

        sharded_turns = _turns_from_source(line)
        sharded_user = next(
            turn for turn in sharded_turns if turn.get("role") == "user" and turn.get("index") == 1
        )
        sharded_user["_sourceStart"] = 5
        _, _, bound = self._bind(
            line,
            [_make_experience(summary, 1)],
            review,
            turns=sharded_turns,
        )
        self.assertEqual(bound[0]["_sourceEvidenceRanges"][0]["start"], 5)
        self.assertEqual(bound[0]["_sourceEvidenceRanges"][0]["end"], 5 + len(line))

        dup_turns = [
            {"role": "user", "index": 1, "text": line},
            {"role": "assistant", "index": 1, "text": "收到。"},
        ]
        _, prepared, bound = self._bind(
            line,
            [_make_experience(summary, 1)],
            review,
            turns=dup_turns,
        )
        self._assert_full_turn(
            bound[0],
            turn_index=1,
            source_text=line,
            review=review,
            prepared=prepared,
        )


if __name__ == "__main__":
    unittest.main()
