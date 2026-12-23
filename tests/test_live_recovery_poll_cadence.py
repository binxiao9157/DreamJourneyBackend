"""Focused unittest suite for bounded live-recovery poll cadence in worker main().

Directly exercises the production ``main()`` loop, including runs backed by the
real ``OwnerTruthCandidateExtractionWorkerRuntime.run_once()``,
``_preorganize_live_unit_once()``, ``_claim_next()``, and ``_payload()`` with a
controlled store, controlled preorganizer, and fake monotonic clock.

Note on scope: the close-between-scan-and-preorganize-completion scenario shows
the opportunity to eliminate up to one ``poll_seconds`` wait after an unclaimed
live unit preorganization. It does not prove causality for any historical live
incident.
"""

from __future__ import annotations

from contextlib import contextmanager, redirect_stdout
from hashlib import sha256
import io
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from app.async_effects import owner_truth_candidate_extraction_worker as worker_module
from app.async_effects import owner_truth_live_private_themes as private_themes_module
from app.async_effects.consumer_repository import InMemoryAsyncEffectConsumerRepository
from app.async_effects.contracts import AsyncEffectIntent, AsyncEffectTarget
from app.async_effects.dead_letter_repository import InMemoryAsyncEffectDeadLetterRepository
from app.async_effects.lease_repository import InMemoryAsyncEffectLeaseRepository
from app.async_effects.target_admission import (
    InMemoryOwnerTruthSourceTargetAdmissionRepository,
)
from app.core.config import Settings
from app.services import owner_truth_live_recovery as live_recovery_module
from app.services.owner_truth_candidate_extraction import (
    InMemoryOwnerTruthCandidateExtractionRepository,
    OwnerTruthCandidateExtractionInput,
)
from app.services.owner_truth_live_long_memory import InMemoryLiveLongMemoryRepository


def _digest(value: str) -> str:
    return sha256(value.encode("utf-8")).hexdigest()


class _FakeMonotonicClock:
    def __init__(self, start: float = 0.0) -> None:
        self.now = float(start)
        self.sleeps: list[float] = []

    def advance(self, seconds: float) -> float:
        self.now = round(self.now + float(seconds), 6)
        return self.now

    def sleep(self, seconds: float) -> None:
        duration = float(seconds)
        self.sleeps.append(duration)
        self.advance(duration)


class _FakeDrainController:
    def __init__(self) -> None:
        self.stop_requested = False
        self.installed = False
        self.restored = False

    def install(self) -> None:
        self.installed = True

    def restore(self) -> None:
        self.restored = True


class _SourceInputRepository:
    def __init__(
        self,
        *,
        source_text: str,
        source_metadata: dict[str, object] | None = None,
    ) -> None:
        self._source_text = source_text
        self._source_content_hash = _digest(source_text)
        self._source_metadata = source_metadata or {}

    def read_for_candidate_extraction(
        self,
        _intent: AsyncEffectIntent,
    ) -> OwnerTruthCandidateExtractionInput:
        return OwnerTruthCandidateExtractionInput(
            source_content_hash=self._source_content_hash,
            source_text=self._source_text,
            source_metadata=self._source_metadata,
        )


class _ControlledLeaseRepository:
    """Wrap the in-memory lease repo so recovery tests control claimability."""

    def __init__(self) -> None:
        self._inner = InMemoryAsyncEffectLeaseRepository()
        self.job_ready = False
        self.claim_calls: list[dict[str, object]] = []

    def seed(self, intent: AsyncEffectIntent) -> None:
        self._inner.seed(intent)

    def claim_next(
        self,
        *,
        worker_id: str,
        lease_seconds: int,
        supported_job_types=None,
        require_live_run_ready: bool = False,
    ):
        self.claim_calls.append(
            {
                "worker_id": worker_id,
                "lease_seconds": lease_seconds,
                "supported_job_types": list(supported_job_types or ()),
                "require_live_run_ready": require_live_run_ready,
            }
        )
        if not self.job_ready:
            return None
        self.job_ready = False
        return self._inner.claim_next(
            worker_id=worker_id,
            lease_seconds=lease_seconds,
            supported_job_types=supported_job_types,
            require_live_run_ready=False,
        )

    def __getattr__(self, name: str):
        return getattr(self._inner, name)


class _ControlledRecoveryRepository:
    def __init__(self, on_scan) -> None:
        self._on_scan = on_scan

    def scan(self):
        return self._on_scan()


