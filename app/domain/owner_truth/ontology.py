"""Owner Truth memory ontology and schema quarantine policy.

V2 extends the confirmed memory payload with reviewable facets. Facets are
descriptive evidence only: authorization code must continue to use the Vault,
principal and Grant contracts rather than relationship-shaped memory data.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
import re
from typing import Any, Mapping, Optional

from .contracts import MemoryKind, OwnerTruthContractError
from .fact_scope import preference_change, year_replacement


OWNER_TRUTH_SCHEMA_VERSION = "owner-truth-v1"
OWNER_TRUTH_SCHEMA_VERSION_V2 = "owner-truth-v2"
OWNER_TRUTH_SCHEMA_VERSION_V3 = "owner-truth-v3"
OWNER_TRUTH_SCHEMA_VERSION_V4 = "owner-truth-v4"
OWNER_TRUTH_SCHEMA_VERSION_V5 = "owner-truth-v5"
OWNER_TRUTH_CURRENT_SCHEMA_VERSION = OWNER_TRUTH_SCHEMA_VERSION_V5
OWNER_TRUTH_BASE_FACET_NAMES = (
    "people",
    "time",
    "places",
    "relationships",
    "emotions",
    "values",
    "personality",
)
OWNER_TRUTH_EXTENDED_FACET_NAMES = (
    "habits",
    "goals",
    "identity",
    "reflections",
)
OWNER_TRUTH_FACET_NAMES = (
    *OWNER_TRUTH_BASE_FACET_NAMES,
    *OWNER_TRUTH_EXTENDED_FACET_NAMES,
)
OWNER_TRUTH_SEMANTIC_FACETS = (
    "lifeEvent",
    "knowledge",
    "emotion",
    "relationship",
    "value",
    "personality",
    "habit",
    "goal",
    "identity",
    "reflection",
)
OWNER_TRUTH_MEMORY_DIMENSIONS = (
    "identity",
    "lifeEvents",
    "relationships",
    "knowledgeSkills",
    "preferences",
    "habits",
    "emotions",
    "values",
    "traits",
    "goals",
    "other",
)
OWNER_TRUTH_FACT_TYPES = (
    "attribute",
    "event",
    "relation",
    "knowledge",
    "preference",
    "habit",
    "affect",
    "value",
    "traitReport",
    "goal",
    "other",
)
OWNER_TRUTH_PROVENANCE_MODES = (
    "selfReport",
    "familyReport",
    "documented",
    "observed",
    "inferred",
    "unknown",
)
_FACT_TYPE_DEFAULTS = {
    MemoryKind.EXPERIENCE: ("event", "lifeEvents", "occurred"),
    MemoryKind.KNOWLEDGE: ("knowledge", "knowledgeSkills", "states"),
    MemoryKind.EMOTION: ("affect", "emotions", "felt"),
}
_FACT_TYPE_DIMENSION = {
    "attribute": "identity",
    "event": "lifeEvents",
    "relation": "relationships",
    "knowledge": "knowledgeSkills",
    "preference": "preferences",
    "habit": "habits",
    "affect": "emotions",
    "value": "values",
    "traitReport": "traits",
    "goal": "goals",
    "other": "other",
}
_FACT_TYPE_PREDICATE = {
    "attribute": "hasAttribute",
    "event": "occurred",
    "relation": "relatesTo",
    "knowledge": "states",
    "preference": "prefers",
    "habit": "practices",
    "affect": "felt",
    "value": "values",
    "traitReport": "reportedTrait",
    "goal": "intends",
    "other": "states",
}
_V5_ALLOWED_FACT_TYPES = {
    MemoryKind.EXPERIENCE: {
        "attribute",
        "event",
        "relation",
        "preference",
        "habit",
        "value",
        "traitReport",
        "goal",
        "other",
    },
    MemoryKind.KNOWLEDGE: {
        "attribute",
        "knowledge",
        "preference",
        "habit",
        "value",
        "traitReport",
        "goal",
        "other",
    },
    MemoryKind.EMOTION: {"affect", "other"},
}
OWNER_TRUTH_FACET_EVIDENCE_MODES = ("ownerStated", "inferred")
_OWNER_UNSPECIFIED_EMOTION = "未明确"
_MAX_FACET_VALUES_PER_KIND = 32
_MAX_FACET_VALUE_CHARACTERS = 256


@dataclass(frozen=True)
class MemoryOntologyDefinition:
    kind: MemoryKind
    required_fields: tuple[str, ...]


@dataclass(frozen=True)
class OntologyValidation:
    accepted: bool
    quarantined: bool
    code: str
    detail: Optional[str] = None


MEMORY_ONTOLOGY_V1: Mapping[MemoryKind, MemoryOntologyDefinition] = {
    MemoryKind.EXPERIENCE: MemoryOntologyDefinition(
        kind=MemoryKind.EXPERIENCE,
        required_fields=("summary",),
    ),
    MemoryKind.KNOWLEDGE: MemoryOntologyDefinition(
        kind=MemoryKind.KNOWLEDGE,
        required_fields=("claim",),
    ),
    MemoryKind.EMOTION: MemoryOntologyDefinition(
        kind=MemoryKind.EMOTION,
        required_fields=("label",),
    ),
}


def empty_memory_facets(*, confidence: float = 0.0) -> dict[str, Any]:
    """Return an explicit, value-free V2 facet set for a new Candidate.

    This is used only by new V2 writers. Historical V1 payloads are never
    backfilled with empty arrays, which keeps "not extracted" distinguishable
    from a newly reviewed V2 Candidate with no facet values.
    """

    return {
        **{name: [] for name in OWNER_TRUTH_FACET_NAMES},
        "confidence": confidence,
    }


def _confidence(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        normalized = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(normalized) or not 0.0 <= normalized <= 1.0:
        return None
    return normalized


def validate_memory_facets(
    value: Any,
    *,
    facet_names: tuple[str, ...] = OWNER_TRUTH_BASE_FACET_NAMES,
) -> OntologyValidation:
    if not isinstance(value, Mapping):
        return OntologyValidation(False, False, "invalidFacets", "facets")
    if _confidence(value.get("confidence")) is None:
        return OntologyValidation(False, False, "invalidFacetConfidence", "confidence")
    for facet_name in facet_names:
        entries = value.get(facet_name)
        if not isinstance(entries, list) or len(entries) > _MAX_FACET_VALUES_PER_KIND:
            return OntologyValidation(False, False, "invalidFacetList", facet_name)
        for index, entry in enumerate(entries):
            if not isinstance(entry, Mapping):
                return OntologyValidation(
                    False,
                    False,
                    "invalidFacetEntry",
                    f"{facet_name}[{index}]",
                )
            facet_value = entry.get("value")
            if (
                not isinstance(facet_value, str)
                or not facet_value.strip()
                or len(facet_value.strip()) > _MAX_FACET_VALUE_CHARACTERS
            ):
                return OntologyValidation(
                    False,
                    False,
                    "invalidFacetValue",
                    f"{facet_name}[{index}]",
                )
            if entry.get("evidenceMode") not in OWNER_TRUTH_FACET_EVIDENCE_MODES:
                return OntologyValidation(
                    False,
                    False,
                    "invalidFacetEvidenceMode",
                    f"{facet_name}[{index}]",
                )
            if _confidence(entry.get("confidence")) is None:
                return OntologyValidation(
                    False,
                    False,
                    "invalidFacetConfidence",
                    f"{facet_name}[{index}]",
                )
    return OntologyValidation(True, False, "accepted")


def flatten_memory_facets(value: Any) -> tuple[str, ...]:
    """Flatten known facet values for a private derived index.

    Only the allowlisted ``value`` field crosses this boundary. Provider
    metadata, confidence, relationship IDs and authority-looking extension
    fields remain payload data and cannot become identity or Grant inputs.
    """

    validation = validate_memory_facets(value)
    if not validation.accepted:
        return ()
    terms = {
        f"{facet_name}:{str(entry['value']).strip()}"
        for facet_name in OWNER_TRUTH_FACET_NAMES
        for entry in value.get(facet_name, [])
    }
    return tuple(sorted(terms))


def validate_memory_payload(
    *,
    kind: MemoryKind,
    payload: Mapping[str, Any],
    schema_version: str,
) -> OntologyValidation:
    """Validate known payloads and quarantine all unknown schema versions.

    Quarantine is deliberate: a future writer must not silently coerce a
    payload produced under an unknown ontology into an authoritative memory.
    """

    normalized_schema = str(schema_version or "").strip()
    if normalized_schema not in {
        OWNER_TRUTH_SCHEMA_VERSION,
        OWNER_TRUTH_SCHEMA_VERSION_V2,
        OWNER_TRUTH_SCHEMA_VERSION_V3,
        OWNER_TRUTH_SCHEMA_VERSION_V4,
        OWNER_TRUTH_SCHEMA_VERSION_V5,
    }:
        return OntologyValidation(
            accepted=False,
            quarantined=True,
            code="unknownSchemaVersion",
        )
    if normalized_schema == OWNER_TRUTH_SCHEMA_VERSION_V4:
        return _validate_v4_memory_payload(kind=kind, payload=payload)
    if normalized_schema == OWNER_TRUTH_SCHEMA_VERSION_V5:
        return _validate_v5_memory_payload(kind=kind, payload=payload)
    if normalized_schema == OWNER_TRUTH_SCHEMA_VERSION_V3:
        return _validate_v3_memory_payload(kind=kind, payload=payload)

    definition = MEMORY_ONTOLOGY_V1[kind]
    missing = [
        field
        for field in definition.required_fields
        if not str(payload.get(field) or "").strip()
    ]
    if missing:
        return OntologyValidation(
            accepted=False,
            quarantined=False,
            code="missingRequiredField",
            detail=",".join(missing),
        )
    if normalized_schema == OWNER_TRUTH_SCHEMA_VERSION_V2:
        return validate_memory_facets(payload.get("facets"))
    return OntologyValidation(accepted=True, quarantined=False, code="accepted")


def _nonblank_string(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _string_list(value: Any) -> bool:
    return isinstance(value, list) and all(_nonblank_string(item) for item in value)


def _validate_v3_memory_payload(
    *,
    kind: MemoryKind,
    payload: Mapping[str, Any],
) -> OntologyValidation:
    """Validate the Stage 1 typed memory contract used by new organizers."""

    if kind is MemoryKind.EXPERIENCE:
        if not _nonblank_string(payload.get("event")):
            return OntologyValidation(False, False, "missingRequiredField", "event")
        time_value = payload.get("time")
        if not isinstance(time_value, Mapping):
            return OntologyValidation(False, False, "missingRequiredField", "time")
        precision = str(time_value.get("precision") or "").strip()
        if precision not in {"exact", "day", "month", "year", "approximate", "unknown"}:
            return OntologyValidation(False, False, "invalidTimePrecision", "time.precision")
        for field in ("start", "end"):
            value = time_value.get(field)
            if value is not None and not _nonblank_string(value):
                return OntologyValidation(False, False, "invalidTimeValue", f"time.{field}")
        for field in ("participants", "actions"):
            if field in payload and not _string_list(payload.get(field)):
                return OntologyValidation(False, False, "invalidStringList", field)
    elif kind is MemoryKind.KNOWLEDGE:
        if not _nonblank_string(payload.get("statement")):
            return OntologyValidation(False, False, "missingRequiredField", "statement")
        if not _nonblank_string(payload.get("knowledgeType")):
            return OntologyValidation(False, False, "missingRequiredField", "knowledgeType")
        if not _string_list(payload.get("domains")):
            return OntologyValidation(False, False, "invalidStringList", "domains")
        if "exceptions" in payload and not _string_list(payload.get("exceptions")):
            return OntologyValidation(False, False, "invalidStringList", "exceptions")
    elif kind is MemoryKind.EMOTION:
        if not _nonblank_string(payload.get("emotion")):
            return OntologyValidation(False, False, "missingRequiredField", "emotion")
        if not _nonblank_string(payload.get("expression")):
            return OntologyValidation(False, False, "missingRequiredField", "expression")
        intensity = payload.get("intensity")
        if intensity is not None and _confidence(intensity) is None:
            return OntologyValidation(False, False, "invalidIntensity", "intensity")

    return validate_memory_facets(payload.get("facets"))


def _facet_entries(value: Any, facet_name: str) -> list[Mapping[str, Any]]:
    if not isinstance(value, Mapping):
        return []
    entries = value.get(facet_name)
    if not isinstance(entries, list):
        return []
    return [entry for entry in entries if isinstance(entry, Mapping)]


def _primary_text(*, kind: MemoryKind, payload: Mapping[str, Any]) -> str:
    keys = {
        MemoryKind.EXPERIENCE: ("event", "summary"),
        MemoryKind.KNOWLEDGE: ("statement", "claim"),
        MemoryKind.EMOTION: ("expression", "emotion", "label"),
    }[kind]
    for key in keys:
        value = payload.get(key)
        if _nonblank_string(value):
            return str(value).strip()
    return ""


def _semantic_facets(*, kind: MemoryKind, facets: Mapping[str, Any]) -> list[str]:
    values = {
        {
            MemoryKind.EXPERIENCE: "lifeEvent",
            MemoryKind.KNOWLEDGE: "knowledge",
            MemoryKind.EMOTION: "emotion",
        }[kind]
    }
    if _facet_entries(facets, "people") or _facet_entries(facets, "relationships"):
        values.add("relationship")
    mappings = {
        "emotions": "emotion",
        "values": "value",
        "personality": "personality",
        "habits": "habit",
        "goals": "goal",
        "identity": "identity",
        "reflections": "reflection",
    }
    for facet_name, semantic_name in mappings.items():
        if _facet_entries(facets, facet_name):
            values.add(semantic_name)
    return [name for name in OWNER_TRUTH_SEMANTIC_FACETS if name in values]


def _semantic_entities(facets: Mapping[str, Any]) -> list[dict[str, Any]]:
    entities: list[dict[str, Any]] = []
    for facet_name, entity_type in (("people", "person"), ("places", "place")):
        for entry in _facet_entries(facets, facet_name):
            entities.append(
                {
                    "entityType": entity_type,
                    "name": str(entry.get("value") or "").strip(),
                    "evidenceMode": str(entry.get("evidenceMode") or "ownerStated"),
                    "confidence": float(entry.get("confidence") or 0.0),
                }
            )
    return entities


def _emotion_evidence(
    *,
    kind: MemoryKind,
    payload: Mapping[str, Any],
    facets: Mapping[str, Any],
) -> list[dict[str, Any]]:
    values = [
        {
            "emotion": str(entry.get("value") or "").strip(),
            "evidenceMode": str(entry.get("evidenceMode") or "ownerStated"),
            "confidence": float(entry.get("confidence") or 0.0),
        }
        for entry in _facet_entries(facets, "emotions")
    ]
    if kind is MemoryKind.EMOTION and not values:
        emotion = str(payload.get("emotion") or payload.get("label") or "").strip()
        # New Owner corrections explicitly preserve an unknown label without
        # making it emotional evidence. Old payloads keep their original
        # derived envelope, so validation and no-op review hashes stay stable.
        unspecified = (
            emotion == _OWNER_UNSPECIFIED_EMOTION
            and payload.get("emotionEvidenceUnspecified") is True
        )
        if emotion and not unspecified:
            values.append(
                {
                    "emotion": emotion,
                    "evidenceMode": "ownerStated",
                    "confidence": float(facets.get("confidence") or 0.0),
                }
            )
    return values


def enrich_memory_payload_v4(
    *,
    kind: MemoryKind,
    payload: Mapping[str, Any],
) -> dict[str, Any]:
    """Return the V4 multi-facet form without inventing new user facts.

    The three historical ``MemoryKind`` values remain routing keys for old
    clients and database constraints. ``semantic.facets`` is the non-exclusive
    classification used by person, graph and biography projections.
    """

    result = dict(payload)
    if kind is MemoryKind.EXPERIENCE:
        event = str(result.get("event") or result.get("summary") or "").strip()
        result["event"] = event
        time_value = result.get("time")
        if not isinstance(time_value, Mapping):
            time_value = {"start": None, "end": None, "precision": "unknown"}
        result["time"] = dict(time_value)
    elif kind is MemoryKind.KNOWLEDGE:
        result["statement"] = str(
            result.get("statement") or result.get("claim") or ""
        ).strip()
        result["knowledgeType"] = str(
            result.get("knowledgeType") or "personal_experience"
        ).strip()
        domains = result.get("domains")
        result["domains"] = list(domains) if isinstance(domains, (list, tuple)) else []
    else:
        emotion = str(result.get("emotion") or result.get("label") or "").strip()
        expression = str(
            result.get("expression") or result.get("label") or emotion
        ).strip()
        result["emotion"] = emotion
        result["expression"] = expression

    raw_facets = result.get("facets")
    facets = dict(raw_facets) if isinstance(raw_facets, Mapping) else {}
    for facet_name in OWNER_TRUTH_FACET_NAMES:
        entries = facets.get(facet_name)
        facets[facet_name] = list(entries) if isinstance(entries, (list, tuple)) else []
    confidence = _confidence(facets.get("confidence"))
    facets["confidence"] = confidence if confidence is not None else 0.0
    result["facets"] = facets

    narrative = _primary_text(kind=kind, payload=result)
    title = narrative.rstrip("。！？!?；;")[:72]
    time_value = result.get("time") if kind is MemoryKind.EXPERIENCE else None
    result["semantic"] = {
        "primaryKind": {
            MemoryKind.EXPERIENCE: "lifeEvent",
            MemoryKind.KNOWLEDGE: "knowledge",
            MemoryKind.EMOTION: "emotion",
        }[kind],
        "facets": _semantic_facets(kind=kind, facets=facets),
        "title": title,
        "narrative": narrative,
        "eventTime": dict(time_value) if isinstance(time_value, Mapping) else None,
        "entities": _semantic_entities(facets),
        "emotionEvidence": _emotion_evidence(
            kind=kind,
            payload=result,
            facets=facets,
        ),
    }
    return result


def _optional_text(value: Any, *, maximum: int = 256) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip()
    return normalized[:maximum] or None


def _v5_time(value: Any) -> dict[str, Any]:
    raw = value if isinstance(value, Mapping) else {}
    precision = str(raw.get("precision") or "unknown").strip()
    if precision not in {"exact", "day", "month", "year", "approximate", "unknown"}:
        precision = "unknown"
    return {
        "start": _optional_text(raw.get("start"), maximum=64),
        "end": _optional_text(raw.get("end"), maximum=64),
        "precision": precision,
        "expression": _optional_text(raw.get("expression"), maximum=256),
    }


def _v5_object(value: Any) -> dict[str, Any] | None:
    if isinstance(value, str):
        label = _optional_text(value)
        return {"entityId": None, "label": label, "category": None} if label else None
    if not isinstance(value, Mapping):
        return None
    entity_id = _optional_text(value.get("entityId"), maximum=160)
    label = _optional_text(value.get("label"))
    category = _optional_text(value.get("category"), maximum=80)
    if entity_id is None and label is None and category is None:
        return None
    return {"entityId": entity_id, "label": label, "category": category}


def _v5_dimensions(
    *,
    kind: MemoryKind,
    fact_type: str,
    payload: Mapping[str, Any],
) -> list[str]:
    requested = payload.get("dimensions")
    dimensions = [
        str(item).strip()
        for item in requested
        if isinstance(item, str) and str(item).strip() in OWNER_TRUTH_MEMORY_DIMENSIONS
    ] if isinstance(requested, (list, tuple)) else []
    semantic = payload.get("semantic")
    facets = semantic.get("facets") if isinstance(semantic, Mapping) else []
    facet_mapping = {
        "identity": "identity",
        "lifeEvent": "lifeEvents",
        "relationship": "relationships",
        "knowledge": "knowledgeSkills",
        "emotion": "emotions",
        "value": "values",
        "personality": "traits",
        "habit": "habits",
        "goal": "goals",
    }
    if isinstance(facets, (list, tuple)):
        dimensions.extend(
            facet_mapping[str(value)]
            for value in facets
            if str(value) in facet_mapping
        )
    dimensions.append(_FACT_TYPE_DIMENSION.get(fact_type, _FACT_TYPE_DEFAULTS[kind][1]))
    return [
        dimension
        for dimension in OWNER_TRUTH_MEMORY_DIMENSIONS
        if dimension in set(dimensions)
    ]


def _v5_provenance(value: Any) -> dict[str, Any]:
    raw = value if isinstance(value, Mapping) else {}
    mode = str(raw.get("mode") or "unknown").strip()
    if mode not in OWNER_TRUTH_PROVENANCE_MODES:
        mode = "unknown"
    raw_refs = raw.get("evidenceRefs")
    refs: list[dict[str, Any]] = []
    if isinstance(raw_refs, (list, tuple)):
        for reference in raw_refs:
            if not isinstance(reference, Mapping):
                continue
            normalized = {
                "sourceId": _optional_text(reference.get("sourceId"), maximum=160),
                "sourceVersion": reference.get("sourceVersion"),
                "turnId": _optional_text(reference.get("turnId"), maximum=160),
                "relation": _optional_text(reference.get("relation"), maximum=32) or "supports",
            }
            if normalized["sourceId"]:
                refs.append(normalized)
    return {
        "mode": mode,
        "speakerPersonId": _optional_text(raw.get("speakerPersonId"), maximum=160),
        "contributorAccountId": _optional_text(raw.get("contributorAccountId"), maximum=160),
        "evidenceRefs": refs,
    }


def _v5_affect(
    *,
    kind: MemoryKind,
    payload: Mapping[str, Any],
    statement: str,
) -> dict[str, Any] | None:
    """Keep affect attribution explicit instead of treating an emotion as a trait.

    The normalizer deliberately leaves unknown participants and triggers as
    ``None``.  It never derives them from names or narrative phrasing.
    """

    if kind is not MemoryKind.EMOTION:
        return None
    raw = payload.get("affect")
    raw = raw if isinstance(raw, Mapping) else {}
    return {
        "experiencer": _v5_object(raw.get("experiencer")),
        "target": _v5_object(raw.get("target") or payload.get("targetPersonaId")),
        "trigger": _optional_text(raw.get("trigger") or payload.get("trigger")),
        "emotionExpression": _optional_text(
            raw.get("emotionExpression") or payload.get("expression") or statement
        ),
        "reporter": _v5_object(raw.get("reporter")),
    }


_PREFERENCE_NEGATION = re.compile(r"(?:不喜欢|不爱|讨厌|厌恶)")
_PREFERENCE_AFFIRMATION = re.compile(r"(?:最喜欢|最爱|喜欢|热爱|爱好|爱吃)")
_PREFERENCE_SUPERLATIVE = re.compile(r"(?:最喜欢|最爱|最钟爱)")


def _owner_preference_clause(statement: str) -> str:
    change = preference_change(statement)
    if change:
        return change[1]
    clauses = [s.strip() for s in re.split("[，,。；;！？]", statement)
               if _PREFERENCE_NEGATION.search(s) or _PREFERENCE_AFFIRMATION.search(s)]
    if len(clauses) < 2:
        return statement
    own = [s for s in clauses if re.match(r"我[不最]?喜欢", s)]
    if len(own) == 1 and all(s in own or re.match(r"(?:父亲|母亲|爸爸|妈妈|他|她)[不最]?喜欢", s)
                             for s in clauses):
        return own[0]
    return ""


def _statement_preference_qualifiers(
    *,
    fact_type: str,
    statement: str,
    supplied_polarity: str,
    supplied_strength: str | None,
    supplied_superlative: bool,
) -> tuple[str, str | None, bool]:
    """Regenerate obvious preference semantics after an Owner edits text.

    Candidate extractors may provide a typed envelope, but a review edit is a
    new fact assertion.  Persisting ``不喜欢`` together with a stale positive
    polarity makes the single formal authority internally contradictory.  The
    small lexical rule below is intentionally limited to unambiguous Chinese
    preference wording; all other fact types retain their reviewed structure.
    """

    if fact_type != "preference":
        return supplied_polarity, supplied_strength, supplied_superlative
    # Compound assertions are scoped on owner edit. Re-reading a previously
    # confirmed V5 envelope must not reinterpret it or invalidate its hash.
    if _owner_preference_clause(statement) != statement:
        return supplied_polarity, supplied_strength, supplied_superlative
    if _PREFERENCE_NEGATION.search(statement):
        return "negative", supplied_strength, False
    if _PREFERENCE_AFFIRMATION.search(statement):
        if _PREFERENCE_SUPERLATIVE.search(statement):
            return "positive", supplied_strength or "最喜欢", True
        return "positive", supplied_strength, supplied_superlative
    return supplied_polarity, supplied_strength, supplied_superlative


def enrich_memory_payload_v5(
    *,
    kind: MemoryKind,
    payload: Mapping[str, Any],
    provenance: Mapping[str, Any] | None = None,
    memory_subject_id: str | None = None,
    claim_subject_id: str | None = None,
) -> dict[str, Any]:
    """Build the B-memory typed envelope without promoting or embellishing facts.

    V5 deliberately retains the V4 typed fields and semantic envelope so older
    readers remain useful during the additive migration. The extra fields are
    only structural descriptions of the same reviewed statement; they do not
    create a second authoritative fact store.
    """

    result = enrich_memory_payload_v4(kind=kind, payload=payload)
    default_fact_type, _default_dimension, default_predicate = _FACT_TYPE_DEFAULTS[kind]
    requested_fact_type = str(result.get("factType") or default_fact_type).strip()
    # Preserve an unsupported extractor type so validation can reject it.  A
    # silent fallback to ``other`` would make malformed model output look like
    # a reviewed user fact and erase the operator's reason to investigate it.
    fact_type = requested_fact_type
    primary = _primary_text(kind=kind, payload=result)
    raw_qualifiers = result.get("qualifiers")
    qualifiers = raw_qualifiers if isinstance(raw_qualifiers, Mapping) else {}
    raw_time = qualifiers.get("validTime") if isinstance(qualifiers, Mapping) else None
    if raw_time is None:
        raw_time = result.get("time")
    raw_place = qualifiers.get("place") if isinstance(qualifiers, Mapping) else None
    if raw_place is None:
        raw_place = result.get("location")
    polarity = str(qualifiers.get("polarity") or "unknown").strip()
    if polarity not in {"positive", "negative", "neutral", "unknown"}:
        polarity = "unknown"
    supplied_strength = _optional_text(
        qualifiers.get("strengthExpression"), maximum=256
    )
    supplied_superlative = (
        qualifiers.get("superlativeAsserted")
        if isinstance(qualifiers.get("superlativeAsserted"), bool)
        else False
    )
    polarity, strength_expression, superlative_asserted = _statement_preference_qualifiers(
        fact_type=fact_type,
        statement=primary,
        supplied_polarity=polarity,
        supplied_strength=supplied_strength,
        supplied_superlative=supplied_superlative,
    )
    current_applicability = str(
        qualifiers.get("currentApplicability") or "unknown"
    ).strip()
    if current_applicability not in {"current", "historical", "unknown"}:
        current_applicability = "unknown"
    source_provenance = provenance if provenance is not None else result.get("provenance")
    result.update(
        {
            "factType": fact_type,
            "dimensions": _v5_dimensions(
                kind=kind,
                fact_type=fact_type,
                payload=result,
            ),
            "statement": primary,
            "predicate": _optional_text(result.get("predicate"), maximum=80)
            or _FACT_TYPE_PREDICATE.get(fact_type, default_predicate),
            "object": _v5_object(result.get("object")),
            "qualifiers": {
                "polarity": polarity,
                "strengthExpression": strength_expression,
                "superlativeAsserted": superlative_asserted,
                "currentApplicability": current_applicability,
                "validTime": _v5_time(raw_time),
                "place": _v5_object(raw_place),
                "scenario": _optional_text(qualifiers.get("scenario"), maximum=256),
            },
            "affect": _v5_affect(kind=kind, payload=result, statement=primary),
            "provenance": _v5_provenance(source_provenance),
            "memorySubjectId": _optional_text(
                memory_subject_id if memory_subject_id is not None else result.get("memorySubjectId"),
                maximum=160,
            ),
            "claimSubjectId": _optional_text(
                claim_subject_id if claim_subject_id is not None else result.get("claimSubjectId"),
                maximum=160,
            ),
        }
    )
    return result


def canonicalize_memory_payload(
    *,
    kind: MemoryKind,
    payload: Mapping[str, Any],
    schema_version: str,
) -> dict[str, Any]:
    """Canonicalize a payload before it crosses an authority write boundary.

    V4 keeps a derived ``semantic`` envelope beside the reviewed fields. V5
    keeps that envelope and adds a typed fact/provenance view. An
    Owner correction can change the primary text or facets, so the envelope
    must be rebuilt before the corrected value is hashed and persisted.
    Earlier schemas remain compatible and are returned as normalized maps.
    """

    normalized = dict(payload)
    if str(schema_version or "").strip() == OWNER_TRUTH_SCHEMA_VERSION_V5:
        return enrich_memory_payload_v5(kind=kind, payload=normalized)
    if str(schema_version or "").strip() == OWNER_TRUTH_SCHEMA_VERSION_V4:
        return enrich_memory_payload_v4(kind=kind, payload=normalized)
    return normalized


_OWNER_CORRECTION_YEAR = re.compile(r"(?<!\d)(?P<year>[12]\d{3})\s*年")
_OWNER_CORRECTION_EMOTIONS = (
    "开心",
    "高兴",
    "快乐",
    "难过",
    "伤心",
    "悲伤",
    "愤怒",
    "焦虑",
    "紧张",
    "害怕",
    "想念",
    "怀念",
    "欣慰",
    "遗憾",
    "失落",
)


def _owner_correction_time(statement: str) -> dict[str, Any]:
    """Extract only an explicit year from an Owner replacement assertion."""

    replacement = year_replacement(statement)
    if replacement:
        statement = replacement["affirmed"]
    matches = _OWNER_CORRECTION_YEAR.findall(statement)
    if len(matches) != 1 or re.search(r"不是|并非|没(?:有)?|未曾|记错|如果|假如", statement):
        return {"start": None, "end": None, "precision": "unknown", "expression": None}
    year = matches[0]
    return {
        "start": year,
        "end": year,
        "precision": "year",
        "expression": f"{year}年",
    }


def _owner_correction_fact_type(*, kind: MemoryKind, statement: str) -> str:
    if kind is MemoryKind.EMOTION:
        return "affect"
    if _PREFERENCE_NEGATION.search(statement) or _PREFERENCE_AFFIRMATION.search(statement):
        return "preference"
    return _FACT_TYPE_DEFAULTS[kind][0]


# Only parse direct, bounded self-reported affect clauses. The full expression
# always remains authoritative when a construction falls outside this grammar.
_OWNER_AFFECT_WORD = "(?:" + "|".join(map(re.escape, _OWNER_CORRECTION_EMOTIONS)) + ")"
_OWNER_AFFECT_SENTENCES = re.compile(r"(?<=[。！？!?；;\n])")
_OWNER_AFFECT_QUOTES = re.compile(r'“[^”]*(?:”|$)|「[^」]*(?:」|$)|『[^』]*(?:』|$)|"[^"]*(?:"|$)')
_OWNER_AFFECT_LINK = re.compile(
    rf"({_OWNER_AFFECT_WORD})(?=但是|而是|而且|不过|反而|却|但|又|也|并且|同时|只是)"
)
_OWNER_AFFECT_HYPOTHESIS = re.compile(r"如果|假如|假设|要是|万一|倘若")
_OWNER_AFFECT_CORRECTION = re.compile(
    r"^(?:刚才说错了|我说错了|说错了|更正一下|改口|不对|准确地说|准确来说|准确说)(?=$|我)"
)
_OWNER_AFFECT_CONTRAST = re.compile(r"^(?:但(?:是)?|而是|不过|反而|却|只是|其实)")
_OWNER_AFFECT_CONTEXT = re.compile(
    r"(?:时|之后|以后|之前|以前|那刻|一刻|后|前|昨天|今天|前天|那天|昨晚|今晚|"
    r"早上|下午|夜里|晚上|此刻|当时|那时|后来|刚才|现在)$"
)
_OWNER_AFFECT_REPORTED = re.compile(r"说|认为|觉得|以为|猜|问|告诉|听说|怀疑|希望|担心")
_OWNER_AFFECT_PERCEPTION = re.compile(r"^(?:听到|听见|听说|看到|看见|得知)")
_OWNER_AFFECT_REPORT_INTRO = re.compile(r"(?:说|表示|告诉|问|答|认为|觉得|以为)(?:过)?$")
_OWNER_AFFECT_NEGATIONS = frozenset((
    "并没有", "并不是", "并不", "并没", "谈不上", "说不上", "并非", "不是", "没有", "没", "不",
))
_OWNER_AFFECT_UNCERTAIN = frozenset((
    "可能", "大概", "似乎", "好像", "未必", "不确定", "不知道", "差点", "会不会", "会",
))
_OWNER_AFFECT_NON_AFFIRMING = _OWNER_AFFECT_NEGATIONS | _OWNER_AFFECT_UNCERTAIN
_OWNER_AFFECT_MODIFIERS = tuple(sorted((
    *_OWNER_AFFECT_NON_AFFIRMING,
    "既", "又", "也", "不但", "不仅", "不只", "但是", "但", "而是", "而且", "不过", "反而", "倒", "却", "并且", "同时", "只是",
    "其实", "确实", "的确", "当时", "那时", "那会儿", "现在", "后来", "此刻", "今天", "那天",
    "刚才", "一直", "仍然", "还是", "真的", "就是", "是", "觉得", "感觉", "感到", "自己", "心里",
    "替他", "替她", "替你", "替他们", "替她们", "为他", "为她", "为你", "为他们", "为她们", "为自己",
    "有一点", "有点", "有些", "一点", "稍微", "多少有些", "略微", "很", "非常", "十分",
    "特别", "相当", "挺", "比较", "太", "极其", "昨天", "昨晚", "早上", "下午", "晚上",
), key=len, reverse=True))
_OWNER_AFFECT_EVENT_CONTEXT = re.compile(
    r"^(?:收到|接到|参加|回到|离开|完成|到达|搬到|搬离|告别|听完|看完|做完|走到)"
    r"[^，,。！？!?]{0,96}?(?:的时候|之后|以后|之前|以前|时|后|前)(?P<affect>.+)$"
)
_OWNER_AFFECT_UNKNOWN = re.compile(
    r"^(?:还是|当时|现在|真的)?(?:说不上来|(?:说不上|不知道|不确定).*(?:感受|感觉|情绪))$"
)
_OWNER_AFFECT_PRONOUN_OTHER = r"(?:他们|她们|他|她|别人|其他人|他人|旁人|对方|人家)"
_OWNER_AFFECT_RELATION = (
    r"(?:爸妈|父母|爹妈|爸爸|父亲|老爸|妈妈|母亲|老妈|家长|"
    r"爷爷|奶奶|外公|外婆|姥爷|姥姥|祖父|祖母|"
    r"哥哥|姐姐|弟弟|妹妹|兄弟|姐妹|"
    r"老公|老婆|丈夫|妻子|爱人|伴侣|对象|先生|太太|"
    r"儿子|女儿|孩子|娃|"
    r"叔叔|阿姨|伯伯|伯母|姑姑|姑父|舅舅|舅妈|姨妈|姨父|"
    r"表哥|表姐|表弟|表妹|堂哥|堂姐|堂弟|堂妹|"
    r"岳父|岳母|公公|婆婆|女婿|儿媳|"
    r"亲戚|亲人|家人|家属|"
    r"同事们|同事|领导|上司|主管|经理|老板|组长|总监|伙伴|搭档|队友|下属|前辈|实习生|客户|"
    r"同学|朋友|室友|邻居|老乡|师兄|师姐|师弟|师妹|"
    r"爸|妈|哥|姐|弟|妹)"
)
_OWNER_AFFECT_OTHER = (
    rf"(?:{_OWNER_AFFECT_PRONOUN_OTHER}"
    rf"|(?:我(?:的)?|咱(?:们)?(?:的)?|他(?:的)?|她(?:的)?|那(?:位|个))?{_OWNER_AFFECT_RELATION})"
)
_OWNER_AFFECT_REASSIGNED = re.compile(
    rf"^(?P<copula>那是|是)?{_OWNER_AFFECT_OTHER}(?P<body>.+)$"
)
_OWNER_AFFECT_INVERTED_TAIL = re.compile(
    rf"^(?:人)?(?:其实|确实|的确|才|就|倒)?"
    rf"(?:是{_OWNER_AFFECT_OTHER}(?:自己)?(?:(?:而)?(?:并不是|并非|不是)(?:我|我自己))?"
    rf"|(?:并不是|并非|不是)(?:我|我自己))$"
)
_OWNER_AFFECT_SELF_DENIAL_TAIL = re.compile(
    rf"^(?:人)?(?:其实|确实|的确|才|就|倒)?"
    rf"(?:是{_OWNER_AFFECT_OTHER}(?:自己)?(?:而)?(?:并不是|并非|不是)(?:我|我自己)"
    rf"|(?:并不是|并非|不是)(?:我|我自己))$"
)
_OWNER_AFFECT_TEMPORAL = frozenset((
    "当时", "那时", "那会儿", "现在", "后来", "此刻", "今天", "那天",
    "刚才", "昨天", "昨晚", "早上", "下午", "晚上",
))
_OWNER_AFFECT_REASSIGN_PREFIXES = (
    "准确地说", "准确来说", "准确说", "其实", "确实", "的确",
    "而且", "并且", "还有", "另外", "而是", "只是", "不过", "反而", "倒",
)
_OWNER_AFFECT_REASSIGN_EXTRAS = ("正在", "在", "替我", "为我", "真正", "原来", "最")
_OWNER_AFFECT_NEGATION_LIST = tuple(sorted(_OWNER_AFFECT_NEGATIONS, key=len, reverse=True))
_OWNER_AFFECT_DISCOURSE = re.compile(r"^(?:其实|确实|的确|准确地说)")
_OWNER_AFFECT_SUFFIXES = ("", "的感觉", "的", "啊", "呀", "啦")
_OWNER_AFFECT_CONJUNCTIONS = ("既", "又", "也", "并且", "同时", "而且")
_OWNER_AFFECT_PAIRED_UNSAFE = re.compile(
    rf"{_OWNER_AFFECT_OTHER}|说|认为|以为|猜|问|告诉|听说|怀疑|希望|担心|听|看|见|得知|让|令|使|你|您"
)


def _owner_affect_clause_info(
    body: str,
    extra_modifiers: tuple[str, ...] = (),
) -> tuple[str | None, bool, int, bool]:
    """Consume known modifiers once, without repeated-regex backtracking."""
    offset = 0
    negation_count = 0
    has_uncertainty = False
    saw_ji = False
    while offset < len(body):
        if body[offset].isspace():
            offset += 1
            continue
        token = next(
            (item for item in _OWNER_AFFECT_MODIFIERS if body.startswith(item, offset)),
            None,
        )
        if token is None and extra_modifiers:
            token = next(
                (item for item in extra_modifiers if body.startswith(item, offset)),
                None,
            )
            if token is not None:
                offset += len(token)
                continue
        if token is None:
            break
        if saw_ji and token in _OWNER_AFFECT_CONJUNCTIONS:
            return None, negation_count > 0 or has_uncertainty, negation_count, has_uncertainty
        if token == "既":
            saw_ji = True
        if token in _OWNER_AFFECT_NEGATIONS:
            negation_count += 1
        elif token in _OWNER_AFFECT_UNCERTAIN:
            has_uncertainty = True
        offset += len(token)
    uncertain = negation_count > 0 or has_uncertainty
    expression = body[offset:]
    for emotion in _OWNER_CORRECTION_EMOTIONS:
        if expression.startswith(emotion) and expression[len(emotion):] in _OWNER_AFFECT_SUFFIXES:
            return emotion, uncertain, negation_count, has_uncertainty
    return None, uncertain, negation_count, has_uncertainty


def _owner_affect_clause(body: str) -> tuple[str | None, bool]:
    emotion, uncertain, _, _ = _owner_affect_clause_info(body)
    return emotion, uncertain


def _owner_affect_paired_info(
    body: str,
) -> tuple[str | None, bool, int, bool]:
    """Recover an explicit affirmative emotion after OOV text in bounded `既...又...`."""
    offset = 0
    while offset < len(body):
        if body[offset].isspace():
            offset += 1
            continue
        if body.startswith("既", offset):
            break
        token = next(
            (item for item in _OWNER_AFFECT_MODIFIERS if body.startswith(item, offset)),
            None,
        )
        if token is None or token in _OWNER_AFFECT_NON_AFFIRMING:
            return None, False, 0, False
        offset += len(token)
    if not body.startswith("既", offset):
        return None, False, 0, False
    parts = [part.strip() for part in body[offset + 1:].split("又")]
    if len(parts) < 2 or any(not part for part in parts):
        return None, False, 0, False
    for part in parts[:-1]:
        pos = 0
        while pos < len(part):
            if part[pos].isspace():
                pos += 1
                continue
            conj = next(
                (item for item in _OWNER_AFFECT_CONJUNCTIONS if part.startswith(item, pos)),
                None,
            )
            if conj is None:
                break
            pos += len(conj)
        if (
            pos >= len(part)
            or any(token in part for token in _OWNER_AFFECT_NON_AFFIRMING)
            or _OWNER_AFFECT_PAIRED_UNSAFE.search(part) is not None
        ):
            return None, False, 0, False
    return _owner_affect_clause_info(parts[-1])


def _strip_reassign_prefixes(text: str) -> str:
    offset = 0
    while offset < len(text):
        prefix = next(
            (item for item in _OWNER_AFFECT_REASSIGN_PREFIXES if text.startswith(item, offset)),
            None,
        )
        if prefix is None:
            break
        offset += len(prefix)
    return text[offset:]


def _owner_reassigned_emotion(clause: str) -> str | None:
    """Parse bounded third-party affect reassignment (ordinary or inverted)."""
    text = _strip_reassign_prefixes(clause)
    if not text:
        return None
    reassigned = _OWNER_AFFECT_REASSIGNED.match(text)
    if reassigned:
        copula = reassigned.group("copula")
        body = reassigned.group("body")
        if copula or not body.startswith("也"):
            if copula and body.startswith("的") and body != "的感觉":
                body = body[1:]
            emotion, uncertain, _, _ = _owner_affect_clause_info(body, _OWNER_AFFECT_REASSIGN_EXTRAS)
            if emotion is not None and not uncertain:
                return emotion
    head, sep, tail = text.partition("的")
    if sep and _OWNER_AFFECT_INVERTED_TAIL.match(tail):
        emotion, uncertain, _, _ = _owner_affect_clause_info(head, _OWNER_AFFECT_REASSIGN_EXTRAS)
        if emotion is not None and not uncertain:
            return emotion
    return None


def _owner_affect_temporal_context(
    body: str,
    extra_modifiers: tuple[str, ...] = (),
) -> str:
    """Extract concatenated temporal anchor tokens from a clause prefix."""
    offset = 0
    temporal_parts: list[str] = []
    while offset < len(body):
        if body[offset].isspace():
            offset += 1
            continue
        token = next(
            (item for item in _OWNER_AFFECT_MODIFIERS if body.startswith(item, offset)),
            None,
        )
        if token is None and extra_modifiers:
            token = next(
                (item for item in extra_modifiers if body.startswith(item, offset)),
                None,
            )
            if token is not None:
                offset += len(token)
                continue
        if token is None:
            break
        if token in _OWNER_AFFECT_TEMPORAL:
            temporal_parts.append(token)
        offset += len(token)
    return "".join(temporal_parts)


def _owner_direct_self_denial(clause: str) -> tuple[str, str] | None:
    """Parse an explicit inverted self-denial without a correction prefix."""
    text = _strip_reassign_prefixes(clause)
    if not text:
        return None
    head, sep, tail = text.partition("的")
    if not sep or not _OWNER_AFFECT_SELF_DENIAL_TAIL.match(tail):
        return None
    emotion, uncertain, _, _ = _owner_affect_clause_info(head, _OWNER_AFFECT_REASSIGN_EXTRAS)
    if emotion is None or uncertain:
        return None
    return emotion, _owner_affect_temporal_context(head, _OWNER_AFFECT_REASSIGN_EXTRAS)


def _owner_correction_emotion_labels(statement: str) -> list[str]:
    """Extract only unambiguous affirmative owner affect in assertion order.

    Negation and uncertainty affect a clause and its unqualified continuation.
    A new explicit first-person subject or contrasting assertion starts a new
    scope. Reported speech, questions and hypotheses do not license an emotion
    assertion. The edit expression remains available in full.
    """
    groups: list[list[str]] = []
    recent: list[str] = []
    recent_contexts: dict[str, set[str]] = {}
    unquoted = _OWNER_AFFECT_QUOTES.sub("；", statement)
    for sentence in _OWNER_AFFECT_SENTENCES.split(unquoted):
        previous = recent
        previous_contexts = recent_contexts
        recent = []
        recent_contexts = {}
        groups.append(recent)
        if _OWNER_AFFECT_HYPOTHESIS.search(sentence) or sentence.rstrip().endswith(("?", "？")):
            continue
        owner_scope = False
        uncertain_scope = False
        correction_target: list[str] | None = None
        partial_correction = False
        reported_speech = False
        perception_context = False
        active_context = ""
        scope_context = ""
        sentence = _OWNER_AFFECT_LINK.sub(r"\1，", sentence.strip("。！？!?；;\n "))
        for index, clause in enumerate(re.split(r"[，,、：:]", sentence)):
            clause = clause.strip()
            if not clause:
                continue
            if reported_speech:
                owner_scope = False
                perception_context = False
                continue
            correction = _OWNER_AFFECT_CORRECTION.match(clause)
            if correction or clause == "不":
                if correction_target is None:
                    correction_target = previous if index == 0 else recent
                    partial_correction = False
                uncertain_scope = False
                clause = clause[correction.end():] if correction else ""
                if not clause:
                    continue
            if _OWNER_AFFECT_REPORT_INTRO.search(clause):
                reported_speech = True
                owner_scope = False
                perception_context = False
                continue
            if correction_target is not None:
                reassigned_emotion = _owner_reassigned_emotion(clause)
                if reassigned_emotion is not None:
                    if reassigned_emotion in correction_target:
                        correction_target.remove(reassigned_emotion)
                        partial_correction = True
                    continue
            elif index == 0:
                direct_denial = _owner_direct_self_denial(clause)
                if direct_denial is not None:
                    denied_emotion, denied_context = direct_denial
                    if (
                        denied_emotion in previous
                        and previous_contexts.get(denied_emotion) == {denied_context}
                    ):
                        previous.remove(denied_emotion)
                        previous_contexts.pop(denied_emotion, None)
                    continue
            perceived_by_owner = perception_context
            perception_context = False
            explicit_owner = "我" in clause
            if explicit_owner:
                uncertain_scope = False
                context, _, body = clause.partition("我")
                context = _OWNER_AFFECT_CONTRAST.sub("", context.strip(), count=1)
                context = _OWNER_AFFECT_DISCOURSE.sub("", context, count=1)
                neg_ctx = context.removeprefix("也") if correction_target is not None else ""
                negated_owner_context = correction_target is not None and neg_ctx in _OWNER_AFFECT_NEGATIONS
                owner_scope = not context or negated_owner_context or (
                    _OWNER_AFFECT_CONTEXT.search(context) is not None
                    and _OWNER_AFFECT_REPORTED.search(context) is None
                )
                if negated_owner_context:
                    body = neg_ctx + body
                perception_context = owner_scope and _OWNER_AFFECT_PERCEPTION.match(body) is not None
                if owner_scope and context and not negated_owner_context and context != active_context:
                    if recent:
                        recent = []
                        recent_contexts = {}
                        groups.append(recent)
                    active_context = context
                if owner_scope:
                    scope_context = (
                        ""
                        if negated_owner_context
                        else (active_context or _owner_affect_temporal_context(body))
                    )
            elif perceived_by_owner and clause.startswith("心里"):
                owner_scope = True
                uncertain_scope = False
                body = clause
            elif owner_scope:
                if uncertain_scope and not _OWNER_AFFECT_CONTRAST.match(clause):
                    if correction_target is not None and clause.startswith("也"):
                        ext_emotion, _, ext_neg, ext_unc = _owner_affect_clause_info(clause)
                        if ext_emotion is not None and ext_neg == 1 and not ext_unc:
                            if ext_emotion in correction_target:
                                correction_target.remove(ext_emotion)
                            partial_correction = True
                    continue
                body = clause
            elif correction_target is not None:
                stripped = _strip_reassign_prefixes(clause)
                if any(stripped.startswith(neg) for neg in _OWNER_AFFECT_NEGATION_LIST):
                    neg_emotion, _, neg_count, has_unc = _owner_affect_clause_info(stripped)
                    if neg_emotion is not None and neg_count == 1 and not has_unc:
                        if neg_emotion in correction_target:
                            correction_target.remove(neg_emotion)
                        partial_correction = True
                        owner_scope = True
                        uncertain_scope = True
                continue
            else:
                continue
            emotion, uncertain_scope, negation_count, has_uncertainty = _owner_affect_clause_info(body)
            if explicit_owner and owner_scope and emotion is None:
                temporal = _OWNER_AFFECT_EVENT_CONTEXT.match(body)
                if temporal:
                    candidate = temporal.group("affect").removeprefix("我")
                    emotion, uncertain_scope, negation_count, has_uncertainty = _owner_affect_clause_info(
                        candidate
                    )
                else:
                    candidate = body
                if emotion is None and not uncertain_scope:
                    emotion, uncertain_scope, negation_count, has_uncertainty = _owner_affect_paired_info(
                        candidate
                    )
            if not owner_scope or emotion is None:
                if owner_scope and correction_target is not None and _OWNER_AFFECT_UNKNOWN.fullmatch(body):
                    correction_target.clear()
                    correction_target = None
                    partial_correction = False
                owner_scope = False
                continue
            if correction_target is not None:
                if not uncertain_scope:
                    if not partial_correction:
                        correction_target.clear()
                    correction_target = None
                    partial_correction = False
                elif negation_count == 1 and not has_uncertainty:
                    if emotion in correction_target:
                        correction_target.remove(emotion)
                    partial_correction = True
                elif has_uncertainty and negation_count < 2:
                    if emotion in correction_target:
                        correction_target.remove(emotion)
                        partial_correction = True
                    else:
                        correction_target.clear()
                        correction_target = None
                        partial_correction = False
            if not uncertain_scope:
                recent.append(emotion)
                emotion_context = _owner_affect_temporal_context(body) or scope_context
                recent_contexts.setdefault(emotion, set()).add(emotion_context)
    return list(dict.fromkeys(emotion for group in groups for emotion in group))


def primary_memory_edit_payload(
    *, kind: MemoryKind, source_payload: Mapping[str, Any], text: str,
) -> dict[str, Any]:
    """Translate a primary-only theme edit without retaining stale fact fields."""
    field = {
        MemoryKind.EXPERIENCE: "event",
        MemoryKind.KNOWLEDGE: "statement",
        MemoryKind.EMOTION: "expression",
    }[kind]
    source = canonicalize_memory_payload(
        kind=kind, payload=source_payload, schema_version=OWNER_TRUTH_SCHEMA_VERSION_V5,
    )
    replacement = text.strip()
    if replacement == _primary_text(kind=kind, payload=source):
        # The existing correction contract expects a complete value for no-op
        # edits. Keep it stable for preview, confirm, and receipt replay.
        return dict(source)
    return {field: replacement}


def merge_owner_facet_edits(source: Mapping[str, Any], changes: Mapping[str, Any]) -> dict[str, Any]:
    """Only listed categories are edits, including an intentional empty list."""
    if "changedFacetKeys" not in changes:
        return dict(changes)
    keys = changes["changedFacetKeys"]
    facets = changes.get("facets")
    if (not isinstance(keys, list) or not keys or not isinstance(facets, Mapping)
            or not all(isinstance(key, str) and key in OWNER_TRUTH_FACET_NAMES
                       and isinstance(facets.get(key), list) for key in keys)
            or len(set(keys)) != len(keys)):
        raise OwnerTruthContractError("invalid changedFacetKeys")
    result = dict(source)
    result.update({k: v for k, v in changes.items() if k not in {
        "changedFacetKeys", "facets", "provenance", "memorySubjectId", "claimSubjectId",
    }})
    result["facets"] = {**(source.get("facets") or {}), **{key: facets[key] for key in keys}}
    return result


def reextract_owner_corrected_memory_payload(
    *,
    kind: MemoryKind,
    source_payload: Mapping[str, Any],
    corrected_payload: Mapping[str, Any],
) -> dict[str, Any]:
    """Rebuild a V5 correction from the Owner's changed assertion.

    Historical review clients copied an entire Candidate envelope and changed
    only its primary text. Treating that copied envelope as authority can
    retain stale people, time, polarity, degree, and object fields. This helper
    starts from the replacement assertion, re-extracts a minimal typed value,
    and retains facets only when the request explicitly changed them. It makes
    no external-model call, so preview and terminal activation use one result.
    """

    source = canonicalize_memory_payload(
        kind=kind,
        payload=source_payload,
        schema_version=OWNER_TRUTH_SCHEMA_VERSION_V5,
    )
    explicit = corrected_payload.get("changedFacetKeys")
    if "changedFacetKeys" in corrected_payload:
        corrected_payload = merge_owner_facet_edits(source, corrected_payload)
    primary = _primary_text(kind=kind, payload=corrected_payload)
    if not primary:
        # Preserve the normal validation error for blank or malformed edits.
        return dict(corrected_payload)
    if primary == _primary_text(kind=kind, payload=source):
        # A facet-only correction leaves the underlying assertion unchanged.
        return canonicalize_memory_payload(
            kind=kind,
            payload={**source, "facets": corrected_payload.get("facets", source.get("facets"))},
            schema_version=OWNER_TRUTH_SCHEMA_VERSION_V5,
        )

    time_value = _owner_correction_time(primary)
    fact_type = _owner_correction_fact_type(kind=kind, statement=primary)
    rebuilt: dict[str, Any] = {
        "facets": empty_memory_facets(confidence=1.0),
        "factType": fact_type,
        "object": None,
        "qualifiers": {
            "polarity": "unknown",
            "strengthExpression": None,
            "superlativeAsserted": False,
            "currentApplicability": "unknown",
            "validTime": time_value,
            "place": None,
            "scenario": None,
        },
    }
    if fact_type == "preference":
        scoped = _owner_preference_clause(primary)
        if scoped != primary:
            polarity, strength, strongest = _statement_preference_qualifiers(
                fact_type=fact_type, statement=scoped, supplied_polarity="unknown",
                supplied_strength=None, supplied_superlative=False,
            )
            rebuilt["qualifiers"].update(polarity=polarity, strengthExpression=strength,
                                         superlativeAsserted=strongest)
            if preference_change(primary):
                rebuilt["qualifiers"]["currentApplicability"] = "current"
    if kind is MemoryKind.EXPERIENCE:
        rebuilt.update(
            {
                "event": primary,
                "time": time_value,
                "location": None,
                "participants": [],
                "actions": [],
                "outcome": None,
            }
        )
    elif kind is MemoryKind.KNOWLEDGE:
        rebuilt.update(
            {
                "statement": primary,
                "knowledgeType": (
                    "personal_preference" if fact_type == "preference" else "personal_experience"
                ),
                "domains": [],
                "applicability": None,
                "exceptions": [],
                "learnedFrom": None,
            }
        )
    else:
        emotions = _owner_correction_emotion_labels(primary)
        rebuilt["facets"]["emotions"] = [
            {"value": emotion, "evidenceMode": "ownerStated", "confidence": 1.0}
            for emotion in emotions
        ]
        rebuilt.update(
            {
                "emotion": "、".join(emotions) or _OWNER_UNSPECIFIED_EMOTION,
                "expression": primary,
                "trigger": None,
                "targetPersonaId": None,
                "time": None,
                "intensity": None,
                "affect": {
                    "experiencer": None,
                    "target": None,
                    "trigger": None,
                    "emotionExpression": primary,
                    "reporter": None,
                },
            }
        )
        if not emotions:
            rebuilt["emotionEvidenceUnspecified"] = True

    # Source provenance and subject binding describe authority, not the text's
    # semantics. Preserve those fields while rebuilding all derived semantics.
    for field in ("provenance", "memorySubjectId", "claimSubjectId"):
        if field in source:
            rebuilt[field] = source[field]

    # The single-item editor may explicitly alter facets. Unchanged copied
    # facets are discarded; otherwise they would look like new owner claims.
    if explicit:
        # Revisit inferred tags after a rewrite; unrelated owner labels survive.
        for key in OWNER_TRUTH_FACET_NAMES:
            if kind is MemoryKind.EMOTION and key == "emotions" and key not in explicit:
                # The replacement expression, not a copied label, owns this facet.
                continue
            rebuilt["facets"][key] = corrected_payload["facets"][key] if key in explicit else [
                entry for entry in source["facets"].get(key, [])
                if entry.get("evidenceMode") == "ownerStated"
            ]
    elif "facets" in corrected_payload and corrected_payload.get("facets") != source.get("facets"):
        rebuilt["facets"] = corrected_payload.get("facets")

    return enrich_memory_payload_v5(kind=kind, payload=rebuilt)


def _validate_v4_memory_payload(
    *,
    kind: MemoryKind,
    payload: Mapping[str, Any],
) -> OntologyValidation:
    typed = _validate_v3_memory_payload(kind=kind, payload=payload)
    if not typed.accepted:
        return typed
    facets = validate_memory_facets(
        payload.get("facets"),
        facet_names=OWNER_TRUTH_FACET_NAMES,
    )
    if not facets.accepted:
        return facets
    semantic = payload.get("semantic")
    if not isinstance(semantic, Mapping):
        return OntologyValidation(False, False, "invalidSemanticMemory", "semantic")
    expected_semantic = enrich_memory_payload_v4(kind=kind, payload=payload)["semantic"]
    if dict(semantic) != expected_semantic:
        return OntologyValidation(False, False, "inconsistentSemanticProjection", "semantic")
    primary_kind = str(semantic.get("primaryKind") or "").strip()
    semantic_facets = semantic.get("facets")
    if primary_kind not in OWNER_TRUTH_SEMANTIC_FACETS:
        return OntologyValidation(False, False, "invalidSemanticPrimaryKind", "semantic.primaryKind")
    if (
        not isinstance(semantic_facets, list)
        or not semantic_facets
        or any(value not in OWNER_TRUTH_SEMANTIC_FACETS for value in semantic_facets)
        or len(set(semantic_facets)) != len(semantic_facets)
        or primary_kind not in semantic_facets
    ):
        return OntologyValidation(False, False, "invalidSemanticFacets", "semantic.facets")
    for field in ("title", "narrative"):
        if not _nonblank_string(semantic.get(field)):
            return OntologyValidation(False, False, "invalidSemanticText", f"semantic.{field}")
    if not isinstance(semantic.get("entities"), list) or not isinstance(
        semantic.get("emotionEvidence"), list
    ):
        return OntologyValidation(False, False, "invalidSemanticEvidence", "semantic")
    return OntologyValidation(True, False, "accepted")


def _validate_v5_memory_payload(
    *,
    kind: MemoryKind,
    payload: Mapping[str, Any],
) -> OntologyValidation:
    typed = _validate_v4_memory_payload(kind=kind, payload=payload)
    if not typed.accepted:
        return typed
    fact_type = str(payload.get("factType") or "").strip()
    if fact_type not in _V5_ALLOWED_FACT_TYPES[kind]:
        return OntologyValidation(False, False, "invalidFactType", "factType")
    dimensions = payload.get("dimensions")
    if (
        not isinstance(dimensions, list)
        or not dimensions
        or any(value not in OWNER_TRUTH_MEMORY_DIMENSIONS for value in dimensions)
        or len(set(dimensions)) != len(dimensions)
        or _FACT_TYPE_DIMENSION[fact_type] not in dimensions
    ):
        return OntologyValidation(False, False, "invalidMemoryDimensions", "dimensions")
    if not _nonblank_string(payload.get("statement")):
        return OntologyValidation(False, False, "invalidFactStatement", "statement")
    if not _nonblank_string(payload.get("predicate")):
        return OntologyValidation(False, False, "invalidFactPredicate", "predicate")
    qualifiers = payload.get("qualifiers")
    if not isinstance(qualifiers, Mapping):
        return OntologyValidation(False, False, "invalidFactQualifiers", "qualifiers")
    if qualifiers.get("polarity") not in {"positive", "negative", "neutral", "unknown"}:
        return OntologyValidation(False, False, "invalidFactPolarity", "qualifiers.polarity")
    if qualifiers.get("currentApplicability") not in {"current", "historical", "unknown"}:
        return OntologyValidation(
            False,
            False,
            "invalidCurrentApplicability",
            "qualifiers.currentApplicability",
        )
    if not isinstance(qualifiers.get("superlativeAsserted"), bool):
        return OntologyValidation(
            False,
            False,
            "invalidSuperlativeAssertion",
            "qualifiers.superlativeAsserted",
        )
    valid_time = qualifiers.get("validTime")
    if not isinstance(valid_time, Mapping):
        return OntologyValidation(False, False, "invalidFactTime", "qualifiers.validTime")
    if valid_time.get("precision") not in {
        "exact",
        "day",
        "month",
        "year",
        "approximate",
        "unknown",
    }:
        return OntologyValidation(False, False, "invalidTimePrecision", "qualifiers.validTime.precision")
    provenance = payload.get("provenance")
    if not isinstance(provenance, Mapping):
        return OntologyValidation(False, False, "invalidFactProvenance", "provenance")
    if provenance.get("mode") not in OWNER_TRUTH_PROVENANCE_MODES:
        return OntologyValidation(False, False, "invalidProvenanceMode", "provenance.mode")
    refs = provenance.get("evidenceRefs")
    if not isinstance(refs, list) or any(
        not isinstance(reference, Mapping)
        or not _nonblank_string(reference.get("sourceId"))
        or reference.get("relation") not in {"supports", "contradicts", "references"}
        for reference in refs
    ):
        return OntologyValidation(False, False, "invalidFactEvidenceRefs", "provenance.evidenceRefs")
    affect = payload.get("affect")
    if fact_type == "affect":
        if not isinstance(affect, Mapping) or not _nonblank_string(
            affect.get("emotionExpression")
        ):
            return OntologyValidation(False, False, "invalidAffectAttribution", "affect")
    elif affect is not None:
        return OntologyValidation(False, False, "invalidAffectAttribution", "affect")
    for field in ("memorySubjectId", "claimSubjectId"):
        value = payload.get(field)
        if value is not None and not _nonblank_string(value):
            return OntologyValidation(False, False, "invalidFactSubject", field)
    expected = enrich_memory_payload_v5(kind=kind, payload=payload)
    for field in (
        "factType",
        "dimensions",
        "statement",
        "predicate",
        "object",
        "qualifiers",
        "affect",
        "provenance",
        "memorySubjectId",
        "claimSubjectId",
    ):
        if payload.get(field) != expected.get(field):
            return OntologyValidation(False, False, "inconsistentTypedFact", field)
    return OntologyValidation(True, False, "accepted")


__all__ = [
    "MEMORY_ONTOLOGY_V1",
    "OWNER_TRUTH_CURRENT_SCHEMA_VERSION",
    "OWNER_TRUTH_BASE_FACET_NAMES",
    "OWNER_TRUTH_EXTENDED_FACET_NAMES",
    "OWNER_TRUTH_FACET_EVIDENCE_MODES",
    "OWNER_TRUTH_FACET_NAMES",
    "OWNER_TRUTH_FACT_TYPES",
    "OWNER_TRUTH_MEMORY_DIMENSIONS",
    "OWNER_TRUTH_PROVENANCE_MODES",
    "OWNER_TRUTH_SEMANTIC_FACETS",
    "OWNER_TRUTH_SCHEMA_VERSION",
    "OWNER_TRUTH_SCHEMA_VERSION_V2",
    "OWNER_TRUTH_SCHEMA_VERSION_V3",
    "OWNER_TRUTH_SCHEMA_VERSION_V4",
    "OWNER_TRUTH_SCHEMA_VERSION_V5",
    "MemoryOntologyDefinition",
    "OntologyValidation",
    "canonicalize_memory_payload",
    "empty_memory_facets",
    "enrich_memory_payload_v4",
    "enrich_memory_payload_v5",
    "flatten_memory_facets",
    "reextract_owner_corrected_memory_payload",
    "validate_memory_facets",
    "validate_memory_payload",
]
