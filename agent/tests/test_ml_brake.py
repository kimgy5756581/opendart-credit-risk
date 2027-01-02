import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..",
                                "scripts"))
from candidates import add_quality_scores  # noqa: E402
from daily_run import run_daily  # noqa: E402
from ml_brake import annotate_ml_brake, apply_ml_brake  # noqa: E402
from shadow import initial_state, run_shadow  # noqa: E402
from summary import summarize  # noqa: E402


def score(code, percentile=95.0, top=True, snapshot="2026-12-30"):
    return {
        "stock_code": code, "snapshot_date": snapshot,
        "bsns_year": 2025, "band": "safe",
        "ml_score": percentile / 100, "ml_percentile": percentile,
        # writer 불변식(top = rank <= ceil(0.1*pass_count))과
        # 백분위-순위 관계(백분위 95면 순위 약 6/100, 50이면
        # 50/100, 40이면 60/100)에 맞는 순위여야 한다.
        # 비상이위인데 rank 1이거나 백분위와 순위가 어긋난
        # fixture는 실제 채점 행에 없는 모양이다(2027-01-02
        # 경계 감사+클로드 검수).
        "ml_rank": max(1, min(100, round(100.5 - percentile))),
        "ml_pass_count": 100,
        "ml_top_decile": top,
        "ml_model_version": "ml-brake-v1-20261230",
    }


class MlBrakePureTest(unittest.TestCase):
    def test_top_decile_uplifts_warning_once(self):
        items = [{"stock_code": "000001", "band": "safe", "z2": 5.0,
                  "snapshot_date": "2026-12-30", "llm_warning": 0},
                 {"stock_code": "000002", "band": "grey", "z2": 0.5,
                  "snapshot_date": "2026-12-30", "llm_warning": 1}]
        scores = {"000001": score("000001"),
                  "000002": score("000002", percentile=50, top=False)}
        out = apply_ml_brake(items, scores)
        self.assertTrue(out[0]["ml_brake"])
        self.assertEqual(out[0]["disclosure_warning"], 0)
        self.assertEqual(out[0]["warning_before_ml"], 0)
        self.assertEqual(out[0]["warning_after_ml"], 1)
        self.assertEqual(out[0]["llm_warning"], 1)
        self.assertFalse(out[1]["ml_brake"])
        self.assertEqual(out[1]["llm_warning"], 1)

    def test_warning_capped_at_two_and_blocked_band_no_brake(self):
        item = {"stock_code": "000001", "band": "safe",
                "snapshot_date": "2026-12-30", "llm_warning": 2}
        out = apply_ml_brake([item], {"000001": score("000001")})[0]
        self.assertEqual(out["llm_warning"], 2)
        self.assertEqual(out["ml_warning_uplift"], 0)
        blocked = annotate_ml_brake(
            {"stock_code": "000001", "band": "distress",
             "snapshot_date": "2026-12-30"},
            {"000001": score("000001")})
        self.assertFalse(blocked["ml_brake"])
        self.assertEqual(blocked["ml_score_status"], "not_rule_pass")

    def test_missing_or_stale_score_no_brake(self):
        item = {"stock_code": "000001", "band": "safe",
                "snapshot_date": "2026-12-30", "llm_warning": 0}
        missing = apply_ml_brake([item], {})[0]
        self.assertFalse(missing["ml_brake"])
        self.assertEqual(missing["ml_score_status"], "missing")
        stale = apply_ml_brake(
            [item], {"000001": score("000001", snapshot="2026-12-29")})[0]
        self.assertFalse(stale["ml_brake"])
        self.assertEqual(stale["ml_score_status"], "snapshot_mismatch")

    def test_queue_demotion_preserves_quality_rank(self):
        def item(code, z2, brake):
            return {"stock_code": code, "band": "safe", "z2": z2,
                    "z2_change": 0.1, "operating_margin_pct": 10.0,
                    "debt_ratio_pct": 50.0, "ml_brake": brake,
                    "market": {"avg_trading_value_20d_krw": 1_000_000_000,
                               "volatility_20d_pct": 1.0}}
        queue = add_quality_scores([
            item("000001", 10.0, True),
            item("000002", 9.0, False),
            item("000003", 8.0, False),
        ])
        self.assertEqual([r["stock_code"] for r in queue],
                         ["000002", "000003", "000001"])
        demoted = queue[-1]
        self.assertEqual(demoted["quality_rank"], 1)
        self.assertEqual(demoted["queue_rank"], 3)
        self.assertTrue(demoted["ml_queue_demoted"])


