"""Regressions for V5 Owner-authored emotion edits using the actual in-memory review services."""
from copy import deepcopy
from dataclasses import asdict
from hashlib import sha256
import json
import unittest
from uuid import uuid5, NAMESPACE_URL

from app.domain.owner_truth import candidate_decisions as decisions, contracts, ontology, source_commands
from app.domain.owner_truth.memory_changeset_group import OwnerTruthMemoryChangeSetGroupCommand, OwnerTruthMemoryChangeSetGroupDependency, OwnerTruthMemoryChangeSetGroupSelection
from app.services import formal_memory_conversation_snapshot as delivery
from app.services.in_memory_store import InMemoryStore
from app.services.owner_truth_candidate_review import OwnerTruthCandidateReviewService
from app.services.owner_truth_formal_memory import OwnerTruthFormalMemoryQuery, OwnerTruthFormalMemoryService
from app.services.owner_truth_memory_changeset_group_review import OwnerTruthMemoryChangeSetGroupReviewService
from app.services.owner_truth_memory_projection import OwnerTruthMemoryProjectionService
from app.services.owner_truth_source import OwnerTruthSourceCommandService
from app.services.owner_truth_source_records import OwnerTruthSourceRecordService

SCHEMA = ontology.OWNER_TRUTH_SCHEMA_VERSION_V5
KIND = contracts.MemoryKind.EMOTION
OWNER = 'synthetic-owner-affect'
CONTEXT = source_commands.OwnerTruthCommandContext(vault_id=OWNER, owner_subject_id=OWNER, actor_subject_id=OWNER)
OLD = '我很怀念过去的旧院子。'
CASES = [
    ('positive', '收到通知时我很高兴。', ['高兴']),
    ('negative_1130', '刚才说错了，收到通知时我谈不上高兴，说不上是什么感觉。', []),
    ('other_1130', '收到通知时，高兴的是妹妹。我当时说不上来。', []),
    ('unknown', '我当时说不上来是什么感受。', []),
    ('mixed_original', '看着她走远，我既高兴又有点失落。', ['高兴', '失落']),
    ('mixed_reverse', '收拾旧屋时，我既失落又有点欣慰。', ['失落', '欣慰']),
    ('mixed_different', '旧车站关门时，我有些难过，也觉得很遗憾。', ['难过', '遗憾']),
    ('mixed_contrast', '我不高兴但很欣慰。', ['欣慰']),
    ('other_with_self', '妹妹很高兴，我却有些紧张。', ['紧张']),
    ('self_with_other', '我很害怕，弟弟却很高兴。', ['害怕']),
    ('correction', '我很高兴，不对，我那时其实很伤心。', ['伤心']),
    ('quoted_other', '妹妹说：“我很开心。”我没有说自己的感受。', []),
    ('indirect_other', '妹妹觉得我很高兴。', []),
    ('uncertain', '我可能会很焦虑。', []),
    ('question', '我到底高兴吗？', []),
    ('hypothesis', '如果收到通知，我会很开心。', []),
    ('unclear_actor', '很紧张，又有点失落。', []),
    ('strength', '我当时特别害怕。', ['害怕']),
]

