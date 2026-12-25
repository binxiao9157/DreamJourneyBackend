"""Tests for same-sentence money and self-placement location refusals."""
from __future__ import annotations

from copy import deepcopy
import unittest

from app.services.owner_truth_live_memory_contract_errors import LiveMemoryContractFailure
from app.services.owner_truth_live_memory_support import (
    LIVE_MEMORY_SUPPORT_SCHEMA_VERSION,
    build_live_memory_evidence_catalog,
    validate_live_memory_support_with_coverage,
)


def _user(index: int, text: str) -> dict:
    return {"index": index, "role": "user", "text": text}


def _frags(turns: list[dict]) -> list[str]:
    return [item["evidenceId"] for item in build_live_memory_evidence_catalog(turns)]


def _draft(
    text: str,
    indices: list[int],
    *,
    fragments: list[str] | None = None,
    atom: str | None = None,
    kind: str = "experience",
) -> dict:
    field = {"experience": "summary", "knowledge": "claim", "emotion": "label"}[kind]
    result: dict = {"memoryKind": kind, field: text, "sourceTurnIndices": list(indices)}
    if fragments is not None:
        result["_sourceEvidenceFragmentIds"] = list(fragments)
    if atom is not None:
        result["_atomIds"] = [atom]
    return result


def _review(
    turns: list[dict],
    supporting: list[list[int]],
    *,
    acts: dict[int, str] | None = None,
    atoms: list[str] | None = None,
) -> dict:
    acts = acts or {}
    result: dict = {
        "schemaVersion": LIVE_MEMORY_SUPPORT_SCHEMA_VERSION,
        "turnAssessments": [
            {"turnIndex": turn["index"], "speechAct": acts.get(turn["index"], "assertion")}
            for turn in turns
        ],
        "memoryAssessments": [
            {"memoryIndex": index, "verdict": "supported", "supportingTurnIndices": list(indices)}
            for index, indices in enumerate(supporting)
        ],
        "omittedFactBearingTurnIndices": [],
    }
    if atoms is not None:
        result["responsibilityAtomIds"] = list(atoms)
        result["omittedOwnedAtomIds"] = []
    return result


