"""Personal Echo: verify the requested fact against individual current business statements."""
import re
from dataclasses import dataclass

from app.domain.owner_truth.echo_evidence import declarative_part, review_evidence
from app.domain.owner_truth.fact_scope import (
    birth_claims, birth_conflict, fact_sentences, matches_scope, period, possessive_subject,
    preference_change, stage, year_replacement, year_subject,
)

_INTERNAL = re.compile(
    r'\[confirmed-memory(?:-group)?:|referenceContext\s*["\x27]?\s*[:=]|sha256:|'
    r'["\x27](?:memoryVersionId|sourceId|objectLabel|contentHash|evidenceRefs|statement)["\x27]\s*:|[0-9a-f]{48,}', re.I)
_RELATIVE = re.compile("父亲|母亲|爸爸|妈妈|哥哥|姐姐|弟弟|妹妹|儿子|女儿|丈夫|妻子|同事|朋友")
_YEAR = re.compile(r"(?<!\d)\d{4}(?=年)")
_PERSON = re.compile(
    r"^(?!我|你|哪|什么|毕业|以前|现在|曾经|当时|当年|过去|本科|硕士|大学|小时候)"
    r"([\u3400-\u9fff]{2,4}?)(?=的?(?:是|于|在|从|现在|以前|哪|何时|什么时候|出生|毕业|入学|喜欢|任职|每年|学费|\d{4}年))"
)
_NEGATIVE = re.compile("不是|并非|从未|没有|未曾|不再|不喜欢|没去|不爱|未毕业|没毕业")
_DEPENDENT = re.compile("更正|记错|改口|纠正|实际是|其实|而是|并非|这个|那个|这所|那所|它|后来才")
_FIELDS = {
    "学费": r"学费", "同学": r"同学", "辅导员": r"辅导员", "专业": r"专业|主修",
    "学校": r"学校|哪所|哪家大学|哪里读|哪个大学|什么大学|哪儿读",
    "工作": r"任职|工作|职业|单位|雇主|公司|上班|做什么的", "出生地": r"出生地|哪里出生|在哪出生",
    "年份": r"哪一年|哪年|几几年|何年|什么时候|时间", "喜好": r"喜欢|爱吃|偏好|讨厌|口味",
}
_SUPPORT = {
    "学费": r"学费[^，。；]{0,18}(?:元|块|万|免费|全免)|免学费",
    "学校": r"(?:[^我你他的从在于读上所是了进就，。；\s\d])(?:大学|学院|中学|小学|学校)|大学是在.+读",
    "工作": r"任职|工作|职业|单位|雇主|上班|就职|担任|任教",
    "出生地": r"出生于|出生在|出生地", "年份": r"\d{4}\s*年|[一二三四五六七八九〇零]{4}年",
}


@dataclass(frozen=True)
class VerifiedAnswer:
    text: str
    indexes: tuple[int, ...]
    reason: str = ""


def internal_text(text):
    return bool(_INTERNAL.search(text))


def _normalize(text):
    return re.sub(r"\s+", "", text).replace("爸爸", "父亲").replace("妈妈", "母亲")


def _terms(text):
    return set(re.findall(r"(?=([\w]{2}))", _normalize(text)))


def _fields(question):
    return [name for name, pattern in _FIELDS.items() if re.search(pattern, question)]


def _subject(text):
    text = re.sub(r"^(?:请问|聊聊|说说|你还记得|你记得|告诉我|关于|我想知道|你知道)[，,]?", "", _normalize(text))
    if _YEAR.search(text) and re.search(r"实际|核对|记错|更正|纠正|^我的?[堂表]?[哥姐弟妹]", text):
        subject = year_subject(text)
        return "" if subject == "我" else subject
    dated = bool(_YEAR.search(text))
    text = re.sub(r"^\d{4}年[，,]?", "", text)
    if subject := possessive_subject(text, dated=dated):
        return subject
    if re.match(r"^我的?(?:" + _RELATIVE.pattern + ")", text):
        text = text.removeprefix("我").removeprefix("的")
    match = _PERSON.match(text)
    role = _RELATIVE.match(text)
    return match[1] if match else role[0] if role else ""


def asks_personal_fact(question):
    return bool(re.search(r'我.{0,16}(?:学费|主修|专业|同学|辅导员|任职|毕业|入学|喜欢|偏好|口味|爱吃|讨厌)', question)
                and re.search(r'哪|多少|谁|什么|是不是|是否|吗|几几年', question)
                and not re.search(r'建议|推荐|如果|想要|假如', question))