def content_hash(value):
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def make_seed(store, case, edited):
    sid = str(uuid5(NAMESPACE_URL, case + ':source'))
    cid = str(uuid5(NAMESPACE_URL, case + ':candidate'))
    # The original source contains a prior assertion and its correction; the
    # source is unchanged by review. Synthetic scenario content remains local.
    raw = OLD + ' ' + edited
    source = OwnerTruthSourceCommandService(store).create_text_source(
        command=source_commands.CreateTextSourceCommand(
            command_id=case + ':source-write', source_id=sid, expected_version=0,
            text=raw, metadata={'origin': 'offlineSyntheticAffectReview'},
            source_kind=contracts.SourceKind.CONVERSATION), context=CONTEXT)
    evidence = {'sourceId': sid, 'sourceVersion': source.source_version,
                'span': {'start': 0, 'end': len(raw)}}
    facets = ontology.empty_memory_facets(confidence=.7)
    facets['emotions'] = [{'value': '怀念', 'evidenceMode': 'ownerStated', 'confidence': .7}]
    facets['places'] = [{'value': '旧院子', 'evidenceMode': 'ownerStated', 'confidence': .7}]
    content = ontology.enrich_memory_payload_v5(
        kind=KIND,
        payload={'expression': OLD, 'emotion': '怀念', 'facets': facets, 'intensity': .8,
                 'trigger': '旧院子', 'affect': {'emotionExpression': OLD, 'trigger': '旧院子',
                                            'experiencer': {'label': '旧体验者'}}},
        provenance={'mode': 'selfReport', 'speakerPersonId': 'synthetic-owner-person',
                    'evidenceRefs': [{'sourceId': sid, 'sourceVersion': source.source_version,
                                      'turnId': None, 'relation': 'supports'}]},
        memory_subject_id='synthetic-owner-person', claim_subject_id='synthetic-owner-person')
    assert ontology.validate_memory_payload(kind=KIND, payload=content, schema_version=SCHEMA).accepted
    candidate = decisions.OwnerTruthCandidateSnapshot(
        candidate_id=cid, vault_id=OWNER, owner_subject_id=OWNER, source_id=sid,
        memory_kind=KIND, perspective_type=contracts.PerspectiveType.FIRST_PERSON,
        epistemic_status=contracts.EpistemicStatus.RECALLED, sensitivity=contracts.SensitivityLevel.STANDARD,
        decision=contracts.CandidateDecision.PENDING, policy_version=CONTEXT.policy_version,
        authority_epoch=source.authority_epoch, row_version=1, content_hash=content_hash(content),
        content_schema_version=SCHEMA, payload={'content': content, 'contentSchemaVersion': SCHEMA,
            'evidenceRefs': [evidence], 'reviewMode': 'single', 'schemaVersion': 'owner-truth-candidate-proposal-v1'})
    store.owner_truth_candidate_review_repository().seed(candidate, created_at='2026-12-23T00:00:00Z')
    return candidate, raw, evidence


def labels(evidence):
    return [entry['emotion'] for entry in evidence]


