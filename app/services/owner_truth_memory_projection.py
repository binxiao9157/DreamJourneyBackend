"""Owner Truth MemoryVersion projection rebuild/read service.

This is intentionally a default-off shadow read model.  It does not replace
legacy KBLite writes, `/context/build`, or any public route in this slice.  A
checkpoint is served only when it matches the current Owner Vault authority
epoch and the complete active MemoryVersion input set; otherwise reads fail
closed as ``rebuilding``.
"""

from __future__ import annotations

from contextlib import nullcontext
from copy import deepcopy
import json
from threading import RLock
from typing import Any, ContextManager, Mapping, Protocol

from app.domain.owner_truth.memory_projection import (
    OWNER_TRUTH_MEMORY_PROJECTION_SCHEMA_VERSION,
    OWNER_TRUTH_MEMORY_PROJECTION_SOURCE,
    OwnerTruthMemoryProjectionAccessDenied,
    OwnerTruthMemoryProjectionError,
    OwnerTruthMemoryProjectionInput,
    OwnerTruthMemoryProjectionResult,
    build_ready_memory_projection,
    build_rebuilding_memory_projection,
    restore_persisted_ready_memory_projection,
)
from app.domain.owner_truth.candidate_decisions import OwnerTruthCandidateReviewAccessDenied
from app.domain.owner_truth.person_memory_model import PERSON_MEMORY_MODEL_ALGORITHM_VERSION
from app.domain.owner_truth.projection_rights import OwnerTruthProjectionRightsSnapshot
from app.domain.owner_truth.source_commands import OwnerTruthCommandContext
from app.services.owner_truth_projection_rights import (
    InMemoryOwnerTruthProjectionRightsRepository,
    OwnerTruthProjectionRightsRepository,
    PostgresOwnerTruthProjectionRightsRepository,
)


def _assert_owner_context(context: OwnerTruthCommandContext) -> None:
    if not isinstance(context, OwnerTruthCommandContext):
        raise OwnerTruthMemoryProjectionError("owner truth command context is required")
    if context.actor_subject_id != context.owner_subject_id:
        raise OwnerTruthMemoryProjectionAccessDenied(
            "only the Vault Owner may read a memory projection"
        )


