import copy
import hashlib
import json
import unittest
from unittest.mock import patch

from app.async_effects.owner_truth_candidate_extraction_worker import (
    ModelAssistedOwnerTruthLiveConversationExtractor,
)
from app.core.config import Settings


def _evidence_range(turn_index: int, text: str, start: int, end: int) -> dict[str, object]:
    text_hash = hashlib.sha256(text[start:end].encode("utf-8")).hexdigest()
    evidence_id = hashlib.sha256(
        f"{turn_index}:{start}:{end}:{text_hash}".encode("utf-8")
    ).hexdigest()
    return {
        "turnIndex": turn_index,
        "start": start,
        "end": end,
        "textHash": text_hash,
        "evidenceId": evidence_id,
    }


class PrivateThemeEvidenceProofProjectionTest(unittest.TestCase):
    def test_compact_relation_memory_strips_private_proof_only_on_shallow_copy(self):
        text = "你好世界，今天有点开心，也有点紧张。"
        first = _evidence_range(0, text, 0, 4)
        second = _evidence_range(0, text, 4, 8)
        extra = {"keep": True}
        proof = {"sentinel": "__PRIVATE_PROOF_SENTINEL__", "blob": "x" * 128}
        memory = {
            "id": "mem-1",
            "summary": "合成摘要",
            "quote": text[0:4],
            "extra": extra,
            "_themeEvidenceProof": proof,
            "_sourceEvidenceRanges": [second, first],
        }
        memory_before = copy.deepcopy(memory)
        original_by_index = {0: {"turnIndex": 0, "text": text}}
        originals_before = copy.deepcopy(original_by_index)

        projected = ModelAssistedOwnerTruthLiveConversationExtractor._compact_relation_memory(
            memory,
            original_by_index,
        )

        self.assertIsNot(projected, memory)
        self.assertNotIn("_themeEvidenceProof", projected)
        self.assertEqual(memory, memory_before)
        self.assertEqual(original_by_index, originals_before)
        self.assertEqual(projected["id"], "mem-1")
        self.assertEqual(projected["summary"], "合成摘要")
        self.assertEqual(projected["quote"], text[0:4])
        self.assertIs(projected["extra"], extra)
        self.assertEqual(
            projected["_sourceEvidenceRanges"],
            [_evidence_range(0, text, 0, 8)],
        )

    def test_compact_relation_memory_handles_none_and_absent_private_proof(self):
        text = "合成原文内容。"
        base_range = _evidence_range(0, text, 0, 4)
        original_by_index = {0: {"turnIndex": 0, "text": text}}

        with_none = {
            "id": "mem-none",
            "_themeEvidenceProof": None,
            "_sourceEvidenceRanges": [base_range],
        }
        with_none_before = copy.deepcopy(with_none)
        projected_none = (
            ModelAssistedOwnerTruthLiveConversationExtractor._compact_relation_memory(
                with_none,
                original_by_index,
            )
        )
        self.assertNotIn("_themeEvidenceProof", projected_none)
        self.assertEqual(with_none, with_none_before)

        without_key = {
            "id": "mem-absent",
            "_sourceEvidenceRanges": [base_range],
        }
        projected_absent = (
            ModelAssistedOwnerTruthLiveConversationExtractor._compact_relation_memory(
                without_key,
                original_by_index,
            )
        )
        self.assertNotIn("_themeEvidenceProof", projected_absent)
        self.assertEqual(projected_absent["id"], "mem-absent")
        self.assertEqual(projected_absent["_sourceEvidenceRanges"], [base_range])

    def test_planned_support_pages_strips_private_proof_before_budget_and_preserves_inputs(self):
        extractor = ModelAssistedOwnerTruthLiveConversationExtractor(settings=Settings())
        sentinel = "__PRIVATE_PROOF_SENTINEL__"
        turns = [
            {"index": idx, "role": "user", "text": f"第{idx}轮合成完整原文，保留全部内容。"}
            for idx in range(5)
        ]
        memories = [
            {
                "id": f"mem-{idx}",
                "summary": f"合成记忆{idx}",
                "extra": {"index": idx},
                "_themeEvidenceProof": {"sentinel": sentinel, "blob": "p" * 60_000},
                "_sourceEvidenceRanges": [
                    _evidence_range(idx, turns[idx]["text"], 0, len(turns[idx]["text"]))
                ],
            }
            for idx in range(5)
        ]
        turns_before = copy.deepcopy(turns)
        memories_before = copy.deepcopy(memories)

        evidence_calls: list[list[dict[str, object]]] = []
        budget_calls: list[tuple[list[dict[str, object]], list[dict[str, object]], str]] = []
        real_owned_evidence_turns = extractor._owned_evidence_turns
        real_support_budget_payload = extractor._support_budget_payload

        def spy_owned_evidence_turns(*args, **kwargs):
            evidence_calls.append(copy.deepcopy(kwargs["memories"]))
            return real_owned_evidence_turns(*args, **kwargs)

        def spy_support_budget_payload(*args, **kwargs):
            turns_arg = copy.deepcopy(kwargs["turns"])
            memories_arg = copy.deepcopy(kwargs["memories"])
            prepared = real_support_budget_payload(*args, **kwargs)
            serialized = json.dumps(prepared, ensure_ascii=False)
            budget_calls.append((turns_arg, memories_arg, serialized))
            return prepared

        with (
            patch.object(extractor, "_owned_evidence_turns", side_effect=spy_owned_evidence_turns),
            patch.object(
                extractor,
                "_support_budget_payload",
                side_effect=spy_support_budget_payload,
            ),
        ):
            pages = extractor._planned_support_pages(
                turns=turns,
                memories=memories,
                retry_context=None,
            )

        self.assertEqual([start for start, _, _ in pages], [0, 4])
        self.assertEqual([len(page) for _, page, _ in pages], [4, 1])
        self.assertEqual(len(evidence_calls), 2)
        self.assertEqual(len(budget_calls), 2)

        for called_memories in evidence_calls:
            for item in called_memories:
                self.assertNotIn("_themeEvidenceProof", item)

        for called_turns, called_memories, serialized in budget_calls:
            self.assertNotIn("_themeEvidenceProof", serialized)
            self.assertNotIn(sentinel, serialized)
            self.assertLessEqual(len(serialized.encode("utf-8")), 55_000)
            for item in called_memories:
                self.assertNotIn("_themeEvidenceProof", item)
            for turn in called_turns:
                self.assertEqual(turn["text"], turns_before[turn["index"]]["text"])

        returned_memories = []
        for _, page, evidence_turns in pages:
            for item in page:
                self.assertNotIn("_themeEvidenceProof", item)
                returned_memories.append(item)
            for turn in evidence_turns:
                self.assertEqual(turn["text"], turns_before[turn["index"]]["text"])

        self.assertEqual(
            [item["id"] for item in returned_memories],
            [item["id"] for item in memories_before],
        )
        for item, original in zip(returned_memories, memories_before):
            self.assertEqual(item["_sourceEvidenceRanges"], original["_sourceEvidenceRanges"])
            self.assertEqual(item["summary"], original["summary"])
            self.assertEqual(item["extra"], original["extra"])

        returned_memories[0]["extra"]["mutated"] = True
        self.assertEqual(turns, turns_before)
        self.assertEqual(memories, memories_before)


if __name__ == "__main__":
    unittest.main()
