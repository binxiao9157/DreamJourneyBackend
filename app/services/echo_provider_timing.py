"""Request-local timing for slow Echo HTTP exchanges, without provider data."""

from contextlib import contextmanager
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
