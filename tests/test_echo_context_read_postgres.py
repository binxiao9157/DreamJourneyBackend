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
from app.services.owner_truth_formal_memory import (
    OwnerTruthFormalMemoryConflict, OwnerTruthFormalMemoryCursor,
    OwnerTruthFormalMemoryQuery, OwnerTruthFormalMemoryService,
)
from app.services.owner_truth_person_memory_profile import OwnerTruthPersonMemoryProfileService
from app.services.formal_memory_markdown_export import (
    build_formal_memory_markdown_artifact, collect_current_formal_memories, formal_export_current,
)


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

    def test_answer_receipt_keeps_selection_without_adopting_a_gap(self):
        from app.services.owner_truth_answer_citation import (
            OwnerTruthAnswerCitationCommand, OwnerTruthAnswerCitationService,
        )
        material = OwnerTruthContextMaterializationService(self.store, enabled=True).build(
            context=self.context, payload={"query":"读书回忆", "selectionMode":"deterministicTextFallback"})
        self.assertEqual(len(material["selectedContext"]), 1)
        for adopted in (0, 1):
            chosen = dict(material, selectedContext=material["selectedContext"][:adopted],
                          groundingCounts={"selectedCount":1, "adoptedCount":adopted, "returnedCount":adopted})
            command = OwnerTruthAnswerCitationCommand(command_id=f"receipt-{adopted}", answer_text="模拟回答")
            service = OwnerTruthAnswerCitationService(self.store, enabled=True)
            receipt = service.record_context_build(context=self.context, command=command, context_build=chosen)
            replay = service.record_context_build(context=self.context, command=command, context_build=chosen)
            self.assertEqual(receipt.answer_id, replay.answer_id)
            with self.uow():
                found = self.store.owner_truth_answer_citation_repository().find_answer(
                    context=self.context, answer_id=receipt.answer_id)
                self.assertEqual(found["selectedCount"], 1)
                self.assertEqual(len(found["citations"]), adopted)

    def test_revocation_survives_download_rejection_transaction(self):
        from fastapi.testclient import TestClient
        import app.main as api
        from app.services.data_export_jobs import create_data_export_job_record
        from app.services.formal_memory_markdown_export import materialize_formal_memory_markdown_export_job

        owner = self.context.owner_subject_id
        self.writer.execute("""INSERT INTO registration_records(kind,id,payload)
                               VALUES ('seats',%s,'{"status":"occupied","source":"synthetic"}')""", (owner,))
        self.writer.execute("INSERT INTO users (id, phone, nickname, payload) VALUES (%s,%s,%s,'{}')",
                            (owner, owner, "synthetic"))
        job = create_data_export_job_record(owner_user_id=owner, request_key="revocation",
                                            export_type="formalMemoryMarkdown", scope_id=self.context.vault_id)
        self.store.create_data_export_job(job)
        materialize_formal_memory_markdown_export_job(self.store, context=self.context, job_id=job["id"])
        path = f"/v2/vaults/{self.context.vault_id}/memory-exports/jobs/{job['id']}"
        with patch.object(api, "store", self.store), patch.object(
            api, "_formal_memory_markdown_export_context", return_value=self.context
        ), patch.object(api, "_active_data_export_user_or_raise"):
            client = TestClient(api.app)
            credential = client.post(path + "/download-credential", json={})
            self.assertEqual(credential.status_code, 200, credential.text)
            with self.uow():
                self.store.owner_truth_projection_rights_repository().record(
                    context=self.context, command=OwnerTruthProjectionRightsRevisionCommand(
                        command_id="revoke", authority_epoch=0, expected_revision=0,
                        state=ProjectionRightsState.REVOKED, event_hash="a" * 64))
            result = client.get(path + "/download", headers={
                "X-DreamJourney-Export-Token": credential.json()["downloadToken"]})
            self.assertEqual(result.status_code, 409)
        row = self.writer.execute(
            """SELECT j.status, c.status, j.artifact_payload IS NULL
               FROM data_export_jobs j JOIN data_export_download_credentials c ON j.id=c.job_id
               WHERE j.id=%s""", (job["id"],)).fetchone()
        self.assertEqual(row, ("expired", "revoked", True))

    def test_formal_pages_correction_export_and_revocation(self):
        fixture = runpy.run_path(str(Path(__file__).resolve().parents[1] /
                                     "scripts/backend-owner-truth-formal-memory-postgres-smoke.py"))
        review = fixture["OwnerTruthCandidateReviewService"](self.store)
        service = OwnerTruthFormalMemoryService(self.store)
        profile = OwnerTruthPersonMemoryProfileService(self.store)
        context = self.context
        version = fixture["OWNER_TRUTH_SCHEMA_VERSION_V2"]
        initial = len(collect_current_formal_memories(self.store, context=context))
        for n in range(initial + 1, 102):
            candidate = fixture["seed_pending_candidate"](
                DSN, vault_id=context.vault_id, owner_subject_id=context.owner_subject_id,
                content=fixture["memory_content"](f"院子里的回忆第{n}段", place="老院子"), create_vault=False)
            review.decide_and_activate(context=context, command=fixture["OwnerTruthCandidateReviewCommand"](
                command_id=f"activate-{n}", candidate_id=candidate, expected_candidate_version=1,
                action=fixture["CandidateReviewAction"].ACCEPT, corrected_value=None,
                corrected_value_schema_version=version, reason_code="ownerReviewed"))
            if n not in (21, 101):
                continue
            with self.subTest(count=n):
                page = service.list(context=context, query=OwnerTruthFormalMemoryQuery(limit=n-1))
                cursor = OwnerTruthFormalMemoryCursor.decode(page.next_cursor)
                tail = OwnerTruthFormalMemoryQuery(cursor=cursor, limit=n-1)
                old = service.list(context=context, query=tail).items[0]
                self.assertEqual(profile.read(context=context).memory_count, n)
                command = fixture["OwnerTruthFormalMemoryCorrectionCommand"](
                    command_id=f"update-{n}", expected_version=old.current_version.version_number,
                    expected_content_hash=old.current_version.content_hash,
                    expected_content_schema_version=old.current_version.content_schema_version,
                    content_schema_version=version, second_confirmation=True,
                    corrected_content=fixture["memory_content"](f"第{n}次核实的故事", place="老院子"))
                preview = service.preview(context=context, memory_id=old.memory_id, command=command)
                service.correct(context=context, memory_id=old.memory_id, command=replace(
                    command, expected_change_set_id=preview["expectedChangeSetId"],
                    expected_proposal_hash=preview["expectedProposalHash"],
                    expected_memory_revision=preview["expectedMemoryRevision"]))
                with self.assertRaises(OwnerTruthFormalMemoryConflict):
                    service.list(context=context, query=tail)
                rows = collect_current_formal_memories(self.store, context=context)
                self.assertEqual(len(rows), n)
                ids = {row.memory_id: row.current_version.version_id for row in rows}
                self.assertNotEqual(ids[old.memory_id], old.current_version.version_id)
                current = profile.read(context=context)
                self.assertEqual(current.memory_count, n)
                self.assertEqual({mid: vid for chapter in current.life_story.chapters for mid, vid in
                                  zip(chapter.supporting_memory_ids, chapter.supporting_memory_version_ids)}, ids)
        artifact, manifest, _ = build_formal_memory_markdown_artifact(
            self.store, context=context, job_id="synthetic", generated_at="2026-08-20T10:00:00Z",
            expires_at="2026-08-21T10:00:00Z")
        self.assertEqual({v["memoryId"]: v["versionId"] for v in manifest["versions"]}, ids)
        for row in rows:
            self.assertIn(row.current_version.content["summary"], artifact["markdown"])
        self.assertTrue(formal_export_current(self.store, context, manifest))
        page = service.list(context=context, query=OwnerTruthFormalMemoryQuery(limit=100))
        self.writer.execute("UPDATE owner_truth.sources SET state='redacted' WHERE id=%s AND vault_id=%s",
                            (rows[-1].current_version.evidence_refs[0]["sourceId"], context.vault_id))
        self.assertFalse(formal_export_current(self.store, context, manifest))
        with self.assertRaises(OwnerTruthFormalMemoryConflict):
            service.list(context=context, query=OwnerTruthFormalMemoryQuery(
                cursor=OwnerTruthFormalMemoryCursor.decode(page.next_cursor)))
        self.assertEqual(profile.read(context=context).memory_count, 100)
        _, manifest, _ = build_formal_memory_markdown_artifact(
            self.store, context=context, job_id="synthetic", generated_at="2026-08-20T10:00:00Z",
            expires_at="2026-08-21T10:00:00Z")
        with self.uow():
            self.store.owner_truth_projection_rights_repository().record(
                context=context, command=OwnerTruthProjectionRightsRevisionCommand(
                    command_id="revoke", authority_epoch=0, expected_revision=0,
                    state=ProjectionRightsState.REVOKED, event_hash="b" * 64))
        self.assertFalse(formal_export_current(self.store, context, manifest))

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

    def test_cancel_before_answer_keeps_the_admitted_exclusion_once(self):
        from app.services.echo_answer_turns import EchoTurn
        from app.services.owner_truth_echo_conversation_context import OwnerTruthEchoConversationContextService

        history = OwnerTruthEchoConversationContextService(self.store)
        session = str(uuid4())
        for question in ("去游泳。", "去南昌。"):
            history.record_answered_exchange(context=self.context, product_session_id=session,
                request_id=str(uuid4()), user_text=question, assistant_text="好的。")
        key = dict(productSessionId=session, clientTurnId=str(uuid4()), deliveryChannel="text")
        turn = EchoTurn(self.store, self.context, key)
        self.assertIsNone(turn.begin("上一句别记。", key))
        for state in ("processing", "superseded", "superseded"):
            if state == "superseded":
                turn.deliver(dict(channel="text", state="cancelled"))
            self.assertEqual(turn.status()["status"], state)
            current = history.read_recent(context=self.context, product_session_id=session)
            self.assertEqual(current.revision, 3)
            self.assertEqual([t["text"] for t in current.prompt_turns], ["去游泳。", "好的。"])

    def test_scoped_refusal_survives_duplicate_and_reopened_pool(self):
        from app.services.owner_truth_echo_conversation_context import OwnerTruthEchoConversationContextService

        session = str(uuid4())
        history = OwnerTruthEchoConversationContextService(self.store)
        history.record_answered_exchange(context=self.context, product_session_id=session,
            request_id="1", user_text="我喜欢游泳。我给朋友转了五百元。", assistant_text="转了五百元。")
        for _ in range(2):
            with self.uow():
                saved = self.store.owner_truth_echo_conversation_context_repository().append_exchange(
                    context=self.context, product_session_id=session, request_id="2",
                    user_text="金额别记。", assistant_text="", previous_turn_id="1")
                self.assertEqual(saved.revision, 2)
        reopened = PostgresStore(dsn=DSN, pool_min_size=1, pool_max_size=2)
        self.addCleanup(reopened.close_pool)
        reopened.open_pool(wait=True)
        recent = OwnerTruthEchoConversationContextService(reopened).read_recent(
            context=self.context, product_session_id=session)
        self.assertEqual(recent.revision, 2)
        self.assertEqual([turn["text"] for turn in recent.prompt_turns], ["我喜欢游泳。"])

    def test_delayed_first_post_is_fenced_across_transactions_even_after_cancellation(self):
        from fastapi import HTTPException
        from app.services.echo_answer_turns import EchoTurn
        from app.services.owner_truth_echo_conversation_context import OwnerTruthEchoConversationContextService

        history = OwnerTruthEchoConversationContextService(self.store)
        session = str(uuid4())
        def begin(name, sequence, previous, query):
            payload = dict(productSessionId=session, clientTurnId=name, deliveryChannel="text",
                           clientTurnSequence=sequence, previousTurnId=previous)
            turn = EchoTurn(self.store, self.context, payload)
            self.assertIsNone(turn.begin(query, payload))
            return turn

        history.record_answered_exchange(context=self.context, product_session_id=session,
            request_id="a", user_text="游泳。", assistant_text="好的。")
        control = begin("c", 3, "b", "上一句别记。")
        control.deliver(dict(channel="text", state="cancelled"))
        with self.assertRaises(HTTPException) as late:
            begin("b", 2, "a", "南昌。")
        self.assertEqual(late.exception.status_code, 409)
        self.assertEqual(control.status()["status"], "superseded")
        self.assertEqual([t["text"] for t in history.read_recent(
            context=self.context, product_session_id=session).prompt_turns], ["游泳。", "好的。"])
        self.assertEqual(begin("d", 4, "c", "继续聊。").status()["status"], "processing")

    def test_prior_algorithm_cannot_supply_a_current_context_until_rebuilt(self):
        maintenance = runpy.run_path(str(Path(__file__).resolve().parents[1] /
                                        "scripts/rebuild-owner-truth-derived-projections.py"))

        def pending():
            targets, _ = maintenance["_load_targets"](self.store, limit=1000)
            return [t for t in targets if t.vault_id == self.context.vault_id]

        self.assertEqual(pending(), [])
        # Build a real immutable checkpoint under the previous version marker.
        prior = "evidence-bound-person-model-v4"
        with patch("app.domain.owner_truth.person_memory_model.PERSON_MEMORY_MODEL_ALGORITHM_VERSION", prior), \
             patch("app.services.owner_truth_memory_projection.PERSON_MEMORY_MODEL_ALGORITHM_VERSION", prior):
            self.service.rebuild(context=self.context)
            with self.uow():
                self.store.owner_truth_memory_search_document_projection_repository().rebuild(context=self.context)
        for read in (self.service.read_for_selection, self.service.read_for_context,
                     self.service.read_for_citation_check):
            stale = read(context=self.context)
            self.assertNotEqual(stale["state"], "ready")
            self.assertEqual(stale["entries"], [])
        self.assertEqual(len(pending()), 1)
        self.service.rebuild(context=self.context)
        self.assertEqual(len(pending()), 1, "the search checkpoint still refers to the prior projection")
        maintenance["_rebuild_target"](self.store, pending()[0])
        self.assertEqual(pending(), [])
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
