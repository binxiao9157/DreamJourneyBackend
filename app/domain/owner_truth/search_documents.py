"""Rebuildable Owner Truth SearchDocument and QueryPlan contracts.

This is the first retrieval boundary for the Phase 4C secondary review tool.
It derives private search documents only from the current Owner-confirmed
``MemoryVersion`` projection.  The first implementation intentionally uses a
deterministic text fallback, not an unlabelled vector or provider ranking.
It never returns memory text, Source data, Candidate payloads, or a query
string in its value-free QA result.
"""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
import re
from typing import Any, Iterable, Mapping
import unicodedata

from .contracts import OwnerTruthContractError, require_nonblank, require_uuid
from .formal_fact_eligibility import (
    FormalFactEligibilityError,
    evaluate_formal_fact_eligibility,
)
from .memory_projection import OWNER_TRUTH_MEMORY_PROJECTION_SCHEMA_VERSION
from .ontology import (
    OWNER_TRUTH_SCHEMA_VERSION_V2,
    OWNER_TRUTH_SCHEMA_VERSION_V3,
    OWNER_TRUTH_SCHEMA_VERSION_V4,
    OWNER_TRUTH_SCHEMA_VERSION_V5,
    flatten_memory_facets,
)


OWNER_TRUTH_SEARCH_DOCUMENT_PROJECTION_SCHEMA_VERSION = (
    "owner-truth-search-document-projection-v1"
)
OWNER_TRUTH_SEARCH_DOCUMENT_REBUILD_SCHEMA_VERSION = (
    "owner-truth-search-document-rebuild-v1"
)
OWNER_TRUTH_MEMORY_SEARCH_READ_SCHEMA_VERSION = "owner-truth-memory-search-read-v1"
OWNER_TRUTH_MEMORY_SEARCH_RETRIEVAL_MODE = "deterministicTextFallback"
OWNER_TRUTH_MEMORY_SEARCH_MAX_LIMIT = 20
OWNER_TRUTH_MEMORY_SEARCH_MAX_QUERY_CHARACTERS = 256
OWNER_TRUTH_MEMORY_SEARCH_MAX_DOCUMENT_CHARACTERS = 16_384

_QUERY_TOKEN_PATTERN = re.compile(r"[a-z0-9]+|[\u3400-\u9fff]+")
_QUERY_STOP_TERMS = frozenset(
    {
        "一下",
        "为什么",
        "什么",
        "你还",
        "告诉",
        "哪里",
        "回忆",
        "是否",
        "时光",
        "时候",
        "请问",
        "这段",
        "那段",
    }
)
_QUERY_SYNONYM_GROUPS = (
    ("饮食偏好", ("喜欢", "爱吃", "喜欢吃", "食物", "菜")),
    ("饮食喜好", ("喜欢", "爱吃", "喜欢吃", "食物", "菜")),
    ("爱吃什么菜", ("爱吃", "喜欢", "喜欢吃", "食物", "菜")),
    ("偏好", ("喜欢", "爱吃", "爱好", "热爱")),
    ("口味", ("喜欢", "爱吃", "喜欢吃", "食物", "菜")),
    ("爱吃", ("喜欢", "喜欢吃", "食物", "菜")),
    ("喜欢吃", ("爱吃", "喜欢", "食物", "菜")),
    ("毕业", ("学校", "大学", "求学")),
    ("学校", ("大学", "毕业", "读书")),
    ("学历", ("毕业", "学校", "大学", "求学")),
    ("职业", ("工作", "岗位", "从事")),
)

# These constraints make broad Chinese synonym expansion safe enough for the
# deterministic fallback.  They are not a claim of semantic/vector ranking:
# a food question cannot be satisfied by an arbitrary "喜欢" fact, and a
# graduation question cannot be satisfied by someone merely teaching at a
# university.
_FOOD_QUERY_MARKERS = ("饮食", "吃", "菜", "食物", "口味", "饭")
_FOOD_EVIDENCE_MARKERS = ("吃", "菜", "食", "饭", "肉", "面", "味")
# "大学同学" and "读书会" identify a person or activity rather than an
# educational credential.  Requiring degree evidence for either silently
# discards valid same-name and life-event facts before ranking.  Keep the
# hard evidence fence for questions that actually ask about a qualification.
_EDUCATION_QUERY_MARKERS = ("毕业", "学校", "专业", "学历", "硕士", "本科", "博士", "上学", "求学")
_EDUCATION_EVIDENCE_MARKERS = ("毕业", "上学", "求学", "本科", "硕士", "博士", "学历", "专业", "就读")
_COLOR_QUERY_MARKERS = ("颜色", "色彩")
_COLOR_EVIDENCE_MARKERS = (
    "颜色",
    "色彩",
    "红色",
    "蓝色",
    "绿色",
    "黄色",
    "黑色",
    "白色",
    "灰色",
    "紫色",
    "粉色",
)


class OwnerTruthSearchDocumentProjectionError(OwnerTruthContractError):
    """A SearchDocument or QueryPlan cannot be derived safely."""


class OwnerTruthMemorySearchReadError(OwnerTruthSearchDocumentProjectionError):
    """A request cannot safely use the Owner Truth memory-search boundary."""


def _normalized_text(value: str, *, field: str) -> str:
    if not isinstance(value, str):
        raise OwnerTruthSearchDocumentProjectionError(f"{field} must be a string")
    normalized = " ".join(unicodedata.normalize("NFKC", value).casefold().split())
    if not normalized:
        raise OwnerTruthSearchDocumentProjectionError(f"{field} must contain visible text")
    return normalized