def exercise(case, edited, wanted, *, group=False):
    store = InMemoryStore()
    candidate, raw, evidence = make_seed(store, case, edited)
    review = OwnerTruthCandidateReviewService(store)
    formal = OwnerTruthFormalMemoryService(store)
    projection = OwnerTruthMemoryProjectionService(store)
    assert len(review.list_pending(context=CONTEXT)) == 1 and review.memory_revision(context=CONTEXT) == 0
    assert not formal.list(context=CONTEXT, query=OwnerTruthFormalMemoryQuery()).items
    replacement = ontology.primary_memory_edit_payload(kind=KIND, source_payload=candidate.content, text=edited)
    assert replacement == {'expression': edited}
    direct = ontology.reextract_owner_corrected_memory_payload(kind=KIND, source_payload=candidate.content, corrected_payload=replacement)
    if group:
        other, _, _ = make_seed(store, case + ':other', '我在院子里种了花。')
        service = OwnerTruthMemoryChangeSetGroupReviewService(store)
        selections = (OwnerTruthMemoryChangeSetGroupSelection(
            candidate_id=candidate.candidate_id, expected_candidate_version=1, action=decisions.CandidateReviewAction.CORRECT,
            corrected_value=replacement, corrected_value_schema_version=SCHEMA, reason_code='ownerCorrected'),
            OwnerTruthMemoryChangeSetGroupSelection(candidate_id=other.candidate_id, expected_candidate_version=1,
                action=decisions.CandidateReviewAction.ACCEPT, corrected_value=None,
                corrected_value_schema_version=None, reason_code='ownerReviewed'))
        dependencies = (OwnerTruthMemoryChangeSetGroupDependency(before_candidate_id=candidate.candidate_id, after_candidate_id=other.candidate_id),)
        proposal = service.preview(command=OwnerTruthMemoryChangeSetGroupCommand(command_id=case + ':preview', selections=selections, dependencies=dependencies), context=CONTEXT)
        preview_content = proposal.members[0].proposal.payload()['operations'][0]['factDiff']['after']
        command = OwnerTruthMemoryChangeSetGroupCommand(
            command_id=case + ':confirm', selections=selections, dependencies=dependencies,
            expected_memory_revision=proposal.base_memory_revision,
            expected_group_proposal_id=proposal.proposal_id, expected_group_proposal_hash=proposal.proposal_hash)
        assert not formal.list(context=CONTEXT, query=OwnerTruthFormalMemoryQuery()).items
        result = service.confirm(command=command, context=CONTEXT)
        assert result.outcome == 'created'
        replay = service.confirm(command=command, context=CONTEXT)
        assert replay.outcome == 'deduplicated' and replay.members == result.members
    else:
        preview = review.preview_changeset_result(candidate_id=candidate.candidate_id, context=CONTEXT,
            corrected_value=replacement, corrected_value_schema_version=SCHEMA)
        proposal = preview.proposal
        preview_content = proposal.payload()['operations'][0]['factDiff']['after']
        command = decisions.OwnerTruthCandidateReviewCommand(
            command_id=case + ':confirm', candidate_id=candidate.candidate_id,
            expected_candidate_version=preview.source_candidate_version, action=decisions.CandidateReviewAction.CORRECT,
            corrected_value=replacement, corrected_value_schema_version=SCHEMA, reason_code='ownerCorrected',
            expected_memory_revision=proposal.change_set.base_memory_revision,
            expected_change_set_id=proposal.change_set.change_set_id, expected_proposal_hash=proposal.proposal_hash)
        assert not formal.list(context=CONTEXT, query=OwnerTruthFormalMemoryQuery()).items
        result = review.decide_and_activate(command=command, context=CONTEXT)
        if case == 'question':
            after = formal.list(context=CONTEXT, query=OwnerTruthFormalMemoryQuery()).items
            actual = labels(direct['semantic']['emotionEvidence'])
            return {'id': case, 'group': False, 'replacement': replacement, 'expectedEvidence': wanted,
                    'direct': direct, 'preview': proposal.payload(), 'activation': asdict(result.memory_activation),
                    'review': asdict(result.review), 'formalCount': len(after),
                    'verdict': 'PASS' if not after and not actual else 'FAIL', 'actualEvidenceByStage': {'direct': actual}}
        assert result.review.outcome == 'created' and result.memory_activation.outcome == 'created'
        replay = review.decide_and_activate(command=command, context=CONTEXT)
        assert replay.review.outcome == 'deduplicated'
    items = formal.list(context=CONTEXT, query=OwnerTruthFormalMemoryQuery()).items
    assert len(items) == (2 if group else 1)
    versions = [OwnerTruthFormalMemoryService(store).detail(context=CONTEXT, memory_id=item.memory_id).current_version for item in items]
    version, = [item for item in versions if item.content['expression'] == edited]
    assert version.version_number == 1 and version.content_hash == content_hash(version.content)
    assert not review.list_pending(context=CONTEXT) and review.memory_revision(context=CONTEXT) == (2 if group else 1)
    assert version.evidence_refs == (evidence,) and version.content['provenance'] == candidate.content['provenance']
    assert version.content['memorySubjectId'] == candidate.content['memorySubjectId']
    assert version.content['claimSubjectId'] == candidate.content['claimSubjectId']
    assert OwnerTruthSourceRecordService(store).detail(context=CONTEXT, source_id=candidate.source_id).text == raw
    assert ontology.validate_memory_payload(kind=KIND, payload=version.content, schema_version=SCHEMA).accepted
    assert direct == preview_content == version.content
    assert ontology.canonicalize_memory_payload(kind=KIND, payload=version.content, schema_version=SCHEMA) == version.content
    assert projection.rebuild(context=CONTEXT).outcome == 'rebuilt'
    model = OwnerTruthMemoryProjectionService(store).read(context=CONTEXT)['personMemoryModel']
    projected, = [item for item in model['formalMemories'] if item['memoryVersionId'] == version.version_id]
    assert projected['memoryVersionId'] == version.version_id
    snapshot = delivery.FormalMemoryConversationSnapshotService(store).build(context=CONTEXT, persona_scope='personal')
    bound = delivery.bind_provider_role_text(snapshot, system_role='', speaking_style='')
    fact, = [item for item in bound['coreFacts'] if item['statement'] == edited]
    assert fact['statement'] == edited and fact['sourceMemoryVersionIds'] == [version.version_id]
    row, = [line for line in bound['providerRoleText'].splitlines() if line.startswith('["FM-') and edited in line]
    for stage in (direct, preview_content, version.content):
        assert stage['statement'] == stage['expression'] == stage['semantic']['narrative'] == edited
        assert stage['affect']['emotionExpression'] == edited and stage['affect']['experiencer'] is None
        assert stage['intensity'] is None and stage['trigger'] is None
        assert stage['facets']['places'] == []
        assert stage['qualifiers']['strengthExpression'] is None
        assert not any(e['value'] == '怀念' for e in stage['facets']['emotions'])
    assert projected['narrative'] == edited
    stages = {'direct': labels(direct['semantic']['emotionEvidence']),
              'preview': labels(preview_content['semantic']['emotionEvidence']),
              'formal': labels(version.content['semantic']['emotionEvidence']),
              'projected': labels(projected['emotionEvidence'])}
    expected_label = '、'.join(wanted) if wanted else '未明确'
    checks = {name: actual == wanted for name, actual in stages.items()}
    checks['label'] = version.content['emotion'] == expected_label
    checks['mixedFacets'] = len(wanted) < 2 or [e['value'] for e in version.content['facets']['emotions']] == wanted
    return {'id': case, 'group': group, 'source': raw, 'replacement': replacement, 'expectedEvidence': wanted,
            'expectedLabel': expected_label, 'actualEvidenceByStage': stages, 'checks': checks,
            'verdict': 'PASS' if all(checks.values()) else 'FAIL', 'sourceCandidate': candidate.content,
            'direct': direct, 'preview': preview_content, 'formal': version.public_contract(),
            'projection': projected, 'providerMaterial': fact, 'providerRow': row,
            'confirmReplay': 'deduplicated', 'countBefore': 0, 'countAfter': len(items)}