def _copy_snapshot(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    return json.loads(json.dumps(dict(snapshot), ensure_ascii=False, sort_keys=True))


def _payload_from_entry(entry: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "content": deepcopy(entry["content"]),
        "evidenceRefs": deepcopy(entry["evidenceRefs"]),
    }


def _rights_rebuild_reason(rights: OwnerTruthProjectionRightsSnapshot) -> str:
    return "rightsRevoked" if not rights.projection_allowed else "rightsRevisionChanged"


class OwnerTruthMemoryProjectionEvidenceUnavailable(OwnerTruthMemoryProjectionError):
    """A current formal MemoryVersion references stale or unavailable evidence."""


class OwnerTruthMemoryProjectionStore(Protocol):
    def owner_truth_memory_projection_repository(self) -> Any:
        ...


class InMemoryOwnerTruthMemoryProjectionRepository:
    """Semantic double backed by the Candidate review repository's memory data."""

    def __init__(
        self,
        source_repository: Any,
        *,
        rights_repository: OwnerTruthProjectionRightsRepository | None = None,
    ) -> None:
        self._source_repository = source_repository
        self._rights_repository = rights_repository or InMemoryOwnerTruthProjectionRightsRepository()
        self._lock = RLock()
        self._snapshots: dict[tuple[str, int], dict[str, Any]] = {}

    def rebuild(
        self,
        *,
        context: OwnerTruthCommandContext,
    ) -> OwnerTruthMemoryProjectionResult:
        _assert_owner_context(context)
        authority_epoch, inputs = self._projection_inputs(context=context)
        memory_revision = self._memory_revision(context=context)
        rights = self._rights_snapshot(context=context, authority_epoch=authority_epoch)
        if not rights.projection_allowed:
            return OwnerTruthMemoryProjectionResult(
                outcome="blocked",
                snapshot=build_rebuilding_memory_projection(
                    vault_id=context.vault_id,
                    owner_subject_id=context.owner_subject_id,
                    authority_epoch=authority_epoch,
                    rights_snapshot=rights,
                    rebuild_reason=_rights_rebuild_reason(rights),
                ),
            )
        snapshot = build_ready_memory_projection(
            vault_id=context.vault_id,
            owner_subject_id=context.owner_subject_id,
            authority_epoch=authority_epoch,
            inputs=inputs,
            rights_snapshot=rights,
            memory_revision=memory_revision,
        )
        key = (context.vault_id, authority_epoch)
        with self._lock:
            existing = self._snapshots.get(key)
            outcome = (
                "unchanged"
                if existing is not None
                and existing.get("checkpoint") == snapshot.get("checkpoint")
                and existing.get("sourceHash") == snapshot.get("sourceHash")
                else "rebuilt"
            )
            self._snapshots[key] = _copy_snapshot(snapshot)
        return OwnerTruthMemoryProjectionResult(outcome=outcome, snapshot=snapshot)

    def read(self, *, context: OwnerTruthCommandContext) -> dict[str, Any]:
        _assert_owner_context(context)
        authority_epoch, inputs = self._projection_inputs(context=context)
        memory_revision = self._memory_revision(context=context)
        rights = self._rights_snapshot(context=context, authority_epoch=authority_epoch)
        if not rights.projection_allowed:
            return build_rebuilding_memory_projection(
                vault_id=context.vault_id,
                owner_subject_id=context.owner_subject_id,
                authority_epoch=authority_epoch,
                rights_snapshot=rights,
                rebuild_reason=_rights_rebuild_reason(rights),
            )
        expected = build_ready_memory_projection(
            vault_id=context.vault_id,
            owner_subject_id=context.owner_subject_id,
            authority_epoch=authority_epoch,
            inputs=inputs,
            rights_snapshot=rights,
            memory_revision=memory_revision,
        )
        with self._lock:
            snapshot = self._snapshots.get((context.vault_id, authority_epoch))
            if (
                snapshot is None
                or snapshot.get("state") != "ready"
                or snapshot.get("sourceHash") != expected["sourceHash"]
                or snapshot.get("checkpoint") != expected["checkpoint"]
            ):
                return build_rebuilding_memory_projection(
                    vault_id=context.vault_id,
                    owner_subject_id=context.owner_subject_id,
                    authority_epoch=authority_epoch,
                    rights_snapshot=rights,
                    rebuild_reason="rightsRevisionChanged"
                    if snapshot is not None
                    and (
                        snapshot.get("rightsRevision") != rights.revision
                        or snapshot.get("rightsEventHash") != rights.event_hash
                    )
                    else "projectionInputsChanged",
                )
            return _copy_snapshot(snapshot)

    def _projection_inputs(
        self,
        *,
        context: OwnerTruthCommandContext,
    ) -> tuple[int, tuple[OwnerTruthMemoryProjectionInput, ...]]:
        supplier = getattr(self._source_repository, "list_memory_projection_inputs", None)
        if not callable(supplier):
            raise OwnerTruthMemoryProjectionError(
                "in-memory source repository does not expose MemoryVersion projection inputs"
            )
        return supplier(context=context)

    def _memory_revision(self, *, context: OwnerTruthCommandContext) -> int:
        reader = getattr(self._source_repository, "memory_revision", None)
        if not callable(reader):
            # This compatibility double may serve a legacy source-only test
            # fixture.  The projection still carries an explicit value, while
            # the production repository below reads the authoritative row.
            return 0
        revision = reader(context=context)
        if not isinstance(revision, int) or isinstance(revision, bool) or revision < 0:
            raise OwnerTruthMemoryProjectionError("formal memory revision is invalid")
        return revision

    def _rights_snapshot(
        self,
        *,
        context: OwnerTruthCommandContext,
        authority_epoch: int,
    ) -> OwnerTruthProjectionRightsSnapshot:
        return self._rights_repository.read(
            context=context,
            authority_epoch=authority_epoch,
        )


class PostgresOwnerTruthMemoryProjectionRepository:
    """Postgres projection port bound to one active request/job Unit of Work."""

    def __init__(
        self,
        connection: Any,
        *,
        rights_repository: OwnerTruthProjectionRightsRepository | None = None,
    ) -> None:
        if connection is None:
            raise ValueError("an active database connection is required")
        self._connection = connection
        self._rights_repository = rights_repository or PostgresOwnerTruthProjectionRightsRepository(
            connection
        )

    def rebuild(
        self,
        *,
        context: OwnerTruthCommandContext,
    ) -> OwnerTruthMemoryProjectionResult:
        _assert_owner_context(context)
        with self._cursor() as cursor:
            vault = self._active_vault(cursor, context=context, lock=True)
            authority_epoch = int(vault["authority_epoch"])
            rights = self._rights_snapshot(context=context, authority_epoch=authority_epoch)
            if not rights.projection_allowed:
                return OwnerTruthMemoryProjectionResult(
                    outcome="blocked",
                    snapshot=build_rebuilding_memory_projection(
                        vault_id=context.vault_id,
                        owner_subject_id=context.owner_subject_id,
                        authority_epoch=authority_epoch,
                        rights_snapshot=rights,
                        rebuild_reason=_rights_rebuild_reason(rights),
                    ),
                )
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0)) AS locked",
                (f"owner-truth-memory-projection:{context.vault_id}:{authority_epoch}",),
            )
            # Fence the inputs before reading them. Otherwise a concurrent
            # confirmation could stamp a newer revision on an older row set.
            self._ensure_memory_revision(cursor, vault_id=context.vault_id)
            memory_revision = self._memory_revision(
                cursor,
                vault_id=context.vault_id,
                lock=True,
            )
            inputs = self._load_current_inputs(
                cursor,
                context=context,
                authority_epoch=authority_epoch,
            )
            self._assert_current_evidence_sources(
                cursor,
                context=context,
                authority_epoch=authority_epoch,
            )
            snapshot = build_ready_memory_projection(
                vault_id=context.vault_id,
                owner_subject_id=context.owner_subject_id,
                authority_epoch=authority_epoch,
                inputs=inputs,
                rights_snapshot=rights,
                memory_revision=memory_revision,
            )
            cursor.execute(
                """
                SELECT source_hash, projection_hash, rights_revision, rights_event_hash
                FROM owner_truth.memory_projection_checkpoints
                WHERE vault_id = %s AND authority_epoch = %s
                FOR UPDATE
                """,
                (context.vault_id, authority_epoch),
            )
            existing = cursor.fetchone()
            outcome = (
                "unchanged"
                if existing is not None
                and str(existing["source_hash"]) == snapshot["sourceHash"]
                and str(existing["projection_hash"]) == snapshot["checkpoint"]
                and int(existing["rights_revision"]) == rights.revision
                and str(existing["rights_event_hash"]) == rights.event_hash
                else "rebuilt"
            )
            # The complete snapshot is still validated and hashed above. Only
            # skip identical persisted rows under the same publication lock.
            keep = self._matching_entries(cursor, snapshot) if existing is not None else set()
            cursor.execute(
                """
                DELETE FROM owner_truth.memory_projection_entries
                WHERE vault_id = %s AND authority_epoch = %s
                  AND NOT (memory_id = ANY(%s::uuid[]))
                """,
                (context.vault_id, authority_epoch, list(keep)),
            )
            for entry in snapshot["entries"]:
                if entry["memoryId"] in keep:
                    continue
                cursor.execute(
                    """
                    INSERT INTO owner_truth.memory_projection_entries (
                        vault_id, authority_epoch, memory_id, memory_version_id,
                        version_number, source_id, source_version, memory_kind,
                        perspective_type, epistemic_status, sensitivity, visibility,
                        content_schema_version, content_hash, payload
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s
                    )
                    """,
                    self._adapt_params(
                        (
                            context.vault_id,
                            authority_epoch,
                            entry["memoryId"],
                            entry["memoryVersionId"],
                            entry["memoryVersion"],
                            entry["sourceId"],
                            entry["sourceVersion"],
                            entry["memoryKind"],
                            entry["perspectiveType"],
                            entry["epistemicStatus"],
                            entry["sensitivity"],
                            entry["visibility"],
                            entry["contentSchemaVersion"],
                            entry["contentHash"],
                            _payload_from_entry(entry),
                        )
                    ),
                )
            cursor.execute(
                """
                INSERT INTO owner_truth.memory_projection_checkpoints (
                    vault_id, authority_epoch, owner_subject_id, projection_source,
                    state, entry_count, source_hash, projection_hash, schema_version,
                    rights_revision, rights_event_hash, memory_revision,
                    updated_at
                ) VALUES (%s, %s, %s, %s, 'ready', %s, %s, %s, %s, %s, %s, %s, NOW())
                ON CONFLICT (vault_id, authority_epoch) DO UPDATE SET
                    owner_subject_id = EXCLUDED.owner_subject_id,
                    projection_source = EXCLUDED.projection_source,
                    state = EXCLUDED.state,
                    entry_count = EXCLUDED.entry_count,
                    source_hash = EXCLUDED.source_hash,
                    projection_hash = EXCLUDED.projection_hash,
                    schema_version = EXCLUDED.schema_version,
                    rights_revision = EXCLUDED.rights_revision,
                    rights_event_hash = EXCLUDED.rights_event_hash,
                    memory_revision = EXCLUDED.memory_revision,
                    updated_at = NOW()
                """,
                (
                    context.vault_id,
                    authority_epoch,
                    context.owner_subject_id,
                    OWNER_TRUTH_MEMORY_PROJECTION_SOURCE,
                    snapshot["entryCount"],
                    snapshot["sourceHash"],
                    snapshot["checkpoint"],
                    snapshot["schemaVersion"],
                    rights.revision,
                    rights.event_hash,
                    memory_revision,
                ),
            )
            person_model = snapshot.get("personMemoryModel")
            if not isinstance(person_model, Mapping):
                raise OwnerTruthMemoryProjectionError(
                    "ready projection returned no person-memory model"
                )
            cursor.execute(
                """
                UPDATE owner_truth.person_memory_projection_versions
                SET is_current = FALSE
                WHERE vault_id = %s
                  AND authority_epoch = %s
                  AND is_current = TRUE
                  AND projection_hash <> %s
                """,
                (context.vault_id, authority_epoch, snapshot["checkpoint"]),
            )
            cursor.execute(
                """
                INSERT INTO owner_truth.person_memory_projection_versions (
                    vault_id, authority_epoch, projection_hash, source_hash,
                    schema_version, model_version, memory_count, payload, is_current
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, TRUE)
                ON CONFLICT (vault_id, authority_epoch, projection_hash) DO UPDATE SET
                    source_hash = EXCLUDED.source_hash,
                    schema_version = EXCLUDED.schema_version,
                    model_version = EXCLUDED.model_version,
                    memory_count = EXCLUDED.memory_count,
                    payload = EXCLUDED.payload,
                    is_current = TRUE
                """,
                self._adapt_params(
                    (
                        context.vault_id,
                        authority_epoch,
                        snapshot["checkpoint"],
                        snapshot["sourceHash"],
                        str(person_model.get("schemaVersion") or ""),
                        str(person_model.get("modelVersion") or ""),
                        int(person_model.get("memoryCount") or 0),
                        person_model,
                    )
                ),
            )
        return OwnerTruthMemoryProjectionResult(outcome=outcome, snapshot=snapshot)

    def allows_derived_read(self, *, context: OwnerTruthCommandContext) -> bool:
        """Check authority for views built directly from current formal versions.

        Rights changes take the exclusive Vault lock. Keep its shared counterpart
        and the existing ready-version fence, but never pin publication of the
        independent checkpoint, entries or person model during profile derivation.
        """
        _assert_owner_context(context)
        with self._cursor() as cursor:
            vault = self._active_vault(cursor, context=context, lock=True)
            epoch = int(vault["authority_epoch"])
            rights = self._rights_snapshot(context=context, authority_epoch=epoch)
            if (
                not rights.projection_allowed
                or rights.vault_id != context.vault_id
                or rights.owner_subject_id != context.owner_subject_id
                or rights.authority_epoch != epoch
            ):
                return False
            cursor.execute(
                """
                SELECT r.revision
                FROM owner_truth.memory_revisions AS r
                WHERE r.vault_id = %s AND EXISTS (
                    SELECT 1 FROM owner_truth.memory_projection_checkpoints AS c
                    WHERE c.vault_id = r.vault_id AND c.authority_epoch = %s
                      AND c.state = 'ready'
                )
                FOR SHARE OF r
                """,
                (context.vault_id, epoch),
            )
            # Missing/rebuilding projection does not revoke current formal facts.
            cursor.fetchone()
            return True

    def read(
        self, *, context: OwnerTruthCommandContext, context_only: bool = False,
        selection_only: bool = False,
        selected_versions: frozenset[str] | None = None,
        citation_check_only: bool = False,
    ) -> dict[str, Any]:
        if selected_versions is not None and not (context_only and selection_only):
            raise ValueError("partial bodies require a context metadata read")
        if citation_check_only and (
            not (context_only and selection_only) or selected_versions is not None
        ):
            raise ValueError("citation check forbids entry bodies and requires selection_only")
        _assert_owner_context(context)
        with self._cursor() as cursor:
            vault = self._active_vault(cursor, context=context, lock=True)
            authority_epoch = int(vault["authority_epoch"])
            rights = self._rights_snapshot(context=context, authority_epoch=authority_epoch)
            if not rights.projection_allowed:
                return build_rebuilding_memory_projection(
                    vault_id=context.vault_id,
                    owner_subject_id=context.owner_subject_id,
                    authority_epoch=authority_epoch,
                    rights_snapshot=rights,
                    rebuild_reason=_rights_rebuild_reason(rights),
                )
            cursor.execute(
                """
                SELECT owner_subject_id, projection_source, state, entry_count,
                    source_hash, projection_hash, schema_version, rights_revision,
                    rights_event_hash, memory_revision
                FROM owner_truth.memory_projection_checkpoints
                WHERE vault_id = %s AND authority_epoch = %s
                  AND state = 'ready'
                FOR SHARE
                """,
                (context.vault_id, authority_epoch),
            )
            checkpoint = cursor.fetchone()
            if (
                checkpoint is None
                or str(checkpoint["owner_subject_id"]) != context.owner_subject_id
                or str(checkpoint["projection_source"]) != OWNER_TRUTH_MEMORY_PROJECTION_SOURCE
                or str(checkpoint["state"]) != "ready"
            ):
                return build_rebuilding_memory_projection(
                    vault_id=context.vault_id,
                    owner_subject_id=context.owner_subject_id,
                    authority_epoch=authority_epoch,
                    rights_snapshot=rights,
                    rebuild_reason="projectionUnavailable",
                )
            memory_revision = self._memory_revision(
                cursor,
                vault_id=context.vault_id,
                lock=True,
            )
            if (
                int(checkpoint["memory_revision"]) != memory_revision
                or str(checkpoint["schema_version"])
                != OWNER_TRUTH_MEMORY_PROJECTION_SCHEMA_VERSION
                or int(checkpoint["rights_revision"]) != rights.revision
                or str(checkpoint["rights_event_hash"]) != rights.event_hash
            ):
                return build_rebuilding_memory_projection(
                    vault_id=context.vault_id,
                    owner_subject_id=context.owner_subject_id,
                    authority_epoch=authority_epoch,
                    rights_snapshot=rights,
                    rebuild_reason="rightsRevisionChanged"
                    if (
                        int(checkpoint["rights_revision"]) != rights.revision
                        or str(checkpoint["rights_event_hash"]) != rights.event_hash
                    )
                    else "projectionInputsChanged",
                )
            stored_entries = self._load_stored_entries(
                cursor,
                selection_only=selection_only,
                vault_id=context.vault_id,
                authority_epoch=authority_epoch,
            )
            if int(checkpoint["entry_count"]) != len(stored_entries):
                return build_rebuilding_memory_projection(
                    vault_id=context.vault_id,
                    owner_subject_id=context.owner_subject_id,
                    authority_epoch=authority_epoch,
                    rights_snapshot=rights,
                    rebuild_reason="projectionInputsChanged",
                )
            # Context needs the full semantic groups and the model consistency
            # fields, but never the duplicate biography or formal-memory bodies.
            # Keep both reads, all entries, revision/rights fences and row locks.
            # Expand the large JSONB object once per read. Keep JSONB types
            # (including nulls) and lock the original version row as before.
            if citation_check_only:
                # Post-answer citation check needs only modelVersion and
                # memoryCount; never transfer semanticConsolidation to Python.
                model_query = """
                SELECT projection_hash, source_hash, model_version, memory_count,
                    (SELECT jsonb_build_object(
                         'modelVersion', fields."modelVersion",
                         'memoryCount', fields."memoryCount"
                     )
                     FROM jsonb_to_record(payload) AS fields(
                         "modelVersion" jsonb, "memoryCount" jsonb
                     )) AS payload
                """
            elif context_only:
                model_query = """
                SELECT projection_hash, source_hash, model_version, memory_count,
                    (SELECT jsonb_build_object(
                         'modelVersion', fields."modelVersion",
                         'memoryCount', fields."memoryCount",
                         'semanticConsolidation', fields."semanticConsolidation"
                     )
                     FROM jsonb_to_record(payload) AS fields(
                         "modelVersion" jsonb, "memoryCount" jsonb, "semanticConsolidation" jsonb
                     )) AS payload
                """
            else:
                model_query = """
                SELECT projection_hash, source_hash, model_version, memory_count, payload
                """
            cursor.execute(
                model_query + """
                FROM owner_truth.person_memory_projection_versions
                WHERE vault_id = %s
                  AND authority_epoch = %s
                  AND is_current = TRUE
                  AND payload->>'algorithmVersion' = %s
                FOR SHARE
                """,
                (context.vault_id, authority_epoch, PERSON_MEMORY_MODEL_ALGORITHM_VERSION),
            )
            persisted_person_model = cursor.fetchone()
            persisted_person_model_payload = (
                self._json_object(
                    persisted_person_model["payload"],
                    field="person-memory projection payload",
                )
                if persisted_person_model is not None
                else None
            )
            if (
                persisted_person_model is None
                or persisted_person_model_payload is None
                or str(persisted_person_model["projection_hash"])
                != str(checkpoint["projection_hash"])
                or str(persisted_person_model["source_hash"])
                != str(checkpoint["source_hash"])
                or str(persisted_person_model["model_version"])
                != str(persisted_person_model_payload.get("modelVersion") or "")
                or int(persisted_person_model["memory_count"])
                != int(persisted_person_model_payload.get("memoryCount") or 0)
            ):
                return build_rebuilding_memory_projection(
                    vault_id=context.vault_id,
                    owner_subject_id=context.owner_subject_id,
                    authority_epoch=authority_epoch,
                    rights_snapshot=rights,
                    rebuild_reason="personMemoryProjectionUnavailable",
                )
            try:
                projection = restore_persisted_ready_memory_projection(
                    vault_id=context.vault_id,
                    owner_subject_id=context.owner_subject_id,
                    authority_epoch=authority_epoch,
                    entries=stored_entries,
                    selection_only=selection_only,
                    person_memory_model=persisted_person_model_payload,
                    rights_snapshot=rights,
                    memory_revision=memory_revision,
                    source_hash=str(checkpoint["source_hash"]),
                    checkpoint=str(checkpoint["projection_hash"]),
                )
                if selected_versions is not None:
                    self._hydrate_context_entries(cursor, projection, selected_versions)
                return projection
            except OwnerTruthMemoryProjectionError:
                return build_rebuilding_memory_projection(
                    vault_id=context.vault_id,
                    owner_subject_id=context.owner_subject_id,
                    authority_epoch=authority_epoch,
                    rights_snapshot=rights,
                    rebuild_reason="projectionInputsChanged",
                )

    def _rights_snapshot(
        self,
        *,
        context: OwnerTruthCommandContext,
        authority_epoch: int,
    ) -> OwnerTruthProjectionRightsSnapshot:
        return self._rights_repository.read(
            context=context,
            authority_epoch=authority_epoch,
        )

    @staticmethod
    def _ensure_memory_revision(cursor: Any, *, vault_id: str) -> None:
        cursor.execute(
            """
            INSERT INTO owner_truth.memory_revisions (vault_id, revision)
            VALUES (%s, 0)
            ON CONFLICT (vault_id) DO NOTHING
            """,
            (vault_id,),
        )

    @staticmethod
    def _memory_revision(cursor: Any, *, vault_id: str, lock: bool = False) -> int:
        """Read the same authoritative revision used by Candidate activation.

        The revision participates in the projection source hash.  This makes
        a changed formal-memory chain invalidate old Live/search snapshots
        even if its current rows happen to serialize identically.
        """

        cursor.execute(
            """
            SELECT revision
            FROM owner_truth.memory_revisions
            WHERE vault_id = %s
            """ + (" FOR SHARE" if lock else ""),
            (vault_id,),
        )
        row = cursor.fetchone()
        return 0 if row is None else int(row["revision"])

    def _active_vault(
        self,
        cursor: Any,
        *,
        context: OwnerTruthCommandContext,
        lock: bool,
    ) -> Mapping[str, Any]:
        cursor.execute(
            """
            SELECT owner_subject_id, authority_epoch, status
            FROM owner_truth.vaults
            WHERE vault_id = %s
            """ + ("FOR SHARE" if lock else ""),
            (context.vault_id,),
        )
        vault = cursor.fetchone()
        if (
            vault is None
            or str(vault["owner_subject_id"]) != context.owner_subject_id
            or str(vault["status"]) != "active"
        ):
            raise OwnerTruthMemoryProjectionAccessDenied("Vault is not active for this Owner")
        return vault

    def _load_current_inputs(
        self,
        cursor: Any,
        *,
        context: OwnerTruthCommandContext,
        authority_epoch: int,
    ) -> tuple[OwnerTruthMemoryProjectionInput, ...]:
        cursor.execute(
            """
            SELECT
                memory.id AS memory_id,
                version.id AS memory_version_id,
                version.version_number,
                version.source_id,
                version.source_version,
                memory.memory_kind,
                memory.perspective_type,
                memory.epistemic_status,
                memory.sensitivity,
                version.schema_version AS memory_version_schema_version,
                version.content_hash,
                version.payload
            FROM owner_truth.memories AS memory
            JOIN owner_truth.memory_versions AS version
              ON version.vault_id = memory.vault_id
             AND version.memory_id = memory.id
             AND version.is_current = TRUE
            -- Resolve the unique source for this version before filtering it.
            -- With stale statistics a vault-wide join can otherwise pair every
            -- active memory with every active source before checking the id.
            JOIN LATERAL (
                SELECT s.owner_subject_id, s.state, s.authority_epoch, s.source_version
                FROM owner_truth.sources AS s
                WHERE s.vault_id = version.vault_id AND s.id = version.source_id
                LIMIT 1
            ) AS source ON TRUE
            WHERE memory.vault_id = %s
              AND memory.owner_subject_id = %s
              AND memory.status = 'active'
              AND memory.authority_epoch = %s
              AND source.owner_subject_id = %s
              AND source.state = 'active'
              AND source.authority_epoch = %s
              AND source.source_version = version.source_version
            ORDER BY memory.id ASC, version.version_number ASC, version.id ASC
            """,
            (
                context.vault_id,
                context.owner_subject_id,
                authority_epoch,
                context.owner_subject_id,
                authority_epoch,
            ),
        )
        return tuple(
            self._projection_input_from_memory_row(
                row,
                vault_id=context.vault_id,
                owner_subject_id=context.owner_subject_id,
                authority_epoch=authority_epoch,
            )
            for row in cursor.fetchall()
        )

    def _assert_current_evidence_sources(
        self,
        cursor: Any,
        *,
        context: OwnerTruthCommandContext,
        authority_epoch: int,
    ) -> None:
        cursor.execute(
            """
            SELECT 1
            FROM owner_truth.memories AS memory
            JOIN owner_truth.memory_versions AS version
              ON version.vault_id = memory.vault_id
             AND version.memory_id = memory.id
             AND version.is_current = TRUE
            CROSS JOIN LATERAL jsonb_array_elements(
                CASE
                    WHEN jsonb_typeof(version.payload -> 'evidenceRefs') = 'array'
                    THEN version.payload -> 'evidenceRefs'
                    ELSE '[]'::JSONB
                END
            ) AS evidence(reference)
            LEFT JOIN owner_truth.sources AS source
              ON source.vault_id = version.vault_id
             AND source.id::TEXT = evidence.reference ->> 'sourceId'
            WHERE memory.vault_id = %s
              AND memory.owner_subject_id = %s
              AND memory.status = 'active'
              AND memory.authority_epoch = %s
              AND (
                    source.id IS NULL
                    OR source.owner_subject_id <> %s
                    OR source.authority_epoch <> %s
                    OR source.state <> 'active'
                    OR COALESCE(evidence.reference ->> 'sourceVersion', '') !~ '^[0-9]+$'
                    OR source.source_version IS DISTINCT FROM CASE
                        WHEN COALESCE(evidence.reference ->> 'sourceVersion', '') ~ '^[0-9]+$'
                        THEN (evidence.reference ->> 'sourceVersion')::BIGINT
                        ELSE NULL
                    END
              )
            LIMIT 1
            """,
            (
                context.vault_id,
                context.owner_subject_id,
                authority_epoch,
                context.owner_subject_id,
                authority_epoch,
            ),
        )
        if cursor.fetchone() is not None:
            raise OwnerTruthMemoryProjectionEvidenceUnavailable(
                "a formal evidence source is unavailable or no longer current"
            )

    def _matching_entries(self, cursor: Any, snapshot: Mapping[str, Any]) -> set[str]:
        # Compare the full row, including evidence and visibility. The content
        # hash alone cannot detect a changed source or a damaged derived row.
        expected = {
            entry["memoryId"]: {
                "memory_version_id": entry["memoryVersionId"],
                "version_number": entry["memoryVersion"],
                "source_id": entry["sourceId"],
                "source_version": entry["sourceVersion"],
                "memory_kind": entry["memoryKind"],
                "perspective_type": entry["perspectiveType"],
                "epistemic_status": entry["epistemicStatus"],
                "sensitivity": entry["sensitivity"],
                "visibility": entry["visibility"],
                "content_schema_version": entry["contentSchemaVersion"],
                "content_hash": entry["contentHash"],
                "payload": _payload_from_entry(entry),
            }
            for entry in snapshot["entries"]
        }
        cursor.execute(
            """
            SELECT prior.memory_id
            FROM owner_truth.memory_projection_entries AS prior
            JOIN jsonb_each(%s::jsonb) AS desired ON desired.key::uuid = prior.memory_id
            WHERE prior.vault_id = %s AND prior.authority_epoch = %s
              AND (to_jsonb(prior) - ARRAY['vault_id','authority_epoch','memory_id','created_at'])::text
                  = desired.value::text
            """,
            self._adapt_params((expected, snapshot["vaultId"], snapshot["authorityEpoch"])),
        )
        return {str(row["memory_id"]) for row in cursor.fetchall()}

    def _hydrate_context_entries(
        self, cursor: Any, projection: dict[str, Any], selected: frozenset[str],
    ) -> None:
        """Read only needed bodies under the same vault/checkpoint/model locks.

        Expand against the second read's groups, never a caller-provided list
        of supporting records. All entries have already passed metadata, shape
        and uniqueness checks. Recheck each coordinate again before attaching.
        """
        required = set(selected)
        consolidation = projection["personMemoryModel"].get("semanticConsolidation")
        if isinstance(consolidation, Mapping):
            groups = consolidation.get("groups")
            if not isinstance(groups, list):
                raise OwnerTruthMemoryProjectionError("invalid semantic groups")
            for group in groups:
                ids = group.get("supportingMemoryVersionIds") if isinstance(group, Mapping) else None
                if not isinstance(ids, list) or not ids or not all(isinstance(v, str) and v.strip() for v in ids):
                    raise OwnerTruthMemoryProjectionError("invalid semantic support")
                members = {v.strip() for v in ids}
                if not members.isdisjoint(selected):
                    required.update(members)
        if not required:
            return
        pending = {e["memoryVersionId"]: e for e in projection["entries"] if e["memoryVersionId"] in required}
        if pending.keys() != required:
            raise OwnerTruthMemoryProjectionError("missing current context version")
        cursor.execute(
            """
            SELECT memory_id, memory_version_id, version_number, source_id,
                source_version, memory_kind, perspective_type, epistemic_status,
                sensitivity, content_schema_version, content_hash, payload
            FROM owner_truth.memory_projection_entries
            WHERE vault_id = %s AND authority_epoch = %s AND memory_version_id = ANY(%s::uuid[])
            """,
            (projection["vaultId"], projection["authorityEpoch"], sorted(required)),
        )
        for row in cursor.fetchall():
            body = self._json_object(row.get("payload"), field="projection entry payload")
            if not isinstance(body.get("content"), Mapping) or not isinstance(body.get("evidenceRefs"), list):
                raise OwnerTruthMemoryProjectionError("invalid context body")
            header = self._projection_entry_from_row(row)
            content, refs = header.pop("content"), header.pop("evidenceRefs")
            entry = pending.pop(header["memoryVersionId"], None)
            if entry is None or entry != header:
                raise OwnerTruthMemoryProjectionError("changed or repeated context version")
            entry.update(content=content, evidenceRefs=refs)
        if pending:
            raise OwnerTruthMemoryProjectionError("incomplete context read")

    def _load_stored_entries(
        self,
        cursor: Any,
        *,
        vault_id: str,
        authority_epoch: int,
        selection_only: bool = False,
    ) -> tuple[dict[str, Any], ...]:
        # The shadow ranks citations only. Check the JSON structure on every
        # row in PostgreSQL, including unselected rows. Never filter a bad row.
        # The domain consumes canonical strings. Let PostgreSQL render UUIDs
        # once, without decoding and reformatting three UUID objects per row.
        # Sort by the original UUID columns, independent of text collation.
        payload_column = (
            "(jsonb_typeof(payload->'content') = 'object' AND "
            "jsonb_typeof(payload->'evidenceRefs') = 'array') AS payload_shape_valid"
            if selection_only else "payload"
        )
        cursor.execute(
            f"""
            SELECT memory_id::text AS memory_id, memory_version_id::text AS memory_version_id,
                version_number, source_id::text AS source_id,
                source_version, memory_kind, perspective_type, epistemic_status,
                sensitivity, content_schema_version, content_hash, {payload_column}
            FROM owner_truth.memory_projection_entries AS entry
            WHERE vault_id = %s AND authority_epoch = %s
            ORDER BY entry.memory_id ASC, version_number ASC, entry.memory_version_id ASC
            """,
            (vault_id, authority_epoch),
        )
        return tuple(
            self._projection_entry_from_row(row, selection_only=selection_only)
            for row in cursor.fetchall()
        )

    @staticmethod
    def _projection_input_from_memory_row(
        row: Mapping[str, Any],
        *,
        vault_id: str,
        owner_subject_id: str,
        authority_epoch: int,
    ) -> OwnerTruthMemoryProjectionInput:
        payload = PostgresOwnerTruthMemoryProjectionRepository._json_object(
            row.get("payload"),
            field="MemoryVersion payload",
        )
        # Reused rows do not run the INSERT trigger, so check both schema
        # declarations even when the immutable version id is unchanged.
        if row["memory_version_schema_version"] != payload.get("contentSchemaVersion"):
            raise OwnerTruthMemoryProjectionError("inconsistent memory version schema")
        return OwnerTruthMemoryProjectionInput(
            memory_id=str(row["memory_id"]),
            memory_version_id=str(row["memory_version_id"]),
            vault_id=vault_id,
            owner_subject_id=owner_subject_id,
            authority_epoch=authority_epoch,
            version_number=int(row["version_number"]),
            source_id=str(row["source_id"]),
            source_version=int(row["source_version"]),
            memory_kind=str(row["memory_kind"]),
            perspective_type=str(row["perspective_type"]),
            epistemic_status=str(row["epistemic_status"]),
            sensitivity=str(row["sensitivity"]),
            content_schema_version=str(payload.get("contentSchemaVersion") or ""),
            content_hash=str(row["content_hash"]),
            content=payload.get("content"),
            evidence_refs=tuple(payload.get("evidenceRefs") or ()),
        )

    @staticmethod
    def _projection_entry_from_row(
        row: Mapping[str, Any], *, selection_only: bool = False,
    ) -> dict[str, Any]:
        if selection_only:
            body = {"payload_shape_valid": row["payload_shape_valid"]}
        else:
            payload = PostgresOwnerTruthMemoryProjectionRepository._json_object(
                row.get("payload"),
                field="projection entry payload",
            )
            body = {
                "content": payload.get("content"),
                "evidenceRefs": list(payload.get("evidenceRefs") or ()),
            }
        memory_id = str(row["memory_id"])
        memory_version_id = str(row["memory_version_id"])
        source_id = str(row["source_id"])
        source_version = int(row["source_version"])
        content_hash = str(row["content_hash"])
        return {
            "memoryId": memory_id,
            "memoryVersionId": memory_version_id,
            "memoryVersion": int(row["version_number"]),
            "sourceId": source_id,
            "sourceVersion": source_version,
            "memoryKind": str(row["memory_kind"]),
            "perspectiveType": str(row["perspective_type"]),
            "epistemicStatus": str(row["epistemic_status"]),
            "sensitivity": str(row["sensitivity"]),
            "visibility": "owner",
            "contentSchemaVersion": str(row["content_schema_version"]),
            "contentHash": content_hash,
            **body,
            "citation": {
                "memoryId": memory_id,
                "memoryVersionId": memory_version_id,
                "sourceId": source_id,
                "sourceVersion": source_version,
                "contentHash": content_hash,
            },
        }

    @staticmethod
    def _json_object(value: Any, *, field: str) -> dict[str, Any]:
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except json.JSONDecodeError as exc:
                raise OwnerTruthMemoryProjectionError(f"{field} is not valid JSON") from exc
        if not isinstance(value, Mapping):
            raise OwnerTruthMemoryProjectionError(f"{field} must be an object")
        return dict(value)

    @staticmethod
    def _adapt_params(values: tuple[Any, ...]) -> tuple[Any, ...]:
        try:
            from psycopg.types.json import Jsonb
        except ImportError:  # pragma: no cover - production dependency
            return tuple(
                json.dumps(value, ensure_ascii=False, sort_keys=True)
                if isinstance(value, Mapping)
                else value
                for value in values
            )
        return tuple(Jsonb(dict(value)) if isinstance(value, Mapping) else value for value in values)

    def _cursor(self):
        try:
            from psycopg.rows import dict_row
        except ImportError:  # pragma: no cover - production dependency
            dict_row = None
        return self._connection.cursor(row_factory=dict_row)