def _text_leaves(value: Any) -> Iterable[str]:
    """Read only leaf strings from confirmed content in deterministic order."""

    if isinstance(value, str):
        yield value
        return
    if isinstance(value, Mapping):
        for key in sorted(value, key=lambda item: str(item)):
            yield from _text_leaves(value[key])
        return
    if isinstance(value, (list, tuple)):
        for item in value:
            yield from _text_leaves(item)


def _v5_search_terms(content: Mapping[str, Any]) -> tuple[str, ...]:
    """Return only human-readable V5 facts, never opaque identities/evidence IDs."""

    values: list[Any] = [
        content.get("factType"),
        content.get("predicate"),
        content.get("statement"),
    ]
    values.extend(content.get("dimensions", []) if isinstance(content.get("dimensions"), list) else [])
    for object_value in (content.get("object"),):
        if isinstance(object_value, Mapping):
            values.extend((object_value.get("label"), object_value.get("category")))
    qualifiers = content.get("qualifiers")
    if isinstance(qualifiers, Mapping):
        values.extend(
            (
                qualifiers.get("polarity"),
                qualifiers.get("strengthExpression"),
                qualifiers.get("currentApplicability"),
                qualifiers.get("scenario"),
            )
        )
        time_value = qualifiers.get("validTime")
        if isinstance(time_value, Mapping):
            values.extend(
                (time_value.get("start"), time_value.get("end"), time_value.get("expression"))
            )
        place = qualifiers.get("place")
        if isinstance(place, Mapping):
            values.extend((place.get("label"), place.get("category")))
    affect = content.get("affect")
    if isinstance(affect, Mapping):
        values.extend((affect.get("trigger"), affect.get("emotionExpression")))
        for field in ("experiencer", "target", "reporter"):
            subject = affect.get(field)
            if isinstance(subject, Mapping):
                values.append(subject.get("label"))
    normalized: set[str] = set()
    for value in values:
        if not isinstance(value, str) or not value.strip():
            continue
        try:
            normalized.add(_normalized_text(value, field="search document typed fact"))
        except OwnerTruthSearchDocumentProjectionError:
            continue
    return tuple(sorted(normalized))


def _private_search_text(
    content: Mapping[str, Any],
    *,
    content_schema_version: str,
) -> tuple[str, tuple[str, ...], bool]:
    if not isinstance(content, Mapping):
        raise OwnerTruthSearchDocumentProjectionError("search document content must be an object")
    pieces: list[str] = []
    structured_terms: list[str] = []
    searchable_content = dict(content)
    facet_terms: tuple[str, ...] = ()
    if content_schema_version in {
        OWNER_TRUTH_SCHEMA_VERSION_V2,
        OWNER_TRUTH_SCHEMA_VERSION_V3,
        OWNER_TRUTH_SCHEMA_VERSION_V4,
        OWNER_TRUTH_SCHEMA_VERSION_V5,
    }:
        facets = searchable_content.pop("facets", None)
        facet_terms = tuple(
            _normalized_text(term, field="search document facet")
            for term in flatten_memory_facets(facets)
        )
    if content_schema_version == OWNER_TRUTH_SCHEMA_VERSION_V5:
        structured_terms.extend(_v5_search_terms(searchable_content))
        # These values are authority or evidence identifiers.  They help no
        # natural-language retrieval and must not become accidental terms.
        for field in ("provenance", "memorySubjectId", "claimSubjectId", "affect"):
            searchable_content.pop(field, None)
    for raw_value in _text_leaves(searchable_content):
        try:
            normalized = _normalized_text(raw_value, field="search document content")
        except OwnerTruthSearchDocumentProjectionError:
            continue
        pieces.append(normalized)
        if len(normalized) <= 256:
            structured_terms.append(normalized)
    structured_terms.extend(facet_terms)
    unique_terms = tuple(sorted(set(structured_terms)))
    facet_text = [term.partition(":")[2] for term in facet_terms]
    text = " ".join([*pieces, *facet_text])
    was_truncated = len(text) > OWNER_TRUTH_MEMORY_SEARCH_MAX_DOCUMENT_CHARACTERS
    return text[:OWNER_TRUTH_MEMORY_SEARCH_MAX_DOCUMENT_CHARACTERS], unique_terms, was_truncated


