import time
import unittest

from app.domain.owner_truth.ontology import (
    _OWNER_CORRECTION_EMOTIONS,
    _owner_affect_clause,
    _owner_correction_emotion_labels,
)


class OwnerCorrectionEmotionLabelsTest(unittest.TestCase):
    def test_mixed_feelings_without_correction(self):
        self.assertEqual(
            _owner_correction_emotion_labels("我既欣慰又失落。"),
            ["欣慰", "失落"],
        )
        self.assertEqual(
            _owner_correction_emotion_labels("我既开心又焦虑，同时有点紧张。"),
            ["开心", "焦虑", "紧张"],
        )
        self.assertEqual(
            _owner_correction_emotion_labels("我开心、难过。"),
            ["开心", "难过"],
        )

    def test_partial_negation_correction_preserves_other_emotions(self):
        cases = [
            ("我既欣慰又失落。不对，我并没有失落。", ["欣慰"]),
            ("我既开心又焦虑。说错了，我并不焦虑。", ["开心"]),
            ("我既开心又焦虑。改口，我并没焦虑。", ["开心"]),
            ("我既开心又紧张。刚才说错了，我没紧张。", ["开心"]),
            ("我既欣慰又遗憾。准确地说，我谈不上遗憾。", ["欣慰"]),
            ("我既欣慰又失落。更正一下，我说不上失落。", ["欣慰"]),
            ("我既开心又难过。不对，我并非难过。", ["开心"]),
            ("我既开心又害怕。不对，我不是害怕。", ["开心"]),
            ("我既开心又焦虑，刚才说错了，我并没有焦虑。", ["开心"]),
            ("我既欣慰又失落。不对，并不是失落。", ["欣慰"]),
            ("我既欣慰又失落。不对，其实并不是失落。", ["欣慰"]),
            ("我既欣慰又失落。不对，不是我失落。", ["欣慰"]),
            ("我既欣慰又失落。不对，其实不是我失落。", ["欣慰"]),
            ("我既欣慰又失落。不对，我并不失落，但我还是欣慰。", ["欣慰"]),
            ("我既欣慰又失落。不对，说错了，我并没有失落。", ["欣慰"]),
            ("我既开心又焦虑。不对：我并没有焦虑。", ["开心"]),
        ]
        for statement, expected in cases:
            with self.subTest(statement=statement):
                self.assertEqual(_owner_correction_emotion_labels(statement), expected)

    def test_sole_emotion_negation_correction_removes_it(self):
        cases = [
            "我难过。不对，我并不难过。",
            "我伤心。说错了，我没伤心。",
            "我焦虑。改口，我不是焦虑。",
            "我开心。更正一下，我并没有开心。",
            "我失落。准确地说，我谈不上失落。",
            "我紧张，不对，我不紧张。",
            "我害怕。不，我并没有害怕。",
            "我遗憾。不对，不是遗憾。",
            "我悲伤。不对，不是我悲伤。",
            "我愤怒。不对，我并非愤怒。",
        ]
        for statement in cases:
            with self.subTest(statement=statement):
                self.assertEqual(_owner_correction_emotion_labels(statement), [])

    def test_negating_absent_emotion_or_double_negation_preserves_group(self):
        self.assertEqual(
            _owner_correction_emotion_labels("我既开心又难过。不对，我并不害怕。"),
            ["开心", "难过"],
        )
        self.assertEqual(
            _owner_correction_emotion_labels("我既欣慰又焦虑。不对，我并没有不欣慰。"),
            ["欣慰", "焦虑"],
        )
        self.assertEqual(
            _owner_correction_emotion_labels("我难过。不对，我并不是不难过。"),
            ["难过"],
        )

    def test_partial_negation_with_replacement_and_multi_negation(self):
        self.assertEqual(
            _owner_correction_emotion_labels("我既欣慰又难过。不对，我不是难过，而是失落。"),
            ["欣慰", "失落"],
        )
        self.assertEqual(
            _owner_correction_emotion_labels("我难过。不对，我不是难过，而是失落。"),
            ["失落"],
        )
        self.assertEqual(
            _owner_correction_emotion_labels("我难过。不对，不是难过，而是失落。"),
            ["失落"],
        )
        self.assertEqual(
            _owner_correction_emotion_labels("我既开心又焦虑。不对，我不是开心，而是有点紧张。"),
            ["焦虑", "紧张"],
        )
        self.assertEqual(
            _owner_correction_emotion_labels("我既欣慰又难过。不对，我不是难过，也不是欣慰。"),
            [],
        )
        self.assertEqual(
            _owner_correction_emotion_labels("我既开心又焦虑。不对，我既不开心也不焦虑。"),
            [],
        )
        self.assertEqual(
            _owner_correction_emotion_labels("我既开心又焦虑。不对，并不是我开心，也不是我焦虑。"),
            [],
        )

    def test_whole_affirmative_and_unknown_corrections(self):
        self.assertEqual(
            _owner_correction_emotion_labels("我难过。不对，我开心。"),
            ["开心"],
        )
        self.assertEqual(
            _owner_correction_emotion_labels("我既开心又焦虑。准确地说，我只是紧张。"),
            ["紧张"],
        )
        self.assertEqual(
            _owner_correction_emotion_labels("我既欣慰又失落。不对，我只是欣慰。"),
            ["欣慰"],
        )
        self.assertEqual(
            _owner_correction_emotion_labels("我难过。不对，我说不上来。"),
            [],
        )
        self.assertEqual(
            _owner_correction_emotion_labels("我既欣慰又失落。不对，我不知道什么感受。"),
            [],
        )
        self.assertEqual(
            _owner_correction_emotion_labels("我既欣慰又失落。不对，我可能失落。"),
            ["欣慰"],
        )
        self.assertEqual(
            _owner_correction_emotion_labels("我失落。不对，我可能失落。"),
            [],
        )
        self.assertEqual(
            _owner_correction_emotion_labels("我开心。不对，我可能难过。"),
            [],
        )

    def test_ordinary_reassignment_to_relatives_colleagues_and_pronouns(self):
        cases = [
            ("我既开心又焦虑。刚才说错了，是妈妈焦虑。", ["开心"]),
            ("我既欣慰又失落。不对，是我妈失落。", ["欣慰"]),
            ("我既开心又紧张。说错了，是我爸很紧张。", ["开心"]),
            ("我既欣慰又难过。改口，是同事难过。", ["欣慰"]),
            ("我既开心又焦虑。更正一下，是我同事有点焦虑。", ["开心"]),
            ("我既快乐又伤心。准确地说，是我的同事伤心。", ["快乐"]),
            ("我既高兴又愤怒。不对，是领导在愤怒。", ["高兴"]),
            ("我既开心又害怕。不对，是我妹妹感到害怕。", ["开心"]),
            ("我既欣慰又遗憾。不对，我表姐非常遗憾。", ["欣慰"]),
            ("我既欣慰又失落。不对，是他们失落。", ["欣慰"]),
            ("我既欣慰又失落。不对，是她失落。", ["欣慰"]),
            ("我既欣慰又失落。不对，是别人失落。", ["欣慰"]),
            ("我既欣慰又焦虑。不对，是妈妈替我焦虑。", ["欣慰"]),
            ("我既欣慰又紧张。不对，是同事一直在紧张。", ["欣慰"]),
            ("我既欣慰又焦虑。不对，那是妈妈的焦虑。", ["欣慰"]),
            ("我既欣慰又失落。不对，其实是我同事在失落。", ["欣慰"]),
            ("我既欣慰又焦虑。不对，他焦虑。", ["欣慰"]),
            ("我焦虑。不对，是妈妈焦虑。", []),
            ("我失落。不对，是同事失落。", []),
            ("我既开心又焦虑，刚才说错了，是妈妈焦虑。", ["开心"]),
            ("我既开心又焦虑。不对，说错了，是同事焦虑。", ["开心"]),
            ("我既开心又焦虑。不对，我并不是开心，是妈妈焦虑。", []),
            ("我既开心又焦虑。不对，是妈妈焦虑，但我确实开心。", ["开心"]),
            ("我既开心又焦虑。不对，是同事焦虑，我还是有点紧张。", ["开心", "紧张"]),
        ]
        for statement, expected in cases:
            with self.subTest(statement=statement):
                self.assertEqual(_owner_correction_emotion_labels(statement), expected)

    def test_inverted_reassignment_to_relatives_colleagues_and_pronouns(self):
        cases = [
            ("我既开心又焦虑。刚才说错了，焦虑的是妈妈。", ["开心"]),
            ("我既欣慰又失落。不对，失落的是我妈妈。", ["欣慰"]),
            ("我既开心又焦虑。说错了，真正焦虑的是我同事。", ["开心"]),
            ("我既开心又难过。改口，感到难过的是我的同事。", ["开心"]),
            ("我既欣慰又紧张。更正一下，紧张的其实是领导。", ["欣慰"]),
            ("我既欣慰又难过。准确地说，难过的人是我爸。", ["欣慰"]),
            ("我既欣慰又焦虑。不对，焦虑的不是我，是同事。", ["欣慰"]),
            ("我既欣慰又焦虑。不对，焦虑的并不是我，是我妈。", ["欣慰"]),
            ("我既欣慰又焦虑。不对，焦虑的不是我。", ["欣慰"]),
            ("我既欣慰又失落。不对，最失落的是我奶奶。", ["欣慰"]),
            ("我既欣慰又失落。不对，失落的是我妈而不是我。", ["欣慰"]),
            ("我既开心又焦虑。不对，焦虑的是他们。", ["开心"]),
            ("我既开心又焦虑。不对，焦虑的是他。", ["开心"]),
            ("我既开心又焦虑。不对，焦虑的是别人。", ["开心"]),
            ("我焦虑。不对，焦虑的是我同事。", []),
            ("我既开心又焦虑，刚才说错了，焦虑的是我妈妈。", ["开心"]),
            ("我既开心又焦虑。不对，我并不是开心，焦虑的是同事。", []),
            ("我既开心又焦虑。不对，焦虑的是妈妈，我只是开心。", ["开心"]),
        ]
        for statement, expected in cases:
            with self.subTest(statement=statement):
                self.assertEqual(_owner_correction_emotion_labels(statement), expected)

    def test_reassignment_safeguards(self):
        cases = [
            ("我既开心又焦虑。不对，是妈妈不焦虑。", ["开心", "焦虑"]),
            ("我既开心又焦虑。不对，是妈妈可能焦虑。", ["开心", "焦虑"]),
            ("我既开心又焦虑。不对，好像是妈妈焦虑。", ["开心", "焦虑"]),
            ("我既开心又焦虑。不对，可能是妈妈焦虑。", ["开心", "焦虑"]),
            ("我既开心又焦虑。不对，是妈妈让我焦虑。", ["开心", "焦虑"]),
            ("我既开心又焦虑。不对，让我焦虑的是我同事。", ["开心", "焦虑"]),
            ("我既开心又焦虑。不对，是妈妈觉得我焦虑。", ["开心", "焦虑"]),
            ("我既开心又焦虑。不对，焦虑的是我。", ["开心", "焦虑"]),
            ("我既开心又焦虑。不对，焦虑的不是妈妈。", ["开心", "焦虑"]),
            ("我既开心又焦虑。不对，不焦虑的是妈妈。", ["开心", "焦虑"]),
            ("我既开心又焦虑。不对，可能焦虑的是妈妈。", ["开心", "焦虑"]),
            ("我既开心又焦虑。不对，焦虑的是妈妈和我。", ["开心", "焦虑"]),
            ("我既开心又焦虑。不对，同事也焦虑。", ["开心", "焦虑"]),
            ("我既开心又焦虑。不对，是我妈和我焦虑。", ["开心", "焦虑"]),
            ("我既开心又焦虑。不对，是妈妈难过。", ["开心", "焦虑"]),
        ]
        for statement, expected in cases:
            with self.subTest(statement=statement):
                self.assertEqual(_owner_correction_emotion_labels(statement), expected)

    def test_others_affect_without_correction_never_affects_owner(self):
        cases = [
            ("我既开心又焦虑。妈妈焦虑。", ["开心", "焦虑"]),
            ("我既开心又焦虑。我妈妈很焦虑。", ["开心", "焦虑"]),
            ("我既开心又焦虑。同事紧张。", ["开心", "焦虑"]),
            ("我既开心又焦虑。是同事焦虑。", ["开心", "焦虑"]),
            ("我既开心又焦虑。焦虑的是我妈妈。", ["开心", "焦虑"]),
            ("我既开心又焦虑。焦虑的不是我，是同事。", ["开心"]),
            ("我既开心又焦虑。他焦虑。", ["开心", "焦虑"]),
            ("我既开心又焦虑。她其实很焦虑。", ["开心", "焦虑"]),
            ("我难过。爸爸也很难过。", ["难过"]),
            ("妈妈焦虑。", []),
            ("同事难过。", []),
            ("他开心，她难过。", []),
        ]
        for statement, expected in cases:
            with self.subTest(statement=statement):
                self.assertEqual(_owner_correction_emotion_labels(statement), expected)

    def test_quotes_hypotheses_questions_and_reported_speech_protections(self):
        cases = [
            ('他说“我开心”。', []),
            ('我既开心又难过。他说“不对，我并不难过”。', ["开心", "难过"]),
            ('我既开心又难过。他问我「不对，是妈妈难过吗」。', ["开心", "难过"]),
            ('我既开心又难过。如果我说错了，我并不难过。', ["开心", "难过"]),
            ('我既开心又难过。假如是妈妈难过。', ["开心", "难过"]),
            ('我既开心又难过。要是焦虑的是同事。', ["开心", "难过"]),
            ('我既开心又难过。不对，是妈妈难过吗？', ["开心", "难过"]),
            ('我既开心又难过。不对，难过的是同事吗？', ["开心", "难过"]),
            ('我既开心又难过。他说，不对，是妈妈难过。', ["开心", "难过"]),
            ('我既开心又难过。他说不对，是妈妈难过。', ["开心", "难过"]),
            ('我可能开心。', []),
            ('我不开心。', []),
            ('我不开心，只是有点失落。', ["失落"]),
        ]
        for statement, expected in cases:
            with self.subTest(statement=statement):
                self.assertEqual(_owner_correction_emotion_labels(statement), expected)

    def test_group_isolation_and_temporal_perception(self):
        self.assertEqual(
            _owner_correction_emotion_labels("我既欣慰又失落。我既开心又难过。不对，是妈妈难过。"),
            ["欣慰", "失落", "开心"],
        )
        self.assertEqual(
            _owner_correction_emotion_labels("我收到消息之后我有点欣慰。"),
            ["欣慰"],
        )
        self.assertEqual(
            _owner_correction_emotion_labels("我听到消息，心里有点失落。"),
            ["失落"],
        )

    def test_out_of_vocabulary_words_not_guessed(self):
        self.assertNotIn("放心", _OWNER_CORRECTION_EMOTIONS)
        self.assertEqual(_owner_correction_emotion_labels("我既放心又高兴。"), ["高兴"])
        self.assertEqual(_owner_correction_emotion_labels("我放心。"), [])
        self.assertEqual(
            _owner_correction_emotion_labels("我既放心又高兴。不对，我并没有高兴。"),
            [],
        )
        self.assertEqual(
            _owner_correction_emotion_labels("我既放心又高兴。不对，是同事高兴。"),
            [],
        )
        self.assertEqual(
            _owner_correction_emotion_labels("我既欣慰又高兴。不对，是同事放心。"),
            ["欣慰", "高兴"],
        )

    def test_owner_affect_clause_signature(self):
        self.assertEqual(_owner_affect_clause("很开心"), ("开心", False))
        self.assertEqual(_owner_affect_clause("并不难过"), ("难过", True))
        self.assertEqual(_owner_affect_clause("放心"), (None, False))

    def test_linear_time_no_catastrophic_backtracking(self):
        cases = [
            "我" + "不" * 500 + "开心",
            "我" + "其实" * 500 + "开心",
            "我既开心又难过。不对，" + "是妈妈" * 200 + "难过。",
            "我既开心又难过。不对，" + "的" * 1000 + "是同事。",
            "我收到" + "消" * 2000 + "的时候开心。",
            "我难过。不对，说不上" + "感" * 2000 + "感受。",
        ]
        for statement in cases:
            start = time.perf_counter()
            result = _owner_correction_emotion_labels(statement)
            elapsed = time.perf_counter() - start
            self.assertIsInstance(result, list)
            self.assertLess(elapsed, 0.5, f"slow parse ({elapsed:.3f}s) for len={len(statement)}")

    def test_accurate_correction_variants_not_treated_as_reported_speech(self):
        cases = [
            ("我既欣慰又遗憾。准确来说，我谈不上遗憾。", ["欣慰"]),
            ("我既欣慰又遗憾。准确说，我谈不上遗憾。", ["欣慰"]),
            ("我既开心又焦虑。准确地说：我只是紧张。", ["紧张"]),
            ("我既放心又高兴。准确地说，我并没有高兴。", []),
            ("我既开心又难过。他说，准确地说，我并不难过。", ["开心", "难过"]),
            ("我既开心又难过。准确地说，他说，我并不难过。", ["开心", "难过"]),
            ("我既开心又难过。他准确地说，我并不难过。", ["开心", "难过"]),
            ("我既开心又难过。不对，她说，是妈妈难过。", ["开心", "难过"]),
        ]
        for statement, expected in cases:
            with self.subTest(statement=statement):
                self.assertEqual(_owner_correction_emotion_labels(statement), expected)

    def test_paired_oov_recovery_and_safeguards(self):
        cases = [
            ("我既安心又高兴。", ["高兴"]),
            ("我既踏实又非常高兴。", ["高兴"]),
            ("我既有点放心又有点高兴。", ["高兴"]),
            ("我其实既放心又高兴。", ["高兴"]),
            ("我既放心又高兴，同时有点紧张。", ["高兴", "紧张"]),
            ("我既放心又高兴又紧张。", ["高兴", "紧张"]),
            ("我收到消息之后我既放心又高兴。", ["高兴"]),
            ("我难过。不对，我既放心又高兴。", ["高兴"]),
            ("我既看见她难过又听她说高兴。", []),
            ("我既不安心又不高兴。", []),
            ("我既不安心又高兴。", []),
            ("我既不放心又高兴。", []),
            ("我既完全不放心又高兴。", []),
            ("我既放心又不高兴。", []),
            ("我既放心又可能高兴。", []),
            ("我既放心不下又高兴。", []),
            ("我既看见她难过又高兴。", []),
            ("我既放心又听她说高兴。", []),
            ("我既放心又觉得她高兴。", []),
            ("我既听说她通过又高兴。", []),
            ("他说我既放心又高兴。", []),
            ('他说“我既放心又高兴”。', []),
            ("如果我既放心又高兴。", []),
            ("我既放心又高兴吗？", []),
        ]
        for statement, expected in cases:
            with self.subTest(statement=statement):
                self.assertEqual(_owner_correction_emotion_labels(statement), expected)

    def test_paired_oov_linear_time(self):
        cases = [
            ("我既" + "放" * 500 + "又高兴。", ["高兴"]),
            ("我既" + "又" * 500 + "高兴。", []),
            ("我既" + "不" * 500 + "安心又高兴。", []),
        ]
        for statement, expected in cases:
            start = time.perf_counter()
            result = _owner_correction_emotion_labels(statement)
            elapsed = time.perf_counter() - start
            self.assertEqual(result, expected)
            self.assertLess(elapsed, 0.5, f"slow parse ({elapsed:.3f}s) for len={len(statement)}")

    def test_direct_inverted_self_denial_and_protections(self):
        cases = [
            ("我既开心又焦虑。焦虑的不是我，是同事。", ["开心"]),
            ("我既开心又焦虑。焦虑的并不是我，是同事。", ["开心"]),
            ("我既开心又焦虑。焦虑的并非我，是同事。", ["开心"]),
            ("我既开心又焦虑。焦虑的不是我自己，是同事。", ["开心"]),
            ("我既开心又焦虑。其实焦虑的不是我，是同事。", ["开心"]),
            ("我既开心又焦虑。真正焦虑的不是我，是同事。", ["开心"]),
            ("我既开心又焦虑。焦虑的是同事而不是我。", ["开心"]),
            ("我既开心又焦虑。焦虑的不是我。", ["开心"]),
            ("我焦虑。焦虑的不是我，是同事。", []),
            ("昨天我焦虑。昨天焦虑的不是我。", []),
            ("昨天我焦虑。今天焦虑的不是我。", ["焦虑"]),
            ("昨天我焦虑。今天焦虑的不是我，是同事。", ["焦虑"]),
            ("我昨天焦虑。今天焦虑的不是我。", ["焦虑"]),
            ("刚才我焦虑。现在焦虑的不是我。", ["焦虑"]),
            ("我既开心又焦虑。今天焦虑的不是我。", ["开心", "焦虑"]),
            ("昨天我焦虑。焦虑的不是我。", ["焦虑"]),
            ("我既开心又焦虑。今天，焦虑的不是我。", ["开心", "焦虑"]),
            ("昨天下午我焦虑。昨天晚上焦虑的不是我。", ["焦虑"]),
            ('我既开心又焦虑。“焦虑的不是我，是同事。”', ["开心", "焦虑"]),
            ('我既开心又焦虑。他说“焦虑的不是我，是同事”。', ["开心", "焦虑"]),
            ("我既开心又焦虑。他说，焦虑的不是我，是同事。", ["开心", "焦虑"]),
            ("我既开心又焦虑。他说：焦虑的不是我，是同事。", ["开心", "焦虑"]),
            ("我既开心又焦虑。如果焦虑的不是我，是同事。", ["开心", "焦虑"]),
            ("我既开心又焦虑。假如焦虑的不是我。", ["开心", "焦虑"]),
            ("我既开心又焦虑。要是焦虑的不是我，是同事。", ["开心", "焦虑"]),
            ("我既开心又焦虑。焦虑的不是我吗？", ["开心", "焦虑"]),
            ("我既开心又焦虑。同事也焦虑。", ["开心", "焦虑"]),
            ("我既开心又焦虑。焦虑的不是同事，是我。", ["开心", "焦虑"]),
            ("我既开心又焦虑。可能焦虑的不是我。", ["开心", "焦虑"]),
            ("我既开心又焦虑。不焦虑的不是我。", ["开心", "焦虑"]),
        ]
        for statement, expected in cases:
            with self.subTest(statement=statement):
                self.assertEqual(_owner_correction_emotion_labels(statement), expected)

    def test_paired_missing_first_conjunct_rejected(self):
        cases = [
            ("我既又难过。", []),
            ("我既又紧张。", []),
            ("我既  又焦虑。", []),
            ("我既也失落。", []),
            ("我既也又焦虑。", []),
            ("我既同时又害怕。", []),
            ("我其实既又欣慰。", []),
            ("我既不又遗憾。", []),
            ("我既" + "又" * 200 + "欣慰。", []),
            ("我既" + "也" * 200 + "又失落。", []),
            ("我既清醒又欣慰。", ["欣慰"]),
            ("我既平静又难过。", ["难过"]),
            ("我既松弛又紧张。", ["紧张"]),
            ("我既踏实又快乐。", ["快乐"]),
            ("我既遗憾又欣慰。", ["遗憾", "欣慰"]),
        ]
        for statement, expected in cases:
            with self.subTest(statement=statement):
                self.assertEqual(_owner_correction_emotion_labels(statement), expected)


if __name__ == "__main__":
    unittest.main()
