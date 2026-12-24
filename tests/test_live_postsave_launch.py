"""A scheduling hint must never replace the authorization or ticket transaction."""
import asyncio
from contextlib import contextmanager
from types import SimpleNamespace
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

import app.main as main


class LivePostSaveLaunchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.open_units = 0
        self.probe = Mock(return_value=False)
        self.auth = Mock()
        self.auth.resolve_access_token.return_value = {"userId": "owner"}
        store = SimpleNamespace(live_owner_projection_pending=self.probe,
                                request_unit_of_work=self.unit)
        for change in (patch.object(main, "store", store),
                       patch.object(main, "_auth_session_service", return_value=self.auth)):
            change.start()
            self.addCleanup(change.stop)
        self.request = SimpleNamespace(
            url=SimpleNamespace(path="/voice/realtime-token"), method="POST",
            headers={"authorization": "Bearer local", "content-type": "application/json"},
            state=SimpleNamespace(voice_launch_started_at=time.perf_counter(),
                                  voice_launch_trace_id="local-test"),
            body=AsyncMock(return_value=b'{"userId":"owner"}'),
            is_disconnected=AsyncMock(return_value=False),
        )
        self.route = AsyncMock(return_value=SimpleNamespace(status_code=200, headers={}))

    @contextmanager
    def unit(self, **kwargs):
        self.open_units += 1
        try:
            yield SimpleNamespace(committed=True, mark_rollback=Mock())
        finally:
            self.open_units -= 1

    async def run_request(self):
        return await main.database_request_unit_of_work(self.request, self.route)

    async def test_hold_outside_transaction_and_dispatch_once(self):
        self.probe.side_effect = [True, True, False]

        async def tick(delay):
            self.assertGreater(delay, 0)
            self.assertEqual(self.open_units, 0)
            self.route.assert_not_called()

        with patch.object(asyncio, "sleep", side_effect=tick) as sleep:
            await self.run_request()
        self.assertEqual(sleep.await_count, 2)
        self.assertEqual(self.probe.call_count, 3)
        self.assertEqual(self.open_units, 0)
        self.route.assert_awaited_once_with(self.request)

    async def test_disconnect_during_wait_prevents_issuance(self):
        self.probe.return_value = True
        self.request.is_disconnected.side_effect = [False, True]
        with patch.object(asyncio, "sleep", new_callable=AsyncMock):
            response = await self.run_request()
        self.assertEqual(response.status_code, 499)
        self.route.assert_not_called()
        self.assertEqual(self.open_units, 0)

    async def test_cancelled_wait_does_not_dispatch(self):
        self.probe.return_value = True
        with patch.object(asyncio, "sleep", side_effect=asyncio.CancelledError):
            with self.assertRaises(asyncio.CancelledError):
                await self.run_request()
        self.route.assert_not_called()
        self.assertEqual(self.open_units, 0)

    async def test_expiry_does_not_extend_budget_or_replay_503(self):
        self.request.state.voice_launch_started_at -= 11
        self.route.return_value = SimpleNamespace(status_code=503, headers={})
        response = await self.run_request()
        self.assertEqual(response.status_code, 503)
        self.route.assert_awaited_once()
        self.probe.assert_not_called()

    async def test_ready_does_not_wait(self):
        with patch.object(asyncio, "sleep", new_callable=AsyncMock) as sleep:
            await self.run_request()
        sleep.assert_not_awaited()
        self.probe.assert_called_once_with("owner")

    async def test_family_mismatch_or_invalid_session_never_probes(self):
        for body in (b'{"userId":"owner","personaScope":"family"}',
                     b'{"userId":"owner","targetPersonaId":"other"}',
                     b'{"userId":"other"}', b'{"userId":"owner","purpose":"visitor"}'):
            self.request.body.return_value = body
            await self.run_request()
        self.request.body.return_value = b'{"userId":"owner"}'
        self.auth.resolve_access_token.return_value = None
        await self.run_request()
        self.probe.assert_not_called()
        self.assertEqual(self.route.await_count, 5)

    async def test_context_updates_and_non_voice_requests_unchanged(self):
        for path in ("/voice/realtime-context", "/health"):
            self.request.url.path = path
            await self.run_request()
        self.request.body.assert_not_awaited()
        # The answer middleware reads the body to select the turn-owned
        # transaction, but must not invoke the voice readiness probe.
        self.request.url.path = "/echo/answers"
        await self.run_request()
        self.request.body.assert_awaited_once()
        self.probe.assert_not_called()
        self.assertEqual(self.route.await_count, 3)

    async def test_disconnect_during_last_read_prevents_dispatch(self):
        self.request.is_disconnected.side_effect = [False, True]
        self.assertEqual((await self.run_request()).status_code, 499)
        self.route.assert_not_called()
        self.assertEqual(self.open_units, 0)

    async def test_expired_session_during_wait_returns_to_auth_without_new_probe(self):
        self.probe.return_value = True
        self.auth.resolve_access_token.side_effect = [{"userId": "owner"}, None]
        self.route.return_value = SimpleNamespace(status_code=401, headers={})
        with patch.object(asyncio, "sleep", new_callable=AsyncMock):
            self.assertEqual((await self.run_request()).status_code, 401)
        self.probe.assert_called_once_with("owner")
        self.route.assert_awaited_once()
