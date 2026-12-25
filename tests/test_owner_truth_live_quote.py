"""Executable unit tests for quoted third-party repair shell exclusions."""
from typing import Any
import unittest

from app.services.owner_truth_live_memory_support import (
    LIVE_MEMORY_SUPPORT_SCHEMA_VERSION,
    _empty_repairs,
    _repair_context,
    build_live_memory_evidence_catalog,
    validate_live_memory_support_with_coverage,
)

SHELL = "我说错了。"
FACT = "我昨天把合成报告交给了林老师。"


def _run(
    text: str,
    claims: list[str] | None = None,
    *,
    kind: str = "knowledge",
    verdict: str = "supported",
    obj: Any = None,
    turn_index: int = 1,
    fragment_fields: dict[str, list[str]] | None = None,
) -> tuple[set[int], set[int]]:
    items = [SHELL] if claims is None else claims
    turns = [{"index": turn_index, "role": "user", "text": text}]
    memories = []
    reviews = {}
    for idx, claim in enumerate(items):
        field = "summary" if kind == "experience" else "claim"
        memories.append({
            "memoryKind": kind,
            field: claim,
            "sourceTurnIndices": [turn_index],
            "object": obj,
        })
        if fragment_fields is not None:
            memories[-1].update(fragment_fields)
        reviews[idx] = (verdict, (turn_index,))
    return _empty_repairs(turns, memories, reviews)


class QuotedOtherRepairPositiveTests(unittest.TestCase):
    def test_unambiguous_other_speaker_bare_shell_is_excluded_without_control(self):
        cases = [
            "她说：“我说错了。”",
            "她说：“我说错了”。",
            "对方解释道：“我说错了。”",
            "同事在会议上回答：“我说错了。”",
            "他刚才对我说：“我说错了”",
            "她刚才跟我说：“我说错了。”",
            "她告诉我：“我说错了。”",
            "她告诉我们：“我说错了。”",
            "对方回了一句：“我说错了。”",
            "她说了：“我说错了。”",
            "我刚说完，她就笑着对我说：“我说错了。”",
            "她说：「我说错了。」",
            '她说:"我说错了"',
            "  她说：“我说错了。”  ",
        ]
        for text in cases:
            with self.subTest(text=text):
                self.assertEqual(_run(text), ({0}, set()))

    def test_other_repair_variants_match_same_quoted_text(self):
        cases = [
            ("她刚才说：“我问错了。”", "我问错了。"),
            ("对方补充道：“我刚才说错了。”", "我刚才说错了。"),
            ("她说：“我说错了”", "我说错了"),
        ]
        for text, claim in cases:
            with self.subTest(text=text, claim=claim):
                self.assertEqual(_run(text, [claim]), ({0}, set()))

    def test_keeps_meaningful_full_sentence_and_other_valid_drafts(self):
        full = "她说：“我说错了。”"
        self.assertEqual(_run(full, [full]), (set(), set()))

        mixed = "她说：“我说错了。”" + FACT
        self.assertEqual(_run(mixed, [SHELL, FACT]), ({0}, set()))
        self.assertEqual(_run(mixed, [full, FACT]), (set(), set()))

        followed = "她说：“我说错了”，然后我们就重新核对了。"
        self.assertEqual(_run(followed, [SHELL, "后来我们重新核对了。"]), ({0}, set()))

    def test_multi_turn_control_only_marks_control_turn(self):
        turns = [
            {"index": 1, "role": "user", "text": "她说：“我说错了。”"},
            {"index": 2, "role": "user", "text": "我说错了。"},
        ]
        memories = [{
            "memoryKind": "knowledge",
            "claim": SHELL,
            "sourceTurnIndices": [1, 2],
            "object": None,
        }]
        reviews = {0: ("supported", (1, 2))}
        self.assertEqual(_empty_repairs(turns, memories, reviews), ({0}, {2}))

    def test_colonless_third_person_explicit_signal_quotes_are_excluded(self):
        cases = [
            "演练时刘教练笑着说了句“我说错了”，随后更换动作。",
            "演练时刘教练在操场上笑着说了句“我说错了”，随后更换动作。",
            "复盘时她轻声说了声“我说错了”，然后接着演示。",
            "对方低声说了声“我说错了”。",
            "王顾问回头笑着说了句“我说错了”。",
            "李讲师说了句“我说错了”。",
            "老师补充了句“我说错了”。",
            "她刚才笑着对我说了句“我说错了”。",
            "他回头跟我说了声“我说错了”。",
            "昨天下午那位经理笑着说了句话“我说错了”。",
            "在台上对方回了句“我说错了”。",
            "她笑着说了声「我说错了。」",
            '她笑着说了句"我说错了"',
            "她说了句：“我说错了。”",
        ]
        for text in cases:
            with self.subTest(text=text):
                self.assertEqual(_run(text), ({0}, set()))
                self.assertEqual(_repair_context(text), None)

        self.assertEqual(_run("他低声说了句“我问错了。”", ["我问错了。"]), ({0}, set()))
        self.assertEqual(_run("同事刚才说了声“我刚才说错了。”", ["我刚才说错了。"]), ({0}, set()))
        full = "演练时刘教练笑着说了句“我说错了”，随后更换动作。"
        self.assertEqual(_run(full, [full]), (set(), set()))
        self.assertEqual(_run(full + FACT, [SHELL, FACT]), ({0}, set()))


