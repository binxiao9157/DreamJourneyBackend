"""Contract and counterexample tests for grounded narration in Echo build_request."""

from __future__ import annotations

from types import SimpleNamespace
import unittest
from unittest.mock import patch

from app.services import deepseek as deepseek_module

FORMAL_CONTEXT = (
    "[confirmed-memory:synthetic-0|experience]\n"
    "我的第一本童话叫《河里的邮局》，头一篇是在末班渡船上写完的。\n"
    'referenceContext={"scopes":["s0"],"objectLabel":null,"referential":false}'
)
FORBIDDEN_TERMS = ("布书签", "木书签", "手工教室", "银杏叶", "不费太多料", "做起来不复杂", "更结实", "更有质感")
GROUNDING_MARKERS = ("承接本人叙述", "不否定", "难度", "用料", "感受", "动机", "原因", "性质", "评价", "应该", "建议", "想象", "公共知识", "中性追问")
OLD_BLANKET = "再用常识或自然对话直接回应"
HINT_MARKER = "【答题格式】"
NARRATION_MARKER = "【本轮回复要求】"
PUBLIC_MARKER = "【公共查询资料（非私人记忆）】\n"
QUESTION_MARKER = "【用户问题】\n"
NARRATION_HINT_MARKERS = (
    "本轮最高优先级",
    "已明确的事实及自述感受、评价即止",
    "第二人称“你”",
    "禁止另加无据评价、推断、猜测和自行发问",
    "更正时不重复作废内容，只简述更正后内容并保留否定与限定",
    "要求别记时只回应听到要求，不承诺记住、不记、保存或删除，也不复述该项",
    "若确实提问、要求建议、想象、公共知识或有据展开，则按真实需求答全，不强制复述",
    "纯陈述终点：一句转述原句，去感官引导，勿添完成时间；无评止于事实句号，有感受完整保留。",
)
GUARDED_SYSTEM_CONTRADICTIONS = ("加一句简短追问", "可中性追问", "一到三句", "避免逐字照搬记忆原文")
GUARDED_SYSTEM_ENDPOINT_MARKERS = (
    "完成时间",
    "不加感官揣测引导或中性追问",
    "仅要求别记时只回“我听到了你的要求。”，勿承诺。",
    "普通讲述以一句第二人称转述原句为终点，无评价到事实即句号结束，有明确感受完整保留。",
    "普通陈述不展开、不续句，勿主动推动对话。",
)
UNGROUNDED_LEAK_TERMS = FORBIDDEN_TERMS + ("相框", "桌布", "窗台", "听起来")


def _req(query: str, *, context: str = "", scope: str = "personal", required: bool = False, dialogue: bool = False, **extra):
    settings = SimpleNamespace(
        deepseek_base_url="https://example.invalid/v1/chat/completions",
        deepseek_api_key="test-key",
        owner_truth_memory_dialogue_enabled=dialogue,
    )
    proxy = deepseek_module.DeepSeekEchoAnswerProxy(settings)
    return proxy.build_request(
        query=query, generation_context=context, persona_scope=scope,
        requires_authorized_memory=required, time_zone="Asia/Shanghai", **extra,
    )


def _sys(request: dict) -> str:
    return request["json"]["messages"][0]["content"]


def _user(request: dict) -> str:
    return request["json"]["messages"][1]["content"]


def _extract_hint(user: str, marker: str = NARRATION_MARKER) -> str:
    public_idx = user.index(PUBLIC_MARKER)
    hint_idx = user.index(marker)
    question_idx = user.index(QUESTION_MARKER)
    assert public_idx < hint_idx < question_idx
    return user[hint_idx:question_idx]


