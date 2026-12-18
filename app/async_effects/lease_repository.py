"""Default-disabled worker lease coordination for async effects.

This module owns only job lease and attempt evidence. It does not execute a
provider, create a business completion, or expose a public API. Callers must
hold a request/job Unit of Work for every Postgres mutation.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import re
from threading import RLock
from typing import Any, Callable, Iterable, Mapping, Optional
from uuid import UUID, uuid5

from app.async_effects.contracts import AsyncEffectIntent, AsyncEffectJobState, AsyncEffectTarget


_WORKER_IDENTIFIER_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9_.:-]{0,127}$")
_ATTEMPT_NAMESPACE = UUID("d3ba9c73-3485-4909-aefd-152728be5e10")
_TERMINAL_JOB_STATES = {
    AsyncEffectJobState.SUCCEEDED.value,
    AsyncEffectJobState.FAILED.value,
    AsyncEffectJobState.UNKNOWN.value,
    AsyncEffectJobState.CANCELLED.value,
    AsyncEffectJobState.BLOCKED.value,
}
_LIVE_CONTRACT_RETRY_CODES = {
    "candidateExtraction.live.organizationDecode.httpEnvelopeInvalid": (
        "organizationDecode",
        "httpEnvelopeInvalid",
    ),
    "candidateExtraction.live.organizationDecode.emptyContent": (
        "organizationDecode",
        "emptyContent",
    ),
    "candidateExtraction.live.organizationDecode.contentTypeInvalid": (
        "organizationDecode",
        "contentTypeInvalid",
    ),
    "candidateExtraction.live.organizationDecode.outputTruncated": (
        "organizationDecode",
        "outputTruncated",
    ),
    "candidateExtraction.live.organizationDecode.finishReasonInvalid": (
        "organizationDecode",
        "finishReasonInvalid",
    ),
    "candidateExtraction.live.organizationDecode.finishReasonTypeInvalid": (
        "organizationDecode",
        "finishReasonTypeInvalid",
    ),
    "candidateExtraction.live.organizationDecode.invalidJson": (
        "organizationDecode",
        "invalidJson",
    ),
    "candidateExtraction.live.organizationValidate.schemaInvalid": (
        "organizationValidate",
        "schemaInvalid",
    ),
    "candidateExtraction.live.supportDecode.httpEnvelopeInvalid": (
        "supportDecode",
        "httpEnvelopeInvalid",
    ),
    "candidateExtraction.live.supportDecode.emptyContent": (
        "supportDecode",
        "emptyContent",
    ),
    "candidateExtraction.live.supportDecode.contentTypeInvalid": (
        "supportDecode",
        "contentTypeInvalid",
    ),
    "candidateExtraction.live.supportDecode.outputTruncated": (
        "supportDecode",
        "outputTruncated",
    ),
    "candidateExtraction.live.supportDecode.finishReasonInvalid": (
        "supportDecode",
        "finishReasonInvalid",
    ),
    "candidateExtraction.live.supportDecode.finishReasonTypeInvalid": (
        "supportDecode",
        "finishReasonTypeInvalid",
    ),
    "candidateExtraction.live.supportDecode.invalidJson": (
        "supportDecode",
        "invalidJson",
    ),
    "candidateExtraction.live.supportValidate.schemaInvalid": (
        "supportValidate",
        "schemaInvalid",
    ),
    "candidateExtraction.live.supportValidate.coverageIncomplete": (
        "supportValidate",
        "coverageIncomplete",
    ),
    "candidateExtraction.live.supportValidate.evidenceInvalid": (
        "supportValidate",
        "evidenceInvalid",
    ),
    "candidateExtraction.live.supportValidate.evidenceOutOfRange": (
        "supportValidate",
        "evidenceOutOfRange",
    ),
    "candidateExtraction.live.supportValidate.semanticUncertain": (
        "supportValidate",
        "semanticUncertain",
    ),
    "candidateExtraction.live.supportValidate.factOmitted": (
        "supportValidate",
        "factOmitted",
    ),
    "candidateExtraction.live.supportValidate.factWithoutFinalDraft": (
        "supportValidate",
        "factWithoutFinalDraft",
    ),
}
_LIVE_CONTRACT_RETRY_TRANSIENT_CODES = frozenset(
    {
        f"candidateExtraction.live.{stage}.{reason}"
        for stage in ("organizationRequest", "supportRequest")
        for reason in ("timeout", "transport", "rateLimited", "httpTransient")
    }
)


class AsyncEffectLeaseError(RuntimeError):
    """The worker lease operation is invalid or no longer authoritative."""


class AsyncEffectLeaseLost(AsyncEffectLeaseError):
    """A worker attempted to mutate a lease it no longer owns."""


class AsyncEffectLeaseCancelled(AsyncEffectLeaseError):
    """A valid worker lease was cancelled before the next heartbeat."""


def _normalize_worker_id(worker_id: object) -> str:
    normalized = str(worker_id or "").strip()
    if not _WORKER_IDENTIFIER_PATTERN.fullmatch(normalized):
        raise AsyncEffectLeaseError("worker_id must be an opaque identifier")
    return normalized


def _normalize_lease_seconds(lease_seconds: object) -> int:
    if isinstance(lease_seconds, bool):
        raise AsyncEffectLeaseError("lease_seconds must be a positive integer")
    try:
        normalized = int(lease_seconds)
    except (TypeError, ValueError) as exc:
        raise AsyncEffectLeaseError("lease_seconds must be a positive integer") from exc
    if normalized < 1 or normalized > 3600:
        raise AsyncEffectLeaseError("lease_seconds must be between 1 and 3600")
    return normalized


def _normalize_retry_seconds(retry_seconds: object) -> int:
    if isinstance(retry_seconds, bool):
        raise AsyncEffectLeaseError("retry_seconds must be a non-negative integer")
    try:
        normalized = int(retry_seconds)
    except (TypeError, ValueError) as exc:
        raise AsyncEffectLeaseError("retry_seconds must be a non-negative integer") from exc
    if normalized < 0 or normalized > 86400:
        raise AsyncEffectLeaseError("retry_seconds must be between 0 and 86400")
    return normalized


def _normalize_error_code(error_code: object) -> str:
    normalized = str(error_code or "").strip()
    if not _WORKER_IDENTIFIER_PATTERN.fullmatch(normalized):
        raise AsyncEffectLeaseError("error_code must be an opaque identifier")
    return normalized


def _normalize_preview_limit(limit: object) -> int:
    if isinstance(limit, bool):
        raise AsyncEffectLeaseError("preview limit must be a positive integer")
    try:
        normalized = int(limit)
    except (TypeError, ValueError) as exc:
        raise AsyncEffectLeaseError("preview limit must be a positive integer") from exc
    if normalized < 1:
        raise AsyncEffectLeaseError("preview limit must be a positive integer")
    return min(normalized, 100)


def _normalize_job_types(job_types: Iterable[str]) -> tuple[str, ...]:
    normalized = tuple(sorted({str(item or "").strip() for item in job_types if str(item or "").strip()}))
    if not normalized:
        raise AsyncEffectLeaseError("at least one supported job type is required")
    if any(not _WORKER_IDENTIFIER_PATTERN.fullmatch(item) for item in normalized):
        raise AsyncEffectLeaseError("job types must be opaque identifiers")
    return normalized


def _utc_iso(value: object) -> str:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat()
    return str(value or "")


def _attempt_id(job_id: str, attempt: int) -> str:
    return str(uuid5(_ATTEMPT_NAMESPACE, f"async-effect-attempt:{job_id}:{attempt}"))


@dataclass(frozen=True)
class AsyncEffectJobLease:
    job_id: str
    operation_id: str
    attempt_id: str
    worker_id: str
    job_type: str
    attempt: int
    lease_until: str
    heartbeat_at: str


@dataclass(frozen=True)
class AsyncEffectContractRetryContext:
    attempt: int
    stage: str
    reason: str


def _contract_retry_context_from_history(
    rows: Iterable[Mapping[str, Any]],
    *,
    current_attempt: int,
) -> Optional[AsyncEffectContractRetryContext]:
    by_attempt = {int(row["attempt"]): row for row in rows}
    if current_attempt <= 1:
        return None
    for attempt in range(1, current_attempt):
        row = by_attempt.get(attempt)
        if row is None or str(row.get("state") or "") != "retryableFailed":
            return None
        if attempt > 1:
            later_error_code = str(row.get("errorCode") or row.get("error_code") or "")
            if later_error_code not in _LIVE_CONTRACT_RETRY_TRANSIENT_CODES:
                return None
    first = by_attempt[1]
    error_code = str(first.get("errorCode") or first.get("error_code") or "")
    summary = _LIVE_CONTRACT_RETRY_CODES.get(error_code)
    if summary is None:
        return None
    return AsyncEffectContractRetryContext(
        attempt=1,
        stage=summary[0],
        reason=summary[1],
    )


@dataclass(frozen=True)
class AsyncEffectJobPreview:
    job_id: str
    operation_id: str
    job_type: str
    state: str
    attempt: int
    available_at: str


@dataclass(frozen=True)
class AsyncEffectExpiredLeasePreview:
    """Ephemeral expired-lease coordinates for value-free worker-loss evidence.

    This preview deliberately omits job, operation, vault, payload, and
    resource identifiers. ``lease_owner`` is retained only in process long
    enough for the evidence builder to derive an irreversible hash; it is
    excluded from ``repr`` and must never be persisted or summarized.
    """

    job_type: str
    attempt: int
    lease_until: str
    lease_owner: str = field(repr=False)

    def __post_init__(self) -> None:
        normalized_job_type = str(self.job_type or "").strip()
        if not _WORKER_IDENTIFIER_PATTERN.fullmatch(normalized_job_type):
            raise AsyncEffectLeaseError("expired lease job_type must be an opaque identifier")
        if isinstance(self.attempt, bool) or not isinstance(self.attempt, int) or self.attempt < 1:
            raise AsyncEffectLeaseError("expired lease attempt must be a positive integer")
        normalized_lease_until = str(self.lease_until or "").strip()
        if not normalized_lease_until:
            raise AsyncEffectLeaseError("expired lease lease_until is required")
        object.__setattr__(self, "job_type", normalized_job_type)
        object.__setattr__(self, "lease_until", normalized_lease_until)
        object.__setattr__(self, "lease_owner", _normalize_worker_id(self.lease_owner))


@dataclass(frozen=True)
class AsyncEffectJobCompletion:
    """Value-free terminal evidence for one currently held worker lease."""

    job_id: str
    operation_id: str
    attempt: int
    job_state: str
    operation_state: str
    outbox_state: str


@dataclass(frozen=True)
class AsyncEffectCancelResult:
    job_id: str
    state: str
    outcome: str
    cancel_requested_at: str


def _terminal_completion_fields(
    *,
    outcome: object,
    error_code: object,
    terminal_reason_code: object = None,
) -> tuple[str, str, str, str | None, str | None]:
    normalized_outcome = str(outcome or "").strip()
    normalized_error = str(error_code or "").strip() or None
    normalized_terminal_reason = str(terminal_reason_code or "").strip() or None
    if normalized_outcome == "succeeded":
        if normalized_error is not None or normalized_terminal_reason is not None:
            raise AsyncEffectLeaseError("successful completion cannot carry an error code")
        return ("succeeded", "completed", "succeeded", None, None)
    if normalized_terminal_reason is not None and not _WORKER_IDENTIFIER_PATTERN.fullmatch(
        normalized_terminal_reason
    ):
        raise AsyncEffectLeaseError("terminal reason code must be an opaque identifier")
    if normalized_outcome == "blocked":
        if normalized_error is None:
            raise AsyncEffectLeaseError("blocked completion requires an error code")
        if not _WORKER_IDENTIFIER_PATTERN.fullmatch(normalized_error):
            raise AsyncEffectLeaseError("blocked completion error code must be an opaque identifier")
        return (
            "blocked",
            "blocked",
            "terminalFailed",
            normalized_error,
            normalized_terminal_reason,
        )
    if normalized_outcome == "failed":
        if normalized_error is None:
            raise AsyncEffectLeaseError("failed completion requires an error code")
        if not _WORKER_IDENTIFIER_PATTERN.fullmatch(normalized_error):
            raise AsyncEffectLeaseError("failed completion error code must be an opaque identifier")
        return (
            "failed",
            "failed",
            "terminalFailed",
            normalized_error,
            normalized_terminal_reason,
        )
    raise AsyncEffectLeaseError("completion outcome must be succeeded, blocked, or failed")


class InMemoryAsyncEffectLeaseRepository:
    """Deterministic lease model used by G0 worker-boundary tests only."""

    def __init__(self, *, now: Optional[Callable[[], datetime]] = None) -> None:
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._lock = RLock()
        self._jobs: dict[str, dict[str, Any]] = {}
        self._attempts: dict[tuple[str, int], dict[str, Any]] = {}

    def seed(self, intent: AsyncEffectIntent, *, available_at: Optional[datetime] = None) -> None:
        if not isinstance(intent, AsyncEffectIntent):
            raise TypeError("intent is required")
        with self._lock:
            self._jobs.setdefault(
                intent.job_id,
                {
                    "jobId": intent.job_id,
                    "operationId": intent.operation_id,
                    "intent": intent,
                    "jobType": intent.job_type,
                    "state": AsyncEffectJobState.PENDING.value,
                    "attempt": 0,
                    "maxAttempts": intent.max_attempts,
                    "availableAt": available_at or self._now(),
                    "leaseOwner": None,
                    "leaseUntil": None,
                    "heartbeatAt": None,
                    "cancelRequestedAt": None,
                },
            )

    def claim_next(
        self,
        *,
        worker_id: str,
        lease_seconds: int,
        supported_job_types: Iterable[str],
        require_live_run_ready: bool = False,
    ) -> Optional[AsyncEffectJobLease]:
        normalized_worker_id = _normalize_worker_id(worker_id)
        normalized_lease_seconds = _normalize_lease_seconds(lease_seconds)
        allowed_types = set(_normalize_job_types(supported_job_types))
        now = self._now()
        with self._lock:
            candidates = [
                job
                for job in self._jobs.values()
                if job["jobType"] in allowed_types
                and job["cancelRequestedAt"] is None
                and self._is_claimable(job, now)
            ]
            if not candidates:
                return None
            job = min(candidates, key=lambda item: (item["availableAt"], item["jobId"]))
            previous_state = str(job["state"])
            previous_attempt = int(job["attempt"])
            if previous_state == AsyncEffectJobState.LEASED.value and previous_attempt > 0:
                prior = self._attempts.get((job["jobId"], previous_attempt))
                if prior is not None and prior["state"] == "started":
                    prior.update(state="unknown", errorCode="leaseExpired", finishedAt=now)
            job["attempt"] = previous_attempt + 1
            job["state"] = AsyncEffectJobState.LEASED.value
            job["leaseOwner"] = normalized_worker_id
            job["leaseUntil"] = now + timedelta(seconds=normalized_lease_seconds)
            job["heartbeatAt"] = now
            attempt_id = _attempt_id(job["jobId"], job["attempt"])
            self._attempts[(job["jobId"], job["attempt"])] = {
                "attemptId": attempt_id,
                "state": "started",
                "attempt": job["attempt"],
                "startedAt": now,
                "finishedAt": None,
                "errorCode": None,
                "terminalReasonCode": None,
            }
            return self._lease_from_job(job, attempt_id=attempt_id)

    def load_intent(
        self, lease: AsyncEffectJobLease, *, allow_heartbeat: bool = False
    ) -> AsyncEffectIntent:
        now = self._now()
        with self._lock:
            job = self._jobs.get(lease.job_id)
            self._assert_active_lease(job, lease, now)
            intent = job.get("intent") if job is not None else None
            if not isinstance(intent, AsyncEffectIntent):
                raise AsyncEffectLeaseError("leased job does not retain an immutable effect intent")
            if intent.operation_id != lease.operation_id or intent.job_id != lease.job_id:
                raise AsyncEffectLeaseError("leased job intent does not match the current lease")
            return intent

    def load_contract_retry_context(
        self,
        lease: AsyncEffectJobLease,
    ) -> Optional[AsyncEffectContractRetryContext]:
        """Return only an allowlisted safe failure from this active job."""

        now = self._now()
        with self._lock:
            job = self._jobs.get(lease.job_id)
            self._assert_active_lease(job, lease, now)
            rows = [
                self._attempts[(lease.job_id, attempt)]
                for attempt in range(1, lease.attempt)
                if (lease.job_id, attempt) in self._attempts
            ]
            return _contract_retry_context_from_history(
                rows,
                current_attempt=lease.attempt,
            )

    def complete(
        self,
        lease: AsyncEffectJobLease,
        *,
        outcome: str,
        error_code: str | None = None,
        terminal_reason_code: str | None = None,
        expected_intent: AsyncEffectIntent | None = None,
    ) -> AsyncEffectJobCompletion:
        (
            job_state,
            operation_state,
            attempt_state,
            normalized_error,
            normalized_terminal_reason,
        ) = _terminal_completion_fields(
            outcome=outcome,
            error_code=error_code,
            terminal_reason_code=terminal_reason_code,
        )
        now = self._now()
        with self._lock:
            job = self._jobs.get(lease.job_id)
            self._assert_active_lease(job, lease, now)
            assert job is not None
            if expected_intent is not None and job.get("intent") != expected_intent:
                raise AsyncEffectLeaseError("leased job intent changed during processing")
            attempt = self._attempts.get((lease.job_id, lease.attempt))
            if attempt is None or attempt.get("state") != "started":
                raise AsyncEffectLeaseError("current job attempt is not active")
            job.update(
                state=job_state,
                terminalAt=now,
                leaseOwner=None,
                leaseUntil=None,
                heartbeatAt=None,
            )
            attempt.update(
                state=attempt_state,
                errorCode=normalized_error,
                terminalReasonCode=normalized_terminal_reason,
                finishedAt=now,
            )
            return AsyncEffectJobCompletion(
                job_id=lease.job_id,
                operation_id=lease.operation_id,
                attempt=lease.attempt,
                job_state=job_state,
                operation_state=operation_state,
                outbox_state="dispatched",
            )

    def heartbeat(
        self, lease: AsyncEffectJobLease, *, lease_seconds: int, enforce_wall_clock: bool = False
    ) -> AsyncEffectJobLease:
        normalized_seconds = _normalize_lease_seconds(lease_seconds)
        now = self._now()
        with self._lock:
            job = self._jobs.get(lease.job_id)
            self._assert_active_lease(job, lease, now)
            job["heartbeatAt"] = now
            job["leaseUntil"] = now + timedelta(seconds=normalized_seconds)
            return self._lease_from_job(job, attempt_id=lease.attempt_id)

    def request_cancel(self, job_id: str) -> AsyncEffectCancelResult:
        normalized_job_id = str(job_id or "").strip()
        now = self._now()
        with self._lock:
            job = self._jobs.get(normalized_job_id)
            if job is None:
                raise AsyncEffectLeaseError("job does not exist")
            if job["state"] in _TERMINAL_JOB_STATES:
                return AsyncEffectCancelResult(
                    job_id=normalized_job_id,
                    state=str(job["state"]),
                    outcome="alreadyTerminal",
                    cancel_requested_at=_utc_iso(job["cancelRequestedAt"]),
                )
            job["cancelRequestedAt"] = job["cancelRequestedAt"] or now
            if job["state"] in {
                AsyncEffectJobState.PENDING.value,
                AsyncEffectJobState.RETRY_WAIT.value,
            }:
                job["state"] = AsyncEffectJobState.CANCELLED.value
                return AsyncEffectCancelResult(
                    job_id=normalized_job_id,
                    state=AsyncEffectJobState.CANCELLED.value,
                    outcome="cancelledBeforeLease",
                    cancel_requested_at=_utc_iso(job["cancelRequestedAt"]),
                )
            return AsyncEffectCancelResult(
                job_id=normalized_job_id,
                state=str(job["state"]),
                outcome="cancellationRequested",
                cancel_requested_at=_utc_iso(job["cancelRequestedAt"]),
            )

    def release_retryable(
        self,
        lease: AsyncEffectJobLease,
        *,
        retry_seconds: int,
        error_code: str = "retryableFailure",
    ) -> AsyncEffectJobPreview:
        normalized_retry_seconds = _normalize_retry_seconds(retry_seconds)
        normalized_error = _normalize_error_code(error_code)
        now = self._now()
        with self._lock:
            job = self._jobs.get(lease.job_id)
            self._assert_active_lease(job, lease, now)
            attempt = self._attempts[(lease.job_id, lease.attempt)]
            attempt.update(state="retryableFailed", errorCode=normalized_error, finishedAt=now)
            job.update(
                state=AsyncEffectJobState.RETRY_WAIT.value,
                availableAt=now + timedelta(seconds=normalized_retry_seconds),
                leaseOwner=None,
                leaseUntil=None,
                heartbeatAt=None,
            )
            return self._preview_from_job(job)

    def attempt_state(self, job_id: str, attempt: int) -> Optional[str]:
        with self._lock:
            row = self._attempts.get((job_id, attempt))
            return None if row is None else str(row["state"])

    def preview_eligible(
        self,
        *,
        limit: int = 20,
        job_types: Optional[Iterable[str]] = None,
    ) -> list[AsyncEffectJobPreview]:
        """Mirror the Postgres value-free backlog preview for local gates."""

        normalized_limit = _normalize_preview_limit(limit)
        normalized_job_types = (
            None if job_types is None else set(_normalize_job_types(job_types))
        )
        now = self._now()
        with self._lock:
            candidates = [
                job
                for job in self._jobs.values()
                if job["cancelRequestedAt"] is None
                and self._is_claimable(job, now)
                and (
                    normalized_job_types is None
                    or job["jobType"] in normalized_job_types
                )
            ]
            candidates.sort(key=lambda item: (item["availableAt"], item["jobId"]))
            return [
                self._preview_from_job(job)
                for job in candidates[:normalized_limit]
            ]

    def preview_expired_leases(self, *, limit: int = 20) -> list[AsyncEffectExpiredLeasePreview]:
        """Read expired leases without reclaiming or changing an attempt."""

        normalized_limit = _normalize_preview_limit(limit)
        now = self._now()
        with self._lock:
            candidates = [
                job
                for job in self._jobs.values()
                if job["state"] == AsyncEffectJobState.LEASED.value
                and job["cancelRequestedAt"] is None
                and job["leaseUntil"] is not None
                and job["leaseUntil"] <= now
                and job["leaseOwner"] is not None
            ]
            candidates.sort(key=lambda item: (item["leaseUntil"], item["jobId"]))
            return [
                AsyncEffectExpiredLeasePreview(
                    job_type=str(job["jobType"]),
                    attempt=int(job["attempt"]),
                    lease_until=_utc_iso(job["leaseUntil"]),
                    lease_owner=str(job["leaseOwner"]),
                )
                for job in candidates[:normalized_limit]
            ]

    def _is_claimable(self, job: Mapping[str, Any], now: datetime) -> bool:
        state = str(job["state"])
        if state in {AsyncEffectJobState.PENDING.value, AsyncEffectJobState.RETRY_WAIT.value}:
            return job["availableAt"] <= now
        return state == AsyncEffectJobState.LEASED.value and job["leaseUntil"] <= now

    @staticmethod
    def _lease_from_job(job: Mapping[str, Any], *, attempt_id: str) -> AsyncEffectJobLease:
        return AsyncEffectJobLease(
            job_id=str(job["jobId"]),
            operation_id=str(job["operationId"]),
            attempt_id=attempt_id,
            worker_id=str(job["leaseOwner"]),
            job_type=str(job["jobType"]),
            attempt=int(job["attempt"]),
            lease_until=_utc_iso(job["leaseUntil"]),
            heartbeat_at=_utc_iso(job["heartbeatAt"]),
        )

    @staticmethod
    def _preview_from_job(job: Mapping[str, Any]) -> AsyncEffectJobPreview:
        return AsyncEffectJobPreview(
            job_id=str(job["jobId"]),
            operation_id=str(job["operationId"]),
            job_type=str(job["jobType"]),
            state=str(job["state"]),
            attempt=int(job["attempt"]),
            available_at=_utc_iso(job["availableAt"]),
        )

    @staticmethod
    def _assert_active_lease(
        job: Optional[Mapping[str, Any]],
        lease: AsyncEffectJobLease,
        now: datetime,
    ) -> None:
        if job is None:
            raise AsyncEffectLeaseLost("job no longer exists")
        if job.get("cancelRequestedAt") is not None:
            raise AsyncEffectLeaseCancelled("job cancellation was requested")
        if (
            job.get("state") != AsyncEffectJobState.LEASED.value
            or job.get("leaseOwner") != lease.worker_id
            or int(job.get("attempt") or 0) != lease.attempt
            or job.get("leaseUntil") is None
            or job["leaseUntil"] <= now
        ):
            raise AsyncEffectLeaseLost("worker lease is no longer current")


class PostgresAsyncEffectLeaseRepository:
    """Lease/attempt writer bound to an already-open Postgres Unit of Work."""

    def __init__(self, connection: Any) -> None:
        if connection is None:
            raise ValueError("an active database connection is required")
        self._connection = connection

    def claim_next(
        self,
        *,
        worker_id: str,
        lease_seconds: int,
        supported_job_types: Iterable[str],
        require_live_run_ready: bool = False,
    ) -> Optional[AsyncEffectJobLease]:
        normalized_worker_id = _normalize_worker_id(worker_id)
        normalized_lease_seconds = _normalize_lease_seconds(lease_seconds)
        normalized_job_types = _normalize_job_types(supported_job_types)
        with self._cursor() as cursor:
            live_ready_clause = ""
            parameters: list[Any] = [list(normalized_job_types)]
            if require_live_run_ready:
                live_ready_clause = """
                      AND (
                          job.job_type <> %s
                          OR NOT EXISTS (
                              SELECT 1
                              FROM owner_truth.live_memory_runs AS live_run
                              WHERE live_run.vault_id = job.vault_id
                                AND live_run.source_id::text = job.resource_id
                                AND live_run.authority_epoch = job.authority_epoch
                                AND live_run.state NOT IN ('failed', 'published')
                                AND EXISTS (
                                    SELECT 1
                                    FROM owner_truth.live_memory_work_units AS live_unit
                                    WHERE live_unit.run_id = live_run.id
                                      AND live_unit.kind = 'atomExtraction'
                                      AND live_unit.state <> 'completed'
                                )
                          )
                      )
                """
                parameters.append("ownerTruth.source.created")
            recovery_ready_clause = ""
            if "ownerTruth.live.recoverySnapshot" in normalized_job_types:
                recovery_ready_clause = """
                      AND (job.job_type <> 'ownerTruth.live.recoverySnapshot' OR NOT EXISTS (
                          SELECT 1 FROM owner_truth.live_recovery_snapshots current_snapshot
                          JOIN owner_truth.live_recovery_snapshots earlier
                            ON earlier.session_id=current_snapshot.session_id
                           AND earlier.revision<current_snapshot.revision
                          WHERE current_snapshot.source_id::text=job.resource_id AND earlier.state='pending'
                      ))
                      AND (job.job_type <> 'ownerTruth.live.recoverySnapshot' OR NOT EXISTS (
                          SELECT 1 FROM owner_truth.sources recovery_source
                          JOIN owner_truth.live_memory_runs recovery_run
                            ON recovery_run.vault_id=recovery_source.vault_id
                           AND recovery_run.owner_subject_id=recovery_source.owner_subject_id
                           AND recovery_run.authority_epoch=recovery_source.authority_epoch
                           AND recovery_run.product_session_id=recovery_source.metadata->>'productSessionId'
                           AND recovery_run.capture_generation=(recovery_source.metadata->>'productCaptureGeneration')::integer
                          JOIN owner_truth.live_memory_work_units recovery_unit ON recovery_unit.run_id=recovery_run.id
                          WHERE recovery_source.id::text=job.resource_id AND recovery_unit.kind='atomExtraction'
                            AND recovery_unit.state IN ('planned','running')
                      ))
                """
            parameters.extend((normalized_worker_id, normalized_lease_seconds))
            cursor.execute(
                f"""
                WITH candidate AS (
                    SELECT job_id, state AS previous_state, attempt AS previous_attempt
                    FROM async_effects.jobs AS job
                    WHERE job_type = ANY(%s)
                      AND cancel_requested_at IS NULL
                      {recovery_ready_clause}
                      {live_ready_clause}
                      AND (
                          (state IN ('pending', 'retryWait') AND available_at <= NOW())
                          OR (state = 'leased' AND lease_until <= NOW())
                      )
                    ORDER BY available_at ASC, created_at ASC, job_id ASC
                    FOR UPDATE SKIP LOCKED
                    LIMIT 1
                )
                UPDATE async_effects.jobs AS job
                SET state = 'leased',
                    attempt = job.attempt + 1,
                    lease_owner = %s,
                    lease_until = NOW() + (%s * INTERVAL '1 second'),
                    heartbeat_at = NOW(),
                    updated_at = NOW()
                FROM candidate
                WHERE job.job_id = candidate.job_id
                RETURNING job.*, candidate.previous_state, candidate.previous_attempt
                """,
                tuple(parameters),
            )
            row = cursor.fetchone()
            if row is None:
                return None
            previous_state = str(row["previous_state"])
            previous_attempt = int(row["previous_attempt"])
            if previous_state == AsyncEffectJobState.LEASED.value and previous_attempt > 0:
                cursor.execute(
                    """
                    UPDATE async_effects.job_attempts
                    SET state = 'unknown',
                        error_code = 'leaseExpired',
                        finished_at = NOW(),
                        updated_at = NOW()
                    WHERE job_id = %s AND attempt = %s AND state = 'started'
                    """,
                    (row["job_id"], previous_attempt),
                )
            attempt_id = _attempt_id(str(row["job_id"]), int(row["attempt"]))
            cursor.execute(
                """
                INSERT INTO async_effects.job_attempts (
                    attempt_id, job_id, operation_id, owner_subject_id, vault_id,
                    resource_type, resource_id, resource_version, purpose,
                    authority_epoch, stable_key, state, attempt
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'started', %s)
                """,
                (
                    attempt_id,
                    row["job_id"],
                    row["operation_id"],
                    row["owner_subject_id"],
                    row["vault_id"],
                    row["resource_type"],
                    row["resource_id"],
                    row["resource_version"],
                    row["purpose"],
                    row["authority_epoch"],
                    row["stable_key"],
                    row["attempt"],
                ),
            )
            return self._lease_from_row(row, attempt_id=attempt_id)

    def load_intent(
        self, lease: AsyncEffectJobLease, *, allow_heartbeat: bool = False
    ) -> AsyncEffectIntent:
        """Reconstruct exactly one immutable intent while the lease is current."""

        # Projection rebuilds renew from a separate transaction. KEY SHARE
        # permits non-key heartbeat updates while still excluding the FOR UPDATE
        # claim path. Keep the stronger historical lock for all other callers.
        job_lock = "KEY SHARE" if allow_heartbeat else "SHARE"
        lease_clock = "clock_timestamp()" if allow_heartbeat else "NOW()"
        with self._cursor() as cursor:
            cursor.execute(
                f"""
                SELECT
                    job.job_id,
                    job.operation_id,
                    job.owner_subject_id,
                    job.vault_id,
                    job.resource_type,
                    job.resource_id,
                    job.resource_version,
                    job.purpose,
                    job.authority_epoch,
                    job.stable_key,
                    job.job_type,
                    job.payload_hash AS job_payload_hash,
                    job.max_attempts,
                    operation.operation_type,
                    operation.payload_hash AS operation_payload_hash,
                    outbox.event_id,
                    outbox.event_type,
                    outbox.payload_hash AS outbox_payload_hash
                FROM async_effects.jobs AS job
                JOIN async_effects.operations AS operation
                  ON operation.operation_id = job.operation_id
                JOIN async_effects.outbox_events AS outbox
                  ON outbox.operation_id = job.operation_id
                WHERE job.job_id = %s
                  AND job.state = 'leased'
                  AND job.lease_owner = %s
                  AND job.attempt = %s
                  AND job.cancel_requested_at IS NULL
                  AND job.lease_until > {lease_clock}
                FOR {job_lock} OF job
                FOR SHARE OF operation, outbox
                """,
                (lease.job_id, lease.worker_id, lease.attempt),
            )
            rows = cursor.fetchall()
            if not rows:
                self._raise_current_lease_error(cursor, lease)
            if len(rows) != 1:
                raise AsyncEffectLeaseError("leased job must have exactly one immutable outbox event")
            row = rows[0]
            if (
                str(row["operation_id"]) != lease.operation_id
                or str(row["job_id"]) != lease.job_id
                or str(row["job_type"]) != lease.job_type
                or str(row["job_payload_hash"]) != str(row["operation_payload_hash"])
                or str(row["job_payload_hash"]) != str(row["outbox_payload_hash"])
            ):
                raise AsyncEffectLeaseError("leased job immutable coordinates are inconsistent")
            intent = AsyncEffectIntent(
                operation_type=str(row["operation_type"]),
                target=AsyncEffectTarget(
                    owner_subject_id=str(row["owner_subject_id"]),
                    vault_id=str(row["vault_id"]),
                    resource_type=str(row["resource_type"]),
                    resource_id=str(row["resource_id"]),
                    resource_version=int(row["resource_version"]),
                    purpose=str(row["purpose"]),
                    authority_epoch=int(row["authority_epoch"]),
                ),
                payload_hash=str(row["job_payload_hash"]),
                event_type=str(row["event_type"]),
                job_type=str(row["job_type"]),
                max_attempts=int(row["max_attempts"]),
            )
            if (
                intent.operation_id != str(row["operation_id"])
                or intent.job_id != str(row["job_id"])
                or intent.outbox_event_id != str(row["event_id"])
                or intent.stable_key != str(row["stable_key"])
            ):
                raise AsyncEffectLeaseError("leased job cannot reconstruct its immutable effect intent")
            return intent

    def load_contract_retry_context(
        self,
        lease: AsyncEffectJobLease,
    ) -> Optional[AsyncEffectContractRetryContext]:
        """Read an allowlisted attempt summary without exposing provider output."""

        self.load_intent(lease)
        with self._cursor() as cursor:
            cursor.execute(
                """
                SELECT attempt.attempt, attempt.state, attempt.error_code
                FROM async_effects.job_attempts AS attempt
                WHERE attempt.job_id = %s
                  AND attempt.attempt < %s
                ORDER BY attempt.attempt ASC
                """,
                (lease.job_id, lease.attempt),
            )
            rows = cursor.fetchall()
            return _contract_retry_context_from_history(
                rows,
                current_attempt=lease.attempt,
            )

    def complete(
        self,
        lease: AsyncEffectJobLease,
        *,
        outcome: str,
        error_code: str | None = None,
        terminal_reason_code: str | None = None,
        expected_intent: AsyncEffectIntent | None = None,
    ) -> AsyncEffectJobCompletion:
        """Atomically terminalize a leased, internally consumed job.

        Business completion must be written by the typed consumer in the same
        Unit of Work before this method is called.  This method owns only the
        coordination state transition and never receives business payloads.
        """

        (
            job_state,
            operation_state,
            attempt_state,
            normalized_error,
            normalized_terminal_reason,
        ) = _terminal_completion_fields(
            outcome=outcome,
            error_code=error_code,
            terminal_reason_code=terminal_reason_code,
        )
        lease_clock = "clock_timestamp()" if expected_intent is not None else "NOW()"
        with self._cursor() as cursor:
            if expected_intent is not None:
                # WHERE expressions can run before waiting for a row lock, and
                # a lock-only blocker does not force PostgreSQL to re-evaluate
                # them. Acquire the write lock before checking the live clock.
                cursor.execute(
                    "SELECT job_id FROM async_effects.jobs WHERE job_id = %s FOR NO KEY UPDATE",
                    (lease.job_id,),
                )
                # The renewable lock permitted non-key updates. Recheck the
                # original intent while holding the final write lock.
                if self.load_intent(lease) != expected_intent:
                    raise AsyncEffectLeaseError("leased job intent changed during processing")
            cursor.execute(
                f"""
                UPDATE async_effects.jobs
                SET state = %s,
                    terminal_at = {lease_clock},
                    lease_owner = NULL,
                    lease_until = NULL,
                    heartbeat_at = NULL,
                    updated_at = {lease_clock}
                WHERE job_id = %s
                  AND operation_id = %s
                  AND state = 'leased'
                  AND lease_owner = %s
                  AND attempt = %s
                  AND cancel_requested_at IS NULL
                  AND lease_until > {lease_clock}
                RETURNING job_id, operation_id, attempt, state
                """,
                (job_state, lease.job_id, lease.operation_id, lease.worker_id, lease.attempt),
            )
            job = cursor.fetchone()
            if job is None:
                self._raise_current_lease_error(cursor, lease)
            cursor.execute(
                f"""
                UPDATE async_effects.job_attempts
                SET state = %s,
                    error_code = %s,
                    terminal_reason_code = %s,
                    finished_at = {lease_clock},
                    updated_at = {lease_clock}
                WHERE job_id = %s
                  AND operation_id = %s
                  AND attempt = %s
                  AND state = 'started'
                RETURNING attempt_id
                """,
                (
                    attempt_state,
                    normalized_error,
                    normalized_terminal_reason,
                    lease.job_id,
                    lease.operation_id,
                    lease.attempt,
                ),
            )
            if cursor.fetchone() is None:
                raise AsyncEffectLeaseError("current job attempt is not active")
            cursor.execute(
                f"""
                UPDATE async_effects.operations
                SET state = %s,
                    attempt = %s,
                    terminal_at = {lease_clock},
                    updated_at = {lease_clock}
                WHERE operation_id = %s AND state = 'accepted'
                RETURNING operation_id
                """,
                (operation_state, lease.attempt, lease.operation_id),
            )
            if cursor.fetchone() is None:
                raise AsyncEffectLeaseError("effect operation is not accepted for completion")
            cursor.execute(
                f"""
                UPDATE async_effects.outbox_events
                SET state = 'dispatched',
                    attempt = %s,
                    dispatched_at = {lease_clock},
                    updated_at = {lease_clock}
                WHERE operation_id = %s AND state = 'pending'
                RETURNING event_id
                """,
                (lease.attempt, lease.operation_id),
            )
            if len(cursor.fetchall()) != 1:
                raise AsyncEffectLeaseError("effect operation must have one pending outbox event")
            return AsyncEffectJobCompletion(
                job_id=str(job["job_id"]),
                operation_id=str(job["operation_id"]),
                attempt=int(job["attempt"]),
                job_state=str(job["state"]),
                operation_state=operation_state,
                outbox_state="dispatched",
            )

    def heartbeat(
        self, lease: AsyncEffectJobLease, *, lease_seconds: int, enforce_wall_clock: bool = False
    ) -> AsyncEffectJobLease:
        normalized_seconds = _normalize_lease_seconds(lease_seconds)
        lease_clock = "clock_timestamp()" if enforce_wall_clock else "NOW()"
        with self._cursor() as cursor:
            if enforce_wall_clock:
                # WHERE expressions can run before waiting for a row lock, and
                # a lock-only blocker does not force PostgreSQL to re-evaluate
                # them. Acquire the write lock before checking the live clock.
                cursor.execute(
                    "SELECT job_id FROM async_effects.jobs WHERE job_id = %s FOR NO KEY UPDATE",
                    (lease.job_id,),
                )
            cursor.execute(
                f"""
                UPDATE async_effects.jobs
                SET heartbeat_at = {lease_clock},
                    lease_until = {lease_clock} + (%s * INTERVAL '1 second'),
                    updated_at = {lease_clock}
                WHERE job_id = %s
                  AND state = 'leased'
                  AND lease_owner = %s
                  AND attempt = %s
                  AND cancel_requested_at IS NULL
                  AND lease_until > {lease_clock}
                RETURNING job_id, operation_id, job_type, attempt, lease_owner, lease_until, heartbeat_at
                """,
                (normalized_seconds, lease.job_id, lease.worker_id, lease.attempt),
            )
            row = cursor.fetchone()
            if row is not None:
                return self._lease_from_row(row, attempt_id=lease.attempt_id)
            cursor.execute(
                "SELECT cancel_requested_at FROM async_effects.jobs WHERE job_id = %s",
                (lease.job_id,),
            )
            current = cursor.fetchone()
            if current is not None and current.get("cancel_requested_at") is not None:
                raise AsyncEffectLeaseCancelled("job cancellation was requested")
            raise AsyncEffectLeaseLost("worker lease is no longer current")

    def request_cancel(self, job_id: str) -> AsyncEffectCancelResult:
        normalized_job_id = str(job_id or "").strip()
        if not normalized_job_id:
            raise AsyncEffectLeaseError("job_id is required")
        with self._cursor() as cursor:
            cursor.execute(
                """
                UPDATE async_effects.jobs
                SET cancel_requested_at = COALESCE(cancel_requested_at, NOW()),
                    state = CASE
                        WHEN state IN ('pending', 'retryWait') THEN 'cancelled'
                        ELSE state
                    END,
                    terminal_at = CASE
                        WHEN state IN ('pending', 'retryWait') THEN NOW()
                        ELSE terminal_at
                    END,
                    updated_at = NOW()
                WHERE job_id = %s
                  AND state NOT IN ('succeeded', 'failed', 'unknown', 'cancelled', 'blocked')
                RETURNING job_id, state, cancel_requested_at
                """,
                (normalized_job_id,),
            )
            row = cursor.fetchone()
            if row is None:
                cursor.execute(
                    "SELECT state, cancel_requested_at FROM async_effects.jobs WHERE job_id = %s",
                    (normalized_job_id,),
                )
                existing = cursor.fetchone()
                if existing is None:
                    raise AsyncEffectLeaseError("job does not exist")
                return AsyncEffectCancelResult(
                    job_id=normalized_job_id,
                    state=str(existing["state"]),
                    outcome="alreadyTerminal",
                    cancel_requested_at=_utc_iso(existing["cancel_requested_at"]),
                )
            state = str(row["state"])
            return AsyncEffectCancelResult(
                job_id=str(row["job_id"]),
                state=state,
                outcome=(
                    "cancelledBeforeLease"
                    if state == AsyncEffectJobState.CANCELLED.value
                    else "cancellationRequested"
                ),
                cancel_requested_at=_utc_iso(row["cancel_requested_at"]),
            )

    def release_retryable(
        self,
        lease: AsyncEffectJobLease,
        *,
        retry_seconds: int,
        error_code: str = "retryableFailure",
    ) -> AsyncEffectJobPreview:
        normalized_retry_seconds = _normalize_retry_seconds(retry_seconds)
        normalized_error = _normalize_error_code(error_code)
        with self._cursor() as cursor:
            cursor.execute(
                """
                UPDATE async_effects.jobs
                SET state = 'retryWait',
                    available_at = NOW() + (%s * INTERVAL '1 second'),
                    lease_owner = NULL,
                    lease_until = NULL,
                    heartbeat_at = NULL,
                    updated_at = NOW()
                WHERE job_id = %s
                  AND state = 'leased'
                  AND lease_owner = %s
                  AND attempt = %s
                  AND cancel_requested_at IS NULL
                  AND lease_until > NOW()
                RETURNING job_id, operation_id, job_type, state, attempt, available_at
                """,
                (normalized_retry_seconds, lease.job_id, lease.worker_id, lease.attempt),
            )
            row = cursor.fetchone()
            if row is None:
                self._raise_current_lease_error(cursor, lease)
            cursor.execute(
                """
                UPDATE async_effects.job_attempts
                SET state = 'retryableFailed',
                    error_code = %s,
                    finished_at = NOW(),
                    updated_at = NOW()
                WHERE job_id = %s AND attempt = %s AND state = 'started'
                """,
                (normalized_error, lease.job_id, lease.attempt),
            )
            cursor.execute(
                """
                UPDATE async_effects.operations
                SET attempt = %s, updated_at = NOW()
                WHERE operation_id = %s AND state = 'accepted'
                """,
                (lease.attempt, lease.operation_id),
            )
            return self._preview_from_row(row)

    def preview_eligible(
        self,
        *,
        limit: int = 20,
        job_types: Optional[Iterable[str]] = None,
    ) -> list[AsyncEffectJobPreview]:
        normalized_limit = _normalize_preview_limit(limit)
        normalized_job_types = (
            None if job_types is None else _normalize_job_types(job_types)
        )
        with self._cursor() as cursor:
            params: tuple[object, ...]
            job_type_filter = ""
            if normalized_job_types is None:
                params = (normalized_limit,)
            else:
                job_type_filter = "AND job_type = ANY(%s)"
                params = (list(normalized_job_types), normalized_limit)
            cursor.execute(
                f"""
                SELECT job_id, operation_id, job_type, state, attempt, available_at
                FROM async_effects.jobs
                WHERE cancel_requested_at IS NULL
                  AND (
                      (state IN ('pending', 'retryWait') AND available_at <= NOW())
                      OR (state = 'leased' AND lease_until <= NOW())
                  )
                  {job_type_filter}
                ORDER BY available_at ASC, created_at ASC, job_id ASC
                LIMIT %s
                """,
                params,
            )
            return [self._preview_from_row(row) for row in cursor.fetchall()]

    def preview_expired_leases(self, *, limit: int = 20) -> list[AsyncEffectExpiredLeasePreview]:
        """Read expired lease evidence without locking, claiming, or retrying.

        This is intentionally narrower than ``preview_eligible``: it excludes
        pending/retryable jobs and returns no business identifiers. Callers may
        only build value-free worker-loss evidence from the result.
        """

        normalized_limit = _normalize_preview_limit(limit)
        with self._cursor() as cursor:
            cursor.execute(
                """
                SELECT job_type, attempt, lease_until, lease_owner
                FROM async_effects.jobs
                WHERE state = 'leased'
                  AND cancel_requested_at IS NULL
                  AND lease_until <= NOW()
                  AND lease_owner IS NOT NULL
                ORDER BY lease_until ASC, created_at ASC, job_id ASC
                LIMIT %s
                """,
                (normalized_limit,),
            )
            return [
                AsyncEffectExpiredLeasePreview(
                    job_type=str(row["job_type"]),
                    attempt=int(row["attempt"]),
                    lease_until=_utc_iso(row["lease_until"]),
                    lease_owner=str(row["lease_owner"]),
                )
                for row in cursor.fetchall()
            ]

    def _raise_current_lease_error(self, cursor: Any, lease: AsyncEffectJobLease) -> None:
        cursor.execute(
            "SELECT cancel_requested_at FROM async_effects.jobs WHERE job_id = %s",
            (lease.job_id,),
        )
        current = cursor.fetchone()
        if current is not None and current.get("cancel_requested_at") is not None:
            raise AsyncEffectLeaseCancelled("job cancellation was requested")
        raise AsyncEffectLeaseLost("worker lease is no longer current")

    def _cursor(self):
        try:
            from psycopg.rows import dict_row
        except ImportError:  # pragma: no cover - production dependency
            dict_row = None
        return self._connection.cursor(row_factory=dict_row)

    @staticmethod
    def _lease_from_row(row: Mapping[str, Any], *, attempt_id: str) -> AsyncEffectJobLease:
        return AsyncEffectJobLease(
            job_id=str(row["job_id"]),
            operation_id=str(row["operation_id"]),
            attempt_id=attempt_id,
            worker_id=str(row["lease_owner"]),
            job_type=str(row["job_type"]),
            attempt=int(row["attempt"]),
            lease_until=_utc_iso(row["lease_until"]),
            heartbeat_at=_utc_iso(row["heartbeat_at"]),
        )

    @staticmethod
    def _preview_from_row(row: Mapping[str, Any]) -> AsyncEffectJobPreview:
        return AsyncEffectJobPreview(
            job_id=str(row["job_id"]),
            operation_id=str(row["operation_id"]),
            job_type=str(row["job_type"]),
            state=str(row["state"]),
            attempt=int(row["attempt"]),
            available_at=_utc_iso(row["available_at"]),
        )


__all__ = [
    "AsyncEffectCancelResult",
    "AsyncEffectJobCompletion",
    "AsyncEffectExpiredLeasePreview",
    "AsyncEffectJobLease",
    "AsyncEffectJobPreview",
    "AsyncEffectLeaseCancelled",
    "AsyncEffectLeaseError",
    "AsyncEffectLeaseLost",
    "InMemoryAsyncEffectLeaseRepository",
    "PostgresAsyncEffectLeaseRepository",
]
