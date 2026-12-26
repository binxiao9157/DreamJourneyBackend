"""Versioned, durable Live recovery coordinates. This module stores no transcript.

The existing conversation ledger remains the source of truth for message bodies.
Only explicitly enrolled sessions may use this protocol; an immutable snapshot
is a received-range statement, never a successful legacy end/ACK receipt.
"""
from __future__ import annotations
from copy import deepcopy
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import math
from typing import Any, Mapping, Sequence
from uuid import UUID, uuid5

from app.domain.owner_truth.echo_exclusions import excluded_turns, filter_turns
from app.services.owner_truth_live_memory_support import live_owner_edit, live_support_turns, named_revision

PROTOCOL = "live-recovery-v1"
_NAMESPACE = UUID("e02ff043-a5f0-4c6e-9de9-c89a6e5ea0aa")

class LiveRecoveryConflict(ValueError):
    pass

@dataclass(frozen=True)
class RecoveryPolicy:
    heartbeat_seconds: int = 20
    inactivity_seconds: int = 90
    disconnect_seconds: int = 60
    repair_seconds: int = 60
    draft_seconds: int = 60
    message_attempts: int = 3
    maximum_sequence: int = 10_000

    def __post_init__(self):
        if any(type(value) is not int or value <= 0 for value in asdict(self).values()):
            raise LiveRecoveryConflict("invalidRecoveryPolicy")


def _date(value: str) -> datetime:
    result = datetime.fromisoformat(value)
    if result.tzinfo is None:
        raise LiveRecoveryConflict("timezoneRequired")
    return result


def _hash(value: Any) -> str:
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


_MAX_SOURCE_TURN_CHARS = 200_000


def snapshot_envelope(turns, metadata):
    """Keep the ordinary inline wire format. Oversize sources point at immutable ledger ranges."""
    from app.domain.owner_truth.source_commands import _canonical_json
    if not any(t["role"] == "user" and t["text"].strip() for t in turns):
        raise LiveRecoveryConflict("snapshotHasNoOwnerText")
    envelope_bytes = len(_canonical_json({"text":"", "metadata":dict(metadata, conversationTurns=[])}).encode())
    segments, group = [], []
    owner_size = total = encoded = owner_count = 0

    def reference():
        ordinal = len(segments)
        return dict(ordinal=ordinal, first=group[0]["index"], last=group[-1]["index"], count=len(group),
                    digest=_hash([metadata["snapshotHash"], metadata["snapshotRevision"], ordinal, group]))

    for turn in turns:
        text = turn["text"]
        if len(text) > 20_000:
            raise LiveRecoveryConflict("snapshotMessageTooLarge")
        owner = turn["role"] == "user"
        size = len(_canonical_json(turn).encode())
        if owner:
            size += len(json.dumps(text, ensure_ascii=False).encode()) - 2
        if group and (owner_size + (len(text) + bool(owner_count) if owner else 0) > 100_000
                      or total + len(text) > _MAX_SOURCE_TURN_CHARS
                      or envelope_bytes + encoded + size + 1 + (2 if owner and owner_count else 0) > 2*1024*1024):
            segments.append(reference())
            group = []
            owner_size = total = encoded = owner_count = 0
        encoded += size + bool(group) + (2 if owner and owner_count else 0)
        if owner:
            owner_size += len(text) + bool(owner_count)
            owner_count += 1
        total += len(text)
        group.append(turn)
    if not segments:
        return "\n".join(t["text"] for t in turns if t["role"] == "user"), dict(metadata, conversationTurns=turns)
    segments.append(reference())
    return "live-snapshot:" + _hash(segments), dict(metadata, liveSegments=segments)


def _read_turns(cur, session, identities, coordinates):
    cur.execute("""SELECT id,author,content_payload,client_sequence_number
        FROM owner_truth.conversation_messages
        WHERE id=ANY(%s::uuid[]) AND session_id=%s AND vault_id=%s
          AND owner_subject_id=%s AND authority_epoch=%s""",
        ([item["messageId"] for item in identities.values()], session, coordinates["vaultId"],
         coordinates["ownerId"], coordinates["authorityEpoch"]))
    messages = {str(item["id"]):item for item in cur.fetchall()}
    turns = []
    for key, identity in sorted(identities.items(), key=lambda pair:int(pair[0])):
        message = messages.get(identity["messageId"])
        if (message is None or int(message["client_sequence_number"]) != int(key)
                or str(message["author"]) != identity["role"]
                or sha256(message["content_payload"]["text"].encode()).hexdigest() != identity["contentHash"]):
            raise LiveRecoveryConflict("snapshotMessageIdentityMismatch")
        turns.append(dict(index=int(key), messageId=str(message["id"]),
            role="user" if identity["role"] == "owner" else "assistant",
            text=message["content_payload"]["text"], captureMode="live", contentHash=identity["contentHash"]))
    if coordinates.get("ownerEdits"):
        turns = filter_turns(turns, coordinates["ownerEdits"], coordinates["excludedTurns"])
        for turn in turns:
            turn["contentHash"] = sha256(turn["text"].encode()).hexdigest()
    return turns


def late_named_revisions(cur, changed):
    """Read only owner receipts absent from the worker's frozen revision."""
    if changed:
        record = changed["coordinates"]
        late = {k: v for k, v in record["messages"].items()
                if v["role"] == "owner" and k not in changed["frozen"]}
        if late:
            for turn in _read_turns(cur, record["sessionId"], late, record):
                if edit := named_revision(turn["text"]):
                    yield turn["index"], edit


def source_turns(cur, metadata, source_id):
    """Rehydrate only a server-bound snapshot, under the same authority as the active source."""
    if "liveSegments" not in metadata:
        return metadata.get("conversationTurns", [])
    cur.execute("""SELECT p.snapshot,r.coordinates,s.content_payload->>'text' AS manifest
        FROM owner_truth.live_recovery_snapshots p
        JOIN owner_truth.live_recovery_sessions r ON r.session_id=p.session_id
        JOIN owner_truth.sources s ON s.id=p.source_id
        JOIN owner_truth.vaults v ON v.vault_id=r.vault_id
        WHERE p.id=%s AND p.source_id=%s AND r.session_id=%s AND p.revision=%s AND p.snapshot_hash=%s
          AND s.state='active' AND s.vault_id=v.vault_id AND s.authority_epoch=v.authority_epoch
          AND v.status='active' AND v.owner_subject_id=s.owner_subject_id
          AND r.owner_subject_id=s.owner_subject_id AND r.authority_epoch=s.authority_epoch
          AND r.publication_authorization IS NOT NULL FOR SHARE OF r,s,v""",
        (metadata["snapshotId"], source_id, metadata["sessionId"], metadata["snapshotRevision"],metadata["snapshotHash"]))
    row = cur.fetchone()
    if not row or row["manifest"] != "live-snapshot:" + _hash(metadata["liveSegments"]):
        raise LiveRecoveryConflict("snapshotSourceMismatch")
    messages, coordinates = row["snapshot"]["messages"], row["coordinates"]
    turns = []
    for ordinal, part in enumerate(metadata["liveSegments"]):
        ids = {k:v for k,v in messages.items() if part["first"] <= int(k) <= part["last"]}
        chunk = _read_turns(cur, metadata["sessionId"], ids, coordinates)
        if (part["ordinal"] != ordinal or len(chunk) != part["count"]
                or _hash([metadata["snapshotHash"],metadata["snapshotRevision"],ordinal,chunk]) != part["digest"]):
            raise LiveRecoveryConflict("snapshotSegmentChanged")
        turns.extend(chunk)
    return turns


def ranges(values: Sequence[int]) -> list[list[int]]:
    result: list[list[int]] = []
    for value in sorted(set(values)):
        if result and result[-1][1] + 1 == value:
            result[-1][1] = value
        else:
            result.append([value, value])
    return result


