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

    def test_adjacent_explicit_self_revision_never_publishes_obsolete_prefix(self):
        for source, stale, current in (
            ("我刚做好一双布鞋，同时把前面的数量更正成三双。", "我刚做好一双布鞋。", "我刚做好三双布鞋。"),
            ("我写了两封信，把刚才的数量改为四封。", "我写了两封信。", "我写了四封信。"),
            ("我今天收到了证书，同时把上面提到的时间改为昨天。", "我今天收到了证书。", "我昨天收到了证书。"),
            ("我昨天寄出了画册，把前面的日期更正成前天。", "我昨天寄出了画册。", "我前天寄出了画册。"),
        ):
            with self.subTest(source=source):
                turns = [user(0, source)]
                memories = [draft(stale, [0]), draft(current, [0])]
                self.assertEqual(self.validate(turns, memories, [[0], [0]]), memories[1:])
                with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
                    self.validate(turns, memories[:1], [[0]])
        for source in ("我昨天画了一张画，把前面的数量改为一张。", "我昨天画了一张画，把前面的数量改为两封。",
                       "我昨天画了一张画，老师把上面的日期改为今天。", "我昨天画了一张画，想把前面的日期改为今天。",
                       "我昨天画了一张画，把前面的日期改为昨天。"):
            with self.subTest(source=source):
                self.assertEqual(len(self.validate([user(0, source)], [draft("我昨天画了一张画。", [0])], [[0]])), 1)

    def test_unfinished_quote_condition_and_paired_feeling_are_not_complete(self):
        for source, partial in (
            ("我刚想起她说“我做好了饭，同时把药放在餐桌上”。", "我刚想起她说“我做好了饭。"),
            ("我听他说「我修好了车，也给车打了气」。", "我听他说「我修好了车。"),
            ("我如果领到了补贴，同时把申请表寄到外地就行。", "我如果领到了补贴。"),
            ("我如果拿到了通知，就给你打电话。", "我如果拿到了通知。"),
            ("我今天既感到快乐，同时又有点伤心。", "我今天既感到快乐。"),
            ("我既有些开心，又有点难过。", "我既有些开心。"),
        ):
            with self.subTest(source=source):
                turns = [user(0, source)]
                with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
                    self.validate(turns, [draft(partial, [0])], [[0]])
                self.assertEqual(self.validate(turns, [draft(source, [0])], [[0]]), [draft(source, [0])])
        source = "我既有些开心，又有点难过。"
        good = [draft("我高兴。", [0]), draft("我伤心。", [0])]
        self.assertEqual(self.validate([user(0, source)], good, [[0], [0]]), good)

    def test_parallel_feelings_preserve_explicit_negation(self):
        for source, inverted in (
            ("我今天既快乐，同时又不伤心。", "我开心，同时也难过。"),
            ("我今天既不快乐，同时又不伤心。", "我不开心，但我很伤心。"),
            ("我既有些开心，又有点难过。", "我有些开心，但我不难过。"),
            ("我今天既感到快乐，同时又有点伤心。", "我很快乐，同时妹妹很伤心。"),
        ):
            with self.subTest(source=source):
                turns = [user(0, source)]
                intact = draft(source, [0])
                self.assertEqual(self.validate(turns, [intact], [[0]]), [intact])
                with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
                    self.validate(turns, [draft(inverted, [0])], [[0]])

    def test_near_miss_and_known_alias_cannot_invert_a_supported_statement(self):
        for source, bad, good in (
            ("昨天那趟列车我差点没赶上，最后赶上了。", "我没赶上那趟列车。", "我最后赶上了那趟列车。"),
            ("我准备去首都图书馆查资料。", "我准备去国图查资料。", "我准备去首都图书馆查资料。"),
        ):
            with self.subTest(source=source):
                with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
                    self.validate([user(0, source)], [draft(bad, [0])], [[0]])
                self.assertEqual(self.validate([user(0, source)], [draft(good, [0])], [[0]]), [draft(good, [0])])
        for text in ("我差点没赶上末班车，最后还是没赶上。", "我没赶上早班车。",
                     "我去国家图书馆查过资料。", "我去北医三院附近散步。"):
            memory = draft(text.replace("国家图书馆", "国图"), [0])
            self.assertEqual(self.validate([user(0, text)], [memory], [[0]]), [memory])

    def test_earlier_booking_with_explicit_replacement_must_not_remain_supported(self):
        turns = [user(0, "我把例会定在二楼小厅了。"), user(1, "刚说岔了，我其实改到了四楼大厅，二楼没订。")]
        memories = [draft("我把例会定在了二楼小厅。", [0]), draft("我把例会定在了四楼大厅。", [1])]
        proof = review(turns, [[0], [1]], acts={1: "correction"})
        with self.assertRaisesRegex(LiveMemoryContractFailure, "supportValidate"):
            self.validate(turns, memories, [], proof=proof)
        proof["memoryAssessments"][0].update(verdict="superseded", supportingTurnIndices=[])
        self.assertEqual(self.validate(turns, memories, [], proof=proof), memories[1:])

    def test_negative_result_binds_actor_time_and_destination_and_alias_is_not_a_substring(self):
        for source, claim in (
            ("上周那班早班机我差点没赶上，最后在登机口关闭前跑进去了。昨天我没赶上火车。", "我昨天没赶上火车。"),
            ("昨天那趟火车我差点没赶上，还好在车门关闭前挤上去了。", "我赶上了那趟火车。"),
            ("我去国家图书馆借书。", "我去中国国家图书馆借书。"),
            ("我去市图书馆参加展览。", "我去市图书馆参加中国图书展。"),
            ("我去首都图书馆，平时我自己把它叫国图。", "我去国图。"),
            ("我在北京大学第三医院做过检查。", "我在北医三院做过检查。"),
            ("我把例会定在了三楼。", "我把例会定在三楼。"),
        ):
            with self.subTest(claim=claim):
                memory = draft(claim, [0])
                self.assertEqual(self.validate([user(0, source)], [memory], [[0]]), [memory])
        for source, bad in (
            ("昨天那趟火车我差点没赶上，还好在车门关闭前挤上去了。", "我昨天没赶上那趟火车。"),
            ("我去市图书馆参加展览。", "我去国图参加展览。"),
        ):
            with self.subTest(bad=bad), self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
                self.validate([user(0, source)], [draft(bad, [0])], [[0]])

    def test_negation_or_someone_elses_feeling_does_not_cover_the_owners(self):
        for claim in ("我不舍，但并没有为老师高兴。", "我舍不得，同学为老师高兴。", "我舍不得，又为同学高兴。"):
            with self.subTest(claim=claim), self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
                self.validate([user(0, "我既舍不得，又为老师感到高兴。")], [draft(claim, [0])], [[0]])

    def test_correct_parallel_paraphrase_and_refused_sibling(self):
        for source, claim in (
            ("我修好了单车，也给父母寄去了两本书。", "我修了单车，还给爸妈邮寄了2本书。"),
            ("我既舍不得，又为同学感到高兴。", "我虽然不舍，也替同学开心。"),
            ("我修好了单车，也给同学寄去了两本书，寄书的事别记。", "我修好了单车。"),
        ):
            with self.subTest(claim=claim):
                memory = draft(claim, [0])
                self.assertEqual(self.validate([user(0, source)], [memory], [[0]]), [memory])

    def test_coverage_requires_both_explicit_facets_not_just_a_shared_index(self):
        for source, first, second in (
            ("得知搬迁时，我既舍不得，又为店主感到高兴。", "我为店主高兴。", "我心里有些不舍。"),
            ("收到通知时，我既激动得睡不着，又有点担心路远。", "我激动得睡不着。", "我有点担心路远。"),
            ("周末我修好了单车，也给朋友寄去了两本书。", "我修好了单车。", "我给朋友寄去了两本书。"),
        ):
            with self.subTest(source=source):
                turns = [user(0, source)]
                memories = [draft(first, [0]), draft(second, [0])]
                self.assertEqual(self.validate(turns, memories, [[0], [0]]), memories)
                with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
                    self.validate(turns, memories[:1], [[0]])
                proof = review(turns, [[0], [0]])
                proof["memoryAssessments"][1].update(verdict="unsupported", supportingTurnIndices=[])
                with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
                    self.validate(turns, memories, [], proof=proof)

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