class MlBrakeDailyShadowTest(unittest.TestCase):
    def test_daily_weight_reduced_and_shadow_pair_measures(self):
        scores = {
            "000001": {"band": "safe", "z2": 8.0,
                       "impairment_pct": -10.0, "bsns_year": 2025,
                       "snapshot_date": "2027-01-04",
                       "companies": {"corp_name": "위험상위"}},
            "000002": {"band": "safe", "z2": 8.0,
                       "impairment_pct": -10.0, "bsns_year": 2025,
                       "snapshot_date": "2027-01-04",
                       "companies": {"corp_name": "일반"}},
        }
        ml_scores = {"000001": score("000001", snapshot="2027-01-04"),
                     "000002": score("000002", percentile=40, top=False, snapshot="2027-01-04")}
        prices = {"000001": 10_000, "000002": 10_000}
        records = run_daily(
            ["000001", "000002"], scores=scores, log_dir=None,
            run_date="2027-01-04", disclosure_warnings={
                "000001": {"warning": 0, "reason": "", "events": []},
                "000002": {"warning": 0, "reason": "", "events": []}},
            short_term_results={
                c: {"decision": "PASS", "multiplier": 1.0,
                    "order_cap_krw": None, "indicators": {},
                    "reasons": []} for c in scores},
            shadow_prices=prices, ml_scores=ml_scores)
        decisions = {r["stock_code"]: r for r in records
                     if r.get("record_type") == "decision"}
        self.assertTrue(decisions["000001"]["ml_brake"])
        self.assertEqual(decisions["000001"]["disclosure_warning"], 0)
        self.assertEqual(decisions["000001"]["llm_warning"], 1)
        self.assertLess(decisions["000001"]["weight_pct"],
                        decisions["000002"]["weight_pct"])
        self.assertFalse(decisions["000001"]["blocked"])

        shadows = {r["profile"]: r for r in records
                   if r.get("record_type") == "shadow"}
        self.assertEqual(set(shadows),
                         {"bold", "cautious", "ml_brake", "ml_no_brake"})
        brake_target = next(t for t in shadows["ml_brake"]["targets"]
                            if t["stock_code"] == "000001")
        no_brake_target = next(
            t for t in shadows["ml_no_brake"]["targets"]
            if t["stock_code"] == "000001")
        self.assertLess(brake_target["weight_pct"],
                        no_brake_target["weight_pct"])
        self.assertTrue(brake_target["ml_brake"])
        self.assertFalse(no_brake_target["ml_brake"])
        self.assertTrue(shadows["ml_brake"]["config"]["ml_brake_enabled"])
        self.assertFalse(
            shadows["ml_no_brake"]["config"]["ml_brake_enabled"])

        summary = summarize(records)
        self.assertEqual(summary["ml_brake"]["decision_count"], 1)
        self.assertEqual(summary["ml_brake"]["warning_uplift_count"], 1)
        self.assertIsNotNone(summary["ml_shadow_pair"])

    def test_shadow_pair_same_conditions_except_brake(self):
        items = [
            {"stock_code": "000001", "corp_name": "위험상위",
             "band": "safe", "z2": 8.0, "llm_warning": 0,
             "disclosure_warning": 0, "snapshot_date": "2026-12-30",
             **score("000001")},
            {"stock_code": "000002", "corp_name": "일반",
             "band": "grey", "z2": 0.5, "llm_warning": 0,
             "disclosure_warning": 0, "snapshot_date": "2026-12-30",
             **score("000002", percentile=40, top=False)},
        ]
        records = run_shadow(
            items, prices={"000001": 10_000, "000002": 10_000},
            run_date="2027-01-04", capital=10_000_000, log_dir=None,
            state=initial_state(10_000_000))
        by_profile = {r["profile"]: r for r in records}
        for key in ("total_budget", "cap_pct", "risk_cap",
                    "allowed_bands", "grey_base_risk_as_safe"):
            self.assertEqual(by_profile["ml_brake"]["config"][key],
                             by_profile["ml_no_brake"]["config"][key])


class TrainMlBrakePureTest(unittest.TestCase):
    def test_feature_and_row_selection(self):
        import pandas as pd
        from train_ml_brake import (FEATURES, _rank_percentile,
                                    build_features,
                                    select_train_and_score_rows)

        rows = []
        for year in (2023, 2024, 2025):
            rows.append({
                "stock_code": "000001", "corp_name": "회사",
                "corp_code": "00000001", "bsns_year": year,
                "signal_dt": f"{year + 1}-03-31",
                "y": 0 if year < 2025 else None,
                "already_distressed": False,
                "x1": 0.2, "x2": 0.3, "x3": 0.1, "x4": 1.0,
                "z2": 5.0, "impairment_pct": -10.0,
                "current_ratio_pct": 150.0, "debt_ratio_pct": 50.0,
                "equity": 100, "revenue": 1000, "net_income": 50,
                "cash": 10, "ta": 1000, "ebit": 100, "te": 600,
                "tl": 400, "ca": 500, "cl": 300,
                "snapshot_date": "2026-12-30" if year == 2025 else None,
                "latest_band": "safe" if year == 2025 else None,
            })
        d = build_features(pd.DataFrame(rows))
        self.assertTrue(all(f in d.columns for f in FEATURES))
        train, score_rows = select_train_and_score_rows(d)
        self.assertEqual(len(train), 2)
        self.assertEqual(len(score_rows), 1)
        self.assertEqual(score_rows.iloc[0]["stock_code"], "000001")
        pct = _rank_percentile([0.1, 0.9, 0.9])
        self.assertLess(pct[0], pct[1])
        self.assertEqual(pct[1], pct[2])


if __name__ == "__main__":
    unittest.main()
