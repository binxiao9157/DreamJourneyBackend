"""Fail-closed semantic support contract for closed Live memory drafts.

The model supplies semantic judgments, while this module verifies their
structure and applies them before any CandidateProposal is constructed.
"""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
import re
from typing import Any, Mapping, Sequence

from app.domain.owner_truth.echo_evidence import declarative_part
from app.domain.owner_truth.echo_exclusions import excluded_turns, owner_edit, refused_event_start, usable_turns
from app.services.owner_truth_live_memory_contract_errors import contract_failure


LIVE_MEMORY_SUPPORT_SCHEMA_VERSION = "owner-truth-live-memory-support-v1"
LIVE_MEMORY_SUPPORT_VALIDATOR_VERSION = "live-memory-support-validator-v4"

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
    # The worker applies in-turn edits before projection. Also guard direct
    # catalog calls against cross-turn withdrawals. Do not re-slice the text:
    # multiple fragments can share an index, each with its own exact offsets.
    messages = {str(t["index"]): t for t in turns if type(t.get("index")) is int}
    controls = {
        key: edit for key, t in messages.items()
        if t.get("role") == "user" and isinstance(t.get("text"), str)
        and (edit := owner_edit(t["text"])) and edit["action"] in {"previous", "stop", "clarify"}
    }
    excluded = excluded_turns(messages, controls) if controls else {}
    for turn_ordinal, turn in enumerate(turns):
        if turn.get("role") != "user" or str(turn.get("index")) in excluded:
            continue
        turn_index = turn.get("index")
        text = turn.get("text")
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
_REPAIR_QUOTE_MARKS = ("“", "”", "「", "」", '"', "'", "‘", "’", "『", "』")
_REPAIR_QUOTE_PAIRS = (("“", "”"), ("「", "」"), ('"', '"'))
_REPAIR_QUOTE_LEAD = re.compile(
    r"(?P<head>.+?)(?:告诉(?:我|他|她|大家|我们|你们|别人)?|回答|回应|解释|补充|承认|辩解|嘟囔|嘀咕|插话|接话|开口|重复|纠正"
    r"|说道|讲道|问道|答道|说|道|讲|问|答|回|喊|叫)(?:了(?:一句|一句话|句|句话|一声|声)?|一句|一句话|句|句话|一声|声|过|着)?\s*[：:]\s*$"
)
_REPAIR_QUOTE_COLONLESS_LEAD = re.compile(
    r"(?P<head>.+?)(?:补充|解释|回应|承认|辩解|嘟囔|嘀咕|插|接|说|讲|问|答|回|喊|叫|补)了(?:句话|句|声)$"
)
_REPAIR_QUOTE_RECIPIENT = re.compile(r"(?:对|给|向|朝|跟)我(?!们|都|一起|俩)")
_REPAIR_QUOTE_BAD_HEAD = re.compile(
    r"我|咱|本人|自己|[：:不没未别勿]|是否|难道|或者|还是|可能|也许|好像|似乎|据说|听说|以为|觉得|谁|哪|什么|不确定|记不清|不知道"
)
_REPAIR_QUOTE_BAD_AFTER = re.compile(
    r"其实|不是|没说|还是|或者|可能|也许|好像|似乎|不确定|记不[太]?清|记不准|说不准|分不清|没听清|听错|不知道"
    r"|谁说|谁讲|误会|模仿|假装|开玩笑|戏称|打趣|调侃|学(?:她|他|你)|转述|复述|引用"
    r"|我(?:才|也|又|刚)?说|我自己|本人|是我的"
)
_REPAIR_QUOTE_PREFIX = re.compile(
    r"^(?:刚才|刚刚|当时|昨天|今天|后来|然后|接着|随后|突然|忽然|于是|所以|因此|但是|可是|不过|然而|而且|并且"
    r"|还|又|也|就|才|只|便|却|竟|直接|赶紧|连忙|马上|立刻|再次|重新|笑着|哭着|低声|大声|小声|轻声"
    r"|急忙|匆忙|随口|只是|而是|就是|其实|反而|甚至|最后|起初|起先|那时|此时|这时|一直|已经|正在|都)+"
)
_REPAIR_QUOTE_COLONLESS_BAD_HEAD = re.compile(
    r"转述|复述|引用|模仿|假装|开玩笑|戏称|打趣|调侃|学着|学(?:她|他|你)|仿佛|好似|像是|疑似"
    r"|估计|大概|或许|恐怕|猜(?:测|想)?|怀疑|听(?:到|见|人说|别人)|记得|记着|印象中|据(?:称|了解|悉)"
    r"|如果|要是|假如|假设|就算|哪怕|无论|不管|除非|比如|例如|譬如"
)
_REPAIR_QUOTE_PREV_ATTR = re.compile(
    r"(?:说|讲|问|答|回|喊|叫|称|表示|转述|复述|引用|以为|觉得|记得|听说|可能|也许|好像|似乎|据说)$"
)
_REPAIR_QUOTE_SCENE_PREFIX = re.compile(
    r"^(?:"
    r"在[\u4e00-\u9fff]{1,6}(?:里|中|上|下|旁|边|内|外|前|后|间|处|室|厅|场|馆|楼|店|校|园|台|车|群)"
    r"|(?:早上|上午|中午|下午|晚上|傍晚|夜里|清晨|半夜|刚才|刚刚|当时|那时候|这时候|那时|此时|这时|随后|后来|接着|然后|起初|起先|最后|期间|平时|临时|同时|有时候|有时|一直|已经|正在)"
    r"|(?:昨|今|明|前|去|后)(?:天|年|月|周|日|晚|早|午)(?:早上|上午|中午|下午|晚上|傍晚|夜里|清晨|半夜)?"
    r"|(?:上|下|这|本)?(?:周|星期|礼拜)[一二三四五六日天](?:早上|上午|中午|下午|晚上|傍晚|夜里)?"
    r"|[\u4e00-\u9fff]{2,5}(?:期间|的时候|之时|之际|之前|之后|以后|以前|时)"
    r"|(?:但是|可是|不过|然而|而且|并且|于是|所以|因此|突然|忽然|顺便|还|又|也|就|才|只|便|却|竟)"
    r")+"
)
_REPAIR_QUOTE_MANNER_SUFFIX = re.compile(
    r"(?:"
    r"(?:笑着|哭着|叹着|忙着|急着|皱眉|点头|摇头|转身|回头|抬头|低头|起身|停下|凑近|顺便|顺嘴|随口|低声|大声|小声|轻声"
    r"|急忙|匆忙|赶紧|连忙|马上|立刻|直接|突然|忽然|再次|重新|故意|冷冷地|轻轻地|悄悄地|默默地|淡淡地|认真地|无奈地|小声地|大声地|轻声地|低声地"
    r"|只是|还|又|也|就|才|只|便|却|竟|一直|已经|正在|刚|刚才|刚刚|随后|接着|然后)"
    r"|(?:对|给|向|朝|跟)(?:他|她|对方|大家|你们|别人|同事|老师|教练)"
    r"|在[\u4e00-\u9fff]{1,6}(?:里|中|上|下|旁|边|内|外|前|后|间|处|室|厅|场|馆|楼|店|校|园|台|车|群)"
    r")+$"
)
_REPAIR_QUOTE_PRONOUN = r"(?:他|她|对方|他人|旁人|别人|那人|那位|那个人|这人|这位|这个人|另一位|另一个人)"
_REPAIR_QUOTE_ROLE = (
    r"(?:老师|教师|教授|讲师|导师|辅导员|班主任|助教|校长|院长|系主任"
    r"|教练|队长|领队|裁判|队员|学员|选手|导游|司机|厨师|医师|医生|大夫|护士|药师|律师|法官|警官|警察"
    r"|工程师|设计师|编辑|记者|主播|主持人|顾问|专家|学者|技师|师傅|店长|店员|保安|保洁|秘书|助理"
    r"|经理|总监|主管|组长|科长|处长|部长|局长|主任|厂长|站长|馆长|所长|董事长|总裁|老板|领导|上司|下属"
    r"|负责人|经办人|联系人|操作员|管理员|研究员|实验员|评委|考官|面试官|演讲者|发言人|主讲人"
    r"|同事|同学|同桌|室友|校友|学长|学姐|学弟|学妹|同乡|邻居|朋友|好友|闺蜜|发小|搭档|伙伴|队友|战友|对手"
    r"|客户|顾客|客人|来宾|访客|游客|乘客|患者|病人|家属|家长|学生|员工|职员|成员|志愿者|实习生|代表|委员|干事"
    r"|先生|女士|小姐|太太|夫人|同志|大叔|阿姨|大爷|大妈|大哥|大姐|小伙子|小伙|姑娘"
    r"|爸爸|父亲|妈妈|母亲|爷爷|奶奶|外公|外婆|姥爷|姥姥|哥哥|姐姐|弟弟|妹妹|叔叔|伯伯|舅舅|姑姑|婶婶|姨妈"
    r"|堂哥|堂姐|堂弟|堂妹|表哥|表姐|表弟|表妹|丈夫|妻子|老公|老婆|爱人|男友|女友|男朋友|女朋友|未婚夫|未婚妻"
    r"|儿子|女儿|孙子|孙女|外孙|外孙女|岳父|岳母|公公|婆婆|女婿|儿媳|嫂子|弟妹|姐夫|妹夫)"
)
_REPAIR_QUOTE_ROLE_PREFIX = (
    r"(?:(?:他|她)的?|(?:那|这|另一)位|隔壁的?|新来的?|带队的?|值班的?|主治的?"
    r"|财务|部门|项目|人事|行政|技术|销售|运营|同班|大学|中学|小学|高中|对面|新|老|男|女"
    r"|(?!一[位名个])(?![他她位名个某说讲问答回喊叫称听学找请])[\u4e00-\u9fff](?:(?![他她位名个某说讲问答回喊叫称听学找请])[\u4e00-\u9fff])?"
    r")?"
)
_REPAIR_QUOTE_COLONLESS_SUBJ = re.compile(
    rf"^(?:{_REPAIR_QUOTE_PRONOUN}|{_REPAIR_QUOTE_ROLE_PREFIX}{_REPAIR_QUOTE_ROLE})$"
)


def _quoted_other_repair(text: str) -> str | None:
    marks = [i for i, ch in enumerate(text) if ch in _REPAIR_QUOTE_MARKS]
    if len(marks) != 2 or (text[marks[0]], text[marks[1]]) not in _REPAIR_QUOTE_PAIRS:
        return None
    before, inner, after = text[:marks[0]], text[marks[0] + 1:marks[1]].strip(), text[marks[1] + 1:]
    if not _REPAIR_ONLY.fullmatch(inner) or re.search(_REPAIR, before) or re.search(_REPAIR, after):
        return None
    if _REPAIR_QUOTE_BAD_AFTER.search(after):
        return None
    parts = re.split(r"[，,；;。！？!?]", before)
    clause = parts[-1].strip()
    lead = _REPAIR_QUOTE_LEAD.match(clause)
    if lead:
        head = _REPAIR_QUOTE_RECIPIENT.sub("", lead.group("head")).strip()
        if not head or _REPAIR_QUOTE_BAD_HEAD.search(head):
            return None
        subj = _REPAIR_QUOTE_PREFIX.sub("", head).strip()
        return None if (not subj or subj.startswith("在")) else re.sub(r"[。.!！]$", "", inner)
    colonless = _REPAIR_QUOTE_COLONLESS_LEAD.match(clause)
    if not colonless or (len(parts) > 1 and _REPAIR_QUOTE_PREV_ATTR.search(parts[-2].strip())):
        return None
    head = _REPAIR_QUOTE_RECIPIENT.sub("", colonless.group("head")).strip()
    if not head or _REPAIR_QUOTE_BAD_HEAD.search(head) or _REPAIR_QUOTE_COLONLESS_BAD_HEAD.search(head):
        return None
    subj = _REPAIR_QUOTE_SCENE_PREFIX.sub("", head).strip()
    subj = _REPAIR_QUOTE_MANNER_SUFFIX.sub("", subj).strip()
    return None if not _REPAIR_QUOTE_COLONLESS_SUBJ.fullmatch(subj) else re.sub(r"[。.!！]$", "", inner)


def _isolated_repair_quote(text: str) -> bool:
    """The recognized quotation occupies the turn's only attribution clause."""
    marks = [i for i, ch in enumerate(text) if ch in _REPAIR_QUOTE_MARKS]
    if len(marks) != 2:
        return False
    before, after = text[:marks[0]], text[marks[1] + 1:]
    return not re.search(r"[，,；;。！？!?]", before) and bool(re.fullmatch(r"[\s。.!！?？]*", after))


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
        core = re.sub(r"[。.!！]$", "", value.strip())
        contexts = {i: (_repair_context(t) or ("quoted" if _quoted_other_repair(t) == core else None))
                    for i in supporting for t in (str(sources[i].get("text") or ""),)}
        if None in contexts.values():
            continue
        # Old experiences without fragment attribution retain their sole quoted
        # experience.  Bound drafts and knowledge must not lose the speaker.
        if (memory.get("memoryKind") == "experience"
                and not (memory.get("_sourceEvidenceFragmentIds") or memory.get("evidenceFragmentIds"))
                and contexts and all(context == "quoted" and _isolated_repair_quote(str(sources[i].get("text") or ""))
                                     for i, context in contexts.items())):
            continue
        dropped.add(index)
        controls.update(i for i, context in contexts.items() if context == "control")
    return dropped, controls


def _invalid(reason: str):
    return contract_failure("supportValidate", reason, eligible=True)


# Local contradictions use complete, bounded claims. These patterns describe
# attribution and temporal/completion grammar, not topics or a vocabulary of
# actions. A free paraphrase alone cannot justify a deterministic rejection.
_PRIMARY_FIELDS = {"experience": "summary", "knowledge": "claim", "emotion": "label"}
_CLAUSE_SPLIT = re.compile(r"[，,。；;！？!?\n]+")
_TIME_EXPR = r"(?:(?:昨|今|前|后|明)天|昨晚|今晚|上周|本周|下周|去年|今年|明年|周[一二三四五六日天]|早上|上午|中午|下午|晚上|当时)+"
_TIME_START = re.compile(rf"^{_TIME_EXPR}")
_KINSHIP = r"(?:[堂表]?[兄哥姐弟妹](?:[哥姐弟妹夫嫂])?|爸(?:爸)?|妈(?:妈)?|父亲|母亲|爷爷|奶奶|外公|外婆|叔叔|伯伯|舅舅|姑姑|阿姨|小姨|儿子|女儿|丈夫|妻子|朋友|同事|同学|老师)"
_ACTOR_START = re.compile(rf"^(?:我(?:的)?{_KINSHIP}|(?:这[位个]|那[位个])?{_KINSHIP}|我(?!们|的)|他(?!们|的)|她(?!们|的))")
_QUOTE_MARKS = ('“', '”', '「', '」', '『', '』', '"', "'")
_QUOTE_PAIR_MAP = {'“': '”', '「': '」', '『': '』', '"': '"', "'": "'"}
_QUOTE_CLOSERS = frozenset(_QUOTE_PAIR_MAP.values())
_SENTENCE_SPLIT = re.compile(r"[。！？；;!?]+")
_SENTENCE_SPLIT_WITH_END = re.compile(r"[^。！？；;!?]+[。！？；;!?]?")
_COMMA_SPLIT = re.compile(r"[，,]+")
_CONDITIONAL_LEAD = re.compile(r"^(?:如果|假如|要是|万一)")
_CONDITION_BREAK = re.compile(r"^(?:但是|但|不过|可是|其实|实际上|事实上|后来|结果|最终|最后|终于|所以|因此)")
_SINGLE_CONDITIONAL = re.compile(r"^(?:如果|假如|要是|万一)(?P<cond>[^，,。；;！？!?]+?)就(?P<rest>[^，,。；;！？!?]{2,})$")
_TRAILING_ACTOR = re.compile(rf"(?P<actor>我(?:的)?{_KINSHIP}|{_KINSHIP}|(?<![自我忘])我|(?<![其吉])他|她)$")
_OTHER_SPEAKER = rf"(?:我(?:的)?{_KINSHIP}|{_KINSHIP}|他(?!们|的)|她(?!们|的))"
_OPTIONAL_ADDRESSEE = rf"(?:(?:跟|对|向|朝)(?:我(?:的)?{_KINSHIP}|{_KINSHIP}|我|他|她))"
_SPEECH_VERB = r"(?:说道?|回答道?|告诉(?:我|他|她)说?|喊道?|叫道|写道)"
_DIRECT_OTHER_QUOTE = re.compile(
    rf"(?:^|[，,。；;！？!?\n]\s*)(?:{_TIME_EXPR})?"
    rf"(?P<speaker>{_OTHER_SPEAKER})"
    rf"(?:{_TIME_EXPR})?"
    rf"(?:{_OPTIONAL_ADDRESSEE})?{_SPEECH_VERB}[：:，,]?\s*"
    rf"(?P<open>[“「『\"'])(?P<quote>[^“”「」『』\"']+)(?P<close>[”」』\"'])"
)
_UNCERTAIN_START = ("如果", "假如", "要是", "万一", "即使", "虽然", "尽管", "可能", "也许", "好像", "以为", "觉得", "听说")
_JOINT_START = ("和", "与", "同", "一起", "共同", "都", "各自", "帮", "让", "替", "给", "对", "叫", "请", "被")
_JOINT_START_NON_DUI = tuple(token for token in _JOINT_START if token != "对")
_DUI_PROTECTED_FOLLOW = (
    "我们", "你们", "他们", "她们", "大家", "别人", "对方", "自己", "某", "他", "她", "我", "你", "人",
)
_YI_NON_TRANSPARENT_FOLLOW = ("然", "经", "故", "婚", "往", "而", "久", "不", "没", "未", "非", "尚", "仍")
_ASPECT_MARKERS = (
    ("almostNegative", ("差点儿没有", "差点没有", "险些没有", "差点儿没", "差点没", "险些没")),
    ("almost", ("差点儿", "差点", "险些")),
    ("intended", ("本来打算", "原本打算", "原先打算", "本来想", "原本想", "原先想", "打算", "想")),
    ("negative", ("一直没有", "一直不", "从来没", "从来不", "并没有", "并不是", "并不", "没有", "还没", "尚未", "未曾", "不是", "不", "没", "未")),
)
_BRIEF_COMPLEMENTS = ("一下儿", "一会儿", "一阵子", "一下", "一会", "一阵")
_BRIEF_YIXIA_BLOCK_FOLLOW = frozenset("午子来去面边方雨雪风下儿")
_BA_VERB_DISALLOWED_START = (
    "不", "没", "未", "别", "甭", "勿", "的", "了", "着", "过",
    "打算", "准备", "应该", "大概", "或许", "似乎",
)
_BA_VERB_DISALLOWED_JOINT = ("和", "与", "同", "一起", "共同", "都", "各自", "让", "被")
_LEADING_TRANSITION = ("其实", "事实上", "实际上", "后来还是", "最后还是", "最终还是", "后来", "最后", "最终", "结果")
_CLAIM_LEAD_RE = re.compile(
    r"^(?:但|但是|不过|可是|还好|幸好|好在|结果)?(?:后来还是|最后还是|最终还是|后来|最后|最终|结果)|^(?:但|但是|不过|可是|还好|幸好|好在)"
)
_RECENT_TIME_RE = re.compile(r"^(?:刚才|刚刚|方才)")
_ABORT_OUTCOME = re.compile(r"^(?:到最后|最后|最终|后来)(?:我)?(?:还是|就|却|也)?(?:忍住了?|作罢了?|没有去|没去|没有做|没做|没实行|没有实行)$")
_STATE = re.compile(r"^(?P<target>[^，,。；;！？!?]{1,32})(?P<verb>[压挂贴摆放系套插])着(?P<object>[^，,。；;！？!?]{1,32})$")
_ACTOR_REPAIR_CUE = re.compile(r"^我(?:刚(?:才)?)?说错了$")
_ACTOR_REPAIR = re.compile(rf"^是(?P<actor>我(?:的)?{_KINSHIP}|{_KINSHIP}|我|他|她)(?P<action>[^，,。；;！？!?]+)的$")
_INVERTED_ACTOR = re.compile(rf"^(?P<object>[^，,。；;！？!?]{{1,32}})是(?P<actor>我(?:的)?{_KINSHIP}|{_KINSHIP}|我|他|她)(?P<action>[^，,。；;！？!?]+)的$")


@dataclass(frozen=True)
class _BoundClaim:
    actor: str | None
    action: str
    time: str
    status: str


def _action_variants(action: str) -> set[str]:
    """Allow one overt aspect particle, without stripping lexical 了 (了解)."""
    forms = {action}
    if action.count("了") == 1:
        offset = action.index("了")
        if offset > 0:
            forms.add(action[:offset] + action[offset + 1:])
    elif action.startswith("把") and action.count("了") == 2 and action.endswith("了"):
        trimmed = action[:-1]
        forms.add(trimmed)
        offset = trimmed.index("了")
        if offset > 0:
            forms.add(trimmed[:offset] + trimmed[offset + 1:])
    return forms


