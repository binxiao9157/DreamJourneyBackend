from copy import deepcopy
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import unittest
from app.services.owner_truth_live_recovery import (
    LiveRecoveryConflict, RecoveryPolicy, enroll, transition, progress,
)

class LiveRecoveryTests(unittest.TestCase):
    def test_snapshot_envelope_counts_newlines_and_binds_every_segment(self):
        from app.services.owner_truth_live_recovery import snapshot_envelope
        def turn(i, text, role="user"):
            return dict(index=i, role=role, text=text, contentHash=sha256(text.encode()).hexdigest())
        metadata = {"snapshotId":"s", "snapshotRevision":3, "snapshotHash":"a"*64}
        turns = [turn(i+1, "原"*20000) for i in range(4)]
        for size in (19995,19996,19997):
            text, data = snapshot_envelope(turns+[turn(5,"尾"*size)], metadata)
            self.assertEqual("liveSegments" in data, size > 19996)
            if size <= 19996:
                self.assertEqual(len(text), 80004+size)
        long = [turn(i+1, "人"*500) for i in range(199)] + [turn(200,"末"*490+"更正为2017年毕业。")]
        text, data = snapshot_envelope(long, metadata)
        self.assertNotIn("末", str(data))
        self.assertEqual(data["liveSegments"][-1]["last"], 200)
        self.assertEqual(sum(s["count"] for s in data["liveSegments"]), 200)
        self.assertEqual(snapshot_envelope(long, metadata), (text, data))
        other = snapshot_envelope(long[:-1]+[turn(200,"末"*490+"更正为2019年毕业。")], metadata)[1]
        self.assertEqual(data["liveSegments"][0], other["liveSegments"][0])
        self.assertNotEqual(data["liveSegments"][-1], other["liveSegments"][-1])
        assistants = [turn(i, "字"*20000, "assistant") for i in range(2,11)]
        self.assertNotIn("liveSegments", snapshot_envelope(turns[:1]+assistants, metadata)[1])
        self.assertIn("liveSegments", snapshot_envelope(turns[:1]+assistants+[turn(11,"字","assistant")], metadata)[1])
        with self.assertRaises(LiveRecoveryConflict):
            snapshot_envelope([turn(1, "原"*20001)], metadata)

    def setUp(self):
        self.now = datetime(2026,9,29,tzinfo=timezone.utc)
        self.record = enroll(session_id='session',owner_id='owner',vault_id='vault',
                             generation=1,authority_epoch=0,now=self.now)

    def apply(self, action, seconds=0, **payload):
        self.record = transition(self.record,action=action,generation=1,
                                 now=self.now+timedelta(seconds=seconds),payload=payload)
        return self.record

    def receipt(self, seq, seconds=0, text='same text', **extra):
        return self.apply('receipt',seconds,sequence=seq,messageId=f'm{seq}',commandId=f'c{seq}',
                          contentHash=sha256(text.encode()).hexdigest(),role='owner',**extra)

    def test_named_schedule_correction_is_not_a_previous_turn_withdrawal(self):
        from app.services.owner_truth_live_memory_support import live_support_turns

        texts = {1: "我把合唱排练登记为周一活动。", 3: "我给同学寄了照片。",
                 5: "我说错了，合唱排练是周五活动。"}
        for i in (1, 5, 3):
            self.receipt(i, text=texts[i], ownerText=texts[i])
        before = deepcopy(self.record)
        self.receipt(5, text=texts[5], ownerText=texts[5])
        self.assertEqual(self.record, before)
        self.assertNotIn("3", self.record.get("excludedTurns", {}))
        self.assertNotIn("合唱排练", str(self.record))
        turns = [dict(index=i, role="user", text=t) for i, t in texts.items()]
        self.assertEqual(live_support_turns(turns), turns)
        self.assertEqual(live_support_turns(turns[1:]), turns[1:])

    def test_comma_only_preserves_an_independent_event_not_a_refused_attribute(self):
        from app.domain.owner_truth.echo_exclusions import owner_instruction

        self.assertEqual(owner_instruction("我做了一个风车，橱柜里的照片别记。"), ("exclude", "我做了一个风车"))
        for text in ("我给朋友转了五十元，具体金额别记。", "我把照片放在橱柜里，照片的位置别记。",
                     "我在周一，周二的时间别记。", "我做了一个风车，这句别记。"):
            self.assertEqual(owner_instruction(text), ("exclude", ""))
        self.assertIsNone(owner_instruction("他说“我做了一个风车，橱柜里的照片别记。”")[0])

    def test_only_a_bound_in_sentence_refusal_excludes_the_current_fact(self):
        from app.domain.owner_truth.echo_exclusions import owner_instruction
        from app.services.owner_truth_live_memory_support import live_support_turns
        for text in ("我今天准备好了行李，同时把前面这件事都忘掉吧。",
                     "我刚刚写好一封信，另外别记我写信这件事。",
                     "我写好了一封信，别记我写信这件事。",
                     "我昨天画了一张画，请不要记我画画这件事。",
                     "我寄出了包裹，把刚才这件事忘掉。"):
            with self.subTest(text=text):
                self.assertEqual(owner_instruction(text), ("exclude", ""))
                previous = dict(index=1, role="user", text="我在学琴。")
                current = dict(index=3, role="user", text="我修好了水壶。" + text)
                self.assertEqual(live_support_turns([previous, current]),
                                 [previous, {**current, "text": "我修好了水壶。"}])
        for text in ("我写了一封信，别记我画画这件事。", "我说“把刚才这件事忘掉。”",
                     "我如果寄出了包裹，把刚才这件事忘掉。", "他寄出了包裹，把刚才这件事忘掉。",
                     "我昨天写好一封信，别记我写信这件事吗？", "我没写信，别记我写信这件事。",
                     "我哥寄出了包裹，把刚才这件事忘掉。", "我以为寄出了包裹，把刚才这件事忘掉。"):
            with self.subTest(text=text):
                self.assertEqual(owner_instruction(text), (None, text))

    def test_publication_checks_quoted_owner_against_the_same_message_only(self):
        from app.services.owner_truth_live_memory_support import truncated_other_speech

        for source, claim in (("姐姐说：“我把篮子放在了窗台。”", "我把篮子放在了窗台。"),
                              ("同事说：「我修好了电脑。」", "我修好了电脑。")):
            content = dict(memoryKind="experience", summary=claim)
            ref = dict(turnIndex=3, start=0, end=len(source)-1, text=source[:-1])
            with self.subTest(source=source):
                self.assertTrue(truncated_other_speech(content, [ref], {3: source}))
                self.assertFalse(truncated_other_speech(content, [ref], {1: source}))
                self.assertFalse(truncated_other_speech(content, [ref, ref], {3: source}))
                self.assertFalse(truncated_other_speech(content, [ref], {3: source + claim}))
                self.assertFalse(truncated_other_speech(dict(content, summary=source), [ref], {3: source}))
                own = "我说：“" + claim + "”"
                self.assertFalse(truncated_other_speech(content, [dict(ref, text=own[:-1], end=len(own)-1)], {3: own}))

    def test_named_revision_cannot_suppress_siblings_or_speak_for_another_owner(self):
        from app.services.owner_truth_live_memory_support import named_revision
        edit = named_revision("我说错了，合唱排练是星期五。")
        old = "我把合唱排练登记为周二活动。"
        evidence = [dict(turnIndex=1, text=old)]
        def blocked(summary, refs=evidence):
            return edit.blocks(7, dict(memoryKind="experience", summary=summary), refs)
        self.assertTrue(blocked(old))
        self.assertFalse(blocked("我准备了合唱排练的材料。"))
        self.assertFalse(blocked("合唱排练是周五。", evidence+[dict(turnIndex=7, text="我说错了，合唱排练是星期五。")]))
        self.assertFalse(blocked(old, [dict(turnIndex=9, text=old)]))
        for unrelated in ("哥哥把合唱排练登记为周二活动。", "我把去年合唱排练登记为周二活动。",
                          "他说“合唱排练是周二。”", "我把合唱排练的作品装箱。"):
            with self.subTest(unrelated=unrelated):
                self.assertFalse(blocked(unrelated, [dict(turnIndex=1, text=unrelated)]))
        for ambiguous in ("我说错了，上次是周五。", "我说错了，那件事是周五。", "我说错了，他说合唱排练是周五。",
                          "我说错了，合唱排练是周五，这句别记。", "他说我撤回合唱排练的记忆。"):
            self.assertIsNone(named_revision(ambiguous), ambiguous)

    def test_retraction_does_not_match_a_longer_object_or_a_newer_statement(self):
        from app.services.owner_truth_live_memory_support import named_revision
        edit = named_revision("我撤回书法备用资料的记忆。")
        for text, index, expected in (("我把书法的备用资料装箱。", 1, True),
                                      ("我把书法备用资料夹寄给了老师。", 1, False),
                                      ("我把书法备用资料装箱。", 5, False)):
            with self.subTest(text=text):
                self.assertEqual(edit.blocks(3, dict(memoryKind="experience", summary=text),
                                             [dict(turnIndex=index, text=text)]), expected)

    def test_owner_exclusion_follows_sequence_not_arrival_or_repeated_command(self):
        import json
        from app.domain.owner_truth.echo_exclusions import usable_turns
        texts = {1:"喜欢书法。", 3:"喜欢蓝色。", 5:"上一句别记。", 7:"上一句别记。"}
        for index in (1, 5, 7, 3):
            self.receipt(index, text=texts[index], ownerText=texts[index])
        before = deepcopy(self.record)
        self.receipt(5, text=texts[5], ownerText=texts[5])
        self.assertEqual(self.record, before)
        self.assertNotIn("蓝色", json.dumps(self.record, ensure_ascii=False))
        self.assertEqual(set(self.record["excludedTurns"]), {"3", "5", "7"})
        turns = [dict(index=i, role="user", text=text) for i, text in texts.items()]
        self.assertEqual(usable_turns(turns, for_memory=True), turns[:1])

    def test_scoped_refusal_reaches_support_review_without_reinstating_a_withdrawn_turn(self):
        from app.services.owner_truth_live_memory_support import build_live_memory_evidence_catalog, live_support_turns

        texts = ["我给母亲转了五百元，金额别记。", "我去了南昌。", "上一句别记。"]
        for i in (1, 3, 2):
            self.receipt(i, text=texts[i - 1], ownerText=texts[i - 1])
        self.assertEqual(set(self.record["excludedTurns"]), {"2", "3"})
        self.assertNotIn("1", self.record["ownerEdits"])
        turns = [dict(index=i, role="user", text=t) for i, t in enumerate(texts, 1)]
        self.assertEqual(live_support_turns(turns), turns[:1])
        fragments = build_live_memory_evidence_catalog(turns)
        self.assertEqual([(f["turnIndex"], f["text"]) for f in fragments], [(1, texts[0])])

    def test_correction_with_withdrawal_masks_both_versions_and_respects_quotes(self):
        from app.services.owner_truth_live_memory_support import live_support_turns
        texts = ["我住在上海。", "我说错了，我住在苏州，这句别记。"]
        for i in (2, 1):
            self.receipt(i, text=texts[i - 1], ownerText=texts[i - 1])
        self.assertEqual(set(self.record["excludedTurns"]), {"1", "2"})
        turns = [dict(index=i, role="user", text=t) for i, t in enumerate(texts, 1)]
        self.assertEqual(live_support_turns(turns), [])
        turns[1]["text"] = "我说错了，我喜欢阅读。我住在苏州，这句别记。"
        self.assertEqual(live_support_turns(turns), [dict(turns[1], text="我喜欢阅读。")])
        turns[1]["text"] = "我说错了，老师说“这句别记”。"
        self.assertEqual(live_support_turns(turns), [dict(turns[1], text="老师说“这句别记”。")])

    def test_mixed_owner_exclusion_retains_only_the_identified_fragment(self):
        from app.domain.owner_truth.echo_exclusions import usable_turns
        text = "我很喜欢读书。我住在海边，这句别记。"
        self.receipt(1, text=text, ownerText=text)
        self.assertEqual(self.record["ownerEdits"]["1"]["keep"], [0, 7])
        self.assertEqual(usable_turns([dict(index=1, role="user", text=text)], for_memory=True)[0]["text"],
                         "我很喜欢读书。")
        self.assertNotIn("1", self.record["excludedTurns"])

    def test_stop_discards_only_the_instruction_and_never_treats_a_quote_as_a_command(self):
        from app.domain.owner_truth.echo_exclusions import owner_instruction, owner_edit
        for text in ("我先不聊了。", "这个话题先不聊了。", "我小时候的事先不聊了，换个话题吧。"):
            self.assertEqual(owner_instruction(text), ("stop", ""))
        self.assertEqual(owner_instruction("他跟我说“我先不聊了”。")[0], None)
        self.assertEqual(owner_edit("我说错了，我")["keep"], [5, 6])

    def test_gap_is_not_maximum_sequence(self):
        for seq in (*range(1,63),64): self.receipt(seq)
        self.apply('close',finalSequence=64)
        p=progress(self.record)
        self.assertEqual(p['continuousSequence'],62)
        self.assertEqual(p['missingRanges'],[[63,63]])
        self.receipt(63)
        self.apply('tick')
        self.assertEqual(self.record['snapshots'][0]['missingRanges'],[])

    def test_close_precedes_bodies_and_does_not_reset_deadline(self):
        self.apply('close',finalSequence=4)
        self.apply('close',50,finalSequence=4)
        self.receipt(1,51); self.receipt(2,51)
        self.apply('tick',60)
        snap=self.record['snapshots'][0]
        self.assertEqual(snap['receivedRanges'],[[1,2]])
        self.assertEqual(snap['missingRanges'],[[3,4]])
        self.assertTrue(snap['endPositionKnown'])

    def test_close_after_lease_uses_the_same_cutoff_in_both_scan_orders(self):
        self.receipt(1)
        initial = deepcopy(self.record)
        for first in ("close", "tick"):
            self.record = deepcopy(initial)
            for action in (first, "tick" if first == "close" else "close"):
                self.apply(action, 200, finalSequence=2)
            self.record = deepcopy(self.record)
            self.apply("tick", 201)
            self.assertEqual(self.record["repairDeadline"], (self.now + timedelta(seconds=150)).isoformat())
            self.assertEqual(self.record["snapshots"][-1]["missingRanges"], [[2, 2]])
            self.receipt(2, 202)
            self.assertTrue(progress(self.record)["pendingSnapshot"])
            self.apply("tick", 203)
            complete = deepcopy(self.record["snapshots"])
            self.apply("close", 210, finalSequence=2)
            self.apply("tick", 216)
            self.assertEqual(self.record["snapshots"], complete)
            self.assertEqual(complete[-1]["receivedRanges"], [[1, 2]])
            self.assertFalse(progress(self.record)["pendingSnapshot"])

    def test_no_manifest_does_not_prove_a_frozen_scene_is_complete(self):
        from app.services.owner_truth_live_recovery import PostgresLiveRecoveryRepository
        from unittest.mock import Mock
        self.receipt(1)
        self.apply("close", finalSequence=2)
        self.apply("tick", 61)

        def publication(**overrides):
            cur = Mock()
            cur.fetchone.side_effect = [
                dict(revision=1, state="noChange", publication_manifest=None),
                dict(pending=0, completed=0, age=0, exhausted=False), None,
            ]
            payload = dict(progress(self.record), **overrides)
            return PostgresLiveRecoveryRepository._with_publication(cur, "session", payload)["publication"]

        self.assertTrue(publication()["isPartial"])
        self.assertEqual(publication()["completeness"], "partial")
        self.receipt(2, 62)
        self.assertEqual(publication()["completeness"], "unverified")
        self.assertEqual(publication(pendingSnapshot=False, snapshotRevision=2)["completeness"], "unverified")
        self.assertEqual(publication(pendingSnapshot=False, rangePageTruncated=True)["completeness"], "unverified")
        self.assertEqual(publication(pendingSnapshot=False, endPositionKnown=False, finalSequence=None)["completeness"], "unverified")
        self.assertEqual(publication(pendingSnapshot=False)["completeness"], "complete")

    def test_abnormal_short_does_not_need_end(self):
        for seq in range(1,5): self.receipt(seq)
        self.apply('tick',90)
        self.assertEqual(self.record['state'],'repairing')
        self.apply('tick',150)
        self.assertEqual(self.record['state'],'frozen')
        self.assertFalse(self.record['snapshots'][0]['endPositionKnown'])

    def test_restart_does_not_extend_lease_or_repair_budget(self):
        self.receipt(1)
        self.record = deepcopy(self.record)  # Serialized coordinates are the full recovery state.
        self.apply('tick',500)
        self.assertEqual(self.record['state'],'frozen')
        self.assertEqual(self.record['repairDeadline'],(self.now+timedelta(seconds=150)).isoformat())

    def test_silence_with_heartbeat_is_live(self):
        self.receipt(1)
        for second in range(20,400,20):
            self.apply('heartbeat',second); self.apply('tick',second)
        self.assertEqual(self.record['state'],'collecting')
        self.assertEqual(self.record['snapshots'],[])

    def test_disconnect_recovers_before_deadline_only(self):
        self.apply('disconnect',10); self.apply('heartbeat',69)
        self.assertEqual(self.record['state'],'collecting')
        self.apply('disconnect',70)
        with self.assertRaisesRegex(LiveRecoveryConflict,'activityLeaseExpired'):
            self.apply('heartbeat',130)

    def test_replayed_receipt_preserves_identity_count_and_deadline(self):
        self.receipt(1); old=deepcopy(self.record)
        self.receipt(1,20)
        self.assertEqual(self.record,old)
        with self.assertRaisesRegex(LiveRecoveryConflict,'immutableMessageConflict'):
            self.receipt(1,text='changed')
        self.receipt(2) # Same body is a different legitimate message.
        self.assertEqual(len(self.record['messages']),2)

    def test_generation_and_final_boundary_are_fenced(self):
        with self.assertRaises(LiveRecoveryConflict):
            transition(self.record,action='heartbeat',generation=2,now=self.now)
        self.receipt(1); self.apply('close',finalSequence=2)
        with self.assertRaisesRegex(LiveRecoveryConflict,'immutableFinalSequence'):
            self.apply('close',finalSequence=3)
        with self.assertRaisesRegex(LiveRecoveryConflict,'messageOutsideFinalBoundary'):
            self.receipt(3)

    def test_late_body_is_new_revision_not_snapshot_mutation(self):
        self.receipt(1);self.apply('close',finalSequence=2);self.apply('tick',60)
        old=deepcopy(self.record['snapshots'][0])
        self.receipt(2,70);self.apply('tick',70);self.apply('tick',71)
        self.assertEqual(self.record['snapshots'][0],old)
        self.assertEqual(len(self.record['snapshots']),2)
        self.assertEqual(self.record['snapshots'][1]['missingRanges'],[])
        with self.assertRaisesRegex(LiveRecoveryConflict,'closedGenerationCannotRenew'):
            self.apply('heartbeat',71)

    def test_late_final_position_creates_metadata_revision(self):
        self.receipt(1);self.apply('tick',151)
        self.apply('close',152,finalSequence=1);self.apply('tick',152)
        self.assertFalse(self.record['snapshots'][0]['endPositionKnown'])
        self.assertTrue(self.record['snapshots'][1]['endPositionKnown'])

    def test_invalid_capacity_and_sequence_do_not_mutate(self):
        old=deepcopy(self.record)
        with self.assertRaises(LiveRecoveryConflict): self.receipt(10001)
        with self.assertRaises(LiveRecoveryConflict): self.apply('close',finalSequence=True)
        with self.assertRaises(LiveRecoveryConflict): RecoveryPolicy(repair_seconds=0)
        self.assertEqual(self.record,old)

