"""Private, bounded server-side context for text Echo follow-up questions.

This is deliberately not an Owner Truth Source, Candidate or MemoryVersion.
It holds only the most recent completed text exchanges for one authenticated
Owner and product session so a new client request can resolve ordinary
references such as "那一年呢" without trusting a client-supplied history.
Formal facts remain independently selected from the current projection.
"""

from __future__ import annotations

from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass, replace
from hashlib import sha256
from datetime import datetime, timedelta, timezone
import json
import re
from threading import RLock
from typing import Any, Mapping, Protocol, Sequence

from app.domain.owner_truth.source_commands import OwnerTruthCommandContext
from app.domain.owner_truth.echo_exclusions import owner_instruction
from app.domain.owner_truth.fact_scope import effective_narrative, fact_sentences, stage, year_subject
from app.services.echo_formal_evidence import internal_text
from app.services.owner_truth_live_memory_support import refusal_scope, unrestricted_context


OWNER_TRUTH_ECHO_CONVERSATION_CONTEXT_SCHEMA_VERSION = (
    "owner-truth-echo-conversation-context-v1"
)
OWNER_TRUTH_ECHO_CONVERSATION_MAX_TURNS = 6
OWNER_TRUTH_ECHO_CONVERSATION_MAX_TURN_CHARS = 500
OWNER_TRUTH_ECHO_CONVERSATION_MAX_TOTAL_CHARS = 2_400
OWNER_TRUTH_ECHO_CONVERSATION_RETENTION_SECONDS = 86_400
# A demonstrative can introduce a new subject. Replace the query only when
# the whole utterance is a reference, never on a prefix of a longer question.
_FOLLOW_UP_REFERENCE = re.compile(
    r"(?:那|这|它|该|刚才|刚刚|上面|前面|然后)"
    r"(?:个|件事?|位|所|年|一年|天|一天|道|段|次|部分|里|时|时候|个人)?"
    r"(?:是|在|还有|有|又是|还是)?"
    r"(?:谁|谁的|哪年|哪一年|哪天|哪一天|哪里|哪儿|什么时候|多久|多少|什么|什么原因|"
    r"怎么回事|为什么|怎么样|怎么了|后来|然后|接着|发生了什么|结果如何)?"
    r"(?:呢|吗|呀|啊)?"
)


def _is_follow_up_reference(text: str) -> bool:
    compact = re.sub(r"[\s，,。.!！?？]", "", text)
    return bool(_FOLLOW_UP_REFERENCE.fullmatch(compact) or re.fullmatch(r"(?:是)?哪一?年[呢呀]?", compact))


def needs_reference_clarification(query, turns):
    return _is_follow_up_reference(query) and not any(
        t["role"] == "user" and not _is_follow_up_reference(t["text"]) for t in turns
    )


class OwnerTruthEchoConversationContextError(ValueError):
    """The private text Echo context contract cannot be satisfied."""


class OwnerTruthEchoConversationContextAccessDenied(
    OwnerTruthEchoConversationContextError
):
    """A caller tried to read or write another Owner's text context."""


@dataclass(frozen=True)
class OwnerTruthRetrievalQueryResolution:
    """A server-owned query rewrite used only before formal-memory retrieval."""

    retrieval_query: str
    used_history: bool
    source: str


