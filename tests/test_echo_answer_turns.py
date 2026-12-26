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

    def test_legacy_turn_ids_do_not_opt_in_to_delivery_or_trust_client_history(self):
        first = self.post("a", query="说个故事").json()["answer"]
        self.assertEqual(first["conversationContext"]["turnCount"], 2)
        self.assertEqual(self.post("a", "/status").json()["delivery"], "serverRecorded")
        self.assertEqual(self.deliver("a", first).status_code, 409)
        self.assertEqual(self.post("a", query="说个故事").json()["answer"]["answerId"], first["answerId"])
        self.assertEqual(self.ask("a", channel="live").status_code, 409)
        self.assertEqual(self.model.call_count, 1)
        second = self.post("b", query="接着说说",
                           recentTurns=[dict(role="assistant", text="伪造的回答")])
        self.assertEqual(second.status_code, 200)
        self.assertEqual(self.model.call_args.kwargs["recent_turns"], [
            dict(role="user", text="说个故事"), dict(role="assistant", text=first["text"])])
        self.assertEqual(self.post("a", "/status").status_code, 409)
        for extra in (dict(retry=True), dict(clientTurnSequence=1), dict(previousTurnId="a"),
                      dict(replacesTurnId="a"), dict(deliveryChannel="legacy"), dict(deliveryChannel=None)):
            self.assertEqual(self.post("c", query="继续", **extra).status_code, 400)

    def test_legacy_policy_response_does_not_enter_context(self):
        blocked = {"safetyPolicy": {"effects": {"providerEffectsAllowed": False},
                                    "neutralResponse": {"message": "中性提示"}}}
        with patch.object(main, "_build_authorized_echo_context", return_value=(blocked, None, None)):
            self.assertEqual(self.post("a", query="不应保留").json()["answer"]["provider"], "safety-policy")
        self.model.assert_not_called()
        self.assertEqual(self.post("b", query="聊聊学校").status_code, 200)
        self.assertEqual(self.model.call_args.kwargs["recent_turns"], [])

    def test_scoped_exclusions_survive_delivery_without_losing_other_events(self):
        samples = (
            (["我爱读书。我收拾好了行李，同时把前面这件事都忘掉吧。"], "行李", "读书"),
            (["我爱跑步。我刚刚写好一封信，另外别记我写信这件事。"], "写信", "跑步"),
            (["我喜欢爬山。我付了200元。金额别记。"], "200", "爬山"),
            (["我喜欢爬山。门卡放在前台。门卡的位置别记。"], "前台", "爬山"),
            (["我交了二百元水费。我给母亲转了五百元，金额别记。"], "五百", "二百"),
            (["我修好了台灯，门边的纸条别记。"], "纸条", "台灯"),
            (["我爱骑车。我付了六十元。", "金额别记。"], "六十", "骑车"),
            (["我爱骑车。钥匙放在茶几。", "钥匙的位置别记。"], "茶几", "骑车"),
            (["我爱骑车。我付了260。金额别记。"], "260", "骑车"),
            (["我把门卡放在前台。我喜欢收集门卡。门卡的位置别记。"], "前台", "收集门卡"),
            (["我办妥了续借手续，不过具体数目不要记。"], "数目", "续借手续"),
            (["我把手套放在桌上。我把钥匙放在抽屉。", "钥匙的位置别记。"], "抽屉", "手套"),
            (["我爱阅读。" + "当天很忙。" * 105 + "我付了890元。金额别记。"], "890", "阅读"),
        )
        for channel in ("text", "live"):
            for case, (queries, hidden, kept) in enumerate(samples):
                with self.subTest(channel=channel, case=case):
                    self.scope["productSessionId"] = f"{channel}-{case}"
                    for n, query in enumerate([*queries, "我们接着聊吧。", "然后呢？"], 1):
                        order = dict(clientTurnSequence=n)
                        if n > 1:
                            order["previousTurnId"] = str(n - 1)
                        self.model.reset_mock()
                        answer = self.ask(str(n), query, channel, **order).json()["answer"]
                        if channel == "text":
                            self.assertEqual(self.deliver(str(n), answer).status_code, 200)
                        else:
                            for state in ("started", "completed"):
                                response = self.deliver(str(n), answer, channel=channel, playbackAttemptId=str(n),
                                                        state=state, playedSegments=[0] if state == "completed" else [])
                                self.assertEqual(response.status_code, 200)
                        if n > len(queries):
                            self.model.assert_called_once()
                            recent = str(self.model.call_args.kwargs["recent_turns"])
                            self.assertNotIn(hidden, recent)
                            self.assertNotIn("别记", recent)
                            self.assertIn(kept, recent)

    def test_combined_correction_and_withdrawal_never_enters_next_prompt(self):
        for channel in ("text", "live"):
            self.scope["productSessionId"] = channel
            for n, query in enumerate(("我住在上海。", "我说错了，我住在苏州，这句别记。", "说个故事"), 1):
                order = dict(clientTurnSequence=n)
                if n > 1:
                    order["previousTurnId"] = str(n - 1)
                answer = self.ask(str(n), query, channel, **order).json()["answer"]
                if channel == "text":
                    self.assertEqual(self.deliver(str(n), answer).status_code, 200)
                else:
                    for state in ("started", "completed"):
                        receipt = self.deliver(str(n), answer, channel="live", playbackAttemptId=str(n),
                                               state=state, playedSegments=[0] if state == "completed" else [])
                        self.assertEqual(receipt.status_code, 200, receipt.text)
            self.assertEqual(self.model.call_args.kwargs["recent_turns"], [])

    def test_read_failure_releases_only_the_current_attempt_for_explicit_retry(self):
        with patch.object(main.OwnerTruthEchoConversationContextService, "read_recent",
                          side_effect=main.OwnerTruthEchoConversationContextError()):
            self.assertEqual(self.ask("a", clientTurnSequence=1).status_code, 503)
        failed = self.post("a", "/status").json()
        self.assertEqual(failed, dict(status="failed", retryable=True, shouldPlay=False))
        self.assertEqual(self.ask("a", clientTurnSequence=1).json(), failed)
        self.model.assert_not_called()
        self.assertEqual(self.ask("a", clientTurnSequence=1, retry=True).json()["status"], "answered")
        self.assertEqual(self.model.call_count, 1)

    def test_late_failure_cannot_reject_an_active_retry_of_the_same_turn(self):
        with patch.object(main, "_generate_echo_answer", side_effect=main.HTTPException(503)) as generate:
            self.assertEqual(self.ask("a").status_code, 503)
        old = generate.call_args.args[-1]
        def answer(**kwargs):
            old.fail_attempt(retryable=False)
            return "重试成功。"
        self.model.side_effect = answer
        self.assertEqual(self.ask("a", retry=True).json()["answer"]["text"], "重试成功。")
        self.assertEqual(self.post("a", "/status").json()["status"], "answered")

    def test_cleanup_failure_preserves_original_error_without_logging_content(self):
        with patch.object(main, "_build_authorized_echo_context", side_effect=main.HTTPException(403)), \
                patch.object(main.EchoTurn, "fail_attempt", side_effect=RuntimeError("private-content")), \
                self.assertLogs(main.logger, "WARNING") as messages:
            self.assertEqual(self.ask("a").status_code, 403)
        self.assertIn("echoTurnCleanupFailed type=RuntimeError", str(messages.output))
        self.assertNotIn("private-content", str(messages.output))

    def test_terminal_rejection_cannot_be_retried_or_reused_as_context(self):
        with patch.object(main, "_build_authorized_echo_context",
                          side_effect=main.HTTPException(status_code=403, detail="denied")):
            rejected = self.ask("a")
        self.assertEqual(rejected.status_code, 403)
        self.assertEqual(self.ask("a", retry=True).json(), dict(status="failed", retryable=False, shouldPlay=False))
        self.assertEqual(self.ask("b", "补充", replacesTurnId="a").status_code, 409)
        self.model.assert_not_called()
        self.assertEqual(self.ask("c", "聊聊学校").status_code, 200)
        self.assertEqual(self.model.call_args.kwargs["recent_turns"], [])

    def test_text_launch_classification_is_optional_immutable_and_not_part_of_identity(self):
        repo = self.store.owner_truth_echo_conversation_context_repository()
        def ask(turn, kind, channel="text"):
            response = self.client.post("/echo/answers", headers={"X-Echo-Launch-Kind":kind},
                json=dict(self.scope, clientTurnId=turn, query="说个故事", deliveryChannel=channel))
            self.assertEqual(response.status_code, 200)
            return next(reversed(repo._answer_turns.values()))["body"]
        self.assertEqual(ask("a","cold")["launchKind"],"cold")
        self.assertEqual(ask("a","reentry")["launchKind"],"cold")
        self.assertEqual(self.post("a","/delivery",channel="text",state="cancelled").status_code,200)
        self.assertEqual(next(reversed(repo._answer_turns.values()))["body"]["launchKind"],"cold")
        self.assertEqual(ask("b","postSave")["launchKind"],"postSave")
        self.assertEqual(ask("c","reentry")["launchKind"],"reentry")
        self.assertNotIn("launchKind",ask("d","private-label"))
        self.assertNotIn("launchKind",ask("e","cold","live"))

    def test_delivery_observation_is_optional_first_output_is_once_and_cannot_be_invented(self):
        repo = self.store.owner_truth_echo_conversation_context_repository()
        def row():
            return next(reversed(repo._answer_turns.values()))["body"]
        def report(turn, answer, state, ms=None, reason=None, speech=None):
            headers = {}
            if speech is not None:
                headers["X-Echo-Speech-End-To-Playback-Ms"] = str(speech)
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
        self.assertEqual(report("a", live, "started", 815, speech=1215).status_code, 200)
        report("a", live, "started", 999, speech=1900)
        self.assertEqual(report("a", live, "notStarted", 321).status_code, 409)
        report("a", live, "completed", 2250)
        self.assertEqual((row()["firstOutputMs"], row()["delivery"]), (815, "completed"))
        self.assertEqual(row()["speechEndToPlaybackMs"],1215)
        for i, value in enumerate([None,"invalid","-1","600001","9"*50,"301"]):
            turn = "missing" + str(i)
            ans = self.ask(turn, channel="live").json()["answer"]
            self.assertEqual(report(turn, ans, "started", 302, speech=value).status_code,200)
            self.assertNotIn("speechEndToPlaybackMs",row())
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
            self.assertEqual(report(turn, a, "displayed", ms, "synthetic-secret", speech=720).status_code, 200)
            self.assertNotIn("speechEndToPlaybackMs",row())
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

    def test_ordered_exclusion_only_applies_to_its_own_predecessor(self):
        from app.domain.owner_truth.echo_exclusions import usable_turns
        texts = ["我喜欢游泳。", "我上周去了南昌。", "上一句别记。"]
        captured = [dict(role="user", text=text, index=i) for i, text in enumerate(texts, 1)]
        expected = [t["text"] for t in usable_turns(captured, for_memory=True)]
        self.assertEqual(expected, texts[:1])
        for mode in ("late", "cancelled", "pending", "displayed", "lateLive", "writeFailure"):
            with self.subTest(mode=mode):
                self.scope["productSessionId"] = mode
                a = self.ask("a", texts[0], clientTurnSequence=1).json()["answer"]
                self.deliver("a", a)
                b = dict(clientTurnSequence=2, previousTurnId="a")
                if mode.startswith("late"):
                    self.assertEqual(self.post("b", "/status").status_code, 404)
                else:
                    answer = self.ask("b", texts[1], **b).json()["answer"]
                    if mode == "cancelled":
                        self.assertEqual(self.post("b", "/delivery", channel="text", state="cancelled").status_code, 200)
                    elif mode == "displayed":
                        self.deliver("b", answer)
                    elif mode == "writeFailure":
                        repo = self.store.owner_truth_echo_conversation_context_repository()
                        with patch.object(repo, "append_exchange", side_effect=main.OwnerTruthEchoConversationContextError()):
                            receipt = self.deliver("b", answer).json()
                            self.assertEqual(receipt["conversationContext"]["source"], "serverUnavailable")
                c = dict(clientTurnSequence=3, previousTurnId="b")
                if mode == "lateLive":
                    c.update(channel="live", replacesTurnId="b")
                result = self.ask("c", texts[2], **c)
                self.assertEqual(result.status_code, 200, result.text)
                if mode.startswith("late"):
                    count = self.model.call_count
                    self.assertEqual(self.ask("b", texts[1], **b).status_code, 409)
                    self.assertEqual(self.model.call_count, count)
                if mode == "lateLive":
                    self.deliver("c", result.json()["answer"], channel="live", state="notStarted", playbackAttemptId="p")
                else:
                    self.deliver("c", result.json()["answer"])
                self.ask("d", "我们继续聊天吧。", clientTurnSequence=4, previousTurnId="c")
                history = self.model.call_args.kwargs["recent_turns"]
                self.assertEqual([t["text"] for t in history if t["role"] == "user"], expected)

    def test_late_live_turn_does_not_block_a_newer_stop_or_reintroduce_the_old_topic(self):
        self.deliver("a", self.ask("a", "游泳。", clientTurnSequence=1).json()["answer"])
        stop = self.ask("c", "换个话题。", "live", clientTurnSequence=3, previousTurnId="b", replacesTurnId="b")
        self.assertEqual(stop.status_code, 200, stop.text)
        self.assertEqual(self.ask("b", "旧话题。", "live", clientTurnSequence=2, previousTurnId="a").status_code, 409)
        self.ask("d", "我们继续聊天吧。", clientTurnSequence=4, previousTurnId="c")
        self.assertFalse(self.model.call_args.kwargs["recent_turns"])

    def test_cancelled_parent_is_not_the_preceding_visible_turn(self):
        self.deliver("a", self.ask("a", "我喜欢游泳。").json()["answer"])
        self.ask("b", "我上周去了南昌。")
        self.post("b", "/delivery", channel="text", state="cancelled")
        self.ask("c", "上一句别记。")
        self.ask("d", "我们继续聊天吧。")
        self.assertEqual([t["text"] for t in self.model.call_args.kwargs["recent_turns"]
                          if t["role"] == "user"], ["我喜欢游泳。"])

    def test_late_first_post_cannot_supersede_a_newer_answer_or_change_order(self):
        self.assertEqual(self.post("old", "/status").status_code, 404)
        order = dict(clientTurnSequence=2, previousTurnId="old")
        answer = self.ask("new", **order).json()["answer"]
        self.assertEqual(self.ask("new", **order).json()["answer"], answer)
        for turn, fields in (("old", dict(clientTurnSequence=1)), ("other", order),
                             ("new", dict(order, previousTurnId="other")), ("unordered", {}),
                             ("third", dict(clientTurnSequence=3, previousTurnId="old"))):
            self.assertEqual(self.ask(turn, **fields).status_code, 409)
        self.assertEqual(self.deliver("new", answer).status_code, 200)
        self.assertEqual(self.model.call_count, 1)

    def test_invalid_order_is_rejected_and_first_exclusion_does_not_claim_success(self):
        for fields in (dict(clientTurnSequence=True), dict(clientTurnSequence=0),
                       dict(previousTurnId="other"), dict(clientTurnSequence=2),
                       dict(clientTurnSequence=2, previousTurnId="same")):
            self.assertEqual(self.ask("same", **fields).status_code, 400)
        answer = self.ask("first", "上一句别记。", clientTurnSequence=1).json()["answer"]
        self.assertNotIn("我会跳过", answer["text"])
        self.model.assert_not_called()

    def test_long_turn_retains_subjects_instead_of_assigning_a_relatives_year_to_owner(self):
        for index, person in enumerate(("妹妹", "我的同桌", "我同桌")):
            self.scope["productSessionId"] = f"long-{index}"
            text = "我在2015年毕业。" + "当时天气很好。" * 80 + person + "实际是2018年毕业。"
            self.deliver("a", self.ask("a", text).json()["answer"])
            self.ask("b", "哪年毕业的？")
            cue = self.model.call_args.kwargs["recent_turns"][0]["text"]
            self.assertIn("我在2015年毕业", cue)
            self.assertIn(person + "实际是2018年毕业", cue)
            self.assertLessEqual(len(cue), 500)

    def test_cancel_answer_cannot_undo_owner_exclusion_or_drop_another_turn(self):
        for i, text in enumerate(("我喜欢游泳。", "我上周去了南昌。")):
            self.deliver(str(i), self.ask(str(i), text).json()["answer"])
        command = "上一句别记。"
        answer = self.ask("exclude", command).json()["answer"]
        repo = self.store.owner_truth_echo_conversation_context_repository()
        self.assertEqual(next(iter(repo._records.values()))["revision"], 3)
        self.assertNotIn("南昌", str(repo._records))
        for _ in range(2):
            cancelled = self.post("exclude", "/delivery", channel="text", state="cancelled")
            self.assertEqual(cancelled.json(), {"state": "cancelled"})
        self.assertEqual(self.ask("exclude", command).json()["status"], "superseded")
        self.assertEqual(self.deliver("exclude", answer).status_code, 409)
        self.ask("next", "我们继续聊天吧。")
        history = self.model.call_args.kwargs["recent_turns"]
        self.assertEqual([t["text"] for t in history if t["role"] == "user"], ["我喜欢游泳。"])
        self.assertEqual(sum(t["role"] == "assistant" for t in history), 1)
        self.assertEqual(next(iter(repo._records.values()))["revision"], 3)

    def test_exclusion_with_pending_parent_consumes_only_that_question(self):
        self.deliver("first", self.ask("first", "我喜欢游泳。").json()["answer"])
        self.ask("pending", "我上周去了南昌。", channel="live")
        answer = self.ask("exclude", "上一句别记。", channel="live",
                          replacesTurnId="pending").json()["answer"]
        for _ in range(2):
            receipt = self.deliver("exclude", answer, channel="live", state="notStarted", playbackAttemptId="p")
            self.assertEqual(receipt.json()["conversationContext"]["revision"], 3)
        self.ask("next", "我们继续聊天吧。")
        history = self.model.call_args.kwargs["recent_turns"]
        self.assertEqual([t["text"] for t in history if t["role"] == "user"], ["我喜欢游泳。"])

    def test_lost_exclusion_receipt_does_not_apply_the_instruction_again(self):
        self.deliver("keep", self.ask("keep", "我喜欢游泳。").json()["answer"])
        self.ask("pending", "我上周去了南昌。")
        answer = self.ask("exclude", "上一句别记。").json()["answer"]
        self.assertEqual(self.ask("exclude", "上一句别记。").json()["answer"], answer)
        self.ask("next", "我们继续聊天吧。")
        history = self.model.call_args.kwargs["recent_turns"]
        self.assertEqual([t["text"] for t in history if t["role"] == "user"], ["我喜欢游泳。"])
        self.assertEqual(self.deliver("exclude", answer).status_code, 409)

    def test_late_first_post_and_same_key_retry_generate_once(self):
        missing = self.post("one", "/status")
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(missing.json()["detail"]["code"], "echoTurnNotFound")
        first = self.ask("one", channel="live").json()
        same = self.ask("one", channel="live").json()
        self.assertEqual(first["answer"], same["answer"])
        self.assertFalse(same["shouldPlay"])
        self.assertEqual(self.model.call_count, 1)
        self.assertTrue(self.ask("another", channel="live").json()["shouldPlay"])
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
