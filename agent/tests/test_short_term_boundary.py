"""단기 층 경계 테스트(2027-01-02 유휴 감사).

기존 문제: 오래된·날짜 없는 일봉이 PASS, NaN 종가·거래대금이
크래시, 거래대금 0이면 유동성 상한 소실, 모르는 decision 통과.
"""
import os
import sys
import unittest
from datetime import date, timedelta

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from short_term import (  # noqa: E402
    apply_short_term, check_short_term, evaluate, parse_bars)

TODAY = date(2027, 1, 4)  # 개장일. 마지막 완성 봉은 2026-12-30


def flat(n=70, last=date(2026, 12, 30), price=10_000, tv=1e10):
    return [{"date": (last - timedelta(days=n - 1 - i)).strftime("%Y%m%d"),
             "close": float(price), "volume": 1e6, "trading_value": tv}
            for i in range(n)]


class FreshnessTest(unittest.TestCase):
    def test_holiday_gap_passes_but_stale_defers(self):
        self.assertEqual(evaluate(flat(), today=TODAY)["decision"], "PASS")
        stale = flat(last=date(2026, 12, 1))
        v = evaluate(stale, today=TODAY)
        self.assertEqual(v["decision"], "DEFER")
        self.assertIn("오래돼", v["reasons"][0])

    def test_dateless_and_invalid_bars_defer(self):
        b = flat()
        b[-1] = dict(b[-1], date="")
        self.assertEqual(evaluate(b, today=TODAY)["decision"], "DEFER")
        b = flat()
        b[-1] = dict(b[-1], close=float("nan"))
        self.assertEqual(evaluate(b, today=TODAY)["decision"], "DEFER")
        b = flat()
        b[-2] = dict(b[-2], close=0.0)
        self.assertEqual(evaluate(b, today=TODAY)["decision"], "DEFER")

    def test_long_gap_before_last_bar_defers(self):
        b = flat(last=date(2026, 12, 10))
        b.append({"date": "20261230", "close": 10_000.0,
                  "volume": 1e6, "trading_value": 1e10})
        self.assertEqual(evaluate(b, today=TODAY)["decision"], "DEFER")

    def test_unsorted_bars_sorted(self):
        v = evaluate(flat()[::-1], today=TODAY)
        self.assertEqual(v["decision"], "PASS")
        self.assertEqual(v["indicators"]["last_date"], "20261230")


class ParseBarsBoundaryTest(unittest.TestCase):
    def test_nan_inf_and_bad_dates_dropped(self):
        rows = [{"dt": "20261230", "cur_prc": "nan"},
                {"dt": "20261229", "cur_prc": "inf"},
                {"dt": "20260230", "cur_prc": "10000"},
                {"cur_prc": "10000"},
                {"dt": "2026-12-28", "cur_prc": "1+2"},
                {"dt": "20261227", "cur_prc": "10000", "trde_qty": "10"}]
        out = parse_bars(rows)
        self.assertEqual([b["date"] for b in out], ["20261227"])

    def test_mixed_date_formats_sort_by_date(self):
        rows = [{"dt": "2026-12-30", "cur_prc": "9000"},
                {"dt": "20261229", "cur_prc": "10000"}]
        self.assertEqual([b["date"] for b in parse_bars(rows)],
                         ["20261229", "20261230"])


class LiquidityCapTest(unittest.TestCase):
    def test_zero_trading_value_defers_and_tiny_caps_at_zero(self):
        # 전일 거래대금 0은 정지 가능성이라 연기한다.
        self.assertEqual(evaluate(flat(tv=0), today=TODAY)["decision"],
                         "DEFER")
        # 평균 거래대금이 아주 작으면 상한은 0원이다(None 아님).
        v = evaluate(flat(tv=100), today=TODAY)
        self.assertEqual(v["decision"], "PASS")
        self.assertEqual(v["order_cap_krw"], 0)


