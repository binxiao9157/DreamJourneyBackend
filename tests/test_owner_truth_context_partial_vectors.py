"""A partial semantic index must not crowd both direct facts out of an answer."""
import unittest

from tests import test_owner_truth_context_shadow as fixture
from app.services.owner_truth_memory_search_read import OwnerTruthMemorySearchReadService


class PartialVectorContextTests(unittest.TestCase):
    query = "礼堂开幕那天，横幅上的字是谁写的？门旁的风铃最后留了吗？"

    def setUp(self):
        f = self.f = fixture.OwnerTruthContextShadowTests()
        f.setUp()
        self.ranker = fixture.OwnerTruthMemorySearchHybridRanker(fixture._HybridProvider())
        self.service = fixture.OwnerTruthContextShadowBuildService(
            f.store, enabled=True, hybrid_ranker=self.ranker
        )

    def prepare(self, *, restricted=False, weak=False, full_window=False):
        f = self.f
        clues = ["礼堂开幕那天，横幅上的字是邻居写的", "礼堂开幕那天，门旁的风铃留在原处"]
        if weak:
            clues = ["那天那天那天那天在外地", "最后最后最后最后才有车"]
        # Different objects and events. All match some words, none answers the question.
        noise = ["那天我在" + place + "记录气温" for place in
                 ("山顶", "河口", "街角", "塔下", "桥边", "海滩", "古井", "厨房", "车站", "茶庄")]
        if full_window:
            noise.extend(f"那天在亭子{i}记录气温" for i in range(8))
            # Pure semantic results occupy both remaining slots in the top 20.
            noise.extend(("茶杯很干净", "门票丢失了"))
        self.sources = []
        for i, body in enumerate(clues + noise):
            c = f._candidate(kind=fixture.MemoryKind.EXPERIENCE, content={"summary": body},
                             sensitivity=(fixture.SensitivityLevel.RESTRICTED if restricted and i == 0
                                          else fixture.SensitivityLevel.STANDARD))
            f._activate(c, command_id=f"partial-lexical-{i}")
            self.sources.append(c.source_id)
        f.projection_service.rebuild(context=f.context)
        projection = f.store.search_projection_repository.rebuild(context=f.context).projection
        self.noise = [d for d in projection.documents if "记录气温" in d.search_text]
        self.assertEqual(len(self.noise), 18 if full_window else 10)
        if full_window:
            semantic = [d for d in projection.documents if "茶杯" in d.search_text or "门票" in d.search_text]
            self.assertEqual(len(semantic), 2)
            self.noise = semantic + self.noise

    def select(self, n):
        f = self.f
        repo = fixture._HybridRepository(tuple(
            fixture.OwnerTruthHybridSearchCandidate(
                memory_version_id=d.memory_version_id, content_hash=d.content_hash,
                lexical_rank=None, vector_rank=i, rrf_score=1 / (60 + i))
            for i, d in enumerate(self.noise[:n], 1)
        ))
        f.store.hybrid_repository = repo
        result = self.service.build(context=f.context, payload={
            "intent": "echo_chat", "query": self.query, "selectionMode": "deterministicTextFallback"
        })
        self.assertEqual(repo.request_count, 1)
        selected = result['selectedContext']
        self.assertEqual([item['rank']['position'] for item in selected], list(range(1, 9)))
        self.assertEqual(len({item['memoryVersionId'] for item in selected}), 8)
        self.assertFalse({x['memoryVersionId'] for x in selected} &
                         {x['memoryVersionId'] for x in result['filteredContext']})
        return [item['citation']['sourceId'] for item in selected]

    def test_repeated_topic_does_not_hide_another_requested_detail(self):
        self._repeated_topic(restricted=False)

    def test_additional_detail_cannot_promote_a_restricted_source(self):
        self._repeated_topic(restricted=True)

    def _repeated_topic(self, *, restricted):
        f = self.f
        self.query = "那台做奖品的照相机原来是谁的？"
        target = "舅舅拿来了旧照相机作为奖品。"
        noise = [f"第{i}天我使用那台旧照相机拍照，照相机有点重。" for i in range(10)]
        owners = []
        for i, body in enumerate([target, *noise, "第一次得奖时，奖品是铅笔。"]):
            candidate = f._candidate(
                kind=fixture.MemoryKind.EXPERIENCE, content={"summary": body},
                sensitivity=(fixture.SensitivityLevel.RESTRICTED if restricted and not i
                             else fixture.SensitivityLevel.STANDARD),
            )
            f._activate(candidate, command_id=f"same-topic-{i}")
            owners.append(candidate.source_id)
        f.projection_service.rebuild(context=f.context)
        projection = f.store.search_projection_repository.rebuild(context=f.context).projection
        self.noise = [d for d in projection.documents if "拍照" in d.search_text]
        self.assertEqual(len(self.noise), 10)
        for count in (0, 5, 10):
            with self.subTest(count=count):
                selected = self.select(count)
                self.assertNotIn(owners[-1], selected)
                if restricted:
                    self.assertNotIn(owners[0], selected)
                else:
                    self.assertIn(owners[0], selected)

    def test_only_redundant_final_windows_can_give_up_the_last_slot(self):
        from app.domain.owner_truth.search_documents import (
            build_owner_truth_memory_search_query_plan, search_owner_truth_documents,
        )
        from app.services.owner_truth_memory_search_read import answer_hit_window

        f = self.f
        facts = ["那台照相机留在家里。", "家里的照相机是旧物。", "照相机被当作奖品。", "那台照相机留在学校。"]
        for i, body in enumerate(facts):
            candidate = f._candidate(kind=fixture.MemoryKind.EXPERIENCE, content={"summary": body})
            f._activate(candidate, command_id=f"window-{i}")
        f.projection_service.rebuild(context=f.context)
        projection = f.store.search_projection_repository.rebuild(context=f.context).projection
        query = "那台照相机是怎么变成奖品的？"
        plan = build_owner_truth_memory_search_query_plan(projection=projection, query=query, limit=20)
        hits = search_owner_truth_documents(projection=projection, query_plan=plan)
        ordered = [next(h for h in hits if text in h.document.search_text) for text in facts]
        for ranked in [ordered[:3], [ordered[0], ordered[3], ordered[2]]]:
            with self.subTest(second=ranked[1].document.search_text):
                self.assertEqual(answer_hit_window(ranked, plan.normalized_query, limit=2), ranked[:2])

    def test_same_question_survives_vector_backfill_without_another_lookup(self):
        self.prepare()
        for n in (0, 4, 8, 10):
            with self.subTest(vectors=n):
                self.assertTrue(set(self.sources[:2]).issubset(self.select(n)))

    def test_protect_both_facts_at_the_twenty_candidate_cut_too(self):
        self.prepare(full_window=True)
        selected = self.select(20)
        self.assertTrue(set(self.sources[:2]).issubset(selected))
        search = OwnerTruthMemorySearchReadService(self.f.store, hybrid_ranker=self.ranker)
        hits = search.read(context=self.f.context, query=self.query, limit=20).hits
        self.assertEqual(len(hits), 20)
        self.assertEqual(sum("礼堂" in h.document.search_text for h in hits), 1)

    def test_restricted_fact_never_promoted(self):
        self.prepare(restricted=True)
        selected = self.select(10)
        self.assertNotIn(self.sources[0], selected)
        self.assertIn(self.sources[1], selected)

    def test_weak_repeated_words_do_not_displace_semantic_hits(self):
        self.prepare(weak=True)
        selected = self.select(10)
        self.assertTrue(set(selected).isdisjoint(self.sources[:2]))

    def test_search_page_and_head_of_fused_ranking_unchanged(self):
        self.prepare()
        selected = self.select(10)
        search = OwnerTruthMemorySearchReadService(self.f.store, hybrid_ranker=self.ranker)
        hits = search.read(context=self.f.context, query=self.query, limit=20).hits
        self.assertTrue(all("记录气温" in hit.document.search_text for hit in hits[:8]))
        self.assertEqual(len(hits), 12)
        top = {x.document.memory_version_id for x in hits[:6]}
        result = self.service.build(context=self.f.context, payload={
            "query": self.query, "selectionMode": "deterministicTextFallback"
        })
        self.assertEqual([x['citation']['sourceId'] for x in result['selectedContext']], selected)
        self.assertEqual({x['memoryVersionId'] for x in result['selectedContext'][:6]}, top)

    def test_partial_transcription_multiple_distinct_phrases_survive(self):
        self.query = "礼堂开穆的横幅谁写的？门旁的风铃还在吗？"
        self.prepare()
        self.assertTrue(set(self.sources[:2]).issubset(self.select(10)))

    def test_changed_query_is_a_fresh_selection(self):
        self.prepare()
        self.select(10)
        self.query = "只看山顶那天的气温记录"
        selected = self.select(10)
        self.assertTrue(set(selected).isdisjoint(self.sources[:2]))


