"""An idle profile read must not block the independent index publisher."""
from dataclasses import replace
import os
from pathlib import Path
import runpy
import re
import unittest
from unittest.mock import patch
from uuid import uuid4

import psycopg
from psycopg.conninfo import make_conninfo
from psycopg import sql

from app.db.migrator import PostgresMigrator, default_migrations_dir
from app.domain.owner_truth.projection_rights import (
    OwnerTruthProjectionRightsRevisionCommand, ProjectionRightsState,
)
from app.domain.owner_truth.source_commands import OwnerTruthCommandContext
from app.services.owner_truth_derived_memory_access import (
    OwnerTruthDerivedMemoryAccessDenied, require_owner_truth_derived_memory_access,
)
from app.services.owner_truth_memory_projection import OwnerTruthMemoryProjectionEvidenceUnavailable
from app.services.postgres_store import PostgresStore


DSN = os.environ.get("DJ_LEASE_TEST_SOCKET", "")


@unittest.skipUnless(
    re.fullmatch(r"host=/private/tmp/dj-lease-[a-zA-Z0-9_-]+/s port=55489 dbname=postgres user=lease_test", DSN),
    "private socket required",
)
class DerivedReadLocksTests(unittest.TestCase):
    def setUp(self):
        name = "test_derived_" + uuid4().hex
        admin = psycopg.connect(DSN, autocommit=True)
        self.addCleanup(admin.close)
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        self.addCleanup(admin.execute, sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))
        dsn = make_conninfo(DSN, dbname=name)
        PostgresMigrator(dsn=dsn, migrations_dir=default_migrations_dir(), build_id=name).apply()
        self.store = PostgresStore(dsn=dsn, pool_min_size=1, pool_max_size=3)
        self.addCleanup(self.store.close_pool)
        self.store.open_pool(wait=True)
        self.writer = psycopg.connect(dsn, autocommit=True)
        self.addCleanup(self.writer.close)
        self.context = OwnerTruthCommandContext(
            vault_id="test-vault", owner_subject_id="owner", actor_subject_id="owner",
        )
        self.writer.execute(
            "INSERT INTO owner_truth.vaults(vault_id, owner_subject_id) VALUES (%s, %s)",
            (self.context.vault_id, self.context.owner_subject_id),
        )
        with self.uow():
            self.store.owner_truth_memory_projection_repository().rebuild(context=self.context)

    def uow(self):
        return self.store.request_unit_of_work(correlation_id="profile", command_id="profile")

    def lock(self, table):
        with self.writer.transaction(force_rollback=True):
            row = self.writer.execute(
                sql.SQL("SELECT 1 FROM owner_truth.{} WHERE vault_id=%s FOR UPDATE NOWAIT")
                .format(sql.Identifier(table)), (self.context.vault_id,),
            ).fetchone()
            self.assertIsNotNone(row)

    def test_profile_does_not_pin_publisher_and_still_fences_authority(self):
        with self.uow():
            require_owner_truth_derived_memory_access(store=self.store, context=self.context)
            self.lock("memory_projection_checkpoints")
            for table in ("vaults", "memory_revisions"):
                with self.assertRaises(psycopg.errors.LockNotAvailable):
                    self.lock(table)
        with self.uow():
            self.store.owner_truth_memory_projection_repository().read(context=self.context)
            with self.assertRaises(psycopg.errors.LockNotAvailable):
                self.lock("memory_projection_checkpoints")
        self.writer.execute("UPDATE owner_truth.memory_projection_checkpoints SET state='rebuilding'")
        with self.uow():
            require_owner_truth_derived_memory_access(store=self.store, context=self.context)
            self.lock("memory_projection_checkpoints")
            self.lock("memory_revisions")

    def test_foreign_and_revoked_profiles_are_denied(self):
        for foreign in (
            replace(self.context, actor_subject_id="other"),
            replace(self.context, actor_subject_id="other", owner_subject_id="other"),
        ):
            with self.assertRaises(OwnerTruthDerivedMemoryAccessDenied):
                require_owner_truth_derived_memory_access(store=self.store, context=foreign)
        with self.uow():
            self.store.owner_truth_projection_rights_repository().record(
                context=self.context,
                command=OwnerTruthProjectionRightsRevisionCommand(
                    command_id="revoke", authority_epoch=0, expected_revision=0,
                    state=ProjectionRightsState.REVOKED, event_hash="b" * 64,
                ),
            )
        with self.assertRaises(OwnerTruthDerivedMemoryAccessDenied):
            require_owner_truth_derived_memory_access(store=self.store, context=self.context)

    def fixture(self):
        # Reuse the migration smoke fixture. The connection only targets the
        # per-test database created above, never a configured application DSN.
        script = Path(__file__).resolve().parents[1] / "scripts" / (
            "backend-owner-truth-memory-search-projection-postgres-smoke.py"
        )
        return runpy.run_path(str(script))

    def seed(self, text):
        return self.fixture()["seed_current_memory"](
            self.writer.info.dsn, vault_id=self.context.vault_id,
            owner_subject_id=self.context.owner_subject_id,
            memory_kind="knowledge", content={"claim": text, "tags": []},
            content_schema_version="owner-truth-v1", create_vault=False,
        )

    def publish(self):
        with self.uow():
            memory = self.store.owner_truth_memory_projection_repository()
            search = self.store.owner_truth_memory_search_document_projection_repository()
            snapshot = memory.rebuild(context=self.context).snapshot
            documents = search.rebuild(context=self.context).projection
            self.assertEqual(documents.checkpoint, snapshot["checkpoint"])
        with self.uow():
            self.assertEqual(
                self.store.owner_truth_memory_projection_repository().read(context=self.context),
                snapshot,
            )
            self.assertEqual(
                self.store.owner_truth_memory_search_document_projection_repository().read(
                    context=self.context
                ), documents,
            )
        return documents

    def row_versions(self, memory_id):
        return tuple(
            self.writer.execute(
                sql.SQL("SELECT xmin::text FROM owner_truth.{} WHERE memory_id=%s")
                .format(sql.Identifier(table)), (memory_id,),
            ).fetchone()
            for table in ("memory_projection_entries", "search_documents")
        )

    def test_append_preserves_identical_rows_and_repair_replaces_changed_text(self):
        first, version, _ = self.seed("第一条独立测试记录。")
        self.publish()
        versions = self.row_versions(first)
        self.assertNotIn(None, versions)
        self.seed("另一项不同事实。")
        current = self.publish()
        self.assertEqual(len(current.documents), 2)
        self.assertEqual(versions, self.row_versions(first))
        self.writer.execute(
            "UPDATE owner_truth.search_documents SET search_text='stale' WHERE memory_version_id=%s",
            (version,),
        )
        with self.uow():
            self.assertIsNone(
                self.store.owner_truth_memory_search_document_projection_repository().read(
                    context=self.context
                )
            )
        self.assertEqual(self.publish(), current)
        self.writer.execute("UPDATE owner_truth.memories SET status='redacted' WHERE id=%s", (first,))
        self.assertEqual(len(self.publish().documents), 1)
        self.assertEqual(self.row_versions(first), (None, None))

    def test_rebuild_cascades_checkpoint_bound_vectors_and_jobs(self):
        first, version, _ = self.seed("保留的事实。")
        other, job_version, _ = self.seed("需要建立索引的材料。")
        self.publish()
        for table, item, columns, values in (
            ("search_document_embeddings", version, "embedding", "'[1,0]'::vector"),
            ("search_document_embedding_jobs", job_version, "owner_subject_id,state", "c.owner_subject_id,'queued'"),
        ):
            inserted = self.writer.execute(
                sql.SQL("""
                    INSERT INTO owner_truth.{} (
                        vault_id,authority_epoch,memory_version_id,content_hash,
                        source_projection_checkpoint,embedding_model_id,
                        embedding_model_version,embedding_dimensions,{}
                    )
                    SELECT d.vault_id,d.authority_epoch,d.memory_version_id,d.content_hash,
                           c.source_projection_checkpoint,'synthetic','test',2,{}
                    FROM owner_truth.search_documents d JOIN owner_truth.search_document_checkpoints c
                      USING (vault_id, authority_epoch)
                    WHERE d.memory_version_id=%s
                """).format(sql.Identifier(table), sql.SQL(columns), sql.SQL(values)), (item,),
            )
            self.assertEqual(inserted.rowcount, 1)
        self.seed("新的测试事实。")
        self.assertEqual(len(self.publish().documents), 3)
        for table in ("search_document_embeddings", "search_document_embedding_jobs"):
            count = self.writer.execute(
                sql.SQL("SELECT count(*) FROM owner_truth.{}").format(sql.Identifier(table))
            ).fetchone()[0]
            self.assertEqual(count, 0)
        for mid in (first, other):
            self.assertNotIn(None, self.row_versions(mid))

    def test_revoked_evidence_blocks_publication_with_no_stale_read(self):
        self.seed("撤回前的事实。")
        self.publish()
        self.writer.execute("UPDATE owner_truth.sources SET state='redacted'")
        with self.assertRaises(OwnerTruthMemoryProjectionEvidenceUnavailable):
            with self.uow():
                self.store.owner_truth_memory_projection_repository().rebuild(context=self.context)
        with self.uow():
            self.assertIsNone(
                self.store.owner_truth_memory_search_document_projection_repository().read(
                    context=self.context
                )
            )

    def test_rollback_cannot_publish_partial_replacement(self):
        old, _, _ = self.seed("此前已生效的事实。")
        self.publish()
        prior = self.row_versions(old)
        new, _, _ = self.seed("未完成发布的新事实。")
        with self.assertRaisesRegex(RuntimeError, "injected"):
            with self.uow():
                self.store.owner_truth_memory_projection_repository().rebuild(context=self.context)
                self.store.owner_truth_memory_search_document_projection_repository().rebuild(
                    context=self.context
                )
                raise RuntimeError("injected rollback")
        self.assertEqual(prior, self.row_versions(old))
        self.assertEqual(self.row_versions(new), (None, None))
        with self.uow():
            self.assertIsNone(
                self.store.owner_truth_memory_search_document_projection_repository().read(
                    context=self.context
                )
            )
        self.assertEqual(len(self.publish().documents), 2)

    def test_new_version_replaces_old_document_and_redacting_all_clears_index(self):
        first, old_version, _ = self.seed("旧版地点是三楼。")
        other, _, _ = self.seed("另一个独立事实。")
        self.publish()
        unchanged = self.row_versions(other)
        version = str(uuid4())
        text = "新版地点是五楼。"
        digest = self.fixture()["canonical_hash"]({"claim": text, "tags": []})
        with self.writer.transaction():
            self.writer.execute(
                "UPDATE owner_truth.memory_versions SET is_current=false WHERE id=%s",
                (old_version,),
            )
            self.writer.execute(
                """
                INSERT INTO owner_truth.memory_versions (
                    id,vault_id,memory_id,version_number,is_current,schema_version,
                    content_hash,payload,source_id,source_version,supersedes_version_id
                )
                SELECT %s,vault_id,memory_id,2,true,schema_version,%s,
                       jsonb_set(payload,'{content,claim}',to_jsonb(%s::text)),source_id,source_version,id
                FROM owner_truth.memory_versions WHERE id=%s
                """, (version, digest, text, old_version),
            )
            self.writer.execute(
                "UPDATE owner_truth.memories SET content_hash=%s WHERE id=%s", (digest, first),
            )
        docs = self.publish().documents
        self.assertEqual(len(docs), 2)
        self.assertNotIn(old_version, {doc.memory_version_id for doc in docs})
        current = next(doc for doc in docs if doc.memory_id == first)
        self.assertEqual(current.memory_version_id, version)
        self.assertIn("五楼", current.search_text)
        self.assertNotIn("三楼", current.search_text)
        self.assertEqual(self.row_versions(other), unchanged)
        self.writer.execute("UPDATE owner_truth.memories SET status='redacted'")
        self.assertFalse(self.publish().documents)
        for mid in (first, other):
            self.assertEqual(self.row_versions(mid), (None, None))

    def test_revision_cannot_advance_between_input_read_and_publication(self):
        mid, _, _ = self.seed("不能沿用已经移除的内容。")
        self.publish()
        blocked = []

        def change_current_state():
            with self.writer.transaction():
                # Acquire the same revision lock as formal activation. NOWAIT
                # makes an unexpected interleaving fail without a sleep.
                self.writer.execute(
                    "SELECT revision FROM owner_truth.memory_revisions "
                    "WHERE vault_id=%s FOR UPDATE NOWAIT", (self.context.vault_id,),
                )
                self.writer.execute(
                    "UPDATE owner_truth.memories SET status='redacted' WHERE id=%s", (mid,),
                )
                self.writer.execute(
                    "UPDATE owner_truth.memory_revisions SET revision=revision+1 WHERE vault_id=%s",
                    (self.context.vault_id,),
                )

        with self.uow():
            repo = self.store.owner_truth_memory_projection_repository()
            original = repo._load_current_inputs

            def after_read(*args, **kwargs):
                inputs = original(*args, **kwargs)
                try:
                    change_current_state()
                except psycopg.errors.LockNotAvailable:
                    blocked.append(True)
                return inputs

            with patch.object(repo, "_load_current_inputs", after_read):
                repo.rebuild(context=self.context)
        published = self.writer.execute(
            """
            SELECT c.state, c.memory_revision, r.revision, m.status
            FROM owner_truth.memory_projection_checkpoints c
            JOIN owner_truth.memory_revisions r USING (vault_id)
            JOIN owner_truth.memory_projection_entries e USING (vault_id,authority_epoch)
            JOIN owner_truth.memories m ON m.id=e.memory_id AND m.vault_id=e.vault_id
            WHERE e.memory_id=%s
            """, (mid,),
        ).fetchone()
        self.assertEqual(published, ("ready", 0, 0, "active"))
        self.assertEqual(blocked, [True])
        change_current_state()
        with self.uow():
            stale = self.store.owner_truth_memory_projection_repository().read(context=self.context)
            self.assertEqual(stale["state"], "rebuilding")
            self.assertEqual(stale["entries"], [])
            self.assertIsNone(stale["checkpoint"])
        self.assertFalse(self.publish().documents)
        self.assertEqual(self.row_versions(mid), (None, None))
