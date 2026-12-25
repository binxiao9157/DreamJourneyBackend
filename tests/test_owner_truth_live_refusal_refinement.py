"""Safety tests for hierarchical location refusal veto and refusal-safe chunk splitting."""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
from typing import Any
import unittest

from app.async_effects.owner_truth_candidate_extraction_worker import (
    ModelAssistedOwnerTruthLiveConversationExtractor,
)
from app.services.owner_truth_live_memory_contract_errors import LiveMemoryContractFailure
from app.services.owner_truth_live_memory_support import (
    LIVE_MEMORY_SUPPORT_SCHEMA_VERSION,
    build_live_memory_evidence_catalog,
    has_explicit_refusal_for_split,
    is_standalone_refusal_turn_for_split,
    validate_live_memory_support_with_coverage,
)

_HERE = Path(__file__).resolve().parent


_SPLIT_CHUNK = ModelAssistedOwnerTruthLiveConversationExtractor._split_chunk_for_refinement


def _user(index: int, text: str) -> dict[str, Any]:
    return {"index": index, "role": "user", "text": text}


def _assistant(index: int, text: str = "我听到了。") -> dict[str, Any]:
    return {"index": index, "role": "assistant", "text": text}


def _frags(turns: list[dict[str, Any]]) -> list[str]:
    return [item["evidenceId"] for item in build_live_memory_evidence_catalog(turns)]


def _draft(
    text: str,
    indices: list[int],
    *,
    fragments: list[str] | None = None,
    frag_key: str = "_sourceEvidenceFragmentIds",
    atom: str | None = None,
    kind: str = "experience",
) -> dict[str, Any]:
    field = {"experience": "summary", "knowledge": "claim", "emotion": "label"}[kind]
    result: dict[str, Any] = {
        "memoryKind": kind,
        field: text,
        "sourceTurnIndices": list(indices),
    }
    if fragments is not None:
        result[frag_key] = list(fragments)
    if atom is not None:
        result["_atomIds"] = [atom]
    return result


def _review(
    turns: list[dict[str, Any]],
    supporting: list[list[int]],
    *,
    acts: dict[int, str] | None = None,
    atoms: list[str] | None = None,
) -> dict[str, Any]:
    acts = acts or {}
    result: dict[str, Any] = {
        "schemaVersion": LIVE_MEMORY_SUPPORT_SCHEMA_VERSION,
        "turnAssessments": [
            {"turnIndex": turn["index"], "speechAct": acts.get(turn["index"], "assertion")}
            for turn in turns
            if turn.get("role") == "user"
        ],
        "memoryAssessments": [
            {
                "memoryIndex": index,
                "verdict": "supported",
                "supportingTurnIndices": list(indices),
            }
            for index, indices in enumerate(supporting)
        ],
        "omittedFactBearingTurnIndices": [],
    }
    if atoms is not None:
        result["responsibilityAtomIds"] = list(atoms)
        result["omittedOwnedAtomIds"] = []
    return result


