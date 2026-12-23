"""Synthetic-only regression on a separate, network-isolated PostgreSQL socket."""
from copy import deepcopy
from dataclasses import replace
import os
from pathlib import Path
import runpy
import unittest
from unittest.mock import patch
from uuid import uuid4

import psycopg
from psycopg.conninfo import conninfo_to_dict

from app.db.migrator import PostgresMigrator, default_migrations_dir
from app.domain.owner_truth.memory_projection import OwnerTruthMemoryProjectionAccessDenied
from app.domain.owner_truth.projection_rights import OwnerTruthProjectionRightsRevisionCommand, ProjectionRightsState
from app.domain.owner_truth.source_commands import OwnerTruthCommandContext
from app.services.owner_truth_context_materialization import OwnerTruthContextMaterializationService
from app.services.owner_truth_memory_projection import OwnerTruthMemoryProjectionService, PostgresOwnerTruthMemoryProjectionRepository
from app.services.postgres_store import PostgresStore


DSN = os.environ.get("DJ_ECHO_HOTFIX_TEST_DSN", "")


@unittest.skipUnless(DSN, "isolated Echo hotfix PostgreSQL fixture required")
class EchoContextReadPostgresTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        options = conninfo_to_dict(DSN)
        if options != {"host": "/run/echo-hotfix-postgres", "dbname": "dj_echo_hotfix_regression", "user": "echo_hotfix_test"}:
            raise RuntimeError("only the dedicated synthetic socket/database is allowed")
        PostgresMigrator(dsn=DSN, migrations_dir=default_migrations_dir(), build_id="echo-hotfix-regression").apply()
        fixture = Path(__file__).resolve().parents[1] / "scripts/backend-owner-truth-memory-search-projection-postgres-smoke.py"
        cls.seed_memory = staticmethod(runpy.run_path(str(fixture))["seed_current_memory"])

    def setUp(self):
        self.writer = psycopg.connect(DSN, autocommit=True)
        self.addCleanup(self.writer.close)
        owner = "synthetic-" + uuid4().hex
        self.context = OwnerTruthCommandContext(vault_id=owner, owner_subject_id=owner, actor_subject_id=owner)
        self.seed_memory(DSN, vault_id=owner, owner_subject_id=owner, memory_kind="knowledge",
                         content={"claim": "测试学校的读书回忆。", "tags": []}, content_schema_version="owner-truth-v1", create_vault=True)
        self.store = PostgresStore(dsn=DSN, pool_min_size=1, pool_max_size=2)
        self.addCleanup(self.store.close_pool)
        self.store.open_pool(wait=True)
        self.service = OwnerTruthMemoryProjectionService(self.store)
        self.service.rebuild(context=self.context)
        with self.uow():
            self.store.owner_truth_memory_search_document_projection_repository().rebuild(context=self.context)

    def uow(self):
        return self.store.request_unit_of_work(correlation_id="echo-hotfix", command_id="echo-hotfix")

    def test_trimmed_model_preserves_entries_checkpoint_and_context_output(self):
        full = self.service.read(context=self.context)
        compact = self.service.read_for_context(context=self.context)
        expected = deepcopy(full)
        keys = ("modelVersion", "memoryCount", "semanticConsolidation")
        expected["personMemoryModel"] = {k: full["personMemoryModel"].get(k) for k in keys}
        self.assertEqual(compact, expected)
        self.assertGreater(len(full["personMemoryModel"]), len(compact["personMemoryModel"]))
        materializer = OwnerTruthContextMaterializationService(self.store, enabled=True)
        output_keys = ("selectedContext", "filteredContext", "typedCitations", "generationContext", "materializationHash")

        def run_previous(payload, *, require_hit):
            read_calls = []
            selected_versions_seen = []

            def read_selection(service, *, context):
                read_calls.append("read_for_selection")
                return OwnerTruthMemoryProjectionService.read(service, context=context)

            def read_materialization(service, *, context, selected_versions):
                read_calls.append("read_for_materialization")
                selected_versions_seen.append(
                    frozenset(selected_versions) if selected_versions is not None else None
                )
                return OwnerTruthMemoryProjectionService.read(service, context=context)

            with patch.object(
                OwnerTruthMemoryProjectionService, "read_for_selection", read_selection
            ), patch.object(
                OwnerTruthMemoryProjectionService, "read_for_materialization", read_materialization
            ):
                previous = materializer.build(context=self.context, payload=payload)
            self.assertEqual(read_calls, ["read_for_selection", "read_for_materialization"])
            self.assertEqual(len(selected_versions_seen), 1)
            if require_hit:
                self.assertTrue(selected_versions_seen[0])
            return previous

        payload = {"query": "测试学校", "selectionMode": "deterministicTextFallback"}
        previous = run_previous(payload, require_hit=False)
        current = materializer.build(context=self.context, payload=payload)
        self.assertEqual(current["state"], "ready")
        for key in output_keys:
            self.assertEqual(current[key], previous[key])

        with self.subTest(query="读书回忆"):
            hit_payload = {"query": "读书回忆", "selectionMode": "deterministicTextFallback"}
            hit_previous = run_previous(hit_payload, require_hit=True)
            hit_current = materializer.build(context=self.context, payload=hit_payload)
            self.assertEqual(hit_current["state"], "ready")
            self.assertTrue(hit_current["selectedContext"])
            self.assertTrue(hit_current["typedCitations"])
            for key in output_keys:
                self.assertEqual(hit_current[key], hit_previous[key])

        self.assertEqual(self.service.read(context=self.context), full)

    def test_trimmed_read_keeps_checkpoint_and_model_locks(self):
        with self.uow():
            self.store.owner_truth_memory_projection_repository().read(context=self.context, context_only=True)
            for table in ("memory_projection_checkpoints", "person_memory_projection_versions", "memory_revisions", "vaults"):
                with self.subTest(table=table), self.assertRaises(psycopg.errors.LockNotAvailable):
                    with self.writer.transaction(force_rollback=True):
                        self.writer.execute(psycopg.sql.SQL("SELECT 1 FROM owner_truth.{} WHERE vault_id=%s FOR UPDATE NOWAIT")
                                            .format(psycopg.sql.Identifier(table)), (self.context.vault_id,)).fetchone()

    def test_non_owner_and_foreign_vault_are_denied(self):
        for context in (replace(self.context, actor_subject_id="foreign"), replace(self.context, vault_id="foreign")):
            with self.subTest(context=context), self.assertRaises(OwnerTruthMemoryProjectionAccessDenied):
                self.service.read_for_context(context=context)

    def test_revoked_rights_never_return_compact_entries(self):
        with self.uow():
            self.store.owner_truth_projection_rights_repository().record(
                context=self.context, command=OwnerTruthProjectionRightsRevisionCommand(
                    command_id="revoke", authority_epoch=0, expected_revision=0,
                    state=ProjectionRightsState.REVOKED, event_hash="a" * 64))
        result = self.service.read_for_context(context=self.context)
        self.assertNotEqual(result["state"], "ready")
        self.assertEqual(result["entries"], [])

    def test_stale_revision_fails_closed(self):
        self.writer.execute("UPDATE owner_truth.memory_revisions SET revision=revision+1 WHERE vault_id=%s", (self.context.vault_id,))
        result = self.service.read_for_context(context=self.context)
        self.assertNotEqual(result["state"], "ready")
        self.assertEqual(result["entries"], [])

    def test_prior_algorithm_cannot_supply_a_current_context_until_rebuilt(self):
        # Build a real immutable checkpoint under the previous version marker.
        with patch("app.domain.owner_truth.person_memory_model.PERSON_MEMORY_MODEL_ALGORITHM_VERSION",
                   "evidence-bound-person-model-v2"):
            self.service.rebuild(context=self.context)
        for read in (self.service.read_for_selection, self.service.read_for_context,
                     self.service.read_for_citation_check):
            stale = read(context=self.context)
            self.assertNotEqual(stale["state"], "ready")
            self.assertEqual(stale["entries"], [])
        self.service.rebuild(context=self.context)
        with self.uow():
            self.store.owner_truth_memory_search_document_projection_repository().rebuild(context=self.context)
        self.assertEqual(self.service.read_for_context(context=self.context)["state"], "ready")

    def test_corrupt_persisted_model_fails_closed(self):
        before = self.service.read_for_context(context=self.context)
        with self.assertRaises(psycopg.errors.RaiseException):
            self.writer.execute("UPDATE owner_truth.person_memory_projection_versions SET payload=jsonb_set(payload,'{memoryCount}','999') WHERE vault_id=%s AND is_current", (self.context.vault_id,))
        self.assertEqual(self.service.read_for_context(context=self.context), before)
        original = PostgresOwnerTruthMemoryProjectionRepository._json_object
        def corrupt(value, *, field):
            result = original(value, field=field)
            if field == "person-memory projection payload":
                result["memoryCount"] = 999
            return result
        with patch.object(PostgresOwnerTruthMemoryProjectionRepository, "_json_object", side_effect=corrupt):
            result = self.service.read_for_context(context=self.context)
        self.assertNotEqual(result["state"], "ready")
        self.assertEqual(result["entries"], [])
