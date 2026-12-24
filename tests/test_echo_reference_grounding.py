import copy
import json
import unittest
from unittest.mock import patch
from app.core.config import Settings
from app.domain.owner_truth.source_commands import OwnerTruthCommandContext
from app.services.owner_truth_context_materialization import OwnerTruthContextMaterializationService as Material
from app.services.formal_memory_conversation_snapshot import FormalMemoryConversationSnapshotService, bind_provider_role_text
from app.services.deepseek import DeepSeekEchoAnswerProxy


def entry(text='我每周五傍晚用软布擦拭它', label='它', version='v-fragment', source='source-wind', span=None):
    return dict(memoryVersionId=version, memoryKind='experience', contentSchemaVersion='owner-truth-v4',
        sourceId=source, sourceVersion=1,
        content=dict(statement=text,event=text,object=dict(label=label),memorySubjectId='owner',claimSubjectId='owner'),
        evidenceRefs=[dict(sourceId=source,sourceVersion=1,span=span or dict(start=0,end=31))])

class Store:
    def __init__(self, entries):self.entries=entries
    def owner_truth_memory_projection_repository(self):return self
    def read(self, *, context):return dict(state='ready',rightsState='active',authorityEpoch=0,memoryRevision=1,checkpoint='fixture',entries=self.entries,personMemoryModel={})