def enroll(*, session_id: str, owner_id: str, vault_id: str, generation: int,
           authority_epoch: int, now: datetime, policy: RecoveryPolicy | None = None) -> dict:
    policy = policy or RecoveryPolicy()
    if not session_id or not owner_id or not vault_id or type(generation) is not int or generation < 1:
        raise LiveRecoveryConflict("invalidRecoveryIdentity")
    if type(authority_epoch) is not int or authority_epoch < 0 or now.tzinfo is None:
        raise LiveRecoveryConflict("invalidRecoveryAuthority")
    return dict(protocol=PROTOCOL, sessionId=session_id, ownerId=owner_id, vaultId=vault_id,
                generation=generation, authorityEpoch=authority_epoch, policy=asdict(policy),
                state="collecting", version=1, lastActivityAt=now.isoformat(),
                draftDeadline=(now+timedelta(seconds=policy.draft_seconds)).isoformat(),
                leaseDeadline=(now+timedelta(seconds=policy.inactivity_seconds)).isoformat(),
                closeRequestedAt=None, finalSequence=None, repairDeadline=None,
                messages={}, snapshots=[], pendingSnapshot=False)


def progress(record: Mapping[str, Any], *, range_offset: int = 0, expected_version: int | None = None) -> dict:
    if type(range_offset) is not int or range_offset < 0 or range_offset > 10_000 or range_offset % 256:
        raise LiveRecoveryConflict("invalidRangeOffset")
    if expected_version is not None and (type(expected_version) is not int or expected_version != record["version"]):
        raise LiveRecoveryConflict("progressVersionChanged")
    if range_offset and expected_version is None:
        raise LiveRecoveryConflict("continuationVersionRequired")
    sequences = sorted(int(key) for key in record["messages"])
    received = ranges(sequences)
    contiguous = received[0][1] if received and received[0][0] == 1 else 0
    final = record["finalSequence"]
    upper = final if final is not None else max(sequences, default=0)
    missing = ranges([index for index in range(1, upper+1) if str(index) not in record["messages"]])
    # Range pages are bounded. Clients use the continuation offset when needed.
    return dict(protocol=PROTOCOL, sessionId=record["sessionId"], generation=record["generation"],
                version=record["version"], state=record["state"], continuousSequence=contiguous,
                highestSeenSequence=max(sequences, default=0), finalSequence=final,
                endPositionKnown=final is not None, receivedRanges=received[range_offset:range_offset+256],
                missingRanges=missing[range_offset:range_offset+256],
                rangeOffset=range_offset,
                nextRangeOffset=(range_offset+256 if max(len(received),len(missing))>range_offset+256 else None),
                rangePageTruncated=max(len(received),len(missing))>range_offset+256,
                snapshotRevision=len(record["snapshots"]), pendingSnapshot=record["pendingSnapshot"],
                repairDeadline=record["repairDeadline"],
                observationBudget=dict(serverTime=datetime.now(timezone.utc).isoformat(),
                    leaseDeadline=record["leaseDeadline"], repairSeconds=record["policy"]["repair_seconds"],
                    heartbeatSeconds=record["policy"]["heartbeat_seconds"],
                    disconnectSeconds=record["policy"]["disconnect_seconds"]))


def _close_window(record, now, policy):
    # A late close and an overdue scan must converge, including after restarts.
    ended = min(now, _date(record["leaseDeadline"]))
    if record["closeRequestedAt"]:
        ended = min(ended, _date(record["closeRequestedAt"]))
    deadline = ended + timedelta(seconds=policy.repair_seconds)
    if record["repairDeadline"]:
        deadline = min(deadline, _date(record["repairDeadline"]))
    record.update(closeRequestedAt=ended.isoformat(), repairDeadline=deadline.isoformat())


def transition(record: Mapping[str, Any], *, action: str, generation: int, now: datetime,
               payload: Mapping[str, Any] | None = None) -> dict:
    """Pure transition used under a PG row lock. All deadlines survive restarts."""
    result = deepcopy(dict(record)); payload = dict(payload or {})
    if result["protocol"] != PROTOCOL or type(generation) is not int or generation != result["generation"]:
        raise LiveRecoveryConflict("recoveryGenerationMismatch")
    if now.tzinfo is None:
        raise LiveRecoveryConflict("timezoneRequired")
    policy = RecoveryPolicy(**result["policy"])
    final = result["finalSequence"]
    if action == "heartbeat":
        if result["state"] not in {"collecting", "disconnected"}:
            raise LiveRecoveryConflict("closedGenerationCannotRenew")
        # A heartbeat arriving after its lease cannot resurrect the old Live.
        if now >= _date(result["leaseDeadline"]):
            raise LiveRecoveryConflict("activityLeaseExpired")
        result["state"] = "collecting"
        result["lastActivityAt"] = now.isoformat()
        result["leaseDeadline"] = (now+timedelta(seconds=policy.inactivity_seconds)).isoformat()
    elif action == "disconnect":
        if result["state"] == "collecting":
            result["state"] = "disconnected"
            result["leaseDeadline"] = min(_date(result["leaseDeadline"]), now+timedelta(seconds=policy.disconnect_seconds)).isoformat()
    elif action == "close":
        requested = payload.get("finalSequence")
        if requested is not None and (type(requested) is not int or not 0 <= requested <= policy.maximum_sequence):
            raise LiveRecoveryConflict("invalidFinalSequence")
        if final is not None and requested is not None and final != requested:
            raise LiveRecoveryConflict("immutableFinalSequence")
        if requested is not None and requested < max((int(k) for k in result["messages"]), default=0):
            raise LiveRecoveryConflict("finalSequenceBeforeReceivedBody")
        _close_window(result, now, policy)
        if requested is not None and final is None:
            result["finalSequence"] = requested
            # Metadata-only completion also gets a new immutable snapshot.
            if result["snapshots"]:
                result["pendingSnapshot"] = True
        if result["state"] in {"collecting", "disconnected"}:
            result["state"] = "repairing"
    elif action == "receipt":
        seq = payload.get("sequence")
        if type(seq) is not int or not 1 <= seq <= policy.maximum_sequence:
            raise LiveRecoveryConflict("invalidClientSequence")
        message = {key: payload.get(key) for key in ("messageId", "commandId", "contentHash", "role")}
        if any(not isinstance(value, str) or not value for value in message.values()) or message["role"] not in {"owner", "assistant"}:
            raise LiveRecoveryConflict("invalidMessageIdentity")
        if len(message["contentHash"]) != 64 or any(c not in "0123456789abcdef" for c in message["contentHash"]):
            raise LiveRecoveryConflict("invalidContentHash")
        old = result["messages"].get(str(seq))
        if old is not None:
            if old != message:
                raise LiveRecoveryConflict("immutableMessageConflict")
            return result  # Replayed ACK is not new activity and does not renew deadlines.
        if any(v["messageId"] == message["messageId"] or v["commandId"] == message["commandId"] for v in result["messages"].values()):
            raise LiveRecoveryConflict("messageSequenceConflict")
        if final is not None and seq > final:
            raise LiveRecoveryConflict("messageOutsideFinalBoundary")
        result["messages"][str(seq)] = message
        text = payload.get("ownerText")
        if text is not None:
            if message["role"] != "owner" or sha256(text.encode()).hexdigest() != message["contentHash"]:
                raise LiveRecoveryConflict("messageControlIdentityMismatch")
            edit = live_owner_edit(text)
            if edit:
                result.setdefault("ownerEdits", {})[str(seq)] = edit
        if result.get("ownerEdits"):
            result["excludedTurns"] = excluded_turns(result["messages"], result["ownerEdits"])
        if result["snapshots"]:
            result["pendingSnapshot"] = True
        elif result["state"] == "collecting" and now < _date(result["leaseDeadline"]):
            result["lastActivityAt"] = now.isoformat()
            result["leaseDeadline"] = (now+timedelta(seconds=policy.inactivity_seconds)).isoformat()
    elif action == "tick":
        if result["state"] in {"collecting", "disconnected"} and now >= _date(result["leaseDeadline"]):
            result["state"] = "repairing"
        if result["state"] == "repairing":
            _close_window(result, now, policy)
        p = progress(result)
        ready = result["state"] == "repairing" and (
            (p["endPositionKnown"] and not p["missingRanges"])
            or now >= _date(result["repairDeadline"]))
        if ready or (result["state"] == "frozen" and result["pendingSnapshot"]):
            revision = len(result["snapshots"])+1
            snapshot = dict(revision=revision, endPositionKnown=p["endPositionKnown"],
                            finalSequence=p["finalSequence"], receivedRanges=ranges([int(k) for k in result["messages"]]),
                            missingRanges=ranges([i for i in range(1, (p["finalSequence"] or p["highestSeenSequence"])+1) if str(i) not in result["messages"]]),
                            messages=deepcopy(result["messages"]), frozenAt=now.isoformat())
            snapshot["hash"] = _hash(snapshot)
            snapshot["snapshotId"] = str(uuid5(_NAMESPACE, f'{result["vaultId"]}:{result["sessionId"]}:{generation}:{revision}:{snapshot["hash"]}'))
            result["snapshots"].append(snapshot)
            result["state"] = "frozen"
            result["pendingSnapshot"] = False
    else:
        raise LiveRecoveryConflict("unsupportedRecoveryAction")
    if result != record:
        result["version"] += 1
    return result