if __name__=='__main__': unittest.main()

class LiveRecoveryPaginationTests(unittest.TestCase):
    def test_range_pages_are_complete_and_bound_to_one_progress_version(self):
        now=datetime(2026,9,29,tzinfo=timezone.utc)
        record=enroll(session_id='s',owner_id='o',vault_id='v',generation=1,authority_epoch=0,now=now)
        for seq in range(1,1100,2):
            record=transition(record,action='receipt',generation=1,now=now,payload=dict(
                sequence=seq,messageId=f'm{seq}',commandId=f'c{seq}',
                contentHash=sha256(str(seq).encode()).hexdigest(),role='owner'))
        record=transition(record,action='close',generation=1,now=now,payload={'finalSequence':1100})
        received=[];missing=[];offset=0
        while True:
            page=progress(record,range_offset=offset,expected_version=record['version'])
            self.assertLessEqual(len(page['receivedRanges']),256)
            self.assertLessEqual(len(page['missingRanges']),256)
            received+=page['receivedRanges'];missing+=page['missingRanges']
            offset=page['nextRangeOffset']
            if offset is None:break
        self.assertEqual(received,[[i,i] for i in range(1,1100,2)])
        self.assertEqual(missing,[[i,i] for i in range(2,1101,2)])
        with self.assertRaisesRegex(LiveRecoveryConflict,'continuationVersionRequired'):
            progress(record,range_offset=256)
        changed=transition(record,action='receipt',generation=1,now=now,payload=dict(
            sequence=2,messageId='m2',commandId='c2',contentHash=sha256(b'2').hexdigest(),role='owner'))
        with self.assertRaisesRegex(LiveRecoveryConflict,'progressVersionChanged'):
            progress(changed,range_offset=256,expected_version=record['version'])
