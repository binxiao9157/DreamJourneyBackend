from __future__ import annotations

from dataclasses import replace
from hashlib import sha256
import json
import unittest
from unittest.mock import patch
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient

import app.main as main_module
from app.domain.owner_truth.candidate_decisions import (
    CandidateReviewAction,
    OwnerTruthCandidateReviewCommand,
    OwnerTruthCandidateSnapshot,
)
from app.domain.owner_truth.contracts import (
    CandidateDecision,
    EpistemicStatus,
    MemoryKind,
    PerspectiveType,
    SensitivityLevel,
)
from app.domain.owner_truth.ontology import (
    OWNER_TRUTH_SCHEMA_VERSION,
    OWNER_TRUTH_SCHEMA_VERSION_V5,
    enrich_memory_payload_v5,
)
from app.domain.owner_truth.source_commands import CreateTextSourceCommand, OwnerTruthCommandContext
from app.main import app
from app.services.in_memory_store import InMemoryStore
from app.services.owner_truth_candidate_review import OwnerTruthCandidateReviewService
from app.services.owner_truth_memory_projection import OwnerTruthMemoryProjectionService
from app.services.owner_truth_echo_conversation_context import (
    OwnerTruthEchoConversationContextService,
)
from app.services.owner_truth_source import OwnerTruthSourceCommandService
from app.services.release_policy import ReleasePolicyCommandGate, ReleasePolicyService


client = TestClient(app)