def resolve_owner_truth_retrieval_query(
    *,
    query: str,
    recent_turns: Sequence[Mapping[str, Any]],
    memory_dialogue_enabled: bool = False,
) -> OwnerTruthRetrievalQueryResolution:
    """Resolve a narrow follow-up reference from authenticated session history.

    The returned text is a retrieval cue, not evidence: the answer still must
    be grounded solely in the current authorized formal-memory projection.  We
    deliberately use only a prior *user* turn from the same product session,
    never a model answer or client-supplied cross-session history.
    """

    normalized = " ".join(str(query or "").split())
    if memory_dialogue_enabled:
        from app.services.owner_truth_memory_dialogue import same_session_topic_cue
        cue = same_session_topic_cue(normalized, recent_turns)
        return OwnerTruthRetrievalQueryResolution(
            retrieval_query=cue or normalized,
            used_history=cue is not None,
            source="sameProductSessionUserTurn" if cue else "currentQuery",
        )
    if not normalized or not _is_follow_up_reference(normalized):
        return OwnerTruthRetrievalQueryResolution(
            retrieval_query=normalized,
            used_history=False,
            source="currentQuery",
        )
    for turn in reversed(recent_turns):
        if not isinstance(turn, Mapping) or str(turn.get("role") or "") != "user":
            continue
        previous = " ".join(str(turn.get("text") or "").split())
        if not previous or _is_follow_up_reference(previous):
            continue
        return OwnerTruthRetrievalQueryResolution(
            retrieval_query=previous,
            used_history=True,
            source="sameProductSessionUserTurn",
        )
    return OwnerTruthRetrievalQueryResolution(
        retrieval_query=normalized,
        used_history=False,
        source="currentQuery",
    )


def _nonblank(value: Any, *, field: str, maximum: int = 128) -> str:
    normalized = " ".join(str(value or "").split())
    if not normalized:
        raise OwnerTruthEchoConversationContextError(f"{field} must be nonblank")
    if len(normalized) > maximum:
        raise OwnerTruthEchoConversationContextError(f"{field} exceeds the supported length")
    return normalized


def _turn_text(value: Any, *, field: str, role: str) -> str:
    normalized = " ".join(str(value or "").split())
    if not normalized:
        raise OwnerTruthEchoConversationContextError(f"{field} must be nonblank")
    limit = OWNER_TRUTH_ECHO_CONVERSATION_MAX_TURN_CHARS
    if len(normalized) <= limit:
        return normalized
    # Never leave an obsolete year in the prompt when the actual correction
    # lies past the excerpt. Keep only an unambiguous event and its correction.
    corrections = re.findall(r"(?:更正|纠正|实际|应该)[为是在于]?\s*((?:19|20)\d{2}\s*年)", normalized)
    subject_changes = re.findall(r"不是我[，, ]*是(?:我(?:的)?)?(父亲|母亲|爸爸|妈妈|丈夫|妻子|哥哥|姐姐|儿子|女儿)", normalized)
    if role == "user" and (corrections or subject_changes):
        # A year-only cue would silently make someone else's correction the speaker's.
        if not subject_changes:
            dated = [normalized[a:b] for a, b in fact_sentences(normalized)
                     if re.search(r"(?:19|20)\d{2}\s*年", normalized[a:b])]
            subjects = {year_subject(part) for part in dated} - {""}
            degrees = {stage(part) for part in dated} - {""}
            if subjects - {"我"} or len(degrees) > 1:
                source = "".join(dated)
                if len(source) <= limit:
                    return effective_narrative(source, limit)[0]
                return "这段讲述的更正范围需要本人核对。"
        events = set(re.findall(r"毕业|入学|出生|结婚|工作|退休|搬家", normalized))
        if len(events) > 1:
            return "这段讲述有多个事件，更正范围需要本人核对。"
        subject = "不是我，是我" + subject_changes[-1] + "；" if subject_changes else ""
        when = "为" + corrections[-1] if corrections else ""
        return "本场用户更正：" + subject + next(iter(events), "时间" if when else "具体事件") + when + "，其余细节待核对。"
    marker = "【中间省略，需核对原文】"
    return normalized[:180] + marker + normalized[-(limit - 180 - len(marker)):]


def _assert_owner_context(context: OwnerTruthCommandContext) -> None:
    if not isinstance(context, OwnerTruthCommandContext):
        raise OwnerTruthEchoConversationContextAccessDenied(
            "owner truth command context is required"
        )
    if context.actor_subject_id != context.owner_subject_id:
        raise OwnerTruthEchoConversationContextAccessDenied(
            "only the Vault Owner may use private text Echo context"
        )


