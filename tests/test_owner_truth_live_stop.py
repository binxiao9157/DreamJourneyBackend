"""Unit tests for narrow solo-departure + handoff aborted-follow conflict detection."""

from copy import deepcopy
import unittest

from app.services.owner_truth_live_memory_contract_errors import LiveMemoryContractFailure
from app.services.owner_truth_live_memory_support import (
    LIVE_MEMORY_SUPPORT_SCHEMA_VERSION,
    _MEANING_SRC_DEST_RE,
    _meaning_has_aborted_follow_conflict,
    build_live_memory_evidence_catalog,
    validate_live_memory_support_with_coverage,
)


def _user(index, text):
    return {"index": index, "role": "user", "text": text}


def _memory(text, indices, evidence_ids, *, polarity="unknown"):
    return {
        "memoryKind": "experience",
        "summary": text,
        "sourceTurnIndices": indices,
        "evidenceFragmentIds": evidence_ids,
        "facets": {"habits": [], "values": [], "emotions": []},
        "factType": "event",
        "dimensions": ["lifeEvents"],
        "predicate": "occurred",
        "object": None,
        "qualifiers": {
            "polarity": polarity,
            "strengthExpression": None,
            "superlativeAsserted": False,
            "currentApplicability": "unknown",
            "validTime": {
                "start": None,
                "end": None,
                "precision": "unknown",
                "expression": None,
            },
            "place": None,
            "scenario": None,
        },
    }


def _review(turns, supporting):
    return {
        "schemaVersion": LIVE_MEMORY_SUPPORT_SCHEMA_VERSION,
        "turnAssessments": [
            {"turnIndex": turn["index"], "speechAct": "assertion"} for turn in turns
        ],
        "memoryAssessments": [
            {
                "memoryIndex": idx,
                "verdict": "supported",
                "supportingTurnIndices": sup,
            }
            for idx, sup in enumerate(supporting)
        ],
        "omittedFactBearingTurnIndices": [],
    }


