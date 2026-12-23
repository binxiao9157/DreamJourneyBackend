"""Owner-scoped persisted SearchDocument reads with a safe hybrid opt-in.

Normal reads use deterministic text retrieval.  A caller may explicitly inject
the privacy-reviewed pgvector ranker; missing provider/index evidence then
falls back transparently to text instead of pretending semantic retrieval ran.
"""

from __future__ import annotations

import re
from contextlib import AbstractContextManager
from dataclasses import replace
from typing import Any, Protocol

from app.domain.owner_truth.candidate_decisions import OwnerTruthCandidateReviewAccessDenied
from app.domain.owner_truth.memory_projection import OwnerTruthMemoryProjectionAccessDenied
from app.domain.owner_truth.search_documents import (
    OWNER_TRUTH_MEMORY_SEARCH_MAX_LIMIT,
    OWNER_TRUTH_MEMORY_SEARCH_RETRIEVAL_MODE,
    OwnerTruthMemorySearchHit,
    OwnerTruthMemorySearchReadError,
    OwnerTruthMemorySearchReadResult,
    OwnerTruthSearchDocumentProjectionError,
    build_owner_truth_memory_search_query_plan,
    _deterministic_query_terms,
    explicit_answer_topic,
    has_direct_query_match,
    search_owner_truth_documents,
)
from app.domain.owner_truth.source_commands import OwnerTruthCommandContext
from app.services.echo_provider_timing import echo_phase
from app.services.owner_truth_memory_search_projection import (
    OwnerTruthMemorySearchProjectionAccessDenied,
)
from app.services.owner_truth_memory_search_hybrid import (
    OWNER_TRUTH_MEMORY_SEARCH_HYBRID_RETRIEVAL_MODE,
    OWNER_TRUTH_MEMORY_SEARCH_HYBRID_RRF_K,
    OwnerTruthMemorySearchHybridRanker,
    OwnerTruthMemorySearchHybridUnavailable,
)


OWNER_TRUTH_MEMORY_SEARCH_PRESENTATION_SCHEMA_VERSION = (
    "owner-truth-memory-search-presentation-response-v1"
)
OWNER_TRUTH_MEMORY_SEARCH_PRESENTATION_MAX_RESULTS = 8
OWNER_TRUTH_MEMORY_SEARCH_PRESENTATION_MAX_PREVIEW_CHARACTERS = 180


class OwnerTruthMemorySearchReadAccessDenied(OwnerTruthMemorySearchReadError):
    """The actor cannot read private SearchDocuments for this Owner Vault."""


class OwnerTruthMemorySearchReadStore(Protocol):
    def request_unit_of_work(
        self,
        *,
        correlation_id: str,
        command_id: str,
    ) -> AbstractContextManager[Any]:
        ...

    def owner_truth_memory_search_document_projection_repository(self) -> Any:
        ...