def _strip_single_brief_complement(action: str) -> set[str]:
    """Allow at most one unambiguous brief-duration complement."""
    results: set[str] = set()
    if not action:
        return results
    for comp in _BRIEF_COMPLEMENTS:
        if action.endswith(comp):
            base = action[:-len(comp)]
            min_len = 3 if action.startswith("把") else 1
            if len(base) >= min_len and not any(other in base for other in _BRIEF_COMPLEMENTS):
                results.add(base)
            break
    if not action.startswith("把"):
        for comp in _BRIEF_COMPLEMENTS:
            if action.count(comp) != 1:
                continue
            idx = action.index(comp)
            end = idx + len(comp)
            if idx <= 0 or end >= len(action):
                continue
            if comp == "一下" and action[end] in _BRIEF_YIXIA_BLOCK_FOLLOW:
                continue
            if comp == "一会" and action[end] == "儿":
                continue
            if comp == "一阵" and action[end] == "子":
                continue
            if action[end] == "的":
                continue
            candidate = action[:idx] + action[end:]
            if len(candidate) >= 2 and not any(other in candidate for other in _BRIEF_COMPLEMENTS):
                results.add(candidate)
    return results


def _canonical_action_variants(action: str) -> set[str]:
    """Return aspect variants plus at most one brief-duration reduction."""
    base = _action_variants(action)
    expanded = set(base)
    for form in base:
        expanded.update(_strip_single_brief_complement(form))
    return expanded


def _starts_with_blocked_joint(clause: str, *, allow_dui_verb: bool = False) -> bool:
    if not allow_dui_verb:
        return clause.startswith(_JOINT_START)
    if clause.startswith(_JOINT_START_NON_DUI):
        return True
    if clause.startswith("对"):
        rest = clause[1:]
        return _ACTOR_START.match(rest) is not None or rest.startswith(_DUI_PROTECTED_FOLLOW)
    return False


def _ba_matches_vo(ba_form: str, vo_form: str) -> bool:
    """Match an unambiguous disposal 把+O+V form against its V+O counterpart."""
    if not ba_form.startswith("把") or vo_form.startswith("把"):
        return False
    body = ba_form[1:]
    size = len(body)
    if size < 2 or len(vo_form) != size:
        return False
    doubled = body + body
    search_end = 2 * size - 1
    split = doubled.find(vo_form, 1, search_end)
    if split == -1 or doubled.find(vo_form, split + 1, search_end) != -1:
        return False
    obj, verb = body[:split], body[split:]
    if obj == verb:
        return False
    if obj.startswith(("的", "了", "着", "过")):
        return False
    if verb.startswith(_BA_VERB_DISALLOWED_START) or verb.startswith(_BA_VERB_DISALLOWED_JOINT):
        return False
    if verb.startswith(_UNCERTAIN_START):
        return False
    if verb.endswith(("得", "着", "地", "的")):
        return False
    return True


def _claim(
    clause: str,
    *,
    allow_implicit: bool,
    allow_dui_verb: bool = False,
) -> _BoundClaim | None:
    if not clause or any(mark in clause for mark in _QUOTE_MARKS) or clause.startswith(_UNCERTAIN_START):
        return None
    inverted = _INVERTED_ACTOR.fullmatch(clause)
    if inverted:
        actor = "self" if inverted.group("actor") == "我" else "other"
        return _BoundClaim(actor, inverted.group("action") + inverted.group("object"), "", "affirmed")
    for transition in _LEADING_TRANSITION:
        if clause.startswith(transition):
            rest = clause[len(transition):]
            if _TIME_START.match(rest) is not None or _ACTOR_START.match(rest) is not None:
                clause = rest
                break
    lead = _CLAIM_LEAD_RE.match(clause)
    if lead:
        rest = clause[lead.end():]
        if _TIME_START.match(rest) is not None or _RECENT_TIME_RE.match(rest) is not None or _ACTOR_START.match(rest) is not None:
            clause = rest
    time = ""
    prefix = _TIME_START.match(clause)
    if prefix:
        time, clause = prefix.group(), clause[prefix.end():]
    recent = _RECENT_TIME_RE.match(clause)
    if recent:
        time, clause = time + recent.group(), clause[recent.end():]
    actor = None
    subject = _ACTOR_START.match(clause)
    if subject:
        actor = "self" if subject.group() == "我" else "other"
        clause = clause[subject.end():]
        prefix = _TIME_START.match(clause)
        if prefix:
            time += prefix.group()
            clause = clause[prefix.end():]
        recent = _RECENT_TIME_RE.match(clause)
        if recent:
            time, clause = time + recent.group(), clause[recent.end():]
    if actor is None and not allow_implicit:
        return None
    if _starts_with_blocked_joint(clause, allow_dui_verb=allow_dui_verb) or clause.startswith(_UNCERTAIN_START) or (
        clause.startswith("跟") and _ACTOR_START.match(clause[1:]) is not None
    ):
        return None
    # Additive and temporal transition markers may precede an actual action.
    lead = _CLAIM_LEAD_RE.match(clause)
    if lead:
        clause = clause[lead.end():]
    for modifier in ("还是", "仍然", "依然", "仍", "总算", "终于", "也", "确实", "已经", "已", "只"):
        if clause.startswith(modifier):
            if modifier == "已":
                rest = clause[1:]
                if (
                    len(rest) < 2
                    or rest.startswith(_YI_NON_TRANSPARENT_FOLLOW)
                    or _starts_with_blocked_joint(rest, allow_dui_verb=allow_dui_verb)
                    or rest.startswith(_UNCERTAIN_START)
                ):
                    continue
            clause = clause[len(modifier):]
            break
    status = "affirmed"
    for state, markers in _ASPECT_MARKERS:
        marker = next((value for value in markers if clause.startswith(value)), None)
        if marker is not None:
            status, clause = state, clause[len(marker):]
            break
    if status == "almost" and clause.startswith("就") and len(clause) >= 3 and not clause[1:].startswith(("不", "没", "未", "非")):
        clause = clause[1:]
    if len(clause) < 2 or _starts_with_blocked_joint(clause, allow_dui_verb=allow_dui_verb) or clause.startswith(_UNCERTAIN_START):
        return None
    if status != "affirmed" and clause.startswith(("不", "没", "未", "非")):
        return None  # ambiguous stacked negation
    return _BoundClaim(actor, clause, time, status)


def _state_with_invented_actor(source: str, draft: _BoundClaim) -> bool:
    if draft.actor != "self" or draft.status != "affirmed":
        return False
    state = _STATE.fullmatch(source)
    if state is None:
        return False
    target, verb, item = state.group("target", "verb", "object")
    # Only an explicit causative assignment of the same object and state.
    # The target may repeat a previously named whole via the possessive 的.
    assignment = re.fullmatch(
        rf"(?:用|把){re.escape(item)}{re.escape(verb)}(?P<link>住|好|在|到|上)?了?(?P<target>.+)",
        draft.action,
    )
    if assignment is None:
        return False
    destination = assignment.group("target")
    if assignment.group("link") == "上" and target.endswith("上"):
        destination += "上"
    return destination == target or destination.endswith("的" + target)


_BENEFICIARY_BA_JOINT_MARKERS = tuple(token for token in _JOINT_START if len(token) >= 2)


def _beneficiary_ba_claim(part: str) -> _BoundClaim | None:
    """Parse an explicit 'other did 把... for me' clause by reusing _claim."""
    if part.count("替我") != 1:
        return None
    before, _, after = part.partition("替我")
    if not before or not after.startswith("把") or before.endswith(("也", "只")):
        return None
    head = _claim(before + "做了", allow_implicit=False)
    if (
        head is None
        or head.actor != "other"
        or head.status != "affirmed"
        or head.action != "做了"
    ):
        return None
    tail = _claim(after, allow_implicit=True)
    if (
        tail is None
        or tail.actor is not None
        or tail.time
        or tail.status != "affirmed"
        or not tail.action.startswith("把")
        or any(marker in tail.action for marker in _BENEFICIARY_BA_JOINT_MARKERS)
    ):
        return None
    return _BoundClaim(head.actor, tail.action, head.time, "affirmed")


def _ba_vo_only_match(left: _BoundClaim, right: _BoundClaim) -> bool:
    left_forms = _canonical_action_variants(left.action)
    right_forms = _canonical_action_variants(right.action)
    return any(
        _ba_matches_vo(a, b) or _ba_matches_vo(b, a)
        for a in left_forms
        for b in right_forms
    )


def _contains_action_variant(text: str, forms: set[str]) -> bool:
    """Detect a literal or 把/VO counterpart occurrence for local-veto abstention."""
    for form in forms:
        if len(form) < 2:
            continue
        if form in text:
            return True
        if form.startswith("把"):
            size = len(form) - 1
            if size < 2:
                continue
            for idx in range(len(text) - size + 1):
                if _ba_matches_vo(form, text[idx:idx + size]):
                    return True
            for idx in range(len(text) - size):
                span = text[idx:idx + size + 1]
                if span.count("了") == 1 and any(
                    _ba_matches_vo(form, variant) for variant in _action_variants(span)
                ):
                    return True
        else:
            size = len(form)
            idx = text.find("把")
            while idx != -1 and idx + size + 1 <= len(text):
                if _ba_matches_vo(text[idx:idx + size + 1], form):
                    return True
                idx = text.find("把", idx + 1)
    return False


def _same_action(left: _BoundClaim, right: _BoundClaim) -> bool:
    left_forms = _canonical_action_variants(left.action)
    right_forms = _canonical_action_variants(right.action)
    if left_forms & right_forms:
        return True
    return any(
        _ba_matches_vo(a, b) or _ba_matches_vo(b, a)
        for a in left_forms
        for b in right_forms
    )


def _corrected_attribution(text: str, draft: _BoundClaim) -> tuple[str, str] | None:
    if any(mark in text for mark in _QUOTE_MARKS):
        return None
    parts = [part.strip() for part in _CLAUSE_SPLIT.split(text) if part.strip()]
    actors = set()
    for cue, following in zip(parts, parts[1:]):
        if not _ACTOR_REPAIR_CUE.fullmatch(cue):
            continue
        repair = _ACTOR_REPAIR.fullmatch(following)
        if repair and len(repair.group("action")) >= 2 and any(
            repair.group("action") in variant for variant in _action_variants(draft.action)
        ):
            actors.add(("self" if repair.group("actor") == "我" else "other", repair.group("action")))
    return next(iter(actors)) if len(actors) == 1 else None


def _conditional_claim(
    clause: str,
    *,
    in_condition: bool,
    cond_time: str,
) -> _BoundClaim | None:
    if not clause or any(mark in clause for mark in _QUOTE_MARKS):
        return None
    if not in_condition:
        match = _SINGLE_CONDITIONAL.fullmatch(clause)
        if match is None:
            return None
        cond, rest = match.group("cond", "rest")
        time_match = _TIME_START.match(cond)
        time = time_match.group() if time_match else ""
        actor_match = _TRAILING_ACTOR.search(cond)
        actor = None
        if actor_match is not None:
            actor = "self" if actor_match.group("actor") == "我" else "other"
        if (
            len(rest) < 2
            or rest.startswith(_JOINT_START)
            or rest.startswith(_UNCERTAIN_START)
            or rest.startswith(("不", "没", "未", "非"))
        ):
            return None
        return _BoundClaim(actor, rest, time, "conditional")
    rest = clause
    if rest.startswith("那么"):
        rest = rest[2:]
    elif rest.startswith("那"):
        rest = rest[1:]
    time = ""
    prefix = _TIME_START.match(rest)
    if prefix:
        time, rest = prefix.group(), rest[prefix.end():]
    actor = None
    subject = _ACTOR_START.match(rest)
    if subject:
        actor = "self" if subject.group() == "我" else "other"
        rest = rest[subject.end():]
        prefix = _TIME_START.match(rest)
        if prefix:
            time += prefix.group()
            rest = rest[prefix.end():]
    if not rest.startswith("就"):
        return None
    rest = rest[1:]
    if (
        len(rest) < 2
        or rest.startswith(_JOINT_START)
        or rest.startswith(_UNCERTAIN_START)
        or rest.startswith(("不", "没", "未", "非"))
    ):
        return None
    return _BoundClaim(actor, rest, time or cond_time, "conditional")


def _extract_direct_other_quotes(text: str) -> tuple[list[str], str]:
    quotes: list[str] = []
    pieces: list[str] = []
    cursor = 0
    for match in _DIRECT_OTHER_QUOTE.finditer(text):
        open_mark, quote, close_mark = match.group("open", "quote", "close")
        if _QUOTE_PAIR_MAP.get(open_mark) != close_mark:
            continue
        pieces.append(text[cursor:match.start()])
        pieces.append("。")
        quotes.append(quote)
        cursor = match.end()
    pieces.append(text[cursor:])
    return quotes, "".join(pieces)


def _can_retire_by_adjacent_correction(
    source_turn_text: str | None,
    draft: _BoundClaim,
    adjacent: tuple[str, str],
) -> bool:
    """Verify uniqueness, explicit actor, and declarative scope in the full turn."""
    if not source_turn_text:
        return False
    target_actor, action_token = adjacent
    if target_actor == draft.actor or draft.actor is None:
        return False
    if any(mark in source_turn_text for mark in _QUOTE_MARKS):
        return False
    if "?" in source_turn_text or "？" in source_turn_text:
        return False
    sentences = [
        segment.strip()
        for segment in _SENTENCE_SPLIT.split(source_turn_text)
        if segment.strip()
    ]
    matched_source: _BoundClaim | None = None
    total_hits = 0
    for sentence in sentences:
        clauses = [part.strip() for part in _COMMA_SPLIT.split(sentence) if part.strip()]
        in_condition = False
        for clause in clauses:
            if _CONDITIONAL_LEAD.match(clause):
                in_condition = True
            elif _CONDITION_BREAK.match(clause):
                in_condition = False
            clause_hits = clause.count(action_token)
            parsed = _claim(clause, allow_implicit=False)
            variant_hit = parsed is not None and any(
                action_token in variant for variant in _action_variants(parsed.action)
            )
            if clause_hits == 0 and not variant_hit:
                continue
            total_hits += max(clause_hits, 1)
            if total_hits > 1:
                return False
            if in_condition or parsed is None:
                return False
            if parsed.actor is None or parsed.actor != draft.actor:
                return False
            if parsed.status != draft.status:
                return False
            if parsed.time and draft.time and parsed.time != draft.time:
                return False
            if not _same_action(parsed, draft):
                return False
            matched_source = parsed
    return total_hits == 1 and matched_source is not None


_CL_UNIT = r"(?:个|位|些|种|样|本|件|张|条|根|支|把|块|份|双|只|台|套|组|幅|封|篇|页|座|辆|架|间|笔|项|瓶|盒|袋|箱|包|趟|批|班)"
_DEM_CL_RE = re.compile(rf"[这那](?:一)?{_CL_UNIT}(?!的)")
_YI_CL_RE = re.compile(rf"(?<![这那第唯])一{_CL_UNIT}(?!的)")
_OTHER_DEM_CONFLICT = re.compile(r"另一|别的|其他|其余")
_KINSHIP_RE = re.compile(_KINSHIP)
_PASSIVE_BAD_FOLLOW = ("子", "单", "套", "窝", "褥", "面", "芯", "告", "动", "人", "谁", "大家", "别人", "对方", "他们", "她们", "我们", "你们", "某", "不", "没", "未", "别", "可能", "也许", "应该", "大概", "或许")
_PASSIVE_BAD_PATIENT = ("没", "没有", "不", "未", "别", "差点", "差点儿", "险些", "想", "打算", "准备", "可能", "也许", "好像", "似乎", "应该", "大概", "或许")
_PASSIVE_PATIENT = r"(?:(?:[这那]一?|一)把)?[^，,。；;！？!?\s把将被]{1,24}?"
_PASSIVE_SOURCE_RE = re.compile(rf"^(?P<time>{_TIME_EXPR})?(?P<patient>{_PASSIVE_PATIENT})被(?P<pred>[^，,。；;！？!?\s]{{2,24}})$")
_PASSIVE_DRAFT_RE = re.compile(rf"^(?P<time>{_TIME_EXPR})?(?P<patient>{_PASSIVE_PATIENT})被(?P<actor>我(?:的)?{_KINSHIP}|(?:这[位个]|那[位个])?{_KINSHIP})(?P<pred>[^，,。；;！？!?\s]{{2,24}})$")
_PASSIVE_AMBIGUOUS_RE = re.compile(r"(?<!其)[他她]|谁|大家|别人|对方|他们|她们|我们|你们|家人|家里人|有人|没人|某[个位人]")


def _strip_single_pattern(text: str, pattern: re.Pattern[str], *, min_len: int) -> set[str]:
    forms: set[str] = set()
    for match in pattern.finditer(text):
        cand = text[:match.start()] + text[match.end():]
        if len(cand) >= min_len:
            forms.add(cand)
    return forms


def _same_action_dem(left: _BoundClaim, right: _BoundClaim, *, pattern: re.Pattern[str] = _DEM_CL_RE) -> bool:
    """Match two actions modulo one omitted demonstrative-classifier phrase."""
    l_base = _canonical_action_variants(left.action)
    r_base = _canonical_action_variants(right.action)
    l_ext = set(l_base)
    r_ext = set(r_base)
    for form in l_base:
        l_ext.update(_strip_single_pattern(form, pattern, min_len=4 if form.startswith("把") else 2))
    for form in r_base:
        r_ext.update(_strip_single_pattern(form, pattern, min_len=4 if form.startswith("把") else 2))
    if l_ext & r_ext:
        return True
    return any(_ba_matches_vo(a, b) or _ba_matches_vo(b, a) for a in l_ext for b in r_ext)


def _agentless_passive_conflict(
    texts: Sequence[str], primary: str, *, source_turn_text: str | None = None, next_user_text: str | None = None,
) -> bool:
    """Reject a unique agentless passive draft that invents an unmentioned kinship/other actor."""
    draft_parts = [p.strip() for p in _CLAUSE_SPLIT.split(primary) if p.strip()]
    if len(draft_parts) != 1 or primary.rstrip().endswith(("?", "？")):
        return False
    scope_text = "".join(texts) + (source_turn_text or "")
    if (
        any(m in scope_text for m in _QUOTE_MARKS) or "?" in scope_text or "？" in scope_text
        or _PASSIVE_AMBIGUOUS_RE.search(scope_text)
        or any(_ACTOR_REPAIR_CUE.fullmatch(p.strip()) for p in _CLAUSE_SPLIT.split(next_user_text or "") if p.strip())
    ):
        return False
    d_passive = _PASSIVE_DRAFT_RE.fullmatch(draft_parts[0])
    d_active = None
    if d_passive is not None:
        d_time, d_patient, d_actor, d_pred = d_passive.group("time") or "", d_passive.group("patient"), d_passive.group("actor"), d_passive.group("pred")
        if d_patient.startswith(_UNCERTAIN_START) or d_patient.endswith(_PASSIVE_BAD_PATIENT) or d_pred.startswith(_UNCERTAIN_START):
            return False
    else:
        d_active = _claim(draft_parts[0], allow_implicit=False)
        if d_active is None or d_active.actor != "other" or d_active.status != "affirmed":
            return False
        m_act = _ACTOR_START.match(_TIME_START.sub("", draft_parts[0]))
        d_actor = m_act.group(0) if m_act is not None else ""
        if not d_actor or not _KINSHIP_RE.search(d_actor):
            return False
        d_time, d_patient, d_pred = d_active.time, "", ""
    source_kins = {_meaning_canonical_target(m.group(0)) for m in _KINSHIP_RE.finditer(scope_text)}
    if _meaning_canonical_target(d_actor) in source_kins:
        return False
    dem_safe = not _OTHER_DEM_CONFLICT.search(scope_text)
    hits = 0
    for text in texts:
        for sentence in (s.strip() for s in _SENTENCE_SPLIT_WITH_END.findall(text) if s.strip()):
            if sentence.endswith(("?", "？")) or any(m in sentence for m in ("如果", "假如", "要是", "万一", "即使", "虽然", "尽管", "可能", "也许", "好像", "似乎", "听说", "据说")):
                continue
            parts = [p.strip() for p in _COMMA_SPLIT.split(sentence.rstrip("。！？；;!?").strip()) if p.strip()]
            in_cond = False
            sent_time = ""
            for part in parts:
                if _CONDITION_BREAK.match(part):
                    in_cond = False
                if _CONDITIONAL_LEAD.match(part):
                    in_cond = True
                    continue
                if in_cond or part.startswith(_UNCERTAIN_START) or part.startswith(_JOINT_START):
                    continue
                tm = _TIME_START.fullmatch(part)
                if tm:
                    sent_time = tm.group(0)
                    continue
                sm = _PASSIVE_SOURCE_RE.fullmatch(part)
                if sm is None:
                    continue
                s_time, s_patient, s_pred = sm.group("time") or sent_time, sm.group("patient"), sm.group("pred")
                if (
                    s_patient.startswith(_UNCERTAIN_START) or s_patient.endswith(_PASSIVE_BAD_PATIENT)
                    or s_pred.startswith(_PASSIVE_BAD_FOLLOW) or s_pred.startswith(_UNCERTAIN_START)
                    or _ACTOR_START.match(s_pred) is not None
                ):
                    continue
                if s_time and d_time and s_time != d_time:
                    continue
                s_pats = {s_patient} | (_strip_single_pattern(s_patient, _DEM_CL_RE, min_len=1) if dem_safe else set())
                s_preds = _canonical_action_variants(s_pred)
                matched = False
                if d_passive is not None:
                    d_pats = {d_patient} | (_strip_single_pattern(d_patient, _DEM_CL_RE, min_len=1) if dem_safe else set())
                    matched = bool((s_pats & d_pats) and (s_preds & _canonical_action_variants(d_pred)))
                elif d_active is not None:
                    for form in _canonical_action_variants(d_active.action):
                        for pat in s_pats:
                            if form.startswith("把" + pat) and form[1 + len(pat):] in s_preds:
                                matched = True
                            elif not form.startswith("把") and form.endswith(pat) and form[:-len(pat)] in s_preds:
                                matched = True
                if matched:
                    hits += 1
                    if hits > 1:
                        return False
    return hits == 1