class ApplyBoundaryTest(unittest.TestCase):
    def test_unknown_decision_blocks(self):
        for verdict in ({"decision": "defer"}, {"decision": "PASS ",
                         "multiplier": 1.0}, {"multiplier": 1.0}, "PASS"):
            self.assertEqual(apply_short_term(10.0, 1_000_000, verdict),
                             (0.0, 0))

    def test_broken_multiplier_or_cap_blocks(self):
        for verdict in (
                {"decision": "PASS", "multiplier": float("nan")},
                {"decision": "PASS", "multiplier": float("inf")},
                {"decision": "PASS", "multiplier": "2"},
                {"decision": "PASS", "multiplier": 1.0,
                 "order_cap_krw": "abc"},
                {"decision": "PASS", "multiplier": 1.0,
                 "order_cap_krw": -1}):
            self.assertEqual(apply_short_term(10.0, 1_000_000, verdict),
                             (0.0, 0))

    def test_none_verdict_is_plan_mode_passthrough(self):
        self.assertEqual(apply_short_term(10.0, 1_000_000, None),
                         (10.0, 1_000_000))

    def test_negative_weight_or_amount_blocks(self):
        verdict = {"decision": "PASS", "multiplier": 1.0}
        self.assertEqual(apply_short_term(-5.0, 100, verdict), (0.0, 0))
        self.assertEqual(apply_short_term(5.0, -100, verdict), (0.0, 0))


class CheckShortTermTest(unittest.TestCase):
    def test_today_injected_and_failure_defers(self):
        class Client:
            def daily_bars(self, code):
                if code == "000001":
                    return flat()
                raise RuntimeError("429")
        out = check_short_term(Client(), ["000001", "000002", "000001"],
                               today=TODAY)
        self.assertEqual(out["000001"]["decision"], "PASS")
        self.assertEqual(out["000002"]["decision"], "DEFER")



class ReviewRegressionTest(unittest.TestCase):
    """클로드·챗지피티 검수 지적 회귀."""

    def test_parse_damage_reaches_evaluate(self):
        # 정상 69봉 + 마지막 봉 종가 깨짐 -> PASS가 아니라 DEFER
        rows = [{"dt": b["date"], "cur_prc": str(int(b["close"])),
                 "trde_qty": "1000000", "trde_prica": "10000"}
                for b in flat(69)]
        rows.append({"dt": "20261230", "cur_prc": "",
                     "trde_qty": "1000000"})
        v = evaluate(parse_bars(rows), today=TODAY)
        self.assertEqual(v["decision"], "DEFER")

    def test_exact_thresholds_defer(self):
        for last in (9300, 11000):  # 정확히 -7%, +10%
            b = flat()
            b[-1] = dict(b[-1], close=float(last))
            self.assertEqual(evaluate(b, today=TODAY)["decision"],
                             "DEFER", last)
        b = flat()  # 5일 정확히 -12%: 10000 -> 8800 (전일은 -1% 수준)
        for i, c in enumerate([9700, 9400, 9100, 8899, 8800]):
            b[-5 + i] = dict(b[-5 + i], close=float(c))
        self.assertEqual(evaluate(b, today=TODAY)["decision"], "DEFER")

    def test_calendar_missing_day_defers(self):
        b = flat()
        calendar = [x["date"] for x in b]
        del b[-3]  # 거래일 하나 누락
        v = evaluate(b, today=TODAY, calendar=calendar)
        self.assertEqual(v["decision"], "DEFER")
        self.assertIn("누락", v["reasons"][0])

    def test_cap_scales_weight_and_rounding_never_grows(self):
        w, amt = apply_short_term(10.0, 1_000_000,
                                  {"decision": "PASS", "multiplier": 1.0,
                                   "order_cap_krw": 0})
        self.assertEqual((w, amt), (0.0, 0))
        w, _ = apply_short_term(1.006, 250_000,
                                {"decision": "PASS", "multiplier": 1.0,
                                 "order_cap_krw": 10_000_000})
        self.assertEqual(w, 1.0)

    def test_explicit_null_fields_are_damage(self):
        rows = [{"dt": b["date"], "cur_prc": str(int(b["close"])),
                 "trde_qty": "1000000", "trde_prica": "10000"}
                for b in flat()]
        rows[-1] = dict(rows[-1], trde_prica=None)
        self.assertEqual(evaluate(parse_bars(rows), today=TODAY)["decision"],
                         "DEFER")
        rows[-1] = dict(rows[-1], trde_prica="10000", trde_qty=None)
        self.assertEqual(evaluate(parse_bars(rows), today=TODAY)["decision"],
                         "DEFER")

    def test_conflicting_duplicate_date_defers(self):
        b = flat()
        b.append(dict(b[-1], close=9000.0))
        self.assertEqual(evaluate(b, today=TODAY)["decision"], "DEFER")

    def test_calendar_checked_recorded(self):
        b = flat()
        v = evaluate(b, today=TODAY, calendar=[x["date"] for x in b])
        self.assertTrue(v["calendar_checked"])
        self.assertFalse(evaluate(b, today=TODAY)["calendar_checked"])


if __name__ == "__main__":
    unittest.main()
