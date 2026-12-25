"""Local isolation tests for explicit location refusals and adjacent withdrawals."""
from copy import deepcopy
import unittest

from app.services.owner_truth_live_memory_contract_errors import LiveMemoryContractFailure
from app.services.owner_truth_live_memory_support import (
    LIVE_MEMORY_SUPPORT_SCHEMA_VERSION,
    build_live_memory_evidence_catalog,
    validate_live_memory_support_with_coverage,
)


def user(index, text):
    return {"index": index, "role": "user", "text": text}


def draft(text, indices, *, fragments=None, atom=None, kind="experience"):
    field = {"experience": "summary", "knowledge": "claim", "emotion": "label"}[kind]
    result = {"memoryKind": kind, field: text, "sourceTurnIndices": indices}
    if fragments is not None:
        result["_sourceEvidenceFragmentIds"] = fragments
    if atom is not None:
        result["_atomIds"] = [atom]
    return result


def review(turns, supporting, *, acts=None, atoms=None):
    acts = acts or {}
    result = {
        "schemaVersion": LIVE_MEMORY_SUPPORT_SCHEMA_VERSION,
        "turnAssessments": [
            {"turnIndex": turn["index"], "speechAct": acts.get(turn["index"], "assertion")}
            for turn in turns
        ],
        "memoryAssessments": [
            {"memoryIndex": index, "verdict": "supported", "supportingTurnIndices": indices}
            for index, indices in enumerate(supporting)
        ],
        "omittedFactBearingTurnIndices": [],
    }
    if atoms is not None:
        result.update(responsibilityAtomIds=atoms, omittedOwnedAtomIds=[])
    return result


