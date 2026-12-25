from __future__ import annotations

from copy import deepcopy
from hashlib import sha256
import time
from types import SimpleNamespace
import unittest
from uuid import uuid4

from app.async_effects.owner_truth_candidate_extraction_worker import (
    ModelAssistedOwnerTruthLiveConversationExtractor,
)
from app.services.owner_truth_live_memory_contract_errors import LiveMemoryContractFailure
from app.services.owner_truth_live_memory_support import (
    LIVE_MEMORY_SUPPORT_SCHEMA_VERSION,
    build_live_memory_evidence_catalog,
    validate_live_memory_support_with_coverage,
)


def _catalog_turn(index: int, text: str, *, role: str = "user") -> dict:
    return {
        "index": index,
        "role": role,
        "text": text,
        "messageId": str(uuid4()),
        "contentHash": sha256(text.encode("utf-8")).hexdigest(),
    }


def _full_turn_evidence_id(turns: list[dict], turn_index: int) -> str:
    catalog_turns = [{**turn, "text": str(turn.get("text") or "").strip()} for turn in turns]
    catalog = build_live_memory_evidence_catalog(catalog_turns)
    target_text = next(t["text"] for t in catalog_turns if t["index"] == turn_index)
    target_hash = sha256(target_text.encode("utf-8")).hexdigest()
    matches = [
        str(item["evidenceId"])
        for item in catalog
        if int(item["turnIndex"]) == turn_index
        and int(item["start"]) == 0
        and int(item["end"]) == len(target_text)
        and str(item["textHash"]) == target_hash
    ]
    assert len(matches) == 1, f"expected unique full-turn evidence id, got {matches}"
    return matches[0]


def _event_memory(*, summary: str, turn_index: int, evidence_ids: list[str] | None = None) -> dict:
    memory: dict = {
        "memoryKind": "experience",
        "factType": "event",
        "predicate": "occurred",
        "object": None,
        "summary": summary,
        "sourceTurnIndices": [turn_index],
        "qualifiers": {
            "polarity": "positive",
            "superlativeAsserted": False,
            "validTime": {"expression": None, "start": None, "end": None},
            "place": None,
            "scenario": None,
            "strengthExpression": None,
        },
        "facets": {"confidence": [{"value": "explicit"}]},
    }
    if evidence_ids is not None:
        memory["_sourceEvidenceFragmentIds"] = list(evidence_ids)
    return memory


def _draft(text: str, indices: list[int], *, fragments: list[str] | None = None, kind: str = "experience", atom: str | None = None) -> dict:
    field = {"experience": "summary", "knowledge": "claim", "emotion": "label"}[kind]
    result: dict = {"memoryKind": kind, field: text, "sourceTurnIndices": list(indices)}
    if fragments is not None:
        result["_sourceEvidenceFragmentIds"] = list(fragments)
    if atom is not None:
        result["_atomIds"] = [atom]
    return result


def _review(turns: list[dict], supporting: list[list[int]], *, acts: dict[int, str] | None = None, atoms: list[str] | None = None) -> dict:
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