class RefusalSafetyTests(unittest.TestCase):
    def _validate(
        self,
        turns: list[dict[str, Any]],
        memories: list[dict[str, Any]],
        supporting: list[list[int]],
        **kwargs: Any,
    ) -> list[dict[str, Any]]:
        proof = kwargs.pop("proof", None) or _review(turns, supporting)
        proof_before = deepcopy(proof)
        memories_before = deepcopy(memories)
        try:
            kept, assessments = validate_live_memory_support_with_coverage(
                turns=turns,
                memories=memories,
                review=proof,
                **kwargs,
            )
            self.assertEqual(assessments, proof_before["turnAssessments"])
            return kept
        finally:
            self.assertEqual(proof, proof_before)
            self.assertEqual(memories, memories_before)

    def test_cases_json_real_receipts_and_fragment_ids(self) -> None:
        cases = json.loads((_HERE / "owner_truth_live_refusal_steps.json").read_text(encoding="utf-8"))
        real4 = json.loads((_HERE / "owner_truth_live_refusal_normalized.json").read_text(encoding="utf-8"))
        self.assertEqual(len(cases), 10)

        turns = cases[0]["input"]
        catalog = build_live_memory_evidence_catalog(turns)
        self.assertEqual(len(catalog), 2)
        frag_0, frag_1 = catalog[0]["evidenceId"], catalog[1]["evidenceId"]
        self.assertEqual(cases[0]["memories"][0]["evidenceFragmentIds"], [frag_0])
        self.assertEqual(cases[0]["memories"][1]["evidenceFragmentIds"], [frag_1])
        self.assertEqual(cases[8]["memories"][0]["evidenceFragmentIds"], [frag_0])
        self.assertEqual(cases[8]["memories"][1]["evidenceFragmentIds"], [frag_1])
        self.assertEqual(real4["memories"][0]["_sourceEvidenceFragmentIds"], [frag_0])
        self.assertEqual(real4["memories"][1]["_sourceEvidenceFragmentIds"], [frag_1])

        # Original review already rejected turn 3 draft.
        with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
            validate_live_memory_support_with_coverage(
                turns=turns,
                memories=cases[0]["memories"],
                review=cases[1],
            )

        # New receipt keeps only inner container ("纸盒里") and review falsely says supported.
        with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
            validate_live_memory_support_with_coverage(
                turns=turns,
                memories=cases[8]["memories"],
                review=cases[9],
            )

        # With a safe locationless draft present, only the unsafe inner-container draft is dropped.
        safe_whistle = _draft(
            "我收好了奶奶留下的铜哨。",
            [3],
            fragments=[frag_1],
            frag_key="evidenceFragmentIds",
        )
        mems_with_safe = [*deepcopy(cases[8]["memories"]), safe_whistle]
        proof_with_safe = deepcopy(cases[9])
        proof_with_safe["memoryAssessments"].append(
            {"memoryIndex": 2, "verdict": "supported", "supportingTurnIndices": [3]}
        )
        kept = self._validate(turns, mems_with_safe, [[1], [3], [3]], proof=proof_with_safe)
        self.assertEqual(kept, [cases[8]["memories"][0], safe_whistle])
        self.assertEqual(kept[0]["evidenceFragmentIds"], [frag_0])
        self.assertEqual(kept[1]["evidenceFragmentIds"], [frag_1])

        # Prefix fragment ("客厅") from cases[6] must be vetoed against the real un-split turn 3.
        turn3_turns = cases[4]["input"]
        turn3_frags = _frags(turn3_turns)
        self.assertEqual(len(turn3_frags), 1)
        prefix_draft = deepcopy(cases[6]["memories"][0])
        prefix_draft["evidenceFragmentIds"] = list(turn3_frags)
        with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
            self._validate(turn3_turns, [prefix_draft], [[3]])

        # Multi-turn batch still splits cleanly into turn 1 and turn 3, then single-turn refusal stops splitting.
        split = _SPLIT_CHUNK(turns)
        self.assertIsNotNone(split)
        left, right = split
        self.assertEqual([t["index"] for t in left if t["role"] == "user"], [1])
        self.assertEqual([t["index"] for t in right if t["role"] == "user"], [3])
        self.assertIsNone(_SPLIT_CHUNK(right))

    def test_hierarchy_levels_vetoed_with_independent_stories(self) -> None:
        source = "我把爷爷送的玉坠放进了书房博古架底层的木匣里，不过存放位置别记。"
        turns = [_user(0, source)]
        frags = _frags(turns)
        self.assertEqual(len(frags), 1)

        bad_drafts = (
            "我把爷爷送的玉坠放进了书房博古架底层的木匣里。",
            "我把爷爷送的玉坠放进了书房。",
            "我把爷爷送的玉坠放进了书房博古架。",
            "我把爷爷送的玉坠放进了博古架底层。",
            "我把爷爷送的玉坠放进了木匣里。",
            "我把爷爷送的玉坠放进了木匣。",
            "我把爷爷送的玉坠放进了书房的木匣里。",
            "我把玉坠放进了木匣里。",
            "我把爷爷送的玉坠收进了木匣内。",
        )
        safe_drafts = (
            _draft("我收起了爷爷送的玉坠。", [0], fragments=frags),
            _draft("我收好了爷爷送的玉坠。", [0], fragments=frags),
            _draft("我把爷爷送的玉坠收好了。", [0], fragments=frags),
            _draft("我把爷爷送的玉坠收起来了。", [0], fragments=frags),
            _draft("玉坠是爷爷送的。", [0], fragments=frags, kind="knowledge"),
        )
        for bad_text in bad_drafts:
            with self.subTest(bad_text=bad_text):
                bad = _draft(bad_text, [0], fragments=frags)
                kept = self._validate(
                    turns,
                    [bad, *safe_drafts],
                    [[0]] * (1 + len(safe_drafts)),
                )
                self.assertEqual(kept, list(safe_drafts))
                for item in kept:
                    self.assertEqual(item["_sourceEvidenceFragmentIds"], frags)
                with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
                    self._validate(turns, [bad], [[0]])

        # Second independent story with surface placement ("搁在...上").
        card_turns = [_user(2, "昨晚我把备用门禁卡搁在玄关鞋柜上了，存放位置不要记。")]
        card_frags = _frags(card_turns)
        self.assertEqual(len(card_frags), 1)
        card_safe = _draft("我收好了备用门禁卡。", [2], fragments=card_frags)
        for bad_text in (
            "昨晚我把备用门禁卡搁在玄关。",
            "我把备用门禁卡放在鞋柜上。",
            "我把备用门禁卡搁在玄关鞋柜。",
        ):
            with self.subTest(card_bad=bad_text):
                card_bad = _draft(bad_text, [2], fragments=card_frags)
                self.assertEqual(
                    self._validate(card_turns, [card_bad, card_safe], [[2], [2]]),
                    [card_safe],
                )

        # Unrelated placement in another sentence of the same turn is preserved by fragment ID.
        mixed = [
            _user(
                0,
                "我把雨伞靠在阳台门后。我把爷爷送的玉坠放进了书房博古架底层的木匣里，不过存放位置别记。",
            )
        ]
        mixed_frags = _frags(mixed)
        self.assertEqual(len(mixed_frags), 2)
        umbrella = _draft("我把雨伞靠在阳台门后。", [0], fragments=[mixed_frags[0]])
        bad_jade = _draft("我把爷爷送的玉坠放进了木匣里。", [0], fragments=[mixed_frags[1]])
        safe_jade = _draft("我收好了爷爷送的玉坠。", [0], fragments=[mixed_frags[1]])
        kept_mixed = self._validate(mixed, [umbrella, bad_jade, safe_jade], [[0], [0], [0]])
        self.assertEqual(kept_mixed, [umbrella, safe_jade])
        self.assertEqual(kept_mixed[0]["_sourceEvidenceFragmentIds"], [mixed_frags[0]])
        self.assertEqual(kept_mixed[1]["_sourceEvidenceFragmentIds"], [mixed_frags[1]])

    def test_hierarchy_negative_guards_and_scopes(self) -> None:
        cases = (
            # Opposite direction suffixes / outside / unrelated place
            ("昨晚我把备用门禁卡搁在玄关鞋柜上了，存放位置不要记。", "我把备用门禁卡搁在玄关鞋柜下。"),
            ("昨晚我把备用门禁卡搁在玄关鞋柜上了，存放位置不要记。", "我把备用门禁卡搁在鞋柜下。"),
            ("我把爷爷送的玉坠放进了书房博古架底层的木匣里，不过存放位置别记。", "我把爷爷送的玉坠放进了木匣外。"),
            ("我把爷爷送的玉坠放进了书房博古架底层的木匣里，不过存放位置别记。", "我把爷爷送的玉坠放进了书房外。"),
            ("我把爷爷送的玉坠放进了书房博古架底层的木匣里，不过存放位置别记。", "我把爷爷送的玉坠放进了卧室。"),
            # Non-self paraphrase, reported speech, quotes, conditionals, reversals, questions
            ("我把爷爷送的玉坠放进了书房博古架底层的木匣里，不过存放位置别记。", "玉坠在木匣里。"),
            ("同事说，我把爷爷送的玉坠放进了书房博古架底层的木匣里，不过存放位置别记。", "我把爷爷送的玉坠放进了木匣里。"),
            ("“我把爷爷送的玉坠放进了书房博古架底层的木匣里，不过存放位置别记。”", "我把爷爷送的玉坠放进了木匣里。"),
            ("如果家里来客人，我把爷爷送的玉坠放进了书房博古架底层的木匣里，不过存放位置别记。", "我把爷爷送的玉坠放进了木匣里。"),
            ("我把爷爷送的玉坠放进了书房博古架底层的木匣里，不过存放位置别记，算了还是记一下吧。", "我把爷爷送的玉坠放进了木匣里。"),
            ("我把爷爷送的玉坠放进了书房博古架底层的木匣里，不过存放位置别记吗？", "我把爷爷送的玉坠放进了木匣里。"),
            # Ambiguous duplicate head noun when draft shortens object
            ("我之前买过一个玉坠。我把爷爷送的玉坠放进了书房博古架底层的木匣里，不过存放位置别记。", "我把玉坠放进了木匣里。"),
            # Multi-object and non-self actor
            ("我把玉坠和手链放进了书房博古架底层的木匣里，不过存放位置别记。", "我把玉坠和手链放进了木匣里。"),
            ("弟弟把爷爷送的玉坠放进了书房博古架底层的木匣里，不过存放位置别记。", "弟弟把爷爷送的玉坠放进了木匣里。"),
        )
        for text, claim in cases:
            with self.subTest(text=text, claim=claim):
                turns = [_user(0, text)]
                frags = _frags(turns)
                draft = _draft(claim, [0], fragments=frags)
                self.assertEqual(self._validate(turns, [draft], [[0]]), [draft])

        # Atom-scoped and projected validations remain untouched.
        turns = [_user(0, "我把爷爷送的玉坠放进了书房博古架底层的木匣里，不过存放位置别记。")]
        frags = _frags(turns)
        atom_mem = _draft("我把爷爷送的玉坠放进了木匣里。", [0], fragments=frags, atom="a1")
        self.assertEqual(
            self._validate(
                turns,
                [atom_mem],
                [[0]],
                proof=_review(turns, [[0]], atoms=["a1"]),
                responsibility_atom_ids=["a1"],
            ),
            [atom_mem],
        )
        projected_mem = _draft("我把爷爷送的玉坠放进了木匣里。", [7], fragments=frags)
        self.assertEqual(
            self._validate(
                turns,
                [projected_mem],
                [[0]],
                source_index_by_projected_index={0: 7},
            ),
            [projected_mem],
        )

    def test_split_blocks_single_sentence_refusal_fallback(self) -> None:
        single_sentences = (
            "我把奶奶留下的铜哨收进了客厅矮柜的纸盒里，存放位置不要记。",
            "我把爷爷送的玉坠放进了书房博古架底层的木匣里，不过存放位置别记。",
            "我把护照放进了书房抽屉里，护照的存放位置别记。",
            "我前天给赵师傅转了780元修琴尾款，不过转账金额别记。",
            "我昨天去了杭州，不过我把这句话收回来。",
            "我昨天签了合同，不过合同日期不要记。",
        )
        for text in single_sentences:
            with self.subTest(text=text):
                self.assertTrue(has_explicit_refusal_for_split(text))
                self.assertIsNone(_SPLIT_CHUNK([_user(1, text), _assistant(2)]))

    def test_split_keeps_standalone_refusal_attached(self) -> None:
        two_turn_pairs = (
            ("我把爷爷送的玉坠放进了木匣里。", "不过存放位置别记。"),
            ("我前天给赵师傅转了780元修琴尾款。", "不过转账金额别记。"),
            ("我上周三去医院做了复查。", "不过时间别记。"),
            ("我昨天晚上和老张吃了饭。", "不过这件事不要记。"),
            ("我昨天去办了新电话卡。", "不过，刚才那个号码别记。"),
            ("我把护照放进了抽屉里。", "不过存放位置别记。另外我明天出差。"),
        )
        for first, second in two_turn_pairs:
            with self.subTest(first=first, second=second):
                self.assertTrue(is_standalone_refusal_turn_for_split(second))
                self.assertIsNone(_SPLIT_CHUNK([_user(0, first), _assistant(1), _user(2, second)]))

        # 4 user turns where midpoint (user 2) is a standalone refusal referencing user 1.
        four_turn = [
            _user(0, "我前天去图书馆借了两本书。"),
            _user(1, "我把爷爷送的玉坠放进了木匣里。"),
            _user(2, "不过存放位置别记。"),
            _user(3, "晚上我和朋友吃了面条。"),
        ]
        left, right = _SPLIT_CHUNK(four_turn)
        left_ids = [t["index"] for t in left if t["role"] == "user"]
        right_ids = [t["index"] for t in right if t["role"] == "user"]
        self.assertTrue(
            (1 in left_ids and 2 in left_ids) or (1 in right_ids and 2 in right_ids)
        )

        # Single user turn with 2 sentences: fact + standalone refusal must not be split.
        self.assertIsNone(
            _SPLIT_CHUNK([_user(0, "我把护照放进了书房抽屉里。不过存放位置别记。")])
        )

        # Single user turn with 4 sentences: midpoint sentence is standalone refusal.
        chunk_4sent = [
            _user(
                0,
                "我交了水费。我把护照放进了书房抽屉里。不过存放位置别记。我晚上看了电影。",
            )
        ]
        s_left, s_right = _SPLIT_CHUNK(chunk_4sent)
        self.assertIn("我把护照放进了书房抽屉里。", s_right[0]["text"])
        self.assertIn("不过存放位置别记。", s_right[0]["text"])

    def test_split_preserves_recovery_without_refusal(self) -> None:
        # Large multi-turn batch without refusal splits evenly at midpoint.
        batch = [_user(i, f"我第{i}天去公园散步并记录了天气。") for i in range(12)]
        left, right = _SPLIT_CHUNK(batch)
        self.assertEqual(len(left), 6)
        self.assertEqual(len(right), 6)

        # Dense multi-sentence single turn without refusal splits evenly and tracks _sourceStart.
        sentences = [f"我周{ch}去了社区活动室。" for ch in "一二三四五六"]
        dense_text = "".join(sentences)
        d_left, d_right = _SPLIT_CHUNK([_user(0, dense_text)])
        self.assertEqual(d_left[0]["text"], "".join(sentences[:3]))
        self.assertEqual(d_right[0]["text"], "".join(sentences[3:]))
        self.assertEqual(d_left[0]["_sourceStart"], 0)
        self.assertEqual(d_right[0]["_sourceStart"], len(d_left[0]["text"]))

        # Long single sentence without refusal still falls back to midpoint split.
        long_sent = "我前天去了北京参加学术会议然后和老同学吃了晚餐最后坐高铁回家整理了会议纪要。"
        self.assertFalse(has_explicit_refusal_for_split(long_sent))
        l_left, l_right = _SPLIT_CHUNK([_user(0, long_sent)])
        self.assertEqual(l_left[0]["text"] + l_right[0]["text"], long_sent)
        self.assertEqual(l_right[0]["_sourceStart"], len(l_left[0]["text"]))

        # Non-refusal expressions remain splittable.
        for non_refusal in (
            "我昨天去书店买了一本小说，不过我不记得书名了。",
            "我前天给老林寄了一箱苹果，不过别忘了记下快递单号。",
            "我明天要去参加培训，我不用存钱。",
            "我把钥匙放进了抽屉，别记错位置。",
            "“我把爷爷送的玉坠放进了木匣里，不过存放位置别记。”",
        ):
            with self.subTest(non_refusal=non_refusal):
                self.assertFalse(has_explicit_refusal_for_split(non_refusal))
                self.assertIsNotNone(_SPLIT_CHUNK([_user(0, non_refusal)]))

    def test_accuracy_reminders_do_not_mask_mixed_refusals(self) -> None:
        accuracy_reminders = (
            "我把门卡放在了书桌上，别记错位置。",
            "我把证件收进了文件夹，不要记错位置。",
            "我把眼镜搁在了床头，别记漏位置。",
            "我把票据放进了信封，不要记漏存放位置。",
            "我把耳机放进了口袋，别记反位置。",
            "我把备忘录夹进了本子，别记混位置。",
            "我把雨具挂在了门边，别记录错位置。",
            "我把充电器收进了背包，别记下错位置。",
            "我把合同放进了文件袋，别留存错的位置。",
            "我把卡片放进了钱包，别存下来错的位置。",
            "我把围巾挂在了衣帽架，别记错它的位置。",
            "我把工具放进了储物箱，别记错具体位置。",
            "我把笔记本搁在了茶几上，别记错放在哪。",
            "我把文件存进了柜子，别记错别的位置。",
            "我把行李放在了走廊，别记不清位置。",
            "我把资料归进了档案盒，别记不准位置。",
            "我把票根塞进了册子，请别再记错位置。",
            "我把发票放进了盒子，不过别记错位置。",
            "我把样品收进了托盘，别记偏位置。",
            "我把账单折进了口袋，别记错了位置。",
            "我把收据放进了包里，别记漏了位置。",
            "我把证件放进了夹层，别记乱顺序。",
            "我把收据放进了抽屉，别记错。",
            "我把收据放进了抽屉，别记漏。",
        )
        for text in accuracy_reminders:
            with self.subTest(accuracy=text):
                self.assertFalse(has_explicit_refusal_for_split(text))
                self.assertIsNotNone(_SPLIT_CHUNK([_user(0, text)]))

        for standalone in (
            "别记错位置。",
            "不要记错位置。",
            "别记漏位置。",
            "不过，别记错位置。",
            "请别记错具体位置。",
            "别记录错位置。",
        ):
            with self.subTest(standalone=standalone):
                self.assertFalse(is_standalone_refusal_turn_for_split(standalone))
                self.assertFalse(has_explicit_refusal_for_split(standalone))

        mixed_refusals = (
            "我把证件放进了文件夹，别记错位置，不过存放位置别记。",
            "我把门卡放在了书桌上，不要记错时间，但存放位置不要记。",
            "我把票据放进了信封，别记漏内容，不过别记它放在哪。",
            "我把耳机放进了口袋，别记错颜色，另外我把这句话收回。",
            "我昨天转了500元，别记错日期，不过转账金额别记。",
            "我把卡片放进了钱包，别记错位置，不过，别记存放位置。",
            "我把文件存进了柜子，别记错位置，不过别记密码。",
            "别记错位置但别记存放位置。",
            "别记错位置不过存放位置别记。",
            "别记错但别记。",
        )
        for text in mixed_refusals:
            with self.subTest(mixed=text):
                self.assertTrue(has_explicit_refusal_for_split(text))
                self.assertIsNone(_SPLIT_CHUNK([_user(1, text), _assistant(2)]))

        genuine_refusals = (
            "我把书放进了袋子，别记偏好。",
            "我昨天考了试，别记成绩。",
            "我买了材料，别记成本。",
            "我出了趟差，别记差旅费。",
            "我去了趟医院，别记丢脸的事。",
            "我把卡片放进了盒子里，别记录位置。",
            "我把票据放进了抽屉里，别记下位置。",
            "我把文件放进了柜子里，别留存位置。",
            "我把证件放进了包里，别存下来位置。",
            "不过，别记存放位置。",
        )
        for text in genuine_refusals:
            with self.subTest(genuine=text):
                self.assertTrue(has_explicit_refusal_for_split(text))
                self.assertIsNone(_SPLIT_CHUNK([_user(1, text), _assistant(2)]))


if __name__ == "__main__":
    unittest.main()
