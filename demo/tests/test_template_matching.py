"""Template labels must be matched without a model or positional guesses."""
import unittest

from backend.template_matching import align_rows, match_headers


class HeaderMatchingTests(unittest.TestCase):
    def test_bilingual_grouped_headers_and_punctuation(self):
        pairs = {" ＯＲＤＥＲ－ＮＯ. ": "订单编号", "E-mail\n Address": "电子邮箱",
                 "金额（Amount）": "Amount", "Qty.": "数 量", "本月 / 成本": "This Month / Cost",
                 "Unit Price": "单价", "客户名称": "Customer_Name"}
        self.assertEqual(match_headers(pairs, reversed(list(pairs.values()))), pairs)

    def test_exact_matches_win_and_ambiguous_candidates_are_not_guessed(self):
        self.assertEqual(match_headers(["金额", "Amount"], ["amount ", "Amount"]), {"Amount": "Amount", "金额": "amount "})
        self.assertEqual(match_headers(["客户名称"], ["Customer name", "Client name"]), {})
        self.assertEqual(match_headers(["客户名称", "客户"], ["Customer"]), {})
        self.assertEqual(match_headers(["ID", "金额", "增长", "数量", "Price", "Revenue"],
                                       ["Order ID", "金额（万元）", "增长%", "总数量", "Price change", "Last month / Revenue"]), {})

    def test_mixed_row_keys_preserve_zero_and_false_without_reusing_a_field(self):
        rows = [{"市": "X"}, {" City ": "A", "数量": 0}, {"城市": "B", "Qty": {"value": False}}, {}]
        self.assertEqual(list(align_rows(rows, ["City", "Quantity"])),
                         [{}, {"City": "A", "Quantity": "0"}, {"City": "B", "Quantity": "False"}, {}])
