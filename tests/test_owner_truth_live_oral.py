"""Synthetic unittest coverage for single-turn explicit oral self-correction vetoes."""
from copy import deepcopy
import unittest

from app.services.owner_truth_live_memory_contract_errors import LiveMemoryContractFailure
from app.services.owner_truth_live_memory_support import (
    LIVE_MEMORY_SUPPORT_SCHEMA_VERSION,
    _explicit_oral_self_correction_conflict,
    build_live_memory_evidence_catalog,
    validate_live_memory_support_with_coverage,
)


def user(index, text):
    return {"index": index, "role": "user", "text": text}


def draft(text, indices, *, fragments=None, atom=None):
    item = {"memoryKind": "experience", "summary": text, "sourceTurnIndices": indices}
    if fragments is not None:
        item["_sourceEvidenceFragmentIds"] = fragments
    if atom is not None:
        item["_atomIds"] = [atom]
    return item


def review(turns, supporting, *, acts=None, atoms=None, omitted=None):
    acts = acts or {}
    payload = {
        "schemaVersion": LIVE_MEMORY_SUPPORT_SCHEMA_VERSION,
        "turnAssessments": [
            {"turnIndex": turn["index"], "speechAct": acts.get(turn["index"], "assertion")}
            for turn in turns
        ],
        "memoryAssessments": [
            {"memoryIndex": idx, "verdict": "supported", "supportingTurnIndices": indices}
            for idx, indices in enumerate(supporting)
        ],
        "omittedFactBearingTurnIndices": omitted or [],
    }
    if atoms is not None:
        payload.update(responsibilityAtomIds=atoms, omittedOwnedAtomIds=[])
    return payload


