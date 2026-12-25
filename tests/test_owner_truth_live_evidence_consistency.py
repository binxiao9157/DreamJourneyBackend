"""Consistency tests between _themeEvidenceProof and _standalone_owner_clause."""
import copy
import unittest

from app.async_effects.owner_truth_candidate_extraction_worker import (
    ModelAssistedOwnerTruthLiveConversationExtractor,
)
from app.services.owner_truth_live_memory_contract_errors import LiveMemoryContractFailure
from app.services.owner_truth_live_memory_support import (
    build_live_memory_evidence_catalog,
)
from tests import test_owner_truth_live_proposal_evidence_spans as evidence_spans
from tests.test_owner_truth_live_proposal_evidence_spans import (
    make_range,
    memory,
    owner_turn,
)

_TURN_TEXT = "我昨天修好了桌子，同时把车票放进信封。"
_CLAIM = "我昨天修好了桌子"


class ThemeEvidenceProofConsistencyTests(unittest.TestCase):
    def setUp(self):
        self.helper = evidence_spans.EvidenceSpanTests(
            "test_single_range_keeps_exact_verified_sentence_not_turn"
        )

    def _proved_draft(self, turn):
        full_range = make_range(turn, 0, len(turn["text"]))
        draft = memory(_CLAIM, [turn["index"]], [full_range])
        draft["_sourceEvidenceFragmentIds"] = [
            build_live_memory_evidence_catalog([turn])[0]["evidenceId"]
        ]
        bound = ModelAssistedOwnerTruthLiveConversationExtractor._bind_support_proof(
            turns=[turn], memories=[draft], review={},
        )
        proved = bound[0] if isinstance(bound, list) and bound else draft
        self.assertIn("_themeEvidenceProof", proved)
        return proved

    def test_valid_theme_evidence_proof_matches_recomputed_clause(self):
        turn = owner_turn(1, _TURN_TEXT)
        draft = self._proved_draft(turn)
        text, span = self.helper.proposal([turn], draft)
        self.assertEqual(text, _CLAIM)
        self.assertEqual(span, (0, len(_CLAIM)))

    def test_tampered_proof_or_source_ranges_fail_closed(self):
        turn = owner_turn(1, _TURN_TEXT)
        other_turn = owner_turn(2, "我昨天整理了书架。")
        base = self._proved_draft(turn)

        bad_hash = copy.deepcopy(base)
        bad_hash["_themeEvidenceProof"]["proofHash"] = "0" * 64

        bad_sub_end = copy.deepcopy(base)
        bad_sub_end["_themeEvidenceProof"]["evidence"]["end"] -= 1

        missing_ranges = copy.deepcopy(base)
        del missing_ranges["_sourceEvidenceRanges"]

        multi_ranges = copy.deepcopy(base)
        multi_ranges["sourceTurnIndices"] = [1, 2]
        multi_ranges["_sourceEvidenceRanges"].append(
            make_range(other_turn, 0, len(other_turn["text"]))
        )

        cases = [
            ("bad_proof_hash", [turn], bad_hash),
            ("bad_sub_end", [turn], bad_sub_end),
            ("missing_source_ranges", [turn], missing_ranges),
            ("multiple_source_ranges", [turn, other_turn], multi_ranges),
        ]
        for label, turns, draft in cases:
            with self.subTest(case=label):
                with self.assertRaises(LiveMemoryContractFailure):
                    self.helper.proposal(turns, draft)

    def test_later_correction_causing_recompute_mismatch_fails_closed(self):
        turn = owner_turn(1, _TURN_TEXT)
        draft = self._proved_draft(turn)
        correction = owner_turn(2, "不对，我刚才说错了，我昨天其实没有修好桌子。")
        with self.assertRaises(LiveMemoryContractFailure):
            self.helper.proposal([turn, correction], draft)

    def test_legacy_card_without_theme_proof_keeps_old_behavior_without_message_id(self):
        text = "我学会了修钟表。钥匙放在楼下。"
        legacy_turn = {"index": 1, "role": "user", "text": text, "captureMode": "live"}
        stop = len("我学会了修钟表。")
        draft = memory("我学会了修钟表。", [1], [make_range(legacy_turn, 0, stop)])
        self.assertNotIn("_themeEvidenceProof", draft)
        extracted, span = self.helper.proposal([legacy_turn], draft)
        self.assertEqual(extracted, "我学会了修钟表。")
        self.assertEqual(span, (0, stop))