class BusinessBoundaryTests(unittest.TestCase):
    def test_personal_fields_do_not_cross_subject_event_or_period(self):
        from app.services.echo_formal_evidence import verify_answer
        for question, fact in (
            ("我是哪年毕业的？", "我的同桌实际在2018年毕业。"),
            ("我是哪年毕业的？", "我的侄子2018年毕业。"),
            ("我的出生地在哪？", "我的同桌出生在杭州。"),
            ("我的大学同学是谁？", "我在甲大学毕业。"),
            ("我大学毕业后在哪任职？", "我在甲大学毕业。"),
            ("我在哪所大学毕业？", "小王在乙大学毕业。"),
            ("我在哪所大学毕业？", "2016年，我父亲从乙大学毕业。"),
            ("我在哪所大学毕业？", "李华2016年在甲大学毕业。"),
            ("我的出生地在哪？", "张三出生在杭州。"),
            ("张三在哪所大学毕业？", "我在甲大学毕业。"),
            ("我的同事小李在哪所大学毕业？", "我的同事小张从乙大学毕业。"),
            ("我的同事小李在哪所大学毕业？", "我的朋友小李从乙大学毕业。"),
            ("我2016年在哪所大学毕业？", "我2018年从乙大学毕业。"),
            ("我2016年在哪所大学毕业？", "我2016年入学，2019年从乙大学毕业。"),
            ("我2016年在哪所大学毕业？", "我2016年入学，后来从乙大学毕业。"),
            ("我的大学学费是多少？", "小王每年学费是五千元。"),
            ("我的大学学费是多少？", "李华的学费是五千元。"),
            ("我的父亲是做什么的？", "我的父亲已经退休。"),
            ("我现在在哪工作？", "我曾经在甲公司工作。"),
            ("我的大学学费是多少？", "我的大学学费还不知道，生活费两千元。"),
            ("我现在哪个单位上班？", "我的朋友现在在甲单位上班。"),
            ("我现在喜欢喝咖啡吗？", "我现在喜欢吃东坡肉。"),
            ("我从哪所大学毕业？", "我大学毕业了。"),
            ("我什么时候毕业？", "2016年我入学，毕业时间未知。"),
        ):
            with self.subTest(question=question, fact=fact):
                self.assertFalse(verify_answer(question, [fact], "你2016年毕业。").indexes)
        result = verify_answer("我的大学毕业学校和学费是多少？",
                               ["我从甲大学毕业。", "我读大学时学费每年五千元。"])
        self.assertEqual(set(result.indexes), {0, 1})
        self.assertIn("甲大学", result.text)
        self.assertIn("五千元", result.text)

    def test_explicit_subject_and_year_follow_the_event_not_retrieval_order(self):
        from app.services.echo_formal_evidence import verify_answer
        for question, facts in (
            ("我的爸爸是哪所学校毕业的？",
             ["我母亲从乙大学毕业。", "父亲在甲大学毕业。"]),
            ("我的同事小李在哪所大学毕业？",
             ["我的同事小张从乙大学毕业。", "我的同事小李从甲大学毕业。"]),
            ("我2016年在哪所大学毕业？",
             ["我2016年入学，2019年从乙大学毕业。", "2016年，我从甲大学毕业。"]),
        ):
            for rows in (facts, facts[::-1]):
                for answer in ("", "你从乙大学毕业。"):
                    result = verify_answer(question, rows, answer)
                    self.assertEqual([rows[i] for i in result.indexes], facts[1:])
                    self.assertIn("甲大学", result.text)
                    self.assertNotIn("乙大学", result.text)

    def test_another_persons_corrected_year_is_not_owner_evidence(self):
        from app.services.echo_formal_evidence import verify_answer
        for fact in ("我哥实际于2018年毕业。", "实际是张明在2018年毕业。", "我核对后，妹妹实际2018年毕业。",
                     "2018年，我同桌毕业。", "2018年，我同桌实际毕业。"):
            for reply in ("", "你在2018年毕业。"):
                with self.subTest(fact=fact, reply=reply):
                    result = verify_answer("我是哪年毕业的？", [fact, "我在2015年毕业。"], reply)
                    self.assertEqual(result.indexes, (1,))
                    self.assertIn("2015", result.text)

    def test_separate_people_in_a_single_dated_sentence(self):
        from app.services.echo_formal_evidence import verify_answer
        for question in ("我几几年毕业？", "我本人哪年毕业？", "我当年哪年毕业？"):
            self.assertIn("2015", verify_answer(question, ["我在2015年毕业。"]).text)
        for person in ("我的同桌", "我同桌", "我爱人", "妹妹"):
            facts = ["我在2015年毕业", person + "实际在2018年毕业"]
            for order in (facts, facts[::-1]):
                with self.subTest(order=order):
                    answer = verify_answer("我是哪年毕业的？", ["，".join(order) + "。"], "你在2018年毕业。")
                    self.assertIn("2015", answer.text)
                    self.assertNotIn("2018", answer.text)

    def test_birthplace_excerpt_is_not_another_persons_statement(self):
        from app.services.echo_formal_evidence import verify_answer
        for body in ("我出生在江苏省，妹妹出生在浙江省。", "妹妹出生在浙江省，我出生在江苏省。"):
            result = verify_answer("我的出生地是哪里？", [body], "你出生在浙江省。")
            self.assertIn("江苏省", result.text)
            self.assertNotIn("浙江省", result.text)

    def test_nonfactual_conversation_does_not_inherit_a_biographical_citation(self):
        from app.services.echo_formal_evidence import verify_answer
        for reply in ("毕业后你有什么打算？", "可以聊聊毕业旅行。"):
            result = verify_answer("聊聊毕业的事吧。", ["我2016年从甲大学毕业。"], reply, required=False)
            self.assertEqual(result.text, reply)
            self.assertFalse(result.indexes)

    def test_retracted_year_and_past_negation_cannot_answer_for_the_present(self):
        from app.domain.owner_truth.fact_scope import matches_scope
        from app.services.echo_formal_evidence import verify_answer
        graduation = "我不是 2016 年毕业的，我是 2017 年毕业的"
        result = verify_answer("我哪年毕业？", [graduation], "你2016年毕业。")
        self.assertIn("2017", result.text)
        self.assertNotIn("2016", result.text)
        self.assertEqual(result.indexes, (0,))
        coffee = "我以前不喜欢喝咖啡，现在喜欢喝咖啡"
        for question, yes, no in (("我现在喜欢喝什么？", "现在喜欢", "不喜欢"),
                                  ("我以前喜欢喝咖啡吗？", "以前不喜欢", "现在喜欢")):
            self.assertTrue(matches_scope(question, "preference " + coffee + " positive"))
            result = verify_answer(question, [coffee], "你现在不喜欢喝咖啡。")
            self.assertEqual(result.indexes, (0,))
            self.assertIn(yes, result.text)
            self.assertNotIn(no, result.text)
        both = verify_answer("我的口味有什么变化？", [coffee])
        self.assertEqual(both.indexes, (0,))
        self.assertIn("现在喜欢", both.text)
        self.assertIn("以前不喜欢", both.text)
        for other in ("我以前不喜欢喝咖啡，现在父亲喜欢喝咖啡", "我以前不喜欢喝咖啡，现在喜欢喝茶"):
            self.assertFalse(verify_answer("我现在喜欢喝咖啡吗？", [other]).indexes)

    def test_past_and_current_preferences_and_degrees_keep_distinct_sources(self):
        from app.services.echo_formal_evidence import verify_answer
        for facts, ask_first, ask_both in (
            (["我2016年喜欢吃东坡肉。", "我现在不喜欢吃东坡肉。"],
             "我以前喜欢吃什么？", "我以前和现在喜欢吃什么？"),
            (["我2016年喜欢吃东坡肉。", "我现在不喜欢吃东坡肉。"],
             "我以前喜欢吃什么？", "我的口味有什么变化？"),
            (["我2016年从甲大学本科毕业。", "我2019年从甲大学硕士毕业。"],
             "我本科哪一年毕业？", "我的本科和硕士分别哪年毕业？"),
        ):
            for rows in (facts, facts[::-1]):
                first = verify_answer(ask_first, rows)
                self.assertEqual(first.indexes, (rows.index(facts[0]),))
                both = verify_answer(ask_both, rows)
                self.assertEqual([rows[i] for i in both.indexes], facts)
                self.assertIn(facts[0][1:], both.text)
                self.assertIn(facts[1][1:], both.text)
                partial = verify_answer(ask_both, rows[:1])
                self.assertEqual(partial.reason, "partial")
                self.assertEqual(partial.indexes, (0,))

    def test_conflict_does_not_report_a_different_subject_period_or_object(self):
        from app.services.echo_formal_evidence import relevant_conflict
        row = dict(visibility="owner", sensitivity="standard", perspectiveType="firstPerson",
                   epistemicStatus="recalled", content={"statement":"我现在不喜欢吃东坡肉。"})
        self.assertTrue(relevant_conflict("我现在喜欢吃什么？", row))
        for question in ("我现在喜欢喝咖啡吗？", "父亲现在喜欢吃什么？", "我以前喜欢吃什么？"):
            self.assertFalse(relevant_conflict(question, row))
        self.assertFalse(relevant_conflict("我现在喜欢吃什么？", dict(row, visibility="hidden")))
        own = "我出生在江苏省。"
        other = "妹妹出生于浙江省。"
        for text, expected in ((own, False), (own + other, False), (other + "妹妹出生于江苏省。", False),
                               (own + "我出生于浙江省。", True)):
            entry = dict(row, content={"summary": text})
            self.assertEqual(relevant_conflict("我的出生地是哪里？", entry, single_version=True), expected)
            self.assertFalse(relevant_conflict("我的出生地是哪里？", dict(entry, visibility="hidden"), single_version=True))

    def test_both_paths_use_business_text_not_prompt_json(self):
        from app.services.echo_formal_evidence import verify_answer
        prompt = 'referenceContext={"statement":"这个专业","sourceId":"hidden"}'
        question = "我的大学本科专业是什么？"
        facts = ["我大学本科主修软件工程专业。这个专业需要学习编程。"]
        for result in (DeepSeekEchoAnswerProxy.fallback_answer(
                query=question, facts=facts, generation_context=prompt, persona_scope="personal"),
                verify_answer(question, facts, prompt).text):
            self.assertIn("软件工程", result)
            self.assertNotRegex(result, "referenceContext|statement|hidden|这个专业")
        self.assertFalse(verify_answer(question, [prompt]).indexes)

    def test_typed_keeps_object_boundary_for_orphan_fragment(self):
        rendered=Material._render_entry(entry=entry(),citation=dict(memoryVersionId='v-fragment'))
        self.assertIn('referenceContext',rendered)
        self.assertIn('referential',rendered)
        self.assertIn('我每周五傍晚用软布擦拭它',rendered)

    def test_typed_has_evidence_scope_without_reading_source(self):
        rendered=Material._render_entry(entry=entry(),citation=dict(memoryVersionId='v-fragment'))
        self.assertIn('scopes',rendered)

    def test_live_carries_the_same_reference_boundary(self):
        service=FormalMemoryConversationSnapshotService(Store([entry()]))
        result=service.build(context=OwnerTruthCommandContext(vault_id='vault',owner_subject_id='owner',actor_subject_id='owner'))
        self.assertIn('referenceContext',result['coreFacts'][0])
        bound=bind_provider_role_text(result,system_role='你是助手',speaking_style='自然')
        self.assertIn('referenceContext',bound['providerRoleText'])

    def test_semantic_group_keeps_reference_boundary(self):
        rendered=Material._render_semantic_group(group=dict(memoryKind='experience',narrative='我每周五傍晚用软布擦拭它'),group_id='test-group')
        self.assertIn('referenceContext',rendered)

    def test_merged_group_keeps_each_objects_evidence_separate(self):
        wind = entry()
        glass = entry('我每周日早上擦拭沙漏', '沙漏', 'v-glass', 'source-glass')
        rendered = Material._render_semantic_group(
            group=dict(memoryKind='experience', narrative='周五擦拭它，周日擦拭沙漏'),
            group_id='two-objects', reference_entries=[wind, glass])
        rows = [json.loads(line) for line in rendered.splitlines() if line.startswith('{')]
        self.assertEqual([row['statement'] for row in rows], [wind['content']['statement'], glass['content']['statement']])
        self.assertNotEqual(rows[0]['referenceContext']['scopes'], rows[1]['referenceContext']['scopes'])
        self.assertEqual(rows[0]['referenceContext']['objectLabel'], '它')
        self.assertEqual(rows[1]['referenceContext']['objectLabel'], '沙漏')

    def test_typed_rule_blocks_cross_record_pronoun_transfer(self):
        req=DeepSeekEchoAnswerProxy(Settings()).build_request(query='我什么时候擦拭沙漏？',generation_context=Material._render_entry(entry=entry(),citation=dict(memoryVersionId='v-fragment')),persona_scope='personal')
        self.assertIn('不能把孤立代词',req['json']['messages'][0]['content'])

    def test_live_rule_survives_dynamic_fact_filter(self):
        result=FormalMemoryConversationSnapshotService(Store([entry(),entry('补充浅绿色风铃','浅绿色风铃','v-anchor')])).build(context=OwnerTruthCommandContext(vault_id='vault',owner_subject_id='owner',actor_subject_id='owner'))
        result['coreFacts']=[f for f in result['coreFacts'] if f['sourceMemoryVersionIds']==['v-fragment']]
        bound=bind_provider_role_text(result,system_role='助手',speaking_style='自然')
        self.assertIn('不能把孤立代词',bound['providerRoleText'])
        self.assertNotIn('浅绿色风铃',bound['providerRoleText'])


