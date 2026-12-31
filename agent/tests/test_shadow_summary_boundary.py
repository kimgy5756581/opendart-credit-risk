"""그림자 대조군 오염·거부 점수 부활·공개 요약 허용 목록 회귀시험.

- 본체 ML 가산이 섞인 llm_warning이 ml_no_brake 매도 경고로
  새면 대조군도 경고 축소 매도를 한다.
- 본판단이 snapshot_mismatch로 거부한 점수가 그림자 embedded
  재판정에서 되살아나면 안 된다.
- 공개 ops_summary는 허용 목록만 나가고 종목 실명 목록과
  그림자 선택 종목·계획 파일·계획 금액·cost는 빠진다.
"""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from export_ops import export  # noqa: E402
from ml_brake import apply_ml_brake  # noqa: E402
from shadow import initial_state, run_shadow  # noqa: E402
from summary import public_summary, summarize  # noqa: E402


def _item(warning=1):
    return {
        "stock_code": "000001", "corp_name": "테스트", "band": "safe",
        "z2": 8.0, "llm_warning": warning,
        "disclosure_warning": warning, "snapshot_date": "2027-01-04",
        "ml_score": 0.95, "ml_percentile": 95.0, "ml_rank": 1,
        "ml_pass_count": 100, "ml_top_decile": True,
        "ml_model_version": "v1", "ml_snapshot_date": "2027-01-04",
    }


def _score(snapshot="2027-01-04"):
    return {"000001": {**_item(), "snapshot_date": snapshot}}


def _run(items, held=False):
    state = initial_state(10_000_000)
    if held:
        for profile in state.values():
            profile["positions"] = {"000001": {
                "qty": 50, "last_price": 10_000, "corp_name": "테스트",
                "band": "safe", "purchase_date": "2027-01-04",
                "normal_target_weight_pct": 5.0}}
            profile["cash_krw"] = 9_500_000.0
    records = run_shadow(
        items, prices={"000001": 10_000}, run_date="2027-01-05",
        run_at="2027-01-05T09:30:00+09:00", capital=10_000_000,
        log_dir=None, state=state)
    return {r["profile"]: r for r in records}


class ShadowMlBoundaryTest(unittest.TestCase):
    def test_no_brake_sell_warning_excludes_main_ml_uplift(self):
        # 본판단: 공시 경고 1 + ML 가산 1 = llm_warning 2.
        main = apply_ml_brake([_item(warning=1)], _score())[0]
        self.assertEqual(main["llm_warning"], 2)
        by = _run([main], held=True)
        no_brake_plan = by["ml_no_brake"]["sell_plans"][0]
        self.assertEqual(no_brake_plan["warning"], 1)
        self.assertEqual(no_brake_plan["decision"], "HOLD")
        brake_plan = by["ml_brake"]["sell_plans"][0]
        self.assertEqual(brake_plan["warning"], 2)
        self.assertEqual(brake_plan["decision"], "REDUCE")
        # 목표 비중도 가산 전 경고에서 프로필별로 계산된다.
        self.assertEqual(by["ml_no_brake"]["targets"][0]["llm_warning"], 1)
        self.assertEqual(by["ml_brake"]["targets"][0]["llm_warning"], 2)

    def test_rejected_score_not_resurrected_in_shadow(self):
        rejected = apply_ml_brake(
            [_item(warning=0)], _score(snapshot="2027-01-03"))[0]
        self.assertEqual(rejected["ml_score_status"], "snapshot_mismatch")
        self.assertFalse(rejected["ml_brake"])
        by = _run([rejected])
        for name, record in by.items():
            target = record["targets"][0]
            self.assertFalse(target["ml_brake"], name)
            self.assertEqual(target["ml_score_status"],
                             "snapshot_mismatch", name)
            self.assertEqual(target["ml_warning_uplift"], 0, name)
            self.assertEqual(target["llm_warning"], 0, name)
        # 브레이크 켠 프로필도 무브레이크와 같은 목표 비중이다.
        self.assertEqual(by["ml_brake"]["targets"][0]["weight_pct"],
                         by["ml_no_brake"]["targets"][0]["weight_pct"])


