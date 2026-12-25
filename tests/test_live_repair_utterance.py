"""Synthetic-only regression for empty oral repairs; no provider or PG calls."""
import copy
import unittest
from uuid import uuid4

from app.services import owner_truth_live_memory_support as support
from app.services.owner_truth_live_memory_contract_errors import LiveMemoryContractFailure
from app.async_effects.owner_truth_candidate_extraction_worker import ModelAssistedOwnerTruthLiveConversationExtractor
from app.core.config import Settings
from app.services.owner_truth_live_long_memory import InMemoryLiveLongMemoryRepository, LiveLongMemoryRunIdentity, LiveLongMemoryBudgetPolicy
from tests import test_owner_truth_live_long_memory_pipeline as fixture

QUERY = '第一份合成报告交给谁？我说错了，我问的是第二份交给谁。'
SHELL = '我说错了。'
FACT = '我昨天把合成报告交给了林老师。'


def inputs(text, claims=None):
    turns = [{'index': 1, 'role': 'user', 'text': text, 'captureMode': 'live'}]
    memories = [fixture._typed_memory(claim, [1]) for claim in (claims or [SHELL])]
    review = {'schemaVersion': support.LIVE_MEMORY_SUPPORT_SCHEMA_VERSION,
              'turnAssessments': [{'turnIndex': 1, 'speechAct': 'correction'}],
              'memoryAssessments': [{'memoryIndex': i, 'verdict': 'supported', 'supportingTurnIndices': [1]}
                                    for i in range(len(memories))],
              'omittedFactBearingTurnIndices': []}
    return dict(turns=turns, memories=memories, review=review)


class RepairUtteranceTests(unittest.TestCase):
    def test_original_query_and_standalone_shell_are_empty(self):
        for text in (QUERY, QUERY.replace('，', '。'), QUERY.replace('，', ''), SHELL, '我问错了。', '我刚才说错了。'):
            with self.subTest(text=text):
                data = inputs(text, [SHELL if '交给谁' in text else text])
                before = copy.deepcopy(data)
                self.assertEqual(support.validate_live_memory_support(**data), [])
                self.assertEqual(data, before)

    def test_real_corrections_emotions_negation_events_and_reports_survive(self):
        for text in ('我说错了，合成报告不是周一交的，是周二。',
                     '我说错了，很后悔。', '我没有说错。',
                     '昨天台上我说错了，我问的是谁都没想起来。',
                     '她说：“我说错了，我问的是谁？”',
                     '老师说我说错了，我问的是谁。',
                     '我说错了，我问的是谁。这是昨天舞台上的经历。'):
            with self.subTest(text=text):
                data = inputs(text, [text])
                self.assertEqual(support.validate_live_memory_support(**data), data['memories'])
        # A model-condensed draft must not erase the historical/quoted context.
        for text in ('昨天台上我说错了，我问的是谁都没想起来。',
                     '她说：“我说错了，我问的是谁？”'):
            data = inputs(text)
            self.assertEqual(support.validate_live_memory_support(**data), data['memories'])
        data = inputs(SHELL)
        data['memories'][0].update(memoryKind='emotion', label=SHELL)
        self.assertEqual(support.validate_live_memory_support(**data), data['memories'])

    def test_mixed_query_keeps_real_fact_and_required_coverage(self):
        data = inputs(QUERY + FACT, [SHELL, FACT])
        self.assertEqual(support.validate_live_memory_support(**data), data['memories'][1:])
        self.assertEqual(support.validate_live_memory_support_with_coverage(**data)[1], data['review']['turnAssessments'])

    def test_factual_correction_with_separate_valid_draft_keeps_fact(self):
        data = inputs('我说错了，第二份合成报告其实交给了林老师。',
                      [SHELL, '第二份合成报告其实交给了林老师。'])
        self.assertEqual(support.validate_live_memory_support(**data), data['memories'][1:])

    def test_mixed_query_cannot_hide_omitted_substantive_content(self):
        with self.assertRaises(LiveMemoryContractFailure):
            support.validate_live_memory_support(**inputs(QUERY + FACT))

    def test_contract_errors_are_not_bypassed_by_filter(self):
        mutations = [
            lambda d: d['review'].update(schemaVersion='bad'),
            lambda d: d['review'].update(memoryAssessments=[]),
            lambda d: d['review'].update(omittedFactBearingTurnIndices=[1]),
            lambda d: d['review']['memoryAssessments'][0].update(verdict='uncertain'),
            lambda d: d['review']['memoryAssessments'][0].update(supportingTurnIndices=[True]),
            lambda d: d['review']['turnAssessments'][0].update(speechAct='query'),
        ]
        for mutate in mutations:
            data = inputs(QUERY)
            mutate(data)
            with self.subTest(review=data['review']), self.assertRaises(LiveMemoryContractFailure):
                support.validate_live_memory_support(**data)

    def test_owned_atom_review_cannot_silently_erase_an_atom(self):
        data = inputs(QUERY)
        data['memories'][0]['_atomIds'] = ['owned-1']
        data['review'].update(responsibilityAtomIds=['owned-1'], omittedOwnedAtomIds=[])
        self.assertEqual(support.validate_live_memory_support(**data, responsibility_atom_ids=['owned-1']), data['memories'])

    def test_no_query_false_positive_in_unrelated_wording(self):
        data = inputs('我说错了，我问的是谁都知道的事情。')
        self.assertEqual(support.validate_live_memory_support(**data), data['memories'])
        # Not a repair instruction, but still a pure question, not an assertion.
        data = inputs('我的问题是我说错了什么？')
        self.assertIsNone(support._repair_context(data['turns'][0]['text']))
        self.assertEqual(support.validate_live_memory_support(**data), [])


