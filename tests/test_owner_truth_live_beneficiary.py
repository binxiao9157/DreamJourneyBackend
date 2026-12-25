"""Focused unittest suite for narrow 'other did 把... for me' actor conflicts."""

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


def draft(text, indices, *, fragments=None, kind="experience"):
    field = "claim" if kind == "knowledge" else "summary"
    result = {
        "memoryKind": kind,
        field: text,
        "sourceTurnIndices": list(indices),
    }
    if fragments is not None:
        result["_sourceEvidenceFragmentIds"] = list(fragments)
    return result


def review(turns, supporting, *, acts=None, verdicts=None):
    acts = acts or {}
    verdicts = verdicts or {}
    return {
        "schemaVersion": LIVE_MEMORY_SUPPORT_SCHEMA_VERSION,
        "turnAssessments": [
            {"turnIndex": turn["index"], "speechAct": acts.get(turn["index"], "assertion")}
            for turn in turns
        ],
        "memoryAssessments": [
            {
                "memoryIndex": index,
                "verdict": verdicts.get(index, "supported"),
                "supportingTurnIndices": list(indices),
            }
            for index, indices in enumerate(supporting)
        ],
        "omittedFactBearingTurnIndices": [],
    }


def catalog_ids(turns):
    return [item["evidenceId"] for item in build_live_memory_evidence_catalog(turns)]


