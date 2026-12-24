import hashlib
import time
import uuid
from copy import deepcopy
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional

from app.core.config import Settings
from app.services.delegated_access import (
    AccessGrantPurpose,
    DelegatedAccessService,
    GrantOperation,
    ResourceScopeType,
)
from app.services.privacy import AI_PROCESSABLE_SCOPES
from app.services.runtime_config import RuntimeConfigService
from app.services.safety_policy import SafetyDecision, SafetyPolicy


class ContextPacketBuilder:
    schema_version = 1
    generation_context_version = "echo-generation-context-v1"
    generation_context_max_chars = 12000
    generation_context_sources = ("archive", "kbFact", "persona", "care")
    request_correlation_schema_version = "echo-context-request-correlation-v1"

    def __init__(self, store: Any, settings: Settings):
        self.store = store
        self.settings = settings

    def build(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        started = time.perf_counter()
        user_id = self._required_text(payload, "userId")
        intent = self._text(payload.get("intent"), "echo_chat")
        query = self._text(payload.get("query"), "")
        persona_scope = self._normal_persona_scope(payload.get("personaScope"))
        digital_human_id = self._text(payload.get("digitalHumanId"), user_id)
        lifecycle_mode = self._text(payload.get("lifecycleMode"), "sunlight")
        viewer_family_member_id = self._optional_text(payload.get("viewerFamilyMemberID"))
        safety_decision = SafetyPolicy().evaluate(query)
        if not safety_decision.effects.personaAllowed:
            return self._neutral_safety_packet(
                started=started,
                user_id=user_id,
                intent=intent,
                query=query,
                persona_scope=persona_scope,
                digital_human_id=digital_human_id,
                lifecycle_mode=lifecycle_mode,
                viewer_family_member_id=viewer_family_member_id,
                safety_decision=safety_decision,
            )
        family_relationship_active = self._family_relationship_active(user_id, viewer_family_member_id)
        family_persona_grant_active = self._family_access_allowed(
            user_id=user_id,
            viewer_family_member_id=viewer_family_member_id,
            purpose=AccessGrantPurpose.FAMILY_PERSONA,
            resource_type=ResourceScopeType.FAMILY_MEMBER,
            resource_id=viewer_family_member_id,
        )
        care_grant_active = self._family_access_allowed(
            user_id=user_id,
            viewer_family_member_id=viewer_family_member_id,
            purpose=AccessGrantPurpose.CARE_SNAPSHOT,
            resource_type=ResourceScopeType.CARE_SNAPSHOT,
        )
        family_viewer_active = family_relationship_active and family_persona_grant_active

        all_archive_items = self.store.list_archive_items(user_id)
        archive_context = self._build_archive_context(
            all_archive_items,
            user_id=user_id,
            persona_scope=persona_scope,
            digital_human_id=digital_human_id,
            viewer_family_member_id=viewer_family_member_id,
            family_relationship_active=family_relationship_active,
            family_persona_grant_active=family_persona_grant_active,
            query=query,
        )
        included_archive_items = archive_context["archiveItems"]
        filtered_context = archive_context["filteredContext"]
        archive_trace_candidates = archive_context["traceCandidates"]
        kb_graph = self.store.get_kb_snapshot(user_id) or {}
        care_snapshot = None
        care_viewer_authorized = self._care_viewer_authorized(
            user_id=user_id,
            persona_scope=persona_scope,
            digital_human_id=digital_human_id,
            viewer_family_member_id=viewer_family_member_id,
            care_grant_active=care_grant_active,
        )
        if care_viewer_authorized:
            care_snapshot = self._summarized_care_snapshot(
                self._latest_care_snapshot(user_id, persona_scope, viewer_family_member_id)
            )
        supplemental_context = self._supplemental_context_candidates(
            kb_graph=kb_graph,
            user_id=user_id,
            persona_scope=persona_scope,
            digital_human_id=digital_human_id,
            lifecycle_mode=lifecycle_mode,
            viewer_family_member_id=viewer_family_member_id,
            family_viewer_active=family_viewer_active,
            care_snapshot=care_snapshot,
            query=query,
        )
        eligible_kb_graph = {"facts": supplemental_context["kbFacts"]}
        filtered_context.extend(supplemental_context["filteredContext"])
        selected_context, ranking_trace = self._rank_context_candidates(
            archive_trace_candidates + supplemental_context["candidates"]
        )
        generation_context = self._build_generation_context(
            selected_context=selected_context,
            archive_candidates=archive_trace_candidates,
            kb_graph=eligible_kb_graph,
            care_snapshot=care_snapshot,
        )
        voice_profiles = self.store.list_voice_profiles(user_id)
        usable_voice_profile = self._first_usable_voice_profile(voice_profiles, persona_scope, digital_human_id, user_id)
        runtime_config = RuntimeConfigService(self.settings).public_config()
        voice_runtime = runtime_config.get("voiceClone") or {}
        tencent_audio_drive = voice_runtime.get("tencentAudioDrive") or {}
        digital_human_runtime = runtime_config.get("digitalHuman") or {}
        synthesis_ready = bool(voice_runtime.get("synthesisProviderReady") and tencent_audio_drive.get("supported"))
        clone_ready = usable_voice_profile is not None and synthesis_ready
        digital_human_ready = bool(digital_human_runtime.get("realProviderReady"))

        fallbacks: List[str] = []
        if not included_archive_items:
            fallbacks.append("no_archive_context")
        if viewer_family_member_id and not family_relationship_active:
            fallbacks.append("family_viewer_not_active")
        elif viewer_family_member_id and persona_scope == "family" and not family_persona_grant_active:
            fallbacks.append("family_persona_grant_required")
        if not clone_ready:
            fallbacks.append("voice_clone_not_ready")
        if not digital_human_ready:
            fallbacks.append("digital_human_not_ready")

        latency_ms = int((time.perf_counter() - started) * 1000)
        privacy_scope = self._privacy_scope(
            user_id=user_id,
            persona_scope=persona_scope,
            digital_human_id=digital_human_id,
            viewer_family_member_id=viewer_family_member_id,
            cross_scope_archive_included=self._has_cross_scope_archive(
                included_archive_items,
                persona_scope=persona_scope,
                digital_human_id=digital_human_id,
                user_id=user_id,
            ),
            family_viewer_active=family_viewer_active,
        )
        trace = self._trace_summary(
            archive_items=included_archive_items,
            kb_graph=kb_graph,
            usable_voice_profile=usable_voice_profile,
            clone_ready=clone_ready,
            digital_human_ready=digital_human_ready,
            digital_human_provider_mode=digital_human_runtime.get("providerMode") or "mockContract",
            privacy_scope=privacy_scope,
            fallbacks=fallbacks,
            latency_ms=latency_ms,
            selected_context=selected_context,
            filtered_context=filtered_context,
            ranking_trace=ranking_trace,
        )
        return {
            "schemaVersion": self.schema_version,
            "contextVersion": "echo-context-v2",
            "traceId": "ctx_" + uuid.uuid4().hex[:24],
            "intent": intent,
            "userId": user_id,
            "query": query,
            "requestCorrelation": self._request_correlation(intent=intent, query=query),
            "aiDisclosure": safety_decision.disclosure.model_dump(mode="json"),
            "safetyPolicy": safety_decision.model_dump(mode="json"),
            "persona": {
                "personaScope": persona_scope,
                "digitalHumanId": digital_human_id,
                "lifecycleMode": lifecycle_mode,
                "viewerFamilyMemberID": viewer_family_member_id,
            },
            "memory": {
                "archiveItems": included_archive_items,
                "kbPeople": self._kb_people(kb_graph),
                "kbPlaces": self._kb_places(kb_graph),
                "kbEvents": self._kb_events(kb_graph),
                "kbFacts": self._kb_facts(eligible_kb_graph),
            },
            "selectedContext": selected_context,
            "filteredContext": filtered_context,
            "rankingTrace": ranking_trace,
            "generationContext": generation_context,
            "care": {
                "latest": care_snapshot,
                "viewerFamilyMemberID": viewer_family_member_id,
            },
            "voice": {
                "cloneReady": clone_ready,
                "voiceProfileId": usable_voice_profile.get("voiceProfileId") if usable_voice_profile else None,
                "sampleStatus": usable_voice_profile.get("sampleStatus") if usable_voice_profile else "notProvided",
                "qualityAcceptanceRequired": bool(
                    usable_voice_profile.get("qualityAcceptanceRequired") if usable_voice_profile else False
                ),
                "synthesisProviderReady": synthesis_ready,
                "outputMode": "tencentAudioDrive",
            },
            "digitalHuman": {
                "sessionReady": digital_human_ready,
                "provider": digital_human_runtime.get("provider") or "tencent",
                "providerMode": digital_human_runtime.get("providerMode") or "mockContract",
                "driveModes": digital_human_runtime.get("driveModes") or [],
                "fallbackMode": digital_human_runtime.get("fallbackMode") or "audioOnly",
            },
            "policy": {
                "privacyMode": "standard",
                "canUseFamilyData": persona_scope == "family" and family_viewer_active,
                "familyViewerActive": family_relationship_active,
                "familyPersonaGrantActive": family_persona_grant_active,
                "careGrantActive": care_grant_active,
                "canUseVoiceClone": clone_ready,
                "crossScopeArchiveIncluded": privacy_scope["crossScopeArchiveIncluded"],
                "privacyScope": privacy_scope,
            },
            "trace": trace,
            "fallbacks": fallbacks,
            "debug": {
                "sourceCounts": {
                    "archiveItemsAvailable": len(all_archive_items),
                    "archiveItemsIncluded": len(included_archive_items),
                    "archiveItemsFiltered": len(filtered_context),
                    "rankingTraceItems": len(ranking_trace),
                    "selectedContextTotal": len(selected_context),
                    "selectedContextArchive": self._selected_context_source_count(selected_context, "archive"),
                    "selectedContextKbFacts": self._selected_context_source_count(selected_context, "kbFact"),
                    "selectedContextPersona": self._selected_context_source_count(selected_context, "persona"),
                    "selectedContextCare": self._selected_context_source_count(selected_context, "care"),
                    "kbPeople": len(kb_graph.get("people") or []),
                    "kbPlaces": len(kb_graph.get("places") or []),
                    "kbEvents": len(kb_graph.get("events") or []),
                    "kbFacts": len(kb_graph.get("facts") or []),
                    "voiceProfiles": len(voice_profiles),
                    "careSnapshotAvailable": 1 if care_snapshot else 0,
                },
                "latencyMs": latency_ms,
            },
        }

    @staticmethod
    def safety_allows_persona(query: str) -> bool:
        """Expose the existing pre-read safety decision to a server authority adapter."""

        return bool(SafetyPolicy().evaluate(query).effects.personaAllowed)

    def build_from_owner_truth_materialization(
        self,
        payload: Dict[str, Any],
        *,
        materialization: Mapping[str, Any],
    ) -> Dict[str, Any]:
        """Build a normal Echo packet from confirmed V4 Projection Context only.

        This deliberately avoids the legacy ``build`` path after its safety
        boundary: no Archive, KBLite, Care, or delegated-family lookup may run
        for the closed-pilot personal-self authority mode.
        """

        started = time.perf_counter()
        user_id = self._required_text(payload, "userId")
        intent = self._text(payload.get("intent"), "echo_chat")
        query = self._text(payload.get("query"), "")
        persona_scope = self._normal_persona_scope(payload.get("personaScope"))
        digital_human_id = self._text(payload.get("digitalHumanId"), user_id)
        lifecycle_mode = self._text(payload.get("lifecycleMode"), "sunlight")
        viewer_family_member_id = self._optional_text(payload.get("viewerFamilyMemberID"))
        safety_decision = SafetyPolicy().evaluate(query)
        if not safety_decision.effects.personaAllowed:
            return self._neutral_safety_packet(
                started=started,
                user_id=user_id,
                intent=intent,
                query=query,
                persona_scope=persona_scope,
                digital_human_id=digital_human_id,
                lifecycle_mode=lifecycle_mode,
                viewer_family_member_id=viewer_family_member_id,
                safety_decision=safety_decision,
            )
        if (
            persona_scope != "personal"
            or digital_human_id != user_id
            or viewer_family_member_id is not None
        ):
            raise ValueError("owner truth context requires personal self persona")
        if not isinstance(materialization, Mapping):
            raise ValueError("owner truth context materialization is required")

        request = materialization.get("request")
        authority = materialization.get("authority")
        generation = materialization.get("generationContext")
        retrieval = materialization.get("retrieval")
        if not all(
            isinstance(value, Mapping)
            for value in (request, authority, generation, retrieval)
        ):
            raise ValueError("owner truth context materialization metadata is invalid")
        expected_correlation = self._request_correlation(intent=intent, query=query)
        if (
            str(request.get("intent") or "") != expected_correlation["intent"]
            or request.get("queryHash") != expected_correlation["queryHash"]
            or request.get("queryLength") != expected_correlation["queryLength"]
        ):
            raise ValueError("owner truth context materialization request does not match")
        if str(authority.get("vaultId") or "") != user_id:
            raise ValueError("owner truth context authority vault does not match authenticated owner")
        if str(authority.get("source") or "") != "owner-truth-memory-projection":
            raise ValueError("owner truth context authority source is invalid")

        selected_context = self._owner_truth_context_items(
            materialization.get("selectedContext"),
            field="selectedContext",
        )
        filtered_context = self._owner_truth_context_items(
            materialization.get("filteredContext"),
            field="filteredContext",
        )
        typed_citations = self._owner_truth_context_items(
            materialization.get("typedCitations"),
            field="typedCitations",
        )
        fallbacks = self._owner_truth_fallbacks(materialization.get("fallbacks"))
        generation_text = generation.get("text")
        if not isinstance(generation_text, str):
            raise ValueError("owner truth generation context text is invalid")
        source_count = generation.get("sourceCount")
        if isinstance(source_count, bool) or not isinstance(source_count, int) or source_count < 0:
            raise ValueError("owner truth generation context sourceCount is invalid")
        if source_count > len(selected_context):
            raise ValueError("owner truth generation context sourceCount exceeds selected Context")
        if not isinstance(generation.get("contentHash"), str) or not generation.get("contentHash"):
            raise ValueError("owner truth generation context contentHash is invalid")
        if isinstance(generation.get("maxChars"), bool) or not isinstance(generation.get("maxChars"), int):
            raise ValueError("owner truth generation context maxChars is invalid")
        candidate_limit = retrieval.get("candidateLimit")
        selected_limit = retrieval.get("selectedLimit")
        candidate_count = retrieval.get("candidateCount")
        selected_count = retrieval.get("selectedCount")
        retrieval_latency_ms = retrieval.get("latencyMs")
        if any(
            isinstance(value, bool) or not isinstance(value, int) or value < 0
            for value in (
                candidate_limit,
                selected_limit,
                candidate_count,
                selected_count,
                retrieval_latency_ms,
            )
        ):
            raise ValueError("owner truth retrieval limits or counts are invalid")
        if candidate_count > candidate_limit or selected_count > selected_limit:
            raise ValueError("owner truth retrieval exceeded its bounded limits")
        if len(selected_context) != selected_count:
            raise ValueError("owner truth retrieval selectedCount does not match Context")
        if len(selected_context) > selected_limit:
            raise ValueError("owner truth selected Context exceeds retrieval limit")
        if len(generation_text) > int(generation["maxChars"]):
            raise ValueError("owner truth generation context exceeds maxChars")

        indexes = generation.get("selectedIndexes")
        if indexes is None and source_count in (0, len(selected_context)):
            indexes = list(range(source_count))
        if (not isinstance(indexes, list) or len(indexes) != source_count
                or any(type(i) is not int or not 0 <= i < len(selected_context) for i in indexes)
                or len(set(indexes)) != source_count):
            raise ValueError("invalid owner truth source positions")
        selected_for_generation = [selected_context[i] for i in indexes]
        source_refs = [
            {
                "source": "ownerTruthMemoryProjection",
                "refId": str(item.get("refId") or ""),
                "kind": str(item.get("kind") or "memory"),
                "contentHash": str((item.get("citation") or {}).get("contentHash") or ""),
            }
            for item in selected_for_generation
        ]
        if any(not item["refId"] or not item["contentHash"] for item in source_refs):
            raise ValueError("owner truth selected Context item lacks refId or contentHash")
        ranking_trace = [
            {
                "refId": str(item.get("refId") or ""),
                "source": str(item.get("source") or "owner-truth-memory-projection"),
                "selected": True,
                "reason": str(item.get("reason") or "confirmed_current_memory_version"),
                "rank": deepcopy(dict(item.get("rank") or {})),
            }
            for item in selected_context
        ]
        generation_context = {
            "version": str(generation.get("version") or "echo-context-v4-owner"),
            "text": generation_text,
            "sourceRefs": source_refs,
            "sourceCounts": {
                "archive": 0,
                "kbFact": 0,
                "persona": 0,
                "care": 0,
                "ownerTruthMemoryProjection": source_count,
            },
            "contentHash": str(generation["contentHash"]),
            "maxChars": int(generation["maxChars"]),
            "truncated": bool(generation.get("truncated")),
        }

        voice_profiles = self.store.list_voice_profiles(user_id)
        usable_voice_profile = self._first_usable_voice_profile(
            voice_profiles,
            persona_scope,
            digital_human_id,
            user_id,
        )
        runtime_config = RuntimeConfigService(self.settings).public_config()
        voice_runtime = runtime_config.get("voiceClone") or {}
        tencent_audio_drive = voice_runtime.get("tencentAudioDrive") or {}
        digital_human_runtime = runtime_config.get("digitalHuman") or {}
        synthesis_ready = bool(
            voice_runtime.get("synthesisProviderReady") and tencent_audio_drive.get("supported")
        )
        clone_ready = usable_voice_profile is not None and synthesis_ready
        digital_human_ready = bool(digital_human_runtime.get("realProviderReady"))
        if not selected_context and "owner_truth_context_no_eligible_personal_memory" not in fallbacks:
            fallbacks.append("owner_truth_context_no_eligible_personal_memory")
        if not clone_ready:
            fallbacks.append("voice_clone_not_ready")
        if not digital_human_ready:
            fallbacks.append("digital_human_not_ready")

        privacy_scope = self._privacy_scope(
            user_id=user_id,
            persona_scope="personal",
            digital_human_id=user_id,
            viewer_family_member_id=None,
            cross_scope_archive_included=False,
            family_viewer_active=False,
        )
        latency_ms = int((time.perf_counter() - started) * 1000)
        trace = self._trace_summary(
            archive_items=[],
            kb_graph={"facts": []},
            usable_voice_profile=usable_voice_profile,
            clone_ready=clone_ready,
            digital_human_ready=digital_human_ready,
            digital_human_provider_mode=digital_human_runtime.get("providerMode") or "mockContract",
            privacy_scope=privacy_scope,
            fallbacks=fallbacks,
            latency_ms=latency_ms,
            selected_context=selected_context,
            filtered_context=filtered_context,
            ranking_trace=ranking_trace,
        )
        trace.update(
            {
                "retrievalMode": str(retrieval.get("mode") or ""),
                "retrievalOutcome": str(retrieval.get("outcome") or ""),
                "retrievalCandidateCount": candidate_count,
                "retrievalSelectedCount": selected_count,
                "retrievalLatencyMs": retrieval_latency_ms,
                "retrievalLatencyBudgetMet": bool(retrieval.get("latencyBudgetMet")),
            }
        )
        context_authority = {
            "schemaVersion": str(authority.get("schemaVersion") or "owner-truth-context-authority-v1"),
            "mode": "ownerTruthConfirmedProjection",
            "cohort": str(authority.get("cohort") or "closedPilotAdultSelf"),
            "fallbackPolicy": str(authority.get("fallbackPolicy") or "failClosedNoLegacy"),
            "mixedAuthorityAllowed": bool(authority.get("mixedAuthorityAllowed", False)),
            "authorityGeneration": str(authority.get("authorityGeneration") or ""),
            "state": str(materialization.get("state") or authority.get("state") or "unavailable"),
            "source": str(authority["source"]),
            "vaultId": user_id,
            "authorityEpoch": authority.get("authorityEpoch"),
            "projectionCheckpoint": authority.get("projectionCheckpoint"),
            "contextHash": materialization.get("contextHash"),
            "materializationHash": materialization.get("materializationHash"),
            "legacyContextRead": False,
            "retrievalMode": str(retrieval.get("mode") or ""),
            "retrievalOutcome": str(retrieval.get("outcome") or ""),
            "candidateLimit": candidate_limit,
            "selectedLimit": selected_limit,
            "retrievalFallbackReason": retrieval.get("fallbackReason"),
        }
        trace["contextAuthority"] = deepcopy(context_authority)
        return {
            "schemaVersion": self.schema_version,
            "contextVersion": "echo-context-v4-owner",
            "traceId": "ctx_" + uuid.uuid4().hex[:24],
            "intent": intent,
            "userId": user_id,
            "query": query,
            "requestCorrelation": expected_correlation,
            "aiDisclosure": safety_decision.disclosure.model_dump(mode="json"),
            "safetyPolicy": safety_decision.model_dump(mode="json"),
            "persona": {
                "personaScope": "personal",
                "digitalHumanId": user_id,
                "lifecycleMode": lifecycle_mode,
                "viewerFamilyMemberID": None,
            },
            "memory": {
                "archiveItems": [],
                "kbPeople": [],
                "kbPlaces": [],
                "kbEvents": [],
                "kbFacts": [],
                "confirmedMemoryCitations": typed_citations,
            },
            "selectedContext": selected_context,
            "filteredContext": filtered_context,
            "rankingTrace": ranking_trace,
            "generationContext": generation_context,
            "care": {"latest": None, "viewerFamilyMemberID": None},
            "voice": {
                "cloneReady": clone_ready,
                "voiceProfileId": usable_voice_profile.get("voiceProfileId") if usable_voice_profile else None,
                "sampleStatus": usable_voice_profile.get("sampleStatus") if usable_voice_profile else "notProvided",
                "qualityAcceptanceRequired": bool(
                    usable_voice_profile.get("qualityAcceptanceRequired") if usable_voice_profile else False
                ),
                "synthesisProviderReady": synthesis_ready,
                "outputMode": "tencentAudioDrive",
            },
            "digitalHuman": {
                "sessionReady": digital_human_ready,
                "provider": digital_human_runtime.get("provider") or "tencent",
                "providerMode": digital_human_runtime.get("providerMode") or "mockContract",
                "driveModes": digital_human_runtime.get("driveModes") or [],
                "fallbackMode": digital_human_runtime.get("fallbackMode") or "audioOnly",
            },
            "policy": {
                "privacyMode": "standard",
                "canUseFamilyData": False,
                "familyViewerActive": False,
                "familyPersonaGrantActive": False,
                "careGrantActive": False,
                "canUseVoiceClone": clone_ready,
                "crossScopeArchiveIncluded": False,
                "privacyScope": privacy_scope,
                "contextAuthority": "ownerTruthConfirmedProjection",
            },
            "contextAuthority": context_authority,
            "trace": trace,
            "fallbacks": fallbacks,
            "debug": {
                "sourceCounts": {
                    "archiveItemsAvailable": 0,
                    "archiveItemsIncluded": 0,
                    "archiveItemsFiltered": 0,
                    "rankingTraceItems": len(ranking_trace),
                    "selectedContextTotal": len(selected_context),
                    "selectedContextOwnerTruthProjection": len(selected_context),
                    "voiceProfiles": len(voice_profiles),
                    "careSnapshotAvailable": 0,
                },
                "latencyMs": latency_ms,
            },
        }

    @staticmethod
    def _owner_truth_context_items(value: Any, *, field: str) -> List[Dict[str, Any]]:
        if not isinstance(value, list) or not all(isinstance(item, Mapping) for item in value):
            raise ValueError(f"owner truth context materialization {field} is invalid")
        if field == "filteredContext":
            return [ContextPacketBuilder._copy_filtered_item(item) for item in value]
        return [deepcopy(dict(item)) for item in value]

    @staticmethod
    def _copy_filtered_item(item: Mapping[str, Any]) -> Dict[str, Any]:
        # A large vault can have thousands of rejected rows per answer.
        # Copy their plain scalar fields and one-level citation dictionaries.
        # Preserve deepcopy semantics for aliases, extensions and nested data.
        row = dict(item)
        scalars = (str, int, bool, float, type(None))
        copied = {}
        for key, val in row.items():
            if type(key) is not str:
                return deepcopy(dict(item))
            if type(val) in scalars:
                continue
            if type(val) is not dict or not all(
                type(k) is str and type(v) in scalars for k, v in val.items()
            ):
                return deepcopy(dict(item))
            if id(val) not in copied:
                copied[id(val)] = val.copy()
            row[key] = copied[id(val)]
        return row

    @staticmethod
    def _owner_truth_fallbacks(value: Any) -> List[str]:
        if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
            raise ValueError("owner truth context materialization fallbacks are invalid")
        return list(value)

    def _neutral_safety_packet(
        self,
        *,
        started: float,
        user_id: str,
        intent: str,
        query: str,
        persona_scope: str,
        digital_human_id: str,
        lifecycle_mode: str,
        viewer_family_member_id: Optional[str],
        safety_decision: SafetyDecision,
    ) -> Dict[str, Any]:
        """Return a value-free packet before any memory or provider authority is read."""

        latency_ms = int((time.perf_counter() - started) * 1000)
        family_viewer_active = False
        privacy_scope = self._neutral_safety_privacy_scope()
        fallbacks = ["neutral_safety_mode"]
        generation_context = self._build_generation_context(
            selected_context=[],
            archive_candidates=[],
            kb_graph={"facts": []},
            care_snapshot=None,
        )
        trace = self._trace_summary(
            archive_items=[],
            kb_graph={"facts": []},
            usable_voice_profile=None,
            clone_ready=False,
            digital_human_ready=False,
            digital_human_provider_mode="blockedBySafetyPolicy",
            privacy_scope=privacy_scope,
            fallbacks=fallbacks,
            latency_ms=latency_ms,
            selected_context=[],
            filtered_context=[],
            ranking_trace=[],
        )
        return {
            "schemaVersion": self.schema_version,
            "contextVersion": "echo-context-v2",
            "traceId": "ctx_" + uuid.uuid4().hex[:24],
            "intent": intent,
            "userId": user_id,
            "query": "",
            "requestCorrelation": self._request_correlation(intent=intent, query=query),
            "containsRawExpression": False,
            "aiDisclosure": safety_decision.disclosure.model_dump(mode="json"),
            "safetyPolicy": safety_decision.model_dump(mode="json"),
            "persona": {
                "personaScope": "neutralSafety",
                "digitalHumanId": None,
                "lifecycleMode": "neutralSafety",
                "viewerFamilyMemberID": None,
                "authority": "deniedBySafetyPolicy",
            },
            "memory": {
                "archiveItems": [],
                "kbPeople": [],
                "kbPlaces": [],
                "kbEvents": [],
                "kbFacts": [],
            },
            "selectedContext": [],
            "filteredContext": [],
            "rankingTrace": [],
            "generationContext": generation_context,
            "care": {
                "latest": None,
                "viewerFamilyMemberID": viewer_family_member_id,
            },
            "voice": {
                "cloneReady": False,
                "voiceProfileId": None,
                "sampleStatus": "blockedBySafetyPolicy",
                "qualityAcceptanceRequired": False,
                "synthesisProviderReady": False,
                "outputMode": "textOnly",
            },
            "digitalHuman": {
                "sessionReady": False,
                "provider": "none",
                "providerMode": "blockedBySafetyPolicy",
                "driveModes": [],
                "fallbackMode": "neutralSafetyText",
            },
            "policy": {
                "privacyMode": "standard",
                "safetyMode": "neutralSafetyText",
                "canUsePersona": False,
                "canUseFamilyData": False,
                "familyViewerActive": family_viewer_active,
                "canUseVoiceClone": False,
                "crossScopeArchiveIncluded": False,
                "privacyScope": privacy_scope,
            },
            "trace": trace,
            "fallbacks": fallbacks,
            "debug": {
                "sourceCounts": {
                    "archiveItemsAvailable": 0,
                    "archiveItemsIncluded": 0,
                    "archiveItemsFiltered": 0,
                    "rankingTraceItems": 0,
                    "selectedContextTotal": 0,
                    "selectedContextArchive": 0,
                    "selectedContextKbFacts": 0,
                    "selectedContextPersona": 0,
                    "selectedContextCare": 0,
                    "kbPeople": 0,
                    "kbPlaces": 0,
                    "kbEvents": 0,
                    "kbFacts": 0,
                    "voiceProfiles": 0,
                    "careSnapshotAvailable": 0,
                },
                "latencyMs": latency_ms,
            },
        }

    @staticmethod
    def _neutral_safety_privacy_scope() -> Dict[str, Any]:
        return {
            "scope": "neutralSafety",
            "scopeLabel": "neutralSafety",
            "viewerUserId": None,
            "ownerUserId": None,
            "digitalHumanId": None,
            "viewerFamilyMemberID": None,
            "allowedArchiveScopes": [],
            "allowedDigitalHumanIds": [],
            "canUseFamilyData": False,
            "familyViewerActive": False,
            "crossScopeArchiveIncluded": False,
        }

    @staticmethod
    def _required_text(payload: Dict[str, Any], key: str) -> str:
        value = str(payload.get(key) or "").strip()
        if not value:
            raise ValueError(f"{key} is required")
        return value

    @staticmethod
    def _text(value: Any, default: str) -> str:
        text = str(value or "").strip()
        return text or default

    @classmethod
    def _request_correlation(cls, *, intent: str, query: str) -> Dict[str, Any]:
        """Return a value-free fingerprint for one Context build request.

        The packet remains backward compatible.  QA parity code can use this
        additive field to reject a delayed response without retaining or
        exporting user text. Neutral safety packets keep their visible query
        blank while retaining only the submitted request fingerprint.
        """

        normalized_intent = cls._text(intent, "echo_chat")
        normalized_query = cls._text(query, "")
        return {
            "schemaVersion": cls.request_correlation_schema_version,
            "intent": normalized_intent,
            "queryHash": (
                hashlib.sha256(normalized_query.encode("utf-8")).hexdigest()
                if normalized_query
                else None
            ),
            "queryLength": len(normalized_query),
        }

    @staticmethod
    def _optional_text(value: Any) -> Optional[str]:
        text = str(value or "").strip()
        return text or None

    @staticmethod
    def _normal_persona_scope(value: Any) -> str:
        scope = str(value or "personal").strip()
        return "family" if scope == "family" else "personal"

    def _latest_care_snapshot(
        self,
        user_id: str,
        persona_scope: str,
        viewer_family_member_id: Optional[str],
    ) -> Optional[Dict[str, Any]]:
        if viewer_family_member_id:
            return self.store.get_latest_care_snapshot(user_id, viewer_family_member_id=viewer_family_member_id)
        return self.store.get_latest_care_snapshot(user_id)

    @staticmethod
    def _care_viewer_authorized(
        *,
        user_id: str,
        persona_scope: str,
        digital_human_id: str,
        viewer_family_member_id: Optional[str],
        care_grant_active: bool,
    ) -> bool:
        if viewer_family_member_id:
            return care_grant_active
        return persona_scope == "personal" and digital_human_id == user_id

    @staticmethod
    def _summarized_care_snapshot(item: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if not isinstance(item, dict):
            return None
        snapshot = item.get("snapshot")
        if not isinstance(snapshot, dict):
            return {
                key: deepcopy(item[key])
                for key in ("id", "userId", "viewerFamilyMemberID", "createdAt")
                if key in item
            }

        safe_snapshot = {
            key: deepcopy(snapshot[key])
            for key in ("riskLevel", "summary", "suggestions", "trendSummary", "metadataOnly", "contentRedacted")
            if key in snapshot
        }
        summarized = {
            key: deepcopy(item[key])
            for key in ("id", "userId", "viewerFamilyMemberID", "createdAt")
            if key in item
        }
        summarized["snapshot"] = safe_snapshot
        return summarized

    def _archive_matches_scope(
        self,
        item: Dict[str, Any],
        *,
        user_id: str,
        persona_scope: str,
        digital_human_id: str,
    ) -> bool:
        item_scope = self._normal_persona_scope(item.get("personaScope"))
        item_digital_human_id = self._text(item.get("digitalHumanId"), user_id)
        if persona_scope == "family":
            return item_scope == "family" and item_digital_human_id == digital_human_id
        return item_scope == "personal" and item_digital_human_id in {user_id, digital_human_id}

    def _build_archive_context(
        self,
        archive_items: List[Dict[str, Any]],
        *,
        user_id: str,
        persona_scope: str,
        digital_human_id: str,
        viewer_family_member_id: Optional[str],
        family_relationship_active: bool,
        family_persona_grant_active: bool,
        query: str,
    ) -> Dict[str, Any]:
        candidates: List[Dict[str, Any]] = []
        filtered_context: List[Dict[str, Any]] = []

        for index, item in enumerate(archive_items):
            reason = self._archive_filter_reason(
                item,
                user_id=user_id,
                persona_scope=persona_scope,
                digital_human_id=digital_human_id,
                viewer_family_member_id=viewer_family_member_id,
                family_relationship_active=family_relationship_active,
                family_persona_grant_active=family_persona_grant_active,
            )
            if reason:
                filtered_context.append(self._filtered_archive_context(item, reason))
                continue

            candidate = self._archive_candidate(item, query=query, original_index=index)
            if candidate is None:
                filtered_context.append(self._filtered_archive_context(item, "empty_context"))
                continue
            candidates.append(candidate)

        candidates.sort(key=lambda item: (-item["score"], item["originalIndex"], item["refId"]))
        selected_candidates = candidates[:8]

        return {
            "archiveItems": [self._archive_summary(candidate["item"]) for candidate in selected_candidates],
            "filteredContext": filtered_context,
            "traceCandidates": selected_candidates,
        }

    def _archive_filter_reason(
        self,
        item: Dict[str, Any],
        *,
        user_id: str,
        persona_scope: str,
        digital_human_id: str,
        viewer_family_member_id: Optional[str],
        family_relationship_active: bool,
        family_persona_grant_active: bool,
    ) -> Optional[str]:
        if viewer_family_member_id and not family_relationship_active:
            return "family_viewer_not_active"

        if str(item.get("kind") or "").strip() == "timeLetter":
            delivery_state = self._time_letter_delivery_state(item)
            if delivery_state in {"draft", "editing"}:
                return "time_letter_draft"
            if viewer_family_member_id and not self._time_letter_targets_viewer(
                item, viewer_family_member_id
            ):
                return "time_letter_recipient_mismatch"
            if viewer_family_member_id and self._time_letter_opens_in_future(item):
                return "time_letter_not_open_for_recipient"
            if self._time_letter_opens_in_future(item):
                return "time_letter_not_due"
            if viewer_family_member_id and not self._family_access_allowed(
                user_id=user_id,
                viewer_family_member_id=viewer_family_member_id,
                purpose=AccessGrantPurpose.TIME_LETTER_READ,
                resource_type=ResourceScopeType.TIME_LETTER,
                resource_id=str(item.get("id") or ""),
            ):
                return "time_letter_grant_required"
        elif viewer_family_member_id and not family_persona_grant_active:
            return "family_persona_grant_required"

        if not self._archive_matches_scope(
            item,
            user_id=user_id,
            persona_scope=persona_scope,
            digital_human_id=digital_human_id,
        ):
            return "scope_mismatch"

        analysis_status = str(item.get("analysisStatus") or "").strip()
        if analysis_status == "failed" and not self._archive_has_usable_context(item):
            return "analysis_failed_empty_context"

        if not self._archive_has_usable_context(item):
            return "empty_context"
        return None

    @staticmethod
    def _filtered_archive_context(item: Dict[str, Any], reason: str) -> Dict[str, Any]:
        return {
            "source": "archive",
            "refId": str(item.get("id") or ""),
            "kind": str(item.get("kind") or "unknown"),
            "reason": reason,
            "analysisStatus": str(item.get("analysisStatus") or "unknown"),
            "personaScope": str(item.get("personaScope") or "personal"),
            "digitalHumanId": str(item.get("digitalHumanId") or ""),
        }

    def _archive_candidate(
        self,
        item: Dict[str, Any],
        *,
        query: str,
        original_index: int,
    ) -> Optional[Dict[str, Any]]:
        text_fields = self._archive_text_fields(item)
        clue_fields = self._archive_clue_fields(item)
        if not text_fields and not any(clue_fields.values()):
            return None

        score_breakdown = self._archive_score_breakdown(text_fields, clue_fields, query)
        score = sum(score_breakdown.values())
        return {
            "item": item,
            "source": "archive",
            "refId": str(item.get("id") or ""),
            "kind": str(item.get("kind") or "unknown"),
            "title": self._optional_text(item.get("title")),
            "reason": "scope_and_relevance_match",
            "score": score,
            "scoreBreakdown": score_breakdown,
            "confidence": round(min(0.98, max(0.25, score / 100.0)), 2),
            "originalIndex": original_index,
            "analysisStatus": str(item.get("analysisStatus") or "unknown"),
            "signals": {
                "hasUserText": bool(text_fields),
                "peopleCount": len(clue_fields["people"]),
                "locationCount": len(clue_fields["locations"]),
                "sceneCount": len(clue_fields["scenes"]),
                "tagCount": len(clue_fields["tags"]),
            },
        }

    def _supplemental_context_candidates(
        self,
        *,
        kb_graph: Dict[str, Any],
        user_id: str,
        persona_scope: str,
        digital_human_id: str,
        lifecycle_mode: str,
        viewer_family_member_id: Optional[str],
        family_viewer_active: bool,
        care_snapshot: Optional[Dict[str, Any]],
        query: str,
    ) -> Dict[str, Any]:
        candidates: List[Dict[str, Any]] = []
        filtered_context: List[Dict[str, Any]] = []
        kb_fact_context = self._kb_fact_candidates(
            kb_graph,
            query=query,
            user_id=user_id,
            persona_scope=persona_scope,
            digital_human_id=digital_human_id,
        )
        candidates.extend(kb_fact_context["candidates"])
        filtered_context.extend(kb_fact_context["filteredContext"])
        candidates.append(
            self._persona_candidate(
                persona_scope=persona_scope,
                digital_human_id=digital_human_id,
                lifecycle_mode=lifecycle_mode,
                viewer_family_member_id=viewer_family_member_id,
                family_viewer_active=family_viewer_active,
            )
        )
        care_candidate = self._care_candidate(care_snapshot, query=query)
        if care_candidate is not None:
            candidates.append(care_candidate)
        return {
            "candidates": candidates,
            "filteredContext": filtered_context,
            "kbFacts": kb_fact_context["kbFacts"],
        }

    def _kb_fact_candidates(
        self,
        kb_graph: Dict[str, Any],
        *,
        query: str,
        user_id: str,
        persona_scope: str,
        digital_human_id: str,
    ) -> Dict[str, List[Dict[str, Any]]]:
        candidates: List[Dict[str, Any]] = []
        filtered_context: List[Dict[str, Any]] = []
        eligible_facts: List[Dict[str, Any]] = []
        facts = kb_graph.get("facts") or []
        for index, fact in enumerate(facts):
            if not isinstance(fact, dict):
                continue
            statement = str(fact.get("statement") or "").strip()
            if not statement:
                continue
            ref_id = str(fact.get("id") or f"kb_fact_{index + 1}").strip()
            persona_filter_reason = self._kb_fact_persona_filter_reason(
                fact,
                user_id=user_id,
                persona_scope=persona_scope,
                digital_human_id=digital_human_id,
            )
            if persona_filter_reason:
                filtered_context.append(
                    self._filtered_kb_fact_context(fact, ref_id, persona_filter_reason)
                )
                continue
            if not self._generation_allowed(fact):
                filtered_context.append(
                    self._filtered_kb_fact_context(
                        fact, ref_id, "kb_fact_privacy_scope_not_generation_allowed"
                    )
                )
                continue
            if not self._kb_fact_confidence_allows_generation(fact):
                filtered_context.append(
                    self._filtered_kb_fact_context(fact, ref_id, "kb_fact_low_confidence")
                )
                continue
            if not self._kb_fact_evidence_allows_generation(fact, persona_scope=persona_scope):
                filtered_context.append(
                    self._filtered_kb_fact_context(
                        fact, ref_id, "kb_fact_evidence_status_not_allowed"
                    )
                )
                continue
            score_breakdown = {
                "base": 32,
                "userText": 12,
                "analysisSignals": 0,
                "queryMatch": self._query_match_score([statement], {}, query),
            }
            score = sum(score_breakdown.values())
            candidates.append(
                {
                    "source": "kbFact",
                    "refId": ref_id,
                    "kind": "fact",
                    "title": statement[:80],
                    "reason": "kblite_fact_available",
                    "score": score,
                    "scoreBreakdown": score_breakdown,
                    "confidence": round(min(0.95, max(0.3, score / 100.0)), 2),
                    "originalIndex": 2000 + index,
                    "analysisStatus": "notApplicable",
                    "signals": {
                        "statementAvailable": True,
                    },
                }
            )
            eligible_facts.append(fact)
            if len(candidates) >= 8:
                break
        return {
            "candidates": candidates,
            "filteredContext": filtered_context,
            "kbFacts": eligible_facts,
        }

    @classmethod
    def _kb_fact_persona_filter_reason(
        cls,
        fact: Dict[str, Any],
        *,
        user_id: str,
        persona_scope: str,
        digital_human_id: str,
    ) -> Optional[str]:
        owner_user_id = cls._optional_text(fact.get("ownerUserId"))
        fact_scope = cls._normal_kb_fact_persona_scope(fact.get("personaScope"))
        fact_digital_human_id = cls._optional_text(fact.get("digitalHumanId"))

        if persona_scope == "family":
            if owner_user_id is None or fact_scope is None or fact_digital_human_id is None:
                return "kb_fact_family_metadata_missing"
            if owner_user_id != user_id:
                return "kb_fact_owner_user_id_mismatch"
            if fact_scope != "family":
                return "kb_fact_persona_scope_mismatch"
            if fact_digital_human_id != digital_human_id:
                return "kb_fact_digital_human_id_mismatch"
            return None

        if digital_human_id != user_id:
            return "kb_fact_digital_human_id_mismatch"
        if owner_user_id is not None and owner_user_id != user_id:
            return "kb_fact_owner_user_id_mismatch"
        if fact_scope is not None and fact_scope != "personal":
            return "kb_fact_persona_scope_mismatch"
        if fact_digital_human_id is not None and fact_digital_human_id != user_id:
            return "kb_fact_digital_human_id_mismatch"
        return None

    @classmethod
    def _normal_kb_fact_persona_scope(cls, value: Any) -> Optional[str]:
        scope = cls._optional_text(value)
        if scope is None:
            return None
        normalized = scope.lower()
        if normalized in {"personal", "self"}:
            return "personal"
        if normalized == "family":
            return "family"
        return normalized

    @staticmethod
    def _filtered_kb_fact_context(
        fact: Dict[str, Any],
        ref_id: str,
        reason: str,
    ) -> Dict[str, Any]:
        return {
            "source": "kbFact",
            "refId": ref_id,
            "kind": "fact",
            "reason": reason,
            "confidence": str(fact.get("confidence") or "unknown"),
            "ownerUserId": str(fact.get("ownerUserId") or ""),
            "personaScope": str(fact.get("personaScope") or ""),
            "digitalHumanId": str(fact.get("digitalHumanId") or ""),
            "evidenceStatus": str(fact.get("evidenceStatus") or ""),
        }

    @staticmethod
    def _persona_candidate(
        *,
        persona_scope: str,
        digital_human_id: str,
        lifecycle_mode: str,
        viewer_family_member_id: Optional[str],
        family_viewer_active: bool,
    ) -> Dict[str, Any]:
        score_breakdown = {
            "base": 36,
            "userText": 0,
            "analysisSignals": 12,
            "queryMatch": 0,
        }
        score = sum(score_breakdown.values())
        return {
            "source": "persona",
            "refId": f"persona:{persona_scope}:{digital_human_id}",
            "kind": lifecycle_mode,
            "title": f"{persona_scope}:{digital_human_id}",
            "reason": "active_persona_scope",
            "score": score,
            "scoreBreakdown": score_breakdown,
            "confidence": 0.7,
            "originalIndex": 3000,
            "analysisStatus": "notApplicable",
            "signals": {
                "personaScope": persona_scope,
                "digitalHumanId": digital_human_id,
                "lifecycleMode": lifecycle_mode,
                "viewerFamilyMemberID": viewer_family_member_id,
                "familyViewerActive": family_viewer_active,
            },
        }

    def _care_candidate(self, care_snapshot: Optional[Dict[str, Any]], *, query: str) -> Optional[Dict[str, Any]]:
        if not isinstance(care_snapshot, dict):
            return None
        snapshot = care_snapshot.get("snapshot")
        if not isinstance(snapshot, dict):
            return None
        summary = str(snapshot.get("summary") or "").strip()
        trend_summary = str(snapshot.get("trendSummary") or "").strip()
        risk_level = str(snapshot.get("riskLevel") or "").strip()
        suggestions = snapshot.get("suggestions") if isinstance(snapshot.get("suggestions"), list) else []
        searchable_text = [text for text in [summary, trend_summary, risk_level] if text]
        score_breakdown = {
            "base": 34,
            "userText": 10 if searchable_text else 0,
            "analysisSignals": 8 if risk_level else 0,
            "queryMatch": self._query_match_score(searchable_text, {}, query),
        }
        score = sum(score_breakdown.values())
        return {
            "source": "care",
            "refId": "care:latest",
            "kind": "snapshot",
            "title": summary[:80] if summary else risk_level or "care snapshot",
            "reason": "care_snapshot_summary_available",
            "score": score,
            "scoreBreakdown": score_breakdown,
            "confidence": round(min(0.92, max(0.3, score / 100.0)), 2),
            "originalIndex": 4000,
            "analysisStatus": "notApplicable",
            "signals": {
                "snapshotId": str(care_snapshot.get("id") or ""),
                "riskLevel": risk_level,
                "hasSummary": bool(summary),
                "suggestionsCount": len(suggestions),
                "hasTrendSummary": bool(trend_summary),
            },
        }

    def _rank_context_candidates(self, candidates: List[Dict[str, Any]]) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        ranked = sorted(candidates, key=lambda item: (-item["score"], item["originalIndex"], item["refId"]))
        selected = [
            self._selected_context_entry(candidate, rank=index + 1)
            for index, candidate in enumerate(ranked[:16])
        ]
        ranking = [
            self._ranking_trace_entry(candidate, rank=index + 1)
            for index, candidate in enumerate(ranked[:24])
        ]
        return selected, ranking

    def _build_generation_context(
        self,
        *,
        selected_context: List[Dict[str, Any]],
        archive_candidates: List[Dict[str, Any]],
        kb_graph: Dict[str, Any],
        care_snapshot: Optional[Dict[str, Any]],
    ) -> Dict[str, Any]:
        archive_by_ref: Dict[str, Dict[str, Any]] = {}
        for candidate in archive_candidates:
            item = candidate.get("item")
            ref_id = str(candidate.get("refId") or "").strip()
            if ref_id and isinstance(item, dict) and self._generation_allowed(item):
                archive_by_ref.setdefault(ref_id, item)

        kb_fact_by_ref: Dict[str, Dict[str, Any]] = {}
        for index, fact in enumerate(kb_graph.get("facts") or []):
            if (
                not isinstance(fact, dict)
                or not self._generation_allowed(fact)
                or not self._kb_fact_confidence_allows_generation(fact)
            ):
                continue
            statement = self._generation_text_value(fact.get("statement"))
            if not statement:
                continue
            ref_id = str(fact.get("id") or f"kb_fact_{index + 1}").strip()
            if ref_id:
                kb_fact_by_ref.setdefault(ref_id, fact)
            if len(kb_fact_by_ref) >= 8:
                break

        rendered_entries: List[tuple[Dict[str, str], str]] = []
        seen_refs = set()
        for selected in selected_context:
            source = str(selected.get("source") or "").strip()
            ref_id = str(selected.get("refId") or "").strip()
            ref_key = (source, ref_id)
            if source not in self.generation_context_sources or not ref_id or ref_key in seen_refs:
                continue

            line = ""
            if source == "archive":
                line = self._archive_generation_line(archive_by_ref.get(ref_id))
            elif source == "kbFact":
                line = self._kb_fact_generation_line(kb_fact_by_ref.get(ref_id))
            elif source == "persona":
                line = self._persona_generation_line(selected)
            elif source == "care" and ref_id == "care:latest":
                line = self._care_generation_line(care_snapshot)
            if not line:
                continue

            seen_refs.add(ref_key)
            rendered_entries.append(
                (
                    {
                        "source": source,
                        "refId": ref_id,
                        "kind": str(selected.get("kind") or "unknown"),
                    },
                    line,
                )
            )

        text, source_refs, truncated = self._bounded_generation_text(rendered_entries)
        source_counts = {source: 0 for source in self.generation_context_sources}
        for source_ref in source_refs:
            source = source_ref["source"]
            source_counts[source] += 1

        return {
            "version": self.generation_context_version,
            "text": text,
            "sourceRefs": source_refs,
            "sourceCounts": source_counts,
            "contentHash": "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "maxChars": self.generation_context_max_chars,
            "truncated": truncated,
        }

    @staticmethod
    def _generation_allowed(item: Dict[str, Any]) -> bool:
        privacy_metadata = item.get("privacyMetadata")
        if not isinstance(privacy_metadata, dict):
            return False
        return str(privacy_metadata.get("scope") or "") in AI_PROCESSABLE_SCOPES

    @staticmethod
    def _kb_fact_confidence_allows_generation(fact: Dict[str, Any]) -> bool:
        return str(fact.get("confidence") or "").strip().lower() in {"high", "confirmed"}

    @staticmethod
    def _kb_fact_evidence_allows_generation(
        fact: Dict[str, Any],
        *,
        persona_scope: str,
    ) -> bool:
        evidence_status = str(fact.get("evidenceStatus") or "").strip().lower()
        if not evidence_status:
            return persona_scope == "personal"
        return evidence_status in {"observed", "confirmed"}

    @staticmethod
    def _generation_text_value(value: Any) -> str:
        return " ".join(str(value or "").split())

    @classmethod
    def _generation_text_list(cls, value: Any) -> List[str]:
        if not isinstance(value, list):
            return []
        result: List[str] = []
        for entry in value:
            text = cls._generation_text_value(entry)
            if text and text not in result:
                result.append(text)
        return result

    @classmethod
    def _archive_generation_line(cls, item: Optional[Dict[str, Any]]) -> str:
        if not isinstance(item, dict):
            return ""

        parts: List[str] = []
        for key, label in (("title", "title"), ("note", "note"), ("description", "description")):
            text = cls._generation_text_value(item.get(key))
            if text:
                parts.append(f"{label}={text}")
        for key, label in (
            ("detectedPeople", "people"),
            ("detectedLocations", "locations"),
            ("detectedScenes", "scenes"),
            ("tags", "tags"),
        ):
            values = cls._generation_text_list(item.get(key))
            if values:
                parts.append(f"{label}={', '.join(values)}")
        if not parts:
            return ""

        kind = cls._generation_text_value(item.get("kind")) or "unknown"
        return f"[archive] kind={kind}; " + "; ".join(parts)

    @classmethod
    def _kb_fact_generation_line(cls, fact: Optional[Dict[str, Any]]) -> str:
        if not isinstance(fact, dict):
            return ""
        statement = cls._generation_text_value(fact.get("statement"))
        return f"[kbFact] {statement}" if statement else ""

    @classmethod
    def _persona_generation_line(cls, selected: Dict[str, Any]) -> str:
        signals = selected.get("signals")
        if not isinstance(signals, dict):
            return ""
        parts = []
        for key, label in (("personaScope", "scope"), ("lifecycleMode", "lifecycle")):
            text = cls._generation_text_value(signals.get(key))
            if text:
                parts.append(f"{label}={text}")
        return "[persona] " + "; ".join(parts) if parts else ""

    @classmethod
    def _care_generation_line(cls, care_snapshot: Optional[Dict[str, Any]]) -> str:
        if not isinstance(care_snapshot, dict):
            return ""
        snapshot = care_snapshot.get("snapshot")
        if not isinstance(snapshot, dict):
            return ""

        parts: List[str] = []
        for key, label in (("riskLevel", "risk"), ("summary", "summary"), ("trendSummary", "trend")):
            text = cls._generation_text_value(snapshot.get(key))
            if text:
                parts.append(f"{label}={text}")
        suggestions = cls._generation_text_list(snapshot.get("suggestions"))
        if suggestions:
            parts.append(f"suggestions={'; '.join(suggestions)}")
        return "[care] " + "; ".join(parts) if parts else ""

    @classmethod
    def _bounded_generation_text(
        cls,
        entries: List[tuple[Dict[str, str], str]],
    ) -> tuple[str, List[Dict[str, str]], bool]:
        lines: List[str] = []
        source_refs: List[Dict[str, str]] = []
        truncated = False
        current_length = 0

        for source_ref, line in entries:
            separator_length = 1 if lines else 0
            available = cls.generation_context_max_chars - current_length - separator_length
            if available <= 0:
                truncated = True
                break
            if len(line) > available:
                truncated = True
                if not lines:
                    lines.append(line[:available])
                    source_refs.append(source_ref)
                break
            lines.append(line)
            source_refs.append(source_ref)
            current_length += separator_length + len(line)

        return "\n".join(lines), source_refs, truncated

    @staticmethod
    def _selected_context_entry(candidate: Dict[str, Any], *, rank: int) -> Dict[str, Any]:
        return {
            "source": candidate["source"],
            "refId": candidate["refId"],
            "kind": candidate["kind"],
            "title": candidate.get("title"),
            "rank": rank,
            "reason": candidate["reason"],
            "score": candidate["score"],
            "confidence": candidate["confidence"],
            "analysisStatus": candidate["analysisStatus"],
            "signals": deepcopy(candidate["signals"]),
        }

    @staticmethod
    def _ranking_trace_entry(candidate: Dict[str, Any], *, rank: int) -> Dict[str, Any]:
        return {
            "source": candidate["source"],
            "refId": candidate["refId"],
            "kind": candidate["kind"],
            "rank": rank,
            "score": candidate["score"],
            "scoreBreakdown": deepcopy(candidate["scoreBreakdown"]),
            "reason": candidate["reason"],
        }

    def _archive_score_breakdown(
        self,
        text_fields: List[str],
        clue_fields: Dict[str, List[str]],
        query: str,
    ) -> Dict[str, int]:
        breakdown = {
            "base": 40,
            "userText": 16 if text_fields else 0,
            "analysisSignals": min(24, 4 * sum(len(values) for values in clue_fields.values())),
            "queryMatch": self._query_match_score(text_fields, clue_fields, query),
        }
        return breakdown

    @staticmethod
    def _query_match_score(
        text_fields: List[str],
        clue_fields: Dict[str, List[str]],
        query: str,
    ) -> int:
        normalized_query = str(query or "").strip()
        if not normalized_query:
            return 0

        searchable_values = text_fields + [
            value
            for values in clue_fields.values()
            for value in values
        ]
        score = 0
        for value in searchable_values:
            text = str(value or "").strip()
            if not text:
                continue
            if text in normalized_query or normalized_query in text:
                score += 8
        return min(score, 24)

    def _archive_has_usable_context(self, item: Dict[str, Any]) -> bool:
        return bool(self._archive_text_fields(item) or any(self._archive_clue_fields(item).values()))

    @staticmethod
    def _archive_text_fields(item: Dict[str, Any]) -> List[str]:
        values = []
        for key in ("note", "description", "title"):
            text = str(item.get(key) or "").strip()
            if text:
                values.append(text)
        return values

    @staticmethod
    def _archive_clue_fields(item: Dict[str, Any]) -> Dict[str, List[str]]:
        def string_list(key: str) -> List[str]:
            value = item.get(key)
            if not isinstance(value, list):
                return []
            return [str(entry).strip() for entry in value if str(entry or "").strip()]

        return {
            "people": string_list("detectedPeople"),
            "locations": string_list("detectedLocations"),
            "scenes": string_list("detectedScenes"),
            "tags": string_list("tags"),
        }

    @staticmethod
    def _time_letter_delivery_state(item: Dict[str, Any]) -> str:
        metadata = item.get("metadata")
        metadata_state = ""
        if isinstance(metadata, dict):
            metadata_state = str(
                metadata.get("deliveryState")
                or metadata.get("deliveryStatus")
                or metadata.get("timeLetterStatus")
                or ""
            ).strip()
        return str(
            item.get("deliveryState")
            or item.get("deliveryStatus")
            or metadata_state
            or ""
        ).strip()

    @staticmethod
    def _time_letter_targets_viewer(item: Dict[str, Any], viewer_family_member_id: str) -> bool:
        viewer_id = str(viewer_family_member_id or "").strip()
        if not viewer_id:
            return False

        recipients = item.get("recipients")
        if isinstance(recipients, list):
            for recipient in recipients:
                if not isinstance(recipient, dict):
                    continue
                if str(recipient.get("id") or "").strip() == viewer_id:
                    return True

        metadata = item.get("metadata")
        if isinstance(metadata, dict):
            recipient_ids = str(metadata.get("recipientIds") or "").strip()
            if recipient_ids:
                tokens = {
                    token.strip()
                    for token in recipient_ids.replace(",", "|").split("|")
                    if token.strip()
                }
                return viewer_id in tokens

        return False

    @staticmethod
    def _time_letter_opens_in_future(item: Dict[str, Any]) -> bool:
        metadata = item.get("metadata")
        metadata_open_at = ""
        if isinstance(metadata, dict):
            metadata_open_at = str(metadata.get("openAt") or "").strip()
        raw_open_at = str(item.get("openAt") or metadata_open_at).strip()
        if not raw_open_at:
            return False
        normalized = raw_open_at.replace("Z", "+00:00")
        try:
            open_at = datetime.fromisoformat(normalized)
        except ValueError:
            return False
        if open_at.tzinfo is None:
            open_at = open_at.replace(tzinfo=timezone.utc)
        return open_at > datetime.now(timezone.utc)

    def _family_relationship_active(self, user_id: str, viewer_family_member_id: Optional[str]) -> bool:
        if viewer_family_member_id is None:
            return True
        viewer_id = str(viewer_family_member_id or "").strip()
        if not viewer_id:
            return True
        relationship = self.store.get_family_relationship_by_member(user_id, viewer_id)
        return bool(relationship and relationship.get("status") == "accepted")

    def _family_access_allowed(
        self,
        *,
        user_id: str,
        viewer_family_member_id: Optional[str],
        purpose: AccessGrantPurpose,
        resource_type: ResourceScopeType,
        resource_id: Optional[str] = None,
    ) -> bool:
        if viewer_family_member_id is None:
            return True
        viewer_id = str(viewer_family_member_id or "").strip()
        if not viewer_id:
            return True
        relationship = self.store.get_family_relationship_by_member(user_id, viewer_id)
        if not relationship:
            return False
        grantee_subject_id = str(relationship.get("memberSubjectId") or "").strip()
        if not grantee_subject_id:
            return False
        decision = DelegatedAccessService(self.store).authorize(
            owner_subject_id=user_id,
            grantee_subject_id=grantee_subject_id,
            family_member_id=viewer_id,
            purpose=purpose,
            operation=GrantOperation.READ,
            resource_type=resource_type,
            resource_id=resource_id,
        )
        return decision.allowed

    def _has_cross_scope_archive(
        self,
        items: List[Dict[str, Any]],
        *,
        persona_scope: str,
        digital_human_id: str,
        user_id: str,
    ) -> bool:
        return any(
            not self._archive_matches_scope(
                item,
                user_id=user_id,
                persona_scope=persona_scope,
                digital_human_id=digital_human_id,
            )
            for item in items
        )

    def _privacy_scope(
        self,
        *,
        user_id: str,
        persona_scope: str,
        digital_human_id: str,
        viewer_family_member_id: Optional[str],
        cross_scope_archive_included: bool,
        family_viewer_active: bool,
    ) -> Dict[str, Any]:
        if persona_scope == "family":
            allowed_archive_scopes = ["family"]
            allowed_digital_human_ids = [digital_human_id]
            scope_label = f"family:{digital_human_id}"
        else:
            allowed_archive_scopes = ["personal"]
            allowed_digital_human_ids = sorted({user_id, digital_human_id})
            scope_label = f"personal:{digital_human_id}"

        return {
            "scope": persona_scope,
            "scopeLabel": scope_label,
            "viewerUserId": user_id,
            "ownerUserId": user_id,
            "digitalHumanId": digital_human_id,
            "viewerFamilyMemberID": viewer_family_member_id,
            "allowedArchiveScopes": allowed_archive_scopes,
            "allowedDigitalHumanIds": allowed_digital_human_ids,
            "canUseFamilyData": persona_scope == "family" and family_viewer_active,
            "familyViewerActive": family_viewer_active,
            "crossScopeArchiveIncluded": cross_scope_archive_included,
        }

    @staticmethod
    def _trace_summary(
        *,
        archive_items: List[Dict[str, Any]],
        kb_graph: Dict[str, Any],
        usable_voice_profile: Optional[Dict[str, Any]],
        clone_ready: bool,
        digital_human_ready: bool,
        digital_human_provider_mode: str,
        privacy_scope: Dict[str, Any],
        fallbacks: List[str],
        latency_ms: int,
        selected_context: List[Dict[str, Any]],
        filtered_context: List[Dict[str, Any]],
        ranking_trace: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        return {
            "archiveItemIds": [str(item.get("id")) for item in archive_items if item.get("id")],
            "archiveItemKinds": [str(item.get("kind") or "unknown") for item in archive_items],
            "archiveItemsIncluded": len(archive_items),
            "kbFactCount": len(kb_graph.get("facts") or []),
            "voiceProfileId": usable_voice_profile.get("voiceProfileId") if usable_voice_profile else None,
            "voiceCloneReady": clone_ready,
            "voiceOutputMode": "tencentAudioDrive",
            "digitalHumanSessionReady": digital_human_ready,
            "digitalHumanProviderMode": digital_human_provider_mode,
            "fallbacks": list(fallbacks),
            "privacyScope": privacy_scope["scopeLabel"],
            "crossScopeArchiveIncluded": privacy_scope["crossScopeArchiveIncluded"],
            "latencyMs": latency_ms,
            "selectedContextCount": len(selected_context),
            "filteredContextCount": len(filtered_context),
            "rankingTraceCount": len(ranking_trace),
            "selectedContextRefs": [
                str(item.get("refId"))
                for item in selected_context
                if item.get("refId")
            ],
            "selectedContextSourceCounts": ContextPacketBuilder._context_source_counts(selected_context),
            "filteredContextReasons": [
                {
                    "refId": str(item.get("refId") or ""),
                    "reason": str(item.get("reason") or "unknown"),
                }
                for item in filtered_context
            ],
        }

    @staticmethod
    def _context_source_counts(items: List[Dict[str, Any]]) -> Dict[str, int]:
        counts: Dict[str, int] = {}
        for item in items:
            source = str(item.get("source") or "unknown")
            counts[source] = counts.get(source, 0) + 1
        return counts

    @staticmethod
    def _selected_context_source_count(items: List[Dict[str, Any]], source: str) -> int:
        return sum(1 for item in items if str(item.get("source") or "") == source)

    @staticmethod
    def _archive_summary(item: Dict[str, Any]) -> Dict[str, Any]:
        allowed_keys = [
            "id",
            "kind",
            "title",
            "note",
            "description",
            "analysisStatus",
            "analysisRetryable",
            "detectedPeople",
            "detectedLocations",
            "detectedScenes",
            "tags",
            "personaScope",
            "digitalHumanId",
            "createdAt",
            "updatedAt",
        ]
        return {key: deepcopy(item[key]) for key in allowed_keys if key in item}

    @staticmethod
    def _kb_people(graph: Dict[str, Any]) -> List[Dict[str, Any]]:
        return [
            {"id": item.get("id"), "name": item.get("name"), "relation": item.get("relation")}
            for item in (graph.get("people") or [])[:8]
            if isinstance(item, dict)
        ]

    @staticmethod
    def _kb_places(graph: Dict[str, Any]) -> List[Dict[str, Any]]:
        return [
            {"id": item.get("id"), "name": item.get("name"), "category": item.get("category")}
            for item in (graph.get("places") or [])[:8]
            if isinstance(item, dict)
        ]

    @staticmethod
    def _kb_events(graph: Dict[str, Any]) -> List[Dict[str, Any]]:
        return [
            {"id": item.get("id"), "title": item.get("title"), "date": item.get("date")}
            for item in (graph.get("events") or [])[:8]
            if isinstance(item, dict)
        ]

    @staticmethod
    def _kb_facts(graph: Dict[str, Any]) -> List[Dict[str, Any]]:
        facts: List[Dict[str, Any]] = []
        for item in graph.get("facts") or []:
            if (
                not isinstance(item, dict)
                or not ContextPacketBuilder._generation_allowed(item)
                or not ContextPacketBuilder._kb_fact_confidence_allows_generation(item)
            ):
                continue
            facts.append(
                {
                    "id": item.get("id"),
                    "statement": item.get("statement"),
                    "confidence": item.get("confidence"),
                }
            )
            if len(facts) >= 8:
                break
        return facts

    def _first_usable_voice_profile(
        self,
        profiles: List[Dict[str, Any]],
        persona_scope: str,
        digital_human_id: str,
        user_id: str,
    ) -> Optional[Dict[str, Any]]:
        for profile in profiles:
            if str(profile.get("sampleStatus") or "") != "ready":
                continue
            if not bool(profile.get("isEnabled")):
                continue
            if not bool(profile.get("realCloneProviderReady")):
                continue
            if bool(profile.get("qualityAcceptanceRequired")):
                continue
            if self._normal_persona_scope(profile.get("personaScope")) != persona_scope:
                continue
            profile_digital_human_id = self._text(profile.get("digitalHumanId"), user_id)
            if profile_digital_human_id not in {digital_human_id, user_id}:
                continue
            return profile
        return None
