"""Local precise rejection after a deliberately mistaken supported review."""
from copy import deepcopy
import unittest

from app.core.config import Settings
from app.services.deepseek import DeepSeekLiveMemoryOrganizationProxy
from app.services.owner_truth_live_memory_contract_errors import LiveMemoryContractFailure
from app.services.owner_truth_live_memory_support import (
    LIVE_MEMORY_SUPPORT_SCHEMA_VERSION,
    build_live_memory_evidence_catalog,
    validate_live_memory_support_with_coverage,
)


def user(index, text):
    return {'index': index, 'role': 'user', 'text': text}


def draft(text, indices, *, fragments=None, atom=None):
    result = {'memoryKind': 'experience', 'summary': text, 'sourceTurnIndices': indices}
    if fragments is not None:
        result['_sourceEvidenceFragmentIds'] = fragments
    if atom:
        result['_atomIds'] = [atom]
    return result


def review(turns, supporting, *, acts=None, atoms=None, omitted=None):
    acts = acts or {}
    result = {
        'schemaVersion': LIVE_MEMORY_SUPPORT_SCHEMA_VERSION,
        'turnAssessments': [{'turnIndex': turn['index'], 'speechAct': acts.get(turn['index'], 'assertion')}
                            for turn in turns],
        'memoryAssessments': [{'memoryIndex': index, 'verdict': 'supported', 'supportingTurnIndices': indices}
                              for index, indices in enumerate(supporting)],
        'omittedFactBearingTurnIndices': omitted or [],
    }
    if atoms is not None:
        result.update(responsibilityAtomIds=atoms, omittedOwnedAtomIds=[])
    return result


