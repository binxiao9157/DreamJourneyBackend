from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import logging
import secrets
from time import monotonic_ns
from typing import Any, Callable, Dict, Mapping, Optional
from urllib.parse import urlparse, urlunparse

from app.services.family_echo_access import binding_is_current
from app.core.config import Settings
from app.services.realtime_voice_search import RealtimeSearchFrames
from app.domain.owner_truth.source_commands import OwnerTruthCommandContext
from app.services.owner_truth_memory_projection import OwnerTruthMemoryProjectionService


_timing_logger = logging.getLogger(__name__ + ".timing")
_timing_logger.setLevel(logging.INFO)


class RealtimeVoiceProxyError(ValueError):
    def __init__(self, code: str, *, retryable: bool = False):
        super().__init__(code)
        self.code = code
        self.retryable = retryable


class RealtimeVoiceUpstreamUnavailable(RuntimeError):
    pass


class RealtimeVoiceAuthorizationRevoked(RuntimeError):
    pass


class RealtimeVoiceTrafficLimitExceeded(RuntimeError):
    pass


class _ConnectionFinish:
    """Per socket. A session end (152) never ends a reusable connection."""

    def __init__(self) -> None:
        self._connection: bytes | None = None
        self._ambiguous = False
        self.up_ns: int | None = None
        self.down_ns: int | None = None
        self.response_ns: int | None = None
        self.session_up_ns: int | None = None
        self.session_down_ns: int | None = None
        self.matched = False

    @staticmethod
    def _event(data: bytes, kind: int) -> int | None:
        if (len(data) < 8 or data[0] >> 4 != 1 or data[1] >> 4 != kind
                or not (data[1] & 4) or (data[0] & 15) == 0):
            return None
        offset = 4 * (data[0] & 15) + (4 if (data[1] & 3) in (1, 3) else 0)
        if len(data) < offset + 4:
            return None
        return int.from_bytes(data[offset:offset + 4], "big")

    def forwarded_up(self, frame: bytes, at: int) -> None:
        event = self._event(frame, 1)
        if event == 102:
            self.session_up_ns = at
        if event == 2:
            if (self.up_ns is not None or not self._connection
                    or frame[:4] != b"\x11\x14\x10\x00" or frame[8:] != b"\x00\x00\x00\x02{}"):
                self._ambiguous = True
            if self.up_ns is None:
                self.up_ns = at

    def forwarded_down(self, frame: bytes, received: int, at: int) -> bool:
        event = self._event(frame, 9)
        if event == 152:
            self.session_down_ns = at
        if event not in (50, 52):
            return False
        if event == 52:
            self.response_ns = received
            self.down_ns = at
        # Only the documented uncompressed, empty JSON acknowledgement
        # with a matching length-delimited connection ID can complete early.
        size = int.from_bytes(frame[8:12], "big")
        if (frame[:4] != b"\x11\x94\x10\x00" or not 1 <= size <= 128
                or len(frame) != size + 18 or frame[-6:] != b"\x00\x00\x00\x02{}"):
            self._ambiguous = True
            return False
        identity = frame[12:12 + size]
        if event == 50:
            if self._connection is not None:
                self._ambiguous = True
            self._connection = identity
            return False
        if self.up_ns is None or received < self.up_ns or self._connection != identity:
            self._ambiguous = True
        self.matched = not self._ambiguous
        return self.matched


class _RealtimeVoiceTrafficBudget:
    def __init__(self, *, max_frame_bytes: int, max_session_bytes: int):
        self.max_frame_bytes = max(1, int(max_frame_bytes))
        self.max_session_bytes = max(self.max_frame_bytes, int(max_session_bytes))
        self.consumed_bytes = 0
        self.finish = _ConnectionFinish()
        self.last_uplink_ns: int | None = None
        self.last_downlink_ns: int | None = None

    def consume(self, message: Any) -> None:
        size = len(message) if isinstance(message, bytes) else len(str(message).encode("utf-8"))
        if size > self.max_frame_bytes:
            raise RealtimeVoiceTrafficLimitExceeded("realtime voice frame limit exceeded")
        self.consumed_bytes += size
        if self.consumed_bytes > self.max_session_bytes:
            raise RealtimeVoiceTrafficLimitExceeded("realtime voice session limit exceeded")


