import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from execution_window import (  # noqa: E402
    GATE_SHADOW_DOWN_PCTS, GATE_SHADOW_UP_PCTS, build_plan,
    evaluate_item, execute_plan, gate_shadow_verdicts)
from gate_shadow_analysis import analyze, forward_return, replay  # noqa: E402
from summary import summarize  # noqa: E402


def make_plan():
    records = [{
        "record_type": "decision", "stock_code": "005930",
        "corp_name": "삼성전자", "band": "safe", "decision": "PASS",
        "blocked": False, "held": False, "order_amount_krw": 500000,
        "order_status": "planned",
        "short_term": {"decision": "PASS"}, "disclosure_events": [],
    }]
    return build_plan(records, "2026-12-31",
                      created_at="2026-12-31T09:30:00+09:00")


class GateShadowTest(unittest.TestCase):
    def test_nine_combos_and_live_matches_real_verdict(self):
        item = {"stock_code": "005930", "status": "pending"}
        for change in (-8.0, -6.0, -4.0, 0.0, 6.0, 8.0, 11.0):
            quote = {"price": 10000, "change_pct": change}
            shadow = gate_shadow_verdicts(item, "11:00", quote)
            self.assertEqual(len(shadow["combos"]), 9)
            live = next(c for c in shadow["combos"] if c["is_live"])
            real = evaluate_item(item, "11:00", quote)
            self.assertEqual(live["action"], real["action"], change)
            self.assertEqual(live["reason_code"], real["reason_code"],
                             change)

    def test_combos_diverge_at_thresholds(self):
        item = {"stock_code": "005930", "status": "pending"}
        # -4%: -3 조합만 게이트, -5/-7 조합은 실행
        shadow = gate_shadow_verdicts(
            item, "11:00", {"price": 10000, "change_pct": -4.0})
        by_down = {c["down_pct"]: c["action"]
                   for c in shadow["combos"] if c["up_pct"] == 7.0}
        self.assertEqual(by_down[-3.0], "WAIT")
        self.assertEqual(by_down[-5.0], "EXECUTE")
        self.assertEqual(by_down[-7.0], "EXECUTE")
        # +8%: +5/+7 조합은 게이트, +10 조합은 실행
        shadow = gate_shadow_verdicts(
            item, "11:00", {"price": 10000, "change_pct": 8.0})
        by_up = {c["up_pct"]: c["action"]
                 for c in shadow["combos"] if c["down_pct"] == -5.0}
        self.assertEqual(by_up[5.0], "WAIT")
        self.assertEqual(by_up[7.0], "WAIT")
        self.assertEqual(by_up[10.0], "EXECUTE")
        # 강제 실행 시각에는 게이트가 취소로 바뀐다
        shadow = gate_shadow_verdicts(
            item, "15:00", {"price": 10000, "change_pct": -4.0})
        by_down = {c["down_pct"]: c["action"]
                   for c in shadow["combos"] if c["up_pct"] == 7.0}
        self.assertEqual(by_down[-3.0], "SKIP")
        self.assertEqual(by_down[-5.0], "EXECUTE")

    def test_execute_plan_records_shadow_without_changing_order(self):
        plan = make_plan()
        records = execute_plan(
            plan, "11:00",
            quotes={"005930": {"price": 10000, "change_pct": -4.0}},
            execute=False, run_date="2026-12-31",
            run_at="2026-12-31T11:00:00+09:00")
        self.assertEqual(records[0]["action"], "EXECUTE")  # 실주문 규칙 유지
        self.assertFalse(records[0]["ordered"])  # dry-run
        combos = records[0]["gate_shadow"]["combos"]
        self.assertEqual(len(combos), 9)
        strict = next(c for c in combos
                      if c["down_pct"] == -3.0 and c["up_pct"] == 7.0)
        self.assertEqual(strict["action"], "WAIT")
        self.assertTrue(strict["gated"])

    def test_shadow_observes_done_item_for_recovery(self):
        # 실주문이 이미 실행된 항목도 그림자는 pending으로 판정해
        # 엄격한 조합의 늦은 회복 진입을 재생할 수 있다.
        item = {"stock_code": "005930", "status": "executed"}
        shadow = gate_shadow_verdicts(
            item, "14:00", {"price": 9000, "change_pct": -1.0})
        strict = next(c for c in shadow["combos"]
                      if c["down_pct"] == -3.0 and c["up_pct"] == 5.0)
        self.assertEqual(strict["action"], "EXECUTE")

    def test_replay_first_entry_and_forward_return(self):
        def obs(run_at, change, price):
            item = {"stock_code": "005930", "status": "pending"}
            return {
                "record_type": "execution", "date": "2026-12-31",
                "run_at": run_at, "stock_code": "005930", "tranche": 1,
                "current_price": price, "change_pct": change,
                "gate_shadow": gate_shadow_verdicts(
                    item, run_at[11:16],
                    {"price": price, "change_pct": change}),
            }
        records = [obs("2026-12-31T11:00:00+09:00", -4.0, 9600),
                   obs("2026-12-31T14:00:00+09:00", -1.0, 9900)]
        replayed = replay(records)
        combos = replayed[("2026-12-31", "005930", 1)]
        self.assertEqual(combos["-5/+7"]["price"], 9600)   # 실주문 즉시 진입
        self.assertEqual(combos["-3/+7"]["price"], 9900)   # 엄격 조합은 회복 후
        prices = {"005930": [("2027-01-04", 10000.0),
                             ("2027-01-05", 11000.0)]}
        result = analyze(records, prices)
        self.assertEqual(result["items"], 1)
        self.assertEqual(result["diverged_items"], 1)
        self.assertFalse(result["conclusion_ready"])
        live = next(r for r in result["combos"] if r["is_live"])
        self.assertEqual(live["entered"], 1)
        self.assertAlmostEqual(
            forward_return(prices["005930"], "2026-12-31", 10000, 2),
            10.0)

    def test_summary_aggregates_gate_shadow(self):
        plan = make_plan()
        records = execute_plan(
            plan, "11:00",
            quotes={"005930": {"price": 10000, "change_pct": -4.0}},
            execute=False, run_date="2026-12-31",
            run_at="2026-12-31T11:00:00+09:00")
        for r in records:
            r["date"] = "2026-12-31"
        summary = summarize(records)
        gate = summary["gate_shadow"]
        self.assertEqual(gate["observations"], 1)
        self.assertEqual(len(gate["combos"]), 9)
        strict = next(c for c in gate["combos"]
                      if c["down_pct"] == -3.0 and c["up_pct"] == 7.0)
        self.assertEqual(strict["gated"], 1)
        self.assertEqual(strict["differs_from_live"], 1)

    def test_combo_grid_is_the_agreed_one(self):
        self.assertEqual(GATE_SHADOW_DOWN_PCTS, (-3.0, -5.0, -7.0))
        self.assertEqual(GATE_SHADOW_UP_PCTS, (5.0, 7.0, 10.0))


if __name__ == "__main__":
    unittest.main()