_BG_SHI_BLOCK_PREV = frozenset("当暂临平有同小及随准按延限定历耗实此那这何几")
_BG_BAD_WORDS = _UNCERTAIN_START + ("似乎", "不", "没", "未")
_FRONTED_OBJ_BAD_END = ("的", "得", "地", "和", "与", "同", "跟", "帮", "让", "替", "给", "被", "对", "向", "朝", "了", "着", "过")
_ALMOST_NEG_MARKERS = dict(_ASPECT_MARKERS)["almostNegative"]
_FRONTED_ALMOST_NEG_RE = re.compile(
    rf"^(?P<obj>{_PASSIVE_PATIENT})"
    rf"(?P<actor>我(?:的)?{_KINSHIP}|(?:这[位个]|那[位个])?{_KINSHIP}|(?<![自我忘])我|(?<![其吉])他|她)"
    rf"(?:{'|'.join(_ALMOST_NEG_MARKERS)})(?P<verb>[^，,。；;！？!?\s]{{1,24}})$"
)
_NEG_CLAUSE_LEAD = re.compile(r"^(?:但|但是|不过|可是)?(?:其实|实际上|事实上)")


def _strip_time_prefix(text: str) -> tuple[str, str]:
    tm = _TIME_START.match(text)
    time, rest = (tm.group(), text[tm.end():]) if tm else ("", text)
    rm = _RECENT_TIME_RE.match(rest)
    return (time + rm.group(), rest[rm.end():]) if rm else (time, rest)


def _split_bg_head(text: str) -> tuple[str, str | None, str] | None:
    if not text or any(mark in text for mark in _QUOTE_MARKS) or text.startswith(_UNCERTAIN_START):
        return None
    time, text = _strip_time_prefix(text)
    am = _ACTOR_START.match(text)
    bg_actor = ("self" if am.group() == "我" else "other") if am else None
    if am:
        extra, text = _strip_time_prefix(text[am.end():])
        time += extra
    if not text or text[-1] in _BG_SHI_BLOCK_PREV or _CONDITIONAL_LEAD.match(text) or any(bad in text for bad in _BG_BAD_WORDS):
        return None
    return time, bg_actor, text


def _merge_bg_pair(left: str, right: str, *, require_no_core_time: bool = False) -> tuple[str, _BoundClaim] | None:
    head = _split_bg_head(left)
    if head is None or len(right) < 2:
        return None
    time, bg_actor, bg = head
    core = _claim(right, allow_implicit=(bg_actor is not None))
    if core is None or (require_no_core_time and core.time) or (bg_actor is not None and core.actor is not None and core.actor != bg_actor):
        return None
    actor = bg_actor if bg_actor is not None else core.actor
    return (bg, _BoundClaim(actor, core.action, time + core.time, core.status)) if actor is not None else None


def _split_time_bg_clause(clause: str) -> tuple[str, _BoundClaim] | None:
    if not clause or any(mark in clause for mark in _QUOTE_MARKS) or clause.startswith(_UNCERTAIN_START):
        return None
    left, sep, right = clause.partition("时")
    return _merge_bg_pair(left, right) if sep and left else None


def _bg_compatible(source_bg: str, draft_bg: str) -> bool:
    return source_bg == draft_bg or (len(draft_bg) >= 2 and draft_bg in source_bg)


def _parse_fronted_almost_neg(clause: str, *, inherited_time: str = "") -> tuple[str, _BoundClaim] | None:
    if not clause or any(mark in clause for mark in _QUOTE_MARKS) or clause.startswith(_UNCERTAIN_START):
        return None
    lead_time, clause = _strip_time_prefix(clause)
    time = lead_time or inherited_time
    match = _FRONTED_ALMOST_NEG_RE.fullmatch(clause)
    if match is None:
        return None
    obj, actor_text, verb = match.group("obj", "actor", "verb")
    if (
        len(obj) < 2 or obj.startswith(_UNCERTAIN_START) or obj.startswith(_JOINT_START)
        or obj.endswith(_FRONTED_OBJ_BAD_END) or _ACTOR_START.match(obj) is not None
        or any(bad in obj for bad in _BG_BAD_WORDS) or any(ch in obj for ch in ("了", "着", "过"))
        or verb in ("了", "着", "过", "的", "得", "地", "去", "来", "上", "下")
        or verb.startswith(("不", "没", "未", "非", "别", "把")) or verb.startswith(_UNCERTAIN_START)
    ):
        return None
    return verb, _BoundClaim("self" if actor_text == "我" else "other", verb + obj, time, "almostNegative")


def _fronted_has_confirmed_completion(
    follow_parts: Sequence[str], verb: str, fronted_claim: _BoundClaim, draft: _BoundClaim, *, dem_safe: bool,
) -> bool:
    verb_claim = _BoundClaim(draft.actor, verb, draft.time, "affirmed")
    verb_stem = verb[:-1] if verb.endswith("了") and len(verb) >= 2 else verb
    neg_tokens = (f"没{verb_stem}", f"没有{verb_stem}", f"未{verb_stem}", f"没能{verb_stem}", f"没有能{verb_stem}")
    confirmed = follow_in_cond = False
    for fpart in follow_parts:
        if _CONDITION_BREAK.match(fpart):
            follow_in_cond = False
        if _CONDITIONAL_LEAD.match(fpart):
            follow_in_cond = True
            continue
        if follow_in_cond or fpart.startswith(_UNCERTAIN_START):
            continue
        if any(token in fpart for token in neg_tokens):
            return False
        # Fronted object, actor, action and time already match the negative
        # draft. A deadline plus actual boarding can settle an elliptical verb.
        if (verb_stem == "赶上" and re.search(r"飞机|航班|班机|列车|火车|高铁|动车|班车", fronted_claim.action)
                and re.fullmatch(r"(?:最后|最终|幸好|还好|总算)(?:我)?在(?:登机口|车门|舱门|检票口)"
                                 r"(?:关闭|关上)前(?:跑进|挤上|登上|上|进)(?:去|来|车|飞机)?了", fpart)):
            confirmed = True
            continue
        fclaim = _claim(_NEG_CLAUSE_LEAD.sub("", fpart), allow_implicit=True)
        if fclaim is None or (fclaim.time and draft.time and fclaim.time != draft.time) or (fclaim.actor is not None and fclaim.actor != draft.actor):
            continue
        f_act_match = (
            _same_action(fclaim, verb_claim) or _same_action(fclaim, fronted_claim) or _same_action(fclaim, draft)
            or (dem_safe and (_same_action_dem(fclaim, fronted_claim) or _same_action_dem(fclaim, draft)))
        )
        if not f_act_match:
            if fclaim.status == "negative" and fclaim.action.startswith("能") and _same_action(
                _BoundClaim(fclaim.actor, fclaim.action[1:], fclaim.time, fclaim.status), verb_claim
            ):
                return False
            continue
        if fclaim.status == "negative":
            return False
        if fclaim.status == "affirmed":
            confirmed = True
    return confirmed


_NAMED_PREFERENCE = re.compile(r"我的([\u4e00-\u9fff]{2,16})偏好(?:仍然|依然|还|仍)?(?:是|为)([^，。！？；\n]+)[。！]?")


def _preference_scope_conflict(
    texts: Sequence[str], primary: str, memory: Mapping[str, Any],
) -> bool:
    """Veto a one-character label substitution only for the same explicit preference and object."""
    target = memory.get("object")
    claim = _NAMED_PREFERENCE.fullmatch(primary.strip())
    if target is None and claim:
        # A nullable object is not a licence to infer one: the same literal
        # complement must occur in the claim and every cited sentence.
        target = claim[2]
    if memory.get("factType") != "preference" or not texts or not isinstance(target, str) or not target:
        return False
    scopes = set()
    for text in texts:
        bound = _NAMED_PREFERENCE.fullmatch(text.strip())
        if not bound or bound[2] != target:
            return False
        scopes.add(bound[1])
    if len(scopes) != 1:
        return False
    original = scopes.pop()
    qualifiers = memory.get("qualifiers")
    scenario = qualifiers.get("scenario") if isinstance(qualifiers, Mapping) else None
    label = claim[1] if claim and claim[2] == target else None
    return any(
        isinstance(value, str) and len(value) == len(original)
        and sum(a != b for a, b in zip(value, original)) == 1
        for value in (label, scenario)
    )


def _has_bound_conflict(
    texts: Sequence[str],
    primary: str,
    *,
    next_user_text: str | None = None,
    source_turn_text: str | None = None,
) -> bool:
    """Reject a provable contradiction only if no selected bound source supports it.

    The complete claim must remain atomic. An ambiguous or compatible occurrence
    vetoes isolation. Other actors can legitimately perform the same action.
    """
    draft_parts = [part.strip() for part in _CLAUSE_SPLIT.split(primary) if part.strip()]
    if len(draft_parts) != 1 or primary.rstrip().endswith(("?", "？")):
        return False
    draft_bg: str | None = None
    draft = _claim(draft_parts[0], allow_implicit=False)
    strict_ba_only = False
    if draft is None:
        candidate = _claim(draft_parts[0], allow_implicit=False, allow_dui_verb=True)
        if candidate is not None and candidate.action.startswith("对"):
            draft = candidate
            strict_ba_only = True
        else:
            bg_draft = _split_time_bg_clause(draft_parts[0])
            if bg_draft is None or bg_draft[1].status != "affirmed":
                return _agentless_passive_conflict(texts, primary, source_turn_text=source_turn_text, next_user_text=next_user_text)
            draft_bg, draft = bg_draft
    # A later bound correction may omit the repeated object. Treat it as a
    # veto to rejection, not as an authority to create a new draft.
    corrections = [repair for text in texts if (repair := _corrected_attribution(text, draft)) is not None]
    if any(actor == draft.actor for actor, _ in corrections):
        return False
    adjacent = _corrected_attribution(next_user_text, draft) if next_user_text is not None else None
    dem_safe = not strict_ba_only and not _OTHER_DEM_CONFLICT.search("".join(texts) + (source_turn_text or ""))
    contradiction = False
    draft_forms = _canonical_action_variants(draft.action)
    for text in texts:
        quotes, remainder = _extract_direct_other_quotes(text)
        for quote in quotes:
            if any(mark in quote for mark in _QUOTE_MARKS) or quote.rstrip().endswith(("?", "？")):
                if _contains_action_variant(quote, draft_forms):
                    return False
                continue
            qparts = [part.strip() for part in _CLAUSE_SPLIT.split(quote) if part.strip()]
            for qpart in qparts:
                if _REPAIR_ONLY.fullmatch(qpart) or _ACTOR_REPAIR_CUE.fullmatch(qpart):
                    if _contains_action_variant(qpart, draft_forms):
                        return False
                    continue
                qsource = _claim(qpart, allow_implicit=False)
                if qsource is None or not (
                    _ba_vo_only_match(qsource, draft) if strict_ba_only
                    else (_same_action(qsource, draft) or (dem_safe and _same_action_dem(qsource, draft)))
                ):
                    if _contains_action_variant(qpart, draft_forms):
                        return False
                    continue
                if qsource.time and draft.time and qsource.time != draft.time:
                    continue
                qactor = "other" if qsource.actor == "self" else qsource.actor
                if qsource.actor == "self" and draft.actor == "self" and qsource.status == draft.status:
                    contradiction = True
                    continue
                if qactor == draft.actor and qsource.status == draft.status:
                    return False
                if _contains_action_variant(qpart, draft_forms):
                    return False
        # Unattributed quotation and question scope are not resolved by local grammar.
        if any(mark in remainder for mark in _QUOTE_MARKS):
            if _contains_action_variant(remainder, draft_forms):
                return False
            continue
        if remainder.rstrip().endswith(("?", "？")):
            if _contains_action_variant(remainder, draft_forms):
                return False
            continue
        sentences = [segment.strip() for segment in _SENTENCE_SPLIT_WITH_END.findall(remainder) if segment.strip()]
        for sentence in sentences:
            if sentence.endswith(("?", "？")):
                if _contains_action_variant(sentence, draft_forms):
                    return False
                continue
            body = sentence.rstrip("。！？；;!?").strip()
            parts = [part.strip() for part in _COMMA_SPLIT.split(body) if part.strip()]
            in_condition = False
            cond_time = ""
            consumed_idx = -1
            for index, part in enumerate(parts):
                if index == consumed_idx:
                    continue
                if not strict_ba_only and draft_bg is None and _state_with_invented_actor(part, draft):
                    contradiction = True
                    continue
                if _CONDITION_BREAK.match(part):
                    in_condition = False
                    cond_time = ""
                conditional_source = _conditional_claim(part, in_condition=in_condition, cond_time=cond_time)
                if _CONDITIONAL_LEAD.match(part):
                    in_condition = True
                    cond_lead_body = _CONDITIONAL_LEAD.sub("", part, count=1)
                    time_match = _TIME_START.match(cond_lead_body)
                    cond_time = time_match.group() if time_match else ""
                bg_pair = None if (strict_ba_only or in_condition) else _split_time_bg_clause(part)
                nxt = parts[index + 1] if index + 1 < len(parts) else ""
                nxt_ok = bool(nxt) and not _CONDITIONAL_LEAD.match(nxt) and not nxt.startswith(_UNCERTAIN_START)
                if bg_pair is None and not strict_ba_only and not in_condition and nxt_ok and part.endswith("时"):
                    bg_pair = _merge_bg_pair(part[:-1], nxt, require_no_core_time=True)
                    if bg_pair is not None:
                        consumed_idx = index + 1
                fronted = None
                if bg_pair is None and not strict_ba_only and not in_condition and draft.status == "negative":
                    prev_tm = _TIME_START.fullmatch(parts[index - 1]) if index > 0 else None
                    prev_time = prev_tm.group() if prev_tm else ""
                    fronted = _parse_fronted_almost_neg(part, inherited_time=prev_time)
                    if fronted is None and nxt_ok:
                        nxt_actor = _ACTOR_START.match(nxt)
                        if nxt_actor and nxt[nxt_actor.end():].startswith(_ALMOST_NEG_MARKERS):
                            fronted = _parse_fronted_almost_neg(part + nxt, inherited_time=prev_time)
                            if fronted is not None:
                                consumed_idx = index + 1
                source_bg = bg_pair[0] if bg_pair is not None else None
                if fronted is not None:
                    source = fronted[1]
                elif bg_pair is not None:
                    source = bg_pair[1]
                else:
                    source = conditional_source if conditional_source is not None else _claim(part, allow_implicit=True)
                if (
                    source is None
                    and not in_condition
                    and draft.actor == "self"
                    and draft.status == "affirmed"
                    and not (adjacent is not None and adjacent[0] == draft.actor)
                ):
                    source = _beneficiary_ba_claim(part)
                if source is not None and source.time and draft.time and source.time != draft.time:
                    continue
                if source is not None and not strict_ba_only and dem_safe and not _same_action(source, draft) and not _same_action_dem(source, draft) and _same_action_dem(source, draft, pattern=_YI_CL_RE):
                    return False
                _neg_action = source.action[1:] if source is not None and source.status == "negative" and source.action.startswith("能") else (source.action if source is not None else "")
                if (
                    source is not None and draft.status == "negative" and source.status == "negative"
                    and source.actor in (None, draft.actor) and len(_neg_action) >= 2
                    and (draft.action.startswith(_neg_action) or (draft.action.startswith("把") and draft.action.endswith(_neg_action)))
                ):
                    return False
                if source is None or not (
                    _ba_vo_only_match(source, draft) if strict_ba_only
                    else (_same_action(source, draft) or (dem_safe and _same_action_dem(source, draft)))
                ):
                    # An unparsed exact occurrence could independently support
                    # the claim. It is not evidence of a contradiction.
                    if _contains_action_variant(part, draft_forms):
                        return False
                    continue
                if source.time and draft.time and source.time != draft.time:
                    continue
                if draft_bg is not None and source.status != draft.status and (source_bg is None or not _bg_compatible(source_bg, draft_bg)):
                    continue
                if source.status == "conditional":
                    if draft.status == "affirmed" and (
                        source.actor == draft.actor or (source.actor is None and draft.actor == "self")
                    ):
                        contradiction = True
                        continue
                    return False
                if source.actor is not None and draft.actor is not None and source.actor != draft.actor:
                    contradiction = True
                    continue
                if source.status == draft.status:
                    if (
                        not strict_ba_only
                        and draft_bg is None
                        and adjacent is not None
                        and source.actor == draft.actor
                        and adjacent[0] != draft.actor
                        and len(texts) == 1
                        and _can_retire_by_adjacent_correction(source_turn_text, draft, adjacent)
                    ):
                        # The draft repeats an earlier action that is unique,
                        # explicitly attributed, and declarative in the full
                        # source turn, and the next user turn reassigns it.
                        contradiction = True
                        continue
                    return False
                if fronted is not None:
                    start_follow = consumed_idx + 1 if consumed_idx == index + 1 else index + 1
                    if source.status == "almostNegative" and draft.status == "negative" and _fronted_has_confirmed_completion(
                        parts[start_follow:], fronted[0], fronted[1], draft, dem_safe=dem_safe
                    ):
                        contradiction = True
                    continue
                if source.status == "intended":
                    if draft.status == "affirmed" and index + 1 < len(parts) and _ABORT_OUTCOME.fullmatch(parts[index + 1]):
                        contradiction = True
                    else:
                        return False
                elif (source.status in {"negative", "almost"} and draft.status == "affirmed") or (
                    source.status in {"affirmed", "almostNegative"} and draft.status == "negative"
                ):
                    contradiction = True
                else:
                    return False
    if not contradiction and not strict_ba_only and draft.actor == "other" and draft.status == "affirmed":
        return _agentless_passive_conflict(texts, primary, source_turn_text=source_turn_text, next_user_text=next_user_text)
    return contradiction


def truncated_other_speech(content, evidence, owner_texts: Mapping[int, str]) -> bool:
    """Veto a speaker swap at publication, without adding to the selected proof."""
    if len(evidence) != 1 or content.get("memoryKind") != "experience":
        return False
    ref = evidence[0]
    text = owner_texts.get(ref["turnIndex"])
    if (not text or text[-1] not in _QUOTE_CLOSERS or ref["start"] != 0
            or ref["end"] != len(text) - 1 or ref["text"] != text[:-1]):
        return False
    quote = _DIRECT_OTHER_QUOTE.fullmatch(text)
    claim = content.get("summary")
    return bool(
        quote and _QUOTE_PAIR_MAP[quote["open"]] == quote["close"]
        and isinstance(claim, str) and claim.startswith("我")
        and quote["quote"].endswith("。")
        and quote["quote"].removesuffix("。") == claim.removesuffix("。")
        and _has_bound_conflict([text], claim)
    )


def _reconstruct_quote_boundary_texts(
    fragments: Sequence[Mapping[str, Any]],
    user_texts: Mapping[int, str],
) -> list[str]:
    texts = [str(fragment["text"]) for fragment in fragments]
    if len(fragments) != 2:
        return texts
    first, second = fragments
    turn_index = first["turnIndex"]
    turn_text = user_texts.get(turn_index)
    if (
        turn_text is None
        or second["turnIndex"] != turn_index
        or first["turnOrdinal"] != second["turnOrdinal"]
        or first["start"] != 0
        or first["end"] != second["start"]
        or second["end"] != len(turn_text)
        or texts[0] + texts[1] != turn_text
    ):
        return texts
    if not (
        any(mark in _QUOTE_PAIR_MAP for mark in texts[0])
        and any(mark in _QUOTE_CLOSERS for mark in texts[1])
    ):
        return texts
    return [texts[0] + texts[1]]

