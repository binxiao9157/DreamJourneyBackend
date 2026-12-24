"""Scope tests shared by review, consolidation and the personal retrieval window."""
import re
from itertools import combinations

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


_BIRTH = re.compile(r"(?:出生于|出生在|出生地(?:是|在|为))\s*([^，,。；;！？!?\n]{1,40})")


def birth_claims(content):
    """Collect every birthplace before the display budget. A label is not an identity."""
    text = next((content[k] for k in ("narrative", "statement", "event", "summary", "claim", "expression")
                 if content.get(k)), "")
    claims = []
    for clause in re.split(r"[，,。；;！？!?\n]", str(text)):
        match = _BIRTH.search(clause)
        if not match:
            continue
        prefix = re.sub(r"\s+", "", clause[:match.start()]).rstrip("的")
        prefix = re.sub(r"[在于]?(?:19|20)\d{2}年", "", prefix)
        prefix = re.sub(r"^(?:但是|但|而|不过)(?=我|本人)", "", prefix)
        if prefix.endswith(("不是", "并非", "没有")):
            continue
        prefix = re.sub(r"(?:其实|实际(?:上)?|也|确实|才是)$", "", prefix)
        who = "" if prefix in ("", "我", "本人") else prefix.removeprefix("我的")
        place = match[1].strip().removesuffix("市")
        if place and not re.search(r"哪里|哪儿|未知|不清楚|不确定|待核对", place):
            claims.append((who, place))
    if str(content.get("predicate") or "").lower() in {"bornin", "birthplace", "placeofbirth", "出生地"}:
        label = str((content.get("object") or {}).get("label") or "").strip().removesuffix("市")
        if label:
            claims.insert(0, (claims[0][0] if claims else "", label))
    return list(dict.fromkeys(claims))


def birth_conflict(claims):
    return any(who == other and place_conflict(place, value)
               for (who, place), (other, value) in combinations(claims, 2))


def place_conflict(a, b):
    if not a or not b or a == b:
        return False
    # Only the supplied names can prove containment. A shared substring
    # or the mere presence of a province suffix is not evidence of it.
    short, full = sorted((a, b), key=len)
    if short.endswith(("省", "市")):
        return not full.startswith(short)
    return not (full.startswith((short + "省", short + "市"))
                or full.endswith(("省" + short, "市" + short)))


def possessive_subject(text, *, dated=False):
    """A possessive names the speaker's relation, not necessarily the speaker."""
    match = re.match(r"^(?:我|本人)(的?)(.+)", text)
    if not match:
        return ""
    explicit, rest = match.groups()
    # Keep self attributes ("我的出生地", "我的大学毕业时间") distinct from people.
    if re.match(r"(?:本科|学士|硕士|研究生|博士|大学|中学|小学|高中|初中)"
                r"(?=毕业|入学|学费|专业|本科|主修|哪|什么时候|和|与|、|分别|实际|在|是|\d)|"
                r"毕业|入学|出生|工作|婚期|结婚|搬家|退休|学费|专业|学校|喜好|口味|偏好", rest):
        return ""
    # With an omitted 的, require a separate noun before a dated event.
    if not explicit and ((not dated and not re.search(r"哪年|哪一年|何时|什么时候|几几年", rest))
                         or re.match(r"本人|现在|后来|当时|当年|今年|以前|过去|曾经|第一次|原来|其实|记得|想|应|也|才|刚|就|还|曾|读|上|最", rest)):
        return ""
    name = re.split(r"实际|后来|核对|更正|纠正|记错|应该|才是|不是|并非|哪|几几年|何时|什么时候|"
                    r"毕业|入学|出生|结婚|工作|退休|搬家|喜欢|[在于为是从，,。？！\d]", rest, 1)[0]
    return name.rstrip("的")


