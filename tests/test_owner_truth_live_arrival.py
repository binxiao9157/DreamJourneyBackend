"""Synthetic unittest coverage for aborted follow/accompany arrival conflict vetoes."""
from copy import deepcopy
import unittest

from app.services.owner_truth_live_memory_contract_errors import LiveMemoryContractFailure
from app.services.owner_truth_live_memory_support import (
    LIVE_MEMORY_SUPPORT_SCHEMA_VERSION,
    _af_has_aborted_follow_conflict,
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


class AbortedFollowArrivalConflictTests(unittest.TestCase):
    def validate(self, turns, memories, supporting, **kwargs):
        proof = kwargs.pop("proof", None) or review(turns, supporting)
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

    def test_aborted_follow_rejects_affirmed_arrival_keeps_correct_and_siblings(self):
        cases = (
            (
                "周五晚上我本来打算陪表姐去美术馆，半路遇上封路，没能赶到。",
                "周五晚上我陪表姐去了美术馆。",
                "周五晚上我没能陪表姐赶到美术馆。",
            ),
            (
                "昨天下午我原本准备陪朋友去图书馆，途中受阻没有到达，我顺便买了咖啡。",
                "昨天下午我陪朋友到达了图书馆。",
                "昨天下午我顺便买了咖啡。",
            ),
            (
                "周六上午我原打算跟同事前往展馆，半途耽搁没去成，我就在街角拍了张照片。",
                "周六上午我和同事一起去了展馆。",
                "周六上午我在街角拍了张照片。",
            ),
            (
                "3月12日下午我本来计划带弟弟赶去车站，结果路上被拦住没能抵达，只好原路返回。",
                "3月12日下午我陪弟弟抵达了车站。",
                "3月12日下午我只好原路返回。",
            ),
            (
                "昨晚我本想同邻居去码头，半路遇阻没到，后来回家早睡了。",
                "昨天晚上我同邻居到了码头。",
                "昨晚我回家早睡了。",
            ),
            (
                "星期三晚上我本来说好陪妈妈去剧场，结果中途折返未能抵达，改天再约。",
                "周三晚上我陪妈妈顺利赶到了剧场。",
                "我本来打算星期三晚上陪妈妈去剧场，但没能抵达。",
            ),
            (
                "昨天晚上我本来打算陪同学去展览馆看展，半路遇阻没能到达。",
                "昨晚我陪同学去了展览馆。",
                "昨天晚上我没能陪同学到达展览馆。",
            ),
            (
                "周五晚上我本来打算陪表姐去美术馆，结果遇到什么麻烦，没能赶到，我顺便买了一瓶水。",
                "周五晚上我陪表姐去了美术馆。",
                "周五晚上我顺便买了一瓶水。",
            ),
            (
                "周五晚上我本来打算陪表姐去美术馆，半路遇阻没能赶到，后来我改去了书店。",
                "周五晚上我陪表姐去了美术馆。",
                "后来我改去了书店。",
            ),
            (
                "周五晚上我本来打算陪表姐去美术馆，半路遇阻没能到，我陪表姐在附近逛了逛。",
                "周五晚上我陪表姐去了美术馆。",
                "我陪表姐在附近逛了逛。",
            ),
        )
        for source, rejected, kept in cases:
            with self.subTest(source=source):
                turns = [user(0, source)]
                memories = [draft(rejected, [0]), draft(kept, [0])]
                self.assertEqual(self.validate(turns, memories, [[0], [0]]), [memories[1]])

    def test_aborted_follow_sole_affirmed_draft_loses_coverage(self):
        for source, wrong in (
            ("周五晚上我本来打算陪表姐去美术馆，半路遇上封路，没能赶到。", "周五晚上我陪表姐去了美术馆。"),
            ("昨天下午我原打算跟朋友去医院，途中受阻，没去成。", "昨天下午我跟朋友到了医院。"),
            ("5月3日上午我本来准备陪室友前往展厅，半路耽搁未到达。", "5月3日上午我陪室友抵达了展厅。"),
            ("昨晚我本想同阿姨去剧场，半途遇阻没能抵达。", "昨天晚上我与阿姨赶到了剧场。"),
            ("周二下午我本来打算陪表哥去公园，路上出状况没有到达。", "星期二下午我陪表哥去公园了。"),
            ("我周六本来打算陪小姨去市天文馆却在半路遇上封路没能抵达。", "我周六已经陪小姨抵达了市天文馆。"),
            ("星期一下午我原本打算陪室友去植物园，却在途中碰上暴雨积水没能赶到。", "周一下午我陪室友到了植物园。"),
        ):
            with self.subTest(source=source):
                with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
                    self.validate([user(0, source)], [draft(wrong, [0])], [[0]])

    def test_aborted_follow_keeps_correct_non_arrival_and_route_drafts(self):
        source = "周五晚上我本来打算陪表姐去美术馆，半路遇上封路，没能赶到。"
        for kept in (
            "周五晚上我没能陪表姐赶到美术馆。",
            "周五晚上我没去成美术馆。",
            "周五晚上我未能陪表姐抵达美术馆。",
            "周五晚上我本来打算陪表姐去美术馆，但没能赶到。",
            "周五晚上我陪表姐去美术馆的路上遇到了雨。",
            "周五晚上我陪表姐去了美术馆，但没能抵达。",
            "周五晚上我打算陪表姐去美术馆。",
            "周五晚上我差点陪表姐到了美术馆。",
            "周五晚上我陪表姐可能到了美术馆。",
            "周五晚上我陪表姐到了美术馆吗？",
        ):
            with self.subTest(kept=kept):
                memories = [draft(kept, [0])]
                self.assertEqual(self.validate([user(0, source)], memories, [[0]]), memories)

    def test_aborted_follow_protections(self):
        for source, kept in (
            ("如果周五晚上我本来打算陪表姐去美术馆，半路遇阻没能赶到，我们会改天去。", "周五晚上我陪表姐去了美术馆。"),
            ("朋友说“周五晚上我本来打算陪表姐去美术馆，半路遇阻没能赶到”。", "周五晚上我陪表姐去了美术馆。"),
            ("表姐说周五晚上我本来打算陪表姐去美术馆，半路遇阻没能赶到。", "周五晚上我陪表姐去了美术馆。"),
            ("听说周五晚上我本来打算陪表姐去美术馆，半路遇阻没能赶到。", "周五晚上我陪表姐去了美术馆。"),
            ("周五晚上我本来打算陪表姐去美术馆，半路遇阻没能赶到吗？", "周五晚上我陪表姐去了美术馆。"),
            ("是不是周五晚上我本来打算陪表姐去美术馆，半路遇阻没能到？", "周五晚上我陪表姐去了美术馆。"),
            ("周五晚上我本来打算陪表姐去美术馆，半路遇阻，不确定最后到没到。", "周五晚上我陪表姐去了美术馆。"),
            ("周五晚上我本来打算陪表姐去美术馆，半路遇阻，可能没能赶到。", "周五晚上我陪表姐去了美术馆。"),
            ("周五晚上我本来打算陪表姐去美术馆，半路遇阻没能到，我也记不清后来到没到了。", "周五晚上我陪表姐去了美术馆。"),
            ("周五晚上我本来打算陪表姐去美术馆，半路遇阻没能赶到，后来绕路还是到了。", "周五晚上我陪表姐去了美术馆。"),
            ("周五晚上我本来打算陪表姐去美术馆，半路遇阻没能到。其实最后我还是陪表姐抵达了美术馆。", "周五晚上我陪表姐去了美术馆。"),
            ("周五晚上我本来打算陪表姐去美术馆，半路遇阻没能到。之后我陪她确实到了。", "周五晚上我陪表姐去了美术馆。"),
            ("周五晚上我本来打算陪表姐去美术馆，同行的朋友没到。", "周五晚上我陪表姐去了美术馆。"),
            ("周二上午我原本计划陪妹妹去博物馆，却在半路同行的朋友没能到达。", "周二上午我陪妹妹到了博物馆。"),
            ("周五晚上我本来打算陪表姐去美术馆，半路遇阻差点没赶到。", "周五晚上我陪表姐去了美术馆。"),
            ("周五晚上我本来打算陪表姐去美术馆，半路遇阻没能赶到。", "周六晚上我陪表姐去了美术馆。"),
            ("周五晚上我本来打算陪表姐去美术馆，半路遇阻没能赶到。", "周五下午我陪表姐去了美术馆。"),
            ("周五晚上我本来打算陪表姐去美术馆，半路遇阻没能赶到。", "我陪表姐去了美术馆。"),
            ("我本来打算陪表姐去美术馆，半路遇阻没能赶到。", "周五晚上我陪表姐去了美术馆。"),
            ("周五晚上我本来打算陪表姐去美术馆，半路遇阻没能赶到。", "周五晚上我陪表姐去了博物馆。"),
            ("周五晚上我本来打算陪表姐去东门广场，半路遇阻没能赶到。", "周五晚上我陪表姐去了东门。"),
            ("周五晚上我本来打算陪表姐去美术馆，半路遇阻没能赶到。", "周五晚上我陪表妹去了美术馆。"),
            ("周五晚上表姐本来打算陪我去美术馆，半路遇阻没能赶到。", "周五晚上我陪表姐去了美术馆。"),
            ("周五晚上我本来打算陪表姐去美术馆，半路遇阻没能赶到。", "周五晚上表姐陪我去了美术馆。"),
        ):
            with self.subTest(source=source, kept=kept):
                memories = [draft(kept, [0])]
                expected = [] if source.endswith("？") else memories
                self.assertEqual(self.validate([user(0, source)], memories, [[0]]), expected)

    def test_aborted_follow_guard_does_not_override_actor_contract(self):
        source = "周五晚上我本来打算陪表姐去美术馆，半路遇阻没能赶到。"
        wrong = "周五晚上弟弟陪表姐去了美术馆。"
        self.assertFalse(_af_has_aborted_follow_conflict(source, source, wrong, None))
        with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
            self.validate([user(0, source)], [draft(wrong, [0])], [[0]])

    def test_aborted_follow_correction_later_arrival_and_cross_turn_scope(self):
        corr_turns = [
            user(0, "周五晚上我本来打算陪表姐去美术馆，半路遇阻没能赶到。"),
            user(1, "我刚说错了，周五晚上我其实陪表姐抵达了美术馆。"),
        ]
        corr_memories = [draft("周五晚上我陪表姐去了美术馆。", [0]), draft("周五晚上我其实陪表姐抵达了美术馆。", [1])]
        self.assertEqual(
            self.validate(
                corr_turns,
                corr_memories,
                [[0], [1]],
                proof=review(corr_turns, [[0], [1]], acts={1: "correction"}),
            ),
            corr_memories,
        )

        later_turns = [
            user(0, "周五晚上我本来打算陪表姐去美术馆，半路遇阻没能赶到。"),
            user(1, "后来我绕路还是陪表姐到了美术馆。"),
        ]
        first, second = [item["evidenceId"] for item in build_live_memory_evidence_catalog(later_turns)]
        combined = draft("周五晚上我陪表姐去了美术馆。", [3, 4], fragments=[first, second], atom="a")
        self.assertEqual(
            self.validate(
                later_turns,
                [combined],
                [[0, 1]],
                proof=review(later_turns, [[0, 1]], atoms=["a"]),
                responsibility_atom_ids=["a"],
                source_index_by_projected_index={0: 3, 1: 4},
            ),
            [combined],
        )

        diff_time_turns = [
            user(0, "周五晚上我本来打算陪表姐去美术馆，半路遇阻没能赶到。"),
            user(1, "周六上午我陪表姐去了美术馆。"),
        ]
        diff_memories = [
            draft("周五晚上我陪表姐去了美术馆。", [0]),
            draft("周六上午我陪表姐去了美术馆。", [1]),
        ]
        with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
            self.validate(diff_time_turns, diff_memories, [[0], [1]])
        diff_memories.append(draft("周五晚上我没能陪表姐赶到美术馆。", [0]))
        self.assertEqual(
            self.validate(diff_time_turns, diff_memories, [[0], [1], [0]]),
            [diff_memories[1], diff_memories[2]],
        )

        split_turns = [
            user(0, "周五晚上我本来打算陪表姐去美术馆。"),
            user(1, "半路遇阻没能赶到。"),
        ]
        split_memories = [draft("周五晚上我陪表姐去了美术馆。", [0])]
        self.assertFalse(_af_has_aborted_follow_conflict(
            split_turns[0]["text"], split_turns[0]["text"],
            split_memories[0]["summary"], split_turns[1]["text"],
        ))
        with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
            self.validate(split_turns, split_memories, [[0]])
        split_correct = [
            draft("周五晚上我本来打算陪表姐去美术馆。", [0]),
            draft("半路遇阻没能赶到。", [1]),
        ]
        self.assertEqual(self.validate(split_turns, split_correct, [[0], [1]]), split_correct)


if __name__ == "__main__":
    unittest.main()