def _compatible(question, body):
    if not matches_scope(question, body) or internal_text(body):
        return False
    target = set(_RELATIVE.findall(_normalize(question)))
    subjects = set(_RELATIVE.findall(_normalize(body)))
    if target and target != subjects:
        return False
    if re.search("毕业|入学|出生|任职|工作|喜欢|结婚|搬家|学费", question):
        if _subject(question) != _subject(body):
            return False
        # A matching year elsewhere (e.g. admission, not graduation) is
        # insufficient. Never substitute a different year in the same fact.
        years = set(_YEAR.findall(_normalize(question)))
        if years:
            if years != set(_YEAR.findall(_normalize(body))):
                return False
            if re.search("毕业|入学|出生|结婚|搬家", question) and not _supports("年份", question, body):
                return False
    if re.search("喜欢|爱吃|偏好|讨厌", question):
        match = re.search(r"(?:喜欢|偏好|爱吃|讨厌)([^，。！？；?]*?)(?:吗|呢|[？?]|$)", question)
        if match:
            obj = re.split("什么|哪|谁|多少", match[1], maxsplit=1)[0]
            if obj and obj not in body:
                return False
    if not target and (re.match(r"^(?:我的?)?(?:" + _RELATIVE.pattern + ")", body)
                       or re.match(r"^(?:他|她|邻居|同学|老师)", body)):
        return False
    if period(question) == "current" and period(body) != "current":
        return False
    if period(question) == "past" and period(body) == "current":
        return False
    if re.search("工作|任职|单位|现在|毕业|入学|喜欢", question):
        if not target and subjects:
            return False
        if re.match(r"^(?:\d{4}年[，,]?)?(?:你|他|她)", body):
            return False
    if re.search("毕业后|毕业以来", question) and "毕业后" not in body:
        return False
    for event in ("毕业", "入学", "出生", "结婚", "搬家"):
        if event == "毕业" and "学费" in question and "学费" in body:
            continue
        if event in question and event not in body:
            return False
    return True


def relevance(query, body):
    if not _compatible(query, body):
        return -1
    return 100 * sum(bool(re.search(_SUPPORT.get(k, _FIELDS[k]), body))
                     for k in _fields(query)) + len(_terms(query) & _terms(body))


def independent_fragment(query, body):
    if not query or _DEPENDENT.search(body) or _NEGATIVE.search(body):
        return ""
    candidates = (s for s in re.findall(r"[^。！？；\n]+[。！？；]?", body)
                  if len(s) <= 512 and s.strip().startswith("我") and relevance(query, s) > 0)
    return max(candidates, key=lambda s: relevance(query, s), default="")


def relevant_conflict(query, entry, *, single_version=False):
    if (entry.get("visibility") != "owner" or entry.get("sensitivity") != "standard"
            or entry.get("perspectiveType") not in {"firstPerson", "reported"}
            or entry.get("epistemicStatus") not in {"observed", "recalled", "reported", "uncertain"}):
        return False
    content = entry.get("content") or {}
    if single_version:
        # A lone visible version must itself prove the disagreement for the requested person.
        if "出生" not in query:
            return False
        subject = _subject(query)
        return birth_conflict([(_normalize(who), place) for who, place in birth_claims(content)
                               if _normalize(who) == subject])
    body = str(next((content[k] for k in ("statement", "event", "summary", "claim", "expression")
                     if content.get(k)), ""))
    return _compatible(query, body) and bool(
        re.search("喜欢|爱吃|讨厌", query) and re.search("喜欢|爱吃|讨厌", body)
        or "出生" in query and "出生" in body
        or bool(_fields(query)) and any(_supports(k, query, body) for k in _fields(query))
    )


def _supports(field, question, fact):
    text = _normalize(fact)
    if field == "年份":
        events = [e for e in ("毕业", "入学", "出生", "结婚", "搬家") if e in question]
        if events:
            return any(any(e in clause for e in events) and re.search(_SUPPORT[field], clause)
                       for clause in re.split(r"(?<!年)[，,]", text))
    if re.search(r"(?:未知|未定|不知道|忘了|不记得|不清楚|没有记录|待确认)", text):
        return False
    return bool(re.search(_SUPPORT.get(field, _FIELDS[field]), text))


def _excerpt(fact):
    return ("你" + fact[1:] if fact.startswith("我") else fact).rstrip("。") + "。"


def _compares_preferences(question):
    return bool(re.search(_FIELDS["喜好"], question) and (
        (re.search("以前|过去|曾经", question) and re.search("现在|如今|目前|当前", question)) or "变化" in question
    ))


