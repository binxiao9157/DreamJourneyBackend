from __future__ import annotations

from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from app.async_effects import narrative_generation_worker as narrative
from app.async_effects import owner_truth_memory_search_embedding_worker as embedding
from app.async_effects.worker_lifecycle import WorkerDrainController
from app.core.config import Settings
from app.services.store_factory import make_store


class WorkerShutdownTests(unittest.TestCase):
    def test_idle_loop_wakes_on_real_process_signal(self):
        # Send the signal in a child so a missing handler cannot kill the test runner.
        probe = """
import os, sys, threading
from importlib import import_module
worker = import_module(sys.argv[1])
runtime = getattr(worker, sys.argv[2])
original = runtime.run_once
calls = []
def once(self, *args, **kwargs):
    assert not calls, "claimed again during shutdown"
    calls.append(1)
    result = original(self, *args, **kwargs)
    threading.Timer(0.05, os.kill, args=(os.getpid(), int(sys.argv[3]))).start()
    return result
runtime.run_once = once
raise SystemExit(worker.main(["--loop"]))
"""
        for module, runtime in (
            (narrative, narrative.NarrativeGenerationWorkerRuntime),
            (embedding, embedding.OwnerTruthMemorySearchEmbeddingWorkerRuntime),
        ):
            for signum in (signal.SIGTERM, signal.SIGINT):
                with self.subTest(worker=module.__name__, signum=signum):
                    result = subprocess.run(
                        [sys.executable, "-c", probe, module.__name__, runtime.__name__, str(int(signum))],
                        cwd=Path(__file__).resolve().parents[1],
                        env=dict(
                            os.environ,
                            STORE_BACKEND="memory",
                            NARRATIVE_GENERATION_WORKER_ENABLED="true",
                            OWNER_TRUTH_WORKER_POLL_SECONDS="60",
                        ),
                        capture_output=True,
                        text=True,
                        timeout=8,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(json.loads(result.stdout.splitlines()[-1])["status"], "drained")

    def test_once_keeps_exit_codes_and_does_not_install_signal_handlers(self):
        settings = Settings(store_backend="memory", narrative_generation_worker_enabled=True)
        with (
            patch.object(Settings, "from_env", return_value=settings),
            patch.object(WorkerDrainController, "install") as install,
            redirect_stdout(StringIO()) as output,
        ):
            self.assertEqual(narrative.main([]), 0)
            self.assertEqual(embedding.main(["--once"]), 2)
            install.assert_not_called()
        self.assertNotIn("drained", output.getvalue())

    def test_stop_during_startup_skips_first_claim_and_restores_handlers_on_close_error(self):
        previous = signal.getsignal(signal.SIGINT)
        settings = Settings(store_backend="memory", narrative_generation_worker_enabled=True)
        for module, runtime in (
            (narrative, narrative.NarrativeGenerationWorkerRuntime),
            (embedding, embedding.OwnerTruthMemorySearchEmbeddingWorkerRuntime),
        ):
            with (
                self.subTest(worker=module.__name__),
                patch.object(Settings, "from_env", return_value=settings),
                patch.object(module, "open_store", side_effect=lambda *a, **kw: signal.raise_signal(signal.SIGINT)),
                patch.object(runtime, "run_once", side_effect=AssertionError("unexpected claim")) as run_once,
                patch.object(module, "close_store", side_effect=RuntimeError("close failed")) as close,
                redirect_stdout(StringIO()) as output,
            ):
                with self.assertRaisesRegex(RuntimeError, "close failed"):
                    module.main(["--loop"])
                run_once.assert_not_called()
                close.assert_called_once()
                self.assertNotIn("drained", output.getvalue())
                self.assertEqual(signal.getsignal(signal.SIGINT), previous)

    def test_narrative_finishes_claimed_jobs_before_stopping(self):
        settings = Settings(store_backend="memory", narrative_generation_worker_enabled=True)
        store = make_store(settings)
        repository = Mock()
        repository.claim_jobs.side_effect = [(
            SimpleNamespace(project_id="p", job_id="one"),
            SimpleNamespace(project_id="p", job_id="two"),
        )]
        previous = signal.getsignal(signal.SIGINT)

        def process(*, project_id, job_id):
            if job_id == "one":
                signal.raise_signal(signal.SIGINT)
            return SimpleNamespace(
                job_id=job_id, command_id="command", attempt_count=1, max_attempts=3,
                state=SimpleNamespace(value="failed" if job_id == "two" else "readyForReview"),
                retryable=True,
            )

        with (
            patch.object(Settings, "from_env", return_value=settings),
            patch.object(narrative, "make_store", return_value=store),
            patch.object(store, "narrative_repository", return_value=repository),
            patch.object(narrative.NarrativeGenerationProcessor, "run_job", side_effect=process),
            patch.object(narrative, "close_store") as close,
            redirect_stdout(StringIO()),
        ):
            self.assertEqual(narrative.main(["--loop"]), 0)

        repository.claim_jobs.assert_called_once()
        repository.acknowledge_job.assert_called_once_with(job_id="one")
        repository.defer_job.assert_called_once_with(job_id="two", delay_seconds=2)
        close.assert_called_once_with(store)
        self.assertEqual(signal.getsignal(signal.SIGINT), previous)