_MEANING_TARGET = rf"(?:我的?|这[位个]|那[位个])?(?:{_KINSHIP}|外甥女?|侄[子女]|外?孙[子女]|姥[姥爷]|邻居|室友)"
_MEANING_TARGET_RE = re.compile(_MEANING_TARGET)
_MEANING_PRONOUN_RE = re.compile(r"(?<!其)[他她](?![们人])")
_MEANING_DIR = r"(?P<dir>过|上|进|下|出|回)(?:去|来)"
_MEANING_FOLLOW_INTENT = re.compile(
    rf"^(?:我)?(?:本来|原本|原先|起初|一度)?[真挺很还也]?(?:打算|准备|想要|想)(?:再|也)?"
    rf"跟(?:着)?(?:[他她]|{_MEANING_TARGET})?{_MEANING_DIR}"
    rf"(?:看看|看一下|看一眼|瞧瞧|看|一趟|一下|陪[他她]|帮[他她]|帮忙|坐一?会儿?|待一?会儿?)?的?$"
)
_MEANING_ABORT = re.compile(
    rf"^(?:到最后|最后|最终|终究|后来|想了?想|犹豫了?一下|权衡了?一下)?(?:我)?(?:还是|终究|最终|最后|就|却|也)?"
    rf"(?:(?:忍住了?|克制住了?|打消了?(?:这个)?念头|放弃了?|作罢了?|算了|止步了?)(?:没(?:有)?(?:跟(?:着)?(?:过|上|进|下|出|回)(?:去|来)|去|上去|进去|下去|过去)成?)?"
    rf"|没(?:有)?(?:敢)?(?:跟(?:着)?(?:过|上|进|下|出|回)(?:去|来)|追(?:上去|过去|进去|下去)?|去|上去|进去|下去|过去|做|实行|走|同行|动身)成?)$"
)
_MEANING_FOLLOW_OTHER = re.compile(rf"跟(?:着|随|了?(?:(?:过|上|进|下|出|回)(?:去|来)|[到上进下回走]))|追(?:着|随|了?(?:(?:过|上|进|下|出|回)(?:去|来)|[到上进下回走]))|同行|随行")
_MEANING_AFTER_MOTION = re.compile(rf"(?:{_MEANING_FOLLOW_OTHER.pattern}|陪(?:着|同|了?[他她]|{_MEANING_TARGET})|去了|到了|上楼|下楼|进屋|进了|进到|回到|回了|上去|下去|过去|进去|抵达|到达|赶到|走到|跑到)")
_MEANING_OBS_CLAUSE = re.compile(rf"^(?:我)?(?:看着|望着|目送|看见|看到|听着)(?:[他她]|{_MEANING_TARGET})")
_MEANING_NEG_END = re.compile(r"(?:没|没有|未|并未|从来没|根本没|忍住没|没敢|不敢|不愿|不想)$")
_MEANING_AMBIGUOUS_TURN = re.compile(
    rf"如果|假如|要是|万一|即使|就算|哪怕|要不是|据说|听说|台词|剧本|梦见|梦到|梦里|以为|可能|也许|好像|似乎"
    rf"|我们|咱们|他们|她们|它们|你们|大家|各位|两人|俩人|两个人|一起|一同|共同|各自|分别|都去|都跟|也都"
    rf"|兄弟|姐妹|父母|夫妻|母[女子]|父[女子]|爷孙|祖孙|叔侄|舅甥|姑侄|师徒|别人|其他人|另一[个位]|(?:同学|朋友|同事|孩子|亲戚)们"
    rf"|我[和与](?:[他她]|{_MEANING_TARGET})|我[跟同](?:[他她]|{_MEANING_TARGET})(?:一起|一同|都|也|去|到|回|上|下|进|出)"
)
_MEANING_DRAFT_ACCOMPANY = re.compile(
    rf"^我(?P<dtime>{_TIME_START.pattern[1:]})?(?:确实|最终|最后|后来|还是|已经|也|还|随后|接着|然后|之后)?跟着"
    rf"(?P<target>{_MEANING_TARGET}|[他她])(?:一起|一同)?(?P<rest>[^，,。；;！？!?]{{1,24}})$"
)
_MEANING_DRAFT_MOTION = re.compile(
    r"^(?:走|跑|追|赶|乘|坐|打车|骑车|开车|步行)?(?:"
    r"(?:上|下|进|出|回|过)(?:去|来|楼|屋|门|站|院|家)了?"
    r"|(?:抵达|到达|赶到|走到|跑到|走进|走上|走下|走过|走出|走回|跑进|跑上|跑下|跑过|跑回)了?[^，,。；;！？!?]{0,12}"
    r"|到了(?!时间|点|时候)[^，,。；;！？!?]{1,12}|去了(?!吧|吗)[^，,。；;！？!?]{1,12}"
    r"|(?:去(?![世过])|到(?!时候|时间|点)|进(?![步修食账])|回(?![话信复音答绝应忆头避]))[^的，,。；;！？!?]{1,12}了)$"
)
_MEANING_DRAFT_DIR_RE = re.compile(r"^(?:走|跑|追|赶)?(?P<dir>上|下|进|出|回|过)(?:去|来|楼|屋|门|站|院|家|到|了)")
_MEANING_DRAFT_BAD_MODS = ("没", "未", "不", "别", "差点", "险些", "本来", "原本", "原先", "想", "打算", "计划", "可能", "也许", "好像", "似乎", "如果", "假如", "吗", "吧", "呢")
_MEANING_DROPOFF_RE = re.compile(rf"送(?:[他她]|{_MEANING_TARGET})到([^，,。；;！？!?]{{1,12}})")
_MEANING_SRC_DEST_RE = re.compile(rf"(?:[他她]|{_MEANING_TARGET})去([^，,。；;！？!?]{{1,12}})")
_MEANING_DEST_RE = re.compile(r"(?:到达了?|抵达了?|赶到了?|到了|去了|进了|上了|下了|回了|走了|去|到|进|回)(.+?)(?:了)?$")
_MEANING_OTHER_LEAD_RE = re.compile(rf"^(?:后来|然后|接着)?(?:[他她]|{_MEANING_TARGET})")
_MEANING_SENT_RE = re.compile(r"[^。！？；;!?]+[。！？；;!?]?")


def _meaning_canonical_target(raw: str) -> str:
    text = re.sub(r"^(?:我的?|这[位个]|那[位个])", "", raw)
    return {"哥": "哥哥", "姐": "姐姐", "弟": "弟弟", "妹": "妹妹", "爸": "爸爸", "妈": "妈妈"}.get(text, text)


def _meaning_split_time(clause: str) -> tuple[str, str]:
    match = _TIME_START.match(clause)
    return (match.group(0), clause[match.end():]) if match else ("", clause)


_AF_P = r"(?:早上|早晨|上午|中午|下午|傍晚|晚上|夜里|夜间|深夜|凌晨|清晨)"
_AF_C = r"(?:\d{1,2}|[十二三四五六七八九][一二三四五六七八九十]|(?<![差早晚快慢好多少大小轻重长短高低近远再这那有等])一|[二三四五六七八九十])点(?:半|\d{1,2}分|钟)?"
_AF_T = rf"(?:{_AF_P}?{_AF_C}|{_AF_P})"
_AF_TIME_RE = re.compile(
    rf"(?:(?:大?前|昨|今|明|后|那|当)(?:天|晚|夜|早){_AF_T}?|(?:第二|次|隔|改)[天日]{_AF_T}?"
    rf"|(?:上个?|这个?|本|下个?)?(?:周|星期|礼拜)[一二三四五六日天末]{_AF_T}?"
    rf"|(?:\d{{4}}年)?(?:(?:\d{{1,2}}|[一二三四五六七八九十]{{1,2}})月)?(?:\d{{1,2}}|[一二三四五六七八九十]{{1,3}})(?:日|号(?!楼|门|线|室|馆|厅|口|位|车|窗|台|机|码|牌|桌)){_AF_T}?|{_AF_T}|刚才|刚刚|方才)"
)
_AF_SPLIT = re.compile(r"[。！？!?；;\n]+")
_AF_WITH, _AF_GO, _AF_ACTOR = r"(?:陪(?:同|伴|着)?|跟着?|带(?:着)?|和|跟|同|与)", r"(?:前往|赶往|赶去|赶到|抵达|到达|来到|去|到|赴)", r"(?<![他她它你问说想陪跟带替帮叫让催和与同])我"
_AF_SRC_RE = re.compile(rf"{_AF_ACTOR}[^，。！？；,.;!?]{{0,12}}?(?:本来|原本|原先|起初|起先|原|本)(?:就|是|还)?(?:打算|计划|准备|想要?|要|约好|说好)[^，。！？；,.;!?]{{0,12}}?{_AF_WITH}(?P<who>[^\s，。！？；、,.;!?]{{1,6}}?)(?:一起|一块儿?|一道|一同|顺便)?{_AF_GO}(?:一?趟|一?次)?(?P<dest>[^\s，。！？；、,.;!?]{{1,12}}?)(?=$|[，。！？；、,.;!?]|但是?|可是|却|结果|半路|半途|中途|途中|路上|因为|由于|无奈|可惜|没|未|了)")
_AF_CLM_RE = re.compile(rf"{_AF_ACTOR}[^，。！？；,.;!?]{{0,12}}?{_AF_WITH}(?P<who>[^\s，。！？；、,.;!?]{{1,6}}?)(?:一起|一块儿?|一道|一同|如期|顺利|按时|最终|终于|还是|也|已|已经|准时|成功|共同)*{_AF_GO}(?:了|过)?(?:一?趟|一?次)?(?P<dest>[^\s，。！？；、,.;!?]{{1,12}}?)(?=$|[，。！？；、,.;!?]|了|(?:的)?(?:路上|途中|半路|半途)|前|以前|之前|时)")
_AF_NO_ARR_RE = re.compile(r"(?<![去到他她它])(?<!对方)(?<!差点)(?<!险些)(?<!几乎)(?<!不是)(?<!并非)(?:并?没(?:有|能|法|办法|来得及)?|未(?:能|曾)?)(?:去成|到成|成行|赶到|赶去|赶上|到达|抵达|来到|到(?!期|位|手|齐|账|货|点|时|过)|去(?!过|处))")
_AF_BLOCK_RE = re.compile(r'如果|要是|假如|倘若|假设|万一|一旦|只要|除非|若是|若非|[“”"「」『』？?]|听说|据说|听人说|梦见|梦里|假装|传闻|吗|(?<![怎什那这多])么|是不是|难道|是否|能否|可否|有没有|去没去|到没到|为什么|为何|不确定|记不清|说不清|说不准|不记得|搞不清|不敢确定|不好说|没印象|忘了|也许|可能|大概|或许|似乎|好像')
_AF_STRONG_UNC_RE = re.compile(r"不确定|记不清|说不清|说不准|不记得|搞不清|不敢确定|不好说|没印象|到没到|去没去")
_AF_CORR_RE = re.compile(r"说错|记错|讲错|弄错|搞错|口误|改口|纠正|更正")
_AF_LATER_RE = re.compile(rf"(?:后来|之后|最后|最终|终于|总算|还是|仍然?|依旧|仍旧|绕道|绕路|改道|好在|幸好|还好|结果|其实|不过|但是?|但|不对|不是)[，,]?(?:我{_AF_WITH}[他她](?:确实|终于|还是|也)?|[^，。！？；,.;!?没未不改另转他她它]{{0,16}})(?:抵达|到达|赶到|来到|去了|到了|过去了|去成|到成|成行)(?:了|过)?(?P<dest>[^\s，。！？；、,.;!?]{{0,10}}?)(?=$|[，。！？；、,.;!?]|了|但|却|没)")
_AF_NEGATIVE_SUBJECT_RE = re.compile(
    r"(?:结果|后来|最后|却|但是?|所以)?我?"
    r"(?:(?:在?(?:半路|半途|中途|途中|路上))?(?:遇阻|受阻|被拦住|耽搁|折返|出(?:了)?状况)?"
    r"|在?(?:半路|半途|中途|途中|路上)(?:遇上|遇到|碰上|碰到|遭遇)(?:了)?[^，。！？；、,.;!?我你他她它]{1,18})"
)
_AF_CLM_BLOCK_RE = re.compile(r'没|未|不|无|取消|放弃|折返|返回|拦住|堵住|挡住|受阻|遇阻|本来|原本|打算|计划|准备|想要?|要|差点|险些|几乎|可能|也许|大概|或许|似乎|好像|如果|要是|假如|倘若|万一|[？?“”"「」『』]|吗|(?<![怎什那这多])么|是否|能否')
_AF_ANAPHORA = {"", "那边", "那里", "那儿", "这儿", "这里", "这边", "现场", "地方", "目的地"}


def _af_norm(kind: str, text: str) -> str:
    t = text.strip()
    if kind == "t":
        t = re.sub(r"夜里|夜间", "晚上", re.sub(r"早晨|清晨", "早上", re.sub(r"星期|礼拜", "周", t).replace("号", "日").replace("周天", "周日")))
        return re.sub(r"([昨今明])天早上", r"\1早", re.sub(r"([昨今明])(?:天晚上|夜)", r"\1晚", t))
    if kind == "w":
        return re.sub(r"^(?:这|那|一)(?:位|个|名)(?=.{2,})", "", re.sub(r"^我(?=.+)", "", t))
    p = t.rstrip("了")
    m = re.match(r"^(.{2,}?)(?:看|取|买|拿|领|办|借|还|接|送|吃|喝|逛)(?!街|店|馆|厅|铺|摊|城|市|场|区|楼|路|院|室|站)", p)
    return m.group(1) if m else p


def _af_has_aborted_follow_conflict(selected: str, full_turn: str, primary: str, next_user_text: str | None) -> bool:
    if not selected or not primary or _AF_BLOCK_RE.search(primary):
        return False
    cm = _AF_CLM_RE.search(primary)
    if not cm or re.match(r"(?:的)?(?:路上|途中|半路|半途|前|以前|之前|时)", primary[cm.end():]):
        return False
    cstart = max(primary.rfind(ch, 0, cm.start()) for ch in "，。！？；,.;!?") + 1
    if _AF_CLM_BLOCK_RE.search(primary[cstart:cm.start("dest")]) or _AF_NO_ARR_RE.search(primary[cm.end():]) or re.search(r"折返|返回|取消|放弃", primary[cm.end():]):
        return False
    ctimes = _AF_TIME_RE.findall(primary[:cm.start("who")])
    claim = (_af_norm("w", cm.group("who")), _af_norm("p", cm.group("dest")), _af_norm("t", ctimes[-1]) if ctimes else "")
    if not claim[2]:
        return False
    sents = [s.strip() for s in _AF_SPLIT.split(selected) if s.strip()]
    for idx, sent in enumerate(sents):
        sm = None if _AF_BLOCK_RE.search(sent) else _AF_SRC_RE.search(sent)
        if not sm or re.search(r"(?:说(?!好)|问|讲|转述|回复|告诉|提醒|提到)[:：，,\s]*$", _AF_TIME_RE.sub("", sent[:sm.start()])):
            continue
        stimes = _AF_TIME_RE.findall(sent[:sm.start("who")])
        src = (_af_norm("w", sm.group("who")), _af_norm("p", sm.group("dest")), _af_norm("t", stimes[-1]) if stimes else "")
        nm = _AF_NO_ARR_RE.search(sent[sm.end():]) if src == claim else None
        if not nm or re.search(r"(?:不是说|并不是|并没有|差点儿|差一点)", sent[sm.end() + max(0, nm.start() - 4):sm.end() + nm.start()]):
            continue
        negative_prefix = re.split(r"[，,、]", sent[sm.end():sm.end() + nm.start()])[-1].strip()
        if not _AF_NEGATIVE_SUBJECT_RE.fullmatch(negative_prefix):
            continue
        pos = full_turn.find(sent)
        chunks = [sent[sm.end() + nm.end():], *sents[idx + 1:], *(_AF_SPLIT.split(full_turn[pos + len(sent):]) if pos >= 0 else ()), *_AF_SPLIT.split(next_user_text or "")]
        retracted = any(
            _AF_CORR_RE.search(c)
            or (
                (not (kt := _AF_TIME_RE.findall(c)) or _af_norm("t", kt[-1]) == src[2])
                and (_AF_STRONG_UNC_RE.search(c) or ((lm := _AF_LATER_RE.search(c)) and _af_norm("p", lm.group("dest")) in (_AF_ANAPHORA | {src[1]})))
            )
            for c in chunks if c.strip()
        )
        if not retracted:
            return True
    return False


def _meaning_has_aborted_follow_conflict(
    selected: str, full_turn: str, primary: str, qualifiers: Any, *, next_user_text: str | None = None,
) -> bool:
    selected, full_turn, primary = selected.strip(), full_turn.strip(), primary.strip()
    if _af_has_aborted_follow_conflict(selected, full_turn, primary, next_user_text):
        return True
    if not selected or not full_turn or not primary or not re.fullmatch(r"[^。！？；;!?]+[。！？；;!?]?", selected):
        return False
    if (isinstance(qualifiers, Mapping) and qualifiers.get("polarity") == "negative") or any(m in primary for m in _QUOTE_MARKS) or primary.endswith(("?", "？")):
        return False
    draft_clauses = [p.strip() for p in _CLAUSE_SPLIT.split(primary) if p.strip()]
    if len(draft_clauses) != 1:
        return False
    draft_time, draft_text = _meaning_split_time(draft_clauses[0])
    if draft_text.startswith(_UNCERTAIN_START):
        return False
    draft_match = _MEANING_DRAFT_ACCOMPANY.fullmatch(draft_text)
    if not draft_match:
        return False
    draft_time = draft_time or (draft_match.group("dtime") or "")
    rest = draft_match.group("rest")
    if any(mod in rest for mod in _MEANING_DRAFT_BAD_MODS) or not _MEANING_DRAFT_MOTION.fullmatch(rest):
        return False
    if any(m in full_turn for m in _QUOTE_MARKS) or "?" in full_turn or "？" in full_turn or _MEANING_AMBIGUOUS_TURN.search(full_turn):
        return False
    named = {_meaning_canonical_target(m.group(0)) for m in _MEANING_TARGET_RE.finditer(full_turn)}
    pronouns = set(_MEANING_PRONOUN_RE.findall(full_turn))
    if len(named) > 1 or len(pronouns) > 1:
        return False
    draft_target = _meaning_canonical_target(draft_match.group("target"))
    if (pronouns != {draft_target}) if draft_target in {"他", "她"} else (draft_target not in named):
        return False
    sel_clauses = [p.strip() for p in _CLAUSE_SPLIT.split(selected) if p.strip()]
    intent_hits = []
    for i in range(len(sel_clauses) - 1):
        intent_time, intent_body = _meaning_split_time(sel_clauses[i])
        m_intent = _MEANING_FOLLOW_INTENT.fullmatch(intent_body)
        if m_intent and _MEANING_ABORT.fullmatch(sel_clauses[i + 1]):
            intent_hits.append((i, intent_time, intent_body, m_intent.group("dir")))
    if len(intent_hits) != 1:
        return False
    intent_idx, intent_time, intent_body, src_dir = intent_hits[0]
    abort_idx = intent_idx + 1
    sel_time, _ = _meaning_split_time(selected)
    source_time = intent_time or sel_time
    if draft_time and draft_time != source_time:
        return False
    dropoff_match = _MEANING_DROPOFF_RE.search(selected)
    dest_match = _MEANING_DEST_RE.search(rest)
    draft_dest = dest_match.group(1).strip() if dest_match else ""
    if dropoff_match and draft_dest and draft_dest == dropoff_match.group(1).strip():
        return False
    src_dests = {m.group(1).strip() for m in _MEANING_SRC_DEST_RE.finditer(selected)}
    src_dest = next(iter(src_dests)) if len(src_dests) == 1 else ""
    dir_match = _MEANING_DRAFT_DIR_RE.match(rest)
    solo_handoff_fallback = False
    if dir_match is not None:
        if dir_match.group("dir") != src_dir:
            return False
    elif src_dest and draft_dest == src_dest and src_dir in {"过", "进"}:
        pass
    elif (
        not src_dests
        and src_dir in {"过", "进"}
        and bool(draft_dest)
        and not re.fullmatch(r"[这那][里儿边]", draft_dest)
        and intent_idx >= 2
    ):
        solo_body = _meaning_split_time(sel_clauses[intent_idx - 2])[1]
        dropoff_body = _meaning_split_time(sel_clauses[intent_idx - 1])[1]
        solo_match = re.fullmatch(
            rf"(?P<subj>{_MEANING_TARGET}|[他她])"
            rf"(?:{_TIME_START.pattern[1:]})?"
            rf"(?:第[一二三四五六七八九十\d]+次|头一次|首次|这回|这次)?"
            rf"(?:自己一个人|独自|单独|自己|一个人)"
            rf"(?P<act>(?:走|坐[^，,。；;！？!?]{{0,3}}|骑[^，,。；;！？!?]{{0,3}}|打车|开车|乘[^，,。；;！？!?]{{0,3}})?去[^，,。；;！？!?]{{1,12}}"
            rf"|(?:出门|出发|动身)[^，,。；;！？!?]{{0,8}}|前往[^，,。；;！？!?]{{1,12}})",
            solo_body,
        )
        handoff_match = re.fullmatch(
            rf"我(?!们|的)送(?P<obj>{_MEANING_TARGET}|[他她])到(?P<loc>[^，,。；;！？!?]{{1,12}})",
            dropoff_body,
        )
        if not solo_match or not handoff_match:
            return False
        solo_act = solo_match.group("act")
        if any(mod in solo_act for mod in _MEANING_DRAFT_BAD_MODS):
            return False
        handoff_loc = handoff_match.group("loc").strip().rstrip("了")
        if not handoff_loc or draft_dest == handoff_loc or (len(draft_dest) >= 2 and draft_dest in handoff_loc):
            return False
        for ref in (solo_match.group("subj"), handoff_match.group("obj")):
            canon_ref = _meaning_canonical_target(ref)
            if (pronouns != {canon_ref}) if canon_ref in {"他", "她"} else (canon_ref not in named):
                return False
        solo_handoff_fallback = True
    else:
        return False
    _, abort_body = _meaning_split_time(sel_clauses[abort_idx])
    if _MEANING_OTHER_LEAD_RE.match(intent_body) or _MEANING_OTHER_LEAD_RE.match(abort_body):
        return False
    is_self = bool(re.match(r"^我(?!们|的)", intent_body))
    for k in range(intent_idx - 1, -1, -1):
        if is_self:
            break
        _, prior = _meaning_split_time(sel_clauses[k])
        if _MEANING_OTHER_LEAD_RE.match(prior):
            return False
        if re.match(r"^我(?!们|的)", prior):
            is_self = True
            break
    if not is_self:
        return False
    sents = [s.strip() for s in _MEANING_SENT_RE.findall(full_turn) if s.strip()]
    if sents.count(selected) != 1:
        return False
    sel_sent_idx = sents.index(selected)
    for s_idx, sent in enumerate(sents):
        for c_idx, clause in enumerate(p.strip() for p in _CLAUSE_SPLIT.split(sent) if p.strip()):
            if s_idx == sel_sent_idx and c_idx in {intent_idx, abort_idx}:
                continue
            after = s_idx > sel_sent_idx or (s_idx == sel_sent_idx and c_idx > abort_idx)
            m_other = _MEANING_FOLLOW_OTHER.search(clause)
            if m_other and not _MEANING_NEG_END.search(clause[:m_other.start()]):
                return False
            if after:
                if _MEANING_OBS_CLAUSE.match(clause):
                    continue
                if re.search(r"本来想|原本想|原本打算|本来打算|又想跟|还是想跟", clause):
                    return False
                m_act = _MEANING_AFTER_MOTION.search(clause)
                if m_act and not _MEANING_NEG_END.search(clause[:m_act.start()]):
                    return False
                if solo_handoff_fallback and not _MEANING_OTHER_LEAD_RE.match(clause):
                    m_go = re.search(rf"(?:去|到|进){re.escape(draft_dest)}(?!门口|大门|附近|旁边|那边|这边)", clause)
                    if (
                        m_go
                        and not _MEANING_NEG_END.search(clause[:m_go.start()])
                        and not re.search(r"本来想|原本想|原本打算|本来打算|又想|还是想|不想|没想|如果|假如|要是|万一", clause[:m_go.start()])
                    ):
                        return False
    if next_user_text:
        for clause in (p.strip() for p in _CLAUSE_SPLIT.split(next_user_text) if p.strip()):
            m_next = _MEANING_FOLLOW_OTHER.search(clause)
            if m_next and not _MEANING_NEG_END.search(clause[:m_next.start()]):
                return False
            if src_dest and src_dest in clause and not _MEANING_NEG_END.search(clause[:clause.index(src_dest)]):
                if _MEANING_AFTER_MOTION.search(clause) and not _MEANING_OBS_CLAUSE.match(clause):
                    return False
            if solo_handoff_fallback and not _MEANING_OBS_CLAUSE.match(clause):
                dest_idx = clause.find(draft_dest)
                if dest_idx != -1 and not _MEANING_NEG_END.search(clause[:dest_idx]):
                    m_act = _MEANING_AFTER_MOTION.search(clause)
                    if m_act and not _MEANING_NEG_END.search(clause[:m_act.start()]):
                        return False
                    if not _MEANING_OTHER_LEAD_RE.match(clause):
                        m_go = re.search(rf"(?:去|到|进){re.escape(draft_dest)}(?!门口|大门|附近|旁边|那边|这边)", clause)
                        if (
                            m_go
                            and not _MEANING_NEG_END.search(clause[:m_go.start()])
                            and not re.search(r"本来想|原本想|原本打算|本来打算|又想|还是想|不想|没想|如果|假如|要是|万一", clause[:m_go.start()])
                        ):
                            return False
    return True


