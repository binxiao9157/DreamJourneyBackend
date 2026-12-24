from concurrent.futures import ThreadPoolExecutor
from threading import Event
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from app import main
from app.services.in_memory_store import InMemoryStore


class EchoTurnTests(unittest.TestCase):
    def setUp(self):
        self.store = InMemoryStore()
        self.client = TestClient(main.app)
        self.addCleanup(self.client.close)
        self.scope = dict(userId="owner-A", productSessionId="one")
        self.enterContext(patch.object(main, "store", self.store))
        self.model = self.enterContext(patch.object(
            main.DeepSeekEchoAnswerProxy, "request_answer", return_value="第一句。没播完的尾句。"
        ))

    def post(self, turn, action="", **fields):
        return self.client.post("/echo/answers" + action,
            json={**self.scope, "clientTurnId": turn, **fields})

    def ask(self, turn, text="说个故事", channel="text", **fields):
        return self.post(turn, query=text, deliveryChannel=channel, **fields)

    def deliver(self, turn, answer, **fields):
        return self.post(turn, "/delivery", answerId=answer["answerId"],
            **{"channel":"text", "state":"displayed", **fields})

    def test_delivery_observation_is_optional_first_output_is_once_and_cannot_be_invented(self):
        repo = self.store.owner_truth_echo_conversation_context_repository()
        def row():
            return next(reversed(repo._answer_turns.values()))["body"]
        def report(turn, answer, state, ms=None, reason=None):
            headers = {}
            if ms is not None:
                headers["X-Echo-First-Output-Ms"] = str(ms)
            if reason:
                headers["X-Echo-End-Reason"] = reason
            body = dict(self.scope, clientTurnId=turn, answerId=answer["answerId"], state=state,
                        channel="text" if state == "displayed" else "live")
            if state != "displayed":
                body.update(playbackAttemptId="p", playedSegments=[0] if state == "completed" else [])
            return self.client.post("/echo/answers/delivery", headers=headers, json=body)

        live = self.ask("a", channel="live").json()["answer"]
        self.assertNotIn("firstOutputMs", row())
        self.assertEqual(report("a", live, "started", 815).status_code, 200)
        report("a", live, "started", 999)
        self.assertEqual(report("a", live, "notStarted", 321).status_code, 409)
        report("a", live, "completed", 2250)
        self.assertEqual((row()["firstOutputMs"], row()["delivery"]), (815, "completed"))
        for state, reason in [("notStarted","timeout"), ("interrupted","stopped"),
                              ("interrupted","interrupted"), ("interrupted","failed")]:
            a = self.ask(reason, channel="live").json()["answer"]
            if state == "interrupted":
                report(reason, a, "started", 403)
            self.assertEqual(report(reason, a, state, 913, reason).status_code, 200)
            self.assertEqual(row()["endReason"], reason)
            self.assertEqual(row().get("firstOutputMs"), 403 if state == "interrupted" else None)
        for i, ms in enumerate([None, "", "-1", "1.0", "600001", "9"*50, "125"]):
            turn = "text" + str(i)
            a = self.ask(turn).json()["answer"]
            self.assertEqual(report(turn, a, "displayed", ms, "synthetic-secret").status_code, 200)
            self.assertEqual(row().get("firstOutputMs"), 125 if ms == "125" else None)
            self.assertNotIn("synthetic-secret", str(row()))

    def test_microphone_observation_requires_owner_and_never_accepts_free_text(self):
        data = dict(userId="owner-A", attemptId="113da053-aaf2-41bd-bb66-446655440000",
                    outcome="listening", launchKind="cold", elapsedMs=122)
        def post(**changes):
            return self.client.post("/echo/voice-launch-receipt", json={**data, **changes})
        self.assertEqual(post().status_code, 401)
        with patch.object(main, "_request_user_principal_id", return_value="owner-A"), patch.object(
                self.store, "get_owner_truth_vault", return_value={"ownerSubjectId":"owner-A", "status":"active",
                                                                   "authorityEpoch":0}):
            self.assertEqual(post(userId="owner-B").status_code, 403)
            for change in [dict(extra="正文"), dict(launchKind="foo"), dict(elapsedMs=True),
                           dict(elapsedMs=-1), dict(attemptId="x"), dict(outcome="anything")]:
                self.assertEqual(post(**change).status_code, 400)
            for _ in range(2):
                self.assertEqual(post().status_code, 200)
            events = self.store.list_evidence_events(operation="echoMicrophone")
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["payload"]["latencyMs"], 122)
            self.assertNotIn("owner-A", str(events))
            self.assertNotIn(data["attemptId"], str(events))

    def test_cancel_never_retrieves_or_searches_and_correction_survives(self):
        from dataclasses import replace
        with patch.object(main, "settings", replace(main.settings, echo_public_search_enabled=True)), \
             patch.object(main.PublicSearchService, "lookup") as lookup:
            with patch.object(main, "_build_authorized_echo_context") as build:
                answer = self.ask("stop", "不想再聊毕业这件事了").json()["answer"]
                self.assertEqual(answer["provider"], "owner-conversation-policy")
                build.assert_not_called()
            self.deliver("stop", answer)
            text = "原以为2016年毕业" + "字"*506 + "更正为2017年。"
            text = text.ljust(526, "呀")
            self.deliver("long", self.ask("long", text).json()["answer"])
            self.ask("follow", "哪年？")
            history = self.model.call_args.kwargs["recent_turns"]
            self.assertIn("2017", history[0]["text"])
            self.assertNotIn("2016", history[0]["text"])
            lookup.assert_not_called()

    def test_public_location_is_only_resolved_for_immediate_follow_up(self):
        from dataclasses import replace
        with patch.object(main, "settings", replace(main.settings, echo_public_search_enabled=True)), \
             patch.object(main.PublicSearchService, "lookup", return_value=main.PublicSearchResult("locationRequired")) as lookup:
            for index, pause in enumerate((None, "不查了", "换个话题", "我有点难过")):
                self.scope["productSessionId"] = f"weather-{index}"
                self.deliver("weather", self.ask("weather", "今天天气怎么样").json()["answer"])
                lookup.reset_mock()
                if pause:
                    self.deliver("pause", self.ask("pause", pause).json()["answer"])
                self.ask("place", "我在杭州")
                if pause:
                    lookup.assert_not_called()
                else:
                    lookup.assert_called_once_with("杭州今天天气怎么样")

    def test_unplayed_weather_prompt_does_not_request_location(self):
        from dataclasses import replace
        with patch.object(main, "settings", replace(main.settings, echo_public_search_enabled=True)), \
             patch.object(main.PublicSearchService, "lookup", return_value=main.PublicSearchResult("locationRequired")) as lookup:
            self.ask("ask", "今天天气怎么样", "live")
            lookup.reset_mock()
            self.ask("reply", "杭州")
            lookup.assert_not_called()

    def test_owner_change_and_year_corrections_are_scoped_before_truncation(self):
        text = "我2016年毕业" + "字" * 495 + "更正为2017年。不是我，是我父亲。更正为2018年。"
        self.deliver("owner", self.ask("owner", text).json()["answer"])
        self.ask("which", "那是哪一年？")
        cue = self.model.call_args.kwargs["recent_turns"][0]["text"]
        self.assertIn("父亲", cue)
        self.assertIn("2018年", cue)
        self.assertNotIn("2017", cue)
        self.assertNotIn("2016", cue)

    def test_validation_precedes_generation_and_late_answer_cannot_play(self):
        for invalid in (" \n", "字" * 2001):
            self.assertEqual(self.ask("a", invalid).status_code, 400)
        self.assertEqual(self.ask(" ", "正常提问").status_code, 400)
        self.model.assert_not_called()
        repo = self.store.owner_truth_echo_conversation_context_repository()

        def delayed(**kwargs):
            next(iter(repo._answer_turns.values()))["body"]["deadline"] = 0
            return "迟到的答复"

        self.model.side_effect = delayed
        result = self.ask("a", "字" * 2000, "live").json()
        self.assertEqual(result["status"], "failed")
        self.assertFalse(result["shouldPlay"])
        self.assertNotIn("answer", result)
        self.assertTrue(self.post("a", "/status").json()["retryable"])
        self.assertEqual(next(iter(repo._answer_turns.values()))["body"]["failureKind"], "timeout")
        self.model.side_effect = None
        self.assertEqual(self.ask("a", "字" * 2000, "live", retry=True).json()["status"], "answered")
        self.assertNotIn("failureKind", next(iter(repo._answer_turns.values()))["body"])

    def test_lost_delivery_and_unavailable_context_cannot_admit_a_second_turn(self):
        self.ask("a")
        repo = self.store.owner_truth_echo_conversation_context_repository()
        with patch.object(repo, "append_exchange", side_effect=main.OwnerTruthEchoConversationContextError()):
            self.assertEqual(self.ask("b").status_code, 503)
        self.assertEqual(self.model.call_count, 1)
        self.assertEqual(self.ask("b").status_code, 200)

    def test_supplement_uses_original_only_when_pending(self):
        self.ask("a", "我在哪个学校毕业")
        answer = self.ask("b", "我是说本科", replacesTurnId="a").json()["answer"]
        self.assertIn("毕业；补充：我是说本科", self.model.call_args.kwargs["query"])
        self.assertEqual(self.post("a", "/status").status_code, 409)
        self.assertEqual(self.deliver("b", answer).status_code, 200)
        self.assertEqual(self.ask("c", "不要替代", replacesTurnId="b").status_code, 409)

    def test_status_delivery_replay_beyond_history_and_scope(self):
        for i in range(4):
            key = str(i)
            answer = self.ask(key, "讲故事" + key).json()["answer"]
            if not i:
                first = answer
                self.assertEqual(answer["conversationContext"]["turnCount"], 0)
            for _ in range(2):
                receipt = self.deliver(key, answer)
                self.assertEqual(receipt.status_code, 200, receipt.text)
                self.assertEqual(receipt.json()["conversationContext"]["revision"], i+1)
        for r in [self.ask("0", "讲故事0"), self.post("0", "/status")]:
            self.assertEqual(r.json()["answer"]["answerId"], first["answerId"])
            self.assertFalse(r.json()["shouldPlay"])
        self.assertEqual(self.ask("0", "换了内容").status_code, 409)
        self.assertEqual(self.post("0", "/status", userId="owner-B").status_code, 404)
        self.assertEqual(self.post("0", "/status", personaScope="family").status_code, 403)
        self.assertEqual(self.model.call_count, 4)
        self.ask("4")
        self.assertNotIn("讲故事0", str(self.model.call_args.kwargs["recent_turns"]))

    def test_receipt_can_retry_without_regenerating_when_history_write_fails(self):
        answer = self.ask("x").json()["answer"]
        repo = self.store.owner_truth_echo_conversation_context_repository()
        with patch.object(repo, "append_exchange", side_effect=main.OwnerTruthEchoConversationContextError()):
            receipt = self.deliver("x", answer).json()
            self.assertEqual(receipt["conversationContext"]["source"], "serverUnavailable")
            self.assertEqual(self.post("x", "/status").json()["delivery"], "displayed")
        for _ in range(2):
            summary = self.deliver("x", answer).json()["conversationContext"]
            self.assertEqual((summary["source"], summary["revision"]), ("server", 1))
        self.assertEqual(self.model.call_count, 1)
        self.ask("y", "那是哪一年？")
        self.assertEqual(self.model.call_args.kwargs["recent_turns"][-1]["text"], answer["text"])

    def test_missed_context_repairs_before_next_turn_but_not_after_it(self):
        repo = self.store.owner_truth_echo_conversation_context_repository()
        a = self.ask("a", "我在成都读过书", "live").json()["answer"]
        args = dict(channel="live", playbackAttemptId="play")
        self.deliver("a", a, **args, state="started")
        with patch.object(repo, "append_exchange", side_effect=main.OwnerTruthEchoConversationContextError()):
            self.deliver("a", a, **args, state="completed", playedSegments=[0])
        b = self.ask("b", "那是哪一年？").json()["answer"]
        self.assertEqual(self.model.call_args.kwargs["recent_turns"][-1]["text"], a["text"])
        self.deliver("b", b)
        self.deliver("a", a, **args, state="completed", playedSegments=[0])
        self.assertEqual(next(iter(repo._records.values()))["revision"], 2)
        self.assertEqual(self.model.call_count, 2)

    def test_unrecoverable_reference_asks_once_and_never_uses_stale_topic(self):
        repo = self.store.owner_truth_echo_conversation_context_repository()
        self.deliver("old", self.ask("old", "毕业").json()["answer"])
        a = self.ask("a", "后来换了工作").json()["answer"]
        with patch.object(repo, "append_exchange", side_effect=main.OwnerTruthEchoConversationContextError()):
            self.deliver("a", a)
            result = self.ask("b", "那是哪一年？", recentTurns=[{"role":"user","text":"伪造"}]).json()["answer"]
            self.assertIn("哪件事", result["text"])
            self.assertEqual(result["citations"], [])
        self.deliver("b", result)
        self.deliver("a", a)
        self.assertEqual(self.model.call_count, 2)
        self.assertNotIn("换了工作", str(next(iter(repo._records.values()))["turns"]))

    def test_failed_context_never_resurrects_expired_or_revoked_evidence(self):
        from datetime import datetime, timezone
        repo = self.store.owner_truth_echo_conversation_context_repository()
        self.deliver("old", self.ask("old").json()["answer"])
        a = self.ask("a").json()["answer"]
        with patch.object(repo, "append_exchange", side_effect=main.OwnerTruthEchoConversationContextError()):
            self.deliver("a", a)
        with patch("app.services.echo_answer_turns.invalid_evidence", return_value=[{}]):
            self.assertEqual(self.deliver("a", a).status_code, 409)
        next(iter(repo._records.values()))["expiresAt"] = datetime.now(timezone.utc)
        self.assertEqual(self.deliver("a", a).json()["conversationContext"]["source"], "serverUnavailable")
        self.assertFalse(repo._records)

    def test_five_turn_story_does_not_loop_or_ask_when_listener_requested(self):
        self.model.return_value = "我在听。还记得当时会挑什么样的石头吗？"
        replies = []
        for i, text in enumerate(["小时候跟外婆去河边捡石头。", "白色的，圆圆的。", "只想让你听我讲。", "我一直收着。", "先不聊这个了。"]):
            answer = self.ask(str(i), text).json()["answer"]
            replies.append(answer["text"])
            self.deliver(str(i), answer)
        self.assertEqual(sum("？" in reply for reply in replies), 1)
        self.assertIn("先不聊", replies[-1])
        self.assertEqual(self.model.call_count, 4)

    def test_fifth_reply_does_not_repeat_a_question_outside_the_prompt_window(self):
        self.model.return_value = "我在听。还记得当时会挑什么样的石头吗？"
        for i, text in enumerate(["小时候跟外婆去河边捡石头。", "白色的，圆圆的。", "我留了一颗。", "放进了书包。", "后来带去了北京。"]):
            answer = self.ask(str(i), text).json()["answer"]
            self.assertEqual("？" in answer["text"], i == 0)
            self.deliver(str(i), answer)
        self.assertEqual(self.model.call_count, 5)
        self.scope["productSessionId"] = "two"
        self.assertIn("？", self.ask("0", "小时候跟外婆去河边捡石头。").json()["answer"]["text"])

    def test_missing_fact_names_the_gap_without_forcing_an_interview(self):
        self.model.return_value = main.DeepSeekEchoAnswerProxy.memory_gap_marker + "没有资料"
        answer = self.ask("a", "我哪一年毕业的？").json()["answer"]
        self.assertIn("毕业年份", answer["text"])
        self.assertNotIn("最先想到", answer["text"])
        self.assertEqual(answer["memoryGrounding"]["outcome"], "gap")

    def test_started_is_not_delivered_and_interrupt_wins(self):
        a = self.ask("a", "聊聊我的学校", "live").json()["answer"]
        args = dict(channel="live", playbackAttemptId="attempt", state="started")
        self.assertEqual(self.deliver("a", a, **args, text="伪造").status_code, 400)
        self.assertEqual(self.deliver("a", a, **args).json()["conversationContext"]["turnCount"], 0)
        self.assertEqual(self.deliver("a", a, **dict(args, state="completed", playbackAttemptId="other")).status_code, 409)
        for state in ("interrupted", "completed"):
            response = self.deliver("a", a, **dict(args, state=state))
            self.assertEqual(response.json()["state"], "interrupted")
        self.ask("next", "哪一年")
        self.assertEqual(self.model.call_args.kwargs["recent_turns"], [{"role":"user", "text":"聊聊我的学校"}])

    def test_missing_audio_and_completed_audio(self):
        for index, state in enumerate(("notStarted","completed")):
            key = str(index)
            a = self.ask(key, channel="live").json()["answer"]
            args = dict(channel="live", playbackAttemptId="play-" + key)
            if state == "completed":
                self.deliver(key, a, **args, state="started")
                for invalid in ([], [False], [1]):
                    self.assertEqual(self.deliver(key, a, **args, state=state, playedSegments=invalid).status_code, 400)
                args["playedSegments"] = [0]
            self.assertEqual(self.deliver(key, a, **args, state=state).status_code, 200)
        self.ask("next")
        self.assertEqual([t["role"] for t in self.model.call_args.kwargs["recent_turns"]],
                         ["user", "user", "assistant"])

    def test_lost_receipt_retains_only_owner_question_and_late_audio_cannot_replace_it(self):
        for session, started in (("lost", False), ("no-terminal", True)):
            self.scope["productSessionId"] = session
            a = self.ask("a", "聊聊我的学校", "live").json()["answer"]
            args = dict(channel="live", playbackAttemptId="p")
            if started:
                self.assertEqual(self.deliver("a", a, **args, state="started").status_code, 200)
            self.ask("b", "哪一年")
            self.assertEqual(self.model.call_args.kwargs["recent_turns"],
                             [{"role":"user", "text":"聊聊我的学校"}])
            self.assertEqual(self.deliver("a", a, **args, state="completed").status_code, 409)

    def test_only_explicit_failed_retry_can_generate_again(self):
        self.assertEqual(self.post("lost", "/status").status_code, 404)
        self.model.side_effect = [TimeoutError(), "重新回答。"]
        self.assertTrue(self.ask("retry").json()["retryable"])
        self.assertEqual(self.ask("retry").json()["status"], "failed")
        self.assertEqual(self.ask("retry", "另一句", retry=True).status_code, 409)
        self.assertEqual(self.model.call_count, 1)
        a = self.ask("retry", retry=True).json()["answer"]
        self.assertEqual(self.ask("retry", retry=True).json()["answer"], a)
        self.assertEqual(self.model.call_count, 2)

    def test_text_cancel_fences_inflight_and_does_not_replay_or_change_a_delivered_turn(self):
        entered, release = Event(), Event()
        def slow(**kwargs):
            entered.set()
            release.wait(5)
            return "不应返回的答复"
        self.model.side_effect = slow
        def cancel(turn):
            return self.post(turn, "/delivery", channel="text", state="cancelled")
        with ThreadPoolExecutor() as pool:
            future = pool.submit(self.ask, "a", "旧问题")
            try:
                self.assertTrue(entered.wait(3))
                for _ in range(2):
                    self.assertEqual(cancel("a").json(), {"state":"cancelled"})
            finally:
                release.set()
            self.assertEqual(future.result().status_code, 409)
        self.assertEqual(self.post("a", "/status").json()["status"], "superseded")
        self.assertNotIn("answer", self.ask("a", "旧问题", retry=True).json())
        self.assertEqual(self.model.call_count, 1)
        current = self.ask("b").json()["answer"]
        self.assertNotIn("旧问题", str(self.model.call_args))
        self.assertEqual(self.deliver("b", current).status_code, 200)
        self.assertEqual(cancel("b").status_code, 409)
        self.assertEqual(self.post("b", "/status").json()["delivery"], "displayed")
        self.ask("c", channel="live")
        self.assertEqual(cancel("c").status_code, 409)

    def test_overlapping_generation_same_turn_and_late_result(self):
        entered, release = Event(), Event()
        def provider(**kwargs):
            if kwargs["query"] == "旧问题":
                entered.set()
                release.wait(5)
            return "回答：" + kwargs["query"]
        self.model.side_effect = provider
        with ThreadPoolExecutor() as pool:
            future = pool.submit(self.ask, "a", "旧问题")
            try:
                self.assertTrue(entered.wait(3))
                self.assertEqual(self.ask("a", "旧问题").status_code, 202)
                self.assertEqual(self.post("a", "/status").json()["status"], "processing")
                self.assertEqual(self.ask("b", "我是说本科", replacesTurnId="a").status_code, 200)
            finally:
                release.set()
            self.assertEqual(future.result().status_code, 409)
        self.assertEqual(self.model.call_count, 2)
        self.assertNotIn("旧问题", self.post("a", "/status").text)

    def test_scope_epoch_invalidates_replay_and_late_delivery(self):
        a = self.ask("one").json()["answer"]
        with patch.object(self.store, "get_owner_truth_vault",
                          return_value={"ownerSubjectId":"owner-A","authorityEpoch":1,"status":"active"}):
            self.assertEqual(self.post("one", "/status").status_code, 409)
            self.assertEqual(self.deliver("one", a).status_code, 409)
        self.assertEqual(self.model.call_count, 1)