class _RepairProvider(fixture._CappedLegacyProvider):
    def __init__(self, mixed=False):
        super().__init__()
        self.mixed = mixed
        self.receipts = []

    def request_organization(self, *, turns, **kwargs):
        self.organization_requests += 1
        memories = [fixture._typed_memory(SHELL, [1])] + (
            [fixture._typed_memory(FACT, [1])] if self.mixed else [])
        catalog = support.build_live_memory_evidence_catalog(turns)
        for memory in memories:
            anchor = '我说错了' if memory['claim'] == SHELL else FACT
            memory['_sourceEvidenceFragmentIds'] = [item['evidenceId'] for item in catalog if anchor in item['text']]
        return {'memories': memories}

    def request_support_review(self, *, turns, memories, **kwargs):
        review = super().request_support_review(turns=turns, memories=memories, **kwargs)
        self.receipts.append(copy.deepcopy(review))
        return review


class RepairWorkerTests(unittest.TestCase):
    def test_legacy_and_long_pipeline_empty_mixed_and_replay(self):
        for pipeline in (False, True):
            for mixed in (False, True):
                with self.subTest(pipeline=pipeline, mixed=mixed):
                    provider = _RepairProvider(mixed)
                    repository = InMemoryLiveLongMemoryRepository()
                    data = inputs(QUERY + (FACT if mixed else ''))
                    intent, source = fixture.OwnerTruthLiveLongMemoryPipelineRedTests._input(
                        source_id=str(uuid4()), turns=data['turns'])
                    extractor = ModelAssistedOwnerTruthLiveConversationExtractor(
                        settings=Settings(owner_truth_live_memory_organization_enabled=True,
                                          owner_truth_live_long_memory_pipeline_enabled=pipeline),
                        organizer=provider, support_reviewer=provider, relation_reviewer=provider,
                        run_repository=repository)
                    command = extractor.extract(intent=intent, source=source)
                    self.assertEqual([p.content['claim'] for p in command.proposals], [FACT] if mixed else [])
                    if pipeline:
                        identity = LiveLongMemoryRunIdentity('owner-live-long-test', 'vault-live-long-test',
                                                            'product-session-long-test', 1, 7)
                        snapshot = repository.snapshot(identity.run_id)
                        coverage = snapshot['units'][0]['coverage']
                        self.assertEqual(coverage['requiredUserTurnIndices'], [1] if mixed else [])
                        self.assertEqual(coverage['excludedUserTurnIndices'], [] if mixed else [1])
                        attempts = snapshot['providerRequestCount']
                        replay = extractor.extract(intent=intent, source=source)
                        self.assertEqual(len(replay.proposals), len(command.proposals))
                        self.assertEqual(repository.snapshot(identity.run_id)['providerRequestCount'], attempts)
                    self.assertTrue(all(r['turnAssessments'][0]['speechAct'] == 'assertion' for r in provider.receipts))

    def test_private_preorganization_excludes_empty_shell_before_atom_creation(self):
        repository = InMemoryLiveLongMemoryRepository()
        provider = _RepairProvider()
        identity = LiveLongMemoryRunIdentity('owner-live-long-test', 'vault-live-long-test', 'repair-preorganize', 1, 7)
        policy = LiveLongMemoryBudgetPolicy()
        repository.register_segment(identity=identity, message_id=str(uuid4()), sequence=1,
                                    role='user', text=QUERY, text_hash=fixture._digest(QUERY), policy=policy)
        repository.finalize_open_unit(run_id=identity.run_id, policy=policy)
        extractor = ModelAssistedOwnerTruthLiveConversationExtractor(
            settings=Settings(owner_truth_live_memory_organization_enabled=True,
                              owner_truth_live_long_memory_pipeline_enabled=True),
            organizer=provider, support_reviewer=provider, relation_reviewer=provider,
            run_repository=repository)
        result = extractor.preorganize_once(worker_id='repair-test')
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(result['atomCount'], 0)
        coverage = repository.snapshot(identity.run_id)['units'][0]['coverage']
        self.assertEqual(coverage['requiredUserTurnIndices'], [])
        self.assertEqual(coverage['excludedUserTurnIndices'], [1])