class _ControlledStore:
    def __init__(
        self,
        *,
        on_scan,
        vault_id: str = "vault-cadence-test",
        owner_subject_id: str = "owner-cadence-test",
        source_id: str | None = None,
        source_text: str = "Ordinary owner-authored test source.",
    ) -> None:
        self.lease_repository = _ControlledLeaseRepository()
        self.consumer_repository = InMemoryAsyncEffectConsumerRepository()
        self.dead_letter_repository = InMemoryAsyncEffectDeadLetterRepository()
        self.admission_repository = InMemoryOwnerTruthSourceTargetAdmissionRepository()
        self.input_repository = _SourceInputRepository(source_text=source_text)
        self.candidate_repository = InMemoryOwnerTruthCandidateExtractionRepository()
        self.live_long_memory_repository = InMemoryLiveLongMemoryRepository()
        self.recovery_repository = _ControlledRecoveryRepository(on_scan)
        self.business_message_projection_enabled = False
        self.uow_calls: list[dict[str, object]] = []
        self.source_id = source_id or str(uuid4())
        self.admission_repository.seed_vault(
            vault_id=vault_id,
            owner_subject_id=owner_subject_id,
            authority_epoch=7,
            status="active",
        )
        self.admission_repository.seed_source(
            vault_id=vault_id,
            source_id=self.source_id,
            owner_subject_id=owner_subject_id,
            authority_epoch=7,
            source_version=1,
            state="active",
            candidate_extraction_allowed=True,
        )

    def readiness_probe(self):
        return {"status": "ready"}

    @contextmanager
    def request_unit_of_work(self, **kwargs):
        self.uow_calls.append(dict(kwargs))
        yield self

    def async_effect_lease_repository(self):
        return self.lease_repository

    def async_effect_consumer_repository(self):
        return self.consumer_repository

    def async_effect_dead_letter_repository(self):
        return self.dead_letter_repository

    def owner_truth_source_target_admission_repository(self):
        return self.admission_repository

    def owner_truth_candidate_extraction_input_repository(self):
        return self.input_repository

    def owner_truth_candidate_extraction_repository(self):
        return self.candidate_repository

    def owner_truth_live_long_memory_repository(self):
        return self.live_long_memory_repository

    def owner_truth_live_recovery_repository(self):
        return self.recovery_repository


class _ControlledPreorganizer:
    def __init__(self, handler) -> None:
        self._handler = handler
        self.calls: list[dict[str, object]] = []

    def preorganize_once(self, *, worker_id: str, lease_seconds: int = 90):
        self.calls.append({"worker_id": worker_id, "lease_seconds": lease_seconds})
        return self._handler(len(self.calls), worker_id=worker_id, lease_seconds=lease_seconds)


class _StubRunner:
    def __init__(self, handler) -> None:
        self._handler = handler

    def run_once(self):
        return self._handler()


class _FakeLoopWorker:
    def __init__(self, handler) -> None:
        self._handler = handler
        self.calls = 0

    def run_once(self):
        self.calls += 1
        return self._handler(self.calls)


def _live_unit_completed_payload(
    *,
    worker_id: str = "cadence-test-worker",
    atom_count: int = 1,
    unit_id: str = "unit-1",
    private_theme_draft: dict[str, object] | None = None,
) -> dict[str, object]:
    live_preorganization: dict[str, object] = {
        "status": "completed",
        "reason": "liveMemoryUnitPreorganized",
        "atomCount": atom_count,
        "unitId": unit_id,
    }
    if private_theme_draft is not None:
        live_preorganization["privateThemeDraft"] = private_theme_draft
    return {
        "mode": "run",
        "status": "completed",
        "reason": "liveMemoryUnitPreorganized",
        "workerId": worker_id,
        "livePreorganization": live_preorganization,
    }


def _idle_payload(
    *,
    worker_id: str = "cadence-test-worker",
    reason: str = "noEligibleCandidateExtractionJob",
) -> dict[str, object]:
    return {
        "mode": "run",
        "status": "idle",
        "reason": reason,
        "workerId": worker_id,
        "livePreorganization": {
            "status": "idle",
            "reason": "noPlannedLiveMemoryUnit",
        },
    }


def _parse_stdout_json_lines(raw: str) -> list[dict[str, object]]:
    return [json.loads(line) for line in raw.splitlines() if line.strip()]


