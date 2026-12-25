from __future__ import annotations

import copy
from hashlib import sha256
import unittest
from uuid import uuid4

from app.async_effects.owner_truth_candidate_extraction_worker import (
    ModelAssistedOwnerTruthLiveConversationExtractor,
    build_live_memory_evidence_catalog,
)
from app.domain.owner_truth.live_topics import (
    LiveThemeConflict,
    digest,
    supported_atom_catalog,
)


def _catalog_turn(index: int, text: str, *, role: str = "user") -> dict:
    return {
        "index": index,
        "role": role,
        "text": text,
        "messageId": str(uuid4()),
        "contentHash": sha256(text.encode("utf-8")).hexdigest(),
    }


def _full_turn_evidence_id(turns: list[dict], turn_index: int) -> str:
    catalog_turns = [
        {**turn, "text": str(turn.get("text") or "").strip()}
        for turn in turns
    ]
    catalog = build_live_memory_evidence_catalog(catalog_turns)
    target_text = next(t["text"] for t in catalog_turns if t["index"] == turn_index)
    target_hash = sha256(target_text.encode("utf-8")).hexdigest()
    matches = [
        str(item["evidenceId"])
        for item in catalog
        if int(item["turnIndex"]) == turn_index
        and int(item["start"]) == 0
        and int(item["end"]) == len(target_text)
        and str(item["textHash"]) == target_hash
    ]
    assert len(matches) == 1, f"expected unique full-turn evidence id, got {matches}"
    return matches[0]


def _event_memory(
    *,
    summary: str,
    turn_index: int,
    evidence_ids: list[str] | None = None,
    time_expression: str | None = None,
    place: str | None = None,
) -> dict:
    memory: dict = {
        "memoryKind": "experience",
        "factType": "event",
        "predicate": "occurred",
        "object": None,
        "summary": summary,
        "sourceTurnIndices": [turn_index],
        "qualifiers": {
            "polarity": "positive",
            "superlativeAsserted": False,
            "validTime": {
                "expression": time_expression,
                "start": None,
                "end": None,
            },
            "place": place,
            "scenario": None,
            "strengthExpression": None,
        },
        "facets": {
            "confidence": [{"value": "explicit"}],
        },
    }
    if evidence_ids is not None:
        memory["_sourceEvidenceFragmentIds"] = list(evidence_ids)
    return memory


def _resign_proof(memory: dict, *, update_content_hash: bool = False) -> dict:
    mutated = copy.deepcopy(memory)
    proof = mutated["_themeEvidenceProof"]
    if update_content_hash:
        public_fields = {k: v for k, v in mutated.items() if not k.startswith("_")}
        proof["contentHash"] = digest(public_fields)
    payload = {k: v for k, v in proof.items() if k != "proofHash"}
    proof["proofHash"] = digest(payload)
    return mutated


def _atom(atom_id: str, memory: dict, *, state: str = "active") -> dict:
    return {"atomId": atom_id, "memory": memory, "state": state}