def year_subject(sentence):
    """Keep a stated subject distinct from the speaker and from an ellipsis."""
    text = re.sub(r"\s+", "", sentence).rstrip("。！？；;")
    # In "我核对后，妹妹实际..." the speaker is not the subject of the event.
    text = re.sub(r"^我?(?:最后|后来)?(?:核对|查了|记错)[^，,]{0,12}[，,]", "", text)
    text = re.sub(r"^(?:核对后|更正|纠正|实际(?:上)?|其实|原(?:来)?以为)[，,:：]?[是为]?", "", text)
    text = re.sub(r"^(?:在|于)?\d{4}年[，,]?", "", text)
    if subject := possessive_subject(text, dated=bool(_YEAR.search(sentence))):
        return subject
    text = re.sub(r"^我的?(?=父亲|母亲|爸|妈|[堂表]?[哥姐弟妹]|儿子|女儿|丈夫|妻子|同事|朋友|同学|室友)", "", text)
    if text.startswith(("我", "本人")):
        return "我"
    if text.startswith(("你", "他", "她")):
        return text[0]
    # Do not interpret a degree or a correction marker as a person's name.
    prefix = re.split(r"实际|后来|核对|更正|纠正|记错|应该|才是|不是|并非|[的在于为是从，,\d]|"
                      r"本科|学士|硕士|研究生|博士", text, 1)[0]
    return _EVENTS.split(prefix, 1)[0]


def fact_sentences(text):
    """Keep offsets and split independent statements, not a date from its event."""
    for sentence in re.finditer(r"[^。！？；;\n]+[。！？；;\n]?", text):
        if re.search("[，,]", sentence[0]) and (
                len(_YEAR.findall(sentence[0])) > 1 or sentence[0].count("出生") > 1):
            parts = list(re.finditer(r"[^，,。！？；;\n]+[，,。！？；;\n]?", sentence[0]))
            if (all(_BIRTH.search(p[0]) or (_YEAR.search(p[0]) and _EVENTS.search(p[0])) for p in parts)
                    and len({year_subject(p[0]) for p in parts} - {""}) > 1):
                for part in parts:
                    yield sentence.start() + part.start(), sentence.start() + part.end()
                continue
        yield sentence.span()


def effective_narrative(text, budget):
    """Resolve explicit year corrections on the full source, before budgeting excerpts."""
    correction = year_replacement(text)
    if correction and len(correction["affirmed"]) <= budget:
        return correction["affirmed"], [list(correction.span("affirmed"))]
    if len(text) <= budget and not _CORRECTION.search(text):
        return text, []
    spans = list(fact_sentences(text))
    dated = []
    replacements = {}
    superseded = set()
    for i, (start, end) in enumerate(spans):
        years = list(_YEAR.finditer(text, start, end))
        if not years:
            continue
        sentence = text[start:end]
        events = set(_EVENTS.findall(sentence))
        subject, degree = year_subject(sentence), stage(sentence)
        if _CORRECTION.search(sentence):
            earlier = [(j, dates, prior_events) for j, dates, prior_events, who, level in dated
                       if (not events or events & prior_events)
                       and (not subject or subject == who) and (not degree or degree == level)]
            if earlier and len(years) == 1:
                index, prior, prior_events = earlier[0]
                if len(earlier) != 1 or len(prior) != 1 or len(events) > 1 or len(prior_events) > 1:
                    # Several possible targets: no year is safe to assert from this entry.
                    return "这段记忆的时间有更正，需要本人核对。", [[start, end]]
                if index in replacements:
                    superseded.add(replacements[index][2])
                replacements[index] = (prior[0], years[0], i)
                continue
        dated.append((i, years, events, subject, degree))
    if not replacements and len(text) <= budget:
        return text, []
    # Keep source offsets for each fragment. Do not invent an event when the
    # correction merely says "实际是 2018 年" or discard its original subject.
    ranges = []
    corrections = set(replacements) | {item[2] for item in replacements.values()}
    for i in sorted(range(len(spans)), key=lambda j: j not in corrections):
        if i in superseded:
            continue
        start, end = spans[i]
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
