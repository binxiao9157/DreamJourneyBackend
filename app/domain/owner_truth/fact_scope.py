"""Scope tests shared by review, consolidation and the personal retrieval window."""
import re

_YEAR = re.compile(r"(?<!\d)(?:19|20)\d{2}(?=\s*年)")
_STAGES = (("本科", "学士"), ("硕士", "研究生"), ("博士",))
_CORRECTION = re.compile(r"(?:实际|更正|纠正|核对|查了|记错|应该是|才是|并非|不是.{0,16}而是)")
_EVENTS = re.compile(r"毕业|入学|搬家|工作|结婚|出生|喜欢|爱吃|旅行|退休")
_YEAR_REPLACEMENT = re.compile(
    r"我?(?:并非|并?不是)[在于]?\s*\d{4}\s*年\s*(?P<event>毕业|入学|搬家|工作|结婚|出生|退休)的?"
    r"[，,；;。]\s*(?:而)?(?P<affirmed>我?是[在于]?\s*\d{4}\s*年\s*(?P=event)的?[。！]?)"
)
_PREFERENCE_CHANGE = re.compile(
    r"(?P<past>我?(?:以前|过去|曾经)我?[不最]?喜欢(?P<object>[^\s，,。！？；;]{1,32}))"
    r"[，,；;]\s*(?P<current>我?(?:现在|如今|目前|当前)我?[不最]?喜欢(?P=object))[。！]?"
)


def year_replacement(text):
    """Only resolve a denial followed by the same subject's explicit replacement event."""
    return _YEAR_REPLACEMENT.fullmatch(text)


def preference_change(text):
    match = _PREFERENCE_CHANGE.fullmatch(text)
    return (match["past"], match["current"]) if match else ()


def stage(text):
    stages = [labels[0] for labels in _STAGES if any(label in text for label in labels)]
    return stages[0] if len(stages) == 1 else ""


def period(text):
    past = bool(re.search(r"以前|过去|曾经|小时候|当时|从前", text))
    current = bool(re.search(r"现在|如今|目前|当前", text))
    if past and current or "变化" in text:
        return ""
    if current:
        return "current"
    if past:
        return "past"
    return ""


def fact_scope(content):
    text = str(content.get("narrative") or content.get("statement") or content.get("summary") or "")
    qualifiers = content.get("qualifiers") or {}
    valid = qualifiers.get("validTime") or content.get("eventTime") or {}
    years = _YEAR.findall(text) or _YEAR.findall(str(valid.get("expression") or ""))
    applicability = qualifiers.get("currentApplicability")
    when = period(text) or (applicability if applicability not in (None, "unknown") else "")
    if "毕业" in text or stage(text):
        major = re.search(r"(?:大学|学院|就读|攻读|主修)([^，。；\d]{1,20}?)专业", text)
        return stage(text), tuple(years), major[1] if major else ""
    if content.get("factType") == "preference" or re.search("喜欢|讨厌|爱吃", text):
        place = qualifiers.get("place") or {}
        return (when or ("dated" if years else ""), tuple(years),
                (qualifiers.get("scenario") or "", place.get("label") if isinstance(place, dict) else place))
    return ()


def different_scope(left, right, *, conflict=False):
    a, b = fact_scope(left), fact_scope(right)
    if not a or not b:
        return False
    if not conflict:
        return a != b
    if {a[0], b[0]} in ({"past", "current"}, {"dated", "current"}):
        return True
    if len(a[1]) == len(b[1]) == 1 and a[1] != b[1]:
        return True
    if isinstance(a[2], tuple) and isinstance(b[2], tuple):
        return any(x and y and x != y for x, y in zip(a[2], b[2]))
    return bool(a[0] and b[0] and a[0] != b[0])


def matches_scope(query, text):
    asked = stage(query)
    if asked and asked != stage(text):
        return False
    if re.search("喜欢|爱吃|偏好|讨厌", query):
        target = period(query)
        observed = period(text) or ("past" if _YEAR.search(text) else "")
        # Search documents concatenate the narrative, fields and facet terms.
        if target and target != observed and not any(preference_change(part) for part in text.split()):
            return False
    return True


def birth_place(content):
    text = str(content.get("narrative") or content.get("statement") or "")
    predicate = str(content.get("predicate") or "").lower()
    match = re.search(r"出生于|出生在|出生地(?:是|在|为)", text)
    if not match and predicate not in {"bornin", "birthplace", "placeofbirth", "出生地"}:
        return ""
    label = (content.get("object") or {}).get("label")
    if not label and match:
        label = re.split("[，。；！]", text[match.end():])[0]
    return re.sub(r"[\s市]$", "", str(label or "").strip())


def place_conflict(a, b):
    # Do not declare a disagreement just because one description is more specific.
    return bool(a and b and a not in b and b not in a and not a.endswith("省") and not b.endswith("省"))


def effective_narrative(text, budget):
    """Resolve explicit year corrections on the full source, before budgeting excerpts."""
    correction = year_replacement(text)
    if correction and len(correction["affirmed"]) <= budget:
        return correction["affirmed"], [list(correction.span("affirmed"))]
    if len(text) <= budget and not _CORRECTION.search(text):
        return text, []
    spans = list(re.finditer(r"[^。！？；;\n]+[。！？；;\n]?", text))
    by_event = {}
    dated = []
    replacements = {}
    superseded = set()
    for i, span in enumerate(spans):
        years = list(_YEAR.finditer(text, span.start(), span.end()))
        if not years:
            continue
        events = set(_EVENTS.findall(span[0]))
        if _CORRECTION.search(span[0]):
            earlier = by_event.get(next(iter(events)), []) if len(events) == 1 else dated
            if earlier and len(years) == 1:
                if len(earlier) != 1 or len(earlier[0][1]) != 1:
                    # Several possible targets: no year is safe to assert from this entry.
                    return "这段记忆的时间有更正，需要本人核对。", [list(span.span())]
                index, prior = earlier[0]
                if index in replacements:
                    superseded.add(replacements[index][2])
                replacements[index] = (prior[0], years[0], i)
                continue
        dated.append((i, years))
        for event in events:
            by_event.setdefault(event, []).append((i, years))
    if not replacements and len(text) <= budget:
        return text, []
    # Keep source offsets for each fragment. Do not invent an event when the
    # correction merely says "实际是 2018 年" or discard its original subject.
    ranges = []
    corrections = set(replacements) | {item[2] for item in replacements.values()}
    for i in sorted(range(len(spans)), key=lambda j: j not in corrections):
        if i in superseded:
            continue
        start, end = spans[i].span()
        if end - start > budget:
            continue
        budget -= end - start
        if i in replacements:
            old, new, _ = replacements[i]
            ranges.extend(((start, old.start()), new.span(), (old.end(), end)))
        else:
            ranges.append((start, end))
    if not ranges:
        return "这段记忆较长，需要核对原文。", []
    return "".join(text[a:b] for a, b in ranges), [[a, b] for a, b in ranges if a < b]