class QuotedOtherRepairNegativeTests(unittest.TestCase):
    def test_existing_protected_cases_stay_untouched(self):
        cases = [
            ("她说：“我说错了，我问的是谁？”", SHELL),
            ("她说：“我说错了，我问的是谁？”", "她说：“我说错了，我问的是谁？”"),
            ("老师说我说错了，我问的是谁。", "老师说我说错了，我问的是谁。"),
            ("昨天台上我说错了，我问的是谁都没想起来。", SHELL),
            ("我说错了，合成报告不是周一交的，是周二。", "我说错了，合成报告不是周一交的，是周二。"),
            ("我没有说错。", "我没有说错。"),
            ("在答辩那天我说错了。", SHELL),
            # Existing check.py line 180 boundary: colonless quote is preserved.
            ("她当时只说了一句“我说错了”。", SHELL),
        ]
        for text, claim in cases:
            with self.subTest(text=text, claim=claim):
                self.assertEqual(_run(text, [claim]), (set(), set()))

    def test_first_person_joint_or_self_attributed_quotes_are_kept(self):
        cases = [
            "我说：“我说错了。”",
            "我刚才说：“我说错了。”",
            "我跟她说：“我说错了。”",
            "我和她说：“我说错了。”",
            "她和我说：“我说错了。”",
            "她跟我一起说：“我说错了。”",
            "她跟我们说：“我说错了。”",
            "我们说：“我说错了。”",
            "我自己说：“我说错了。”",
            "本人说：“我说错了。”",
            "咱说：“我说错了。”",
            "她转述我说：“我说错了。”",
            "我记得她说：“我说错了。”",
        ]
        for text in cases:
            with self.subTest(text=text):
                self.assertEqual(_run(text), (set(), set()))

    def test_ambiguous_missing_subject_negated_or_uncertain_quotes_are_kept(self):
        cases = [
            "她说：“我说错了。”其实那句话是我说的。",
            "她说：“我说错了”，其实是我在复述。",
            "她说：“我说错了。”是我说的。",
            "她说：“我说错了”，也不是她说的。",
            "她说：“我说错了”，我也记不清是不是她说的。",
            "她没说：“我说错了。”",
            "她不会说：“我说错了。”",
            "可能是她说：“我说错了。”",
            "好像是她说：“我说错了。”",
            "谁说：“我说错了。”",
            "不知道是谁说：“我说错了。”",
            "昨天她走进来，笑着说：“我说错了。”",
            "我当时愣住了，接着说：“我说错了。”",
            "在会议室说：“我说错了。”",
            "对我说：“我说错了。”",
            "屏幕显示：“我说错了。”",
            "原话是：“我说错了。”",
            "甲：乙说：“我说错了。”",
            "我说错了。她说：“我说错了。”",
            "她说：“我说错了。”我刚才说错了，应该是他说的。",
        ]
        for text in cases:
            with self.subTest(text=text):
                self.assertEqual(_run(text), (set(), set()))

    def test_multiple_incomplete_nested_or_mismatched_quotes_are_kept(self):
        cases = [
            ("她说：“我说错了”，又说：“没事”。", SHELL),
            ("她说：“他讲‘我说错了’。”", SHELL),
            ("她说：“我说错了。", SHELL),
            ("她说：我说错了”", SHELL),
            ("她说：”我说错了“", SHELL),
            ("她说：‘我说错了’", SHELL),
            ("她说：“我说错了？”", SHELL),
            ("她说：“我说错了”", "我问错了。"),
            ("她说“我说错了”。", SHELL),
            ("她刚才说：“我说错了。”", "我说错了。。"),
        ]
        for text, claim in cases:
            with self.subTest(text=text, claim=claim):
                self.assertEqual(_run(text, [claim]), (set(), set()))

    def test_non_supported_object_or_mismatched_source_turns_are_ignored(self):
        text = "她说：“我说错了。”"
        self.assertEqual(_run(text, verdict="uncertain"), (set(), set()))
        self.assertEqual(_run(text, obj="something"), (set(), set()))
        self.assertEqual(_run(text, kind="emotion"), (set(), set()))

        turns = [{"index": 1, "role": "user", "text": text}]
        memories = [{
            "memoryKind": "knowledge",
            "claim": SHELL,
            "sourceTurnIndices": [1, 2],
            "object": None,
        }]
        reviews = {0: ("supported", (1,))}
        self.assertEqual(_empty_repairs(turns, memories, reviews), (set(), set()))

    def test_standalone_control_behavior_is_preserved(self):
        self.assertEqual(_repair_context("我说错了。"), "control")
        self.assertEqual(_repair_context("她说：“我说错了。”"), None)
        self.assertEqual(_run("我说错了。"), ({0}, {1}))
        query = "第一份合成报告交给谁？我说错了，我问的是第二份交给谁。"
        self.assertEqual(_run(query), ({0}, {1}))
        self.assertEqual(_run(query + FACT, [SHELL, FACT]), ({0}, set()))

    def test_multi_turn_with_ambiguous_turn_does_not_drop_draft(self):
        turns = [
            {"index": 1, "role": "user", "text": "她说：“我说错了。”"},
            {"index": 2, "role": "user", "text": FACT},
        ]
        memories = [{
            "memoryKind": "knowledge",
            "claim": SHELL,
            "sourceTurnIndices": [1, 2],
            "object": None,
        }]
        reviews = {0: ("supported", (1, 2))}
        self.assertEqual(_empty_repairs(turns, memories, reviews), (set(), set()))

    def test_colonless_ambiguous_time_location_or_nested_quotes_are_kept(self):
        cases = [
            "演练时说了句“我说错了”，随后更换动作。",
            "在操场上说了句“我说错了”。",
            "在办公室说了声“我说错了”。",
            "会议室说了句“我说错了”。",
            "走廊里说了声“我说错了”。",
            "办公室说了句“我说错了”。",
            "操场边说了声“我说错了”。",
            "前台说了句“我说错了”。",
            "昨天晚上说了句“我说错了”。",
            "下午说了声“我说错了”。",
            "那天说了句“我说错了”。",
            "一会儿说了句“我说错了”。",
            "广播说了声“我说错了”。",
            "屏幕说了句“我说错了”。",
            "有人说了句“我说错了”。",
            "某位老师说了句“我说错了”。",
            "一位教练说了句“我说错了”。",
            "你笑着说了句“我说错了”。",
            "小陈说了句“我说错了”。",
            "我同事说了句“我说错了”。",
            "她跟我一起说了句“我说错了”。",
            "她跟我们说了句“我说错了”。",
            "她刚才听说刘教练说了句“我说错了”。",
            "他听见同事说了声“我说错了”。",
            "她转述教练说了句“我说错了”。",
            "她说教练说了句“我说错了”。",
            "她问，老师说了句“我说错了”。",
            "如果刘教练说了句“我说错了”，我们就重来。",
            "刘教练没说了句“我说错了”。",
            "可能是教练说了句“我说错了”。",
            "演练时刘教练笑着说了句“我说错了”，其实是我说的。",
            "演练时刘教练笑着说了句“我说错了”，我也记不准是谁。",
            "演练时刘教练笑着说了句“我说错了”，但我没听清。",
            "演练时刘教练笑着说了句“我说错了”，像是在模仿别人。",
            "演练时刘教练笑着说了句“他讲‘我说错了’。”",
            "演练时刘教练笑着说了句“我说错了。",
            "演练时刘教练笑着说了句‘我说错了’",
            "教练刚才还笑了声“我说错了”。",
            "她说对方“我说错了”。",
            "她笑着说了句“我说错了，我问的是谁？”",
        ]
        for text in cases:
            with self.subTest(text=text):
                self.assertEqual(_run(text), (set(), set()))

        self.assertEqual(_run("演练时刘教练笑着说了句“我说错了”，随后更换动作。", ["我问错了。"]), (set(), set()))