@dataclass(frozen=True)
class OwnerTruthEchoConversationTurn:
    request_id: str
    role: str
    text: str
    evidence: tuple[dict, ...] = ()
    exclusion: str = ""

    def __post_init__(self) -> None:
        if self.role not in {"user", "assistant"}:
            raise OwnerTruthEchoConversationContextError("text Echo turn role is invalid")
        object.__setattr__(
            self,
            "request_id",
            _nonblank(self.request_id, field="text Echo request id"),
        )
        object.__setattr__(self, "text", _turn_text(self.text, field="text Echo turn text", role=self.role))

    def prompt_contract(self) -> dict[str, str]:
        return {"role": self.role, "text": self.text}

    def persistence_contract(self) -> dict[str, Any]:
        return {
            "requestId": self.request_id,
            "evidence": list(self.evidence),
            "exclusion": self.exclusion,
            "role": self.role,
            "text": self.text,
        }


@dataclass(frozen=True)
class OwnerTruthEchoConversationContextSnapshot:
    vault_id: str
    owner_subject_id: str
    product_session_id: str
    turns: tuple[OwnerTruthEchoConversationTurn, ...]
    revision: int
    state: str

    @property
    def prompt_turns(self) -> list[dict[str, str]]:
        return [item.prompt_contract() for item in self.turns if item.exclusion != "hidden"]

    def public_summary(self, *, source: str) -> dict[str, Any]:
        return {
            "schemaVersion": OWNER_TRUTH_ECHO_CONVERSATION_CONTEXT_SCHEMA_VERSION,
            "source": source,
            "state": self.state,
            "productSessionId": self.product_session_id,
            "turnCount": len(self.prompt_turns),
            "revision": self.revision,
        }


class OwnerTruthEchoConversationContextRepository(Protocol):
    def context_savepoint(self) -> AbstractContextManager:
        ...

    def read(
        self,
        *,
        context: OwnerTruthCommandContext,
        product_session_id: str,
    ) -> OwnerTruthEchoConversationContextSnapshot:
        ...

    def append_exchange(
        self,
        *,
        context: OwnerTruthCommandContext,
        product_session_id: str,
        request_id: str,
        user_text: str,
        assistant_text: str,
        evidence: tuple[dict, ...] = (),
        expected_revision: int | None = None,
        reset: bool = False,
        previous_turn_id: str | None = None,
    ) -> OwnerTruthEchoConversationContextSnapshot:
        ...


class OwnerTruthEchoConversationContextStore(Protocol):
    def request_unit_of_work(
        self,
        *,
        correlation_id: str,
        command_id: str,
    ) -> AbstractContextManager[Any]:
        ...

    def owner_truth_echo_conversation_context_repository(
        self,
    ) -> OwnerTruthEchoConversationContextRepository:
        ...


def _empty_snapshot(
    *,
    context: OwnerTruthCommandContext,
    product_session_id: str,
    state: str = "empty",
) -> OwnerTruthEchoConversationContextSnapshot:
    return OwnerTruthEchoConversationContextSnapshot(
        vault_id=context.vault_id,
        owner_subject_id=context.owner_subject_id,
        product_session_id=product_session_id,
        turns=(),
        revision=0,
        state=state,
    )


def _normalize_persisted_turns(value: Any) -> tuple[OwnerTruthEchoConversationTurn, ...]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as error:
            raise OwnerTruthEchoConversationContextError(
                "persisted text Echo context is not valid JSON"
            ) from error
    if not isinstance(value, list):
        raise OwnerTruthEchoConversationContextError("persisted text Echo turns must be an array")
    turns: list[OwnerTruthEchoConversationTurn] = []
    for item in value:
        if not isinstance(item, Mapping):
            raise OwnerTruthEchoConversationContextError("persisted text Echo turn is invalid")
        turns.append(
            OwnerTruthEchoConversationTurn(
                request_id=str(item.get("requestId") or ""),
                role=str(item.get("role") or ""),
                text=str(item.get("text") or ""),
                evidence=tuple(item.get("evidence") or ()),
                exclusion=str(item.get("exclusion") or ("hidden" if "evidence" not in item else "")),
            )
        )
    return _bounded_turns(turns)