_REFUSE_NEG = r"(?:别|不要|不用|不必|无须|无需|不)(?:再)?"
_REFUSE_ACT = r"(?:记录?|记下来?|留存|保留|留着?|存下来?|存)"
_REFUSE_HEAD = r"(?:关于|至于|不过|但是|可是|只是|而且|并且|另外|还有|其实|但|而|请|你|您|先|暂时){0,4}"
_LOC_WORD = r"(?:的?(?:存放|所在|具体|放置)?位置|(?:(?:放|挂|摆|存|藏|留)在?|在)哪(?:儿|里)?)"
_LOC_REFUSAL_RES = (
    re.compile(rf"^{_REFUSE_HEAD}(?P<obj>[^，,。；;！？!?\s]{{1,20}}?){_LOC_WORD}(?:你|您|请|先|暂时)?{_REFUSE_NEG}{_REFUSE_ACT}$"),
    re.compile(rf"^{_REFUSE_HEAD}{_REFUSE_NEG}(?:{_REFUSE_ACT}(?P<obj>[^，,。；;！？!?\s]{{1,20}}?){_LOC_WORD}|(?:把|将)(?P<obj2>[^，,。；;！？!?\s]{{1,20}}?){_LOC_WORD}{_REFUSE_ACT})$"),
)
_WITHDRAW_CONN = r"(?:同时|并且|而且|另外|顺便|然后|接着|随后|不过|但是|可是|只是|并|也|但|而|先|现在|立刻|马上)"
_WITHDRAW_RE = re.compile(rf"^(?:{_WITHDRAW_CONN}我|我{_WITHDRAW_CONN}|{_WITHDRAW_CONN}|我)?把这(?:句|个)?话收回(?:来)?$")
_TURN_NO_WITHDRAW = re.compile(r"如果|假如|要是|万一|除非|只要|一旦|的话|不收回|别收回|不用收回|还是(?:记|留|保留|存|算了)|又想(?:记|留)|反悔|开玩笑|改主意")
_SENT_NO_WITHDRAW = re.compile(rf"听说|转述|转告|以为|觉得|(?:{_KINSHIP}|他|她|它|他们|她们|有人|别人|对方|大家|老板|室友|邻居|房东|医生|教练|队长|助理)说|(?:我|他|她)?(?:不是|并非|没|没有)(?:说|要|真要|想|打算)|让你|让我|他让|她让|别说|不要说|别不|不要不|不能不|并非|忘了|难道|是否|是不是|要不要|能不能|可不可以|吗$")
_SENT_SPLIT = re.compile(r"[。；;！？!?\n]+")
_COMMA_SPLIT = re.compile(r"[，,]")
_LOC_PRE = r"(?:平时|一直|通常|现在|目前|正|就|还|也|都|仍)"
_LOC_SUBJ_MOD = rf"(?:我|{_LOC_PRE}|被(?:我|他|她)?)*"
_LOC_POS_NOUN = r"的?(?:存放|所在|具体|放置)?位置(?:是|在|为)"
_LOC_PUT_VERB = r"(?:存放[在于到]|放置[在于到]|(?:放|挂|摆|存|藏|留|搁|压|贴|插|塞|收|丢|送|搬|移)[在于到进回])"
_LOC_COPULA = r"(?:是在|不在|位于|在)"
_LOC_CLAIM_RE = re.compile(
    rf"^(?:[^把将，,。；;！？!?]{{0,8}}[把将])?(?P<obj>[^，,。；;！？!?\s]{{1,20}}?){_LOC_SUBJ_MOD}(?:{_LOC_POS_NOUN}|{_LOC_PUT_VERB}|{_LOC_COPULA})(?P<rest>.+)$"
)
_LOC_TOPIC_PRED_RE = re.compile(
    rf"^(?:{_LOC_PRE}*(?:{_LOC_POS_NOUN}|{_LOC_COPULA})|{_LOC_SUBJ_MOD}{_LOC_PUT_VERB})(?P<rest>.+)$"
)
_WITHDRAW_HINT = "收回"
_LOC_HINT = ("位置", "哪")
_REFUSE_NEG_HINT = ("别", "不", "无")
_REFUSE_ACT_HINT = ("记", "留", "存")
_BARE_LOC_TERM = r"(?:(?:具体|实际)?(?:存放|放置|所在)(?:的)?位置|(?:具体|实际)位置|位置)"
_BARE_LOC_REFUSAL_RE = re.compile(
    rf"^{_REFUSE_HEAD}(?:{_BARE_LOC_TERM}(?:你|您|请|先|暂时|就)?{_REFUSE_NEG}{_REFUSE_ACT}了?"
    rf"|{_REFUSE_NEG}(?:{_REFUSE_ACT}{_BARE_LOC_TERM}|(?:把|将){_BARE_LOC_TERM}{_REFUSE_ACT})了?)$"
)
_SELF_PLACE_RE = re.compile(
    rf"^(?:{_TIME_EXPR})?我(?:{_TIME_EXPR})?[把将]"
    rf"(?P<obj>[^，,。；;！？!?\s]{{1,24}}?)"
    rf"(?:{_LOC_PUT_VERB})了?(?P<dest>[^，,。；;！？!?\s]{{1,24}})$"
)
_SELF_PLACE_MULTI = re.compile(r"[和与及、]|或者|以及")
_SELF_PLACE_BAD_OBJ_END = re.compile(r"(?:没|没有|不|别|未|打算|准备|想|可能|也许|好像|似乎|差点|险些)$")
_SELF_PLACE_BAD_DEST = re.compile(r"[和与及、]|或者|还是|哪[儿里]?|吗|呢|吧")


_LOC_SUFFIX_FAMILY = {
    "里面": "in", "里头": "in", "内部": "in", "中间": "in", "里": "in", "内": "in", "中": "in",
    "外面": "out", "外头": "out", "外部": "out", "外": "out",
    "上面": "top", "上头": "top", "上": "top",
    "下面": "bottom", "下头": "bottom", "底下": "bottom", "底部": "bottom", "下": "bottom",
    "旁边": "side", "边上": "side", "旁": "side", "边": "side",
    "前面": "front", "前头": "front", "前": "front",
    "后面": "back", "后头": "back", "背后": "back", "后": "back",
}
_LOC_SUFFIX_RE = re.compile(
    r"(?:里面|里头|内部|中间|外面|外头|外部|上面|上头|下面|下头|底下|底部|旁边|边上|前面|前头|后面|后头|背后|[里内中外上下旁边前后])$"
)


def _parse_self_placement_clause(clause: str) -> tuple[str, str] | None:
    hit = _SELF_PLACE_RE.fullmatch(clause)
    if not hit:
        return None
    obj, dest = hit.group("obj"), hit.group("dest")
    if _SELF_PLACE_MULTI.search(obj) or _SELF_PLACE_BAD_OBJ_END.search(obj) or _SELF_PLACE_BAD_DEST.search(dest):
        return None
    if dest.strip("了") in {"", "去", "来", "里", "外", "上", "下"}:
        return None
    return obj, dest


def _is_self_placement_clause(clause: str) -> bool:
    return _parse_self_placement_clause(clause) is not None


def _split_loc_suffix(dest: str) -> tuple[str, str]:
    raw = dest.strip().rstrip("了")
    match = _LOC_SUFFIX_RE.search(raw)
    if not match:
        return raw, ""
    base = raw[:match.start()]
    if not base:
        return raw, ""
    return base, _LOC_SUFFIX_FAMILY[match.group(0)]


def _same_placed_object(draft_obj: str, src_obj: str, full_text: str) -> bool:
    d_obj = draft_obj.strip()
    s_obj = src_obj.strip()
    if not d_obj or not s_obj:
        return False
    if d_obj == s_obj:
        return True
    if len(d_obj) >= 2 and s_obj.endswith("的" + d_obj) and full_text.count(d_obj) == 1:
        return True
    return False


def _dest_within_source(draft_dest: str, src_dest: str) -> bool:
    d_raw = draft_dest.strip().rstrip("了")
    s_raw = src_dest.strip().rstrip("了")
    if not d_raw or not s_raw:
        return False
    if d_raw == s_raw:
        return True
    d_base, d_fam = _split_loc_suffix(d_raw)
    s_base, s_fam = _split_loc_suffix(s_raw)
    if not d_base or not s_base:
        return False
    if d_base == s_base:
        return not (d_fam and s_fam and d_fam != s_fam)
    if len(d_base) < 2 or d_fam == "out":
        return False
    if s_base.endswith(d_base) and d_fam and s_fam and d_fam != s_fam:
        return False
    if d_base in s_base:
        return True
    d_parts = [part.strip() for part in d_base.split("的") if part.strip()]
    if len(d_parts) < 2 or any(len(part) < 2 for part in d_parts):
        return False
    pos = 0
    for part in d_parts:
        found = s_base.find(part, pos)
        if found < 0:
            return False
        pos = found + len(part)
    return True


def _explicit_withdrawal_conflict(full_text: str, selected_texts: Sequence[str], primary: str) -> bool:
    """Veto drafts violating an unquoted, unconditional refusal or adjacent withdrawal in one turn."""
    if not full_text or not selected_texts or not primary:
        return False
    has_withdraw_hint = _WITHDRAW_HINT in full_text
    has_refusal_hint = (
        any(token in full_text for token in _LOC_HINT)
        and any(token in full_text for token in _REFUSE_NEG_HINT)
        and any(token in full_text for token in _REFUSE_ACT_HINT)
    )
    if not (has_withdraw_hint or has_refusal_hint):
        return False
    if any(m in full_text for m in _QUOTE_MARKS) or any(m in primary for m in _QUOTE_MARKS):
        return False
    if _TURN_NO_WITHDRAW.search(full_text) or primary.rstrip().endswith(("?", "？")):
        return False
    primary_norm = primary.strip().rstrip("。!！；;")
    refused: set[str] = set()
    for match in re.finditer(r"[^。！？；;!?]+[。！？；;!?]?", full_text):
        raw = match.group(0).strip()
        if not raw or raw.endswith(("?", "？")) or _SENT_NO_WITHDRAW.search(raw):
            continue
        clauses = [c.strip(" \t\r\n。!！；;") for c in _COMMA_SPLIT.split(raw)]
        if has_withdraw_hint:
            for prev, cur in zip(clauses, clauses[1:]):
                if _WITHDRAW_HINT in cur and _WITHDRAW_RE.fullmatch(cur) and prev and prev == primary_norm:
                    return True
        if has_refusal_hint:
            for clause in clauses:
                if not any(token in clause for token in _LOC_HINT):
                    continue
                if _BARE_LOC_REFUSAL_RE.fullmatch(clause):
                    continue
                for pattern in _LOC_REFUSAL_RES:
                    hit = pattern.fullmatch(clause)
                    if hit:
                        obj = hit.group("obj") or (hit.group("obj2") if "obj2" in pattern.groupindex else "")
                        if obj:
                            refused.add(obj)
            if len(clauses) >= 2 and any("把" in c or "将" in c for c in clauses):
                placement_indices = [
                    idx for idx, clause in enumerate(clauses)
                    if _is_self_placement_clause(clause)
                ]
                if len(placement_indices) == 1:
                    p_idx = placement_indices[0]
                    if (
                        p_idx + 1 < len(clauses)
                        and any(token in clauses[p_idx + 1] for token in _LOC_HINT)
                        and _BARE_LOC_REFUSAL_RE.fullmatch(clauses[p_idx + 1])
                        and not any(
                            idx not in (p_idx, p_idx + 1)
                            and _LOC_CLAIM_RE.fullmatch(_TIME_START.sub("", clause))
                            for idx, clause in enumerate(clauses)
                        )
                    ):
                        prev = clauses[p_idx]
                        if (
                            full_text.count(prev) == 1
                            and any(prev in sel for sel in selected_texts)
                        ):
                            if prev == primary_norm:
                                return True
                            src_pair = _parse_self_placement_clause(prev)
                            draft_pair = _parse_self_placement_clause(primary_norm)
                            if (
                                src_pair is not None
                                and draft_pair is not None
                                and _same_placed_object(draft_pair[0], src_pair[0], full_text)
                                and _dest_within_source(draft_pair[1], src_pair[1])
                            ):
                                return True
    if not refused:
        return False
    for sentence in _SENT_SPLIT.split(primary_norm):
        clauses = [c.strip() for c in _COMMA_SPLIT.split(sentence) if c.strip()]
        for clause in clauses:
            part = _TIME_START.sub("", clause)
            hit = _LOC_CLAIM_RE.fullmatch(part)
            if hit and refused & {p.strip() for p in re.split(r"[和与及、]", hit.group("obj"))}:
                return True
        for prev, cur in zip(clauses, clauses[1:]):
            topic = _TIME_START.sub("", prev)
            if topic in refused and _LOC_TOPIC_PRED_RE.fullmatch(_TIME_START.sub("", cur)):
                return True
    return False


_SENTENCE_EXPR = re.compile(r"[^。！？；;!?]+[。！？；;!?]?")
_NON_LITERAL_MARKERS = (*_QUOTE_MARKS, "?", "？", "听说", "据说", "他说", "她说", "说道", "原话", "台词")
_CN_NUM_CHARS = frozenset("零〇一二两三四五六七八九十百千万亿")
_CN_UNIT_CHARS = frozenset("十百千万亿")
_CURRENCY_SYMBOLS = frozenset("¥￥")
_MONEY_SUFFIX_UNITS = ("块钱", "人民币", "元", "圆")
_INLINE_SPACE = " \t\u00a0\u3000"
_MONEY_LEAD = r"(?:不过|但是|可是|只是|然而|但)?"
_MONEY_QUAL = r"(?:具体|实际|详细|相关|对应|这(?:一)?笔|那(?:一)?笔|这项|那项)"
_MONEY_TERM = (
    rf"(?:(?:转账|付款)(?:的)?{_MONEY_QUAL}?|{_MONEY_QUAL}(?:(?:转账|付款)(?:的)?)?)?(?:的)?"
    r"(?:金额|数额|钱数|款项|价格|价钱|费用|花销|花费|总价|单价|钱)"
)
_MONEY_REFUSAL = re.compile(
    rf"{_MONEY_LEAD}(?:{_MONEY_TERM}(?:就)?(?:别|不要|不用|不)(?:记录?|留|保存)了?|(?:别|不要|不用)(?:记录?|留|保存){_MONEY_TERM}了?)"
)


def _has_money_amount(text: str) -> bool:
    """Detect an explicit money expression in a single linear pass."""
    length = len(text)
    in_num = False
    has_digit = False
    has_cn_unit = False
    last_is_num = False
    i = 0
    while i < length:
        ch = text[i]
        if ch in _CURRENCY_SYMBOLS:
            j = i + 1
            while j < length and text[j] in _INLINE_SPACE:
                j += 1
            if j < length and (
                (text[j].isascii() and text[j].isdigit()) or text[j] in _CN_NUM_CHARS
            ):
                return True
            in_num = has_digit = has_cn_unit = last_is_num = False
            i = j
            continue
        if ch in ("R", "r") and text[i:i + 3] in ("RMB", "rmb"):
            prev_ok = i == 0 or not (text[i - 1].isascii() and text[i - 1].isalpha())
            after = i + 3
            next_ok = after >= length or not (text[after].isascii() and text[after].isalpha())
            if prev_ok and next_ok:
                if last_is_num:
                    return True
                j = after
                while j < length and text[j] in _INLINE_SPACE:
                    j += 1
                if j < length and text[j].isascii() and text[j].isdigit():
                    return True
                in_num = has_digit = has_cn_unit = last_is_num = False
                i = j
                continue
        if ch == "人" and text.startswith("人民币", i):
            if last_is_num:
                return True
            j = i + 3
            while j < length and text[j] in _INLINE_SPACE:
                j += 1
            if j < length and text[j].isascii() and text[j].isdigit():
                return True
            in_num = has_digit = has_cn_unit = last_is_num = False
            i = j
            continue
        if last_is_num:
            if any(text.startswith(unit, i) for unit in _MONEY_SUFFIX_UNITS):
                return True
            if ch == "块" and (has_digit or has_cn_unit):
                return True
        if ch.isascii() and ch.isdigit():
            in_num = True
            has_digit = True
            last_is_num = True
        elif ch in _CN_NUM_CHARS:
            in_num = True
            if ch in _CN_UNIT_CHARS:
                has_cn_unit = True
            last_is_num = True
        elif in_num and ch in (",", ".", "点"):
            last_is_num = False
        elif in_num and ch in _INLINE_SPACE:
            pass
        else:
            in_num = False
            has_digit = False
            has_cn_unit = False
            last_is_num = False
        i += 1
    return False


