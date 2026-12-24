from __future__ import annotations

from hashlib import sha256
import json
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from app.domain.owner_truth.candidate_decisions import (
    CandidateReviewAction,
    OwnerTruthCandidateReviewCommand,
    OwnerTruthCandidateSnapshot,
)
from app.domain.owner_truth.contracts import (
    CandidateDecision,
    EpistemicStatus,
    MemoryKind,
    PerspectiveType,
    SensitivityLevel,
)
from app.domain.owner_truth.ontology import OWNER_TRUTH_SCHEMA_VERSION_V2
from app.domain.owner_truth.source_commands import OwnerTruthCommandContext
from app.services.in_memory_store import InMemoryStore
from app.services.owner_truth_candidate_review import OwnerTruthCandidateReviewService
from app.services.owner_truth_person_memory_profile import (
    PERSON_LIFE_STORY_SCHEMA_VERSION,
    PERSON_MEMORY_PROFILE_SCHEMA_VERSION,
    OwnerTruthPersonMemoryProfileError,
    OwnerTruthPersonMemoryProfileService,
    _OwnerTruthPersonMemoryProfileCache,
)


def _digest(value: object) -> str:
    return sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _facets(**values: list[str]) -> dict[str, object]:
    names = (
        "people",
        "time",
        "places",
        "relationships",
        "emotions",
        "values",
        "personality",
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


class OwnerTruthPersonMemoryProfileTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = InMemoryStore()
        self.context = OwnerTruthCommandContext(
            vault_id="vault-person-memory-profile",
            owner_subject_id="owner-person-memory-profile",
            actor_subject_id="owner-person-memory-profile",
        )
        self.review = OwnerTruthCandidateReviewService(self.store)
        self.service = OwnerTruthPersonMemoryProfileService(self.store)

    def _activate(
        self,
        *,
        kind: MemoryKind,
        content: dict[str, object],
        created_at: str,
    ) -> str:
        source_id = str(uuid4())
        candidate_id = str(uuid4())
        candidate = OwnerTruthCandidateSnapshot(
            candidate_id=candidate_id,
            vault_id=self.context.vault_id,
            owner_subject_id=self.context.owner_subject_id,
            source_id=source_id,
            memory_kind=kind,
            perspective_type=PerspectiveType.FIRST_PERSON,
            epistemic_status=EpistemicStatus.RECALLED,
            sensitivity=SensitivityLevel.STANDARD,
            decision=CandidateDecision.PENDING,
            policy_version=self.context.policy_version,
            authority_epoch=0,
            row_version=1,
            content_hash=_digest(content),
            content_schema_version=OWNER_TRUTH_SCHEMA_VERSION_V2,
            payload={
                "schemaVersion": "owner-truth-candidate-v1",
                "candidateKind": kind.value,
                "content": content,
                "contentSchemaVersion": OWNER_TRUTH_SCHEMA_VERSION_V2,
                "evidenceRefs": [{"sourceId": source_id, "sourceVersion": 1}],
            },
        )
        self.store.owner_truth_candidate_review_repository().seed(
            candidate,
            created_at=created_at,
        )
        result = self.review.decide_and_activate(
            command=OwnerTruthCandidateReviewCommand(
                command_id=f"activate-{candidate_id}",
                candidate_id=candidate_id,
                expected_candidate_version=1,
                action=CandidateReviewAction.ACCEPT,
                corrected_value=None,
                corrected_value_schema_version=OWNER_TRUTH_SCHEMA_VERSION_V2,
                reason_code="ownerReviewed",
            ),
            context=self.context,
        )
        return str(result.memory_activation.memory_id)

    def test_profile_aggregates_current_memories_into_dimension_narratives(self) -> None:
        first_experience_id = self._activate(
            kind=MemoryKind.EXPERIENCE,
            content={
                "summary": "小时候常在老院子里听外祖父讲故事",
                "facets": _facets(
                    people=["外祖父"],
                    places=["老院子"],
                    relationships=["祖孙"],
                    values=["重视家人"],
                    personality=["耐心"],
                ),
            },
            created_at="2026-08-18T10:00:00+00:00",
        )
        second_experience_id = self._activate(
            kind=MemoryKind.EXPERIENCE,
            content={
                "summary": "第一次独自去外地工作让我学会承担责任",
                "facets": _facets(values=["责任"], personality=["独立"]),
            },
            created_at="2026-08-19T10:00:00+00:00",
        )
        knowledge_id = self._activate(
            kind=MemoryKind.KNOWLEDGE,
            content={
                "claim": "遇到复杂工作时先拆分问题再逐项验证",
                "facets": _facets(values=["务实"]),
            },
            created_at="2026-08-20T10:00:00+00:00",
        )
        emotion_id = self._activate(
            kind=MemoryKind.EMOTION,
            content={
                "label": "想起外祖父时会感到怀念和温暖",
                "facets": _facets(people=["外祖父"], emotions=["怀念", "温暖"]),
            },
            created_at="2026-08-21T10:00:00+00:00",
        )

        profile = self.service.read(context=self.context)
        contract = profile.public_contract()
        self.assertEqual(contract["schemaVersion"], PERSON_MEMORY_PROFILE_SCHEMA_VERSION)
        self.assertEqual(contract["state"], "ready")
        self.assertEqual(contract["memoryCount"], 4)
        self.assertIsInstance(contract["updatedAt"], str)
        self.assertEqual(contract["lifeRecord"]["format"], "plainText")
        self.assertEqual(contract["lifeRecord"]["state"], "ready")
        self.assertEqual(contract["lifeRecord"]["title"], "我的人生记录")
        self.assertEqual(
            contract["lifeRecord"]["text"],
            "\n\n".join(contract["lifeRecord"]["paragraphs"]),
        )
        self.assertNotIn("#", contract["lifeRecord"]["text"])
        life_record_evidence = contract["lifeRecord"]["paragraphEvidence"]
        self.assertEqual(
            len(life_record_evidence),
            contract["lifeRecord"]["paragraphCount"],
        )
        self.assertEqual(
            [item["paragraphIndex"] for item in life_record_evidence],
            list(range(contract["lifeRecord"]["paragraphCount"])),
        )
        for item in life_record_evidence:
            self.assertEqual(
                item["supportingMemoryCount"],
                len(item["supportingMemoryIds"]),
            )
            self.assertEqual(
                item["supportingMemoryCount"],
                len(item["supportingMemoryVersionIds"]),
            )
            self.assertTrue(item["supportingMemoryIds"])
        life_story = contract["lifeStory"]
        self.assertEqual(life_story["schemaVersion"], PERSON_LIFE_STORY_SCHEMA_VERSION)
        self.assertEqual(life_story["format"], "plainText")
        self.assertEqual(life_story["state"], "ready")
        self.assertEqual(life_story["title"], "我的人生记录")
        self.assertIn("持续整理", life_story["overview"])
        self.assertEqual(
            [chapter["title"] for chapter in life_story["chapters"]],
            ["根脉与重要的人", "求学、工作与成长"],
        )
        chapter_memory_ids = [
            memory_id
            for chapter in life_story["chapters"]
            for memory_id in chapter["supportingMemoryIds"]
        ]
        self.assertEqual(
            set(chapter_memory_ids),
            {first_experience_id, second_experience_id, knowledge_id, emotion_id},
        )
        self.assertEqual(len(chapter_memory_ids), len(set(chapter_memory_ids)))
        for chapter in life_story["chapters"]:
            self.assertEqual(
                len(chapter["supportingMemoryIds"]),
                len(chapter["supportingMemoryVersionIds"]),
            )
            self.assertEqual(
                chapter["text"],
                "\n\n".join(chapter["paragraphs"]),
            )
            self.assertEqual(
                [item["paragraphIndex"] for item in chapter["paragraphEvidence"]],
                list(range(chapter["paragraphCount"])),
            )
            self.assertTrue(
                all(item["supportingMemoryIds"] for item in chapter["paragraphEvidence"])
            )
        self.assertEqual(
            [item["dimension"] for item in contract["dimensions"]],
            [
                "lifeEvent",
                "knowledge",
                "emotion",
                "relationship",
                "personality",
                "value",
                "habit",
                "goal",
                "identity",
                "reflection",
            ],
        )

        dimensions = {item["dimension"]: item for item in contract["dimensions"]}
        experience = dimensions["lifeEvent"]
        self.assertEqual(experience["status"], "ready")
        self.assertEqual(
            set(experience["supportingMemoryIds"]),
            {first_experience_id, second_experience_id},
        )
        self.assertIn("小时候常在老院子里听外祖父讲故事", experience["narrative"])
        self.assertIn("第一次独自去外地工作", experience["narrative"])
        self.assertIn("老院子", experience["narrative"])

        self.assertEqual(
            dimensions["knowledge"]["supportingMemoryIds"],
            [knowledge_id],
        )
        self.assertEqual(
            set(dimensions["emotion"]["supportingMemoryIds"]),
            {emotion_id},
        )
        self.assertIn("怀念", dimensions["emotion"]["narrative"])
        self.assertIn("外祖父", dimensions["relationship"]["narrative"])
        self.assertIn("耐心", dimensions["personality"]["narrative"])
        self.assertIn("重视家人", dimensions["value"]["narrative"])
        self.assertEqual(contract["memoryModel"]["memoryCount"], 4)
        self.assertEqual(contract["memoryModel"]["modelVersion"], contract["profileVersion"])

        replay = self.service.read(context=self.context)
        self.assertEqual(replay.profile_version, profile.profile_version)

    def test_unpopulated_dimensions_are_explicitly_empty(self) -> None:
        memory_id = self._activate(
            kind=MemoryKind.KNOWLEDGE,
            content={
                "claim": "做决定前要先核对事实",
                "facets": _facets(),
            },
            created_at="2026-08-20T10:00:00+00:00",
        )

        contract = self.service.read(context=self.context).public_contract()
        self.assertEqual(contract["lifeRecord"]["state"], "ready")
        self.assertEqual(contract["lifeRecord"]["paragraphCount"], 2)
        self.assertIn("核对事实", contract["lifeRecord"]["text"])
        self.assertEqual(contract["lifeStory"]["chapterCount"], 1)
        self.assertEqual(contract["lifeStory"]["chapters"][0]["title"], "经验、知识与理解")
        self.assertEqual(
            contract["lifeStory"]["chapters"][0]["supportingMemoryIds"],
            [memory_id],
        )
        dimensions = {item["dimension"]: item for item in contract["dimensions"]}
        self.assertEqual(
            dimensions["knowledge"]["supportingMemoryIds"],
            [memory_id],
        )
        self.assertEqual(dimensions["lifeEvent"]["status"], "empty")
        self.assertIsNone(dimensions["lifeEvent"]["narrative"])
        self.assertEqual(dimensions["lifeEvent"]["supportingMemoryIds"], [])

    def test_profile_reuses_unchanged_dimensions_and_exposes_incremental_state(self) -> None:
        self._activate(
            kind=MemoryKind.EXPERIENCE,
            content={"summary": "大学毕业后，我来到上海工作。", "facets": _facets(time=["2016年"])},
            created_at="2026-08-20T10:00:00+00:00",
        )
        first = self.service.read(context=self.context)
        unchanged = self.service.read(context=self.context)

        self.assertEqual(first.public_contract()["rebuildMode"], "full")
        self.assertEqual(unchanged.public_contract()["rebuildMode"], "unchanged")
        self.assertEqual(unchanged.public_contract()["affectedDimensions"], [])
        self.assertIs(first.dimensions[0], unchanged.dimensions[0])

        self._activate(
            kind=MemoryKind.KNOWLEDGE,
            content={"claim": "我在项目管理上习惯先核对风险。", "facets": _facets()},
            created_at="2026-08-21T10:00:00+00:00",
        )
        with patch(
            "app.services.owner_truth_person_memory_profile.build_person_memory_model"
        ) as full_rebuild:
            incremental = self.service.read(context=self.context)
        full_rebuild.assert_not_called()
        contract = incremental.public_contract()
        self.assertEqual(contract["rebuildMode"], "incremental")
        self.assertEqual(contract["derivationState"], "ready")
        self.assertIn("knowledge", contract["affectedDimensions"])
        self.assertNotIn("lifeEvent", contract["affectedDimensions"])
        self.assertEqual(contract["sourceFingerprint"], incremental.source_fingerprint)

    def test_profile_returns_current_facts_when_incremental_derivation_fails(self) -> None:
        self._activate(
            kind=MemoryKind.EXPERIENCE,
            content={"summary": "我在学校读书时参加过辩论队。", "facets": _facets()},
            created_at="2026-08-20T10:00:00+00:00",
        )
        ready = self.service.read(context=self.context)
        self._activate(
            kind=MemoryKind.KNOWLEDGE,
            content={"claim": "我做事时会先记录事实。", "facets": _facets()},
            created_at="2026-08-21T10:00:00+00:00",
        )
        with patch(
            "app.services.owner_truth_person_memory_profile.build_person_memory_model_incremental",
            side_effect=OwnerTruthPersonMemoryProfileError("synthetic derivation failure"),
        ):
            stale = self.service.read(context=self.context)
        contract = stale.public_contract()
        self.assertEqual(contract["state"], "stale")
        self.assertEqual(contract["derivationState"], "stale")
        self.assertEqual(contract["staleReason"], "derivationFailed")
        self.assertIs(contract["contentCurrent"], True)
        self.assertEqual(self.service.read(context=self.context).derivation_state, "ready")
        self.assertNotEqual(contract["profileVersion"], ready.profile_version)
        self.assertEqual(contract["memoryCount"], 2)
        self.assertIn("先记录事实", contract["lifeRecord"]["text"])

    def test_paragraph_evidence_uses_each_biography_block_not_the_whole_chapter(self) -> None:
        for index in range(4):
            self._activate(
                kind=MemoryKind.EXPERIENCE,
                content={
                    "summary": f"大学毕业后的第{index + 1}段求学与工作经历。",
                    "facets": _facets(time=[f"201{index}年"]),
                },
                created_at=f"2026-08-{20 + index:02d}T10:00:00+00:00",
            )
        profile = self.service.read(context=self.context)
        chapter = next(
            item for item in profile.life_story.chapters if item.title == "求学、工作与成长"
        )
        self.assertGreaterEqual(len(chapter.paragraph_evidence), 2)
        first, second = chapter.paragraph_evidence[:2]
        self.assertLess(len(first.supporting_memory_ids), len(chapter.supporting_memory_ids))
        self.assertLess(len(second.supporting_memory_ids), len(chapter.supporting_memory_ids))
        self.assertNotEqual(first.supporting_memory_ids, second.supporting_memory_ids)

    def test_outdated_builder_cannot_overwrite_newer_profile(self):
        from app.services.owner_truth_person_memory_profile import build_person_memory_model
        self._activate(kind=MemoryKind.EXPERIENCE, content={"summary":"以前的故事。","facets":_facets()},
                       created_at="2026-08-20T10:00:00+00:00")
        newer = []
        def delayed(*args, **kwargs):
            if not newer:
                newer.append(True)
                self._activate(kind=MemoryKind.KNOWLEDGE, content={"claim":"修订后的故事。","facets":_facets()},
                               created_at="2026-08-21T10:00:00+00:00")
                newer.append(self.service.read(context=self.context))
            return build_person_memory_model(*args, **kwargs)
        with patch("app.services.owner_truth_person_memory_profile.build_person_memory_model", side_effect=delayed):
            result = self.service.read(context=self.context)
        self.assertEqual(result.profile_version, newer[-1].profile_version)
        self.assertEqual(self.service.read(context=self.context).rebuild_mode, "unchanged")

    def test_change_during_cache_publication_forces_a_current_read(self):
        cache = self.service._cache
        put = cache.put

        def publish(**kwargs):
            if kwargs["entry"].profile.memory_count == 0:
                self._activate(kind=MemoryKind.EXPERIENCE,
                               content={"summary": "刚刚核实的新经历。", "facets": _facets()},
                               created_at="2026-08-21T10:00:00+00:00")
            put(**kwargs)

        with patch.object(cache, "put", side_effect=publish):
            result = self.service.read(context=self.context)
        self.assertEqual(result.memory_count, 1)
        self.assertEqual(self.service.read(context=self.context).rebuild_mode, "unchanged")

    def test_cache_obeys_capacity_bytes_and_idle_expiry(self):
        other = OwnerTruthCommandContext(vault_id="other", owner_subject_id="other", actor_subject_id="other")
        cache = self.service._cache = _OwnerTruthPersonMemoryProfileCache(capacity=1, ttl=0.2)
        first = self.service.read(context=self.context)
        self.service.read(context=other)
        self.assertEqual(len(cache._entries), 1)
        self.assertGreater(cache.evictions, 0)
        rebuilt = self.service.read(context=self.context)
        self.assertEqual(rebuilt.profile_version, first.profile_version)
        self.assertEqual(rebuilt.rebuild_mode, "full")
        deadline = time.monotonic() + 2
        while cache.size and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(cache.size, 0)
        self.assertFalse(cache._entries)
        self.service._cache = _OwnerTruthPersonMemoryProfileCache(byte_limit=1)
        self.assertEqual(self.service.read(context=self.context).profile_version, first.profile_version)
        self.assertFalse(self.service._cache._entries)

    def test_empty_profile_exposes_an_empty_plain_text_life_record(self) -> None:
        contract = self.service.read(context=self.context).public_contract()

        self.assertEqual(contract["state"], "empty")
        self.assertEqual(contract["lifeRecord"]["format"], "plainText")
        self.assertEqual(contract["lifeRecord"]["state"], "empty")
        self.assertEqual(contract["lifeRecord"]["paragraphCount"], 0)
        self.assertEqual(contract["lifeRecord"]["paragraphs"], [])
        self.assertIsNone(contract["lifeRecord"]["text"])
        self.assertEqual(contract["lifeRecord"]["paragraphEvidence"], [])
        self.assertEqual(contract["lifeStory"]["state"], "empty")
        self.assertEqual(contract["lifeStory"]["chapterCount"], 0)
        self.assertEqual(contract["lifeStory"]["chapters"], [])
        self.assertIsNone(contract["lifeStory"]["overview"])


if __name__ == "__main__":
    unittest.main()
