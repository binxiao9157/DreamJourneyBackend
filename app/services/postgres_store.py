from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import json
from math import ceil
import secrets
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional
import uuid

from psycopg.types.json import Jsonb

from app.db.migrator import PostgresMigrator, default_migrations_dir
from app.db.pool import ConnectionPoolExhausted, FactoryConnectionPool, PsycopgConnectionPool
from app.db.readiness import PostgresReadinessProbe
from app.db.uow import DatabaseUnitOfWork, UnitOfWorkMetrics
from app.db.async_uow import AsyncRequestUnitOfWork
from app.observability.events import (
    EvidenceEventConflict,
    canonicalize_evidence_event,
    hash_evidence_identifier,
    normalize_evidence_timestamp,
    normalize_machine_code,
    normalize_retention_class,
)
from app.observability.operation_metrics import summarize_operation_metrics
from app.services.user_identity import stable_user_id
from app.services.echo_delayed_reply_effects import (
    ECHO_DELAYED_REPLY_SCHEMA_VERSION,
    EchoDelayedReplyCompletion,
    EchoDelayedReplySnapshot,
)
from app.services.knowledge_store import (
    KB_OPERATION_ARCHIVE_DELETE,
    KB_OPERATION_MUTATION,
    KnowledgeRevisionConflict,
    apply_kb_mutation_v2,
    compact_knowledge_operation_receipt_result,
    is_compact_knowledge_operation_receipt_result,
    knowledge_operation_payload_fingerprint,
    normalize_kb_mutation_v2,
    rebuild_compact_knowledge_operation_result,
    verify_knowledge_operation_receipt,
)
from app.services.knowledge_privacy_maintenance import (
    KnowledgePrivacyMetadataError,
    canonical_receipt_payload_hash,
    canonicalize_persisted_knowledge_graph,
    canonicalize_persisted_knowledge_mutation,
    canonicalize_persisted_receipt_result,
)
from app.services.knowledge_receipt_maintenance import (
    compact_persisted_knowledge_receipt_result,
)
from app.services.data_rights_contract import (
    DataRightsCommandConflict,
    DataRightsExecutionConflict,
    DataRightsRequest,
    EXECUTION_OUTCOMES,
    aggregate_data_rights_status,
)
from app.services.data_rights_external_effect_receipts import (
    DataRightsExternalEffectReceipt,
    receipt_from_persistence,
)
from app.services.account_deletion_state import (
    account_purge_block_reason,
    account_restore_block_reason,
    guard_account_upsert,
)
from app.services.account_deletion_receipts import (
    account_purge_subject_hash,
    build_account_purge_receipt,
)
from app.services.voice_profile_creation_quota import (
    VOICE_PROFILE_CREATION_LIMIT,
    VoiceProfileCreationCommandConflict,
    VoiceProfileCreationLimitReached,
    voice_profile_creation_quota_payload,
    voice_profile_creation_receipt_id,
    voice_profile_creation_reservation_payload,
)
from app.services.data_rights_module_inventory import record_terminal_cleanup_plan
from app.services.owner_truth_data_rights import (
    count_owner_truth_data_rights_records,
    read_owner_truth_data_rights_records,
)
from app.services.archive_store import (
    ArchiveItemDeletionForbidden,
    ArchiveItemNotFound,
    ArchiveItemOwnershipConflict,
    ResourceOwnershipConflict,
    ResourceVersionConflict,
    is_sealed_time_letter,
)
from app.domain.owner_truth.source_commands import (
    OwnerTruthSourceAuthorityEpochConflict,
    OwnerTruthSourceCommandConflict,
    OwnerTruthSourceCommandResult,
    OwnerTruthSourceVersionConflict,
    OwnerTruthSourceWriteRecord,
)
from app.async_effects.lease_repository import PostgresAsyncEffectLeaseRepository
from app.async_effects.repository import PostgresEffectKernelRepository
from app.async_effects.scheduler_repository import PostgresAsyncEffectSchedulerLeaseRepository
from app.async_effects.consumer_repository import PostgresAsyncEffectConsumerRepository
from app.async_effects.provider_effect_repository import PostgresProviderEffectRepository
from app.async_effects.dead_letter_repository import PostgresAsyncEffectDeadLetterRepository
from app.async_effects.dead_letter_replay_repository import (
    PostgresAsyncEffectDeadLetterReplayRequestRepository,
)
from app.async_effects.worker_loss_observation_repository import (
    PostgresAsyncEffectWorkerLossObservationRepository,
)
from app.async_effects.business_message_projection_repository import (
    PostgresBusinessMessageProjectionRepository,
)
from app.async_effects.business_message_projection_request_repository import (
    PostgresBusinessMessageProjectionRequestRepository,
)
from app.async_effects.legacy_identity_inbox_bridge import (
    PostgresLegacyInboxAccountResolver,
)
from app.async_effects.owner_inbox_account_resolver import (
    PostgresOwnerInboxAccountResolver,
)
from app.async_effects.target_admission import (
    PostgresOwnerTruthMemoryProjectionTargetAdmissionRepository,
    PostgresOwnerTruthSourceTargetAdmissionRepository,
)
from app.services.owner_truth_candidate_extraction import (
    PostgresOwnerTruthCandidateExtractionInputRepository,
    PostgresOwnerTruthCandidateExtractionRepository,
)
from app.services.owner_truth_live_long_memory import (
    PostgresLiveLongMemoryRepository,
)
from app.services.owner_truth_media_source_object import (
    OwnerTruthMediaIngestionError,
    PostgresOwnerTruthMediaSourceObjectRepository,
)
from app.services.owner_truth_candidate_review import (
    PostgresOwnerTruthCandidateReviewRepository,
)
from app.services.owner_truth_formal_memory import (
    PostgresOwnerTruthFormalMemoryRepository,
)
from app.services.narrative_project import PostgresNarrativeRepository
from app.services.owner_truth_source_records import (
    PostgresOwnerTruthSourceRecordRepository,
)
from app.services.publication_authority import (
    PostgresPublicationAuthorityRepository,
)
from app.services.publication_visitor_access import (
    PostgresPublicationVisitorAccessRepository,
)
from app.services.publication_lifecycle_execution import (
    PostgresPublicationLifecycleExecutionRepository,
)
from app.services.publication_external_cleanup import (
    PostgresPublicationExternalCleanupRepository,
)
from app.services.owner_truth_memory_projection import (
    PostgresOwnerTruthMemoryProjectionRepository,
)
from app.services.owner_truth_source_projection_rebuild_request import (
    PostgresOwnerTruthSourceProjectionRebuildRequestRepository,
)
from app.services.owner_truth_thread_summary_projection import (
    PostgresOwnerTruthThreadSummaryProjectionRepository,
)
from app.services.owner_truth_projection_rights import (
    PostgresOwnerTruthProjectionRightsRepository,
)
from app.services.owner_truth_memory_search_projection import (
    PostgresOwnerTruthMemorySearchDocumentProjectionRepository,
)
from app.services.owner_truth_answer_citation import (
    PostgresOwnerTruthAnswerCitationRepository,
)
from app.services.owner_truth_answer_feedback import (
    PostgresOwnerTruthAnswerFeedbackRepository,
)
from app.services.in_app_message_center import PostgresInAppMessageCenterRepository
from app.services.owner_truth_knowledge_dimension_confirmation import (
    PostgresOwnerTruthKnowledgeDimensionConfirmationRepository,
)
from app.services.owner_truth_saved_continuation import (
    PostgresOwnerTruthSavedContinuationCueRepository,
)
from app.services.owner_truth_knowledge_recommendation_activation import (
    PostgresOwnerTruthKnowledgeRecommendationActivationRepository,
)
from app.services.owner_truth_knowledge_recommendation_feedback import (
    PostgresOwnerTruthKnowledgeRecommendationFeedbackRepository,
)
from app.services.owner_truth_thread_preferences import (
    PostgresOwnerTruthThreadPreferenceRepository,
)
from app.services.owner_truth_interview_decision_audit import (
    PostgresOwnerTruthInterviewDecisionAuditRepository,
)
from app.services.owner_truth_correction_request import (
    PostgresOwnerTruthCorrectionRequestRepository,
)
from app.services.owner_truth_legacy_migration import (
    PostgresOwnerTruthLegacyMigrationRepository,
)
from app.services.owner_truth_legacy_backfill import (
    PostgresOwnerTruthLegacyBackfillRepository,
)
from app.services.owner_truth_b_migration_dry_run import (
    PostgresOwnerTruthBMigrationDryRunRepository,
)
from app.services.owner_truth_b_migration_execution import (
    PostgresOwnerTruthBMigrationExecutionRepository,
)
from app.services.owner_truth_legacy_tail_shadow import (
    PostgresOwnerTruthLegacyTailShadowRepository,
)
from app.services.owner_truth_migration_parity_shadow import (
    PostgresOwnerTruthMigrationParityShadowRepository,
)
from app.services.owner_truth_conversation import (
    PostgresOwnerTruthConversationRepository,
)
from app.services.owner_truth_echo_conversation_context import (
    PostgresOwnerTruthEchoConversationContextRepository,
)
from app.services.owner_truth_interview_candidate_proposal import (
    PostgresOwnerTruthInterviewCandidateProposalRepository,
)
from app.services.owner_truth_interview_candidate_review import (
    PostgresOwnerTruthInterviewCandidateReviewRepository,
)
from app.services.owner_truth_interview_candidate_batch_decision import (
    PostgresOwnerTruthInterviewCandidateBatchDecisionRepository,
)


class PostgresStore:
    _RESOURCE_AUTHORITY_TABLES = {
        "archiveItem": "archive_items",
        "digitalHumanSession": "digital_human_sessions",
        "familyMember": "family_members",
        "mailboxLetter": "mailbox_letters",
        "voiceProfile": "voice_profiles",
    }
    def __init__(
        self,
        dsn: str = None,
        connection_factory: Callable[[], Any] = None,
        pool: Any = None,
        pool_min_size: int = 1,
        pool_max_size: int = 10,
        pool_timeout_seconds: float = 5.0,
    ):
        self.dsn = dsn
        self._connection_factory = connection_factory
        if pool is not None:
            self._pool = pool
        elif connection_factory is not None:
            self._pool = FactoryConnectionPool(connection_factory)
        else:
            self._pool = PsycopgConnectionPool(
                dsn,
                min_size=pool_min_size,
                max_size=pool_max_size,
                timeout_seconds=pool_timeout_seconds,
            )
        self._pool_timeout_seconds = max(0.1, pool_timeout_seconds)
        self._uow_metrics = UnitOfWorkMetrics()
        self._current_uow: ContextVar[Optional[DatabaseUnitOfWork]] = ContextVar(
            f"dreamjourney_postgres_uow_{id(self)}",
            default=None,
        )

        self._async_request_uow = AsyncRequestUnitOfWork(
            self._pool, self._uow_metrics, self._current_uow,
            timeout=self._pool_timeout_seconds, concurrency=pool_max_size,
        )

    def async_request_unit_of_work(self, *, correlation_id: str, command_id: str):
        return self._async_request_uow.open(correlation_id=correlation_id, command_id=command_id)

    def open_pool(self, *, wait: bool = True) -> None:
        self._pool.open(wait=wait)

    def close_pool(self) -> None:
        self._pool.close()

    @contextmanager
    def request_unit_of_work(
        self,
        *,
        correlation_id: str,
        command_id: str,
    ):
        existing = self._current_uow.get()
        if existing is not None:
            try:
                yield existing
            except Exception:
                existing.mark_rollback("nestedWorkUnitFailure")
                raise
            return
        candidate = DatabaseUnitOfWork(
            self._pool,
            self._uow_metrics,
            correlation_id=correlation_id,
            command_id=command_id,
            checkout_timeout_seconds=self._pool_timeout_seconds,
        )
        with candidate as active:
            token = self._current_uow.set(active)
            try:
                yield active
            finally:
                self._current_uow.reset(token)

    @contextmanager
    def detached_background_context(self):
        """Detach a background job from an inherited request transaction.

        Starlette background tasks may inherit the request ContextVar after
        the request Unit of Work has already returned its connection. Clearing
        it lets each repository operation establish its intended job boundary
        instead of attempting to reuse that closed transaction.
        """

        token = self._current_uow.set(None)
        try:
            yield
        finally:
            self._current_uow.reset(token)

    def uow_metrics(self) -> Dict[str, Any]:
        return {
            **self._uow_metrics.snapshot(),
            "pool": self._pool.stats(),
        }

    def effect_kernel_repository(self) -> PostgresEffectKernelRepository:
        """Return a writer bound to the active request/job Unit of Work.

        The effect kernel has no independent commit path. Future aggregate
        commands must call this only while their aggregate transaction is open.
        """

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("async effect kernel requires an active unit of work")
        return PostgresEffectKernelRepository(active.connection)

    def async_effect_lease_repository(self) -> PostgresAsyncEffectLeaseRepository:
        """Return the worker lease writer bound to the active request/job UoW."""

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("async effect worker lease requires an active unit of work")
        return PostgresAsyncEffectLeaseRepository(active.connection)

    def async_effect_scheduler_repository(self) -> PostgresAsyncEffectSchedulerLeaseRepository:
        """Return scheduler lease coordination bound to the active UoW."""

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("async effect scheduler lease requires an active unit of work")
        return PostgresAsyncEffectSchedulerLeaseRepository(active.connection)

    def async_effect_consumer_repository(self) -> PostgresAsyncEffectConsumerRepository:
        """Return the synthetic Consumer Inbox writer bound to the active UoW."""

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("async effect consumer requires an active unit of work")
        return PostgresAsyncEffectConsumerRepository(active.connection)

    def provider_effect_repository(self) -> PostgresProviderEffectRepository:
        """Return append-only Provider evidence persistence in the active UoW.

        This port records value-free provider observations only. It never
        invokes a provider, starts a worker, or owns a commit boundary.
        """

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("provider effect persistence requires an active unit of work")
        return PostgresProviderEffectRepository(active.connection)

    def async_effect_dead_letter_repository(self) -> PostgresAsyncEffectDeadLetterRepository:
        """Return durable dead-letter admission persistence in the active UoW.

        This boundary persists only terminal, value-free dead-letter evidence.
        It does not re-enqueue a job, start a worker, or invoke a Provider.
        """

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("async effect dead-letter persistence requires an active unit of work")
        return PostgresAsyncEffectDeadLetterRepository(active.connection)

    def async_effect_dead_letter_replay_request_repository(
        self,
    ) -> PostgresAsyncEffectDeadLetterReplayRequestRepository:
        """Return inert dead-letter replay authority persistence in the active UoW.

        This port records a restore-fenced authorization receipt only. It does
        not requeue a terminal job, start a worker, or call a Provider.
        """

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("async effect dead-letter replay persistence requires an active unit of work")
        return PostgresAsyncEffectDeadLetterReplayRequestRepository(active.connection)

    def async_effect_worker_loss_observation_repository(
        self,
    ) -> PostgresAsyncEffectWorkerLossObservationRepository:
        """Return append-only, value-free worker-loss evidence persistence.

        The repository records only expired-lease aggregate evidence. It cannot
        claim/requeue a job, change a job attempt, or invoke a Provider.
        """

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("async effect worker-loss evidence requires an active unit of work")
        return PostgresAsyncEffectWorkerLossObservationRepository(active.connection)

    def async_effect_business_message_projection_repository(
        self,
    ) -> PostgresBusinessMessageProjectionRepository:
        """Return inert internal message projection persistence in the active UoW.

        This writes only an append-only, metadata-only shadow. It does not
        replace mailbox_letters, make a public message visible, dispatch a
        notification, or authorize an inbox relationship.
        """

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("business message projection persistence requires an active unit of work")
        return PostgresBusinessMessageProjectionRepository(active.connection)

    def async_effect_business_message_projection_request_repository(
        self,
    ) -> PostgresBusinessMessageProjectionRequestRepository:
        """Return immutable private input for the default-disabled message worker.

        This input is metadata-only and binds a completed business receipt to
        one explicit inbox snapshot. It never exposes a message body, writes
        the legacy mailbox, or invokes local/APNs notification delivery.
        """

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("business message projection request persistence requires an active unit of work")
        return PostgresBusinessMessageProjectionRequestRepository(active.connection)

    def in_app_message_center_repository(self) -> PostgresInAppMessageCenterRepository:
        """Return the principal-scoped message lifecycle port in this UoW."""

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("in-app message center requires an active unit of work")
        return PostgresInAppMessageCenterRepository(active.connection)

    def async_effect_legacy_inbox_account_resolver(
        self,
    ) -> PostgresLegacyInboxAccountResolver:
        """Resolve only an already-verified V4 legacy inbox bridge in this UoW.

        This is a read-only migration boundary. It neither claims a legacy
        alias nor treats a relationship or a resolver result as resource
        authorization.
        """

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("legacy inbox account resolution requires an active unit of work")
        return PostgresLegacyInboxAccountResolver(active.connection)

    def async_effect_owner_inbox_account_resolver(
        self,
    ) -> PostgresOwnerInboxAccountResolver:
        """Resolve a canonical Owner inbox, with verified legacy fallback."""

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("owner inbox account resolution requires an active unit of work")
        return PostgresOwnerInboxAccountResolver(active.connection)

    def owner_truth_source_target_admission_repository(
        self,
    ) -> PostgresOwnerTruthSourceTargetAdmissionRepository:
        """Return the execution-time Source target guard bound to the active UoW."""

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("async effect target admission requires an active unit of work")
        return PostgresOwnerTruthSourceTargetAdmissionRepository(active.connection)

    def owner_truth_media_source_object_repository(
        self,
    ) -> PostgresOwnerTruthMediaSourceObjectRepository:
        """Return the private Stage 2 media object writer in the active UoW."""

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("owner truth media source object requires an active unit of work")
        return PostgresOwnerTruthMediaSourceObjectRepository(active.connection)

    def owner_truth_memory_projection_target_admission_repository(
        self,
    ) -> PostgresOwnerTruthMemoryProjectionTargetAdmissionRepository:
        """Return the live MemoryVersion guard for a projection rebuild job."""

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("projection rebuild target admission requires an active unit of work")
        return PostgresOwnerTruthMemoryProjectionTargetAdmissionRepository(active.connection)

    def owner_truth_candidate_extraction_repository(
        self,
    ) -> PostgresOwnerTruthCandidateExtractionRepository:
        """Return pending Candidate persistence bound to the active Owner Truth UoW."""

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("owner truth candidate extraction requires an active unit of work")
        return PostgresOwnerTruthCandidateExtractionRepository(active.connection)

    def owner_truth_live_topic_repository(self):
        from app.services.owner_truth_live_topics import PostgresLiveTopicRepository
        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("Live topics require an active unit of work")
        return PostgresLiveTopicRepository(active.connection)

    def owner_truth_live_recovery_repository(self):
        from app.services.owner_truth_live_recovery import PostgresLiveRecoveryRepository
        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("Live recovery requires an active unit of work")
        return PostgresLiveRecoveryRepository(active.connection)

    def owner_truth_live_long_memory_repository(
        self,
    ) -> PostgresLiveLongMemoryRepository:
        """Return the durable private Live organization ledger in the active UoW."""

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("Live long-memory coordination requires an active unit of work")
        return PostgresLiveLongMemoryRepository(active.connection)

    def owner_truth_candidate_extraction_input_repository(
        self,
    ) -> PostgresOwnerTruthCandidateExtractionInputRepository:
        """Read private Source text only while a candidate worker UoW is open."""

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("owner truth candidate extraction input requires an active unit of work")
        return PostgresOwnerTruthCandidateExtractionInputRepository(active.connection)

    def owner_truth_candidate_review_repository(
        self,
    ) -> PostgresOwnerTruthCandidateReviewRepository:
        """Return the Owner-only Candidate decision port bound to the active UoW."""

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("owner truth candidate review requires an active unit of work")
        return PostgresOwnerTruthCandidateReviewRepository(active.connection)

    def owner_truth_formal_memory_repository(
        self,
    ) -> PostgresOwnerTruthFormalMemoryRepository:
        """Return the Owner-only formal-memory reader/writer in this UoW."""

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("owner truth formal memory requires an active unit of work")
        return PostgresOwnerTruthFormalMemoryRepository(active.connection)

    def owner_truth_biography_repository(self):
        from app.services.owner_truth_biography import PostgresBiographyRepository
        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("biography repository requires an active unit of work")
        return PostgresBiographyRepository(active.connection)

    def narrative_repository(self) -> PostgresNarrativeRepository:
        """Return the narrative repository bound to the active request/worker UoW."""

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("narrative repository requires an active unit of work")
        return PostgresNarrativeRepository(active.connection)

    def owner_truth_source_record_repository(
        self,
    ) -> PostgresOwnerTruthSourceRecordRepository:
        """Return the Owner-only immutable Source record reader in this UoW."""

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("owner truth Source record read requires an active unit of work")
        return PostgresOwnerTruthSourceRecordRepository(active.connection)

    def publication_authority_repository(
        self,
    ) -> PostgresPublicationAuthorityRepository:
        """Return the M2 Owner writer only while its request UoW is active."""

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("publication authority requires an active unit of work")
        return PostgresPublicationAuthorityRepository(active.connection)

    def publication_visitor_access_repository(
        self,
    ) -> PostgresPublicationVisitorAccessRepository:
        """Return the default-off ShareGrant port bound to the active UoW."""

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("publication visitor access requires an active unit of work")
        return PostgresPublicationVisitorAccessRepository(active.connection)

    def publication_lifecycle_execution_repository(
        self,
    ) -> PostgresPublicationLifecycleExecutionRepository:
        """Return publication access-deny execution bound to the active UoW."""

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("publication lifecycle execution requires an active unit of work")
        return PostgresPublicationLifecycleExecutionRepository(active.connection)

    def publication_external_cleanup_repository(
        self,
    ) -> PostgresPublicationExternalCleanupRepository:
        """Return the default-off lifecycle cleanup receipt port inside a UoW."""

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("publication external cleanup requires an active unit of work")
        return PostgresPublicationExternalCleanupRepository(active.connection)

    def effect_kernel_repository(self) -> PostgresEffectKernelRepository:
        """Return the generic effect writer while the caller owns a UoW."""

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("async effect kernel requires an active unit of work")
        return PostgresEffectKernelRepository(active.connection)

    def provider_effect_repository(self) -> PostgresProviderEffectRepository:
        """Return the generic provider receipt writer while a UoW is active."""

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("provider effect repository requires an active unit of work")
        return PostgresProviderEffectRepository(active.connection)

    def owner_truth_memory_projection_repository(
        self,
    ) -> PostgresOwnerTruthMemoryProjectionRepository:
        """Return the default-off Owner Truth compatibility projector port."""

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("owner truth memory projection requires an active unit of work")
        return PostgresOwnerTruthMemoryProjectionRepository(active.connection)

    def owner_truth_source_projection_rebuild_request_repository(
        self,
    ) -> PostgresOwnerTruthSourceProjectionRebuildRequestRepository:
        """Return source-triggered projection recovery coordination in the UoW."""

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError(
                "source projection rebuild recovery requires an active unit of work"
            )
        return PostgresOwnerTruthSourceProjectionRebuildRequestRepository(
            active.connection
        )

    def owner_truth_projection_rights_repository(
        self,
    ) -> PostgresOwnerTruthProjectionRightsRepository:
        """Return the internal Vault rights-fence port bound to the active UoW."""

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("owner truth projection rights require an active unit of work")
        return PostgresOwnerTruthProjectionRightsRepository(active.connection)

    def owner_truth_memory_search_document_projection_repository(
        self,
    ) -> PostgresOwnerTruthMemorySearchDocumentProjectionRepository:
        """Return private SearchDocument projection persistence in the active UoW."""

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError(
                "owner truth memory search document projection requires an active unit of work"
            )
        return PostgresOwnerTruthMemorySearchDocumentProjectionRepository(
            active.connection,
            PostgresOwnerTruthMemoryProjectionRepository(active.connection),
        )

    def owner_truth_memory_search_hybrid_repository(self):
        """Return the same-PostgreSQL pgvector read port in the active UoW.

        This port has no provider credentials and cannot enable semantic
        retrieval on its own.  The read service only reaches it after an
        explicitly injected, privacy-reviewed embedding provider succeeds.
        """

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("owner truth hybrid search requires an active unit of work")
        from app.services.owner_truth_memory_search_hybrid import (
            PostgresOwnerTruthMemorySearchHybridRepository,
        )

        return PostgresOwnerTruthMemorySearchHybridRepository(active.connection)

    def owner_truth_memory_search_embedding_repository(self):
        """Return private derived-vector task persistence in the active UoW."""

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("owner truth embedding backfill requires an active unit of work")
        from app.services.owner_truth_memory_search_embedding_backfill import (
            PostgresOwnerTruthMemorySearchEmbeddingRepository,
        )

        return PostgresOwnerTruthMemorySearchEmbeddingRepository(active.connection)

    def owner_truth_answer_citation_repository(
        self,
    ) -> PostgresOwnerTruthAnswerCitationRepository:
        """Return QA-only Answer/Citation persistence bound to the active UoW."""

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("owner truth answer citation requires an active unit of work")
        return PostgresOwnerTruthAnswerCitationRepository(active.connection)

    def owner_truth_answer_feedback_repository(
        self,
    ) -> PostgresOwnerTruthAnswerFeedbackRepository:
        """Return QA-only Owner answer-feedback persistence in the active UoW."""

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("owner truth answer feedback requires an active unit of work")
        return PostgresOwnerTruthAnswerFeedbackRepository(active.connection)

    def owner_truth_knowledge_dimension_confirmation_repository(
        self,
    ) -> PostgresOwnerTruthKnowledgeDimensionConfirmationRepository:
        """Return QA-only dimension confirmation persistence in the active UoW."""

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError(
                "knowledge dimension confirmation requires an active unit of work"
            )
        return PostgresOwnerTruthKnowledgeDimensionConfirmationRepository(active.connection)

    def owner_truth_saved_continuation_cue_repository(
        self,
    ) -> PostgresOwnerTruthSavedContinuationCueRepository:
        """Return QA-only saved continuation cue persistence in the active UoW."""

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("saved continuation cue requires an active unit of work")
        return PostgresOwnerTruthSavedContinuationCueRepository(active.connection)

    def owner_truth_thread_summary_projection_repository(
        self,
    ) -> PostgresOwnerTruthThreadSummaryProjectionRepository:
        """Return default-off, content-free Thread summary checkpoint persistence."""

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError(
                "thread summary projection requires an active unit of work"
            )
        return PostgresOwnerTruthThreadSummaryProjectionRepository(
            active.connection,
            memory_projection_repository=PostgresOwnerTruthMemoryProjectionRepository(
                active.connection
            ),
            confirmation_repository=(
                PostgresOwnerTruthKnowledgeDimensionConfirmationRepository(
                    active.connection
                )
            ),
            conversation_repository=PostgresOwnerTruthConversationRepository(active.connection),
            continuation_cue_repository=PostgresOwnerTruthSavedContinuationCueRepository(
                active.connection
            ),
        )

    def owner_truth_knowledge_recommendation_activation_repository(
        self,
    ) -> PostgresOwnerTruthKnowledgeRecommendationActivationRepository:
        """Return QA-only recommendation acceptance persistence in the active UoW."""

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("recommendation activation requires an active unit of work")
        return PostgresOwnerTruthKnowledgeRecommendationActivationRepository(active.connection)

    def owner_truth_knowledge_recommendation_feedback_repository(
        self,
    ) -> PostgresOwnerTruthKnowledgeRecommendationFeedbackRepository:
        """Return QA-only recommendation feedback persistence in the active UoW."""

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("recommendation feedback requires an active unit of work")
        return PostgresOwnerTruthKnowledgeRecommendationFeedbackRepository(active.connection)

    def owner_truth_thread_preference_repository(
        self,
    ) -> PostgresOwnerTruthThreadPreferenceRepository:
        """Return Owner-controlled thread preference persistence in the active UoW."""

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("thread preference persistence requires an active unit of work")
        return PostgresOwnerTruthThreadPreferenceRepository(active.connection)

    def owner_truth_interview_decision_audit_repository(
        self,
    ) -> PostgresOwnerTruthInterviewDecisionAuditRepository:
        """Return private value-free interview decision audit persistence in the active UoW."""

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("interview decision audit requires an active unit of work")
        return PostgresOwnerTruthInterviewDecisionAuditRepository(active.connection)

    def owner_truth_correction_request_repository(
        self,
    ) -> PostgresOwnerTruthCorrectionRequestRepository:
        """Return QA-only Answer/Citation correction persistence in the active UoW."""

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("owner truth correction request requires an active unit of work")
        return PostgresOwnerTruthCorrectionRequestRepository(active.connection)

    def owner_truth_legacy_migration_repository(
        self,
    ) -> PostgresOwnerTruthLegacyMigrationRepository:
        """Return the read-only legacy inventory writer in the active UoW."""

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("owner truth legacy migration requires an active unit of work")
        return PostgresOwnerTruthLegacyMigrationRepository(active.connection)

    def owner_truth_legacy_backfill_repository(
        self,
    ) -> PostgresOwnerTruthLegacyBackfillRepository:
        """Return C03's append-only admission-plan writer in the active UoW."""

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("owner truth legacy backfill planning requires an active unit of work")
        return PostgresOwnerTruthLegacyBackfillRepository(active.connection)

    def owner_truth_b_migration_dry_run_repository(
        self,
    ) -> PostgresOwnerTruthBMigrationDryRunRepository:
        """Return B's append-only dry-run report store in the active UoW."""

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("owner truth B migration dry run requires an active unit of work")
        return PostgresOwnerTruthBMigrationDryRunRepository(active.connection)

    def owner_truth_b_migration_execution_repository(
        self,
    ) -> PostgresOwnerTruthBMigrationExecutionRepository:
        """Return B's bounded migration executor in the active UoW."""

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("owner truth B migration execution requires an active unit of work")
        return PostgresOwnerTruthBMigrationExecutionRepository(active.connection)

    def owner_truth_legacy_tail_shadow_repository(
        self,
    ) -> PostgresOwnerTruthLegacyTailShadowRepository:
        """Return C04's append-only shadow writer in the active UoW."""

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("owner truth legacy tail shadow requires an active unit of work")
        return PostgresOwnerTruthLegacyTailShadowRepository(active.connection)

    def owner_truth_migration_parity_shadow_repository(
        self,
    ) -> PostgresOwnerTruthMigrationParityShadowRepository:
        """Return C05's append-only parity evidence writer in the active UoW."""

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("owner truth migration parity shadow requires an active unit of work")
        return PostgresOwnerTruthMigrationParityShadowRepository(active.connection)

    def owner_truth_conversation_repository(
        self,
    ) -> PostgresOwnerTruthConversationRepository:
        """Return M0-A private conversation persistence in the active UoW.

        This port is deliberately not bound to a public route. It stores only
        conversation/session state and cannot promote a message into a Source,
        Candidate, or MemoryVersion.
        """

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("owner truth conversation requires an active unit of work")
        return PostgresOwnerTruthConversationRepository(active.connection)

    def owner_truth_echo_conversation_context_repository(
        self,
    ) -> PostgresOwnerTruthEchoConversationContextRepository:
        """Return bounded private text Echo context inside the active UoW."""

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("owner truth text Echo context requires an active unit of work")
        return PostgresOwnerTruthEchoConversationContextRepository(active.connection)

    def owner_truth_interview_candidate_proposal_repository(
        self,
    ) -> PostgresOwnerTruthInterviewCandidateProposalRepository:
        """Return the acknowledged-review-batch proposal admission port.

        The port can create only a private conversation Source plus a
        default-off candidate-extraction effect. It never creates a Candidate
        decision or promotes a MemoryVersion.
        """

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("interview candidate proposal admission requires an active unit of work")
        return PostgresOwnerTruthInterviewCandidateProposalRepository(active.connection)

    def owner_truth_interview_candidate_review_repository(
        self,
    ) -> PostgresOwnerTruthInterviewCandidateReviewRepository:
        """Return private review-batch Candidate composition in the active UoW.

        This is a value-minimized read model. It groups only pending Candidates
        from an admitted conversation Source and cannot write a decision or a
        MemoryVersion.
        """

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("interview candidate review composition requires an active unit of work")
        return PostgresOwnerTruthInterviewCandidateReviewRepository(active.connection)

    def owner_truth_interview_candidate_batch_decision_repository(
        self,
    ) -> PostgresOwnerTruthInterviewCandidateBatchDecisionRepository:
        """Return private partial-batch acceptance idempotency in the active UoW.

        The repository only records the root command boundary. Per-Candidate
        terminal decisions continue through the existing review repository,
        and no MemoryVersion is activated here.
        """

        active = self._current_uow.get()
        if active is None:
            raise RuntimeError("interview candidate batch decision requires an active unit of work")
        return PostgresOwnerTruthInterviewCandidateBatchDecisionRepository(active.connection)

    def readiness_probe(self) -> Dict[str, str]:
        migrator = PostgresMigrator(
            dsn=self.dsn or "postgres-readiness",
            migrations_dir=default_migrations_dir(),
            build_id="readiness",
        )
        return PostgresReadinessProbe(
            pool=self._pool,
            checkout_timeout_seconds=self._pool_timeout_seconds,
            schema_verifier=migrator.verify_connection,
        ).run()

    def append_evidence_event(
        self,
        event: Dict[str, Any],
        *,
        retention_class: str,
        expires_at_iso: Optional[str],
        legal_hold: bool = False,
    ) -> Dict[str, Any]:
        model, payload, payload_hash = canonicalize_evidence_event(event)
        normalized_retention_class = normalize_retention_class(retention_class)
        expires_at = (
            None
            if not expires_at_iso
            else normalize_evidence_timestamp(expires_at_iso)
        )
        row = self._fetchone(
            """
            INSERT INTO evidence_events (
                event_id, operation_id, event_type, schema_version,
                retention_class, expires_at, legal_hold, payload_hash,
                payload, occurred_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (event_id) DO NOTHING
            RETURNING event_id, payload_hash, retention_class, expires_at, legal_hold
            """,
            (
                model.eventId,
                model.operationId,
                model.type,
                model.schemaVersion,
                normalized_retention_class,
                expires_at,
                bool(legal_hold),
                payload_hash,
                payload,
                model.occurredAt.isoformat(),
            ),
            commit=True,
        )
        outcome = "appended"
        if row is None:
            row = self._fetchone(
                """
                SELECT event_id, payload_hash, retention_class, expires_at, legal_hold
                FROM evidence_events
                WHERE event_id = %s
                """,
                (model.eventId,),
            )
            outcome = "deduplicated"
        if row is None:
            raise RuntimeError("evidence event insert did not produce a receipt")
        stored_expires_at = (
            normalize_evidence_timestamp(self._iso_value(row["expires_at"]))
            if row.get("expires_at") else None
        )
        if any(
            (
                str(row.get("payload_hash") or "") != payload_hash,
                str(row.get("retention_class") or "") != normalized_retention_class,
                stored_expires_at != expires_at,
                bool(row.get("legal_hold")) != bool(legal_hold),
            )
        ):
            raise EvidenceEventConflict(
                "eventId already exists with different payload or retention metadata"
            )
        return {
            "outcome": outcome,
            "eventId": str(row.get("event_id") or model.eventId),
            "payloadHash": payload_hash,
            "retentionClass": normalized_retention_class,
            "expiresAt": expires_at,
            "legalHold": bool(legal_hold),
        }

    @contextmanager
    def incident_operation(self, incident_id: str):
        normalized_incident_id = str(incident_id or "").strip()
        if not normalized_incident_id:
            raise ValueError("incident id is required")
        if self._current_uow.get() is None:
            with self.request_unit_of_work(
                correlation_id=f"incident-{uuid.uuid4().hex}",
                command_id="incidentLifecycle",
            ):
                with self.incident_operation(normalized_incident_id):
                    yield
            return
        self._fetchone(
            "SELECT pg_advisory_xact_lock(hashtext(%s)) AS locked",
            (f"incident:{normalized_incident_id}",),
        )
        yield

    def list_evidence_events(
        self,
        *,
        event_type: Optional[str] = None,
        operation: Optional[str] = None,
        now_iso: Optional[str] = None,
        include_expired: bool = False,
        event_limit: int = 5_000,
    ) -> List[Dict[str, Any]]:
        normalized_event_type = (
            None if event_type is None else normalize_machine_code(event_type)
        )
        normalized_operation = (
            None if operation is None else normalize_machine_code(operation)
        )
        now = self._parse_iso_datetime(
            now_iso or self._now()
        ).astimezone(timezone.utc).isoformat()
        bounded_limit = max(1, min(event_limit, 5_000))
        clauses: list[str] = ["TRUE"]
        params: list[Any] = []
        if not include_expired:
            clauses.append("(legal_hold = TRUE OR expires_at IS NULL OR expires_at > %s)")
            params.append(now)
        if normalized_event_type is not None:
            clauses.append("event_type = %s")
            params.append(normalized_event_type)
        if normalized_operation is not None:
            clauses.append("payload->>'operation' = %s")
            params.append(normalized_operation)
        params.append(bounded_limit)
        rows = self._fetchall(
            f"""
            SELECT event_id, operation_id, event_type, schema_version,
                   retention_class, expires_at, legal_hold, payload_hash,
                   payload, occurred_at, created_at
            FROM evidence_events
            WHERE {' AND '.join(clauses)}
            ORDER BY occurred_at DESC, event_id DESC
            LIMIT %s
            """,
            tuple(params),
        )
        records: List[Dict[str, Any]] = []
        for row in reversed(rows):
            records.append(
                {
                    "eventId": str(row.get("event_id") or ""),
                    "operationId": str(row.get("operation_id") or ""),
                    "eventType": str(row.get("event_type") or ""),
                    "schemaVersion": int(row.get("schema_version") or 1),
                    "retentionClass": str(row.get("retention_class") or ""),
                    "expiresAt": self._iso_value(row.get("expires_at"))
                    if row.get("expires_at") is not None
                    else None,
                    "legalHold": bool(row.get("legal_hold")),
                    "payloadHash": str(row.get("payload_hash") or ""),
                    "payload": deepcopy(row.get("payload") or {}),
                    "occurredAt": self._iso_value(row.get("occurred_at")),
                    "createdAt": self._iso_value(row.get("created_at")),
                }
            )
        return records

    def summarize_evidence_events(
        self,
        *,
        operation: str,
        now_iso: Optional[str] = None,
        event_limit: int = 500,
    ) -> Dict[str, Any]:
        normalized_operation = normalize_machine_code(operation)
        now = self._parse_iso_datetime(now_iso or self._now()).astimezone(timezone.utc).isoformat()
        where_sql = """
            event_type = 'operation'
            AND payload->>'operation' = %s
            AND (legal_hold = TRUE OR expires_at IS NULL OR expires_at > %s)
        """
        aggregate = self._fetchone(
            f"""
            SELECT COUNT(*) AS event_count,
                   MIN(occurred_at) AS window_started_at,
                   MAX(occurred_at) AS window_ended_at
            FROM evidence_events
            WHERE {where_sql}
            """,
            (normalized_operation, now),
        ) or {}
        decision_rows = self._fetchall(
            f"""
            SELECT payload->>'decision' AS value, COUNT(*) AS count
            FROM evidence_events
            WHERE {where_sql}
            GROUP BY payload->>'decision'
            """,
            (normalized_operation, now),
        )
        feature_rows = self._fetchall(
            f"""
            SELECT payload->>'feature' AS value, COUNT(*) AS count
            FROM evidence_events
            WHERE {where_sql}
            GROUP BY payload->>'feature'
            """,
            (normalized_operation, now),
        )
        bounded_limit = max(1, min(event_limit, 500))
        event_rows = self._fetchall(
            f"""
            SELECT payload
            FROM evidence_events
            WHERE {where_sql}
            ORDER BY occurred_at DESC
            LIMIT %s
            """,
            (normalized_operation, now, bounded_limit),
        )
        events = [deepcopy(row["payload"]) for row in reversed(event_rows)]
        return {
            "eventCount": int(aggregate.get("event_count") or 0),
            "decisionCounts": self._evidence_group_counts(decision_rows),
            "featureCounts": self._evidence_group_counts(feature_rows),
            "windowStartedAt": self._iso_value(aggregate.get("window_started_at"))
            if aggregate.get("window_started_at") is not None
            else None,
            "windowEndedAt": self._iso_value(aggregate.get("window_ended_at"))
            if aggregate.get("window_ended_at") is not None
            else None,
            "events": events,
        }

    def summarize_operation_metrics(
        self,
        *,
        expected_routes: Iterable[str] = (),
        now_iso: Optional[str] = None,
        event_limit: int = 5_000,
    ) -> Dict[str, Any]:
        now = self._parse_iso_datetime(now_iso or self._now()).astimezone(timezone.utc).isoformat()
        bounded_limit = max(1, min(event_limit, 5_000))
        rows = self._fetchall(
            """
            SELECT payload
            FROM evidence_events
            WHERE event_type = 'operationMetric'
              AND (legal_hold = TRUE OR expires_at IS NULL OR expires_at > %s)
            ORDER BY occurred_at DESC, event_id DESC
            LIMIT %s
            """,
            (now, bounded_limit),
        )
        return summarize_operation_metrics(
            [deepcopy(row["payload"]) for row in reversed(rows)],
            expected_routes=expected_routes,
        )

    def expire_evidence_events(self, cutoff_iso: str) -> Dict[str, Any]:
        cutoff = normalize_evidence_timestamp(cutoff_iso)
        connection = self._open_connection()
        try:
            with connection.cursor(row_factory=self._dict_row_factory()) as cursor:
                cursor.execute(
                    """
                    SELECT COUNT(*) AS count
                    FROM evidence_events
                    WHERE legal_hold = TRUE AND expires_at IS NOT NULL AND expires_at <= %s
                    """,
                    (cutoff,),
                )
                held_row = cursor.fetchone() or {}
                cursor.execute(
                    """
                    DELETE FROM evidence_events
                    WHERE legal_hold = FALSE AND expires_at IS NOT NULL AND expires_at <= %s
                    RETURNING event_id
                    """,
                    (cutoff,),
                )
                expired_rows = cursor.fetchall()
            self._commit(connection)
        except Exception:
            self._rollback(connection)
            raise
        finally:
            self._close(connection)
        expired_ids = sorted(str(row.get("event_id") or "") for row in expired_rows)
        return {
            "schemaVersion": 1,
            "retentionAction": "expire",
            "cutoff": cutoff,
            "expiredCount": len(expired_ids),
            "heldCount": int(held_row.get("count") or 0),
            "expiredEventIdHashes": [
                hash_evidence_identifier(event_id) for event_id in expired_ids if event_id
            ],
        }

    @staticmethod
    def _evidence_group_counts(rows: List[Dict[str, Any]]) -> Dict[str, int]:
        return dict(
            sorted(
                (
                    str(row.get("value") or "unknown"),
                    int(row.get("count") or 0),
                )
                for row in rows
            )
        )

    def save_auth_session(self, session: Dict[str, Any]) -> Dict[str, Any]:
        item = deepcopy(session)
        row = self._fetchone(
            """
            INSERT INTO auth_sessions (
                id, user_id, access_token_hash, refresh_token_hash, status, payload,
                access_expires_at, refresh_expires_at, created_at, updated_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
            RETURNING payload
            """,
            (
                item["sessionId"],
                item["userId"],
                item["accessTokenHash"],
                item["refreshTokenHash"],
                item["status"],
                item,
                item["accessExpiresAt"],
                item["refreshExpiresAt"],
                item["createdAt"],
            ),
            commit=True,
        )
        return deepcopy(row["payload"])

    @contextmanager
    def auth_user_operation(self, user_id: str):
        normalized_user_id = str(user_id or "").strip()
        if not normalized_user_id:
            raise ValueError("auth user id is required")
        if self._current_uow.get() is None:
            with self.request_unit_of_work(
                correlation_id=f"auth-user-operation-{uuid.uuid4().hex}",
                command_id="authUserOperation",
            ):
                with self.auth_user_operation(normalized_user_id):
                    yield
            return
        active = self._current_uow.get()
        if active is None:  # pragma: no cover - guarded above
            raise RuntimeError("auth user operation requires a unit of work")
        with active.connection.cursor(row_factory=self._dict_row_factory()) as cursor:
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s)) AS locked",
                (f"auth-user:{normalized_user_id}",),
            )
            cursor.fetchone()
        yield

    @contextmanager
    def password_target_operation(
        self,
        target_hash_key_version: str,
        target_hash: str,
    ):
        version = str(target_hash_key_version or "").strip()
        digest = str(target_hash or "").strip()
        if not version or not digest:
            raise ValueError("password target reference is required")
        if self._current_uow.get() is None:
            with self.request_unit_of_work(
                correlation_id=f"password-target-operation-{uuid.uuid4().hex}",
                command_id="passwordTargetOperation",
            ):
                with self.password_target_operation(version, digest):
                    yield
            return
        active = self._current_uow.get()
        if active is None:  # pragma: no cover - guarded above
            raise RuntimeError("password target operation requires a unit of work")
        with active.connection.cursor(row_factory=self._dict_row_factory()) as cursor:
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s)) AS locked",
                (f"password-target:{version}:{digest}",),
            )
            cursor.fetchone()
        yield

    def create_auth_token_family(
        self,
        family: Dict[str, Any],
        session: Dict[str, Any],
        event: Dict[str, Any],
    ) -> Dict[str, Any]:
        if self._current_uow.get() is None:
            with self.request_unit_of_work(
                correlation_id=f"auth-issue-{uuid.uuid4().hex}",
                command_id="createAuthTokenFamily",
            ):
                return self.create_auth_token_family(family, session, event)
        active = self._current_uow.get()
        if active is None:  # pragma: no cover - guarded above
            raise RuntimeError("auth token family creation requires a unit of work")
        family_item = deepcopy(family)
        session_item = deepcopy(session)
        with active.connection.cursor(row_factory=self._dict_row_factory()) as cursor:
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s)) AS locked",
                (f"auth-user:{family_item['userId']}",),
            )
            cursor.fetchone()
            cursor.execute(
                """
                INSERT INTO token_families (
                    id, user_id, status, current_session_version, contract_version,
                    created_at, updated_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    family_item["tokenFamilyId"],
                    family_item["userId"],
                    family_item["status"],
                    family_item["currentSessionVersion"],
                    family_item.get("contractVersion", 1),
                    family_item["createdAt"],
                    family_item["updatedAt"],
                ),
            )
            self._insert_auth_session_cursor(cursor, session_item)
            self._insert_auth_session_event_cursor(cursor, event)
        return deepcopy(session_item)

    def get_auth_session_by_access_token_hash(self, token_hash: str) -> Optional[Dict[str, Any]]:
        row = self._fetchone(
            """
            SELECT a.payload, a.status, a.access_expires_at,
                   a.family_id, a.session_version,
                   COALESCE(f.status, 'legacy') AS family_status
            FROM auth_sessions AS a
            LEFT JOIN token_families AS f ON f.id = a.family_id
            WHERE a.access_token_hash = %s
            """,
            (token_hash,),
        )
        if row is None:
            return None
        item = deepcopy(row["payload"])
        item["status"] = str(row.get("status") or item.get("status") or "invalid")
        item["accessExpiresAt"] = self._iso_value(row.get("access_expires_at"))
        if row.get("family_id") is not None:
            item["tokenFamilyId"] = str(row["family_id"])
            item["sessionVersion"] = int(row.get("session_version") or 0)
            item["familyStatus"] = str(row.get("family_status") or "missing")
        return item

    def get_auth_session_by_refresh_token_hash(self, token_hash: str) -> Optional[Dict[str, Any]]:
        row = self._fetchone(
            """
            SELECT a.payload, a.status, a.refresh_expires_at,
                   a.family_id, a.session_version,
                   COALESCE(f.status, 'legacy') AS family_status
            FROM auth_sessions AS a
            LEFT JOIN token_families AS f ON f.id = a.family_id
            WHERE a.refresh_token_hash = %s
            """,
            (token_hash,),
        )
        if row is None:
            return None
        item = deepcopy(row["payload"])
        item["status"] = str(row.get("status") or item.get("status") or "invalid")
        item["refreshExpiresAt"] = self._iso_value(row.get("refresh_expires_at"))
        if row.get("family_id") is not None:
            item["tokenFamilyId"] = str(row["family_id"])
            item["sessionVersion"] = int(row.get("session_version") or 0)
            item["familyStatus"] = str(row.get("family_status") or "missing")
        return item

    def rotate_auth_session_refresh(
        self,
        refresh_token_hash: str,
        *,
        successor: Dict[str, Any],
        rotated_at_iso: str,
        rotation_receipt_id: str,
        reuse_receipt_id: str,
    ) -> Dict[str, Any]:
        if self._current_uow.get() is None:
            with self.request_unit_of_work(
                correlation_id=f"auth-rotate-{uuid.uuid4().hex}",
                command_id="rotateAuthSessionRefresh",
            ):
                return self.rotate_auth_session_refresh(
                    refresh_token_hash,
                    successor=successor,
                    rotated_at_iso=rotated_at_iso,
                    rotation_receipt_id=rotation_receipt_id,
                    reuse_receipt_id=reuse_receipt_id,
                )
        active = self._current_uow.get()
        if active is None:  # pragma: no cover - guarded above
            raise RuntimeError("auth refresh rotation requires a unit of work")
        with active.connection.cursor(row_factory=self._dict_row_factory()) as cursor:
            cursor.execute(
                """
                SELECT user_id, family_id, payload
                FROM auth_sessions
                WHERE refresh_token_hash = %s
                """,
                (refresh_token_hash,),
            )
            candidate = cursor.fetchone()
            if candidate is None:
                return {"outcome": "invalid"}
            family_id = str(candidate.get("family_id") or "")
            payload = deepcopy(candidate.get("payload") or {})
            if not family_id or int(payload.get("contractVersion") or 1) < 2:
                return {"outcome": "legacyReauthRequired"}
            user_id = str(candidate["user_id"])

            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s)) AS locked",
                (f"auth-user:{user_id}",),
            )
            cursor.fetchone()

            cursor.execute(
                "SELECT payload FROM users WHERE id = %s FOR UPDATE",
                (user_id,),
            )
            account_row = cursor.fetchone()
            account = deepcopy(account_row.get("payload") or {}) if account_row else None
            if account is not None:
                account_state = str(account.get("deletionState") or "active")
                access_state = str(account.get("accessState") or "active")
                account_epoch = int(account.get("authEpoch") or 0)
                session_epoch = int(payload.get("authEpoch") or 0)
                if (
                    account_state != "active"
                    or access_state != "active"
                    or session_epoch != account_epoch
                ):
                    return {"outcome": "accountSuspended"}

            cursor.execute(
                """
                SELECT id, user_id, status, current_session_version
                FROM token_families
                WHERE id = %s
                FOR UPDATE
                """,
                (family_id,),
            )
            family = cursor.fetchone()
            if family is None:
                return {"outcome": "invalid"}
            cursor.execute(
                """
                SELECT id, user_id, family_id, session_version, status,
                       refresh_expires_at, payload
                FROM auth_sessions
                WHERE refresh_token_hash = %s
                FOR UPDATE
                """,
                (refresh_token_hash,),
            )
            row = cursor.fetchone()
            if row is None or str(row.get("family_id") or "") != family_id:
                return {"outcome": "invalid"}
            if str(family.get("user_id") or "") != str(row.get("user_id") or ""):
                return {"outcome": "invalid"}
            if str(row.get("status") or "") == "rotated":
                self._revoke_auth_family_cursor(
                    cursor,
                    family_id=family_id,
                    user_id=str(row["user_id"]),
                    revoked_at_iso=rotated_at_iso,
                    reason="refreshTokenReuse",
                    receipt_id=reuse_receipt_id,
                    event_type="refreshReuseDetected",
                    source_session_id=str(row["id"]),
                    source_session_version=int(row.get("session_version") or 0),
                )
                cursor.execute(
                    """
                    UPDATE auth_sessions
                    SET reuse_detected_at = %s, updated_at = NOW()
                    WHERE id = %s
                    """,
                    (rotated_at_iso, row["id"]),
                )
                return {"outcome": "reuseDetected"}
            if (
                str(row.get("status") or "") != "active"
                or str(family.get("status") or "") != "active"
            ):
                return {"outcome": "invalid"}
            current_version = int(row.get("session_version") or 0)
            if current_version < 1 or int(
                family.get("current_session_version") or 0
            ) != current_version:
                return {"outcome": "invalid"}
            try:
                refresh_expires_at = self._parse_iso_datetime(
                    self._iso_value(row.get("refresh_expires_at"))
                )
                rotated_at = self._parse_iso_datetime(rotated_at_iso)
            except (TypeError, ValueError):
                return {"outcome": "invalid"}
            if refresh_expires_at <= rotated_at:
                cursor.execute(
                    """
                    UPDATE auth_sessions
                    SET status = 'expired',
                        payload = payload || %s,
                        updated_at = NOW()
                    WHERE id = %s
                    """,
                    self._adapt_params(
                        ({"status": "expired", "expiredAt": rotated_at_iso}, row["id"])
                    ),
                )
                return {"outcome": "expired"}

            version = current_version + 1
            successor_item = deepcopy(successor)
            successor_item.update(
                {
                    "userId": str(row["user_id"]),
                    "tokenFamilyId": family_id,
                    "parentSessionId": str(row["id"]),
                    "sessionVersion": version,
                    "authEpoch": int(payload.get("authEpoch") or 0),
                }
            )
            consumed_patch = {
                "status": "rotated",
                "rotatedAt": rotated_at_iso,
                "successorSessionId": successor_item["sessionId"],
            }
            cursor.execute(
                """
                UPDATE auth_sessions
                SET status = 'rotated', payload = payload || %s,
                    successor_session_id = %s, rotated_at = %s,
                    revoked_at = NULL, updated_at = NOW()
                WHERE id = %s AND status = 'active'
                  AND user_id = %s AND family_id = %s AND session_version = %s
                """,
                self._adapt_params(
                    (
                        consumed_patch,
                        successor_item["sessionId"],
                        rotated_at_iso,
                        row["id"],
                        row["user_id"],
                        family_id,
                        current_version,
                    )
                ),
            )
            if int(cursor.rowcount or 0) != 1:
                raise RuntimeError("auth refresh rotation lost its session lock")
            self._insert_auth_session_cursor(cursor, successor_item)
            cursor.execute(
                """
                UPDATE token_families
                SET current_session_version = %s, updated_at = %s
                WHERE id = %s AND status = 'active'
                  AND user_id = %s AND current_session_version = %s
                """,
                (
                    version,
                    rotated_at_iso,
                    family_id,
                    row["user_id"],
                    current_version,
                ),
            )
            if int(cursor.rowcount or 0) != 1:
                raise RuntimeError("auth token family changed during rotation")
            self._insert_auth_session_event_cursor(
                cursor,
                {
                    "eventId": rotation_receipt_id,
                    "tokenFamilyId": family_id,
                    "sessionId": successor_item["sessionId"],
                    "userId": successor_item["userId"],
                    "eventType": "sessionRotated",
                    "reason": "refreshConsumed",
                    "sessionVersion": version,
                    "occurredAt": rotated_at_iso,
                    "contractVersion": 1,
                },
            )
            return {"outcome": "rotated", "session": deepcopy(successor_item)}

    def revoke_auth_session_by_access_token_hash(
        self,
        access_token_hash: str,
        revoked_at_iso: str,
        reason: str,
        *,
        receipt_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        patch = {
            "status": "revoked",
            "revokedAt": revoked_at_iso,
            "revokeReason": reason,
        }
        if self._current_uow.get() is None:
            with self.request_unit_of_work(
                correlation_id=f"auth-revoke-{uuid.uuid4().hex}",
                command_id="revokeAuthSession",
            ):
                return self.revoke_auth_session_by_access_token_hash(
                    access_token_hash,
                    revoked_at_iso,
                    reason,
                    receipt_id=receipt_id,
                )
        active = self._current_uow.get()
        if active is None:  # pragma: no cover - guarded above
            raise RuntimeError("auth session revoke requires a unit of work")
        with active.connection.cursor(row_factory=self._dict_row_factory()) as cursor:
            cursor.execute(
                """
                SELECT id, user_id, family_id, session_version
                FROM auth_sessions
                WHERE access_token_hash = %s
                """,
                (access_token_hash,),
            )
            candidate = cursor.fetchone()
            if candidate is None:
                return None
            user_id = str(candidate["user_id"])
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s)) AS locked",
                (f"auth-user:{user_id}",),
            )
            cursor.fetchone()
            family_id = str(candidate.get("family_id") or "")
            if family_id:
                cursor.execute(
                    "SELECT id FROM token_families WHERE id = %s FOR UPDATE",
                    (family_id,),
                )
                if cursor.fetchone() is None:
                    return None
            cursor.execute(
                """
                UPDATE auth_sessions
                SET status = 'revoked', payload = payload || %s,
                    revoked_at = %s, revoke_reason = %s, updated_at = NOW()
                WHERE access_token_hash = %s AND user_id = %s AND status = 'active'
                RETURNING id, user_id, family_id, session_version, payload
                """,
                self._adapt_params(
                    (patch, revoked_at_iso, reason, access_token_hash, user_id)
                ),
            )
            row = cursor.fetchone()
            if row is None:
                return None
            item = deepcopy(row["payload"])
            if receipt_id:
                self._insert_auth_session_event_cursor(
                    cursor,
                    {
                        "eventId": receipt_id,
                        "tokenFamilyId": row.get("family_id"),
                        "sessionId": row["id"],
                        "userId": row["user_id"],
                        "eventType": "sessionRevoked",
                        "reason": reason,
                        "sessionVersion": int(row.get("session_version") or 0),
                        "occurredAt": revoked_at_iso,
                        "contractVersion": 1,
                    },
                )
            return {
                **item,
                "scope": "session",
                "revocationReceiptId": receipt_id,
                "revokedSessionCount": 1,
                "revokedFamilyCount": 0,
            }

    def revoke_auth_token_family_by_access_token_hash(
        self,
        access_token_hash: str,
        revoked_at_iso: str,
        reason: str,
        *,
        receipt_id: str,
    ) -> Optional[Dict[str, Any]]:
        if self._current_uow.get() is None:
            with self.request_unit_of_work(
                correlation_id=f"auth-family-revoke-{uuid.uuid4().hex}",
                command_id="revokeAuthTokenFamily",
            ):
                return self.revoke_auth_token_family_by_access_token_hash(
                    access_token_hash,
                    revoked_at_iso,
                    reason,
                    receipt_id=receipt_id,
                )
        active = self._current_uow.get()
        if active is None:  # pragma: no cover - guarded above
            raise RuntimeError("auth family revoke requires a unit of work")
        with active.connection.cursor(row_factory=self._dict_row_factory()) as cursor:
            cursor.execute(
                """
                SELECT id, user_id, family_id, session_version
                FROM auth_sessions
                WHERE access_token_hash = %s
                """,
                (access_token_hash,),
            )
            session = cursor.fetchone()
            if session is None:
                return None
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s)) AS locked",
                (f"auth-user:{session['user_id']}",),
            )
            cursor.fetchone()
            family_id = str(session.get("family_id") or "")
            if not family_id:
                return self.revoke_auth_session_by_access_token_hash(
                    access_token_hash,
                    revoked_at_iso,
                    reason,
                    receipt_id=receipt_id,
                )
            cursor.execute(
                "SELECT id FROM token_families WHERE id = %s FOR UPDATE",
                (family_id,),
            )
            if cursor.fetchone() is None:
                return None
            return self._revoke_auth_family_cursor(
                cursor,
                family_id=family_id,
                user_id=str(session["user_id"]),
                revoked_at_iso=revoked_at_iso,
                reason=reason,
                receipt_id=receipt_id,
                event_type="familyRevoked",
                source_session_id=str(session["id"]),
                source_session_version=int(session.get("session_version") or 0),
            )

    def revoke_all_auth_token_families(
        self,
        user_id: str,
        revoked_at_iso: str,
        reason: str,
        *,
        receipt_id: str,
    ) -> Dict[str, Any]:
        if self._current_uow.get() is None:
            with self.request_unit_of_work(
                correlation_id=f"auth-all-revoke-{uuid.uuid4().hex}",
                command_id="revokeAllAuthTokenFamilies",
            ):
                return self.revoke_all_auth_token_families(
                    user_id,
                    revoked_at_iso,
                    reason,
                    receipt_id=receipt_id,
                )
        active = self._current_uow.get()
        if active is None:  # pragma: no cover - guarded above
            raise RuntimeError("all-device auth revoke requires a unit of work")
        revoked_family_count = 0
        revoked_session_count = 0
        with active.connection.cursor(row_factory=self._dict_row_factory()) as cursor:
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s)) AS locked",
                (f"auth-user:{user_id}",),
            )
            cursor.fetchone()
            cursor.execute(
                """
                SELECT id, current_session_version
                FROM token_families
                WHERE user_id = %s AND status = 'active'
                ORDER BY id
                FOR UPDATE
                """,
                (user_id,),
            )
            families = cursor.fetchall()
            for index, family in enumerate(families):
                result = self._revoke_auth_family_cursor(
                    cursor,
                    family_id=str(family["id"]),
                    user_id=user_id,
                    revoked_at_iso=revoked_at_iso,
                    reason=reason,
                    receipt_id=f"{receipt_id}_{index + 1}",
                    event_type="allDevicesRevoked",
                    source_session_id=None,
                    source_session_version=int(family.get("current_session_version") or 0),
                )
                revoked_family_count += int(result["revokedFamilyCount"])
                revoked_session_count += int(result["revokedSessionCount"])
            legacy_patch = {
                "status": "revoked",
                "revokedAt": revoked_at_iso,
                "revokeReason": reason,
            }
            cursor.execute(
                """
                UPDATE auth_sessions
                SET status = 'revoked', payload = payload || %s,
                    revoked_at = %s, revoke_reason = %s, updated_at = NOW()
                WHERE user_id = %s AND family_id IS NULL AND status = 'active'
                """,
                self._adapt_params((legacy_patch, revoked_at_iso, reason, user_id)),
            )
            revoked_session_count += int(cursor.rowcount or 0)
            self._insert_auth_session_event_cursor(
                cursor,
                {
                    "eventId": receipt_id,
                    "tokenFamilyId": None,
                    "sessionId": None,
                    "userId": user_id,
                    "eventType": "allDevicesRevoked",
                    "reason": reason,
                    "sessionVersion": 0,
                    "occurredAt": revoked_at_iso,
                    "contractVersion": 1,
                },
            )
        return {
            "scope": "allDevices",
            "userId": user_id,
            "revocationReceiptId": receipt_id,
            "revokedFamilyCount": revoked_family_count,
            "revokedSessionCount": revoked_session_count,
            "revokedAt": revoked_at_iso,
            "reason": reason,
            "contractVersion": 1,
        }

    def list_auth_session_events(self, token_family_id: str) -> List[Dict[str, Any]]:
        rows = self._fetchall(
            """
            SELECT id, family_id, session_id, user_id, event_type, reason,
                   session_version, contract_version, occurred_at
            FROM session_events
            WHERE family_id = %s
            ORDER BY occurred_at, id
            """,
            (token_family_id,),
        )
        return [
            {
                "eventId": str(row["id"]),
                "tokenFamilyId": str(row.get("family_id") or ""),
                "sessionId": row.get("session_id"),
                "userId": str(row["user_id"]),
                "eventType": str(row["event_type"]),
                "reason": str(row["reason"]),
                "sessionVersion": int(row.get("session_version") or 0),
                "contractVersion": int(row.get("contract_version") or 1),
                "occurredAt": self._iso_value(row.get("occurred_at")),
            }
            for row in rows
        ]

    def issue_realtime_voice_session_ticket(
        self,
        record: Dict[str, Any],
        *,
        max_concurrent_sessions: int,
        now_iso: str,
    ) -> Dict[str, Any]:
        if self._current_uow.get() is None:
            with self.request_unit_of_work(
                correlation_id=f"realtime-voice-issue-{uuid.uuid4().hex}",
                command_id="issueRealtimeVoiceSessionTicket",
            ):
                return self.issue_realtime_voice_session_ticket(
                    record,
                    max_concurrent_sessions=max_concurrent_sessions,
                    now_iso=now_iso,
                )
        active = self._current_uow.get()
        if active is None:  # pragma: no cover - guarded above
            raise RuntimeError("realtime voice ticket issue requires a unit of work")
        item = deepcopy(record)
        user_id = str(item["userId"])
        with active.connection.cursor(row_factory=self._dict_row_factory()) as cursor:
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s)) AS locked",
                (f"realtime-voice-user:{user_id}",),
            )
            cursor.fetchone()
            cursor.execute(
                "SELECT status FROM subjects WHERE id = %s FOR SHARE",
                (user_id,),
            )
            subject = cursor.fetchone()
            if subject is None or str(subject.get("status") or "") != "active":
                raise ValueError("realtime voice subject is not active")
            cursor.execute(
                """
                SELECT id, payload
                FROM realtime_voice_session_tickets
                WHERE user_id = %s AND status IN ('issued', 'active')
                FOR UPDATE
                """,
                (user_id,),
            )
            for row in cursor.fetchall():
                existing = deepcopy(row["payload"])
                status = str(existing.get("status") or "")
                expires_at = self._parse_iso_datetime(str(existing.get("expiresAt") or ""))
                now = self._parse_iso_datetime(now_iso)
                if expires_at <= now:
                    existing["status"] = "expired"
                    existing["updatedAt"] = now_iso
                    next_status = "expired"
                elif status == "issued":
                    existing["status"] = "revoked"
                    existing["revokeReason"] = "supersededBeforeConnect"
                    existing["updatedAt"] = now_iso
                    next_status = "revoked"
                else:
                    continue
                cursor.execute(
                    """
                    UPDATE realtime_voice_session_tickets
                    SET status = %s, payload = %s, updated_at = %s
                    WHERE id = %s
                    """,
                    self._adapt_params((next_status, existing, now_iso, row["id"])),
                )
            cursor.execute(
                """
                SELECT COUNT(*) AS count
                FROM realtime_voice_session_tickets
                WHERE user_id = %s AND status = 'active' AND expires_at > %s
                """,
                (user_id, now_iso),
            )
            active_count = int((cursor.fetchone() or {}).get("count") or 0)
            if active_count >= max(1, int(max_concurrent_sessions)):
                raise ValueError("realtime voice concurrent session limit reached")
            cursor.execute(
                """
                INSERT INTO realtime_voice_session_tickets (
                    id, ticket_hash, user_id, auth_session_id, status, expires_at,
                    payload, contract_version, created_at, updated_at
                )
                VALUES (%s, %s, %s, %s, 'issued', %s, %s, 1, %s, %s)
                RETURNING payload
                """,
                self._adapt_params(
                    (
                        item["ticketId"],
                        item["ticketHash"],
                        user_id,
                        item["authSessionId"],
                        item["expiresAt"],
                        item,
                        item["createdAt"],
                        item["updatedAt"],
                    )
                ),
            )
            row = cursor.fetchone()
        if row is None:
            raise RuntimeError("realtime voice ticket insert did not produce a row")
        return deepcopy(row["payload"])

    def get_active_realtime_voice_session_ticket(self, ticket_id: str, user_id: str) -> Optional[Dict[str, Any]]:
        row = self._fetchone(
            "SELECT payload FROM realtime_voice_session_tickets WHERE id = %s AND user_id = %s AND status = 'active'",
            (ticket_id, user_id),
        )
        return deepcopy(row["payload"]) if row else None

    def consume_realtime_voice_session_ticket(
        self,
        ticket_hash: str,
        *,
        now_iso: str,
        session_expires_at_iso: str,
    ) -> Optional[Dict[str, Any]]:
        if self._current_uow.get() is None:
            with self.request_unit_of_work(
                correlation_id=f"realtime-voice-consume-{uuid.uuid4().hex}",
                command_id="consumeRealtimeVoiceSessionTicket",
            ):
                return self.consume_realtime_voice_session_ticket(
                    ticket_hash,
                    now_iso=now_iso,
                    session_expires_at_iso=session_expires_at_iso,
                )
        active = self._current_uow.get()
        if active is None:  # pragma: no cover - guarded above
            raise RuntimeError("realtime voice ticket consume requires a unit of work")
        with active.connection.cursor(row_factory=self._dict_row_factory()) as cursor:
            cursor.execute(
                """
                SELECT t.id, t.payload, t.status, t.expires_at,
                       a.status AS auth_status,
                       COALESCE(f.status, 'legacy') AS family_status,
                       EXISTS (
                           SELECT 1
                           FROM auth_sessions AS current_session
                           WHERE current_session.family_id = f.id
                             AND current_session.user_id = t.user_id
                             AND current_session.session_version = f.current_session_version
                             AND current_session.status = 'active'
                       ) AS family_current_session_active,
                       s.status AS subject_status,
                       u.payload AS legacy_user_payload
                FROM realtime_voice_session_tickets AS t
                JOIN auth_sessions AS a ON a.id = t.auth_session_id
                LEFT JOIN token_families AS f ON f.id = a.family_id
                LEFT JOIN subjects AS s ON s.id = t.user_id
                LEFT JOIN users AS u ON u.id = t.user_id
                WHERE t.ticket_hash = %s
                FOR UPDATE OF t
                """,
                (ticket_hash,),
            )
            row = cursor.fetchone()
            if row is None or str(row.get("status") or "") != "issued":
                return None
            item = deepcopy(row["payload"])
            if self._parse_iso_datetime(self._iso_value(row.get("expires_at"))) <= self._parse_iso_datetime(now_iso):
                item["status"] = "expired"
                item["updatedAt"] = now_iso
                cursor.execute(
                    """
                    UPDATE realtime_voice_session_tickets
                    SET status = 'expired', payload = %s, updated_at = %s
                    WHERE id = %s
                    """,
                    self._adapt_params((item, now_iso, row["id"])),
                )
                return None
            if not self._realtime_voice_authority_row_is_active(row):
                item["status"] = "revoked"
                item["revokeReason"] = "authSessionUnavailable"
                item["updatedAt"] = now_iso
                cursor.execute(
                    """
                    UPDATE realtime_voice_session_tickets
                    SET status = 'revoked', payload = %s, updated_at = %s
                    WHERE id = %s
                    """,
                    self._adapt_params((item, now_iso, row["id"])),
                )
                return None
            item["status"] = "active"
            item["consumedAt"] = now_iso
            pinned_seconds = max(
                60,
                min(int(item.get("maxSessionSeconds") or 0), 4 * 60 * 60),
            )
            pinned_expiry = (
                self._parse_iso_datetime(now_iso) + timedelta(seconds=pinned_seconds)
            ).isoformat()
            item["expiresAt"] = (
                pinned_expiry if item.get("maxSessionSeconds") else session_expires_at_iso
            )
            item["updatedAt"] = now_iso
            cursor.execute(
                """
                UPDATE realtime_voice_session_tickets
                SET status = 'active', expires_at = %s, consumed_at = %s,
                    payload = %s, updated_at = %s
                WHERE id = %s
                RETURNING payload
                """,
                self._adapt_params(
                    (item["expiresAt"], now_iso, item, now_iso, row["id"])
                ),
            )
            updated = cursor.fetchone()
        return None if updated is None else deepcopy(updated["payload"])

    def live_owner_projection_pending(self, owner_id: str) -> bool:
        """Scheduling hint only. Never use this read to authorize or issue a ticket."""
        row = self._fetchone(
            """
            SELECT 1
            FROM owner_truth.vaults v
            LEFT JOIN owner_truth.memory_projection_checkpoints c
              ON c.vault_id = v.vault_id AND c.authority_epoch = v.authority_epoch
            LEFT JOIN owner_truth.memory_revisions m ON m.vault_id = v.vault_id
            LEFT JOIN LATERAL (
                SELECT rights_state, revision FROM owner_truth.projection_rights_events
                WHERE vault_id=v.vault_id AND authority_epoch=v.authority_epoch
                ORDER BY revision DESC LIMIT 1
            ) rights ON TRUE
            WHERE v.vault_id = %s AND v.owner_subject_id = v.vault_id
              AND v.status = 'active'
              AND (c.vault_id IS NULL OR c.state = 'rebuilding'
                   OR c.memory_revision < COALESCE(m.revision,0)
                   OR c.rights_revision < COALESCE(rights.revision,0))
              AND COALESCE(rights.rights_state,'active') = 'active'
              AND EXISTS (
                  SELECT 1 FROM async_effects.jobs j
                  WHERE j.vault_id = v.vault_id AND j.owner_subject_id = v.owner_subject_id
                    AND j.authority_epoch = v.authority_epoch
                    AND j.job_type = 'ownerTruth.memoryProjection.rebuild'
                    AND j.state IN ('pending', 'leased', 'retryWait')
                    AND j.cancel_requested_at IS NULL
              )
            """,
            (owner_id,),
        )
        return row is not None

    def is_realtime_voice_auth_session_active(
        self,
        auth_session_id: str,
        user_id: str,
    ) -> bool:
        row = self._fetchone(
            """
            SELECT a.status AS auth_status,
                   COALESCE(f.status, 'legacy') AS family_status,
                   EXISTS (
                       SELECT 1
                       FROM auth_sessions AS current_session
                       WHERE current_session.family_id = f.id
                         AND current_session.user_id = a.user_id
                         AND current_session.session_version = f.current_session_version
                         AND current_session.status = 'active'
                   ) AS family_current_session_active,
                   s.status AS subject_status,
                   u.payload AS legacy_user_payload
            FROM auth_sessions AS a
            LEFT JOIN token_families AS f ON f.id = a.family_id
            LEFT JOIN subjects AS s ON s.id = a.user_id
            LEFT JOIN users AS u ON u.id = a.user_id
            WHERE a.id = %s AND a.user_id = %s
            """,
            (auth_session_id, user_id),
        )
        return row is not None and self._realtime_voice_authority_row_is_active(row)

    @staticmethod
    def _realtime_voice_authority_row_is_active(row: Dict[str, Any]) -> bool:
        auth_status = str(row.get("auth_status") or "")
        if auth_status not in {"active", "rotated"}:
            return False
        family_status = str(row.get("family_status") or "legacy")
        if family_status not in {"active", "legacy"}:
            return False
        if auth_status == "rotated" and (
            family_status != "active"
            or not bool(row.get("family_current_session_active"))
        ):
            return False
        subject_status = str(row.get("subject_status") or "")
        if subject_status:
            return subject_status == "active"
        user = (
            row.get("legacy_user_payload")
            if isinstance(row.get("legacy_user_payload"), dict)
            else {}
        )
        return bool(user) and (
            str(user.get("deletionState") or "active") == "active"
            and str(user.get("accessState") or "active") == "active"
            and str(user.get("providerCapabilityState") or "enabled") == "enabled"
        )

    def release_realtime_voice_session_ticket(
        self,
        ticket_id: str,
        *,
        released_at_iso: str,
        reason: str,
    ) -> Optional[Dict[str, Any]]:
        if self._current_uow.get() is None:
            with self.request_unit_of_work(
                correlation_id=f"realtime-voice-release-{uuid.uuid4().hex}",
                command_id="releaseRealtimeVoiceSessionTicket",
            ):
                return self.release_realtime_voice_session_ticket(
                    ticket_id,
                    released_at_iso=released_at_iso,
                    reason=reason,
                )
        active = self._current_uow.get()
        if active is None:  # pragma: no cover - guarded above
            raise RuntimeError("realtime voice ticket release requires a unit of work")
        with active.connection.cursor(row_factory=self._dict_row_factory()) as cursor:
            cursor.execute(
                "SELECT payload, status FROM realtime_voice_session_tickets WHERE id = %s FOR UPDATE",
                (ticket_id,),
            )
            row = cursor.fetchone()
            if row is None:
                return None
            item = deepcopy(row["payload"])
            if str(row.get("status") or "") not in {"issued", "active"}:
                return item
            item["status"] = "released"
            item["releasedAt"] = released_at_iso
            item["releaseReason"] = str(reason or "clientDisconnected")[:80]
            item["updatedAt"] = released_at_iso
            cursor.execute(
                """
                UPDATE realtime_voice_session_tickets
                SET status = 'released', released_at = %s, payload = %s, updated_at = %s
                WHERE id = %s
                RETURNING payload
                """,
                self._adapt_params((released_at_iso, item, released_at_iso, ticket_id)),
            )
            updated = cursor.fetchone()
        return None if updated is None else deepcopy(updated["payload"])

    def _insert_auth_session_cursor(self, cursor: Any, item: Dict[str, Any]) -> None:
        cursor.execute(
            """
            INSERT INTO auth_sessions (
                id, user_id, access_token_hash, refresh_token_hash, status, payload,
                access_expires_at, refresh_expires_at, family_id, parent_session_id,
                session_version, created_at, updated_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
            """,
            self._adapt_params(
                (
                    item["sessionId"],
                    item["userId"],
                    item["accessTokenHash"],
                    item["refreshTokenHash"],
                    item["status"],
                    item,
                    item["accessExpiresAt"],
                    item["refreshExpiresAt"],
                    item["tokenFamilyId"],
                    item.get("parentSessionId"),
                    item["sessionVersion"],
                    item["createdAt"],
                )
            ),
        )

    def _insert_auth_session_event_cursor(self, cursor: Any, event: Dict[str, Any]) -> None:
        cursor.execute(
            """
            INSERT INTO session_events (
                id, family_id, session_id, user_id, event_type, reason,
                session_version, contract_version, occurred_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                event["eventId"],
                event.get("tokenFamilyId"),
                event.get("sessionId"),
                event["userId"],
                event["eventType"],
                event["reason"],
                int(event.get("sessionVersion") or 0),
                int(event.get("contractVersion") or 1),
                event["occurredAt"],
            ),
        )

    def _revoke_auth_family_cursor(
        self,
        cursor: Any,
        *,
        family_id: str,
        user_id: str,
        revoked_at_iso: str,
        reason: str,
        receipt_id: str,
        event_type: str,
        source_session_id: Optional[str],
        source_session_version: int,
    ) -> Dict[str, Any]:
        cursor.execute(
            """
            UPDATE token_families
            SET status = 'revoked', revoked_at = %s, revoke_reason = %s,
                updated_at = %s
            WHERE id = %s AND status = 'active'
            """,
            (revoked_at_iso, reason, revoked_at_iso, family_id),
        )
        revoked_family_count = int(cursor.rowcount or 0)
        patch = {
            "status": "revoked",
            "revokedAt": revoked_at_iso,
            "revokeReason": reason,
        }
        cursor.execute(
            """
            UPDATE auth_sessions
            SET status = 'revoked', payload = payload || %s,
                revoked_at = %s, revoke_reason = %s, updated_at = NOW()
            WHERE family_id = %s AND status = 'active'
            """,
            self._adapt_params((patch, revoked_at_iso, reason, family_id)),
        )
        revoked_session_count = int(cursor.rowcount or 0)
        if revoked_family_count:
            self._insert_auth_session_event_cursor(
                cursor,
                {
                    "eventId": receipt_id,
                    "tokenFamilyId": family_id,
                    "sessionId": source_session_id,
                    "userId": user_id,
                    "eventType": event_type,
                    "reason": reason,
                    "sessionVersion": source_session_version,
                    "occurredAt": revoked_at_iso,
                    "contractVersion": 1,
                },
            )
        return {
            "scope": "family",
            "tokenFamilyId": family_id,
            "userId": user_id,
            "revocationReceiptId": receipt_id,
            "revokedFamilyCount": revoked_family_count,
            "revokedSessionCount": revoked_session_count,
            "revokedAt": revoked_at_iso,
            "reason": reason,
            "contractVersion": 1,
        }

    def create_test_account_allowlist(
        self,
        record: Dict[str, Any],
    ) -> Dict[str, Any]:
        row = self._fetchone(
            """
            INSERT INTO test_account_allowlist (
                id, identity_type, target_hash_key_version, target_hash,
                target_hint, code_hash_key_version, code_hash, code_version,
                label, status, subject_id, expires_at, created_by_hash,
                use_count, last_used_at, test_role, feature_entitlements,
                scenario_bindings, entitlement_revision,
                entitlement_snapshot_id, updated_by_hash,
                entitlement_updated_at, contract_version, created_at, updated_at
            )
            VALUES (
                %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
            )
            ON CONFLICT (identity_type, target_hash_key_version, target_hash)
            DO NOTHING
            RETURNING *
            """,
            (
                record["accountId"],
                record["identityType"],
                record["targetHashKeyVersion"],
                record["targetHash"],
                record["targetHint"],
                record["codeHashKeyVersion"],
                record["codeHash"],
                int(record["codeVersion"]),
                record["label"],
                record["status"],
                record.get("subjectId"),
                record["expiresAt"],
                record["createdByHash"],
                int(record.get("useCount") or 0),
                record.get("lastUsedAt"),
                record.get("testRole"),
                Jsonb(record.get("featureEntitlements") or []),
                Jsonb(record.get("scenarioBindings") or {}),
                int(record.get("entitlementRevision") or 1),
                record.get("entitlementSnapshotId"),
                record.get("updatedByHash"),
                record.get("entitlementUpdatedAt"),
                int(record.get("contractVersion") or 1),
                record["createdAt"],
                record["updatedAt"],
            ),
        )
        if row is not None:
            return {"outcome": "created", "account": self._test_account_record(row)}
        existing = self._fetchone(
            """
            SELECT * FROM test_account_allowlist
            WHERE identity_type = %s
              AND target_hash_key_version = %s
              AND target_hash = %s
            """,
            (
                record["identityType"],
                record["targetHashKeyVersion"],
                record["targetHash"],
            ),
        )
        return {
            "outcome": "conflict",
            "account": self._test_account_record(existing or {}),
        }

    def list_test_account_allowlist(
        self,
        *,
        include_disabled: bool,
    ) -> List[Dict[str, Any]]:
        rows = self._fetchall(
            """
            SELECT * FROM test_account_allowlist
            WHERE %s OR status = 'active'
            ORDER BY created_at ASC, id ASC
            """,
            (bool(include_disabled),),
        )
        return [self._test_account_record(row) for row in rows]

    def get_test_account_allowlist(
        self,
        account_id: str,
    ) -> Optional[Dict[str, Any]]:
        row = self._fetchone(
            "SELECT * FROM test_account_allowlist WHERE id = %s",
            (account_id,),
        )
        return None if row is None else self._test_account_record(row)

    def update_test_account_allowlist_authorization(
        self,
        account_id: str,
        *,
        test_role: Optional[str],
        feature_entitlements: List[str],
        scenario_bindings: Dict[str, Any],
        entitlement_revision: int,
        entitlement_snapshot_id: str,
        updated_by_hash: str,
        updated_at_iso: str,
        expected_entitlement_revision: int,
    ) -> Dict[str, Any]:
        row = self._fetchone(
            """
            UPDATE test_account_allowlist
            SET test_role = %s,
                feature_entitlements = %s,
                scenario_bindings = %s,
                entitlement_revision = %s,
                entitlement_snapshot_id = %s,
                updated_by_hash = %s,
                entitlement_updated_at = %s,
                contract_version = 2,
                updated_at = %s
            WHERE id = %s
              AND entitlement_revision = %s
            RETURNING *
            """,
            self._adapt_params(
                (
                    test_role,
                    Jsonb(feature_entitlements),
                    Jsonb(scenario_bindings),
                    int(entitlement_revision),
                    entitlement_snapshot_id,
                    updated_by_hash,
                    updated_at_iso,
                    updated_at_iso,
                    account_id,
                    int(expected_entitlement_revision),
                )
            ),
        )
        if row is not None:
            return {"outcome": "updated", "account": self._test_account_record(row)}
        existing = self._fetchone(
            "SELECT entitlement_revision FROM test_account_allowlist WHERE id = %s",
            (account_id,),
        )
        if existing is None:
            return {"outcome": "notFound"}
        return {
            "outcome": "revisionConflict",
            "currentEntitlementRevision": int(
                existing.get("entitlement_revision") or 1
            ),
        }

    def get_active_test_account_allowlist_by_target_hash(
        self,
        *,
        identity_type: str,
        target_hash_key_version: str,
        target_hash: str,
        observed_at_iso: str,
    ) -> Optional[Dict[str, Any]]:
        row = self._fetchone(
            """
            SELECT * FROM test_account_allowlist
            WHERE identity_type = %s
              AND target_hash_key_version = %s
              AND target_hash = %s
              AND status = 'active'
              AND (expires_at IS NULL OR expires_at > %s)
            """,
            (
                identity_type,
                target_hash_key_version,
                target_hash,
                observed_at_iso,
            ),
        )
        return None if row is None else self._test_account_record(row)

    def get_active_test_account_allowlist_by_subject_id(
        self,
        *,
        subject_id: str,
        observed_at_iso: str,
    ) -> Optional[Dict[str, Any]]:
        row = self._fetchone(
            """
            SELECT * FROM test_account_allowlist
            WHERE subject_id = %s
              AND status = 'active'
              AND (expires_at IS NULL OR expires_at > %s)
            ORDER BY updated_at DESC, id ASC
            LIMIT 1
            """,
            (subject_id, observed_at_iso),
        )
        return None if row is None else self._test_account_record(row)

    def rotate_test_account_allowlist_code(
        self,
        account_id: str,
        *,
        code_hash: str,
        code_hash_key_version: str,
        code_version: int,
        updated_at_iso: str,
    ) -> Optional[Dict[str, Any]]:
        row = self._fetchone(
            """
            UPDATE test_account_allowlist
            SET code_hash = %s,
                code_hash_key_version = %s,
                code_version = %s,
                updated_at = %s
            WHERE id = %s
            RETURNING *
            """,
            (
                code_hash,
                code_hash_key_version,
                int(code_version),
                updated_at_iso,
                account_id,
            ),
        )
        return None if row is None else self._test_account_record(row)

    def update_test_account_allowlist_status(
        self,
        account_id: str,
        *,
        status: str,
        expires_at_iso: Optional[str],
        clear_expiration: bool = False,
        updated_at_iso: str,
    ) -> Optional[Dict[str, Any]]:
        row = self._fetchone(
            """
            UPDATE test_account_allowlist
            SET status = %s,
                expires_at = CASE
                    WHEN %s THEN NULL
                    ELSE COALESCE(%s, expires_at)
                END,
                updated_at = %s
            WHERE id = %s
            RETURNING *
            """,
            (
                status,
                bool(clear_expiration),
                expires_at_iso,
                updated_at_iso,
                account_id,
            ),
        )
        return None if row is None else self._test_account_record(row)

    def record_test_account_allowlist_use(
        self,
        account_id: str,
        *,
        subject_id: str,
        used_at_iso: str,
    ) -> Optional[Dict[str, Any]]:
        row = self._fetchone(
            """
            UPDATE test_account_allowlist
            SET subject_id = COALESCE(subject_id, %s),
                last_used_at = %s,
                use_count = use_count + 1,
                updated_at = %s
            WHERE id = %s
              AND status = 'active'
              AND (expires_at IS NULL OR expires_at > %s)
              AND (subject_id IS NULL OR subject_id = %s)
            RETURNING *
            """,
            (
                subject_id,
                used_at_iso,
                used_at_iso,
                account_id,
                used_at_iso,
                subject_id,
            ),
        )
        return None if row is None else self._test_account_record(row)

    @classmethod
    def _test_account_record(cls, row: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "accountId": str(row.get("id") or ""),
            "identityType": str(row.get("identity_type") or "phone"),
            "targetHashKeyVersion": str(
                row.get("target_hash_key_version") or ""
            ),
            "targetHash": str(row.get("target_hash") or ""),
            "targetHint": str(row.get("target_hint") or ""),
            "codeHashKeyVersion": str(row.get("code_hash_key_version") or ""),
            "codeHash": str(row.get("code_hash") or ""),
            "codeVersion": int(row.get("code_version") or 0),
            "label": str(row.get("label") or ""),
            "status": str(row.get("status") or "disabled"),
            "subjectId": row.get("subject_id"),
            "expiresAt": (
                None
                if row.get("expires_at") is None
                else cls._iso_value(row.get("expires_at"))
            ),
            "createdByHash": str(row.get("created_by_hash") or ""),
            "testRole": (
                str(row.get("test_role"))
                if row.get("test_role") is not None
                else None
            ),
            "featureEntitlements": list(row.get("feature_entitlements") or []),
            "scenarioBindings": deepcopy(row.get("scenario_bindings") or {}),
            "entitlementRevision": int(row.get("entitlement_revision") or 1),
            "entitlementSnapshotId": str(
                row.get("entitlement_snapshot_id") or ""
            ),
            "updatedByHash": str(row.get("updated_by_hash") or ""),
            "entitlementUpdatedAt": (
                None
                if row.get("entitlement_updated_at") is None
                else cls._iso_value(row.get("entitlement_updated_at"))
            ),
            "createdAt": cls._iso_value(row.get("created_at")),
            "updatedAt": cls._iso_value(row.get("updated_at")),
            "lastUsedAt": (
                None
                if row.get("last_used_at") is None
                else cls._iso_value(row.get("last_used_at"))
            ),
            "useCount": int(row.get("use_count") or 0),
            "contractVersion": int(row.get("contract_version") or 1),
        }

    def ensure_identity_hash_key_version(
        self,
        version: str,
        fingerprint: str,
    ) -> Dict[str, Any]:
        if self._current_uow.get() is None:
            with self.request_unit_of_work(
                correlation_id=f"identity-key-{uuid.uuid4().hex}",
                command_id="ensureIdentityHashKeyVersion",
            ):
                return self.ensure_identity_hash_key_version(version, fingerprint)
        active = self._current_uow.get()
        if active is None:  # pragma: no cover - guarded above
            raise RuntimeError("identity key registration requires a unit of work")
        with active.connection.cursor(row_factory=self._dict_row_factory()) as cursor:
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s)) AS locked",
                ("dreamjourney-identity-hash-key-version:v1",),
            )
            cursor.fetchone()
            cursor.execute(
                """
                SELECT version, key_fingerprint, status
                FROM identity_hash_key_versions
                ORDER BY created_at ASC
                FOR UPDATE
                """
            )
            rows = cursor.fetchall()
            if rows:
                matching = next(
                    (
                        row
                        for row in rows
                        if str(row.get("version") or "") == version
                    ),
                    None,
                )
                if (
                    matching is not None
                    and matching.get("status") == "active"
                    and secrets.compare_digest(
                        str(matching.get("key_fingerprint") or ""),
                        fingerprint,
                    )
                    and len(rows) == 1
                ):
                    return {"outcome": "ready", "version": version}
                return {"outcome": "conflict", "version": version}
            cursor.execute(
                """
                INSERT INTO identity_hash_key_versions (
                    version, key_fingerprint, status, created_at, updated_at
                )
                VALUES (%s, %s, 'active', NOW(), NOW())
                """,
                (version, fingerprint),
            )
        return {"outcome": "ready", "version": version}

    def save_auth_challenge(self, challenge: Dict[str, Any]) -> Dict[str, Any]:
        row = self._fetchone(
            """
            INSERT INTO auth_challenges (
                id, identity_type, target_hash_key_version, target_hash,
                code_hash, provider_mode,
                purpose, status, attempts, max_attempts,
                internal_verification_enabled,
                delivery_state, recovery_state, provider_receipt_hash,
                provider_retry_after_seconds, recovery_attempts,
                provider_checked_at, provider_delivered_at,
                expires_at, created_at, updated_at
            )
            VALUES (
                %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
            )
            RETURNING id, identity_type, target_hash_key_version, target_hash,
                      code_hash, provider_mode,
                      purpose, status, attempts, max_attempts,
                      internal_verification_enabled,
                      delivery_state, recovery_state, provider_receipt_hash,
                      provider_retry_after_seconds, recovery_attempts,
                      provider_checked_at, provider_delivered_at,
                      expires_at, created_at,
                      consumed_at, updated_at
            """,
            (
                challenge["challengeId"],
                challenge["identityType"],
                challenge["targetHashKeyVersion"],
                challenge["targetHash"],
                challenge["codeHash"],
                challenge["providerMode"],
                challenge["purpose"],
                challenge["status"],
                challenge["attempts"],
                challenge["maxAttempts"],
                challenge["internalVerificationEnabled"],
                challenge["deliveryState"],
                challenge["recoveryState"],
                challenge.get("providerReceiptHash"),
                challenge.get("providerRetryAfterSeconds"),
                challenge.get("recoveryAttempts", 0),
                challenge.get("providerCheckedAt"),
                challenge.get("providerDeliveredAt"),
                challenge["expiresAt"],
                challenge["createdAt"],
                challenge["createdAt"],
            ),
            commit=True,
        )
        if row is None:
            raise RuntimeError("identity challenge insert returned no row")
        return self._auth_challenge_record(row)

    def get_auth_challenge(self, challenge_id: str) -> Optional[Dict[str, Any]]:
        row = self._fetchone(
            """
            SELECT id, identity_type, target_hash_key_version, target_hash,
                   code_hash, provider_mode,
                   purpose, status, attempts, max_attempts,
                   internal_verification_enabled,
                   delivery_state, recovery_state, provider_receipt_hash,
                   provider_retry_after_seconds, recovery_attempts,
                   provider_checked_at, provider_delivered_at,
                   expires_at, created_at,
                   consumed_at, updated_at
            FROM auth_challenges
            WHERE id = %s
            """,
            (challenge_id,),
        )
        return None if row is None else self._auth_challenge_record(row)

    def update_auth_challenge_delivery_state(
        self,
        challenge_id: str,
        *,
        challenge_status: Optional[str] = None,
        delivery_state: Optional[str] = None,
        recovery_state: Optional[str] = None,
        provider_receipt_hash: Optional[str] = None,
        provider_retry_after_seconds: Optional[int] = None,
        checked_at_iso: str,
        delivered_at_iso: Optional[str] = None,
        increment_recovery_attempt: bool = False,
    ) -> Dict[str, Any]:
        row = self._fetchone(
            """
            UPDATE auth_challenges
            SET status = COALESCE(%s, status),
                delivery_state = COALESCE(%s, delivery_state),
                recovery_state = COALESCE(%s, recovery_state),
                provider_receipt_hash = COALESCE(%s, provider_receipt_hash),
                provider_retry_after_seconds = COALESCE(
                    %s, provider_retry_after_seconds
                ),
                recovery_attempts = recovery_attempts + %s,
                provider_checked_at = %s,
                provider_delivered_at = COALESCE(%s, provider_delivered_at),
                updated_at = %s
            WHERE id = %s
            RETURNING id, identity_type, target_hash_key_version, target_hash,
                      code_hash, provider_mode,
                      purpose, status, attempts, max_attempts,
                      internal_verification_enabled,
                      delivery_state, recovery_state, provider_receipt_hash,
                      provider_retry_after_seconds, recovery_attempts,
                      provider_checked_at, provider_delivered_at,
                      expires_at, created_at, consumed_at, updated_at
            """,
            (
                challenge_status,
                delivery_state,
                recovery_state,
                provider_receipt_hash,
                provider_retry_after_seconds,
                1 if increment_recovery_attempt else 0,
                checked_at_iso,
                delivered_at_iso,
                checked_at_iso,
                challenge_id,
            ),
            commit=True,
        )
        if row is None:
            raise KeyError("identity challenge is missing")
        return self._auth_challenge_record(row)

    def get_latest_auth_challenge(
        self,
        *,
        identity_type: str,
        target_hash_key_version: str,
        target_hash: str,
        purpose: str,
    ) -> Optional[Dict[str, Any]]:
        query = """
            SELECT id, identity_type, target_hash_key_version, target_hash,
                   code_hash, provider_mode,
                   purpose, status, attempts, max_attempts,
                   internal_verification_enabled,
                   delivery_state, recovery_state, provider_receipt_hash,
                   provider_retry_after_seconds, recovery_attempts,
                   provider_checked_at, provider_delivered_at,
                   expires_at, created_at,
                   consumed_at, updated_at
            FROM auth_challenges
            WHERE identity_type = %s
              AND target_hash_key_version = %s
              AND target_hash = %s
              AND purpose = %s
            ORDER BY created_at DESC
            LIMIT 1
            """
        params = (identity_type, target_hash_key_version, target_hash, purpose)
        active = self._current_uow.get()
        if active is None:
            row = self._fetchone(query, params)
        else:
            with active.connection.cursor(row_factory=self._dict_row_factory()) as cursor:
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtext(%s)) AS locked",
                    (
                        f"identity-challenge:{identity_type}:"
                        f"{target_hash_key_version}:{target_hash}:{purpose}",
                    ),
                )
                cursor.fetchone()
                cursor.execute(query, params)
                row = cursor.fetchone()
        return None if row is None else self._auth_challenge_record(row)

    def verify_auth_challenge(
        self,
        challenge_id: str,
        *,
        code_hash: str,
        attempted_at_iso: str,
        subject_id: str,
        binding_id: str,
        proof_id: str,
        create_binding: bool = True,
    ) -> Dict[str, Any]:
        if self._current_uow.get() is None:
            with self.request_unit_of_work(
                correlation_id=f"identity-verify-{uuid.uuid4().hex}",
                command_id="verifyIdentityChallenge",
            ):
                return self.verify_auth_challenge(
                    challenge_id,
                    code_hash=code_hash,
                    attempted_at_iso=attempted_at_iso,
                    subject_id=subject_id,
                    binding_id=binding_id,
                    proof_id=proof_id,
                    create_binding=create_binding,
                )

        attempted_at = self._parse_iso_datetime(attempted_at_iso)
        active = self._current_uow.get()
        if active is None:  # pragma: no cover - guarded by the unit of work above
            raise RuntimeError("identity verification requires a unit of work")
        with active.connection.cursor(row_factory=self._dict_row_factory()) as cursor:
            cursor.execute(
                """
                SELECT id, identity_type, target_hash_key_version, target_hash,
                       code_hash, provider_mode,
                       purpose, status, attempts, max_attempts,
                       internal_verification_enabled, expires_at
                FROM auth_challenges
                WHERE id = %s
                FOR UPDATE
                """,
                (challenge_id,),
            )
            challenge = cursor.fetchone()
            if challenge is None:
                return {"outcome": "missing"}
            if challenge.get("status") != "active":
                return {"outcome": "inactive"}

            expires_at = self._parse_iso_datetime(
                self._iso_value(challenge.get("expires_at"))
            )
            if expires_at <= attempted_at:
                cursor.execute(
                    """
                    UPDATE auth_challenges
                    SET status = 'expired', updated_at = %s
                    WHERE id = %s
                    """,
                    (attempted_at_iso, challenge_id),
                )
                return {"outcome": "expired"}

            attempts = int(challenge.get("attempts") or 0) + 1
            code_matches = bool(
                challenge.get("internal_verification_enabled")
                and secrets.compare_digest(
                    str(challenge.get("code_hash") or ""),
                    code_hash,
                )
            )
            if not code_matches:
                status = (
                    "locked"
                    if attempts >= int(challenge.get("max_attempts") or 1)
                    else "active"
                )
                cursor.execute(
                    """
                    UPDATE auth_challenges
                    SET attempts = %s, status = %s, updated_at = %s
                    WHERE id = %s
                    """,
                    (attempts, status, attempted_at_iso, challenge_id),
                )
                return {"outcome": "invalid"}

            identity_type = str(challenge["identity_type"])
            target_hash_key_version = str(challenge["target_hash_key_version"])
            target_hash = str(challenge["target_hash"])
            provider_mode = str(challenge["provider_mode"])
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s)) AS locked",
                (f"identity:{identity_type}:{target_hash_key_version}:{target_hash}",),
            )
            cursor.fetchone()
            cursor.execute(
                """
                SELECT b.id, b.subject_id, b.status AS binding_status,
                       s.status AS subject_status
                FROM identity_bindings AS b
                JOIN subjects AS s ON s.id = b.subject_id
                WHERE b.identity_type = %s
                  AND b.target_hash_key_version = %s
                  AND b.target_hash = %s
                FOR UPDATE OF b, s
                """,
                (identity_type, target_hash_key_version, target_hash),
            )
            binding = cursor.fetchone()
            if binding is None:
                if not create_binding:
                    cursor.execute(
                        """
                        UPDATE auth_challenges
                        SET attempts = %s, status = 'consumed', consumed_at = %s,
                            updated_at = %s
                        WHERE id = %s
                        """,
                        (attempts, attempted_at_iso, attempted_at_iso, challenge_id),
                    )
                    return {
                        "outcome": "verifiedUnbound",
                        "verifiedAt": attempted_at_iso,
                    }
                cursor.execute(
                    """
                    INSERT INTO subjects (id, status, created_at, updated_at)
                    VALUES (%s, 'active', %s, %s)
                    """,
                    (subject_id, attempted_at_iso, attempted_at_iso),
                )
                cursor.execute(
                    """
                    INSERT INTO identity_bindings (
                        id, subject_id, identity_type, target_hash_key_version,
                        target_hash,
                        provider_mode, status, verified_at, created_at, updated_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, 'active', %s, %s, %s)
                    """,
                    (
                        binding_id,
                        subject_id,
                        identity_type,
                        target_hash_key_version,
                        target_hash,
                        provider_mode,
                        attempted_at_iso,
                        attempted_at_iso,
                        attempted_at_iso,
                    ),
                )
            else:
                if (
                    binding.get("binding_status") != "active"
                    or binding.get("subject_status") != "active"
                ):
                    return {"outcome": "identityDisabled"}
                binding_id = str(binding["id"])
                subject_id = str(binding["subject_id"])
                cursor.execute(
                    """
                    UPDATE identity_bindings
                    SET provider_mode = %s, verified_at = %s, updated_at = %s
                    WHERE id = %s
                    """,
                    (provider_mode, attempted_at_iso, attempted_at_iso, binding_id),
                )

            cursor.execute(
                """
                INSERT INTO identity_proofs (
                    id, challenge_id, binding_id, subject_id, provider_mode,
                    verified_at, contract_version, created_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, 1, %s)
                """,
                (
                    proof_id,
                    challenge_id,
                    binding_id,
                    subject_id,
                    provider_mode,
                    attempted_at_iso,
                    attempted_at_iso,
                ),
            )
            cursor.execute(
                """
                UPDATE auth_challenges
                SET attempts = %s, status = 'consumed', consumed_at = %s,
                    updated_at = %s
                WHERE id = %s
                """,
                (attempts, attempted_at_iso, attempted_at_iso, challenge_id),
            )
        return {
            "outcome": "verified",
            "subjectId": subject_id,
            "bindingId": binding_id,
            "proofReceiptId": proof_id,
            "verifiedAt": attempted_at_iso,
        }

    def get_identity_binding_by_target(
        self,
        *,
        identity_type: str,
        target_hash_key_version: str,
        target_hash: str,
    ) -> Optional[Dict[str, Any]]:
        row = self._fetchone(
            """
            SELECT id, subject_id, identity_type, target_hash_key_version,
                   target_hash, provider_mode, status, verified_at,
                   created_at, updated_at
            FROM identity_bindings
            WHERE identity_type = %s
              AND target_hash_key_version = %s
              AND target_hash = %s
            """,
            (identity_type, target_hash_key_version, target_hash),
        )
        if row is None:
            return None
        return {
            "bindingId": str(row.get("id") or ""),
            "subjectId": str(row.get("subject_id") or ""),
            "identityType": str(row.get("identity_type") or ""),
            "targetHashKeyVersion": str(
                row.get("target_hash_key_version") or ""
            ),
            "targetHash": str(row.get("target_hash") or ""),
            "providerMode": str(row.get("provider_mode") or ""),
            "status": str(row.get("status") or ""),
            "verifiedAt": self._iso_value(row.get("verified_at")),
            "createdAt": self._iso_value(row.get("created_at")),
            "updatedAt": self._iso_value(row.get("updated_at")),
        }

    @staticmethod
    def _rights_request_payload(row: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "id": str(row.get("id") or ""),
            "subjectHash": str(row.get("subject_id") or ""),
            "commandIdHash": str(row.get("command_id") or ""),
            "payloadHash": str(row.get("command_hash") or ""),
            "identityProofHash": str(row.get("identity_proof_id") or ""),
            "action": str(row.get("action") or ""),
            "scopeHash": str(row.get("scope_hash") or ""),
            "status": str(row.get("status") or ""),
            "contractVersion": int(row.get("contract_version") or 1),
            "createdAt": PostgresStore._iso_value(row.get("created_at")),
            "updatedAt": PostgresStore._iso_value(row.get("updated_at")),
        }

    @staticmethod
    def _rights_execution_payload(row: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "id": str(row.get("id") or ""),
            "requestId": str(row.get("request_id") or ""),
            "moduleId": str(row.get("module_id") or ""),
            "resourceType": str(row.get("resource_type") or ""),
            "executionIdHash": str(row.get("id") or ""),
            "outcome": str(row.get("outcome") or ""),
            "attempt": int(row.get("attempt") or 1),
            "evidenceIdHash": row.get("evidence_event_id_hash"),
            "updatedAt": PostgresStore._iso_value(row.get("finished_at") or row.get("started_at")),
        }

    @staticmethod
    def _rights_receipt_payload(row: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "id": str(row.get("id") or ""),
            "requestId": str(row.get("request_id") or ""),
            "executionIdHash": str(row.get("execution_id") or ""),
            "moduleId": str(row.get("module_id") or ""),
            "resourceScopeHash": str(row.get("resource_scope_hash") or ""),
            "outcome": str(row.get("outcome") or ""),
            "receiptHash": str(row.get("receipt_hash") or ""),
            "evidenceEventIdHash": row.get("evidence_event_id_hash"),
            "createdAt": PostgresStore._iso_value(row.get("created_at")),
            "retentionUntil": (
                None
                if row.get("retention_until") is None
                else PostgresStore._iso_value(row.get("retention_until"))
            ),
        }

    @staticmethod
    def _rights_external_effect_receipt_payload(row: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "id": str(row.get("id") or ""),
            "requestId": str(row.get("request_id") or ""),
            "ownerSubjectHash": str(row.get("owner_subject_hash") or ""),
            "domain": str(row.get("domain") or ""),
            "effectIdentityHash": str(row.get("effect_identity_hash") or ""),
            "state": str(row.get("state") or ""),
            "providerReceiptPresent": bool(row.get("provider_receipt_present")),
            "reasonCode": str(row.get("reason_code") or ""),
            "observationHash": str(row.get("observation_hash") or ""),
            "observedAt": PostgresStore._iso_value(row.get("observed_at")),
            "evidenceHash": row.get("evidence_hash"),
            "retentionUntil": (
                None
                if row.get("retention_until") is None
                else PostgresStore._iso_value(row.get("retention_until"))
            ),
        }

    @staticmethod
    def _rights_access_revocation_outbox_payload(row: Dict[str, Any]) -> Dict[str, Any]:
        payload = deepcopy(row.get("payload") or {})
        return {
            "id": str(row.get("id") or ""),
            "requestId": str(row.get("request_id") or ""),
            "userId": str(row.get("user_id") or ""),
            "eventType": str(row.get("event_type") or ""),
            "authEpoch": int(row.get("auth_epoch") or 0),
            "providerCapabilityState": str(row.get("provider_capability_state") or ""),
            "status": str(row.get("status") or ""),
            "sessionRevocation": deepcopy(payload.get("sessionRevocation") or {}),
            "delegatedGrantRevocation": deepcopy(payload.get("delegatedGrantRevocation") or {}),
            "createdAt": PostgresStore._iso_value(row.get("created_at")),
            "dispatchedAt": (
                None
                if row.get("dispatched_at") is None
                else PostgresStore._iso_value(row.get("dispatched_at"))
            ),
        }

    @staticmethod
    def _data_export_job_payload(
        row: Dict[str, Any],
        *,
        include_artifact: bool = False,
    ) -> Dict[str, Any]:
        payload = {
            "id": str(row.get("id") or ""),
            "ownerUserId": str(row.get("owner_user_id") or ""),
            "exportType": str(row.get("export_type") or "fullAccountArchive"),
            "scopeId": str(row.get("scope_id") or "account"),
            "requestKeyHash": str(row.get("request_key_hash") or ""),
            "status": str(row.get("status") or ""),
            "attempt": int(row.get("attempt") or 0),
            "artifactHash": row.get("artifact_hash"),
            "manifest": deepcopy(row.get("manifest_payload")),
            "failureCode": row.get("failure_code"),
            "contractVersion": int(row.get("contract_version") or 1),
            "createdAt": PostgresStore._iso_value(row.get("created_at")),
            "updatedAt": PostgresStore._iso_value(row.get("updated_at")),
            "expiresAt": PostgresStore._iso_value(row.get("expires_at")),
            "readyAt": (
                None
                if row.get("ready_at") is None
                else PostgresStore._iso_value(row.get("ready_at"))
            ),
        }
        if include_artifact:
            payload["artifact"] = deepcopy(row.get("artifact_payload"))
        return payload

    @staticmethod
    def _data_export_job_select() -> str:
        return """
            SELECT id, owner_user_id, export_type, scope_id, request_key_hash, status, attempt,
                artifact_hash, artifact_payload, manifest_payload, failure_code,
                contract_version, created_at, updated_at, expires_at, ready_at
            FROM data_export_jobs
        """

    def create_data_export_job(self, job: Mapping[str, Any]) -> Dict[str, Any]:
        record = dict(job)
        if self._current_uow.get() is None:
            with self.request_unit_of_work(
                correlation_id=f"data-export-job-{record.get('id')}",
                command_id=str(record.get("requestKeyHash") or ""),
            ):
                return self.create_data_export_job(record)
        row = self._fetchone(
            """
            INSERT INTO data_export_jobs (
                id, owner_user_id, export_type, scope_id, request_key_hash, status, attempt,
                artifact_hash, artifact_payload, manifest_payload, failure_code,
                contract_version, created_at, updated_at, expires_at, ready_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, NULL, NULL, NULL, NULL, %s, %s, %s, %s, NULL)
            ON CONFLICT (owner_user_id, export_type, scope_id, request_key_hash) DO NOTHING
            RETURNING *
            """,
            (
                str(record.get("id") or ""),
                str(record.get("ownerUserId") or ""),
                str(record.get("exportType") or "fullAccountArchive"),
                str(record.get("scopeId") or "account"),
                str(record.get("requestKeyHash") or ""),
                str(record.get("status") or "queued"),
                int(record.get("attempt") or 0),
                int(record.get("contractVersion") or 1),
                str(record.get("createdAt") or ""),
                str(record.get("updatedAt") or ""),
                str(record.get("expiresAt") or ""),
            ),
        )
        outcome = "created"
        if row is None:
            row = self._fetchone(
                self._data_export_job_select()
                + " WHERE owner_user_id = %s AND export_type = %s AND scope_id = %s AND request_key_hash = %s FOR UPDATE",
                (
                    str(record.get("ownerUserId") or ""),
                    str(record.get("exportType") or "fullAccountArchive"),
                    str(record.get("scopeId") or "account"),
                    str(record.get("requestKeyHash") or ""),
                ),
            )
            outcome = "deduplicated"
        if row is None:
            raise RuntimeError("data export job insert did not produce a row")
        return {
            "outcome": outcome,
            "job": self._data_export_job_payload(row, include_artifact=True),
        }

    def get_data_export_job(
        self,
        job_id: str,
        *,
        owner_user_id: str,
        include_artifact: bool = False,
    ) -> Optional[Dict[str, Any]]:
        row = self._fetchone(
            self._data_export_job_select()
            + " WHERE id = %s AND owner_user_id = %s",
            (str(job_id), str(owner_user_id)),
        )
        return (
            None
            if row is None
            else self._data_export_job_payload(row, include_artifact=include_artifact)
        )

    def claim_data_export_job(
        self,
        job_id: str,
        *,
        owner_user_id: str,
        updated_at: str,
    ) -> Dict[str, Any]:
        if self._current_uow.get() is None:
            with self.request_unit_of_work(
                correlation_id=f"data-export-claim-{job_id}",
                command_id=str(job_id),
            ):
                return self.claim_data_export_job(
                    job_id,
                    owner_user_id=owner_user_id,
                    updated_at=updated_at,
                )
        row = self._fetchone(
            self._data_export_job_select()
            + " WHERE id = %s AND owner_user_id = %s FOR UPDATE",
            (str(job_id), str(owner_user_id)),
        )
        if row is None:
            return {"outcome": "notFound", "job": None}
        if str(row.get("status") or "") != "queued":
            return {
                "outcome": "observed",
                "job": self._data_export_job_payload(row, include_artifact=True),
            }
        updated = self._fetchone(
            """
            UPDATE data_export_jobs
            SET status = 'running', attempt = attempt + 1, updated_at = %s
            WHERE id = %s AND owner_user_id = %s
            RETURNING *
            """,
            (str(updated_at), str(job_id), str(owner_user_id)),
        )
        return {
            "outcome": "claimed",
            "job": self._data_export_job_payload(updated, include_artifact=True),
        }

    def complete_data_export_job(
        self,
        job_id: str,
        *,
        owner_user_id: str,
        status: str,
        artifact_hash: str,
        artifact: Mapping[str, Any],
        manifest: Mapping[str, Any],
        ready_at: str,
    ) -> Dict[str, Any]:
        if status not in {"ready", "partial"}:
            raise ValueError("data export completion status is invalid")
        if self._current_uow.get() is None:
            with self.request_unit_of_work(
                correlation_id=f"data-export-complete-{job_id}",
                command_id=str(artifact_hash),
            ):
                return self.complete_data_export_job(
                    job_id,
                    owner_user_id=owner_user_id,
                    status=status,
                    artifact_hash=artifact_hash,
                    artifact=artifact,
                    manifest=manifest,
                    ready_at=ready_at,
                )
        current = self._fetchone(
            self._data_export_job_select()
            + " WHERE id = %s AND owner_user_id = %s FOR UPDATE",
            (str(job_id), str(owner_user_id)),
        )
        if current is None:
            raise KeyError("data export job not found")
        if str(current.get("status") or "") in {"ready", "partial"}:
            if str(current.get("artifact_hash") or "") != str(artifact_hash):
                raise ValueError("completed export job artifact is immutable")
            return {
                "outcome": "deduplicated",
                "job": self._data_export_job_payload(current, include_artifact=True),
            }
        if str(current.get("status") or "") != "running":
            raise ValueError("data export job is not running")
        row = self._fetchone(
            """
            UPDATE data_export_jobs
            SET status = %s, artifact_hash = %s, artifact_payload = %s,
                manifest_payload = %s, failure_code = NULL,
                ready_at = %s, updated_at = %s
            WHERE id = %s AND owner_user_id = %s
            RETURNING *
            """,
            (
                status,
                str(artifact_hash),
                Jsonb(dict(artifact)),
                Jsonb(dict(manifest)),
                str(ready_at),
                str(ready_at),
                str(job_id),
                str(owner_user_id),
            ),
        )
        return {
            "outcome": "completed",
            "job": self._data_export_job_payload(row, include_artifact=True),
        }

    def fail_data_export_job(
        self,
        job_id: str,
        *,
        owner_user_id: str,
        failure_code: str,
        updated_at: str,
    ) -> Dict[str, Any]:
        if self._current_uow.get() is None:
            with self.request_unit_of_work(
                correlation_id=f"data-export-fail-{job_id}",
                command_id=str(job_id),
            ):
                return self.fail_data_export_job(
                    job_id,
                    owner_user_id=owner_user_id,
                    failure_code=failure_code,
                    updated_at=updated_at,
                )
        current = self._fetchone(
            self._data_export_job_select()
            + " WHERE id = %s AND owner_user_id = %s FOR UPDATE",
            (str(job_id), str(owner_user_id)),
        )
        if current is None:
            raise KeyError("data export job not found")
        if str(current.get("status") or "") != "running":
            return {
                "outcome": "observed",
                "job": self._data_export_job_payload(current, include_artifact=True),
            }
        row = self._fetchone(
            """
            UPDATE data_export_jobs
            SET status = 'failed', artifact_hash = NULL, artifact_payload = NULL,
                manifest_payload = NULL, failure_code = %s, ready_at = NULL,
                updated_at = %s
            WHERE id = %s AND owner_user_id = %s
            RETURNING *
            """,
            (str(failure_code), str(updated_at), str(job_id), str(owner_user_id)),
        )
        return {
            "outcome": "failed",
            "job": self._data_export_job_payload(row, include_artifact=True),
        }

    def retry_data_export_job(
        self,
        job_id: str,
        *,
        owner_user_id: str,
        updated_at: str,
    ) -> Dict[str, Any]:
        if self._current_uow.get() is None:
            with self.request_unit_of_work(
                correlation_id=f"data-export-retry-{job_id}",
                command_id=str(job_id),
            ):
                return self.retry_data_export_job(
                    job_id,
                    owner_user_id=owner_user_id,
                    updated_at=updated_at,
                )
        current = self._fetchone(
            self._data_export_job_select()
            + " WHERE id = %s AND owner_user_id = %s FOR UPDATE",
            (str(job_id), str(owner_user_id)),
        )
        if current is None:
            return {"outcome": "notFound", "job": None}
        if str(current.get("status") or "") != "failed":
            return {
                "outcome": "observed",
                "job": self._data_export_job_payload(current, include_artifact=True),
            }
        row = self._fetchone(
            """
            UPDATE data_export_jobs
            SET status = 'queued', failure_code = NULL, updated_at = %s
            WHERE id = %s AND owner_user_id = %s
            RETURNING *
            """,
            (str(updated_at), str(job_id), str(owner_user_id)),
        )
        return {
            "outcome": "queued",
            "job": self._data_export_job_payload(row, include_artifact=True),
        }

    def expire_data_export_job(
        self,
        job_id: str,
        *,
        owner_user_id: str,
        updated_at: str,
    ) -> Dict[str, Any]:
        if self._current_uow.get() is None:
            with self.request_unit_of_work(
                correlation_id=f"data-export-expire-{job_id}",
                command_id=str(job_id),
            ):
                return self.expire_data_export_job(
                    job_id,
                    owner_user_id=owner_user_id,
                    updated_at=updated_at,
                )
        current = self._fetchone(
            self._data_export_job_select()
            + " WHERE id = %s AND owner_user_id = %s FOR UPDATE",
            (str(job_id), str(owner_user_id)),
        )
        if current is None:
            return {"outcome": "notFound", "job": None}
        if str(current.get("status") or "") == "expired":
            return {
                "outcome": "deduplicated",
                "job": self._data_export_job_payload(current, include_artifact=True),
            }
        row = self._fetchone(
            """
            UPDATE data_export_jobs
            SET status = 'expired', artifact_hash = NULL, artifact_payload = NULL,
                manifest_payload = NULL, failure_code = NULL, ready_at = NULL,
                updated_at = %s
            WHERE id = %s AND owner_user_id = %s
            RETURNING *
            """,
            (str(updated_at), str(job_id), str(owner_user_id)),
        )
        self._fetchone(
            """
            UPDATE data_export_download_credentials
            SET status = 'revoked'
            WHERE job_id = %s AND owner_user_id = %s AND status = 'active'
            RETURNING job_id
            """,
            (str(job_id), str(owner_user_id)),
        )
        return {
            "outcome": "expired",
            "job": self._data_export_job_payload(row, include_artifact=True),
        }

    def cancel_data_export_job(
        self,
        job_id: str,
        *,
        owner_user_id: str,
        updated_at: str,
    ) -> Dict[str, Any]:
        if self._current_uow.get() is None:
            with self.request_unit_of_work(
                correlation_id=f"data-export-cancel-{job_id}",
                command_id=str(job_id),
            ):
                return self.cancel_data_export_job(
                    job_id,
                    owner_user_id=owner_user_id,
                    updated_at=updated_at,
                )
        current = self._fetchone(
            self._data_export_job_select()
            + " WHERE id = %s AND owner_user_id = %s FOR UPDATE",
            (str(job_id), str(owner_user_id)),
        )
        if current is None:
            return {"outcome": "notFound", "job": None}
        if str(current.get("status") or "") in {"cancelled", "expired"}:
            return {
                "outcome": "observed",
                "job": self._data_export_job_payload(current, include_artifact=True),
            }
        row = self._fetchone(
            """
            UPDATE data_export_jobs
            SET status = 'cancelled', artifact_hash = NULL, artifact_payload = NULL,
                manifest_payload = NULL, failure_code = NULL, ready_at = NULL,
                updated_at = %s
            WHERE id = %s AND owner_user_id = %s
            RETURNING *
            """,
            (str(updated_at), str(job_id), str(owner_user_id)),
        )
        self._fetchone(
            """
            UPDATE data_export_download_credentials
            SET status = 'revoked'
            WHERE job_id = %s AND owner_user_id = %s AND status = 'active'
            RETURNING job_id
            """,
            (str(job_id), str(owner_user_id)),
        )
        return {
            "outcome": "cancelled",
            "job": self._data_export_job_payload(row, include_artifact=True),
        }

    def issue_data_export_download_credential(
        self,
        *,
        job_id: str,
        owner_user_id: str,
        token_hash: str,
        issued_at: str,
        expires_at: str,
    ) -> Dict[str, Any]:
        if self._current_uow.get() is None:
            with self.request_unit_of_work(
                correlation_id=f"data-export-download-credential-{job_id}",
                command_id=str(token_hash),
            ):
                return self.issue_data_export_download_credential(
                    job_id=job_id,
                    owner_user_id=owner_user_id,
                    token_hash=token_hash,
                    issued_at=issued_at,
                    expires_at=expires_at,
                )
        row = self._fetchone(
            """
            INSERT INTO data_export_download_credentials (
                job_id, owner_user_id, token_hash, status, generation,
                issued_at, expires_at, consumed_at
            )
            SELECT id, owner_user_id, %s, 'active', 1, %s, %s, NULL
            FROM data_export_jobs
            WHERE id = %s AND owner_user_id = %s
            ON CONFLICT (job_id) DO UPDATE
            SET token_hash = EXCLUDED.token_hash,
                status = 'active',
                generation = data_export_download_credentials.generation + 1,
                issued_at = EXCLUDED.issued_at,
                expires_at = EXCLUDED.expires_at,
                consumed_at = NULL
            RETURNING job_id, owner_user_id, token_hash, status, generation,
                issued_at, expires_at, consumed_at
            """,
            (
                str(token_hash),
                str(issued_at),
                str(expires_at),
                str(job_id),
                str(owner_user_id),
            ),
        )
        if row is None:
            return {"outcome": "notFound", "credential": None}
        return {"outcome": "issued", "credential": self._data_export_credential_payload(row)}

    def consume_data_export_download_credential(
        self,
        *,
        job_id: str,
        owner_user_id: str,
        token_hash: str,
        consumed_at: str,
    ) -> Dict[str, Any]:
        if self._current_uow.get() is None:
            with self.request_unit_of_work(
                correlation_id=f"data-export-download-consume-{job_id}",
                command_id=str(token_hash),
            ):
                return self.consume_data_export_download_credential(
                    job_id=job_id,
                    owner_user_id=owner_user_id,
                    token_hash=token_hash,
                    consumed_at=consumed_at,
                )
        row = self._fetchone(
            """
            UPDATE data_export_download_credentials
            SET status = 'consumed', consumed_at = %s
            WHERE job_id = %s
                AND owner_user_id = %s
                AND token_hash = %s
                AND status = 'active'
                AND expires_at > %s
                AND EXISTS (
                    SELECT 1
                    FROM users
                    WHERE users.id = data_export_download_credentials.owner_user_id
                        AND COALESCE(users.payload->>'deletionState', 'active') = 'active'
                )
            RETURNING job_id, owner_user_id, token_hash, status, generation,
                issued_at, expires_at, consumed_at
            """,
            (
                str(consumed_at),
                str(job_id),
                str(owner_user_id),
                str(token_hash),
                str(consumed_at),
            ),
        )
        if row is None:
            return {"outcome": "invalid", "credential": None}
        return {"outcome": "consumed", "credential": self._data_export_credential_payload(row)}

    @staticmethod
    def _data_export_credential_payload(row: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "jobId": str(row.get("job_id") or ""),
            "ownerUserId": str(row.get("owner_user_id") or ""),
            "tokenHash": str(row.get("token_hash") or ""),
            "status": str(row.get("status") or ""),
            "generation": int(row.get("generation") or 0),
            "issuedAt": PostgresStore._iso_value(row.get("issued_at")),
            "expiresAt": PostgresStore._iso_value(row.get("expires_at")),
            "consumedAt": (
                None
                if row.get("consumed_at") is None
                else PostgresStore._iso_value(row.get("consumed_at"))
            ),
        }

    def create_rights_request(self, request: DataRightsRequest) -> Dict[str, Any]:
        if not isinstance(request, DataRightsRequest):
            raise TypeError("rights request contract is required")
        if self._current_uow.get() is None:
            with self.request_unit_of_work(
                correlation_id=f"rights-request-{request.request_id}",
                command_id=request.command_id_hash,
            ):
                return self.create_rights_request(request)
        row = self._fetchone(
            """
            INSERT INTO rights_requests (
                id, subject_id, action, scope, scope_hash, command_id,
                command_hash, identity_proof_id, status, contract_version,
                created_at, updated_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (subject_id, command_id) DO NOTHING
            RETURNING id, subject_id, action, scope_hash, command_id,
                command_hash, identity_proof_id, status, contract_version,
                created_at, updated_at
            """,
            (
                request.request_id,
                request.subject_hash,
                request.action,
                {"scopeHash": request.scope_hash},
                request.scope_hash,
                request.command_id_hash,
                request.payload_hash,
                request.identity_proof_hash,
                request.status,
                1,
                request.created_at,
                request.updated_at,
            ),
        )
        outcome = "created"
        if row is None:
            row = self._fetchone(
                """
                SELECT id, subject_id, action, scope_hash, command_id,
                    command_hash, identity_proof_id, status, contract_version,
                    created_at, updated_at
                FROM rights_requests
                WHERE subject_id = %s AND command_id = %s
                FOR UPDATE
                """,
                (request.subject_hash, request.command_id_hash),
            )
            outcome = "deduplicated"
        if row is None:
            raise RuntimeError("rights request insert did not produce a row")
        if str(row.get("command_hash") or "") != request.payload_hash:
            raise DataRightsCommandConflict(
                "commandId cannot be reused with a different payload"
            )
        return {"outcome": outcome, "request": self._rights_request_payload(row)}

    def get_rights_request(self, request_id: str) -> Optional[Dict[str, Any]]:
        row = self._fetchone(
            """
            SELECT id, subject_id, action, scope_hash, command_id,
                command_hash, identity_proof_id, status, contract_version,
                created_at, updated_at
            FROM rights_requests
            WHERE id = %s
            """,
            (str(request_id),),
        )
        return None if row is None else self._rights_request_payload(row)

    def record_rights_execution(
        self,
        request_id: str,
        *,
        module_id: str,
        resource_type: str,
        execution_id_hash: str,
        outcome: str,
        evidence_id_hash: Optional[str] = None,
        updated_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        normalized_outcome = str(outcome or "")
        if normalized_outcome not in EXECUTION_OUTCOMES:
            raise ValueError("outcome is unsupported")
        if self._current_uow.get() is None:
            with self.request_unit_of_work(
                correlation_id=f"rights-execution-{request_id}",
                command_id=str(execution_id_hash),
            ):
                return self.record_rights_execution(
                    request_id,
                    module_id=module_id,
                    resource_type=resource_type,
                    execution_id_hash=execution_id_hash,
                    outcome=normalized_outcome,
                    evidence_id_hash=evidence_id_hash,
                    updated_at=updated_at,
                )
        request = self.get_rights_request(request_id)
        if request is None:
            raise KeyError("rights request not found")
        current = self._fetchone(
            """
            SELECT id, request_id, module_id, resource_type, outcome, attempt,
                error_code, started_at, finished_at, evidence_event_id_hash
            FROM rights_executions
            WHERE request_id = %s AND module_id = %s AND resource_type = %s
            ORDER BY attempt DESC
            LIMIT 1
            FOR UPDATE
            """,
            (str(request_id), str(module_id), str(resource_type)),
        )
        if current is not None and str(current.get("id") or "") == str(execution_id_hash):
            if str(current.get("outcome") or "") != normalized_outcome or current.get("evidence_event_id_hash") != evidence_id_hash:
                raise DataRightsExecutionConflict(
                    "execution id cannot be reused with different execution data"
                )
            return {
                "outcome": "deduplicated",
                "request": request,
                "execution": self._rights_execution_payload(current),
            }
        attempt = int(current.get("attempt") or 0) + 1 if current is not None else 1
        timestamp = updated_at or self._now()
        row = self._fetchone(
            """
            INSERT INTO rights_executions (
                id, request_id, module_id, resource_type, outcome, attempt,
                error_code, evidence_event_id_hash, started_at, finished_at,
                receipt_id
            )
            VALUES (%s, %s, %s, %s, %s, %s, NULL, %s, %s, %s, NULL)
            RETURNING id, request_id, module_id, resource_type, outcome, attempt,
                started_at, finished_at, evidence_event_id_hash
            """,
            (
                str(execution_id_hash),
                str(request_id),
                str(module_id),
                str(resource_type),
                normalized_outcome,
                attempt,
                evidence_id_hash,
                timestamp,
                timestamp,
            ),
        )
        if row is None:
            raise RuntimeError("rights execution insert did not produce a row")
        latest = self._fetchall(
            """
            SELECT DISTINCT ON (module_id, resource_type) outcome
            FROM rights_executions
            WHERE request_id = %s
            ORDER BY module_id, resource_type, attempt DESC
            """,
            (str(request_id),),
        )
        request_status = aggregate_data_rights_status(
            [str(item.get("outcome") or "") for item in latest]
        )
        updated_request = self._fetchone(
            """
            UPDATE rights_requests
            SET status = %s, updated_at = %s
            WHERE id = %s
            RETURNING id, subject_id, action, scope_hash, command_id,
                command_hash, identity_proof_id, status, contract_version,
                created_at, updated_at
            """,
            (request_status, timestamp, str(request_id)),
        )
        if updated_request is None:
            raise RuntimeError("rights request status update did not produce a row")
        return {
            "outcome": "updated" if current is not None else "recorded",
            "request": self._rights_request_payload(updated_request),
            "execution": self._rights_execution_payload(row),
        }

    def append_resource_deletion_receipt(
        self,
        *,
        receipt_id: str,
        request_id: str,
        execution_id_hash: str,
        module_id: str,
        resource_scope_hash: str,
        outcome: str,
        receipt_hash: str,
        evidence_event_id_hash: Optional[str] = None,
        created_at: Optional[str] = None,
        retention_until: Optional[str] = None,
    ) -> Dict[str, Any]:
        if str(outcome or "") not in {"completed", "partial", "unsupported", "failed"}:
            raise ValueError("receipt outcome is unsupported")
        if self._current_uow.get() is None:
            with self.request_unit_of_work(
                correlation_id=f"rights-receipt-{receipt_id}",
                command_id=str(receipt_id),
            ):
                return self.append_resource_deletion_receipt(
                    receipt_id=receipt_id,
                    request_id=request_id,
                    execution_id_hash=execution_id_hash,
                    module_id=module_id,
                    resource_scope_hash=resource_scope_hash,
                    outcome=outcome,
                    receipt_hash=receipt_hash,
                    evidence_event_id_hash=evidence_event_id_hash,
                    created_at=created_at,
                    retention_until=retention_until,
                )
        if self.get_rights_request(request_id) is None:
            raise KeyError("rights request not found")
        timestamp = created_at or self._now()
        row = self._fetchone(
            """
            INSERT INTO resource_deletion_receipts (
                id, request_id, execution_id, module_id, resource_scope_hash,
                outcome, evidence_event_id_hash, receipt_hash, created_at,
                retention_until
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (id) DO NOTHING
            RETURNING id, request_id, execution_id, module_id, resource_scope_hash,
                outcome, evidence_event_id_hash, receipt_hash, created_at,
                retention_until
            """,
            (
                str(receipt_id),
                str(request_id),
                str(execution_id_hash),
                str(module_id),
                str(resource_scope_hash),
                str(outcome),
                evidence_event_id_hash,
                str(receipt_hash),
                timestamp,
                retention_until,
            ),
        )
        result = "appended"
        if row is None:
            row = self._fetchone(
                """
                SELECT id, request_id, execution_id, module_id, resource_scope_hash,
                    outcome, evidence_event_id_hash, receipt_hash, created_at,
                    retention_until
                FROM resource_deletion_receipts
                WHERE id = %s
                """,
                (str(receipt_id),),
            )
            result = "deduplicated"
        if row is None:
            raise RuntimeError("resource deletion receipt insert did not produce a row")
        existing = self._rights_receipt_payload(row)
        if existing["receiptHash"] != str(receipt_hash) or existing["requestId"] != str(request_id):
            raise ValueError("resource deletion receipt is append-only")
        return {"outcome": result, "receipt": existing}

    def record_rights_external_effect_receipt(
        self,
        receipt: DataRightsExternalEffectReceipt,
    ) -> Dict[str, Any]:
        """Append a value-free external-effect receipt with request-owner fencing."""

        if not isinstance(receipt, DataRightsExternalEffectReceipt):
            raise TypeError("external effect receipt contract is required")
        if self._current_uow.get() is None:
            with self.request_unit_of_work(
                correlation_id=f"rights-external-effect-{receipt.request_id}",
                command_id=receipt.observation_hash,
            ):
                return self.record_rights_external_effect_receipt(receipt)
        request = self.get_rights_request(receipt.request_id)
        if request is None:
            raise KeyError("rights request not found")
        if str(request.get("subjectHash") or "") != receipt.owner_subject_hash:
            raise ValueError("external effect receipt owner does not match rights request")
        payload = receipt.persistence_payload()
        row = self._fetchone(
            """
            INSERT INTO rights_external_effect_receipts (
                id, request_id, owner_subject_hash, domain, effect_identity_hash,
                state, provider_receipt_present, reason_code, observation_hash,
                observed_at, evidence_hash, retention_until
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (observation_hash) DO NOTHING
            RETURNING id, request_id, owner_subject_hash, domain, effect_identity_hash,
                state, provider_receipt_present, reason_code, observation_hash,
                observed_at, evidence_hash, retention_until
            """,
            (
                payload["id"],
                payload["requestId"],
                payload["ownerSubjectHash"],
                payload["domain"],
                payload["effectIdentityHash"],
                payload["state"],
                payload["providerReceiptPresent"],
                payload["reasonCode"],
                payload["observationHash"],
                payload["observedAt"],
                payload["evidenceHash"],
                payload["retentionUntil"],
            ),
        )
        outcome = "appended"
        if row is None:
            row = self._fetchone(
                """
                SELECT id, request_id, owner_subject_hash, domain, effect_identity_hash,
                    state, provider_receipt_present, reason_code, observation_hash,
                    observed_at, evidence_hash, retention_until
                FROM rights_external_effect_receipts
                WHERE observation_hash = %s
                FOR UPDATE
                """,
                (receipt.observation_hash,),
            )
            outcome = "deduplicated"
        if row is None:
            raise RuntimeError("external effect receipt insert did not produce a row")
        persisted = self._rights_external_effect_receipt_payload(row)
        persisted_receipt = receipt_from_persistence(persisted)
        if persisted_receipt.observation_hash != receipt.observation_hash:
            raise ValueError("external effect receipt is append-only")
        return {"outcome": outcome, "receipt": persisted_receipt.projection_observation()}

    def list_rights_external_effect_receipts(self, request_id: str) -> List[Dict[str, Any]]:
        rows = self._fetchall(
            """
            SELECT id, request_id, owner_subject_hash, domain, effect_identity_hash,
                state, provider_receipt_present, reason_code, observation_hash,
                observed_at, evidence_hash, retention_until
            FROM rights_external_effect_receipts
            WHERE request_id = %s
            ORDER BY observed_at ASC, id ASC
            """,
            (str(request_id or "").strip(),),
        )
        return [
            receipt_from_persistence(
                self._rights_external_effect_receipt_payload(row)
            ).projection_observation()
            for row in rows
        ]

    def summarize_rights_external_effect_reconciliation(
        self,
        *,
        domains: Optional[Iterable[str]] = None,
    ) -> Dict[str, Any]:
        """Return latest state counts without exposing owners or effect keys."""

        normalized_domains = (
            None
            if domains is None
            else tuple(
                sorted(
                    {
                        str(domain or "").strip()
                        for domain in domains
                        if str(domain or "").strip()
                    }
                )
            )
        )
        domain_filter = ""
        params: tuple[object, ...] = ()
        if normalized_domains is not None:
            domain_filter = "WHERE domain = ANY(%s)"
            params = (list(normalized_domains),)
        rows = self._fetchall(
            f"""
            WITH ranked AS (
                SELECT state,
                    ROW_NUMBER() OVER (
                        PARTITION BY request_id, effect_identity_hash
                        ORDER BY observed_at DESC, id DESC
                    ) AS position
                FROM rights_external_effect_receipts
                {domain_filter}
            )
            SELECT state, COUNT(*) AS count
            FROM ranked
            WHERE position = 1
            GROUP BY state
            ORDER BY state
            """,
            params,
        )
        state_counts = {
            str(row.get("state") or "unknown"): int(row.get("count") or 0)
            for row in rows
        }
        effect_count = sum(state_counts.values())
        anomaly_count = sum(
            count
            for state, count in state_counts.items()
            if state in {"failed", "unknown"}
        )
        return {
            "healthy": anomaly_count == 0,
            "effectCount": effect_count,
            "anomalyCount": anomaly_count,
            "stateCounts": state_counts,
        }

    def record_rights_access_revocation_outbox(
        self,
        *,
        event_id: str,
        request_id: str,
        user_id: str,
        auth_epoch: int,
        provider_capability_state: str,
        session_revocation: Dict[str, Any],
        delegated_grant_revocation: Dict[str, Any],
        created_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        normalized_request_id = str(request_id or "").strip()
        normalized_user_id = str(user_id or "").strip()
        if not normalized_request_id or not normalized_user_id:
            raise ValueError("request_id and user_id are required")
        if int(auth_epoch) < 0:
            raise ValueError("auth_epoch must be non-negative")
        if provider_capability_state != "revoked":
            raise ValueError("provider capability state must be revoked")
        if self._current_uow.get() is None:
            with self.request_unit_of_work(
                correlation_id=f"rights-access-revocation-{normalized_request_id}",
                command_id=str(event_id),
            ):
                return self.record_rights_access_revocation_outbox(
                    event_id=event_id,
                    request_id=normalized_request_id,
                    user_id=normalized_user_id,
                    auth_epoch=auth_epoch,
                    provider_capability_state=provider_capability_state,
                    session_revocation=session_revocation,
                    delegated_grant_revocation=delegated_grant_revocation,
                    created_at=created_at,
                )
        timestamp = created_at or self._now()
        payload = {
            "schemaVersion": 1,
            "sessionRevocation": {
                "scope": str(session_revocation.get("scope") or ""),
                "revocationReceiptId": str(session_revocation.get("revocationReceiptId") or ""),
                "revokedFamilyCount": int(session_revocation.get("revokedFamilyCount") or 0),
                "revokedSessionCount": int(session_revocation.get("revokedSessionCount") or 0),
            },
            "delegatedGrantRevocation": {
                "revokedGrantCount": int(delegated_grant_revocation.get("revokedGrantCount") or 0),
            },
        }
        row = self._fetchone(
            """
            INSERT INTO rights_access_revocation_outbox (
                id, request_id, user_id, event_type, auth_epoch,
                provider_capability_state, status, payload, created_at
            )
            VALUES (%s, %s, %s, 'RightsAccessRevoked', %s, %s, 'pending', %s, %s)
            ON CONFLICT (request_id, event_type) DO NOTHING
            RETURNING id, request_id, user_id, event_type, auth_epoch,
                provider_capability_state, status, payload, created_at, dispatched_at
            """,
            (
                str(event_id),
                normalized_request_id,
                normalized_user_id,
                int(auth_epoch),
                provider_capability_state,
                payload,
                timestamp,
            ),
            commit=True,
        )
        outcome = "recorded"
        if row is None:
            row = self._fetchone(
                """
                SELECT id, request_id, user_id, event_type, auth_epoch,
                    provider_capability_state, status, payload, created_at, dispatched_at
                FROM rights_access_revocation_outbox
                WHERE request_id = %s AND event_type = 'RightsAccessRevoked'
                """,
                (normalized_request_id,),
            )
            outcome = "deduplicated"
        if row is None:
            raise RuntimeError("rights access revocation outbox insert did not produce a row")
        record = self._rights_access_revocation_outbox_payload(row)
        if any(
            (
                record["id"] != str(event_id),
                record["userId"] != normalized_user_id,
                record["authEpoch"] != int(auth_epoch),
                record["providerCapabilityState"] != provider_capability_state,
            )
        ):
            raise ValueError("rights access revocation outbox is immutable")
        return {"outcome": outcome, "event": record}

    def list_rights_access_revocation_outbox(self, request_id: str) -> List[Dict[str, Any]]:
        rows = self._fetchall(
            """
            SELECT id, request_id, user_id, event_type, auth_epoch,
                provider_capability_state, status, payload, created_at, dispatched_at
            FROM rights_access_revocation_outbox
            WHERE request_id = %s
            ORDER BY created_at ASC, id ASC
            """,
            (str(request_id or "").strip(),),
        )
        return [self._rights_access_revocation_outbox_payload(row) for row in rows]

    def summarize_rights_request(self, request_id: str) -> Optional[Dict[str, Any]]:
        request = self.get_rights_request(request_id)
        if request is None:
            return None
        executions = self._fetchall(
            """
            SELECT id, request_id, module_id, resource_type, outcome, attempt,
                started_at, finished_at, evidence_event_id_hash
            FROM rights_executions
            WHERE request_id = %s
            ORDER BY module_id, resource_type, attempt DESC
            """,
            (str(request_id),),
        )
        receipts = self._fetchall(
            """
            SELECT id, request_id, execution_id, module_id, resource_scope_hash,
                outcome, evidence_event_id_hash, receipt_hash, created_at,
                retention_until
            FROM resource_deletion_receipts
            WHERE request_id = %s
            ORDER BY created_at ASC, id ASC
            """,
            (str(request_id),),
        )
        return {
            "request": request,
            "executions": [self._rights_execution_payload(row) for row in executions],
            "receipts": [self._rights_receipt_payload(row) for row in receipts],
        }

    def upsert_user(self, phone: str, nickname: str) -> Dict[str, Any]:
        user_id = stable_user_id(phone)
        if self._current_uow.get() is None:
            with self.auth_user_operation(user_id):
                return self.upsert_user(phone, nickname)
        existing = self.get_user(user_id) or {}
        guard_account_upsert(existing)
        user = {
            "id": user_id,
            "phone": phone,
            "nickname": nickname or "寻梦环游用户",
            "updatedAt": self._now(),
            "restoreCount": int(existing.get("restoreCount") or 0),
            "deletionState": "active",
            "accessState": "active",
            "authEpoch": int(existing.get("authEpoch") or 0),
            "providerCapabilityState": str(
                existing.get("providerCapabilityState") or "enabled"
            ),
        }
        row = self._fetchone(
            """
            INSERT INTO users (id, phone, nickname, payload, updated_at)
            VALUES (%s, %s, %s, %s, NOW())
            ON CONFLICT (id) DO UPDATE SET
                phone = EXCLUDED.phone,
                nickname = EXCLUDED.nickname,
                payload = EXCLUDED.payload,
                updated_at = NOW()
            RETURNING payload
            """,
            (user_id, phone, user["nickname"], user),
            commit=True,
        )
        return deepcopy(row["payload"])

    def get_user(self, user_id: str) -> Optional[Dict[str, Any]]:
        row = self._fetchone(
            "SELECT payload FROM users WHERE id = %s",
            (user_id,),
        )
        return None if row is None else deepcopy(row["payload"])

    def soft_delete_user(
        self,
        user_id: str,
        *,
        phone: str,
        requested_at_iso: Optional[str] = None,
        deletion_request_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        user = self.get_user(user_id)
        if user is None:
            return None
        if user.get("deletionState") == "purged":
            return None
        if self._normalized_phone(str(user.get("phone") or "")) != self._normalized_phone(phone):
            return None

        if (
            user.get("deletionState") == "softDeleted"
            and user.get("accessState") == "suspended_restorable"
        ):
            return deepcopy(user)

        requested_at = self._parse_iso_datetime(requested_at_iso) if requested_at_iso else datetime.now(timezone.utc)
        purge_after = requested_at + timedelta(days=30)
        item = deepcopy(user)
        item["deletionState"] = "softDeleted"
        item["accessState"] = "suspended_restorable"
        item["authEpoch"] = int(item.get("authEpoch") or 0) + 1
        item["providerCapabilityState"] = "revoked"
        item["deletedAt"] = requested_at.isoformat()
        item["purgeAfter"] = purge_after.isoformat()
        item["restoreDeadline"] = purge_after.isoformat()
        item["retentionDays"] = 30
        item["dataExportSupported"] = True
        item["dataExportState"] = "availableBeforeDeletionOnly"
        item["restoreLimit"] = 1
        item["restoreCount"] = int(item.get("restoreCount") or 0)
        item.setdefault("retentionHolds", [])
        if deletion_request_id:
            item["deletionRequestId"] = str(deletion_request_id)
        item["updatedAt"] = self._now()

        row = self._fetchone(
            """
            UPDATE users
            SET payload = %s, updated_at = NOW()
            WHERE id = %s
              AND COALESCE(payload->>'deletionState', 'active') <> 'purged'
            RETURNING payload
            """,
            (item, user_id),
            commit=True,
        )
        return None if row is None else deepcopy(row["payload"])

    def restore_user(
        self,
        user_id: str,
        *,
        phone: str,
        nickname: str = "",
        restored_at_iso: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        if self._current_uow.get() is None:
            with self.auth_user_operation(user_id):
                return self.restore_user(
                    user_id,
                    phone=phone,
                    nickname=nickname,
                    restored_at_iso=restored_at_iso,
                )
        user = self.get_user(user_id)
        if user is None:
            return None
        if self._normalized_phone(str(user.get("phone") or "")) != self._normalized_phone(phone):
            return None

        restored_at = restored_at_iso or self._now()
        if account_restore_block_reason(user, restored_at) is not None:
            return None
        item = deepcopy(user)
        item["nickname"] = nickname or item.get("nickname") or "寻梦环游用户"
        item["deletionState"] = "active"
        item["accessState"] = "active"
        item["restoreCount"] = int(item.get("restoreCount") or 0) + 1
        item["restoredAt"] = restored_at
        item["updatedAt"] = restored_at
        for key in (
            "deletedAt",
            "purgeAfter",
            "restoreDeadline",
            "retentionDays",
            "dataExportSupported",
            "dataExportState",
            "restoreLimit",
            "deletionRequestId",
        ):
            item.pop(key, None)

        row = self._fetchone(
            """
            UPDATE users
            SET phone = %s, nickname = %s, payload = %s, updated_at = NOW()
            WHERE id = %s AND payload->>'deletionState' = 'softDeleted'
            RETURNING payload
            """,
            (phone, item["nickname"], item, user_id),
            commit=True,
        )
        return None if row is None else deepcopy(row["payload"])

    def purge_expired_deleted_users(self, cutoff_iso: str) -> List[Dict[str, Any]]:
        if self._current_uow.get() is None:
            with self.request_unit_of_work(
                correlation_id=f"account-purge-{uuid.uuid4().hex}",
                command_id="purgeExpiredDeletedUsers",
            ):
                return self.purge_expired_deleted_users(cutoff_iso)
        cutoff = self._parse_iso_datetime(cutoff_iso)
        rows = self._fetchall(
            """
            SELECT id, payload FROM users
            WHERE payload->>'deletionState' = 'softDeleted'
            ORDER BY id
            """,
        )
        purged: List[Dict[str, Any]] = []
        for row in rows:
            user_id = str(row.get("id") or row["payload"].get("id") or "")
            user = deepcopy(row["payload"])
            if not user_id or account_purge_block_reason(user, cutoff) is not None:
                continue
            self._fetchone(
                "SELECT pg_advisory_xact_lock(hashtext(%s)) AS locked",
                (f"auth-user:{user_id}",),
            )
            self._fetchone(
                "SELECT pg_advisory_xact_lock(hashtext(%s)) AS locked",
                (f"knowledge:{user_id}",),
            )
            locked_user = self._fetchone(
                "SELECT id, payload FROM users WHERE id = %s FOR UPDATE",
                (user_id,),
            )
            if locked_user is None:
                continue
            user = deepcopy(locked_user["payload"])
            if account_purge_block_reason(user, cutoff) is not None:
                continue
            cleanup_counts = self._terminal_account_cleanup_counts(user_id)
            receipt = self._record_account_purge_receipt(
                user_id=user_id,
                account=user,
                purged_at=cutoff.isoformat(),
            )
            self._fetchall(
                """
                UPDATE voice_clone_slots
                SET status = 'retired', updated_at = NOW()
                WHERE user_id = %s AND status NOT IN ('retired', 'deleted')
                RETURNING provider_speaker_id
                """,
                (user_id,),
            )
            self._fetchall(
                "DELETE FROM kb_changes WHERE user_id = %s RETURNING revision",
                (user_id,),
            )
            self._fetchall(
                "DELETE FROM kb_operation_receipts WHERE user_id = %s RETURNING operation_id",
                (user_id,),
            )
            self._fetchall(
                "DELETE FROM kb_change_feed_state WHERE user_id = %s RETURNING user_id",
                (user_id,),
            )
            self._fetchall(
                "DELETE FROM session_events WHERE user_id = %s RETURNING id",
                (user_id,),
            )
            self._fetchall(
                "DELETE FROM realtime_voice_session_tickets WHERE user_id = %s RETURNING id",
                (user_id,),
            )
            self._fetchall(
                "DELETE FROM token_families WHERE user_id = %s RETURNING id",
                (user_id,),
            )
            self._fetchall(
                "DELETE FROM auth_sessions WHERE user_id = %s RETURNING payload",
                (user_id,),
            )
            self._fetchone(
                """
                SELECT deleted_grant_events, deleted_access_grants, deleted_relationships
                FROM purge_delegated_access_for_subject(%s)
                """,
                (user_id,),
            )
            for table in (
                "profiles",
                "password_credentials",
                "kb_snapshots",
                "memories",
                "archive_items",
                "mailbox_letters",
                "family_members",
                "care_snapshots",
                "echo_delayed_replies",
                "echo_delayed_reply_answers",
                "push_device_tokens",
                "voice_profiles",
                "digital_human_sessions",
            ):
                self._fetchall(
                    f"DELETE FROM {table} WHERE user_id = %s RETURNING user_id",
                    (user_id,),
                )
            tombstone = {
                "id": user_id,
                "phone": "",
                "nickname": "",
                "deletionState": "purged",
                "accessState": "purged",
                "authEpoch": int(user.get("authEpoch") or 0),
                "providerCapabilityState": "revoked",
                "purgedAt": cutoff.isoformat(),
                "restoreCount": int(user.get("restoreCount") or 0),
                "terminalPurgeReceiptId": receipt["id"],
            }
            updated = self._fetchone(
                """
                UPDATE users
                SET phone = %s, nickname = %s, payload = %s, updated_at = NOW()
                WHERE id = %s
                RETURNING payload
                """,
                ("", "", tombstone, user_id),
                commit=True,
            )
            if updated is not None:
                record_terminal_cleanup_plan(
                    self,
                    request_id=str(user.get("deletionRequestId") or ""),
                    terminal_purge_receipt_id=str(receipt["id"]),
                    updated_at=cutoff.isoformat(),
                    resource_counts=cleanup_counts,
                    retention_until=None,
                )
                purged.append(deepcopy(updated["payload"]))
        return purged

    def _terminal_account_cleanup_counts(self, user_id: str) -> Dict[str, int]:
        """Capture local resource counts before a terminal account purge.

        The counts become part of a hashed resource-scope receipt only.  They
        are not exposed as a new PII-bearing audit record.
        """

        def count_query(query: str, params: tuple[Any, ...]) -> int:
            row = self._fetchone(query, params)
            return int((row or {}).get("count") or 0)

        counts = {
            "profile": count_query("SELECT COUNT(*) AS count FROM profiles WHERE user_id = %s", (user_id,)),
            "passwordCredential": count_query("SELECT COUNT(*) AS count FROM password_credentials WHERE user_id = %s", (user_id,)),
            "knowledgeSnapshot": count_query("SELECT COUNT(*) AS count FROM kb_snapshots WHERE user_id = %s", (user_id,)),
            "knowledgeChange": count_query("SELECT COUNT(*) AS count FROM kb_changes WHERE user_id = %s", (user_id,)),
            "knowledgeReceipt": count_query("SELECT COUNT(*) AS count FROM kb_operation_receipts WHERE user_id = %s", (user_id,)),
            "knowledgeFeedState": count_query("SELECT COUNT(*) AS count FROM kb_change_feed_state WHERE user_id = %s", (user_id,)),
            "memory": count_query("SELECT COUNT(*) AS count FROM memories WHERE user_id = %s", (user_id,)),
            "archive": count_query("SELECT COUNT(*) AS count FROM archive_items WHERE user_id = %s", (user_id,)),
            "mailbox": count_query("SELECT COUNT(*) AS count FROM mailbox_letters WHERE user_id = %s", (user_id,)),
            "familyMember": count_query("SELECT COUNT(*) AS count FROM family_members WHERE user_id = %s", (user_id,)),
            "familyRelationship": count_query("SELECT COUNT(*) AS count FROM family_relationships WHERE owner_subject_id = %s OR member_subject_id = %s", (user_id, user_id)),
            "accessGrant": count_query(
                """
                SELECT COUNT(*) AS count
                FROM access_grants
                WHERE grantor_subject_id = %s
                   OR grantee_subject_id = %s
                   OR relationship_id IN (
                       SELECT id FROM family_relationships
                       WHERE owner_subject_id = %s OR member_subject_id = %s
                   )
                """,
                (user_id, user_id, user_id, user_id),
            ),
            "grantEvent": count_query(
                """
                SELECT COUNT(*) AS count
                FROM grant_events
                WHERE relationship_id IN (
                    SELECT relationship_id FROM access_grants
                    WHERE grantor_subject_id = %s OR grantee_subject_id = %s
                    UNION
                    SELECT id FROM family_relationships
                    WHERE owner_subject_id = %s OR member_subject_id = %s
                )
                """,
                (user_id, user_id, user_id, user_id),
            ),
            "care": count_query("SELECT COUNT(*) AS count FROM care_snapshots WHERE user_id = %s", (user_id,)),
            "echo": count_query("SELECT COUNT(*) AS count FROM echo_delayed_replies WHERE user_id = %s", (user_id,)),
            "pushToken": count_query("SELECT COUNT(*) AS count FROM push_device_tokens WHERE user_id = %s", (user_id,)),
            "voiceProfile": count_query("SELECT COUNT(*) AS count FROM voice_profiles WHERE user_id = %s", (user_id,)),
            "voiceCloneSlotRetired": count_query("SELECT COUNT(*) AS count FROM voice_clone_slots WHERE user_id = %s AND status NOT IN ('retired', 'deleted')", (user_id,)),
            "digitalHumanSession": count_query("SELECT COUNT(*) AS count FROM digital_human_sessions WHERE user_id = %s", (user_id,)),
            "authSession": count_query("SELECT COUNT(*) AS count FROM auth_sessions WHERE user_id = %s", (user_id,)),
            "authTokenFamily": count_query("SELECT COUNT(*) AS count FROM token_families WHERE user_id = %s", (user_id,)),
            "authSessionEvent": count_query("SELECT COUNT(*) AS count FROM session_events WHERE user_id = %s", (user_id,)),
            "realtimeVoiceSessionTicket": count_query(
                "SELECT COUNT(*) AS count FROM realtime_voice_session_tickets WHERE user_id = %s",
                (user_id,),
            ),
        }
        counts.update(self.owner_truth_data_rights_counts(user_id))
        return counts

    def _record_account_purge_receipt(
        self,
        *,
        user_id: str,
        account: Dict[str, Any],
        purged_at: str,
    ) -> Dict[str, Any]:
        receipt = build_account_purge_receipt(
            user_id=user_id,
            account=account,
            purged_at=purged_at,
        )
        row = self._fetchone(
            """
            INSERT INTO account_purge_receipts (
                id, subject_hash, deletion_request_id_hash, deleted_at,
                purge_after, purged_at, restore_count, receipt_hash,
                contract_version
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (subject_hash) DO NOTHING
            RETURNING id, subject_hash, deletion_request_id_hash, deleted_at,
                purge_after, purged_at, restore_count, receipt_hash,
                contract_version
            """,
            (
                receipt["id"],
                receipt["subjectHash"],
                receipt["deletionRequestIdHash"],
                receipt["deletedAt"],
                receipt["purgeAfter"],
                receipt["purgedAt"],
                receipt["restoreCount"],
                receipt["receiptHash"],
                receipt["schemaVersion"],
            ),
            commit=True,
        )
        if row is None:
            row = self._fetchone(
                """
                SELECT id, subject_hash, deletion_request_id_hash, deleted_at,
                    purge_after, purged_at, restore_count, receipt_hash,
                    contract_version
                FROM account_purge_receipts
                WHERE subject_hash = %s
                """,
                (receipt["subjectHash"],),
            )
        if row is None:
            raise RuntimeError("account purge receipt insert did not produce a row")
        stored = self._account_purge_receipt_payload(row)
        if stored["receiptHash"] != receipt["receiptHash"]:
            raise ValueError("account purge receipt is append-only")
        return stored

    def get_account_purge_receipt(self, user_id: str) -> Optional[Dict[str, Any]]:
        row = self._fetchone(
            """
            SELECT id, subject_hash, deletion_request_id_hash, deleted_at,
                purge_after, purged_at, restore_count, receipt_hash,
                contract_version
            FROM account_purge_receipts
            WHERE subject_hash = %s
            """,
            (account_purge_subject_hash(user_id),),
        )
        return None if row is None else self._account_purge_receipt_payload(row)

    @staticmethod
    def _account_purge_receipt_payload(row: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "id": str(row.get("id") or ""),
            "subjectHash": str(row.get("subject_hash") or ""),
            "deletionRequestIdHash": row.get("deletion_request_id_hash"),
            "deletedAt": (
                None
                if row.get("deleted_at") is None
                else PostgresStore._iso_value(row.get("deleted_at"))
            ),
            "purgeAfter": (
                None
                if row.get("purge_after") is None
                else PostgresStore._iso_value(row.get("purge_after"))
            ),
            "purgedAt": PostgresStore._iso_value(row.get("purged_at")),
            "restoreCount": int(row.get("restore_count") or 0),
            "receiptHash": str(row.get("receipt_hash") or ""),
            "schemaVersion": int(row.get("contract_version") or 1),
            "terminalState": "purged",
        }

    def save_profile(self, user_id: str, profile: Dict[str, Any]) -> Dict[str, Any]:
        item = deepcopy(profile)
        item["userId"] = user_id
        item["updatedAt"] = self._now()
        row = self._fetchone(
            """
            INSERT INTO profiles (user_id, payload, updated_at)
            VALUES (%s, %s, NOW())
            ON CONFLICT (user_id) DO UPDATE SET
                payload = EXCLUDED.payload || CASE WHEN profiles.payload ? 'avatar' THEN jsonb_build_object('avatar', profiles.payload->'avatar') ELSE '{}'::jsonb END,
                updated_at = NOW()
            RETURNING payload
            """,
            (user_id, item),
            commit=True,
        )
        return deepcopy(row["payload"])

    def save_profile_avatar(self, user_id: str, avatar: Dict[str, Any]) -> Dict[str, Any]:
        item = {"userId": user_id, "avatar": deepcopy(avatar), "updatedAt": self._now()}
        row = self._fetchone(
            """
            INSERT INTO profiles (user_id, payload, updated_at)
            VALUES (%s, %s, NOW())
            ON CONFLICT (user_id) DO UPDATE SET
                payload = profiles.payload || EXCLUDED.payload,
                updated_at = NOW()
            RETURNING payload
            """, (user_id, item), commit=True,
        )
        return deepcopy(row["payload"])

    def get_profile(self, user_id: str) -> Optional[Dict[str, Any]]:
        row = self._fetchone(
            "SELECT payload FROM profiles WHERE user_id = %s",
            (user_id,),
        )
        return None if row is None else deepcopy(row["payload"])

    def save_password_credential(self, user_id: str, credential: Dict[str, Any]) -> Dict[str, Any]:
        item = deepcopy(credential)
        item["userId"] = user_id
        item["updatedAt"] = self._now()
        row = self._fetchone(
            """
            INSERT INTO password_credentials (user_id, payload, updated_at)
            VALUES (%s, %s, NOW())
            ON CONFLICT (user_id) DO UPDATE SET
                payload = EXCLUDED.payload,
                updated_at = NOW()
            RETURNING payload
            """,
            (user_id, item),
            commit=True,
        )
        return deepcopy(row["payload"])

    def get_password_credential(self, user_id: str) -> Optional[Dict[str, Any]]:
        row = self._fetchone(
            "SELECT payload FROM password_credentials WHERE user_id = %s",
            (user_id,),
        )
        return None if row is None else deepcopy(row["payload"])

    def get_password_login_state(
        self,
        *,
        target_hash_key_version: str,
        target_hash: str,
    ) -> Optional[Dict[str, Any]]:
        row = self._fetchone(
            """
            SELECT target_hash_key_version, target_hash, failed_attempts,
                   locked_until, last_failed_at, updated_at
            FROM password_login_states
            WHERE target_hash_key_version = %s AND target_hash = %s
            """,
            (target_hash_key_version, target_hash),
        )
        if row is None:
            return None
        return {
            "targetHashKeyVersion": str(row.get("target_hash_key_version") or ""),
            "targetHash": str(row.get("target_hash") or ""),
            "failedAttempts": int(row.get("failed_attempts") or 0),
            "lockedUntil": (
                None
                if row.get("locked_until") is None
                else self._iso_value(row.get("locked_until"))
            ),
            "lastFailedAt": (
                None
                if row.get("last_failed_at") is None
                else self._iso_value(row.get("last_failed_at"))
            ),
            "updatedAt": self._iso_value(row.get("updated_at")),
        }

    def record_password_login_failure(
        self,
        *,
        target_hash_key_version: str,
        target_hash: str,
        attempted_at_iso: str,
        max_attempts: int,
        locked_until_iso: str,
    ) -> Dict[str, Any]:
        current = self.get_password_login_state(
            target_hash_key_version=target_hash_key_version,
            target_hash=target_hash,
        )
        failed_attempts = int((current or {}).get("failedAttempts") or 0) + 1
        row = self._fetchone(
            """
            INSERT INTO password_login_states (
                target_hash_key_version, target_hash, failed_attempts,
                locked_until, last_failed_at, created_at, updated_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (target_hash_key_version, target_hash) DO UPDATE SET
                failed_attempts = EXCLUDED.failed_attempts,
                locked_until = EXCLUDED.locked_until,
                last_failed_at = EXCLUDED.last_failed_at,
                updated_at = EXCLUDED.updated_at
            RETURNING target_hash_key_version, target_hash, failed_attempts,
                      locked_until, last_failed_at, updated_at
            """,
            (
                target_hash_key_version,
                target_hash,
                failed_attempts,
                locked_until_iso if failed_attempts >= max_attempts else None,
                attempted_at_iso,
                attempted_at_iso,
                attempted_at_iso,
            ),
            commit=True,
        )
        return {
            "targetHashKeyVersion": str(row.get("target_hash_key_version") or ""),
            "targetHash": str(row.get("target_hash") or ""),
            "failedAttempts": int(row.get("failed_attempts") or 0),
            "lockedUntil": (
                None
                if row.get("locked_until") is None
                else self._iso_value(row.get("locked_until"))
            ),
            "lastFailedAt": self._iso_value(row.get("last_failed_at")),
            "updatedAt": self._iso_value(row.get("updated_at")),
        }

    def clear_password_login_state(
        self,
        *,
        target_hash_key_version: str,
        target_hash: str,
    ) -> None:
        self._fetchone(
            """
            DELETE FROM password_login_states
            WHERE target_hash_key_version = %s AND target_hash = %s
            RETURNING target_hash
            """,
            (target_hash_key_version, target_hash),
        )

    def save_password_action_grant(self, grant: Dict[str, Any]) -> Dict[str, Any]:
        item = deepcopy(grant)
        row = self._fetchone(
            """
            INSERT INTO password_action_grants (
                id, subject_id, purpose, token_hash, proof_receipt_id,
                status, expires_at, consumed_at, created_at, updated_at,
                contract_version
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, NULL, %s, %s, %s)
            RETURNING id, subject_id, purpose, token_hash, proof_receipt_id,
                      status, expires_at, consumed_at, created_at, updated_at,
                      contract_version
            """,
            (
                item["grantId"],
                item.get("subjectId") or None,
                item["purpose"],
                item["tokenHash"],
                item.get("proofReceiptId") or None,
                item["status"],
                item["expiresAt"],
                item["createdAt"],
                item["updatedAt"],
                item["contractVersion"],
            ),
            commit=True,
        )
        return self._password_action_grant_payload(row)

    def consume_password_action_grant(
        self,
        *,
        token_hash: str,
        purpose: str,
        consumed_at_iso: str,
    ) -> Dict[str, Any]:
        row = self._fetchone(
            """
            UPDATE password_action_grants
            SET status = 'consumed', consumed_at = %s, updated_at = %s
            WHERE token_hash = %s
              AND purpose = %s
              AND status = 'active'
              AND expires_at > %s
            RETURNING id, subject_id, purpose, token_hash, proof_receipt_id,
                      status, expires_at, consumed_at, created_at, updated_at,
                      contract_version
            """,
            (consumed_at_iso, consumed_at_iso, token_hash, purpose, consumed_at_iso),
            commit=True,
        )
        if row is not None:
            return {
                "outcome": "consumedNow",
                "grant": self._password_action_grant_payload(row),
            }
        existing = self._fetchone(
            """
            SELECT id, subject_id, purpose, token_hash, proof_receipt_id,
                   status, expires_at, consumed_at, created_at, updated_at,
                   contract_version
            FROM password_action_grants
            WHERE token_hash = %s
            """,
            (token_hash,),
        )
        if existing is None or str(existing.get("purpose") or "") != purpose:
            return {"outcome": "invalid"}
        if str(existing.get("status") or "") != "active":
            return {"outcome": "consumed"}
        return {"outcome": "expired"}

    @staticmethod
    def _password_action_grant_payload(row: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "grantId": str(row.get("id") or ""),
            "subjectId": str(row.get("subject_id") or ""),
            "purpose": str(row.get("purpose") or ""),
            "tokenHash": str(row.get("token_hash") or ""),
            "proofReceiptId": str(row.get("proof_receipt_id") or ""),
            "status": str(row.get("status") or ""),
            "expiresAt": PostgresStore._iso_value(row.get("expires_at")),
            "consumedAt": (
                None
                if row.get("consumed_at") is None
                else PostgresStore._iso_value(row.get("consumed_at"))
            ),
            "createdAt": PostgresStore._iso_value(row.get("created_at")),
            "updatedAt": PostgresStore._iso_value(row.get("updated_at")),
            "contractVersion": int(row.get("contract_version") or 1),
        }

    def save_kb_snapshot(self, user_id: str, graph: Dict[str, Any]) -> Dict[str, Any]:
        return self.apply_kb_mutation(
            user_id,
            graph,
            operation_id=f"legacy-sync-{uuid.uuid4().hex}",
            base_revision=None,
        )

    def apply_kb_mutation(
        self,
        user_id: str,
        graph: Optional[Dict[str, Any]],
        *,
        operation_id: str,
        base_revision: Optional[int],
        mutation: Optional[Dict[str, Any]] = None,
        operation_kind: str = KB_OPERATION_MUTATION,
        operation_schema_version: Optional[int] = None,
        operation_payload: Optional[Any] = None,
        allow_revision_noop: bool = False,
        receipt_governance_summary: Optional[Dict[str, Any]] = None,
        record_compatibility_noop_receipt: bool = True,
    ) -> Dict[str, Any]:
        normalized_requested_mutation = None
        if mutation is not None:
            normalized_requested_mutation = normalize_kb_mutation_v2(
                mutation.get("upserts", {}) if isinstance(mutation, dict) else None,
                mutation.get("tombstones", []) if isinstance(mutation, dict) else None,
            )
        schema_version = operation_schema_version or (
            2 if normalized_requested_mutation is not None else 1
        )
        semantic_payload = operation_payload
        if semantic_payload is None:
            semantic_payload = (
                normalized_requested_mutation
                if normalized_requested_mutation is not None
                else graph
            )
        payload_hash = knowledge_operation_payload_fingerprint(
            operation_kind,
            schema_version,
            semantic_payload,
        )
        connection = self._open_connection()
        try:
            with connection.cursor(row_factory=self._dict_row_factory()) as cursor:
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtext(%s))",
                    (f"knowledge:{user_id}",),
                )
                cursor.execute(
                    """
                    INSERT INTO kb_change_feed_state (user_id, minimum_since_revision, updated_at)
                    VALUES (%s, 0, NOW())
                    ON CONFLICT (user_id) DO NOTHING
                    """,
                    (user_id,),
                )
                receipt_result = self._kb_operation_receipt_replay_cursor(
                    cursor,
                    user_id,
                    operation_id,
                    operation_kind=operation_kind,
                    payload_hash=payload_hash,
                )
                if receipt_result is not None:
                    self._commit(connection)
                    return receipt_result
                cursor.execute(
                    """
                    SELECT revision, graph, mutation, created_at
                    FROM kb_changes
                    WHERE user_id = %s AND operation_id = %s
                    """,
                    (user_id, operation_id),
                )
                existing = cursor.fetchone()
                if existing is not None:
                    stored_mutation = existing.get("mutation")
                    self._commit(connection)
                    return {
                        "userId": user_id,
                        "graph": deepcopy(existing["graph"]),
                        "revision": int(existing["revision"]),
                        "updatedAt": self._iso_value(existing.get("created_at")),
                        "operationId": operation_id,
                        "duplicate": True,
                        "operationPayloadVerified": False,
                        "mutationSchemaVersion": 2 if stored_mutation is not None else 1,
                        "mutation": deepcopy(stored_mutation),
                    }

                cursor.execute(
                    """
                    SELECT graph, revision, updated_at
                    FROM kb_snapshots
                    WHERE user_id = %s
                    FOR UPDATE
                    """,
                    (user_id,),
                )
                current = cursor.fetchone()
                current_revision = int((current or {}).get("revision") or 0)
                if base_revision is not None and base_revision != current_revision:
                    if allow_revision_noop and current is not None:
                        result = {
                            "userId": user_id,
                            "graph": deepcopy(current["graph"]),
                            "revision": current_revision,
                            "updatedAt": self._iso_value(current.get("updated_at")),
                            "operationId": operation_id,
                            "duplicate": False,
                            "operationPayloadVerified": True,
                            "mutationSchemaVersion": 1,
                            "mutation": None,
                            "compatibilityNoOp": True,
                        }
                        if record_compatibility_noop_receipt:
                            self._insert_kb_operation_receipt_cursor(
                                cursor,
                                user_id,
                                operation_id,
                                operation_kind=operation_kind,
                                schema_version=schema_version,
                                payload_hash=payload_hash,
                                result=result,
                                governance_summary=receipt_governance_summary,
                            )
                        self._commit(connection)
                        return result
                    raise KnowledgeRevisionConflict(
                        current_revision=current_revision,
                        expected_revision=base_revision,
                    )

                if mutation is None:
                    if not isinstance(graph, dict):
                        raise ValueError("graph must be an object")
                    next_graph = deepcopy(graph)
                    normalized_mutation = None
                else:
                    next_graph, normalized_mutation = apply_kb_mutation_v2(
                        deepcopy((current or {}).get("graph") or {}),
                        normalized_requested_mutation,
                    )

                revision = current_revision + 1
                cursor.execute(
                    """
                    INSERT INTO kb_snapshots (user_id, graph, revision, updated_at)
                    VALUES (%s, %s, %s, NOW())
                    ON CONFLICT (user_id) DO UPDATE SET
                        graph = EXCLUDED.graph,
                        revision = EXCLUDED.revision,
                        updated_at = NOW()
                    RETURNING graph, revision, updated_at
                    """,
                    self._adapt_params((user_id, next_graph, revision)),
                )
                saved = cursor.fetchone()
                cursor.execute(
                    """
                    INSERT INTO kb_changes (
                        user_id, revision, operation_id, graph, mutation, created_at
                    )
                    VALUES (%s, %s, %s, %s, %s, NOW())
                    RETURNING revision, operation_id, graph, mutation, created_at
                    """,
                    self._adapt_params(
                        (user_id, revision, operation_id, next_graph, normalized_mutation)
                    ),
                )
                change = cursor.fetchone()
                result = {
                    "userId": user_id,
                    "graph": deepcopy(saved["graph"]),
                    "revision": int(saved["revision"]),
                    "updatedAt": self._iso_value(saved.get("updated_at") or change.get("created_at")),
                    "operationId": operation_id,
                    "duplicate": False,
                    "operationPayloadVerified": True,
                    "mutationSchemaVersion": 2 if normalized_mutation is not None else 1,
                    "mutation": deepcopy(normalized_mutation),
                }
                self._insert_kb_operation_receipt_cursor(
                    cursor,
                    user_id,
                    operation_id,
                    operation_kind=operation_kind,
                    schema_version=schema_version,
                    payload_hash=payload_hash,
                    result=result,
                    governance_summary=receipt_governance_summary,
                )
            self._commit(connection)
            return result
        except Exception:
            self._rollback(connection)
            raise
        finally:
            self._close(connection)

    def get_kb_operation_replay(
        self,
        user_id: str,
        operation_id: str,
        *,
        operation_kind: str,
        operation_schema_version: int,
        operation_payload: Any,
    ) -> Optional[Dict[str, Any]]:
        payload_hash = knowledge_operation_payload_fingerprint(
            operation_kind,
            operation_schema_version,
            operation_payload,
        )
        receipt = self._fetchone(
            """
            SELECT operation_kind, schema_version, payload_hash, result
            FROM kb_operation_receipts
            WHERE user_id = %s AND operation_id = %s
            """,
            (user_id, operation_id),
        )
        if receipt is not None:
            verify_knowledge_operation_receipt(
                {
                    "operationKind": receipt["operation_kind"],
                    "payloadHash": receipt["payload_hash"],
                },
                operation_kind=operation_kind,
                payload_hash=payload_hash,
            )
            receipt_result = receipt["result"]
            if is_compact_knowledge_operation_receipt_result(receipt_result):
                existing = self._fetchone(
                    """
                    SELECT revision, graph, mutation, created_at
                    FROM kb_changes
                    WHERE user_id = %s AND operation_id = %s
                    """,
                    (user_id, operation_id),
                )
                snapshot = None
                if existing is None:
                    snapshot_row = self._fetchone(
                        """
                        SELECT graph, revision, updated_at
                        FROM kb_snapshots
                        WHERE user_id = %s
                        """,
                        (user_id,),
                    )
                    if snapshot_row is not None:
                        snapshot = {
                            "graph": deepcopy(snapshot_row.get("graph") or {}),
                            "revision": int(snapshot_row.get("revision") or 0),
                            "updatedAt": self._iso_value(snapshot_row.get("updated_at")),
                        }
                result = rebuild_compact_knowledge_operation_result(
                    receipt_result,
                    user_id=user_id,
                    operation_id=operation_id,
                    change=self._kb_change_replay_row(existing),
                    snapshot=snapshot,
                )
            else:
                result = deepcopy(receipt_result)
            result["duplicate"] = True
            result["operationPayloadVerified"] = True
            return result
        existing = self._fetchone(
            """
            SELECT revision, graph, mutation, created_at
            FROM kb_changes
            WHERE user_id = %s AND operation_id = %s
            """,
            (user_id, operation_id),
        )
        if existing is None:
            return None
        stored_mutation = existing.get("mutation")
        return {
            "userId": user_id,
            "graph": deepcopy(existing["graph"]),
            "revision": int(existing["revision"]),
            "updatedAt": self._iso_value(existing.get("created_at")),
            "operationId": operation_id,
            "duplicate": True,
            "operationPayloadVerified": False,
            "mutationSchemaVersion": 2 if stored_mutation is not None else 1,
            "mutation": deepcopy(stored_mutation),
        }

    def get_kb_snapshot(self, user_id: str) -> Optional[Dict[str, Any]]:
        row = self._fetchone(
            "SELECT graph FROM kb_snapshots WHERE user_id = %s",
            (user_id,),
        )
        return None if row is None else deepcopy(row["graph"])

    def get_kb_snapshot_record(self, user_id: str) -> Optional[Dict[str, Any]]:
        row = self._fetchone(
            "SELECT graph, revision, updated_at FROM kb_snapshots WHERE user_id = %s",
            (user_id,),
        )
        if row is None:
            return None
        return {
            "userId": user_id,
            "graph": deepcopy(row["graph"]),
            "revision": int(row.get("revision") or 0),
            "updatedAt": self._iso_value(row.get("updated_at")),
        }

    def list_kb_changes(
        self,
        user_id: str,
        since_revision: int,
        through_revision: Optional[int] = None,
        limit: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        where_clauses = ["user_id = %s", "revision > %s"]
        params: List[Any] = [user_id, since_revision]
        if through_revision is not None:
            where_clauses.append("revision <= %s")
            params.append(through_revision)
        limit_clause = ""
        if limit is not None:
            limit_clause = "LIMIT %s"
            params.append(limit)
        rows = self._fetchall(
            f"""
            SELECT revision, operation_id, graph, mutation, created_at
            FROM kb_changes
            WHERE {' AND '.join(where_clauses)}
            ORDER BY revision ASC
            {limit_clause}
            """,
            tuple(params),
        )
        return [
            {
                "revision": int(row["revision"]),
                "operationId": str(row["operation_id"]),
                "graph": deepcopy(row["graph"]),
                "createdAt": self._iso_value(row.get("created_at")),
                "mutationSchemaVersion": 2 if row.get("mutation") is not None else 1,
                "mutation": deepcopy(row.get("mutation")),
            }
            for row in rows
        ]

    def get_kb_change_page(
        self,
        user_id: str,
        since_revision: int,
        through_revision: Optional[int] = None,
        limit: Optional[int] = None,
    ) -> Dict[str, Any]:
        connection = self._open_connection()
        try:
            with connection.cursor(row_factory=self._dict_row_factory()) as cursor:
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtext(%s))",
                    (f"knowledge:{user_id}",),
                )
                cursor.execute(
                    """
                    SELECT minimum_since_revision
                    FROM kb_change_feed_state
                    WHERE user_id = %s
                    """,
                    (user_id,),
                )
                state = cursor.fetchone()
                cursor.execute(
                    """
                    SELECT graph, revision, updated_at
                    FROM kb_snapshots
                    WHERE user_id = %s
                    """,
                    (user_id,),
                )
                snapshot = cursor.fetchone()
                rows = self._list_kb_change_rows_cursor(
                    cursor,
                    user_id,
                    since_revision,
                    through_revision=through_revision,
                    limit=limit,
                )
            self._commit(connection)
            return {
                "currentRevision": int((snapshot or {}).get("revision") or 0),
                "minimumSinceRevision": int(
                    (state or {}).get("minimum_since_revision") or 0
                ),
                "changes": self._kb_change_rows_payload(rows),
            }
        except Exception:
            self._rollback(connection)
            raise
        finally:
            self._close(connection)

    def maintain_kb_change_feed_compaction(
        self,
        *,
        keep_recent_revisions: int = 1000,
        keep_days: int = 30,
        apply: bool = False,
        now: Optional[datetime] = None,
        lock_timeout_ms: int = 5000,
        statement_timeout_ms: int = 30000,
    ) -> Dict[str, Any]:
        if (
            isinstance(keep_recent_revisions, bool)
            or not isinstance(keep_recent_revisions, int)
            or keep_recent_revisions < 1
        ):
            raise ValueError("keep_recent_revisions must be a positive integer")
        if isinstance(keep_days, bool) or not isinstance(keep_days, int) or keep_days < 1:
            raise ValueError("keep_days must be a positive integer")
        if (
            isinstance(lock_timeout_ms, bool)
            or not isinstance(lock_timeout_ms, int)
            or lock_timeout_ms < 1
        ):
            raise ValueError("lock_timeout_ms must be a positive integer")
        if (
            isinstance(statement_timeout_ms, bool)
            or not isinstance(statement_timeout_ms, int)
            or statement_timeout_ms < 1
        ):
            raise ValueError("statement_timeout_ms must be a positive integer")

        now_value = now or datetime.now(timezone.utc)
        if now_value.tzinfo is None or now_value.utcoffset() is None:
            raise ValueError("now must include a timezone")
        now_value = now_value.astimezone(timezone.utc)
        created_at_cutoff = now_value - timedelta(days=keep_days)
        report = {
            "schemaVersion": 1,
            "mode": "apply" if apply else "dryRun",
            "status": "ok",
            "retention": {
                "keepRecentRevisions": keep_recent_revisions,
                "keepDays": keep_days,
                "createdAtCutoff": created_at_cutoff.isoformat(),
                "policy": "union",
            },
            "timeouts": {
                "lockTimeoutMilliseconds": lock_timeout_ms,
                "statementTimeoutMilliseconds": statement_timeout_ms,
            },
            "compactorAlreadyRunning": False,
            "scannedUsers": 0,
            "processedUsers": 0,
            "skippedUsers": 0,
            "skipReasons": {
                "lockTimeout": 0,
                "statementTimeout": 0,
            },
            "scannedChanges": 0,
            "plannedChanges": 0,
            "deletedChanges": 0,
            "plannedFloorAdvances": 0,
            "advancedUsers": 0,
            "legacyBarriers": 0,
            "retentionBarriers": 0,
            "revisionGapBarriers": 0,
        }

        coordinator = self._open_connection()
        session_lock_acquired = False
        try:
            with coordinator.cursor(row_factory=self._dict_row_factory()) as cursor:
                cursor.execute(
                    "SELECT pg_try_advisory_lock(hashtext(%s)) AS locked",
                    ("knowledge-change-feed-compaction:v1",),
                )
                lock_row = cursor.fetchone()
                session_lock_acquired = bool((lock_row or {}).get("locked"))
                if not session_lock_acquired:
                    report["status"] = "skipped"
                    report["compactorAlreadyRunning"] = True
                    self._rollback(coordinator)
                    return report
                cursor.execute(
                    "SELECT set_config('statement_timeout', %s, true)",
                    (f"{statement_timeout_ms}ms",),
                )
                cursor.execute(
                    """
                    SELECT user_id FROM (
                        SELECT user_id FROM kb_snapshots
                        UNION
                        SELECT user_id FROM kb_changes
                        UNION
                        SELECT user_id FROM kb_change_feed_state
                    ) AS knowledge_users
                    ORDER BY user_id
                    """
                )
                users = cursor.fetchall()
                report["scannedUsers"] = len(users)
            self._commit(coordinator)

            for user in users:
                user_id = str(user["user_id"])
                connection = self._open_connection()
                try:
                    with connection.cursor(row_factory=self._dict_row_factory()) as cursor:
                        cursor.execute(
                            "SELECT set_config('lock_timeout', %s, true)",
                            (f"{lock_timeout_ms}ms",),
                        )
                        cursor.execute(
                            "SELECT set_config('statement_timeout', %s, true)",
                            (f"{statement_timeout_ms}ms",),
                        )
                        cursor.execute(
                            "SELECT pg_advisory_xact_lock(hashtext(%s))",
                            (f"knowledge:{user_id}",),
                        )
                        user_report = self._compact_kb_change_feed_user_cursor(
                            cursor,
                            user_id=user_id,
                            keep_recent_revisions=keep_recent_revisions,
                            created_at_cutoff=created_at_cutoff,
                            apply=apply,
                        )
                    if apply:
                        self._commit(connection)
                    else:
                        self._rollback(connection)
                except Exception as exc:
                    self._rollback(connection)
                    timeout_reason = self._postgres_timeout_reason(exc)
                    if timeout_reason is None:
                        raise
                    report["skippedUsers"] += 1
                    report["skipReasons"][timeout_reason] += 1
                    continue
                finally:
                    self._close(connection)

                report["processedUsers"] += 1
                for key in (
                    "scannedChanges",
                    "plannedChanges",
                    "deletedChanges",
                    "plannedFloorAdvances",
                    "advancedUsers",
                    "legacyBarriers",
                    "retentionBarriers",
                    "revisionGapBarriers",
                ):
                    report[key] += user_report[key]
            if report["skippedUsers"]:
                report["status"] = "partial"
            return report
        except Exception:
            self._rollback(coordinator)
            raise
        finally:
            if session_lock_acquired:
                try:
                    with coordinator.cursor(row_factory=self._dict_row_factory()) as cursor:
                        cursor.execute(
                            "SELECT pg_advisory_unlock(hashtext(%s)) AS unlocked",
                            ("knowledge-change-feed-compaction:v1",),
                        )
                        cursor.fetchone()
                    self._commit(coordinator)
                except Exception:
                    self._rollback(coordinator)
            self._close(coordinator)

    def maintain_knowledge_operation_receipts(
        self,
        keep_days: int = 30,
        batch_size: int = 100,
        apply: bool = False,
        lock_timeout_ms: int = 5000,
        statement_timeout_ms: int = 30000,
    ) -> Dict[str, Any]:
        if (
            isinstance(keep_days, bool)
            or not isinstance(keep_days, int)
            or keep_days < 0
        ):
            raise ValueError("keep_days must be a non-negative integer")
        for name, value in (
            ("batch_size", batch_size),
            ("lock_timeout_ms", lock_timeout_ms),
            ("statement_timeout_ms", statement_timeout_ms),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        if not isinstance(apply, bool):
            raise ValueError("apply must be a boolean")

        created_at_cutoff = datetime.now(timezone.utc) - timedelta(days=keep_days)
        report: Dict[str, Any] = {
            "schemaVersion": 1,
            "mode": "apply" if apply else "dryRun",
            "status": "ok",
            "retention": {
                "keepDays": keep_days,
                "createdAtCutoff": created_at_cutoff.isoformat(),
            },
            "batchSize": batch_size,
            "timeouts": {
                "lockTimeoutMilliseconds": lock_timeout_ms,
                "statementTimeoutMilliseconds": statement_timeout_ms,
            },
            "scannedUsers": 0,
            "processedUsers": 0,
            "failedUsers": 0,
            "failureReasons": {
                "lockTimeout": 0,
                "statementTimeout": 0,
                "error": 0,
            },
            **self._new_knowledge_receipt_maintenance_counts(),
        }

        last_user_id: Optional[str] = None
        while True:
            users = self._knowledge_receipt_maintenance_user_page(
                created_at_cutoff=created_at_cutoff,
                last_user_id=last_user_id,
                limit=batch_size,
                statement_timeout_ms=statement_timeout_ms,
            )
            if not users:
                break
            report["scannedUsers"] += len(users)

            for user in users:
                user_id = str(user["user_id"])
                user_report = self._new_knowledge_receipt_maintenance_counts()
                connection = self._open_connection()
                try:
                    with connection.cursor(row_factory=self._dict_row_factory()) as cursor:
                        cursor.execute(
                            "SELECT set_config('statement_timeout', %s, true)",
                            (f"{statement_timeout_ms}ms",),
                        )
                        cursor.execute(
                            "SELECT set_config('lock_timeout', %s, true)",
                            (f"{lock_timeout_ms}ms",),
                        )
                        cursor.execute(
                            "SELECT pg_advisory_xact_lock(hashtext(%s))",
                            (f"knowledge:{user_id}",),
                        )
                        self._maintain_knowledge_operation_receipts_user_cursor(
                            cursor,
                            user_id=user_id,
                            created_at_cutoff=created_at_cutoff,
                            batch_size=batch_size,
                            apply=apply,
                            report=user_report,
                        )
                    if apply:
                        self._commit(connection)
                    else:
                        self._rollback(connection)
                except Exception as exc:
                    self._rollback(connection)
                    self._mark_knowledge_receipt_user_report_failed(user_report)
                    self._merge_knowledge_receipt_maintenance_counts(report, user_report)
                    report["failedUsers"] += 1
                    reason = self._postgres_timeout_reason(exc) or "error"
                    report["failureReasons"][reason] += 1
                    report["status"] = "partial"
                    continue
                finally:
                    self._close(connection)

                report["processedUsers"] += 1
                self._merge_knowledge_receipt_maintenance_counts(report, user_report)

            last_user_id = str(users[-1]["user_id"])
            if len(users) < batch_size:
                break

        report["byKind"] = dict(sorted(report["byKind"].items()))
        return report

    def _knowledge_receipt_maintenance_user_page(
        self,
        *,
        created_at_cutoff: datetime,
        last_user_id: Optional[str],
        limit: int,
        statement_timeout_ms: int,
    ) -> List[Dict[str, Any]]:
        connection = self._open_connection()
        try:
            with connection.cursor(row_factory=self._dict_row_factory()) as cursor:
                cursor.execute(
                    "SELECT set_config('statement_timeout', %s, true)",
                    (f"{statement_timeout_ms}ms",),
                )
                if last_user_id is None:
                    cursor.execute(
                        """
                        SELECT DISTINCT user_id
                        FROM kb_operation_receipts
                        WHERE created_at < %s
                        ORDER BY user_id
                        LIMIT %s
                        """,
                        (created_at_cutoff, limit),
                    )
                else:
                    cursor.execute(
                        """
                        SELECT DISTINCT user_id
                        FROM kb_operation_receipts
                        WHERE created_at < %s AND user_id > %s
                        ORDER BY user_id
                        LIMIT %s
                        """,
                        (created_at_cutoff, last_user_id, limit),
                    )
                users = cursor.fetchall()
            self._commit(connection)
            return users
        except Exception:
            self._rollback(connection)
            raise
        finally:
            self._close(connection)

    def _maintain_knowledge_operation_receipts_user_cursor(
        self,
        cursor: Any,
        *,
        user_id: str,
        created_at_cutoff: datetime,
        batch_size: int,
        apply: bool,
        report: Dict[str, Any],
    ) -> None:
        last_operation_id: Optional[str] = None
        lock_clause = "FOR UPDATE" if apply else ""
        while True:
            if last_operation_id is None:
                cursor.execute(
                    f"""
                    SELECT operation_id, operation_kind, result
                    FROM kb_operation_receipts
                    WHERE user_id = %s AND created_at < %s
                    ORDER BY operation_id
                    LIMIT %s
                    {lock_clause}
                    """,
                    (user_id, created_at_cutoff, batch_size),
                )
            else:
                cursor.execute(
                    f"""
                    SELECT operation_id, operation_kind, result
                    FROM kb_operation_receipts
                    WHERE user_id = %s
                      AND created_at < %s
                      AND operation_id > %s
                    ORDER BY operation_id
                    LIMIT %s
                    {lock_clause}
                    """,
                    (
                        user_id,
                        created_at_cutoff,
                        last_operation_id,
                        batch_size,
                    ),
                )
            rows = cursor.fetchall()
            if not rows:
                return

            updates = []
            update_operation_kinds = []
            for row in rows:
                operation_id = str(row["operation_id"])
                operation_kind = str(row["operation_kind"])
                result = row["result"]
                before_bytes = self._estimated_json_bytes(result)
                kind_report = self._knowledge_receipt_kind_counts(
                    report,
                    operation_kind,
                )
                self._increment_knowledge_receipt_count(
                    report,
                    kind_report,
                    "scanned",
                )
                self._increment_knowledge_receipt_bytes(
                    report,
                    kind_report,
                    before=before_bytes,
                    after=before_bytes,
                )
                last_operation_id = operation_id

                try:
                    compact_result = compact_persisted_knowledge_receipt_result(
                        result,
                        operation_id=operation_id,
                        operation_kind=operation_kind,
                    )
                except Exception:
                    self._increment_knowledge_receipt_count(
                        report,
                        kind_report,
                        "candidate",
                    )
                    self._increment_knowledge_receipt_count(
                        report,
                        kind_report,
                        "failed",
                    )
                    raise

                if compact_result == result:
                    self._increment_knowledge_receipt_count(
                        report,
                        kind_report,
                        "alreadyCompact",
                    )
                    self._increment_knowledge_receipt_count(
                        report,
                        kind_report,
                        "skipped",
                    )
                    continue

                self._increment_knowledge_receipt_count(
                    report,
                    kind_report,
                    "candidate",
                )

                after_bytes = self._estimated_json_bytes(compact_result)
                self._replace_knowledge_receipt_after_bytes(
                    report,
                    kind_report,
                    previous_after=before_bytes,
                    after=after_bytes,
                )
                if apply:
                    updates.append(
                        self._adapt_params((compact_result, user_id, operation_id))
                    )
                    update_operation_kinds.append(operation_kind)

            if apply and updates:
                cursor.executemany(
                    """
                    UPDATE kb_operation_receipts
                    SET result = %s
                    WHERE user_id = %s AND operation_id = %s
                    """,
                    updates,
                )
                report["updated"] += len(updates)
                for operation_kind in update_operation_kinds:
                    kind_report = self._knowledge_receipt_kind_counts(
                        report,
                        operation_kind,
                    )
                    kind_report["updated"] += 1

            if len(rows) < batch_size:
                return

    @staticmethod
    def _new_knowledge_receipt_maintenance_counts() -> Dict[str, Any]:
        return {
            "scanned": 0,
            "candidate": 0,
            "updated": 0,
            "skipped": 0,
            "alreadyCompact": 0,
            "failed": 0,
            "byKind": {},
            "estimatedBytes": {
                "before": 0,
                "after": 0,
                "saved": 0,
            },
        }

    @staticmethod
    def _knowledge_receipt_kind_counts(
        report: Dict[str, Any],
        operation_kind: str,
    ) -> Dict[str, Any]:
        return report["byKind"].setdefault(
            operation_kind,
            {
                "scanned": 0,
                "candidate": 0,
                "updated": 0,
                "skipped": 0,
                "alreadyCompact": 0,
                "failed": 0,
                "estimatedBytes": {
                    "before": 0,
                    "after": 0,
                    "saved": 0,
                },
            },
        )

    @staticmethod
    def _increment_knowledge_receipt_count(
        report: Dict[str, Any],
        kind_report: Dict[str, Any],
        key: str,
    ) -> None:
        report[key] += 1
        kind_report[key] += 1

    @staticmethod
    def _increment_knowledge_receipt_bytes(
        report: Dict[str, Any],
        kind_report: Dict[str, Any],
        *,
        before: int,
        after: int,
    ) -> None:
        for target in (report["estimatedBytes"], kind_report["estimatedBytes"]):
            target["before"] += before
            target["after"] += after
            target["saved"] = target["before"] - target["after"]

    @staticmethod
    def _replace_knowledge_receipt_after_bytes(
        report: Dict[str, Any],
        kind_report: Dict[str, Any],
        *,
        previous_after: int,
        after: int,
    ) -> None:
        for target in (report["estimatedBytes"], kind_report["estimatedBytes"]):
            target["after"] += after - previous_after
            target["saved"] = target["before"] - target["after"]

    @classmethod
    def _mark_knowledge_receipt_user_report_failed(
        cls,
        report: Dict[str, Any],
    ) -> None:
        report["updated"] = 0
        report["failed"] = report["candidate"]
        report["estimatedBytes"]["after"] = report["estimatedBytes"]["before"]
        report["estimatedBytes"]["saved"] = 0
        for kind_report in report["byKind"].values():
            kind_report["updated"] = 0
            kind_report["failed"] = kind_report["candidate"]
            kind_report["estimatedBytes"]["after"] = kind_report[
                "estimatedBytes"
            ]["before"]
            kind_report["estimatedBytes"]["saved"] = 0

    @classmethod
    def _merge_knowledge_receipt_maintenance_counts(
        cls,
        target: Dict[str, Any],
        source: Dict[str, Any],
    ) -> None:
        for key in (
            "scanned",
            "candidate",
            "updated",
            "skipped",
            "alreadyCompact",
            "failed",
        ):
            target[key] += source[key]
        for key in ("before", "after"):
            target["estimatedBytes"][key] += source["estimatedBytes"][key]
        target["estimatedBytes"]["saved"] = (
            target["estimatedBytes"]["before"]
            - target["estimatedBytes"]["after"]
        )
        for operation_kind, source_kind in source["byKind"].items():
            target_kind = cls._knowledge_receipt_kind_counts(target, operation_kind)
            for key in (
                "scanned",
                "candidate",
                "updated",
                "skipped",
                "alreadyCompact",
                "failed",
            ):
                target_kind[key] += source_kind[key]
            for key in ("before", "after"):
                target_kind["estimatedBytes"][key] += source_kind[
                    "estimatedBytes"
                ][key]
            target_kind["estimatedBytes"]["saved"] = (
                target_kind["estimatedBytes"]["before"]
                - target_kind["estimatedBytes"]["after"]
            )

    @staticmethod
    def _estimated_json_bytes(value: Any) -> int:
        serialized = json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        return len(serialized.encode("utf-8"))

    def _compact_kb_change_feed_user_cursor(
        self,
        cursor: Any,
        *,
        user_id: str,
        keep_recent_revisions: int,
        created_at_cutoff: datetime,
        apply: bool,
    ) -> Dict[str, int]:
        report = {
            "scannedChanges": 0,
            "plannedChanges": 0,
            "deletedChanges": 0,
            "plannedFloorAdvances": 0,
            "advancedUsers": 0,
            "legacyBarriers": 0,
            "retentionBarriers": 0,
            "revisionGapBarriers": 0,
        }
        cursor.execute(
            "SELECT revision FROM kb_snapshots WHERE user_id = %s",
            (user_id,),
        )
        snapshot = cursor.fetchone()
        current_revision = int((snapshot or {}).get("revision") or 0)
        cursor.execute(
            """
            SELECT minimum_since_revision
            FROM kb_change_feed_state
            WHERE user_id = %s
            """,
            (user_id,),
        )
        state = cursor.fetchone()
        minimum_since_revision = int(
            (state or {}).get("minimum_since_revision") or 0
        )
        cursor.execute(
            """
            SELECT c.revision, c.created_at,
                   EXISTS (
                       SELECT 1
                       FROM kb_operation_receipts r
                       WHERE r.user_id = c.user_id
                         AND r.operation_id = c.operation_id
                   ) AS has_receipt
            FROM kb_changes c
            WHERE c.user_id = %s
              AND c.revision > %s
            ORDER BY c.revision ASC
            """,
            (user_id, minimum_since_revision),
        )
        rows = cursor.fetchall()
        report["scannedChanges"] = len(rows)
        revision_cutoff = current_revision - keep_recent_revisions
        planned_revisions = []
        expected_revision = minimum_since_revision + 1
        for row in rows:
            revision = int(row["revision"])
            if revision != expected_revision:
                report["revisionGapBarriers"] += 1
                break
            created_at = self._datetime_value(row.get("created_at"))
            if (
                revision > revision_cutoff
                or created_at is None
                or created_at >= created_at_cutoff
            ):
                report["retentionBarriers"] += 1
                break
            if not bool(row.get("has_receipt")):
                report["legacyBarriers"] += 1
                break
            planned_revisions.append(revision)

            expected_revision += 1

        if not planned_revisions:
            return report
        report["plannedChanges"] = len(planned_revisions)
        report["plannedFloorAdvances"] = 1
        if not apply:
            return report

        cursor.execute(
            """
            DELETE FROM kb_changes c
            WHERE c.user_id = %s
              AND c.revision = ANY(%s)
              AND EXISTS (
                  SELECT 1
                  FROM kb_operation_receipts r
                  WHERE r.user_id = c.user_id
                    AND r.operation_id = c.operation_id
              )
            RETURNING c.revision
            """,
            (user_id, planned_revisions),
        )
        deleted_revisions = sorted(
            int(row["revision"]) for row in cursor.fetchall()
        )
        if deleted_revisions != planned_revisions:
            raise RuntimeError(
                "knowledge change feed compaction delete set changed during transaction"
            )
        new_minimum = planned_revisions[-1]
        cursor.execute(
            """
            INSERT INTO kb_change_feed_state (
                user_id, minimum_since_revision, updated_at
            )
            VALUES (%s, %s, NOW())
            ON CONFLICT (user_id) DO UPDATE
            SET minimum_since_revision = EXCLUDED.minimum_since_revision,
                updated_at = NOW()
            RETURNING minimum_since_revision
            """,
            (user_id, new_minimum),
        )
        saved_state = cursor.fetchone()
        if int(saved_state["minimum_since_revision"]) != new_minimum:
            raise RuntimeError("knowledge change feed compaction floor update failed")
        report["deletedChanges"] = len(deleted_revisions)
        report["advancedUsers"] = 1
        return report

    @staticmethod
    def _postgres_timeout_reason(exc: Exception) -> Optional[str]:
        sqlstate = getattr(exc, "sqlstate", None)
        if sqlstate is None:
            sqlstate = getattr(getattr(exc, "diag", None), "sqlstate", None)
        if sqlstate == "55P03":
            return "lockTimeout"
        if sqlstate == "57014":
            return "statementTimeout"
        return None

    def _list_kb_change_rows_cursor(
        self,
        cursor: Any,
        user_id: str,
        since_revision: int,
        *,
        through_revision: Optional[int],
        limit: Optional[int],
    ) -> List[Dict[str, Any]]:
        where_clauses = ["user_id = %s", "revision > %s"]
        params: List[Any] = [user_id, since_revision]
        if through_revision is not None:
            where_clauses.append("revision <= %s")
            params.append(through_revision)
        limit_clause = ""
        if limit is not None:
            limit_clause = "LIMIT %s"
            params.append(limit)
        cursor.execute(
            f"""
            SELECT revision, operation_id, graph, mutation, created_at
            FROM kb_changes
            WHERE {' AND '.join(where_clauses)}
            ORDER BY revision ASC
            {limit_clause}
            """,
            tuple(params),
        )
        return cursor.fetchall()

    @classmethod
    def _kb_change_rows_payload(cls, rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        return [
            {
                "revision": int(row["revision"]),
                "operationId": str(row["operation_id"]),
                "graph": deepcopy(row["graph"]),
                "createdAt": cls._iso_value(row.get("created_at")),
                "mutationSchemaVersion": 2 if row.get("mutation") is not None else 1,
                "mutation": deepcopy(row.get("mutation")),
            }
            for row in rows
        ]

    @staticmethod
    def _datetime_value(value: Any) -> Optional[datetime]:
        if isinstance(value, datetime):
            parsed = value
        elif isinstance(value, str):
            try:
                parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                return None
        else:
            return None
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            return None
        return parsed.astimezone(timezone.utc)

    def maintain_knowledge_privacy_metadata(self, *, apply: bool = False) -> Dict[str, Any]:
        report = {
            "schemaVersion": 1,
            "mode": "apply" if apply else "dryRun",
            "status": "ok",
            "scanned": {
                "users": 0,
                "snapshots": 0,
                "changes": 0,
                "receipts": 0,
            },
            "changed": {
                "snapshotGraphs": 0,
                "changeGraphs": 0,
                "changeMutations": 0,
                "receiptResults": 0,
                "receiptPayloadHashes": 0,
            },
            "invalidRecordCount": 0,
        }
        connection = self._open_connection()
        snapshot_updates = []
        change_graph_updates = []
        change_mutation_updates = []
        receipt_result_updates = []
        receipt_hash_updates = []
        try:
            with connection.cursor(row_factory=self._dict_row_factory()) as cursor:
                cursor.execute("SET LOCAL lock_timeout = '5s'")
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtext(%s))",
                    ("knowledge-privacy-metadata-maintenance:v1",),
                )
                cursor.execute(
                    """
                    SELECT user_id FROM (
                        SELECT user_id FROM kb_snapshots
                        UNION
                        SELECT user_id FROM kb_changes
                        UNION
                        SELECT user_id FROM kb_operation_receipts
                    ) AS knowledge_users
                    ORDER BY user_id
                    """
                )
                user_rows = cursor.fetchall()
                user_ids = sorted(
                    {
                        str(row.get("user_id") or "")
                        for row in user_rows
                        if str(row.get("user_id") or "")
                    }
                )
                report["scanned"]["users"] = len(user_ids)
                for user_id in user_ids:
                    cursor.execute(
                        "SELECT pg_advisory_xact_lock(hashtext(%s))",
                        (f"knowledge:{user_id}",),
                    )
                cursor.execute(
                    """
                    LOCK TABLE kb_snapshots, kb_changes, kb_operation_receipts
                    IN SHARE ROW EXCLUSIVE MODE
                    """
                )

                cursor.execute(
                    "SELECT user_id, graph FROM kb_snapshots ORDER BY user_id"
                )
                snapshot_rows = cursor.fetchall()
                report["scanned"]["snapshots"] = len(snapshot_rows)
                for row in snapshot_rows:
                    try:
                        canonical_graph = canonicalize_persisted_knowledge_graph(
                            row.get("graph")
                        )
                    except KnowledgePrivacyMetadataError:
                        report["invalidRecordCount"] += 1
                        continue
                    if canonical_graph != row.get("graph"):
                        report["changed"]["snapshotGraphs"] += 1
                        snapshot_updates.append((canonical_graph, row["user_id"]))

                cursor.execute(
                    """
                    SELECT user_id, revision, graph, mutation
                    FROM kb_changes
                    ORDER BY user_id, revision
                    """
                )
                change_rows = cursor.fetchall()
                report["scanned"]["changes"] = len(change_rows)
                for row in change_rows:
                    try:
                        canonical_graph = canonicalize_persisted_knowledge_graph(
                            row.get("graph")
                        )
                        canonical_mutation = (
                            None
                            if row.get("mutation") is None
                            else canonicalize_persisted_knowledge_mutation(
                                row.get("mutation")
                            )
                        )
                    except KnowledgePrivacyMetadataError:
                        report["invalidRecordCount"] += 1
                        continue
                    if canonical_graph != row.get("graph"):
                        report["changed"]["changeGraphs"] += 1
                        change_graph_updates.append(
                            (canonical_graph, row["user_id"], row["revision"])
                        )
                    if canonical_mutation != row.get("mutation"):
                        report["changed"]["changeMutations"] += 1
                        change_mutation_updates.append(
                            (canonical_mutation, row["user_id"], row["revision"])
                        )

                cursor.execute(
                    """
                    SELECT user_id, operation_id, operation_kind, schema_version,
                           payload_hash, result
                    FROM kb_operation_receipts
                    ORDER BY user_id, operation_id
                    """
                )
                receipt_rows = cursor.fetchall()
                report["scanned"]["receipts"] = len(receipt_rows)
                for row in receipt_rows:
                    operation_kind = str(row.get("operation_kind") or "")
                    schema_version = int(row.get("schema_version") or 0)
                    try:
                        canonical_result = canonicalize_persisted_receipt_result(
                            row.get("result"),
                            require_v2_mutation=(
                                operation_kind == KB_OPERATION_MUTATION
                                and schema_version == 2
                            ),
                        )
                        canonical_hash = canonical_receipt_payload_hash(
                            operation_kind=operation_kind,
                            schema_version=schema_version,
                            canonical_result=canonical_result,
                            current_payload_hash=str(row.get("payload_hash") or ""),
                        )
                    except (KnowledgePrivacyMetadataError, TypeError, ValueError):
                        report["invalidRecordCount"] += 1
                        continue
                    if canonical_result != row.get("result"):
                        report["changed"]["receiptResults"] += 1
                        receipt_result_updates.append(
                            (canonical_result, row["user_id"], row["operation_id"])
                        )
                    if canonical_hash != str(row.get("payload_hash") or ""):
                        report["changed"]["receiptPayloadHashes"] += 1
                        receipt_hash_updates.append(
                            (canonical_hash, row["user_id"], row["operation_id"])
                        )

                if report["invalidRecordCount"]:
                    report["status"] = "invalidRecords"
                    if apply:
                        raise KnowledgePrivacyMetadataError(
                            "knowledge privacy maintenance refused invalid historical records"
                        )

                if apply:
                    for params in snapshot_updates:
                        cursor.execute(
                            "UPDATE kb_snapshots SET graph = %s WHERE user_id = %s",
                            self._adapt_params(params),
                        )
                    for params in change_graph_updates:
                        cursor.execute(
                            """
                            UPDATE kb_changes SET graph = %s
                            WHERE user_id = %s AND revision = %s
                            """,
                            self._adapt_params(params),
                        )
                    for params in change_mutation_updates:
                        cursor.execute(
                            """
                            UPDATE kb_changes SET mutation = %s
                            WHERE user_id = %s AND revision = %s
                            """,
                            self._adapt_params(params),
                        )
                    for params in receipt_result_updates:
                        cursor.execute(
                            """
                            UPDATE kb_operation_receipts SET result = %s
                            WHERE user_id = %s AND operation_id = %s
                            """,
                            self._adapt_params(params),
                        )
                    for params in receipt_hash_updates:
                        cursor.execute(
                            """
                            UPDATE kb_operation_receipts SET payload_hash = %s
                            WHERE user_id = %s AND operation_id = %s
                            """,
                            params,
                        )
            self._commit(connection)
            return report
        except Exception:
            self._rollback(connection)
            raise
        finally:
            self._close(connection)

    def acquire_digital_human_session_lease(
        self,
        candidate: Dict[str, Any],
        *,
        max_concurrent_sessions: int,
        now_iso: str,
    ) -> Dict[str, Any]:
        item = deepcopy(candidate)
        resource_key = str(item.get("resourceKey") or "")
        user_id = str(item.get("userId") or "")
        device_id = str(item.get("deviceId") or "")
        now = self._parse_iso_datetime(now_iso)
        bounded_capacity = max(1, max_concurrent_sessions)
        connection = self._open_connection()
        try:
            with connection.cursor(row_factory=self._dict_row_factory()) as cursor:
                lock_keys = sorted(
                    {
                        f"digital-human-device:{user_id}:{device_id}",
                        f"digital-human-resource:{resource_key}",
                    }
                )
                for lock_key in lock_keys:
                    cursor.execute(
                        "SELECT pg_advisory_xact_lock(hashtext(%s))",
                        (lock_key,),
                    )
                cursor.execute(
                    """
                    SELECT id, payload FROM digital_human_sessions
                    WHERE status = 'active'
                      AND (resource_key = %s OR (user_id = %s AND device_id = %s))
                    FOR UPDATE
                    """,
                    (resource_key, user_id, device_id),
                )
                rows = cursor.fetchall()
                active: List[Dict[str, Any]] = []
                for row in rows:
                    lease = deepcopy(row["payload"])
                    if self._parse_iso_datetime(str(lease.get("expiresAt") or "")) <= now:
                        expired = deepcopy(lease)
                        expired["status"] = "expired"
                        expired["expiredAt"] = now_iso
                        expired["updatedAt"] = now_iso
                        self._update_digital_human_session_cursor(cursor, expired)
                    else:
                        active.append(lease)

                reusable = next(
                    (lease for lease in active if self._same_digital_human_context(lease, item)),
                    None,
                )
                if reusable is not None:
                    updated = deepcopy(reusable)
                    updated["heartbeatAt"] = item.get("heartbeatAt") or now_iso
                    updated["expiresAt"] = item.get("expiresAt")
                    updated["updatedAt"] = now_iso
                    self._update_digital_human_session_cursor(cursor, updated)
                    self._commit(connection)
                    return {
                        "outcome": "reused",
                        "lease": updated,
                        "activeSessionCount": len(
                            [lease for lease in active if lease.get("resourceKey") == resource_key]
                        ),
                        "retryAfterSeconds": 0,
                    }

                remaining: List[Dict[str, Any]] = []
                for lease in active:
                    if lease.get("userId") == user_id and lease.get("deviceId") == device_id:
                        released = deepcopy(lease)
                        released["status"] = "released"
                        released["releasedAt"] = now_iso
                        released["releaseReason"] = "supersededByDeviceContext"
                        released["updatedAt"] = now_iso
                        self._update_digital_human_session_cursor(cursor, released)
                    else:
                        remaining.append(lease)

                resource_active = [
                    lease
                    for lease in remaining
                    if lease.get("resourceKey") == resource_key and lease.get("status") == "active"
                ]
                if len(resource_active) >= bounded_capacity:
                    retry_after = min(
                        max(
                            1,
                            ceil(
                                (
                                    self._parse_iso_datetime(str(lease.get("expiresAt") or "")) - now
                                ).total_seconds()
                            ),
                        )
                        for lease in resource_active
                    )
                    self._commit(connection)
                    return {
                        "outcome": "conflict",
                        "lease": None,
                        "activeSessionCount": len(resource_active),
                        "retryAfterSeconds": retry_after,
                    }

                item["status"] = "active"
                item.setdefault("createdAt", now_iso)
                item.setdefault("heartbeatAt", now_iso)
                item["updatedAt"] = now_iso
                cursor.execute(
                    """
                    INSERT INTO digital_human_sessions (
                        id, resource_key, user_id, device_id, persona_id, scene, status,
                        payload, heartbeat_at, expires_at, released_at, created_at, updated_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NULL, %s, NOW())
                    RETURNING payload
                    """,
                    self._adapt_params(
                        (
                            item["sessionId"],
                            resource_key,
                            user_id,
                            device_id,
                            item.get("personaId"),
                            item.get("scene"),
                            "active",
                            item,
                            item.get("heartbeatAt"),
                            item.get("expiresAt"),
                            item.get("createdAt"),
                        )
                    ),
                )
                row = cursor.fetchone()
            self._commit(connection)
            saved = deepcopy(row["payload"] if row is not None else item)
            return {
                "outcome": "created",
                "lease": saved,
                "activeSessionCount": len(resource_active) + 1,
                "retryAfterSeconds": 0,
            }
        except Exception:
            self._rollback(connection)
            raise
        finally:
            self._close(connection)

    def drain_expired_digital_human_session_leases(self, *, now_iso: str) -> Dict[str, int]:
        connection = self._open_connection()
        try:
            with connection.cursor(row_factory=self._dict_row_factory()) as cursor:
                cursor.execute(
                    """
                    SELECT id, payload FROM digital_human_sessions
                    WHERE status = 'active' AND expires_at <= %s
                    FOR UPDATE
                    """,
                    (now_iso,),
                )
                rows = cursor.fetchall()
                for row in rows:
                    lease = deepcopy(row["payload"])
                    lease["status"] = "expired"
                    lease["expiredAt"] = now_iso
                    lease["updatedAt"] = now_iso
                    self._update_digital_human_session_cursor(cursor, lease)
                cursor.execute(
                    "SELECT COUNT(*) AS count FROM digital_human_sessions WHERE status = 'active'"
                )
                active_row = cursor.fetchone()
            self._commit(connection)
            return {
                "expiredLeaseCount": len(rows),
                "activeLeaseCount": int((active_row or {}).get("count") or 0),
            }
        except Exception:
            self._rollback(connection)
            raise
        finally:
            self._close(connection)

    def heartbeat_digital_human_session_lease(
        self,
        session_id: str,
        *,
        user_id: str,
        device_id: str,
        heartbeat_at_iso: str,
        expires_at_iso: str,
    ) -> Optional[Dict[str, Any]]:
        connection = self._open_connection()
        try:
            with connection.cursor(row_factory=self._dict_row_factory()) as cursor:
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtext(%s))",
                    (f"digital-human-session:{session_id}",),
                )
                cursor.execute(
                    "SELECT payload FROM digital_human_sessions WHERE id = %s FOR UPDATE",
                    (session_id,),
                )
                row = cursor.fetchone()
                if row is None:
                    self._commit(connection)
                    return None
                lease = deepcopy(row["payload"])
                if lease.get("userId") != user_id or lease.get("deviceId") != device_id:
                    self._commit(connection)
                    return None
                if lease.get("status") != "active":
                    self._commit(connection)
                    return {"outcome": self._inactive_digital_human_outcome(lease), "lease": lease}
                if self._parse_iso_datetime(str(lease.get("expiresAt") or "")) <= self._parse_iso_datetime(heartbeat_at_iso):
                    lease["status"] = "expired"
                    lease["expiredAt"] = heartbeat_at_iso
                    lease["updatedAt"] = heartbeat_at_iso
                    self._update_digital_human_session_cursor(cursor, lease)
                    self._commit(connection)
                    return {"outcome": "expired", "lease": lease}
                lease["heartbeatAt"] = heartbeat_at_iso
                lease["expiresAt"] = expires_at_iso
                lease["updatedAt"] = heartbeat_at_iso
                self._update_digital_human_session_cursor(cursor, lease)
            self._commit(connection)
            return {"outcome": "active", "lease": deepcopy(lease)}
        except Exception:
            self._rollback(connection)
            raise
        finally:
            self._close(connection)

    def release_digital_human_session_lease(
        self,
        session_id: str,
        *,
        user_id: str,
        device_id: str,
        released_at_iso: str,
        reason: str,
    ) -> Optional[Dict[str, Any]]:
        connection = self._open_connection()
        try:
            with connection.cursor(row_factory=self._dict_row_factory()) as cursor:
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtext(%s))",
                    (f"digital-human-session:{session_id}",),
                )
                cursor.execute(
                    "SELECT payload FROM digital_human_sessions WHERE id = %s FOR UPDATE",
                    (session_id,),
                )
                row = cursor.fetchone()
                if row is None:
                    self._commit(connection)
                    return None
                lease = deepcopy(row["payload"])
                if lease.get("userId") != user_id or lease.get("deviceId") != device_id:
                    self._commit(connection)
                    return None
                if lease.get("status") == "released":
                    self._commit(connection)
                    return {"outcome": "alreadyReleased", "lease": lease}
                if lease.get("status") == "expired":
                    self._commit(connection)
                    return {"outcome": "alreadyExpired", "lease": lease}
                lease["status"] = "released"
                lease["releasedAt"] = released_at_iso
                lease["releaseReason"] = reason
                lease["updatedAt"] = released_at_iso
                self._update_digital_human_session_cursor(cursor, lease)
            self._commit(connection)
            return {"outcome": "released", "lease": deepcopy(lease)}
        except Exception:
            self._rollback(connection)
            raise
        finally:
            self._close(connection)

    def get_digital_human_session_lease(self, session_id: str) -> Optional[Dict[str, Any]]:
        row = self._fetchone(
            "SELECT payload FROM digital_human_sessions WHERE id = %s",
            (session_id,),
        )
        return None if row is None else deepcopy(row["payload"])

    def add_memory(self, user_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        item = self._with_identity(payload, "memory", user_id)
        return self._insert_payload("memories", user_id, item)

    def resolve_resource_authority(
        self,
        resource_type: str,
        resource_id: str,
    ) -> Optional[Dict[str, Any]]:
        table = self._RESOURCE_AUTHORITY_TABLES.get(resource_type)
        if table is None:
            raise ValueError(f"unsupported resource type: {resource_type}")
        row = self._fetchone(
            f"""
            SELECT id, vault_id, owner_subject_id, row_version, authority_state
            FROM {table}
            WHERE id = %s
            """,
            (resource_id,),
        )
        if row is None:
            return None
        return {
            "resourceType": resource_type,
            "resourceId": str(row["id"]),
            "vaultId": str(row["vault_id"]),
            "ownerSubjectId": str(row["owner_subject_id"]),
            "rowVersion": int(row["row_version"]),
            "authorityState": str(row["authority_state"]),
        }

    def list_memories(self, user_id: str) -> List[Dict[str, Any]]:
        return self._list_payloads("memories", user_id)

    def add_archive_item(self, user_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        item = self._with_identity(payload, "archive", user_id)
        row = self._fetchone(
            """
            INSERT INTO archive_items (user_id, id, payload, created_at)
            VALUES (%s, %s, %s, NOW())
            ON CONFLICT (id) DO UPDATE SET
                payload = EXCLUDED.payload,
                created_at = NOW()
            WHERE archive_items.user_id = EXCLUDED.user_id
            RETURNING payload
            """,
            (user_id, item["id"], item),
            commit=True,
        )
        if row is None:
            raise ArchiveItemOwnershipConflict("archive item id belongs to another owner")
        return deepcopy(row["payload"])

    def get_time_letter_for_atomic_delivery(
        self,
        owner_subject_id: str,
        letter_id: str,
    ) -> Optional[Dict[str, Any]]:
        """Lock one hidden V4 TimeLetter inside the caller's active UoW.

        This is intentionally separate from the legacy due dispatcher.  The
        caller validates the sealed envelope before it writes any target
        mailbox/receipt and retains ``rowVersion`` for the final CAS update.
        """

        if self._current_uow.get() is None:
            raise RuntimeError("atomic timeLetter delivery requires an active unit of work")
        row = self._fetchone(
            """
            SELECT payload, row_version
            FROM archive_items
            WHERE user_id = %s AND id = %s AND authority_state = 'active'
            FOR UPDATE
            """,
            (owner_subject_id, letter_id),
        )
        if row is None:
            return None
        item = deepcopy(row["payload"])
        item["rowVersion"] = int(row.get("row_version") or 1)
        return item

    def update_time_letter_delivery_summary(
        self,
        owner_subject_id: str,
        letter_id: str,
        snapshot: Any,
        expected_row_version: int,
        summary: Dict[str, Any],
        delivered_at_iso: str,
    ) -> Optional[Dict[str, Any]]:
        """CAS-finalize a V4 target-delivery summary in the active UoW.

        The row is still locked by ``get_time_letter_for_atomic_delivery``.
        Rechecking the immutable envelope plus ``row_version`` makes a stale
        plan fail closed instead of writing a delivered-looking aggregate.
        """

        if self._current_uow.get() is None:
            raise RuntimeError("atomic timeLetter delivery requires an active unit of work")
        delivery_status = str(summary.get("deliveryStatus") or "").strip()
        if delivery_status not in {"delivered", "partial", "blocked"}:
            raise ValueError("timeLetter delivery summary requires a terminal deliveryStatus")
        if not isinstance(expected_row_version, int) or expected_row_version < 1:
            raise ValueError("timeLetter delivery summary requires an expected row version")

        row = self._fetchone(
            """
            SELECT payload, row_version
            FROM archive_items
            WHERE user_id = %s AND id = %s AND authority_state = 'active'
            FOR UPDATE
            """,
            (owner_subject_id, letter_id),
        )
        if row is None or int(row.get("row_version") or 0) != expected_row_version:
            return None
        item = deepcopy(row["payload"])
        metadata = deepcopy(item.get("metadata") if isinstance(item.get("metadata"), dict) else {})
        if (
            str(item.get("kind") or "") != "timeLetter"
            or str(self._time_letter_delivery_field(item, metadata, "deliveryState") or "") != "sealed"
            or str(self._time_letter_delivery_field(item, metadata, "deliveryStatus") or "") != "scheduled"
            or str(self._time_letter_delivery_field(item, metadata, "ownerSubjectId") or "")
            != str(snapshot.owner_subject_id)
            or str(self._time_letter_delivery_field(item, metadata, "vaultId") or "")
            != str(snapshot.vault_id)
            or int(self._time_letter_delivery_field(item, metadata, "authorityEpoch") or -1)
            != int(snapshot.authority_epoch)
            or int(self._time_letter_delivery_field(item, metadata, "sealedVersion") or -1)
            != int(snapshot.sealed_version)
            or str(self._time_letter_delivery_field(item, metadata, "sealedPayloadHash") or "")
            != str(snapshot.sealed_payload_hash)
            or str(self._time_letter_delivery_field(item, metadata, "openAt") or "")
            != str(snapshot.open_at)
        ):
            return None

        item["deliveryStatus"] = delivery_status
        item["deliveryExecutionState"] = delivery_status
        item["deliverySummary"] = deepcopy(summary)
        item["deliveredAt"] = delivered_at_iso
        item["dispatchAttemptedAt"] = delivered_at_iso
        item["deliveryProtocolVersion"] = str(summary.get("schemaVersion") or "")
        item["updatedAt"] = delivered_at_iso
        metadata["deliveryStatus"] = delivery_status
        metadata["deliveryExecutionState"] = delivery_status
        metadata["deliverySummary"] = deepcopy(summary)
        metadata["deliveredAt"] = delivered_at_iso
        metadata["dispatchAttemptedAt"] = delivered_at_iso
        metadata["deliveryProtocolVersion"] = str(summary.get("schemaVersion") or "")
        item["metadata"] = metadata

        updated = self._fetchone(
            """
            UPDATE archive_items
            SET payload = %s
            WHERE user_id = %s AND id = %s AND row_version = %s
                AND authority_state = 'active'
            RETURNING payload, row_version
            """,
            (item, owner_subject_id, letter_id, expected_row_version),
            commit=True,
        )
        if updated is None:
            return None
        result = deepcopy(updated["payload"])
        result["rowVersion"] = int(updated.get("row_version") or expected_row_version + 1)
        return result

    def create_owner_truth_source(
        self,
        record: OwnerTruthSourceWriteRecord,
    ) -> OwnerTruthSourceCommandResult:
        """Persist an idempotent V1 text Source plus append-only command receipt.

        The method is deliberately independent of legacy ``archive_items``.
        When called by the Archive facade inside an existing request UoW, its
        nested transaction acts as a savepoint so a shadow-only failure cannot
        leave the legacy transaction in an aborted PostgreSQL state.
        """

        if not isinstance(record, OwnerTruthSourceWriteRecord):
            raise TypeError("owner truth source write record is required")
        if self._current_uow.get() is None:
            with self.request_unit_of_work(
                correlation_id=f"owner-truth-source-{record.receipt_id}",
                command_id=record.command_id_hash,
            ):
                return self.create_owner_truth_source(record)

        active = self._current_uow.get()
        if active is None:  # pragma: no cover - guarded above
            raise RuntimeError("owner truth source requires a unit of work")
        connection = active.connection
        with connection.transaction():
            with connection.cursor(row_factory=self._dict_row_factory()) as cursor:
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0)) AS locked",
                    (f"owner-truth-source:{record.vault_id}:{record.command_id_hash}",),
                )
                cursor.execute(
                    """
                    INSERT INTO owner_truth.vaults (vault_id, owner_subject_id)
                    VALUES (%s, %s)
                    ON CONFLICT (vault_id) DO UPDATE
                    SET updated_at = NOW()
                    WHERE owner_truth.vaults.owner_subject_id = EXCLUDED.owner_subject_id
                    RETURNING vault_id, owner_subject_id, authority_epoch
                    """,
                    (record.vault_id, record.owner_subject_id),
                )
                vault = cursor.fetchone()
                if vault is None:
                    raise OwnerTruthSourceCommandConflict("vault owner does not match command owner")
                authority_epoch = int(vault["authority_epoch"])

                cursor.execute(
                    """
                    SELECT id, payload_hash, source_id, expected_version,
                        actor_subject_id, authority_epoch, policy_version
                    FROM owner_truth.source_command_receipts
                    WHERE vault_id = %s AND command_id_hash = %s
                    FOR UPDATE
                    """,
                    (record.vault_id, record.command_id_hash),
                )
                existing_receipt = cursor.fetchone()
                if existing_receipt is not None:
                    if any(
                        (
                            str(existing_receipt[key]) != str(expected)
                            for key, expected in (
                                ("payload_hash", record.payload_hash),
                                ("source_id", record.source_id),
                                ("expected_version", record.expected_version),
                                ("actor_subject_id", record.actor_subject_id),
                            )
                        )
                    ):
                        raise OwnerTruthSourceCommandConflict(
                            "commandId cannot be reused with a different source payload"
                        )
                    cursor.execute(
                        """
                        SELECT source_version, authority_epoch, content_hash
                        FROM owner_truth.sources
                        WHERE vault_id = %s AND id = %s
                        """,
                        (record.vault_id, record.source_id),
                    )
                    source = cursor.fetchone()
                    if source is None:
                        raise RuntimeError("owner truth command receipt points to a missing source")
                    return OwnerTruthSourceCommandResult(
                        outcome="deduplicated",
                        receipt_id=str(existing_receipt["id"]),
                        source_id=record.source_id,
                        source_version=int(source["source_version"]),
                        authority_epoch=int(source["authority_epoch"]),
                        content_hash=str(source["content_hash"]),
                    )

                if (
                    record.expected_authority_epoch is not None
                    and record.expected_authority_epoch != authority_epoch
                ):
                    raise OwnerTruthSourceAuthorityEpochConflict(
                        expected_epoch=record.expected_authority_epoch,
                        current_epoch=authority_epoch,
                    )

                if record.expected_version != 0:
                    raise OwnerTruthSourceVersionConflict(
                        expected_version=record.expected_version,
                        current_version=0,
                    )

                cursor.execute(
                    """
                    SELECT id FROM owner_truth.sources
                    WHERE vault_id = %s AND id = %s
                    FOR UPDATE
                    """,
                    (record.vault_id, record.source_id),
                )
                if cursor.fetchone() is not None:
                    raise OwnerTruthSourceCommandConflict(
                        "sourceId already exists without this command receipt"
                    )

                cursor.execute(
                    """
                    INSERT INTO owner_truth.sources (
                        id, vault_id, owner_subject_id, source_kind, state,
                        source_version, content_hash, content_payload,
                        policy_version, authority_epoch, metadata
                    ) VALUES (%s, %s, %s, %s, 'active', 1, %s, %s, %s, %s, %s)
                    RETURNING source_version, authority_epoch, content_hash
                    """,
                    self._adapt_params(
                        (
                            record.source_id,
                            record.vault_id,
                            record.owner_subject_id,
                            record.source_kind.value,
                            record.content_hash,
                            dict(record.content_payload),
                            record.policy_version,
                            authority_epoch,
                            dict(record.metadata),
                        )
                    ),
                )
                source = cursor.fetchone()
                cursor.execute(
                    """
                    INSERT INTO owner_truth.source_command_receipts (
                        id, vault_id, command_id_hash, payload_hash, source_id,
                        expected_version, actor_subject_id, authority_epoch, policy_version
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        record.receipt_id,
                        record.vault_id,
                        record.command_id_hash,
                        record.payload_hash,
                        record.source_id,
                        record.expected_version,
                        record.actor_subject_id,
                        authority_epoch,
                        record.policy_version,
                    ),
                )

        return OwnerTruthSourceCommandResult(
            outcome="created",
            receipt_id=record.receipt_id,
            source_id=record.source_id,
            source_version=int(source["source_version"]),
            authority_epoch=int(source["authority_epoch"]),
            content_hash=str(source["content_hash"]),
        )

    def get_owner_truth_vault(self, vault_id: str) -> Optional[Dict[str, Any]]:
        row = self._fetchone(
            """
            SELECT vault_id, owner_subject_id, authority_epoch, status, created_at, updated_at
            FROM owner_truth.vaults
            WHERE vault_id = %s
            """,
            (vault_id,),
        )
        if row is None:
            return None
        return {
            "vaultId": str(row["vault_id"]),
            "ownerSubjectId": str(row["owner_subject_id"]),
            "authorityEpoch": int(row.get("authority_epoch") or 0),
            "status": str(row.get("status") or "active"),
            "createdAt": self._iso_value(row.get("created_at")),
            "updatedAt": self._iso_value(row.get("updated_at")),
        }

    def create_owner_truth_family_contribution_grant(
        self,
        grant: Mapping[str, Any],
    ) -> Dict[str, Any]:
        row = self._fetchone(
            """
            INSERT INTO owner_truth.family_contribution_grants (
                id, vault_id, owner_subject_id, contributor_subject_id,
                relationship_id, relationship_epoch, scope, status, row_version,
                create_command_id_hash, create_payload_hash, admission_mode,
                authorization_evidence, created_at, updated_at
            ) VALUES (
                %s, %s, %s, %s, %s, %s, %s, 'active', 1, %s, %s, %s, %s, %s, %s
            )
            ON CONFLICT (vault_id, create_command_id_hash) DO NOTHING
            RETURNING id, vault_id, owner_subject_id, contributor_subject_id,
                relationship_id, relationship_epoch, scope, status, row_version,
                create_command_id_hash, create_payload_hash, revoke_command_id_hash,
                revoke_payload_hash, admission_mode, authorization_evidence,
                revoked_at, revocation_reason, created_at, updated_at
            """,
            (
                grant["id"],
                grant["vaultId"],
                grant["ownerSubjectId"],
                grant["contributorSubjectId"],
                grant["relationshipId"],
                grant["relationshipEpoch"],
                grant["scope"],
                grant["createCommandIdHash"],
                grant["createPayloadHash"],
                grant.get("admissionMode", "qa"),
                Jsonb(dict(grant.get("authorizationEvidence") or {})),
                grant["createdAt"],
                grant["updatedAt"],
            ),
        )
        if row is not None:
            return self._owner_truth_family_contribution_grant_payload(row)
        existing = self._fetchone(
            """
            SELECT id, vault_id, owner_subject_id, contributor_subject_id,
                relationship_id, relationship_epoch, scope, status, row_version,
                create_command_id_hash, create_payload_hash, revoke_command_id_hash,
                revoke_payload_hash, admission_mode, authorization_evidence,
                revoked_at, revocation_reason, created_at, updated_at
            FROM owner_truth.family_contribution_grants
            WHERE vault_id = %s AND create_command_id_hash = %s
            """,
            (grant["vaultId"], grant["createCommandIdHash"]),
        )
        if (
            existing is None
            or str(existing.get("id") or "") != str(grant["id"])
            or str(existing.get("create_payload_hash") or "")
            != str(grant["createPayloadHash"])
        ):
            raise ValueError("family contribution command conflict")
        result = self._owner_truth_family_contribution_grant_payload(existing)
        result["deduplicated"] = True
        return result

    def get_owner_truth_family_contribution_grant(
        self,
        vault_id: str,
        grant_id: str,
    ) -> Optional[Dict[str, Any]]:
        row = self._fetchone(
            """
            SELECT id, vault_id, owner_subject_id, contributor_subject_id,
                relationship_id, relationship_epoch, scope, status, row_version,
                create_command_id_hash, create_payload_hash, revoke_command_id_hash,
                revoke_payload_hash, admission_mode, authorization_evidence,
                revoked_at, revocation_reason, created_at, updated_at
            FROM owner_truth.family_contribution_grants
            WHERE vault_id = %s AND id = %s
            """,
            (vault_id, grant_id),
        )
        return None if row is None else self._owner_truth_family_contribution_grant_payload(row)

    def list_owner_truth_family_contribution_grants(
        self,
        *,
        owner_subject_id: Optional[str] = None,
        contributor_subject_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        if bool(owner_subject_id) == bool(contributor_subject_id):
            return []
        field = "owner_subject_id" if owner_subject_id else "contributor_subject_id"
        subject_id = owner_subject_id or contributor_subject_id
        rows = self._fetchall(
            f"""
            SELECT *
            FROM owner_truth.family_contribution_grants
            WHERE {field} = %s
            ORDER BY updated_at DESC, id
            LIMIT 500
            """,
            (subject_id,),
        )
        return [self._owner_truth_family_contribution_grant_payload(row) for row in rows]

    def create_owner_truth_family_contribution_submission(
        self,
        submission: Mapping[str, Any],
    ) -> Dict[str, Any]:
        row = self._fetchone(
            """
            INSERT INTO owner_truth.family_contribution_submissions (
                id, vault_id, grant_id, owner_subject_id, contributor_subject_id,
                relationship_id, relationship_epoch, grant_version,
                material_kind, text_content, source_object_id, status, row_version,
                create_command_id_hash, create_payload_hash, created_at, updated_at
            ) VALUES (
                %s, %s, %s, %s, %s, %s, %s, %s,
                %s, %s, %s, 'pendingReview', 1, %s, %s, %s, %s
            )
            ON CONFLICT (vault_id, create_command_id_hash) DO NOTHING
            RETURNING *
            """,
            (
                submission["id"],
                submission["vaultId"],
                submission["grantId"],
                submission["ownerSubjectId"],
                submission["contributorSubjectId"],
                submission["relationshipId"],
                submission["relationshipEpoch"],
                submission["grantVersion"],
                submission["materialKind"],
                submission.get("text"),
                submission.get("sourceObjectId"),
                submission["createCommandIdHash"],
                submission["createPayloadHash"],
                submission["createdAt"],
                submission["updatedAt"],
            ),
        )
        if row is not None:
            return self._owner_truth_family_contribution_submission_payload(row)
        existing = self._fetchone(
            """
            SELECT * FROM owner_truth.family_contribution_submissions
            WHERE vault_id = %s AND create_command_id_hash = %s
            """,
            (submission["vaultId"], submission["createCommandIdHash"]),
        )
        if (
            existing is None
            or str(existing.get("id") or "") != str(submission["id"])
            or str(existing.get("create_payload_hash") or "")
            != str(submission["createPayloadHash"])
        ):
            raise ValueError("family contribution submission command conflict")
        result = self._owner_truth_family_contribution_submission_payload(existing)
        result["deduplicated"] = True
        return result

    def get_owner_truth_family_contribution_submission(
        self,
        vault_id: str,
        submission_id: str,
    ) -> Optional[Dict[str, Any]]:
        row = self._fetchone(
            """
            SELECT * FROM owner_truth.family_contribution_submissions
            WHERE vault_id = %s AND id = %s
            """,
            (vault_id, submission_id),
        )
        return None if row is None else self._owner_truth_family_contribution_submission_payload(row)

    def list_owner_truth_family_contribution_submissions(
        self,
        *,
        owner_subject_id: Optional[str] = None,
        contributor_subject_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        if bool(owner_subject_id) == bool(contributor_subject_id):
            return []
        field = "owner_subject_id" if owner_subject_id else "contributor_subject_id"
        subject_id = owner_subject_id or contributor_subject_id
        rows = self._fetchall(
            f"""
            SELECT * FROM owner_truth.family_contribution_submissions
            WHERE {field} = %s
            ORDER BY updated_at DESC, id
            LIMIT 500
            """,
            (subject_id,),
        )
        return [self._owner_truth_family_contribution_submission_payload(row) for row in rows]

    def decide_owner_truth_family_contribution_submission(
        self,
        *,
        vault_id: str,
        owner_subject_id: str,
        submission_id: str,
        expected_version: int,
        decision: str,
        decision_command_id_hash: str,
        decision_payload_hash: str,
        decided_at_iso: str,
        reason: str,
        source_id: Optional[str],
    ) -> Optional[Dict[str, Any]]:
        existing = self._fetchone(
            """
            SELECT * FROM owner_truth.family_contribution_submissions
            WHERE vault_id = %s AND id = %s AND owner_subject_id = %s
            FOR UPDATE
            """,
            (vault_id, submission_id, owner_subject_id),
        )
        if existing is None:
            return None
        if str(existing.get("status") or "") == decision:
            if (
                str(existing.get("decision_command_id_hash") or "")
                == decision_command_id_hash
                and str(existing.get("decision_payload_hash") or "")
                == decision_payload_hash
            ):
                result = self._owner_truth_family_contribution_submission_payload(existing)
                result["deduplicated"] = True
                return result
            return None
        if (
            str(existing.get("status") or "") != "pendingReview"
            or int(existing.get("row_version") or 0) != expected_version
        ):
            return None
        updated = self._fetchone(
            """
            UPDATE owner_truth.family_contribution_submissions
            SET status = %s, row_version = row_version + 1,
                decision_command_id_hash = %s, decision_payload_hash = %s,
                decided_at = %s, decision_reason = %s, source_id = %s,
                updated_at = %s
            WHERE vault_id = %s AND id = %s AND owner_subject_id = %s
              AND status = 'pendingReview' AND row_version = %s
            RETURNING *
            """,
            (
                decision,
                decision_command_id_hash,
                decision_payload_hash,
                decided_at_iso,
                reason,
                source_id,
                decided_at_iso,
                vault_id,
                submission_id,
                owner_subject_id,
                expected_version,
            ),
        )
        return None if updated is None else self._owner_truth_family_contribution_submission_payload(updated)

    def withdraw_owner_truth_family_contributions(
        self,
        *,
        vault_id: str,
        grant_id: str,
        withdrawn_at_iso: str,
    ) -> None:
        rows = self._fetchall(
            """
            UPDATE owner_truth.family_contribution_submissions
            SET status = 'withdrawn', row_version = row_version + 1,
                decision_reason = 'grantRevoked', updated_at = %s
            WHERE vault_id = %s AND grant_id = %s AND status <> 'withdrawn'
            RETURNING source_id, source_object_id
            """,
            (withdrawn_at_iso, vault_id, grant_id),
        )
        for row in rows:
            source_id = row.get("source_id")
            if source_id is not None:
                self._fetchone(
                    """
                    UPDATE owner_truth.sources
                    SET state = 'deleted', updated_at = NOW()
                    WHERE vault_id = %s AND id = %s
                    RETURNING id
                    """,
                    (vault_id, source_id),
                )
            source_object_id = row.get("source_object_id")
            if source_object_id is not None:
                self.owner_truth_media_source_object_repository().revoke_access_for_family_contribution(
                    vault_id=vault_id,
                    source_object_id=str(source_object_id),
                )

    def get_owner_truth_family_contribution_media_source_object(
        self,
        *,
        vault_id: str,
        owner_subject_id: str,
        source_object_id: str,
    ) -> Optional[Dict[str, Any]]:
        try:
            return dict(
                self.owner_truth_media_source_object_repository().get_source_object(
                    vault_id=vault_id,
                    source_object_id=source_object_id,
                    owner_subject_id=owner_subject_id,
                )
            )
        except OwnerTruthMediaIngestionError:
            return None

    def revoke_owner_truth_family_contribution_grant(
        self,
        *,
        vault_id: str,
        owner_subject_id: str,
        grant_id: str,
        expected_version: int,
        revoke_command_id_hash: str,
        revoke_payload_hash: str,
        revoked_at_iso: str,
        reason: str,
    ) -> Optional[Dict[str, Any]]:
        row = self._fetchone(
            """
            SELECT id, vault_id, owner_subject_id, contributor_subject_id,
                relationship_id, relationship_epoch, scope, status, row_version,
                create_command_id_hash, create_payload_hash, revoke_command_id_hash,
                revoke_payload_hash, admission_mode, authorization_evidence,
                revoked_at, revocation_reason, created_at, updated_at
            FROM owner_truth.family_contribution_grants
            WHERE vault_id = %s AND id = %s AND owner_subject_id = %s
            FOR UPDATE
            """,
            (vault_id, grant_id, owner_subject_id),
        )
        if row is None:
            return None
        if str(row.get("status") or "") == "revoked":
            if (
                str(row.get("revoke_command_id_hash") or "") == revoke_command_id_hash
                and str(row.get("revoke_payload_hash") or "") == revoke_payload_hash
            ):
                result = self._owner_truth_family_contribution_grant_payload(row)
                result["deduplicated"] = True
                return result
            return None
        if int(row.get("row_version") or 0) != expected_version:
            return None
        updated = self._fetchone(
            """
            UPDATE owner_truth.family_contribution_grants
            SET status = 'revoked', row_version = row_version + 1,
                revoke_command_id_hash = %s, revoke_payload_hash = %s,
                revoked_at = %s, revocation_reason = %s, updated_at = %s
            WHERE vault_id = %s AND id = %s AND owner_subject_id = %s
                AND status = 'active' AND row_version = %s
            RETURNING id, vault_id, owner_subject_id, contributor_subject_id,
                relationship_id, relationship_epoch, scope, status, row_version,
                create_command_id_hash, create_payload_hash, revoke_command_id_hash,
                revoke_payload_hash, admission_mode, authorization_evidence,
                revoked_at, revocation_reason, created_at, updated_at
            """,
            (
                revoke_command_id_hash,
                revoke_payload_hash,
                revoked_at_iso,
                reason,
                revoked_at_iso,
                vault_id,
                grant_id,
                owner_subject_id,
                expected_version,
            ),
        )
        return None if updated is None else self._owner_truth_family_contribution_grant_payload(updated)

    def list_owner_truth_data_rights_records(self, user_id: str) -> Dict[str, List[Dict[str, Any]]]:
        return read_owner_truth_data_rights_records(
            subject_id=user_id,
            fetchall=self._fetchall,
        )

    def list_owner_truth_media_export_objects(self, user_id: str) -> List[Dict[str, Any]]:
        rows = self._fetchall(
            """
            SELECT media.*
            FROM owner_truth.media_source_objects AS media
            INNER JOIN owner_truth.vaults AS vault
                ON vault.vault_id = media.vault_id
            WHERE vault.owner_subject_id = %s
              AND media.owner_subject_id = vault.owner_subject_id
            ORDER BY media.created_at, media.id
            LIMIT 1000
            """,
            (user_id,),
        )
        return [
            PostgresOwnerTruthMediaSourceObjectRepository._source_object_record(row)
            for row in rows
        ]

    def owner_truth_data_rights_counts(self, user_id: str) -> Dict[str, int]:
        return count_owner_truth_data_rights_records(
            subject_id=user_id,
            fetchone=self._fetchone,
        )

    def list_archive_items(self, user_id: str) -> List[Dict[str, Any]]:
        rows = self._fetchall(
            """
            SELECT payload FROM archive_items
            WHERE user_id = %s AND authority_state = 'active'
            ORDER BY created_at DESC
            """,
            (user_id,),
        )
        return [deepcopy(row["payload"]) for row in rows]

    def delete_archive_item(self, user_id: str, item_id: str) -> Optional[Dict[str, Any]]:
        row = self._fetchone(
            """
            DELETE FROM archive_items
            WHERE user_id = %s AND id = %s
            RETURNING payload
            """,
            (user_id, item_id),
            commit=True,
        )
        return None if row is None else deepcopy(row["payload"])

    def delete_archive_item_with_kb_mutation(
        self,
        user_id: str,
        item_id: str,
        *,
        operation_id: str,
        base_revision: int,
        mutation: Optional[Dict[str, Any]] = None,
        governance_summary: Optional[Dict[str, Any]] = None,
        expected_version: Optional[int] = None,
    ) -> Dict[str, Any]:
        operation_kind = KB_OPERATION_ARCHIVE_DELETE
        schema_version = 1
        payload_hash = knowledge_operation_payload_fingerprint(
            operation_kind,
            schema_version,
            {"itemId": item_id},
        )
        connection = self._open_connection()
        try:
            with connection.cursor(row_factory=self._dict_row_factory()) as cursor:
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtext(%s))",
                    (f"knowledge:{user_id}",),
                )
                cursor.execute(
                    """
                    INSERT INTO kb_change_feed_state (user_id, minimum_since_revision, updated_at)
                    VALUES (%s, 0, NOW())
                    ON CONFLICT (user_id) DO NOTHING
                    """,
                    (user_id,),
                )
                receipt_result = self._kb_operation_receipt_replay_cursor(
                    cursor,
                    user_id,
                    operation_id,
                    operation_kind=operation_kind,
                    payload_hash=payload_hash,
                )
                if receipt_result is not None:
                    receipt_result["item"] = None
                    self._commit(connection)
                    return receipt_result
                cursor.execute(
                    """
                    SELECT revision, graph, mutation, created_at
                    FROM kb_changes
                    WHERE user_id = %s AND operation_id = %s
                    """,
                    (user_id, operation_id),
                )
                existing = cursor.fetchone()
                if existing is not None:
                    stored_mutation = existing.get("mutation")
                    self._commit(connection)
                    return {
                        "item": None,
                        "duplicate": True,
                        "operationPayloadVerified": False,
                        "revision": int(existing["revision"]),
                        "graph": deepcopy(existing["graph"]),
                        "mutationSchemaVersion": 2 if stored_mutation is not None else 1,
                        "mutation": deepcopy(stored_mutation),
                    }

                cursor.execute(
                    """
                    SELECT payload, row_version
                    FROM archive_items
                    WHERE user_id = %s AND id = %s
                    FOR UPDATE
                    """,
                    (user_id, item_id),
                )
                archive_row = cursor.fetchone()
                if archive_row is None:
                    raise ArchiveItemNotFound("archive item not found")
                current_resource_version = int(archive_row.get("row_version") or 1)
                if expected_version is not None and expected_version != current_resource_version:
                    raise ResourceVersionConflict(
                        expected_version=expected_version,
                        current_version=current_resource_version,
                    )
                item = deepcopy(archive_row["payload"])
                if is_sealed_time_letter(item):
                    raise ArchiveItemDeletionForbidden("sealed timeLetter cannot be deleted")

                cursor.execute(
                    """
                    SELECT graph, revision, updated_at
                    FROM kb_snapshots
                    WHERE user_id = %s
                    FOR UPDATE
                    """,
                    (user_id,),
                )
                current = cursor.fetchone()
                current_revision = int((current or {}).get("revision") or 0)
                if base_revision != current_revision:
                    raise KnowledgeRevisionConflict(
                        current_revision=current_revision,
                        expected_revision=base_revision,
                    )

                graph = deepcopy((current or {}).get("graph") or {})
                revision = current_revision
                normalized_mutation = None
                if mutation is not None:
                    graph, normalized_mutation = apply_kb_mutation_v2(graph, mutation)
                    revision += 1
                    cursor.execute(
                        """
                        INSERT INTO kb_snapshots (user_id, graph, revision, updated_at)
                        VALUES (%s, %s, %s, NOW())
                        ON CONFLICT (user_id) DO UPDATE SET
                            graph = EXCLUDED.graph,
                            revision = EXCLUDED.revision,
                            updated_at = NOW()
                        RETURNING graph, revision, updated_at
                        """,
                        self._adapt_params((user_id, graph, revision)),
                    )
                    saved = cursor.fetchone()
                    graph = deepcopy(saved["graph"])
                    revision = int(saved["revision"])
                    cursor.execute(
                        """
                        INSERT INTO kb_changes (
                            user_id, revision, operation_id, graph, mutation, created_at
                        )
                        VALUES (%s, %s, %s, %s, %s, NOW())
                        RETURNING revision, operation_id, graph, mutation, created_at
                        """,
                        self._adapt_params(
                            (user_id, revision, operation_id, graph, normalized_mutation)
                        ),
                    )
                    cursor.fetchone()

                cursor.execute(
                    """
                    DELETE FROM archive_items
                    WHERE user_id = %s AND id = %s
                    RETURNING payload
                    """,
                    (user_id, item_id),
                )
                deleted = cursor.fetchone()
                if deleted is None:
                    raise ArchiveItemNotFound("archive item not found")
                result = {
                    "item": deepcopy(deleted["payload"]),
                    "duplicate": False,
                    "operationPayloadVerified": True,
                    "revision": revision,
                    "graph": graph,
                    "mutationSchemaVersion": 2 if normalized_mutation is not None else None,
                    "mutation": deepcopy(normalized_mutation),
                }
                self._insert_kb_operation_receipt_cursor(
                    cursor,
                    user_id,
                    operation_id,
                    operation_kind=operation_kind,
                    schema_version=schema_version,
                    payload_hash=payload_hash,
                    result={**deepcopy(result), "item": None},
                    governance_summary=governance_summary,
                )
            self._commit(connection)
            return result
        except Exception:
            self._rollback(connection)
            raise
        finally:
            self._close(connection)

    def mark_due_time_letters_delivered(
        self,
        cutoff_iso: str,
        delivered_at_iso: str,
        limit: int = 25,
    ) -> List[Dict[str, Any]]:
        bounded_limit = max(1, min(limit, 100))
        rows = self._fetchall(
            """
            SELECT user_id, id, payload FROM archive_items
            WHERE payload->>'kind' = 'timeLetter'
                AND COALESCE(payload->>'deliveryState', payload->'metadata'->>'deliveryState') = 'sealed'
                AND COALESCE(
                    payload->>'deliveryStatus',
                    payload->'metadata'->>'deliveryStatus',
                    payload->'metadata'->>'deliveryExecutionState'
                ) = 'scheduled'
                -- V4 targets are consumed only by the hidden receipt-first
                -- path.  The legacy dispatcher must never race it.
                AND COALESCE(
                    payload->>'deliveryProtocolVersion',
                    payload->'metadata'->>'deliveryProtocolVersion'
                ) IS DISTINCT FROM 'time-letter-delivery-v1'
                AND COALESCE(payload->>'openAt', payload->'metadata'->>'openAt') <= %s
            ORDER BY COALESCE(payload->>'openAt', payload->'metadata'->>'openAt') ASC
            LIMIT %s
            """,
            (cutoff_iso, bounded_limit),
        )

        dispatched: List[Dict[str, Any]] = []
        for row in rows:
            item = deepcopy(row["payload"])
            metadata = deepcopy(item.get("metadata") if isinstance(item.get("metadata"), dict) else {})
            item["userId"] = row["user_id"]
            item["ownerUserId"] = row["user_id"]
            item["deliveryStatus"] = "delivered"
            item["deliveryExecutionState"] = "delivered"
            item["deliveryScheduleState"] = "dispatched"
            item["deliveryProviderState"] = "local_notification_and_in_app"
            item["deliveredAt"] = delivered_at_iso
            item["dispatchAttemptedAt"] = delivered_at_iso
            item["providerDeliveryAttempted"] = False
            metadata["deliveryStatus"] = "delivered"
            metadata["deliveryExecutionState"] = "delivered"
            metadata["deliveryScheduleState"] = "dispatched"
            metadata["deliveryProviderState"] = "local_notification_and_in_app"
            metadata["deliveredAt"] = delivered_at_iso
            metadata["dispatchAttemptedAt"] = delivered_at_iso
            metadata["ownerUserId"] = row["user_id"]
            item["metadata"] = metadata
            item["updatedAt"] = delivered_at_iso
            updated = self._fetchone(
                """
                UPDATE archive_items
                SET payload = %s
                WHERE user_id = %s AND id = %s
                    AND payload->>'kind' = 'timeLetter'
                    AND COALESCE(
                        payload->>'deliveryStatus',
                        payload->'metadata'->>'deliveryStatus',
                        payload->'metadata'->>'deliveryExecutionState'
                    ) = 'scheduled'
                    AND COALESCE(
                        payload->>'deliveryProtocolVersion',
                        payload->'metadata'->>'deliveryProtocolVersion'
                    ) IS DISTINCT FROM 'time-letter-delivery-v1'
                    AND COALESCE(payload->>'openAt', payload->'metadata'->>'openAt') <= %s
                RETURNING payload
                """,
                (item, row["user_id"], row["id"], cutoff_iso),
                commit=True,
            )
            if updated is not None:
                dispatched.append(deepcopy(updated["payload"]))
        return dispatched

    def add_mailbox_letter(self, user_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        item = self._with_identity(payload, "mailbox", user_id)
        item["updatedAt"] = self._now()
        row = self._fetchone(
            """
            INSERT INTO mailbox_letters (user_id, id, payload, created_at)
            VALUES (%s, %s, %s, NOW())
            ON CONFLICT (id) DO UPDATE SET
                payload = EXCLUDED.payload,
                created_at = NOW()
            WHERE mailbox_letters.user_id = EXCLUDED.user_id
            RETURNING payload
            """,
            (user_id, item["id"], item),
            commit=True,
        )
        if row is None:
            raise ResourceOwnershipConflict("resource id belongs to another owner")
        return deepcopy(row["payload"])

    def list_mailbox_letters(self, user_id: str) -> List[Dict[str, Any]]:
        return self._list_payloads("mailbox_letters", user_id)

    def mark_mailbox_letter_read(
        self,
        user_id: str,
        letter_id: str,
        read_at_iso: str,
    ) -> Optional[Dict[str, Any]]:
        row = self._fetchone(
            """
            SELECT payload FROM mailbox_letters
            WHERE user_id = %s AND id = %s
            """,
            (user_id, letter_id),
        )
        if row is None:
            return None
        item = deepcopy(row["payload"])
        item["status"] = "read"
        item["readAt"] = read_at_iso
        item["updatedAt"] = read_at_iso
        updated = self._fetchone(
            """
            UPDATE mailbox_letters
            SET payload = %s
            WHERE user_id = %s AND id = %s
            RETURNING payload
            """,
            (item, user_id, letter_id),
            commit=True,
        )
        return None if updated is None else deepcopy(updated["payload"])

    def archive_mailbox_letter(
        self,
        user_id: str,
        letter_id: str,
        archived_at_iso: str,
    ) -> Optional[Dict[str, Any]]:
        row = self._fetchone(
            """
            SELECT payload FROM mailbox_letters
            WHERE user_id = %s AND id = %s
            """,
            (user_id, letter_id),
        )
        if row is None:
            return None
        item = deepcopy(row["payload"])
        item["status"] = "archived"
        item["archivedAt"] = archived_at_iso
        item["updatedAt"] = archived_at_iso
        updated = self._fetchone(
            """
            UPDATE mailbox_letters
            SET payload = %s
            WHERE user_id = %s AND id = %s
            RETURNING payload
            """,
            (item, user_id, letter_id),
            commit=True,
        )
        return None if updated is None else deepcopy(updated["payload"])

    def add_echo_delayed_reply(self, user_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        item = self._with_identity(payload, "echo_delayed", user_id)
        row = self._fetchone(
            """
            INSERT INTO echo_delayed_replies (user_id, id, payload, created_at)
            VALUES (%s, %s, %s, NOW())
            ON CONFLICT (id) DO UPDATE SET
                payload = EXCLUDED.payload,
                created_at = NOW()
            WHERE echo_delayed_replies.user_id = EXCLUDED.user_id
            RETURNING payload
            """,
            (user_id, item["id"], item),
            commit=True,
        )
        if row is None:
            raise ResourceOwnershipConflict("resource id belongs to another owner")
        return deepcopy(row["payload"])

    def list_echo_delayed_replies(self, user_id: str) -> List[Dict[str, Any]]:
        return self._list_payloads("echo_delayed_replies", user_id)

    def get_echo_delayed_reply_answer_receipt(
        self,
        user_id: str,
        delayed_reply_id: str,
    ) -> Optional[Dict[str, Any]]:
        """Read one Owner-scoped V4 Answer alongside its source aggregate.

        The Inbox entry is deliberately not used as a source of truth because
        it contains only a redacted pointer. A missing Answer is preserved in
        the result so callers can distinguish "not ready" from a persistence
        reconciliation gap.
        """

        row = self._fetchone(
            """
            SELECT
                reply.payload AS reply_payload,
                reply.row_version AS reply_row_version,
                reply.authority_state AS reply_authority_state,
                reply.vault_id AS reply_vault_id,
                reply.owner_subject_id AS reply_owner_subject_id,
                answer.payload AS answer_payload
            FROM echo_delayed_replies AS reply
            LEFT JOIN echo_delayed_reply_answers AS answer
              ON answer.user_id = reply.user_id
             AND answer.owner_subject_id = reply.owner_subject_id
             AND answer.vault_id = reply.vault_id
             AND answer.delayed_reply_id = reply.id
            WHERE reply.user_id = %s
              AND reply.owner_subject_id = %s
              AND reply.id = %s
            """,
            (user_id, user_id, delayed_reply_id),
        )
        if row is None:
            return None
        reply = self._echo_delayed_reply_completion_payload(
            {
                "payload": row["reply_payload"],
                "row_version": row["reply_row_version"],
                "authority_state": row["reply_authority_state"],
                "vault_id": row["reply_vault_id"],
                "owner_subject_id": row["reply_owner_subject_id"],
            }
        )
        answer_payload = row.get("answer_payload")
        return {
            "reply": reply,
            "answer": None if answer_payload is None else deepcopy(answer_payload),
        }

    def get_echo_delayed_reply_for_completion(
        self,
        owner_subject_id: str,
        delayed_reply_id: str,
    ) -> Optional[Dict[str, Any]]:
        """Lock and return one V4 reply aggregate for its typed consumer."""

        row = self._fetchone(
            """
            SELECT payload, row_version, authority_state, vault_id, owner_subject_id
            FROM echo_delayed_replies
            WHERE owner_subject_id = %s AND id = %s
            FOR UPDATE
            """,
            (owner_subject_id, delayed_reply_id),
        )
        return None if row is None else self._echo_delayed_reply_completion_payload(row)

    def persist_echo_delayed_reply_answer(
        self,
        owner_subject_id: str,
        snapshot: EchoDelayedReplySnapshot,
        completion: EchoDelayedReplyCompletion,
        payload: Mapping[str, Any],
        completed_at_iso: str,
    ) -> Dict[str, Any]:
        """Insert the private Answer once; conflicts are immutable-meaning errors."""

        if completion.answer is None:
            raise ValueError("completed delayed reply requires an Answer")
        if owner_subject_id != snapshot.owner_subject_id:
            raise ResourceOwnershipConflict("delayed reply Answer belongs to another owner")
        item = deepcopy(dict(payload))
        required_matches = {
            "id": completion.answer_id,
            "answerId": completion.answer_id,
            "ownerSubjectId": snapshot.owner_subject_id,
            "vaultId": snapshot.vault_id,
            "delayedReplyId": snapshot.delayed_reply_id,
            "conversationId": snapshot.conversation_id,
            "requestId": snapshot.request_id,
            "contextHash": snapshot.context_hash,
            "contextVersion": snapshot.context_version,
            "policyVersion": snapshot.policy_version,
            "authorityEpoch": snapshot.authority_epoch,
            "replyGeneration": snapshot.reply_generation,
            "answerHash": completion.answer.answer_hash,
            "citationReceiptHash": completion.answer.citation_receipt_hash,
            "providerResultHash": completion.answer.provider_result_hash,
            "schemaVersion": ECHO_DELAYED_REPLY_SCHEMA_VERSION,
        }
        if any(item.get(field) != expected for field, expected in required_matches.items()):
            raise ValueError("delayed reply Answer payload does not match immutable completion")
        item["userId"] = owner_subject_id

        existing = self._fetchone(
            """
            SELECT payload FROM echo_delayed_reply_answers
            WHERE vault_id = %s AND delayed_reply_id = %s
            FOR UPDATE
            """,
            (snapshot.vault_id, snapshot.delayed_reply_id),
        )
        if existing is not None:
            stored = deepcopy(existing["payload"])
            if stored != item:
                raise ValueError("delayed reply Answer identity cannot be reused with new content")
            return stored

        row = self._fetchone(
            """
            INSERT INTO echo_delayed_reply_answers (
                id, user_id, owner_subject_id, vault_id, delayed_reply_id,
                conversation_id, request_id, reply_generation, context_hash,
                context_version, policy_version, authority_epoch, answer_hash,
                citation_receipt_hash, provider_result_hash, payload, completed_at
            ) VALUES (
                %s, %s, %s, %s, %s,
                %s, %s, %s, %s,
                %s, %s, %s, %s,
                %s, %s, %s, %s
            )
            ON CONFLICT DO NOTHING
            RETURNING payload
            """,
            (
                completion.answer_id,
                owner_subject_id,
                snapshot.owner_subject_id,
                snapshot.vault_id,
                snapshot.delayed_reply_id,
                snapshot.conversation_id,
                snapshot.request_id,
                snapshot.reply_generation,
                snapshot.context_hash,
                snapshot.context_version,
                snapshot.policy_version,
                snapshot.authority_epoch,
                completion.answer.answer_hash,
                completion.answer.citation_receipt_hash,
                completion.answer.provider_result_hash,
                item,
                completed_at_iso,
            ),
        )
        if row is not None:
            return deepcopy(row["payload"])

        replay = self._fetchone(
            """
            SELECT payload FROM echo_delayed_reply_answers
            WHERE vault_id = %s AND delayed_reply_id = %s
            FOR UPDATE
            """,
            (snapshot.vault_id, snapshot.delayed_reply_id),
        )
        if replay is None:
            raise RuntimeError("delayed reply Answer insert conflict did not produce a row")
        stored = deepcopy(replay["payload"])
        if stored != item:
            raise ValueError("delayed reply Answer identity cannot be reused with new content")
        return stored

    def update_echo_delayed_reply_completion(
        self,
        owner_subject_id: str,
        delayed_reply_id: str,
        snapshot: EchoDelayedReplySnapshot,
        completion: EchoDelayedReplyCompletion,
        expected_row_version: int,
        completed_at_iso: str,
    ) -> Optional[Dict[str, Any]]:
        """CAS the scheduling aggregate only after its terminal evidence exists."""

        row = self._fetchone(
            """
            SELECT payload, row_version, authority_state, vault_id, owner_subject_id
            FROM echo_delayed_replies
            WHERE owner_subject_id = %s AND id = %s
            FOR UPDATE
            """,
            (owner_subject_id, delayed_reply_id),
        )
        if row is None:
            return None
        current = self._echo_delayed_reply_completion_payload(row)
        if (
            current.get("vaultId") != snapshot.vault_id
            or int(current.get("rowVersion") or 0) != expected_row_version
            or current.get("authorityState") != "active"
        ):
            return None
        item = deepcopy(current)
        item["deliveryState"] = completion.outcome
        item["completedAt"] = completed_at_iso
        item["completionSummary"] = dict(completion.value_free_summary())
        item["responseAnswerId"] = completion.answer_id if completion.answer is not None else None
        item["rowVersion"] = expected_row_version + 1
        item["deliveryProtocolVersion"] = ECHO_DELAYED_REPLY_SCHEMA_VERSION
        updated = self._fetchone(
            """
            UPDATE echo_delayed_replies
            SET payload = %s
            WHERE owner_subject_id = %s
                AND vault_id = %s
                AND id = %s
                AND row_version = %s
                AND authority_state = 'active'
                AND payload->>'deliveryState' IN ('scheduled', 'ready', 'generating')
            RETURNING payload, row_version, authority_state, vault_id, owner_subject_id
            """,
            (item, owner_subject_id, snapshot.vault_id, delayed_reply_id, expected_row_version),
        )
        return None if updated is None else self._echo_delayed_reply_completion_payload(updated)

    @staticmethod
    def _echo_delayed_reply_completion_payload(row: Mapping[str, Any]) -> Dict[str, Any]:
        item = deepcopy(row["payload"])
        item["ownerSubjectId"] = str(row["owner_subject_id"])
        item["vaultId"] = str(row["vault_id"])
        item["rowVersion"] = int(row["row_version"])
        item["authorityState"] = str(row["authority_state"])
        return item

    def mark_due_echo_delayed_replies_for_dispatch(
        self,
        cutoff_iso: str,
        dispatched_at_iso: str,
        limit: int = 25,
    ) -> List[Dict[str, Any]]:
        bounded_limit = max(1, min(limit, 100))
        rows = self._fetchall(
            """
            SELECT user_id, id, payload FROM echo_delayed_replies
            WHERE payload->>'deliveryState' = 'scheduled'
                -- V4 replies are consumed only by the hidden Answer/Inbox
                -- receipt-first path. The legacy dispatcher must not race it.
                AND COALESCE(
                    payload->>'deliveryProtocolVersion',
                    payload->'metadata'->>'deliveryProtocolVersion'
                ) IS DISTINCT FROM %s
                AND payload->>'deliverAt' <= %s
            ORDER BY payload->>'deliverAt' ASC
            LIMIT %s
            """,
            (ECHO_DELAYED_REPLY_SCHEMA_VERSION, cutoff_iso, bounded_limit),
        )

        dispatched: List[Dict[str, Any]] = []
        for row in rows:
            item = deepcopy(row["payload"])
            item["deliveryState"] = "readyForProvider"
            item["pushProviderState"] = "queued"
            item["dispatchAttemptedAt"] = dispatched_at_iso
            item["providerDeliveryAttempted"] = False
            updated = self._fetchone(
                """
                UPDATE echo_delayed_replies
                SET payload = %s
                WHERE user_id = %s AND id = %s
                RETURNING payload
                """,
                (item, row["user_id"], row["id"]),
                commit=True,
            )
            if updated is not None:
                dispatched.append(deepcopy(updated["payload"]))
        return dispatched

    def save_push_device_token(self, user_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        item = deepcopy(payload)
        item["userId"] = user_id
        item.setdefault("id", item.get("deviceTokenId") or f"push_token_{uuid.uuid4().hex}")
        item.setdefault("deviceTokenId", item["id"])
        item["updatedAt"] = self._now()
        row = self._fetchone(
            """
            INSERT INTO push_device_tokens (user_id, id, payload, updated_at)
            VALUES (%s, %s, %s, NOW())
            ON CONFLICT (id) DO UPDATE SET
                payload = EXCLUDED.payload,
                updated_at = NOW()
            WHERE push_device_tokens.user_id = EXCLUDED.user_id
            RETURNING payload
            """,
            (user_id, item["id"], item),
            commit=True,
        )
        if row is None:
            raise ResourceOwnershipConflict("resource id belongs to another owner")
        return deepcopy(row["payload"])

    def list_push_device_tokens(self, user_id: str) -> List[Dict[str, Any]]:
        rows = self._fetchall(
            """
            SELECT payload FROM push_device_tokens
            WHERE user_id = %s
            ORDER BY updated_at DESC
            """,
            (user_id,),
        )
        return [deepcopy(row["payload"]) for row in rows]

    def save_voice_profile(self, user_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        item = deepcopy(payload)
        item["userId"] = user_id
        item.setdefault("id", item.get("voiceProfileId") or f"voice_profile_{uuid.uuid4().hex}")
        item.setdefault("voiceProfileId", item["id"])
        item["updatedAt"] = self._now()
        row = self._fetchone(
            """
            INSERT INTO voice_profiles (user_id, id, payload, updated_at)
            VALUES (%s, %s, %s, NOW())
            ON CONFLICT (id) DO UPDATE SET
                payload = EXCLUDED.payload,
                updated_at = NOW()
            WHERE voice_profiles.user_id = EXCLUDED.user_id
            RETURNING payload
            """,
            (user_id, item["voiceProfileId"], item),
            commit=True,
        )
        if row is None:
            raise ValueError("voiceProfileId is already owned by another user")
        return deepcopy(row["payload"])

    def get_voice_profile_creation_quota(self, user_id: str) -> Dict[str, Any]:
        row = self._fetchone(
            """
            SELECT creation_count
            FROM voice_profile_creation_quotas
            WHERE subject_id = %s
            """,
            (user_id,),
        )
        count = int(row["creation_count"]) if row is not None else 0
        return voice_profile_creation_quota_payload(
            subject_id=user_id,
            creation_count=count,
        )

    def get_voice_profile_creation_command(
        self,
        user_id: str,
        command_id: str,
    ) -> Optional[Dict[str, Any]]:
        row = self._fetchone(
            """
            SELECT command_id, voice_profile_id, creation_ordinal, accepted_at
            FROM voice_profile_creation_commands
            WHERE subject_id = %s AND command_id = %s
            """,
            (user_id, command_id),
        )
        if row is None:
            return None
        quota = self.get_voice_profile_creation_quota(user_id)
        return voice_profile_creation_reservation_payload(
            subject_id=user_id,
            command_id=str(row["command_id"]),
            voice_profile_id=str(row["voice_profile_id"]),
            creation_ordinal=int(row["creation_ordinal"]),
            creation_count=int(quota["creationCount"]),
            accepted_at=self._iso_value(row["accepted_at"]),
            idempotent=True,
        )

    def reserve_voice_profile_creation(
        self,
        user_id: str,
        *,
        command_id: str,
        voice_profile_id: str,
    ) -> Dict[str, Any]:
        with self.request_unit_of_work(
            correlation_id=f"voice-profile-create-{uuid.uuid4().hex}",
            command_id=command_id,
        ):
            self._fetchone(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0)) AS acquired",
                (f"voice-profile-creation:{user_id}",),
            )
            existing = self._fetchone(
                """
                SELECT command_id, voice_profile_id, creation_ordinal, accepted_at
                FROM voice_profile_creation_commands
                WHERE subject_id = %s AND command_id = %s
                FOR UPDATE
                """,
                (user_id, command_id),
            )
            self._fetchone(
                """
                INSERT INTO voice_profile_creation_quotas (
                    subject_id, creation_count, updated_at
                )
                SELECT %s, COUNT(*), NOW()
                FROM voice_profiles
                WHERE user_id = %s
                ON CONFLICT (subject_id) DO NOTHING
                RETURNING creation_count
                """,
                (user_id, user_id),
            )
            quota_row = self._fetchone(
                """
                SELECT creation_count
                FROM voice_profile_creation_quotas
                WHERE subject_id = %s
                FOR UPDATE
                """,
                (user_id,),
            )
            creation_count = int((quota_row or {}).get("creation_count") or 0)
            if existing is not None:
                if str(existing["voice_profile_id"]) != voice_profile_id:
                    raise VoiceProfileCreationCommandConflict(
                        "voice profile creation command targets another profile"
                    )
                return voice_profile_creation_reservation_payload(
                    subject_id=user_id,
                    command_id=command_id,
                    voice_profile_id=voice_profile_id,
                    creation_ordinal=int(existing["creation_ordinal"]),
                    creation_count=creation_count,
                    accepted_at=self._iso_value(existing["accepted_at"]),
                    idempotent=True,
                )
            profile_receipt = self._fetchone(
                """
                SELECT command_id
                FROM voice_profile_creation_commands
                WHERE subject_id = %s AND voice_profile_id = %s
                """,
                (user_id, voice_profile_id),
            )
            if profile_receipt is not None:
                raise VoiceProfileCreationCommandConflict(
                    "voice profile already has a creation receipt"
                )
            if creation_count >= VOICE_PROFILE_CREATION_LIMIT:
                raise VoiceProfileCreationLimitReached(
                    voice_profile_creation_quota_payload(
                        subject_id=user_id,
                        creation_count=creation_count,
                    )
                )
            creation_ordinal = creation_count + 1
            accepted_at = self._now()
            receipt_id = voice_profile_creation_receipt_id(user_id, command_id)
            self._fetchone(
                """
                UPDATE voice_profile_creation_quotas
                SET creation_count = %s, updated_at = NOW()
                WHERE subject_id = %s
                RETURNING creation_count
                """,
                (creation_ordinal, user_id),
            )
            self._fetchone(
                """
                INSERT INTO voice_profile_creation_commands (
                    subject_id, command_id, voice_profile_id, receipt_id,
                    creation_ordinal, accepted_at
                )
                VALUES (%s, %s, %s, %s, %s, %s)
                RETURNING command_id
                """,
                (
                    user_id,
                    command_id,
                    voice_profile_id,
                    receipt_id,
                    creation_ordinal,
                    accepted_at,
                ),
            )
            return voice_profile_creation_reservation_payload(
                subject_id=user_id,
                command_id=command_id,
                voice_profile_id=voice_profile_id,
                creation_ordinal=creation_ordinal,
                creation_count=creation_ordinal,
                accepted_at=accepted_at,
                idempotent=False,
            )

    def save_voice_profile_if_version(
        self,
        user_id: str,
        payload: Dict[str, Any],
        *,
        expected_profile_version: int,
    ) -> Optional[Dict[str, Any]]:
        item = deepcopy(payload)
        item["userId"] = user_id
        item.setdefault("id", item.get("voiceProfileId"))
        item.setdefault("voiceProfileId", item["id"])
        item["updatedAt"] = self._now()
        row = self._fetchone(
            """
            UPDATE voice_profiles
            SET payload = %s,
                updated_at = NOW()
            WHERE user_id = %s
              AND id = %s
              AND CASE
                    WHEN COALESCE(payload->>'profileVersion', '') ~ '^[0-9]+$'
                    THEN (payload->>'profileVersion')::integer
                    ELSE 0
                  END = %s
            RETURNING payload
            """,
            (item, user_id, item["voiceProfileId"], expected_profile_version),
            commit=True,
        )
        return None if row is None else deepcopy(row["payload"])

    def list_voice_profiles(self, user_id: str) -> List[Dict[str, Any]]:
        rows = self._fetchall(
            """
            SELECT payload FROM voice_profiles
            WHERE user_id = %s
            ORDER BY updated_at DESC
            """,
            (user_id,),
        )
        return [deepcopy(row["payload"]) for row in rows]

    def get_voice_profile(self, user_id: str, voice_profile_id: str) -> Optional[Dict[str, Any]]:
        row = self._fetchone(
            """
            SELECT payload FROM voice_profiles
            WHERE user_id = %s AND id = %s
            """,
            (user_id, voice_profile_id),
        )
        return None if row is None else deepcopy(row["payload"])

    def find_voice_profile_by_deletion_operation(
        self,
        operation_id: str,
    ) -> Optional[Dict[str, Any]]:
        """Resolve a queued deletion job to its local profile tombstone.

        ``operation_id`` is an opaque async-effect identifier, never a user
        supplied profile selector.  The result remains inside the worker's
        request Unit of Work and is not exposed by an API route.
        """

        normalized_operation_id = str(operation_id or "").strip()
        if not normalized_operation_id:
            return None
        row = self._fetchone(
            """
            SELECT payload FROM voice_profiles
            WHERE payload->'providerEffectReceipt'->>'operationId' = %s
            ORDER BY updated_at DESC
            LIMIT 1
            """,
            (normalized_operation_id,),
        )
        return None if row is None else deepcopy(row["payload"])

    def allocate_voice_clone_slot(
        self,
        provider_speaker_ids: List[str],
        *,
        user_id: str,
        voice_profile_id: str,
        persona_scope: str,
        digital_human_id: str,
    ) -> Optional[Dict[str, Any]]:
        configured_ids = [speaker_id.strip() for speaker_id in provider_speaker_ids if speaker_id.strip()]
        if not configured_ids:
            return None

        existing = self.get_voice_clone_slot(voice_profile_id)
        if existing is not None and existing.get("userId") != user_id:
            return None

        for provider_speaker_id in configured_ids:
            self._fetchone(
                """
                INSERT INTO voice_clone_slots (provider_speaker_id, status, configured, updated_at)
                VALUES (%s, 'available', TRUE, NOW())
                ON CONFLICT (provider_speaker_id) DO UPDATE SET
                    configured = TRUE,
                    updated_at = NOW()
                RETURNING provider_speaker_id, voice_profile_id, user_id, persona_scope,
                    digital_human_id, status, training_attempts, configured, assigned_at, updated_at
                """,
                (provider_speaker_id,),
                commit=True,
            )

        try:
            row = self._fetchone(
                """
            WITH candidate AS (
                SELECT provider_speaker_id
                FROM voice_clone_slots
                WHERE provider_speaker_id = ANY(%s)
                    AND configured = TRUE
                    AND (
                        (voice_profile_id = %s AND user_id = %s AND status NOT IN ('retired', 'deleted'))
                        OR (voice_profile_id IS NULL AND status = 'available')
                    )
                ORDER BY CASE WHEN voice_profile_id = %s THEN 0 ELSE 1 END,
                    provider_speaker_id
                FOR UPDATE SKIP LOCKED
                LIMIT 1
            )
            UPDATE voice_clone_slots AS slots
            SET voice_profile_id = %s,
                user_id = %s,
                persona_scope = %s,
                digital_human_id = %s,
                status = CASE
                    WHEN slots.voice_profile_id = %s THEN slots.status
                    ELSE 'assigned'
                END,
                assigned_at = COALESCE(slots.assigned_at, NOW()),
                updated_at = NOW()
            FROM candidate
            WHERE slots.provider_speaker_id = candidate.provider_speaker_id
            RETURNING slots.provider_speaker_id, slots.voice_profile_id, slots.user_id,
                slots.persona_scope, slots.digital_human_id, slots.status,
                slots.training_attempts, slots.configured, slots.assigned_at, slots.updated_at
            """,
                (
                    configured_ids,
                    voice_profile_id,
                    user_id,
                    voice_profile_id,
                    voice_profile_id,
                    user_id,
                    persona_scope,
                    digital_human_id,
                    voice_profile_id,
                ),
                commit=True,
            )
        except Exception:
            existing = self.get_voice_clone_slot(voice_profile_id)
            if existing is not None and existing.get("userId") == user_id:
                return existing
            if existing is not None:
                return None
            raise
        return None if row is None else self._voice_clone_slot_payload(row)

    def get_voice_clone_slot(self, voice_profile_id: str) -> Optional[Dict[str, Any]]:
        row = self._fetchone(
            """
            SELECT provider_speaker_id, voice_profile_id, user_id, persona_scope,
                digital_human_id, status, training_attempts, configured, assigned_at, updated_at
            FROM voice_clone_slots
            WHERE voice_profile_id = %s
            """,
            (voice_profile_id,),
        )
        return None if row is None else self._voice_clone_slot_payload(row)

    def list_voice_clone_slots(self) -> List[Dict[str, Any]]:
        rows = self._fetchall(
            """
            SELECT provider_speaker_id, voice_profile_id, user_id, persona_scope,
                digital_human_id, status, training_attempts, configured, assigned_at, updated_at
            FROM voice_clone_slots
            ORDER BY provider_speaker_id ASC
            """
        )
        return [self._voice_clone_slot_payload(row) for row in rows]

    def update_voice_clone_slot(
        self,
        voice_profile_id: str,
        *,
        status: str,
        increment_training_attempts: bool = False,
    ) -> Optional[Dict[str, Any]]:
        row = self._fetchone(
            """
            UPDATE voice_clone_slots
            SET status = %s,
                training_attempts = training_attempts + %s,
                updated_at = NOW()
            WHERE voice_profile_id = %s
            RETURNING provider_speaker_id, voice_profile_id, user_id, persona_scope,
                digital_human_id, status, training_attempts, configured, assigned_at, updated_at
            """,
            (status, 1 if increment_training_attempts else 0, voice_profile_id),
            commit=True,
        )
        return None if row is None else self._voice_clone_slot_payload(row)

    def add_family_member(self, user_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        item = self._with_identity(payload, "family", user_id)
        item["ownerUserId"] = user_id
        item.setdefault("invitationCode", "")
        item.setdefault("invitationURL", "")
        return self._insert_payload("family_members", user_id, item)

    def get_family_invitation(self, code: str) -> Optional[Dict[str, Any]]:
        row = self._fetchone("SELECT payload FROM family_members WHERE payload->>'invitationCode' = %s LIMIT 1", (code,))
        return deepcopy(row["payload"]) if row else None

    def register_invited_username(self, *, code: str, reference: Dict[str, Any], subject_id: str,
                                  binding_id: str, credential: Dict[str, Any], nickname: str,
                                  now_iso: str) -> bool:
        from app.services.username_registration import invitation_is_available
        with self.request_unit_of_work(correlation_id="username-register-" + uuid.uuid4().hex,
                                       command_id="invitedUsernameRegistration"):
            self._fetchone("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0)) AS locked",
                ("username-register:" + reference["targetHash"],))
            row = self._fetchone("SELECT user_id, id, payload FROM family_members WHERE payload->>'invitationCode' = %s FOR UPDATE", (code,))
            item = deepcopy(row["payload"]) if row else None
            if not invitation_is_available(item, now_iso):
                return False
            existing = self.get_identity_binding_by_target(identity_type="username",
                target_hash_key_version=reference["targetHashKeyVersion"], target_hash=reference["targetHash"])
            if existing:
                return False
            self._fetchone("INSERT INTO subjects (id, status) VALUES (%s, 'active') RETURNING id", (subject_id,), commit=True)
            self._fetchone("""INSERT INTO identity_bindings (id, subject_id, identity_type,
                target_hash_key_version, target_hash, provider_mode, status, verified_at)
                VALUES (%s, %s, 'username', %s, %s, 'invitedUsernamePassword', 'active', %s) RETURNING id""",
                (binding_id, subject_id, reference["targetHashKeyVersion"], reference["targetHash"], now_iso), commit=True)
            self.save_password_credential(subject_id, credential)
            self.save_profile(subject_id, {"userId": subject_id, "nickname": nickname})
            item["registrationSubjectId"] = subject_id
            item["registeredAt"] = now_iso
            self._fetchone("UPDATE family_members SET payload=%s WHERE user_id=%s AND id=%s RETURNING id",
                (item, row["user_id"], row["id"]), commit=True)
            return True

    def list_family_members(self, user_id: str) -> List[Dict[str, Any]]:
        return self._list_payloads("family_members", user_id)

    @contextmanager
    def delegated_access_relationship_scope(
        self,
        *,
        owner_subject_id: str,
        relationship_id: str,
    ):
        lock_key = f"delegated-access:{owner_subject_id}:{relationship_id}"
        with self.request_unit_of_work(
            correlation_id=f"delegated-access-{uuid.uuid4().hex}",
            command_id="delegatedAccessRelationshipScope",
        ):
            self._fetchone(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0)) AS acquired",
                (lock_key,),
            )
            yield

    def upsert_family_relationship(self, relationship: Dict[str, Any]) -> Dict[str, Any]:
        row = self._fetchone(
            """
            INSERT INTO family_relationships (
                id, vault_id, owner_subject_id, family_member_id,
                member_subject_id, status, relationship_epoch, grant_epoch,
                created_at, updated_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, 1, 0, NOW(), NOW())
            ON CONFLICT (vault_id, family_member_id) DO UPDATE SET
                member_subject_id = CASE
                    WHEN EXCLUDED.status = 'accepted'
                     AND (
                        family_relationships.status = 'pending'
                        OR family_relationships.member_subject_id LIKE 'legacy-unverified:%%'
                     )
                    THEN EXCLUDED.member_subject_id
                    ELSE family_relationships.member_subject_id
                END,
                status = CASE
                    WHEN family_relationships.status IN ('paused', 'revoked')
                     AND EXCLUDED.status = 'accepted'
                    THEN family_relationships.status
                    WHEN family_relationships.status = 'accepted'
                     AND EXCLUDED.status = 'pending'
                    THEN family_relationships.status
                    ELSE EXCLUDED.status
                END,
                relationship_epoch = family_relationships.relationship_epoch + CASE
                    WHEN family_relationships.status IS DISTINCT FROM CASE
                        WHEN family_relationships.status IN ('paused', 'revoked')
                         AND EXCLUDED.status = 'accepted'
                        THEN family_relationships.status
                        WHEN family_relationships.status = 'accepted'
                         AND EXCLUDED.status = 'pending'
                        THEN family_relationships.status
                        ELSE EXCLUDED.status
                    END
                    OR family_relationships.member_subject_id IS DISTINCT FROM CASE
                        WHEN EXCLUDED.status = 'accepted'
                         AND (
                            family_relationships.status = 'pending'
                            OR family_relationships.member_subject_id LIKE 'legacy-unverified:%%'
                         )
                        THEN EXCLUDED.member_subject_id
                        ELSE family_relationships.member_subject_id
                    END
                    THEN 1 ELSE 0
                END,
                updated_at = NOW()
            RETURNING id, vault_id, owner_subject_id, family_member_id,
                member_subject_id, status, relationship_epoch, grant_epoch,
                created_at, updated_at
            """,
            (
                relationship["id"],
                relationship.get("vaultId") or relationship["ownerSubjectId"],
                relationship["ownerSubjectId"],
                relationship["familyMemberId"],
                relationship["memberSubjectId"],
                relationship["status"],
            ),
            commit=True,
        )
        if row is None:
            raise ValueError("family relationship upsert failed")
        return self._family_relationship_payload(row)

    def get_family_relationship(
        self,
        owner_subject_id: str,
        relationship_id: str,
    ) -> Optional[Dict[str, Any]]:
        row = self._fetchone(
            """
            SELECT id, vault_id, owner_subject_id, family_member_id,
                member_subject_id, status, relationship_epoch, grant_epoch,
                created_at, updated_at
            FROM family_relationships
            WHERE vault_id = %s AND id = %s
            """,
            (owner_subject_id, relationship_id),
        )
        return None if row is None else self._family_relationship_payload(row)

    def get_family_relationship_for_participant(
        self,
        relationship_id: str,
        participant_subject_id: str,
    ) -> Optional[Dict[str, Any]]:
        row = self._fetchone(
            """
            SELECT id, vault_id, owner_subject_id, family_member_id,
                member_subject_id, status, relationship_epoch, grant_epoch,
                created_at, updated_at
            FROM family_relationships
            WHERE id = %s
              AND %s IN (owner_subject_id, member_subject_id)
            """,
            (relationship_id, participant_subject_id),
        )
        return None if row is None else self._family_relationship_payload(row)

    def get_family_relationship_by_member(
        self,
        owner_subject_id: str,
        family_member_id: str,
    ) -> Optional[Dict[str, Any]]:
        row = self._fetchone(
            """
            SELECT id, vault_id, owner_subject_id, family_member_id,
                member_subject_id, status, relationship_epoch, grant_epoch,
                created_at, updated_at
            FROM family_relationships
            WHERE vault_id = %s AND family_member_id = %s
            """,
            (owner_subject_id, family_member_id),
        )
        return None if row is None else self._family_relationship_payload(row)

    def list_family_relationships(self, owner_subject_id: str) -> List[Dict[str, Any]]:
        rows = self._fetchall(
            """
            SELECT id, vault_id, owner_subject_id, family_member_id,
                member_subject_id, status, relationship_epoch, grant_epoch,
                created_at, updated_at
            FROM family_relationships
            WHERE vault_id = %s
            ORDER BY created_at ASC, id ASC
            """,
            (owner_subject_id,),
        )
        return [self._family_relationship_payload(row) for row in rows]

    def list_family_relationships_for_participant(
        self,
        participant_subject_id: str,
    ) -> List[Dict[str, Any]]:
        rows = self._fetchall(
            """
            SELECT id, vault_id, owner_subject_id, family_member_id,
                member_subject_id, status, relationship_epoch, grant_epoch,
                created_at, updated_at
            FROM family_relationships
            WHERE %s IN (owner_subject_id, member_subject_id)
            ORDER BY created_at ASC, id ASC
            """,
            (participant_subject_id,),
        )
        return [self._family_relationship_payload(row) for row in rows]

    def terminate_family_relationship(
        self,
        *,
        relationship_id: str,
        actor_subject_id: str,
        expected_epoch: int,
        command_id_hash: str,
        payload_hash: str,
        receipt_id: str,
        terminated_at_iso: str,
    ) -> Dict[str, Any]:
        existing = self._fetchone(
            """
            SELECT payload_hash, receipt
            FROM family_relationship_termination_receipts
            WHERE relationship_id = %s AND command_id_hash = %s
            FOR UPDATE
            """,
            (relationship_id, command_id_hash),
        )
        if existing is not None:
            if str(existing.get("payload_hash") or "") != payload_hash:
                return {"errorCode": "relationshipTerminationCommandConflict"}
            replay = dict(existing.get("receipt") or {})
            replay["deduplicated"] = True
            return replay
        row = self._fetchone(
            """
            SELECT id, vault_id, owner_subject_id, family_member_id,
                member_subject_id, status, relationship_epoch, grant_epoch,
                created_at, updated_at
            FROM family_relationships
            WHERE id = %s
              AND %s IN (owner_subject_id, member_subject_id)
            FOR UPDATE
            """,
            (relationship_id, actor_subject_id),
        )
        if row is None:
            return {"errorCode": "relationshipParticipantRequired"}
        owner_subject_id = str(row.get("owner_subject_id") or "")
        member_subject_id = str(row.get("member_subject_id") or "")
        actor_role = "owner" if actor_subject_id == owner_subject_id else "member"
        current_epoch = int(row.get("relationship_epoch") or 1)
        already_terminated = str(row.get("status") or "") == "revoked"
        if not already_terminated and current_epoch != expected_epoch:
            return {"errorCode": "relationshipEpochMismatch"}

        revoked_access_grant_count = 0
        revoked_contribution_grant_count = 0
        withdrawn_pending_count = 0
        retained_accepted_source_count = int(
            (
                self._fetchone(
                    """
                    SELECT COUNT(DISTINCT source_id)::BIGINT AS source_count
                    FROM owner_truth.family_contribution_submissions
                    WHERE relationship_id = %s
                      AND status = 'accepted'
                      AND source_id IS NOT NULL
                    """,
                    (relationship_id,),
                )
                or {}
            ).get("source_count")
            or 0
        )
        if not already_terminated:
            updated_relationship = self._fetchone(
                """
                UPDATE family_relationships
                SET status = 'revoked',
                    relationship_epoch = relationship_epoch + 1,
                    grant_epoch = grant_epoch + 1,
                    updated_at = %s
                WHERE id = %s AND relationship_epoch = %s AND status <> 'revoked'
                RETURNING id, vault_id, owner_subject_id, family_member_id,
                    member_subject_id, status, relationship_epoch, grant_epoch,
                    created_at, updated_at
                """,
                (terminated_at_iso, relationship_id, expected_epoch),
            )
            if updated_relationship is None:
                return {"errorCode": "relationshipEpochMismatch"}
            row = updated_relationship
            self._fetchone(
                """
                UPDATE family_members
                SET payload = payload || %s
                WHERE user_id = %s AND id = %s
                RETURNING id
                """,
                (
                    {
                        "accessStatus": "revoked",
                        "invitationStatus": "revoked",
                        "isOnline": False,
                        "revokedAt": terminated_at_iso,
                        "lastUpdated": "家庭关系已解除",
                    },
                    owner_subject_id,
                    str(row.get("family_member_id") or ""),
                ),
            )
            revoked_access_grant_count = int(
                (
                    self._fetchone(
                        """
                        WITH revoked AS (
                            UPDATE access_grants
                            SET status = 'revoked', revoked_at = %s,
                                updated_at = %s, row_version = row_version + 1
                            WHERE relationship_id = %s AND status = 'active'
                            RETURNING id, relationship_id, row_version, revoked_at
                        ), events AS (
                            INSERT INTO grant_events (
                                id, grant_id, relationship_id, event_type,
                                actor_subject_id, grant_version, reason, occurred_at
                            )
                            SELECT 'grant_event_' || md5(random()::text || clock_timestamp()::text || id),
                                id, relationship_id, 'revoked', %s,
                                row_version, 'relationshipTerminated', revoked_at
                            FROM revoked
                            RETURNING grant_id
                        )
                        SELECT COUNT(*)::BIGINT AS revoked_count FROM revoked
                        """,
                        (
                            terminated_at_iso,
                            terminated_at_iso,
                            relationship_id,
                            actor_subject_id,
                        ),
                    )
                    or {}
                ).get("revoked_count")
                or 0
            )
            contribution_grants = self._fetchall(
                """
                SELECT id, vault_id
                FROM owner_truth.family_contribution_grants
                WHERE relationship_id = %s AND status = 'active'
                FOR UPDATE
                """,
                (relationship_id,),
            )
            for contribution_grant in contribution_grants:
                grant_id = str(contribution_grant.get("id") or "")
                revoke_command_hash = hashlib.sha256(
                    f"{command_id_hash}:{grant_id}".encode("utf-8")
                ).hexdigest()
                revoke_payload_hash = hashlib.sha256(
                    f"{payload_hash}:{grant_id}".encode("utf-8")
                ).hexdigest()
                updated = self._fetchone(
                    """
                    UPDATE owner_truth.family_contribution_grants
                    SET status = 'revoked', row_version = row_version + 1,
                        revoke_command_id_hash = %s, revoke_payload_hash = %s,
                        revoked_at = %s, revocation_reason = 'relationshipTerminated',
                        updated_at = %s
                    WHERE id = %s AND status = 'active'
                    RETURNING id
                    """,
                    (
                        revoke_command_hash,
                        revoke_payload_hash,
                        terminated_at_iso,
                        terminated_at_iso,
                        grant_id,
                    ),
                )
                if updated is not None:
                    revoked_contribution_grant_count += 1
            withdrawn = self._fetchall(
                """
                UPDATE owner_truth.family_contribution_submissions
                SET status = 'withdrawn', row_version = row_version + 1,
                    decision_reason = 'relationshipTerminated', updated_at = %s
                WHERE relationship_id = %s AND status = 'pendingReview'
                RETURNING id, vault_id, grant_id, owner_subject_id,
                    contributor_subject_id, source_object_id
                """,
                (terminated_at_iso, relationship_id),
            )
            withdrawn_pending_count = len(withdrawn)
            for submission in withdrawn:
                self._fetchone(
                    """
                    INSERT INTO owner_truth.family_contribution_disposal_queue (
                        submission_id, relationship_id, grant_id,
                        owner_subject_id, contributor_subject_id,
                        state, reason, enqueued_at
                    )
                    VALUES (%s, %s, %s, %s, %s, 'pending',
                        'relationshipTerminated', %s)
                    ON CONFLICT (submission_id) DO NOTHING
                    RETURNING submission_id
                    """,
                    (
                        submission.get("id"),
                        relationship_id,
                        submission.get("grant_id"),
                        submission.get("owner_subject_id"),
                        submission.get("contributor_subject_id"),
                        terminated_at_iso,
                    ),
                )
                source_object_id = submission.get("source_object_id")
                if source_object_id is not None:
                    self.owner_truth_media_source_object_repository().revoke_access_for_family_contribution(
                        vault_id=str(submission.get("vault_id") or owner_subject_id),
                        source_object_id=str(source_object_id),
                    )

        relationship_epoch = int(row.get("relationship_epoch") or current_epoch)
        receipt = {
            "receiptId": receipt_id,
            "schemaVersion": "family-relationship-termination-v1",
            "relationshipId": relationship_id,
            "ownerSubjectId": owner_subject_id,
            "memberSubjectId": member_subject_id,
            "actorSubjectId": actor_subject_id,
            "actorRole": actor_role,
            "outcome": "alreadyTerminated" if already_terminated else "terminated",
            "previousRelationshipEpoch": current_epoch,
            "relationshipEpoch": relationship_epoch,
            "revokedAccessGrantCount": revoked_access_grant_count,
            "revokedContributionGrantCount": revoked_contribution_grant_count,
            "withdrawnPendingContributionCount": withdrawn_pending_count,
            "retainedAcceptedSourceCount": retained_accepted_source_count,
            "acceptedSourceDisposition": "retainedWithProvenance",
            "publicationGrantDisposition": "preservedRequiresOwnerAction",
            "accountsDeleted": False,
            "terminatedAt": terminated_at_iso,
            "commandIdHash": command_id_hash,
            "payloadHash": payload_hash,
        }
        inserted = self._fetchone(
            """
            INSERT INTO family_relationship_termination_receipts (
                receipt_id, relationship_id, command_id_hash, payload_hash,
                actor_subject_id, actor_role, outcome, receipt, terminated_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (relationship_id, command_id_hash) DO NOTHING
            RETURNING receipt
            """,
            (
                receipt_id,
                relationship_id,
                command_id_hash,
                payload_hash,
                actor_subject_id,
                actor_role,
                receipt["outcome"],
                receipt,
                terminated_at_iso,
            ),
        )
        if inserted is None:
            return {"errorCode": "relationshipTerminationCommandConflict"}
        return dict(inserted.get("receipt") or receipt)

    def list_family_contribution_disposal_queue(
        self,
        *,
        relationship_id: str,
    ) -> List[Dict[str, Any]]:
        rows = self._fetchall(
            """
            SELECT submission_id, relationship_id, grant_id,
                owner_subject_id, contributor_subject_id,
                state, reason, enqueued_at, completed_at
            FROM owner_truth.family_contribution_disposal_queue
            WHERE relationship_id = %s
            ORDER BY enqueued_at, submission_id
            """,
            (relationship_id,),
        )
        return [
            {
                "submissionId": str(row.get("submission_id") or ""),
                "relationshipId": str(row.get("relationship_id") or ""),
                "grantId": str(row.get("grant_id") or ""),
                "ownerSubjectId": str(row.get("owner_subject_id") or ""),
                "contributorSubjectId": str(row.get("contributor_subject_id") or ""),
                "state": str(row.get("state") or ""),
                "reason": str(row.get("reason") or ""),
                "enqueuedAt": self._iso_value(row.get("enqueued_at")),
                "completedAt": self._iso_value(row.get("completed_at")),
            }
            for row in rows
        ]

    def update_family_relationship_status(
        self,
        owner_subject_id: str,
        relationship_id: str,
        *,
        status: str,
        expected_epoch: int,
    ) -> Optional[Dict[str, Any]]:
        row = self._fetchone(
            """
            UPDATE family_relationships
            SET status = %s,
                relationship_epoch = relationship_epoch + 1,
                updated_at = NOW()
            WHERE vault_id = %s AND id = %s AND relationship_epoch = %s
            RETURNING id, vault_id, owner_subject_id, family_member_id,
                member_subject_id, status, relationship_epoch, grant_epoch,
                created_at, updated_at
            """,
            (status, owner_subject_id, relationship_id, expected_epoch),
            commit=True,
        )
        return None if row is None else self._family_relationship_payload(row)

    def create_access_grant(self, grant: Dict[str, Any]) -> Dict[str, Any]:
        row = self._fetchone(
            """
            WITH inserted AS (
                INSERT INTO access_grants (
                    id, vault_id, grantor_subject_id, grantee_subject_id,
                    relationship_id, purpose, resource_type, resource_id,
                    operations, status, expires_at, revoked_at, row_version,
                    created_at, updated_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'active', %s, NULL, 1, %s, %s)
                RETURNING *
            ), event AS (
                INSERT INTO grant_events (
                    id, grant_id, relationship_id, event_type,
                    actor_subject_id, grant_version, reason, occurred_at
                )
                SELECT %s, id, relationship_id, 'granted', grantor_subject_id,
                    row_version, 'ownerGranted', created_at
                FROM inserted
            ), bumped AS (
                UPDATE family_relationships
                SET grant_epoch = grant_epoch + 1, updated_at = NOW()
                WHERE id = (SELECT relationship_id FROM inserted)
                RETURNING grant_epoch
            )
            SELECT inserted.*, bumped.grant_epoch
            FROM inserted CROSS JOIN bumped
            """,
            (
                grant["id"],
                grant.get("vaultId") or grant["grantorSubjectId"],
                grant["grantorSubjectId"],
                grant["granteeSubjectId"],
                grant["relationshipId"],
                grant["purpose"],
                grant["resourceType"],
                grant.get("resourceId"),
                Jsonb(grant.get("operations") or []),
                grant.get("expiresAt"),
                grant["createdAt"],
                grant["updatedAt"],
                f"grant_event_{uuid.uuid4().hex}",
            ),
            commit=True,
        )
        if row is None:
            raise ValueError("access grant creation failed")
        return self._access_grant_payload(row)

    def get_access_grant(self, grant_id: str) -> Optional[Dict[str, Any]]:
        row = self._fetchone(
            """
            SELECT id, vault_id, grantor_subject_id, grantee_subject_id,
                relationship_id, purpose, resource_type, resource_id,
                operations, status, expires_at, revoked_at, row_version,
                created_at, updated_at
            FROM access_grants
            WHERE id = %s
            """,
            (grant_id,),
        )
        return None if row is None else self._access_grant_payload(row)

    def list_access_grants(
        self,
        *,
        owner_subject_id: str,
        relationship_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        clauses = ["vault_id = %s"]
        params: List[Any] = [owner_subject_id]
        if relationship_id is not None:
            clauses.append("relationship_id = %s")
            params.append(relationship_id)
        rows = self._fetchall(
            f"""
            SELECT id, vault_id, grantor_subject_id, grantee_subject_id,
                relationship_id, purpose, resource_type, resource_id,
                operations, status, expires_at, revoked_at, row_version,
                created_at, updated_at
            FROM access_grants
            WHERE {' AND '.join(clauses)}
            ORDER BY created_at ASC, id ASC
            """,
            tuple(params),
        )
        return [self._access_grant_payload(row) for row in rows]

    def revoke_access_grant(
        self,
        owner_subject_id: str,
        grant_id: str,
        *,
        expected_version: int,
        revoked_at_iso: str,
        reason: str,
    ) -> Optional[Dict[str, Any]]:
        row = self._fetchone(
            """
            WITH revoked AS (
                UPDATE access_grants
                SET status = 'revoked', revoked_at = %s,
                    updated_at = %s, row_version = row_version + 1
                WHERE vault_id = %s AND id = %s
                  AND status = 'active' AND row_version = %s
                RETURNING *
            ), event AS (
                INSERT INTO grant_events (
                    id, grant_id, relationship_id, event_type,
                    actor_subject_id, grant_version, reason, occurred_at
                )
                SELECT %s, id, relationship_id, 'revoked', grantor_subject_id,
                    row_version, %s, revoked_at
                FROM revoked
            ), bumped AS (
                UPDATE family_relationships
                SET grant_epoch = grant_epoch + 1, updated_at = NOW()
                WHERE id = (SELECT relationship_id FROM revoked)
                RETURNING grant_epoch
            )
            SELECT revoked.*, bumped.grant_epoch
            FROM revoked CROSS JOIN bumped
            """,
            (
                revoked_at_iso,
                revoked_at_iso,
                owner_subject_id,
                grant_id,
                expected_version,
                f"grant_event_{uuid.uuid4().hex}",
                reason,
            ),
            commit=True,
        )
        return None if row is None else self._access_grant_payload(row)

    def revoke_all_access_grants_for_subject(
        self,
        subject_id: str,
        *,
        revoked_at_iso: str,
        reason: str,
    ) -> int:
        row = self._fetchone(
            """
            WITH revoked AS (
                UPDATE access_grants
                SET status = 'revoked', revoked_at = %s,
                    updated_at = %s, row_version = row_version + 1
                WHERE status = 'active'
                  AND (grantor_subject_id = %s OR grantee_subject_id = %s)
                RETURNING *
            ), events AS (
                INSERT INTO grant_events (
                    id, grant_id, relationship_id, event_type,
                    actor_subject_id, grant_version, reason, occurred_at
                )
                SELECT 'grant_event_' || md5(random()::text || clock_timestamp()::text || id),
                    id, relationship_id, 'revoked', %s,
                    row_version, %s, revoked_at
                FROM revoked
                RETURNING grant_id
            ), bumped AS (
                UPDATE family_relationships
                SET grant_epoch = grant_epoch + 1, updated_at = NOW()
                WHERE id IN (SELECT DISTINCT relationship_id FROM revoked)
                RETURNING id
            )
            SELECT COUNT(*)::BIGINT AS revoked_count FROM revoked
            """,
            (
                revoked_at_iso,
                revoked_at_iso,
                subject_id,
                subject_id,
                subject_id,
                reason,
            ),
            commit=True,
        )
        return int((row or {}).get("revoked_count") or 0)

    def revoke_all_access_grants_for_relationship(
        self,
        owner_subject_id: str,
        relationship_id: str,
        *,
        revoked_at_iso: str,
        reason: str,
    ) -> int:
        row = self._fetchone(
            """
            WITH revoked AS (
                UPDATE access_grants
                SET status = 'revoked', revoked_at = %s,
                    updated_at = %s, row_version = row_version + 1
                WHERE status = 'active'
                  AND grantor_subject_id = %s
                  AND relationship_id = %s
                RETURNING *
            ), events AS (
                INSERT INTO grant_events (
                    id, grant_id, relationship_id, event_type,
                    actor_subject_id, grant_version, reason, occurred_at
                )
                SELECT 'grant_event_' || md5(random()::text || clock_timestamp()::text || id),
                    id, relationship_id, 'revoked', %s,
                    row_version, %s, revoked_at
                FROM revoked
                RETURNING grant_id
            ), bumped AS (
                UPDATE family_relationships
                SET grant_epoch = grant_epoch + 1, updated_at = NOW()
                WHERE id = %s AND EXISTS (SELECT 1 FROM revoked)
                RETURNING id
            )
            SELECT COUNT(*)::BIGINT AS revoked_count FROM revoked
            """,
            (
                revoked_at_iso,
                revoked_at_iso,
                owner_subject_id,
                relationship_id,
                owner_subject_id,
                reason,
                relationship_id,
            ),
            commit=True,
        )
        return int((row or {}).get("revoked_count") or 0)

    def record_access_grant_receipt(
        self,
        grant: Dict[str, Any],
        *,
        actor_subject_id: str,
        operation: str,
    ) -> Dict[str, Any]:
        row = self._fetchone(
            """
            INSERT INTO grant_events (
                id, grant_id, relationship_id, event_type,
                actor_subject_id, grant_version, reason, occurred_at
            )
            SELECT %s, id, relationship_id, 'accessed', %s,
                row_version, %s, NOW()
            FROM access_grants
            WHERE id = %s AND status = 'active'
              AND (expires_at IS NULL OR expires_at > NOW())
            RETURNING id, grant_id, relationship_id, event_type,
                actor_subject_id, grant_version, reason, occurred_at
            """,
            (
                f"grant_event_{uuid.uuid4().hex}",
                actor_subject_id,
                f"authorized:{operation}",
                grant["id"],
            ),
            commit=True,
        )
        if row is None:
            raise ValueError("active access grant is required for receipt")
        return {
            "id": str(row["id"]),
            "grantId": str(row["grant_id"]),
            "relationshipId": str(row["relationship_id"]),
            "eventType": str(row["event_type"]),
            "actorSubjectId": str(row["actor_subject_id"]),
            "grantVersion": int(row["grant_version"]),
            "reason": str(row["reason"]),
            "occurredAt": self._iso_value(row.get("occurred_at")),
        }

    def list_grant_events(self, grant_id: str) -> List[Dict[str, Any]]:
        rows = self._fetchall(
            """
            SELECT id, grant_id, relationship_id, event_type,
                actor_subject_id, grant_version, reason, occurred_at
            FROM grant_events
            WHERE grant_id = %s
            ORDER BY occurred_at ASC, id ASC
            """,
            (grant_id,),
        )
        return [
            {
                "id": str(row["id"]),
                "grantId": str(row["grant_id"]),
                "relationshipId": str(row["relationship_id"]),
                "eventType": str(row["event_type"]),
                "actorSubjectId": str(row["actor_subject_id"]),
                "grantVersion": int(row["grant_version"]),
                "reason": str(row["reason"]),
                "occurredAt": self._iso_value(row.get("occurred_at")),
            }
            for row in rows
        ]

    def list_access_receipts(
        self,
        *,
        owner_subject_id: str,
        grant_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        clauses = ["g.grantor_subject_id = %s", "e.event_type = 'accessed'"]
        params: List[Any] = [owner_subject_id]
        if grant_id is not None:
            clauses.append("g.id = %s")
            params.append(grant_id)
        rows = self._fetchall(
            f"""
            SELECT e.id, e.grant_id, e.relationship_id, e.actor_subject_id,
                e.grant_version, e.reason, e.occurred_at,
                g.grantor_subject_id, g.purpose, g.resource_type, g.resource_id
            FROM grant_events e
            JOIN access_grants g ON g.id = e.grant_id
            WHERE {' AND '.join(clauses)}
            ORDER BY e.occurred_at ASC, e.id ASC
            """,
            tuple(params),
        )
        receipts: List[Dict[str, Any]] = []
        for row in rows:
            reason = str(row.get("reason") or "")
            operation = reason.split(":", 1)[1] if reason.startswith("authorized:") else ""
            receipts.append(
                {
                    "id": str(row["id"]),
                    "decision": "allow",
                    "grantId": str(row["grant_id"]),
                    "relationshipId": str(row["relationship_id"]),
                    "ownerSubjectId": str(row["grantor_subject_id"]),
                    "granteeSubjectId": str(row["actor_subject_id"]),
                    "purpose": str(row["purpose"]),
                    "operation": operation,
                    "resourceType": str(row["resource_type"]),
                    "resourceId": row.get("resource_id"),
                    "grantVersion": int(row["grant_version"]),
                    "occurredAt": self._iso_value(row.get("occurred_at")),
                }
            )
        return receipts

    def accept_family_member(self, user_id: str, member_id: str, phone: str, accepted_subject_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        with self.request_unit_of_work(correlation_id="family-accept-" + uuid.uuid4().hex, command_id="familyAccept"):
            row = self._fetchone(
                """
                SELECT payload FROM family_members
                WHERE user_id = %s AND id = %s FOR UPDATE
                """,
                (user_id, member_id),
            )
            if row is None:
                return None

            item = deepcopy(row["payload"])
            item["ownerUserId"] = item.get("ownerUserId") or item.get("userId")
            expected_phone = self._normalized_phone(str(item.get("phone") or ""))
            if expected_phone and self._normalized_phone(phone) != expected_phone:
                return None
            if item.get("accessStatus") == "revoked" or item.get("invitationStatus") == "revoked":
                return None
            if accepted_subject_id and item.get("acceptedUserId") not in (None, "", accepted_subject_id):
                return None
            if item.get("accessStatus") == "active" and item.get("invitationStatus") == "accepted":
                return deepcopy(item)

            if accepted_subject_id:
                item["acceptedUserId"] = accepted_subject_id
            item["accessStatus"] = "active"
            item["invitationStatus"] = "accepted"
            item["isOnline"] = True
            item["acceptedAt"] = self._now()
            item["lastUpdated"] = "刚刚接受邀请"

            updated = self._fetchone(
                """
                UPDATE family_members
                SET payload = %s
                WHERE user_id = %s AND id = %s
                RETURNING payload
                """,
                (item, user_id, member_id),
                commit=True,
            )
            return None if updated is None else deepcopy(updated["payload"])

    def accept_family_invitation_code(self, invitation_code: str, phone: str, accepted_subject_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        with self.request_unit_of_work(correlation_id="family-accept-" + uuid.uuid4().hex, command_id="familyAccept"):
            row = self._fetchone(
                """
                SELECT payload FROM family_members
                WHERE payload->>'invitationCode' = %s
                LIMIT 1 FOR UPDATE
                """,
                (invitation_code,),
            )
            if row is None:
                return None

            item = deepcopy(row["payload"])
            expected_phone = self._normalized_phone(str(item.get("phone") or ""))
            if expected_phone and self._normalized_phone(phone) != expected_phone:
                return None
            if item.get("accessStatus") == "revoked" or item.get("invitationStatus") == "revoked":
                return None
            if accepted_subject_id and item.get("acceptedUserId") not in (None, "", accepted_subject_id):
                return None
            if item.get("accessStatus") == "active" and item.get("invitationStatus") == "accepted":
                item["ownerUserId"] = item.get("ownerUserId") or item.get("userId")
                return deepcopy(item)

            if accepted_subject_id:
                item["acceptedUserId"] = accepted_subject_id
            item["accessStatus"] = "active"
            item["invitationStatus"] = "accepted"
            item["isOnline"] = True
            item["acceptedAt"] = self._now()
            item["lastUpdated"] = "刚刚接受邀请"

            updated = self._fetchone(
                """
                UPDATE family_members
                SET payload = %s
                WHERE user_id = %s AND id = %s
                RETURNING payload
                """,
                (item, item.get("userId"), item.get("id")),
                commit=True,
            )
            return None if updated is None else deepcopy(updated["payload"])

    def revoke_family_member(self, user_id: str, member_id: str) -> Optional[Dict[str, Any]]:
        row = self._fetchone(
            """
            SELECT payload FROM family_members
            WHERE user_id = %s AND id = %s
            """,
            (user_id, member_id),
        )
        if row is None:
            return None

        item = deepcopy(row["payload"])
        item["accessStatus"] = "revoked"
        item["invitationStatus"] = "revoked"
        item["isOnline"] = False
        item["revokedAt"] = self._now()
        item["lastUpdated"] = "访问已撤回"

        updated = self._fetchone(
            """
            UPDATE family_members
            SET payload = %s
            WHERE user_id = %s AND id = %s
            RETURNING payload
            """,
            (item, user_id, member_id),
            commit=True,
        )
        return None if updated is None else deepcopy(updated["payload"])

    def save_care_snapshot(
        self,
        user_id: str,
        snapshot: Dict[str, Any],
        viewer_family_member_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        item = {
            "id": f"care_{uuid.uuid4().hex}",
            "userId": user_id,
            "viewerFamilyMemberID": viewer_family_member_id,
            "snapshot": deepcopy(snapshot),
            "createdAt": self._now(),
        }
        row = self._fetchone(
            """
            INSERT INTO care_snapshots (user_id, id, viewer_family_member_id, payload, created_at)
            VALUES (%s, %s, %s, %s, NOW())
            RETURNING payload
            """,
            (user_id, item["id"], viewer_family_member_id, item),
            commit=True,
        )
        return deepcopy(row["payload"])

    def get_latest_care_snapshot(
        self,
        user_id: str,
        viewer_family_member_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        if viewer_family_member_id is None:
            row = self._fetchone(
                """
                SELECT payload FROM care_snapshots
                WHERE user_id = %s AND viewer_family_member_id IS NULL
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (user_id,),
            )
        else:
            row = self._fetchone(
                """
                SELECT payload FROM care_snapshots
                WHERE user_id = %s AND viewer_family_member_id = %s
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (user_id, viewer_family_member_id),
            )
        return None if row is None else deepcopy(row["payload"])

    def list_care_snapshots(
        self,
        user_id: str,
        viewer_family_member_id: Optional[str] = None,
        limit: int = 7,
    ) -> List[Dict[str, Any]]:
        bounded_limit = max(1, min(limit, 30))
        if viewer_family_member_id is None:
            rows = self._fetchall(
                """
                SELECT payload FROM care_snapshots
                WHERE user_id = %s AND viewer_family_member_id IS NULL
                ORDER BY created_at DESC
                LIMIT %s
                """,
                (user_id, bounded_limit),
            )
        else:
            rows = self._fetchall(
                """
                SELECT payload FROM care_snapshots
                WHERE user_id = %s AND viewer_family_member_id = %s
                ORDER BY created_at DESC
                LIMIT %s
                """,
                (user_id, viewer_family_member_id, bounded_limit),
            )
        return [deepcopy(row["payload"]) for row in rows]

    def _kb_operation_receipt_replay_cursor(
        self,
        cursor: Any,
        user_id: str,
        operation_id: str,
        *,
        operation_kind: str,
        payload_hash: str,
    ) -> Optional[Dict[str, Any]]:
        cursor.execute(
            """
            SELECT operation_kind, schema_version, payload_hash, result
            FROM kb_operation_receipts
            WHERE user_id = %s AND operation_id = %s
            """,
            (user_id, operation_id),
        )
        receipt = cursor.fetchone()
        if receipt is None:
            return None
        verify_knowledge_operation_receipt(
            {
                "operationKind": receipt["operation_kind"],
                "payloadHash": receipt["payload_hash"],
            },
            operation_kind=operation_kind,
            payload_hash=payload_hash,
        )
        receipt_result = receipt["result"]
        if is_compact_knowledge_operation_receipt_result(receipt_result):
            cursor.execute(
                """
                SELECT revision, graph, mutation, created_at
                FROM kb_changes
                WHERE user_id = %s AND operation_id = %s
                """,
                (user_id, operation_id),
            )
            existing = cursor.fetchone()
            snapshot = None
            if existing is None:
                cursor.execute(
                    """
                    SELECT graph, revision, updated_at
                    FROM kb_snapshots
                    WHERE user_id = %s
                    """,
                    (user_id,),
                )
                snapshot_row = cursor.fetchone()
                if snapshot_row is not None:
                    snapshot = {
                        "graph": deepcopy(snapshot_row.get("graph") or {}),
                        "revision": int(snapshot_row.get("revision") or 0),
                        "updatedAt": self._iso_value(snapshot_row.get("updated_at")),
                    }
            result = rebuild_compact_knowledge_operation_result(
                receipt_result,
                user_id=user_id,
                operation_id=operation_id,
                change=self._kb_change_replay_row(existing),
                snapshot=snapshot,
            )
        else:
            result = deepcopy(receipt_result)
        result["duplicate"] = True
        result["operationPayloadVerified"] = True
        return result

    def _insert_kb_operation_receipt_cursor(
        self,
        cursor: Any,
        user_id: str,
        operation_id: str,
        *,
        operation_kind: str,
        schema_version: int,
        payload_hash: str,
        result: Dict[str, Any],
        governance_summary: Optional[Dict[str, Any]] = None,
    ) -> None:
        compact_result = compact_knowledge_operation_receipt_result(
            result,
            operation_id=operation_id,
            operation_kind=operation_kind,
            governance_summary=governance_summary,
        )
        cursor.execute(
            """
            INSERT INTO kb_operation_receipts (
                user_id, operation_id, operation_kind, schema_version,
                payload_hash, result, created_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, NOW())
            """,
            self._adapt_params(
                (
                    user_id,
                    operation_id,
                    operation_kind,
                    schema_version,
                    payload_hash,
                    compact_result,
                )
            ),
        )

    def _kb_change_replay_row(self, row: Any) -> Optional[Dict[str, Any]]:
        if row is None:
            return None
        mutation = deepcopy(row.get("mutation"))
        return {
            "revision": int(row.get("revision") or 0),
            "graph": deepcopy(row.get("graph") or {}),
            "updatedAt": self._iso_value(row.get("created_at")),
            "mutationSchemaVersion": 2 if mutation is not None else 1,
            "mutation": mutation,
        }

    def _insert_payload(self, table: str, user_id: str, item: Dict[str, Any]) -> Dict[str, Any]:
        row = self._fetchone(
            f"""
            INSERT INTO {table} (user_id, id, payload, created_at)
            VALUES (%s, %s, %s, NOW())
            ON CONFLICT (id) DO UPDATE SET
                payload = EXCLUDED.payload,
                created_at = NOW()
            WHERE {table}.user_id = EXCLUDED.user_id
            RETURNING payload
            """,
            (user_id, item["id"], item),
            commit=True,
        )
        if row is None:
            raise ResourceOwnershipConflict("resource id belongs to another owner")
        return deepcopy(row["payload"])

    @classmethod
    def _family_relationship_payload(cls, row: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "id": str(row["id"]),
            "vaultId": str(row["vault_id"]),
            "ownerSubjectId": str(row["owner_subject_id"]),
            "familyMemberId": str(row["family_member_id"]),
            "memberSubjectId": str(row["member_subject_id"]),
            "status": str(row["status"]),
            "relationshipEpoch": int(row.get("relationship_epoch") or 1),
            "grantEpoch": int(row.get("grant_epoch") or 0),
            "createdAt": cls._iso_value(row.get("created_at")),
            "updatedAt": cls._iso_value(row.get("updated_at")),
        }

    @classmethod
    def _access_grant_payload(cls, row: Dict[str, Any]) -> Dict[str, Any]:
        operations = row.get("operations") or []
        if isinstance(operations, str):
            try:
                operations = json.loads(operations)
            except json.JSONDecodeError:
                operations = []
        return {
            "id": str(row["id"]),
            "vaultId": str(row["vault_id"]),
            "grantorSubjectId": str(row["grantor_subject_id"]),
            "granteeSubjectId": str(row["grantee_subject_id"]),
            "relationshipId": str(row["relationship_id"]),
            "purpose": str(row["purpose"]),
            "resourceType": str(row["resource_type"]),
            "resourceId": row.get("resource_id"),
            "operations": list(operations) if isinstance(operations, (list, tuple)) else [],
            "status": str(row["status"]),
            "expiresAt": cls._iso_value(row["expires_at"]) if row.get("expires_at") is not None else None,
            "revokedAt": cls._iso_value(row["revoked_at"]) if row.get("revoked_at") is not None else None,
            "rowVersion": int(row.get("row_version") or 1),
            "createdAt": cls._iso_value(row.get("created_at")),
            "updatedAt": cls._iso_value(row.get("updated_at")),
        }

    @classmethod
    def _owner_truth_family_contribution_grant_payload(
        cls,
        row: Dict[str, Any],
    ) -> Dict[str, Any]:
        return {
            "id": str(row["id"]),
            "vaultId": str(row["vault_id"]),
            "ownerSubjectId": str(row["owner_subject_id"]),
            "contributorSubjectId": str(row["contributor_subject_id"]),
            "relationshipId": str(row["relationship_id"]),
            "relationshipEpoch": int(row.get("relationship_epoch") or 0),
            "scope": str(row["scope"]),
            "status": str(row["status"]),
            "rowVersion": int(row.get("row_version") or 1),
            "createCommandIdHash": str(row["create_command_id_hash"]),
            "createPayloadHash": str(row["create_payload_hash"]),
            "admissionMode": str(row.get("admission_mode") or "qa"),
            "authorizationEvidence": dict(row.get("authorization_evidence") or {}),
            "revokeCommandIdHash": row.get("revoke_command_id_hash"),
            "revokePayloadHash": row.get("revoke_payload_hash"),
            "revokedAt": cls._iso_value(row.get("revoked_at")),
            "revocationReason": row.get("revocation_reason"),
            "createdAt": cls._iso_value(row.get("created_at")),
            "updatedAt": cls._iso_value(row.get("updated_at")),
        }

    @classmethod
    def _owner_truth_family_contribution_submission_payload(
        cls,
        row: Dict[str, Any],
    ) -> Dict[str, Any]:
        return {
            "id": str(row["id"]),
            "vaultId": str(row["vault_id"]),
            "grantId": str(row["grant_id"]),
            "ownerSubjectId": str(row["owner_subject_id"]),
            "contributorSubjectId": str(row["contributor_subject_id"]),
            "relationshipId": str(row["relationship_id"]),
            "relationshipEpoch": int(row.get("relationship_epoch") or 0),
            "grantVersion": int(row.get("grant_version") or 0),
            "materialKind": str(row["material_kind"]),
            "text": row.get("text_content"),
            "sourceObjectId": (
                str(row["source_object_id"])
                if row.get("source_object_id") is not None
                else None
            ),
            "sourceId": (
                str(row["source_id"])
                if row.get("source_id") is not None
                else None
            ),
            "status": str(row["status"]),
            "rowVersion": int(row.get("row_version") or 1),
            "createCommandIdHash": str(row["create_command_id_hash"]),
            "createPayloadHash": str(row["create_payload_hash"]),
            "decisionCommandIdHash": row.get("decision_command_id_hash"),
            "decisionPayloadHash": row.get("decision_payload_hash"),
            "decidedAt": cls._iso_value(row.get("decided_at")),
            "decisionReason": row.get("decision_reason"),
            "createdAt": cls._iso_value(row.get("created_at")),
            "updatedAt": cls._iso_value(row.get("updated_at")),
        }

    def _list_payloads(self, table: str, user_id: str) -> List[Dict[str, Any]]:
        rows = self._fetchall(
            f"""
            SELECT payload FROM {table}
            WHERE user_id = %s
            ORDER BY created_at DESC
            """,
            (user_id,),
        )
        return [deepcopy(row["payload"]) for row in rows]

    def _fetchone(self, sql: str, params: tuple = (), commit: bool = False) -> Optional[Dict[str, Any]]:
        active = self._current_uow.get()
        if active is None:
            with self.request_unit_of_work(
                correlation_id=f"repo-{uuid.uuid4().hex}",
                command_id="repositoryFetchOne",
            ):
                return self._fetchone(sql, params, commit=commit)
        connection = active.connection
        try:
            with connection.cursor(row_factory=self._dict_row_factory()) as cursor:
                cursor.execute(sql, self._adapt_params(params))
                row = cursor.fetchone()
            return row
        except Exception:
            active.mark_rollback("statementFailure")
            raise

    def _fetchall(self, sql: str, params: tuple = ()) -> List[Dict[str, Any]]:
        active = self._current_uow.get()
        if active is None:
            with self.request_unit_of_work(
                correlation_id=f"repo-{uuid.uuid4().hex}",
                command_id="repositoryFetchAll",
            ):
                return self._fetchall(sql, params)
        connection = active.connection
        try:
            with connection.cursor(row_factory=self._dict_row_factory()) as cursor:
                cursor.execute(sql, self._adapt_params(params))
                rows = cursor.fetchall()
            return rows
        except Exception:
            active.mark_rollback("statementFailure")
            raise

    @staticmethod
    def _adapt_params(params: tuple) -> tuple:
        return tuple(Jsonb(param) if isinstance(param, dict) else param for param in params)

    def _open_connection(self):
        active = self._current_uow.get()
        if active is not None:
            return active.connection
        try:
            connection = self._pool.getconn(timeout=self._pool_timeout_seconds)
        except ConnectionPoolExhausted:
            self._uow_metrics.pool_exhausted()
            raise
        self._uow_metrics.checkout()
        return connection

    @staticmethod
    def _dict_row_factory():
        try:
            from psycopg.rows import dict_row
            return dict_row
        except ImportError:
            return None

    def _commit(self, connection: Any) -> None:
        active = self._current_uow.get()
        if active is not None and active.connection is connection:
            return
        connection.commit()
        self._uow_metrics.committed()

    def _rollback(self, connection: Any) -> None:
        active = self._current_uow.get()
        if active is not None and active.connection is connection:
            active.mark_rollback("repositoryRollback")
            return
        rollback = getattr(connection, "rollback", None)
        if callable(rollback):
            rollback()
            self._uow_metrics.rolled_back()

    def _close(self, connection: Any) -> None:
        active = self._current_uow.get()
        if active is not None and active.connection is connection:
            return
        try:
            self._pool.putconn(connection)
        except Exception:
            self._uow_metrics.return_failed()
            raise
        finally:
            self._uow_metrics.release()

    @staticmethod
    def _iso_value(value: Any) -> str:
        if value is None:
            return PostgresStore._now()
        isoformat = getattr(value, "isoformat", None)
        return isoformat() if callable(isoformat) else str(value)

    @classmethod
    def _auth_challenge_record(cls, row: Dict[str, Any]) -> Dict[str, Any]:
        record = {
            "challengeId": str(row.get("id") or ""),
            "identityType": str(row.get("identity_type") or ""),
            "targetHashKeyVersion": str(
                row.get("target_hash_key_version") or ""
            ),
            "targetHash": str(row.get("target_hash") or ""),
            "codeHash": str(row.get("code_hash") or ""),
            "providerMode": str(row.get("provider_mode") or ""),
            "purpose": str(row.get("purpose") or ""),
            "status": str(row.get("status") or ""),
            "attempts": int(row.get("attempts") or 0),
            "maxAttempts": int(row.get("max_attempts") or 0),
            "internalVerificationEnabled": bool(
                row.get("internal_verification_enabled")
            ),
            "deliveryState": str(row.get("delivery_state") or "accepted"),
            "recoveryState": str(row.get("recovery_state") or "unsupported"),
            "providerReceiptHash": (
                str(row.get("provider_receipt_hash"))
                if row.get("provider_receipt_hash") is not None
                else None
            ),
            "providerRetryAfterSeconds": (
                int(row.get("provider_retry_after_seconds"))
                if row.get("provider_retry_after_seconds") is not None
                else None
            ),
            "recoveryAttempts": int(row.get("recovery_attempts") or 0),
            "expiresAt": cls._iso_value(row.get("expires_at")),
            "createdAt": cls._iso_value(row.get("created_at")),
            "updatedAt": cls._iso_value(row.get("updated_at")),
        }
        if row.get("provider_checked_at") is not None:
            record["providerCheckedAt"] = cls._iso_value(
                row.get("provider_checked_at")
            )
        if row.get("provider_delivered_at") is not None:
            record["providerDeliveredAt"] = cls._iso_value(
                row.get("provider_delivered_at")
            )
        if row.get("consumed_at") is not None:
            record["consumedAt"] = cls._iso_value(row.get("consumed_at"))
        return record

    @staticmethod
    def _with_identity(payload: Dict[str, Any], prefix: str, user_id: str) -> Dict[str, Any]:
        item = deepcopy(payload)
        item.setdefault("id", f"{prefix}_{uuid.uuid4().hex}")
        item["userId"] = user_id
        item.setdefault("createdAt", PostgresStore._now())
        return item

    @staticmethod
    def _time_letter_delivery_field(
        item: Mapping[str, Any],
        metadata: Mapping[str, Any],
        name: str,
    ) -> object:
        return item.get(name) if item.get(name) is not None else metadata.get(name)

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()

    @staticmethod
    def _normalized_phone(phone: str) -> str:
        return "".join(ch for ch in phone if ch.isdigit())

    @staticmethod
    def _parse_iso_datetime(value: str) -> datetime:
        if not value:
            return datetime.min.replace(tzinfo=timezone.utc)
        return datetime.fromisoformat(value.replace("Z", "+00:00"))

    def _update_digital_human_session_cursor(self, cursor: Any, lease: Dict[str, Any]) -> None:
        released_at = lease.get("releasedAt")
        cursor.execute(
            """
            UPDATE digital_human_sessions
            SET resource_key = %s,
                user_id = %s,
                device_id = %s,
                persona_id = %s,
                scene = %s,
                status = %s,
                payload = %s,
                heartbeat_at = %s,
                expires_at = %s,
                released_at = %s,
                updated_at = NOW()
            WHERE id = %s
            RETURNING payload
            """,
            self._adapt_params(
                (
                    lease.get("resourceKey"),
                    lease.get("userId"),
                    lease.get("deviceId"),
                    lease.get("personaId"),
                    lease.get("scene"),
                    lease.get("status"),
                    lease,
                    lease.get("heartbeatAt") or lease.get("createdAt"),
                    lease.get("expiresAt"),
                    released_at,
                    lease.get("sessionId"),
                )
            ),
        )
        cursor.fetchone()

    @staticmethod
    def _same_digital_human_context(left: Dict[str, Any], right: Dict[str, Any]) -> bool:
        return all(
            left.get(key) == right.get(key)
            for key in ("resourceKey", "userId", "deviceId", "personaId", "scene", "lifecycleMode")
        )

    @staticmethod
    def _inactive_digital_human_outcome(lease: Dict[str, Any]) -> str:
        if lease.get("status") == "released":
            return "alreadyReleased"
        if lease.get("status") == "expired":
            return "expired"
        return "inactive"

    @staticmethod
    def _voice_clone_slot_payload(row: Dict[str, Any]) -> Dict[str, Any]:
        assigned_at = row.get("assigned_at")
        updated_at = row.get("updated_at")
        return {
            "providerSpeakerId": str(row.get("provider_speaker_id") or ""),
            "voiceProfileId": row.get("voice_profile_id"),
            "userId": row.get("user_id"),
            "personaScope": row.get("persona_scope"),
            "digitalHumanId": row.get("digital_human_id"),
            "status": str(row.get("status") or "available"),
            "trainingAttempts": int(row.get("training_attempts") or 0),
            "configured": bool(row.get("configured")),
            "assignedAt": assigned_at.isoformat() if hasattr(assigned_at, "isoformat") else assigned_at,
            "updatedAt": updated_at.isoformat() if hasattr(updated_at, "isoformat") else updated_at,
        }