def _comparison(question, ranked):
    # Answer the requested scopes separately, never infer the other period or degree.
    if re.search("本科|学士", question) and re.search("硕士|研究生", question):
        scopes = ("本科", "硕士")
        scope = stage
    elif _compares_preferences(question):
        scopes = ("以前", "现在")

        def scope(fact):
            if period(fact) == "current":
                return "现在"
            if period(fact) == "past" or re.search(r"\d{4}\s*年", fact):
                return "以前"
    else:
        return None
    parts, indexes = [], []
    missing = []
    for label in scopes:
        match = next((row for row in ranked if scope(row[2]) == label), None)
        if match is None:
            missing.append(label)
            continue
        _, index, fact, supported = match
        parts.append(_excerpt(fact))
        if index not in indexes:
            indexes.append(index)
        missing.extend(label + field for field in _fields(question) if field not in supported)
    if missing:
        parts.append("暂时无法确认" + "、".join(missing) + "的情况。")
    return VerifiedAnswer("".join(parts), tuple(indexes),
                          "missingField" if not indexes else "partial" if missing else "verifiedExtract")


def verify_answer(question, bodies, answer="", *, required=True):
    """An unverified paraphrase can only be replaced by a whole directly answering fact."""
    fields = _fields(question)
    candidates = []
    if not required and not internal_text(answer):
        # Plain narration can also make a personal claim. A shared keyword
        # cannot justify changing a date, school, employer or qualification.
        statement = declarative_part(answer)
        clauses = [s.strip() for s in re.split("[。！？；\n]", statement) if s.strip()]
        if bodies and statement and (
            re.search(r"\d{4}\s*年|(?:你|我).{0,12}(?:大学|学院|毕业|入学|出生|学费|任职|就职|公司)", statement)
            and not re.match(r"^(?:可以|不妨|建议|我们聊|如果)", statement)
            and any(_terms(question) & _terms(body) for body in bodies)
        ):
            return verify_answer(question, bodies, statement)
        indexes = tuple(i for i, body in enumerate(bodies)
                        if _compatible(question, body) and _terms(question) & _terms(body)
                        and any(len(_terms(clause) & _terms(body)) >= 2
                                and not review_evidence(clause, [body]).get("requiresIndividualReview")
                                for clause in clauses))
        return VerifiedAnswer(answer, indexes)
    for index, body in enumerate(bodies):
        if internal_text(body):
            continue
        if re.search("哪(?:儿|里)找", question):
            if _verified_recovery(question, body, answer):
                return VerifiedAnswer(answer, (index,))
            continue
        correction = year_replacement(body)
        if correction:
            body = correction["affirmed"]
        change = preference_change(body) if period(question) or _compares_preferences(question) else ()
        for fact in change or (body[a:b] for a, b in fact_sentences(body)):
            fact = fact.strip().rstrip("，,")
            if not fact or len(fact) > 320 or declarative_part(fact) != fact or not _compatible(question, fact):
                continue
            if re.search("以为|假如|如果|说不准|记错|需要本人核对|需要核对原文|这个专业|那个专业", fact):
                continue
            if re.search("更正|纠正|而是|记错|改口", body) and fact != body:
                continue
            supported = tuple(k for k in fields if _supports(k, question, fact))
            overlap = _terms(question) & _terms(fact)
            if fields and not supported and not (fields == ["年份"] and len(overlap) > 2 and "哪里" in question):
                continue
            if not fields and not overlap:
                continue
            score = (len(supported), len(overlap), len(_terms(answer) & _terms(fact)))
            candidates.append((score, index, fact, supported))
    if not candidates:
        missing = "、".join(fields) or "这件事"
        return VerifiedAnswer(f"目前还没有足够的依据确认{missing}。", (), "missingField")
    ranked = sorted(candidates, key=lambda item: item[0], reverse=True)
    comparison = _comparison(question, ranked)
    if comparison:
        return comparison
    _, index, fact, supported = ranked[0]
    missing = [field for field in fields if field not in supported]
    excerpt = _excerpt(fact)
    indexes = [index]
    for _, other_index, other, more in ranked:
        if not missing:
            break
        if not set(missing).intersection(more) or set(supported).intersection(more):
            continue
        excerpt += _excerpt(other)
        if other_index not in indexes:
            indexes.append(other_index)
        missing = [k for k in missing if k not in more]
        supported += more
    if missing:
        first, _, rest = answer.partition("。")
        if (len(indexes) == 1 and not internal_text(answer) and len(first) >= 4 and first.removeprefix("你的") in fact
                and re.fullmatch(r"时间(?:未在记忆库中找到|没有在记忆库里面寻找到|还没有从你已确认的记忆中找到这个答案)。", rest)):
            return VerifiedAnswer(answer, (index,), "partial")
        return VerifiedAnswer(excerpt + "暂时无法确认" + "、".join(missing) + "。", tuple(indexes), "partial")
    # Use the provider's wording only when the claim is recoverable from this
    # statement. Never use the union of names, dates or qualifiers across rows.
    basis = _normalize(fact).rstrip("。")
    reply = _normalize(answer).rstrip("。")
    if not internal_text(reply) and reply and excerpt == _excerpt(fact):
        if reply.replace("你", "我", 1) == basis or (
            len(reply) >= 2 and reply in basis and not _NEGATIVE.search(basis)
            and not review_evidence(reply, [basis]).get("requiresIndividualReview")
            and not re.search("大约|不到|左右|曾经|以前|目前|可能", basis)
        ):
            return VerifiedAnswer(answer, (index,))
    return VerifiedAnswer(excerpt, tuple(indexes), "verifiedExtract")


