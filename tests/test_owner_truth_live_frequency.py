"""Independent unittest suite for conservative habit-frequency isolation."""
from copy import deepcopy
import unittest

from app.services.owner_truth_live_memory_contract_errors import LiveMemoryContractFailure
from app.services.owner_truth_live_memory_support import (
    LIVE_MEMORY_SUPPORT_SCHEMA_VERSION,
    build_live_memory_evidence_catalog,
    validate_live_memory_support_with_coverage,
)


def _user(index, text):
    return {"index": index, "role": "user", "text": text}


def _facet_entry(value, indices, *, mode="ownerStated", confidence=1.0):
    return {
        "value": value,
        "evidenceMode": mode,
        "confidence": confidence,
        "sourceTurnIndices": list(indices),
    }


def _empty_facets(**overrides):
    base = {
        "confidence": 0.9,
        "people": [],
        "time": [],
        "places": [],
        "relationships": [],
        "emotions": [],
        "values": [],
        "personality": [],
        "habits": [],
        "goals": [],
        "identity": [],
        "reflections": [],
    }
    base.update(overrides)
    return base


def _event_memory(
    summary,
    indices,
    *,
    private_ids=None,
    public_ids=None,
    facets=None,
    dimensions=None,
    fact_type="event",
    predicate="occurred",
    obj=None,
    polarity="positive",
    strength=None,
    superlative=False,
    applicability="historical",
    valid_time=None,
    place=None,
    scenario=None,
    atom_ids=None,
):
    item = {
        "memoryKind": "experience",
        "summary": summary,
        "sourceTurnIndices": list(indices),
        "facets": facets if facets is not None else _empty_facets(),
        "factType": fact_type,
        "dimensions": list(dimensions) if dimensions is not None else ["lifeEvents"],
        "predicate": predicate,
        "object": obj,
        "qualifiers": {
            "polarity": polarity,
            "strengthExpression": strength,
            "superlativeAsserted": superlative,
            "currentApplicability": applicability,
            "validTime": valid_time
            if valid_time is not None
            else {
                "start": None,
                "end": None,
                "precision": "unknown",
                "expression": None,
            },
            "place": place,
            "scenario": scenario,
        },
    }
    if private_ids is not None:
        item["_sourceEvidenceFragmentIds"] = list(private_ids)
    if public_ids is not None:
        item["evidenceFragmentIds"] = list(public_ids)
    if atom_ids is not None:
        item["_atomIds"] = list(atom_ids)
    return item


def _review(turns, supporting, *, acts=None, atoms=None):
    acts = acts or {}
    payload = {
        "schemaVersion": LIVE_MEMORY_SUPPORT_SCHEMA_VERSION,
        "turnAssessments": [
            {"turnIndex": t["index"], "speechAct": acts.get(t["index"], "assertion")}
            for t in turns
        ],
        "memoryAssessments": [
            {"memoryIndex": idx, "verdict": "supported", "supportingTurnIndices": list(sup)}
            for idx, sup in enumerate(supporting)
        ],
        "omittedFactBearingTurnIndices": [],
    }
    if atoms is not None:
        payload["responsibilityAtomIds"] = list(atoms)
        payload["omittedOwnedAtomIds"] = []
    return payload