@dataclass(frozen=True)
class OwnerTruthSearchDocument:
    """Private, rebuildable search material for exactly one MemoryVersion.

    ``search_text`` and ``structured_terms`` are intentionally private fields.
    They are used only during the request and are never rendered by a QA read.
    """

    memory_id: str
    memory_version_id: str
    vault_id: str
    owner_subject_id: str
    authority_epoch: int
    content_hash: str
    content_schema_version: str
    memory_kind: str
    perspective_type: str
    sensitivity: str
    search_text: str
    structured_terms: tuple[str, ...]
    text_was_truncated: bool

    def __post_init__(self) -> None:
        object.__setattr__(self, "memory_id", require_uuid(self.memory_id, field="memory_id"))
        object.__setattr__(
            self,
            "memory_version_id",
            require_uuid(self.memory_version_id, field="memory_version_id"),
        )
        object.__setattr__(self, "vault_id", require_nonblank(self.vault_id, field="vault_id"))
        object.__setattr__(
            self,
            "owner_subject_id",
            require_nonblank(self.owner_subject_id, field="owner_subject_id"),
        )
        object.__setattr__(self, "content_hash", require_nonblank(self.content_hash, field="content_hash"))
        for field_name in (
            "content_schema_version",
            "memory_kind",
            "perspective_type",
            "sensitivity",
        ):
            object.__setattr__(
                self,
                field_name,
                require_nonblank(getattr(self, field_name), field=field_name),
            )
        if (
            not isinstance(self.authority_epoch, int)
            or isinstance(self.authority_epoch, bool)
            or self.authority_epoch < 0
        ):
            raise OwnerTruthSearchDocumentProjectionError(
                "authority_epoch must be a non-negative integer"
            )
        if not isinstance(self.search_text, str):
            raise OwnerTruthSearchDocumentProjectionError("search_text must be a string")
        terms = tuple(self.structured_terms)
        if any(not isinstance(item, str) or not item for item in terms):
            raise OwnerTruthSearchDocumentProjectionError("structured_terms must contain text")
        if tuple(sorted(set(terms))) != terms:
            raise OwnerTruthSearchDocumentProjectionError(
                "structured_terms must be stable and unique"
            )
        object.__setattr__(self, "structured_terms", terms)
        if not isinstance(self.text_was_truncated, bool):
            raise OwnerTruthSearchDocumentProjectionError("text_was_truncated must be a boolean")


@dataclass(frozen=True)
class OwnerTruthMemorySearchQueryPlan:
    """The query execution plan with no raw query text or provider claim."""

    vault_id: str
    owner_subject_id: str
    authority_epoch: int
    projection_checkpoint: str
    normalized_query: str
    limit: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "vault_id", require_nonblank(self.vault_id, field="vault_id"))
        object.__setattr__(
            self,
            "owner_subject_id",
            require_nonblank(self.owner_subject_id, field="owner_subject_id"),
        )
        object.__setattr__(
            self,
            "projection_checkpoint",
            require_nonblank(self.projection_checkpoint, field="projection_checkpoint"),
        )
        if (
            not isinstance(self.authority_epoch, int)
            or isinstance(self.authority_epoch, bool)
            or self.authority_epoch < 0
        ):
            raise OwnerTruthMemorySearchReadError("authority_epoch must be a non-negative integer")
        normalized_query = _normalized_text(self.normalized_query, field="query")
        if len(normalized_query) > OWNER_TRUTH_MEMORY_SEARCH_MAX_QUERY_CHARACTERS:
            raise OwnerTruthMemorySearchReadError("query exceeds the supported character limit")
        object.__setattr__(self, "normalized_query", normalized_query)
        if (
            not isinstance(self.limit, int)
            or isinstance(self.limit, bool)
            or not 1 <= self.limit <= OWNER_TRUTH_MEMORY_SEARCH_MAX_LIMIT
        ):
            raise OwnerTruthMemorySearchReadError("limit is outside the supported range")

    def value_free_summary(
        self,
        *,
        retrieval_mode: str = OWNER_TRUTH_MEMORY_SEARCH_RETRIEVAL_MODE,
        semantic_ranking_available: bool = False,
    ) -> dict[str, object]:
        return {
            "retrievalMode": retrieval_mode,
            "semanticRankingAvailable": semantic_ranking_available,
            "authorityEpoch": self.authority_epoch,
            "projectionCheckpoint": self.projection_checkpoint,
            "queryCharacterCount": len(self.normalized_query),
            "limit": self.limit,
        }


@dataclass(frozen=True)
class OwnerTruthMemorySearchHit:
    """A citation-shaped hit that omits search material and memory content."""

    document: OwnerTruthSearchDocument
    rank: int
    match_kind: str
    match_count: int
    # Internal provenance only. Do not serialize an extra ranking field.
    lexical_rank: int | None = None

    def __post_init__(self) -> None:
        if self.lexical_rank is not None and (
            type(self.lexical_rank) is not int or self.lexical_rank < 1
        ):
            raise OwnerTruthMemorySearchReadError("lexical rank must be positive")
        if not isinstance(self.document, OwnerTruthSearchDocument):
            raise OwnerTruthMemorySearchReadError("search hit requires a typed document")
        if not isinstance(self.rank, int) or isinstance(self.rank, bool) or self.rank < 1:
            raise OwnerTruthMemorySearchReadError("search hit rank must be positive")
        object.__setattr__(self, "match_kind", require_nonblank(self.match_kind, field="match_kind"))
        if (
            not isinstance(self.match_count, int)
            or isinstance(self.match_count, bool)
            or self.match_count < 1
        ):
            raise OwnerTruthMemorySearchReadError("search hit match_count must be positive")

    def value_free_summary(self) -> dict[str, object]:
        return {
            "rank": self.rank,
            "matchKind": self.match_kind,
            "matchCount": self.match_count,
            "citation": {
                "memoryId": self.document.memory_id,
                "memoryVersionId": self.document.memory_version_id,
                "contentHash": self.document.content_hash,
            },
            "memoryKind": self.document.memory_kind,
            "perspectiveType": self.document.perspective_type,
            "sensitivity": self.document.sensitivity,
            "searchTextTruncated": self.document.text_was_truncated,
        }


