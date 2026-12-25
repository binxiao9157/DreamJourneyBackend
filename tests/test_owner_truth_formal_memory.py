from __future__ import annotations

from dataclasses import replace
from hashlib import sha256
import json
import unittest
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
from app.domain.owner_truth.ontology import (
    OWNER_TRUTH_SCHEMA_VERSION_V2,
    OWNER_TRUTH_SCHEMA_VERSION_V5,
    enrich_memory_payload_v5,
)
from app.domain.owner_truth.source_commands import OwnerTruthCommandContext
from app.services.in_memory_store import InMemoryStore
from app.services.owner_truth_candidate_review import OwnerTruthCandidateReviewService
from app.services.owner_truth_formal_memory import (
    OwnerTruthFormalMemoryConflict,
    OwnerTruthFormalMemoryCorrectionCommand,
    OwnerTruthFormalMemoryCursor,
    OwnerTruthFormalMemoryError,
    OwnerTruthFormalMemoryFacetFilter,
    OwnerTruthFormalMemoryQuery,
    OwnerTruthFormalMemoryService,
)


def _digest(value: object) -> str:
    return sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _content(summary: str, *, place: str) -> dict[str, object]:
    return {
        "summary": summary,
        "facets": {
            "people": [],
            "time": [],
            "places": [{"value": place, "evidenceMode": "ownerStated", "confidence": 1.0}],
            "relationships": [],
            "emotions": [],
            "values": [],
            "personality": [],
            "confidence": 1.0,
        },
    }


class OwnerTruthFormalMemoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = InMemoryStore()
        self.context = OwnerTruthCommandContext(
            vault_id="vault-formal-memory",
            owner_subject_id="owner-formal-memory",
            actor_subject_id="owner-formal-memory",
        )
        self.review = OwnerTruthCandidateReviewService(self.store)
        self.service = OwnerTruthFormalMemoryService(self.store)

    def _activate(self, summary: str, *, place: str, created_at: str, v5: bool = False,
                  kind: MemoryKind = MemoryKind.EXPERIENCE) -> tuple[str, str]:
        source_id = str(uuid4())
        candidate_id = str(uuid4())
        content = _content(summary, place=place)
        schema = OWNER_TRUTH_SCHEMA_VERSION_V5 if v5 else OWNER_TRUTH_SCHEMA_VERSION_V2
        if v5:
            fields = {
                MemoryKind.EXPERIENCE: {"event": summary},
                MemoryKind.KNOWLEDGE: {"statement": summary},
                MemoryKind.EMOTION: {"expression": summary, "emotion": "开心"},
            }
            content = enrich_memory_payload_v5(
                kind=kind, payload={**fields[kind], "facets": content["facets"]},
                memory_subject_id=self.context.owner_subject_id, claim_subject_id=self.context.owner_subject_id,
            )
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
            content_schema_version=schema,
            payload={
                "schemaVersion": "owner-truth-candidate-v1",
                "candidateKind": kind.value,
                "content": content,
                "contentSchemaVersion": schema,
                "evidenceRefs": [{"sourceId": source_id, "sourceVersion": 1}],
            },
        )
        self.store.owner_truth_candidate_review_repository().seed(candidate, created_at=created_at)
        proposal = self.review.preview_changeset(context=self.context, candidate_id=candidate_id) if v5 else None
        result = self.review.decide_and_activate(
            command=OwnerTruthCandidateReviewCommand(
                command_id=f"activate-{candidate_id}",
                candidate_id=candidate_id,
                expected_candidate_version=1,
                action=CandidateReviewAction.ACCEPT,
                corrected_value=None,
                corrected_value_schema_version=schema,
                expected_change_set_id=proposal.change_set.change_set_id if proposal else None,
                expected_proposal_hash=proposal.proposal_hash if proposal else None,
                expected_memory_revision=proposal.change_set.base_memory_revision if proposal else None,
                reason_code="ownerReviewed",
            ),
            context=self.context,
        )
        return result.memory_activation.memory_id or "", result.memory_activation.memory_version_id or ""

    def test_v5_facet_only_correction_needs_same_preview_and_replays_original_version(self):
        memory_id, _ = self._activate("小时候和姐姐一起读书", place="老院子",
                                      created_at="2026-08-18T10:00:00+00:00", v5=True)
        original = self.service.detail(context=self.context, memory_id=memory_id).current_version
        self.assertTrue(original.content["facets"]["places"])
        command = OwnerTruthFormalMemoryCorrectionCommand(
            command_id="revision-v5-clear-one-place",
            expected_version=original.version_number, expected_content_hash=original.content_hash,
            expected_content_schema_version=original.content_schema_version,
            content_schema_version=OWNER_TRUTH_SCHEMA_VERSION_V5,
            corrected_content={"event": original.content["event"], "changedFacetKeys": ["places"],
                               "facets": {"places": []}},
            second_confirmation=True,
        )
        preview = self.service.preview(context=self.context, memory_id=memory_id, command=command)
        self.assertEqual(preview["after"]["facets"]["places"], [])
        self.assertEqual(preview["after"]["event"], original.content["event"])
        confirmed = replace(command, expected_change_set_id=preview["expectedChangeSetId"],
                            expected_proposal_hash=preview["expectedProposalHash"],
                            expected_memory_revision=preview["expectedMemoryRevision"])
        for stale in (command, replace(confirmed, expected_memory_revision=confirmed.expected_memory_revision + 1)):
            with self.assertRaises(OwnerTruthFormalMemoryConflict):
                self.service.correct(context=self.context, memory_id=memory_id, command=stale)
        result = self.service.correct(context=self.context, memory_id=memory_id, command=confirmed)
        replay = self.service.correct(context=self.context, memory_id=memory_id, command=confirmed)
        self.assertEqual(replay.receipt_id, result.receipt_id)
        current = self.service.detail(context=self.context, memory_id=memory_id).current_version
        self.assertEqual(current.version_number, 2)
        self.assertEqual(current.content_hash, preview["resultHash"])
        self.assertEqual(current.content, preview["after"])

    def test_owner_correction_scopes_denial_and_period_in_preview_and_confirmed_content(self):
        for kind, field, old, text, expected in (
            (MemoryKind.EXPERIENCE, "event", "我2016年毕业", "我不是 2016 年毕业的，我是 2017 年毕业的", "2017"),
            (MemoryKind.EXPERIENCE, "event", "我2018年毕业", "2016 年入学、2020 年毕业", None),
            (MemoryKind.EMOTION, "expression", "我很开心", "我并不开心，其实很难过", "难过"),
            (MemoryKind.EMOTION, "expression", "我很开心", "我并不开心，父亲很难过", "未明确"),
            (MemoryKind.KNOWLEDGE, "statement", "我爱喝茶", "我以前不喜欢喝咖啡，现在喜欢喝咖啡", "positive"),
            (MemoryKind.KNOWLEDGE, "statement", "我爱喝水", "我以前喜欢喝茶，现在不喜欢喝茶", "negative"),
            (MemoryKind.KNOWLEDGE, "statement", "我喜欢面条", "父亲喜欢，我不喜欢", "negative"),
            (MemoryKind.KNOWLEDGE, "statement", "我喜欢米饭", "父亲不喜欢，我喜欢", "positive"),
        ):
            with self.subTest(text=text):
                memory_id, _ = self._activate(old, place="家里", created_at="2026-08-18T10:00:00+00:00",
                                              v5=True, kind=kind)

                def current():
                    return self.service.detail(context=self.context, memory_id=memory_id).current_version

                original = current()
                command = OwnerTruthFormalMemoryCorrectionCommand(
                    command_id=f"correction-{memory_id}", expected_version=original.version_number,
                    expected_content_hash=original.content_hash, expected_content_schema_version=original.content_schema_version,
                    content_schema_version=OWNER_TRUTH_SCHEMA_VERSION_V5, corrected_content={field: text},
                    second_confirmation=True,
                )
                preview = self.service.preview(context=self.context, memory_id=memory_id, command=command)
                self.assertEqual(current().content_hash, original.content_hash)
                confirmed = replace(command, expected_change_set_id=preview["expectedChangeSetId"],
                                    expected_proposal_hash=preview["expectedProposalHash"],
                                    expected_memory_revision=preview["expectedMemoryRevision"])
                self.service.correct(context=self.context, memory_id=memory_id, command=confirmed)
                version = current()
                self.assertEqual(version.content_hash, preview["resultHash"])
                self.assertEqual(version.content, preview["after"])
                self.assertEqual(version.content[field], text)
                if kind is MemoryKind.EXPERIENCE:
                    self.assertEqual(version.content["time"]["start"], expected)
                    self.assertEqual(version.content["qualifiers"]["validTime"], version.content["time"])
                elif kind is MemoryKind.EMOTION:
                    self.assertEqual(version.content["emotion"], expected)
                    evidence = version.content["semantic"]["emotionEvidence"]
                    if expected == "未明确":
                        self.assertIs(version.content["emotionEvidenceUnspecified"], True)
                        self.assertEqual(evidence, [])
                    else:
                        self.assertEqual([item["emotion"] for item in evidence], [expected])
                else:
                    self.assertEqual(version.content["qualifiers"]["polarity"], expected)
                    if "现在" in text:
                        self.assertEqual(version.content["qualifiers"]["currentApplicability"], "current")

    def test_cursor_is_not_reusable_after_change_or_across_filters(self):
        for i in range(2):
            self._activate(f"查阅故事{i}", place="院子", created_at=f"2026-08-1{i}T10:00:00+00:00")
        first = self.service.list(context=self.context, query=OwnerTruthFormalMemoryQuery(limit=1))
        cursor = OwnerTruthFormalMemoryCursor.decode(first.next_cursor)
        for query in (OwnerTruthFormalMemoryQuery(query="故事", cursor=cursor),
                      OwnerTruthFormalMemoryQuery(kind="experience", cursor=cursor)):
            with self.assertRaises(OwnerTruthFormalMemoryConflict):
                self.service.list(context=self.context, query=query)
        self._activate("新故事", place="院子", created_at="2026-08-18T10:00:00+00:00")
        with self.assertRaises(OwnerTruthFormalMemoryConflict):
            self.service.list(context=self.context, query=OwnerTruthFormalMemoryQuery(cursor=cursor))

    def test_only_visible_current_formal_values_are_searched_before_paging(self):
        def search(query):
            return self.service.list(context=self.context, query=OwnerTruthFormalMemoryQuery(query=query, limit=1))

        first, _ = self._activate("我是 2016 年毕业的。", place="老街",
                                  created_at="2026-08-18T10:00:00+00:00", v5=True)
        for needle in ("AI", "IT", "id", "unknown", "ownerStated", "people", "confidence", first, "%", "_"):
            self.assertFalse(search(needle).items, needle)
        for needle in ("毕业", "2016", "老街"):
            self.assertEqual(search(needle).items[0].memory_id, first)
        second, _ = self._activate("学习 AI，进度 50%_A\\B", place="老街",
                                   created_at="2026-08-18T11:00:00+00:00")
        for needle in ("ai", "AI", "50%_a\\b"):
            self.assertEqual([item.memory_id for item in search(needle).items], [second])
            self.assertIsNone(search(needle).next_cursor)
        self.assertIsNotNone(search("老街").next_cursor)

    def test_list_supports_query_kind_facet_and_cursor(self) -> None:
        first_id, _ = self._activate(
            "在老院子里听外祖父讲故事",
            place="老院子",
            created_at="2026-08-18T10:00:00+00:00",
        )
        second_id, _ = self._activate(
            "第一次去海边看日出",
            place="海边",
            created_at="2026-08-19T10:00:00+00:00",
        )

        first_page = self.service.list(
            context=self.context,
            query=OwnerTruthFormalMemoryQuery(limit=1),
        )
        self.assertEqual([item.memory_id for item in first_page.items], [second_id])
        self.assertIsNotNone(first_page.next_cursor)
        second_page = self.service.list(
            context=self.context,
            query=OwnerTruthFormalMemoryQuery(
                limit=1,
                cursor=OwnerTruthFormalMemoryCursor.decode(first_page.next_cursor),
            ),
        )
        self.assertEqual([item.memory_id for item in second_page.items], [first_id])

        filtered = self.service.list(
            context=self.context,
            query=OwnerTruthFormalMemoryQuery(
                kind="experience",
                query="外祖父",
                facets=(OwnerTruthFormalMemoryFacetFilter(name="places", value="老院子"),),
            ),
        )
        self.assertEqual([item.memory_id for item in filtered.items], [first_id])

    def test_confirmed_correction_is_idempotent_and_exposes_current_plus_three_history(self) -> None:
        memory_id, _ = self._activate(
            "第一版记忆",
            place="老院子",
            created_at="2026-08-18T10:00:00+00:00",
        )
        first_command: OwnerTruthFormalMemoryCorrectionCommand | None = None
        first_result = None
        for revision in range(2, 6):
            detail = self.service.detail(context=self.context, memory_id=memory_id)
            command = OwnerTruthFormalMemoryCorrectionCommand(
                command_id=f"formal-memory-edit-{revision}",
                expected_version=detail.current_version.version_number,
                expected_content_hash=detail.current_version.content_hash,
                expected_content_schema_version=detail.current_version.content_schema_version,
                content_schema_version=OWNER_TRUTH_SCHEMA_VERSION_V2,
                corrected_content=_content(f"第{revision}版记忆", place="老院子"),
                second_confirmation=True,
            )
            result = self.service.correct(
                context=self.context,
                memory_id=memory_id,
                command=command,
            )
            self.assertEqual(result.replacement_version, revision)
            if revision == 2:
                first_command = command
                first_result = result

        history = self.service.detail(context=self.context, memory_id=memory_id)
        self.assertEqual(history.current_version.version_number, 5)
        self.assertEqual([item.version_number for item in history.versions], [5, 4, 3, 2])
        self.assertTrue(history.history_truncated)
        self.assertEqual(history.versions[0].content["summary"], "第5版记忆")

        replay = self.service.correct(
            context=self.context,
            memory_id=memory_id,
            command=first_command,
        )
        self.assertEqual(replay.outcome, "deduplicated")
        self.assertEqual(replay.replacement_version_id, first_result.replacement_version_id)

    def test_stale_or_unconfirmed_correction_never_writes(self) -> None:
        memory_id, _ = self._activate(
            "仍然有效的版本",
            place="家中",
            created_at="2026-08-18T10:00:00+00:00",
        )
        detail = self.service.detail(context=self.context, memory_id=memory_id)
        with self.assertRaises(OwnerTruthFormalMemoryError):
            OwnerTruthFormalMemoryCorrectionCommand(
                command_id="unconfirmed-edit",
                expected_version=detail.current_version.version_number,
                expected_content_hash=detail.current_version.content_hash,
                expected_content_schema_version=detail.current_version.content_schema_version,
                content_schema_version=OWNER_TRUTH_SCHEMA_VERSION_V2,
                corrected_content=_content("不应写入", place="家中"),
                second_confirmation=False,
            )
        with self.assertRaises(OwnerTruthFormalMemoryConflict):
            self.service.correct(
                context=self.context,
                memory_id=memory_id,
                command=OwnerTruthFormalMemoryCorrectionCommand(
                    command_id="stale-edit",
                    expected_version=detail.current_version.version_number + 1,
                    expected_content_hash=detail.current_version.content_hash,
                    expected_content_schema_version=detail.current_version.content_schema_version,
                    content_schema_version=OWNER_TRUTH_SCHEMA_VERSION_V2,
                    corrected_content=_content("不应写入", place="家中"),
                    second_confirmation=True,
                ),
            )
        after = self.service.detail(context=self.context, memory_id=memory_id)
        self.assertEqual(after.current_version.version_number, 1)


if __name__ == "__main__":
    unittest.main()