class LiveRecoveryPollCadenceRealRunOnceTests(unittest.TestCase):
    def _settings(self, *, poll_seconds: float = 2.0, recovery_enabled: bool = True) -> Settings:
        return Settings(
            async_effect_v1_enabled=True,
            async_effect_worker_enabled=True,
            owner_truth_candidate_extraction_worker_enabled=True,
            owner_truth_live_recovery_enabled=recovery_enabled,
            owner_truth_live_long_memory_pipeline_enabled=True,
            owner_truth_worker_poll_seconds=poll_seconds,
        )

    def _run_real_worker_scenario(
        self,
        *,
        use_patched_main: bool,
        poll_seconds: float = 2.0,
        close_delay: float = 0.5,
        preorganize_duration: float = 3.255,
    ) -> dict[str, object]:
        clock = _FakeMonotonicClock(start=0.0)
        drain = _FakeDrainController()
        state = {
            "close_received": False,
            "frozen": False,
            "frozen_at": None,
            "scan_times": [],
            "preorg_times": [],
            "scheduled_count": 0,
            "opened": 0,
            "closed": 0,
        }

        def on_scan():
            state["scan_times"].append(clock.now)
            if state["close_received"] and not state["frozen"]:
                state["frozen"] = True
                state["frozen_at"] = clock.now
            return []

        def on_schedule():
            if state["frozen"] and state["scheduled_count"] == 0:
                state["scheduled_count"] += 1
                return {
                    "status": "scheduled",
                    "snapshotId": "snap-1",
                    "sourceId": "source-1",
                    "jobType": "ownerTruth.live.recoverySnapshot",
                }
            return {"status": "idle"}

        def on_preorganize(call_index: int, **_kwargs):
            state["preorg_times"].append(("start", call_index, clock.now))
            if call_index == 1:
                clock.advance(close_delay)
                state["close_received"] = True
                clock.advance(preorganize_duration - close_delay)
                state["preorg_times"].append(("end", call_index, clock.now))
                return {
                    "status": "completed",
                    "reason": "liveMemoryUnitPreorganized",
                    "atomCount": 1,
                    "unitId": "unit-1",
                }
            state["preorg_times"].append(("end", call_index, clock.now))
            drain.stop_requested = True
            return {"status": "idle", "reason": "noPlannedLiveMemoryUnit"}

        def on_private():
            return {"status": "idle", "reason": "noPrivateThemeDraftDue"}

        settings = self._settings(poll_seconds=poll_seconds, recovery_enabled=True)
        store = _ControlledStore(on_scan=on_scan)
        preorganizer = _ControlledPreorganizer(on_preorganize)
        real_runtime_cls = worker_module.OwnerTruthCandidateExtractionWorkerRuntime
        stdout = io.StringIO()

        def build_worker(**kwargs):
            runtime = real_runtime_cls(
                settings=kwargs["settings"],
                store=kwargs["store"],
                worker_id=kwargs["worker_id"],
                lease_seconds=kwargs["lease_seconds"],
                retry_seconds=kwargs["retry_seconds"],
                extractor=worker_module.DeterministicOwnerTruthCandidateExtractor(),
                stage_diagnostic_recorder=lambda _event: None,
            )
            runtime._live_preorganizer = preorganizer
            return runtime

        def open_store_stub(_store, wait=True):
            self.assertTrue(wait)
            state["opened"] += 1

        def close_store_stub(_store):
            state["closed"] += 1

        with (
            patch.object(
                live_recovery_module,
                "LiveRecoverySnapshotScheduler",
                side_effect=lambda _store: _StubRunner(on_schedule),
            ),
            patch.object(
                private_themes_module,
                "RecoveryPrivateThemePlanner",
                side_effect=lambda _worker: _StubRunner(on_private),
            ),
            redirect_stdout(stdout),
        ):
            if use_patched_main:
                with (
                    patch.object(worker_module.Settings, "from_env", return_value=settings),
                    patch.object(worker_module, "make_store", return_value=store),
                    patch.object(worker_module, "open_store", side_effect=open_store_stub),
                    patch.object(worker_module, "close_store", side_effect=close_store_stub),
                    patch.object(worker_module, "WorkerDrainController", return_value=drain),
                    patch.object(
                        worker_module,
                        "OwnerTruthCandidateExtractionWorkerRuntime",
                        side_effect=build_worker,
                    ),
                    patch.object(worker_module, "sleep", side_effect=clock.sleep),
                ):
                    exit_code = worker_module.main(
                        ["--loop", "--poll-seconds", str(poll_seconds), "--worker-id", "w-live"]
                    )
            else:
                # Baseline pre-patch cadence: always sleep poll_seconds between run_once calls.
                runtime = build_worker(
                    settings=settings,
                    store=store,
                    worker_id="w-live",
                    lease_seconds=60,
                    retry_seconds=30,
                )
                while True:
                    payload = runtime.run_once()
                    print(json.dumps(payload, sort_keys=True))
                    if drain.stop_requested:
                        print(
                            json.dumps(
                                {
                                    "mode": "run",
                                    "status": "drained",
                                    "reason": "workerShutdownRequested",
                                },
                                sort_keys=True,
                            )
                        )
                        exit_code = 0
                        break
                    clock.sleep(poll_seconds)

        return {
            "exit_code": exit_code,
            "sleeps": clock.sleeps,
            "frozen_at": state["frozen_at"],
            "scan_times": state["scan_times"],
            "scheduled_count": state["scheduled_count"],
            "lines": _parse_stdout_json_lines(stdout.getvalue()),
            "drain": drain,
            "opened": state["opened"],
            "closed": state["closed"],
            "uow_calls": store.uow_calls,
        }

    def test_close_after_scan_before_preorganize_complete_saves_one_poll_interval(self) -> None:
        baseline = self._run_real_worker_scenario(use_patched_main=False, poll_seconds=2.0)
        patched = self._run_real_worker_scenario(use_patched_main=True, poll_seconds=2.0)

        self.assertEqual(baseline["exit_code"], 0)
        self.assertEqual(patched["exit_code"], 0)
        self.assertEqual(baseline["lines"][0], patched["lines"][0])
        self.assertEqual(baseline["lines"][0]["status"], "completed")
        self.assertEqual(baseline["lines"][0]["reason"], "liveMemoryUnitPreorganized")
        self.assertEqual(baseline["scheduled_count"], 1)
        self.assertEqual(patched["scheduled_count"], 1)
        self.assertEqual(baseline["scan_times"], [0.0, 5.255])
        self.assertEqual(patched["scan_times"], [0.0, 3.255])
        self.assertEqual(baseline["sleeps"], [2.0])
        self.assertEqual(patched["sleeps"], [])
        self.assertAlmostEqual(baseline["frozen_at"] - patched["frozen_at"], 2.0, places=6)
        self.assertTrue(patched["drain"].installed)
        self.assertTrue(patched["drain"].restored)
        self.assertEqual(patched["opened"], 1)
        self.assertEqual(patched["closed"], 1)

    def _run_real_main_sequence(
        self,
        *,
        on_preorganize,
        on_private,
        settings: Settings | None = None,
        store: _ControlledStore | None = None,
        drain: _FakeDrainController | None = None,
        poll_seconds: float = 2.0,
    ) -> tuple[int, list[dict[str, object]], _FakeMonotonicClock, _FakeDrainController, list[float]]:
        clock = _FakeMonotonicClock(start=0.0)
        drain_controller = drain or _FakeDrainController()
        scan_times: list[float] = []
        active_store = store or _ControlledStore(on_scan=lambda: scan_times.append(clock.now) or [])
        active_settings = settings or self._settings(poll_seconds=poll_seconds, recovery_enabled=True)
        preorganizer = _ControlledPreorganizer(on_preorganize)
        real_runtime_cls = worker_module.OwnerTruthCandidateExtractionWorkerRuntime
        stdout = io.StringIO()

        def build_worker(**kwargs):
            runtime = real_runtime_cls(
                settings=kwargs["settings"],
                store=kwargs["store"],
                worker_id=kwargs["worker_id"],
                lease_seconds=kwargs["lease_seconds"],
                retry_seconds=kwargs["retry_seconds"],
                extractor=worker_module.DeterministicOwnerTruthCandidateExtractor(),
                stage_diagnostic_recorder=lambda _event: None,
            )
            runtime._live_preorganizer = preorganizer
            return runtime

        with (
            patch.object(worker_module.Settings, "from_env", return_value=active_settings),
            patch.object(worker_module, "make_store", return_value=active_store),
            patch.object(worker_module, "open_store"),
            patch.object(worker_module, "close_store"),
            patch.object(worker_module, "WorkerDrainController", return_value=drain_controller),
            patch.object(
                worker_module,
                "OwnerTruthCandidateExtractionWorkerRuntime",
                side_effect=build_worker,
            ),
            patch.object(worker_module, "sleep", side_effect=clock.sleep),
            patch.object(
                live_recovery_module,
                "LiveRecoverySnapshotScheduler",
                side_effect=lambda _store: _StubRunner(lambda: {"status": "idle"}),
            ),
            patch.object(
                private_themes_module,
                "RecoveryPrivateThemePlanner",
                side_effect=lambda _worker: _StubRunner(on_private),
            ),
            redirect_stdout(stdout),
        ):
            exit_code = worker_module.main(
                ["--loop", "--poll-seconds", str(poll_seconds), "--worker-id", "w-live"]
            )

        return (
            exit_code,
            _parse_stdout_json_lines(stdout.getvalue()),
            clock,
            drain_controller,
            scan_times,
        )

    def test_real_run_once_nested_private_failed_and_retry_do_not_accelerate(self) -> None:
        for private_status, private_reason in (
            ("failed", "candidateExtraction.providerHttp.transient"),
            ("retryWait", "candidateExtraction.providerRequest.timeout"),
        ):
            with self.subTest(private_status=private_status):
                drain = _FakeDrainController()
                private_calls = 0

                def on_preorganize(call_index: int, **_kwargs):
                    if call_index == 1:
                        return {
                            "status": "completed",
                            "reason": "liveMemoryUnitPreorganized",
                            "atomCount": 2,
                            "unitId": "unit-1",
                        }
                    drain.stop_requested = True
                    return {"status": "idle", "reason": "noPlannedLiveMemoryUnit"}

                def on_private():
                    nonlocal private_calls
                    private_calls += 1
                    if private_calls == 1:
                        return {
                            "status": private_status,
                            "reason": private_reason,
                            "unitId": "private-1",
                        }
                    return {"status": "idle", "reason": "noPrivateThemeDraftDue"}

                exit_code, lines, clock, _drain, scan_times = self._run_real_main_sequence(
                    on_preorganize=on_preorganize,
                    on_private=on_private,
                    drain=drain,
                )
                self.assertEqual(exit_code, 0)
                self.assertEqual(clock.sleeps, [2.0])
                self.assertEqual(scan_times, [0.0, 2.0])
                self.assertEqual(
                    lines[0]["livePreorganization"]["privateThemeDraft"]["status"],
                    private_status,
                )

    def test_real_run_once_nested_private_completed_follows_up_once(self) -> None:
        drain = _FakeDrainController()
        private_calls = 0

        def on_preorganize(call_index: int, **_kwargs):
            if call_index == 1:
                return {
                    "status": "completed",
                    "reason": "liveMemoryUnitPreorganized",
                    "atomCount": 2,
                    "unitId": "unit-1",
                }
            drain.stop_requested = True
            return {"status": "idle", "reason": "noPlannedLiveMemoryUnit"}

        def on_private():
            nonlocal private_calls
            private_calls += 1
            if private_calls == 1:
                return {
                    "status": "completed",
                    "reason": "privateThemeDraftSaved",
                    "themeCount": 1,
                    "unitId": "private-1",
                }
            return {"status": "idle", "reason": "noPrivateThemeDraftDue"}

        exit_code, lines, clock, _drain, scan_times = self._run_real_main_sequence(
            on_preorganize=on_preorganize,
            on_private=on_private,
            drain=drain,
        )
        self.assertEqual(exit_code, 0)
        self.assertEqual(clock.sleeps, [])
        self.assertEqual(scan_times, [0.0, 0.0])
        self.assertEqual(
            lines[0]["livePreorganization"]["privateThemeDraft"]["reason"],
            "privateThemeDraftSaved",
        )

    def test_real_run_once_standalone_private_draft_does_not_accelerate(self) -> None:
        drain = _FakeDrainController()
        private_calls = 0

        def on_preorganize(call_index: int, **_kwargs):
            if call_index >= 2:
                drain.stop_requested = True
            return {"status": "idle", "reason": "noPlannedLiveMemoryUnit"}

        def on_private():
            nonlocal private_calls
            private_calls += 1
            if private_calls == 1:
                return {
                    "status": "completed",
                    "reason": "privateThemeDraftSaved",
                    "themeCount": 1,
                    "unitId": "private-1",
                }
            return {"status": "idle", "reason": "noPrivateThemeDraftDue"}

        exit_code, lines, clock, _drain, scan_times = self._run_real_main_sequence(
            on_preorganize=on_preorganize,
            on_private=on_private,
            drain=drain,
        )
        self.assertEqual(exit_code, 0)
        self.assertEqual(clock.sleeps, [2.0])
        self.assertEqual(scan_times, [0.0, 2.0])
        self.assertEqual(
            lines[0]["livePreorganization"]["reason"],
            "privateThemeDraftSaved",
        )

    def test_real_run_once_with_ordinary_job_after_preorganize_does_not_accelerate(self) -> None:
        drain = _FakeDrainController()
        scan_times: list[float] = []
        vault_id = "vault-cadence-job"
        owner_subject_id = "owner-cadence-job"
        source_id = str(uuid4())
        store = _ControlledStore(
            on_scan=lambda: scan_times.append(clock.now) or [],
            vault_id=vault_id,
            owner_subject_id=owner_subject_id,
            source_id=source_id,
            source_text="I walked beside the quiet river yesterday.",
        )
        intent = AsyncEffectIntent(
            operation_type="ownerTruth.source.created",
            target=AsyncEffectTarget(
                owner_subject_id=owner_subject_id,
                vault_id=vault_id,
                resource_type="source",
                resource_id=source_id,
                resource_version=1,
                purpose="candidateExtraction",
                authority_epoch=7,
            ),
            payload_hash=_digest("cadence-ordinary-job"),
        )
        store.lease_repository.seed(intent)
        store.lease_repository.job_ready = True
        clock = _FakeMonotonicClock(start=0.0)
        real_runtime_cls = worker_module.OwnerTruthCandidateExtractionWorkerRuntime
        stdout = io.StringIO()

        def on_preorganize(call_index: int, **_kwargs):
            if call_index == 1:
                return {
                    "status": "completed",
                    "reason": "liveMemoryUnitPreorganized",
                    "atomCount": 1,
                    "unitId": "unit-1",
                }
            drain.stop_requested = True
            return {"status": "idle", "reason": "noPlannedLiveMemoryUnit"}

        def build_worker(**kwargs):
            runtime = real_runtime_cls(
                settings=kwargs["settings"],
                store=kwargs["store"],
                worker_id=kwargs["worker_id"],
                lease_seconds=kwargs["lease_seconds"],
                retry_seconds=kwargs["retry_seconds"],
                extractor=worker_module.DeterministicOwnerTruthCandidateExtractor(),
                stage_diagnostic_recorder=lambda _event: None,
            )
            runtime._live_preorganizer = _ControlledPreorganizer(on_preorganize)
            return runtime

        with (
            patch.object(
                worker_module.Settings,
                "from_env",
                return_value=self._settings(poll_seconds=2.0, recovery_enabled=True),
            ),
            patch.object(worker_module, "make_store", return_value=store),
            patch.object(worker_module, "open_store"),
            patch.object(worker_module, "close_store"),
            patch.object(worker_module, "WorkerDrainController", return_value=drain),
            patch.object(
                worker_module,
                "OwnerTruthCandidateExtractionWorkerRuntime",
                side_effect=build_worker,
            ),
            patch.object(worker_module, "sleep", side_effect=clock.sleep),
            patch.object(
                live_recovery_module,
                "LiveRecoverySnapshotScheduler",
                side_effect=lambda _store: _StubRunner(lambda: {"status": "idle"}),
            ),
            patch.object(
                private_themes_module,
                "RecoveryPrivateThemePlanner",
                side_effect=lambda _worker: _StubRunner(
                    lambda: {"status": "idle", "reason": "noPrivateThemeDraftDue"}
                ),
            ),
            redirect_stdout(stdout),
        ):
            exit_code = worker_module.main(
                ["--loop", "--poll-seconds", "2.0", "--worker-id", "w-live"]
            )

        lines = _parse_stdout_json_lines(stdout.getvalue())
        self.assertEqual(exit_code, 0)
        self.assertEqual(clock.sleeps, [2.0])
        self.assertEqual(scan_times, [0.0, 2.0])
        self.assertEqual(lines[0]["jobId"], intent.job_id)
        self.assertEqual(lines[0]["attempt"], 1)
        self.assertEqual(lines[0]["candidateCount"], 1)
        self.assertEqual(lines[0]["livePreorganization"]["status"], "completed")

    def test_real_run_once_continuous_completions_sleep_at_least_every_two_turns(self) -> None:
        drain = _FakeDrainController()

        def on_preorganize(call_index: int, **_kwargs):
            if call_index == 7:
                drain.stop_requested = True
            return {
                "status": "completed",
                "reason": "liveMemoryUnitPreorganized",
                "atomCount": 1,
                "unitId": f"unit-{call_index}",
            }

        exit_code, lines, clock, _drain, scan_times = self._run_real_main_sequence(
            on_preorganize=on_preorganize,
            on_private=lambda: {"status": "idle", "reason": "noPrivateThemeDraftDue"},
            drain=drain,
            poll_seconds=2.0,
        )
        self.assertEqual(exit_code, 0)
        self.assertEqual(clock.sleeps, [2.0, 2.0, 2.0])
        self.assertEqual(scan_times, [0.0, 0.0, 2.0, 2.0, 4.0, 4.0, 6.0])
        self.assertEqual(len(lines), 8)
        self.assertEqual(lines[-1]["status"], "drained")