class OwnerTruthMemorySearchReadService:
    """Query the current Owner's persisted, rebuildable SearchDocuments."""

    def __init__(
        self,
        store: OwnerTruthMemorySearchReadStore,
        *,
        hybrid_ranker: OwnerTruthMemorySearchHybridRanker | None = None,
    ) -> None:
        self._store = store
        self._hybrid_ranker = hybrid_ranker

    def read(
        self,
        *,
        context: OwnerTruthCommandContext,
        query: str,
        limit: int = OWNER_TRUTH_MEMORY_SEARCH_MAX_LIMIT,
        answer_eligible_versions: frozenset[str] | None = None,
    ) -> OwnerTruthMemorySearchReadResult:
        if not isinstance(context, OwnerTruthCommandContext):
            raise OwnerTruthMemorySearchReadAccessDenied("owner truth command context is required")
        if context.actor_subject_id != context.owner_subject_id:
            raise OwnerTruthMemorySearchReadAccessDenied(
                "only the Vault Owner may search confirmed memory"
            )
        try:
            with self._store.request_unit_of_work(
                correlation_id=f"owner-truth-memory-search-read-{context.vault_id}",
                command_id="ownerTruthMemorySearchRead",
            ):
                with echo_phase("documents"):
                    projection = (
                        self._store.owner_truth_memory_search_document_projection_repository().read(
                            context=context
                        )
                    )
                if projection is None:
                    return OwnerTruthMemorySearchReadResult(
                        state="rebuilding",
                        projection=None,
                        query_plan=None,
                        hits=(),
                    )
                query_plan = build_owner_truth_memory_search_query_plan(
                    projection=projection,
                    query=query,
                    limit=limit,
                )
                retrieval_mode = OWNER_TRUTH_MEMORY_SEARCH_RETRIEVAL_MODE
                semantic_ranking_available = False
                with echo_phase("lexical"):
                    hits = search_owner_truth_documents(
                        projection=projection,
                        query_plan=query_plan,
                        answer_eligible_versions=answer_eligible_versions,
                    )
                if self._hybrid_ranker is not None:
                    hybrid_repository_factory = getattr(
                        self._store,
                        "owner_truth_memory_search_hybrid_repository",
                        None,
                    )
                    if callable(hybrid_repository_factory):
                        try:
                            hybrid = self._hybrid_ranker.search(
                                repository=hybrid_repository_factory(),
                                context=context,
                                projection=projection,
                                query_plan=query_plan,
                            )
                        except OwnerTruthMemorySearchHybridUnavailable:
                            # No model credential, migration, extension or
                            # index is not a reason to return invented semantic
                            # hits. The deterministic branch remains observable.
                            pass
                        else:
                            # Vectors are asynchronous derived data. An empty
                            # or partial current vector index must not erase
                            # facts already found in the current text index.
                            if hybrid.hits:
                                hits = _fuse_current_hits(
                                    hits, hybrid.hits, limit=query_plan.limit,
                                    normalized_query=query_plan.normalized_query,
                                    answer_eligible_versions=answer_eligible_versions,
                                )
                                retrieval_mode = OWNER_TRUTH_MEMORY_SEARCH_HYBRID_RETRIEVAL_MODE
                                semantic_ranking_available = True
                if answer_eligible_versions is not None and not semantic_ranking_available:
                    ranked = _prioritize_related(
                        [replace(hit, lexical_rank=hit.rank) for hit in hits],
                        query_plan.normalized_query, answer_eligible_versions,
                    )
                    hits = tuple(replace(hit, rank=i) for i, hit in enumerate(ranked, 1))
                return OwnerTruthMemorySearchReadResult(
                    state="ready",
                    projection=projection,
                    query_plan=query_plan,
                    hits=hits,
                    retrieval_mode=retrieval_mode,
                    semantic_ranking_available=semantic_ranking_available,
                )
        except (
            OwnerTruthMemoryProjectionAccessDenied,
            OwnerTruthCandidateReviewAccessDenied,
            OwnerTruthMemorySearchProjectionAccessDenied,
        ) as error:
            raise OwnerTruthMemorySearchReadAccessDenied(str(error)) from error
        except OwnerTruthSearchDocumentProjectionError as error:
            raise OwnerTruthMemorySearchReadError(str(error)) from error


def _preserve_distinct_query_detail(
    window: list[OwnerTruthMemorySearchHit],
    remaining: list[OwnerTruthMemorySearchHit],
    query: str,
) -> list[OwnerTruthMemorySearchHit]:
    """Replace only redundant literal hits, never vector-only neighbors."""
    if len(window) < 2 or not remaining:
        return window
    terms = tuple(t for t in _deterministic_query_terms(query) if len(t) >= 2 and t in query)

    def literal_hits(hit: OwnerTruthMemorySearchHit) -> set[str]:
        return {t for t in terms if t in hit.document.search_text}

    literal = [(i, matches) for i, hit in enumerate(window) if (matches := literal_hits(hit))]
    if len(literal) < 2 or len(literal) * 2 < len(window):
        return window
    shared = literal[0][1]
    anchors = {t for t in shared if len(t) >= 3}
    replace_at = literal[-1][0]
    if (not anchors or any(matches != shared for _, matches in literal)
            or has_direct_query_match(window[replace_at].document, query)):
        return window
    # Only consider another authorized hit sharing the phrase AND covering
    # text elsewhere in this question. Ignore repetitions and synonym expansion.
    for hit in remaining:
        matched = literal_hits(hit)
        for anchor in anchors & matched:
            if any(term in query.replace(anchor, " ") for term in matched - shared):
                return [*window[:replace_at], hit, *window[replace_at+1:]]
    return window