class BeneficiaryBaActorConflictTests(unittest.TestCase):
    def validate(self, turns, memories, supporting, **kwargs):
        proof = kwargs.pop("proof", None) or review(turns, supporting)
        proof_before = deepcopy(proof)
        memories_before = deepcopy(memories)
        try:
            return validate_live_memory_support_with_coverage(
                turns=turns,
                memories=memories,
                review=proof,
                **kwargs,
            )
        finally:
            self.assertEqual(proof, proof_before)
            self.assertEqual(memories, memories_before)

    def test_rejects_self_rewrite_and_keeps_faithful_original_and_sibling(self):
        turns = [user(0, "昨晚堂姐替我把阳台的滴灌定时器装好了。我把工具盒收进了储物间。")]
        f0, f1 = catalog_ids(turns)

        with_fragments = [
            draft("昨晚堂姐替我把阳台的滴灌定时器装好了。", [0], fragments=[f0]),
            draft("昨晚我把阳台的滴灌定时器装好了。", [0], fragments=[f0]),
            draft("我把工具盒收进了储物间。", [0], fragments=[f1]),
        ]
        kept, _ = self.validate(turns, with_fragments, [[0], [0], [0]])
        self.assertEqual(kept, [with_fragments[0], with_fragments[2]])

        without_fragments = [
            draft("昨晚堂姐替我把阳台的滴灌定时器装好了。", [0]),
            draft("昨晚我把阳台的滴灌定时器装好了。", [0]),
            draft("我把工具盒收进了储物间。", [0]),
        ]
        kept, _ = self.validate(turns, without_fragments, [[0], [0], [0]])
        self.assertEqual(kept, [without_fragments[0], without_fragments[2]])

        sole_turns = [user(0, "昨晚堂姐替我把阳台的滴灌定时器装好了。")]
        (sole_f0,) = catalog_ids(sole_turns)
        with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
            self.validate(
                sole_turns,
                [draft("昨晚我把阳台的滴灌定时器装好了。", [0], fragments=[sole_f0])],
                [[0]],
            )

    def test_rejects_variants_matching_same_action_and_knowledge_claim(self):
        cases = (
            ("昨晚舅舅替我把车库的电动门锁修好了。", "我把车库的电动门锁修好了。"),
            ("昨晚我妈替我把客厅的空气净化器滤网换好了。", "昨晚我把客厅的空气净化器滤网换好。"),
            ("昨晚同事替我把合同扫描件发好了。", "昨晚我把合同扫描件发好了。"),
            ("昨晚阿姨替我把次卧的被套换好了。", "昨晚我把次卧的被套换好了。"),
            ("昨晚我爸确实替我把院子的木栅栏漆好了。", "昨晚我把院子的木栅栏漆好了。"),
            ("昨晚姐姐已经替我把露台的遮阳帘收好了。", "昨晚我把露台的遮阳帘收好了。"),
            ("昨晚弟弟替我把书房的投影仪校准好了。", "昨晚我校准好了书房的投影仪。"),
            ("朋友昨晚替我把玄关的感应灯接好了。", "昨晚我把玄关的感应灯接好了。"),
        )
        for source, wrong in cases:
            with self.subTest(source=source, wrong=wrong):
                turns = [user(0, source)]
                (f0,) = catalog_ids(turns)
                memories = [
                    draft(source, [0], fragments=[f0]),
                    draft(wrong, [0], fragments=[f0]),
                ]
                kept, _ = self.validate(turns, memories, [[0], [0]])
                self.assertEqual(kept, [memories[0]])

        k_turns = [user(0, "昨晚妹妹替我把玄关的感应灯接好了。")]
        (kf0,) = catalog_ids(k_turns)
        k_memories = [
            draft("昨晚妹妹替我把玄关的感应灯接好了。", [0], fragments=[kf0]),
            draft("昨晚我把玄关的感应灯接好了。", [0], fragments=[kf0], kind="knowledge"),
        ]
        kept, _ = self.validate(k_turns, k_memories, [[0], [0]])
        self.assertEqual(kept, [k_memories[0]])

    def test_multi_sentence_fragment_cannot_borrow_other_sentence_support(self):
        turns = [user(0, "昨晚堂姐替我把阳台的滴灌定时器装好了。我也把阳台的滴灌定时器装好了。")]
        f0, f1 = catalog_ids(turns)

        isolated = [
            draft("昨晚堂姐替我把阳台的滴灌定时器装好了。", [0], fragments=[f0]),
            draft("昨晚我把阳台的滴灌定时器装好了。", [0], fragments=[f0]),
            draft("我也把阳台的滴灌定时器装好了。", [0], fragments=[f1]),
        ]
        kept, _ = self.validate(turns, isolated, [[0], [0], [0]])
        self.assertEqual(kept, [isolated[0], isolated[2]])

        both_bound = [draft("昨晚我把阳台的滴灌定时器装好了。", [0], fragments=[f0, f1])]
        kept, _ = self.validate(turns, both_bound, [[0]])
        self.assertEqual(kept, both_bound)

    def test_preserves_protected_boundaries(self):
        cases = (
            # Self doing something for someone else or non-self beneficiary.
            ("昨晚我替堂姐把阳台的滴灌定时器装好了。", "昨晚我把阳台的滴灌定时器装好了。"),
            ("昨晚我替我爸把车库的电动门锁修好了。", "昨晚我把车库的电动门锁修好了。"),
            ("昨晚堂姐替我爸把阳台的滴灌定时器装好了。", "昨晚我把阳台的滴灌定时器装好了。"),
            ("昨晚堂姐替我们把阳台的滴灌定时器装好了。", "昨晚我把阳台的滴灌定时器装好了。"),
            # Other helping/giving or non-ba phrasing.
            ("昨晚堂姐帮我把阳台的滴灌定时器装好了。", "昨晚我把阳台的滴灌定时器装好了。"),
            ("昨晚堂姐给我把阳台的滴灌定时器装好了。", "昨晚我把阳台的滴灌定时器装好了。"),
            ("昨晚堂姐替我装好了滴灌定时器。", "昨晚我装好了滴灌定时器。"),
            # Collaboration / joint / additive markers.
            ("昨晚堂姐和我一起把阳台的滴灌定时器装好了。", "昨晚我把阳台的滴灌定时器装好了。"),
            ("昨晚我和堂姐一起把阳台的滴灌定时器装好了。", "昨晚我把阳台的滴灌定时器装好了。"),
            ("昨晚堂姐跟我一起替我把阳台的滴灌定时器装好了。", "昨晚我把阳台的滴灌定时器装好了。"),
            ("昨晚堂姐替我把阳台的滴灌定时器一起装好了。", "昨晚我把阳台的滴灌定时器装好了。"),
            ("昨晚堂姐替我把阳台的滴灌定时器共同装好了。", "昨晚我把阳台的滴灌定时器装好了。"),
            ("昨晚堂姐替我把阳台的滴灌定时器各自装好了。", "昨晚我把阳台的滴灌定时器装好了。"),
            ("昨晚堂姐也替我把阳台的滴灌定时器装好了。", "昨晚我把阳台的滴灌定时器装好了。"),
            ("昨晚堂姐只替我把阳台的滴灌定时器装好了。", "昨晚我把阳台的滴灌定时器装好了。"),
            # Different time or different object.
            ("昨晚堂姐替我把阳台的滴灌定时器装好了。", "今晚我把阳台的滴灌定时器装好了。"),
            ("昨晚堂姐替我把阳台的滴灌定时器装好了。", "昨晚我把露台的滴灌定时器装好了。"),
            ("昨晚堂姐替我把阳台的滴灌定时器装好了。", "昨晚我把滴灌定时器装好了。"),
            # Negation, intent, uncertainty, conditional, question, quotes, negative draft.
            ("昨晚堂姐没替我把阳台的滴灌定时器装好了。", "昨晚我把阳台的滴灌定时器装好了。"),
            ("昨晚堂姐打算替我把阳台的滴灌定时器装好了。", "昨晚我把阳台的滴灌定时器装好了。"),
            ("昨晚堂姐可能替我把阳台的滴灌定时器装好了。", "昨晚我把阳台的滴灌定时器装好了。"),
            ("如果昨晚堂姐替我把阳台的滴灌定时器装好了，我就请她喝茶。", "昨晚我把阳台的滴灌定时器装好了。"),
            ("昨晚堂姐替我把阳台的滴灌定时器装好了吗？", "昨晚我把阳台的滴灌定时器装好了。"),
            ('“昨晚堂姐替我把阳台的滴灌定时器装好了”', "昨晚我把阳台的滴灌定时器装好了。"),
            ('堂姐说：“昨晚堂姐替我把阳台的滴灌定时器装好了”', "昨晚我把阳台的滴灌定时器装好了。"),
            ("昨晚堂姐替我把阳台的滴灌定时器装好了。", "昨晚我没把阳台的滴灌定时器装好了。"),
        )
        for source, kept_text in cases:
            with self.subTest(source=source, kept_text=kept_text):
                turns = [user(0, source)]
                fids = catalog_ids(turns)
                memories = [draft(kept_text, [0], fragments=fids)]
                kept, assessments = self.validate(turns, memories, [[0]])
                if source.endswith("？"):
                    self.assertEqual(kept, [])
                    self.assertEqual(assessments[0]["speechAct"], "conversationControl")
                else:
                    self.assertEqual(kept, memories)

    def test_later_contradictory_evidence_and_adjacent_corrections(self):
        # Same-turn later self-action statement preserves claim.
        same_turn = [user(0, "昨晚堂姐替我把阳台的滴灌定时器装好了。后来我把阳台的滴灌定时器装好了。")]
        st_f0, st_f1 = catalog_ids(same_turn)
        st_memories = [draft("昨晚我把阳台的滴灌定时器装好了。", [0], fragments=[st_f0, st_f1])]
        kept, _ = self.validate(same_turn, st_memories, [[0]])
        self.assertEqual(kept, st_memories)

        # Same-turn explicit self-correction preserves claim.
        same_repair = [user(0, "昨晚堂姐替我把阳台的滴灌定时器装好了，我刚说错了，是我装好的。")]
        (sr_f0,) = catalog_ids(same_repair)
        sr_memories = [draft("昨晚我把阳台的滴灌定时器装好了。", [0], fragments=[sr_f0])]
        kept, _ = self.validate(same_repair, sr_memories, [[0]])
        self.assertEqual(kept, sr_memories)

        # Cross-turn bound together with later self-action preserves claim.
        cross_turns = [
            user(0, "昨晚堂姐替我把阳台的滴灌定时器装好了。"),
            user(1, "后来我也把阳台的滴灌定时器装好了。"),
        ]
        ct_f0, ct_f1 = catalog_ids(cross_turns)
        ct_both = [draft("昨晚我把阳台的滴灌定时器装好了。", [0, 1], fragments=[ct_f0, ct_f1])]
        kept, _ = self.validate(cross_turns, ct_both, [[0, 1]])
        self.assertEqual(kept, ct_both)

        # Cross-turn single-turn binding still rejects Turn 0's wrong draft when sibling exists.
        ct_split = [
            draft("昨晚堂姐替我把阳台的滴灌定时器装好了。", [0], fragments=[ct_f0]),
            draft("昨晚我把阳台的滴灌定时器装好了。", [0], fragments=[ct_f0]),
            draft("后来我也把阳台的滴灌定时器装好了。", [1], fragments=[ct_f1]),
        ]
        kept, _ = self.validate(cross_turns, ct_split, [[0], [0], [1]])
        self.assertEqual(kept, [ct_split[0], ct_split[2]])

        # Adjacent next-turn self-correction vetoes rejection of Turn 0 draft.
        self_repair_turns = [
            user(0, "昨晚堂姐替我把阳台的滴灌定时器装好了。"),
            user(1, "我刚说错了，是我装好的。"),
        ]
        rep_f0, rep_f1 = catalog_ids(self_repair_turns)
        rep_memories = [
            draft("昨晚我把阳台的滴灌定时器装好了。", [0], fragments=[rep_f0]),
            draft("是我装好的。", [1], fragments=[rep_f1]),
        ]
        rep_proof = review(self_repair_turns, [[0], [1]], acts={1: "correction"})
        kept, _ = self.validate(self_repair_turns, rep_memories, [[0], [1]], proof=rep_proof)
        self.assertEqual(kept, rep_memories)

        # Adjacent next-turn other-correction still rejects Turn 0 wrong draft.
        other_repair_turns = [
            user(0, "昨晚堂姐替我把阳台的滴灌定时器装好了。"),
            user(1, "我刚说错了，是堂姐装好的。"),
        ]
        orep_f0, orep_f1 = catalog_ids(other_repair_turns)
        orep_memories = [
            draft("昨晚堂姐替我把阳台的滴灌定时器装好了。", [0], fragments=[orep_f0]),
            draft("昨晚我把阳台的滴灌定时器装好了。", [0], fragments=[orep_f0]),
            draft("是堂姐装好的。", [1], fragments=[orep_f1]),
        ]
        orep_proof = review(other_repair_turns, [[0], [0], [1]], acts={1: "correction"})
        kept, _ = self.validate(other_repair_turns, orep_memories, [[0], [0], [1]], proof=orep_proof)
        self.assertEqual(kept, [orep_memories[0], orep_memories[2]])


if __name__ == "__main__":
    unittest.main()