class ReferenceScopeTests(unittest.TestCase):
    def scope(self,e):
        from app.services.echo_reference_grounding import reference_context
        return reference_context(e)

    def test_same_evidence_supports_shared_scope_without_rewriting(self):
        a=entry(); b=entry('补充浅绿色风铃','浅绿色风铃','anchor');before=copy.deepcopy(a)
        self.assertEqual(self.scope(a)['scopes'],self.scope(b)['scopes'])
        self.assertEqual(a,before)
        self.assertEqual(self.scope(a)['objectLabel'],'它')

    def test_different_sources_versions_spans_turns_subjects_do_not_share(self):
        a=entry();expected=self.scope(a)['scopes']
        for kind in ['source','version','span','subject','turn']:
            b=copy.deepcopy(a)
            if kind=='source':b['evidenceRefs'][0]['sourceId']='other'
            elif kind=='version':b['evidenceRefs'][0]['sourceVersion']=2
            elif kind=='span':b['evidenceRefs'][0]['span']['end']=32
            elif kind=='subject':b['content']['claimSubjectId']='another-person'
            else:b['evidenceRefs'][0].pop('span');b['evidenceRefs'][0]['turnId']='turn-3'
            self.assertNotEqual(expected,self.scope(b)['scopes'],kind)

    def test_missing_or_invalid_locator_is_never_a_source_wide_scope(self):
        for refs in [[],None,[{'sourceId':'x','sourceVersion':1}], [{'sourceId':'x','sourceVersion':True,'span':{'start':0,'end':31}}], [{'sourceId':'x','sourceVersion':1,'span':{'start':3,'end':2}}]]:
            a=entry();a['evidenceRefs']=refs
            self.assertEqual(self.scope(a)['scopes'],[])
        a=entry();a['evidenceRefs']*=5;self.assertEqual(self.scope(a)['scopes'],[])

    def test_multi_object_source_does_not_assign_antecedent(self):
        a=entry('我把风铃和沙漏放在一起，周五擦拭它们','它们')
        self.assertEqual(self.scope(a)['objectLabel'],'它们')
        self.assertNotIn('resolvedObject',self.scope(a))

    def test_byte_budget_still_preserves_whole_qualified_facts(self):
        rows=[entry('我每周五傍晚擦拭它，不用水。','它','v-'+str(i),'s-'+str(i)) for i in range(150)]
        snapshot=FormalMemoryConversationSnapshotService(Store(rows)).build(context=OwnerTruthCommandContext(vault_id='vault',owner_subject_id='owner',actor_subject_id='owner'))
        bound=bind_provider_role_text(snapshot,system_role='助手',speaking_style='自然',max_bytes=12000)
        self.assertLessEqual(len(bound['providerRoleText'].encode()),12000)
        self.assertTrue(0 < len(bound['coreFacts']) < 150)
        for f in bound['coreFacts']:
            self.assertEqual(f['statement'],'我每周五傍晚擦拭它，不用水。')
            self.assertTrue(f['referenceContext']['referential'])
        self.assertEqual(len(snapshot['coreFacts']),150)