class BoundConflictTests(unittest.TestCase):
    def validate(self, turns, memories, supporting, **kwargs):
        proof = kwargs.pop('proof', None) or review(turns, supporting)
        before = deepcopy(proof)
        draft_before = deepcopy(memories)
        try:
            kept, _ = validate_live_memory_support_with_coverage(turns=turns, memories=memories, review=proof, **kwargs)
            return kept
        finally:
            self.assertEqual(proof, before)
            self.assertEqual(memories, draft_before)

    def test_wrong_actor_and_wrong_completed_action_keep_valid_siblings(self):
        scenarios = (
            ('哥哥把滑板车推进了库房，我只在门口等他。', '我把滑板车推进了库房。', '我只在门口等哥哥。'),
            ('我本来想跟过去，最后还是忍住了，我在门口等着。', '我跟过去了。', '我在门口等着。'),
            ('我原本打算打电话，最终作罢了，我把号码写在纸上。', '我打了电话。', '我把号码写在纸上。'),
            ('我把布铺平了，四角压着鹅卵石。', '我用鹅卵石压住了布的四角。', '我把布铺平了。'),
            ('我拿出一个空罐，罐上贴着蓝色圆点。', '我把蓝色圆点贴上了罐。', '我拿出一个空罐。'),
            ('我把书柜放好，书柜背面挂着旧钥匙。', '我把旧钥匙挂在书柜背面。', '我把书柜放好。'),
            ('我把收音机擦干净了。铃铛是姐夫修好的。', '我修好了铃铛。', '我把收音机擦干净了。'),
            ('我替弟弟背着包，他差点错过末班车。', '弟弟错过了末班车。', '我替弟弟背着包。'),
            ('我说错了，昨天我没买雨伞，我买了雨衣。', '昨天我买了雨伞。', '我买了雨衣。'),
        )
        for source, rejected, kept in scenarios:
            with self.subTest(source=source):
                turns = [user(0, source)]
                memories = [draft(rejected, [0]), draft(kept, [0])]
                self.assertEqual(self.validate(turns, memories, [[0], [0]]), [memories[1]])

    def test_sole_contradiction_loses_coverage(self):
        for source, wrong in (
            ('我没跟过去。', '我跟过去了。'),
            ('我本来想跟过去，最后还是忍住了。', '我跟过去了。'),
            ('我想追上去，最后还是忍住了。', '我追上去了。'),
            ('我差点把返程票退了，到最后还是没退。', '我把返程票退了。'),
            ('我差点没赶上早班车。', '我没赶上早班车。'),
            ('昨天我买了雨伞。', '昨天我没买雨伞。'),
            ('我不了解这件事。', '我了解这件事。'),
            ('昨天表弟把画册送到图书馆。', '昨天我把画册送到图书馆。'),
        ):
            with self.subTest(source=source):
                with self.assertRaisesRegex(LiveMemoryContractFailure, 'factWithoutFinalDraft'):
                    self.validate([user(0, source)], [draft(wrong, [0])], [[0]])

    def test_compatible_occurrence_or_context_prevents_false_conflict(self):
        for source, expression in (
            ('表弟把旧书捐给了社区，我也把旧书捐给了社区。', '我把旧书捐给了社区。'),
            ('姐姐把画册送到了学校，我也把画册送到了学校。', '我把画册送到了学校。'),
            ('妈妈和我一起把老相册搬上了楼。', '我妈和我一起把旧相册搬上了楼。'),
            ('哥哥把滑板车推进了库房。', '我哥把滑板车推进了库房。'),
            ('我本来打算换灯泡，后来还是换好了。', '我原计划换灯泡，后来确实换好了。'),
            ('我本来想跟过去，后来还是跟过去了。', '我跟过去了。'),
            ('昨天我没去公园，今天我去公园了。', '今天我去公园了。'),
            ('我并不是不喜欢在雨天散步。', '我喜欢在雨天散步。'),
            ('老师让我转告大家“我说错了”这句台词要说轻一点。', '老师让我转告大家“我说错了”这句台词要说轻一点。'),
            ('我原计划换画框，但没决定。', '我原计划换画框，但没决定。'),
        ):
            with self.subTest(source=source):
                memories = [draft(expression, [0])]
                self.assertEqual(self.validate([user(0, source)], memories, [[0]]), memories)

    def test_fragment_scope_and_projection_preserve_all_selected_coordinates(self):
        turns = [user(0, '  姐姐把画册送到了学校。  '), user(1, '我也把画册送到了学校。')]
        catalog = build_live_memory_evidence_catalog(DeepSeekLiveMemoryOrganizationProxy.normalize_turns(turns))
        first, second = [item['evidenceId'] for item in catalog]
        proof = review(turns, [[0, 1]], atoms=['a'])
        both = draft('我把画册送到了学校。', [7, 8], fragments=[first, second], atom='a')
        self.assertEqual(self.validate(turns, [both], [[0, 1]], proof=proof, responsibility_atom_ids=['a'],
            source_index_by_projected_index={0: 7, 1: 8}), [both])
        first_only = draft('我把画册送到了学校。', [7], fragments=[first], atom='a')
        with self.assertRaisesRegex(LiveMemoryContractFailure, 'factWithoutFinalDraft'):
            self.validate(turns, [first_only], [[0]], proof=review(turns, [[0]], atoms=['a']), responsibility_atom_ids=['a'],
                source_index_by_projected_index={0: 7, 1: 8})
        correct = draft('姐姐把画册送到了学校。', [7], fragments=[first], atom='a')
        self.assertEqual(self.validate(turns, [correct], [[0]], proof=review(turns, [[0]], atoms=['a']),
            responsibility_atom_ids=['a'], source_index_by_projected_index={0: 7, 1: 8}), [correct])

    def test_malformed_fragment_never_falls_back(self):
        turns = [user(0, '  我修好了台灯。  '), user(1, '我擦了桌子。')]
        first, second = [item['evidenceId'] for item in build_live_memory_evidence_catalog(
            DeepSeekLiveMemoryOrganizationProxy.normalize_turns(turns))]
        for fragments, reason in (([], 'evidenceInvalid'), ([first, first], 'evidenceInvalid'),
                                  ([first, ' ' + first], 'evidenceInvalid'), (['not-a-coordinate'], 'evidenceInvalid'),
                                  ([second], 'evidenceOutOfRange')):
            with self.subTest(fragments=fragments):
                with self.assertRaisesRegex(LiveMemoryContractFailure, reason):
                    self.validate(turns, [draft('我修好了台灯。', [0], fragments=fragments)], [[0]],
                                  proof=review(turns, [[0]], acts={1: 'conversationControl'}))

    def test_overt_adjacent_actor_correction_preserves_new_draft_and_retires_old(self):
        turns = [user(0, '我把雨衣送去了花房。'), user(1, '我刚说错了，是阿姨送去的，我只给她指路。')]
        first, second = [fragment['evidenceId'] for fragment in build_live_memory_evidence_catalog(turns)]
        memories = [draft('我把雨衣送去了花房。', [0], fragments=[first]),
                    draft('阿姨把雨衣送去了花房。', [0, 1], fragments=[first, second]),
                    draft('我只给她指路。', [1], fragments=[second])]
        proof = review(turns, [[0], [0, 1], [1]], acts={1: 'correction'})
        self.assertEqual(self.validate(turns, memories, [[0], [0, 1], [1]], proof=proof), memories[1:])
        proof['memoryAssessments'][0].update(verdict='superseded', supportingTurnIndices=[])
        self.assertEqual(self.validate(turns, memories, [[0], [0, 1], [1]], proof=proof), memories[1:])

    def test_correction_of_other_action_does_not_retire_prior_claim(self):
        turns = [user(0, '我把雨衣送去了花房。'), user(1, '我刚说错了，是阿姨拿来的。')]
        memories = [draft('我把雨衣送去了花房。', [0]), draft('是阿姨拿来的。', [1])]
        self.assertEqual(self.validate(turns, memories, [[0], [1]]), memories)

    def test_ambiguous_correction_of_repeated_action_leaves_other_objects_intact(self):
        turns = [user(0, '我送去了雨衣，还送去了帽子。'), user(1, '我刚说错了，是阿姨送去的。')]
        memories = [draft('我送去了雨衣。', [0]), draft('我送去了帽子。', [0]), draft('是阿姨送去的。', [1])]
        self.assertEqual(self.validate(turns, memories, [[0], [0], [1]]), memories)

    def test_repair_shell_does_not_restore_missing_coverage(self):
        for source, wrong in (
            ('我说错了，昨天我没买雨伞。', '昨天我买了雨伞。'),
            ('我说错了，昨天表弟把旧书捐给了社区。', '昨天我把旧书捐给了社区。'),
        ):
            with self.subTest(source=source):
                turns = [user(0, source)]
                with self.assertRaisesRegex(LiveMemoryContractFailure, 'factWithoutFinalDraft'):
                    self.validate(turns, [draft('我说错了。', [0]), draft(wrong, [0])], [[0], [0]],
                                  proof=review(turns, [[0], [0]], acts={0: 'correction'}))

    def test_prompt_request_keeps_selected_independent_facts_and_explicit_exclusions(self):
        adapter = DeepSeekLiveMemoryOrganizationProxy(Settings())
        turns = [user(0, '这项只给自己查。那一项可以留。')]
        memories = [draft('那一项可以留。', [0])]
        extraction = adapter.build_request(turns=turns)['json']
        support = adapter.build_support_request(turns=turns, memories=memories)['json']
        for request, version in ((extraction, adapter.prompt_version), (support, adapter.support_prompt_version)):
            prompt = request['messages'][1]['content']
            self.assertIn('行动人', prompt)
            self.assertIn('差点没做', prompt)
            self.assertIn('明确要求不留', prompt)
            self.assertIn('其他独立有据', prompt)
            self.assertIn('附属字段', prompt)
        self.assertEqual((extraction['temperature'], extraction['max_tokens']), (.1, 4096))
        self.assertEqual((support['temperature'], support['max_tokens']), (0, 4096))
        self.assertEqual(adapter.prompt_version, 'owner-truth-live-memory-organization-v8')
        self.assertEqual(adapter.support_prompt_version, 'owner-truth-live-memory-support-v6')
        self.assertIn('也不要计作遗漏', support['messages'][1]['content'])
        self.assertIn('意外漏项报漏', support['messages'][1]['content'])


if __name__ == '__main__':
    unittest.main()