def compatibility_controls():
    store = InMemoryStore()
    candidate, _, _ = make_seed(store, 'unchanged_control', '仅作合成检查。')
    source = candidate.content
    no_op = ontology.primary_memory_edit_payload(kind=KIND, source_payload=source, text=OLD)
    unchanged = ontology.reextract_owner_corrected_memory_payload(kind=KIND, source_payload=source, corrected_payload=no_op)
    assert unchanged == source
    changed = deepcopy(source)
    changed['facets']['emotions'] = [{'value': '遗憾', 'evidenceMode': 'ownerStated', 'confidence': 1.0}]
    facet_only = ontology.reextract_owner_corrected_memory_payload(kind=KIND, source_payload=source, corrected_payload=changed)
    assert facet_only['expression'] == OLD and labels(facet_only['semantic']['emotionEvidence']) == ['遗憾']
    blank = ontology.reextract_owner_corrected_memory_payload(kind=KIND, source_payload=source, corrected_payload={'expression': ''})
    assert not ontology.validate_memory_payload(kind=KIND, payload=blank, schema_version=SCHEMA).accepted
    legacy = ontology.canonicalize_memory_payload(kind=KIND, payload={'label': '怀念'}, schema_version=ontology.OWNER_TRUTH_SCHEMA_VERSION)
    assert legacy == {'label': '怀念'}
    return {'noOp': unchanged, 'facetOnly': facet_only, 'blank': blank, 'legacy': legacy}