class RecordedV5MaterializationTests(unittest.TestCase):
    def fixture(self):
        from pathlib import Path
        return json.loads((Path(__file__).parent/'fixtures/echo_cross_object.json').read_text())

    def test_all_eight_actual_v5_facts_keep_original_citations_and_boundaries(self):
        x=self.fixture();before=copy.deepcopy(x)
        cites,result=Material(None)._materialize_selected_context(projection=x['projection'],selected_context=x['selected'])
        self.assertEqual(len(cites),8)
        self.assertEqual({v['memoryVersionId'] for v in cites},{v['memoryVersionId'] for v in x['selected']})
        self.assertIn('我每周五傍晚用软布擦拭它',result['text'])
        self.assertIn('"objectLabel":"它"',result['text'])
        self.assertNotIn('浅绿色陶瓷风铃',result['text']) # unselected anchor must not be read implicitly
        self.assertEqual(x,before)

    def test_non_prefix_budget_and_exact_separator(self):
        for lengths, expected in (
            ((4627, 216), [1]), ((216, 4627), [0]), ((2868, 216), [0, 1]),
            ((4096, 4627), [0]), ((3878, 216), [0, 1]), ((3879, 216), [0]), ((4627,), []),
        ):
            with self.subTest(lengths=lengths):
                entries = [({"memoryVersionId":str(i)}, "甲" * n) for i, n in enumerate(lengths)]
                text, indexes, truncated = Material._bounded_generation_text(entries)
                self.assertEqual(indexes, expected)
                self.assertEqual(truncated, len(expected) < len(lengths))
                self.assertLessEqual(len(text), 4096)

    def test_later_short_group_keeps_its_own_source_after_oversize(self):
        x = self.fixture()
        selected = x["selected"][:2]
        with patch.object(Material, "_render_semantic_group", side_effect=["长" * 4627, "短" * 216]):
            cites, generation = Material(None)._materialize_selected_context(
                projection=x["projection"], selected_context=selected)
        self.assertEqual(generation["text"], "短" * 216)
        self.assertEqual([c["memoryVersionId"] for c in cites], [selected[1]["memoryVersionId"]])
        self.assertEqual(generation["selectedIndexes"], [1])

    def test_orphan_reference_cannot_replace_skipped_evidence(self):
        x = self.fixture()
        # Third group: "我每周五傍晚用软布擦拭它", with no object of its own.
        selected = [x["selected"][0], x["selected"][2]]
        with patch.object(Material, "_render_semantic_group", side_effect=["长" * 4627, "它" * 216]):
            cites, generation = Material(None)._materialize_selected_context(
                projection=x["projection"], selected_context=selected, query="我擦拭的物件是什么？")
        self.assertFalse(cites)
        self.assertTrue(generation["truncated"])
        self.assertFalse(generation["factBodies"])

    def test_budget_never_cites_unsent_groups(self):
        x=self.fixture()
        with patch('app.services.owner_truth_context_materialization.OWNER_TRUTH_CONTEXT_MATERIALIZATION_MAX_CHARS',650):
            cites,result=Material(None)._materialize_selected_context(projection=x['projection'],selected_context=x['selected'])
        self.assertTrue(result['truncated'])
        self.assertTrue(0<len(cites)<8)
        self.assertEqual(len(cites),result['sourceCount']) # fixture contains single-member semantic groups
        self.assertLessEqual(len(result['text']),650)

    def test_nonreferential_answer_does_not_gain_extra_instruction(self):
        e=entry('我每周二晚上练口琴。','口琴')
        text=Material._render_entry(entry=e,citation={'memoryVersionId':'v'})
        req=DeepSeekEchoAnswerProxy(Settings()).build_request(query='什么时候练口琴？',generation_context=text,persona_scope='personal')
        self.assertNotIn('不能把孤立代词',req['json']['messages'][0]['content'])

