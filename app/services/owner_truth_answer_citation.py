"""Immutable Answer/Citation evidence over confirmed Owner Truth Context V4.

The legacy QA lane keeps using the Context shadow.  A server-authorized
closed-pilot Owner uses the same confirmed-projection materialization that
drives the production Context authority.  Both paths persist only hashes and
typed citations; neither retains raw question/answer text or changes a legacy
public Echo response.
"""

from __future__ import annotations

from contextlib import nullcontext
from copy import deepcopy
from dataclasses import dataclass
from hashlib import sha256
import json
import re
from threading import RLock
from typing import Any, ContextManager, Mapping, Protocol
from uuid import UUID, uuid5

from app.domain.owner_truth.memory_projection import (
    OwnerTruthMemoryProjectionAccessDenied,
    OwnerTruthMemoryProjectionError,
)
from app.domain.owner_truth.source_commands import OwnerTruthCommandContext
from app.services.echo_provider_timing import echo_phase
from app.services.owner_truth_context_shadow_build import OwnerTruthContextShadowBuildService
from app.services.owner_truth_context_materialization import OwnerTruthContextMaterializationService
from app.services.owner_truth_memory_projection import OwnerTruthMemoryProjectionService


OWNER_TRUTH_ANSWER_CITATION_SCHEMA_VERSION = "owner-truth-answer-citation-v1"
_ANSWER_NAMESPACE = UUID("a55c6a58-3cff-4be1-8a9e-8c2cf9afbc7b")
_IDENTIFIER_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9_.:-]{0,127}$")
_HASH_PATTERN = re.compile(r"^[a-f0-9]{64}$")
_MAX_ANSWER_CHARS = 32768


class OwnerTruthAnswerCitationError(OwnerTruthMemoryProjectionError):
    """An Answer/Citation evidence record cannot be safely persisted."""


class OwnerTruthAnswerCitationConflict(OwnerTruthAnswerCitationError):
    """A command id was reused with different Answer/Citation meaning."""


class OwnerTruthAnswerCitationUnavailable(OwnerTruthAnswerCitationError):
    """The Answer/Citation persistence boundary is disabled."""


