from __future__ import annotations

from copy import deepcopy
import unittest
from unittest.mock import patch

import app.domain.owner_truth.person_memory_model as person_memory_model
from app.domain.owner_truth.person_memory_model import (
    build_person_memory_model,
    build_person_memory_model_incremental,
)


def _entry(
    *,
    suffix: int,
    kind: str,
    content: dict[str, object],
    schema_version: str = "owner-truth-v2",
) -> dict[str, object]:
    return {
        "memoryId": f"00000000-0000-0000-0000-{suffix:012d}",
        "memoryVersionId": f"10000000-0000-0000-0000-{suffix:012d}",
        "memoryVersion": 1,
        "memoryKind": kind,
        "epistemicStatus": "recalled",
        "sensitivity": "standard",
        "contentSchemaVersion": schema_version,
        "contentHash": f"{suffix:064x}"[-64:],
        "content": content,
        "sourceId": f"20000000-0000-0000-0000-{suffix:012d}",
        "sourceVersion": 1,
        "evidenceRefs": [
            {
                "sourceId": f"20000000-0000-0000-0000-{suffix:012d}",
                "sourceVersion": 1,
            }
        ],
    }


def _facets(**values: list[str]) -> dict[str, object]:
    names = (
        "people",
        "time",
        "places",
        "relationships",
        "emotions",
        "values",
        "personality",
        "habits",
        "goals",
        "identity",
        "reflections",
    )
    return {
        **{
            name: [
                {"value": value, "evidenceMode": "ownerStated", "confidence": 1.0}
                for value in values.get(name, [])
            ]
            for name in names
        },
        "confidence": 1.0,
    }


