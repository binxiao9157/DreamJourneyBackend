from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock

from app.domain.owner_truth.memory_projection import (
    OWNER_TRUTH_MEMORY_PROJECTION_SCHEMA_VERSION,
    OWNER_TRUTH_MEMORY_PROJECTION_SOURCE,
)
from app.domain.owner_truth.person_memory_model import PERSON_MEMORY_MODEL_ALGORITHM_VERSION
from app.domain.owner_truth.projection_rights import implicit_projection_rights_snapshot
from app.domain.owner_truth.source_commands import OwnerTruthCommandContext
from app.services.owner_truth_memory_projection import (
    OwnerTruthMemoryProjectionService,
    PostgresOwnerTruthMemoryProjectionRepository,
)


class EchoContextProjectionTests(unittest.TestCase):
    def setUp(self):
        self.context = OwnerTruthCommandContext("vault", "owner", "owner")
        self.connection = MagicMock()
        self.cursor = self.connection.cursor.return_value.__enter__.return_value
        self.cursor.fetchall.return_value = []
        rights = implicit_projection_rights_snapshot(
            vault_id="vault", owner_subject_id="owner", authority_epoch=1,
        )
        rights_repository = MagicMock()
        rights_repository.read.return_value = rights
        repo = PostgresOwnerTruthMemoryProjectionRepository(
            self.connection, rights_repository=rights_repository,
        )
        self.service = OwnerTruthMemoryProjectionService(
            SimpleNamespace(owner_truth_memory_projection_repository=lambda: repo)
        )
        self.vault = dict(owner_subject_id="owner", authority_epoch=1, status="active")
        self.checkpoint = dict(
            owner_subject_id="owner", state="ready", entry_count=0,
            projection_source=OWNER_TRUTH_MEMORY_PROJECTION_SOURCE,
            projection_hash="projection", source_hash="source",
            schema_version=OWNER_TRUTH_MEMORY_PROJECTION_SCHEMA_VERSION,
            rights_revision=rights.revision, rights_event_hash=rights.event_hash, memory_revision=1,
        )
        self.model = dict(
            projection_hash="projection", source_hash="source", memory_count=0, model_version="v1",
            payload={"modelVersion": "v1", "memoryCount": 0, "semanticConsolidation": {"groups": []}},
        )

    def test_answer_fence_only_skips_unused_person_groups(self):
        for fence in (False, True):
            self.cursor.fetchone.side_effect = [
                self.vault, self.checkpoint, {"revision": 1}, self.model,
            ]
            read = self.service.read_for_citation_check if fence else self.service.read_for_selection
            self.assertEqual(read(context=self.context)["state"], "ready")
            sql, args = self.cursor.execute.call_args.args
            self.assertEqual(args, ("vault", 1, PERSON_MEMORY_MODEL_ALGORITHM_VERSION))
            self.assertIn("payload->>'algorithmVersion' = %s", sql)
            self.assertEqual("semanticConsolidation" in sql, not fence)
            self.assertIn("jsonb_to_record(payload)", sql)
            self.assertIn('"memoryCount" jsonb', sql)
            self.assertIn('"modelVersion" jsonb', sql)
            self.assertIn("FOR SHARE", sql)

    def test_answer_fence_rejects_malformed_metadata_and_drift(self):
        for mutation in ({"memory_revision": 2}, {"rights_revision": 2}, {}):
            self.cursor.fetchone.side_effect = [
                self.vault, {**self.checkpoint, **mutation}, {"revision": 1},
                {**self.model, "payload": {"memoryCount": False, "modelVersion": "v1"}},
            ]
            self.assertEqual(self.service.read_for_citation_check(context=self.context)["state"], "rebuilding")

    def test_citation_check_only_rejects_invalid_combinations(self):
        repo = self.service._store.owner_truth_memory_projection_repository()
        invalid_combinations = (
            (False, False, None),
            (True, False, None),
            (False, True, None),
            (False, False, frozenset({"v1"})),
            (True, False, frozenset({"v1"})),
            (False, True, frozenset({"v1"})),
            (True, True, frozenset({"v1"})),
            (True, True, frozenset()),
        )
        for context_only, selection_only, selected_versions in invalid_combinations:
            with self.subTest(
                context_only=context_only,
                selection_only=selection_only,
                selected_versions=selected_versions,
            ):
                self.cursor.execute.reset_mock()
                with self.assertRaises(ValueError):
                    repo.read(
                        context=self.context,
                        context_only=context_only,
                        selection_only=selection_only,
                        selected_versions=selected_versions,
                        citation_check_only=True,
                    )
                self.cursor.execute.assert_not_called()

    def test_answer_fence_rejects_malformed_payloads_and_missing_fields(self):
        model_count = self.model["memory_count"]
        model_version = self.model["model_version"]
        bad_payloads = (
            {},
            {"modelVersion": None, "memoryCount": None},
            {"modelVersion": model_version},
            {"memoryCount": model_count},
            {"memoryCount": False, "modelVersion": model_version},
            {"memoryCount": True, "modelVersion": model_version},
            {"memoryCount": model_count + 1, "modelVersion": model_version},
            {"memoryCount": str(model_count), "modelVersion": model_version},
            {"memoryCount": float(model_count), "modelVersion": model_version},
            {"memoryCount": None, "modelVersion": model_version},
            {"memoryCount": {}, "modelVersion": model_version},
            {"memoryCount": [], "modelVersion": model_version},
            {"memoryCount": model_count, "modelVersion": 123},
            {"memoryCount": model_count, "modelVersion": True},
            {"memoryCount": model_count, "modelVersion": None},
            {"memoryCount": model_count, "modelVersion": ""},
            {"memoryCount": model_count, "modelVersion": {}},
            {"memoryCount": model_count, "modelVersion": []},
            {"memoryCount": model_count, "modelVersion": "wrong-version"},
        )
        for payload in bad_payloads:
            with self.subTest(payload=payload):
                self.cursor.fetchone.side_effect = [
                    self.vault, self.checkpoint, {"revision": 1},
                    {**self.model, "payload": payload},
                ]
                self.assertEqual(
                    self.service.read_for_citation_check(context=self.context)["state"],
                    "rebuilding",
                )

    def test_only_context_uses_reduced_person_model_with_full_semantics_and_lock(self):
        for reduced in (False, True):
            self.cursor.fetchone.side_effect = [
                self.vault, self.checkpoint, {"revision": 1}, self.model,
            ]
            read = self.service.read_for_context if reduced else self.service.read
            projection = read(context=self.context)
            self.assertEqual(projection["state"], "ready")
            self.assertEqual(projection["personMemoryModel"], self.model["payload"])
            sql, args = self.cursor.execute.call_args.args
            self.assertEqual(args, ("vault", 1, PERSON_MEMORY_MODEL_ALGORITHM_VERSION))
            self.assertIn("payload->>'algorithmVersion' = %s", sql)
            self.assertIn("FOR SHARE", sql)
            self.assertIn("is_current = TRUE", sql)
            self.assertEqual("jsonb_build_object" in sql, reduced)
            self.assertEqual("jsonb_to_record(payload)" in sql, reduced)
            if reduced:
                for key in self.model["payload"]:
                    self.assertIn(f'"{key}" jsonb', sql)
                    self.assertIn(f"'{key}', fields.\"{key}\"", sql)

    def test_context_rechecks_each_read_and_fails_closed_on_stale_inputs(self):
        for change in ("revision", "rights", "model", "source"):
            with self.subTest(change=change):
                self.cursor.fetchone.side_effect = [
                    self.vault,
                    {**self.checkpoint, "rights_revision": int(change == "rights")},
                    {"revision": 2 if change == "revision" else 1},
                    {**self.model, "model_version": "v2" if change == "model" else "v1",
                     "source_hash": "old" if change == "source" else "source"},
                ]
                result = self.service.read_for_context(context=self.context)
                self.assertEqual(result["state"], "rebuilding")
                self.assertFalse(result.get("entries"))

    def test_selection_validates_shape_without_materializing_private_bodies(self):
        row = dict(memory_id="00000000-0000-4000-8000-000000000001",
                   memory_version_id="00000000-0000-4000-8000-000000000002",
                   source_id="source", source_version=1, content_hash="hash",
                   version_number=1, memory_kind="experience", perspective_type="owner",
                   epistemic_status="confirmed", sensitivity="standard", content_schema_version="v1")
        for valid in (True, None, False, "true"):
            self.cursor.fetchone.side_effect = [
                self.vault, dict(self.checkpoint, entry_count=1), {"revision": 1},
                dict(self.model, memory_count=1, payload=dict(self.model["payload"], memoryCount=1)),
            ]
            self.cursor.fetchall.return_value = [dict(row, payload_shape_valid=valid)]
            projected = self.service.read_for_selection(context=self.context)
            if valid is not True:
                self.assertEqual(projected["state"], "rebuilding")
                self.assertFalse(projected.get("entries"))
                continue
            entry, = projected["entries"]
            self.assertNotIn("content", entry)
            self.assertNotIn("evidenceRefs", entry)
            self.assertNotIn("payload_shape_valid", entry)
            self.assertEqual(entry["citation"]["memoryVersionId"], row["memory_version_id"])
            reads = [c.args[0] for c in self.cursor.execute.call_args_list]
            sql, = [s for s in reads if "FROM owner_truth.memory_projection_entries" in s]
            self.assertIn("jsonb_typeof(payload->'content') = 'object'", sql)
            self.assertIn("jsonb_typeof(payload->'evidenceRefs') = 'array'", sql)
            self.assertIn("FOR SHARE", reads[-1])

    def test_bulk_projection_reads_keep_uuid_sort_and_all_coordinates(self):
        from app.services.owner_truth_memory_search_projection import (
            PostgresOwnerTruthMemorySearchDocumentProjectionRepository,
        )
        repo = PostgresOwnerTruthMemoryProjectionRepository(self.connection)
        repo._load_stored_entries(self.cursor, vault_id="vault", authority_epoch=1, selection_only=True)
        sql, params = self.cursor.execute.call_args.args
        self.assertEqual(params, ("vault", 1))
        for field in ("memory_id", "memory_version_id", "source_id"):
            self.assertIn(f"{field}::text AS {field}", sql)
        self.assertIn("ORDER BY entry.memory_id ASC, version_number ASC, entry.memory_version_id ASC", sql)
        search = PostgresOwnerTruthMemorySearchDocumentProjectionRepository(self.connection, repo)
        search._stored_projection(self.cursor, projection=SimpleNamespace(
            vault_id="vault", authority_epoch=1, owner_subject_id="owner", checkpoint="test",
        ))
        sql, params = self.cursor.execute.call_args.args
        self.assertEqual(params, ("vault", 1))
        for field in ("memory_id", "memory_version_id"):
            self.assertIn(f"{field}::text AS {field}", sql)
        self.assertIn("ORDER BY doc.memory_version_id ASC", sql)

    def test_selection_cannot_ignore_revision_or_rights(self):
        for field in ("rights_revision", "memory_revision"):
            self.cursor.fetchone.side_effect = [
                self.vault, {**self.checkpoint, field: 9}, {"revision": 1},
            ]
            result = self.service.read_for_selection(context=self.context)
            self.assertEqual(result["state"], "rebuilding")
            self.assertFalse(result.get("entries"))
        self.cursor.fetchall.assert_not_called()

    def test_recheck_fetches_only_selected_group_bodies_and_checks_each_coordinate(self):
        ids = ["00000000-0000-4000-8000-%012d" % i for i in (1, 2, 3)]
        rows = [dict(memory_id=v, memory_version_id=v, source_id="source", source_version=1,
                     content_hash="hash", version_number=1, memory_kind="experience", perspective_type="owner",
                     epistemic_status="confirmed", sensitivity="standard", content_schema_version="v1")
                for v in ids]
        metadata = [dict(r, payload_shape_valid=True) for r in rows]
        full = [dict(r, payload=dict(content=dict(event="正文"), evidenceRefs=[])) for r in rows[:2]]
        group = dict(groupId="g", supportingMemoryVersionIds=ids[:2], representativeMemoryVersionId=ids[0])
        for fault in ("none", "missing", "source_version", "content_hash", "extra", "shape", "duplicate", "badRefs"):
            with self.subTest(fault=fault):
                self.cursor.reset_mock()
                self.cursor.fetchone.side_effect = [
                    self.vault, dict(self.checkpoint, entry_count=3), {"revision": 1},
                    dict(self.model, memory_count=3, payload=dict(self.model["payload"], memoryCount=3,
                         semanticConsolidation=dict(groups=[group]))),
                ]
                bodies = [dict(r) for r in full]
                headers = [dict(r) for r in metadata]
                if fault == "missing":
                    bodies.pop()
                elif fault == "source_version":
                    bodies[0]["source_version"] = 2
                elif fault == "content_hash":
                    bodies[1]["content_hash"] = "other"
                elif fault == "extra":
                    bodies.append(dict(rows[2], payload=full[0]["payload"]))
                elif fault == "shape":
                    headers[2]["payload_shape_valid"] = False
                elif fault == "duplicate":
                    bodies.append(bodies[-1])
                elif fault == "badRefs":
                    bodies[0]["payload"] = dict(content={}, evidenceRefs="bad")
                self.cursor.fetchall.side_effect = [headers, bodies]
                result = self.service.read_for_materialization(context=self.context, selected_versions={ids[0]})
                if fault != "none":
                    self.assertEqual(result["state"], "rebuilding")
                    self.assertFalse(result.get("entries"))
                    continue
                self.assertEqual(result["state"], "ready")
                self.assertEqual(["content" in e for e in result["entries"]], [True, True, False])
                sql, params = self.cursor.execute.call_args.args
                self.assertIn("ANY(", sql)
                self.assertEqual(set(params[-1]), set(ids[:2]))

    def test_citation_freshness_rechecks_all_rows_without_reading_bodies(self):
        from app.services.owner_truth_answer_citation import (
            OwnerTruthAnswerCitationConflict, OwnerTruthAnswerCitationService,
        )

        repo = self.service._store.owner_truth_memory_projection_repository()
        service = OwnerTruthAnswerCitationService(
            SimpleNamespace(owner_truth_memory_projection_repository=lambda: repo), enabled=True,
        )
        digest = "a" * 64
        authority = dict(state="ready", authorityEpoch=1, projectionCheckpoint=digest)
        checkpoint = dict(self.checkpoint, entry_count=1, projection_hash=digest)
        model = dict(self.model, projection_hash=digest, memory_count=1,
                     payload=dict(self.model["payload"], memoryCount=1))
        row = dict(memory_id="00000000-0000-4000-8000-000000000001",
                   memory_version_id="00000000-0000-4000-8000-000000000002",
                   source_id="source", source_version=1, content_hash="hash",
                   version_number=1, memory_kind="experience", perspective_type="owner",
                   epistemic_status="confirmed", sensitivity="standard", content_schema_version="v1",
                   payload_shape_valid=True, payload=dict(content={}, evidenceRefs=[]))
        for fault in ("none", "memory_revision", "rights_revision", "count", "model",
                      "shape", "epoch", "checkpoint", "duplicate"):
            with self.subTest(fault=fault):
                self.cursor.reset_mock()
                cp = checkpoint.copy()
                rows = [dict(row, payload_shape_valid=fault != "shape")]
                if fault == "shape":
                    rows[0]["payload"] = dict(content=None, evidenceRefs=[])
                if fault in ("memory_revision", "rights_revision"):
                    cp[fault] = 2
                if fault == "duplicate":
                    rows *= 2
                if fault in ("count", "duplicate"):
                    cp["entry_count"] = 2
                self.cursor.fetchone.side_effect = [
                    self.vault, cp, {"revision": 1},
                    dict(model, source_hash="stale") if fault == "model" else model,
                ]
                self.cursor.fetchall.return_value = rows
                expected = dict(authority, authorityEpoch=2 if fault == "epoch" else 1,
                                projectionCheckpoint="b" * 64 if fault == "checkpoint" else digest)
                def verify():
                    service._assert_context_build_is_current(
                        context=self.context, context_build={"authority": expected},
                    )
                if fault != "none":
                    with self.assertRaises(OwnerTruthAnswerCitationConflict):
                        verify()
                    continue
                verify()
                sql = [call.args[0] for call in self.cursor.execute.call_args_list]
                query, = [q for q in sql if "FROM owner_truth.memory_projection_entries" in q]
                self.assertIn("payload_shape_valid", query)
                self.assertNotIn("ANY(", query)
                self.assertIn("FOR SHARE", sql[-1])
