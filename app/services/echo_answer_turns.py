"""Personal Echo retry ledger. Locks are held only for admission or publication, never for TTS/LLM."""
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from uuid import uuid4

from fastapi import HTTPException

from app.services.owner_truth_echo_conversation_context import (
    OwnerTruthEchoConversationContextError, invalid_evidence,
)
from app.services.echo_formal_evidence import internal_text
from app.services.owner_truth_memory_dialogue import question_key


def _deny(code, status=409):
    raise HTTPException(status, detail={"code": code, "retryable": False})


def _observed_ms(raw):
    if raw and len(raw) <= 6 and raw.isascii() and raw.isdecimal() and int(raw) <= 600_000:
        return int(raw)
    return None


def _id(value):
    if not isinstance(value, str) or not value or len(value) > 128 or any(c.isspace() for c in value):
        _deny("invalidEchoIdentifier", 400)
    return value


@contextmanager
def memory_turn(records, lock, key, now):
    with lock:
        for k, v in list(records.items()):
            if v["expires_at"] <= now:
                v.update(body=None, state="expired")
                if v["expires_at"] + timedelta(days=6) <= now:
                    del records[k]
        last = max((r for k, r in records.items() if k[:-1] == key[:-1]),
                   key=lambda r: r["ordinal"], default={})
        row = deepcopy(records.get(key, {}))
        previous = deepcopy(last)
        yield row, previous
        if previous != last:
            last["body"] = previous["body"]
        if row:
            row.setdefault("ordinal", last.get("ordinal", 0) + 1)
            records[key] = row


def expire_turns(cur, *, limit, apply=True, report=False):
    """Bound each retention stage independently. Never return question or answer data."""
    redacted = deleted = 0
    if apply:
        cur.execute("""UPDATE owner_truth.echo_answer_turns SET body=NULL, state='expired'
            WHERE ordinal IN (SELECT ordinal FROM owner_truth.echo_answer_turns
                WHERE expires_at<=now() AND body IS NOT NULL AND forget_at>now()
                ORDER BY expires_at,ordinal LIMIT %s FOR UPDATE SKIP LOCKED)""", (limit,))
        redacted = cur.rowcount
        cur.execute("""DELETE FROM owner_truth.echo_answer_turns WHERE ordinal IN
            (SELECT ordinal FROM owner_truth.echo_answer_turns WHERE forget_at<=now() AND expires_at<=now()
             ORDER BY forget_at,ordinal LIMIT %s FOR UPDATE SKIP LOCKED)""", (limit,))
        deleted = cur.rowcount
    if report:
        cur.execute("""SELECT count(*) FILTER (WHERE forget_at>now()) AS redact,
                       count(*) FILTER (WHERE forget_at<=now()) AS forget,
                       coalesce(extract(epoch FROM now()-min(CASE WHEN body IS NULL THEN forget_at
                                                                 ELSE expires_at END)),0)::bigint AS age
                       FROM owner_truth.echo_answer_turns
                       WHERE expires_at<=now() AND (body IS NOT NULL OR forget_at<=now())""")
        stats = cur.fetchone()
        return dict(redacted=redacted, deleted=deleted, redactionBacklog=stats["redact"],
                    forgetBacklog=stats["forget"], oldestExpiredSeconds=stats["age"])