class PostgresLiveRecoveryRepository:
    """Caller owns the transaction; message + receipt + coordinates commit together."""
    def __init__(self, connection):
        self.connection = connection

    def _cursor(self):
        from psycopg.rows import dict_row
        return self.connection.cursor(row_factory=dict_row)

    @staticmethod
    def _assert_owner(context):
        if context.actor_subject_id != context.owner_subject_id:
            raise LiveRecoveryConflict('recoveryOwnerRequired')

    def enroll(self, *, session_id, context, authority_epoch, generation=1, now=None):
        from psycopg.types.json import Jsonb
        self._assert_owner(context)
        now = now or datetime.now(timezone.utc)
        record = enroll(session_id=session_id, owner_id=context.owner_subject_id,
                        vault_id=context.vault_id, generation=generation,
                        authority_epoch=authority_epoch, now=now)
        with self._cursor() as cur:
            cur.execute("""SELECT 1 FROM owner_truth.interview_sessions s
                JOIN owner_truth.vaults v ON v.vault_id=s.vault_id
                JOIN owner_truth.conversation_threads t ON t.id=s.current_thread_id
                WHERE s.id=%s AND s.vault_id=%s AND s.owner_subject_id=%s
                  AND s.authority_epoch=%s AND v.authority_epoch=s.authority_epoch
                  AND v.owner_subject_id=s.owner_subject_id AND v.status='active'
                  AND t.entry_mode='live' FOR SHARE OF s,v,t""",
                (session_id,context.vault_id,context.owner_subject_id,authority_epoch))
            if cur.fetchone() is None:
                raise LiveRecoveryConflict('recoveryIdentityOrAuthorityMismatch')
            cur.execute("""INSERT INTO owner_truth.live_recovery_sessions
                (session_id,vault_id,owner_subject_id,authority_epoch,protocol,coordinates,next_scan_at)
                VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(session_id) DO NOTHING""",
                (session_id, context.vault_id, context.owner_subject_id, authority_epoch,
                 PROTOCOL, Jsonb(record), now+timedelta(seconds=record['policy']['draft_seconds'])))
            existing = self._read(cur, session_id, context, authority_epoch)
            if existing['generation'] != generation:
                raise LiveRecoveryConflict('recoveryGenerationMismatch')
            return progress(existing)

    def _read(self, cur, session_id, context, authority_epoch):
        self._assert_owner(context)
        cur.execute("""SELECT r.* FROM owner_truth.live_recovery_sessions r
            JOIN owner_truth.vaults v ON v.vault_id=r.vault_id
            WHERE r.session_id=%s AND r.vault_id=%s AND r.owner_subject_id=%s
              AND v.owner_subject_id=r.owner_subject_id AND v.authority_epoch=r.authority_epoch AND v.status='active'
            FOR UPDATE OF r""", (session_id, context.vault_id, context.owner_subject_id))
        row = cur.fetchone()
        if row is None or int(row['authority_epoch']) != authority_epoch:
            raise LiveRecoveryConflict('recoveryIdentityOrAuthorityMismatch')
        return row['coordinates']

    def read(self, *, session_id, context, authority_epoch, range_offset=0, expected_version=None):
        with self._cursor() as cur:
            result=progress(self._read(cur, session_id, context, authority_epoch),
                            range_offset=range_offset, expected_version=expected_version)
            return self._with_publication(cur,session_id,result)

    def contains(self, *, session_id):
        with self._cursor() as cur:
            cur.execute('SELECT 1 FROM owner_truth.live_recovery_sessions WHERE session_id=%s', (session_id,))
            return cur.fetchone() is not None

    def apply(self, *, session_id, context, authority_epoch, generation, action, payload=None, now=None):
        now = now or datetime.now(timezone.utc)
        with self._cursor() as cur:
            record = self._read(cur, session_id, context, authority_epoch)
            updated = transition(record, action=action, generation=generation, now=now, payload=payload)
            if (action == 'receipt' and record['snapshots'] and updated != record
                    and payload.get('ownerText') and (edit := named_revision(payload['ownerText']))):
                self._quarantine_revised_members(cur, updated, payload['sequence'], edit)
            self._persist(cur, updated, now)
            return self._with_publication(cur,session_id,progress(updated))

    @staticmethod
    def _quarantine_revised_members(cur, record, index, edit):
        """The append UoW holds the session lock. Only fence old,
        still-pending children in this capture; no decision or receipt is made."""
        from app.domain.owner_truth.live_topics import supported_atom_catalog

        cur.execute("""SELECT p.source_id, s.metadata, a.id, a.memory, a.state, c.id AS candidate_id
            FROM owner_truth.live_recovery_snapshots p
            JOIN owner_truth.sources s ON s.id=p.source_id
            JOIN owner_truth.memory_candidates c ON c.source_id=s.id
            JOIN owner_truth.live_memory_topic_members m ON m.candidate_id=c.id
            JOIN owner_truth.live_memory_topics t ON t.id=m.topic_id AND t.current_version=m.version
            JOIN owner_truth.live_memory_atoms a ON a.id=m.atom_id::uuid
            WHERE p.session_id=%s AND p.state='published' AND s.state='active'
              AND s.vault_id=%s AND s.owner_subject_id=%s AND s.authority_epoch=%s
              AND s.metadata->>'snapshotId'=p.id::text AND s.metadata->>'snapshotHash'=p.snapshot_hash
              AND s.metadata->>'snapshotRevision'=p.revision::text
              AND (s.metadata->>'productCaptureGeneration')::int=%s
              AND c.vault_id=s.vault_id AND c.owner_subject_id=s.owner_subject_id
              AND c.authority_epoch=s.authority_epoch AND c.payload->>'proposalHash'=m.candidate_proposal_hash
              AND c.decision_status='pending' AND c.quarantine_code IS NULL
              AND t.state='pending' AND t.vault_id=s.vault_id AND t.owner_subject_id=s.owner_subject_id
              AND t.authority_epoch=s.authority_epoch FOR UPDATE OF c""",
            (record['sessionId'],record['vaultId'],record['ownerId'],record['authorityEpoch'],record['generation']))
        sources = {}
        for row in cur.fetchall():
            sources.setdefault(str(row['source_id']), {})[str(row['id'])] = row
        affected = set()
        for source_id, rows in sources.items():
            turns = source_turns(cur, next(iter(rows.values()))['metadata'], source_id)
            for atom in supported_atom_catalog(atoms=rows.values(), turns=turns):
                if edit.blocks(index, atom['content'], atom['evidence']):
                    affected.add(rows[atom['atomId']]['candidate_id'])
        if affected:
            # Existing version trigger also invalidates previews issued before
            # this message. Never mutate the immutable atom, source or binding.
            cur.execute("""UPDATE owner_truth.memory_candidates
                SET quarantine_code='unresolvedCorrectionContext', updated_at=NOW()
                WHERE id=ANY(%s::uuid[]) AND decision_status='pending' AND quarantine_code IS NULL""",
                (list(affected),))
            if cur.rowcount != len(affected):
                raise LiveRecoveryConflict('snapshotSourceMismatch')

    @staticmethod
    def _with_publication(cur,session_id,result):
        cur.execute("""SELECT revision,state,publication_manifest,failure_code FROM owner_truth.live_recovery_snapshots
            WHERE session_id=%s ORDER BY revision DESC LIMIT 1""",(session_id,))
        row=cur.fetchone()
        if row is not None:
            manifest = row['publication_manifest'] or {}
            current = int(row['revision']) == result['snapshotRevision'] and not result['pendingSnapshot']
            # Input coverage, not the existence of a theme manifest, determines completeness.
            if result['missingRanges']:
                coverage = 'partial'
            elif (not current or result['state'] != 'frozen' or not result['endPositionKnown']
                  or result['rangeOffset'] or result['rangePageTruncated']
                  or result['continuousSequence'] != result['finalSequence']
                  or row['state'] not in ('published', 'noChange')):
                coverage = 'unverified'
            elif manifest.get('completeness') == 'partial':
                coverage = 'partial'
            else:
                coverage = 'complete'
            result['publication']={'snapshotRevision':int(row['revision']),'state':row['state'],
                'themeCount':len(manifest.get('themes',[])), 'completeness':coverage,
                'isPartial':coverage != 'complete'}
            if row['state'] == 'failed':
                result['publication']['failureCode'] = (
                    'sourceUnavailable' if row.get('failure_code') in {
                        'sourceInactive', 'sourceMissing', 'sourceVersionChanged', 'vaultInactive',
                        'authorityEpochChanged', 'sourceOwnerMismatch', 'sourceAuthorityEpochChanged'
                    } else 'organizationFailed'
                )
        cur.execute("""SELECT
                COUNT(*) FILTER(WHERE u.state IN ('planned','running')) AS pending,
                COUNT(*) FILTER(WHERE u.state='completed') AS completed,
                COALESCE(MAX(EXTRACT(EPOCH FROM NOW()-u.created_at)) FILTER(WHERE u.state IN ('planned','running')),0) AS age,
                COALESCE(BOOL_OR(r.provider_request_count >= (r.budget_policy_snapshot->>'maximum_provider_requests')::integer
                    OR r.reserved_input_tokens >= (r.budget_policy_snapshot->>'maximum_reserved_input_tokens')::bigint
                    OR r.reserved_output_tokens >= (r.budget_policy_snapshot->>'maximum_reserved_output_tokens')::bigint),false) AS exhausted
            FROM owner_truth.interview_sessions i
            JOIN owner_truth.live_recovery_sessions s ON s.session_id=i.id
            JOIN owner_truth.live_memory_runs r ON r.product_session_id=i.product_session_id
                AND r.owner_subject_id=i.owner_subject_id AND r.vault_id=i.vault_id
                AND r.authority_epoch=s.authority_epoch AND r.capture_generation=(s.coordinates->>'generation')::integer
            LEFT JOIN owner_truth.live_memory_work_units u ON u.run_id=r.id AND u.kind='atomExtraction'
            WHERE i.id=%s""",(session_id,))
        backlog=cur.fetchone()
        result['backlog']=dict(pendingUnits=int(backlog['pending']),completedUnits=int(backlog['completed']),
            oldestAgeSeconds=max(0,int(backlog['age'])),budgetExhausted=bool(backlog['exhausted']))
        # Read-only observation metadata from this run's frozen policy, never
        # current defaults. It cannot extend any product deadline or reservation.
        cur.execute("""SELECT r.budget_policy_snapshot,r.budget_policy_hash,r.provider_request_count,
                r.organization_started_at,r.last_progress_at
            FROM owner_truth.interview_sessions i
            JOIN owner_truth.live_recovery_sessions s ON s.session_id=i.id
            JOIN owner_truth.live_memory_runs r ON r.product_session_id=i.product_session_id
                AND r.owner_subject_id=i.owner_subject_id AND r.vault_id=i.vault_id
                AND r.authority_epoch=s.authority_epoch AND r.capture_generation=(s.coordinates->>'generation')::integer
            WHERE i.id=%s ORDER BY r.created_at DESC LIMIT 1""",(session_id,))
        budget_run=cur.fetchone()
        if budget_run is not None:
            from app.services.owner_truth_live_long_memory import LiveLongMemoryBudgetPolicy
            policy=LiveLongMemoryBudgetPolicy.from_snapshot(budget_run['budget_policy_snapshot'],budget_run['budget_policy_hash'])
            now=datetime.now(timezone.utc)
            age=max(0,(now-budget_run['organization_started_at']).total_seconds()) if budget_run['organization_started_at'] else 0
            idle=max(0,(now-budget_run['last_progress_at']).total_seconds()) if budget_run['last_progress_at'] else 0
            remaining=max(0,policy.maximum_provider_requests-int(budget_run['provider_request_count']))
            result['observationBudget'].update(requestDeadlineSeconds=policy.request_deadline_seconds,
                unitExtraRequests=policy.maximum_unit_extra_requests,remainingProviderRequests=remaining,
                organizationAbsoluteRemainingSeconds=max(0,policy.absolute_deadline_seconds-age),
                organizationInactivityRemainingSeconds=max(0,policy.inactivity_deadline_seconds-idle),
                policyHash=str(budget_run['budget_policy_hash']))
        return result

    def record_planner_failure(self, *, session_id, context, authority_epoch, code):
        if code not in {'LiveLongMemoryError','LiveLongMemoryConflict','LiveLongMemoryBudgetExhausted','LiveLongMemoryManifestIncomplete'}:
            raise LiveRecoveryConflict('invalidPlannerFailureCode')
        now=datetime.now(timezone.utc)
        with self._cursor() as cur:
            record=self._read(cur,session_id,context,authority_epoch)
            if 'firstPlannerFailure' not in record:
                record['firstPlannerFailure']={'code':code,'at':now.isoformat()}
                record['version']+=1
                self._persist(cur,record,now)

    def authorize_publication(self, *, session_id, context, authority_epoch):
        """Separate Candidate permission; natural-input consent is insufficient."""
        from psycopg.types.json import Jsonb
        capture = context.authorization_capture
        if capture is None or capture.feature != 'ownerTruthCandidateReview':
            raise LiveRecoveryConflict('candidatePublicationAuthorizationRequired')
        now = datetime.now(timezone.utc)
        if _date(capture.expires_at) <= now:
            raise LiveRecoveryConflict('candidatePublicationAuthorizationExpired')
        with self._cursor() as cur:
            record = self._read(cur, session_id, context, authority_epoch)
            cur.execute("""UPDATE owner_truth.live_recovery_sessions
                SET publication_authorization=%s,publication_authorized_at=%s
                WHERE session_id=%s""", (Jsonb(capture.value_minimized_payload()),now,session_id))
            return {**progress(record), 'publicationAuthorized':True}

    def reconcile_terminal_snapshots(self, *, job_id=None, apply=False):
        """Read-only by default. Only an exact, terminal attempt may settle its snapshot."""
        query = """
            WITH matches AS (
                SELECT p.id, min(a.error_code) AS reason
                FROM owner_truth.live_recovery_snapshots p
                JOIN owner_truth.live_recovery_sessions r ON r.session_id=p.session_id
                JOIN owner_truth.sources s ON s.id=p.source_id
                  AND s.owner_subject_id=r.owner_subject_id AND s.vault_id=r.vault_id
                  AND s.authority_epoch=r.authority_epoch
                  AND s.metadata->>'sessionId'=p.session_id::text
                  AND s.metadata->>'productCaptureGeneration'=r.coordinates->>'generation'
                  AND s.metadata->>'snapshotId'=p.id::text
                  AND s.metadata->>'snapshotRevision'=p.revision::text
                  AND s.metadata->>'snapshotHash'=p.snapshot_hash
                JOIN async_effects.jobs j ON j.resource_id=s.id::text
                  AND j.job_type='ownerTruth.live.recoverySnapshot' AND j.resource_type='source'
                  AND j.vault_id=s.vault_id AND j.owner_subject_id=s.owner_subject_id
                  AND j.authority_epoch=s.authority_epoch AND j.resource_version=s.source_version
                JOIN async_effects.job_attempts a ON a.job_id=j.job_id AND a.operation_id=j.operation_id
                  AND a.attempt=j.attempt AND a.stable_key=j.stable_key
                WHERE p.state='pending' AND p.publication_manifest IS NULL
                  AND j.state IN ('failed','blocked') AND j.terminal_at IS NOT NULL
                  AND a.state='terminalFailed' AND a.error_code IS NOT NULL AND a.finished_at IS NOT NULL
                GROUP BY p.id HAVING count(*)=1 AND (%s::uuid IS NULL OR bool_and(j.job_id=%s))
            )
        """
        if apply:
            query += """UPDATE owner_truth.live_recovery_snapshots p
                SET state='failed',failure_code=m.reason FROM matches m
                WHERE p.id=m.id AND p.state='pending' AND p.publication_manifest IS NULL RETURNING p.id"""
        else:
            query += "SELECT id FROM matches"
        with self._cursor() as cur:
            cur.execute(query, (job_id, job_id))
            return [str(row['id']) for row in cur.fetchall()]

    def prepare_snapshot_source(self, *, snapshot_id, context, authority_epoch):
        """Build an immutable Source command from ledger rows, never request text.

        The caller creates the Source and binds its id within this same UoW.
        This does not enqueue the legacy extraction worker or publish candidates.
        """
        from app.domain.owner_truth.source_commands import CreateTextSourceCommand
        from app.domain.owner_truth.contracts import SourceKind
        self._assert_owner(context)
        with self._cursor() as cur:
            cur.execute('SELECT session_id FROM owner_truth.live_recovery_snapshots WHERE id=%s',(snapshot_id,))
            target=cur.fetchone()
            if target is None:
                raise LiveRecoveryConflict('snapshotUnavailable')
            record=self._read(cur,str(target['session_id']),context,authority_epoch)
            cur.execute("""SELECT p.*,r.publication_authorization,s.product_session_id
                FROM owner_truth.live_recovery_snapshots p
                JOIN owner_truth.live_recovery_sessions r ON r.session_id=p.session_id
                JOIN owner_truth.interview_sessions s ON s.id=p.session_id
                WHERE p.id=%s FOR UPDATE OF p""",(snapshot_id,))
            row=cur.fetchone()
            authorization=row['publication_authorization']
            if not authorization or authorization.get('feature')!='ownerTruthCandidateReview':
                raise LiveRecoveryConflict('candidatePublicationAuthorizationRequired')
            snap=row['snapshot']
            turns = _read_turns(cur, record['sessionId'], snap['messages'], record)
            if not record.get("ownerEdits"):
                turns = live_support_turns(turns)
            source_id=str(uuid5(_NAMESPACE,'source:'+str(snapshot_id)))
            metadata=dict(origin='liveRecoverySnapshot',recoveryProtocol=PROTOCOL,
                captureMode='live',sourcePolicy='userEvidenceOnly',sessionId=record['sessionId'],
                productSessionId=str(row['product_session_id'] or record['sessionId']),
                productCaptureGeneration=record['generation'],snapshotId=str(snapshot_id),
                snapshotRevision=snap['revision'],snapshotHash=snap['hash'],
                endPositionKnown=snap['endPositionKnown'],finalSequence=snap['finalSequence'],
                receivedRanges=snap['receivedRanges'],missingRanges=snap['missingRanges'],
                completeness=('receivedComplete' if snap['endPositionKnown'] and not snap['missingRanges'] else 'partial'))
            owner_text, metadata = snapshot_envelope(turns, metadata)
            return CreateTextSourceCommand(command_id='live-recovery-source:'+str(snapshot_id),
                source_id=source_id,expected_version=0,text=owner_text,metadata=metadata,
                source_kind=SourceKind.CONVERSATION,expected_authority_epoch=authority_epoch,
                trusted_live_capacity=True)

    def bind_snapshot_source(self, *, snapshot_id, source_id, context, authority_epoch):
        self._assert_owner(context)
        with self._cursor() as cur:
            cur.execute('SELECT session_id FROM owner_truth.live_recovery_snapshots WHERE id=%s',(snapshot_id,))
            target=cur.fetchone()
            if target is None: raise LiveRecoveryConflict('snapshotUnavailable')
            self._read(cur,str(target['session_id']),context,authority_epoch)
            cur.execute("""SELECT id FROM owner_truth.sources
                WHERE id=%s AND vault_id=%s AND owner_subject_id=%s AND authority_epoch=%s
                  AND state='active' AND metadata->>'snapshotId'=%s FOR SHARE""",
                (source_id,context.vault_id,context.owner_subject_id,authority_epoch,str(snapshot_id)))
            if cur.fetchone() is None: raise LiveRecoveryConflict('snapshotSourceMismatch')
            cur.execute("""UPDATE owner_truth.live_recovery_snapshots SET source_id=%s
                WHERE id=%s AND (source_id IS NULL OR source_id=%s)""",(source_id,snapshot_id,source_id))
            if cur.rowcount!=1: raise LiveRecoveryConflict('immutableSnapshotSource')

    def publish_snapshot(self, *, snapshot_id, source_id, manifest, context, authority_epoch):
        """Commit a recovery result and settle only the latest quiescent run.

        Uses the caller's candidate/job transaction. Recovery coordinates are
        locked before snapshot/run, matching append and scan. A published run
        means the current revision is settled, not that late repair is banned.
        """
        from psycopg.types.json import Jsonb
        self._assert_owner(context)
        with self._cursor() as cur:
            cur.execute('SELECT session_id FROM owner_truth.live_recovery_snapshots WHERE id=%s', (snapshot_id,))
            target = cur.fetchone()
            if target is None:
                raise LiveRecoveryConflict('snapshotUnavailable')
            session_id = str(target['session_id'])
            record = self._read(cur, session_id, context, authority_epoch)
            cur.execute('SELECT * FROM owner_truth.live_recovery_snapshots WHERE id=%s FOR UPDATE', (snapshot_id,))
            snapshot = cur.fetchone()
            bound_source = str(snapshot['source_id']) if snapshot['source_id'] is not None else None
            if bound_source != source_id:
                raise LiveRecoveryConflict('snapshotSourceMismatch')
            if source_id is None:
                if manifest is not None:
                    raise LiveRecoveryConflict('emptySnapshotHasOwnerText')
                if any(m['role']=='owner' for m in snapshot['snapshot']['messages'].values()):
                    # Never trust a caller's empty claim. Recompute exclusions
                    # from the same locked, hash-verified original messages.
                    try:
                        self.prepare_snapshot_source(snapshot_id=snapshot_id, context=context,
                                                     authority_epoch=authority_epoch)
                    except LiveRecoveryConflict as error:
                        if str(error) != 'snapshotHasNoOwnerText':
                            raise
                    else:
                        raise LiveRecoveryConflict('emptySnapshotHasOwnerText')
                state, failure_code = 'noChange', 'noOwnerText'
            else:
                from app.domain.owner_truth.live_topics import digest
                if (not isinstance(manifest, dict) or manifest.get('snapshotId') != str(snapshot_id)
                    or manifest.get('sourceId') != source_id
                    or manifest.get('snapshotHash') != snapshot['snapshot_hash']
                    or manifest.get('hash') != digest({k:v for k,v in manifest.items() if k!='hash'})):
                    raise LiveRecoveryConflict('snapshotPublicationBindingMismatch')
                state, failure_code = ('published' if manifest['themes'] else 'noChange'), None
            if snapshot['state'] != 'pending':
                if snapshot['state'] != state or snapshot['publication_manifest'] != manifest:
                    raise LiveRecoveryConflict('immutableSnapshotPublication')
            else:
                cur.execute("""UPDATE owner_truth.live_recovery_snapshots
                    SET state=%s,publication_manifest=%s,failure_code=%s WHERE id=%s""",
                    (state, Jsonb(manifest) if manifest is not None else None, failure_code, snapshot_id))
            # A newer revision or received-but-unfrozen body still owns work.
            # Partial publication may settle too; a genuine late receipt reopens
            # the same run without resetting its absolute budget or evidence.
            if record['state'] != 'frozen' or record['pendingSnapshot']:
                return
            cur.execute('SELECT id FROM owner_truth.live_recovery_snapshots WHERE session_id=%s ORDER BY revision DESC LIMIT 1', (session_id,))
            if str(cur.fetchone()['id']) != str(snapshot_id):
                return
            cur.execute("""SELECT run.id,run.state FROM owner_truth.live_memory_runs run
                JOIN owner_truth.interview_sessions i ON i.product_session_id=run.product_session_id
                WHERE i.id=%s AND run.vault_id=%s AND run.owner_subject_id=%s
                  AND run.authority_epoch=%s AND run.capture_generation=%s
                  AND run.source_id IS NULL FOR UPDATE OF run""",
                (session_id,context.vault_id,context.owner_subject_id,authority_epoch,record['generation']))
            run = cur.fetchone()
            if run is None:
                raise LiveRecoveryConflict('recoveryRunUnavailable')
            if run['state'] not in {'collecting','organizing','published'}:
                return  # Do not resurrect a failed/cancelled or legacy-ready run.
            cur.execute("""SELECT 1 FROM owner_truth.live_memory_work_units
                WHERE run_id=%s AND kind='atomExtraction' AND state IN ('planned','running') LIMIT 1""", (run['id'],))
            if cur.fetchone() is not None:
                return
            cur.execute("UPDATE owner_truth.live_memory_runs SET state='published',updated_at=NOW() WHERE id=%s", (run['id'],))

    def _persist(self, cur, record, now):
        from psycopg.types.json import Jsonb
        refs = []
        for snap in record['snapshots']:
            if 'messages' in snap:
                cur.execute("""INSERT INTO owner_truth.live_recovery_snapshots
                    (id,session_id,revision,snapshot_hash,snapshot)
                    VALUES (%s,%s,%s,%s,%s) ON CONFLICT (session_id,revision) DO NOTHING""",
                    (snap['snapshotId'],record['sessionId'],snap['revision'],snap['hash'],Jsonb(snap)))
                cur.execute('SELECT snapshot_hash FROM owner_truth.live_recovery_snapshots WHERE session_id=%s AND revision=%s',
                            (record['sessionId'],snap['revision']))
                if cur.fetchone()['snapshot_hash'] != snap['hash']:
                    raise LiveRecoveryConflict('immutableSnapshotConflict')
            refs.append({key:snap[key] for key in ('snapshotId','revision','hash')})
        record = {**record, 'snapshots':refs}
        if record['pendingSnapshot']:
            # Only a new accepted body or final-position update can set this
            # flag. Replayed receipts and reads cannot resurrect settled work.
            cur.execute("""UPDATE owner_truth.live_memory_runs run
                SET state='organizing',updated_at=%s
                FROM owner_truth.interview_sessions i
                WHERE i.id=%s AND run.product_session_id=i.product_session_id
                  AND run.vault_id=%s AND run.owner_subject_id=%s
                  AND run.authority_epoch=%s AND run.capture_generation=%s
                  AND run.source_id IS NULL AND run.state='published'""",
                (now,record['sessionId'],record['vaultId'],record['ownerId'],
                 record['authorityEpoch'],record['generation']))
        next_scan = _date(record['draftDeadline'])
        # A complete close or newly repaired frozen snapshot is ready now.
        # draftDeadline belongs to open-scene batching, not end-of-scene latency.
        p = progress(record)
        immediately_ready = (record['state']=='repairing' and p['endPositionKnown'] and not p['missingRanges']) or (
            record['state']=='frozen' and record['pendingSnapshot'])
        if immediately_ready:next_scan = min(next_scan, now)
        if record['state'] in {'collecting','disconnected'}:
            next_scan = min(next_scan, _date(record['leaseDeadline']))
        elif record['state'] == 'repairing':
            next_scan = min(next_scan, _date(record['repairDeadline']))
        cur.execute("""UPDATE owner_truth.live_recovery_sessions SET coordinates=%s,
            next_scan_at=%s,updated_at=%s WHERE session_id=%s""",
            (Jsonb(record),next_scan,now,record['sessionId']))

    def scan(self, *, now=None, limit=16):
        """Bounded default-worker sweep. Rechecks authority; never contacts a model."""
        from app.services.owner_truth_live_long_memory import (
            LiveLongMemoryBudgetPolicy, LiveLongMemoryRunIdentity, PostgresLiveLongMemoryRepository,
            LiveLongMemoryError,
        )
        now = now or datetime.now(timezone.utc)
        if type(limit) is not int or not 1 <= limit <= 64:
            raise LiveRecoveryConflict('invalidScanLimit')
        with self._cursor() as cur:
            ready_rows = []
            if limit >= 2:
                ready_limit = limit // 2
                ready_window_start = now - timedelta(seconds=60)
                cur.execute("""WITH recent_due AS MATERIALIZED (
                        SELECT r.session_id
                        FROM owner_truth.live_recovery_sessions r
                        WHERE r.next_scan_at >= %s
                          AND r.next_scan_at <= %s
                        ORDER BY r.next_scan_at DESC, r.session_id DESC
                        LIMIT 32
                    )
                    SELECT r.*, s.product_session_id
                    FROM recent_due c
                    JOIN owner_truth.live_recovery_sessions r ON r.session_id = c.session_id
                    JOIN owner_truth.vaults v ON v.vault_id = r.vault_id
                    JOIN owner_truth.interview_sessions s ON s.id = r.session_id
                    WHERE r.next_scan_at >= %s
                      AND r.next_scan_at <= %s
                      AND r.protocol = %s
                      AND v.authority_epoch = r.authority_epoch
                      AND v.owner_subject_id = r.owner_subject_id
                      AND v.status = 'active'
                      AND s.vault_id = r.vault_id
                      AND s.owner_subject_id = r.owner_subject_id
                      AND s.authority_epoch = r.authority_epoch
                      AND (
                          (
                              r.coordinates->'state' = '"frozen"'::jsonb
                              AND r.coordinates->'pendingSnapshot' = 'true'::jsonb
                          )
                          OR CASE
                              WHEN r.coordinates->'state' = '"repairing"'::jsonb
                                   AND jsonb_typeof(r.coordinates->'finalSequence') = 'number'
                                   AND (r.coordinates->>'finalSequence') ~ '^(0|[1-9][0-9]{0,4})$'
                                   AND jsonb_typeof(r.coordinates->'messages') = 'object'
                                  THEN (
                                      CASE
                                          WHEN (r.coordinates->>'finalSequence')::bigint <= 10000
                                              THEN (
                                                  SELECT COUNT(*) = (r.coordinates->>'finalSequence')::bigint
                                                      AND COALESCE(BOOL_AND(
                                                          CASE
                                                              WHEN k ~ '^[1-9][0-9]{0,4}$'
                                                                  THEN k::bigint <= (r.coordinates->>'finalSequence')::bigint
                                                              ELSE FALSE
                                                          END
                                                      ), TRUE)
                                                  FROM jsonb_object_keys(r.coordinates->'messages') AS k
                                              )
                                          ELSE FALSE
                                      END
                                  )
                              ELSE FALSE
                          END
                      )
                    ORDER BY r.next_scan_at, r.session_id
                    FOR UPDATE OF r SKIP LOCKED
                    LIMIT %s""",
                    (ready_window_start, now, ready_window_start, now, PROTOCOL, ready_limit))
                ready_rows = cur.fetchall()
            remaining_limit = limit - len(ready_rows)
            exclude_ids = [row['session_id'] for row in ready_rows]
            exclude_sql = " AND r.session_id <> ALL(%s::uuid[])" if exclude_ids else ""
            params = (now, exclude_ids, remaining_limit) if exclude_ids else (now, remaining_limit)
            cur.execute(f"""SELECT r.*, s.product_session_id FROM owner_truth.live_recovery_sessions r
                JOIN owner_truth.vaults v ON v.vault_id=r.vault_id
                JOIN owner_truth.interview_sessions s ON s.id=r.session_id
                WHERE r.next_scan_at <= %s AND v.authority_epoch=r.authority_epoch
                  AND v.owner_subject_id=r.owner_subject_id AND v.status='active'{exclude_sql}
                  AND NOT EXISTS (
                      SELECT 1 FROM (
                          SELECT id, revision, snapshot_hash, state
                          FROM owner_truth.live_recovery_snapshots
                          WHERE session_id = r.session_id ORDER BY revision DESC LIMIT 1
                      ) p
                      WHERE r.coordinates->'state' = '"frozen"'::jsonb
                        AND r.coordinates->'pendingSnapshot' = 'false'::jsonb
                        AND jsonb_typeof(r.coordinates->'snapshots') = 'array'
                        AND to_jsonb(p.id::text) = (r.coordinates->'snapshots'->(-1))->'snapshotId'
                        AND to_jsonb(p.revision) = (r.coordinates->'snapshots'->(-1))->'revision'
                        AND to_jsonb(p.snapshot_hash::text) = (r.coordinates->'snapshots'->(-1))->'hash'
                        AND p.state IN ('published', 'noChange')
                        AND NOT EXISTS (SELECT 1 FROM owner_truth.live_recovery_snapshots other
                            WHERE other.session_id = r.session_id AND (other.state = 'pending'
                                OR (other.state = 'failed' AND (other.failure_code IS NULL
                                    OR other.publication_manifest IS NOT NULL))))
                        AND EXISTS (SELECT 1 FROM owner_truth.live_memory_runs run
                            WHERE run.product_session_id = s.product_session_id AND run.vault_id = r.vault_id
                              AND run.owner_subject_id = r.owner_subject_id AND run.authority_epoch = r.authority_epoch
                              AND to_jsonb(run.capture_generation) = r.coordinates->'generation'
                              AND run.source_id IS NULL AND run.state = 'published')
                  )
                ORDER BY r.next_scan_at,r.session_id FOR UPDATE OF r SKIP LOCKED LIMIT %s""", params)
            rows = ready_rows + cur.fetchall()
            changes = []
            for row in rows:
                record = row['coordinates']
                updated = transition(record, action='tick', generation=record['generation'], now=now)
                updated['draftDeadline'] = (now+timedelta(seconds=record['policy']['draft_seconds'])).isoformat()
                identity = LiveLongMemoryRunIdentity(
                    owner_subject_id=row['owner_subject_id'], vault_id=row['vault_id'],
                    product_session_id=str(row['product_session_id'] or row['session_id']),
                    capture_generation=record['generation'], authority_epoch=row['authority_epoch'])
                ledger = PostgresLiveLongMemoryRepository(self.connection)
                unit = None
                # A terminal draft planner must not undo the durable close/freeze.
                # The nested transaction is a PG savepoint, not a separate commit.
                try:
                    with self.connection.transaction():
                        run = ledger.begin_or_load(identity, LiveLongMemoryBudgetPolicy())
                        if run.get('state') in {'failed', 'cancelled', 'readyToPublish'}:
                            raise LiveLongMemoryError('plannerRunTerminal')
                        if run.get('state') != 'published':
                            unit = ledger.finalize_open_unit(run_id=identity.run_id, policy=LiveLongMemoryBudgetPolicy())
                except LiveLongMemoryError as error:
                    # Persist only a stable type, never exception text or transcript.
                    updated.setdefault('firstPlannerFailure', {
                        'code':type(error).__name__, 'at':now.isoformat()})
                if updated != record and updated['version'] == record['version']:
                    updated['version'] += 1
                self._persist(cur, updated, now)
                changes.append({'sessionId':str(row['session_id']), 'snapshotRevision':len(updated['snapshots']),
                                'plannedTail':unit is not None, 'state':updated['state'],
                                'plannerFailure':updated.get('firstPlannerFailure', {}).get('code')})
            return changes

    def has_due_ready_recovery(
        self,
        *,
        now=None,
        lookback_seconds: float = 5.0,
        limit: int = 16,
        statement_timeout_ms: int = 150,
    ) -> bool:
        """Bounded read-only probe for a recently ready close or late repair.

        Uses both lower and upper bounds on next_scan_at to avoid historical rows,
        loads no transcript bodies, acquires no row locks, and scopes
        statement_timeout to this probe without altering the caller or pool.
        """
        now = now or datetime.now(timezone.utc)
        if now.tzinfo is None:
            raise LiveRecoveryConflict('timezoneRequired')
        if (
            isinstance(lookback_seconds, bool)
            or not isinstance(lookback_seconds, (int, float))
            or not math.isfinite(lookback_seconds)
            or not 0 < float(lookback_seconds) <= 60.0
        ):
            raise LiveRecoveryConflict('invalidProbeLookback')
        if type(limit) is not int or not 1 <= limit <= 32:
            raise LiveRecoveryConflict('invalidProbeLimit')
        if type(statement_timeout_ms) is not int or not 1 <= statement_timeout_ms <= 5000:
            raise LiveRecoveryConflict('invalidProbeTimeout')
        since = now - timedelta(seconds=float(lookback_seconds))
        with self._cursor() as cur:
            with self.connection.transaction():
                cur.execute("SELECT current_setting('statement_timeout') AS previous_timeout")
                setting_row = cur.fetchone()
                previous_timeout = (
                    str(setting_row['previous_timeout'])
                    if setting_row is not None and setting_row.get('previous_timeout') is not None
                    else '0'
                )
                cur.execute(
                    """SELECT set_config(
                        'statement_timeout',
                        CASE
                            WHEN current_setting('statement_timeout')::interval > interval '0'
                                AND current_setting('statement_timeout')::interval < t.cap::interval
                                THEN current_setting('statement_timeout')
                            ELSE t.cap
                        END,
                        true
                    )
                    FROM (SELECT %s::text AS cap) t""",
                    (f'{statement_timeout_ms}ms',),
                )
                cur.execute(
                    """WITH candidates AS (
                        SELECT r.session_id, r.vault_id, r.owner_subject_id,
                               r.authority_epoch, r.coordinates
                        FROM owner_truth.live_recovery_sessions r
                        WHERE r.next_scan_at >= %s
                          AND r.next_scan_at <= %s
                          AND r.protocol = %s
                          AND r.publication_authorization IS NOT NULL
                          AND r.publication_authorization->>'feature' = 'ownerTruthCandidateReview'
                          AND (
                              (
                                  r.coordinates->'state' = '"frozen"'::jsonb
                                  AND r.coordinates->'pendingSnapshot' = 'true'::jsonb
                              )
                              OR (
                                  r.coordinates->'state' = '"repairing"'::jsonb
                                  AND jsonb_typeof(r.coordinates->'finalSequence') = 'number'
                                  AND (r.coordinates->>'finalSequence') ~ '^(0|[1-9][0-9]{0,4})$'
                                  AND jsonb_typeof(r.coordinates->'messages') = 'object'
                              )
                          )
                        ORDER BY r.next_scan_at DESC, r.session_id DESC
                        LIMIT %s
                    )
                    SELECT 1
                    FROM candidates r
                    JOIN owner_truth.vaults v ON v.vault_id = r.vault_id
                    JOIN owner_truth.interview_sessions s ON s.id = r.session_id
                    WHERE v.authority_epoch = r.authority_epoch
                      AND v.owner_subject_id = r.owner_subject_id
                      AND v.status = 'active'
                      AND s.vault_id = r.vault_id
                      AND s.owner_subject_id = r.owner_subject_id
                      AND s.authority_epoch = r.authority_epoch
                      AND CASE
                          WHEN r.coordinates->'state' = '"frozen"'::jsonb
                               AND r.coordinates->'pendingSnapshot' = 'true'::jsonb
                              THEN TRUE
                          WHEN r.coordinates->'state' = '"repairing"'::jsonb
                               AND jsonb_typeof(r.coordinates->'finalSequence') = 'number'
                               AND (r.coordinates->>'finalSequence') ~ '^(0|[1-9][0-9]{0,4})$'
                               AND jsonb_typeof(r.coordinates->'messages') = 'object'
                              THEN (
                                  CASE
                                      WHEN (r.coordinates->>'finalSequence')::bigint <= 10000
                                          THEN (
                                              SELECT COUNT(*) = (r.coordinates->>'finalSequence')::bigint
                                                  AND COALESCE(BOOL_AND(
                                                      CASE
                                                          WHEN k ~ '^[1-9][0-9]{0,4}$'
                                                              THEN k::bigint <= (r.coordinates->>'finalSequence')::bigint
                                                          ELSE FALSE
                                                      END
                                                  ), TRUE)
                                              FROM jsonb_object_keys(r.coordinates->'messages') AS k
                                          )
                                      ELSE FALSE
                                  END
                              )
                          ELSE FALSE
                      END
                    LIMIT 1""",
                    (since, now, PROTOCOL, limit),
                )
                found = cur.fetchone() is not None
                cur.execute(
                    "SELECT set_config('statement_timeout', %s, true)",
                    (previous_timeout,),
                )
                return found