class EchoGroundedNarrationTests(unittest.TestCase):
    def _assert_guarded(self, system: str) -> None:
        self.assertNotIn(OLD_BLANKET, system)
        self.assertEqual([m for m in GROUNDING_MARKERS if m not in system], [])
        self.assertEqual([m for m in GUARDED_SYSTEM_ENDPOINT_MARKERS if m not in system], [])
        self.assertEqual([m for m in GUARDED_SYSTEM_CONTRADICTIONS if m in system], [])
        self.assertEqual([t for t in UNGROUNDED_LEAK_TERMS if t in system], [])

    def _assert_user_guarded(self, request: dict, query: str, *, standalone: bool = True) -> str:
        messages = request["json"]["messages"]
        self.assertEqual([m["role"] for m in messages], ["system", "user"])
        self.assertNotIn(HINT_MARKER, messages[0]["content"])
        self.assertNotIn(NARRATION_MARKER, messages[0]["content"])
        user = messages[1]["content"]
        self.assertTrue(user.endswith(QUESTION_MARKER + query))
        marker = NARRATION_MARKER if standalone else HINT_MARKER
        other_marker = HINT_MARKER if standalone else NARRATION_MARKER
        self.assertNotIn(other_marker, user)
        hint = _extract_hint(user, marker)
        self.assertEqual(hint.count(marker), 1)
        self.assertEqual([m for m in NARRATION_HINT_MARKERS if m not in hint], [])
        self.assertEqual([t for t in UNGROUNDED_LEAK_TERMS if t in hint], [])
        if standalone:
            self.assertTrue(0 < len(hint) <= 220)
        return hint

    def _assert_unguarded(self, system: str) -> None:
        self.assertNotIn("承接本人叙述", system)
        self.assertNotIn("感官揣测引导", system)
        self.assertNotIn("纯陈述终点", system)
        self.assertEqual([m for m in GUARDED_SYSTEM_CONTRADICTIONS if m not in system and m != "可中性追问"], [])
        self.assertEqual([t for t in FORBIDDEN_TERMS if t in system], [])

    def _assert_user_unguarded(self, request: dict) -> None:
        user = _user(request)
        self.assertNotIn(NARRATION_MARKER, user)
        self.assertNotIn("本轮最高优先级", user)
        self.assertNotIn("已明确的事实及自述感受、评价即止", user)

    def test_narration_statements_and_dialogue_mode_are_guarded_universally(self) -> None:
        cases = (
            (False, "", "今天我在手工教室做了一枚布书签。", False),
            (False, FORMAL_CONTEXT, "今天我在手工教室做了一枚布书签。", False),
            (False, "", "今天我在手工教室做了一枚布书签，你觉得做起来难不难？", False),
            (False, "", "刚才我做的那枚布书签好看吗？我说错了，其实是木书签。", False),
            (True, "", "今天傍晚我在公园里画了一张小草图。", False),
            (True, FORMAL_CONTEXT, "今天傍晚我在公园里画了一张小草图。", False),
            (False, "", "刚才我顺手折了一只纸船。", True),
        )
        for dialogue, context, query, repair in cases:
            with self.subTest(dialogue=dialogue, has_ctx=bool(context), repair=repair):
                req = _req(query, context=context, dialogue=dialogue, open_domain_repair=repair)
                self.assertNotIn("response_format", req["json"])
                self._assert_guarded(_sys(req))
                self._assert_user_guarded(req, query)
                if not dialogue:
                    self.assertIn("仅在明确问公共知识、建议或想象时用常识", _sys(req))
                if repair:
                    self.assertIn("上一次回答错误输出了<MEMORY_GAP>", _sys(req))
        first_query = "早上我在阳台修剪了两盆薄荷。"
        second_query = "午后我试着用旧罐子种了几颗蒜瓣。"
        first_req = _req(first_query)
        second_req = _req(second_query)
        self.assertEqual(_sys(first_req), _sys(second_req))
        self.assertEqual(
            self._assert_user_guarded(first_req, first_query),
            self._assert_user_guarded(second_req, second_query),
        )

    def test_correction_dont_record_and_open_expression_contracts(self) -> None:
        corr_query = "我说错了，我做的是一枚木书签，上面画了一片银杏叶。"
        corr = _req(
            corr_query, context=FORMAL_CONTEXT,
            recent_turns=[{"role": "user", "text": "今天我在手工教室做了一枚布书签。"}],
        )
        self._assert_guarded(_sys(corr))
        corr_hint = self._assert_user_guarded(corr, corr_query, standalone=False)
        self.assertIn("仅更正时简短复述更正内容", corr_hint)
        dont_query = "我刚说的这句不要记下来。"
        dont = _req(dont_query, context=FORMAL_CONTEXT)
        self._assert_guarded(_sys(dont))
        self.assertIn("禁止承诺记住、不记、保存、修改或删除", _sys(dont))
        self._assert_user_guarded(dont, dont_query)
        for query in (
            "周末想练手做点小物，你有什么入门建议吗？",
            "假如我把书桌改成立式的，大概会是什么感觉？",
            "今天做的菜我觉得偏咸，但自己还挺喜欢。",
            "昨晚试着拼了小木架，过程有点费劲，但拼完挺高兴。",
        ):
            with self.subTest(query=query):
                req = _req(query)
                self.assertIn("不得输出<MEMORY_GAP>", _sys(req))
                self._assert_guarded(_sys(req))
                self._assert_user_guarded(req, query)
        expand_query = "我刚把书柜整理完，顺便展开说说防潮要注意什么。"
        expand_req = _req(expand_query)
        self.assertIn("不得输出<MEMORY_GAP>", _sys(expand_req))
        self._assert_guarded(_sys(expand_req))
        self._assert_user_unguarded(expand_req)

    def test_fact_questions_and_occupation_checks_omit_narration_guard(self) -> None:
        structured = _req("我的第一本童话叫什么名字？", context=FORMAL_CONTEXT, required=True)
        self.assertEqual(structured["json"]["response_format"], {"type": "json_object"})
        self.assertIn('{"answer":null}', _sys(structured))
        self._assert_unguarded(_sys(structured))
        self._assert_user_unguarded(structured)
        no_data = _req("我小时候最喜欢的玩具是什么？", required=True)
        self.assertIn("必须在回答开头输出<MEMORY_GAP>", _sys(no_data))
        self._assert_unguarded(_sys(no_data))
        self._assert_user_unguarded(no_data)
        for query in (
            "我的第一本童话，第一本样书寄给了谁？我说错了，我问的是第二本留给了谁。",
            "我那个学生是谁？我指的是当年跑到窗外帮我捡黑板擦的那一位。",
        ):
            with self.subTest(query=query, dialogue=False):
                req = _req(query, context=FORMAL_CONTEXT)
                self._assert_unguarded(_sys(req))
                self._assert_user_unguarded(req)
                self.assertIn(OLD_BLANKET, _sys(req))
            with self.subTest(query=query, dialogue=True):
                req = _req(query, context=FORMAL_CONTEXT, dialogue=True)
                self._assert_unguarded(_sys(req))
                self._assert_user_unguarded(req)
        for query in (
            "今天我在手工教室做了一枚布书签，你觉得做起来难不难？",
            "禾苗现在做什么工作？不，我不问现在，只问 2007 年他是做什么的？",
        ):
            with self.subTest(query=query, branch="formal_question"):
                req = _req(query, context=FORMAL_CONTEXT)
                self.assertIn("日常或公共问题直接回应，不带出私人经历", _sys(req))
                self.assertNotIn(OLD_BLANKET, _sys(req))
                self._assert_unguarded(_sys(req))
                self._assert_user_unguarded(req)
                dialogue_req = _req(query, context=FORMAL_CONTEXT, dialogue=True)
                self._assert_unguarded(_sys(dialogue_req))
                self._assert_user_unguarded(dialogue_req)
        job = _req("我第一本童话的第一本样书寄给了谁？他后来做什么工作？", context=FORMAL_CONTEXT)
        self.assertIn("【身份与职业分开核对】", _sys(job))
        self._assert_unguarded(_sys(job))
        self._assert_user_unguarded(job)
        job_no_qmark = _req("禾苗现在做什么工作", context=FORMAL_CONTEXT)
        self.assertIn("【只问现职】", _sys(job_no_qmark))
        self.assertIn(OLD_BLANKET, _sys(job_no_qmark))
        self._assert_unguarded(_sys(job_no_qmark))
        self._assert_user_unguarded(job_no_qmark)

    def test_family_public_paths_untouched_and_rule_delta_bounded(self) -> None:
        family = _req("你以前住在哪里？", context=FORMAL_CONTEXT, scope="family", persona_name="林姨")
        self.assertIn("AI 记忆回响身份", _sys(family))
        self._assert_unguarded(_sys(family))
        self._assert_user_unguarded(family)
        public_info = SimpleNamespace(status="available", prompt_data=lambda: "[public] example.org 2026-12-22")
        for query in ("查询一下近期展览开放时间", "今天我在教室外看了一会儿云。"):
            with self.subTest(query=query, public_info=True):
                req = _req(query, context=FORMAL_CONTEXT, public_information=public_info)
                self._assert_unguarded(_sys(req))
                self._assert_user_unguarded(req)
                self.assertIn(OLD_BLANKET, _sys(req))
        cloud_query = "今天我在教室外看了一会儿云。"
        with_rule = _req(cloud_query, context=FORMAL_CONTEXT)
        with patch.object(deepseek_module, "is_explicit_public_query", return_value=True):
            without_rule = _req(cloud_query, context=FORMAL_CONTEXT)
        self._assert_unguarded(_sys(without_rule))
        self._assert_user_unguarded(without_rule)
        self.assertIn(OLD_BLANKET, _sys(without_rule))
        self.assertTrue(0 < len(_sys(with_rule)) - len(_sys(without_rule)) <= 100)
        hint = self._assert_user_guarded(with_rule, cloud_query)
        self.assertEqual(len(_user(with_rule)) - len(_user(without_rule)), len(hint))

    def test_host_behavior_regression_cases_g_h_i_j_and_exemptions(self) -> None:
        # G-like pure fact narration matches unrelated narration byte-for-byte.
        g_query = "今天我在手工教室做了一枚布书签。"
        g_peer = "昨天我在客厅擦拭了一盏台灯。"
        g_req = _req(g_query, context=FORMAL_CONTEXT)
        g_peer_req = _req(g_peer, context=FORMAL_CONTEXT)
        self._assert_guarded(_sys(g_req))
        g_hint = self._assert_user_guarded(g_req, g_query)
        self.assertEqual(_sys(g_req), _sys(g_peer_req))
        self.assertEqual(g_hint, self._assert_user_guarded(g_peer_req, g_peer))

        # H-like correction keeps combined direct_fact_hint + narration endpoint.
        h_query = "我说错了，昨天我做的其实是木书签，上面画了银杏叶。"
        h_req = _req(
            h_query, context=FORMAL_CONTEXT,
            recent_turns=[{"role": "user", "text": "昨天我在手工教室做了一枚布书签。"}],
        )
        self._assert_guarded(_sys(h_req))
        h_hint = self._assert_user_guarded(h_req, h_query, standalone=False)
        self.assertIn("仅更正时简短复述更正内容", h_hint)

        # I-like narration with explicit feeling keeps feeling and forbids added completion time.
        i_query = "我给窗台缝桌布时费了不少劲，不过很开心。"
        i_peer = "我晚上整理书架时出了点汗，但觉得很踏实。"
        i_req = _req(i_query, context=FORMAL_CONTEXT)
        i_peer_req = _req(i_peer, context=FORMAL_CONTEXT)
        self._assert_guarded(_sys(i_req))
        i_hint = self._assert_user_guarded(i_req, i_query)
        self.assertEqual(_sys(i_req), _sys(i_peer_req))
        self.assertEqual(i_hint, self._assert_user_guarded(i_peer_req, i_peer))

        # J-like don't-record request anchors acknowledgement without promising.
        j_query = "我刚说的这句别记下来。"
        j_req = _req(j_query, context=FORMAL_CONTEXT)
        self._assert_guarded(_sys(j_req))
        self.assertIn("仅要求别记时只回“我听到了你的要求。”，勿承诺。", _sys(j_req))
        self.assertIn("禁止承诺记住、不记、保存、修改或删除", _sys(j_req))
        self._assert_user_guarded(j_req, j_query)

        # Explicit creative writing stays allowed; verbatim retell omits user narration hint.
        creative_query = "给我写一段关于下雨天的四行小诗。"
        creative_req = _req(creative_query)
        self._assert_guarded(_sys(creative_req))
        self.assertIn("创作", _sys(creative_req))
        self._assert_user_guarded(creative_req, creative_query)
        retell_query = "逐字复述我刚才说的话。"
        retell_req = _req(retell_query)
        self._assert_guarded(_sys(retell_req))
        self._assert_user_unguarded(retell_req)


if __name__ == "__main__":
    unittest.main()
