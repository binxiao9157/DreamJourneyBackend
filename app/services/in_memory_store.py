from collections import Counter
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
from math import ceil
import secrets
from threading import RLock
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple
import uuid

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
    voice_profile_creation_reservation_payload,
)
from app.services.data_rights_module_inventory import record_terminal_cleanup_plan
from app.services.archive_store import (
    ArchiveItemDeletionForbidden,
    ArchiveItemNotFound,
    ArchiveItemOwnershipConflict,
    ResourceOwnershipConflict,
    is_sealed_time_letter,
)
from app.domain.owner_truth.source_commands import (
    OwnerTruthSourceAuthorityEpochConflict,
    OwnerTruthSourceCommandConflict,
    OwnerTruthSourceCommandResult,
    OwnerTruthSourceVersionConflict,
    OwnerTruthSourceWriteRecord,
)
from app.services.owner_truth_candidate_review import (
    InMemoryOwnerTruthCandidateReviewRepository,
)
from app.services.owner_truth_formal_memory import (
    InMemoryOwnerTruthFormalMemoryRepository,
)
from app.services.narrative_project import InMemoryNarrativeRepository
from app.services.owner_truth_source_records import (
    InMemoryOwnerTruthSourceRecordRepository,
)
from app.services.publication_authority import (
    InMemoryPublicationAuthorityRepository,
)
from app.services.publication_visitor_access import (
    InMemoryPublicationVisitorAccessRepository,
)
from app.services.publication_lifecycle_execution import (
    InMemoryPublicationLifecycleExecutionRepository,
)
from app.services.publication_external_cleanup import (
    InMemoryPublicationExternalCleanupRepository,
    PublicationExternalCleanupCoordinator,
)
from app.services.owner_truth_media_source_object import (
    InMemoryOwnerTruthMediaSourceObjectRepository,
    OwnerTruthMediaIngestionError,
)
from app.services.owner_truth_conversation import (
    InMemoryOwnerTruthConversationRepository,
)
from app.services.owner_truth_echo_conversation_context import (
    InMemoryOwnerTruthEchoConversationContextRepository,
)
from app.services.owner_truth_interview_candidate_proposal import (
    InMemoryOwnerTruthInterviewCandidateProposalRepository,
)
from app.services.owner_truth_interview_candidate_batch_decision import (
    InMemoryOwnerTruthInterviewCandidateBatchDecisionRepository,
)
from app.services.owner_truth_interview_candidate_review import (
    InMemoryOwnerTruthInterviewCandidateReviewRepository,
)
from app.services.owner_truth_memory_projection import (
    InMemoryOwnerTruthMemoryProjectionRepository,
)
from app.services.owner_truth_thread_summary_projection import (
    InMemoryOwnerTruthThreadSummaryProjectionRepository,
)
from app.services.owner_truth_projection_rights import (
    InMemoryOwnerTruthProjectionRightsRepository,
)
from app.services.owner_truth_memory_search_projection import (
    InMemoryOwnerTruthMemorySearchDocumentProjectionRepository,
)
from app.services.owner_truth_answer_citation import (
    InMemoryOwnerTruthAnswerCitationRepository,
)
from app.services.owner_truth_answer_feedback import (
    InMemoryOwnerTruthAnswerFeedbackRepository,
)
from app.services.in_app_message_center import InMemoryInAppMessageCenterRepository
from app.services.owner_truth_knowledge_dimension_confirmation import (
    InMemoryOwnerTruthKnowledgeDimensionConfirmationRepository,
)
from app.services.owner_truth_saved_continuation import (
    InMemoryOwnerTruthSavedContinuationCueRepository,
)
from app.services.owner_truth_live_long_memory import (
    InMemoryLiveLongMemoryRepository,
)
from app.services.owner_truth_knowledge_recommendation_activation import (
    InMemoryOwnerTruthKnowledgeRecommendationActivationRepository,
)
from app.services.owner_truth_knowledge_recommendation_feedback import (
    InMemoryOwnerTruthKnowledgeRecommendationFeedbackRepository,
)
from app.services.owner_truth_thread_preferences import (
    InMemoryOwnerTruthThreadPreferenceRepository,
)
from app.services.owner_truth_interview_decision_audit import (
    InMemoryOwnerTruthInterviewDecisionAuditRepository,
)
from app.services.owner_truth_correction_request import (
    InMemoryOwnerTruthCorrectionRequestRepository,
)
from app.services.owner_truth_legacy_migration import (
    InMemoryOwnerTruthLegacyMigrationRepository,
    LegacyMigrationLegacyRows,
)
from app.services.owner_truth_legacy_backfill import (
    InMemoryOwnerTruthLegacyBackfillRepository,
)
from app.services.owner_truth_b_migration_dry_run import (
    InMemoryOwnerTruthBMigrationDryRunRepository,
)
from app.services.owner_truth_b_migration_execution import (
    InMemoryOwnerTruthBMigrationExecutionRepository,
)
from app.services.owner_truth_legacy_tail_shadow import (
    InMemoryOwnerTruthLegacyTailShadowRepository,
)
from app.services.owner_truth_migration_parity_shadow import (
    InMemoryOwnerTruthMigrationParityShadowRepository,
)
from app.services.user_identity import stable_user_id
from app.async_effects.repository import InMemoryEffectKernelRepository
from app.async_effects.provider_effect_repository import InMemoryProviderEffectRepository
from app.services.echo_delayed_reply_effects import ECHO_DELAYED_REPLY_SCHEMA_VERSION
from app.observability.events import (
    EvidenceEventConflict,
    canonicalize_evidence_event,
    hash_evidence_identifier,
    normalize_evidence_timestamp,
    normalize_machine_code,
    normalize_retention_class,
)
from app.observability.operation_metrics import summarize_operation_metrics


class _InMemoryRequestUnitOfWork:
    """No-op transaction handle matching the HTTP middleware contract."""

    def __init__(self) -> None:
        self.rollback_reason: str | None = None

    def mark_rollback(self, reason: str) -> None:
        self.rollback_reason = str(reason or "httpErrorResponse")