class ReviewBoundaryTests(unittest.TestCase):
    def test_mixed_follow_up_is_not_a_pure_question(self):
        for text in ('我说错了，我问的是哪天，我后来改成周三了。',
                     '我说错了，第二份其实交给了林老师。',
                     '我说错了，我问的是谁；后来想起来是小张。'):
            with self.subTest(text=text):
                with self.assertRaisesRegex(LiveMemoryContractFailure, 'factWithoutFinalDraft'):
                    support.validate_live_memory_support(**inputs(text))

    def test_no_trailing_punctuation_or_inner_pause(self):
        for text in ('我说错了我问的是第二份交给谁', QUERY.rstrip('。')):
            self.assertEqual(support.validate_live_memory_support(**inputs(text)), [])

    def test_repair_and_real_answer_in_one_breath(self):
        fact = '我后来改成周三了。'
        data = inputs('我说错了，我问的是哪天，' + fact, [SHELL, fact])
        self.assertEqual(support.validate_live_memory_support(**data), data['memories'][1:])

    def test_same_text_with_quoted_or_historical_source(self):
        for text in ('她当时只说了一句“我说错了”。', '在答辩那天我说错了。'):
            data = inputs(text)
            self.assertEqual(support.validate_live_memory_support(**data), data['memories'])

    def test_completed_job_without_new_candidates_or_replays(self):
        from tests import test_owner_truth_candidate_extraction_worker as worker
        fixture_case = worker.OwnerTruthCandidateExtractionWorkerTests()
        fixture_case.setUp()
        data = inputs(QUERY)
        store = worker._Store(
            vault_id=fixture_case.vault_id,
            owner_subject_id=fixture_case.owner_subject_id,
            source_id=fixture_case.source_id,
            source_content_hash=fixture._digest(QUERY),
            source_text=QUERY,
            source_metadata={
                'captureMode': 'live',
                'sourcePolicy': 'userEvidenceOnly',
                'conversationTurns': data['turns'],
            },
        )
        store.lease_repository.seed(fixture_case.intent)
        provider = _RepairProvider()
        extractor = ModelAssistedOwnerTruthLiveConversationExtractor(
            settings=Settings(owner_truth_live_memory_organization_enabled=True),
            organizer=provider,
        )
        runtime = fixture_case._worker(store=store, extractor=extractor)
        result = runtime.run_once()
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(result['reason'], 'candidateExtractionCompletedNoChange')
        self.assertEqual(result['candidateCount'], 0)
        self.assertEqual(store.candidate_repository.snapshot()['candidates'], {})
        self.assertEqual(runtime.run_once()['status'], 'idle')
        self.assertEqual((provider.organization_requests, provider.support_requests), (1, 1))
