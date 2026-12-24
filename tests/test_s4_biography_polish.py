from copy import deepcopy
import unittest
from unittest.mock import Mock
from app.domain.owner_truth.person_biography import apply_composition
from app.services.owner_truth_biography import read_composed_model
from test_s4_biography import fact, blocks, build_person_memory_model


def approved(block, text):
    ids=[s['sentenceId'] for s in block['sentences']]
    return {'sentences':[{'text':text,'sourceSentenceIds':ids}],
            'audit':{'verdict':'supported','facts':[{'sentenceId':x,'covered':True,'qualifiersPreserved':True} for x in ids],
                     'sentences':[{'index':0,'supported':True}],'issues':[]}}

class PolishTests(unittest.TestCase):
    def setUp(self):
        self.block=blocks(build_person_memory_model([
            fact(1,'我偶尔在上午喝咖啡。'),fact(2,'我打算周末喝咖啡。')]))[0]
        self.response=approved(self.block,'我偶尔在上午喝咖啡，也打算在周末喝。')

    def test_natural_merge_has_exact_current_evidence(self):
        result=apply_composition(self.block,self.response)
        self.assertEqual(result['text'],self.response['sentences'][0]['text'])
        self.assertEqual(result['qualityState'],'polished')
        self.assertEqual(result['sentences'][0]['evidence'],self.block['evidence'])
        self.assertEqual(result['blockId'],self.block['blockId'])

    def test_new_and_cached_polish_cannot_move_a_fact_between_sources(self):
        for a, b, wrong in (
            ('2016年我入学。', '2020年我毕业。', '我2020年入学，随后在2016年毕业。'),
            ('我没有去北京。', '我去了杭州。', '我去了北京，但没有去杭州。'),
            ('爸爸在北京工作。', '妈妈在杭州工作。', '妈妈在北京工作，而爸爸在杭州工作。'),
            ('小林考上了大学。', '小周在中学任教。', '小周考上了大学，小林则在中学任教。'),
            ('小林喝咖啡。', '小周喝茶。', '小周喝咖啡，小林喝茶。'),
            ('我和他见过一次。', '我常去看书。', '我和他见过一次，因此成了好友，也常去看书。'),
        ):
            with self.subTest(wrong=wrong):
                block = deepcopy(self.block)
                for source, text in zip(block['sentences'], (a, b)):
                    source['text'] = text
                block['text'] = a + b
                before = deepcopy(block)
                bad = approved(block, wrong)
                with self.assertRaises(ValueError):
                    apply_composition(block, bad)
                repo = Mock()
                repo.completed_many.return_value = {(block['topicId'], block['sourceRevision']): bad}
                model = {'biographyProjection': {'sections': [{'blocks': [block]}]}}
                result = read_composed_model(repo, context=Mock(), model=model)
                self.assertEqual(blocks(result), [before])
                self.assertEqual(block, before)
                repo.retained_many.assert_not_called()

    def test_legacy_template_orders_known_events_and_does_not_infer_closeness(self):
        from app.domain.owner_truth.person_memory_model import build_person_memory_model as build
        from test_owner_truth_person_memory_model import _facets
        late = fact(1, '2020年我大学毕业。')
        early = fact(2, '2016年我到大学报到。')
        meeting = fact(3, '我只见过小林一次。')
        meeting['content']['facets'] = _facets(people=['小林'])
        doc = build([late, meeting, early])['biographyProjection']
        text = doc['overview'] + ''.join(b['text'] for s in doc['sections'] for b in s['blocks'])
        self.assertLess(text.index('2016年'), text.index('2020年'))
        self.assertNotRegex(text, '反复|重要的人|因此|后来，|一直看重')

        years = [2018, 2012, 2019, 2011, 2015, 2016, 2010, 2017, 2013, 2014]
        model = build([fact(i, f'{year}年我在大学参加第{i}场活动。')
                       for i, year in enumerate(years, 1)])
        story = ''.join(block['text'] for block in blocks(model))
        positions = [story.index(f'{year}年') for year in sorted(years)]
        self.assertEqual(positions, sorted(positions))

    def test_audit_cannot_override_lost_frequency_plan_or_invented_year(self):
        for text in ('我每天在上午喝咖啡，也打算在周末喝。','我偶尔在上午喝咖啡，周末也喝。',
                     '2026年我偶尔在上午喝咖啡，也打算在周末喝。'):
            with self.subTest(text=text),self.assertRaises(ValueError):
                apply_composition(self.block,approved(self.block,text))

    def test_unsupported_causality_subject_and_again_are_rejected_by_audit(self):
        for text in ('因为焦虑，我又爱上了咖啡。','我的室友偶尔在上午喝咖啡。'):
            response=approved(self.block,text);response['audit']['verdict']='rejected'
            response['audit']['issues']=['invented cause or changed subject']
            with self.assertRaises(ValueError):apply_composition(self.block,response)

    def test_unknown_review_is_fallback_not_approval(self):
        self.response['audit']['verdict']='uncertain'
        with self.assertRaises(ValueError):apply_composition(self.block,self.response)

    def test_fabricated_reference_or_incomplete_audit_rejected(self):
        bad=deepcopy(self.response);bad['sentences'][0]['sourceSentenceIds']=['fake']
        with self.assertRaises(ValueError):apply_composition(self.block,bad)
        bad=deepcopy(self.response);bad['audit']['facts'].pop()
        with self.assertRaises(ValueError):apply_composition(self.block,bad)

    def test_relative_time_never_becomes_current_or_absolute(self):
        block=blocks(build_person_memory_model([fact(1,'最近两年我偶尔在上午喝咖啡。')]))[0]
        with self.assertRaises(ValueError):apply_composition(block,approved(block,'最近两年我偶尔在上午喝咖啡。'))
        with self.assertRaises(ValueError):apply_composition(block,approved(block,'从2024年起我偶尔在上午喝咖啡。'))
        good='那次谈起咖啡时，我提到最近两年偶尔在上午喝。'
        self.assertEqual(apply_composition(block,approved(block,good))['text'],good)

    def test_negation_cannot_disappear_despite_positive_audit(self):
        block=blocks(build_person_memory_model([fact(1,'我不喝咖啡。')]))[0]
        with self.assertRaises(ValueError):apply_composition(block,approved(block,'我喝咖啡。'))

    def test_split_source_qualifiers_remain_bound_to_whole_source(self):
        response=deepcopy(self.response)
        response['sentences']=[{'text':'我偶尔在上午喝咖啡。','sourceSentenceIds':[s['sentenceId'] for s in self.block['sentences']]},
                               {'text':'我也打算在周末喝。','sourceSentenceIds':[s['sentenceId'] for s in self.block['sentences']]}]
        response['audit']['sentences']=[{'index':i,'supported':True} for i in range(2)]
        self.assertEqual(apply_composition(self.block,response)['qualityState'],'polished')
