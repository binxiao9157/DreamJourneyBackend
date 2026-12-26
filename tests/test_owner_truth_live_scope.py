"""Independent unittest suite for narrowly isolated event emotion/value additions."""
from copy import deepcopy
import unittest

from app.services.owner_truth_live_memory_support import (
    LIVE_MEMORY_SUPPORT_SCHEMA_VERSION,
    _isolate_unsupported_event_facets,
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


class EventFacetScopeTests(unittest.TestCase):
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

    def _exercise(self, sources, facets, *, expected_facets=None, **overrides):
        turns = [_user(index, text) for index, text in enumerate(sources)]
        indices = [turn["index"] for turn in turns]
        catalog = self._catalog_by_turn(turns)
        ids = [evidence_id for index in indices for evidence_id in catalog[index]]
        summary = overrides.pop("summary", "".join(sources))
        memory = _event_memory(summary, indices, private_ids=ids, facets=facets, **overrides)
        validated, _ = self._run(turns, [memory], [indices])
        self.assertEqual(len(validated), 1)
        self.assertEqual(validated[0]["summary"], summary)
        self.assertEqual(validated[0]["sourceTurnIndices"], indices)
        self.assertEqual(validated[0]["facets"], expected_facets if expected_facets is not None else facets)

    def test_explicit_after_event_intensity_isolated_without_removing_other_entries(self):
        unsupported = _facet_entry("取回行李箱后感到格外激动和安心。", [0])
        other = _facet_entry("安心", [0])
        facets = _empty_facets(emotions=[unsupported, other], places=[_facet_entry("车站", [0])])
        self._exercise(
            ["我今天早上在车站取回了一只行李箱。"], facets,
            expected_facets={**facets, "emotions": [other]},
        )

    def test_comparative_value_isolated_with_directional_transfer(self):
        unsupported = _facet_entry("认为认真归档比临时整理更重要。", [0])
        facets = _empty_facets(values=[unsupported])
        self._exercise(
            ["我前天把一箱文件搬进了储藏室。"], facets,
            expected_facets={**facets, "values": []},
        )

    def test_supported_affect_and_complex_sources_preserved(self):
        for source, emotion in (
            ("我昨天终于盼到了录取通知书，笑出了声。", "收到录取通知书后感到格外激动。"),
            ("我今天心满意足地取回了一只行李箱。", "取回行李箱后感到特别满足。"),
            ("我今天把一箱文件搬进了储藏室，松了口气。", "搬完文件后感到格外轻松。"),
            ("我昨天想通了一个难题。", "想通难题后感到格外欣慰。"),
            ("我今天和朋友一起取回了一只行李箱。", "取回行李箱后感到格外激动。"),
            ("我最近取回了一只行李箱。", "取回行李箱后感到格外激动。"),
        ):
            with self.subTest(source=source):
                self._exercise([source], _empty_facets(emotions=[_facet_entry(emotion, [0])]))

    def test_explicit_comparison_preserved(self):
        source = "我昨天把比新货更重要的旧物搬进了储藏室。"
        facets = _empty_facets(values=[_facet_entry("旧物比新货更重要。", [0])])
        self._exercise([source], facets)

    def test_multiple_sources_and_mixed_facets_preserved(self):
        source = "我今天早上在车站取回了一只行李箱。"
        self._exercise(
            [source, "我确实格外安心。"],
            _empty_facets(emotions=[_facet_entry("取回行李箱后感到格外安心。", [0, 1])]),
        )
        self._exercise([source], _empty_facets(
            emotions=[_facet_entry("取回行李箱后感到格外安心。", [0])],
            habits=[_facet_entry("我每周都去车站。", [0])],
        ))

    def test_habit_isolation_remains_and_repetition_is_preserved(self):
        facets = _empty_facets(habits=[_facet_entry("我每周去车站取行李。", [0])])
        self._exercise(
            ["我今天早上在车站取回了一只行李箱。"], facets,
            expected_facets={**facets, "habits": []},
        )
        self._exercise(["我每周都去车站取行李，今天又取回了一只行李箱。"], facets)

    def test_bare_event_does_not_supply_preference_or_pride(self):
        for source, key, extra in (
            ("我第一次学会了翻花绳。", "habits", "我一直偏爱翻花绳"),
            ("我重新装好了书架。", "emotions", "得意"),
            ("我借来了一顶草帽。", "values", "我一向偏爱草帽"),
            ("我首次学会了打水漂。", "habits", "我一向偏爱打水漂"),
            ("我重新拼好了模型。", "emotions", "自豪"),
            ("我借来了一把纸伞。", "values", "我一直偏爱纸伞"),
        ):
            with self.subTest(source=source):
                facets = _empty_facets(**{key: [_facet_entry(extra, [0])]})
                self._exercise([source], facets, expected_facets=_empty_facets())

    def test_bare_event_requires_unambiguous_claim_and_scope(self):
        for source, key, extra in (
            ("我重新拼好了模型后很自豪。", "emotions", "自豪"),
            ("我重新装好了书架，心里颇为得意。", "emotions", "得意"),
            ("我重新装好了我喜欢的模型。", "emotions", "自豪"),
            ("我借来了一把我一直偏爱的纸伞。", "values", "我一直偏爱纸伞"),
            ("我第一次学会了偏爱自己。", "habits", "我一直偏爱自己"),
            ("我第一次学会了翻花绳。", "habits", "我一直偏爱折纸"),
            ("我借来了一顶草帽。", "values", "我一向偏爱帽子"),
            ("我重新装好了书架。", "habits", "我经常装书架"),
            ("我又装好了书架。", "emotions", "得意"),
        ):
            with self.subTest(source=source):
                self._exercise([source], _empty_facets(**{key: [_facet_entry(extra, [0])]}))
        self._exercise(["我重新装好了书架。", "我很得意。"],
                       _empty_facets(emotions=[_facet_entry("得意", [0, 1])]))
        self._exercise(["我重新装好了书架。"],
                       _empty_facets(emotions=[_facet_entry("得意", [0])], habits=[_facet_entry("收藏", [0])]))

    def test_disabled_isolation_preserves_event(self):
        source = "我今天早上在车站取回了一只行李箱。"
        turn = _user(0, source)
        evidence = build_live_memory_evidence_catalog([turn])
        catalog = {item["evidenceId"]: item for item in evidence}
        facets = _empty_facets(emotions=[_facet_entry("取回行李箱后感到格外安心。", [0])])
        memory = _event_memory(source, [0], private_ids=list(catalog), facets=facets)
        result = _isolate_unsupported_event_facets(
            memory=memory, supporting=(0,), speech_acts={0: "assertion"}, user_texts={0: source},
            selected=[source], catalog=catalog, enabled=False,
        )
        self.assertEqual(result, memory)


if __name__ == "__main__":
    unittest.main()
