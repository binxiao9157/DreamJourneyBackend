"""Request-local Echo spans and slow HTTP diagnostics, without provider data."""

from contextlib import contextmanager
from contextvars import ContextVar
import logging
import time
from typing import Any, Callable, Iterator


_logger = logging.getLogger(__name__)
_SLOW_NS = 3_000_000_000
_PHASES = {
    "connect_tcp": "tcp",
    "start_tls": "tls",
    "send_request_headers": "write",
    "send_request_body": "write",
    "receive_response_headers": "headers",
    "receive_response_body": "body",
}


# The ASGI task and its synchronous endpoint share this request's accumulator.
# Only constant phase names and durations cross the thread boundary.
_timeline = logging.getLogger("uvicorn.error.echo_timing")
_elapsed: ContextVar[dict[str, int] | None] = ContextVar("echo_elapsed", default=None)


@contextmanager
def observe_echo_request(correlation_id: str) -> Iterator[Callable[[str], None]]:
    stats: dict[str, int] = {}
    token = _elapsed.set(stats)
    started = time.monotonic_ns()
    last = started

    def mark(name: str) -> None:
        nonlocal last
        now = time.monotonic_ns()
        stats[name] = now - last
        last = now

    try:
        yield mark
    finally:
        _elapsed.reset(token)
        try:
            calls = stats.pop("httpCalls", 0)
            total = (time.monotonic_ns() - started) // 1_000_000
            # Inclusive durations. An absent measurement must not appear as zero.
            fields = " ".join(f"{key}Ms={ns // 1_000_000}" for key, ns in sorted(stats.items()))
            _timeline.info("echoTiming correlation=%s totalMs=%d httpCalls=%d %s",
                           correlation_id, total, calls, fields)
        except Exception:
            # Diagnostics must not change a commit or hide the original exception.
            pass


def record_echo_duration(name: str, elapsed_ns: int) -> None:
    stats = _elapsed.get()
    if stats is not None:
        stats[name] = stats.get(name, 0) + elapsed_ns


@contextmanager
def echo_phase(name: str) -> Iterator[None]:
    stats = _elapsed.get()
    if stats is None:
        yield
        return
    started = time.monotonic_ns()
    try:
        yield
    finally:
        record_echo_duration(name, time.monotonic_ns() - started)


@contextmanager
def observe_echo_http() -> Iterator[Callable[[str, dict[str, Any]], None]]:
    """Measure transport events, including failed phases, not model compute."""
    started = time.monotonic_ns()
    active: dict[str, int] = {}
    durations: dict[str, int] = {}

    def trace(event: str, _info: dict[str, Any]) -> None:
        # Never retain event metadata (request, proxy, auth or response).
        operation, _, state = event.rpartition(".")
        phase = _PHASES.get(operation.rpartition(".")[2])
        if not phase:
            return
        if state == "started":
            active[operation] = time.monotonic_ns()
        elif state in ("complete", "failed") and operation in active:
            elapsed = time.monotonic_ns() - active.pop(operation)
            durations[phase] = durations.get(phase, 0) + elapsed

    outcome = "failed"
    try:
        yield trace
        outcome = "returned"
    finally:
        total = time.monotonic_ns() - started
        stats = _elapsed.get()
        if stats is not None:
            stats["httpCalls"] = stats.get("httpCalls", 0) + 1
            stats["http"] = stats.get("http", 0) + total
            for key, ns in durations.items():
                stats[key] = stats.get(key, 0) + ns
        if total >= _SLOW_NS:
            # HTTP CONNECT can add a second exchange. Sum observed phases
            # without assuming every transport reports all events.
            ms = {key: ns // 1_000_000 for key, ns in durations.items()}
            _logger.warning(
                "echoHttpSlow outcome=%s totalMs=%d tcpMs=%s tlsMs=%s "
                "writeMs=%s headersMs=%s bodyMs=%s",
                outcome, total // 1_000_000, ms.get("tcp"), ms.get("tls"),
                ms.get("write"), ms.get("headers"), ms.get("body"),
            )
