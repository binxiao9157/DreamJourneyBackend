from contextlib import asynccontextmanager, nullcontext
import asyncio
from dataclasses import replace
import hashlib
import json
import logging
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from threading import RLock
from typing import Any, Dict, Mapping, Optional, Tuple
from urllib.parse import quote
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import ValidationError

try:
    from fastapi import BackgroundTasks, FastAPI, HTTPException, Query, Request, WebSocket
    from fastapi.responses import FileResponse, JSONResponse, Response
    from starlette.background import BackgroundTask
except ImportError as exc:  # pragma: no cover - exercised only without runtime deps
    raise RuntimeError("FastAPI is not installed. Run `pip install -r requirements.txt`.") from exc

from app.services.profile_avatar import normalize_avatar
from app.core.config import settings
from app.observability.metric_dispatch import OperationMetricDispatcher
from app.observability.voice_launch_diagnostics import VoiceLaunchDiagnosticQueue
from app.observability.events import EvidenceEventConflict
from app.services.owner_truth_live_recovery import (
    PROTOCOL as LIVE_RECOVERY_PROTOCOL, LiveRecoveryConflict,
)
from app.services.owner_truth_live_long_memory import (
    LiveLongMemoryBudgetPolicy,
    LiveLongMemoryRunIdentity,
)
from app.async_effects.contracts import is_async_effect_store_ready
from app.async_effects.worker_activation import (
    OwnerTruthWorkerKind,
    evaluate_owner_truth_worker_activation,
)
from app.services.amap import AMapDistrictProxy
from app.services.apns_delivery import (
    APNSConfiguration,
    APNSDeliveryError,
    APNSDeliveryService,
    AppleTokenAPNSProvider,
    EphemeralAPNSTokenVault,
    FakeAPNSProvider,
)
from app.services.apns_postgres_outbox import (
    EncryptedPostgresAPNSTokenVault,
    PostgresAPNSPersistence,
)
from app.services.auth_sessions import AuthSessionError, AuthSessionService
from app.services.authorization_policy import (
    CrossAccountAuthorizationPolicy,
    owner_authority_claims,
)
from app.services.data_rights_adapter import (
    completed_account_delete_execution,
    make_account_delete_request,
)
from app.services.data_rights_contract import (
    DataRightsCommandConflict,
    DataRightsContractError,
)
from app.services.data_rights_evidence_projection import (
    DataRightsEvidenceProjectionError,
    build_data_rights_evidence_projection,
)
from app.services.data_rights_external_effect_receipts import (
    DataRightsExternalEffectReceipt,
)
from app.services.data_rights_module_inventory import build_module_owned_data_export
from app.services.data_export_jobs import (
    DATA_EXPORT_DOWNLOADABLE_STATES,
    FORMAL_MEMORY_MARKDOWN_EXPORT_TYPE,
    DataExportJobError,
    DataExportJobStateError,
    create_data_export_download_credential,
    create_data_export_job_record,
    is_data_export_job_expired,
    materialize_data_export_job,
    public_data_export_download_credential,
    public_data_export_job,
)
from app.services.echo_formal_evidence import (
    asks_personal_fact, internal_text, short_location_supported as _short_location_supported, verify_answer,
)
from app.services.formal_memory_markdown_export import (
    FORMAL_MEMORY_MARKDOWN_MIME_TYPE,
    FormalMemoryMarkdownExportError,
    formal_export_current,
    formal_memory_markdown_download,
    materialize_formal_memory_markdown_export_job,
)
from app.services.data_export_package import (
    DataExportPackageError,
    materialize_data_export_package,
)
from app.services.client_compatibility import (
    ClientCompatibilityDecision,
    ClientCompatibilityDecisionRecorder,
    ClientCompatibilityPolicy,
    resolve_client_compatibility_mode,
)
from app.services.deepseek import ArchiveImageAnalysisProviderFactory
from app.services.echo_delayed_reply_effects import ECHO_DELAYED_REPLY_SCHEMA_VERSION
from app.services.digital_human_access import DigitalHumanAccessPolicy
from app.services.delegated_access import (
    AccessGrantCommand,
    AccessGrantPurpose,
    DelegatedAccessError,
    DelegatedAccessService,
    GrantOperation,
    RelationshipLifecycleCommand,
    ResourceScopeType,
    RevokeAccessGrantCommand,
)
from app.services.family_relationship_termination import (
    FamilyRelationshipTerminationCommand,
    FamilyRelationshipTerminationError,
    FamilyRelationshipTerminationService,
)
from app.services.publication_authority import (
    PublicationAuthorityAccessDenied,
    PublicationAuthorityConflict,
    PublicationAuthorityDisabled,
    PublicationAuthorityError,
    PublicationAuthorityNotPublishable,
    PublicationOwnerPublicationSummary,
    PublicationOwnerVersionSummary,
    PublicationAuthorityService,
    PublicationConfirmCommand,
    PublicationConfirmResult,
    PublicationDraftCommand,
    PublicationDraftItemCommand,
    PublicationDraftResult,
    PublicationRevisionDraftCommand,
    PublicationRevisionDraftItemCommand,
)
from app.services.publication_visitor_access import (
    DenyPublicationVisitorEligibilityResolver,
    PublicationGrantIssueCommand,
    PublicationGrantIssueResult,
    PublicationGrantRecipientUnavailable,
    PublicationGrantRevokeCommand,
    PublicationGrantRevokeResult,
    PublicationOwnerGrantSummary,
    PublicationVisitorAccessConflict,
    PublicationVisitorAccessDenied,
    PublicationVisitorAccessDisabled,
    PublicationVisitorAccessError,
    PublicationVisitorAccessService,
    PublicationVisitorAccessUnavailable,
    PublicationVisitorAdultVerificationRequired,
    PublicationVisitorAdmissionResult,
    PublicationVisitorInvitationSummary,
    PublicationVisitorSessionCommand,
)
from app.services.publication_lifecycle_execution import (
    PublicationLifecycleExecutionAccessDenied,
    PublicationLifecycleExecutionCommand,
    PublicationLifecycleExecutionConflict,
    PublicationLifecycleExecutionDisabled,
    PublicationLifecycleExecutionError,
    PublicationLifecycleExecutionResult,
    PublicationLifecycleExecutionService,
    PublicationLifecycleExecutionUnavailable,
    PUBLICATION_LIFECYCLE_EXECUTION_SCHEMA_VERSION,
)
from app.services.publication_external_cleanup import (
    PublicationExternalCleanupCoordinator,
    PublicationExternalCleanupError,
)
from app.services.publication_visitor_reader import PublicationVisitorReaderService
from app.services.family_visitor_v4_routing import FamilyVisitorV4RoutingPolicy
from app.services.family_echo_access import authorize_family_echo, binding_is_current, received_echo_members
from app.services.identity_bindings import (
    IdentityChallengeConfigurationError,
    IdentityChallengeDeliveryError,
    IdentityChallengeRateLimited,
    IdentityChallengeStateUnavailable,
    IdentityChallengeValidationError,
    IdentityChallengeVerificationFailed,
    legacy_phone_login_enabled,
    make_identity_binding_service,
)
from app.services.in_app_message_center import (
    IN_APP_MESSAGE_CENTER_SCHEMA_VERSION,
    InAppMessageCenterCommandConflict,
    InAppMessageCenterError,
    InAppMessageCenterNotFound,
    InAppMessageCenterService,
)
from app.services.test_account_allowlist import (
    TestAccountAuthorizationConflict,
    TestAccountAllowlistConflict,
    TestAccountAllowlistDisabled,
    TestAccountAllowlistNotFound,
    TestAccountAllowlistValidationError,
    make_test_account_allowlist_service,
)
from app.services.test_account_admin_auth import (
    TestAccountAdminAuthenticationFailed,
    TestAccountAdminAuthUnavailable,
    TestAccountAdminLoginLimiter,
    TestAccountAdminRateLimited,
    make_test_account_admin_auth_service,
)
from app.services.privacy import (
    filter_syncable_graph,
    sanitize_archive_item_payload,
    sanitize_care_snapshot_payload,
    sanitize_image_analysis_payload,
    sanitize_knowledge_extraction_payload,
    sanitize_mailbox_letter_payload,
)
from app.services.owner_truth_source import (
    ArchiveOwnerTruthCompatibilityFacade,
    OwnerTruthSourceAsyncEffectCommandService,
)
from app.services.owner_truth_media_source_object import (
    MediaDeletionCommand,
    OwnerTruthMediaAccessRevoked,
    MediaUploadIntentCommand,
    OwnerTruthMediaAuthorityEpochConflict,
    OwnerTruthMediaCaptureUnavailable,
    OwnerTruthMediaIngestionError,
    OwnerTruthMediaIngestionService,
    OwnerTruthMediaKindProductClosed,
    OwnerTruthMediaUploadConflict,
    OwnerTruthMediaUploadExpired,
    OwnerTruthMediaUploadInvalid,
    OwnerTruthMediaUploadNotFound,
    OwnerTruthMediaUploadTokenInvalid,
    OwnerTruthMediaVaultNotFound,
    build_media_content_safety_scanner,
    build_private_media_object_store,
)
from app.services.owner_truth_media_deletion import (
    OwnerTruthMediaDeletionCoordinator,
    OwnerTruthMediaDeletionError,
)
from app.services.owner_truth_media_processing import (
    OwnerTruthMediaProcessingCoordinator,
    OwnerTruthMediaProcessingError,
)
from app.services.owner_truth_family_contribution import (
    CreateFamilyContributionGrantCommand,
    FAMILY_CONTRIBUTION_ADMISSION_FORMAL,
    FAMILY_CONTRIBUTION_FORMAL_ADMISSION_MODES,
    ReviewFamilyContributionSubmissionCommand,
    OwnerTruthFamilyContributionError,
    OwnerTruthFamilyContributionService,
    RevokeFamilyContributionGrantCommand,
    SubmitFamilyContributionForReviewCommand,
    SubmitFamilyContributionTextCommand,
)
from app.domain.owner_truth.candidate_decisions import (
    CandidateReviewAction,
    OwnerTruthCandidateReviewAccessDenied,
    OwnerTruthCandidateReviewCommand,
    OwnerTruthCandidateReviewConflict,
    OwnerTruthCandidateReviewError,
    OwnerTruthCandidateReviewSourceInactive,
    OwnerTruthCandidateVersionConflict,
)
from app.domain.owner_truth.memory_changeset_group import (
    OwnerTruthMemoryChangeSetGroupCommand,
    OwnerTruthMemoryChangeSetGroupDependency,
    OwnerTruthMemoryChangeSetGroupSelection,
)
from app.domain.owner_truth.interview_candidate_batch_decision import (
    OwnerTruthInterviewCandidateBatchAcceptCommand,
    OwnerTruthInterviewCandidateBatchDecisionConflict,
    OwnerTruthInterviewCandidateBatchDecisionError,
    OwnerTruthInterviewCandidateBatchDecisionNotReady,
    OwnerTruthInterviewCandidateBatchDecisionSingleReviewRequired,
    OwnerTruthInterviewCandidateBatchSelection,
)
from app.domain.owner_truth.interview_candidate_review import (
    OwnerTruthInterviewCandidateReviewAccessDenied,
    OwnerTruthInterviewCandidateReviewConflict,
    OwnerTruthInterviewCandidateReviewError,
    OwnerTruthInterviewCandidateReviewSourceInactive,
)
from app.domain.owner_truth.interview_candidate_proposal import (
    AdmitInterviewReviewBatchForCandidateProposalCommand,
    OwnerTruthInterviewCandidateProposalAccessDenied,
    OwnerTruthInterviewCandidateProposalConflict,
    OwnerTruthInterviewCandidateProposalError,
    OwnerTruthInterviewCandidateProposalVersionConflict,
)
from app.domain.owner_truth.interview_candidate_single_review import (
    OwnerTruthInterviewCandidateSingleReviewBatchRequired,
    OwnerTruthInterviewCandidateSingleReviewCommand,
    OwnerTruthInterviewCandidateSingleReviewConflict,
    OwnerTruthInterviewCandidateSingleReviewError,
    OwnerTruthInterviewCandidateSingleReviewNotReady,
)
from app.domain.owner_truth.contracts import OwnerTruthContractError
from app.domain.owner_truth.conversation import (
    AcknowledgeInterviewReviewBatchCommand,
    AppendInterviewMessageCommand,
    ConversationMessageAuthor,
    ConversationMessageKind,
    EndInterviewSessionCommand,
    InterviewBoundary,
    InterviewPacingEvent,
    OwnerTruthConversationAccessDenied,
    OwnerTruthConversationConflict,
    OwnerTruthConversationError,
    OwnerTruthConversationVersionConflict,
    OwnerTruthInterviewSessionStateConflict,
    OwnerTruthInterviewTurnsPending,
    PauseInterviewForTopicSwitchCommand,
    RecordInterviewPacingCommand,
    RestoreDoNotAskInterviewBoundaryCommand,
    SetInterviewBoundaryCommand,
    StartInterviewSessionCommand,
)
from app.domain.owner_truth.memory_projection import (
    OwnerTruthMemoryProjectionAccessDenied,
    OwnerTruthMemoryProjectionError,
    projection_summary,
)
from app.domain.owner_truth.ontology import OWNER_TRUTH_SCHEMA_VERSION
from app.domain.owner_truth.knowledge_recommendations import RecommendationCandidate
from app.domain.owner_truth.life_map import OwnerTruthLifeMapError
from app.domain.owner_truth.search_documents import OwnerTruthMemorySearchReadError
from app.domain.owner_truth.thread_summary import OwnerTruthThreadSummaryError
from app.domain.owner_truth.topic_shift_detection import TopicShiftDetector
from app.domain.owner_truth.source_commands import (
    CreateTextSourceCommand,
    OwnerTruthCommandAuthorizationCapture,
    OwnerTruthCommandContext,
    OwnerTruthSourceAuthorityEpochConflict,
    OwnerTruthSourceCommandConflict,
    OwnerTruthSourceVersionConflict,
)
from app.services.owner_truth_candidate_review import OwnerTruthCandidateReviewService
from app.services.owner_truth_memory_changeset_group_review import (
    OwnerTruthMemoryChangeSetGroupReviewService,
)
from app.services.owner_truth_interview_candidate_batch_decision import (
    OwnerTruthInterviewCandidateBatchDecisionService,
)
from app.services.owner_truth_interview_candidate_memory_activation import (
    OwnerTruthInterviewCandidateMemoryActivationCommand,
    OwnerTruthInterviewCandidateMemoryActivationInboxReadService,
    OwnerTruthInterviewCandidateMemoryProjectionRecoveryInboxReadService,
    OwnerTruthInterviewCandidateMemoryActivationService,
)
from app.services.owner_truth_interview_candidate_review import (
    OwnerTruthInterviewCandidateConfirmationInboxReadService,
    OwnerTruthInterviewCandidateReviewReadService,
)
from app.services.owner_truth_interview_candidate_proposal import (
    OwnerTruthInterviewCandidateProposalService,
    OwnerTruthInterviewCandidateProposalStatusService,
)
from app.services.owner_truth_interview_decision_audit import (
    OwnerTruthInterviewDecisionAuditCommand,
    OwnerTruthInterviewDecisionAuditService,
)
from app.services.owner_truth_do_not_ask_reactivation_preflight import (
    OwnerTruthDoNotAskReactivationPreflightService,
)
from app.services.owner_truth_topic_shift_preflight import (
    OwnerTruthTopicShiftPreflightService,
)
from app.services.owner_truth_interview_session_read import (
    OwnerTruthInterviewSessionReadService,
)
from app.services.owner_truth_interview_session_orchestration import (
    InterviewSessionOrchestrationSignals,
    OwnerTruthInterviewSessionOrchestrationError,
    OwnerTruthInterviewSessionOrchestrationService,
)
from app.services.owner_truth_interview_session_outcome_read import (
    OWNER_TRUTH_INTERVIEW_SESSION_OUTCOME_PRESENTATION_SCHEMA_VERSION,
    OwnerTruthInterviewSessionOutcomeReadAccessDenied,
    OwnerTruthInterviewSessionOutcomeReadError,
    OwnerTruthInterviewSessionOutcomeReadService,
    interview_session_outcome_presentation,
)
from app.services.owner_truth_life_map_read import (
    OWNER_TRUTH_LIFE_MAP_PRESENTATION_SCHEMA_VERSION,
    OwnerTruthLifeMapReadAccessDenied,
    OwnerTruthLifeMapReadService,
    life_map_presentation,
)
from app.services.owner_truth_memory_search_read import (
    OWNER_TRUTH_MEMORY_SEARCH_PRESENTATION_SCHEMA_VERSION,
    OwnerTruthMemorySearchReadAccessDenied,
    OwnerTruthMemorySearchReadService,
    memory_search_presentation,
)
from app.services.owner_truth_memory_search_hybrid import OwnerTruthMemorySearchHybridRanker
from app.services.owner_truth_memory_search_embedding_runtime import (
    build_configured_embedding_provider,
)
from app.services.owner_truth_memory_search_projection import (
    OwnerTruthMemorySearchDocumentProjectionService,
    OwnerTruthMemorySearchProjectionAccessDenied,
)
from app.services.owner_truth_thread_summary_projection import (
    OwnerTruthThreadSummaryProjectionAccessDenied,
    OwnerTruthThreadSummaryProjectionService,
)
from app.services.owner_truth_conversation import OwnerTruthConversationService
from app.services.owner_truth_interview_candidate_single_review import (
    OwnerTruthInterviewCandidateSingleReviewService,
)
from app.services.owner_truth_kblite_compatibility import (
    OwnerTruthKBLiteCompatibilityReadService,
    compatibility_read_envelope as kblite_compatibility_read_envelope,
    compatibility_summary as kblite_compatibility_summary,
)
from app.services.owner_truth_context_shadow import (
    OwnerTruthContextShadowReadService,
    context_shadow_summary,
)
from app.services.owner_truth_context_shadow_build import (
    OwnerTruthContextShadowBuildService,
    context_shadow_build_summary,
)
from app.services.owner_truth_context_shadow_compare import (
    OwnerTruthContextShadowCompareService,
)
from app.services.owner_truth_context_materialization import (
    OwnerTruthContextMaterializationService,
    context_materialization_summary,
)
from app.services.owner_truth_context_authority import OwnerTruthContextAuthorityService
from app.services.owner_truth_interview_turn_context import (
    OwnerTruthInterviewTurnContextService,
    interview_turn_context_summary,
)
from app.services.owner_truth_interview_review_batch_automation import (
    OwnerTruthInterviewReviewBatchAutomationService,
    review_batch_automation_summary,
)
from app.services.owner_truth_interview_review_batch_inbox import (
    OWNER_TRUTH_INTERVIEW_PENDING_REVIEW_BATCH_INBOX_SCHEMA_VERSION,
    OwnerTruthInterviewPendingReviewBatchInboxReadService,
)
from app.services.echo_provider_timing import echo_phase, observe_echo_request
from app.services.owner_truth_answer_citation import (
    OwnerTruthAnswerCitationCommand,
    OwnerTruthAnswerCitationConflict,
    OwnerTruthAnswerCitationError,
    OwnerTruthAnswerCitationService,
    answer_citation_summary,
)
from app.services.owner_truth_answer_feedback import (
    OwnerTruthAnswerCitationReadNotFound,
    OwnerTruthAnswerCitationReadService,
    OwnerTruthAnswerCitationReadUnavailable,
    OwnerTruthAnswerFeedbackCommand,
    OwnerTruthAnswerFeedbackConflict,
    OwnerTruthAnswerFeedbackError,
    OwnerTruthAnswerFeedbackNotFound,
    OwnerTruthAnswerFeedbackService,
    answer_citation_read_summary,
    answer_feedback_summary,
)
from app.services.owner_truth_knowledge_dimension_confirmation import (
    OwnerTruthKnowledgeDimensionConfirmationAccessDenied,
    OwnerTruthKnowledgeDimensionConfirmationCommand,
    OwnerTruthKnowledgeDimensionConfirmationConflict,
    OwnerTruthKnowledgeDimensionConfirmationError,
    OwnerTruthKnowledgeDimensionConfirmationService,
    OwnerTruthKnowledgeDimensionConfirmationStaleMemory,
    confirmation_summary as knowledge_dimension_confirmation_summary,
)
from app.services.owner_truth_knowledge_recommendation_read import (
    OWNER_TRUTH_KNOWLEDGE_RECOMMENDATION_PLAN_SCHEMA_VERSION,
    OwnerTruthKnowledgeRecommendationReadError,
    OwnerTruthKnowledgeRecommendationReadService,
)
from app.services.owner_truth_knowledge_recommendation_activation import (
    OwnerTruthKnowledgeRecommendationActivationAccessDenied,
    OwnerTruthKnowledgeRecommendationActivationCommand,
    OwnerTruthKnowledgeRecommendationActivationConflict,
    OwnerTruthKnowledgeRecommendationActivationError,
    OwnerTruthKnowledgeRecommendationActivationService,
    OwnerTruthKnowledgeRecommendationActivationStale,
    OwnerTruthKnowledgeRecommendationActivationUnavailable,
    knowledge_recommendation_activation_summary,
)
from app.services.owner_truth_guided_recommendation_activation import (
    OwnerTruthGuidedRecommendationActivationCommand,
    OwnerTruthGuidedRecommendationActivationService,
)
from app.services.owner_truth_knowledge_recommendation_feedback import (
    OwnerTruthGuidedRecommendationFeedbackCommand,
    OwnerTruthKnowledgeRecommendationFeedbackAccessDenied,
    OwnerTruthKnowledgeRecommendationFeedbackCommand,
    OwnerTruthKnowledgeRecommendationFeedbackConflict,
    OwnerTruthKnowledgeRecommendationFeedbackError,
    OwnerTruthKnowledgeRecommendationFeedbackService,
    OwnerTruthKnowledgeRecommendationFeedbackStale,
    guided_recommendation_set_id,
    knowledge_recommendation_feedback_summary,
)
from app.services.owner_truth_thread_summary_read import OwnerTruthThreadSummaryReadService
from app.services.owner_truth_saved_continuation import (
    OwnerTruthSavedContinuationCueAccessDenied,
    OwnerTruthSavedContinuationCueCommand,
    OwnerTruthSavedContinuationCueConflict,
    OwnerTruthSavedContinuationCueError,
    OwnerTruthSavedContinuationCueService,
    OwnerTruthSavedContinuationCueStale,
    saved_continuation_cue_summary,
)
from app.services.owner_truth_thread_preferences import (
    OwnerTruthThreadPreferenceAccessDenied,
    OwnerTruthThreadPreferenceConflict,
    OwnerTruthThreadPreferenceCooldownActive,
    OwnerTruthThreadPreferenceError,
    OwnerTruthThreadPreferenceService,
    OwnerTruthThreadPreferenceUnavailable,
    RestoreCooldownThreadPreferenceCommand,
)
from app.services.owner_truth_correction_request import (
    OwnerTruthCorrectionRequestAccessDenied,
    OwnerTruthCorrectionRequestCommand,
    OwnerTruthCorrectionRequestConflict,
    OwnerTruthCorrectionRequestError,
    OwnerTruthCorrectionRequestService,
    OwnerTruthCorrectionRequestStaleCitation,
    OwnerTruthCorrectionResolutionCommand,
    OwnerTruthCorrectionResolutionConflict,
    OwnerTruthCorrectionResolutionStale,
    correction_resolution_summary,
    correction_request_summary,
)
from app.services.owner_truth_formal_memory import (
    FORMAL_MEMORY_DETAIL_SCHEMA_VERSION,
    FORMAL_MEMORY_LIST_SCHEMA_VERSION,
    OwnerTruthFormalMemoryAccessDenied,
    OwnerTruthFormalMemoryConflict,
    OwnerTruthFormalMemoryCorrectionCommand,
    OwnerTruthFormalMemoryCursor,
    OwnerTruthFormalMemoryError,
    OwnerTruthFormalMemoryFacetFilter,
    OwnerTruthFormalMemoryPreviewRequired,
    OwnerTruthFormalMemoryQuery,
    OwnerTruthFormalMemoryService,
)
from app.services.owner_truth_person_memory_profile import (
    OwnerTruthPersonMemoryProfileService,
)
from app.services.owner_truth_source_records import (
    SOURCE_RECORD_DETAIL_SCHEMA_VERSION,
    SOURCE_RECORD_LIST_SCHEMA_VERSION,
    OwnerTruthSourceRecordAccessDenied,
    OwnerTruthSourceRecordCursor,
    OwnerTruthSourceRecordError,
    OwnerTruthSourceRecordNotFound,
    OwnerTruthSourceRecordQuery,
    OwnerTruthSourceRecordService,
)
from app.services.owner_truth_legacy_migration import (
    OwnerTruthLegacyMigrationAccessDenied,
    OwnerTruthLegacyMigrationConflict,
    OwnerTruthLegacyMigrationError,
    OwnerTruthLegacyMigrationInventoryService,
    OwnerTruthLegacyMigrationUnavailable,
    legacy_migration_summary,
)
from app.services.owner_truth_legacy_backfill import (
    OwnerTruthLegacyBackfillPlanService,
    legacy_backfill_plan_summary,
)
from app.services.owner_truth_b_migration_dry_run import (
    OwnerTruthBMigrationDryRunService,
    owner_truth_b_migration_dry_run_summary,
)
from app.services.owner_truth_legacy_shadow_parity import (
    OwnerTruthLegacyShadowParityService,
    legacy_shadow_parity_summary,
)
from app.services.owner_truth_memory_projection import OwnerTruthMemoryProjectionService
from app.services.echo_public_context import TIME_ZONE_HEADER, clock_context, is_explicit_public_query
from app.services.echo_public_search import (
    LIVE_SEARCH_RULE, LOCATION_PROMPT, PublicSearchResult, PublicSearchService, live_search_configured, public_query, public_search_question,
)
from app.services.formal_memory_conversation_snapshot import (
    FormalMemoryConversationSnapshotError,
    FormalMemoryConversationSnapshotService,
    bind_provider_role_text,
)
from app.domain.owner_truth.echo_exclusions import owner_instruction
from app.services.echo_answer_turns import EchoTurn
from app.services.owner_truth_memory_dialogue import avoid_repeated_question, gap_reply
from app.services.owner_truth_echo_conversation_context import (
    answer_evidence,
    needs_reference_clarification,
    invalid_evidence,
    OwnerTruthEchoConversationContextError,
    OwnerTruthEchoConversationContextService,
    resolve_owner_truth_retrieval_query,
)
from app.services.deepseek import DeepSeekEchoAnswerProxy, DeepSeekKnowledgeExtractionProxy, InvalidFormalEchoAnswer
from app.services.knowledge_store import (
    KB_OPERATION_GOVERNANCE,
    KB_OPERATION_MUTATION,
    KB_OPERATION_SYNC,
    KnowledgeMutationValidationError,
    KnowledgeOperationPayloadConflict,
    KnowledgeRevisionConflict,
)
from app.services.knowledge_extraction import (
    KnowledgeExtractionValidationError,
    empty_evidence_policy,
    filter_extraction_by_evidence,
    normalize_knowledge_extraction_input,
    sanitize_knowledge_extraction_context,
)
from app.services.knowledge_proposal import (
    KnowledgeProposalValidationError,
    build_knowledge_mutation_proposal,
)
from app.services.knowledge_source_ref_audit import audit_knowledge_source_refs
from app.services.knowledge_governance import (
    GOVERNANCE_SCHEMA_VERSION,
    KnowledgeGovernanceNotFound,
    KnowledgeGovernanceValidationError,
    build_knowledge_governance_mutation,
    normalize_knowledge_governance_action,
    summarize_knowledge_governance_mutation,
)
from app.services.passwords import make_password_credential, verify_password
from app.services.password_authentication import (
    PasswordAuthenticationError,
    PasswordAuthenticationService,
)
from app.services.archive_store import (
    ArchiveItemDeletionForbidden,
    ArchiveItemNotFound,
    ArchiveItemOwnershipConflict,
    ResourceOwnershipConflict,
    ResourceVersionConflict,
)
from app.services.provider_runtime import ProviderRuntimeInventory
from app.services.media_release_admission import resolve_media_external_evidence
from app.services.clamav_runtime_evidence import collect_clamav_runtime_evidence
from app.services.production_readiness_report import build_production_readiness_report
from app.services.runtime_capability_control import RuntimeCapabilityControlRegistry
from app.services.runtime_capability_control_collection import (
    RuntimeCapabilityControlCollector,
)
from app.services.runtime_config import RuntimeConfigService
from app.services.safety_policy import (
    HighRiskCapability,
    SafetyPolicy,
    SubjectEligibilityDecision,
    SubjectEligibilityEvidence,
    SubjectEligibilityReason,
    evaluate_subject_eligibility,
)
from app.services.recovery_access import RecoveryAccessPolicy
from app.services.route_authentication import (
    MACHINE_API_AUDIENCE,
    MACHINE_SYSTEM_SCOPES,
    PrincipalKind,
    RequestPrincipal,
    RouteAuthenticationDecision,
    RouteAuthenticationDecisionRecorder,
    RouteAuthenticationPolicy,
    resolve_route_authentication_mode,
    validate_route_authentication_startup,
)
from app.services.readiness import ReadinessService, liveness_payload
from app.services.incident_lifecycle import (
    IncidentLifecycleError,
    IncidentLifecycleService,
)
from app.services.voice_dh_lane_readiness import VoiceDigitalHumanLaneReadinessService
from app.observability.operation_metrics import (
    OperationMetricRecorder,
    summarize_operation_metrics_for_observations,
)
from app.observability.provider_costs import (
    ProviderCostEvidenceRecorder,
    summarize_provider_cost_evidence_for_observations,
)
from app.observability.evidence_manifest import (
    EvidenceManifestError,
    EvidenceManifestService,
)
from app.observability.redaction import provider_error_detail
from app.services.release_policy import (
    ReleasePolicyCommandGate,
    ReleasePolicyDecisionRecorder,
    ReleasePolicyFeatureAccessDenied,
    ReleasePolicyService,
    ReleasePolicySnapshot,
    ReleasePolicyVersionDowngrade,
    normalize_release_policy_audience,
    parse_release_policy_feature_set,
    parse_release_policy_subject_id_set,
)
from app.services.context_packet import ContextPacketBuilder
from app.db.pool import ConnectionPoolExhausted
from app.services.store_factory import close_store, init_store, make_store
from app.services.tokens import TokenService
from app.services.realtime_voice_proxy import (
    RealtimeVoiceAuthorizationRevoked,
    RealtimeVoiceProxyError,
    RealtimeVoiceSessionBroker,
    RealtimeVoiceTrafficLimitExceeded,
    RealtimeVoiceUpstreamUnavailable,
)
from app.services.tts import TencentAudioDrivePCMAdapter, VolcTTSProxy, VoiceCloneTTSProviderFactory
from app.services.time_letters import (
    TimeLetterAccessError,
    dispatch_due_time_letters_for_store,
    time_letter_detail_for_viewer,
)
from app.services.voice_clone import (
    VoiceCloneProviderFactory,
    VoiceCloneProviderUnavailable,
    configured_voice_clone_speaker_ids,
    uses_voice_clone_speaker_pool,
)
from app.services.voice_profile_lifecycle import (
    VoiceProfileLifecycleState,
    apply_voice_profile_lifecycle,
    canonical_lifecycle_state,
    is_voice_profile_synthesizable,
    make_voice_profile_consent,
    make_voice_profile_training_consent_receipt,
    profile_public_projection,
    provider_observed_lifecycle_state,
)
from app.services.voice_profile_deletion_effects import (
    VOICE_PROFILE_PROVIDER_DELETE_RECEIPT_SCHEMA_VERSION,
    enqueue_voice_profile_deletion_effect,
)
from app.services.voice_profile_eligibility import (
    VoiceProfileEligibilityResolution,
    VoiceProfileEligibilityResolver,
)
from app.services.voice_profile_creation_quota import (
    VoiceProfileCreationCommandConflict,
    VoiceProfileCreationLimitReached,
)
from app.services.voice_identity_eligibility import (
    make_voice_identity_eligibility_provider,
)
from app.services.voice_sample_assessment import (
    VoiceSampleAssessment,
    VoiceSampleAssessmentError,
    assess_voice_sample,
)
from app.services.voice_sample_authorization import (
    VoiceSampleAuthorizationError,
    VerifiedVoiceSampleAuthorization,
    issue_voice_sample_authorization_challenge,
    verify_voice_sample_authorization_receipt,
)
from app.services.user_identity import normalized_phone_digits, stable_user_id


app = FastAPI(title=settings.app_name, version="0.1.0")
store = make_store(settings)
RUNTIME_CAPABILITY_CONTROL_REGISTRY = RuntimeCapabilityControlRegistry()
RUNTIME_CAPABILITY_REFRESH_LOCK = RLock()
RUNTIME_CAPABILITY_LAST_REFRESH_MONOTONIC = 0.0
logger = logging.getLogger(__name__)


def _owner_truth_memory_search_hybrid_ranker() -> Optional[OwnerTruthMemorySearchHybridRanker]:
    """Return the configured semantic ranker only after local safety admission.

    This is intentionally constructed from server configuration instead of a
    mutable ``app.state`` test hook.  The builder checks provider selection,
    model/migration compatibility, credentials, and the explicit private-data
    egress approval without making a provider request.  Any incomplete state
    keeps the request on its labelled deterministic fallback.
    """

    provider = build_configured_embedding_provider(settings)
    if provider is None:
        return None
    return OwnerTruthMemorySearchHybridRanker(provider)


def _owner_truth_memory_search_read_service() -> OwnerTruthMemorySearchReadService:
    """Create the request-path search service with optional hybrid wiring."""

    return OwnerTruthMemorySearchReadService(
        store,
        hybrid_ranker=_owner_truth_memory_search_hybrid_ranker(),
    )


def _queue_verified_owner_truth_media_processing(
    context: OwnerTruthCommandContext,
    source_object: Mapping[str, Any],
) -> Mapping[str, Any]:
    """Queue the private processor after verified metadata is written in the request UoW.

    The callback never returns an effect ID, upload URL, or media bytes to the
    client. A queue failure aborts the same request transaction so an object
    cannot be presented as verified without its mandatory processing state.
    """

    try:
        result = OwnerTruthMediaProcessingCoordinator(store).queue_verified_source_object(
            context=context,
            source_object=source_object,
        )
    except OwnerTruthMediaProcessingError as error:
        raise OwnerTruthMediaUploadConflict("media processing could not be queued") from error
    return result.source_object


def _request_owner_truth_media_processing_retry(
    *,
    context: OwnerTruthCommandContext,
    source_object_id: str,
) -> Mapping[str, Any]:
    """Start a new auditable processing generation after a terminal failure.

    Automatic retries keep their existing effect/job. This endpoint is only for
    a later user-directed retry, so it refuses to create a second live job for
    an object which is already queued, processing, or successfully handled.
    """

    source_object = OWNER_TRUTH_MEDIA_INGESTION_SERVICE.get_source_object(
        context=context,
        source_object_id=source_object_id,
    )
    if (
        str(source_object.get("accessState") or "available") != "available"
        or str(source_object.get("state") or "") == "deleted"
    ):
        raise OwnerTruthMediaAccessRevoked("media source object access was revoked")
    OWNER_TRUTH_MEDIA_INGESTION_SERVICE.require_media_kind_allowed(
        source_object.get("mediaKind")
    )
    if str(source_object.get("processingStatus") or "") not in {"failed", "notQueued"}:
        raise OwnerTruthMediaUploadConflict("media processing retry is not eligible")
    return _queue_verified_owner_truth_media_processing(context, source_object)


def _make_owner_truth_media_ingestion_service(
    *,
    queue_processing_on_verified: bool = True,
) -> OwnerTruthMediaIngestionService:
    return OwnerTruthMediaIngestionService(
        store=store,
        object_store=build_private_media_object_store(
            provider=settings.owner_truth_media_storage_provider,
            root=settings.owner_truth_media_storage_root,
            s3_bucket=settings.owner_truth_media_s3_bucket,
            s3_prefix=settings.owner_truth_media_s3_prefix,
            s3_region=settings.owner_truth_media_s3_region,
            s3_endpoint_url=settings.owner_truth_media_s3_endpoint_url,
            s3_access_key_id=settings.owner_truth_media_s3_access_key_id,
            s3_secret_access_key=settings.owner_truth_media_s3_secret_access_key,
            s3_server_side_encryption=settings.owner_truth_media_s3_server_side_encryption,
            s3_kms_key_id=settings.owner_truth_media_s3_kms_key_id,
        ),
        safety_scanner=build_media_content_safety_scanner(
            provider=settings.owner_truth_media_content_safety_provider,
            environment=settings.environment,
            clamav_host=settings.owner_truth_media_clamav_host,
            clamav_port=settings.owner_truth_media_clamav_port,
            clamav_timeout_seconds=settings.owner_truth_media_clamav_timeout_seconds,
        ),
        enabled=settings.owner_truth_media_capture_enabled,
        max_upload_bytes=settings.owner_truth_media_max_upload_bytes,
        upload_intent_ttl_seconds=settings.owner_truth_media_upload_intent_ttl_seconds,
        allowed_media_kinds={"image", "document"},
        on_verified=(
            _queue_verified_owner_truth_media_processing
            if queue_processing_on_verified
            else None
        ),
    )


OWNER_TRUTH_MEDIA_INGESTION_SERVICE = _make_owner_truth_media_ingestion_service()
OWNER_TRUTH_FAMILY_CONTRIBUTION_MEDIA_INGESTION_SERVICE = (
    _make_owner_truth_media_ingestion_service(queue_processing_on_verified=False)
)


def _delegated_access_service() -> DelegatedAccessService:
    return DelegatedAccessService(store)


def _family_relationship_termination_service() -> FamilyRelationshipTerminationService:
    return FamilyRelationshipTerminationService(store)


def _delegated_access_http_error(error: DelegatedAccessError) -> HTTPException:
    status_code = 404 if error.code in {"relationshipNotFound", "grantNotFound"} else 409
    if error.code in {"relationshipOwnerMismatch", "grantOwnerMismatch", "relationshipSubjectMismatch"}:
        status_code = 403
    return HTTPException(status_code=status_code, detail={"code": error.code})


def _require_delegated_access_contract_api() -> None:
    if not DELEGATED_ACCESS_CONTRACT_API_ENABLED:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "delegatedAccessContractDefaultOff",
                "retryable": False,
            },
        )


@app.exception_handler(ResourceOwnershipConflict)
async def resource_ownership_conflict_handler(
    _request: Request,
    _error: ResourceOwnershipConflict,
) -> JSONResponse:
    return JSONResponse(
        status_code=409,
        content={"detail": {"code": "resourceOwnershipConflict"}},
    )

BACKEND_API_TOKEN = settings.backend_api_token or ""
DELEGATED_ACCESS_CONTRACT_API_ENABLED = bool(
    settings.delegated_access_contract_api_enabled
)
OWNER_TRUTH_CANDIDATE_REVIEW_QA_ENABLED = bool(
    settings.owner_truth_candidate_review_qa_enabled
)
PUBLICATION_AUTHORITY_QA_ENABLED = bool(settings.publication_authority_qa_enabled)
PUBLICATION_VISITOR_ACCESS_QA_ENABLED = bool(
    settings.publication_visitor_access_qa_enabled
)
PUBLICATION_LIFECYCLE_QA_ENABLED = bool(settings.publication_lifecycle_qa_enabled)
PUBLICATION_VISITOR_ELIGIBILITY_RESOLVER = DenyPublicationVisitorEligibilityResolver()
OWNER_TRUTH_CONTEXT_AUTHORITY_ENABLED = bool(
    settings.owner_truth_context_authority_enabled
)
# Temporary process-level alias for older smoke tools. Runtime authorization
# accepts either switch during the deployment migration.
OWNER_TRUTH_CONTEXT_AUTHORITY_CLOSED_PILOT_ENABLED = bool(
    settings.owner_truth_context_authority_closed_pilot_enabled
)
OWNER_TRUTH_FAMILY_CONTRIBUTION_QA_ENABLED = bool(
    settings.owner_truth_family_contribution_qa_enabled
)
OWNER_TRUTH_INTERVIEW_DECISION_AUDIT_ENABLED = bool(
    settings.owner_truth_interview_decision_audit_enabled
)
OWNER_TRUTH_TOPIC_SHIFT_SHADOW_ENABLED = bool(
    settings.owner_truth_topic_shift_shadow_enabled
)
OWNER_TRUTH_TOPIC_SHIFT_PREFLIGHT_QA_ENABLED = bool(
    settings.owner_truth_topic_shift_preflight_qa_enabled
)
OWNER_TRUTH_DO_NOT_ASK_REACTIVATION_PREFLIGHT_ENABLED = bool(
    settings.owner_truth_do_not_ask_reactivation_preflight_enabled
)
OWNER_TRUTH_INTERVIEW_REVIEW_BATCH_AUTOMATION_ENABLED = bool(
    settings.owner_truth_interview_review_batch_automation_enabled
)
OWNER_TRUTH_KNOWLEDGE_DIMENSION_CONFIRMATION_QA_ENABLED = bool(
    settings.owner_truth_knowledge_dimension_confirmation_qa_enabled
)
OWNER_TRUTH_KNOWLEDGE_RECOMMENDATION_READ_QA_ENABLED = bool(
    settings.owner_truth_knowledge_recommendation_read_qa_enabled
)
OWNER_TRUTH_KNOWLEDGE_RECOMMENDATION_PLAN_QA_ENABLED = bool(
    settings.owner_truth_knowledge_recommendation_plan_qa_enabled
)
OWNER_TRUTH_KNOWLEDGE_RECOMMENDATION_ACTIVATION_QA_ENABLED = bool(
    settings.owner_truth_knowledge_recommendation_activation_qa_enabled
)
OWNER_TRUTH_KNOWLEDGE_RECOMMENDATION_FEEDBACK_QA_ENABLED = bool(
    settings.owner_truth_knowledge_recommendation_feedback_qa_enabled
)
OWNER_TRUTH_SAVED_CONTINUATION_CUE_QA_ENABLED = bool(
    settings.owner_truth_saved_continuation_cue_qa_enabled
)
OWNER_TRUTH_THREAD_SUMMARY_READ_QA_ENABLED = bool(
    settings.owner_truth_thread_summary_read_qa_enabled
)
OWNER_TRUTH_THREAD_SUMMARY_PROJECTION_QA_ENABLED = bool(
    settings.owner_truth_thread_summary_projection_qa_enabled
)
OWNER_TRUTH_INTERVIEW_SESSION_OUTCOME_READ_QA_ENABLED = bool(
    settings.owner_truth_interview_session_outcome_read_qa_enabled
)
OWNER_TRUTH_LIFE_MAP_READ_QA_ENABLED = bool(settings.owner_truth_life_map_read_qa_enabled)
OWNER_TRUTH_MEMORY_SEARCH_READ_QA_ENABLED = bool(
    settings.owner_truth_memory_search_read_qa_enabled
)
OWNER_TRUTH_MEMORY_SEARCH_PROJECTION_QA_ENABLED = bool(
    settings.owner_truth_memory_search_projection_qa_enabled
)
OWNER_TRUTH_THREAD_PREFERENCE_QA_ENABLED = bool(
    settings.owner_truth_thread_preference_qa_enabled
)
OWNER_TRUTH_THREAD_COOLDOWN_SECONDS = settings.owner_truth_thread_cooldown_seconds
AUTH_ACCESS_TTL_SECONDS = max(60, settings.auth_access_ttl_seconds)
AUTH_REFRESH_TTL_SECONDS = max(AUTH_ACCESS_TTL_SECONDS + 60, settings.auth_refresh_ttl_seconds)
AUTH_LEGACY_PHONE_LOGIN_ENABLED = legacy_phone_login_enabled(settings)
AUTH_ROUTE_MODE = resolve_route_authentication_mode(
    settings.environment,
    settings.auth_route_mode,
)
AUTH_OWNERSHIP_MODE = (
    settings.auth_ownership_mode
    if settings.auth_ownership_mode in {"shadow", "enforce"}
    else "shadow"
)


def _require_owner_truth_candidate_review_qa(request: Request) -> str:
    """Keep the V4 review lane unavailable outside an explicit QA session."""

    if (
        not OWNER_TRUTH_CANDIDATE_REVIEW_QA_ENABLED
        or str(request.headers.get("x-dreamjourney-qa-owner-truth") or "").strip() != "1"
    ):
        # A stable not-found response avoids presenting this unfinished contract
        # as a released product capability.
        raise HTTPException(
            status_code=404,
            detail={"code": "ownerTruthCandidateReviewUnavailable"},
        )
    user_id = _request_user_principal_id(request)
    if user_id is None:
        raise HTTPException(
            status_code=401,
            detail={"code": "ownerTruthCandidateReviewUserSessionRequired"},
        )
    return user_id


_PUBLICATION_AUTHORITY_QA_ROUTE_PREFIX = "/v2/internal/owner-authority/"
_PUBLICATION_VISITOR_ACCESS_QA_ROUTE_PREFIX = "/v2/internal/publication-access/"
_PUBLICATION_LIFECYCLE_QA_ROUTE_PREFIX = "/v2/internal/publication-lifecycle/"


def _publication_authority_qa_requested(request: Request) -> bool:
    return (
        PUBLICATION_AUTHORITY_QA_ENABLED
        and str(request.headers.get("x-dreamjourney-qa-publication") or "").strip() == "1"
    )


def _publication_authority_qa_route_is_hidden(request: Request) -> bool:
    return (
        str(request.url.path).startswith(_PUBLICATION_AUTHORITY_QA_ROUTE_PREFIX)
        and not _publication_authority_qa_requested(request)
    )


def _publication_visitor_access_qa_requested(request: Request) -> bool:
    return (
        PUBLICATION_VISITOR_ACCESS_QA_ENABLED
        and str(request.headers.get("x-dreamjourney-qa-visitor-access") or "").strip() == "1"
    )


def _publication_lifecycle_qa_requested(request: Request) -> bool:
    """Require every narrower publication QA gate for a destructive command."""

    return (
        PUBLICATION_LIFECYCLE_QA_ENABLED
        and _publication_authority_qa_requested(request)
        and _publication_visitor_access_qa_requested(request)
        and str(request.headers.get("x-dreamjourney-qa-publication-lifecycle") or "").strip()
        == "1"
    )


def _publication_internal_qa_route_is_hidden(request: Request) -> bool:
    path = str(request.url.path)
    if path.startswith(_PUBLICATION_AUTHORITY_QA_ROUTE_PREFIX):
        return not _publication_authority_qa_requested(request)
    if path.startswith(_PUBLICATION_VISITOR_ACCESS_QA_ROUTE_PREFIX):
        return not _publication_visitor_access_qa_requested(request)
    if path.startswith(_PUBLICATION_LIFECYCLE_QA_ROUTE_PREFIX):
        return not _publication_lifecycle_qa_requested(request)
    return False


def _require_publication_authority_qa(request: Request) -> str:
    """Keep the internal publication QA writer absent from normal product UI."""

    if not _publication_authority_qa_requested(request):
        raise HTTPException(
            status_code=404,
            detail={"code": "publicationAuthorityUnavailable"},
        )
    user_id = _request_user_principal_id(request)
    if user_id is None:
        raise HTTPException(
            status_code=401,
            detail={"code": "publicationAuthorityUserSessionRequired"},
        )
    return user_id


def _require_publication_visitor_access_qa(request: Request) -> str:
    """Keep ShareGrant issuance and Visitor admission out of released surfaces."""

    if not _publication_visitor_access_qa_requested(request):
        raise HTTPException(
            status_code=404,
            detail={"code": "publicationVisitorAccessUnavailable"},
        )
    user_id = _request_user_principal_id(request)
    if user_id is None:
        raise HTTPException(
            status_code=401,
            detail={"code": "publicationVisitorAccessUserSessionRequired"},
        )
    return user_id


def _require_publication_lifecycle_qa(request: Request) -> str:
    """Keep destructive publication lifecycle commands absent by default."""

    if not _publication_lifecycle_qa_requested(request):
        raise HTTPException(
            status_code=404,
            detail={"code": "publicationLifecycleUnavailable"},
        )
    user_id = _request_user_principal_id(request)
    if user_id is None:
        raise HTTPException(
            status_code=401,
            detail={"code": "publicationLifecycleUserSessionRequired"},
        )
    return user_id


def _require_owner_truth_family_contribution_qa(request: Request) -> str:
    """Keep family material contribution off every normal product surface."""

    if (
        not OWNER_TRUTH_FAMILY_CONTRIBUTION_QA_ENABLED
        or str(request.headers.get("x-dreamjourney-qa-owner-truth") or "").strip() != "1"
    ):
        raise HTTPException(
            status_code=404,
            detail={"code": "ownerTruthFamilyContributionUnavailable"},
        )
    user_id = _request_user_principal_id(request)
    if user_id is None:
        raise HTTPException(
            status_code=401,
            detail={"code": "ownerTruthFamilyContributionUserSessionRequired"},
        )
    return user_id


def _require_owner_truth_memory_projection_qa(request: Request) -> str:
    """Keep the derived V4 Projection surface unavailable outside QA."""

    if (
        not OWNER_TRUTH_CANDIDATE_REVIEW_QA_ENABLED
        or str(request.headers.get("x-dreamjourney-qa-owner-truth") or "").strip() != "1"
    ):
        raise HTTPException(
            status_code=404,
            detail={"code": "ownerTruthMemoryProjectionUnavailable"},
        )
    user_id = _request_user_principal_id(request)
    if user_id is None:
        raise HTTPException(
            status_code=401,
            detail={"code": "ownerTruthMemoryProjectionUserSessionRequired"},
        )
    return user_id


def _require_owner_truth_kblite_compatibility_qa(request: Request) -> str:
    """Keep the derived KBLite compatibility surface unavailable outside QA."""

    if (
        not OWNER_TRUTH_CANDIDATE_REVIEW_QA_ENABLED
        or str(request.headers.get("x-dreamjourney-qa-owner-truth") or "").strip() != "1"
    ):
        raise HTTPException(
            status_code=404,
            detail={"code": "ownerTruthKBLiteCompatibilityUnavailable"},
        )
    user_id = _request_user_principal_id(request)
    if user_id is None:
        raise HTTPException(
            status_code=401,
            detail={"code": "ownerTruthKBLiteCompatibilityUserSessionRequired"},
        )
    return user_id


def _require_owner_truth_context_shadow_qa(request: Request) -> str:
    """Keep the citation-only Context shadow unavailable outside QA."""

    if (
        not OWNER_TRUTH_CANDIDATE_REVIEW_QA_ENABLED
        or str(request.headers.get("x-dreamjourney-qa-owner-truth") or "").strip() != "1"
    ):
        raise HTTPException(
            status_code=404,
            detail={"code": "ownerTruthContextShadowUnavailable"},
        )
    user_id = _request_user_principal_id(request)
    if user_id is None:
        raise HTTPException(
            status_code=401,
            detail={"code": "ownerTruthContextShadowUserSessionRequired"},
        )
    return user_id


def _require_owner_truth_answer_citation_qa(request: Request) -> str:
    """Keep Answer/Citation evidence unavailable outside explicit Owner QA."""

    if (
        not OWNER_TRUTH_CANDIDATE_REVIEW_QA_ENABLED
        or str(request.headers.get("x-dreamjourney-qa-owner-truth") or "").strip() != "1"
    ):
        raise HTTPException(
            status_code=404,
            detail={"code": "ownerTruthAnswerCitationUnavailable"},
        )
    user_id = _request_user_principal_id(request)
    if user_id is None:
        raise HTTPException(
            status_code=401,
            detail={"code": "ownerTruthAnswerCitationUserSessionRequired"},
        )
    return user_id


def _require_owner_truth_knowledge_dimension_confirmation_qa(request: Request) -> str:
    """Keep explicit Owner dimension confirmation unavailable outside QA."""

    if (
        not OWNER_TRUTH_CANDIDATE_REVIEW_QA_ENABLED
        or not OWNER_TRUTH_KNOWLEDGE_DIMENSION_CONFIRMATION_QA_ENABLED
        or str(request.headers.get("x-dreamjourney-qa-owner-truth") or "").strip() != "1"
    ):
        raise HTTPException(
            status_code=404,
            detail={"code": "ownerTruthKnowledgeDimensionConfirmationUnavailable"},
        )
    user_id = _request_user_principal_id(request)
    if user_id is None:
        raise HTTPException(
            status_code=401,
            detail={"code": "ownerTruthKnowledgeDimensionConfirmationUserSessionRequired"},
        )
    return user_id


def _require_owner_truth_knowledge_recommendation_qa(
    request: Request,
    *,
    unavailable_code: str,
    require_plan_gate: bool = False,
) -> str:
    """Keep M0-B recommendation QA reads unavailable outside one gate."""

    if (
        not OWNER_TRUTH_CANDIDATE_REVIEW_QA_ENABLED
        or not OWNER_TRUTH_KNOWLEDGE_DIMENSION_CONFIRMATION_QA_ENABLED
        or not OWNER_TRUTH_KNOWLEDGE_RECOMMENDATION_READ_QA_ENABLED
        or (require_plan_gate and not OWNER_TRUTH_KNOWLEDGE_RECOMMENDATION_PLAN_QA_ENABLED)
        or str(request.headers.get("x-dreamjourney-qa-owner-truth") or "").strip() != "1"
    ):
        raise HTTPException(
            status_code=404,
            detail={"code": unavailable_code},
        )
    user_id = _request_user_principal_id(request)
    if user_id is None:
        raise HTTPException(
            status_code=401,
            detail={"code": "ownerTruthKnowledgeRecommendationReadUserSessionRequired"},
        )
    return user_id


def _require_owner_truth_knowledge_recommendation_read_qa(request: Request) -> str:
    return _require_owner_truth_knowledge_recommendation_qa(
        request,
        unavailable_code="ownerTruthKnowledgeRecommendationReadUnavailable",
    )


def _require_owner_truth_thread_summary_read_qa(request: Request) -> str:
    """Keep the value-free Phase 4A map projection inside explicit QA."""

    if (
        not OWNER_TRUTH_CANDIDATE_REVIEW_QA_ENABLED
        or not OWNER_TRUTH_KNOWLEDGE_DIMENSION_CONFIRMATION_QA_ENABLED
        or not OWNER_TRUTH_THREAD_SUMMARY_READ_QA_ENABLED
        or str(request.headers.get("x-dreamjourney-qa-owner-truth") or "").strip() != "1"
    ):
        raise HTTPException(
            status_code=404,
            detail={"code": "ownerTruthThreadSummaryReadUnavailable"},
        )
    user_id = _request_user_principal_id(request)
    if user_id is None:
        raise HTTPException(
            status_code=401,
            detail={"code": "ownerTruthThreadSummaryReadUserSessionRequired"},
        )
    return user_id


def _require_owner_truth_thread_summary_projection_qa(request: Request) -> str:
    """Keep persisted Phase 4A checkpoints inside a separate explicit QA gate."""

    if (
        not OWNER_TRUTH_CANDIDATE_REVIEW_QA_ENABLED
        or not OWNER_TRUTH_KNOWLEDGE_DIMENSION_CONFIRMATION_QA_ENABLED
        or not OWNER_TRUTH_THREAD_SUMMARY_READ_QA_ENABLED
        or not OWNER_TRUTH_THREAD_SUMMARY_PROJECTION_QA_ENABLED
        or str(request.headers.get("x-dreamjourney-qa-owner-truth") or "").strip() != "1"
    ):
        raise HTTPException(
            status_code=404,
            detail={"code": "ownerTruthThreadSummaryProjectionUnavailable"},
        )
    user_id = _request_user_principal_id(request)
    if user_id is None:
        raise HTTPException(
            status_code=401,
            detail={"code": "ownerTruthThreadSummaryProjectionUserSessionRequired"},
        )
    return user_id


def _require_owner_truth_interview_session_outcome_read_qa(request: Request) -> str:
    """Keep the value-free Phase 4C session outcome inside explicit QA."""

    if (
        not OWNER_TRUTH_CANDIDATE_REVIEW_QA_ENABLED
        or not OWNER_TRUTH_KNOWLEDGE_DIMENSION_CONFIRMATION_QA_ENABLED
        or not OWNER_TRUTH_INTERVIEW_SESSION_OUTCOME_READ_QA_ENABLED
        or str(request.headers.get("x-dreamjourney-qa-owner-truth") or "").strip() != "1"
    ):
        raise HTTPException(
            status_code=404,
            detail={"code": "ownerTruthInterviewSessionOutcomeReadUnavailable"},
        )
    user_id = _request_user_principal_id(request)
    if user_id is None:
        raise HTTPException(
            status_code=401,
            detail={"code": "ownerTruthInterviewSessionOutcomeReadUserSessionRequired"},
        )
    return user_id


def _require_owner_truth_life_map_read_qa(request: Request) -> str:
    """Keep the rebuildable Phase 4C life map inside explicit Owner QA."""

    if (
        not OWNER_TRUTH_CANDIDATE_REVIEW_QA_ENABLED
        or not OWNER_TRUTH_KNOWLEDGE_DIMENSION_CONFIRMATION_QA_ENABLED
        or not OWNER_TRUTH_LIFE_MAP_READ_QA_ENABLED
        or str(request.headers.get("x-dreamjourney-qa-owner-truth") or "").strip() != "1"
    ):
        raise HTTPException(
            status_code=404,
            detail={"code": "ownerTruthLifeMapReadUnavailable"},
        )
    user_id = _request_user_principal_id(request)
    if user_id is None:
        raise HTTPException(
            status_code=401,
            detail={"code": "ownerTruthLifeMapReadUserSessionRequired"},
        )
    return user_id


def _require_owner_truth_memory_search_read_qa(request: Request) -> str:
    """Keep Owner-confirmed SearchDocument reads inside explicit QA."""

    if (
        not OWNER_TRUTH_CANDIDATE_REVIEW_QA_ENABLED
        or not OWNER_TRUTH_MEMORY_SEARCH_READ_QA_ENABLED
        or str(request.headers.get("x-dreamjourney-qa-owner-truth") or "").strip() != "1"
    ):
        raise HTTPException(
            status_code=404,
            detail={"code": "ownerTruthMemorySearchReadUnavailable"},
        )
    user_id = _request_user_principal_id(request)
    if user_id is None:
        raise HTTPException(
            status_code=401,
            detail={"code": "ownerTruthMemorySearchReadUserSessionRequired"},
        )
    return user_id


def _require_owner_truth_memory_search_projection_qa(request: Request) -> str:
    """Keep private SearchDocument rebuilds unavailable outside explicit QA."""

    if (
        not OWNER_TRUTH_CANDIDATE_REVIEW_QA_ENABLED
        or not OWNER_TRUTH_MEMORY_SEARCH_PROJECTION_QA_ENABLED
        or str(request.headers.get("x-dreamjourney-qa-owner-truth") or "").strip() != "1"
    ):
        raise HTTPException(
            status_code=404,
            detail={"code": "ownerTruthMemorySearchProjectionUnavailable"},
        )
    user_id = _request_user_principal_id(request)
    if user_id is None:
        raise HTTPException(
            status_code=401,
            detail={"code": "ownerTruthMemorySearchProjectionUserSessionRequired"},
        )
    return user_id


def _require_owner_truth_knowledge_recommendation_plan_qa(request: Request) -> str:
    return _require_owner_truth_knowledge_recommendation_qa(
        request,
        unavailable_code="ownerTruthKnowledgeRecommendationPlanUnavailable",
        require_plan_gate=True,
    )


def _require_owner_truth_knowledge_recommendation_activation_qa(request: Request) -> str:
    """Keep server-verified recommendation acceptance inside explicit QA."""

    if (
        not OWNER_TRUTH_CANDIDATE_REVIEW_QA_ENABLED
        or not OWNER_TRUTH_KNOWLEDGE_DIMENSION_CONFIRMATION_QA_ENABLED
        or not OWNER_TRUTH_KNOWLEDGE_RECOMMENDATION_READ_QA_ENABLED
        or not OWNER_TRUTH_KNOWLEDGE_RECOMMENDATION_PLAN_QA_ENABLED
        or not OWNER_TRUTH_KNOWLEDGE_RECOMMENDATION_ACTIVATION_QA_ENABLED
        or str(request.headers.get("x-dreamjourney-qa-owner-truth") or "").strip() != "1"
    ):
        raise HTTPException(
            status_code=404,
            detail={"code": "ownerTruthKnowledgeRecommendationActivationUnavailable"},
        )
    user_id = _request_user_principal_id(request)
    if user_id is None:
        raise HTTPException(
            status_code=401,
            detail={"code": "ownerTruthKnowledgeRecommendationActivationUserSessionRequired"},
        )
    return user_id


def _require_owner_truth_knowledge_recommendation_feedback_qa(request: Request) -> str:
    """Keep server-verified recommendation feedback inside explicit QA."""

    if (
        not OWNER_TRUTH_CANDIDATE_REVIEW_QA_ENABLED
        or not OWNER_TRUTH_KNOWLEDGE_DIMENSION_CONFIRMATION_QA_ENABLED
        or not OWNER_TRUTH_KNOWLEDGE_RECOMMENDATION_READ_QA_ENABLED
        or not OWNER_TRUTH_KNOWLEDGE_RECOMMENDATION_PLAN_QA_ENABLED
        or not OWNER_TRUTH_KNOWLEDGE_RECOMMENDATION_FEEDBACK_QA_ENABLED
        or str(request.headers.get("x-dreamjourney-qa-owner-truth") or "").strip() != "1"
    ):
        raise HTTPException(
            status_code=404,
            detail={"code": "ownerTruthKnowledgeRecommendationFeedbackUnavailable"},
        )
    user_id = _request_user_principal_id(request)
    if user_id is None:
        raise HTTPException(
            status_code=401,
            detail={"code": "ownerTruthKnowledgeRecommendationFeedbackUserSessionRequired"},
        )
    return user_id


def _require_owner_truth_saved_continuation_cue_qa(request: Request) -> str:
    """Keep explicit M0-B continuity intent unavailable outside QA."""

    if (
        not OWNER_TRUTH_CANDIDATE_REVIEW_QA_ENABLED
        or not OWNER_TRUTH_KNOWLEDGE_DIMENSION_CONFIRMATION_QA_ENABLED
        or not OWNER_TRUTH_KNOWLEDGE_RECOMMENDATION_READ_QA_ENABLED
        or not OWNER_TRUTH_KNOWLEDGE_RECOMMENDATION_PLAN_QA_ENABLED
        or not OWNER_TRUTH_SAVED_CONTINUATION_CUE_QA_ENABLED
        or str(request.headers.get("x-dreamjourney-qa-owner-truth") or "").strip() != "1"
    ):
        raise HTTPException(
            status_code=404,
            detail={"code": "ownerTruthSavedContinuationCueUnavailable"},
        )
    user_id = _request_user_principal_id(request)
    if user_id is None:
        raise HTTPException(
            status_code=401,
            detail={"code": "ownerTruthSavedContinuationCueUserSessionRequired"},
        )
    return user_id


def _require_owner_truth_thread_preference_qa(request: Request) -> str:
    """Keep persistent interview-topic controls inside explicit Owner QA."""

    if (
        not OWNER_TRUTH_CANDIDATE_REVIEW_QA_ENABLED
        or not OWNER_TRUTH_THREAD_PREFERENCE_QA_ENABLED
        or str(request.headers.get("x-dreamjourney-qa-owner-truth") or "").strip() != "1"
    ):
        raise HTTPException(
            status_code=404,
            detail={"code": "ownerTruthThreadPreferenceUnavailable"},
        )
    user_id = _request_user_principal_id(request)
    if user_id is None:
        raise HTTPException(
            status_code=401,
            detail={"code": "ownerTruthThreadPreferenceUserSessionRequired"},
        )
    return user_id


def _require_owner_truth_correction_request_qa(request: Request) -> str:
    """Keep Answer/Citation correction requests unavailable outside Owner QA."""

    if (
        not OWNER_TRUTH_CANDIDATE_REVIEW_QA_ENABLED
        or str(request.headers.get("x-dreamjourney-qa-owner-truth") or "").strip() != "1"
    ):
        raise HTTPException(
            status_code=404,
            detail={"code": "ownerTruthCorrectionRequestUnavailable"},
        )
    user_id = _request_user_principal_id(request)
    if user_id is None:
        raise HTTPException(
            status_code=401,
            detail={"code": "ownerTruthCorrectionRequestUserSessionRequired"},
        )
    return user_id


def _require_owner_truth_legacy_migration_qa(request: Request) -> str:
    """Keep hash-only legacy inventory unavailable outside explicit Owner QA."""

    if (
        not OWNER_TRUTH_CANDIDATE_REVIEW_QA_ENABLED
        or str(request.headers.get("x-dreamjourney-qa-owner-truth") or "").strip() != "1"
    ):
        raise HTTPException(
            status_code=404,
            detail={"code": "ownerTruthLegacyMigrationUnavailable"},
        )
    user_id = _request_user_principal_id(request)
    if user_id is None:
        raise HTTPException(
            status_code=401,
            detail={"code": "ownerTruthLegacyMigrationUserSessionRequired"},
        )
    return user_id


def _owner_truth_candidate_review_context(
    request: Request,
    *,
    vault_id: str,
) -> OwnerTruthCommandContext:
    owner_subject_id = _require_owner_truth_candidate_review_qa(request)
    return OwnerTruthCommandContext(
        vault_id=vault_id,
        owner_subject_id=owner_subject_id,
        actor_subject_id=owner_subject_id,
    )


def _publication_authority_context(
    request: Request,
    *,
    vault_id: str,
) -> OwnerTruthCommandContext:
    owner_subject_id = _require_publication_authority_qa(request)
    return OwnerTruthCommandContext(
        vault_id=vault_id,
        owner_subject_id=owner_subject_id,
        actor_subject_id=owner_subject_id,
    )


def _publication_lifecycle_context(
    request: Request,
    *,
    vault_id: str,
) -> OwnerTruthCommandContext:
    owner_subject_id = _require_publication_lifecycle_qa(request)
    return OwnerTruthCommandContext(
        vault_id=vault_id,
        owner_subject_id=owner_subject_id,
        actor_subject_id=owner_subject_id,
    )


FORMAL_PUBLICATION_CLOSED_BETA_ROUTE_TEMPLATES = frozenset(
    {
        "/v2/vaults/{vault_id}/publications",
        "/v2/vaults/{vault_id}/publications/{publication_id}/versions",
        "/v2/vaults/{vault_id}/publications/{publication_id}/drafts",
        "/v2/vaults/{vault_id}/publication-drafts",
        "/v2/vaults/{vault_id}/publication-drafts/{draft_id}/confirm/{publication_id}",
        "/v2/vaults/{vault_id}/publications/{publication_id}/withdraw",
        "/v2/vaults/{vault_id}/publications/{publication_id}/suspend",
        "/v2/vaults/{vault_id}/publication-grants",
        "/v2/vaults/{vault_id}/publication-grants/{grant_id}/revoke",
        "/v2/publication-invitations",
        "/v2/publication-grants/{grant_id}/sessions",
        "/v2/publication-sessions/{session_id}/projection",
        "/v2/publication-sessions/{session_id}/answers",
    }
)


def _publication_formal_owner_context(
    request: Request,
    *,
    vault_id: str,
    feature: str,
) -> OwnerTruthCommandContext:
    """Authorize a formal product route without accepting an internal QA header."""

    return _owner_truth_captured_release_policy_context(
        request,
        vault_id=vault_id,
        feature=feature,
        route=RELEASE_POLICY_COMMAND_GATE.route_label_for_request(
            request.method,
            request.url.path,
            None,
        ),
        user_session_required_code="publicationUserSessionRequired",
    )


def _publication_formal_visitor_subject(request: Request) -> str:
    """Require an authenticated Visitor and the publication Visitor release Gate."""

    principal = getattr(request.state, "auth_principal", None)
    if not isinstance(principal, RequestPrincipal) or _request_user_principal_id(request) is None:
        raise HTTPException(
            status_code=401,
            detail={"code": "publicationVisitorUserSessionRequired"},
        )
    if _release_policy_audience(request, principal) != "visitor":
        raise HTTPException(
            status_code=403,
            detail={"code": "publicationVisitorAudienceRequired"},
        )
    context = _owner_truth_captured_release_policy_context(
        request,
        vault_id="publication-visitor-session",
        feature="publicationVisitor",
        route=RELEASE_POLICY_COMMAND_GATE.route_label_for_request(
            request.method,
            request.url.path,
            None,
        ),
        user_session_required_code="publicationVisitorUserSessionRequired",
    )
    return context.owner_subject_id


def _owner_truth_direct_candidate_review_context(
    request: Request,
    *,
    vault_id: str,
) -> OwnerTruthCommandContext:
    """Authorize the generic Candidate lane without promoting its QA bypass.

    Existing QA scenarios keep their explicit header-only lane for regression
    coverage. Every normal request must instead carry a fresh, server-issued
    ``ownerTruthCandidateReview`` policy capture.
    """

    if str(request.headers.get("x-dreamjourney-qa-owner-truth") or "").strip() == "1":
        return _owner_truth_candidate_review_context(request, vault_id=vault_id)
    if request.method.upper() == "GET":
        route = f"{request.method.upper()} /v2/vaults/*/candidates"
    elif "/memory-changeset-groups/" in request.url.path:
        route = f"{request.method.upper()} /v2/vaults/*/memory-changeset-groups/*"
    elif request.url.path.endswith("/changeset-preview"):
        route = f"{request.method.upper()} /v2/vaults/*/candidates/*/changeset-preview"
    else:
        route = f"{request.method.upper()} /v2/vaults/*/candidates/*/decisions"
    return _owner_truth_captured_release_policy_context(
        request,
        vault_id=vault_id,
        feature="ownerTruthCandidateReview",
        route=route,
        user_session_required_code="ownerTruthCandidateReviewUserSessionRequired",
    )


def _owner_truth_text_capture_context(
    request: Request,
    *,
    vault_id: str,
) -> OwnerTruthCommandContext:
    """Authorize explicit personal text capture through a server policy capture.

    This is intentionally independent from Echo natural input and Candidate
    review. A durable Source/outbox write requires its own authenticated-owner
    production grant; a QA header can neither enable nor bypass this path.
    """

    return _owner_truth_captured_release_policy_context(
        request,
        vault_id=vault_id,
        feature="ownerTextCaptureV1",
        route=f"{request.method.upper()} /v2/vaults/*/sources",
        user_session_required_code="ownerTruthTextCaptureUserSessionRequired",
    )


def _owner_truth_text_capture_state_context(
    request: Request,
    *,
    vault_id: str,
) -> OwnerTruthCommandContext:
    """Authorize the value-minimized Source capture preflight read.

    The state read shares the same server-granted closed-pilot feature as the
    write. It is not a QA route and does not reveal Source/Candidate content,
    owner IDs, or Vault metadata.
    """

    return _owner_truth_captured_release_policy_context(
        request,
        vault_id=vault_id,
        feature="ownerTextCaptureV1",
        route=f"{request.method.upper()} /v2/vaults/*/source-capture-state",
        user_session_required_code="ownerTruthTextCaptureUserSessionRequired",
    )


def _owner_truth_media_capture_context(
    request: Request,
    *,
    vault_id: str,
) -> OwnerTruthCommandContext:
    """Authorize one production private-media operation for its Vault Owner."""

    normalized_path = request.url.path
    feature = "ownerMediaCaptureV1"
    user_session_required_code = "ownerTruthMediaCaptureUserSessionRequired"
    if request.method.upper() == "POST" and normalized_path.endswith("/upload-intents"):
        route = "POST /v2/vaults/*/source-objects/upload-intents"
    elif request.method.upper() == "PUT" and normalized_path.endswith("/content"):
        route = "PUT /v2/vaults/*/source-objects/upload-intents/*/content"
    elif request.method.upper() == "GET" and normalized_path.endswith("/content"):
        route = "GET /v2/vaults/*/source-objects/*/content"
    elif request.method.upper() == "POST" and normalized_path.endswith("/processing-retries"):
        route = "POST /v2/vaults/*/source-objects/*/processing-retries"
        feature = "ownerMediaProcessingV1"
        user_session_required_code = "ownerTruthMediaProcessingUserSessionRequired"
    elif request.method.upper() == "POST" and normalized_path.endswith("/deletions"):
        route = "POST /v2/vaults/*/source-objects/*/deletions"
    else:
        route = "GET /v2/vaults/*/source-objects/*"
    return _owner_truth_captured_release_policy_context(
        request,
        vault_id=vault_id,
        feature=feature,
        route=route,
        user_session_required_code=user_session_required_code,
    )


def _owner_truth_family_contribution_product_context(
    request: Request,
    *,
    vault_id: str,
) -> OwnerTruthCommandContext:
    """Authorize an Owner's formal, default-off family material grant.

    This deliberately does not reuse the QA helper: a client needs the
    current server-issued release-policy capture before it can admit another
    person to submit a static source into its private Vault.
    """

    return _owner_truth_captured_release_policy_context(
        request,
        vault_id=vault_id,
        feature="ownerTruthFamilyContribution",
        route=f"{request.method.upper()} /v2/vaults/*/family-contribution/grants",
        user_session_required_code="ownerTruthFamilyContributionUserSessionRequired",
    )


def _owner_truth_family_contribution_product_contributor_context(
    request: Request,
    *,
    vault_id: str,
    grant_id: str,
) -> OwnerTruthCommandContext:
    """Resolve a formal contributor without turning family membership into read access.

    The persistent grant is the narrow contributor capability. The service
    validates its relationship epoch on every submission; this helper also
    checks the authenticated-owner production policy so emergency rollout
    disablement immediately stops old grants without trusting a contributor-
    supplied cohort or release header.
    """

    actor_subject_id = _request_user_principal_id(request)
    if actor_subject_id is None:
        raise HTTPException(
            status_code=401,
            detail={"code": "ownerTruthFamilyContributionUserSessionRequired"},
        )
    service = OwnerTruthFamilyContributionService(store)
    context = service.contributor_context(
        vault_id=vault_id,
        grant_id=grant_id,
        actor_subject_id=actor_subject_id,
        required_admission_mode=FAMILY_CONTRIBUTION_ADMISSION_FORMAL,
    )
    if not RELEASE_POLICY_SERVICE.authenticated_owner_feature_enabled(
        "ownerTruthFamilyContribution"
    ):
        raise HTTPException(
            status_code=404,
            detail={"code": "ownerTruthFamilyContributionUnavailable"},
        )
    return context


_OWNER_TRUTH_TEXT_CAPTURE_PAYLOAD_FIELDS = frozenset(
    {
        "commandId",
        "expectedAuthorityEpoch",
        "kind",
        "content",
        "purpose",
        "clientCreatedAt",
    }
)


def _owner_truth_text_capture_command(
    *,
    payload: Dict[str, Any],
    vault_id: str,
) -> CreateTextSourceCommand:
    """Decode the narrow, owner-authored V4 text Source command.

    The client supplies a replay-safe command ID and its cached authority
    epoch, but never supplies an owner, source ID, receipt, effect, or
    provider data. Source ID is derived deterministically from the scoped
    command so retries cannot create a second original.
    """

    if set(payload) != _OWNER_TRUTH_TEXT_CAPTURE_PAYLOAD_FIELDS:
        raise HTTPException(status_code=400, detail={"code": "ownerTruthTextCaptureInvalid"})
    raw_command_id = payload.get("commandId")
    raw_expected_epoch = payload.get("expectedAuthorityEpoch")
    raw_kind = payload.get("kind")
    raw_content = payload.get("content")
    raw_purpose = payload.get("purpose")
    raw_client_created_at = payload.get("clientCreatedAt")
    if (
        not isinstance(raw_command_id, str)
        or type(raw_expected_epoch) is not int
        or raw_expected_epoch < 0
        or raw_kind != "text"
        or not isinstance(raw_content, str)
        or not isinstance(raw_purpose, str)
        or not isinstance(raw_client_created_at, str)
    ):
        raise HTTPException(status_code=400, detail={"code": "ownerTruthTextCaptureInvalid"})
    try:
        command_id = str(UUID(raw_command_id))
    except (TypeError, ValueError) as error:
        raise HTTPException(
            status_code=400,
            detail={"code": "ownerTruthTextCaptureInvalid"},
        ) from error

    purpose = raw_purpose.strip()
    if not purpose or len(purpose) > 80 or re.fullmatch(r"[A-Za-z0-9._-]+", purpose) is None:
        raise HTTPException(status_code=400, detail={"code": "ownerTruthTextCaptureInvalid"})
    client_created_at = raw_client_created_at.strip()
    if not client_created_at or len(client_created_at) > 64:
        raise HTTPException(status_code=400, detail={"code": "ownerTruthTextCaptureInvalid"})
    try:
        parsed_created_at = datetime.fromisoformat(client_created_at.replace("Z", "+00:00"))
    except ValueError as error:
        raise HTTPException(
            status_code=400,
            detail={"code": "ownerTruthTextCaptureInvalid"},
        ) from error
    if parsed_created_at.tzinfo is None:
        raise HTTPException(status_code=400, detail={"code": "ownerTruthTextCaptureInvalid"})

    source_id = str(
        uuid5(
            NAMESPACE_URL,
            f"dreamjourney-owner-truth-text-source-v1:{vault_id}:{command_id}",
        )
    )
    return CreateTextSourceCommand(
        command_id=command_id,
        source_id=source_id,
        expected_version=0,
        expected_authority_epoch=raw_expected_epoch,
        text=raw_content,
        metadata={
            "origin": "ownerTextCaptureV1",
            "purpose": purpose,
            "clientCreatedAt": parsed_created_at.astimezone(timezone.utc)
            .isoformat()
            .replace("+00:00", "Z"),
        },
    )


def _owner_truth_text_capture_preflight(
    *,
    context: OwnerTruthCommandContext,
    command: CreateTextSourceCommand,
) -> None:
    """Fail closed for another owner's Vault before the atomic store command.

    The store repeats the epoch check in its transaction for a new command,
    which covers a concurrent epoch change after this value-minimized read.
    Exact command replays remain idempotent even after a later epoch change.
    """

    reader = getattr(store, "get_owner_truth_vault", None)
    if not callable(reader):
        raise HTTPException(status_code=503, detail={"code": "ownerTruthTextCaptureUnavailable"})
    vault = reader(context.vault_id)
    if vault is None:
        if command.expected_authority_epoch != 0:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "ownerTruthSourceAuthorityEpochConflict",
                    "expectedAuthorityEpoch": command.expected_authority_epoch,
                    "currentAuthorityEpoch": 0,
                },
            )
        return
    if str(vault.get("ownerSubjectId") or "") != context.owner_subject_id:
        raise HTTPException(status_code=404, detail={"code": "ownerTruthVaultNotFound"})
    current_epoch = int(vault.get("authorityEpoch") or 0)
    if command.expected_authority_epoch != current_epoch:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "ownerTruthSourceAuthorityEpochConflict",
                "expectedAuthorityEpoch": command.expected_authority_epoch,
                "currentAuthorityEpoch": current_epoch,
            },
        )


def _owner_truth_media_capture_preflight(
    *,
    context: OwnerTruthCommandContext,
    command: MediaUploadIntentCommand,
) -> None:
    """Apply the same owner/epoch fence before creating a media SourceObject."""

    reader = getattr(store, "get_owner_truth_vault", None)
    if not callable(reader):
        raise HTTPException(status_code=503, detail={"code": "ownerTruthMediaCaptureUnavailable"})
    vault = reader(context.vault_id)
    if vault is None:
        if command.expected_authority_epoch != 0:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "ownerTruthMediaAuthorityEpochConflict",
                    "expectedAuthorityEpoch": command.expected_authority_epoch,
                    "currentAuthorityEpoch": 0,
                },
            )
        return
    if str(vault.get("ownerSubjectId") or "") != context.owner_subject_id:
        raise HTTPException(status_code=404, detail={"code": "ownerTruthMediaVaultNotFound"})
    current_epoch = int(vault.get("authorityEpoch") or 0)
    if command.expected_authority_epoch != current_epoch:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "ownerTruthMediaAuthorityEpochConflict",
                "expectedAuthorityEpoch": command.expected_authority_epoch,
                "currentAuthorityEpoch": current_epoch,
            },
        )


def _owner_truth_text_capture_state(
    *,
    context: OwnerTruthCommandContext,
) -> dict[str, Any]:
    """Return only the authority epoch needed to issue the next Source command.

    A missing Vault is intentionally represented as the valid initial epoch
    rather than created by the read. A Vault owned by another subject remains
    indistinguishable from a missing Vault to the caller.
    """

    reader = getattr(store, "get_owner_truth_vault", None)
    if not callable(reader):
        raise HTTPException(status_code=503, detail={"code": "ownerTruthTextCaptureUnavailable"})
    vault = reader(context.vault_id)
    if vault is None:
        authority_epoch = 0
    else:
        if str(vault.get("ownerSubjectId") or "") != context.owner_subject_id:
            raise HTTPException(status_code=404, detail={"code": "ownerTruthVaultNotFound"})
        raw_epoch = vault.get("authorityEpoch")
        if type(raw_epoch) is not int or raw_epoch < 0:
            raise HTTPException(status_code=503, detail={"code": "ownerTruthTextCaptureUnavailable"})
        authority_epoch = raw_epoch
    return {
        "schemaVersion": "owner-truth-text-capture-state-v1",
        "vaultId": context.vault_id,
        "authorityEpoch": authority_epoch,
    }


def _owner_truth_captured_release_policy_context(
    request: Request,
    *,
    vault_id: str,
    feature: str,
    route: str,
    user_session_required_code: str,
) -> OwnerTruthCommandContext:
    """Authorize one owner-only route from a captured release policy.

    Callers must carry a current server-authorized feature capture. This stays
    fail-closed even while the broader command-policy middleware observes
    other routes. QA routes intentionally use their own explicit helpers and
    must never inherit this authorization path.
    """
    principal = getattr(request.state, "auth_principal", None)
    owner_subject_id = _request_user_principal_id(request)
    if not isinstance(principal, RequestPrincipal) or owner_subject_id is None:
        raise HTTPException(
            status_code=401,
            detail={"code": user_session_required_code},
        )

    observed_client_build = _release_policy_int_header(
        request,
        "x-dreamjourney-client-build",
    ) or 1
    try:
        captured = RELEASE_POLICY_COMMAND_GATE.capture(
            feature=feature,
            audience=_release_policy_audience(request, principal),
            cohort=_release_policy_server_cohort(principal),
            client_build=observed_client_build,
            client_policy_version=str(
                request.headers.get("x-dreamjourney-policy-version") or ""
            ).strip() or None,
            client_policy_revision=_release_policy_int_header(
                request,
                "x-dreamjourney-policy-revision",
            ),
            client_account_generation=str(
                request.headers.get("x-dreamjourney-account-generation") or ""
            ).strip() or None,
            client_allowed=_release_policy_bool_header(
                request,
                "x-dreamjourney-feature-allowed",
            ),
            client_decision_id=str(
                request.headers.get("x-dreamjourney-feature-decision-id") or ""
            ).strip() or None,
            client_feature=str(
                request.headers.get("x-dreamjourney-feature") or ""
            ).strip() or None,
            expected_account_generation=_release_policy_account_generation(principal),
            require_client_capture=True,
        )
        RELEASE_POLICY_COMMAND_GATE.revalidate_effect(captured)
    except ReleasePolicyFeatureAccessDenied as error:
        RELEASE_POLICY_DECISION_RECORDER.record(
            feature=feature,
            policy_version=RELEASE_POLICY_SERVICE.POLICY_VERSION,
            client_build=observed_client_build,
            decision="deny",
            reason=error.reason,
            route=route,
        )
        raise HTTPException(
            status_code=403,
            detail={
                "code": "release_policy_denied",
                "feature": error.feature,
                "reason": error.reason,
                "policyRevision": error.policy_revision,
                "retryable": False,
            },
        ) from error

    RELEASE_POLICY_DECISION_RECORDER.record(
        feature=feature,
        policy_version=captured.policy_version,
        client_build=observed_client_build,
        decision="allow",
        reason=captured.server_reason,
        route=route,
    )
    return OwnerTruthCommandContext(
        vault_id=vault_id,
        owner_subject_id=owner_subject_id,
        actor_subject_id=owner_subject_id,
        authorization_capture=OwnerTruthCommandAuthorizationCapture(
            feature=captured.feature,
            policy_version=captured.policy_version,
            policy_revision=captured.policy_revision,
            emergency_revision=captured.emergency_revision,
            account_generation_hash=captured.account_generation,
            decision_id_hash=hashlib.sha256(captured.decision_id.encode("utf-8")).hexdigest(),
            # ReleaseAudience is a Literal[str], not an enum. Persist the
            # captured value directly in the value-minimized audit attachment.
            audience=str(captured.audience),
            cohort=captured.cohort,
            client_build=captured.client_build,
            expires_at=captured.expires_at.isoformat(),
        ),
    )


def _owner_truth_interview_natural_input_context(
    request: Request,
    *,
    vault_id: str,
) -> OwnerTruthCommandContext:
    """Authorize M0 natural input without opening review QA routes."""

    if str(request.headers.get("x-dreamjourney-qa-owner-truth") or "").strip() == "1":
        return _owner_truth_candidate_review_context(request, vault_id=vault_id)
    return _owner_truth_captured_release_policy_context(
        request,
        vault_id=vault_id,
        feature="echoTextInput",
        route=f"{request.method.upper()} /v2/vaults/*/interview-sessions",
        user_session_required_code="ownerTruthInterviewNaturalInputUserSessionRequired",
    )


def _owner_truth_interview_pending_review_batch_inbox_context(
    request: Request,
    *,
    vault_id: str,
) -> OwnerTruthCommandContext:
    """Authorize formal batch discovery without treating a QA header as a bypass."""

    return _owner_truth_captured_release_policy_context(
        request,
        vault_id=vault_id,
        feature="echoTextInput",
        route=(
            f"{request.method.upper()} /v2/vaults/*/"
            "interview-review-batches/pending"
        ),
        user_session_required_code="ownerTruthInterviewPendingReviewBatchUserSessionRequired",
    )


def _owner_truth_interview_review_batch_acknowledgement_context(
    request: Request,
    *,
    vault_id: str,
) -> OwnerTruthCommandContext:
    """Preserve QA acknowledgement while adding the captured formal path."""

    if str(request.headers.get("x-dreamjourney-qa-owner-truth") or "").strip() == "1":
        return _owner_truth_candidate_review_context(request, vault_id=vault_id)
    return _owner_truth_captured_release_policy_context(
        request,
        vault_id=vault_id,
        feature="echoTextInput",
        route=(
            f"{request.method.upper()} /v2/vaults/*/"
            "interview-review-batches/*/acknowledgement"
        ),
        user_session_required_code="ownerTruthInterviewReviewBatchAcknowledgementUserSessionRequired",
    )


def _owner_truth_interview_candidate_proposal_admission_context(
    request: Request,
    *,
    vault_id: str,
) -> OwnerTruthCommandContext:
    """Preserve QA admission while adding its separately-captured formal path.

    Formal Candidate proposal staging must not borrow ``echoTextInput`` from
    the interview/acknowledgement boundary. It is an independent action under
    ``ownerTruthCandidateReview`` and its authorization capture is persisted
    only in the admission ledger.
    """

    if str(request.headers.get("x-dreamjourney-qa-owner-truth") or "").strip() == "1":
        return _owner_truth_candidate_review_context(request, vault_id=vault_id)
    return _owner_truth_captured_release_policy_context(
        request,
        vault_id=vault_id,
        feature="ownerTruthCandidateReview",
        route=(
            f"{request.method.upper()} /v2/vaults/*/interview-review-batches/*/"
            "candidate-proposal/admit"
        ),
        user_session_required_code="ownerTruthInterviewCandidateProposalAdmissionUserSessionRequired",
    )


def _owner_truth_interview_candidate_proposal_status_context(
    request: Request,
    *,
    vault_id: str,
) -> OwnerTruthCommandContext:
    """Authorize value-free staging status without widening the QA lane.

    A formal Owner who has admitted a batch needs to distinguish a durable
    ``requested`` stage from a stale or invalidated one before the separately
    authorized confirmation read becomes actionable.  This route remains
    value-free and default-off: it accepts the existing QA header only for
    the QA path, otherwise it requires the same captured
    ``ownerTruthCandidateReview`` decision as formal admission/confirmation.
    """

    if str(request.headers.get("x-dreamjourney-qa-owner-truth") or "").strip() == "1":
        return _owner_truth_candidate_review_context(request, vault_id=vault_id)
    return _owner_truth_captured_release_policy_context(
        request,
        vault_id=vault_id,
        feature="ownerTruthCandidateReview",
        route=(
            f"{request.method.upper()} /v2/vaults/*/interview-review-batches/*/"
            "candidate-proposal/status"
        ),
        user_session_required_code="ownerTruthInterviewCandidateProposalStatusUserSessionRequired",
    )


_OWNER_TRUTH_INTERVIEW_BOUNDARY_PAYLOAD_FIELDS = frozenset(
    {
        "commandId",
        "threadId",
        "expectedSessionVersion",
        "boundary",
    }
)
_OWNER_TRUTH_INTERVIEW_END_PAYLOAD_FIELDS = frozenset(
    {
        "commandId",
        "threadId",
        "expectedThreadVersion",
        "expectedSessionVersion",
    }
)
_OWNER_TRUTH_INTERVIEW_END_OPTIONAL_PAYLOAD_FIELDS = frozenset(
    {"lastClientSequenceNumber"}
)
_OWNER_TRUTH_INTERVIEW_TOPIC_SWITCH_PAYLOAD_FIELDS = frozenset(
    {
        "commandId",
        "threadId",
        "expectedThreadVersion",
        "expectedSessionVersion",
    }
)
_OWNER_TRUTH_INTERVIEW_ORCHESTRATION_READ_PAYLOAD_FIELDS = frozenset(
    {
        "topicIncomplete",
        "needsClarification",
        "userChangedTopic",
        "userReopenedDoNotAskTopic",
        "isSensitive",
        "acceptedBroadenRecommendation",
    }
)
_OWNER_TRUTH_INTERVIEW_ORCHESTRATION_REQUIRED_PAYLOAD_FIELDS = frozenset(
    {
        "topicIncomplete",
        "needsClarification",
        "userChangedTopic",
        "isSensitive",
        "acceptedBroadenRecommendation",
    }
)
_OWNER_TRUTH_INTERVIEW_ORCHESTRATION_READ_TOPIC_ID = "qa-interview-orchestration"
_OWNER_TRUTH_INTERVIEW_APPEND_DECISION_AUDIT_TOPIC_ID = "ownerNarrativeAppendAudit"
_OWNER_TRUTH_INTERVIEW_PACING_PAYLOAD_FIELDS = frozenset(
    {
        "commandId",
        "threadId",
        "expectedSessionVersion",
        "event",
    }
)
_OWNER_TRUTH_INTERVIEW_PACING_QA_EVENTS = frozenset(
    {
        InterviewPacingEvent.DEEPENING_COMPLETED,
        InterviewPacingEvent.SUMMARY_COMPLETED,
    }
)
_OWNER_TRUTH_DEFER_WITH_CONTINUATION_PAYLOAD_FIELDS = frozenset(
    {
        "commandId",
        "threadId",
        "expectedSessionVersion",
        "memoryVersionId",
        "targetDimension",
        "missingFacet",
    }
)
_OWNER_TRUTH_FORMAL_INTERVIEW_BOUNDARIES = frozenset(
    {
        InterviewBoundary.SKIP_ONCE.value,
        InterviewBoundary.COOLDOWN.value,
        InterviewBoundary.DO_NOT_ASK.value,
    }
)


def _owner_truth_formal_interview_boundary_command(
    *,
    payload: Dict[str, Any],
    session_id: str,
) -> SetInterviewBoundaryCommand:
    """Decode the bounded owner-control command without accepting free text.

    Reopening a paused interview is intentionally not part of this route.  It
    needs a separately reviewed product action rather than an accidental
    boundary write from a generic client payload.
    """

    if set(payload) != _OWNER_TRUTH_INTERVIEW_BOUNDARY_PAYLOAD_FIELDS:
        raise HTTPException(
            status_code=400,
            detail={"code": "ownerTruthInterviewSessionInvalid"},
        )
    command_id = payload.get("commandId")
    thread_id = payload.get("threadId")
    expected_session_version = payload.get("expectedSessionVersion")
    boundary = payload.get("boundary")
    if (
        not isinstance(command_id, str)
        or not isinstance(thread_id, str)
        or type(expected_session_version) is not int
        or not isinstance(boundary, str)
        or boundary not in _OWNER_TRUTH_FORMAL_INTERVIEW_BOUNDARIES
    ):
        raise HTTPException(
            status_code=400,
            detail={"code": "ownerTruthInterviewSessionInvalid"},
        )
    return SetInterviewBoundaryCommand(
        command_id=command_id,
        thread_id=thread_id,
        session_id=session_id,
        expected_session_version=expected_session_version,
        boundary=InterviewBoundary(boundary),
    )


def _owner_truth_end_interview_session_command(
    *,
    payload: Dict[str, Any],
    session_id: str,
) -> EndInterviewSessionCommand:
    """Decode an explicit, value-free end-of-session lifecycle fence."""

    if (
        not _OWNER_TRUTH_INTERVIEW_END_PAYLOAD_FIELDS.issubset(payload)
        or not set(payload).issubset(
            _OWNER_TRUTH_INTERVIEW_END_PAYLOAD_FIELDS
            | _OWNER_TRUTH_INTERVIEW_END_OPTIONAL_PAYLOAD_FIELDS
        )
    ):
        raise HTTPException(
            status_code=400,
            detail={"code": "ownerTruthInterviewSessionInvalid"},
        )
    command_id = payload.get("commandId")
    thread_id = payload.get("threadId")
    expected_thread_version = payload.get("expectedThreadVersion")
    expected_session_version = payload.get("expectedSessionVersion")
    last_client_sequence_number = payload.get("lastClientSequenceNumber")
    if (
        not isinstance(command_id, str)
        or not isinstance(thread_id, str)
        or type(expected_thread_version) is not int
        or type(expected_session_version) is not int
        or (
            "lastClientSequenceNumber" in payload
            and type(last_client_sequence_number) is not int
        )
    ):
        raise HTTPException(
            status_code=400,
            detail={"code": "ownerTruthInterviewSessionInvalid"},
        )
    return EndInterviewSessionCommand(
        command_id=command_id,
        thread_id=thread_id,
        session_id=session_id,
        expected_thread_version=expected_thread_version,
        expected_session_version=expected_session_version,
        last_client_sequence_number=last_client_sequence_number,
    )


def _owner_truth_pause_interview_for_topic_switch_command(
    *,
    payload: Dict[str, Any],
    session_id: str,
) -> PauseInterviewForTopicSwitchCommand:
    """Decode the value-free fence that closes one thread before a new topic.

    Topic classification and text stay outside this route.  The caller only
    supplies the optimistic versions needed to pause the current private
    thread/session pair; starting the next thread remains the existing,
    separate natural-input command.
    """

    if set(payload) != _OWNER_TRUTH_INTERVIEW_TOPIC_SWITCH_PAYLOAD_FIELDS:
        raise HTTPException(
            status_code=400,
            detail={"code": "ownerTruthInterviewSessionInvalid"},
        )
    command_id = payload.get("commandId")
    thread_id = payload.get("threadId")
    expected_thread_version = payload.get("expectedThreadVersion")
    expected_session_version = payload.get("expectedSessionVersion")
    if (
        not isinstance(command_id, str)
        or not isinstance(thread_id, str)
        or type(expected_thread_version) is not int
        or type(expected_session_version) is not int
    ):
        raise HTTPException(
            status_code=400,
            detail={"code": "ownerTruthInterviewSessionInvalid"},
        )
    return PauseInterviewForTopicSwitchCommand(
        command_id=command_id,
        thread_id=thread_id,
        session_id=session_id,
        expected_thread_version=expected_thread_version,
        expected_session_version=expected_session_version,
    )


def _owner_truth_interview_orchestration_read_signals(
    *,
    payload: Dict[str, Any],
) -> InterviewSessionOrchestrationSignals:
    """Decode bounded policy hints without accepting topic or message content.

    The policy service needs an opaque topic identifier only to satisfy its
    deterministic input contract.  QA callers never control that identifier;
    this read uses a stable server-owned opaque value and accepts five required
    boolean hints plus one backward-compatible optional hint. It remains a read
    and cannot change the interview session.
    """

    payload_fields = set(payload)
    if (
        not _OWNER_TRUTH_INTERVIEW_ORCHESTRATION_REQUIRED_PAYLOAD_FIELDS.issubset(
            payload_fields
        )
        or not payload_fields.issubset(
            _OWNER_TRUTH_INTERVIEW_ORCHESTRATION_READ_PAYLOAD_FIELDS
        )
    ):
        raise HTTPException(
            status_code=400,
            detail={"code": "ownerTruthInterviewOrchestrationInvalid"},
        )
    values = {
        "topic_incomplete": payload.get("topicIncomplete"),
        "needs_clarification": payload.get("needsClarification"),
        "user_changed_topic": payload.get("userChangedTopic"),
        "user_reopened_do_not_ask_topic": payload.get(
            "userReopenedDoNotAskTopic", False
        ),
        "is_sensitive": payload.get("isSensitive"),
        "accepted_broaden_recommendation": payload.get(
            "acceptedBroadenRecommendation"
        ),
    }
    if any(type(value) is not bool for value in values.values()):
        raise HTTPException(
            status_code=400,
            detail={"code": "ownerTruthInterviewOrchestrationInvalid"},
        )
    return InterviewSessionOrchestrationSignals(
        topic_id=_OWNER_TRUTH_INTERVIEW_ORCHESTRATION_READ_TOPIC_ID,
        **values,
    )


def _record_owner_truth_interview_append_decision_audit(
    *,
    command: AppendInterviewMessageCommand,
    result: Any,
    context: OwnerTruthCommandContext,
) -> None:
    """Bind a successful Owner narrative append to a value-free audit receipt.

    This helper runs inside the aggregate append transaction. Its server-owned,
    all-false signal envelope never derives a topic, classification, or policy
    fact from the narrative text.
    """

    if not OWNER_TRUTH_INTERVIEW_DECISION_AUDIT_ENABLED:
        return
    message_id = getattr(result, "message_id", None)
    session_version = getattr(result, "session_version", None)
    if not isinstance(message_id, str) or not message_id or type(session_version) is not int:
        raise OwnerTruthConversationError(
            "interview append result cannot bind a decision audit"
        )
    signals = InterviewSessionOrchestrationSignals(
        topic_id=_OWNER_TRUTH_INTERVIEW_APPEND_DECISION_AUDIT_TOPIC_ID,
    )
    if OWNER_TRUTH_TOPIC_SHIFT_SHADOW_ENABLED:
        detection = TopicShiftDetector().detect(command.text)
        signals = InterviewSessionOrchestrationSignals(
            topic_id=_OWNER_TRUTH_INTERVIEW_APPEND_DECISION_AUDIT_TOPIC_ID,
            user_changed_topic=detection.user_changed_topic,
        )
    OwnerTruthInterviewDecisionAuditService(
        store,
        enabled=True,
    ).decide_and_record_in_active_unit_of_work(
        command=OwnerTruthInterviewDecisionAuditCommand(
            command_id=(
                "owner-truth-interview-append-decision-audit:"
                f"{command.command_id}"
            ),
            thread_id=command.thread_id,
            session_id=command.session_id,
            message_id=message_id,
            expected_session_version=session_version,
        ),
        context=context,
        signals=signals,
    )


def _owner_truth_interview_pacing_command(
    *,
    payload: Dict[str, Any],
    session_id: str,
) -> RecordInterviewPacingCommand:
    """Decode the two QA-only pacing facts without accepting content or policy overrides."""

    if set(payload) != _OWNER_TRUTH_INTERVIEW_PACING_PAYLOAD_FIELDS:
        raise OwnerTruthConversationError("interview pacing contains unsupported fields")
    command_id = payload.get("commandId")
    thread_id = payload.get("threadId")
    expected_session_version = payload.get("expectedSessionVersion")
    event_raw = payload.get("event")
    if (
        not isinstance(command_id, str)
        or not isinstance(thread_id, str)
        or type(expected_session_version) is not int
        or not isinstance(event_raw, str)
    ):
        raise OwnerTruthConversationError("interview pacing payload is malformed")
    try:
        event = InterviewPacingEvent(event_raw)
    except ValueError as error:
        raise OwnerTruthConversationError("interview pacing event is not supported") from error
    if event not in _OWNER_TRUTH_INTERVIEW_PACING_QA_EVENTS:
        raise OwnerTruthConversationError("interview pacing event is unavailable in QA")
    return RecordInterviewPacingCommand(
        command_id=command_id,
        thread_id=thread_id,
        session_id=session_id,
        expected_session_version=expected_session_version,
        event=event,
    )


def _owner_truth_defer_with_continuation_commands(
    *,
    payload: Dict[str, Any],
    session_id: str,
) -> tuple[SetInterviewBoundaryCommand, OwnerTruthSavedContinuationCueCommand]:
    """Decode one value-free ``later`` action into two atomic child commands.

    The caller cannot choose a boundary, pass a child command id, or attach
    text. The cue's derived command id keeps cue replay distinct from the
    boundary receipt while preserving one stable caller command id.
    """

    if set(payload) != _OWNER_TRUTH_DEFER_WITH_CONTINUATION_PAYLOAD_FIELDS:
        raise OwnerTruthSavedContinuationCueError(
            "defer with continuation contains unsupported fields"
        )
    command_id = payload.get("commandId")
    thread_id = payload.get("threadId")
    expected_session_version = payload.get("expectedSessionVersion")
    if (
        not isinstance(command_id, str)
        or not isinstance(thread_id, str)
        or type(expected_session_version) is not int
    ):
        raise OwnerTruthSavedContinuationCueError(
            "defer with continuation contains invalid command fields"
        )
    boundary = SetInterviewBoundaryCommand(
        command_id=command_id,
        thread_id=thread_id,
        session_id=session_id,
        expected_session_version=expected_session_version,
        boundary=InterviewBoundary.COOLDOWN,
    )
    cue = OwnerTruthSavedContinuationCueCommand(
        command_id=f"{boundary.command_id}:saved-continuation",
        thread_id=boundary.thread_id,
        session_id=boundary.session_id,
        expected_session_version=boundary.expected_session_version,
        memory_version_id=str(payload.get("memoryVersionId") or ""),
        target_dimension=payload.get("targetDimension"),
        missing_facet=str(payload.get("missingFacet") or ""),
    )
    return boundary, cue


_OWNER_TRUTH_RESTORE_DO_NOT_ASK_PAYLOAD_FIELDS = frozenset(
    {
        "commandId",
        "threadId",
        "expectedSessionVersion",
        "confirmed",
    }
)

_OWNER_TRUTH_RESTORE_COOLDOWN_PAYLOAD_FIELDS = frozenset(
    {
        "commandId",
        "threadId",
        "expectedSessionVersion",
    }
)

_OWNER_TRUTH_INTERVIEW_REVIEW_BATCH_ACKNOWLEDGEMENT_PAYLOAD_FIELDS = frozenset(
    {
        "commandId",
        "threadId",
        "sessionId",
        "expectedSessionVersion",
        "expectedReviewBatchVersion",
    }
)

_OWNER_TRUTH_INTERVIEW_CANDIDATE_PROPOSAL_PAYLOAD_FIELDS = frozenset(
    {
        "commandId",
        "expectedReviewBatchVersion",
    }
)


def _owner_truth_restore_do_not_ask_command(
    *,
    payload: Dict[str, Any],
    session_id: str,
) -> RestoreDoNotAskInterviewBoundaryCommand:
    """Decode the separately reviewed, explicitly confirmed reopen command."""

    if set(payload) != _OWNER_TRUTH_RESTORE_DO_NOT_ASK_PAYLOAD_FIELDS:
        raise HTTPException(
            status_code=400,
            detail={"code": "ownerTruthInterviewSessionInvalid"},
        )
    command_id = payload.get("commandId")
    thread_id = payload.get("threadId")
    expected_session_version = payload.get("expectedSessionVersion")
    confirmed = payload.get("confirmed")
    if (
        not isinstance(command_id, str)
        or not isinstance(thread_id, str)
        or type(expected_session_version) is not int
        or confirmed is not True
    ):
        raise HTTPException(
            status_code=400,
            detail={"code": "ownerTruthInterviewSessionInvalid"},
        )
    return RestoreDoNotAskInterviewBoundaryCommand(
        command_id=command_id,
        thread_id=thread_id,
        session_id=session_id,
        expected_session_version=expected_session_version,
        confirmed=confirmed,
    )


def _owner_truth_restore_cooldown_command(
    *,
    payload: Dict[str, Any],
    session_id: str,
) -> RestoreCooldownThreadPreferenceCommand:
    """Decode explicit, server-clock-gated cooldown restoration."""

    if set(payload) != _OWNER_TRUTH_RESTORE_COOLDOWN_PAYLOAD_FIELDS:
        raise HTTPException(
            status_code=400,
            detail={"code": "ownerTruthInterviewSessionInvalid"},
        )
    command_id = payload.get("commandId")
    thread_id = payload.get("threadId")
    expected_session_version = payload.get("expectedSessionVersion")
    if (
        not isinstance(command_id, str)
        or not isinstance(thread_id, str)
        or type(expected_session_version) is not int
    ):
        raise HTTPException(
            status_code=400,
            detail={"code": "ownerTruthInterviewSessionInvalid"},
        )
    return RestoreCooldownThreadPreferenceCommand(
        command_id=command_id,
        thread_id=thread_id,
        session_id=session_id,
        expected_session_version=expected_session_version,
    )


def _owner_truth_acknowledge_interview_review_batch_command(
    *,
    payload: Dict[str, Any],
    review_batch_id: str,
) -> AcknowledgeInterviewReviewBatchCommand:
    """Decode the owner-only acknowledgement without accepting review content.

    Acknowledgement only advances a frozen review boundary. Candidate extraction,
    Candidate decisions, Memory activation and Provider effects remain separate
    authority steps and cannot be smuggled into this payload.
    """

    if set(payload) != _OWNER_TRUTH_INTERVIEW_REVIEW_BATCH_ACKNOWLEDGEMENT_PAYLOAD_FIELDS:
        raise HTTPException(
            status_code=400,
            detail={"code": "ownerTruthInterviewSessionInvalid"},
        )
    command_id = payload.get("commandId")
    thread_id = payload.get("threadId")
    session_id = payload.get("sessionId")
    expected_session_version = payload.get("expectedSessionVersion")
    expected_review_batch_version = payload.get("expectedReviewBatchVersion")
    if (
        not isinstance(command_id, str)
        or not isinstance(thread_id, str)
        or not isinstance(session_id, str)
        or type(expected_session_version) is not int
        or type(expected_review_batch_version) is not int
    ):
        raise HTTPException(
            status_code=400,
            detail={"code": "ownerTruthInterviewSessionInvalid"},
        )
    return AcknowledgeInterviewReviewBatchCommand(
        command_id=command_id,
        thread_id=thread_id,
        session_id=session_id,
        review_batch_id=review_batch_id,
        expected_session_version=expected_session_version,
        expected_review_batch_version=expected_review_batch_version,
    )


def _owner_truth_admit_interview_review_batch_candidate_proposal_command(
    *,
    payload: Dict[str, Any],
    review_batch_id: str,
) -> AdmitInterviewReviewBatchForCandidateProposalCommand:
    """Decode the narrow candidate-admission action without transcript input.

    The immutable review batch already owns the private message window.  The
    client can only name the batch and assert the version it reviewed; it
    cannot substitute text, Source metadata, Candidates, or provider fields.
    """

    if set(payload) != _OWNER_TRUTH_INTERVIEW_CANDIDATE_PROPOSAL_PAYLOAD_FIELDS:
        raise HTTPException(
            status_code=400,
            detail={"code": "ownerTruthInterviewCandidateProposalInvalid"},
        )
    command_id = payload.get("commandId")
    expected_review_batch_version = payload.get("expectedReviewBatchVersion")
    if not isinstance(command_id, str) or type(expected_review_batch_version) is not int:
        raise HTTPException(
            status_code=400,
            detail={"code": "ownerTruthInterviewCandidateProposalInvalid"},
        )
    return AdmitInterviewReviewBatchForCandidateProposalCommand(
        command_id=command_id,
        review_batch_id=review_batch_id,
        expected_review_batch_version=expected_review_batch_version,
    )


def _owner_truth_interview_candidate_confirmation_context(
    request: Request,
    *,
    vault_id: str,
) -> OwnerTruthCommandContext:
    """Authorize the default-off product confirmation read, never QA routes."""

    return _owner_truth_captured_release_policy_context(
        request,
        vault_id=vault_id,
        feature="ownerTruthCandidateReview",
        route=(
            f"{request.method.upper()} /v2/vaults/*/interview-review-batches/*/confirmation"
        ),
        user_session_required_code="ownerTruthInterviewCandidateConfirmationUserSessionRequired",
    )


def _owner_truth_interview_candidate_confirmation_inbox_context(
    request: Request,
    *,
    vault_id: str,
) -> OwnerTruthCommandContext:
    """Authorize formal confirmation discovery without accepting QA headers."""

    return _owner_truth_captured_release_policy_context(
        request,
        vault_id=vault_id,
        feature="ownerTruthCandidateReview",
        route=(
            f"{request.method.upper()} /v2/vaults/*/"
            "interview-candidate-confirmations"
        ),
        user_session_required_code="ownerTruthInterviewCandidateConfirmationUserSessionRequired",
    )


def _owner_truth_interview_candidate_confirmation_write_context(
    request: Request,
    *,
    vault_id: str,
) -> OwnerTruthCommandContext:
    """Authorize one product confirmation effect behind the captured policy.

    The formal confirmation action must stay separate from both the QA review
    routes and the read route. A QA header is never an authorization bypass.
    """

    return _owner_truth_captured_release_policy_context(
        request,
        vault_id=vault_id,
        feature="ownerTruthCandidateReview",
        route=(
            f"{request.method.upper()} /v2/vaults/*/interview-review-batches/*/"
            "confirmation/batch-accept"
        ),
        user_session_required_code="ownerTruthInterviewCandidateConfirmationUserSessionRequired",
    )


def _owner_truth_interview_candidate_confirmation_single_decision_context(
    request: Request,
    *,
    vault_id: str,
) -> OwnerTruthCommandContext:
    """Authorize one formal sensitive/single Candidate decision.

    This remains a default-off product route.  The captured release-policy
    evidence is persisted with the root decision so that a later explicit
    MemoryVersion activation can distinguish it from the QA-only review lane.
    """

    return _owner_truth_captured_release_policy_context(
        request,
        vault_id=vault_id,
        feature="ownerTruthCandidateReview",
        route=(
            f"{request.method.upper()} /v2/vaults/*/interview-review-batches/*/"
            "confirmation/candidates/*/decision"
        ),
        user_session_required_code="ownerTruthInterviewCandidateConfirmationUserSessionRequired",
    )


def _owner_truth_interview_candidate_confirmation_activation_context(
    request: Request,
    *,
    vault_id: str,
) -> OwnerTruthCommandContext:
    """Authorize the separate formal MemoryVersion activation command."""

    return _owner_truth_captured_release_policy_context(
        request,
        vault_id=vault_id,
        feature="ownerTruthCandidateReview",
        route=(
            f"{request.method.upper()} /v2/vaults/*/interview-review-batches/*/"
            "confirmation/candidates/*/memory-activation"
        ),
        user_session_required_code="ownerTruthInterviewCandidateConfirmationUserSessionRequired",
    )


def _owner_truth_interview_candidate_memory_activation_inbox_context(
    request: Request,
    *,
    vault_id: str,
) -> OwnerTruthCommandContext:
    """Authorize value-free formal activation retry discovery.

    The route deliberately shares the captured release-policy feature with
    formal confirmation.  A QA header alone cannot discover confirmation
    receipts or bypass the owner/session boundary.
    """

    return _owner_truth_captured_release_policy_context(
        request,
        vault_id=vault_id,
        feature="ownerTruthCandidateReview",
        route=(
            f"{request.method.upper()} /v2/vaults/*/"
            "interview-memory-activation-inbox"
        ),
        user_session_required_code="ownerTruthInterviewCandidateConfirmationUserSessionRequired",
    )


def _owner_truth_interview_candidate_memory_projection_recovery_inbox_context(
    request: Request,
    *,
    vault_id: str,
) -> OwnerTruthCommandContext:
    """Authorize content-free status discovery while Projection rebuilds.

    This shares the formal confirmation release-policy capture. It is a
    recovery status read only: callers cannot obtain Candidate, receipt,
    source, MemoryVersion, or worker details from this route.
    """

    return _owner_truth_captured_release_policy_context(
        request,
        vault_id=vault_id,
        feature="ownerTruthCandidateReview",
        route=(
            f"{request.method.upper()} /v2/vaults/*/"
            "interview-memory-projection-recovery-inbox"
        ),
        user_session_required_code="ownerTruthInterviewCandidateConfirmationUserSessionRequired",
    )


def _owner_truth_memory_projection_context(
    request: Request,
    *,
    vault_id: str,
) -> OwnerTruthCommandContext:
    owner_subject_id = _require_owner_truth_memory_projection_qa(request)
    return OwnerTruthCommandContext(
        vault_id=vault_id,
        owner_subject_id=owner_subject_id,
        actor_subject_id=owner_subject_id,
    )


def _owner_truth_kblite_compatibility_context(
    request: Request,
    *,
    vault_id: str,
) -> OwnerTruthCommandContext:
    owner_subject_id = _require_owner_truth_kblite_compatibility_qa(request)
    return OwnerTruthCommandContext(
        vault_id=vault_id,
        owner_subject_id=owner_subject_id,
        actor_subject_id=owner_subject_id,
    )


def _owner_truth_context_shadow_context(
    request: Request,
    *,
    vault_id: str,
) -> OwnerTruthCommandContext:
    owner_subject_id = _require_owner_truth_context_shadow_qa(request)
    return OwnerTruthCommandContext(
        vault_id=vault_id,
        owner_subject_id=owner_subject_id,
        actor_subject_id=owner_subject_id,
    )


def _owner_truth_answer_citation_context(
    request: Request,
    *,
    vault_id: str,
    allow_closed_pilot: bool = False,
) -> OwnerTruthCommandContext:
    """Authorize citation evidence without widening the feedback QA surface."""

    if str(request.headers.get("x-dreamjourney-qa-owner-truth") or "").strip() == "1":
        owner_subject_id = _require_owner_truth_answer_citation_qa(request)
        return OwnerTruthCommandContext(
            vault_id=vault_id,
            owner_subject_id=owner_subject_id,
            actor_subject_id=owner_subject_id,
        )
    if allow_closed_pilot:
        return _owner_truth_captured_release_policy_context(
            request,
            vault_id=vault_id,
            feature="ownerTruthCandidateReview",
            route=(
                f"{request.method.upper()} /v2/vaults/*/answer-citation-receipts"
                if request.method.upper() == "POST"
                else f"{request.method.upper()} /v2/vaults/*/answers/*/citations"
            ),
            user_session_required_code="ownerTruthAnswerCitationUserSessionRequired",
        )
    owner_subject_id = _require_owner_truth_answer_citation_qa(request)
    return OwnerTruthCommandContext(
        vault_id=vault_id,
        owner_subject_id=owner_subject_id,
        actor_subject_id=owner_subject_id,
    )


def _owner_truth_knowledge_dimension_confirmation_context(
    request: Request,
    *,
    vault_id: str,
) -> OwnerTruthCommandContext:
    owner_subject_id = _require_owner_truth_knowledge_dimension_confirmation_qa(request)
    return OwnerTruthCommandContext(
        vault_id=vault_id,
        owner_subject_id=owner_subject_id,
        actor_subject_id=owner_subject_id,
    )


def _owner_truth_knowledge_recommendation_read_context(
    request: Request,
    *,
    vault_id: str,
) -> OwnerTruthCommandContext:
    owner_subject_id = _require_owner_truth_knowledge_recommendation_read_qa(request)
    return OwnerTruthCommandContext(
        vault_id=vault_id,
        owner_subject_id=owner_subject_id,
        actor_subject_id=owner_subject_id,
    )


def _owner_truth_thread_summary_read_context(
    request: Request,
    *,
    vault_id: str,
) -> OwnerTruthCommandContext:
    owner_subject_id = _require_owner_truth_thread_summary_read_qa(request)
    return OwnerTruthCommandContext(
        vault_id=vault_id,
        owner_subject_id=owner_subject_id,
        actor_subject_id=owner_subject_id,
    )


def _owner_truth_thread_summary_projection_context(
    request: Request,
    *,
    vault_id: str,
) -> OwnerTruthCommandContext:
    owner_subject_id = _require_owner_truth_thread_summary_projection_qa(request)
    return OwnerTruthCommandContext(
        vault_id=vault_id,
        owner_subject_id=owner_subject_id,
        actor_subject_id=owner_subject_id,
    )


def _owner_truth_interview_session_outcome_read_context(
    request: Request,
    *,
    vault_id: str,
) -> OwnerTruthCommandContext:
    owner_subject_id = _require_owner_truth_interview_session_outcome_read_qa(request)
    return OwnerTruthCommandContext(
        vault_id=vault_id,
        owner_subject_id=owner_subject_id,
        actor_subject_id=owner_subject_id,
    )


def _owner_truth_life_map_read_context(
    request: Request,
    *,
    vault_id: str,
) -> OwnerTruthCommandContext:
    owner_subject_id = _require_owner_truth_life_map_read_qa(request)
    return OwnerTruthCommandContext(
        vault_id=vault_id,
        owner_subject_id=owner_subject_id,
        actor_subject_id=owner_subject_id,
    )


def _owner_truth_memory_search_read_context(
    request: Request,
    *,
    vault_id: str,
) -> OwnerTruthCommandContext:
    owner_subject_id = _require_owner_truth_memory_search_read_qa(request)
    return OwnerTruthCommandContext(
        vault_id=vault_id,
        owner_subject_id=owner_subject_id,
        actor_subject_id=owner_subject_id,
    )


def _owner_truth_memory_search_projection_context(
    request: Request,
    *,
    vault_id: str,
) -> OwnerTruthCommandContext:
    owner_subject_id = _require_owner_truth_memory_search_projection_qa(request)
    return OwnerTruthCommandContext(
        vault_id=vault_id,
        owner_subject_id=owner_subject_id,
        actor_subject_id=owner_subject_id,
    )


def _owner_truth_knowledge_recommendation_plan_context(
    request: Request,
    *,
    vault_id: str,
) -> OwnerTruthCommandContext:
    owner_subject_id = _require_owner_truth_knowledge_recommendation_plan_qa(request)
    return OwnerTruthCommandContext(
        vault_id=vault_id,
        owner_subject_id=owner_subject_id,
        actor_subject_id=owner_subject_id,
    )


def _owner_truth_guided_recommendation_presentation_context(
    request: Request,
    *,
    vault_id: str,
) -> OwnerTruthCommandContext:
    """Authorize the default-off product presentation without accepting QA."""

    normalized_path = request.url.path.rstrip("/")
    if normalized_path.endswith("/guided-recommendations/feedback"):
        route_suffix = "/guided-recommendations/feedback"
    elif normalized_path.endswith("/guided-recommendations/activate"):
        route_suffix = "/guided-recommendations/activate"
    else:
        route_suffix = "/guided-recommendations"
    return _owner_truth_captured_release_policy_context(
        request,
        vault_id=vault_id,
        feature="echoGuidedRecommendations",
        route=f"{request.method.upper()} /v2/vaults/*{route_suffix}",
        user_session_required_code="ownerTruthGuidedRecommendationUserSessionRequired",
    )


def _owner_truth_life_map_presentation_context(
    request: Request,
    *,
    vault_id: str,
) -> OwnerTruthCommandContext:
    """Authorize the independent default-off M0-B life-map surface."""

    return _owner_truth_captured_release_policy_context(
        request,
        vault_id=vault_id,
        feature="ownerTruthLifeMap",
        route=f"{request.method.upper()} /v2/vaults/*/life-map",
        user_session_required_code="ownerTruthLifeMapUserSessionRequired",
    )


def _owner_truth_memory_search_presentation_context(
    request: Request,
    *,
    vault_id: str,
) -> OwnerTruthCommandContext:
    """Authorize the independent default-off Owner recall-search surface."""

    return _owner_truth_captured_release_policy_context(
        request,
        vault_id=vault_id,
        feature="ownerTruthMemorySearch",
        route=f"{request.method.upper()} /v2/vaults/*/memory-search",
        user_session_required_code="ownerTruthMemorySearchUserSessionRequired",
    )


def _owner_truth_interview_session_outcome_presentation_context(
    request: Request,
    *,
    vault_id: str,
) -> OwnerTruthCommandContext:
    """Authorize the independent default-off interview outcome surface."""

    return _owner_truth_captured_release_policy_context(
        request,
        vault_id=vault_id,
        feature="ownerTruthInterviewOutcome",
        route=(
            f"{request.method.upper()} "
            "/v2/vaults/*/interview-sessions/*/outcome"
        ),
        user_session_required_code="ownerTruthInterviewOutcomeUserSessionRequired",
    )


def _owner_truth_knowledge_recommendation_activation_context(
    request: Request,
    *,
    vault_id: str,
) -> OwnerTruthCommandContext:
    owner_subject_id = _require_owner_truth_knowledge_recommendation_activation_qa(request)
    return OwnerTruthCommandContext(
        vault_id=vault_id,
        owner_subject_id=owner_subject_id,
        actor_subject_id=owner_subject_id,
    )


def _owner_truth_knowledge_recommendation_feedback_context(
    request: Request,
    *,
    vault_id: str,
) -> OwnerTruthCommandContext:
    owner_subject_id = _require_owner_truth_knowledge_recommendation_feedback_qa(request)
    return OwnerTruthCommandContext(
        vault_id=vault_id,
        owner_subject_id=owner_subject_id,
        actor_subject_id=owner_subject_id,
    )


def _owner_truth_saved_continuation_cue_context(
    request: Request,
    *,
    vault_id: str,
) -> OwnerTruthCommandContext:
    owner_subject_id = _require_owner_truth_saved_continuation_cue_qa(request)
    return OwnerTruthCommandContext(
        vault_id=vault_id,
        owner_subject_id=owner_subject_id,
        actor_subject_id=owner_subject_id,
    )


def _owner_truth_thread_preference_context(
    request: Request,
    *,
    vault_id: str,
) -> OwnerTruthCommandContext:
    owner_subject_id = _require_owner_truth_thread_preference_qa(request)
    return OwnerTruthCommandContext(
        vault_id=vault_id,
        owner_subject_id=owner_subject_id,
        actor_subject_id=owner_subject_id,
    )


def _owner_truth_correction_request_context(
    request: Request,
    *,
    vault_id: str,
) -> OwnerTruthCommandContext:
    """Authorize correction commands with QA or captured closed-pilot policy."""

    if str(request.headers.get("x-dreamjourney-qa-owner-truth") or "").strip() == "1":
        owner_subject_id = _require_owner_truth_correction_request_qa(request)
        return OwnerTruthCommandContext(
            vault_id=vault_id,
            owner_subject_id=owner_subject_id,
            actor_subject_id=owner_subject_id,
        )
    route = (
        f"{request.method.upper()} /v2/vaults/*/correction-requests/*/resolve"
        if "/correction-requests/" in request.url.path
        else f"{request.method.upper()} /v2/vaults/*/memories/*/corrections"
    )
    return _owner_truth_captured_release_policy_context(
        request,
        vault_id=vault_id,
        feature="ownerTruthCandidateReview",
        route=route,
        user_session_required_code="ownerTruthCorrectionRequestUserSessionRequired",
    )


def _owner_truth_formal_memory_context(
    request: Request,
    *,
    vault_id: str,
) -> OwnerTruthCommandContext:
    """Authorize the Owner-only formal-memory library and correction surface."""

    if str(request.headers.get("x-dreamjourney-qa-owner-truth") or "").strip() == "1":
        return _owner_truth_candidate_review_context(request, vault_id=vault_id)
    normalized_method = request.method.upper()
    if normalized_method == "GET" and request.url.path.endswith("/memory-profile"):
        route = "GET /v2/vaults/*/memory-profile"
    elif normalized_method == "GET" and request.url.path.endswith("/memories"):
        route = "GET /v2/vaults/*/memories"
    elif normalized_method == "GET":
        route = "GET /v2/vaults/*/memories/*"
    else:
        route = "POST /v2/vaults/*/memories/*/revisions"
    return _owner_truth_captured_release_policy_context(
        request,
        vault_id=vault_id,
        feature="ownerTruthCandidateReview",
        route=route,
        user_session_required_code="ownerTruthFormalMemoryUserSessionRequired",
    )


def _owner_truth_source_record_context(
    request: Request,
    *,
    vault_id: str,
) -> OwnerTruthCommandContext:
    """Authorize the Owner-only immutable submission history surface."""

    if str(request.headers.get("x-dreamjourney-qa-owner-truth") or "").strip() == "1":
        return _owner_truth_candidate_review_context(request, vault_id=vault_id)
    route = (
        "GET /v2/vaults/*/source-records"
        if request.url.path.endswith("/source-records")
        else "GET /v2/vaults/*/source-records/*"
    )
    return _owner_truth_captured_release_policy_context(
        request,
        vault_id=vault_id,
        feature="ownerTruthCandidateReview",
        route=route,
        user_session_required_code="ownerTruthSourceRecordUserSessionRequired",
    )


def _formal_memory_markdown_export_context(
    request: Request,
    *,
    vault_id: str,
) -> OwnerTruthCommandContext:
    """Authorize the public Owner-only formal-memory Markdown export surface."""

    suffix = request.url.path.split("/memory-exports/jobs", 1)[-1]
    route = f"{request.method.upper()} /v2/vaults/*/memory-exports/jobs{suffix}"
    return _owner_truth_captured_release_policy_context(
        request,
        vault_id=vault_id,
        feature="formalMemoryMarkdownExport",
        route=route,
        user_session_required_code="formalMemoryMarkdownExportUserSessionRequired",
    )


def _owner_truth_legacy_migration_context(
    request: Request,
    *,
    vault_id: str,
) -> OwnerTruthCommandContext:
    owner_subject_id = _require_owner_truth_legacy_migration_qa(request)
    return OwnerTruthCommandContext(
        vault_id=vault_id,
        owner_subject_id=owner_subject_id,
        actor_subject_id=owner_subject_id,
    )


def _owner_truth_candidate_review_http_error(
    error: OwnerTruthContractError,
) -> HTTPException:
    if isinstance(error, OwnerTruthCandidateReviewAccessDenied):
        return HTTPException(status_code=403, detail={"code": "ownerTruthCandidateReviewDenied"})
    if isinstance(error, OwnerTruthCandidateVersionConflict):
        return HTTPException(
            status_code=409,
            detail={
                "code": "ownerTruthCandidateVersionConflict",
                "expectedCandidateVersion": error.expected_version,
                "currentCandidateVersion": error.current_version,
            },
        )
    if isinstance(error, OwnerTruthCandidateReviewSourceInactive):
        return HTTPException(
            status_code=409,
            detail={"code": "ownerTruthCandidateSourceInactive"},
        )
    if isinstance(error, OwnerTruthCandidateReviewConflict):
        return HTTPException(
            status_code=409,
            detail={"code": "ownerTruthCandidateReviewConflict"},
        )
    return HTTPException(
        status_code=400,
        detail={"code": "ownerTruthCandidateReviewInvalid"},
    )


def _owner_truth_formal_memory_http_error(
    error: OwnerTruthFormalMemoryError,
) -> HTTPException:
    if isinstance(error, OwnerTruthFormalMemoryAccessDenied):
        return HTTPException(status_code=403, detail={"code": "ownerTruthFormalMemoryDenied"})
    if isinstance(error, OwnerTruthFormalMemoryPreviewRequired):
        return HTTPException(status_code=409, detail={
            "code": "ownerTruthFormalMemoryPreviewRequired", "retryable": False,
            "message": "本次修改未保存。请升级到最新版本，在预览变更后再确认保存。",
        })
    if isinstance(error, OwnerTruthFormalMemoryConflict):
        return HTTPException(status_code=409, detail={"code": "ownerTruthFormalMemoryConflict"})
    return HTTPException(status_code=400, detail={"code": "ownerTruthFormalMemoryInvalid"})


def _owner_truth_source_record_http_error(
    error: OwnerTruthSourceRecordError,
) -> HTTPException:
    if isinstance(error, OwnerTruthSourceRecordAccessDenied):
        return HTTPException(status_code=403, detail={"code": "ownerTruthSourceRecordDenied"})
    if isinstance(error, OwnerTruthSourceRecordNotFound):
        return HTTPException(status_code=404, detail={"code": "ownerTruthSourceRecordNotFound"})
    return HTTPException(status_code=400, detail={"code": "ownerTruthSourceRecordInvalid"})


def _publication_authority_http_error(error: PublicationAuthorityError) -> HTTPException:
    if isinstance(error, PublicationAuthorityAccessDenied):
        return HTTPException(status_code=403, detail={"code": "publicationAuthorityDenied"})
    if isinstance(error, PublicationAuthorityNotPublishable):
        return HTTPException(status_code=409, detail={"code": "publicationNotPublishable"})
    if isinstance(error, PublicationAuthorityConflict):
        return HTTPException(status_code=409, detail={"code": "publicationAuthorityConflict"})
    if isinstance(error, PublicationAuthorityDisabled):
        return HTTPException(status_code=404, detail={"code": "publicationAuthorityUnavailable"})
    return HTTPException(status_code=400, detail={"code": "publicationAuthorityInvalid"})


def _publication_authority_payload(
    payload: Mapping[str, Any],
    *,
    allowed_fields: set[str],
    required_fields: set[str],
) -> Mapping[str, Any]:
    unexpected = set(payload) - allowed_fields
    missing = {field for field in required_fields if field not in payload}
    if unexpected or missing:
        raise PublicationAuthorityError("publication payload shape is invalid")
    return payload


def _publication_authority_draft_command(
    payload: Mapping[str, Any],
) -> PublicationDraftCommand:
    if "items" in payload:
        value = _publication_authority_payload(
            payload,
            allowed_fields={"commandId", "items"},
            required_fields={"commandId", "items"},
        )
        raw_items = value.get("items")
        if not isinstance(raw_items, list):
            raise PublicationAuthorityError("publication items must be an array")
        items: list[PublicationDraftItemCommand] = []
        for raw_item in raw_items:
            if not isinstance(raw_item, Mapping):
                raise PublicationAuthorityError("publication item must be an object")
            item = _publication_authority_payload(
                raw_item,
                allowed_fields={"memoryVersionId", "publicTitle", "publicBody"},
                required_fields={"memoryVersionId", "publicTitle", "publicBody"},
            )
            items.append(
                PublicationDraftItemCommand(
                    memory_version_id=str(item.get("memoryVersionId") or ""),
                    public_title=str(item.get("publicTitle") or ""),
                    public_body=str(item.get("publicBody") or ""),
                )
            )
        return PublicationDraftCommand(
            command_id=str(value.get("commandId") or ""),
            items=tuple(items),
        )
    value = _publication_authority_payload(
        payload,
        allowed_fields={"commandId", "memoryVersionId", "publicTitle", "publicBody"},
        required_fields={"commandId", "memoryVersionId", "publicTitle", "publicBody"},
    )
    return PublicationDraftCommand(
        command_id=str(value.get("commandId") or ""),
        memory_version_id=str(value.get("memoryVersionId") or ""),
        public_title=str(value.get("publicTitle") or ""),
        public_body=str(value.get("publicBody") or ""),
    )


def _publication_authority_revision_draft_command(
    payload: Mapping[str, Any],
    *,
    publication_id: str,
) -> PublicationRevisionDraftCommand:
    value = _publication_authority_payload(
        payload,
        allowed_fields={
            "commandId",
            "expectedPublicationVersionId",
            "expectedPublicationVersion",
            "items",
        },
        required_fields={
            "commandId",
            "expectedPublicationVersionId",
            "expectedPublicationVersion",
            "items",
        },
    )
    raw_items = value.get("items")
    if not isinstance(raw_items, list):
        raise PublicationAuthorityError("publication revision items must be an array")
    items: list[PublicationRevisionDraftItemCommand] = []
    for raw_item in raw_items:
        if not isinstance(raw_item, Mapping):
            raise PublicationAuthorityError("publication revision item must be an object")
        item = _publication_authority_payload(
            raw_item,
            allowed_fields={"itemIndex", "publicTitle", "publicBody"},
            required_fields={"itemIndex", "publicTitle", "publicBody"},
        )
        items.append(
            PublicationRevisionDraftItemCommand(
                item_index=item.get("itemIndex"),
                public_title=str(item.get("publicTitle") or ""),
                public_body=str(item.get("publicBody") or ""),
            )
        )
    return PublicationRevisionDraftCommand(
        command_id=str(value.get("commandId") or ""),
        publication_id=publication_id,
        expected_publication_version_id=str(
            value.get("expectedPublicationVersionId") or ""
        ),
        expected_publication_version=value.get("expectedPublicationVersion"),
        items=tuple(items),
    )


def _publication_authority_confirm_command(
    payload: Mapping[str, Any],
    *,
    publication_id: str,
    draft_id: str,
) -> PublicationConfirmCommand:
    value = _publication_authority_payload(
        payload,
        allowed_fields={
            "commandId",
            "expectedDraftRevision",
            "expectedDraftSnapshotHash",
            "secondConfirmation",
        },
        required_fields={
            "commandId",
            "expectedDraftRevision",
            "expectedDraftSnapshotHash",
            "secondConfirmation",
        },
    )
    return PublicationConfirmCommand(
        command_id=str(value.get("commandId") or ""),
        publication_id=publication_id,
        draft_id=draft_id,
        expected_draft_revision=value.get("expectedDraftRevision"),
        expected_draft_snapshot_hash=str(value.get("expectedDraftSnapshotHash") or ""),
        second_confirmation=value.get("secondConfirmation"),
    )


def _publication_authority_draft_response(
    *,
    vault_id: str,
    result: PublicationDraftResult,
) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "schemaVersion": result.schema_version,
        "vaultId": vault_id,
        "publicationId": result.publication_id,
        "draftId": result.draft_id,
        "outcome": result.outcome,
        "state": result.state,
        "expectedDraftRevision": result.expected_draft_revision,
        "expectedDraftSnapshotHash": result.draft_snapshot_hash,
        "preview": {
            "title": result.preview_title,
            "body": result.preview_body,
        },
        "requiresSecondConfirmation": result.second_confirmation_required,
        "thirdPartyReviewRequired": result.third_party_review_required,
        "aiDisclosureRequired": True,
        "targetPublicationVersion": result.target_publication_version,
    }
    if result.base_publication_version_id is not None:
        payload["basePublicationVersionId"] = result.base_publication_version_id
    if result.items:
        payload["itemCount"] = result.item_count
        payload["items"] = [
            {
                "itemIndex": item.item_index,
                "itemSnapshotHash": item.item_snapshot_hash,
                "preview": {
                    "title": item.preview_title,
                    "body": item.preview_body,
                },
                "thirdPartyReviewRequired": item.third_party_review_required,
            }
            for item in result.items
        ]
        if result.schema_version != "publication-authority-v3":
            for payload_item, result_item in zip(payload["items"], result.items):
                payload_item["memoryVersionId"] = result_item.memory_version_id
    return payload


def _publication_authority_confirm_response(
    *,
    vault_id: str,
    result: PublicationConfirmResult,
) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "schemaVersion": result.schema_version,
        "vaultId": vault_id,
        "publicationId": result.publication_id,
        "draftId": result.draft_id,
        "publicationVersionId": result.publication_version_id,
        "publicationVersion": result.publication_version,
        "outcome": result.outcome,
        "publicationState": result.publication_state,
        "projectionState": result.projection_state,
        "publicProjectionHash": result.public_projection_hash,
        "aiDisclosureRequired": result.ai_disclosure_required,
    }
    if result.item_count > 1 or result.schema_version == "publication-authority-v3":
        payload["itemCount"] = result.item_count
        payload["publicProjectionItemHashes"] = list(result.public_projection_item_hashes)
    return payload


def _publication_owner_management_response(
    *,
    vault_id: str,
    summaries: tuple[PublicationOwnerPublicationSummary, ...],
) -> Dict[str, Any]:
    """Expose only the independent public preview and owner lifecycle state."""

    return {
        "schemaVersion": "publication-owner-management-v1",
        "vaultId": vault_id,
        "publications": [
            {
                "publicationId": item.publication_id,
                "publicationVersionId": item.publication_version_id,
                "draftId": item.draft_id,
                "draftRevision": item.draft_revision,
                # This is an optimistic-concurrency value for the QA-only
                # lifecycle command, not an account credential. It is scoped
                # to the already redacted owner publication summary.
                "lifecycleAuthorityEpoch": item.lifecycle_authority_epoch,
                "publicationState": item.publication_state,
                "projectionState": item.projection_state,
                "preview": {
                    "title": item.preview_title,
                    "body": item.preview_body,
                },
                "requiresSecondConfirmation": item.requires_second_confirmation,
                "thirdPartyReviewRequired": item.third_party_review_required,
                "aiDisclosureRequired": item.ai_disclosure_required,
            }
            for item in summaries
        ],
    }


def _publication_owner_version_audit_response(
    *,
    vault_id: str,
    publication_id: str,
    summaries: tuple[PublicationOwnerVersionSummary, ...],
) -> Dict[str, Any]:
    """Expose immutable public snapshots without private authority identifiers."""

    highest_version = max((item.version_number for item in summaries), default=0)
    return {
        "schemaVersion": "publication-owner-version-audit-v1",
        "vaultId": vault_id,
        "publicationId": publication_id,
        "versions": [
            {
                "publicationVersionId": version.publication_version_id,
                "versionNumber": version.version_number,
                "confirmedAt": version.confirmed_at.isoformat(),
                "projectionState": version.projection_state,
                "publicSnapshotHash": version.public_snapshot_hash,
                "isCurrent": version.version_number == highest_version,
                "itemCount": len(version.items),
                "items": [
                    {
                        "itemIndex": item.item_index,
                        "publicTitle": item.public_title,
                        "publicBody": item.public_body,
                        "aiDisclosureRequired": item.ai_disclosure_required,
                    }
                    for item in version.items
                ],
            }
            for version in summaries
        ],
    }


def _publication_owner_grant_list_response(
    *,
    vault_id: str,
    summaries: tuple[PublicationOwnerGrantSummary, ...],
    product_contract: bool = False,
) -> Dict[str, Any]:
    """Return lifecycle state with only a masked recipient label."""

    return {
        "schemaVersion": (
            "publication-owner-grant-list-v2"
            if product_contract
            else "publication-owner-grant-list-v1"
        ),
        "vaultId": vault_id,
        "grants": [
            {
                "grantId": item.grant_id,
                "publicationId": item.publication_id,
                "publicationVersionId": item.publication_version_id,
                "recipientDisplayLabel": item.grantee_display_label,
                "state": item.state,
                "expiresAt": item.expires_at.isoformat(),
                **(
                    {}
                    if product_contract
                    else {"useRemaining": item.use_remaining}
                ),
            }
            for item in summaries
        ],
    }


def _publication_visitor_access_http_error(
    error: PublicationVisitorAccessError,
) -> HTTPException:
    if isinstance(error, PublicationVisitorAccessDisabled):
        return HTTPException(
            status_code=404,
            detail={"code": "publicationVisitorAccessUnavailable"},
        )
    if isinstance(error, PublicationVisitorAdultVerificationRequired):
        return HTTPException(
            status_code=409,
            detail={"code": "publicationVisitorAdultVerificationRequired"},
        )
    if isinstance(error, PublicationGrantRecipientUnavailable):
        return HTTPException(
            status_code=409,
            detail={"code": "publicationGrantRecipientUnavailable"},
        )
    if isinstance(error, PublicationVisitorAccessDenied):
        return HTTPException(
            status_code=403,
            detail={"code": "publicationVisitorAccessDenied"},
        )
    if isinstance(error, PublicationVisitorAccessUnavailable):
        return HTTPException(
            status_code=409,
            detail={"code": "publicationVisitorAccessUnavailable"},
        )
    if isinstance(error, PublicationVisitorAccessConflict):
        return HTTPException(
            status_code=409,
            detail={"code": "publicationVisitorAccessConflict"},
        )
    return HTTPException(
        status_code=400,
        detail={"code": "publicationVisitorAccessInvalid"},
    )


def _publication_visitor_access_payload(
    payload: Mapping[str, Any],
    *,
    allowed_fields: set[str],
    required_fields: set[str],
) -> Mapping[str, Any]:
    unexpected = set(payload) - allowed_fields
    missing = {field for field in required_fields if field not in payload}
    if unexpected or missing:
        raise PublicationVisitorAccessError("publication visitor payload shape is invalid")
    return payload


def _publication_visitor_access_expiry(value: object) -> datetime:
    try:
        parsed = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    except (TypeError, ValueError) as exc:
        raise PublicationVisitorAccessError("expiresAt must be an ISO-8601 timestamp") from exc
    if parsed.tzinfo is None:
        raise PublicationVisitorAccessError("expiresAt must include a timezone")
    return parsed.astimezone(timezone.utc)


def _publication_grant_issue_command(
    payload: Mapping[str, Any],
) -> PublicationGrantIssueCommand:
    value = _publication_visitor_access_payload(
        payload,
        allowed_fields={
            "commandId",
            "publicationId",
            "publicationVersionId",
            "granteeUserId",
            "granteeDisplayLabel",
            "expiresAt",
            "useLimit",
        },
        required_fields={
            "commandId",
            "publicationId",
            "publicationVersionId",
            "granteeUserId",
            "expiresAt",
            "useLimit",
        },
    )
    return PublicationGrantIssueCommand(
        command_id=str(value.get("commandId") or ""),
        publication_id=str(value.get("publicationId") or ""),
        publication_version_id=str(value.get("publicationVersionId") or ""),
        grantee_subject_id=str(value.get("granteeUserId") or ""),
        expires_at=_publication_visitor_access_expiry(value.get("expiresAt")),
        use_limit=value.get("useLimit"),
        grantee_display_label=str(value.get("granteeDisplayLabel") or "已注册账户"),
    )


_PUBLICATION_PRODUCT_GRANT_SAFETY_USE_LIMIT = 100


def _publication_registered_grant_issue_command(
    context: OwnerTruthCommandContext,
    payload: Mapping[str, Any],
) -> PublicationGrantIssueCommand:
    value = _publication_visitor_access_payload(
        payload,
        allowed_fields={
            "commandId",
            "publicationId",
            "publicationVersionId",
            "recipient",
            "expiresAt",
        },
        required_fields={
            "commandId",
            "publicationId",
            "publicationVersionId",
            "recipient",
            "expiresAt",
        },
    )
    recipient = value.get("recipient")
    if not isinstance(recipient, Mapping):
        raise PublicationVisitorAccessError("recipient must be an object")
    normalized_recipient = _publication_visitor_access_payload(
        recipient,
        allowed_fields={"type", "value"},
        required_fields={"type", "value"},
    )
    recipient_type = str(normalized_recipient.get("type") or "").strip()
    recipient_value = str(normalized_recipient.get("value") or "").strip()
    if recipient_type == "phone":
        phone_digits = normalized_phone_digits(recipient_value)
        if not 8 <= len(phone_digits) <= 20:
            raise PublicationVisitorAccessError("recipient phone is invalid")
        recipient_user_id = stable_user_id(phone_digits)
        display_label = f"手机号尾号 {phone_digits[-4:]}"
    elif recipient_type == "accountId":
        if not recipient_value.startswith("user_") or len(recipient_value) > 128:
            raise PublicationVisitorAccessError("recipient account ID is invalid")
        recipient_user_id = recipient_value
        display_label = f"账户 · {recipient_user_id[-6:]}"
    else:
        raise PublicationVisitorAccessError("recipient type is invalid")

    recipient_user = _store_get_user(recipient_user_id)
    if (
        recipient_user is None
        or recipient_user_id == context.owner_subject_id
        or str(recipient_user.get("deletionState") or "active") != "active"
        or str(recipient_user.get("accessState") or "active") != "active"
    ):
        raise PublicationGrantRecipientUnavailable(
            "registered recipient is unavailable"
        )
    return PublicationGrantIssueCommand(
        command_id=str(value.get("commandId") or ""),
        publication_id=str(value.get("publicationId") or ""),
        publication_version_id=str(value.get("publicationVersionId") or ""),
        grantee_subject_id=recipient_user_id,
        grantee_display_label=display_label,
        expires_at=_publication_visitor_access_expiry(value.get("expiresAt")),
        use_limit=_PUBLICATION_PRODUCT_GRANT_SAFETY_USE_LIMIT,
    )


def _publication_grant_revoke_command(
    payload: Mapping[str, Any],
    *,
    grant_id: str,
) -> PublicationGrantRevokeCommand:
    value = _publication_visitor_access_payload(
        payload,
        allowed_fields={"commandId"},
        required_fields={"commandId"},
    )
    return PublicationGrantRevokeCommand(
        command_id=str(value.get("commandId") or ""),
        grant_id=grant_id,
    )


def _publication_visitor_session_command(
    payload: Mapping[str, Any],
) -> PublicationVisitorSessionCommand:
    value = _publication_visitor_access_payload(
        payload,
        allowed_fields={"commandId", "grantCredential", "sessionCredential"},
        required_fields={"commandId", "grantCredential", "sessionCredential"},
    )
    return PublicationVisitorSessionCommand(
        command_id=str(value.get("commandId") or ""),
        session_credential=str(value.get("sessionCredential") or ""),
        grant_credential=str(value.get("grantCredential") or ""),
    )


def _publication_registered_visitor_session_command(
    payload: Mapping[str, Any],
) -> PublicationVisitorSessionCommand:
    value = _publication_visitor_access_payload(
        payload,
        allowed_fields={"commandId", "sessionCredential"},
        required_fields={"commandId", "sessionCredential"},
    )
    return PublicationVisitorSessionCommand(
        command_id=str(value.get("commandId") or ""),
        session_credential=str(value.get("sessionCredential") or ""),
    )


def _publication_visitor_reader_payload(
    payload: Mapping[str, Any],
    *,
    allow_question: bool,
) -> Mapping[str, Any]:
    allowed_fields = {"sessionCredential"}
    if allow_question:
        allowed_fields.add("question")
    return _publication_visitor_access_payload(
        payload,
        allowed_fields=allowed_fields,
        required_fields=allowed_fields,
    )


def _publication_grant_issue_response(
    *,
    vault_id: str,
    result: PublicationGrantIssueResult,
    product_contract: bool = False,
) -> Dict[str, Any]:
    response: Dict[str, Any] = {
        "schemaVersion": (
            "publication-owner-grant-issue-v1"
            if product_contract
            else "publication-visitor-access-v1"
        ),
        "vaultId": vault_id,
        "grantId": result.grant_id,
        "publicationId": result.publication_id,
        "publicationVersionId": result.publication_version_id,
        "recipientDisplayLabel": result.grantee_display_label,
        "outcome": result.outcome,
        "expiresAt": result.expires_at.isoformat(),
        "credentialIssued": result.grant_credential is not None and not product_contract,
    }
    if not product_contract:
        response["useRemaining"] = result.use_remaining
    # This raw credential is intentionally returned once at issuance only.
    if result.grant_credential is not None and not product_contract:
        response["grantCredential"] = result.grant_credential
    return response


def _publication_grant_revoke_response(
    *,
    vault_id: str,
    result: PublicationGrantRevokeResult,
) -> Dict[str, Any]:
    return {
        "schemaVersion": "publication-visitor-access-v1",
        "vaultId": vault_id,
        "grantId": result.grant_id,
        "outcome": result.outcome,
        "revokedSessionCount": result.revoked_session_count,
    }


def _publication_visitor_admission_response(
    result: PublicationVisitorAdmissionResult,
    *,
    product_contract: bool = False,
) -> Dict[str, Any]:
    response: Dict[str, Any] = {
        "schemaVersion": (
            "publication-visitor-admission-v2"
            if product_contract
            else "publication-visitor-access-v1"
        ),
        "grantId": result.grant_id,
        "visitorSessionId": result.session_id,
        "publicationId": result.publication_id,
        "publicationVersionId": result.publication_version_id,
        "outcome": result.outcome,
        "expiresAt": result.expires_at.isoformat(),
    }
    if not product_contract:
        response["ownerSubjectId"] = result.owner_subject_id
        response["useRemaining"] = result.use_remaining
    return response


def _publication_visitor_invitation_list_response(
    summaries: tuple[PublicationVisitorInvitationSummary, ...],
) -> Dict[str, Any]:
    return {
        "schemaVersion": "publication-visitor-invitation-list-v1",
        "invitations": [
            {
                "grantId": summary.grant_id,
                "publicationId": summary.publication_id,
                "publicationVersionId": summary.publication_version_id,
                "title": summary.title,
                "state": summary.state,
                "expiresAt": summary.expires_at.isoformat(),
            }
            for summary in summaries
        ],
    }


def _publication_lifecycle_http_error(
    error: PublicationLifecycleExecutionError,
) -> HTTPException:
    if isinstance(error, PublicationLifecycleExecutionDisabled):
        return HTTPException(
            status_code=404,
            detail={"code": "publicationLifecycleUnavailable"},
        )
    if isinstance(error, PublicationLifecycleExecutionAccessDenied):
        return HTTPException(
            status_code=403,
            detail={"code": "publicationLifecycleAccessDenied"},
        )
    if isinstance(error, PublicationLifecycleExecutionUnavailable):
        return HTTPException(
            status_code=409,
            detail={"code": "publicationLifecycleUnavailable"},
        )
    if isinstance(error, PublicationLifecycleExecutionConflict):
        return HTTPException(
            status_code=409,
            detail={"code": "publicationLifecycleConflict"},
        )
    return HTTPException(
        status_code=400,
        detail={"code": "publicationLifecycleInvalid"},
    )


def _publication_lifecycle_command(
    payload: Mapping[str, Any],
    *,
    publication_id: str,
    action: str,
) -> PublicationLifecycleExecutionCommand:
    allowed_fields = {"commandId", "expectedAuthorityEpoch"}
    if set(payload) - allowed_fields or allowed_fields - set(payload):
        raise PublicationLifecycleExecutionError("publication lifecycle payload shape is invalid")
    value = payload
    return PublicationLifecycleExecutionCommand(
        command_id=str(value.get("commandId") or ""),
        publication_id=publication_id,
        expected_authority_epoch=value.get("expectedAuthorityEpoch"),
        action=action,
    )


def _publication_lifecycle_response(
    result: PublicationLifecycleExecutionResult,
) -> Dict[str, Any]:
    """Return no content, credential, visitor, or provider-sensitive fields."""

    return {
        "schemaVersion": PUBLICATION_LIFECYCLE_EXECUTION_SCHEMA_VERSION,
        "vaultId": result.vault_id,
        "publicationId": result.publication_id,
        "publicationVersionId": result.publication_version_id,
        "outcome": result.outcome,
        "publicationState": result.publication_state,
        "projectionState": result.projection_state,
        "conflictHold": result.conflict_hold,
        "revokedGrantCount": result.revoked_grant_count,
        "revokedVisitorSessionCount": result.revoked_visitor_session_count,
        "receipt": {
            "receiptId": result.receipt_id,
            "reasonCode": result.reason_code,
            "accessDenyState": result.access_deny_state,
            "publicIndexCleanupState": result.public_index_cleanup_state,
            "runtimeCleanupState": result.runtime_cleanup_state,
        },
        "externalCleanup": [item.public_contract() for item in result.external_cleanup],
    }


def _materialize_publication_lifecycle_external_cleanup(
    result: PublicationLifecycleExecutionResult,
) -> PublicationLifecycleExecutionResult:
    """Queue redacted external cleanup only after the local deny UoW committed.

    The lifecycle transaction remains the source of truth for access denial.
    A post-commit failure to persist coordination records must never restore a
    public projection, grant, or Visitor session.  The empty summary is
    therefore intentional evidence of a deferred materialization, not a
    completed cleanup claim.
    """

    if result.external_cleanup:
        return result
    try:
        with store.request_unit_of_work(
            correlation_id=(
                "publication-lifecycle-external-cleanup:"
                f"{result.receipt_id}"
            ),
            command_id=f"publicationLifecycleExternalCleanup:{result.receipt_id}",
        ):
            cleanup_repository = store.publication_external_cleanup_repository()
            coordinator = PublicationExternalCleanupCoordinator(
                effect_repository=store.effect_kernel_repository(),
                provider_effect_repository=store.provider_effect_repository(),
                cleanup_repository=cleanup_repository,
            )
            statuses = coordinator.materialize(
                cleanup_repository.materialization_target(result.receipt_id)
            )
        return replace(result, external_cleanup=statuses)
    except (PublicationExternalCleanupError, RuntimeError) as exc:
        logger.warning(
            "publication lifecycle external cleanup materialization deferred",
            extra={"reasonCode": type(exc).__name__},
        )
        return result


def _owner_truth_text_capture_http_error(
    error: OwnerTruthContractError,
) -> HTTPException:
    if isinstance(error, OwnerTruthSourceAuthorityEpochConflict):
        return HTTPException(
            status_code=409,
            detail={
                "code": "ownerTruthSourceAuthorityEpochConflict",
                "expectedAuthorityEpoch": error.expected_epoch,
                "currentAuthorityEpoch": error.current_epoch,
            },
        )
    if isinstance(error, OwnerTruthSourceVersionConflict):
        return HTTPException(
            status_code=409,
            detail={
                "code": "ownerTruthSourceVersionConflict",
                "expectedSourceVersion": error.expected_version,
                "currentSourceVersion": error.current_version,
            },
        )
    if isinstance(error, OwnerTruthSourceCommandConflict):
        return HTTPException(status_code=409, detail={"code": "ownerTruthSourceCommandConflict"})
    return HTTPException(status_code=400, detail={"code": "ownerTruthTextCaptureInvalid"})


def _owner_truth_media_capture_http_error(
    error: OwnerTruthMediaIngestionError,
) -> HTTPException:
    if isinstance(error, OwnerTruthMediaAuthorityEpochConflict):
        return HTTPException(
            status_code=409,
            detail={
                "code": error.code,
                "expectedAuthorityEpoch": error.expected_epoch,
                "currentAuthorityEpoch": error.current_epoch,
            },
        )
    if isinstance(error, OwnerTruthMediaCaptureUnavailable):
        return HTTPException(
            status_code=503,
            detail={"code": error.code, "retryable": True},
        )
    if isinstance(error, OwnerTruthMediaKindProductClosed):
        feature = {
            "audio": "archiveAudioUpload",
            "video": "archiveVideoUpload",
        }.get(error.media_kind, "ownerMediaCaptureV1")
        return HTTPException(
            status_code=403,
            detail={
                "code": "release_policy_denied",
                "feature": feature,
                "reason": "productClosed",
                "retryable": False,
            },
        )
    if isinstance(error, OwnerTruthMediaAccessRevoked):
        return HTTPException(status_code=409, detail={"code": error.code, "retryable": False})
    if isinstance(error, OwnerTruthMediaVaultNotFound):
        return HTTPException(status_code=404, detail={"code": error.code})
    if isinstance(error, OwnerTruthMediaUploadNotFound):
        return HTTPException(status_code=404, detail={"code": error.code})
    if isinstance(error, OwnerTruthMediaUploadExpired):
        return HTTPException(
            status_code=409,
            detail={"code": error.code, "retryable": True},
        )
    if isinstance(error, OwnerTruthMediaUploadTokenInvalid):
        return HTTPException(status_code=403, detail={"code": error.code})
    if isinstance(error, OwnerTruthMediaUploadConflict):
        return HTTPException(status_code=409, detail={"code": error.code})
    if isinstance(error, OwnerTruthMediaUploadInvalid):
        return HTTPException(status_code=400, detail={"code": error.code})
    return HTTPException(status_code=400, detail={"code": "ownerTruthMediaIngestionInvalid"})


def _owner_truth_family_contribution_http_error(
    error: OwnerTruthContractError,
) -> HTTPException:
    code = getattr(error, "code", "ownerTruthFamilyContributionInvalid")
    if code in {
        "familyContributionVaultNotFound",
        "familyContributionRelationshipNotFound",
        "familyContributionGrantNotFound",
        "familyContributionSubmissionNotFound",
        "familyContributionMediaSourceNotFound",
    }:
        return HTTPException(status_code=404, detail={"code": code})
    if code in {
        "familyContributionGrantOwnerMismatch",
        "familyContributionGrantContributorMismatch",
        "familyContributionRelationshipOwnerMismatch",
        "familyContributionRelationshipSubjectMismatch",
        "familyContributionOwnerContextRequired",
        "familyContributionVaultOwnerMismatch",
    }:
        return HTTPException(status_code=403, detail={"code": code})
    if code in {
        "familyContributionVaultInactive",
        "familyContributionRelationshipInactive",
        "familyContributionRelationshipEpochMismatch",
        "familyContributionGrantInactive",
        "familyContributionGrantVersionMismatch",
        "familyContributionGrantCommandConflict",
        "familyContributionGrantScopeInvalid",
        "familyContributionGrantAdmissionModeMismatch",
        "familyContributionSubmissionVersionMismatch",
        "familyContributionSubmissionCommandConflict",
        "familyContributionSubmissionNotReviewable",
        "familyContributionMediaSourceInvalid",
    }:
        return HTTPException(status_code=409, detail={"code": code})
    if code in {"familyContributionAuthorizationCaptureInvalid"}:
        return HTTPException(status_code=403, detail={"code": code})
    return HTTPException(
        status_code=400,
        detail={"code": "ownerTruthFamilyContributionInvalid"},
    )


def _owner_truth_interview_candidate_proposal_http_error(
    error: OwnerTruthContractError,
) -> HTTPException:
    """Map the acknowledged-batch admission seam to stable QA-only errors."""

    if isinstance(
        error,
        (
            OwnerTruthInterviewCandidateProposalAccessDenied,
            OwnerTruthConversationAccessDenied,
        ),
    ):
        return HTTPException(
            status_code=403,
            detail={"code": "ownerTruthInterviewCandidateProposalDenied"},
        )
    if isinstance(error, OwnerTruthInterviewCandidateProposalVersionConflict):
        return HTTPException(
            status_code=409,
            detail={
                "code": "ownerTruthInterviewCandidateProposalVersionConflict",
                "expectedReviewBatchVersion": error.expected_version,
                "currentReviewBatchVersion": error.current_version,
            },
        )
    if isinstance(
        error,
        (
            OwnerTruthInterviewCandidateProposalConflict,
            OwnerTruthConversationConflict,
            OwnerTruthConversationVersionConflict,
            OwnerTruthInterviewSessionStateConflict,
        ),
    ):
        return HTTPException(
            status_code=409,
            detail={"code": "ownerTruthInterviewCandidateProposalConflict"},
        )
    if isinstance(
        error,
        (
            OwnerTruthInterviewCandidateProposalError,
            OwnerTruthConversationError,
        ),
    ):
        return HTTPException(
            status_code=400,
            detail={"code": "ownerTruthInterviewCandidateProposalInvalid"},
        )
    return HTTPException(
        status_code=400,
        detail={"code": "ownerTruthInterviewCandidateProposalInvalid"},
    )


def _owner_truth_interview_candidate_review_http_error(
    error: OwnerTruthContractError,
) -> HTTPException:
    """Map the M0-A non-activation review lane to stable QA-only errors."""

    if isinstance(
        error,
        (
            OwnerTruthInterviewCandidateReviewAccessDenied,
            OwnerTruthCandidateReviewAccessDenied,
        ),
    ):
        return HTTPException(
            status_code=403,
            detail={"code": "ownerTruthInterviewCandidateReviewDenied"},
        )
    if isinstance(error, OwnerTruthCandidateVersionConflict):
        return HTTPException(
            status_code=409,
            detail={
                "code": "ownerTruthInterviewCandidateVersionConflict",
                "expectedCandidateVersion": error.expected_version,
                "currentCandidateVersion": error.current_version,
            },
        )
    if isinstance(
        error,
        (
            OwnerTruthInterviewCandidateReviewSourceInactive,
            OwnerTruthCandidateReviewSourceInactive,
        ),
    ):
        return HTTPException(
            status_code=409,
            detail={"code": "ownerTruthInterviewCandidateSourceInactive"},
        )
    if isinstance(
        error,
        (
            OwnerTruthInterviewCandidateBatchDecisionNotReady,
            OwnerTruthInterviewCandidateSingleReviewNotReady,
        ),
    ):
        return HTTPException(
            status_code=409,
            detail={"code": "ownerTruthInterviewCandidateReviewNotReady"},
        )
    if isinstance(
        error,
        (
            OwnerTruthInterviewCandidateBatchDecisionSingleReviewRequired,
            OwnerTruthInterviewCandidateSingleReviewBatchRequired,
        ),
    ):
        return HTTPException(
            status_code=409,
            detail={"code": "ownerTruthInterviewCandidateSingleReviewRequired"},
        )
    if isinstance(
        error,
        (
            OwnerTruthInterviewCandidateReviewConflict,
            OwnerTruthInterviewCandidateBatchDecisionConflict,
            OwnerTruthInterviewCandidateSingleReviewConflict,
            OwnerTruthCandidateReviewConflict,
        ),
    ):
        return HTTPException(
            status_code=409,
            detail={"code": "ownerTruthInterviewCandidateReviewConflict"},
        )
    if isinstance(
        error,
        (
            OwnerTruthInterviewCandidateReviewError,
            OwnerTruthInterviewCandidateBatchDecisionError,
            OwnerTruthInterviewCandidateSingleReviewError,
            OwnerTruthCandidateReviewError,
        ),
    ):
        return HTTPException(
            status_code=400,
            detail={"code": "ownerTruthInterviewCandidateReviewInvalid"},
        )
    return HTTPException(
        status_code=400,
        detail={"code": "ownerTruthInterviewCandidateReviewInvalid"},
    )


def _owner_truth_interview_session_state_http_error(
    error: OwnerTruthContractError,
) -> HTTPException:
    """Keep the private session-state read behind stable QA-only errors."""

    if isinstance(error, OwnerTruthConversationAccessDenied):
        return HTTPException(
            status_code=403,
            detail={"code": "ownerTruthInterviewSessionDenied"},
        )
    if isinstance(
        error,
        (
            OwnerTruthConversationConflict,
            OwnerTruthConversationVersionConflict,
            OwnerTruthInterviewSessionStateConflict,
        ),
    ):
        return HTTPException(
            status_code=409,
            detail={"code": "ownerTruthInterviewSessionConflict"},
        )
    if isinstance(error, OwnerTruthInterviewTurnsPending):
        return HTTPException(
            status_code=409,
            detail={
                "code": "ownerTruthInterviewTurnsPending",
                "requestedClientSequence": error.requested_sequence,
                "continuousClientSequence": error.continuous_sequence,
            },
        )
    if isinstance(error, OwnerTruthConversationError):
        return HTTPException(
            status_code=400,
            detail={"code": "ownerTruthInterviewSessionInvalid"},
        )
    return HTTPException(
        status_code=400,
        detail={"code": "ownerTruthInterviewSessionInvalid"},
    )


def _owner_truth_interview_orchestration_http_error(
    error: Exception,
) -> HTTPException:
    """Keep QA policy reads value-free and independent from public Echo APIs."""

    if isinstance(error, OwnerTruthConversationAccessDenied):
        return HTTPException(
            status_code=403,
            detail={"code": "ownerTruthInterviewOrchestrationDenied"},
        )
    if isinstance(
        error,
        (
            OwnerTruthConversationConflict,
            OwnerTruthConversationVersionConflict,
            OwnerTruthInterviewSessionStateConflict,
        ),
    ):
        return HTTPException(
            status_code=409,
            detail={"code": "ownerTruthInterviewOrchestrationConflict"},
        )
    return HTTPException(
        status_code=400,
        detail={"code": "ownerTruthInterviewOrchestrationInvalid"},
    )


def _owner_truth_memory_projection_http_error(
    error: OwnerTruthMemoryProjectionError,
) -> HTTPException:
    if isinstance(error, OwnerTruthMemoryProjectionAccessDenied):
        return HTTPException(
            status_code=403,
            detail={"code": "ownerTruthMemoryProjectionDenied"},
        )
    return HTTPException(
        status_code=409,
        detail={"code": "ownerTruthMemoryProjectionUnavailable"},
    )


def _owner_truth_answer_citation_http_error(
    error: OwnerTruthMemoryProjectionError,
) -> HTTPException:
    if isinstance(error, OwnerTruthMemoryProjectionAccessDenied):
        return HTTPException(status_code=403, detail={"code": "ownerTruthAnswerCitationDenied"})
    if isinstance(error, OwnerTruthAnswerCitationConflict):
        return HTTPException(status_code=409, detail={"code": "ownerTruthAnswerCitationConflict"})
    return HTTPException(status_code=400, detail={"code": "ownerTruthAnswerCitationInvalid"})


def _owner_truth_answer_feedback_http_error(
    error: OwnerTruthMemoryProjectionError,
) -> HTTPException:
    if isinstance(error, OwnerTruthMemoryProjectionAccessDenied):
        return HTTPException(status_code=403, detail={"code": "ownerTruthAnswerFeedbackDenied"})
    if isinstance(error, OwnerTruthAnswerFeedbackNotFound):
        return HTTPException(status_code=404, detail={"code": "ownerTruthAnswerFeedbackNotFound"})
    if isinstance(error, OwnerTruthAnswerFeedbackConflict):
        return HTTPException(status_code=409, detail={"code": "ownerTruthAnswerFeedbackConflict"})
    return HTTPException(status_code=400, detail={"code": "ownerTruthAnswerFeedbackInvalid"})


def _owner_truth_answer_citation_read_http_error(
    error: OwnerTruthMemoryProjectionError,
) -> HTTPException:
    if isinstance(error, OwnerTruthMemoryProjectionAccessDenied):
        return HTTPException(status_code=403, detail={"code": "ownerTruthAnswerCitationDenied"})
    if isinstance(error, OwnerTruthAnswerCitationReadNotFound):
        return HTTPException(status_code=404, detail={"code": "ownerTruthAnswerCitationNotFound"})
    if isinstance(error, OwnerTruthAnswerCitationReadUnavailable):
        return HTTPException(status_code=409, detail={"code": "ownerTruthAnswerCitationUnavailable"})
    return HTTPException(status_code=400, detail={"code": "ownerTruthAnswerCitationInvalid"})


def _owner_truth_knowledge_dimension_confirmation_http_error(
    error: OwnerTruthKnowledgeDimensionConfirmationError,
) -> HTTPException:
    if isinstance(error, OwnerTruthKnowledgeDimensionConfirmationAccessDenied):
        return HTTPException(
            status_code=403,
            detail={"code": "ownerTruthKnowledgeDimensionConfirmationDenied"},
        )
    if isinstance(error, OwnerTruthKnowledgeDimensionConfirmationStaleMemory):
        return HTTPException(
            status_code=409,
            detail={"code": "ownerTruthKnowledgeDimensionConfirmationStaleMemory"},
        )
    if isinstance(error, OwnerTruthKnowledgeDimensionConfirmationConflict):
        return HTTPException(
            status_code=409,
            detail={"code": "ownerTruthKnowledgeDimensionConfirmationConflict"},
        )
    return HTTPException(
        status_code=400,
        detail={"code": "ownerTruthKnowledgeDimensionConfirmationInvalid"},
    )


def _owner_truth_knowledge_recommendation_read_http_error(
    error: OwnerTruthContractError,
) -> HTTPException:
    if isinstance(error, OwnerTruthMemoryProjectionAccessDenied):
        return HTTPException(
            status_code=403,
            detail={"code": "ownerTruthKnowledgeRecommendationReadDenied"},
        )
    if isinstance(error, OwnerTruthKnowledgeRecommendationReadError):
        return HTTPException(
            status_code=400,
            detail={"code": "ownerTruthKnowledgeRecommendationReadInvalid"},
        )
    return HTTPException(
        status_code=400,
        detail={"code": "ownerTruthKnowledgeRecommendationReadInvalid"},
    )


def _owner_truth_thread_summary_read_http_error(
    error: OwnerTruthContractError,
) -> HTTPException:
    if isinstance(error, OwnerTruthMemoryProjectionAccessDenied):
        return HTTPException(
            status_code=403,
            detail={"code": "ownerTruthThreadSummaryReadDenied"},
        )
    if isinstance(error, OwnerTruthThreadSummaryError):
        return HTTPException(
            status_code=400,
            detail={"code": "ownerTruthThreadSummaryReadInvalid"},
        )
    return HTTPException(
        status_code=400,
        detail={"code": "ownerTruthThreadSummaryReadInvalid"},
    )


def _owner_truth_thread_summary_projection_http_error(
    error: OwnerTruthContractError,
) -> HTTPException:
    if isinstance(
        error,
        (
            OwnerTruthThreadSummaryProjectionAccessDenied,
            OwnerTruthMemoryProjectionAccessDenied,
        ),
    ):
        return HTTPException(
            status_code=403,
            detail={"code": "ownerTruthThreadSummaryProjectionDenied"},
        )
    return HTTPException(
        status_code=400,
        detail={"code": "ownerTruthThreadSummaryProjectionInvalid"},
    )


def _owner_truth_interview_session_outcome_read_http_error(
    error: OwnerTruthContractError,
) -> HTTPException:
    if isinstance(error, OwnerTruthInterviewSessionOutcomeReadAccessDenied):
        return HTTPException(
            status_code=403,
            detail={"code": "ownerTruthInterviewSessionOutcomeReadDenied"},
        )
    if isinstance(error, OwnerTruthInterviewSessionOutcomeReadError):
        return HTTPException(
            status_code=400,
            detail={"code": "ownerTruthInterviewSessionOutcomeReadInvalid"},
        )
    return HTTPException(
        status_code=400,
        detail={"code": "ownerTruthInterviewSessionOutcomeReadInvalid"},
    )


def _owner_truth_life_map_read_http_error(error: OwnerTruthContractError) -> HTTPException:
    if isinstance(error, OwnerTruthLifeMapReadAccessDenied):
        return HTTPException(
            status_code=403,
            detail={"code": "ownerTruthLifeMapReadDenied"},
        )
    return HTTPException(
        status_code=400,
        detail={"code": "ownerTruthLifeMapReadInvalid"},
    )


def _owner_truth_memory_search_read_http_error(error: OwnerTruthContractError) -> HTTPException:
    if isinstance(error, OwnerTruthMemorySearchReadAccessDenied):
        return HTTPException(
            status_code=403,
            detail={"code": "ownerTruthMemorySearchReadDenied"},
        )
    return HTTPException(
        status_code=400,
        detail={"code": "ownerTruthMemorySearchReadInvalid"},
    )


def _owner_truth_memory_search_projection_http_error(
    error: OwnerTruthContractError,
) -> HTTPException:
    if isinstance(error, OwnerTruthMemorySearchProjectionAccessDenied):
        return HTTPException(
            status_code=403,
            detail={"code": "ownerTruthMemorySearchProjectionDenied"},
        )
    return HTTPException(
        status_code=400,
        detail={"code": "ownerTruthMemorySearchProjectionInvalid"},
    )


def _owner_truth_knowledge_recommendation_plan_http_error(
    error: OwnerTruthContractError,
) -> HTTPException:
    if isinstance(error, OwnerTruthMemoryProjectionAccessDenied):
        return HTTPException(
            status_code=403,
            detail={"code": "ownerTruthKnowledgeRecommendationPlanDenied"},
        )
    return HTTPException(
        status_code=400,
        detail={"code": "ownerTruthKnowledgeRecommendationPlanInvalid"},
    )


def _owner_truth_guided_recommendation_presentation_http_error(
    error: OwnerTruthContractError,
) -> HTTPException:
    if isinstance(error, OwnerTruthMemoryProjectionAccessDenied):
        return HTTPException(
            status_code=403,
            detail={"code": "ownerTruthGuidedRecommendationDenied"},
        )
    return HTTPException(
        status_code=400,
        detail={"code": "ownerTruthGuidedRecommendationInvalid"},
    )


def _owner_truth_guided_recommendation_feedback_http_error(
    error: OwnerTruthKnowledgeRecommendationFeedbackError,
) -> HTTPException:
    if isinstance(error, OwnerTruthKnowledgeRecommendationFeedbackAccessDenied):
        return HTTPException(
            status_code=403,
            detail={"code": "ownerTruthGuidedRecommendationFeedbackDenied"},
        )
    if isinstance(error, OwnerTruthKnowledgeRecommendationFeedbackStale):
        return HTTPException(
            status_code=409,
            detail={"code": "ownerTruthGuidedRecommendationFeedbackStale"},
        )
    if isinstance(error, OwnerTruthKnowledgeRecommendationFeedbackConflict):
        return HTTPException(
            status_code=409,
            detail={"code": "ownerTruthGuidedRecommendationFeedbackConflict"},
        )
    return HTTPException(
        status_code=400,
        detail={"code": "ownerTruthGuidedRecommendationFeedbackInvalid"},
    )


def _owner_truth_guided_recommendation_activation_http_error(
    error: OwnerTruthKnowledgeRecommendationActivationError,
) -> HTTPException:
    if isinstance(error, OwnerTruthKnowledgeRecommendationActivationAccessDenied):
        return HTTPException(
            status_code=403,
            detail={"code": "ownerTruthGuidedRecommendationActivationDenied"},
        )
    if isinstance(error, OwnerTruthKnowledgeRecommendationActivationStale):
        return HTTPException(
            status_code=409,
            detail={"code": "ownerTruthGuidedRecommendationActivationStale"},
        )
    if isinstance(error, OwnerTruthKnowledgeRecommendationActivationUnavailable):
        return HTTPException(
            status_code=409,
            detail={"code": "ownerTruthGuidedRecommendationActivationUnavailable"},
        )
    if isinstance(error, OwnerTruthKnowledgeRecommendationActivationConflict):
        return HTTPException(
            status_code=409,
            detail={"code": "ownerTruthGuidedRecommendationActivationConflict"},
        )
    return HTTPException(
        status_code=400,
        detail={"code": "ownerTruthGuidedRecommendationActivationInvalid"},
    )


def _owner_truth_knowledge_recommendation_activation_http_error(
    error: OwnerTruthKnowledgeRecommendationActivationError,
) -> HTTPException:
    if isinstance(error, OwnerTruthKnowledgeRecommendationActivationAccessDenied):
        return HTTPException(
            status_code=403,
            detail={"code": "ownerTruthKnowledgeRecommendationActivationDenied"},
        )
    if isinstance(error, OwnerTruthKnowledgeRecommendationActivationStale):
        return HTTPException(
            status_code=409,
            detail={"code": "ownerTruthKnowledgeRecommendationActivationStale"},
        )
    if isinstance(error, OwnerTruthKnowledgeRecommendationActivationConflict):
        return HTTPException(
            status_code=409,
            detail={"code": "ownerTruthKnowledgeRecommendationActivationConflict"},
        )
    return HTTPException(
        status_code=400,
        detail={"code": "ownerTruthKnowledgeRecommendationActivationInvalid"},
    )


def _owner_truth_knowledge_recommendation_feedback_http_error(
    error: OwnerTruthKnowledgeRecommendationFeedbackError,
) -> HTTPException:
    if isinstance(error, OwnerTruthKnowledgeRecommendationFeedbackAccessDenied):
        return HTTPException(
            status_code=403,
            detail={"code": "ownerTruthKnowledgeRecommendationFeedbackDenied"},
        )
    if isinstance(error, OwnerTruthKnowledgeRecommendationFeedbackStale):
        return HTTPException(
            status_code=409,
            detail={"code": "ownerTruthKnowledgeRecommendationFeedbackStale"},
        )
    if isinstance(error, OwnerTruthKnowledgeRecommendationFeedbackConflict):
        return HTTPException(
            status_code=409,
            detail={"code": "ownerTruthKnowledgeRecommendationFeedbackConflict"},
        )
    return HTTPException(
        status_code=400,
        detail={"code": "ownerTruthKnowledgeRecommendationFeedbackInvalid"},
    )


def _owner_truth_saved_continuation_cue_http_error(
    error: OwnerTruthSavedContinuationCueError,
) -> HTTPException:
    if isinstance(error, OwnerTruthSavedContinuationCueAccessDenied):
        return HTTPException(
            status_code=403,
            detail={"code": "ownerTruthSavedContinuationCueDenied"},
        )
    if isinstance(error, OwnerTruthSavedContinuationCueStale):
        return HTTPException(
            status_code=409,
            detail={"code": "ownerTruthSavedContinuationCueStale"},
        )
    if isinstance(error, OwnerTruthSavedContinuationCueConflict):
        return HTTPException(
            status_code=409,
            detail={"code": "ownerTruthSavedContinuationCueConflict"},
        )
    return HTTPException(
        status_code=400,
        detail={"code": "ownerTruthSavedContinuationCueInvalid"},
    )


def _owner_truth_thread_preference_http_error(
    error: OwnerTruthThreadPreferenceError,
) -> HTTPException:
    if isinstance(error, OwnerTruthThreadPreferenceAccessDenied):
        return HTTPException(status_code=403, detail={"code": "ownerTruthThreadPreferenceDenied"})
    if isinstance(error, OwnerTruthThreadPreferenceUnavailable):
        return HTTPException(status_code=404, detail={"code": "ownerTruthThreadPreferenceUnavailable"})
    if isinstance(error, OwnerTruthThreadPreferenceCooldownActive):
        return HTTPException(status_code=409, detail={"code": "ownerTruthThreadCooldownActive"})
    if isinstance(error, OwnerTruthThreadPreferenceConflict):
        return HTTPException(status_code=409, detail={"code": "ownerTruthThreadPreferenceConflict"})
    return HTTPException(status_code=400, detail={"code": "ownerTruthThreadPreferenceInvalid"})


def _owner_truth_correction_request_http_error(
    error: OwnerTruthCorrectionRequestError,
) -> HTTPException:
    if isinstance(error, OwnerTruthCorrectionRequestAccessDenied):
        return HTTPException(status_code=403, detail={"code": "ownerTruthCorrectionRequestDenied"})
    if isinstance(error, OwnerTruthCorrectionRequestStaleCitation):
        return HTTPException(status_code=409, detail={"code": "ownerTruthCorrectionRequestStaleCitation"})
    if isinstance(error, OwnerTruthCorrectionRequestConflict):
        return HTTPException(status_code=409, detail={"code": "ownerTruthCorrectionRequestConflict"})
    if isinstance(error, OwnerTruthCorrectionResolutionStale):
        return HTTPException(status_code=409, detail={"code": "ownerTruthCorrectionResolutionStale"})
    if isinstance(error, OwnerTruthCorrectionResolutionConflict):
        return HTTPException(status_code=409, detail={"code": "ownerTruthCorrectionResolutionConflict"})
    return HTTPException(status_code=400, detail={"code": "ownerTruthCorrectionRequestInvalid"})


def _owner_truth_legacy_migration_http_error(
    error: OwnerTruthLegacyMigrationError,
) -> HTTPException:
    if isinstance(error, OwnerTruthLegacyMigrationAccessDenied):
        return HTTPException(status_code=403, detail={"code": "ownerTruthLegacyMigrationDenied"})
    if isinstance(error, OwnerTruthLegacyMigrationConflict):
        return HTTPException(status_code=409, detail={"code": "ownerTruthLegacyMigrationConflict"})
    if isinstance(error, OwnerTruthLegacyMigrationUnavailable):
        return HTTPException(status_code=404, detail={"code": "ownerTruthLegacyMigrationUnavailable"})
    return HTTPException(status_code=400, detail={"code": "ownerTruthLegacyMigrationInvalid"})


def _owner_truth_candidate_expected_version(payload: Dict[str, Any]) -> int:
    try:
        return int(payload.get("expectedCandidateVersion") or 0)
    except (TypeError, ValueError) as error:
        raise OwnerTruthCandidateReviewError(
            "expectedCandidateVersion must be a positive integer"
        ) from error


def _owner_truth_candidate_expected_memory_revision(payload: Dict[str, Any]) -> Optional[int]:
    """Decode an optional non-negative formal-memory revision for CAS writes."""

    value = payload.get("expectedMemoryRevision")
    if value is None:
        return None
    if isinstance(value, bool):
        raise OwnerTruthCandidateReviewError(
            "expectedMemoryRevision must be a non-negative integer when provided"
        )
    try:
        revision = int(value)
    except (TypeError, ValueError) as error:
        raise OwnerTruthCandidateReviewError(
            "expectedMemoryRevision must be a non-negative integer when provided"
        ) from error
    if revision < 0:
        raise OwnerTruthCandidateReviewError(
            "expectedMemoryRevision must be a non-negative integer when provided"
        )
    return revision


def _owner_truth_candidate_changeset_preview_payload(
    payload: Dict[str, Any],
) -> tuple[Optional[Mapping[str, Any]], Optional[str]]:
    """Decode a correction preview without admitting unrelated client fields."""

    allowed = {"correctedValue", "correctedValueSchemaVersion"}
    unexpected = set(payload) - allowed
    if unexpected:
        raise OwnerTruthCandidateReviewError(
            "Candidate ChangeSet preview payload contains unsupported fields"
        )
    corrected_value = payload.get("correctedValue")
    corrected_schema = payload.get("correctedValueSchemaVersion")
    if corrected_value is None and corrected_schema is None:
        return None, None
    if not isinstance(corrected_value, Mapping):
        raise OwnerTruthCandidateReviewError(
            "correctedValue must be an object when previewing a correction"
        )
    schema_version = str(corrected_schema or "").strip()
    if not schema_version:
        raise OwnerTruthCandidateReviewError(
            "correctedValueSchemaVersion is required with correctedValue"
        )
    return corrected_value, schema_version


def _owner_truth_memory_changeset_group_command(
    payload: Dict[str, Any],
    *,
    confirmation: bool,
) -> OwnerTruthMemoryChangeSetGroupCommand:
    """Decode an explicit dependency group without trusting client state.

    A group preview and a terminal confirmation carry the same candidate
    selections plus an explicit graph.  The only client-provided mutation is a
    correction value; all current facts, proposal contents and activation
    plans are rebuilt server-side under the owner UoW.
    """

    allowed = {"commandId", "selections", "dependencies"}
    if confirmation:
        allowed.update(
            {
                "expectedMemoryRevision",
                "expectedGroupProposalId",
                "expectedGroupProposalHash",
            }
        )
    unexpected = set(payload) - allowed
    if unexpected:
        raise OwnerTruthCandidateReviewError(
            "ChangeSet group payload contains unsupported fields"
        )
    raw_selections = payload.get("selections")
    if not isinstance(raw_selections, list):
        raise OwnerTruthCandidateReviewError(
            "ChangeSet group selections must be an array"
        )
    selections: list[OwnerTruthMemoryChangeSetGroupSelection] = []
    for raw_selection in raw_selections:
        if not isinstance(raw_selection, Mapping):
            raise OwnerTruthCandidateReviewError(
                "each ChangeSet group selection must be an object"
            )
        corrected_value = raw_selection.get("correctedValue")
        corrected_schema = raw_selection.get("correctedValueSchemaVersion")
        selections.append(
            OwnerTruthMemoryChangeSetGroupSelection(
                candidate_id=str(raw_selection.get("candidateId") or ""),
                expected_candidate_version=_owner_truth_candidate_expected_version(
                    dict(raw_selection)
                ),
                action=str(raw_selection.get("action") or ""),
                corrected_value=(
                    dict(corrected_value)
                    if isinstance(corrected_value, Mapping)
                    else corrected_value
                ),
                corrected_value_schema_version=(
                    str(corrected_schema).strip()
                    if corrected_schema is not None
                    else None
                ),
                reason_code=str(raw_selection.get("reasonCode") or "ownerReviewed"),
            )
        )
    raw_dependencies = payload.get("dependencies")
    if not isinstance(raw_dependencies, list):
        raise OwnerTruthCandidateReviewError(
            "ChangeSet group dependencies must be an array"
        )
    dependencies: list[OwnerTruthMemoryChangeSetGroupDependency] = []
    for raw_dependency in raw_dependencies:
        if not isinstance(raw_dependency, Mapping):
            raise OwnerTruthCandidateReviewError(
                "each ChangeSet group dependency must be an object"
            )
        dependencies.append(
            OwnerTruthMemoryChangeSetGroupDependency(
                before_candidate_id=str(raw_dependency.get("beforeCandidateId") or ""),
                after_candidate_id=str(raw_dependency.get("afterCandidateId") or ""),
            )
        )
    return OwnerTruthMemoryChangeSetGroupCommand(
        command_id=str(payload.get("commandId") or ""),
        selections=tuple(selections),
        dependencies=tuple(dependencies),
        expected_memory_revision=(
            _owner_truth_candidate_expected_memory_revision(payload)
            if confirmation
            else None
        ),
        expected_group_proposal_id=(
            str(payload.get("expectedGroupProposalId") or "").strip() or None
            if confirmation
            else None
        ),
        expected_group_proposal_hash=(
            str(payload.get("expectedGroupProposalHash") or "").strip() or None
            if confirmation
            else None
        ),
    )


def _owner_truth_interview_candidate_batch_selections(
    payload: Dict[str, Any],
) -> tuple[OwnerTruthInterviewCandidateBatchSelection, ...]:
    raw_selections = payload.get("selections")
    if not isinstance(raw_selections, list):
        raise OwnerTruthInterviewCandidateBatchDecisionError(
            "selections must be a non-empty array"
        )
    selections: list[OwnerTruthInterviewCandidateBatchSelection] = []
    for raw_selection in raw_selections:
        if not isinstance(raw_selection, dict):
            raise OwnerTruthInterviewCandidateBatchDecisionError(
                "each selection must be an object"
            )
        try:
            expected_version = int(raw_selection.get("expectedCandidateVersion") or 0)
        except (TypeError, ValueError) as error:
            raise OwnerTruthInterviewCandidateBatchDecisionError(
                "expectedCandidateVersion must be a positive integer"
            ) from error
        selections.append(
            OwnerTruthInterviewCandidateBatchSelection(
                candidate_id=str(raw_selection.get("candidateId") or ""),
                expected_candidate_version=expected_version,
            )
        )
    return tuple(selections)


def _owner_truth_interview_candidate_confirmation_activation_command(
    *,
    payload: Dict[str, Any],
    review_batch_id: str,
    candidate_id: str,
) -> OwnerTruthInterviewCandidateMemoryActivationCommand:
    """Decode only the explicit activation id; Candidate value stays server-side."""

    if set(payload) != {"commandId"} or not isinstance(payload.get("commandId"), str):
        raise OwnerTruthCandidateReviewError(
            "formal interview MemoryVersion activation requires only commandId"
        )
    return OwnerTruthInterviewCandidateMemoryActivationCommand(
        command_id=payload["commandId"],
        review_batch_id=review_batch_id,
        candidate_id=candidate_id,
    )


def _owner_truth_candidate_inbox_item_response(item: Any) -> Dict[str, Any]:
    response = {
        "candidateId": item.candidate_id,
        "sourceId": item.source_id,
        "memoryKind": item.memory_kind,
        "perspectiveType": item.perspective_type,
        "epistemicStatus": item.epistemic_status,
        "sensitivity": item.sensitivity,
        "contentSchemaVersion": item.content_schema_version,
        "content": dict(item.content),
        "contentHash": item.content_hash,
        "sourceRefs": [dict(source_ref) for source_ref in item.source_refs],
        "reviewMode": item.review_mode,
        "candidateVersion": item.candidate_row_version,
        "createdAt": item.created_at,
    }
    proposed_change_set = getattr(item, "proposed_change_set", None)
    if getattr(item, "evidence_review", None):
        response.update(item.evidence_review)
    if isinstance(proposed_change_set, Mapping):
        response["proposedChangeSet"] = dict(proposed_change_set)
    return response


def _owner_truth_candidate_review_history_item_response(item: Any) -> Dict[str, Any]:
    return {
        "candidate": _owner_truth_candidate_inbox_item_response(item.candidate),
        "decision": item.decision.value,
        "decidedAt": item.decided_at,
        "memoryActivation": {
            "status": item.memory_activation_status,
            "memoryId": item.memory_id,
            "memoryVersionId": item.memory_version_id,
            "memoryVersion": item.memory_version,
        },
    }


def _owner_truth_memory_version_history_response(history: Any) -> Dict[str, Any]:
    return {
        "schemaVersion": "owner-truth-memory-version-history-v1",
        "memoryKind": history.memory_kind,
        "perspectiveType": history.perspective_type,
        "epistemicStatus": history.epistemic_status,
        "sensitivity": history.sensitivity,
        "memoryStatus": history.memory_status,
        "versions": [
            {
                "versionNumber": item.version_number,
                "status": item.status,
                "decision": item.decision.value,
                "contentSchemaVersion": item.content_schema_version,
                "content": dict(item.content),
                "sourceCount": item.source_count,
                "createdAt": item.created_at,
            }
            for item in history.versions
        ],
    }


def _owner_truth_candidate_decision_response(result: Any) -> Dict[str, Any]:
    review = result.review
    activation = result.memory_activation
    return {
        "schemaVersion": "owner-truth-candidate-decision-memory-v1",
        "status": review.outcome,
        "receipt": {
            "receiptId": review.receipt_id,
            "candidateId": review.candidate_id,
            "decision": review.decision.value,
            "candidateVersion": review.candidate_row_version,
            "candidateBeforeHash": review.candidate_before_hash,
            "candidateAfterHash": review.candidate_after_hash,
            "correctedValueId": review.corrected_value_id,
        },
        "memoryActivation": {
            "status": activation.outcome,
            **({"changeSetOperation": activation.change_set_operation} if activation.change_set_operation else {}),
            "memoryId": activation.memory_id,
            "memoryVersionId": activation.memory_version_id,
            "memoryVersion": activation.memory_version,
            "authorityEpoch": activation.authority_epoch,
            "contentHash": activation.content_hash,
        },
        "memoryRevision": result.memory_revision,
    }


def _owner_truth_candidate_decision_lookup_response(result: Any) -> Dict[str, Any]:
    response: Dict[str, Any] = {
        "schemaVersion": "owner-truth-candidate-decision-lookup-v1",
        "result": result.result,
    }
    if result.result != "found" or result.decision_result is None:
        return response
    response.update(
        {
            "expectedCandidateVersion": result.expected_candidate_version,
            "candidateBeforeHash": result.candidate_before_hash,
            "expectedChangeSetId": result.expected_change_set_id,
            "expectedProposalHash": result.expected_proposal_hash,
            "decisionResult": _owner_truth_candidate_decision_response(
                result.decision_result
            ),
        }
    )
    return response


def _owner_truth_interview_candidate_review_item_response(item: Any) -> Dict[str, Any]:
    """Reuse the existing Owner Candidate preview without changing its authority."""

    response = _owner_truth_candidate_inbox_item_response(item.candidate)
    response.update(
        {
            "extractionId": item.review_item.extraction_id,
            "reviewPath": item.review_item.review_path.value,
        }
    )
    return response


def _owner_truth_interview_candidate_review_read_response(
    *,
    vault_id: str,
    result: Any,
) -> Dict[str, Any]:
    return {
        "schemaVersion": "owner-truth-interview-candidate-review-read-v1",
        "vaultId": vault_id,
        "review": result.composition.public_summary(),
        "batchCandidates": [
            _owner_truth_interview_candidate_review_item_response(item)
            for item in result.batch_candidates
        ],
        "singleCandidates": [
            _owner_truth_interview_candidate_review_item_response(item)
            for item in result.single_candidates
        ],
    }


def _owner_truth_interview_candidate_confirmation_read_response(
    *,
    vault_id: str,
    result: Any,
) -> Dict[str, Any]:
    """Return the same owner-scoped review material under product policy.

    The confirmation content is intentionally available only behind the
    dedicated release-policy feature. Natural-input presentation never calls
    this response builder and remains content-free.
    """

    return {
        "schemaVersion": "owner-truth-interview-candidate-confirmation-read-v1",
        "vaultId": vault_id,
        "confirmation": result.composition.public_summary(),
        "batchCandidates": [
            _owner_truth_interview_candidate_review_item_response(item)
            for item in result.batch_candidates
        ],
        "singleCandidates": [
            _owner_truth_interview_candidate_review_item_response(item)
            for item in result.single_candidates
        ],
    }


def _owner_truth_interview_candidate_confirmation_inbox_response(
    *,
    vault_id: str,
    inbox: Any,
) -> Dict[str, Any]:
    """Return discovery metadata only; Candidate text stays per-batch."""

    return {
        "schemaVersion": "owner-truth-interview-candidate-confirmation-inbox-v1",
        "vaultId": vault_id,
        "confirmations": [item.public_summary() for item in inbox.items],
    }


def _owner_truth_interview_pending_review_batch_inbox_response(
    *,
    vault_id: str,
    inbox: Any,
) -> Dict[str, Any]:
    """Return same-owner batch handles only; text and Candidates stay private."""

    return {
        "schemaVersion": OWNER_TRUTH_INTERVIEW_PENDING_REVIEW_BATCH_INBOX_SCHEMA_VERSION,
        "vaultId": vault_id,
        "reviewBatches": [item.public_summary() for item in inbox.items],
    }


def _owner_truth_interview_candidate_memory_activation_inbox_response(
    *,
    vault_id: str,
    inbox: Any,
) -> Dict[str, Any]:
    """Return activation retry handles only, never Candidate or receipt values."""

    return {
        "schemaVersion": (
            "owner-truth-interview-candidate-memory-activation-inbox-v1"
        ),
        "vaultId": vault_id,
        "items": [
            {
                "reviewBatchId": item.review_batch_id,
                "candidateId": item.candidate_id,
            }
            for item in inbox.items
        ],
    }


def _owner_truth_interview_candidate_memory_projection_recovery_inbox_response(
    *,
    vault_id: str,
    inbox: Any,
) -> Dict[str, Any]:
    """Return status-only handles for formal MemoryVersions rebuilding Projection."""

    return {
        "schemaVersion": (
            "owner-truth-interview-memory-projection-recovery-inbox-v1"
        ),
        "vaultId": vault_id,
        "items": [
            {
                "reviewBatchId": item.review_batch_id,
                "candidateId": item.candidate_id,
                "state": item.state,
            }
            for item in inbox.items
        ],
    }


def _owner_truth_interview_session_state_read_response(
    *,
    vault_id: str,
    snapshot: Any,
) -> Dict[str, Any]:
    """Return only session lifecycle metadata needed by hidden QA diagnostics."""

    return {
        "schemaVersion": "owner-truth-interview-session-state-read-v1",
        "vaultId": vault_id,
        "session": {
            "state": snapshot.state.value,
            "boundary": snapshot.boundary.value,
            "rowVersion": snapshot.row_version,
            "threadVersion": snapshot.thread_version,
            "ownerTurnCount": snapshot.turn_count,
            "deepeningTurnCount": snapshot.deepening_turn_count,
            "candidateBatchTurnCount": snapshot.candidate_batch_turn_count,
            "fatigue": snapshot.fatigue.value,
            "hasPendingReviewBatch": snapshot.pending_review_batch_id is not None,
            "authorityEpoch": snapshot.authority_epoch,
        },
    }


def _owner_truth_interview_session_presentation_response(
    *,
    vault_id: str,
    snapshot: Any,
) -> Dict[str, Any]:
    """Project one private session into product-safe, value-minimized guidance.

    The product surface must not receive transcript text, candidate content,
    review identifiers, pacing counters, fatigue or internal authority values.
    It only needs enough state to explain whether the owner can continue now or
    has a confirmation boundary ahead.  iOS owns the natural-language copy.
    """

    if snapshot.pending_review_batch_id is not None:
        state = "reviewPending"
        can_continue = False
        can_continue_later = True
    elif snapshot.state.value == "active" and snapshot.boundary.value == "open":
        state = "readyForNarrative" if snapshot.turn_count == 0 else "narrativeRecorded"
        can_continue = True
        can_continue_later = True
    elif snapshot.state.value == "ended":
        state = "ended"
        can_continue = False
        can_continue_later = True
    else:
        state = "paused"
        can_continue = False
        can_continue_later = snapshot.boundary.value != "doNotAsk"

    return {
        "schemaVersion": "owner-truth-interview-session-presentation-v1",
        "vaultId": vault_id,
        "presentation": {
            "state": state,
            "canContinue": can_continue,
            "canContinueLater": can_continue_later,
        },
    }


def _owner_truth_interview_current_session_response(
    *,
    vault_id: str,
    snapshot: Optional[Any],
) -> Dict[str, Any]:
    """Return only the stable handle required to resume active natural input.

    This is deliberately not a transcript, history, Candidate, review, or
    pacing read.  The IDs and optimistic versions are operational handles for
    the same authenticated Owner to continue the one active interview.
    """

    current_session: Optional[Dict[str, Any]]
    if snapshot is None:
        current_session = None
    else:
        current_session = {
            "status": "resumed",
            "threadId": snapshot.thread_id,
            "sessionId": snapshot.session_id,
            "threadVersion": snapshot.thread_version,
            "sessionVersion": snapshot.row_version,
            "state": snapshot.state.value,
            "boundary": snapshot.boundary.value,
            "entryMode": snapshot.entry_mode,
        }
        if snapshot.product_session_id is not None:
            current_session["productSessionId"] = snapshot.product_session_id
        if snapshot.continuous_client_sequence > 0:
            current_session["continuousClientSequence"] = snapshot.continuous_client_sequence
    return {
        "schemaVersion": "owner-truth-interview-current-session-v1",
        "vaultId": vault_id,
        "currentSession": current_session,
    }


def _owner_truth_interview_session_command_response(
    *,
    vault_id: str,
    result: Any,
) -> Dict[str, Any]:
    """Return a write receipt without echoing a private conversation message."""

    receipt = result.public_receipt()
    minimized_receipt = {
        key: receipt[key]
        for key in (
            "status",
            "threadId",
            "sessionId",
            "threadVersion",
            "sessionVersion",
            "state",
            "boundary",
            "messageId",
            "messageSequence",
            "clientSequenceNumber",
            "continuousClientSequence",
            "deliveryState",
            "authorityEpoch",
        )
        if key in receipt
    }
    return {
        "schemaVersion": "owner-truth-interview-session-command-v1",
        "vaultId": vault_id,
        "receipt": minimized_receipt,
    }


def _owner_truth_live_delivery_status_response(
    *,
    vault_id: str,
    snapshot: Any,
    recovery: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    return {
        "schemaVersion": "owner-truth-live-delivery-status-v1",
        **({"recovery": recovery} if recovery is not None else {}),
        "vaultId": vault_id,
        "productSessionId": snapshot.product_session_id,
        "session": {
            "threadId": snapshot.thread_id,
            "sessionId": snapshot.session_id,
            "state": snapshot.state.value,
            "boundary": snapshot.boundary.value,
            "threadVersion": snapshot.thread_version,
            "sessionVersion": snapshot.session_version,
            "authorityEpoch": snapshot.authority_epoch,
            "continuousClientSequence": snapshot.continuous_client_sequence,
            "closeRequestedClientSequence": snapshot.close_requested_client_sequence,
        },
        "observedAt": snapshot.observed_at.isoformat(),
        "window": {
            "fromClientSequence": snapshot.from_client_sequence,
            "limit": snapshot.limit,
            "missingClientSequences": list(snapshot.missing_client_sequences),
            "nextFromClientSequence": snapshot.next_from_client_sequence,
        },
        "deliveries": [
            {
                "messageId": item.message_id,
                "commandIdHash": item.command_id_hash,
                "clientSequenceNumber": item.client_sequence_number,
                "author": item.author.value,
                "kind": item.kind.value,
                "capturedAt": (
                    item.captured_at.isoformat()
                    if hasattr(item.captured_at, "isoformat")
                    else str(item.captured_at)
                ),
                "contentHash": item.content_hash,
            }
            for item in snapshot.deliveries
        ],
        "operations": [
            {
                "operation": item.operation,
                "commandIdHash": item.command_id_hash,
                "receiptId": item.receipt_id,
                "threadId": item.thread_id,
                "sessionId": item.session_id,
                "resultState": item.result_state.value,
            }
            for item in snapshot.operations
        ],
    }


def _owner_truth_interview_review_batch_acknowledgement_response(
    *,
    vault_id: str,
    result: Any,
) -> Dict[str, Any]:
    """Return a value-minimized acknowledgement receipt for Owner QA.

    This response intentionally contains no transcript, Source, Candidate,
    MemoryVersion, Provider, or effect identifiers. Acknowledging the review
    boundary is not evidence that any memory artefact was admitted.
    """

    review_batch = result.review_batch
    return {
        "schemaVersion": "owner-truth-interview-review-batch-acknowledgement-response-v1",
        "vaultId": vault_id,
        "status": result.outcome,
        "session": {
            "threadId": result.thread_id,
            "sessionId": result.session_id,
            "sessionVersion": result.session_version,
        },
        "reviewBatch": {
            "reviewBatchId": review_batch.review_batch_id,
            "trigger": review_batch.trigger.value,
            "state": review_batch.state.value,
            "capturedCandidateBatchTurnCount": review_batch.captured_candidate_batch_turn_count,
            "rowVersion": review_batch.row_version,
        },
        "candidateProposal": {"status": "notStarted"},
        "memoryActivation": {"status": "notApplicable"},
    }


def _owner_truth_interview_candidate_proposal_admission_response(
    *,
    vault_id: str,
    result: Any,
) -> Dict[str, Any]:
    """Return evidence that a frozen batch entered only the Source/effect lane.

    The response deliberately omits transcript text, source metadata and IDs,
    effect IDs, Candidate data, Memory versions and provider data.  QA can
    verify the authority transition without turning this private seam into a
    read model or claiming that extraction/promotion has happened.
    """

    return {
        "schemaVersion": "owner-truth-interview-candidate-proposal-admission-response-v1",
        "vaultId": vault_id,
        "status": result.outcome,
        "reviewBatch": {"reviewBatchId": result.review_batch_id},
        "source": {
            "status": "admitted",
            "kind": "conversation",
            "version": result.source_version,
        },
        "candidateExtraction": {
            "status": "requested",
            "ownerMessageCount": result.owner_message_count,
        },
        "candidate": {"status": "notCreated"},
        "memoryActivation": {"status": "notApplicable"},
    }


def _owner_truth_interview_candidate_proposal_status_response(
    *,
    vault_id: str,
    status: Any,
) -> Dict[str, Any]:
    """Return value-free staging state; it is not an extraction result read."""

    return {
        "vaultId": vault_id,
        **status.public_summary(),
    }


def _owner_truth_review_batch_automation_after_qa_transition(
    *,
    request: Request,
    session_id: str,
    transition_command_id: str,
    context: OwnerTruthCommandContext,
) -> Optional[Dict[str, object]]:
    """Keep auto-batching outside ordinary released natural-input requests.

    The M0-A batch boundary is exercised only inside explicit Owner QA until
    the product release path has its own Gate. The result contains no
    interview content; callers use the returned current session version so a
    just-created ReviewBatch cannot leave the next optimistic write stale.
    """

    if (
        not OWNER_TRUTH_CANDIDATE_REVIEW_QA_ENABLED
        or str(request.headers.get("x-dreamjourney-qa-owner-truth") or "").strip() != "1"
    ):
        return None
    result = OwnerTruthInterviewReviewBatchAutomationService(
        store,
        enabled=True,
    ).ensure_after_transition(
        session_id=session_id,
        transition_command_id=transition_command_id,
        context=context,
    )
    summary = review_batch_automation_summary(result)
    # Preserve the existing private interview write response until a batch
    # actually exists. The not-due decision remains internal and value-free.
    return None if summary["state"] == "notDue" else summary


def _owner_truth_formal_review_batch_automation_in_active_unit_of_work(
    *,
    session_id: str,
    transition_command_id: str,
    context: OwnerTruthCommandContext,
) -> Optional[int]:
    """Create a due batch atomically for captured formal natural input.

    The older QA helper intentionally stays outside the ordinary request
    response so QA can inspect its value-minimized batch summary. Formal
    natural input has no such response surface: this default-off writer uses
    only an already-captured ``echoTextInput`` authorization and returns the
    current session version needed by the next optimistic command.
    """

    if (
        not OWNER_TRUTH_INTERVIEW_REVIEW_BATCH_AUTOMATION_ENABLED
        or context.authorization_capture is None
    ):
        return None
    result = OwnerTruthInterviewReviewBatchAutomationService(
        store,
        enabled=True,
    ).ensure_after_transition_in_active_unit_of_work(
        session_id=session_id,
        transition_command_id=transition_command_id,
        context=context,
    )
    return result.session_version


def _attach_owner_truth_review_batch_automation(
    *,
    response: Dict[str, Any],
    automation: Optional[Dict[str, object]],
) -> Dict[str, Any]:
    """Attach QA-only batch state while preserving a usable session version."""

    if automation is None:
        return response
    session_version = automation.get("sessionVersion")
    if type(session_version) is not int or session_version < 1:
        raise OwnerTruthConversationError("review batch automation session version is invalid")
    receipt = response.get("receipt")
    if not isinstance(receipt, dict):
        raise OwnerTruthConversationError("interview command receipt is invalid")
    receipt["sessionVersion"] = session_version
    response["reviewBatchAutomation"] = automation
    return response


def _attach_owner_truth_formal_review_batch_session_version(
    *,
    response: Dict[str, Any],
    session_version: Optional[int],
) -> Dict[str, Any]:
    """Keep formal optimistic writes current without exposing batch details."""

    if session_version is None:
        return response
    if type(session_version) is not int or session_version < 1:
        raise OwnerTruthConversationError("formal review batch session version is invalid")
    receipt = response.get("receipt")
    if not isinstance(receipt, dict):
        raise OwnerTruthConversationError("interview command receipt is invalid")
    receipt["sessionVersion"] = session_version
    return response


def _owner_truth_interview_safety_override_response(
    *,
    vault_id: str,
    decision: Any,
) -> JSONResponse:
    """Stop an unsafe narrative before it can enter the interview ledger.

    The caller gets the existing value-free safety contract, including its
    neutral response, but never receives a normal interview receipt.  Raw
    narrative text is deliberately absent from this response and does not
    reach the conversation writer.
    """

    return JSONResponse(
        status_code=409,
        content={
            "schemaVersion": "owner-truth-interview-safety-override-v1",
            "vaultId": vault_id,
            "status": "safetyOverride",
            "persisted": False,
            "retryable": False,
            "safetyDecision": decision.model_dump(mode="json"),
        },
        headers={"Cache-Control": "no-store"},
    )


def _owner_truth_do_not_ask_reactivation_preflight_response(
    *,
    vault_id: str,
    preflight: Any,
) -> JSONResponse:
    """Return an explicit restore confirmation requirement without writing text."""

    return JSONResponse(
        status_code=409,
        content={
            "schemaVersion": "owner-truth-interview-do-not-ask-reopen-response-v1",
            "vaultId": vault_id,
            "persisted": False,
            "retryable": False,
            "nextAction": "restoreDoNotAsk",
            "preflight": preflight.value_free_summary(),
        },
        headers={"Cache-Control": "no-store"},
    )


def _owner_truth_topic_shift_preflight_response(
    *,
    vault_id: str,
    preflight: Any,
) -> JSONResponse:
    """Return the existing explicit topic-switch next action without writing."""

    return JSONResponse(
        status_code=409,
        content={
            "schemaVersion": "owner-truth-interview-topic-switch-preflight-response-v1",
            "vaultId": vault_id,
            "persisted": False,
            "retryable": False,
            "nextAction": "pauseForTopicSwitch",
            "preflight": preflight.value_free_summary(),
        },
        headers={"Cache-Control": "no-store"},
    )


def _owner_truth_interview_candidate_review_receipt_response(review: Any) -> Dict[str, Any]:
    return {
        "receiptId": review.receipt_id,
        "candidateId": review.candidate_id,
        "decision": review.decision.value,
        "candidateVersion": review.candidate_row_version,
        "correctedValueId": review.corrected_value_id,
    }


def _owner_truth_interview_candidate_batch_decision_response(result: Any) -> Dict[str, Any]:
    return {
        "schemaVersion": "owner-truth-interview-candidate-batch-decision-response-v1",
        "status": result.outcome,
        "batchDecisionId": result.batch_decision_id,
        "reviewBatchId": result.review_batch_id,
        "acceptedCandidateCount": result.accepted_candidate_count,
        "receipts": [
            _owner_truth_interview_candidate_review_receipt_response(item)
            for item in result.candidate_results
        ],
        # This QA-only M0-A route deliberately stops at an immutable receipt.
        "memoryActivation": {
            "status": "notApplicable",
            "memoryVersionCreated": False,
        },
    }


def _owner_truth_interview_candidate_confirmation_batch_decision_response(
    result: Any,
) -> Dict[str, Any]:
    """Return a product receipt without exposing the QA review envelope."""

    return {
        "schemaVersion": (
            "owner-truth-interview-candidate-confirmation-batch-decision-response-v1"
        ),
        "status": result.outcome,
        "batchDecisionId": result.batch_decision_id,
        "reviewBatchId": result.review_batch_id,
        "acceptedCandidateCount": result.accepted_candidate_count,
        "acceptedCandidateIds": [
            review.candidate_id for review in result.candidate_results
        ],
        # M0-A confirmation records receipts only. Memory activation remains a
        # distinct authority transition and is intentionally not reachable here.
        "memoryActivation": {
            "status": "notApplicable",
            "memoryVersionCreated": False,
        },
    }


def _owner_truth_interview_candidate_confirmation_memory_activation_response(
    result: Any,
) -> Dict[str, Any]:
    """Return no candidate value, receipt ID, or internal projection target."""

    activation = result.memory_activation
    return {
        "schemaVersion": (
            "owner-truth-interview-candidate-confirmation-memory-activation-response-v1"
        ),
        "status": result.outcome,
        "reviewBatchId": result.review_batch_id,
        "candidateId": result.candidate_id,
        "memoryActivation": {
            "status": activation.outcome,
            "memoryVersionCreated": (
                activation.memory_version_id is not None
                and activation.outcome != "deduplicated"
            ),
        },
        "projectionRebuildRequested": result.projection_effect is not None,
    }


def _owner_truth_interview_candidate_confirmation_single_review_response(
    result: Any,
) -> Dict[str, Any]:
    """Return a formal single-decision summary without QA receipt identifiers."""

    return {
        "schemaVersion": (
            "owner-truth-interview-candidate-confirmation-single-decision-response-v1"
        ),
        "status": result.outcome,
        "batchDecisionId": result.batch_decision_id,
        "reviewBatchId": result.review_batch_id,
        "candidateId": result.review.candidate_id,
        "decision": result.review.decision.value,
        # Formal confirmation remains receipt-only. The separately authorized
        # memory-activation route owns the Authority transition.
        "memoryActivation": {
            "status": "notApplicable",
            "memoryVersionCreated": False,
        },
    }


def _owner_truth_interview_candidate_single_review_response(result: Any) -> Dict[str, Any]:
    return {
        "schemaVersion": "owner-truth-interview-candidate-single-review-response-v1",
        "status": result.outcome,
        "batchDecisionId": result.batch_decision_id,
        "reviewBatchId": result.review_batch_id,
        "receipt": _owner_truth_interview_candidate_review_receipt_response(result.review),
        # This QA-only M0-A route deliberately stops at an immutable receipt.
        "memoryActivation": {
            "status": "notApplicable",
            "memoryVersionCreated": False,
        },
    }
ROUTE_AUTHENTICATION_POLICY = RouteAuthenticationPolicy()
ROUTE_AUTHENTICATION_DECISION_RECORDER = RouteAuthenticationDecisionRecorder()
CLIENT_COMPATIBILITY_MODE = resolve_client_compatibility_mode(
    settings.client_compatibility_mode
)
CLIENT_COMPATIBILITY_POLICY = ClientCompatibilityPolicy(
    registry=ROUTE_AUTHENTICATION_POLICY.registry,
    minimum_client_build=settings.release_policy_min_client_build,
    mode=CLIENT_COMPATIBILITY_MODE,
)
CLIENT_COMPATIBILITY_DECISION_RECORDER = ClientCompatibilityDecisionRecorder()
RECOVERY_ACCESS_POLICY = RecoveryAccessPolicy(
    mode=settings.recovery_access_mode,
    authority_epoch=settings.authority_epoch,
)
RELEASE_POLICY_COMMAND_MODE = (
    settings.release_policy_command_mode
    if settings.release_policy_command_mode in {"observe", "enforce"}
    else "observe"
)


def _refresh_runtime_capability_controls(*, force: bool = False) -> ProviderRuntimeInventory:
    """Refresh value-free operational evidence behind a short probe interval."""

    global RUNTIME_CAPABILITY_LAST_REFRESH_MONOTONIC
    now_monotonic = time.monotonic()
    with RUNTIME_CAPABILITY_REFRESH_LOCK:
        inventory = getattr(app.state, "provider_runtime_inventory", None)
        if (
            not force
            and isinstance(inventory, ProviderRuntimeInventory)
            and now_monotonic - RUNTIME_CAPABILITY_LAST_REFRESH_MONOTONIC
            < settings.runtime_capability_probe_interval_seconds
        ):
            return inventory
        inventory, observations = RuntimeCapabilityControlCollector(
            settings=settings,
            store=store,
        ).collect()
        for observation in observations:
            RUNTIME_CAPABILITY_CONTROL_REGISTRY.observe(observation)
        app.state.provider_runtime_inventory = inventory
        RUNTIME_CAPABILITY_LAST_REFRESH_MONOTONIC = now_monotonic
        return inventory


def _async_effect_schema_ready() -> bool:
    """Resolve the async schema from the live store without trusting flags."""

    readiness_probe = getattr(store, "readiness_probe", None)
    if not callable(readiness_probe):
        return False
    try:
        return is_async_effect_store_ready(readiness_probe())
    except Exception:
        return False


def _production_readiness_report(
    *,
    operation_metrics: Mapping[str, Any],
    provider_metrics: Mapping[str, Any],
) -> Dict[str, Any]:
    """Aggregate machine-only M0 promotion evidence without Provider values."""

    inventory = _refresh_runtime_capability_controls()
    schema_ready = _async_effect_schema_ready()
    worker_activations = tuple(
        evaluate_owner_truth_worker_activation(
            worker=worker,
            settings=settings,
            schema_ready=schema_ready,
            provider_inventory=inventory,
        ).public_descriptor()
        for worker in OwnerTruthWorkerKind
    )
    reconciliation_source = getattr(
        store,
        "summarize_rights_external_effect_reconciliation",
        None,
    )
    reconciliation_healthy: Optional[bool]
    if callable(reconciliation_source):
        try:
            reconciliation_healthy = bool(
                reconciliation_source(domains=("objectStorage",)).get("healthy", False)
            )
        except Exception:
            reconciliation_healthy = None
    else:
        reconciliation_healthy = None
    application_export_ready = all(
        callable(getattr(store, method, None))
        for method in (
            "get_user",
            "create_data_export_job",
            "claim_data_export_job",
            "complete_data_export_job",
            "get_data_export_job",
        )
    )
    incident_component_source = (
        _incident_lifecycle_service().readiness_component
        if callable(getattr(store, "list_evidence_events", None))
        else None
    )
    core_readiness = ReadinessService(
        settings=settings,
        store=store,
        incident_component_source=incident_component_source,
    ).evaluate()
    return build_production_readiness_report(
        core_readiness=core_readiness,
        provider_inventory=inventory.public_descriptor(),
        runtime_capability_control=(
            RUNTIME_CAPABILITY_CONTROL_REGISTRY.public_descriptor()
        ),
        worker_activations=worker_activations,
        context_authority_enabled=(
            settings.owner_truth_context_authority_enabled
            or settings.owner_truth_context_authority_closed_pilot_enabled
        ),
        application_export_ready=application_export_ready,
        # D1 has not yet admitted private object bytes to the export package.
        media_export_ready=False,
        deletion_reconciliation_healthy=reconciliation_healthy,
        scanner_evidence=collect_clamav_runtime_evidence(settings),
        operation_metrics=operation_metrics,
        provider_metrics=provider_metrics,
        active_kill_switches=parse_release_policy_feature_set(
            settings.release_policy_emergency_disabled_features
        ),
    )


def _runtime_capability_operational_ready(
    inventory: ProviderRuntimeInventory,
    capability: str,
) -> bool:
    """Resolve one capability and its mandatory runtime dependencies."""

    try:
        status = inventory.status_for(capability)
    except KeyError:
        return False
    control = RUNTIME_CAPABILITY_CONTROL_REGISTRY.decision(capability)
    control_required = capability in {
        "ownerTruthMediaStorage",
        "ownerTruthMediaProcessing",
    }
    ready = bool(
        status.enabled
        and status.provider_ready
        and (
            (control is not None and control.operational_ready)
            or (control is None and not control_required)
        )
    )
    if not ready:
        return False
    if capability == "ownerTruthMediaProcessing":
        return _runtime_capability_operational_ready(
            inventory,
            "ownerTruthMediaStorage",
        )
    return True


def _release_policy_runtime_capability_ready(capability: str) -> bool:
    """Resolve Provider readiness on the server without trusting client hints."""

    inventory = _refresh_runtime_capability_controls()
    return _runtime_capability_operational_ready(inventory, capability)


def _release_policy_runtime_capability_public_ready(capability: str) -> bool:
    """Require operational readiness plus current public-release evidence."""

    inventory = _refresh_runtime_capability_controls()
    if not _runtime_capability_operational_ready(inventory, capability):
        return False
    try:
        status = inventory.status_for(capability)
    except KeyError:
        return False
    storage_status = (
        inventory.status_for("ownerTruthMediaStorage")
        if capability == "ownerTruthMediaProcessing"
        else None
    )
    return resolve_media_external_evidence(
        settings=settings,
        status=status,
        storage_status=storage_status,
    ).external_verified


RELEASE_POLICY_SERVICE = ReleasePolicyService(
    policy_revision=settings.release_policy_revision,
    min_client_build=settings.release_policy_min_client_build,
    ttl_seconds=settings.release_policy_ttl_seconds,
    emergency_revision=settings.release_policy_emergency_revision,
    emergency_disabled_features=parse_release_policy_feature_set(
        settings.release_policy_emergency_disabled_features
    ),
    enforced_features=parse_release_policy_feature_set(
        settings.release_policy_enforced_features
    ),
    closed_pilot_enabled_features=parse_release_policy_feature_set(
        settings.release_policy_closed_pilot_features
    ),
    authenticated_owner_v4_enabled=(
        settings.release_policy_authenticated_owner_v4_enabled
    ),
    capability_resolver=_release_policy_runtime_capability_ready,
    public_capability_resolver=_release_policy_runtime_capability_public_ready,
    shadow_mode=RELEASE_POLICY_COMMAND_MODE != "enforce",
)
RELEASE_POLICY_CLOSED_PILOT_OWNER_IDS = frozenset(
    parse_release_policy_subject_id_set(settings.release_policy_closed_pilot_owner_ids)
)
RELEASE_POLICY_COMMAND_GATE = ReleasePolicyCommandGate(RELEASE_POLICY_SERVICE)
_release_policy_event_sink = getattr(store, "append_evidence_event", None)
_release_policy_event_summary = getattr(store, "summarize_evidence_events", None)
RELEASE_POLICY_DECISION_RECORDER = ReleasePolicyDecisionRecorder(
    environment=settings.environment,
    event_sink=(
        _release_policy_event_sink
        if callable(_release_policy_event_sink)
        else None
    ),
    event_summary_source=(
        (
            lambda: _release_policy_event_summary(
                operation="releasePolicyDecision",
            )
        )
        if callable(_release_policy_event_summary)
        else None
    ),
    retention_days=settings.evidence_rollout_retention_days,
)
_operation_metric_event_sink = getattr(store, "append_evidence_event", None)
_operation_metric_summary = getattr(store, "summarize_operation_metrics", None)


def _operation_metric_expected_routes() -> set[str]:
    return {
        f"{rule.method} {rule.path_template}"
        for rule in ROUTE_AUTHENTICATION_POLICY.registry.rules
    }


OPERATION_METRIC_DISPATCHER = OperationMetricDispatcher()

OPERATION_METRIC_RECORDER = OperationMetricRecorder(
    environment=settings.environment,
    build=f"backend-{app.version}",
    event_sink=(
        _operation_metric_event_sink
        if callable(_operation_metric_event_sink)
        else None
    ),
    event_summary_source=(
        (
            lambda: _operation_metric_summary(
                expected_routes=_operation_metric_expected_routes(),
            )
        )
        if callable(_operation_metric_summary)
        else None
    ),
    retention_days=settings.evidence_rollout_retention_days,
    identifier_hmac_key=settings.operations_evidence_hmac_key,
)


def _append_provider_cost_evidence_event(
    event: Dict[str, Any],
    **kwargs: Any,
) -> Dict[str, Any]:
    sink = getattr(store, "append_evidence_event", None)
    if not callable(sink):
        raise RuntimeError("provider cost evidence sink is unavailable")
    return sink(event, **kwargs)


def _list_provider_cost_evidence_events() -> list[Dict[str, Any]]:
    source = getattr(store, "list_evidence_events", None)
    if not callable(source):
        raise RuntimeError("provider cost evidence source is unavailable")
    return source(event_type="providerCost")


PROVIDER_COST_EVIDENCE_RECORDER = ProviderCostEvidenceRecorder(
    environment=settings.environment,
    build=f"backend-{app.version}",
    event_sink=_append_provider_cost_evidence_event,
    event_source=_list_provider_cost_evidence_events,
    retention_days=settings.evidence_rollout_retention_days,
    identifier_hmac_key=settings.operations_evidence_hmac_key,
)


def _evidence_manifest_service() -> EvidenceManifestService:
    """Bind manifest persistence to the active store, including test stores."""
    sink = getattr(store, "append_evidence_event", None)
    source = getattr(store, "list_evidence_events", None)
    return EvidenceManifestService(
        environment=settings.environment,
        build=f"backend-{app.version}",
        event_sink=sink if callable(sink) else None,
        event_source=source if callable(source) else None,
        retention_days=settings.evidence_rollout_retention_days,
    )


INCIDENT_LIFECYCLE_SERVICE = IncidentLifecycleService(
    store=store,
    environment=settings.environment,
    build=f"backend-{app.version}",
    ack_timeout_seconds=settings.incident_ack_timeout_seconds,
)


def _incident_lifecycle_service() -> IncidentLifecycleService:
    # Tests and isolated maintenance scripts replace the module store. Keep
    # incident evidence bound to that active store rather than silently using
    # the process-startup store from a different database.
    if INCIDENT_LIFECYCLE_SERVICE.store is store:
        return INCIDENT_LIFECYCLE_SERVICE
    return IncidentLifecycleService(
        store=store,
        environment=settings.environment,
        build=f"backend-{app.version}",
        ack_timeout_seconds=settings.incident_ack_timeout_seconds,
    )


def _voice_dh_lane_evidence_manifest_summary() -> Dict[str, Any]:
    """Return only bounded manifest counts for a machine-only readiness view."""

    try:
        manifests = _evidence_manifest_service().list_manifests(limit=100)
    except EvidenceManifestError:
        return {
            "availability": "unavailable",
            "manifestCount": 0,
            "currentPassedCount": 0,
        }
    return {
        "availability": "available",
        "manifestCount": int(manifests.get("manifestCount") or 0),
        "currentPassedCount": int(manifests.get("currentPassedCount") or 0),
    }

ARCHIVE_MEDIA_UPLOAD_PROVIDER = "mockObjectStorage"
ARCHIVE_MEDIA_UPLOAD_PROVIDER_DISPLAY_NAME = "Mock Object Storage"
ARCHIVE_MEDIA_UPLOAD_PROVIDER_MODE = "mock"
ARCHIVE_MEDIA_REQUIRES_CLIENT_UPLOAD = False
ARCHIVE_MEDIA_UPLOAD_URL_SCHEME = "mock"
ARCHIVE_MEDIA_REAL_PROVIDER_READY = False
ARCHIVE_MEDIA_PROVIDER_SWITCH_CONTRACT_VERSION = 1
ARCHIVE_MEDIA_CLIENT_UPLOAD_ACTION = "metadataOnly"
ARCHIVE_MEDIA_UPLOAD_TTL_SECONDS = 900
ARCHIVE_AUDIO_UPLOAD_LIMIT_BYTES = 50 * 1024 * 1024
ARCHIVE_VIDEO_UPLOAD_LIMIT_BYTES = 200 * 1024 * 1024
ARCHIVE_MEDIA_UPLOAD_LIMITS = {
    "audio": ARCHIVE_AUDIO_UPLOAD_LIMIT_BYTES,
    "video": ARCHIVE_VIDEO_UPLOAD_LIMIT_BYTES,
}
VOICE_CLONE_SAMPLE_STATUSES = {"notProvided", "pending", "ready", "disabled", "deleted", "failed"}
VOICE_CLONE_CONTRACT_VERSION = 8
VOICE_CLONE_TRAINING_CONSENT_VERSION = "voice-private-training-consent-v2"
VOICE_CLONE_PROVIDER_MODE = "mockContract"
VOICE_CLONE_ECHO_SYNTHESIS_PURPOSE = "echo"
VOICE_CLONE_QUALITY_PREVIEW_PURPOSE = "qualityPreview"
VOICE_CLONE_QUALITY_PREVIEW_RECEIPT_TTL_SECONDS = 15 * 60
VOICE_SYNTHESIS_BINDING_SCHEMA_VERSION = "voice-synthesis-binding-v2"
VOICE_SYNTHESIS_TENCENT_AUDIO_OWNER = "tencentDigitalHuman"
VOICE_CLONE_AUTHORIZATION_COPY = (
    "声音克隆必须由用户主动授权，仅使用用户确认提交的声音样本；"
    "未完成授权、样本质量和合规验收前不会公开训练或合成功能。"
)
VOICE_CLONE_DISABLE_CONTRACT = (
    "disableVoiceProfile(profileId:) 应撤销该 voiceProfileId 的合成权限，"
    "当前后端仅保存本地禁用状态，尚未产生 Provider 停用或删除回执。"
)
VOICE_CLONE_DELETE_CONTRACT = (
    "deleteVoiceProfile(profileId:) 会立即撤销本地合成权限，并写入可重放的删除 effect；"
    "尚未产生样本、训练产物或 Provider 资产的删除回执；在收到上游回执前，"
    "状态只能是待确认，不能宣称第三方清理已完成。"
)
VOICE_CLONE_EXIT_DISCLOSURE_CONTRACT = {
    "accessRevoked": {
        "exitState": "accessRevoked",
        "accessRevoked": True,
        "localCleanupState": "retained",
        "providerCleanupState": "notRequested",
        "providerCleanupReceiptAvailable": False,
    },
    # A local outbox acceptance is not an upstream Provider cleanup receipt.
    "deletionReceiptUnsupported": {
        "exitState": "partial",
        "accessRevoked": True,
        "localCleanupState": "tombstoned",
        "providerCleanupState": "unsupported",
        "providerCleanupReceiptAvailable": False,
    },
}
FAMILY_PERSONA_CONTRACT_VERSION = 1
FAMILY_PERSONA_CONTRACT_MODE = "mockFamilyPersona"
DIGITAL_HUMAN_MODE_LABELS = {
    "sunlight": "阳光",
    "star": "星辰",
    "silent": "静默",
}
ACCOUNT_DELETION_RETENTION_DAYS = 30
ACCOUNT_RESTORE_LIMIT = 1
ACCOUNT_DELETION_CONTRACT_VERSION = 1
DIGITAL_HUMAN_SESSION_LEASE_CONTRACT_VERSION = 1
DIGITAL_HUMAN_SESSION_TTL_SECONDS = max(60, settings.tencent_digital_human_session_ttl_seconds)
DIGITAL_HUMAN_SESSION_HEARTBEAT_INTERVAL_SECONDS = max(
    10,
    min(settings.tencent_digital_human_heartbeat_interval_seconds, DIGITAL_HUMAN_SESSION_TTL_SECONDS // 2),
)
DIGITAL_HUMAN_MAX_CONCURRENT_SESSIONS = max(1, settings.tencent_digital_human_max_concurrent_sessions)
SAFETY_POLICY = SafetyPolicy()


def _digital_human_session_lease_response(lease: Dict[str, Any], *, reused: bool) -> Dict[str, Any]:
    session_id = str(lease.get("sessionId") or "")
    return {
        "status": str(lease.get("status") or "active"),
        "reused": reused,
        "createdAt": lease.get("createdAt"),
        "heartbeatAt": lease.get("heartbeatAt"),
        "expiresAt": lease.get("expiresAt"),
        "heartbeatIntervalSeconds": DIGITAL_HUMAN_SESSION_HEARTBEAT_INTERVAL_SECONDS,
        "heartbeatEndpoint": f"/digital-human/sessions/{session_id}/heartbeat",
        "releaseEndpoint": f"/digital-human/sessions/{session_id}/release",
        "contractVersion": DIGITAL_HUMAN_SESSION_LEASE_CONTRACT_VERSION,
    }


def _subject_eligibility_hard_deny(
    capability: HighRiskCapability,
    reason: SubjectEligibilityReason,
) -> None:
    decision = SubjectEligibilityDecision(
        capability=capability,
        allowed=False,
        decision="hardDeny",
        reason=reason,
    )
    raise HTTPException(
        status_code=403,
        detail={
            "code": "subject_eligibility_hard_denied",
            "message": "subject is not eligible for the requested high-risk capability",
            "eligibilityDecision": decision.model_dump(mode="json"),
            "retryable": False,
        },
    )


def _evaluate_subject_eligibility_payload(
    payload: Dict[str, Any],
    capability: HighRiskCapability,
    *,
    required: bool = False,
) -> Optional[SubjectEligibilityDecision]:
    raw_evidence = payload.get("subjectEligibility")
    if raw_evidence is None:
        if required:
            _subject_eligibility_hard_deny(
                capability,
                SubjectEligibilityReason.AGE_VERIFICATION_MISSING,
            )
        return None
    if not isinstance(raw_evidence, dict):
        raise HTTPException(
            status_code=400,
            detail={
                "code": "subject_eligibility_evidence_invalid",
                "message": "subjectEligibility must be an object",
            },
        )
    try:
        evidence = SubjectEligibilityEvidence.model_validate(
            {**raw_evidence, "capability": capability.value}
        )
    except ValidationError as exc:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "subject_eligibility_evidence_invalid",
                "message": "subject eligibility evidence is incomplete",
            },
        ) from exc
    decision = evaluate_subject_eligibility(evidence)
    if not decision.allowed:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "subject_eligibility_hard_denied",
                "message": "subject is not eligible for the requested high-risk capability",
                "eligibilityDecision": decision.model_dump(mode="json"),
                "retryable": False,
            },
        )
    return decision


def _reject_explicit_client_voice_subject_hard_deny(payload: Dict[str, Any]) -> None:
    """Honor only a complete client-side deny signal for a clone draft.

    Client eligibility JSON is never a source of allow authority. Existing
    clients may also send an old or incomplete representation, which must not
    turn a later server-verifiable training request into a 400. A well-formed
    signal that evaluates to a hard deny is still safe to honor immediately:
    it prevents persisting an obviously ineligible draft before any Provider
    work can begin.
    """

    raw_evidence = payload.get("subjectEligibility")
    if not isinstance(raw_evidence, dict):
        return
    try:
        evidence = SubjectEligibilityEvidence.model_validate(
            {**raw_evidence, "capability": HighRiskCapability.CLONED_VOICE.value}
        )
    except ValidationError:
        return
    decision = evaluate_subject_eligibility(evidence)
    if not decision.allowed:
        _subject_eligibility_hard_deny(
            HighRiskCapability.CLONED_VOICE,
            decision.reason,
        )


def _resolve_trusted_voice_profile_eligibility(
    *,
    actor_user_id: str,
    profile_user_id: str,
) -> VoiceProfileEligibilityResolution:
    """Resolve VoiceProfile eligibility without trusting mobile JSON claims."""

    resolution = VoiceProfileEligibilityResolver(
        make_voice_identity_eligibility_provider(settings)
    ).resolve(
        actor_user_id=actor_user_id,
        profile_user_id=profile_user_id,
    )
    if resolution.availability != "ready":
        raise HTTPException(
            status_code=503,
            detail={
                "code": "voice_identity_verification_unavailable",
                "message": "voice training requires server-side adult identity and liveness verification",
                "retryable": True,
            },
        )
    if not resolution.decision.allowed:
        _subject_eligibility_hard_deny(
            HighRiskCapability.CLONED_VOICE,
            resolution.decision.reason,
        )
    return resolution


def _request_bearer_token(request: Request) -> str:
    authorization = str(request.headers.get("authorization") or "").strip()
    if authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    return ""


def _request_backend_api_token(request: Request) -> str:
    return str(request.headers.get("x-dreamjourney-api-token") or "").strip()


def _auth_session_service() -> AuthSessionService:
    return AuthSessionService(
        store,
        access_ttl_seconds=AUTH_ACCESS_TTL_SECONDS,
        refresh_ttl_seconds=AUTH_REFRESH_TTL_SECONDS,
        authorization_snapshot_resolver=(
            _test_account_allowlist_service().authorization_snapshot_for_subject
        ),
    )


def _identity_binding_service():
    return make_identity_binding_service(
        store,
        settings,
        auth_session_service=_auth_session_service(),
    )


def _password_authentication_service() -> PasswordAuthenticationService:
    identity_service = _identity_binding_service()
    return PasswordAuthenticationService(
        store,
        identity_binding_service=identity_service,
        auth_session_service=_auth_session_service(),
        token_hmac_key=str(settings.identity_binding_hmac_key or ""),
        event_sink=getattr(store, "append_evidence_event", None),
        environment=settings.environment,
    )


def _test_account_allowlist_service():
    return make_test_account_allowlist_service(store, settings)


TEST_ACCOUNT_ADMIN_LOGIN_LIMITER = TestAccountAdminLoginLimiter()


def _test_account_admin_auth_service():
    return make_test_account_admin_auth_service(
        settings,
        limiter=TEST_ACCOUNT_ADMIN_LOGIN_LIMITER,
    )


def _test_account_admin_session_principal(
    request: Request,
) -> Optional[RequestPrincipal]:
    if not str(request.url.path).startswith("/ops/test-accounts"):
        return None
    service = _test_account_admin_auth_service()
    session = service.resolve_session(request.cookies.get(service.cookie_name, ""))
    if session is None:
        return None
    principal_hash = hashlib.sha256(session.username.encode("utf-8")).hexdigest()[:32]
    return RequestPrincipal.machine(
        principal_id=f"test-account-admin-{principal_hash}",
        audience=MACHINE_API_AUDIENCE,
        scopes=("testAccount:manage",),
    )


def _tokens_match(left: str, right: str) -> bool:
    return bool(left and right and secrets.compare_digest(left, right))


def _configured_backend_api_token() -> str:
    return BACKEND_API_TOKEN or str(settings.backend_api_token or "")


def _configured_machine_principal() -> RequestPrincipal:
    return RequestPrincipal.machine(
        principal_id="backend-service-v1",
        audience=MACHINE_API_AUDIENCE,
        scopes=MACHINE_SYSTEM_SCOPES,
    )


def _ownership_path_user_id(path: str) -> str:
    patterns = (
        r"^/profile/([^/]+)$",
        r"^/voice/profiles/([^/]+)(?:/|$)",
        r"^/kb/snapshot/([^/]+)$",
        r"^/kb/changes/([^/]+)$",
        r"^/memories/([^/]+)$",
        r"^/archive/items/([^/]+)(?:/|$)",
        r"^/mailbox/letters/([^/]+)(?:/|$)",
        r"^/v2/in-app-messages/([^/]+)(?:/|$)",
        r"^/echo/delayed-replies/([^/]+)/[^/]+/answer$",
        r"^/echo/delayed-replies/([^/]+)$",
        r"^/family/members/([^/]+)(?:/|$)",
        r"^/care/snapshots/(?:latest/)?([^/]+)$",
    )
    for pattern in patterns:
        match = re.match(pattern, path)
        if match:
            return match.group(1)
    return ""


async def _ownership_claim_user_ids(request: Request) -> Tuple[set[str], str, Dict[str, Any]]:
    claims = {
        str(request.headers.get("x-dreamjourney-user-id") or "").strip(),
        str(request.query_params.get("userId") or "").strip(),
        str(request.query_params.get("viewerUserId") or "").strip(),
        _ownership_path_user_id(request.url.path),
    }
    payload_context = await _request_json_payload(request)
    claims.update(owner_authority_claims(payload_context))
    return {claim for claim in claims if claim}, "inspected", payload_context


async def _request_json_payload(request: Request) -> Dict[str, Any]:
    content_type = str(request.headers.get("content-type") or "").lower()
    if "application/json" not in content_type:
        return {}
    try:
        payload = json.loads((await request.body()).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _ownership_log_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]


def _request_user_principal_id(request: Request) -> Optional[str]:
    principal = getattr(request.state, "auth_principal", None)
    if not isinstance(principal, RequestPrincipal) or principal.kind != PrincipalKind.USER:
        return None
    user_id = str(principal.principal_id or "").strip()
    return user_id or None


def _principal_owned_payload(
    request: Request,
    payload: Dict[str, Any],
    *,
    aliases: Tuple[str, ...] = (),
) -> Tuple[str, Dict[str, Any]]:
    principal_user_id = _request_user_principal_id(request)
    if principal_user_id is not None:
        conflicting_claims = owner_authority_claims(payload) - {principal_user_id}
        if conflicting_claims:
            raise HTTPException(status_code=403, detail="owner claim does not match authenticated user")
    elif AUTH_ROUTE_MODE == "enforce" or bool(_configured_backend_api_token()):
        raise HTTPException(status_code=401, detail="authenticated user is required")
    user_id = principal_user_id or str(payload.get("userId") or "").strip()
    if not user_id:
        raise HTTPException(status_code=401, detail="authenticated user is required")
    canonical = dict(payload)
    canonical["userId"] = user_id
    for alias in aliases:
        canonical[alias] = user_id
    return user_id, canonical


def _principal_path_owner(request: Request, asserted_user_id: str) -> str:
    principal_user_id = _request_user_principal_id(request)
    if principal_user_id is not None:
        if asserted_user_id != principal_user_id:
            raise HTTPException(status_code=403, detail="path owner does not match authenticated user")
        return principal_user_id
    if AUTH_ROUTE_MODE == "enforce" or bool(_configured_backend_api_token()):
        raise HTTPException(status_code=401, detail="authenticated user is required")
    return asserted_user_id


def _require_user_principal_identity(request: Request, expected_user_id: str, detail: str) -> None:
    principal_user_id = _request_user_principal_id(request)
    if principal_user_id is not None and principal_user_id != expected_user_id:
        raise HTTPException(status_code=403, detail=detail)


def _authorization_fallback_headers(ownership_decision: str) -> Dict[str, str]:
    if ownership_decision == "match":
        decision = "allowClaimMatch"
        reason = "principalClaimsMatch"
    elif ownership_decision == "mismatch":
        decision = "denyClaimMismatch"
        reason = "principalClaimsMismatch"
    elif ownership_decision == "unclaimed":
        decision = "observeUnclaimed"
        reason = "noOwnershipClaim"
    else:
        decision = "observeUninspected"
        reason = "requestBodyNotInspected"
    return {
        "policy": "ownershipFallback",
        "decision": decision,
        "reason": reason,
    }


def _set_auth_diagnostic_headers(
    response: Any,
    *,
    principal_kind: str,
    ownership_decision: str,
    authorization_headers: Dict[str, str],
    route_authentication_headers: Dict[str, str],
) -> Any:
    response.headers["X-DreamJourney-Auth-Principal"] = principal_kind
    response.headers["X-DreamJourney-Route-Auth-Mode"] = AUTH_ROUTE_MODE
    response.headers["X-DreamJourney-Route-Auth-Policy"] = route_authentication_headers["policy"]
    response.headers["X-DreamJourney-Route-Auth-Decision"] = route_authentication_headers["decision"]
    response.headers["X-DreamJourney-Route-Auth-Reason"] = route_authentication_headers["reason"]
    response.headers["X-DreamJourney-Ownership-Mode"] = AUTH_OWNERSHIP_MODE
    response.headers["X-DreamJourney-Ownership-Decision"] = ownership_decision
    response.headers["X-DreamJourney-Authorization-Policy"] = authorization_headers["policy"]
    response.headers["X-DreamJourney-Authorization-Decision"] = authorization_headers["decision"]
    response.headers["X-DreamJourney-Authorization-Reason"] = authorization_headers["reason"]
    if authorization_headers.get("grantId"):
        response.headers["X-DreamJourney-Authorization-Grant-Id"] = authorization_headers["grantId"]
    if authorization_headers.get("grantReceiptId"):
        response.headers["X-DreamJourney-Authorization-Grant-Receipt-Id"] = authorization_headers[
            "grantReceiptId"
        ]
    return response


def _request_client_build_header(request: Request) -> Optional[str]:
    value = request.headers.get("x-dreamjourney-client-build")
    return None if value is None else str(value)


def _set_client_compatibility_diagnostic_headers(
    response: Any,
    decision: ClientCompatibilityDecision,
) -> Any:
    values = decision.header_values()
    response.headers["X-DreamJourney-Client-Compatibility-Mode"] = values["mode"]
    response.headers["X-DreamJourney-Client-Compatibility-Decision"] = values[
        "decision"
    ]
    response.headers["X-DreamJourney-Client-Compatibility-Reason"] = values[
        "reason"
    ]
    response.headers["X-DreamJourney-Minimum-Client-Build"] = values[
        "minimumClientBuild"
    ]
    return response


def _upgrade_required_response(
    *,
    reason: str,
    minimum_client_build: int,
    extra_detail: Optional[Dict[str, Any]] = None,
) -> JSONResponse:
    detail: Dict[str, Any] = {
        "code": "upgrade_required",
        "reason": reason,
        "retryable": False,
        "reauthenticationRequired": False,
        "minimumClientBuild": max(1, int(minimum_client_build)),
        "accessMode": "readOnly",
    }
    detail.update(extra_detail or {})
    CLIENT_COMPATIBILITY_DECISION_RECORDER.record_upgrade_required_response()
    return JSONResponse(
        status_code=426,
        content={"detail": detail},
        headers={
            "Cache-Control": "no-store",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


def _legacy_identity_upgrade_response(request: Request) -> JSONResponse:
    decision = CLIENT_COMPATIBILITY_POLICY.evaluate_legacy_identity_retirement(
        method=request.method,
        path=request.url.path,
        client_build_header=_request_client_build_header(request),
    )
    CLIENT_COMPATIBILITY_DECISION_RECORDER.record(decision)
    return _set_client_compatibility_diagnostic_headers(
        _upgrade_required_response(
            reason=decision.reason,
            minimum_client_build=decision.minimum_client_build,
        ),
        decision,
    )


def _release_policy_int_header(request: Request, name: str) -> Optional[int]:
    value = str(request.headers.get(name) or "").strip()
    if not value:
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _release_policy_bool_header(request: Request, name: str) -> Optional[bool]:
    value = str(request.headers.get(name) or "").strip().lower()
    if value == "true":
        return True
    if value == "false":
        return False
    return None


def _release_policy_audience(request: Request, principal: RequestPrincipal) -> str:
    value = str(request.headers.get("x-dreamjourney-policy-audience") or "owner")
    return normalize_release_policy_audience(
        value,
        environment=settings.environment,
        principal_kind=str(principal.get("kind") or "anonymous"),
    )


def _release_policy_server_cohort(principal: RequestPrincipal) -> str:
    """Resolve signed-in and explicit pilot membership from server authority.

    Authentication test-account allowlists are deliberately irrelevant here:
    they may bypass OTP in an approved environment, but they never alter a
    product feature cohort.
    """

    if principal.kind == PrincipalKind.USER:
        subject_id = str(principal.principal_id or "").strip()
        if subject_id in RELEASE_POLICY_CLOSED_PILOT_OWNER_IDS:
            return "closedPilotAdultSelf"
        return "authenticatedOwner"
    return "unassigned"


def _request_test_account_authorization(
    request: Request,
) -> Optional[Dict[str, Any]]:
    snapshot = getattr(
        request.state,
        "test_account_authorization",
        None,
    )
    return dict(snapshot) if isinstance(snapshot, dict) else None


def _test_account_feature_entitled(
    request: Request,
    feature: str,
) -> Optional[bool]:
    snapshot = _request_test_account_authorization(request)
    if snapshot is None:
        return None
    return feature in {
        str(item).strip()
        for item in snapshot.get("featureEntitlements") or []
        if str(item).strip()
    }


def _apply_test_account_release_policy(
    request: Request,
    snapshot: ReleasePolicySnapshot,
) -> ReleasePolicySnapshot:
    authorization = _request_test_account_authorization(request)
    if authorization is None:
        return snapshot
    entitled = {
        str(item).strip()
        for item in authorization.get("featureEntitlements") or []
        if str(item).strip()
    }
    decisions = tuple(
        decision
        if decision.feature in entitled
        else decision.model_copy(
            update={
                "enabled": False,
                "releaseVisible": False,
                "cohort": "testAccountRestricted",
                "reason": "testAccountEntitlementMissing",
            }
        )
        for decision in snapshot.features
    )
    return snapshot.model_copy(
        update={
            "cohort": "testAccountRestricted",
            "snapshotDecision": "testAccountEntitlements",
            "features": decisions,
        }
    )


_LEGACY_ARCHIVE_NON_AUTHORITY_KINDS = frozenset({"timeLetter"})


def _legacy_archive_v2_authority_retirement(
    *,
    owner_user_id: str,
    payload: Mapping[str, Any],
) -> Optional[Dict[str, Any]]:
    """Fence new legacy authority after V4 capture becomes production authority.

    Existing archive records remain readable. TimeLetter keeps its independent
    lifecycle contract, while new memory-bearing text and media must use the
    Source -> Candidate -> MemoryVersion pipeline. The decision is entirely
    server-owned so an old client cannot opt back into the legacy writer.
    """

    normalized_owner = str(owner_user_id or "").strip()
    kind = str(payload.get("kind") or "").strip()
    if (
        not normalized_owner
        or not RELEASE_POLICY_SERVICE.authenticated_owner_feature_enabled(
            "ownerTextCaptureV1"
        )
        or kind in _LEGACY_ARCHIVE_NON_AUTHORITY_KINDS
    ):
        return None
    return {
        "code": "legacyArchiveAuthorityRetired",
        "authority": "ownerTruthV2",
        "feature": "ownerTextCaptureV1",
        "requiredRoute": "/v2/vaults/{vaultId}/sources",
        "retryable": False,
    }


def _owner_truth_private_echo_session_context(
    request: Request,
    *,
    owner_subject_id: str,
    payload: Dict[str, Any],
) -> Optional[OwnerTruthCommandContext]:
    """Return the authenticated Owner context for a private text session.

    This deliberately has a smaller responsibility than V4 formal-memory
    authority. A product session needs a server-owned, owner-scoped place to
    retain short-lived follow-up turns even while formal-memory review is
    temporarily disabled by release policy. It never selects, reads, or
    writes formal facts by itself.
    """

    principal = getattr(request.state, "auth_principal", None)
    if isinstance(principal, RequestPrincipal) and principal.kind == PrincipalKind.USER:
        if (
            str(principal.principal_id or "").strip() != owner_subject_id
        ):
            return None
    elif isinstance(principal, RequestPrincipal) and principal.kind != PrincipalKind.ANONYMOUS:
        return None
    elif AUTH_ROUTE_MODE == "enforce" or bool(_configured_backend_api_token()):
        # Production requests must already have been authenticated by the
        # route boundary. The unauthenticated branch exists only for the
        # explicitly configured local legacy/test mode used by contract tests.
        return None

    persona_scope = str(payload.get("personaScope") or "personal").strip().lower()
    digital_human_id = (
        str(payload.get("digitalHumanId") or owner_subject_id).strip()
        or owner_subject_id
    )
    viewer_family_member_id = str(payload.get("viewerFamilyMemberID") or "").strip()
    if (
        persona_scope not in {"personal", "self"}
        or digital_human_id != owner_subject_id
        or viewer_family_member_id
    ):
        return None
    return OwnerTruthCommandContext(
        vault_id=owner_subject_id,
        owner_subject_id=owner_subject_id,
        actor_subject_id=owner_subject_id,
    )


def _owner_truth_context_authority_context(
    request: Request,
    *,
    owner_subject_id: str,
    payload: Dict[str, Any],
) -> Optional[OwnerTruthCommandContext]:
    """Grant production V4 Context to an authenticated personal-self Owner."""

    if not (
        OWNER_TRUTH_CONTEXT_AUTHORITY_ENABLED
        or OWNER_TRUTH_CONTEXT_AUTHORITY_CLOSED_PILOT_ENABLED
    ):
        return None
    context = _owner_truth_private_echo_session_context(
        request,
        owner_subject_id=owner_subject_id,
        payload=payload,
    )
    if context is None:
        return None
    principal = getattr(request.state, "auth_principal", None)
    if not isinstance(principal, RequestPrincipal):
        # Formal-memory authority is never inferred from a local legacy test
        # identity. Only the bounded product-session context supports that
        # mode for deterministic transport tests.
        return None
    decision = RELEASE_POLICY_SERVICE.build_snapshot(
        audience="owner",
        cohort=_release_policy_server_cohort(principal),
        client_build=RELEASE_POLICY_SERVICE.min_client_build,
        requested_feature="ownerTruthCandidateReview",
    ).features[0]
    if not decision.enabled:
        return None
    return context


def _set_release_policy_diagnostic_headers(response: Any, diagnostic: Dict[str, str]) -> Any:
    if not diagnostic:
        return response
    response.headers["X-DreamJourney-Release-Policy-Mode"] = diagnostic.get(
        "mode",
        RELEASE_POLICY_COMMAND_MODE,
    )
    response.headers["X-DreamJourney-Release-Policy-Feature"] = diagnostic.get("feature", "none")
    response.headers["X-DreamJourney-Release-Policy-Decision"] = diagnostic.get("decision", "notApplicable")
    response.headers["X-DreamJourney-Release-Policy-Decision-Id"] = diagnostic.get(
        "decisionId",
        "none",
    )
    response.headers["X-DreamJourney-Release-Policy-Reason"] = diagnostic.get("reason", "notApplicable")
    response.headers["X-DreamJourney-Release-Policy-Revision"] = diagnostic.get("policyRevision", "0")
    return response


def _release_policy_denied_response(error: ReleasePolicyFeatureAccessDenied) -> JSONResponse:
    client_upgrade_required = error.reason == "clientBelowMinimum"
    if client_upgrade_required:
        response = _upgrade_required_response(
            reason=error.reason,
            minimum_client_build=RELEASE_POLICY_SERVICE.min_client_build,
            extra_detail={
                "feature": error.feature,
                "policyRevision": error.policy_revision,
            },
        )
    else:
        response = JSONResponse(
            status_code=403,
            content={
                "detail": {
                    "code": "release_policy_denied",
                    "feature": error.feature,
                    "reason": error.reason,
                    "policyRevision": error.policy_revision,
                    "minimumClientBuild": RELEASE_POLICY_SERVICE.min_client_build,
                    "accessMode": RELEASE_POLICY_SERVICE.minimum_client_access_mode(
                        error.feature
                    ),
                    "retryable": False,
                }
            },
        )
    return _set_release_policy_diagnostic_headers(
        response,
        {
            "feature": error.feature,
            "decision": "deny",
            "reason": error.reason,
            "policyRevision": str(error.policy_revision),
        },
    )


def _release_policy_account_generation(principal: RequestPrincipal) -> str:
    if principal.kind == PrincipalKind.MACHINE:
        return "machine"
    source = str(
        principal.get("sessionId")
        or principal.get("userId")
        or "anonymous"
    )
    return hashlib.sha256(source.encode("utf-8")).hexdigest()[:24]


def _evaluate_release_policy_command(
    request: Request,
    payload: Dict[str, Any],
    principal: RequestPrincipal,
) -> Tuple[Optional[JSONResponse], Dict[str, str]]:
    feature = RELEASE_POLICY_COMMAND_GATE.feature_for_request(
        request.method,
        request.url.path,
        payload,
    )
    if feature is None:
        return None, {}
    feature_entitled = _test_account_feature_entitled(request, feature)
    if feature_entitled is False:
        revision = int(
            (_request_test_account_authorization(request) or {}).get("revision")
            or 0
        )
        RELEASE_POLICY_DECISION_RECORDER.record(
            feature=feature,
            policy_version=RELEASE_POLICY_SERVICE.POLICY_VERSION,
            client_build=_release_policy_int_header(
                request,
                "x-dreamjourney-client-build",
            ) or 0,
            decision="deny",
            reason="testAccountEntitlementMissing",
            route=RELEASE_POLICY_COMMAND_GATE.route_label_for_request(
                request.method,
                request.url.path,
                payload,
            ),
        )
        return (
            _set_no_store_headers(
                JSONResponse(
                    status_code=403,
                    content={
                        "detail": {
                            "code": "test_account_entitlement_denied",
                            "feature": feature,
                            "entitlementRevision": revision,
                            "retryable": False,
                        }
                    },
                )
            ),
            {},
        )
    incident_block = _incident_lifecycle_service().release_policy_block(feature)
    if incident_block is not None:
        route_label = RELEASE_POLICY_COMMAND_GATE.route_label_for_request(
            request.method,
            request.url.path,
            payload,
        )
        observed_client_build = _release_policy_int_header(
            request,
            "x-dreamjourney-client-build",
        ) or 1
        RELEASE_POLICY_DECISION_RECORDER.record(
            feature=feature,
            policy_version=RELEASE_POLICY_SERVICE.POLICY_VERSION,
            client_build=observed_client_build,
            decision="deny",
            reason=str(incident_block["reason"]),
            route=route_label,
        )
        response = JSONResponse(
            status_code=503,
            content={
                "detail": {
                    "code": "incident_stop_the_line",
                    "feature": feature,
                    "reason": str(incident_block["reason"]),
                    "retryable": False,
                }
            },
        )
        response.headers["X-DreamJourney-Incident-Stop-Line"] = "true"
        response.headers["X-DreamJourney-Incident-Reason"] = str(
            incident_block["reason"]
        )
        return response, {}
    system_default_closed_bypass = (
        principal.kind == PrincipalKind.MACHINE
        and RELEASE_POLICY_SERVICE.requires_default_enforcement(feature)
        and not RELEASE_POLICY_SERVICE.is_product_closed(feature)
    )
    mode = (
        "observe"
        if system_default_closed_bypass
        else (
            "enforce"
            if RELEASE_POLICY_COMMAND_MODE == "enforce"
            else RELEASE_POLICY_SERVICE.command_mode_for(feature)
        )
    )
    observed_client_build = _release_policy_int_header(
        request,
        "x-dreamjourney-client-build",
    ) or 1
    read_only_request = request.method.upper() in {"GET", "HEAD"}
    evaluation_client_build = (
        max(RELEASE_POLICY_SERVICE.min_client_build, observed_client_build)
        if read_only_request
        else observed_client_build
    )
    route_label = RELEASE_POLICY_COMMAND_GATE.route_label_for_request(
        request.method,
        request.url.path,
        payload,
    )

    try:
        captured = RELEASE_POLICY_COMMAND_GATE.capture(
            feature=feature,
            audience=_release_policy_audience(request, principal),
            cohort=_release_policy_server_cohort(principal),
            client_build=evaluation_client_build,
            client_policy_version=str(
                request.headers.get("x-dreamjourney-policy-version") or ""
            ).strip() or None,
            client_policy_revision=_release_policy_int_header(
                request,
                "x-dreamjourney-policy-revision",
            ),
            client_account_generation=str(
                request.headers.get("x-dreamjourney-account-generation") or ""
            ).strip() or None,
            client_allowed=_release_policy_bool_header(
                request,
                "x-dreamjourney-feature-allowed",
            ),
            client_decision_id=str(
                request.headers.get("x-dreamjourney-feature-decision-id") or ""
            ).strip() or None,
            client_feature=str(
                request.headers.get("x-dreamjourney-feature") or ""
            ).strip() or None,
            expected_account_generation=_release_policy_account_generation(principal),
            require_client_capture=(
                principal.kind != PrincipalKind.MACHINE and not read_only_request
            ),
        )
        RELEASE_POLICY_COMMAND_GATE.revalidate_effect(captured)
        RELEASE_POLICY_DECISION_RECORDER.record(
            feature=feature,
            policy_version=captured.policy_version,
            client_build=observed_client_build,
            decision="allow",
            reason=captured.server_reason,
            route=route_label,
        )
        return None, {
            "feature": feature,
            "decision": "allow",
            "decisionId": captured.decision_id,
            "reason": captured.server_reason,
            "policyRevision": str(captured.policy_revision),
            "mode": mode,
        }
    except ReleasePolicyFeatureAccessDenied as error:
        logger.warning(
            "release_policy_command_denied mode=%s feature=%s reason=%s revision=%s",
            mode,
            error.feature,
            error.reason,
            error.policy_revision,
        )
        decision = "deny" if mode == "enforce" else "observeDeny"
        RELEASE_POLICY_DECISION_RECORDER.record(
            feature=error.feature,
            policy_version=RELEASE_POLICY_SERVICE.POLICY_VERSION,
            client_build=observed_client_build,
            decision=decision,
            reason=error.reason,
            route=route_label,
        )
        if mode == "enforce":
            response = _release_policy_denied_response(error)
            response.headers["X-DreamJourney-Release-Policy-Mode"] = mode
            return response, {}
        return None, {
            "feature": error.feature,
            "decision": decision,
            "reason": error.reason,
            "policyRevision": str(error.policy_revision),
            "mode": mode,
        }


NO_STORE_PATH_PREFIXES = (
    "/auth/",
    "/v2/auth/",
    "/v2/vaults/",
    "/v2/publication-invitations",
    "/v2/publication-grants/",
    "/v2/publication-sessions/",
    "/voice/",
    "/digital-human/",
    "/ops/incidents",
    "/ops/test-accounts",
)
NO_STORE_EXACT_PATHS = {
    "/health",
    "/live",
    "/ready",
    "/config/runtime",
    "/v2/release-policy",
    "/ops/release-policy/observations",
    "/ops/evidence-manifests",
    "/tts",
    "/archive/image-analysis",
}
INFRASTRUCTURE_PATHS = frozenset({"/health", "/live", "/ready"})
# These endpoints either expose static API metadata or aggregate already-recorded
# observability state. They must remain reachable even while a database pool is
# unavailable, and none of them performs a domain write in the request path.
DATABASE_TRANSACTION_BYPASS_PATHS = INFRASTRUCTURE_PATHS | frozenset(
    {
        "/config/runtime",
        "/docs",
        "/openapi.json",
        "/redoc",
        "/ops/release-policy/observations",
    }
)
# Enrollment owns short durable transactions: OTP error counts and pre-send
# fences must survive HTTP errors. Never broaden this to existing auth/Echo paths.
REGISTRATION_OWNED_TRANSACTION_PATHS = frozenset({
    "/internal/registration-admin/v1/command",
    "/v2/auth/phone-registration/challenges", "/v2/auth/phone-registration/verify",
    "/v2/auth/phone-registration/complete", "/v2/auth/phone-registration/result",
    "/ops/registration", "/ops/registration/login", "/ops/registration/logout",
    "/ops/registration/state", "/ops/registration/policy",
    "/ops/registration/invitations", "/ops/registration/revoke",
})
ANONYMOUS_AUTH_PATHS = {
    "/auth/login",
    "/auth/refresh",
    "/v2/auth/challenges",
    "/v2/auth/password/login",
    "/v2/auth/password/reset",
    "/config/runtime",
    "/v2/release-policy",
}
ANONYMOUS_AUTH_PATH_PATTERNS = (
    re.compile(r"^/v2/auth/challenges/[^/]+/verify$"),
    re.compile(r"^/v2/auth/challenges/[^/]+$"),
)


def _requires_no_store(path: str) -> bool:
    if path == "/internal/registration-admin/v1/command": return True
    return path.startswith(("/v2/auth/phone-registration/", "/ops/registration")) or path in NO_STORE_EXACT_PATHS or path.startswith(NO_STORE_PATH_PREFIXES)


def _allows_anonymous_auth(path: str) -> bool:
    if path == "/internal/registration-admin/v1/command": return True  # Dedicated signed service identity, never App bearer.
    if path.startswith("/v2/auth/phone-registration/") or path == "/ops/registration" or path.startswith("/ops/registration/"):
        return True  # Dedicated route checks enforce registration-admin cookie, CSRF and Origin.
    return path in ANONYMOUS_AUTH_PATHS or any(
        pattern.fullmatch(path) is not None
        for pattern in ANONYMOUS_AUTH_PATH_PATTERNS
    )


def _set_no_store_headers(response: Any) -> Any:
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    response.headers["Vary"] = "Authorization, X-DreamJourney-Api-Token"
    return response


def _operation_metric_attempt(request: Request) -> int:
    raw = str(request.headers.get("x-dreamjourney-operation-attempt") or "").strip()
    try:
        value = int(raw)
    except ValueError:
        return 1
    return value if 1 <= value <= 1000 else 1


def _operation_metric_feedback_state(request: Request) -> str:
    value = str(request.headers.get("x-dreamjourney-feedback-state") or "").strip()
    return value if value in {"received", "missing", "notApplicable"} else "notApplicable"


def _operation_metric_client_identifier(value: Optional[str]) -> Optional[str]:
    """Accept only opaque UUIDv4 values from callers; never hash arbitrary PII."""

    try:
        identifier = UUID(str(value or "").strip())
    except (TypeError, ValueError, AttributeError):
        return None
    return identifier.hex if identifier.version == 4 else None


def _operation_metric_outcome_for_status(
    status_code: int,
    feedback_state: str,
) -> str:
    if status_code == 499:
        return "cancelled"
    if status_code in {408, 504}:
        return "timedOut"
    if 200 <= status_code < 400:
        if feedback_state == "missing":
            return "feedbackMissing"
        return "succeeded"
    return "failed"


def _record_operation_metric_attempt(
    *,
    route: str,
    operation: str,
    request_key: str,
    operation_key: str,
    attempt: int,
    feedback_state: str,
    elapsed_ms: int,
    outcome: str,
    http_status: Optional[int],
    correlation_key: Optional[str],
) -> None:
    # Metrics are shadow-only. The recorder contains its own sink failure guard.
    OPERATION_METRIC_DISPATCHER.submit(
        OPERATION_METRIC_RECORDER,
        occurred_at=datetime.now(timezone.utc),
        request_key=request_key,
        operation_key=operation_key,
        attempt=attempt,
        route=route,
        operation=operation,
        outcome=outcome,
        feedback_state=feedback_state,
        latency_ms=max(0, elapsed_ms),
        http_status=http_status,
        correlation_key=correlation_key,
    )


def _provider_cost_identifier(request: Request, header: str) -> str:
    return (
        _operation_metric_client_identifier(request.headers.get(header))
        or secrets.token_hex(16)
    )


def _record_provider_cost_attempt(
    request: Request,
    *,
    provider: str,
    capability: str,
    unit_type: str,
    units: int,
    state: str,
    reason: str,
    started_at: float,
    provider_request_key: Optional[str] = None,
) -> None:
    """Persist only value-free usage evidence; never alter a provider response."""

    principal = getattr(request.state, "auth_principal", None)
    principal_key = (
        str(principal.principal_id or "")
        if isinstance(principal, RequestPrincipal) and principal.kind == PrincipalKind.USER
        else None
    )
    request_key = _provider_cost_identifier(request, "x-dreamjourney-request-id")
    operation_key = _provider_cost_identifier(request, "x-dreamjourney-operation-id")
    correlation_value = _operation_metric_client_identifier(
        request.headers.get("x-dreamjourney-correlation-id")
    )
    try:
        PROVIDER_COST_EVIDENCE_RECORDER.record_attempt(
            request_key=request_key,
            operation_key=operation_key,
            provider=provider,
            capability=capability,
            unit_type=unit_type,
            units=max(0, int(units)),
            state=state,
            reason=reason,
            principal_key=principal_key,
            provider_request_key=provider_request_key,
            correlation_key=correlation_value,
            latency_ms=max(0, int((time.monotonic() - started_at) * 1000)),
        )
    except Exception:
        # Operational evidence is strictly best effort. A malformed or
        # unavailable evidence sink must never change a provider response.
        return


def _recovery_access_denied_response(request: Request) -> Optional[JSONResponse]:
    decision = RECOVERY_ACCESS_POLICY.evaluate(
        method=str(getattr(request, "method", "GET")),
        path=request.url.path,
    )
    if decision.allowed:
        return None
    response = JSONResponse(
        status_code=503,
        content={
            "detail": "service recovery maintenance",
            "code": decision.code,
            "recovery": RECOVERY_ACCESS_POLICY.public_descriptor(),
        },
    )
    response.headers["X-DreamJourney-Recovery-Mode"] = RECOVERY_ACCESS_POLICY.mode
    response.headers["X-DreamJourney-Authority-Epoch"] = RECOVERY_ACCESS_POLICY.authority_epoch
    return _set_no_store_headers(response)


@app.middleware("http")
async def require_backend_api_token(request: Request, call_next):
    if _publication_internal_qa_route_is_hidden(request):
        path = str(request.url.path)
        unavailable_code = "publicationAuthorityUnavailable"
        if path.startswith(_PUBLICATION_VISITOR_ACCESS_QA_ROUTE_PREFIX):
            unavailable_code = "publicationVisitorAccessUnavailable"
        elif path.startswith(_PUBLICATION_LIFECYCLE_QA_ROUTE_PREFIX):
            unavailable_code = "publicationLifecycleUnavailable"
        return _set_no_store_headers(
            JSONResponse(
                status_code=404,
                content={"detail": {"code": unavailable_code}},
            )
        )

    recovery_response = _recovery_access_denied_response(request)
    if recovery_response is not None:
        return recovery_response

    bearer_token = _request_bearer_token(request)
    backend_header_token = _request_backend_api_token(request)
    configured_backend_token = _configured_backend_api_token()
    test_account_admin_principal = _test_account_admin_session_principal(request)
    principal = RequestPrincipal.anonymous()
    request.state.test_account_authorization = None

    if bearer_token and _tokens_match(bearer_token, configured_backend_token):
        principal = _configured_machine_principal()
    elif bearer_token:
        session = _auth_session_service().resolve_access_token(bearer_token)
        if session is None:
            return JSONResponse(status_code=401, content={"detail": "invalid or expired access token"})
        current_test_authorization = session.get(
            "currentTestAccountAuthorization"
        )
        if isinstance(current_test_authorization, dict):
            request.state.test_account_authorization = dict(
                current_test_authorization
            )
        try:
            principal = RequestPrincipal.user(
                principal_id=str(session.get("userId") or ""),
                session_id=str(session.get("sessionId") or ""),
                token_family_id=str(session.get("tokenFamilyId") or ""),
                session_version=int(session.get("sessionVersion") or 0),
            )
        except (TypeError, ValueError):
            logger.error("auth_session_principal_contract_invalid")
            return JSONResponse(status_code=401, content={"detail": "invalid access token session"})
    elif backend_header_token:
        if not _tokens_match(backend_header_token, configured_backend_token):
            return JSONResponse(status_code=401, content={"detail": "invalid backend api token"})
        principal = _configured_machine_principal()
    elif test_account_admin_principal is not None:
        principal = test_account_admin_principal

    request.state.auth_principal = principal
    try:
        route_authentication_decision = ROUTE_AUTHENTICATION_POLICY.evaluate(
            method=request.method,
            path=request.url.path,
            principal=principal,
        )
    except Exception:
        logger.exception("route_authentication_policy_evaluation_failed method=%s", request.method)
        route_authentication_decision = RouteAuthenticationDecision(
            policy_id="routeAuthentication",
            decision="deny",
            reason="policyEvaluationFailed",
            allowed=False,
            route_label=f"{request.method.upper()} {request.url.path}",
            principal_kind=principal.kind,
        )
    ROUTE_AUTHENTICATION_DECISION_RECORDER.record(route_authentication_decision)
    route_authentication_headers = route_authentication_decision.header_values()
    route_deny_is_terminal = (
        route_authentication_decision.reason == "policyEvaluationFailed"
        or route_authentication_decision.reason == "machinePrincipalRequired"
        or (
            principal.kind == PrincipalKind.MACHINE
            and route_authentication_decision.reason == "userPrincipalRequired"
        )
        or (
            principal.kind == PrincipalKind.ANONYMOUS
            and bool(configured_backend_token)
        )
    )
    if (
        not route_authentication_decision.allowed
        and AUTH_ROUTE_MODE != "enforce"
        and not route_deny_is_terminal
    ):
        route_authentication_headers["decision"] = "observeDeny"
    if (
        not route_authentication_decision.allowed
        and (AUTH_ROUTE_MODE == "enforce" or route_deny_is_terminal)
    ):
        if route_authentication_decision.reason == "policyEvaluationFailed":
            status_code = 503
        elif principal.kind == PrincipalKind.ANONYMOUS:
            status_code = 401
        elif route_authentication_decision.reason == "routeNotClassified":
            status_code = 503
        else:
            status_code = 403
        compatibility_reason = (
            "systemPrincipalRequired"
            if route_authentication_decision.reason == "machinePrincipalRequired"
            else route_authentication_decision.reason
        )
        return _set_auth_diagnostic_headers(
            JSONResponse(
                status_code=status_code,
                content={
                    "detail": {
                        "code": "route_authentication_denied",
                        "reason": route_authentication_decision.reason,
                    }
                },
            ),
            principal_kind=principal.kind.value,
            ownership_decision="notEvaluated",
            authorization_headers={
                "policy": route_authentication_decision.policy_id,
                "decision": "deny",
                "reason": compatibility_reason,
            },
            route_authentication_headers=route_authentication_headers,
        )

    if (
        not AUTH_LEGACY_PHONE_LOGIN_ENABLED
        and request.method.upper() == "POST"
        and request.url.path in {"/auth/login", "/auth/restore"}
    ):
        legacy_decision = (
            CLIENT_COMPATIBILITY_POLICY.evaluate_legacy_identity_retirement(
                method=request.method,
                path=request.url.path,
                client_build_header=_request_client_build_header(request),
            )
        )
        CLIENT_COMPATIBILITY_DECISION_RECORDER.record(legacy_decision)
        response = _set_auth_diagnostic_headers(
            _upgrade_required_response(
                reason=legacy_decision.reason,
                minimum_client_build=legacy_decision.minimum_client_build,
            ),
            principal_kind=principal.kind.value,
            ownership_decision="notEvaluated",
            authorization_headers={
                "policy": "clientCompatibility",
                "decision": "deny",
                "reason": legacy_decision.reason,
            },
            route_authentication_headers=route_authentication_headers,
        )
        return _set_client_compatibility_diagnostic_headers(
            response,
            legacy_decision,
        )

    client_compatibility_decision = CLIENT_COMPATIBILITY_POLICY.evaluate(
        method=request.method,
        path=request.url.path,
        client_build_header=_request_client_build_header(request),
    )
    CLIENT_COMPATIBILITY_DECISION_RECORDER.record(client_compatibility_decision)
    if client_compatibility_decision.blocked:
        response = _set_auth_diagnostic_headers(
            _upgrade_required_response(
                reason=client_compatibility_decision.reason,
                minimum_client_build=(
                    client_compatibility_decision.minimum_client_build
                ),
            ),
            principal_kind=principal.kind.value,
            ownership_decision="notEvaluated",
            authorization_headers={
                "policy": "clientCompatibility",
                "decision": "deny",
                "reason": client_compatibility_decision.reason,
            },
            route_authentication_headers=route_authentication_headers,
        )
        return _set_client_compatibility_diagnostic_headers(
            response,
            client_compatibility_decision,
        )

    ownership_decision = principal.kind.value
    authorization_headers = {
        "policy": principal.kind.value,
        "decision": "allowMachine" if principal.kind == PrincipalKind.MACHINE else "observeAnonymous",
        "reason": "machinePrincipal" if principal.kind == PrincipalKind.MACHINE else "noCredential",
    }
    payload_context: Dict[str, Any] = {}
    if principal.kind == PrincipalKind.USER:
        claims, inspection_decision, payload_context = await _ownership_claim_user_ids(request)
        principal_user_id = str(principal.principal_id or "")
        if inspection_decision != "inspected":
            ownership_decision = inspection_decision
        else:
            ownership_decision = "unclaimed" if not claims else (
                "match" if claims == {principal_user_id} else "mismatch"
            )
        try:
            policy_decision = CrossAccountAuthorizationPolicy(store, family_subject_resolver=_family_subject_for_phone).evaluate(
                method=request.method,
                path=request.url.path,
                principal_user_id=principal_user_id,
                query=dict(request.query_params),
                payload=payload_context,
            )
        except Exception:  # pragma: no cover - defensive fallback for external stores
            logger.exception("authorization_policy_evaluation_failed method=%s", request.method)
            policy_decision = None

        should_block = False
        if policy_decision is not None and policy_decision.decision != "fallback":
            authorization_headers = policy_decision.header_values()
            if policy_decision.allowed is True:
                ownership_decision = "delegated" if policy_decision.delegated else "match"
            elif policy_decision.allowed is False:
                ownership_decision = "mismatch"
                should_block = policy_decision.terminal
        else:
            authorization_headers = _authorization_fallback_headers(ownership_decision)
            should_block = ownership_decision == "mismatch"

        if authorization_headers["decision"] in {"deny", "denyClaimMismatch"}:
            logger.warning(
                "authorization_denied mode=%s policy=%s reason=%s principal=%s claims=%s method=%s",
                AUTH_OWNERSHIP_MODE,
                authorization_headers["policy"],
                authorization_headers["reason"],
                _ownership_log_hash(principal_user_id),
                sorted(_ownership_log_hash(claim) for claim in claims),
                request.method,
            )
        principal_bound = bool(policy_decision is not None and policy_decision.principal_bound)
        if should_block and (principal_bound or AUTH_OWNERSHIP_MODE == "enforce"):
            return _set_client_compatibility_diagnostic_headers(
                _set_auth_diagnostic_headers(
                    JSONResponse(
                        status_code=403,
                        content={"detail": "authorization denied"},
                    ),
                    principal_kind="user",
                    ownership_decision=ownership_decision,
                    authorization_headers=authorization_headers,
                    route_authentication_headers=route_authentication_headers,
                ),
                client_compatibility_decision,
            )

    if principal.kind != PrincipalKind.USER:
        payload_context = await _request_json_payload(request)

    if request.url.path == "/config/runtime":
        RELEASE_POLICY_DECISION_RECORDER.record_runtime_contract(
            client_build=_release_policy_int_header(
                request,
                "x-dreamjourney-client-build",
            ) or 0,
            contract_version=_release_policy_int_header(
                request,
                "x-dreamjourney-runtime-contract-version",
            ) or 0,
        )

    release_policy_response, release_policy_diagnostic = _evaluate_release_policy_command(
        request,
        payload_context,
        principal,
    )
    if release_policy_response is not None:
        return _set_client_compatibility_diagnostic_headers(
            _set_auth_diagnostic_headers(
                release_policy_response,
                principal_kind=principal.kind.value,
                ownership_decision=ownership_decision,
                authorization_headers=authorization_headers,
                route_authentication_headers=route_authentication_headers,
            ),
            client_compatibility_decision,
        )

    response = await call_next(request)
    response = _set_release_policy_diagnostic_headers(response, release_policy_diagnostic)
    return _set_client_compatibility_diagnostic_headers(
        _set_auth_diagnostic_headers(
            response,
            principal_kind=principal.kind.value,
            ownership_decision=ownership_decision,
            authorization_headers=authorization_headers,
            route_authentication_headers=route_authentication_headers,
        ),
        client_compatibility_decision,
    )


@app.middleware("http")
async def prevent_sensitive_response_caching(request: Request, call_next):
    response = await call_next(request)
    if _requires_no_store(request.url.path):
        return _set_no_store_headers(response)
    return response


@asynccontextmanager
async def _http_request_unit_of_work(factory, **identity):
    async_factory = getattr(store, "async_request_unit_of_work", None)
    if callable(async_factory):
        async with async_factory(**identity) as unit:
            yield unit
    else:
        # Compatibility for non-Postgres adapters; production Postgres is async.
        with factory(**identity) as unit:
            yield unit


# The client has a 15s launch budget. Reserve time for the normal authorized
# snapshot, single ticket write and SDK startup. Never retry the POST.
_LIVE_PROJECTION_WAIT_SECONDS = 10.0


async def _wait_for_live_owner_projection(request: Request) -> bool:
    """Return False on disconnect. No connection or transaction spans a wait."""
    probe = getattr(store, "live_owner_projection_pending", None)
    if not callable(probe):
        return True
    bearer = _request_bearer_token(request)
    if not bearer or _tokens_match(bearer, _configured_backend_api_token()):
        return True
    started = request.state.voice_launch_started_at
    if "application/json" not in request.headers.get("content-type", "").lower():
        return True
    body = await _request_json_payload(request)
    owner = body.get("userId")
    if (
        not isinstance(owner, str) or not owner
        or body.get("purpose", "echoLive") != "echoLive"
        or body.get("personaScope", "personal") != "personal"
        or body.get("targetPersonaId", owner) != owner
        or body.get("digitalHumanId", owner) != owner
        or body.get("viewerFamilyMemberID")
    ):
        return True

    def pending() -> bool:
        # Bind the hint to the authenticated owner, never to a client-supplied
        # vault alone. The normal route rechecks auth, policy and rights.
        with store.request_unit_of_work(
            correlation_id=request.state.voice_launch_trace_id,
            command_id="liveProjectionReadiness",
        ):
            session = _auth_session_service().resolve_access_token(bearer)
            return bool(session and session.get("userId") == owner and probe(owner))

    deadline = started + _LIVE_PROJECTION_WAIT_SECONDS
    waiting = False
    while (remaining := deadline - time.perf_counter()) > 0:
        if await request.is_disconnected():
            return False
        try:
            rebuilding = await asyncio.wait_for(asyncio.to_thread(pending), remaining)
        except asyncio.TimeoutError:
            break
        if not rebuilding:
            if waiting:
                _log_voice_launch_stage(request, "projectionWaitEnded", started)
            return not await request.is_disconnected()
        if not waiting:
            _log_voice_launch_stage(request, "projectionWaitStarted", started)
            waiting = True
        await asyncio.sleep(min(0.25, max(0.0, deadline - time.perf_counter())))
    _log_voice_launch_stage(request, "projectionWaitExpired", started)
    # The existing snapshot fence decides whether a ticket can be issued.
    return not await request.is_disconnected()


@app.middleware("http")
async def database_request_unit_of_work(request: Request, call_next):
    recovery_response = _recovery_access_denied_response(request)
    if recovery_response is not None:
        return recovery_response
    unit_of_work_factory = getattr(store, "request_unit_of_work", None)
    if request.url.path in (DATABASE_TRANSACTION_BYPASS_PATHS | REGISTRATION_OWNED_TRANSACTION_PATHS) or not callable(unit_of_work_factory):
        return await call_next(request)

    correlation_id = secrets.token_hex(16)
    timing = observe_echo_request(correlation_id) if request.url.path == "/echo/answers" else nullcontext()
    with timing as timer:
        return await _run_database_request(request, call_next, unit_of_work_factory, correlation_id, timer)


async def _run_database_request(request, call_next, unit_of_work_factory, correlation_id, timer):
    command_id = secrets.token_hex(16)
    try:
        if request.method == "POST" and request.url.path in {
            "/echo/answers", "/echo/answers/status", "/echo/answers/delivery"
        }:
            receipt = request.url.path != "/echo/answers"
            body = {} if receipt else await _request_json_payload(request)
            if receipt or (body.get("clientTurnId") and body.get("productSessionId")
                           and str(body.get("personaScope") or "personal").strip().lower() in {"personal", "self"}
                           and not body.get("viewerFamilyMemberID")):
                # Auth, context, admission and publication own short transactions.
                # Do not pin a connection while waiting on the search or voice provider.
                if timer:
                    timer("enter")
                response = await call_next(request)
                if timer:
                    timer("handler")
                    timer("exit")
                response.headers["X-DreamJourney-Correlation-Id"] = correlation_id
                return response
        if (
            request.url.path == "/voice/realtime-token"
            and getattr(request, "method", None) == "POST"
            and not await _wait_for_live_owner_projection(request)
        ):
            return JSONResponse(status_code=499, content={}, headers={"Cache-Control": "no-store"})
        async with _http_request_unit_of_work(
            unit_of_work_factory,
            correlation_id=correlation_id,
            command_id=command_id,
        ) as unit_of_work:
            if timer:
                timer("enter")
            try:
                response = await call_next(request)
            finally:
                if timer:
                    timer("handler")
            request_state = getattr(request, "state", None)
            commit_security_attempt = bool(
                getattr(request_state, "commit_security_attempt", False)
            )
            if (
                int(getattr(response, "status_code", 500)) >= 400
                and not commit_security_attempt
            ):
                unit_of_work.mark_rollback("httpErrorResponse")
    except ConnectionPoolExhausted:
        logger.error("database_pool_exhausted correlation=%s", correlation_id)
        return JSONResponse(
            status_code=503,
            content={
                "detail": {
                    "code": "database_pool_exhausted",
                    "message": "database capacity is temporarily unavailable",
                }
            },
            headers={
                "Cache-Control": "no-store",
                "Retry-After": "1",
                "X-DreamJourney-Correlation-Id": correlation_id,
            },
        )
    if (
        request.url.path == "/voice/realtime-token"
        and getattr(request.state, "voice_ticket_write_complete", False)
        and int(response.status_code) < 400
        and getattr(unit_of_work, "committed", False)
    ):
        _log_voice_launch_stage(
            request,
            "ticketStoreCommitted",
            request.state.voice_launch_started_at,
        )
    if timer:
        timer("exit")
    response.headers["X-DreamJourney-Correlation-Id"] = correlation_id
    return response


@app.middleware("http")
async def serve_head_as_read_only_get(request: Request, call_next):
    if request.method.upper() == "HEAD":
        request.scope["method"] = "GET"
    return await call_next(request)


@app.middleware("http")
async def shadow_operation_metric_attempt(request: Request, call_next):
    method = "GET" if request.method.upper() == "HEAD" else request.method.upper()
    route_match = ROUTE_AUTHENTICATION_POLICY.registry.match(method, request.url.path)
    if route_match is None:
        return await call_next(request)

    route = f"{route_match.rule.method} {route_match.rule.path_template}"
    operation = route_match.rule.policy_id
    request_key = _operation_metric_client_identifier(
        request.headers.get("x-dreamjourney-request-id")
    ) or secrets.token_hex(16)
    operation_key = _operation_metric_client_identifier(
        request.headers.get("x-dreamjourney-operation-id")
    ) or request_key
    attempt = _operation_metric_attempt(request)
    feedback_state = _operation_metric_feedback_state(request)
    started_at = time.perf_counter()

    try:
        response = await call_next(request)
    except asyncio.CancelledError:
        _record_operation_metric_attempt(
            route=route,
            operation=operation,
            request_key=request_key,
            operation_key=operation_key,
            attempt=attempt,
            feedback_state=feedback_state,
            elapsed_ms=int((time.perf_counter() - started_at) * 1000),
            outcome="cancelled",
            http_status=None,
            correlation_key=None,
        )
        raise
    except Exception:
        _record_operation_metric_attempt(
            route=route,
            operation=operation,
            request_key=request_key,
            operation_key=operation_key,
            attempt=attempt,
            feedback_state=feedback_state,
            elapsed_ms=int((time.perf_counter() - started_at) * 1000),
            outcome="failed",
            http_status=500,
            correlation_key=None,
        )
        raise

    _record_operation_metric_attempt(
        route=route,
        operation=operation,
        request_key=request_key,
        operation_key=operation_key,
        attempt=attempt,
        feedback_state=feedback_state,
        elapsed_ms=int((time.perf_counter() - started_at) * 1000),
        outcome=_operation_metric_outcome_for_status(
            int(response.status_code),
            feedback_state,
        ),
        http_status=int(response.status_code),
        correlation_key=str(response.headers.get("X-DreamJourney-Correlation-Id") or "") or None,
    )
    return response


def _voice_launch_trace_id(request: Request) -> str:
    raw = str(request.headers.get("x-dreamjourney-live-launch-trace") or "")
    try:
        parsed = UUID(raw)
    except (ValueError, AttributeError):
        return secrets.token_hex(16)
    return str(parsed) if str(parsed) == raw.lower() else secrets.token_hex(16)


VOICE_LAUNCH_DIAGNOSTICS = VoiceLaunchDiagnosticQueue()
VOICE_LAUNCH_STAGE_LOGGER = logging.getLogger(__name__ + ".voice_launch")
VOICE_LAUNCH_STAGE_LOGGER.setLevel(logging.INFO)
VOICE_LAUNCH_STAGE_LOGGER.propagate = False
if not VOICE_LAUNCH_STAGE_LOGGER.handlers:
    _voice_launch_stage_handler = logging.StreamHandler()
    _voice_launch_stage_handler.setFormatter(
        logging.Formatter("%(levelname)s %(name)s %(message)s")
    )
    VOICE_LAUNCH_STAGE_LOGGER.addHandler(_voice_launch_stage_handler)


def _log_voice_launch_stage(
    request: Request, stage: str, started_at: float, *, http_status: Optional[int] = None
) -> None:
    try:
        VOICE_LAUNCH_DIAGNOSTICS.submit(
            VOICE_LAUNCH_STAGE_LOGGER,
            request.state.voice_launch_trace_id,
            stage,
            max(0, int((time.perf_counter() - started_at) * 1000)),
            http_status,
        )
    except Exception:
        # Diagnostics must not alter ticket issuance, including after commit.
        pass


@app.middleware("http")
async def trace_voice_launch_ticket(request: Request, call_next):
    if request.url.path != "/voice/realtime-token" or request.method.upper() != "POST":
        return await call_next(request)
    request.state.voice_launch_trace_id = _voice_launch_trace_id(request)
    started_at = time.perf_counter()
    request.state.voice_launch_started_at = started_at
    _log_voice_launch_stage(request, "inbound", started_at)
    try:
        response = await call_next(request)
    except Exception:
        _log_voice_launch_stage(request, "unhandledFailure", started_at)
        raise
    _log_voice_launch_stage(
        request, "responseReady", started_at, http_status=int(response.status_code)
    )
    response.headers["X-DreamJourney-Live-Launch-Trace"] = request.state.voice_launch_trace_id
    return response


@app.on_event("startup")
def startup() -> None:
    OPERATION_METRIC_DISPATCHER.start()
    # This checks configuration shape plus local runtime dependencies. A
    # partially configured external provider never prevents API startup, but
    # it is recorded as unavailable and stays fail-closed in the public
    # runtime contract.
    validate_route_authentication_startup(
        app,
        registry=ROUTE_AUTHENTICATION_POLICY.registry,
        environment=settings.environment,
        enforcement_mode=AUTH_ROUTE_MODE,
        machine_credential_configured=bool(_configured_backend_api_token()),
    )
    init_store(store)
    _refresh_runtime_capability_controls(force=True)


@app.on_event("shutdown")
def shutdown() -> None:
    OPERATION_METRIC_DISPATCHER.close(timeout=1.0)
    close_store(store)


@app.get("/health")
def health() -> Dict[str, Any]:
    return {
        "status": "ok",
        "service": settings.app_name,
        "environment": settings.environment,
        "store": settings.store_backend,
        "deprecated": True,
        "livenessEndpoint": "/live",
        "readinessEndpoint": "/ready",
    }


@app.get("/live")
async def live() -> Dict[str, str]:
    return liveness_payload()


@app.get("/ready")
def ready() -> JSONResponse:
    incident_component_source = (
        _incident_lifecycle_service().readiness_component
        if callable(getattr(store, "list_evidence_events", None))
        else None
    )
    payload = ReadinessService(
        settings=settings,
        store=store,
        incident_component_source=incident_component_source,
    ).evaluate()
    return JSONResponse(
        status_code=200 if payload["status"] == "ready" else 503,
        content=payload,
        headers={"Cache-Control": "no-store"},
    )


@app.get("/v2/release-policy", response_model=ReleasePolicySnapshot)
def release_policy(
    request: Request,
    audience: str = Query(default="owner", pattern="^(owner|family|visitor|qa)$"),
    cohort: str = Query(default="authenticatedOwner", min_length=1, max_length=80),
    clientBuild: int = Query(default=1, ge=0),
    knownPolicyRevision: int = Query(default=0, ge=0),
    feature: Optional[str] = Query(default=None, min_length=1, max_length=100),
) -> ReleasePolicySnapshot:
    # Retain the legacy query field for older clients, but never trust it.
    # The server resolves the effective cohort. Client input cannot grant a
    # pilot or production entitlement.
    _ = cohort
    _refresh_runtime_capability_controls()
    principal = getattr(request.state, "auth_principal", None)
    if not isinstance(principal, RequestPrincipal):
        principal = RequestPrincipal.anonymous()
    requested_audience = normalize_release_policy_audience(
        audience,
        environment=settings.environment,
        principal_kind=str(principal.get("kind") or "anonymous"),
    )
    resolved_audience = (
        requested_audience
        if principal.kind != PrincipalKind.USER or requested_audience == "visitor"
        else "owner"
    )
    try:
        snapshot = RELEASE_POLICY_SERVICE.build_snapshot(
            audience=resolved_audience,  # type: ignore[arg-type]
            cohort=_release_policy_server_cohort(principal),
            client_build=clientBuild,
            known_policy_revision=knownPolicyRevision,
            requested_feature=feature,
        )
        return _apply_test_account_release_policy(request, snapshot)
    except ReleasePolicyVersionDowngrade as error:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "release_policy_version_downgrade",
                "message": "server release policy revision is older than the client snapshot",
                "serverPolicyRevision": error.server_revision,
                "knownPolicyRevision": error.known_revision,
            },
        ) from error


@app.post(
    "/v2/vaults/{vault_id}/sources",
    include_in_schema=False,
)
def create_owner_truth_text_source(
    request: Request,
    vault_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """Accept one explicit owner-authored text Source for the closed pilot.

    The request produces a durable Source and a value-free extraction outbox
    request atomically. It never returns the submitted text, accepts a client
    supplied owner/source/effect, or treats a QA header as a release grant.
    """

    try:
        context = _owner_truth_text_capture_context(request, vault_id=vault_id)
        command = _owner_truth_text_capture_command(payload=payload, vault_id=vault_id)
        _owner_truth_text_capture_preflight(context=context, command=command)
        result = OwnerTruthSourceAsyncEffectCommandService(store).create_text_source(
            command=command,
            context=context,
        )
    except HTTPException:
        raise
    except OwnerTruthContractError as error:
        raise _owner_truth_text_capture_http_error(error) from error
    return JSONResponse(
        status_code=201 if result.source.outcome == "created" else 200,
        content={
            "schemaVersion": "owner-truth-text-capture-response-v1",
            "vaultId": context.vault_id,
            "source": result.source.public_receipt(),
            "candidateExtraction": {"status": "requested"},
            "acceptedAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        },
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/vaults/{vault_id}/source-objects/upload-intents",
    include_in_schema=False,
)
def create_owner_truth_media_upload_intent(
    request: Request,
    vault_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """Issue a one-time token for one private Stage 2 media object upload.

    The response intentionally contains no object-store URL. The client sends
    bytes only to the authenticated content route, and a token is returned once
    on initial intent creation rather than on idempotent command replay.
    """

    try:
        context = _owner_truth_media_capture_context(request, vault_id=vault_id)
        command = MediaUploadIntentCommand.from_payload(payload)
        _owner_truth_media_capture_preflight(context=context, command=command)
        result = OWNER_TRUTH_MEDIA_INGESTION_SERVICE.create_upload_intent(
            context=context,
            command=command,
        )
    except HTTPException:
        raise
    except OwnerTruthMediaIngestionError as error:
        raise _owner_truth_media_capture_http_error(error) from error
    return JSONResponse(
        status_code=201 if result.outcome == "created" else 200,
        content={
            **OWNER_TRUTH_MEDIA_INGESTION_SERVICE.public_upload_intent_response(result),
            "vaultId": context.vault_id,
        },
        headers={"Cache-Control": "no-store"},
    )


async def _read_bounded_owner_truth_media_body(request: Request) -> bytes:
    limit = int(settings.owner_truth_media_max_upload_bytes)
    content_length = str(request.headers.get("content-length") or "").strip()
    if content_length:
        try:
            declared_length = int(content_length)
        except ValueError as exc:
            raise OwnerTruthMediaUploadInvalid("private media content length is invalid") from exc
        if declared_length < 0 or declared_length > limit:
            raise OwnerTruthMediaUploadInvalid("private media payload exceeds maximum size")
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > limit:
            raise OwnerTruthMediaUploadInvalid("private media payload exceeds maximum size")
    return bytes(body)


@app.put(
    "/v2/vaults/{vault_id}/source-objects/upload-intents/{intent_id}/content",
    include_in_schema=False,
)
async def upload_owner_truth_media_source_object_content(
    request: Request,
    vault_id: str,
    intent_id: str,
) -> JSONResponse:
    """Receive one bounded private media body after server-side safety checks."""

    try:
        context = _owner_truth_media_capture_context(request, vault_id=vault_id)
        upload_token = str(request.headers.get("x-dreamjourney-upload-token") or "")
        payload = await _read_bounded_owner_truth_media_body(request)
        outcome, source_object = OWNER_TRUTH_MEDIA_INGESTION_SERVICE.upload_content(
            context=context,
            intent_id=intent_id,
            upload_token=upload_token,
            payload=payload,
            request_content_type=request.headers.get("content-type"),
        )
    except HTTPException:
        raise
    except OwnerTruthMediaIngestionError as error:
        raise _owner_truth_media_capture_http_error(error) from error
    return JSONResponse(
        status_code=202 if outcome == "quarantined" else 200,
        content={
            **OWNER_TRUTH_MEDIA_INGESTION_SERVICE.public_source_object_response(source_object),
            "vaultId": context.vault_id,
            "status": outcome,
        },
        headers={"Cache-Control": "no-store"},
    )


@app.get(
    "/v2/vaults/{vault_id}/source-objects/{source_object_id}",
    include_in_schema=False,
)
def get_owner_truth_media_source_object(
    request: Request,
    vault_id: str,
    source_object_id: str,
) -> JSONResponse:
    """Read a value-minimized status receipt for one Owner-owned media object."""

    try:
        context = _owner_truth_media_capture_context(request, vault_id=vault_id)
        source_object = OWNER_TRUTH_MEDIA_INGESTION_SERVICE.get_source_object(
            context=context,
            source_object_id=source_object_id,
        )
    except HTTPException:
        raise
    except OwnerTruthMediaIngestionError as error:
        raise _owner_truth_media_capture_http_error(error) from error
    return JSONResponse(
        content={
            **OWNER_TRUTH_MEDIA_INGESTION_SERVICE.public_source_object_response(source_object),
            "vaultId": context.vault_id,
        },
        headers={"Cache-Control": "no-store"},
    )


@app.get(
    "/v2/vaults/{vault_id}/source-objects/{source_object_id}/content",
    include_in_schema=False,
)
def get_owner_truth_media_source_object_content(
    request: Request,
    vault_id: str,
    source_object_id: str,
) -> Response:
    """Read a verified private object without disclosing storage URLs or keys."""

    try:
        context = _owner_truth_media_capture_context(request, vault_id=vault_id)
        source_object, payload = OWNER_TRUTH_MEDIA_INGESTION_SERVICE.read_content(
            context=context,
            source_object_id=source_object_id,
        )
    except HTTPException:
        raise
    except OwnerTruthMediaIngestionError as error:
        raise _owner_truth_media_capture_http_error(error) from error
    return Response(
        content=payload,
        media_type=str(source_object["contentType"]),
        headers={
            "Cache-Control": "private, no-store",
            "Content-Disposition": "attachment",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.post(
    "/v2/vaults/{vault_id}/source-objects/{source_object_id}/deletions",
    include_in_schema=False,
)
def request_owner_truth_media_source_object_deletion(
    request: Request,
    vault_id: str,
    source_object_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """Revoke private media access before asynchronous physical deletion.

    The response intentionally says ``pending`` until a dedicated worker has a
    real object-store receipt.  It never returns a storage key, provider body,
    or a claim that the bytes are already deleted.
    """

    try:
        context = _owner_truth_media_capture_context(request, vault_id=vault_id)
        command = MediaDeletionCommand.from_payload(payload)
        result = OWNER_TRUTH_MEDIA_INGESTION_SERVICE.request_deletion(
            context=context,
            source_object_id=source_object_id,
            command=command,
        )
        OwnerTruthMediaDeletionCoordinator(store).enqueue_accepted_deletion(
            context=context,
            result=result,
        )
    except HTTPException:
        raise
    except OwnerTruthMediaIngestionError as error:
        raise _owner_truth_media_capture_http_error(error) from error
    except OwnerTruthMediaDeletionError as error:
        raise HTTPException(
            status_code=409,
            detail={"code": "ownerTruthMediaDeletionConflict", "retryable": False},
        ) from error
    return JSONResponse(
        status_code=202 if result.outcome == "accepted" else 200,
        content={
            **OWNER_TRUTH_MEDIA_INGESTION_SERVICE.public_deletion_response(result),
            "vaultId": context.vault_id,
        },
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/vaults/{vault_id}/source-objects/{source_object_id}/deletion-retries",
    include_in_schema=False,
)
def retry_owner_truth_media_source_object_deletion(
    request: Request,
    vault_id: str,
    source_object_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """Replay only a failed physical-deletion effect for a revoked object."""

    try:
        context = _owner_truth_media_capture_context(request, vault_id=vault_id)
        command = MediaDeletionCommand.from_payload(payload)
        result = OWNER_TRUTH_MEDIA_INGESTION_SERVICE.retry_deletion(
            context=context,
            source_object_id=source_object_id,
            command=command,
        )
        OwnerTruthMediaDeletionCoordinator(store).enqueue_accepted_deletion(
            context=context,
            result=result,
        )
    except HTTPException:
        raise
    except OwnerTruthMediaIngestionError as error:
        raise _owner_truth_media_capture_http_error(error) from error
    except OwnerTruthMediaDeletionError as error:
        raise HTTPException(
            status_code=409,
            detail={"code": "ownerTruthMediaDeletionConflict", "retryable": False},
        ) from error
    return JSONResponse(
        status_code=202 if result.outcome == "retryAccepted" else 200,
        content={
            **OWNER_TRUTH_MEDIA_INGESTION_SERVICE.public_deletion_response(result),
            "vaultId": context.vault_id,
        },
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/vaults/{vault_id}/source-objects/{source_object_id}/processing-retries",
    include_in_schema=False,
)
def request_owner_truth_media_processing_retry(
    request: Request,
    vault_id: str,
    source_object_id: str,
) -> JSONResponse:
    """Queue a new private processing generation for a terminally failed object."""

    try:
        context = _owner_truth_media_capture_context(request, vault_id=vault_id)
        source_object = _request_owner_truth_media_processing_retry(
            context=context,
            source_object_id=source_object_id,
        )
    except HTTPException:
        raise
    except OwnerTruthMediaIngestionError as error:
        raise _owner_truth_media_capture_http_error(error) from error
    return JSONResponse(
        status_code=202,
        content={
            **OWNER_TRUTH_MEDIA_INGESTION_SERVICE.public_source_object_response(source_object),
            "vaultId": context.vault_id,
            "status": "processingRequested",
        },
        headers={"Cache-Control": "no-store"},
    )


@app.get(
    "/v2/vaults/{vault_id}/source-capture-state",
    include_in_schema=False,
)
def get_owner_truth_text_source_capture_state(
    request: Request,
    vault_id: str,
) -> JSONResponse:
    """Read the current Source authority epoch for one authorized Owner Vault."""

    context = _owner_truth_text_capture_state_context(request, vault_id=vault_id)
    return JSONResponse(
        content=_owner_truth_text_capture_state(context=context),
        headers={"Cache-Control": "no-store"},
    )


@app.get(
    "/v2/vaults/{vault_id}/candidates",
    include_in_schema=False,
)
def owner_truth_candidate_inbox(
    request: Request,
    vault_id: str,
    sourceId: UUID | None = None,
    after: UUID | None = None,
    limit: int | None = Query(None, ge=1, le=100),
) -> Dict[str, Any]:
    """Default-off Owner Candidate Inbox for QA or a server-owned pilot."""

    try:
        context = _owner_truth_direct_candidate_review_context(request, vault_id=vault_id)
        service = OwnerTruthCandidateReviewService(store)
        items = service.list_pending(
            context=context, source_id=str(sourceId) if sourceId else None,
            after=str(after) if after else None, limit=limit + 1 if limit else None,
        )
        memory_revision = service.memory_revision(context=context)
    except OwnerTruthContractError as error:
        raise _owner_truth_candidate_review_http_error(error) from error
    return {
        "schemaVersion": "owner-truth-candidate-inbox-v1",
        "vaultId": context.vault_id,
        "memoryRevision": memory_revision,
        **({"nextAfter": items[limit - 1].candidate_id if len(items) > limit else None} if limit else {}),
        "candidates": [
            _owner_truth_candidate_inbox_item_response(item) for item in items[:limit]
        ],
    }


@app.get(
    "/v2/vaults/{vault_id}/candidate-review-history",
    include_in_schema=False,
)
def owner_truth_candidate_review_history(
    request: Request,
    vault_id: str,
) -> JSONResponse:
    """Owner-only terminal Candidate decisions and their Memory activation state."""

    try:
        context = _owner_truth_direct_candidate_review_context(request, vault_id=vault_id)
        items = OwnerTruthCandidateReviewService(store).list_review_history(context=context)
    except OwnerTruthContractError as error:
        raise _owner_truth_candidate_review_http_error(error) from error
    return JSONResponse(
        content={
            "schemaVersion": "owner-truth-candidate-review-history-v1",
            "vaultId": context.vault_id,
            "reviews": [
                _owner_truth_candidate_review_history_item_response(item)
                for item in items
            ],
        },
        headers={"Cache-Control": "no-store"},
    )


@app.get(
    "/v2/vaults/{vault_id}/memories/{memory_id}/versions",
    include_in_schema=False,
)
def owner_truth_memory_version_history(
    request: Request,
    vault_id: str,
    memory_id: str,
) -> JSONResponse:
    """Owner-only immutable history for one active formal Memory."""

    try:
        context = _owner_truth_direct_candidate_review_context(request, vault_id=vault_id)
        normalized_memory_id = str(UUID(memory_id))
        history = OwnerTruthCandidateReviewService(store).list_memory_version_history(
            memory_id=normalized_memory_id,
            context=context,
        )
    except (ValueError, AttributeError) as error:
        raise _owner_truth_candidate_review_http_error(
            OwnerTruthCandidateReviewAccessDenied(
                "Memory does not exist in this Owner Vault"
            )
        ) from error
    except OwnerTruthContractError as error:
        raise _owner_truth_candidate_review_http_error(error) from error
    body = _owner_truth_memory_version_history_response(history)
    body["vaultId"] = context.vault_id
    return JSONResponse(content=body, headers={"Cache-Control": "no-store"})


def _owner_truth_formal_memory_facets(
    raw_facets: list[str],
) -> tuple[OwnerTruthFormalMemoryFacetFilter, ...]:
    filters: list[OwnerTruthFormalMemoryFacetFilter] = []
    for raw_facet in raw_facets:
        name, separator, value = str(raw_facet or "").partition(":")
        if not separator:
            raise OwnerTruthFormalMemoryError("facet must use name:value format")
        filters.append(OwnerTruthFormalMemoryFacetFilter(name=name, value=value))
    return tuple(filters)


@app.get(
    "/v2/vaults/{vault_id}/memories",
    include_in_schema=False,
)
def list_owner_truth_formal_memories(
    request: Request,
    vault_id: str,
    kind: Optional[str] = None,
    query: Optional[str] = None,
    facet: list[str] = Query(default=[]),
    cursor: Optional[str] = None,
    limit: int = 20,
) -> JSONResponse:
    """List only current formal MemoryVersions for the active Vault Owner."""

    try:
        context = _owner_truth_formal_memory_context(request, vault_id=vault_id)
        page = OwnerTruthFormalMemoryService(store).list(
            context=context,
            query=OwnerTruthFormalMemoryQuery(
                kind=kind,
                query=query,
                facets=_owner_truth_formal_memory_facets(facet),
                cursor=OwnerTruthFormalMemoryCursor.decode(cursor),
                limit=limit,
            ),
        )
    except OwnerTruthFormalMemoryError as error:
        raise _owner_truth_formal_memory_http_error(error) from error
    return JSONResponse(
        content={
            "schemaVersion": FORMAL_MEMORY_LIST_SCHEMA_VERSION,
            "vaultId": context.vault_id,
            "memories": [item.list_contract() for item in page.items],
            "nextCursor": page.next_cursor,
        },
        headers={"Cache-Control": "no-store"},
    )


@app.get(
    "/v2/vaults/{vault_id}/memory-profile",
    include_in_schema=False,
)
def get_owner_truth_person_memory_profile(
    request: Request,
    vault_id: str,
) -> JSONResponse:
    """Return one derived narrative per stable person-memory dimension."""

    try:
        context = _owner_truth_formal_memory_context(request, vault_id=vault_id)
        from app.services.owner_truth_biography import biography_model_config
        profile = OwnerTruthPersonMemoryProfileService(
            store, biography_topics=settings.owner_truth_biography_topics_enabled,
            composition_config=biography_model_config(settings),
        ).read(context=context)
    except OwnerTruthFormalMemoryError as error:
        raise _owner_truth_formal_memory_http_error(error) from error
    return JSONResponse(
        content=profile.public_contract(),
        headers={"Cache-Control": "no-store"},
    )


@app.get(
    "/v2/vaults/{vault_id}/memories/{memory_id}",
    include_in_schema=False,
)
def get_owner_truth_formal_memory(
    request: Request,
    vault_id: str,
    memory_id: str,
) -> JSONResponse:
    """Read one current formal memory and its three most recent snapshots."""

    try:
        context = _owner_truth_formal_memory_context(request, vault_id=vault_id)
        memory = OwnerTruthFormalMemoryService(store).detail(
            context=context,
            memory_id=memory_id,
        )
    except OwnerTruthFormalMemoryError as error:
        raise _owner_truth_formal_memory_http_error(error) from error
    return JSONResponse(
        content={
            "schemaVersion": FORMAL_MEMORY_DETAIL_SCHEMA_VERSION,
            "vaultId": context.vault_id,
            "memory": memory.detail_contract(),
        },
        headers={"Cache-Control": "no-store"},
    )


@app.get(
    "/v2/vaults/{vault_id}/source-records",
    include_in_schema=False,
)
def list_owner_truth_source_records(
    request: Request,
    vault_id: str,
    cursor: Optional[str] = None,
    limit: int = 20,
) -> JSONResponse:
    """List each immutable Owner submission separately from formal memory."""

    try:
        context = _owner_truth_source_record_context(request, vault_id=vault_id)
        page = OwnerTruthSourceRecordService(store).list(
            context=context,
            query=OwnerTruthSourceRecordQuery(
                cursor=OwnerTruthSourceRecordCursor.decode(cursor),
                limit=limit,
            ),
        )
    except OwnerTruthSourceRecordError as error:
        raise _owner_truth_source_record_http_error(error) from error
    return JSONResponse(
        content={
            "schemaVersion": SOURCE_RECORD_LIST_SCHEMA_VERSION,
            "vaultId": context.vault_id,
            "records": [item.list_contract() for item in page.items],
            "nextCursor": page.next_cursor,
        },
        headers={"Cache-Control": "no-store"},
    )


@app.get(
    "/v2/vaults/{vault_id}/source-records/{source_id}",
    include_in_schema=False,
)
def get_owner_truth_source_record(
    request: Request,
    vault_id: str,
    source_id: str,
) -> JSONResponse:
    """Read the original text and processing summary for one submission."""

    try:
        context = _owner_truth_source_record_context(request, vault_id=vault_id)
        record = OwnerTruthSourceRecordService(store).detail(
            context=context,
            source_id=source_id,
        )
    except OwnerTruthSourceRecordError as error:
        raise _owner_truth_source_record_http_error(error) from error
    return JSONResponse(
        content={
            "schemaVersion": SOURCE_RECORD_DETAIL_SCHEMA_VERSION,
            "vaultId": context.vault_id,
            "record": record.detail_contract(),
        },
        headers={"Cache-Control": "no-store"},
    )


_OWNER_TRUTH_FORMAL_MEMORY_REVISION_FIELDS = frozenset(
    {
        "expectedChangeSetId",
        "expectedProposalHash",
        "expectedMemoryRevision",
        "commandId",
        "expectedVersion",
        "expectedContentHash",
        "expectedContentSchemaVersion",
        "contentSchemaVersion",
        "correctedContent",
        "secondConfirmation",
        "reasonCode",
    }
)


def _formal_revision_command(payload: Dict[str, Any], *, preview: bool = False):
    if set(payload).difference(_OWNER_TRUTH_FORMAL_MEMORY_REVISION_FIELDS):
        raise OwnerTruthFormalMemoryError("formal memory revision contains unsupported fields")
    return OwnerTruthFormalMemoryCorrectionCommand(
        command_id=payload.get("commandId"),
        expected_version=payload.get("expectedVersion"),
        expected_content_hash=payload.get("expectedContentHash"),
        expected_content_schema_version=payload.get("expectedContentSchemaVersion"),
        content_schema_version=payload.get("contentSchemaVersion"),
        corrected_content=payload.get("correctedContent"),
        second_confirmation=True if preview else payload.get("secondConfirmation"),
        reason_code=payload.get("reasonCode") or "ownerConfirmedFormalMemoryCorrection",
        expected_change_set_id=payload.get("expectedChangeSetId"),
        expected_proposal_hash=payload.get("expectedProposalHash"),
        expected_memory_revision=payload.get("expectedMemoryRevision"),
    )


@app.post("/v2/vaults/{vault_id}/memories/{memory_id}/revisions/preview", include_in_schema=False)
def preview_owner_truth_formal_memory(request: Request, vault_id: str, memory_id: str, payload: Dict[str, Any]):
    try:
        context = _owner_truth_formal_memory_context(request, vault_id=vault_id)
        result = OwnerTruthFormalMemoryService(store).preview(
            context=context, memory_id=memory_id, command=_formal_revision_command(payload, preview=True),
        )
    except OwnerTruthCandidateReviewConflict as error:
        raise _owner_truth_formal_memory_http_error(OwnerTruthFormalMemoryConflict("stale revision")) from error
    except OwnerTruthFormalMemoryError as error:
        raise _owner_truth_formal_memory_http_error(error) from error
    except (TypeError, ValueError) as error:
        raise _owner_truth_formal_memory_http_error(OwnerTruthFormalMemoryError("invalid revision")) from error
    return JSONResponse(content={"vaultId": context.vault_id, **result}, headers={"Cache-Control": "no-store"})


@app.post(
    "/v2/vaults/{vault_id}/memories/{memory_id}/revisions",
    include_in_schema=False,
)
def revise_owner_truth_formal_memory(
    request: Request,
    vault_id: str,
    memory_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """Create an immutable successor only after an explicit second confirmation."""

    try:
        context = _owner_truth_formal_memory_context(request, vault_id=vault_id)
        result = OwnerTruthFormalMemoryService(store).correct(
            context=context,
            memory_id=memory_id,
            command=_formal_revision_command(payload),
        )
    except OwnerTruthCandidateReviewConflict as error:
        raise _owner_truth_formal_memory_http_error(OwnerTruthFormalMemoryConflict("stale revision")) from error
    except OwnerTruthFormalMemoryError as error:
        raise _owner_truth_formal_memory_http_error(error) from error
    except (TypeError, ValueError) as error:
        raise _owner_truth_formal_memory_http_error(
            OwnerTruthFormalMemoryError("formal memory revision payload is invalid")
        ) from error
    return JSONResponse(
        status_code=201 if result.outcome == "created" else 200,
        content={"vaultId": context.vault_id, "revision": result.public_contract()},
        headers={"Cache-Control": "no-store"},
    )


def _materialize_formal_memory_markdown_job(
    job_id: str,
    context: OwnerTruthCommandContext,
) -> None:
    try:
        detached_context = getattr(store, "detached_background_context", None)
        if callable(detached_context):
            with detached_context():
                materialize_formal_memory_markdown_export_job(
                    store,
                    job_id=job_id,
                    context=context,
                )
        else:
            materialize_formal_memory_markdown_export_job(
                store,
                job_id=job_id,
                context=context,
            )
    except Exception as exc:  # pragma: no cover - route tests assert stored state
        logger.error(
            "formal memory Markdown export failed job_id=%s error_type=%s",
            job_id,
            type(exc).__name__,
        )


def _load_formal_memory_markdown_job_or_raise(
    job_id: str,
    *,
    context: OwnerTruthCommandContext,
    request: Request,
    include_artifact: bool = False,
) -> Dict[str, Any]:
    job = store.get_data_export_job(
        job_id,
        owner_user_id=context.owner_subject_id,
        include_artifact=include_artifact,
    )
    if (
        job is None
        or job.get("exportType") != FORMAL_MEMORY_MARKDOWN_EXPORT_TYPE
        or job.get("scopeId") != context.vault_id
    ):
        raise HTTPException(
            status_code=404,
            detail={"code": "formalMemoryExportJobNotFound"},
        )
    if job.get("status") != "expired" and (is_data_export_job_expired(job) or (
        job.get("status") == "ready" and not formal_export_current(store, context, job.get("manifest"))
    )):
        expired = store.expire_data_export_job(
            job_id,
            owner_user_id=context.owner_subject_id,
            updated_at=datetime.now(timezone.utc).isoformat(),
        )
        job = expired.get("job") or job
        if job.get("status") == "expired":
            # Keep the revocation even when the download is rejected with 409.
            request.state.commit_security_attempt = True
    return job


@app.post(
    "/v2/vaults/{vault_id}/memory-exports/jobs",
    status_code=202,
    include_in_schema=False,
)
def create_formal_memory_markdown_export_job(
    request: Request,
    vault_id: str,
    payload: Dict[str, Any],
    background_tasks: BackgroundTasks,
) -> Dict[str, Any]:
    unsupported = set(payload).difference({"requestKey", "exportType"})
    if unsupported or payload.get("exportType", FORMAL_MEMORY_MARKDOWN_EXPORT_TYPE) != FORMAL_MEMORY_MARKDOWN_EXPORT_TYPE:
        raise HTTPException(
            status_code=400,
            detail={"code": "formalMemoryExportJobInvalid"},
        )
    context = _formal_memory_markdown_export_context(request, vault_id=vault_id)
    _active_data_export_user_or_raise(context.owner_subject_id)
    try:
        record = create_data_export_job_record(
            owner_user_id=context.owner_subject_id,
            request_key=payload.get("requestKey"),
            export_type=FORMAL_MEMORY_MARKDOWN_EXPORT_TYPE,
            scope_id=context.vault_id,
        )
    except DataExportJobError as exc:
        raise HTTPException(
            status_code=400,
            detail={"code": "formalMemoryExportJobInvalid", "message": str(exc)},
        ) from exc
    result = store.create_data_export_job(record)
    job = result["job"]
    if job.get("status") == "ready":
        job = _load_formal_memory_markdown_job_or_raise(str(job["id"]), context=context, request=request)
    if job.get("status") == "queued":
        background_tasks.add_task(
            _materialize_formal_memory_markdown_job,
            str(job["id"]),
            context,
        )
    return public_data_export_job(job)


@app.get(
    "/v2/vaults/{vault_id}/memory-exports/jobs/{job_id}",
    include_in_schema=False,
)
def read_formal_memory_markdown_export_job(
    request: Request,
    vault_id: str,
    job_id: str,
) -> Dict[str, Any]:
    context = _formal_memory_markdown_export_context(request, vault_id=vault_id)
    job = _load_formal_memory_markdown_job_or_raise(job_id, context=context, request=request)
    return public_data_export_job(job)


@app.post(
    "/v2/vaults/{vault_id}/memory-exports/jobs/{job_id}/retry",
    status_code=202,
    include_in_schema=False,
)
def retry_formal_memory_markdown_export_job(
    request: Request,
    vault_id: str,
    job_id: str,
    background_tasks: BackgroundTasks,
) -> Dict[str, Any]:
    context = _formal_memory_markdown_export_context(request, vault_id=vault_id)
    _active_data_export_user_or_raise(context.owner_subject_id)
    current = _load_formal_memory_markdown_job_or_raise(job_id, context=context, request=request)
    if current.get("status") == "expired":
        raise HTTPException(
            status_code=409,
            detail={"code": "formalMemoryExportJobExpired"},
        )
    result = store.retry_data_export_job(
        job_id,
        owner_user_id=context.owner_subject_id,
        updated_at=datetime.now(timezone.utc).isoformat(),
    )
    job = result.get("job")
    if job is None:
        raise HTTPException(status_code=404, detail={"code": "formalMemoryExportJobNotFound"})
    if result.get("outcome") == "queued":
        background_tasks.add_task(_materialize_formal_memory_markdown_job, job_id, context)
    elif job.get("status") != "failed":
        raise HTTPException(
            status_code=409,
            detail={"code": "formalMemoryExportJobNotRetryable", "status": job.get("status")},
        )
    return public_data_export_job(job)


@app.post(
    "/v2/vaults/{vault_id}/memory-exports/jobs/{job_id}/cancel",
    include_in_schema=False,
)
def cancel_formal_memory_markdown_export_job(
    request: Request,
    vault_id: str,
    job_id: str,
) -> Dict[str, Any]:
    context = _formal_memory_markdown_export_context(request, vault_id=vault_id)
    _load_formal_memory_markdown_job_or_raise(job_id, context=context, request=request)
    result = store.cancel_data_export_job(
        job_id,
        owner_user_id=context.owner_subject_id,
        updated_at=datetime.now(timezone.utc).isoformat(),
    )
    job = result.get("job")
    if job is None:
        raise HTTPException(status_code=404, detail={"code": "formalMemoryExportJobNotFound"})
    return public_data_export_job(job)


@app.post(
    "/v2/vaults/{vault_id}/memory-exports/jobs/{job_id}/download-credential",
    include_in_schema=False,
)
def issue_formal_memory_markdown_download_credential(
    request: Request,
    vault_id: str,
    job_id: str,
) -> JSONResponse:
    context = _formal_memory_markdown_export_context(request, vault_id=vault_id)
    _active_data_export_user_or_raise(context.owner_subject_id)
    job = _load_formal_memory_markdown_job_or_raise(job_id, context=context, request=request)
    if job.get("status") != "ready":
        raise HTTPException(
            status_code=409,
            detail={"code": "formalMemoryExportJobNotReady", "status": job.get("status")},
        )
    try:
        credential = create_data_export_download_credential(
            job_id=job_id,
            owner_user_id=context.owner_subject_id,
            job_expires_at=job.get("expiresAt"),
        )
    except DataExportJobStateError as exc:
        raise HTTPException(
            status_code=409,
            detail={"code": "formalMemoryExportJobExpired"},
        ) from exc
    issued = store.issue_data_export_download_credential(
        job_id=job_id,
        owner_user_id=context.owner_subject_id,
        token_hash=str(credential["tokenHash"]),
        issued_at=str(credential["issuedAt"]),
        expires_at=str(credential["expiresAt"]),
    )
    if issued.get("outcome") != "issued":
        raise HTTPException(status_code=404, detail={"code": "formalMemoryExportJobNotFound"})
    return JSONResponse(
        content=public_data_export_download_credential(credential),
        headers={"Cache-Control": "no-store, private", "Pragma": "no-cache"},
    )


@app.get(
    "/v2/vaults/{vault_id}/memory-exports/jobs/{job_id}/download",
    include_in_schema=False,
)
def download_formal_memory_markdown_export(
    request: Request,
    vault_id: str,
    job_id: str,
) -> Response:
    context = _formal_memory_markdown_export_context(request, vault_id=vault_id)
    _active_data_export_user_or_raise(context.owner_subject_id)
    job = _load_formal_memory_markdown_job_or_raise(
        job_id,
        context=context,
        request=request,
        include_artifact=True,
    )
    if job.get("status") != "ready":
        raise HTTPException(
            status_code=409,
            detail={"code": "formalMemoryExportJobNotReady", "status": job.get("status")},
        )
    download_token = str(request.headers.get("x-dreamjourney-export-token") or "").strip()
    if not download_token.startswith("dec_") or len(download_token) > 128:
        raise HTTPException(
            status_code=401,
            detail={"code": "formalMemoryExportDownloadCredentialRequired"},
        )
    try:
        data, filename, content_hash = formal_memory_markdown_download(job)
    except FormalMemoryMarkdownExportError as exc:
        raise HTTPException(
            status_code=503,
            detail={"code": "formalMemoryExportArtifactUnavailable"},
        ) from exc
    consumed = store.consume_data_export_download_credential(
        job_id=job_id,
        owner_user_id=context.owner_subject_id,
        token_hash=hashlib.sha256(download_token.encode("utf-8")).hexdigest(),
        consumed_at=datetime.now(timezone.utc).isoformat(),
    )
    if consumed.get("outcome") != "consumed":
        raise HTTPException(
            status_code=401,
            detail={"code": "formalMemoryExportDownloadCredentialInvalid"},
        )
    if not formal_export_current(store, context, job.get("manifest")):
        store.expire_data_export_job(job_id, owner_user_id=context.owner_subject_id,
                                     updated_at=datetime.now(timezone.utc).isoformat())
        request.state.commit_security_attempt = True
        raise HTTPException(status_code=409, detail={"code": "formalMemoryExportChanged"})
    encoded_filename = quote(filename, safe="")
    return Response(
        content=data,
        headers={
            "Content-Type": FORMAL_MEMORY_MARKDOWN_MIME_TYPE,
            "Content-Disposition": (
                'attachment; filename="dreamjourney-formal-memory.md"; '
                f"filename*=UTF-8''{encoded_filename}"
            ),
            "Cache-Control": "no-store, private",
            "Pragma": "no-cache",
            "X-Content-SHA256": content_hash,
        },
    )


def _publication_owner_management_for_context(
    context: OwnerTruthCommandContext,
) -> JSONResponse:
    try:
        with store.request_unit_of_work(
            correlation_id=f"publication-owner-management-read:{context.vault_id}",
            command_id=None,
        ):
            summaries = PublicationAuthorityService(
                store.publication_authority_repository(),
                enabled=True,
            ).list_owner_publications(context=context)
    except PublicationAuthorityError as error:
        raise _publication_authority_http_error(error) from error
    return JSONResponse(
        content=_publication_owner_management_response(
            vault_id=context.vault_id,
            summaries=summaries,
        ),
        headers={"Cache-Control": "no-store"},
    )


def _publication_owner_version_audit_for_context(
    context: OwnerTruthCommandContext,
    *,
    publication_id: str,
) -> JSONResponse:
    try:
        with store.request_unit_of_work(
            correlation_id=(
                "publication-owner-version-audit:"
                f"{context.vault_id}:{publication_id}"
            ),
            command_id=None,
        ):
            summaries = PublicationAuthorityService(
                store.publication_authority_repository(),
                enabled=True,
            ).list_owner_publication_versions(
                context=context,
                publication_id=publication_id,
            )
    except PublicationAuthorityError as error:
        raise _publication_authority_http_error(error) from error
    return JSONResponse(
        content=_publication_owner_version_audit_response(
            vault_id=context.vault_id,
            publication_id=publication_id,
            summaries=summaries,
        ),
        headers={"Cache-Control": "no-store"},
    )


def _publication_create_draft_for_context(
    context: OwnerTruthCommandContext,
    payload: Dict[str, Any],
) -> JSONResponse:
    try:
        command = _publication_authority_draft_command(payload)
        with store.request_unit_of_work(
            correlation_id=(
                "publication-authority-draft:"
                f"{context.vault_id}:{command.memory_version_id}"
            ),
            command_id=command.command_id,
        ):
            result = PublicationAuthorityService(
                store.publication_authority_repository(),
                enabled=True,
            ).create_draft(context=context, command=command)
    except PublicationAuthorityError as error:
        raise _publication_authority_http_error(error) from error
    return JSONResponse(
        status_code=201 if result.outcome == "created" else 200,
        content=_publication_authority_draft_response(
            vault_id=context.vault_id,
            result=result,
        ),
        headers={"Cache-Control": "no-store"},
    )


def _publication_create_revision_draft_for_context(
    context: OwnerTruthCommandContext,
    *,
    publication_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    try:
        command = _publication_authority_revision_draft_command(
            payload,
            publication_id=publication_id,
        )
        with store.request_unit_of_work(
            correlation_id=(
                "publication-authority-revision-draft:"
                f"{context.vault_id}:{publication_id}:"
                f"{command.expected_publication_version}"
            ),
            command_id=command.command_id,
        ):
            result = PublicationAuthorityService(
                store.publication_authority_repository(),
                enabled=True,
            ).create_revision_draft(context=context, command=command)
    except PublicationAuthorityError as error:
        raise _publication_authority_http_error(error) from error
    return JSONResponse(
        status_code=201 if result.outcome == "created" else 200,
        content=_publication_authority_draft_response(
            vault_id=context.vault_id,
            result=result,
        ),
        headers={"Cache-Control": "no-store"},
    )


def _publication_confirm_draft_for_context(
    context: OwnerTruthCommandContext,
    *,
    draft_id: str,
    publication_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    try:
        command = _publication_authority_confirm_command(
            payload,
            publication_id=publication_id,
            draft_id=draft_id,
        )
        with store.request_unit_of_work(
            correlation_id=(
                "publication-authority-confirm:"
                f"{context.vault_id}:{command.publication_id}:{command.draft_id}"
            ),
            command_id=command.command_id,
        ):
            result = PublicationAuthorityService(
                store.publication_authority_repository(),
                enabled=True,
            ).confirm_draft(context=context, command=command)
    except PublicationAuthorityError as error:
        raise _publication_authority_http_error(error) from error
    return JSONResponse(
        status_code=201 if result.outcome == "created" else 200,
        content=_publication_authority_confirm_response(
            vault_id=context.vault_id,
            result=result,
        ),
        headers={"Cache-Control": "no-store"},
    )


def _publication_lifecycle_for_context(
    context: OwnerTruthCommandContext,
    *,
    publication_id: str,
    action: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    try:
        command = _publication_lifecycle_command(
            payload,
            publication_id=publication_id,
            action=action,
        )
        with store.request_unit_of_work(
            correlation_id=(
                f"publication-lifecycle-{action}:"
                f"{context.vault_id}:{publication_id}"
            ),
            command_id=command.command_id,
        ):
            result = PublicationLifecycleExecutionService(
                store.publication_lifecycle_execution_repository(),
                enabled=True,
            ).execute(context=context, command=command)
    except PublicationLifecycleExecutionError as error:
        raise _publication_lifecycle_http_error(error) from error
    result = _materialize_publication_lifecycle_external_cleanup(result)
    return JSONResponse(
        content=_publication_lifecycle_response(result),
        headers={"Cache-Control": "no-store"},
    )


def _publication_issue_grant_for_context(
    context: OwnerTruthCommandContext,
    payload: Dict[str, Any],
    *,
    product_contract: bool = False,
) -> JSONResponse:
    try:
        command = (
            _publication_registered_grant_issue_command(context, payload)
            if product_contract
            else _publication_grant_issue_command(payload)
        )
        with store.request_unit_of_work(
            correlation_id=(
                "publication-share-grant-issue:"
                f"{context.vault_id}:{command.publication_id}"
            ),
            command_id=command.command_id,
        ):
            result = PublicationVisitorAccessService(
                store.publication_visitor_access_repository(),
                eligibility_resolver=PUBLICATION_VISITOR_ELIGIBILITY_RESOLVER,
                enabled=True,
            ).issue_grant(context=context, command=command)
    except PublicationVisitorAccessError as error:
        raise _publication_visitor_access_http_error(error) from error
    return JSONResponse(
        status_code=201 if result.outcome == "created" else 200,
        content=_publication_grant_issue_response(
            vault_id=context.vault_id,
            result=result,
            product_contract=product_contract,
        ),
        headers={"Cache-Control": "no-store"},
    )


def _publication_list_grants_for_context(
    context: OwnerTruthCommandContext,
    *,
    product_contract: bool = False,
) -> JSONResponse:
    try:
        with store.request_unit_of_work(
            correlation_id=f"publication-owner-grant-list:{context.vault_id}",
            command_id=None,
        ):
            summaries = PublicationVisitorAccessService(
                store.publication_visitor_access_repository(),
                eligibility_resolver=PUBLICATION_VISITOR_ELIGIBILITY_RESOLVER,
                enabled=True,
            ).list_owner_grants(context=context)
    except PublicationVisitorAccessError as error:
        raise _publication_visitor_access_http_error(error) from error
    return JSONResponse(
        content=_publication_owner_grant_list_response(
            vault_id=context.vault_id,
            summaries=summaries,
            product_contract=product_contract,
        ),
        headers={"Cache-Control": "no-store"},
    )


def _publication_revoke_grant_for_context(
    context: OwnerTruthCommandContext,
    *,
    grant_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    try:
        command = _publication_grant_revoke_command(payload, grant_id=grant_id)
        with store.request_unit_of_work(
            correlation_id=(
                "publication-share-grant-revoke:"
                f"{context.vault_id}:{command.grant_id}"
            ),
            command_id=command.command_id,
        ):
            result = PublicationVisitorAccessService(
                store.publication_visitor_access_repository(),
                eligibility_resolver=PUBLICATION_VISITOR_ELIGIBILITY_RESOLVER,
                enabled=True,
            ).revoke_grant(context=context, command=command)
    except PublicationVisitorAccessError as error:
        raise _publication_visitor_access_http_error(error) from error
    return JSONResponse(
        content=_publication_grant_revoke_response(
            vault_id=context.vault_id,
            result=result,
        ),
        headers={"Cache-Control": "no-store"},
    )


def _publication_admit_visitor_for_subject(
    visitor_subject_id: str,
    *,
    grant_id: str,
    payload: Dict[str, Any],
    product_contract: bool = False,
) -> JSONResponse:
    try:
        command = (
            _publication_registered_visitor_session_command(payload)
            if product_contract
            else _publication_visitor_session_command(payload)
        )
        with store.request_unit_of_work(
            correlation_id=f"publication-visitor-session:{grant_id}",
            command_id=command.command_id,
        ):
            result = PublicationVisitorAccessService(
                store.publication_visitor_access_repository(),
                eligibility_resolver=PUBLICATION_VISITOR_ELIGIBILITY_RESOLVER,
                enabled=True,
            ).admit_visitor(
                visitor_subject_id=visitor_subject_id,
                grant_id=grant_id,
                command=command,
                product_contract=product_contract,
            )
    except PublicationVisitorAccessError as error:
        raise _publication_visitor_access_http_error(error) from error
    return JSONResponse(
        status_code=201 if result.outcome == "created" else 200,
        content=_publication_visitor_admission_response(
            result,
            product_contract=product_contract,
        ),
        headers={"Cache-Control": "no-store"},
    )


def _publication_list_invitations_for_subject(
    visitor_subject_id: str,
) -> JSONResponse:
    try:
        with store.request_unit_of_work(
            correlation_id="publication-visitor-invitation-list",
            command_id=None,
        ):
            summaries = PublicationVisitorAccessService(
                store.publication_visitor_access_repository(),
                eligibility_resolver=PUBLICATION_VISITOR_ELIGIBILITY_RESOLVER,
                enabled=True,
            ).list_recipient_invitations(visitor_subject_id=visitor_subject_id)
    except PublicationVisitorAccessError as error:
        raise _publication_visitor_access_http_error(error) from error
    return JSONResponse(
        content=_publication_visitor_invitation_list_response(summaries),
        headers={"Cache-Control": "no-store"},
    )


def _publication_read_projection_for_subject(
    visitor_subject_id: str,
    *,
    session_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    try:
        value = _publication_visitor_reader_payload(payload, allow_question=False)
        with store.request_unit_of_work(
            correlation_id=f"publication-visitor-projection-read:{session_id}",
            command_id=None,
        ):
            result = PublicationVisitorReaderService(
                store.publication_visitor_access_repository(),
                eligibility_resolver=PUBLICATION_VISITOR_ELIGIBILITY_RESOLVER,
                enabled=True,
            ).read_projection(
                visitor_subject_id=visitor_subject_id,
                session_id=session_id,
                session_credential=str(value.get("sessionCredential") or ""),
            )
    except PublicationVisitorAccessError as error:
        raise _publication_visitor_access_http_error(error) from error
    return JSONResponse(content=result.payload(), headers={"Cache-Control": "no-store"})


def _publication_answer_for_subject(
    visitor_subject_id: str,
    *,
    session_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    try:
        value = _publication_visitor_reader_payload(payload, allow_question=True)
        with store.request_unit_of_work(
            correlation_id=f"publication-visitor-answer:{session_id}",
            command_id=None,
        ):
            result = PublicationVisitorReaderService(
                store.publication_visitor_access_repository(),
                eligibility_resolver=PUBLICATION_VISITOR_ELIGIBILITY_RESOLVER,
                enabled=True,
            ).answer(
                visitor_subject_id=visitor_subject_id,
                session_id=session_id,
                session_credential=str(value.get("sessionCredential") or ""),
                question=str(value.get("question") or ""),
            )
    except PublicationVisitorAccessError as error:
        raise _publication_visitor_access_http_error(error) from error
    return JSONResponse(content=result.payload(), headers={"Cache-Control": "no-store"})


@app.get(
    "/v2/vaults/{vault_id}/publications",
    include_in_schema=False,
)
def list_publications(request: Request, vault_id: str) -> JSONResponse:
    context = _publication_formal_owner_context(
        request,
        vault_id=vault_id,
        feature="publication",
    )
    return _publication_owner_management_for_context(context)


@app.get(
    "/v2/vaults/{vault_id}/publications/{publication_id}/versions",
    include_in_schema=False,
)
def list_publication_versions(
    request: Request,
    vault_id: str,
    publication_id: str,
) -> JSONResponse:
    context = _publication_formal_owner_context(
        request,
        vault_id=vault_id,
        feature="publication",
    )
    return _publication_owner_version_audit_for_context(
        context,
        publication_id=publication_id,
    )


@app.post(
    "/v2/vaults/{vault_id}/publication-drafts",
    include_in_schema=False,
)
def create_publication_draft(
    request: Request,
    vault_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    context = _publication_formal_owner_context(
        request,
        vault_id=vault_id,
        feature="publication",
    )
    return _publication_create_draft_for_context(context, payload)


@app.post(
    "/v2/vaults/{vault_id}/publications/{publication_id}/drafts",
    include_in_schema=False,
)
def create_publication_revision_draft(
    request: Request,
    vault_id: str,
    publication_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    context = _publication_formal_owner_context(
        request,
        vault_id=vault_id,
        feature="publication",
    )
    return _publication_create_revision_draft_for_context(
        context,
        publication_id=publication_id,
        payload=payload,
    )


@app.post(
    "/v2/vaults/{vault_id}/publication-drafts/{draft_id}/confirm/{publication_id}",
    include_in_schema=False,
)
def confirm_publication_draft(
    request: Request,
    vault_id: str,
    draft_id: str,
    publication_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    context = _publication_formal_owner_context(
        request,
        vault_id=vault_id,
        feature="publication",
    )
    return _publication_confirm_draft_for_context(
        context,
        draft_id=draft_id,
        publication_id=publication_id,
        payload=payload,
    )


@app.post(
    "/v2/vaults/{vault_id}/publications/{publication_id}/withdraw",
    include_in_schema=False,
)
def withdraw_publication(
    request: Request,
    vault_id: str,
    publication_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    context = _publication_formal_owner_context(
        request,
        vault_id=vault_id,
        feature="publication",
    )
    return _publication_lifecycle_for_context(
        context,
        publication_id=publication_id,
        action="withdraw",
        payload=payload,
    )


@app.post(
    "/v2/vaults/{vault_id}/publications/{publication_id}/suspend",
    include_in_schema=False,
)
def suspend_publication(
    request: Request,
    vault_id: str,
    publication_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    context = _publication_formal_owner_context(
        request,
        vault_id=vault_id,
        feature="publication",
    )
    return _publication_lifecycle_for_context(
        context,
        publication_id=publication_id,
        action="suspend",
        payload=payload,
    )


@app.get(
    "/v2/vaults/{vault_id}/publication-grants",
    include_in_schema=False,
)
def list_publication_grants(
    request: Request,
    vault_id: str,
) -> JSONResponse:
    context = _publication_formal_owner_context(
        request,
        vault_id=vault_id,
        feature="publicationGrantManagement",
    )
    return _publication_list_grants_for_context(context, product_contract=True)


@app.post(
    "/v2/vaults/{vault_id}/publication-grants",
    include_in_schema=False,
)
def issue_publication_grant(
    request: Request,
    vault_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    context = _publication_formal_owner_context(
        request,
        vault_id=vault_id,
        feature="publicationGrantManagement",
    )
    return _publication_issue_grant_for_context(
        context,
        payload,
        product_contract=True,
    )


@app.post(
    "/v2/vaults/{vault_id}/publication-grants/{grant_id}/revoke",
    include_in_schema=False,
)
def revoke_publication_grant(
    request: Request,
    vault_id: str,
    grant_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    context = _publication_formal_owner_context(
        request,
        vault_id=vault_id,
        feature="publicationGrantManagement",
    )
    return _publication_revoke_grant_for_context(
        context,
        grant_id=grant_id,
        payload=payload,
    )


@app.post(
    "/v2/publication-grants/{grant_id}/sessions",
    include_in_schema=False,
)
def admit_publication_visitor(
    request: Request,
    grant_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    return _publication_admit_visitor_for_subject(
        _publication_formal_visitor_subject(request),
        grant_id=grant_id,
        payload=payload,
        product_contract=True,
    )


@app.get(
    "/v2/publication-invitations",
    include_in_schema=False,
)
def list_publication_visitor_invitations(request: Request) -> JSONResponse:
    return _publication_list_invitations_for_subject(
        _publication_formal_visitor_subject(request)
    )


@app.post(
    "/v2/publication-sessions/{session_id}/projection",
    include_in_schema=False,
)
def read_publication_projection(
    request: Request,
    session_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    return _publication_read_projection_for_subject(
        _publication_formal_visitor_subject(request),
        session_id=session_id,
        payload=payload,
    )


@app.post(
    "/v2/publication-sessions/{session_id}/answers",
    include_in_schema=False,
)
def answer_publication_question(
    request: Request,
    session_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    return _publication_answer_for_subject(
        _publication_formal_visitor_subject(request),
        session_id=session_id,
        payload=payload,
    )


@app.get(
    "/v2/internal/owner-authority/vaults/{vault_id}/publications",
    include_in_schema=False,
)
def list_publication_owner_management(
    request: Request,
    vault_id: str,
) -> JSONResponse:
    """Read QA-only owner summaries without consulting private Memory content."""

    try:
        context = _publication_authority_context(request, vault_id=vault_id)
        with store.request_unit_of_work(
            correlation_id=f"publication-owner-management-read:{context.vault_id}",
            command_id=None,
        ):
            summaries = PublicationAuthorityService(
                store.publication_authority_repository(),
                enabled=True,
            ).list_owner_publications(context=context)
    except HTTPException:
        raise
    except PublicationAuthorityError as error:
        raise _publication_authority_http_error(error) from error
    return JSONResponse(
        content=_publication_owner_management_response(vault_id=vault_id, summaries=summaries),
        headers={"Cache-Control": "no-store"},
    )


@app.get(
    "/v2/internal/owner-authority/vaults/{vault_id}/publications/{publication_id}/versions",
    include_in_schema=False,
)
def list_publication_owner_version_audit(
    request: Request,
    vault_id: str,
    publication_id: str,
) -> JSONResponse:
    context = _publication_authority_context(request, vault_id=vault_id)
    return _publication_owner_version_audit_for_context(
        context,
        publication_id=publication_id,
    )


@app.post(
    "/v2/internal/owner-authority/vaults/{vault_id}/drafts",
    include_in_schema=False,
)
def create_publication_authority_draft(
    request: Request,
    vault_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """Create a QA-only draft from one active, confirmed MemoryVersion."""

    try:
        context = _publication_authority_context(request, vault_id=vault_id)
        command = _publication_authority_draft_command(payload)
        with store.request_unit_of_work(
            correlation_id=(
                "publication-authority-draft:"
                f"{context.vault_id}:{command.memory_version_id}"
            ),
            command_id=command.command_id,
        ):
            result = PublicationAuthorityService(
                store.publication_authority_repository(),
                enabled=True,
            ).create_draft(context=context, command=command)
    except HTTPException:
        raise
    except PublicationAuthorityError as error:
        raise _publication_authority_http_error(error) from error
    return JSONResponse(
        status_code=201 if result.outcome == "created" else 200,
        content=_publication_authority_draft_response(vault_id=vault_id, result=result),
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/internal/owner-authority/vaults/{vault_id}/publications/{publication_id}/drafts",
    include_in_schema=False,
)
def create_publication_authority_revision_draft(
    request: Request,
    vault_id: str,
    publication_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    context = _publication_authority_context(request, vault_id=vault_id)
    return _publication_create_revision_draft_for_context(
        context,
        publication_id=publication_id,
        payload=payload,
    )


@app.post(
    "/v2/internal/owner-authority/vaults/{vault_id}/drafts/{draft_id}/confirm/{record_id}",
    include_in_schema=False,
)
def confirm_publication_authority_draft(
    request: Request,
    vault_id: str,
    draft_id: str,
    record_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """Second Owner confirmation creates one immutable public projection."""

    try:
        context = _publication_authority_context(request, vault_id=vault_id)
        command = _publication_authority_confirm_command(
            payload,
            publication_id=record_id,
            draft_id=draft_id,
        )
        with store.request_unit_of_work(
            correlation_id=(
                "publication-authority-confirm:"
                f"{context.vault_id}:{command.publication_id}:{command.draft_id}"
            ),
            command_id=command.command_id,
        ):
            result = PublicationAuthorityService(
                store.publication_authority_repository(),
                enabled=True,
            ).confirm_draft(context=context, command=command)
    except HTTPException:
        raise
    except PublicationAuthorityError as error:
        raise _publication_authority_http_error(error) from error
    return JSONResponse(
        status_code=201 if result.outcome == "created" else 200,
        content=_publication_authority_confirm_response(vault_id=vault_id, result=result),
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/internal/publication-lifecycle/vaults/{vault_id}/publications/{publication_id}/withdraw",
    include_in_schema=False,
)
def withdraw_publication_lifecycle(
    request: Request,
    vault_id: str,
    publication_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """QA-only Owner withdrawal: deny local access before any external cleanup."""

    try:
        context = _publication_lifecycle_context(request, vault_id=vault_id)
        command = _publication_lifecycle_command(
            payload,
            publication_id=publication_id,
            action="withdraw",
        )
        with store.request_unit_of_work(
            correlation_id=f"publication-lifecycle-withdraw:{vault_id}:{publication_id}",
            command_id=command.command_id,
        ):
            result = PublicationLifecycleExecutionService(
                store.publication_lifecycle_execution_repository(),
                enabled=True,
            ).execute(context=context, command=command)
    except HTTPException:
        raise
    except PublicationLifecycleExecutionError as error:
        raise _publication_lifecycle_http_error(error) from error
    result = _materialize_publication_lifecycle_external_cleanup(result)
    return JSONResponse(
        content=_publication_lifecycle_response(result),
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/internal/publication-lifecycle/vaults/{vault_id}/publications/{publication_id}/suspend",
    include_in_schema=False,
)
def suspend_publication_lifecycle(
    request: Request,
    vault_id: str,
    publication_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """QA-only third-party objection hold; it cannot restore a publication."""

    try:
        context = _publication_lifecycle_context(request, vault_id=vault_id)
        command = _publication_lifecycle_command(
            payload,
            publication_id=publication_id,
            action="suspend",
        )
        with store.request_unit_of_work(
            correlation_id=f"publication-lifecycle-suspend:{vault_id}:{publication_id}",
            command_id=command.command_id,
        ):
            result = PublicationLifecycleExecutionService(
                store.publication_lifecycle_execution_repository(),
                enabled=True,
            ).execute(context=context, command=command)
    except HTTPException:
        raise
    except PublicationLifecycleExecutionError as error:
        raise _publication_lifecycle_http_error(error) from error
    result = _materialize_publication_lifecycle_external_cleanup(result)
    return JSONResponse(
        content=_publication_lifecycle_response(result),
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/internal/publication-access/vaults/{vault_id}/grants",
    include_in_schema=False,
)
def issue_publication_share_grant(
    request: Request,
    vault_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """Issue one QA-only, version-scoped ShareGrant for an authenticated Visitor."""

    try:
        owner_subject_id = _require_publication_visitor_access_qa(request)
        context = OwnerTruthCommandContext(
            vault_id=vault_id,
            owner_subject_id=owner_subject_id,
            actor_subject_id=owner_subject_id,
        )
        command = _publication_grant_issue_command(payload)
        with store.request_unit_of_work(
            correlation_id=f"publication-share-grant-issue:{vault_id}:{command.publication_id}",
            command_id=command.command_id,
        ):
            result = PublicationVisitorAccessService(
                store.publication_visitor_access_repository(),
                eligibility_resolver=PUBLICATION_VISITOR_ELIGIBILITY_RESOLVER,
                enabled=True,
            ).issue_grant(context=context, command=command)
    except HTTPException:
        raise
    except PublicationVisitorAccessError as error:
        raise _publication_visitor_access_http_error(error) from error
    return JSONResponse(
        status_code=201 if result.outcome == "created" else 200,
        content=_publication_grant_issue_response(vault_id=vault_id, result=result),
        headers={"Cache-Control": "no-store"},
    )


@app.get(
    "/v2/internal/publication-access/vaults/{vault_id}/grants",
    include_in_schema=False,
)
def list_publication_owner_grants(
    request: Request,
    vault_id: str,
) -> JSONResponse:
    """Read QA-only ShareGrant lifecycle summaries for one authenticated Owner."""

    try:
        owner_subject_id = _require_publication_visitor_access_qa(request)
        context = OwnerTruthCommandContext(
            vault_id=vault_id,
            owner_subject_id=owner_subject_id,
            actor_subject_id=owner_subject_id,
        )
        with store.request_unit_of_work(
            correlation_id=f"publication-owner-grant-list:{vault_id}",
            command_id=None,
        ):
            summaries = PublicationVisitorAccessService(
                store.publication_visitor_access_repository(),
                eligibility_resolver=PUBLICATION_VISITOR_ELIGIBILITY_RESOLVER,
                enabled=True,
            ).list_owner_grants(context=context)
    except HTTPException:
        raise
    except PublicationVisitorAccessError as error:
        raise _publication_visitor_access_http_error(error) from error
    return JSONResponse(
        content=_publication_owner_grant_list_response(vault_id=vault_id, summaries=summaries),
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/internal/publication-access/vaults/{vault_id}/grants/{grant_id}/revoke",
    include_in_schema=False,
)
def revoke_publication_share_grant(
    request: Request,
    vault_id: str,
    grant_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """Revoke one ShareGrant and atomically close its active Visitor sessions."""

    try:
        owner_subject_id = _require_publication_visitor_access_qa(request)
        context = OwnerTruthCommandContext(
            vault_id=vault_id,
            owner_subject_id=owner_subject_id,
            actor_subject_id=owner_subject_id,
        )
        command = _publication_grant_revoke_command(payload, grant_id=grant_id)
        with store.request_unit_of_work(
            correlation_id=f"publication-share-grant-revoke:{vault_id}:{command.grant_id}",
            command_id=command.command_id,
        ):
            result = PublicationVisitorAccessService(
                store.publication_visitor_access_repository(),
                eligibility_resolver=PUBLICATION_VISITOR_ELIGIBILITY_RESOLVER,
                enabled=True,
            ).revoke_grant(context=context, command=command)
    except HTTPException:
        raise
    except PublicationVisitorAccessError as error:
        raise _publication_visitor_access_http_error(error) from error
    return JSONResponse(
        status_code=200,
        content=_publication_grant_revoke_response(vault_id=vault_id, result=result),
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/internal/publication-access/grants/{grant_id}/sessions",
    include_in_schema=False,
)
def admit_publication_visitor_session(
    request: Request,
    grant_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """Admit a verified adult Visitor to a version-scoped QA session only."""

    try:
        visitor_subject_id = _require_publication_visitor_access_qa(request)
        command = _publication_visitor_session_command(payload)
        with store.request_unit_of_work(
            correlation_id=f"publication-visitor-session:{grant_id}",
            command_id=command.command_id,
        ):
            result = PublicationVisitorAccessService(
                store.publication_visitor_access_repository(),
                eligibility_resolver=PUBLICATION_VISITOR_ELIGIBILITY_RESOLVER,
                enabled=True,
            ).admit_visitor(
                visitor_subject_id=visitor_subject_id,
                grant_id=grant_id,
                command=command,
            )
    except HTTPException:
        raise
    except PublicationVisitorAccessError as error:
        raise _publication_visitor_access_http_error(error) from error
    return JSONResponse(
        status_code=201 if result.outcome == "created" else 200,
        content=_publication_visitor_admission_response(result),
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/internal/publication-access/sessions/{session_id}/projection",
    include_in_schema=False,
)
def read_publication_visitor_projection(
    request: Request,
    session_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """Read only the immutable public projection bound to one QA Visitor session."""

    try:
        visitor_subject_id = _require_publication_visitor_access_qa(request)
        value = _publication_visitor_reader_payload(payload, allow_question=False)
        with store.request_unit_of_work(
            correlation_id=f"publication-visitor-projection-read:{session_id}",
            command_id=None,
        ):
            result = PublicationVisitorReaderService(
                store.publication_visitor_access_repository(),
                eligibility_resolver=PUBLICATION_VISITOR_ELIGIBILITY_RESOLVER,
                enabled=True,
            ).read_projection(
                visitor_subject_id=visitor_subject_id,
                session_id=session_id,
                session_credential=str(value.get("sessionCredential") or ""),
            )
    except HTTPException:
        raise
    except PublicationVisitorAccessError as error:
        raise _publication_visitor_access_http_error(error) from error
    return JSONResponse(content=result.payload(), headers={"Cache-Control": "no-store"})


@app.post(
    "/v2/internal/publication-access/sessions/{session_id}/answers",
    include_in_schema=False,
)
def answer_publication_visitor_question(
    request: Request,
    session_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """Return a deterministic public-only excerpt or an explicit unknown answer."""

    try:
        visitor_subject_id = _require_publication_visitor_access_qa(request)
        value = _publication_visitor_reader_payload(payload, allow_question=True)
        with store.request_unit_of_work(
            correlation_id=f"publication-visitor-answer:{session_id}",
            command_id=None,
        ):
            result = PublicationVisitorReaderService(
                store.publication_visitor_access_repository(),
                eligibility_resolver=PUBLICATION_VISITOR_ELIGIBILITY_RESOLVER,
                enabled=True,
            ).answer(
                visitor_subject_id=visitor_subject_id,
                session_id=session_id,
                session_credential=str(value.get("sessionCredential") or ""),
                question=str(value.get("question") or ""),
            )
    except HTTPException:
        raise
    except PublicationVisitorAccessError as error:
        raise _publication_visitor_access_http_error(error) from error
    return JSONResponse(content=result.payload(), headers={"Cache-Control": "no-store"})


@app.post(
    "/v2/vaults/{vault_id}/family-contribution-grants",
    include_in_schema=False,
)
def create_owner_truth_family_contribution_grant(
    request: Request,
    vault_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """QA-only Owner grant for one accepted family member to submit static text."""

    try:
        owner_subject_id = _require_owner_truth_family_contribution_qa(request)
        context = OwnerTruthCommandContext(
            vault_id=vault_id,
            owner_subject_id=owner_subject_id,
            actor_subject_id=owner_subject_id,
        )
        command = CreateFamilyContributionGrantCommand(
            command_id=str(payload.get("commandId") or ""),
            relationship_id=str(payload.get("relationshipId") or ""),
            contributor_subject_id=str(payload.get("contributorSubjectId") or ""),
        )
        result = OwnerTruthFamilyContributionService(store).create_grant(
            command=command,
            context=context,
        )
    except OwnerTruthContractError as error:
        raise _owner_truth_family_contribution_http_error(error) from error
    return JSONResponse(
        status_code=201 if result.outcome == "created" else 200,
        content=result.public_contract(),
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/vaults/{vault_id}/family-contribution-grants/{grant_id}/revoke",
    include_in_schema=False,
)
def revoke_owner_truth_family_contribution_grant(
    request: Request,
    vault_id: str,
    grant_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """QA-only Owner revocation; it cannot remove an already contributed Source."""

    try:
        owner_subject_id = _require_owner_truth_family_contribution_qa(request)
        context = OwnerTruthCommandContext(
            vault_id=vault_id,
            owner_subject_id=owner_subject_id,
            actor_subject_id=owner_subject_id,
        )
        command = RevokeFamilyContributionGrantCommand(
            command_id=str(payload.get("commandId") or ""),
            grant_id=grant_id,
            expected_version=payload.get("expectedVersion"),
            reason=str(payload.get("reason") or "ownerRequested"),
        )
        result = OwnerTruthFamilyContributionService(store).revoke_grant(
            command=command,
            context=context,
        )
    except OwnerTruthContractError as error:
        raise _owner_truth_family_contribution_http_error(error) from error
    return JSONResponse(
        status_code=200,
        content=result.public_contract(),
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/vaults/{vault_id}/family-contribution-grants/{grant_id}/sources",
    include_in_schema=False,
)
def submit_owner_truth_family_contribution_source(
    request: Request,
    vault_id: str,
    grant_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """QA-only contributor write. It does not expose any Vault read endpoint."""

    try:
        actor_subject_id = _require_owner_truth_family_contribution_qa(request)
        service = OwnerTruthFamilyContributionService(store)
        context = service.contributor_context(
            vault_id=vault_id,
            grant_id=grant_id,
            actor_subject_id=actor_subject_id,
        )
        command = SubmitFamilyContributionTextCommand(
            grant_id=grant_id,
            expected_grant_version=payload.get("expectedGrantVersion"),
            source_command_id=str(payload.get("sourceCommandId") or ""),
            source_id=str(payload.get("sourceId") or ""),
            text=str(payload.get("text") or ""),
        )
        result = service.submit_text_source(command=command, context=context)
    except OwnerTruthContractError as error:
        raise _owner_truth_family_contribution_http_error(error) from error
    return JSONResponse(
        status_code=201 if result.source.outcome == "created" else 200,
        content=result.public_contract(),
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/vaults/{vault_id}/family-contribution/grants",
    include_in_schema=False,
)
def create_owner_truth_family_contribution_product_grant(
    request: Request,
    vault_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """Closed-pilot Owner grant for one static, non-readable family contribution."""

    try:
        context = _owner_truth_family_contribution_product_context(
            request,
            vault_id=vault_id,
        )
        command = CreateFamilyContributionGrantCommand(
            command_id=str(payload.get("commandId") or ""),
            relationship_id=str(payload.get("relationshipId") or ""),
            contributor_subject_id=str(payload.get("contributorSubjectId") or ""),
        )
        result = OwnerTruthFamilyContributionService(store).create_grant(
            command=command,
            context=context,
        )
    except OwnerTruthContractError as error:
        raise _owner_truth_family_contribution_http_error(error) from error
    return JSONResponse(
        status_code=201 if result.outcome == "created" else 200,
        content=result.public_contract(),
        headers={"Cache-Control": "no-store"},
    )


@app.get(
    "/v2/vaults/{vault_id}/family-contribution/grants",
    include_in_schema=False,
)
def list_owner_truth_family_contribution_product_grants(
    request: Request,
    vault_id: str,
) -> JSONResponse:
    context = _owner_truth_family_contribution_product_context(
        request,
        vault_id=vault_id,
    )
    grants = [
        item
        for item in OwnerTruthFamilyContributionService(store).list_grants(
            owner_subject_id=context.owner_subject_id,
        )
        if item["vaultId"] == vault_id
    ]
    return JSONResponse(
        content={
            "schemaVersion": "owner-truth-family-contribution-v1",
            "vaultId": vault_id,
            "grants": grants,
        },
        headers={"Cache-Control": "no-store"},
    )


@app.get(
    "/v2/family-contribution/grants",
    include_in_schema=False,
)
def list_contributor_family_contribution_product_grants(
    request: Request,
) -> JSONResponse:
    contributor_subject_id = _request_user_principal_id(request)
    if contributor_subject_id is None:
        raise HTTPException(
            status_code=401,
            detail={"code": "ownerTruthFamilyContributionUserSessionRequired"},
        )
    if not RELEASE_POLICY_SERVICE.authenticated_owner_feature_enabled(
        "ownerTruthFamilyContribution"
    ):
        raise HTTPException(
            status_code=404,
            detail={"code": "ownerTruthFamilyContributionUnavailable"},
        )
    grants = [
        item
        for item in OwnerTruthFamilyContributionService(store).list_grants(
            contributor_subject_id=contributor_subject_id,
        )
        if item["admissionMode"] in FAMILY_CONTRIBUTION_FORMAL_ADMISSION_MODES
    ]
    return JSONResponse(
        content={
            "schemaVersion": "owner-truth-family-contribution-v1",
            "grants": grants,
        },
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/vaults/{vault_id}/family-contribution/grants/{grant_id}/revoke",
    include_in_schema=False,
)
def revoke_owner_truth_family_contribution_product_grant(
    request: Request,
    vault_id: str,
    grant_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """Owner revocation; previously accepted source material remains immutable."""

    try:
        context = _owner_truth_family_contribution_product_context(
            request,
            vault_id=vault_id,
        )
        command = RevokeFamilyContributionGrantCommand(
            command_id=str(payload.get("commandId") or ""),
            grant_id=grant_id,
            expected_version=payload.get("expectedVersion"),
            reason=str(payload.get("reason") or "ownerRequested"),
        )
        result = OwnerTruthFamilyContributionService(store).revoke_grant(
            command=command,
            context=context,
        )
    except OwnerTruthContractError as error:
        raise _owner_truth_family_contribution_http_error(error) from error
    return JSONResponse(
        status_code=200,
        content=result.public_contract(),
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/vaults/{vault_id}/family-contribution/grants/{grant_id}/sources",
    include_in_schema=False,
)
def submit_owner_truth_family_contribution_product_source(
    request: Request,
    vault_id: str,
    grant_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """Compatibility alias which now creates inert material pending Owner review."""

    try:
        context = _owner_truth_family_contribution_product_contributor_context(
            request,
            vault_id=vault_id,
            grant_id=grant_id,
        )
        command = SubmitFamilyContributionForReviewCommand(
            command_id=str(payload.get("commandId") or payload.get("sourceCommandId") or ""),
            submission_id=str(payload.get("submissionId") or payload.get("sourceId") or ""),
            grant_id=grant_id,
            expected_grant_version=payload.get("expectedGrantVersion"),
            material_kind=str(payload.get("materialKind") or "text"),
            text=str(payload.get("text") or ""),
            source_object_id=str(payload.get("sourceObjectId") or "") or None,
        )
        result = OwnerTruthFamilyContributionService(store).submit_for_review(
            command=command,
            context=context,
            required_admission_mode=FAMILY_CONTRIBUTION_ADMISSION_FORMAL,
        )
    except OwnerTruthContractError as error:
        raise _owner_truth_family_contribution_http_error(error) from error
    return JSONResponse(
        status_code=202 if result.outcome == "pendingReview" else 200,
        content=result.public_contract(include_material=False),
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/vaults/{vault_id}/family-contribution/grants/{grant_id}/submissions",
    include_in_schema=False,
)
def submit_owner_truth_family_contribution_product_submission(
    request: Request,
    vault_id: str,
    grant_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    return submit_owner_truth_family_contribution_product_source(
        request,
        vault_id,
        grant_id,
        payload,
    )


@app.get(
    "/v2/vaults/{vault_id}/family-contribution/submissions",
    include_in_schema=False,
)
def list_owner_truth_family_contribution_product_submissions(
    request: Request,
    vault_id: str,
) -> JSONResponse:
    context = _owner_truth_family_contribution_product_context(
        request,
        vault_id=vault_id,
    )
    submissions = OwnerTruthFamilyContributionService(store).list_submissions_for_owner(
        context=context,
    )
    return JSONResponse(
        content={
            "schemaVersion": "owner-truth-family-contribution-v1",
            "vaultId": vault_id,
            "submissions": submissions,
        },
        headers={"Cache-Control": "no-store"},
    )


@app.get(
    "/v2/family-contribution/submissions",
    include_in_schema=False,
)
def list_contributor_family_contribution_product_submissions(
    request: Request,
) -> JSONResponse:
    contributor_subject_id = _request_user_principal_id(request)
    if contributor_subject_id is None:
        raise HTTPException(
            status_code=401,
            detail={"code": "ownerTruthFamilyContributionUserSessionRequired"},
        )
    if not RELEASE_POLICY_SERVICE.authenticated_owner_feature_enabled(
        "ownerTruthFamilyContribution"
    ):
        raise HTTPException(
            status_code=404,
            detail={"code": "ownerTruthFamilyContributionUnavailable"},
        )
    submissions = OwnerTruthFamilyContributionService(
        store
    ).list_submissions_for_contributor(
        contributor_subject_id=contributor_subject_id,
    )
    allowed_grant_ids = {
        item["grantId"]
        for item in OwnerTruthFamilyContributionService(store).list_grants(
            contributor_subject_id=contributor_subject_id,
        )
        if item["admissionMode"] in FAMILY_CONTRIBUTION_FORMAL_ADMISSION_MODES
    }
    return JSONResponse(
        content={
            "schemaVersion": "owner-truth-family-contribution-v1",
            "submissions": [
                item for item in submissions if item["grantId"] in allowed_grant_ids
            ],
        },
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/vaults/{vault_id}/family-contribution/submissions/{submission_id}/decisions",
    include_in_schema=False,
)
def review_owner_truth_family_contribution_product_submission(
    request: Request,
    vault_id: str,
    submission_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    try:
        context = _owner_truth_family_contribution_product_context(
            request,
            vault_id=vault_id,
        )
        command = ReviewFamilyContributionSubmissionCommand(
            command_id=str(payload.get("commandId") or ""),
            submission_id=submission_id,
            expected_version=payload.get("expectedVersion"),
            decision=str(payload.get("decision") or ""),
            reason=str(payload.get("reason") or "ownerReviewed"),
        )
        result = OwnerTruthFamilyContributionService(store).review_submission(
            command=command,
            context=context,
        )
    except OwnerTruthContractError as error:
        raise _owner_truth_family_contribution_http_error(error) from error

    processing = {"status": "notRequested"}
    if (
        command.decision == "accepted"
        and str(result.submission.get("materialKind") or "") == "image"
    ):
        source_object_id = str(result.submission.get("sourceObjectId") or "")
        try:
            source_object = (
                OWNER_TRUTH_FAMILY_CONTRIBUTION_MEDIA_INGESTION_SERVICE.get_source_object(
                    context=context,
                    source_object_id=source_object_id,
                )
            )
            queued = _queue_verified_owner_truth_media_processing(context, source_object)
            processing = {
                "status": str(queued.get("processingStatus") or "queued"),
                "sourceObjectId": source_object_id,
            }
        except (OwnerTruthMediaIngestionError, OwnerTruthMediaProcessingError):
            processing = {
                "status": "notQueued",
                "sourceObjectId": source_object_id,
                "retryable": True,
                "reason": "ownerTruthMediaProcessingUnavailable",
            }
    content = result.public_contract(include_material=True)
    content["mediaProcessing"] = processing
    if command.decision == "accepted" and processing["status"] != "notRequested":
        content["submission"]["handoff"] = {
            "status": (
                "mediaProcessingFailed"
                if processing["status"] == "notQueued"
                else "mediaProcessing"
            ),
            "sourceId": None,
            "candidateId": None,
            "memoryId": None,
            "memoryVersionId": None,
            "processingStatus": processing["status"],
            "retryable": bool(processing.get("retryable")),
        }
    return JSONResponse(
        content=content,
        headers={"Cache-Control": "no-store"},
    )


@app.get(
    "/v2/vaults/{vault_id}/family-contribution/submissions/{submission_id}/content",
    include_in_schema=False,
)
def read_owner_truth_family_contribution_product_submission_content(
    request: Request,
    vault_id: str,
    submission_id: str,
) -> Response:
    """Owner-only read of an image while reviewing a family contribution."""

    try:
        context = _owner_truth_family_contribution_product_context(
            request,
            vault_id=vault_id,
        )
        submission = OwnerTruthFamilyContributionService(store).get_submission_for_owner(
            context=context,
            submission_id=submission_id,
        )
        if str(submission.get("materialKind") or "") != "image":
            raise OwnerTruthFamilyContributionError("familyContributionMaterialInvalid")
        if str(submission.get("status") or "") == "withdrawn":
            raise OwnerTruthFamilyContributionError("familyContributionSubmissionNotReviewable")
        source_object_id = str(submission.get("sourceObjectId") or "")
        source_object, payload = (
            OWNER_TRUTH_FAMILY_CONTRIBUTION_MEDIA_INGESTION_SERVICE.read_content(
                context=context,
                source_object_id=source_object_id,
            )
        )
    except OwnerTruthContractError as error:
        raise _owner_truth_family_contribution_http_error(error) from error
    except OwnerTruthMediaIngestionError as error:
        raise _owner_truth_media_capture_http_error(error) from error
    return Response(
        content=payload,
        media_type=str(source_object["contentType"]),
        headers={
            "Cache-Control": "private, no-store",
            "Content-Disposition": "inline",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.post(
    "/v2/vaults/{vault_id}/family-contribution/grants/{grant_id}/image-upload-intents",
    include_in_schema=False,
)
def create_owner_truth_family_contribution_image_upload_intent(
    request: Request,
    vault_id: str,
    grant_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    try:
        context = _owner_truth_family_contribution_product_contributor_context(
            request,
            vault_id=vault_id,
            grant_id=grant_id,
        )
        authority_epoch = _owner_truth_text_capture_state(context=context)[
            "authorityEpoch"
        ]
        normalized_payload = {
            **payload,
            # The contributor is authorized by this grant, not by knowledge of
            # the Owner Vault epoch. Bind the upload to the server-read epoch so
            # a client cannot target another authority generation.
            "expectedAuthorityEpoch": authority_epoch,
            "mediaKind": "image",
            "purpose": "familyContributionImage",
            "allowExternalProcessing": False,
        }
        command = MediaUploadIntentCommand.from_payload(normalized_payload)
        _owner_truth_media_capture_preflight(context=context, command=command)
        result = (
            OWNER_TRUTH_FAMILY_CONTRIBUTION_MEDIA_INGESTION_SERVICE.create_upload_intent(
                context=context,
                command=command,
            )
        )
    except HTTPException:
        raise
    except OwnerTruthContractError as error:
        raise _owner_truth_family_contribution_http_error(error) from error
    except OwnerTruthMediaIngestionError as error:
        raise _owner_truth_media_capture_http_error(error) from error
    return JSONResponse(
        status_code=201 if result.outcome == "created" else 200,
        content={
            **OWNER_TRUTH_FAMILY_CONTRIBUTION_MEDIA_INGESTION_SERVICE.public_upload_intent_response(
                result
            ),
            "vaultId": context.vault_id,
            "grantId": grant_id,
            "processingDeferredUntilOwnerAcceptance": True,
        },
        headers={"Cache-Control": "no-store"},
    )


@app.put(
    "/v2/vaults/{vault_id}/family-contribution/grants/{grant_id}/image-upload-intents/{intent_id}/content",
    include_in_schema=False,
)
async def upload_owner_truth_family_contribution_image_content(
    request: Request,
    vault_id: str,
    grant_id: str,
    intent_id: str,
) -> JSONResponse:
    try:
        context = _owner_truth_family_contribution_product_contributor_context(
            request,
            vault_id=vault_id,
            grant_id=grant_id,
        )
        upload_token = str(request.headers.get("x-dreamjourney-upload-token") or "")
        payload = await _read_bounded_owner_truth_media_body(request)
        outcome, source_object = (
            OWNER_TRUTH_FAMILY_CONTRIBUTION_MEDIA_INGESTION_SERVICE.upload_content(
                context=context,
                intent_id=intent_id,
                upload_token=upload_token,
                payload=payload,
                request_content_type=request.headers.get("content-type"),
            )
        )
    except HTTPException:
        raise
    except OwnerTruthContractError as error:
        raise _owner_truth_family_contribution_http_error(error) from error
    except OwnerTruthMediaIngestionError as error:
        raise _owner_truth_media_capture_http_error(error) from error
    return JSONResponse(
        status_code=202 if outcome == "quarantined" else 200,
        content={
            **OWNER_TRUTH_FAMILY_CONTRIBUTION_MEDIA_INGESTION_SERVICE.public_source_object_response(
                source_object
            ),
            "vaultId": context.vault_id,
            "grantId": grant_id,
            "status": outcome,
            "processingDeferredUntilOwnerAcceptance": True,
        },
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/vaults/{vault_id}/candidates/{candidate_id}/changeset-preview",
    include_in_schema=False,
)
def preview_owner_truth_candidate_changeset(
    request: Request,
    vault_id: str,
    candidate_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """Show the exact V5 fact mutation before an Owner makes it terminal."""

    try:
        context = _owner_truth_direct_candidate_review_context(request, vault_id=vault_id)
        corrected_value, corrected_schema_version = (
            _owner_truth_candidate_changeset_preview_payload(payload)
        )
        preview = OwnerTruthCandidateReviewService(store).preview_changeset_result(
            candidate_id=candidate_id,
            context=context,
            corrected_value=corrected_value,
            corrected_value_schema_version=corrected_schema_version,
        )
        proposal = preview.proposal
        if proposal is None:
            raise OwnerTruthCandidateReviewConflict(
                "Candidate ChangeSet preview is unavailable for this schema"
            )
    except OwnerTruthContractError as error:
        raise _owner_truth_candidate_review_http_error(error) from error
    response_content = {
            "schemaVersion": "owner-truth-candidate-changeset-preview-v1",
            "vaultId": context.vault_id,
            "candidateId": candidate_id,
            "proposedChangeSet": proposal.payload(),
        }
    correction_binding = preview.correction_binding_payload()
    if correction_binding is not None:
        response_content["correctionBinding"] = correction_binding
    return JSONResponse(
        content=response_content,
        headers={"Cache-Control": "no-store"},
    )


@app.get("/v2/vaults/{vault_id}/live-memory-themes", include_in_schema=False)
def read_owner_truth_live_themes(request: Request, vault_id: str, after: Optional[str] = None,
                                 sessionId: Optional[str] = None, generation: Optional[int] = None,
                                 snapshotRevision: Optional[int] = None, statusOnly: bool = False):
    if not settings.owner_truth_live_recovery_enabled:
        raise HTTPException(status_code=404, detail="Live recovery is not enabled")
    from app.domain.owner_truth.live_topics import LiveThemeConflict
    try:
        context=_owner_truth_direct_candidate_review_context(request,vault_id=vault_id)
        with store.request_unit_of_work(correlation_id="live-theme-list",command_id="live-theme-list"):
            repo = store.owner_truth_live_topic_repository()
            scope = dict(context=context, session_id=sessionId, generation=generation, revision=snapshotRevision)
            if statusOnly:
                return JSONResponse(content=repo.session_review(**scope), headers={"Cache-Control":"no-store"})
            page = repo.list_pending(after_id=after, **scope)
    except LiveThemeConflict as error:
        raise HTTPException(status_code=409,detail=str(error)) from None
    except OwnerTruthContractError as error:
        raise _owner_truth_candidate_review_http_error(error) from error
    return JSONResponse(content={"schemaVersion":"owner-truth-live-theme-inbox-v1","vaultId":vault_id,**page},
        headers={"Cache-Control":"no-store"})


@app.post("/v2/vaults/{vault_id}/live-memory-themes/retry-index", include_in_schema=False)
def retry_owner_truth_live_theme_index(request: Request, vault_id: str, payload: Dict[str, Any]):
    from app.domain.owner_truth.live_topics import LiveThemeConflict
    if not settings.owner_truth_live_recovery_enabled:
        raise HTTPException(status_code=404, detail="Live recovery is not enabled")
    context = _owner_truth_direct_candidate_review_context(request, vault_id=vault_id)
    if not (settings.owner_truth_memory_projection_worker_enabled and
            settings.owner_truth_memory_search_projection_worker_enabled):
        raise HTTPException(status_code=503, detail={"code": "searchIndexUnavailable"})
    try:
        with store.request_unit_of_work(correlation_id="live-index-retry",command_id="live-index-retry"):
            status = store.owner_truth_live_topic_repository().session_review(
                context=context, session_id=payload.get("sessionId"), generation=payload.get("generation"),
                revision=payload.get("snapshotRevision"), retry=True)
        return JSONResponse(content=status, headers={"Cache-Control":"no-store"})
    except LiveThemeConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from None


def _live_theme_group_command(request, vault_id, topic_id, payload, *, confirmation):
    from app.domain.owner_truth.live_topics import LiveThemeConflict
    from app.domain.owner_truth.memory_changeset_group import OwnerTruthMemoryChangeSetGroupCommand,OwnerTruthMemoryChangeSetGroupSelection
    from app.domain.owner_truth.candidate_decisions import CandidateReviewAction
    if not settings.owner_truth_live_recovery_enabled:
        raise HTTPException(status_code=404,detail="Live recovery is not enabled")
    context=_owner_truth_direct_candidate_review_context(request,vault_id=vault_id)
    binding=dict(topicId=topic_id,version=payload.get('version'),proposalHash=payload.get('proposalHash'))
    # Preview and confirmation bind the visible topic, never just a list of IDs.
    with store.request_unit_of_work(correlation_id="live-theme-bind",command_id="live-theme-bind"):
        current=store.owner_truth_live_topic_repository().lock_visible_revision(context=context,
            topic_id=topic_id,expected_version=binding['version'],expected_hash=binding['proposalHash'],allow_terminal=confirmation)
        action=payload.get('action','accept')
        if action not in {'accept','reject'}:raise LiveThemeConflict('unsupportedThemeAction')
        edits=payload.get('primaryEdits',{})
        if (not isinstance(edits,dict) or not set(edits)<=set(current['members'])
            or (action=='reject' and edits) or any(not isinstance(v,str) or not 1<=len(v.strip())<=4000 for v in edits.values())):
            raise LiveThemeConflict('invalidThemeEdits')
        if action == 'accept' and current.get('reviewRequired'):
            reviewed = payload.get('reviewedAtoms', {})
            if (not isinstance(reviewed, dict) or any(
                    reviewed.get(atom) != current['members'][atom]['proposalHash']
                    for atom in current['reviewRequired'] if atom not in edits)):
                raise LiveThemeConflict('individualEvidenceReviewRequired')
        corrected_values=store.owner_truth_live_topic_repository().prepare_primary_edits(revision=current,edits=edits)
    command=OwnerTruthMemoryChangeSetGroupCommand(command_id=payload.get('commandId',''),
        selections=tuple(OwnerTruthMemoryChangeSetGroupSelection(candidate_id=item['candidateId'],
            expected_candidate_version=1,action=CandidateReviewAction('correct' if atom in edits else action),
            corrected_value=corrected_values.get(atom),
            corrected_value_schema_version='owner-truth-v5' if atom in edits else None,
            reason_code='ownerCorrectedTheme' if atom in edits else 'ownerConfirmedTheme' if action=='accept' else 'ownerRejectedTheme')
            for atom,item in sorted(current['members'].items())),dependencies=(),theme_binding=binding,
        expected_memory_revision=payload.get('expectedMemoryRevision') if confirmation else None,
        expected_group_proposal_id=payload.get('expectedGroupProposalId') if confirmation else None,
        expected_group_proposal_hash=payload.get('expectedGroupProposalHash') if confirmation else None)
    return context,command


@app.post("/v2/vaults/{vault_id}/live-memory-themes/{topic_id}/preview",include_in_schema=False)
def preview_owner_truth_live_theme(request: Request,vault_id: str,topic_id: str,payload: Dict[str,Any]):
    from app.domain.owner_truth.live_topics import LiveThemeConflict
    try:
        context,command=_live_theme_group_command(request,vault_id,topic_id,payload,confirmation=False)
        proposal=OwnerTruthMemoryChangeSetGroupReviewService(store).preview(command=command,context=context)
    except LiveThemeConflict as error:
        raise HTTPException(status_code=409,detail=str(error)) from None
    except OwnerTruthContractError as error:
        raise _owner_truth_candidate_review_http_error(error) from error
    return JSONResponse(content={"schemaVersion":"owner-truth-live-theme-preview-v1","topicId":topic_id,
        "groupProposal":proposal.payload()},headers={"Cache-Control":"no-store"})


@app.post("/v2/vaults/{vault_id}/live-memory-themes/{topic_id}/confirm",include_in_schema=False)
def confirm_owner_truth_live_theme(request: Request,vault_id: str,topic_id: str,payload: Dict[str,Any]):
    from app.domain.owner_truth.live_topics import LiveThemeConflict
    try:
        context,command=_live_theme_group_command(request,vault_id,topic_id,payload,confirmation=True)
        result=OwnerTruthMemoryChangeSetGroupReviewService(store).confirm(command=command,context=context)
    except LiveThemeConflict as error:
        if str(error) == "themeVersionChanged":
            # A stale topic cannot be committed. Check for an earlier commit of
            # this command before releasing the exact local reservation.
            context = _owner_truth_direct_candidate_review_context(request, vault_id=vault_id)
            try:
                existing = OwnerTruthMemoryChangeSetGroupReviewService(store).lookup_result(
                    command_id=payload.get("commandId"), context=context,
                )
            except OwnerTruthContractError as lookup_error:
                raise _owner_truth_candidate_review_http_error(lookup_error) from lookup_error
            if existing is None:
                raise HTTPException(status_code=409, detail={
                    "code": "themeVersionChanged", "writeOutcome": "notApplied",
                    "commandId": payload.get("commandId"),
                }) from None
        raise HTTPException(status_code=409,detail=str(error)) from None
    except OwnerTruthContractError as error:
        raise _owner_truth_candidate_review_http_error(error) from error
    return JSONResponse(status_code=201 if result.outcome=='created' else 200,
        content=result.payload(),headers={"Cache-Control":"no-store"})


@app.post(
    "/v2/vaults/{vault_id}/memory-changeset-groups/preview",
    include_in_schema=False,
)
def preview_owner_truth_memory_changeset_group(
    request: Request,
    vault_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """Show one owner-visible, dependency-aware group proposal before commit."""

    try:
        context = _owner_truth_direct_candidate_review_context(request, vault_id=vault_id)
        command = _owner_truth_memory_changeset_group_command(
            payload,
            confirmation=False,
        )
        proposal = OwnerTruthMemoryChangeSetGroupReviewService(store).preview(
            command=command,
            context=context,
        )
    except OwnerTruthContractError as error:
        raise _owner_truth_candidate_review_http_error(error) from error
    return JSONResponse(
        content={
            "schemaVersion": "owner-truth-memory-changeset-group-preview-response-v1",
            "vaultId": context.vault_id,
            "groupProposal": proposal.payload(),
        },
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/vaults/{vault_id}/memory-changeset-groups/confirm",
    include_in_schema=False,
)
def confirm_owner_truth_memory_changeset_group(
    request: Request,
    vault_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """Atomically commit a previously visible V5 Candidate dependency group."""

    try:
        context = _owner_truth_direct_candidate_review_context(request, vault_id=vault_id)
        command = _owner_truth_memory_changeset_group_command(
            payload,
            confirmation=True,
        )
        result = OwnerTruthMemoryChangeSetGroupReviewService(store).confirm(
            command=command,
            context=context,
        )
    except OwnerTruthContractError as error:
        raise _owner_truth_candidate_review_http_error(error) from error
    return JSONResponse(
        status_code=201 if result.outcome == "created" else 200,
        content=result.payload(),
        headers={"Cache-Control": "no-store"},
    )


@app.get(
    "/v2/vaults/{vault_id}/memory-changeset-groups/decision-result",
    include_in_schema=False,
)
def read_owner_truth_memory_changeset_group_decision_result(
    request: Request,
    vault_id: str,
) -> JSONResponse:
    """Read one persisted atomic group receipt without replaying its write."""

    try:
        context = _owner_truth_direct_candidate_review_context(request, vault_id=vault_id)
        command_id = str(
            request.headers.get("x-dreamjourney-review-command-id") or ""
        ).strip()
        result = OwnerTruthMemoryChangeSetGroupReviewService(store).lookup_result(
            command_id=command_id,
            context=context,
        )
    except OwnerTruthContractError as error:
        raise _owner_truth_candidate_review_http_error(error) from error
    return JSONResponse(
        status_code=200,
        content={
            "schemaVersion": "owner-truth-memory-changeset-group-decision-lookup-v1",
            "status": "found" if result is not None else "notObserved",
            "result": result.payload() if result is not None else None,
        },
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/vaults/{vault_id}/candidates/{candidate_id}/decisions",
    include_in_schema=False,
)
def review_owner_truth_candidate(
    request: Request,
    vault_id: str,
    candidate_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """Default-off review plus receipt-derived initial MemoryVersion activation."""

    try:
        context = _owner_truth_direct_candidate_review_context(request, vault_id=vault_id)
        command = OwnerTruthCandidateReviewCommand(
            command_id=str(payload.get("commandId") or ""),
            candidate_id=candidate_id,
            expected_candidate_version=_owner_truth_candidate_expected_version(payload),
            action=str(payload.get("action") or ""),
            corrected_value=payload.get("correctedValue"),
            corrected_value_schema_version=str(
                payload.get("correctedValueSchemaVersion")
                or OWNER_TRUTH_SCHEMA_VERSION
            ),
            reason_code=str(payload.get("reasonCode") or "ownerReviewed"),
            expected_memory_revision=_owner_truth_candidate_expected_memory_revision(payload),
            expected_change_set_id=(
                str(payload.get("expectedChangeSetId") or "").strip() or None
            ),
            expected_proposal_hash=(
                str(payload.get("expectedProposalHash") or "").strip() or None
            ),
        )
        result = OwnerTruthCandidateReviewService(store).decide_and_activate(
            command=command,
            context=context,
        )
    except OwnerTruthContractError as error:
        raise _owner_truth_candidate_review_http_error(error) from error
    return JSONResponse(
        status_code=201 if result.review.outcome == "created" else 200,
        content=_owner_truth_candidate_decision_response(result),
    )


@app.get(
    "/v2/vaults/{vault_id}/candidates/{candidate_id}/decision-result",
    include_in_schema=False,
)
def read_owner_truth_candidate_decision_result(
    request: Request,
    vault_id: str,
    candidate_id: str,
) -> JSONResponse:
    """Read one persisted review result without replaying the write command."""

    try:
        context = _owner_truth_direct_candidate_review_context(request, vault_id=vault_id)
        command_id = str(
            request.headers.get("x-dreamjourney-review-command-id") or ""
        ).strip()
        result = OwnerTruthCandidateReviewService(store).lookup_decision_result(
            candidate_id=candidate_id,
            command_id=command_id,
            context=context,
        )
    except OwnerTruthContractError as error:
        raise _owner_truth_candidate_review_http_error(error) from error
    return JSONResponse(
        status_code=200,
        content=_owner_truth_candidate_decision_lookup_response(result),
        headers={"Cache-Control": "no-store"},
    )


@app.get(
    "/v2/vaults/{vault_id}/interview-sessions/current",
    include_in_schema=False,
)
def read_owner_truth_current_interview_session(
    request: Request,
    vault_id: str,
    productSessionId: Optional[str] = Query(default=None, min_length=1, max_length=128),
) -> JSONResponse:
    """Read one active product-scoped session without exposing its content."""

    try:
        context = _owner_truth_interview_natural_input_context(request, vault_id=vault_id)
        snapshot = OwnerTruthInterviewSessionReadService(store).read_current(
            context=context,
            product_session_id=productSessionId,
        )
    except OwnerTruthContractError as error:
        raise _owner_truth_interview_session_state_http_error(error) from error
    return JSONResponse(
        status_code=200,
        content=_owner_truth_interview_current_session_response(
            vault_id=context.vault_id,
            snapshot=snapshot,
        ),
        headers={"Cache-Control": "no-store"},
    )


@app.get(
    "/v2/vaults/{vault_id}/interview-sessions/{session_id}/state",
    include_in_schema=False,
)
def read_owner_truth_interview_session_state(
    request: Request,
    vault_id: str,
    session_id: str,
) -> JSONResponse:
    """Value-minimized natural-input session state; it exposes no content."""

    try:
        context = _owner_truth_interview_natural_input_context(request, vault_id=vault_id)
        snapshot = OwnerTruthInterviewSessionReadService(store).read(
            session_id=session_id,
            context=context,
        )
    except OwnerTruthContractError as error:
        raise _owner_truth_interview_session_state_http_error(error) from error
    return JSONResponse(
        status_code=200,
        content=_owner_truth_interview_session_state_read_response(
            vault_id=context.vault_id,
            snapshot=snapshot,
        ),
        headers={"Cache-Control": "no-store"},
    )


@app.get(
    "/v2/vaults/{vault_id}/interview-sessions/{session_id}/live-delivery-status",
    include_in_schema=False,
)
def read_owner_truth_live_delivery_status(
    request: Request,
    vault_id: str,
    session_id: str,
    productSessionId: str = Query(min_length=1, max_length=128),
    fromClientSequence: int = Query(default=1, ge=1),
    limit: int = Query(default=64, ge=1, le=64),
) -> JSONResponse:
    """Read exact, value-free Live delivery receipts for one product session."""

    try:
        context = _owner_truth_interview_natural_input_context(request, vault_id=vault_id)
        snapshot = OwnerTruthConversationService(
            store.owner_truth_conversation_repository()
        ).read_live_delivery_status(
            session_id=session_id,
            product_session_id=productSessionId,
            from_client_sequence=fromClientSequence,
            limit=limit,
            context=context,
        )
        recovery = None
        factory = getattr(store, "owner_truth_live_recovery_repository", None)
        # Previously enrolled sessions can still reconcile receipts after enrollment closes.
        if callable(factory):
            repository = factory()
            if repository.contains(session_id=snapshot.session_id):
                recovery = repository.read(
                    session_id=snapshot.session_id, context=context,
                    authority_epoch=snapshot.authority_epoch,
                )
    except LiveRecoveryConflict as error:
        raise HTTPException(status_code=409, detail={"code": str(error)}) from error
    except OwnerTruthContractError as error:
        raise _owner_truth_interview_session_state_http_error(error) from error
    return JSONResponse(
        status_code=200,
        content=_owner_truth_live_delivery_status_response(
            vault_id=context.vault_id,
            snapshot=snapshot,
            recovery=recovery,
        ),
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/vaults/{vault_id}/interview-sessions/{session_id}/orchestration/read",
    include_in_schema=False,
)
def read_owner_truth_interview_session_orchestration(
    request: Request,
    vault_id: str,
    session_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """Read one QA-only, content-free interview policy decision.

    This is deliberately separate from public Echo generation.  It reads only
    persisted session controls plus bounded Boolean QA signals, then returns a
    value-free decision summary.  The route cannot write pacing, messages,
    Candidates, MemoryVersions, or provider effects.
    """

    try:
        context = _owner_truth_candidate_review_context(request, vault_id=vault_id)
        signals = _owner_truth_interview_orchestration_read_signals(payload=payload)
        result = OwnerTruthInterviewSessionOrchestrationService(
            conversation_service=OwnerTruthConversationService(
                store.owner_truth_conversation_repository()
            )
        ).decide(
            session_id=session_id,
            context=context,
            signals=signals,
        )
    except (OwnerTruthContractError, OwnerTruthInterviewSessionOrchestrationError) as error:
        raise _owner_truth_interview_orchestration_http_error(error) from error
    return JSONResponse(
        status_code=200,
        content={
            "schemaVersion": "owner-truth-interview-session-orchestration-read-response-v1",
            "vaultId": context.vault_id,
            "orchestration": result.value_free_summary(),
        },
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/vaults/{vault_id}/interview-sessions/{session_id}/pacing",
    include_in_schema=False,
)
def record_owner_truth_interview_pacing(
    request: Request,
    vault_id: str,
    session_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """Persist one bounded QA-only pacing fact for an active private interview.

    The route accepts only `deepeningCompleted` and `summaryCompleted`.
    It carries no transcript, topic, candidate, provider or client policy
    override.  Summary completion is additionally constrained by the domain's
    two-to-four follow-up budget before it can reset that budget.
    """

    try:
        context = _owner_truth_candidate_review_context(request, vault_id=vault_id)
        command = _owner_truth_interview_pacing_command(
            payload=payload,
            session_id=session_id,
        )
        with store.request_unit_of_work(
            correlation_id=(
                "owner-truth-interview-pacing:"
                f"{context.vault_id}:{command.session_id}"
            ),
            command_id=command.command_id,
        ):
            result = OwnerTruthConversationService(
                store.owner_truth_conversation_repository()
            ).record_pacing(
                command=command,
                context=context,
            )
    except OwnerTruthContractError as error:
        raise _owner_truth_interview_session_state_http_error(error) from error
    return JSONResponse(
        status_code=201 if result.outcome == "created" else 200,
        content=_owner_truth_interview_session_command_response(
            vault_id=context.vault_id,
            result=result,
        ),
        headers={"Cache-Control": "no-store"},
    )


@app.get(
    "/v2/vaults/{vault_id}/interview-sessions/{session_id}/presentation",
    include_in_schema=False,
)
def read_owner_truth_interview_session_presentation(
    request: Request,
    vault_id: str,
    session_id: str,
) -> JSONResponse:
    """Read product-safe continuation guidance for one private interview.

    This route follows the same captured ``echoTextInput`` policy boundary as
    the natural-input commands.  It deliberately does not promote or expose
    Candidate review content; it only makes the current continuation boundary
    renderable in the product sheet.
    """

    try:
        context = _owner_truth_interview_natural_input_context(request, vault_id=vault_id)
        snapshot = OwnerTruthInterviewSessionReadService(store).read(
            session_id=session_id,
            context=context,
        )
    except OwnerTruthContractError as error:
        raise _owner_truth_interview_session_state_http_error(error) from error
    return JSONResponse(
        status_code=200,
        content=_owner_truth_interview_session_presentation_response(
            vault_id=context.vault_id,
            snapshot=snapshot,
        ),
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/vaults/{vault_id}/interview-sessions",
    include_in_schema=False,
)
def start_owner_truth_interview_session(
    request: Request,
    vault_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """Natural-input session bootstrap; it creates no memory artifact."""

    try:
        context = _owner_truth_interview_natural_input_context(request, vault_id=vault_id)
        entry_mode = str(payload.get("entryMode") or "naturalInput").strip()
        if entry_mode not in {"naturalInput", "live"}:
            raise OwnerTruthConversationError("entryMode is not supported")
        recovery_requested = payload.get("recoveryProtocol")
        if recovery_requested is not None and (
            recovery_requested != LIVE_RECOVERY_PROTOCOL or entry_mode != "live"
        ):
            raise HTTPException(status_code=400, detail={"code": "liveRecoveryProtocolInvalid"})
        if recovery_requested and (not _live_recovery_enabled() or not _async_effect_schema_ready()):
            raise HTTPException(status_code=503, detail={"code": "liveRecoveryUnavailable"})
        command = StartInterviewSessionCommand(
            command_id=str(payload.get("commandId") or ""),
            thread_id=str(payload.get("threadId") or ""),
            session_id=str(payload.get("sessionId") or ""),
            expected_thread_version=0,
            entry_mode=entry_mode,
            product_session_id=(
                str(payload.get("productSessionId") or "").strip() or None
            ),
        )
        with store.request_unit_of_work(
            correlation_id=(
                "owner-truth-interview-input-start:"
                f"{context.vault_id}:{command.session_id}"
            ),
            command_id=command.command_id,
        ):
            result = OwnerTruthConversationService(
                store.owner_truth_conversation_repository()
            ).start_session(
                command=command,
                context=context,
            )
            recovery_progress = None
            if recovery_requested:
                recovery_repository = store.owner_truth_live_recovery_repository()
                if result.outcome != "created" and not recovery_repository.contains(session_id=command.session_id):
                    raise LiveRecoveryConflict("legacySessionCannotEnroll")
                recovery_progress = recovery_repository.enroll(
                    session_id=command.session_id, context=context,
                    authority_epoch=int(result.authority_epoch),
                )
    except LiveRecoveryConflict as error:
        raise HTTPException(status_code=409, detail={"code": str(error)}) from error
    except OwnerTruthContractError as error:
        raise _owner_truth_interview_session_state_http_error(error) from error
    response = _owner_truth_interview_session_command_response(vault_id=context.vault_id, result=result)
    if recovery_progress is not None:
        response["recovery"] = recovery_progress
    return JSONResponse(
        status_code=201 if result.outcome == "created" else 200,
        content=response,
        headers={"Cache-Control": "no-store"},
    )


@app.post("/v2/vaults/{vault_id}/interview-sessions/{session_id}/recovery-publication", include_in_schema=False)
def authorize_owner_truth_live_recovery_publication(request: Request, vault_id: str, session_id: str,
                                                   payload: Dict[str, Any]) -> JSONResponse:
    if not settings.owner_truth_live_recovery_enabled or not hasattr(store, "owner_truth_live_recovery_repository"):
        raise HTTPException(status_code=503, detail={"code":"liveRecoveryUnavailable"})
    try:
        # This is an independent current Candidate permission, never a QA or
        # natural-input capture promoted to background publication authority.
        context = _owner_truth_captured_release_policy_context(
            request, vault_id=vault_id, feature="ownerTruthCandidateReview",
            route="POST /v2/vaults/*/interview-sessions/*/recovery-publication",
            user_session_required_code="ownerTruthCandidateReviewUserSessionRequired")
        if payload.get("protocol") != LIVE_RECOVERY_PROTOCOL:
            raise LiveRecoveryConflict("invalidRecoveryControl")
        with store.request_unit_of_work(correlation_id="live-recovery-publication", command_id="live-recovery-publication"):
            session = OwnerTruthInterviewSessionReadService(store).read(session_id=session_id, context=context)
            repo = store.owner_truth_live_recovery_repository()
            current = repo.read(session_id=session_id,context=context,authority_epoch=session.authority_epoch)
            if type(payload.get("generation")) is not int or payload["generation"] != current["generation"]:
                raise LiveRecoveryConflict("recoveryGenerationMismatch")
            result = repo.authorize_publication(session_id=session_id,context=context,authority_epoch=session.authority_epoch)
        return JSONResponse(content=result,headers={"Cache-Control":"no-store"})
    except LiveRecoveryConflict as error:
        raise HTTPException(status_code=409,detail={"code":str(error)}) from error
    except OwnerTruthContractError as error:
        raise _owner_truth_interview_session_state_http_error(error) from error


@app.post("/v2/vaults/{vault_id}/interview-sessions/{session_id}/recovery", include_in_schema=False)
def control_owner_truth_live_recovery(request: Request, vault_id: str, session_id: str,
                                      payload: Dict[str, Any]) -> JSONResponse:
    if not settings.owner_truth_live_recovery_enabled or not hasattr(store, "owner_truth_live_recovery_repository"):
        raise HTTPException(status_code=503, detail={"code": "liveRecoveryUnavailable"})
    try:
        context = _owner_truth_interview_natural_input_context(request, vault_id=vault_id)
        action = payload.get("action")
        if action not in {"heartbeat", "disconnect", "close", "status"} or payload.get("protocol") != LIVE_RECOVERY_PROTOCOL:
            raise LiveRecoveryConflict("invalidRecoveryControl")
        with store.request_unit_of_work(correlation_id="live-recovery-control", command_id="live-recovery-control"):
            session = OwnerTruthInterviewSessionReadService(store).read(session_id=session_id, context=context)
            if session.entry_mode != "live":
                raise LiveRecoveryConflict("liveSessionRequired")
            repo = store.owner_truth_live_recovery_repository()
            if action == "status":
                result = repo.read(session_id=session_id, context=context, authority_epoch=session.authority_epoch,
                    range_offset=payload.get("rangeOffset",0), expected_version=payload.get("expectedVersion"))
                if type(payload.get("generation")) is not int or payload["generation"] != result["generation"]:
                    raise LiveRecoveryConflict("recoveryGenerationMismatch")
            else:
                result = repo.apply(session_id=session_id, context=context,
                    authority_epoch=session.authority_epoch, generation=payload.get("generation"),
                    action=action, payload={"finalSequence":payload.get("finalSequence")})
            result['sessionBinding']=dict(threadId=session.thread_id,sessionVersion=session.row_version,
                threadVersion=session.thread_version,authorityEpoch=session.authority_epoch,
                state=session.state.value,boundary=session.boundary.value,productSessionId=session.product_session_id)
        return JSONResponse(content=result, headers={"Cache-Control":"no-store"})
    except LiveRecoveryConflict as error:
        raise HTTPException(status_code=409, detail={"code":str(error)}) from error
    except OwnerTruthContractError as error:
        raise _owner_truth_interview_session_state_http_error(error) from error


@app.post("/v2/vaults/{vault_id}/interview-sessions/{session_id}/recovery/messages", include_in_schema=False)
@app.post(
    "/v2/vaults/{vault_id}/interview-sessions/{session_id}/messages",
    include_in_schema=False,
)
def append_owner_truth_interview_narrative(
    request: Request,
    vault_id: str,
    session_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """Append one private owner/assistant turn to a natural-input session."""

    is_recovery = request.url.path.endswith('/recovery/messages')
    if is_recovery and (not _live_recovery_enabled()
        or payload.get('protocol') != LIVE_RECOVERY_PROTOCOL or type(payload.get('generation')) is not int):
        raise HTTPException(status_code=409,detail={'code':'liveRecoveryUnavailable'})
    try:
        context = _owner_truth_interview_natural_input_context(request, vault_id=vault_id)
        narrative_text = str(payload.get("text") or "")
        role = str(payload.get("role") or "owner").strip()
        capture_mode = str(payload.get("captureMode") or "naturalInput").strip()
        if role not in {"owner", "assistant"}:
            raise ValueError("unsupported natural-input message role")
        if capture_mode not in {"naturalInput", "live"}:
            raise ValueError("unsupported natural-input capture mode")
        is_owner_turn = role == "owner"
        if is_owner_turn:
            safety_decision = SAFETY_POLICY.evaluate(narrative_text)
            if not safety_decision.effects.providerEffectsAllowed:
                return _owner_truth_interview_safety_override_response(
                    vault_id=context.vault_id,
                    decision=safety_decision,
                )
        if is_owner_turn and OWNER_TRUTH_DO_NOT_ASK_REACTIVATION_PREFLIGHT_ENABLED:
            preflight = OwnerTruthDoNotAskReactivationPreflightService(
                conversation_service=OwnerTruthConversationService(
                    store.owner_truth_conversation_repository()
                )
            ).preflight(
                session_id=session_id,
                context=context,
                user_text=narrative_text,
            )
            if preflight.requires_confirmation:
                return _owner_truth_do_not_ask_reactivation_preflight_response(
                    vault_id=context.vault_id,
                    preflight=preflight,
                )
        if (
            is_owner_turn
            and OWNER_TRUTH_TOPIC_SHIFT_PREFLIGHT_QA_ENABLED
            and str(request.headers.get("x-dreamjourney-qa-owner-truth") or "").strip()
            == "1"
        ):
            preflight = OwnerTruthTopicShiftPreflightService(
                conversation_service=OwnerTruthConversationService(
                    store.owner_truth_conversation_repository()
                )
            ).preflight(
                session_id=session_id,
                context=context,
                user_text=narrative_text,
            )
            if preflight.requires_topic_switch:
                return _owner_truth_topic_shift_preflight_response(
                    vault_id=context.vault_id,
                    preflight=preflight,
                )
        command = AppendInterviewMessageCommand(
            command_id=str(payload.get("commandId") or ""),
            thread_id=str(payload.get("threadId") or ""),
            session_id=session_id,
            message_id=str(payload.get("messageId") or ""),
            expected_thread_version=int(payload.get("expectedThreadVersion") or 0),
            expected_session_version=int(payload.get("expectedSessionVersion") or 0),
            author=(
                ConversationMessageAuthor.OWNER
                if is_owner_turn
                else ConversationMessageAuthor.ASSISTANT
            ),
            kind=(
                ConversationMessageKind.NARRATIVE
                if is_owner_turn
                else ConversationMessageKind.QUESTION
            ),
            text=narrative_text,
            capture_mode=capture_mode,
            client_sequence_number=payload.get("clientSequenceNumber"),
            captured_at=payload.get("capturedAt"),
        )
        formal_review_batch_session_version: Optional[int] = None
        automation = None
        with store.request_unit_of_work(
            correlation_id=(
                "owner-truth-interview-input-append:"
                f"{context.vault_id}:{command.session_id}"
            ),
            command_id=command.command_id,
        ):
            conversation = store.owner_truth_conversation_repository()
            if is_recovery:
                if not hasattr(conversation, 'append_recovery_message'):
                    raise LiveRecoveryConflict('liveRecoveryUnavailable')
                result = conversation.append_recovery_message(command.write_record(context=context),generation=payload['generation'])
            else:
                result = OwnerTruthConversationService(conversation).append_message(command=command,context=context)
            uses_recovery = False
            if capture_mode == "live" and callable(getattr(store, "owner_truth_live_recovery_repository", None)):
                recovery = store.owner_truth_live_recovery_repository()
                if recovery.contains(session_id=command.session_id):
                    uses_recovery = True
                    if not _live_recovery_enabled():
                        raise LiveRecoveryConflict("liveRecoveryUnavailable")
                    recovery.apply(session_id=command.session_id, context=context,
                        authority_epoch=int(result.authority_epoch), generation=payload['generation'] if is_recovery else 1, action="receipt",
                        payload={"sequence":command.client_sequence_number,
                                 "messageId":command.message_id,"commandId":command.command_id,
                                 "contentHash":hashlib.sha256(narrative_text.encode("utf-8")).hexdigest(),
                                 "ownerText":narrative_text if is_owner_turn else None,
                                 "role":role})
            if (
                capture_mode == "live"
                and settings.owner_truth_live_long_memory_pipeline_enabled
            ):
                live_session = OwnerTruthInterviewSessionReadService(store).read(
                    session_id=command.session_id,
                    context=context,
                )
                product_session_id = str(
                    live_session.product_session_id or command.session_id
                )
                identity = LiveLongMemoryRunIdentity(
                    owner_subject_id=context.owner_subject_id,
                    vault_id=context.vault_id,
                    product_session_id=product_session_id,
                    capture_generation=1,
                    authority_epoch=int(live_session.authority_epoch),
                )
                if uses_recovery:
                    from app.services.owner_truth_live_long_memory import LiveLongMemoryError
                    try:
                        with recovery.connection.transaction():
                            store.owner_truth_live_long_memory_repository().register_segment(
                                identity=identity,
                                message_id=command.message_id,
                                sequence=int(command.client_sequence_number if uses_recovery else result.message_sequence or 0),
                                role="user" if is_owner_turn else "assistant",
                                text=narrative_text,
                                text_hash=hashlib.sha256(narrative_text.encode("utf-8")).hexdigest(),
                                policy=LiveLongMemoryBudgetPolicy(),
                            )
                    except LiveLongMemoryError as planner_error:
                        recovery.record_planner_failure(session_id=command.session_id,context=context,
                            authority_epoch=int(result.authority_epoch),code=type(planner_error).__name__)
                else:
                    store.owner_truth_live_long_memory_repository().register_segment(
                        identity=identity,
                        message_id=command.message_id,
                        sequence=int(command.client_sequence_number if uses_recovery else result.message_sequence or 0),
                        role="user" if is_owner_turn else "assistant",
                        text=narrative_text,
                        text_hash=hashlib.sha256(narrative_text.encode("utf-8")).hexdigest(),
                        policy=LiveLongMemoryBudgetPolicy(),
                    )
            if is_owner_turn:
                _record_owner_truth_interview_append_decision_audit(
                    command=command,
                    result=result,
                    context=context,
                )
            if is_owner_turn and capture_mode != "live":
                formal_review_batch_session_version = (
                    _owner_truth_formal_review_batch_automation_in_active_unit_of_work(
                        session_id=command.session_id,
                        transition_command_id=command.command_id,
                        context=context,
                    )
                )
        if is_owner_turn and capture_mode != "live":
            automation = _owner_truth_review_batch_automation_after_qa_transition(
                request=request,
                session_id=command.session_id,
                transition_command_id=command.command_id,
                context=context,
            )
    except LiveRecoveryConflict as error:
        raise HTTPException(status_code=409, detail={"code":str(error)}) from error
    except OwnerTruthContractError as error:
        raise _owner_truth_interview_session_state_http_error(error) from error
    except (TypeError, ValueError) as error:
        raise HTTPException(
            status_code=400,
            detail={"code": "ownerTruthInterviewSessionInvalid"},
        ) from error
    response = _owner_truth_interview_session_command_response(
        vault_id=context.vault_id,
        result=result,
    )
    response = _attach_owner_truth_formal_review_batch_session_version(
        response=response,
        session_version=formal_review_batch_session_version,
    )
    return JSONResponse(
        status_code=201 if result.outcome == "created" else 200,
        content=_attach_owner_truth_review_batch_automation(
            response=response,
            automation=automation,
        ),
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/vaults/{vault_id}/interview-sessions/{session_id}/end",
    include_in_schema=False,
)
def end_owner_truth_interview_session(
    request: Request,
    vault_id: str,
    session_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """End a private interview session through the natural-input policy gate.

    This route records no transcript or decision. It only closes the private
    thread/session pair. Captured formal ``echoTextInput`` requests create one
    hidden ``sessionExit`` review batch in the same unit of work when pending
    owner turns exist; the response keeps that batch value-free. The older QA
    path remains available for its explicit QA-only automation summary.
    """

    try:
        context = _owner_truth_interview_natural_input_context(request, vault_id=vault_id)
        command = _owner_truth_end_interview_session_command(
            payload=payload,
            session_id=session_id,
        )
        formal_review_batch_session_version: Optional[int] = None
        with store.request_unit_of_work(
            correlation_id=(
                "owner-truth-interview-end:"
                f"{context.vault_id}:{command.session_id}"
            ),
            command_id=command.command_id,
        ):
            result = OwnerTruthConversationService(
                store.owner_truth_conversation_repository()
            ).end_session(
                command=command,
                context=context,
            )
            if settings.owner_truth_live_long_memory_pipeline_enabled:
                ended_session = OwnerTruthInterviewSessionReadService(store).read(
                    session_id=command.session_id,
                    context=context,
                )
                if ended_session.entry_mode == "live":
                    identity = LiveLongMemoryRunIdentity(
                        owner_subject_id=context.owner_subject_id,
                        vault_id=context.vault_id,
                        product_session_id=str(
                            ended_session.product_session_id or command.session_id
                        ),
                        capture_generation=1,
                        authority_epoch=int(ended_session.authority_epoch),
                    )
                    repository = store.owner_truth_live_long_memory_repository()
                    repository.begin_or_load(identity, LiveLongMemoryBudgetPolicy())
                    repository.finalize_open_unit(
                        run_id=identity.run_id,
                        policy=LiveLongMemoryBudgetPolicy(),
                    )
            formal_review_batch_session_version = (
                _owner_truth_formal_review_batch_automation_in_active_unit_of_work(
                    session_id=command.session_id,
                    transition_command_id=command.command_id,
                    context=context,
                )
            )
        automation = _owner_truth_review_batch_automation_after_qa_transition(
            request=request,
            session_id=command.session_id,
            transition_command_id=command.command_id,
            context=context,
        )
    except OwnerTruthContractError as error:
        raise _owner_truth_interview_session_state_http_error(error) from error
    response = _owner_truth_interview_session_command_response(
        vault_id=context.vault_id,
        result=result,
    )
    response = _attach_owner_truth_formal_review_batch_session_version(
        response=response,
        session_version=formal_review_batch_session_version,
    )
    return JSONResponse(
        status_code=201 if result.outcome == "created" else 200,
        content=_attach_owner_truth_review_batch_automation(
            response=response,
            automation=automation,
        ),
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/vaults/{vault_id}/interview-sessions/{session_id}/pause-for-topic-switch",
    include_in_schema=False,
)
def pause_owner_truth_interview_for_topic_switch(
    request: Request,
    vault_id: str,
    session_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """Pause one private thread before an explicit new-topic session starts.

    Formal callers must carry the same captured ``echoTextInput`` policy used
    by the rest of the natural-input lifecycle. It records no topic text,
    classifier result, Candidate, MemoryVersion, transcript, or Provider
    effect. The caller must use the existing start route to create the next
    thread after this fence.
    """

    try:
        context = _owner_truth_interview_natural_input_context(
            request,
            vault_id=vault_id,
        )
        command = _owner_truth_pause_interview_for_topic_switch_command(
            payload=payload,
            session_id=session_id,
        )
        formal_review_batch_session_version: Optional[int] = None
        with store.request_unit_of_work(
            correlation_id=(
                "owner-truth-interview-topic-switch:"
                f"{context.vault_id}:{command.session_id}"
            ),
            command_id=command.command_id,
        ):
            result = OwnerTruthConversationService(
                store.owner_truth_conversation_repository()
            ).pause_for_topic_switch(
                command=command,
                context=context,
            )
            formal_review_batch_session_version = (
                _owner_truth_formal_review_batch_automation_in_active_unit_of_work(
                    session_id=command.session_id,
                    transition_command_id=command.command_id,
                    context=context,
                )
            )
        automation = _owner_truth_review_batch_automation_after_qa_transition(
            request=request,
            session_id=command.session_id,
            transition_command_id=command.command_id,
            context=context,
        )
    except OwnerTruthContractError as error:
        raise _owner_truth_interview_session_state_http_error(error) from error
    response = _owner_truth_interview_session_command_response(
        vault_id=context.vault_id,
        result=result,
    )
    response = _attach_owner_truth_formal_review_batch_session_version(
        response=response,
        session_version=formal_review_batch_session_version,
    )
    return JSONResponse(
        status_code=201 if result.outcome == "created" else 200,
        content=_attach_owner_truth_review_batch_automation(
            response=response,
            automation=automation,
        ),
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/vaults/{vault_id}/interview-sessions/{session_id}/boundary",
    include_in_schema=False,
)
def set_owner_truth_interview_boundary(
    request: Request,
    vault_id: str,
    session_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """Persist one explicit owner-control boundary for a private interview.

    The route accepts only skip-once, cooldown and do-not-ask.  It remains
    default-off outside QA because it shares the captured ``echoTextInput``
    release-policy boundary with the natural-input commands.
    """

    try:
        context = _owner_truth_interview_natural_input_context(request, vault_id=vault_id)
        command = _owner_truth_formal_interview_boundary_command(
            payload=payload,
            session_id=session_id,
        )
        formal_review_batch_session_version: Optional[int] = None
        with store.request_unit_of_work(
            correlation_id=(
                "owner-truth-interview-boundary:"
                f"{context.vault_id}:{command.session_id}"
            ),
            command_id=command.command_id,
        ):
            if (
                OWNER_TRUTH_THREAD_PREFERENCE_QA_ENABLED
                and str(request.headers.get("x-dreamjourney-qa-owner-truth") or "").strip() == "1"
            ):
                result = OwnerTruthThreadPreferenceService(
                    store,
                    enabled=True,
                    cooldown_seconds=OWNER_TRUTH_THREAD_COOLDOWN_SECONDS,
                ).set_boundary(command=command, context=context).session
            else:
                result = OwnerTruthConversationService(
                    store.owner_truth_conversation_repository()
                ).set_boundary(
                    command=command,
                    context=context,
                )
            formal_review_batch_session_version = (
                _owner_truth_formal_review_batch_automation_in_active_unit_of_work(
                    session_id=command.session_id,
                    transition_command_id=command.command_id,
                    context=context,
                )
            )
        automation = _owner_truth_review_batch_automation_after_qa_transition(
            request=request,
            session_id=command.session_id,
            transition_command_id=command.command_id,
            context=context,
        )
    except OwnerTruthThreadPreferenceError as error:
        raise _owner_truth_thread_preference_http_error(error) from error
    except OwnerTruthContractError as error:
        raise _owner_truth_interview_session_state_http_error(error) from error
    response = _owner_truth_interview_session_command_response(
        vault_id=context.vault_id,
        result=result,
    )
    response = _attach_owner_truth_formal_review_batch_session_version(
        response=response,
        session_version=formal_review_batch_session_version,
    )
    return JSONResponse(
        status_code=201 if result.outcome == "created" else 200,
        content=_attach_owner_truth_review_batch_automation(
            response=response,
            automation=automation,
        ),
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/vaults/{vault_id}/interview-sessions/{session_id}/defer-with-continuation",
    include_in_schema=False,
)
def defer_owner_truth_interview_with_continuation(
    request: Request,
    vault_id: str,
    session_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """Atomically save one explicit continuation pointer and enter cooldown.

    This remains an Owner-only, QA-only contract. It persists no transcript,
    question text, candidate content, model output, or provider payload, and
    it does not expose a public Echo action.
    """

    try:
        context = _owner_truth_saved_continuation_cue_context(request, vault_id=vault_id)
        preference_owner_id = _require_owner_truth_thread_preference_qa(request)
        if preference_owner_id != context.owner_subject_id:
            raise OwnerTruthSavedContinuationCueAccessDenied(
                "thread preference owner does not match saved continuation owner"
            )
        boundary_command, cue_command = _owner_truth_defer_with_continuation_commands(
            payload=payload,
            session_id=session_id,
        )
        with store.request_unit_of_work(
            correlation_id=(
                "owner-truth-defer-with-continuation:"
                f"{context.vault_id}:{boundary_command.session_id}"
            ),
            command_id=boundary_command.command_id,
        ):
            cue = OwnerTruthSavedContinuationCueService(
                store,
                enabled=True,
            ).create(context=context, command=cue_command)
            session = OwnerTruthThreadPreferenceService(
                store,
                enabled=True,
                cooldown_seconds=OWNER_TRUTH_THREAD_COOLDOWN_SECONDS,
            ).set_boundary(command=boundary_command, context=context).session
    except OwnerTruthSavedContinuationCueError as error:
        raise _owner_truth_saved_continuation_cue_http_error(error) from error
    except OwnerTruthThreadPreferenceError as error:
        raise _owner_truth_thread_preference_http_error(error) from error
    except OwnerTruthContractError as error:
        raise _owner_truth_interview_session_state_http_error(error) from error
    session_response = _owner_truth_interview_session_command_response(
        vault_id=context.vault_id,
        result=session,
    )
    try:
        automation = _owner_truth_review_batch_automation_after_qa_transition(
            request=request,
            session_id=boundary_command.session_id,
            transition_command_id=boundary_command.command_id,
            context=context,
        )
    except OwnerTruthContractError as error:
        raise _owner_truth_interview_session_state_http_error(error) from error
    session_response = _attach_owner_truth_review_batch_automation(
        response=session_response,
        automation=automation,
    )
    return JSONResponse(
        status_code=201 if session.outcome == "created" else 200,
        content={
            "schemaVersion": "owner-truth-defer-with-continuation-response-v1",
            "vaultId": context.vault_id,
            "cue": saved_continuation_cue_summary(cue),
            "receipt": session_response["receipt"],
            **(
                {"reviewBatchAutomation": session_response["reviewBatchAutomation"]}
                if "reviewBatchAutomation" in session_response
                else {}
            ),
        },
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/vaults/{vault_id}/interview-sessions/{session_id}/restore-do-not-ask",
    include_in_schema=False,
)
def restore_owner_truth_interview_do_not_ask(
    request: Request,
    vault_id: str,
    session_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """Restore only a confirmed ``doNotAsk`` boundary for the Vault Owner.

    The product UI must ask for confirmation before reaching this route. The
    route remains default-off with the natural-input contract and cannot reopen
    cooldown, skip-once, or ended sessions.
    """

    try:
        context = _owner_truth_interview_natural_input_context(request, vault_id=vault_id)
        command = _owner_truth_restore_do_not_ask_command(
            payload=payload,
            session_id=session_id,
        )
        with store.request_unit_of_work(
            correlation_id=(
                "owner-truth-interview-restore-do-not-ask:"
                f"{context.vault_id}:{command.session_id}"
            ),
            command_id=command.command_id,
        ):
            if (
                OWNER_TRUTH_THREAD_PREFERENCE_QA_ENABLED
                and str(request.headers.get("x-dreamjourney-qa-owner-truth") or "").strip() == "1"
            ):
                result = OwnerTruthThreadPreferenceService(
                    store,
                    enabled=True,
                    cooldown_seconds=OWNER_TRUTH_THREAD_COOLDOWN_SECONDS,
                ).restore_do_not_ask(command=command, context=context).session
            else:
                result = OwnerTruthConversationService(
                    store.owner_truth_conversation_repository()
                ).restore_do_not_ask_boundary(
                    command=command,
                    context=context,
                )
    except OwnerTruthThreadPreferenceError as error:
        raise _owner_truth_thread_preference_http_error(error) from error
    except OwnerTruthContractError as error:
        raise _owner_truth_interview_session_state_http_error(error) from error
    return JSONResponse(
        status_code=201 if result.outcome == "created" else 200,
        content=_owner_truth_interview_session_command_response(
            vault_id=context.vault_id,
            result=result,
        ),
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/vaults/{vault_id}/interview-sessions/{session_id}/restore-cooldown",
    include_in_schema=False,
)
def restore_owner_truth_interview_cooldown(
    request: Request,
    vault_id: str,
    session_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """Explicitly reopen an elapsed Owner cooldown in QA only.

    The client cannot provide or shorten ``cooldownUntil``.  A server-clock
    check and an existing paused session are both required before reopening.
    """

    try:
        context = _owner_truth_thread_preference_context(request, vault_id=vault_id)
        command = _owner_truth_restore_cooldown_command(payload=payload, session_id=session_id)
        result = OwnerTruthThreadPreferenceService(
            store,
            enabled=OWNER_TRUTH_THREAD_PREFERENCE_QA_ENABLED,
            cooldown_seconds=OWNER_TRUTH_THREAD_COOLDOWN_SECONDS,
        ).restore_cooldown(command=command, context=context).session
    except OwnerTruthThreadPreferenceError as error:
        raise _owner_truth_thread_preference_http_error(error) from error
    except OwnerTruthContractError as error:
        raise _owner_truth_interview_session_state_http_error(error) from error
    return JSONResponse(
        status_code=201 if result.outcome == "created" else 200,
        content=_owner_truth_interview_session_command_response(
            vault_id=context.vault_id,
            result=result,
        ),
        headers={"Cache-Control": "no-store"},
    )


@app.get(
    "/v2/vaults/{vault_id}/interview-review-batches/pending",
    include_in_schema=False,
)
def list_owner_truth_interview_pending_review_batches(
    request: Request,
    vault_id: str,
) -> JSONResponse:
    """Discover only same-owner formal batches awaiting acknowledgement.

    This is not Candidate discovery: the response contains operational handles
    for the existing acknowledgement command, never narratives, Sources,
    Candidates, MemoryVersions or Provider state.
    """

    try:
        context = _owner_truth_interview_pending_review_batch_inbox_context(
            request,
            vault_id=vault_id,
        )
        inbox = OwnerTruthInterviewPendingReviewBatchInboxReadService(store).read(
            context=context,
        )
    except OwnerTruthContractError as error:
        raise _owner_truth_interview_session_state_http_error(error) from error
    return JSONResponse(
        status_code=200,
        content=_owner_truth_interview_pending_review_batch_inbox_response(
            vault_id=context.vault_id,
            inbox=inbox,
        ),
        headers={"Cache-Control": "no-store"},
    )


@app.get(
    "/v2/vaults/{vault_id}/interview-review-batches/{review_batch_id}/candidate-review",
    include_in_schema=False,
)
def read_owner_truth_interview_candidate_review(
    request: Request,
    vault_id: str,
    review_batch_id: str,
) -> JSONResponse:
    """QA-only M0-A review read; it never turns a Candidate into a Memory."""

    try:
        context = _owner_truth_candidate_review_context(request, vault_id=vault_id)
        result = OwnerTruthInterviewCandidateReviewReadService(store).read(
            review_batch_id=review_batch_id,
            context=context,
        )
    except OwnerTruthContractError as error:
        raise _owner_truth_interview_candidate_review_http_error(error) from error
    return JSONResponse(
        status_code=200,
        content=_owner_truth_interview_candidate_review_read_response(
            vault_id=context.vault_id,
            result=result,
        ),
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/vaults/{vault_id}/interview-review-batches/{review_batch_id}/acknowledgement",
    include_in_schema=False,
)
def acknowledge_owner_truth_interview_review_batch(
    request: Request,
    vault_id: str,
    review_batch_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """Acknowledge one frozen batch through QA or captured formal natural input.

    The owner confirms that the five-turn/session-exit boundary is frozen. A
    QA header retains the existing QA lane; otherwise the route requires a
    captured ``echoTextInput`` decision. The action only advances private
    conversation state; it does not create a Source, Candidate, DecisionReceipt,
    MemoryVersion, or Provider effect.
    """

    try:
        context = _owner_truth_interview_review_batch_acknowledgement_context(
            request,
            vault_id=vault_id,
        )
        command = _owner_truth_acknowledge_interview_review_batch_command(
            payload=payload,
            review_batch_id=review_batch_id,
        )
        with store.request_unit_of_work(
            correlation_id=(
                "owner-truth-interview-review-batch-acknowledgement:"
                f"{context.vault_id}:{command.review_batch_id}"
            ),
            command_id=command.command_id,
        ):
            result = OwnerTruthConversationService(
                store.owner_truth_conversation_repository()
            ).acknowledge_review_batch(
                command=command,
                context=context,
            )
    except OwnerTruthContractError as error:
        raise _owner_truth_interview_session_state_http_error(error) from error
    except (TypeError, ValueError) as error:
        raise HTTPException(
            status_code=400,
            detail={"code": "ownerTruthInterviewSessionInvalid"},
        ) from error
    return JSONResponse(
        status_code=201 if result.outcome == "acknowledged" else 200,
        content=_owner_truth_interview_review_batch_acknowledgement_response(
            vault_id=context.vault_id,
            result=result,
        ),
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/vaults/{vault_id}/interview-review-batches/{review_batch_id}/candidate-proposal/admit",
    include_in_schema=False,
)
def admit_owner_truth_interview_review_batch_candidate_proposal(
    request: Request,
    vault_id: str,
    review_batch_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """Stage one acknowledged batch through a QA or captured formal boundary.

    This is intentionally after, not part of, acknowledgement.  It can create
    one immutable private conversation Source and one default-off extraction
    effect only.  It cannot return transcript text or create Candidates,
    decisions, MemoryVersions, public content, or provider requests.
    """

    try:
        context = _owner_truth_interview_candidate_proposal_admission_context(
            request,
            vault_id=vault_id,
        )
        command = _owner_truth_admit_interview_review_batch_candidate_proposal_command(
            payload=payload,
            review_batch_id=review_batch_id,
        )
        result = OwnerTruthInterviewCandidateProposalService(
            store,
            live_long_memory_enabled=settings.owner_truth_live_long_memory_pipeline_enabled,
        ).admit_review_batch(
            command=command,
            context=context,
        )
    except OwnerTruthContractError as error:
        raise _owner_truth_interview_candidate_proposal_http_error(error) from error
    except (TypeError, ValueError) as error:
        raise HTTPException(
            status_code=400,
            detail={"code": "ownerTruthInterviewCandidateProposalInvalid"},
        ) from error
    return JSONResponse(
        status_code=201 if result.outcome == "created" else 200,
        content=_owner_truth_interview_candidate_proposal_admission_response(
            vault_id=context.vault_id,
            result=result,
        ),
        headers={"Cache-Control": "no-store"},
    )


@app.get(
    "/v2/vaults/{vault_id}/interview-review-batches/{review_batch_id}/candidate-proposal/status",
    include_in_schema=False,
)
def read_owner_truth_interview_review_batch_candidate_proposal_status(
    request: Request,
    vault_id: str,
    review_batch_id: str,
) -> JSONResponse:
    """Read value-free proposal staging state through QA or formal policy.

    The response is limited to durable staging labels.  It never exposes the
    private review-batch narrative, Source/Candidate identifiers, extraction
    payloads, effect receipts, or Provider state, and it never executes the
    default-disabled extraction worker.
    """

    try:
        context = _owner_truth_interview_candidate_proposal_status_context(
            request,
            vault_id=vault_id,
        )
        status = OwnerTruthInterviewCandidateProposalStatusService(store).read_status(
            review_batch_id=review_batch_id,
            context=context,
        )
    except OwnerTruthContractError as error:
        raise _owner_truth_interview_candidate_proposal_http_error(error) from error
    except (TypeError, ValueError) as error:
        raise HTTPException(
            status_code=400,
            detail={"code": "ownerTruthInterviewCandidateProposalInvalid"},
        ) from error
    return JSONResponse(
        status_code=200,
        content=_owner_truth_interview_candidate_proposal_status_response(
            vault_id=context.vault_id,
            status=status,
        ),
        headers={"Cache-Control": "no-store"},
    )


@app.get(
    "/v2/vaults/{vault_id}/interview-candidate-confirmations",
    include_in_schema=False,
)
def list_owner_truth_interview_candidate_confirmations(
    request: Request,
    vault_id: str,
) -> JSONResponse:
    """List actionable formal confirmation batches for the active Vault Owner.

    The route returns no Candidate, Source, message or receipt data. A client
    must select one opaque batch handle and issue the existing per-batch read
    under the same captured release-policy feature.
    """

    try:
        context = _owner_truth_interview_candidate_confirmation_inbox_context(
            request,
            vault_id=vault_id,
        )
        inbox = OwnerTruthInterviewCandidateConfirmationInboxReadService(store).read(
            context=context,
        )
    except OwnerTruthContractError as error:
        raise _owner_truth_interview_candidate_review_http_error(error) from error
    return JSONResponse(
        status_code=200,
        content=_owner_truth_interview_candidate_confirmation_inbox_response(
            vault_id=context.vault_id,
            inbox=inbox,
        ),
        headers={"Cache-Control": "no-store"},
    )


@app.get(
    "/v2/vaults/{vault_id}/interview-memory-activation-inbox",
    include_in_schema=False,
)
def list_owner_truth_interview_candidate_memory_activation_inbox(
    request: Request,
    vault_id: str,
) -> JSONResponse:
    """List only formal confirmed Candidates still awaiting MemoryVersion.

    This is a recovery read for failed or interrupted explicit activation.
    The item contains only opaque batch/candidate handles; confirmation
    receipts, Candidate values, source provenance, and MemoryVersion IDs stay
    server-side.
    """

    try:
        context = _owner_truth_interview_candidate_memory_activation_inbox_context(
            request,
            vault_id=vault_id,
        )
        inbox = OwnerTruthInterviewCandidateMemoryActivationInboxReadService(store).read(
            context=context,
        )
    except OwnerTruthContractError as error:
        raise _owner_truth_interview_candidate_review_http_error(error) from error
    return JSONResponse(
        status_code=200,
        content=_owner_truth_interview_candidate_memory_activation_inbox_response(
            vault_id=context.vault_id,
            inbox=inbox,
        ),
        headers={"Cache-Control": "no-store"},
    )


@app.get(
    "/v2/vaults/{vault_id}/interview-memory-projection-recovery-inbox",
    include_in_schema=False,
)
def list_owner_truth_interview_candidate_memory_projection_recovery_inbox(
    request: Request,
    vault_id: str,
) -> JSONResponse:
    """List formal active MemoryVersions awaiting safe Projection materialization.

    The existing Projection worker remains the only recovery owner. This
    value-free route exposes a bounded ``rebuilding`` status so an interrupted
    async effect is discoverable without disclosing content or worker internals.
    """

    try:
        context = (
            _owner_truth_interview_candidate_memory_projection_recovery_inbox_context(
                request,
                vault_id=vault_id,
            )
        )
        inbox = (
            OwnerTruthInterviewCandidateMemoryProjectionRecoveryInboxReadService(
                store
            ).read(context=context)
        )
    except OwnerTruthContractError as error:
        raise _owner_truth_interview_candidate_review_http_error(error) from error
    return JSONResponse(
        status_code=200,
        content=(
            _owner_truth_interview_candidate_memory_projection_recovery_inbox_response(
                vault_id=context.vault_id,
                inbox=inbox,
            )
        ),
        headers={"Cache-Control": "no-store"},
    )


@app.get(
    "/v2/vaults/{vault_id}/interview-review-batches/{review_batch_id}/confirmation",
    include_in_schema=False,
)
def read_owner_truth_interview_candidate_confirmation(
    request: Request,
    vault_id: str,
    review_batch_id: str,
) -> JSONResponse:
    """Default-off product confirmation read for owner-reviewed Candidates.

    This is deliberately separate from the QA candidate-review route. A QA
    header alone cannot read it; the caller needs an allowed, captured
    ``ownerTruthCandidateReview`` release-policy decision.
    """

    try:
        context = _owner_truth_interview_candidate_confirmation_context(
            request,
            vault_id=vault_id,
        )
        result = OwnerTruthInterviewCandidateReviewReadService(store).read(
            review_batch_id=review_batch_id,
            context=context,
        )
    except OwnerTruthContractError as error:
        raise _owner_truth_interview_candidate_review_http_error(error) from error
    return JSONResponse(
        status_code=200,
        content=_owner_truth_interview_candidate_confirmation_read_response(
            vault_id=context.vault_id,
            result=result,
        ),
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/vaults/{vault_id}/interview-review-batches/{review_batch_id}/confirmation/batch-accept",
    include_in_schema=False,
)
def accept_owner_truth_interview_candidate_confirmation_batch(
    request: Request,
    vault_id: str,
    review_batch_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """Default-off product batch confirmation for ordinary Candidates.

    This formal path deliberately does not delegate to or share the QA route.
    It accepts a captured release-policy decision, records terminal Candidate
    receipts only, and never activates a MemoryVersion.
    """

    try:
        context = _owner_truth_interview_candidate_confirmation_write_context(
            request,
            vault_id=vault_id,
        )
        command = OwnerTruthInterviewCandidateBatchAcceptCommand(
            command_id=str(payload.get("commandId") or ""),
            review_batch_id=review_batch_id,
            selections=_owner_truth_interview_candidate_batch_selections(payload),
            reason_code="ownerConfirmedAtBoundary",
        )
        result = OwnerTruthInterviewCandidateBatchDecisionService(store).accept_selected(
            command=command,
            context=context,
        )
    except OwnerTruthContractError as error:
        raise _owner_truth_interview_candidate_review_http_error(error) from error
    return JSONResponse(
        status_code=201 if result.outcome == "created" else 200,
        content=_owner_truth_interview_candidate_confirmation_batch_decision_response(result),
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/vaults/{vault_id}/interview-review-batches/{review_batch_id}/"
    "confirmation/candidates/{candidate_id}/decision",
    include_in_schema=False,
)
def review_owner_truth_interview_candidate_confirmation_single(
    request: Request,
    vault_id: str,
    review_batch_id: str,
    candidate_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """Default-off formal decision for a sensitive/single-review Candidate.

    The route shares the candidate CAS and immutable receipt implementation
    with QA single review, but requires a captured product-policy decision and
    deliberately stops before MemoryVersion activation.
    """

    try:
        context = _owner_truth_interview_candidate_confirmation_single_decision_context(
            request,
            vault_id=vault_id,
        )
        command = OwnerTruthInterviewCandidateSingleReviewCommand(
            command_id=str(payload.get("commandId") or ""),
            review_batch_id=review_batch_id,
            candidate_id=candidate_id,
            expected_candidate_version=_owner_truth_candidate_expected_version(payload),
            action=CandidateReviewAction(str(payload.get("action") or "")),
            corrected_value=payload.get("correctedValue"),
            corrected_value_schema_version=str(
                payload.get("correctedValueSchemaVersion")
                or OWNER_TRUTH_SCHEMA_VERSION
            ),
            reason_code=str(payload.get("reasonCode") or "ownerConfirmedAtBoundary"),
            expected_memory_revision=_owner_truth_candidate_expected_memory_revision(
                payload
            ),
            expected_change_set_id=(
                str(payload.get("expectedChangeSetId") or "").strip() or None
            ),
            expected_proposal_hash=(
                str(payload.get("expectedProposalHash") or "").strip() or None
            ),
        )
        result = OwnerTruthInterviewCandidateSingleReviewService(store).review_single(
            command=command,
            context=context,
        )
    except OwnerTruthContractError as error:
        raise _owner_truth_interview_candidate_review_http_error(error) from error
    except (TypeError, ValueError) as error:
        raise _owner_truth_interview_candidate_review_http_error(
            OwnerTruthInterviewCandidateSingleReviewError(
                "single-review action is unsupported"
            )
        ) from error
    return JSONResponse(
        status_code=201 if result.outcome == "created" else 200,
        content=_owner_truth_interview_candidate_confirmation_single_review_response(result),
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/vaults/{vault_id}/interview-review-batches/{review_batch_id}/"
    "confirmation/candidates/{candidate_id}/memory-activation",
    include_in_schema=False,
)
def activate_owner_truth_interview_candidate_confirmation_memory(
    request: Request,
    vault_id: str,
    review_batch_id: str,
    candidate_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """Default-off explicit activation after formal batch confirmation.

    Batch confirmation remains receipt-only. This later command can activate
    only an accepted/corrected receipt linked to the exact formal review batch;
    QA-only receipt links and arbitrary Candidate IDs are rejected.
    """

    try:
        context = _owner_truth_interview_candidate_confirmation_activation_context(
            request,
            vault_id=vault_id,
        )
        command = _owner_truth_interview_candidate_confirmation_activation_command(
            payload=payload,
            review_batch_id=review_batch_id,
            candidate_id=candidate_id,
        )
        result = OwnerTruthInterviewCandidateMemoryActivationService(store).activate(
            command=command,
            context=context,
        )
    except OwnerTruthContractError as error:
        raise _owner_truth_interview_candidate_review_http_error(error) from error
    return JSONResponse(
        status_code=201 if result.outcome == "created" else 200,
        content=_owner_truth_interview_candidate_confirmation_memory_activation_response(
            result
        ),
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/vaults/{vault_id}/interview-review-batches/{review_batch_id}/candidate-review/batch-accept",
    include_in_schema=False,
)
def accept_owner_truth_interview_candidate_batch(
    request: Request,
    vault_id: str,
    review_batch_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """QA-only partial acceptance for standard M0-A Candidates.

    It records terminal Candidate decisions and immutable receipts only. The
    existing initial-Memory activation route remains a separate Authority step.
    """

    try:
        context = _owner_truth_candidate_review_context(request, vault_id=vault_id)
        command = OwnerTruthInterviewCandidateBatchAcceptCommand(
            command_id=str(payload.get("commandId") or ""),
            review_batch_id=review_batch_id,
            selections=_owner_truth_interview_candidate_batch_selections(payload),
            reason_code=str(payload.get("reasonCode") or "ownerReviewed"),
        )
        result = OwnerTruthInterviewCandidateBatchDecisionService(store).accept_selected(
            command=command,
            context=context,
        )
    except OwnerTruthContractError as error:
        raise _owner_truth_interview_candidate_review_http_error(error) from error
    return JSONResponse(
        status_code=201 if result.outcome == "created" else 200,
        content=_owner_truth_interview_candidate_batch_decision_response(result),
    )


@app.post(
    "/v2/vaults/{vault_id}/interview-review-batches/{review_batch_id}/candidate-review/candidates/{candidate_id}/decision",
    include_in_schema=False,
)
def review_owner_truth_interview_candidate_single(
    request: Request,
    vault_id: str,
    review_batch_id: str,
    candidate_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """QA-only sensitive/explicit-single M0-A Candidate decision."""

    try:
        context = _owner_truth_candidate_review_context(request, vault_id=vault_id)
        command = OwnerTruthInterviewCandidateSingleReviewCommand(
            command_id=str(payload.get("commandId") or ""),
            review_batch_id=review_batch_id,
            candidate_id=candidate_id,
            expected_candidate_version=_owner_truth_candidate_expected_version(payload),
            action=CandidateReviewAction(str(payload.get("action") or "")),
            corrected_value=payload.get("correctedValue"),
            corrected_value_schema_version=str(
                payload.get("correctedValueSchemaVersion")
                or OWNER_TRUTH_SCHEMA_VERSION
            ),
            reason_code=str(payload.get("reasonCode") or "ownerReviewed"),
        )
        result = OwnerTruthInterviewCandidateSingleReviewService(store).review_single(
            command=command,
            context=context,
        )
    except OwnerTruthContractError as error:
        raise _owner_truth_interview_candidate_review_http_error(error) from error
    except (TypeError, ValueError) as error:
        raise _owner_truth_interview_candidate_review_http_error(
            OwnerTruthInterviewCandidateSingleReviewError(
                "single-review action is unsupported"
            )
        ) from error
    return JSONResponse(
        status_code=201 if result.outcome == "created" else 200,
        content=_owner_truth_interview_candidate_single_review_response(result),
    )


@app.get(
    "/v2/vaults/{vault_id}/memory-projection",
    include_in_schema=False,
)
def read_owner_truth_memory_projection(
    request: Request,
    vault_id: str,
) -> Dict[str, Any]:
    """QA-only read of the default-off MemoryVersion compatibility projection."""

    try:
        context = _owner_truth_memory_projection_context(request, vault_id=vault_id)
        snapshot = OwnerTruthMemoryProjectionService(store).read(context=context)
    except OwnerTruthMemoryProjectionError as error:
        raise _owner_truth_memory_projection_http_error(error) from error
    return {
        "schemaVersion": "owner-truth-memory-projection-read-v1",
        "projection": projection_summary(snapshot),
    }


@app.post(
    "/v2/vaults/{vault_id}/memory-projection/rebuild",
    include_in_schema=False,
)
def rebuild_owner_truth_memory_projection(
    request: Request,
    vault_id: str,
) -> Dict[str, Any]:
    """QA-only deterministic rebuild; no public KBLite or Context read switch."""

    try:
        context = _owner_truth_memory_projection_context(request, vault_id=vault_id)
        result = OwnerTruthMemoryProjectionService(store).rebuild(context=context)
    except OwnerTruthMemoryProjectionError as error:
        raise _owner_truth_memory_projection_http_error(error) from error
    return {
        "schemaVersion": "owner-truth-memory-projection-rebuild-v1",
        "outcome": result.outcome,
        "projection": projection_summary(result.snapshot),
    }


@app.get(
    "/v2/vaults/{vault_id}/kblite-compatibility",
    include_in_schema=False,
)
def read_owner_truth_kblite_compatibility(
    request: Request,
    vault_id: str,
) -> Dict[str, Any]:
    """QA-only summary of the default-off, read-only KBLite compatibility view."""

    try:
        context = _owner_truth_kblite_compatibility_context(request, vault_id=vault_id)
        compatibility = OwnerTruthKBLiteCompatibilityReadService(
            store,
            enabled=True,
        ).read(context=context)
    except OwnerTruthMemoryProjectionError as error:
        raise _owner_truth_memory_projection_http_error(error) from error
    return {
        "schemaVersion": "owner-truth-kblite-compatibility-read-v1",
        "compatibility": kblite_compatibility_summary(compatibility),
    }


@app.get(
    "/v2/vaults/{vault_id}/kblite-compatibility/read-envelope",
    include_in_schema=False,
)
def read_owner_truth_kblite_compatibility_envelope(
    request: Request,
    vault_id: str,
) -> JSONResponse:
    """QA-only, cacheable Projection read contract for the isolated iOS cohort.

    This route remains invisible and default-off.  It does not alter legacy
    KBLite snapshot/change routes or public Echo context selection.
    """

    try:
        context = _owner_truth_kblite_compatibility_context(request, vault_id=vault_id)
        compatibility = OwnerTruthKBLiteCompatibilityReadService(
            store,
            enabled=True,
        ).read(context=context)
        envelope = kblite_compatibility_read_envelope(compatibility)
    except OwnerTruthMemoryProjectionError as error:
        raise _owner_truth_memory_projection_http_error(error) from error
    return JSONResponse(
        content=envelope,
        headers={"Cache-Control": "no-store"},
    )


@app.get(
    "/v2/vaults/{vault_id}/context-shadow",
    include_in_schema=False,
)
def read_owner_truth_context_shadow(
    request: Request,
    vault_id: str,
) -> Dict[str, Any]:
    """QA-only citation selection plan; legacy Context behavior is untouched."""

    try:
        context = _owner_truth_context_shadow_context(request, vault_id=vault_id)
        shadow = OwnerTruthContextShadowReadService(store, enabled=True).read(context=context)
    except OwnerTruthMemoryProjectionError as error:
        raise _owner_truth_memory_projection_http_error(error) from error
    return {
        "schemaVersion": "owner-truth-context-shadow-read-v1",
        "contextShadow": context_shadow_summary(shadow),
    }


@app.post(
    "/v2/vaults/{vault_id}/context-shadow/build",
    include_in_schema=False,
)
def build_owner_truth_context_shadow(
    request: Request,
    vault_id: str,
    payload: Dict[str, Any],
) -> Dict[str, Any]:
    """QA-only Context V4 shadow build; the public Context Packet is untouched."""

    try:
        context = _owner_truth_context_shadow_context(request, vault_id=vault_id)
        shadow = OwnerTruthContextShadowBuildService(
            store,
            enabled=True,
            hybrid_ranker=_owner_truth_memory_search_hybrid_ranker(),
        ).build(
            context=context,
            payload=payload,
        )
    except OwnerTruthMemoryProjectionError as error:
        raise _owner_truth_memory_projection_http_error(error) from error
    return {
        "schemaVersion": "owner-truth-context-shadow-build-response-v1",
        "contextShadow": context_shadow_build_summary(shadow),
    }


@app.post(
    "/v2/vaults/{vault_id}/context-shadow/compare",
    include_in_schema=False,
)
def compare_owner_truth_context_shadow(
    request: Request,
    vault_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """QA-only V1/V4 Context correlation without returning either Context body."""

    try:
        context = _owner_truth_context_shadow_context(request, vault_id=vault_id)
        comparison = OwnerTruthContextShadowCompareService(
            store,
            settings,
            enabled=True,
        ).compare(context=context, payload=payload)
    except OwnerTruthMemoryProjectionError as error:
        raise _owner_truth_memory_projection_http_error(error) from error
    return JSONResponse(
        content={
            "schemaVersion": "owner-truth-context-shadow-compare-response-v1",
            "contextComparison": comparison,
        },
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/vaults/{vault_id}/context-shadow/materialize",
    include_in_schema=False,
)
def materialize_owner_truth_context_shadow(
    request: Request,
    vault_id: str,
    payload: Dict[str, Any],
) -> Dict[str, Any]:
    """QA-only confirmed-memory materialization metadata.

    The service creates bounded model input in-process from current confirmed
    Projection entries. The HTTP response intentionally remains value-free, so
    QA evidence cannot contain the query or personal memory body.
    """

    try:
        context = _owner_truth_context_shadow_context(request, vault_id=vault_id)
        materialization = OwnerTruthContextMaterializationService(
            store,
            enabled=True,
            hybrid_ranker=_owner_truth_memory_search_hybrid_ranker(),
        ).build(
            context=context,
            payload=payload,
        )
    except OwnerTruthMemoryProjectionError as error:
        raise _owner_truth_memory_projection_http_error(error) from error
    return JSONResponse(
        content={
            "schemaVersion": "owner-truth-context-materialization-response-v1",
            "contextMaterialization": context_materialization_summary(materialization),
        },
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/vaults/{vault_id}/interview-sessions/{session_id}/turn-context/prepare",
    include_in_schema=False,
)
def prepare_owner_truth_interview_turn_context(
    request: Request,
    vault_id: str,
    session_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """QA-only binding of a current interview turn to confirmed Projection Context.

    This route returns only value-free preparation metadata.  The bounded
    confirmed-memory text stays in-process, no provider receives it, and the
    legacy public Context/Echo path remains unchanged.
    """

    try:
        context = _owner_truth_context_shadow_context(request, vault_id=vault_id)
        result = OwnerTruthInterviewTurnContextService(store, enabled=True).prepare(
            session_id=session_id,
            context=context,
            payload=payload,
        )
    except OwnerTruthConversationError as error:
        raise _owner_truth_interview_session_state_http_error(error) from error
    except OwnerTruthMemoryProjectionError as error:
        raise _owner_truth_memory_projection_http_error(error) from error
    return JSONResponse(
        content={
            "schemaVersion": "owner-truth-interview-turn-context-prepare-response-v1",
            "interviewTurnContext": interview_turn_context_summary(result),
        },
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/vaults/{vault_id}/answer-citation-receipts",
    include_in_schema=False,
)
def record_owner_truth_answer_citation(
    request: Request,
    vault_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """Persist hash-only citation proof for QA or server-authorized pilot Echo.

    This endpoint never generates an answer.  The normal closed-pilot path is
    bound to the same confirmed Projection materialization as Context
    authority; the explicit QA header retains its existing shadow behavior.
    """

    try:
        context = _owner_truth_answer_citation_context(
            request,
            vault_id=vault_id,
            allow_closed_pilot=True,
        )
        command = OwnerTruthAnswerCitationCommand(
            command_id=payload.get("commandId"),
            answer_text=payload.get("answerText"),
            context_trace_id=payload.get("contextTraceId"),
        )
        result = OwnerTruthAnswerCitationService(store, enabled=True).record(
            context=context,
            command=command,
            context_payload={
                "intent": payload.get("intent"),
                "query": payload.get("query"),
                "selectionMode": payload.get("selectionMode"),
            },
        )
    except OwnerTruthMemoryProjectionError as error:
        raise _owner_truth_answer_citation_http_error(error) from error
    return JSONResponse(
        status_code=201 if result.outcome == "created" else 200,
        content={
            "schemaVersion": "owner-truth-answer-citation-receipt-response-v1",
            "status": result.outcome,
            "answerCitation": answer_citation_summary(result),
        },
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/vaults/{vault_id}/answers/{answer_id}/feedback",
    include_in_schema=False,
)
def record_owner_truth_answer_feedback(
    request: Request,
    vault_id: str,
    answer_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """Record a value-free Owner feedback receipt for one QA-only answer.

    This endpoint is intentionally hidden with the same Owner QA gate as the
    answer/citation receipt.  It does not expose public Echo feedback, accept
    free text, or aggregate product metrics.
    """

    try:
        context = _owner_truth_answer_citation_context(request, vault_id=vault_id)
        command = OwnerTruthAnswerFeedbackCommand(
            command_id=payload.get("commandId"),
            answer_id=answer_id,
            helpful=payload.get("helpful"),
        )
        result = OwnerTruthAnswerFeedbackService(store, enabled=True).record(
            context=context,
            command=command,
        )
    except OwnerTruthMemoryProjectionError as error:
        raise _owner_truth_answer_feedback_http_error(error) from error
    return JSONResponse(
        status_code=201 if result.outcome == "created" else 200,
        content={
            "schemaVersion": "owner-truth-answer-feedback-receipt-response-v1",
            "status": result.outcome,
            "answerFeedback": answer_feedback_summary(result),
        },
        headers={"Cache-Control": "no-store"},
    )


@app.get(
    "/v2/vaults/{vault_id}/answers/{answer_id}/citations",
    include_in_schema=False,
)
def read_owner_truth_answer_citations(
    request: Request,
    vault_id: str,
    answer_id: str,
) -> JSONResponse:
    """Read value-minimized citation currentness for QA or closed-pilot Echo."""

    try:
        context = _owner_truth_answer_citation_context(
            request,
            vault_id=vault_id,
            allow_closed_pilot=True,
        )
        result = OwnerTruthAnswerCitationReadService(store, enabled=True).read(
            context=context,
            answer_id=answer_id,
        )
    except OwnerTruthMemoryProjectionError as error:
        raise _owner_truth_answer_citation_read_http_error(error) from error
    return JSONResponse(
        content={
            "schemaVersion": "owner-truth-answer-citation-read-response-v1",
            "answerCitation": answer_citation_read_summary(result),
        },
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/vaults/{vault_id}/memory-versions/{memory_version_id}/knowledge-dimension-confirmations",
    include_in_schema=False,
)
def confirm_owner_truth_knowledge_dimension(
    request: Request,
    vault_id: str,
    memory_version_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """Record one explicit, immutable Owner classification in the M0-B QA lane.

    This does not alter a MemoryVersion or expose a public recommendation/Echo
    feature.  The service binds the receipt to the current projection hash and
    Postgres revalidates the authoritative current-version record on insert.
    """

    try:
        context = _owner_truth_knowledge_dimension_confirmation_context(
            request,
            vault_id=vault_id,
        )
        command = OwnerTruthKnowledgeDimensionConfirmationCommand(
            command_id=payload.get("commandId"),
            expected_content_hash=payload.get("expectedContentHash"),
            dimension=payload.get("dimension"),
            covered_facets=tuple(payload.get("coveredFacets") or ()),
            confirmation_method=payload.get("confirmationMethod")
            or "ownerExplicitSelection",
            ui_schema_version=payload.get("uiSchemaVersion")
            or "knowledge-dimension-review-v1",
        )
        result = OwnerTruthKnowledgeDimensionConfirmationService(
            store,
            enabled=True,
        ).confirm(
            context=context,
            memory_version_id=memory_version_id,
            command=command,
        )
    except OwnerTruthKnowledgeDimensionConfirmationError as error:
        raise _owner_truth_knowledge_dimension_confirmation_http_error(error) from error
    return JSONResponse(
        status_code=201 if result.outcome == "created" else 200,
        content={
            "schemaVersion": "owner-truth-knowledge-dimension-confirmation-response-v1",
            "status": result.outcome,
            "confirmation": knowledge_dimension_confirmation_summary(result),
        },
        headers={"Cache-Control": "no-store"},
    )


_OWNER_TRUTH_KNOWLEDGE_RECOMMENDATION_CANDIDATE_FIELDS = frozenset(
    {
        "candidateId",
        "slot",
        "threadId",
        "targetDimension",
        "missingFacet",
        "questionTemplateId",
        "evidenceKind",
        "evidenceRefs",
        "reasonCode",
        "explicitIntentPriority",
        "continuityScore",
        "importanceScore",
        "isAccessible",
        "isDoNotAsk",
        "isInCooldown",
        "consecutiveSkipCount",
        "wasReopenedByUser",
        "isSensitive",
        "hasRecentUserConsent",
        "isAiInferenceOnly",
        "isDeleted",
        "isRevoked",
        "isDisputed",
        "isMinorRisk",
        "requiresPersona",
        "expiresAt",
    }
)

_OWNER_TRUTH_KNOWLEDGE_RECOMMENDATION_READ_FIELDS = frozenset(
    {
        "candidates",
        "crisisActive",
    }
)
_OWNER_TRUTH_KNOWLEDGE_RECOMMENDATION_PLAN_FIELDS = frozenset({"crisisActive"})
_OWNER_TRUTH_KNOWLEDGE_RECOMMENDATION_ACTIVATION_FIELDS = frozenset(
    {
        "commandId",
        "expectedCandidateId",
        "slot",
        "expectedSessionVersion",
    }
)
_OWNER_TRUTH_KNOWLEDGE_RECOMMENDATION_FEEDBACK_FIELDS = frozenset(
    {
        "commandId",
        "expectedCandidateId",
        "feedbackAction",
        "feedbackReason",
        "expectedSessionVersion",
    }
)
_OWNER_TRUTH_GUIDED_RECOMMENDATION_FEEDBACK_FIELDS = frozenset(
    {
        "commandId",
        "recommendationSetId",
        "slot",
        "feedbackAction",
        "feedbackReason",
    }
)
_OWNER_TRUTH_GUIDED_RECOMMENDATION_ACTIVATION_FIELDS = frozenset(
    {
        "commandId",
        "recommendationSetId",
        "slot",
    }
)
_OWNER_TRUTH_SAVED_CONTINUATION_CUE_FIELDS = frozenset(
    {
        "commandId",
        "threadId",
        "expectedSessionVersion",
        "memoryVersionId",
        "targetDimension",
        "missingFacet",
    }
)


def _owner_truth_knowledge_recommendation_candidate(
    payload: Any,
    *,
    owner_subject_id: str,
    vault_id: str,
) -> RecommendationCandidate:
    """Parse a strict, value-free candidate envelope for hidden QA only."""

    if not isinstance(payload, dict):
        raise OwnerTruthKnowledgeRecommendationReadError("recommendation candidate must be an object")
    unsupported = sorted(set(payload).difference(_OWNER_TRUTH_KNOWLEDGE_RECOMMENDATION_CANDIDATE_FIELDS))
    if unsupported:
        raise OwnerTruthKnowledgeRecommendationReadError(
            "recommendation candidate contains unsupported fields"
        )
    evidence_refs = payload.get("evidenceRefs")
    if not isinstance(evidence_refs, list):
        raise OwnerTruthKnowledgeRecommendationReadError("recommendation candidate evidenceRefs must be a list")
    expires_at = payload.get("expiresAt")
    if expires_at is not None:
        if not isinstance(expires_at, str):
            raise OwnerTruthKnowledgeRecommendationReadError(
                "recommendation candidate expiresAt must be an ISO timestamp"
            )
        try:
            expires_at = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
        except ValueError as error:
            raise OwnerTruthKnowledgeRecommendationReadError(
                "recommendation candidate expiresAt must be an ISO timestamp"
            ) from error
        if expires_at.tzinfo is None:
            raise OwnerTruthKnowledgeRecommendationReadError(
                "recommendation candidate expiresAt must include a timezone"
            )
    return RecommendationCandidate(
        candidate_id=payload.get("candidateId"),
        owner_subject_id=owner_subject_id,
        vault_id=vault_id,
        slot=payload.get("slot"),
        thread_id=payload.get("threadId"),
        target_dimension=payload.get("targetDimension"),
        missing_facet=payload.get("missingFacet"),
        question_template_id=payload.get("questionTemplateId"),
        evidence_kind=payload.get("evidenceKind"),
        evidence_refs=tuple(evidence_refs),
        reason_code=payload.get("reasonCode"),
        explicit_intent_priority=payload.get("explicitIntentPriority", 0),
        continuity_score=payload.get("continuityScore", 0),
        importance_score=payload.get("importanceScore", 0),
        is_accessible=payload.get("isAccessible", True),
        is_do_not_ask=payload.get("isDoNotAsk", False),
        is_in_cooldown=payload.get("isInCooldown", False),
        consecutive_skip_count=payload.get("consecutiveSkipCount", 0),
        was_reopened_by_user=payload.get("wasReopenedByUser", False),
        is_sensitive=payload.get("isSensitive", False),
        has_recent_user_consent=payload.get("hasRecentUserConsent", False),
        is_ai_inference_only=payload.get("isAiInferenceOnly", False),
        is_deleted=payload.get("isDeleted", False),
        is_revoked=payload.get("isRevoked", False),
        is_disputed=payload.get("isDisputed", False),
        is_minor_risk=payload.get("isMinorRisk", False),
        requires_persona=payload.get("requiresPersona", False),
        expires_at=expires_at,
    )


@app.post(
    "/v2/vaults/{vault_id}/knowledge-recommendations/read",
    include_in_schema=False,
)
def read_owner_truth_knowledge_recommendations(
    request: Request,
    vault_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """Read receipt-bound M0-B selection policy without exposing Echo UI.

    This is a default-off QA adapter. It only renders a deterministic,
    policy-owned question template; it does not read private text, write a
    recommendation record, call a provider, or alter a ConversationThread,
    Candidate, DecisionReceipt, MemoryVersion, or projection.
    """

    try:
        context = _owner_truth_knowledge_recommendation_read_context(
            request,
            vault_id=vault_id,
        )
        unsupported = sorted(
            set(payload).difference(_OWNER_TRUTH_KNOWLEDGE_RECOMMENDATION_READ_FIELDS)
        )
        if unsupported:
            raise OwnerTruthKnowledgeRecommendationReadError(
                "knowledge recommendation read contains unsupported fields"
            )
        raw_candidates = payload.get("candidates")
        if not isinstance(raw_candidates, list):
            raise OwnerTruthKnowledgeRecommendationReadError("candidates must be a list")
        candidates = tuple(
            _owner_truth_knowledge_recommendation_candidate(
                item,
                owner_subject_id=context.owner_subject_id,
                vault_id=context.vault_id,
            )
            for item in raw_candidates
        )
        result = OwnerTruthKnowledgeRecommendationReadService(store).read(
            context=context,
            candidates=candidates,
            crisis_active=payload.get("crisisActive", False),
        )
    except OwnerTruthContractError as error:
        raise _owner_truth_knowledge_recommendation_read_http_error(error) from error
    return JSONResponse(
        status_code=200,
        content={
            "schemaVersion": "owner-truth-knowledge-recommendation-read-response-v1",
            "vaultId": context.vault_id,
            "recommendations": result.value_free_summary(),
        },
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/vaults/{vault_id}/knowledge-recommendations/plan",
    include_in_schema=False,
)
def plan_owner_truth_knowledge_recommendations(
    request: Request,
    vault_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """QA-only server-planned M0-B recommendations with no caller candidates.

    This route is default-off and value-free. It reads only the current Owner
    Truth coverage plus active/open interview authority and renders a static
    policy question; it does not expose private text, persist recommendations,
    call a provider, or change Echo.
    """

    try:
        context = _owner_truth_knowledge_recommendation_plan_context(
            request,
            vault_id=vault_id,
        )
        unsupported = sorted(
            set(payload).difference(_OWNER_TRUTH_KNOWLEDGE_RECOMMENDATION_PLAN_FIELDS)
        )
        if unsupported:
            raise OwnerTruthKnowledgeRecommendationReadError(
                "knowledge recommendation plan contains unsupported fields"
            )
        result = OwnerTruthKnowledgeRecommendationReadService(store).plan(
            context=context,
            crisis_active=payload.get("crisisActive", False),
        )
    except OwnerTruthContractError as error:
        raise _owner_truth_knowledge_recommendation_plan_http_error(error) from error
    summary = result.value_free_summary()
    summary["candidateSource"] = "serverPlanned"
    summary["plannerSchemaVersion"] = OWNER_TRUTH_KNOWLEDGE_RECOMMENDATION_PLAN_SCHEMA_VERSION
    return JSONResponse(
        status_code=200,
        content={
            "schemaVersion": "owner-truth-knowledge-recommendation-plan-response-v1",
            "vaultId": context.vault_id,
            "recommendations": summary,
        },
        headers={"Cache-Control": "no-store"},
    )


@app.get(
    "/v2/vaults/{vault_id}/guided-recommendations",
    include_in_schema=False,
)
def get_owner_truth_guided_recommendations(
    request: Request,
    vault_id: str,
) -> JSONResponse:
    """Return at most two approved, display-safe M0-B prompts.

    This is the formal product presentation boundary for the existing
    server-side planner. It remains default-off behind its own captured
    release-policy feature and intentionally omits all candidate, evidence,
    reason, dimension and policy metadata.
    """

    try:
        context = _owner_truth_guided_recommendation_presentation_context(
            request,
            vault_id=vault_id,
        )
        result = OwnerTruthKnowledgeRecommendationReadService(store).plan(
            context=context,
        )
    except OwnerTruthContractError as error:
        raise _owner_truth_guided_recommendation_presentation_http_error(error) from error

    recommendations: list[dict[str, str]] = []
    recommendation_set_id: str | None = None
    if result.selection is not None:
        recommendation_set_id = guided_recommendation_set_id(
            context=context,
            authority_epoch=result.dimension_read.authority_epoch,
            decisions=result.selection.selected,
        )
        for decision in result.selection.selected:
            prompt = decision.presentation()
            recommendations.append(
                {
                    "slot": decision.slot.value,
                    "label": prompt.label,
                    "question": prompt.question,
                }
            )

    return JSONResponse(
        status_code=200,
        content={
            "schemaVersion": "owner-truth-guided-recommendation-presentation-response-v2",
            "vaultId": context.vault_id,
            "state": result.state.value,
            "recommendationSetId": recommendation_set_id,
            "recommendations": recommendations,
        },
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/vaults/{vault_id}/guided-recommendations/activate",
    include_in_schema=False,
)
def activate_owner_truth_guided_recommendation(
    request: Request,
    vault_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """Bind one display-safe prompt without treating it as Owner narration.

    The public client may name only an opaque recommendation-set binding and
    slot. The server re-plans, derives the private candidate/session authority,
    and stores the existing append-only selection receipt. It never accepts or
    writes the rendered assistant question, free-form user text, evidence, or
    internal conversation identifiers.
    """

    try:
        context = _owner_truth_guided_recommendation_presentation_context(
            request,
            vault_id=vault_id,
        )
        unsupported = sorted(
            set(payload).difference(_OWNER_TRUTH_GUIDED_RECOMMENDATION_ACTIVATION_FIELDS)
        )
        if unsupported:
            raise OwnerTruthKnowledgeRecommendationActivationError(
                "guided recommendation activation contains unsupported fields"
            )
        command = OwnerTruthGuidedRecommendationActivationCommand(
            command_id=str(payload.get("commandId") or ""),
            recommendation_set_id=str(payload.get("recommendationSetId") or ""),
            slot=payload.get("slot"),
        )
        result = OwnerTruthGuidedRecommendationActivationService(store).activate(
            context=context,
            command=command,
        )
    except OwnerTruthKnowledgeRecommendationActivationError as error:
        raise _owner_truth_guided_recommendation_activation_http_error(error) from error
    return JSONResponse(
        status_code=201 if result.outcome == "created" else 200,
        content={
            "schemaVersion": "owner-truth-guided-recommendation-activation-response-v1",
            "vaultId": context.vault_id,
            "activation": result.value_free_summary(),
        },
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/vaults/{vault_id}/guided-recommendations/feedback",
    include_in_schema=False,
)
def submit_owner_truth_guided_recommendation_feedback(
    request: Request,
    vault_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """Persist one display-safe prompt action without exposing planner internals.

    ``defer`` + ``timing`` is the sole presentation action that can enter a
    short cooldown. The server derives its continuation anchor from the
    current Owner-confirmed plan; clients never provide session or evidence
    identifiers.
    """

    try:
        context = _owner_truth_guided_recommendation_presentation_context(
            request,
            vault_id=vault_id,
        )
        unsupported = sorted(
            set(payload).difference(_OWNER_TRUTH_GUIDED_RECOMMENDATION_FEEDBACK_FIELDS)
        )
        if unsupported:
            raise OwnerTruthKnowledgeRecommendationFeedbackError(
                "guided recommendation feedback contains unsupported fields"
            )
        command = OwnerTruthGuidedRecommendationFeedbackCommand(
            command_id=str(payload.get("commandId") or ""),
            recommendation_set_id=str(payload.get("recommendationSetId") or ""),
            slot=payload.get("slot"),
            feedback_action=payload.get("feedbackAction"),
            feedback_reason=payload.get("feedbackReason"),
        )
        result = OwnerTruthKnowledgeRecommendationFeedbackService(
            store,
            enabled=True,
            thread_cooldown_seconds=OWNER_TRUTH_THREAD_COOLDOWN_SECONDS,
        ).submit_guided_presentation(context=context, command=command)
    except OwnerTruthKnowledgeRecommendationFeedbackError as error:
        raise _owner_truth_guided_recommendation_feedback_http_error(error) from error
    return JSONResponse(
        status_code=201 if result.outcome == "created" else 200,
        content={
            "schemaVersion": "owner-truth-guided-recommendation-feedback-response-v1",
            "vaultId": context.vault_id,
            "feedback": {"status": result.outcome},
        },
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/vaults/{vault_id}/thread-summaries/read",
    include_in_schema=False,
)
def read_owner_truth_thread_summaries(
    request: Request,
    vault_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """Read the value-free Phase 4A thread map without exposing product UI.

    The projection is rebuildable and never merges or writes Owner Truth
    records. It only returns current Thread/session state, confirmed-memory
    anchors, and conservative reversible associations for explicit QA.
    """

    try:
        context = _owner_truth_thread_summary_read_context(request, vault_id=vault_id)
        if payload:
            raise OwnerTruthThreadSummaryError("thread summary read contains unsupported fields")
        result = OwnerTruthThreadSummaryReadService(store).read(context=context)
    except OwnerTruthContractError as error:
        raise _owner_truth_thread_summary_read_http_error(error) from error
    return JSONResponse(
        status_code=200,
        content={
            "schemaVersion": "owner-truth-thread-summary-read-response-v1",
            "vaultId": context.vault_id,
            "threadSummaries": result.value_free_summary(),
        },
        headers={"Cache-Control": "no-store"},
    )


_OWNER_TRUTH_THREAD_SUMMARY_PROJECTION_FIELDS = frozenset()


@app.post(
    "/v2/vaults/{vault_id}/thread-summary-projections/rebuild",
    include_in_schema=False,
)
def rebuild_owner_truth_thread_summary_projection(
    request: Request,
    vault_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """QA-only rebuild of the private, content-free Phase 4A checkpoint."""

    try:
        context = _owner_truth_thread_summary_projection_context(request, vault_id=vault_id)
        unsupported = sorted(set(payload).difference(_OWNER_TRUTH_THREAD_SUMMARY_PROJECTION_FIELDS))
        if unsupported:
            raise OwnerTruthThreadSummaryError(
                "thread summary projection rebuild contains unsupported fields"
            )
        result = OwnerTruthThreadSummaryProjectionService(store).rebuild(context=context)
    except OwnerTruthContractError as error:
        raise _owner_truth_thread_summary_projection_http_error(error) from error
    return JSONResponse(
        status_code=200,
        content={
            "schemaVersion": "owner-truth-thread-summary-projection-rebuild-response-v1",
            "vaultId": context.vault_id,
            "threadSummaryProjection": result.value_free_summary(),
        },
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/vaults/{vault_id}/thread-summary-projections/read",
    include_in_schema=False,
)
def read_owner_truth_thread_summary_projection(
    request: Request,
    vault_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """QA-only current checkpoint read; stale source state fails closed."""

    try:
        context = _owner_truth_thread_summary_projection_context(request, vault_id=vault_id)
        unsupported = sorted(set(payload).difference(_OWNER_TRUTH_THREAD_SUMMARY_PROJECTION_FIELDS))
        if unsupported:
            raise OwnerTruthThreadSummaryError(
                "thread summary projection read contains unsupported fields"
            )
        projection = OwnerTruthThreadSummaryProjectionService(store).read(context=context)
    except OwnerTruthContractError as error:
        raise _owner_truth_thread_summary_projection_http_error(error) from error
    return JSONResponse(
        status_code=200,
        content={
            "schemaVersion": "owner-truth-thread-summary-projection-read-response-v1",
            "vaultId": context.vault_id,
            "threadSummaryProjection": {
                "state": "ready" if projection is not None else "rebuilding",
                "projection": projection.value_free_summary() if projection is not None else None,
            },
        },
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/vaults/{vault_id}/interview-sessions/{session_id}/outcome/read",
    include_in_schema=False,
)
def read_owner_truth_interview_session_outcome(
    request: Request,
    vault_id: str,
    session_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """Read a value-free Phase 4C session result without changing Echo UI."""

    try:
        context = _owner_truth_interview_session_outcome_read_context(
            request,
            vault_id=vault_id,
        )
        if payload:
            raise OwnerTruthInterviewSessionOutcomeReadError(
                "session outcome read contains unsupported fields"
            )
        result = OwnerTruthInterviewSessionOutcomeReadService(store).read(
            session_id=session_id,
            context=context,
        )
    except OwnerTruthContractError as error:
        raise _owner_truth_interview_session_outcome_read_http_error(error) from error
    return JSONResponse(
        status_code=200,
        content={
            "schemaVersion": "owner-truth-interview-session-outcome-read-response-v1",
            "vaultId": context.vault_id,
            "sessionOutcome": result.value_free_summary(),
        },
        headers={"Cache-Control": "no-store"},
    )


@app.get(
    "/v2/vaults/{vault_id}/interview-sessions/{session_id}/outcome",
    include_in_schema=False,
)
def get_owner_truth_interview_session_outcome_presentation(
    request: Request,
    vault_id: str,
    session_id: str,
) -> JSONResponse:
    """Return a default-off product summary for the Owner's interview.

    This formal read is intentionally smaller than the QA endpoint.  It does
    not accept QA bypass headers, mutate interview state, or expose identifiers
    and content from the private conversation and review pipeline.
    """

    try:
        context = _owner_truth_interview_session_outcome_presentation_context(
            request,
            vault_id=vault_id,
        )
        result = OwnerTruthInterviewSessionOutcomeReadService(store).read(
            session_id=session_id,
            context=context,
        )
    except OwnerTruthContractError as error:
        raise _owner_truth_interview_session_outcome_read_http_error(error) from error
    return JSONResponse(
        status_code=200,
        content={
            "schemaVersion": OWNER_TRUTH_INTERVIEW_SESSION_OUTCOME_PRESENTATION_SCHEMA_VERSION,
            "vaultId": context.vault_id,
            "sessionOutcome": interview_session_outcome_presentation(result),
        },
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/vaults/{vault_id}/life-map/read",
    include_in_schema=False,
)
def read_owner_truth_life_map(
    request: Request,
    vault_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """Read the current Phase 4C life map without changing public product UI."""

    try:
        context = _owner_truth_life_map_read_context(request, vault_id=vault_id)
        if payload:
            raise OwnerTruthLifeMapError("life-map read contains unsupported fields")
        result = OwnerTruthLifeMapReadService(store).read(context=context)
    except OwnerTruthContractError as error:
        raise _owner_truth_life_map_read_http_error(error) from error
    return JSONResponse(
        status_code=200,
        content={
            "schemaVersion": "owner-truth-life-map-read-response-v1",
            "vaultId": context.vault_id,
            "lifeMap": result.value_free_summary(),
        },
        headers={"Cache-Control": "no-store"},
    )


@app.get(
    "/v2/vaults/{vault_id}/life-map",
    include_in_schema=False,
)
def get_owner_truth_life_map_presentation(
    request: Request,
    vault_id: str,
) -> JSONResponse:
    """Return the default-off product life map without diagnostic identifiers.

    The route is separately captured by ReleasePolicy. It does not accept a QA
    bypass, mutate any Owner Truth data, expose raw memory text, or disclose
    internal thread/association/checkpoint identifiers.
    """

    try:
        context = _owner_truth_life_map_presentation_context(request, vault_id=vault_id)
        result = OwnerTruthLifeMapReadService(store).read(context=context)
    except OwnerTruthContractError as error:
        raise _owner_truth_life_map_read_http_error(error) from error
    return JSONResponse(
        status_code=200,
        content={
            "schemaVersion": OWNER_TRUTH_LIFE_MAP_PRESENTATION_SCHEMA_VERSION,
            "vaultId": context.vault_id,
            "lifeMap": life_map_presentation(result),
        },
        headers={"Cache-Control": "no-store"},
    )


_OWNER_TRUTH_MEMORY_SEARCH_READ_FIELDS = frozenset({"query", "limit"})
_OWNER_TRUTH_MEMORY_SEARCH_PRESENTATION_FIELDS = frozenset({"query"})
_OWNER_TRUTH_MEMORY_SEARCH_PROJECTION_REBUILD_FIELDS = frozenset()


@app.post(
    "/v2/vaults/{vault_id}/memory-search",
    include_in_schema=False,
)
def search_owner_truth_memory_presentation(
    request: Request,
    vault_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """Return a default-off Owner recall search with bounded readable previews.

    This is not a semantic-ranker claim: the response labels the deterministic
    fallback explicitly and never returns Source/Candidate data or diagnostic
    identifiers from the private search projection.
    """

    try:
        context = _owner_truth_memory_search_presentation_context(
            request,
            vault_id=vault_id,
        )
        unsupported = sorted(
            set(payload).difference(_OWNER_TRUTH_MEMORY_SEARCH_PRESENTATION_FIELDS)
        )
        if unsupported or "query" not in payload:
            raise OwnerTruthMemorySearchReadError(
                "memory-search presentation contains unsupported fields"
            )
        result = _owner_truth_memory_search_read_service().read(
            context=context,
            query=payload["query"],
            limit=8,
        )
    except OwnerTruthContractError as error:
        raise _owner_truth_memory_search_read_http_error(error) from error
    return JSONResponse(
        status_code=200,
        content={
            "schemaVersion": OWNER_TRUTH_MEMORY_SEARCH_PRESENTATION_SCHEMA_VERSION,
            "vaultId": context.vault_id,
            "memorySearch": memory_search_presentation(result),
        },
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/vaults/{vault_id}/memory-search/projection/rebuild",
    include_in_schema=False,
)
def rebuild_owner_truth_memory_search_projection(
    request: Request,
    vault_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """Explicit QA rebuild for the private checkpoint-bound SearchDocument index."""

    try:
        context = _owner_truth_memory_search_projection_context(request, vault_id=vault_id)
        unsupported = sorted(
            set(payload).difference(_OWNER_TRUTH_MEMORY_SEARCH_PROJECTION_REBUILD_FIELDS)
        )
        if unsupported:
            raise OwnerTruthMemorySearchReadError(
                "memory-search projection rebuild contains unsupported fields"
            )
        result = OwnerTruthMemorySearchDocumentProjectionService(store).rebuild(
            context=context
        )
    except OwnerTruthContractError as error:
        raise _owner_truth_memory_search_projection_http_error(error) from error
    return JSONResponse(
        status_code=200,
        content={
            "schemaVersion": "owner-truth-memory-search-projection-rebuild-response-v1",
            "vaultId": context.vault_id,
            "searchProjection": result.value_free_summary(),
        },
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/vaults/{vault_id}/memory-search/read",
    include_in_schema=False,
)
def read_owner_truth_memory_search(
    request: Request,
    vault_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """QA-only current Owner search using a non-semantic text fallback.

    The route is not a public search feature and does not promise embeddings or
    semantic ranking. It reads only current Owner-confirmed MemoryVersions and
    returns value-free citations, never memory text, Source fields, or query
    content.
    """

    try:
        context = _owner_truth_memory_search_read_context(request, vault_id=vault_id)
        unsupported = sorted(set(payload).difference(_OWNER_TRUTH_MEMORY_SEARCH_READ_FIELDS))
        if unsupported:
            raise OwnerTruthMemorySearchReadError(
                "memory-search read contains unsupported fields"
            )
        if "query" not in payload:
            raise OwnerTruthMemorySearchReadError("memory-search query is required")
        result = _owner_truth_memory_search_read_service().read(
            context=context,
            query=payload["query"],
            limit=payload.get("limit", 20),
        )
    except OwnerTruthContractError as error:
        raise _owner_truth_memory_search_read_http_error(error) from error
    return JSONResponse(
        status_code=200,
        content={
            "schemaVersion": "owner-truth-memory-search-read-response-v1",
            "vaultId": context.vault_id,
            "search": result.value_free_summary(),
        },
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/vaults/{vault_id}/knowledge-recommendations/activate",
    include_in_schema=False,
)
def activate_owner_truth_knowledge_recommendation(
    request: Request,
    vault_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """Persist a server-revalidated M0-B selection without exposing Echo UI.

    The caller cannot submit a question, evidence reference, thread, provider
    output, or user content. The service recomputes the current plan and only
    records an append-only acceptance receipt when the opaque selection and
    session version still match active Owner authority.
    """

    try:
        context = _owner_truth_knowledge_recommendation_activation_context(
            request,
            vault_id=vault_id,
        )
        unsupported = sorted(
            set(payload).difference(_OWNER_TRUTH_KNOWLEDGE_RECOMMENDATION_ACTIVATION_FIELDS)
        )
        if unsupported:
            raise OwnerTruthKnowledgeRecommendationActivationError(
                "knowledge recommendation activation contains unsupported fields"
            )
        command = OwnerTruthKnowledgeRecommendationActivationCommand(
            command_id=str(payload.get("commandId") or ""),
            expected_candidate_id=str(payload.get("expectedCandidateId") or ""),
            slot=payload.get("slot"),
            expected_session_version=payload.get("expectedSessionVersion"),
        )
        result = OwnerTruthKnowledgeRecommendationActivationService(
            store,
            enabled=True,
        ).accept(context=context, command=command)
    except OwnerTruthKnowledgeRecommendationActivationError as error:
        raise _owner_truth_knowledge_recommendation_activation_http_error(error) from error
    return JSONResponse(
        status_code=201 if result.outcome == "created" else 200,
        content={
            "schemaVersion": "owner-truth-knowledge-recommendation-activation-response-v1",
            "vaultId": context.vault_id,
            "activation": knowledge_recommendation_activation_summary(result),
        },
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/vaults/{vault_id}/knowledge-recommendations/feedback",
    include_in_schema=False,
)
def submit_owner_truth_knowledge_recommendation_feedback(
    request: Request,
    vault_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """Persist QA-only replacement or interest feedback for one selected plan.

    The route accepts no question text, topic title, evidence reference,
    Thread, provider output, or free-form reason. Existing cooldown and
    do-not-ask commands remain the only timing/long-term boundary writers.
    """

    try:
        context = _owner_truth_knowledge_recommendation_feedback_context(
            request,
            vault_id=vault_id,
        )
        unsupported = sorted(
            set(payload).difference(_OWNER_TRUTH_KNOWLEDGE_RECOMMENDATION_FEEDBACK_FIELDS)
        )
        if unsupported:
            raise OwnerTruthKnowledgeRecommendationFeedbackError(
                "knowledge recommendation feedback contains unsupported fields"
            )
        command = OwnerTruthKnowledgeRecommendationFeedbackCommand(
            command_id=str(payload.get("commandId") or ""),
            expected_candidate_id=str(payload.get("expectedCandidateId") or ""),
            feedback_action=payload.get("feedbackAction"),
            feedback_reason=payload.get("feedbackReason"),
            expected_session_version=payload.get("expectedSessionVersion"),
        )
        result = OwnerTruthKnowledgeRecommendationFeedbackService(
            store,
            enabled=True,
        ).submit(context=context, command=command)
    except OwnerTruthKnowledgeRecommendationFeedbackError as error:
        raise _owner_truth_knowledge_recommendation_feedback_http_error(error) from error
    return JSONResponse(
        status_code=201 if result.outcome == "created" else 200,
        content={
            "schemaVersion": "owner-truth-knowledge-recommendation-feedback-response-v1",
            "vaultId": context.vault_id,
            "feedback": knowledge_recommendation_feedback_summary(result),
        },
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/vaults/{vault_id}/interview-sessions/{session_id}/saved-continuation-cues",
    include_in_schema=False,
)
def create_owner_truth_saved_continuation_cue(
    request: Request,
    vault_id: str,
    session_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """Save one explicit, value-free Owner continuity pointer in QA only.

    The route accepts no transcript text, generated question, candidate, or
    client-provided authority state. A persisted cue becomes ineligible when
    its session, authority epoch, confirmation, or covered facet changes.
    """

    try:
        context = _owner_truth_saved_continuation_cue_context(request, vault_id=vault_id)
        unsupported = sorted(set(payload).difference(_OWNER_TRUTH_SAVED_CONTINUATION_CUE_FIELDS))
        if unsupported:
            raise OwnerTruthSavedContinuationCueError(
                "saved continuation cue contains unsupported fields"
            )
        command = OwnerTruthSavedContinuationCueCommand(
            command_id=str(payload.get("commandId") or ""),
            thread_id=str(payload.get("threadId") or ""),
            session_id=session_id,
            expected_session_version=payload.get("expectedSessionVersion"),
            memory_version_id=str(payload.get("memoryVersionId") or ""),
            target_dimension=payload.get("targetDimension"),
            missing_facet=str(payload.get("missingFacet") or ""),
        )
        result = OwnerTruthSavedContinuationCueService(
            store,
            enabled=OWNER_TRUTH_SAVED_CONTINUATION_CUE_QA_ENABLED,
        ).create(context=context, command=command)
    except OwnerTruthSavedContinuationCueError as error:
        raise _owner_truth_saved_continuation_cue_http_error(error) from error
    return JSONResponse(
        status_code=201 if result.outcome == "created" else 200,
        content={
            "schemaVersion": "owner-truth-saved-continuation-cue-response-v1",
            "vaultId": context.vault_id,
            "cue": saved_continuation_cue_summary(result),
        },
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/vaults/{vault_id}/memories/{memory_id}/corrections",
    include_in_schema=False,
)
def request_owner_truth_answer_citation_correction(
    request: Request,
    vault_id: str,
    memory_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """Create a pending correction Candidate without changing Memory authority.

    The raw correction is retained only by a private Owner Truth Source.  The
    response is intentionally value-free and no public Echo behavior changes.
    """

    try:
        context = _owner_truth_correction_request_context(request, vault_id=vault_id)
        command = OwnerTruthCorrectionRequestCommand(
            command_id=payload.get("commandId"),
            answer_id=payload.get("answerId"),
            citation_id=payload.get("citationId"),
            memory_id=memory_id,
            expected_memory_version_id=payload.get("expectedMemoryVersionId"),
            correction_text=payload.get("correctionText"),
            reason_code=payload.get("reasonCode"),
        )
        result = OwnerTruthCorrectionRequestService(store, enabled=True).request(
            context=context,
            command=command,
        )
    except OwnerTruthCorrectionRequestError as error:
        raise _owner_truth_correction_request_http_error(error) from error
    return JSONResponse(
        status_code=201 if result.outcome == "created" else 200,
        content={
            "schemaVersion": "owner-truth-correction-request-response-v1",
            "status": result.outcome,
            "correctionRequest": correction_request_summary(result),
        },
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/vaults/{vault_id}/correction-requests/{correction_request_id}/resolve",
    include_in_schema=False,
)
def resolve_owner_truth_answer_citation_correction(
    request: Request,
    vault_id: str,
    correction_request_id: str,
    payload: Dict[str, Any],
) -> JSONResponse:
    """Resolve a cited correction for QA or server-authorized pilot Owner.

    The response remains value-free and a successful correction replaces only
    the cited MemoryVersion; it never creates a separate MemoryRecord.
    """

    try:
        context = _owner_truth_correction_request_context(request, vault_id=vault_id)
        try:
            expected_memory_revision = _owner_truth_candidate_expected_memory_revision(payload)
        except OwnerTruthCandidateReviewError as error:
            raise OwnerTruthCorrectionResolutionConflict(str(error)) from error
        command = OwnerTruthCorrectionResolutionCommand(
            command_id=payload.get("commandId"),
            expected_candidate_version=_owner_truth_candidate_expected_version(payload),
            expected_memory_version_id=payload.get("expectedMemoryVersionId"),
            action=payload.get("action"),
            corrected_value=payload.get("correctedValue"),
            corrected_value_schema_version=(
                payload.get("correctedValueSchemaVersion") or OWNER_TRUTH_SCHEMA_VERSION
            ),
            reason_code=payload.get("reasonCode"),
            expected_memory_revision=expected_memory_revision,
            expected_change_set_id=(
                str(payload.get("expectedChangeSetId") or "").strip() or None
            ),
            expected_proposal_hash=(
                str(payload.get("expectedProposalHash") or "").strip() or None
            ),
        )
        result = OwnerTruthCorrectionRequestService(store, enabled=True).resolve(
            context=context,
            correction_request_id=correction_request_id,
            command=command,
        )
    except OwnerTruthCorrectionRequestError as error:
        raise _owner_truth_correction_request_http_error(error) from error
    return JSONResponse(
        status_code=201 if result.outcome == "created" else 200,
        content={
            "schemaVersion": "owner-truth-correction-resolution-response-v1",
            "status": result.outcome,
            "correctionResolution": correction_resolution_summary(result),
        },
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/vaults/{vault_id}/legacy-migration/inventory",
    include_in_schema=False,
)
def inventory_owner_truth_legacy_evidence(
    request: Request,
    vault_id: str,
) -> JSONResponse:
    """QA-only, hash-only legacy evidence inventory with no promotion effects."""

    try:
        context = _owner_truth_legacy_migration_context(request, vault_id=vault_id)
        result = OwnerTruthLegacyMigrationInventoryService(store, enabled=True).inventory(
            context=context,
        )
    except OwnerTruthLegacyMigrationError as error:
        raise _owner_truth_legacy_migration_http_error(error) from error
    return JSONResponse(
        status_code=201 if result.outcome == "created" else 200,
        content=legacy_migration_summary(result),
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/vaults/{vault_id}/legacy-migration/backfill-plan",
    include_in_schema=False,
)
def plan_owner_truth_legacy_backfill(
    request: Request,
    vault_id: str,
) -> JSONResponse:
    """QA-only C03 plan; it persists no Owner Truth migration target."""

    try:
        context = _owner_truth_legacy_migration_context(request, vault_id=vault_id)
        result = OwnerTruthLegacyBackfillPlanService(store, enabled=True).plan(context=context)
    except OwnerTruthLegacyMigrationError as error:
        raise _owner_truth_legacy_migration_http_error(error) from error
    return JSONResponse(
        status_code=201 if result.outcome == "created" else 200,
        content=legacy_backfill_plan_summary(result),
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/vaults/{vault_id}/legacy-migration/b-dry-run",
    include_in_schema=False,
)
def dry_run_owner_truth_b_migration(
    request: Request,
    vault_id: str,
) -> JSONResponse:
    """Create a QA-only, value-free B migration report without data promotion.

    This is intentionally a report endpoint, not a migration writer. It
    reuses the immutable legacy inventory/backfill plan and rejects any
    authority mismatch before an operator can treat an old record as current
    formal memory.
    """

    try:
        context = _owner_truth_legacy_migration_context(request, vault_id=vault_id)
        result = OwnerTruthBMigrationDryRunService(store, enabled=True).dry_run(
            context=context
        )
    except OwnerTruthLegacyMigrationError as error:
        raise _owner_truth_legacy_migration_http_error(error) from error
    return JSONResponse(
        status_code=201 if result.outcome == "created" else 200,
        content=owner_truth_b_migration_dry_run_summary(result),
        headers={"Cache-Control": "no-store"},
    )


@app.post(
    "/v2/vaults/{vault_id}/legacy-migration/shadow-parity",
    include_in_schema=False,
)
def observe_owner_truth_legacy_shadow_parity(
    request: Request,
    vault_id: str,
) -> JSONResponse:
    """QA-only parity readiness observation; never a backfill or cutover command."""

    try:
        context = _owner_truth_legacy_migration_context(request, vault_id=vault_id)
        observation = OwnerTruthLegacyShadowParityService(store, enabled=True).observe(
            context=context,
        )
    except OwnerTruthLegacyMigrationError as error:
        raise _owner_truth_legacy_migration_http_error(error) from error
    return JSONResponse(
        status_code=201 if observation.inventory_outcome == "created" else 200,
        content=legacy_shadow_parity_summary(observation),
        headers={"Cache-Control": "no-store"},
    )


@app.get("/ops/release-policy/observations")
def release_policy_observations(request: Request) -> Dict[str, Any]:
    principal = getattr(request.state, "auth_principal", None)
    if not isinstance(principal, RequestPrincipal) or principal.kind != PrincipalKind.MACHINE:
        raise HTTPException(status_code=403, detail="machine principal required")
    _refresh_runtime_capability_controls()
    summary = RELEASE_POLICY_DECISION_RECORDER.summary()
    summary["operationMetricDispatch"] = OPERATION_METRIC_DISPATCHER.snapshot()
    summary["operationMetrics"] = summarize_operation_metrics_for_observations(
        OPERATION_METRIC_RECORDER.summary()
    )
    summary["providerCostEvidence"] = summarize_provider_cost_evidence_for_observations(
        PROVIDER_COST_EVIDENCE_RECORDER.summary()
    )
    summary["routeAuthentication"] = ROUTE_AUTHENTICATION_DECISION_RECORDER.summary()
    summary["clientCompatibility"] = (
        CLIENT_COMPATIBILITY_DECISION_RECORDER.summary(
            mode=CLIENT_COMPATIBILITY_POLICY.mode,
            minimum_client_build=(
                CLIENT_COMPATIBILITY_POLICY.minimum_client_build
            ),
        )
    )
    unit_of_work_metrics = getattr(store, "uow_metrics", None)
    if callable(unit_of_work_metrics):
        summary["databaseUnitOfWork"] = unit_of_work_metrics()
    summary["incidentLifecycle"] = _incident_lifecycle_service().summary()
    summary["voiceDigitalHumanReadiness"] = (
        VoiceDigitalHumanLaneReadinessService().evaluate(
            capability_snapshots=RuntimeConfigService(
                settings,
                provider_inventory=getattr(app.state, "provider_runtime_inventory", None),
                capability_control_registry=RUNTIME_CAPABILITY_CONTROL_REGISTRY,
                async_effect_schema_ready=_async_effect_schema_ready(),
            ).public_config().get(
                "capabilitySnapshots",
                {},
            ),
            provider_cost_evidence=summary["providerCostEvidence"],
            incident_lifecycle=summary["incidentLifecycle"],
            evidence_manifest=_voice_dh_lane_evidence_manifest_summary(),
        )
    )
    summary["runtimeCapabilityControl"] = (
        RUNTIME_CAPABILITY_CONTROL_REGISTRY.public_descriptor()
    )
    summary["productionReadiness"] = _production_readiness_report(
        operation_metrics=summary["operationMetrics"],
        provider_metrics=summary["providerCostEvidence"],
    )
    return summary


def _evidence_manifest_error_response(error: EvidenceManifestError) -> HTTPException:
    status_code = 503 if error.code.endswith(("Unavailable", "Failed")) else 400
    return HTTPException(status_code=status_code, detail={"code": error.code})


@app.post("/ops/evidence-manifests")
def issue_evidence_manifest(payload: Dict[str, Any], request: Request) -> JSONResponse:
    principal = getattr(request.state, "auth_principal", None)
    if not isinstance(principal, RequestPrincipal) or principal.kind != PrincipalKind.MACHINE:
        raise HTTPException(status_code=403, detail="machine principal required")
    allowed_fields = {
        "manifestType",
        "sourceCommit",
        "commandId",
        "sampleCount",
        "sampleSetHash",
        "exclusionCodes",
        "sourceSchemaVersions",
        "artifactHashes",
        "windowStartedAt",
        "windowEndedAt",
        "issuer",
        "manifestStatus",
        "build",
        "ownerLeaseHash",
    }
    if set(payload).difference(allowed_fields):
        # This endpoint is deliberately metadata-only. Reject unknown fields
        # rather than silently dropping a report body, raw trace, or secret.
        raise HTTPException(
            status_code=422,
            detail={"code": "evidenceManifestUnexpectedField"},
        )
    try:
        manifest = _evidence_manifest_service().issue(
            manifest_type=payload.get("manifestType", ""),
            source_commit=payload.get("sourceCommit", ""),
            command_id=payload.get("commandId", ""),
            sample_count=payload.get("sampleCount", 0),
            sample_set_hash=payload.get("sampleSetHash", ""),
            exclusion_codes=payload.get("exclusionCodes", ()),
            source_schema_versions=payload.get("sourceSchemaVersions", ()),
            artifact_hashes=payload.get("artifactHashes", ()),
            window_started_at=payload.get("windowStartedAt"),
            window_ended_at=payload.get("windowEndedAt"),
            issuer=payload.get("issuer", ""),
            manifest_status=payload.get("manifestStatus", ""),
            build=payload.get("build"),
            owner_lease_hash=payload.get("ownerLeaseHash"),
        )
    except EvidenceManifestError as exc:
        raise _evidence_manifest_error_response(exc) from exc
    except (TypeError, ValueError, ValidationError) as exc:
        raise HTTPException(
            status_code=422,
            detail={"code": "evidenceManifestInvalid"},
        ) from exc
    return _set_no_store_headers(JSONResponse(content=manifest))


@app.get("/ops/evidence-manifests")
def list_evidence_manifests(
    request: Request,
    limit: int = Query(default=100, ge=1, le=500),
) -> JSONResponse:
    principal = getattr(request.state, "auth_principal", None)
    if not isinstance(principal, RequestPrincipal) or principal.kind != PrincipalKind.MACHINE:
        raise HTTPException(status_code=403, detail="machine principal required")
    try:
        summary = _evidence_manifest_service().list_manifests(limit=limit)
    except EvidenceManifestError as exc:
        raise _evidence_manifest_error_response(exc) from exc
    return _set_no_store_headers(JSONResponse(content=summary))


def _incident_error_response(error: IncidentLifecycleError) -> HTTPException:
    code = error.code
    if code == "incidentNotFound":
        status_code = 404
    elif code in {
        "incidentAlreadyExists",
        "incidentAlreadyResolved",
        "incidentAcknowledgementInvalidState",
        "incidentAcknowledgementRequired",
        "incidentFenceIncomplete",
        "incidentFenceActionAlreadyRecorded",
        "incidentReopenRequiresResolvedSource",
    }:
        status_code = 409
    elif code in {
        "incidentEvidenceSinkUnavailable",
        "incidentEvidenceAppendFailed",
        "incidentEvidenceQueryUnavailable",
        "incidentEvidenceQueryFailed",
        "incidentEvidenceInvalid",
    }:
        status_code = 503
    else:
        status_code = 400
    return HTTPException(status_code=status_code, detail={"code": code})


@app.post("/ops/incidents")
def open_incident(payload: Dict[str, Any]) -> Dict[str, Any]:
    try:
        return _incident_lifecycle_service().open(
            incident_id=payload.get("incidentId", ""),
            category=payload.get("category", ""),
            severity=payload.get("severity", ""),
            owner=payload.get("owner", ""),
            runbook_id=payload.get("runbookId", ""),
            reason=payload.get("reason", ""),
            required_fence_actions=payload.get("requiredFenceActions", ()),
            command_id=payload.get("commandId", ""),
            surface=payload.get("surface", "operations"),
        )
    except IncidentLifecycleError as exc:
        raise _incident_error_response(exc) from exc


@app.get("/ops/incidents/readiness")
def incident_readiness() -> Dict[str, Any]:
    return _incident_lifecycle_service().summary()


@app.get("/ops/incidents/{incident_id}")
def incident_detail(incident_id: str) -> Dict[str, Any]:
    try:
        return {
            "schemaVersion": IncidentLifecycleService.SCHEMA_VERSION,
            "incident": _incident_lifecycle_service().get(incident_id),
        }
    except IncidentLifecycleError as exc:
        raise _incident_error_response(exc) from exc


@app.post("/ops/incidents/{incident_id}/ack")
def acknowledge_incident(incident_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    try:
        return _incident_lifecycle_service().acknowledge(
            incident_id=incident_id,
            reason=payload.get("reason", ""),
            command_id=payload.get("commandId", ""),
        )
    except IncidentLifecycleError as exc:
        raise _incident_error_response(exc) from exc


@app.post("/ops/incidents/{incident_id}/fence")
def fence_incident(incident_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    try:
        return _incident_lifecycle_service().fence(
            incident_id=incident_id,
            reason=payload.get("reason", ""),
            fence_actions=payload.get("fenceActions", ()),
            command_id=payload.get("commandId", ""),
        )
    except IncidentLifecycleError as exc:
        raise _incident_error_response(exc) from exc


@app.post("/ops/incidents/{incident_id}/resolve")
def resolve_incident(incident_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    try:
        return _incident_lifecycle_service().resolve(
            incident_id=incident_id,
            reason=payload.get("reason", ""),
            evidence_ids=payload.get("evidenceIds", ()),
            command_id=payload.get("commandId", ""),
        )
    except IncidentLifecycleError as exc:
        raise _incident_error_response(exc) from exc


@app.post("/ops/incidents/{incident_id}/reopen")
def reopen_incident(incident_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    try:
        return _incident_lifecycle_service().reopen(
            incident_id=incident_id,
            new_incident_id=payload.get("newIncidentId", ""),
            owner=payload.get("owner", ""),
            reason=payload.get("reason", ""),
            runbook_id=payload.get("runbookId", ""),
            required_fence_actions=payload.get("requiredFenceActions", ()),
            command_id=payload.get("commandId", ""),
        )
    except IncidentLifecycleError as exc:
        raise _incident_error_response(exc) from exc


@app.post("/digital-human/sessions")
def create_digital_human_session(request: Request, payload: Dict[str, Any]) -> Dict[str, Any]:
    user_id, payload = _principal_owned_payload(request, payload)
    persona_id = str(payload.get("personaId") or "").strip()
    scene = str(payload.get("scene") or "echo").strip() or "echo"
    lifecycle_mode = str(payload.get("lifecycleMode") or "sunlight").strip() or "sunlight"
    if not persona_id:
        raise HTTPException(status_code=400, detail="personaId is required")
    _evaluate_subject_eligibility_payload(
        payload,
        HighRiskCapability.DIGITAL_HUMAN,
        required=True,
    )
    if lifecycle_mode not in DIGITAL_HUMAN_MODE_LABELS:
        raise HTTPException(status_code=400, detail=f"unsupported lifecycleMode: {lifecycle_mode}")
    if lifecycle_mode == "silent":
        raise HTTPException(status_code=409, detail="silent mode must not create a digital human render session")
    blocked_contract = DigitalHumanAccessPolicy().blocked_mobile_contract()
    raise HTTPException(
        status_code=503,
        detail={
            **blocked_contract,
            "code": "digital_human_credential_broker_unavailable",
            "message": "digital human rendering requires a revocable scoped session credential broker",
        },
    )


@app.post("/digital-human/sessions/{session_id}/heartbeat")
def heartbeat_digital_human_session(request: Request, session_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    user_id, payload = _principal_owned_payload(request, payload)
    device_id = str(payload.get("deviceId") or "").strip()
    if not device_id:
        raise HTTPException(status_code=400, detail="deviceId is required")
    now = datetime.now(timezone.utc)
    result = store.heartbeat_digital_human_session_lease(
        session_id,
        user_id=user_id,
        device_id=device_id,
        heartbeat_at_iso=now.isoformat(),
        expires_at_iso=(now + timedelta(seconds=DIGITAL_HUMAN_SESSION_TTL_SECONDS)).isoformat(),
    )
    if result is None:
        raise HTTPException(status_code=404, detail="digital human session lease not found")
    if result["outcome"] != "active":
        raise HTTPException(
            status_code=409,
            detail={
                "code": "digital_human_session_lease_inactive",
                "status": result["lease"].get("status"),
                "message": "digital human session lease is no longer active",
            },
        )
    return {
        "status": "active",
        "sessionId": session_id,
        "lease": _digital_human_session_lease_response(result["lease"], reused=True),
    }


@app.post("/digital-human/sessions/{session_id}/release")
def release_digital_human_session(request: Request, session_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    user_id, payload = _principal_owned_payload(request, payload)
    device_id = str(payload.get("deviceId") or "").strip()
    reason = str(payload.get("reason") or "clientRelease").strip()[:80] or "clientRelease"
    if not device_id:
        raise HTTPException(status_code=400, detail="deviceId is required")
    now_iso = datetime.now(timezone.utc).isoformat()
    result = store.release_digital_human_session_lease(
        session_id,
        user_id=user_id,
        device_id=device_id,
        released_at_iso=now_iso,
        reason=reason,
    )
    if result is None:
        raise HTTPException(status_code=404, detail="digital human session lease not found")
    return {
        "status": result["outcome"],
        "sessionId": session_id,
        "lease": {
            **_digital_human_session_lease_response(result["lease"], reused=False),
            "releaseReason": result["lease"].get("releaseReason"),
            "releasedAt": result["lease"].get("releasedAt"),
        },
    }


def _test_account_actor_id(request: Request) -> str:
    principal = getattr(request.state, "auth_principal", None)
    if not isinstance(principal, RequestPrincipal) or principal.kind != PrincipalKind.MACHINE:
        raise HTTPException(status_code=403, detail={"code": "machine_principal_required"})
    return str(principal.principal_id or "backend-service")


def _test_account_error_response(error: Exception) -> HTTPException:
    if isinstance(error, TestAccountAllowlistDisabled):
        status_code = 503
        code = "test_account_allowlist_unavailable"
    elif isinstance(error, TestAccountAuthorizationConflict):
        status_code = 409
        code = "test_account_authorization_revision_conflict"
    elif isinstance(error, TestAccountAllowlistConflict):
        status_code = 409
        code = "test_account_target_conflict"
    elif isinstance(error, TestAccountAllowlistNotFound):
        status_code = 404
        code = "test_account_not_found"
    else:
        status_code = 400
        code = "test_account_invalid_request"
    return HTTPException(
        status_code=status_code,
        detail={"code": code, "message": str(error)},
    )


TEST_ACCOUNT_ADMIN_PAGE_PATH = (
    Path(__file__).resolve().parent / "web" / "test_account_admin.html"
)


def _test_account_admin_client_key(request: Request) -> str:
    candidate = str(request.headers.get("x-real-ip") or "").strip()
    if not candidate:
        forwarded = str(request.headers.get("x-forwarded-for") or "")
        candidate = forwarded.rsplit(",", 1)[-1].strip()
    if not candidate:
        candidate = str(getattr(request.client, "host", "") or "unknown").strip()
    return candidate[:128]


def _test_account_admin_page_response() -> Response:
    nonce = secrets.token_urlsafe(24)
    html = TEST_ACCOUNT_ADMIN_PAGE_PATH.read_text(encoding="utf-8").replace(
        "__CSP_NONCE__",
        nonce,
    )
    return Response(
        content=html,
        media_type="text/html",
        headers={
            "Cache-Control": "no-store, private",
            "Pragma": "no-cache",
            "Content-Security-Policy": (
                "default-src 'none'; "
                f"style-src 'nonce-{nonce}'; "
                f"script-src 'nonce-{nonce}'; "
                "connect-src 'self'; img-src 'self' data:; "
                "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
            ),
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
        },
    )


@app.get("/ops/test-accounts/admin", include_in_schema=False)
def test_account_admin_page() -> Response:
    try:
        return _test_account_admin_page_response()
    except OSError as exc:
        raise HTTPException(
            status_code=503,
            detail={"code": "test_account_admin_page_unavailable"},
        ) from exc


@app.post("/ops/test-accounts/admin/login", include_in_schema=False)
def test_account_admin_login(
    request: Request,
    payload: Dict[str, Any],
) -> JSONResponse:
    service = _test_account_admin_auth_service()
    try:
        session = service.authenticate(
            username=str(payload.get("username") or ""),
            password=str(payload.get("password") or ""),
            client_key=_test_account_admin_client_key(request),
        )
    except TestAccountAdminRateLimited as exc:
        request.state.commit_security_attempt = True
        raise HTTPException(
            status_code=429,
            detail={
                "code": "test_account_admin_rate_limited",
                "message": "administrator login is temporarily unavailable",
                "retryAfterSeconds": exc.retry_after_seconds,
            },
            headers={"Retry-After": str(exc.retry_after_seconds)},
        ) from exc
    except TestAccountAdminAuthenticationFailed as exc:
        request.state.commit_security_attempt = True
        raise HTTPException(
            status_code=401,
            detail={
                "code": "test_account_admin_authentication_failed",
                "message": "administrator credentials are invalid",
            },
        ) from exc
    except TestAccountAdminAuthUnavailable as exc:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "test_account_admin_unavailable",
                "message": "administrator login is unavailable",
            },
        ) from exc

    response = JSONResponse(
        content={
            "status": "authenticated",
            "administrator": {"username": session.username},
            "expiresAt": session.expires_at.isoformat(),
        }
    )
    response.set_cookie(
        key=service.cookie_name,
        value=session.token,
        max_age=service.session_ttl_seconds,
        expires=session.expires_at,
        path=service.cookie_path,
        secure=service.cookie_secure,
        httponly=True,
        samesite="strict",
    )
    return _set_no_store_headers(response)


@app.post("/ops/test-accounts/admin/logout", include_in_schema=False)
def test_account_admin_logout() -> JSONResponse:
    service = _test_account_admin_auth_service()
    response = JSONResponse(content={"status": "signedOut"})
    response.delete_cookie(
        key=service.cookie_name,
        path=service.cookie_path,
        secure=service.cookie_secure,
        httponly=True,
        samesite="strict",
    )
    return _set_no_store_headers(response)


@app.get("/ops/test-accounts/admin/session", include_in_schema=False)
def test_account_admin_session(request: Request) -> Dict[str, Any]:
    _test_account_actor_id(request)
    service = _test_account_admin_auth_service()
    session = service.resolve_session(request.cookies.get(service.cookie_name, ""))
    if session is None:
        raise HTTPException(
            status_code=401,
            detail={"code": "test_account_admin_session_invalid"},
        )
    return {
        "status": "authenticated",
        "administrator": {"username": session.username},
        "expiresAt": session.expires_at.isoformat(),
    }


@app.post("/ops/test-accounts", status_code=201)
def create_test_account(request: Request, payload: Dict[str, Any]) -> Dict[str, Any]:
    try:
        return _test_account_allowlist_service().create(
            target=str(payload.get("target") or ""),
            label=str(payload.get("label") or ""),
            actor_id=_test_account_actor_id(request),
            test_role=payload.get("testRole"),
            feature_entitlements=payload.get("featureEntitlements") or [],
            scenario_bindings=payload.get("scenarioBindings") or {},
        )
    except (
        TestAccountAllowlistDisabled,
        TestAccountAllowlistValidationError,
        TestAccountAllowlistConflict,
        TestAccountAllowlistNotFound,
    ) as exc:
        raise _test_account_error_response(exc) from exc


@app.get("/ops/test-accounts")
def list_test_accounts(
    request: Request,
    include_disabled: bool = True,
) -> Dict[str, Any]:
    _test_account_actor_id(request)
    try:
        return _test_account_allowlist_service().list(
            include_disabled=include_disabled
        )
    except TestAccountAllowlistDisabled as exc:
        raise _test_account_error_response(exc) from exc


@app.put("/ops/test-accounts/{account_id}/authorization")
def update_test_account_authorization(
    request: Request,
    account_id: str,
    payload: Dict[str, Any],
) -> Dict[str, Any]:
    try:
        result = _test_account_allowlist_service().update_authorization(
            account_id,
            test_role=payload.get("testRole"),
            feature_entitlements=payload.get("featureEntitlements") or [],
            scenario_bindings=payload.get("scenarioBindings") or {},
            expected_entitlement_revision=int(
                payload.get("expectedEntitlementRevision") or 0
            ),
            actor_id=_test_account_actor_id(request),
        )
        subject_id = str(result["testAccount"].get("subjectId") or "").strip()
        if subject_id:
            result["sessionRevocation"] = _auth_session_service().revoke_all_for_user(
                subject_id,
                reason="testAccountAuthorizationChanged",
            )
        else:
            result["sessionRevocation"] = {"status": "notRequired"}
        return result
    except (
        TestAccountAllowlistDisabled,
        TestAccountAllowlistValidationError,
        TestAccountAllowlistConflict,
        TestAccountAllowlistNotFound,
        TypeError,
        ValueError,
    ) as exc:
        if isinstance(exc, (TypeError, ValueError)):
            exc = TestAccountAllowlistValidationError(
                "expected entitlement revision must be an integer"
            )
        raise _test_account_error_response(exc) from exc


@app.post("/ops/test-accounts/{account_id}/rotate-code")
def rotate_test_account_code(
    request: Request,
    account_id: str,
) -> Dict[str, Any]:
    try:
        return _test_account_allowlist_service().rotate_code(
            account_id,
            actor_id=_test_account_actor_id(request),
        )
    except (
        TestAccountAllowlistDisabled,
        TestAccountAllowlistValidationError,
        TestAccountAllowlistNotFound,
    ) as exc:
        raise _test_account_error_response(exc) from exc


@app.post("/ops/test-accounts/{account_id}/disable")
def disable_test_account(
    request: Request,
    account_id: str,
) -> Dict[str, Any]:
    try:
        result = _test_account_allowlist_service().disable(
            account_id,
            actor_id=_test_account_actor_id(request),
        )
        subject_id = str(result["testAccount"].get("subjectId") or "").strip()
        if subject_id:
            result["sessionRevocation"] = _auth_session_service().revoke_all_for_user(
                subject_id,
                reason="testAccountDisabled",
            )
        else:
            result["sessionRevocation"] = {"status": "notRequired"}
        return result
    except (
        TestAccountAllowlistDisabled,
        TestAccountAllowlistValidationError,
        TestAccountAllowlistNotFound,
    ) as exc:
        raise _test_account_error_response(exc) from exc


@app.post("/ops/test-accounts/{account_id}/enable")
def enable_test_account(
    request: Request,
    account_id: str,
) -> Dict[str, Any]:
    try:
        return _test_account_allowlist_service().enable(
            account_id,
            actor_id=_test_account_actor_id(request),
        )
    except (
        TestAccountAllowlistDisabled,
        TestAccountAllowlistValidationError,
        TestAccountAllowlistNotFound,
    ) as exc:
        raise _test_account_error_response(exc) from exc


@app.post("/ops/test-accounts/{account_id}/renew")
def renew_test_account(
    request: Request,
    account_id: str,
) -> Dict[str, Any]:
    try:
        return _test_account_allowlist_service().renew(
            account_id,
            actor_id=_test_account_actor_id(request),
        )
    except (
        TestAccountAllowlistDisabled,
        TestAccountAllowlistValidationError,
        TestAccountAllowlistNotFound,
    ) as exc:
        raise _test_account_error_response(exc) from exc


@app.post("/v2/auth/challenges", status_code=202)
def create_identity_challenge(
    request: Request,
    payload: Dict[str, Any],
) -> Dict[str, Any]:
    try:
        service = _identity_binding_service()
        return service.create_challenge(
            identity_type=str(payload.get("identityType") or "phone"),
            target=str(payload.get("target") or ""),
            purpose=str(payload.get("purpose") or "login"),
        )
    except IdentityChallengeValidationError as exc:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "identity_challenge_invalid_request",
                "message": str(exc),
            },
        ) from exc
    except IdentityChallengeRateLimited as exc:
        request.state.commit_security_attempt = True
        raise HTTPException(
            status_code=429,
            detail={
                "code": "identity_challenge_rate_limited",
                "message": "identity challenge is temporarily unavailable",
                "retryAfterSeconds": exc.retry_after_seconds,
            },
            headers={"Retry-After": str(exc.retry_after_seconds)},
        ) from exc
    except IdentityChallengeDeliveryError as exc:
        logger.warning("identity_challenge_delivery_failed")
        raise HTTPException(
            status_code=503,
            detail={
                "code": "identity_challenge_delivery_failed",
                "message": "identity challenge is temporarily unavailable",
            },
        ) from exc
    except IdentityChallengeConfigurationError as exc:
        logger.error("identity_challenge_configuration_unavailable")
        raise HTTPException(
            status_code=503,
            detail={
                "code": "identity_challenge_unavailable",
                "message": "identity challenge is unavailable",
            },
        ) from exc


@app.post("/v2/auth/challenges/{challenge_id}/verify")
def verify_identity_challenge(
    request: Request,
    challenge_id: str,
    payload: Dict[str, Any],
) -> Dict[str, Any]:
    try:
        service = _identity_binding_service()
        result = service.verify_challenge(
            challenge_id,
            str(payload.get("code") or ""),
            nickname=str(payload.get("nickname") or ""),
        )
        purpose = str(result.get("purpose") or "")
        if purpose in {"passwordreset", "sensitiveoperation"}:
            return _password_authentication_service().issue_action_grant(
                verification=result,
                purpose=purpose,
            )
        return result
    except IdentityChallengeVerificationFailed as exc:
        request.state.commit_security_attempt = True
        raise HTTPException(
            status_code=401,
            detail={
                "code": "challenge_verification_failed",
                "message": "challenge could not be verified",
            },
        ) from exc
    except AuthSessionError as exc:
        raise HTTPException(
            status_code=403,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc
    except IdentityChallengeConfigurationError as exc:
        logger.error("identity_challenge_configuration_unavailable")
        raise HTTPException(
            status_code=503,
            detail={
                "code": "identity_challenge_unavailable",
                "message": "identity challenge is unavailable",
            },
        ) from exc
    except (PasswordAuthenticationError, ValueError) as exc:
        if isinstance(exc, PasswordAuthenticationError):
            raise _password_authentication_http_error(request, exc) from exc
        raise HTTPException(
            status_code=503,
            detail={
                "code": "password_authentication_unavailable",
                "message": "password authentication is unavailable",
            },
        ) from exc


@app.get("/v2/auth/challenges/{challenge_id}")
def get_identity_challenge_state(
    challenge_id: str,
    recover: bool = False,
) -> Dict[str, Any]:
    try:
        return _identity_binding_service().challenge_state(
            challenge_id,
            recover_delivery=recover,
        )
    except IdentityChallengeStateUnavailable as exc:
        raise HTTPException(
            status_code=404,
            detail={
                "code": "identity_challenge_state_unavailable",
                "message": "identity challenge state is unavailable",
            },
        ) from exc


def _password_authentication_http_error(
    request: Request,
    error: PasswordAuthenticationError,
) -> HTTPException:
    if error.commit_security_attempt:
        request.state.commit_security_attempt = True
    detail: Dict[str, Any] = {
        "code": error.code,
        "message": error.code,
        "contractVersion": 2,
    }
    headers: Optional[Dict[str, str]] = None
    if error.retry_after_seconds is not None:
        detail["retryAfterSeconds"] = error.retry_after_seconds
        headers = {"Retry-After": str(error.retry_after_seconds)}
    return HTTPException(
        status_code=error.status_code,
        detail=detail,
        headers=headers,
    )


def _password_authentication_or_unavailable() -> PasswordAuthenticationService:
    if not settings.password_authentication_enabled:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "password_authentication_disabled",
                "message": "password authentication is disabled",
                "contractVersion": 2,
            },
        )
    try:
        return _password_authentication_service()
    except (ValueError, IdentityChallengeConfigurationError) as exc:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "password_authentication_unavailable",
                "message": "password authentication is unavailable",
                "contractVersion": 2,
            },
        ) from exc


@app.post("/v2/auth/username/register")
def register_with_username(request: Request, payload: Dict[str, Any]) -> Dict[str, Any]:
    if not settings.username_registration_enabled or not settings.password_authentication_enabled:
        raise HTTPException(status_code=503, detail="usernameRegistrationUnavailable")
    if payload.get("legalConsent") is not True:
        raise HTTPException(status_code=400, detail="legalConsentRequired")
    from app.services.username_registration import register_username
    if settings.registration_admission_enabled:
        from app.services.registration_routes import service
        from app.services.phone_registration import RegistrationError
        try:
            return service(store, _identity_binding_service(), settings).register_username(
                code=str(payload.get("invitationCode") or ""), username=str(payload.get("username") or ""),
                password=str(payload.get("password") or ""), nickname=str(payload.get("nickname") or ""))
        except RegistrationError as exc:
            raise HTTPException(exc.status, detail={"code": exc.code}) from None
        except ValueError:
            raise HTTPException(status_code=400, detail="registrationUnavailable") from None
    try:
        result = register_username(store, _identity_binding_service(),
            code=str(payload.get("invitationCode") or ""), username=str(payload.get("username") or ""),
            password=str(payload.get("password") or ""), nickname=str(payload.get("nickname") or ""))
    except IdentityChallengeConfigurationError as exc:
        raise HTTPException(status_code=503, detail="usernameRegistrationUnavailable") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="usernameRegistrationUnavailable") from exc
    # Registration does not auto-login or accept the relationship. A retry cannot
    # disclose credentials or obtain a second session with a consumed invitation.
    return result


@app.post("/v2/auth/password/login")
def login_with_password(request: Request, payload: Dict[str, Any]) -> Dict[str, Any]:
    try:
        return _password_authentication_or_unavailable().login(
            identity_type=str(payload.get("identityType") or "phone"),
            target=str(payload.get("target") or ""),
            password=str(payload.get("password") or ""),
        )
    except PasswordAuthenticationError as exc:
        raise _password_authentication_http_error(request, exc) from exc


@app.post("/v2/auth/password/setup")
def setup_password(request: Request, payload: Dict[str, Any]) -> Dict[str, Any]:
    user_id = _request_user_principal_id(request)
    if user_id is None:
        raise HTTPException(status_code=401, detail="user access token is required")
    try:
        return _password_authentication_or_unavailable().setup_password(
            principal_user_id=user_id,
            new_password=str(payload.get("newPassword") or ""),
            reauth_token=str(payload.get("reauthToken") or ""),
        )
    except PasswordAuthenticationError as exc:
        raise _password_authentication_http_error(request, exc) from exc


@app.post("/v2/auth/password/change")
def change_modern_password(request: Request, payload: Dict[str, Any]) -> Dict[str, Any]:
    user_id = _request_user_principal_id(request)
    if user_id is None:
        raise HTTPException(status_code=401, detail="user access token is required")
    try:
        return _password_authentication_or_unavailable().change_password(
            principal_user_id=user_id,
            current_password=str(payload.get("currentPassword") or ""),
            new_password=str(payload.get("newPassword") or ""),
        )
    except PasswordAuthenticationError as exc:
        raise _password_authentication_http_error(request, exc) from exc


@app.post("/v2/auth/password/reset", status_code=202)
def reset_password(request: Request, payload: Dict[str, Any]) -> Dict[str, Any]:
    try:
        return _password_authentication_or_unavailable().reset_password(
            reset_token=str(payload.get("resetToken") or ""),
            new_password=str(payload.get("newPassword") or ""),
        )
    except PasswordAuthenticationError as exc:
        raise _password_authentication_http_error(request, exc) from exc


@app.post("/auth/login")
def login(request: Request, payload: Dict[str, Any]) -> Any:
    if not AUTH_LEGACY_PHONE_LOGIN_ENABLED:
        return _legacy_identity_upgrade_response(request)
    phone = str(payload.get("phone") or "").strip()
    nickname = str(payload.get("nickname") or "").strip()
    password = _optional_password(payload, "password")
    if not phone:
        raise HTTPException(status_code=400, detail="phone is required")
    user_id = stable_user_id(phone)
    with store.auth_user_operation(user_id):
        credential = store.get_password_credential(user_id)
        if credential is not None and not password:
            raise HTTPException(status_code=401, detail="password is required")
        if credential is not None and password and not verify_password(password, credential):
            raise HTTPException(status_code=401, detail="invalid password")

        existing_user = _store_get_user(user_id)
        if settings.registration_admission_enabled and existing_user is None:
            raise HTTPException(status_code=409, detail="registrationAdmissionRequired")
        deletion_state = str((existing_user or {}).get("deletionState") or "active")
        if deletion_state == "purged":
            raise HTTPException(status_code=410, detail="account was permanently deleted")
        if deletion_state == "softDeleted":
            user = _restore_soft_deleted_account_or_raise(
                user_id=user_id,
                phone=phone,
                nickname=nickname,
            )
            user["passwordConfigured"] = credential is not None
            return {
                "status": "restored",
                "user": user,
                "auth": _auth_session_service().issue(user_id),
            }

        user = store.upsert_user(phone=phone, nickname=nickname)
        if password and credential is None:
            credential = store.save_password_credential(user_id, make_password_credential(password))
        user["passwordConfigured"] = credential is not None
        return {
            "user": user,
            "auth": _auth_session_service().issue(user_id),
        }


@app.post("/auth/refresh")
def refresh_auth_session(request: Request, payload: Dict[str, Any]) -> Dict[str, Any]:
    refresh_token = str(payload.get("refreshToken") or "").strip()
    try:
        auth = _auth_session_service().refresh(refresh_token)
    except AuthSessionError as exc:
        if exc.commit_state_change:
            request.state.commit_security_attempt = True
        raise HTTPException(
            status_code=401,
            detail={
                "code": exc.code,
                "message": str(exc),
                "reauthenticationRequired": True,
            },
        ) from exc
    return {"status": "refreshed", "auth": auth}


@app.post("/auth/logout")
def logout_auth_session(request: Request, payload: Dict[str, Any]) -> Dict[str, Any]:
    principal = getattr(request.state, "auth_principal", None)
    if not isinstance(principal, RequestPrincipal) or principal.kind != PrincipalKind.USER:
        raise HTTPException(status_code=401, detail="user access token is required")
    scope = str(payload.get("scope") or "session").strip()
    try:
        revoked = _auth_session_service().revoke_access_token(
            _request_bearer_token(request),
            scope=scope,
            reason="logout",
        )
    except AuthSessionError as exc:
        raise HTTPException(
            status_code=400,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc
    if revoked is None:
        raise HTTPException(status_code=401, detail="invalid access token")
    return {
        "status": "revoked",
        "sessionId": revoked.get("sessionId"),
        "scope": revoked.get("scope", scope),
        "tokenFamilyId": revoked.get("tokenFamilyId"),
        "revocationReceiptId": revoked.get("revocationReceiptId"),
        "revokedSessionCount": int(revoked.get("revokedSessionCount") or 0),
        "revokedFamilyCount": int(revoked.get("revokedFamilyCount") or 0),
        "contractVersion": 2,
    }


@app.post("/auth/data-export")
def export_account_data(request: Request) -> JSONResponse:
    """Return the caller's bounded application-data export with no caching."""

    user_id = _request_user_principal_id(request)
    if user_id is None:
        raise HTTPException(status_code=401, detail="user access token is required")
    user = _store_get_user(user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="account not found")
    if str(user.get("deletionState") or "active") != "active":
        raise HTTPException(
            status_code=409,
            detail={
                "code": "data_export_unavailable_after_deletion",
                "message": "data export must be requested before account deletion",
            },
        )
    try:
        export = build_module_owned_data_export(store, user_id=user_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="account not found") from exc
    return JSONResponse(
        content=export,
        headers={
            "Cache-Control": "no-store, private",
            "Pragma": "no-cache",
        },
    )


def _active_data_export_user_or_raise(user_id: str) -> Dict[str, Any]:
    user = _store_get_user(user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="account not found")
    if str(user.get("deletionState") or "active") != "active":
        raise HTTPException(
            status_code=409,
            detail={
                "code": "data_export_unavailable_after_deletion",
                "message": "data export must be requested before account deletion",
            },
        )
    return user


def _materialize_account_data_export_job(job_id: str, owner_user_id: str) -> None:
    try:
        detached_context = getattr(store, "detached_background_context", None)
        if callable(detached_context):
            with detached_context():
                materialize_data_export_job(
                    store,
                    job_id=job_id,
                    owner_user_id=owner_user_id,
                    export_builder=build_module_owned_data_export,
                )
        else:
            materialize_data_export_job(
                store,
                job_id=job_id,
                owner_user_id=owner_user_id,
                export_builder=build_module_owned_data_export,
            )
    except Exception as exc:  # pragma: no cover - route tests assert stored state
        logger.error(
            "data export materialization failed job_id=%s error_type=%s",
            job_id,
            type(exc).__name__,
        )


def _load_account_data_export_job_or_raise(
    job_id: str,
    *,
    owner_user_id: str,
    include_artifact: bool = False,
) -> Dict[str, Any]:
    job = store.get_data_export_job(
        job_id,
        owner_user_id=owner_user_id,
        include_artifact=include_artifact,
    )
    if job is None:
        raise HTTPException(status_code=404, detail={"code": "dataExportJobNotFound"})
    if job.get("status") != "expired" and is_data_export_job_expired(job):
        expired = store.expire_data_export_job(
            job_id,
            owner_user_id=owner_user_id,
            updated_at=datetime.now(timezone.utc).isoformat(),
        )
        job = expired.get("job") or job
    return job


def _data_export_media_objects(owner_user_id: str) -> list[Mapping[str, Any]]:
    lister = getattr(store, "list_owner_truth_media_export_objects", None)
    if not callable(lister):
        return []
    return list(lister(owner_user_id))


def _read_data_export_media_object(
    owner_user_id: str,
    item: Mapping[str, Any],
) -> bytes:
    vault_id = str(item.get("vaultId") or "").strip()
    source_object_id = str(item.get("sourceObjectId") or "").strip()
    if not vault_id or not source_object_id:
        raise DataExportPackageError("dataExportMediaReferenceInvalid")
    context = OwnerTruthCommandContext(
        vault_id=vault_id,
        owner_subject_id=owner_user_id,
        actor_subject_id=owner_user_id,
    )
    with store.request_unit_of_work(
        correlation_id=f"data-export-media-read:{source_object_id}",
        command_id=None,
    ):
        source_object, payload = OWNER_TRUTH_MEDIA_INGESTION_SERVICE.read_content(
            context=context,
            source_object_id=source_object_id,
        )
    if str(source_object.get("ownerSubjectId") or "") != owner_user_id:
        raise DataExportPackageError("dataExportMediaOwnerMismatch")
    return payload


@app.post("/auth/data-export/jobs", status_code=202)
def create_account_data_export_job(
    request: Request,
    payload: Dict[str, Any],
    background_tasks: BackgroundTasks,
) -> Dict[str, Any]:
    user_id = _request_user_principal_id(request)
    if user_id is None:
        raise HTTPException(status_code=401, detail="user access token is required")
    _active_data_export_user_or_raise(user_id)
    try:
        record = create_data_export_job_record(
            owner_user_id=user_id,
            request_key=payload.get("requestKey"),
        )
    except DataExportJobError as exc:
        raise HTTPException(
            status_code=400,
            detail={"code": "dataExportJobInvalid", "message": str(exc)},
        ) from exc
    result = store.create_data_export_job(record)
    job = result["job"]
    if job.get("status") == "queued":
        background_tasks.add_task(
            _materialize_account_data_export_job,
            str(job["id"]),
            user_id,
        )
    return public_data_export_job(job)


@app.get("/auth/data-export/jobs/{job_id}")
def read_account_data_export_job(job_id: str, request: Request) -> Dict[str, Any]:
    user_id = _request_user_principal_id(request)
    if user_id is None:
        raise HTTPException(status_code=401, detail="user access token is required")
    job = _load_account_data_export_job_or_raise(job_id, owner_user_id=user_id)
    return public_data_export_job(job)


@app.post("/auth/data-export/jobs/{job_id}/retry", status_code=202)
def retry_account_data_export_job(
    job_id: str,
    request: Request,
    background_tasks: BackgroundTasks,
) -> Dict[str, Any]:
    user_id = _request_user_principal_id(request)
    if user_id is None:
        raise HTTPException(status_code=401, detail="user access token is required")
    _active_data_export_user_or_raise(user_id)
    current = _load_account_data_export_job_or_raise(job_id, owner_user_id=user_id)
    if current.get("status") == "expired":
        raise HTTPException(status_code=409, detail={"code": "dataExportJobExpired"})
    result = store.retry_data_export_job(
        job_id,
        owner_user_id=user_id,
        updated_at=datetime.now(timezone.utc).isoformat(),
    )
    job = result.get("job")
    if job is None:
        raise HTTPException(status_code=404, detail={"code": "dataExportJobNotFound"})
    if result.get("outcome") == "queued":
        background_tasks.add_task(
            _materialize_account_data_export_job,
            job_id,
            user_id,
        )
    elif job.get("status") != "failed":
        raise HTTPException(
            status_code=409,
            detail={"code": "dataExportJobNotRetryable", "status": job.get("status")},
        )
    return public_data_export_job(job)


@app.post("/auth/data-export/jobs/{job_id}/download-credential")
def issue_account_data_export_download_credential(
    job_id: str,
    request: Request,
) -> JSONResponse:
    user_id = _request_user_principal_id(request)
    if user_id is None:
        raise HTTPException(status_code=401, detail="user access token is required")
    _active_data_export_user_or_raise(user_id)
    job = _load_account_data_export_job_or_raise(job_id, owner_user_id=user_id)
    if job.get("status") not in DATA_EXPORT_DOWNLOADABLE_STATES:
        raise HTTPException(
            status_code=409,
            detail={"code": "dataExportJobNotReady", "status": job.get("status")},
        )
    try:
        credential = create_data_export_download_credential(
            job_id=job_id,
            owner_user_id=user_id,
            job_expires_at=job.get("expiresAt"),
        )
    except DataExportJobStateError as exc:
        raise HTTPException(status_code=409, detail={"code": "dataExportJobExpired"}) from exc
    result = store.issue_data_export_download_credential(
        job_id=job_id,
        owner_user_id=user_id,
        token_hash=str(credential["tokenHash"]),
        issued_at=str(credential["issuedAt"]),
        expires_at=str(credential["expiresAt"]),
    )
    if result.get("outcome") != "issued":
        raise HTTPException(status_code=404, detail={"code": "dataExportJobNotFound"})
    return JSONResponse(
        content=public_data_export_download_credential(credential),
        headers={"Cache-Control": "no-store, private", "Pragma": "no-cache"},
    )


@app.get("/auth/data-export/jobs/{job_id}/download")
def download_account_data_export_job(
    job_id: str,
    request: Request,
    format: str = Query(default="json", pattern="^(json|zip)$"),
) -> Response:
    user_id = _request_user_principal_id(request)
    if user_id is None:
        raise HTTPException(status_code=401, detail="user access token is required")
    _active_data_export_user_or_raise(user_id)
    job = _load_account_data_export_job_or_raise(
        job_id,
        owner_user_id=user_id,
        include_artifact=True,
    )
    if job.get("status") not in DATA_EXPORT_DOWNLOADABLE_STATES:
        raise HTTPException(
            status_code=409,
            detail={"code": "dataExportJobNotReady", "status": job.get("status")},
        )
    artifact = job.get("artifact")
    if not isinstance(artifact, Mapping):
        raise HTTPException(status_code=503, detail={"code": "dataExportArtifactUnavailable"})
    download_token = str(
        request.headers.get("x-dreamjourney-export-token") or ""
    ).strip()
    if not download_token.startswith("dec_") or len(download_token) > 128:
        raise HTTPException(
            status_code=401,
            detail={"code": "dataExportDownloadCredentialRequired"},
        )
    package = None
    if format == "zip":
        try:
            package = materialize_data_export_package(
                job_id=job_id,
                owner_user_id=user_id,
                artifact=artifact,
                media_objects=_data_export_media_objects(user_id),
                media_reader=lambda item: _read_data_export_media_object(user_id, item),
            )
        except DataExportPackageError as exc:
            raise HTTPException(status_code=503, detail={"code": exc.code}) from exc
        except OwnerTruthMediaIngestionError as exc:
            raise HTTPException(
                status_code=503,
                detail={"code": "dataExportMediaUnavailable"},
            ) from exc
    consumed = store.consume_data_export_download_credential(
        job_id=job_id,
        owner_user_id=user_id,
        token_hash=hashlib.sha256(download_token.encode("utf-8")).hexdigest(),
        consumed_at=datetime.now(timezone.utc).isoformat(),
    )
    if consumed.get("outcome") != "consumed":
        if package is not None:
            package.cleanup()
        raise HTTPException(
            status_code=401,
            detail={"code": "dataExportDownloadCredentialInvalid"},
        )
    if package is not None:
        return FileResponse(
            path=package.path,
            media_type="application/zip",
            filename=f"dreamjourney-data-{job_id}.zip",
            headers={
                "Cache-Control": "no-store, private",
                "Pragma": "no-cache",
                "X-Content-SHA256": package.content_sha256,
                "X-DreamJourney-Media-Count": str(package.media_count),
            },
            background=BackgroundTask(package.cleanup),
        )
    return JSONResponse(
        content=dict(artifact),
        headers={
            "Cache-Control": "no-store, private",
            "Pragma": "no-cache",
            "Content-Disposition": f'attachment; filename="dreamjourney-data-{job_id}.json"',
            "X-Content-SHA256": str(job.get("artifactHash") or ""),
        },
    )


@app.get(
    "/ops/data-rights/requests/{request_id}/evidence",
    include_in_schema=False,
)
def observe_data_rights_evidence(request_id: str) -> JSONResponse:
    """Return a machine-only, read-only evidence projection for one request."""

    try:
        report = _build_data_rights_evidence_report(request_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail={"code": "rightsRequestNotFound"}) from exc
    except DataRightsEvidenceProjectionError as exc:
        logger.error("data rights evidence projection failed: %s", exc)
        raise HTTPException(
            status_code=503,
            detail={"code": "rightsEvidenceUnavailable"},
        ) from exc
    return JSONResponse(
        content=report,
        headers={
            "Cache-Control": "no-store",
            "Pragma": "no-cache",
        },
    )


def _build_data_rights_evidence_report(request_id: str) -> Dict[str, Any]:
    """Build the shared redacted projection without exposing Provider values."""

    summary = store.summarize_rights_request(request_id)
    if summary is None:
        raise LookupError("rights request not found")
    list_access_revocations = getattr(store, "list_rights_access_revocation_outbox", None)
    access_revocations = (
        list_access_revocations(request_id)
        if callable(list_access_revocations)
        else []
    )
    list_external_effect_receipts = getattr(
        store,
        "list_rights_external_effect_receipts",
        None,
    )
    external_effect_receipts = (
        list_external_effect_receipts(request_id)
        if callable(list_external_effect_receipts)
        else []
    )
    return build_data_rights_evidence_projection(
        summary,
        access_revocation_events=access_revocations,
        linked_effect_observations=external_effect_receipts,
    )


def _store_get_user(user_id: str) -> Optional[Dict[str, Any]]:
    get_user = getattr(store, "get_user", None)
    if not callable(get_user):
        return None
    return get_user(user_id)


def _parse_account_datetime(value: Any) -> datetime:
    text = str(value or "").strip()
    if not text:
        return datetime.min.replace(tzinfo=timezone.utc)
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def _account_restore_deadline_expired(user: Dict[str, Any]) -> bool:
    deadline = _parse_account_datetime(user.get("restoreDeadline") or user.get("purgeAfter"))
    return deadline < datetime.now(timezone.utc)


def _restore_soft_deleted_account_or_raise(
    *,
    user_id: str,
    phone: str,
    nickname: str = "",
) -> Dict[str, Any]:
    user = _store_get_user(user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="account not found")
    if user.get("deletionState") == "purged":
        raise HTTPException(status_code=410, detail="account was permanently deleted")
    if user.get("deletionState") != "softDeleted":
        return user
    if int(user.get("restoreCount") or 0) >= ACCOUNT_RESTORE_LIMIT:
        raise HTTPException(status_code=410, detail="account restore chance already used")
    if _account_restore_deadline_expired(user):
        raise HTTPException(status_code=410, detail="account restore deadline expired")
    restored = store.restore_user(user_id, phone=phone, nickname=nickname)
    if restored is None:
        raise HTTPException(status_code=404, detail="account not found")
    return restored


def _require_account_deletion_confirmations(payload: Dict[str, Any]) -> None:
    if not bool(payload.get("firstConfirmation")) or not bool(payload.get("secondConfirmation")):
        raise HTTPException(status_code=400, detail="two deletion confirmations are required")


def _account_delete_command_id(request: Request, payload: Dict[str, Any], user_id: str) -> str:
    explicit = str(
        payload.get("commandId")
        or request.headers.get("idempotency-key")
        or ""
    ).strip()
    if explicit:
        return explicit
    # Legacy callers do not have a command id. Keep compatibility without
    # pretending separate legacy requests are idempotent.
    return f"legacy-account-delete:{user_id}:{secrets.token_hex(16)}"


def _account_delete_rights_summary(request_id: str, *, outcome: Optional[str] = None) -> Dict[str, Any]:
    summary = store.summarize_rights_request(request_id) or {}
    request_record = summary.get("request") or {}
    response = {
        "requestId": str(request_record.get("id") or request_id),
        "status": str(request_record.get("status") or "unknown"),
        "contractVersion": int(request_record.get("contractVersion") or 1),
        "executionCount": len(summary.get("executions") or []),
        "receiptCount": len(summary.get("receipts") or []),
    }
    if outcome:
        response["outcome"] = outcome
    try:
        evidence = _build_data_rights_evidence_report(request_id)
        external = evidence.get("externalEffects") or {}
        domains = external.get("domains") or []
        external_status = str(external.get("status") or "unknown")
        access_state = str(external.get("accessState") or "notConfirmed")
        uncompleted_count = int(external.get("uncompletedDomainCount") or 0)
        response["externalCleanup"] = {
            "schemaVersion": int(external.get("schemaVersion") or 1),
            "status": external_status,
            "accessState": access_state,
            "domainCount": len(domains),
            "uncompletedDomainCount": uncompleted_count,
            "verifiedComplete": (
                external_status == "completed"
                and access_state == "revoked"
                and uncompleted_count == 0
            ),
            "domains": [
                {
                    "domain": str(item.get("domain") or "unknown"),
                    "status": str(item.get("status") or "unknown"),
                    "requiresFollowUp": bool(item.get("requiresFollowUp")),
                }
                for item in domains
                if isinstance(item, Mapping)
            ],
        }
    except (DataRightsEvidenceProjectionError, LookupError, TypeError, ValueError):
        response["externalCleanup"] = {
            "schemaVersion": 1,
            "status": "unknown",
            "accessState": "notConfirmed",
            "domainCount": 0,
            "uncompletedDomainCount": 0,
            "verifiedComplete": False,
            "domains": [],
        }
    return response


def _prepare_account_delete_rights_request(
    request: Request,
    *,
    payload: Dict[str, Any],
    user_id: str,
    phone: str,
    existing_user: Dict[str, Any],
) -> Dict[str, Any]:
    lifecycle_marker = str(int(existing_user.get("restoreCount") or 0))
    try:
        contract_request = make_account_delete_request(
            command_id=_account_delete_command_id(request, payload, user_id),
            subject_id=user_id,
            phone=phone,
            lifecycle_marker=lifecycle_marker,
            scope=payload.get("rightsScope"),
        )
        return store.create_rights_request(contract_request)
    except DataRightsCommandConflict as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "rightsCommandConflict",
                "message": "commandId cannot be reused with a different deletion payload",
            },
        ) from exc
    except DataRightsContractError as exc:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "rightsRequestInvalid",
                "message": str(exc),
            },
        ) from exc


def _record_account_delete_rights_completion(
    request_id: str,
    *,
    request_record: Dict[str, Any],
    deletion: Dict[str, Any],
) -> Dict[str, Any]:
    updated_at = str(
        deletion.get("updatedAt")
        or deletion.get("deletedAt")
        or datetime.now(timezone.utc).isoformat()
    )
    # Rebuild only the redacted contract fields returned by the store. No raw
    # phone or request payload is required to create the execution receipt.
    from app.services.data_rights_contract import DataRightsRequest

    redacted_request = DataRightsRequest(
        request_id=str(request_record.get("id") or request_id),
        command_id_hash=str(request_record.get("commandIdHash") or ""),
        payload_hash=str(request_record.get("payloadHash") or ""),
        subject_hash=str(request_record.get("subjectHash") or ""),
        identity_proof_hash=str(request_record.get("identityProofHash") or ""),
        action=str(request_record.get("action") or "account.delete"),
        scope_hash=str(request_record.get("scopeHash") or ""),
        executions=(),
        created_at=str(request_record.get("createdAt") or updated_at),
        updated_at=str(request_record.get("updatedAt") or updated_at),
    )
    plan = completed_account_delete_execution(redacted_request, updated_at=updated_at)
    store.record_rights_execution(
        request_id,
        module_id=plan["moduleId"],
        resource_type=plan["resourceType"],
        execution_id_hash=plan["executionIdHash"],
        outcome=plan["outcome"],
        evidence_id_hash=plan["evidenceIdHash"],
        updated_at=plan["updatedAt"],
    )
    store.append_resource_deletion_receipt(
        receipt_id=plan["receiptId"],
        request_id=request_id,
        execution_id_hash=plan["executionIdHash"],
        module_id=plan["moduleId"],
        resource_scope_hash=plan["resourceScopeHash"],
        outcome=plan["outcome"],
        receipt_hash=plan["receiptHash"],
        evidence_event_id_hash=plan["evidenceIdHash"],
        created_at=plan["updatedAt"],
        retention_until=deletion.get("purgeAfter"),
    )
    return _account_delete_rights_summary(request_id, outcome="recorded")


def _record_account_access_revocation(
    *,
    request_id: str,
    user_id: str,
    deletion: Dict[str, Any],
    session_revocation: Dict[str, Any],
    delegated_grant_revocation: Dict[str, Any],
) -> Dict[str, Any]:
    auth_epoch = int(deletion.get("authEpoch") or 0)
    event_id = "rar_" + hashlib.sha256(
        f"{request_id}:RightsAccessRevoked".encode("utf-8")
    ).hexdigest()[:32]
    recorded = store.record_rights_access_revocation_outbox(
        event_id=event_id,
        request_id=request_id,
        user_id=user_id,
        auth_epoch=auth_epoch,
        provider_capability_state=str(
            deletion.get("providerCapabilityState") or "revoked"
        ),
        session_revocation=session_revocation,
        delegated_grant_revocation=delegated_grant_revocation,
        created_at=str(
            deletion.get("updatedAt")
            or deletion.get("deletedAt")
            or datetime.now(timezone.utc).isoformat()
        ),
    )
    event = recorded["event"]
    return {
        "eventId": event["id"],
        "eventType": event["eventType"],
        "status": event["status"],
        "authEpoch": event["authEpoch"],
        "providerCapabilityState": event["providerCapabilityState"],
        "outcome": recorded["outcome"],
    }


def _revoke_voice_profiles_for_account_deletion(user_id: str) -> Dict[str, Any]:
    """Persist the local voice authority fence before account deletion returns."""

    revoked_profile_count = 0
    for profile in store.list_voice_profiles(user_id):
        state = canonical_lifecycle_state(profile)
        if state in {
            VoiceProfileLifecycleState.DELETING,
            VoiceProfileLifecycleState.DELETED,
        }:
            continue
        if (
            state is VoiceProfileLifecycleState.PAUSED
            and str(profile.get("sampleStatus") or "") == "disabled"
            and profile.get("isEnabled") is False
        ):
            continue
        paused = _voice_profile_lifecycle_update(profile, "disabled")
        voice_profile_id = str(paused.get("voiceProfileId") or "").strip()
        if voice_profile_id:
            slot_update = _update_voice_clone_slot(voice_profile_id, "disabled")
            if slot_update is not None:
                paused["providerSlotState"] = str(slot_update.get("status") or "disabled")
        store.save_voice_profile(user_id, paused)
        revoked_profile_count += 1
    return {
        "status": "revoked",
        "revokedProfileCount": revoked_profile_count,
    }


_ACCOUNT_DELETE_EXTERNAL_EFFECTS = (
    ("objectStorage", "unsupported", "objectStorageNoExternalTarget"),
    ("providerVoice", "unsupported", "providerVoiceExitAdapterNotConfigured"),
    (
        "providerDigitalHuman",
        "unsupported",
        "providerDigitalHumanExitAdapterNotConfigured",
    ),
    (
        "notificationDelivery",
        "unsupported",
        "notificationDeliveryExitAdapterNotConfigured",
    ),
    ("backupRetention", "pending", "backupRetentionExternalReceiptPending"),
)


def _record_account_delete_external_effect_boundaries(
    *,
    request_id: str,
    request_record: Dict[str, Any],
    deletion: Dict[str, Any],
) -> None:
    """Persist current external cleanup boundaries after access is revoked.

    These records intentionally describe only the currently configured exit
    capability. They never claim Provider or object deletion completed merely
    because the account's local access was suspended.
    """

    owner_subject_hash = str(request_record.get("subjectHash") or "").strip()
    observed_at = str(
        deletion.get("updatedAt")
        or deletion.get("deletedAt")
        or datetime.now(timezone.utc).isoformat()
    )
    retention_until = deletion.get("purgeAfter")
    if not owner_subject_hash:
        raise ValueError("account deletion rights request is missing subject hash")
    recorder = getattr(store, "record_rights_external_effect_receipt", None)
    if not callable(recorder):
        raise RuntimeError("data-rights external-effect receipt store is unavailable")

    for domain, state, reason_code in _ACCOUNT_DELETE_EXTERNAL_EFFECTS:
        recorder(
            DataRightsExternalEffectReceipt(
                request_id=request_id,
                owner_subject_hash=owner_subject_hash,
                domain=domain,
                effect_identity_hash=hashlib.sha256(
                    f"{request_id}:accountDelete:{domain}".encode("utf-8")
                ).hexdigest(),
                state=state,
                provider_receipt_present=False,
                reason_code=reason_code,
                observed_at=observed_at,
                retention_until=(
                    str(retention_until) if domain == "backupRetention" and retention_until else None
                ),
            )
        )


@app.post("/auth/delete")
def soft_delete_account(request: Request, payload: Dict[str, Any]) -> Dict[str, Any]:
    user_id, payload = _principal_owned_payload(request, payload)
    phone = str(payload.get("phone") or "").strip()
    if not phone:
        raise HTTPException(status_code=400, detail="phone is required")
    _require_account_deletion_confirmations(payload)
    with store.auth_user_operation(user_id):
        existing_user = _store_get_user(user_id)
        if existing_user is not None and existing_user.get("deletionState") == "purged":
            raise HTTPException(status_code=410, detail="account was permanently deleted")
        if existing_user is None:
            raise HTTPException(status_code=404, detail="account not found")
        rights_result = _prepare_account_delete_rights_request(
            request,
            payload=payload,
            user_id=user_id,
            phone=phone,
            existing_user=existing_user,
        )
        rights_record = rights_result["request"]
        if (
            rights_result["outcome"] == "deduplicated"
            and str(rights_record.get("status") or "") == "completed"
        ):
            deletion = store.soft_delete_user(
                user_id,
                phone=phone,
                deletion_request_id=str(rights_record.get("id") or ""),
            )
            if deletion is None:
                raise HTTPException(status_code=404, detail="account not found")
            voice_profile_revocation = _revoke_voice_profiles_for_account_deletion(user_id)
            delegated_grant_revocation = _delegated_access_service().revoke_subject_access(
                user_id,
                reason="accountSoftDeleted",
            )
            session_revocation = _auth_session_service().revoke_all_for_user(
                user_id,
                reason="accountSoftDeleted",
            )
            access_revocation = _record_account_access_revocation(
                request_id=str(rights_record.get("id") or ""),
                user_id=user_id,
                deletion=deletion,
                session_revocation=session_revocation,
                delegated_grant_revocation=delegated_grant_revocation,
            )
            _record_account_delete_external_effect_boundaries(
                request_id=str(rights_record.get("id") or ""),
                request_record=rights_record,
                deletion=deletion,
            )
            rights_summary = _account_delete_rights_summary(
                str(rights_record.get("id") or ""),
                outcome="deduplicated",
            )
            return {
                "status": "softDeleted",
                "contractVersion": ACCOUNT_DELETION_CONTRACT_VERSION,
                "deletion": deletion,
                "policy": {
                    "dataExportSupported": True,
                    "dataExportState": "availableBeforeDeletionOnly",
                    "retentionDays": ACCOUNT_DELETION_RETENTION_DAYS,
                    "restoreLimit": ACCOUNT_RESTORE_LIMIT,
                    "restoreBySamePhone": True,
                },
                "sessionRevocation": session_revocation,
                "delegatedGrantRevocation": delegated_grant_revocation,
                "accessRevocation": access_revocation,
                "voiceProfileRevocation": voice_profile_revocation,
                "rights": rights_summary,
            }
        deletion = store.soft_delete_user(
            user_id,
            phone=phone,
            deletion_request_id=str(rights_record.get("id") or ""),
        )
        if deletion is None:
            raise HTTPException(status_code=404, detail="account not found")
        voice_profile_revocation = _revoke_voice_profiles_for_account_deletion(user_id)
        delegated_grant_revocation = _delegated_access_service().revoke_subject_access(
            user_id,
            reason="accountSoftDeleted",
        )
        session_revocation = _auth_session_service().revoke_all_for_user(
            user_id,
            reason="accountSoftDeleted",
        )
        access_revocation = _record_account_access_revocation(
            request_id=str(rights_record.get("id") or ""),
            user_id=user_id,
            deletion=deletion,
            session_revocation=session_revocation,
            delegated_grant_revocation=delegated_grant_revocation,
        )
        _record_account_delete_external_effect_boundaries(
            request_id=str(rights_record.get("id") or ""),
            request_record=rights_record,
            deletion=deletion,
        )
        rights_summary = _record_account_delete_rights_completion(
            str(rights_record.get("id") or ""),
            request_record=rights_record,
            deletion=deletion,
        )
    return {
        "status": "softDeleted",
        "contractVersion": ACCOUNT_DELETION_CONTRACT_VERSION,
        "deletion": deletion,
        "policy": {
            "dataExportSupported": True,
            "dataExportState": "availableBeforeDeletionOnly",
            "retentionDays": ACCOUNT_DELETION_RETENTION_DAYS,
            "restoreLimit": ACCOUNT_RESTORE_LIMIT,
            "restoreBySamePhone": True,
        },
        "sessionRevocation": session_revocation,
        "delegatedGrantRevocation": delegated_grant_revocation,
        "accessRevocation": access_revocation,
        "voiceProfileRevocation": voice_profile_revocation,
        "rights": rights_summary,
    }


@app.post("/auth/restore")
def restore_account(request: Request, payload: Dict[str, Any]) -> Any:
    if not AUTH_LEGACY_PHONE_LOGIN_ENABLED:
        return _legacy_identity_upgrade_response(request)
    phone = str(payload.get("phone") or "").strip()
    nickname = str(payload.get("nickname") or "").strip()
    if not phone:
        raise HTTPException(status_code=400, detail="phone is required")
    user_id = stable_user_id(phone)
    with store.auth_user_operation(user_id):
        user = _restore_soft_deleted_account_or_raise(
            user_id=user_id,
            phone=phone,
            nickname=nickname,
        )
    return {"status": "restored", "user": user}


def _account_purge_server_cutoff() -> str:
    """Provide the only allowed purge clock for the machine-only endpoint."""

    return datetime.now(timezone.utc).isoformat()


@app.post("/auth/purge-expired-deletions")
def purge_expired_account_deletions(_payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    # Client-supplied cutoffs could permanently delete an otherwise restorable
    # account. The scheduler may supply a body for tracing, but never a clock.
    cutoff = _account_purge_server_cutoff()
    purged = store.purge_expired_deleted_users(cutoff)
    return {
        "status": "purgeScanCompleted",
        "cutoff": cutoff,
        "cutoffSource": "serverClock",
        "purgedCount": len(purged),
        "contractVersion": ACCOUNT_DELETION_CONTRACT_VERSION,
    }


def _optional_password(payload: Dict[str, Any], key: str) -> Optional[str]:
    if key not in payload or payload.get(key) is None:
        return None
    value = str(payload.get(key) or "")
    return value if value else None


def _required_password(payload: Dict[str, Any], key: str, *, min_length: int = 1) -> str:
    value = str(payload.get(key) or "")
    if not value:
        raise HTTPException(status_code=400, detail=f"{key} is required")
    if len(value) < min_length:
        raise HTTPException(status_code=400, detail=f"{key} is too short")
    return value


@app.post("/auth/password")
def change_password(request: Request, payload: Dict[str, Any]) -> Dict[str, Any]:
    user_id, payload = _principal_owned_payload(request, payload)
    old_password = _required_password(payload, "oldPassword")
    new_password = _required_password(payload, "newPassword", min_length=8)

    with store.auth_user_operation(user_id):
        credential = store.get_password_credential(user_id)
        if credential is None:
            raise HTTPException(status_code=409, detail="password credential not configured")
        if not verify_password(old_password, credential):
            raise HTTPException(status_code=401, detail="invalid password")

        store.save_password_credential(user_id, make_password_credential(new_password))
        session_revocation = _auth_session_service().revoke_all_for_user(
            user_id,
            reason="passwordChanged",
        )
    return {
        "status": "changed",
        "userId": user_id,
        "sessionRevocation": session_revocation,
    }


_ALLOWED_PROFILE_GENDERS = {"男", "女", "不便透露"}


def _optional_profile_text(payload: Dict[str, Any], key: str, max_length: int) -> Optional[str]:
    if key not in payload or payload.get(key) is None:
        return None
    value = str(payload.get(key) or "").strip()
    if not value:
        return None
    if len(value) > max_length:
        raise HTTPException(status_code=400, detail=f"{key} is too long")
    return value


def _sanitize_profile_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    user_id = str(payload.get("userId") or "").strip()
    nickname = str(payload.get("nickname") or "").strip()
    if not user_id:
        raise HTTPException(status_code=400, detail="userId is required")
    if not nickname:
        raise HTTPException(status_code=400, detail="nickname is required")
    if len(nickname) > 24:
        raise HTTPException(status_code=400, detail="nickname is too long")

    gender = _optional_profile_text(payload, "gender", 8)
    if gender is not None and gender not in _ALLOWED_PROFILE_GENDERS:
        raise HTTPException(status_code=400, detail="unsupported gender")

    profile = {
        "userId": user_id,
        "nickname": nickname,
    }
    region = _optional_profile_text(payload, "region", 32)
    avatar_name = _optional_profile_text(payload, "avatarName", 64)
    if gender is not None:
        profile["gender"] = gender
    if region is not None:
        profile["region"] = region
    if avatar_name is not None:
        profile["avatarName"] = avatar_name
    return profile


def _required_text(payload: Dict[str, Any], key: str, max_length: int = 160) -> str:
    value = str(payload.get(key) or "").strip()
    if not value:
        raise HTTPException(status_code=400, detail=f"{key} is required")
    return value[:max_length]


def _safe_file_name(value: str) -> str:
    candidate = PurePosixPath(value).name.strip()
    if not candidate or candidate in {".", ".."}:
        return "media.bin"
    return "".join(ch for ch in candidate if ch.isalnum() or ch in {".", "-", "_"}) or "media.bin"


def _safe_object_segment(value: str, fallback: str) -> str:
    segment = "".join(ch for ch in value.strip() if ch.isalnum() or ch in {"-", "_"})
    return segment or fallback


def _archive_media_upload_intent_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    try:
        safe_scope = sanitize_archive_item_payload(payload)
    except ValueError as exc:
        raise HTTPException(status_code=403, detail=str(exc))

    user_id = _required_text(payload, "userId", 96)
    archive_item_id = _required_text(payload, "archiveItemId", 128)
    kind = _required_text(payload, "kind", 32).lower()
    if kind not in ARCHIVE_MEDIA_UPLOAD_LIMITS:
        raise HTTPException(status_code=400, detail=f"unsupported media kind: {kind}")

    file_size_bytes = int(payload.get("fileSizeBytes") or 0)
    if file_size_bytes <= 0:
        raise HTTPException(status_code=400, detail="fileSizeBytes is required")
    max_file_size_bytes = ARCHIVE_MEDIA_UPLOAD_LIMITS[kind]
    if file_size_bytes > max_file_size_bytes:
        raise HTTPException(status_code=413, detail="file too large")

    content_type = _required_text(payload, "contentType", 128)
    if not content_type.startswith(f"{kind}/"):
        raise HTTPException(status_code=400, detail="contentType does not match media kind")

    file_name = _safe_file_name(_required_text(payload, "fileName", 180))
    user_id_segment = _safe_object_segment(user_id, "user")
    archive_item_id_segment = _safe_object_segment(archive_item_id, "archive_item")
    persona_scope = str(safe_scope["personaScope"])
    digital_human_id = str(safe_scope["digitalHumanId"])
    digital_human_id_segment = _safe_object_segment(digital_human_id, "digital_human")
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=ARCHIVE_MEDIA_UPLOAD_TTL_SECONDS)
    upload_intent_id = f"upload_intent_{archive_item_id}"
    object_key = "/".join(
        [
            user_id_segment,
            persona_scope,
            digital_human_id_segment,
            kind,
            archive_item_id_segment,
            file_name,
        ]
    )

    return {
        "uploadIntentId": upload_intent_id,
        "archiveItemId": archive_item_id,
        "kind": kind,
        "storageProvider": ARCHIVE_MEDIA_UPLOAD_PROVIDER,
        "providerDisplayName": ARCHIVE_MEDIA_UPLOAD_PROVIDER_DISPLAY_NAME,
        "providerMode": ARCHIVE_MEDIA_UPLOAD_PROVIDER_MODE,
        "requiresClientUpload": ARCHIVE_MEDIA_REQUIRES_CLIENT_UPLOAD,
        "uploadURLScheme": ARCHIVE_MEDIA_UPLOAD_URL_SCHEME,
        "realProviderReady": ARCHIVE_MEDIA_REAL_PROVIDER_READY,
        "providerSwitchContractVersion": ARCHIVE_MEDIA_PROVIDER_SWITCH_CONTRACT_VERSION,
        "clientUploadAction": ARCHIVE_MEDIA_CLIENT_UPLOAD_ACTION,
        "objectKey": object_key,
        "uploadURL": f"mock://archive-media/{object_key}",
        "expiresAt": expires_at.isoformat(),
        "expiresInSeconds": ARCHIVE_MEDIA_UPLOAD_TTL_SECONDS,
        "maxFileSizeBytes": max_file_size_bytes,
        "requiredHeaders": {
            "Content-Type": content_type,
            "x-dreamjourney-upload-intent": upload_intent_id,
        },
        "fileSizeBytes": file_size_bytes,
        "fileName": file_name,
        "contentType": content_type,
        "personaScope": persona_scope,
        "digitalHumanId": digital_human_id,
        "metadataOnly": True,
    }


def _safe_voice_profile_id(value: str, user_id: str) -> str:
    candidate = _safe_object_segment(value, "")
    if candidate:
        return candidate[:96]
    return f"voice_profile_{_safe_object_segment(user_id, 'user')}"


def _voice_profile_creation_command_id(
    payload: Mapping[str, Any],
    *,
    user_id: str,
    voice_profile_id: str,
) -> str:
    explicit = str(payload.get("commandId") or "").strip()
    if explicit:
        if len(explicit) < 8 or len(explicit) > 128 or any(
            not (character.isalnum() or character in {"-", "_", ".", ":"})
            for character in explicit
        ):
            raise HTTPException(status_code=400, detail="commandId is invalid")
        return explicit
    # Compatibility for clients released before PC-A4. The signed sample
    # authorization receipt is request-bound and makes retries deterministic;
    # current clients always send an explicit commandId.
    authorization_reference = str(
        payload.get("sampleAuthorizationReceiptId")
        or payload.get("sampleAuthorizationStatementId")
        or ""
    ).strip()
    if not authorization_reference:
        raise HTTPException(status_code=400, detail="commandId is required")
    digest = hashlib.sha256(
        f"legacy:{user_id}:{voice_profile_id}:{authorization_reference}".encode("utf-8")
    ).hexdigest()
    return f"legacy-{digest[:40]}"


def _voice_profile_creation_http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, VoiceProfileCreationLimitReached):
        return HTTPException(
            status_code=409,
            detail={
                "code": "voice_profile_creation_limit_reached",
                "message": "voice profile creation limit reached",
                "creationQuota": exc.quota,
            },
        )
    return HTTPException(
        status_code=409,
        detail={
            "code": "voice_profile_creation_command_conflict",
            "message": str(exc),
        },
    )


def _voice_clone_provider_speaker_id(profile: Dict[str, Any]) -> str:
    provider_speaker_id = str(profile.get("providerSpeakerId") or "").strip()
    if provider_speaker_id:
        return provider_speaker_id
    voice_profile_id = str(profile.get("voiceProfileId") or "").strip()
    if voice_profile_id.startswith("S_"):
        return voice_profile_id
    return ""


def _voice_clone_public_profile(profile: Dict[str, Any]) -> Dict[str, Any]:
    public_profile = profile_public_projection(profile)
    public_profile.pop("providerSpeakerId", None)
    public_profile.pop("authorizationText", None)
    public_profile.pop("providerEffectReceipt", None)
    for private_receipt_field in (
        "qualityPreviewReceiptHash",
        "qualityPreviewIssuedAt",
        "qualityPreviewExpiresAt",
        "qualityPreviewReceiptVersion",
        "qualityPreviewRetryGeneration",
        "qualityPreviewReceiptConsumedAt",
        "qualityAcceptanceReceiptHash",
        "qualityAcceptanceReceiptIssuedAt",
        "eligibilityReceipt",
        "trainingConsentReceipt",
        "sampleAuthorizationStatementId",
        "sampleAuthorizationReceiptHash",
        "sampleAuthorizationChallengeId",
        "sampleAuthorizationReceiptExpiresAt",
        "retryReservationGeneration",
        "retryReservedAt",
        "sampleHash",
    ):
        public_profile.pop(private_receipt_field, None)
    raw_sample_assessment = public_profile.get("sampleAssessment")
    if isinstance(raw_sample_assessment, dict):
        public_profile["sampleAssessment"] = {
            key: raw_sample_assessment[key]
            for key in (
                "schemaVersion",
                "sampleVersion",
                "format",
                "durationMilliseconds",
                "sampleRateHz",
                "channelCount",
                "sampleWidthBits",
                "estimatedSnrDb",
                "rmsDbfs",
                "peakDbfs",
                "assessmentState",
                "assessedAt",
            )
            if key in raw_sample_assessment
        }
    provider_request_id = str(public_profile.pop("providerRequestId", "") or "").strip()
    provider_log_id = str(public_profile.pop("providerLogId", "") or "").strip()
    public_profile.pop("providerMessage", None)
    public_profile.pop("providerErrorReferenceHash", None)
    public_profile.pop("providerMessageHash", None)
    if provider_request_id:
        public_profile["providerRequestIdHash"] = _provider_reference_hash(provider_request_id)
    if provider_log_id:
        public_profile["providerLogIdHash"] = _provider_reference_hash(provider_log_id)
    public_profile.setdefault(
        "providerBindingMode",
        "legacyDirectProviderId"
        if str(public_profile.get("voiceProfileId") or "").startswith("S_")
        else "unassigned",
    )
    public_profile.setdefault("providerSlotManaged", public_profile.get("providerBindingMode") == "exclusiveSlot")
    if canonical_lifecycle_state(profile) in {
        VoiceProfileLifecycleState.DELETING,
        VoiceProfileLifecycleState.DELETED,
    }:
        public_profile["providerEffectReceipt"] = _voice_profile_provider_delete_effect_receipt(profile)
    public_profile.update(_voice_clone_exit_disclosure(public_profile))
    return public_profile


def _voice_profile_deletion_effect_is_persisted(profile: Mapping[str, Any]) -> bool:
    raw = profile.get("providerEffectReceipt")
    receipt = raw if isinstance(raw, Mapping) else {}
    required_fields = (
        "effectId",
        "operationId",
        "outboxEventId",
        "jobId",
        "providerEffectKey",
        "receiptHash",
    )
    return all(str(receipt.get(field) or "").strip() for field in required_fields)


def _voice_profile_provider_delete_effect_receipt(profile: Mapping[str, Any]) -> Dict[str, Any]:
    """Project a deletion receipt without treating local state as Provider proof."""

    raw = profile.get("providerEffectReceipt")
    raw_receipt = raw if isinstance(raw, Mapping) else {}
    state = str(raw_receipt.get("state") or "pending").strip().lower()
    if state not in {"pending", "accepted", "completed", "failed", "unknown"}:
        state = "pending"
    provider_receipt_present = raw_receipt.get("providerReceiptPresent") is True
    # A local deletion marker is never enough to represent Provider completion.
    if state == "completed" and (
        not provider_receipt_present
        or not _voice_profile_deletion_effect_is_persisted(profile)
    ):
        state = "pending"
    reason_code = str(raw_receipt.get("reasonCode") or "").strip()
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.:-]{0,127}", reason_code):
        reason_code = (
            "providerVoiceDeletionCompleted"
            if state == "completed" and provider_receipt_present
            else "providerVoiceDeletionReceiptPending"
        )
    receipt = {
        "schemaVersion": VOICE_PROFILE_PROVIDER_DELETE_RECEIPT_SCHEMA_VERSION,
        "state": state,
        "providerReceiptPresent": provider_receipt_present,
        "reasonCode": reason_code,
    }
    recorded_at = str(raw_receipt.get("recordedAt") or "").strip()
    if recorded_at:
        receipt["recordedAt"] = recorded_at
    for key in (
        "effectId",
        "operationId",
        "outboxEventId",
        "jobId",
        "providerEffectKey",
        "receiptHash",
    ):
        value = str(raw_receipt.get(key) or "").strip()
        if re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value):
            receipt[key] = value
    return receipt


def _voice_clone_exit_disclosure(profile: Dict[str, Any]) -> Dict[str, Any]:
    """Describe the proven cleanup boundary without fabricating Provider receipts."""
    lifecycle_state = canonical_lifecycle_state(profile)
    if lifecycle_state is VoiceProfileLifecycleState.PAUSED:
        return dict(VOICE_CLONE_EXIT_DISCLOSURE_CONTRACT["accessRevoked"])
    if lifecycle_state in {
        VoiceProfileLifecycleState.DELETING,
        VoiceProfileLifecycleState.DELETED,
    }:
        receipt = _voice_profile_provider_delete_effect_receipt(profile)
        provider_completed = (
            receipt["state"] == "completed"
            and receipt["providerReceiptPresent"] is True
        )
        if provider_completed:
            provider_cleanup_state = "completed"
            exit_state = "completed"
        elif receipt["state"] in {"failed", "unknown"}:
            provider_cleanup_state = "partial"
            exit_state = "partial"
        else:
            # The stored effect is a local intent only. Until a Provider adapter
            # actually dispatches it and persists an upstream receipt, do not
            # represent local acceptance as third-party cleanup in progress.
            return dict(
                VOICE_CLONE_EXIT_DISCLOSURE_CONTRACT["deletionReceiptUnsupported"]
            )
        return {
            "exitState": exit_state,
            "accessRevoked": True,
            "localCleanupState": "tombstoned",
            "providerCleanupState": provider_cleanup_state,
            "providerCleanupReceiptAvailable": receipt["providerReceiptPresent"],
        }
    return {
        "exitState": "active",
        "accessRevoked": False,
        "localCleanupState": "notRequested",
        "providerCleanupState": "notRequested",
        "providerCleanupReceiptAvailable": False,
    }


def _provider_reference_hash(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _voice_clone_quality_preview_receipt_hash(receipt_id: str) -> str:
    return hashlib.sha256(
        f"voice-clone-quality-preview-v1:{receipt_id}".encode("utf-8")
    ).hexdigest()


def _issue_voice_profile_quality_preview_receipt(
    profile: Dict[str, Any],
) -> Tuple[Dict[str, Any], Dict[str, str]]:
    now = datetime.now(timezone.utc)
    receipt_id = secrets.token_urlsafe(32)
    expires_at = now + timedelta(seconds=VOICE_CLONE_QUALITY_PREVIEW_RECEIPT_TTL_SECONDS)
    updated = dict(profile)
    updated["qualityPreviewReceiptHash"] = _voice_clone_quality_preview_receipt_hash(receipt_id)
    updated["qualityPreviewIssuedAt"] = now.isoformat()
    updated["qualityPreviewExpiresAt"] = expires_at.isoformat()
    updated["qualityPreviewReceiptVersion"] = 1
    updated["qualityPreviewRetryGeneration"] = int(
        profile.get("retryGeneration") or 0
    )
    updated["updatedAt"] = now.isoformat()
    return updated, {
        "id": receipt_id,
        "expiresAt": expires_at.isoformat(),
    }


def _provider_public_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    # Legacy provider responses are untrusted transport data.  Only expose the
    # small compatibility surface this endpoint actually needs; shallow key
    # removal is insufficient because provider payloads may nest credentials.
    provider_request_id = str(
        payload.get("providerRequestId", "")
        or payload.get("request_id", "")
        or payload.get("reqid", "")
        or ""
    ).strip()
    provider_log_id = str(
        payload.get("providerLogId", "")
        or payload.get("log_id", "")
        or payload.get("logid", "")
        or ""
    ).strip()

    public_payload: Dict[str, Any] = {}
    code = payload.get("code")
    if isinstance(code, (int, float, str)) and not isinstance(code, bool):
        public_payload["code"] = code
    data = payload.get("data")
    if isinstance(data, str) and data:
        public_payload["data"] = data
    if provider_request_id:
        public_payload["providerRequestIdHash"] = _provider_reference_hash(provider_request_id)
    if provider_log_id:
        public_payload["providerLogIdHash"] = _provider_reference_hash(provider_log_id)
    return public_payload


def _voice_clone_provider_error_code(error: Exception) -> str:
    candidate = str(getattr(error, "provider_error_code", "") or "").strip()
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", candidate):
        return candidate
    if isinstance(error, VoiceCloneProviderUnavailable):
        return "providerUnavailable"
    return "providerOperationFailed"


def _sanitize_voice_profile_provider_metadata(profile: Dict[str, Any]) -> Dict[str, Any]:
    """Remove legacy raw provider diagnostics before a profile is persisted."""

    sanitized = dict(profile)
    sanitized.pop("providerMessage", None)
    sanitized.pop("providerErrorReferenceHash", None)
    sanitized.pop("providerMessageHash", None)
    return sanitized


def _voice_clone_slot_status(sample_status: str) -> str:
    return {
        "pending": "training",
        "ready": "ready",
        "failed": "failed",
        "disabled": "disabled",
        "deleted": "retired",
    }.get(sample_status, "assigned")


def _update_voice_clone_slot(
    voice_profile_id: str,
    sample_status: str,
    *,
    increment_training_attempts: bool = False,
) -> Optional[Dict[str, Any]]:
    update = getattr(store, "update_voice_clone_slot", None)
    if not callable(update):
        return None
    return update(
        voice_profile_id,
        status=_voice_clone_slot_status(sample_status),
        increment_training_attempts=increment_training_attempts,
    )


def _validate_voice_profile_for_synthesis(
    user_id: str,
    voice_profile_id: str,
    *,
    allow_quality_preview: bool = False,
) -> Dict[str, Any]:
    account = _store_get_user(user_id)
    if account is not None and (
        str(account.get("deletionState") or "active") != "active"
        or str(account.get("accessState") or "active") != "active"
        or str(account.get("providerCapabilityState") or "enabled") != "enabled"
    ):
        raise HTTPException(status_code=409, detail="voice profile account authority is revoked")
    profile = store.get_voice_profile(user_id, voice_profile_id)
    if profile is None:
        raise HTTPException(status_code=404, detail="voice profile not found for user")
    lifecycle_state = canonical_lifecycle_state(profile)
    if lifecycle_state is VoiceProfileLifecycleState.PAUSED:
        raise HTTPException(status_code=409, detail="voice profile is paused")
    if lifecycle_state is VoiceProfileLifecycleState.DELETING:
        raise HTTPException(status_code=409, detail="voice profile deletion is pending")
    if lifecycle_state is VoiceProfileLifecycleState.DELETED:
        raise HTTPException(status_code=409, detail="voice profile is deleted")
    if not bool(profile.get("realCloneProviderReady")):
        raise HTTPException(status_code=409, detail="voice profile provider is not ready")
    persona_scope = str(profile.get("personaScope") or "personal").strip()
    digital_human_id = str(profile.get("digitalHumanId") or user_id).strip()
    if persona_scope != "personal" or digital_human_id != user_id:
        _subject_eligibility_hard_deny(
            HighRiskCapability.CLONED_VOICE,
            SubjectEligibilityReason.FAMILY_SUBJECT,
        )
    public_profile = profile_public_projection(profile)
    eligibility = public_profile["eligibility"]
    if eligibility.get("allowed") is not True:
        reason_value = str(eligibility.get("reasonCode") or "")
        try:
            reason = SubjectEligibilityReason(reason_value)
        except ValueError:
            reason = SubjectEligibilityReason.SUBJECT_MISMATCH
        _subject_eligibility_hard_deny(HighRiskCapability.CLONED_VOICE, reason)
    consent = public_profile["consent"]
    if consent.get("state") != "active":
        raise HTTPException(status_code=409, detail="voice profile consent is not active")
    if allow_quality_preview:
        if lifecycle_state not in {
            VoiceProfileLifecycleState.PREVIEW_READY,
            VoiceProfileLifecycleState.ACCEPTED,
        }:
            raise HTTPException(status_code=409, detail="voice profile is not ready for quality preview")
        if "preview" not in public_profile["allowedOperations"]:
            raise HTTPException(status_code=409, detail="voice profile preview is not allowed")
    elif lifecycle_state is not VoiceProfileLifecycleState.ACCEPTED:
        raise HTTPException(status_code=409, detail="voice profile is not accepted")
    elif not is_voice_profile_synthesizable(profile):
        raise HTTPException(status_code=409, detail="voice profile synthesis is not allowed")
    provider_speaker_id = _voice_clone_provider_speaker_id(profile)
    if not provider_speaker_id:
        raise HTTPException(status_code=409, detail="voice profile provider binding is missing")
    return profile


def _voice_synthesis_fallback_detail(
    *,
    code: str,
    fallback_mode: str,
    retryable: bool,
) -> Dict[str, Any]:
    """Return a client-safe Echo fallback instruction without a voice binding.

    A client must clear any previous clone selection when the server cannot
    authorize the requested one.  In particular, this prevents an old role's
    audio from continuing after a profile/role switch fails.
    """

    return {
        "code": code,
        "message": "requested Echo voice is unavailable",
        "retryable": retryable,
        "fallback": {
            "mode": fallback_mode,
            "clearPreviousProfile": True,
            "forbidDifferentProfile": True,
            "audioOwner": "none",
        },
    }


def _voice_synthesis_profile_unavailable_error(error: HTTPException) -> HTTPException:
    """Normalize Echo profile failures to an explicit, non-audio fallback."""

    if error.status_code == 403:
        # Existing high-risk eligibility denials deliberately retain their
        # policy code and decision reason.  Replacing them would make a hard
        # deny look like a recoverable rendering fallback.
        return error
    code = "accepted_voice_profile_required"
    fallback_mode = "neutralOrText"
    return HTTPException(
        status_code=error.status_code,
        detail=_voice_synthesis_fallback_detail(
            code=code,
            fallback_mode=fallback_mode,
            retryable=False,
        ),
    )


def _resolve_tencent_audio_drive_binding(
    *,
    payload: Dict[str, Any],
    user_id: str,
    voice_profile_id: str,
    profile: Dict[str, Any],
    text: str,
) -> Dict[str, Any]:
    """Bind PCM audio-drive output to the authorized self role only.

    Family/member voice publication is intentionally not enabled by P1-S3.
    Echo PCM callers must explicitly name ``personalOwner``; preview keeps its
    separate, backward-compatible contract.  Any supplied mismatch must fail
    closed instead of retaining a prior role or substituting another provider
    voice.
    """

    profile_scope = str(profile.get("personaScope") or "personal").strip()
    profile_digital_human_id = str(profile.get("digitalHumanId") or user_id).strip() or user_id
    role_key = str(payload.get("roleKey") or "").strip()
    role_subject_id = str(payload.get("roleSubjectId") or user_id).strip()
    requested_scope = str(payload.get("personaScope") or profile_scope).strip()
    requested_digital_human_id = str(
        payload.get("digitalHumanId") or profile_digital_human_id
    ).strip()
    expected_profile_version = _required_nonnegative_payload_integer(
        payload,
        "expectedProfileVersion",
    )
    current_profile_version = int(profile.get("profileVersion") or 0)
    if expected_profile_version <= 0:
        raise HTTPException(
            status_code=400,
            detail="expectedProfileVersion must be a positive integer",
        )
    if expected_profile_version != current_profile_version:
        raise HTTPException(
            status_code=409,
            detail=_voice_synthesis_fallback_detail(
                code="voice_profile_version_mismatch",
                fallback_mode="neutralOrText",
                retryable=True,
            ),
        )

    if (
        role_key != "personalOwner"
        or role_subject_id != user_id
        or requested_scope != "personal"
        or requested_digital_human_id != user_id
        or profile_scope != "personal"
        or profile_digital_human_id != user_id
    ):
        raise HTTPException(
            status_code=409,
            detail=_voice_synthesis_fallback_detail(
                code="role_voice_binding_unavailable",
                fallback_mode="neutralOrText",
                retryable=False,
            ),
        )

    return {
        "schemaVersion": VOICE_SYNTHESIS_BINDING_SCHEMA_VERSION,
        "voiceProfileId": voice_profile_id,
        "profileVersion": int(profile.get("profileVersion") or 0),
        "ownerUserId": user_id,
        "roleSubjectId": user_id,
        "roleKey": "personalOwner",
        "personaScope": "personal",
        "digitalHumanId": user_id,
        "requestPurpose": VOICE_CLONE_ECHO_SYNTHESIS_PURPOSE,
        "outputMode": "tencentAudioDrive",
        "audioOwner": VOICE_SYNTHESIS_TENCENT_AUDIO_OWNER,
        "textHash": hashlib.sha256(text.encode("utf-8")).hexdigest(),
    }


def _voice_synthesis_provider_failure_error(
    *,
    code: str,
    request_id: str = "",
    log_id: str = "",
) -> HTTPException:
    detail = _voice_synthesis_fallback_detail(
        code=code,
        fallback_mode="textOnly",
        retryable=True,
    )
    provider_request_hash = _provider_reference_hash(request_id)
    provider_log_hash = _provider_reference_hash(log_id)
    if provider_request_hash:
        detail["providerRequestIdHash"] = provider_request_hash
    if provider_log_hash:
        detail["providerLogIdHash"] = provider_log_hash
    return HTTPException(status_code=502, detail=detail)


def _voice_sample_authorization_secret() -> str:
    # Keep challenge signing server-side.  Identity HMAC is preferred because
    # it is already an independent secret; the API token is only a legacy
    # fallback for deployed environments that have not configured it yet.
    secret = str(
        settings.identity_binding_hmac_key or settings.backend_api_token or ""
    ).strip()
    if not secret:
        raise HTTPException(
            status_code=503,
            detail="voice sample authorization is not configured",
        )
    return secret


def _voice_sample_http_error(error: Exception) -> HTTPException:
    code = str(getattr(error, "code", "voiceSampleRejected") or "voiceSampleRejected")
    status_code = 403 if code in {
        "invalidSampleAuthorizationReceipt",
        "sampleAuthorizationOwnerMismatch",
        "sampleAuthorizationReceiptExpired",
    } else 400
    return HTTPException(
        status_code=status_code,
        detail={
            "code": code,
            "message": "voice sample is not eligible for training",
            "retryable": code in {"sampleTooQuiet", "sampleNoiseTooHigh", "sampleClipped"},
        },
    )


def _assess_voice_profile_sample_submission(
    payload: Dict[str, Any],
    *,
    user_id: str,
    voice_profile_id: str,
    now: datetime,
) -> Tuple[VoiceSampleAssessment, VerifiedVoiceSampleAuthorization]:
    audio_base64 = str(payload.get("audioBase64") or "").strip()
    if not audio_base64:
        raise HTTPException(status_code=400, detail="audioBase64 is required")
    try:
        assessment = assess_voice_sample(
            audio_base64=audio_base64,
            audio_format=str(payload.get("audioFormat") or "").strip(),
            sample_version=str(payload.get("sampleVersion") or "").strip(),
            now=now,
        )
        authorization = verify_voice_sample_authorization_receipt(
            secret=_voice_sample_authorization_secret(),
            receipt_id=str(payload.get("sampleAuthorizationReceiptId") or "").strip(),
            user_id=user_id,
            voice_profile_id=voice_profile_id,
            now=now,
        )
    except (VoiceSampleAssessmentError, VoiceSampleAuthorizationError) as exc:
        raise _voice_sample_http_error(exc) from exc
    return assessment, authorization


def _sanitize_voice_profile_payload(
    payload: Dict[str, Any],
    *,
    actor_user_id: str,
    existing_profile_override: Optional[Dict[str, Any]] = None,
    retry_generation: Optional[int] = None,
) -> Dict[str, Any]:
    user_id = _required_text(payload, "userId", 96)
    privacy_metadata = payload.get("privacyMetadata") or {}
    if not isinstance(privacy_metadata, dict) or privacy_metadata.get("scope") not in {"generationAllowed", "familyCircle"}:
        raise HTTPException(status_code=403, detail="voice clone profile requires syncable authorization scope")

    if payload.get("authorizationConfirmed") is not True:
        raise HTTPException(status_code=403, detail="authorizationConfirmed is required")

    sample_status = str(payload.get("sampleStatus") or "notProvided").strip()
    if sample_status not in VOICE_CLONE_SAMPLE_STATUSES:
        raise HTTPException(status_code=400, detail=f"unsupported sampleStatus: {sample_status}")

    voice_profile_id = _safe_voice_profile_id(str(payload.get("voiceProfileId") or ""), user_id)
    persona_scope = str(payload.get("personaScope") or "personal").strip()
    if persona_scope not in {"personal", "family"}:
        raise HTTPException(status_code=400, detail="unsupported personaScope")
    digital_human_id = str(payload.get("digitalHumanId") or user_id).strip() or user_id
    if persona_scope != "personal" or digital_human_id != user_id:
        _subject_eligibility_hard_deny(
            HighRiskCapability.CLONED_VOICE,
            SubjectEligibilityReason.FAMILY_SUBJECT,
        )
    # Mobile eligibility claims can never authorize clone training. A complete
    # explicit denial still stops a draft before persistence or Provider work.
    _reject_explicit_client_voice_subject_hard_deny(payload)
    try:
        sample_count = int(payload.get("sampleCount") or 0)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="sampleCount must be an integer")
    sample_count = max(0, min(sample_count, 20))

    now_at = datetime.now(timezone.utc)
    now = now_at.isoformat()
    provider = VoiceCloneProviderFactory(settings).make()
    provider_mode = provider.provider_mode
    provider_result: Dict[str, Any] = {}
    audio_base64 = str(payload.get("audioBase64") or "").strip()
    sample_assessment: Optional[VoiceSampleAssessment] = None
    sample_authorization: Optional[VerifiedVoiceSampleAuthorization] = None
    training_consent: Optional[Dict[str, Any]] = None
    eligibility_resolution = None
    requested_purpose = str(payload.get("purpose") or "training").strip()
    if requested_purpose != "training":
        raise HTTPException(status_code=400, detail="voice profile creation purpose must be training")
    existing_profile = existing_profile_override or store.get_voice_profile(user_id, voice_profile_id) or {}
    creation_receipt: Optional[Dict[str, Any]] = None
    needs_creation_receipt = bool(
        audio_base64
        and retry_generation is None
        and not isinstance(existing_profile.get("creationReceipt"), Mapping)
    )
    creation_command_id = ""
    if audio_base64 and existing_profile:
        existing_state = canonical_lifecycle_state(existing_profile)
        if retry_generation is None and existing_state is not VoiceProfileLifecycleState.DRAFT:
            raise HTTPException(
                status_code=409,
                detail="existing voice profile samples require the retry endpoint",
            )
        if retry_generation is not None and int(
            existing_profile.get("retryReservationGeneration") or -1
        ) != retry_generation:
            raise HTTPException(
                status_code=409,
                detail="voice profile retry reservation is not current",
            )
    if audio_base64:
        sample_assessment, sample_authorization = _assess_voice_profile_sample_submission(
            payload,
            user_id=user_id,
            voice_profile_id=voice_profile_id,
            now=now_at,
        )
        if needs_creation_receipt:
            creation_command_id = _voice_profile_creation_command_id(
                payload,
                user_id=user_id,
                voice_profile_id=voice_profile_id,
            )
        # A caller-provided subjectEligibility, consentVersion, authorization
        # text, or QA override must never admit a provider training request.
        # The server resolves a current adult/liveness receipt only after the
        # signed owner/profile-bound sample statement has been verified.
        eligibility_resolution = _resolve_trusted_voice_profile_eligibility(
            actor_user_id=actor_user_id,
            profile_user_id=user_id,
        )
        training_consent = make_voice_profile_consent(
            purpose="training",
            version=VOICE_CLONE_TRAINING_CONSENT_VERSION,
            now=now_at,
        )
        # The provider, not a mobile client, determines a terminal status.
        sample_status = "pending"
    provider_speaker_id = _voice_clone_provider_speaker_id(existing_profile)
    provider_binding_mode = str(existing_profile.get("providerBindingMode") or "unassigned")
    provider_slot_state = str(existing_profile.get("providerSlotState") or "")
    if not existing_profile and voice_profile_id.startswith("S_"):
        provider_speaker_id = voice_profile_id
        provider_binding_mode = "legacyDirectProviderId"
    if provider.is_configured and audio_base64:
        if uses_voice_clone_speaker_pool(settings):
            provider_speaker_ids = configured_voice_clone_speaker_ids(settings)
            slot = store.allocate_voice_clone_slot(
                provider_speaker_ids,
                user_id=user_id,
                voice_profile_id=voice_profile_id,
                persona_scope=persona_scope,
                digital_human_id=digital_human_id,
            )
            if slot is None:
                raise HTTPException(
                    status_code=409,
                    detail="voice clone speaker slot capacity exhausted; provision or release a provider slot",
                )
            provider_speaker_id = str(slot.get("providerSpeakerId") or "").strip()
            provider_binding_mode = "exclusiveSlot"
            provider_slot_state = "training"
            _update_voice_clone_slot(voice_profile_id, "pending", increment_training_attempts=True)
        else:
            provider_speaker_id = voice_profile_id
            provider_binding_mode = "customSpeakerId"
        if needs_creation_receipt:
            try:
                creation_receipt = store.reserve_voice_profile_creation(
                    user_id,
                    command_id=creation_command_id,
                    voice_profile_id=voice_profile_id,
                )
            except (VoiceProfileCreationLimitReached, VoiceProfileCreationCommandConflict) as exc:
                raise _voice_profile_creation_http_error(exc) from exc
        try:
            provider_result = provider.submit_training(
                voice_profile_id=provider_speaker_id,
                audio_base64=audio_base64,
                audio_format=sample_assessment.audio_format if sample_assessment else "wav",
                language=int(payload.get("language") or 0),
            )
            sample_status = str(provider_result.get("sampleStatus") or sample_status)
            if sample_status not in VOICE_CLONE_SAMPLE_STATUSES:
                sample_status = "pending"
        except (ValueError, VoiceCloneProviderUnavailable) as exc:
            provider_result = {
                "providerStatus": "failed",
                "providerErrorCode": _voice_clone_provider_error_code(exc),
                "sampleStatus": "failed",
            }
            provider_request_id = str(getattr(exc, "provider_request_id", "") or "").strip()
            provider_log_id = str(getattr(exc, "provider_log_id", "") or "").strip()
            if provider_request_id:
                provider_result["providerRequestId"] = provider_request_id
            if provider_log_id:
                provider_result["providerLogId"] = provider_log_id
            sample_status = "failed"
        slot_update = _update_voice_clone_slot(voice_profile_id, sample_status)
        if slot_update is not None:
            provider_slot_state = str(slot_update.get("status") or provider_slot_state)
    elif needs_creation_receipt:
        try:
            creation_receipt = store.reserve_voice_profile_creation(
                user_id,
                command_id=creation_command_id,
                voice_profile_id=voice_profile_id,
            )
        except (VoiceProfileCreationLimitReached, VoiceProfileCreationCommandConflict) as exc:
            raise _voice_profile_creation_http_error(exc) from exc

    profile = dict(existing_profile)
    profile.update({
        "id": voice_profile_id,
        "voiceProfileId": voice_profile_id,
        "userId": user_id,
        "personaScope": persona_scope,
        "digitalHumanId": digital_human_id,
        "sampleStatus": sample_status,
        "sampleCount": sample_count,
        # Client confirmation is an explicit UI action, but authority comes
        # from the server-signed sample statement plus identity receipt below.
        "authorizationConfirmed": sample_authorization is not None,
        "authorizationVersion": VOICE_CLONE_TRAINING_CONSENT_VERSION if sample_authorization else "",
        "authorizationText": VOICE_CLONE_AUTHORIZATION_COPY,
        "authorizationConfirmedAt": now if sample_authorization else "",
        "authorizationCopy": VOICE_CLONE_AUTHORIZATION_COPY,
        "providerMode": provider_mode,
        "realCloneProviderReady": provider.is_configured,
        "providerStatus": str(provider_result.get("providerStatus") or ("notSubmitted" if provider.is_configured else "mockOnly")),
        "providerBindingMode": provider_binding_mode,
        "providerSlotManaged": provider_binding_mode == "exclusiveSlot",
        "providerSlotState": provider_slot_state,
        "defaultReleaseVisible": False,
        "contractVersion": VOICE_CLONE_CONTRACT_VERSION,
        "disableContract": VOICE_CLONE_DISABLE_CONTRACT,
        "deleteContract": VOICE_CLONE_DELETE_CONTRACT,
        "updatedAt": now,
        "privacyMetadata": {
            "scope": privacy_metadata.get("scope"),
        },
    })
    if audio_base64:
        for stale_receipt_field in (
            "qualityPreviewReceiptHash",
            "qualityPreviewIssuedAt",
            "qualityPreviewExpiresAt",
            "qualityPreviewReceiptVersion",
            "qualityPreviewReceiptConsumedAt",
            "qualityAcceptanceReceiptHash",
            "qualityAcceptanceReceiptIssuedAt",
            "qualityAcceptedAt",
            "qualityAcceptedBy",
        ):
            profile.pop(stale_receipt_field, None)
        profile["sampleAssessment"] = sample_assessment.persistence_payload()
        profile["sampleAuthorizationStatementId"] = sample_authorization.statement_id
        profile["sampleAuthorizationReceiptHash"] = sample_authorization.receipt_hash
        profile["sampleAuthorizationChallengeId"] = sample_authorization.challenge_id
        profile["sampleAuthorizationReceiptExpiresAt"] = sample_authorization.expires_at
        profile["sampleAuthorizationConfirmedAt"] = now
        profile["trainingConsentReceipt"] = make_voice_profile_training_consent_receipt(
            policy_version=VOICE_CLONE_TRAINING_CONSENT_VERSION,
            statement_id=sample_authorization.statement_id,
            receipt_hash=sample_authorization.receipt_hash,
            issued_at=now_at,
            expires_at=datetime.fromisoformat(
                str(training_consent["expiresAt"]).replace("Z", "+00:00")
            ),
        )
        if eligibility_resolution and eligibility_resolution.receipt_summary:
            profile["eligibilityReceipt"] = dict(eligibility_resolution.receipt_summary)
        profile["retryGeneration"] = int(
            retry_generation
            if retry_generation is not None
            else existing_profile.get("retryGeneration") or 0
        )
        profile.pop("retryReservationGeneration", None)
        profile.pop("retryReservedAt", None)
    if creation_receipt is not None:
        profile["creationReceipt"] = {
            key: creation_receipt[key]
            for key in (
                "receiptSchemaVersion",
                "receiptId",
                "creationOrdinal",
                "acceptedAt",
                "authorizationScope",
            )
        }
    if provider_speaker_id:
        profile["providerSpeakerId"] = provider_speaker_id
    provider_request_id = str(provider_result.get("providerRequestId") or "").strip()
    provider_log_id = str(provider_result.get("providerLogId") or "").strip()
    provider_error_code = str(provider_result.get("providerErrorCode") or "").strip()
    if provider_request_id:
        profile["providerRequestId"] = provider_request_id
    if provider_log_id:
        profile["providerLogId"] = provider_log_id[:160]
    if provider_error_code:
        profile["providerErrorCode"] = provider_error_code[:128]
    if existing_profile.get("createdAt"):
        profile["createdAt"] = str(existing_profile["createdAt"])
    elif "createdAt" in payload:
        profile["createdAt"] = str(payload.get("createdAt") or now)
    else:
        profile["createdAt"] = now
    if audio_base64:
        if provider.is_configured:
            lifecycle_state = provider_observed_lifecycle_state({}, sample_status)
        elif sample_status == "failed":
            lifecycle_state = VoiceProfileLifecycleState.FAILED
        else:
            lifecycle_state = VoiceProfileLifecycleState.UPLOAD_PENDING
    else:
        lifecycle_state = canonical_lifecycle_state(profile)
    consent = (
        training_consent
        if training_consent is not None
        else existing_profile.get("consent")
    )
    profile = apply_voice_profile_lifecycle(
        profile,
        state=lifecycle_state,
        consent=consent,
        eligibility_decision=(
            eligibility_resolution.decision if eligibility_resolution is not None else None
        ),
        eligibility_provenance=(
            eligibility_resolution.provenance if eligibility_resolution is not None else None
        ),
        now=now_at,
    )
    return _sanitize_voice_profile_provider_metadata(profile)


def _sanitize_family_member_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    user_id = _required_text(payload, "userId", 96)
    safe_payload = dict(payload)
    persona_scope = str(safe_payload.get("personaScope") or "family").strip()
    if persona_scope != "family":
        raise HTTPException(status_code=400, detail="family member personaScope must be family")

    digital_human_id = str(safe_payload.get("digitalHumanId") or "family_default").strip()
    if not digital_human_id:
        digital_human_id = "family_default"
    digital_human_mode = str(safe_payload.get("digitalHumanMode") or "sunlight").strip()
    if digital_human_mode not in DIGITAL_HUMAN_MODE_LABELS:
        raise HTTPException(status_code=400, detail=f"unsupported digitalHumanMode: {digital_human_mode}")

    safe_payload["userId"] = user_id
    safe_payload["personaScope"] = "family"
    safe_payload["digitalHumanId"] = digital_human_id
    safe_payload["digitalHumanMode"] = digital_human_mode
    safe_payload["digitalHumanModeLabel"] = DIGITAL_HUMAN_MODE_LABELS[digital_human_mode]
    safe_payload["backendContractMode"] = FAMILY_PERSONA_CONTRACT_MODE
    safe_payload["familyPersonaContractVersion"] = FAMILY_PERSONA_CONTRACT_VERSION
    safe_payload["defaultReleaseVisible"] = False
    return safe_payload


def _voice_profile_lifecycle_update(profile: Dict[str, Any], sample_status: str) -> Dict[str, Any]:
    updated = _sanitize_voice_profile_provider_metadata(profile)
    now_at = datetime.now(timezone.utc)
    now = now_at.isoformat()
    if sample_status == "disabled":
        lifecycle_state = VoiceProfileLifecycleState.PAUSED
    elif sample_status == "deleted":
        lifecycle_state = VoiceProfileLifecycleState.DELETED
    else:
        lifecycle_state = provider_observed_lifecycle_state(updated, sample_status)
    updated = apply_voice_profile_lifecycle(
        updated,
        state=lifecycle_state,
        now=now_at,
    )
    updated["updatedAt"] = now
    if sample_status == "disabled":
        updated["disabledAt"] = now
    if sample_status == "deleted":
        updated["deletedAt"] = now
        updated["deletionState"] = "deleted"
        updated["sampleCount"] = 0
    return updated


def _request_voice_profile_deletion(profile: Mapping[str, Any]) -> Dict[str, Any]:
    """Revoke local use and persist a pending Provider deletion observation."""

    current_state = canonical_lifecycle_state(profile)
    current_receipt = _voice_profile_provider_delete_effect_receipt(profile)
    if (
        current_state is VoiceProfileLifecycleState.DELETED
        and current_receipt["state"] == "completed"
        and current_receipt["providerReceiptPresent"] is True
    ):
        return dict(profile)
    if current_state is VoiceProfileLifecycleState.DELETING and isinstance(
        profile.get("providerEffectReceipt"), Mapping
    ):
        return dict(profile)

    now_at = datetime.now(timezone.utc)
    updated = apply_voice_profile_lifecycle(
        _sanitize_voice_profile_provider_metadata(dict(profile)),
        state=VoiceProfileLifecycleState.DELETING,
        now=now_at,
    )
    updated["deletionState"] = "pending"
    updated["deletionRequestedAt"] = str(profile.get("deletionRequestedAt") or now_at.isoformat())
    updated["providerEffectReceipt"] = {
        "schemaVersion": VOICE_PROFILE_PROVIDER_DELETE_RECEIPT_SCHEMA_VERSION,
        "state": "pending",
        "providerReceiptPresent": False,
        "reasonCode": "providerVoiceDeletionReceiptPending",
        "recordedAt": now_at.isoformat(),
    }
    updated["updatedAt"] = now_at.isoformat()
    updated.pop("deletedAt", None)
    return updated


def _voice_profile_deletion_authority_epoch(user_id: str) -> int:
    account = _store_get_user(user_id)
    try:
        epoch = int((account or {}).get("authEpoch") or 0)
    except (TypeError, ValueError):
        epoch = 0
    return max(0, epoch)


def _voice_profile_refresh_update(profile: Dict[str, Any]) -> Dict[str, Any]:
    if canonical_lifecycle_state(profile) in {
        VoiceProfileLifecycleState.PAUSED,
        VoiceProfileLifecycleState.DELETING,
        VoiceProfileLifecycleState.DELETED,
    }:
        return _sanitize_voice_profile_provider_metadata(profile)
    provider = VoiceCloneProviderFactory(settings).make()
    if not provider.is_configured:
        raise HTTPException(status_code=503, detail="voice clone provider is not configured")
    voice_profile_id = str(profile.get("voiceProfileId") or "").strip()
    provider_speaker_id = _voice_clone_provider_speaker_id(profile)
    if not provider_speaker_id:
        raise HTTPException(status_code=409, detail="voice profile provider binding is missing")
    try:
        provider_result = provider.query_status(voice_profile_id=provider_speaker_id)
    except (ValueError, VoiceCloneProviderUnavailable) as exc:
        provider_result = {
            "providerStatus": "failed",
            "providerErrorCode": _voice_clone_provider_error_code(exc),
            "sampleStatus": "failed",
        }
        provider_request_id = str(getattr(exc, "provider_request_id", "") or "").strip()
        provider_log_id = str(getattr(exc, "provider_log_id", "") or "").strip()
        if provider_request_id:
            provider_result["providerRequestId"] = provider_request_id
        if provider_log_id:
            provider_result["providerLogId"] = provider_log_id
    sample_status = str(provider_result.get("sampleStatus") or profile.get("sampleStatus") or "pending")
    if sample_status not in VOICE_CLONE_SAMPLE_STATUSES:
        sample_status = "pending"
    updated = _sanitize_voice_profile_provider_metadata(profile)
    updated["providerMode"] = provider.provider_mode
    updated["realCloneProviderReady"] = provider.is_configured
    updated["providerStatus"] = str(provider_result.get("providerStatus") or updated.get("providerStatus") or "unknown")
    provider_request_id = str(provider_result.get("providerRequestId") or "").strip()
    provider_log_id = str(provider_result.get("providerLogId") or "").strip()
    provider_error_code = str(provider_result.get("providerErrorCode") or "").strip()
    if provider_request_id:
        updated["providerRequestId"] = provider_request_id
    if provider_log_id:
        updated["providerLogId"] = provider_log_id[:160]
    if provider_error_code:
        updated["providerErrorCode"] = provider_error_code[:128]
    now_at = datetime.now(timezone.utc)
    updated = apply_voice_profile_lifecycle(
        updated,
        state=provider_observed_lifecycle_state(updated, sample_status),
        now=now_at,
    )
    updated["updatedAt"] = now_at.isoformat()
    slot_update = _update_voice_clone_slot(voice_profile_id, sample_status)
    if slot_update is not None:
        updated["providerSlotState"] = str(slot_update.get("status") or "")
    return updated


def _voice_profile_quality_acceptance_update(
    profile: Dict[str, Any],
    user_id: str,
    preview_receipt_id: str,
) -> Dict[str, Any]:
    now_at = datetime.now(timezone.utc)
    public_profile = profile_public_projection(profile, now=now_at)
    if (
        canonical_lifecycle_state(profile) is not VoiceProfileLifecycleState.PREVIEW_READY
        or not bool(profile.get("realCloneProviderReady"))
        or public_profile["eligibility"].get("allowed") is not True
    ):
        raise HTTPException(status_code=409, detail="voice profile is not ready for quality acceptance")
    if public_profile["consent"].get("state") != "active":
        raise HTTPException(status_code=409, detail="voice profile consent is not active")
    if public_profile["consent"].get("purpose") != "training":
        raise HTTPException(status_code=409, detail="voice profile quality has already been accepted")

    expected_receipt_hash = str(profile.get("qualityPreviewReceiptHash") or "").strip()
    if not preview_receipt_id or not expected_receipt_hash:
        raise HTTPException(status_code=409, detail="voice profile quality preview receipt is required")
    actual_receipt_hash = _voice_clone_quality_preview_receipt_hash(preview_receipt_id)
    if not secrets.compare_digest(expected_receipt_hash, actual_receipt_hash):
        raise HTTPException(status_code=409, detail="voice profile quality preview receipt is invalid")
    try:
        receipt_retry_generation = int(profile.get("qualityPreviewRetryGeneration") or 0)
        current_retry_generation = int(profile.get("retryGeneration") or 0)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=409, detail="voice profile quality preview receipt is invalid") from exc
    if receipt_retry_generation != current_retry_generation:
        raise HTTPException(status_code=409, detail="voice profile quality preview receipt is stale")

    expires_at_value = str(profile.get("qualityPreviewExpiresAt") or "").strip()
    try:
        expires_at = datetime.fromisoformat(expires_at_value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise HTTPException(status_code=409, detail="voice profile quality preview receipt is invalid") from exc
    if expires_at.tzinfo is None or expires_at <= now_at:
        raise HTTPException(status_code=409, detail="voice profile quality preview receipt has expired")

    consent_expires_at = str(public_profile["consent"].get("expiresAt") or "").strip()
    try:
        consent_expiry = datetime.fromisoformat(consent_expires_at.replace("Z", "+00:00"))
    except ValueError as exc:
        raise HTTPException(status_code=409, detail="voice profile consent is not active") from exc
    if consent_expiry.tzinfo is None or consent_expiry <= now_at:
        raise HTTPException(status_code=409, detail="voice profile consent is not active")

    now = now_at.isoformat()
    updated = dict(profile)
    updated.pop("qualityPreviewReceiptHash", None)
    updated.pop("qualityPreviewIssuedAt", None)
    updated.pop("qualityPreviewExpiresAt", None)
    updated.pop("qualityPreviewReceiptVersion", None)
    updated.pop("qualityPreviewRetryGeneration", None)
    updated = apply_voice_profile_lifecycle(
        updated,
        state=VoiceProfileLifecycleState.ACCEPTED,
        consent=make_voice_profile_consent(
            purpose="private_synthesis",
            version=str(public_profile["consent"].get("version") or ""),
            now=now_at,
            expires_at=consent_expiry,
        ),
        now=now_at,
    )
    updated["qualityAcceptedAt"] = now
    updated["qualityAcceptedBy"] = user_id
    updated["qualityAcceptanceReceiptHash"] = actual_receipt_hash
    updated["qualityAcceptanceReceiptIssuedAt"] = now
    updated["qualityPreviewReceiptConsumedAt"] = now
    updated["updatedAt"] = now
    return updated


def _voice_profile_integer(profile: Mapping[str, Any], field: str) -> int:
    try:
        return max(0, int(profile.get(field) or 0))
    except (TypeError, ValueError):
        return 0


def _required_nonnegative_payload_integer(payload: Mapping[str, Any], field: str) -> int:
    value = payload.get(field)
    if isinstance(value, bool):
        raise HTTPException(status_code=400, detail=f"{field} must be a non-negative integer")
    try:
        result = int(value)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"{field} must be a non-negative integer") from exc
    if result < 0:
        raise HTTPException(status_code=400, detail=f"{field} must be a non-negative integer")
    return result


def _reserve_voice_profile_retry(
    profile: Mapping[str, Any],
    *,
    retry_generation: int,
    now: datetime,
) -> Dict[str, Any]:
    if canonical_lifecycle_state(profile) is not VoiceProfileLifecycleState.FAILED:
        raise HTTPException(status_code=409, detail="voice profile is not in a retryable failed state")
    current_generation = _voice_profile_integer(profile, "retryGeneration")
    if retry_generation != current_generation + 1:
        raise HTTPException(status_code=409, detail="voice profile retry generation is not current")
    reserved = dict(profile)
    for stale_receipt_field in (
        "qualityPreviewReceiptHash",
        "qualityPreviewIssuedAt",
        "qualityPreviewExpiresAt",
        "qualityPreviewReceiptVersion",
        "qualityPreviewRetryGeneration",
        "qualityPreviewReceiptConsumedAt",
        "qualityAcceptanceReceiptHash",
        "qualityAcceptanceReceiptIssuedAt",
        "qualityAcceptedAt",
        "qualityAcceptedBy",
    ):
        reserved.pop(stale_receipt_field, None)
    reserved["retryGeneration"] = retry_generation
    reserved["retryReservationGeneration"] = retry_generation
    reserved["retryReservedAt"] = now.isoformat()
    reserved["providerStatus"] = "retryReserved"
    reserved.pop("providerErrorCode", None)
    reserved = apply_voice_profile_lifecycle(
        reserved,
        state=VoiceProfileLifecycleState.UPLOAD_PENDING,
        now=now,
    )
    reserved["updatedAt"] = now.isoformat()
    return reserved


def _retry_payload_from_profile(
    payload: Mapping[str, Any],
    *,
    user_id: str,
    voice_profile_id: str,
    profile: Mapping[str, Any],
) -> Dict[str, Any]:
    consent = profile.get("consent") if isinstance(profile.get("consent"), Mapping) else {}
    consent_version = str(consent.get("version") or profile.get("authorizationVersion") or "").strip()
    if not consent_version:
        raise HTTPException(status_code=409, detail="voice profile consent is unavailable for retry")
    privacy_metadata = profile.get("privacyMetadata") if isinstance(profile.get("privacyMetadata"), Mapping) else {}
    scope = str(privacy_metadata.get("scope") or "").strip()
    if scope not in {"generationAllowed", "familyCircle"}:
        raise HTTPException(status_code=409, detail="voice profile authorization scope is unavailable for retry")
    retry_payload = dict(payload)
    retry_payload.update(
        {
            "userId": user_id,
            "voiceProfileId": voice_profile_id,
            "personaScope": str(profile.get("personaScope") or "personal"),
            "digitalHumanId": str(profile.get("digitalHumanId") or user_id),
            "privacyMetadata": {"scope": scope},
            "authorizationConfirmed": True,
            "purpose": "training",
            "consentVersion": consent_version,
            "sampleCount": _voice_profile_integer(profile, "sampleCount"),
            "sampleStatus": "pending",
        }
    )
    retry_payload.pop("subjectEligibility", None)
    return retry_payload


def _mark_voice_profile_retry_submission_failed(
    profile: Mapping[str, Any],
    *,
    expected_profile_version: int,
) -> None:
    failed = _voice_profile_lifecycle_update(dict(profile), "failed")
    failed["providerStatus"] = "retrySubmissionFailed"
    saver = getattr(store, "save_voice_profile_if_version", None)
    if callable(saver):
        saver(
            str(failed.get("userId") or ""),
            failed,
            expected_profile_version=expected_profile_version,
        )


@app.post("/profile")
def save_profile(request: Request, payload: Dict[str, Any]) -> Dict[str, Any]:
    _, owned_payload = _principal_owned_payload(request, payload)
    if owned_payload.get("operation") == "updateAvatar":
        if set(owned_payload) - {"userId", "operation", "avatarJPEGBase64"}:
            raise HTTPException(status_code=400, detail="avatarFieldsInvalid")
        try:
            avatar = normalize_avatar(owned_payload.get("avatarJPEGBase64"))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        saved = store.save_profile_avatar(owned_payload["userId"], avatar)
    else:
        if any(key in owned_payload for key in ("operation", "avatar", "avatarJPEGBase64")):
            raise HTTPException(status_code=400, detail="profileOperationInvalid")
        profile = _sanitize_profile_payload(owned_payload)
        saved = store.save_profile(profile["userId"], profile)
    return {"status": "saved", "profile": saved}


@app.get("/profile/{user_id}")
def get_profile(request: Request, user_id: str) -> Dict[str, Any]:
    user_id = _principal_path_owner(request, user_id)
    profile = store.get_profile(user_id)
    if profile is None:
        raise HTTPException(status_code=404, detail="profile not found")
    return {"userId": user_id, "profile": profile}


def _live_recovery_enabled() -> bool:
    return (
        settings.owner_truth_live_recovery_enabled
        and settings.owner_truth_live_long_memory_pipeline_enabled
        and callable(getattr(store, "owner_truth_live_recovery_repository", None))
        and callable(getattr(store, "owner_truth_live_long_memory_repository", None))
    )


@app.get("/config/runtime")
def runtime_config() -> Dict[str, Any]:
    inventory = _refresh_runtime_capability_controls()
    ready = _async_effect_schema_ready()
    config = RuntimeConfigService(
        settings,
        provider_inventory=inventory,
        capability_control_registry=RUNTIME_CAPABILITY_CONTROL_REGISTRY,
        async_effect_schema_ready=ready,
    ).public_config()
    config["liveRecoveryProtocols"] = [LIVE_RECOVERY_PROTOCOL] if ready and _live_recovery_enabled() else []
    return config


def _build_authorized_echo_context(
    request: Request,
    *,
    owner_subject_id: str,
    payload: Dict[str, Any],
    authority_context: Optional[OwnerTruthCommandContext] = None,
    retrieval_query: Optional[str] = None,
) -> Tuple[
    Dict[str, Any],
    Optional[OwnerTruthCommandContext],
    Optional[Dict[str, Any]],
]:
    persona_scope = str(payload.get("personaScope") or "personal").strip().lower()
    digital_human_id = str(payload.get("digitalHumanId") or owner_subject_id).strip()
    viewer_family_member_id = str(payload.get("viewerFamilyMemberID") or "").strip()
    is_cross_identity = (
        persona_scope == "family"
        or digital_human_id != owner_subject_id
        or bool(viewer_family_member_id)
    )
    if (persona_scope == "family" and viewer_family_member_id
            and digital_human_id != owner_subject_id):
        try:
            binding = authorize_family_echo(store, viewer=owner_subject_id,
                owner=digital_human_id, member=viewer_family_member_id)
        except ValueError:
            # Preserve the existing private-context denial for ungranted callers.
            binding = None
        if binding:
            read_context = OwnerTruthCommandContext(vault_id=digital_human_id,
                owner_subject_id=digital_human_id, actor_subject_id=digital_human_id)
            read_payload = {"userId": digital_human_id, "personaScope": "personal",
                "digitalHumanId": digital_human_id, "intent": payload.get("intent", "echo_chat"),
                "query": payload.get("query", "")}
            try:
                formal_packet = OwnerTruthContextAuthorityService(store, settings=settings, enabled=True,
                    hybrid_ranker=_owner_truth_memory_search_hybrid_ranker()).build_packet(
                        context=read_context, payload=read_payload)
            except OwnerTruthMemoryProjectionError as exc:
                raise _owner_truth_memory_projection_http_error(exc) from exc
            except ValueError as exc:
                raise HTTPException(status_code=400, detail="familyFormalMemoryUnavailable") from exc
            packet = {key: formal_packet[key] for key in ("traceId", "contextVersion", "generationContext",
                "contextAuthority", "safetyPolicy", "aiDisclosure") if key in formal_packet}
            packet["persona"] = {"personaScope": "family", "digitalHumanId": digital_human_id}
            packet["familyAuthorization"] = binding
            if not binding_is_current(store, binding):
                raise HTTPException(status_code=403, detail="echoFamilyQueryNotAuthorized")
            # No target-owner citation command or conversation write is authorized.
            return packet, None, None
    if is_cross_identity:
        routing_principal = viewer_family_member_id or owner_subject_id
        routing_target = (
            digital_human_id
            if persona_scope == "family" and digital_human_id
            else owner_subject_id
        )
        decision = FamilyVisitorV4RoutingPolicy.evaluate(
            principal_subject_id=routing_principal,
            target_owner_subject_id=routing_target,
            persona_scope=persona_scope,
            relationship_accepted=bool(viewer_family_member_id),
            visitor_session_owner_subject_id=None,
            visitor_session_active=False,
        )
        raise HTTPException(status_code=409, detail=decision.denial_payload())
    if authority_context is None:
        authority_context = _owner_truth_context_authority_context(
            request,
            owner_subject_id=owner_subject_id,
            payload=payload,
        )
    try:
        if authority_context is None:
            packet = ContextPacketBuilder(store, settings).build(payload)
            materialization = None
        else:
            packet, materialization = OwnerTruthContextAuthorityService(
                store,
                settings=settings,
                enabled=True,
                hybrid_ranker=_owner_truth_memory_search_hybrid_ranker(),
            ).build_packet_with_materialization(
                context=authority_context,
                payload=payload,
                retrieval_query=retrieval_query,
            )
    except OwnerTruthMemoryProjectionError as exc:
        raise _owner_truth_memory_projection_http_error(exc) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return packet, authority_context, materialization


def _build_authorized_echo_context_packet(
    request: Request,
    *,
    owner_subject_id: str,
    payload: Dict[str, Any],
) -> Dict[str, Any]:
    packet, _authority_context, _materialization = _build_authorized_echo_context(
        request,
        owner_subject_id=owner_subject_id,
        payload=payload,
    )
    return packet


_REALTIME_LIVE_SYSTEM_ROLE = """
你是寻梦环游的 AI 回响，不是真人本人。公共常识可以正常回答。私人历史事实使用 formalMemorySnapshot 中的已确认正式记忆；用户本轮明确提供的信息可用于当前回应，不视为已确认记忆。
回答可以自然、温柔、口语化，但不得新增、替换、推断或美化私人事实；私人事实没有依据时明确说不知道。
当前身份为家人时，可以用第一人称转述目标人物的已确认记忆，但仍必须说明自己是 AI，不是真人本人。
对话保持连续，允许用户打断；助手的推测和回应不能写入正式记忆。
""".strip()
_REALTIME_LIVE_SPEAKING_STYLE = (
    "温柔、耐心、自然口语化，先回应再继续交流；每次只处理一个重点，"
    "不照搬记忆原文，不为了推动对话而机械追问。"
)


def _realtime_voice_failure_stage(code: str) -> str:
    if code in {"formalMemorySnapshotUnavailable", "formalMemorySnapshotTooLarge"}:
        return "snapshot"
    if code == "realtimeVoiceFormalMemoryBindingInvalid":
        return "binding"
    if code == "realtimeVoiceConcurrentSessionLimit":
        return "ticketStore"
    if code == "realtimeVoiceSubjectUnavailable":
        return "targetAuthorization"
    if code in {"realtimeVoiceUpstreamURLInvalid", "realtimeVoicePublicURLInvalid"}:
        return "capability"
    return "unknown"


def _build_authorized_realtime_live_session(
    request: Request,
    *,
    requester_subject_id: str,
    payload: Mapping[str, Any],
) -> dict[str, Any]:
    """Resolve the server-owned target and bind Live to one formal snapshot."""

    purpose = str(payload.get("purpose") or "echoLive").strip()
    if purpose != "echoLive":
        raise HTTPException(
            status_code=400,
            detail={"code": "echoLivePurposeInvalid"},
        )
    persona_scope = str(payload.get("personaScope") or "personal").strip().lower()
    target_persona_id = str(
        payload.get("targetPersonaId")
        or payload.get("digitalHumanId")
        or requester_subject_id
    ).strip()
    viewer_family_member_id = str(
        payload.get("viewerFamilyMemberID") or ""
    ).strip()
    if not target_persona_id:
        raise HTTPException(
            status_code=400,
            detail={"code": "echoLiveTargetRequired"},
        )

    if persona_scope in {"personal", "self"}:
        if target_persona_id != requester_subject_id or viewer_family_member_id:
            raise HTTPException(
                status_code=403,
                detail={"code": "echoLiveTargetMismatch"},
            )
        target_owner_subject_id = requester_subject_id
    elif persona_scope == "family":
        if not viewer_family_member_id or target_persona_id == requester_subject_id:
            raise HTTPException(
                status_code=403,
                detail={"code": "echoFamilyQueryNotAuthorized"},
            )
        decision = _delegated_access_service().authorize(
            owner_subject_id=target_persona_id,
            grantee_subject_id=requester_subject_id,
            family_member_id=viewer_family_member_id,
            purpose=AccessGrantPurpose.FAMILY_PERSONA,
            operation=GrantOperation.READ,
            resource_type=ResourceScopeType.FAMILY_MEMBER,
            resource_id=viewer_family_member_id,
        )
        if not decision.allowed:
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "echoFamilyQueryNotAuthorized",
                    "reason": decision.reason,
                },
            )
        # The read service remains owner-bound. The target owner is selected
        # only after the delegated grant is verified above.
        target_owner_subject_id = target_persona_id
    else:
        raise HTTPException(
            status_code=400,
            detail={"code": "echoLivePersonaScopeInvalid"},
        )

    family_binding = None
    if persona_scope == "family":
        try:
            family_binding = authorize_family_echo(store, viewer=requester_subject_id,
                owner=target_owner_subject_id, member=viewer_family_member_id)
        except ValueError as exc:
            raise HTTPException(status_code=403, detail="echoFamilyQueryNotAuthorized") from exc

    context = OwnerTruthCommandContext(
        vault_id=target_owner_subject_id,
        owner_subject_id=target_owner_subject_id,
        actor_subject_id=target_owner_subject_id,
    )
    try:
        snapshot = FormalMemoryConversationSnapshotService(
            store,
            max_chars=settings.realtime_voice_snapshot_max_chars,
        ).build(
            context=context,
            persona_scope="family" if persona_scope == "family" else "personal",
        )
        snapshot = bind_provider_role_text(
            snapshot,
            system_role=_REALTIME_LIVE_SYSTEM_ROLE + (LIVE_SEARCH_RULE if live_search_configured(settings) else ""),
            speaking_style=_REALTIME_LIVE_SPEAKING_STYLE,
            max_chars=settings.realtime_voice_snapshot_max_chars,
            max_bytes=settings.realtime_voice_system_role_max_bytes,
            clock_context=clock_context(request.headers.get(TIME_ZONE_HEADER, "UTC"), live=True),
        )
    except FormalMemoryConversationSnapshotError as exc:
        status_code = 503 if exc.code in {
            "formalMemorySnapshotUnavailable",
            "formalMemorySnapshotTooLarge",
        } else 409
        logger.warning(
            "realtimeVoiceRuntimeConfigRejected stage=%s businessCode=%s "
            "httpStatus=%s retryable=%s",
            _realtime_voice_failure_stage(exc.code),
            exc.code,
            status_code,
            status_code == 503,
        )
        raise HTTPException(
            status_code=status_code,
            detail={"code": exc.code, "retryable": status_code == 503},
        ) from exc
    except OwnerTruthMemoryProjectionError as exc:
        raise _owner_truth_memory_projection_http_error(exc) from exc

    snapshot_json = json.dumps(
        snapshot,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    logger.info(
        "liveSnapshotIssued contractVersion=%s factCount=%s snapshotChars=%s "
        "snapshotBytes=%s checkpointHash=%s contextHash=%s "
        "providerRoleBytes=%s providerRoleMaxBytes=%s eligibleFacts=%s omittedFacts=%s",
        7,
        len(snapshot.get("coreFacts") or []),
        len(snapshot_json),
        len(snapshot_json.encode("utf-8")),
        "sha256:" + hashlib.sha256(
            str(snapshot.get("projectionCheckpoint") or "").encode("utf-8")
        ).hexdigest()[:16],
        "sha256:" + hashlib.sha256(
            str(snapshot.get("contextHash") or "").encode("utf-8")
        ).hexdigest()[:16],
        snapshot["providerRoleByteCount"],
        snapshot["providerRoleBudget"]["maxBytes"],
        snapshot["coverage"]["eligibleFactCount"],
        snapshot["coverage"]["omittedFactCount"],
    )

    client_session_id = str(payload.get("clientSessionId") or "").strip()
    if len(client_session_id) > 128:
        raise HTTPException(
            status_code=400,
            detail={"code": "echoLiveClientSessionInvalid"},
        )
    product_session_id = client_session_id or ("echo_live_" + secrets.token_hex(16))
    return {
        "productSessionId": product_session_id,
        "clientSessionId": client_session_id or None,
        "targetPersonaId": target_persona_id,
        "targetOwnerSubjectId": target_owner_subject_id,
        "personaScope": "family" if persona_scope == "family" else "personal",
        "snapshot": snapshot,
        "sessionContext": {
            **({"familyAuthorization": family_binding} if family_binding else {}),
            "contextUpdateVersion": (1 if persona_scope in {"personal", "self"}
                and payload.get("supportsLiveContextUpdateV1") is True else 0),
            "systemRole": _REALTIME_LIVE_SYSTEM_ROLE,
            "speakingStyle": _REALTIME_LIVE_SPEAKING_STYLE,
            "providerRoleText": snapshot["providerRoleText"],
            "providerContextHash": snapshot["providerContextHash"],
            "formalMemorySnapshot": snapshot,
        },
    }


@app.post("/context/build")
def build_context(request: Request, payload: Dict[str, Any]) -> Dict[str, Any]:
    owner_subject_id, payload = _principal_owned_payload(request, payload)
    packet = _build_authorized_echo_context_packet(
        request,
        owner_subject_id=owner_subject_id,
        payload=payload,
    )
    return {"status": "built", "contextPacket": packet}


def _declines_entire_question(answer: str) -> bool:
    """Some providers put an outright refusal in the answer string.

    Accept only a stand-alone denial of records plus inability to answer.
    A second statement may explicitly rule out an unrelated event, but
    a positive clause before or after the denial must not be erased.
    """
    first, _, tail = answer.partition("。")
    if not re.fullmatch(
        r"(?:(?:关于[^，,。！？；;]{1,64}|[^，,。！？；;]{1,64}这件事)[，,])?"
        r"(?:我(?:这边|这里)?)?没有(?:相关|对应|可核对)的?(?:记录|记忆)[，,]"
        r"(?:没法|无法|不能)(?:确认|核实|确定)[^，,。！？；;]{0,64}",
        first,
    ):
        return False
    comparison = tail.strip().removesuffix("。")
    if not comparison:
        return True
    exclusion = re.fullmatch(
        r"[^。！？；;]+[，,](?:和|与|跟)([^，,。！？；;]{2,32}?)(?:不是一回事|无关)",
        comparison,
    )
    # A separate answer to another part of the question can itself end in
    # a comparison. Only suppress a comparison about the declined subject.
    subject = re.split(r"[，,]", first, maxsplit=1)[0]
    return bool(
        exclusion
        and exclusion[1] in subject
        and not re.search(r"但|不过|另外|至于|而是", comparison)
    )


def _legacy_gap_phrase(text: str) -> bool:
    return (
        "没有在记忆库里面寻找到" in text
        or "未在记忆库中找到" in text
        or ("还没有从" in text and "已确认的记忆中找到这个答案" in text)
    )


def _has_answer_before_legacy_gap(text: str, query: str, context: str) -> bool:
    """Guard against erasing a partial reply, not a test of semantic truth."""
    first, end, rest = text.partition("。")
    if not end or not _legacy_gap_phrase(rest) or _legacy_gap_phrase(first):
        return False
    if any(c in first for c in "?？"):
        return False
    # Ignore headers, provenance and words merely copied from the question.
    evidence = "\n".join(
        line for line in context.splitlines()
        if not line.startswith(("[", "referenceContext="))
    )
    location = _short_location_supported(first, query, evidence)
    if location is not None:
        return location
    return any(
        phrase not in query and phrase in evidence
        for phrase in re.findall(r"(?=([\u3400-\u9fff]{4}))", first)
    )


def _echo_turn_response(result):
    return JSONResponse(content=result, status_code=202 if result["status"] == "processing" else 200,
                        headers={"Cache-Control": "no-store"})


@app.post("/echo/answers/status")
def echo_answer_status(request: Request, payload: Dict[str, Any]) -> JSONResponse:
    owner, payload = _principal_owned_payload(request, payload)
    context = _owner_truth_private_echo_session_context(request, owner_subject_id=owner, payload=payload)
    return _echo_turn_response(EchoTurn(store, context, payload).status())


@app.post("/echo/answers/delivery")
def echo_answer_delivery(request: Request, payload: Dict[str, Any]) -> JSONResponse:
    owner, payload = _principal_owned_payload(request, payload)
    context = _owner_truth_private_echo_session_context(request, owner_subject_id=owner, payload=payload)
    try:
        result = EchoTurn(store, context, payload).deliver(
            payload, first_output_ms=request.headers.get("X-Echo-First-Output-Ms"),
            speech_end_ms=request.headers.get("X-Echo-Speech-End-To-Playback-Ms"),
            end_reason=request.headers.get("X-Echo-End-Reason"),
        )
    except OwnerTruthEchoConversationContextError as error:
        raise HTTPException(503, detail={"code":"ownerTruthEchoConversationContextUnavailable",
                                        "retryable":True}) from error
    return JSONResponse(content=result, headers={"Cache-Control":"no-store"})


@app.post("/echo/voice-launch-receipt")
def echo_voice_launch_receipt(request: Request, payload: Dict[str, Any]) -> JSONResponse:
    owner, payload = _principal_owned_payload(request, payload)
    if not _request_user_principal_id(request):
        raise HTTPException(401, detail="authenticated user is required")
    attempt, elapsed = payload.get("attemptId"), payload.get("elapsedMs")
    kind, outcome = payload.get("launchKind"), payload.get("outcome")
    if (set(payload) != {"userId", "attemptId", "launchKind", "outcome", "elapsedMs"}
            or not isinstance(attempt, str) or not re.fullmatch(
                r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", attempt)
            or type(elapsed) is not int or not 0 <= elapsed <= 600_000
            or kind not in ("cold", "postSave", "reentry")
            or outcome not in ("listening", "failed", "timeout", "cancelled")):
        raise HTTPException(400, detail="invalid voice observation")
    vault = store.get_owner_truth_vault(owner)
    if not vault or vault["ownerSubjectId"] != owner or vault["status"] != "active":
        raise HTTPException(403, detail="active personal vault required")
    # Launch may fail before any session exists. Keep only an owner-scoped,
    # short-lived observation, never the ticket, transcript or provider response.
    now = datetime.now(timezone.utc)
    scope = f"echo-mic-v1:{vault['authorityEpoch']}:{owner}"
    principal = hashlib.sha256(scope.encode()).hexdigest()
    key = "echo-mic-" + hashlib.sha256((principal + attempt).encode()).hexdigest()
    event = dict(type="operation", operation="echoMicrophone", eventId=key, operationId=key,
                 principalHash=principal, feature=kind, reason=outcome, state="observed",
                 occurredAt=now, latencyMs=elapsed if outcome == "listening" else None,
                 env=settings.environment, build=f"backend-{app.version}")
    try:
        store.append_evidence_event(event, retention_class="operationalTemporary",
                                    expires_at_iso=(now + timedelta(days=1)).isoformat())
    except EvidenceEventConflict:
        # Same attempt received twice with a different server timestamp: first wins.
        pass
    return JSONResponse(content={"received": True}, headers={"Cache-Control":"no-store"})


@app.post("/echo/answers")
def answer_echo_question(request: Request, payload: Dict[str, Any]) -> JSONResponse:
    with echo_phase("access"):
        owner_subject_id, payload = _principal_owned_payload(request, payload)
        query = payload.get("query")
        query = query.strip() if isinstance(query, str) else ""
        if not query:
            raise HTTPException(status_code=400, detail="query is required")
        if len(query) > DeepSeekEchoAnswerProxy.maximum_query_characters:
            raise HTTPException(status_code=400, detail="query is too long")
        product_session_id = str(payload.get("productSessionId") or "").strip()
        if len(product_session_id) > 128:
            raise HTTPException(status_code=400, detail="productSessionId is too long")
        client_turn_id = str(payload.get("clientTurnId") or "").strip()
        if len(client_turn_id) > 128:
            raise HTTPException(status_code=400, detail="clientTurnId is too long")

        owner_truth_audit_context = _owner_truth_context_authority_context(
            request,
            owner_subject_id=owner_subject_id,
            payload=payload,
        )
        text_session_context = _owner_truth_private_echo_session_context(
            request,
            owner_subject_id=owner_subject_id,
            payload=payload,
        )
    turn = None
    if "deliveryChannel" in payload and not (product_session_id and client_turn_id and text_session_context):
        raise HTTPException(400, detail="personal turn identity required")
    if "deliveryChannel" not in payload and (
        {"retry", "clientTurnSequence", "previousTurnId", "replacesTurnId"} & payload.keys()
    ):
        raise HTTPException(400, detail="deliveryChannel required for ordered turns")
    if text_session_context and product_session_id and client_turn_id:
        turn = EchoTurn(store, text_session_context, payload)
        try:
            cached = turn.begin(query, payload, launch_kind=request.headers.get("X-Echo-Launch-Kind"))
        except OwnerTruthEchoConversationContextError as error:
            raise HTTPException(503, detail={"code": "ownerTruthEchoConversationContextUnavailable",
                                             "retryable": True}) from error
        if cached is not None:
            return _echo_turn_response(cached)
        if turn.parent_query:
            query = turn.parent_query + "；补充：" + query
            payload["query"] = query
    try:
        return _generate_echo_answer(request, payload, query, owner_subject_id, owner_truth_audit_context,
                                     text_session_context, product_session_id, client_turn_id, turn)
    except Exception as error:
        if turn is not None:
            retryable = (not isinstance(error, HTTPException) or error.status_code >= 500
                         or error.status_code in (408, 429))
            try:
                turn.fail_attempt(retryable=retryable)
            except Exception as cleanup_error:
                # Preserve the original response. A database outage leaves the bounded lease as fallback.
                logger.warning("echoTurnCleanupFailed type=%s", type(cleanup_error).__name__)
        raise


def _generate_echo_answer(
    request: Request, payload: Dict[str, Any], query: str, owner_subject_id: str,
    owner_truth_audit_context: Optional[OwnerTruthCommandContext],
    text_session_context: Optional[OwnerTruthCommandContext],
    product_session_id: str, client_turn_id: str, turn: Optional[EchoTurn],
) -> JSONResponse:
    text_conversation_context = None
    if product_session_id:
        # A product session is always a server-owned conversation. Never let
        # a release-policy toggle turn client-supplied `recentTurns` back into
        # an authority source for that session.
        if text_session_context is None:
            recent_turns = []
        else:
            try:
                text_conversation_context = OwnerTruthEchoConversationContextService(
                    store
                ).read_recent(
                    context=text_session_context,
                    product_session_id=product_session_id,
                )
                if turn and turn.context_gap:
                    text_conversation_context = replace(text_conversation_context, turns=())
                recent_turns = text_conversation_context.prompt_turns
            except OwnerTruthEchoConversationContextError as exc:
                raise HTTPException(
                    status_code=503,
                    detail={
                        "code": "ownerTruthEchoConversationContextUnavailable",
                        "retryable": True,
                    },
                ) from exc
    else:
        try:
            recent_turns = DeepSeekEchoAnswerProxy.normalize_recent_turns(
                payload.get("recentTurns") or []
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    instruction, retained = owner_instruction(query) if text_conversation_context is not None else (None, "")
    clarify = turn is not None and not instruction and needs_reference_clarification(query, recent_turns)
    retrieval_query = query
    if text_conversation_context is not None and not instruction:
        retrieval_query = resolve_owner_truth_retrieval_query(
            query=query,
            recent_turns=text_conversation_context.prompt_turns,
            memory_dialogue_enabled=settings.owner_truth_memory_dialogue_enabled,
        ).retrieval_query
    with echo_phase("context"):
        if (instruction or clarify) and ContextPacketBuilder.safety_allows_persona(query):
            safety = SAFETY_POLICY.evaluate(query)
            packet = {"safetyPolicy": safety.model_dump(mode="json"),
                      "aiDisclosure": safety.disclosure.model_dump(mode="json")}
            owner_truth_materialization = None
        else:
            packet, owner_truth_audit_context, owner_truth_materialization = _build_authorized_echo_context(
                request,
                owner_subject_id=owner_subject_id,
                payload=payload,
                authority_context=owner_truth_audit_context,
                retrieval_query=retrieval_query,
            )
    safety = packet.get("safetyPolicy") if isinstance(packet, dict) else None
    effects = safety.get("effects") if isinstance(safety, dict) else None
    provider_effects_allowed = bool(
        isinstance(effects, dict) and effects.get("providerEffectsAllowed")
    )
    provider = "safety-policy"
    model = "none"
    fallback_reason = ""
    memory_gap = False
    answer_service_fallback = False
    persona = packet.get("persona") if isinstance(packet, dict) else None
    raw_persona_scope = (
        persona.get("personaScope")
        if isinstance(persona, dict)
        else payload.get("personaScope")
    )
    persona_scope = str(raw_persona_scope or "personal").strip().lower()
    search_question = public_search_question(query, recent_turns) if settings.echo_public_search_enabled else query
    search_plan = public_query(search_question) if settings.echo_public_search_enabled and not clarify else None
    explicit_public_search = search_plan is not None and search_plan.kind in {"weather", "places"}
    requires_authorized_memory = (
        (persona_scope == "family" and not is_explicit_public_query(query) and not explicit_public_search)
        or DeepSeekEchoAnswerProxy.requires_authorized_personal_memory(query)
    )
    if settings.owner_truth_memory_dialogue_enabled and persona_scope == "personal":
        from app.services.owner_truth_memory_dialogue import asks_for_saved_memory
        requires_authorized_memory = requires_authorized_memory or asks_for_saved_memory(query)
    context_authority = packet.get("contextAuthority") if isinstance(packet, dict) else None
    owner_truth_query_gap = bool(
        isinstance(context_authority, dict)
        and context_authority.get("mode") == "ownerTruthConfirmedProjection"
        and context_authority.get("retrievalOutcome") == "gap"
    )
    owner_truth_retrieval_fallback = bool(
        isinstance(context_authority, dict)
        and context_authority.get("mode") == "ownerTruthConfirmedProjection"
        and context_authority.get("retrievalOutcome") == "fallback"
    )
    owner_truth_retrieval_fallback_reason = str(
        context_authority.get("retrievalFallbackReason")
        if isinstance(context_authority, dict)
        else ""
    ).strip() or "ownerTruthRetrievalUnavailable"

    formal = owner_truth_materialization if persona_scope == "personal" and not instruction else None
    if formal and not explicit_public_search and asks_personal_fact(query):
        requires_authorized_memory = True
    material = (formal or {}).get("generationContext") or {}
    facts = material.get("factBodies", [])
    selected = (formal or {}).get("selectedContext", [])
    question = retrieval_query if query == retrieval_query else retrieval_query + "；" + query
    reason = ""
    if formal and provider_effects_allowed and not owner_truth_retrieval_fallback:
        if formal.get("needsOwnerReview") and requires_authorized_memory:
            reason = "ownerReviewRequired"
        elif not facts and material.get("truncated") and selected and requires_authorized_memory:
            reason = "evidenceOverBudget"

    dialogue_enabled = bool(
        settings.owner_truth_memory_dialogue_enabled
        and persona_scope == "personal"
        and isinstance(context_authority, dict)
        and context_authority.get("mode") == "ownerTruthConfirmedProjection"
    )
    dialogue_kwargs = (
        {"memory_retrieval_status": context_authority.get("retrievalOutcome", "unknown")}
        if dialogue_enabled else {}
    )

    evidence = ()
    if text_conversation_context is not None and not instruction and provider_effects_allowed:
        evidence = answer_evidence(store, owner_subject_id,
            (packet.get("generationContext") or {}).get("sourceRefs") or [], owner_truth_materialization)
    public_information = PublicSearchResult("notRequested")
    if (search_plan is not None and not instruction and provider_effects_allowed and (not owner_truth_retrieval_fallback or dialogue_enabled)
            and not requires_authorized_memory and settings.echo_public_search_enabled):
        # Authorized route only; never pass memory or recent turns into search.
        search_started_at = time.monotonic()
        public_information = PublicSearchService(settings).lookup(search_question)
        if public_information.queried_at:
            _record_provider_cost_attempt(
                request, provider="volcengine", capability="echoPublicSearch",
                unit_type="request", units=1,
                state="succeeded" if public_information.status in {"available", "noResults"} else "failed",
                reason="publicSearch" + public_information.status[0].upper() + public_information.status[1:],
                started_at=search_started_at,
            )
            logger.info(
                "echoPublicSearch status=%s queryHash=%s queriedAt=%s sourceCount=%s requestId=%s",
                public_information.status, public_information.query_hash,
                public_information.queried_at, len(public_information.sources), public_information.request_id,
            )

    if clarify and provider_effects_allowed:
        provider = "owner-conversation-policy"
        answer_text = "你指的是哪件事？"
    elif instruction and provider_effects_allowed:
        provider = "owner-conversation-policy"
        answer_text = {
            "stop": "好，我们先不聊这个。",
            "exclude": "这段不再用于后续回响，不会删除已有记忆。",
            "previous": ("还没找到上一句，请确认要跳过的内容。" if turn and turn.missing_previous
                         else "我会跳过刚才那句，不会删除已有记忆。"),
            "correct": ("我们按这次的更正继续，已有记忆需要你另行确认修改。" if retained
                        else "我会跳过这次更正和原来的说法，不会删除已有记忆。"),
            "clarify": "你指的是哪段内容？删除已有记忆需要你确认。",
        }[instruction]
    elif (provider_effects_allowed and owner_truth_retrieval_fallback
            and (not dialogue_enabled or requires_authorized_memory)):
        answer_text = "记忆检索服务暂时无法检索已确认的正式记忆，请稍后重试。"
        provider = "owner-truth-grounding-policy"
        fallback_reason = owner_truth_retrieval_fallback_reason
    elif reason:
        answer_text = ("相关记忆有不同说法，请先核对正式记忆。" if reason == "ownerReviewRequired"
                       else "相关记忆较长，暂时无法完整核对。请缩小问题范围后再试。")
        provider = "owner-truth-grounding-policy"
        fallback_reason = reason
    elif (
        provider_effects_allowed
        and owner_truth_query_gap
        and requires_authorized_memory
    ):
        answer_text = (
            DeepSeekEchoAnswerProxy.memory_gap_marker
            + "我还没有从你当前已确认的正式记忆中找到这个答案。"
        )
        provider = "owner-truth-grounding-policy"
        fallback_reason = "ownerTruthQueryNoMatch"
    elif provider_effects_allowed and public_information.status in {"locationRequired", "unavailable", "noResults"}:
        answer_text = (
            LOCATION_PROMPT
            if public_information.status == "locationRequired"
            else "暂时查不到可靠的实时信息，请稍后再试。"
        )
        provider = "public-information-policy"
        fallback_reason = "publicSearch" + public_information.status[0].upper() + public_information.status[1:]
    elif provider_effects_allowed:
        generation = packet.get("generationContext") or {}
        persona = packet.get("persona") or {}
        proxy = DeepSeekEchoAnswerProxy(settings)
        provider_started_at = time.monotonic()
        try:
            with echo_phase("provider"):
                answer_text = proxy.request_answer(
                    query=query,
                    generation_context=str(generation.get("text") or ""),
                    persona_scope=str(persona.get("personaScope") or "personal"),
                    persona_name=str(payload.get("personaName") or ""),
                    recent_turns=recent_turns,
                    requires_authorized_memory=requires_authorized_memory,
                    time_zone=request.headers.get(TIME_ZONE_HEADER, "UTC"),
                    public_information=public_information,
                    **dialogue_kwargs,
                )
            _record_provider_cost_attempt(
                request,
                provider="deepseek",
                capability="echoAnswer",
                unit_type="request",
                units=1,
                state="succeeded",
                reason="providerUsageObserved",
                started_at=provider_started_at,
            )
            provider = "deepseek"
            model = proxy.model
            if (
                not requires_authorized_memory
                and answer_text.strip().startswith(DeepSeekEchoAnswerProxy.memory_gap_marker)
            ):
                provider_started_at = time.monotonic()
                with echo_phase("provider"):
                    answer_text = proxy.request_answer(
                        query=query,
                        generation_context=str(generation.get("text") or ""),
                        persona_scope=str(persona.get("personaScope") or "personal"),
                        persona_name=str(payload.get("personaName") or ""),
                        recent_turns=recent_turns,
                        requires_authorized_memory=False,
                        open_domain_repair=True,
                        time_zone=request.headers.get(TIME_ZONE_HEADER, "UTC"),
                        public_information=public_information,
                        **dialogue_kwargs,
                    )
                _record_provider_cost_attempt(
                    request,
                    provider="deepseek",
                    capability="echoAnswer",
                    unit_type="request",
                    units=1,
                    state="succeeded",
                    reason="openDomainContractRepair",
                    started_at=provider_started_at,
                )
                if answer_text.strip().startswith(
                    DeepSeekEchoAnswerProxy.memory_gap_marker
                ):
                    answer_text = (
                        "我刚才没有准确理解你这句话。你可以换一种说法，我会继续听。"
                    )
                    provider = "service-fallback"
                    model = "none"
                    fallback_reason = "openDomainMemoryGapContractViolation"
                    answer_service_fallback = True
        except Exception as exc:
            invalid_answer = isinstance(exc, InvalidFormalEchoAnswer)
            _record_provider_cost_attempt(
                request,
                provider="deepseek",
                capability="echoAnswer",
                unit_type="request",
                units=1,
                state="failed",
                reason="invalidFormalAnswer" if invalid_answer else "providerCallFailed",
                started_at=provider_started_at,
            )
            if invalid_answer or not requires_authorized_memory or owner_truth_query_gap:
                answer_text = "回响服务暂时不可用，请稍后再试。"
                provider = "service-fallback"
                answer_service_fallback = True
            else:
                answer_text = proxy.fallback_answer(
                    query=question if formal else query,
                    facts=facts if formal else None,
                    generation_context=str(generation.get("text") or ""),
                    persona_scope=str(persona.get("personaScope") or "personal"),
                    persona_name=str(payload.get("personaName") or ""),
                )
                provider = "memory-extractive-fallback"
            fallback_reason = "invalidFormalAnswer" if invalid_answer else "providerUnavailable"
    else:
        neutral_response = safety.get("neutralResponse") if isinstance(safety, dict) else None
        answer_text = str(
            neutral_response.get("message")
            if isinstance(neutral_response, dict)
            else "我注意到你可能正处在危险中。请立即联系身边可信任的人；如有紧迫危险，请联系当地紧急服务。"
        ).strip()

    answer_text = str(answer_text or "").strip()
    if answer_text.startswith(DeepSeekEchoAnswerProxy.memory_gap_marker):
        memory_gap = True
        answer_text = answer_text[len(DeepSeekEchoAnswerProxy.memory_gap_marker) :].strip()
    generation = packet.get("generationContext") or {}
    raw_source_refs = generation.get("sourceRefs") or []
    if instruction:
        raw_source_refs = []
        owner_truth_materialization = None
        owner_truth_retrieval_fallback = False
    citations = []
    for item in raw_source_refs:
        if not isinstance(item, dict) or not str(item.get("refId") or "").strip():
            continue
        citation = {
            "source": str(item.get("source") or "memory"),
            "refId": str(item.get("refId") or ""),
            "kind": str(item.get("kind") or "memory"),
        }
        content_hash = str(item.get("contentHash") or "").strip()
        if content_hash:
            citation["contentHash"] = content_hash
        citations.append(citation)
    has_memory_citations = any(
        citation["source"]
        in {"archive", "kbFact", "care", "ownerTruthMemoryProjection"}
        for citation in citations
    )
    gap_reason = "explicit_gap" if memory_gap else "ordinary"
    if (
        not memory_gap
        and provider == "deepseek"
        and requires_authorized_memory
        and persona_scope == "personal"
        and packet.get("contextVersion") == "echo-context-v4-owner"
        and _declines_entire_question(answer_text)
    ):
        memory_gap = True
        gap_reason = "declared_no_record"
    if provider_effects_allowed and not memory_gap and _legacy_gap_phrase(answer_text):
        # Explicit <MEMORY_GAP> still wins, including with unrelated citations.
        memory_gap = not (
            provider == "deepseek"
            and persona_scope == "personal"
            and packet.get("contextVersion") == "echo-context-v4-owner"
            and any(c["source"] == "ownerTruthMemoryProjection" for c in citations)
            and _has_answer_before_legacy_gap(answer_text, query, str(generation.get("text") or ""))
        )
        gap_reason = "legacy_gap" if memory_gap else "legacy_partial"
    if formal and provider in {"deepseek", "memory-extractive-fallback"} and not memory_gap:
        # Check the final text (including post-processing and timeouts) before
        # creating a single citation, history record or playback receipt.
        required = requires_authorized_memory or (retrieval_query != query and bool(facts))
        if len(facts) != len(citations):
            answer_text = "回响服务暂时不可用，请稍后再试。"
            provider, fallback_reason = "service-fallback", "formalEvidenceMismatch"
            answer_service_fallback = True
        elif facts:
            verified = verify_answer(question, facts, answer_text, required=required)
            answer_text, reason = verified.text, verified.reason
            citations = [citations[i] for i in verified.indexes]
            memory_gap = reason == "missingField"
        elif internal_text(answer_text):
            answer_text = "回响服务暂时不可用，请稍后再试。"
            provider, fallback_reason = "service-fallback", "invalidFormalAnswer"
            answer_service_fallback = True
        has_memory_citations = bool(citations)
    if memory_gap and provider_effects_allowed:
        if persona_scope == "family":
            answer_text = (
                "这件事在我现有的记忆里还不够清楚。"
                "如果你愿意，可以讲讲相关的故事，再交给档案所有者确认。"
            )
            memory_handoff = "familyContribution"
        elif reason == "missingField":
            memory_handoff = "ownerInterview"
        elif text_conversation_context is not None:
            answer_text = gap_reply(query)
            memory_handoff = "ownerInterview"
        else:
            answer_text = (
                "关于这件事，我目前还了解得不够清楚。"
                "愿意从你最先想到的部分聊起吗？"
            )
            memory_handoff = "ownerInterview"
    else:
        memory_handoff = "none"
    if owner_truth_retrieval_fallback or answer_service_fallback or reason in {"ownerReviewRequired", "evidenceOverBudget"}:
        citations = []
        memory_outcome = "fallback"
        memory_handoff = "none"
        reason = reason or "serviceFailure"
    elif memory_gap:
        citations = []
        memory_outcome = "gap"
    elif has_memory_citations:
        memory_outcome = "grounded"
    else:
        memory_outcome = "notApplicable"
    if (turn and provider == "deepseek" and not requires_authorized_memory
            and not memory_gap and not has_memory_citations and search_plan is None):
        answer_text = avoid_repeated_question(query, answer_text, recent_turns, turn.asked if recent_turns else ())
    answer_id = "ans_" + secrets.token_hex(12)
    adopted_refs = {c["refId"] for c in citations}
    adopted = [s for s in selected if s["refId"] in adopted_refs]
    grounding_counts = {"selectedCount": len(selected), "adoptedCount": len(adopted),
                        "returnedCount": len(citations)} if formal else {}

    def record_answer_citations():
        if (owner_truth_audit_context is None or not isinstance(owner_truth_materialization, Mapping)
                or not str(owner_truth_materialization.get("contextHash") or "").strip()):
            return answer_id
        try:
            with echo_phase("audit"):
                audit = OwnerTruthAnswerCitationService(store, enabled=True).record_context_build(
                    context=owner_truth_audit_context,
                    command=OwnerTruthAnswerCitationCommand(
                        command_id="echo-answer-" + secrets.token_hex(16),
                        answer_text=answer_text,
                        context_trace_id=str(packet.get("traceId") or ""),
                    ),
                    context_build=({**formal, "selectedContext": adopted,
                                    "groundingCounts": grounding_counts} if formal else owner_truth_materialization),
                )
            return audit.answer_id
        except OwnerTruthMemoryProjectionError as error:
            raise _owner_truth_answer_citation_http_error(error) from error

    if turn is None:
        answer_id = record_answer_citations()

    if provider == "deepseek" and persona_scope == "personal" and requires_authorized_memory:
        logger.info(
            "echoGrounding reason=%s selected=%d adopted=%d returned=%d",
            gap_reason, len(selected), len(adopted), len(citations),
        )

    conversation_context_summary = None
    if text_conversation_context is not None:
        if not instruction and provider_effects_allowed:
            # A reply can indirectly depend on an earlier answer, even on a retrieval miss.
            inherited = [ref for t in text_conversation_context.turns for ref in t.evidence]
            evidence = tuple({json.dumps(ref, sort_keys=True): ref for ref in (*evidence, *inherited)}.values())
            # The citation writer fences the freshly materialized projection.
            check = [ref for ref in evidence if ref.get("source") == "archive"
                     or (ref in inherited and ref.get("source") == "projection")]
            if check and invalid_evidence(store, text_session_context, check):
                raise HTTPException(status_code=409, detail={"code":"echoEvidenceChanged"})
        if turn is not None:
            turn.evidence = evidence
            conversation_context_summary = text_conversation_context.public_summary(source="server")
        elif provider_effects_allowed and provider != "service-fallback" and answer_text:
            try:
                recorded_context = OwnerTruthEchoConversationContextService(
                    store
                ).record_answered_exchange(
                    context=text_session_context,
                    product_session_id=product_session_id,
                    request_id=client_turn_id or ("echo-" + secrets.token_hex(16)),
                    user_text=query,
                    assistant_text=answer_text,
                    evidence=evidence,
                )
                conversation_context_summary = recorded_context.public_summary(
                    source="server"
                )
            except OwnerTruthEchoConversationContextError:
                conversation_context_summary = text_conversation_context.public_summary(
                    source="serverUnavailable"
                )
        else:
            conversation_context_summary = text_conversation_context.public_summary(
                source="server"
            )

    family_binding = packet.get("familyAuthorization")
    if family_binding and not binding_is_current(store, family_binding):
        raise HTTPException(status_code=403, detail="echoFamilyQueryNotAuthorized")

    answer = {
        "schemaVersion": "echo-answer-v1",
        "answerId": answer_id,
        "text": answer_text,
        "provider": provider,
        "model": model,
        "createdAt": datetime.now(timezone.utc).isoformat(),
        "contextTraceId": str(packet.get("traceId") or ""),
        "contextVersion": str(packet.get("contextVersion") or ""),
        "citations": citations,
        "aiDisclosure": packet.get("aiDisclosure") or {},
        "fallbackReason": fallback_reason,
        "memoryGrounding": {
            "schemaVersion": "echo-memory-grounding-v1",
            "outcome": memory_outcome,
            "handoff": memory_handoff,
            **grounding_counts,
            **({"reason": reason} if formal and reason else {}),
        },
        "conversationContext": conversation_context_summary,
        "publicInformation": public_information.public_metadata(),
    }
    if turn is not None:
        if _request_user_principal_id(request):
            principal = _auth_session_service().resolve_access_token(_request_bearer_token(request))
            if not principal or principal.get("userId") != owner_subject_id:
                raise HTTPException(403, detail="echo access changed")
        # Publish citations only after the turn lock rejects cancelled or superseded attempts.
        return _echo_turn_response(turn.finish(
            answer, failed=provider == "service-fallback", record_citations=record_answer_citations,
        ))
    return _echo_turn_response({"status":"answered", "answer":answer})


@app.post("/voice/realtime-token")
def realtime_token(request: Request, payload: Dict[str, Any]) -> JSONResponse:
    user_id, payload = _principal_owned_payload(request, payload)
    started_at = getattr(request.state, "voice_launch_started_at", time.perf_counter())
    _log_voice_launch_stage(request, "ownerAuthorized", started_at)
    principal = getattr(request.state, "auth_principal", None)
    auth_session_id = (
        str(principal.session_id or "").strip()
        if isinstance(principal, RequestPrincipal) and principal.kind == PrincipalKind.USER
        else ""
    )
    if not auth_session_id:
        raise HTTPException(
            status_code=401,
            detail={"code": "authenticatedVoiceSessionRequired"},
        )
    _log_voice_launch_stage(request, "sessionAuthorized", started_at)
    capability = RealtimeVoiceSessionBroker(settings, store).capability_descriptor()
    if capability.get("status") != "ready":
        _log_voice_launch_stage(request, "capabilityUnavailable", started_at)
        return JSONResponse(content=capability, headers={"Cache-Control": "no-store"})
    _log_voice_launch_stage(request, "capabilityReady", started_at)
    live_session = _build_authorized_realtime_live_session(
        request,
        requester_subject_id=user_id,
        payload=payload,
    )
    _log_voice_launch_stage(request, "snapshotBound", started_at)
    snapshot = live_session["snapshot"]

    def record_ticket_stage(stage: str) -> None:
        if stage == "ticketStoreWriteComplete":
            request.state.voice_ticket_write_complete = True
        _log_voice_launch_stage(request, stage, started_at)

    try:
        response = TokenService(settings).issue_realtime_config(
            user_id=user_id,
            auth_session_id=auth_session_id,
            store=store,
            purpose="echoLive",
            persona_scope=live_session["personaScope"],
            target_persona_id=live_session["targetPersonaId"],
            product_session_id=live_session["productSessionId"],
            client_session_id=live_session["clientSessionId"],
            projection_checkpoint=snapshot["projectionCheckpoint"],
            context_hash=snapshot["contextHash"],
            authority_epoch=snapshot["authorityEpoch"],
            memory_revision=snapshot["memoryRevision"],
            session_context=live_session["sessionContext"],
            diagnostic_stage=record_ticket_stage,
        )
    except RealtimeVoiceProxyError as exc:
        status_code = 409 if exc.retryable else 503
        logger.warning(
            "realtimeVoiceRuntimeConfigRejected stage=%s businessCode=%s "
            "httpStatus=%s retryable=%s",
            _realtime_voice_failure_stage(exc.code),
            exc.code,
            status_code,
            exc.retryable,
        )
        raise HTTPException(
            status_code=status_code,
            detail={"code": exc.code, "retryable": exc.retryable},
        ) from exc
    _log_voice_launch_stage(request, "ticketResponsePrepared", started_at)
    return JSONResponse(content=response, headers={"Cache-Control": "no-store"})


@app.post("/voice/realtime-context")
def realtime_context(request: Request, payload: Dict[str, Any]) -> JSONResponse:
    from app.services.realtime_voice_context import (
        LIVE_MEMORY_DIALOGUE_RULE, RealtimeContextError, issue_context_grant,
    )
    started = time.perf_counter()
    user_id, payload = _principal_owned_payload(request, payload)
    if not settings.owner_truth_live_context_update_enabled:
        raise HTTPException(status_code=404, detail={"code": "realtimeContextUnavailable"})
    ticket_id = payload.get("ticketId")
    query = payload.get("query")
    previous_hash = payload.get("previousHash")
    sequence = payload.get("sequence")
    if (not isinstance(ticket_id, str) or len(ticket_id) > 128
            or not isinstance(query, str) or not 1 <= len(query.strip()) <= 512
            or not isinstance(previous_hash, str) or len(previous_hash) != 71
            or type(sequence) is not int or not 1 <= sequence <= 128):
        raise HTTPException(status_code=400, detail={"code": "realtimeContextRequestInvalid"})
    broker = RealtimeVoiceSessionBroker(settings, store)
    lease = store.get_active_realtime_voice_session_ticket(ticket_id, user_id)
    if (not lease or not lease.get("contextUpdateKey") or lease.get("personaScope") != "personal"
            or lease.get("targetPersonaId") != user_id or not broker.is_lease_authorized(lease)):
        raise HTTPException(status_code=409, detail={"code": "realtimeContextLeaseUnavailable"})
    context = OwnerTruthCommandContext(vault_id=user_id, owner_subject_id=user_id, actor_subject_id=user_id)
    material = OwnerTruthContextAuthorityService(store, settings=settings, enabled=True).materialize(
        context=context, payload={"query": query.strip(), "intent": "echo_chat"},
    )
    authority = material.get("authority") or {}
    if (material.get("state") != "ready" or authority.get("projectionCheckpoint") != lease["projectionCheckpoint"]
            or authority.get("authorityEpoch") != lease["authorityEpoch"]
            or (material.get("retrieval") or {}).get("outcome") not in {"grounded", "gap"}):
        raise HTTPException(status_code=409, detail={"code": "realtimeContextReadUnavailable"})
    snapshot = FormalMemoryConversationSnapshotService(store).build(context=context, persona_scope="personal")
    if any(snapshot.get(field) != lease.get(field) for field in ("projectionCheckpoint", "authorityEpoch", "memoryRevision")):
        raise HTTPException(status_code=409, detail={"code": "realtimeContextRevisionChanged"})
    selected_ids = {item["memoryVersionId"] for item in material.get("typedCitations", [])}
    snapshot["coreFacts"] = [fact for fact in snapshot["coreFacts"]
                             if set(fact.get("sourceMemoryVersionIds", [])) & selected_ids]
    snapshot = bind_provider_role_text(
        snapshot, system_role=_REALTIME_LIVE_SYSTEM_ROLE + LIVE_MEMORY_DIALOGUE_RULE
            + (LIVE_SEARCH_RULE if live_search_configured(settings) else ""),
        speaking_style=_REALTIME_LIVE_SPEAKING_STYLE,
        max_chars=settings.realtime_voice_snapshot_max_chars,
        max_bytes=settings.realtime_voice_system_role_max_bytes,
        clock_context=clock_context(request.headers.get(TIME_ZONE_HEADER, "UTC"), live=True),
    )
    if not broker.is_lease_authorized(lease):
        raise HTTPException(status_code=409, detail={"code": "realtimeContextRevisionChanged"})
    if time.perf_counter() - started > 0.5:
        raise HTTPException(status_code=503, detail={"code": "realtimeContextReadDeadline"})
    try:
        grant = issue_context_grant(lease, role=snapshot["providerRoleText"],
                                    previous_hash=previous_hash, sequence=sequence)
    except RealtimeContextError as exc:
        raise HTTPException(status_code=400, detail={"code": "realtimeContextRequestInvalid"}) from exc
    return JSONResponse(content=grant, headers={"Cache-Control": "no-store"})


@app.websocket("/voice/realtime-stream")
async def realtime_voice_stream(websocket: WebSocket) -> None:
    """Relay opaque SpeechEngine frames without persisting audio or text."""

    broker = RealtimeVoiceSessionBroker(settings, store)
    raw_ticket = str(
        websocket.headers.get(RealtimeVoiceSessionBroker.TICKET_HEADER) or ""
    ).strip()
    lease = await asyncio.to_thread(broker.consume, raw_ticket)
    if lease is None:
        await websocket.close(code=4401, reason="voice session ticket rejected")
        return

    await websocket.accept()
    release_reason = "clientDisconnected"
    try:
        release_reason = await broker.relay(websocket, lease)
    except RealtimeVoiceAuthorizationRevoked:
        release_reason = "authorizationRevoked"
        try:
            await websocket.close(code=4403, reason="voice session authorization revoked")
        except RuntimeError:
            pass
    except RealtimeVoiceTrafficLimitExceeded:
        release_reason = "trafficLimitExceeded"
        try:
            await websocket.close(code=1009, reason="voice session traffic limit exceeded")
        except RuntimeError:
            pass
    except RealtimeVoiceUpstreamUnavailable:
        release_reason = "upstreamUnavailable"
        try:
            await websocket.close(code=1013, reason="voice service temporarily unavailable")
        except RuntimeError:
            pass
    finally:
        await asyncio.to_thread(
            broker.release,
            lease,
            reason=release_reason,
        )


@app.post("/voice/profiles")
def save_voice_profile(request: Request, payload: Dict[str, Any]) -> Dict[str, Any]:
    actor_user_id, payload = _principal_owned_payload(request, payload)
    voice_profile_id = _safe_voice_profile_id(
        str(payload.get("voiceProfileId") or ""),
        actor_user_id,
    )
    audio_base64 = str(payload.get("audioBase64") or "").strip()
    command_id = ""
    if audio_base64:
        command_reference = str(
            payload.get("commandId")
            or payload.get("sampleAuthorizationReceiptId")
            or payload.get("sampleAuthorizationStatementId")
            or ""
        ).strip()
        existing_command = None
        if command_reference:
            command_id = _voice_profile_creation_command_id(
                payload,
                user_id=actor_user_id,
                voice_profile_id=voice_profile_id,
            )
            payload["commandId"] = command_id
            existing_command = store.get_voice_profile_creation_command(
                actor_user_id,
                command_id,
            )
        if existing_command is not None:
            if str(existing_command.get("voiceProfileId") or "") != voice_profile_id:
                raise _voice_profile_creation_http_error(
                    VoiceProfileCreationCommandConflict(
                        "voice profile creation command targets another profile"
                    )
                )
            existing_profile = store.get_voice_profile(actor_user_id, voice_profile_id)
            if existing_profile is None:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "voice_profile_creation_receipt_incomplete",
                        "message": "voice profile creation receipt has no profile",
                    },
                )
            return {
                "status": "deduplicated",
                "profile": _voice_clone_public_profile(existing_profile),
                "creationQuota": store.get_voice_profile_creation_quota(actor_user_id),
            }
    profile = _sanitize_voice_profile_payload(payload, actor_user_id=actor_user_id)
    try:
        saved = store.save_voice_profile(profile["userId"], profile)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {
        "status": "saved",
        "profile": _voice_clone_public_profile(saved),
        "creationQuota": store.get_voice_profile_creation_quota(actor_user_id),
    }


@app.get("/voice/profiles/{user_id}")
def list_voice_profiles(request: Request, user_id: str) -> Dict[str, Any]:
    user_id = _principal_path_owner(request, user_id)
    return {
        "userId": user_id,
        "profiles": [_voice_clone_public_profile(profile) for profile in store.list_voice_profiles(user_id)],
        "creationQuota": store.get_voice_profile_creation_quota(user_id),
    }


@app.post("/voice/profiles/{user_id}/sample-authorization")
def issue_voice_profile_sample_authorization(
    request: Request,
    user_id: str,
    payload: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    user_id = _principal_path_owner(request, user_id)
    voice_profile_id = _safe_voice_profile_id(
        str((payload or {}).get("voiceProfileId") or ""),
        user_id,
    )
    if not voice_profile_id:
        raise HTTPException(status_code=400, detail="voiceProfileId is required")
    try:
        challenge = issue_voice_sample_authorization_challenge(
            secret=_voice_sample_authorization_secret(),
            user_id=user_id,
            voice_profile_id=voice_profile_id,
        )
    except VoiceSampleAuthorizationError as exc:
        raise _voice_sample_http_error(exc) from exc
    return {"status": "issued", "sampleAuthorization": challenge.public_payload()}


@app.post("/voice/profiles/{user_id}/{voice_profile_id}/retry")
def retry_voice_profile(
    request: Request,
    user_id: str,
    voice_profile_id: str,
    payload: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    user_id = _principal_path_owner(request, user_id)
    profile = store.get_voice_profile(user_id, voice_profile_id)
    if profile is None:
        raise HTTPException(status_code=404, detail="voice profile not found")
    retry_payload = payload or {}
    expected_profile_version = _required_nonnegative_payload_integer(
        retry_payload,
        "expectedProfileVersion",
    )
    current_profile_version = _voice_profile_integer(profile, "profileVersion")
    if expected_profile_version != current_profile_version:
        raise HTTPException(status_code=409, detail="voice profile version is not current")
    retry_generation = _required_nonnegative_payload_integer(
        retry_payload,
        "retryGeneration",
    )
    prepared_payload = _retry_payload_from_profile(
        retry_payload,
        user_id=user_id,
        voice_profile_id=voice_profile_id,
        profile=profile,
    )
    # Validate all user-controlled media and authorization inputs before the
    # reservation changes persistent state or a provider slot is touched.
    _resolve_trusted_voice_profile_eligibility(
        actor_user_id=user_id,
        profile_user_id=user_id,
    )
    _assess_voice_profile_sample_submission(
        prepared_payload,
        user_id=user_id,
        voice_profile_id=voice_profile_id,
        now=datetime.now(timezone.utc),
    )
    reserved = _reserve_voice_profile_retry(
        profile,
        retry_generation=retry_generation,
        now=datetime.now(timezone.utc),
    )
    saver = getattr(store, "save_voice_profile_if_version", None)
    if not callable(saver):
        raise HTTPException(status_code=503, detail="voice profile retry storage is unavailable")
    saved_reservation = saver(
        user_id,
        reserved,
        expected_profile_version=expected_profile_version,
    )
    if saved_reservation is None:
        raise HTTPException(status_code=409, detail="voice profile retry reservation is stale")
    reservation_version = _voice_profile_integer(saved_reservation, "profileVersion")
    try:
        retried = _sanitize_voice_profile_payload(
            prepared_payload,
            actor_user_id=user_id,
            existing_profile_override=saved_reservation,
            retry_generation=retry_generation,
        )
    except HTTPException:
        _mark_voice_profile_retry_submission_failed(
            saved_reservation,
            expected_profile_version=reservation_version,
        )
        raise
    saved = saver(
        user_id,
        retried,
        expected_profile_version=reservation_version,
    )
    if saved is None:
        raise HTTPException(status_code=409, detail="voice profile retry result is stale")
    return {"status": "retrySubmitted", "profile": _voice_clone_public_profile(saved)}


@app.post("/voice/profiles/{user_id}/{voice_profile_id}/disable")
def disable_voice_profile(request: Request, user_id: str, voice_profile_id: str) -> Dict[str, Any]:
    user_id = _principal_path_owner(request, user_id)
    with store.auth_user_operation(user_id):
        profile = store.get_voice_profile(user_id, voice_profile_id)
        if profile is None:
            raise HTTPException(status_code=404, detail="voice profile not found")
        disabled = _voice_profile_lifecycle_update(profile, "disabled")
        slot_update = _update_voice_clone_slot(voice_profile_id, "disabled")
        if slot_update is not None:
            disabled["providerSlotState"] = str(slot_update.get("status") or "disabled")
        saved = store.save_voice_profile(user_id, disabled)
    return {"status": "disabled", "profile": _voice_clone_public_profile(saved)}


@app.post("/voice/profiles/{user_id}/{voice_profile_id}/refresh")
def refresh_voice_profile(request: Request, user_id: str, voice_profile_id: str) -> Dict[str, Any]:
    user_id = _principal_path_owner(request, user_id)
    profile = store.get_voice_profile(user_id, voice_profile_id)
    if profile is None:
        raise HTTPException(status_code=404, detail="voice profile not found")
    refreshed = _voice_profile_refresh_update(profile)
    saved = store.save_voice_profile(user_id, refreshed)
    return {"status": "refreshed", "profile": _voice_clone_public_profile(saved)}


@app.post("/voice/profiles/{user_id}/{voice_profile_id}/quality-acceptance")
def accept_voice_profile_quality(
    request: Request,
    user_id: str,
    voice_profile_id: str,
    payload: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    user_id = _principal_path_owner(request, user_id)
    profile = store.get_voice_profile(user_id, voice_profile_id)
    if profile is None:
        raise HTTPException(status_code=404, detail="voice profile not found")
    preview_receipt_id = str((payload or {}).get("previewReceiptId") or "").strip()
    accepted = _voice_profile_quality_acceptance_update(profile, user_id, preview_receipt_id)
    saved = store.save_voice_profile(user_id, accepted)
    _update_voice_clone_slot(voice_profile_id, "ready")
    return {"status": "accepted", "profile": _voice_clone_public_profile(saved)}


@app.post("/voice/synthesis")
def synthesize_voice_profile(request: Request, payload: Dict[str, Any]) -> Dict[str, Any]:
    user_id, payload = _principal_owned_payload(request, payload)
    voice_profile_id = _required_text(payload, "voiceProfileId", 96)
    text = _required_text(payload, "text", 4000)
    audio_format = str(payload.get("format") or "mp3").strip() or "mp3"
    sample_rate = int(payload.get("sampleRate") or 24000)
    speech_rate = int(payload.get("speechRate") or -10)
    loudness_rate = int(payload.get("loudnessRate") or 10)
    output_mode = str(payload.get("outputMode") or "default").strip() or "default"
    request_purpose = str(payload.get("requestPurpose") or VOICE_CLONE_ECHO_SYNTHESIS_PURPOSE).strip()
    if request_purpose not in {VOICE_CLONE_ECHO_SYNTHESIS_PURPOSE, VOICE_CLONE_QUALITY_PREVIEW_PURPOSE}:
        raise HTTPException(status_code=400, detail="unsupported voice synthesis requestPurpose")
    if request_purpose == VOICE_CLONE_QUALITY_PREVIEW_PURPOSE and output_mode != "default":
        raise HTTPException(status_code=400, detail="quality preview must use default audio output")
    if payload.get("roleKey") is not None and not (
        request_purpose == VOICE_CLONE_ECHO_SYNTHESIS_PURPOSE
        and output_mode == "tencentAudioDrive"
    ):
        raise HTTPException(
            status_code=400,
            detail="roleKey is only supported for Echo Tencent audio-drive synthesis",
        )
    try:
        profile = _validate_voice_profile_for_synthesis(
            user_id,
            voice_profile_id,
            allow_quality_preview=request_purpose == VOICE_CLONE_QUALITY_PREVIEW_PURPOSE,
        )
    except HTTPException as exc:
        if request_purpose == VOICE_CLONE_ECHO_SYNTHESIS_PURPOSE:
            raise _voice_synthesis_profile_unavailable_error(exc) from exc
        raise
    provider = VoiceCloneTTSProviderFactory(settings).make()
    if not provider.is_configured:
        if request_purpose == VOICE_CLONE_ECHO_SYNTHESIS_PURPOSE:
            raise HTTPException(
                status_code=503,
                detail=_voice_synthesis_fallback_detail(
                    code="voice_synthesis_provider_unavailable",
                    fallback_mode="textOnly",
                    retryable=True,
                ),
            )
        raise HTTPException(status_code=503, detail="voice clone TTS provider is not configured")

    # The second authorization check and Provider boundary share the same
    # owner operation lock as pause/delete/account-deletion.  That closes the
    # final race where a request could otherwise synthesize after local access
    # had already been revoked by another request.
    provider_error: Optional[ValueError] = None
    result: Any = None
    synthesis_binding: Optional[Dict[str, Any]] = None
    provider_call_started = 0.0
    provider_speaker_id = ""
    with store.auth_user_operation(user_id):
        try:
            profile = _validate_voice_profile_for_synthesis(
                user_id,
                voice_profile_id,
                allow_quality_preview=request_purpose == VOICE_CLONE_QUALITY_PREVIEW_PURPOSE,
            )
        except HTTPException as exc:
            if request_purpose == VOICE_CLONE_ECHO_SYNTHESIS_PURPOSE:
                raise _voice_synthesis_profile_unavailable_error(exc) from exc
            raise

        if output_mode == "tencentAudioDrive":
            synthesis_binding = _resolve_tencent_audio_drive_binding(
                payload=payload,
                user_id=user_id,
                voice_profile_id=voice_profile_id,
                profile=profile,
                text=text,
            )
        provider_speaker_id = _voice_clone_provider_speaker_id(profile)
        provider_audio_format = audio_format
        provider_sample_rate = sample_rate
        if output_mode == "tencentAudioDrive":
            provider_audio_format = "wav"
            provider_sample_rate = TencentAudioDrivePCMAdapter.sample_rate
        provider_call_started = time.monotonic()
        try:
            result = provider.synthesize(
                text=text,
                user_id=user_id,
                voice_profile_id=provider_speaker_id,
                audio_format=provider_audio_format,
                sample_rate=provider_sample_rate,
                speech_rate=speech_rate,
                loudness_rate=loudness_rate,
            )
        except ValueError as exc:
            provider_error = exc

    if provider_error is not None:
        _record_provider_cost_attempt(
            request,
            provider="volcengineVoiceClone",
            capability="voiceCloneSynthesis",
            unit_type="character",
            units=len(text),
            state="failed",
            reason="providerCallFailed",
            started_at=provider_call_started,
            provider_request_key=getattr(provider_error, "provider_request_id", None),
        )
        raise _voice_synthesis_provider_failure_error(
            code="voice_synthesis_provider_failed",
            request_id=str(getattr(provider_error, "provider_request_id", "") or ""),
            log_id=str(getattr(provider_error, "provider_log_id", "") or ""),
        ) from provider_error

    if not isinstance(result, dict):
        _record_provider_cost_attempt(
            request,
            provider="volcengineVoiceClone",
            capability="voiceCloneSynthesis",
            unit_type="character",
            units=len(text),
            state="failed",
            reason="providerResponseInvalid",
            started_at=provider_call_started,
        )
        raise _voice_synthesis_provider_failure_error(
            code="voice_synthesis_provider_invalid_response",
        )
    provider_audio_base64 = str(result.get("audioBase64") or "").strip()
    provider_audio_format = str(result.get("audioFormat") or "").strip()
    if not provider_audio_base64 or not provider_audio_format:
        _record_provider_cost_attempt(
            request,
            provider="volcengineVoiceClone",
            capability="voiceCloneSynthesis",
            unit_type="character",
            units=len(text),
            state="failed",
            reason="providerResponseInvalid",
            started_at=provider_call_started,
        )
        raise _voice_synthesis_provider_failure_error(
            code="voice_synthesis_provider_invalid_response",
            request_id=str(result.get("providerRequestId") or ""),
            log_id=str(result.get("providerLogId") or ""),
        )
    provider_request_id = str(result.get("providerRequestId") or "").strip()
    provider_result_profile_id = str(result.get("voiceProfileId") or "").strip()
    if provider_result_profile_id and provider_result_profile_id != provider_speaker_id:
        _record_provider_cost_attempt(
            request,
            provider="volcengineVoiceClone",
            capability="voiceCloneSynthesis",
            unit_type="character",
            units=len(text),
            state="failed",
            reason="providerProfileBindingMismatch",
            started_at=provider_call_started,
            provider_request_key=provider_request_id or None,
        )
        raise _voice_synthesis_provider_failure_error(
            code="voice_synthesis_provider_profile_mismatch",
            request_id=provider_request_id,
            log_id=str(result.get("providerLogId") or ""),
        )
    _record_provider_cost_attempt(
        request,
        provider="volcengineVoiceClone",
        capability="voiceCloneSynthesis",
        unit_type="character",
        units=len(text),
        state="succeeded",
        reason="providerUsageObserved",
        started_at=provider_call_started,
        provider_request_key=provider_request_id or None,
    )
    audio_payload = {
        "encoding": "base64",
        "format": provider_audio_format,
        "data": provider_audio_base64,
        "byteCount": int(result.get("byteCount") or 0),
    }
    if output_mode == "tencentAudioDrive":
        try:
            audio_payload = TencentAudioDrivePCMAdapter().adapt(
                audio_base64=provider_audio_base64,
                audio_format=provider_audio_format,
            )
        except ValueError as exc:
            raise _voice_synthesis_provider_failure_error(
                code="voice_synthesis_audio_drive_conversion_failed",
                request_id=provider_request_id,
                log_id=str(result.get("providerLogId") or ""),
            ) from exc

    response = {
        "status": "synthesized",
        "voiceProfileId": voice_profile_id,
        "providerMode": result["providerMode"],
        "providerBindingMode": str(profile.get("providerBindingMode") or (
            "legacyDirectProviderId" if voice_profile_id.startswith("S_") else "customSpeakerId"
        )),
        "visemeTimeline": result.get("visemeTimeline"),
        "audio": audio_payload,
        "requestPurpose": request_purpose,
    }
    if request_purpose == VOICE_CLONE_QUALITY_PREVIEW_PURPOSE:
        receipt_profile, receipt = _issue_voice_profile_quality_preview_receipt(profile)
        store.save_voice_profile(user_id, receipt_profile)
        response["qualityPreviewReceiptId"] = receipt["id"]
        response["qualityPreviewExpiresAt"] = receipt["expiresAt"]
    provider_log_id = str(result.get("providerLogId") or "").strip()
    if provider_request_id:
        response["providerRequestIdHash"] = _provider_reference_hash(provider_request_id)
    if provider_log_id:
        response["providerLogIdHash"] = _provider_reference_hash(provider_log_id)
    if output_mode != "default":
        response["outputMode"] = output_mode
    if synthesis_binding is not None:
        response["synthesisBinding"] = synthesis_binding
    return response


@app.delete("/voice/profiles/{user_id}/{voice_profile_id}")
def delete_voice_profile(request: Request, user_id: str, voice_profile_id: str) -> Dict[str, Any]:
    user_id = _principal_path_owner(request, user_id)
    with store.auth_user_operation(user_id):
        profile = store.get_voice_profile(user_id, voice_profile_id)
        if profile is None:
            raise HTTPException(status_code=404, detail="voice profile not found")
        deleted = _request_voice_profile_deletion(profile)
        slot_update = _update_voice_clone_slot(voice_profile_id, "deleted")
        if slot_update is not None:
            deleted["providerSlotState"] = str(slot_update.get("status") or "retired")
        saved = store.save_voice_profile(user_id, deleted)
        if not _voice_profile_deletion_effect_is_persisted(saved):
            accepted_effect = enqueue_voice_profile_deletion_effect(
                store=store,
                user_id=user_id,
                profile=saved,
                authority_epoch=_voice_profile_deletion_authority_epoch(user_id),
            )
            with_effect_receipt = dict(saved)
            with_effect_receipt["providerEffectReceipt"] = accepted_effect.public_receipt(
                recorded_at=datetime.now(timezone.utc).isoformat()
            )
            saved = store.save_voice_profile(user_id, with_effect_receipt)
    return {"status": "deletionPending", "profile": _voice_clone_public_profile(saved)}


@app.post("/tts")
def tts(request: Request, payload: Dict[str, Any], dryRun: bool = False) -> Dict[str, Any]:
    user_id, payload = _principal_owned_payload(request, payload)
    text = str(payload.get("text") or "").strip()
    voice_type = payload.get("voiceType")
    encoding = str(payload.get("encoding") or "wav")
    speed_ratio = float(payload.get("speedRatio") or 1.0)
    proxy = VolcTTSProxy(settings)
    provider_call_started = time.monotonic()
    provider_call_succeeded = False
    try:
        if not dryRun:
            result = proxy.request_tts(
                text=text,
                user_id=user_id,
                voice_type=voice_type,
                encoding=encoding,
                speed_ratio=speed_ratio,
            )
            provider_call_succeeded = True
            _record_provider_cost_attempt(
                request,
                provider="volcengine",
                capability="legacyTts",
                unit_type="character",
                units=len(text),
                state="succeeded",
                reason="providerUsageObserved",
                started_at=provider_call_started,
                provider_request_key=str(result.get("reqid") or "").strip() or None,
            )
            public_payload = _provider_public_payload(result)
        else:
            dry_run_report = proxy.dry_run_report(
                text=text,
                user_id=user_id,
                voice_type=voice_type,
                encoding=encoding,
                speed_ratio=speed_ratio,
            )
    except ValueError as exc:
        if not dryRun and not provider_call_succeeded:
            _record_provider_cost_attempt(
                request,
                provider="volcengine",
                capability="legacyTts",
                unit_type="character",
                units=len(text),
                state="failed",
                reason="providerCallFailed",
                started_at=provider_call_started,
            )
        raise HTTPException(
            status_code=400,
            detail=provider_error_detail(
                code="ttsRequestInvalid",
                provider="volcengine",
                capability="legacyTts",
                retryable=False,
                configured=bool(settings.volcengine_api_key and settings.volcengine_voice_type),
            ),
        ) from exc

    if not dryRun:
        return public_payload

    return {
        "provider": "volcengine",
        "capability": "legacyTts",
        "dryRun": dry_run_report,
        "note": "dryRun=true returns allowlisted metadata without calling the provider.",
    }


@app.get("/maps/district")
def amap_district(request: Request, keyword: str, dryRun: bool = False) -> Dict[str, Any]:
    provider_call_started = time.monotonic()
    try:
        proxy = AMapDistrictProxy(settings)
        if not dryRun:
            result = proxy.request_district(keyword=keyword)
            _record_provider_cost_attempt(
                request,
                provider="amap",
                capability="districtLookup",
                unit_type="request",
                units=1,
                state="succeeded",
                reason="providerUsageObserved",
                started_at=provider_call_started,
            )
            return result
        dry_run_report = proxy.dry_run_report(keyword=keyword)
    except ValueError as exc:
        if not dryRun:
            _record_provider_cost_attempt(
                request,
                provider="amap",
                capability="districtLookup",
                unit_type="request",
                units=1,
                state="failed",
                reason="providerCallFailed",
                started_at=provider_call_started,
            )
        raise HTTPException(
            status_code=400,
            detail=provider_error_detail(
                code="districtLookupRequestInvalid",
                provider="amap",
                capability="districtLookup",
                retryable=False,
                configured=bool(settings.amap_web_service_key),
            ),
        ) from exc
    return {
        "provider": "amap",
        "capability": "districtLookup",
        "dryRun": dry_run_report,
        "note": "dryRun=true returns allowlisted metadata without calling the provider.",
    }


@app.post("/kb/sync")
def sync_kb(request: Request, payload: Dict[str, Any]) -> Dict[str, Any]:
    user_id, payload = _principal_owned_payload(request, payload)
    graph = payload.get("graph") or {}
    has_base_revision = payload.get("baseRevision") is not None
    base_revision = payload.get("baseRevision")
    operation_id = str(payload.get("operationId") or "").strip()
    has_client_operation_id = bool(operation_id)
    if not isinstance(graph, dict):
        raise HTTPException(status_code=400, detail="graph must be an object")
    if has_base_revision and (
        isinstance(base_revision, bool)
        or not isinstance(base_revision, int)
        or base_revision < 0
    ):
        raise HTTPException(status_code=400, detail="baseRevision must be a non-negative integer")
    if not operation_id:
        operation_id = f"legacy-sync-{secrets.token_hex(16)}"
    filtered = filter_syncable_graph(graph)
    compatibility_noop = False
    try:
        snapshot = store.apply_kb_mutation(
            user_id,
            filtered,
            operation_id=operation_id,
            base_revision=base_revision if has_base_revision else 0,
            operation_kind=KB_OPERATION_SYNC,
            operation_schema_version=1,
            operation_payload=filtered,
            allow_revision_noop=not has_base_revision,
            record_compatibility_noop_receipt=has_client_operation_id,
        )
    except KnowledgeOperationPayloadConflict as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "knowledgeOperationPayloadConflict",
                "operationId": operation_id,
            },
        ) from exc
    except KnowledgeRevisionConflict as exc:
        if has_base_revision:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "knowledgeRevisionConflict",
                    "expectedRevision": exc.expected_revision,
                    "currentRevision": exc.current_revision,
                },
            )
        current = store.get_kb_snapshot_record(user_id)
        if current is None:
            raise HTTPException(status_code=409, detail="knowledge snapshot changed during sync")
        snapshot = {
            **current,
            "operationId": operation_id,
            "duplicate": False,
        }
        compatibility_noop = True
    compatibility_noop = bool(snapshot.get("compatibilityNoOp", compatibility_noop))
    response_graph = snapshot["graph"]
    duplicate = bool(snapshot.get("duplicate"))
    response = {
        "status": "synced",
        "userId": user_id,
        "operationId": operation_id,
        "updatedAt": snapshot["updatedAt"],
        "revision": snapshot["revision"],
        "applied": not duplicate and not compatibility_noop,
        "duplicate": duplicate,
        "operationPayloadVerified": bool(snapshot.get("operationPayloadVerified")),
        "compatibilityNoOp": compatibility_noop,
        "counts": {
            "people": len(response_graph.get("people", [])),
            "places": len(response_graph.get("places", [])),
            "events": len(response_graph.get("events", [])),
            "facts": len(response_graph.get("facts", [])),
        },
    }
    if bool(snapshot.get("receiptCompacted")):
        response["receiptCompacted"] = True
        response["originalRevision"] = snapshot["originalRevision"]
    return response


@app.get("/kb/snapshot/{user_id}")
def kb_snapshot(request: Request, user_id: str) -> Dict[str, Any]:
    user_id = _principal_path_owner(request, user_id)
    snapshot = store.get_kb_snapshot_record(user_id)
    if snapshot is None:
        raise HTTPException(status_code=404, detail="snapshot not found")
    return {
        "userId": user_id,
        "graph": snapshot["graph"],
        "revision": snapshot["revision"],
        "updatedAt": snapshot["updatedAt"],
    }


@app.post("/kb/mutations")
def mutate_kb(request: Request, payload: Dict[str, Any]) -> Dict[str, Any]:
    user_id, payload = _principal_owned_payload(request, payload)
    operation_id = str(payload.get("operationId") or "").strip()
    base_revision = payload.get("baseRevision")
    mutation_schema_version = payload.get("mutationSchemaVersion", 1)
    if not operation_id:
        raise HTTPException(status_code=400, detail="operationId is required")
    if (
        isinstance(mutation_schema_version, bool)
        or not isinstance(mutation_schema_version, int)
        or mutation_schema_version not in (1, 2)
    ):
        raise HTTPException(status_code=400, detail="mutationSchemaVersion must be 1 or 2")
    if base_revision is not None and (
        isinstance(base_revision, bool)
        or not isinstance(base_revision, int)
        or base_revision < 0
    ):
        raise HTTPException(status_code=400, detail="baseRevision must be a non-negative integer")

    mutation = None
    if mutation_schema_version == 2:
        mutation = {
            "upserts": payload.get("upserts", {}),
            "tombstones": payload.get("tombstones", []),
        }
        graph = None
    else:
        graph = payload.get("graph")
        if not isinstance(graph, dict):
            raise HTTPException(status_code=400, detail="graph must be an object")
        graph = filter_syncable_graph(graph)

    try:
        result = store.apply_kb_mutation(
            user_id,
            graph,
            operation_id=operation_id,
            base_revision=base_revision,
            mutation=mutation,
            operation_kind=KB_OPERATION_MUTATION,
            operation_schema_version=mutation_schema_version,
        )
    except KnowledgeOperationPayloadConflict as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "knowledgeOperationPayloadConflict",
                "operationId": operation_id,
            },
        ) from exc
    except KnowledgeRevisionConflict as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "knowledgeRevisionConflict",
                "expectedRevision": exc.expected_revision,
                "currentRevision": exc.current_revision,
            },
        )
    except KnowledgeMutationValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    response = {
        "status": "duplicate" if result["duplicate"] else "applied",
        "userId": user_id,
        "operationId": operation_id,
        "revision": result["revision"],
        "updatedAt": result["updatedAt"],
        "duplicate": result["duplicate"],
        "operationPayloadVerified": bool(result.get("operationPayloadVerified")),
    }
    if result.get("mutationSchemaVersion") == 2:
        response.update(
            {
                "graph": result["graph"],
                "mutationSchemaVersion": 2,
                "mutation": result["mutation"],
            }
        )
    if bool(result.get("receiptCompacted")):
        response["receiptCompacted"] = True
        response["originalRevision"] = result["originalRevision"]
    return response


@app.post("/kb/governance/actions")
def govern_kb(request: Request, payload: Dict[str, Any]) -> Dict[str, Any]:
    user_id, payload = _principal_owned_payload(request, payload)
    governance_schema_version = payload.get("governanceSchemaVersion")
    operation_id = str(payload.get("operationId") or "").strip()
    base_revision = payload.get("baseRevision")
    if (
        isinstance(governance_schema_version, bool)
        or not isinstance(governance_schema_version, int)
        or governance_schema_version != GOVERNANCE_SCHEMA_VERSION
    ):
        raise HTTPException(status_code=400, detail="governanceSchemaVersion must be 1")
    if not operation_id:
        raise HTTPException(status_code=400, detail="operationId is required")
    if isinstance(base_revision, bool) or not isinstance(base_revision, int) or base_revision < 0:
        raise HTTPException(
            status_code=400,
            detail="baseRevision is required and must be a non-negative integer",
        )

    try:
        normalized_action = normalize_knowledge_governance_action(payload.get("action"))
        result = store.get_kb_operation_replay(
            user_id,
            operation_id,
            operation_kind=KB_OPERATION_GOVERNANCE,
            operation_schema_version=governance_schema_version,
            operation_payload=normalized_action,
        )
        if result is None:
            snapshot = store.get_kb_snapshot_record(user_id)
            governance = build_knowledge_governance_mutation(
                user_id=user_id,
                operation_id=operation_id,
                base_revision=base_revision,
                action=normalized_action,
                snapshot=snapshot,
            )
            result = store.apply_kb_mutation(
                user_id,
                None,
                operation_id=operation_id,
                base_revision=base_revision,
                mutation={
                    "upserts": governance["upserts"],
                    "tombstones": governance["tombstones"],
                },
                operation_kind=KB_OPERATION_GOVERNANCE,
                operation_schema_version=governance_schema_version,
                operation_payload=normalized_action,
                receipt_governance_summary=governance["summary"],
            )
    except KnowledgeGovernanceNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except (KnowledgeGovernanceValidationError, KnowledgeMutationValidationError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except KnowledgeRevisionConflict as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "knowledgeRevisionConflict",
                "expectedRevision": exc.expected_revision,
                "currentRevision": exc.current_revision,
            },
        )
    except KnowledgeOperationPayloadConflict as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "knowledgeOperationPayloadConflict",
                "operationId": operation_id,
            },
        ) from exc

    summary = result.get("governanceSummary") or summarize_knowledge_governance_mutation(
        result.get("mutation"),
        operation_id=operation_id,
    )
    if summary is None:
        raise HTTPException(
            status_code=409,
            detail={"code": "knowledgeGovernanceOperationConflict"},
        )
    response = {
        "governanceSchemaVersion": GOVERNANCE_SCHEMA_VERSION,
        "mutationSchemaVersion": 2,
        "status": "duplicate" if result["duplicate"] else "applied",
        "userId": user_id,
        "operationId": operation_id,
        "revision": result["revision"],
        "updatedAt": result["updatedAt"],
        "duplicate": result["duplicate"],
        "operationPayloadVerified": bool(result.get("operationPayloadVerified")),
        "graph": result["graph"],
        "mutation": result["mutation"],
        "summary": summary,
    }
    if bool(result.get("receiptCompacted")):
        response["receiptCompacted"] = True
        response["originalRevision"] = result["originalRevision"]
    return response


@app.get("/kb/changes/{user_id}")
def kb_changes(
    request: Request,
    user_id: str,
    sinceRevision: int = 0,
    targetRevision: Optional[int] = None,
    limit: Optional[int] = None,
) -> Dict[str, Any]:
    user_id = _principal_path_owner(request, user_id)
    if sinceRevision < 0:
        raise HTTPException(status_code=400, detail="sinceRevision must be non-negative")
    if limit is not None and (limit < 1 or limit > 100):
        raise HTTPException(status_code=400, detail="limit must be between 1 and 100")
    if targetRevision is not None and (
        targetRevision < 0 or sinceRevision > targetRevision
    ):
        raise HTTPException(
            status_code=400,
            detail="revisions must satisfy 0 <= sinceRevision <= targetRevision",
        )

    page = store.get_kb_change_page(
        user_id,
        sinceRevision,
        through_revision=targetRevision if limit is not None else None,
        limit=limit,
    )
    current_revision = int(page["currentRevision"])
    if targetRevision is not None and targetRevision > current_revision:
        raise HTTPException(
            status_code=400,
            detail="targetRevision must not exceed current revision",
        )
    minimum_since_revision = int(page["minimumSinceRevision"])
    if sinceRevision < minimum_since_revision:
        raise HTTPException(
            status_code=410,
            detail={
                "code": "knowledgeChangeFeedCompacted",
                "message": "requested revision is no longer retained",
                "userId": user_id,
                "sinceRevision": sinceRevision,
                "minimumSinceRevision": minimum_since_revision,
                "currentRevision": current_revision,
                "snapshotRevision": current_revision,
            },
        )

    if limit is None:
        return {
            "userId": user_id,
            "sinceRevision": sinceRevision,
            "currentRevision": current_revision,
            "changes": page["changes"],
        }

    target_revision = current_revision if targetRevision is None else targetRevision
    if not 0 <= sinceRevision <= target_revision <= current_revision:
        raise HTTPException(
            status_code=400,
            detail="revisions must satisfy 0 <= sinceRevision <= targetRevision <= current revision",
        )

    changes = page["changes"]
    next_since_revision = (
        int(changes[-1]["revision"])
        if changes
        else sinceRevision
    )
    has_more = next_since_revision < target_revision
    if has_more and not changes:
        raise HTTPException(status_code=500, detail="knowledge change feed has a revision gap")

    return {
        "userId": user_id,
        "sinceRevision": sinceRevision,
        "currentRevision": target_revision,
        "targetRevision": target_revision,
        "nextSinceRevision": next_since_revision,
        "hasMore": has_more,
        "pageLimit": limit,
        "changes": changes,
    }


@app.get("/kb/source-ref-audit/{user_id}")
def kb_source_ref_audit(request: Request, user_id: str) -> Dict[str, Any]:
    user_id = _principal_path_owner(request, user_id)
    return {
        "userId": user_id,
        **audit_knowledge_source_refs(store.get_kb_snapshot_record(user_id)),
    }


@app.post("/kb/extract")
def extract_kb(request: Request, payload: Dict[str, Any], dryRun: bool = False) -> Dict[str, Any]:
    user_id, payload = _principal_owned_payload(request, payload)
    try:
        extraction_input = normalize_knowledge_extraction_input(payload)
    except KnowledgeExtractionValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    existing_summary = str(payload.get("existingSummary") or "").strip()

    try:
        safe_context = sanitize_knowledge_extraction_context(
            sanitize_knowledge_extraction_payload(payload)
        )
    except ValueError as exc:
        raise HTTPException(status_code=403, detail=str(exc))

    proxy = DeepSeekKnowledgeExtractionProxy(settings)
    provider_call_started = time.monotonic()
    provider_call_succeeded = False
    try:
        if not dryRun:
            extraction = proxy.request_extraction(
                transcript=extraction_input.transcript,
                existing_summary=existing_summary,
                turns=extraction_input.turns,
                source_policy=extraction_input.source_policy,
            )
            provider_call_succeeded = True
            _record_provider_cost_attempt(
                request,
                provider="deepseek",
                capability="kbExtract",
                unit_type="request",
                units=1,
                state="succeeded",
                reason="providerUsageObserved",
                started_at=provider_call_started,
            )
            extraction, evidence_policy = filter_extraction_by_evidence(
                extraction,
                extraction_input,
            )
            response = {
                "provider": "deepseek",
                "capability": "kbExtract",
                "userId": user_id,
                "extraction": extraction,
                "evidencePolicy": evidence_policy,
                "context": safe_context,
            }
            if extraction_input.schema_version == 2:
                response["extractionSchemaVersion"] = 2
                try:
                    response["mutationProposal"] = build_knowledge_mutation_proposal(
                        user_id=user_id,
                        persona_scope=payload.get("personaScope", "personal"),
                        digital_human_id=payload.get("digitalHumanId"),
                        extraction=extraction,
                        safe_context=safe_context,
                        snapshot=store.get_kb_snapshot_record(user_id),
                    )
                except KnowledgeProposalValidationError as exc:
                    raise HTTPException(status_code=400, detail=str(exc))
            return response
        dry_run_report = proxy.dry_run_report(
            transcript=extraction_input.transcript,
            existing_summary=existing_summary,
            turns=extraction_input.turns,
            source_policy=extraction_input.source_policy,
        )
    except ValueError as exc:
        if not dryRun and not provider_call_succeeded:
            _record_provider_cost_attempt(
                request,
                provider="deepseek",
                capability="kbExtract",
                unit_type="request",
                units=1,
                state="failed",
                reason="providerCallFailed",
                started_at=provider_call_started,
            )
        configured = bool(settings.deepseek_api_key)
        raise HTTPException(
            status_code=503 if not configured else 502,
            detail=provider_error_detail(
                code=(
                    "knowledgeExtractionProviderNotConfigured"
                    if not configured
                    else "knowledgeExtractionProviderFailed"
                ),
                provider="deepseek",
                capability="kbExtract",
                retryable=configured,
                configured=configured,
            ),
        ) from exc
    except Exception as exc:
        if not dryRun and not provider_call_succeeded:
            _record_provider_cost_attempt(
                request,
                provider="deepseek",
                capability="kbExtract",
                unit_type="request",
                units=1,
                state="failed",
                reason="providerCallFailed",
                started_at=provider_call_started,
            )
        raise HTTPException(
            status_code=502,
            detail=provider_error_detail(
                code="knowledgeExtractionProviderFailed",
                provider="deepseek",
                capability="kbExtract",
                retryable=True,
                configured=bool(settings.deepseek_api_key),
            ),
        ) from exc

    response = {
        "provider": "deepseek",
        "capability": "kbExtract",
        "dryRun": dry_run_report,
        "evidencePolicy": empty_evidence_policy(extraction_input),
        "note": "dryRun=true returns allowlisted metadata without calling the provider.",
    }
    if extraction_input.schema_version == 2:
        response["extractionSchemaVersion"] = 2
    return response


@app.post("/memories")
def create_memory(request: Request, payload: Dict[str, Any]) -> Dict[str, Any]:
    user_id, payload = _principal_owned_payload(request, payload)
    return {"memory": store.add_memory(user_id, payload)}


@app.get("/memories/{user_id}")
def list_memories(request: Request, user_id: str) -> Dict[str, Any]:
    user_id = _principal_path_owner(request, user_id)
    return {"userId": user_id, "memories": store.list_memories(user_id)}


@app.post("/archive/photos")
def create_archive_photo(request: Request, payload: Dict[str, Any]) -> Dict[str, Any]:
    user_id, payload = _principal_owned_payload(
        request,
        payload,
        aliases=("ownerId", "ownerUserId", "uploadedByUserId", "uploaderUserId"),
    )
    try:
        safe_payload = sanitize_archive_item_payload(payload)
    except ValueError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    try:
        item = store.add_archive_item(user_id, safe_payload)
    except ArchiveItemOwnershipConflict:
        raise HTTPException(
            status_code=409,
            detail={"code": "archiveItemOwnershipConflict"},
        )
    return {"status": "queued", "item": item}


@app.post("/archive/items")
def create_archive_item(request: Request, payload: Dict[str, Any]) -> Dict[str, Any]:
    user_id, payload = _principal_owned_payload(
        request,
        payload,
        aliases=("ownerId", "ownerUserId", "uploadedByUserId", "uploaderUserId"),
    )
    retired = _legacy_archive_v2_authority_retirement(
        owner_user_id=user_id,
        payload=payload,
    )
    if retired is not None:
        raise HTTPException(status_code=409, detail=retired)
    try:
        safe_payload = sanitize_archive_item_payload(payload)
    except ValueError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    try:
        item = store.add_archive_item(user_id, safe_payload)
    except ArchiveItemOwnershipConflict:
        raise HTTPException(
            status_code=409,
            detail={"code": "archiveItemOwnershipConflict"},
        )
    shadow = ArchiveOwnerTruthCompatibilityFacade(store).shadow_archive_item(
        owner_subject_id=user_id,
        item=item,
    )
    return {
        "status": "saved",
        "item": item,
        "ownerTruthShadow": shadow.public_contract(),
    }


@app.post("/archive/media/upload-intent")
def archive_media_upload_intent(request: Request, payload: Dict[str, Any]) -> Dict[str, Any]:
    _, payload = _principal_owned_payload(
        request,
        payload,
        aliases=("ownerId", "ownerUserId", "uploadedByUserId", "uploaderUserId"),
    )
    return {
        "status": "mock_ready",
        "uploadIntent": _archive_media_upload_intent_payload(payload),
    }


@app.get("/archive/items/{user_id}")
def list_archive_items(request: Request, user_id: str) -> Dict[str, Any]:
    user_id = _principal_path_owner(request, user_id)
    return {"userId": user_id, "items": store.list_archive_items(user_id)}


@app.get("/archive/time-letters/{owner_user_id}/{item_id}/detail")
def get_time_letter_detail(
    request: Request,
    owner_user_id: str,
    item_id: str,
    viewerUserId: str,
    now: Optional[str] = None,
) -> Dict[str, Any]:
    _require_user_principal_identity(
        request,
        viewerUserId,
        "authenticated user does not match timeLetter viewer",
    )
    # `now` remains a tolerated compatibility query only; client clocks never
    # participate in the server-authoritative opening decision.
    _ = now
    now_iso = datetime.now(timezone.utc).isoformat()
    try:
        return time_letter_detail_for_viewer(
            store=store,
            owner_user_id=owner_user_id,
            item_id=item_id,
            viewer_user_id=viewerUserId,
            now_iso=now_iso,
            record_access_receipt=False,
        )
    except TimeLetterAccessError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@app.delete("/archive/items/{user_id}/{item_id}")
def delete_archive_item(
    request: Request,
    user_id: str,
    item_id: str,
    operationId: Optional[str] = None,
    expectedVersion: Optional[int] = None,
) -> Dict[str, Any]:
    user_id = _principal_path_owner(request, user_id)
    operation_id = str(operationId or "").strip() or f"archive-delete-{secrets.token_hex(16)}"
    snapshot = store.get_kb_snapshot_record(user_id)
    base_revision = int((snapshot or {}).get("revision") or 0)
    decided_at = datetime.now(timezone.utc).isoformat()
    governance = None
    try:
        governance = build_knowledge_governance_mutation(
            user_id=user_id,
            operation_id=operation_id,
            base_revision=base_revision,
            action={
                "kind": "deleteSource",
                "sourceRef": {"kind": "memoryArchiveItem", "id": item_id},
                "decidedAt": decided_at,
            },
            snapshot=snapshot,
        )
    except KnowledgeGovernanceNotFound:
        governance = None
    except KnowledgeGovernanceValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    mutation = None
    if governance is not None:
        mutation = {
            "upserts": governance["upserts"],
            "tombstones": governance["tombstones"],
        }
    try:
        result = store.delete_archive_item_with_kb_mutation(
            user_id,
            item_id,
            operation_id=operation_id,
            base_revision=base_revision,
            mutation=mutation,
            governance_summary=None if governance is None else governance["summary"],
            expected_version=expectedVersion,
        )
    except ArchiveItemNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ArchiveItemDeletionForbidden as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except ResourceVersionConflict as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "resourceVersionConflict",
                "expectedVersion": exc.expected_version,
                "currentVersion": exc.current_version,
            },
        )
    except KnowledgeRevisionConflict as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "knowledgeRevisionConflict",
                "expectedRevision": exc.expected_revision,
                "currentRevision": exc.current_revision,
            },
        )
    except KnowledgeMutationValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except KnowledgeOperationPayloadConflict as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "knowledgeOperationPayloadConflict",
                "operationId": operation_id,
            },
        ) from exc

    summary = None if governance is None else governance["summary"]
    if result["duplicate"]:
        summary = result.get("governanceSummary") or summarize_knowledge_governance_mutation(
            result.get("mutation"),
            operation_id=operation_id,
        ) or summary
        if (
            summary is None
            and result.get("mutation") is not None
            and not bool(result.get("receiptCompacted"))
        ):
            raise HTTPException(
                status_code=409,
                detail={"code": "knowledgeGovernanceOperationConflict"},
            )
    response = {
        "status": "duplicate" if result["duplicate"] else "deleted",
        "id": item_id,
        "item": result["item"],
        "operationPayloadVerified": bool(result.get("operationPayloadVerified")),
        "cascade": {
            "action": "deleteSource",
            "operationId": operation_id,
            "revision": result["revision"],
            "duplicate": result["duplicate"],
            "affectedEntityCount": int((summary or {}).get("affectedEntityCount") or 0),
            "sourceMatched": summary is not None,
        },
    }
    if bool(result.get("receiptCompacted")):
        response["receiptCompacted"] = True
        response["originalRevision"] = result["originalRevision"]
    return response


@app.post("/archive/image-analysis")
def archive_image_analysis(request: Request, payload: Dict[str, Any], dryRun: bool = False) -> Dict[str, Any]:
    user_id, payload = _principal_owned_payload(
        request,
        payload,
        aliases=("ownerId", "ownerUserId", "uploadedByUserId", "uploaderUserId"),
    )
    image_base64 = str(payload.get("imageBase64") or "").strip()
    if not image_base64:
        raise HTTPException(status_code=400, detail="imageBase64 is required")
    archive_item_id = str(payload.get("archiveItemId") or "").strip()
    if not archive_item_id:
        raise HTTPException(status_code=400, detail="archiveItemId is required")

    try:
        safe_context = sanitize_image_analysis_payload(payload)
    except ValueError as exc:
        raise HTTPException(status_code=403, detail=str(exc))

    provider = ArchiveImageAnalysisProviderFactory(settings).make()
    provider_call_started = time.monotonic()
    try:
        if not dryRun:
            result = provider.request_analysis(image_base64=image_base64)
            _record_provider_cost_attempt(
                request,
                provider="deepseekTextOnly",
                capability="archiveImageAnalysis",
                unit_type="image",
                units=1,
                state="succeeded",
                reason="providerUsageObserved",
                started_at=provider_call_started,
            )
            return result
        dry_run_report = provider.dry_run_report(image_base64=image_base64)
    except ValueError as exc:
        if not dryRun:
            _record_provider_cost_attempt(
                request,
                provider="deepseekTextOnly",
                capability="archiveImageAnalysis",
                unit_type="image",
                units=1,
                state="failed",
                reason="providerCallFailed",
                started_at=provider_call_started,
            )
        if not dryRun:
            return provider.failure_contract(
                provider_error_code="providerUnavailable",
            )
        raise HTTPException(
            status_code=502,
            detail=provider_error_detail(
                code="archiveImageAnalysisProviderFailed",
                provider=provider.provider_id,
                capability="archiveImageAnalysis",
                retryable=True,
                configured=bool(provider.enabled),
            ),
        ) from exc
    except Exception as exc:
        if not dryRun:
            _record_provider_cost_attempt(
                request,
                provider="deepseekTextOnly",
                capability="archiveImageAnalysis",
                unit_type="image",
                units=1,
                state="failed",
                reason="providerCallFailed",
                started_at=provider_call_started,
            )
        if not dryRun:
            return provider.failure_contract(
                provider_error_code="providerUnavailable",
            )
        raise HTTPException(
            status_code=502,
            detail=provider_error_detail(
                code="archiveImageAnalysisProviderFailed",
                provider=provider.provider_id,
                capability="archiveImageAnalysis",
                retryable=True,
                configured=bool(provider.enabled),
            ),
        ) from exc

    return {
        "provider": provider.provider_id,
        "capability": provider.public_capability(),
        "dryRun": dry_run_report,
        "responseContract": provider.response_contract(),
        "note": "dryRun=true returns allowlisted metadata without calling the provider.",
    }


@app.post("/mailbox/letters")
def create_mailbox_letter(payload: Dict[str, Any]) -> Dict[str, Any]:
    user_id = str(payload.get("userId") or "").strip()
    if not user_id:
        raise HTTPException(status_code=400, detail="userId is required")
    try:
        safe_payload = sanitize_mailbox_letter_payload(payload)
    except ValueError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    item = store.add_mailbox_letter(user_id, safe_payload)
    return {"status": "saved", "item": item}


@app.get("/mailbox/letters/{user_id}")
def list_mailbox_letters(request: Request, user_id: str) -> Dict[str, Any]:
    user_id = _principal_path_owner(request, user_id)
    return {"userId": user_id, "items": store.list_mailbox_letters(user_id)}


@app.post("/mailbox/letters/{user_id}/{letter_id}/read")
def mark_mailbox_letter_read(
    request: Request,
    user_id: str,
    letter_id: str,
    payload: Dict[str, Any],
) -> Dict[str, Any]:
    user_id = _principal_path_owner(request, user_id)
    read_at = str(payload.get("readAt") or datetime.now(timezone.utc).isoformat()).strip()
    _parse_iso_datetime(read_at, "readAt")
    item = store.mark_mailbox_letter_read(user_id, letter_id, read_at)
    if item is None:
        raise HTTPException(status_code=404, detail="mailbox letter not found")
    return {"status": "read", "item": item}


@app.post("/mailbox/letters/{user_id}/{letter_id}/archive")
def archive_mailbox_letter(
    request: Request,
    user_id: str,
    letter_id: str,
    payload: Dict[str, Any],
) -> Dict[str, Any]:
    user_id = _principal_path_owner(request, user_id)
    archived_at = str(payload.get("archivedAt") or datetime.now(timezone.utc).isoformat()).strip()
    _parse_iso_datetime(archived_at, "archivedAt")
    item = store.archive_mailbox_letter(user_id, letter_id, archived_at)
    if item is None:
        raise HTTPException(status_code=404, detail="mailbox letter not found")
    return {"status": "archived", "item": item}


def _in_app_message_center_service() -> InAppMessageCenterService:
    repository_factory = getattr(store, "in_app_message_center_repository", None)
    if not callable(repository_factory):
        raise HTTPException(status_code=503, detail="in-app message center is unavailable")
    return InAppMessageCenterService(repository_factory())


def _in_app_message_command_id(payload: Mapping[str, Any]) -> str:
    command_id = str(payload.get("commandId") or "").strip()
    if not command_id:
        raise HTTPException(status_code=400, detail="commandId is required")
    return command_id


def _in_app_message_command_payload(result: Any) -> Dict[str, Any]:
    return {
        "schemaVersion": IN_APP_MESSAGE_CENTER_SCHEMA_VERSION,
        "status": result.command_kind.value,
        "commandId": result.command_id,
        "outcome": result.outcome,
        "affectedCount": result.affected_count,
        "unreadCount": result.unread_count,
    }


def _raise_in_app_message_error(exc: InAppMessageCenterError) -> None:
    if isinstance(exc, InAppMessageCenterNotFound):
        raise HTTPException(status_code=404, detail="message not found") from exc
    if isinstance(exc, InAppMessageCenterCommandConflict):
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/v2/in-app-messages/{user_id}")
def list_in_app_messages(
    request: Request,
    user_id: str,
    limit: int = Query(default=50, ge=1, le=100),
    cursor: Optional[str] = Query(default=None),
) -> Dict[str, Any]:
    user_id = _principal_path_owner(request, user_id)
    try:
        page = _in_app_message_center_service().list_messages(
            user_id,
            limit=limit,
            cursor=cursor,
        )
    except InAppMessageCenterError as exc:
        _raise_in_app_message_error(exc)
    return {
        "schemaVersion": IN_APP_MESSAGE_CENTER_SCHEMA_VERSION,
        "items": [item.public_payload() for item in page.messages],
        "unreadCount": page.unread_count,
        "nextCursor": page.next_cursor,
    }


@app.post("/v2/in-app-messages/{user_id}/{message_id}/read")
def mark_in_app_message_read(
    request: Request,
    user_id: str,
    message_id: str,
    payload: Dict[str, Any],
) -> Dict[str, Any]:
    user_id = _principal_path_owner(request, user_id)
    try:
        result = _in_app_message_center_service().mark_read(
            user_id,
            message_id,
            command_id=_in_app_message_command_id(payload),
            occurred_at=datetime.now(timezone.utc),
        )
    except InAppMessageCenterError as exc:
        _raise_in_app_message_error(exc)
    return _in_app_message_command_payload(result)


@app.post("/v2/in-app-messages/{user_id}/read-all")
def mark_all_in_app_messages_read(
    request: Request,
    user_id: str,
    payload: Dict[str, Any],
) -> Dict[str, Any]:
    user_id = _principal_path_owner(request, user_id)
    try:
        result = _in_app_message_center_service().mark_all_read(
            user_id,
            command_id=_in_app_message_command_id(payload),
            occurred_at=datetime.now(timezone.utc),
        )
    except InAppMessageCenterError as exc:
        _raise_in_app_message_error(exc)
    return _in_app_message_command_payload(result)


@app.post("/v2/in-app-messages/{user_id}/delete-read")
def delete_read_in_app_messages(
    request: Request,
    user_id: str,
    payload: Dict[str, Any],
) -> Dict[str, Any]:
    user_id = _principal_path_owner(request, user_id)
    try:
        result = _in_app_message_center_service().delete_read(
            user_id,
            command_id=_in_app_message_command_id(payload),
            occurred_at=datetime.now(timezone.utc),
        )
    except InAppMessageCenterError as exc:
        _raise_in_app_message_error(exc)
    return _in_app_message_command_payload(result)


_ALLOWED_ECHO_DELAYED_REPLY_TRIGGERS = {"tenRoundBaseline", "contentSignal"}
_ALLOWED_PUSH_PLATFORMS = {"ios"}
_ALLOWED_PUSH_ENVIRONMENTS = {"sandbox", "production"}
_DEVICE_TOKEN_PATTERN = re.compile(r"^[0-9a-fA-F]{16,256}$")


def _apns_configuration() -> APNSConfiguration:
    return APNSConfiguration(
        provider=settings.apns_delivery_provider,
        token_vault_provider=settings.apns_token_vault_provider,
        topic=settings.apns_topic,
        environment=settings.apns_environment,
        max_attempts=settings.apns_max_attempts,
        token_encryption_key_configured=bool(settings.apns_token_encryption_key),
        team_id=settings.apns_team_id,
        key_id=settings.apns_key_id,
        private_key_path=settings.apns_private_key_path,
        request_timeout_seconds=settings.apns_request_timeout_seconds,
        external_verified=settings.apns_external_verified,
    )


def _make_apns_delivery_service() -> Optional[APNSDeliveryService]:
    configuration = _apns_configuration()
    if not configuration.public_descriptor()["enabled"]:
        return None
    if configuration.provider == "fake":
        provider = FakeAPNSProvider()
    elif configuration.provider == "appleToken":
        private_key_path = Path(str(configuration.private_key_path or "")).expanduser()
        try:
            private_key_pem = private_key_path.read_bytes()
        except OSError as exc:
            raise APNSDeliveryError("apnsPrivateKeyUnavailable") from exc
        if not private_key_pem or len(private_key_pem) > 32 * 1024:
            raise APNSDeliveryError("apnsPrivateKeyInvalid")
        provider = AppleTokenAPNSProvider(
            team_id=str(configuration.team_id or ""),
            key_id=str(configuration.key_id or ""),
            private_key_pem=private_key_pem,
            timeout_seconds=configuration.request_timeout_seconds,
        )
    else:
        raise APNSDeliveryError("apnsProviderUnsupported")
    if configuration.token_vault_provider == "ephemeral":
        return APNSDeliveryService(
            configuration=configuration,
            token_vault=EphemeralAPNSTokenVault(),
            provider=provider,
        )
    if configuration.token_vault_provider == "postgresEncrypted":
        if not callable(getattr(store, "_fetchone", None)):
            raise APNSDeliveryError("apnsPostgresOutboxRequired")
        persistence = PostgresAPNSPersistence(store)
        return APNSDeliveryService(
            configuration=configuration,
            token_vault=EncryptedPostgresAPNSTokenVault(
                persistence=persistence,
                encryption_key=str(settings.apns_token_encryption_key or ""),
                key_version=settings.apns_token_encryption_key_version,
            ),
            provider=provider,
            repository=persistence,
            registration_repository=persistence,
        )
    raise APNSDeliveryError("apnsTokenVaultUnsupported")


def _sanitize_push_device_token_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    user_id = str(payload.get("userId") or "").strip()
    device_token = str(payload.get("deviceToken") or "").strip().replace(" ", "")
    platform = str(payload.get("platform") or "").strip().lower()
    environment = str(payload.get("environment") or "").strip().lower()
    device_id = str(payload.get("deviceId") or "").strip()
    requested_topic = str(payload.get("topic") or "").strip()

    if not user_id:
        raise HTTPException(status_code=400, detail="userId is required")
    if not device_token:
        raise HTTPException(status_code=400, detail="deviceToken is required")
    if _DEVICE_TOKEN_PATTERN.match(device_token) is None:
        raise HTTPException(status_code=400, detail="deviceToken is invalid")
    if platform not in _ALLOWED_PUSH_PLATFORMS:
        raise HTTPException(status_code=400, detail="unsupported push platform")
    if environment not in _ALLOWED_PUSH_ENVIRONMENTS:
        raise HTTPException(status_code=400, detail="unsupported push environment")
    if len(device_id) > 64:
        raise HTTPException(status_code=400, detail="deviceId is too long")

    try:
        apns_configuration = _apns_configuration()
    except APNSDeliveryError as exc:
        raise HTTPException(
            status_code=503,
            detail={"code": exc.code, "retryable": False},
        ) from exc

    expected_topic = str(apns_configuration.topic or "").strip()
    if expected_topic:
        if requested_topic and requested_topic != expected_topic:
            raise HTTPException(
                status_code=400,
                detail={"code": "apnsTopicMismatch", "retryable": False},
            )
        if environment != apns_configuration.environment:
            raise HTTPException(
                status_code=400,
                detail={"code": "apnsEnvironmentMismatch", "retryable": False},
            )
    elif requested_topic:
        raise HTTPException(
            status_code=409,
            detail={"code": "apnsTopicNotConfigured", "retryable": False},
        )

    token_hash = hashlib.sha256(device_token.lower().encode("utf-8")).hexdigest()
    device_token_id = f"push_{user_id}_{token_hash[:16]}"
    return {
        "id": device_token_id,
        "deviceTokenId": device_token_id,
        "userId": user_id,
        "platform": platform,
        "environment": environment,
        "topic": expected_topic or None,
        "deviceId": device_id or f"ios_{token_hash[:12]}",
        "deviceTokenHash": token_hash,
        "deviceTokenPreview": f"{device_token[:6].lower()}...{device_token[-4:].lower()}",
        "deliveryProviderState": "pending",
        "deliveryCapabilityState": (
            "qaOnly" if apns_configuration.public_descriptor()["enabled"] else "disabled"
        ),
        "deliveryCapabilityReason": apns_configuration.public_descriptor()["reason"],
        "containsRawToken": False,
    }


def _sanitize_echo_delayed_reply_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    requested_protocol = str(payload.get("deliveryProtocolVersion") or "").strip()
    if requested_protocol == ECHO_DELAYED_REPLY_SCHEMA_VERSION:
        # The typed V4 path is intentionally server-off until its worker and
        # Provider-effect gates are enabled. Do not silently reinterpret a V4
        # envelope as the legacy scheduled -> readyForProvider protocol.
        raise HTTPException(
            status_code=409,
            detail={
                "code": "echo_delayed_reply_v4_disabled",
                "message": "typed delayed reply completion is not enabled",
                "retryable": False,
            },
        )
    user_id = str(payload.get("userId") or "").strip()
    delayed_reply_id = str(payload.get("delayedReplyId") or "").strip()
    deliver_at = str(payload.get("deliverAt") or "").strip()
    trigger = str(payload.get("trigger") or "").strip()

    if not user_id:
        raise HTTPException(status_code=400, detail="userId is required")
    if not delayed_reply_id:
        raise HTTPException(status_code=400, detail="delayedReplyId is required")
    if not deliver_at:
        raise HTTPException(status_code=400, detail="deliverAt is required")

    try:
        minutes = int(payload.get("minutes"))
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="minutes is required") from exc
    if minutes < 1:
        raise HTTPException(status_code=400, detail="minutes must be positive")

    if trigger not in _ALLOWED_ECHO_DELAYED_REPLY_TRIGGERS:
        raise HTTPException(status_code=400, detail="unsupported delayed reply trigger")

    return {
        "id": delayed_reply_id,
        "delayedReplyId": delayed_reply_id,
        "userId": user_id,
        "deliverAt": deliver_at,
        "minutes": minutes,
        "trigger": trigger,
        "deliveryState": "scheduled",
        "pushProviderState": "pending",
        "containsRawTranscript": False,
        **({"deviceTokenId": str(payload.get("deviceTokenId")).strip()} if str(payload.get("deviceTokenId") or "").strip() else {}),
    }


def _echo_delayed_reply_field(item: Dict[str, Any], name: str) -> Any:
    metadata = item.get("metadata")
    if item.get(name) is not None:
        return item.get(name)
    return metadata.get(name) if isinstance(metadata, dict) else None


def _echo_delayed_reply_answer_read_contract(
    receipt: Dict[str, Any],
    *,
    user_id: str,
    delayed_reply_id: str,
) -> Dict[str, Any]:
    """Build the Owner-only result for a persisted V4 delayed reply Answer."""

    reply = receipt.get("reply")
    answer = receipt.get("answer")
    if not isinstance(reply, dict):
        raise HTTPException(
            status_code=404,
            detail={"code": "echo_delayed_reply_not_found", "retryable": False},
        )

    protocol = str(_echo_delayed_reply_field(reply, "deliveryProtocolVersion") or "").strip()
    state = str(_echo_delayed_reply_field(reply, "deliveryState") or "scheduled").strip()
    if protocol != ECHO_DELAYED_REPLY_SCHEMA_VERSION:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "echo_delayed_reply_answer_legacy_unavailable",
                "deliveryState": state,
                "retryable": False,
            },
        )
    if state != "completed":
        raise HTTPException(
            status_code=409,
            detail={
                "code": "echo_delayed_reply_answer_not_ready",
                "deliveryState": state,
                "retryable": state in {"scheduled", "ready", "generating", "unknown"},
            },
        )
    if not isinstance(answer, dict):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "echo_delayed_reply_answer_reconcile_required",
                "deliveryState": state,
                "retryable": True,
            },
        )

    answer_id = str(answer.get("answerId") or answer.get("id") or "").strip()
    expected_answer_id = str(_echo_delayed_reply_field(reply, "responseAnswerId") or "").strip()
    if (
        not answer_id
        or answer_id != expected_answer_id
        or str(answer.get("ownerSubjectId") or answer.get("userId") or "").strip() != user_id
        or str(answer.get("delayedReplyId") or "").strip() != delayed_reply_id
        or str(answer.get("schemaVersion") or "").strip() != ECHO_DELAYED_REPLY_SCHEMA_VERSION
    ):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "echo_delayed_reply_answer_reconcile_required",
                "deliveryState": state,
                "retryable": True,
            },
        )

    body = str(answer.get("body") or "").strip()
    if not body:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "echo_delayed_reply_answer_reconcile_required",
                "deliveryState": state,
                "retryable": True,
            },
        )

    return {
        "status": "completed",
        "userId": user_id,
        "delayedReplyId": delayed_reply_id,
        "answer": {
            "answerId": answer_id,
            "body": body,
            "completedAt": str(answer.get("completedAt") or ""),
            "conversationId": str(answer.get("conversationId") or ""),
            "requestId": str(answer.get("requestId") or ""),
            "replyGeneration": answer.get("replyGeneration"),
            "contextReceipt": {
                "contextHash": str(answer.get("contextHash") or ""),
                "contextVersion": str(answer.get("contextVersion") or ""),
                "citationReceiptHash": str(answer.get("citationReceiptHash") or ""),
                "policyVersion": str(answer.get("policyVersion") or ""),
            },
        },
        "receipt": {
            "deliveryState": state,
            "deliveryProtocolVersion": protocol,
            "mailboxProjectionBodyRedacted": True,
            "sourceAnswerId": answer_id,
        },
    }


def _enforce_echo_delayed_reply_safety(payload: Dict[str, Any]) -> None:
    raw_transcript = str(payload.get("rawTranscript") or "").strip()
    if not raw_transcript:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "echo_delayed_reply_safety_input_required",
                "message": "rawTranscript is required for transient safety classification",
                "persisted": False,
            },
        )
    decision = SAFETY_POLICY.evaluate(raw_transcript)
    if not decision.effects.delayedReplyAllowed:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "echo_delayed_reply_blocked_by_safety_policy",
                "message": "high-risk expression must use the immediate neutral safety path",
                "safetyDecision": decision.model_dump(mode="json"),
                "retryable": False,
                "persisted": False,
            },
        )


def _parse_iso_datetime(value: str, field_name: str) -> None:
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"{field_name} must be ISO-8601") from exc


def _sanitize_echo_dispatch_due_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    now = str(payload.get("now") or "").strip()
    if not now:
        raise HTTPException(status_code=400, detail="now is required")
    _parse_iso_datetime(now, "now")

    try:
        limit = int(payload.get("limit", 25))
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="limit must be an integer") from exc
    if limit < 1:
        raise HTTPException(status_code=400, detail="limit must be positive")
    return {"now": now, "limit": min(limit, 100)}


@app.post("/devices/push-token")
def register_push_device_token(request: Request, payload: Dict[str, Any]) -> Dict[str, Any]:
    _, payload = _principal_owned_payload(request, payload)
    item = _sanitize_push_device_token_payload(payload)
    try:
        service = _make_apns_delivery_service()
        if service is not None:
            normalized_device_token = (
                str(payload.get("deviceToken") or "").strip().replace(" ", "").lower()
            )
            registration = service.register(
                owner_user_id=item["userId"],
                installation_id=item["deviceId"],
                device_token=normalized_device_token,
                topic=str(item.get("topic") or ""),
                environment=item["environment"],
            )
            item["deliveryRegistration"] = registration.public_contract()
            item["deliveryProviderState"] = "registered"
    except APNSDeliveryError as exc:
        raise HTTPException(
            status_code=503,
            detail={"code": exc.code, "retryable": False},
        ) from exc
    saved = store.save_push_device_token(item["userId"], item)
    return {"status": "registered", "item": saved}


@app.post("/echo/delayed-replies")
def schedule_echo_delayed_reply(request: Request, payload: Dict[str, Any]) -> Dict[str, Any]:
    _, payload = _principal_owned_payload(request, payload)
    _enforce_echo_delayed_reply_safety(payload)
    item = _sanitize_echo_delayed_reply_payload(payload)
    saved = store.add_echo_delayed_reply(item["userId"], item)
    return {"status": "scheduled", "item": saved}


@app.post("/echo/delayed-replies/dispatch-due")
def dispatch_due_echo_delayed_replies(payload: Dict[str, Any]) -> Dict[str, Any]:
    contract = _sanitize_echo_dispatch_due_payload(payload)
    items = store.mark_due_echo_delayed_replies_for_dispatch(
        cutoff_iso=contract["now"],
        dispatched_at_iso=contract["now"],
        limit=contract["limit"],
    )
    return {
        "status": "queued",
        "cutoff": contract["now"],
        "itemCount": len(items),
        "items": items,
        "providerDeliveryAttempted": False,
    }


@app.post("/archive/time-letters/dispatch-due")
def dispatch_due_time_letters(payload: Dict[str, Any]) -> Dict[str, Any]:
    contract = _sanitize_echo_dispatch_due_payload(payload)
    result = dispatch_due_time_letters_for_store(
        store,
        now_iso=contract["now"],
        limit=contract["limit"],
    )
    try:
        service = _make_apns_delivery_service()
        if service is None:
            result["providerOutbox"] = {
                "status": "disabled",
                "jobCount": 0,
                "reason": "apnsDisabled",
            }
            return result
        jobs = []
        for reminder in result["reminders"]:
            target_user_id = str(reminder.get("userId") or "")
            for registration in service.list_active_registrations(target_user_id):
                jobs.append(
                    service.enqueue(
                        message_id=str(reminder.get("id") or ""),
                        registration=registration,
                        payload={
                            "aps": {
                                "alert": {
                                    "title": "时间信件已抵达",
                                    "body": "你有一封可以打开的时间信件。",
                                },
                                "sound": "default",
                            },
                            "kind": "timeLetterReminder",
                            "messageId": str(reminder.get("id") or ""),
                            "sourceArchiveItemId": str(
                                reminder.get("sourceArchiveItemId") or ""
                            ),
                        },
                    ).public_contract()
                )
        result["providerOutbox"] = {
            "status": "queued",
            "jobCount": len(jobs),
            "jobs": jobs,
        }
        result["providerDeliveryAttempted"] = False
    except APNSDeliveryError as exc:
        result["providerOutbox"] = {
            "status": "failed",
            "jobCount": 0,
            "reason": exc.code,
            "retryable": True,
        }
    return result


@app.get("/echo/delayed-replies/{user_id}")
def list_echo_delayed_replies(request: Request, user_id: str) -> Dict[str, Any]:
    user_id = _principal_path_owner(request, user_id)
    return {"userId": user_id, "items": store.list_echo_delayed_replies(user_id)}


@app.get("/echo/delayed-replies/{user_id}/{delayed_reply_id}/answer")
def get_echo_delayed_reply_answer(
    request: Request,
    user_id: str,
    delayed_reply_id: str,
) -> Dict[str, Any]:
    user_id = _principal_path_owner(request, user_id)
    receipt = store.get_echo_delayed_reply_answer_receipt(user_id, delayed_reply_id)
    if receipt is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "echo_delayed_reply_not_found", "retryable": False},
        )
    return _echo_delayed_reply_answer_read_contract(
        receipt,
        user_id=user_id,
        delayed_reply_id=delayed_reply_id,
    )


def _family_phone(phone: str) -> str:
    digits = "".join(c for c in phone if c in "0123456789")
    if len(digits) == 13 and digits.startswith("86"):
        digits = digits[2:]
    if len(digits) != 11 or not digits.startswith("1"):
        raise HTTPException(status_code=400, detail="familyPhoneInvalid")
    return digits


def _family_subject_for_phone(phone: str) -> Optional[str]:
    normalized = _family_phone(phone)
    try:
        subject = _identity_binding_service().subject_for_target(identity_type="phone", target=normalized)
    except IdentityChallengeConfigurationError:
        subject = None
    if subject:
        return subject
    if AUTH_LEGACY_PHONE_LOGIN_ENABLED or (AUTH_ROUTE_MODE != "enforce" and not _configured_backend_api_token()):
        return stable_user_id(normalized)
    return None


def _family_accepting_subject(request: Request, phone: str) -> str:
    subject = _family_subject_for_phone(phone)
    if not subject:
        raise HTTPException(status_code=403, detail="verified phone identity is required")
    _require_user_principal_identity(request, subject, "authenticated user does not match family invitation")
    return subject


@app.post("/family/invite")
def invite_family(request: Request, payload: Dict[str, Any]) -> Dict[str, Any]:
    _, payload = _principal_owned_payload(request, payload)
    registration = payload.get("invitationKind") == "accountRegistration"
    if registration and settings.registration_admission_enabled:
        from app.services.registration_routes import service
        from app.services.phone_registration import RegistrationError
        try:
            return {"member": service(store, _identity_binding_service(), settings).claim(str(payload["userId"]))}
        except RegistrationError as exc:
            raise HTTPException(exc.status, detail={"code": exc.code}) from None
    username_invite = payload.get("invitationKind") == "username"
    if registration and not settings.username_registration_enabled:
        raise HTTPException(status_code=503, detail="usernameRegistrationUnavailable")
    phone = "" if (registration or username_invite) else _family_phone(str(payload.get("phone") or ""))
    user_id = str(payload["userId"])
    recipient = None
    if username_invite:
        try:
            recipient = _identity_binding_service().subject_for_target(identity_type="username", target=str(payload.get("username") or ""))
        except ValueError:
            recipient = None
        if not recipient:
            raise HTTPException(status_code=400, detail="familyRecipientUnavailable")
    elif not registration:
        recipient = _family_subject_for_phone(phone)
    if recipient == user_id:
        raise HTTPException(status_code=400, detail="familySelfInvitationInvalid")
    fields = {key: payload[key] for key in ("id", "name", "relation", "digitalHumanMode") if key in payload}
    invite_payload = _sanitize_family_member_payload({**fields, "userId": user_id, "phone": phone})
    if username_invite:
        invite_payload["recipientUserId"] = recipient
        invite_payload["invitationKind"] = "username"
    invite_payload["accessStatus"] = "pending"
    invite_payload["invitationStatus"] = "pending"
    if registration:
        from app.services.username_registration import invitation_is_available
        pending = [m for m in store.list_family_members(user_id)
                   if invitation_is_available(m, datetime.now(timezone.utc).isoformat())]
        if len(pending) >= 20:
            raise HTTPException(status_code=429, detail="familyInvitationLimitReached")
        invite_payload["invitationKind"] = "accountRegistration"
        invite_payload["invitationExpiresAt"] = (datetime.now(timezone.utc) + timedelta(days=7)).isoformat()
    invitation_code = secrets.token_hex(12).upper()
    invite_payload["invitationCode"] = invitation_code
    invite_payload["invitationURL"] = f"dreamjourney://family/invite?code={invitation_code}"
    member = store.add_family_member(user_id, invite_payload)
    member = _delegated_access_service().decorate_family_member(
        owner_subject_id=user_id,
        member=member,
    )
    return {"status": "created", "member": member}


@app.get("/family/members/{user_id}")
def family_members(request: Request, user_id: str) -> Dict[str, Any]:
    user_id = _principal_path_owner(request, user_id)
    return {
        "userId": user_id,
        "members": (_delegated_access_service().list_decorated_family_members(user_id)
                    + received_echo_members(store, user_id)),
    }


@app.post("/family/members/{user_id}/{member_id}/accept")
def accept_family_member(request: Request, user_id: str, member_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    phone = _family_phone(str(payload.get("phone") or ""))
    accepted_subject_id = _family_accepting_subject(request, phone)
    with store.delegated_access_relationship_scope(owner_subject_id=user_id,
            relationship_id=DelegatedAccessService.relationship_id(user_id, member_id)):
        member = store.accept_family_member(user_id, member_id, phone=phone, accepted_subject_id=accepted_subject_id)
        if member is None:
            raise HTTPException(status_code=404, detail="family member not found or phone mismatch")
        service = _delegated_access_service()
        service.ensure_relationship_for_member(
            owner_subject_id=user_id,
            member=member,
            accepted_subject_id=accepted_subject_id,
        )
        return {
            "status": "accepted",
            "member": service.decorate_family_member(owner_subject_id=user_id, member=member),
        }



@app.post("/family/invitations/{invitation_code}/accept")
def accept_family_invitation_code(request: Request, invitation_code: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    invitation_code = invitation_code.strip().upper()
    invitation = store.get_family_invitation(invitation_code)
    if invitation and invitation.get("invitationKind") in {"accountRegistration", "username"}:
        accepted_subject_id = _request_user_principal_id(request)
        recipient = invitation.get("registrationSubjectId") if invitation.get("invitationKind") == "accountRegistration" else invitation.get("recipientUserId")
        if not accepted_subject_id or recipient != accepted_subject_id:
            raise HTTPException(status_code=403, detail="invitationPrincipalMismatch")
        expiry = invitation.get("invitationExpiresAt")
        if (expiry and invitation.get("invitationStatus") != "accepted"
                and datetime.fromisoformat(str(expiry)) <= datetime.now(timezone.utc)):
            raise HTTPException(status_code=409, detail="familyInvitationExpired")
        phone = ""
    else:
        phone = _family_phone(str(payload.get("phone") or ""))
        accepted_subject_id = _family_accepting_subject(request, phone)
    if not invitation:
        raise HTTPException(status_code=404, detail="invitationNotFound")
    invitation_owner = str(invitation.get("userId") or "")
    with store.delegated_access_relationship_scope(owner_subject_id=invitation_owner,
            relationship_id=DelegatedAccessService.relationship_id(invitation_owner, str(invitation["id"]))):
        member = store.accept_family_invitation_code(invitation_code, phone=phone, accepted_subject_id=accepted_subject_id)
        if member is None:
            raise HTTPException(status_code=404, detail="invitation not found or phone mismatch")
        owner_user_id = str(member.get("ownerUserId") or member.get("userId") or "").strip()
        service = _delegated_access_service()
        service.ensure_relationship_for_member(
            owner_subject_id=owner_user_id,
            member=member,
            accepted_subject_id=accepted_subject_id,
        )
        return {
            "status": "accepted",
            "member": service.decorate_family_member(owner_subject_id=owner_user_id, member=member),
        }


@app.post("/family/members/{user_id}/{member_id}/revoke")
def revoke_family_member(request: Request, user_id: str, member_id: str) -> Dict[str, Any]:
    _principal_path_owner(request, user_id)
    raise HTTPException(status_code=409, detail="family member removal is not supported")


@app.post("/family/relationships/{user_id}/{relationship_id}/lifecycle")
def change_family_relationship_lifecycle(
    request: Request,
    user_id: str,
    relationship_id: str,
    payload: Dict[str, Any],
) -> Dict[str, Any]:
    _require_delegated_access_contract_api()
    user_id = _principal_path_owner(request, user_id)
    try:
        command = RelationshipLifecycleCommand.model_validate(
            {
                "ownerSubjectId": user_id,
                "relationshipId": relationship_id,
                "operation": payload.get("operation"),
                "expectedEpoch": payload.get("expectedEpoch"),
            }
        )
        relationship = _delegated_access_service().change_relationship(command)
    except ValidationError as exc:
        raise HTTPException(status_code=400, detail={"code": "relationshipCommandInvalid"}) from exc
    except DelegatedAccessError as exc:
        raise _delegated_access_http_error(exc) from exc
    return {"status": relationship["status"], "relationship": relationship}


@app.post("/family/relationships/{relationship_id}/terminate")
def terminate_family_relationship(
    request: Request,
    relationship_id: str,
    payload: Dict[str, Any],
) -> Dict[str, Any]:
    _require_delegated_access_contract_api()
    actor_subject_id = _request_user_principal_id(request)
    if actor_subject_id is None:
        raise HTTPException(status_code=401, detail="authenticated user is required")
    try:
        command = FamilyRelationshipTerminationCommand(
            command_id=str(payload.get("commandId") or ""),
            relationship_id=relationship_id,
            actor_subject_id=actor_subject_id,
            expected_epoch=payload.get("expectedEpoch"),
            second_confirmation=payload.get("secondConfirmation"),
            publication_grant_action=str(
                payload.get("publicationGrantAction") or "preserve"
            ),
        )
        result = _family_relationship_termination_service().terminate(command=command)
    except (TypeError, ValueError) as exc:
        if isinstance(exc, FamilyRelationshipTerminationError):
            if exc.code == "relationshipParticipantRequired":
                raise HTTPException(
                    status_code=404,
                    detail={"code": exc.code},
                ) from exc
            raise HTTPException(status_code=409, detail={"code": exc.code}) from exc
        raise HTTPException(
            status_code=400,
            detail={"code": "relationshipTerminationCommandInvalid"},
        ) from exc
    return result.public_contract()


@app.get("/family/relationships")
def list_family_relationship_memberships(request: Request) -> Dict[str, Any]:
    _require_delegated_access_contract_api()
    participant_subject_id = _request_user_principal_id(request)
    if participant_subject_id is None:
        raise HTTPException(status_code=401, detail="authenticated user is required")
    relationships = store.list_family_relationships_for_participant(
        participant_subject_id
    )
    return {
        "participantSubjectId": participant_subject_id,
        "relationships": [
            {
                "relationshipId": relationship["id"],
                "ownerSubjectId": relationship["ownerSubjectId"],
                "memberSubjectId": relationship["memberSubjectId"],
                "familyMemberId": relationship["familyMemberId"],
                "status": relationship["status"],
                "relationshipEpoch": relationship["relationshipEpoch"],
                "grantEpoch": relationship["grantEpoch"],
                "createdAt": relationship["createdAt"],
                "updatedAt": relationship["updatedAt"],
            }
            for relationship in relationships
        ],
    }


@app.post("/family/access-grants")
def grant_family_access(request: Request, payload: Dict[str, Any]) -> Dict[str, Any]:
    _require_delegated_access_contract_api()
    user_id, payload = _principal_owned_payload(request, payload)
    try:
        command = AccessGrantCommand.model_validate(
            {
                "grantorSubjectId": user_id,
                "relationshipId": payload.get("relationshipId"),
                "granteeSubjectId": payload.get("granteeSubjectId"),
                "purpose": payload.get("purpose"),
                "resourceType": payload.get("resourceType"),
                "resourceId": payload.get("resourceId"),
                "operations": payload.get("operations"),
                "expiresAt": payload.get("expiresAt"),
            }
        )
        grant = _delegated_access_service().grant_access(command)
    except ValidationError as exc:
        raise HTTPException(status_code=400, detail={"code": "accessGrantCommandInvalid"}) from exc
    except DelegatedAccessError as exc:
        raise _delegated_access_http_error(exc) from exc
    return {"status": "granted", "grant": grant}


@app.get("/family/access-grants/{user_id}")
def family_access_grants(
    request: Request,
    user_id: str,
    relationshipId: str = None,
) -> Dict[str, Any]:
    _require_delegated_access_contract_api()
    user_id = _principal_path_owner(request, user_id)
    grants = _delegated_access_service().list_relationship_grants(
        owner_subject_id=user_id,
        relationship_id=str(relationshipId or "").strip(),
    ) if relationshipId else [
        grant
        for relationship in store.list_family_relationships(user_id)
        for grant in _delegated_access_service().list_relationship_grants(
            owner_subject_id=user_id,
            relationship_id=str(relationship["id"]),
        )
    ]
    return {"userId": user_id, "grants": grants}


@app.post("/family/access-grants/{user_id}/{grant_id}/revoke")
def revoke_family_access(
    request: Request,
    user_id: str,
    grant_id: str,
    payload: Dict[str, Any],
) -> Dict[str, Any]:
    _require_delegated_access_contract_api()
    user_id = _principal_path_owner(request, user_id)
    try:
        command = RevokeAccessGrantCommand.model_validate(
            {
                "grantorSubjectId": user_id,
                "grantId": grant_id,
                "expectedVersion": payload.get("expectedVersion"),
                "reason": payload.get("reason") or "ownerRequested",
            }
        )
        grant = _delegated_access_service().revoke_access(command)
    except ValidationError as exc:
        raise HTTPException(status_code=400, detail={"code": "revokeGrantCommandInvalid"}) from exc
    except DelegatedAccessError as exc:
        raise _delegated_access_http_error(exc) from exc
    return {"status": "revoked", "grant": grant}


def _normalize_viewer_family_member_id(value: Any) -> Optional[str]:
    if value is None:
        return None
    normalized = str(value).strip()
    return normalized or None


def _normalized_phone(value: Any) -> str:
    return "".join(ch for ch in str(value or "") if ch.isdigit())


def _ensure_active_family_viewer(
    user_id: str,
    viewer_family_member_id: Optional[str],
    requester_user_id: Optional[str] = None,
    requester_phone: Optional[str] = None,
    require_requester_identity: bool = False,
) -> None:
    if viewer_family_member_id is None:
        if requester_user_id is not None and requester_user_id != user_id:
            raise HTTPException(status_code=403, detail="authenticated user is not the care snapshot owner")
        return
    for member in store.list_family_members(user_id):
        if str(member.get("id") or "") != viewer_family_member_id:
            continue
        if member.get("accessStatus") == "active" and member.get("invitationStatus") == "accepted":
            relationship = store.get_family_relationship_by_member(user_id, viewer_family_member_id)
            if relationship is None or relationship.get("status") != "accepted":
                raise HTTPException(status_code=403, detail="family relationship is not active")
            grantee_subject_id = str(relationship.get("memberSubjectId") or "").strip()
            if require_requester_identity:
                effective_requester_id = str(requester_user_id or "").strip()
                if (
                    not effective_requester_id
                    and AUTH_ROUTE_MODE != "enforce"
                    and not bool(_configured_backend_api_token())
                ):
                    normalized_requester_phone = _normalized_phone(requester_phone)
                    if normalized_requester_phone:
                        effective_requester_id = stable_user_id(normalized_requester_phone)
                if not effective_requester_id:
                    raise HTTPException(status_code=403, detail="verified requester identity is required")
                if effective_requester_id != grantee_subject_id:
                    raise HTTPException(status_code=403, detail="authenticated user is not authorized for this care snapshot")
            access = _delegated_access_service().authorize(
                owner_subject_id=user_id,
                grantee_subject_id=grantee_subject_id,
                family_member_id=viewer_family_member_id,
                purpose=AccessGrantPurpose.CARE_SNAPSHOT,
                operation=GrantOperation.READ,
                resource_type=ResourceScopeType.CARE_SNAPSHOT,
                record_receipt=False,
            )
            if access.allowed:
                return
            raise HTTPException(status_code=403, detail="active care grant is required")
        raise HTTPException(status_code=403, detail="family member access is not active")
    raise HTTPException(status_code=403, detail="family member is not authorized")


@app.post("/care/snapshots")
def save_care_snapshot(request: Request, payload: Dict[str, Any]) -> Dict[str, Any]:
    user_id, payload = _principal_owned_payload(request, payload)
    snapshot = payload.get("snapshot")
    viewer_family_member_id = _normalize_viewer_family_member_id(payload.get("viewerFamilyMemberID"))
    if not isinstance(snapshot, dict):
        raise HTTPException(status_code=400, detail="snapshot must be an object")
    _ensure_active_family_viewer(user_id, viewer_family_member_id)
    try:
        sanitized_snapshot = sanitize_care_snapshot_payload(snapshot)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    item = store.save_care_snapshot(
        user_id,
        sanitized_snapshot,
        viewer_family_member_id=viewer_family_member_id,
    )
    return {"status": "saved", "item": item}


@app.get("/care/snapshots/latest/{user_id}")
def latest_care_snapshot(
    request: Request,
    user_id: str,
    viewerFamilyMemberID: str = None,
    requesterPhone: str = None,
) -> Dict[str, Any]:
    viewer_family_member_id = _normalize_viewer_family_member_id(viewerFamilyMemberID)
    _ensure_active_family_viewer(
        user_id,
        viewer_family_member_id,
        requester_user_id=_request_user_principal_id(request),
        requester_phone=requesterPhone,
        require_requester_identity=True,
    )
    item = store.get_latest_care_snapshot(
        user_id,
        viewer_family_member_id=viewer_family_member_id,
    )
    if item is None:
        raise HTTPException(status_code=404, detail="care snapshot not found")
    return {"userId": user_id, "item": item}


@app.get("/care/snapshots/{user_id}")
def care_snapshot_history(
    request: Request,
    user_id: str,
    viewerFamilyMemberID: str = None,
    requesterPhone: str = None,
    limit: int = 7,
) -> Dict[str, Any]:
    viewer_family_member_id = _normalize_viewer_family_member_id(viewerFamilyMemberID)
    _ensure_active_family_viewer(
        user_id,
        viewer_family_member_id,
        requester_user_id=_request_user_principal_id(request),
        requester_phone=requesterPhone,
        require_requester_identity=True,
    )
    items = store.list_care_snapshots(
        user_id,
        viewer_family_member_id=viewer_family_member_id,
        limit=limit,
    )
    return {"userId": user_id, "items": items}


# Keep the autobiography/Ta Story surface in its own module. The resolver
# reuses the same captured ReleasePolicy and Owner-Vault authorization boundary
# as the rest of V4 instead of accepting client role headers as authority.
from app.api.narrative import create_narrative_router
from app.services.narrative_deepseek import narrative_provider_ready


def _narrative_owner_context(request: Request, vault_id: str) -> OwnerTruthCommandContext:
    return _owner_truth_captured_release_policy_context(
        request,
        vault_id=vault_id,
        feature="narrativeWriting",
        route=f"{request.method.upper()} /v2/vaults/*/narrative-projects",
        user_session_required_code="narrativeWritingUserSessionRequired",
    )


app.include_router(
    create_narrative_router(
        store=store,
        resolve_owner_context=_narrative_owner_context,
        generation_available=lambda: narrative_provider_ready(settings),
    )
)

# Isolated enrollment routes. Shared session and Echo handlers remain authoritative.
from app.services.registration_routes import install_routes as _install_registration_routes
_install_registration_routes(app, lambda: {"store": store, "identity": _identity_binding_service, "settings": settings})

from app.services.registration_admin_bridge import install_bridge as _install_registration_bridge
_install_registration_bridge(app, lambda: {"store": store, "identity": _identity_binding_service, "settings": settings})