@dataclass(frozen=True)
class OwnerTruthSearchDocumentProjection:
    """Current SearchDocument set for one Owner/Vault authority epoch."""

    vault_id: str
    owner_subject_id: str
    authority_epoch: int
    checkpoint: str
    documents: tuple[OwnerTruthSearchDocument, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "vault_id", require_nonblank(self.vault_id, field="vault_id"))
        object.__setattr__(
            self,
            "owner_subject_id",
            require_nonblank(self.owner_subject_id, field="owner_subject_id"),
        )
        object.__setattr__(self, "checkpoint", require_nonblank(self.checkpoint, field="checkpoint"))
        if (
            not isinstance(self.authority_epoch, int)
            or isinstance(self.authority_epoch, bool)
            or self.authority_epoch < 0
        ):
            raise OwnerTruthSearchDocumentProjectionError(
                "authority_epoch must be a non-negative integer"
            )
        documents = tuple(self.documents)
        if any(not isinstance(item, OwnerTruthSearchDocument) for item in documents):
            raise OwnerTruthSearchDocumentProjectionError("search documents must be typed")
        if any(
            item.vault_id != self.vault_id
            or item.owner_subject_id != self.owner_subject_id
            or item.authority_epoch != self.authority_epoch
            for item in documents
        ):
            raise OwnerTruthSearchDocumentProjectionError("search documents cross authority scope")
        if len({item.memory_version_id for item in documents}) != len(documents):
            raise OwnerTruthSearchDocumentProjectionError(
                "search documents must have one current entry per MemoryVersion"
            )
        object.__setattr__(
            self,
            "documents",
            tuple(sorted(documents, key=lambda item: item.memory_version_id)),
        )

    def value_free_summary(self) -> dict[str, object]:
        return {
            "schemaVersion": OWNER_TRUTH_SEARCH_DOCUMENT_PROJECTION_SCHEMA_VERSION,
            "authorityEpoch": self.authority_epoch,
            "checkpoint": self.checkpoint,
            "documentCount": len(self.documents),
            "textTruncatedDocumentCount": sum(
                1 for item in self.documents if item.text_was_truncated
            ),
        }

    def document_digest(self) -> str:
        """Return an internal integrity digest without exposing search text."""

        return search_document_projection_digest(self)


@dataclass(frozen=True)
class OwnerTruthSearchDocumentProjectionRebuildResult:
    """Result of rebuilding the private, derived SearchDocument index."""

    outcome: str
    projection: OwnerTruthSearchDocumentProjection | None

    def __post_init__(self) -> None:
        outcome = require_nonblank(self.outcome, field="outcome")
        if outcome not in {"rebuilt", "unchanged", "sourceRebuilding"}:
            raise OwnerTruthSearchDocumentProjectionError(
                "search document rebuild outcome is unsupported"
            )
        if outcome == "sourceRebuilding":
            if self.projection is not None:
                raise OwnerTruthSearchDocumentProjectionError(
                    "source-rebuilding search document result must not retain a projection"
                )
        elif self.projection is None:
            raise OwnerTruthSearchDocumentProjectionError(
                "ready search document rebuild result requires a projection"
            )
        object.__setattr__(self, "outcome", outcome)

    def value_free_summary(self) -> dict[str, object]:
        summary: dict[str, object] = {
            "schemaVersion": OWNER_TRUTH_SEARCH_DOCUMENT_REBUILD_SCHEMA_VERSION,
            "state": "rebuilding" if self.projection is None else "ready",
            "outcome": self.outcome,
        }
        if self.projection is not None:
            summary["projection"] = self.projection.value_free_summary()
        return summary


@dataclass(frozen=True)
class OwnerTruthMemorySearchReadResult:
    """Fail-closed owner search result with no stale or raw content output."""

    state: str
    projection: OwnerTruthSearchDocumentProjection | None
    query_plan: OwnerTruthMemorySearchQueryPlan | None
    hits: tuple[OwnerTruthMemorySearchHit, ...]
    retrieval_mode: str = OWNER_TRUTH_MEMORY_SEARCH_RETRIEVAL_MODE
    semantic_ranking_available: bool = False

    def __post_init__(self) -> None:
        state = require_nonblank(self.state, field="state")
        object.__setattr__(self, "state", state)
        retrieval_mode = require_nonblank(self.retrieval_mode, field="retrieval_mode")
        if retrieval_mode not in {"deterministicTextFallback", "postgresHybridRrf"}:
            raise OwnerTruthMemorySearchReadError("memory search retrieval_mode is unsupported")
        if not isinstance(self.semantic_ranking_available, bool):
            raise OwnerTruthMemorySearchReadError(
                "memory search semantic_ranking_available must be boolean"
            )
        if (retrieval_mode == "postgresHybridRrf") != self.semantic_ranking_available:
            raise OwnerTruthMemorySearchReadError(
                "memory search retrieval mode and semantic availability disagree"
            )
        object.__setattr__(self, "retrieval_mode", retrieval_mode)
        hits = tuple(self.hits)
        if any(not isinstance(item, OwnerTruthMemorySearchHit) for item in hits):
            raise OwnerTruthMemorySearchReadError("search hits must be typed")
        if state == "ready":
            if self.projection is None or self.query_plan is None:
                raise OwnerTruthMemorySearchReadError(
                    "ready memory search requires a projection and QueryPlan"
                )
            if (
                self.projection.vault_id != self.query_plan.vault_id
                or self.projection.owner_subject_id != self.query_plan.owner_subject_id
                or self.projection.authority_epoch != self.query_plan.authority_epoch
                or self.projection.checkpoint != self.query_plan.projection_checkpoint
            ):
                raise OwnerTruthMemorySearchReadError("QueryPlan scope is stale")
        elif self.projection is not None or self.query_plan is not None or hits:
            raise OwnerTruthMemorySearchReadError(
                "non-ready memory search must not retain search state or hits"
            )
        if any(hit.rank != index + 1 for index, hit in enumerate(hits)):
            raise OwnerTruthMemorySearchReadError("search hit ranks must be contiguous")
        object.__setattr__(self, "hits", hits)

    def value_free_summary(self) -> dict[str, object]:
        summary: dict[str, object] = {
            "schemaVersion": OWNER_TRUTH_MEMORY_SEARCH_READ_SCHEMA_VERSION,
            "state": self.state,
            "hits": [item.value_free_summary() for item in self.hits],
        }
        if self.projection is not None and self.query_plan is not None:
            summary["projection"] = self.projection.value_free_summary()
            summary["queryPlan"] = self.query_plan.value_free_summary(
                retrieval_mode=self.retrieval_mode,
                semantic_ranking_available=self.semantic_ranking_available,
            )
        return summary


