"""Focused tests for single-query Live unit attempt lookup in preorganize_once.

Real PG checks reuse tests.test_live_recovery_run_terminal_postgres.lane against
the disposable local smoke DB.  All PG transactions roll back; no model is invoked.
"""
from __future__ import annotations

from contextlib import contextmanager
from typing import Any
import unittest
from uuid import uuid4

from app.async_effects.owner_truth_candidate_extraction_worker import (
    ModelAssistedOwnerTruthLiveConversationExtractor,
)
from app.core.config import Settings
from app.services.owner_truth_live_long_memory import (
    InMemoryLiveLongMemoryRepository,
    LiveLongMemoryConflict,
    LiveLongMemoryUnitLease,
    LiveLongMemoryUnitPlan,
    PostgresLiveLongMemoryRepository,
    StoreBackedLiveLongMemoryRepository,
)
from tests.test_live_recovery_run_terminal_postgres import lane


class _CountingCursor:
    def __init__(self, inner: Any, statements: list[tuple[str, Any]]) -> None:
        self._inner = inner
        self._statements = statements

    def __enter__(self) -> "_CountingCursor":
        self._inner.__enter__()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> Any:
        return self._inner.__exit__(exc_type, exc, tb)

    def execute(self, query: Any, params: Any = None) -> Any:
        self._statements.append((str(query), params))
        return self._inner.execute(query, params)

    def fetchone(self) -> Any:
        return self._inner.fetchone()

    def fetchall(self) -> Any:
        return self._inner.fetchall()


class _CountingConnection:
    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.statements: list[tuple[str, Any]] = []

    def cursor(self, *args: Any, **kwargs: Any) -> _CountingCursor:
        return _CountingCursor(self._inner.cursor(*args, **kwargs), self.statements)


class _FakeStore:
    def __init__(self, repository: Any) -> None:
        self._repository = repository
        self.uow_calls: list[tuple[str, str]] = []

    @contextmanager
    def request_unit_of_work(self, *, correlation_id: str, command_id: str):
        self.uow_calls.append((correlation_id, command_id))
        yield

    def owner_truth_live_long_memory_repository(self) -> Any:
        return self._repository


def _make_row_conn(fetch_value: Any) -> Any:
    class _RowConn:
        def cursor(self, *args: Any, **kwargs: Any) -> Any:
            class _Cursor:
                def __enter__(self) -> "_Cursor":
                    return self

                def __exit__(self, *exc: Any) -> None:
                    return None

                def execute(self, *exec_args: Any) -> None:
                    return None

                def fetchone(self) -> Any:
                    return fetch_value

            return _Cursor()

    return _RowConn()


def _snapshot_has_attempt(snapshot: dict[str, Any] | None, unit_id: str) -> bool:
    return any(
        item.get("unitId") == unit_id
        for item in (snapshot or {}).get("attempts") or []
    )


def _make_lease(run_id: str | None = None, ordinal: int = 1) -> LiveLongMemoryUnitLease:
    plan = LiveLongMemoryUnitPlan(
        run_id=run_id or str(uuid4()),
        ordinal=ordinal,
        kind="atomExtraction",
        generation=1,
        ownership=(1,),
        context=(),
        parent_unit_id=None,
    )
    return LiveLongMemoryUnitLease(
        plan=plan,
        turns=(
            {
                "index": 1,
                "role": "user",
                "text": "Synthetic fact for attempt check.",
                "captureMode": "live",
            },
        ),
        lease_owner="worker-test",
        lease_generation=1,
    )


def _make_extractor(repository: Any) -> ModelAssistedOwnerTruthLiveConversationExtractor:
    dummy = object()
    return ModelAssistedOwnerTruthLiveConversationExtractor(
        settings=Settings(
            owner_truth_live_memory_organization_enabled=True,
            owner_truth_live_long_memory_pipeline_enabled=True,
        ),
        organizer=dummy,
        support_reviewer=dummy,
        relation_reviewer=dummy,
        run_repository=repository,
    )