def short_location_supported(first: str, query: str, evidence: str) -> bool | None:
    """Protect a short place answer only for a single, completed recovery.

    This does not produce an answer. Shortening the general overlap test to
    two characters would also accept a guess, or another object's location.
    """
    reply = re.fullmatch(
        r"是?(?:从|在)([\u3400-\u9fff]{2,10}?)[里中]?找(?:到|着|出来)(?:的|了)?", first
    )
    question = re.search(
        r"的([\u3400-\u9fff]{2,10}?)[，,]?(?:最后)?是?[从在]?哪(?:儿|里)找", query
    )
    if not reply or not question:
        return None
    item, place = question[1], reply[1]
    if place in query or evidence.count(item) != 1:
        return False
    line = next(line for line in evidence.splitlines() if item in line)
    # A negation in a separate fact need not negate a completed answer.
    # Keep a direct affirmative clause unless the account is corrected.
    if re.search(r"更正|其实|才发现|改口|[?？]", line):
        return False
    direct = re.search(
        rf"[从在]{place}[里中]?找[到着出]了{item}(?=$|[，,。；;！])", line
    )
    if direct:
        prefix = line[:direct.start()]
        return (
            (not prefix or prefix.startswith("我") or prefix.endswith("我"))
            and not re.search(r"没|未|不|差点|险些|假如|如果|怀疑|以为|猜|可能|梦见|听说|希望", prefix)
            and not re.search(r"并非|认错|不是|弄错|记错", line[direct.end():])
        )
    if re.search(r"没|未|不|差点|险些|假如|如果|怀疑", line):
        return False
    loss = re.match(
        rf"^(?:\d{{4}}年[，,])?(?:我把(?:[\u3400-\u9fff]{{1,6}}(?:的|那[个件只块本把]))?)?"
        rf"{item}弄?(?:掉进|落入|掉入|落在)了?{place}[里中]?[，,。]",
        line,
    )
    if not loss:
        return False
    # Only an explicit recovery in the next sentence counts. Ignore a
    # trailing reported belief as evidence, never an alternative outcome.
    result = line[loss.end():].rstrip("。！")
    if re.search(r"[。！？]|可能|假如|怀疑|听说|如果|原来|别的|另一", result):
        return False
    outcome = re.sub(r"[，,][^，,]*(?:以为|误认|猜测)[^，,]+$", "", result)
    if re.search(r"在|从|移|又|把|以为|猜", outcome):
        return False
    return bool(re.fullmatch(
        r"(?:后来|终于|清理时|翻找时|整理时|(?:我|母亲|父亲)(?:舀|翻|清理|整理)[^，,找]{0,8})?找[到着]了"
        r"|(?:[^，,找]{1,32}[，,])?找[到着]的时候[^，,]+",
        outcome,
    ))


def _verified_recovery(question, body, answer):
    if internal_text(answer):
        return False
    claim = False
    for part in re.split("[。；，,]", answer):
        place = re.fullmatch(
            r"(?:但)?(?:确实|实际)?(?:是?[从在]|位置是|地点是)([\u3400-\u9fff]{2,10}?)[里中]?(?:找(?:到|着|出来)的?)?", part
        )
        if place:
            if not short_location_supported(f"从{place[1]}里找到的", question, body):
                return False
            claim = True
        elif part and not re.fullmatch(
            r"(?:你说|我)?没有相关记录|(?:具体)?日期无法确认|无法确认(?:日期)?|关于(?:你的)?[^，。]{1,8}"
            r"|我没有对应的记忆|其他(?:事我没有相关记录|细节未在记忆库中找到)|和.{1,8}无关|.{2,8}和.{2,8}不是一回事", part
        ):
            return False
    return claim
