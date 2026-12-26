"""The transport contract and deterministic application of relation decisions."""
import json
import unittest
from uuid import uuid4

import httpx

from app.async_effects.owner_truth_candidate_extraction_worker import (
    ModelAssistedOwnerTruthLiveConversationExtractor as Extractor,
)
from app.core.config import Settings
from app.services.deepseek import DeepSeekLiveMemoryOrganizationProxy as Proxy, PreparedLiveModelRequest
from app.services.owner_truth_live_memory_contract_errors import LiveMemoryContractFailure
from tests import test_owner_truth_live_long_memory_pipeline as pipeline


class CrossBatchRelations(unittest.TestCase):
    def setUp(self):
        self.settings = Settings(
            deepseek_api_key="synthetic",
            deepseek_base_url="https://controlled.invalid/chat/completions",
            owner_truth_live_memory_organization_enabled=True,
            owner_truth_live_long_memory_pipeline_enabled=True,
        )
        self.texts = ["我偏爱练小提琴。", "补充：我一般在清晨练小提琴。", "更正：练琴时间改为晚上。"]

    def extract(self, texts, replies, *, provider=None):
        prompts = []
        turns = [dict(index=i, text=t, role="user", captureMode="live")
                 for i, t in enumerate(texts, 1)]

        def respond(request):
            body = json.loads(request.content)
            prompts.append(body["messages"][1]["content"])
            return httpx.Response(200, json={"choices": [{
                "finish_reason": "stop",
                "message": {"content": json.dumps(replies[len(prompts) - 1], ensure_ascii=False)},
            }]})

        provider = provider or pipeline._CappedLegacyProvider()
        worker = Extractor(
            settings=self.settings, organizer=provider, support_reviewer=provider,
            relation_reviewer=Proxy(self.settings, transport=httpx.MockTransport(respond)),
        )
        intent, source = pipeline.OwnerTruthLiveLongMemoryPipelineRedTests._input(
            source_id=str(uuid4()), turns=turns,
        )
        result = worker.extract(intent=intent, source=source)
        self.assertEqual(len(prompts), len(replies))
        return [p.content["claim"] for p in result.proposals], prompts

    def test_single_fact_then_time_detail_then_partial_change(self):
        replies = [
            {"decisions": [dict(existingIndex=0, relation="supplement",
                                resolvedMemory=pipeline._typed_memory(text, indices))]}
            for text, indices in [
                ("我偏爱练小提琴，一般在清晨练。", [1, 2]),
                ("我偏爱练小提琴，一般在晚上练。", [1, 2, 3]),
            ]
        ]
        claims, prompts = self.extract(self.texts, replies)
        self.assertEqual(claims, ["我偏爱练小提琴，一般在晚上练。"])
        for text in self.texts:
            self.assertIn(text, prompts[-1])
        self.assertIn("同一具体活动", prompts[0])
        self.assertIn("只改时间", prompts[-1])
        self.assertIn("旧时间", prompts[-1])

    def test_page_with_independent_subjects_needs_no_forced_match(self):
        texts = ["我偏爱骑车。", "我的兴趣是版画。"] + [
            f"第{i}个独立项目的编号是虹桥{i}号。" for i in range(7)
        ]
        replies = [
            {"results": [dict(incomingIndex=0, scannedExistingCount=n, decisions=[])]}
            for n in range(1, 9)
        ]
        claims, prompts = self.extract(texts, replies)
        self.assertCountEqual(claims, texts)
        for prompt in prompts:
            self.assertIn("本页无匹配", prompt)
            self.assertIn("独立事实", prompt)
            self.assertIn("decisions=[]", prompt)
            self.assertIn("歧义", prompt)

    def test_unresolved_still_blocks_on_both_paths(self):
        decision = dict(existingIndex=0, relation="unresolved")
        with self.assertRaisesRegex(LiveMemoryContractFailure, "unresolved"):
            self.extract(["我晚上随团排练。", "改一下刚才那个安排。"],
                         [{"decisions": [decision]}])
        with self.assertRaisesRegex(LiveMemoryContractFailure, "unresolved"):
            Extractor._validate_relation_batch_results(
                [dict(incomingIndex=0, scannedExistingCount=1, decisions=[decision])],
                incoming_count=1, existing_count=1,
            )

    def test_neither_missing_evidence_nor_cross_field_replacement_is_accepted(self):
        turns = [dict(index=1, role="user", text=self.texts[0], captureMode="live")]
        for relation in ("supplement", "correction"):
            with self.subTest(relation=relation), self.assertRaises(ValueError):
                Proxy.parse_relation_review(
                    json.dumps({"decisions": [
                        dict(existingIndex=0, relation=relation,
                             resolvedMemory=pipeline._typed_memory("我晚上练琴。", [2 if relation == "supplement" else 1]))
                    ]}), turns=turns, existing_count=1,
                )

    def test_ordinal_map_survives_sparse_indices_and_no_default_distinct(self):
        turns = [dict(index=i, role="user", text=t, captureMode="live")
                 for i, t in zip([2, 9, 48], self.texts)]
        proxy = Proxy(self.settings)
        payload = proxy.build_relation_request(
            turns=turns, incoming=pipeline._typed_memory(self.texts[2], [48]),
            existing=[pipeline._typed_memory(self.texts[0], [2, 9])],
        )["json"]
        prompt = payload["messages"][1]["content"]
        self.assertIn('{"existingIndex":0,"sourceTurnIndices":[2,9]}', prompt)
        self.assertNotIn('"existingIndex":0,"relation":"distinct"', prompt)
        self.assertIn("habits", prompt)
        self.assertEqual(payload["max_tokens"], 2048)

    def test_time_replacement_cannot_carry_stale_habit_into_support(self):
        turns = [dict(index=i, role="user", text=t, captureMode="live")
                 for i, t in enumerate(self.texts, 1)]
        prior = pipeline._typed_memory("我偏爱练小提琴，一般在清晨练。", [1, 2])
        prior["qualifiers"]["validTime"]["expression"] = "清晨"
        change = pipeline._typed_memory(self.texts[2], [3])
        change["qualifiers"]["validTime"]["expression"] = "晚上"
        merged = pipeline._typed_memory("我偏爱练小提琴，一般在晚上练。", [1, 2, 3])
        merged["qualifiers"]["validTime"]["expression"] = "晚上"

        def respond(request):
            return httpx.Response(200, json={"choices": [{
                "finish_reason": "stop",
                "message": {"content": json.dumps({"decisions": [
                    dict(existingIndex=0, relation="supplement", resolvedMemory=merged)
                ]}, ensure_ascii=False)},
            }]})

        p = Proxy(self.settings, transport=httpx.MockTransport(respond))
        merged["facets"]["habits"] = [dict(
            value="清晨练小提琴", evidenceMode="ownerStated", confidence=0.9, sourceTurnIndices=[2]
        )]
        with self.assertRaisesRegex(LiveMemoryContractFailure, "schemaInvalid"):
            p.request_relation_review(turns=turns, incoming=change, existing=[prior])
        merged["facets"]["habits"] = []
        response = p.request_relation_review(turns=turns, incoming=change, existing=[prior])
        self.assertEqual(response["decisions"][0]["resolvedMemory"]["claim"], merged["claim"])
        self.assertEqual(prior["qualifiers"]["validTime"]["expression"], "清晨")

    def test_visit_alone_cannot_date_an_activity_in_either_prompt(self):
        turns = [dict(index=1, role="user", text="我爱在河边写生。", captureMode="live"),
                 dict(index=2, role="user", text="补充：我每天傍晚去河边。", captureMode="live")]
        proxy = Proxy(self.settings)
        old, new = [pipeline._typed_memory(t["text"], [t["index"]]) for t in turns]
        for request in (
            proxy.build_relation_request(turns=turns, incoming=new, existing=[old]),
            proxy.build_relation_batch_request(turns=turns, incoming=[new], existing=[old]),
        ):
            prompt = request["json"]["messages"][1]["content"]
            self.assertIn("到访时间不是", prompt)
            self.assertIn("必须 distinct", prompt)

    def test_both_prompts_require_empty_facet_arrays_but_parser_rejects_their_absence(self):
        turns = [dict(index=i, role="user", text=t, captureMode="live")
                 for i, t in enumerate(self.texts[:2], 1)]
        proxy = Proxy(self.settings)
        old, new = [pipeline._typed_memory(t["text"], [t["index"]]) for t in turns]
        for request in (
            proxy.build_relation_request(turns=turns, incoming=new, existing=[old]),
            proxy.build_relation_batch_request(turns=turns, incoming=[new], existing=[old]),
        ):
            prompt = request["json"]["messages"][1]["content"]
            self.assertIn("空数组模板：", prompt)
            skeleton = json.loads(prompt.split("空数组模板：", 1)[1].splitlines()[0])
            self.assertEqual(set(skeleton), set(old["facets"]) - {"confidence"})
            self.assertTrue(all(v == [] for v in skeleton.values()))
        stale = pipeline._typed_memory(self.texts[0], [1, 2])
        del stale["facets"]["personality"]
        with self.assertRaisesRegex(ValueError, "invalidFacetList"):
            Proxy.parse_relation_review(
                json.dumps({"decisions": [
                    dict(existingIndex=0, relation="supplement", resolvedMemory=stale)
                ]}), turns=turns, existing_count=1,
            )

    def test_experience_with_a_detail_requires_every_facet_including_empty_columns(self):
        turns = [dict(index=i, role="user", text=text, captureMode="live")
                 for i, text in enumerate(["小学时参加过文艺汇演。", "那次汇演在礼堂。"], 1)]
        old = pipeline._typed_memory(turns[0]["text"], [1])
        old["summary"] = old.pop("claim")
        old["memoryKind"] = "experience"
        new = pipeline._typed_memory(turns[1]["text"], [2])
        merged = dict(old, summary="小学时在礼堂参加过文艺汇演。", sourceTurnIndices=[1, 2])
        merged["facets"] = dict(old["facets"], time=[dict(
            value="小学", evidenceMode="ownerStated", confidence=1.0, sourceTurnIndices=[1]
        )])

        def parse():
            return Proxy.parse_relation_review(
                json.dumps({"decisions": [dict(
                    existingIndex=0, relation="supplement", resolvedMemory=merged,
                )]}), turns=turns, existing_count=1,
            )["decisions"][0]["resolvedMemory"]

        self.assertEqual(parse()["facets"]["time"][0]["value"], "小学")
        del merged["facets"]["personality"]
        with self.assertRaisesRegex(ValueError, "invalidFacetList"):
            parse()
        proxy = Proxy(self.settings)
        for request in (
            proxy.build_relation_request(turns=turns, incoming=new, existing=[old]),
            proxy.build_relation_batch_request(turns=turns, incoming=[new], existing=[old]),
        ):
            prompt = request["json"]["messages"][1]["content"]
            keys = json.loads(prompt.split("输出前核对 facets 键集合：", 1)[1].splitlines()[0])
            self.assertCountEqual(keys, old["facets"].keys())
            self.assertIn(f"共 {len(keys)} 个键", prompt)

    @staticmethod
    def relation_pages(body):
        prompt = body["messages"][1]["content"]
        return [json.JSONDecoder().raw_decode(prompt.split(marker, 1)[1])[0]
                for marker in ("新事实页：", "既有事实页：")]

    def page_case(self):
        turns = [dict(index=i, role="user", captureMode="live", text=text) for i, text in (
            (3, "我的兴趣是陶艺。"), (11, "我常去海边。"),
            (61, "项目代号是雨泉。"), (97, "我仍然喜欢陶艺。"),
        )]
        old, other, unrelated, repeat = [pipeline._typed_memory(t["text"], [t["index"]]) for t in turns]
        for m in (old, repeat):
            m.update(factType="preference", dimensions=["preferences"])
        unrelated.update(factType="knowledge", dimensions=["knowledgeSkills"])
        return turns, [unrelated, repeat], [other, old]

    def page_reply(self, change=None):
        turns, new, old = self.page_case()

        def respond(request):
            left, right = self.relation_pages(json.loads(request.content))
            decision = dict(relation="duplicate", existingIndex=1,
                            incomingRef=left[1].get("_ref"), existingRef=right[1].get("_ref"))
            rows = [dict(incomingIndex=1, scannedExistingCount=2, decisions=[decision]),
                    dict(incomingIndex=0, scannedExistingCount=2, decisions=[])]
            if change:
                change(rows, decision, left, right)
            return httpx.Response(200, json={"choices": [dict(
                finish_reason="stop", message=dict(content=json.dumps({"results": rows})),
            )]})

        p = Proxy(self.settings, transport=httpx.MockTransport(respond))
        return p.request_relation_batch_review(turns=turns, incoming=new, existing=old)["results"]

    def test_page_anchors_include_side_order_and_frozen_evidence_not_just_turn_numbers(self):
        turns, new, old = self.page_case()
        new[0] = dict(new[1], _atomIds=["other"])
        new[1]["_atomIds"] = ["same-turn"]
        proxy = Proxy(self.settings)

        def pages():
            body = proxy.build_relation_batch_request(turns=turns, incoming=new, existing=old)
            return self.relation_pages(body["json"])

        left, right = pages()
        self.assertEqual([r["_incomingIndex"] for r in left], [0, 1])
        self.assertEqual([r["_existingIndex"] for r in right], [0, 1])
        self.assertEqual(len({r["_ref"] for r in left + right}), 4)
        self.assertEqual(pages(), [left, right])
        self.assertFalse(any("_ref" in r for r in new + old))
        turns[-1]["text"] += "也喜欢手工。"
        self.assertNotEqual(left[1]["_ref"], pages()[0][1]["_ref"])
        turns[-1]["text"] = "我仍然喜欢陶艺。"
        old.reverse()
        self.assertNotEqual(left[1]["_ref"], pages()[0][1]["_ref"])

    def test_wrong_or_missing_refs_reject_whole_page_for_every_action(self):
        for action in ("duplicate", "correction", "retraction", "supplement"):
            for field in ("incomingRef", "existingRef"):
                for bad in ("missing", "otherRow", "otherSide", "type"):
                    def change(rows, item, left, right):
                        item.update(relation=action)
                        if action == "supplement":
                            item["mergedText"] = "我喜欢陶艺。"
                        choices = left if field == "incomingRef" else right
                        if bad == "missing":
                            item.pop(field)
                        elif bad == "otherRow":
                            item[field] = choices[0].get("_ref")
                        elif bad == "otherSide":
                            item[field] = (right if choices is left else left)[1].get("_ref")
                        else:
                            item[field] = True
                    with self.subTest(action=action, field=field, bad=bad):
                        with self.assertRaises(LiveMemoryContractFailure) as fault:
                            self.page_reply(change)
                        self.assertEqual(fault.exception.reason, "batchEvidenceMismatch")
                        self.assertNotIn("陶艺", str(fault.exception.provider_observation))

    def test_matching_refs_cannot_justify_disjoint_duplicate_but_valid_pair_is_preserved(self):
        def shift(rows, item, left, right):
            rows[0]["incomingIndex"], rows[1]["incomingIndex"] = 0, 1
            item.update(incomingRef=left[0].get("_ref"))

        with self.assertRaisesRegex(LiveMemoryContractFailure, "batchDuplicateMismatch"):
            self.page_reply(shift)
        result = self.page_reply()
        self.assertEqual(result[0]["decisions"], [])
        self.assertEqual(result[1]["decisions"], [dict(existingIndex=1, relation="duplicate")])

    def test_assistant_or_crossed_turn_mapping_is_never_a_batch_anchor(self):
        for mode in ("assistant", "moved", "bool", "atomCollision"):
            turns, new, old = self.page_case()
            if mode == "assistant":
                turns[-1].update(role="assistant")
            elif mode == "moved":
                new[1]["_sourceEvidenceRanges"] = [dict(turnIndex=61)]
            elif mode == "bool":
                new[1]["sourceTurnIndices"] = [True]
            else:
                new[1]["_atomIds"] = old[1]["_atomIds"] = ["collision"]
            with self.subTest(mode=mode), self.assertRaisesRegex(LiveMemoryContractFailure, "batchEvidenceInvalid"):
                Proxy(self.settings).build_relation_batch_request(turns=turns, incoming=new, existing=old)

    def compact(self, old, new, turns, item, *, batch=False, extra=None, mutate=None):
        records = [old] if extra is None else [extra, old]
        decisions = ([dict(existingIndex=0, relation="distinct")] if extra and not batch else []) + [item]
        reply = {"decisions": decisions}
        if batch:
            reply = {"results": [dict(incomingIndex=0, scannedExistingCount=len(records), **reply)]}

        def respond(request):
            if batch and extra:
                left, right = self.relation_pages(json.loads(request.content))
                item.update(incomingRef=left[0]["_ref"], existingRef=right[item["existingIndex"]]["_ref"])
            if mutate:
                mutate()
            return httpx.Response(200, json={"choices": [{
                "finish_reason": "stop", "message": {"content": json.dumps(reply, ensure_ascii=False)},
            }]})

        p = Proxy(self.settings, transport=httpx.MockTransport(respond))
        if batch:
            result = p.request_relation_batch_review(turns=turns, incoming=[new], existing=records)
            return result["results"][0]["decisions"][-1]
        return p.request_relation_review(turns=turns, incoming=new, existing=records)["decisions"][-1]

    @staticmethod
    def concert():
        turns = [dict(index=i, role="user", text=text, captureMode="live") for i, text in (
            (1, "小学时参加过文艺汇演。"), (3, "那次汇演在礼堂。"), (7, "我的兴趣是手工。"),
        )]
        old = pipeline._typed_memory(turns[0]["text"], [1])
        old.update(memoryKind="experience", summary=old.pop("claim"), factType="event",
                   predicate="occurred", dimensions=["lifeEvents"])
        old["qualifiers"]["validTime"]["expression"] = "小学"
        old["facets"]["time"] = [dict(value="小学", evidenceMode="ownerStated",
                                      confidence=0.95, sourceTurnIndices=[1])]
        new = pipeline._typed_memory(turns[1]["text"], [3])
        new["facets"]["confidence"] = 0.81
        new["facets"]["places"] = [dict(value="礼堂", evidenceMode="ownerStated",
                                        confidence=0.92, sourceTurnIndices=[3])]
        return old, new, turns, dict(existingIndex=0, relation="supplement",
                                     mergedText="小学时在礼堂参加过文艺汇演。")

    def test_text_patch_preserves_target_kind_and_only_the_two_bound_atoms(self):
        for batch in (True, False):
            old, new, turns, item = self.concert()
            untouched = json.dumps([old, new])
            extra = pipeline._typed_memory(turns[-1]["text"], [7])
            decision = self.compact(old, new, turns, dict(item, existingIndex=1), batch=batch, extra=extra)
            self.assertEqual(set(decision), {"existingIndex", "relation", "resolvedMemory"})
            m = decision["resolvedMemory"]
            self.assertEqual((m["memoryKind"], m["summary"]), ("experience", item["mergedText"]))
            self.assertNotIn("claim", m)
            self.assertEqual(m["sourceTurnIndices"], [1, 3])
            self.assertEqual(m["facets"]["confidence"], 0.81)
            self.assertEqual(m["facets"]["personality"], [])
            self.assertEqual(m["facets"]["time"], old["facets"]["time"])
            self.assertEqual(m["facets"]["places"], new["facets"]["places"])
            self.assertEqual(json.dumps([old, new]), untouched)
            self.assertEqual(m["qualifiers"]["validTime"]["expression"], "小学")

    def test_merge_uses_frozen_context_during_response(self):
        old, new, turns, item = self.concert()
        def mutate():
            old["memoryKind"] = "knowledge"
            new["sourceTurnIndices"] = [7]
        m = self.compact(old, new, turns, item, mutate=mutate)["resolvedMemory"]
        self.assertEqual(m["memoryKind"], "experience")
        self.assertEqual(m["sourceTurnIndices"], [1, 3])

    def test_text_patch_never_repairs_a_damaged_full_reply_or_accepts_override(self):
        old, new, turns, item = self.concert()
        bad = dict(old)
        bad.pop("memoryKind")
        for batch in (True, False):
            for change in (dict(mergedText=" "), dict(mergedText=False), dict(mergedText="字"*1001),
                           dict(memoryKind="knowledge"), dict(existingIndex=False), dict(qualifiers={}),
                           dict(sourceTurnIndices=[7]), dict(facets=old["facets"]),
                           dict(resolvedMemory=bad), dict(relation="correction"),
                           dict(relation="distinct"), dict(relation="duplicate")):
                with self.subTest(batch=batch, keys=list(change)), self.assertRaises(LiveMemoryContractFailure):
                    self.compact(old, new, turns, {**item, **change}, batch=batch)
            for damaged in (bad, dict(old, facets={k:v for k,v in old["facets"].items() if k!="personality"})):
                with self.assertRaises(LiveMemoryContractFailure):
                    self.compact(old, new, turns, dict(existingIndex=0, relation="supplement",
                                                      resolvedMemory=damaged), batch=batch)

    def test_text_patch_rejects_unbound_or_malformed_inputs(self):
        for batch in (True, False):
            for field in ("facet", "source", "kind", "assistant", "array", "staleSource"):
                old, new, turns, item = self.concert()
                if field == "facet":
                    old["facets"]["time"][0]["sourceTurnIndices"] = [7]
                elif field == "source":
                    new["sourceTurnIndices"] = [True]
                elif field == "kind":
                    old.pop("memoryKind")
                elif field == "assistant":
                    turns[1]["role"] = "assistant"
                elif field == "array":
                    new["facets"].pop("habits")
                else:
                    old["sourceTurnIndices"] = [99]
                with self.subTest(field=field, batch=batch), self.assertRaises(LiveMemoryContractFailure):
                    self.compact(old, new, turns, item, batch=batch)

    def test_text_patch_time_and_activity_keep_distinct_evidence(self):
        turns = [dict(index=i, role="user", text=t, captureMode="live")
                 for i, t in enumerate(self.texts, 1)]
        base, detail, change = [pipeline._typed_memory(t["text"], [t["index"]]) for t in turns]
        base["qualifiers"]["scenario"] = "业余偏好"
        for data, value, i in ((detail, "清晨", 2), (change, "晚上", 3)):
            data["qualifiers"]["validTime"]["expression"] = value
            data["facets"]["time"] = [dict(value=value, evidenceMode="ownerStated",
                                         confidence=0.9, sourceTurnIndices=[i])]
        detail["facets"]["habits"] = [dict(value="一般在清晨练小提琴", evidenceMode="ownerStated",
                                        confidence=0.9, sourceTurnIndices=[2])]
        item = dict(existingIndex=0, relation="supplement", mergedText="我偏爱练小提琴，一般在清晨练。")
        for batch in (True, False):
            first = self.compact(base, detail, turns, item, batch=batch)["resolvedMemory"]
            with self.assertRaises(LiveMemoryContractFailure):
                self.compact(first, change, turns, item, batch=batch)
            updated = dict(item, mergedText="我偏爱练小提琴，一般在晚上练。")
            m = self.compact(first, change, turns, updated, batch=batch)["resolvedMemory"]
            self.assertEqual(m["sourceTurnIndices"], [1, 2, 3])
            self.assertEqual(m["qualifiers"]["validTime"]["expression"], "晚上")
            self.assertEqual(m["qualifiers"]["scenario"], "业余偏好")
            self.assertEqual(m["facets"]["time"][0]["sourceTurnIndices"], [3])
            self.assertEqual(m["facets"]["habits"][0]["sourceTurnIndices"], [2, 3])
            self.assertNotIn("清晨", json.dumps(m, ensure_ascii=False))
            self.assertEqual(first["qualifiers"]["validTime"]["expression"], "清晨")
            with self.assertRaises(LiveMemoryContractFailure):
                self.compact(first, change, turns[:2]+[dict(turns[2], text="另一个安排在晚上。")],
                             updated, batch=batch)

    def test_compact_supplement_reaches_real_worker_and_support(self):
        replies = [{"decisions": [dict(existingIndex=0, relation="supplement", mergedText=t)]}
                   for t in ("我偏爱练小提琴，一般在清晨练。", "我偏爱练小提琴，一般在晚上练。")]
        class TypedProvider(pipeline._CappedLegacyProvider):
            def request_organization(self, *, turns, **kw):
                return {"memories": [pipeline._typed_memory(t["text"], [t["index"]])
                                     for t in turns if t["role"] == "user"]}

        provider = TypedProvider()
        claims, prompts = self.extract(self.texts, replies, provider=provider)
        self.assertGreaterEqual(provider.support_requests, 2)
        self.assertEqual(claims, ["我偏爱练小提琴，一般在晚上练。"])
        self.assertTrue(all("mergedText" in p for p in prompts))

    def test_prepared_page_cannot_be_rebound_to_another_pair(self):
        old, new, turns, _ = self.concert()
        def refuse(request):
            self.fail("binding mismatch reached transport")

        p = Proxy(self.settings, transport=httpx.MockTransport(refuse))
        for build, send, incoming in (
            (p.build_relation_request, p.request_relation_review, new),
            (p.build_relation_batch_request, p.request_relation_batch_review, [new]),
        ):
            frozen = PreparedLiveModelRequest.freeze(build(turns=turns, incoming=incoming, existing=[old]))
            with self.assertRaisesRegex(LiveMemoryContractFailure, "bindingMismatch"):
                send(turns=turns, incoming=incoming, existing=[dict(old, summary="另一场。")],
                     prepared_request=frozen)

    def test_out_of_order_page_uses_incoming_index_not_response_position(self):
        old, new, turns, item = self.concert()
        peer = pipeline._typed_memory(turns[2]["text"], [7])
        rows = [dict(incomingIndex=1, scannedExistingCount=1, decisions=[item]),
                dict(incomingIndex=0, scannedExistingCount=1, decisions=[])]
        def respond(request):
            left, right = self.relation_pages(json.loads(request.content))
            item.update(incomingRef=left[1]["_ref"], existingRef=right[0]["_ref"])
            return httpx.Response(200, json={"choices": [dict(
                finish_reason="stop", message=dict(content=json.dumps({"results": rows})),
            )]})
        p = Proxy(self.settings, transport=httpx.MockTransport(respond))
        r = p.request_relation_batch_review(turns=turns, incoming=[peer, new], existing=[old])
        m = next(row for row in r["results"] if row["incomingIndex"] == 1)["decisions"][0]["resolvedMemory"]
        self.assertEqual(m["sourceTurnIndices"], [1, 3])
        self.assertNotIn("手工", json.dumps(m, ensure_ascii=False))

    def test_reserved_retry_preserves_bound_page_and_refuses_arbitrary_suffix(self):
        from tests.test_owner_truth_live_contract_recovery_repair import Relations

        fixture = Relations()
        fixture.setUp()
        observed = []
        valid = [dict(incomingIndex=i, scannedExistingCount=8, decisions=[]) for i in range(8)]

        def respond(request):
            observed.append(json.loads(request.content))
            rows = fixture.results if len(observed) == 1 else valid
            return httpx.Response(200, json={"choices": [dict(
                finish_reason="stop", message=dict(content=json.dumps({"results": rows})),
            )]})

        proxy = Proxy(self.settings, transport=httpx.MockTransport(respond))
        fixture.extractor._relation_reviewer = proxy
        with self.assertRaisesRegex(LiveMemoryContractFailure, "forwardBatchTarget"):
            fixture.execute()
        self.assertEqual(fixture.execute(), valid)
        self.assertEqual(fixture.execute(), valid)
        self.assertEqual(len(observed), 2)
        first, second = [p["messages"] for p in observed]
        self.assertEqual(first[1], second[1])
        self.assertIn("Previous response failed relation validation", second[0]["content"])
        self.assertEqual(fixture.repo.snapshot(fixture.identity.run_id)["providerRequestCount"], 2)

        old, new, turns, _ = self.concert()
        args = dict(turns=turns, incoming=[new], existing=[old])
        body = proxy.build_relation_batch_request(**args)
        body["json"]["messages"][0]["content"] += " Unauthorized suffix."
        with self.assertRaisesRegex(LiveMemoryContractFailure, "bindingMismatch"):
            proxy.request_relation_batch_review(**args, prepared_request=PreparedLiveModelRequest.freeze(body))
        self.assertEqual(len(observed), 2)