class _FastAttemptRepository:
    def __init__(
        self,
        lease: LiveLongMemoryUnitLease,
        *,
        attempt_result: Any = False,
        attempt_error: Exception | None = None,
        snapshot_payload: dict[str, Any] | None = None,
        snapshot_error: Exception | None = None,
    ) -> None:
        self._lease = lease
        self._attempt_result = attempt_result
        self._attempt_error = attempt_error
        self._snapshot_payload = snapshot_payload
        self._snapshot_error = snapshot_error
        self.calls: list[tuple[str, Any]] = []
        self.snapshot_calls: list[str] = []
        self.results: list[dict[str, Any]] = []
        self.failures: list[dict[str, Any]] = []

    def claim_planned_unit(self, **values: Any) -> LiveLongMemoryUnitLease:
        self.calls.append(("claim_planned_unit", values))
        return self._lease

    def has_unit_attempt(self, *, run_id: str, unit_id: str) -> Any:
        self.calls.append(("has_unit_attempt", (run_id, unit_id)))
        if self._attempt_error is not None:
            raise self._attempt_error
        return self._attempt_result

    def snapshot(self, run_id: str) -> dict[str, Any] | None:
        self.calls.append(("snapshot", run_id))
        self.snapshot_calls.append(run_id)
        if self._snapshot_error is not None:
            raise self._snapshot_error
        return self._snapshot_payload

    def record_unit_result(self, **values: Any) -> None:
        self.calls.append(("record_unit_result", values))
        self.results.append(values)

    def record_unit_failure(self, **values: Any) -> None:
        self.calls.append(("record_unit_failure", values))
        self.failures.append(values)


class _LegacySnapshotOnlyRepository:
    def __init__(
        self,
        lease: LiveLongMemoryUnitLease,
        *,
        snapshot_payload: dict[str, Any] | None,
        snapshot_error: Exception | None = None,
    ) -> None:
        self._lease = lease
        self._snapshot_payload = snapshot_payload
        self._snapshot_error = snapshot_error
        self.calls: list[tuple[str, Any]] = []

    def claim_planned_unit(self, **values: Any) -> LiveLongMemoryUnitLease:
        self.calls.append(("claim_planned_unit", values))
        return self._lease

    def snapshot(self, run_id: str) -> dict[str, Any] | None:
        self.calls.append(("snapshot", run_id))
        if self._snapshot_error is not None:
            raise self._snapshot_error
        return self._snapshot_payload

    def record_unit_result(self, **values: Any) -> None:
        self.calls.append(("record_unit_result", values))

    def record_unit_failure(self, **values: Any) -> None:
        self.calls.append(("record_unit_failure", values))


