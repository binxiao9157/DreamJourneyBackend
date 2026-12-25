"""Synthetic unittest coverage for local aspect, attribution, and passive conflict vetoes."""
from copy import deepcopy
import unittest

from app.services.owner_truth_live_memory_contract_errors import LiveMemoryContractFailure
from app.services.owner_truth_live_memory_support import (
    LIVE_MEMORY_SUPPORT_SCHEMA_VERSION,
    build_live_memory_evidence_catalog,
    validate_live_memory_support_with_coverage,
)


def user(index, text):
    return {"index": index, "role": "user", "text": text}


def draft(text, indices, *, fragments=None, atom=None):
    item = {"memoryKind": "experience", "summary": text, "sourceTurnIndices": indices}
    if fragments is not None:
        item["_sourceEvidenceFragmentIds"] = fragments
    if atom is not None:
        item["_atomIds"] = [atom]
    return item


def review(turns, supporting, *, acts=None, atoms=None, omitted=None):
    acts = acts or {}
    payload = {
        "schemaVersion": LIVE_MEMORY_SUPPORT_SCHEMA_VERSION,
        "turnAssessments": [
            {"turnIndex": turn["index"], "speechAct": acts.get(turn["index"], "assertion")}
            for turn in turns
        ],
        "memoryAssessments": [
            {"memoryIndex": idx, "verdict": "supported", "supportingTurnIndices": indices}
            for idx, indices in enumerate(supporting)
        ],
        "omittedFactBearingTurnIndices": omitted or [],
    }
    if atoms is not None:
        payload.update(responsibilityAtomIds=atoms, omittedOwnedAtomIds=[])
    return payload


