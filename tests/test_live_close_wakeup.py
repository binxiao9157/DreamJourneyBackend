"""Unit tests for bounded idle Live close/repair wakeup in the worker loop."""

from __future__ import annotations

from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from app.async_effects import owner_truth_candidate_extraction_worker as worker_module
from app.services.owner_truth_live_recovery import (
    LiveRecoveryConflict,
    PROTOCOL,
    PostgresLiveRecoveryRepository,
)


def _idle_payload(
    *,
    live_preorganization: dict | None = None,
    include_live_preorganization: bool = True,
) -> dict:
    payload: dict = {
        "mode": "run",
        "status": "idle",
        "reason": "noEligibleCandidateExtractionJob",
        "workerId": "test-worker",
    }
    if include_live_preorganization:
        payload["livePreorganization"] = (
            dict(live_preorganization)
            if live_preorganization is not None
            else {"status": "idle", "reason": "noPlannedLiveMemoryUnit"}
        )
    return payload


def _preorganization_completed_payload() -> dict:
    preorganization = {
        "status": "completed",
        "reason": "liveMemoryUnitPreorganized",
        "atomCount": 1,
        "unitId": "unit-1",
    }
    return {
        "mode": "run",
        "status": "completed",
        "reason": "liveMemoryUnitPreorganized",
        "workerId": "test-worker",
        "livePreorganization": preorganization,
    }


class _FakeClock:
    def __init__(self, start: float = 100.0, *, advance_on_sleep: bool = True) -> None:
        self.now = start
        self.advance_on_sleep = advance_on_sleep
        self.sleep_calls: list[float] = []
        self.on_sleep = None

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleep_calls.append(seconds)
        if self.on_sleep is not None:
            self.on_sleep(seconds)
        if self.advance_on_sleep:
            self.now += seconds


class _FakeDrainController:
    def __init__(self) -> None:
        self.stop_requested = False
        self.installed = False
        self.restored = False

    def install(self) -> None:
        self.installed = True

    def restore(self) -> None:
        self.restored = True


class _FakeUnitOfWork:
    def __init__(self, store: "_FakeStore") -> None:
        self._store = store

    def __enter__(self) -> "_FakeUnitOfWork":
        self._store.uow_entries += 1
        self._store.active_uow += 1
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self._store.active_uow -= 1
        if exc_type is not None:
            self._store.uow_rollbacks += 1
        return False


class _FakeRecoveryRepo:
    def __init__(self, probe_fn) -> None:
        self._probe_fn = probe_fn

    def has_due_ready_recovery(
        self,
        *,
        now=None,
        lookback_seconds: float = 5.0,
        limit: int = 16,
        statement_timeout_ms: int = 150,
    ):
        return self._probe_fn(
            now=now,
            lookback_seconds=lookback_seconds,
            limit=limit,
            statement_timeout_ms=statement_timeout_ms,
        )


class _FakeStore:
    def __init__(self, probe_fn=None, *, include_repo: bool = True, repo_override=None) -> None:
        self.uow_entries = 0
        self.active_uow = 0
        self.uow_rollbacks = 0
        self.probe_calls: list[dict] = []
        self._probe_fn = probe_fn or (lambda **kwargs: False)
        self._include_repo = include_repo
        self._repo_override = repo_override
        if include_repo:
            self.owner_truth_live_recovery_repository = self._get_repo

    def request_unit_of_work(self, *, correlation_id: str, command_id: str) -> _FakeUnitOfWork:
        return _FakeUnitOfWork(self)

    def _get_repo(self):
        if self._repo_override is not None:
            return self._repo_override
        return _FakeRecoveryRepo(self._record_and_probe)

    def _record_and_probe(self, **kwargs):
        self.probe_calls.append(dict(kwargs))
        return self._probe_fn(**kwargs)


class _FakeWorker:
    def __init__(self, payloads, *, clock: _FakeClock, drain: _FakeDrainController) -> None:
        self._payloads = list(payloads)
        self._clock = clock
        self._drain = drain
        self.call_times: list[float] = []
        self.on_call = None

    def run_once(self) -> dict:
        index = len(self.call_times)
        self.call_times.append(self._clock.now)
        if self.on_call is not None:
            self.on_call(index)
        if index >= len(self._payloads):
            self._drain.stop_requested = True
            return _idle_payload()
        payload = self._payloads[index]
        if callable(payload):
            return payload()
        return payload


