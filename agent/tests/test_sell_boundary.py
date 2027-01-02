import os
import sys
import unittest
from datetime import date, datetime

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from sell_rules import evaluate_holding, plan_sells  # noqa: E402

TODAY = date(2027, 1, 4)
NAN = float("nan")
INF = float("inf")


def holding(**kw):
    h = {"stock_code": "000001", "corp_name": "x", "qty": 10,
         "eval_amount": 500_000, "current_price": 50_000,
         "purchase_date": "2026-12-01",
         "normal_target_weight_pct": 5.0, "capital_krw": 10_000_000}
    h.update(kw)
    return h


def ev(**kw):
    return evaluate_holding(kw.pop("h", holding()),
                            kw.pop("score", {"band": "safe", "z2": 3}),
                            kw.pop("disclosure", None),
                            kw.pop("short_term", None),
                            today=TODAY, **kw)


class SellBoundaryTest(unittest.TestCase):
    def test_broken_qty_holds_with_alert_not_crash(self):
        for q in (NAN, INF, 10.9, True, "열"):
            p = ev(h=holding(qty=q), score={"band": "critical"})
            self.assertEqual((p["decision"], p["sell_qty"]), ("HOLD", 0))
            self.assertTrue(p["alert"])

    def test_band_case_and_space_normalized(self):
        for b in ("Critical", " critical ", "DISTRESS"):
            p = ev(score={"band": b})
            self.assertEqual(p["decision"], "SELL_ALL")

    def test_unknown_band_string_is_no_data(self):
        p = ev(score={"band": "watch"})
        self.assertEqual(p["reason_code"], "no_sell_no_data")

    def test_audit_class_case_normalized(self):
        p = ev(score={"band": "safe", "audit_opinion_class": "Disclaimer"})
        self.assertEqual(p["reason_code"], "sell_critical")

    def test_broken_severity_rows_alert_not_crash(self):
        for events in ([{"severity": NAN}], ["x"], "abc"):
            p = ev(disclosure={"warning": 0, "events": events})
            self.assertEqual(p["decision"], "HOLD")
            self.assertTrue(p["alert"])

    def test_severity3_unknown_date_sells(self):
        p = ev(disclosure={"warning": 0, "events": [
            {"severity": 3, "event_type": "rehab"}]})
        self.assertEqual(p["reason_code"], "sell_severity3")

    def test_future_purchase_date_does_not_hide_severity3(self):
        p = ev(h=holding(purchase_date="2027-02-01"),
               disclosure={"warning": 0, "events": [
                   {"severity": 3, "event_dt": "2027-01-03",
                    "event_type": "rehab"}]})
        self.assertEqual(p["decision"], "SELL_ALL")
        self.assertTrue(p["alert"])

    def test_non_dict_inputs_alert_not_crash(self):
        p = evaluate_holding(None, "critical", ["x"], "y", today=TODAY)
        self.assertEqual(p["decision"], "HOLD")
        self.assertTrue(p["alert"])

    def test_drawdown_string_and_inf(self):
        grey = {"band": "grey"}
        p = ev(score=grey, disclosure={"warning": 0, "events": []},
               short_term={"indicators": {"drawdown_60d_pct": "-40"}})
        self.assertEqual(p["reason_code"], "reduce_drawdown_grey")
        p = ev(score=grey, disclosure={"warning": 0, "events": []},
               short_term={"indicators": {"drawdown_60d_pct": -INF}})
        self.assertEqual(p["decision"], "HOLD")

    def test_broken_normal_target_alerts(self):
        for nt in (NAN, INF, 500):
            p = ev(h=holding(normal_target_weight_pct=nt),
                   disclosure={"warning": 2, "events": []})
            self.assertEqual(p["reason_code"],
                             "hold_no_normal_target_alert")

    def test_broken_current_weight_recomputed(self):
        for cw in (NAN, INF, -5):
            p = ev(h=holding(current_weight_pct=cw),
                   disclosure={"warning": 2, "events": []})
            self.assertEqual(p["decision"], "REDUCE")

    def test_broken_capital_alerts(self):
        for cap in (INF, -10_000_000):
            p = ev(h=holding(capital_krw=cap),
                   disclosure={"warning": 2, "events": []})
            self.assertEqual(p["reason_code"],
                             "hold_reduce_data_missing_alert")

    def test_impairment_inf_alerts_not_sells(self):
        p = ev(score={"band": "safe", "impairment_pct": INF})
        self.assertEqual(p["decision"], "HOLD")
        self.assertTrue(p["alert"])

    def test_plan_broken_cap_defers_reduces(self):
        hs = [holding(stock_code=f"00000{i}") for i in range(3)]
        scores = {h["stock_code"]: {"band": "safe"} for h in hs}
        discs = {h["stock_code"]: {"warning": 2, "events": []}
                 for h in hs}
        for cap in (-1, 1.5, None, True):
            plans = plan_sells(hs, scores, discs, today=TODAY,
                               max_sells=cap)
            self.assertTrue(all(p["sell_qty"] == 0
                                and p["deferred_cap"] for p in plans))

    def test_plan_none_maps_and_duplicate_holding(self):
        plans = plan_sells([holding()], None, today=TODAY)
        self.assertEqual(plans[0]["reason_code"], "no_sell_no_data")
        plans = plan_sells([holding(), holding()],
                           {"000001": {"band": "critical"}},
                           today=TODAY)
        self.assertEqual([p["sell_qty"] for p in plans], [10, 0])
        self.assertEqual(plans[1]["reason_code"], "duplicate_holding")


    def test_datetime_purchase_date(self):
        p = ev(h=holding(purchase_date=datetime(2026, 12, 1, 9, 0)),
               disclosure={"warning": 0, "events": [
                   {"severity": 3, "event_dt": "2026-12-20",
                    "event_type": "rehab"}]})
        self.assertEqual(p["decision"], "SELL_ALL")

    def test_unhashable_code_does_not_kill_others(self):
        hs = [holding(stock_code=["000001"]),
              holding(stock_code="000002")]
        plans = plan_sells(hs, {"000002": {"band": "critical"}},
                           today=TODAY)
        self.assertEqual(plans[1]["decision"], "SELL_ALL")

    def test_bad_qty_mandatory_blocked_reason(self):
        for q in (NAN, -5, None, False):
            p = ev(h=holding(qty=q), score={"band": "critical"})
            self.assertEqual(p["reason_code"],
                             "blocked_mandatory_bad_qty")
            self.assertTrue(p["alert"])

    def test_broken_first_duplicate_valid_second_sells(self):
        plans = plan_sells([holding(qty=NAN), holding()],
                           {"000001": {"band": "critical"}},
                           today=TODAY)
        self.assertEqual([p["sell_qty"] for p in plans], [0, 10])

    def test_current_weight_over_100_recomputed(self):
        p = ev(h=holding(current_weight_pct=500),
               disclosure={"warning": 2, "events": []})
        self.assertEqual(p["sell_qty"], 5)
        self.assertTrue(p["alert"])

    def test_sev3_unknown_date_alerts(self):
        p = ev(disclosure={"warning": 0, "events": [
            {"severity": 3, "event_type": []}]})
        self.assertEqual(p["decision"], "SELL_ALL")
        self.assertTrue(p["alert"])
        self.assertIn("날짜 미상", p["reasons"][0])

    def test_critical_plus_sev3_keeps_ban(self):
        p = ev(score={"band": "critical"},
               disclosure={"warning": 0, "events": [
                   {"severity": 3, "event_dt": "2026-12-20",
                    "event_type": "rehab"}]})
        self.assertIsNotNone(p["reentry_ban_until"])

    def test_broken_disclosure_blocks_reduce_not_mandatory(self):
        p = ev(disclosure="깨짐")
        self.assertEqual(p["reason_code"], "no_sell_broken_input")
        p = ev(score={"band": "critical"}, disclosure="깨짐")
        self.assertEqual(p["decision"], "SELL_ALL")

    def test_eval_zero_blocks_reduce(self):
        p = ev(h=holding(eval_amount=0),
               disclosure={"warning": 2, "events": []})
        self.assertEqual(p["reason_code"], "no_sell_broken_input")


    def test_today_datetime_normalized(self):
        plans = plan_sells([holding()], {"000001": {"band": "critical"}},
                           today=datetime(2027, 1, 4, 8, 50))
        self.assertEqual(plans[0]["decision"], "SELL_ALL")

    def test_current_weight_input_ignored_when_recomputable(self):
        p = ev(h=holding(current_weight_pct=90),
               disclosure={"warning": 2, "events": []})
        self.assertEqual(p["sell_qty"], 5)
        self.assertTrue(p["alert"])

    def test_conflicting_duplicate_rows_both_hold(self):
        hs = [holding(purchase_date="2027-01-02"), holding()]
        plans = plan_sells(hs, {"000001": {"band": "safe"}},
                           {"000001": {"warning": 0, "events": [
                               {"severity": 3,
                                "event_dt": "2026-12-20",
                                "event_type": "rehab"}]}},
                           today=TODAY)
        self.assertEqual([p["sell_qty"] for p in plans], [0, 0])
        self.assertTrue(all(p["reason_code"] == "duplicate_conflict"
                            for p in plans))


if __name__ == "__main__":
    unittest.main()
