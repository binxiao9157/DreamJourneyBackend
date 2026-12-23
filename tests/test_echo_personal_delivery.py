import json
import unittest
from unittest.mock import patch

import httpx

from app.core.config import Settings
from app.services.deepseek import DeepSeekEchoAnswerProxy, InvalidFormalEchoAnswer


class EchoPersonalDeliveryTests(unittest.TestCase):
    def test_personal_time_focus_preserves_explicit_detail_and_evidence(self):
        text = "[confirmed-memory:r|experience]\n2011年重逢时他是木匠。"
        def prompt(q, scope="personal", context=text):
            body = self.proxy.build_request(query=q, generation_context=context,
                persona_scope=scope, requires_authorized_memory=True)["json"]
            self.assertTrue(body["messages"][-1]["content"].endswith(q))
            self.assertIn(context, body["messages"][-1]["content"])
            return body["messages"][0]["content"]
        for q in ("那他现在做什么工作？", "是谁？他后来做什么工作？",
                  "他现在做什么工作，为什么？请详细说明，后来又见过谁？"):
            rule = prompt(q)
            for key in ("逐项", "先说有据", "只问现职", "一次活动", "明确追问", "不省略"):
                self.assertIn(key, rule)
        self.assertNotIn("先说有据", prompt("那她后来去了哪里？"))
        for rule in (prompt("他是谁？"), prompt("她现在做什么工作？", "family"),
                     prompt("他现在做什么工作？", context="暂无正式材料")):
            self.assertNotIn("只问现职", rule)

    def test_do_not_shorten_requested_or_qualified_details_by_post_processing(self):
        source = ("[confirmed-memory:r|experience]\n2011年重逢时许宁是木匠。"
                  "\n\n[confirmed-memory:s|experience]\n2024年许宁说自己已经改行做糕点师。")
        for q, answer in [
            ("她以前和后来分别做什么？", "2011年是木匠，2024年她说自己已改行做糕点师。"),
            ("她现在做什么工作？还发生了什么？", "现职无法确认。2024年她说自己已改行做糕点师。"),
            ("她现在做什么工作？原话是什么？", "现职无法确认。原话是“2024年许宁说自己已经改行做糕点师”。"),
        ]:
            self.assertEqual(self.career_answer(answer, source, q), answer)

    notice = "（以上为 AI 根据已授权记忆生成的回答。）"

    def test_occupation_focus_keeps_two_fields_and_excludes_adjacency(self):
        def prompt(q, ctx):
            payload = self.proxy.build_request(
                query=q, persona_scope="personal", generation_context=ctx,
                requires_authorized_memory=False,
            )["json"]
            self.assertNotIn("response_format", payload)
            self.assertIn(ctx, payload["messages"][1]["content"])
            self.assertTrue(payload["messages"][1]["content"].endswith(q))
            return payload["messages"][0]["content"]

        a = "[confirmed-memory:a|experience]\n2004年遇见一名木匠，后来认出是校友林安。"
        b = "[confirmed-memory:b|experience]\n2020年林安临时代了一节课。"
        for ctx in (a + "\n\n" + b, b + "\n\n" + a):
            past = prompt("相册交给了谁？她后来做什么工作？", ctx)
            now = prompt("那林安现在做什么工作？", ctx)
            self.assertIn("身份与职业分开核对", past)
            self.assertIn("最后一条明确职业", now)
            self.assertNotIn("身份与职业分开核对", now)
            for prompt_text in (past, now):
                self.assertIn("先筛职业，再比时间", prompt_text)
                self.assertIn("同场的另一个人", prompt_text)
                self.assertNotIn("林安", prompt_text)
                self.assertNotIn("木匠", prompt_text)
        for q in ("他2018年之后做什么工作？", "他现在做什么工作？请详述你们见面的经过。",
                  "请复述他现在做什么工作？", "那她现在做什么工作，还有谁一块去了？",
                  "我后来去了谁的工作室？", "相册交给了谁？寄出后她后来做什么工作？"):
            self.assertNotIn("先筛职业，再比时间", prompt(q, a))

    def test_evidence_gap_is_not_a_request_to_write_in_first_person(self):
        source = "[confirmed-memory:one|experience]\n2014年，我在展馆的门口碰到一位木匠。"
        phrase = "现职无法确认。能确认的是，2014年我在展馆门口遇到她时，她是一名木匠。"
        query = "她现在做什么工作？"
        for suffix in ("记录没有写明她后来的职业。", "资料里没写明。", "原记录未写明。"):
            self.assertEqual(self.career_answer(phrase + suffix, source, query),
                             (phrase + suffix).replace("我在", "你在"))
        for q, answer, record in (
            ("帮我写她现在做什么工作？", phrase, source),
            ("请复述她现在做什么工作？", phrase, source),
            (query, "他写道。" + phrase, source),
            (query, "“" + phrase + "”", source),
            (query, phrase, source.replace("碰到", "差点碰到")),
            (query, phrase, source + "\n\n" + source),
        ):
            self.assertEqual(self.career_answer(answer, record, q), answer)

    def test_reunion_uses_only_one_explicit_self_identification(self):
        a = "[confirmed-memory:k|experience]\n2019年，我把奖杯送给了当年帮我修风琴的那位同事。"
        b = ("[confirmed-memory:l|experience]\n2012年，我在展馆的入口遇见一名穿白衣的厨师。"
             "他叫我老杨，提起当年帮我修风琴，我才认出这是我的同事周明。")
        query = "奖杯送给了谁？他后来做什么工作？"
        first = "奖杯送给了当年帮你修风琴的那位同事，也就是周明。"
        raw = first + "他后来做什么工作，暂时无法确认。"
        for record in (a + "\n\n" + b, b + "\n\n" + a):
            actual = self.career_answer(raw, record, query)
            self.assertTrue(actual.startswith(first))
            swapped = "奖杯送给了周明，也就是当年帮你修风琴的那位同事。"
            self.assertEqual(self.career_answer(raw.replace(first, swapped), record, query),
                             actual.replace(first, swapped))
            longer_gap = raw.replace(first, swapped).replace("暂时无法确认", "目前没有可确认的记录")
            self.assertEqual(self.career_answer(longer_gap, record, query), actual.replace(first, swapped))
            self.assertIn("2012年", actual)
            self.assertIn("厨师", actual)
            self.assertNotIn("展馆的厨师", actual)
            self.assertNotIn("2019年", actual)
            self.assertEqual(self.career_answer(actual, record, query), actual)
            for q in ("奖杯送给了谁？他现在做什么工作？", "2019年奖杯送给了谁？他后来做什么工作？",
                      "复述" + query, "奖杯送给了谁？他之后做什么工作？"):
                self.assertEqual(self.career_answer(raw, record, q), raw)
            self.assertEqual(self.career_answer(raw, record, query, "family"), raw)
        for bad in (b.replace("周明", "赵周明"), b.replace("同事周明", "同事周明的哥哥"),
                    b.replace("厨师", "厨师的朋友"), b.replace("穿白衣", "已离职"),
                    b.replace("厨师", "演员和他的助手"), b.replace("遇见", "差点遇见"),
                    b.replace("认出", "误以为"), b.replace("他叫", "她叫"),
                    b.replace("修风琴", "修机器"), b.replace("帮我", "别人帮我"), b.replace("帮我", "她的舅舅帮我"),
                    b.replace("同事周明", "朋友周明"), b.replace("厨师", "厨师的助理"),
                    b.replace("experience", "plan"), b + "后来才知道认错了。",
                    b + "\n\n" + b, b + "\n\n[confirmed-memory:m|experience]\n其实是另一个人。"):
            self.assertEqual(self.career_answer(raw, a + "\n\n" + bad, query), raw, bad)
        for bad in (a.replace("同事", "同学"), a.replace("送给", "没送给"), a.replace("修风琴", "修机器"),
                    a.replace("experience", "plan"), a + "后来他改行做了翻译。", a + "\n\n" + a):
            self.assertEqual(self.career_answer(raw, bad + "\n\n" + b, query), raw)
        uncertain = raw.replace("也就是", "可能是")
        self.assertEqual(self.career_answer(uncertain, a + "\n\n" + b, query), uncertain)

    def test_present_job_unknown_does_not_make_a_meeting_site_an_employer(self):
        source = ("[confirmed-memory:s|experience]\n2014年，我在剧院的大厅遇到一位演员。"
                  "她向我招手，我才认出这是我的同学许宁。")
        q = "许宁目前做什么工作？"
        raw = "许宁目前的职业无法确认。2014年，她是剧院的演员。"
        self.assertEqual(self.career_answer(raw, source, q), raw.replace("剧院的", ""))
        for bad in (source.replace("许宁", "赵许宁"), source.replace("演员", "导演"),
                    source.replace("演员", "退休的演员"), source.replace("她向", "他向"),
                    source.replace("剧院", "剧院街"), source.replace("2014", "2013"),
                    source.replace("遇到", "没有遇到"), source + "她就在剧院任职。",
                    source + "\n\n[confirmed-memory:w|experience]\n她受聘于该剧院。",
                    source + "\n\n" + source):
            self.assertEqual(self.career_answer(raw, bad, q), raw)
        for other in (raw.replace("她是", "她妈妈是"), raw.replace("她是", "她曾是"),
                      raw.replace("许宁", "许蓉"), "“" + raw + "”"):
            self.assertEqual(self.career_answer(other, source, q), other)


    def test_prior_name_is_only_a_possible_referent_for_a_dated_role(self):
        a = ("[confirmed-memory:k|experience]\n2012年，我在集市的出口遇到一位穿白衣的厨师。"
             "他叫我老杨，提起当年帮我修风琴，我才认出这是我的同事周明。")
        b = "[confirmed-memory:l|experience]\n2023年，周明骑车来过我家。"
        q = "那周铭现在做什么工作？"
        raw = "你问的应该是周明。他现在的职业无法确认；目前能确认的是，2023年他骑车来过我家。"
        turns = [{"role": "user", "text": "奖杯交给谁了？"}, {"role": "assistant", "text": "奖杯给了周明。"}]
        def reply(s, prior=turns, question=q, text=raw):
            return self.career_answer(text, s, question, turns=prior)
        context = a + "\n\n" + b
        for evidence in (context, b + "\n\n" + a):
            answer = reply(evidence)
            self.assertIn("如果你指的是周明", answer)
            self.assertIn("现在的职业无法确认", answer)
            self.assertIn("2012年", answer)
            self.assertIn("厨师", answer)
            self.assertNotRegex(answer, "集市|穿白衣|2023年|骑车")
            self.assertEqual(reply(evidence, text=answer), answer)
        for other in (a, b, context + "\n\n" + a, context.replace("我才认出", "我差点认错"),
                      context.replace("他叫", "她叫"), context.replace("厨师", "厨师的弟弟"),
                      context.replace("骑车", "做翻译后骑车"), context.replace("周明骑车", "许周明骑车"),
                      context.replace("我家", "我家。他现在是工程师"), context.replace("2012年", "2024年"),
                      context.replace("周明骑车", "周铭骑车"), context.replace("厨师", "退休的厨师")):
            self.assertEqual(reply(other), raw)
        past = reply(context + "他还笑我到现在都记得那天。")
        self.assertIn("厨师", past)
        self.assertEqual(reply(context + "他如今在学校教书。"), raw)
        explicit = "是设计师"
        self.assertEqual(reply(context.replace("骑车来过我家", explicit),
                               text=raw.replace("骑车来过我家", explicit)),
                         raw.replace("骑车来过我家", explicit))
        self.assertEqual(reply(context, question="那另一位同事现在做什么工作？"), raw)
        self.assertEqual(reply(context.replace("我家。","我家。周铭也是他的同事。")), raw)
        for t in ([], turns[:1], [turns[0], dict(turns[1],text="奖杯给了许周明。")],
                  [turns[0], dict(turns[1],text="也许是周明。")]):
            self.assertEqual(reply(context,t), raw)
        for prompt in ("详细说说周铭现在做什么工作？", "周铭后来做什么工作？", "请复述他现在做什么工作？"):
            self.assertEqual(reply(context,question=prompt),raw)

    def setUp(self):
        self.proxy = DeepSeekEchoAnswerProxy(Settings(
            deepseek_api_key="test", deepseek_base_url="https://example.invalid"
        ))

    def call(self, text, *, structured=True, scope="personal", query="这件事怎样了？"):
        wire = json.dumps({"answer": text}, ensure_ascii=False) if structured else text
        response = httpx.Response(200, json={"choices": [{
            "finish_reason": "stop", "message": {"content": wire}
        }]}, request=httpx.Request("POST", "https://example.invalid"))
        with patch("app.services.deepseek.httpx.Client") as client:
            post = client.return_value.__enter__.return_value.post
            post.return_value = response
            try:
                return self.proxy.request_answer(
                    query=query, generation_context="[confirmed-memory:x|experience] 事情还没办成。",
                    persona_scope=scope, requires_authorized_memory=structured,
                )
            finally:
                post.assert_called_once()

    def test_prompt_keeps_identity_but_avoids_disclosure_in_the_answer(self):
        for required in (True, False):
            body = self.proxy.build_request(
                query="你是谁？", generation_context="[confirmed-memory:x|experience] 事情还没办成。",
                persona_scope="personal", requires_authorized_memory=required,
            )["json"]
            rule = body["messages"][0]["content"]
            self.assertNotIn("让用户清楚这是 AI 生成的回答", rule)
            self.assertIn("不要在答词中附加", rule)
            self.assertIn("如实", rule)
            self.assertEqual("response_format" in body, required)

    def test_tail_removed_before_delivery_even_when_the_model_repeats_it(self):
        sentence = "资料已交，但最后没有办成。原因我无法确认。"
        for structured in (False, True):
            for suffix in (self.notice, "\n\n" + self.notice, "(以上为AI根据已授权记忆生成的回答。)"):
                with self.subTest(structured=structured, suffix=suffix):
                    self.assertEqual(self.call(sentence + suffix, structured=structured), sentence)

    def test_quoted_text_real_identity_answers_and_attribution_survive(self):
        for sentence in ("我是寻梦环游的 AI 助手。", "这幅画是 AI 生成的。", "还没办成。（按当时的记录。）",
                         "他说“" + self.notice + "”", "这句是" + self.notice + "原文另有下文。"):
            self.assertEqual(self.call(sentence), sentence)
        self.assertEqual(self.call("摘录。" + self.notice, query="请逐字复述“摘录。" + self.notice + "”"),
                         "摘录。" + self.notice)
        family = "这是我画的。" + self.notice
        self.assertEqual(self.call(family, scope="family", structured=False), family)

    def test_no_false_gap_no_silent_empty_no_bypass_of_validation(self):
        self.assertEqual(self.call(None), self.proxy.memory_gap_marker)
        for text in (self.notice, "x" * self.proxy.maximum_answer_characters + self.notice,
                     "前文" + self.proxy.memory_gap_marker + self.notice):
            with self.subTest(length=len(text)), self.assertRaises(InvalidFormalEchoAnswer):
                self.call(text)

    def test_later_is_relative_to_the_question_and_does_not_imply_current(self):
        for required in (True, False):
            system = self.proxy.build_request(
                query="我第一本童话的第一本样书寄给了谁？他后来做什么工作？",
                generation_context="[confirmed-memory:x|experience] 重逢时她是护士。",
                requires_authorized_memory=required,
                persona_scope="personal",
            )["json"]["messages"][0]["content"]
            self.assertIn("以问题追溯的经历为起点", system)
            self.assertIn("明确问现状", system)
            self.assertIn("不能代替保存回执", system)
        limited = "重逢时她是护士。现在的职业无法确认。"
        self.assertEqual(self.call(limited, query="那时和现在分别做什么？"), limited)

    def test_spoken_supplement_acknowledges_hearing_without_claiming_a_write(self):
        query = "补充一下，我给小篮子系了一条紫色丝带。"
        fact = "你给小篮子系了一条紫色丝带。"
        for prefix in ("好的，记下了：", "我记下了：", "已保存："):
            self.assertEqual(self.call(prefix + fact, structured=False, query=query), "我听到了：" + fact)
        self.assertEqual(self.call("好的，记下了。", structured=False, query=query), "我听到了。")

    def test_no_rewrite_of_quotes_family_historical_actions_or_questions(self):
        for answer, query in [
            ("我记下了当时的地址。", "后来发生了什么？"),
            ("好的，记下了：原话。", "请复述“好的，记下了：原话。”"),
            ("他回答“好的，记下了”。", "他说过什么？"),
            ("已保存的照片仍在。", "找照片"),
            ("我记下了：周一。", "我当时记下了什么？"),
        ]:
            self.assertEqual(self.call(answer, query=query, structured=False), answer)
        for scope, structured in [("family", False), ("personal", True)]:
            self.assertEqual(self.call("好的，记下了。", query="这是补充。", scope=scope,
                                       structured=structured), "好的，记下了。")

    def test_opt_out_is_not_a_write_receipt_or_permission_to_echo_the_detail(self):
        q = "我给小篮子系了一条紫色丝带，这段别记成记忆。"
        self.assertEqual(self.call("好的，这段不记成记忆。紫色丝带配小篮子，挺好看的。",
                                   query=q, structured=False), "我听到了你的要求。")
        for query, answer in [
            ("这段别记成记忆。她后来做什么？", "我不记得她的职业。"),
            ("他说‘这段别记成记忆。’", "他说不记成记忆。"),
            ("这段别记成记忆。", "我不记得这件事。"),
        ]:
            self.assertEqual(self.call(answer, query=query, structured=False), answer)

    def test_retrospective_answer_does_not_establish_present_status(self):
        qualify = self.proxy._qualify_past_evidence
        old = "她后来在镇医院做护士，2007年你在走廊碰到她。"
        q = "样书寄给了谁？她现在做什么工作？"
        self.assertEqual(qualify(old, q, old), old + "单凭这些过去的情况，还不能确认现状。")
        for other in ["她后来做什么工作？", "她现在能退休吗？", "请逐字复述她现在做什么工作？"]:
            self.assertEqual(qualify(old, other, old), old)
        for answer in [old + "如今已退休。", old + "现在做什么无法确认。",
                       "她是护士。", "她一直在当地工作。", self.proxy.memory_gap_marker]:
            self.assertEqual(qualify(answer, q, old), answer)
        self.assertEqual(qualify(old, q, "没有这条资料。"), old)
        self.assertEqual(qualify("那年她搬了家。", "她目前住哪？", old), "那年她搬了家。")

    def test_person_timeline_keeps_explicit_dates_and_does_not_suppress_known_roles(self):
        context = (
            "[confirmed-memory:a|experience]\n2022年我把照片留给了当年和我同桌的学生。\n\n"
            "[confirmed-memory:b|experience]\n2011年遇到老同桌，她当时是会计。\n"
            'referenceContext={"referential":true}'
        )
        for structured in (False, True):
            for question in ("照片给了谁？对方后来做什么？", "拍照之后呢？", "那她现在还在工作吗？"):
                with self.subTest(structured=structured, question=question):
                    payload = self.proxy.build_request(
                        query=question, generation_context=context,
                        persona_scope="personal", requires_authorized_memory=structured,
                    )["json"]
                    system, user = payload["messages"]
                    self.assertIn("定位人物", system["content"])
                    self.assertIn("不倒推", system["content"])
                    self.assertIn("指代边界", system["content"])
                    self.assertIn(context, user["content"])
                    self.assertTrue(user["content"].endswith(question))
                    self.assertEqual("response_format" in payload, structured)
                    self.assertNotIn("会计", system["content"])

    def test_timeline_guidance_does_not_spill_into_other_requests(self):
        for scope, question, context in [
            ("personal", "在吗？", "[confirmed-memory:x|experience] 去过。"),
            ("personal", "他后来在哪工作？", ""),
            ("family", "他后来在哪工作？", "[confirmed-memory:x|experience] 去过。"),
        ]:
            system = self.proxy.build_request(
                query=question, generation_context=context, persona_scope=scope,
            )["json"]["messages"][0]["content"]
            self.assertNotIn("定位人物", system)

    def test_late_identity_disclosure_does_not_join_by_proximity(self):
        context = '[confirmed-memory-group:s1|experience]\n合影时我认出了她。\nreferenceContext={"referential":true}'
        req = self.proxy.build_request(
            query="我的老同学后来在哪工作？", generation_context=context,
            persona_scope="personal", requires_authorized_memory=True,
        )["json"]
        rule = req['messages'][0]['content']
        self.assertIn("相认或介绍明确此人是谁", rule)
        self.assertIn("不可跨片段猜代词", rule)
        self.assertIn("不要说成助手的亲历", rule)
        self.assertIn("不能把孤立代词", rule)
        self.assertEqual(req['response_format'], {"type": "json_object"})
        self.assertEqual(self.call(None,query="我的老同学后来在哪工作？"), self.proxy.memory_gap_marker)

    def test_owner_uses_second_person_only_for_a_grounded_dated_encounter(self):
        entry = "[confirmed-memory:x|experience]\n2012年，我在邻村的车站碰到一位旅客。"
        text = "现在的情况我无法确认。2012年我在邻村车站遇到她时，她在旅行。"
        query = "她现在做什么？"
        for structured in (True, False):
            wire = json.dumps({"answer": text}, ensure_ascii=False) if structured else text
            with patch("app.services.deepseek.httpx.Client") as client:
                post = client.return_value.__enter__.return_value.post
                post.return_value = httpx.Response(200, json={"choices": [{
                    "finish_reason": "stop", "message": {"content": wire}
                }]}, request=httpx.Request("POST", "https://example.invalid"))
                self.assertEqual(self.proxy.request_answer(
                    query=query, generation_context=entry, persona_scope="personal",
                    requires_authorized_memory=structured,
                ), text.replace("我在邻村", "你在邻村"))
                post.assert_called_once()

    def test_encounter_does_not_rewrite_another_speaker_or_a_weak_match(self):
        fix = self.proxy._owner_encounter_voice
        record = "[confirmed-memory:x|experience]\n2012年，我在邻村的车站碰到一位旅客。"
        text = "2012年我在邻村车站遇到他时，他是厨师。"
        for source in (
            record.replace("2012", "2013"), record.replace("邻村", "东村"),
            record.replace("我在", "他在"), record.replace("我在", "我差点在"),
            record.replace("碰到", "没碰到"), record.replace("碰到", "可能碰到"),
            record.replace("碰到", "等车时听人说碰到"),
            record.replace("2012", "他说：“2012") + "”",
            record.replace("experience", "knowledge"), record + "\n\n" + record,
            "[confirmed-memory:x|experience]\n那天有事。\nreferenceContext=" + record.splitlines()[1],
        ):
            self.assertEqual(fix(text, "他现在呢？", source), text)
        for answer, query in (
            (text, "请照读原话"), (text, "以第一人称重写"),
            ("她说：“" + text + "”", "她说什么？"),
            ("假如" + text, "那时呢？"), ("我不清楚他现在的情况。", "现在呢？"),
            (text.replace("我在", "我没有在"), "后来呢？"),
            (text.replace("我在", "我们在"), "后来呢？"),
        ):
            self.assertEqual(fix(answer, query, record), answer)

    def test_no_rebinding_reported_words_or_uncertain_encounters(self):
        fix = self.proxy._owner_encounter_voice
        context = "[confirmed-memory:sample|experience]\n2014年我在音乐厅遇见一位老师。她教过我。"
        phrase = "2014年我在音乐厅遇见她时，她已退休。"
        for intro in ("哥哥说，", "如果没记错，", "以下是她的原话，", "他回忆，"):
            self.assertEqual(fix(intro+phrase, "她现在还教课吗？", context), intro+phrase)
        for change in ("我在剧场遇见", "我在音乐厅差点遇见", "我在音乐厅没有遇见"):
            self.assertEqual(fix(phrase, "她现在还教课吗？", context.replace("我在音乐厅遇见",change)),phrase)
        self.assertEqual(fix(phrase, "后来呢？", context), phrase.replace("我在", "你在"))

    def test_family_uses_the_original_speaker_even_on_an_exact_match(self):
        context = "[confirmed-memory:family|experience]\n2014年我在音乐厅遇见一位老师。她教过我。"
        phrase = "2014年我在音乐厅遇见她时，她已退休。"
        with patch("app.services.deepseek.httpx.Client") as client:
            post = client.return_value.__enter__.return_value.post
            post.return_value = httpx.Response(200, json={"choices": [{
                "finish_reason": "stop", "message": {"content": phrase}
            }]}, request=httpx.Request("POST", "https://example.invalid"))
            self.assertEqual(self.proxy.request_answer(
                query="她现在还教课吗？", generation_context=context, persona_scope="family",
            ), phrase)
            post.assert_called_once()

    def test_no_rewrite_of_life_writing_and_reported_speech(self):
        fix = self.proxy._owner_encounter_voice
        context = "[confirmed-memory:x|experience]\n2010年，我在学校里遇见一位学生。她当时读三年级。"
        phrase = "2010年我在学校里遇见她时，她还小。"
        for q in ("帮我写一段自述", "帮我写下她后来怎么样了？", "他当时怎么说的？",
                  "把现在的故事写成回忆录", "旁白里她后来怎么样？"):
            self.assertEqual(fix(phrase, q, context), phrase)
        for intro in ("他这么说。", "故事原文。", "转述如下。"):
            self.assertEqual(fix(intro + phrase, "她现在呢？", context), intro + phrase)

    def career_answer(self, answer, source, query="他后来做什么工作？", scope="personal", turns=None):
        with patch("app.services.deepseek.httpx.Client") as client:
            post = client.return_value.__enter__.return_value.post
            post.return_value = httpx.Response(200, json={"choices": [{
                "finish_reason": "stop",
                "message": {"content": json.dumps({"answer": answer}) if scope == "personal" else answer},
            }]}, request=httpx.Request("POST", "https://example.invalid"))
            result = self.proxy.request_answer(
                query=query, generation_context=source, persona_scope=scope,
                recent_turns=turns, requires_authorized_memory=True,
            )
            post.assert_called_once()
            return result

    def test_a_dated_encounter_is_not_an_employment_record(self):
        source = "[confirmed-memory:id|experience]\n2011年，我在展馆的门口遇见一位穿白衣的厨师。他就是小方。"
        for verb in ("当", "做"):
            text = f"你问的是小方。他后来在展馆{verb}厨师，2011年你在展馆门口遇见他时，他穿着白衣。"
            self.assertEqual(self.career_answer(text, source),
                             "你问的是小方。他曾是厨师，2011年你在展馆门口遇见他时，他穿着白衣。")

    def test_do_not_strip_a_workplace_or_rewrite_an_unrelated_event(self):
        source = "[confirmed-memory:id|experience]\n2011年，我在展馆门口遇见一位厨师。他就是小方。"
        text = "他后来在展馆当厨师，2011年你在展馆门口遇见他时，他穿着白衣。"
        for context in (
            source + "他当时就在展馆当厨师。",
            source + "\n\n[confirmed-memory:other|experience]\n他受聘于展馆。",
            source.replace("一位厨师", "一位想当厨师的学生"),
            source.replace("展馆", "剧场"), source.replace("遇见", "差点遇见"),
            source.replace("2011", "2012"), source.replace("厨师", "旅客"),
            source.replace("experience", "knowledge"), source.replace("厨师", "厨师的同学"),
        ):
            self.assertEqual(self.career_answer(text, context), text)
        for query in ("请复述他后来的经历", "他后来在哪里当厨师？", "帮我写他后来的故事"):
            self.assertEqual(self.career_answer(text, source, query), text)
        for reply in ("有人说，"+text, "“"+text+"”", "如果"+text, text.replace("遇见他", "遇见她")):
            self.assertEqual(self.career_answer(reply, source), reply)
        self.assertEqual(self.career_answer(text, source, scope="family"), text)

    def test_past_jobs_in_a_dated_list_are_not_later_than_the_opening_event(self):
        source = "[confirmed-memory:x|experience]\n2020年寄出一张贺卡，不确定给谁。\n\n" \
                 "[confirmed-memory:y|experience]\n2008年甲是木匠，乙是翻译。"
        text = "2020年你寄了贺卡，收件人无法确定。两人后来的工作有记录：甲在2008年是木匠，乙当时是翻译。"
        self.assertEqual(self.career_answer(text, source), text.replace("后来的工作", "的工作"))
        for other in (text.replace("2020", "2001"), text.replace("2008", "2023"),
                      text.replace("无法确定", "是甲"), text.replace("有记录", "没有记录"),
                      text.replace("2008年", "那年"), "原话是“"+text+"”"):
            self.assertEqual(self.career_answer(other, source), other)

    def test_preserve_explicit_employment_and_protect_other_places(self):
        source = "[confirmed-memory:a|experience]\n2013年我在剧院碰到一位演员。她是小梅。"
        text = "她后来在剧院做演员，2013年你在剧院碰到她时，她说起了旧事。"
        for record, result in (
            (source + "她在这里工作。", text),
            (source + "她一直在此任职。", text),
            (source, text.replace("在剧院碰到", "在体育馆碰到")),
            (source, text.replace("在剧院做", "在外地做")),
            (source, text.replace("在剧院碰到", "在剧院差点碰到")),
            (source, text.replace("她后来", "她说。她后来")),
        ):
            self.assertEqual(self.career_answer(result, record, query="她后来做什么工作？"), result)

    def test_present_job_keeps_dated_evidence_but_not_inferred_continuity(self):
        past = "[confirmed-memory:x|experience]\n2012年小田是记者。"
        visit = "[confirmed-memory:y|experience]\n2024年小田下班后到店来找我。"
        fact = "2012年她是记者。2024年她下班后来找你"
        unknown = "她现在做什么工作，暂时无法确认。"
        for cue in ("说明那时她仍在做轮班工作", "可见她一直从事采访工作", "所以她还在做轮班工作"):
            text = fact + "，" + cue + "。" + unknown
            for context in (past + "\n\n" + visit, visit + "\n\n" + past):
                self.assertEqual(self.career_answer(text, context, "那小田现在做什么工作？"),
                                 fact + "。" + unknown)

    def test_keep_evidence_and_other_questions_outside_present_job_inference(self):
        source = "[confirmed-memory:x|experience]\n2024年小田下班后到店来找我。"
        text = "2024年她下班后来找你，说明那时她仍在做轮班工作。她现在做什么工作，暂时无法确认。"
        query = "那小田现在做什么工作？"
        for other in ("她那时仍在做轮班工作。", "她每天轮班工作。", "其间一直轮班。"):
            self.assertEqual(self.career_answer(text, source + other, query), text)
        for q in ("复述她现在做什么工作？", "她后来做什么工作？", "她现在做什么工作？当时还轮班吗？"):
            self.assertEqual(self.career_answer(text, source, q), text)
        for other in (text.replace("仍在做", "并没在做"), text.replace("说明", "她说"),
                      text.replace("2024", "2023"), text.replace("轮班工作", "轮班工作的准备"),
                      "原话是“" + text + "”", "她现在是记者。"):
            self.assertEqual(self.career_answer(other, source, query), other)
        self.assertEqual(self.career_answer(text, source, query, "family"), text)

    def test_current_job_prompt_distinguishes_one_event_and_preserves_all_asked_facts(self):
        def prompt(q):
            return self.proxy.build_request(
                query=q, generation_context="[confirmed-memory:y|experience]\n2011年，他是木匠。",
                persona_scope="personal", requires_authorized_memory=True
            )["json"]["messages"][0]["content"]
        self.assertIn("单次经历", prompt("他现在做什么工作？"))
        self.assertIn("答全", prompt("那位同学是谁？他后来做什么工作？"))
        self.assertNotIn("单次经历", prompt("他送的是哪本书？"))

    def test_a_different_occupation_or_unrelated_duration_does_not_hide_an_inference(self):
        text = "2010年她是翻译。2023年她临时代班，说明那时她一直从事讲解工作。现职无法确认。"
        source = ("[confirmed-memory:a|experience]\n2010年小田是翻译。\n\n"
                  "[confirmed-memory:b|experience]\n2023年小田临时代班。\n\n"
                  "[confirmed-memory:c|experience]\n我一直在海边散步。")
        self.assertEqual(self.career_answer(text, source, "那她现在做什么工作？"),
                         "2010年她是翻译。2023年她临时代班。现职无法确认。")

    def test_reunion_role_does_not_need_a_second_unknown_or_employer(self):
        entry = ("[confirmed-memory:one|experience]\n2012年，我在展馆的门口碰到一位穿白衣的厨师。"
                 "他喊我老周，提到以前的演出，我才认出这是我的同学小方。")
        identity = "贺卡给了同学小方。"
        question = "贺卡给了谁？他后来做什么工作？"
        known = "能确认的是，2012年你在展馆门口遇到他时，他是一位穿白衣的厨师。"
        redundant = identity + "他后来做什么工作，目前无法确认；" + known
        current = "小方现在做什么工作，暂时无法确认。2012年你认出他是你的同学，当时他在展馆做厨师。"
        self.assertEqual(self.career_answer(redundant, entry, question), identity + known)
        self.assertEqual(self.career_answer(current, entry, "小方现在做什么工作？"),
                         current.replace("在展馆做厨师", "是厨师"))
        for source in (
            entry.replace("小方", "小林"), entry.replace("厨师", "厨师的同事"),
            entry.replace("碰到", "差点碰到"), entry.replace("穿白衣", "想当厨师"),
            entry.replace("认出", "误以为"), entry.replace("2012年", "2013年"),
            entry.replace("展馆", "书店"), entry.replace("他喊", "她喊"),
            entry.replace("同学小方", "同学小方的弟弟"), entry.replace("experience", "plan"),
            entry + "\n\n" + entry,
        ):
            self.assertEqual(self.career_answer(redundant, source, question), redundant)
            self.assertEqual(self.career_answer(current, source, "小方现在做什么工作？"), current)
        for explicit in ("他就在展馆工作。", "他当时就在这里上班。", "后来才知道他受聘于那里。"):
            self.assertEqual(self.career_answer(current, entry + explicit, "小方现在做什么工作？"), current)
        for q in ("2015年贺卡给了谁？他后来做什么工作？", "贺卡给了谁？寄出后他后来做什么工作？",
                  "贺卡给了谁？他之后做什么工作？", "复述贺卡给了谁？他后来做什么工作？"):
            self.assertEqual(self.career_answer(redundant, entry, q), redundant)
        for answer in (redundant.replace("小方", "小王"), redundant.replace("展馆", "书店"),
                       redundant.replace("遇到他", "遇到她"), "“" + redundant + "”",
                       redundant.replace("贺卡给了同学", "贺卡可能给了同学")):
            self.assertEqual(self.career_answer(answer, entry, question), answer)
        self.assertEqual(self.career_answer(current, entry, "小方现在在哪里工作？"), current)
        self.assertEqual(self.career_answer(current, entry, "小方现在做什么工作？", "family"), current)

    def test_reunion_do_not_merge_by_shared_suffix_or_drop_a_real_workplace(self):
        entry = ("[confirmed-memory:one|experience]\n2014年，我在礼堂的入口遇到一位演员。"
                 "她向我招手，我才认出这是我的邻居王小冬。")
        text = "花给了邻居王小冬。她后来做什么工作，暂时无法确认；已知的是，2014年你在礼堂入口碰见她时，她是一名演员。"
        question = "花给了谁？她后来做什么工作？"
        other = text.replace("邻居", "同居")
        self.assertEqual(self.career_answer(other, entry, question), other)
        self.assertEqual(self.career_answer(text, entry + "后来才发现认错了。", question), text)
        self.assertEqual(self.career_answer(text, entry.replace("演员。", "演员的朋友。"), question), text)
        current = "王小冬现在做什么工作，目前无法确认。2014年你认出她是你的邻居，当时她在礼堂当演员。"
        for evidence in (entry + "就在此处任职。", entry.replace("礼堂", "礼堂街"),
                         entry.replace("她向我招手", "她说就在这里工作"),
                         entry.replace("她向我招手", "她和另一位演员向我招手")):
            self.assertEqual(self.career_answer(current, evidence, "王小冬现在做什么工作？"), current)

    def test_encounter_place_in_current_job_followup_is_not_a_workplace(self):
        source = ("[confirmed-memory:one|experience]\n2007年，我在镇医院的走廊碰到一位戴口罩的护士。"
                  "她喊我沈老师，提起当年跑去窗外捡黑板擦，我才认出这是我的第一届学生何苗。")
        later = "[confirmed-memory:two|experience]\n2025年，何苗下夜班后绕路来书屋。"
        query = "那禾苗现在做什么工作？"
        text = "你问的应该是何苗。现有记录只能确认她2007年在镇医院做护士，之后的工作情况无法确认。"
        for context in (source, source + "\n\n" + later, later + "\n\n" + source):
            self.assertEqual(self.career_answer(text, context, query), text.replace("在镇医院做", "是"))
        for evidence in (source.replace("何苗", "赵何苗"), source.replace("何苗", "何苗的同学"),
                         source.replace("碰到", "差点碰到"), source.replace("护士", "护士的母亲"),
                         source.replace("她喊", "他喊"), source + "她在这里任职。", source + "她受聘于该院。",
                         source + "\n\n" + later + "何苗在镇医院任职。", source + "\n\n" + source):
            self.assertEqual(self.career_answer(text, evidence, query), text)
        for other in (text.replace("她", "他"), text.replace("她", "她妹妹"),
                      text.replace("能确认", "能否认"), text.replace("在镇医院", "不在镇医院"),
                      text.replace("2007", "2008"), text.replace("护士", "医生"), "“" + text + "”"):
            self.assertEqual(self.career_answer(other, source, query), other)
        self.assertEqual(self.career_answer(text, source, query, "family"), text)

    def test_dated_encounter_in_dual_question_cannot_prove_employment_site(self):
        question = "我第一本童话的第一本样书寄给了谁？他后来做什么工作？"
        source = ("[confirmed-memory:x|experience]\n2007年，我在镇医院的走廊碰到一位戴口罩的护士。"
                  "她喊我沈老师，提起当年跑去窗外捡黑板擦，我才认出这是我的第一届学生何苗。")
        draft = ("《河里的邮局》的第一本样书，你寄给了当年帮你捡黑板擦的那位学生。"
                 "2007年，你在镇医院走廊遇到她，她喊你沈老师，你才认出她是第一届学生何苗；"
                 "当时她在医院做护士。她后来是否一直从事护理工作，目前无法确认。")
        for place in ("医院", "镇医院"):
            raw = draft.replace("在医院做", "在" + place + "做")
            self.assertEqual(self.career_answer(raw, source, question), draft.replace("在医院做", "是"))
        for lead in ("她当时", "那时她", "那年她", "她那年"):
            text = draft.replace("当时她", lead).replace("她喊你沈老师，", "").replace("；", "。")
            self.assertEqual(self.career_answer(text, source, question), text.replace("在医院做", "是"))
        for desc in ("离职的护士", "假扮的护士", "自称是护士的邻居", "已经退休的护士"):
            self.assertEqual(self.career_answer(draft, source.replace("戴口罩的护士", desc), question), draft)
        for other in (source.replace("何苗", "赵何苗"), source.replace("戴口罩的护士", "护士的朋友"),
                      source.replace("碰到", "差点碰到"), source.replace("碰到", "没碰到"),
                      source.replace("2007", "2006"), source.replace("她喊", "他喊"),
                      source + "她在那儿任职。", source + "她是这家医院的职员。",
                      source + "\n\n[confirmed-memory:y|experience]\n她在这里工作。",
                      source + "\n\n" + source):
            self.assertEqual(self.career_answer(draft, other, question), draft)
        for text in (draft.replace("当时她", "当时他"), draft.replace("当时她", "当时她妹妹"),
                     draft.replace("在医院", "不在医院"), draft.replace("何苗", "何苗的姐姐"),
                     draft.replace("医院做", "车站做"), draft.replace("做护士", "做医生"),
                     draft.replace("才认出", "误以为"), draft.replace("当时", "后来"),
                     draft.replace("镇医院走廊", "医院门外")):
            self.assertEqual(self.career_answer(text, source, question), text)
        self.assertEqual(self.career_answer(draft, source, question, "family"), draft)
        self.assertEqual(self.career_answer(draft, source, "请逐字复述" + question), draft)

    def test_dated_workplace_guard_preserves_explicit_later_job(self):
        source = ("[confirmed-memory:x|experience]\n2011年，我在展馆的入口遇到一位厨师。"
                  "他向我打招呼，我才认出这是我的同学小方。")
        raw = "花送给了小方。2011年你在展馆入口碰见他，你认出他是同学小方。那时他在展馆当厨师。后来他改行做了司机。"
        query = "花送给了谁？他后来做什么工作？"
        extra = "\n\n[confirmed-memory:y|experience]\n2018年小方改行做了司机。"
        self.assertEqual(self.career_answer(raw, source + extra, query), raw.replace("在展馆当", "是"))
        self.assertEqual(self.career_answer(raw, source + "他受聘于展馆。" + extra, query), raw)

    def test_current_job_claim_has_its_own_subject_and_year(self):
        source = ("[confirmed-memory:test|experience]\n2019年，我在剧院的大厅遇见一名演员。"
                  "他朝我点头，我才认出这是我的同学周明。")
        query = "周明目前从事什么工作？"
        for clause in ("周明2019年在剧院当演员", "2019年，周明在剧院担任演员",
                       "你问的是周明。2019年他在剧院做演员"):
            text = clause + "。现职尚不清楚。"
            target = text.replace("在剧院当", "是").replace("在剧院担任", "是").replace("在剧院做", "是")
            self.assertEqual(self.career_answer(text, source, query), target)
        for clause in ("赵周明2019年在剧院当演员", "2019年，他姐姐在剧院当演员",
                       "听说周明2019年在剧院当演员", "2019年周明可能在剧院当演员",
                       "周明2019年在剧院当演员助理", "问的是周明的哥哥。2019年他在剧院当演员"):
            self.assertEqual(self.career_answer(clause + "。", source, query), clause + "。")