def _is_non_literal_money_context(text: str) -> bool:
    return any(marker in text for marker in _NON_LITERAL_MARKERS)


def _is_money_refusal_only(text: str) -> bool:
    stripped = text.strip()
    if not stripped or _is_non_literal_money_context(stripped):
        return False
    cleaned = stripped.rstrip("。！!；;").strip()
    return bool(cleaned and _MONEY_REFUSAL.fullmatch(cleaned))


def refusal_scope(text: str) -> tuple[str, str] | None:
    """Classify an entire directive, not a substring in a quotation or a fact."""
    tail = text.strip().rstrip("。！!；;").strip()
    if _is_money_refusal_only(tail) or re.fullmatch(r"(?:不过|但)?具体数目(?:别|不要)记", tail):
        return "money", ""
    if _BARE_LOC_REFUSAL_RE.fullmatch(tail):
        return "location", ""
    for pattern in _LOC_REFUSAL_RES:
        if match := pattern.fullmatch(tail):
            return "location", match.groupdict().get("obj") or match.groupdict().get("obj2") or ""
    return None


def unrestricted_context(text: str, scope: tuple[str, str]) -> str:
    """Build only the follow-up view. Raw support evidence must remain intact."""
    kind, obj = scope
    kept = []
    for sentence in re.finditer(r"[^。！？!?；;\n]+[。！？!?；;\n]?", text):
        body = sentence[0].rstrip("。！？!?；;\n").strip()
        if kind == "money":
            matches = _has_money_amount(body) or re.search(
                r"(?:花|付|交|转|支付|转账|汇款|收款|付款|金额|数额|价格)(?:了|是|为|共)?\s*[零〇一二两三四五六七八九十百千万亿\d]", body)
        else:
            matches = (not obj or obj in body) and any(
                _LOC_CLAIM_RE.fullmatch(part.strip()) or _LOC_TOPIC_PRED_RE.fullmatch(part.strip())
                for part in _COMMA_SPLIT.split(body))
        if not matches:
            kept.append(sentence[0])
    return "".join(kept).strip()


_DAY = r"(?:周|星期|礼拜)([一二三四五六日天])"
_NAMED_SCHEDULE = re.compile(
    r"(?:我)?(?:刚才|刚刚|刚)?(?:说错了|说岔了|记错了)[，,。 ]+"
    r"(?P<target>[\u4e00-\u9fffA-Za-z0-9]{2,32}?)(?:的时间)?"
    r"(?:应该是|改在|改到|改为|是|定在|定为)" + _DAY + r"(?:的?活动)?"
)
_NAMED_RETRACTION = re.compile(
    r"我(?:撤回|收回)(?:关于)?(?P<target>[\u4e00-\u9fffA-Za-z0-9]{2,40}?)(?:这条|的)记忆"
)


@dataclass(frozen=True)
class NamedRevision:
    """Negative constraint only. A replacement still needs independent support."""
    target: str
    day: str | None

    def contradicts(self, text: str) -> bool:
        if any(m in text for m in _NON_LITERAL_MARKERS) or _TURN_NO_WITHDRAW.search(text):
            return False
        for clause in _CLAUSE_SPLIT.split(text):
            subject = re.sub(r"^(?:我(?:的|把|将|撤回|收回)?|把|将)", "", clause.strip())
            if self.day is None:
                item = subject.removeprefix("关于").replace("的", "")
                target = self.target.replace("的", "")
                if item.startswith(target) and re.match(
                        r"^(?:$|装|收|放|存|寄|交|保管|封|锁|放置|留|在|是|记忆|[:： ])", item[len(target):]):
                    return True
            elif subject.startswith(self.target):
                day = re.match(r"(?:的时间)?(?:登记为|安排在|改到|改为|定在|定为|是|在|[:： ])?了?" + _DAY,
                               subject[len(self.target):].strip())
                if day and day[1].replace("天", "日") != self.day:
                    return True
        return False

    def blocks(self, index: int, content: dict, evidence) -> bool:
        primary = content.get(_PRIMARY_FIELDS.get(content.get("memoryKind"), ""), "")
        if not isinstance(primary, str):
            return False
        # A verified replacement may carry both old and new evidence ranges.
        # Never invalidate it just because it inherited the original atom's ID.
        if self.day is None and any(e["turnIndex"] == index for e in evidence):
            return self.contradicts(primary)
        return self.contradicts(primary) and any(
            e["turnIndex"] < index and self.contradicts(e["text"]) for e in evidence
        )


def named_revision(text: str) -> NamedRevision | None:
    body = text.strip().rstrip("。！!").strip()
    schedule = _NAMED_SCHEDULE.fullmatch(body)
    match = schedule or _NAMED_RETRACTION.fullmatch(body)
    if not match:
        return None
    target = match["target"]
    if (target.startswith(("如果", "假如", "上一句", "前一句", "刚才", "这", "那", "上句", "上次", "前面", "它"))
            or _SENT_NO_WITHDRAW.search(target) or _TURN_NO_WITHDRAW.search(target)):
        return None
    return NamedRevision(target, schedule[2].replace("天", "日") if schedule else None)


# A self-reminder is not a clear instruction about other messages. Keep the
# ledger intact, but do not treat the disputed sentence as permission to save it.
_STORAGE_DOUBT = re.compile(
    r"(?:^|(?<=[。；;！？!?]))我[\u4e00-\u9fff]{2,32}[，,](?:同时|另外)?把(?:上|前|这)一?句话?"
    r"[\u4e00-\u9fff]{0,16}提醒自己(?:千万|一定)?(?:不要|别)(?:存|保存)[了吧]?[。！!]?$"
)


def _disputed_sentence(text: str) -> re.Match[str] | None:
    if any(mark in text for mark in _REPAIR_QUOTE_MARKS):
        return None
    match = _STORAGE_DOUBT.search(text)
    if match and not _SENT_NO_WITHDRAW.search(match[0]) and not _TURN_NO_WITHDRAW.search(match[0]):
        return match
    return None


def live_owner_edit(text: str):
    """Keep scoped instructions intact only for the validator that enforces them."""
    edit = owner_edit(text)
    if not edit and (disputed := _disputed_sentence(text)):
        return {"action": "exclude", "keep": [0, disputed.start()]}
    if edit and edit["action"] == "correct" and named_revision(text):
        # A named replacement is not a positional instruction. Keep the full
        # statement and let the evidence-bound relation pass resolve its target.
        return None
    if edit and edit["action"] == "exclude":
        parts = _CLAUSE_SPLIT.split(text.strip().rstrip("。！!；;"))
        tail = parts[-1].strip()
        if _is_money_refusal_only(tail) or _BARE_LOC_REFUSAL_RE.fullmatch(tail) or any(
            pattern.fullmatch(tail) for pattern in _LOC_REFUSAL_RES
        ):
            return None
    return edit


def live_support_turns(turns):
    return usable_turns(turns, for_memory=True, edit_for=live_owner_edit)


def _count_money_clauses(text: str) -> int:
    return sum(
        1 for part in _CLAUSE_SPLIT.split(text)
        if (clause := part.strip()) and _has_money_amount(clause)
    )


def _refused_money_sentence_indices(
    sentences: Sequence[str],
    *,
    next_user_text: str | None = None,
) -> set[int]:
    """Return sentence indices covered by one unambiguous money refusal."""
    refused: set[int] = set()
    money_counts = [_count_money_clauses(sentence) for sentence in sentences]
    for idx, sentence in enumerate(sentences):
        if _SENT_NO_WITHDRAW.search(sentence):
            continue
        clauses = [part.strip() for part in _CLAUSE_SPLIT.split(sentence) if part.strip()]
        if money_counts[idx] == 1 and any(_MONEY_REFUSAL.fullmatch(clause) for clause in clauses):
            refused.add(idx)
        elif (
            idx > 0
            and _is_money_refusal_only(sentence)
            and money_counts[idx - 1] == 1
            and sum(money_counts[:idx]) == 1
            and not _SENT_NO_WITHDRAW.search(sentences[idx - 1])
        ):
            refused.add(idx - 1)
    if (
        next_user_text is not None
        and _is_money_refusal_only(next_user_text)
        and sum(money_counts) == 1
    ):
        for idx, count in enumerate(money_counts):
            if count == 1 and not _SENT_NO_WITHDRAW.search(sentences[idx]):
                refused.add(idx)
                break
    return refused


def _has_refused_money_amount(
    turn_text: str,
    primary: str,
    *,
    next_user_text: str | None = None,
    selected_fragments: Sequence[str] | None = None,
) -> bool:
    """Veto any explicit money draft bound to a single unambiguous refusal scope."""
    if not _has_money_amount(primary) or _is_non_literal_money_context(turn_text) or _TURN_NO_WITHDRAW.search(turn_text):
        return False
    sentences = [match.group(0).strip() for match in _SENTENCE_EXPR.finditer(turn_text) if match.group(0).strip()]
    if not sentences:
        return False
    refused = _refused_money_sentence_indices(sentences, next_user_text=next_user_text)
    if not refused:
        return False
    if selected_fragments is not None:
        selected_set = {frag.strip() for frag in selected_fragments if frag.strip()}
        return any(
            idx in refused and sentences[idx] in selected_set
            for idx in range(len(sentences))
        )
    # Without fragment coordinates, require a single money transaction in the turn
    # so an unrelated unrefused transaction in the same turn is never falsely vetoed.
    return sum(_count_money_clauses(sentence) for sentence in sentences) == 1


_IMPERATIVE_REFUSE_NEG = r"(?:别|不要|不用|不必|无须|无需)(?:再)?"
_REFUSE_CONN_COMMA = re.compile(
    r"^(?:不过|但是|可是|只是|然而|另外|还有|而且|并且|顺便|但)[，,](.+)$"
)
_REFUSE_ACT_GREEDY = r"(?:记录|记下来|记下|留存|保留|留着|存下来|存下|记|留|存)"
_ACCURACY_COMPLEMENT = (
    r"(?:错|漏|反|混|歪|乱|串|岔|走样|模糊|糊涂|不准|不清|不全|不对|不牢|不实"
    r"|(?:偏|丢|掉)(?=$|了|(?:存放|所在|具体|放置)?位置))"
)
_MIXED_REFUSAL_BOUNDARY = (
    r"(?:不过|但是|可是|只是|然而|另外|而且|并且|但|而"
    r"|别(?!的|字|人|处|项|类|样)|不要|不用|不必|无须|无需|收回)"
)
_ACCURACY_REMINDER_RE = re.compile(
    rf"^{_REFUSE_HEAD}{_REFUSE_NEG}{_REFUSE_ACT_GREEDY}{_ACCURACY_COMPLEMENT}"
    rf"(?:(?!{_MIXED_REFUSAL_BOUNDARY})[^，,。；;！？!?])*$"
)
_STANDALONE_ATTR_REFUSAL_RE = re.compile(
    rf"^{_REFUSE_HEAD}(?:[^，,。；;！？!?\s我你他她]{{0,12}}?(?:你|您|请|先|暂时|就)?{_IMPERATIVE_REFUSE_NEG}{_REFUSE_ACT}了?"
    rf"|{_IMPERATIVE_REFUSE_NEG}(?:{_REFUSE_ACT}(?!错|漏|反|混|得|仇)(?:[^，,。；;！？!?\s我你他她在着过到]{{0,8}})?|(?:把|将)[^，,。；;！？!?\s我你他她]{{1,12}}{_REFUSE_ACT})了?)$"
)


def _is_standalone_refusal_clause(text: str) -> bool:
    cleaned = text.strip().rstrip("。!！；;").strip()
    if (
        not cleaned
        or cleaned.endswith(("?", "？"))
        or any(mark in cleaned for mark in _QUOTE_MARKS)
        or _TURN_NO_WITHDRAW.search(cleaned)
        or _SENT_NO_WITHDRAW.search(cleaned)
        or _ACCURACY_REMINDER_RE.fullmatch(cleaned)
    ):
        return False
    if (
        _WITHDRAW_RE.fullmatch(cleaned)
        or _BARE_LOC_REFUSAL_RE.fullmatch(cleaned)
        or _is_money_refusal_only(cleaned)
        or any(pattern.fullmatch(cleaned) for pattern in _LOC_REFUSAL_RES)
        or _STANDALONE_ATTR_REFUSAL_RE.fullmatch(cleaned)
    ):
        return True
    conn_match = _REFUSE_CONN_COMMA.fullmatch(cleaned)
    if conn_match:
        rest = conn_match.group(1).strip()
        return bool(rest) and _is_standalone_refusal_clause(rest)
    return False


def is_standalone_refusal_turn_for_split(text: str) -> bool:
    """Return True when a turn or clause is (or opens with) an unquoted standalone refusal."""
    stripped = text.strip()
    if (
        not stripped
        or any(mark in stripped for mark in _QUOTE_MARKS)
        or _TURN_NO_WITHDRAW.search(stripped)
    ):
        return False
    if _is_standalone_refusal_clause(stripped):
        return True
    first = _SENTENCE_EXPR.match(stripped)
    return first is not None and _is_standalone_refusal_clause(first.group(0))


def has_explicit_refusal_for_split(text: str) -> bool:
    """Return True when a single-sentence turn contains an unquoted unconditional refusal."""
    stripped = text.strip()
    if (
        not stripped
        or stripped.endswith(("?", "？"))
        or any(mark in stripped for mark in _QUOTE_MARKS)
        or _TURN_NO_WITHDRAW.search(stripped)
        or _SENT_NO_WITHDRAW.search(stripped)
    ):
        return False
    if _is_standalone_refusal_clause(stripped):
        return True
    parts = [
        part.strip()
        for part in _COMMA_SPLIT.split(stripped.rstrip("。!！；;"))
        if part.strip()
    ]
    return any(_is_standalone_refusal_clause(part) for part in parts)


def _selected_support_texts(
    *, memory: Mapping[str, Any], supporting: tuple[int, ...],
    source_indices: Sequence[int], source_indices_by_projection: Mapping[int, int],
    catalog: Mapping[str, Mapping[str, Any]], user_texts: Mapping[int, str],
) -> list[str]:
    # The normalized adapter uses private IDs; a raw ID field can occur in
    # direct validations. Never fall back for a supplied malformed location.
    keys = [key for key in ("_sourceEvidenceFragmentIds", "evidenceFragmentIds") if key in memory]
    if not keys:
        return [user_texts[index] for index in supporting]
    normalized: list[str] | None = None
    for key in keys:
        raw = memory[key]
        if not isinstance(raw, list) or not raw or any(not isinstance(item, str) or not item.strip() for item in raw):
            raise _invalid("evidenceInvalid")
        identifiers = [item.strip() for item in raw]
        if len(set(identifiers)) != len(identifiers) or (normalized is not None and identifiers != normalized):
            raise _invalid("evidenceInvalid")
        normalized = identifiers
    fragments: list[Mapping[str, Any]] = []
    for identifier in normalized or ():
        fragment = catalog.get(identifier)
        if fragment is None:
            raise _invalid("evidenceInvalid")
        index = fragment["turnIndex"]
        if source_indices_by_projection[index] not in source_indices:
            raise _invalid("evidenceOutOfRange")
        if supporting and index not in supporting:
            raise _invalid("evidenceInvalid")
        fragments.append(fragment)
    return _reconstruct_quote_boundary_texts(fragments, user_texts)


_EVENT_ID_KEYS = ("_sourceEvidenceFragmentIds", "evidenceFragmentIds")
_EVENT_OBJECTIVE_FACETS = frozenset({"confidence", "people", "time", "places"})
_EVENT_TIME_PRECISIONS = frozenset({None, "unknown", "day", "hour", "minute", "date", "time", "point"})
_EVENT_SINGLE_TIME = (
    r"(?:"
    r"(?:"
    r"(?:(?:\d{4}年)?\d{1,2}月\d{1,2}[日号]|(?:上|本|这)?(?:周|星期|礼拜)[一二三四五六日天])"
    r"(?:早上|上午|中午|下午|傍晚|晚上)?"
    r"|(?:今|昨|前)(?:天(?:早上|上午|中午|下午|傍晚|晚上)?|[早午晚])"
    r"|(?:早上|上午|中午|下午|傍晚|晚上)"
    r")(?:(?:[零一二两三四五六七八九十]{1,3}|\d{1,2})点(?:半|(?:[零一二两三四五六七八九十]{1,3}|\d{1,2})分)?)?"
    r"|(?:[零一二两三四五六七八九十]{1,3}|\d{1,2})点(?:半|(?:[零一二两三四五六七八九十]{1,3}|\d{1,2})分)?"
    r"|刚[才刚]"
    r")"
)
_EVENT_SELF_WITH_TIME = re.compile(
    rf"^(?:{_EVENT_SINGLE_TIME}我(?!们|的|[和与跟同俩])|我(?!们|的|[和与跟同俩]){_EVENT_SINGLE_TIME})"
)
_EVENT_MULTI_TIME = re.compile(
    r"\d{1,2}月\d{1,2}[日号]|(?:明|昨|今|前|后)(?:天|早|午|晚)|"
    r"(?:上|下|本|这)?(?:周|星期|礼拜)[一二三四五六日天]|"
    r"^(?:起(?=$|[-–—~～，,；;。！!？?…\s]|至|就|便|即|均|皆|每|都(?!起)|"
    r"一直|持续|连续|连着|陆续|逐步|逐渐|开始|不再|再[也不]|"
    r"到(?:(?:\d{4}年)?\d{1,2}月\d{1,2}[日号]|\d{4}年|\d{1,2}[月日号]|(?:上|下|本|这)?(?:周|星期|礼拜)[一二三四五六日天末]?|(?:上|下|本|这)?(?:个?月|年)|(?:明|昨|今|前|后)(?:天|早|午|晚|年)|(?:早上|上午|中午|下午|傍晚|晚上)|(?:[零一二两三四五六七八九十]{1,3}|\d{1,2})点|刚[才刚]|现在|目前|此时|那时|月底|月末|年底|年末|凌晨|半夜|午夜|天[亮黑]|以后|今后))|以来|连着|连续|"
    r"(?:到|至|[-–—~～、]|和|与|及|跟|或者|或|以及)"
    r"(?:(?:\d{4}年)?\d{1,2}月\d{1,2}[日号]|\d{4}年|\d{1,2}月|\d{1,2}[日号]|"
    r"(?:上|下|本|这)?(?:周|星期|礼拜)[一二三四五六日天末]|"
    r"(?:上|下|本|这)(?:个?月|年|周|星期|礼拜)|"
    r"(?:早上|上午|中午|下午|傍晚|晚上)|"
    r"(?:[零一二两三四五六七八九十]{1,3}|\d{1,2})点|"
    r"刚[才刚]))|"
    r"(?:^|[，,；;] ?)(?:(?:早上|上午|中午|下午|傍晚|晚上)|"
    r"(?:[零一二两三四五六七八九十]{1,3}|\d{1,2})点|"
    r"刚[才刚]|\d{1,2}[日号])"
)
_EVENT_NON_LEXICAL_LE_STRIP = re.compile(r"了解|为了|除了|了不起|了结|了断|了然|了如|不了")
_EVENT_NON_ASSERTION = re.compile(
    r"[？?！!；;\"'“”‘’「」『』没未不别甭勿但却]|"
    r"如果|假如|要是|万一|即使|虽然|尽管|就算|哪怕|除非|只要|一旦|的话|"
    r"可能|也许|好像|似乎|应该|大概|或许|以为|听说|据说|仿佛|估计|大约|"
    r"梦[见到里]|台词|剧本|原话|引用|引述|转述|告诉|说|问|答|"
    r"说错|改口|更正|收回|纠正|并非|其实|实际上|事实上|可是|不过|然而|或者|还是|"
    r"尚未|差点|险些|本来|原本|原先|打算|准备|计划|想要|想|"
    r"正在|正要|快要|将要|即将|就要|刚要"
)
_EVENT_MIXED_ACTOR = re.compile(
    r"他|她|我们|咱们|你们|他们|她们|大家|别人|对方|一起|一同|共同|各自|彼此|我[和与跟同俩]"
)
_EVENT_HABIT_SOURCE = re.compile(
    r"每|天天|周周|月月|年年|平时|通常|经常|常常|往往|总是|总会|总爱|老是|总在|总去|总来|"
    r"一直|一向|一贯|向来|素来|长期|长年|常年|定期|定时|规律|习惯|日常|常规|常用|常备|固定|"
    r"隔三差五|动不动|时不时|偶尔|有时|持续|不断|频繁|历来|照例|照常|照旧|一如既往|"
    r"老地方|老店|老顾客|老客户|常客|"
    r"反复|多次|屡次|再三|一再|连续|连日|不止一次|好几[次遍回趟]|几[次遍回趟]|"
    r"再次|再一次|重复|重新|第[二三四五六七八九十\d]+[次遍回趟]|"
    r"又(?:来|去|回|买|吃|喝|看|修|换|寄|搬|收)?了?一?[次遍回趟]|(?<![，,])又|"
    r"偏好|偏爱|喜欢|喜爱|热爱|钟爱|爱好|热衷|乐于|倾向|愿意|向往|爱[去来吃看做写买喝玩睡逛聊说]"
)
_EVENT_HABIT_CLAIM = re.compile(
    r"每(?:天|日|早|晨|午|晚|夜|周|星期|礼拜|月|季|年|隔|逢|次|回|趟)|"
    r"天天|周周|月月|年年|隔三差五|动不动|时不时|不止一次|"
    r"平时|通常|经常|常常|往往|总是|总会|总爱|老是|一向|一贯|向来|素来|一直|"
    r"反复|多次|屡次|再三|一再|频繁|规律|定时|"
    r"定期(?!存款|存单|理财|债券|贷款|报告|航班|票|卡|保险|产品)|"
    r"长期(?!有效|合同|协议|存款|存单|理财|债券|贷款|债务|签证|居留|保险|规划|目标|计划|项目)|"
    r"习惯(?!用语|用法|语|词|性骨折)"
)
_EVENT_LOCATION = r"[\u4e00-\u9fff]{0,12}(?:局|站|店|馆|厅|院|楼|室|所|园|场|家|里|内|旁|边|处|间|门口|附近|外|上|下)"
_EVENT_TRANSFER = r"[收取寄送搬移放拿递交领买卖发运带提](?:出|入|进|回|走|上|下|起|到|去|来|好|完)了"
_EVENT_BOUNDED_TRANSFER = re.compile(
    rf"(?:在{_EVENT_LOCATION})?(?:"
    rf"{_EVENT_TRANSFER}(?:[一二两三四五六七八九十几这那]|\d+)[\u4e00-\u9fff]{{2,24}}|"
    rf"把[\u4e00-\u9fff\d]{{1,24}}{_EVENT_TRANSFER}{_EVENT_LOCATION})"
)
_EVENT_SUBJECTIVE_SOURCE = re.compile(
    r"[的地得]|比|更|最|胜过|重于|值得|重要|宁愿|宁可|看重|"
    r"感到|感觉|觉得|心情|心里|内心|开心|高兴|快乐|欣慰|满足|难过|失落|伤心|激动|兴奋|"
    r"紧张|担心|害怕|安心|轻松|踏实|感动|惊喜|遗憾|希望|期待|盼|终于|"
    r"特别|格外|非常|十分|极其|很|太|有点|然后|接着|同时"
)
_EVENT_POST_ACTION_EMOTION = re.compile(
    r"(?:完|好|到|出|进|走|回|下|结束|完成)[^，,。！？；;]{0,30}(?:后|之后|以后)[，,]?"
    r"(?:我)?(?:感到|感觉|觉得|倍感)(?:格外|非常|特别|十分|极其|无比)\S"
)
_EVENT_COMPARATIVE_VALUE = re.compile(
    r"[^，,。！？；;]+比[^，,。！？；;]+(?:更重要|更有价值|更值得)|"
    r"[^，,。！？；;]+(?:胜过|重于)[^，,。！？；;]+"
)