def _merge_exchange(existing, user, assistant, original, evidence, previous_turn_id):
    action, allowed = owner_instruction(original)
    if action:
        scope = refusal_scope(original) if action == "exclude" else None
        if action in {"previous", "correct"} or scope:
            last = next((turn for turn in reversed(existing) if turn.role == "user"
                         and (previous_turn_id is None or turn.request_id == previous_turn_id)), None)
            if last and last.exclusion != "hidden":
                safe = unrestricted_context(last.text, scope) if scope else ""
                existing = tuple(turn for turn in existing if turn.request_id != last.request_id)
                existing += (replace(last, text=safe or "[withheld]", evidence=(),
                                     exclusion="exclude" if safe else "hidden"),)
        elif action in {"stop", "clarify"}:
            existing = ()
        elif action == "exclude" and allowed:
            # Comma-bound instructions already removed the targeted sentence.
            # Resolve a standalone suffix before applying the excerpt budget.
            body = original.strip().rstrip("。！？!?；;")
            tail = re.split(r"[，,。！？!?；;\n]", body)[-1]
            if not body.removesuffix(tail).rstrip().endswith(("，", ",")) and (local := refusal_scope(tail)):
                allowed = unrestricted_context(allowed, local)
        user = replace(user, text=allowed or "[withheld]", exclusion=action if allowed else "hidden")
        return _bounded_turns((*existing, user))
    if assistant is None:
        return _bounded_turns((*existing, user))
    return _bounded_turns((*existing, user, replace(assistant, evidence=tuple(evidence))))


def answer_evidence(store, owner, refs, materialization):
    # The self persona line carries only scope/lifecycle, never a stored fact.
    refs = [r for r in refs if not (
        r.get("source") == "persona" and r.get("refId") == f"persona:personal:{owner}"
    )]
    materialization = materialization or {}
    authority = materialization.get("authority") or {}
    evidence = [dict(source="projection", refId=c["memoryVersionId"], sourceId=c["sourceId"],
                     sourceVersion=c["sourceVersion"], authorityEpoch=authority.get("authorityEpoch"),
                     checkpoint=authority.get("projectionCheckpoint"))
                for c in materialization.get("typedCitations", [])]
    if any(r.get("source") == "archive" for r in refs):
        archives = _archive_versions(store, owner)
        evidence.extend(dict(source="archive", refId=r["refId"], version=archives.get(r["refId"]))
                        for r in refs if r.get("source") == "archive")
    if any(r.get("source") not in {"archive", "ownerTruthMemoryProjection"} for r in refs) or (
        refs and not evidence
    ):
        evidence.append({"source": "unverified"})
    return tuple(evidence)


def _archive_versions(store, owner):
    from app.services.context_packet import ContextPacketBuilder
    return {item["id"]: sha256(json.dumps(item, sort_keys=True, default=str).encode()).hexdigest()
            for item in store.list_archive_items(owner) if ContextPacketBuilder._generation_allowed(item)}


def invalid_evidence(store, context, evidence):
    from app.services.owner_truth_memory_projection import OwnerTruthMemoryProjectionService
    from app.domain.owner_truth.memory_projection import OwnerTruthMemoryProjectionError
    archives, projection = None, None
    def current(item):
        nonlocal archives, projection
        if not isinstance(item, dict):
            return False
        if item.get("source") == "archive":
            if archives is None:
                archives = _archive_versions(store, context.owner_subject_id)
            return bool(item.get("version")) and archives.get(item.get("refId")) == item["version"]
        if item.get("source") != "projection":
            return False
        if projection is None:
            try:
                projection = OwnerTruthMemoryProjectionService(store).read_for_citation_check(context=context)
            except OwnerTruthMemoryProjectionError:
                projection = {}
        return (projection.get("state") == "ready" and item.get("checkpoint")
                and item["checkpoint"] == projection.get("checkpoint")
                and item.get("authorityEpoch") == projection.get("authorityEpoch"))

    return [ref for ref in evidence if not current(ref)]


