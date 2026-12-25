import unittest

from app.services.owner_truth_live_memory_support import (
    _EVENT_MULTI_TIME,
    _EVENT_SELF_WITH_TIME,
)


def _matches_single_event_self(sel_text: str) -> bool:
    head = _EVENT_SELF_WITH_TIME.match(sel_text)
    if head is None:
        return False
    return _EVENT_MULTI_TIME.search(sel_text[head.end():]) is None


class TestTimeBound(unittest.TestCase):
    def test_valid_single_time_expressions(self) -> None:
        cases = [
            "我刚才",
            "我刚才吃饭了",
            "刚才我吃饭了",
            "我刚刚回来",
            "我昨天",
            "昨天下午我",
            "昨天下午我去开会",
            "我昨天下午3点开会",
            "2025年3月5日上午十点半我去",
            "我3月5日晚上8点20分提交",
            "上周一我去了",
            "我周一上午九点面试",
            "我昨晚8点回家",
            "今晚我加班",
            "下午3点我出去",
            "我下午出去",
            "我3点半出发",
            "8点我起床",
        ]
        for text in cases:
            with self.subTest(sel_text=text):
                self.assertTrue(_matches_single_event_self(text))

    def test_rejects_repeated_dates(self) -> None:
        cases = [
            "昨天今天我去",
            "我昨天今天去",
            "1月1日1月2日我去",
            "我1月1日1月2日去",
            "上周一本周二我开会",
            "我上周一本周二开会",
            "2025年1月1日2025年1月2日我去",
            "我2025年1月1日2025年1月2日去",
            "昨天昨晚我没睡",
            "我昨天昨晚没睡",
            "昨天下午3点今天早上8点我去",
            "我昨天下午3点今天早上8点去",
            "昨天" * 50 + "我",
            "我" + "昨天" * 50,
        ]
        for text in cases:
            with self.subTest(sel_text=text):
                self.assertFalse(_matches_single_event_self(text))

    def test_rejects_duplicate_period_clock_or_bad_order(self) -> None:
        cases = [
            "昨天上午下午我去",
            "昨晚下午我去",
            "昨天3点5点我去",
            "下午昨天我去",
            "刚才昨天我去",
            "我刚才昨天去",
        ]
        for text in cases:
            with self.subTest(sel_text=text):
                self.assertFalse(_matches_single_event_self(text))

    def test_rejects_multi_time_markers_after_head(self) -> None:
        cases = [
            "我昨天起就开始",
            "我昨天到今天没睡",
            "我3点到5点开会",
            "我刚才连着发了三条",
        ]
        for text in cases:
            with self.subTest(sel_text=text):
                head = _EVENT_SELF_WITH_TIME.match(text)
                self.assertIsNotNone(head)
                self.assertIsNotNone(_EVENT_MULTI_TIME.search(text[head.end():]))

    def test_rejects_missing_time_or_non_single_self(self) -> None:
        cases = [
            "我去吃饭",
            "我",
            "我们昨天去了",
            "昨天我们去了",
            "我的昨天",
            "昨天我和他去了",
            "昨天去吃饭",
        ]
        for text in cases:
            with self.subTest(sel_text=text):
                self.assertFalse(_matches_single_event_self(text))


    def test_accepts_non_range_words_starting_with_qi(self) -> None:
        cases = [
            "8点我起床",
            "我8点起床了",
            "8点我起来了",
            "下午我起草方案",
            "昨天我起码吃了三顿",
            "刚才我起先没注意",
            "昨天我起到了关键作用",
            "8点我起都起不来",
            "昨天我起点不高",
        ]
        for text in cases:
            with self.subTest(sel_text=text):
                head = _EVENT_SELF_WITH_TIME.match(text)
                self.assertIsNotNone(head)
                self.assertIsNone(_EVENT_MULTI_TIME.search(text[head.end():]))

    def test_rejects_range_and_continuation_qi_after_head(self) -> None:
        cases = [
            "我昨天起",
            "我昨天起，不再熬夜",
            "我8点起至10点",
            "我8点起到10点",
            "我3月5日起到月底",
            "我昨天起到现在",
            "我8点起每天跑步",
            "我昨天起一直下雨",
            "我8点起-10点",
        ]
        for text in cases:
            with self.subTest(sel_text=text):
                head = _EVENT_SELF_WITH_TIME.match(text)
                self.assertIsNotNone(head)
                self.assertIsNotNone(_EVENT_MULTI_TIME.search(text[head.end():]))


if __name__ == "__main__":
    unittest.main()