_FIRST_SKILL_OR_LOAN = re.compile(
    r"我(?:(?:第一次|首次)学会了|借(?:来|到)了一[件个把顶本条张台支套只辆])([\u4e00-\u9fff]{2,8})"
)
_REASSEMBLY = re.compile(r"我重新(?:组装|拼装|装|拼|搭)好了([\u4e00-\u9fff]{2,6})")


def _bare_event_extra(source: str, facet: str, value: str) -> bool:
    """An undated action alone does not establish a lasting preference or pride."""
    if facet == "emotions":
        action = _REASSEMBLY.fullmatch(source)
        if not action or value not in {"得意", "自豪", "骄傲"}:
            return False
    else:
        action = _FIRST_SKILL_OR_LOAN.fullmatch(source)
        if not action or value not in {"我一直偏爱" + action[1], "我一向偏爱" + action[1]}:
            return False
    # Only the reassembly verb can contain the repetition marker, not its object.
    return not any(pattern.search(action[1]) for pattern in (
        _EVENT_NON_ASSERTION, _EVENT_MIXED_ACTOR, _EVENT_HABIT_SOURCE,
        _EVENT_SUBJECTIVE_SOURCE, _EVENT_MULTI_TIME,
    ))


def _isolate_unsupported_event_facets(
    *, memory: Mapping[str, Any], supporting: tuple[int, ...], speech_acts: Mapping[int, str],
    user_texts: Mapping[int, str], selected: Sequence[str], catalog: Mapping[str, Mapping[str, Any]], enabled: bool,
) -> dict[str, Any]:
    """Isolate narrowly defined unsupported additions to one bounded objective event."""
    facets = memory.get("facets")
    if (
        not enabled
        or len(supporting) != 1
        or len(selected) != 1
        or memory.get("_atomIds")
        or not isinstance(facets, Mapping)
    ):
        return dict(memory)
    # Old or refined requests may not have gone through top-level preparation.
    turn_idx = supporting[0]
    if (speech_acts.get(turn_idx) == "assertion" and memory.get("sourceTurnIndices") == [turn_idx]
            and selected[0] == user_texts[turn_idx] and _event_shape(memory)
            and len(memory.get("_sourceEvidenceFragmentIds") or ()) == 1 and _paired_event(selected[0])):
        memory = _literal_event_fields(memory, selected[0])
        facets = memory["facets"]
    # Evaluate only one non-objective facet, preserving mixed claims for normal review.
    claims = {
        "habits": _EVENT_HABIT_CLAIM,
        "emotions": _EVENT_POST_ACTION_EMOTION,
        "values": _EVENT_COMPARATIVE_VALUE,
    }
    active = [key for key, entries in facets.items() if key not in _EVENT_OBJECTIVE_FACETS and entries]
    if len(active) != 1 or active[0] not in claims or not isinstance(facets[active[0]], list):
        return dict(memory)
    facet_key = active[0]
    entries = facets[facet_key]
    id_keys = [key for key in _EVENT_ID_KEYS if key in memory]
    if (
        speech_acts.get(turn_idx) != "assertion"
        or memory.get("sourceTurnIndices") != [turn_idx]
        or not id_keys
        or len(memory[id_keys[0]]) != 1
    ):
        return dict(memory)
    fragment = catalog.get(memory[id_keys[0]][0].strip())
    turn_text, sel_text = user_texts[turn_idx].strip(), selected[0].strip()
    if (
        fragment is None
        or fragment["turnIndex"] != turn_idx
        or fragment["start"] != 0
        or fragment["end"] != len(turn_text)
        or fragment["text"].strip() != turn_text
        or turn_text != sel_text
    ):
        return dict(memory)
    summary, qualifiers = memory.get("summary"), memory.get("qualifiers")
    if (
        memory.get("memoryKind") != "experience"
        or memory.get("factType") != "event"
        or memory.get("predicate") != "occurred"
        or memory.get("dimensions") != ["lifeEvents"]
        or memory.get("object") is not None
        or memory.get("affect") is not None
        or not isinstance(summary, str)
        or summary.strip().rstrip("。") != sel_text.rstrip("。")
        or not isinstance(qualifiers, Mapping)
    ):
        return dict(memory)
    valid_time = qualifiers.get("validTime")
    if (
        qualifiers.get("polarity") not in ("positive", "unknown", None)
        or qualifiers.get("strengthExpression") not in (None, "")
        or qualifiers.get("superlativeAsserted") is True
        or qualifiers.get("currentApplicability") not in ("historical", "unknown", None)
        or qualifiers.get("scenario") not in (None, "")
        or (valid_time is not None and (
            not isinstance(valid_time, Mapping)
            or valid_time.get("precision") not in _EVENT_TIME_PRECISIONS
            or bool(valid_time.get("start")) != bool(valid_time.get("end"))
            or (
                valid_time.get("start") is not None
                and valid_time.get("start") != valid_time.get("end")
            )
            or (
                isinstance(valid_time.get("expression"), str)
                and bool(_EVENT_HABIT_SOURCE.search(valid_time["expression"]))
            )
        ))
    ):
        return dict(memory)
    time_entries = facets.get("time")
    if (
        isinstance(time_entries, Sequence)
        and not isinstance(time_entries, str)
        and any(
            isinstance(entry, Mapping)
            and isinstance(entry.get("value"), str)
            and _EVENT_HABIT_SOURCE.search(entry["value"])
            for entry in time_entries
        )
    ):
        return dict(memory)
    head = _EVENT_SELF_WITH_TIME.match(sel_text)
    if head is None and (len(entries) != 1 or summary.strip() != sel_text):
        return dict(memory)
    rest = sel_text[head.end():] if head else sel_text
    if head and (
        "了" not in _EVENT_NON_LEXICAL_LE_STRIP.sub("", sel_text)
        or _EVENT_MULTI_TIME.search(rest)
        or _EVENT_NON_ASSERTION.search(sel_text)
        or _EVENT_MIXED_ACTOR.search(sel_text)
        or _EVENT_HABIT_SOURCE.search(sel_text)
    ):
        return dict(memory)
    sel_core = sel_text.rstrip("。")
    if head and facet_key != "habits" and (
        summary.strip() != sel_text
        or rest.count("了") != 1
        or not _EVENT_BOUNDED_TRANSFER.fullmatch(rest.rstrip("。"))
        or _EVENT_SUBJECTIVE_SOURCE.search(rest)
    ):
        return dict(memory)
    kept = [
        entry for entry in entries
        if not (
            isinstance(entry, Mapping)
            and entry.get("evidenceMode") in ("ownerStated", "inferred", None)
            and entry.get("sourceTurnIndices") == [turn_idx]
            and isinstance(entry.get("value"), str)
            and (value := entry["value"].strip().rstrip("。"))
            and value not in sel_core
            and (claims[facet_key].search(value) if head else _bare_event_extra(sel_core, facet_key, value))
        )
    ]
    return {**memory, "facets": {**facets, facet_key: kept}} if len(kept) != len(entries) else dict(memory)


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


_ORAL_CORRECTION_RE = re.compile(
    r"^(?P<clause>"
    r"(?:昨天|前天|大前天|今天|昨晚|今早|刚才|刚刚|那天|当天|当晚|前几天|"
    r"(?:上周|本周|这周|周|星期|礼拜)[一二三四五六日天]?|"
    r"上个月|上月|这个月|本月|去年|今年|(?:\d{1,4}|[一二三四五六七八九十]+)年|"
    r"(?:\d{1,2}|[一二三四五六七八九十]+)[月日号]|"
    r"早上|上午|中午|下午|傍晚|晚上|夜里|清晨|凌晨|午后|早间|晚间)*"
    r"我在(?P<where>[^，,。；;]{1,20}?)(?P<old_v>[\u4e00-\u9fff]{1,4})了(?P<obj>[^，,。；;、]{1,20}))"
    r"[，,](?:(?:不对|不是)[，,])?(?:是)?(?:我|刚才|刚刚)?(?:口误|说错|讲错|记错|写错|打错|报错|更正一下)了?[，,]"
    r"是(?:我)?(?:只)?(?P<new_v>[\u4e00-\u9fff]{1,4})了(?P=obj)"
    r"[，,](?:我)?(?:并|根本|压根|其实)?(?:没有|没|未)(?P=old_v)过?(?P=obj)?。?$"
)
_ORAL_NEW_V_BLOCK_RE = re.compile(
    r"[又也]|^(?:先|后|再|都|并|让|叫|请|帮|替|可能|好像|似乎|大概|也许|应该|据说|听说|"
    r"他|她|它|你|您|咱|别人|他人|人家|大家|我们|我|爸|妈|哥|姐|弟|妹|叔|姨|舅|姑|爷|奶|姥|"
    r"[表堂][哥姐弟妹]|同事|同学|朋友|老师|邻居|店员|老板|司机|师傅|师父)"
)
_ORAL_OLD_V_BLOCK_RE = re.compile(r"^(?:先|后|再|又|也|都|并)")


def _explicit_oral_self_correction_conflict(
    selected_text: str, source_text: str, primary: str,
) -> bool:
    source = source_text.strip()
    if not source or selected_text.strip() != source or any(mark in source for mark in '“”"\'「」『』'):
        return False
    match = _ORAL_CORRECTION_RE.match(source)
    if not match:
        return False
    old_v, new_v = match.group("old_v"), match.group("new_v")
    if old_v == new_v or _ORAL_OLD_V_BLOCK_RE.search(old_v) or _ORAL_NEW_V_BLOCK_RE.search(new_v):
        return False
    return primary.strip().removesuffix("。") == match.group("clause")


_ROOM_BOOKING = re.compile(r"我把(?P<event>[^，,。；;]{1,20}?)(?:定|订|安排)在了?(?P<floor>[一二三四五六七八九十百\d]+楼)")
_ROOM_REPAIR = re.compile(
    r"(?:我)?(?:刚才|刚刚|刚)?(?:说岔了|说错了|记错了)[，,]我(?:其实)?改(?:到|在)了?"
    r"(?P<new>[一二三四五六七八九十百\d]+楼)[^，,。；;]{0,16}[，,]"
    r"(?P<old>[一二三四五六七八九十百\d]+楼)(?:没|没有)订[。！!]?"
)


_INLINE_REVISION = re.compile(
    r"(?:同时)?把(?:前面|刚才|上面)(?:提到)?的(数量|时间|日期)(?:更正|改)(?:成|为)([\u4e00-\u9fff\d]{1,6})"
)
_COUNT = re.compile(r"([一二两三四五六七八九1-9])([双对只张封件个本条台份幅盒])")
_RELATIVE_DAY = re.compile(r"前天|昨天|今天|明天|后天")


def _obsolete_or_cut_prefix(source: str, primary: str) -> bool:
    """Check literal prefixes only. Never infer a replacement from the suffix."""
    parts = re.split(r"[，,]", source.strip().removesuffix("。"), maxsplit=1)
    if len(parts) != 2 or parts[0] != primary.strip().removesuffix("。"):
        return False
    left, tail = parts
    if (left.startswith(("我如果", "我假如", "我要是")) and "就" not in left
            and re.fullmatch(r"[^，,。；;！？!?]*就[^，,。；;！？!?]+", tail)):
        return True
    for opening, closing in _QUOTE_PAIR_MAP.items():
        if (opening != closing and left.count(opening) == 1 and closing not in left
                and tail.endswith(closing) and tail.count(closing) == 1):
            return True
    revision = _INLINE_REVISION.fullmatch(tail)
    if not revision or not left.startswith("我") or _EVENT_NON_ASSERTION.search(left) or _EVENT_MIXED_ACTOR.search(left):
        return False
    kind, new = revision.groups()
    if kind == "数量":
        old = _COUNT.findall(left)
        if len(old) != 1 or not _COUNT.fullmatch(new) or old[0][1] != new[1]:
            return False
        digits = str.maketrans("一二两三四五六七八九", "1223456789")
        return old[0][0].translate(digits) != new[0].translate(digits)
    days = _RELATIVE_DAY.findall(left)
    return len(days) == 1 and bool(_RELATIVE_DAY.fullmatch(new)) and days[0] != new


# Only select text within one provider-cited sentence. These are proposals
# for the existing support request, never changes to a supported atom.
_UNSAFE_EXPANSION = re.compile(
    r"如果|要是|假如|也许|能否|是否|千万|别|勿|不要|不许|不用|不存|不记|不留|不保存|"
    r"删除|撤|收回|忘掉|更正|改为|改成|改口|说错|不对|其实|台词|转述|要求|请你|提醒|[吗呢]$"
)
_EVENT_PAIR = re.compile(r"([\u4e00-\u9fff]{3,36})[，,]([\u4e00-\u9fff]{3,38})。?")
_HELPING = re.compile(rf"我替({_KINSHIP})[提拿背扶拎举撑托捧扛]着([^他她我你和与跟的]{{1,8}})")
_NEUTRAL_QUALIFIERS = {
    "polarity": "unknown", "currentApplicability": "unknown", "superlativeAsserted": False,
    "strengthExpression": None, "place": None, "scenario": None,
    "validTime": {"start": None, "end": None, "expression": None, "precision": "unknown"},
}


def _event_shape(memory: Mapping[str, Any]) -> bool:
    return (
        memory.get("memoryKind") == "experience" and memory.get("factType") == "event"
        and memory.get("predicate") == "occurred" and memory.get("dimensions") == ["lifeEvents"]
        and memory.get("object") is None and isinstance(memory.get("summary"), str)
        and not memory.keys() - {"memoryKind", "factType", "predicate", "dimensions", "object",
                                 "summary", "qualifiers", "facets", "sourceTurnIndices", "_sourceEvidenceFragmentIds"}
    )


def _plain_event(memory: Mapping[str, Any]) -> bool:
    facets = memory.get("facets")
    return (_event_shape(memory) and isinstance(facets, Mapping)
            and memory.get("qualifiers", {}) in ({}, _NEUTRAL_QUALIFIERS)
            and not any(value for key, value in facets.items() if key != "confidence"))


def _coupled_event(first: str, tail: str) -> bool:
    """Literal first clause loses the outcome, referent, scope or a qualification."""
    if not first.startswith("我") or re.search(r"忘记|保密|隐私|不必|拒绝|不需要", tail):
        return False
    if tail.startswith(("后来", "最后", "最终")):
        return bool(re.search(r"本想|打算|没去|未能", first) and re.search(r"没|未|却|还是|赶上|终于", tail))
    if tail.startswith(("只是", "不过")):
        return bool(re.search(r"好|完|了", first) and re.search(r"还|仍|没|不|未", tail))
    addition = re.fullmatch(r"(?:同时|另外)把(.+)", tail)
    if not addition:
        return False
    second = addition[1]
    if (second.startswith(("它", "这件事", "那件事"))
            or re.search(r"听(?:到|见)[他她]说", first)
            or re.search(r"也一[起并]|只是怕|(?:没|未).+的另一|第[一二三四五六七八九十]+.+错", second)):
        return True
    # A repeated object, not a shared verb or just a shared character.
    obj = re.search(r"(?:完|好|了)([\u4e00-\u9fff]{2,10})$", first)
    return bool(obj and second.startswith(obj[1]))


def _beneficiary_event(first: str, tail: str) -> str | None:
    helping = _HELPING.fullmatch(first)
    if not helping or not re.fullmatch(r"[他她](?:把|差点|险些)[^他她我你]{3,28}", tail):
        return None
    person, obj = helping.groups()
    if (_MEANING_TARGET_RE.search(obj + tail) or _EVENT_NON_ASSERTION.search(first)
            or re.search(r"说|问|让|告诉|转告|以为|猜|好像|也许|可能|听说", tail)):
        return None
    gender = "她" if person.endswith(("姐", "妹", "姨", "姑", "妈", "母", "女儿")) else (
        "他" if person.endswith(("哥", "弟", "爸", "父", "儿子", "舅", "叔", "伯")) else None
    )
    if tail[0] == gender:
        return person + tail[1:]
    return None


def _paired_event(source: str) -> tuple[str, str] | None:
    pair = _EVENT_PAIR.fullmatch(source)
    if not pair or _UNSAFE_EXPANSION.search(source.rstrip("。")) or not declarative_part(source):
        return None
    return pair[1], pair[2]


def indivisible_live_event(source: str) -> bool:
    """Do not refine a rejected coupled event by cutting it at an arbitrary midpoint."""
    pair = _paired_event(source)
    return bool(pair and (_coupled_event(*pair) or _beneficiary_event(*pair))) or bool(_disputed_sentence(source))


def _missing_event(source: str, drafts: list[str]) -> tuple[int, str] | None:
    """Return a replacement slot (or the next slot) and the statement to review."""
    pair = _paired_event(source)
    if not pair:
        return None
    first, tail = pair
    if drafts == [first] and _coupled_event(first, tail):
        return 0, source
    if first in drafts:
        slot = 1 - drafts.index(first) if len(drafts) == 2 else 1
        other = _beneficiary_event(first, tail)
        if slot == len(drafts):
            return (slot, other + "。") if other else None
        if _has_bound_conflict([source], drafts[slot], source_turn_text=source):
            if other:
                return slot, other + "。"
            wrong = _claim(drafts[slot], allow_implicit=False)
            if (first.startswith("我把") and not _ACTOR_START.match(tail) and wrong
                    and _state_with_invented_actor(tail, wrong)):
                return slot, tail + "。"
    actor = _ACTOR_START.match(first)
    if (len(drafts) == 2 and actor and _KINSHIP_RE.fullmatch(actor[0])
            and first[actor.end():].startswith("把") and tail.startswith("我只")
            and tail.endswith(("他", "她")) and tail[:-1] + actor[0] in drafts):
        slot = 1 - drafts.index(tail[:-1] + actor[0])
        if _has_bound_conflict([source], drafts[slot], source_turn_text=source):
            return slot, first + "。"
    return None


_REPORTED_HEAD = re.compile(r"听[到见][他她]说(?:自己)?")
_GROUP_OBJECT = re.compile(
    r"(?:给|为|替|帮|加入|参加)([^，,。]{0,12}?(?:乐团|乐队|合唱团|剧团|舞团|球队|社团))"
    r"(?=录|演|拍|唱|写|排|[，,。]|$)"
)