def _bounded_turns(
    turns: Sequence[OwnerTruthEchoConversationTurn],
) -> tuple[OwnerTruthEchoConversationTurn, ...]:
    bounded = list(turns)
    while bounded and (
        len(bounded) > OWNER_TRUTH_ECHO_CONVERSATION_MAX_TURNS
        or sum(len(item.text) for item in bounded)
        > OWNER_TRUTH_ECHO_CONVERSATION_MAX_TOTAL_CHARS
    ):
        oldest = bounded.pop(0)
        if bounded and bounded[0].request_id == oldest.request_id:
            bounded.pop(0)
    return tuple(bounded)


class InMemoryOwnerTruthEchoConversationContextRepository:
    """Thread-safe semantic double for text Echo context persistence."""

    def __init__(self) -> None:
        self._lock = RLock()
        self._records: dict[tuple[str, str, str], dict[str, Any]] = {}
        self._answer_turns = {}

    def lock_turn(self, key, now):
        from app.services.echo_answer_turns import memory_turn
        return memory_turn(self._answer_turns, self._lock, key, now)

    def context_savepoint(self):
        return nullcontext()

    def read(
        self,
        *,
        context: OwnerTruthCommandContext,
        product_session_id: str,
    ) -> OwnerTruthEchoConversationContextSnapshot:
        _assert_owner_context(context)
        product_session_id = _nonblank(
            product_session_id,
            field="text Echo product session id",
        )
        key = (context.vault_id, context.owner_subject_id, product_session_id)
        with self._lock:
            record = self._records.get(key)
            if record is None:
                return _empty_snapshot(context=context, product_session_id=product_session_id)
            expires_at = record.get("expiresAt")
            if isinstance(expires_at, datetime) and expires_at <= datetime.now(timezone.utc):
                del self._records[key]
                return _empty_snapshot(
                    context=context,
                    product_session_id=product_session_id,
                    state="expired",
                )
            turns = _normalize_persisted_turns(record.get("turns"))
            return OwnerTruthEchoConversationContextSnapshot(
                vault_id=context.vault_id,
                owner_subject_id=context.owner_subject_id,
                product_session_id=product_session_id,
                turns=turns,
                revision=int(record.get("revision") or 0),
                state="ready",
            )

    def append_exchange(
        self,
        *,
        context: OwnerTruthCommandContext,
        product_session_id: str,
        request_id: str,
        user_text: str,
        assistant_text: str,
        evidence: tuple[dict, ...] = (),
        expected_revision: int | None = None,
        reset: bool = False,
        previous_turn_id: str | None = None,
    ) -> OwnerTruthEchoConversationContextSnapshot:
        _assert_owner_context(context)
        product_session_id = _nonblank(
            product_session_id,
            field="text Echo product session id",
        )
        request_id = _nonblank(request_id, field="text Echo request id")
        user_turn = OwnerTruthEchoConversationTurn(
            request_id=request_id,
            role="user",
            text=user_text,
        )
        assistant_turn = OwnerTruthEchoConversationTurn(
            request_id=request_id,
            role="assistant",
            text=assistant_text,
        ) if assistant_text else None
        key = (context.vault_id, context.owner_subject_id, product_session_id)
        with self._lock:
            existing = self.read(context=context, product_session_id=product_session_id)
            if any(item.request_id == request_id for item in existing.turns):
                return OwnerTruthEchoConversationContextSnapshot(
                    vault_id=existing.vault_id,
                    owner_subject_id=existing.owner_subject_id,
                    product_session_id=existing.product_session_id,
                    turns=existing.turns,
                    revision=existing.revision,
                    state="deduplicated",
                )
            if expected_revision is not None and existing.revision != expected_revision:
                raise OwnerTruthEchoConversationContextError("context revision changed")
            turns = _merge_exchange(() if reset else existing.turns, user_turn, assistant_turn,
                                    user_text, evidence, previous_turn_id)
            revision = existing.revision + 1
            self._records[key] = {
                "turns": [item.persistence_contract() for item in turns],
                "revision": revision,
                "expiresAt": datetime.now(timezone.utc)
                + timedelta(seconds=OWNER_TRUTH_ECHO_CONVERSATION_RETENTION_SECONDS),
            }
            return OwnerTruthEchoConversationContextSnapshot(
                vault_id=context.vault_id,
                owner_subject_id=context.owner_subject_id,
                product_session_id=product_session_id,
                turns=turns,
                revision=revision,
                state="ready",
            )


