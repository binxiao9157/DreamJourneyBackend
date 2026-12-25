"""The post-support publication boundary. Full Worker/API evidence is separate."""
import hashlib
import unittest
import uuid
from pathlib import Path
import sys
from app.async_effects.contracts import AsyncEffectIntent, AsyncEffectTarget
from app.async_effects.owner_truth_candidate_extraction_worker import ModelAssistedOwnerTruthLiveConversationExtractor
from app.core.config import Settings
from app.services.owner_truth_candidate_extraction import OwnerTruthCandidateExtractionInput
from app.services.owner_truth_live_memory_contract_errors import LiveMemoryContractFailure

def digest(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()

def owner_turn(index, text):
    return dict(index=index, role='user', text=text, messageId=str(uuid.uuid4()), contentHash=digest(text), captureMode='live')

def make_range(turn, start, end):
    text=turn['text'][start:end]
    text_hash=digest(text)
    index=turn['index']
    return dict(turnIndex=index,start=start,end=end,textHash=text_hash,evidenceId=digest(f'{index}:{start}:{end}:{text_hash}'))

def memory(claim, indices, ranges):
    facets={name:[] for name in ('people','time','places','relationships','emotions','values','personality','habits','goals','identity','reflections')}
    return dict(memoryKind='experience',summary=claim,sourceTurnIndices=indices,
        facets=dict(facets,confidence=0.9),factType='event',dimensions=['lifeEvents'],predicate='occurred',
        object=None,qualifiers=dict(polarity='unknown',strengthExpression=None,superlativeAsserted=False,currentApplicability='unknown',
        validTime=dict(start=None,end=None,precision='unknown',expression=None),place=None,scenario=None),
        _sourceEvidenceRanges=ranges,_supportProofHash=digest('synthetic-post-support-proof'))

class EvidenceSpanTests(unittest.TestCase):
    def setup_input(self, turns):
        text='\n'.join(t['text'] for t in turns if t['role']=='user')
        source_id=str(uuid.uuid4())
        intent=AsyncEffectIntent(operation_type='ownerTruth.source.created',
            target=AsyncEffectTarget(owner_subject_id='synthetic-owner',vault_id='synthetic-vault',resource_type='source',
                resource_id=source_id,resource_version=1,purpose='candidateExtraction',authority_epoch=1),
            payload_hash=digest(text),max_attempts=3)
        source=OwnerTruthCandidateExtractionInput(source_content_hash=digest(text),source_text=text,source_id=source_id,source_version=1,
            source_metadata=dict(origin='liveRecoverySnapshot',captureMode='live',sourcePolicy='userEvidenceOnly',conversationTurns=turns))
        extractor=ModelAssistedOwnerTruthLiveConversationExtractor(settings=Settings())
        return extractor, intent, source

    def proposal(self, turns, draft):
        extractor,intent,source=self.setup_input(turns)
        result=extractor.build_verified_proposals(intent=intent,source=source,turns=turns,memories=[draft])
        span=result.proposals[0].evidence_span
        return source.source_text[span.start:span.end], (span.start,span.end)

    def test_single_range_keeps_exact_verified_sentence_not_turn(self):
        turn=owner_turn(1,'我学会了修钟表。钥匙放在楼下。')
        stop=len('我学会了修钟表。')
        self.assertEqual(self.proposal([turn], memory('我学会了修钟表。',[1],[make_range(turn,0,stop)]))[0], '我学会了修钟表。')

    def test_later_fragment_in_same_turn_does_not_pull_first_sentence(self):
        turn=owner_turn(1,'我送女儿到门口。看着她走远，我高兴。')
        start=len('我送女儿到门口。')
        self.assertEqual(self.proposal([turn],memory('看着女儿走远，我高兴。',[1],[make_range(turn,start,len(turn['text']))]))[0],'看着她走远，我高兴。')

    def test_leading_and_trailing_whitespace(self):
        turn=owner_turn(1,'  我修好旧钟表。 花盆放在阳台。  ')
        start=2;end=start+len('我修好旧钟表。')
        self.assertEqual(self.proposal([turn],memory('我修好旧钟表。',[1],[make_range(turn,start,end)]))[1],(start,end))

    def test_unicode_codepoint_offsets_and_repeated_turns(self):
        first=owner_turn(1,'我收到🕰️。我放好表。')
        second=owner_turn(3,first['text'])
        assistant=dict(index=2,role='assistant',text='我收到🕰️。')
        ref=make_range(second,0,len('我收到🕰️。'))
        quote,span=self.proposal([first,assistant,second],memory('我收到🕰️。',[3],[ref]))
        self.assertEqual(quote,'我收到🕰️。')
        self.assertEqual(span,(len(first['text'])+1,len(first['text'])+1+len(quote)))

    def test_same_text_different_positions_in_one_turn(self):
        whole='我检查钟表。我放好钥匙。我检查钟表。'
        turn=owner_turn(1,whole)
        start=whole.rindex('我检查钟表。')
        self.assertEqual(self.proposal([turn],memory('我检查钟表。',[1],[make_range(turn,start,len(whole))]))[1],(start,len(whole)))

    def test_verified_span_retains_negation_and_unfinished_action(self):
        turn=owner_turn(1,'我想追上去，结果还是没去。今天我修了钟表。')
        stop=len('我想追上去，结果还是没去。')
        self.assertEqual(self.proposal([turn],memory('我本想追上去但没去。',[1],[make_range(turn,0,stop)]))[0],'我想追上去，结果还是没去。')

    def test_verified_span_retains_omitted_subject_anchor(self):
        turn=owner_turn(1,'姐姐走到门口，顺手把钥匙带走了。窗户开着。')
        stop=len('姐姐走到门口，顺手把钥匙带走了。')
        self.assertEqual(self.proposal([turn],memory('姐姐顺手把钥匙带走了。',[1],[make_range(turn,0,stop)]))[0],'姐姐走到门口，顺手把钥匙带走了。')

    def test_verified_span_retains_mixed_emotional_scope(self):
        turn=owner_turn(1,'我看着她走远，既高兴又有点失落。后来关了门。')
        stop=len('我看着她走远，既高兴又有点失落。')
        self.assertEqual(self.proposal([turn],memory('我有点失落。',[1],[make_range(turn,0,stop)]))[0],'我看着她走远，既高兴又有点失落。')

    def test_cross_turn_correction_keeps_both_proofs_and_contiguous_source(self):
        old=owner_turn(1,'我把书借给了老周。')
        later=owner_turn(3,'我说错了，是老吴。')
        refs=[make_range(old,0,len(old['text'])),make_range(later,0,len(later['text']))]
        actual,_=self.proposal([old,dict(index=2,role='assistant',text='这样啊'),later],memory('我把书借给了老吴。',[1,3],refs))
        self.assertEqual(actual,old['text']+'\n'+later['text'])

    def test_disjoint_ranges_do_not_discard_source_context(self):
        turn=owner_turn(1,'我把原件寄给张老师。当天遇到停电。后来老师确认收到原件。')
        middle=turn['text'].index('后来')
        refs=[make_range(turn,0,len('我把原件寄给张老师。')),make_range(turn,middle,len(turn['text']))]
        actual,_=self.proposal([turn],memory('我把原件寄给张老师，后来老师确认收到。',[1],refs))
        self.assertEqual(actual,turn['text'])

    def test_legacy_missing_internal_ranges_keeps_existing_span(self):
        turn=owner_turn(1,'我修好了钟表。')
        draft=memory(turn['text'],[1],[])
        draft.pop('_sourceEvidenceRanges');draft.pop('_supportProofHash')
        self.assertEqual(self.proposal([turn],draft)[0],turn['text'])

    def test_forged_hash_fails_before_proposal(self):
        turn=owner_turn(1,'我修好钟表。钥匙放在楼下。')
        ref=make_range(turn,0,len('我修好钟表。'));ref['textHash']='a'*64
        with self.assertRaises(LiveMemoryContractFailure):
            self.proposal([turn],memory('我修好钟表。',[1],[ref]))

    def test_wrong_evidence_id_fails(self):
        turn=owner_turn(1,'我修好钟表。')
        ref=make_range(turn,0,len(turn['text']));ref['evidenceId']='a'*64
        with self.assertRaises(LiveMemoryContractFailure):
            self.proposal([turn],memory(turn['text'],[1],[ref]))

    def test_wrong_turn_identity_fails_even_identical_text(self):
        first=owner_turn(1,'我修好钟表。');second=owner_turn(3,first['text'])
        with self.assertRaises(LiveMemoryContractFailure):
            self.proposal([first,second],memory(first['text'],[1],[make_range(second,0,len(second['text']))]))

    def test_forged_out_of_bounds_fails(self):
        turn=owner_turn(1,'我修好钟表。')
        ref=make_range(turn,0,len(turn['text'])+1)
        with self.assertRaises(LiveMemoryContractFailure):
            self.proposal([turn],memory(turn['text'],[1],[ref]))

from dataclasses import replace
from copy import deepcopy

from app.services.owner_truth_candidate_extraction import PostgresOwnerTruthCandidateExtractionRepository, OwnerTruthCandidateExtractionConflict

class RefTests(unittest.TestCase):
    def build(self, turns, draft):
        extractor,intent,source=EvidenceSpanTests().setup_input(turns)
        command=extractor.build_verified_proposals(intent=intent,source=source,turns=turns,memories=[draft])
        record=command.write_record()
        return source,command,record

    def base(self):
        turn=owner_turn(1,'我把原件寄给张老师。钥匙在楼下。后来老师确认收到原件。')
        end=len('我把原件寄给张老师。')
        start=turn['text'].index('后来')
        ranges=[make_range(turn,0,end),make_range(turn,start,len(turn['text']))]
        return self.build([turn],memory('我把原件寄给张老师，后来老师确认收到。',[1],ranges))

    def test_disjoint_write_record_excludes_unverified_gap_and_keeps_envelope(self):
        source,command,record=self.base()
        span=command.proposals[0].evidence_span
        self.assertEqual(source.source_text[span.start:span.end],source.source_text)
        refs=record.candidate_records[0].payload['evidenceRefs']
        quotes=[source.source_text[r['span']['start']:r['span']['end']] for r in refs]
        self.assertEqual(quotes,['我把原件寄给张老师。','后来老师确认收到原件。'])
        self.assertTrue(all(r['sourceId']==source.source_id and r['sourceVersion']==1 for r in refs))

    def test_cross_turn_gap_never_published_as_evidence(self):
        first=owner_turn(1,'我把原件寄给张老师。')
        gap=owner_turn(3,'钥匙在楼下。')
        last=owner_turn(5,'后来老师确认收到原件。')
        refs=[make_range(first,0,len(first['text'])),make_range(last,0,len(last['text']))]
        source,command,record=self.build([first,gap,last],memory('我把原件寄给张老师，后来老师确认收到。',[1,5],refs))
        values=record.candidate_records[0].payload['evidenceRefs']
        self.assertEqual([source.source_text[r['span']['start']:r['span']['end']] for r in values],[first['text'],last['text']])

    def test_duplicate_and_verified_overlapping_ranges_only_cover_verified_text(self):
        turn=owner_turn(1,'我修了钟表并调准时间。秘密在楼下。后来它运行正常。')
        stop=len('我修了钟表并调准时间。')
        last=turn['text'].index('后来')
        ranges=[make_range(turn,0,7),make_range(turn,4,stop),make_range(turn,0,7),make_range(turn,last,len(turn['text']))]
        source,command,record=self.build([turn],memory('我修了钟表并调准时间，后来它运行正常。',[1],ranges))
        values=record.candidate_records[0].payload['evidenceRefs']
        self.assertEqual([source.source_text[r['span']['start']:r['span']['end']] for r in values],[turn['text'][:stop],turn['text'][last:]])

    def test_validation_rejects_malformed_second_refs_not_just_first(self):
        source,command,record=self.base()
        candidate=record.candidate_records[0]
        refs=deepcopy(candidate.payload['evidenceRefs'])
        valid_first=dict(refs[0],span=dict(start=0,end=2))
        for second in [
            dict(valid_first,sourceId='foreign'),
            dict(valid_first,sourceVersion=2),
            dict(valid_first,span=dict(start=True,end=3)),
            dict(valid_first,span=dict(start=3,end=len(source.source_text)+1)),
            dict(valid_first,span=dict(start=3,end=3)),
            dict(valid_first,span=dict(start=1,end=2)),
            dict(valid_first,span=dict(start=0,end=2)),
        ]:
            with self.subTest(second=second):
                payload=dict(candidate.payload,evidenceRefs=[valid_first,second])
                forged=replace(record,candidate_records=(replace(candidate,payload=payload),))
                class Cursor:
                    def __init__(self):self.i=0
                    def execute(self,*_args):self.i+=1
                    def fetchone(self):
                        if self.i==1:return dict(owner_subject_id='synthetic-owner',authority_epoch=1,status='active')
                        return dict(owner_subject_id='synthetic-owner',authority_epoch=1,source_version=1,state='active',
                            content_hash=source.source_content_hash,source_kind='conversation',content_payload={'text':source.source_text})
                repo=PostgresOwnerTruthCandidateExtractionRepository(object())
                with self.assertRaises(OwnerTruthCandidateExtractionConflict):
                    repo._assert_live_source(Cursor(),forged)


class StandaloneClauseTests(unittest.TestCase):
    def spans(self, source, claim, *, later=None, mutate=None):
        turn=owner_turn(1,source)
        turns=[turn]
        if later is not None:
            turns.append(owner_turn(3,later))
        draft=memory(claim,[1],[make_range(turn,0,len(source))])
        if mutate:mutate(draft)
        return EvidenceSpanTests().proposal(turns,draft)[0]
    def test_literal_independent_first_clause_can_exclude_unrelated_detail(self):
        self.assertEqual(
            self.spans("我周六修好旧钟表，同时把备用钥匙藏在花盆下面。","我周六修好旧钟表。"),
            "我周六修好旧钟表")
        self.assertEqual(
            self.spans("我今天整理好了餐桌，另外把雨伞放在阳台边。","我今天整理好了餐桌。"),
            "我今天整理好了餐桌")
    def test_completed_preposed_object_and_independent_activity(self):
        for source, expected in [
            ("我把旧书包洗好了，同时把抽屉里的日历翻到了七月。","我把旧书包洗好了"),
            ("我把门掩上了，同时把篮子放在了窗台。","我把门掩上了"),
            ("我读完了这本小说，另外她做了一只纸鹤。","我读完了这本小说"),
            ("我做完了晚饭，另外我唱了一首歌。","我做完了晚饭"),
            ("我用松果做了一只刺猬，柜门后的车票别记。","我用松果做了一只刺猬"),
        ]:
            with self.subTest(source=source):
                self.assertEqual(self.spans(source,expected+"。"),expected)
    def test_referenced_or_broad_refusal_keeps_original(self):
        for source in [
            "我用松果做了一只刺猬，刺猬的细节别记。",
            "我用松果做了一只刺猬，这件事别记。",
            "我用松果做了一只刺猬，全部别记。",
            "我把旧书包洗好了，同时把旧书包收进柜子。",
            "我用松果做了一只刺猬，另外想做纸鹤。",
        ]:
            first=source.split("，")[0]
            with self.subTest(source=source):
                self.assertEqual(self.spans(source,first+"。"),source)
    def test_additive_wording_does_not_hide_joint_or_corrected_event_scope(self):
        for source in [
            "我前天买好入场券，另外把同行人的入场券也一起买了。",
            "我今天排练完节目，同时把第三小节唱错了。",
            "我今天签收文件，同时把上句话记在纸上提醒自己千万别存。",
            "我今天订好了旅馆，另外把退房时间也一并改成明天。",
        ]:
            first=source.split("，")[0]
            with self.subTest(source=source):
                self.assertEqual(self.spans(source,first+"。"),source)
        source="我亲手刻好木章，另外把新买的车票收进钱包。"
        self.assertEqual(self.spans(source,"我亲手刻好木章。"),"我亲手刻好木章")

    def test_unrelated_later_negation_does_not_block_independent_clause(self):
        source="我周六修好旧钟表，同时把备用钥匙藏在花盆下面。"
        self.assertEqual(self.spans(source,"我周六修好旧钟表。",later="我今天没有吃早饭。"),"我周六修好旧钟表")

    def test_later_oral_refusal_does_not_require_rejected_detail(self):
        src="我周六修好旧钟表，同时把备用钥匙藏在花盆下面。"
        self.assertEqual(self.spans(src,"我周六修好旧钟表。",later="钥匙的位置别记，只留我修钟表的事。"),"我周六修好旧钟表")
    def test_unproven_scope_or_attribution_keeps_original_evidence(self):
        cases=[
            ("我周六没有修好旧钟表，同时把备用钥匙藏在花盆下面。","我周六没有修好旧钟表。"),
            ("我周六本来想修好旧钟表，同时把备用钥匙藏在花盆下面。","我周六本来想修好旧钟表。"),
            ("我哥哥周六修好旧钟表，同时把备用钥匙藏在花盆下面。","我哥哥周六修好旧钟表。"),
            ("我周六修好旧钟表，同时把它放在花盆下面。","我周六修好旧钟表。"),
            ("我周六修好旧钟表，同时把前面的话收在本子里面。","我周六修好旧钟表。"),
            ("我周六修好旧钟表，同时把旧钟表放在阳台边。","我周六修好旧钟表。"),
            ("我周六修好旧钟表，其实没修好。","我周六修好旧钟表。"),
            ("如果我周六修好旧钟表，同时把备用钥匙藏在花盆下面。","我周六修好旧钟表。"),
            ("我周六听说修好旧钟表，同时把备用钥匙藏在花盆下面。","我周六听说修好旧钟表。"),
            ("我今天把书送到图书馆，顺手放好钥匙。","我今天把书送到图书馆。"),
            ("我今天看着女儿走远，既高兴又有点失落。","我今天看着女儿走远。"),
            ("我周六修好旧钟表，同时把备用钥匙藏在花盆下面。其实我没有修好钟表。","我周六修好旧钟表。"),
        ]
        for source,claim in cases:
            with self.subTest(source=source):
                self.assertEqual(self.spans(source,claim),source)
    def test_other_turns_with_correction_or_duplicate_never_narrow(self):
        src="我周六修好旧钟表，同时把备用钥匙藏在花盆下面。"
        for later in ("我说错了，我没有修好钟表。","我周六修好旧钟表。"):
            with self.subTest(later=later):
                self.assertEqual(self.spans(src,"我周六修好旧钟表。",later=later),src)
    def test_unknown_or_external_structured_qualifier_prevents_cut(self):
        src="我周六修好旧钟表，同时把备用钥匙藏在花盆下面。"
        for field,value in (("place","花盆下面"),("strengthExpression","很"),("scenario","家里")):
            with self.subTest(field=field):
                self.assertEqual(self.spans(src,"我周六修好旧钟表。",
                    mutate=lambda draft: draft['qualifiers'].update({field:value})),src)
    def test_source_without_full_turn_proof_never_narrows_inside_fragment(self):
        src="我周六修好旧钟表，同时把备用钥匙藏在花盆下面。后来我才意识到钟表没修好。"
        turn=owner_turn(1,src)
        end=src.index("后来")
        draft=memory("我周六修好旧钟表。",[1],[make_range(turn,0,end)])
        self.assertEqual(EvidenceSpanTests().proposal([turn],draft)[0],src[:end])

if __name__=='__main__':unittest.main(verbosity=2)