class PrivacyRefusalContractionTests(unittest.TestCase):
    def test_bare_abstract_attribute_refusal_does_not_narrow(self) -> None:
        cases = (
            ("我给母亲转了五百元", "金额别记。"),
            ("我给母亲转了五百元", "金额别记了。"),
            ("我给母亲转了五百元", "金额就别记了。"),
            ("我给母亲转了五百元", "具体金额别记。"),
            ("我给母亲转了五百元", "转账金额别记。"),
            ("我买了两盒药", "数量别记。"),
            ("我买了两盒药", "购买数量别记。"),
            ("我周五去医院复查了", "日期别记。"),
            ("我周五去医院复查了", "时间别记。"),
            ("我周五去医院复查了", "地点别记。"),
            ("我见到了老邻居", "姓名别记。"),
            ("我给同事发了资料", "电话号码别记。"),
            ("我记下了13800138000", "联系电话别记。"),
        )
        for first, suffix in cases:
            with self.subTest(first=first, suffix=suffix):
                turn_text = f"{first}，{suffix}"
                turns = [_catalog_turn(1, turn_text)]
                eid = _full_turn_evidence_id(turns, 1)
                memory = _event_memory(summary=first, turn_index=1, evidence_ids=[eid])
                full_span = SimpleNamespace(start=0, end=len(turn_text))
                contracted = ModelAssistedOwnerTruthLiveConversationExtractor._standalone_owner_clause_text(
                    source_text=turn_text,
                    span=full_span,
                    memory=memory,
                    owner_turns={1: turn_text},
                    peer_memories=[memory],
                )
                self.assertEqual((contracted.start, contracted.end), (full_span.start, full_span.end))
                bound = ModelAssistedOwnerTruthLiveConversationExtractor._bind_support_proof(
                    turns=turns,
                    memories=[memory],
                    review={"verdict": "supported"},
                )[0]
                self.assertNotIn("_themeEvidenceProof", bound)
                ref = bound["_sourceEvidenceRanges"][0]
                self.assertEqual((ref["start"], ref["end"]), (0, len(turn_text)))

    def test_context_pointing_to_first_clause_does_not_narrow(self) -> None:
        cases = (
            ("我给母亲转了五百元", "这一笔金额别记。"),
            ("我给母亲转了五百元", "那笔金额别记。"),
            ("我给母亲转了五百元", "这项费用别记。"),
            ("我给母亲转了五百元", "具体的金额就别记了。"),
            ("我给母亲转了五百元", "钱数别留。"),
            ("我给母亲转了五百元", "款项别保存。"),
            ("我给母亲转了500元", "花销就别记了。"),
            ("我周三去车站接了人", "接站日期别记。"),
            ("我周五在车库花了五十元补了车胎", "胶水价钱别留了。"),
        )
        for first, suffix in cases:
            with self.subTest(first=first, suffix=suffix):
                turn_text = f"{first}，{suffix}"
                turns = [_catalog_turn(1, turn_text)]
                eid = _full_turn_evidence_id(turns, 1)
                memory = _event_memory(summary=first, turn_index=1, evidence_ids=[eid])
                bound = ModelAssistedOwnerTruthLiveConversationExtractor._bind_support_proof(
                    turns=turns,
                    memories=[memory],
                    review={"verdict": "supported"},
                )[0]
                self.assertNotIn("_themeEvidenceProof", bound)

    def test_distinct_named_detail_and_different_object_still_narrow(self) -> None:
        cases = (
            ("我修补了衣架", "值班室的电话号码就别记了。"),
            ("我周二在物业修好了门锁", "旧钥匙别记了。"),
            ("我周五在车库补好了车胎", "打气筒的编号就别记了。"),
            ("我周五在车库补好了车胎", "维修摊的收据号就别保存了。"),
            ("我修补了三个衣架", "值班室的电话号码就别记了。"),
        )
        for first, suffix in cases:
            with self.subTest(first=first, suffix=suffix):
                turn_text = f"{first}，{suffix}"
                turns = [_catalog_turn(1, turn_text)]
                eid = _full_turn_evidence_id(turns, 1)
                memory = _event_memory(summary=first, turn_index=1, evidence_ids=[eid])
                bound = ModelAssistedOwnerTruthLiveConversationExtractor._bind_support_proof(
                    turns=turns,
                    memories=[memory],
                    review={"verdict": "supported"},
                )[0]
                self.assertIn("_themeEvidenceProof", bound)
                ev = bound["_themeEvidenceProof"]["evidence"]
                self.assertEqual((ev["start"], ev["end"]), (0, len(first)))
                self.assertEqual(turn_text[ev["start"]:ev["end"]], first)
                full_ref = bound["_sourceEvidenceRanges"][0]
                self.assertEqual((full_ref["start"], full_ref["end"]), (0, len(turn_text)))

    def test_sharded_turn_still_does_not_emit_theme_proof(self) -> None:
        first = "我修补了衣架"
        turn_text = f"{first}，值班室的电话号码就别记了。"
        offset_turns = [{**_catalog_turn(1, turn_text), "_sourceStart": 3}]
        eid = _full_turn_evidence_id(offset_turns, 1)
        memory = _event_memory(summary=first, turn_index=1, evidence_ids=[eid])
        bound = ModelAssistedOwnerTruthLiveConversationExtractor._bind_support_proof(
            turns=offset_turns,
            memories=[memory],
            review={"verdict": "supported"},
        )[0]
        self.assertNotIn("_themeEvidenceProof", bound)


