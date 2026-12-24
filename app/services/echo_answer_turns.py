"""Personal Echo retry ledger. Locks are held only for admission or publication, never for TTS/LLM."""
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from uuid import uuid4

from fastapi import HTTPException

from app.services.owner_truth_echo_conversation_context import invalid_evidence
from app.services.echo_formal_evidence import internal_text


def _deny(code, status=409):
    raise HTTPException(status, detail={"code": code, "retryable": False})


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
        yield row, deepcopy(last)
        if row:
            row.setdefault("ordinal", last.get("ordinal", 0) + 1)
            records[key] = row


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
        cur.execute("""UPDATE owner_truth.echo_answer_turns SET body=NULL, state='expired'
            WHERE ordinal IN (SELECT ordinal FROM owner_truth.echo_answer_turns
                WHERE expires_at<=now() AND body IS NOT NULL ORDER BY expires_at
                LIMIT 64 FOR UPDATE SKIP LOCKED)""")
        cur.execute("""DELETE FROM owner_truth.echo_answer_turns WHERE ordinal IN
            (SELECT ordinal FROM owner_truth.echo_answer_turns WHERE forget_at<=now()
             ORDER BY forget_at LIMIT 64 FOR UPDATE SKIP LOCKED)""")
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
        yield row, last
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
        result = dict(status=row["state"], shouldPlay=False, retryable=row["state"] == "failed")
        if row["state"] == "answered":
            result.update(answer=body["answer"], delivery=body.get("delivery"))
        return result

    def status(self):
        with self.locked() as (row, last, _, now):
            return self._result(row, last, now)

    def begin(self, query, payload):
        from app.domain.owner_truth.echo_exclusions import owner_instruction
        channel = payload.get("deliveryChannel", "text")
        if channel not in ("text", "live"):
            _deny("invalidDeliveryChannel", 400)
        parent = _id(payload["replacesTurnId"]) if "replacesTurnId" in payload else None
        digest = sha256(json.dumps([query, channel, parent], ensure_ascii=False).encode()).hexdigest()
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
                if parent and last.get("client_turn_id") != parent:
                    _deny("echoReplacementChanged")
                previous = last.get("body") or {}
                instruction = owner_instruction(query)[0]
                body = dict(query=query, channel=channel,
                            barrier=self.turn if instruction else previous.get("barrier"))
                if parent and not instruction:
                    if previous.get("delivery") or owner_instruction(previous["query"])[0]:
                        _deny("echoReplacementChanged")
                    body["parent"] = previous.get("combined", previous["query"])
                    query = body["parent"] + "；补充：" + query
                    if len(query) > 2000:
                        _deny("echoSupplementTooLong", 400)
                    body["combined"] = query
                elif (not parent and previous and previous.get("delivery") in (None, "started")
                      and not invalid_evidence(self.store, self.context, previous.get("evidence", ()))):
                    # Admitting the next turn closes the previous delivery window.
                    # A lost receipt proves only the owner's question, never the reply.
                    self.store.owner_truth_echo_conversation_context_repository().append_exchange(
                        context=self.context, product_session_id=self.session,
                        request_id=last["client_turn_id"],
                        user_text=previous.get("combined", previous["query"]), assistant_text="")
                row.update(client_turn_id=self.turn, request_hash=digest, authority_epoch=epoch,
                           expires_at=now + timedelta(hours=24), body=body)
            self.parent_query = body.get("parent")
            row["state"] = "processing"
            body.update(attempt=self.attempt, deadline=now.timestamp() + 120)
        return None

    def finish(self, answer, *, failed=False):
        with self.locked() as (row, last, _, now):
            if (not row or row["ordinal"] != last["ordinal"] or row["state"] != "processing"
                    or row["body"]["attempt"] != self.attempt):
                _deny("echoTurnSuperseded")
            if failed or now.timestamp() >= row["body"]["deadline"]:
                row["state"] = "failed"
                return {"status": "failed", "retryable": True, "shouldPlay": False}
            if invalid_evidence(self.store, self.context, self.evidence):
                _deny("echoEvidenceChanged")
            row["state"] = "answered"
            row["body"].update(answer=answer, evidence=list(self.evidence))
            return dict(status="answered", shouldPlay=row["body"]["channel"] == "live", answer=answer)

    def deliver(self, payload):
        if set(payload) - {"userId","personaScope","digitalHumanId","productSessionId","clientTurnId",
                           "channel","answerId","state","playbackAttemptId","playedSegments"}:
            _deny("invalidEchoReceipt", 400)
        channel, state = payload.get("channel"), payload.get("state")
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
                return dict(state=existing, conversationContext=body["summary"])
            if row["ordinal"] != last["ordinal"]:
                _deny("echoTurnSuperseded")
            if state == "completed" and existing != "started":
                _deny("echoPlaybackNotStarted")
            segments = payload.get("playedSegments", [])
            if (segments != ([0] if state == "completed" else [])
                    or (segments and type(segments[0]) is not int)):
                _deny("invalidEchoSegments", 400)
            body.update(delivery=state, attemptId=attempt)
            answer = body["answer"]
            if state == "started":
                return dict(state=state, conversationContext=answer["conversationContext"])
            # The current SDK supplies a whole-reply terminal callback, no reliable
            # word offsets. Never infer a prefix from subtitle or elapsed time.
            full = state in ("displayed", "completed")
            snapshot = self.store.owner_truth_echo_conversation_context_repository().append_exchange(
                context=self.context, product_session_id=self.session, request_id=self.turn,
                user_text=body.get("combined", body["query"]), assistant_text=answer["text"] if full else "",
                evidence=tuple(body["evidence"]))
            body["summary"] = snapshot.public_summary(source="server")
            return dict(state=state, conversationContext=body["summary"])
