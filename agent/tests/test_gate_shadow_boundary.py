import copy
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from execution_window import GATE_SHADOW_VERSION, gate_shadow_verdicts  # noqa: E402
from gate_shadow_analysis import EXPECTED_VERSION, analyze, replay  # noqa: E402


def obs(code="005930", date="2026-12-31",
        run_at="2026-12-31T15:00:00+09:00", change=-6.0, price=9400,
        time="15:00", planned=500000):
    return {"record_type": "execution", "date": date, "run_at": run_at,
            "stock_code": code, "tranche": 1,
            "planned_amount_krw": planned, "dry_run": False,
            "current_price": price, "change_pct": change,
            "gate_shadow": gate_shadow_verdicts(
                {"stock_code": code, "status": "pending"}, time,
                {"price": price, "change_pct": change})}


def prices(codes, close=10340.0):
    return {c: [("2026-12-31", 9400.0)]
            + [(f"2027-01-0{d}", close) for d in (4, 5, 6, 7, 8)]
            for c in codes}


class GateShadowBoundaryTest(unittest.TestCase):
    def test_version_constant_matches_execution_window(self):
        self.assertEqual(EXPECTED_VERSION, GATE_SHADOW_VERSION)

    def test_unresolved_day_excluded_from_conclusion(self):
        codes = [f"{i:06d}" for i in range(20)]
        recs = [obs(c, run_at="2026-12-31T11:00:00+09:00", time="11:00")
                for c in codes]
        r = analyze(recs, prices(codes))
        self.assertEqual(r["items"], 0)
        self.assertEqual(r["excluded_unresolved_items"], 20)
        self.assertFalse(r["conclusion_ready"])

    def test_unknown_version_and_inconsistent_action_excluded(self):
        a = obs()
        a["gate_shadow"]["version"] = "gate-shadow-v999-unknown"
        self.assertEqual(replay([a]), {})
        b = obs(change=0.0, price=10000)
        for c in b["gate_shadow"]["combos"]:
            if c["is_live"]:
                c["action"] = "SKIP"
        self.assertEqual(replay([b]), {})

    def test_date_format_duplicate_merged(self):
        a = obs()
        b = copy.deepcopy(a)
        b["date"] = "20261231"
        r = analyze([a, b], prices(["005930"]))
        self.assertEqual(r["items"], 1)
        self.assertEqual(r["diverged_items"], 1)

    def test_run_at_date_mismatch_excluded(self):
        a = obs(run_at="2027-01-04T15:00:00+09:00")
        self.assertEqual(replay([a]), {})

    def test_planned_amount_change_excluded(self):
        a = obs(run_at="2026-12-31T11:00:00+09:00", time="11:00",
                change=-4.0, price=9600)
        b = obs(planned=400000)
        self.assertEqual(replay([a, b]), {})

    def test_cash_drag_in_portfolio_return(self):
        e = obs(price=260000)
        p = {"005930": [("2026-12-31", 260000.0)]
             + [(f"2027-01-0{d}", 286000.0) for d in (4, 5, 6, 7, 8)]}
        by = {x["combo"]: x for x in analyze([e], p)["combos"]}
        self.assertEqual(by["-7/+7"]["portfolio_5d_pct"], 5.2)
        self.assertEqual(by["-7/+7"]["entered_median_5d_pct"], 10.0)

    def test_same_price_different_time_not_diverged(self):
        # 실주문은 11시 진입, 엄격 조합은 14시 같은 가격 진입.
        a = obs(run_at="2026-12-31T11:00:00+09:00", time="11:00",
                change=-4.0, price=9600)
        b = obs(run_at="2026-12-31T14:00:00+09:00", time="14:00",
                change=-1.0, price=9600)
        r = analyze([a, b], prices(["005930"]))
        by = {x["combo"]: x for x in r["combos"]}
        self.assertEqual(by["-3/+7"]["diverged_vs_live"], 0)



