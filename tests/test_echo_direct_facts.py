import json
from types import SimpleNamespace
import unittest

from app.core.config import Settings
from app.services.deepseek import DeepSeekEchoAnswerProxy

MEMORY_CONTEXT = (
    "[confirmed-memory:mem-1|experience]\n"
    "我的第一本画册叫《纸船笔记》，第一张样张寄给了当年借我雨伞的那位学生，第二张留给了阿宁。\n"
    'referenceContext={"scopes":["scope-a"],"objectLabel":null,"referential":true}\n\n'
    "[confirmed-memory:mem-2|experience]\n"
    "2012年，我在海边车站的候车厅碰到一位背画夹的插画师。她提起当年借伞的事，我才认出这是学生林川。\n"
    'referenceContext={"scopes":["scope-b"],"objectLabel":null,"referential":true}'
)

CROSS_PERSON_CONTEXT = (
    "[confirmed-memory:mem-1|experience]\n"
    "我的第一本画册叫《纸船笔记》，第一张样张寄给了当年借我雨伞的那位学生，第二张留给了阿宁。\n"
    'referenceContext={"scopes":["scope-a"],"objectLabel":null,"referential":true}\n\n'
    "[confirmed-memory:mem-3|experience]\n"
    "2012年，我在海边车站碰到当插画师的学生周岚。借我雨伞的是另一个学生林川。\n"
    'referenceContext={"scopes":["scope-c"],"objectLabel":null,"referential":false}'
)

GROUP_CONTEXT = (
    "[confirmed-memory-group:grp-1|experience]\n"
    "2016年，我在书展遇到学生林川。"
)

HINT_MARKER = "【答题格式】"
QUESTION_MARKER = "【用户问题】\n"
PUBLIC_MARKER = "【公共查询资料（非私人记忆）】\n"


def _proxy() -> DeepSeekEchoAnswerProxy:
    return DeepSeekEchoAnswerProxy(
        Settings(
            deepseek_base_url="https://example.test/v1/chat/completions",
            deepseek_api_key="test-key",
        )
    )


def _build(
    query: str,
    *,
    context: str = MEMORY_CONTEXT,
    persona_scope: str = "personal",
    persona_name: str = "",
    recent_turns=None,
    requires_authorized_memory=False,
    public_information=None,
):
    return _proxy().build_request(
        query=query,
        generation_context=context,
        persona_scope=persona_scope,
        persona_name=persona_name,
        recent_turns=recent_turns or [],
        requires_authorized_memory=requires_authorized_memory,
        time_zone="Asia/Shanghai",
        public_information=public_information,
    )


def _assert_protocol_intact(request: dict, query: str, context: str, recent_turns=None):
    payload = request["json"]
    assert request["url"] == "https://example.test/v1/chat/completions"
    assert request["headers"]["Authorization"] == "Bearer test-key"
    assert payload["model"] == "deepseek-v4-flash"
    assert payload["thinking"] == {"type": "disabled"}
    assert payload["temperature"] == 0.2
    assert payload["max_tokens"] == 512
    assert len(payload["messages"]) == 2
    assert payload["messages"][0]["role"] == "system"
    assert payload["messages"][1]["role"] == "user"

    system_content = payload["messages"][0]["content"]
    user_content = payload["messages"][1]["content"]
    assert HINT_MARKER not in system_content
    assert user_content.endswith(QUESTION_MARKER + query)
    expected_memory = context.strip() or "（当前没有可用于回答的已授权记忆）"
    assert f"【已授权记忆】\n{expected_memory}\n\n" in user_content
    expected_turns = (
        json.dumps(recent_turns, ensure_ascii=False, separators=(",", ":"))
        if recent_turns
        else "（无）"
    )
    assert f"【本次会话最近对话（仅用于理解当前语境）】\n{expected_turns}\n\n" in user_content
    return user_content


def _extract_hint(user_content: str) -> str:
    public_idx = user_content.index(PUBLIC_MARKER)
    hint_idx = user_content.index(HINT_MARKER)
    question_idx = user_content.index(QUESTION_MARKER)
    assert public_idx < hint_idx < question_idx
    return user_content[hint_idx:question_idx]


