"""Apply explicit owner instructions to a working copy, never to original evidence."""
import re

_STOP = re.compile(r"^(?:我们?|这个话题|这件事)?(?:先不聊|不想再?聊|换个话题|不查了|别查了|取消查询)"
                   r"|[，,。]\s*(?:换个话题|不查了|别查了)(?:吧|了)?[。！.!]?$")
_EXCLUDE = re.compile(r"(?:请|麻烦你)?(?:这段话?|这句(?:话)?|这件事|刚才(?:那句|那段)?|上一句|前一句)?(?:先)?(?:别记|不要记|不记录)(?:下来|住|录|成记忆|到记忆里|入记忆)?(?:了|吧)?[。！.!]?$")
_CORRECT = re.compile(r"^(?:我)?(?:刚才|刚刚|上一句)?(?:我)?说错了[，,。 ]*")
_QUOTE = re.compile(r'“[^”]*”|「[^」]*」|"[^"]*"|‘[^’]*’')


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
        return "correct" if correction else None, text
    prefix = text[:match.start()].rstrip("，,、：: ")
    if not prefix or re.match(r"^(刚才|上一句|前一句)", match[0]):
        return "correct" if correction else "previous", ""
    # Keep independently delimited facts before the excluded sentence.
    end = len(prefix.rstrip("。！？!?；;"))
    boundary = max((m.end() for m in re.finditer(r"[。！？!?；;]", masked[:end])), default=0)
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
