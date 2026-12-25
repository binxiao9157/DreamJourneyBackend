from __future__ import annotations

import copy
from hashlib import sha256
import json
from pathlib import Path
import unittest
from typing import Any

from app.async_effects.owner_truth_candidate_extraction_worker import (
    ModelAssistedOwnerTruthLiveConversationExtractor,
)
from app.services.owner_truth_live_memory_support import (
    build_live_memory_evidence_catalog,
)


EXAMPLES_PATH = Path(__file__).with_name("owner_truth_live_transfer_examples.json")


def _make_range(turn_index: int, source_text: str, start: int, end: int) -> dict[str, Any]:
    piece = source_text[start:end]
    text_hash = sha256(piece.encode("utf-8")).hexdigest()
    evidence_id = sha256(
        f"{turn_index}:{start}:{end}:{text_hash}".encode("utf-8")
    ).hexdigest()
    return {
        "evidenceId": evidence_id,
        "turnIndex": turn_index,
        "start": start,
        "end": end,
        "textHash": text_hash,
    }


def _expected_proof_hash(
    review: dict[str, Any], memories: list[dict[str, Any]]
) -> str:
    return sha256(
        json.dumps(
            {"review": dict(review), "memories": memories},
            ensure_ascii=False,
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()


def _make_experience(
    summary: str,
    turn_index: int,
    *,
    confidence: float = 0.9,
    polarity: str = "unknown",
    precision: str = "unknown",
    scenario: str | None = None,
    obj: Any = None,
    memory_kind: str = "experience",
    fact_type: str = "event",
    predicate: str = "occurred",
    facets_extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    facets: dict[str, Any] = {
        "time": [],
        "goals": [],
        "habits": [],
        "people": [],
        "places": [],
        "values": [],
        "emotions": [],
        "identity": [],
        "confidence": confidence,
        "personality": [],
        "reflections": [],
        "relationships": [],
    }
    if facets_extra:
        facets.update(facets_extra)
    return {
        "facets": facets,
        "object": obj,
        "summary": summary,
        "factType": fact_type,
        "predicate": predicate,
        "dimensions": ["lifeEvents"],
        "memoryKind": memory_kind,
        "qualifiers": {
            "place": None,
            "polarity": polarity,
            "scenario": scenario,
            "validTime": {
                "end": None,
                "start": None,
                "precision": precision,
                "expression": None,
            },
            "strengthExpression": None,
            "superlativeAsserted": False,
            "currentApplicability": "unknown",
        },
        "sourceTurnIndices": [turn_index],
    }


def _make_review(
    turn_indices: list[int],
    *,
    speech_act: str = "assertion",
    extra_turn_assessments: list[dict[str, Any]] | None = None,
    memory_assessments: list[dict[str, Any]] | None = None,
    omitted: list[int] | None = None,
    schema_version: str = "owner-truth-live-memory-support-v1",
) -> dict[str, Any]:
    turn_assessments = [
        {"turnIndex": idx, "speechAct": speech_act} for idx in turn_indices
    ]
    if extra_turn_assessments:
        turn_assessments.extend(extra_turn_assessments)
    if memory_assessments is None:
        memory_assessments = [
            {
                "memoryIndex": pos,
                "verdict": "supported",
                "supportingTurnIndices": [idx],
            }
            for pos, idx in enumerate(turn_indices)
        ]
    return {
        "schemaVersion": schema_version,
        "turnAssessments": turn_assessments,
        "memoryAssessments": memory_assessments,
        "omittedFactBearingTurnIndices": omitted if omitted is not None else [],
    }


def _attach_fragment_ids(
    turns: list[dict[str, Any]],
    memories: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    catalog_turns = [
        {**turn, "text": str(turn.get("text") or "").strip()}
        for turn in turns
    ]
    catalog = build_live_memory_evidence_catalog(catalog_turns)
    full_by_turn: dict[int, list[str]] = {}
    any_by_turn: dict[int, list[str]] = {}
    for item in catalog:
        turn_index = int(item["turnIndex"])
        evidence_id = str(item["evidenceId"])
        any_by_turn.setdefault(turn_index, []).append(evidence_id)
        turn_text = catalog_turns[int(item["turnOrdinal"])]["text"]
        if int(item["start"]) == 0 and int(item["end"]) == len(turn_text):
            full_by_turn.setdefault(turn_index, []).append(evidence_id)
    prepared = copy.deepcopy(memories)
    for memory in prepared:
        fragment_ids: list[str] = []
        for idx in memory["sourceTurnIndices"]:
            ids = full_by_turn.get(int(idx)) or any_by_turn.get(int(idx)) or []
            if not ids:
                raise AssertionError(f"no evidence fragment found for turn {idx}")
            fragment_ids.extend(ids)
        memory["_sourceEvidenceFragmentIds"] = fragment_ids
    return prepared


def _turns_from_source(source: str, *, include_assistant: bool = True) -> list[dict[str, Any]]:
    lines = source.split("\n")
    turns: list[dict[str, Any]] = []
    for pos, line in enumerate(lines):
        if pos > 0 and include_assistant:
            turns.append({"index": pos * 2, "role": "assistant", "text": "好的。"})
        turns.append({"index": pos * 2 + 1, "role": "user", "text": line})
    return turns


class TestTransferAmountRedactionBinding(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.examples = json.loads(EXAMPLES_PATH.read_text(encoding="utf-8"))

    def _bind(
        self,
        turns: list[dict[str, Any]],
        memories: list[dict[str, Any]],
        review: dict[str, Any],
    ) -> tuple[list[dict[str, Any]], str]:
        turns_snapshot = copy.deepcopy(turns)
        memories_snapshot = copy.deepcopy(memories)
        review_snapshot = copy.deepcopy(review)
        expected_hash = _expected_proof_hash(review, memories)
        bound = ModelAssistedOwnerTruthLiveConversationExtractor._bind_support_proof(
            turns=turns,
            memories=memories,
            review=review,
        )
        self.assertEqual(turns, turns_snapshot)
        self.assertEqual(memories, memories_snapshot)
        self.assertEqual(review, review_snapshot)
        return bound, expected_hash

    def _assert_redacted(
        self,
        bound_memory: dict[str, Any],
        *,
        turn_index: int,
        source_text: str,
        before: str,
        amount: str,
        after: str,
        proof_hash: str,
    ) -> None:
        before_start = source_text.index(before)
        before_end = before_start + len(before)
        after_start = source_text.index(after, before_end + len(amount))
        after_end = after_start + len(after)
        self.assertEqual(source_text[before_end:after_start], amount)
        expected_ranges = [
            _make_range(turn_index, source_text, before_start, before_end),
            _make_range(turn_index, source_text, after_start, after_end),
        ]
        self.assertEqual(bound_memory["_sourceEvidenceRanges"], expected_ranges)
        self.assertEqual(bound_memory["_supportProofHash"], proof_hash)
        self.assertNotIn("_themeEvidenceProof", bound_memory)
        self.assertNotIn("_sourceEvidenceFragmentIds", bound_memory)
        for item in bound_memory["_sourceEvidenceRanges"]:
            span_text = source_text[item["start"]:item["end"]]
            self.assertNotIn(amount, span_text)
            self.assertNotIn("别记", span_text)
            self.assertNotIn("不要记", span_text)

    def _assert_original_full_range(
        self,
        bound_memory: dict[str, Any],
        *,
        turn_index: int,
        source_text: str,
        proof_hash: str,
    ) -> None:
        leading = len(source_text) - len(source_text.lstrip())
        trailing = len(source_text.rstrip())
        self.assertEqual(
            bound_memory["_sourceEvidenceRanges"],
            [_make_range(turn_index, source_text, leading, trailing)],
        )
        self.assertEqual(bound_memory["_supportProofHash"], proof_hash)

    def test_examples_json_replays(self) -> None:
        ex0 = self.examples[0]
        turns0 = _turns_from_source(ex0["source"])
        mems0 = _attach_fragment_ids(turns0, ex0["normalizedAfterSupport"])
        bound0, hash0 = self._bind(turns0, mems0, ex0["review"])
        self._assert_original_full_range(
            bound0[0],
            turn_index=3,
            source_text=turns0[2]["text"],
            proof_hash=hash0,
        )
        self._assert_redacted(
            bound0[1],
            turn_index=1,
            source_text=turns0[0]["text"],
            before="我上周五给陈师傅转了",
            amount="1460元",
            after="书柜定制尾款",
            proof_hash=hash0,
        )

        # Example 1 has 3 memoryAssessments in review (an intercepted draft for turn 1)
        # while only 2 retained memories are bound.
        ex1 = self.examples[1]
        turns1 = _turns_from_source(ex1["source"])
        mems1 = _attach_fragment_ids(turns1, ex1["normalizedAfterSupport"])
        bound1, hash1 = self._bind(turns1, mems1, ex1["review"])
        self._assert_redacted(
            bound1[0],
            turn_index=1,
            source_text=turns1[0]["text"],
            before="我前天晚上给同事周明转了",
            amount="850元",
            after="合唱团服装订金",
            proof_hash=hash1,
        )
        self._assert_original_full_range(
            bound1[1],
            turn_index=3,
            source_text=turns1[2]["text"],
            proof_hash=hash1,
        )

        # Example 2 is a storage-place refusal ("存放位置别记") and in the
        # combined binder derives the subject/object/action excerpt while
        # excluding the storage location from citation.
        ex2 = self.examples[2]
        turns2 = _turns_from_source(ex2["source"])
        mems2 = _attach_fragment_ids(turns2, ex2["normalizedAfterSupport"])
        bound2, hash2 = self._bind(turns2, mems2, ex2["review"])
        ex2_source = turns2[0]["text"]
        ex2_excerpt = "我把外婆留下的银质怀表收进了"
        ex2_location = "卧室衣柜顶层的铁盒里"
        self.assertTrue(ex2_source.startswith(ex2_excerpt))
        self.assertEqual(
            ex2_source[len(ex2_excerpt):len(ex2_excerpt) + len(ex2_location)],
            ex2_location,
        )
        self.assertEqual(
            bound2[0]["_sourceEvidenceRanges"],
            [_make_range(1, ex2_source, 0, len(ex2_excerpt))],
        )
        self.assertEqual(bound2[0]["_supportProofHash"], hash2)
        self.assertNotIn("_themeEvidenceProof", bound2[0])
        self.assertNotIn("_sourceEvidenceFragmentIds", bound2[0])
        for item in bound2[0]["_sourceEvidenceRanges"]:
            span_text = ex2_source[item["start"]:item["end"]]
            self.assertNotIn("卧室衣柜顶层的铁盒", span_text)
            self.assertNotIn("别记", span_text)
        self._assert_original_full_range(
            bound2[1],
            turn_index=3,
            source_text=turns2[2]["text"],
            proof_hash=hash2,
        )

    def test_new_positive_stories_and_variants(self) -> None:
        cases = [
            (
                "我昨天下午给房东林阿姨转了2600元三月房租，但转账金额别记。",
                "我昨天下午给房东林阿姨转了一笔三月房租。",
                "我昨天下午给房东林阿姨转了",
                "2600元",
                "三月房租",
            ),
            (
                "我昨天下午给房东林阿姨转了2600元三月房租，但转账金额别记。",
                "我昨天下午给房东林阿姨转了三月房租。",
                "我昨天下午给房东林阿姨转了",
                "2600元",
                "三月房租",
            ),
            (
                "我今天上午向物业赵主管转了380.5元车位管理费，不过转账金额不要记。",
                "我今天上午向物业赵主管转了一笔车位管理费。",
                "我今天上午向物业赵主管转了",
                "380.5元",
                "车位管理费",
            ),
            (
                "我刚转给表哥周涛五百元动车票款，但转账金额先别记。",
                "我刚转给表哥周涛一笔动车票款。",
                "我刚转给表哥周涛",
                "五百元",
                "动车票款",
            ),
            (
                "上周三我给维修店吴师傅转了420元换锁芯费用，但转账金额别保存。",
                "上周三我给维修店吴师傅转了一笔换锁芯费用。",
                "上周三我给维修店吴师傅转了",
                "420元",
                "换锁芯费用",
            ),
            (
                "我给花店老板转了80元多肉盆栽款，不过转账金额别记。",
                "我给花店老板转了一笔多肉盆栽款。",
                "我给花店老板转了",
                "80元",
                "多肉盆栽款",
            ),
            (
                "我给物业李师傅转了120元单元门钥匙费，但转账金额别记。",
                "我给物业李师傅转了一笔单元门钥匙费。",
                "我给物业李师傅转了",
                "120元",
                "单元门钥匙费",
            ),
            (
                "我给陈师傅转了500元余款，但转账金额别记。",
                "我给陈师傅转了一笔余款。",
                "我给陈师傅转了",
                "500元",
                "余款",
            ),
            (
                "  我昨晚给学姐郑岚转了199.50元画展团购票款，不过转账金额别记。  ",
                "我昨晚给学姐郑岚转了一笔画展团购票款。",
                "我昨晚给学姐郑岚转了",
                "199.50元",
                "画展团购票款",
            ),
        ]
        for text, summary, before, amount, after in cases:
            with self.subTest(text=text, summary=summary):
                turns = [
                    {
                        "index": 1,
                        "role": "user",
                        "text": text,
                        "contentHash": sha256(text.encode("utf-8")).hexdigest(),
                    },
                    {"index": 2, "role": "assistant", "text": "收到。"},
                ]
                mems = _attach_fragment_ids(
                    turns, [_make_experience(summary, 1, polarity="positive")]
                )
                review = _make_review([1])
                bound, proof_hash = self._bind(turns, mems, review)
                self._assert_redacted(
                    bound[0],
                    turn_index=1,
                    source_text=text,
                    before=before,
                    amount=amount,
                    after=after,
                    proof_hash=proof_hash,
                )

    def test_negative_linguistic_cases_abstain(self) -> None:
        cases = [
            # Negation & hypothetical & non-owner & reversed direction
            ("我上周五没给陈师傅转了1460元书柜定制尾款，但转账金额别记。", "我上周五没给陈师傅转了一笔书柜定制尾款。"),
            ("如果我上周五给陈师傅转了1460元书柜定制尾款，但转账金额别记。", "如果我上周五给陈师傅转了一笔书柜定制尾款。"),
            ("我同事给陈师傅转了1460元书柜定制尾款，但转账金额别记。", "我同事给陈师傅转了一笔书柜定制尾款。"),
            ("我帮朋友给陈师傅转了1460元书柜定制尾款，但转账金额别记。", "我帮朋友给陈师傅转了一笔书柜定制尾款。"),
            ("我们给陈师傅转了1460元书柜定制尾款，但转账金额别记。", "我们给陈师傅转了一笔书柜定制尾款。"),
            ("陈师傅给我转了1460元书柜定制尾款，但转账金额别记。", "陈师傅给我转了一笔书柜定制尾款。"),
            # Retraction / correction / extra clauses
            ("我上周五给陈师傅转了1460元书柜定制尾款，不对，是1560元，但转账金额别记。", "我上周五给陈师傅转了一笔书柜定制尾款。"),
            ("我上周五给陈师傅转了1460元书柜定制尾款，后来退了，但转账金额别记。", "我上周五给陈师傅转了一笔书柜定制尾款。"),
            ("我上周五给陈师傅转了1460元书柜定制尾款，但转账金额别记，顺便记电话。", "我上周五给陈师傅转了一笔书柜定制尾款。"),
            # Multi-transfer / multi-amount / approximate amount
            ("我上周五给陈师傅又转了1460元书柜定制尾款，但转账金额别记。", "我上周五给陈师傅又转了一笔书柜定制尾款。"),
            ("我上周五给陈师傅转了1460元和200元运费，但转账金额别记。", "我上周五给陈师傅转了一笔和200元运费。"),
            ("我上周五给陈师傅转了大概1460元书柜定制尾款，但转账金额别记。", "我上周五给陈师傅转了大概一笔书柜定制尾款。"),
            ("我上周五给陈师傅转了1460元左右书柜定制尾款，但转账金额别记。", "我上周五给陈师傅转了一笔左右书柜定制尾款。"),
            ("我上周五给陈师傅转了0元测试款，但转账金额别记。", "我上周五给陈师傅转了一笔测试款。"),
            # Vague recipient / missing purpose / ambiguous or non-amount refusal
            ("我上周五给别人转了1460元书柜定制尾款，但转账金额别记。", "我上周五给别人转了一笔书柜定制尾款。"),
            ("我上周五给陈师傅和李师傅转了1460元书柜定制尾款，但转账金额别记。", "我上周五给陈师傅和李师傅转了一笔书柜定制尾款。"),
            ("我上周五给陈师傅转了1460元，但转账金额别记。", "我上周五给陈师傅转了一笔。"),
            ("我上周五给陈师傅转了1460元书柜定制尾款，但转账金额别忘了记。", "我上周五给陈师傅转了一笔书柜定制尾款。"),
            ("我上周五给陈师傅转了1460元书柜定制尾款，但转账金额别记错。", "我上周五给陈师傅转了一笔书柜定制尾款。"),
            ("我上周五给陈师傅转了1460元书柜定制尾款，但转账金额别记吧？", "我上周五给陈师傅转了一笔书柜定制尾款。"),
            ("我上周五给陈师傅转了1460元书柜定制尾款，但时间别记。", "我上周五给陈师傅转了一笔书柜定制尾款。"),
            ("我上周五给陈师傅转了1460元书柜定制尾款，但金额别记。", "我上周五给陈师傅转了一笔书柜定制尾款。"),
            # Summary mismatch / leakage
            ("我上周五给陈师傅转了1460元书柜定制尾款，但转账金额别记。", "我上周五给陈师傅转了1460元书柜定制尾款。"),
            ("我上周五给陈师傅转了1460元书柜定制尾款，但转账金额别记。", "我上周五给陈师傅转了一笔家具尾款。"),
            ("我上周五给陈师傅转了1460元书柜定制尾款，但转账金额别记。", "我上周五给陈师傅转了一笔书柜定制尾款，但转账金额别记。"),
            ("我上周五给陈师傅转了1460元书柜定制尾款，但转账金额别记。", "我上周五给陈师傅转了一笔书柜定制尾款？"),
            ("我上周五给陈师傅转了1460元的书柜定制尾款，但转账金额别记。", "我上周五给陈师傅转了一笔书柜定制尾款。"),
        ]
        for text, summary in cases:
            with self.subTest(text=text, summary=summary):
                turns = [{"index": 1, "role": "user", "text": text}]
                mems = _attach_fragment_ids(turns, [_make_experience(summary, 1)])
                review = _make_review([1])
                bound, proof_hash = self._bind(turns, mems, review)
                self._assert_original_full_range(
                    bound[0],
                    turn_index=1,
                    source_text=text,
                    proof_hash=proof_hash,
                )

    def test_structural_and_contract_guards_abstain(self) -> None:
        text = "我上周五给陈师傅转了1460元书柜定制尾款，但转账金额别记。"
        summary = "我上周五给陈师傅转了一笔书柜定制尾款。"

        # Peer retained memory citing the same turn index must abstain for both.
        turns = [{"index": 1, "role": "user", "text": text}]
        mems = _attach_fragment_ids(
            turns,
            [
                _make_experience(summary, 1),
                _make_experience("我上周五联系了陈师傅。", 1),
            ],
        )
        review = _make_review([1], memory_assessments=[
            {"memoryIndex": 0, "verdict": "supported", "supportingTurnIndices": [1]},
            {"memoryIndex": 1, "verdict": "supported", "supportingTurnIndices": [1]},
        ])
        bound, proof_hash = self._bind(turns, mems, review)
        self._assert_original_full_range(bound[0], turn_index=1, source_text=text, proof_hash=proof_hash)
        self._assert_original_full_range(bound[1], turn_index=1, source_text=text, proof_hash=proof_hash)

        # Fragmented turn (_sourceStart present) must abstain.
        frag_turns = [
            {"index": 1, "role": "user", "text": text, "_sourceStart": 0},
        ]
        frag_mems = _attach_fragment_ids(frag_turns, [_make_experience(summary, 1)])
        frag_bound, frag_hash = self._bind(frag_turns, frag_mems, _make_review([1]))
        self._assert_original_full_range(frag_bound[0], turn_index=1, source_text=text, proof_hash=frag_hash)

        # Duplicate turn index across roles must abstain.
        dup_turns = [
            {"index": 1, "role": "assistant", "text": "前文。"},
            {"index": 1, "role": "user", "text": text},
        ]
        dup_mems = _attach_fragment_ids(dup_turns, [_make_experience(summary, 1)])
        dup_bound, dup_hash = self._bind(dup_turns, dup_mems, _make_review([1]))
        self._assert_original_full_range(dup_bound[0], turn_index=1, source_text=text, proof_hash=dup_hash)

        # Mismatched contentHash must abstain.
        bad_hash_turns = [{"index": 1, "role": "user", "text": text, "contentHash": "0" * 64}]
        bad_hash_mems = _attach_fragment_ids(bad_hash_turns, [_make_experience(summary, 1)])
        bad_hash_bound, bad_hash_proof = self._bind(bad_hash_turns, bad_hash_mems, _make_review([1]))
        self._assert_original_full_range(bad_hash_bound[0], turn_index=1, source_text=text, proof_hash=bad_hash_proof)

        # Non-assertion speechAct, omitted turn, and old schemaVersion must abstain.
        for review in (
            _make_review([1], speech_act="question"),
            _make_review([1], omitted=[1]),
            _make_review([1], schema_version="legacy-v0"),
        ):
            with self.subTest(review=review):
                mems = _attach_fragment_ids(turns, [_make_experience(summary, 1)])
                bound, proof_hash = self._bind(turns, mems, review)
                self._assert_original_full_range(bound[0], turn_index=1, source_text=text, proof_hash=proof_hash)

        # Bad memory metadata / qualifiers / leaked amount in facets must abstain.
        for bad_mem in (
            _make_experience(summary, 1, polarity="negative"),
            _make_experience(summary, 1, scenario="hypothetical"),
            _make_experience(summary, 1, obj="1460元"),
            _make_experience(summary, 1, fact_type="preference"),
            _make_experience(summary, 1, predicate="prefers"),
            _make_experience(summary, 1, facets_extra={"reflections": ["金额是1460元"]}),
        ):
            with self.subTest(bad_mem=bad_mem):
                mems = _attach_fragment_ids(turns, [bad_mem])
                bound, proof_hash = self._bind(turns, mems, _make_review([1]))
                self._assert_original_full_range(bound[0], turn_index=1, source_text=text, proof_hash=proof_hash)

    def test_old_exact_fallback_contract_preserved(self) -> None:
        turns = [{"index": 1, "role": "user", "text": "我今天早上喝了一杯热豆浆。"}]
        mem = _make_experience("我今天早上喝了一杯热豆浆。", 1)
        review = _make_review([1])
        bound, proof_hash = self._bind(turns, [mem], review)
        self._assert_original_full_range(
            bound[0],
            turn_index=1,
            source_text=turns[0]["text"],
            proof_hash=proof_hash,
        )

        # Redacted paraphrase without fragment IDs must still fail contract validation.
        t2 = [{"index": 1, "role": "user", "text": "我上周五给陈师傅转了1460元书柜定制尾款，但转账金额别记。"}]
        m2 = _make_experience("我上周五给陈师傅转了一笔书柜定制尾款。", 1)
        with self.assertRaises(Exception):
            ModelAssistedOwnerTruthLiveConversationExtractor._bind_support_proof(
                turns=t2, memories=[m2], review=_make_review([1])
            )

    def test_long_input_skips_transfer_redaction_branch(self) -> None:
        long_after = "书柜定制" * 30 + "尾款"
        digits_after = "书柜定制尾款" + "1" * 100
        repeat_time = "刚刚" * 80
        skip_cases = [
            (
                f"我上周五给陈师傅转了1460元{long_after}，但转账金额别记。",
                f"我上周五给陈师傅转了一笔{long_after}。",
            ),
            (
                f"我上周五给陈师傅转了1460元{digits_after}，但转账金额别记。",
                f"我上周五给陈师傅转了一笔{digits_after}。",
            ),
            (
                f"{repeat_time}我给陈师傅转了1460元书柜定制尾款，但转账金额别记。",
                f"{repeat_time}我给陈师傅转了一笔书柜定制尾款。",
            ),
            (
                "我上周五给陈师傅转了1460元" + "书" * 65 + "，但转账金额别记。",
                "我上周五给陈师傅转了一笔" + "书" * 65 + "。",
            ),
            (
                "我昨天下午3点半在手机银行上给陈师傅转了1460元书柜定制尾款，但转账金额别记。",
                "我昨天下午3点半在手机银行上给陈师傅转了一笔书柜定制尾款。",
            ),
        ]
        for text, summary in skip_cases:
            with self.subTest(length=len(text), text=text[:40]):
                turns = [{"index": 1, "role": "user", "text": text}]
                mems = _attach_fragment_ids(turns, [_make_experience(summary, 1)])
                review = _make_review([1])
                bound, proof_hash = self._bind(turns, mems, review)
                self._assert_original_full_range(
                    bound[0],
                    turn_index=1,
                    source_text=text,
                    proof_hash=proof_hash,
                )

        # Bounded 3-component time expression within length limit still redacts.
        text_3 = "我昨天下午3点半给陈师傅转了1460元书柜定制尾款，但转账金额别记。"
        summary_3 = "我昨天下午3点半给陈师傅转了一笔书柜定制尾款。"
        turns_3 = [{"index": 1, "role": "user", "text": text_3}]
        mems_3 = _attach_fragment_ids(turns_3, [_make_experience(summary_3, 1)])
        bound_3, proof_hash_3 = self._bind(turns_3, mems_3, _make_review([1]))
        self._assert_redacted(
            bound_3[0],
            turn_index=1,
            source_text=text_3,
            before="我昨天下午3点半给陈师傅转了",
            amount="1460元",
            after="书柜定制尾款",
            proof_hash=proof_hash_3,
        )

    def test_facets_and_attached_content_protected(self) -> None:
        text = "我上周五给陈师傅转了1460元书柜定制尾款，但转账金额别记。"
        summary = "我上周五给陈师傅转了一笔书柜定制尾款。"
        turns = [{"index": 1, "role": "user", "text": text}]

        protected_memories: list[dict[str, Any]] = [
            _make_experience(summary, 1, facets_extra={"time": ["上周五"]}),
            _make_experience(summary, 1, facets_extra={"people": ["陈师傅"]}),
            _make_experience(summary, 1, facets_extra={"places": ["微信"]}),
            _make_experience(summary, 1, facets_extra={"emotions": ["放心"]}),
            _make_experience(summary, 1, facets_extra={"goals": ["付清尾款"]}),
            _make_experience(summary, 1, facets_extra={"habits": ["按时付款"]}),
            _make_experience(summary, 1, facets_extra={"values": ["守信"]}),
            _make_experience(summary, 1, facets_extra={"identity": ["客户"]}),
            _make_experience(summary, 1, facets_extra={"personality": ["细心"]}),
            _make_experience(summary, 1, facets_extra={"reflections": ["付完轻松了"]}),
            _make_experience(summary, 1, facets_extra={"relationships": ["合作师傅"]}),
            _make_experience(summary, 1, facets_extra={"customFacet": "附注"}),
            _make_experience(summary, 1, facets_extra={"time": [None]}),
            _make_experience(summary, 1, facets_extra={"time": 0}),
            _make_experience(summary, 1, facets_extra={"time": False}),
        ]

        qual_place = _make_experience(summary, 1)
        qual_place["qualifiers"]["place"] = "微信"
        protected_memories.append(qual_place)

        qual_strength = _make_experience(summary, 1)
        qual_strength["qualifiers"]["strengthExpression"] = "确实"
        protected_memories.append(qual_strength)

        qual_vt_expr = _make_experience(summary, 1)
        qual_vt_expr["qualifiers"]["validTime"]["expression"] = "上周五"
        protected_memories.append(qual_vt_expr)

        qual_vt_start = _make_experience(summary, 1)
        qual_vt_start["qualifiers"]["validTime"]["start"] = "2026-12-18"
        protected_memories.append(qual_vt_start)

        qual_vt_end = _make_experience(summary, 1)
        qual_vt_end["qualifiers"]["validTime"]["end"] = "2026-12-18"
        protected_memories.append(qual_vt_end)

        qual_vt_prec = _make_experience(summary, 1)
        qual_vt_prec["qualifiers"]["validTime"]["precision"] = "day"
        protected_memories.append(qual_vt_prec)

        qual_extra = _make_experience(summary, 1)
        qual_extra["qualifiers"]["extraQualifier"] = "附注"
        protected_memories.append(qual_extra)

        for key, value in (
            ("claim", "我转了账"),
            ("label", "转账"),
            ("subject", "我"),
            ("dimensions", ["lifeEvents", "1460"]),
            ("extraNote", "1460"),
            ("extraNote", "1460元"),
        ):
            extra_mem = _make_experience(summary, 1)
            extra_mem[key] = value
            protected_memories.append(extra_mem)

        for mem in protected_memories:
            with self.subTest(mem=mem):
                mems = _attach_fragment_ids(turns, [mem])
                bound, proof_hash = self._bind(turns, mems, _make_review([1]))
                self._assert_original_full_range(
                    bound[0],
                    turn_index=1,
                    source_text=text,
                    proof_hash=proof_hash,
                )

        # Normalized decimal amount appearing in another field must abstain.
        dec_text = "我今天上午向物业赵主管转了380.50元车位管理费，不过转账金额不要记。"
        dec_summary = "我今天上午向物业赵主管转了一笔车位管理费。"
        dec_turns = [{"index": 1, "role": "user", "text": dec_text}]
        dec_mem = _make_experience(dec_summary, 1)
        dec_mem["extraNote"] = "380.5"
        dec_bound, dec_hash = self._bind(
            dec_turns, _attach_fragment_ids(dec_turns, [dec_mem]), _make_review([1])
        )
        self._assert_original_full_range(
            dec_bound[0],
            turn_index=1,
            source_text=dec_text,
            proof_hash=dec_hash,
        )

        # Single-digit amounts must not collide with sourceTurnIndices=[1] or confidence=0.9.
        for amount in ("1元", "9元"):
            with self.subTest(amount=amount):
                small_text = f"我上周五给陈师傅转了{amount}打印资料费，但转账金额别记。"
                small_summary = "我上周五给陈师傅转了一笔打印资料费。"
                small_turns = [{"index": 1, "role": "user", "text": small_text}]
                small_mems = _attach_fragment_ids(
                    small_turns, [_make_experience(small_summary, 1, confidence=0.9)]
                )
                small_bound, small_hash = self._bind(
                    small_turns, small_mems, _make_review([1])
                )
                self._assert_redacted(
                    small_bound[0],
                    turn_index=1,
                    source_text=small_text,
                    before="我上周五给陈师傅转了",
                    amount=amount,
                    after="打印资料费",
                    proof_hash=small_hash,
                )


if __name__ == "__main__":
    unittest.main()