class OwnerTruthPersonMemoryModelTests(unittest.TestCase):
    def test_typed_fact_scope_is_not_just_subject_and_object(self):
        def record(text, predicate, label, polarity="positive"):
            return dict(narrative=text, factType="preference" if predicate=="likes" else "knowledge",
                        predicate=predicate, object={"label":label}, claimSubjectId="self",
                        qualifiers={"polarity":polarity})
        bachelor = record("2016 年星光大学计算机专业本科毕业", "graduatedFrom", "星光大学")
        master = record("2019 年星光大学软件工程硕士毕业", "graduatedFrom", "星光大学")
        old = record("2016 年我在杭州时喜欢吃东坡肉","likes","东坡肉")
        current = record("我现在不喜欢吃东坡肉","likes","东坡肉","negative")
        birth = record("我出生于杭州","bornIn","杭州")
        other = record("我出生于南京","bornIn","南京")
        for a,b in [(bachelor,master),(old,current)]:
            for x,y in [(a,b),(b,a)]:
                self.assertFalse(person_memory_model._records_equivalent(x,y))
                self.assertFalse(person_memory_model._records_conflict(x,y))
        self.assertTrue(person_memory_model._records_conflict(birth,other))
        self.assertTrue(person_memory_model._records_conflict(other,birth))
        self.assertFalse(person_memory_model._records_conflict(birth, dict(other,claimSubjectId="father")))
        self.assertFalse(person_memory_model._records_conflict(birth, record("我出生于杭州市","bornIn","杭州市")))

    def test_correction_preserves_the_event_and_does_not_guess_an_ambiguous_year(self):
        text = "2016年我第一次喜欢吃糖葫芦。核对笔记后，实际是2018年。"
        revised, spans = person_memory_model.effective_narrative(text, 1200)
        self.assertIn("2018年我第一次喜欢吃糖葫芦", revised)
        self.assertEqual(revised, "".join(text[a:b] for a, b in spans))
        ambiguous, _ = person_memory_model.effective_narrative("2013年我搬家。" + text, 1200)
        self.assertIn("核对", ambiguous)
        self.assertNotIn("2016", ambiguous)

    def test_latest_explicit_year_correction_supersedes_intermediate_corrections(self):
        text = "我2016年毕业。我2015年搬家。更正毕业时间为2017年。实际毕业时间是2018年。"
        for source, expected in [(text, "2018"), (text + "核对后毕业时间实际是2016年。", "2016")]:
            revised, spans = person_memory_model.effective_narrative(source, 1200)
            self.assertEqual(revised, "".join(source[a:b] for a, b in spans))
            self.assertIn(expected + "年毕业", revised)
            self.assertIn("2015年搬家", revised)
            self.assertNotIn("2017", revised)
            self.assertNotIn("2016" if expected == "2018" else "2018", revised)

    def test_final_year_correction_is_applied_before_display_budget(self):
        for size in (1199,1200,1201,1268,1288):
            head = "我2016年毕业。我2015年搬家。"
            tail = "。最后核对笔记，实际毕业时间是2018年。"
            full = head + "填"*(size-len(head+tail)) + tail
            entry = _entry(suffix=1,kind="experience",content={"summary":full})
            model = build_person_memory_model([entry])
            group = model["semanticConsolidation"]["groups"][0]
            for value in (group["narrative"],str(model["biographyProjection"])):
                self.assertIn("2018", value)
                self.assertNotIn("2016", value)
                self.assertIn("2015", value)
            self.assertIn("2016",entry["content"]["summary"])

    def test_legacy_formal_memories_become_multi_facet_versioned_projections(self) -> None:
        entries = [
            _entry(
                suffix=1,
                kind="experience",
                content={
                    "summary": "小时候我常和外祖父在老院子里听雨",
                    "facets": _facets(
                        people=["外祖父"],
                        places=["老院子"],
                        relationships=["祖孙"],
                        emotions=["安心"],
                        values=["重视家人"],
                    ),
                },
            ),
            _entry(
                suffix=2,
                kind="knowledge",
                content={
                    "claim": "遇到复杂事情时，我会先拆分再逐项核对",
                    "facets": _facets(values=["重视家人"], habits=["逐项核对"]),
                },
            ),
        ]

        model = build_person_memory_model(entries)

        self.assertEqual(model["state"], "ready")
        self.assertEqual(model["memoryCount"], 2)
        formal = model["formalMemories"]
        self.assertEqual(formal[0]["primaryKind"], "lifeEvent")
        self.assertEqual(
            set(formal[0]["facets"]),
            {"lifeEvent", "emotion", "relationship", "value"},
        )
        self.assertEqual(formal[1]["primaryKind"], "knowledge")
        self.assertIn("habit", formal[1]["facets"])
        self.assertEqual(len(model["relationshipProjection"]["relations"]), 2)
        self.assertEqual(model["biographyProjection"]["supportingMemoryCount"], 2)
        evidence = [
            citation
            for section in model["biographyProjection"]["sections"]
            for citation in section["evidence"]
        ]
        self.assertEqual(
            {item["memoryVersionId"] for item in evidence},
            {entry["memoryVersionId"] for entry in entries},
        )
        mental_models = model["cognitiveProjection"]["mentalModels"]
        self.assertEqual(len(mental_models), 1)
        self.assertEqual(mental_models[0]["epistemicStatus"], "inferred")
        self.assertEqual(len(mental_models[0]["evidence"]), 2)

    def test_replacing_current_version_refreshes_the_whole_document(self) -> None:
        original = _entry(
            suffix=3,
            kind="experience",
            content={"summary": "我第一次独自去上海工作", "facets": _facets()},
        )
        first = build_person_memory_model([original])
        corrected = deepcopy(original)
        corrected["memoryVersionId"] = "10000000-0000-0000-0000-000000000103"
        corrected["memoryVersion"] = 2
        corrected["contentHash"] = "f" * 64
        corrected["content"] = {
            "summary": "我第一次独自去杭州工作",
            "facets": _facets(places=["杭州"]),
        }

        second = build_person_memory_model([corrected])

        self.assertNotEqual(first["sourceFingerprint"], second["sourceFingerprint"])
        self.assertNotEqual(first["modelVersion"], second["modelVersion"])
        self.assertNotEqual(
            first["biographyProjection"]["documentVersion"],
            second["biographyProjection"]["documentVersion"],
        )
        document_text = " ".join(
            block["text"]
            for section in second["biographyProjection"]["sections"]
            for block in section["blocks"]
        )
        self.assertIn("杭州", document_text)
        self.assertNotIn("上海", document_text)
        self.assertEqual(
            second["formalMemories"][0]["memoryVersionId"],
            corrected["memoryVersionId"],
        )

    def test_empty_model_is_stable_and_value_free(self) -> None:
        first = build_person_memory_model([])
        second = build_person_memory_model([])

        self.assertEqual(first, second)
        self.assertEqual(first["state"], "empty")
        self.assertEqual(first["memoryCount"], 0)
        self.assertEqual(first["biographyProjection"]["sections"], [])
        self.assertEqual(first["relationshipProjection"]["relations"], [])

    def test_equivalent_atomic_memories_become_one_semantic_group_with_all_evidence(self) -> None:
        entries = [
            _entry(
                suffix=10,
                kind="experience",
                content={
                    "summary": "我在北京大学完成了本科阶段学习",
                    "facets": _facets(places=["北京大学"], identity=["本科生"]),
                },
            ),
            _entry(
                suffix=11,
                kind="experience",
                content={
                    "summary": "我在北京大学完成了本科阶段学习",
                    "facets": _facets(places=["北京大学"], identity=["毕业生"]),
                },
            ),
        ]

        model = build_person_memory_model(entries)

        consolidation = model["semanticConsolidation"]
        self.assertEqual(consolidation["sourceMemoryCount"], 2)
        self.assertEqual(consolidation["groupCount"], 1)
        self.assertEqual(consolidation["mergedGroupCount"], 1)
        group = consolidation["groups"][0]
        self.assertEqual(group["status"], "merged")
        self.assertEqual(group["supportingMemoryCount"], 2)
        self.assertEqual(len(group["evidence"]), 2)
        self.assertEqual(len(model["cognitiveProjection"]["experiences"]), 1)
        self.assertEqual(model["biographyProjection"]["supportingMemoryCount"], 2)

    def test_unknown_subjects_merge_only_when_their_fact_text_is_exactly_equal(self) -> None:
        identical = _entry(
            suffix=12,
            kind="experience",
            content={"summary": "我在北京大学完成了本科阶段学习"},
        )
        duplicate = _entry(
            suffix=13,
            kind="experience",
            content={"summary": "我在北京大学完成了本科阶段学习"},
        )
        similar_but_not_identical = _entry(
            suffix=14,
            kind="experience",
            content={"summary": "我在北京大学完成了研究生阶段学习"},
        )

        model = build_person_memory_model([identical, duplicate, similar_but_not_identical])

        groups = model["semanticConsolidation"]["groups"]
        self.assertEqual(len(groups), 2)
        self.assertEqual(
            sorted(item["supportingMemoryCount"] for item in groups),
            [1, 2],
        )

    def test_explicit_single_value_conflict_is_quarantined_from_cognitive_projection(self) -> None:
        entries = [
            _entry(
                suffix=20,
                kind="knowledge",
                content={
                    "claim": "我现在在甲公司工作",
                    "facets": _facets(identity=["甲公司员工"]),
                },
            ),
            _entry(
                suffix=21,
                kind="knowledge",
                content={
                    "claim": "我现在在乙公司工作",
                    "facets": _facets(identity=["乙公司员工"]),
                },
            ),
        ]

        model = build_person_memory_model(entries)

        consolidation = model["semanticConsolidation"]
        self.assertEqual(consolidation["conflictGroupCount"], 1)
        self.assertEqual(model["unresolvedConflictCount"], 1)
        group = consolidation["groups"][0]
        self.assertEqual(group["status"], "conflict")
        self.assertEqual(len(group["evidence"]), 2)
        self.assertEqual(model["cognitiveProjection"]["facts"], [])

    def test_non_overlapping_explicit_time_keeps_changed_preference_records_separate(self) -> None:
        entries = [
            _entry(
                suffix=30,
                kind="experience",
                content={
                    "event": "2016年到2018年在杭州时，我喜欢东坡肉。",
                    "time": {"start": "2016", "end": "2018", "precision": "year"},
                    "facets": _facets(),
                },
            ),
            _entry(
                suffix=31,
                kind="experience",
                content={
                    "event": "2026年起，我不喜欢东坡肉。",
                    "time": {"start": "2026", "end": None, "precision": "year"},
                    "facets": _facets(),
                },
            ),
        ]

        model = build_person_memory_model(entries)

        self.assertEqual(model["semanticConsolidation"]["conflictGroupCount"], 0)
        self.assertEqual(model["semanticConsolidation"]["groupCount"], 2)
        self.assertEqual(model["unresolvedConflictCount"], 0)

    def test_incremental_rebuild_only_invokes_changed_dimension_narrative(self) -> None:
        """A new knowledge fact must not recompute an unrelated life-event block."""

        life_event = _entry(
            suffix=40,
            kind="experience",
            content={
                "summary": "大学毕业后，我来到上海工作。",
                "facets": _facets(time=["2016年"]),
            },
        )
        first = build_person_memory_model([life_event])
        knowledge = _entry(
            suffix=41,
            kind="knowledge",
            content={
                "claim": "我做项目时习惯先把风险逐项核对。",
                "facets": _facets(),
            },
        )

        with patch.object(
            person_memory_model,
            "_dimension_narrative",
            wraps=person_memory_model._dimension_narrative,
        ) as narrative:
            incremental = build_person_memory_model_incremental(
                previous_model=first,
                entries=[life_event, knowledge],
            )

        self.assertEqual(
            [call.kwargs["facet"] for call in narrative.call_args_list],
            ["knowledge"],
        )
        derivation = incremental["incrementalDerivation"]
        self.assertEqual(derivation["rebuiltDimensions"], ["knowledge"])
        self.assertEqual(derivation["reusedDimensionCount"], 9)
        self.assertNotIn("lifeEvent", derivation["rebuiltDimensions"])