def build_owner_truth_search_document_projection(
    *,
    memory_projection: Mapping[str, Any],
) -> OwnerTruthSearchDocumentProjection | None:
    """Build current documents from a ready Owner-confirmed memory projection.

    ``None`` represents a non-ready source projection.  It deliberately does
    not reuse an older document set after a rebuild, authority epoch change, or
    source inconsistency.
    """

    if not isinstance(memory_projection, Mapping):
        raise OwnerTruthSearchDocumentProjectionError("memory projection must be an object")
    state = str(memory_projection.get("state") or "")
    if state != "ready":
        return None
    # Search documents are a derived private projection.  A structurally ready
    # payload is not readable after the source authority has been revoked.
    if str(memory_projection.get("rightsState") or "") != "active":
        return None
    if str(memory_projection.get("schemaVersion") or "") != OWNER_TRUTH_MEMORY_PROJECTION_SCHEMA_VERSION:
        raise OwnerTruthSearchDocumentProjectionError("memory projection schema is unsupported")
    vault_id = require_nonblank(str(memory_projection.get("vaultId") or ""), field="vault_id")
    owner_subject_id = require_nonblank(
        str(memory_projection.get("ownerSubjectId") or ""),
        field="owner_subject_id",
    )
    checkpoint = require_nonblank(
        str(memory_projection.get("checkpoint") or ""),
        field="projection_checkpoint",
    )
    authority_epoch = memory_projection.get("authorityEpoch")
    if (
        not isinstance(authority_epoch, int)
        or isinstance(authority_epoch, bool)
        or authority_epoch < 0
    ):
        raise OwnerTruthSearchDocumentProjectionError(
            "memory projection authorityEpoch must be a non-negative integer"
        )
    entries = memory_projection.get("entries")
    if not isinstance(entries, list):
        raise OwnerTruthSearchDocumentProjectionError("memory projection entries must be a list")
    try:
        eligibility = evaluate_formal_fact_eligibility(memory_projection)
    except FormalFactEligibilityError as error:
        raise OwnerTruthSearchDocumentProjectionError(str(error)) from error
    groups = _semantic_consolidation_groups(memory_projection)
    if not groups:
        documents = tuple(
            _search_document_from_projection_entry(
                entry,
                vault_id=vault_id,
                owner_subject_id=owner_subject_id,
                authority_epoch=authority_epoch,
            )
            for entry in eligibility.eligible_entries
        )
    else:
        entries_by_version = _projection_entries_by_version(entries)
        grouped_version_ids = {
            version_id
            for group in groups
            for version_id in group.get("supportingMemoryVersionIds", [])
            if isinstance(version_id, str)
        }
        grouped_documents = tuple(
            _search_document_from_semantic_group(
                group,
                entries_by_version=entries_by_version,
                vault_id=vault_id,
                owner_subject_id=owner_subject_id,
                authority_epoch=authority_epoch,
            )
            for group in groups
            if (
                str(group.get("status") or "") in {"ready", "merged"}
                and str(group.get("representativeMemoryVersionId") or "")
                in eligibility.eligible_memory_version_ids
            )
        )
        ungrouped_documents = tuple(
            _search_document_from_projection_entry(
                entry,
                vault_id=vault_id,
                owner_subject_id=owner_subject_id,
                authority_epoch=authority_epoch,
            )
            for entry in eligibility.eligible_entries
            if _projection_entry_memory_version_id(entry) not in grouped_version_ids
        )
        documents = (*grouped_documents, *ungrouped_documents)
    return OwnerTruthSearchDocumentProjection(
        vault_id=vault_id,
        owner_subject_id=owner_subject_id,
        authority_epoch=authority_epoch,
        checkpoint=checkpoint,
        documents=documents,
    )


def build_owner_truth_memory_search_query_plan(
    *,
    projection: OwnerTruthSearchDocumentProjection,
    query: str,
    limit: int,
) -> OwnerTruthMemorySearchQueryPlan:
    if not isinstance(projection, OwnerTruthSearchDocumentProjection):
        raise TypeError("projection must be an OwnerTruthSearchDocumentProjection")
    return OwnerTruthMemorySearchQueryPlan(
        vault_id=projection.vault_id,
        owner_subject_id=projection.owner_subject_id,
        authority_epoch=projection.authority_epoch,
        projection_checkpoint=projection.checkpoint,
        normalized_query=query,
        limit=limit,
    )