class PostgresOwnerTruthEchoConversationContextRepository:
    """PostgreSQL persistence for bounded, expiring text Echo context."""

    def __init__(self, connection: Any) -> None:
        if connection is None:
            raise ValueError("an active database connection is required")
        self._connection = connection

    def lock_turn(self, key, now):
        from app.services.echo_answer_turns import postgres_turn
        return postgres_turn(self._connection, key, now)

    @contextmanager
    def context_savepoint(self):
        from psycopg import Error
        try:
            with self._connection.transaction():
                yield
        except Error as error:
            raise OwnerTruthEchoConversationContextError("context write unavailable") from error

    def expire_batch(self, *, apply=False, limit=200):
        from app.services.echo_answer_turns import expire_turns
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("invalid cleanup batch size")
        with self._cursor() as cur:
            deleted = 0
            if apply:
                cur.execute("""WITH expired AS (
                    SELECT vault_id, owner_subject_id, product_session_id
                    FROM owner_truth.echo_conversation_contexts
                    WHERE expires_at <= now() ORDER BY expires_at
                    LIMIT %s FOR UPDATE SKIP LOCKED
                ) DELETE FROM owner_truth.echo_conversation_contexts AS c USING expired AS e
                  WHERE (c.vault_id, c.owner_subject_id, c.product_session_id)
                      = (e.vault_id, e.owner_subject_id, e.product_session_id)
                    AND c.expires_at <= now()""", (limit,))
                deleted = cur.rowcount
            cur.execute("""SELECT count(*) AS backlog,
                           coalesce(extract(epoch FROM now()-min(expires_at)), 0)::bigint AS age
                           FROM owner_truth.echo_conversation_contexts WHERE expires_at <= now()""")
            stats = cur.fetchone()
            turns = expire_turns(cur, limit=limit, apply=apply, report=True)
            return dict(deleted=deleted, backlog=stats["backlog"], oldestExpiredSeconds=stats["age"],
                        turns=turns)

    def read(
        self,
        *,
        context: OwnerTruthCommandContext,
        product_session_id: str,
    ) -> OwnerTruthEchoConversationContextSnapshot:
        _assert_owner_context(context)
        product_session_id = _nonblank(
            product_session_id,
            field="text Echo product session id",
        )
        with self._cursor() as cursor:
            cursor.execute(
                """
                DELETE FROM owner_truth.echo_conversation_contexts
                WHERE vault_id = %s AND owner_subject_id = %s
                  AND product_session_id = %s AND expires_at <= NOW()
                """,
                (context.vault_id, context.owner_subject_id, product_session_id),
            )
            cursor.execute(
                """
                SELECT turns, revision
                FROM owner_truth.echo_conversation_contexts
                WHERE vault_id = %s AND owner_subject_id = %s
                  AND product_session_id = %s AND expires_at > NOW()
                """,
                (context.vault_id, context.owner_subject_id, product_session_id),
            )
            row = cursor.fetchone()
        if row is None:
            return _empty_snapshot(context=context, product_session_id=product_session_id)
        turns = _normalize_persisted_turns(row["turns"])
        return OwnerTruthEchoConversationContextSnapshot(
            vault_id=context.vault_id,
            owner_subject_id=context.owner_subject_id,
            product_session_id=product_session_id,
            turns=turns,
            revision=int(row["revision"]),
            state="ready",
        )

    def append_exchange(
        self,
        *,
        context: OwnerTruthCommandContext,
        product_session_id: str,
        request_id: str,
        user_text: str,
        assistant_text: str,
        evidence: tuple[dict, ...] = (),
        expected_revision: int | None = None,
        reset: bool = False,
        previous_turn_id: str | None = None,
    ) -> OwnerTruthEchoConversationContextSnapshot:
        _assert_owner_context(context)
        product_session_id = _nonblank(
            product_session_id,
            field="text Echo product session id",
        )
        request_id = _nonblank(request_id, field="text Echo request id")
        new_turns = (
            OwnerTruthEchoConversationTurn(
                request_id=request_id,
                role="user",
                text=user_text,
            ),
            OwnerTruthEchoConversationTurn(
                request_id=request_id,
                role="assistant",
                text=assistant_text,
            ) if assistant_text else None,
        )
        with self._cursor() as cursor:
            # An expired row must not be revived as if it were a current
            # conversation. Delete it before locking the active record so a
            # new exchange starts a fresh, bounded context.
            cursor.execute(
                """
                DELETE FROM owner_truth.echo_conversation_contexts
                WHERE vault_id = %s AND owner_subject_id = %s
                  AND product_session_id = %s AND expires_at <= NOW()
                """,
                (context.vault_id, context.owner_subject_id, product_session_id),
            )
            cursor.execute(
                """
                SELECT turns, revision
                FROM owner_truth.echo_conversation_contexts
                WHERE vault_id = %s AND owner_subject_id = %s
                  AND product_session_id = %s
                FOR UPDATE
                """,
                (context.vault_id, context.owner_subject_id, product_session_id),
            )
            row = cursor.fetchone()
            existing = () if row is None else _normalize_persisted_turns(row["turns"])
            if any(item.request_id == request_id for item in existing):
                return OwnerTruthEchoConversationContextSnapshot(
                    vault_id=context.vault_id,
                    owner_subject_id=context.owner_subject_id,
                    product_session_id=product_session_id,
                    turns=existing,
                    revision=int(row["revision"]),
                    state="deduplicated",
                )
            if expected_revision is not None and (int(row["revision"]) if row else 0) != expected_revision:
                raise OwnerTruthEchoConversationContextError("context revision changed")
            turns = _merge_exchange(() if reset else existing, *new_turns, user_text, evidence, previous_turn_id)
            revision = 1 if row is None else int(row["revision"]) + 1
            payload = [item.persistence_contract() for item in turns]
            if row is None:
                cursor.execute(
                    """
                    INSERT INTO owner_truth.echo_conversation_contexts (
                        vault_id, owner_subject_id, product_session_id,
                        turns, revision, expires_at
                    ) VALUES (%s, %s, %s, %s, %s, NOW() + INTERVAL '24 hours')
                    """,
                    self._adapt_params(
                        (
                            context.vault_id,
                            context.owner_subject_id,
                            product_session_id,
                            payload,
                            revision,
                        )
                    ),
                )
            else:
                cursor.execute(
                    """
                    UPDATE owner_truth.echo_conversation_contexts
                    SET turns = %s, revision = %s,
                        expires_at = NOW() + INTERVAL '24 hours', updated_at = NOW()
                    WHERE vault_id = %s AND owner_subject_id = %s
                      AND product_session_id = %s
                    """,
                    self._adapt_params(
                        (
                            payload,
                            revision,
                            context.vault_id,
                            context.owner_subject_id,
                            product_session_id,
                        )
                    ),
                )
        return OwnerTruthEchoConversationContextSnapshot(
            vault_id=context.vault_id,
            owner_subject_id=context.owner_subject_id,
            product_session_id=product_session_id,
            turns=turns,
            revision=revision,
            state="ready",
        )

    def _cursor(self):
        try:
            from psycopg.rows import dict_row
        except ImportError:  # pragma: no cover - production dependency
            dict_row = None
        return self._connection.cursor(row_factory=dict_row)

    @staticmethod
    def _adapt_params(values: tuple[Any, ...]) -> tuple[Any, ...]:
        try:
            from psycopg.types.json import Jsonb
        except ImportError:  # pragma: no cover - production dependency
            return tuple(
                json.dumps(value, ensure_ascii=False, separators=(",", ":"))
                if isinstance(value, (dict, list))
                else value
                for value in values
            )
        return tuple(Jsonb(value) if isinstance(value, (dict, list)) else value for value in values)