def _canonical_json(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise OwnerTruthAnswerCitationError("answer citation values must be JSON serializable") from exc


def _digest(value: Any) -> str:
    return sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _nonblank_text(value: Any, *, field: str) -> str:
    if not isinstance(value, str):
        raise OwnerTruthAnswerCitationError(f"{field} must be text")
    normalized = value.strip()
    if not normalized:
        raise OwnerTruthAnswerCitationError(f"{field} must be nonblank")
    return normalized


def _opaque_identifier(value: Any, *, field: str) -> str:
    normalized = _nonblank_text(value, field=field)
    if _IDENTIFIER_PATTERN.fullmatch(normalized) is None:
        raise OwnerTruthAnswerCitationError(f"{field} must be an opaque identifier")
    return normalized


def _uuid(value: Any, *, field: str) -> str:
    normalized = _nonblank_text(value, field=field)
    try:
        return str(UUID(normalized))
    except (TypeError, ValueError) as exc:
        raise OwnerTruthAnswerCitationError(f"{field} must be a UUID") from exc


def _positive_int(value: Any, *, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise OwnerTruthAnswerCitationError(f"{field} must be positive")
    return value


def _nonnegative_int(value: Any, *, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise OwnerTruthAnswerCitationError(f"{field} must be non-negative")
    return value


def _hash(value: Any, *, field: str) -> str:
    normalized = _nonblank_text(value, field=field)
    if _HASH_PATTERN.fullmatch(normalized) is None:
        raise OwnerTruthAnswerCitationError(f"{field} must be a sha256 digest")
    return normalized


def _assert_owner_context(context: OwnerTruthCommandContext) -> None:
    if not isinstance(context, OwnerTruthCommandContext):
        raise OwnerTruthAnswerCitationError("owner truth command context is required")
    if context.actor_subject_id != context.owner_subject_id:
        raise OwnerTruthMemoryProjectionAccessDenied(
            "only the Vault Owner may persist Answer/Citation evidence"
        )


def _citation_record(
    item: Mapping[str, Any],
    *,
    context: OwnerTruthCommandContext,
    position: int,
) -> dict[str, Any]:
    if not isinstance(item, Mapping):
        raise OwnerTruthAnswerCitationError("selected Context item must be an object")
    citation = item.get("citation")
    source_ref = item.get("sourceRef")
    if not isinstance(citation, Mapping) or not isinstance(source_ref, Mapping):
        raise OwnerTruthAnswerCitationError("selected Context item must carry typed citation and sourceRef")

    vault_id = _nonblank_text(citation.get("vaultId"), field="citation.vaultId")
    if vault_id != context.vault_id:
        raise OwnerTruthMemoryProjectionAccessDenied("typed citation belongs to another Vault")
    source_vault_id = _nonblank_text(source_ref.get("vaultId"), field="sourceRef.vaultId")
    if source_vault_id != context.vault_id:
        raise OwnerTruthMemoryProjectionAccessDenied("citation source belongs to another Vault")

    source_id = _uuid(citation.get("sourceId"), field="citation.sourceId")
    source_version = _positive_int(citation.get("sourceVersion"), field="citation.sourceVersion")
    if _uuid(source_ref.get("sourceId"), field="sourceRef.sourceId") != source_id:
        raise OwnerTruthAnswerCitationError("citation sourceRef must match citation sourceId")
    if _positive_int(source_ref.get("sourceVersion"), field="sourceRef.sourceVersion") != source_version:
        raise OwnerTruthAnswerCitationError("citation sourceRef must match citation sourceVersion")

    return {
        "position": position,
        "resolved": True,
        "resolution": "current_confirmed_projection_entry",
        "citation": {
            "vaultId": vault_id,
            "memoryId": _uuid(citation.get("memoryId"), field="citation.memoryId"),
            "memoryVersionId": _uuid(
                citation.get("memoryVersionId"), field="citation.memoryVersionId"
            ),
            "memoryVersion": _positive_int(citation.get("memoryVersion"), field="citation.memoryVersion"),
            "sourceId": source_id,
            "sourceVersion": source_version,
            "contentHash": _hash(citation.get("contentHash"), field="citation.contentHash"),
        },
    }


@dataclass(frozen=True)
class OwnerTruthAnswerCitationCommand:
    """One idempotent answer evidence write.

    ``answer_text`` exists only while hashing this command.  Repositories are
    forbidden from retaining it; persisted records carry a digest and length.
    """

    command_id: str
    answer_text: str
    context_trace_id: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "command_id", _opaque_identifier(self.command_id, field="command_id"))
        answer_text = _nonblank_text(self.answer_text, field="answer_text")
        if len(answer_text) > _MAX_ANSWER_CHARS:
            raise OwnerTruthAnswerCitationError("answer_text exceeds the QA evidence limit")
        object.__setattr__(self, "answer_text", answer_text)
        context_trace_id = self.context_trace_id
        if context_trace_id is not None:
            context_trace_id = _opaque_identifier(
                context_trace_id,
                field="context_trace_id",
            )
        object.__setattr__(self, "context_trace_id", context_trace_id)

    @property
    def command_id_hash(self) -> str:
        return sha256(self.command_id.encode("utf-8")).hexdigest()

    @property
    def answer_hash(self) -> str:
        return sha256(self.answer_text.encode("utf-8")).hexdigest()

    @property
    def answer_length(self) -> int:
        return len(self.answer_text)

    @property
    def context_trace_id_hash(self) -> str | None:
        if self.context_trace_id is None:
            return None
        return sha256(self.context_trace_id.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class OwnerTruthAnswerCitationResult:
    outcome: str
    answer_id: str
    command_id_hash: str
    context_hash: str
    context_version: str
    context_trace_id_hash: str | None
    query_hash: str | None
    answer_hash: str
    answer_length: int
    authority_epoch: int | None
    projection_checkpoint: str | None
    citation_count: int
    citations: tuple[Mapping[str, Any], ...]
    fallbacks: tuple[str, ...]


class OwnerTruthAnswerCitationStore(Protocol):
    def owner_truth_memory_projection_repository(self) -> Any:
        ...

    def owner_truth_answer_citation_repository(self) -> Any:
        ...


def _record_input(
    *,
    context: OwnerTruthCommandContext,
    command: OwnerTruthAnswerCitationCommand,
    context_build: Mapping[str, Any],
) -> dict[str, Any]:
    if not isinstance(context_build, Mapping):
        raise OwnerTruthAnswerCitationError("Context shadow build result must be an object")
    context_hash = _hash(context_build.get("contextHash"), field="contextHash")
    context_version = _nonblank_text(context_build.get("contextVersion"), field="contextVersion")
    request = context_build.get("request")
    authority = context_build.get("authority")
    selected_context = context_build.get("selectedContext")
    fallbacks = context_build.get("fallbacks")
    if not isinstance(request, Mapping) or not isinstance(authority, Mapping):
        raise OwnerTruthAnswerCitationError("Context shadow build metadata is invalid")
    if not isinstance(selected_context, list) or not isinstance(fallbacks, list):
        raise OwnerTruthAnswerCitationError("Context shadow build lists are invalid")

    raw_query_hash = request.get("queryHash")
    query_hash = None if raw_query_hash is None else _hash(raw_query_hash, field="request.queryHash")
    query_length = _nonnegative_int(request.get("queryLength"), field="request.queryLength")
    authority_epoch = authority.get("authorityEpoch")
    if authority_epoch is not None:
        authority_epoch = _nonnegative_int(authority_epoch, field="authority.authorityEpoch")
    checkpoint = authority.get("projectionCheckpoint")
    if checkpoint is not None:
        checkpoint = _hash(checkpoint, field="authority.projectionCheckpoint")
    if _nonblank_text(authority.get("vaultId"), field="authority.vaultId") != context.vault_id:
        raise OwnerTruthMemoryProjectionAccessDenied("Context shadow build belongs to another Vault")

    answer_id = str(uuid5(_ANSWER_NAMESPACE, f"{context.vault_id}:{command.command_id_hash}"))
    citations = [
        _citation_record(item, context=context, position=index)
        for index, item in enumerate(selected_context, start=1)
    ]
    for citation in citations:
        citation["citationId"] = str(
            uuid5(_ANSWER_NAMESPACE, f"{answer_id}:{citation['position']}")
        )
    normalized_fallbacks = tuple(_nonblank_text(item, field="fallback") for item in fallbacks)
    return {
        "answerId": answer_id,
        "vaultId": context.vault_id,
        "ownerSubjectId": context.owner_subject_id,
        "commandIdHash": command.command_id_hash,
        "contextHash": context_hash,
        "contextVersion": context_version,
        "contextTraceIdHash": command.context_trace_id_hash,
        "queryHash": query_hash,
        "queryLength": query_length,
        "answerHash": command.answer_hash,
        "answerLength": command.answer_length,
        "authorityEpoch": authority_epoch,
        "projectionCheckpoint": checkpoint,
        "selectedCount": (context_build.get("groundingCounts") or {}).get("selectedCount"),
        "citations": citations,
        "fallbacks": normalized_fallbacks,
    }


def _payload_hash(record: Mapping[str, Any]) -> str:
    return _digest(
        {
            "contextHash": record["contextHash"],
            "contextVersion": record["contextVersion"],
            "contextTraceIdHash": record["contextTraceIdHash"],
            "queryHash": record["queryHash"],
            "queryLength": record["queryLength"],
            "answerHash": record["answerHash"],
            "answerLength": record["answerLength"],
            "authorityEpoch": record["authorityEpoch"],
            "projectionCheckpoint": record["projectionCheckpoint"],
            "citations": record["citations"],
            **({"selectedCount": record["selectedCount"]} if record.get("selectedCount") is not None else {}),
            "fallbacks": record["fallbacks"],
        }
    )


def _result_from_record(record: Mapping[str, Any], *, outcome: str) -> OwnerTruthAnswerCitationResult:
    citations = record.get("citations")
    fallbacks = record.get("fallbacks")
    if not isinstance(citations, list) or not isinstance(fallbacks, (list, tuple)):
        raise OwnerTruthAnswerCitationError("persisted Answer/Citation record is malformed")
    return OwnerTruthAnswerCitationResult(
        outcome=outcome,
        answer_id=_uuid(record.get("answerId"), field="answerId"),
        command_id_hash=_hash(record.get("commandIdHash"), field="commandIdHash"),
        context_hash=_hash(record.get("contextHash"), field="contextHash"),
        context_version=_nonblank_text(record.get("contextVersion"), field="contextVersion"),
        context_trace_id_hash=None
        if record.get("contextTraceIdHash") is None
        else _hash(record.get("contextTraceIdHash"), field="contextTraceIdHash"),
        query_hash=None
        if record.get("queryHash") is None
        else _hash(record.get("queryHash"), field="queryHash"),
        answer_hash=_hash(record.get("answerHash"), field="answerHash"),
        answer_length=_nonnegative_int(record.get("answerLength"), field="answerLength"),
        authority_epoch=None
        if record.get("authorityEpoch") is None
        else _nonnegative_int(record.get("authorityEpoch"), field="authorityEpoch"),
        projection_checkpoint=None
        if record.get("projectionCheckpoint") is None
        else _hash(record.get("projectionCheckpoint"), field="projectionCheckpoint"),
        citation_count=len(citations),
        citations=tuple(deepcopy(citations)),
        fallbacks=tuple(str(item) for item in fallbacks),
    )


class InMemoryOwnerTruthAnswerCitationRepository:
    """Semantic double for immutable, command-idempotent Answer/Citation records."""

    def __init__(self) -> None:
        self._lock = RLock()
        self._records: dict[tuple[str, str], dict[str, Any]] = {}

    def record(
        self,
        *,
        context: OwnerTruthCommandContext,
        record: Mapping[str, Any],
    ) -> OwnerTruthAnswerCitationResult:
        _assert_owner_context(context)
        normalized = deepcopy(dict(record))
        key = (context.vault_id, str(normalized["commandIdHash"]))
        payload_hash = _payload_hash(normalized)
        with self._lock:
            existing = self._records.get(key)
            if existing is not None:
                if existing["payloadHash"] != payload_hash:
                    raise OwnerTruthAnswerCitationConflict(
                        "commandId cannot be reused with different Answer/Citation evidence"
                    )
                return _result_from_record(existing, outcome="deduplicated")
            normalized["payloadHash"] = payload_hash
            self._records[key] = normalized
            return _result_from_record(normalized, outcome="created")

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return deepcopy({
                "records": list(self._records.values()),
            })

    def find_citation(
        self,
        *,
        context: OwnerTruthCommandContext,
        answer_id: str,
        citation_id: str,
    ) -> dict[str, Any] | None:
        """Resolve one immutable citation without exposing answer text."""

        _assert_owner_context(context)
        with self._lock:
            for record in self._records.values():
                if (
                    str(record.get("vaultId") or "") != context.vault_id
                    or str(record.get("ownerSubjectId") or "") != context.owner_subject_id
                    or str(record.get("answerId") or "") != answer_id
                ):
                    continue
                for citation in record.get("citations") or []:
                    if str(citation.get("citationId") or "") == citation_id:
                        return deepcopy(dict(citation))
        return None

    def find_answer(
        self,
        *,
        context: OwnerTruthCommandContext,
        answer_id: str,
    ) -> dict[str, Any] | None:
        """Resolve one hash-only Answer receipt for the same Owner Vault.

        This intentionally returns only the already stored QA evidence shape.
        The raw question and answer have never entered the repository.
        """

        _assert_owner_context(context)
        normalized_answer_id = _uuid(answer_id, field="answer_id")
        with self._lock:
            for record in self._records.values():
                if (
                    str(record.get("vaultId") or "") == context.vault_id
                    and str(record.get("ownerSubjectId") or "") == context.owner_subject_id
                    and str(record.get("answerId") or "") == normalized_answer_id
                ):
                    return deepcopy(dict(record))
        return None


class PostgresOwnerTruthAnswerCitationRepository:
    """Postgres writer bound to one request Unit of Work."""

    def __init__(self, connection: Any) -> None:
        if connection is None:
            raise ValueError("an active database connection is required")
        self._connection = connection

    def record(
        self,
        *,
        context: OwnerTruthCommandContext,
        record: Mapping[str, Any],
    ) -> OwnerTruthAnswerCitationResult:
        _assert_owner_context(context)
        normalized = deepcopy(dict(record))
        payload_hash = _payload_hash(normalized)
        with self._cursor() as cursor:
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0)) AS locked",
                (f"owner-truth-answer-citation:{context.vault_id}:{normalized['commandIdHash']}",),
            )
            cursor.execute(
                """
                SELECT id, command_id_hash, command_payload_hash, context_hash, context_version,
                    context_trace_id_hash,
                    query_hash, query_length, answer_hash, answer_length,
                    authority_epoch, projection_checkpoint, fallbacks
                FROM owner_truth.answers
                WHERE vault_id = %s AND command_id_hash = %s
                FOR UPDATE
                """,
                (context.vault_id, normalized["commandIdHash"]),
            )
            existing = cursor.fetchone()
            if existing is not None:
                if str(existing["command_payload_hash"]) != payload_hash:
                    raise OwnerTruthAnswerCitationConflict(
                        "commandId cannot be reused with different Answer/Citation evidence"
                    )
                return self._existing_result(cursor, context=context, row=existing, outcome="deduplicated")

            self._assert_active_vault(cursor, context=context, authority_epoch=normalized["authorityEpoch"])
            cursor.execute(
                """
                INSERT INTO owner_truth.answers (
                    id, vault_id, owner_subject_id, command_id_hash,
                    command_payload_hash, context_hash, context_version,
                    context_trace_id_hash,
                    query_hash, query_length, answer_hash, answer_length,
                    authority_epoch, projection_checkpoint, fallbacks, selected_count
                ) VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
                )
                """,
                self._adapt_params(
                    (
                        normalized["answerId"],
                        normalized["vaultId"],
                        normalized["ownerSubjectId"],
                        normalized["commandIdHash"],
                        payload_hash,
                        normalized["contextHash"],
                        normalized["contextVersion"],
                        normalized["contextTraceIdHash"],
                        normalized["queryHash"],
                        normalized["queryLength"],
                        normalized["answerHash"],
                        normalized["answerLength"],
                        normalized["authorityEpoch"],
                        normalized["projectionCheckpoint"],
                        list(normalized["fallbacks"]),
                        normalized.get("selectedCount"),
                    )
                ),
            )
            for citation in normalized["citations"]:
                fields = citation["citation"]
                cursor.execute(
                    """
                    INSERT INTO owner_truth.answer_citations (
                        id, vault_id, answer_id, citation_position,
                        memory_id, memory_version_id, memory_version,
                        source_id, source_version, content_hash
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        citation["citationId"],
                        context.vault_id,
                        normalized["answerId"],
                        citation["position"],
                        fields["memoryId"],
                        fields["memoryVersionId"],
                        fields["memoryVersion"],
                        fields["sourceId"],
                        fields["sourceVersion"],
                        fields["contentHash"],
                    ),
                )

            stored = dict(normalized)
            stored["payloadHash"] = payload_hash
            return _result_from_record(stored, outcome="created")

    def _existing_result(
        self,
        cursor: Any,
        *,
        context: OwnerTruthCommandContext,
        row: Mapping[str, Any],
        outcome: str,
    ) -> OwnerTruthAnswerCitationResult:
        answer_id = str(row["id"])
        cursor.execute(
            """
            SELECT id, citation_position, memory_id, memory_version_id, memory_version,
                source_id, source_version, content_hash
            FROM owner_truth.answer_citations
            WHERE vault_id = %s AND answer_id = %s
            ORDER BY citation_position ASC
            """,
            (context.vault_id, answer_id),
        )
        citations = [
            {
                "citationId": str(item["id"]),
                "position": int(item["citation_position"]),
                "resolved": True,
                "resolution": "current_confirmed_projection_entry",
                "citation": {
                    "vaultId": context.vault_id,
                    "memoryId": str(item["memory_id"]),
                    "memoryVersionId": str(item["memory_version_id"]),
                    "memoryVersion": int(item["memory_version"]),
                    "sourceId": str(item["source_id"]),
                    "sourceVersion": int(item["source_version"]),
                    "contentHash": str(item["content_hash"]),
                },
            }
            for item in cursor.fetchall()
        ]
        fallbacks = row["fallbacks"]
        if isinstance(fallbacks, str):
            fallbacks = json.loads(fallbacks)
        record = {
            "answerId": answer_id,
            "commandIdHash": str(row.get("command_id_hash") or ""),
            "contextHash": str(row["context_hash"]),
            "contextVersion": str(row["context_version"]),
            "contextTraceIdHash": row.get("context_trace_id_hash"),
            "queryHash": row["query_hash"],
            "answerHash": str(row["answer_hash"]),
            "answerLength": int(row["answer_length"]),
            "authorityEpoch": row["authority_epoch"],
            "projectionCheckpoint": row["projection_checkpoint"],
            "citations": citations,
            "fallbacks": list(fallbacks or []),
        }
        return _result_from_record(record, outcome=outcome)

    def find_answer(
        self,
        *,
        context: OwnerTruthCommandContext,
        answer_id: str,
    ) -> dict[str, Any] | None:
        """Read one immutable QA receipt without exposing answer/query content."""

        _assert_owner_context(context)
        normalized_answer_id = _uuid(answer_id, field="answer_id")
        with self._cursor() as cursor:
            cursor.execute(
                """
                SELECT id, vault_id, owner_subject_id, command_id_hash,
                    context_hash, context_version, context_trace_id_hash,
                    query_hash, query_length,
                    answer_hash, answer_length, authority_epoch,
                    projection_checkpoint, fallbacks, selected_count
                FROM owner_truth.answers
                WHERE vault_id = %s AND id = %s AND owner_subject_id = %s
                FOR SHARE
                """,
                (context.vault_id, normalized_answer_id, context.owner_subject_id),
            )
            row = cursor.fetchone()
            if row is None:
                return None
            cursor.execute(
                """
                SELECT id, citation_position, memory_id, memory_version_id,
                    memory_version, source_id, source_version, content_hash
                FROM owner_truth.answer_citations
                WHERE vault_id = %s AND answer_id = %s
                ORDER BY citation_position ASC
                """,
                (context.vault_id, normalized_answer_id),
            )
            citations = [
                {
                    "citationId": str(item["id"]),
                    "position": int(item["citation_position"]),
                    "resolved": True,
                    "resolution": "recorded_current_confirmed_projection_entry",
                    "citation": {
                        "vaultId": context.vault_id,
                        "memoryId": str(item["memory_id"]),
                        "memoryVersionId": str(item["memory_version_id"]),
                        "memoryVersion": int(item["memory_version"]),
                        "sourceId": str(item["source_id"]),
                        "sourceVersion": int(item["source_version"]),
                        "contentHash": str(item["content_hash"]),
                    },
                }
                for item in cursor.fetchall()
            ]
            fallbacks = row["fallbacks"]
            if isinstance(fallbacks, str):
                fallbacks = json.loads(fallbacks)
            return {
                "answerId": str(row["id"]),
                "vaultId": str(row["vault_id"]),
                "ownerSubjectId": str(row["owner_subject_id"]),
                "commandIdHash": str(row["command_id_hash"]),
                "contextHash": str(row["context_hash"]),
                "contextVersion": str(row["context_version"]),
                "contextTraceIdHash": row["context_trace_id_hash"],
                "queryHash": row["query_hash"],
                "queryLength": int(row["query_length"]),
                "answerHash": str(row["answer_hash"]),
                "answerLength": int(row["answer_length"]),
                "authorityEpoch": (
                    None
                    if row["authority_epoch"] is None
                    else int(row["authority_epoch"])
                ),
                "projectionCheckpoint": row["projection_checkpoint"],
                "selectedCount": row["selected_count"],
                "citations": citations,
                "fallbacks": list(fallbacks or []),
            }

    @staticmethod
    def _assert_active_vault(
        cursor: Any,
        *,
        context: OwnerTruthCommandContext,
        authority_epoch: int | None,
    ) -> None:
        cursor.execute(
            """
            SELECT owner_subject_id, authority_epoch, status
            FROM owner_truth.vaults
            WHERE vault_id = %s
            FOR SHARE
            """,
            (context.vault_id,),
        )
        vault = cursor.fetchone()
        if (
            vault is None
            or str(vault["owner_subject_id"]) != context.owner_subject_id
            or str(vault["status"]) != "active"
        ):
            raise OwnerTruthMemoryProjectionAccessDenied("Vault is not active for this Owner")
        if authority_epoch is not None and int(vault["authority_epoch"]) != authority_epoch:
            raise OwnerTruthAnswerCitationConflict("Context authority epoch is stale")

    @staticmethod
    def _adapt_params(values: tuple[Any, ...]) -> tuple[Any, ...]:
        try:
            from psycopg.types.json import Jsonb
        except ImportError:  # pragma: no cover - production dependency
            return tuple(
                json.dumps(value, ensure_ascii=False, sort_keys=True)
                if isinstance(value, (Mapping, list, tuple))
                else value
                for value in values
            )
        return tuple(
            Jsonb(value) if isinstance(value, (Mapping, list, tuple)) else value
            for value in values
        )

    def _cursor(self):
        try:
            from psycopg.rows import dict_row
        except ImportError:  # pragma: no cover - production dependency
            dict_row = None
        return self._connection.cursor(row_factory=dict_row)


class OwnerTruthAnswerCitationService:
    """Persist immutable citations from the applicable confirmed-memory Context."""

    def __init__(self, store: OwnerTruthAnswerCitationStore, *, enabled: bool = False) -> None:
        self._store = store
        self._enabled = bool(enabled)

    def record(
        self,
        *,
        context: OwnerTruthCommandContext,
        command: OwnerTruthAnswerCitationCommand,
        context_payload: Mapping[str, Any] | None,
    ) -> OwnerTruthAnswerCitationResult:
        _assert_owner_context(context)
        if not self._enabled:
            raise OwnerTruthAnswerCitationUnavailable("Answer/Citation shadow persistence is disabled")
        with self._request_unit_of_work(
            correlation_id=f"owner-truth-answer-citation-{command.command_id_hash}",
            command_id=command.command_id_hash,
        ):
            context_build = self._build_context_evidence(
                context=context,
                context_payload=context_payload,
            )
            self._assert_context_build_is_current(
                context=context,
                context_build=context_build,
            )
            record = _record_input(
                context=context,
                command=command,
                context_build=context_build,
            )
            return self._store.owner_truth_answer_citation_repository().record(
                context=context,
                record=record,
            )

    def record_context_build(
        self,
        *,
        context: OwnerTruthCommandContext,
        command: OwnerTruthAnswerCitationCommand,
        context_build: Mapping[str, Any],
    ) -> OwnerTruthAnswerCitationResult:
        """Persist the exact Context materialization used by a public answer."""

        _assert_owner_context(context)
        if not self._enabled:
            raise OwnerTruthAnswerCitationUnavailable("Answer/Citation persistence is disabled")
        with self._request_unit_of_work(
            correlation_id=f"owner-truth-answer-citation:{context.vault_id}:{command.command_id_hash}",
            command_id=command.command_id_hash,
        ):
            self._assert_context_build_is_current(
                context=context,
                context_build=context_build,
            )
            record = _record_input(
                context=context,
                command=command,
                context_build=context_build,
            )
            return self._store.owner_truth_answer_citation_repository().record(
                context=context,
                record=record,
            )

    def _build_context_evidence(
        self,
        *,
        context: OwnerTruthCommandContext,
        context_payload: Mapping[str, Any] | None,
    ) -> Mapping[str, Any]:
        """Use the production materialization only after server policy capture.

        A client cannot select this branch: ``authorization_capture`` is set
        exclusively by the server-side release-policy gate.  The older
        explicit-QA route remains compatible with its shadow builder so
        existing regression fixtures keep their original semantics.
        """

        if context.authorization_capture is not None:
            return OwnerTruthContextMaterializationService(
                self._store,
                enabled=True,
            ).build(
                context=context,
                payload=context_payload,
            )
        return OwnerTruthContextShadowBuildService(
            self._store,
            enabled=True,
        ).build(
            context=context,
            payload=context_payload,
        )

    def _assert_context_build_is_current(
        self,
        *,
        context: OwnerTruthCommandContext,
        context_build: Mapping[str, Any],
    ) -> None:
        """Fail closed when a ready Context changed before evidence is written.

        The Postgres citation trigger remains the transaction-local final
        authority check.  This service-level check keeps the in-memory
        semantic double honest and makes the stale Context failure explicit
        before any immutable Answer/Citation receipt is attempted.
        """

        authority = context_build.get("authority")
        if not isinstance(authority, Mapping):
            raise OwnerTruthAnswerCitationError("Context shadow build authority is invalid")
        state = _nonblank_text(authority.get("state"), field="authority.state")
        if state != "ready":
            return

        expected_epoch = _nonnegative_int(
            authority.get("authorityEpoch"),
            field="authority.authorityEpoch",
        )
        expected_checkpoint = _hash(
            authority.get("projectionCheckpoint"),
            field="authority.projectionCheckpoint",
        )
        # Only state, epoch and checkpoint are consumed here. The citation
        # check read omits semanticConsolidation while rechecking every entry's
        # shape, rights and revisions under the same locks. Never reuse the
        # pre-generation snapshot for this fence.
        with echo_phase("citationCheck"):
            current_projection = OwnerTruthMemoryProjectionService(self._store).read_for_citation_check(
                context=context,
            )
        if not isinstance(current_projection, Mapping):
            raise OwnerTruthAnswerCitationConflict(
                "Context projection changed before Answer/Citation persistence"
            )
        current_state = _nonblank_text(current_projection.get("state"), field="projection.state")
        if current_state != "ready":
            raise OwnerTruthAnswerCitationConflict(
                "Context projection changed before Answer/Citation persistence"
            )
        current_epoch = _nonnegative_int(
            current_projection.get("authorityEpoch"),
            field="projection.authorityEpoch",
        )
        current_checkpoint = _hash(
            current_projection.get("checkpoint"),
            field="projection.checkpoint",
        )
        if (
            current_epoch != expected_epoch
            or current_checkpoint != expected_checkpoint
        ):
            raise OwnerTruthAnswerCitationConflict(
                "Context projection changed before Answer/Citation persistence"
            )

    def _request_unit_of_work(
        self,
        *,
        correlation_id: str,
        command_id: str,
    ) -> ContextManager[Any]:
        factory = getattr(self._store, "request_unit_of_work", None)
        if callable(factory):
            return factory(correlation_id=correlation_id, command_id=command_id)
        return nullcontext()


def answer_citation_summary(result: OwnerTruthAnswerCitationResult) -> dict[str, Any]:
    """Return QA-safe evidence without raw user question, answer, or memory text."""

    if not isinstance(result, OwnerTruthAnswerCitationResult):
        raise OwnerTruthAnswerCitationError("answer citation result is required")
    return {
        "schemaVersion": OWNER_TRUTH_ANSWER_CITATION_SCHEMA_VERSION,
        "outcome": result.outcome,
        "answerId": result.answer_id,
        "contextHash": result.context_hash,
        "contextVersion": result.context_version,
        "contextTraceIdHash": result.context_trace_id_hash,
        "queryHash": result.query_hash,
        "answerHash": result.answer_hash,
        "answerLength": result.answer_length,
        "authorityEpoch": result.authority_epoch,
        "projectionCheckpoint": result.projection_checkpoint,
        "citationCount": result.citation_count,
        "citations": [deepcopy(dict(item)) for item in result.citations],
        "fallbacks": list(result.fallbacks),
    }


__all__ = [
    "InMemoryOwnerTruthAnswerCitationRepository",
    "OWNER_TRUTH_ANSWER_CITATION_SCHEMA_VERSION",
    "OwnerTruthAnswerCitationCommand",
    "OwnerTruthAnswerCitationConflict",
    "OwnerTruthAnswerCitationError",
    "OwnerTruthAnswerCitationResult",
    "OwnerTruthAnswerCitationService",
    "OwnerTruthAnswerCitationUnavailable",
    "PostgresOwnerTruthAnswerCitationRepository",
    "answer_citation_summary",
]
