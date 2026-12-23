import json
import unittest
from unittest.mock import patch

import httpx

from app.core.config import Settings
from app.services.deepseek import DeepSeekEchoAnswerProxy


class EchoProviderTimingTests(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.requests = []
        self.proxy = DeepSeekEchoAnswerProxy(
            Settings(deepseek_api_key="private-key", deepseek_base_url="https://provider.invalid")
        )

    def _call(self, *, wait_ms, timeout=False, trace_enabled=True):
        def handle(request):
            self.requests.append(request)
            trace = request.extensions.get("trace") if trace_enabled else None

            def advance(name, elapsed, failed=False):
                if trace:
                    trace(name + ".started", {"request": request})
                self.now += elapsed * 1_000_000
                if trace:
                    trace(name + (".failed" if failed else ".complete"), {"secret": "sensitive"})

            advance("connection.connect_tcp", 23)
            advance("connection.start_tls", 31)
            advance("http11.send_request_headers", 2)
            advance("http11.send_request_body", 7)
            advance("http11.receive_response_headers", wait_ms, timeout)
            if timeout:
                raise httpx.ReadTimeout("sensitive", request=request)
            advance("http11.receive_response_body", 68)
            return httpx.Response(200, json={"choices": [{
                "finish_reason": "stop", "message": {"content": '{"answer":"有依据的回答"}'}
            }]})

        client = httpx.Client(transport=httpx.MockTransport(handle))
        with patch("app.services.deepseek.httpx.Client", return_value=client), patch(
            "time.monotonic_ns", side_effect=lambda: self.now,
        ):
            return self.proxy.request_answer(
                query="本人原问", generation_context="[confirmed-memory:a|experience] 私人资料",
                persona_scope="personal", requires_authorized_memory=True,
            )

    def test_slow_headers_and_body_separated_without_logging_content(self):
        with self.assertLogs("app.services", level="WARNING") as logs:
            self.assertEqual(self._call(wait_ms=19880), "有依据的回答")
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(len(logs.records), 1)
        self.assertEqual(logs.records[0].getMessage(),
                         "echoHttpSlow outcome=returned totalMs=20011 tcpMs=23 tlsMs=31 "
                         "writeMs=9 headersMs=19880 bodyMs=68")
        slow_payload = json.loads(self.requests[0].content)
        with self.assertNoLogs("app.services", level="WARNING"):
            self.assertEqual(self._call(wait_ms=310), "有依据的回答")
        self.assertEqual(slow_payload, json.loads(self.requests[1].content))

    def test_timeout_propagates_once_with_unobserved_body(self):
        with self.assertLogs("app.services", level="WARNING") as logs:
            with self.assertRaises(httpx.ReadTimeout):
                self._call(wait_ms=45000, timeout=True)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(logs.records[0].getMessage(),
                         "echoHttpSlow outcome=failed totalMs=45063 tcpMs=23 tlsMs=31 "
                         "writeMs=9 headersMs=45000 bodyMs=None")

    def test_missing_trace_is_not_reported_as_zero(self):
        with self.assertLogs("app.services", level="WARNING") as logs:
            self.assertEqual(self._call(wait_ms=3100, trace_enabled=False), "有依据的回答")
        self.assertIn("tcpMs=None tlsMs=None writeMs=None headersMs=None bodyMs=None",
                      logs.records[0].getMessage())

    def test_echo_timeline_combines_http_phases_without_request_data(self):
        from app.services.echo_provider_timing import observe_echo_request

        with self.assertLogs("uvicorn.error.echo_timing", level="INFO") as logs:
            with observe_echo_request("a" * 32):
                self._call(wait_ms=310)
        line, = [r.getMessage() for r in logs.records]
        for field in ("tcpMs=23", "tlsMs=31", "headersMs=310", "bodyMs=68", "httpCalls=1"):
            self.assertIn(field, line)
        for value in ("provider.invalid", "private-key", "私人资料", "sensitive", "本人原问"):
            self.assertNotIn(value, line)

    def test_timing_failures_do_not_replace_business_outcome(self):
        from app.services.echo_provider_timing import observe_echo_request

        with patch("app.services.echo_provider_timing._timeline.info", side_effect=RuntimeError("log unavailable")):
            with observe_echo_request("1" * 32):
                self.assertEqual(self._call(wait_ms=310), "有依据的回答")
            with self.assertRaisesRegex(ValueError, "original"):
                with observe_echo_request("2" * 32):
                    raise ValueError("original")

    def test_parallel_request_stats_do_not_leak_between_threads(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from app.services.echo_provider_timing import observe_echo_request, echo_phase

        barrier = Barrier(2)
        def measure(key):
            with observe_echo_request(key * 32):
                with echo_phase("embedding" if key == "a" else "lexical"):
                    barrier.wait(timeout=5)

        with self.assertLogs("uvicorn.error.echo_timing", level="INFO") as logs:
            with ThreadPoolExecutor(max_workers=2) as pool:
                list(pool.map(measure, ("a", "b")))
            with echo_phase("embedding"):
                pass
        self.assertEqual(len(logs.records), 2)
        a, b = sorted(r.getMessage() for r in logs.records)
        self.assertIn("a" * 32, a)
        self.assertIn("embeddingMs=", a)
        self.assertNotIn("lexicalMs=", a)
        self.assertIn("lexicalMs=", b)
        self.assertNotIn("embeddingMs=", b)