def _all_keys(obj):
    if isinstance(obj, dict):
        for key, value in obj.items():
            yield key
            yield from _all_keys(value)
    elif isinstance(obj, list):
        for value in obj:
            yield from _all_keys(value)


class PublicSummaryAllowlistTest(unittest.TestCase):
    RECORDS = [
        {"record_type": "decision", "date": "2027-01-04",
         "run_at": "2027-01-04T09:30:00+09:00",
         "stock_code": "000001", "corp_name": "차단종목",
         "blocked": True, "ordered": False},
        {"record_type": "sell", "date": "2027-01-04",
         "run_at": "2027-01-04T09:30:00+09:00",
         "stock_code": "000002", "corp_name": "매도종목",
         "sold": True, "sell_qty": 1},
        {"record_type": "shadow", "date": "2027-01-04",
         "run_at": "2027-01-04T09:30:00+09:00", "profile": "ml_brake",
         "profile_label": "ML 브레이크형", "status": "virtual_v2",
         "equity_krw": 10_000_000, "return_pct": 0.0,
         "daily_return_pct": 0.0, "invested_pct": 0.0,
         "invested_krw": 0, "cash_krw": 10_000_000, "cash_pct": 100.0,
         "selected_codes": ["000003"], "plan_file": "shadow-plan.json",
         "plan_target_total_krw": 500_000,
         "plan_planned_total_krw": 250_000,
         "config": {"total_budget": 100}, "position_count": 0,
         "max_drawdown_pct": 0.0, "shadow_version": 2,
         "shadow_start_date": "2027-01-04", "buy_krw": 0,
         "sell_krw": 0, "cumulative_buy_krw": 0,
         "cumulative_sell_krw": 0, "cost": {"buy_krw": 0}},
    ]
    FORBIDDEN = {"selected_codes", "plan_file", "sold_stocks",
                 "blocked_stocks", "cost", "plan_target_total_krw",
                 "plan_planned_total_krw"}

    def test_summarize_shadow_profile_has_no_sensitive_fields(self):
        profile = summarize(self.RECORDS)["shadow_profiles"]["ml_brake"]
        self.assertTrue(self.FORBIDDEN.isdisjoint(profile))

    def test_public_summary_allowlist_drops_unknown_keys(self):
        summary = summarize(self.RECORDS)
        summary["future_secret"] = "x"
        summary["shadow_profiles"]["ml_brake"]["future_secret"] = "x"
        public = public_summary(summary)
        self.assertTrue(self.FORBIDDEN.isdisjoint(_all_keys(public)))
        self.assertNotIn("future_secret", set(_all_keys(public)))
        self.assertEqual(public["blocked_count"], 1)
        self.assertEqual(
            public["shadow_profiles"]["ml_brake"]["equity_krw"],
            10_000_000)

    def test_export_public_file_uses_allowlist(self):
        with tempfile.TemporaryDirectory() as d:
            log_dir = os.path.join(d, "logs")
            os.makedirs(log_dir)
            with open(os.path.join(log_dir, "decisions-20270104.jsonl"),
                      "w", encoding="utf-8") as f:
                for record in self.RECORDS:
                    f.write(json.dumps(record, ensure_ascii=False) + "\n")
            out_path = os.path.join(d, "ops_summary.json")
            export(log_dir=log_dir, out_path=out_path, fetch=False)
            with open(out_path, encoding="utf-8") as f:
                public = json.load(f)
            self.assertTrue(
                self.FORBIDDEN.isdisjoint(_all_keys(public)))
            self.assertIn("generated_at", public)
            self.assertEqual(public["sell_count"], 1)


if __name__ == "__main__":
    unittest.main()