class GateShadowE5Test(unittest.TestCase):
    def test_verdict_at_boundary_accepted(self):
        # run_at은 시작 시각(14:59:58), 판정은 15:00:03 강제 구간.
        a = obs(run_at="2026-12-31T14:59:58+09:00")
        a["verdict_at"] = "2026-12-31T15:00:03+09:00"
        self.assertEqual(len(replay([a])), 1)
        # verdict_at 없이 run_at만 경계 전이면 제외된다.
        self.assertEqual(replay([obs(
            run_at="2026-12-31T14:59:58+09:00")]), {})

    def test_coverage_missing_blocks_conclusion(self):
        codes = [f"{i:06d}" for i in range(100)]
        recs = [obs(c) for c in codes]
        r = analyze(recs, prices(codes[:20]))
        self.assertFalse(r["conclusion_ready"])
        by = {x["combo"]: x for x in r["combos"]}
        self.assertEqual(by["-7/+7"]["diverged_missing_5d_vs_live"], 80)

    def test_unresolved_stalled_blocks_and_resolved_counts(self):
        codes = [f"{i:06d}" for i in range(20)]
        recs = [obs(c) for c in codes]
        p = prices(codes)
        # 한 종목만 5일째 종가 없음(재개 종가도 없음) = 미해소 정지.
        p[codes[0]] = [row for row in p[codes[0]]
                       if row[0] != "2027-01-08"]
        r = analyze(recs, p)
        self.assertFalse(r["conclusion_ready"])
        self.assertEqual(r["maturity_counts"]["5d"]["stalled"], 1)
        # 재개 후 종가가 있어도 주 분석 제외라 결론은 여전히 막힌다.
        p[codes[0]] = p[codes[0]] + [("2027-01-11", 9000.0)]
        r2 = analyze(recs, p)
        self.assertEqual(
            r2["maturity_counts"]["5d"]["stalled_resolved"], 1)
        self.assertFalse(r2["conclusion_ready"])

    def test_split_like_close_jump_rejected(self):
        p = prices(["005930"])
        p["005930"] = [(d, c / 5 if d >= "2027-01-06" else c)
                       for d, c in p["005930"]]
        with self.assertRaises(ValueError):
            analyze([obs()], p)


class GateShadowE6Test(unittest.TestCase):
    def test_run_at_date_mismatch_with_verdict_at_excluded(self):
        a = obs(run_at="2027-01-04T16:00:00+09:00")
        a["verdict_at"] = "2026-12-31T15:00:00+09:00"
        self.assertEqual(replay([a]), {})

    def test_reason_none_excluded(self):
        a = obs()
        for c in a["gate_shadow"]["combos"]:
            c["action"] = None
            c["reason_code"] = None
        self.assertEqual(replay([a]), {})

    def test_common_entry_missing_blocks_conclusion(self):
        # 후보만 진입 20건 + 공통 진입 1건(가격 누락) -> 결론 차단.
        codes = [f"{i:06d}" for i in range(20)]
        recs = [obs(c) for c in codes]
        common = obs("999999", change=0.0, price=10000)
        recs.append(common)
        p = prices(codes)
        p["999999"] = [("2026-12-31", 10000.0)]
        # 달력은 다른 종목이 만들므로 공통 종목은 stalled가 된다.
        r = analyze(recs, p)
        self.assertFalse(r["conclusion_ready"])
        by = {x["combo"]: x for x in r["combos"]}
        self.assertGreaterEqual(
            by["-7/+7"]["required_missing_5d_vs_live"], 1)

    def test_unrelated_code_jump_does_not_block(self):
        p = prices(["005930"])
        p["000660"] = [("2026-12-31", 100.0), ("2027-01-04", 200.0),
                       ("2027-01-05", 200.0), ("2027-01-06", 200.0),
                       ("2027-01-07", 200.0), ("2027-01-08", 200.0)]
        r = analyze([obs()], p)
        self.assertEqual(r["items"], 1)


    def test_common_entry_resolved_stalled_not_blocking(self):
        codes = [f"{i:06d}" for i in range(20)]
        recs = [obs(c) for c in codes]
        recs.append(obs("999999", change=0.0, price=10000))
        p = prices(codes)
        p["999999"] = [("2026-12-31", 10000.0),
                       ("2027-01-11", 9000.0)]
        r = analyze(recs, p)
        self.assertTrue(r["conclusion_ready"])


if __name__ == "__main__":
    unittest.main()