def _content_hash(content: dict[str, object]) -> str:
    return sha256(
        json.dumps(content, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
    ).hexdigest()


class OwnerTruthContextAuthorityAPITests(unittest.TestCase):
    def setUp(self) -> None:
        self.previous_store = main_module.store
        self.previous_backend_token = main_module.BACKEND_API_TOKEN
        self.previous_legacy_phone_login = main_module.AUTH_LEGACY_PHONE_LOGIN_ENABLED
        self.previous_route_mode = main_module.AUTH_ROUTE_MODE
        self.previous_ownership_mode = main_module.AUTH_OWNERSHIP_MODE
        self.previous_release_policy_command_mode = main_module.RELEASE_POLICY_COMMAND_MODE
        self.previous_context_authority = (
            main_module.OWNER_TRUTH_CONTEXT_AUTHORITY_CLOSED_PILOT_ENABLED
        )
        self.previous_production_context_authority = (
            main_module.OWNER_TRUTH_CONTEXT_AUTHORITY_ENABLED
        )
        self.previous_pilot_owner_ids = main_module.RELEASE_POLICY_CLOSED_PILOT_OWNER_IDS
        self.previous_release_policy_service = main_module.RELEASE_POLICY_SERVICE
        self.previous_release_policy_command_gate = main_module.RELEASE_POLICY_COMMAND_GATE
        main_module.store = InMemoryStore()
        main_module.BACKEND_API_TOKEN = ""
        main_module.AUTH_LEGACY_PHONE_LOGIN_ENABLED = True
        main_module.AUTH_ROUTE_MODE = "enforce"
        main_module.AUTH_OWNERSHIP_MODE = "enforce"
        main_module.RELEASE_POLICY_COMMAND_MODE = "observe"
        main_module.OWNER_TRUTH_CONTEXT_AUTHORITY_ENABLED = True
        main_module.OWNER_TRUTH_CONTEXT_AUTHORITY_CLOSED_PILOT_ENABLED = True

    def tearDown(self) -> None:
        main_module.store = self.previous_store
        main_module.BACKEND_API_TOKEN = self.previous_backend_token
        main_module.AUTH_LEGACY_PHONE_LOGIN_ENABLED = self.previous_legacy_phone_login
        main_module.AUTH_ROUTE_MODE = self.previous_route_mode
        main_module.AUTH_OWNERSHIP_MODE = self.previous_ownership_mode
        main_module.RELEASE_POLICY_COMMAND_MODE = self.previous_release_policy_command_mode
        main_module.OWNER_TRUTH_CONTEXT_AUTHORITY_ENABLED = (
            self.previous_production_context_authority
        )
        main_module.OWNER_TRUTH_CONTEXT_AUTHORITY_CLOSED_PILOT_ENABLED = (
            self.previous_context_authority
        )
        main_module.RELEASE_POLICY_CLOSED_PILOT_OWNER_IDS = self.previous_pilot_owner_ids
        main_module.RELEASE_POLICY_SERVICE = self.previous_release_policy_service
        main_module.RELEASE_POLICY_COMMAND_GATE = self.previous_release_policy_command_gate

    @staticmethod
    def _login(phone: str) -> tuple[str, dict[str, str]]:
        response = client.post(
            "/auth/login",
            json={"phone": phone, "nickname": "Context Authority", "password": "password123"},
        )
        if response.status_code != 200:
            raise AssertionError(response.text)
        payload = response.json()
        return payload["user"]["id"], {"Authorization": f"Bearer {payload['auth']['accessToken']}"}

    @staticmethod
    def _enable_authenticated_owner_v4(_owner_id: str) -> None:
        service = ReleasePolicyService(
            policy_revision=1,
            min_client_build=1,
            ttl_seconds=300,
            authenticated_owner_v4_enabled=True,
            shadow_mode=True,
        )
        main_module.RELEASE_POLICY_CLOSED_PILOT_OWNER_IDS = frozenset()
        main_module.RELEASE_POLICY_SERVICE = service
        main_module.RELEASE_POLICY_COMMAND_GATE = ReleasePolicyCommandGate(service)

    @staticmethod
    def _seed_confirmed_memory(
        owner_id: str, *, statement: str = ""
    ) -> OwnerTruthCandidateSnapshot:
        context = OwnerTruthCommandContext(
            vault_id=owner_id,
            owner_subject_id=owner_id,
            actor_subject_id=owner_id,
        )
        source_id = str(uuid4())
        OwnerTruthSourceCommandService(main_module.store).create_text_source(
            command=CreateTextSourceCommand(
                command_id=f"context-authority-api-source-{source_id}",
                source_id=source_id,
                expected_version=0,
                text=statement or "本人主动存入的回忆来源。",
                metadata={"origin": "context-authority-api-test"},
            ),
            context=context,
        )
        content = {"summary": statement or "已确认的个人回忆应进入闭环试点回响上下文。"}
        candidate = OwnerTruthCandidateSnapshot(
            candidate_id=str(uuid4()),
            vault_id=owner_id,
            owner_subject_id=owner_id,
            source_id=source_id,
            memory_kind=MemoryKind.EXPERIENCE,
            perspective_type=PerspectiveType.FIRST_PERSON,
            epistemic_status=EpistemicStatus.RECALLED,
            sensitivity=SensitivityLevel.STANDARD,
            decision=CandidateDecision.PENDING,
            policy_version=OWNER_TRUTH_SCHEMA_VERSION,
            authority_epoch=0,
            row_version=1,
            content_hash=_content_hash(content),
            content_schema_version=OWNER_TRUTH_SCHEMA_VERSION,
            payload={
                "content": content,
                "contentSchemaVersion": OWNER_TRUTH_SCHEMA_VERSION,
                "evidenceRefs": [{"sourceId": source_id, "sourceVersion": 1}],
                "reviewMode": "single",
                "schemaVersion": "owner-truth-candidate-proposal-v1",
            },
        )
        main_module.store.owner_truth_candidate_review_repository().seed(candidate)
        OwnerTruthCandidateReviewService(main_module.store).decide_and_activate(
            command=OwnerTruthCandidateReviewCommand(
                command_id=f"context-authority-api-accept-{candidate.candidate_id}",
                candidate_id=candidate.candidate_id,
                expected_candidate_version=1,
                action=CandidateReviewAction.ACCEPT,
                corrected_value=None,
                corrected_value_schema_version=OWNER_TRUTH_SCHEMA_VERSION,
                reason_code="ownerReviewed",
            ),
            context=context,
        )
        OwnerTruthMemoryProjectionService(main_module.store).rebuild(context=context)
        main_module.store.owner_truth_memory_search_document_projection_repository().rebuild(
            context=context
        )
        return candidate

    @staticmethod
    def _seed_confirmed_school_memory(
        owner_id: str, statement: str = "我于 2016 年从 A 大学计算机专业毕业。"
    ) -> OwnerTruthCandidateSnapshot:
        context = OwnerTruthCommandContext(
            vault_id=owner_id,
            owner_subject_id=owner_id,
            actor_subject_id=owner_id,
        )
        source_id = str(uuid4())
        OwnerTruthSourceCommandService(main_module.store).create_text_source(
            command=CreateTextSourceCommand(
                command_id=f"context-authority-school-source-{source_id}",
                source_id=source_id,
                expected_version=0,
                text="本人主动确认的教育经历来源。",
                metadata={"origin": "context-authority-followup-test"},
            ),
            context=context,
        )
        content = enrich_memory_payload_v5(
            kind=MemoryKind.KNOWLEDGE,
            payload={
                "statement": statement,
                "knowledgeType": "education",
                "domains": ["教育"],
                "factType": "knowledge",
                "predicate": "graduatedFrom",
                "object": {"label": "A 大学", "category": "school"},
                "qualifiers": {
                    "polarity": "positive",
                    "currentApplicability": "historical",
                    "validTime": {"precision": "year", "expression": "2016 年"},
                },
            },
            provenance={"mode": "selfReport"},
            memory_subject_id=owner_id,
            claim_subject_id=owner_id,
        )
        candidate = OwnerTruthCandidateSnapshot(
            candidate_id=str(uuid4()),
            vault_id=owner_id,
            owner_subject_id=owner_id,
            source_id=source_id,
            memory_kind=MemoryKind.KNOWLEDGE,
            perspective_type=PerspectiveType.FIRST_PERSON,
            epistemic_status=EpistemicStatus.RECALLED,
            sensitivity=SensitivityLevel.STANDARD,
            decision=CandidateDecision.PENDING,
            policy_version=OWNER_TRUTH_SCHEMA_VERSION,
            authority_epoch=0,
            row_version=1,
            content_hash=_content_hash(content),
            content_schema_version=OWNER_TRUTH_SCHEMA_VERSION_V5,
            payload={
                "content": content,
                "contentSchemaVersion": OWNER_TRUTH_SCHEMA_VERSION_V5,
                "evidenceRefs": [{"sourceId": source_id, "sourceVersion": 1}],
                "reviewMode": "single",
                "schemaVersion": "owner-truth-candidate-proposal-v1",
            },
        )
        main_module.store.owner_truth_candidate_review_repository().seed(candidate)
        review_service = OwnerTruthCandidateReviewService(main_module.store)
        proposal = review_service.preview_changeset(
            candidate_id=candidate.candidate_id,
            context=context,
        )
        assert proposal is not None
        review_service.decide_and_activate(
            command=OwnerTruthCandidateReviewCommand(
                command_id=f"context-authority-school-accept-{candidate.candidate_id}",
                candidate_id=candidate.candidate_id,
                expected_candidate_version=1,
                expected_memory_revision=proposal.change_set.base_memory_revision,
                expected_change_set_id=proposal.change_set.change_set_id,
                expected_proposal_hash=proposal.proposal_hash,
                action=CandidateReviewAction.ACCEPT,
                corrected_value=None,
                corrected_value_schema_version=OWNER_TRUTH_SCHEMA_VERSION_V5,
                reason_code="ownerReviewed",
            ),
            context=context,
        )
        OwnerTruthMemoryProjectionService(main_module.store).rebuild(context=context)
        main_module.store.owner_truth_memory_search_document_projection_repository().rebuild(
            context=context
        )
        return candidate

    @staticmethod
    def _payload(owner_id: str) -> dict[str, str]:
        return {
            "userId": owner_id,
            "intent": "echo_chat",
            "query": "请用已经确认的回忆陪我聊聊",
            "personaScope": "personal",
            "digitalHumanId": owner_id,
        }

    def test_server_allowlisted_owner_uses_v4_context_without_qa_header(self) -> None:
        owner_id, headers = self._login("13800139761")
        candidate = self._seed_confirmed_memory(owner_id)
        self._enable_authenticated_owner_v4(owner_id)

        response = client.post("/context/build", headers=headers, json=self._payload(owner_id))

        self.assertEqual(response.status_code, 200, response.text)
        packet = response.json()["contextPacket"]
        self.assertEqual(packet["contextVersion"], "echo-context-v4-owner")
        self.assertEqual(packet["contextAuthority"]["mode"], "ownerTruthConfirmedProjection")
        self.assertEqual(packet["contextAuthority"]["cohort"], "authenticatedOwner")
        self.assertEqual(packet["contextAuthority"]["fallbackPolicy"], "failClosedNoLegacy")
        self.assertFalse(packet["contextAuthority"]["mixedAuthorityAllowed"])
        self.assertEqual(len(packet["contextAuthority"]["authorityGeneration"]), 64)
        self.assertFalse(packet["contextAuthority"]["legacyContextRead"])
        self.assertEqual(packet["selectedContext"][0]["citation"]["sourceId"], candidate.source_id)
        self.assertNotIn("X-DreamJourney-QA-Owner-Truth", headers)

    def test_authenticated_owner_uses_v4_context_regardless_of_client_cohort(self) -> None:
        owner_id, headers = self._login("13800139762")
        self._seed_confirmed_memory(owner_id)
        self._enable_authenticated_owner_v4(owner_id)
        headers["X-DreamJourney-Policy-Cohort"] = "closedPilotAdultSelf"

        response = client.post("/context/build", headers=headers, json=self._payload(owner_id))

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["contextPacket"]["contextVersion"], "echo-context-v4-owner")
        self.assertEqual(
            response.json()["contextPacket"]["contextAuthority"]["cohort"],
            "authenticatedOwner",
        )

    def test_server_switch_defaults_off_even_for_an_allowlisted_owner(self) -> None:
        owner_id, headers = self._login("13800139764")
        self._seed_confirmed_memory(owner_id)
        self._enable_authenticated_owner_v4(owner_id)
        main_module.OWNER_TRUTH_CONTEXT_AUTHORITY_ENABLED = False
        main_module.OWNER_TRUTH_CONTEXT_AUTHORITY_CLOSED_PILOT_ENABLED = False

        response = client.post("/context/build", headers=headers, json=self._payload(owner_id))

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["contextPacket"]["contextVersion"], "echo-context-v2")
        self.assertNotIn("contextAuthority", response.json()["contextPacket"])

    def test_allowlisted_owner_without_projection_fails_closed_to_empty_v4_context(self) -> None:
        owner_id, headers = self._login("13800139763")
        self._enable_authenticated_owner_v4(owner_id)

        response = client.post("/context/build", headers=headers, json=self._payload(owner_id))

        self.assertEqual(response.status_code, 200, response.text)
        packet = response.json()["contextPacket"]
        self.assertEqual(packet["contextVersion"], "echo-context-v4-owner")
        self.assertEqual(packet["selectedContext"], [])
        self.assertEqual(packet["memory"]["archiveItems"], [])
        self.assertIn("owner_truth_context_unavailable_no_personal_memory", packet["fallbacks"])

    def test_owner_query_without_matching_formal_memory_returns_gap_without_provider_call(self) -> None:
        owner_id, headers = self._login("13800139765")
        self._seed_confirmed_memory(owner_id)
        self._enable_authenticated_owner_v4(owner_id)
        payload = self._payload(owner_id)
        payload["query"] = "我小时候最喜欢去哪里？"

        with patch.object(
            main_module.DeepSeekEchoAnswerProxy,
            "request_answer",
            return_value="不应调用 Provider",
        ) as request_answer:
            response = client.post("/echo/answers", headers=headers, json=payload)

        self.assertEqual(response.status_code, 200, response.text)
        request_answer.assert_not_called()
        answer = response.json()["answer"]
        self.assertEqual(answer["provider"], "owner-truth-grounding-policy")
        self.assertEqual(answer["fallbackReason"], "ownerTruthQueryNoMatch")
        self.assertEqual(answer["citations"], [])
        self.assertEqual(answer["memoryGrounding"]["outcome"], "gap")
        self.assertEqual(answer["memoryGrounding"]["handoff"], "ownerInterview")
        receipt = main_module.store.owner_truth_answer_citation_repository().snapshot()["records"]
        self.assertEqual(len(receipt), 1)
        self.assertEqual(receipt[0]["citations"], [])
        self.assertEqual(
            receipt[0]["contextTraceIdHash"],
            sha256(answer["contextTraceId"].encode("utf-8")).hexdigest(),
        )

    def test_owner_general_followup_without_matching_memory_uses_recent_turns(self) -> None:
        owner_id, headers = self._login("13800139768")
        self._seed_confirmed_memory(owner_id)
        self._enable_authenticated_owner_v4(owner_id)
        payload = self._payload(owner_id)
        payload["query"] = "那华为的折叠屏呢？"
        payload["recentTurns"] = [
            {"role": "user", "text": "苹果折叠屏怎么样？"},
            {"role": "assistant", "text": "可以关注耐用性和系统适配。"},
        ]

        with patch.object(
            main_module.DeepSeekEchoAnswerProxy,
            "request_answer",
            return_value="华为折叠屏可以重点比较形态、重量和生态适配。",
        ) as request_answer:
            response = client.post("/echo/answers", headers=headers, json=payload)

        self.assertEqual(response.status_code, 200, response.text)
        request_answer.assert_called_once()
        self.assertEqual(
            request_answer.call_args.kwargs["recent_turns"],
            payload["recentTurns"],
        )
        answer = response.json()["answer"]
        self.assertEqual(answer["provider"], "deepseek")
        self.assertEqual(answer["citations"], [])
        self.assertEqual(answer["memoryGrounding"]["outcome"], "notApplicable")
        self.assertEqual(answer["memoryGrounding"]["handoff"], "none")

    def test_school_and_tuition_use_only_verified_fields_and_receipts(self):
        owner, headers = self._login("13800139751")
        self._seed_confirmed_school_memory(owner)
        self._enable_authenticated_owner_v4(owner)
        for query, response, outcome, count in (
            ("我的大学毕业学校是哪里？", "2018 年从 B 大学毕业。", "grounded", 1),
            ("我的大学毕业学校是哪里？", TimeoutError(), "grounded", 1),
            ("我的大学学费是多少？", TimeoutError(), "gap", 0),
            ("我的大学学费是多少？", "你读大学时学费为五千元。", "gap", 0),
            ("我的大学毕业学校和学费是多少？", "B 大学，学费为五千元。", "grounded", 1),
            ("我的大学毕业学校是哪里？", "<MEMORY_GAP>", "gap", 0),
        ):
            with self.subTest(query=query, response=response), patch.object(
                main_module.DeepSeekEchoAnswerProxy, "request_answer", return_value=response,
                side_effect=response if isinstance(response, Exception) else None,
            ):
                payload = dict(self._payload(owner), query=query, productSessionId=str(uuid4()))
                result = client.post("/echo/answers", headers=headers, json=payload)
                self.assertEqual(result.status_code, 200, result.text)
                answer = result.json()["answer"]
                self.assertEqual(answer["memoryGrounding"]["outcome"], outcome)
                self.assertEqual(answer["memoryGrounding"]["selectedCount"], 1)
                self.assertEqual(answer["memoryGrounding"]["adoptedCount"], count)
                self.assertEqual(len(answer["citations"]), count)
                records = main_module.store.owner_truth_answer_citation_repository().snapshot()["records"]
                audit = next(x for x in records if x["answerId"] == answer["answerId"])
                self.assertEqual(len(audit["citations"]), count)
                self.assertNotRegex(answer["text"], "2018|B 大学|五千|sha256|referenceContext")
                if count:
                    self.assertIn("A 大学", answer["text"])
                if "学费" in query:
                    self.assertIn("学费", answer["text"])
                    if count:
                        self.assertEqual(answer["memoryGrounding"]["reason"], "partial")

    def test_personal_answer_checks_name_and_relationship_before_citing(self):
        owner, headers = self._login("13800139743")
        for fact in ("我的同事小李从甲大学毕业。", "我的朋友小李从乙大学毕业。"):
            self._seed_confirmed_memory(owner, statement=fact)
        self._enable_authenticated_owner_v4(owner)
        for subject, school in (("同事小李", "甲大学"), ("朋友小李", "乙大学"), ("同事小周", None)):
            query = f"我的{subject}的毕业学校是哪里？"
            for failure in (None, TimeoutError()):
                with self.subTest(subject=subject, timeout=bool(failure)), patch.object(
                    main_module.DeepSeekEchoAnswerProxy, "request_answer",
                    return_value="你的朋友小李从乙大学毕业。", side_effect=failure,
                ):
                    payload = dict(self._payload(owner), query=query, productSessionId=str(uuid4()))
                    result = client.post("/echo/answers", headers=headers, json=payload)
                    self.assertEqual(result.status_code, 200, result.text)
                    answer = result.json()["answer"]
                    self.assertEqual(len(answer["citations"]), int(bool(school)))
                    if school:
                        self.assertIn(subject, answer["text"])
                        self.assertIn(school, answer["text"])
                    else:
                        self.assertEqual(answer["memoryGrounding"]["outcome"], "gap")
                        self.assertNotIn("小李", answer["text"])

    def test_plain_and_structured_provider_inventions_never_enter_owner_history(self):
        owner, headers = self._login("13800139742")
        self._seed_confirmed_school_memory(owner)
        self._enable_authenticated_owner_v4(owner)
        settings = replace(main_module.settings, deepseek_api_key="test", deepseek_base_url="https://example.invalid")
        context = OwnerTruthCommandContext(vault_id=owner, owner_subject_id=owner, actor_subject_id=owner)
        for query, structured in (("我的大学毕业学校是哪里？", True), ("聊聊毕业这件事吧。", False)):
            session = str(uuid4())
            wrong = "你于 2018 年从 B 大学计算机专业毕业。"
            wire = json.dumps({"answer": wrong}) if structured else wrong
            reply = httpx.Response(200, request=httpx.Request("POST", "https://example.invalid"),
                                   json={"choices": [{"finish_reason": "stop", "message": {"content": wire}}]})
            with self.subTest(query=query), patch.object(main_module, "settings", settings), \
                    patch("app.services.deepseek.httpx.Client") as model:
                post = model.return_value.__enter__.return_value.post
                post.return_value = reply
                payload = dict(self._payload(owner), query=query, productSessionId=session)
                response = client.post("/echo/answers", headers=headers, json=payload)
                self.assertEqual(response.status_code, 200, response.text)
                post.assert_called_once()
                self.assertEqual("response_format" in post.call_args.kwargs["json"], structured)
                answer = response.json()["answer"]
                self.assertNotRegex(answer["text"], "2018|B 大学")
                self.assertIn("2016", answer["text"])
                self.assertEqual(len(answer["citations"]), 1)
                history = OwnerTruthEchoConversationContextService(main_module.store).read_recent(
                    context=context, product_session_id=session)
                self.assertEqual(history.turns[-1].text, answer["text"])

    def test_missing_budget_does_not_start_an_interview_or_call_the_model(self):
        owner, headers = self._login("13800139740")
        self._seed_confirmed_school_memory(owner)
        self._enable_authenticated_owner_v4(owner)
        payload = dict(self._payload(owner), query="我的大学毕业学校是哪里？")
        with patch("app.services.owner_truth_context_materialization.OWNER_TRUTH_CONTEXT_MATERIALIZATION_MAX_CHARS", 12), \
                patch.object(main_module.DeepSeekEchoAnswerProxy, "request_answer") as provider:
            response = client.post("/echo/answers", headers=headers, json=payload)
        self.assertEqual(response.status_code, 200, response.text)
        answer = response.json()["answer"]
        self.assertEqual(answer["memoryGrounding"]["reason"], "evidenceOverBudget")
        self.assertEqual(answer["memoryGrounding"]["handoff"], "none")
        self.assertFalse(answer["citations"])
        provider.assert_not_called()

    def test_visible_current_conflict_requests_review_without_selecting_a_side(self):
        owner, headers = self._login("13800139741")
        for statement in ("我现在喜欢吃东坡肉。", "我现在不喜欢吃东坡肉。"):
            self._seed_confirmed_memory(owner, statement=statement)
        self._enable_authenticated_owner_v4(owner)
        for query, conflict in (("我现在喜欢吃什么？", True), ("我现在喜欢喝咖啡吗？", False)):
            with self.subTest(query=query), patch.object(main_module.DeepSeekEchoAnswerProxy, "request_answer") as provider:
                payload = dict(self._payload(owner), query=query, productSessionId=str(uuid4()))
                response = client.post("/echo/answers", headers=headers, json=payload)
                self.assertEqual(response.status_code, 200, response.text)
                answer = response.json()["answer"]
                self.assertEqual(answer["memoryGrounding"].get("reason") == "ownerReviewRequired", conflict)
                self.assertFalse(answer["citations"])
                self.assertNotIn("东坡肉", answer["text"])
                provider.assert_not_called()

    def test_new_echo_session_uses_only_current_drink_correction_after_review_and_reindex(self):
        from app.services.owner_truth_formal_memory import (
            OwnerTruthFormalMemoryCorrectionCommand, OwnerTruthFormalMemoryQuery, OwnerTruthFormalMemoryService,
        )
        owner, headers = self._login("13800139736")
        self._seed_confirmed_school_memory(owner)
        self._enable_authenticated_owner_v4(owner)
        context = OwnerTruthCommandContext(vault_id=owner, owner_subject_id=owner, actor_subject_id=owner)
        service = OwnerTruthFormalMemoryService(main_module.store)
        memory_id = service.list(context=context, query=OwnerTruthFormalMemoryQuery()).items[0].memory_id
        old = service.detail(context=context, memory_id=memory_id).current_version
        command = OwnerTruthFormalMemoryCorrectionCommand(
            command_id=f"edit-{uuid4()}", expected_version=old.version_number,
            expected_content_hash=old.content_hash, expected_content_schema_version=old.content_schema_version,
            content_schema_version=OWNER_TRUTH_SCHEMA_VERSION_V5,
            corrected_content={"statement": "我以前不喜欢喝咖啡，现在喜欢喝咖啡"}, second_confirmation=True,
        )
        preview = service.preview(context=context, memory_id=memory_id, command=command)

        def ask(query):
            payload = dict(self._payload(owner), query=query, productSessionId=str(uuid4()))
            with patch.object(main_module.DeepSeekEchoAnswerProxy, "request_answer", return_value="你现在不喜欢咖啡。"):
                result = client.post("/echo/answers", headers=headers, json=payload)
            self.assertEqual(result.status_code, 200, result.text)
            return result.json()["answer"]

        self.assertFalse(ask("我现在喜欢喝什么？")["citations"])
        confirmed = replace(command, expected_change_set_id=preview["expectedChangeSetId"],
                            expected_proposal_hash=preview["expectedProposalHash"],
                            expected_memory_revision=preview["expectedMemoryRevision"])
        service.correct(context=context, memory_id=memory_id, command=confirmed)
        # Seeding a distractor rebuilds both the formal and the search document projections.
        self._seed_confirmed_memory(owner, statement="我现在喜欢唱歌。")
        current = ask("我现在喜欢喝什么？")
        self.assertIn("现在喜欢喝咖啡", current["text"])
        self.assertNotIn("不喜欢", current["text"])
        self.assertEqual(len(current["citations"]), 1)
        change = ask("我的口味有什么变化？")
        self.assertIn("以前不喜欢喝咖啡", change["text"])
        self.assertIn("现在喜欢喝咖啡", change["text"])
        self.assertNotIn("唱歌", change["text"])
        self.assertEqual(change["citations"], current["citations"])

    def test_province_conflicts_never_choose_a_birthplace_in_either_order(self):
        for i, places in enumerate((("江苏省", "浙江省"), ("浙江省", "江苏省"))):
            owner, headers = self._login(f"1380013980{i}")
            for place in places:
                self._seed_confirmed_memory(owner, statement=f"我出生于{place}。")
            self._enable_authenticated_owner_v4(owner)
            payload = dict(self._payload(owner), query="我的出生地是哪里？", productSessionId=str(uuid4()))
            with patch.object(main_module.DeepSeekEchoAnswerProxy, "request_answer",
                              side_effect=TimeoutError()) as provider:
                response = client.post("/echo/answers", headers=headers, json=payload)
            self.assertEqual(response.status_code, 200, response.text)
            answer = response.json()["answer"]
            self.assertEqual(answer["memoryGrounding"].get("reason"), "ownerReviewRequired")
            self.assertFalse(answer["citations"])
            provider.assert_not_called()

    def test_birthplace_conflicts_in_legacy_and_multi_clause_records_block_generation(self):
        for index, (syntax, grouped) in enumerate((("出生在", False), ("出生于", True), ("出生在", True))):
            for reverse in (False, True):
                with self.subTest(syntax=syntax, grouped=grouped, reverse=reverse):
                    owner, headers = self._login(f"138001396{index}{int(reverse)}")
                    facts = [f"我{syntax}{place}。" for place in ("江苏省", "浙江省")]
                    if reverse:
                        facts.reverse()
                    for text in (["".join(facts)] if grouped else facts):
                        self._seed_confirmed_memory(owner, statement=text)
                    self._enable_authenticated_owner_v4(owner)
                    with patch.object(main_module.DeepSeekEchoAnswerProxy, "request_answer",
                                      return_value="你出生在江苏省。") as provider:
                        for failure in (None, TimeoutError()):
                            provider.side_effect = failure
                            payload = dict(self._payload(owner), query="我的出生地是哪里？", productSessionId=str(uuid4()))
                            response = client.post("/echo/answers", headers=headers, json=payload)
                            self.assertEqual(response.status_code, 200, response.text)
                            answer = response.json()["answer"]
                            self.assertEqual(answer["memoryGrounding"].get("reason"), "ownerReviewRequired")
                            self.assertFalse(answer["citations"])
                            provider.assert_not_called()

    def test_possessive_subject_never_overwrites_even_a_correct_model_answer(self):
        owner, headers = self._login("13800139652")
        self._seed_confirmed_memory(owner, statement="我在2015年毕业。我的同桌实际在2018年毕业。")
        self._enable_authenticated_owner_v4(owner)
        for reply in ("你在2015年毕业。", "你在2018年毕业。", None):
            with self.subTest(reply=reply):
                payload = dict(self._payload(owner), query="我是哪年毕业的？", productSessionId=str(uuid4()))
                with patch.object(main_module.DeepSeekEchoAnswerProxy, "request_answer", return_value=reply,
                                  side_effect=TimeoutError() if not reply else None) as provider:
                    response = client.post("/echo/answers", headers=headers, json=payload)
                self.assertEqual(response.status_code, 200, response.text)
                answer = response.json()["answer"]
                self.assertIn("我在2015年毕业", provider.call_args.kwargs["generation_context"])
                self.assertIn("2015", answer["text"])
                self.assertNotIn("2018", answer["text"])
                self.assertEqual(len(answer["citations"]), 1)

    def test_reindexed_birthplace_correction_uses_only_current_versions(self):
        from app.services.owner_truth_formal_memory import (
            OwnerTruthFormalMemoryCorrectionCommand, OwnerTruthFormalMemoryQuery, OwnerTruthFormalMemoryService,
        )
        owner, headers = self._login("13800139803")
        for place in ("江苏省", "浙江省"):
            self._seed_confirmed_memory(owner, statement=f"我出生于{place}。")
        self._enable_authenticated_owner_v4(owner)
        context = OwnerTruthCommandContext(vault_id=owner, owner_subject_id=owner, actor_subject_id=owner)
        service = OwnerTruthFormalMemoryService(main_module.store)
        memories = service.list(context=context, query=OwnerTruthFormalMemoryQuery()).items
        item = next(m for m in memories if "江苏省" in m.current_version.content["summary"])
        old = item.current_version
        command = OwnerTruthFormalMemoryCorrectionCommand(
            command_id=f"edit-{uuid4()}", expected_version=old.version_number,
            expected_content_hash=old.content_hash, expected_content_schema_version=old.content_schema_version,
            content_schema_version=old.content_schema_version,
            corrected_content={"summary": "我出生于浙江省。"}, second_confirmation=True,
        )
        service.correct(context=context, memory_id=item.memory_id, command=command)
        OwnerTruthMemoryProjectionService(main_module.store).rebuild(context=context)
        main_module.store.owner_truth_memory_search_document_projection_repository().rebuild(context=context)
        payload = dict(self._payload(owner), query="我的出生地是哪里？", productSessionId=str(uuid4()))
        with patch.object(main_module.DeepSeekEchoAnswerProxy, "request_answer", side_effect=TimeoutError()):
            response = client.post("/echo/answers", headers=headers, json=payload)
        answer = response.json()["answer"]
        self.assertIn("浙江省", answer["text"])
        self.assertNotIn("江苏省", answer["text"])
        self.assertTrue(answer["citations"])
        self.assertNotIn(f"memory-version:{old.version_id}", {c["refId"] for c in answer["citations"]})

    def test_relative_year_never_replaces_owners_graduation(self):
        owner, headers = self._login("13800139802")
        self._seed_confirmed_memory(owner, statement="我在2015年毕业。妹妹实际在2018年毕业。")
        self._enable_authenticated_owner_v4(owner)
        for failure in (None, TimeoutError()):
            payload = dict(self._payload(owner), query="我是哪年毕业的？", productSessionId=str(uuid4()))
            with patch.object(main_module.DeepSeekEchoAnswerProxy, "request_answer",
                              return_value="你在2018年毕业。", side_effect=failure) as provider:
                response = client.post("/echo/answers", headers=headers, json=payload)
            self.assertEqual(response.status_code, 200, response.text)
            answer = response.json()["answer"]
            self.assertIn("2015", answer["text"])
            self.assertNotIn("2018", answer["text"])
            self.assertIn("2015", provider.call_args.kwargs["generation_context"])

    def test_personal_echo_uses_the_corrected_year_for_generation_and_provider_timeout(self):
        owner, headers = self._login("13800139751")
        head = "我于2016年从 A 大学计算机专业毕业。我于2015年搬家。"
        tail = "。我后来核对了毕业证，实际毕业时间是2018年。"
        self._seed_confirmed_school_memory(owner, head + "填" * (1288 - len(head + tail)) + tail)
        self._enable_authenticated_owner_v4(owner)
        for failure in (None, TimeoutError("synthetic timeout")):
            payload = dict(self._payload(owner), query="我是哪一年大学毕业的？", productSessionId=str(uuid4()))
            with patch.object(main_module.DeepSeekEchoAnswerProxy, "request_answer",
                              return_value="我于2018年大学毕业。", side_effect=failure) as provider:
                response = client.post("/echo/answers", headers=headers, json=payload)
            self.assertEqual(response.status_code, 200, response.text)
            provider.assert_called_once()
            prompt = provider.call_args.kwargs["generation_context"]
            self.assertNotIn("2016", prompt)
            self.assertIn("2018", prompt)
            self.assertIn("2015", prompt)
            answer = response.json()["answer"]
            self.assertNotIn("2016", answer["text"])
            self.assertIn("2018", answer["text"])

    def test_bachelor_query_never_substitutes_only_masters_evidence(self):
        owner, headers = self._login("13800139752")
        self._seed_confirmed_school_memory(owner, "我于2016年从 A 大学计算机专业硕士毕业。")
        self._enable_authenticated_owner_v4(owner)
        payload = dict(self._payload(owner), query="我的本科毕业学校是哪里？", productSessionId=str(uuid4()))
        with patch.object(main_module.DeepSeekEchoAnswerProxy, "request_answer",
                          return_value="我还不知道本科毕业学校。") as provider:
            response = client.post("/echo/answers", headers=headers, json=payload)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse(response.json()["answer"]["citations"])
        if provider.called:
            self.assertNotIn("硕士", provider.call_args.kwargs["generation_context"])

    def test_server_session_followup_resolves_before_formal_memory_retrieval(self) -> None:
        owner_id, headers = self._login("13800139770")
        self._seed_confirmed_school_memory(owner_id)
        self._enable_authenticated_owner_v4(owner_id)
        context = OwnerTruthCommandContext(
            vault_id=owner_id,
            owner_subject_id=owner_id,
            actor_subject_id=owner_id,
        )
        OwnerTruthEchoConversationContextService(main_module.store).record_answered_exchange(
            context=context,
            product_session_id="followup-school-001",
            request_id="followup-school-prior-turn",
            user_text="我是哪一年大学毕业的？",
            assistant_text="我会从已确认记忆里查一查。",
        )
        payload = self._payload(owner_id)
        payload.update(
            {
                "query": "那是哪一年？",
                "productSessionId": "followup-school-001",
                # Client history is deliberately unrelated; the retrieval cue
                # must come from the server-owned product session above.
                "recentTurns": [{"role": "user", "text": "不要信任这条客户端历史"}],
            }
        )

        with patch.object(
            main_module.DeepSeekEchoAnswerProxy,
            "request_answer",
            return_value="我是在 2016 年从 A 大学计算机专业毕业的。",
        ) as request_answer:
            response = client.post("/echo/answers", headers=headers, json=payload)

        self.assertEqual(response.status_code, 200, response.text)
        request_answer.assert_called_once()
        self.assertIn(
            "2016 年从 A 大学计算机专业毕业",
            request_answer.call_args.kwargs["generation_context"],
        )
        self.assertEqual(
            request_answer.call_args.kwargs["query"],
            "那是哪一年？",
        )
        self.assertEqual(response.json()["answer"]["memoryGrounding"]["outcome"], "grounded")

    def test_owner_general_followup_provider_failure_is_not_a_memory_gap(self) -> None:
        owner_id, headers = self._login("13800139769")
        self._seed_confirmed_memory(owner_id)
        self._enable_authenticated_owner_v4(owner_id)
        payload = self._payload(owner_id)
        payload["query"] = "那华为的折叠屏呢？"

        with patch.object(
            main_module.DeepSeekEchoAnswerProxy,
            "request_answer",
            side_effect=RuntimeError("provider unavailable"),
        ):
            response = client.post("/echo/answers", headers=headers, json=payload)

        self.assertEqual(response.status_code, 200, response.text)
        answer = response.json()["answer"]
        self.assertEqual(answer["provider"], "service-fallback")
        self.assertEqual(answer["fallbackReason"], "providerUnavailable")
        self.assertEqual(answer["memoryGrounding"]["outcome"], "fallback")
        self.assertEqual(answer["memoryGrounding"]["handoff"], "none")
        self.assertNotIn("最先想到", answer["text"])

    def test_owner_answer_is_grounded_and_audits_exact_typed_citation(self) -> None:
        owner_id, headers = self._login("13800139766")
        candidate = self._seed_confirmed_memory(owner_id)
        self._enable_authenticated_owner_v4(owner_id)
        payload = self._payload(owner_id)
        payload["query"] = "闭环试点回响"

        with patch.object(
            main_module.DeepSeekEchoAnswerProxy,
            "request_answer",
            return_value="根据你确认的正式记忆，这段回忆已经进入回响。",
        ):
            response = client.post("/echo/answers", headers=headers, json=payload)

        self.assertEqual(response.status_code, 200, response.text)
        answer = response.json()["answer"]
        self.assertEqual(answer["memoryGrounding"]["outcome"], "grounded")
        self.assertEqual(answer["memoryGrounding"]["handoff"], "none")
        self.assertEqual(len(answer["citations"]), 1)
        citation = answer["citations"][0]
        self.assertEqual(citation["source"], "ownerTruthMemoryProjection")
        self.assertEqual(citation["contentHash"], candidate.content_hash)
        self.assertTrue(answer["contextTraceId"].startswith("ctx_"))

        records = main_module.store.owner_truth_answer_citation_repository().snapshot()["records"]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["answerId"], answer["answerId"])
        self.assertEqual(
            records[0]["contextTraceIdHash"],
            sha256(answer["contextTraceId"].encode("utf-8")).hexdigest(),
        )
        self.assertEqual(
            records[0]["citations"][0]["citation"]["contentHash"],
            candidate.content_hash,
        )

    def test_owner_search_unavailable_returns_explicit_fallback_without_provider_call(self) -> None:
        owner_id, headers = self._login("13800139767")
        self._seed_confirmed_memory(owner_id)
        self._enable_authenticated_owner_v4(owner_id)
        main_module.store.owner_truth_memory_search_document_projection_repository()._projections.clear()
        payload = self._payload(owner_id)
        payload["query"] = "闭环试点回响"

        with patch.object(
            main_module.DeepSeekEchoAnswerProxy,
            "request_answer",
            return_value="不应调用 Provider",
        ) as request_answer:
            response = client.post("/echo/answers", headers=headers, json=payload)

        self.assertEqual(response.status_code, 200, response.text)
        request_answer.assert_not_called()
        answer = response.json()["answer"]
        self.assertEqual(answer["provider"], "owner-truth-grounding-policy")
        self.assertEqual(
            answer["fallbackReason"],
            "owner_truth_context_search_unavailable_no_personal_memory",
        )
        self.assertEqual(answer["citations"], [])
        self.assertEqual(answer["memoryGrounding"]["outcome"], "fallback")
        self.assertEqual(answer["memoryGrounding"]["handoff"], "none")
        self.assertIn("暂时无法检索", answer["text"])

        records = main_module.store.owner_truth_answer_citation_repository().snapshot()["records"]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["citations"], [])
        self.assertIn(
            "owner_truth_context_search_unavailable_no_personal_memory",
            records[0]["fallbacks"],
        )

    def test_owner_formal_provider_contract_at_http_boundary(self):
        import httpx
        from dataclasses import replace

        owner, headers = self._login("13800139765")
        self._seed_confirmed_memory(
            owner, statement="1966年，我把父亲那块怀表弄掉进了米缸。母亲舀米找着了，父亲以为表在修表铺。"
        )
        self._enable_authenticated_owner_v4(owner)
        payload = self._payload(owner)
        payload["query"] = "我小时候弄丢的怀表，最后是从哪儿找出来的？"
        settings = replace(
            main_module.settings, deepseek_api_key="stub", deepseek_base_url="https://offline.invalid/test"
        )
        cases = (
            ('{"answer":"是从米缸里找出来的。"}', "stop", "grounded"),
            ('{"answer":"从米缸里找出来的。具体日期无法确认。"}', "stop", "grounded"),
            ('{"answer":"你小时候弄丢怀表这件事，我这边没有相关记录，没法确认最后是从哪儿找出来的。另一条是眼镜，和怀表不是一回事。"}', "stop", "gap"),
            ('{"answer":"关于你的车票，我没有对应的记忆，无法确认。"}', "stop", "gap"),
            ('{"answer":"从米缸里找到的。其他事我没有相关记录，无法确认。"}', "stop", "grounded"),
            ('{"answer":"我没有相关记录，无法确认日期。但位置是米缸。"}', "stop", "grounded"),
            ('{"answer":"没有相关记录，无法确认日期，但确实是在米缸里。"}', "stop", "grounded"),
            ('{"answer":"你说没有相关记录，无法确认。实际是在米缸里。"}', "stop", "grounded"),
            ('{"answer":"我没有相关记录，无法确认日期。地点是米缸，和日期无关。"}', "stop", "grounded"),
            ('{"answer":"关于车票，我没有对应的记忆，无法确认。但位置是米缸，和车票无关。"}', "stop", "grounded"),
            ('{"answer":"我没有相关记录，无法确认日期。米缸和修表铺不是一回事。位置是米缸。"}', "stop", "grounded"),
            ('{"answer":null}', "stop", "gap"),
            ('{"answer":"<MEMORY_GAP>米缸"}', "stop", "fallback"),
            ('{"answer":null,"answer":"米缸"}', "stop", "fallback"),
            ('{"answer":"米缸","gap":true}', "stop", "fallback"),
            ('{"answer":"米缸"}', "length", "fallback"),
            ('{"answer":"米缸"}', None, "fallback"),
            ('{"answer":false}', "stop", "fallback"),
            ('{"answer":"null"}', "stop", "fallback"),
            (r'{"answer":"\ud800"}', "stop", "fallback"),
            ('{"answer":{}}', "stop", "fallback"),
            ('{"answer":"  "}', "stop", "fallback"),
            ('{"answer":"米缸"} 尾注', "stop", "fallback"),
            ('{"answer":"米缸"', "stop", "fallback"),
            ('{"answer":"' + '甲' * 1201 + '"}', "stop", "fallback"),
            ('{}', "stop", "fallback"),
        )
        for raw, finish, outcome in cases:
            sent = []

            def handle(_transport, request):
                sent.append(json.loads(request.content))
                choice = {"message": {"content": raw}, "finish_reason": finish}
                return httpx.Response(200, request=request, json={"choices": [choice]})

            with self.subTest(raw=raw[:50], finish=finish), patch.object(
                main_module, "settings", settings
            ), patch.object(httpx.HTTPTransport, "handle_request", new=handle):
                response = client.post("/echo/answers", headers=headers, json=payload)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(len(sent), 1)
                answer = response.json()["answer"]
                self.assertEqual(answer["memoryGrounding"]["outcome"], outcome)
                self.assertEqual(len(answer["citations"]), int(outcome == "grounded"))
                if outcome == "grounded":
                    self.assertEqual(answer["text"], json.loads(raw)["answer"])
                else:
                    self.assertNotIn("米缸", answer["text"])
                    self.assertNotIn("修表铺", answer["text"])
                if outcome == "fallback":
                    self.assertEqual(answer["provider"], "service-fallback")
                    self.assertEqual(answer["fallbackReason"], "invalidFormalAnswer")
                self.assertEqual(
                    answer["memoryGrounding"]["handoff"], "ownerInterview" if outcome == "gap" else "none"
                )
                self.assertEqual(sent[0]["response_format"], {"type": "json_object"})
                rules, prompt = [msg["content"] for msg in sent[0]["messages"]]
                self.assertNotIn("<MEMORY_GAP>", rules)
                self.assertNotIn("不要输出 JSON", rules)
                self.assertIn("米缸", prompt)


    def test_owner_formal_short_answer_and_gap_reasons(self):
        owner, headers = self._login("13800139765")
        self._seed_confirmed_memory(
            owner, statement="1966年，我把父亲那块怀表弄掉进了米缸。母亲拿小茶盅一勺勺往外舀米，找着的时候表还走着，父亲却一直以为表在修表铺。"
        )
        self._enable_authenticated_owner_v4(owner)
        payload = self._payload(owner)
        payload["query"] = "我小时候弄丢的怀表，最后是从哪儿找出来的？"
        for text, outcome, reason in (
            ("从米缸里找到的。其他细节未在记忆库中找到。", "grounded", "legacy_partial"),
            ("从修表铺里找到的。其他细节未在记忆库中找到。", "gap", "legacy_gap"),
            ("<MEMORY_GAP>从米缸里找到的。", "gap", "explicit_gap"),
            ("从米缸里找到的。", "grounded", "ordinary"),
        ):
            with self.subTest(text=text), patch.object(
                main_module.DeepSeekEchoAnswerProxy, "request_answer", return_value=text
            ) as provider, patch.object(main_module.logger, "info") as log:
                response = client.post("/echo/answers", headers=headers, json=payload)
                self.assertEqual(response.status_code, 200)
                provider.assert_called_once()
                self.assertIn("米缸", provider.call_args.kwargs["generation_context"])
                answer = response.json()["answer"]
                self.assertEqual(answer["memoryGrounding"]["outcome"], outcome)
                self.assertEqual(len(answer["citations"]), int(outcome == "grounded"))
                if outcome == "grounded":
                    self.assertEqual(answer["text"], text)
                else:
                    self.assertNotIn("找到的", answer["text"])
                decisions = [c.args for c in log.call_args_list if c.args[0].startswith("echoGrounding ")]
                self.assertEqual(len(decisions), 1)
                self.assertIn(reason, decisions[0])
                self.assertNotIn("怀表", str(decisions))
                self.assertNotIn("米缸", str(decisions))

    def test_partial_location_requires_direct_same_event_evidence(self):
        decide = main_module._has_answer_before_legacy_gap
        question = "我丢的钥匙是在哪儿找到的？"
        reply = "在花盆里找到的。其他信息未在记忆库中找到。"
        header = "[confirmed-memory:abc|experience]\n"
        for evidence, keep in (
            ("钥匙掉进了花盆。清理时找到了。", True),
            ("我在花盆里找到了钥匙。", True),
            ("昨天下午，我在花盆里找到了钥匙。", True),
            ("我昨天在花盆里找到了钥匙。", True),
            ("我在花盆里找到了钥匙。后来就把它挂上了。", True),
            ("我在花盆里找到了钥匙，花盆是蓝色的。", True),
            ("我在花盆里找到了钥匙，但没有找到皮夹。", True),
            ("我以为在花盆里找到了钥匙。", False),
            ("我明明没有在花盆里找到钥匙。", False),
            ("如果我在花盆里找到了钥匙。", False),
            ("我在花盆里找到了钥匙，后来才发现认错了。", False),
            ("钥匙掉进了花盆。没有找到。", False),
            ("钥匙掉进了花盆。后来在抽屉里找到了。", False),
            ("我以为钥匙掉进了花盆。后来找到了。", False),
            ("钥匙差点掉进了花盆。后来找到了。", False),
            ("我怀疑钥匙掉进了花盆。后来找到了。", False),
            ("钥匙掉进了花盆。后来戒指找到了。", False),
            ("钥匙掉进了花盆。后来找到的是别的东西。", False),
            ("钥匙掉进了花盆。后来找到了。可并不在花盆里。", False),
            ("钥匙掉进了花盆。更正，后来找到了，在抽屉。", False),
            ("邻居家的钥匙掉进了花盆。后来找到了。", False),
            ("钥匙丢了。戒指掉进了花盆。后来找到了。", False),
            ("钥匙掉进了花盆。\n[confirmed-memory:b|experience]\n后来找到了。", False),
            ("钥匙掉进了花盆。\nreferenceContext=后来找到了。", False),
            ("钥匙掉进了花盆。后来找到了。\n[confirmed-memory:b|experience]\n钥匙落在车里。", False),
        ):
            with self.subTest(evidence=evidence):
                self.assertEqual(decide(reply, question, header + evidence), keep)
        self.assertFalse(decide(reply, "我丢的汽车钥匙是在哪儿找到的？", header + "门钥匙掉进了花盆。后来找到了。"))
        self.assertFalse(decide(reply, "钥匙是从花盆里找出来的吗？", header + "钥匙掉进了花盆。找着了。"))

    def test_legacy_gap_phrase_does_not_erase_earlier_answer_from_formal_context(self):
        owner, headers = self._login("13800139765")
        self._seed_confirmed_memory(owner)
        self._enable_authenticated_owner_v4(owner)
        payload = self._payload(owner)
        payload["query"] = "我以前的个人回忆应进入哪里？什么时候？"
        for text, outcome in (
            ("你的个人回忆应进入闭环试点回响上下文。时间未在记忆库中找到。", "grounded"),
            ("你的个人回忆应进入闭环试点回响上下文。时间没有在记忆库里面寻找到。", "grounded"),
            ("你的个人回忆应进入闭环试点回响上下文。时间还没有从你已确认的记忆中找到这个答案。", "grounded"),
            ("很抱歉。未在记忆库中找到。", "gap"),
            ("你问的是个人回忆。未在记忆库中找到。", "gap"),
            ("已查阅其他无关信息。未在记忆库中找到。", "gap"),
            ("<MEMORY_GAP>你的个人回忆应进入闭环试点回响上下文。时间未知。", "gap"),
        ):
            with self.subTest(text=text), patch.object(
                main_module.DeepSeekEchoAnswerProxy, "request_answer", return_value=text
            ) as provider:
                response = client.post("/echo/answers", headers=headers, json=payload)
                self.assertEqual(response.status_code, 200)
                provider.assert_called_once()
                answer = response.json()["answer"]
                self.assertEqual(answer["memoryGrounding"]["outcome"], outcome)
                self.assertEqual(bool(answer["citations"]), outcome == "grounded")
                if outcome == "grounded":
                    self.assertEqual(answer["text"], text)
                    self.assertEqual(answer["memoryGrounding"]["handoff"], "none")
                else:
                    self.assertEqual(answer["memoryGrounding"]["handoff"], "ownerInterview")