class OwnerTruthEmotionCorrectionTests(unittest.TestCase):
    def test_expression_edit_with_place_clear_does_not_restore_old_emotion(self):
        for text, labels in (("我并不开心，其实很难过。", ["难过"]), ("父亲很难过。", [])):
            with self.subTest(text=text):
                candidate, _, _ = make_seed(InMemoryStore(), "place-and-expression", text)
                updated = ontology.reextract_owner_corrected_memory_payload(
                    kind=KIND, source_payload=candidate.content,
                    corrected_payload={"expression": text, "changedFacetKeys": ["places"], "facets": {"places": []}},
                )
                self.assertEqual(updated["facets"]["places"], [])
                self.assertEqual([e["value"] for e in updated["facets"]["emotions"]], labels)
                self.assertEqual([e["emotion"] for e in updated["semantic"]["emotionEvidence"]], labels)

    def test_single_candidate_preview_confirm_formal_projection_and_replay(self):
        for case, statement, expected in CASES:
            with self.subTest(case=case):
                outcome = exercise(case, statement, expected)
                self.assertEqual(outcome['verdict'], 'PASS', outcome.get('checks', outcome.get('actualEvidenceByStage')))

    def test_group_preview_confirm_formal_projection_and_replay(self):
        for case, statement, expected in CASES:
            if case in {'negative_1130', 'mixed_original'}:
                with self.subTest(case=case):
                    outcome = exercise(case, statement, expected, group=True)
                    self.assertEqual(outcome['verdict'], 'PASS', outcome.get('checks'))

    def test_unmodified_payload_explicit_facets_blank_and_legacy(self):
        compatibility_controls()

    def test_clause_scope_and_colloquial_utterances(self):
        store = InMemoryStore()
        candidate, _, _ = make_seed(store, 'clause_scope', '用于验证合成感受。')
        for statement, expected in (            ('我谈不上高兴、难过。', []),
            ('我可能开心、欣慰。', []),
            ('我不是高兴又欣慰。', []),
            ('我很焦虑但不害怕。', ['焦虑']),
            ('我那会儿特别紧张。', ['紧张']),
            ('奶奶很高兴。我感到很害怕。', ['害怕']),
            ('我很焦虑又失落。', ['焦虑', '失落']),
            ('我有些遗憾，而且很难过。', ['遗憾', '难过']),
            ('我很高兴，准确地说我很失落。', ['失落']),
            ('同事告诉我他很开心。', []),
            ('我不知道自己是不是开心。', []),
            ('我发现孩子很高兴。', []),
            ('昨天我高兴。今天我紧张，不对，我害怕。', ['高兴', '害怕']),
            ('昨天我高兴，今天我紧张，不对，我害怕。', ['高兴', '害怕']),
            ('她说，我很高兴。', []),
            ('我不觉得自己高兴。', []),
            ('我很高兴，但我妹妹很伤心。', ['高兴']),
            ('我挺开心的。', ['开心']),
            ('我确实很难过啊。', ['难过']),
            ('我又高兴又有些失落。', ['高兴', '失落']),
            ('我不高兴，但我很欣慰。', ['欣慰']),
            ('我高兴。不对，我很失落。', ['失落']),
            ('我姐姐很高兴，我倒有点遗憾。', ['遗憾']),
            ('看她踏进会场，我替她高兴。', ['高兴']),
            ('我听到姐姐说她特别开心，心里有点失落。', ['失落']),
            ('她替我高兴，我却有点失落。', ['失落']),
            ('我为她感到开心。', ['开心']),
            ('我让她高兴。', []),
            ('我听到姐姐说她开心，姐姐心里却紧张。', []),
            ('我姐姐很高兴，心里有些遗憾。', []),
            ('我听到她说她很开心，可能觉得失落。', []),
            ('我并不觉得开心，反而有些难过。', ['难过']),
            ('我收到录取通知时很高兴，但我并不紧张。', ['高兴']),
            ('我不但高兴，而且有些紧张。', ['高兴', '紧张']),
            ('我很开心。更正一下，比赛在周五举行。', ['开心']),
            ('我姐姐收到录取通知时很高兴。', []),
            ('我收到通知时她很高兴。', []),
            ('我很开心。不对，我说不上是什么感受。', []),
            ('我当时很难过。说错了，其实我一点也不难过。', []),
            ('我很欣慰。刚才说错了，是他很欣慰，我当时说不上来。', []),
            ('我很欣慰。不对，是他很欣慰。', []),
        ):
            with self.subTest(statement=statement):
                payload = ontology.reextract_owner_corrected_memory_payload(
                    kind=KIND, source_payload=candidate.content, corrected_payload={'expression': statement})
                self.assertEqual(labels(payload['semantic']['emotionEvidence']), expected)
                self.assertEqual(payload['expression'], statement)
                self.assertTrue(ontology.validate_memory_payload(kind=KIND, payload=payload, schema_version=SCHEMA).accepted)
                self.assertEqual(ontology.canonicalize_memory_payload(kind=KIND, payload=payload, schema_version=SCHEMA), payload)

    def test_unknown_marker_is_not_a_client_emotion_assertion_and_preserves_existing_unknown(self):
        old_unknown = ontology.enrich_memory_payload_v5(kind=KIND, payload={
            'emotion': '未明确', 'expression': '我说不上是什么感觉。',
        })
        self.assertEqual(labels(old_unknown['semantic']['emotionEvidence']), ['未明确'])
        self.assertEqual(ontology.primary_memory_edit_payload(kind=KIND, source_payload=old_unknown,
            text=old_unknown['expression']), old_unknown)
        no_evidence = ontology.reextract_owner_corrected_memory_payload(kind=KIND, source_payload=old_unknown,
            corrected_payload={'expression': '姐姐很开心。', 'emotion': '愤怒', 'emotionEvidenceUnspecified': False})
        self.assertEqual(no_evidence['emotion'], '未明确')
        self.assertEqual(no_evidence['semantic']['emotionEvidence'], [])
        self.assertIs(no_evidence['emotionEvidenceUnspecified'], True)
        positive = ontology.reextract_owner_corrected_memory_payload(kind=KIND, source_payload=no_evidence,
            corrected_payload={'expression': '我很高兴。', 'emotion': '愤怒', 'emotionEvidenceUnspecified': True})
        self.assertEqual(labels(positive['semantic']['emotionEvidence']), ['高兴'])
        self.assertNotIn('emotionEvidenceUnspecified', positive)
        explicit = deepcopy(old_unknown)
        explicit['facets']['emotions'] = [{'value': '遗憾', 'evidenceMode': 'ownerStated', 'confidence': 1.0}]
        explicit = ontology.reextract_owner_corrected_memory_payload(kind=KIND, source_payload=old_unknown,
            corrected_payload=explicit)
        self.assertEqual(labels(explicit['semantic']['emotionEvidence']), ['遗憾'])

    def test_long_ambiguous_modifier_sequence_remains_unknown(self):
        source = ontology.enrich_memory_payload_v5(kind=KIND, payload={'emotion': '高兴', 'expression': '我很高兴。'})
        text = '我' + '不是' * 10000 + '无关内容。'
        payload = ontology.reextract_owner_corrected_memory_payload(kind=KIND, source_payload=source,
            corrected_payload={'expression': text})
        self.assertEqual(payload['expression'], text)
        self.assertEqual(payload['semantic']['emotionEvidence'], [])


if __name__ == '__main__':
    unittest.main()
