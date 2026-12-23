"""Fail-closed semantic support contract for closed Live memory drafts.

The model supplies semantic judgments, while this module verifies their
structure and applies them before any CandidateProposal is constructed.
"""

from __future__ import annotations

from hashlib import sha256
import json
import re
from typing import Any, Mapping, Sequence

from app.domain.owner_truth.echo_exclusions import usable_turns
from app.domain.owner_truth.echo_evidence import declarative_part
from app.services.owner_truth_live_memory_contract_errors import contract_failure


LIVE_MEMORY_SUPPORT_SCHEMA_VERSION = "owner-truth-live-memory-support-v1"
LIVE_MEMORY_SUPPORT_VALIDATOR_VERSION = "live-memory-support-validator-v3"

_SPEECH_ACTS = frozenset(
    {
        "assertion",
        "correction",
        "timeSupplement",
        "query",
        "quotedSpeech",
        "ambiguous",
        "conversationControl",
    }
)
_FACT_BEARING_ACTS = frozenset({"assertion", "correction", "timeSupplement"})
_VERDICTS = frozenset({"supported", "unsupported", "superseded", "uncertain"})


def build_live_memory_evidence_catalog(
    turns: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Build immutable, input-owned evidence fragments for organization output.

    The identifier is derived from the input position and exact text, never from
    a generated memory expression.  A single fragment may legitimately support
    more than one atom; page ownership is handled separately by atom IDs.
    """

    catalog: list[dict[str, Any]] = []
    allowed = {t.get("index"): t for t in usable_turns(turns, for_memory=True) if t.get("role") == "user"}
    for turn_ordinal, turn in enumerate(turns):
        if turn.get("role") != "user":
            continue
        turn_index = turn.get("index")
        text = allowed.get(turn_index, {}).get("text")
        if (
            isinstance(turn_index, bool)
            or not isinstance(turn_index, int)
            or not isinstance(text, str)
            or not text
        ):
            continue
        matches = list(re.finditer(r"[^。！？；;!?]+[。！？；;!?]?", text))
        if not matches:
            matches = [re.match(r"[\s\S]+", text)]
        for match in matches:
            if match is None:
                continue
            raw_start, raw_end = match.span()
            fragment = match.group(0)
            leading = len(fragment) - len(fragment.lstrip())
            trailing = len(fragment) - len(fragment.rstrip())
            start = raw_start + leading
            end = raw_end - trailing
            if end <= start:
                continue
            exact_text = text[start:end]
            text_hash = sha256(exact_text.encode("utf-8")).hexdigest()
            evidence_id = sha256(
                json.dumps(
                    [turn_ordinal, turn_index, start, end, text_hash],
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()
            catalog.append(
                {
                    "evidenceId": evidence_id,
                    "turnOrdinal": turn_ordinal,
                    "turnIndex": turn_index,
                    "start": start,
                    "end": end,
                    "textHash": text_hash,
                    "text": exact_text,
                }
            )
    return catalog


# Match the whole proposed statement. The same words inside an experience,
# quotation, denial or substantive correction are not an empty draft.
_REPAIR = r"我(?:刚才)?(?:说|问)错了"
_REPAIR_ONLY = re.compile(_REPAIR + r"[。.!！]?")
_REPAIR_LEAD = re.compile(r"(?:[^。！？!?]+[？?]\s*)*" + _REPAIR + r"(?:[，,。]\s*|(?=我问的是))")
_REASK = re.compile(r"我问的是[^，,；;。！？!?]*(?:谁(?!都)|什么|哪|几|怎么|多少|是否|吗)[^，,；;。！？!?]*[。！？!?]?")


def _repair_context(text: str) -> str | None:
    text = text.strip()
    if any(mark in text for mark in ('“', '”', '「', '」', '"', "'")):
        return None
    if _REPAIR_ONLY.fullmatch(text):
        return "control"
    lead = _REPAIR_LEAD.match(text)
    if not lead:
        return None
    rest = text[lead.end():].strip()
    if _REASK.fullmatch(rest):
        return "control"
    if rest.startswith("我问的是") and not _REASK.match(rest):
        return None
    return "mixed"


def _empty_repairs(
    turns: Sequence[Mapping[str, Any]],
    memories: Sequence[Mapping[str, Any]],
    reviews: Mapping[int, tuple[str, tuple[int, ...]]],
) -> tuple[set[int], set[int]]:
    """Return draft and control-turn exclusions after strict support validation."""
    sources = {t["index"]: t for t in turns if t.get("role") == "user"}
    dropped, controls = set(), set()
    for index, (verdict, supporting) in reviews.items():
        memory = memories[index]
        field = {"knowledge": "claim", "experience": "summary"}.get(memory.get("memoryKind"))
        value = memory.get(field) if field else None
        if (verdict != "supported" or not isinstance(value, str)
                or not _REPAIR_ONLY.fullmatch(value.strip()) or memory.get("object") is not None):
            continue
        if set(memory["sourceTurnIndices"]) != set(supporting):
            continue
        contexts = {i: _repair_context(str(sources[i].get("text") or "")) for i in supporting}
        if None in contexts.values():
            continue
        dropped.add(index)
        controls.update(i for i, context in contexts.items() if context == "control")
    return dropped, controls


def _invalid(reason: str):
    return contract_failure("supportValidate", reason, eligible=True)


def validate_live_memory_support(
    *,
    turns: Sequence[Mapping[str, Any]],
    memories: Sequence[Mapping[str, Any]],
    review: Mapping[str, Any],
    responsibility_atom_ids: Sequence[str] | None = None,
    source_index_by_projected_index: Mapping[int, int] | None = None,
) -> list[dict[str, Any]]:
    """Return the final supported drafts or reject an incomplete review."""

    validated, _ = validate_live_memory_support_with_coverage(
        turns=turns, memories=memories, review=review,
        responsibility_atom_ids=responsibility_atom_ids,
        source_index_by_projected_index=source_index_by_projected_index,
    )
    return validated


def validate_live_memory_support_with_coverage(
    *,
    turns: Sequence[Mapping[str, Any]],
    memories: Sequence[Mapping[str, Any]],
    review: Mapping[str, Any],
    responsibility_atom_ids: Sequence[str] | None = None,
    source_index_by_projected_index: Mapping[int, int] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Derive publication coverage separately from the original provider proof."""
    if review.get("schemaVersion") != LIVE_MEMORY_SUPPORT_SCHEMA_VERSION:
        raise _invalid("schemaInvalid")

    user_indices = {
        turn.get("index")
        for turn in turns
        if isinstance(turn, Mapping) and turn.get("role") == "user"
    }
    assistant_indices = {
        turn.get("index")
        for turn in turns
        if isinstance(turn, Mapping) and turn.get("role") == "assistant"
    }
    if not user_indices or any(isinstance(index, bool) or not isinstance(index, int) for index in user_indices):
        raise _invalid("evidenceInvalid")
    source_indices_by_projection = source_index_by_projected_index or {
        index: index for index in user_indices
    }
    if set(source_indices_by_projection) != user_indices or any(
        type(source_index) is not int or source_index < 0
        for source_index in source_indices_by_projection.values()
    ):
        raise _invalid("evidenceInvalid")

    raw_turn_reviews = review.get("turnAssessments")
    if not isinstance(raw_turn_reviews, list):
        raise _invalid("coverageIncomplete")
    speech_acts: dict[int, str] = {}
    ignored_assistant_indices: set[int] = set()
    for item in raw_turn_reviews:
        if not isinstance(item, Mapping):
            raise _invalid("schemaInvalid")
        index = item.get("turnIndex")
        speech_act = item.get("speechAct")
        if isinstance(index, bool) or not isinstance(index, int):
            raise _invalid("evidenceInvalid")
        if index in assistant_indices:
            if speech_act not in _SPEECH_ACTS or index in ignored_assistant_indices:
                raise _invalid("evidenceInvalid")
            ignored_assistant_indices.add(index)
            continue
        if index not in user_indices or index in speech_acts or speech_act not in _SPEECH_ACTS:
            raise _invalid("evidenceInvalid")
        speech_acts[index] = str(speech_act)
    if set(speech_acts) != user_indices:
        raise _invalid("coverageIncomplete")

    raw_memory_reviews = review.get("memoryAssessments")
    if not isinstance(raw_memory_reviews, list):
        raise _invalid("coverageIncomplete")
    memory_reviews: dict[int, tuple[str, tuple[int, ...]]] = {}
    for item in raw_memory_reviews:
        if not isinstance(item, Mapping):
            raise _invalid("schemaInvalid")
        memory_index = item.get("memoryIndex")
        verdict = item.get("verdict")
        supporting = item.get("supportingTurnIndices")
        if (
            isinstance(memory_index, bool)
            or not isinstance(memory_index, int)
            or memory_index < 0
            or memory_index >= len(memories)
            or memory_index in memory_reviews
            or verdict not in _VERDICTS
            or not isinstance(supporting, list)
            or any(
                isinstance(index, bool)
                or not isinstance(index, int)
                or index not in user_indices
                for index in supporting
            )
            or len(set(supporting)) != len(supporting)
        ):
            raise _invalid("evidenceInvalid")
        unique_supporting = tuple(supporting)
        source_indices = memories[memory_index].get("sourceTurnIndices")
        if (
            not isinstance(source_indices, list)
            or any(
                isinstance(index, bool) or not isinstance(index, int)
                for index in source_indices
            )
            or len(set(source_indices)) != len(source_indices)
        ):
            raise _invalid("evidenceInvalid")
        if any(source_indices_by_projection[index] not in source_indices for index in unique_supporting):
            raise _invalid("evidenceOutOfRange")
        if verdict == "supported":
            if not unique_supporting or any(
                speech_acts[index] not in _FACT_BEARING_ACTS for index in unique_supporting
            ):
                raise _invalid("evidenceInvalid")
        elif unique_supporting:
            raise _invalid("evidenceInvalid")
        if verdict == "uncertain":
            raise _invalid("semanticUncertain")
        memory_reviews[memory_index] = (str(verdict), unique_supporting)
    if set(memory_reviews) != set(range(len(memories))):
        raise _invalid("coverageIncomplete")

    omitted = review.get("omittedFactBearingTurnIndices")
    if (
        not isinstance(omitted, list)
        or any(
            isinstance(index, bool)
            or not isinstance(index, int)
            or index not in user_indices
            for index in omitted
        )
        or len(set(omitted)) != len(omitted)
    ):
        raise _invalid("evidenceInvalid")
    atom_scoped = responsibility_atom_ids is not None
    if atom_scoped:
        expected_atom_ids = tuple(dict.fromkeys(str(value) for value in responsibility_atom_ids or ()))
        if not expected_atom_ids:
            raise _invalid("coverageIncomplete")
        observed_atom_ids = tuple(
            dict.fromkeys(
                str(atom_id)
                for memory in memories
                for atom_id in memory.get("_atomIds", ())
                if str(atom_id)
            )
        )
        reviewed_atom_ids = review.get("responsibilityAtomIds")
        omitted_atom_ids = review.get("omittedOwnedAtomIds")
        if (
            set(observed_atom_ids) != set(expected_atom_ids)
            or not isinstance(reviewed_atom_ids, list)
            or any(not isinstance(value, str) or not value for value in reviewed_atom_ids)
            or set(reviewed_atom_ids) != set(expected_atom_ids)
            or not isinstance(omitted_atom_ids, list)
            or any(not isinstance(value, str) or value not in expected_atom_ids for value in omitted_atom_ids)
        ):
            raise _invalid("coverageIncomplete")
        if omitted_atom_ids:
            raise _invalid("factOmitted")
        supported_atom_ids = {
            str(atom_id)
            for memory_index, (verdict, _supporting) in memory_reviews.items()
            if verdict == "supported"
            for atom_id in memories[memory_index].get("_atomIds", ())
            if str(atom_id)
        }
        if set(expected_atom_ids) - supported_atom_ids:
            raise _invalid("factWithoutFinalDraft")
    elif omitted:
        raise _invalid("factOmitted")

    fact_bearing_indices = {
        index for index, speech_act in speech_acts.items() if speech_act in _FACT_BEARING_ACTS
    }
    supported_indices = {
        index
        for verdict, supporting in memory_reviews.values()
        if verdict == "supported"
        for index in supporting
    }
    superseded_indices = {
        index
        for memory_index, (verdict, _supporting) in memory_reviews.items()
        if verdict == "superseded"
        for index in user_indices
        if source_indices_by_projection[index] in memories[memory_index].get("sourceTurnIndices", [])
    }
    if not atom_scoped and fact_bearing_indices - supported_indices - superseded_indices:
        raise _invalid("factWithoutFinalDraft")

    # A resolved atom already has an owner and cannot be silently retired here.
    dropped, controls = (set(), set())
    if not atom_scoped and source_index_by_projected_index is None:
        dropped, controls = _empty_repairs(turns, memories, memory_reviews)
    if dropped:
        remaining = {
            turn_index for index, (verdict, supporting) in memory_reviews.items()
            if verdict == "supported" and index not in dropped for turn_index in supporting
        }
        controls -= remaining
        # A mixed turn still needs its own substantive draft or a valid
        # supersession. Do not let the filler satisfy the coverage requirement.
        if fact_bearing_indices - controls - remaining - superseded_indices:
            raise _invalid("factWithoutFinalDraft")
    supported = []
    originals = {t["index"]: t["text"] for t in turns if t["role"] == "user"}
    for index, memory in enumerate(memories):
        verdict, supporting = memory_reviews[index]
        if verdict != "supported" or index in dropped:
            continue
        if not any(declarative_part(originals[i]) for i in supporting):
            if atom_scoped:
                raise _invalid("factWithoutFinalDraft")
            controls.update(supporting)
            continue
        supported.append(dict(memory))
    assessments = [
        {**item, "speechAct": "conversationControl"} if item["turnIndex"] in controls else dict(item)
        for item in raw_turn_reviews
    ]
    return supported, assessments