class SemanticCandidateTests(unittest.TestCase):
    def test_index_keeps_every_pair_accepted_by_exhaustive_predicate(self):
        model = person_memory_model
        # Cover containment with few distinct bigrams, overlap without
        # containment, missing subjects and typed identity across disjoint text.
        records = []
        for subject in (None, "person-A", "person-B"):
            for text in (
                "", "甲", "丙丁", "甲" * 24, "乙丙丁戊己庚辛壬" + "甲" * 24,
                "甲乙丙丁戊己庚辛壬癸子丑寅卯辰巳午未申酉戌亥",
                "甲乙丙丁戊己庚辛壬癸子丑寅卯辰巳午未申酉戌子",
                "ＡＢＣ", "abc", "我喜欢散步", "我不喜欢散步",
            ):
                for value in (None, "a", "b"):
                    records.append(dict(
                        narrative=text, primaryKind="lifeEvent",
                        sensitivity="standard", perspectiveType="firstPerson",
                        claimSubjectId=subject, semanticSlot="fact", semanticValue=value,
                        facetEvidence={"places": [{"value": "old-city"}]},
                    ))
        assertions = [model._semantic_assertion(r) for r in records]
        pairs = {tuple(sorted(pair)) for pair in model._equivalence_candidates(records, assertions)}
        accepted = {
            (i, j) for i, left in enumerate(records)
            for j in range(i + 1, len(records))
            if model._records_equivalent(left, records[j])
        }
        self.assertTrue(accepted)
        self.assertEqual(accepted - pairs, set())

    def test_unrelated_claims_do_not_run_quadratic_predicate_checks(self):
        model = person_memory_model
        records = [dict(
            narrative="", primaryKind="lifeEvent", sensitivity="standard",
            perspectiveType="firstPerson", claimSubjectId="owner",
            semanticSlot="fact", semanticValue=str(i),
        ) for i in range(300)]
        assertions = [model._semantic_assertion(r) for r in records]
        self.assertEqual(list(model._equivalence_candidates(records, assertions)), [])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