LIVE_RECOVERY_SNAPSHOT_JOB = "ownerTruth.live.recoverySnapshot"

class LiveRecoverySnapshotScheduler:
    """Freeze Source and durable new-protocol job in the same short transaction.

    Old workers only claim their old job type. This lane cannot silently fall
    back to atomic-candidate publication when a theme-capable worker is absent.
    """
    def __init__(self, store):
        self.store = store

    def run_once(self):
        from dataclasses import replace
        from app.domain.owner_truth.source_commands import (
            OwnerTruthCommandContext, OwnerTruthCommandAuthorizationCapture)
        from app.services.owner_truth_source import build_source_created_effect_intent
        with self.store.request_unit_of_work(correlation_id='live-snapshot-schedule',command_id='live-snapshot-schedule'):
            repo=self.store.owner_truth_live_recovery_repository()
            with repo._cursor() as cur:
                # Lock recovery first, matching append/scan lock order. A session
                # with newer snapshots still has its revisions processed in order.
                cur.execute("""SELECT r.session_id,r.vault_id,r.owner_subject_id,r.authority_epoch,
                        r.publication_authorization
                    FROM owner_truth.live_recovery_sessions r
                    JOIN owner_truth.vaults v ON v.vault_id=r.vault_id
                    WHERE r.publication_authorization IS NOT NULL
                      AND v.status='active' AND v.owner_subject_id=r.owner_subject_id
                      AND v.authority_epoch=r.authority_epoch
                      AND EXISTS(SELECT 1 FROM owner_truth.live_recovery_snapshots p
                         WHERE p.session_id=r.session_id AND p.source_id IS NULL AND p.state='pending')
                    ORDER BY r.next_scan_at,r.session_id FOR UPDATE OF r SKIP LOCKED LIMIT 1""")
                row=cur.fetchone()
                if row is None:return {'status':'idle'}
                cur.execute("""SELECT id FROM owner_truth.live_recovery_snapshots
                    WHERE session_id=%s AND source_id IS NULL AND state='pending'
                    ORDER BY revision LIMIT 1 FOR UPDATE""",(row['session_id'],))
                snapshot_id=str(cur.fetchone()['id'])
                context=OwnerTruthCommandContext(vault_id=row['vault_id'],owner_subject_id=row['owner_subject_id'],
                    actor_subject_id=row['owner_subject_id'],authorization_capture=
                    OwnerTruthCommandAuthorizationCapture.from_value_minimized_payload(row['publication_authorization']))
                try:
                    command=repo.prepare_snapshot_source(snapshot_id=snapshot_id,context=context,authority_epoch=row['authority_epoch'])
                except LiveRecoveryConflict as error:
                    if str(error) != 'snapshotHasNoOwnerText':raise
                    # No Candidate job follows an empty snapshot. Let its final
                    # private unit finish before consuming the only settlement trigger.
                    cur.execute("""SELECT 1 FROM owner_truth.live_memory_work_units u
                        JOIN owner_truth.live_memory_runs run ON run.id=u.run_id
                        JOIN owner_truth.interview_sessions i ON i.product_session_id=run.product_session_id
                            AND i.vault_id=run.vault_id AND i.owner_subject_id=run.owner_subject_id
                        JOIN owner_truth.live_recovery_sessions r ON r.session_id=i.id
                        WHERE i.id=%s AND run.authority_epoch=r.authority_epoch
                          AND run.capture_generation=(r.coordinates->>'generation')::integer
                          AND run.state IN ('collecting','organizing')
                          AND u.state IN ('planned','running') AND u.kind='atomExtraction' LIMIT 1""",
                        (row['session_id'],))
                    if cur.fetchone() is not None:
                        return {'status':'waiting','reason':'excludedTurnsSettling'}
                    # Empty/assistant-only input is explicit noChange, not an
                    # invented successful end or a candidate extraction failure.
                    repo.publish_snapshot(snapshot_id=snapshot_id,source_id=None,manifest=None,
                        context=context,authority_epoch=row['authority_epoch'])
                    return {'status':'noChange','reason':'noOwnerText'}
                record=command.write_record(context=context)
                source=self.store.create_owner_truth_source(record)
                repo.bind_snapshot_source(snapshot_id=snapshot_id,source_id=source.source_id,context=context,authority_epoch=row['authority_epoch'])
                intent=replace(build_source_created_effect_intent(record=record,source=source),job_type=LIVE_RECOVERY_SNAPSHOT_JOB)
                self.store.effect_kernel_repository().accept(intent)
                # Recovery Sources are immutable revisions, not the one legacy
                # final Source binding. Start the run clock once without inventing
                # a final watermark or rebinding that legacy Source identity.
                cur.execute('''UPDATE owner_truth.live_memory_runs run SET
                    organization_started_at=COALESCE(run.organization_started_at,NOW()),
                    last_progress_at=COALESCE(run.last_progress_at,NOW()),
                    state=CASE WHEN run.state='collecting' THEN 'organizing' ELSE run.state END
                    FROM owner_truth.interview_sessions i JOIN owner_truth.live_recovery_sessions r ON r.session_id=i.id
                    WHERE i.id=%s AND run.product_session_id=i.product_session_id
                      AND run.vault_id=r.vault_id AND run.owner_subject_id=r.owner_subject_id
                      AND run.authority_epoch=r.authority_epoch
                      AND run.capture_generation=(r.coordinates->>'generation')::integer''',(row['session_id'],))
                if cur.rowcount!=1:raise LiveRecoveryConflict('recoveryRunUnavailable')
                return {'status':'scheduled','snapshotId':snapshot_id,'sourceId':source.source_id,'jobType':intent.job_type}
