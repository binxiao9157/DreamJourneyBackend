"""Bounded materialization of confirmed Owner Truth memory Context.

The existing Context V4 shadow intentionally proves selection and typed
citations without retaining memory values.  This service is the next private
boundary: it turns that selected, current Projection set into bounded model
input while keeping the value-bearing text in-process. Its QA summary remains
strictly value-free; production use is restricted to the server-owned Owner
Context authority.
"""

from __future__ import annotations

from copy import deepcopy
from hashlib import sha256
import json
import logging
import re
from time import monotonic_ns
from typing import Any, Mapping

from app.services.echo_provider_timing import record_echo_duration
from app.services.echo_reference_grounding import render_reference_context, reference_context
from app.services.echo_formal_evidence import independent_fragment, relevant_conflict, relevance

from app.domain.owner_truth.formal_fact_eligibility import (
    FormalFactEligibilityError,
    evaluate_formal_fact_eligibility,
)
from app.domain.owner_truth.memory_projection import OwnerTruthMemoryProjectionError
from app.domain.owner_truth.ontology import (
    OWNER_TRUTH_SCHEMA_VERSION,
    OWNER_TRUTH_SCHEMA_VERSION_V2,
    OWNER_TRUTH_SCHEMA_VERSION_V3,
    OWNER_TRUTH_SCHEMA_VERSION_V4,
    OWNER_TRUTH_SCHEMA_VERSION_V5,
)
from app.domain.owner_truth.source_commands import OwnerTruthCommandContext
from app.services.owner_truth_context_shadow_build import OwnerTruthContextShadowBuildService
from app.services.owner_truth_memory_search_hybrid import OwnerTruthMemorySearchHybridRanker
from app.services.owner_truth_memory_projection import (
    OwnerTruthMemoryProjectionService,
    OwnerTruthMemoryProjectionStore,
)


OWNER_TRUTH_CONTEXT_MATERIALIZATION_SCHEMA_VERSION = "owner-truth-context-materialization-v1"
OWNER_TRUTH_CONTEXT_MATERIALIZATION_VERSION = "echo-context-v4-owner-qa"
OWNER_TRUTH_CONTEXT_MATERIALIZATION_POLICY_VERSION = "owner-truth-context-materialization-policy-v1"
OWNER_TRUTH_CONTEXT_MATERIALIZATION_MAX_CHARS = 4096

_FALLBACK_PROJECTION_CHANGED = "owner_truth_context_projection_changed_no_personal_memory"
_CONTENT_FIELD_BY_KIND = {
    "experience": "summary",
    "knowledge": "claim",
    "emotion": "label",
}
_V3_CONTENT_FIELD_BY_KIND = {
    "experience": "event",
    "knowledge": "statement",
    "emotion": "expression",
}
_SUPPORTED_CONTENT_SCHEMA_VERSIONS = frozenset(
    {
        OWNER_TRUTH_SCHEMA_VERSION,
        OWNER_TRUTH_SCHEMA_VERSION_V2,
        OWNER_TRUTH_SCHEMA_VERSION_V3,
        OWNER_TRUTH_SCHEMA_VERSION_V4,
        OWNER_TRUTH_SCHEMA_VERSION_V5,
    }
)


class OwnerTruthContextMaterializationError(OwnerTruthMemoryProjectionError):
    """A selected Owner Truth Context cannot be safely materialized."""


def _nonblank_text(value: Any, *, field: str) -> str:
    if not isinstance(value, str):
        raise OwnerTruthContextMaterializationError(f"{field} must be text")
    normalized = " ".join(value.split())
    if not normalized:
        raise OwnerTruthContextMaterializationError(f"{field} must be nonblank")
    return normalized