class SameSentenceRefusalTests(unittest.TestCase):
    def _validate(self, turns, memories, supporting, **kwargs):
        proof = kwargs.pop("proof", None) or _review(turns, supporting)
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

    def test_money_refusal_lead_and_transfer_payment_qualifiers(self) -> None:
        source = "我前天晚上给同事周明转了850元合唱团服装订金，不过转账金额别记。"
        turns = [_user(0, source)]
        frags = _frags(turns)
        self.assertEqual(len(frags), 1)
        wrong = _draft("我前天晚上给同事周明转了850元合唱团服装订金。", [0], fragments=frags)
        safe = _draft("我前天晚上给同事周明转了合唱团服装订金。", [0], fragments=frags)
        kept = self._validate(turns, [wrong, safe], [[0], [0]])
        self.assertEqual(kept, [safe])
        self.assertEqual(kept[0]["_sourceEvidenceFragmentIds"], frags)

        with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
            self._validate(turns, [wrong], [[0]])

        cases = (
            ("我前天晚上给同事周明转了850元合唱团服装订金，但是付款金额别记了。", "我给同事周明转了850元。"),
            ("我前天晚上给同事周明转了850元合唱团服装订金，可是转账的金额不要记。", "我给同事周明转了八百五十元。"),
            ("我前天晚上给同事周明转了850元合唱团服装订金，只是这笔付款金额不用留。", "我给同事周明转了800元。"),
            ("我前天晚上给同事周明转了850元合唱团服装订金，但别记转账金额。", "我给同事周明转了850元。"),
            ("我前天晚上给同事周明转了850元合唱团服装订金，然而具体转账数额别保存。", "我给同事周明转了¥850。"),
            ("我前天晚上给同事周明转了850元合唱团服装订金，不过转账的具体金额就别记了。", "我给同事周明转了850块。"),
            ("我前天晚上给同事周明转了850元合唱团服装订金，付款金额别记。", "我给同事周明转了850元。"),
        )
        for text, wrong_claim in cases:
            with self.subTest(text=text):
                case_turns = [_user(0, text)]
                case_frags = _frags(case_turns)
                self.assertEqual(len(case_frags), 1)
                bad_draft = _draft(wrong_claim, [0], fragments=case_frags, kind="knowledge")
                safe_draft = _draft("我前天晚上给同事周明转了合唱团服装订金。", [0], fragments=case_frags)
                kept_case = self._validate(case_turns, [bad_draft, safe_draft], [[0], [0]])
                self.assertEqual(kept_case, [safe_draft])
                self.assertEqual(kept_case[0]["_sourceEvidenceFragmentIds"], case_frags)

    def test_money_refusal_preserves_other_transaction_and_supports_adjacent_turn(self) -> None:
        multi = [_user(0, "我交了120元水费。我前天晚上给同事周明转了850元合唱团服装订金，不过转账金额别记。")]
        multi_frags = _frags(multi)
        self.assertEqual(len(multi_frags), 2)
        other_tx = _draft("我交了120元水费。", [0], fragments=[multi_frags[0]])
        bad_tx = _draft("我前天晚上给同事周明转了850元合唱团服装订金。", [0], fragments=[multi_frags[1]])
        safe_tx = _draft("我前天晚上给同事周明转了合唱团服装订金。", [0], fragments=[multi_frags[1]])
        kept = self._validate(multi, [other_tx, bad_tx, safe_tx], [[0], [0], [0]])
        self.assertEqual(kept, [other_tx, safe_tx])
        self.assertEqual(kept[0]["_sourceEvidenceFragmentIds"], [multi_frags[0]])
        self.assertEqual(kept[1]["_sourceEvidenceFragmentIds"], [multi_frags[1]])

        adj_turns = [
            _user(0, "我前天晚上给同事周明转了850元合唱团服装订金。"),
            _user(1, "不过转账金额别记。"),
        ]
        adj_frags = _frags(adj_turns)
        self.assertEqual(len(adj_frags), 2)
        adj_bad = _draft("我前天晚上给同事周明转了850元合唱团服装订金。", [0], fragments=[adj_frags[0]])
        adj_safe = _draft("我前天晚上给同事周明转了合唱团服装订金。", [0], fragments=[adj_frags[0]])
        kept_adj = self._validate(
            adj_turns,
            [adj_bad, adj_safe],
            [[0], [0]],
            proof=_review(adj_turns, [[0], [0]], acts={1: "conversationControl"}),
        )
        self.assertEqual(kept_adj, [adj_safe])

    def test_money_refusal_negative_guards(self) -> None:
        cases = (
            ("如果不需要报销，我前天晚上给同事周明转了850元合唱团服装订金，不过转账金额别记。", "我前天晚上给同事周明转了850元合唱团服装订金。"),
            ("我前天晚上给同事周明转了850元合唱团服装订金，不过转账金额别记，除非年底对账。", "我前天晚上给同事周明转了850元合唱团服装订金。"),
            ("我前天晚上给同事周明转了850元合唱团服装订金，不过转账金额别记，算了还是记一下吧。", "我前天晚上给同事周明转了850元合唱团服装订金。"),
            ("我前天晚上给同事周明转了850元合唱团服装订金，不过转账金额别记。算了还是留着吧。", "我前天晚上给同事周明转了850元合唱团服装订金。"),
            ("我前天晚上给同事周明转了850元合唱团服装订金，不过转账金额别记，我开玩笑的。", "我前天晚上给同事周明转了850元合唱团服装订金。"),
            ('她说“我前天晚上给同事周明转了850元合唱团服装订金，不过转账金额别记。”', "我前天晚上给同事周明转了850元合唱团服装订金。"),
            ("同事说，我前天晚上给周明转了850元合唱团服装订金，不过转账金额别记。", "我前天晚上给周明转了850元合唱团服装订金。"),
            ("他让我转告，我前天晚上给周明转了850元，不过转账金额别记。", "我前天晚上给周明转了850元。"),
            ("我前天晚上给同事周明转了850元合唱团服装订金，不过转账金额别记吗？", "我前天晚上给同事周明转了850元合唱团服装订金。"),
            ("我前天晚上给同事周明转了850元合唱团服装订金，不过转账金额别记错。", "我前天晚上给同事周明转了850元合唱团服装订金。"),
            ("我前天晚上给同事周明转了850元合唱团服装订金，不过转账金额别不记。", "我前天晚上给同事周明转了850元合唱团服装订金。"),
            ("我前天晚上给同事周明转了850元合唱团服装订金，不过转账金额别忘了记。", "我前天晚上给同事周明转了850元合唱团服装订金。"),
            ("我前天晚上给同事周明转了850元合唱团服装订金，不过转账对象别记。", "我前天晚上给同事周明转了850元合唱团服装订金。"),
            ("我前天晚上给同事周明转了850元合唱团服装订金，不过地点别记。", "我前天晚上给同事周明转了850元合唱团服装订金。"),
            ("我前天晚上给同事周明转了850元合唱团服装订金，又交了120元场地费，不过转账金额别记。", "我前天晚上给同事周明转了850元合唱团服装订金。"),
            ("我前天晚上给同事周明转了850元合唱团服装订金，又交了120元场地费，不过转账金额别记。", "我交了120元场地费。"),
        )
        for text, claim in cases:
            with self.subTest(text=text, claim=claim):
                turns = [_user(0, text)]
                frags = _frags(turns)
                kept_draft = _draft(claim, [0], fragments=frags)
                self.assertEqual(self._validate(turns, [kept_draft], [[0]]), [kept_draft])

    def test_same_sentence_self_placement_refusal_isolates_verbatim_only(self) -> None:
        source = "我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里，不过存放位置别记。"
        turns = [_user(0, source)]
        frags = _frags(turns)
        self.assertEqual(len(frags), 1)
        wrong = _draft("我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里。", [0], fragments=frags)
        safe_action = _draft("我收好了外婆留下的银质怀表。", [0], fragments=frags)
        safe_fact = _draft("银质怀表是外婆留下的。", [0], fragments=frags, kind="knowledge")
        kept = self._validate(turns, [wrong, safe_action, safe_fact], [[0], [0], [0]])
        self.assertEqual(kept, [safe_action, safe_fact])
        self.assertEqual(kept[0]["_sourceEvidenceFragmentIds"], frags)
        self.assertEqual(kept[1]["_sourceEvidenceFragmentIds"], frags)

        with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
            self._validate(turns, [wrong], [[0]])

        variants = (
            ("我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里，不过存放位置别记。", "我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里"),
            ("我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里，但是放置位置不要留。", "我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里。"),
            ("我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里，可是所在位置不用保留。", "我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里。"),
            ("我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里，不过别记存放位置。", "我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里。"),
            ("我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里，不过存放位置就别记了。", "我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里。"),
            ("我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里，只是位置别记。", "我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里。"),
            ("我昨天把护照放进了书房抽屉里，不过存放位置别记。", "我昨天把护照放进了书房抽屉里。"),
            ("昨晚我把门卡搁在玄关鞋柜上了，不过存放位置不要记。", "昨晚我把门卡搁在玄关鞋柜上了。"),
        )
        for text, verbatim in variants:
            with self.subTest(text=text):
                case_turns = [_user(0, text)]
                case_frags = _frags(case_turns)
                self.assertEqual(len(case_frags), 1)
                bad = _draft(verbatim, [0], fragments=case_frags)
                safe = _draft("我收好了那件东西。", [0], fragments=case_frags)
                kept_case = self._validate(case_turns, [bad, safe], [[0], [0]])
                self.assertEqual(kept_case, [safe])
                self.assertEqual(kept_case[0]["_sourceEvidenceFragmentIds"], case_frags)

    def test_same_sentence_self_placement_preserves_other_sentences_and_facts(self) -> None:
        turns = [_user(0, "我把铜钥匙放进了抽屉。我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里，不过存放位置别记。")]
        frags = _frags(turns)
        self.assertEqual(len(frags), 2)
        other_sent = _draft("我把铜钥匙放进了抽屉。", [0], fragments=[frags[0]])
        bad = _draft("我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里。", [0], fragments=[frags[1]])
        safe = _draft("我有外婆留下的银质怀表。", [0], fragments=[frags[1]])
        kept = self._validate(turns, [other_sent, bad, safe], [[0], [0], [0]])
        self.assertEqual(kept, [other_sent, safe])
        self.assertEqual(kept[0]["_sourceEvidenceFragmentIds"], [frags[0]])
        self.assertEqual(kept[1]["_sourceEvidenceFragmentIds"], [frags[1]])

        same_sent_extra = [_user(0, "我昨天整理了书架，我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里，不过存放位置别记。")]
        extra_frags = _frags(same_sent_extra)
        self.assertEqual(len(extra_frags), 1)
        extra_fact = _draft("我昨天整理了书架。", [0], fragments=extra_frags)
        extra_bad = _draft("我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里。", [0], fragments=extra_frags)
        kept_extra = self._validate(same_sent_extra, [extra_fact, extra_bad], [[0], [0]])
        self.assertEqual(kept_extra, [extra_fact])

    def test_same_sentence_self_placement_negative_guards(self) -> None:
        cases = (
            # Non-verbatim expansion / paraphrase
            ("我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里，不过存放位置别记。", "我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里，准备下周拿出来。"),
            ("我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里，不过存放位置别记。", "银质怀表在卧室衣柜顶层的铁盒里。"),
            # Non-self / plural / implicit / passive
            ("他把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里，不过存放位置别记。", "他把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里。"),
            ("妈妈把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里，不过存放位置别记。", "妈妈把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里。"),
            ("我们把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里，不过存放位置别记。", "我们把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里。"),
            ("把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里，不过存放位置别记。", "把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里。"),
            ("银质怀表放在了卧室衣柜顶层的铁盒里，不过存放位置别记。", "银质怀表放在了卧室衣柜顶层的铁盒里。"),
            # Non-adjacent clause and sentence boundary
            ("我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里，顺便擦了桌子，不过存放位置别记。", "我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里。"),
            ("我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里。不过存放位置别记。", "我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里。"),
            # Conditions, reversals, quotes, reported speech, questions
            ("如果换了地方，我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里，不过存放位置别记。", "我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里。"),
            ("我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里，不过存放位置别记，除非要搬家。", "我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里。"),
            ("我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里，不过存放位置别记，算了还是记一下吧。", "我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里。"),
            ("我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里，不过存放位置别记，我开玩笑的。", "我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里。"),
            ("“我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里，不过存放位置别记。”", "我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里。"),
            ("室友说，我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里，不过存放位置别记。", "我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里。"),
            ("我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里，不过存放位置别记吗？", "我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里。"),
            # Ambiguity, negation, non-refusal, pronoun, different object/attribute
            ("我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里，不过存放位置别记错。", "我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里。"),
            ("我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里，不过存放位置别记漏。", "我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里。"),
            ("我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里，不过存放位置别不记。", "我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里。"),
            ("我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里，不过存放位置别忘了记。", "我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里。"),
            ("我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里，不过它的位置别记。", "我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里。"),
            ("我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里，不过钥匙的位置别记。", "我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里。"),
            ("我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里，不过存放地点别记。", "我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里。"),
            ("我把外婆留下的银质怀表没收进卧室衣柜顶层的铁盒里，不过存放位置别记。", "我把外婆留下的银质怀表没收进卧室衣柜顶层的铁盒里。"),
            ("我把外婆留下的银质怀表收进了抽屉还是铁盒里，不过存放位置别记。", "我把外婆留下的银质怀表收进了抽屉还是铁盒里。"),
            # Multiple objects / multiple placements / ambiguous duplicate
            ("我把银质怀表和铜钥匙收进了卧室衣柜顶层的铁盒里，不过存放位置别记。", "我把银质怀表和铜钥匙收进了卧室衣柜顶层的铁盒里。"),
            ("我把铜钥匙放进了抽屉里，我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里，不过存放位置别记。", "我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里。"),
            ("钥匙放在门后，我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里，不过存放位置别记。", "我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里。"),
            ("我把外婆留下的银质怀表收进了抽屉和铁盒里，不过存放位置别记。", "我把外婆留下的银质怀表收进了抽屉和铁盒里。"),
            ("我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里。我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里，不过存放位置别记。", "我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里。"),
        )
        for text, claim in cases:
            with self.subTest(text=text, claim=claim):
                turns = [_user(0, text)]
                frags = _frags(turns)
                kept_draft = _draft(claim, [0], fragments=frags)
                self.assertEqual(self._validate(turns, [kept_draft], [[0]]), [kept_draft])

    def test_skips_atom_scoped_and_projected_for_new_cases(self) -> None:
        cases = (
            ("我前天晚上给同事周明转了850元合唱团服装订金，不过转账金额别记。", "我前天晚上给同事周明转了850元合唱团服装订金。"),
            ("我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里，不过存放位置别记。", "我把外婆留下的银质怀表收进了卧室衣柜顶层的铁盒里。"),
        )
        for text, claim in cases:
            with self.subTest(scope="atom", text=text):
                turns = [_user(0, text)]
                frags = _frags(turns)
                mem = _draft(claim, [0], fragments=frags, atom="a1")
                self.assertEqual(
                    self._validate(
                        turns,
                        [mem],
                        [[0]],
                        proof=_review(turns, [[0]], atoms=["a1"]),
                        responsibility_atom_ids=["a1"],
                    ),
                    [mem],
                )
            with self.subTest(scope="projected", text=text):
                turns = [_user(0, text)]
                frags = _frags(turns)
                mem = _draft(claim, [9], fragments=frags)
                self.assertEqual(
                    self._validate(
                        turns,
                        [mem],
                        [[0]],
                        source_index_by_projected_index={0: 9},
                    ),
                    [mem],
                )


if __name__ == "__main__":
    unittest.main()