class LiveAttemptReadPostgresTests(unittest.TestCase):
    def test_pg_has_unit_attempt_matches_snapshot_with_single_bound_query(self) -> None:
        with lane() as (conn, _repo, short_run, _snap, _args):
            counting_conn = _CountingConnection(conn)
            repo = PostgresLiveLongMemoryRepository(counting_conn)

            attempt_row = conn.execute(
                """
                SELECT run_id, unit_id
                FROM owner_truth.live_memory_provider_attempts
                WHERE run_id = %s
                ORDER BY ordinal
                LIMIT 1
                """,
                (short_run["id"],),
            ).fetchone()
            if attempt_row is None:
                attempt_row = conn.execute(
                    """
                    SELECT run_id, unit_id
                    FROM owner_truth.live_memory_provider_attempts
                    ORDER BY ordinal
                    LIMIT 1
                    """
                ).fetchone()
            if attempt_row is None:
                raise unittest.SkipTest("smoke database has no provider attempt row")

            target_run_id = str(attempt_row["run_id"])
            attempted_unit_id = str(attempt_row["unit_id"])

            raw_attempted_unit_ids = [
                row["unit_id"]
                for row in conn.execute(
                    "SELECT DISTINCT unit_id FROM owner_truth.live_memory_provider_attempts WHERE run_id = %s",
                    (attempt_row["run_id"],),
                ).fetchall()
            ]
            unattempted_unit_row = conn.execute(
                """
                SELECT id
                FROM owner_truth.live_memory_work_units
                WHERE run_id = %s AND NOT (id = ANY(%s))
                ORDER BY ordinal, id
                LIMIT 1
                """,
                (attempt_row["run_id"], raw_attempted_unit_ids),
            ).fetchone()
            other_run_row = conn.execute(
                "SELECT id FROM owner_truth.live_memory_runs WHERE id <> %s ORDER BY id LIMIT 1",
                (attempt_row["run_id"],),
            ).fetchone()

            # Baseline old snapshot executes 5 queries for an existing run.
            counting_conn.statements.clear()
            target_snapshot = repo.snapshot(target_run_id)
            self.assertIsNotNone(target_snapshot)
            self.assertEqual(len(counting_conn.statements), 5)

            cases: list[tuple[str, str, str, bool]] = [
                ("existing_attempt", target_run_id, attempted_unit_id, True),
                ("same_run_missing_unit", target_run_id, str(uuid4()), False),
                ("different_random_run", str(uuid4()), attempted_unit_id, False),
            ]
            if unattempted_unit_row is not None:
                cases.append(
                    ("cross_unit_same_run", target_run_id, str(unattempted_unit_row["id"]), False)
                )
            if other_run_row is not None:
                cases.append(
                    ("different_existing_run", str(other_run_row["id"]), attempted_unit_id, False)
                )

            for label, run_id, unit_id, expected_literal in cases:
                with self.subTest(case=label):
                    old_snap = repo.snapshot(run_id)
                    expected = _snapshot_has_attempt(old_snap, unit_id)
                    self.assertIs(expected, expected_literal)

                    counting_conn.statements.clear()
                    actual = repo.has_unit_attempt(run_id=run_id, unit_id=unit_id)
                    self.assertIs(actual, expected)
                    self.assertEqual(len(counting_conn.statements), 1)
                    sql, params = counting_conn.statements[0]
                    normalized = " ".join(sql.upper().split())
                    self.assertIn("SELECT EXISTS", normalized)
                    self.assertIn("OWNER_TRUTH.LIVE_MEMORY_PROVIDER_ATTEMPTS", normalized)
                    self.assertEqual(params, (run_id, unit_id))

            # Store-backed wrapper delegates in a single UoW and single SQL query.
            store = _FakeStore(repo)
            wrapped = StoreBackedLiveLongMemoryRepository(store)
            counting_conn.statements.clear()
            self.assertTrue(
                wrapped.has_unit_attempt(run_id=target_run_id, unit_id=attempted_unit_id)
            )
            self.assertEqual(len(store.uow_calls), 1)
            self.assertEqual(len(counting_conn.statements), 1)
            self.assertEqual(counting_conn.statements[0][1], (target_run_id, attempted_unit_id))