class PartialVectorAnswerRouteTests(unittest.TestCase):
    def test_repeated_question_keeps_both_facts_in_actual_generation_context(self):
        from unittest.mock import patch
        from tests import test_owner_truth_context_authority_api as api

        f = api.OwnerTruthContextAuthorityAPITests()
        f.setUp()
        self.addCleanup(f.tearDown)
        owner, headers = f._login("13800139891")
        f._enable_authenticated_owner_v4(owner)
        store = api.main_module.store
        context = api.OwnerTruthCommandContext(
            vault_id=owner, owner_subject_id=owner, actor_subject_id=owner,
        )
        factory = fixture.OwnerTruthContextShadowTests()
        factory.owner_id = factory.vault_id = owner
        facts = ("礼堂开幕那天，横幅上的字是邻居写的。", "礼堂开幕那天，门旁的风铃留在原处。")
        noise = tuple(f"那天在第{i}号站记录气温。" for i in range(10))
        hashes = set()
        for text in facts + noise:
            candidate = factory._candidate(kind=api.MemoryKind.EXPERIENCE, content={"summary": text})
            api.OwnerTruthSourceCommandService(store).create_text_source(
                context=context,
                command=api.CreateTextSourceCommand(
                    command_id=f"partial-source-{candidate.source_id}",
                    source_id=candidate.source_id,
                    expected_version=0,
                    text=text,
                    metadata={"origin": "test"},
                ),
            )
            store.owner_truth_candidate_review_repository().seed(candidate)
            api.OwnerTruthCandidateReviewService(store).decide_and_activate(
                context=context,
                command=api.OwnerTruthCandidateReviewCommand(
                    command_id=f"accept-{candidate.candidate_id}",
                    candidate_id=candidate.candidate_id,
                    expected_candidate_version=1,
                    action=api.CandidateReviewAction.ACCEPT,
                    corrected_value=None,
                    corrected_value_schema_version=api.OWNER_TRUTH_SCHEMA_VERSION,
                    reason_code="ownerReviewed",
                ),
            )
            if text in facts:
                hashes.add(candidate.content_hash)
        api.OwnerTruthMemoryProjectionService(store).rebuild(context=context)
        projection = store.owner_truth_memory_search_document_projection_repository().rebuild(
            context=context
        ).projection
        others = [d for d in projection.documents if "记录气温" in d.search_text]
        self.assertEqual(len(others), 10)
        payload = f._payload(owner)
        payload["query"] = PartialVectorContextTests.query
        for count in (4, 8, 10):
            repo = fixture._HybridRepository(tuple(
                fixture.OwnerTruthHybridSearchCandidate(
                    memory_version_id=d.memory_version_id, content_hash=d.content_hash,
                    lexical_rank=None, vector_rank=i, rrf_score=1 / (60 + i),
                ) for i, d in enumerate(others[:count], 1)
            ))
            with (
                self.subTest(count=count),
                patch.object(store, "owner_truth_memory_search_hybrid_repository",
                             return_value=repo, create=True),
                patch.object(api.main_module, "_owner_truth_memory_search_hybrid_ranker",
                             return_value=fixture.OwnerTruthMemorySearchHybridRanker(
                                 fixture._HybridProvider())),
                patch.object(api.main_module.DeepSeekEchoAnswerProxy, "request_answer",
                             return_value="".join(facts)) as provider,
            ):
                response = api.client.post("/echo/answers", headers=headers, json=payload)
                self.assertEqual(response.status_code, 200, response.text)
                provider.assert_called_once()
                self.assertEqual(repo.request_count, 1)
                for text in facts:
                    self.assertIn(text, provider.call_args.kwargs["generation_context"])
                answer = response.json()["answer"]
                self.assertEqual(answer["memoryGrounding"]["selectedCount"], 8)
                self.assertEqual(answer["memoryGrounding"]["adoptedCount"], 2)
                self.assertEqual(len(answer["citations"]), 2)
                self.assertEqual(hashes, {item["contentHash"] for item in answer["citations"]})
                provider.return_value = "测试回执。"
                unrelated = api.client.post("/echo/answers", headers=headers, json=payload).json()["answer"]
                self.assertEqual(unrelated["memoryGrounding"]["selectedCount"], 8)
                self.assertEqual(unrelated["citations"], [])


class AnswerEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.f = fixture.OwnerTruthContextShadowTests()
        self.f.setUp()

    def index(self, items, restricted=()):
        f = self.f
        self.ids = []
        for i, body in enumerate(items):
            candidate = f._candidate(
                kind=fixture.MemoryKind.EXPERIENCE, content={"summary": body},
                sensitivity=(fixture.SensitivityLevel.RESTRICTED if i in restricted
                             else fixture.SensitivityLevel.STANDARD),
            )
            f._activate(candidate, command_id=f"attention-{i}")
            self.ids.append(candidate.source_id)
        f.projection_service.rebuild(context=f.context)
        self.docs = f.store.search_projection_repository.rebuild(context=f.context).projection.documents

    def selected(self, query, n):
        f = self.f
        noise = [d for d in self.docs if "散步" in d.search_text]
        self.assertGreaterEqual(len(noise), n)
        repo = fixture._HybridRepository(tuple(
            fixture.OwnerTruthHybridSearchCandidate(
                memory_version_id=d.memory_version_id, content_hash=d.content_hash,
                lexical_rank=None, vector_rank=i, rrf_score=1/(60+i))
            for i, d in enumerate(noise[:n], 1)
        ))
        f.store.hybrid_repository = repo
        service = fixture.OwnerTruthContextShadowBuildService(
            f.store, enabled=True, hybrid_ranker=fixture.OwnerTruthMemorySearchHybridRanker(
                fixture._HybridProvider())
        )
        result = service.build(context=f.context, payload={
            "intent": "echo_chat", "query": query, "selectionMode": "deterministicTextFallback"
        })
        selected = result["selectedContext"]
        self.assertEqual(len({item["memoryVersionId"] for item in selected}), 8)
        self.assertEqual(repo.request_count, 1)
        return [self.ids.index(item["citation"]["sourceId"]) for item in selected]

    topic = "我小时候弄丢的相册，最后是从哪儿找出来的？"
    story = "那本相册原来落在抽屉里。"
    distractions = [f"第{i}天散步，小时候找出来的玩具留给妹妹。" for i in range(23)]

    def test_unique_explicit_topic_survives_both_cuts_without_changing_public_search(self):
        self.index([self.story, *self.distractions])
        public = OwnerTruthMemorySearchReadService(self.f.store).read(
            context=self.f.context, query=self.topic, limit=20)
        self.assertFalse(any("抽屉" in h.document.search_text for h in public.hits))
        for n in (0, 9, 20):
            with self.subTest(n=n):
                self.assertEqual(self.selected(self.topic, n)[0], 0)

    def test_restricted_and_ambiguous_topics_have_no_unique_promotion(self):
        self.index([self.story, "相册也在旧书摊出现过。", "相册根本没有丢。", *self.distractions],
                   restricted=(0,))
        for n in (0, 20):
            self.assertTrue(set(self.selected(self.topic, n)).isdisjoint({0, 1, 2}))

    def test_only_restricted_topic_cannot_reappear(self):
        self.index([self.story, *self.distractions], restricted=(0,))
        self.assertNotIn(0, self.selected(self.topic, 20))

    question = "我的第一本画册寄给了谁？她后来做什么工作？"
    anchor = "我的第一本画册寄给了帮我拾风筝的那位同学。"
    other = "后来我认出跑去帮我拾风筝的同学叫方宁，成了医生。"
    noise = [f"第{i}天散步，她后来到了公园。" for i in range(10)]

    def test_unique_shared_episode_in_compound_question(self):
        self.index([self.anchor, self.other, *self.noise])
        for n in (0, 10):
            with self.subTest(n=n):
                self.assertEqual(self.selected(self.question, n)[:2], [0, 1])

    def test_overlap_alone_does_not_promote_or_join_distinct_stories(self):
        self.index([self.anchor, "后来帮我拾风筝的是陌生人。", *self.noise])
        self.assertNotIn(1, self.selected(self.question, 10))

    def test_two_possible_people_do_not_break_a_tie_by_rank(self):
        self.index([self.anchor, self.other, "后来帮我拾风筝的另一个同学叫方圆。", *self.noise])
        self.assertTrue(set(self.selected(self.question, 10)).isdisjoint({1, 2}))

    def test_linked_restricted_story_stays_out(self):
        self.index([self.anchor, self.other, *self.noise], restricted=(1,))
        self.assertNotIn(1, self.selected(self.question, 10))

    def test_no_linked_person_preference_without_followup(self):
        self.index([self.anchor, self.other, *self.noise])
        self.assertNotIn(1, self.selected("我的第一本画册后来寄给了谁？", 10))

    def test_partial_answer_instruction_only_applies_to_formal_personal_memory(self):
        from app.core.config import Settings
        from app.services.deepseek import DeepSeekEchoAnswerProxy

        proxy = DeepSeekEchoAnswerProxy(Settings())
        for scope, required, text, expected in (
            ("personal", True, "[confirmed-memory:a|experience]\n资料", True),
            ("personal", True, "[confirmed-memory-group:b|experience]\n资料", True),
            ("family", True, "[confirmed-memory:a|experience]\n资料", False),
            ("personal", False, "[confirmed-memory:a|experience]\n资料", False),
            ("personal", True, "", False),
        ):
            request = proxy.build_request(query=self.question, generation_context=text,
                                          persona_scope=scope, requires_authorized_memory=required)
            system = request["json"]["messages"][0]["content"]
            self.assertEqual("逐项核对所问事实" in system, expected)
            if expected:
                self.assertIn("只有全部所问均无法确认", system)
                self.assertIn("猜测", system)
                self.assertIn("不可仅凭相似", system)

    def test_distinct_vector_and_lexical_lists_do_not_displace_linked_evidence(self):
        distractions = [f"第{i}天她后来到了公园。" for i in range(10)]
        vectors = [f"湖边散步第{i}天。" for i in range(20)]
        self.index([self.anchor, self.other, *distractions, *vectors])
        self.assertEqual(self.selected(self.question, 20)[:2], [0, 1])

    def test_repeated_lexical_hits_with_vector_only_neighbors(self):
        distractions = [f"第{i}天那台旧照相机放在桌上，照相机很沉。" for i in range(9)]
        vectors = [f"湖边散步第{i}天。" for i in range(20)]
        self.index(["母亲带来旧照相机作为奖品。", *distractions, *vectors])
        selected = self.selected("那台做奖品的照相机原来是谁的？", 20)
        self.assertIn(0, selected)
        self.assertEqual(sum(i >= 10 for i in selected), 4)

    def test_optional_formal_context_does_not_deny_the_users_question(self):
        from app.core.config import Settings
        from app.services.deepseek import DeepSeekEchoAnswerProxy

        for enabled in (False, True):
            for query, use in [(self.question, True), ("今天我去看画展了。", False)]:
                proxy = DeepSeekEchoAnswerProxy(Settings(owner_truth_memory_dialogue_enabled=enabled))
                req = proxy.build_request(query=query, generation_context="[confirmed-memory:a|experience]\n资料",
                                          persona_scope="personal", requires_authorized_memory=False)
                rule = req["json"]["messages"][0]["content"]
                self.assertIn("不得输出<MEMORY_GAP>", rule)
                if use:
                    self.assertNotIn("不是在检索用户本人", rule)
                    self.assertIn("只在问题明确涉及本人", rule)
                    self.assertIn("不因同名", rule)
                else:
                    self.assertNotIn("只在问题明确涉及本人", rule)