class OwnerTruthEchoConversationContextService:
    """Server-owned bounded context used only to disambiguate text Echo."""

    def __init__(self, store: OwnerTruthEchoConversationContextStore) -> None:
        self._store = store

    def read_recent(
        self,
        *,
        context: OwnerTruthCommandContext,
        product_session_id: str,
    ) -> OwnerTruthEchoConversationContextSnapshot:
        _assert_owner_context(context)
        with self._store.request_unit_of_work(
            correlation_id=f"owner-truth-echo-context-read-{context.vault_id}",
            command_id="ownerTruthEchoConversationContextRead",
        ):
            snapshot = self._store.owner_truth_echo_conversation_context_repository().read(
                context=context,
                product_session_id=product_session_id,
            )
            invalid = invalid_evidence(self._store, context, [ref for t in snapshot.turns for ref in t.evidence])
            # A question may quote the same evidence as its now-ineligible answer.
            excluded = {turn.request_id for turn in snapshot.turns
                        if any(ref in invalid for ref in turn.evidence)
                        or (turn.role == "assistant" and internal_text(turn.text))}
            return replace(snapshot, turns=tuple(
                turn for turn in snapshot.turns if turn.request_id not in excluded
            ))

    def record_answered_exchange(
        self,
        *,
        context: OwnerTruthCommandContext,
        product_session_id: str,
        request_id: str,
        user_text: str,
        assistant_text: str,
        evidence: tuple[dict, ...] = (),
    ) -> OwnerTruthEchoConversationContextSnapshot:
        _assert_owner_context(context)
        with self._store.request_unit_of_work(
            correlation_id=f"owner-truth-echo-context-write-{context.vault_id}",
            command_id="ownerTruthEchoConversationContextWrite",
        ):
            return self._store.owner_truth_echo_conversation_context_repository().append_exchange(
                context=context,
                product_session_id=product_session_id,
                request_id=request_id,
                user_text=user_text,
                assistant_text=assistant_text,
                evidence=evidence,
            )


__all__ = [
    "InMemoryOwnerTruthEchoConversationContextRepository",
    "OWNER_TRUTH_ECHO_CONVERSATION_CONTEXT_SCHEMA_VERSION",
    "OWNER_TRUTH_ECHO_CONVERSATION_MAX_TOTAL_CHARS",
    "OWNER_TRUTH_ECHO_CONVERSATION_MAX_TURN_CHARS",
    "OWNER_TRUTH_ECHO_CONVERSATION_MAX_TURNS",
    "OWNER_TRUTH_ECHO_CONVERSATION_RETENTION_SECONDS",
    "OwnerTruthEchoConversationContextAccessDenied",
    "OwnerTruthEchoConversationContextError",
    "OwnerTruthEchoConversationContextService",
    "OwnerTruthEchoConversationContextSnapshot",
    "OwnerTruthEchoConversationContextStore",
    "OwnerTruthEchoConversationContextRepository",
    "OwnerTruthEchoConversationTurn",
    "OwnerTruthRetrievalQueryResolution",
    "PostgresOwnerTruthEchoConversationContextRepository",
    "resolve_owner_truth_retrieval_query",
]