class ExplicitWithdrawalTests(unittest.TestCase):
    def validate(self, turns, memories, supporting, **kwargs):
        proof = kwargs.pop("proof", None) or review(turns, supporting)
        proof_before = deepcopy(proof)
        memories_before = deepcopy(memories)
        try:
            kept, assessments = validate_live_memory_support_with_coverage(
                turns=turns, memories=memories, review=proof, **kwargs
            )
            self.assertEqual(assessments, proof_before["turnAssessments"])
            return kept
        finally:
            self.assertEqual(proof, proof_before)
            self.assertEqual(memories, memories_before)

    def test_refused_location_multi_fragment_unselected_isolates_only_wrong_draft(self):
        scenarios = (
            (
                "今天我领了门卡。它现在放在前台。雨衣挂在阳台。门卡的位置别记。",
                "门卡在前台。",
                "雨衣挂在阳台。",
                "今天我领了门卡。",
                "experience",
            ),
            (
                "我整理了护照。我把护照放进书柜夹层。登机牌在茶几上。不要记护照的位置。",
                "我把护照放进书柜夹层。",
                "登机牌在茶几上。",
                "我整理了护照。",
                "experience",
            ),
            (
                "药盒是昨天买回来的。我把药盒留在电视柜里。茶罐放在灶台边。药盒的位置不留。",
                "药盒的位置在电视柜里。",
                "茶罐放在灶台边。",
                "药盒是昨天买回来的。",
                "knowledge",
            ),
            (
                "不要把折叠伞的位置留着。折叠伞放在门后。雨靴在玄关。我擦了折叠伞。",
                "折叠伞放在门后。",
                "雨靴在玄关。",
                "我擦了折叠伞。",
                "experience",
            ),
            (
                "我刚拿到耳机盒。它位于床头盒里。票据和铅笔都在抽屉。耳机盒放在哪儿别记。",
                "耳机盒位于床头盒里。",
                "票据和铅笔都在抽屉。",
                "我刚拿到耳机盒。",
                "experience",
            ),
            (
                "账本和印章都在铁箱里。印章是铜的。别把账本的位置记下来。",
                "账本和印章都在铁箱里。",
                "印章是铜的。",
                "印章是铜的。",
                "knowledge",
            ),
        )
        for text, wrong, other_loc, other_act, kind in scenarios:
            with self.subTest(text=text):
                turns = [user(0, text)]
                frags = [item["evidenceId"] for item in build_live_memory_evidence_catalog(turns)]
                self.assertGreaterEqual(len(frags), 3)
                # Wrong location draft combines first two fragments while the refusal fragment is unselected.
                wrong_draft = draft(wrong, [0], fragments=frags[:2], kind=kind)
                other_draft = draft(other_loc, [0], fragments=[frags[1]])
                act_draft = draft(other_act, [0], fragments=[frags[0]])
                kept = self.validate(
                    turns, [wrong_draft, other_draft, act_draft], [[0], [0], [0]]
                )
                self.assertEqual(kept, [other_draft, act_draft])

    def test_refused_location_preserves_other_object_and_same_object_actions(self):
        turns = [
            user(
                0,
                "门卡套子在前台。备用门卡在前台。我把门卡擦干净了。我把门卡收好了。门卡是蓝色的。我把门卡借给了同事。我在门卡旁边等他。门卡的位置别记。",
            )
        ]
        frags = [item["evidenceId"] for item in build_live_memory_evidence_catalog(turns)]
        memories = [
            draft("门卡套子在前台。", [0], fragments=[frags[0]]),
            draft("备用门卡在前台。", [0], fragments=[frags[1]]),
            draft("我把门卡擦干净了。", [0], fragments=[frags[2]]),
            draft("我把门卡收好了。", [0], fragments=[frags[3]]),
            draft("门卡是蓝色的。", [0], fragments=[frags[4]]),
            draft("我把门卡借给了同事。", [0], fragments=[frags[5]]),
            draft("我在门卡旁边等他。", [0], fragments=[frags[6]]),
        ]
        self.assertEqual(self.validate(turns, memories, [[0]] * len(memories)), memories)

    def test_refused_location_does_not_touch_ambiguous_pronoun_or_non_refusal(self):
        for text, expr in (
            ("门卡放在前台。门卡的位置别记。它放在前台。", "它放在前台。"),
            ("门卡放在前台。门卡的位置别记错。", "门卡放在前台。"),
            ("门卡放在前台。门卡的位置别记漏。", "门卡放在前台。"),
            ("钥匙放在门后。我把钥匙放在门卡旁边。门卡的位置别记。", "我把钥匙放在门卡旁边。"),
        ):
            with self.subTest(text=text):
                turns = [user(0, text)]
                memories = [draft(expr, [0])]
                self.assertEqual(self.validate(turns, memories, [[0]]), memories)

    def test_refused_location_sole_draft_fails_explicitly(self):
        for text, wrong in (
            ("门卡放在前台。门卡的位置别记。", "门卡在前台。"),
            ("昨天我把药盒留在窗台。药盒的位置不要留。", "昨天我把药盒留在窗台。"),
            ("别记护照的位置。护照在夹层里。", "护照在夹层里。"),
        ):
            with self.subTest(text=text):
                turns = [user(0, text)]
                memories = [draft(wrong, [0])]
                proof = review(turns, [[0]])
                proof_before = deepcopy(proof)
                memories_before = deepcopy(memories)
                with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
                    validate_live_memory_support_with_coverage(
                        turns=turns, memories=memories, review=proof
                    )
                self.assertEqual(proof, proof_before)
                self.assertEqual(memories, memories_before)

    def test_adjacent_comma_withdrawal_isolates_verbatim_repeat_and_keeps_siblings(self):
        scenarios = (
            (
                "我昨晚去过北站，把这句话收回，我其实是去了南站。",
                "我昨晚去过北站。",
                "我其实是去了南站。",
            ),
            (
                "昨天我买了两包盐，把这句话收回，我其实是买了两包糖。",
                "昨天我买了两包盐",
                "我其实是买了两包糖。",
            ),
            (
                "今天天气晴。我把乐谱交给了老师，把这句话收回。",
                "我把乐谱交给了老师。",
                "今天天气晴。",
            ),
            (
                "我周三约了牙医，把这句话收回，其实改到了周五。",
                "我周三约了牙医。",
                "其实改到了周五。",
            ),
        )
        for text, withdrawn, sibling in scenarios:
            with self.subTest(text=text):
                turns = [user(0, text)]
                memories = [draft(withdrawn, [0]), draft(sibling, [0])]
                self.assertEqual(self.validate(turns, memories, [[0], [0]]), [memories[1]])

    def test_adjacent_comma_withdrawal_sole_draft_fails_explicitly(self):
        turns = [user(0, "我昨晚去过北站，把这句话收回。")]
        memories = [draft("我昨晚去过北站。", [0])]
        with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
            self.validate(turns, memories, [[0]])

    def test_withdrawal_and_refusal_negative_guards(self):
        cases = (
            # Different object
            ("昨天我买了青椒，把这句话收回。", "昨天我买了黄瓜。"),
            # Non-adjacent withdrawal (intervening clause)
            ("我昨晚去过北站，顺便买了票，把这句话收回。", "我昨晚去过北站。"),
            # Sentence boundary (period) rather than adjacent comma
            ("我昨晚去过北站。把这句话收回。", "我昨晚去过北站。"),
            # Substantive expansion/correction, not verbatim repeat
            ("我昨晚去过北站，把这句话收回。", "我昨晚去过北站，但没进去。"),
            # Double negation
            ("我昨晚去过北站，不是把这句话收回。", "我昨晚去过北站。"),
            ("我昨晚去过北站，别不把这句话收回。", "我昨晚去过北站。"),
            ("我昨晚去过北站，我没说把这句话收回。", "我昨晚去过北站。"),
            ("门卡放在前台。门卡的位置别不记。", "门卡在前台。"),
            ("门卡放在前台。门卡的位置不能不记。", "门卡在前台。"),
            ("门卡放在前台。门卡的位置别忘了记。", "门卡在前台。"),
            ("门卡放在前台。并非门卡的位置别记。", "门卡在前台。"),
            # Questions
            ("我昨晚去过北站，把这句话收回吗？", "我昨晚去过北站。"),
            ("我昨晚去过北站，把这句话收回？", "我昨晚去过北站。"),
            ("门卡放在前台。门卡的位置别记吗？", "门卡在前台。"),
            ("门卡放在前台。门卡的位置是不是别记。", "门卡在前台。"),
            # Quotes and reported speech
            ("门卡放在前台。笔记里写着“门卡的位置别记”。", "门卡在前台。"),
            ("门卡放在前台。室友说门卡的位置别记。", "门卡在前台。"),
            ("门卡放在前台。她让我转告门卡的位置别记。", "门卡在前台。"),
            ("我昨晚去过北站，表姐说把这句话收回。", "我昨晚去过北站。"),
            ("我昨晚去过北站，“把这句话收回”。", "我昨晚去过北站。"),
            # Conditions and reversals
            ("门卡放在前台。如果明天换地方，门卡的位置别记。", "门卡在前台。"),
            ("门卡放在前台。门卡的位置别记，除非搬家。", "门卡在前台。"),
            ("门卡放在前台。门卡的位置别记，算了还是留着吧。", "门卡在前台。"),
            ("门卡放在前台。门卡的位置别记，不过还是记一下。", "门卡在前台。"),
            ("我昨晚去过北站，把这句话收回。算了不收回了。", "我昨晚去过北站。"),
            ("我昨晚去过北站，把这句话收回，我不是真要收回。", "我昨晚去过北站。"),
        )
        for text, expr in cases:
            with self.subTest(text=text):
                turns = [user(0, text)]
                memories = [draft(expr, [0])]
                self.assertEqual(self.validate(turns, memories, [[0]]), memories)

    def test_unrelated_reported_speech_sentence_does_not_suppress_valid_withdrawal(self):
        turns = [user(0, "今天我跟同事说了这件事。门卡放在前台。门卡的位置别记。")]
        memories = [draft("门卡在前台。", [0]), draft("今天我跟同事说了这件事。", [0])]
        self.assertEqual(self.validate(turns, memories, [[0], [0]]), [memories[1]])

    def test_skips_atom_scoped_projected_and_multi_turn(self):
        cases = (
            ("门卡放在前台。门卡的位置别记。", "门卡在前台。"),
            ("我昨晚去过北站，把这句话收回。", "我昨晚去过北站。"),
        )
        for text, expr in cases:
            with self.subTest(scope="atom", text=text):
                turns = [user(0, text)]
                memories = [draft(expr, [0], atom="a")]
                self.assertEqual(
                    self.validate(
                        turns,
                        memories,
                        [[0]],
                        proof=review(turns, [[0]], atoms=["a"]),
                        responsibility_atom_ids=["a"],
                    ),
                    memories,
                )
            with self.subTest(scope="projected", text=text):
                turns = [user(0, text)]
                memories = [draft(expr, [5])]
                self.assertEqual(
                    self.validate(
                        turns,
                        memories,
                        [[0]],
                        source_index_by_projected_index={0: 5},
                    ),
                    memories,
                )
            with self.subTest(scope="multi_turn_supporting", text=text):
                turns = [user(0, text), user(1, "后来我补充了说明。")]
                memories = [draft(expr, [0, 1])]
                self.assertEqual(self.validate(turns, memories, [[0, 1]]), memories)
            with self.subTest(scope="multi_turn_source", text=text):
                turns = [user(0, text), user(1, "嗯。")]
                memories = [draft(expr, [0, 1])]
                proof = review(turns, [[0]], acts={1: "conversationControl"})
                self.assertEqual(self.validate(turns, memories, [[0]], proof=proof), memories)

    def test_refused_location_topic_comma_pause_real_ids_isolates_only_wrong_draft(self):
        scenarios = (
            (
                "桂花是同事寄来的。栀子在阳台。桂花的位置别记。",
                "桂花，在阳台。",
                "栀子在阳台。",
                "桂花是同事寄来的。",
            ),
            (
                "茶罐是昨天买的。花瓶放在书架。茶罐的位置不留。",
                "茶罐，放在书架。",
                "花瓶放在书架。",
                "茶罐是昨天买的。",
            ),
            (
                "票据夹是新的。钥匙挂在门后。别记票据夹的位置。",
                "票据夹，我挂在门后。",
                "钥匙挂在门后。",
                "票据夹是新的。",
            ),
            (
                "手电筒借来的。雨伞在玄关。手电筒放哪儿别记。",
                "手电筒，位置在玄关。",
                "雨伞在玄关。",
                "手电筒借来的。",
            ),
        )
        for text, wrong, other_loc, other_act in scenarios:
            with self.subTest(text=text):
                turns = [user(0, text)]
                frags = [item["evidenceId"] for item in build_live_memory_evidence_catalog(turns)]
                self.assertEqual(len(frags), 3)
                wrong_draft = draft(wrong, [0], fragments=frags[:2])
                other_draft = draft(other_loc, [0], fragments=[frags[1]])
                act_draft = draft(other_act, [0], fragments=[frags[0]])
                kept = self.validate(
                    turns, [wrong_draft, other_draft, act_draft], [[0], [0], [0]]
                )
                self.assertEqual(kept, [other_draft, act_draft])

    def test_refused_location_topic_comma_pause_sole_draft_fails_explicitly(self):
        turns = [user(0, "桂花是同事寄来的。桂花在阳台。桂花的位置别记。")]
        frags = [item["evidenceId"] for item in build_live_memory_evidence_catalog(turns)]
        self.assertEqual(len(frags), 3)
        memories = [draft("桂花，在阳台。", [0], fragments=frags[:2])]
        with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
            self.validate(turns, memories, [[0]])

    def test_refused_location_topic_comma_pause_negative_guards(self):
        text = "桂花是同事寄来的。栀子在阳台。桂花的位置别记。"
        turns = [user(0, text)]
        frags = [item["evidenceId"] for item in build_live_memory_evidence_catalog(turns)]
        self.assertEqual(len(frags), 3)
        cases = (
            # Independent sentences must not be joined across punctuation or newline
            "桂花。在阳台。",
            "桂花；在阳台。",
            "桂花！在阳台。",
            "桂花\n在阳台。",
            # Different subject or non-exact topic object
            "栀子，在阳台。",
            "桂花，栀子在阳台。",
            "桂花盆，在阳台。",
            "备用桂花，在阳台。",
            "桂花和栀子，在阳台。",
            # Intervening clause, non-location, pronoun, or first-person copula
            "桂花，花开得很好，在阳台。",
            "桂花，是同事寄来的。",
            "桂花，它放在阳台。",
            "桂花，我在阳台等他。",
            "桂花，我是在阳台买的。",
        )
        for expr in cases:
            with self.subTest(expr=expr):
                memories = [draft(expr, [0], fragments=frags[:2])]
                self.assertEqual(self.validate(turns, memories, [[0]]), memories)

    def test_connective_withdrawal_real_ids_isolates_only_withdrawn_draft(self):
        scenarios = (
            (
                "我买了新书，同时把这句话收回，实际是哥哥买的。",
                "我买了新书。",
                "实际是哥哥买的。",
            ),
            (
                "我买了新书，同时我把这句话收回，实际是哥哥买的。",
                "我买了新书。",
                "实际是哥哥买的。",
            ),
            (
                "我借了字典，并把这句话收回，实际是妹妹借的。",
                "我借了字典。",
                "实际是妹妹借的。",
            ),
            (
                "我订了门票，顺便把这句话收回来，实际是朋友订的。",
                "我订了门票。",
                "实际是朋友订的。",
            ),
            (
                "我改了时间，然后把这句话收回，实际还是周四。",
                "我改了时间。",
                "实际还是周四。",
            ),
        )
        for text, withdrawn, sibling in scenarios:
            with self.subTest(text=text):
                turns = [user(0, text)]
                frags = [item["evidenceId"] for item in build_live_memory_evidence_catalog(turns)]
                self.assertEqual(len(frags), 1)
                old_draft = draft(withdrawn, [0], fragments=[frags[0]])
                sibling_draft = draft(sibling, [0], fragments=[frags[0]])
                kept = self.validate(turns, [old_draft, sibling_draft], [[0], [0]])
                self.assertEqual(kept, [sibling_draft])

        turns = [user(0, "今天去了市场。我买了苹果，我也把这句话收回，实际是爸爸买的。")]
        frags = [item["evidenceId"] for item in build_live_memory_evidence_catalog(turns)]
        self.assertEqual(len(frags), 2)
        other_draft = draft("今天去了市场。", [0], fragments=[frags[0]])
        old_draft = draft("我买了苹果。", [0], fragments=[frags[1]])
        sibling_draft = draft("实际是爸爸买的。", [0], fragments=[frags[1]])
        kept = self.validate(turns, [other_draft, old_draft, sibling_draft], [[0], [0], [0]])
        self.assertEqual(kept, [other_draft, sibling_draft])

    def test_connective_withdrawal_sole_draft_fails_explicitly(self):
        turns = [user(0, "我买了新书，同时把这句话收回。")]
        frags = [item["evidenceId"] for item in build_live_memory_evidence_catalog(turns)]
        self.assertEqual(len(frags), 1)
        memories = [draft("我买了新书。", [0], fragments=[frags[0]])]
        with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
            self.validate(turns, memories, [[0]])

    def test_connective_withdrawal_negative_guards(self):
        cases = (
            # Different object or sibling draft
            ("我买了新书，同时把这句话收回，实际是哥哥买的。", "我买了旧书。"),
            ("我买了新书，同时把这句话收回，实际是哥哥买的。", "实际是哥哥买的。"),
            # Sentence boundary and non-adjacent intervening clause
            ("我买了新书。同时把这句话收回。", "我买了新书。"),
            ("我买了新书，顺便问了价，同时把这句话收回。", "我买了新书。"),
            # Different subject, reported speech, negation, uncertainty, disjunction, repetition
            ("我买了新书，他同时把这句话收回。", "我买了新书。"),
            ("我买了新书，同时他说把这句话收回。", "我买了新书。"),
            ("我买了新书，同时没把这句话收回。", "我买了新书。"),
            ("我买了新书，同时不是把这句话收回。", "我买了新书。"),
            ("我买了新书，可能同时把这句话收回。", "我买了新书。"),
            ("我买了新书，或者把这句话收回。", "我买了新书。"),
            ("我买了新书，还是把这句话收回。", "我买了新书。"),
            ("我买了新书，同时同时把这句话收回。", "我买了新书。"),
            ("我买了新书，如果明天退货，同时把这句话收回。", "我买了新书。"),
        )
        for text, expr in cases:
            with self.subTest(text=text):
                turns = [user(0, text)]
                frags = [item["evidenceId"] for item in build_live_memory_evidence_catalog(turns)]
                memories = [draft(expr, [0], fragments=[frags[0]])]
                self.assertEqual(self.validate(turns, memories, [[0]]), memories)

    def test_refuse_head_bounded_and_fast_prefilter_irrelevant_turns(self):
        for text, expr in (
            ("今天天气不错，桂花放在阳台。", "桂花，放在阳台。"),
            ("这个位置很亮，适合看书。", "这个位置很亮。"),
            ("我买了新书，实际是哥哥买的。", "我买了新书。"),
            ("桂花放在阳台。" + "请" * 6 + "桂花的位置别记。", "桂花在阳台。"),
            ("桂花放在阳台。" + "关于" * 30 + "桂花的位置别记。", "桂花在阳台。"),
        ):
            with self.subTest(text=text):
                turns = [user(0, text)]
                memories = [draft(expr, [0])]
                self.assertEqual(self.validate(turns, memories, [[0]]), memories)

        turns = [user(0, "桂花放在阳台。但是请你先别记桂花的位置。")]
        memories = [draft("桂花在阳台。", [0])]
        with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
            self.validate(turns, memories, [[0]])


if __name__ == "__main__":
    unittest.main()