class RealtimeVoiceSessionBroker:
    REQUIRED_PROPERTIES = ("scope", "ttl", "audience", "revocation")
    TICKET_HEADER = "X-DreamJourney-Voice-Session"

    def __init__(
        self,
        settings: Settings,
        store: Any,
        *,
        now: Optional[Callable[[], datetime]] = None,
    ):
        self.settings = settings
        self.store = store
        self._now = now or (lambda: datetime.now(timezone.utc))

    def capability_descriptor(self) -> Dict[str, Any]:
        reason = self._configuration_block_reason()
        if reason is not None:
            return self._blocked_descriptor(reason)
        return {
            "status": "ready",
            "capability": "realtimeVoice",
            "provider": "volcengineViaDreamJourneyProxy",
            "credentialMode": "oneTimeBackendProxyTicket",
            "accessPath": "backendRealtimeProxy",
            "mobileDirectAllowed": False,
            "brokerStatus": "verified",
            "providerReady": True,
            "releaseVisible": True,
            "retryable": True,
            "decisionReceipt": {
                "decision": "allowBackendRealtimeProxy",
                "reasonCode": "backendProxyContractVerified",
                "requiredProperties": list(self.REQUIRED_PROPERTIES),
                "verifiedProperties": list(self.REQUIRED_PROPERTIES),
                "missingProperties": [],
                "evidenceVersion": "dreamjourney-realtime-voice-proxy-v1",
            },
            "fallback": {"enabled": True, "mode": "text"},
            "contractVersion": 7,
        }

    def issue_runtime_config(
        self,
        *,
        user_id: str,
        auth_session_id: str,
        purpose: str = "echoLive",
        persona_scope: str = "personal",
        target_persona_id: Optional[str] = None,
        product_session_id: Optional[str] = None,
        client_session_id: Optional[str] = None,
        projection_checkpoint: Optional[str] = None,
        context_hash: Optional[str] = None,
        authority_epoch: Optional[int] = None,
        memory_revision: Optional[int] = None,
        session_context: Optional[Mapping[str, Any]] = None,
        diagnostic_stage: Optional[Callable[[str], None]] = None,
    ) -> Dict[str, Any]:
        descriptor = self.capability_descriptor()
        if descriptor["status"] != "ready":
            return descriptor
        if not str(user_id or "").strip() or not str(auth_session_id or "").strip():
            raise RealtimeVoiceProxyError("authenticatedVoiceSessionRequired")

        now = self._now()
        ticket_ttl = max(15, min(int(self.settings.realtime_voice_ticket_ttl_seconds), 300))
        expires_at = now + timedelta(seconds=ticket_ttl)
        raw_ticket = "djv_" + secrets.token_urlsafe(32)
        ticket_hash = self.ticket_hash(raw_ticket)
        ticket_id = "rvs_" + secrets.token_hex(16)
        normalized_client_session_id = str(client_session_id or "").strip()[:128]
        resolved_product_session_id = str(
            product_session_id or normalized_client_session_id or ""
        ).strip()[:128]
        resolved_projection_checkpoint = str(projection_checkpoint or "").strip()
        resolved_context_hash = str(context_hash or "").strip()
        resolved_memory_revision = self._optional_nonnegative_int(memory_revision)
        resolved_provider_context_hash = (
            str(session_context.get("providerContextHash") or "").strip()
            if isinstance(session_context, Mapping)
            else ""
        )
        self._assert_formal_memory_binding_contract(
            projection_checkpoint=resolved_projection_checkpoint,
            context_hash=resolved_context_hash,
            memory_revision=resolved_memory_revision,
            provider_context_hash=resolved_provider_context_hash,
            session_context=session_context,
        )
        resource_profile = self._resource_profile(purpose=purpose)
        record = {
            "ticketId": ticket_id,
            "ticketHash": ticket_hash,
            "userId": str(user_id),
            "authSessionId": str(auth_session_id),
            "status": "issued",
            "scope": "realtimeVoice:connect",
            "audience": "dreamjourney-realtime-voice-proxy",
            "expiresAt": expires_at.isoformat(),
            "createdAt": now.isoformat(),
            "updatedAt": now.isoformat(),
            "contractVersion": 2,
            "purpose": str(purpose or "echoLive"),
            "personaScope": str(persona_scope or "personal"),
            "targetPersonaId": str(target_persona_id or user_id),
            "clientSessionId": normalized_client_session_id,
            "productSessionId": resolved_product_session_id,
            "projectionCheckpoint": resolved_projection_checkpoint,
            "contextHash": resolved_context_hash,
            "providerContextHash": resolved_provider_context_hash,
            "authorityEpoch": authority_epoch,
            "memoryRevision": resolved_memory_revision,
            "resourceProfile": resource_profile["name"],
            "maxSessionSeconds": resource_profile["maxSessionSeconds"],
            "maxSessionBytes": resource_profile["maxSessionBytes"],
        }
        if persona_scope == "family":
            binding = session_context.get("familyAuthorization") if isinstance(session_context, Mapping) else None
            if (not isinstance(binding, Mapping) or binding.get("viewerSubjectId") != user_id
                    or binding.get("ownerSubjectId") != target_persona_id
                    or not binding_is_current(self.store, binding)):
                raise RealtimeVoiceProxyError("echoFamilyQueryNotAuthorized")
            record["familyAuthorization"] = dict(binding)
        if (getattr(self.settings, "owner_truth_live_context_update_enabled", False)
                and purpose == "echoLive" and persona_scope == "personal"
                and str(target_persona_id or user_id) == user_id
                and resolved_product_session_id and resolved_provider_context_hash
                and isinstance(session_context, Mapping)
                and session_context.get("contextUpdateVersion") == 1):
            record["contextUpdateKey"] = secrets.token_hex(32)
        if diagnostic_stage is not None:
            try:
                diagnostic_stage("ticketStoreBegin")
            except Exception:
                pass
        try:
            self.store.issue_realtime_voice_session_ticket(
                record,
                max_concurrent_sessions=max(
                    1,
                    int(self.settings.realtime_voice_max_concurrent_sessions_per_user),
                ),
                now_iso=now.isoformat(),
            )
        except ValueError as exc:
            if "concurrent session limit" in str(exc):
                raise RealtimeVoiceProxyError(
                    "realtimeVoiceConcurrentSessionLimit",
                    retryable=True,
                ) from exc
            if "subject is not active" in str(exc):
                raise RealtimeVoiceProxyError(
                    "realtimeVoiceSubjectUnavailable",
                ) from exc
            raise

        if diagnostic_stage is not None:
            try:
                diagnostic_stage("ticketStoreWriteComplete")
            except Exception:
                pass

        address, uri = self._public_proxy_endpoint()
        response = dict(descriptor)
        response.update(
            {
                "expiresAt": expires_at.isoformat(),
                "expiresInSeconds": ticket_ttl,
                "proxy": {
                    "address": address,
                    "uri": uri,
                    "sessionToken": raw_ticket,
                    "sessionHeader": self.TICKET_HEADER,
                    "sdkClientID": "dreamjourney-realtime-proxy",
                    "sdkClientKey": "proxy-session",
                    "sdkResourceID": "dreamjourney.realtime.proxy",
                    "uid": "dju_" + hashlib.sha256(user_id.encode("utf-8")).hexdigest()[:24],
                },
            }
        )
        if resolved_product_session_id:
            response["echoSession"] = {
                "productSessionId": resolved_product_session_id,
                "targetPersonaId": str(target_persona_id or user_id),
                "projectionCheckpoint": resolved_projection_checkpoint,
                "authorityEpoch": authority_epoch,
                "memoryRevision": resolved_memory_revision,
                "contextHash": resolved_context_hash,
                "providerContextHash": resolved_provider_context_hash,
            }
        if isinstance(session_context, Mapping):
            response["sessionContext"] = dict(session_context)
            response["sessionContext"].pop("contextUpdateVersion", None)
        if record.get("contextUpdateKey"):
            response["contextUpdate"] = {"version": 1, "ticketId": ticket_id}
        return response

    def consume(self, raw_ticket: str) -> Optional[Dict[str, Any]]:
        if self.capability_descriptor()["status"] != "ready":
            return None
        normalized = str(raw_ticket or "").strip()
        if not normalized.startswith("djv_") or len(normalized) < 32:
            return None
        now = self._now()
        max_seconds = self._bounded_session_seconds(
            self.settings.realtime_voice_max_session_seconds
        )
        lease = self.store.consume_realtime_voice_session_ticket(
            self.ticket_hash(normalized),
            now_iso=now.isoformat(),
            session_expires_at_iso=(now + timedelta(seconds=max_seconds)).isoformat(),
        )
        if lease is not None and not self._is_target_authority_current(lease):
            self.release(lease, reason="authorityEpochChangedBeforeConnect")
            return None
        return lease

    def _resource_profile(self, *, purpose: str) -> Dict[str, Any]:
        use_long_live = (
            str(purpose or "") == "echoLive"
            and bool(self.settings.owner_truth_live_long_memory_pipeline_enabled)
            and bool(self.settings.realtime_voice_long_live_profile_enabled)
        )
        if use_long_live:
            return {
                "name": "echoLiveLongMemoryV1",
                "maxSessionSeconds": self._bounded_session_seconds(
                    self.settings.realtime_voice_long_live_max_session_seconds
                ),
                "maxSessionBytes": self._bounded_session_bytes(
                    self.settings.realtime_voice_long_live_max_session_bytes
                ),
            }
        return {
            "name": "default",
            "maxSessionSeconds": self._bounded_session_seconds(
                self.settings.realtime_voice_max_session_seconds
            ),
            "maxSessionBytes": self._bounded_session_bytes(
                self.settings.realtime_voice_max_session_bytes
            ),
        }

    @staticmethod
    def _bounded_session_seconds(value: Any) -> int:
        return max(60, min(int(value), 4 * 60 * 60))

    def _bounded_session_bytes(self, value: Any) -> int:
        return max(int(self.settings.realtime_voice_max_frame_bytes), int(value))

    def release(self, lease: Dict[str, Any], *, reason: str) -> None:
        ticket_id = str(lease.get("ticketId") or "")
        if not ticket_id:
            return
        self.store.release_realtime_voice_session_ticket(
            ticket_id,
            released_at_iso=self._now().isoformat(),
            reason=reason,
        )

    def is_lease_authorized(self, lease: Dict[str, Any]) -> bool:
        if self.capability_descriptor()["status"] != "ready":
            return False
        expires_at = self._parse_datetime(str(lease.get("expiresAt") or ""))
        if expires_at is None or expires_at <= self._now():
            return False
        if not self._is_target_authority_current(lease):
            return False
        return bool(
            self.store.is_realtime_voice_auth_session_active(
                str(lease.get("authSessionId") or ""),
                str(lease.get("userId") or ""),
            )
        )

    def _is_target_authority_current(self, lease: Mapping[str, Any]) -> bool:
        """Re-check the snapshot owner before keeping a provider stream alive."""

        if lease.get("personaScope") == "family":
            binding = lease.get("familyAuthorization")
            if (not isinstance(binding, Mapping) or binding.get("viewerSubjectId") != lease.get("userId")
                    or binding.get("ownerSubjectId") != lease.get("targetPersonaId")
                    or not binding_is_current(self.store, binding)):
                return False
        raw_epoch = lease.get("authorityEpoch")
        target_persona_id = str(lease.get("targetPersonaId") or "").strip()
        if raw_epoch is None or not target_persona_id:
            # Older non-Live callers have no memory authority binding.
            return True
        try:
            expected_epoch = int(raw_epoch)
        except (TypeError, ValueError):
            return False
        getter = getattr(self.store, "get_owner_truth_vault", None)
        if not callable(getter):
            return False
        vault = getter(target_persona_id)
        if not isinstance(vault, Mapping):
            return False
        try:
            current_epoch = int(vault.get("authorityEpoch") or 0)
        except (TypeError, ValueError):
            return False
        authority_current = (
            str(vault.get("ownerSubjectId") or "") == target_persona_id
            and str(vault.get("status") or "active") == "active"
            and current_epoch == expected_epoch
        )
        if not authority_current:
            return False
        return self._is_formal_memory_binding_current(
            lease,
            target_persona_id=target_persona_id,
            expected_authority_epoch=expected_epoch,
        )

    def _is_formal_memory_binding_current(
        self,
        lease: Mapping[str, Any],
        *,
        target_persona_id: str,
        expected_authority_epoch: int,
    ) -> bool:
        """Fence an active Live stream when its formal-fact snapshot changes.

        Older generic voice tickets have no formal-memory fields and remain
        valid under their previous contract. A Live ticket with any snapshot
        binding, however, must retain all three keys. A lightweight projection
        read every configured authorization interval avoids rebuilding or
        sending an external model prompt for each audio turn.
        """

        checkpoint = str(lease.get("projectionCheckpoint") or "").strip()
        context_hash = str(lease.get("contextHash") or "").strip()
        if not checkpoint and not context_hash and lease.get("memoryRevision") is None:
            return True
        expected_revision = self._optional_nonnegative_int(lease.get("memoryRevision"))
        if not checkpoint or not context_hash or expected_revision is None:
            return False
        try:
            projection = OwnerTruthMemoryProjectionService(self.store).read(
                context=OwnerTruthCommandContext(
                    vault_id=target_persona_id,
                    owner_subject_id=target_persona_id,
                    actor_subject_id=target_persona_id,
                )
            )
        except Exception:
            return False
        try:
            current_revision = int(projection.get("memoryRevision"))
            current_epoch = int(projection.get("authorityEpoch"))
        except (AttributeError, TypeError, ValueError):
            return False
        return (
            str(projection.get("state") or "") == "ready"
            and str(projection.get("rightsState") or "") == "active"
            and str(projection.get("checkpoint") or "") == checkpoint
            and current_revision == expected_revision
            and current_epoch == expected_authority_epoch
        )

    @staticmethod
    def _optional_nonnegative_int(value: object) -> int | None:
        if value is None or value == "":
            return None
        if isinstance(value, bool):
            raise RealtimeVoiceProxyError("realtimeVoiceFormalMemoryBindingInvalid")
        try:
            normalized = int(value)
        except (TypeError, ValueError) as error:
            raise RealtimeVoiceProxyError("realtimeVoiceFormalMemoryBindingInvalid") from error
        if normalized < 0:
            raise RealtimeVoiceProxyError("realtimeVoiceFormalMemoryBindingInvalid")
        return normalized

    @staticmethod
    def _assert_formal_memory_binding_contract(
        *,
        projection_checkpoint: str,
        context_hash: str,
        memory_revision: int | None,
        provider_context_hash: str,
        session_context: Optional[Mapping[str, Any]],
    ) -> None:
        """Reject mismatched ticket and injected snapshot contracts at issue time."""

        binding_values = (projection_checkpoint, context_hash, memory_revision)
        has_binding = any(value not in {None, ""} for value in binding_values)
        if not has_binding:
            return
        if (
            not projection_checkpoint
            or not context_hash
            or memory_revision is None
            or not provider_context_hash
        ):
            raise RealtimeVoiceProxyError("realtimeVoiceFormalMemoryBindingInvalid")
        if not isinstance(session_context, Mapping):
            raise RealtimeVoiceProxyError("realtimeVoiceFormalMemoryBindingInvalid")
        snapshot = session_context.get("formalMemorySnapshot")
        if not isinstance(snapshot, Mapping):
            raise RealtimeVoiceProxyError("realtimeVoiceFormalMemoryBindingInvalid")
        provider_role_text = str(session_context.get("providerRoleText") or "")
        expected_provider_context_hash = "sha256:" + hashlib.sha256(
            provider_role_text.encode("utf-8")
        ).hexdigest()
        if (
            str(snapshot.get("projectionCheckpoint") or "") != projection_checkpoint
            or str(snapshot.get("contextHash") or "") != context_hash
            or snapshot.get("memoryRevision") != memory_revision
            or str(snapshot.get("providerContextHash") or "") != provider_context_hash
            or provider_role_text != str(snapshot.get("providerRoleText") or "")
            or provider_context_hash != expected_provider_context_hash
        ):
            raise RealtimeVoiceProxyError("realtimeVoiceFormalMemoryBindingInvalid")

    def upstream_url(self) -> str:
        address = str(self.settings.volcengine_realtime_address or "").strip().rstrip("/")
        uri = "/" + str(self.settings.volcengine_realtime_uri or "").strip().lstrip("/")
        parsed = urlparse(address)
        if parsed.scheme != "wss" or not parsed.netloc or parsed.username or parsed.password:
            raise RealtimeVoiceProxyError("realtimeVoiceUpstreamURLInvalid")
        if parsed.query or parsed.fragment:
            raise RealtimeVoiceProxyError("realtimeVoiceUpstreamURLInvalid")
        return address + uri

    def upstream_headers(self) -> Dict[str, str]:
        return {
            "X-Api-App-ID": str(self.settings.volcengine_app_id or ""),
            "X-Api-Access-Key": str(self.settings.volcengine_app_token or ""),
            "X-Api-Resource-Id": str(self.settings.volcengine_realtime_resource_id or ""),
            "X-Api-App-Key": str(self.settings.volcengine_app_key or ""),
            "X-Api-Connect-Id": secrets.token_hex(16),
        }

    async def relay(
        self,
        client: Any,
        lease: Dict[str, Any],
        *,
        connector: Optional[Callable[..., Any]] = None,
    ) -> str:
        if connector is None:
            try:
                from websockets.asyncio.client import connect as connector
            except ImportError as exc:  # pragma: no cover
                raise RealtimeVoiceUpstreamUnavailable("websocket client unavailable") from exc
        started_ns = monotonic_ns()
        pump_end_ns = None
        close_sent_ns = None
        close_origin = "openFailed"
        traffic_budget = None
        try:
            traffic_budget = _RealtimeVoiceTrafficBudget(
                max_frame_bytes=self.settings.realtime_voice_max_frame_bytes,
                max_session_bytes=int(
                    lease.get("maxSessionBytes")
                    or self.settings.realtime_voice_max_session_bytes
                ),
            )
            upstream_context = connector(
                self.upstream_url(),
                additional_headers=self.upstream_headers(),
                open_timeout=max(
                    1.0,
                    float(self.settings.realtime_voice_upstream_connect_timeout_seconds),
                ),
                ping_interval=20,
                ping_timeout=20,
                close_timeout=5,
                max_size=max(1, int(self.settings.realtime_voice_max_frame_bytes)),
                compression=None,
            )
            async with upstream_context as upstream:
                uplink = asyncio.create_task(
                    self._client_to_upstream(client, upstream, traffic_budget, lease=lease)
                )
                downlink = asyncio.create_task(
                    self._upstream_to_client(upstream, client, traffic_budget)
                )
                auth = asyncio.create_task(self._watch_authorization(lease))
                tasks = (auth, uplink, downlink)
                close_origin = "cancelled"
                try:
                    done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                    close_origin = "auth" if auth in done else "client" if uplink in done else "upstream"
                finally:
                    pump_end_ns = monotonic_ns()
                    for task in tasks:
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                # Keep policy and transport failures on the route's error paths.
                for task in tasks:
                    if not task.cancelled():
                        task.result()
                if any(task.cancelled() for task in done):
                    raise asyncio.CancelledError()
                if uplink in done:
                    return "clientDisconnected"
                # A clean upstream EOF ends the websocket, not an individual
                # utterance. Deliver the last frame before closing downstream.
                await client.close(code=1000, reason="voice upstream closed")
                close_sent_ns = monotonic_ns()
                return "upstreamClosed"
        except RealtimeVoiceAuthorizationRevoked:
            raise
        except RealtimeVoiceTrafficLimitExceeded:
            raise
        except Exception as exc:
            raise RealtimeVoiceUpstreamUnavailable("realtime voice upstream unavailable") from exc
        finally:
            # Relative timings only. Never log the ticket, frames, user or lease.
            def elapsed(ns: int | None) -> int:
                return -1 if ns is None else (ns - started_ns) // 1_000_000

            if traffic_budget is not None:
                # Uvicorn's default config handles server logs but leaves the
                # application logger without a handler. Emit once, never the lease.
                logger = _timing_logger if _timing_logger.hasHandlers() else logging.getLogger("uvicorn.error")
                logger.info(
                    "voiceRelayEnd origin=%s lastUpMs=%s lastDownMs=%s pumpEndMs=%s "
                    "cleanCloseMs=%s exitMs=%s",
                    close_origin,
                    elapsed(traffic_budget.last_uplink_ns),
                    elapsed(traffic_budget.last_downlink_ns),
                    elapsed(pump_end_ns),
                    elapsed(close_sent_ns),
                    elapsed(monotonic_ns()),
                )
                finish = traffic_budget.finish
                if finish.up_ns is not None or finish.down_ns is not None or finish.session_up_ns is not None:
                    logger.info(
                        "voiceRelayFinish finishUpMs=%d finishDownMs=%d responseMs=%d sessionUpMs=%d sessionDownMs=%d matched=%d",
                        elapsed(finish.up_ns), elapsed(finish.down_ns), elapsed(finish.response_ns),
                        elapsed(finish.session_up_ns), elapsed(finish.session_down_ns), int(finish.matched),
                    )

    async def _client_to_upstream(
        self,
        client: Any,
        upstream: Any,
        traffic_budget: _RealtimeVoiceTrafficBudget,
        *,
        lease: Optional[Dict[str, Any]] = None,
    ) -> None:
        from app.services.realtime_voice_context import RealtimeContextFrames
        search_frames = RealtimeSearchFrames(self.settings, lease)
        context_frames = RealtimeContextFrames(lease)
        while True:
            message = await client.receive()
            message_type = str(message.get("type") or "")
            if message_type == "websocket.disconnect":
                return
            if message.get("bytes") is not None:
                original = message["bytes"]
                traffic_budget.consume(original)
                forwarded = search_frames.transform(original)
                before_sequence = context_frames.next_sequence
                forwarded = context_frames.transform(forwarded)
                if forwarded is None:
                    continue
                if context_frames.next_sequence != before_sequence:
                    # Use the existing authority fence again immediately before applying.
                    if not await asyncio.to_thread(self.is_lease_authorized, lease):
                        raise RealtimeVoiceAuthorizationRevoked("realtime voice authorization revoked")
                # Charge additional serialized bytes without charging original twice.
                if len(forwarded) > traffic_budget.max_frame_bytes:
                    raise RealtimeVoiceTrafficLimitExceeded("realtime voice frame limit exceeded")
                if len(forwarded) > len(original):
                    traffic_budget.consume(b"x" * (len(forwarded) - len(original)))
                await upstream.send(forwarded)
                traffic_budget.last_uplink_ns = monotonic_ns()
                traffic_budget.finish.forwarded_up(forwarded, traffic_budget.last_uplink_ns)
            elif message.get("text") is not None:
                traffic_budget.consume(message["text"])
                await upstream.send(message["text"])
                traffic_budget.last_uplink_ns = monotonic_ns()

    @staticmethod
    async def _upstream_to_client(
        upstream: Any,
        client: Any,
        traffic_budget: _RealtimeVoiceTrafficBudget,
    ) -> None:
        async for message in upstream:
            received = monotonic_ns()
            traffic_budget.consume(message)
            if isinstance(message, bytes):
                await client.send_bytes(message)
            else:
                await client.send_text(str(message))
            traffic_budget.last_downlink_ns = monotonic_ns()
            if isinstance(message, bytes) and traffic_budget.finish.forwarded_down(
                message, received, traffic_budget.last_downlink_ns
            ):
                # A terminal ACK has already reached the downstream transport.
                # Finish via the same cleanup and close path used on upstream EOF.
                return

    async def _watch_authorization(self, lease: Dict[str, Any]) -> None:
        interval = max(2.0, float(self.settings.realtime_voice_auth_recheck_seconds))
        while True:
            await asyncio.sleep(interval)
            authorized = await asyncio.to_thread(self.is_lease_authorized, lease)
            if not authorized:
                raise RealtimeVoiceAuthorizationRevoked("realtime voice authorization revoked")

    def _configuration_block_reason(self) -> Optional[str]:
        if not self.settings.realtime_voice_proxy_enabled:
            return "backendRealtimeProxyDisabled"
        if not all(
            str(value or "").strip()
            for value in (
                self.settings.volcengine_app_id,
                self.settings.volcengine_app_key,
                self.settings.volcengine_app_token,
                self.settings.volcengine_realtime_resource_id,
            )
        ):
            return "providerConfigurationIncomplete"
        try:
            self._public_proxy_endpoint()
            self.upstream_url()
        except RealtimeVoiceProxyError:
            return "realtimeVoiceProxyURLInvalid"
        return None

    def _blocked_descriptor(self, reason: str) -> Dict[str, Any]:
        return {
            "status": "blocked",
            "capability": "realtimeVoice",
            "provider": "volcengine",
            "credentialMode": "blockedStaticCredential",
            "accessPath": "backendProxyOrText",
            "mobileDirectAllowed": False,
            "brokerStatus": "providerContractNotVerified",
            "providerReady": False,
            "releaseVisible": False,
            "retryable": False,
            "decisionReceipt": {
                "decision": "keepDirectMobileClosed",
                "reasonCode": (
                    "scopedSessionCredentialContractNotVerified"
                    if reason == "backendRealtimeProxyDisabled"
                    else reason
                ),
                "requiredProperties": list(self.REQUIRED_PROPERTIES),
                "verifiedProperties": [],
                "missingProperties": list(self.REQUIRED_PROPERTIES),
                "evidenceVersion": "dreamjourney-realtime-voice-proxy-v1",
            },
            "fallback": {"enabled": True, "mode": "backendProxyOrText"},
            "contractVersion": 6,
        }

    def _public_proxy_endpoint(self) -> tuple[str, str]:
        parsed = urlparse(str(self.settings.public_base_url or "").strip())
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise RealtimeVoiceProxyError("realtimeVoicePublicURLInvalid")
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise RealtimeVoiceProxyError("realtimeVoicePublicURLInvalid")
        websocket_scheme = "wss" if parsed.scheme == "https" else "ws"
        address = urlunparse((websocket_scheme, parsed.netloc, "", "", "", ""))
        base_path = parsed.path.rstrip("/")
        return address, f"{base_path}/voice/realtime-stream"

    @staticmethod
    def ticket_hash(raw_ticket: str) -> str:
        return hashlib.sha256(raw_ticket.encode("utf-8")).hexdigest()

    @staticmethod
    def _parse_datetime(value: str) -> Optional[datetime]:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
