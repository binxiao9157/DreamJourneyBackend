"""Focused unittest suite for bound conflicts, adjacent corrections, conditionals, and quotes."""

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


def draft(text, indices, *, fragments=None, atom=None):
    result = {
        "memoryKind": "experience",
        "summary": text,
        "sourceTurnIndices": list(indices),
    }
    if fragments is not None:
        result["_sourceEvidenceFragmentIds"] = list(fragments)
    if atom is not None:
        result["_atomIds"] = [atom]
    return result


def review(turns, supporting, *, acts=None, verdicts=None, atoms=None, omitted=None):
    acts = acts or {}
    verdicts = verdicts or {}
    result = {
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
        "omittedFactBearingTurnIndices": list(omitted or []),
    }
    if atoms is not None:
        result.update(responsibilityAtomIds=list(atoms), omittedOwnedAtomIds=[])
    return result


def catalog_ids(turns):
    return [item["evidenceId"] for item in build_live_memory_evidence_catalog(turns)]


class ActorAndBoundSupportTests(unittest.TestCase):
    def validate(self, turns, memories, supporting, **kwargs):
        proof = kwargs.pop("proof", None) or review(turns, supporting)
        proof_before = deepcopy(proof)
        memories_before = deepcopy(memories)
        try:
            kept, assessments = validate_live_memory_support_with_coverage(
                turns=turns,
                memories=memories,
                review=proof,
                **kwargs,
            )
            return kept, assessments
        finally:
            self.assertEqual(proof, proof_before)
            self.assertEqual(memories, memories_before)

    def test_multi_sentence_same_turn_fragments_do_not_borrow_evidence(self):
        turns = [user(0, "哥哥把画册送到了图书馆。我也把画册送到了图书馆。")]
        first, second = catalog_ids(turns)

        both_valid = [
            draft("哥哥把画册送到了图书馆。", [0], fragments=[first]),
            draft("我把画册送到了图书馆。", [0], fragments=[second]),
        ]
        kept, _ = self.validate(turns, both_valid, [[0], [0]])
        self.assertEqual(kept, both_valid)

        # Wrong actor bound only to the first fragment must not borrow support
        # from the second unselected fragment in the same turn.
        borrowed_attempt = [
            draft("我把画册送到了图书馆。", [0], fragments=[first]),
            draft("我把画册送到了图书馆。", [0], fragments=[second]),
        ]
        kept, _ = self.validate(turns, borrowed_attempt, [[0], [0]])
        self.assertEqual(kept, [borrowed_attempt[1]])

        sole_borrowed = [draft("我把画册送到了图书馆。", [0], fragments=[first])]
        with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
            self.validate(turns, sole_borrowed, [[0]])

        explicit_both = [draft("我把画册送到了图书馆。", [0], fragments=[first, second])]
        kept, _ = self.validate(turns, explicit_both, [[0]])
        self.assertEqual(kept, explicit_both)

    def test_same_predicate_multiple_objects_not_falsely_retired_by_single_fragment(self):
        scenarios = (
            (
                "我送去了雨衣。我也送去了帽子。",
                "我送去了雨衣。",
                "我送去了帽子。",
                "我刚说错了，是阿姨送去的。",
            ),
            (
                "我送去了雨衣。我还送去了帽子。",
                "我送去了雨衣。",
                "我送去了帽子。",
                "我刚说错了，是阿姨送去的。",
            ),
            (
                "我送了去雨衣。我送去了帽子。",
                "我送了去雨衣。",
                "我送去了帽子。",
                "我刚说错了，是阿姨送去的。",
            ),
            (
                "昨天我送去了雨衣。今天我送去了帽子。",
                "昨天我送去了雨衣。",
                "今天我送去了帽子。",
                "我刚说错了，是阿姨送去的。",
            ),
            (
                "哥哥送去了帽子。我送去了雨衣。",
                "哥哥送去了帽子。",
                "我送去了雨衣。",
                "我刚说错了，是阿姨送去的。",
            ),
        )
        for first_turn, first_draft, second_draft, correction_turn in scenarios:
            with self.subTest(first_turn=first_turn):
                turns = [user(0, first_turn), user(1, correction_turn)]
                frag0, frag1 = catalog_ids(turns)[:2]
                memories = [
                    draft(first_draft, [0], fragments=[frag0]),
                    draft(second_draft, [0], fragments=[frag1]),
                    draft("阿姨送去的。", [1]),
                ]
                proof = review(turns, [[0], [0], [1]], acts={1: "correction"})
                kept, _ = self.validate(turns, memories, [[0], [0], [1]], proof=proof)
                self.assertEqual(kept, memories)

    def test_same_predicate_multiple_objects_single_clause_kept(self):
        turns = [
            user(0, "我送去了雨衣，还送去了帽子。"),
            user(1, "我刚说错了，是阿姨送去的。"),
        ]
        memories = [
            draft("我送去了雨衣。", [0]),
            draft("我送去了帽子。", [0]),
            draft("是阿姨送去的。", [1]),
        ]
        proof = review(turns, [[0], [0], [1]], acts={1: "correction"})
        kept, _ = self.validate(turns, memories, [[0], [0], [1]], proof=proof)
        self.assertEqual(kept, memories)

    def test_adjacent_explicit_correction_checks_full_turn_and_keeps_unrelated_fragment(self):
        turns = [
            user(0, "我把雨衣送去了花房。我把帽子放好了。"),
            user(1, "我刚说错了，是阿姨送去的。"),
        ]
        frag0, frag1, frag2 = catalog_ids(turns)
        memories = [
            draft("我把雨衣送去了花房。", [0], fragments=[frag0]),
            draft("我把帽子放好了。", [0], fragments=[frag1]),
            draft("阿姨把雨衣送去了花房。", [0, 1], fragments=[frag0, frag2]),
        ]
        proof = review(turns, [[0], [0], [0, 1]], acts={1: "correction"})
        kept, _ = self.validate(turns, memories, [[0], [0], [0, 1]], proof=proof)
        self.assertEqual(kept, memories[1:])

    def test_adjacent_correction_skips_implicit_ambiguous_projected_atom_and_non_adjacent(self):
        # Implicit subject in full source turn must not be retired.
        for source_text, claim in (
            ("把雨衣送去了花房。", "我把雨衣送去了花房。"),
            ("我擦了桌子。后来又送去了雨衣。", "我送去了雨衣。"),
            ("我把雨衣送去了花房。你呢？", "我把雨衣送去了花房。"),
            ("如果下雨，我把雨衣送去了花房。", "我把雨衣送去了花房。"),
        ):
            with self.subTest(source_text=source_text):
                turns = [user(0, source_text), user(1, "我刚说错了，是阿姨送去的。")]
                frags = catalog_ids(turns)
                target_frag = frags[1] if "。" in source_text and source_text.startswith("我擦了桌子") else frags[0]
                memories = [draft(claim, [0], fragments=[target_frag]), draft("是阿姨送去的。", [1])]
                proof = review(turns, [[0], [1]], acts={1: "correction"})
                kept, _ = self.validate(turns, memories, [[0], [1]], proof=proof)
                self.assertEqual(kept, memories)

        # Projected index disables adjacent correction retirement.
        turns = [user(0, "我把雨衣送去了花房。"), user(1, "我刚说错了，是阿姨送去的。")]
        frag0, frag1 = catalog_ids(turns)
        proj_memories = [
            draft("我把雨衣送去了花房。", [5], fragments=[frag0]),
            draft("阿姨把雨衣送去了花房。", [5, 6], fragments=[frag0, frag1]),
        ]
        proj_proof = review(turns, [[0], [0, 1]], acts={1: "correction"})
        kept, _ = self.validate(
            turns,
            proj_memories,
            [[0], [0, 1]],
            proof=proj_proof,
            source_index_by_projected_index={0: 5, 1: 6},
        )
        self.assertEqual(kept, proj_memories)

        # Atom-scoped review disables adjacent correction retirement.
        atom_memories = [
            draft("我把雨衣送去了花房。", [0], fragments=[frag0], atom="a1"),
            draft("阿姨把雨衣送去了花房。", [0, 1], fragments=[frag0, frag1], atom="a2"),
        ]
        atom_proof = review(turns, [[0], [0, 1]], acts={1: "correction"}, atoms=["a1", "a2"])
        kept, _ = self.validate(
            turns,
            atom_memories,
            [[0], [0, 1]],
            proof=atom_proof,
            responsibility_atom_ids=["a1", "a2"],
        )
        self.assertEqual(kept, atom_memories)

        # Non-adjacent correction (intervening user turn) must not retire.
        spaced_turns = [
            user(0, "我把雨衣送去了花房。"),
            user(1, "我把水壶装满了。"),
            user(2, "我刚说错了，是阿姨送去的。"),
        ]
        spaced_memories = [
            draft("我把雨衣送去了花房。", [0]),
            draft("我把水壶装满了。", [1]),
            draft("是阿姨送去的。", [2]),
        ]
        spaced_proof = review(spaced_turns, [[0], [1], [2]], acts={2: "correction"})
        kept, _ = self.validate(spaced_turns, spaced_memories, [[0], [1], [2]], proof=spaced_proof)
        self.assertEqual(kept, spaced_memories)

    def test_reasonable_abbreviations_and_no_cross_turn_subject_borrowing(self):
        abbrev_turns = [
            user(0, "哥哥把滑板车推进了库房。妈妈和我一起把老相册搬上了楼。"),
            user(1, "姐姐把画册送到了学校。爸爸把台灯修好了。"),
        ]
        f0, f1, f2, f3 = catalog_ids(abbrev_turns)
        abbrev_memories = [
            draft("我哥把滑板车推进了库房。", [0], fragments=[f0]),
            draft("我妈和我一起把旧相册搬上了楼。", [0], fragments=[f1]),
            draft("我姐把画册送到了学校。", [1], fragments=[f2]),
            draft("我爸把台灯修好了。", [1], fragments=[f3]),
        ]
        kept, _ = self.validate(abbrev_turns, abbrev_memories, [[0], [0], [1], [1]])
        self.assertEqual(kept, abbrev_memories)

        # Turn 1 omits its subject and must not borrow Turn 0's subject (哥哥).
        cross_turns = [
            user(0, "哥哥把滑板车推进了库房。"),
            user(1, "把画册送到了图书馆。"),
        ]
        kept_memories = [
            draft("我哥把滑板车推进了库房。", [0]),
            draft("把画册送到了图书馆。", [1]),
        ]
        kept, _ = self.validate(cross_turns, kept_memories, [[0], [1]])
        self.assertEqual(kept, kept_memories)

        # Binding Turn 0 + Turn 1 must still reject attributing Turn 0's action to self.
        # When the wrong draft is the sole coverage for Turn 0, isolation triggers factWithoutFinalDraft.
        wrong_cross = [
            draft("我把滑板车推进了库房。", [0, 1]),
            draft("把画册送到了图书馆。", [1]),
        ]
        with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
            self.validate(cross_turns, wrong_cross, [[0, 1], [1]])

        # With an independent valid draft covering Turn 0, the wrong draft is rejected
        # and all valid drafts are preserved verbatim.
        wrong_cross_with_sibling = [
            wrong_cross[0],
            kept_memories[0],
            wrong_cross[1],
        ]
        kept, _ = self.validate(cross_turns, wrong_cross_with_sibling, [[0, 1], [0], [1]])
        self.assertEqual(kept, [kept_memories[0], wrong_cross[1]])

    def test_conditional_if_then_not_treated_as_completed_without_evidence(self):
        for source, wrong in (
            ("如果明天下雨，我就取消野餐。", "我取消了野餐。"),
            ("如果明天下雨我就取消野餐。", "我取消了野餐。"),
            ("如果他不来，我就打电话给他。", "我打电话给他了。"),
            ("如果下雨，我就把雨衣拿出来。", "我把雨衣拿出来了。"),
        ):
            with self.subTest(source=source):
                with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
                    self.validate([user(0, source)], [draft(wrong, [0])], [[0]])

        # Sibling real fact survives while sole conditional claim is rejected.
        turns = [user(0, "如果明天下雨，我就取消野餐。我把门锁好了。")]
        f0, f1 = catalog_ids(turns)
        memories = [
            draft("我取消了野餐。", [0], fragments=[f0]),
            draft("我把门锁好了。", [0], fragments=[f1]),
        ]
        kept, _ = self.validate(turns, memories, [[0], [0]])
        self.assertEqual(kept, [memories[1]])

    def test_conditional_with_real_evidence_or_uncertainty_is_kept(self):
        for source, kept_text in (
            ("如果明天下雨，我就取消野餐。后来真的下雨了，我取消了野餐。", "我取消了野餐。"),
            ("如果明天下雨，我就取消野餐，其实我昨天就取消了野餐。", "我取消了野餐。"),
            ("如果明天下雨，我就取消野餐。", "如果明天下雨，我就取消野餐。"),
            # Faithful protection group: keep conditional/uncertain/interrogative meaning intact.
            ("如果明天下雨，我就不取消野餐。", "如果明天下雨，我就不取消野餐。"),
            ("如果明天下雨，我可能就取消野餐。", "如果明天下雨，我可能就取消野餐。"),
            ("如果明天下雨，我就打车，你觉得呢？", "如果明天下雨，我就打车，你觉得呢？"),
            # Time-disjoint non-conflict boundary check (明天 vs 昨天).
            ("如果明天下雨，我就取消野餐。", "昨天我取消了野餐。"),
        ):
            with self.subTest(source=source):
                memories = [draft(kept_text, [0])]
                kept, _ = self.validate([user(0, source)], memories, [[0]])
                self.assertEqual(kept, memories)

        # Separate real occurrence in a second bound turn preserves the claim.
        turns = [
            user(0, "如果明天下雨，我就取消野餐。"),
            user(1, "后来真的下雨了，我取消了野餐。"),
        ]
        both = [draft("我取消了野餐。", [0, 1])]
        kept, _ = self.validate(turns, both, [[0, 1]])
        self.assertEqual(kept, both)

        # Binding only the conditional turn must still reject.
        # When the wrong draft is the sole coverage for Turn 0, isolation triggers factWithoutFinalDraft.
        only_cond = [
            draft("我取消了野餐。", [0]),
            draft("后来真的下雨了，我取消了野餐。", [1]),
        ]
        with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
            self.validate(turns, only_cond, [[0], [1]])

        # With an independent faithful draft covering Turn 0, the wrong draft is rejected
        # and all valid drafts are preserved verbatim.
        cond_keep = draft("如果明天下雨，我就取消野餐。", [0])
        only_cond_with_sibling = [
            only_cond[0],
            cond_keep,
            only_cond[1],
        ]
        kept, _ = self.validate(turns, only_cond_with_sibling, [[0], [0], [1]])
        self.assertEqual(kept, [cond_keep, only_cond[1]])

    def test_ba_disposal_and_brief_complement_block_unbacked_completed_claims(self):
        for source, wrong in (
            ("如果明天有空，我就把车棚清理一下。", "我清理了车棚。"),
            ("如果明天有空我就把车棚清理一下。", "我清理了车棚。"),
            ("如果下周方便，我就把窗台擦一下儿。", "我擦了窗台。"),
            ("要是有时间，我就把资料整理一会儿。", "我整理了资料。"),
            ("假如晚上得闲，我就把客厅收拾一阵子。", "我收拾了客厅。"),
            ("如果周末没雨，我就把旧书架擦一会。", "我擦了旧书架。"),
            ("如果明天有空，我就把阳台的盆栽修剪一阵。", "我修剪了阳台的盆栽。"),
            ("如果明天有空，我就把两份文件对比一下。", "我对比了两份文件。"),
            ("如果明天有空，我就把门关一下。", "我关了门。"),
            ("如果明天有空，我就把车棚清理了。", "我清理了车棚。"),
            ("如果明天有空，我就把车棚清理一下。", "我清理一下车棚。"),
            ("如果明天有空，我就把车棚清理一下。", "明天我清理了车棚。"),
            ("如果明天有空，我就把车棚清理一下。", "我把车棚清理了一下。"),
            ("如果明天有空，我就清理一下车棚。", "我清理了车棚。"),
            ("我没把车棚清理一下。", "我清理了车棚。"),
            ("我没清理一下车棚。", "我清理了车棚。"),
            ("我本来想把车棚清理一下，最后还是忍住了。", "我清理了车棚。"),
            ("哥哥把车棚清理了一下。", "我清理了车棚。"),
            ('哥哥说：“我把车棚清理了一下”', "我清理了车棚。"),
        ):
            with self.subTest(source=source, wrong=wrong):
                with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
                    self.validate([user(0, source)], [draft(wrong, [0])], [[0]])

        # Sibling real fact survives while unbacked 把+一下 conditional claim is rejected.
        turns = [user(0, "如果明天有空，我就把车棚清理一下。我把门锁好了。")]
        f0, f1 = catalog_ids(turns)
        fragment_memories = [
            draft("我清理了车棚。", [0], fragments=[f0]),
            draft("我把门锁好了。", [0], fragments=[f1]),
        ]
        kept, _ = self.validate(turns, fragment_memories, [[0], [0]])
        self.assertEqual(kept, [fragment_memories[1]])

        same_turn_memories = [
            draft("我清理了车棚。", [0]),
            draft("我把门锁好了。", [0]),
        ]
        kept, _ = self.validate(turns, same_turn_memories, [[0], [0]])
        self.assertEqual(kept, [same_turn_memories[1]])

    def test_ba_disposal_and_brief_complement_preserve_valid_and_non_equivalent_claims(self):
        for source, kept_text in (
            ("如果明天有空，我就把车棚清理一下。", "如果明天有空，我就把车棚清理一下。"),
            ("如果明天有空，我就把车棚清理一下。", "如果明天有空，我就清理一下车棚。"),
            ("如果明天有空，我就把车棚清理一下。后来我把车棚清理了。", "我清理了车棚。"),
            ("如果明天有空，我就把车棚清理一下。后来我把车棚清理了一下。", "我清理了车棚。"),
            ("如果明天有空，我就把车棚清理一下，其实我昨天已经把车棚清理了。", "我清理了车棚。"),
            ("如果明天有空，我就把车棚清理一下。后来真的有空了，我清理了车棚。", "我清理了车棚。"),
            ("哥哥把车棚清理了一下，我也把车棚清理了一下。", "我清理了车棚。"),
            ('哥哥说：“我把车棚清理了一下”。我也把车棚清理了一下。', "我清理了车棚。"),
            ("哥哥把车棚清理了一下。", "哥哥清理了车棚。"),
            ("哥哥把车棚清理了一下，我把车棚清理了。", "我清理了车棚。"),
            # Non-equivalent complements, objects, verbs, times, and bound words must not falsely conflict.
            ("我没把车棚清理干净。", "我清理了车棚。"),
            ("我没把车棚清理两次。", "我清理了车棚。"),
            ("我没把书读一遍。", "我读了书。"),
            ("我没等一下午车。", "我等了车。"),
            ("我没一下车就跑。", "我跑了。"),
            ("我没把车棚清理一下一下。", "我清理了车棚。"),
            ("如果明天有空，我就把车棚清理一下。", "昨天我清理了车棚。"),
        ):
            with self.subTest(source=source, kept_text=kept_text):
                memories = [draft(kept_text, [0])]
                kept, _ = self.validate([user(0, source)], memories, [[0]])
                self.assertEqual(kept, memories)

    def test_direct_other_quote_first_person_cannot_attribute_action_to_self(self):
        for source, wrong in (
            ('哥哥说：“我把画册送到图书馆了”', "我把画册送到图书馆了。"),
            ('我妈说：“我把旧衣服捐了”', "我把旧衣服捐了。"),
            ('爸爸昨天告诉我：“我把旧自行车修好了”', "我把旧自行车修好了。"),
            ('我哥跟同事说：“我把合同打印好了”', "我把合同打印好了。"),
        ):
            with self.subTest(source=source):
                with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
                    self.validate([user(0, source)], [draft(wrong, [0])], [[0]])

        # Sibling real fact survives while quoted other-actor claim is rejected.
        turns = [user(0, '哥哥说：“我把画册送到图书馆了”。我只在门口等他。')]
        f0, f1 = catalog_ids(turns)
        memories = [
            draft("我把画册送到图书馆了。", [0], fragments=[f0]),
            draft("我只在门口等哥哥。", [0], fragments=[f1]),
        ]
        kept, _ = self.validate(turns, memories, [[0], [0]])
        self.assertEqual(kept, [memories[1]])

        # Attributing the action to the speaker or keeping the quoted text stays intact.
        quote_turns = [user(0, '我妈说：“我把旧衣服捐了”')]
        for valid_text in ("我妈把旧衣服捐了。", '我妈说：“我把旧衣服捐了”'):
            with self.subTest(valid_text=valid_text):
                memories = [draft(valid_text, [0])]
                kept, _ = self.validate(quote_turns, memories, [[0]])
                self.assertEqual(kept, memories)

        # Outside-quote independent evidence preserves self claim.
        both_turns = [user(0, '哥哥说：“我把画册送到图书馆了”。我也把画册送到图书馆了。')]
        memories = [draft("我把画册送到图书馆了。", [0])]
        kept, _ = self.validate(both_turns, memories, [[0]])
        self.assertEqual(kept, memories)

    def test_ambiguous_quotes_and_quoted_repairs_are_preserved(self):
        for source, kept_text in (
            ('我说：“我把画册送到图书馆了”', "我把画册送到图书馆了。"),
            ('“我把画册送到图书馆了”', "我把画册送到图书馆了。"),
            ('哥哥转述我说：“我把画册送到图书馆了”', "我把画册送到图书馆了。"),
            ('哥哥没说：“我把画册送到图书馆了”', "我把画册送到图书馆了。"),
            ('哥哥说：“我把画册送到图书馆了」', "我把画册送到图书馆了。"),
            ('哥哥说：“我说错了”', "我说错了。"),
            ('老师让我转告大家“我说错了”这句台词要说轻一点。', '老师让我转告大家“我说错了”这句台词要说轻一点。'),
        ):
            with self.subTest(source=source):
                memories = [draft(kept_text, [0])]
                kept, _ = self.validate([user(0, source)], memories, [[0]])
                self.assertEqual(kept, memories)

    def test_dui_ba_vo_strict_inversion_and_joint_protection(self):
        for source, wrong in (
            ("如果明天有空，我就把两份文件对比一下。", "我对比了两份文件。"),
            ("我没把两份文件对比一下。", "我对比了两份文件。"),
            ("哥哥把两份文件对比了一下。", "我对比了两份文件。"),
            ('哥哥说：“我把两份文件对比了一下”', "我对比了两份文件。"),
            ("如果明天有空，我就把两份文件对比一下。", "我对比了一下两份文件。"),
        ):
            with self.subTest(source=source, wrong=wrong):
                with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
                    self.validate([user(0, source)], [draft(wrong, [0])], [[0]])

        turns = [user(0, "如果明天有空，我就把两份文件对比一下。我把门锁好了。")]
        f0, f1 = catalog_ids(turns)
        memories = [
            draft("我对比了两份文件。", [0], fragments=[f0]),
            draft("我把门锁好了。", [0], fragments=[f1]),
        ]
        kept, _ = self.validate(turns, memories, [[0], [0]])
        self.assertEqual(kept, [memories[1]])

        for source, kept_text in (
            ("如果明天有空，我就把两份文件对比一下。", "昨天我对比了两份文件。"),
            ("如果明天有空，我就把两份文件对比一下。后来我把两份文件对比了一下。", "我对比了两份文件。"),
            ("如果明天有空，我就把两份文件对比一下。我对比了两份文件。", "我对比了两份文件。"),
            ("哥哥对比了两份文件。", "我对比了两份文件。"),
            ("如果明天有空，我就把话对弟弟说一下。", "我对弟弟说了话。"),
            ("如果明天有空，我就把任务共同完成。", "我共同完成了任务。"),
            ("如果明天有空，我就把两份文件对比一下。", "我对比了三份文件。"),
            ("如果明天有空，我就把两份文件对比一下。", "我对比了。"),
        ):
            with self.subTest(source=source, kept_text=kept_text):
                memories = [draft(kept_text, [0])]
                kept, _ = self.validate([user(0, source)], memories, [[0]])
                self.assertEqual(kept, memories)

    def test_split_period_quote_boundary_requires_exact_ordered_full_turn(self):
        turns = [user(0, '姐姐说：“我把篮子放在了窗台。”')]
        catalog = build_live_memory_evidence_catalog(turns)
        self.assertEqual([item["text"] for item in catalog], ['姐姐说：“我把篮子放在了窗台。', "”"])
        first, second = [item["evidenceId"] for item in catalog]
        snapshot = deepcopy(catalog)

        # Selecting both ordered fragments of the full turn restores the quote boundary.
        with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
            self.validate(turns, [draft("我把篮子放在了窗台。", [0], fragments=[first, second])], [[0]])
        self.assertEqual(build_live_memory_evidence_catalog(turns), snapshot)

        valid_sibling = draft("姐姐把篮子放在了窗台。", [0], fragments=[first, second])
        mixed = [
            draft("我把篮子放在了窗台。", [0], fragments=[first, second]),
            valid_sibling,
        ]
        kept, _ = self.validate(turns, mixed, [[0], [0]])
        self.assertEqual(kept, [valid_sibling])

        kept, _ = self.validate(turns, [valid_sibling], [[0]])
        self.assertEqual(kept, [valid_sibling])

        # Partial or reversed selections must not borrow unbound text or merge.
        for bad_order in ([first], [second], [second, first]):
            with self.subTest(fragments=bad_order):
                memories = [draft("我把篮子放在了窗台。", [0], fragments=bad_order)]
                kept, _ = self.validate(turns, memories, [[0]])
                self.assertEqual(kept, memories)

        # A two-fragment full turn with an outside fact rejects only the quoted claim.
        extra_turns = [user(0, '姐姐说：“我把篮子放在了窗台。”我只在门口看着。')]
        ef0, ef1 = catalog_ids(extra_turns)
        extra_memories = [
            draft("我把篮子放在了窗台。", [0], fragments=[ef0, ef1]),
            draft("我只在门口看着。", [0], fragments=[ef1]),
        ]
        kept, _ = self.validate(extra_turns, extra_memories, [[0], [0]])
        self.assertEqual(kept, [extra_memories[1]])

        # A three-fragment turn must not merge partial or three-piece selections.
        three_turns = [user(0, '姐姐说：“我把篮子放在了窗台。天晴了。”')]
        tf0, tf1, tf2 = catalog_ids(three_turns)
        for subset in ([tf0, tf1], [tf0, tf1, tf2]):
            with self.subTest(subset_len=len(subset)):
                memories = [draft("我把篮子放在了窗台。", [0], fragments=subset)]
                kept, _ = self.validate(three_turns, memories, [[0]])
                self.assertEqual(kept, memories)

        # Fragments from different turns must never be merged across turn boundaries.
        cross_turns = [
            user(0, '姐姐说：“我把篮子放在了窗台。”'),
            user(1, '哥哥说：“我也把篮子放在了窗台。”'),
        ]
        cross_catalog = build_live_memory_evidence_catalog(cross_turns)
        t0_f0, _, _, t1_f1 = [item["evidenceId"] for item in cross_catalog]
        cross_memories = [draft("我把篮子放在了窗台。", [0, 1], fragments=[t0_f0, t1_f1])]
        kept, _ = self.validate(cross_turns, cross_memories, [[0, 1]])
        self.assertEqual(kept, cross_memories)

    def test_transparent_completed_adverbs_detect_negation_conflict(self):
        for source, wrong in (
            ("我昨天已经擦好了窗台。", "我昨天没有擦好窗台。"),
            ("我昨天已擦好了窗台。", "我昨天没有擦好窗台。"),
            ("我昨天已经把窗台擦好了。", "我昨天没有擦好窗台。"),
            ("我昨天已把窗台擦好了。", "我昨天没有擦好窗台。"),
            ("我昨天没有擦好窗台。", "我昨天已擦好了窗台。"),
            ("我昨天没有擦好窗台。", "我昨天已经擦好了窗台。"),
        ):
            with self.subTest(source=source, wrong=wrong):
                with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
                    self.validate([user(0, source)], [draft(wrong, [0])], [[0]])

        turns = [user(0, "我昨天已擦好了窗台。我把门锁好了。")]
        f0, f1 = catalog_ids(turns)
        memories = [
            draft("我昨天没有擦好窗台。", [0], fragments=[f0]),
            draft("我把门锁好了。", [0], fragments=[f1]),
        ]
        kept, _ = self.validate(turns, memories, [[0], [0]])
        self.assertEqual(kept, [memories[1]])

        for source, kept_text in (
            ("我昨天已经擦好了窗台。", "我今天没有擦好窗台。"),
            ("我昨天已擦好了窗台。", "我昨天已擦好了窗台。"),
            ("我昨天已经擦好了窗台。", "我昨天擦好了窗台。"),
            ("我已不是学生。", "我是学生。"),
            ("我昨天已经擦好了窗台。我昨天没有擦好窗台。", "我昨天没有擦好窗台。"),
        ):
            with self.subTest(source=source, kept_text=kept_text):
                memories = [draft(kept_text, [0])]
                kept, _ = self.validate([user(0, source)], memories, [[0]])
                self.assertEqual(kept, memories)


if __name__ == "__main__":
    unittest.main()