def search_document_projection_digest(
    projection: OwnerTruthSearchDocumentProjection,
) -> str:
    """Hash exact private index material for repository integrity checks.

    The digest binds current citation metadata and private search fields without
    rendering those fields in an API result.  It is a rebuildable projection
    checksum, never an Owner Truth authority record.
    """

    if not isinstance(projection, OwnerTruthSearchDocumentProjection):
        raise TypeError("projection must be an OwnerTruthSearchDocumentProjection")
    payload = {
        "schemaVersion": OWNER_TRUTH_SEARCH_DOCUMENT_PROJECTION_SCHEMA_VERSION,
        "vaultId": projection.vault_id,
        "ownerSubjectId": projection.owner_subject_id,
        "authorityEpoch": projection.authority_epoch,
        "sourceCheckpoint": projection.checkpoint,
        "documents": [
            {
                "memoryId": document.memory_id,
                "memoryVersionId": document.memory_version_id,
                "contentHash": document.content_hash,
                "contentSchemaVersion": document.content_schema_version,
                "memoryKind": document.memory_kind,
                "perspectiveType": document.perspective_type,
                "sensitivity": document.sensitivity,
                "searchText": document.search_text,
                "structuredTerms": list(document.structured_terms),
                "textWasTruncated": document.text_was_truncated,
            }
            for document in projection.documents
        ],
    }
    return sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def explicit_answer_topic(query: str) -> str | None:
    """Short noun-like topic at the end of a leading relative clause."""
    lead, comma, rest = query.partition(",")
    if not comma or not rest.strip() or "?" in lead:
        return None
    match = re.search(r"的([\u3400-\u9fff]{2,4})$", lead)
    if match and match[1] not in _QUERY_STOP_TERMS:
        return match[1]
    return None


def search_owner_truth_documents(
    *,
    projection: OwnerTruthSearchDocumentProjection,
    query_plan: OwnerTruthMemorySearchQueryPlan,
    answer_eligible_versions: frozenset[str] | None = None,
) -> tuple[OwnerTruthMemorySearchHit, ...]:
    """Run a deterministic, owner-scoped fallback until semantic ranking exists."""

    if not isinstance(projection, OwnerTruthSearchDocumentProjection):
        raise TypeError("projection must be an OwnerTruthSearchDocumentProjection")
    if not isinstance(query_plan, OwnerTruthMemorySearchQueryPlan):
        raise TypeError("query_plan must be an OwnerTruthMemorySearchQueryPlan")
    if (
        projection.vault_id != query_plan.vault_id
        or projection.owner_subject_id != query_plan.owner_subject_id
        or projection.authority_epoch != query_plan.authority_epoch
        or projection.checkpoint != query_plan.projection_checkpoint
    ):
        raise OwnerTruthMemorySearchReadError("QueryPlan does not match the current projection")
    scored: list[tuple[int, int, OwnerTruthSearchDocument, str]] = []
    query = query_plan.normalized_query
    # Most documents share no prefix with most query terms. A missing
    # first character rules out its whole bucket, independently per field.
    # Keep full-query scoring and every original non-overlapping count.
    terms_by_initial: dict[str, list[tuple[str, int]]] = {}
    for term in _deterministic_query_terms(query):
        terms_by_initial.setdefault(term[:1], []).append((term, min(len(term), 8) ** 2))
    required_evidence_markers = _query_required_evidence_markers(query)
    for document in projection.documents:
        if required_evidence_markers and not _document_contains_any_marker(
            document,
            required_evidence_markers,
        ):
            continue
        structured_match_count = sum(
            1 for term in document.structured_terms if query in term
        )
        text_match_count = document.search_text.count(query)
        term_score = 0
        term_match_count = 0
        # A miss in the joined string proves absence in every field. For
        # possible hits count original fields, never matches across boundaries.
        structured_text = "\n".join(document.structured_terms)
        for initial, terms in terms_by_initial.items():
            in_text = initial in document.search_text
            in_fields = initial in structured_text
            if not (in_text or in_fields):
                continue
            for term, weight in terms:
                structured_hits = 0
                if in_fields and term in structured_text:
                    structured_hits = sum(1 for value in document.structured_terms if term in value)
                text_hits = document.search_text.count(term) if in_text else 0
                term_score += (structured_hits * 5 + text_hits) * weight
                term_match_count += structured_hits + text_hits
        if structured_match_count == 0 and text_match_count == 0 and term_match_count == 0:
            continue
        match_count = structured_match_count + text_match_count + term_match_count
        if structured_match_count:
            match_kind = "structuredTerm"
        elif text_match_count:
            match_kind = "searchText"
        else:
            match_kind = "queryTerm"
        score = (
            structured_match_count * 10_000
            + min(text_match_count, 99) * 1_000
            + term_score
        )
        scored.append((score, match_count, document, match_kind))
    scored.sort(key=lambda item: (-item[0], -item[1], item[2].memory_version_id))
    # A repeated generic phrase can otherwise crowd a unique object out
    # before the first cut. Never add hits or change public search ranking.
    if answer_eligible_versions is not None and (topic := explicit_answer_topic(query)):
        matches = [
            i for i, (_, _, doc, _) in enumerate(scored)
            if doc.memory_version_id in answer_eligible_versions and topic in doc.search_text
        ]
        if len(matches) == 1:
            scored.insert(0, scored.pop(matches[0]))
    return tuple(
        OwnerTruthMemorySearchHit(
            document=document,
            rank=index,
            match_kind=match_kind,
            match_count=match_count,
        )
        for index, (_score, match_count, document, match_kind) in enumerate(
            scored[: query_plan.limit],
            start=1,
        )
    )


