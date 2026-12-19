import unittest
from unittest.mock import patch

from app.services.echo_provider_timing import observe_echo_http


class EchoProviderTimingTests(unittest.TestCase):
    def test_fast_exchange_does_not_log(self):
        with patch("app.services.echo_provider_timing.time.monotonic_ns", side_effect=[0, 2_999_999_999]), \
             patch("app.services.echo_provider_timing._logger.warning") as warning:
            with observe_echo_http():
                pass
        warning.assert_not_called()

    def test_slow_exchange_sums_repeated_phases_and_never_logs_provider_data(self):
        clock = [0, 10_000_000, 20_000_000, 30_000_000, 50_000_000, 60_000_000, 90_000_000, 3_000_000_000]
        metadata = {"request": "private-request", "response": "private-answer", "auth": "secret-token"}
        with patch("app.services.echo_provider_timing.time.monotonic_ns", side_effect=clock), \
             self.assertLogs("app.services.echo_provider_timing", level="WARNING") as logs:
            with observe_echo_http() as trace:
                trace("connection.connect_tcp.started", metadata)
                trace("connection.connect_tcp.complete", metadata)
                trace("http11.send_request_body.started", metadata)
                trace("http11.send_request_body.complete", metadata)
                trace("http11.send_request_body.started", metadata)
                trace("http11.send_request_body.complete", metadata)
                trace("unrecognized.complete", metadata)
        message = " ".join(logs.output)
        self.assertIn("outcome=returned totalMs=3000", message)
        self.assertIn("tcpMs=10", message)
        self.assertIn("writeMs=50", message)
        self.assertIn("headersMs=None", message)
        for private in metadata.values():
            self.assertNotIn(private, message)

    def test_failed_phase_is_recorded_and_exception_propagates(self):
        with patch("app.services.echo_provider_timing.time.monotonic_ns", side_effect=[0, 1_000_000_000, 3_000_000_000, 4_000_000_000]), \
             self.assertLogs("app.services.echo_provider_timing", level="WARNING") as logs:
            with self.assertRaisesRegex(TimeoutError, "private-error"):
                with observe_echo_http() as trace:
                    trace("connection.start_tls.started", {})
                    trace("connection.start_tls.failed", {"exception": "private-error"})
                    raise TimeoutError("private-error")
        self.assertIn("outcome=failed", logs.output[0])
        self.assertIn("tlsMs=2000", logs.output[0])
        self.assertNotIn("private-error", logs.output[0])

    def test_interleaved_requests_have_independent_phase_state(self):
        with patch("app.services.echo_provider_timing.time.monotonic_ns", side_effect=[0, 1, 2, 1_000_000_002, 3_000_000_001, 4_000_000_000]), \
             self.assertLogs("app.services.echo_provider_timing", level="WARNING") as logs:
            with observe_echo_http() as outer:
                with observe_echo_http() as inner:
                    outer("connection.connect_tcp.started", {})
                    outer("connection.connect_tcp.complete", {})
                    inner("connection.connect_tcp.complete", {})
        self.assertIn("tcpMs=None", logs.output[0])
        self.assertIn("tcpMs=1000", logs.output[1])