class AspectAndPassiveConflictTests(unittest.TestCase):
    def validate(self, turns, memories, supporting, **kwargs):
        proof = kwargs.pop("proof", None) or review(turns, supporting)
        proof_before = deepcopy(proof)
        memories_before = deepcopy(memories)
        try:
            kept, _ = validate_live_memory_support_with_coverage(
                turns=turns, memories=memories, review=proof, **kwargs
            )
            return kept
        finally:
            self.assertEqual(proof, proof_before)
            self.assertEqual(memories, memories_before)

    def test_near_miss_placement_rejected_keeps_siblings(self):
        cases = (
            ("我差点把茶罐放在窗台边，幸好扶住了，后来我擦干了水渍。", "我把茶罐放在了窗台边。", "后来我擦干了水渍。"),
            ("我险些把那个棋盘放在湿草地上，我只收走了折叠凳。", "我把棋盘放在了湿草地上。", "我只收走了折叠凳。"),
            ("刚才我差点就把耳机盒放在了鞋柜上，其实我塞进了衣袋。", "我把耳机盒放在了鞋柜上。", "我塞进了衣袋。"),
            ("我差点把备用勺放在了灶台上了，结果我收进了抽屉。", "我把备用勺放在了灶台上。", "我收进了抽屉。"),
            ("我刚才险些把这只铝盒放在了楼梯口，我把门关好了。", "我把铝盒放在了楼梯口。", "我把门关好了。"),
        )
        for source, rejected, kept in cases:
            with self.subTest(source=source):
                turns = [user(0, source)]
                memories = [draft(rejected, [0]), draft(kept, [0])]
                self.assertEqual(self.validate(turns, memories, [[0], [0]]), [memories[1]])

    def test_near_miss_sole_draft_loses_coverage(self):
        for source, wrong in (
            ("我差点把茶罐放在窗台边。", "我把茶罐放在了窗台边。"),
            ("我险些把那双手套放在了长椅上。", "我把手套放在了长椅上。"),
            ("我差点就把账本放在了前台。", "我把账本放在了前台。"),
            ("我差点把那个纸袋放在了门口，幸好另外拎了水壶。", "我把纸袋放在了门口。"),
        ):
            with self.subTest(source=source):
                with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
                    self.validate([user(0, source)], [draft(wrong, [0])], [[0]])

    def test_near_failure_with_completion_rejects_negated_draft(self):
        cases = (
            ("我差点没交上体检表，最后仍交上了体检表，我顺便打印了回执。", "我没交上体检表。", "我顺便打印了回执。"),
            ("我险些没领到演出票，但最后我还是领到了演出票，我坐在靠边。", "我没领到演出票。", "我坐在靠边。"),
            ("我差点没有赶上渡轮，还好最后终于赶上了渡轮，我在甲板吹风。", "我没赶上渡轮。", "我在甲板吹风。"),
            ("我差点没把申请函寄出去，结果最后总算寄出去了，我拍了单号。", "我没把申请函寄出去。", "我拍了单号。"),
        )
        for source, rejected, kept in cases:
            with self.subTest(source=source):
                turns = [user(0, source)]
                memories = [draft(rejected, [0]), draft(kept, [0])]
                self.assertEqual(self.validate(turns, memories, [[0], [0]]), [memories[1]])

    def test_near_failure_sole_negated_draft_loses_coverage(self):
        for source, wrong in (
            ("我差点没领到号码牌，最后依然领到了号码牌。", "我没领到号码牌。"),
            ("我差点没有赶上末趟班车，结果最后还是赶上了末趟班车。", "我没赶上末趟班车。"),
        ):
            with self.subTest(source=source):
                with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
                    self.validate([user(0, source)], [draft(wrong, [0])], [[0]])

    def test_near_miss_and_near_failure_protections(self):
        for source, kept in (
            ("我差点把茶罐放在窗台边，后来还是把茶罐放在了窗台边。", "我把茶罐放在了窗台边。"),
            ("我差点把那个茶罐放在窗台边，后来把那个茶罐放在了窗台边。", "我把茶罐放在了窗台边。"),
            ("昨天我差点把茶罐放在窗台边，今天我把茶罐放在了窗台边。", "今天我把茶罐放在了窗台边。"),
            ("我差点把茶罐放在窗台边，后来把杯垫放在了窗台边。", "我把杯垫放在了窗台边。"),
            ("我差点没交上体检表，最后还是没交上。", "我没交上体检表。"),
            ("我差点没交上体检表，结果最后还是没交上体检表。", "我没交上体检表。"),
            ("我差点没把申请函寄出去，最后还是没寄出去。", "我没把申请函寄出去。"),
            ("昨天我没领到演出票，今天我差点没领到演出票。", "昨天我没领到演出票。"),
            ("我差点把茶罐放在窗台边吗？", "我把茶罐放在了窗台边。"),
            ("如果我差点把茶罐放在窗台边，你会提醒我吗？", "我把茶罐放在了窗台边。"),
            ("老师说“我差点把茶罐放在窗台边”。", "我把茶罐放在了窗台边。"),
        ):
            with self.subTest(source=source):
                memories = [draft(kept, [0])]
                expected = [] if source.endswith("？") else memories
                self.assertEqual(self.validate([user(0, source)], memories, [[0]]), expected)

    def test_demonstrative_omission_actor_swap_rejected_keeps_siblings(self):
        cases = (
            ("表姐把那只保温杯放进了储物柜，我在旁边记了编号。", "我把保温杯放进了储物柜。", "我在旁边记了编号。"),
            ("这位同事拿走了那份巡检单，我留在值班室接电话。", "我拿走了巡检单。", "我留在值班室接电话。"),
            ("叔叔把这根麻绳搬到了后院，我只扫了台阶。", "我把麻绳搬到了后院。", "我只扫了台阶。"),
            ("那位同学把这本词典交给了前台，我回座位收拾书包。", "我把词典交给了前台。", "我回座位收拾书包。"),
        )
        for source, rejected, kept in cases:
            with self.subTest(source=source):
                turns = [user(0, source)]
                memories = [draft(rejected, [0]), draft(kept, [0])]
                self.assertEqual(self.validate(turns, memories, [[0], [0]]), [memories[1]])

    def test_demonstrative_omission_protections(self):
        for source, kept in (
            ("表姐把那只保温杯放进了储物柜，我也把这只保温杯放进了储物柜。", "我把保温杯放进了储物柜。"),
            ("表姐把那只保温杯放进了储物柜，我把另一只保温杯放进了储物柜。", "我把保温杯放进了储物柜。"),
            ("表姐把那只保温杯放进了储物柜，我把别的保温杯放进了储物柜。", "我把保温杯放进了储物柜。"),
            ("表姐把那只保温杯放进了储物柜，我也把一只保温杯放进了储物柜。", "我把保温杯放进了储物柜。"),
            ("昨天表姐把那只保温杯放进了储物柜，今天我把保温杯放进了储物柜。", "今天我把保温杯放进了储物柜。"),
            ("表姐把那只保温杯放进了储物柜，我把水壶放进了储物柜。", "我把水壶放进了储物柜。"),
            ("表姐说“我把那只保温杯放进了储物柜”。", "表姐把保温杯放进了储物柜。"),
        ):
            with self.subTest(source=source):
                memories = [draft(kept, [0])]
                self.assertEqual(self.validate([user(0, source)], memories, [[0]]), memories)

    def test_demonstrative_omission_respects_fragment_scope_and_projection(self):
        turns = [user(0, "表姐把那只保温杯放进了储物柜。"), user(1, "我也把这只保温杯放进了储物柜。")]
        first, second = [item["evidenceId"] for item in build_live_memory_evidence_catalog(turns)]
        both = draft("我把保温杯放进了储物柜。", [3, 4], fragments=[first, second], atom="a")
        self.assertEqual(
            self.validate(
                turns, [both], [[0, 1]],
                proof=review(turns, [[0, 1]], atoms=["a"]),
                responsibility_atom_ids=["a"],
                source_index_by_projected_index={0: 3, 1: 4},
            ),
            [both],
        )
        first_only = draft("我把保温杯放进了储物柜。", [3], fragments=[first], atom="a")
        with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
            self.validate(
                turns, [first_only], [[0]],
                proof=review(turns, [[0]], atoms=["a"]),
                responsibility_atom_ids=["a"],
                source_index_by_projected_index={0: 3, 1: 4},
            )

    def test_agentless_passive_invented_kinship_rejected_keeps_siblings(self):
        cases = (
            ("花盆被碰倒了，我把土扫进了撮箕。", "花盆被弟弟碰倒了。", "我把土扫进了撮箕。"),
            ("茶壶被收进了橱柜，我只擦了台面。", "妈妈把茶壶收进了橱柜。", "我只擦了台面。"),
            ("那个铁盒被打开了，我关掉了廊灯。", "哥哥打开了铁盒。", "我关掉了廊灯。"),
            ("门铃被按响了，我站起身走去玄关。", "门铃被我姐按响了。", "我站起身走去玄关。"),
        )
        for source, rejected, kept in cases:
            with self.subTest(source=source):
                turns = [user(0, source)]
                memories = [draft(rejected, [0]), draft(kept, [0])]
                self.assertEqual(self.validate(turns, memories, [[0], [0]]), [memories[1]])

    def test_agentless_passive_sole_draft_loses_coverage(self):
        for source, wrong in (
            ("陶碗被摔裂了。", "陶碗被表妹摔裂了。"),
            ("那把木梳被放到了抽屉里。", "木梳被阿姨放到了抽屉里。"),
            ("阳台灯被关掉了。", "爸爸关掉了阳台灯。"),
            ("纸箱被搬进了隔间。", "叔叔把纸箱搬进了隔间。"),
        ):
            with self.subTest(source=source):
                with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
                    self.validate([user(0, source)], [draft(wrong, [0])], [[0]])

    def test_agentless_passive_protections(self):
        for source, kept in (
            ("花盆被弟弟碰倒了。", "花盆被弟弟碰倒了。"),
            ("花盆被我弟碰倒了。", "花盆被弟弟碰倒了。"),
            ("花盆被碰倒了，弟弟刚才从阳台走过。", "花盆被弟弟碰倒了。"),
            ("花盆被碰倒了，他站在门边。", "花盆被弟弟碰倒了。"),
            ("昨天花盆被碰倒了。", "今天花盆被弟弟碰倒了。"),
            ("花盆被碰倒了。", "瓷杯被弟弟碰倒了。"),
            ("花盆被碰倒了。", "花盆被弟弟擦干净了。"),
            ("如果花盆被碰倒了，就先扶起来。", "花盆被弟弟碰倒了。"),
            ("花盆被碰倒了吗？", "花盆被弟弟碰倒了。"),
            ("他说“花盆被碰倒了”。", "花盆被弟弟碰倒了。"),
            ("床上的被子叠好了。", "床上的被子被弟弟叠好了。"),
            ("花盆被人碰倒了。", "花盆被弟弟碰倒了。"),
        ):
            with self.subTest(source=source):
                memories = [draft(kept, [0])]
                expected = [] if source.endswith("？") else memories
                self.assertEqual(self.validate([user(0, source)], memories, [[0]]), expected)

        # Unambiguous "其他" must not trigger pronoun abstention ("他" inside "其他").
        with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
            self.validate(
                [user(0, "花瓶被碰倒了，其他东西没事。")],
                [draft("花瓶被弟弟碰倒了。", [0])],
                [[0]],
            )

    def test_agentless_passive_adjacent_correction_and_second_fragment_protect(self):
        turns = [user(0, "花盆被碰倒了。"), user(1, "我刚说错了，是弟弟碰倒的。")]
        memories = [draft("花盆被弟弟碰倒了。", [0]), draft("是弟弟碰倒的。", [1])]
        self.assertEqual(self.validate(turns, memories, [[0], [1]], proof=review(turns, [[0], [1]], acts={1: "correction"})), memories)

        first, second = [item["evidenceId"] for item in build_live_memory_evidence_catalog(turns)]
        combined = draft("花盆被弟弟碰倒了。", [0, 1], fragments=[first, second])
        self.assertEqual(self.validate(turns, [combined], [[0, 1]], proof=review(turns, [[0, 1]], acts={1: "correction"})), [combined])


