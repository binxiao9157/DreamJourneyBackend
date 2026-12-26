"""Apply explicit owner instructions to a working copy, never to original evidence."""
import re

_STOP = re.compile(r"^(?:我们?|这个话题|这件事)?(?:先不聊|不想再?聊|换个话题|不查了|别查了|取消查询)"
                   r"|[，,。]\s*(?:换个话题|不查了|别查了)(?:吧|了)?[。！.!]?$")
_EXCLUDE = re.compile(r"(?:请|麻烦你)?(?:这段话?|这句(?:话)?|这件事|刚才(?:那句|那段)?|上一句|前一句)?(?:先)?(?:别记|不要记|不记录)(?:下来|住|录|成记忆|到记忆里|入记忆)?(?:了|吧)?[。！.!]?$")
_CORRECT = re.compile(r"^(?:我)?(?:刚才|刚刚|上一句)?(?:我)?说错了[，,。 ]*")
_QUOTE = re.compile(r'“[^”]*”|「[^」]*」|"[^"]*"|‘[^’]*’')


def _independent_prefix(masked, directive_start):
    """Only split a completed event from a separately named, unrelated object."""
    prefix = masked[:directive_start].rstrip()
    boundary = max(prefix.rfind("，"), prefix.rfind(","))
    if boundary < 0:
        return 0
    left, target = prefix[:boundary].strip(), prefix[boundary + 1:].strip()
    clause = re.split(r"[。！？!?；;]", left)[-1].strip()
    if (re.fullmatch(r"(?:不过|但是|但)?具体数目", target)
            and re.fullmatch(r"我[^，,、：:\d一二两三四五六七八九十百千万亿]{0,16}(?:办妥|办完|完成)了[^，,、：:\d一二两三四五六七八九十百千万亿]{1,24}", clause)):
        return boundary
    if not re.fullmatch(r"我[^，,、：:]{0,36}(?:做|织|画|修好|完成|寄出|拍|买|写|收好|整理)(?:完|好)?了[^，,、：:]{1,32}", clause):
        return 0
    named = re.fullmatch(r"[^，,。；;！？!?]{1,16}(?:里|旁|边|上|下|后|前|内|外)的([^，,。；;！？!?]{2,10})", target)
    if (not named or named[1] in left or re.search(
            r"金额|价钱|费用|时间|日期|位置|号码|地址|这|那|它|刚才|上句|前句", target)):
        return 0
    return boundary


_REFUSED_EVENT = re.compile(
    r"我(?:今天|昨天|刚刚|刚才|刚|昨晚|今早)?"
    r"(?P<verb>[\u4e00-\u9fff]{1,3}?)(?:[好完]了?|了)"
    r"(?:一[张封件幅条个本])?(?P<object>[\u4e00-\u9fff]{1,10})[，,]\s*(?:另外|同时)?(?:请)?"
    r"(?:把(?:前面|刚才)这件事都?忘掉|(?:别|不要)记我(?P=verb)(?P=object)这件事)"
    r"(?:吧|了)?[。！.!]?"
)


def refused_event_start(text: str) -> int | None:
    """Only an explicit self-refusal of the same final action, never a previous turn."""
    tail = text.rstrip("。！.!")
    start = max((m.end() for m in re.finditer(r"[。！？!?；;\n]", tail)), default=0)
    event = _REFUSED_EVENT.fullmatch(text[start:].strip())
    if not event or re.search(
        r"如果|假如|要是|别|不|没|想|让|说|问|同时|另外|而且|又|或|并|和|再|还|就|一起|可能|以为|听|据|似乎|打算|"
        r"^(?:们|的|爸|妈|哥|姐|弟|妹|朋友|同事|家|儿子|女儿|与|跟|替|帮|给|让|对|和|将|被|还|去|会|正|差点|才|让)",
        event["verb"] + event["object"],
    ):
        return None
    return start


def owner_instruction(text):
    """Return (action, usable part); quoted speech isn't a command."""
    text = text.strip()
    masked = _QUOTE.sub(lambda m: " " * len(m[0]), text)
    if _STOP.search(masked):
        return "stop", ""
    if re.match(r"^(?:请)?(?:忘掉|忘了|删除)(?:之前|以前|刚才|那件事)", text):
        return "clarify", ""
    # A correction invalidates the preceding turn even when the owner
    # withdraws the replacement in the same breath.
    correction = _CORRECT.match(text)
    if correction:
        text = text[correction.end():]
        masked = masked[correction.end():]
    match = _EXCLUDE.search(masked)
    if not match or re.search(r"(?:他|她|老师|妈妈|爸爸)说[：:]?$", masked[:match.start()]):
        if not correction and (start := refused_event_start(text)) is not None:
            return "exclude", text[:start].strip()
        return "correct" if correction else None, text
    prefix = text[:match.start()].rstrip("，,、：: ")
    if not prefix or re.match(r"^(刚才|上一句|前一句)", match[0]):
        return "correct" if correction else "previous", ""
    # Keep independently delimited facts before the excluded sentence.
    end = len(prefix.rstrip("。！？!?；;"))
    boundary = max((m.end() for m in re.finditer(r"[。！？!?；;]", masked[:end])), default=0)
    if not correction:
        boundary = max(boundary, _independent_prefix(masked, match.start()))
    return "correct" if correction else "exclude", text[:boundary].strip()


def owner_edit(text):
    """Only offsets travel with recovery coordinates; the message ledger owns text."""
    action, remaining = owner_instruction(text)
    if not action:
        return None
    start = 0
    if remaining:
        start = text.rindex(remaining) if action == "correct" else text.index(remaining)
    return {"action": action, "keep": [start, start + len(remaining)]}


def excluded_turns(messages, edits):
    """Resolve controls in immutable client order, including out-of-order repair."""
    excluded = {}
    previous = None
    skip_reply = False
    for key in sorted(messages, key=int):
        if messages[key]["role"] not in {"owner", "user"}:
            if skip_reply:
                excluded[key] = True
            continue
        edit = edits.get(key)
        skip_reply = bool(edit)
        if not edit:
            previous = key
            continue
        if edit["action"] in {"previous", "correct", "clarify"} and previous is not None:
            excluded[previous] = True
        if edit["keep"][0] == edit["keep"][1]:
            excluded[key] = True
            previous = None
        else:
            previous = key
    # A withdrawn turn's own follow-up may quote its evidence.
    hide = False
    for key in sorted(messages, key=int):
        if messages[key]["role"] in {"owner", "user"}:
            hide = key in excluded
        elif hide:
            excluded[key] = True
    return excluded


def filter_turns(turns, edits, excluded):
    result = []
    for turn in turns:
        key = str(turn["index"])
        if key in excluded:
            continue
        if key in edits:
            start, end = edits[key]["keep"]
            turn = dict(turn, text=turn["text"][start:end])
        result.append(turn)
    return result


def usable_turns(turns, *, for_memory=False, edit_for=owner_edit):
    messages = {str(t["index"]): t for t in turns}
    edits = {k: edit for k, t in messages.items()
             if t.get("role") == "user" and (edit := edit_for(t.get("text") or ""))}
    if not edits:
        return list(turns)
    excluded = excluded_turns(messages, edits)
    if not for_memory:
        stop = max((int(k) for k, e in edits.items() if e["action"] in {"stop", "clarify"}), default=-1)
        excluded.update({k: True for k in messages if int(k) <= stop})
    return filter_turns(turns, edits, excluded)