class RefusedMoneySupportValidationTests(unittest.TestCase):
    def _validate(self, turns, memories, supporting, **kwargs):
        proof = kwargs.pop("proof", None) or _review(turns, supporting)
        proof_before = deepcopy(proof)
        draft_before = deepcopy(memories)
        try:
            return validate_live_memory_support_with_coverage(
                turns=turns, memories=memories, review=proof, **kwargs
            )
        finally:
            self.assertEqual(proof, proof_before)
            self.assertEqual(memories, draft_before)

    def test_refused_money_amount_isolated_and_coverage_fails_when_sole_draft(self) -> None:
        cases = (
            ("我给母亲转了五百元，金额别记。", "我给母亲转了五百元。"),
            ("我给母亲转了五百元，金额别记。", "我给母亲转了500元。"),
            ("我给母亲转了五百元，金额别记。", "我给母亲转了八百元。"),
            ("我给母亲转了五百元，金额别记。", "我给母亲转了800元。"),
            ("我给母亲转了500元，金额别记了。", "我给母亲转了五百元。"),
            ("我给母亲转了500元，金额就别记了。", "我给母亲转了500块。"),
            ("我给母亲转了500元，金额就别记了。", "我给母亲转了五百块钱。"),
            ("我给母亲转了500元，金额就别记了。", "我给母亲转了500圆。"),
            ("我给母亲转了¥500，具体金额别记。", "我给母亲转了￥800。"),
            ("我给母亲转了¥500，具体金额别记。", "我给母亲转了500 RMB。"),
            ("我给母亲转了¥500，具体金额别记。", "我给母亲转了RMB 800。"),
            ("我给母亲转了¥500，具体金额别记。", "我给母亲转了500人民币。"),
            ("我给母亲转了¥500，具体金额别记。", "我给母亲转了人民币500。"),
            ("我花了12.50元买了水，金额别记。", "我花了12.5元买了水。"),
            ("我给母亲转了五百元，这一笔金额别记。", "我给母亲转了五百元。"),
            ("我给母亲转了五百元，别记金额。", "我给母亲转了五百元。"),
        )
        for source, claim in cases:
            with self.subTest(source=source, claim=claim):
                turns = [_catalog_turn(0, source)]
                with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
                    self._validate(turns, [_draft(claim, [0])], [[0]])

    def test_knowledge_claim_with_refused_money_amount_isolated(self) -> None:
        turns = [_catalog_turn(0, "我给母亲转了五百元，金额别记。")]
        memories = [_draft("我给母亲转了500元。", [0], kind="knowledge")]
        with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
            self._validate(turns, memories, [[0]])

    def test_refused_money_isolates_bad_draft_and_keeps_independent_valid_sibling(self) -> None:
        turns = [_catalog_turn(0, "我给母亲转了五百元，金额别记，我买了一束花。")]
        bad = _draft("我给母亲转了500元。", [0])
        bad_wrong = _draft("我给母亲转了800元。", [0])
        good = _draft("我买了一束花。", [0])
        kept, _ = self._validate(turns, [bad, good], [[0], [0]])
        self.assertEqual(kept, [good])
        kept_wrong, _ = self._validate(turns, [bad_wrong, good], [[0], [0]])
        self.assertEqual(kept_wrong, [good])

        multi_turns = [_catalog_turn(0, "我修补了衣架。我给母亲转了五百元，金额别记。")]
        catalog = build_live_memory_evidence_catalog(multi_turns)
        self.assertEqual(len(catalog), 2)
        frag_good, frag_bad = catalog[0]["evidenceId"], catalog[1]["evidenceId"]
        good_frag = _draft("我修补了衣架。", [0], fragments=[frag_good])
        bad_frag = _draft("我给母亲转了五百元。", [0], fragments=[frag_bad])
        kept_frag, _ = self._validate(multi_turns, [bad_frag, good_frag], [[0], [0]])
        self.assertEqual(kept_frag, [good_frag])

        tx_turns = [_catalog_turn(0, "我交了二百元水费。我给母亲转了五百元，金额别记。")]
        tx_catalog = build_live_memory_evidence_catalog(tx_turns)
        self.assertEqual(len(tx_catalog), 2)
        frag_other, frag_refused = tx_catalog[0]["evidenceId"], tx_catalog[1]["evidenceId"]
        other_tx = _draft("我交了二百元水费。", [0], fragments=[frag_other])
        refused_tx = _draft("我给母亲转了800元。", [0], fragments=[frag_refused])
        kept_tx, _ = self._validate(tx_turns, [refused_tx, other_tx], [[0], [0]])
        self.assertEqual(kept_tx, [other_tx])

        # Wide turn citation still preserves the other unrefused transaction in the turn.
        other_tx_wide = _draft("我交了二百元水费。", [0])
        kept_wide, _ = self._validate(tx_turns, [other_tx_wide], [[0]])
        self.assertEqual(kept_wide, [other_tx_wide])

    def test_draft_without_refused_amount_kept_while_wrong_amount_rejected(self) -> None:
        turns = [_catalog_turn(0, "我给母亲转了五百元，金额别记。")]
        safe_draft = _draft("我给母亲转了钱。", [0])
        kept, _ = self._validate(turns, [safe_draft], [[0]])
        self.assertEqual(kept, [safe_draft])

        other_amount = _draft("我给母亲转了八百元。", [0])
        with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
            self._validate(turns, [other_amount], [[0]])

        kept_sibling, _ = self._validate(turns, [other_amount, safe_draft], [[0], [0]])
        self.assertEqual(kept_sibling, [safe_draft])

        place_refusal_turns = [_catalog_turn(0, "我给母亲转了五百元，地点别记。")]
        amount_ok = _draft("我给母亲转了五百元。", [0])
        kept_place, _ = self._validate(place_refusal_turns, [amount_ok], [[0]])
        self.assertEqual(kept_place, [amount_ok])

    def test_adjacent_refusal_turn_and_second_sentence_veto_even_if_only_first_bound(self) -> None:
        neighbor_turns = [
            _catalog_turn(0, "我给母亲转了五百元。"),
            _catalog_turn(1, "金额别记。"),
        ]
        for claim in ("我给母亲转了五百元。", "我给母亲转了800元。"):
            with self.subTest(neighbor_claim=claim):
                neighbor_draft = _draft(claim, [0])
                with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
                    self._validate(
                        neighbor_turns,
                        [neighbor_draft],
                        [[0]],
                        proof=_review(neighbor_turns, [[0]], acts={1: "conversationControl"}),
                    )

        safe_neighbor = _draft("我给母亲转了钱。", [0])
        kept_neighbor, _ = self._validate(
            neighbor_turns,
            [_draft("我给母亲转了800元。", [0]), safe_neighbor],
            [[0], [0]],
            proof=_review(neighbor_turns, [[0], [0]], acts={1: "conversationControl"}),
        )
        self.assertEqual(kept_neighbor, [safe_neighbor])

        both_turns_draft = _draft("我给母亲转了五百元。", [0, 1])
        with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
            self._validate(neighbor_turns, [both_turns_draft], [[0, 1]])

        with_assistant = [
            _catalog_turn(0, "我给母亲转了五百元。"),
            _catalog_turn(1, "好的。", role="assistant"),
            _catalog_turn(2, "金额别记。"),
        ]
        with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
            self._validate(
                with_assistant,
                [_draft("我给母亲转了五百元。", [0])],
                [[0]],
                proof=_review(with_assistant, [[0]], acts={2: "conversationControl"}),
            )

        for sep in ("。", "；"):
            with self.subTest(sep=sep):
                split_turns = [_catalog_turn(0, f"我给母亲转了五百元{sep}金额别记。")]
                catalog = build_live_memory_evidence_catalog(split_turns)
                self.assertEqual(len(catalog), 2)
                frag_0, frag_1 = catalog[0]["evidenceId"], catalog[1]["evidenceId"]
                for claim in ("我给母亲转了五百元。", "我给母亲转了800元。"):
                    first_only = _draft(claim, [0], fragments=[frag_0])
                    with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
                        self._validate(split_turns, [first_only], [[0]])
                both_frags = _draft("我给母亲转了五百元。", [0], fragments=[frag_0, frag_1])
                with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
                    self._validate(split_turns, [both_frags], [[0]])
                safe_first = _draft("我给母亲转了钱。", [0], fragments=[frag_0])
                kept_safe, _ = self._validate(split_turns, [safe_first], [[0]])
                self.assertEqual(kept_safe, [safe_first])

        three_sent = [_catalog_turn(0, "我给母亲转了五百元。金额别记。我交了二百元水费。")]
        three_cat = build_live_memory_evidence_catalog(three_sent)
        self.assertEqual(len(three_cat), 3)
        refused_first = _draft("我给母亲转了500元。", [0], fragments=[three_cat[0]["evidenceId"]])
        other_third = _draft("我交了二百元水费。", [0], fragments=[three_cat[2]["evidenceId"]])
        kept_third, _ = self._validate(three_sent, [refused_first, other_third], [[0], [0]])
        self.assertEqual(kept_third, [other_third])

    def test_ambiguous_scope_and_other_transactions_not_expanded(self) -> None:
        same_sentence = [_catalog_turn(0, "我给母亲转了五百元，又交了二百元水费，金额别记。")]
        both_same = [_draft("我给母亲转了五百元。", [0]), _draft("我交了二百元水费。", [0])]
        kept_same, _ = self._validate(same_sentence, both_same, [[0], [0]])
        self.assertEqual(kept_same, both_same)

        two_before_refusal = [_catalog_turn(0, "我交了二百元水费。我给母亲转了五百元。金额别记。")]
        cat = build_live_memory_evidence_catalog(two_before_refusal)
        self.assertEqual(len(cat), 3)
        two_drafts = [
            _draft("我交了二百元水费。", [0], fragments=[cat[0]["evidenceId"]]),
            _draft("我给母亲转了五百元。", [0], fragments=[cat[1]["evidenceId"]]),
        ]
        kept_two, _ = self._validate(two_before_refusal, two_drafts, [[0], [0]])
        self.assertEqual(kept_two, two_drafts)

        two_before_next_turn = [
            _catalog_turn(0, "我给母亲转了五百元。我交了二百元水费。"),
            _catalog_turn(1, "金额别记。"),
        ]
        cat_next = build_live_memory_evidence_catalog(two_before_next_turn)
        drafts_next = [
            _draft("我给母亲转了五百元。", [0], fragments=[cat_next[0]["evidenceId"]]),
            _draft("我交了二百元水费。", [0], fragments=[cat_next[1]["evidenceId"]]),
        ]
        kept_next, _ = self._validate(
            two_before_next_turn,
            drafts_next,
            [[0], [0]],
            proof=_review(two_before_next_turn, [[0], [0]], acts={1: "conversationControl"}),
        )
        self.assertEqual(kept_next, drafts_next)

        mixed_next = [
            _catalog_turn(0, "我给母亲转了五百元。"),
            _catalog_turn(1, "我顺便说了金额别记。"),
        ]
        mixed_drafts = [_draft("我给母亲转了五百元。", [0]), _draft("我说了这件事。", [1])]
        kept_mixed, _ = self._validate(mixed_next, mixed_drafts, [[0], [1]])
        self.assertEqual(kept_mixed, mixed_drafts)

        three_turns = [
            _catalog_turn(0, "我给母亲转了五百元。"),
            _catalog_turn(1, "我给弟弟买了八百元球鞋。"),
            _catalog_turn(2, "金额别记。"),
        ]
        first_tx = _draft("我给母亲转了五百元。", [0])
        second_tx_bad = _draft("我给弟弟买了八百元球鞋。", [1])
        second_tx_safe = _draft("我给弟弟买了球鞋。", [1])
        kept_three, _ = self._validate(
            three_turns,
            [first_tx, second_tx_bad, second_tx_safe],
            [[0], [1], [1]],
            proof=_review(three_turns, [[0], [1], [1]], acts={2: "conversationControl"}),
        )
        self.assertEqual(kept_three, [first_tx, second_tx_safe])

    def test_refusal_never_establishes_new_support(self) -> None:
        turns = [
            _catalog_turn(0, "我给母亲转了五百元。"),
            _catalog_turn(1, "金额别记。"),
        ]
        proof = _review(turns, [[0]], acts={1: "conversationControl"})
        proof["memoryAssessments"][0] = {
            "memoryIndex": 0,
            "verdict": "unsupported",
            "supportingTurnIndices": [],
        }
        with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
            self._validate(turns, [_draft("我给母亲转了钱。", [0])], [[0]], proof=proof)

    def test_long_numeral_non_money_guard_and_non_money_terms(self) -> None:
        refusal_turns = [_catalog_turn(0, "我给母亲转了五百元，金额别记。")]
        for non_money in (
            "一" * 20000 + "个",
            "十" * 20000 + "个",
            "零" * 20000 + "个",
            "1" * 20000 + "个",
            "¥" + " " * 20000 + "x",
            "RMB" + " " * 20000 + "x",
            "人民币" + " " * 20000 + "x",
            "我买了两块砖。",
            "我给母亲转了两次钱。",
            "我提到rmbg模型。",
            "我住在xrmb100。",
            "我住在一单元。",
            "我买了元旦礼物。",
        ):
            with self.subTest(non_money=non_money[:24]):
                draft = _draft(non_money, [0])
                started = time.monotonic()
                kept, _ = self._validate(refusal_turns, [draft], [[0]])
                self.assertLess(time.monotonic() - started, 2.0)
                self.assertEqual(kept, [draft])

        long_money = _draft("十" * 20000 + "块", [0])
        started = time.monotonic()
        with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
            self._validate(refusal_turns, [long_money], [[0]])
        self.assertLess(time.monotonic() - started, 2.0)

    def test_quote_question_projection_and_atom_boundaries_preserved(self) -> None:
        for text in (
            '她说“我给母亲转了五百元，金额别记。”',
            "我给母亲转了五百元，金额别记吗？",
            "他说我给母亲转了五百元，金额别记。",
        ):
            with self.subTest(text=text):
                turns = [_catalog_turn(0, text)]
                draft = _draft("我给母亲转了五百元。", [0])
                kept_case, _ = self._validate(turns, [draft], [[0]])
                self.assertEqual(kept_case, [draft])

        for refusal_turn in ("他说金额别记。", "金额别记吗？", "“金额别记。”"):
            with self.subTest(refusal_turn=refusal_turn):
                turns = [_catalog_turn(0, "我给母亲转了五百元。"), _catalog_turn(1, refusal_turn)]
                draft = _draft("我给母亲转了五百元。", [0])
                kept_case, _ = self._validate(
                    turns,
                    [draft],
                    [[0]],
                    proof=_review(turns, [[0]], acts={1: "conversationControl"}),
                )
                self.assertEqual(kept_case, [draft])

        projected_turns = [_catalog_turn(0, "我给母亲转了五百元，金额别记。")]
        projected_draft = _draft("我给母亲转了500元。", [7])
        kept_proj, _ = self._validate(
            projected_turns,
            [projected_draft],
            [[0]],
            source_index_by_projected_index={0: 7},
        )
        self.assertEqual(kept_proj, [projected_draft])

        atom_draft = _draft("我给母亲转了500元。", [0], atom="a1")
        kept_atom, _ = self._validate(
            projected_turns,
            [atom_draft],
            [[0]],
            proof=_review(projected_turns, [[0]], atoms=["a1"]),
            responsibility_atom_ids=["a1"],
        )
        self.assertEqual(kept_atom, [atom_draft])


if __name__ == "__main__":
    unittest.main()