class LiveRecoveryPollCadenceLoopContractTests(unittest.TestCase):
    def _settings(self, *, recovery_enabled: bool = True, poll_seconds: float = 2.0):
        return Settings(
            async_effect_v1_enabled=True,
            async_effect_worker_enabled=True,
            owner_truth_candidate_extraction_worker_enabled=True,
            owner_truth_live_recovery_enabled=recovery_enabled,
            owner_truth_worker_poll_seconds=poll_seconds,
        )

    def _run_main(
        self,
        *,
        handler,
        argv: list[str] | None = None,
        settings=None,
        drain: _FakeDrainController | None = None,
        sleep_side_effect=None,
    ) -> tuple[int, list[dict[str, object]], _FakeMonotonicClock, _FakeDrainController, dict[str, int], _FakeLoopWorker]:
        clock = _FakeMonotonicClock(start=0.0)
        drain_controller = drain or _FakeDrainController()
        lifecycle = {"opened": 0, "closed": 0}
        worker = _FakeLoopWorker(handler)
        stdout = io.StringIO()
        settings_obj = settings if settings is not None else self._settings()
        settings_patch = patch.object(
            worker_module,
            "Settings",
            SimpleNamespace(from_env=lambda: settings_obj),
        )

        with (
            settings_patch,
            patch.object(worker_module, "make_store", return_value=object()),
            patch.object(
                worker_module,
                "open_store",
                side_effect=lambda _store, wait=True: lifecycle.__setitem__(
                    "opened", lifecycle["opened"] + 1
                ),
            ),
            patch.object(
                worker_module,
                "close_store",
                side_effect=lambda _store: lifecycle.__setitem__(
                    "closed", lifecycle["closed"] + 1
                ),
            ),
            patch.object(worker_module, "WorkerDrainController", return_value=drain_controller),
            patch.object(
                worker_module,
                "OwnerTruthCandidateExtractionWorkerRuntime",
                return_value=worker,
            ),
            patch.object(
                worker_module,
                "sleep",
                side_effect=sleep_side_effect or clock.sleep,
            ),
            redirect_stdout(stdout),
        ):
            exit_code = worker_module.main(
                argv if argv is not None else ["--loop", "--poll-seconds", "2.0"]
            )

        return (
            exit_code,
            _parse_stdout_json_lines(stdout.getvalue()),
            clock,
            drain_controller,
            lifecycle,
            worker,
        )

    def test_non_accelerating_payload_shapes_keep_full_poll_sleep(self) -> None:
        cases = {
            "idle": _idle_payload(),
            "blocked_runtime": {
                "mode": "run",
                "status": "blocked",
                "reason": "ownerTruthCandidateExtractionWorkerDisabled",
                "workerId": "cadence-test-worker",
            },
            "preorganize_retry_wait": {
                "mode": "run",
                "status": "retryWait",
                "reason": "candidateExtraction.providerRequest.timeout",
                "workerId": "cadence-test-worker",
                "livePreorganization": {
                    "status": "retryWait",
                    "reason": "candidateExtraction.providerRequest.timeout",
                    "unitId": "unit-1",
                },
            },
            "preorganize_failed": {
                "mode": "run",
                "status": "failed",
                "reason": "candidateExtraction.responseContract.invalid",
                "workerId": "cadence-test-worker",
                "livePreorganization": {
                    "status": "failed",
                    "reason": "candidateExtraction.responseContract.invalid",
                    "unitId": "unit-1",
                },
            },
            "ordinary_job_completed": {
                "mode": "run",
                "status": "completed",
                "reason": "candidateExtractionProposalsPersisted",
                "workerId": "cadence-test-worker",
                "jobId": "job-1",
                "operationId": "op-1",
                "attempt": 1,
                "jobType": "ownerTruth.source.created",
            },
            "ordinary_job_with_live_preorg": {
                **_live_unit_completed_payload(),
                "jobId": "job-1",
                "operationId": "op-1",
                "attempt": 1,
                "jobType": "ownerTruth.source.created",
            },
            "claimed_job_cancelled": {
                "mode": "run",
                "status": "cancelled",
                "reason": "candidateExtractionCancelled",
                "workerId": "cadence-test-worker",
                "jobId": "job-1",
                "operationId": "op-1",
                "attempt": 1,
            },
            "claimed_job_lost": {
                "mode": "run",
                "status": "lost",
                "reason": "candidateExtractionLeaseLost",
                "workerId": "cadence-test-worker",
                "jobId": "job-1",
                "operationId": "op-1",
                "attempt": 1,
            },
            "nested_private_failed": _live_unit_completed_payload(
                private_theme_draft={
                    "status": "failed",
                    "reason": "candidateExtraction.providerHttp.transient",
                    "unitId": "private-1",
                }
            ),
            "nested_private_retry_wait": _live_unit_completed_payload(
                private_theme_draft={
                    "status": "retryWait",
                    "reason": "candidateExtraction.providerRequest.timeout",
                    "unitId": "private-1",
                }
            ),
            "nested_private_idle": _live_unit_completed_payload(
                private_theme_draft={
                    "status": "idle",
                    "reason": "noPrivateThemeDraftDue",
                }
            ),
            "nested_private_wrong_reason": _live_unit_completed_payload(
                private_theme_draft={
                    "status": "completed",
                    "reason": "unexpected",
                }
            ),
            "standalone_private_draft": {
                "mode": "run",
                "status": "completed",
                "reason": "liveMemoryUnitPreorganized",
                "workerId": "cadence-test-worker",
                "livePreorganization": {
                    "status": "completed",
                    "reason": "privateThemeDraftSaved",
                    "themeCount": 1,
                    "unitId": "private-1",
                },
            },
            "job_type_only_present": {
                **_live_unit_completed_payload(),
                "jobType": "ownerTruth.live.recoverySnapshot",
            },
            "operation_id_only_present": {
                **_live_unit_completed_payload(),
                "operationId": "op-1",
            },
            "attempt_only_present": {
                **_live_unit_completed_payload(),
                "attempt": 1,
            },
        }
        for name, payload in cases.items():
            with self.subTest(case=name):
                drain = _FakeDrainController()

                def handler(call: int, _payload=payload, _drain=drain):
                    if call == 1:
                        return _payload
                    _drain.stop_requested = True
                    return _idle_payload()

                exit_code, _lines, clock, _drain, _lifecycle, worker = self._run_main(
                    handler=handler,
                    drain=drain,
                )
                self.assertEqual(exit_code, 0)
                self.assertEqual(worker.calls, 2)
                self.assertEqual(clock.sleeps, [2.0])

    def test_missing_or_malformed_keys_never_accelerate(self) -> None:
        base = _live_unit_completed_payload()
        cases = {
            "empty": {},
            "missing_status": {k: v for k, v in base.items() if k != "status"},
            "missing_reason": {k: v for k, v in base.items() if k != "reason"},
            "missing_live_preorg": {k: v for k, v in base.items() if k != "livePreorganization"},
            "live_preorg_none": {**base, "livePreorganization": None},
            "live_preorg_list": {**base, "livePreorganization": ["completed"]},
            "live_preorg_missing_status": {
                **base,
                "livePreorganization": {
                    "reason": "liveMemoryUnitPreorganized",
                    "atomCount": 1,
                    "unitId": "unit-1",
                },
            },
            "live_preorg_missing_reason": {
                **base,
                "livePreorganization": {
                    "status": "completed",
                    "atomCount": 1,
                    "unitId": "unit-1",
                },
            },
            "private_draft_none": {
                **base,
                "livePreorganization": {
                    **base["livePreorganization"],
                    "privateThemeDraft": None,
                },
            },
            "private_draft_string": {
                **base,
                "livePreorganization": {
                    **base["livePreorganization"],
                    "privateThemeDraft": "completed",
                },
            },
            "private_draft_missing_status": {
                **base,
                "livePreorganization": {
                    **base["livePreorganization"],
                    "privateThemeDraft": {"reason": "privateThemeDraftSaved"},
                },
            },
            "private_draft_missing_reason": {
                **base,
                "livePreorganization": {
                    **base["livePreorganization"],
                    "privateThemeDraft": {"status": "completed"},
                },
            },
        }
        for name, payload in cases.items():
            with self.subTest(case=name):
                drain = _FakeDrainController()

                def handler(call: int, _payload=payload, _drain=drain):
                    if call == 1:
                        return _payload
                    _drain.stop_requested = True
                    return _idle_payload()

                exit_code, _lines, clock, _drain, _lifecycle, worker = self._run_main(
                    handler=handler,
                    drain=drain,
                )
                self.assertEqual(exit_code, 0)
                self.assertEqual(worker.calls, 2)
                self.assertEqual(clock.sleeps, [2.0])

    def test_recovery_disabled_never_accelerates_even_for_completed_live_preorg(self) -> None:
        drain = _FakeDrainController()

        def handler(call: int):
            if call == 1:
                return _live_unit_completed_payload()
            drain.stop_requested = True
            return _idle_payload()

        exit_code, _lines, clock, _drain, _lifecycle, worker = self._run_main(
            handler=handler,
            settings=self._settings(recovery_enabled=False),
            drain=drain,
        )
        self.assertEqual(exit_code, 0)
        self.assertEqual(worker.calls, 2)
        self.assertEqual(clock.sleeps, [2.0])

    def test_missing_recovery_flag_on_settings_fails_closed(self) -> None:
        drain = _FakeDrainController()
        stub_settings = SimpleNamespace(owner_truth_worker_poll_seconds=2.0)

        def handler(call: int):
            if call == 1:
                return _live_unit_completed_payload()
            drain.stop_requested = True
            return _idle_payload()

        exit_code, _lines, clock, _drain, _lifecycle, worker = self._run_main(
            handler=handler,
            settings=stub_settings,
            drain=drain,
        )
        self.assertEqual(exit_code, 0)
        self.assertEqual(worker.calls, 2)
        self.assertEqual(clock.sleeps, [2.0])

    def test_once_mode_exits_after_single_run_without_followup_or_sleep(self) -> None:
        payload = _live_unit_completed_payload()
        exit_code, lines, clock, drain, lifecycle, worker = self._run_main(
            handler=lambda _call: payload,
            argv=["--once", "--poll-seconds", "2.0"],
        )
        self.assertEqual(exit_code, 0)
        self.assertEqual(worker.calls, 1)
        self.assertEqual(clock.sleeps, [])
        self.assertEqual(lines, [payload])
        self.assertTrue(drain.installed)
        self.assertTrue(drain.restored)
        self.assertEqual(lifecycle, {"opened": 1, "closed": 1})

    def test_drain_requested_after_completed_live_preorg_exits_without_followup(self) -> None:
        drain = _FakeDrainController()
        payload = _live_unit_completed_payload()

        def handler(_call: int):
            drain.stop_requested = True
            return payload

        exit_code, lines, clock, drain, lifecycle, worker = self._run_main(
            handler=handler,
            drain=drain,
        )
        self.assertEqual(exit_code, 0)
        self.assertEqual(worker.calls, 1)
        self.assertEqual(clock.sleeps, [])
        self.assertEqual(
            lines,
            [
                payload,
                {
                    "mode": "run",
                    "status": "drained",
                    "reason": "workerShutdownRequested",
                },
            ],
        )
        self.assertTrue(drain.restored)
        self.assertEqual(lifecycle, {"opened": 1, "closed": 1})

    def test_idle_resets_followup_budget_and_preserves_deduped_heartbeat_logs(self) -> None:
        drain = _FakeDrainController()
        sequence = [
            _live_unit_completed_payload(unit_id="u1"),
            _idle_payload(),
            _idle_payload(),
            _live_unit_completed_payload(unit_id="u2"),
            _idle_payload(),
        ]

        def handler(call: int):
            if call == 5:
                drain.stop_requested = True
            return sequence[call - 1]

        exit_code, lines, clock, _drain, _lifecycle, worker = self._run_main(
            handler=handler,
            drain=drain,
        )
        self.assertEqual(exit_code, 0)
        self.assertEqual(worker.calls, 5)
        self.assertEqual(clock.sleeps, [2.0, 2.0])
        self.assertEqual(
            lines,
            [
                sequence[0],
                sequence[1],
                sequence[3],
                sequence[4],
                {
                    "mode": "run",
                    "status": "drained",
                    "reason": "workerShutdownRequested",
                },
            ],
        )

    def test_runtime_exception_restores_drain_and_closes_store(self) -> None:
        drain = _FakeDrainController()
        lifecycle = {"opened": 0, "closed": 0}
        clock = _FakeMonotonicClock()

        def fail(_call: int):
            raise RuntimeError("controlled worker failure")

        with (
            patch.object(worker_module.Settings, "from_env", return_value=self._settings()),
            patch.object(worker_module, "make_store", return_value=object()),
            patch.object(
                worker_module,
                "open_store",
                side_effect=lambda _store, wait=True: lifecycle.__setitem__(
                    "opened", lifecycle["opened"] + 1
                ),
            ),
            patch.object(
                worker_module,
                "close_store",
                side_effect=lambda _store: lifecycle.__setitem__(
                    "closed", lifecycle["closed"] + 1
                ),
            ),
            patch.object(worker_module, "WorkerDrainController", return_value=drain),
            patch.object(
                worker_module,
                "OwnerTruthCandidateExtractionWorkerRuntime",
                return_value=_FakeLoopWorker(fail),
            ),
            patch.object(worker_module, "sleep", side_effect=clock.sleep),
        ):
            with self.assertRaisesRegex(RuntimeError, "controlled worker failure"):
                worker_module.main(["--loop", "--poll-seconds", "2.0"])

        self.assertEqual(clock.sleeps, [])
        self.assertTrue(drain.installed)
        self.assertTrue(drain.restored)
        self.assertEqual(lifecycle, {"opened": 1, "closed": 1})

    def test_keyboard_interrupt_in_sleep_exits_cleanly(self) -> None:
        sleeps: list[float] = []

        def interrupt_sleep(seconds: float) -> None:
            sleeps.append(float(seconds))
            raise KeyboardInterrupt

        exit_code, _lines, _clock, drain, lifecycle, worker = self._run_main(
            handler=lambda call: _live_unit_completed_payload() if call == 1 else _idle_payload(),
            sleep_side_effect=interrupt_sleep,
        )
        self.assertEqual(exit_code, 0)
        self.assertEqual(worker.calls, 2)
        self.assertEqual(sleeps, [2.0])
        self.assertTrue(drain.installed)
        self.assertTrue(drain.restored)
        self.assertEqual(lifecycle, {"opened": 1, "closed": 1})


if __name__ == "__main__":
    unittest.main()