def _deterministic_query_terms(query: str) -> tuple[str, ...]:
    """Derive bounded lexical terms without provider or cross-scope reads.

    Full-query matches remain authoritative. These terms only make natural
    Chinese questions such as ``请陪我回忆父亲修自行车`` match a confirmed
    memory containing ``父亲修好自行车``. The function is deterministic and
    deliberately does not claim semantic/vector ranking.
    """

    terms: set[str] = set()
    for phrase, synonyms in _QUERY_SYNONYM_GROUPS:
        if phrase in query:
            terms.update(synonyms)
    for token in _QUERY_TOKEN_PATTERN.findall(query):
        if token.isascii():
            if len(token) >= 2:
                terms.add(token)
            continue
        if len(token) <= 4:
            if len(token) >= 2 and token not in _QUERY_STOP_TERMS:
                terms.add(token)
            continue
        for size in range(4, 1, -1):
            for start in range(0, len(token) - size + 1):
                term = token[start : start + size]
                if term not in _QUERY_STOP_TERMS:
                    terms.add(term)
                if len(terms) >= 96:
                    break
            if len(terms) >= 96:
                break
    return tuple(sorted(terms, key=lambda item: (-len(item), item)))


def has_direct_query_match(document: OwnerTruthSearchDocument, normalized_query: str) -> bool:
    """Require a literal phrase, not just expanded synonyms or short fragments."""
    if not normalized_query:
        return False
    if normalized_query in document.search_text:
        return True
    # A name can be partially transcribed. Also accept two distinct literal
    # trigrams, but never count a repeated word twice or rely on synonyms.
    found_trigram = False
    for term in _deterministic_query_terms(normalized_query):
        if len(term) < 3 or term not in normalized_query or term not in document.search_text:
            continue
        if len(term) >= 4 or found_trigram:
            return True
        found_trigram = True
    return False


def _query_required_evidence_markers(query: str) -> tuple[str, ...]:
    """Return type/object evidence that broad synonym matches must satisfy."""

    if "口味" in query or "饮食" in query:
        return (*_FOOD_EVIDENCE_MARKERS, "喝", "饮料", "咖啡")
    if any(marker in query for marker in _FOOD_QUERY_MARKERS):
        return _FOOD_EVIDENCE_MARKERS
    if any(marker in query for marker in _EDUCATION_QUERY_MARKERS):
        return _EDUCATION_EVIDENCE_MARKERS
    if any(marker in query for marker in _COLOR_QUERY_MARKERS):
        return _COLOR_EVIDENCE_MARKERS
    return ()


def _document_contains_any_marker(
    document: OwnerTruthSearchDocument,
    markers: Iterable[str],
) -> bool:
    searchable = " ".join((document.search_text, *document.structured_terms))
    return any(marker in searchable for marker in markers)


def _search_document_from_projection_entry(
    entry: Any,
    *,
    vault_id: str,
    owner_subject_id: str,
    authority_epoch: int,
) -> OwnerTruthSearchDocument:
    if not isinstance(entry, Mapping):
        raise OwnerTruthSearchDocumentProjectionError("memory projection entry must be an object")
    if str(entry.get("visibility") or "") != "owner":
        raise OwnerTruthSearchDocumentProjectionError("memory projection entry visibility is unsupported")
    citation = entry.get("citation")
    if not isinstance(citation, Mapping):
        raise OwnerTruthSearchDocumentProjectionError("memory projection entry citation is missing")
    content = entry.get("content")
    content_schema_version = str(entry.get("contentSchemaVersion") or "")
    search_text, structured_terms, was_truncated = _private_search_text(
        content,
        content_schema_version=content_schema_version,
    )
    return OwnerTruthSearchDocument(
        memory_id=str(citation.get("memoryId") or ""),
        memory_version_id=str(citation.get("memoryVersionId") or ""),
        vault_id=vault_id,
        owner_subject_id=owner_subject_id,
        authority_epoch=authority_epoch,
        content_hash=str(citation.get("contentHash") or ""),
        content_schema_version=content_schema_version,
        memory_kind=str(entry.get("memoryKind") or ""),
        perspective_type=str(entry.get("perspectiveType") or ""),
        sensitivity=str(entry.get("sensitivity") or ""),
        search_text=search_text,
        structured_terms=structured_terms,
        text_was_truncated=was_truncated,
    )


def _semantic_consolidation_groups(
    memory_projection: Mapping[str, Any],
) -> list[Mapping[str, Any]] | None:
    model = memory_projection.get("personMemoryModel")
    if not isinstance(model, Mapping):
        return None
    consolidation = model.get("semanticConsolidation")
    if not isinstance(consolidation, Mapping):
        return None
    groups = consolidation.get("groups")
    if not isinstance(groups, list) or any(not isinstance(item, Mapping) for item in groups):
        raise OwnerTruthSearchDocumentProjectionError(
            "person-memory semantic consolidation is invalid"
        )
    return list(groups)