class OrdinaryContextCompatibilityTests(unittest.TestCase):
    def test_actual_materialization_without_dependency_keeps_old_wire_text(self):
        from pathlib import Path
        x=json.loads((Path(__file__).parent/'fixtures/echo_cross_object.json').read_text())
        # The sandbox fixture's sandglass habit is explicit and has no orphan pronoun.
        target=next(e for e in x['projection']['entries'] if e['content']['statement'].startswith('我每周日早上'))
        # This one includes 那个: use the same valid group identity with plain explicit text.
        target['content']['statement']='我每周二练习口琴。';target['content']['event']='我每周二练习口琴。'
        target['content']['semantic']['narrative']='我每周二练习口琴。'
        from app.domain.owner_truth.person_memory_model import build_person_memory_model
        x['projection']['entries']=[target];x['projection']['personMemoryModel']=build_person_memory_model([target])
        selected=[s for s in x['selected'] if s['memoryVersionId']==target['memoryVersionId']]
        cites,result=Material(None)._materialize_selected_context(projection=x['projection'],selected_context=selected)
        self.assertNotIn('referenceContext',result['text'])
        self.assertEqual(len(cites),1)
        req=DeepSeekEchoAnswerProxy(Settings()).build_request(query='我什么时候练口琴？',generation_context=result['text'],persona_scope='personal')
        self.assertNotIn('不能把孤立代词',req['json']['messages'][0]['content'])

    def test_live_plain_facts_keep_old_wire_column_count(self):
        s=FormalMemoryConversationSnapshotService(Store([entry('沙漏是琥珀色的。','沙漏')])).build(context=OwnerTruthCommandContext(vault_id='vault',owner_subject_id='owner',actor_subject_id='owner'))
        role=bind_provider_role_text(s,system_role='助手',speaking_style='自然')['providerRoleText']
        self.assertNotIn('referenceContext',role)
        self.assertNotIn('不能把孤立代词',role)

if __name__ == '__main__':
    unittest.main()