def _nonnegative_int(value: Any, *, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise OwnerTruthContextMaterializationError(f"{field} must be non-negative")
    return value


def _digest(value: Mapping[str, Any]) -> str:
    return sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _empty_generation_context() -> dict[str, Any]:
    text = ""
    return {
        "version": OWNER_TRUTH_CONTEXT_MATERIALIZATION_VERSION,
        "text": text,
        "contentHash": "sha256:" + sha256(text.encode("utf-8")).hexdigest(),
        "sourceCount": 0,
        "maxChars": OWNER_TRUTH_CONTEXT_MATERIALIZATION_MAX_CHARS,
        "truncated": False,
    }


class OwnerTruthContextMaterializationService:
    """Build bounded, in-process Context only from current confirmed Projection.

    The resulting ``generationContext.text`` is deliberately not suitable for
    logs, trace export or a public QA response. Only the server-side Context
    authority consumes it; QA surfaces receive a value-free summary.
    """

    def __init__(
        self,
        store: OwnerTruthMemoryProjectionStore,
        *,
        enabled: bool = False,
        hybrid_ranker: OwnerTruthMemorySearchHybridRanker | None = None,
    ) -> None:
        self._store = store
        self._enabled = bool(enabled)
        self._hybrid_ranker = hybrid_ranker

    def build(
        self,
        *,
        context: OwnerTruthCommandContext,
        payload: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        started = monotonic_ns()
        shadow = OwnerTruthContextShadowBuildService(
            self._store,
            enabled=self._enabled,
            hybrid_ranker=self._hybrid_ranker,
        ).build(
            context=context,
            payload=payload,
        )
        selected_at = monotonic_ns()
        authority = shadow.get("authority")
        retrieval = shadow.get("retrieval")
        if not isinstance(authority, Mapping) or not isinstance(retrieval, Mapping):
            raise OwnerTruthContextMaterializationError(
                "Context shadow authority or retrieval evidence is invalid"
            )

        state = str(authority.get("state") or "")
        typed_citations: list[dict[str, Any]] = []
        selected_context = deepcopy(list(shadow.get("selectedContext") or []))
        # This per-call shadow is private. Pass through the rejected rows
        # intact; the packet and public summaries still own separate copies.
        filtered_context = list(shadow.get("filteredContext") or [])
        fallbacks = list(shadow.get("fallbacks") or [])
        generation_context = _empty_generation_context()
        needs_review = False

        recheck_ns = None
        if state == "ready":
            recheck_started = monotonic_ns()
            query = str((payload or {}).get("_ownerTruthServerRetrievalQuery") or (payload or {}).get("query") or "")
            conflicts = {item["memoryVersionId"] for item in filtered_context
                         if query and item.get("reason") == "unresolved_semantic_conflict"}
            projection = OwnerTruthMemoryProjectionService(self._store).read_for_materialization(
                context=context,
                selected_versions=conflicts | {str(item.get("memoryVersionId") or "") for item in selected_context},
            )
            matches = self._projection_matches_authority(projection=projection, authority=authority)
            recheck_ns = monotonic_ns() - recheck_started
            if not matches:
                state = "rebuilding"
                selected_context = []
                typed_citations = []
                generation_context = _empty_generation_context()
                fallbacks = [_FALLBACK_PROJECTION_CHANGED]
            else:
                typed_citations, generation_context = self._materialize_selected_context(
                    projection=projection,
                    selected_context=selected_context,
                    query=query,
                )
                if conflicts:
                    # A visible statement alone must not disclose a hidden alternative.
                    reviewable = {
                        entry["citation"]["memoryVersionId"]: entry for entry in projection["entries"]
                        if entry["citation"]["memoryVersionId"] in conflicts
                        and entry.get("contentSchemaVersion") in _SUPPORTED_CONTENT_SCHEMA_VERSIONS
                        and entry.get("memoryKind") in _CONTENT_FIELD_BY_KIND
                    }
                    groups = projection["personMemoryModel"]["semanticConsolidation"]["groups"]
                    for group in groups:
                        versions = group["supportingMemoryVersionIds"]
                        if group["status"] != "conflict" or not versions:
                            continue
                        if all(v in reviewable and relevant_conflict(
                                query, reviewable[v], single_version=len(versions) == 1) for v in versions):
                            needs_review = True
                            break
        else:
            selected_context = []

        materialization_hash = _digest(
            {
                "schemaVersion": OWNER_TRUTH_CONTEXT_MATERIALIZATION_SCHEMA_VERSION,
                "contextVersion": OWNER_TRUTH_CONTEXT_MATERIALIZATION_VERSION,
                "policyVersion": OWNER_TRUTH_CONTEXT_MATERIALIZATION_POLICY_VERSION,
                "contextHash": str(shadow.get("contextHash") or ""),
                "authority": dict(authority),
                "state": state,
                "typedCitations": typed_citations,
                "generationContextContentHash": generation_context["contentHash"],
                "fallbacks": fallbacks,
            }
        )
        result = {
            "schemaVersion": OWNER_TRUTH_CONTEXT_MATERIALIZATION_SCHEMA_VERSION,
            "contextVersion": OWNER_TRUTH_CONTEXT_MATERIALIZATION_VERSION,
            "policyVersion": OWNER_TRUTH_CONTEXT_MATERIALIZATION_POLICY_VERSION,
            "state": state,
            "shadowOnly": True,
            "legacyContextUnchanged": True,
            "legacyContextRead": False,
            "contextHash": str(shadow.get("contextHash") or ""),
            "materializationHash": materialization_hash,
            "request": deepcopy(dict(shadow.get("request") or {})),
            "authority": deepcopy(dict(authority)),
            "selectedContext": selected_context,
            "filteredContext": filtered_context,
            "typedCitations": typed_citations,
            "generationContext": generation_context,
            "needsOwnerReview": needs_review,
            "retrieval": deepcopy(dict(retrieval)),
            "fallbacks": fallbacks,
            "trace": {
                "selectedContextCount": len(selected_context),
                "filteredContextCount": len(filtered_context),
                "typedCitationCount": len(typed_citations),
                "generationContextSourceCount": generation_context["sourceCount"],
                "generationContextLength": len(generation_context["text"]),
                "generationContextTruncated": generation_context["truncated"],
                "generationSkipCounts": generation_context.get("skipCounts", {}),
                "fallbackCount": len(fallbacks),
                "retrievalMode": str(retrieval.get("mode") or ""),
                "retrievalOutcome": str(retrieval.get("outcome") or ""),
                "retrievalCandidateCount": _nonnegative_int(
                    retrieval.get("candidateCount"),
                    field="retrieval candidateCount",
                ),
                "retrievalSelectedCount": _nonnegative_int(
                    retrieval.get("selectedCount"),
                    field="retrieval selectedCount",
                ),
                "retrievalLatencyMs": _nonnegative_int(
                    retrieval.get("latencyMs"),
                    field="retrieval latencyMs",
                ),
                "retrievalLatencyBudgetMet": bool(retrieval.get("latencyBudgetMet")),
            },
        }
        finished = monotonic_ns()
        record_echo_duration("materialize", finished - started)
        record_echo_duration("selection", selected_at - started)
        if recheck_ns is not None:
            record_echo_duration("hydrateCheck", recheck_ns)
        if finished - started >= 1_000_000_000:
            # Search is part of selection. Remaining includes rendering and hashing.
            logging.getLogger(__name__).warning(
                "echoContextSlow totalMs=%d selectionMs=%d withinSelectionSearchMs=%d "
                "projectionRecheckMs=%s remainingMs=%d",
                (finished - started) // 1_000_000,
                (selected_at - started) // 1_000_000,
                result["trace"]["retrievalLatencyMs"],
                recheck_ns // 1_000_000 if recheck_ns is not None else None,
                (finished - selected_at - (recheck_ns or 0)) // 1_000_000,
            )
        return result

    @staticmethod
    def _projection_matches_authority(
        *,
        projection: Mapping[str, Any],
        authority: Mapping[str, Any],
    ) -> bool:
        if str(projection.get("state") or "") != "ready":
            return False
        if str(projection.get("vaultId") or "") != str(authority.get("vaultId") or ""):
            return False
        if projection.get("authorityEpoch") != authority.get("authorityEpoch"):
            return False
        return str(projection.get("checkpoint") or "") == str(
            authority.get("projectionCheckpoint") or ""
        )

    def _materialize_selected_context(
        self,
        *,
        projection: Mapping[str, Any],
        selected_context: list[dict[str, Any]],
        query: str = "",
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        entries = projection.get("entries")
        if not isinstance(entries, list):
            raise OwnerTruthContextMaterializationError("ready Projection entries must be a list")
        entries_by_version: dict[str, Mapping[str, Any]] = {}
        for entry in entries:
            if not isinstance(entry, Mapping):
                raise OwnerTruthContextMaterializationError("Projection entry must be an object")
            citation = entry.get("citation")
            if not isinstance(citation, Mapping):
                raise OwnerTruthContextMaterializationError("Projection entry citation must be an object")
            version_id = _nonblank_text(citation.get("memoryVersionId"), field="projection memoryVersionId")
            if version_id in entries_by_version:
                raise OwnerTruthContextMaterializationError("Projection contains duplicate MemoryVersion")
            entries_by_version[version_id] = entry

        try:
            eligibility = evaluate_formal_fact_eligibility(projection)
        except FormalFactEligibilityError as error:
            raise OwnerTruthContextMaterializationError(
                "Projection formal fact eligibility is invalid"
            ) from error
        semantic_groups = self._semantic_group_by_version(projection)
        supporting_ids = {str(item.get("memoryVersionId") or "") for item in selected_context}
        for version_id in tuple(supporting_ids):
            supporting_ids.update((semantic_groups.get(version_id) or {}).get("supportingMemoryVersionIds") or [])
        include_reference_context = any(
            reference_context(entries_by_version.get(v, {})).get("referential") for v in supporting_ids
        )
        rendered_entries: list[tuple[dict[str, Any], str]] = []
        rendered_group_ids: set[str] = set()
        rendered_citations: list[list[dict[str, Any]]] = []
        bodies: list[str] = []
        for selected in selected_context:
            citation, entry = self._resolve_selected_entry(
                selected=selected,
                entries_by_version=entries_by_version,
            )
            if citation["memoryVersionId"] not in eligibility.eligible_memory_version_ids:
                raise OwnerTruthContextMaterializationError(
                    "selected Context item is not eligible for formal-memory use"
                )
            semantic_group = semantic_groups.get(citation["memoryVersionId"])
            if semantic_group is None:
                rendered_citations.append([citation])
                bodies.append(self._entry_body(entry))
                rendered_entries.append(
                    (citation, self._render_entry(entry=entry, citation=citation, include_reference_context=include_reference_context))
                )
                continue

            group_id = _nonblank_text(
                semantic_group.get("groupId"),
                field="semantic groupId",
            )
            if group_id in rendered_group_ids:
                continue
            status = _nonblank_text(
                semantic_group.get("status"),
                field="semantic group status",
            )
            if status not in {"ready", "merged"}:
                raise OwnerTruthContextMaterializationError(
                    "unresolved semantic conflict cannot be materialized"
                )
            representative_version_id = _nonblank_text(
                semantic_group.get("representativeMemoryVersionId"),
                field="semantic representativeMemoryVersionId",
            )
            if citation["memoryVersionId"] != representative_version_id:
                raise OwnerTruthContextMaterializationError(
                    "selected Context item is not the semantic representative"
                )
            supporting_version_ids = semantic_group.get("supportingMemoryVersionIds")
            if not isinstance(supporting_version_ids, list) or not supporting_version_ids:
                raise OwnerTruthContextMaterializationError(
                    "semantic group supporting MemoryVersions are invalid"
                )
            group_citations = [
                self._citation_from_projection_entry(
                    entry=self._require_projection_entry(
                        entries_by_version=entries_by_version,
                        version_id=_nonblank_text(
                            version_id,
                            field="semantic supportingMemoryVersionId",
                        ),
                    ),
                    vault_id=citation["vaultId"],
                )
                for version_id in supporting_version_ids
            ]
            if representative_version_id not in {
                item["memoryVersionId"] for item in group_citations
            }:
                raise OwnerTruthContextMaterializationError(
                    "semantic representative is not part of its evidence"
                )
            rendered_citations.append(group_citations)
            bodies.append(str(semantic_group["narrative"]))
            rendered_entries.append(
                (
                    citation,
                    self._render_semantic_group(
                        group=semantic_group,
                        group_id=group_id,
                        reference_entries=[entries_by_version[v] for v in supporting_version_ids],
                        include_reference_context=include_reference_context,
                    ),
                )
            )
            rendered_group_ids.add(group_id)

        # Keep the original retrieval rank for ties. Never shorten a dependency
        # across statements or drop its provenance to make the budget.
        compacted = False
        for i, (citation, line) in enumerate(rendered_entries):
            if len(line) > OWNER_TRUTH_CONTEXT_MATERIALIZATION_MAX_CHARS and len(rendered_citations[i]) == 1:
                fragment = independent_fragment(query, bodies[i])
                if fragment and bodies[i] in line and not reference_context(entries_by_version[citation["memoryVersionId"]]).get("referential"):
                    rendered_entries[i] = citation, line.replace(bodies[i], fragment, 1)
                    bodies[i] = fragment
                    compacted = True
        order = list(range(len(rendered_entries)))
        skip_counts = {}
        if query and sum(len(line) + 2 for _, line in rendered_entries) - 2 > OWNER_TRUTH_CONTEXT_MATERIALIZATION_MAX_CHARS:
            # An unresolved pronoun is not an independent substitute for its
            # potentially omitted antecedent, even when the short text fits.
            independent = [i for i in order if not (
                re.search(r"它|他们|她们|^(?:他|她|这个|那个|这所|那所|该)", bodies[i])
                or any(reference_context(entries_by_version[c["memoryVersionId"]]).get("objectLabel")
                       in {"它", "他", "她", "这个", "那个", "它们", "他们", "她们"} for c in rendered_citations[i])
            )]
            if len(independent) < len(order):
                skip_counts["dependentReference"] = len(order) - len(independent)
            order = independent
            order.sort(key=lambda i: -relevance(query, bodies[i]))
        text, positions, truncated = self._bounded_generation_text([rendered_entries[i] for i in order])
        if truncated:
            skip_counts["overBudget"] = len(order) - len(positions)
        included = [order[i] for i in positions]
        selected_positions = {item["memoryVersionId"]: i for i, item in enumerate(selected_context)}
        typed_citations = [c for i in included for c in rendered_citations[i]]
        return typed_citations, {
            "version": OWNER_TRUTH_CONTEXT_MATERIALIZATION_VERSION,
            "text": text,
            "contentHash": "sha256:" + sha256(text.encode("utf-8")).hexdigest(),
            "sourceCount": len(included),
            "selectedIndexes": [selected_positions[rendered_entries[i][0]["memoryVersionId"]] for i in included],
            "factBodies": [bodies[i] for i in included],
            "maxChars": OWNER_TRUTH_CONTEXT_MATERIALIZATION_MAX_CHARS,
            "truncated": bool(skip_counts) or compacted,
            "skipCounts": skip_counts,
        }

    @staticmethod
    def _semantic_group_by_version(
        projection: Mapping[str, Any],
    ) -> dict[str, Mapping[str, Any]]:
        model = projection.get("personMemoryModel")
        if not isinstance(model, Mapping):
            return {}
        consolidation = model.get("semanticConsolidation")
        if not isinstance(consolidation, Mapping):
            return {}
        groups = consolidation.get("groups")
        if not isinstance(groups, list):
            raise OwnerTruthContextMaterializationError(
                "person-memory semantic consolidation groups are invalid"
            )
        result: dict[str, Mapping[str, Any]] = {}
        for group in groups:
            if not isinstance(group, Mapping):
                raise OwnerTruthContextMaterializationError(
                    "person-memory semantic consolidation group is invalid"
                )
            version_ids = group.get("supportingMemoryVersionIds")
            if not isinstance(version_ids, list) or not version_ids:
                raise OwnerTruthContextMaterializationError(
                    "person-memory semantic group evidence is invalid"
                )
            for version_id in version_ids:
                normalized = _nonblank_text(
                    version_id,
                    field="semantic supportingMemoryVersionId",
                )
                if normalized in result:
                    raise OwnerTruthContextMaterializationError(
                        "MemoryVersion belongs to multiple semantic groups"
                    )
                result[normalized] = group
        return result

    @staticmethod
    def _require_projection_entry(
        *,
        entries_by_version: Mapping[str, Mapping[str, Any]],
        version_id: str,
    ) -> Mapping[str, Any]:
        entry = entries_by_version.get(version_id)
        if entry is None:
            raise OwnerTruthContextMaterializationError(
                "semantic evidence is not in the current Projection"
            )
        return entry

    @staticmethod
    def _citation_from_projection_entry(
        *,
        entry: Mapping[str, Any],
        vault_id: str,
    ) -> dict[str, Any]:
        citation = entry.get("citation")
        if not isinstance(citation, Mapping):
            raise OwnerTruthContextMaterializationError(
                "semantic evidence citation is invalid"
            )
        version = _nonnegative_int(
            entry.get("memoryVersion"),
            field="semantic evidence memoryVersion",
        )
        if version < 1:
            raise OwnerTruthContextMaterializationError(
                "semantic evidence MemoryVersion number is invalid"
            )
        source_version = _nonnegative_int(
            citation.get("sourceVersion"),
            field="semantic evidence sourceVersion",
        )
        if source_version < 1:
            raise OwnerTruthContextMaterializationError(
                "semantic evidence SourceVersion number is invalid"
            )
        return {
            "vaultId": vault_id,
            "memoryId": _nonblank_text(
                citation.get("memoryId"),
                field="semantic evidence memoryId",
            ),
            "memoryVersionId": _nonblank_text(
                citation.get("memoryVersionId"),
                field="semantic evidence memoryVersionId",
            ),
            "memoryVersion": version,
            "sourceId": _nonblank_text(
                citation.get("sourceId"),
                field="semantic evidence sourceId",
            ),
            "sourceVersion": source_version,
            "contentHash": _nonblank_text(
                citation.get("contentHash"),
                field="semantic evidence contentHash",
            ),
        }

    @staticmethod
    def _resolve_selected_entry(
        *,
        selected: Mapping[str, Any],
        entries_by_version: Mapping[str, Mapping[str, Any]],
    ) -> tuple[dict[str, Any], Mapping[str, Any]]:
        citation = selected.get("citation")
        source_ref = selected.get("sourceRef")
        if not isinstance(citation, Mapping) or not isinstance(source_ref, Mapping):
            raise OwnerTruthContextMaterializationError("selected Context item lacks typed citation")
        version_id = _nonblank_text(citation.get("memoryVersionId"), field="selected memoryVersionId")
        entry = entries_by_version.get(version_id)
        if entry is None:
            raise OwnerTruthContextMaterializationError("selected MemoryVersion is not in current Projection")
        entry_citation = entry.get("citation")
        if not isinstance(entry_citation, Mapping):
            raise OwnerTruthContextMaterializationError("resolved Projection citation is invalid")

        fields = ("memoryId", "memoryVersionId", "sourceId", "contentHash")
        for field in fields:
            if _nonblank_text(citation.get(field), field=f"selected citation {field}") != _nonblank_text(
                entry_citation.get(field), field=f"projection citation {field}"
            ):
                raise OwnerTruthContextMaterializationError("selected citation no longer matches current Projection")
        selected_version = _nonnegative_int(citation.get("memoryVersion"), field="selected memoryVersion")
        if selected_version < 1 or selected_version != _nonnegative_int(
            entry.get("memoryVersion"), field="projection memoryVersion"
        ):
            raise OwnerTruthContextMaterializationError("selected MemoryVersion number no longer matches Projection")
        if _nonblank_text(source_ref.get("sourceId"), field="selected sourceRef sourceId") != _nonblank_text(
            citation.get("sourceId"), field="selected citation sourceId"
        ):
            raise OwnerTruthContextMaterializationError("selected sourceRef does not match citation")
        if _nonblank_text(source_ref.get("vaultId"), field="selected sourceRef vaultId") != _nonblank_text(
            citation.get("vaultId"), field="selected citation vaultId"
        ):
            raise OwnerTruthContextMaterializationError("selected sourceRef Vault does not match citation")
        if _nonnegative_int(source_ref.get("sourceVersion"), field="selected sourceRef sourceVersion") < 1:
            raise OwnerTruthContextMaterializationError("selected sourceRef version is invalid")
        if _nonnegative_int(source_ref.get("sourceVersion"), field="selected sourceRef sourceVersion") != _nonnegative_int(
            entry_citation.get("sourceVersion"), field="projection citation sourceVersion"):
            raise OwnerTruthContextMaterializationError("selected sourceRef version no longer matches Projection")

        return {
            "vaultId": _nonblank_text(citation.get("vaultId"), field="selected citation vaultId"),
            "memoryId": _nonblank_text(citation.get("memoryId"), field="selected citation memoryId"),
            "memoryVersionId": version_id,
            "memoryVersion": selected_version,
            "sourceId": _nonblank_text(citation.get("sourceId"), field="selected citation sourceId"),
            "sourceVersion": _nonnegative_int(citation.get("sourceVersion"), field="selected citation sourceVersion"),
            "contentHash": _nonblank_text(citation.get("contentHash"), field="selected citation contentHash"),
        }, entry

    @staticmethod
    def _entry_body(entry: Mapping[str, Any]) -> str:
        content_schema_version = str(entry.get("contentSchemaVersion") or "")
        if content_schema_version not in _SUPPORTED_CONTENT_SCHEMA_VERSIONS:
            raise OwnerTruthContextMaterializationError("Projection content schema is not supported")
        memory_kind = _nonblank_text(entry.get("memoryKind"), field="Projection memoryKind")
        content_fields = (
            _V3_CONTENT_FIELD_BY_KIND
            if content_schema_version in {
                OWNER_TRUTH_SCHEMA_VERSION_V3,
                OWNER_TRUTH_SCHEMA_VERSION_V4,
            }
            else _CONTENT_FIELD_BY_KIND
        )
        content_field = content_fields.get(memory_kind)
        if content_field is None:
            raise OwnerTruthContextMaterializationError("Projection memory kind is not supported")
        content = entry.get("content")
        if not isinstance(content, Mapping):
            raise OwnerTruthContextMaterializationError("Projection entry content must be an object")
        return _nonblank_text(content.get(content_field), field=f"Projection content {content_field}")

    @staticmethod
    def _render_entry(*, entry: Mapping[str, Any], citation: Mapping[str, Any], include_reference_context: bool = True) -> str:
        value = OwnerTruthContextMaterializationService._entry_body(entry)
        memory_kind = entry["memoryKind"]
        return (
            f"[confirmed-memory:{citation['memoryVersionId']}|{memory_kind}]\n"
            f"{value}"
            + (f"\n{render_reference_context(entry)}" if include_reference_context else "")
        )

    @staticmethod
    def _render_semantic_group(
        *,
        group: Mapping[str, Any],
        group_id: str,
        reference_entries: list[Mapping[str, Any]] | None = None,
        include_reference_context: bool = True,
    ) -> str:
        memory_kind = _nonblank_text(
            group.get("memoryKind"),
            field="semantic group memoryKind",
        )
        if memory_kind not in _CONTENT_FIELD_BY_KIND:
            raise OwnerTruthContextMaterializationError(
                "semantic group memory kind is not supported"
            )
        narrative = _nonblank_text(
            group.get("narrative"),
            field="semantic group narrative",
        )
        if not include_reference_context:
            return f"[confirmed-memory-group:{group_id}|{memory_kind}]\n{narrative}"
        if reference_entries and len(reference_entries) == 1:
            return (f"[confirmed-memory-group:{group_id}|{memory_kind}]\n{narrative}\n"
                    + render_reference_context(reference_entries[0]))
        boundaries = "\n".join(
            # Keep each supporting statement next to its own boundary. A merged
            # narrative must not silently assign an orphan qualifier to a peer.
            json.dumps({"statement": str((e.get("content") or {}).get("statement") or
                                        (e.get("content") or {}).get("event") or
                                        (e.get("content") or {}).get("summary") or
                                        (e.get("content") or {}).get("claim") or
                                        (e.get("content") or {}).get("expression") or ""),
                        "referenceContext": reference_context(e)},
                       ensure_ascii=False,separators=(",", ":"))
            for e in (reference_entries or [{"content": {"statement": narrative}}])
        )
        return f"[confirmed-memory-group:{group_id}|{memory_kind}]\n{narrative}\n{boundaries}"

    @staticmethod
    def _bounded_generation_text(
        rendered_entries: list[tuple[dict[str, Any], str]],
    ) -> tuple[str, list[int], bool]:
        lines: list[str] = []
        indexes = []
        remaining = OWNER_TRUTH_CONTEXT_MATERIALIZATION_MAX_CHARS
        for i, (_citation, line) in enumerate(rendered_entries):
            cost = len(line) + (2 if lines else 0)
            if cost > remaining:
                continue
            remaining -= cost
            lines.append(line)
            indexes.append(i)
        return "\n\n".join(lines), indexes, len(indexes) < len(rendered_entries)


def context_materialization_summary(result: Mapping[str, Any]) -> dict[str, Any]:
    """Return QA-safe metadata without raw query or confirmed memory content."""

    if not isinstance(result, Mapping):
        raise OwnerTruthContextMaterializationError("materialization result must be an object")
    for field in ("selectedContext", "filteredContext", "typedCitations", "fallbacks"):
        if not isinstance(result.get(field), list):
            raise OwnerTruthContextMaterializationError(f"materialization {field} must be a list")
    request = result.get("request")
    authority = result.get("authority")
    generation_context = result.get("generationContext")
    retrieval = result.get("retrieval")
    trace = result.get("trace")
    if not all(
        isinstance(value, Mapping)
        for value in (request, authority, generation_context, retrieval, trace)
    ):
        raise OwnerTruthContextMaterializationError("materialization metadata is invalid")
    return {
        "schemaVersion": str(result.get("schemaVersion") or ""),
        "contextVersion": str(result.get("contextVersion") or ""),
        "policyVersion": str(result.get("policyVersion") or ""),
        "state": str(result.get("state") or ""),
        "shadowOnly": bool(result.get("shadowOnly")),
        "legacyContextUnchanged": bool(result.get("legacyContextUnchanged")),
        "legacyContextRead": bool(result.get("legacyContextRead")),
        "contextHash": str(result.get("contextHash") or ""),
        "materializationHash": str(result.get("materializationHash") or ""),
        "request": deepcopy(dict(request)),
        "authority": deepcopy(dict(authority)),
        "selectedContext": deepcopy(list(result["selectedContext"])),
        "filteredContext": deepcopy(list(result["filteredContext"])),
        "typedCitations": deepcopy(list(result["typedCitations"])),
        "generationContext": {
            "version": str(generation_context.get("version") or ""),
            "contentHash": str(generation_context.get("contentHash") or ""),
            "sourceCount": _nonnegative_int(
                generation_context.get("sourceCount"),
                field="generationContext sourceCount",
            ),
            "maxChars": _nonnegative_int(
                generation_context.get("maxChars"),
                field="generationContext maxChars",
            ),
            "truncated": bool(generation_context.get("truncated")),
        },
        "retrieval": deepcopy(dict(retrieval)),
        "fallbacks": list(result["fallbacks"]),
        "trace": deepcopy(dict(trace)),
    }


__all__ = [
    "OWNER_TRUTH_CONTEXT_MATERIALIZATION_MAX_CHARS",
    "OWNER_TRUTH_CONTEXT_MATERIALIZATION_POLICY_VERSION",
    "OWNER_TRUTH_CONTEXT_MATERIALIZATION_SCHEMA_VERSION",
    "OWNER_TRUTH_CONTEXT_MATERIALIZATION_VERSION",
    "OwnerTruthContextMaterializationError",
    "OwnerTruthContextMaterializationService",
    "context_materialization_summary",
]
