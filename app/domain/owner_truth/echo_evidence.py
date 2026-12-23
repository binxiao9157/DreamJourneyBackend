"""Deterministic checks on owner evidence, independent of model support votes."""
import re

_QUESTION = re.compile(
    r"^(?:请问|能否|能不能|告诉我|你记得|你还记得|我想知道|难道|是不是)"
    r"|(?:哪(?:年|一年|天|个|里|儿|所|家|次|种|位)|什么|几岁|什么时候|多少|是谁|为什么|是否|是不是|在哪里|怎么回事)"
    r"|(?:吗|么|[?？])$"
)
_QUOTED = re.compile(r'“[^”]*”|「[^」]*」|"[^"]*"|‘[^’]*’')
_CRITICAL = re.compile(
    r"(?:约|大约|近|将近|不到|超过)?\d+(?:\.\d+)?(?:万|亿)?(?:年|月|日|岁|元|块|公里|米|公斤|斤|小时|天|个月)?"
    r"|(?:父亲|母亲|哥哥|弟弟|姐姐|妹妹|儿子|女儿|爷爷|奶奶|妻子|丈夫)"
    r"|(?:[\u4e00-\u9fff]{1,8}(?:大学|学院|中学|小学|公司|省|市|县))"
)
_NEGATIVE = re.compile(r"没(?:有|去|在|读|学|上|毕业)|从未|并非|不(?:是|再|曾|喜欢|爱|在|去)|未曾")


def declarative_part(text):
    """Compare punctuation variants without converting questions into assertions."""
    masked = _QUOTED.sub(lambda m: "引" * len(m[0]), text)
    pieces = []
    for clause in re.finditer(r"[^。！？!?；;\n]+[。！？!?；;]?", masked):
        original = text[clause.start():clause.end()]
        plain = re.sub(r"\s", "", clause[0]).rstrip("。！!.；;")
        suffix = re.search(r"[，,]\s*(?:记住了|听清了|对|知道了|明白了)吗[?？。]?$", original)
        if suffix:
            original = original[:suffix.start()]
            plain = re.sub(r"\s", "", original)
        if not plain:
            continue
        if _QUESTION.search(plain) and not re.search(r"不知道|不记得|忘了|想不起|问过|曾问|问了", plain):
            continue
        pieces.append(original)
    return "".join(pieces).strip()


def review_evidence(statement, originals):
    """Return a bounded, display-only comparison, never extend signed content."""
    text = "\n".join(originals)
    if not text or not statement:
        return {}
    def normalize(value):
        return re.sub(r"\s+", "", value).replace("爸爸","父亲").replace("妈妈","母亲")

    fact, source = normalize(statement), normalize(declarative_part(text))
    reason = None
    if not source or not declarative_part(statement):
        reason = "question"
    elif fact.rstrip("。") != source.rstrip("。"):
        if _NEGATIVE.findall(fact) != _NEGATIVE.findall(source):
            reason = "polarity"
        elif _CRITICAL.findall(fact) != _CRITICAL.findall(source):
            reason = "detail"
        elif any(token in source and token not in fact for token in
                 ("父亲","母亲","女儿","儿子","大约","不到","约","更正","不是我")):
            reason = "scope"
        elif re.search(r"(?:在|去|到|于)[\u4e00-\u9fff]{2,8}", fact):
            reason = "place"
    if len(text) > 2000:
        text = text[:990] + "【中间省略】" + text[-990:]
        reason = reason or "excerpt"
    return {"evidenceText": text, "requiresIndividualReview": bool(reason), "reviewReason": reason}