class ThemeEvidenceProofTest(unittest.TestCase):
    def test_legacy_atom_without_proof_keeps_full_range(self) -> None:
        turn_text = "我周五去书店买了两本小说，顺便喝了热茶。"
        turns = [_catalog_turn(1, turn_text)]
        eid = _full_turn_evidence_id(turns, 1)
        memory = _event_memory(
            summary=turn_text,
            turn_index=1,
            evidence_ids=[eid],
            time_expression="周五",
            place="书店",
        )
        bound = ModelAssistedOwnerTruthLiveConversationExtractor._bind_support_proof(
            turns=turns,
            memories=[memory],
            review={"verdict": "supported"},
        )
        self.assertNotIn("_themeEvidenceProof", bound[0])

        catalog = supported_atom_catalog(atoms=[_atom("a-legacy", bound[0])], turns=turns)
        self.assertEqual(len(catalog), 1)
        ev = catalog[0]["evidence"]
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0]["start"], 0)
        self.assertEqual(ev[0]["end"], len(turn_text))
        self.assertEqual(ev[0]["text"], turn_text)
        expected_public = {k: v for k, v in bound[0].items() if not k.startswith("_")}
        self.assertEqual(catalog[0]["content"], expected_public)
        self.assertEqual(catalog[0]["contentHash"], digest(expected_public))

    def test_legacy_contractible_atom_without_marker_is_unchanged(self) -> None:
        first = "我周二在物业修好了门锁"
        turn_text = f"{first}，旧钥匙别记了。"
        turns = [_catalog_turn(1, turn_text)]
        eid = _full_turn_evidence_id(turns, 1)
        memory = _event_memory(
            summary=first,
            turn_index=1,
            evidence_ids=[eid],
            time_expression="周二",
            place="物业",
        )
        bound = ModelAssistedOwnerTruthLiveConversationExtractor._bind_support_proof(
            turns=turns,
            memories=[memory],
            review={"verdict": "supported"},
        )
        self.assertIn("_themeEvidenceProof", bound[0])
        legacy_memory = copy.deepcopy(bound[0])
        legacy_memory.pop("_themeEvidenceProof")

        catalog = supported_atom_catalog(atoms=[_atom("a-old-read", legacy_memory)], turns=turns)
        ev = catalog[0]["evidence"]
        self.assertEqual(len(ev), 1)
        self.assertEqual((ev[0]["start"], ev[0]["end"]), (0, len(turn_text)))
        self.assertEqual(ev[0]["text"], turn_text)

    def test_refusal_exclusion_narrows_only_theme_evidence(self) -> None:
        first = "我周二在物业修好了门锁"
        turn_text = f"{first}，旧钥匙别记了。"
        turns = [
            _catalog_turn(1, turn_text),
            _catalog_turn(2, "好的，我知道了。", role="assistant"),
        ]
        eid = _full_turn_evidence_id(turns, 1)
        memory = _event_memory(
            summary=first,
            turn_index=1,
            evidence_ids=[eid],
            time_expression="周二",
            place="物业",
        )
        bound = ModelAssistedOwnerTruthLiveConversationExtractor._bind_support_proof(
            turns=turns,
            memories=[memory],
            review={"verdict": "supported"},
        )
        item = bound[0]
        self.assertIn("_themeEvidenceProof", item)
        self.assertEqual(item["_themeEvidenceProof"]["schema"], "owner-truth-theme-evidence-proof-v1")

        # Full range on the memory record stays intact.
        full_ref = item["_sourceEvidenceRanges"][0]
        self.assertEqual((full_ref["start"], full_ref["end"]), (0, len(turn_text)))

        catalog = supported_atom_catalog(atoms=[_atom("a-refusal", item)], turns=turns)
        self.assertEqual(len(catalog), 1)
        entry = catalog[0]
        self.assertNotIn("_themeEvidenceProof", entry["content"])
        self.assertEqual(len(entry["evidence"]), 1)
        sub_ev = entry["evidence"][0]
        self.assertEqual((sub_ev["start"], sub_ev["end"]), (0, len(first)))
        self.assertEqual(sub_ev["text"], first)
        full_catalog_eid = digest([turns[0]["messageId"], full_ref["evidenceId"]])
        self.assertNotEqual(sub_ev["evidenceId"], full_catalog_eid)
        self.assertEqual(entry["evidenceIds"], [sub_ev["evidenceId"]])

    def test_additive_independent_clause_uses_peer_memories(self) -> None:
        first = "我周三整理好了书架"
        second = "我给绿萝浇了水"
        turn_text = f"{first}，另外{second}。"
        turns = [_catalog_turn(1, turn_text)]
        eid = _full_turn_evidence_id(turns, 1)
        mem_first = _event_memory(
            summary=first,
            turn_index=1,
            evidence_ids=[eid],
            time_expression="周三",
        )
        mem_second = _event_memory(
            summary=second,
            turn_index=1,
            evidence_ids=[eid],
        )
        bound = ModelAssistedOwnerTruthLiveConversationExtractor._bind_support_proof(
            turns=turns,
            memories=[mem_first, mem_second],
            review={"verdict": "supported"},
        )
        self.assertIn("_themeEvidenceProof", bound[0])
        self.assertNotIn("_themeEvidenceProof", bound[1])

        catalog = supported_atom_catalog(
            atoms=[_atom("a-first", bound[0]), _atom("a-second", bound[1])],
            turns=turns,
        )
        self.assertEqual(catalog[0]["evidence"][0]["text"], first)
        self.assertEqual(catalog[1]["evidence"][0]["text"], turn_text)

    def test_tampered_public_fields_or_support_hash_rejected(self) -> None:
        first = "我周四去花店买了玫瑰"
        turn_text = f"{first}，包装纸别留了。"
        turns = [_catalog_turn(1, turn_text)]
        eid = _full_turn_evidence_id(turns, 1)
        memory = _event_memory(
            summary=first,
            turn_index=1,
            evidence_ids=[eid],
            time_expression="周四",
            place="花店",
        )
        bound = ModelAssistedOwnerTruthLiveConversationExtractor._bind_support_proof(
            turns=turns,
            memories=[memory],
            review={"verdict": "supported"},
        )[0]
        self.assertIn("_themeEvidenceProof", bound)

        changed_summary = copy.deepcopy(bound)
        changed_summary["summary"] = "我周四去花店买了百合"
        with self.assertRaises(LiveThemeConflict):
            supported_atom_catalog(atoms=[_atom("a-1", changed_summary)], turns=turns)

        changed_place = copy.deepcopy(bound)
        changed_place["qualifiers"]["place"] = "超市"
        with self.assertRaises(LiveThemeConflict):
            supported_atom_catalog(atoms=[_atom("a-2", changed_place)], turns=turns)

        extra_public = copy.deepcopy(bound)
        extra_public["note"] = "injected"
        with self.assertRaises(LiveThemeConflict):
            supported_atom_catalog(atoms=[_atom("a-3", extra_public)], turns=turns)

        changed_support = copy.deepcopy(bound)
        changed_support["_supportProofHash"] = "0" * 64
        with self.assertRaises(LiveThemeConflict):
            supported_atom_catalog(atoms=[_atom("a-4", changed_support)], turns=turns)

        resigned_wrong_summary = copy.deepcopy(bound)
        resigned_wrong_summary["summary"] = turn_text
        resigned_wrong_summary = _resign_proof(resigned_wrong_summary, update_content_hash=True)
        with self.assertRaises(LiveThemeConflict):
            supported_atom_catalog(atoms=[_atom("a-5", resigned_wrong_summary)], turns=turns)

    def test_wrong_turn_and_other_turn_correction_rejected(self) -> None:
        first_1 = "我周六去泳池游了泳"
        text_1 = f"{first_1}，储物柜编号别记。"
        first_2 = "我周日去图书馆借了书"
        text_2 = f"{first_2}，座位号别记录。"
        turns = [_catalog_turn(1, text_1), _catalog_turn(2, text_2)]
        eid_1 = _full_turn_evidence_id(turns, 1)
        eid_2 = _full_turn_evidence_id(turns, 2)
        mem_1 = _event_memory(
            summary=first_1,
            turn_index=1,
            evidence_ids=[eid_1],
            time_expression="周六",
            place="泳池",
        )
        mem_2 = _event_memory(
            summary=first_2,
            turn_index=2,
            evidence_ids=[eid_2],
            time_expression="周日",
            place="图书馆",
        )
        bound_1, bound_2 = ModelAssistedOwnerTruthLiveConversationExtractor._bind_support_proof(
            turns=turns,
            memories=[mem_1, mem_2],
            review={"verdict": "supported"},
        )
        self.assertIn("_themeEvidenceProof", bound_1)
        self.assertIn("_themeEvidenceProof", bound_2)

        swapped = copy.deepcopy(bound_2)
        swapped["_themeEvidenceProof"] = copy.deepcopy(bound_1["_themeEvidenceProof"])
        with self.assertRaises(LiveThemeConflict):
            supported_atom_catalog(atoms=[_atom("a-swap", swapped)], turns=turns)

        cross_turn = copy.deepcopy(bound_1)
        sub_text_2 = first_2
        sub_hash_2 = sha256(sub_text_2.encode("utf-8")).hexdigest()
        sub_eid_2 = sha256(f"2:0:{len(sub_text_2)}:{sub_hash_2}".encode("utf-8")).hexdigest()
        cross_turn["_themeEvidenceProof"]["evidence"] = {
            "evidenceId": sub_eid_2,
            "turnIndex": 2,
            "start": 0,
            "end": len(sub_text_2),
            "textHash": sub_hash_2,
        }
        cross_turn = _resign_proof(cross_turn)
        with self.assertRaises(LiveThemeConflict):
            supported_atom_catalog(atoms=[_atom("a-cross", cross_turn)], turns=turns)

        corrected_turns = [
            _catalog_turn(1, text_1),
            _catalog_turn(2, "刚才说错了"),
        ]
        corrected_eid = _full_turn_evidence_id(corrected_turns, 1)
        corrected_mem = _event_memory(
            summary=first_1,
            turn_index=1,
            evidence_ids=[corrected_eid],
            time_expression="周六",
            place="泳池",
        )
        corrected_bound = ModelAssistedOwnerTruthLiveConversationExtractor._bind_support_proof(
            turns=corrected_turns,
            memories=[corrected_mem],
            review={"verdict": "supported"},
        )[0]
        self.assertNotIn("_themeEvidenceProof", corrected_bound)

    def test_invalid_marker_and_upstream_injection_never_accepted(self) -> None:
        first = "我周一在车间换好了滤芯"
        turn_text = f"{first}，旧包装盒别记。"
        turns = [_catalog_turn(1, turn_text)]
        eid = _full_turn_evidence_id(turns, 1)
        memory = _event_memory(
            summary=first,
            turn_index=1,
            evidence_ids=[eid],
            time_expression="周一",
            place="车间",
        )
        bound = ModelAssistedOwnerTruthLiveConversationExtractor._bind_support_proof(
            turns=turns,
            memories=[memory],
            review={"verdict": "supported"},
        )[0]
        self.assertIn("_themeEvidenceProof", bound)

        for bad_marker in (None, {}, "bad", [], False):
            bad = copy.deepcopy(bound)
            bad["_themeEvidenceProof"] = bad_marker
            with self.assertRaises(LiveThemeConflict):
                supported_atom_catalog(atoms=[_atom("a-bad", bad)], turns=turns)

        bad_schema = copy.deepcopy(bound)
        bad_schema["_themeEvidenceProof"]["schema"] = "owner-truth-theme-evidence-proof-v0"
        bad_schema = _resign_proof(bad_schema)
        with self.assertRaises(LiveThemeConflict):
            supported_atom_catalog(atoms=[_atom("a-schema", bad_schema)], turns=turns)

        extra_key = copy.deepcopy(bound)
        extra_key["_themeEvidenceProof"]["extra"] = True
        extra_key = _resign_proof(extra_key)
        with self.assertRaises(LiveThemeConflict):
            supported_atom_catalog(atoms=[_atom("a-extra", extra_key)], turns=turns)

        bad_hash = copy.deepcopy(bound)
        bad_hash["_themeEvidenceProof"]["proofHash"] = "f" * 64
        with self.assertRaises(LiveThemeConflict):
            supported_atom_catalog(atoms=[_atom("a-hash", bad_hash)], turns=turns)

        non_strict = copy.deepcopy(bound)
        non_strict["_themeEvidenceProof"]["evidence"] = copy.deepcopy(
            non_strict["_themeEvidenceProof"]["sourceEvidence"]
        )
        non_strict = _resign_proof(non_strict)
        with self.assertRaises(LiveThemeConflict):
            supported_atom_catalog(atoms=[_atom("a-full", non_strict)], turns=turns)

        shifted = copy.deepcopy(bound)
        shifted_text = turn_text[1:len(first)]
        shifted_hash = sha256(shifted_text.encode("utf-8")).hexdigest()
        shifted_eid = sha256(f"1:1:{len(first)}:{shifted_hash}".encode("utf-8")).hexdigest()
        shifted["_themeEvidenceProof"]["evidence"] = {
            "evidenceId": shifted_eid,
            "turnIndex": 1,
            "start": 1,
            "end": len(first),
            "textHash": shifted_hash,
        }
        shifted = _resign_proof(shifted)
        with self.assertRaises(LiveThemeConflict):
            supported_atom_catalog(atoms=[_atom("a-shift", shifted)], turns=turns)

        non_comma = copy.deepcopy(bound)
        short_text = "我周一在车间"
        short_hash = sha256(short_text.encode("utf-8")).hexdigest()
        short_eid = sha256(f"1:0:{len(short_text)}:{short_hash}".encode("utf-8")).hexdigest()
        non_comma["_themeEvidenceProof"]["evidence"] = {
            "evidenceId": short_eid,
            "turnIndex": 1,
            "start": 0,
            "end": len(short_text),
            "textHash": short_hash,
        }
        non_comma = _resign_proof(non_comma)
        with self.assertRaises(LiveThemeConflict):
            supported_atom_catalog(atoms=[_atom("a-boundary", non_comma)], turns=turns)

        # Upstream marker on ineligible refusal referencing first event is stripped.
        ineligible_text = f"{first}，滤芯别记。"
        ineligible_turns = [_catalog_turn(1, ineligible_text)]
        ineligible_eid = _full_turn_evidence_id(ineligible_turns, 1)
        ineligible_mem = _event_memory(
            summary=first,
            turn_index=1,
            evidence_ids=[ineligible_eid],
            time_expression="周一",
            place="车间",
        )
        fake_proof = {"schema": "fake", "proofHash": "a" * 64}
        ineligible_mem["_themeEvidenceProof"] = copy.deepcopy(fake_proof)
        ineligible_bound = ModelAssistedOwnerTruthLiveConversationExtractor._bind_support_proof(
            turns=ineligible_turns,
            memories=[ineligible_mem],
            review={"verdict": "supported"},
        )[0]
        self.assertNotIn("_themeEvidenceProof", ineligible_bound)

        # Upstream marker on eligible memory is discarded and replaced with a genuine proof.
        injected_eligible = _event_memory(
            summary=first,
            turn_index=1,
            evidence_ids=[eid],
            time_expression="周一",
            place="车间",
        )
        injected_eligible["_themeEvidenceProof"] = copy.deepcopy(fake_proof)
        recomputed = ModelAssistedOwnerTruthLiveConversationExtractor._bind_support_proof(
            turns=turns,
            memories=[injected_eligible],
            review={"verdict": "supported"},
        )[0]
        self.assertIn("_themeEvidenceProof", recomputed)
        self.assertNotEqual(recomputed["_themeEvidenceProof"], fake_proof)
        catalog = supported_atom_catalog(atoms=[_atom("a-recomputed", recomputed)], turns=turns)
        self.assertEqual(catalog[0]["evidence"][0]["text"], first)

    def test_merge_and_rebind_strip_theme_evidence_proof(self) -> None:
        first_1 = "我周五在车站取到了车票"
        text_1 = f"{first_1}，行李号别记。"
        text_2 = "我周五在车站候了车，广播声挺大。"
        turns = [_catalog_turn(1, text_1), _catalog_turn(2, text_2)]
        eid_1 = _full_turn_evidence_id(turns, 1)
        eid_2 = _full_turn_evidence_id(turns, 2)
        primary = _event_memory(
            summary=first_1,
            turn_index=1,
            evidence_ids=[eid_1],
            time_expression="周五",
            place="车站",
        )
        contributor = _event_memory(
            summary=text_2,
            turn_index=2,
            evidence_ids=[eid_2],
            time_expression="周五",
            place="车站",
        )
        bound_primary, bound_contrib = ModelAssistedOwnerTruthLiveConversationExtractor._bind_support_proof(
            turns=turns,
            memories=[primary, contributor],
            review={"verdict": "supported"},
        )
        self.assertIn("_themeEvidenceProof", bound_primary)

        merged = ModelAssistedOwnerTruthLiveConversationExtractor._merge_memory_lineage(
            bound_primary,
            bound_contrib,
        )
        self.assertNotIn("_supportProofHash", merged)
        self.assertNotIn("_themeEvidenceProof", merged)

        rebound = ModelAssistedOwnerTruthLiveConversationExtractor._rebind_owned_support_proof(
            memories=[bound_primary],
            review={"verdict": "revalidated"},
        )[0]
        self.assertNotIn("_themeEvidenceProof", rebound)
        self.assertNotEqual(rebound["_supportProofHash"], bound_primary["_supportProofHash"])
        catalog = supported_atom_catalog(atoms=[_atom("a-rebound", rebound)], turns=turns)
        self.assertEqual(catalog[0]["evidence"][0]["text"], text_1)

    def test_sharded_and_partial_sources_do_not_emit_proof(self) -> None:
        first = "我周二在阳台种好了薄荷"
        turn_text = f"{first}，花盆价钱别记。"

        # Single shard with non-zero _sourceStart.
        offset_turns = [{**_catalog_turn(1, turn_text), "_sourceStart": 5}]
        offset_eid = _full_turn_evidence_id(offset_turns, 1)
        offset_mem = _event_memory(
            summary=first,
            turn_index=1,
            evidence_ids=[offset_eid],
            time_expression="周二",
            place="阳台",
        )
        offset_bound = ModelAssistedOwnerTruthLiveConversationExtractor._bind_support_proof(
            turns=offset_turns,
            memories=[offset_mem],
            review={"verdict": "supported"},
        )[0]
        self.assertNotIn("_themeEvidenceProof", offset_bound)

        # Multi-shard user turn sharing the same turn index.
        shard_turns = [
            {**_catalog_turn(1, f"{first}，"), "_sourceStart": 0},
            {**_catalog_turn(1, "花盆价钱别记。"), "_sourceStart": len(first) + 1},
        ]
        shard_mem = _event_memory(
            summary=first,
            turn_index=1,
            time_expression="周二",
            place="阳台",
        )
        shard_bound = ModelAssistedOwnerTruthLiveConversationExtractor._bind_support_proof(
            turns=shard_turns,
            memories=[shard_mem],
            review={"verdict": "supported"},
        )[0]
        self.assertNotIn("_themeEvidenceProof", shard_bound)

        # Partial exact-expression range inside a full unsharded turn.
        full_turns = [_catalog_turn(1, turn_text)]
        partial_mem = _event_memory(
            summary=first,
            turn_index=1,
            time_expression="周二",
            place="阳台",
        )
        partial_bound = ModelAssistedOwnerTruthLiveConversationExtractor._bind_support_proof(
            turns=full_turns,
            memories=[partial_mem],
            review={"verdict": "supported"},
        )[0]
        self.assertNotIn("_themeEvidenceProof", partial_bound)

    def test_explicit_refusal_variants_narrow_and_near_misses_do_not(self) -> None:
        first = "我周四去花店买了玫瑰"
        positive_suffixes = (
            "包装纸别留了。",
            "包装纸别留。",
            "包装纸不要留了。",
            "包装纸不用留了。",
            "包装纸别保存了。",
            "包装纸别保存。",
            "包装纸不要保存了。",
            "包装纸不用保存了。",
            "包装纸不保存了。",
            "包装纸不用记了。",
        )
        for idx, suffix in enumerate(positive_suffixes):
            with self.subTest(kind="positive", suffix=suffix):
                turn_text = f"{first}，{suffix}"
                turns = [_catalog_turn(1, turn_text)]
                eid = _full_turn_evidence_id(turns, 1)
                memory = _event_memory(
                    summary=first,
                    turn_index=1,
                    evidence_ids=[eid],
                    time_expression="周四",
                    place="花店",
                )
                bound = ModelAssistedOwnerTruthLiveConversationExtractor._bind_support_proof(
                    turns=turns,
                    memories=[memory],
                    review={"verdict": "supported"},
                )[0]
                self.assertIn("_themeEvidenceProof", bound)
                catalog = supported_atom_catalog(
                    atoms=[_atom(f"a-pos-{idx}", bound)],
                    turns=turns,
                )
                self.assertEqual(catalog[0]["evidence"][0]["text"], first)

        negative_suffixes = (
            "包装纸其实别留了。",
            "包装纸可能不要留了。",
            "包装纸大概别保存了。",
            "包装纸应该别留了。",
            "包装纸没别留了。",
            "包装纸还是别留了。",
            "包装纸算了别留了。",
            "包装纸暂时别保存了。",
            "包装纸也别留了。",
            "包装纸先别留了。",
            "这个别留了。",
            "那句别保存了。",
            "全部别保存了。",
            "整句别留了。",
            "刚才的别留了。",
            "别留了。",
            "不要留了。",
            "别保存了。",
            "我不要留了。",
            "玫瑰别留了。",
            "玫瑰的包装纸别留了。",
            "花店的包装纸别留了。",
            "包装纸别留着了。",
            "包装纸不要留下。",
            "包装纸别留了吗。",
            "包装纸别留了吧。",
            "包装纸别留也行。",
            "包装纸别留给我。",
            "别留包装纸了。",
            "包装纸别留了？",
        )
        for suffix in negative_suffixes:
            with self.subTest(kind="negative", suffix=suffix):
                turn_text = f"{first}，{suffix}"
                turns = [_catalog_turn(1, turn_text)]
                eid = _full_turn_evidence_id(turns, 1)
                memory = _event_memory(
                    summary=first,
                    turn_index=1,
                    evidence_ids=[eid],
                    time_expression="周四",
                    place="花店",
                )
                bound = ModelAssistedOwnerTruthLiveConversationExtractor._bind_support_proof(
                    turns=turns,
                    memories=[memory],
                    review={"verdict": "supported"},
                )[0]
                self.assertNotIn("_themeEvidenceProof", bound)

    def test_zero_offset_shard_and_content_hash_mismatch_do_not_emit_proof(self) -> None:
        first = "我周二在阳台种好了薄荷"
        turn_text = f"{first}，花盆价钱别记。"

        # Zero-offset shard could be the first fragment of a split turn.
        for source_start in (0, None):
            with self.subTest(source_start=source_start):
                zero_turns = [{**_catalog_turn(1, turn_text), "_sourceStart": source_start}]
                zero_eid = _full_turn_evidence_id(zero_turns, 1)
                zero_mem = _event_memory(
                    summary=first,
                    turn_index=1,
                    evidence_ids=[zero_eid],
                    time_expression="周二",
                    place="阳台",
                )
                zero_bound = ModelAssistedOwnerTruthLiveConversationExtractor._bind_support_proof(
                    turns=zero_turns,
                    memories=[zero_mem],
                    review={"verdict": "supported"},
                )[0]
                self.assertNotIn("_themeEvidenceProof", zero_bound)
                self.assertEqual(len(zero_bound["_sourceEvidenceRanges"]), 1)

        # Wrong or non-matching full-text contentHash must block proof emission.
        padded_text = f"  {turn_text}  "
        stripped_hash = sha256(turn_text.encode("utf-8")).hexdigest()
        bad_hash_cases = (
            ("wrong_digest", turn_text, "0" * 64),
            ("stripped_digest", padded_text, stripped_hash),
            ("none_digest", turn_text, None),
            ("empty_digest", turn_text, ""),
        )
        for label, text_value, bad_hash in bad_hash_cases:
            with self.subTest(case=label):
                bad_turns = [{**_catalog_turn(1, text_value), "contentHash": bad_hash}]
                bad_eid = _full_turn_evidence_id(bad_turns, 1)
                bad_mem = _event_memory(
                    summary=first,
                    turn_index=1,
                    evidence_ids=[bad_eid],
                    time_expression="周二",
                    place="阳台",
                )
                bad_bound = ModelAssistedOwnerTruthLiveConversationExtractor._bind_support_proof(
                    turns=bad_turns,
                    memories=[bad_mem],
                    review={"verdict": "supported"},
                )[0]
                self.assertNotIn("_themeEvidenceProof", bad_bound)
                self.assertEqual(len(bad_bound["_sourceEvidenceRanges"]), 1)

        # Padded turn with matching full-text contentHash still emits valid proof.
        padded_ok_turns = [_catalog_turn(1, padded_text)]
        padded_ok_eid = _full_turn_evidence_id(padded_ok_turns, 1)
        padded_ok_mem = _event_memory(
            summary=first,
            turn_index=1,
            evidence_ids=[padded_ok_eid],
            time_expression="周二",
            place="阳台",
        )
        padded_ok_bound = ModelAssistedOwnerTruthLiveConversationExtractor._bind_support_proof(
            turns=padded_ok_turns,
            memories=[padded_ok_mem],
            review={"verdict": "supported"},
        )[0]
        self.assertIn("_themeEvidenceProof", padded_ok_bound)
        padded_catalog = supported_atom_catalog(
            atoms=[_atom("a-padded-ok", padded_ok_bound)],
            turns=padded_ok_turns,
        )
        self.assertEqual(padded_catalog[0]["evidence"][0]["text"], first)

        # Legacy source without contentHash key remains compatible.
        legacy_no_hash_turn = _catalog_turn(1, turn_text)
        legacy_no_hash_turn.pop("contentHash")
        legacy_turns = [legacy_no_hash_turn]
        legacy_eid = _full_turn_evidence_id(legacy_turns, 1)
        legacy_mem = _event_memory(
            summary=first,
            turn_index=1,
            evidence_ids=[legacy_eid],
            time_expression="周二",
            place="阳台",
        )
        legacy_bound = ModelAssistedOwnerTruthLiveConversationExtractor._bind_support_proof(
            turns=legacy_turns,
            memories=[legacy_mem],
            review={"verdict": "supported"},
        )[0]
        self.assertIn("_themeEvidenceProof", legacy_bound)

    def test_refusal_colloquial_jiu_particle_narrows_only_independent_detail(self) -> None:
        first = "我周五在车库补好了车胎"
        positive_suffixes = (
            "打气筒的编号就别记了。",
            "物业前台的座机号就不用记了。",
            "旧胶水价钱就别留了。",
            "维修摊的收据号就别保存了。",
        )
        for idx, suffix in enumerate(positive_suffixes):
            with self.subTest(kind="positive", suffix=suffix):
                turn_text = f"{first}，{suffix}"
                turns = [_catalog_turn(1, turn_text)]
                eid = _full_turn_evidence_id(turns, 1)
                memory = _event_memory(
                    summary=first,
                    turn_index=1,
                    evidence_ids=[eid],
                    time_expression="周五",
                    place="车库",
                )
                bound = ModelAssistedOwnerTruthLiveConversationExtractor._bind_support_proof(
                    turns=turns,
                    memories=[memory],
                    review={"verdict": "supported"},
                )[0]
                self.assertIn("_themeEvidenceProof", bound)
                catalog = supported_atom_catalog(
                    atoms=[_atom(f"a-jiu-pos-{idx}", bound)],
                    turns=turns,
                )
                self.assertEqual(catalog[0]["evidence"][0]["text"], first)

        negative_suffixes = (
            "就别记了。",
            "就就别记了。",
            "这就别记了。",
            "那就别记了。",
            "它就别记了。",
            "这个就别记了。",
            "那句就别保存了。",
            "刚才的就别留了。",
            "物业前台的就别记了。",
            "车胎就别记了。",
            "车库的编号就别记了。",
            "打气筒的编号可能就别记了。",
            "打气筒的编号全部就别记了。",
            "打气筒的编号也就别记了。",
            "打气筒的编号就就别记了。",
            "打气筒的编号先就别记了。",
            "打气筒的编号其实就别记了。",
            "打气筒的编号顺便就别留了。",
            "打气筒的编号就别留着了。",
            "打气筒的编号就别记了？",
        )
        for suffix in negative_suffixes:
            with self.subTest(kind="negative", suffix=suffix):
                turn_text = f"{first}，{suffix}"
                turns = [_catalog_turn(1, turn_text)]
                eid = _full_turn_evidence_id(turns, 1)
                memory = _event_memory(
                    summary=first,
                    turn_index=1,
                    evidence_ids=[eid],
                    time_expression="周五",
                    place="车库",
                )
                bound = ModelAssistedOwnerTruthLiveConversationExtractor._bind_support_proof(
                    turns=turns,
                    memories=[memory],
                    review={"verdict": "supported"},
                )[0]
                self.assertNotIn("_themeEvidenceProof", bound)


if __name__ == "__main__":
    unittest.main()