def _run_main(
    *,
    argv: list[str],
    payloads: list,
    clock: _FakeClock,
    store: _FakeStore,
    drain: _FakeDrainController | None = None,
    live_recovery_enabled: bool = True,
    worker_poll_seconds: float = 2.0,
    on_worker_call=None,
) -> tuple[int, list[dict], _FakeWorker, _FakeDrainController]:
    drain = drain or _FakeDrainController()
    settings = SimpleNamespace(
        owner_truth_worker_poll_seconds=worker_poll_seconds,
        owner_truth_live_recovery_enabled=live_recovery_enabled,
    )
    worker = _FakeWorker(payloads, clock=clock, drain=drain)
    worker.on_call = on_worker_call
    stdout = io.StringIO()
    with (
        patch.object(worker_module.Settings, "from_env", return_value=settings),
        patch.object(worker_module, "make_store", return_value=store),
        patch.object(worker_module, "open_store", return_value=None),
        patch.object(worker_module, "close_store", return_value=None),
        patch.object(worker_module, "WorkerDrainController", return_value=drain),
        patch.object(
            worker_module,
            "OwnerTruthCandidateExtractionWorkerRuntime",
            return_value=worker,
        ),
        patch.object(worker_module, "monotonic", side_effect=clock.monotonic),
        patch.object(worker_module, "sleep", side_effect=clock.sleep),
        redirect_stdout(stdout),
    ):
        rc = worker_module.main(argv)
    lines = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
    return rc, lines, worker, drain


class _FakePgCursor:
    def __init__(self, conn: "_FakePgConnection") -> None:
        self._conn = conn

    def __enter__(self) -> "_FakePgCursor":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False

    def execute(self, sql: str, params=None) -> None:
        self._conn.statements.append((sql, params))
        if self._conn.raise_on_statement_index == len(self._conn.statements) - 1:
            raise self._conn.error_to_raise

    def fetchone(self):
        return self._conn.results.pop(0) if self._conn.results else None


class _FakePgTransaction:
    def __init__(self, conn: "_FakePgConnection") -> None:
        self._conn = conn

    def __enter__(self) -> "_FakePgTransaction":
        self._conn.tx_entries += 1
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self._conn.tx_exits += 1
        if exc_type is not None:
            self._conn.tx_exited_with_error = True
        return False


class _FakePgConnection:
    def __init__(self, results: list, *, raise_on_statement_index: int | None = None, error=None) -> None:
        self.results = list(results)
        self.statements: list[tuple[str, object]] = []
        self.tx_entries = 0
        self.tx_exits = 0
        self.tx_exited_with_error = False
        self.raise_on_statement_index = raise_on_statement_index
        self.error_to_raise = error or RuntimeError("QueryCanceled")

    def cursor(self, row_factory=None) -> _FakePgCursor:
        return _FakePgCursor(self)

    def transaction(self) -> _FakePgTransaction:
        return _FakePgTransaction(self)


