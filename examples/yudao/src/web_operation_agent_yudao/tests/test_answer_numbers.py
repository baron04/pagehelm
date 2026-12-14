"""Stated-value extraction and tracing over plain text; no model, no browser."""
import unittest

from web_operation_agent_yudao.reads.answer_numbers import answer_numbers, untraced


class AnswerNumbersTests(unittest.TestCase):
    def test_extraction_normalizes_values_and_skips_non_values(self):
        cases = [
            ("合计 2,440.80 元，共 12 条，税率 13%，库存 24 个", ["2440.8", "12", "13", "24"]),
            ("¥2,440.80 和 +5 与 −3 以及 -0.50", ["2440.8", "5", "-3", "-0.5"]),
            ("共 12 条；12 条已核对", ["12"]),
            ("2026-10-17 14:30 下单，编号 CG2026100004，电话 13800138000", []),
            ("详情见 /crm/customer/detail/1024 与 https://synthetic.test/orders/7?page=2", []),
            ("第 2 页如下：\n1. 甲\n2. 乙\n第3名是乙", []),
            ("第 11 – 20 条，共10条，金额100至200元", ["10", "100", "200"]),
        ]
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(answer_numbers(text), expected)

    def test_tracing_checks_sources_signs_and_mixed_codes(self):
        cases = [
            ("合计 2440.8 元，共 12 条", ('{"price": 2440.80}', "total=12"), ()),
            ("合计 4,999 元", ("total=12", '{"price": 2440.80}'), ("4,999",)),
            ("退货 -500 元", ("500",), ("-500",)),
            ("余额负 500 元", ("balance=-500",), ()),
            ("负500元", ("balance=500",), ("-500",)),
            ("2026-10-19T10:00:00+08:00", (), ()),
            ("结果如下：\n1、已完成\n2）待处理", ("total=0",), ()),
            ("结果 3.14", ("total=0",), ("3.14",)),
            ("paid 12345", ("total=0",), ("12345",)),
            ("id：12345", ("total=0",), ()),
            ("PO202610000085的供应商", ('{"no":"PO202610000085"}',), ()),
            ("PO2026100085的供应商", ('{"no":"PO202610000085"}',), ("PO2026100085",)),
            ("PO0002.", ("PO000002",), ("PO0002",)),
            ("SKU.0002.", ("SKU.0002",), ()),
        ]
        for answer, sources, expected in cases:
            with self.subTest(answer=answer):
                self.assertEqual(untraced(answer, sources), expected)


if __name__ == "__main__":
    unittest.main()
