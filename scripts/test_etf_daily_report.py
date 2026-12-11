"""Regression checks for the daily, conditional price overview."""

from copy import deepcopy
import unittest

from etf_daily_report import merge_holdings, overview_price_plan, overview_sort_key


class PriceOverviewTests(unittest.TestCase):
    def test_merged_analysis_order_matches_overview_order(self):
        funds = [
            {"id": "A", "holdings": [
                {"id": "1001", "name": "Single", "w": 20, "shares": 1},
                {"id": "1002", "name": "Shared", "w": 2, "shares": 1},
                {"id": "1003", "name": "Shared heavier", "w": 3, "shares": 1}]},
            {"id": "B", "holdings": [
                {"id": "1002", "name": "Shared", "w": 1, "shares": 1},
                {"id": "1003", "name": "Shared heavier", "w": 1, "shares": 1}]},
        ]
        analysis = merge_holdings(funds)
        self.assertEqual([item["id"] for item in analysis], ["1003", "1002", "1001"])
        self.assertEqual(analysis, sorted(analysis, key=overview_sort_key))

    def test_overview_prioritizes_etf_count_then_weight_then_code(self):
        def stock(code, weights):
            return {"id": code, "funds": [
                {"id": str(i), "w": weight, "shares": 1} for i, weight in enumerate(weights)]}
        rows = [stock("1001", [20]), stock("1002", [1, 2]),
                stock("1004", [3, 2]), stock("1003", [3, 1])]
        rows[0]["funds"].append({"id": "empty", "w": 99, "shares": 0})
        self.assertEqual([row["id"] for row in sorted(rows, key=overview_sort_key)],
                         ["1003", "1004", "1002", "1001"])

    def stock(self):
        return {
            "cases": [(100, 28), (120, 30), (140, 35)],
            "entry_plan": {"lower": None, "buy_limit": None},
            "trade": ("偏貴", "觀望", 4000, 3700, ""),
            "day": "2026-12-10", "listing": "上市",
            "forward_eps": True, "multiple": "本益比",
        }

    def test_expensive_stock_gets_a_new_paired_entry_and_stop(self):
        plan = overview_price_plan(self.stock())
        self.assertEqual((plan["lower"], plan["upper"], plan["stop"]), (2380, 2520, 2210))
        self.assertEqual(plan["targets"], [2800, 3600, 4900])
        self.assertEqual(plan["status"], "條件試算*")
        self.assertLess(plan["stop"], plan["lower"])

    def test_next_day_forecasts_recalculate_all_prices(self):
        today = self.stock()
        tomorrow = deepcopy(today)
        tomorrow["day"] = "2026-12-11"
        tomorrow["cases"] = [(110, 28), (130, 30), (150, 35)]
        first, second = map(overview_price_plan, (today, tomorrow))
        for key in ("lower", "upper", "stop", "targets"):
            self.assertNotEqual(first[key], second[key], key)

    def test_existing_qualified_plan_keeps_its_supported_stop(self):
        item = self.stock()
        item["entry_plan"] = {"lower": 2500, "buy_limit": 2550}
        item["trade"] = ("便宜", "等承接", 2550, 2400, "有前低依據")
        plan = overview_price_plan(item)
        self.assertEqual((plan["lower"], plan["upper"], plan["stop"]), (2500, 2550, 2400))
        self.assertEqual(plan["status"], "既有方案")

    def test_unverified_estimates_remain_identified(self):
        item = self.stock()
        item["valuation_review"] = "待核對景氣循環獲利"
        self.assertEqual(overview_price_plan(item)["status"], "待複核*")
        del item["valuation_review"]
        item["forward_eps"] = False
        self.assertEqual(overview_price_plan(item)["status"], "待複核*")

    def test_missing_or_nonpositive_targets_do_not_create_prices(self):
        for cases in ([], [(100, 28)], [(0, 28), (120, 30), (140, 35)]):
            with self.subTest(cases=cases):
                item = self.stock()
                item["cases"] = cases
                plan = overview_price_plan(item)
                self.assertEqual(plan["status"], "資料待補")
                self.assertTrue(all(plan[key] is None for key in ("lower", "upper", "stop")))


if __name__ == "__main__":
    unittest.main()