class LiveAttemptReadUnitTests(unittest.TestCase):
    def test_pg_repo_propagates_query_error_and_rejects_empty_or_null_row(self) -> None:
        class _RaisingConn:
            def cursor(self, *args: Any, **kwargs: Any) -> Any:
                class _Cursor:
                    def __enter__(self) -> "_Cursor":
                        return self

                    def __exit__(self, *exc: Any) -> None:
                        return None

                    def execute(self, *exec_args: Any) -> None:
                        raise RuntimeError("pg lookup failed")

                return _Cursor()

        with self.assertRaisesRegex(RuntimeError, "pg lookup failed"):
            PostgresLiveLongMemoryRepository(_RaisingConn()).has_unit_attempt(
                run_id="r1",
                unit_id="u1",
            )

        invalid_rows: tuple[tuple[str, Any], ...] = (
            ("none_row", None),
            ("empty_dict_missing_key", {}),
            ("wrong_key_dict", {"other": True}),
            ("dict_none", {"has_attempt": None}),
            ("dict_int_zero", {"has_attempt": 0}),
            ("dict_int_one", {"has_attempt": 1}),
            ("dict_empty_str", {"has_attempt": ""}),
            ("dict_str_false", {"has_attempt": "false"}),
            ("dict_str_true", {"has_attempt": "true"}),
            ("tuple_empty", ()),
            ("tuple_none", (None,)),
            ("tuple_int_zero", (0,)),
            ("tuple_int_one", (1,)),
            ("tuple_empty_str", ("",)),
            ("tuple_str_false", ("false",)),
            ("tuple_str_true", ("true",)),
            ("non_subscriptable_row", 123),
        )
        for label, fetch_value in invalid_rows:
            with self.subTest(invalid_row=label):
                with self.assertRaises(LiveLongMemoryConflict):
                    PostgresLiveLongMemoryRepository(
                        _make_row_conn(fetch_value)
                    ).has_unit_attempt(run_id="r1", unit_id="u1")

        valid_rows: tuple[tuple[str, Any, bool], ...] = (
            ("dict_true", {"has_attempt": True}, True),
            ("dict_false", {"has_attempt": False}, False),
            ("tuple_true", (True,), True),
            ("tuple_false", (False,), False),
        )
        for label, fetch_value, expected in valid_rows:
            with self.subTest(valid_row=label):
                actual = PostgresLiveLongMemoryRepository(
                    _make_row_conn(fetch_value)
                ).has_unit_attempt(run_id="r1", unit_id="u1")
                self.assertIs(actual, expected)

    def test_worker_uses_streamlined_check_after_claim_without_snapshot(self) -> None:
        for has_attempt in (False, True):
            with self.subTest(has_attempt=has_attempt):
                lease = _make_lease()
                repo = _FastAttemptRepository(
                    lease,
                    attempt_result=has_attempt,
                    snapshot_error=AssertionError("snapshot must not be called on happy path"),
                )
                extractor = _make_extractor(repo)
                captured_retry: list[Any] = []

                def _stub_organize(**kwargs: Any):
                    captured_retry.append(kwargs["retry_context"])
                    return ([], set(), set(), {})

                extractor._organize_validate_fragment = _stub_organize  # type: ignore[method-assign]

                result = extractor.preorganize_once(worker_id="worker-test")
                self.assertEqual(result["status"], "completed")
                self.assertEqual(repo.snapshot_calls, [])
                self.assertEqual(
                    [name for name, _ in repo.calls],
                    ["claim_planned_unit", "has_unit_attempt", "record_unit_result"],
                )
                self.assertEqual(
                    repo.calls[1][1],
                    (lease.plan.run_id, lease.plan.unit_id),
                )
                if has_attempt:
                    self.assertIsNotNone(captured_retry[0])
                    self.assertEqual(captured_retry[0].attempt, 2)
                    self.assertEqual(captured_retry[0].stage, "workerExecution")
                    self.assertEqual(captured_retry[0].reason, "sameUnitRecovery")
                else:
                    self.assertIsNone(captured_retry[0])

    def test_worker_failure_path_still_reads_full_snapshot(self) -> None:
        lease = _make_lease()
        repo = _FastAttemptRepository(
            lease,
            attempt_result=False,
            snapshot_payload={
                "units": [
                    {
                        "unitId": lease.plan.unit_id,
                        "extraRequestCount": 999,
                    }
                ]
            },
        )
        extractor = _make_extractor(repo)

        def _failing_organize(**kwargs: Any):
            raise RuntimeError("synthetic model error")

        extractor._organize_validate_fragment = _failing_organize  # type: ignore[method-assign]

        result = extractor.preorganize_once(worker_id="worker-test")
        self.assertNotEqual(result.get("status"), "completed")
        self.assertEqual(repo.snapshot_calls, [lease.plan.run_id])
        self.assertEqual(
            [name for name, _ in repo.calls[:2]],
            ["claim_planned_unit", "has_unit_attempt"],
        )
        self.assertIn("snapshot", [name for name, _ in repo.calls])

    def test_worker_falls_back_to_snapshot_for_legacy_repository(self) -> None:
        for has_matching_attempt in (False, True):
            with self.subTest(has_matching_attempt=has_matching_attempt):
                lease = _make_lease()
                attempts = [{"unitId": "other-unit"}]
                if has_matching_attempt:
                    attempts.append({"unitId": lease.plan.unit_id})
                repo = _LegacySnapshotOnlyRepository(
                    lease,
                    snapshot_payload={"attempts": attempts},
                )
                self.assertFalse(hasattr(repo, "has_unit_attempt"))
                extractor = _make_extractor(repo)
                captured_retry: list[Any] = []

                def _stub_organize(**kwargs: Any):
                    captured_retry.append(kwargs["retry_context"])
                    return ([], set(), set(), {})

                extractor._organize_validate_fragment = _stub_organize  # type: ignore[method-assign]

                result = extractor.preorganize_once(worker_id="worker-test")
                self.assertEqual(result["status"], "completed")
                self.assertEqual(
                    [name for name, _ in repo.calls],
                    ["claim_planned_unit", "snapshot", "record_unit_result"],
                )
                if has_matching_attempt:
                    self.assertIsNotNone(captured_retry[0])
                    self.assertEqual(captured_retry[0].reason, "sameUnitRecovery")
                else:
                    self.assertIsNone(captured_retry[0])

    def test_store_backed_falls_back_to_snapshot_for_legacy_inner_repository(self) -> None:
        lease = _make_lease()
        inner = _LegacySnapshotOnlyRepository(
            lease,
            snapshot_payload={"attempts": [{"unitId": lease.plan.unit_id}]},
        )
        store = _FakeStore(inner)
        wrapped = StoreBackedLiveLongMemoryRepository(store)
        self.assertTrue(
            wrapped.has_unit_attempt(run_id=lease.plan.run_id, unit_id=lease.plan.unit_id)
        )
        self.assertEqual(len(store.uow_calls), 1)
        self.assertEqual(inner.calls, [("snapshot", lease.plan.run_id)])

    def test_in_memory_repository_remains_compatible(self) -> None:
        repo = InMemoryLiveLongMemoryRepository()
        extractor = _make_extractor(repo)
        self.assertEqual(
            extractor.preorganize_once(worker_id="worker-test"),
            {"status": "idle", "reason": "noPlannedLiveMemoryUnit"},
        )

    def test_exception_or_non_bool_never_turns_into_false_or_calls_model(self) -> None:
        lease = _make_lease()

        class _PgDelegatingClaimRepository(_FastAttemptRepository):
            def __init__(self, row_value: Any) -> None:
                super().__init__(
                    lease,
                    snapshot_error=AssertionError("snapshot must not be called on lookup conflict"),
                )
                self._pg = PostgresLiveLongMemoryRepository(_make_row_conn(row_value))

            def has_unit_attempt(self, *, run_id: str, unit_id: str) -> Any:
                self.calls.append(("has_unit_attempt", (run_id, unit_id)))
                return self._pg.has_unit_attempt(run_id=run_id, unit_id=unit_id)

        scenarios: list[tuple[str, Any, type[Exception]]] = [
            (
                "has_unit_attempt_raises",
                _FastAttemptRepository(lease, attempt_error=RuntimeError("lookup boom")),
                RuntimeError,
            ),
            (
                "has_unit_attempt_returns_none",
                _FastAttemptRepository(lease, attempt_result=None),
                TypeError,
            ),
            (
                "has_unit_attempt_returns_int_zero",
                _FastAttemptRepository(lease, attempt_result=0),
                TypeError,
            ),
            (
                "has_unit_attempt_returns_int_one",
                _FastAttemptRepository(lease, attempt_result=1),
                TypeError,
            ),
            (
                "has_unit_attempt_returns_empty_str",
                _FastAttemptRepository(lease, attempt_result=""),
                TypeError,
            ),
            (
                "has_unit_attempt_returns_str_false",
                _FastAttemptRepository(lease, attempt_result="false"),
                TypeError,
            ),
            (
                "pg_missing_key",
                _PgDelegatingClaimRepository({}),
                LiveLongMemoryConflict,
            ),
            (
                "pg_dict_none",
                _PgDelegatingClaimRepository({"has_attempt": None}),
                LiveLongMemoryConflict,
            ),
            (
                "pg_dict_int_zero",
                _PgDelegatingClaimRepository({"has_attempt": 0}),
                LiveLongMemoryConflict,
            ),
            (
                "pg_dict_int_one",
                _PgDelegatingClaimRepository({"has_attempt": 1}),
                LiveLongMemoryConflict,
            ),
            (
                "pg_dict_empty_str",
                _PgDelegatingClaimRepository({"has_attempt": ""}),
                LiveLongMemoryConflict,
            ),
            (
                "pg_dict_str_false",
                _PgDelegatingClaimRepository({"has_attempt": "false"}),
                LiveLongMemoryConflict,
            ),
            (
                "pg_none_row",
                _PgDelegatingClaimRepository(None),
                LiveLongMemoryConflict,
            ),
            (
                "legacy_snapshot_raises",
                _LegacySnapshotOnlyRepository(
                    lease,
                    snapshot_payload=None,
                    snapshot_error=RuntimeError("snapshot boom"),
                ),
                RuntimeError,
            ),
        ]
        for scenario, repo, expected_exc in scenarios:
            with self.subTest(scenario=scenario):
                extractor = _make_extractor(repo)
                model_calls = 0

                def _fail_if_called(**kwargs: Any):
                    nonlocal model_calls
                    model_calls += 1
                    raise AssertionError("model must not be requested after lookup error")

                extractor._organize_validate_fragment = _fail_if_called  # type: ignore[method-assign]

                with self.assertRaises(expected_exc):
                    extractor.preorganize_once(worker_id="worker-test")
                self.assertEqual(model_calls, 0)
                if isinstance(repo, _FastAttemptRepository):
                    self.assertEqual(repo.results, [])
                    self.assertEqual(repo.failures, [])
                    self.assertEqual(repo.snapshot_calls, [])

    def test_store_backed_propagates_exception_and_rejects_non_bool(self) -> None:
        lease = _make_lease()
        raising_store = _FakeStore(
            _FastAttemptRepository(lease, attempt_error=RuntimeError("inner boom"))
        )
        with self.assertRaisesRegex(RuntimeError, "inner boom"):
            StoreBackedLiveLongMemoryRepository(raising_store).has_unit_attempt(
                run_id=lease.plan.run_id,
                unit_id=lease.plan.unit_id,
            )

        conflict_store = _FakeStore(
            PostgresLiveLongMemoryRepository(_make_row_conn({}))
        )
        with self.assertRaises(LiveLongMemoryConflict):
            StoreBackedLiveLongMemoryRepository(conflict_store).has_unit_attempt(
                run_id=lease.plan.run_id,
                unit_id=lease.plan.unit_id,
            )

        for bad_value in (None, 0, 1, "", "false"):
            with self.subTest(bad_value=repr(bad_value)):
                bad_store = _FakeStore(
                    _FastAttemptRepository(lease, attempt_result=bad_value)
                )
                with self.assertRaises(TypeError):
                    StoreBackedLiveLongMemoryRepository(bad_store).has_unit_attempt(
                        run_id=lease.plan.run_id,
                        unit_id=lease.plan.unit_id,
                    )


if __name__ == "__main__":
    unittest.main()