class OralSelfCorrectionTests(unittest.TestCase):
    def validate(self, turns, memories, supporting, *, acts=None, proof=None, **kwargs):
        proof = proof or review(turns, supporting, acts=acts)
        proof_before = deepcopy(proof)
        memories_before = deepcopy(memories)
        try:
            kept, _ = validate_live_memory_support_with_coverage(
                turns=turns, memories=memories, review=proof, **kwargs
            )
            return kept
        finally:
            self.assertEqual(proof, proof_before)
            self.assertEqual(memories, memories_before)

    def test_explicit_oral_self_correction_rejects_first_clause_keeps_corrected(self):
        cases = (
            (
                "昨天我在档案室打印了回执，不对，口误，是扫描了回执，没打印回执。",
                "昨天我在档案室打印了回执。",
                "昨天我在档案室扫描了回执。",
            ),
            (
                "前天下午我在温室移栽了那批幼苗，不对，我说错了，是修剪了那批幼苗，没有移栽那批幼苗。",
                "前天下午我在温室移栽了那批幼苗。",
                "前天下午我在温室修剪了那批幼苗。",
            ),
            (
                "上周三我在驿站寄出了邮包，不是，记错了，是暂存了邮包，并没有寄出邮包。",
                "上周三我在驿站寄出了邮包。",
                "上周三我在驿站暂存了邮包。",
            ),
            (
                "2026年12月18日上午我在录音棚录制了样带，不对，口误，是只剪辑了样带，我没录制过样带。",
                "2026年12月18日上午我在录音棚录制了样带。",
                "2026年12月18日上午我在录音棚剪辑了样带。",
            ),
            (
                "昨晚我在车库补漆了挡板，不对，口误，是打蜡了挡板，没补漆。",
                "昨晚我在车库补漆了挡板。",
                "昨晚我在车库打蜡了挡板。",
            ),
            (
                "前天我在柜台出租了铺面，不对，口误，是转让了铺面，没出租铺面。",
                "前天我在柜台出租了铺面。",
                "前天我在柜台转让了铺面。",
            ),
            (
                "昨天我在档案馆借阅了卷宗，不对，口误，是归还了卷宗，没借阅卷宗。",
                "昨天我在档案馆借阅了卷宗。",
                "昨天我在档案馆归还了卷宗。",
            ),
        )
        for source, rejected, kept in cases:
            with self.subTest(source=source):
                turns = [user(0, source)]
                memories = [draft(rejected, [0]), draft(kept, [0])]
                self.assertEqual(
                    self.validate(turns, memories, [[0], [0]], acts={0: "correction"}),
                    [memories[1]],
                )

    def test_explicit_oral_self_correction_preserves_other_turn_facts(self):
        turns = [
            user(0, "昨天我在实验室称量了试样，不对，口误，是加热了试样，没称量试样。"),
            user(1, "随后我锁好了冷柜。"),
        ]
        memories = [
            draft("昨天我在实验室称量了试样。", [0]),
            draft("昨天我在实验室加热了试样。", [0]),
            draft("随后我锁好了冷柜。", [1]),
        ]
        self.assertEqual(
            self.validate(
                turns, memories, [[0], [0], [1]], acts={0: "correction", 1: "assertion"}
            ),
            memories[1:],
        )

    def test_explicit_oral_self_correction_sole_wrong_draft_raises(self):
        for source, wrong in (
            (
                "昨天我在展厅悬挂了横幅，不对，口误，是撤下了横幅，没悬挂横幅。",
                "昨天我在展厅悬挂了横幅。",
            ),
            (
                "前天晚上我在维修间焊牢了支架，不对，口误，是拧紧了支架，压根没焊牢支架。",
                "前天晚上我在维修间焊牢了支架",
            ),
        ):
            with self.subTest(source=source):
                with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
                    self.validate(
                        [user(0, source)], [draft(wrong, [0])], [[0]], acts={0: "correction"}
                    )

    def test_protects_wrong_act_next_turn_and_cross_atom_scope(self):
        source = "昨天我在档案室打印了回执，不对，口误，是扫描了回执，没打印回执。"
        wrong = "昨天我在档案室打印了回执。"

        # Non-correction speech act must not trigger veto.
        memories = [draft(wrong, [0])]
        self.assertEqual(
            self.validate([user(0, source)], memories, [[0]], acts={0: "assertion"}),
            memories,
        )

        # Next-turn correction must not leave the correction turn uncovered.
        turns = [
            user(0, "昨天我在档案室打印了回执。"),
            user(1, "不对，口误，是扫描了回执，没打印回执。"),
        ]
        with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
            self.validate(
                turns, [draft(wrong, [0])], [[0]], acts={0: "assertion", 1: "correction"}
            )
        first, second = [item["evidenceId"] for item in build_live_memory_evidence_catalog(turns)]
        combined = draft(wrong, [0, 1], fragments=[first, second])
        self.assertEqual(
            self.validate(
                turns, [combined], [[0, 1]], acts={0: "assertion", 1: "correction"}
            ),
            [combined],
        )
        # Two-turn correction: old draft superseded, corrected draft separately supported.
        old = draft(wrong, [0], fragments=[first])
        corrected = draft("昨天我在档案室扫描了回执。", [0, 1], fragments=[first, second])
        superseded_proof = review(
            turns, [[], [0, 1]], acts={0: "assertion", 1: "correction"}
        )
        superseded_proof["memoryAssessments"][0]["verdict"] = "superseded"
        self.assertEqual(
            self.validate(
                turns, [old, corrected], [[0], [0, 1]], proof=superseded_proof
            ),
            [corrected],
        )
        invalid_superseded_proof = deepcopy(superseded_proof)
        invalid_superseded_proof["memoryAssessments"][0]["supportingTurnIndices"] = [0]
        with self.assertRaisesRegex(LiveMemoryContractFailure, "evidenceInvalid"):
            self.validate(
                turns, [old, corrected], [[0], [0, 1]], proof=invalid_superseded_proof
            )

        # Atom-scoped / projected validation must not trigger veto.
        single_turns = [user(0, source)]
        (frag,) = [item["evidenceId"] for item in build_live_memory_evidence_catalog(single_turns)]
        scoped = draft(wrong, [7], fragments=[frag], atom="a")
        self.assertEqual(
            self.validate(
                single_turns,
                [scoped],
                [[0]],
                proof=review(single_turns, [[0]], acts={0: "correction"}, atoms=["a"]),
                responsibility_atom_ids=["a"],
                source_index_by_projected_index={0: 7},
            ),
            [scoped],
        )

    def test_protects_mismatch_uncertain_other_quote_hypothetical_and_both_done(self):
        cases = (
            # Different object in correction or negation.
            (
                "昨天我在档案室打印了回执，不对，口误，是扫描了凭证，没打印回执。",
                "昨天我在档案室打印了回执。",
            ),
            (
                "昨天我在档案室打印了回执，不对，口误，是扫描了回执，没打印凭证。",
                "昨天我在档案室打印了回执。",
            ),
            # Negates a different action.
            (
                "昨天我在档案室打印了回执，不对，口误，是扫描了回执，没扫描回执。",
                "昨天我在档案室打印了回执。",
            ),
            # Same action repeated.
            (
                "昨天我在档案室打印了回执，不对，口误，是打印了回执，没打印回执。",
                "昨天我在档案室打印了回执。",
            ),
            # Missing explicit self-correction cue.
            (
                "昨天我在档案室打印了回执，不对，是扫描了回执，没打印回执。",
                "昨天我在档案室打印了回执。",
            ),
            # Uncertain / hedged / interrogative.
            (
                "昨天我在档案室打印了回执，不对，可能口误，是扫描了回执，没打印回执。",
                "昨天我在档案室打印了回执。",
            ),
            (
                "昨天我在档案室打印了回执，不对，口误，好像是扫描了回执，没打印回执。",
                "昨天我在档案室打印了回执。",
            ),
            (
                "昨天我在档案室打印了回执，不对，口误，是扫描了回执吧，没打印回执。",
                "昨天我在档案室打印了回执。",
            ),
            (
                "昨天我在档案室打印了回执，不对，口误，是扫描了回执，没打印回执？",
                "昨天我在档案室打印了回执。",
            ),
            # Other person in first, correction, or negation clause.
            (
                "昨天表哥在档案室打印了回执，不对，口误，是扫描了回执，没打印回执。",
                "昨天表哥在档案室打印了回执。",
            ),
            (
                "昨天我在档案室打印了回执，不对，口误，是同事扫描了回执，没打印回执。",
                "昨天我在档案室打印了回执。",
            ),
            (
                "昨天我在档案室打印了回执，不对，口误，是表姐扫描了回执，没打印回执。",
                "昨天我在档案室打印了回执。",
            ),
            (
                "昨天我在档案室打印了回执，不对，口误，是扫描了回执，他没打印回执。",
                "昨天我在档案室打印了回执。",
            ),
            # Hypothetical framing.
            (
                "如果昨天我在档案室打印了回执，不对，口误，是扫描了回执，没打印回执。",
                "昨天我在档案室打印了回执。",
            ),
            # Actually did both / sequential / incomplete negation.
            (
                "昨天我在档案室打印了回执，不对，口误，是又扫描了回执，没打印回执。",
                "昨天我在档案室打印了回执。",
            ),
            (
                "昨天我在档案室打印了回执，不对，口误，是先扫描了回执，没打印回执。",
                "昨天我在档案室打印了回执。",
            ),
            (
                "昨天我在档案室打印了回执，不对，口误，是扫描了回执，没打印回执，后来又打印了回执。",
                "昨天我在档案室打印了回执。",
            ),
            (
                "昨天我在档案室打印了回执，不对，口误，是扫描了回执，没打印完回执。",
                "昨天我在档案室打印了回执。",
            ),
            (
                "昨天我在档案室先打印了回执，不对，口误，是扫描了回执，没先打印回执。",
                "昨天我在档案室先打印了回执。",
            ),
            # Non-verbatim draft (differs from first clause).
            (
                "昨天我在档案室打印了回执，不对，口误，是扫描了回执，没打印回执。",
                "我在档案室打印了回执。",
            ),
            (
                "昨天我在档案室打印了回执，不对，口误，是扫描了回执，没打印回执。",
                "昨天我在档案室没打印回执。",
            ),
        )
        for source, kept in cases:
            with self.subTest(source=source, kept=kept):
                memories = [draft(kept, [0])]
                self.assertEqual(
                    self.validate([user(0, source)], memories, [[0]], acts={0: "correction"}),
                    [] if source.endswith("？") else memories,
                )

    def test_quoted_colleague_speech_helper_and_attribution_contract(self):
        source = "同事说“昨天我在档案室打印了回执，不对，口误，是扫描了回执，没打印回执。”"
        unattributed = "昨天我在档案室打印了回执。"
        # Dedicated helper must not trigger on quoted speech.
        self.assertFalse(
            _explicit_oral_self_correction_conflict(source, source, unattributed)
        )
        # Formal entry must reject dropping colleague attribution to first person.
        with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
            self.validate(
                [user(0, source)],
                [draft(unattributed, [0])],
                [[0]],
                acts={0: "correction"},
            )
        # Full attributed draft must be preserved.
        attributed = draft(source, [0])
        self.assertEqual(
            self.validate(
                [user(0, source)],
                [attributed],
                [[0]],
                acts={0: "correction"},
            ),
            [attributed],
        )


if __name__ == "__main__":
    unittest.main()