def _reported_action(pair: tuple[str, str], primary: str) -> bool:
    """A subjectless continuation is not necessarily part of the reported speech."""
    first, tail = pair
    report = _REPORTED_HEAD.search(first)
    action = re.fullmatch(r"(?:同时|另外)(把.+)", tail)
    if not report or not action or not first.startswith("我"):
        return False
    value = primary.strip().removesuffix("。")
    if not value.endswith(action[1]):
        return False
    prefix = value[:-len(action[1])]
    return prefix in ("我", "他", "她", first[:report.end()], first[:report.end()].removesuffix("自己")) or (
        prefix.startswith(first) and bool(re.fullmatch(r"[，,](?:同时|另外)?[我他她]", prefix[len(first):]))
    )


def _literal_event_fields(memory: Mapping[str, Any], source: str) -> dict[str, Any]:
    """Remove only contradicted annotations, never their source words or other roles."""
    facets = memory.get("facets")
    qualifiers = memory.get("qualifiers", {})
    if not isinstance(facets, Mapping) or not isinstance(qualifiers, Mapping):
        return dict(memory)
    groups = {match[1] for match in _GROUP_OBJECT.finditer(source)}

    # Do not fuse the destination of one action with an unqualified entrance of another.
    def inferred_door(value):
        return (isinstance(value, str) and len(value) > 2 and value.endswith("门口") and value not in source
                and value[:-2] in re.split("[，,]", source, maxsplit=1)[0]
                and bool(re.search(r"[，,]我(?:只)?在门口", source)))

    changes = {}
    for key in ("people", "places"):
        items = facets.get(key)
        if not isinstance(items, list):
            continue
        kept = []
        for entry in items:
            if isinstance(entry, Mapping) and entry.get("sourceTurnIndices") == memory["sourceTurnIndices"]:
                value = entry.get("value")
                if isinstance(value, str) and (value in groups if key == "people" else inferred_door(value)):
                    continue
            kept.append(entry)
        if len(kept) != len(items):
            changes[key] = kept
    result = dict(memory)
    if changes:
        result["facets"] = {**facets, **changes}
    if inferred_door(qualifiers.get("place")):
        result["qualifiers"] = dict(qualifiers, place=None)
    return result


def _compatible_event_fields(memory: Mapping[str, Any], first: str) -> bool:
    """Scoped to verbatim extension, not actor substitution or cloning a new event."""
    facets = memory.get("facets")
    qualifiers = memory.get("qualifiers", {})
    if not isinstance(facets, Mapping) or not isinstance(qualifiers, Mapping):
        return False
    time = qualifiers.get("validTime", {})
    if not isinstance(time, Mapping) or qualifiers.keys() - _NEUTRAL_QUALIFIERS.keys():
        return False
    if (qualifiers.get("polarity") not in (None, "positive", "unknown")
            or qualifiers.get("currentApplicability") not in (None, "historical", "unknown")
            or any(qualifiers.get(k) for k in ("scenario", "strengthExpression", "superlativeAsserted"))
            or time.keys() - _NEUTRAL_QUALIFIERS["validTime"].keys()
            or time.get("start") or time.get("end") or time.get("precision") not in (None, "unknown")):
        return False
    for value in (qualifiers.get("place"), time.get("expression")):
        if value is not None and (not isinstance(value, str) or not value or value not in first):
            return False
    for key, entries in facets.items():
        if key == "confidence" or entries == []:
            continue
        if key not in _EVENT_OBJECTIVE_FACETS or not isinstance(entries, list):
            return False
        for item in entries:
            if (not isinstance(item, Mapping) or item.get("sourceTurnIndices") != memory["sourceTurnIndices"]
                    or item.get("evidenceMode") != "ownerStated" or not isinstance(item.get("value"), str)
                    or not item["value"] or item["value"] not in first):
                return False
    return True


def _reported_or_scoped_event(
    source: str, group: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    pair = _paired_event(source)
    if not pair:
        return group
    first, tail = pair
    cleaned = [_literal_event_fields(m, source) for m in group]
    if (not _coupled_event(first, tail) or _EVENT_HABIT_SOURCE.search(source)
            or re.search(_TIME_EXPR, tail) or not all(_compatible_event_fields(m, first) for m in cleaned)):
        return cleaned
    texts = [m["summary"].strip().removesuffix("。") for m in cleaned]
    proposed = dict(cleaned[0], summary=source)
    if len(cleaned) == 1:
        return [proposed] if texts[0] == first or _reported_action(pair, texts[0]) else cleaned

    # Reunite only the same citation and annotations. Never upgrade confidence.
    if (first not in texts or not _reported_action(pair, texts[1 - texts.index(first)])
            or cleaned[0].get("qualifiers") != cleaned[1].get("qualifiers")):
        return cleaned
    left, right = (dict(m["facets"]) for m in cleaned)
    a, b = left.pop("confidence", None), right.pop("confidence", None)
    if left != right:
        return cleaned
    if a != b:
        if not all(type(score) in (int, float) and 0 <= score <= 1 for score in (a, b)):
            return cleaned
        proposed["facets"] = dict(left, confidence=min(a, b))
    return [proposed]


def prepare_live_event_review(
    turns: list[dict[str, Any]], memories: list[dict[str, Any]], *, limit: int,
) -> list[dict[str, Any]]:
    """Keep original order, references and provider receipt; never borrow a peer's evidence."""
    if not memories or len(memories) > limit:
        return memories
    users = [turn for turn in turns if turn.get("role") == "user"]
    if not users or any(
        "_sourceStart" in t or owner_edit(t["text"])
        or re.search(r"说错|更正|改口|收回|撤回|别记|别存|不要记|不要存|忘掉", t["text"])
        for t in users
    ):
        return memories
    if any(not isinstance(m.get("sourceTurnIndices"), list) for m in memories):
        return memories
    catalog = build_live_memory_evidence_catalog([{**t, "text": t["text"].strip()} for t in turns])
    result = list(memories)
    merged = set()
    for evidence in catalog:
        source, index = evidence["text"], evidence["turnIndex"]
        owners = [i for i, m in enumerate(memories) if index in m["sourceTurnIndices"]]
        if not 1 <= len(owners) <= 2 or any(
            memories[i].get("sourceTurnIndices") != [index] or not _event_shape(memories[i])
            for i in owners
        ):
            continue
        group = [i for i in owners if memories[i].get("_sourceEvidenceFragmentIds") == [evidence["evidenceId"]]]
        if not group:
            continue
        full = turns[evidence["turnOrdinal"]]["text"].strip()
        if full == source and group == owners:
            original = [memories[i] for i in group]
            scoped = _reported_or_scoped_event(source, original)
            if scoped != original:
                if any(i not in group and str(m.get("summary", "")).strip().removesuffix("。") == source.removesuffix("。")
                       for i, m in enumerate(result)):
                    continue
                for i, item in zip(group, scoped):
                    result[i] = item
                merged.update(group[len(scoped):])
                continue
        if not all(_plain_event(memories[i]) for i in owners):
            continue
        drafts = [memories[i]["summary"].strip().removesuffix("。") for i in group]
        if full == source:
            if len(group) != len(owners):
                continue
            repair = _missing_event(source, drafts)
        elif (len(group) == 1 and len(owners) == 2 and len(source) <= 72
              and source.endswith("。") and full.endswith(source) and full.count("。") == 2
              and _INVERTED_ACTOR.fullmatch(source.rstrip("。"))
              and not _EVENT_NON_ASSERTION.search(full)
              and not _UNSAFE_EXPANSION.search(full) and not any(mark in full for mark in _REPAIR_QUOTE_MARKS)
              and _has_bound_conflict([source], drafts[0], source_turn_text=full)):
            # A separate, explicitly cited sentence names its own actor.
            repair = 0, source
        else:
            continue
        if not repair:
            continue
        slot, statement = repair
        if any(str(m.get("summary", "")).strip().removesuffix("。") == statement.removesuffix("。") for m in result):
            continue
        if slot < len(group):
            pos = group[slot]
            result[pos] = dict(memories[pos], summary=statement)
        elif len(result) < limit:
            result.append(dict(memories[group[0]], summary=statement))
    return [m for i, m in enumerate(result) if i not in merged]


def needs_event_scope_review(statement: str, evidence: Sequence[str]) -> bool:
    """A coupled sentence needs the same check whether quoted, paraphrased or split."""
    if len(evidence) != 1 or not (pair := _paired_event(evidence[0])):
        return False
    first, tail = pair
    value = statement.removesuffix("。")
    return (_coupled_event(first, tail)
            or value == _beneficiary_event(first, tail)
            or (value == tail and first.startswith("我把") and not _ACTOR_START.match(tail)
                and _STATE.fullmatch(tail) is not None))


def _explicit_detail_conflict(source: str, primary: str, correction: str | None) -> bool:
    """Only a bound, unambiguous assertion can contradict an otherwise supported draft."""
    if refused_event_start(source) == 0 or _obsolete_or_cut_prefix(source, primary):
        return True
    if any(m in source or m in primary for m in _NON_LITERAL_MARKERS) or _TURN_NO_WITHDRAW.search(source):
        return False
    # Conventional short name; an owner-defined name or a second institution
    # in the same evidence is not a unique alias binding.
    if (re.search(r"(?:^|去|到|在|从|往|进)国图(?!书)", primary)
            and "国图" not in source and "国家图书馆" not in source and source.count("图书馆") == 1
            and re.search(r"(?:首都|市|区|省|县|大学|学院|学校|社区)图书馆", source)):
        return True
    if correction and (repair := _ROOM_REPAIR.fullmatch(correction)):
        old, draft = _ROOM_BOOKING.search(source), _ROOM_BOOKING.search(primary)
        if (old and draft and old.groups() == draft.groups() and old["floor"] == repair["old"]
                and repair["old"] != repair["new"] and not re.search(r"曾经|原本|本来|原先|打算", primary)):
            return True
    return False


_FEELINGS = (
    re.compile(r"舍不得|不舍|难舍|留恋"),
    re.compile(r"高兴|开心|欣喜|喜悦|欢喜|快乐"),
    re.compile(r"伤心|难过|悲伤|难受"),
    re.compile(r"激动|兴奋|振奋"),
    re.compile(r"担心|担忧|忧虑|顾虑|不放心"),
)
_PARALLEL_ACTIONS = re.compile(
    r"我(?P<first>修好|修完|修复|修理|做好|完成)了(?P<object>[^，,。；;]{2,18})[，,]"
    r"(?:也|还|又)(?:给|替)(?P<who>[^，,。；;]{1,8}?)寄(?:去|出|送|走)?了(?P<item>[^，,。；;]{1,22})(?:[。；;]|$)"
)


_FEELING_NEGATION = re.compile(r"没|并不|不是|不再|不太|不(?:怎么|那么|觉得|感到)?$")
_FEELING_INTRO = re.compile(rf"^(?:(?:但是|但|同时|又|还|也)\s*)*(?:{_TIME_EXPR})?")


def _has_owner_feeling(drafts, feeling, original):
    beneficiary = re.search(r"(?:为|替)(老板|店主|" + _KINSHIP + r")", original)
    negated = bool(_FEELING_NEGATION.search(original[:feeling.search(original).start()]))
    for draft in drafts:
        for clause in _CLAUSE_SPLIT.split(draft):
            match = feeling.search(clause)
            if not match:
                continue
            prefix = clause[:match.start()]
            actor = _ACTOR_START.match(_FEELING_INTRO.sub("", prefix.strip()))
            if (actor and actor[0] != "我") or bool(_FEELING_NEGATION.search(prefix)) != negated:
                continue
            if beneficiary and not re.search(r"(?:为|替)" + re.escape(beneficiary[1]), prefix):
                continue
            return True
    return False


def _check_parallel_details(source: str, drafts: list[str]) -> None:
    """Check the surviving claims, not mere citation of a shared turn."""
    if (not drafts or any(m in source for m in _NON_LITERAL_MARKERS)
            or _TURN_NO_WITHDRAW.search(source) or owner_edit(source)):
        return
    if pair := re.search(rf"我(?:{_TIME_EXPR})?既([^，,。；;]{{1,32}})[，,](?:同时)?又([^，,。；;]{{1,40}})", source):
        sides = [[p for p in _FEELINGS if p.search(part)] for part in pair.groups()]
        if (all(len(side) == 1 for side in sides) and sides[0] != sides[1]
                and not re.search(r"没|并不|不是|不再|不太", pair[0])
                and not any((actor := _ACTOR_START.match(_FEELING_INTRO.sub("", side))) and actor[0] != "我"
                            for side in pair.groups())):
            for (feeling,), original in zip(sides, pair.groups()):
                if not _has_owner_feeling(drafts, feeling, original):
                    raise _invalid("factWithoutFinalDraft")
    if pair := _PARALLEL_ACTIONS.search(source):
        action = r"修" if pair["first"].startswith("修") else r"做|完成"
        first = pair["object"].split("的")[-1]
        def normalized(value: str) -> str:
            return value.replace("爸妈", "父母").translate(str.maketrans("一二两三四五六七八九", "1223456789"))
        recipient = normalized(pair["who"])
        item = normalized(pair["item"])
        if not (any(first in d and re.search(action, d) for d in drafts)
                and any(recipient in d and item in d and re.search(r"寄|邮递", d)
                        for d in map(normalized, drafts))):
            raise _invalid("factWithoutFinalDraft")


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
    user_texts = {
        turn["index"]: str(turn.get("text") or "").strip()
        for turn in turns if isinstance(turn, Mapping) and turn.get("role") == "user"
    }
    # Match the adapter's normalization so leading whitespace does not rebind IDs.
    catalog = {
        fragment["evidenceId"]: fragment
        for fragment in build_live_memory_evidence_catalog([
            {**turn, "text": str(turn.get("text") or "").strip()} for turn in turns
        ])
    }
    memory_reviews: dict[int, tuple[str, tuple[int, ...]]] = {}
    selected_texts: dict[int, list[str]] = {}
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
        selected_texts[memory_index] = _selected_support_texts(
            memory=memories[memory_index], supporting=unique_supporting,
            source_indices=source_indices, source_indices_by_projection=source_indices_by_projection,
            catalog=catalog, user_texts=user_texts,
        )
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

    # Preserve the provider's original assessment. Only the publication view
    # applies a locally provable contradiction, with existing coverage gates.
    effective_reviews = dict(memory_reviews)
    next_user_text = dict(zip(user_texts, tuple(user_texts.values())[1:]))
    next_correction = {i: user_texts[j] for i, j in zip(user_texts, tuple(user_texts)[1:])
                       if speech_acts[j] == "correction"}
    for index, (verdict, supporting) in memory_reviews.items():
        memory = memories[index]
        # A question-only citation cannot borrow a different fact in the
        # same turn. Leave that fact subject to the usual coverage check.
        if (verdict == "supported" and any(key in memory for key in _EVENT_ID_KEYS)
                and not any(declarative_part(text) for text in selected_texts[index])
                and any(declarative_part(user_texts[i]) for i in supporting)):
            effective_reviews[index] = ("unsupported", ())
            continue
        if verdict == "supported" and any(_disputed_sentence(text) for text in selected_texts[index]):
            effective_reviews[index] = ("unsupported", ())
            continue
        primary = memory.get(_PRIMARY_FIELDS.get(memory.get("memoryKind"), ""))
        single_unprojected_source = (
            len(supporting) == 1
            and not atom_scoped
            and source_index_by_projected_index is None
        )
        if verdict == "supported" and isinstance(primary, str) and (
            (len(supporting) == 1 and len(selected_texts[index]) == 1
             and (pair := _paired_event(selected_texts[index][0])) and _reported_action(pair, primary))
            or (len(supporting) == 1 and len(memory["sourceTurnIndices"]) == 1
             and _explicit_detail_conflict(user_texts[supporting[0]], primary, next_correction.get(supporting[0])))
            or _preference_scope_conflict(selected_texts[index], primary, memory)
            or _has_bound_conflict(
                selected_texts[index], primary,
                next_user_text=next_user_text.get(supporting[0]) if single_unprojected_source else None,
                source_turn_text=user_texts.get(supporting[0]) if single_unprojected_source else None,
            ) or (
                single_unprojected_source and len(memory["sourceTurnIndices"]) == 1
                and _explicit_withdrawal_conflict(user_texts[supporting[0]], selected_texts[index], primary)
            )
        ):
            effective_reviews[index] = ("unsupported", ())
    if not atom_scoped and source_index_by_projected_index is None:
        for index, (verdict, supporting) in list(effective_reviews.items()):
            if verdict != "supported" or len(supporting) != 1 or len(selected_texts[index]) != 1:
                continue
            memory = memories[index]
            if set(memory.get("sourceTurnIndices", ())) != {supporting[0]}:
                continue
            primary = memory.get(_PRIMARY_FIELDS.get(memory.get("memoryKind"), ""))
            if isinstance(primary, str) and (
                _meaning_has_aborted_follow_conflict(
                    selected_texts[index][0], user_texts[supporting[0]], primary, memory.get("qualifiers"),
                    next_user_text=next_user_text.get(supporting[0]),
                )
                or (
                    speech_acts.get(supporting[0]) == "correction"
                    and _explicit_oral_self_correction_conflict(
                        selected_texts[index][0], user_texts[supporting[0]], primary,
                    )
                )
            ):
                effective_reviews[index] = ("unsupported", ())
    # Apply explicit money-refusal vetoes separately without altering the
    # original bound-conflict call, atom ownership, or projection scope.
    if not atom_scoped and source_index_by_projected_index is None:
        next_user_index = dict(zip(user_texts, tuple(user_texts)[1:]))
        for index, (verdict, supporting) in memory_reviews.items():
            if effective_reviews[index][0] != "supported":
                continue
            memory = memories[index]
            primary = memory.get(_PRIMARY_FIELDS.get(memory.get("memoryKind"), ""))
            if not isinstance(primary, str):
                continue
            has_fragments = any(
                key in memory for key in ("_sourceEvidenceFragmentIds", "evidenceFragmentIds")
            )
            if len(supporting) == 1:
                target_index = supporting[0]
                adjacent_text = next_user_text.get(target_index)
            elif len(supporting) == 2:
                first, second = supporting
                if next_user_index.get(first) == second and _is_money_refusal_only(user_texts[second]):
                    target_index, adjacent_text = first, user_texts[second]
                elif next_user_index.get(second) == first and _is_money_refusal_only(user_texts[first]):
                    target_index, adjacent_text = second, user_texts[first]
                else:
                    continue
            else:
                continue
            if _has_refused_money_amount(
                user_texts[target_index],
                primary,
                next_user_text=adjacent_text,
                selected_fragments=selected_texts[index] if has_fragments else None,
            ):
                effective_reviews[index] = ("unsupported", ())
    if atom_scoped:
        retained_atoms = {
            str(atom_id) for index, (verdict, _) in effective_reviews.items() if verdict == "supported"
            for atom_id in memories[index].get("_atomIds", ()) if str(atom_id)
        }
        if set(expected_atom_ids) - retained_atoms:
            raise _invalid("factWithoutFinalDraft")
    elif fact_bearing_indices - {
        turn_index for verdict, supporting in effective_reviews.values() if verdict == "supported"
        for turn_index in supporting
    } - superseded_indices:
        raise _invalid("factWithoutFinalDraft")

    # A resolved atom already has an owner and cannot be silently retired here.
    dropped, controls = (set(), set())
    if not atom_scoped and source_index_by_projected_index is None:
        dropped, controls = _empty_repairs(turns, memories, effective_reviews)
    if dropped:
        remaining = {
            turn_index for index, (verdict, supporting) in effective_reviews.items()
            if verdict == "supported" and index not in dropped for turn_index in supporting
        }
        controls -= remaining
        # A mixed turn still needs its own substantive draft or a valid
        # supersession. Do not let the filler satisfy the coverage requirement.
        if fact_bearing_indices - controls - remaining - superseded_indices:
            raise _invalid("factWithoutFinalDraft")
    supported = []
    final_claims: dict[int, list[str]] = {}
    for index, memory in enumerate(memories):
        verdict, supporting = effective_reviews[index]
        if verdict != "supported" or index in dropped:
            continue
        if not any(declarative_part(user_texts[i]) for i in supporting):
            if atom_scoped:
                raise _invalid("factWithoutFinalDraft")
            controls.update(supporting)
            continue
        supported.append(_isolate_unsupported_event_facets(
            memory=memory,
            supporting=supporting,
            speech_acts=speech_acts,
            user_texts=user_texts,
            selected=selected_texts[index],
            catalog=catalog,
            enabled=not atom_scoped and source_index_by_projected_index is None,
        ))
        claim = supported[-1].get(_PRIMARY_FIELDS.get(memory.get("memoryKind"), ""))
        if isinstance(claim, str):
            for i in supporting:
                final_claims.setdefault(i, []).append(claim)
    if not atom_scoped:
        for i, claims in final_claims.items():
            _check_parallel_details(user_texts[i], claims)
    assessments = [
        {**item, "speechAct": "conversationControl"} if item["turnIndex"] in controls else dict(item)
        for item in raw_turn_reviews
    ]
    return supported, assessments