class InMemoryStore:
    def __init__(self):
        self._users: Dict[str, Dict[str, Any]] = {}
        self._kb_snapshots: Dict[str, Dict[str, Any]] = {}
        self._kb_changes: Dict[str, List[Dict[str, Any]]] = {}
        self._kb_change_feed_minimum_since_revisions: Dict[str, int] = {}
        self._kb_operation_receipts: Dict[str, Dict[str, Dict[str, Any]]] = {}
        self._profile_lock = RLock()
        self._kb_lock = RLock()
        self._archive_lock = RLock()
        self._owner_truth_lock = RLock()
        self._owner_truth_live_long_memory_repository = (
            InMemoryLiveLongMemoryRepository()
        )
        self._evidence_lock = RLock()
        self._memories: Dict[str, List[Dict[str, Any]]] = {}
        self._archive_items: Dict[str, List[Dict[str, Any]]] = {}
        self._owner_truth_vaults: Dict[str, Dict[str, Any]] = {}
        self._owner_truth_sources: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._owner_truth_source_receipts: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._owner_truth_media_source_object_repository = (
            InMemoryOwnerTruthMediaSourceObjectRepository(
                vaults=self._owner_truth_vaults,
                lock=self._owner_truth_lock,
                on_derived_source_access_revoked=self._revoke_owner_truth_media_derived_source,
            )
        )
        self._owner_truth_family_contribution_grants: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._owner_truth_family_contribution_grant_commands: Dict[Tuple[str, str], str] = {}
        self._owner_truth_family_contribution_submissions: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._owner_truth_family_contribution_submission_commands: Dict[Tuple[str, str], str] = {}
        self._family_relationship_termination_receipts: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._family_contribution_disposal_queue: Dict[str, Dict[str, Any]] = {}
        self._effect_kernel_repository = InMemoryEffectKernelRepository()
        self._provider_effect_repository = InMemoryProviderEffectRepository()
        self._publication_external_cleanup_repository = (
            InMemoryPublicationExternalCleanupRepository()
        )
        self._owner_truth_candidate_review_repository = (
            InMemoryOwnerTruthCandidateReviewRepository(
                memory_projection_rebuild_runnable_reader=(
                    self._effect_kernel_repository.is_runnable
                )
            )
        )
        self._owner_truth_formal_memory_repository = (
            InMemoryOwnerTruthFormalMemoryRepository(
                self._owner_truth_candidate_review_repository
            )
        )
        self._narrative_repository = InMemoryNarrativeRepository()
        self._owner_truth_source_record_repository = (
            InMemoryOwnerTruthSourceRecordRepository(
                sources=self._owner_truth_sources,
                lock=self._owner_truth_lock,
                candidate_review_repository=self._owner_truth_candidate_review_repository,
            )
        )
        # This is an explicit semantic double for the hidden M2 owner writer.
        # It is not connected to legacy archive or KBLite records.
        self._publication_authority_repository = InMemoryPublicationAuthorityRepository()
        self._publication_visitor_access_repository = InMemoryPublicationVisitorAccessRepository(
            projection_scope_reader=(
                self._publication_authority_repository.public_projection_scope_snapshot
            ),
            projection_content_reader=(
                self._publication_authority_repository.public_projection_content_snapshot
            ),
            owner_vault_scope_reader=(
                self._publication_authority_repository.owner_vault_scope_snapshot
            ),
        )
        self._publication_lifecycle_execution_repository = (
            InMemoryPublicationLifecycleExecutionRepository(
                self._publication_authority_repository,
                self._publication_visitor_access_repository,
                PublicationExternalCleanupCoordinator(
                    effect_repository=self._effect_kernel_repository,
                    provider_effect_repository=self._provider_effect_repository,
                    cleanup_repository=self._publication_external_cleanup_repository,
                ),
            )
        )
        self._owner_truth_conversation_repository = (
            InMemoryOwnerTruthConversationRepository()
        )
        self._owner_truth_echo_conversation_context_repository = (
            InMemoryOwnerTruthEchoConversationContextRepository()
        )
        self._owner_truth_interview_candidate_proposal_repository = (
            InMemoryOwnerTruthInterviewCandidateProposalRepository(
                review_batch_snapshot_lookup=(
                    self._owner_truth_conversation_repository.candidate_proposal_review_batch_snapshot
                ),
                review_batch_status_lookup=(
                    self._owner_truth_conversation_repository.candidate_proposal_review_batch_status_snapshot
                ),
                source_status_lookup=(
                    self._owner_truth_interview_candidate_proposal_source_status_snapshot
                ),
            )
        )
        self._owner_truth_interview_candidate_review_repository = (
            InMemoryOwnerTruthInterviewCandidateReviewRepository(
                candidate_snapshot_lookup=(
                    self._owner_truth_candidate_review_repository.candidate_snapshot
                )
            )
        )
        self._owner_truth_interview_candidate_batch_decision_repository = (
            InMemoryOwnerTruthInterviewCandidateBatchDecisionRepository(
                memory_activation_pending_reader=(
                    self._owner_truth_candidate_review_repository.is_memory_activation_pending
                ),
                memory_projection_recovery_reader=(
                    self._owner_truth_candidate_review_repository.is_memory_projection_recovery_pending
                ),
            )
        )
        self._owner_truth_projection_rights_repository = (
            InMemoryOwnerTruthProjectionRightsRepository()
        )
        self._owner_truth_memory_projection_repository = (
            InMemoryOwnerTruthMemoryProjectionRepository(
                self._owner_truth_candidate_review_repository,
                rights_repository=self._owner_truth_projection_rights_repository,
            )
        )
        self._owner_truth_memory_search_document_projection_repository = (
            InMemoryOwnerTruthMemorySearchDocumentProjectionRepository(
                self._owner_truth_memory_projection_repository
            )
        )
        self._owner_truth_answer_citation_repository = (
            InMemoryOwnerTruthAnswerCitationRepository()
        )
        self._owner_truth_answer_feedback_repository = (
            InMemoryOwnerTruthAnswerFeedbackRepository()
        )
        self._in_app_message_center_repository = InMemoryInAppMessageCenterRepository()
        self._owner_truth_knowledge_dimension_confirmation_repository = (
            InMemoryOwnerTruthKnowledgeDimensionConfirmationRepository()
        )
        self._owner_truth_saved_continuation_cue_repository = (
            InMemoryOwnerTruthSavedContinuationCueRepository()
        )
        self._owner_truth_knowledge_recommendation_activation_repository = (
            InMemoryOwnerTruthKnowledgeRecommendationActivationRepository()
        )
        self._owner_truth_knowledge_recommendation_feedback_repository = (
            InMemoryOwnerTruthKnowledgeRecommendationFeedbackRepository()
        )
        self._owner_truth_thread_preference_repository = (
            InMemoryOwnerTruthThreadPreferenceRepository()
        )
        self._owner_truth_thread_summary_projection_repository = (
            InMemoryOwnerTruthThreadSummaryProjectionRepository(
                memory_projection_repository=self._owner_truth_memory_projection_repository,
                confirmation_repository=(
                    self._owner_truth_knowledge_dimension_confirmation_repository
                ),
                conversation_repository=self._owner_truth_conversation_repository,
                continuation_cue_repository=(
                    self._owner_truth_saved_continuation_cue_repository
                ),
            )
        )
        self._owner_truth_interview_decision_audit_repository = (
            InMemoryOwnerTruthInterviewDecisionAuditRepository()
        )
        self._owner_truth_correction_request_repository = (
            InMemoryOwnerTruthCorrectionRequestRepository(
                answer_repository=self._owner_truth_answer_citation_repository,
                review_repository=self._owner_truth_candidate_review_repository,
            )
        )
        self._owner_truth_legacy_migration_repository = (
            InMemoryOwnerTruthLegacyMigrationRepository(
                row_supplier=self._owner_truth_legacy_migration_rows,
            )
        )
        self._owner_truth_legacy_backfill_repository = (
            InMemoryOwnerTruthLegacyBackfillRepository(
                authority_supplier=self._owner_truth_legacy_backfill_authority,
            )
        )
        self._owner_truth_b_migration_dry_run_repository = (
            InMemoryOwnerTruthBMigrationDryRunRepository()
        )
        self._owner_truth_b_migration_execution_repository = (
            InMemoryOwnerTruthBMigrationExecutionRepository(
                authority_supplier=self._owner_truth_legacy_backfill_authority,
            )
        )
        self._owner_truth_legacy_tail_shadow_repository = (
            InMemoryOwnerTruthLegacyTailShadowRepository(
                authority_supplier=self._owner_truth_legacy_backfill_authority,
            )
        )
        self._owner_truth_migration_parity_shadow_repository = (
            InMemoryOwnerTruthMigrationParityShadowRepository(
                authority_supplier=self._owner_truth_legacy_backfill_authority,
            )
        )
        self._mailbox_letters: Dict[str, List[Dict[str, Any]]] = {}
        self._profiles: Dict[str, Dict[str, Any]] = {}
        self._password_credentials: Dict[str, Dict[str, Any]] = {}
        self._password_login_states: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._password_action_grants: Dict[str, Dict[str, Any]] = {}
        self._family_members: Dict[str, List[Dict[str, Any]]] = {}
        self._family_relationships: Dict[str, Dict[str, Any]] = {}
        self._access_grants: Dict[str, Dict[str, Any]] = {}
        self._grant_events: Dict[str, List[Dict[str, Any]]] = {}
        self._delegated_access_lock = RLock()
        self._care_snapshots: Dict[str, List[Dict[str, Any]]] = {}
        self._echo_delayed_replies: Dict[str, List[Dict[str, Any]]] = {}
        # V4 delayed-reply Answers intentionally live outside the Inbox
        # projection. The in-memory store only needs the read shape for local
        # contract tests while the typed completion writer remains server-off.
        self._echo_delayed_reply_answers: Dict[str, List[Dict[str, Any]]] = {}
        self._push_device_tokens: Dict[str, List[Dict[str, Any]]] = {}
        self._voice_profiles: Dict[str, List[Dict[str, Any]]] = {}
        self._voice_profile_lock = RLock()
        self._voice_profile_creation_counts: Dict[str, int] = {}
        self._voice_profile_creation_commands: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._voice_clone_slots: Dict[str, Dict[str, Any]] = {}
        self._digital_human_sessions: Dict[str, Dict[str, Any]] = {}
        self._auth_sessions: Dict[str, Dict[str, Any]] = {}
        self._auth_token_families: Dict[str, Dict[str, Any]] = {}
        self._auth_session_events: Dict[str, Dict[str, Any]] = {}
        self._auth_lock = RLock()
        self._realtime_voice_session_tickets: Dict[str, Dict[str, Any]] = {}
        self._realtime_voice_lock = RLock()
        self._auth_challenges: Dict[str, Dict[str, Any]] = {}
        self._identity_hash_key_versions: Dict[str, str] = {}
        self._subjects: Dict[str, Dict[str, Any]] = {}
        self._identity_bindings: Dict[str, Dict[str, Any]] = {}
        self._identity_binding_ids_by_target: Dict[Tuple[str, str, str], str] = {}
        self._identity_proofs: Dict[str, Dict[str, Any]] = {}
        self._test_account_allowlist: Dict[str, Dict[str, Any]] = {}
        self._test_account_ids_by_target: Dict[Tuple[str, str, str], str] = {}
        self._identity_lock = RLock()
        self._evidence_events: Dict[str, Dict[str, Any]] = {}
        self._rights_requests: Dict[str, Dict[str, Any]] = {}
        self._rights_request_ids_by_command: Dict[Tuple[str, str], str] = {}
        self._rights_executions: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
        self._rights_receipts: Dict[str, Dict[str, Any]] = {}
        self._rights_external_effect_receipts: Dict[str, Dict[str, Any]] = {}
        self._rights_access_revocation_outbox: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._data_export_jobs: Dict[str, Dict[str, Any]] = {}
        self._data_export_job_ids_by_request: Dict[Tuple[str, str, str, str], str] = {}
        self._data_export_download_credentials: Dict[str, Dict[str, Any]] = {}
        self._account_purge_receipts: Dict[str, Dict[str, Any]] = {}
        self._rights_lock = RLock()

    @contextmanager
    def auth_user_operation(self, user_id: str):
        if not str(user_id or "").strip():
            raise ValueError("auth user id is required")
        with self._auth_lock:
            yield

    @contextmanager
    def password_target_operation(
        self,
        target_hash_key_version: str,
        target_hash: str,
    ):
        if not str(target_hash_key_version or "").strip() or not str(target_hash or "").strip():
            raise ValueError("password target reference is required")
        with self._auth_lock:
            yield

    def owner_truth_candidate_review_repository(
        self,
    ) -> InMemoryOwnerTruthCandidateReviewRepository:
        return self._owner_truth_candidate_review_repository

    def owner_truth_live_long_memory_repository(
        self,
    ) -> InMemoryLiveLongMemoryRepository:
        return self._owner_truth_live_long_memory_repository

    def owner_truth_formal_memory_repository(
        self,
    ) -> InMemoryOwnerTruthFormalMemoryRepository:
        return self._owner_truth_formal_memory_repository

    def narrative_repository(self) -> InMemoryNarrativeRepository:
        return self._narrative_repository

    def owner_truth_source_record_repository(
        self,
    ) -> InMemoryOwnerTruthSourceRecordRepository:
        return self._owner_truth_source_record_repository

    def publication_authority_repository(
        self,
    ) -> InMemoryPublicationAuthorityRepository:
        return self._publication_authority_repository

    def publication_visitor_access_repository(
        self,
    ) -> InMemoryPublicationVisitorAccessRepository:
        return self._publication_visitor_access_repository

    def publication_lifecycle_execution_repository(
        self,
    ) -> InMemoryPublicationLifecycleExecutionRepository:
        return self._publication_lifecycle_execution_repository

    def publication_external_cleanup_repository(
        self,
    ) -> InMemoryPublicationExternalCleanupRepository:
        return self._publication_external_cleanup_repository

    def owner_truth_conversation_repository(
        self,
    ) -> InMemoryOwnerTruthConversationRepository:
        return self._owner_truth_conversation_repository

    def owner_truth_echo_conversation_context_repository(
        self,
    ) -> InMemoryOwnerTruthEchoConversationContextRepository:
        return self._owner_truth_echo_conversation_context_repository

    def owner_truth_interview_candidate_proposal_repository(
        self,
    ) -> InMemoryOwnerTruthInterviewCandidateProposalRepository:
        return self._owner_truth_interview_candidate_proposal_repository

    def effect_kernel_repository(self) -> InMemoryEffectKernelRepository:
        return self._effect_kernel_repository

    def provider_effect_repository(self) -> InMemoryProviderEffectRepository:
        return self._provider_effect_repository

    def owner_truth_media_source_object_repository(
        self,
    ) -> InMemoryOwnerTruthMediaSourceObjectRepository:
        return self._owner_truth_media_source_object_repository

    @contextmanager
    def request_unit_of_work(
        self,
        *,
        correlation_id: str,
        command_id: str,
    ):
        """Provide the same nested request boundary expected by V4 services."""

        del correlation_id, command_id
        # FastAPI middleware opens this context on the event-loop thread while
        # synchronous endpoint functions run in a worker thread. Holding an
        # RLock here would deadlock that test-double-only path. Individual
        # in-memory repositories retain their own operation locks instead.
        yield _InMemoryRequestUnitOfWork()

    def owner_truth_interview_candidate_review_repository(
        self,
    ) -> InMemoryOwnerTruthInterviewCandidateReviewRepository:
        return self._owner_truth_interview_candidate_review_repository

    def owner_truth_interview_candidate_batch_decision_repository(
        self,
    ) -> InMemoryOwnerTruthInterviewCandidateBatchDecisionRepository:
        return self._owner_truth_interview_candidate_batch_decision_repository

    def owner_truth_memory_projection_repository(
        self,
    ) -> InMemoryOwnerTruthMemoryProjectionRepository:
        return self._owner_truth_memory_projection_repository

    def owner_truth_projection_rights_repository(
        self,
    ) -> InMemoryOwnerTruthProjectionRightsRepository:
        return self._owner_truth_projection_rights_repository

    def owner_truth_memory_search_document_projection_repository(
        self,
    ) -> InMemoryOwnerTruthMemorySearchDocumentProjectionRepository:
        return self._owner_truth_memory_search_document_projection_repository

    def owner_truth_answer_citation_repository(
        self,
    ) -> InMemoryOwnerTruthAnswerCitationRepository:
        return self._owner_truth_answer_citation_repository

    def owner_truth_answer_feedback_repository(
        self,
    ) -> InMemoryOwnerTruthAnswerFeedbackRepository:
        return self._owner_truth_answer_feedback_repository

    def in_app_message_center_repository(self) -> InMemoryInAppMessageCenterRepository:
        return self._in_app_message_center_repository

    def owner_truth_knowledge_dimension_confirmation_repository(
        self,
    ) -> InMemoryOwnerTruthKnowledgeDimensionConfirmationRepository:
        return self._owner_truth_knowledge_dimension_confirmation_repository

    def owner_truth_saved_continuation_cue_repository(
        self,
    ) -> InMemoryOwnerTruthSavedContinuationCueRepository:
        return self._owner_truth_saved_continuation_cue_repository

    def owner_truth_knowledge_recommendation_activation_repository(
        self,
    ) -> InMemoryOwnerTruthKnowledgeRecommendationActivationRepository:
        return self._owner_truth_knowledge_recommendation_activation_repository

    def owner_truth_knowledge_recommendation_feedback_repository(
        self,
    ) -> InMemoryOwnerTruthKnowledgeRecommendationFeedbackRepository:
        return self._owner_truth_knowledge_recommendation_feedback_repository

    def owner_truth_thread_preference_repository(
        self,
    ) -> InMemoryOwnerTruthThreadPreferenceRepository:
        return self._owner_truth_thread_preference_repository

    def owner_truth_thread_summary_projection_repository(
        self,
    ) -> InMemoryOwnerTruthThreadSummaryProjectionRepository:
        return self._owner_truth_thread_summary_projection_repository

    def owner_truth_interview_decision_audit_repository(
        self,
    ) -> InMemoryOwnerTruthInterviewDecisionAuditRepository:
        return self._owner_truth_interview_decision_audit_repository

    def owner_truth_correction_request_repository(
        self,
    ) -> InMemoryOwnerTruthCorrectionRequestRepository:
        return self._owner_truth_correction_request_repository

    def owner_truth_legacy_migration_repository(
        self,
    ) -> InMemoryOwnerTruthLegacyMigrationRepository:
        return self._owner_truth_legacy_migration_repository

    def owner_truth_legacy_backfill_repository(
        self,
    ) -> InMemoryOwnerTruthLegacyBackfillRepository:
        return self._owner_truth_legacy_backfill_repository

    def owner_truth_b_migration_dry_run_repository(
        self,
    ) -> InMemoryOwnerTruthBMigrationDryRunRepository:
        return self._owner_truth_b_migration_dry_run_repository

    def owner_truth_b_migration_execution_repository(
        self,
    ) -> InMemoryOwnerTruthBMigrationExecutionRepository:
        return self._owner_truth_b_migration_execution_repository

    def owner_truth_legacy_tail_shadow_repository(
        self,
    ) -> InMemoryOwnerTruthLegacyTailShadowRepository:
        return self._owner_truth_legacy_tail_shadow_repository

    def owner_truth_migration_parity_shadow_repository(
        self,
    ) -> InMemoryOwnerTruthMigrationParityShadowRepository:
        return self._owner_truth_migration_parity_shadow_repository

    def _owner_truth_legacy_backfill_authority(
        self,
        vault_id: str,
        _owner_subject_id: str,
    ) -> Optional[Dict[str, Any]]:
        """Return only active-Vault fence fields for C03's value-free plan."""

        with self._owner_truth_lock:
            vault = self._owner_truth_vaults.get(vault_id)
            return None if vault is None else deepcopy(vault)

    def _owner_truth_legacy_migration_rows(self, owner_subject_id: str) -> LegacyMigrationLegacyRows:
        """Return raw legacy rows only to the hash-only V4 inventory collector."""

        with self._archive_lock, self._kb_lock:
            archive_items = tuple(
                {
                    "authority_state": str(item.get("authorityState") or "active"),
                    "id": str(item.get("id") or ""),
                    "owner_subject_id": str(item.get("userId") or owner_subject_id),
                    "payload": deepcopy(item),
                    "user_id": owner_subject_id,
                }
                for item in self._archive_items.get(owner_subject_id, [])
            )
            memories = tuple(
                {
                    "authority_state": str(item.get("authorityState") or "active"),
                    "id": str(item.get("id") or ""),
                    "owner_subject_id": str(item.get("userId") or owner_subject_id),
                    "payload": deepcopy(item),
                    "user_id": owner_subject_id,
                }
                for item in self._memories.get(owner_subject_id, [])
            )
            snapshot = self._kb_snapshots.get(owner_subject_id)
            kb_snapshots = ()
            if snapshot is not None:
                kb_snapshots = (
                    {
                        "graph": deepcopy(snapshot.get("graph") or {}),
                        "revision": int(snapshot.get("revision") or 0),
                        "updated_at": snapshot.get("updatedAt"),
                        "user_id": owner_subject_id,
                    },
                )
            kb_changes = tuple(
                {
                    "created_at": change.get("createdAt"),
                    "graph": deepcopy(change.get("graph") or {}),
                    "mutation": deepcopy(change.get("mutation")),
                    "operation_id": str(change.get("operationId") or ""),
                    "revision": int(change.get("revision") or 0),
                    "user_id": owner_subject_id,
                }
                for change in self._kb_changes.get(owner_subject_id, [])
            )
            kb_receipts = tuple(
                {
                    "operation_id": str(operation_id),
                    "operation_kind": str(receipt.get("operationKind") or ""),
                    "payload_hash": str(receipt.get("payloadHash") or ""),
                    "result": deepcopy(receipt.get("result") or {}),
                    "schema_version": int(receipt.get("schemaVersion") or 0),
                    "user_id": owner_subject_id,
                }
                for operation_id, receipt in self._kb_operation_receipts.get(owner_subject_id, {}).items()
            )
        return LegacyMigrationLegacyRows(
            archive_items=archive_items,
            memories=memories,
            kb_snapshots=kb_snapshots,
            kb_changes=kb_changes,
            kb_receipts=kb_receipts,
        )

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
        event_id = model.eventId
        candidate = {
            "eventId": event_id,
            "operationId": model.operationId,
            "eventType": model.type,
            "schemaVersion": model.schemaVersion,
            "retentionClass": normalized_retention_class,
            "expiresAt": expires_at,
            "legalHold": bool(legal_hold),
            "payloadHash": payload_hash,
            "payload": payload,
            "occurredAt": model.occurredAt.isoformat(),
            "createdAt": self._now(),
        }
        with self._evidence_lock:
            existing = self._evidence_events.get(event_id)
            if existing is not None:
                if any(
                    existing.get(key) != candidate.get(key)
                    for key in (
                        "payloadHash",
                        "retentionClass",
                        "expiresAt",
                        "legalHold",
                    )
                ):
                    raise EvidenceEventConflict(
                        "eventId already exists with different payload or retention metadata"
                    )
                return self._evidence_append_result(existing, outcome="deduplicated")
            self._evidence_events[event_id] = candidate
            return self._evidence_append_result(candidate, outcome="appended")

    @contextmanager
    def incident_operation(self, incident_id: str):
        if not str(incident_id or "").strip():
            raise ValueError("incident id is required")
        with self._evidence_lock:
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
        now = self._parse_iso_datetime(now_iso or self._now())
        bounded_limit = max(1, min(event_limit, 5_000))
        with self._evidence_lock:
            records = [
                deepcopy(record)
                for record in self._evidence_events.values()
                if (include_expired or self._evidence_record_is_visible(record, now))
                and (
                    normalized_event_type is None
                    or record.get("eventType") == normalized_event_type
                )
                and (
                    normalized_operation is None
                    or record.get("payload", {}).get("operation") == normalized_operation
                )
            ]
        records.sort(
            key=lambda item: (
                self._parse_iso_datetime(str(item["occurredAt"])),
                str(item.get("eventId") or ""),
            )
        )
        return records[-bounded_limit:]

    def summarize_evidence_events(
        self,
        *,
        operation: str,
        now_iso: Optional[str] = None,
        event_limit: int = 500,
    ) -> Dict[str, Any]:
        normalized_operation = normalize_machine_code(operation)
        now = self._parse_iso_datetime(now_iso or self._now())
        with self._evidence_lock:
            records = [
                deepcopy(record)
                for record in self._evidence_events.values()
                if record["payload"].get("operation") == normalized_operation
                and self._evidence_record_is_visible(record, now)
            ]
        records.sort(key=lambda item: self._parse_iso_datetime(str(item["occurredAt"])))
        decisions = Counter(str(item["payload"].get("decision") or "unknown") for item in records)
        features = Counter(str(item["payload"].get("feature") or "unknown") for item in records)
        bounded_limit = max(1, min(event_limit, 500))
        return {
            "eventCount": len(records),
            "decisionCounts": dict(sorted(decisions.items())),
            "featureCounts": dict(sorted(features.items())),
            "windowStartedAt": records[0]["occurredAt"] if records else None,
            "windowEndedAt": records[-1]["occurredAt"] if records else None,
            "events": [item["payload"] for item in records[-bounded_limit:]],
        }

    def summarize_operation_metrics(
        self,
        *,
        expected_routes: Iterable[str] = (),
        now_iso: Optional[str] = None,
        event_limit: int = 5_000,
    ) -> Dict[str, Any]:
        now = self._parse_iso_datetime(now_iso or self._now())
        bounded_limit = max(1, min(event_limit, 5_000))
        with self._evidence_lock:
            records = [
                deepcopy(record)
                for record in self._evidence_events.values()
                if record.get("eventType") == "operationMetric"
                and self._evidence_record_is_visible(record, now)
            ]
        records.sort(
            key=lambda item: (
                self._parse_iso_datetime(str(item["occurredAt"])),
                str(item.get("eventId") or ""),
            )
        )
        return summarize_operation_metrics(
            [item["payload"] for item in records[-bounded_limit:]],
            expected_routes=expected_routes,
        )

    def expire_evidence_events(self, cutoff_iso: str) -> Dict[str, Any]:
        cutoff = self._parse_iso_datetime(normalize_evidence_timestamp(cutoff_iso))
        expired_ids: List[str] = []
        held_count = 0
        with self._evidence_lock:
            for event_id, record in list(self._evidence_events.items()):
                expires_at = record.get("expiresAt")
                if not expires_at or self._parse_iso_datetime(str(expires_at)) > cutoff:
                    continue
                if record.get("legalHold") is True:
                    held_count += 1
                    continue
                expired_ids.append(event_id)
                self._evidence_events.pop(event_id, None)
        return {
            "schemaVersion": 1,
            "retentionAction": "expire",
            "cutoff": cutoff.astimezone(timezone.utc).isoformat(),
            "expiredCount": len(expired_ids),
            "heldCount": held_count,
            "expiredEventIdHashes": [
                hash_evidence_identifier(event_id) for event_id in sorted(expired_ids)
            ],
        }

    @staticmethod
    def _evidence_record_is_visible(record: Dict[str, Any], now: datetime) -> bool:
        if record.get("legalHold") is True:
            return True
        expires_at = record.get("expiresAt")
        return not expires_at or InMemoryStore._parse_iso_datetime(str(expires_at)) > now

    @staticmethod
    def _evidence_append_result(record: Dict[str, Any], *, outcome: str) -> Dict[str, Any]:
        return {
            "outcome": outcome,
            "eventId": record["eventId"],
            "payloadHash": record["payloadHash"],
            "retentionClass": record["retentionClass"],
            "expiresAt": record.get("expiresAt"),
            "legalHold": bool(record.get("legalHold")),
        }

    def _require_registration_seat(self, subject_id: str) -> None:
        if getattr(self, "_registration_admission_active", False):
            seat = self._registration_state["seats"].get(subject_id)
            if not seat or seat.get("status") != "occupied":
                raise ValueError("registration admission required")

    def save_auth_session(self, session: Dict[str, Any]) -> Dict[str, Any]:
        self._require_registration_seat(str(session.get("userId") or ""))
        item = deepcopy(session)
        with self._auth_lock:
            self._auth_sessions[str(item["sessionId"])] = item
        return deepcopy(item)

    def create_auth_token_family(
        self,
        family: Dict[str, Any],
        session: Dict[str, Any],
        event: Dict[str, Any],
    ) -> Dict[str, Any]:
        self._require_registration_seat(str(session.get("userId") or ""))
        family_item = deepcopy(family)
        session_item = deepcopy(session)
        event_item = deepcopy(event)
        family_id = str(family_item["tokenFamilyId"])
        session_id = str(session_item["sessionId"])
        event_id = str(event_item["eventId"])
        with self._auth_lock:
            if family_id in self._auth_token_families:
                raise ValueError("auth token family already exists")
            if session_id in self._auth_sessions:
                raise ValueError("auth session already exists")
            self._auth_token_families[family_id] = family_item
            self._auth_sessions[session_id] = session_item
            self._auth_session_events[event_id] = event_item
        return deepcopy(session_item)

    def get_auth_session_by_access_token_hash(self, token_hash: str) -> Optional[Dict[str, Any]]:
        with self._auth_lock:
            session = next(
                (
                    item
                    for item in self._auth_sessions.values()
                    if item.get("accessTokenHash") == token_hash
                ),
                None,
            )
            if session is None:
                return None
            result = deepcopy(session)
            family_id = str(result.get("tokenFamilyId") or "")
            if family_id:
                family = self._auth_token_families.get(family_id)
                result["familyStatus"] = (
                    str(family.get("status") or "missing")
                    if family is not None
                    else "missing"
                )
            return result

    def get_auth_session_by_refresh_token_hash(self, token_hash: str) -> Optional[Dict[str, Any]]:
        with self._auth_lock:
            session = next(
                (
                    item
                    for item in self._auth_sessions.values()
                    if item.get("refreshTokenHash") == token_hash
                ),
                None,
            )
            if session is None:
                return None
            result = deepcopy(session)
            family_id = str(result.get("tokenFamilyId") or "")
            if family_id:
                family = self._auth_token_families.get(family_id)
                result["familyStatus"] = (
                    str(family.get("status") or "missing")
                    if family is not None
                    else "missing"
                )
            return result

    def rotate_auth_session_refresh(
        self,
        refresh_token_hash: str,
        *,
        successor: Dict[str, Any],
        rotated_at_iso: str,
        rotation_receipt_id: str,
        reuse_receipt_id: str,
    ) -> Dict[str, Any]:
        rotated_at = self._parse_iso_datetime(rotated_at_iso)
        with self._auth_lock:
            session_id, session = self._auth_session_by_refresh_hash(refresh_token_hash)
            if session_id is None or session is None:
                return {"outcome": "invalid"}
            family_id = str(session.get("tokenFamilyId") or "")
            if not family_id or int(session.get("contractVersion") or 1) < 2:
                return {"outcome": "legacyReauthRequired"}
            family = self._auth_token_families.get(family_id)
            if family is None:
                return {"outcome": "invalid"}
            if str(family.get("userId") or "") != str(session.get("userId") or ""):
                return {"outcome": "invalid"}
            if session.get("status") == "rotated":
                self._revoke_family_locked(
                    family_id,
                    revoked_at_iso=rotated_at_iso,
                    reason="refreshTokenReuse",
                    receipt_id=reuse_receipt_id,
                    event_type="refreshReuseDetected",
                    source_session=session,
                )
                return {"outcome": "reuseDetected"}
            if session.get("status") != "active" or family.get("status") != "active":
                return {"outcome": "invalid"}
            if int(family.get("currentSessionVersion") or 0) != int(
                session.get("sessionVersion") or 0
            ):
                return {"outcome": "invalid"}
            account = self._users.get(str(session.get("userId") or ""))
            if account is not None and (
                str(account.get("deletionState") or "active") != "active"
                or str(account.get("accessState") or "active") != "active"
                or int(account.get("authEpoch") or 0) != int(session.get("authEpoch") or 0)
            ):
                return {"outcome": "accountSuspended"}
            try:
                refresh_expires_at = self._parse_iso_datetime(
                    str(session.get("refreshExpiresAt") or "")
                )
            except (TypeError, ValueError):
                return {"outcome": "invalid"}
            if refresh_expires_at <= rotated_at:
                expired = deepcopy(session)
                expired["status"] = "expired"
                expired["expiredAt"] = rotated_at_iso
                self._auth_sessions[session_id] = expired
                return {"outcome": "expired"}

            version = int(session.get("sessionVersion") or 0) + 1
            successor_item = deepcopy(successor)
            successor_item.update(
                {
                    "userId": session["userId"],
                    "tokenFamilyId": family_id,
                    "parentSessionId": session_id,
                    "sessionVersion": version,
                    "authEpoch": int(session.get("authEpoch") or 0),
                }
            )
            successor_id = str(successor_item["sessionId"])
            if successor_id in self._auth_sessions:
                raise ValueError("auth successor session already exists")

            consumed = deepcopy(session)
            consumed.update(
                {
                    "status": "rotated",
                    "rotatedAt": rotated_at_iso,
                    "successorSessionId": successor_id,
                }
            )
            updated_family = deepcopy(family)
            updated_family["currentSessionVersion"] = version
            updated_family["updatedAt"] = rotated_at_iso
            self._auth_sessions[session_id] = consumed
            self._auth_sessions[successor_id] = successor_item
            self._auth_token_families[family_id] = updated_family
            self._auth_session_events[rotation_receipt_id] = {
                "eventId": rotation_receipt_id,
                "tokenFamilyId": family_id,
                "sessionId": successor_id,
                "userId": session["userId"],
                "eventType": "sessionRotated",
                "reason": "refreshConsumed",
                "sessionVersion": version,
                "occurredAt": rotated_at_iso,
                "contractVersion": 1,
            }
            return {"outcome": "rotated", "session": deepcopy(successor_item)}

    def revoke_auth_session_by_access_token_hash(
        self,
        access_token_hash: str,
        revoked_at_iso: str,
        reason: str,
        *,
        receipt_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        with self._auth_lock:
            session_id, session = self._auth_session_by_access_hash(access_token_hash)
            if session_id is None or session is None:
                return None
            revoked = deepcopy(session)
            revoked["status"] = "revoked"
            revoked["revokedAt"] = revoked_at_iso
            revoked["revokeReason"] = reason
            self._auth_sessions[session_id] = revoked
            if receipt_id:
                self._auth_session_events[receipt_id] = self._auth_revoke_event(
                    receipt_id,
                    revoked,
                    event_type="sessionRevoked",
                    reason=reason,
                    occurred_at_iso=revoked_at_iso,
                )
            return {
                **deepcopy(revoked),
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
        with self._auth_lock:
            _, session = self._auth_session_by_access_hash(access_token_hash)
            if session is None:
                return None
            family_id = str(session.get("tokenFamilyId") or "")
            if not family_id:
                return self.revoke_auth_session_by_access_token_hash(
                    access_token_hash,
                    revoked_at_iso,
                    reason,
                    receipt_id=receipt_id,
                )
            return self._revoke_family_locked(
                family_id,
                revoked_at_iso=revoked_at_iso,
                reason=reason,
                receipt_id=receipt_id,
                event_type="familyRevoked",
                source_session=session,
            )

    def revoke_all_auth_token_families(
        self,
        user_id: str,
        revoked_at_iso: str,
        reason: str,
        *,
        receipt_id: str,
    ) -> Dict[str, Any]:
        with self._auth_lock:
            family_ids = sorted(
                family_id
                for family_id, family in self._auth_token_families.items()
                if family.get("userId") == user_id and family.get("status") == "active"
            )
            revoked_session_count = 0
            for index, family_id in enumerate(family_ids):
                result = self._revoke_family_locked(
                    family_id,
                    revoked_at_iso=revoked_at_iso,
                    reason=reason,
                    receipt_id=f"{receipt_id}_{index + 1}",
                    event_type="allDevicesRevoked",
                    source_session=None,
                )
                revoked_session_count += int(result["revokedSessionCount"])

            legacy_session_ids = [
                session_id
                for session_id, session in self._auth_sessions.items()
                if session.get("userId") == user_id
                and not session.get("tokenFamilyId")
                and session.get("status") == "active"
            ]
            for session_id in legacy_session_ids:
                legacy = deepcopy(self._auth_sessions[session_id])
                legacy.update(
                    {
                        "status": "revoked",
                        "revokedAt": revoked_at_iso,
                        "revokeReason": reason,
                    }
                )
                self._auth_sessions[session_id] = legacy
            revoked_session_count += len(legacy_session_ids)
            self._auth_session_events[receipt_id] = {
                "eventId": receipt_id,
                "tokenFamilyId": None,
                "sessionId": None,
                "userId": user_id,
                "eventType": "allDevicesRevoked",
                "reason": reason,
                "sessionVersion": 0,
                "occurredAt": revoked_at_iso,
                "contractVersion": 1,
            }
            return {
                "scope": "allDevices",
                "userId": user_id,
                "revocationReceiptId": receipt_id,
                "revokedFamilyCount": len(family_ids),
                "revokedSessionCount": revoked_session_count,
                "revokedAt": revoked_at_iso,
                "reason": reason,
                "contractVersion": 1,
            }

    def list_auth_session_events(self, token_family_id: str) -> List[Dict[str, Any]]:
        with self._auth_lock:
            events = [
                deepcopy(event)
                for event in self._auth_session_events.values()
                if event.get("tokenFamilyId") == token_family_id
            ]
        events.sort(key=lambda event: (str(event.get("occurredAt") or ""), str(event.get("eventId") or "")))
        return events

    def issue_realtime_voice_session_ticket(
        self,
        record: Dict[str, Any],
        *,
        max_concurrent_sessions: int,
        now_iso: str,
    ) -> Dict[str, Any]:
        item = deepcopy(record)
        user_id = str(item.get("userId") or "")
        now = self._parse_iso_datetime(now_iso)
        with self._identity_lock, self._auth_lock:
            subject = self._subjects.get(user_id)
            if subject is not None:
                principal_active = str(subject.get("status") or "") == "active"
            else:
                user = self._users.get(user_id)
                principal_active = bool(user) and self._legacy_realtime_voice_user_is_active(
                    user
                )
        if not principal_active:
            raise ValueError("realtime voice subject is not active")
        with self._realtime_voice_lock:
            for ticket_id, existing in list(self._realtime_voice_session_tickets.items()):
                if str(existing.get("userId") or "") != user_id:
                    continue
                status = str(existing.get("status") or "")
                expires_at = self._parse_iso_datetime(str(existing.get("expiresAt") or ""))
                updated = deepcopy(existing)
                if status in {"issued", "active"} and expires_at <= now:
                    updated["status"] = "expired"
                    updated["updatedAt"] = now_iso
                    self._realtime_voice_session_tickets[ticket_id] = updated
                elif status == "issued":
                    updated["status"] = "revoked"
                    updated["revokeReason"] = "supersededBeforeConnect"
                    updated["updatedAt"] = now_iso
                    self._realtime_voice_session_tickets[ticket_id] = updated

            active_count = sum(
                1
                for existing in self._realtime_voice_session_tickets.values()
                if str(existing.get("userId") or "") == user_id
                and str(existing.get("status") or "") == "active"
                and self._parse_iso_datetime(str(existing.get("expiresAt") or "")) > now
            )
            if active_count >= max(1, int(max_concurrent_sessions)):
                raise ValueError("realtime voice concurrent session limit reached")
            self._realtime_voice_session_tickets[str(item["ticketId"])] = item
        return deepcopy(item)

    def get_active_realtime_voice_session_ticket(self, ticket_id: str, user_id: str) -> Optional[Dict[str, Any]]:
        with self._realtime_voice_lock:
            record = self._realtime_voice_session_tickets.get(ticket_id)
            if not record or record.get("userId") != user_id or record.get("status") != "active":
                return None
            return deepcopy(record)

    def consume_realtime_voice_session_ticket(
        self,
        ticket_hash: str,
        *,
        now_iso: str,
        session_expires_at_iso: str,
    ) -> Optional[Dict[str, Any]]:
        now = self._parse_iso_datetime(now_iso)
        with self._realtime_voice_lock, self._auth_lock:
            ticket_id, item = next(
                (
                    (candidate_id, candidate)
                    for candidate_id, candidate in self._realtime_voice_session_tickets.items()
                    if candidate.get("ticketHash") == ticket_hash
                ),
                (None, None),
            )
            if ticket_id is None or item is None:
                return None
            if str(item.get("status") or "") != "issued":
                return None
            if self._parse_iso_datetime(str(item.get("expiresAt") or "")) <= now:
                expired = deepcopy(item)
                expired["status"] = "expired"
                expired["updatedAt"] = now_iso
                self._realtime_voice_session_tickets[ticket_id] = expired
                return None
            if not self._realtime_voice_auth_session_active_locked(
                auth_session_id=str(item.get("authSessionId") or ""),
                user_id=str(item.get("userId") or ""),
            ):
                revoked = deepcopy(item)
                revoked["status"] = "revoked"
                revoked["revokeReason"] = "authSessionUnavailable"
                revoked["updatedAt"] = now_iso
                self._realtime_voice_session_tickets[ticket_id] = revoked
                return None
            active = deepcopy(item)
            pinned_seconds = max(60, min(int(item.get("maxSessionSeconds") or 0), 4 * 60 * 60))
            pinned_expiry = (now + timedelta(seconds=pinned_seconds)).isoformat()
            active["status"] = "active"
            active["consumedAt"] = now_iso
            active["expiresAt"] = pinned_expiry if item.get("maxSessionSeconds") else session_expires_at_iso
            active["updatedAt"] = now_iso
            self._realtime_voice_session_tickets[ticket_id] = active
            return deepcopy(active)

    def is_realtime_voice_auth_session_active(
        self,
        auth_session_id: str,
        user_id: str,
    ) -> bool:
        with self._auth_lock:
            return self._realtime_voice_auth_session_active_locked(
                auth_session_id=auth_session_id,
                user_id=user_id,
            )

    def _realtime_voice_auth_session_active_locked(
        self,
        *,
        auth_session_id: str,
        user_id: str,
    ) -> bool:
        session = self._auth_sessions.get(auth_session_id)
        if session is None or str(session.get("userId") or "") != user_id:
            return False
        session_status = str(session.get("status") or "")
        if session_status not in {"active", "rotated"}:
            return False
        family_id = str(session.get("tokenFamilyId") or "")
        if family_id:
            family = self._auth_token_families.get(family_id)
            if family is None or str(family.get("status") or "") != "active":
                return False
            if session_status == "rotated":
                current_version = int(family.get("currentSessionVersion") or 0)
                if not any(
                    str(candidate.get("tokenFamilyId") or "") == family_id
                    and str(candidate.get("userId") or "") == user_id
                    and str(candidate.get("status") or "") == "active"
                    and int(candidate.get("sessionVersion") or 0) == current_version
                    for candidate in self._auth_sessions.values()
                ):
                    return False
        elif session_status != "active":
            return False
        subject = self._subjects.get(user_id)
        if subject is not None:
            return str(subject.get("status") or "") == "active"
        user = self._users.get(user_id)
        if user is None:
            return False
        return self._legacy_realtime_voice_user_is_active(user)

    @staticmethod
    def _legacy_realtime_voice_user_is_active(user: Dict[str, Any]) -> bool:
        return (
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
        with self._realtime_voice_lock:
            item = self._realtime_voice_session_tickets.get(ticket_id)
            if item is None:
                return None
            if str(item.get("status") or "") not in {"issued", "active"}:
                return deepcopy(item)
            released = deepcopy(item)
            released["status"] = "released"
            released["releasedAt"] = released_at_iso
            released["releaseReason"] = str(reason or "clientDisconnected")[:80]
            released["updatedAt"] = released_at_iso
            self._realtime_voice_session_tickets[ticket_id] = released
            return deepcopy(released)

    def _auth_session_by_refresh_hash(
        self,
        token_hash: str,
    ) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
        return next(
            (
                (key, item)
                for key, item in self._auth_sessions.items()
                if item.get("refreshTokenHash") == token_hash
            ),
            (None, None),
        )

    def _auth_session_by_access_hash(
        self,
        token_hash: str,
    ) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
        return next(
            (
                (key, item)
                for key, item in self._auth_sessions.items()
                if item.get("accessTokenHash") == token_hash
            ),
            (None, None),
        )

    def _revoke_family_locked(
        self,
        family_id: str,
        *,
        revoked_at_iso: str,
        reason: str,
        receipt_id: str,
        event_type: str,
        source_session: Optional[Dict[str, Any]],
    ) -> Dict[str, Any]:
        family = self._auth_token_families.get(family_id)
        if family is None:
            return {
                "scope": "family",
                "tokenFamilyId": family_id,
                "revocationReceiptId": receipt_id,
                "revokedFamilyCount": 0,
                "revokedSessionCount": 0,
            }
        updated_family = deepcopy(family)
        updated_family.update(
            {
                "status": "revoked",
                "revokedAt": revoked_at_iso,
                "revokeReason": reason,
                "updatedAt": revoked_at_iso,
            }
        )
        self._auth_token_families[family_id] = updated_family
        revoked_count = 0
        for session_id, session in list(self._auth_sessions.items()):
            if session.get("tokenFamilyId") != family_id or session.get("status") != "active":
                continue
            revoked = deepcopy(session)
            revoked.update(
                {
                    "status": "revoked",
                    "revokedAt": revoked_at_iso,
                    "revokeReason": reason,
                }
            )
            self._auth_sessions[session_id] = revoked
            revoked_count += 1
        event_session = source_session or next(
            (
                session
                for session in self._auth_sessions.values()
                if session.get("tokenFamilyId") == family_id
            ),
            {"userId": family.get("userId"), "sessionVersion": 0, "sessionId": None},
        )
        self._auth_session_events[receipt_id] = self._auth_revoke_event(
            receipt_id,
            event_session,
            event_type=event_type,
            reason=reason,
            occurred_at_iso=revoked_at_iso,
        )
        return {
            "scope": "family",
            "tokenFamilyId": family_id,
            "userId": family.get("userId"),
            "revocationReceiptId": receipt_id,
            "revokedFamilyCount": 1,
            "revokedSessionCount": revoked_count,
            "revokedAt": revoked_at_iso,
            "reason": reason,
            "contractVersion": 1,
        }

    @staticmethod
    def _auth_revoke_event(
        event_id: str,
        session: Dict[str, Any],
        *,
        event_type: str,
        reason: str,
        occurred_at_iso: str,
    ) -> Dict[str, Any]:
        return {
            "eventId": event_id,
            "tokenFamilyId": session.get("tokenFamilyId"),
            "sessionId": session.get("sessionId"),
            "userId": session.get("userId"),
            "eventType": event_type,
            "reason": reason,
            "sessionVersion": int(session.get("sessionVersion") or 0),
            "occurredAt": occurred_at_iso,
            "contractVersion": 1,
        }

    def ensure_identity_hash_key_version(
        self,
        version: str,
        fingerprint: str,
    ) -> Dict[str, Any]:
        with self._identity_lock:
            existing = self._identity_hash_key_versions.get(version)
            if existing is not None:
                return {
                    "outcome": "ready" if existing == fingerprint else "conflict",
                    "version": version,
                }
            if self._identity_hash_key_versions:
                return {"outcome": "conflict", "version": version}
            self._identity_hash_key_versions[version] = fingerprint
            return {"outcome": "ready", "version": version}

    def create_test_account_allowlist(
        self,
        record: Dict[str, Any],
    ) -> Dict[str, Any]:
        item = deepcopy(record)
        account_id = str(item.get("accountId") or "")
        target_key = (
            str(item.get("identityType") or ""),
            str(item.get("targetHashKeyVersion") or ""),
            str(item.get("targetHash") or ""),
        )
        with self._identity_lock:
            existing_id = self._test_account_ids_by_target.get(target_key)
            if existing_id is not None:
                return {
                    "outcome": "conflict",
                    "account": deepcopy(self._test_account_allowlist[existing_id]),
                }
            self._test_account_allowlist[account_id] = item
            self._test_account_ids_by_target[target_key] = account_id
            return {"outcome": "created", "account": deepcopy(item)}

    def list_test_account_allowlist(
        self,
        *,
        include_disabled: bool,
    ) -> List[Dict[str, Any]]:
        with self._identity_lock:
            records = [
                deepcopy(item)
                for item in self._test_account_allowlist.values()
                if include_disabled or item.get("status") == "active"
            ]
        return sorted(records, key=lambda item: str(item.get("createdAt") or ""))

    def get_test_account_allowlist(
        self,
        account_id: str,
    ) -> Optional[Dict[str, Any]]:
        with self._identity_lock:
            item = self._test_account_allowlist.get(account_id)
            return None if item is None else deepcopy(item)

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
        with self._identity_lock:
            item = self._test_account_allowlist.get(account_id)
            if item is None:
                return {"outcome": "notFound"}
            current_revision = int(item.get("entitlementRevision") or 1)
            if current_revision != int(expected_entitlement_revision):
                return {
                    "outcome": "revisionConflict",
                    "currentEntitlementRevision": current_revision,
                }
            item.update(
                testRole=test_role,
                featureEntitlements=deepcopy(feature_entitlements),
                scenarioBindings=deepcopy(scenario_bindings),
                entitlementRevision=int(entitlement_revision),
                entitlementSnapshotId=entitlement_snapshot_id,
                updatedByHash=updated_by_hash,
                entitlementUpdatedAt=updated_at_iso,
                updatedAt=updated_at_iso,
                contractVersion=2,
            )
            return {"outcome": "updated", "account": deepcopy(item)}

    def get_active_test_account_allowlist_by_target_hash(
        self,
        *,
        identity_type: str,
        target_hash_key_version: str,
        target_hash: str,
        observed_at_iso: str,
    ) -> Optional[Dict[str, Any]]:
        target_key = (identity_type, target_hash_key_version, target_hash)
        observed_at = self._parse_iso_datetime(observed_at_iso)
        with self._identity_lock:
            account_id = self._test_account_ids_by_target.get(target_key)
            item = self._test_account_allowlist.get(account_id or "")
            if item is None or item.get("status") != "active":
                return None
            if item.get("expiresAt") is not None and self._parse_iso_datetime(
                str(item.get("expiresAt"))
            ) <= observed_at:
                return None
            return deepcopy(item)

    def get_active_test_account_allowlist_by_subject_id(
        self,
        *,
        subject_id: str,
        observed_at_iso: str,
    ) -> Optional[Dict[str, Any]]:
        observed_at = self._parse_iso_datetime(observed_at_iso)
        with self._identity_lock:
            for item in self._test_account_allowlist.values():
                if (
                    item.get("subjectId") != subject_id
                    or item.get("status") != "active"
                ):
                    continue
                if item.get("expiresAt") is not None and self._parse_iso_datetime(
                    str(item.get("expiresAt"))
                ) <= observed_at:
                    continue
                return deepcopy(item)
        return None

    def rotate_test_account_allowlist_code(
        self,
        account_id: str,
        *,
        code_hash: str,
        code_hash_key_version: str,
        code_version: int,
        updated_at_iso: str,
    ) -> Optional[Dict[str, Any]]:
        with self._identity_lock:
            item = self._test_account_allowlist.get(account_id)
            if item is None:
                return None
            item.update(
                codeHash=code_hash,
                codeHashKeyVersion=code_hash_key_version,
                codeVersion=int(code_version),
                updatedAt=updated_at_iso,
            )
            return deepcopy(item)

    def update_test_account_allowlist_status(
        self,
        account_id: str,
        *,
        status: str,
        expires_at_iso: Optional[str],
        clear_expiration: bool = False,
        updated_at_iso: str,
    ) -> Optional[Dict[str, Any]]:
        with self._identity_lock:
            item = self._test_account_allowlist.get(account_id)
            if item is None:
                return None
            item["status"] = status
            item["updatedAt"] = updated_at_iso
            if clear_expiration:
                item["expiresAt"] = None
            elif expires_at_iso is not None:
                item["expiresAt"] = expires_at_iso
            return deepcopy(item)

    def record_test_account_allowlist_use(
        self,
        account_id: str,
        *,
        subject_id: str,
        used_at_iso: str,
    ) -> Optional[Dict[str, Any]]:
        used_at = self._parse_iso_datetime(used_at_iso)
        with self._identity_lock:
            item = self._test_account_allowlist.get(account_id)
            if (
                item is None
                or item.get("status") != "active"
                or (
                    item.get("expiresAt") is not None
                    and self._parse_iso_datetime(str(item.get("expiresAt"))) <= used_at
                )
                or (
                    item.get("subjectId") is not None
                    and item.get("subjectId") != subject_id
                )
            ):
                return None
            item["subjectId"] = subject_id
            item["lastUsedAt"] = used_at_iso
            item["useCount"] = int(item.get("useCount") or 0) + 1
            item["updatedAt"] = used_at_iso
            return deepcopy(item)

    def save_auth_challenge(self, challenge: Dict[str, Any]) -> Dict[str, Any]:
        persisted_fields = (
            "challengeId",
            "identityType",
            "targetHashKeyVersion",
            "targetHash",
            "codeHash",
            "providerMode",
            "purpose",
            "status",
            "attempts",
            "maxAttempts",
            "internalVerificationEnabled",
            "deliveryState",
            "recoveryState",
            "providerReceiptHash",
            "providerRetryAfterSeconds",
            "recoveryAttempts",
            "providerCheckedAt",
            "providerDeliveredAt",
            "createdAt",
            "expiresAt",
        )
        item = {
            field: deepcopy(challenge.get(field))
            for field in persisted_fields
        }
        challenge_id = str(item["challengeId"])
        with self._identity_lock:
            if challenge_id in self._auth_challenges:
                raise ValueError("identity challenge already exists")
            self._auth_challenges[challenge_id] = item
        return deepcopy(item)

    def get_auth_challenge(self, challenge_id: str) -> Optional[Dict[str, Any]]:
        with self._identity_lock:
            challenge = self._auth_challenges.get(challenge_id)
            return None if challenge is None else deepcopy(challenge)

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
        with self._identity_lock:
            challenge = self._auth_challenges.get(challenge_id)
            if challenge is None:
                raise KeyError("identity challenge is missing")
            if challenge_status is not None:
                challenge["status"] = challenge_status
            if delivery_state is not None:
                challenge["deliveryState"] = delivery_state
            if recovery_state is not None:
                challenge["recoveryState"] = recovery_state
            if provider_receipt_hash is not None:
                challenge["providerReceiptHash"] = provider_receipt_hash
            if provider_retry_after_seconds is not None:
                challenge["providerRetryAfterSeconds"] = provider_retry_after_seconds
            if increment_recovery_attempt:
                challenge["recoveryAttempts"] = int(
                    challenge.get("recoveryAttempts") or 0
                ) + 1
            challenge["providerCheckedAt"] = checked_at_iso
            challenge["updatedAt"] = checked_at_iso
            if delivered_at_iso is not None:
                challenge["providerDeliveredAt"] = delivered_at_iso
            return deepcopy(challenge)

    def get_latest_auth_challenge(
        self,
        *,
        identity_type: str,
        target_hash_key_version: str,
        target_hash: str,
        purpose: str,
    ) -> Optional[Dict[str, Any]]:
        with self._identity_lock:
            matches = [
                challenge
                for challenge in self._auth_challenges.values()
                if challenge.get("identityType") == identity_type
                and challenge.get("targetHashKeyVersion") == target_hash_key_version
                and challenge.get("targetHash") == target_hash
                and challenge.get("purpose") == purpose
            ]
            if not matches:
                return None
            latest = max(
                matches,
                key=lambda item: self._parse_iso_datetime(str(item["createdAt"])),
            )
            return deepcopy(latest)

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
        attempted_at = self._parse_iso_datetime(attempted_at_iso)
        with self._identity_lock:
            challenge = self._auth_challenges.get(challenge_id)
            if challenge is None:
                return {"outcome": "missing"}
            if challenge.get("status") != "active":
                return {"outcome": "inactive"}
            if self._parse_iso_datetime(str(challenge["expiresAt"])) <= attempted_at:
                challenge["status"] = "expired"
                challenge["updatedAt"] = attempted_at.isoformat()
                return {"outcome": "expired"}

            attempts = int(challenge.get("attempts") or 0) + 1
            challenge["attempts"] = attempts
            challenge["updatedAt"] = attempted_at.isoformat()
            code_matches = bool(
                challenge.get("internalVerificationEnabled")
                and secrets.compare_digest(
                    str(challenge.get("codeHash") or ""),
                    code_hash,
                )
            )
            if not code_matches:
                if attempts >= int(challenge.get("maxAttempts") or 1):
                    challenge["status"] = "locked"
                return {"outcome": "invalid"}

            target_key = (
                str(challenge["identityType"]),
                str(challenge["targetHashKeyVersion"]),
                str(challenge["targetHash"]),
            )
            existing_binding_id = self._identity_binding_ids_by_target.get(target_key)
            if existing_binding_id is None:
                if not create_binding or getattr(self, "_registration_admission_active", False):
                    challenge["status"] = "consumed"
                    challenge["consumedAt"] = attempted_at.isoformat()
                    return {
                        "outcome": "verifiedUnbound",
                        "verifiedAt": attempted_at.isoformat(),
                    }
                subject = {
                    "subjectId": subject_id,
                    "status": "active",
                    "createdAt": attempted_at.isoformat(),
                }
                binding = {
                    "bindingId": binding_id,
                    "subjectId": subject_id,
                    "identityType": challenge["identityType"],
                    "targetHashKeyVersion": challenge["targetHashKeyVersion"],
                    "targetHash": challenge["targetHash"],
                    "providerMode": challenge["providerMode"],
                    "status": "active",
                    "verifiedAt": attempted_at.isoformat(),
                    "createdAt": attempted_at.isoformat(),
                }
                self._subjects[subject_id] = subject
                self._identity_bindings[binding_id] = binding
                self._identity_binding_ids_by_target[target_key] = binding_id
            else:
                binding_id = existing_binding_id
                binding = self._identity_bindings[binding_id]
                subject_id = str(binding["subjectId"])
                subject = self._subjects.get(subject_id)
                if (
                    binding.get("status") != "active"
                    or subject is None
                    or subject.get("status") != "active"
                ):
                    return {"outcome": "identityDisabled"}
                binding["providerMode"] = challenge["providerMode"]
                binding["verifiedAt"] = attempted_at.isoformat()

            proof = {
                "proofReceiptId": proof_id,
                "challengeId": challenge_id,
                "bindingId": binding_id,
                "subjectId": subject_id,
                "providerMode": challenge["providerMode"],
                "verifiedAt": attempted_at.isoformat(),
                "contractVersion": 1,
            }
            self._identity_proofs[proof_id] = proof
            challenge["status"] = "consumed"
            challenge["consumedAt"] = attempted_at.isoformat()
            return {
                "outcome": "verified",
                "subjectId": subject_id,
                "bindingId": binding_id,
                "proofReceiptId": proof_id,
                "verifiedAt": attempted_at.isoformat(),
            }

    def get_identity_binding_by_target(
        self,
        *,
        identity_type: str,
        target_hash_key_version: str,
        target_hash: str,
    ) -> Optional[Dict[str, Any]]:
        with self._identity_lock:
            binding_id = self._identity_binding_ids_by_target.get(
                (identity_type, target_hash_key_version, target_hash)
            )
            if binding_id is None:
                return None
            return deepcopy(self._identity_bindings.get(binding_id))

    def acquire_digital_human_session_lease(
        self,
        candidate: Dict[str, Any],
        *,
        max_concurrent_sessions: int,
        now_iso: str,
    ) -> Dict[str, Any]:
        item = deepcopy(candidate)
        now = self._parse_iso_datetime(now_iso)
        bounded_capacity = max(1, max_concurrent_sessions)

        for session_id, lease in list(self._digital_human_sessions.items()):
            if lease.get("status") != "active":
                continue
            expires_at = self._parse_iso_datetime(str(lease.get("expiresAt") or ""))
            if expires_at > now:
                continue
            expired = deepcopy(lease)
            expired["status"] = "expired"
            expired["expiredAt"] = now_iso
            expired["updatedAt"] = now_iso
            self._digital_human_sessions[session_id] = expired

        reusable = next(
            (
                lease
                for lease in self._digital_human_sessions.values()
                if lease.get("status") == "active"
                and self._same_digital_human_context(lease, item)
            ),
            None,
        )
        if reusable is not None:
            updated = deepcopy(reusable)
            updated["heartbeatAt"] = item.get("heartbeatAt") or now_iso
            updated["expiresAt"] = item.get("expiresAt")
            updated["updatedAt"] = now_iso
            self._digital_human_sessions[str(updated["sessionId"])] = updated
            return {
                "outcome": "reused",
                "lease": deepcopy(updated),
                "activeSessionCount": self._active_digital_human_session_count(str(item.get("resourceKey") or "")),
                "retryAfterSeconds": 0,
            }

        for session_id, lease in list(self._digital_human_sessions.items()):
            if lease.get("status") != "active":
                continue
            if lease.get("userId") != item.get("userId") or lease.get("deviceId") != item.get("deviceId"):
                continue
            released = deepcopy(lease)
            released["status"] = "released"
            released["releasedAt"] = now_iso
            released["releaseReason"] = "supersededByDeviceContext"
            released["updatedAt"] = now_iso
            self._digital_human_sessions[session_id] = released

        resource_key = str(item.get("resourceKey") or "")
        active = [
            lease
            for lease in self._digital_human_sessions.values()
            if lease.get("status") == "active" and lease.get("resourceKey") == resource_key
        ]
        if len(active) >= bounded_capacity:
            retry_after = min(
                max(1, ceil((self._parse_iso_datetime(str(lease.get("expiresAt") or "")) - now).total_seconds()))
                for lease in active
            )
            return {
                "outcome": "conflict",
                "lease": None,
                "activeSessionCount": len(active),
                "retryAfterSeconds": retry_after,
            }

        item["status"] = "active"
        item.setdefault("createdAt", now_iso)
        item.setdefault("heartbeatAt", now_iso)
        item["updatedAt"] = now_iso
        self._digital_human_sessions[str(item["sessionId"])] = item
        return {
            "outcome": "created",
            "lease": deepcopy(item),
            "activeSessionCount": len(active) + 1,
            "retryAfterSeconds": 0,
        }

    def drain_expired_digital_human_session_leases(self, *, now_iso: str) -> Dict[str, int]:
        now = self._parse_iso_datetime(now_iso)
        expired_count = 0
        for session_id, lease in list(self._digital_human_sessions.items()):
            if lease.get("status") != "active":
                continue
            if self._parse_iso_datetime(str(lease.get("expiresAt") or "")) > now:
                continue
            expired = deepcopy(lease)
            expired["status"] = "expired"
            expired["expiredAt"] = now_iso
            expired["updatedAt"] = now_iso
            self._digital_human_sessions[session_id] = expired
            expired_count += 1
        return {
            "expiredLeaseCount": expired_count,
            "activeLeaseCount": sum(
                1
                for lease in self._digital_human_sessions.values()
                if lease.get("status") == "active"
            ),
        }

    def heartbeat_digital_human_session_lease(
        self,
        session_id: str,
        *,
        user_id: str,
        device_id: str,
        heartbeat_at_iso: str,
        expires_at_iso: str,
    ) -> Optional[Dict[str, Any]]:
        lease = self._digital_human_sessions.get(session_id)
        if lease is None or lease.get("userId") != user_id or lease.get("deviceId") != device_id:
            return None
        if lease.get("status") != "active":
            return {"outcome": self._inactive_digital_human_outcome(lease), "lease": deepcopy(lease)}
        if self._parse_iso_datetime(str(lease.get("expiresAt") or "")) <= self._parse_iso_datetime(heartbeat_at_iso):
            expired = deepcopy(lease)
            expired["status"] = "expired"
            expired["expiredAt"] = heartbeat_at_iso
            expired["updatedAt"] = heartbeat_at_iso
            self._digital_human_sessions[session_id] = expired
            return {"outcome": "expired", "lease": deepcopy(expired)}

        updated = deepcopy(lease)
        updated["heartbeatAt"] = heartbeat_at_iso
        updated["expiresAt"] = expires_at_iso
        updated["updatedAt"] = heartbeat_at_iso
        self._digital_human_sessions[session_id] = updated
        return {"outcome": "active", "lease": deepcopy(updated)}

    def release_digital_human_session_lease(
        self,
        session_id: str,
        *,
        user_id: str,
        device_id: str,
        released_at_iso: str,
        reason: str,
    ) -> Optional[Dict[str, Any]]:
        lease = self._digital_human_sessions.get(session_id)
        if lease is None or lease.get("userId") != user_id or lease.get("deviceId") != device_id:
            return None
        if lease.get("status") == "released":
            return {"outcome": "alreadyReleased", "lease": deepcopy(lease)}
        if lease.get("status") == "expired":
            return {"outcome": "alreadyExpired", "lease": deepcopy(lease)}

        updated = deepcopy(lease)
        updated["status"] = "released"
        updated["releasedAt"] = released_at_iso
        updated["releaseReason"] = reason
        updated["updatedAt"] = released_at_iso
        self._digital_human_sessions[session_id] = updated
        return {"outcome": "released", "lease": deepcopy(updated)}

    def get_digital_human_session_lease(self, session_id: str) -> Optional[Dict[str, Any]]:
        lease = self._digital_human_sessions.get(session_id)
        return None if lease is None else deepcopy(lease)

    def create_data_export_job(self, job: Mapping[str, Any]) -> Dict[str, Any]:
        record = deepcopy(dict(job))
        job_id = str(record.get("id") or "").strip()
        owner_user_id = str(record.get("ownerUserId") or "").strip()
        export_type = str(record.get("exportType") or "").strip()
        scope_id = str(record.get("scopeId") or "").strip()
        request_key_hash = str(record.get("requestKeyHash") or "").strip()
        if (
            not job_id
            or not owner_user_id
            or not export_type
            or not scope_id
            or len(request_key_hash) != 64
        ):
            raise ValueError("data export job identity is invalid")
        key = (owner_user_id, export_type, scope_id, request_key_hash)
        with self._rights_lock:
            existing_id = self._data_export_job_ids_by_request.get(key)
            if existing_id is not None:
                return {
                    "outcome": "deduplicated",
                    "job": deepcopy(self._data_export_jobs[existing_id]),
                }
            if job_id in self._data_export_jobs:
                raise ValueError("data export job id is already bound")
            self._data_export_jobs[job_id] = record
            self._data_export_job_ids_by_request[key] = job_id
            return {"outcome": "created", "job": deepcopy(record)}

    def get_data_export_job(
        self,
        job_id: str,
        *,
        owner_user_id: str,
        include_artifact: bool = False,
    ) -> Optional[Dict[str, Any]]:
        with self._rights_lock:
            record = self._data_export_jobs.get(str(job_id or ""))
            if record is None or record.get("ownerUserId") != str(owner_user_id or ""):
                return None
            result = deepcopy(record)
        if not include_artifact:
            result.pop("artifact", None)
        return result

    def claim_data_export_job(
        self,
        job_id: str,
        *,
        owner_user_id: str,
        updated_at: str,
    ) -> Dict[str, Any]:
        with self._rights_lock:
            record = self._data_export_jobs.get(str(job_id or ""))
            if record is None or record.get("ownerUserId") != str(owner_user_id or ""):
                return {"outcome": "notFound", "job": None}
            if record["status"] != "queued":
                return {"outcome": "observed", "job": deepcopy(record)}
            record["status"] = "running"
            record["attempt"] = int(record.get("attempt") or 0) + 1
            record["updatedAt"] = str(updated_at)
            return {"outcome": "claimed", "job": deepcopy(record)}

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
        with self._rights_lock:
            record = self._data_export_jobs.get(str(job_id or ""))
            if record is None or record.get("ownerUserId") != str(owner_user_id or ""):
                raise KeyError("data export job not found")
            if record["status"] in {"ready", "partial"}:
                if record.get("artifactHash") != artifact_hash:
                    raise ValueError("completed export job artifact is immutable")
                return {"outcome": "deduplicated", "job": deepcopy(record)}
            if record["status"] != "running":
                raise ValueError("data export job is not running")
            record.update(
                {
                    "status": status,
                    "artifactHash": str(artifact_hash),
                    "artifact": deepcopy(dict(artifact)),
                    "manifest": deepcopy(dict(manifest)),
                    "failureCode": None,
                    "readyAt": str(ready_at),
                    "updatedAt": str(ready_at),
                }
            )
            return {"outcome": "completed", "job": deepcopy(record)}

    def fail_data_export_job(
        self,
        job_id: str,
        *,
        owner_user_id: str,
        failure_code: str,
        updated_at: str,
    ) -> Dict[str, Any]:
        with self._rights_lock:
            record = self._data_export_jobs.get(str(job_id or ""))
            if record is None or record.get("ownerUserId") != str(owner_user_id or ""):
                raise KeyError("data export job not found")
            if record["status"] != "running":
                return {"outcome": "observed", "job": deepcopy(record)}
            record.update(
                {
                    "status": "failed",
                    "artifactHash": None,
                    "artifact": None,
                    "manifest": None,
                    "failureCode": str(failure_code),
                    "readyAt": None,
                    "updatedAt": str(updated_at),
                }
            )
            return {"outcome": "failed", "job": deepcopy(record)}

    def retry_data_export_job(
        self,
        job_id: str,
        *,
        owner_user_id: str,
        updated_at: str,
    ) -> Dict[str, Any]:
        with self._rights_lock:
            record = self._data_export_jobs.get(str(job_id or ""))
            if record is None or record.get("ownerUserId") != str(owner_user_id or ""):
                return {"outcome": "notFound", "job": None}
            if record["status"] != "failed":
                return {"outcome": "observed", "job": deepcopy(record)}
            record.update(
                {
                    "status": "queued",
                    "failureCode": None,
                    "updatedAt": str(updated_at),
                }
            )
            return {"outcome": "queued", "job": deepcopy(record)}

    def expire_data_export_job(
        self,
        job_id: str,
        *,
        owner_user_id: str,
        updated_at: str,
    ) -> Dict[str, Any]:
        with self._rights_lock:
            record = self._data_export_jobs.get(str(job_id or ""))
            if record is None or record.get("ownerUserId") != str(owner_user_id or ""):
                return {"outcome": "notFound", "job": None}
            if record["status"] == "expired":
                return {"outcome": "deduplicated", "job": deepcopy(record)}
            record.update(
                {
                    "status": "expired",
                    "artifactHash": None,
                    "artifact": None,
                    "manifest": None,
                    "failureCode": None,
                    "readyAt": None,
                    "updatedAt": str(updated_at),
                }
            )
            credential = self._data_export_download_credentials.get(str(job_id or ""))
            if credential is not None and credential.get("status") == "active":
                credential["status"] = "revoked"
            return {"outcome": "expired", "job": deepcopy(record)}

    def cancel_data_export_job(
        self,
        job_id: str,
        *,
        owner_user_id: str,
        updated_at: str,
    ) -> Dict[str, Any]:
        with self._rights_lock:
            record = self._data_export_jobs.get(str(job_id or ""))
            if record is None or record.get("ownerUserId") != str(owner_user_id or ""):
                return {"outcome": "notFound", "job": None}
            if record["status"] in {"cancelled", "expired"}:
                return {"outcome": "observed", "job": deepcopy(record)}
            record.update(
                {
                    "status": "cancelled",
                    "artifactHash": None,
                    "artifact": None,
                    "manifest": None,
                    "failureCode": None,
                    "readyAt": None,
                    "updatedAt": str(updated_at),
                }
            )
            credential = self._data_export_download_credentials.get(str(job_id or ""))
            if credential is not None and credential.get("status") == "active":
                credential["status"] = "revoked"
            return {"outcome": "cancelled", "job": deepcopy(record)}

    def issue_data_export_download_credential(
        self,
        *,
        job_id: str,
        owner_user_id: str,
        token_hash: str,
        issued_at: str,
        expires_at: str,
    ) -> Dict[str, Any]:
        with self._rights_lock:
            job = self._data_export_jobs.get(str(job_id or ""))
            if job is None or job.get("ownerUserId") != str(owner_user_id or ""):
                return {"outcome": "notFound", "credential": None}
            previous = self._data_export_download_credentials.get(str(job_id))
            generation = int((previous or {}).get("generation") or 0) + 1
            credential = {
                "jobId": str(job_id),
                "ownerUserId": str(owner_user_id),
                "tokenHash": str(token_hash),
                "status": "active",
                "generation": generation,
                "issuedAt": str(issued_at),
                "expiresAt": str(expires_at),
                "consumedAt": None,
            }
            self._data_export_download_credentials[str(job_id)] = credential
            return {"outcome": "issued", "credential": deepcopy(credential)}

    def consume_data_export_download_credential(
        self,
        *,
        job_id: str,
        owner_user_id: str,
        token_hash: str,
        consumed_at: str,
    ) -> Dict[str, Any]:
        with self._rights_lock:
            credential = self._data_export_download_credentials.get(str(job_id or ""))
            if credential is None or credential.get("ownerUserId") != str(owner_user_id or ""):
                return {"outcome": "invalid", "credential": None}
            account = self._users.get(str(owner_user_id or ""))
            if account is None or str(account.get("deletionState") or "active") != "active":
                return {"outcome": "invalid", "credential": None}
            if credential.get("status") != "active" or credential.get("tokenHash") != token_hash:
                return {"outcome": "invalid", "credential": None}
            if str(credential.get("expiresAt") or "") <= str(consumed_at):
                credential["status"] = "expired"
                return {"outcome": "expired", "credential": deepcopy(credential)}
            credential["status"] = "consumed"
            credential["consumedAt"] = str(consumed_at)
            return {"outcome": "consumed", "credential": deepcopy(credential)}

    def create_rights_request(self, request: DataRightsRequest) -> Dict[str, Any]:
        if not isinstance(request, DataRightsRequest):
            raise TypeError("rights request contract is required")
        record = {
            "id": request.request_id,
            "subjectHash": request.subject_hash,
            "commandIdHash": request.command_id_hash,
            "payloadHash": request.payload_hash,
            "identityProofHash": request.identity_proof_hash,
            "action": request.action,
            "scopeHash": request.scope_hash,
            "status": request.status,
            "contractVersion": 1,
            "createdAt": request.created_at,
            "updatedAt": request.updated_at,
        }
        key = (request.subject_hash, request.command_id_hash)
        with self._rights_lock:
            existing_id = self._rights_request_ids_by_command.get(key)
            if existing_id is not None:
                existing = self._rights_requests[existing_id]
                if existing["payloadHash"] != request.payload_hash:
                    raise DataRightsCommandConflict(
                        "commandId cannot be reused with a different payload"
                    )
                return {"outcome": "deduplicated", "request": deepcopy(existing)}
            if request.request_id in self._rights_requests:
                existing = self._rights_requests[request.request_id]
                if existing != record:
                    raise DataRightsCommandConflict("request id is already bound")
                return {"outcome": "deduplicated", "request": deepcopy(existing)}
            self._rights_requests[request.request_id] = record
            self._rights_request_ids_by_command[key] = request.request_id
            return {"outcome": "created", "request": deepcopy(record)}

    def get_rights_request(self, request_id: str) -> Optional[Dict[str, Any]]:
        with self._rights_lock:
            request = self._rights_requests.get(str(request_id or ""))
            return None if request is None else deepcopy(request)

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
        normalized_module = str(module_id or "").strip()
        normalized_resource = str(resource_type or "").strip()
        if not normalized_module or not normalized_resource:
            raise ValueError("module_id and resource_type are required")
        timestamp = updated_at or self._now()
        key = (str(request_id), normalized_module, normalized_resource)
        with self._rights_lock:
            request = self._rights_requests.get(str(request_id))
            if request is None:
                raise KeyError("rights request not found")
            existing = self._rights_executions.get(key)
            if existing is not None and existing["executionIdHash"] == execution_id_hash:
                if any(
                    existing.get(field) != value
                    for field, value in (
                        ("outcome", normalized_outcome),
                        ("evidenceIdHash", evidence_id_hash),
                    )
                ):
                    raise DataRightsExecutionConflict(
                        "execution id cannot be reused with different execution data"
                    )
                return {
                    "outcome": "deduplicated",
                    "request": deepcopy(request),
                    "execution": deepcopy(existing),
                }
            attempt = int(existing.get("attempt") or 0) + 1 if existing else 1
            execution = {
                "id": f"rx_{request_id}_{normalized_module}_{attempt}",
                "requestId": str(request_id),
                "moduleId": normalized_module,
                "resourceType": normalized_resource,
                "executionIdHash": execution_id_hash,
                "outcome": normalized_outcome,
                "attempt": attempt,
                "evidenceIdHash": evidence_id_hash,
                "updatedAt": timestamp,
            }
            self._rights_executions[key] = execution
            outcomes = [
                item["outcome"]
                for item in self._rights_executions.values()
                if item["requestId"] == str(request_id)
            ]
            request["status"] = aggregate_data_rights_status(outcomes)
            request["updatedAt"] = timestamp
            return {
                "outcome": "updated" if existing else "recorded",
                "request": deepcopy(request),
                "execution": deepcopy(execution),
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
        record = {
            "id": str(receipt_id),
            "requestId": str(request_id),
            "executionIdHash": str(execution_id_hash),
            "moduleId": str(module_id),
            "resourceScopeHash": str(resource_scope_hash),
            "outcome": str(outcome),
            "receiptHash": str(receipt_hash),
            "evidenceEventIdHash": evidence_event_id_hash,
            "createdAt": created_at or self._now(),
            "retentionUntil": retention_until,
        }
        with self._rights_lock:
            if str(request_id) not in self._rights_requests:
                raise KeyError("rights request not found")
            existing = self._rights_receipts.get(str(receipt_id))
            if existing is not None:
                if existing != record:
                    raise ValueError("resource deletion receipt is append-only")
                return {"outcome": "deduplicated", "receipt": deepcopy(existing)}
            self._rights_receipts[str(receipt_id)] = record
            return {"outcome": "appended", "receipt": deepcopy(record)}

    def record_rights_external_effect_receipt(
        self,
        receipt: DataRightsExternalEffectReceipt,
    ) -> Dict[str, Any]:
        """Append one hash-only external-effect observation for a rights request."""

        if not isinstance(receipt, DataRightsExternalEffectReceipt):
            raise TypeError("external effect receipt contract is required")
        record = receipt.persistence_payload()
        with self._rights_lock:
            request = self._rights_requests.get(receipt.request_id)
            if request is None:
                raise KeyError("rights request not found")
            if str(request.get("subjectHash") or "") != receipt.owner_subject_hash:
                raise ValueError("external effect receipt owner does not match rights request")
            existing = self._rights_external_effect_receipts.get(receipt.receipt_id)
            if existing is not None:
                persisted_receipt = receipt_from_persistence(existing)
                if persisted_receipt.observation_hash != receipt.observation_hash:
                    raise ValueError("external effect receipt is append-only")
                return {
                    "outcome": "deduplicated",
                    "receipt": persisted_receipt.projection_observation(),
                }
            self._rights_external_effect_receipts[receipt.receipt_id] = record
            return {"outcome": "appended", "receipt": receipt.projection_observation()}

    def list_rights_external_effect_receipts(self, request_id: str) -> List[Dict[str, Any]]:
        """Return internal, value-minimized observations for one rights request."""

        normalized_request_id = str(request_id or "").strip()
        with self._rights_lock:
            records = [
                deepcopy(record)
                for record in self._rights_external_effect_receipts.values()
                if record["requestId"] == normalized_request_id
            ]
        records.sort(key=lambda record: (record["observedAt"], record["id"]))
        # Rehydrate to defend the projection boundary against an invalid store row.
        return [receipt_from_persistence(record).projection_observation() for record in records]

    def summarize_rights_external_effect_reconciliation(
        self,
        *,
        domains: Optional[Iterable[str]] = None,
    ) -> Dict[str, Any]:
        """Return current value-free cleanup health across logical effects."""

        normalized_domains = (
            None
            if domains is None
            else {str(domain or "").strip() for domain in domains}
        )
        with self._rights_lock:
            latest: Dict[Tuple[str, str], Dict[str, Any]] = {}
            for record in self._rights_external_effect_receipts.values():
                if (
                    normalized_domains is not None
                    and str(record.get("domain") or "") not in normalized_domains
                ):
                    continue
                key = (
                    str(record.get("requestId") or ""),
                    str(record.get("effectIdentityHash") or ""),
                )
                existing = latest.get(key)
                ordering = (
                    str(record.get("observedAt") or ""),
                    str(record.get("id") or ""),
                )
                existing_ordering = (
                    str((existing or {}).get("observedAt") or ""),
                    str((existing or {}).get("id") or ""),
                )
                if existing is None or ordering > existing_ordering:
                    latest[key] = record
        state_counts: Dict[str, int] = {}
        for record in latest.values():
            state = str(record.get("state") or "unknown")
            state_counts[state] = state_counts.get(state, 0) + 1
        anomaly_count = sum(
            count
            for state, count in state_counts.items()
            if state in {"failed", "unknown"}
        )
        return {
            "healthy": anomaly_count == 0,
            "effectCount": len(latest),
            "anomalyCount": anomaly_count,
            "stateCounts": dict(sorted(state_counts.items())),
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
        record = {
            "id": str(event_id),
            "requestId": normalized_request_id,
            "userId": normalized_user_id,
            "eventType": "RightsAccessRevoked",
            "authEpoch": int(auth_epoch),
            "providerCapabilityState": provider_capability_state,
            "status": "pending",
            "sessionRevocation": {
                "scope": str(session_revocation.get("scope") or ""),
                "revocationReceiptId": str(session_revocation.get("revocationReceiptId") or ""),
                "revokedFamilyCount": int(session_revocation.get("revokedFamilyCount") or 0),
                "revokedSessionCount": int(session_revocation.get("revokedSessionCount") or 0),
            },
            "delegatedGrantRevocation": {
                "revokedGrantCount": int(delegated_grant_revocation.get("revokedGrantCount") or 0),
            },
            "createdAt": created_at or self._now(),
        }
        key = (normalized_request_id, "RightsAccessRevoked")
        with self._rights_lock:
            if normalized_request_id not in self._rights_requests:
                raise KeyError("rights request not found")
            existing = self._rights_access_revocation_outbox.get(key)
            if existing is not None:
                if any(
                    existing.get(field) != record.get(field)
                    for field in (
                        "id",
                        "userId",
                        "authEpoch",
                        "providerCapabilityState",
                    )
                ):
                    raise ValueError("rights access revocation outbox is immutable")
                return {"outcome": "deduplicated", "event": deepcopy(existing)}
            self._rights_access_revocation_outbox[key] = record
            return {"outcome": "recorded", "event": deepcopy(record)}

    def list_rights_access_revocation_outbox(self, request_id: str) -> List[Dict[str, Any]]:
        normalized_request_id = str(request_id or "").strip()
        with self._rights_lock:
            records = [
                deepcopy(record)
                for (candidate_request_id, _), record in self._rights_access_revocation_outbox.items()
                if candidate_request_id == normalized_request_id
            ]
        records.sort(key=lambda record: (record["createdAt"], record["id"]))
        return records

    def summarize_rights_request(self, request_id: str) -> Optional[Dict[str, Any]]:
        with self._rights_lock:
            request = self._rights_requests.get(str(request_id or ""))
            if request is None:
                return None
            executions = [
                deepcopy(item)
                for item in self._rights_executions.values()
                if item["requestId"] == str(request_id)
            ]
            executions.sort(key=lambda item: (item["moduleId"], item["resourceType"]))
            receipts = [
                deepcopy(item)
                for item in self._rights_receipts.values()
                if item["requestId"] == str(request_id)
            ]
            receipts.sort(key=lambda item: (item["createdAt"], item["id"]))
            return {
                "request": deepcopy(request),
                "executions": executions,
                "receipts": receipts,
            }

    def upsert_user(self, phone: str, nickname: str) -> Dict[str, Any]:
        user_id = stable_user_id(phone)
        self._require_registration_seat(user_id)
        with self._auth_lock:
            existing = self._users.get(user_id, {})
            guard_account_upsert(existing)
            user = {
                "id": user_id,
                "phone": phone,
                "nickname": nickname or "寻梦环游用户",
                "updatedAt": self._now(),
            }
            if existing.get("restoreCount") is not None:
                user["restoreCount"] = int(existing.get("restoreCount") or 0)
            user.setdefault("restoreCount", 0)
            user["deletionState"] = "active"
            user["accessState"] = "active"
            user["authEpoch"] = int(existing.get("authEpoch") or 0)
            user["providerCapabilityState"] = str(
                existing.get("providerCapabilityState") or "enabled"
            )
            self._users[user_id] = user
            return deepcopy(user)

    def get_user(self, user_id: str) -> Optional[Dict[str, Any]]:
        user = self._users.get(user_id)
        return None if user is None else deepcopy(user)

    def soft_delete_user(
        self,
        user_id: str,
        *,
        phone: str,
        requested_at_iso: Optional[str] = None,
        deletion_request_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        user = self._users.get(user_id)
        if user is None:
            return None
        if user.get("deletionState") == "purged":
            return None
        if self._normalized_phone(user.get("phone", "")) != self._normalized_phone(phone):
            return None

        if (
            user.get("deletionState") == "softDeleted"
            and user.get("accessState") == "suspended_restorable"
        ):
            return deepcopy(user)

        requested_at = self._parse_iso_datetime(requested_at_iso) if requested_at_iso else datetime.now(timezone.utc)
        deleted_at = requested_at.isoformat()
        purge_after = (requested_at + self._account_delete_retention_delta()).isoformat()
        item = deepcopy(user)
        item["deletionState"] = "softDeleted"
        item["accessState"] = "suspended_restorable"
        item["authEpoch"] = int(item.get("authEpoch") or 0) + 1
        item["providerCapabilityState"] = "revoked"
        item["deletedAt"] = deleted_at
        item["purgeAfter"] = purge_after
        item["restoreDeadline"] = purge_after
        item["retentionDays"] = 30
        item["dataExportSupported"] = True
        item["dataExportState"] = "availableBeforeDeletionOnly"
        item["restoreLimit"] = 1
        item["restoreCount"] = int(item.get("restoreCount") or 0)
        item.setdefault("retentionHolds", [])
        if deletion_request_id:
            item["deletionRequestId"] = str(deletion_request_id)
        item["updatedAt"] = self._now()
        self._users[user_id] = item
        return deepcopy(item)

    def restore_user(
        self,
        user_id: str,
        *,
        phone: str,
        nickname: str = "",
        restored_at_iso: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        with self._auth_lock:
            user = self._users.get(user_id)
            if user is None:
                return None
            if self._normalized_phone(user.get("phone", "")) != self._normalized_phone(phone):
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
            self._users[user_id] = item
            return deepcopy(item)

    def purge_expired_deleted_users(self, cutoff_iso: str) -> List[Dict[str, Any]]:
        with self._auth_lock:
            return self._purge_expired_deleted_users_locked(cutoff_iso)

    def _terminal_account_cleanup_counts_locked(self, user_id: str) -> Dict[str, int]:
        relationship_ids = {
            relationship_id
            for relationship_id, relationship in self._family_relationships.items()
            if user_id in {
                relationship.get("ownerSubjectId"),
                relationship.get("memberSubjectId"),
            }
        }
        grant_ids = {
            grant_id
            for grant_id, grant in self._access_grants.items()
            if grant.get("relationshipId") in relationship_ids
            or user_id in {
                grant.get("grantorSubjectId"),
                grant.get("granteeSubjectId"),
            }
        }
        counts = {
            "profile": int(user_id in self._profiles),
            "passwordCredential": int(user_id in self._password_credentials),
            "knowledgeSnapshot": int(user_id in self._kb_snapshots),
            "knowledgeChange": len(self._kb_changes.get(user_id, [])),
            "knowledgeReceipt": len(self._kb_operation_receipts.get(user_id, {})),
            "knowledgeFeedState": int(user_id in self._kb_change_feed_minimum_since_revisions),
            "memory": len(self._memories.get(user_id, [])),
            "archive": len(self._archive_items.get(user_id, [])),
            "mailbox": len(self._mailbox_letters.get(user_id, [])),
            "familyMember": len(self._family_members.get(user_id, [])),
            "familyRelationship": len(relationship_ids),
            "accessGrant": len(grant_ids),
            "grantEvent": sum(len(self._grant_events.get(grant_id, [])) for grant_id in grant_ids),
            "care": len(self._care_snapshots.get(user_id, [])),
            "echo": len(self._echo_delayed_replies.get(user_id, [])),
            "echoDelayedReplyAnswer": len(self._echo_delayed_reply_answers.get(user_id, [])),
            "pushToken": len(self._push_device_tokens.get(user_id, [])),
            "voiceProfile": len(self._voice_profiles.get(user_id, [])),
            "voiceCloneSlotRetired": sum(
                1
                for slot in self._voice_clone_slots.values()
                if slot.get("userId") == user_id
                and slot.get("status") not in {"retired", "deleted"}
            ),
            "digitalHumanSession": sum(
                1
                for lease in self._digital_human_sessions.values()
                if lease.get("userId") == user_id
            ),
            "authSession": sum(
                1
                for session in self._auth_sessions.values()
                if session.get("userId") == user_id
            ),
            "authTokenFamily": sum(
                1
                for family in self._auth_token_families.values()
                if family.get("userId") == user_id
            ),
            "authSessionEvent": sum(
                1
                for event in self._auth_session_events.values()
                if event.get("userId") == user_id
            ),
            "realtimeVoiceSessionTicket": sum(
                1
                for ticket in self._realtime_voice_session_tickets.values()
                if ticket.get("userId") == user_id
            ),
        }
        counts.update(self.owner_truth_data_rights_counts(user_id))
        return counts

    def _purge_expired_deleted_users_locked(self, cutoff_iso: str) -> List[Dict[str, Any]]:
        cutoff = self._parse_iso_datetime(cutoff_iso)
        purged: List[Dict[str, Any]] = []
        for user_id, user in list(self._users.items()):
            if account_purge_block_reason(user, cutoff) is not None:
                continue
            cleanup_counts = self._terminal_account_cleanup_counts_locked(user_id)
            receipt = build_account_purge_receipt(
                user_id=user_id,
                account=user,
                purged_at=cutoff,
            )
            existing_receipt = self._account_purge_receipts.get(receipt["subjectHash"])
            if existing_receipt is not None and existing_receipt != receipt:
                raise ValueError("account purge receipt is append-only")
            self._account_purge_receipts.setdefault(
                receipt["subjectHash"],
                deepcopy(receipt),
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
            self._users[user_id] = tombstone
            self._profiles.pop(user_id, None)
            self._password_credentials.pop(user_id, None)
            self._kb_snapshots.pop(user_id, None)
            self._kb_changes.pop(user_id, None)
            self._kb_change_feed_minimum_since_revisions.pop(user_id, None)
            self._kb_operation_receipts.pop(user_id, None)
            self._memories.pop(user_id, None)
            self._archive_items.pop(user_id, None)
            self._mailbox_letters.pop(user_id, None)
            self._family_members.pop(user_id, None)
            purged_relationship_ids = {
                relationship_id
                for relationship_id, relationship in self._family_relationships.items()
                if user_id in {
                    relationship.get("ownerSubjectId"),
                    relationship.get("memberSubjectId"),
                }
            }
            purged_grant_ids = {
                grant_id
                for grant_id, grant in self._access_grants.items()
                if grant.get("relationshipId") in purged_relationship_ids
                or user_id in {
                    grant.get("grantorSubjectId"),
                    grant.get("granteeSubjectId"),
                }
            }
            for grant_id in purged_grant_ids:
                self._access_grants.pop(grant_id, None)
                self._grant_events.pop(grant_id, None)
            for relationship_id in purged_relationship_ids:
                self._family_relationships.pop(relationship_id, None)
            self._care_snapshots.pop(user_id, None)
            self._echo_delayed_replies.pop(user_id, None)
            self._echo_delayed_reply_answers.pop(user_id, None)
            self._push_device_tokens.pop(user_id, None)
            self._digital_human_sessions = {
                session_id: lease
                for session_id, lease in self._digital_human_sessions.items()
                if lease.get("userId") != user_id
            }
            self._auth_sessions = {
                session_id: session
                for session_id, session in self._auth_sessions.items()
                if session.get("userId") != user_id
            }
            purged_family_ids = {
                family_id
                for family_id, family in self._auth_token_families.items()
                if family.get("userId") == user_id
            }
            self._auth_token_families = {
                family_id: family
                for family_id, family in self._auth_token_families.items()
                if family_id not in purged_family_ids
            }
            self._auth_session_events = {
                event_id: event
                for event_id, event in self._auth_session_events.items()
                if event.get("userId") != user_id
            }
            self._realtime_voice_session_tickets = {
                ticket_id: ticket
                for ticket_id, ticket in self._realtime_voice_session_tickets.items()
                if ticket.get("userId") != user_id
            }
            for slot in self._voice_clone_slots.values():
                if slot.get("userId") != user_id:
                    continue
                slot["status"] = "retired"
                slot["updatedAt"] = cutoff.isoformat()
            self._voice_profiles.pop(user_id, None)
            record_terminal_cleanup_plan(
                self,
                request_id=str(user.get("deletionRequestId") or ""),
                terminal_purge_receipt_id=str(receipt["id"]),
                updated_at=cutoff.isoformat(),
                resource_counts=cleanup_counts,
                retention_until=None,
            )
            purged.append(deepcopy(tombstone))
        return purged

    def get_account_purge_receipt(self, user_id: str) -> Optional[Dict[str, Any]]:
        receipt = self._account_purge_receipts.get(account_purge_subject_hash(user_id))
        return None if receipt is None else deepcopy(receipt)

    def save_profile(self, user_id: str, profile: Dict[str, Any]) -> Dict[str, Any]:
        with self._profile_lock:
            item = deepcopy(profile)
            previous = self._profiles.get(user_id, {})
            if "avatar" in previous:
                item["avatar"] = deepcopy(previous["avatar"])
            item["userId"] = user_id
            item["updatedAt"] = self._now()
            self._profiles[user_id] = item
            return deepcopy(item)

    def save_profile_avatar(self, user_id: str, avatar: Dict[str, Any]) -> Dict[str, Any]:
        with self._profile_lock:
            item = deepcopy(self._profiles.get(user_id, {}))
            item.update(userId=user_id, avatar=deepcopy(avatar), updatedAt=self._now())
            self._profiles[user_id] = item
            return deepcopy(item)

    def get_profile(self, user_id: str) -> Optional[Dict[str, Any]]:
        with self._profile_lock:
            profile = self._profiles.get(user_id)
            return None if profile is None else deepcopy(profile)

    def save_password_credential(self, user_id: str, credential: Dict[str, Any]) -> Dict[str, Any]:
        item = deepcopy(credential)
        item["userId"] = user_id
        item["updatedAt"] = self._now()
        self._password_credentials[user_id] = item
        return deepcopy(item)

    def get_password_credential(self, user_id: str) -> Optional[Dict[str, Any]]:
        credential = self._password_credentials.get(user_id)
        return None if credential is None else deepcopy(credential)

    def get_password_login_state(
        self,
        *,
        target_hash_key_version: str,
        target_hash: str,
    ) -> Optional[Dict[str, Any]]:
        item = self._password_login_states.get(
            (target_hash_key_version, target_hash)
        )
        return None if item is None else deepcopy(item)

    def record_password_login_failure(
        self,
        *,
        target_hash_key_version: str,
        target_hash: str,
        attempted_at_iso: str,
        max_attempts: int,
        locked_until_iso: str,
    ) -> Dict[str, Any]:
        key = (target_hash_key_version, target_hash)
        current = deepcopy(self._password_login_states.get(key) or {})
        failed_attempts = int(current.get("failedAttempts") or 0) + 1
        current.update(
            {
                "targetHashKeyVersion": target_hash_key_version,
                "targetHash": target_hash,
                "failedAttempts": failed_attempts,
                "lastFailedAt": attempted_at_iso,
                "lockedUntil": (
                    locked_until_iso if failed_attempts >= max_attempts else None
                ),
                "updatedAt": attempted_at_iso,
            }
        )
        self._password_login_states[key] = current
        return deepcopy(current)

    def clear_password_login_state(
        self,
        *,
        target_hash_key_version: str,
        target_hash: str,
    ) -> None:
        self._password_login_states.pop(
            (target_hash_key_version, target_hash),
            None,
        )

    def save_password_action_grant(self, grant: Dict[str, Any]) -> Dict[str, Any]:
        item = deepcopy(grant)
        token_hash = str(item.get("tokenHash") or "").strip()
        if not token_hash:
            raise ValueError("password action token hash is required")
        self._password_action_grants[token_hash] = item
        return deepcopy(item)

    def consume_password_action_grant(
        self,
        *,
        token_hash: str,
        purpose: str,
        consumed_at_iso: str,
    ) -> Dict[str, Any]:
        item = self._password_action_grants.get(token_hash)
        if item is None or str(item.get("purpose") or "") != purpose:
            return {"outcome": "invalid"}
        if str(item.get("status") or "") != "active":
            return {"outcome": "consumed"}
        consumed_at = self._parse_iso_datetime(consumed_at_iso)
        if self._parse_iso_datetime(str(item.get("expiresAt") or "")) <= consumed_at:
            item["status"] = "expired"
            item["updatedAt"] = consumed_at_iso
            return {"outcome": "expired"}
        item["status"] = "consumed"
        item["consumedAt"] = consumed_at_iso
        item["updatedAt"] = consumed_at_iso
        return {"outcome": "consumedNow", "grant": deepcopy(item)}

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
        with self._kb_lock:
            self._kb_change_feed_minimum_since_revisions.setdefault(user_id, 0)
            receipt = self._kb_operation_receipts.get(user_id, {}).get(operation_id)
            if receipt is not None:
                verify_knowledge_operation_receipt(
                    receipt,
                    operation_kind=operation_kind,
                    payload_hash=payload_hash,
                )
                result = self._rebuild_kb_operation_receipt_locked(
                    user_id,
                    operation_id,
                    receipt["result"],
                )
                result["duplicate"] = True
                result["operationPayloadVerified"] = True
                return result

            changes = self._kb_changes.setdefault(user_id, [])
            existing = next((item for item in changes if item["operationId"] == operation_id), None)
            if existing is not None:
                stored_mutation = existing.get("mutation")
                return {
                    "userId": user_id,
                    "graph": deepcopy(existing["graph"]),
                    "revision": existing["revision"],
                    "updatedAt": existing["createdAt"],
                    "operationId": operation_id,
                    "duplicate": True,
                    "operationPayloadVerified": False,
                    "mutationSchemaVersion": 2 if stored_mutation is not None else 1,
                    "mutation": deepcopy(stored_mutation),
                }

            current = self._kb_snapshots.get(user_id)
            current_revision = int((current or {}).get("revision") or 0)
            if base_revision is not None and base_revision != current_revision:
                if allow_revision_noop and current is not None:
                    result = {
                        **deepcopy(current),
                        "operationId": operation_id,
                        "duplicate": False,
                        "operationPayloadVerified": True,
                        "mutationSchemaVersion": 1,
                        "mutation": None,
                        "compatibilityNoOp": True,
                    }
                    if record_compatibility_noop_receipt:
                        self._store_kb_operation_receipt_locked(
                            user_id,
                            operation_id,
                            operation_kind,
                            schema_version,
                            payload_hash,
                            result,
                            governance_summary=receipt_governance_summary,
                        )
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
            updated_at = self._now()
            snapshot = {
                "userId": user_id,
                "graph": deepcopy(next_graph),
                "revision": revision,
                "updatedAt": updated_at,
            }
            change = {
                "revision": revision,
                "operationId": operation_id,
                "graph": deepcopy(next_graph),
                "createdAt": updated_at,
                "mutationSchemaVersion": 2 if normalized_mutation is not None else 1,
                "mutation": deepcopy(normalized_mutation),
            }
            result = {
                **deepcopy(snapshot),
                "operationId": operation_id,
                "duplicate": False,
                "operationPayloadVerified": True,
                "mutationSchemaVersion": change["mutationSchemaVersion"],
                "mutation": deepcopy(normalized_mutation),
            }
            self._kb_snapshots[user_id] = snapshot
            changes.append(change)
            self._store_kb_operation_receipt_locked(
                user_id,
                operation_id,
                operation_kind,
                schema_version,
                payload_hash,
                result,
                governance_summary=receipt_governance_summary,
            )
            return result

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
        with self._kb_lock:
            receipt = self._kb_operation_receipts.get(user_id, {}).get(operation_id)
            if receipt is not None:
                verify_knowledge_operation_receipt(
                    receipt,
                    operation_kind=operation_kind,
                    payload_hash=payload_hash,
                )
                result = self._rebuild_kb_operation_receipt_locked(
                    user_id,
                    operation_id,
                    receipt["result"],
                )
                result["duplicate"] = True
                result["operationPayloadVerified"] = True
                return result
            existing = next(
                (
                    item
                    for item in self._kb_changes.get(user_id, [])
                    if item["operationId"] == operation_id
                ),
                None,
            )
            if existing is None:
                return None
            stored_mutation = existing.get("mutation")
            return {
                "userId": user_id,
                "graph": deepcopy(existing["graph"]),
                "revision": existing["revision"],
                "updatedAt": existing["createdAt"],
                "operationId": operation_id,
                "duplicate": True,
                "operationPayloadVerified": False,
                "mutationSchemaVersion": 2 if stored_mutation is not None else 1,
                "mutation": deepcopy(stored_mutation),
            }

    def _store_kb_operation_receipt_locked(
        self,
        user_id: str,
        operation_id: str,
        operation_kind: str,
        schema_version: int,
        payload_hash: str,
        result: Dict[str, Any],
        *,
        governance_summary: Optional[Dict[str, Any]] = None,
    ) -> None:
        self._kb_operation_receipts.setdefault(user_id, {})[operation_id] = {
            "operationKind": operation_kind,
            "schemaVersion": schema_version,
            "payloadHash": payload_hash,
            "result": compact_knowledge_operation_receipt_result(
                result,
                operation_id=operation_id,
                operation_kind=operation_kind,
                governance_summary=governance_summary,
            ),
        }

    def _rebuild_kb_operation_receipt_locked(
        self,
        user_id: str,
        operation_id: str,
        receipt_result: Dict[str, Any],
    ) -> Dict[str, Any]:
        if not is_compact_knowledge_operation_receipt_result(receipt_result):
            return deepcopy(receipt_result)
        change = next(
            (
                item
                for item in self._kb_changes.get(user_id, [])
                if item.get("operationId") == operation_id
            ),
            None,
        )
        snapshot = self._kb_snapshots.get(user_id)
        return rebuild_compact_knowledge_operation_result(
            receipt_result,
            user_id=user_id,
            operation_id=operation_id,
            change=None if change is None else deepcopy(change),
            snapshot=None if snapshot is None else deepcopy(snapshot),
        )

    def get_kb_snapshot(self, user_id: str) -> Optional[Dict[str, Any]]:
        with self._kb_lock:
            snapshot = self._kb_snapshots.get(user_id)
            if snapshot is None:
                return None
            return deepcopy(snapshot["graph"])

    def get_kb_snapshot_record(self, user_id: str) -> Optional[Dict[str, Any]]:
        with self._kb_lock:
            snapshot = self._kb_snapshots.get(user_id)
            return None if snapshot is None else deepcopy(snapshot)

    def list_kb_changes(
        self,
        user_id: str,
        since_revision: int,
        through_revision: Optional[int] = None,
        limit: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        with self._kb_lock:
            return self._list_kb_changes_locked(
                user_id,
                since_revision,
                through_revision=through_revision,
                limit=limit,
            )

    def get_kb_change_page(
        self,
        user_id: str,
        since_revision: int,
        through_revision: Optional[int] = None,
        limit: Optional[int] = None,
    ) -> Dict[str, Any]:
        with self._kb_lock:
            snapshot = self._kb_snapshots.get(user_id)
            return {
                "currentRevision": int((snapshot or {}).get("revision") or 0),
                "minimumSinceRevision": int(
                    self._kb_change_feed_minimum_since_revisions.get(user_id, 0)
                ),
                "changes": self._list_kb_changes_locked(
                    user_id,
                    since_revision,
                    through_revision=through_revision,
                    limit=limit,
                ),
            }

    def _list_kb_changes_locked(
        self,
        user_id: str,
        since_revision: int,
        *,
        through_revision: Optional[int],
        limit: Optional[int],
    ) -> List[Dict[str, Any]]:
        changes = []
        stored_changes = sorted(
            self._kb_changes.get(user_id, []),
            key=lambda item: int(item.get("revision") or 0),
        )
        for stored in stored_changes:
            revision = int(stored.get("revision") or 0)
            if revision <= since_revision:
                continue
            if through_revision is not None and revision > through_revision:
                continue
            item = deepcopy(stored)
            item.setdefault(
                "mutationSchemaVersion",
                2 if item.get("mutation") is not None else 1,
            )
            item.setdefault("mutation", None)
            changes.append(item)
            if limit is not None and len(changes) >= limit:
                break
        return changes

    def add_memory(self, user_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        item = deepcopy(payload)
        item.setdefault("id", self._new_resource_id("memory"))
        item["userId"] = user_id
        item["createdAt"] = self._now()
        self._assert_resource_owner(self._memories, user_id, str(item["id"]))
        self._memories.setdefault(user_id, []).insert(0, item)
        return deepcopy(item)

    def list_memories(self, user_id: str) -> List[Dict[str, Any]]:
        return deepcopy(self._memories.get(user_id, []))

    def resolve_resource_authority(
        self,
        resource_type: str,
        resource_id: str,
    ) -> Optional[Dict[str, Any]]:
        if resource_type == "digitalHumanSession":
            item = self._digital_human_sessions.get(resource_id)
            if item is None:
                return None
            user_id = str(item.get("userId") or "")
            return {
                "resourceType": resource_type,
                "resourceId": resource_id,
                "vaultId": user_id,
                "ownerSubjectId": user_id,
                "rowVersion": int(item.get("resourceVersion") or 1),
                "authorityState": str(item.get("authorityState") or "active"),
            }
        collections = {
            "archiveItem": self._archive_items,
            "familyMember": self._family_members,
            "mailboxLetter": self._mailbox_letters,
            "voiceProfile": self._voice_profiles,
        }
        resources = collections.get(resource_type)
        if resources is None:
            raise ValueError(f"unsupported resource type: {resource_type}")
        for user_id, items in resources.items():
            for item in items:
                item_id = str(item.get("id") or item.get("sessionId") or item.get("voiceProfileId") or "")
                if item_id != resource_id:
                    continue
                return {
                    "resourceType": resource_type,
                    "resourceId": resource_id,
                    "vaultId": user_id,
                    "ownerSubjectId": user_id,
                    "rowVersion": int(item.get("resourceVersion") or 1),
                    "authorityState": str(item.get("authorityState") or "active"),
                }
        return None

    def add_archive_item(self, user_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        item = deepcopy(payload)
        item.setdefault("id", self._new_resource_id("archive"))
        item["userId"] = user_id
        with self._archive_lock:
            conflicting_owner = next(
                (
                    owner_id
                    for owner_id, owner_items in self._archive_items.items()
                    if owner_id != user_id
                    and any(entry.get("id") == item["id"] for entry in owner_items)
                ),
                None,
            )
            if conflicting_owner is not None:
                raise ArchiveItemOwnershipConflict("archive item id belongs to another owner")
            items = self._archive_items.setdefault(user_id, [])
            existing = next((entry for entry in items if entry.get("id") == item["id"]), None)
            if existing is not None:
                item.setdefault("createdAt", existing.get("createdAt") or self._now())
            else:
                item.setdefault("createdAt", self._now())
            item.setdefault("updatedAt", self._now())
            items[:] = [entry for entry in items if entry.get("id") != item["id"]]
            items.insert(0, item)
            return deepcopy(item)

    def create_owner_truth_source(
        self,
        record: OwnerTruthSourceWriteRecord,
    ) -> OwnerTruthSourceCommandResult:
        if not isinstance(record, OwnerTruthSourceWriteRecord):
            raise TypeError("owner truth source write record is required")
        receipt_key = (record.vault_id, record.command_id_hash)
        source_key = (record.vault_id, record.source_id)
        with self._owner_truth_lock:
            vault = self._owner_truth_vaults.get(record.vault_id)
            if vault is None:
                vault = {
                    "vaultId": record.vault_id,
                    "ownerSubjectId": record.owner_subject_id,
                    "authorityEpoch": 0,
                }
                self._owner_truth_vaults[record.vault_id] = vault
            elif vault["ownerSubjectId"] != record.owner_subject_id:
                raise OwnerTruthSourceCommandConflict("vault owner does not match command owner")

            existing_receipt = self._owner_truth_source_receipts.get(receipt_key)
            if existing_receipt is not None:
                if any(
                    existing_receipt[key] != expected
                    for key, expected in (
                        ("payloadHash", record.payload_hash),
                        ("sourceId", record.source_id),
                        ("expectedVersion", record.expected_version),
                        ("actorSubjectId", record.actor_subject_id),
                    )
                ):
                    raise OwnerTruthSourceCommandConflict(
                        "commandId cannot be reused with a different source payload"
                    )
                source = self._owner_truth_sources[source_key]
                return OwnerTruthSourceCommandResult(
                    outcome="deduplicated",
                    receipt_id=existing_receipt["id"],
                    source_id=record.source_id,
                    source_version=int(source["sourceVersion"]),
                    authority_epoch=int(source["authorityEpoch"]),
                    content_hash=str(source["contentHash"]),
                )

            if (
                record.expected_authority_epoch is not None
                and record.expected_authority_epoch != int(vault["authorityEpoch"])
            ):
                raise OwnerTruthSourceAuthorityEpochConflict(
                    expected_epoch=record.expected_authority_epoch,
                    current_epoch=int(vault["authorityEpoch"]),
                )

            if record.expected_version != 0:
                raise OwnerTruthSourceVersionConflict(
                    expected_version=record.expected_version,
                    current_version=0,
                )
            if source_key in self._owner_truth_sources:
                raise OwnerTruthSourceCommandConflict("sourceId already exists without this command receipt")

            source = {
                "id": record.source_id,
                "vaultId": record.vault_id,
                "ownerSubjectId": record.owner_subject_id,
                "sourceKind": record.source_kind.value,
                "state": "active",
                "sourceVersion": 1,
                "contentHash": record.content_hash,
                "contentPayload": deepcopy(dict(record.content_payload)),
                "metadata": deepcopy(dict(record.metadata)),
                "policyVersion": record.policy_version,
                "authorityEpoch": int(vault["authorityEpoch"]),
                "createdAt": self._now(),
                "updatedAt": self._now(),
            }
            receipt = {
                "id": record.receipt_id,
                "vaultId": record.vault_id,
                "commandIdHash": record.command_id_hash,
                "payloadHash": record.payload_hash,
                "sourceId": record.source_id,
                "expectedVersion": record.expected_version,
                "actorSubjectId": record.actor_subject_id,
                "authorityEpoch": int(vault["authorityEpoch"]),
                "policyVersion": record.policy_version,
            }
            self._owner_truth_sources[source_key] = source
            self._owner_truth_source_receipts[receipt_key] = receipt
        return OwnerTruthSourceCommandResult(
            outcome="created",
            receipt_id=record.receipt_id,
            source_id=record.source_id,
            source_version=1,
            authority_epoch=int(vault["authorityEpoch"]),
            content_hash=record.content_hash,
        )

    def _revoke_owner_truth_media_derived_source(
        self,
        vault_id: str,
        owner_subject_id: str,
        source_id: str,
    ) -> None:
        """Do not leave a deleted media object eligible for Candidate work."""

        source = self._owner_truth_sources.get((vault_id, source_id))
        if source is None or source.get("ownerSubjectId") != owner_subject_id:
            return
        source["state"] = "deleted"

    def get_owner_truth_vault(self, vault_id: str) -> Optional[Dict[str, Any]]:
        with self._owner_truth_lock:
            vault = self._owner_truth_vaults.get(str(vault_id))
            if vault is None:
                return None
            payload = deepcopy(vault)
            payload.setdefault("status", "active")
            return payload

    def create_owner_truth_family_contribution_grant(
        self,
        grant: Mapping[str, Any],
    ) -> Dict[str, Any]:
        candidate = deepcopy(dict(grant))
        vault_id = str(candidate.get("vaultId") or "").strip()
        grant_id = str(candidate.get("id") or "").strip()
        command_id_hash = str(candidate.get("createCommandIdHash") or "").strip()
        payload_hash = str(candidate.get("createPayloadHash") or "").strip()
        if not all((vault_id, grant_id, command_id_hash, payload_hash)):
            raise ValueError("family contribution grant is incomplete")
        with self._delegated_access_lock:
            command_key = (vault_id, command_id_hash)
            existing_id = self._owner_truth_family_contribution_grant_commands.get(command_key)
            if existing_id is not None:
                existing = self._owner_truth_family_contribution_grants[(vault_id, existing_id)]
                if (
                    str(existing.get("createPayloadHash") or "") != payload_hash
                    or str(existing.get("id") or "") != grant_id
                ):
                    raise ValueError("family contribution command conflict")
                result = deepcopy(existing)
                result["deduplicated"] = True
                return result
            key = (vault_id, grant_id)
            if key in self._owner_truth_family_contribution_grants:
                raise ValueError("family contribution grant id conflict")
            with self._owner_truth_lock:
                vault = self._owner_truth_vaults.get(vault_id)
                if vault is None or str(vault.get("ownerSubjectId") or "") != str(
                    candidate.get("ownerSubjectId") or ""
                ):
                    raise ValueError("family contribution vault conflict")
            candidate.setdefault("status", "active")
            candidate.setdefault("rowVersion", 1)
            candidate.setdefault("revokedAt", None)
            candidate.setdefault("revocationReason", None)
            candidate.setdefault("revokeCommandIdHash", None)
            candidate.setdefault("revokePayloadHash", None)
            candidate.setdefault("admissionMode", "qa")
            candidate.setdefault("authorizationEvidence", {})
            self._owner_truth_family_contribution_grants[key] = candidate
            self._owner_truth_family_contribution_grant_commands[command_key] = grant_id
            return deepcopy(candidate)

    def get_owner_truth_family_contribution_grant(
        self,
        vault_id: str,
        grant_id: str,
    ) -> Optional[Dict[str, Any]]:
        with self._delegated_access_lock:
            grant = self._owner_truth_family_contribution_grants.get(
                (str(vault_id), str(grant_id))
            )
            return None if grant is None else deepcopy(grant)

    def list_owner_truth_family_contribution_grants(
        self,
        *,
        owner_subject_id: Optional[str] = None,
        contributor_subject_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        if bool(owner_subject_id) == bool(contributor_subject_id):
            return []
        with self._delegated_access_lock:
            values = [
                deepcopy(value)
                for value in self._owner_truth_family_contribution_grants.values()
                if (
                    str(value.get("ownerSubjectId") or "") == owner_subject_id
                    if owner_subject_id
                    else str(value.get("contributorSubjectId") or "")
                    == contributor_subject_id
                )
            ]
        return sorted(values, key=lambda item: str(item.get("updatedAt") or ""), reverse=True)

    def create_owner_truth_family_contribution_submission(
        self,
        submission: Mapping[str, Any],
    ) -> Dict[str, Any]:
        candidate = deepcopy(dict(submission))
        vault_id = str(candidate.get("vaultId") or "")
        submission_id = str(candidate.get("id") or "")
        command_hash = str(candidate.get("createCommandIdHash") or "")
        payload_hash = str(candidate.get("createPayloadHash") or "")
        if not all((vault_id, submission_id, command_hash, payload_hash)):
            raise ValueError("family contribution submission is incomplete")
        with self._delegated_access_lock:
            command_key = (vault_id, command_hash)
            existing_id = self._owner_truth_family_contribution_submission_commands.get(
                command_key
            )
            if existing_id is not None:
                existing = self._owner_truth_family_contribution_submissions[
                    (vault_id, existing_id)
                ]
                if (
                    str(existing.get("createPayloadHash") or "") != payload_hash
                    or str(existing.get("id") or "") != submission_id
                ):
                    raise ValueError("family contribution submission command conflict")
                result = deepcopy(existing)
                result["deduplicated"] = True
                return result
            key = (vault_id, submission_id)
            if key in self._owner_truth_family_contribution_submissions:
                raise ValueError("family contribution submission id conflict")
            candidate.setdefault("status", "pendingReview")
            candidate.setdefault("rowVersion", 1)
            candidate.setdefault("sourceId", None)
            candidate.setdefault("decidedAt", None)
            candidate.setdefault("decisionReason", None)
            candidate.setdefault("decisionCommandIdHash", None)
            candidate.setdefault("decisionPayloadHash", None)
            self._owner_truth_family_contribution_submissions[key] = candidate
            self._owner_truth_family_contribution_submission_commands[command_key] = submission_id
            return deepcopy(candidate)

    def get_owner_truth_family_contribution_submission(
        self,
        vault_id: str,
        submission_id: str,
    ) -> Optional[Dict[str, Any]]:
        with self._delegated_access_lock:
            value = self._owner_truth_family_contribution_submissions.get(
                (str(vault_id), str(submission_id))
            )
            return None if value is None else deepcopy(value)

    def list_owner_truth_family_contribution_submissions(
        self,
        *,
        owner_subject_id: Optional[str] = None,
        contributor_subject_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        if bool(owner_subject_id) == bool(contributor_subject_id):
            return []
        with self._delegated_access_lock:
            values = [
                deepcopy(value)
                for value in self._owner_truth_family_contribution_submissions.values()
                if (
                    str(value.get("ownerSubjectId") or "") == owner_subject_id
                    if owner_subject_id
                    else str(value.get("contributorSubjectId") or "")
                    == contributor_subject_id
                )
            ]
        return sorted(values, key=lambda item: str(item.get("updatedAt") or ""), reverse=True)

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
        with self._delegated_access_lock:
            value = self._owner_truth_family_contribution_submissions.get(
                (str(vault_id), str(submission_id))
            )
            if value is None or str(value.get("ownerSubjectId") or "") != owner_subject_id:
                return None
            if str(value.get("status") or "") == decision:
                if (
                    value.get("decisionCommandIdHash") == decision_command_id_hash
                    and value.get("decisionPayloadHash") == decision_payload_hash
                ):
                    result = deepcopy(value)
                    result["deduplicated"] = True
                    return result
                return None
            if (
                str(value.get("status") or "") != "pendingReview"
                or int(value.get("rowVersion") or 0) != expected_version
            ):
                return None
            value["status"] = decision
            value["rowVersion"] = expected_version + 1
            value["decisionCommandIdHash"] = decision_command_id_hash
            value["decisionPayloadHash"] = decision_payload_hash
            value["decidedAt"] = decided_at_iso
            value["updatedAt"] = decided_at_iso
            value["decisionReason"] = reason
            value["sourceId"] = source_id
            return deepcopy(value)

    def withdraw_owner_truth_family_contributions(
        self,
        *,
        vault_id: str,
        grant_id: str,
        withdrawn_at_iso: str,
    ) -> None:
        with self._delegated_access_lock:
            source_ids: List[str] = []
            source_object_ids: List[str] = []
            for value in self._owner_truth_family_contribution_submissions.values():
                if (
                    str(value.get("vaultId") or "") != vault_id
                    or str(value.get("grantId") or "") != grant_id
                    or str(value.get("status") or "") == "withdrawn"
                ):
                    continue
                value["status"] = "withdrawn"
                value["rowVersion"] = int(value.get("rowVersion") or 0) + 1
                value["updatedAt"] = withdrawn_at_iso
                value["decisionReason"] = "grantRevoked"
                if value.get("sourceId"):
                    source_ids.append(str(value["sourceId"]))
                if value.get("sourceObjectId"):
                    source_object_ids.append(str(value["sourceObjectId"]))
        with self._owner_truth_lock:
            for source_id in source_ids:
                source = self._owner_truth_sources.get((vault_id, source_id))
                if source is not None:
                    source["state"] = "deleted"
                    source["accessState"] = "revoked"
        repository = self._owner_truth_media_source_object_repository
        for source_object_id in source_object_ids:
            repository.revoke_access_for_family_contribution(
                vault_id=vault_id,
                source_object_id=source_object_id,
            )

    def get_owner_truth_family_contribution_media_source_object(
        self,
        *,
        vault_id: str,
        owner_subject_id: str,
        source_object_id: str,
    ) -> Optional[Dict[str, Any]]:
        try:
            return deepcopy(
                self._owner_truth_media_source_object_repository.get_source_object(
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
        with self._delegated_access_lock:
            grant = self._owner_truth_family_contribution_grants.get(
                (str(vault_id), str(grant_id))
            )
            if grant is None or grant.get("ownerSubjectId") != owner_subject_id:
                return None
            if grant.get("status") == "revoked":
                if (
                    grant.get("revokeCommandIdHash") == revoke_command_id_hash
                    and grant.get("revokePayloadHash") == revoke_payload_hash
                ):
                    result = deepcopy(grant)
                    result["deduplicated"] = True
                    return result
                return None
            if int(grant.get("rowVersion") or 0) != expected_version:
                return None
            grant["status"] = "revoked"
            grant["rowVersion"] = expected_version + 1
            grant["revokeCommandIdHash"] = revoke_command_id_hash
            grant["revokePayloadHash"] = revoke_payload_hash
            grant["revokedAt"] = revoked_at_iso
            grant["updatedAt"] = revoked_at_iso
            grant["revocationReason"] = reason
            return deepcopy(grant)

    def owner_truth_source_count(self, vault_id: str) -> int:
        with self._owner_truth_lock:
            return sum(1 for key in self._owner_truth_sources if key[0] == vault_id)

    def _owner_truth_interview_candidate_proposal_source_status_snapshot(
        self,
        *,
        vault_id: str,
        source_id: str,
    ) -> Optional[Dict[str, Any]]:
        """Return only the Source metadata required by the QA status recheck."""

        with self._owner_truth_lock:
            source = self._owner_truth_sources.get((str(vault_id), str(source_id)))
            return deepcopy(source) if source is not None else None

    def list_owner_truth_media_export_objects(self, user_id: str) -> List[Dict[str, Any]]:
        return [
            deepcopy(dict(item))
            for item in self._owner_truth_media_source_object_repository.list_exportable_source_objects(
                owner_subject_id=user_id
            )
        ]

    def list_owner_truth_data_rights_records(self, user_id: str) -> Dict[str, List[Dict[str, Any]]]:
        """Return a bounded, owner-filtered Owner Truth export projection.

        This is a data-rights read port, not a public Owner Truth query API.
        It intentionally returns only canonical user data and value-minimized
        evidence needed to explain it.  Append-only audit surfaces that do not
        have a dedicated rights reconciler remain outside this projection and
        are disclosed by ``data_rights_module_inventory`` as partial.
        """

        subject_id = str(user_id or "").strip()
        if not subject_id:
            return self._empty_owner_truth_data_rights_records()

        with self._owner_truth_lock:
            vaults = [
                deepcopy(vault)
                for vault in self._owner_truth_vaults.values()
                if str(vault.get("ownerSubjectId") or "") == subject_id
            ]
            sources = [
                deepcopy(source)
                for source in self._owner_truth_sources.values()
                if str(source.get("ownerSubjectId") or "") == subject_id
            ]

        review_snapshot = self._owner_truth_candidate_review_repository.snapshot()
        candidates = [
            deepcopy(candidate)
            for candidate in review_snapshot.get("candidates", {}).values()
            if str(candidate.get("ownerSubjectId") or "") == subject_id
        ]
        vault_ids = {
            str(vault.get("vaultId") or "")
            for vault in vaults
            if str(vault.get("vaultId") or "")
        }
        vault_ids.update(
            str(candidate.get("vaultId") or "")
            for candidate in candidates
            if str(candidate.get("vaultId") or "")
        )
        vault_by_id = {
            str(vault.get("vaultId") or ""): vault
            for vault in vaults
            if str(vault.get("vaultId") or "")
        }
        for candidate in candidates:
            vault_id = str(candidate.get("vaultId") or "")
            if not vault_id or vault_id in vault_by_id:
                continue
            vault_by_id[vault_id] = {
                "vaultId": vault_id,
                "ownerSubjectId": subject_id,
                "authorityEpoch": int(candidate.get("authorityEpoch") or 0),
                "status": "active",
                "projectionSource": "inMemoryCandidateReview",
            }

        candidates_by_id = {
            str(candidate.get("candidateId") or candidate_id): candidate
            for candidate_id, candidate in review_snapshot.get("candidates", {}).items()
            if str(candidate.get("ownerSubjectId") or "") == subject_id
        }
        decision_receipts = []
        for receipt in review_snapshot.get("receipts", {}).values():
            candidate = candidates_by_id.get(str(receipt.get("candidateId") or ""))
            if candidate is None:
                continue
            decision_receipts.append(
                {
                    "vaultId": candidate["vaultId"],
                    "ownerSubjectId": subject_id,
                    **deepcopy(receipt),
                }
            )
        memory_versions = []
        for activation in review_snapshot.get("memoryActivations", {}).values():
            candidate = candidates_by_id.get(str(activation.get("candidateId") or ""))
            if candidate is None:
                continue
            memory_versions.append(
                {
                    "vaultId": candidate["vaultId"],
                    "ownerSubjectId": subject_id,
                    "memoryKind": candidate["memoryKind"],
                    "perspectiveType": candidate["perspectiveType"],
                    "epistemicStatus": candidate["epistemicStatus"],
                    "sensitivity": candidate["sensitivity"],
                    **deepcopy(activation),
                }
            )

        answer_snapshot = self._owner_truth_answer_citation_repository.snapshot()
        answer_citations = [
            deepcopy(record)
            for record in answer_snapshot.get("records", [])
            if str(record.get("ownerSubjectId") or "") == subject_id
            and str(record.get("vaultId") or "") in vault_ids
        ]
        answer_feedback_snapshot = self._owner_truth_answer_feedback_repository.snapshot()
        answer_feedback = [
            deepcopy(record)
            for record in answer_feedback_snapshot.get("records", [])
            if str(record.get("ownerSubjectId") or "") == subject_id
            and str(record.get("vaultId") or "") in vault_ids
        ]
        correction_snapshot = self._owner_truth_correction_request_repository.snapshot()
        corrections_by_id = {
            str(record.get("correctionRequestId") or ""): deepcopy(record)
            for record in correction_snapshot.get("requests", [])
            if str(record.get("vaultId") or "") in vault_ids
        }
        corrections = []
        for correction_id, record in corrections_by_id.items():
            if not correction_id:
                continue
            resolution = next(
                (
                    deepcopy(item)
                    for item in correction_snapshot.get("resolutions", [])
                    if str(item.get("vaultId") or "") == str(record.get("vaultId") or "")
                    and str(item.get("correctionRequestId") or "") == correction_id
                ),
                None,
            )
            item = {**record}
            if resolution is not None:
                item["resolution"] = resolution
            corrections.append(item)

        with self._delegated_access_lock:
            family_contribution_grants = [
                {
                    "grantId": str(grant.get("id") or ""),
                    "vaultId": str(grant.get("vaultId") or ""),
                    "relationshipId": str(grant.get("relationshipId") or ""),
                    "relationshipEpoch": int(grant.get("relationshipEpoch") or 0),
                    "scope": str(grant.get("scope") or ""),
                    "status": str(grant.get("status") or ""),
                    "rowVersion": int(grant.get("rowVersion") or 0),
                    "createdAt": grant.get("createdAt"),
                    "updatedAt": grant.get("updatedAt"),
                    "revokedAt": grant.get("revokedAt"),
                    "revocationReason": grant.get("revocationReason"),
                }
                for grant in self._owner_truth_family_contribution_grants.values()
                if str(grant.get("ownerSubjectId") or "") == subject_id
                and str(grant.get("vaultId") or "") in vault_ids
            ]
            family_contribution_submissions = [
                {
                    "submissionId": str(submission.get("id") or ""),
                    "vaultId": str(submission.get("vaultId") or ""),
                    "grantId": str(submission.get("grantId") or ""),
                    "relationshipId": str(submission.get("relationshipId") or ""),
                    "relationshipEpoch": int(submission.get("relationshipEpoch") or 0),
                    "grantVersion": int(submission.get("grantVersion") or 0),
                    "materialKind": str(submission.get("materialKind") or ""),
                    "text": submission.get("text"),
                    "sourceObjectId": submission.get("sourceObjectId"),
                    "sourceId": submission.get("sourceId"),
                    "status": str(submission.get("status") or ""),
                    "rowVersion": int(submission.get("rowVersion") or 0),
                    "decidedAt": submission.get("decidedAt"),
                    "decisionReason": submission.get("decisionReason"),
                    "createdAt": submission.get("createdAt"),
                    "updatedAt": submission.get("updatedAt"),
                }
                for submission in self._owner_truth_family_contribution_submissions.values()
                if str(submission.get("ownerSubjectId") or "") == subject_id
                and str(submission.get("vaultId") or "") in vault_ids
            ]

        return {
            "vault": self._sorted_owner_truth_data_rights_records(vault_by_id.values()),
            "source": self._sorted_owner_truth_data_rights_records(sources),
            "candidate": self._sorted_owner_truth_data_rights_records(candidates),
            "decisionReceipt": self._sorted_owner_truth_data_rights_records(decision_receipts),
            "memoryVersion": self._sorted_owner_truth_data_rights_records(memory_versions),
            "answerCitation": self._sorted_owner_truth_data_rights_records(answer_citations),
            "answerFeedback": self._sorted_owner_truth_data_rights_records(answer_feedback),
            "correction": self._sorted_owner_truth_data_rights_records(corrections),
            "familyContributionGrant": self._sorted_owner_truth_data_rights_records(
                family_contribution_grants
            )[:1000],
            "familyContributionSubmission": self._sorted_owner_truth_data_rights_records(
                family_contribution_submissions
            )[:1000],
        }

    def owner_truth_data_rights_counts(self, user_id: str) -> Dict[str, int]:
        records = self.list_owner_truth_data_rights_records(user_id)
        subject_id = str(user_id or "").strip()
        with self._owner_truth_lock:
            owner_vault_ids = {
                str(vault.get("vaultId") or "")
                for vault in self._owner_truth_vaults.values()
                if str(vault.get("ownerSubjectId") or "") == subject_id
            }
        with self._delegated_access_lock:
            family_contribution_grant_count = sum(
                1
                for grant in self._owner_truth_family_contribution_grants.values()
                if str(grant.get("ownerSubjectId") or "") == subject_id
                and str(grant.get("vaultId") or "") in owner_vault_ids
            )
            family_contribution_submission_count = sum(
                1
                for submission in self._owner_truth_family_contribution_submissions.values()
                if str(submission.get("ownerSubjectId") or "") == subject_id
                and str(submission.get("vaultId") or "") in owner_vault_ids
            )
        return {
            "ownerTruthVault": len(records["vault"]),
            "ownerTruthSource": len(records["source"]),
            "ownerTruthCandidate": len(records["candidate"]),
            "ownerTruthDecisionReceipt": len(records["decisionReceipt"]),
            "ownerTruthMemoryVersion": len(records["memoryVersion"]),
            "ownerTruthAnswerCitation": len(records["answerCitation"]),
            "ownerTruthAnswerFeedback": len(records["answerFeedback"]),
            "ownerTruthCorrection": len(records["correction"]),
            "ownerTruthFamilyContributionGrant": family_contribution_grant_count,
            "ownerTruthFamilyContributionSubmission": family_contribution_submission_count,
        }

    @staticmethod
    def _empty_owner_truth_data_rights_records() -> Dict[str, List[Dict[str, Any]]]:
        return {
            "vault": [],
            "source": [],
            "candidate": [],
            "decisionReceipt": [],
            "memoryVersion": [],
            "answerCitation": [],
            "answerFeedback": [],
            "correction": [],
            "familyContributionGrant": [],
            "familyContributionSubmission": [],
        }

    @staticmethod
    def _sorted_owner_truth_data_rights_records(
        records: Iterable[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        return sorted(
            (deepcopy(dict(record)) for record in records),
            key=lambda record: (
                str(record.get("vaultId") or ""),
                str(
                    record.get("id")
                    or record.get("candidateId")
                    or record.get("memoryVersionId")
                    or record.get("answerId")
                    or record.get("correctionRequestId")
                    or record.get("grantId")
                    or ""
                ),
            ),
        )

    def list_archive_items(self, user_id: str) -> List[Dict[str, Any]]:
        with self._archive_lock:
            return deepcopy(
                [
                    item
                    for item in self._archive_items.get(user_id, [])
                    if str(item.get("authorityState") or "active") == "active"
                ]
            )

    def delete_archive_item(self, user_id: str, item_id: str) -> Optional[Dict[str, Any]]:
        with self._archive_lock:
            items = self._archive_items.get(user_id, [])
            for index, item in enumerate(items):
                if item.get("id") == item_id:
                    return deepcopy(items.pop(index))
            return None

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
        with self._archive_lock, self._kb_lock:
            self._kb_change_feed_minimum_since_revisions.setdefault(user_id, 0)
            receipt = self._kb_operation_receipts.get(user_id, {}).get(operation_id)
            if receipt is not None:
                verify_knowledge_operation_receipt(
                    receipt,
                    operation_kind=operation_kind,
                    payload_hash=payload_hash,
                )
                result = self._rebuild_kb_operation_receipt_locked(
                    user_id,
                    operation_id,
                    receipt["result"],
                )
                result["item"] = None
                result["duplicate"] = True
                result["operationPayloadVerified"] = True
                return result

            existing = next(
                (
                    change
                    for change in self._kb_changes.get(user_id, [])
                    if change["operationId"] == operation_id
                ),
                None,
            )
            if existing is not None:
                stored_mutation = existing.get("mutation")
                return {
                    "item": None,
                    "duplicate": True,
                    "operationPayloadVerified": False,
                    "revision": int(existing["revision"]),
                    "graph": deepcopy(existing["graph"]),
                    "mutationSchemaVersion": 2 if stored_mutation is not None else 1,
                    "mutation": deepcopy(stored_mutation),
                }

            items = self._archive_items.get(user_id, [])
            item_index = next(
                (index for index, item in enumerate(items) if item.get("id") == item_id),
                None,
            )
            if item_index is None:
                raise ArchiveItemNotFound("archive item not found")
            item = items[item_index]
            current_resource_version = int(item.get("resourceVersion") or 1)
            if expected_version is not None and expected_version != current_resource_version:
                from app.services.archive_store import ResourceVersionConflict
                raise ResourceVersionConflict(
                    expected_version=expected_version,
                    current_version=current_resource_version,
                )
            if is_sealed_time_letter(item):
                raise ArchiveItemDeletionForbidden("sealed timeLetter cannot be deleted")

            current = self._kb_snapshots.get(user_id)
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
                updated_at = self._now()
                self._kb_snapshots[user_id] = {
                    "userId": user_id,
                    "graph": deepcopy(graph),
                    "revision": revision,
                    "updatedAt": updated_at,
                }
                self._kb_changes.setdefault(user_id, []).append(
                    {
                        "revision": revision,
                        "operationId": operation_id,
                        "graph": deepcopy(graph),
                        "createdAt": updated_at,
                        "mutationSchemaVersion": 2,
                        "mutation": deepcopy(normalized_mutation),
                    }
                )

            deleted = deepcopy(items.pop(item_index))
            result = {
                "item": deleted,
                "duplicate": False,
                "operationPayloadVerified": True,
                "revision": revision,
                "graph": graph,
                "mutationSchemaVersion": 2 if normalized_mutation is not None else None,
                "mutation": deepcopy(normalized_mutation),
            }
            receipt_result = {**deepcopy(result), "item": None}
            self._store_kb_operation_receipt_locked(
                user_id,
                operation_id,
                operation_kind,
                schema_version,
                payload_hash,
                receipt_result,
                governance_summary=governance_summary,
            )
            return result

    def mark_due_time_letters_delivered(
        self,
        cutoff_iso: str,
        delivered_at_iso: str,
        limit: int = 25,
    ) -> List[Dict[str, Any]]:
        due: List[Dict[str, Any]] = []
        bounded_limit = max(1, min(limit, 100))
        for user_id, items in self._archive_items.items():
            for index, item in enumerate(items):
                if len(due) >= bounded_limit:
                    break
                if not self._is_due_scheduled_time_letter(item, cutoff_iso):
                    continue
                updated = self._mark_time_letter_delivered(item, user_id, delivered_at_iso)
                items[index] = updated
                due.append(deepcopy(updated))
            if len(due) >= bounded_limit:
                break
        return sorted(due, key=lambda item: str(item.get("openAt") or item.get("metadata", {}).get("openAt") or ""))

    def add_mailbox_letter(self, user_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        item = deepcopy(payload)
        item.setdefault("id", self._new_resource_id("mailbox"))
        item["userId"] = user_id
        item["updatedAt"] = self._now()
        item.setdefault("createdAt", item["updatedAt"])

        self._assert_resource_owner(self._mailbox_letters, user_id, str(item["id"]))
        letters = self._mailbox_letters.setdefault(user_id, [])
        letters[:] = [letter for letter in letters if letter.get("id") != item["id"]]
        letters.insert(0, item)
        return deepcopy(item)

    def list_mailbox_letters(self, user_id: str) -> List[Dict[str, Any]]:
        return deepcopy(self._mailbox_letters.get(user_id, []))

    def mark_mailbox_letter_read(
        self,
        user_id: str,
        letter_id: str,
        read_at_iso: str,
    ) -> Optional[Dict[str, Any]]:
        letters = self._mailbox_letters.get(user_id, [])
        for index, letter in enumerate(letters):
            if str(letter.get("id") or "") != letter_id:
                continue
            updated = deepcopy(letter)
            updated["status"] = "read"
            updated["readAt"] = read_at_iso
            updated["updatedAt"] = read_at_iso
            letters[index] = updated
            return deepcopy(updated)
        return None

    def archive_mailbox_letter(
        self,
        user_id: str,
        letter_id: str,
        archived_at_iso: str,
    ) -> Optional[Dict[str, Any]]:
        letters = self._mailbox_letters.get(user_id, [])
        for index, letter in enumerate(letters):
            if str(letter.get("id") or "") != letter_id:
                continue
            updated = deepcopy(letter)
            updated["status"] = "archived"
            updated["archivedAt"] = archived_at_iso
            updated["updatedAt"] = archived_at_iso
            letters[index] = updated
            return deepcopy(updated)
        return None

    def add_echo_delayed_reply(self, user_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        item = deepcopy(payload)
        item.setdefault("id", item.get("delayedReplyId") or self._new_resource_id("echo_delayed"))
        item["userId"] = user_id
        item["createdAt"] = self._now()

        self._assert_resource_owner(self._echo_delayed_replies, user_id, str(item["id"]))
        replies = self._echo_delayed_replies.setdefault(user_id, [])
        replies[:] = [reply for reply in replies if reply.get("id") != item["id"]]
        replies.insert(0, item)
        return deepcopy(item)

    def list_echo_delayed_replies(self, user_id: str) -> List[Dict[str, Any]]:
        return deepcopy(self._echo_delayed_replies.get(user_id, []))

    def get_echo_delayed_reply_answer_receipt(
        self,
        user_id: str,
        delayed_reply_id: str,
    ) -> Optional[Dict[str, Any]]:
        """Return the private Answer with its aggregate, never an Inbox body."""

        reply = next(
            (
                candidate
                for candidate in self._echo_delayed_replies.get(user_id, [])
                if str(candidate.get("id") or candidate.get("delayedReplyId") or "") == delayed_reply_id
            ),
            None,
        )
        if reply is None:
            return None
        answer = next(
            (
                candidate
                for candidate in self._echo_delayed_reply_answers.get(user_id, [])
                if str(candidate.get("delayedReplyId") or "") == delayed_reply_id
            ),
            None,
        )
        return {
            "reply": deepcopy(reply),
            "answer": None if answer is None else deepcopy(answer),
        }

    def mark_due_echo_delayed_replies_for_dispatch(
        self,
        cutoff_iso: str,
        dispatched_at_iso: str,
        limit: int = 25,
    ) -> List[Dict[str, Any]]:
        due: List[Dict[str, Any]] = []
        bounded_limit = max(1, min(limit, 100))
        for user_id, replies in self._echo_delayed_replies.items():
            for index, reply in enumerate(replies):
                if len(due) >= bounded_limit:
                    break
                if reply.get("deliveryState") != "scheduled":
                    continue
                metadata = reply.get("metadata") if isinstance(reply.get("metadata"), dict) else {}
                # V4 replies are admitted only by the receipt-first consumer.
                # The legacy scheduled -> readyForProvider path must never race it.
                if (
                    reply.get("deliveryProtocolVersion")
                    or metadata.get("deliveryProtocolVersion")
                ) == ECHO_DELAYED_REPLY_SCHEMA_VERSION:
                    continue
                deliver_at = str(reply.get("deliverAt") or "")
                if not deliver_at or deliver_at > cutoff_iso:
                    continue
                updated = deepcopy(reply)
                updated["userId"] = user_id
                updated["deliveryState"] = "readyForProvider"
                updated["pushProviderState"] = "queued"
                updated["dispatchAttemptedAt"] = dispatched_at_iso
                updated["providerDeliveryAttempted"] = False
                replies[index] = updated
                due.append(deepcopy(updated))
            if len(due) >= bounded_limit:
                break
        return sorted(due, key=lambda item: str(item.get("deliverAt") or ""))

    @staticmethod
    def _is_due_scheduled_time_letter(item: Dict[str, Any], cutoff_iso: str) -> bool:
        metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
        if str(item.get("kind") or "").strip() != "timeLetter":
            return False
        delivery_state = str(item.get("deliveryState") or metadata.get("deliveryState") or "").strip()
        if delivery_state != "sealed":
            return False
        delivery_status = str(
            item.get("deliveryStatus")
            or metadata.get("deliveryStatus")
            or metadata.get("deliveryExecutionState")
            or ""
        ).strip()
        if delivery_status != "scheduled":
            return False
        open_at = str(item.get("openAt") or metadata.get("openAt") or "").strip()
        return bool(open_at) and open_at <= cutoff_iso

    @staticmethod
    def _mark_time_letter_delivered(
        item: Dict[str, Any],
        user_id: str,
        delivered_at_iso: str,
    ) -> Dict[str, Any]:
        updated = deepcopy(item)
        metadata = deepcopy(updated.get("metadata") if isinstance(updated.get("metadata"), dict) else {})
        updated["userId"] = user_id
        updated["ownerUserId"] = user_id
        updated["deliveryStatus"] = "delivered"
        updated["deliveryExecutionState"] = "delivered"
        updated["deliveryScheduleState"] = "dispatched"
        updated["deliveryProviderState"] = "local_notification_and_in_app"
        updated["deliveredAt"] = delivered_at_iso
        updated["dispatchAttemptedAt"] = delivered_at_iso
        updated["providerDeliveryAttempted"] = False
        metadata["deliveryStatus"] = "delivered"
        metadata["deliveryExecutionState"] = "delivered"
        metadata["deliveryScheduleState"] = "dispatched"
        metadata["deliveryProviderState"] = "local_notification_and_in_app"
        metadata["deliveredAt"] = delivered_at_iso
        metadata["dispatchAttemptedAt"] = delivered_at_iso
        metadata["ownerUserId"] = user_id
        updated["metadata"] = metadata
        updated["updatedAt"] = delivered_at_iso
        return updated

    def save_push_device_token(self, user_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        item = deepcopy(payload)
        item.setdefault("id", item.get("deviceTokenId") or self._new_resource_id("push_token"))
        item.setdefault("deviceTokenId", item["id"])
        item["userId"] = user_id
        item["updatedAt"] = self._now()

        self._assert_resource_owner(self._push_device_tokens, user_id, str(item["id"]))
        tokens = self._push_device_tokens.setdefault(user_id, [])
        tokens[:] = [token for token in tokens if token.get("id") != item["id"]]
        tokens.insert(0, item)
        return deepcopy(item)

    def list_push_device_tokens(self, user_id: str) -> List[Dict[str, Any]]:
        return deepcopy(self._push_device_tokens.get(user_id, []))

    def save_voice_profile(self, user_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self._voice_profile_lock:
            return self._save_voice_profile_locked(user_id, payload)

    def get_voice_profile_creation_quota(self, user_id: str) -> Dict[str, Any]:
        with self._voice_profile_lock:
            count = self._voice_profile_creation_counts.setdefault(
                user_id,
                len(self._voice_profiles.get(user_id, [])),
            )
            return voice_profile_creation_quota_payload(
                subject_id=user_id,
                creation_count=count,
            )

    def get_voice_profile_creation_command(
        self,
        user_id: str,
        command_id: str,
    ) -> Optional[Dict[str, Any]]:
        with self._voice_profile_lock:
            record = self._voice_profile_creation_commands.get((user_id, command_id))
            if record is None:
                return None
            count = self._voice_profile_creation_counts.setdefault(
                user_id,
                len(self._voice_profiles.get(user_id, [])),
            )
            return voice_profile_creation_reservation_payload(
                subject_id=user_id,
                command_id=command_id,
                voice_profile_id=str(record["voiceProfileId"]),
                creation_ordinal=int(record["creationOrdinal"]),
                creation_count=count,
                accepted_at=str(record["acceptedAt"]),
                idempotent=True,
            )

    def reserve_voice_profile_creation(
        self,
        user_id: str,
        *,
        command_id: str,
        voice_profile_id: str,
    ) -> Dict[str, Any]:
        with self._voice_profile_lock:
            key = (user_id, command_id)
            existing = self._voice_profile_creation_commands.get(key)
            count = self._voice_profile_creation_counts.setdefault(
                user_id,
                len(self._voice_profiles.get(user_id, [])),
            )
            if existing is not None:
                if existing["voiceProfileId"] != voice_profile_id:
                    raise VoiceProfileCreationCommandConflict(
                        "voice profile creation command targets another profile"
                    )
                return voice_profile_creation_reservation_payload(
                    subject_id=user_id,
                    command_id=command_id,
                    voice_profile_id=voice_profile_id,
                    creation_ordinal=int(existing["creationOrdinal"]),
                    creation_count=count,
                    accepted_at=str(existing["acceptedAt"]),
                    idempotent=True,
                )
            if any(
                record["voiceProfileId"] == voice_profile_id
                for (subject_id, _), record in self._voice_profile_creation_commands.items()
                if subject_id == user_id
            ):
                raise VoiceProfileCreationCommandConflict(
                    "voice profile already has a creation receipt"
                )
            if count >= VOICE_PROFILE_CREATION_LIMIT:
                raise VoiceProfileCreationLimitReached(
                    voice_profile_creation_quota_payload(
                        subject_id=user_id,
                        creation_count=count,
                    )
                )
            accepted_at = self._now()
            creation_ordinal = count + 1
            self._voice_profile_creation_counts[user_id] = creation_ordinal
            self._voice_profile_creation_commands[key] = {
                "voiceProfileId": voice_profile_id,
                "creationOrdinal": creation_ordinal,
                "acceptedAt": accepted_at,
            }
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
        voice_profile_id = str(payload.get("voiceProfileId") or payload.get("id") or "").strip()
        if not voice_profile_id:
            raise ValueError("voiceProfileId is required")
        with self._voice_profile_lock:
            existing = next(
                (
                    profile
                    for profile in self._voice_profiles.get(user_id, [])
                    if profile.get("voiceProfileId") == voice_profile_id
                ),
                None,
            )
            try:
                current_version = max(0, int((existing or {}).get("profileVersion") or 0))
            except (TypeError, ValueError):
                current_version = 0
            if existing is None or current_version != expected_profile_version:
                return None
            return self._save_voice_profile_locked(user_id, payload)

    def _save_voice_profile_locked(self, user_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        item = deepcopy(payload)
        item["userId"] = user_id
        item.setdefault("id", item.get("voiceProfileId") or self._new_resource_id("voice_profile"))
        item.setdefault("voiceProfileId", item["id"])
        item["updatedAt"] = self._now()

        for existing_user_id, existing_profiles in self._voice_profiles.items():
            if existing_user_id == user_id:
                continue
            if any(profile.get("voiceProfileId") == item["voiceProfileId"] for profile in existing_profiles):
                raise ValueError("voiceProfileId is already owned by another user")

        profiles = self._voice_profiles.setdefault(user_id, [])
        profiles[:] = [profile for profile in profiles if profile.get("voiceProfileId") != item["voiceProfileId"]]
        profiles.insert(0, item)
        return deepcopy(item)

    def list_voice_profiles(self, user_id: str) -> List[Dict[str, Any]]:
        return deepcopy(self._voice_profiles.get(user_id, []))

    def get_voice_profile(self, user_id: str, voice_profile_id: str) -> Optional[Dict[str, Any]]:
        profiles = self._voice_profiles.get(user_id, [])
        for profile in profiles:
            if profile.get("voiceProfileId") == voice_profile_id:
                return deepcopy(profile)
        return None

    def find_voice_profile_by_deletion_operation(
        self,
        operation_id: str,
    ) -> Optional[Dict[str, Any]]:
        """Find the local tombstone bound to one opaque deletion operation.

        Workers receive only async-effect coordinates.  The original profile
        ID is intentionally not embedded in those coordinates, so the stable
        operation id is the only safe lookup bridge back to the local
        revocation record.
        """

        normalized_operation_id = str(operation_id or "").strip()
        if not normalized_operation_id:
            return None
        with self._voice_profile_lock:
            for profiles in self._voice_profiles.values():
                for profile in profiles:
                    receipt = profile.get("providerEffectReceipt")
                    if isinstance(receipt, dict) and str(receipt.get("operationId") or "").strip() == normalized_operation_id:
                        return deepcopy(profile)
        return None

    def allocate_voice_clone_slot(
        self,
        provider_speaker_ids: List[str],
        *,
        user_id: str,
        voice_profile_id: str,
        persona_scope: str,
        digital_human_id: str,
    ) -> Optional[Dict[str, Any]]:
        now = self._now()
        configured_ids = [speaker_id.strip() for speaker_id in provider_speaker_ids if speaker_id.strip()]
        for provider_speaker_id in configured_ids:
            slot = self._voice_clone_slots.setdefault(
                provider_speaker_id,
                {
                    "providerSpeakerId": provider_speaker_id,
                    "voiceProfileId": None,
                    "userId": None,
                    "personaScope": None,
                    "digitalHumanId": None,
                    "status": "available",
                    "trainingAttempts": 0,
                    "configured": True,
                    "assignedAt": None,
                    "updatedAt": now,
                },
            )
            slot["configured"] = True

        existing = next(
            (
                slot
                for slot in self._voice_clone_slots.values()
                if slot.get("voiceProfileId") == voice_profile_id
                and slot.get("providerSpeakerId") in configured_ids
                and slot.get("status") not in {"retired", "deleted"}
            ),
            None,
        )
        if existing is not None:
            if existing.get("userId") != user_id:
                return None
            return deepcopy(existing)

        available = next(
            (
                self._voice_clone_slots[provider_speaker_id]
                for provider_speaker_id in configured_ids
                if self._voice_clone_slots[provider_speaker_id].get("configured") is True
                and self._voice_clone_slots[provider_speaker_id].get("voiceProfileId") is None
                and self._voice_clone_slots[provider_speaker_id].get("status") == "available"
            ),
            None,
        )
        if available is None:
            return None

        available.update(
            {
                "voiceProfileId": voice_profile_id,
                "userId": user_id,
                "personaScope": persona_scope,
                "digitalHumanId": digital_human_id,
                "status": "assigned",
                "assignedAt": now,
                "updatedAt": now,
            }
        )
        return deepcopy(available)

    def get_voice_clone_slot(self, voice_profile_id: str) -> Optional[Dict[str, Any]]:
        for slot in self._voice_clone_slots.values():
            if slot.get("voiceProfileId") == voice_profile_id:
                return deepcopy(slot)
        return None

    def list_voice_clone_slots(self) -> List[Dict[str, Any]]:
        return deepcopy(list(self._voice_clone_slots.values()))

    def update_voice_clone_slot(
        self,
        voice_profile_id: str,
        *,
        status: str,
        increment_training_attempts: bool = False,
    ) -> Optional[Dict[str, Any]]:
        for slot in self._voice_clone_slots.values():
            if slot.get("voiceProfileId") != voice_profile_id:
                continue
            slot["status"] = status
            if increment_training_attempts:
                slot["trainingAttempts"] = int(slot.get("trainingAttempts") or 0) + 1
            slot["updatedAt"] = self._now()
            return deepcopy(slot)
        return None

    def add_family_member(self, user_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        item = deepcopy(payload)
        item.setdefault("id", self._new_resource_id("family"))
        item.setdefault("invitationCode", "")
        item.setdefault("invitationURL", "")
        item["userId"] = user_id
        item["ownerUserId"] = user_id
        item["createdAt"] = self._now()
        self._assert_resource_owner(self._family_members, user_id, str(item["id"]))
        self._family_members.setdefault(user_id, []).append(item)
        return deepcopy(item)

    def get_family_invitation(self, code: str) -> Optional[Dict[str, Any]]:
        for members in self._family_members.values():
            for item in members:
                if item.get("invitationCode") == code:
                    return deepcopy(item)
        return None

    def register_invited_username(self, *, code: str, reference: Dict[str, Any], subject_id: str,
                                  binding_id: str, credential: Dict[str, Any], nickname: str,
                                  now_iso: str) -> bool:
        from app.services.username_registration import invitation_is_available
        if getattr(self, "_registration_admission_active", False):
            raise ValueError("registration admission required")
        with self._identity_lock, self._delegated_access_lock:
            item = next((m for rows in self._family_members.values() for m in rows
                         if m.get("invitationCode") == code), None)
            key = ("username", reference["targetHashKeyVersion"], reference["targetHash"])
            if not invitation_is_available(item, now_iso) or key in self._identity_binding_ids_by_target:
                return False
            binding = {"bindingId": binding_id, "subjectId": subject_id, **reference,
                "providerMode": "invitedUsernamePassword", "status": "active", "verifiedAt": now_iso, "createdAt": now_iso}
            try:
                self._subjects[subject_id] = {"subjectId": subject_id, "status": "active", "createdAt": now_iso}
                self._identity_bindings[binding_id] = binding
                self._identity_binding_ids_by_target[key] = binding_id
                self._password_credentials[subject_id] = {**deepcopy(credential), "userId": subject_id, "updatedAt": now_iso}
                self.save_profile(subject_id, {"userId": subject_id, "nickname": nickname})
                item["registrationSubjectId"] = subject_id
                item["registeredAt"] = now_iso
            except Exception:
                self._subjects.pop(subject_id, None)
                self._identity_bindings.pop(binding_id, None)
                self._identity_binding_ids_by_target.pop(key, None)
                self._password_credentials.pop(subject_id, None)
                self._profiles.pop(subject_id, None)
                item.pop("registrationSubjectId", None)
                item.pop("registeredAt", None)
                raise
            return True

    def list_family_members(self, user_id: str) -> List[Dict[str, Any]]:
        return deepcopy(self._family_members.get(user_id, []))

    @contextmanager
    def delegated_access_relationship_scope(
        self,
        *,
        owner_subject_id: str,
        relationship_id: str,
    ):
        _ = owner_subject_id, relationship_id
        with self._delegated_access_lock:
            yield

    def upsert_family_relationship(self, relationship: Dict[str, Any]) -> Dict[str, Any]:
        candidate = deepcopy(relationship)
        relationship_id = str(candidate.get("id") or "").strip()
        owner_subject_id = str(candidate.get("ownerSubjectId") or "").strip()
        family_member_id = str(candidate.get("familyMemberId") or "").strip()
        member_subject_id = str(candidate.get("memberSubjectId") or "").strip()
        if not all((relationship_id, owner_subject_id, family_member_id, member_subject_id)):
            raise ValueError("family relationship authority is incomplete")
        with self._delegated_access_lock:
            existing = self._family_relationships.get(relationship_id)
            if existing is None:
                now = self._now()
                candidate.setdefault("vaultId", owner_subject_id)
                candidate["relationshipEpoch"] = 1
                candidate["grantEpoch"] = 0
                candidate["createdAt"] = now
                candidate["updatedAt"] = now
                self._family_relationships[relationship_id] = candidate
                return deepcopy(candidate)
            if (
                existing.get("ownerSubjectId") != owner_subject_id
                or existing.get("familyMemberId") != family_member_id
            ):
                raise ValueError("family relationship authority conflict")
            current_status = str(existing.get("status") or "pending")
            requested_status = str(candidate.get("status") or current_status)
            if current_status in {"paused", "revoked"} and requested_status == "accepted":
                requested_status = current_status
            elif current_status == "accepted" and requested_status == "pending":
                requested_status = current_status
            current_member_subject = str(existing.get("memberSubjectId") or "")
            if requested_status == "accepted" and (
                current_status == "pending"
                or current_member_subject.startswith("legacy-unverified:")
            ):
                current_member_subject = member_subject_id
            changed = (
                requested_status != current_status
                or current_member_subject != existing.get("memberSubjectId")
            )
            if changed:
                existing["status"] = requested_status
                existing["memberSubjectId"] = current_member_subject
                existing["relationshipEpoch"] = int(existing.get("relationshipEpoch") or 1) + 1
                existing["updatedAt"] = self._now()
            return deepcopy(existing)

    def get_family_relationship(
        self,
        owner_subject_id: str,
        relationship_id: str,
    ) -> Optional[Dict[str, Any]]:
        with self._delegated_access_lock:
            relationship = self._family_relationships.get(relationship_id)
            if relationship is None or relationship.get("ownerSubjectId") != owner_subject_id:
                return None
            return deepcopy(relationship)

    def get_family_relationship_for_participant(
        self,
        relationship_id: str,
        participant_subject_id: str,
    ) -> Optional[Dict[str, Any]]:
        with self._delegated_access_lock:
            relationship = self._family_relationships.get(relationship_id)
            if relationship is None or participant_subject_id not in {
                relationship.get("ownerSubjectId"),
                relationship.get("memberSubjectId"),
            }:
                return None
            return deepcopy(relationship)

    def get_family_relationship_by_member(
        self,
        owner_subject_id: str,
        family_member_id: str,
    ) -> Optional[Dict[str, Any]]:
        with self._delegated_access_lock:
            for relationship in self._family_relationships.values():
                if (
                    relationship.get("ownerSubjectId") == owner_subject_id
                    and relationship.get("familyMemberId") == family_member_id
                ):
                    return deepcopy(relationship)
        return None

    def list_family_relationships(self, owner_subject_id: str) -> List[Dict[str, Any]]:
        with self._delegated_access_lock:
            values = [
                deepcopy(item)
                for item in self._family_relationships.values()
                if item.get("ownerSubjectId") == owner_subject_id
            ]
        return sorted(values, key=lambda item: (str(item.get("createdAt") or ""), str(item.get("id") or "")))

    def list_family_relationships_for_participant(
        self,
        participant_subject_id: str,
    ) -> List[Dict[str, Any]]:
        with self._delegated_access_lock:
            values = [
                deepcopy(item)
                for item in self._family_relationships.values()
                if participant_subject_id
                in {item.get("ownerSubjectId"), item.get("memberSubjectId")}
            ]
        return sorted(
            values,
            key=lambda item: (
                str(item.get("createdAt") or ""),
                str(item.get("id") or ""),
            ),
        )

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
        source_object_ids: List[Tuple[str, str]] = []
        with self._delegated_access_lock:
            receipt_key = (relationship_id, command_id_hash)
            existing_receipt = self._family_relationship_termination_receipts.get(receipt_key)
            if existing_receipt is not None:
                if existing_receipt.get("payloadHash") != payload_hash:
                    return {"errorCode": "relationshipTerminationCommandConflict"}
                replay = deepcopy(existing_receipt)
                replay["deduplicated"] = True
                return replay
            relationship = self._family_relationships.get(relationship_id)
            if relationship is None or actor_subject_id not in {
                relationship.get("ownerSubjectId"),
                relationship.get("memberSubjectId"),
            }:
                return {"errorCode": "relationshipParticipantRequired"}
            owner_subject_id = str(relationship.get("ownerSubjectId") or "")
            member_subject_id = str(relationship.get("memberSubjectId") or "")
            actor_role = "owner" if actor_subject_id == owner_subject_id else "member"
            current_epoch = int(relationship.get("relationshipEpoch") or 1)
            already_terminated = str(relationship.get("status") or "") == "revoked"
            if not already_terminated and current_epoch != expected_epoch:
                return {"errorCode": "relationshipEpochMismatch"}

            revoked_access_grant_count = 0
            revoked_contribution_grant_count = 0
            withdrawn_pending_count = 0
            retained_accepted_sources: set[str] = set()
            if not already_terminated:
                relationship["status"] = "revoked"
                relationship["relationshipEpoch"] = current_epoch + 1
                relationship["grantEpoch"] = int(relationship.get("grantEpoch") or 0) + 1
                relationship["updatedAt"] = terminated_at_iso
                for member in self._family_members.get(owner_subject_id, []):
                    if str(member.get("id") or "") != str(
                        relationship.get("familyMemberId") or ""
                    ):
                        continue
                    member["accessStatus"] = "revoked"
                    member["invitationStatus"] = "revoked"
                    member["isOnline"] = False
                    member["revokedAt"] = terminated_at_iso
                    member["lastUpdated"] = "家庭关系已解除"
                for grant in self._access_grants.values():
                    if grant.get("relationshipId") != relationship_id or grant.get("status") != "active":
                        continue
                    grant["status"] = "revoked"
                    grant["rowVersion"] = int(grant.get("rowVersion") or 0) + 1
                    grant["revokedAt"] = terminated_at_iso
                    grant["updatedAt"] = terminated_at_iso
                    self._grant_events.setdefault(str(grant.get("id") or ""), []).append(
                        {
                            "id": f"grant_event_{uuid.uuid4().hex}",
                            "grantId": grant.get("id"),
                            "relationshipId": relationship_id,
                            "eventType": "revoked",
                            "actorSubjectId": actor_subject_id,
                            "grantVersion": grant["rowVersion"],
                            "reason": "relationshipTerminated",
                            "occurredAt": terminated_at_iso,
                        }
                    )
                    revoked_access_grant_count += 1
                for grant in self._owner_truth_family_contribution_grants.values():
                    if grant.get("relationshipId") != relationship_id or grant.get("status") != "active":
                        continue
                    grant_id = str(grant.get("id") or "")
                    grant["status"] = "revoked"
                    grant["rowVersion"] = int(grant.get("rowVersion") or 0) + 1
                    grant["revokeCommandIdHash"] = hashlib.sha256(
                        f"{command_id_hash}:{grant_id}".encode("utf-8")
                    ).hexdigest()
                    grant["revokePayloadHash"] = hashlib.sha256(
                        f"{payload_hash}:{grant_id}".encode("utf-8")
                    ).hexdigest()
                    grant["revokedAt"] = terminated_at_iso
                    grant["revocationReason"] = "relationshipTerminated"
                    grant["updatedAt"] = terminated_at_iso
                    revoked_contribution_grant_count += 1
                for submission in self._owner_truth_family_contribution_submissions.values():
                    if submission.get("relationshipId") != relationship_id:
                        continue
                    status = str(submission.get("status") or "")
                    if status == "accepted" and submission.get("sourceId"):
                        retained_accepted_sources.add(str(submission["sourceId"]))
                    if status != "pendingReview":
                        continue
                    submission["status"] = "withdrawn"
                    submission["rowVersion"] = int(submission.get("rowVersion") or 0) + 1
                    submission["updatedAt"] = terminated_at_iso
                    submission["decisionReason"] = "relationshipTerminated"
                    submission_id = str(submission.get("id") or "")
                    self._family_contribution_disposal_queue.setdefault(
                        submission_id,
                        {
                            "submissionId": submission_id,
                            "relationshipId": relationship_id,
                            "grantId": str(submission.get("grantId") or ""),
                            "ownerSubjectId": owner_subject_id,
                            "contributorSubjectId": member_subject_id,
                            "state": "pending",
                            "reason": "relationshipTerminated",
                            "enqueuedAt": terminated_at_iso,
                        },
                    )
                    if submission.get("sourceObjectId"):
                        source_object_ids.append(
                            (
                                str(submission.get("vaultId") or owner_subject_id),
                                str(submission["sourceObjectId"]),
                            )
                        )
                    withdrawn_pending_count += 1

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
                "relationshipEpoch": int(relationship.get("relationshipEpoch") or current_epoch),
                "revokedAccessGrantCount": revoked_access_grant_count,
                "revokedContributionGrantCount": revoked_contribution_grant_count,
                "withdrawnPendingContributionCount": withdrawn_pending_count,
                "retainedAcceptedSourceCount": len(retained_accepted_sources),
                "acceptedSourceDisposition": "retainedWithProvenance",
                "publicationGrantDisposition": "preservedRequiresOwnerAction",
                "accountsDeleted": False,
                "terminatedAt": terminated_at_iso,
                "commandIdHash": command_id_hash,
                "payloadHash": payload_hash,
            }
            self._family_relationship_termination_receipts[receipt_key] = deepcopy(receipt)
        for vault_id, source_object_id in source_object_ids:
            self._owner_truth_media_source_object_repository.revoke_access_for_family_contribution(
                vault_id=vault_id,
                source_object_id=source_object_id,
            )
        return deepcopy(receipt)

    def list_family_contribution_disposal_queue(
        self,
        *,
        relationship_id: str,
    ) -> List[Dict[str, Any]]:
        with self._delegated_access_lock:
            return [
                deepcopy(item)
                for item in self._family_contribution_disposal_queue.values()
                if item.get("relationshipId") == relationship_id
            ]

    def update_family_relationship_status(
        self,
        owner_subject_id: str,
        relationship_id: str,
        *,
        status: str,
        expected_epoch: int,
    ) -> Optional[Dict[str, Any]]:
        with self._delegated_access_lock:
            relationship = self._family_relationships.get(relationship_id)
            if (
                relationship is None
                or relationship.get("ownerSubjectId") != owner_subject_id
                or int(relationship.get("relationshipEpoch") or 1) != expected_epoch
            ):
                return None
            relationship["status"] = status
            relationship["relationshipEpoch"] = expected_epoch + 1
            relationship["updatedAt"] = self._now()
            return deepcopy(relationship)

    def create_access_grant(self, grant: Dict[str, Any]) -> Dict[str, Any]:
        candidate = deepcopy(grant)
        grant_id = str(candidate.get("id") or "").strip()
        relationship_id = str(candidate.get("relationshipId") or "").strip()
        with self._delegated_access_lock:
            if not grant_id or grant_id in self._access_grants:
                raise ValueError("access grant id conflict")
            relationship = self._family_relationships.get(relationship_id)
            if relationship is None:
                raise ValueError("family relationship not found")
            self._access_grants[grant_id] = candidate
            self._append_grant_event_locked(candidate, "granted", reason="ownerGranted")
            self._bump_relationship_grant_epoch_locked(relationship)
            return deepcopy(candidate)

    def get_access_grant(self, grant_id: str) -> Optional[Dict[str, Any]]:
        with self._delegated_access_lock:
            grant = self._access_grants.get(grant_id)
            return None if grant is None else deepcopy(grant)

    def list_access_grants(
        self,
        *,
        owner_subject_id: str,
        relationship_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        with self._delegated_access_lock:
            values = [
                deepcopy(item)
                for item in self._access_grants.values()
                if item.get("grantorSubjectId") == owner_subject_id
                and (relationship_id is None or item.get("relationshipId") == relationship_id)
            ]
        return sorted(values, key=lambda item: (str(item.get("createdAt") or ""), str(item.get("id") or "")))

    def revoke_access_grant(
        self,
        owner_subject_id: str,
        grant_id: str,
        *,
        expected_version: int,
        revoked_at_iso: str,
        reason: str,
    ) -> Optional[Dict[str, Any]]:
        with self._delegated_access_lock:
            grant = self._access_grants.get(grant_id)
            if grant is None or grant.get("grantorSubjectId") != owner_subject_id:
                return None
            if int(grant.get("rowVersion") or 1) != expected_version:
                return None
            if grant.get("status") != "revoked":
                grant["status"] = "revoked"
                grant["revokedAt"] = revoked_at_iso
                grant["updatedAt"] = revoked_at_iso
                grant["rowVersion"] = expected_version + 1
                self._append_grant_event_locked(grant, "revoked", reason=reason)
                relationship = self._family_relationships.get(str(grant.get("relationshipId") or ""))
                if relationship is not None:
                    self._bump_relationship_grant_epoch_locked(relationship)
            return deepcopy(grant)

    def revoke_all_access_grants_for_subject(
        self,
        subject_id: str,
        *,
        revoked_at_iso: str,
        reason: str,
    ) -> int:
        revoked_count = 0
        with self._delegated_access_lock:
            for grant in self._access_grants.values():
                if grant.get("status") != "active":
                    continue
                if subject_id not in {
                    grant.get("grantorSubjectId"),
                    grant.get("granteeSubjectId"),
                }:
                    continue
                grant["status"] = "revoked"
                grant["revokedAt"] = revoked_at_iso
                grant["updatedAt"] = revoked_at_iso
                grant["rowVersion"] = int(grant.get("rowVersion") or 1) + 1
                self._append_grant_event_locked(grant, "revoked", reason=reason)
                relationship = self._family_relationships.get(str(grant.get("relationshipId") or ""))
                if relationship is not None:
                    self._bump_relationship_grant_epoch_locked(relationship)
                revoked_count += 1
        return revoked_count

    def revoke_all_access_grants_for_relationship(
        self,
        owner_subject_id: str,
        relationship_id: str,
        *,
        revoked_at_iso: str,
        reason: str,
    ) -> int:
        revoked_count = 0
        with self._delegated_access_lock:
            for grant in self._access_grants.values():
                if grant.get("status") != "active":
                    continue
                if grant.get("grantorSubjectId") != owner_subject_id:
                    continue
                if grant.get("relationshipId") != relationship_id:
                    continue
                grant["status"] = "revoked"
                grant["revokedAt"] = revoked_at_iso
                grant["updatedAt"] = revoked_at_iso
                grant["rowVersion"] = int(grant.get("rowVersion") or 1) + 1
                self._append_grant_event_locked(
                    grant,
                    "revoked",
                    reason=reason,
                    actor_subject_id=owner_subject_id,
                )
                revoked_count += 1
            relationship = self._family_relationships.get(relationship_id)
            if revoked_count and relationship is not None:
                self._bump_relationship_grant_epoch_locked(relationship)
        return revoked_count

    def record_access_grant_receipt(
        self,
        grant: Dict[str, Any],
        *,
        actor_subject_id: str,
        operation: str,
    ) -> Dict[str, Any]:
        with self._delegated_access_lock:
            stored = self._access_grants.get(str(grant.get("id") or ""))
            if stored is None or stored.get("status") != "active":
                raise ValueError("active access grant is required for receipt")
            event = self._append_grant_event_locked(
                stored,
                "accessed",
                reason=f"authorized:{operation}",
                actor_subject_id=actor_subject_id,
            )
            return deepcopy(event)

    def list_grant_events(self, grant_id: str) -> List[Dict[str, Any]]:
        with self._delegated_access_lock:
            return deepcopy(self._grant_events.get(grant_id, []))

    def list_access_receipts(
        self,
        *,
        owner_subject_id: str,
        grant_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        with self._delegated_access_lock:
            receipts: List[Dict[str, Any]] = []
            for stored_grant_id, events in self._grant_events.items():
                if grant_id is not None and stored_grant_id != grant_id:
                    continue
                grant = self._access_grants.get(stored_grant_id)
                if grant is None or grant.get("grantorSubjectId") != owner_subject_id:
                    continue
                for event in events:
                    if event.get("eventType") != "accessed":
                        continue
                    receipts.append(self._access_receipt_payload(grant, event))
            return sorted(
                deepcopy(receipts),
                key=lambda item: (str(item.get("occurredAt") or ""), str(item["id"])),
            )

    def _append_grant_event_locked(
        self,
        grant: Dict[str, Any],
        event_type: str,
        *,
        reason: str,
        actor_subject_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        event = {
            "id": f"grant_event_{uuid.uuid4().hex}",
            "grantId": grant["id"],
            "relationshipId": grant["relationshipId"],
            "eventType": event_type,
            "actorSubjectId": actor_subject_id or grant["grantorSubjectId"],
            "grantVersion": int(grant.get("rowVersion") or 1),
            "reason": reason,
            "occurredAt": self._now(),
        }
        self._grant_events.setdefault(str(grant["id"]), []).append(event)
        return event

    @staticmethod
    def _access_receipt_payload(
        grant: Dict[str, Any],
        event: Dict[str, Any],
    ) -> Dict[str, Any]:
        reason = str(event.get("reason") or "")
        operation = reason.split(":", 1)[1] if reason.startswith("authorized:") else ""
        return {
            "id": event["id"],
            "decision": "allow",
            "grantId": grant["id"],
            "relationshipId": grant["relationshipId"],
            "ownerSubjectId": grant["grantorSubjectId"],
            "granteeSubjectId": event["actorSubjectId"],
            "purpose": grant["purpose"],
            "operation": operation,
            "resourceType": grant["resourceType"],
            "resourceId": grant.get("resourceId"),
            "grantVersion": event["grantVersion"],
            "occurredAt": event["occurredAt"],
        }

    def _bump_relationship_grant_epoch_locked(self, relationship: Dict[str, Any]) -> None:
        relationship["grantEpoch"] = int(relationship.get("grantEpoch") or 0) + 1
        relationship["updatedAt"] = self._now()

    def accept_family_member(self, user_id: str, member_id: str, phone: str, accepted_subject_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        with self._delegated_access_lock:
            members = self._family_members.get(user_id, [])
            normalized_phone = self._normalized_phone(phone)
            for index, item in enumerate(members):
                if item.get("id") != member_id:
                    continue
                expected_phone = self._normalized_phone(str(item.get("phone") or ""))
                if expected_phone and normalized_phone != expected_phone:
                    return None
                if item.get("accessStatus") == "revoked" or item.get("invitationStatus") == "revoked":
                    return None
                if accepted_subject_id and item.get("acceptedUserId") not in (None, "", accepted_subject_id):
                    return None
                if item.get("accessStatus") == "active" and item.get("invitationStatus") == "accepted":
                    accepted = deepcopy(item)
                    accepted["ownerUserId"] = user_id
                    return accepted
                accepted = deepcopy(item)
                accepted["accessStatus"] = "active"
                accepted["invitationStatus"] = "accepted"
                accepted["isOnline"] = True
                accepted["acceptedAt"] = self._now()
                accepted["lastUpdated"] = "刚刚接受邀请"
                accepted["ownerUserId"] = user_id
                if accepted_subject_id:
                    accepted["acceptedUserId"] = accepted_subject_id
                members[index] = accepted
                return deepcopy(accepted)
            return None

    def accept_family_invitation_code(self, invitation_code: str, phone: str, accepted_subject_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        with self._delegated_access_lock:
            normalized_code = invitation_code.strip()
            if not normalized_code:
                return None
            normalized_phone = self._normalized_phone(phone)
            for user_id, members in self._family_members.items():
                for index, item in enumerate(members):
                    if str(item.get("invitationCode") or "").strip() != normalized_code:
                        continue
                    expected_phone = self._normalized_phone(str(item.get("phone") or ""))
                    if expected_phone and normalized_phone != expected_phone:
                        return None
                    if item.get("accessStatus") == "revoked" or item.get("invitationStatus") == "revoked":
                        return None
                    if accepted_subject_id and item.get("acceptedUserId") not in (None, "", accepted_subject_id):
                        return None
                    if item.get("accessStatus") == "active" and item.get("invitationStatus") == "accepted":
                        accepted = deepcopy(item)
                        accepted["ownerUserId"] = user_id
                        return accepted
                    accepted = deepcopy(item)
                    accepted["accessStatus"] = "active"
                    accepted["invitationStatus"] = "accepted"
                    accepted["isOnline"] = True
                    accepted["acceptedAt"] = self._now()
                    accepted["lastUpdated"] = "刚刚接受邀请"
                    accepted["ownerUserId"] = user_id
                    if accepted_subject_id:
                        accepted["acceptedUserId"] = accepted_subject_id
                    members[index] = accepted
                    return deepcopy(accepted)
            return None

    def revoke_family_member(self, user_id: str, member_id: str) -> Optional[Dict[str, Any]]:
        members = self._family_members.get(user_id, [])
        for index, item in enumerate(members):
            if item.get("id") != member_id:
                continue
            revoked = deepcopy(item)
            revoked["accessStatus"] = "revoked"
            revoked["invitationStatus"] = "revoked"
            revoked["isOnline"] = False
            revoked["revokedAt"] = self._now()
            revoked["lastUpdated"] = "访问已撤回"
            members[index] = revoked
            return deepcopy(revoked)
        return None

    def save_care_snapshot(
        self,
        user_id: str,
        snapshot: Dict[str, Any],
        viewer_family_member_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        item = {
            "id": self._new_resource_id("care"),
            "userId": user_id,
            "viewerFamilyMemberID": viewer_family_member_id,
            "snapshot": deepcopy(snapshot),
            "createdAt": self._now(),
        }
        self._care_snapshots.setdefault(user_id, []).insert(0, item)
        return deepcopy(item)

    def get_latest_care_snapshot(
        self,
        user_id: str,
        viewer_family_member_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        snapshots = self._care_snapshots.get(user_id, [])
        for item in snapshots:
            if item.get("viewerFamilyMemberID") == viewer_family_member_id:
                return deepcopy(item)
        return None

    def list_care_snapshots(
        self,
        user_id: str,
        viewer_family_member_id: Optional[str] = None,
        limit: int = 7,
    ) -> List[Dict[str, Any]]:
        snapshots = self._care_snapshots.get(user_id, [])
        filtered = [
            item for item in snapshots
            if item.get("viewerFamilyMemberID") == viewer_family_member_id
        ]
        return deepcopy(filtered[:max(1, min(limit, 30))])

    @staticmethod
    def _assert_resource_owner(
        resources: Dict[str, List[Dict[str, Any]]],
        user_id: str,
        resource_id: str,
    ) -> None:
        for existing_user_id, items in resources.items():
            if existing_user_id == user_id:
                continue
            if any(str(item.get("id") or "") == resource_id for item in items):
                raise ResourceOwnershipConflict("resource id belongs to another owner")

    @staticmethod
    def _new_resource_id(prefix: str) -> str:
        return f"{prefix}_{uuid.uuid4().hex}"

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()

    @staticmethod
    def _normalized_phone(phone: str) -> str:
        return "".join(ch for ch in phone if ch.isdigit())

    @staticmethod
    def _account_delete_retention_delta():
        from datetime import timedelta
        return timedelta(days=30)

    @staticmethod
    def _parse_iso_datetime(value: str) -> datetime:
        if not value:
            return datetime.min.replace(tzinfo=timezone.utc)
        return datetime.fromisoformat(value.replace("Z", "+00:00"))

    @staticmethod
    def _same_digital_human_context(left: Dict[str, Any], right: Dict[str, Any]) -> bool:
        return all(
            left.get(key) == right.get(key)
            for key in ("resourceKey", "userId", "deviceId", "personaId", "scene", "lifecycleMode")
        )

    def _active_digital_human_session_count(self, resource_key: str) -> int:
        return sum(
            1
            for lease in self._digital_human_sessions.values()
            if lease.get("status") == "active" and lease.get("resourceKey") == resource_key
        )

    @staticmethod
    def _inactive_digital_human_outcome(lease: Dict[str, Any]) -> str:
        if lease.get("status") == "released":
            return "alreadyReleased"
        if lease.get("status") == "expired":
            return "expired"
        return "inactive"