class HabitFrequencyIsolationTests(unittest.TestCase):
    def _catalog_by_turn(self, turns):
        grouped = {}
        for item in build_live_memory_evidence_catalog(turns):
            grouped.setdefault(item["turnIndex"], []).append(item["evidenceId"])
        return grouped

    def _run(self, turns, memories, supporting, **kwargs):
        proof = kwargs.pop("proof", None) or _review(turns, supporting)
        turns_before = deepcopy(turns)
        memories_before = deepcopy(memories)
        proof_before = deepcopy(proof)
        try:
            return validate_live_memory_support_with_coverage(
                turns=turns, memories=memories, review=proof, **kwargs
            )
        finally:
            self.assertEqual(turns, turns_before)
            self.assertEqual(memories, memories_before)
            self.assertEqual(proof, proof_before)

    def test_draft_shaped_habit_isolated_while_preserving_receipts_time_place_and_companions(self):
        t1 = "我今天独自修好了旧台灯，又给窗台的薄荷换了盆。"
        t3 = "老同学说他有点紧张。我自己一边觉得轻松，一边又有些舍不得。"
        turns = [_user(1, t1), _user(3, t3)]
        frags = self._catalog_by_turn(turns)
        m0 = _event_memory(
            t1,
            [1],
            private_ids=frags[1],
            facets=_empty_facets(
                time=[_facet_entry("今天", [1])],
                places=[_facet_entry("窗台", [1])],
                habits=[_facet_entry("长期习惯独自维修旧电器并定期给植物换盆", [1])],
            ),
            valid_time={"start": None, "end": None, "precision": "unknown", "expression": "今天"},
            place="窗台",
        )
        m1 = _event_memory(
            "老同学说他有点紧张。",
            [3],
            private_ids=[frags[3][0]],
            facets=_empty_facets(people=[_facet_entry("老同学", [3])]),
            polarity="unknown",
            strength="有点",
        )
        m2 = {
            "memoryKind": "emotion",
            "label": "我自己一边觉得轻松，一边又有些舍不得。",
            "sourceTurnIndices": [3],
            "facets": _empty_facets(
                emotions=[_facet_entry("轻松", [3]), _facet_entry("舍不得", [3])]
            ),
            "_sourceEvidenceFragmentIds": [frags[3][1]],
            "factType": "affect",
            "dimensions": ["emotions"],
            "predicate": "felt",
            "object": None,
            "qualifiers": {
                "polarity": "unknown",
                "strengthExpression": "有些",
                "superlativeAsserted": False,
                "currentApplicability": "unknown",
                "validTime": {"start": None, "end": None, "precision": "unknown", "expression": None},
                "place": None,
                "scenario": None,
            },
            "affect": {
                "experiencer": "我",
                "target": None,
                "trigger": None,
                "emotionExpression": "一边觉得轻松，一边又有些舍不得",
                "reporter": "我",
            },
        }
        kept, assessments = self._run(turns, [m0, m1, m2], [[1], [3], [3]])
        self.assertEqual(len(kept), 3)
        self.assertEqual(kept[0]["summary"], t1)
        self.assertEqual(kept[0]["sourceTurnIndices"], [1])
        self.assertEqual(kept[0]["_sourceEvidenceFragmentIds"], frags[1])
        self.assertEqual(kept[0]["facets"]["habits"], [])
        self.assertEqual(kept[0]["facets"]["time"], m0["facets"]["time"])
        self.assertEqual(kept[0]["facets"]["places"], m0["facets"]["places"])
        self.assertEqual(kept[0]["facets"]["confidence"], 0.9)
        self.assertEqual(kept[0]["qualifiers"]["validTime"], m0["qualifiers"]["validTime"])
        self.assertEqual(kept[0]["qualifiers"]["place"], "窗台")
        self.assertEqual(kept[1], m1)
        self.assertEqual(kept[2], m2)
        self.assertEqual(assessments[0]["speechAct"], "assertion")
        self.assertEqual(assessments[1]["speechAct"], "assertion")

    def test_original_and_synthetic_unsupported_habits_isolated(self):
        cases = (
            ("我周三中午在街角面馆吃了一碗番茄鸡蛋面。", "长期偏爱每天中午吃番茄鸡蛋面"),
            ("我昨天晚上把阳台的防雨帘收了起来。", "一向习惯每晚整理阳台物品"),
            ("我昨天下午在邮局寄出了一个纸箱包裹。", "长期习惯去邮局"),
            ("我昨天到邮局寄了一个纸箱包裹。", "每次都会亲自去邮局寄件"),
            ("我昨天下午赢得了羽毛球比赛。", "经常参加羽毛球比赛"),
            ("我上周三下午在书房修好了抽屉滑轨。", "平时总是自己修理家中家具"),
            ("我前天傍晚在客厅把旧闹钟的电池换掉了。", "定期检查家里所有电器"),
        )
        for text, inferred in cases:
            with self.subTest(text=text, inferred=inferred):
                turns = [_user(1, text)]
                frags = self._catalog_by_turn(turns)[1]
                mem = _event_memory(
                    text,
                    [1],
                    private_ids=frags,
                    public_ids=frags,
                    facets=_empty_facets(habits=[_facet_entry(inferred, [1])]),
                )
                kept, _ = self._run(turns, [mem], [[1]])
                self.assertEqual(len(kept), 1)
                self.assertEqual(kept[0]["facets"]["habits"], [])
                self.assertEqual(kept[0]["summary"], text)
                self.assertEqual(kept[0]["_sourceEvidenceFragmentIds"], frags)
                self.assertEqual(kept[0]["evidenceFragmentIds"], frags)

    def test_closed_same_day_valid_time_still_isolates_unsupported_habit(self):
        text = "我昨天下午在五金店买了一卷电工胶带。"
        turns = [_user(1, text)]
        frags = self._catalog_by_turn(turns)[1]
        mem = _event_memory(
            text,
            [1],
            private_ids=frags,
            facets=_empty_facets(habits=[_facet_entry("经常光顾五金店囤货", [1])]),
            valid_time={
                "start": "2026-12-22",
                "end": "2026-12-22",
                "precision": "day",
                "expression": "昨天",
            },
        )
        kept, _ = self._run(turns, [mem], [[1]])
        self.assertEqual(kept[0]["facets"]["habits"], [])
        self.assertEqual(kept[0]["qualifiers"]["validTime"], mem["qualifiers"]["validTime"])

    def test_independent_story_one_bike_repair(self):
        t1 = "我上周六下午在楼下车棚换好了自行车刹车线，又给链条上了油。"
        t3 = "邻居大哥说他最近腰疼。我自己昨晚只是把工具箱擦干净放回了阳台。"
        turns = [_user(1, t1), _user(3, t3)]
        frags = self._catalog_by_turn(turns)
        m0 = _event_memory(
            t1,
            [1],
            private_ids=frags[1],
            facets=_empty_facets(
                time=[_facet_entry("上周六下午", [1])],
                places=[_facet_entry("楼下车棚", [1])],
                habits=[_facet_entry("长期习惯定期自行保养自行车", [1])],
            ),
            valid_time={"start": None, "end": None, "precision": "unknown", "expression": "上周六下午"},
            place="楼下车棚",
        )
        m1 = _event_memory(
            "邻居大哥说他最近腰疼。",
            [3],
            private_ids=[frags[3][0]],
            facets=_empty_facets(people=[_facet_entry("邻居大哥", [3])]),
            polarity="unknown",
        )
        m2 = _event_memory(
            "我自己昨晚只是把工具箱擦干净放回了阳台。",
            [3],
            private_ids=[frags[3][1]],
            facets=_empty_facets(places=[_facet_entry("阳台", [3])]),
        )
        kept, _ = self._run(turns, [m0, m1, m2], [[1], [3], [3]])
        self.assertEqual(kept[0]["facets"]["habits"], [])
        self.assertEqual(kept[0]["facets"]["time"], m0["facets"]["time"])
        self.assertEqual(kept[0]["facets"]["places"], m0["facets"]["places"])
        self.assertEqual(kept[0]["_sourceEvidenceFragmentIds"], frags[1])
        self.assertEqual(kept[1], m1)
        self.assertEqual(kept[2], m2)

    def test_independent_story_two_parcel_pickup_and_joy_preserved(self):
        t1 = "昨天早上八点半我在驿站取回了两个纸箱，又去菜场买了两把青菜。"
        t3 = "我今天终于盼到了录取通知书，笑出了声。"
        turns = [_user(1, t1), _user(3, t3)]
        frags = self._catalog_by_turn(turns)
        verbatim_entry = _facet_entry("在驿站取回了两个纸箱", [1])
        inferred_habit = _facet_entry("经常每天早上顺路取件并买菜", [1])
        m0 = _event_memory(
            t1,
            [1],
            private_ids=frags[1],
            facets=_empty_facets(habits=[inferred_habit, verbatim_entry]),
        )
        m1 = _event_memory(
            t3,
            [3],
            private_ids=frags[3],
            facets=_empty_facets(emotions=[_facet_entry("喜悦", [3])]),
        )
        kept, _ = self._run(turns, [m0, m1], [[1], [3]])
        self.assertEqual(kept[0]["facets"]["habits"], [verbatim_entry])
        self.assertEqual(kept[1], m1)

    def test_mixed_habit_entries_keep_verbatim_preference_and_non_habit_compounds(self):
        text = "我昨天下午在邮局寄出了一个纸箱包裹。"
        turns = [_user(1, text)]
        frags = self._catalog_by_turn(turns)[1]
        kept_entries = [
            _facet_entry("在邮局寄出了一个纸箱包裹", [1]),
            _facet_entry("偏好线下邮寄", [1]),
            _facet_entry("做事比较有条理", [1]),
            _facet_entry("长期有效", [1]),
            _facet_entry("定期存款", [1]),
            _facet_entry("习惯用语", [1]),
            _facet_entry("长期项目", [1]),
        ]
        dropped_entries = [
            _facet_entry("定期寄包裹", [1]),
            _facet_entry("经常去邮局寄东西", [1]),
        ]
        mem = _event_memory(
            text,
            [1],
            private_ids=frags,
            facets=_empty_facets(habits=dropped_entries + kept_entries),
        )
        kept, _ = self._run(turns, [mem], [[1]])
        self.assertEqual(kept[0]["facets"]["habits"], kept_entries)

    def test_only_unsupported_post_event_emotion_and_comparative_values_are_isolated(self):
        cases = (
            ("我昨天终于盼到了录取通知书，笑出了声。", "emotions", "喜悦", False),
            ("我上周日把旧木椅搬到了楼下杂物间。", "values", "认为节俭保管旧家具比追求新品更重要", True),
            ("我昨天下午在邮局寄出了一个纸箱包裹。", "emotions", "寄完包裹后感到格外欣慰和满足", True),
            ("我今天早上在社区服务站交了水费。", "emotions", "心里感到非常踏实和安心", False),
        )
        for text, key, value, isolated in cases:
            with self.subTest(text=text, key=key):
                turns = [_user(1, text)]
                frags = self._catalog_by_turn(turns)[1]
                mem = _event_memory(
                    text,
                    [1],
                    private_ids=frags,
                    facets=_empty_facets(**{key: [_facet_entry(value, [1])]}),
                )
                kept, _ = self._run(turns, [mem], [[1]])
                expected = deepcopy(mem)
                if isolated:
                    expected["facets"][key] = []
                self.assertEqual(kept, [expected])

        # Mixed habit + emotion/value/preference facets are conservatively kept untouched.
        text = "我昨天下午在邮局寄出了一个纸箱包裹。"
        turns = [_user(1, text)]
        frags = self._catalog_by_turn(turns)[1]
        for other_key, other_val in (
            ("emotions", "感到欣慰"),
            ("values", "重视守时"),
            ("preferences", "偏爱线下办理"),
        ):
            with self.subTest(other_key=other_key):
                mem = _event_memory(
                    text,
                    [1],
                    private_ids=frags,
                    facets=_empty_facets(
                        habits=[_facet_entry("长期习惯去邮局", [1])],
                        **{other_key: [_facet_entry(other_val, [1])]},
                    ),
                )
                kept, _ = self._run(turns, [mem], [[1]])
                self.assertEqual(kept, [mem])

    def test_supported_habits_inherent_long_term_terms_and_uncertain_evidence_protected(self):
        cases = (
            ("我每周二晚上在社区活动室练习毛笔字时总觉得心里很踏实。", "每周二晚上在社区活动室练习毛笔字", None),
            ("我昨天第三次去车站送朋友。", "反复前往车站", None),
            ("我昨天把窗帘重新挂了一遍。", "习惯反复调整窗帘", None),
            ("我昨天又去了车站。", "经常去车站", None),
            ("我昨天下午去诊所复查了。", "定期复查", {"start": None, "end": None, "precision": "unknown", "expression": "每季度"}),
            ("我昨天买了一张长期有效的月票。", "长期购买月票", None),
            ("我昨天下午去银行取了一笔定期存款。", "定期去银行办理业务", None),
            ("我昨天整理了家里的常备药箱。", "习惯定期整理药箱", None),
            ("我昨天下午去超市买了日常用的洗洁精。", "经常购买日用品", None),
            ("我昨天晚上习惯性地检查了窗锁。", "长期习惯每晚检查窗锁", None),
            ("我昨天在街角面馆吃了一碗喜欢的番茄鸡蛋面。", "经常吃番茄鸡蛋面", None),
            ("我修了去年买的那台旧台灯。", "长期习惯修理旧电器", None),
            ("我昨天整理了今天要穿的衬衫。", "每天提前整理衣物", None),
            ("我昨天到今天在家整理了书柜。", "长期习惯整理书柜", None),
            ("我昨天和前天整理了阳台的书架。", "经常整理阳台", None),
            ("我昨天去街角书店逛。", "经常逛书店", None),
            ("我昨天正在修旧台灯。", "经常自己修灯", None),
            ("“我昨天下午在邮局寄出了一个纸箱包裹。”", "长期习惯去邮局", None),
            ("我昨天把桌脚拧紧了，但是还没上胶。", "长期习惯修家具", None),
            ("我们昨天下午把阳台的防雨帘收了起来。", "一向习惯每晚整理阳台物品", None),
            ("我和朋友昨天下午在邮局寄出了包裹。", "长期习惯去邮局", None),
            ("我昨天把旧书送给了他。", "长期习惯整理旧书", None),
        )
        for text, habit_val, vt in cases:
            with self.subTest(text=text, habit_val=habit_val):
                turns = [_user(1, text)]
                frags = self._catalog_by_turn(turns)[1]
                mem = _event_memory(
                    text,
                    [1],
                    private_ids=frags,
                    facets=_empty_facets(habits=[_facet_entry(habit_val, [1])]),
                    valid_time=vt,
                )
                kept, _ = self._run(turns, [mem], [[1]])
                self.assertEqual(kept, [mem])

        # Time-facet periodicity and correction/timeSupplement speech acts stay untouched.
        text = "我昨天下午在邮局寄出了一个纸箱包裹。"
        turns = [_user(1, text)]
        frags = self._catalog_by_turn(turns)[1]
        habit_facets = _empty_facets(habits=[_facet_entry("长期习惯去邮局", [1])])
        for act in ("correction", "timeSupplement"):
            with self.subTest(speech_act=act):
                mem = _event_memory(text, [1], private_ids=frags, facets=habit_facets)
                kept, _ = self._run(turns, [mem], [[1]], proof=_review(turns, [[1]], acts={1: act}))
                self.assertEqual(kept, [mem])
        periodic_time_mem = _event_memory(
            text,
            [1],
            private_ids=frags,
            facets=_empty_facets(
                time=[_facet_entry("每周三", [1])],
                habits=[_facet_entry("长期习惯去邮局", [1])],
            ),
        )
        kept, _ = self._run(turns, [periodic_time_mem], [[1]])
        self.assertEqual(kept, [periodic_time_mem])

    def test_lexical_le_plus_aspect_le_isolates_unsupported_habit(self):
        text = "我昨天了解了台灯的结构。"
        turns = [_user(1, text)]
        frags = self._catalog_by_turn(turns)[1]
        inferred_habit = _facet_entry("长期习惯研究电器", [1])
        mem = _event_memory(
            text,
            [1],
            private_ids=frags,
            public_ids=frags,
            facets=_empty_facets(habits=[inferred_habit]),
        )
        kept, _ = self._run(turns, [mem], [[1]])
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0]["facets"]["habits"], [])
        self.assertEqual(kept[0]["summary"], text)
        self.assertEqual(kept[0]["sourceTurnIndices"], [1])
        self.assertEqual(kept[0]["_sourceEvidenceFragmentIds"], frags)
        self.assertEqual(kept[0]["evidenceFragmentIds"], frags)
        self.assertEqual(mem["facets"]["habits"], [inferred_habit])

    def test_word_internal_le_without_aspect_le_preserves_repeated_research_habit(self):
        text = "我平时反复了解并研究台灯的结构。"
        turns = [_user(1, text)]
        frags = self._catalog_by_turn(turns)[1]
        habit_entry = _facet_entry("习惯反复研究台灯结构", [1])
        mem = _event_memory(
            text,
            [1],
            private_ids=frags,
            facets=_empty_facets(habits=[habit_entry]),
        )
        kept, _ = self._run(turns, [mem], [[1]])
        self.assertEqual(kept, [mem])
        self.assertEqual(kept[0]["facets"]["habits"], [habit_entry])

    def test_scope_schema_multiturn_atom_projection_and_evidence_guards(self):
        text = "我昨天下午在邮局寄出了一个纸箱包裹。"
        turns = [_user(1, text)]
        frags = self._catalog_by_turn(turns)[1]
        extra_habit = _empty_facets(habits=[_facet_entry("长期习惯去邮局", [1])])

        untouched_variants = (
            _event_memory("我昨天寄出了包裹。", [1], private_ids=frags, facets=extra_habit),
            _event_memory(text, [1], private_ids=frags, facets=extra_habit, dimensions=["lifeEvents", "habits"]),
            _event_memory(text, [1], private_ids=frags, facets=extra_habit, fact_type="state"),
            _event_memory(text, [1], private_ids=frags, facets=extra_habit, polarity="negative"),
            _event_memory(text, [1], private_ids=frags, facets=extra_habit, strength="很"),
            _event_memory(text, [1], private_ids=frags, facets=extra_habit, superlative=True),
            _event_memory(text, [1], private_ids=frags, facets=extra_habit, applicability="ongoing"),
            _event_memory(
                text,
                [1],
                private_ids=frags,
                facets=extra_habit,
                valid_time={"start": "2026-12-22", "end": None, "precision": "day", "expression": "昨天"},
            ),
            _event_memory(
                text,
                [1],
                private_ids=frags,
                facets=extra_habit,
                valid_time={"start": "2026-12-20", "end": "2026-12-22", "precision": "day", "expression": "昨天"},
            ),
            _event_memory(text, [1], facets=extra_habit),
            _event_memory(
                text,
                [1],
                private_ids=frags,
                facets=_empty_facets(habits=[_facet_entry("长期习惯去邮局", [1], mode="external")]),
            ),
            _event_memory(
                text,
                [1],
                private_ids=frags,
                facets=_empty_facets(habits=[_facet_entry("长期习惯去邮局", [1, 2])]),
            ),
        )
        for mem in untouched_variants:
            with self.subTest(memory=mem):
                kept, _ = self._run(turns, [mem], [[1]])
                self.assertEqual(kept, [mem])

        # Multi-sentence turn stays untouched even with a single-fragment binding.
        multi_sent_turns = [_user(1, f"{text}今天我又买了胶带。")]
        multi_sent_frags = self._catalog_by_turn(multi_sent_turns)[1]
        multi_sent_mem = _event_memory(text, [1], private_ids=[multi_sent_frags[0]], facets=extra_habit)
        kept, _ = self._run(multi_sent_turns, [multi_sent_mem], [[1]])
        self.assertEqual(kept, [multi_sent_mem])

        # Multi-fragment binding stays untouched.
        multi_frag_mem = _event_memory(
            f"{text}今天我又买了胶带。",
            [1],
            private_ids=multi_sent_frags,
            facets=extra_habit,
        )
        kept, _ = self._run(multi_sent_turns, [multi_frag_mem], [[1]])
        self.assertEqual(kept, [multi_frag_mem])

        # Multi-turn support stays untouched.
        two_turns = [_user(1, text), _user(2, "后来我回到家。")]
        two_frags = self._catalog_by_turn(two_turns)
        multi_turn_mem = _event_memory(
            text,
            [1, 2],
            private_ids=[two_frags[1][0], two_frags[2][0]],
            facets=extra_habit,
        )
        kept, _ = self._run(two_turns, [multi_turn_mem], [[1, 2]])
        self.assertEqual(kept, [multi_turn_mem])

        # Atom-scoped run stays untouched.
        atom_mem = _event_memory(text, [1], private_ids=frags, facets=extra_habit, atom_ids=["atom-1"])
        kept, _ = self._run(
            turns,
            [atom_mem],
            [[1]],
            proof=_review(turns, [[1]], atoms=["atom-1"]),
            responsibility_atom_ids=["atom-1"],
        )
        self.assertEqual(kept, [atom_mem])

        # Projected run stays untouched.
        proj_mem = _event_memory(text, [8], private_ids=frags, facets=extra_habit)
        kept, _ = self._run(
            turns,
            [proj_mem],
            [[1]],
            source_index_by_projected_index={1: 8},
        )
        self.assertEqual(kept, [proj_mem])

        # Mismatched private vs public fragment IDs fail closed.
        mismatch_mem = _event_memory(
            text,
            [1],
            private_ids=[multi_sent_frags[0]],
            public_ids=[multi_sent_frags[1]],
            facets=extra_habit,
        )
        with self.assertRaisesRegex(LiveMemoryContractFailure, "evidenceInvalid"):
            self._run(multi_sent_turns, [mismatch_mem], [[1]])

        # Out-of-range fragment ID fails closed.
        out_of_range_mem = _event_memory(
            text,
            [1],
            private_ids=[two_frags[2][0]],
            facets=extra_habit,
        )
        with self.assertRaisesRegex(LiveMemoryContractFailure, "evidenceOutOfRange"):
            self._run(two_turns, [out_of_range_mem], [[1]])


if __name__ == "__main__":
    unittest.main()