def _related_evidence(
    ranked: list[OwnerTruthMemorySearchHit], query: str,
) -> list[int]:
    """Rank a second authorized passage, never assert identity or merge facts."""
    if not re.search(r"[?,。！!；;]\s*(?:他|她|那位|那个人)", query):
        return []
    anchors = [
        i for i, hit in enumerate(ranked)
        if hit.lexical_rank is not None and hit.lexical_rank <= 2
        and has_direct_query_match(hit.document, query)
    ]
    if not anchors:
        return []

    def grams(text: str, size: int) -> set[str]:
        return {t for t in re.findall(r"(?=([\u3400-\u9fff]{%d}))" % size, text)
                if t not in query}

    # Bounded by the two search lanes. Require a shared non-query
    # phrase and independent corroboration outside that phrase.
    parts = []
    for hit in ranked:
        text = hit.document.search_text[:512]
        parts.append((grams(text, 4), grams(text, 2)))
    linked = set()
    for i in anchors:
        phrases, pairs = parts[i]
        for j, (other, other_pairs) in enumerate(parts):
            if j in anchors:
                continue
            common = phrases & other
            if not common:
                continue
            covered = {t[k:k+2] for t in common for k in range(3)}
            if (pairs & other_pairs) - covered:
                linked.add(j)
    if len(linked) != 1:
        return []
    return [*anchors, *linked]


def _prioritize_related(
    ranked: list[OwnerTruthMemorySearchHit], query: str, eligible_versions: frozenset[str],
) -> list[OwnerTruthMemorySearchHit]:
    # Evaluate ambiguity once, before fusion truncates either lane. Context
    # still validates every selected identity, epoch and content hash.
    eligible = [hit for hit in ranked if hit.document.memory_version_id in eligible_versions]
    indexes = _related_evidence(eligible, query)
    if not indexes:
        return ranked
    first = [eligible[i] for i in indexes]
    versions = {hit.document.memory_version_id for hit in first}
    return first + [hit for hit in ranked if hit.document.memory_version_id not in versions]


def answer_hit_window(
    ranked: list[OwnerTruthMemorySearchHit],
    normalized_query: str,
    *,
    limit: int,
    eligible_versions: frozenset[str] | None = None,
) -> list[OwnerTruthMemorySearchHit]:
    """Keep up to two direct hits in a bounded, already ranked answer window.

    A two-lane match can outrank even the top lexical-only hit during backfill.
    Protect only eligible candidates at the first cut. The final cut operates
    on fully revalidated hits. Preserve the relative order of all survivors.
    """
    if len(ranked) <= limit:
        return ranked
    protected = [
        index
        for index, hit in enumerate(ranked)
        if hit.lexical_rank is not None
        and hit.lexical_rank <= 2
        and (eligible_versions is None or hit.document.memory_version_id in eligible_versions)
        and has_direct_query_match(hit.document, normalized_query)
    ][:min(2, limit)]
    chosen = set(protected)
    for index in range(len(ranked)):
        if len(chosen) >= limit:
            break
        chosen.add(index)
    window = [ranked[index] for index in sorted(chosen)]
    if eligible_versions is not None:
        return window  # First cut, before final authorization and content checks.
    return _preserve_distinct_query_detail(
        window, [hit for i, hit in enumerate(ranked) if i not in chosen], normalized_query
    )


