from copy import deepcopy
from dataclasses import replace
import json
import unittest
from unittest.mock import patch

import httpx

from app.core.config import Settings
from app.domain.owner_truth.contracts import MemoryKind, SensitivityLevel
from app.domain.owner_truth.memory_projection import OwnerTruthMemoryProjectionAccessDenied
from app.domain.owner_truth.projection_rights import OwnerTruthProjectionRightsRevisionCommand, ProjectionRightsState
from app.services.deepseek import DeepSeekEchoAnswerProxy, InvalidFormalEchoAnswer
from app.services.owner_truth_context_authority import OwnerTruthContextAuthorityService
from app.services.owner_truth_context_materialization import OwnerTruthContextMaterializationService
from app.services.owner_truth_memory_projection import OwnerTruthMemoryProjectionService
from tests import test_owner_truth_context_shadow as fixtures


NOTICE = "（以上为 AI 根据已授权记忆生成的回答。）"


class EchoSpokenAnswerRegressionTests(unittest.TestCase):
    def answer(self, answer, *, scope="personal", formal=True, query="我在哪读书？"):
        content = json.dumps({"answer": answer}, ensure_ascii=False) if formal else answer
        response = httpx.Response(200, request=httpx.Request("POST", "https://provider.invalid"),
                                  json={"choices": [{"finish_reason": "stop", "message": {"content": content}}]})
        with patch("app.services.deepseek.httpx.Client") as client:
            client.return_value.__enter__.return_value.post.return_value = response
            result = DeepSeekEchoAnswerProxy(Settings(deepseek_api_key="synthetic-key")).request_answer(
                query=query, generation_context="[confirmed-memory:test|experience]\n在测试学校读书。",
                persona_scope=scope, requires_authorized_memory=formal,
            )
            submitted = client.return_value.__enter__.return_value.post.call_args.kwargs
            self.assertTrue(callable(submitted["extensions"]["trace"]))
            return result, submitted

    def test_personal_structured_and_plain_answers_remove_only_known_footer(self):
        for formal in (False, True):
            with self.subTest(formal=formal):
                answer, request = self.answer("你在测试学校读书。" + NOTICE, formal=formal)
                self.assertEqual(answer, "你在测试学校读书。")
                self.assertIn("被问及身份或信息依据时如实说明", request["json"]["messages"][0]["content"])
                self.assertEqual("response_format" in request["json"], formal)

    def test_family_answer_retains_disclosure(self):
        answer, request = self.answer("我在测试学校读书。" + NOTICE, scope="family", formal=False)
        self.assertTrue(answer.endswith(NOTICE))
        self.assertIn("让用户清楚这是 AI 生成的回答", request["json"]["messages"][0]["content"])

    def test_quoted_notice_identity_answer_and_unknown_footer_are_unchanged(self):
        cases = [
            ("这句话是什么意思：" + NOTICE, "解释" + NOTICE),
            ("原文写着“" + NOTICE + "”", "原文说了什么"),
            ("我是 AI 助手，并不是你的家人。", "你是谁"),
            ("你在测试学校读书。（另一种声明）", "我在哪读书"),
        ]
        for text, query in cases:
            with self.subTest(text=text):
                self.assertEqual(self.answer(text, query=query)[0], text)

    def test_notice_only_is_not_a_successful_answer(self):
        for formal in (False, True):
            with self.subTest(formal=formal), self.assertRaises(InvalidFormalEchoAnswer):
                self.answer(NOTICE, formal=formal)

    def test_explicit_memory_gap_is_preserved(self):
        self.assertEqual(self.answer(None)[0], DeepSeekEchoAnswerProxy.memory_gap_marker)

    def test_invalid_provider_contract_and_http_failure_remain_errors(self):
        with patch("app.services.deepseek.httpx.Client") as client:
            client.return_value.__enter__.return_value.post.return_value = httpx.Response(
                503, request=httpx.Request("POST", "https://provider.invalid"), json={"error": "synthetic"})
            with self.assertRaises(httpx.HTTPStatusError):
                DeepSeekEchoAnswerProxy(Settings(deepseek_api_key="synthetic-key")).request_answer(
                    query="你好", generation_context="", persona_scope="personal")
        with self.assertRaises(InvalidFormalEchoAnswer):
            self.answer(123)


class EchoContextIsolationRegressionTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.OwnerTruthContextShadowTests()
        self.fixture.setUp()
        self.store, self.context = self.fixture.store, self.fixture.context
        for command, kind, content, sensitivity in (
            ("bike", MemoryKind.EXPERIENCE, {"summary": "父亲修好自行车后带我去公园。"}, SensitivityLevel.STANDARD),
            ("sea", MemoryKind.KNOWLEDGE, {"claim": "夏天海边有温暖的风。"}, SensitivityLevel.STANDARD),
            ("private", MemoryKind.EMOTION, {"label": "自行车相关的敏感情绪"}, SensitivityLevel.RESTRICTED),
        ):
            self.fixture._activate(self.fixture._candidate(kind=kind, content=content, sensitivity=sensitivity), command_id=command)
        self.fixture.projection_service.rebuild(context=self.context)
        self.store.search_projection_repository.rebuild(context=self.context)
        self.service = OwnerTruthContextMaterializationService(self.store, enabled=True)

    def build(self, query="自行车"):
        return self.service.build(context=self.context, payload={"query": query, "selectionMode": "deterministicTextFallback"})

    def test_different_requests_and_mutated_outputs_do_not_change_stored_projection(self):
        before = self.fixture.projection_service.read(context=self.context)
        first = self.build()
        original = deepcopy(first)
        second = self.build("海边")
        self.assertEqual(first, original)
        self.assertNotIn("自行车", second["generationContext"]["text"])
        first["selectedContext"][0]["citation"]["sourceId"] = "tampered"
        first["filteredContext"][0]["reason"] = "tampered"
        first["authority"]["vaultId"] = "foreign"
        again = self.build()
        for key in ("selectedContext", "filteredContext", "generationContext", "typedCitations", "materializationHash"):
            self.assertEqual(again[key], original[key])
        self.assertEqual(self.fixture.projection_service.read(context=self.context), before)
        self.assertNotIn("敏感情绪", again["generationContext"]["text"])
        self.assertEqual(self.store.legacy_kblite_read_count, 0)

    def test_authority_binding_does_not_mutate_input_authority(self):
        raw = self.build()
        before = deepcopy(raw)
        bound = OwnerTruthContextAuthorityService._bind_authority_contract(materialization=raw, context=self.context)
        bound["authority"]["vaultId"] = "other"
        self.assertEqual(raw, before)
        changed = OwnerTruthContextAuthorityService._bind_authority_contract(
            materialization=raw, context=replace(self.context, owner_subject_id="other", actor_subject_id="other"))
        self.assertNotEqual(bound["authority"]["authorityGeneration"], changed["authority"]["authorityGeneration"])

    def test_non_owner_is_denied_by_context_read(self):
        with self.assertRaises(OwnerTruthMemoryProjectionAccessDenied):
            self.service.build(context=replace(self.context, actor_subject_id="foreign"), payload={"query": "自行车"})

    def test_revision_or_epoch_change_during_final_recheck_discards_all_context(self):
        original_selection = OwnerTruthMemoryProjectionService.read_for_selection
        original_materialization = OwnerTruthMemoryProjectionService.read_for_materialization
        for field, value in (("checkpoint", "stale"), ("authorityEpoch", 999), ("state", "rebuilding")):
            calls = []
            selected_nonempty = []

            def read_selection(service, *, context):
                result = original_selection(service, context=context)
                calls.append("selection")
                return result

            def read_materialization(service, *, context, selected_versions):
                has_selected = bool(selected_versions)
                result = original_materialization(
                    service, context=context, selected_versions=selected_versions
                )
                calls.append("materialization")
                selected_nonempty.append(has_selected)
                if calls == ["selection", "materialization"]:
                    result[field] = value
                return result

            with self.subTest(field=field):
                with patch.object(
                    OwnerTruthMemoryProjectionService, "read_for_selection", read_selection
                ), patch.object(
                    OwnerTruthMemoryProjectionService, "read_for_materialization", read_materialization
                ):
                    result = self.build()
                self.assertEqual(len(calls), 2)
                self.assertEqual(calls, ["selection", "materialization"])
                self.assertEqual(selected_nonempty, [True])
                self.assertNotEqual(result["state"], "ready")
                self.assertEqual(result["selectedContext"], [])
                self.assertEqual(result["typedCitations"], [])
                self.assertEqual(result["generationContext"]["text"], "")

    def test_rights_revocation_between_selection_and_final_read_fails_closed(self):
        original_selection = OwnerTruthMemoryProjectionService.read_for_selection
        original_materialization = OwnerTruthMemoryProjectionService.read_for_materialization
        calls = []
        selected_nonempty = []

        def read_selection(service, *, context):
            calls.append("selection")
            return original_selection(service, context=context)

        def read_materialization(service, *, context, selected_versions):
            calls.append("materialization")
            selected_nonempty.append(bool(selected_versions))
            if calls == ["selection", "materialization"]:
                self.store.projection_repository._rights_repository.record(
                    context=context, command=OwnerTruthProjectionRightsRevisionCommand(
                        command_id="revoke", authority_epoch=0, expected_revision=0,
                        state=ProjectionRightsState.REVOKED, event_hash="b" * 64))
            return original_materialization(
                service, context=context, selected_versions=selected_versions
            )

        with patch.object(
            OwnerTruthMemoryProjectionService, "read_for_selection", read_selection
        ), patch.object(
            OwnerTruthMemoryProjectionService, "read_for_materialization", read_materialization
        ):
            result = self.build()
        self.assertEqual(calls, ["selection", "materialization"])
        self.assertEqual(selected_nonempty, [True])
        self.assertNotEqual(result["state"], "ready")
        self.assertEqual(result["selectedContext"], [])
        self.assertEqual(result["typedCitations"], [])
        self.assertEqual(result["generationContext"]["text"], "")

    def test_slow_context_logs_only_timing_not_personal_material(self):
        with patch("app.services.owner_truth_context_materialization.monotonic_ns", side_effect=[0, 100, 200, 300, 2_000_000_000]), \
             self.assertLogs("app.services.owner_truth_context_materialization", level="WARNING") as logs:
            result = self.build()
        self.assertEqual(result["state"], "ready")
        self.assertIn("echoContextSlow totalMs=2000", logs.output[0])
        for private in ("自行车", "敏感情绪", self.context.vault_id, self.context.owner_subject_id):
            self.assertNotIn(private, logs.output[0])
