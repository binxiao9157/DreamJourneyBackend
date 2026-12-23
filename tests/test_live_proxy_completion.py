import asyncio
from contextlib import asynccontextmanager
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from app.core.config import Settings
from app.services.realtime_voice_proxy import (
    RealtimeVoiceAuthorizationRevoked,
    RealtimeVoiceSessionBroker,
    RealtimeVoiceTrafficLimitExceeded,
    RealtimeVoiceUpstreamUnavailable,
)


class LiveProxyCompletionTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.broker = RealtimeVoiceSessionBroker(Settings(
            store_backend="memory", volcengine_app_id="test",
            volcengine_app_key="test", volcengine_app_token="test",
            realtime_voice_max_frame_bytes=32,
        ), None)
        self.client = AsyncMock()
        self.client.receive.side_effect = self.idle
        self.events = []

    async def idle(self, *args):
        try:
            await asyncio.Event().wait()
        finally:
            self.events.append("receiver stopped")

    @asynccontextmanager
    async def connect(self, *args, **kw):
        try:
            yield self.frames()
        finally:
            self.events.append("connector cleanup")

    async def frames(self):
        yield b"last audio"
        yield "done"

    async def relay(self):
        return await asyncio.wait_for(self.broker.relay(self.client, {}, connector=self.connect), 1)

    async def test_last_frame_then_explicit_close_before_connector_cleanup(self):
        self.client.send_bytes.side_effect = lambda frame: self.events.append(frame)
        self.client.send_text.side_effect = lambda text: self.events.append(text)
        self.client.close.side_effect = lambda **kw: self.events.append(kw["code"])
        self.assertEqual(await self.relay(), "upstreamClosed")
        self.assertEqual(self.events, [b"last audio", "done", "receiver stopped", 1000, "connector cleanup"])

    async def test_client_disconnect_does_not_close_twice(self):
        async def waiting():
            await self.idle()
            yield b"unreachable"
        self.frames = waiting
        self.client.receive.side_effect = [{"type": "websocket.disconnect"}]
        self.assertEqual(await self.relay(), "clientDisconnected")
        self.client.close.assert_not_awaited()

    async def test_failures_are_not_normal_closure(self):
        for reason, expected in [(ValueError, RealtimeVoiceUpstreamUnavailable),
                                 (RealtimeVoiceAuthorizationRevoked, RealtimeVoiceAuthorizationRevoked),
                                 (RealtimeVoiceTrafficLimitExceeded, RealtimeVoiceTrafficLimitExceeded)]:
            async def failed():
                raise reason("failed")
                yield
            self.frames = failed
            with self.assertRaises(expected):
                await self.relay()
            self.client.close.assert_not_awaited()

    async def test_outer_cancellation_drains_both_pumps_and_watcher(self):
        running = asyncio.Event()

        async def waiting():
            running.set()
            await self.idle()
            yield
        self.frames = waiting
        self.broker._watch_authorization = self.idle
        task = asyncio.create_task(self.broker.relay(self.client, {}, connector=self.connect))
        await asyncio.wait_for(running.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(self.events.count("receiver stopped"), 3)
        self.client.close.assert_not_awaited()

    async def test_end_metrics_do_not_log_frames_or_ticket(self):
        # Keep the receive open after the first frame, just like a live phone.
        sent = False

        async def receive():
            nonlocal sent
            if sent:
                await self.idle()
            sent = True
            return {"bytes": b"opaque-input"}

        class Peer:
            def __aiter__(peer):
                return self.frames()

            async def send(peer, frame):
                self.assertEqual(frame, b"opaque-input")

        @asynccontextmanager
        async def connect(*args, **kwargs):
            yield Peer()

        self.client.receive.side_effect = receive
        with self.assertLogs("app.services.realtime_voice_proxy", level="INFO") as log:
            await self.broker.relay(self.client, {"ticketId": "private-id"}, connector=connect)
        self.assertEqual(len(log.output), 1)
        self.assertRegex(log.output[0], r"origin=upstream lastUpMs=\d+ lastDownMs=\d+ pumpEndMs=\d+ cleanCloseMs=\d+ exitMs=\d+$")
        for secret in ["private-id", "opaque-input", "last audio"]:
            self.assertNotIn(secret, log.output[0])

    async def test_no_application_handler_still_records_timing_on_server_logger(self):
        from unittest.mock import patch
        from app.services.realtime_voice_proxy import _timing_logger
        with patch.object(_timing_logger, "hasHandlers", return_value=False):
            with self.assertLogs("uvicorn.error", level="INFO") as log:
                self.assertEqual(await self.relay(), "upstreamClosed")
        self.assertEqual(len(log.output), 1)
        self.assertIn("voiceRelayEnd origin=upstream", log.output[0])
        self.assertNotIn("last audio", log.output[0])
        self.assertNotIn("ticket", log.output[0])

    async def test_explicit_finish_does_not_wait_for_upstream_socket_eof(self):
        await self._exercise_finish("matched")

    async def test_session_finish_is_reusable_and_ambiguous_finishes_do_not_close(self):
        for mode in ("session", "no-request", "different", "truncated", "unknown", "error",
                     "no-start", "out-of-order", "extra-request", "trailing", "wrong-header"):
            with self.subTest(mode=mode):
                await self._exercise_finish(mode)

    async def _exercise_finish(self, mode):
        def packet(event, name=b"priv", payload=b"{}", up=False):
            ref = b"" if event == 2 else len(name).to_bytes(4, "big") + name
            header = b"\x11\x14\x10\x00" if up else b"\x11\x94\x10\x00"
            return header + event.to_bytes(4, "big") + ref + len(payload).to_bytes(4, "big") + payload

        start = packet(50)
        request = packet(2, up=True)
        ack = packet(52)
        if mode == "session":
            request, ack = packet(102, up=True), packet(152)
        if mode == "different":
            ack = packet(52, name=b"other")
        if mode == "truncated":
            ack = ack[:-1]
        if mode == "unknown":
            ack = packet(53)
        if mode == "error":
            ack = packet(52, payload=b'{"error":1}')
        if mode == "trailing":
            ack += b"x"
        if mode == "wrong-header":
            ack = b"\x12" + ack[1:]
        up = [] if mode == "no-request" else [request]
        if mode == "extra-request":
            up.append(packet(2, up=True))
        expected = ([] if mode == "no-start" else [start]) + [b"last-audio", ack]
        ready, sent = asyncio.Event(), asyncio.Event()
        posted = []

        class Peer:
            async def send(peer, frame):
                posted.append(frame)
                if posted == up:
                    sent.set()

            async def __aiter__(peer):
                if mode not in ("no-start", "out-of-order"):
                    yield start
                ready.set()
                if up:
                    await sent.wait()
                if mode == "out-of-order":
                    yield start
                yield b"last-audio"
                yield ack
                if mode == "matched":
                    await asyncio.Event().wait()
                else:
                    yield b"still-open"

        @asynccontextmanager
        async def connect(*args, **kw):
            yield Peer()

        queue = iter(up)

        async def receive():
            await ready.wait()
            item = next(queue, None)
            if item:
                return {"bytes": item}
            await asyncio.Event().wait()

        self.events.clear()
        self.client.reset_mock()
        self.client.receive.side_effect = receive
        self.client.send_bytes.side_effect = self.events.append
        self.client.close.side_effect = lambda **kw: self.events.append(kw["code"])
        with self.assertLogs("app.services.realtime_voice_proxy", level="INFO") as logged:
            result = await asyncio.wait_for(self.broker.relay(self.client, {}, connector=connect), 1)
        self.assertEqual(result, "upstreamClosed")
        self.assertEqual(posted, up)
        if mode != "matched":
            expected.append(b"still-open")
        self.assertEqual(self.events, expected + [1000])
        self.client.close.assert_awaited_once()
        if mode == "matched":
            self.assertRegex(" ".join(logged.output), r"finishUpMs=\d+ .*finishDownMs=\d+ .*matched=1")
        self.assertNotIn("priv", " ".join(logged.output))