class EventCoverageTests(unittest.TestCase):
    """Exercise the actual handoff from decoded organization to support and proof."""

    def organize(self, text, summaries, *, rejected=(), extra=None, mutate=None):
        from hashlib import sha256
        from app.async_effects.owner_truth_candidate_extraction_worker import (
            ModelAssistedOwnerTruthLiveConversationExtractor,
        )
        from app.services.owner_truth_live_long_memory import (
            InMemoryLiveLongMemoryRepository, LiveLongMemoryBudgetPolicy,
            LiveLongMemoryRunIdentity, LiveLongMemoryUnitPlan,
        )

        turns = [user(1, text)]
        if extra:
            turns.append(user(3, extra))
        catalog = build_live_memory_evidence_catalog(turns)
        originals = []
        for entry in summaries:
            summary, ref = entry if isinstance(entry, tuple) else (entry, 0)
            originals.append(dict(
                draft(summary, [1], fragments=[catalog[ref]["evidenceId"]]),
                factType="event", dimensions=["lifeEvents"], predicate="occurred",
                facets={"people": [], "confidence": 0.9},
            ))
        if mutate:
            mutate(originals)
        snapshot = deepcopy(originals)
        requests = []

        class Provider:
            def request_organization(self, *, turns):
                return {"memories": originals}

            def request_support_review(self, *, turns, memories):
                requests.append(deepcopy(memories))
                result = review(turns, [[1]] * len(memories), acts={3: "conversationControl"})
                for item, memory in zip(result["memoryAssessments"], memories):
                    if memory["summary"] in rejected:
                        item.update(verdict="unsupported", supportingTurnIndices=[])
                return result

        repo = InMemoryLiveLongMemoryRepository()
        identity = LiveLongMemoryRunIdentity("owner", "vault", "session", 1, 1)
        repo.begin_or_load(identity, LiveLongMemoryBudgetPolicy())
        plan = LiveLongMemoryUnitPlan(identity.run_id, 0, "atomExtraction", 1, tuple(
            dict(index=t["index"], role="user", textHash=sha256(t["text"].encode()).hexdigest())
            for t in turns
        ))
        repo.record_unit(plan)
        worker = ModelAssistedOwnerTruthLiveConversationExtractor(
            settings=Settings(), organizer=Provider(), run_repository=repo,
        )
        kept, *_ = worker._organize_validate_fragment(
            chunk=turns, unit_plan=plan, retry_context=None, stage_reporter=None,
        )
        self.assertEqual(originals, snapshot)
        self.assertEqual(len(requests), 1)
        self.assertEqual(len(repo.snapshot(plan.run_id)["attempts"]), 2)
        for result in kept:
            self.assertTrue(result["_supportProofHash"])
            self.assertIn(result["summary"], [m["summary"] for m in requests[0]])
            self.assertEqual(len(result["_sourceEvidenceRanges"]), 1)
            bound = result["_sourceEvidenceRanges"][0]
            self.assertEqual(bound["textHash"], sha256(text[bound["start"]:bound["end"]].encode()).hexdigest())
        return [m["summary"] for m in kept], requests[0]

    def test_repair_only_missing_or_contradictory_event_before_review(self):
        for text, known, wrong, expected in (
            ("我把布铺平了，四角压着鹅卵石。", "我把布铺平了。", "我用鹅卵石压住了布的四角。", "四角压着鹅卵石。"),
            ("哥哥把滑板车推进了库房，我只在门口等他。", "我只在门口等哥哥。", "我把滑板车推进了库房。", "哥哥把滑板车推进了库房。"),
            ("我替小姨扶着梯子，她把风铃挂在门楣上。", "我替小姨扶着梯子。", None, "小姨把风铃挂在门楣上。"),
            ("我把收音机擦干净了。铃铛是姐夫修好的。", "我把收音机擦干净了。", "我修好了铃铛。", "铃铛是姐夫修好的。"),
            ("我替弟弟背着包，他差点错过末班车。", "我替弟弟背着包。", "弟弟错过了末班车。", "弟弟差点错过末班车。"),
            ("我替姐姐拿着伞，她把明信片放进了信箱。", "我替姐姐拿着伞。", None, "姐姐把明信片放进了信箱。"),
        ):
            with self.subTest(text=text):
                bad = [(wrong, int("。" in text[:-1]))] if wrong else []
                for entries in ([known] + bad, bad + [known]):
                    kept, proposed = self.organize(text, entries, rejected=[wrong])
                    self.assertCountEqual(kept, [known, expected])
                    self.assertEqual([m["summary"] for m in proposed], kept)
                    self.assertEqual(self.organize(text, entries, rejected=[expected])[0], [known])
                    good = [known, (expected, int("。" in text[:-1]))]
                    self.assertEqual(self.organize(text, good)[0], [known, expected])

    def test_dependent_suffix_remains_verbatim(self):
        for text in (
            "我上周本想寄出请帖，最后还是没寄。", "我昨天没去看演出，后来改票赶上了下半场。",
            "我昨天听到他说自己考到了证书，同时把简历寄到了公司。", "我周二讲了一个故事，同时把它放进了我的新书。",
            "我昨天买好火车票，另外把回程票也一起买了。", "我亲手写好贺卡，同时把贺卡放进信封里。",
            "我昨天给乐团录了歌，同时把第二段唱错了。", "我刚得到了通知，同时把消息藏在心里只是怕吓到家人。",
            "我把旧桌子修好了，只是抽屉还拉不开。", "我昨天走到了桥边，同时把那件事放在了一旁。",
            "我昨天织好手套，同时把没有织完的另一只放到篮子里。", "我刚把箱子装好了，只是扣子还扣不上。",
        ):
            with self.subTest(text=text):
                kept, proposed = self.organize(text, [text.split("，")[0] + "。"])
                self.assertEqual([m["summary"] for m in proposed], [text])
                self.assertEqual(kept, [text])

    def test_ambiguous_storage_scope_is_not_permission_or_a_previous_turn_edit(self):
        from app.services.owner_truth_live_memory_support import live_support_turns

        text = "我今天接到了电话，同时把上句话记在纸上提醒自己千万别存。"
        first = user(1, "我收到了花。")
        self.assertEqual(live_support_turns([first, user(3, text)]), [first])
        self.assertEqual(live_support_turns([user(1, first["text"] + text)]), [first])
        for unchanged in ("他说：“" + text + "”", text.replace("别存", "别存钱"), text[:-1] + "吗？"):
            turns = [user(1, unchanged)]
            self.assertEqual(live_support_turns(turns), turns)

    def test_no_borrowing_or_rewriting_independent_drafts(self):
        for text in (
            "我把门掩上了，同时把篮子放在了窗台。", "我亲手刻好木章，另外把新买的车票收进钱包。",
            "我昨天包了饺子，同时把围裙挂在木架上。", "我替哥哥扶着梯子，她把篮子挂好了。",
            "我替姐姐扶着梯子，她把这句话写了下来别记。", "我昨天修好窗子，同时把它放在柜子里别保存。",
        ):
            with self.subTest(text=text):
                first = text.split("，")[0] + "。"
                self.assertEqual(self.organize(text, [first])[0], [first])
        text = "我替小姨扶着梯子，她把风铃挂在门楣上。"
        first = "我替小姨扶着梯子。"
        for fields in (dict(qualifiers={"polarity": "negative"}), dict(object="其他物品"),
                       dict(_atomIds=["already-bound"]), dict(affect={"confidence": .8})):
            self.assertEqual(self.organize(text, [first], mutate=lambda items: items[0].update(fields))[0], [first])
        self.assertEqual(self.organize(text, [first], extra="刚才说错了，其实是另一位。")[0], [first])
        self.assertEqual(self.organize("我今天接到了电话。" + text, ["我今天接到了电话。"])[0], ["我今天接到了电话。"])

    def test_unsupported_full_statement_cannot_be_split_to_retry_the_prefix(self):
        text = "我昨天没去看展，后来改票赶上了末场。"
        with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
            self.organize(text, ["我昨天没去看展。"], rejected=[text])

    def test_existing_other_actor_not_a_state_and_no_new_ambiguous_attribution(self):
        for text in (
            "我把门关好了，哥哥挂着耳机。", "我把相册包好了，我拿着书包。", "我替姐姐拉着妹妹，她把花拿走了。",
            "我替姐姐抱着小安，她把衣服放好了。", "我替姐姐拿着包，她把桌上的票放好了别留。",
            "我把窗户关好了，他挂着领带。",
        ):
            with self.subTest(text=text):
                first = text.split("，")[0] + "。"
                self.assertEqual(self.organize(text, [first])[0], [first])

    def test_existing_question_only_gate_is_not_bypassed(self):
        # The original declarative_part gate excludes this entire mixed question.
        kept, submitted = self.organize("我替姐姐提着箱子，她把信放在桌上了吗？", ["我替姐姐提着箱子。"])
        self.assertEqual([m["summary"] for m in submitted], ["我替姐姐提着箱子。"])
        self.assertEqual(kept, [])

    def test_literal_dependent_event_retains_owner_review_for_live_only(self):
        from app.domain.owner_truth.echo_evidence import review_evidence
        from app.services.owner_truth_live_topics import _member_review

        for text in ("我今天没去看戏，后来赶上了最后一场。", "我昨天修好了车，只是车门仍然关不上。"):
            self.assertFalse(review_evidence(text, [text])["requiresIndividualReview"])
            self.assertTrue(_member_review(text, [text])["requiresIndividualReview"])
        for text in ("我昨天修好了车。", "我今天寄出了信，同时把房间收拾好了。"):
            self.assertEqual(_member_review(text, [text]), review_evidence(text, [text]))

    def test_skip_rebound_or_split_input_and_at_capacity(self):
        from app.services.owner_truth_live_memory_support import prepare_live_event_review

        text = "我替姐姐拿着包，她把围巾放进了箱子。"
        turns = [user(1, text)]
        event = dict(draft("我替姐姐拿着包。", [1], fragments=[build_live_memory_evidence_catalog(turns)[0]["evidenceId"]]),
                     factType="event", dimensions=["lifeEvents"], predicate="occurred", facets={"confidence": .8})
        for batch, item, limit in (
            (turns, event, 1), ([dict(turns[0], _sourceStart=0)], event, 8),
            (turns, dict(event, _sourceEvidenceFragmentIds=["f" * 64]), 8),
            (turns, dict(event, sourceTurnIndices=[1, 2]), 8), (turns, dict(event, _supportProofHash="x"), 8),
            (turns, dict(event, facets={"values": [{"value": "未知"}]}), 8),
        ):
            self.assertEqual(prepare_live_event_review(batch, [item], limit=limit), [item])
        changed = prepare_live_event_review(turns, [event], limit=8)
        self.assertEqual(len(changed), 2)
        self.assertEqual(prepare_live_event_review(turns, changed, limit=8), changed)
        self.assertEqual(changed[0], event)

    @staticmethod
    def structured(item, *, time=None, place=None, people=(), places=(), polarity="positive"):
        def entries(values):
            return [dict(value=value, evidenceMode="ownerStated", confidence=1, sourceTurnIndices=[1])
                    for value in values]

        item.update(object=None, facets=dict(
            people=entries(people), places=entries(places), time=entries([time] if time else []),
            confidence=.9, relationships=[], emotions=[], habits=[],
        ), qualifiers=dict(
            currentApplicability="historical", polarity=polarity, scenario=None, place=place,
            superlativeAsserted=False, strengthExpression=None,
            validTime=dict(start=None, end=None, expression=time, precision="unknown"),
        ))
        return item

    def test_reported_speech_keeps_unresolved_subject_before_vote(self):
        for speaker, action in (("他", "把简历寄到了公司"), ("她", "把作品交给了同事")):
            first = f"我昨天听到{speaker}说自己通过了考试"
            source = first + "，同时" + action + "。"
            wrong = f"我昨天听到{speaker}说自己" + action + "。"
            def annotated(items):
                for item in items:
                    self.structured(item, time="昨天", people=[speaker])
            for pair in ([first + "。", wrong], [wrong, first + "。"], [wrong]):
                kept, submitted = self.organize(source, pair, mutate=annotated)
                self.assertEqual(kept, [source])
                self.assertEqual(submitted[0]["facets"]["people"][0]["value"], speaker)
                self.assertEqual(submitted[0]["qualifiers"]["validTime"]["expression"], "昨天")
            with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
                self.organize(source, [first + "。", wrong], rejected=[source], mutate=annotated)
            explicit = first + "，同时我" + action + "。"
            honest = [first + "。", "我" + action + "。"]
            self.assertEqual(self.organize(explicit, honest, mutate=annotated)[0], honest)

    def test_stale_supported_vote_cannot_decide_an_unresolved_subject(self):
        source = "我昨天听到她说自己得了奖，同时把照片寄给了家人。"
        turns = [user(1, source)]
        for body in ("我昨天听到她说自己把照片寄给了家人。", "她把照片寄给了家人。", "我把照片寄给了家人。"):
            with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
                validate_live_memory_support_with_coverage(
                    turns=turns, memories=[draft(body, [1])], review=review(turns, [[1]]),
                )

    def test_keep_source_without_fabricated_location_or_group_as_person(self):
        for group in ("乐团", "合唱团"):
            text = f"我昨天给{group}录了歌，同时把第二段唱错了。"
            kept, sent = self.organize(text, [text], mutate=lambda xs: self.structured(
                xs[0], time="昨天", people=[group], polarity="unknown"))
            self.assertEqual(kept, [text])
            self.assertEqual(sent[0]["facets"]["people"], [])
            self.assertEqual(sent[0]["facets"]["time"][0]["value"], "昨天")
        for target in ("库房", "车库"):
            for spot in ("门口", target + "门口"):
                text = f"哥哥把车推进了{target}，我只在{spot}等他。"
                kept, sent = self.organize(text, [text], mutate=lambda xs: self.structured(
                    xs[0], place=target + "门口", people=["哥哥"], places=[target, target + "门口"]))
                self.assertEqual(kept, [text])
                self.assertEqual(sent[0]["qualifiers"]["place"], None if spot == "门口" else spot)
                self.assertEqual([x["value"] for x in sent[0]["facets"]["places"]],
                                 [target] if spot == "门口" else [target, spot])
                self.assertEqual(sent[0]["facets"]["people"][0]["value"], "哥哥")

    def test_literal_prefix_restores_only_compatible_structured_events(self):
        for text, attrs in (
            ("我上周本想寄出请帖，最后还是没寄。", dict(time="上周", polarity="unknown")),
            ("我昨天没去看演出，后来改票赶上了下半场。", dict(time="昨天")),
            ("我周二讲了一个故事，同时把它放进了我的新书。", dict(time="周二")),
            ("我昨天买好火车票，另外把回程票也一起买了。", dict(time="昨天")),
            ("我亲手写好贺卡，同时把贺卡放进信封里。", {}),
            ("我昨天给乐团录了歌，同时把第二段唱错了。", dict(time="昨天", people=["乐团"], polarity="unknown")),
            ("我把旧桌子修好了，只是抽屉还拉不开。", dict(polarity="unknown")),
            ("我昨天走到了桥边，同时把那件事放在了一旁。", dict(time="昨天", place="桥边", places=["桥边"])),
        ):
            with self.subTest(text=text):
                prefix = text.split("，")[0] + "。"
                kept, sent = self.organize(text, [prefix], mutate=lambda xs: self.structured(xs[0], **attrs))
                self.assertEqual(kept, [text])
                self.assertEqual(sent[0]["qualifiers"], self.structured({}, **attrs)["qualifiers"])
                self.assertEqual([p["value"] for p in sent[0]["facets"]["places"]], attrs.get("places", []))

    def test_no_repair_on_incompatible_scope_or_mixed_metadata(self):
        text = "我昨天写好请帖，同时把请帖放进抽屉里。"
        prefix = "我昨天写好请帖。"
        for attrs in (dict(time="今天"), dict(place="操场"), dict(polarity="negative"), dict(people=["邻居"])):
            self.assertEqual(self.organize(text, [prefix], mutate=lambda xs: self.structured(xs[0], **attrs))[0],
                             [prefix])
        def mutate(items):
            self.structured(items[0], time="昨天")["facets"]["time"][0]["sourceTurnIndices"] = [2]
        self.assertEqual(self.organize(text, [prefix], mutate=mutate)[0], [prefix])
        text = "我昨天替姐姐提着包，她把信放进了邮箱。"
        self.assertEqual(len(self.organize(text, [text.split("，")[0] + "。"],
                                          mutate=lambda xs: self.structured(xs[0], people=["姐姐"]))[0]), 1)

    def test_rephrased_coupled_events_still_need_individual_confirmation(self):
        from app.services.owner_truth_live_topics import _member_review
        for text, summary in (
            ("我周二讲了一个故事，同时把它放进了我的新书。", "我周二讲了一个故事，并把它放进了我的新书。"),
            ("我昨天买好火车票，另外把回程票也一起买了。", "我昨天买好了火车票，也一起买了回程票。"),
            ("我亲手写好贺卡，同时把贺卡放进信封里。", "我亲手写好贺卡，并把贺卡放进信封里。"),
            ("我把旧桌子修好了，只是抽屉还拉不开。", "我把旧桌子修好了，但抽屉还拉不开。"),
        ):
            with self.subTest(text=text):
                self.assertTrue(_member_review(summary, [text])["requiresIndividualReview"])

    def test_independent_support_guard_for_unreviewed_provider_annotations(self):
        for text, fields in (
            ("哥哥把车推进了车库，我只在门口等他。", dict(place="车库门口", places=["车库", "车库门口"])),
            ("我昨天给合唱团录了歌，同时把第二段唱错了。", dict(people=["合唱团"])),
        ):
            turns = [user(1, text)]
            entry = build_live_memory_evidence_catalog(turns)[0]
            raw = self.structured(dict(
                draft(text, [1], fragments=[entry["evidenceId"]]),
                factType="event", dimensions=["lifeEvents"], predicate="occurred",
            ), **fields)
            previous = deepcopy(raw)
            kept, _ = validate_live_memory_support_with_coverage(
                turns=turns, memories=[raw], review=review(turns, [[1]]))
            self.assertEqual(raw, previous)
            self.assertEqual(kept[0]["summary"], text)
            self.assertIsNone(kept[0]["qualifiers"]["place"])
            self.assertFalse(kept[0]["facets"]["people"])
            self.assertNotIn("车库门口", [x["value"] for x in kept[0]["facets"]["places"]])

    def test_reported_pair_confidence_can_only_be_conservative(self):
        text = "我昨天听到她说自己通过了考试，同时把材料寄给了老师。"
        first = "我昨天听到她说自己通过了考试。"
        second = "我昨天听到她说自己把材料寄给了老师。"
        def mutate(items):
            for item in items:
                self.structured(item, time="昨天", people=["她"])
            items[1]["facets"]["confidence"] = .65
        for statements in ([first, second], [second, first]):
            kept, submitted = self.organize(text, statements, mutate=mutate)
            self.assertEqual(kept, [text])
            self.assertEqual(submitted[0]["facets"]["confidence"], .65)

    def test_literal_repair_does_not_cross_a_time_change_or_remove_a_real_person(self):
        first = "我昨天讲了一个故事。"
        text = "我昨天讲了一个故事，同时把它放在明天的讲义里。"
        self.assertEqual(self.organize(text, [first], mutate=lambda xs:
                                       self.structured(xs[0], time="昨天"))[0], [first])
        text = "我昨天给乐团老师录了歌，同时把第二段唱错了。"
        _, sent = self.organize(text, [text], mutate=lambda xs: self.structured(xs[0], people=["乐团老师"]))
        self.assertEqual(sent[0]["facets"]["people"][0]["value"], "乐团老师")

    def test_unresolved_storage_cannot_be_approved_by_a_stale_full_turn_vote(self):
        text = "我今天接到了电话，同时把上句话记在纸上提醒自己千万别存。"
        turns = [user(1, text)]
        for body in [text, "我今天接到了电话。"]:
            with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
                validate_live_memory_support_with_coverage(
                    turns=turns, memories=[draft(body, [1])], review=review(turns, [[1]]),
                )


if __name__ == '__main__':
    unittest.main()