class TestLiveCloseWakeup(unittest.TestCase):
    def test_legacy_path_without_repo_sleeps_full_poll_when_close_becomes_ready(self) -> None:
        clock = _FakeClock(start=100.0)
        store = _FakeStore(include_repo=False)
        drain = _FakeDrainController()

        def on_call(index: int) -> None:
            if index == 1:
                drain.stop_requested = True

        rc, lines, worker, _ = _run_main(
            argv=["--loop", "--poll-seconds", "2"],
            payloads=[_idle_payload(), _idle_payload()],
            clock=clock,
            store=store,
            drain=drain,
            on_worker_call=on_call,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(worker.call_times, [100.0, 102.0])
        self.assertEqual(clock.sleep_calls, [2.0])
        self.assertEqual(store.probe_calls, [])
        self.assertEqual(lines[-1]["status"], "drained")

    def test_new_main_wakes_early_when_close_becomes_ready_after_idle_scan(self) -> None:
        clock = _FakeClock(start=100.0)
        drain = _FakeDrainController()
        active_uow_during_sleep: list[int] = []

        def probe_fn(**kwargs) -> bool:
            return clock.now >= 100.01

        store = _FakeStore(probe_fn=probe_fn)
        clock.on_sleep = lambda _s: active_uow_during_sleep.append(store.active_uow)

        def on_call(index: int) -> None:
            if index == 1:
                drain.stop_requested = True

        rc, lines, worker, _ = _run_main(
            argv=["--loop", "--poll-seconds", "2"],
            payloads=[_idle_payload(), _idle_payload()],
            clock=clock,
            store=store,
            drain=drain,
            on_worker_call=on_call,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(worker.call_times, [100.0, 100.25])
        self.assertEqual(clock.sleep_calls, [0.25])
        self.assertEqual(active_uow_during_sleep, [0])
        self.assertEqual(store.active_uow, 0)
        self.assertEqual(len(store.probe_calls), 1)
        self.assertEqual(
            store.probe_calls[0]["lookback_seconds"],
            worker_module._LIVE_CLOSE_WAKEUP_LOOKBACK_SECONDS,
        )
        self.assertEqual(
            store.probe_calls[0]["statement_timeout_ms"],
            worker_module._LIVE_CLOSE_WAKEUP_STATEMENT_TIMEOUT_MS,
        )
        self.assertEqual(lines[-1]["reason"], "workerShutdownRequested")

    def test_idle_cost_cap_for_two_second_and_ten_second_polls(self) -> None:
        for poll_str, expected_sleeps in (
            ("2", [0.25, 0.5, 0.5, 0.75]),
            ("10", [0.25, 0.5, 0.5, 8.75]),
        ):
            with self.subTest(poll_seconds=poll_str):
                clock = _FakeClock(start=100.0)
                drain = _FakeDrainController()
                active_uow_during_sleep: list[int] = []
                store = _FakeStore(probe_fn=lambda **kwargs: False)
                clock.on_sleep = lambda _s, st=store, rec=active_uow_during_sleep: rec.append(
                    st.active_uow
                )

                def on_call(index: int, d=drain) -> None:
                    if index == 1:
                        d.stop_requested = True

                rc, _, worker, _ = _run_main(
                    argv=["--loop", "--poll-seconds", poll_str],
                    payloads=[_idle_payload(), _idle_payload()],
                    clock=clock,
                    store=store,
                    drain=drain,
                    on_worker_call=on_call,
                )
                self.assertEqual(rc, 0)
                self.assertEqual(clock.sleep_calls, expected_sleeps)
                self.assertAlmostEqual(sum(clock.sleep_calls), float(poll_str), places=9)
                self.assertEqual(len(store.probe_calls), 3)
                self.assertEqual(worker.call_times, [100.0, 100.0 + float(poll_str)])
                self.assertTrue(all(count == 0 for count in active_uow_during_sleep))

    def test_wakeup_cooldown_limits_repeated_early_wakeups(self) -> None:
        clock = _FakeClock(start=100.0)
        drain = _FakeDrainController()
        probe_times: list[float] = []

        def probe_fn(**kwargs) -> bool:
            probe_times.append(clock.now)
            return True

        store = _FakeStore(probe_fn=probe_fn)

        def on_call(index: int) -> None:
            if index == 3:
                drain.stop_requested = True

        rc, _, worker, _ = _run_main(
            argv=["--loop", "--poll-seconds", "2"],
            payloads=[_idle_payload()] * 4,
            clock=clock,
            store=store,
            drain=drain,
            on_worker_call=on_call,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(worker.call_times, [100.0, 100.25, 102.25, 102.5])
        self.assertEqual(probe_times, [100.25, 102.5])
        self.assertEqual(clock.sleep_calls, [0.25, 2.0, 0.25])

    def test_slow_probe_subtracts_elapsed_time_without_extra_sleep(self) -> None:
        clock = _FakeClock(start=100.0)
        drain = _FakeDrainController()

        def probe_fn(**kwargs) -> bool:
            clock.now += 0.1
            return False

        store = _FakeStore(probe_fn=probe_fn)

        def on_call(index: int) -> None:
            if index == 1:
                drain.stop_requested = True

        rc, _, worker, _ = _run_main(
            argv=["--loop", "--poll-seconds", "2"],
            payloads=[_idle_payload(), _idle_payload()],
            clock=clock,
            store=store,
            drain=drain,
            on_worker_call=on_call,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(len(store.probe_calls), 3)
        self.assertEqual([round(v, 6) for v in clock.sleep_calls], [0.25, 0.5, 0.5, 0.45])
        self.assertAlmostEqual(worker.call_times[1] - worker.call_times[0], 2.0, places=9)

    def test_very_slow_probe_triggers_backoff_and_keeps_total_window(self) -> None:
        clock = _FakeClock(start=100.0)
        drain = _FakeDrainController()
        probe_times: list[float] = []

        def probe_fn(**kwargs) -> bool:
            probe_times.append(clock.now)
            clock.now += 0.2
            return False

        store = _FakeStore(probe_fn=probe_fn)

        def on_call(index: int) -> None:
            if index == 2:
                drain.stop_requested = True

        rc, _, worker, _ = _run_main(
            argv=["--loop", "--poll-seconds", "2"],
            payloads=[_idle_payload()] * 3,
            clock=clock,
            store=store,
            drain=drain,
            on_worker_call=on_call,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(probe_times, [100.25])
        self.assertEqual([round(v, 6) for v in clock.sleep_calls], [0.25, 1.55, 2.0])
        self.assertEqual([round(v, 6) for v in worker.call_times], [100.0, 102.0, 104.0])

    def test_probe_exception_falls_back_to_remaining_sleep_and_recovers_after_backoff(self) -> None:
        clock = _FakeClock(start=100.0)
        drain = _FakeDrainController()
        calls: list[float] = []
        active_uow_during_sleep: list[int] = []

        def probe_fn(**kwargs) -> bool:
            calls.append(clock.now)
            if len(calls) == 1:
                clock.now += 0.1
                raise RuntimeError("statement timeout")
            return True

        store = _FakeStore(probe_fn=probe_fn)
        clock.on_sleep = lambda _s: active_uow_during_sleep.append(store.active_uow)

        def on_call(index: int) -> None:
            if index == 2:
                clock.now = 110.5
            elif index == 3:
                drain.stop_requested = True

        rc, _, worker, _ = _run_main(
            argv=["--loop", "--poll-seconds", "2"],
            payloads=[_idle_payload()] * 4,
            clock=clock,
            store=store,
            drain=drain,
            on_worker_call=on_call,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(store.uow_rollbacks, 1)
        self.assertEqual(store.active_uow, 0)
        self.assertTrue(all(count == 0 for count in active_uow_during_sleep))
        self.assertEqual(calls, [100.25, 110.75])
        self.assertEqual([round(v, 6) for v in clock.sleep_calls], [0.25, 1.65, 2.0, 0.25])
        self.assertEqual([round(v, 6) for v in worker.call_times], [100.0, 102.0, 104.0, 110.75])

    def test_non_bool_truthy_probe_result_does_not_wake_early(self) -> None:
        clock = _FakeClock(start=100.0)
        drain = _FakeDrainController()
        store = _FakeStore(probe_fn=lambda **kwargs: 1)

        def on_call(index: int) -> None:
            if index == 1:
                drain.stop_requested = True

        rc, _, worker, _ = _run_main(
            argv=["--loop", "--poll-seconds", "2"],
            payloads=[_idle_payload(), _idle_payload()],
            clock=clock,
            store=store,
            drain=drain,
            on_worker_call=on_call,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(worker.call_times, [100.0, 102.0])
        self.assertEqual(clock.sleep_calls, [0.25, 0.5, 0.5, 0.75])

    def test_missing_probe_method_disables_future_probing(self) -> None:
        clock = _FakeClock(start=100.0)
        drain = _FakeDrainController()
        store = _FakeStore(repo_override=object())

        def on_call(index: int) -> None:
            if index == 2:
                drain.stop_requested = True

        rc, _, _, _ = _run_main(
            argv=["--loop", "--poll-seconds", "2"],
            payloads=[_idle_payload()] * 3,
            clock=clock,
            store=store,
            drain=drain,
            on_worker_call=on_call,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(store.uow_entries, 1)
        self.assertEqual(clock.sleep_calls, [0.25, 1.75, 2.0])

    def test_switches_and_non_idle_paths_never_probe(self) -> None:
        cases = [
            ("recovery_disabled", ["--loop", "--poll-seconds", "2"], _idle_payload(), False, [2.0]),
            ("small_poll", ["--loop", "--poll-seconds", "0.5"], _idle_payload(), True, [0.5]),
            (
                "normal_job_completed",
                ["--loop", "--poll-seconds", "2"],
                {
                    "mode": "run",
                    "status": "completed",
                    "reason": "candidateExtractionProposalsPersisted",
                    "jobId": "job-1",
                    "operationId": "op-1",
                    "attempt": 1,
                    "jobType": "ownerTruth.source.created",
                },
                True,
                [2.0],
            ),
            (
                "retry_wait",
                ["--loop", "--poll-seconds", "2"],
                {
                    "mode": "run",
                    "status": "retryWait",
                    "reason": "candidateExtraction.providerRequest.timeout",
                    "livePreorganization": {"status": "retryWait", "reason": "timeout"},
                },
                True,
                [2.0],
            ),
            (
                "preorganization_failed",
                ["--loop", "--poll-seconds", "2"],
                _idle_payload(live_preorganization={"status": "failed", "reason": "boom"}),
                True,
                [2.0],
            ),
            (
                "preorganization_not_configured",
                ["--loop", "--poll-seconds", "2"],
                _idle_payload(
                    live_preorganization={
                        "status": "idle",
                        "reason": "livePreorganizationNotConfigured",
                    }
                ),
                True,
                [2.0],
            ),
            (
                "legacy_bare_idle",
                ["--loop", "--poll-seconds", "2"],
                _idle_payload(include_live_preorganization=False),
                True,
                [2.0],
            ),
        ]
        for name, argv, payload, enabled, expected_sleeps in cases:
            with self.subTest(case=name):
                clock = _FakeClock(start=100.0)
                drain = _FakeDrainController()
                store = _FakeStore(probe_fn=lambda **kwargs: True)

                def on_call(index: int, d=drain) -> None:
                    if index == 1:
                        d.stop_requested = True

                rc, _, _, _ = _run_main(
                    argv=argv,
                    payloads=[payload, _idle_payload()],
                    clock=clock,
                    store=store,
                    drain=drain,
                    live_recovery_enabled=enabled,
                    on_worker_call=on_call,
                )
                self.assertEqual(rc, 0)
                self.assertEqual(store.probe_calls, [])
                self.assertEqual(clock.sleep_calls, expected_sleeps)

        clock = _FakeClock(start=100.0)
        store = _FakeStore(probe_fn=lambda **kwargs: True)
        rc, _, worker, _ = _run_main(
            argv=["--once", "--poll-seconds", "2"],
            payloads=[_idle_payload()],
            clock=clock,
            store=store,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(len(worker.call_times), 1)
        self.assertEqual(clock.sleep_calls, [])
        self.assertEqual(store.probe_calls, [])

    def test_followup_after_preorganization_preserved_and_backoff_skips_probe(self) -> None:
        clock = _FakeClock(start=100.0)
        drain = _FakeDrainController()
        probe_times: list[float] = []

        def probe_fn(**kwargs) -> bool:
            probe_times.append(clock.now)
            return True

        store = _FakeStore(probe_fn=probe_fn)

        def on_call(index: int) -> None:
            if index == 3:
                drain.stop_requested = True

        rc, _, worker, _ = _run_main(
            argv=["--loop", "--poll-seconds", "2"],
            payloads=[
                _preorganization_completed_payload(),
                _idle_payload(),
                _idle_payload(),
                _idle_payload(),
            ],
            clock=clock,
            store=store,
            drain=drain,
            on_worker_call=on_call,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(worker.call_times, [100.0, 100.0, 102.0, 102.25])
        self.assertEqual(clock.sleep_calls, [2.0, 0.25])
        self.assertEqual(probe_times, [102.25])

    def test_noop_fake_sleep_without_advancing_monotonic_terminates_boundedly(self) -> None:
        clock = _FakeClock(start=100.0, advance_on_sleep=False)
        drain = _FakeDrainController()
        store = _FakeStore(probe_fn=lambda **kwargs: False)

        def on_call(index: int) -> None:
            if index == 1:
                drain.stop_requested = True

        rc, _, _, _ = _run_main(
            argv=["--loop", "--poll-seconds", "2"],
            payloads=[_idle_payload(), _idle_payload()],
            clock=clock,
            store=store,
            drain=drain,
            on_worker_call=on_call,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(clock.sleep_calls, [0.25, 0.5, 0.5, 0.75])
        self.assertEqual(len(store.probe_calls), 3)

    def test_shutdown_during_sleep_or_probe_exits_without_extra_run_once(self) -> None:
        with self.subTest(point="during_first_sleep"):
            clock = _FakeClock(start=100.0)
            drain = _FakeDrainController()
            store = _FakeStore(probe_fn=lambda **kwargs: True)

            def on_sleep(_seconds: float) -> None:
                drain.stop_requested = True

            clock.on_sleep = on_sleep
            rc, lines, worker, _ = _run_main(
                argv=["--loop", "--poll-seconds", "2"],
                payloads=[_idle_payload(), _idle_payload()],
                clock=clock,
                store=store,
                drain=drain,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(len(worker.call_times), 1)
            self.assertEqual(store.probe_calls, [])
            self.assertEqual(clock.sleep_calls, [0.25])
            self.assertEqual(lines[-1]["status"], "drained")

        with self.subTest(point="during_probe"):
            clock = _FakeClock(start=100.0)
            drain = _FakeDrainController()

            def probe_fn(**kwargs) -> bool:
                drain.stop_requested = True
                return False

            store = _FakeStore(probe_fn=probe_fn)
            rc, lines, worker, _ = _run_main(
                argv=["--loop", "--poll-seconds", "2"],
                payloads=[_idle_payload(), _idle_payload()],
                clock=clock,
                store=store,
                drain=drain,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(len(worker.call_times), 1)
            self.assertEqual(len(store.probe_calls), 1)
            self.assertEqual(clock.sleep_calls, [0.25])
            self.assertEqual(lines[-1]["status"], "drained")

    def test_repository_has_due_ready_recovery_validates_inputs_and_scopes_timeout(self) -> None:
        now = datetime(2026, 12, 22, 1, 0, 0, tzinfo=timezone.utc)
        conn = _FakePgConnection([])
        repo = PostgresLiveRecoveryRepository(conn)

        with self.assertRaises(LiveRecoveryConflict):
            repo.has_due_ready_recovery(now=datetime(2026, 12, 22, 1, 0, 0))
        for bad_lookback in (0, -1, 61, float("nan"), float("inf"), True):
            with self.assertRaises(LiveRecoveryConflict):
                repo.has_due_ready_recovery(now=now, lookback_seconds=bad_lookback)
        for bad_limit in (0, 33, True, 1.5):
            with self.assertRaises(LiveRecoveryConflict):
                repo.has_due_ready_recovery(now=now, limit=bad_limit)
        for bad_timeout in (0, 5001, True, 150.5):
            with self.assertRaises(LiveRecoveryConflict):
                repo.has_due_ready_recovery(now=now, statement_timeout_ms=bad_timeout)

        conn = _FakePgConnection([{"previous_timeout": "5s"}, {"?column?": 1}])
        repo = PostgresLiveRecoveryRepository(conn)
        result = repo.has_due_ready_recovery(
            now=now, lookback_seconds=5.0, limit=16, statement_timeout_ms=150
        )
        self.assertIs(result, True)
        self.assertEqual(conn.tx_entries, 1)
        self.assertEqual(conn.tx_exits, 1)
        self.assertFalse(conn.tx_exited_with_error)
        self.assertEqual(len(conn.statements), 4)
        self.assertIn("current_setting('statement_timeout')", conn.statements[0][0])
        self.assertEqual(conn.statements[1][1], ("150ms",))
        probe_sql, probe_params = conn.statements[2]
        self.assertEqual(probe_params, (now - timedelta(seconds=5.0), now, PROTOCOL, 16))
        self.assertIn("r.next_scan_at >= %s", probe_sql)
        self.assertIn("r.next_scan_at <= %s", probe_sql)
        self.assertIn("r.publication_authorization IS NOT NULL", probe_sql)
        self.assertIn("ownerTruthCandidateReview", probe_sql)
        self.assertIn("owner_truth.vaults", probe_sql)
        self.assertIn("owner_truth.interview_sessions", probe_sql)
        self.assertIn("pendingSnapshot", probe_sql)
        self.assertIn("finalSequence", probe_sql)
        self.assertIn("jsonb_object_keys", probe_sql)
        self.assertIn("ORDER BY r.next_scan_at DESC, r.session_id DESC", probe_sql)
        self.assertIn("LIMIT %s", probe_sql)
        self.assertIn("LIMIT 1", probe_sql)
        self.assertNotIn("FOR UPDATE", probe_sql)
        self.assertNotIn("conversation_messages", probe_sql)
        self.assertEqual(conn.statements[3][1], ("5s",))

        err_conn = _FakePgConnection(
            [{"previous_timeout": "5s"}],
            raise_on_statement_index=2,
            error=RuntimeError("QueryCanceled"),
        )
        err_repo = PostgresLiveRecoveryRepository(err_conn)
        with self.assertRaisesRegex(RuntimeError, "QueryCanceled"):
            err_repo.has_due_ready_recovery(now=now)
        self.assertTrue(err_conn.tx_exited_with_error)
        self.assertEqual(len(err_conn.statements), 3)


if __name__ == "__main__":
    unittest.main()