class ExtendedAspectAndPassiveTests(unittest.TestCase):
    def validate(self, turns, memories, supporting, **kwargs):
        proof = kwargs.pop("proof", None) or review(turns, supporting)
        proof_before = deepcopy(proof)
        memories_before = deepcopy(memories)
        try:
            kept, _ = validate_live_memory_support_with_coverage(
                turns=turns, memories=memories, review=proof, **kwargs
            )
            return kept
        finally:
            self.assertEqual(proof, proof_before)
            self.assertEqual(memories, memories_before)

    def test_classifier_ba_agentless_passive_rejected_and_protected(self):
        cases = (
            ("这把剪刀被收进了工具盒，我擦了桌角。", "剪刀被表哥收进了工具盒。", "我擦了桌角。"),
            ("昨晚那把钥匙被放到柜台上了，我关好了窗。", "昨晚钥匙被舅舅放到柜台上了。", "我关好了窗。"),
        )
        for source, rejected, kept in cases:
            with self.subTest(source=source):
                turns = [user(0, source)]
                memories = [draft(rejected, [0]), draft(kept, [0])]
                self.assertEqual(self.validate(turns, memories, [[0], [0]]), [memories[1]])

        for source, wrong in (
            ("那把折扇被放到了书架上。", "折扇被姑姑放到了书架上。"),
            ("一把竹扫帚被靠在了墙根。", "一把竹扫帚被爸爸靠在了墙根。"),
            ("这把雨伞被拿走了。", "阿姨拿走了这把雨伞。"),
        ):
            with self.subTest(source=source, wrong=wrong):
                with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
                    self.validate([user(0, source)], [draft(wrong, [0])], [[0]])

        for source, kept in (
            ("这把剪刀被表哥收进了工具盒。", "剪刀被表哥收进了工具盒。"),
            ("那把折扇被放到了书架上，另一把在桌上。", "折扇被姑姑放到了书架上。"),
            ("昨晚那把钥匙被放到柜台上了。", "今晚钥匙被舅舅放到柜台上了。"),
            ("如果那把折扇被放到了书架上，就告诉我。", "折扇被姑姑放到了书架上。"),
            ("那把折扇被放到了书架上吗？", "折扇被姑姑放到了书架上。"),
            ("那把折扇被人放到了书架上。", "折扇被姑姑放到了书架上。"),
            ("妈妈说“那把折扇被放到了书架上”。", "折扇被姑姑放到了书架上。"),
            ("那把折扇被放到了书架上，他刚好经过门口。", "折扇被姑姑放到了书架上。"),
        ):
            with self.subTest(source=source, kept=kept):
                memories = [draft(kept, [0])]
                expected = [] if source.endswith("？") else memories
                self.assertEqual(self.validate([user(0, source)], memories, [[0]]), expected)

    def test_background_near_miss_placement_rejected_and_protected(self):
        cases = (
            ("昨晚退房检查时我差点把房卡落在床头柜，幸好拿回来了，后来我寄存了行李。", "昨晚退房时我把房卡落在了床头柜。", "后来我寄存了行李。"),
            ("昨天下午收拾书包时我差点把那只录音笔落在会议桌，结果我顺手关了灯。", "昨天下午收拾时我把录音笔落在了会议桌。", "结果我顺手关了灯。"),
        )
        for source, rejected, kept in cases:
            with self.subTest(source=source):
                turns = [user(0, source)]
                memories = [draft(rejected, [0]), draft(kept, [0])]
                self.assertEqual(self.validate(turns, memories, [[0], [0]]), [memories[1]])

        for source, wrong in (
            ("今天早上整理包裹时，我差点把证件落在玄关鞋柜，还好回头找到了。", "今天早上整理时我把证件落在了玄关鞋柜。"),
            ("昨晚我搬运器材时，差点把扳手落在货架上。", "昨晚搬运器材时我把扳手落在了货架上。"),
            ("昨晚退房检查时我差点把房卡落在床头柜，幸好没有丢。", "昨晚退房时弟弟把房卡落在了床头柜。"),
            ("昨晚退房检查时他差点把房卡落在床头柜。", "昨晚退房时我把房卡落在了床头柜。"),
        ):
            with self.subTest(source=source, wrong=wrong):
                with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
                    self.validate([user(0, source)], [draft(wrong, [0])], [[0]])

        for source, kept in (
            ("昨晚退房检查时我差点把房卡落在床头柜，后来还是把房卡落在了床头柜。", "昨晚退房时我把房卡落在了床头柜。"),
            ("昨晚退房检查时我把房卡落在了床头柜。", "昨晚退房时我把房卡落在了床头柜。"),
            ("昨天退房检查时，我差点把房卡落在床头柜。", "今天退房时我把房卡落在了床头柜。"),
            ("昨晚退房检查时我差点把房卡落在床头柜。", "昨晚乘车时我把房卡落在了床头柜。"),
            ("昨晚退房检查时我差点把房卡落在床头柜。", "昨晚退房时我把胸牌落在了床头柜。"),
            ("如果昨晚退房检查时我差点把房卡落在床头柜，就提醒我。", "昨晚退房时我把房卡落在了床头柜。"),
            ("昨晚退房检查时我差点把房卡落在床头柜吗？", "昨晚退房时我把房卡落在了床头柜。"),
            ("同事说“昨晚退房检查时我差点把房卡落在床头柜”。", "昨晚退房时我把房卡落在了床头柜。"),
            ("昨晚退房检查时我差点把房卡落在床头柜，今天退房时我把房卡落在了床头柜。", "今天退房时我把房卡落在了床头柜。"),
            ("昨晚整理小时报时我差点把房卡落在床头柜。", "昨晚整理时我把房卡落在了床头柜。"),
        ):
            with self.subTest(source=source, kept=kept):
                memories = [draft(kept, [0])]
                expected = [] if source.endswith("？") else memories
                self.assertEqual(self.validate([user(0, source)], memories, [[0]]), expected)

    def test_fronted_near_failure_with_completion_rejected_and_protected(self):
        turns = [user(0, "昨天上午那份报销单我差点没盖章，最后还是盖章了，我顺便归档了票据。")]
        memories = [draft("昨天上午我没盖章那份报销单。", [0]), draft("我顺便归档了票据。", [0])]
        self.assertEqual(self.validate(turns, memories, [[0], [0]]), [memories[1]])

        for source, wrong in (
            ("今天下午那批样品我差点没检查完，还好最后总算检查完了。", "今天下午我没检查完那批样品。"),
            ("昨晚那趟班车我差点没赶上，最终终于赶上了。", "昨晚我没赶上那趟班车。"),
            ("刚才那个包裹我差点没签收，结果还是签收了。", "刚才我没签收包裹。"),
            ("昨天下午那份声明，我差点没提交，还好最后还是提交了。", "昨天下午我没把那份声明提交。"),
            ("昨晚那把折伞我差点没带，幸好最后还是带了。", "昨晚我没带那把折伞。"),
            ("昨晚那份声明他差点没提交，最后还是提交了。", "昨晚我没提交那份声明。"),
        ):
            with self.subTest(source=source, wrong=wrong):
                with self.assertRaisesRegex(LiveMemoryContractFailure, "factWithoutFinalDraft"):
                    self.validate([user(0, source)], [draft(wrong, [0])], [[0]])

        for source, kept in (
            ("昨天上午那份报销单我差点没盖章，最后还是没盖章。", "昨天上午我没盖章那份报销单。"),
            ("昨天上午那份报销单我差点没盖章，最后还是盖章了，后来其实没盖章。", "昨天上午我没盖章那份报销单。"),
            ("昨天上午那份报销单我差点没盖章，最后还是没能盖章。", "昨天上午我没盖章那份报销单。"),
            ("昨天上午那份报销单我差点没盖章。", "昨天上午我没盖章那份报销单。"),
            ("昨天上午那份报销单我差点没盖章，我顺便喝了杯水。", "昨天上午我没盖章那份报销单。"),
            ("昨天上午那份报销单我差点没盖章，如果最后还是盖章了就安心了。", "昨天上午我没盖章那份报销单。"),
            ("昨天上午那份报销单我差点没盖章，最后还是他盖章了。", "昨天上午我没盖章那份报销单。"),
            ("昨天上午那份报销单我差点没盖章，最后还是盖章了。", "今天上午我没盖章那份报销单。"),
            ("昨天上午那份报销单我差点没盖章，最后还是盖章了。", "昨天上午我盖章了那份报销单。"),
            ("昨天上午那份报销单我差点没盖章，最后还是盖章了，另一份没盖章。", "昨天上午我没盖章报销单。"),
            ("老师说“昨天上午那份报销单我差点没盖章，最后还是盖章了”。", "昨天上午我没盖章那份报销单。"),
            ("昨天上午那份报销单我差点没盖章，最后还是盖章了吗？", "昨天上午我没盖章那份报销单。"),
            ("昨天上午那份报销单我差点没盖章，好像最后还是盖章了。", "昨天上午我没盖章那份报销单。"),
        ):
            with self.subTest(source=source, kept=kept):
                memories = [draft(kept, [0])]
                expected = [] if source.endswith("？") else memories
                self.assertEqual(self.validate([user(0, source)], memories, [[0]]), expected)


if __name__ == "__main__":
    unittest.main()