class LegacyQuotedExperienceCompatibilityTests(unittest.TestCase):
    def test_only_unbound_experience_keeps_isolated_quote(self):
        for text in (
            "哥哥说：“我说错了”",
            "小陈回答：“我说错了。”",
            "对方低声说了声“我说错了”。",
            '邻居说:"我说错了"',
        ):
            with self.subTest(text=text):
                self.assertEqual(_run(text, kind="experience"), (set(), set()))
                self.assertEqual(_run(text, kind="knowledge"), ({0}, set()))
                for field in ("_sourceEvidenceFragmentIds", "evidenceFragmentIds"):
                    fragments = {field: ["synthetic-evidence-id"]}
                    self.assertEqual(_run(text, kind="experience", fragment_fields=fragments), ({0}, set()))
                    self.assertEqual(_run(text, [text], kind="experience", fragment_fields=fragments), (set(), set()))

    def test_unbound_experience_with_other_narrative_still_drops_bare_quote(self):
        for text in (
            "哥哥说：“我说错了”，然后我们一起核对了记录。",
            "昨天我们一起核对了记录。邻居说：“我说错了”",
            "日期是周二，不是周一。队友说：“我说错了”。",
        ):
            with self.subTest(text=text):
                self.assertEqual(_run(text, kind="experience"), ({0}, set()))
                self.assertEqual(_run(text, [text], kind="experience"), (set(), set()))

    def test_validate_with_coverage_preserves_legacy_and_bound_full_quote(self):
        text = "哥哥说：“我说错了”"
        turns = [{"index": 0, "role": "user", "text": text}]
        naked = {"memoryKind": "experience", "summary": "我说错了", "sourceTurnIndices": [0]}
        ids = [entry["evidenceId"] for entry in build_live_memory_evidence_catalog(turns)]
        self.assertTrue(ids)

        def validate(memories):
            review = {
                "schemaVersion": LIVE_MEMORY_SUPPORT_SCHEMA_VERSION,
                "turnAssessments": [{"turnIndex": 0, "speechAct": "assertion"}],
                "memoryAssessments": [
                    {"memoryIndex": i, "verdict": "supported", "supportingTurnIndices": [0]}
                    for i in range(len(memories))
                ],
                "omittedFactBearingTurnIndices": [],
            }
            return validate_live_memory_support_with_coverage(turns=turns, memories=memories, review=review)[0]

        self.assertEqual(validate([naked]), [naked])
        for field in ("_sourceEvidenceFragmentIds", "evidenceFragmentIds"):
            with self.subTest(field=field):
                bound_naked = {**naked, field: ids}
                bound_full = {**bound_naked, "summary": text}
                self.assertEqual(validate([bound_naked, bound_full]), [bound_full])


if __name__ == "__main__":
    unittest.main()