class OwnerTruthMemoryProjectionService:
    def __init__(self, store: OwnerTruthMemoryProjectionStore) -> None:
        self._store = store

    def rebuild(
        self,
        *,
        context: OwnerTruthCommandContext,
    ) -> OwnerTruthMemoryProjectionResult:
        _assert_owner_context(context)
        with self._request_unit_of_work(
            correlation_id=f"owner-truth-memory-projection-rebuild-{context.vault_id}",
            command_id=f"ownerTruthMemoryProjectionRebuild:{context.vault_id}",
        ):
            try:
                return self._store.owner_truth_memory_projection_repository().rebuild(context=context)
            except OwnerTruthCandidateReviewAccessDenied as error:
                raise OwnerTruthMemoryProjectionAccessDenied(str(error)) from error

    def allows_derived_read(self, *, context: OwnerTruthCommandContext) -> bool:
        """Only for callers deriving from formal facts, never for serving an index."""
        _assert_owner_context(context)
        with self._request_unit_of_work(
            correlation_id=f"owner-truth-derived-access-{context.vault_id}",
            command_id=f"ownerTruthDerivedAccess:{context.vault_id}",
        ):
            try:
                repository = self._store.owner_truth_memory_projection_repository()
                if isinstance(repository, PostgresOwnerTruthMemoryProjectionRepository):
                    return repository.allows_derived_read(context=context)
                return repository.read(context=context).get("rightsState") == "active"
            except OwnerTruthCandidateReviewAccessDenied as error:
                raise OwnerTruthMemoryProjectionAccessDenied(str(error)) from error

    def read(self, *, context: OwnerTruthCommandContext) -> dict[str, Any]:
        return self._read(context=context, context_only=False)

    def read_for_context(self, *, context: OwnerTruthCommandContext) -> dict[str, Any]:
        """Private materialization input. Not a complete person-memory model."""
        return self._read(context=context, context_only=True)

    def read_for_materialization(
        self, *, context: OwnerTruthCommandContext, selected_versions: set[str],
    ) -> dict[str, Any]:
        """Private second read. Only selected versions and their support have bodies."""
        return self._read(context=context, context_only=True, selection_only=True,
                          selected_versions=frozenset(selected_versions))

    def read_for_selection(self, *, context: OwnerTruthCommandContext) -> dict[str, Any]:
        """Citation filter only. Never use to render an answer."""
        return self._read(context=context, context_only=True, selection_only=True)

    def read_for_citation_check(self, *, context: OwnerTruthCommandContext) -> dict[str, Any]:
        """Private post-answer fence check only. Never use to render, sort, or select."""
        return self._read(
            context=context,
            context_only=True,
            selection_only=True,
            citation_check_only=True,
        )

    def _read(
        self, *, context: OwnerTruthCommandContext, context_only: bool, selection_only: bool = False,
        selected_versions: frozenset[str] | None = None,
        citation_check_only: bool = False,
    ) -> dict[str, Any]:
        if citation_check_only and (
            not (context_only and selection_only) or selected_versions is not None
        ):
            raise ValueError("citation check forbids entry bodies and requires selection_only")
        _assert_owner_context(context)
        with self._request_unit_of_work(
            correlation_id=f"owner-truth-memory-projection-read-{context.vault_id}",
            command_id=f"ownerTruthMemoryProjectionRead:{context.vault_id}",
        ):
            try:
                repository = self._store.owner_truth_memory_projection_repository()
                if context_only and isinstance(repository, PostgresOwnerTruthMemoryProjectionRepository):
                    if citation_check_only:
                        return repository.read(
                            context=context,
                            context_only=True,
                            selection_only=selection_only,
                            selected_versions=selected_versions,
                            citation_check_only=True,
                        )
                    return repository.read(context=context, context_only=True, selection_only=selection_only,
                                           selected_versions=selected_versions)
                return repository.read(context=context)
            except OwnerTruthCandidateReviewAccessDenied as error:
                raise OwnerTruthMemoryProjectionAccessDenied(str(error)) from error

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


__all__ = [
    "InMemoryOwnerTruthMemoryProjectionRepository",
    "OwnerTruthMemoryProjectionService",
    "PostgresOwnerTruthMemoryProjectionRepository",
]