@contextmanager
def postgres_turn(connection, key, now):
    from psycopg.rows import dict_row
    from psycopg.types.json import Jsonb
    with connection.cursor(row_factory=dict_row) as cur:
        # Protect even an empty scene without holding a lock across model work.
        cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (json.dumps(key[:-1]),))
        cur.execute("""SELECT authority_epoch FROM owner_truth.vaults
            WHERE vault_id=%s AND owner_subject_id=%s AND status='active' FOR SHARE""", key[:2])
        if not cur.fetchone():
            _deny("echoVaultUnavailable", 403)
        cur.execute("""SELECT 1 FROM owner_truth.interview_sessions i
            LEFT JOIN owner_truth.live_recovery_sessions r ON r.session_id=i.id
            WHERE i.vault_id=%s AND i.owner_subject_id=%s AND i.product_session_id=%s
              AND (i.state='ended' OR r.coordinates->>'state' IN ('repairing','frozen')
                   OR (r.coordinates->>'leaseDeadline')::timestamptz <= now()) LIMIT 1""", key[:2]+key[3:4])
        if cur.fetchone():
            _deny("echoSessionClosed")
        expire_turns(cur, limit=64)
        cur.execute("""SELECT * FROM owner_truth.echo_answer_turns
            WHERE vault_id=%s AND owner_subject_id=%s AND persona_scope=%s AND product_session_id=%s
            ORDER BY ordinal DESC LIMIT 1 FOR UPDATE""", key[:-1])
        last = cur.fetchone() or {}
        if last.get("client_turn_id") == key[-1]:
            original = last
        else:
            cur.execute("""SELECT * FROM owner_truth.echo_answer_turns
                WHERE vault_id=%s AND owner_subject_id=%s AND persona_scope=%s AND product_session_id=%s
                  AND client_turn_id=%s FOR UPDATE""", key)
            original = cur.fetchone() or {}
        row = deepcopy(original)
        previous = deepcopy(last)
        yield row, previous
        if previous != last:
            cur.execute("UPDATE owner_truth.echo_answer_turns SET body=%s WHERE ordinal=%s",
                        (Jsonb(previous["body"]), last["ordinal"]))
        if row == original:
            return
        if not original:
            cur.execute("""INSERT INTO owner_truth.echo_answer_turns
                (vault_id,owner_subject_id,persona_scope,product_session_id,client_turn_id,
                 request_hash,authority_epoch,state,body,expires_at,forget_at)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (*key, row["request_hash"], row["authority_epoch"], row["state"],
                 Jsonb(row["body"]), row["expires_at"], now + timedelta(days=7)))
        else:
            cur.execute("""UPDATE owner_truth.echo_answer_turns SET state=%s, body=%s
                WHERE vault_id=%s AND owner_subject_id=%s AND persona_scope=%s AND product_session_id=%s
                AND client_turn_id=%s""", (row["state"], Jsonb(row["body"]) if row["body"] is not None else None, *key))


class EchoTurn:
    def __init__(self, store, context, payload):
        if context is None:
            _deny("echoOwnerRequired", 403)
        self.store, self.context = store, context
        self.session, self.turn = _id(payload.get("productSessionId")), _id(payload.get("clientTurnId"))
        self.key = (context.vault_id, context.owner_subject_id, "personal", self.session, self.turn)
        self.attempt = uuid4().hex
        self.evidence = ()
        self.parent_query = None
        self.missing_previous = False
        self.context_gap = False
        self.asked = ()

    @contextmanager
    def locked(self):
        with self.store.request_unit_of_work(correlation_id=self.attempt, command_id="echoTurn"):
            now = datetime.now(timezone.utc)
            repo = self.store.owner_truth_echo_conversation_context_repository()
            with repo.lock_turn(self.key, now) as (row, last):
                vault = self.store.get_owner_truth_vault(self.context.vault_id) or {}
                if vault and (vault.get("status") != "active" or
                              vault["ownerSubjectId"] != self.context.owner_subject_id):
                    _deny("echoVaultUnavailable", 403)
                epoch = int(vault.get("authorityEpoch", 0))
                if row and (row["expires_at"] <= now or row["authority_epoch"] != epoch or row["state"] == "expired"):
                    row.update(body=None, state="expired")
                else:
                    yield row, last, epoch, now
                    return
        # Reject after committing the redaction. Raising inside the transaction
        # would roll the private body back into storage on every expired read.
        _deny("echoTurnExpired")

    def _check_answer(self, row, last):
        if not row:
            _deny("echoTurnNotFound", 404)
        body = row["body"]
        if row["state"] == "answered":
            if internal_text(body["answer"]["text"]) or invalid_evidence(self.store, self.context, body["evidence"]):
                _deny("echoEvidenceChanged")
            if last["ordinal"] != row["ordinal"] and (
                body.get("delivery") not in {"displayed", "completed"}
                or not last.get("body") or body.get("barrier") != last["body"].get("barrier")
            ):
                _deny("echoTurnSuperseded")
        elif row["ordinal"] != last["ordinal"]:
            _deny("echoTurnSuperseded")
        return body

    def _result(self, row, last, now):
        body = self._check_answer(row, last)
        if row["state"] == "processing" and now.timestamp() >= body["deadline"]:
            row["state"] = "failed"
            body["failureKind"] = "timeout"
        result = dict(status=row["state"], shouldPlay=False,
                      retryable=row["state"] == "failed" and body.get("failureKind") != "rejected")
        if row["state"] == "answered":
            result.update(answer=body["answer"], delivery=body.get("delivery"))
        return result

    def status(self):
        with self.locked() as (row, last, _, now):
            return self._result(row, last, now)

    def _sync(self, row):
        body = row["body"]
        answer = body["answer"]
        repo = self.store.owner_truth_echo_conversation_context_repository()
        # Keep the delivery receipt if the optional context write fails. The
        # turn lock and evidence checks are outside this database savepoint.
        try:
            with repo.context_savepoint():
                snapshot = repo.append_exchange(
                    context=self.context, product_session_id=self.session, request_id=row["client_turn_id"],
                    user_text=body.get("combined", body["query"]),
                    assistant_text=answer["text"] if body["delivery"] in ("displayed", "completed", "serverRecorded") else "",
                    evidence=tuple(body["evidence"]), expected_revision=answer["conversationContext"]["revision"],
                    reset=body.get("contextGap", False), previous_turn_id=body.get("previousTurnId"))
            body["summary"] = snapshot.public_summary(source="server")
            return True
        except OwnerTruthEchoConversationContextError:
            body["summary"] = dict(answer["conversationContext"], source="serverUnavailable")
            return False

    def begin(self, query, payload, *, launch_kind=None):
        from app.domain.owner_truth.echo_exclusions import owner_instruction
        from app.services.owner_truth_live_memory_support import refusal_scope
        # Before delivery receipts, clients sent both IDs but no channel. Keep the
        # same admission and revocation fences without fabricating playback metrics.
        channel = payload.get("deliveryChannel", "legacy")
        if "deliveryChannel" in payload and channel not in ("text", "live"):
            _deny("invalidDeliveryChannel", 400)
        parent = _id(payload["replacesTurnId"]) if "replacesTurnId" in payload else None
        sequence = payload.get("clientTurnSequence")
        predecessor = _id(payload["previousTurnId"]) if "previousTurnId" in payload else None
        identity = [query, channel, parent]
        if "clientTurnSequence" in payload:
            if (type(sequence) is not int or not 1 <= sequence <= 2**53 - 1
                    or (sequence == 1) != (predecessor is None) or predecessor == self.turn
                    or (parent is not None and parent != predecessor)):
                _deny("invalidEchoTurnOrder", 400)
            identity.extend((sequence, predecessor))
        elif predecessor is not None:
            _deny("invalidEchoTurnOrder", 400)
        digest = sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()
        with self.locked() as (row, last, epoch, now):
            if row:
                if row["request_hash"] != digest:
                    _deny("echoTurnRequestChanged")
                result = self._result(row, last, now)
                if not (result["retryable"] and payload.get("retry") is True):
                    return result
                body = row["body"]
            else:
                if last and (last["expires_at"] <= now or last["authority_epoch"] != epoch):
                    _deny("echoSessionExpired")
                previous = last.get("body") or {}
                latest = previous.get("clientTurnSequence")
                # Admission order alone cannot distinguish a new question from a delayed first POST.
                if latest is not None:
                    if sequence is None or sequence <= latest:
                        _deny("echoTurnSuperseded")
                    if (sequence == latest + 1) != (predecessor == last["client_turn_id"]):
                        _deny("echoPredecessorChanged")
                instruction = owner_instruction(query)[0]
                if parent and last.get("client_turn_id") != parent and not (instruction and predecessor == parent):
                    _deny("echoReplacementChanged")
                body = dict(query=query, channel=channel,
                            barrier=self.turn if instruction else previous.get("barrier"))
                if channel == "text" and launch_kind in ("cold", "postSave", "reentry"):
                    body["launchKind"] = launch_kind
                if sequence is not None:
                    body["clientTurnSequence"] = sequence
                if instruction in ("previous", "correct") or (instruction == "exclude" and refusal_scope(query)):
                    # Legacy sessions may have history predating the turn ledger.
                    if sequence is not None:
                        # None permits legacy position-based lookup. An empty ID matches no turn.
                        body["previousTurnId"] = predecessor or ""
                    elif last:
                        body["previousTurnId"] = last["client_turn_id"]
                if previous.get("contextGap") and not previous.get("summary"):
                    body["contextGap"] = True
                if (previous.get("summary") or {}).get("source") == "serverUnavailable":
                    if body.get("previousTurnId") == last["client_turn_id"]:
                        # A failed write for the withdrawn turn needs neither replay nor a history reset.
                        body["contextGap"] = previous.get("contextGap", False)
                    else:
                        body["contextGap"] = bool(instruction in ("stop", "clarify") or
                            invalid_evidence(self.store, self.context, previous["evidence"]) or not self._sync(last))
                # The prompt covers only three exchanges. Carry no extra text
                # across that boundary, only the last five delivered questions.
                if (not instruction and not body.get("contextGap") and previous.get("asked")
                        and not invalid_evidence(self.store, self.context, previous.get("evidence", ()))):
                    body["asked"] = previous["asked"]
                if parent and not instruction:
                    if (previous.get("delivery") or previous.get("failureKind") == "rejected"
                            or owner_instruction(previous["query"])[0]):
                        _deny("echoReplacementChanged")
                    body["parent"] = previous.get("combined", previous["query"])
                    query = body["parent"] + "；补充：" + query
                    if len(query) > 2000:
                        _deny("echoSupplementTooLong", 400)
                    body["combined"] = query
                elif (previous and not body.get("contextGap")
                      and previous.get("failureKind") != "rejected"
                      and previous.get("delivery") in (None, "started")
                      and not invalid_evidence(self.store, self.context, previous.get("evidence", ()))):
                    # Admitting the next turn closes the previous delivery window.
                    # A lost receipt proves only the owner's question, never the reply.
                    self.store.owner_truth_echo_conversation_context_repository().append_exchange(
                        context=self.context, product_session_id=self.session,
                        request_id=last["client_turn_id"],
                        user_text=previous.get("combined", previous["query"]), assistant_text="")
                if instruction:
                    # The owner's edit takes effect on admission, not on delivery of
                    # our acknowledgement. Receipt and recovery reuse this request ID.
                    self.store.owner_truth_echo_conversation_context_repository().append_exchange(
                        context=self.context, product_session_id=self.session, request_id=self.turn,
                        user_text=query, assistant_text="", reset=body.pop("contextGap", False),
                        previous_turn_id=body.get("previousTurnId"))
                row.update(client_turn_id=self.turn, request_hash=digest, authority_epoch=epoch,
                           expires_at=now + timedelta(hours=24), body=body)
            self.parent_query = body.get("parent")
            self.missing_previous = body.get("previousTurnId") == ""
            self.context_gap = body.get("contextGap", False)
            self.asked = tuple(body.get("asked", ()))
            row["state"] = "processing"
            body.pop("failureKind", None)
            body.update(attempt=self.attempt, deadline=now.timestamp() + 120)
        return None

    def _owns_attempt(self, row, last):
        return (row and row["ordinal"] == last["ordinal"] and row["state"] == "processing"
                and row["body"]["attempt"] == self.attempt)

    def fail_attempt(self, *, retryable):
        # A later attempt may already own this ID after a timeout or cancellation.
        with self.locked() as (row, last, _, _):
            if self._owns_attempt(row, last):
                row["state"] = "failed"
                row["body"]["failureKind"] = "unavailable" if retryable else "rejected"

    def finish(self, answer, *, failed=False, record_citations=None):
        with self.locked() as (row, last, _, now):
            if not self._owns_attempt(row, last):
                _deny("echoTurnSuperseded")
            timed_out = now.timestamp() >= row["body"]["deadline"]
            if failed or timed_out:
                row["state"] = "failed"
                if timed_out:
                    row["body"]["failureKind"] = "timeout"
                return {"status": "failed", "retryable": True, "shouldPlay": False}
            if invalid_evidence(self.store, self.context, self.evidence):
                _deny("echoEvidenceChanged")
            if record_citations is not None:
                answer["answerId"] = record_citations()
            row["state"] = "answered"
            row["body"].update(answer=answer, evidence=list(self.evidence))
            if row["body"]["channel"] == "legacy":
                if answer["provider"] == "safety-policy":
                    row["body"]["delivery"] = "withheld"
                else:
                    row["body"]["delivery"] = "serverRecorded"
                    self._sync(row)
                    answer["conversationContext"] = row["body"]["summary"]
            return dict(status="answered", shouldPlay=row["body"]["channel"] == "live", answer=answer)

    def deliver(self, payload, *, first_output_ms=None, speech_end_ms=None, end_reason=None):
        if set(payload) - {"userId","personaScope","digitalHumanId","productSessionId","clientTurnId",
                           "channel","answerId","state","playbackAttemptId","playedSegments"}:
            _deny("invalidEchoReceipt", 400)
        channel, state = payload.get("channel"), payload.get("state")
        if channel == "text" and state == "cancelled":
            if {"answerId", "playbackAttemptId", "playedSegments"} & payload.keys():
                _deny("invalidTextReceipt", 400)
            with self.locked() as (row, last, _, now):
                if not row:
                    _deny("echoTurnNotFound", 404)
                body = row["body"]
                if body.get("delivery") == state:
                    return dict(state=state)
                if (row["ordinal"] != last["ordinal"] or body["channel"] != "text"
                        or body.get("delivery")):
                    _deny("echoDeliveryMismatch")
                # Keep only the deduplication fence, not an undisplayed answer.
                row.update(state="superseded", body=dict(channel="text", delivery=state,
                           launchKind=body.get("launchKind"),
                           clientTurnSequence=body.get("clientTurnSequence"),
                           barrier=body.get("barrier"), contextGap=body.get("contextGap", False)))
                return dict(state=state)
        attempt = None
        if channel == "live":
            attempt = _id(payload.get("playbackAttemptId"))
            if state not in ("notStarted", "started", "interrupted", "completed"):
                _deny("invalidLiveReceipt", 400)
        elif channel != "text" or state != "displayed":
            _deny("invalidTextReceipt", 400)
        with self.locked() as (row, last, _, now):
            body = self._check_answer(row, last)
            if (row["state"] != "answered" or body["channel"] != channel
                    or body["answer"]["answerId"] != _id(payload.get("answerId"))
                    or body.get("attemptId", attempt) != attempt):
                _deny("echoDeliveryMismatch")
            existing = body.get("delivery")
            if existing in ("completed", "displayed", "interrupted", "notStarted"):
                if (existing == state and row["ordinal"] == last["ordinal"]
                        and body["summary"]["source"] == "serverUnavailable"):
                    self._sync(row)
                return dict(state=existing, conversationContext=body["summary"])
            if row["ordinal"] != last["ordinal"]:
                _deny("echoTurnSuperseded")
            if state == "completed" and existing != "started":
                _deny("echoPlaybackNotStarted")
            if state == "notStarted" and existing == "started":
                _deny("echoPlaybackAlreadyStarted")
            segments = payload.get("playedSegments", [])
            if (segments != ([0] if state == "completed" else [])
                    or (segments and type(segments[0]) is not int)):
                _deny("invalidEchoSegments", 400)
            # Metrics cannot change the receipt, nor can a retry replace a first observation.
            if existing is None and state in ("displayed", "started"):
                first = _observed_ms(first_output_ms)
                speech = _observed_ms(speech_end_ms)
                if first is not None:
                    body["firstOutputMs"] = first
                    if state == "started" and speech is not None and speech >= first:
                        body["speechEndToPlaybackMs"] = speech
            if state in ("notStarted", "interrupted") and end_reason in (
                    "stopped", "interrupted", "failed", "timeout", "unknown"):
                body["endReason"] = end_reason
            body.update(delivery=state, attemptId=attempt)
            answer = body["answer"]
            if state == "started":
                body["playbackStarted"] = True
                return dict(state=state, conversationContext=answer["conversationContext"])
            if state in ("displayed", "completed") and (key := question_key(answer["text"])):
                body["asked"] = [*body.get("asked", ()), key][-5:]
            # The current SDK supplies a whole-reply terminal callback, no reliable
            # word offsets. Never infer a prefix from subtitle or elapsed time.
            self._sync(row)
            return dict(state=state, conversationContext=body["summary"])