class SoloHandoffAbortedFollowTests(unittest.TestCase):
    MAIN_TURN_0 = (
        "今天女儿第一次独自去上学，我送她到小区门口，本来想跟过去，最后还是忍住了。"
        "看着她走远，我既高兴又有点失落。"
    )
    MAIN_TURN_1 = "我在门口站了一会儿。"
    MAIN_WRONG = "我跟着女儿到了学校。"
    MAIN_VALID_FEELING = "看着她走远，我既高兴又有点失落。"

    def _catalog_ids(self, turns):
        return [item["evidenceId"] for item in build_live_memory_evidence_catalog(turns)]

    def _run(self, turns, memories, supporting):
        proof = _review(turns, supporting)
        proof_before = deepcopy(proof)
        memories_before = deepcopy(memories)
        try:
            return validate_live_memory_support_with_coverage(
                turns=turns, memories=memories, review=proof
            )
        finally:
            self.assertEqual(proof, proof_before)
            self.assertEqual(memories, memories_before)

    def test_main_example_isolated_and_sole_raises(self):
        turns = [_user(0, self.MAIN_TURN_0), _user(1, self.MAIN_TURN_1)]
        catalog = build_live_memory_evidence_catalog(turns)
        self.assertEqual(_MEANING_SRC_DEST_RE.findall(catalog[0]["text"]), [])
        frag0, frag1, frag2 = [item["evidenceId"] for item in catalog]

        memories = [
            _memory(self.MAIN_WRONG, [0], [frag0]),
            _memory(self.MAIN_VALID_FEELING, [0], [frag1]),
            _memory(self.MAIN_TURN_1, [1], [frag2]),
        ]
        kept, assessments = self._run(turns, memories, [[0], [0], [1]])
        self.assertEqual(kept, [memories[1], memories[2]])
        self.assertEqual(assessments[0]["speechAct"], "assertion")
        self.assertEqual(assessments[1]["speechAct"], "assertion")

        self.assertTrue(
            _meaning_has_aborted_follow_conflict(
                catalog[0]["text"],
                self.MAIN_TURN_0,
                self.MAIN_WRONG,
                memories[0]["qualifiers"],
                next_user_text=self.MAIN_TURN_1,
            )
        )

        sole_memories = [
            _memory(self.MAIN_WRONG, [0], [frag0]),
            _memory(self.MAIN_TURN_1, [1], [frag2]),
        ]
        with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
            self._run(turns, sole_memories, [[0], [1]])

    def test_story_variants_isolated_and_sole_raises(self):
        variants = (
            (
                "今天弟弟第一次自己去报到，我送他到校门口，本来想跟进去，最后还是放弃了。站在门外等了一会我才走。",
                "我在校门口买了一瓶水。",
                "我跟着弟弟进教学楼了。",
                "站在门外等了一会我才走。",
            ),
            (
                "今天妈妈头一次单独去医院复查，我送她到医院大门口，本来想跟过去，最后还是忍住了。看着她走进去，我心里有点担心。",
                "我在大门口坐了一会儿。",
                "我跟着妈妈到了诊室。",
                "看着她走进去，我心里有点担心。",
            ),
            (
                "今天外甥一个人去坐地铁上课，我送他到地铁站口，原本想跟过去，最终还是止步了。望着他进站，我挺欣慰的。",
                "我在站口看了一会儿手机。",
                "我跟着外甥到了教室。",
                "望着他进站，我挺欣慰的。",
            ),
        )
        for text, next_text, wrong, valid in variants:
            with self.subTest(text=text):
                turns = [_user(0, text), _user(1, next_text)]
                catalog = build_live_memory_evidence_catalog(turns)
                self.assertEqual(_MEANING_SRC_DEST_RE.findall(catalog[0]["text"]), [])
                frag0, frag1, frag2 = [item["evidenceId"] for item in catalog]

                memories = [
                    _memory(wrong, [0], [frag0]),
                    _memory(valid, [0], [frag1]),
                    _memory(next_text, [1], [frag2]),
                ]
                kept, _ = self._run(turns, memories, [[0], [0], [1]])
                self.assertEqual(kept, [memories[1], memories[2]])

                sole_memories = [
                    _memory(wrong, [0], [frag0]),
                    _memory(next_text, [1], [frag2]),
                ]
                with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
                    self._run(turns, sole_memories, [[0], [1]])

    def test_protected_opposite_and_ambiguous_cases(self):
        mother_text = (
            "今天妈妈头一次单独去医院复查，我送她到医院大门口，本来想跟过去，最后还是忍住了。"
            "看着她走进去，我心里有点担心。"
        )
        safe_cases = (
            # Explicit parsed source destination that differs from draft destination remains protected.
            ("今天女儿去学校，我送她到小区门口，本来想跟过去，最后还是忍住了。", "我跟着女儿到了超市。", "unknown"),
            ("今天阿姨去医院，我送她到车站，本来想跟过去，最后还是放弃了。", "我跟着阿姨到了画室。", "unknown"),
            # Exact drop-off location and short names remain protected.
            (self.MAIN_TURN_0, "我跟着女儿到了小区门口。", "unknown"),
            (self.MAIN_TURN_0, "我跟着女儿到了门口。", "unknown"),
            (self.MAIN_TURN_0, "我跟着女儿到了小区。", "unknown"),
            (mother_text, "我跟着妈妈到了医院。", "unknown"),
            (mother_text, "我跟着妈妈到了大门口。", "unknown"),
            (mother_text, "我跟着妈妈到了门口。", "unknown"),
            # Target mismatches and multiple targets.
            (self.MAIN_TURN_0, "我跟着儿子到了学校。", "unknown"),
            (self.MAIN_TURN_0, "我跟着他到了学校。", "unknown"),
            ("今天女儿和同学第一次独自去上学，我送她到小区门口，本来想跟过去，最后还是忍住了。", "我跟着女儿到了学校。", "unknown"),
            ("今天女儿第一次独自去上学，我送她到小区门口，她本来想跟过去，最后还是忍住了。", "我跟着女儿到了学校。", "unknown"),
            ("今天女儿第一次独自去上学，我送她到小区门口，本来想跟过去，她最后还是忍住了。", "我跟着女儿到了学校。", "unknown"),
            # Time anchor mismatches.
            (self.MAIN_TURN_0, "昨天我跟着女儿到了学校。", "unknown"),
            (self.MAIN_TURN_0, "我昨天跟着女儿到了学校。", "unknown"),
            (self.MAIN_TURN_0, "今天早上我跟着女儿到了学校。", "unknown"),
            # Subsequent execution in the same turn.
            ("今天女儿第一次独自去上学，我送她到小区门口，本来想跟过去，最后还是忍住了。后来我还是跟过去了。", "我跟着女儿到了学校。", "unknown"),
            ("今天女儿第一次独自去上学，我送她到小区门口，本来想跟过去，最后还是忍住了。后来我还是去了学校。", "我跟着女儿到了学校。", "unknown"),
            ("今天女儿第一次独自去上学，我送她到小区门口，本来想跟过去，最后还是忍住了。后来我还是去学校了。", "我跟着女儿到了学校。", "unknown"),
            ("今天女儿第一次独自去上学，我送她到小区门口，本来想跟过去，最后还是忍住了。后来我还是到学校了。", "我跟着女儿到了学校。", "unknown"),
            # Conditional, joint, and quoted contexts.
            ("如果今天女儿第一次独自去上学，我送她到小区门口，本来想跟过去，最后还是忍住了。", "我跟着女儿到了学校。", "unknown"),
            ("今天我和女儿第一次独自去上学，我送她到小区门口，本来想跟过去，最后还是忍住了。", "我跟着女儿到了学校。", "unknown"),
            ("今天女儿第一次独自去上学，我们共同决定我送她到小区门口，本来想跟过去，最后还是忍住了。", "我跟着女儿到了学校。", "unknown"),
            ("她说“今天女儿第一次独自去上学，我送她到小区门口，本来想跟过去，最后还是忍住了。”", "我跟着女儿到了学校。", "unknown"),
            # Missing solo marker, non-departure solo, broken adjacency, missing drop-off, non-abort.
            ("今天女儿第一次去上学，我送她到小区门口，本来想跟过去，最后还是忍住了。", "我跟着女儿到了学校。", "unknown"),
            ("今天女儿第一次独自在家写作业，我送她到小区门口，本来想跟过去，最后还是忍住了。", "我跟着女儿到了学校。", "unknown"),
            ("今天女儿第一次独自去上学，我送她到小区门口，中间接了个电话，本来想跟过去，最后还是忍住了。", "我跟着女儿到了学校。", "unknown"),
            ("今天女儿第一次独自去上学，我拍了张照片，我送她到小区门口，本来想跟过去，最后还是忍住了。", "我跟着女儿到了学校。", "unknown"),
            ("今天女儿第一次独自去上学，本来想跟过去，最后还是忍住了。", "我跟着女儿到了学校。", "unknown"),
            ("今天女儿第一次独自去上学，我送她到小区门口，本来想跟过去，最后还是没忍住。", "我跟着女儿到了学校。", "unknown"),
            # Negated draft, negative polarity, and deictic destination.
            (self.MAIN_TURN_0, "我没跟着女儿到了学校。", "unknown"),
            (self.MAIN_TURN_0, self.MAIN_WRONG, "negative"),
            (self.MAIN_TURN_0, "我跟着女儿到了那里。", "unknown"),
        )
        for text, summary, polarity in safe_cases:
            with self.subTest(text=text, summary=summary, polarity=polarity):
                turns = [_user(0, text)]
                frags = self._catalog_ids(turns)
                memories = [_memory(summary, [0], [frags[0]], polarity=polarity)]
                kept, _ = self._run(turns, memories, [[0]])
                self.assertEqual(kept, memories)

    def test_cross_turn_subsequent_follow_vetoes_and_negated_does_not(self):
        veto_next_turns = (
            "后来我还是跟过去了。",
            "后来我还是去了学校。",
            "后来我还是去学校了。",
            "后来我还是到学校了。",
            "我下午去学校接她了。",
        )
        for next_text in veto_next_turns:
            with self.subTest(next_text=next_text):
                turns = [_user(0, self.MAIN_TURN_0), _user(1, next_text)]
                frag0, _, frag2 = self._catalog_ids(turns)
                memories = [
                    _memory(self.MAIN_WRONG, [0], [frag0]),
                    _memory(next_text, [1], [frag2]),
                ]
                kept, _ = self._run(turns, memories, [[0], [1]])
                self.assertEqual(kept, memories)

        turns = [_user(0, self.MAIN_TURN_0), _user(1, "后来我没去学校。")]
        frag0, frag1, frag2 = self._catalog_ids(turns)
        memories = [
            _memory(self.MAIN_WRONG, [0], [frag0]),
            _memory(self.MAIN_VALID_FEELING, [0], [frag1]),
            _memory("后来我没去学校。", [1], [frag2]),
        ]
        kept, _ = self._run(turns, memories, [[0], [0], [1]])
        self.assertEqual(kept, [memories[1], memories[2]])

    def test_multi_fragment_binding_protected(self):
        turns = [_user(0, self.MAIN_TURN_0), _user(1, self.MAIN_TURN_1)]
        frag0, frag1, frag2 = self._catalog_ids(turns)
        memories = [
            _memory(self.MAIN_WRONG, [0], [frag0, frag1]),
            _memory(self.MAIN_TURN_1, [1], [frag2]),
        ]
        kept, _ = self._run(turns, memories, [[0], [1]])
        self.assertEqual(kept, memories)


if __name__ == "__main__":
    unittest.main()
