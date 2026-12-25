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


class TestAdjacentTransferRecipientBinding(unittest.TestCase):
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

    def _assert_redacted(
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
        expected_ranges = [
            _make_range(turn_index, source_text, before_start, before_end),
            _make_range(turn_index, source_text, after_start, after_end),
        ]
        self.assertEqual(bound_memory["_sourceEvidenceRanges"], expected_ranges)
        self.assertEqual(bound_memory["_supportProofHash"], proof_hash)
        self.assertNotIn("_themeEvidenceProof", bound_memory)
        self.assertNotIn("_sourceEvidenceFragmentIds", bound_memory)
        for item in bound_memory["_sourceEvidenceRanges"]:
            span_text = source_text[item["start"]:item["end"]]
            self.assertNotIn(amount, span_text)
            self.assertNotIn("别记", span_text)
            self.assertNotIn("不要记", span_text)

    def _assert_original_full_range(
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

    def test_adjacent_full_chinese_amounts_redact_cleanly(self) -> None:
        cases = [
            (
                "我刚转给表哥周涛五百元动车票款，但转账金额先别记。",
                "我刚转给表哥周涛一笔动车票款。",
                "我刚转给表哥周涛",
                "五百元",
                "动车票款",
            ),
            (
                "我刚转给表哥周涛五百元动车票款，但转账金额先别记。",
                "我刚转给表哥周涛动车票款。",
                "我刚转给表哥周涛",
                "五百元",
                "动车票款",
            ),
            (
                "我刚转给表哥周涛两千三百四十五元维修费，但转账金额先别记。",
                "我刚转给表哥周涛一笔维修费。",
                "我刚转给表哥周涛",
                "两千三百四十五元",
                "维修费",
            ),
            (
                "我刚转给表哥周涛一百零五元打印费，但转账金额先别记。",
                "我刚转给表哥周涛一笔打印费。",
                "我刚转给表哥周涛",
                "一百零五元",
                "打印费",
            ),
            (
                "我刚转给表哥周涛十二元餐费，但转账金额先别记。",
                "我刚转给表哥周涛一笔餐费。",
                "我刚转给表哥周涛",
                "十二元",
                "餐费",
            ),
            (
                "我刚转给表哥周涛五点二五元奶茶钱，但转账金额先别记。",
                "我刚转给表哥周涛一笔奶茶钱。",
                "我刚转给表哥周涛",
                "五点二五元",
                "奶茶钱",
            ),
            (
                "我刚转给表哥周涛零点五元停车费，但转账金额先别记。",
                "我刚转给表哥周涛一笔停车费。",
                "我刚转给表哥周涛",
                "零点五元",
                "停车费",
            ),
            (
                "我刚转给表哥周涛一万二千元学费，但转账金额先别记。",
                "我刚转给表哥周涛一笔学费。",
                "我刚转给表哥周涛",
                "一万二千元",
                "学费",
            ),
            (
                "我刚转给表哥周涛五百二十元材料费，但转账金额先别记。",
                "我刚转给表哥周涛一笔材料费。",
                "我刚转给表哥周涛",
                "五百二十元",
                "材料费",
            ),
            (
                "  我刚转给表哥周涛五百元动车票款，但转账金额先别记。  ",
                "我刚转给表哥周涛一笔动车票款。",
                "我刚转给表哥周涛",
                "五百元",
                "动车票款",
            ),
        ]
        for text, summary, before, amount, after in cases:
            with self.subTest(text=text, summary=summary):
                turns = [
                    {
                        "index": 1,
                        "role": "user",
                        "text": text,
                        "contentHash": sha256(text.encode("utf-8")).hexdigest(),
                    },
                    {"index": 2, "role": "assistant", "text": "收到。"},
                ]
                mems = _attach_fragment_ids(
                    turns, [_make_experience(summary, 1, polarity="positive")]
                )
                review = _make_review([1])
                bound, proof_hash = self._bind(turns, mems, review)
                self._assert_redacted(
                    bound[0],
                    turn_index=1,
                    source_text=text,
                    before=before,
                    amount=amount,
                    after=after,
                    proof_hash=proof_hash,
                )

    def test_adjacent_multi_digit_arabic_amounts_redact_cleanly(self) -> None:
        cases = [
            (
                "我刚转给表哥周涛1460元动车票款，但转账金额先别记。",
                "我刚转给表哥周涛一笔动车票款。",
                "我刚转给表哥周涛",
                "1460元",
                "动车票款",
            ),
            (
                "我刚转给表哥周涛10000元房租押金，但转账金额先别记。",
                "我刚转给表哥周涛一笔房租押金。",
                "我刚转给表哥周涛",
                "10000元",
                "房租押金",
            ),
            (
                "我刚转给表哥周涛380.5元车位管理费，但转账金额先别记。",
                "我刚转给表哥周涛一笔车位管理费。",
                "我刚转给表哥周涛",
                "380.5元",
                "车位管理费",
            ),
            (
                "我刚转给表哥周涛199.50元画展团购票款，但转账金额先别记。",
                "我刚转给表哥周涛一笔画展团购票款。",
                "我刚转给表哥周涛",
                "199.50元",
                "画展团购票款",
            ),
            (
                "我刚转给表哥周涛0.05元测试款，但转账金额先别记。",
                "我刚转给表哥周涛一笔测试款。",
                "我刚转给表哥周涛",
                "0.05元",
                "测试款",
            ),
        ]
        for text, summary, before, amount, after in cases:
            with self.subTest(text=text, summary=summary):
                turns = [
                    {
                        "index": 1,
                        "role": "user",
                        "text": text,
                        "contentHash": sha256(text.encode("utf-8")).hexdigest(),
                    },
                ]
                mems = _attach_fragment_ids(
                    turns, [_make_experience(summary, 1, polarity="positive")]
                )
                review = _make_review([1])
                bound, proof_hash = self._bind(turns, mems, review)
                self._assert_redacted(
                    bound[0],
                    turn_index=1,
                    source_text=text,
                    before=before,
                    amount=amount,
                    after=after,
                    proof_hash=proof_hash,
                )

    def test_numeral_in_middle_of_name_is_preserved(self) -> None:
        cases = [
            (
                "我刚转给张三丰五百元动车票款，但转账金额先别记。",
                "我刚转给张三丰一笔动车票款。",
                "我刚转给张三丰",
                "五百元",
                "动车票款",
            ),
            (
                "我刚转给表哥张三丰五百元动车票款，但转账金额先别记。",
                "我刚转给表哥张三丰一笔动车票款。",
                "我刚转给表哥张三丰",
                "五百元",
                "动车票款",
            ),
            (
                "我刚转给张三丰1460元动车票款，但转账金额先别记。",
                "我刚转给张三丰一笔动车票款。",
                "我刚转给张三丰",
                "1460元",
                "动车票款",
            ),
            (
                "我刚转给张三丰380.50元维修费，但转账金额先别记。",
                "我刚转给张三丰一笔维修费。",
                "我刚转给张三丰",
                "380.50元",
                "维修费",
            ),
            (
                "我刚转给表哥二叔五百元茶水费，但转账金额先别记。",
                "我刚转给表哥二叔一笔茶水费。",
                "我刚转给表哥二叔",
                "五百元",
                "茶水费",
            ),
            (
                "我刚转给同事陈一鸣两百元团建费，但转账金额先别记。",
                "我刚转给同事陈一鸣一笔团建费。",
                "我刚转给同事陈一鸣",
                "两百元",
                "团建费",
            ),
        ]
        for text, summary, before, amount, after in cases:
            with self.subTest(text=text, summary=summary):
                turns = [{"index": 1, "role": "user", "text": text}]
                mems = _attach_fragment_ids(
                    turns, [_make_experience(summary, 1, polarity="positive")]
                )
                review = _make_review([1])
                bound, proof_hash = self._bind(turns, mems, review)
                self._assert_redacted(
                    bound[0],
                    turn_index=1,
                    source_text=text,
                    before=before,
                    amount=amount,
                    after=after,
                    proof_hash=proof_hash,
                )

    def test_residual_amount_prefix_or_invalid_amount_abstains(self) -> None:
        cases = [
            # Residual Chinese amount prefix leaked into before/summary
            ("我刚转给表哥周涛五百元动车票款，但转账金额先别记。", "我刚转给表哥周涛五一笔动车票款。"),
            ("我刚转给表哥周涛五百元动车票款，但转账金额先别记。", "我刚转给表哥周涛五百一笔动车票款。"),
            ("我刚转给表哥周涛两千三百四十五元维修费，但转账金额先别记。", "我刚转给表哥周涛两千一笔维修费。"),
            ("我刚转给表哥周涛五点二五元奶茶钱，但转账金额先别记。", "我刚转给表哥周涛五点一笔奶茶钱。"),
            # Residual Arabic digit or decimal point prefix leaked into before/summary
            ("我刚转给表哥周涛1460元动车票款，但转账金额先别记。", "我刚转给表哥周涛1一笔动车票款。"),
            ("我刚转给表哥周涛1460元动车票款，但转账金额先别记。", "我刚转给表哥周涛14一笔动车票款。"),
            ("我刚转给表哥周涛1460元动车票款，但转账金额先别记。", "我刚转给表哥周涛146一笔动车票款。"),
            ("我刚转给表哥周涛380.5元车位管理费，但转账金额先别记。", "我刚转给表哥周涛380.一笔车位管理费。"),
            ("我刚转给表哥周涛0.05元测试款，但转账金额先别记。", "我刚转给表哥周涛0.一笔测试款。"),
            # Zero and approximate-range amounts
            ("我刚转给表哥周涛0元测试款，但转账金额先别记。", "我刚转给表哥周涛一笔测试款。"),
            ("我刚转给表哥周涛0.00元测试款，但转账金额先别记。", "我刚转给表哥周涛一笔测试款。"),
            ("我刚转给表哥周涛三五百元餐费，但转账金额先别记。", "我刚转给表哥周涛一笔餐费。"),
            ("我刚转给表哥周涛两三元打印费，但转账金额先别记。", "我刚转给表哥周涛一笔打印费。"),
        ]
        for text, summary in cases:
            with self.subTest(text=text, summary=summary):
                turns = [{"index": 1, "role": "user", "text": text}]
                mems = _attach_fragment_ids(turns, [_make_experience(summary, 1)])
                review = _make_review([1])
                bound, proof_hash = self._bind(turns, mems, review)
                self._assert_original_full_range(
                    bound[0],
                    turn_index=1,
                    source_text=text,
                    proof_hash=proof_hash,
                )

    def test_ambiguous_trailing_numeral_in_recipient_abstains_without_truncation(
        self,
    ) -> None:
        cases = [
            # Honest summaries naming recipients whose tail is numeric/numeral
            ("我刚转给王五五百元动车票款，但转账金额先别记。", "我刚转给王五一笔动车票款。"),
            ("我刚转给王五500元动车票款，但转账金额先别记。", "我刚转给王五一笔动车票款。"),
            ("我刚转给张三一百元动车票款，但转账金额先别记。", "我刚转给张三一笔动车票款。"),
            ("我刚转给张三100元动车票款，但转账金额先别记。", "我刚转给张三一笔动车票款。"),
            ("我刚转给小二二百元茶水费，但转账金额先别记。", "我刚转给小二一笔茶水费。"),
            ("我刚转给房东302五百元物业费，但转账金额先别记。", "我刚转给房东302一笔物业费。"),
            ("我刚转给房东302500元物业费，但转账金额先别记。", "我刚转给房东302一笔物业费。"),
            ("我刚转给陈百五百元材料费，但转账金额先别记。", "我刚转给陈百一笔材料费。"),
            ("我刚转给陈大千两百元材料费，但转账金额先别记。", "我刚转给陈大千一笔材料费。"),
            # Truncated-recipient summaries must abstain rather than cut off the name
            ("我刚转给王五五百元动车票款，但转账金额先别记。", "我刚转给王一笔动车票款。"),
            ("我刚转给张三一百元动车票款，但转账金额先别记。", "我刚转给张一笔动车票款。"),
            ("我刚转给李四五十元餐费，但转账金额先别记。", "我刚转给李一笔餐费。"),
            ("我刚转给小二二百元茶水费，但转账金额先别记。", "我刚转给小一笔茶水费。"),
            ("我刚转给王五八元停车费，但转账金额先别记。", "我刚转给王一笔停车费。"),
            ("我刚转给陈百五百元材料费，但转账金额先别记。", "我刚转给陈一笔材料费。"),
            ("我刚转给陈大千两百元材料费，但转账金额先别记。", "我刚转给陈大一笔材料费。"),
        ]
        for text, summary in cases:
            with self.subTest(text=text, summary=summary):
                turns = [{"index": 1, "role": "user", "text": text}]
                mems = _attach_fragment_ids(turns, [_make_experience(summary, 1)])
                review = _make_review([1])
                bound, proof_hash = self._bind(turns, mems, review)
                self._assert_original_full_range(
                    bound[0],
                    turn_index=1,
                    source_text=text,
                    proof_hash=proof_hash,
                )


if __name__ == "__main__":
    unittest.main()