class TestEchoDirectFacts(unittest.TestCase):
    def test_positive_cases_inject_conditional_hint_before_question(self):
        recent = [
            {"role": "user", "text": "今天我做了一枚布书签。"},
            {"role": "assistant", "text": "你给它配了什么图案？"},
        ]
        cases = [
            ("我的第一本画册，第一张样张寄给了谁？我说错了，我问的是第二张留给了谁。", MEMORY_CONTEXT, []),
            ("林川现在做什么工作？不，我不问现在，只问 2012 年他是做什么的？", MEMORY_CONTEXT, []),
            ("我那个学生是谁？我指的是当年借我雨伞的那一位。", MEMORY_CONTEXT, []),
            ("我说错了，我做的是一盏纸灯，上面画了一片枫叶。", MEMORY_CONTEXT, recent),
            ("我的第一本画册的第一张样张寄给了谁？他后来做什么工作？", MEMORY_CONTEXT, []),
            ("我的第一本画册的第一张样张寄给了谁？他后来做什么工作？", CROSS_PERSON_CONTEXT, []),
            ("他后来做什么工作，现在呢？", MEMORY_CONTEXT, []),
            ("谁送的？送了几张？", MEMORY_CONTEXT, []),
            ("班长是谁，他住在哪条路？", MEMORY_CONTEXT, []),
            ("谁送的，收到了吗？", MEMORY_CONTEXT, []),
            ("他在哪上班，还养了几只猫？", MEMORY_CONTEXT, []),
            ("我说错了，我做的是台灯，别把这句话记下来。", MEMORY_CONTEXT, recent),
            ("谁借我雨伞？", GROUP_CONTEXT, []),
        ]
        for query, context, turns in cases:
            request = _build(query, context=context, recent_turns=turns)
            user_content = _assert_protocol_intact(request, query, context, turns)
            hint = _extract_hint(user_content)
            assert "先排除改口作废的问法" in hint
            assert "余下逐项回答" in hint
            assert "只问是谁时只说姓名" in hint
            assert "问职业答“年份，姓名是职业”" in hint
            assert "不把相遇地点当单位" in hint
            assert "明确任职可留，问单位无则无法确认" in hint
            assert "跨人不得借用职业" in hint
            assert "未问现在不补现职；问现职依原规则" in hint
            assert "要求别记时不复述该项，另问照答" in hint
            assert "独问身份" not in hint
            assert "问“后来”时不补写“现在”" not in hint
            for forbidden_term in ("纸船笔记", "林川", "周岚", "阿宁", "插画师", "候车厅", "雨伞", "纸灯", "枫叶"):
                assert forbidden_term not in hint

    def test_structured_personal_and_unavailable_public_keep_hint(self):
        query = "我那个学生是谁？他后来做什么工作？"
        unavailable_public = SimpleNamespace(status="unavailable", prompt_data=lambda: "（实时查询不可用）")
        request = _build(
            query,
            requires_authorized_memory=True,
            public_information=unavailable_public,
        )
        assert request["json"]["response_format"] == {"type": "json_object"}
        user_content = _assert_protocol_intact(request, query, MEMORY_CONTEXT)
        assert "（实时查询不可用）\n\n" + HINT_MARKER in user_content
        _extract_hint(user_content)

    def test_negative_family_scope_unchanged(self):
        query = "我那个学生是谁？他后来做什么工作？"
        request = _build(query, persona_scope="family", persona_name="外婆")
        user_content = _assert_protocol_intact(request, query, MEMORY_CONTEXT)
        assert HINT_MARKER not in user_content
        assert "（未执行实时查询）\n\n" + QUESTION_MARKER + query in user_content

    def test_negative_public_available_and_public_query_unchanged(self):
        available_public = SimpleNamespace(status="available", prompt_data=lambda: "公开百科资料")
        request = _build("林川现在做什么工作？", public_information=available_public)
        user_content = _assert_protocol_intact(request, "林川现在做什么工作？", MEMORY_CONTEXT)
        assert HINT_MARKER not in user_content
        assert "公开百科资料\n\n" + QUESTION_MARKER in user_content

        weather_request = _build("今天天气怎么样？")
        weather_content = _assert_protocol_intact(weather_request, "今天天气怎么样？", MEMORY_CONTEXT)
        assert HINT_MARKER not in weather_content

    def test_negative_empty_or_nonformal_context_unchanged(self):
        for context in ("", "[kbFact] 2012年林川在海边车站。"):
            request = _build("我那个学生是谁？他后来做什么工作？", context=context)
            user_content = _assert_protocol_intact(request, "我那个学生是谁？他后来做什么工作？", context)
            assert HINT_MARKER not in user_content

    def test_negative_long_and_unrelated_queries_unchanged(self):
        queries = [
            "我那个学生是谁？请详细说说当时的经过。",
            "他后来做什么工作？请展开讲讲并说明依据。",
            "请逐字复述他关于工作的原话。",
            "我说错了，改成昨天的版本，能解释一下吗？",
            "帮我写一段关于那个学生的介绍。",
            "我第一次去海边是哪一年？",
        ]
        for query in queries:
            request = _build(query)
            user_content = _assert_protocol_intact(request, query, MEMORY_CONTEXT)
            assert HINT_MARKER not in user_content
            assert "（未执行实时查询）\n\n" + QUESTION_MARKER + query in user_content

    def test_dual_identity_occupation_binary_rule_shared_and_scoped(self):
        same_person_context = (
            "[confirmed-memory:syn-a1|experience]\n"
            "我那套茶具的第一只杯子送给了当年帮我搬木箱的那位学徒。\n"
            'referenceContext={"scopes":["s-1"],"objectLabel":null,"referential":true}\n\n'
            "[confirmed-memory:syn-a2|experience]\n"
            "2014年，我在镇上站台遇到一位背工具包的钟表匠。她提起当年搬木箱的事，我才认出这是学徒陈禾。\n"
            'referenceContext={"scopes":["s-2"],"objectLabel":null,"referential":true}'
        )
        other_person_context = (
            "[confirmed-memory:syn-a1|experience]\n"
            "我那套茶具的第一只杯子送给了当年帮我搬木箱的那位学徒。\n"
            'referenceContext={"scopes":["s-1"],"objectLabel":null,"referential":true}\n\n'
            "[confirmed-memory:syn-a3|experience]\n"
            "2014年，我在镇上站台遇到当钟表匠的学徒许宁。帮我搬木箱的是另一个学徒陈禾。\n"
            'referenceContext={"scopes":["s-3"],"objectLabel":null,"referential":false}'
        )
        dual_query = "我那套茶具的第一只杯子送给了谁？他后来做什么工作？"
        binary_rule_marker = "连问身份与职业时二选一："
        expected_rule = (
            "连问身份与职业时二选一：同段若职业属于甲、目标是另一人乙，"
            "输出“乙。乙的职业无法确认。”（有其他直接证据仍照答）；"
            "同段若某职业后来认出是乙，方可答乙有此职业。"
        )

        req_same = _build(dual_query, context=same_person_context)
        req_other = _build(dual_query, context=other_person_context)
        user_same = _assert_protocol_intact(req_same, dual_query, same_person_context)
        user_other = _assert_protocol_intact(req_other, dual_query, other_person_context)
        hint_same = _extract_hint(user_same)
        hint_other = _extract_hint(user_other)

        self.assertEqual(hint_same, hint_other)
        self.assertTrue(hint_same.endswith(expected_rule + "\n\n"))
        self.assertIn("职业属于甲、目标是另一人乙", hint_same)
        self.assertIn("乙。乙的职业无法确认。", hint_same)
        self.assertIn("有其他直接证据仍照答", hint_same)
        self.assertIn("某职业后来认出是乙", hint_same)
        self.assertIn("方可答乙有此职业", hint_same)
        self.assertNotIn(
            binary_rule_marker,
            req_same["json"]["messages"][0]["content"],
        )
        self.assertEqual(
            req_same["json"]["messages"][0]["content"],
            req_other["json"]["messages"][0]["content"],
        )
        for forbidden in ("茶具", "木箱", "陈禾", "许宁", "钟表匠", "2014", "站台", "何苗", "李欣", "护士", "2007"):
            self.assertNotIn(forbidden, hint_same)

        alt_dual_query = "我那套茶具的第一只杯子送给了谁？对方后来从事什么工作？"
        alt_req = _build(alt_dual_query, context=other_person_context)
        alt_hint = _extract_hint(_assert_protocol_intact(alt_req, alt_dual_query, other_person_context))
        self.assertEqual(alt_hint, hint_same)

        # Other direct-fact queries must keep the base hint without the binary rule.
        hint_without_binary_queries = [
            "陈禾现在做什么工作？",
            "陈禾现在做什么工作？不，我不问现在，只问 2014 年他是做什么的？",
            "我那个学徒是谁？我指的是当年帮我搬木箱的那一位。",
            "我说错了，我做的是一个木勺，上面刻了一片竹叶。",
            "班长是谁，他住在哪条路？",
            "他后来做什么工作，现在呢？",
        ]
        for query in hint_without_binary_queries:
            req = _build(query, context=other_person_context)
            content = _assert_protocol_intact(req, query, other_person_context)
            hint = _extract_hint(content)
            self.assertNotIn(binary_rule_marker, hint)
            self.assertFalse(hint.endswith(expected_rule + "\n\n"))

        # Long, non-personal, and public-available dual queries must stay unchanged.
        long_req = _build("我那个学徒是谁？他后来做什么工作？请详细说说。", context=other_person_context)
        long_content = _assert_protocol_intact(
            long_req, "我那个学徒是谁？他后来做什么工作？请详细说说。", other_person_context
        )
        self.assertNotIn(HINT_MARKER, long_content)
        self.assertNotIn(binary_rule_marker, long_content)

        family_req = _build(dual_query, context=other_person_context, persona_scope="family", persona_name="外公")
        family_content = _assert_protocol_intact(family_req, dual_query, other_person_context)
        self.assertNotIn(HINT_MARKER, family_content)
        self.assertNotIn(binary_rule_marker, family_content)

        available_public = SimpleNamespace(status="available", prompt_data=lambda: "公开百科资料")
        public_req = _build(dual_query, context=other_person_context, public_information=available_public)
        public_content = _assert_protocol_intact(public_req, dual_query, other_person_context)
        self.assertNotIn(HINT_MARKER, public_content)
        self.assertNotIn(binary_rule_marker, public_content)


if __name__ == "__main__":
    unittest.main()