def _fuse_current_hits(
    lexical: tuple[OwnerTruthMemorySearchHit, ...],
    hybrid: tuple[OwnerTruthMemorySearchHit, ...],
    *,
    limit: int,
    normalized_query: str = "",
    answer_eligible_versions: frozenset[str] | None = None,
) -> tuple[OwnerTruthMemorySearchHit, ...]:
    """Fuse two already-current, scope-checked lanes; never hydrate old facts.

    Each lane contributes at most its existing candidate limit. Duplicate
    versions share one result, and lexical rank breaks equal-score ties so
    a not-yet-embedded fact is not penalized solely for worker timing.
    """
    by_version: dict[str, OwnerTruthMemorySearchHit] = {}
    ranks: dict[str, dict[int, int]] = {}
    for lane, hits in enumerate((lexical, hybrid)):
        for hit in hits:
            version = hit.document.memory_version_id
            existing = by_version.get(version)
            if existing is not None and existing.document != hit.document:
                raise OwnerTruthMemorySearchReadError("retrieval lanes disagree on current document")
            # Preserve hybrid provenance when that lane contributed to an
            # overlapping result; lexical-only facts keep their own kind.
            by_version[version] = hit
            ranks.setdefault(version, {})[lane] = hit.rank
    def ordering(version: str) -> tuple[float, int, int, str]:
        positions = ranks[version]
        score = sum(1.0 / (OWNER_TRUTH_MEMORY_SEARCH_HYBRID_RRF_K + rank) for rank in positions.values())
        return (-score, positions.get(0, limit + 1), positions.get(1, limit + 1), version)
    versions = sorted(by_version, key=ordering)
    if answer_eligible_versions is None:
        # Public search retains its own ranking and presentation contract.
        return tuple(
            replace(by_version[version], rank=index)
            for index, version in enumerate(versions[:limit], start=1)
        )
    ranked = [
        replace(by_version[version], lexical_rank=ranks[version].get(0))
        for version in versions
    ]
    topic = explicit_answer_topic(normalized_query)
    if topic:
        matching = [
            i for i, hit in enumerate(ranked)
            if hit.document.memory_version_id in answer_eligible_versions
            and topic in hit.document.search_text
        ]
        if len(matching) == 1 and ranked[matching[0]].lexical_rank == 1:
            ranked.insert(0, ranked.pop(matching[0]))
    ranked = _prioritize_related(ranked, normalized_query, answer_eligible_versions)
    kept = answer_hit_window(
        ranked, normalized_query, limit=limit, eligible_versions=answer_eligible_versions
    )
    return tuple(replace(hit, rank=index) for index, hit in enumerate(kept, start=1))


def memory_search_presentation(
    result: OwnerTruthMemorySearchReadResult,
) -> dict[str, object]:
    """Return the default-off product read without diagnostic identifiers.

    This deliberately remains a deterministic-text fallback until a separate
    semantic-ranker capability is approved.  The Owner can read a bounded
    preview of their own confirmed MemoryVersion, but never a Source, Candidate,
    internal citation ID, checkpoint, authority epoch, query plan, or policy.
    """

    if not isinstance(result, OwnerTruthMemorySearchReadResult):
        raise TypeError("result must be an OwnerTruthMemorySearchReadResult")

    presentation: dict[str, object] = {
        "state": result.state,
        "retrievalMode": result.retrieval_mode,
        "semanticRankingAvailable": result.semantic_ranking_available,
        "resultCount": 0,
        "results": [],
    }
    if result.state != "ready":
        return presentation

    if result.query_plan is None:
        raise OwnerTruthMemorySearchReadError("ready search presentation requires a QueryPlan")

    rendered_results = [
        _presentation_result(
            hit=hit,
            normalized_query=result.query_plan.normalized_query,
        )
        for hit in result.hits[:OWNER_TRUTH_MEMORY_SEARCH_PRESENTATION_MAX_RESULTS]
    ]
    presentation["resultCount"] = len(rendered_results)
    presentation["results"] = rendered_results
    return presentation


def _presentation_result(
    *,
    hit: OwnerTruthMemorySearchHit,
    normalized_query: str,
) -> dict[str, object]:
    preview = _presentation_preview(
        hit.document.search_text,
        normalized_query=normalized_query,
    )
    if not preview:
        raise OwnerTruthMemorySearchReadError("search presentation preview is empty")
    return {
        "rank": hit.rank,
        "preview": preview,
        "memoryKind": hit.document.memory_kind,
        "perspectiveType": hit.document.perspective_type,
        "sensitivity": hit.document.sensitivity,
        "matchKind": hit.match_kind,
    }


def _presentation_preview(text: str, *, normalized_query: str) -> str:
    normalized_text = " ".join(str(text).split())
    if not normalized_text:
        return ""
    match_index = normalized_text.find(normalized_query)
    if match_index < 0:
        match_index = 0
    start = max(0, match_index - 56)
    end = min(
        len(normalized_text),
        max(
            start + OWNER_TRUTH_MEMORY_SEARCH_PRESENTATION_MAX_PREVIEW_CHARACTERS,
            match_index + len(normalized_query) + 96,
        ),
    )
    preview = normalized_text[start:end].strip()
    if start > 0:
        preview = f"…{preview}"
    if end < len(normalized_text):
        preview = f"{preview}…"
    return preview


__all__ = [
    "OWNER_TRUTH_MEMORY_SEARCH_PRESENTATION_SCHEMA_VERSION",
    "OwnerTruthMemorySearchReadAccessDenied",
    "OwnerTruthMemorySearchReadService",
    "OwnerTruthMemorySearchReadStore",
    "answer_hit_window",
    "memory_search_presentation",
]