def _projection_entries_by_version(
    entries: list[Any],
) -> dict[str, Mapping[str, Any]]:
    result: dict[str, Mapping[str, Any]] = {}
    for entry in entries:
        if not isinstance(entry, Mapping):
            raise OwnerTruthSearchDocumentProjectionError(
                "memory projection entry must be an object"
            )
        citation = entry.get("citation")
        if not isinstance(citation, Mapping):
            raise OwnerTruthSearchDocumentProjectionError(
                "memory projection entry citation is missing"
            )
        version_id = str(citation.get("memoryVersionId") or "").strip()
        if not version_id or version_id in result:
            raise OwnerTruthSearchDocumentProjectionError(
                "memory projection entries contain an invalid current version"
            )
        result[version_id] = entry
    return result


def _projection_entry_memory_version_id(entry: Mapping[str, Any]) -> str:
    citation = entry.get("citation")
    if isinstance(citation, Mapping):
        version_id = str(citation.get("memoryVersionId") or "").strip()
        if version_id:
            return version_id
    version_id = str(entry.get("memoryVersionId") or "").strip()
    if version_id:
        return version_id
    raise OwnerTruthSearchDocumentProjectionError(
        "memory projection entry citation is missing"
    )


def _search_document_from_semantic_group(
    group: Mapping[str, Any],
    *,
    entries_by_version: Mapping[str, Mapping[str, Any]],
    vault_id: str,
    owner_subject_id: str,
    authority_epoch: int,
) -> OwnerTruthSearchDocument:
    representative_id = str(group.get("representativeMemoryVersionId") or "").strip()
    supporting_ids = group.get("supportingMemoryVersionIds")
    if (
        not representative_id
        or not isinstance(supporting_ids, list)
        or not supporting_ids
        or any(not isinstance(item, str) or not item.strip() for item in supporting_ids)
        or representative_id not in supporting_ids
    ):
        raise OwnerTruthSearchDocumentProjectionError(
            "semantic memory group has invalid evidence references"
        )
    representative = entries_by_version.get(representative_id)
    if representative is None:
        raise OwnerTruthSearchDocumentProjectionError(
            "semantic memory representative is not in the current projection"
        )

    search_parts: list[str] = []
    structured_terms: set[str] = set()
    was_truncated = False
    group_text = str(group.get("searchText") or "").strip()
    if group_text:
        search_parts.append(_normalized_text(group_text, field="semantic group search text"))
    for version_id in supporting_ids:
        entry = entries_by_version.get(version_id)
        if entry is None:
            raise OwnerTruthSearchDocumentProjectionError(
                "semantic memory evidence is not in the current projection"
            )
        content = entry.get("content")
        content_schema_version = str(entry.get("contentSchemaVersion") or "")
        text, terms, entry_was_truncated = _private_search_text(
            content,
            content_schema_version=content_schema_version,
        )
        if text:
            search_parts.append(text)
        structured_terms.update(terms)
        was_truncated = was_truncated or entry_was_truncated

    combined_text = " ".join(dict.fromkeys(search_parts))
    if len(combined_text) > OWNER_TRUTH_MEMORY_SEARCH_MAX_DOCUMENT_CHARACTERS:
        combined_text = combined_text[:OWNER_TRUTH_MEMORY_SEARCH_MAX_DOCUMENT_CHARACTERS]
        was_truncated = True
    citation = representative.get("citation")
    if not isinstance(citation, Mapping):
        raise OwnerTruthSearchDocumentProjectionError(
            "semantic memory representative citation is missing"
        )
    return OwnerTruthSearchDocument(
        memory_id=str(citation.get("memoryId") or ""),
        memory_version_id=representative_id,
        vault_id=vault_id,
        owner_subject_id=owner_subject_id,
        authority_epoch=authority_epoch,
        content_hash=str(citation.get("contentHash") or ""),
        content_schema_version=str(representative.get("contentSchemaVersion") or ""),
        memory_kind=str(representative.get("memoryKind") or ""),
        perspective_type=str(representative.get("perspectiveType") or ""),
        sensitivity=str(representative.get("sensitivity") or ""),
        search_text=combined_text,
        structured_terms=tuple(sorted(structured_terms)),
        text_was_truncated=was_truncated,
    )


__all__ = [
    "OWNER_TRUTH_MEMORY_SEARCH_MAX_LIMIT",
    "OWNER_TRUTH_MEMORY_SEARCH_READ_SCHEMA_VERSION",
    "OWNER_TRUTH_MEMORY_SEARCH_RETRIEVAL_MODE",
    "OWNER_TRUTH_SEARCH_DOCUMENT_PROJECTION_SCHEMA_VERSION",
    "OWNER_TRUTH_SEARCH_DOCUMENT_REBUILD_SCHEMA_VERSION",
    "OwnerTruthMemorySearchHit",
    "OwnerTruthMemorySearchQueryPlan",
    "OwnerTruthMemorySearchReadError",
    "OwnerTruthMemorySearchReadResult",
    "OwnerTruthSearchDocument",
    "OwnerTruthSearchDocumentProjection",
    "OwnerTruthSearchDocumentProjectionError",
    "OwnerTruthSearchDocumentProjectionRebuildResult",
    "build_owner_truth_memory_search_query_plan",
    "build_owner_truth_search_document_projection",
    "search_document_projection_digest",
    "search_owner_truth_documents",
]
