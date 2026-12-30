import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from daily_run import run_daily  # noqa: E402
from shadow import PROFILES, initial_state, load_state, run_shadow  # noqa: E402
from summary import load_logs, summarize  # noqa: E402

PASS = [
    {"stock_code": "005930", "corp_name": "삼성전자", "band": "safe",
     "z2": 7.97, "llm_warning": 0},
    {"stock_code": "000660", "corp_name": "SK하이닉스", "band": "grey",
     "z2": 0.5, "llm_warning": 0},
    {"stock_code": "035420", "corp_name": "NAVER", "band": "safe",
     "z2": 5.0, "llm_warning": 0},
    # 차단 구간이 섞여 들어와도 그림자가 사면 안 된다
    {"stock_code": "328130", "corp_name": "루닛", "band": "distress",
     "z2": -6.93, "llm_warning": 0},
]
PRICES = {"005930": 100_000, "000660": 200_000, "035420": 200_000,
          "328130": 50_000}
SCORES = {
    "005930": {"band": "safe", "z2": 7.97, "impairment_pct": -10.0,
               "bsns_year": 2025, "companies": {"corp_name": "삼성전자"}},
    "000660": {"band": "grey", "z2": 0.5, "impairment_pct": 0.0,
               "bsns_year": 2025, "companies": {"corp_name": "SK하이닉스"}},
    "341170": {"band": "critical", "z2": -17.42, "impairment_pct": 167.2,
               "bsns_year": 2025, "companies": {"corp_name": "퓨쳐메디신"}},
}


class ShadowProfileTest(unittest.TestCase):
    def test_bold_grey_expanded_cautious_safe_only(self):
        records = run_shadow(PASS, prices=PRICES, run_date="2026-12-30",
                             run_at="2026-12-30T09:30:00+09:00",
                             capital=10_000_000, log_dir=None,
                             state=initial_state(10_000_000))
        by_profile = {r["profile"]: r for r in records}
        bold, cautious = by_profile["bold"], by_profile["cautious"]
        self.assertEqual(bold["config"]["total_budget"], 200.0)
        self.assertEqual(cautious["config"]["total_budget"], 50.0)
        # 상한은 대담 40%(400만원)/소극 10%(100만원), 기본 목표는
        # 자리 기준 배수(10%/2.5%)다. 상한은 목표가 아니다.
        self.assertEqual(bold["config"]["cap_pct"], 40.0)
        self.assertEqual(bold["config"]["risk_cap"], 40.0)
        self.assertEqual(bold["config"]["base_pct"], 10.0)
        self.assertEqual(cautious["config"]["cap_pct"], 10.0)
        self.assertEqual(cautious["config"]["risk_cap"], 10.0)
        self.assertEqual(cautious["config"]["base_pct"], 2.5)
        # 품질 근거 없는 종목은 상한까지 채우지 않는다.
        for rec in (bold, cautious):
            for target in rec["targets"]:
                self.assertLess(target["weight_pct"],
                                rec["config"]["cap_pct"])
        bold_codes = {t["stock_code"] for t in bold["targets"]}
        cautious_codes = {t["stock_code"] for t in cautious["targets"]}
        self.assertIn("000660", bold_codes)        # grey 허용
        self.assertNotIn("000660", cautious_codes)  # safe만
        self.assertNotIn("328130", bold_codes)      # distress는 둘 다 차단
        self.assertNotIn("328130", cautious_codes)
        # 소극형은 예산 절반 + 기본 목표 2.5%라 현금이 훨씬 많이 남는다
        self.assertGreater(bold["invested_pct"], cautious["invested_pct"])
        self.assertGreater(cautious["cash_pct"], 50.0)
        self.assertFalse(any(r["ordered"] for r in records))
        self.assertTrue(all(r["virtual"] for r in records))
        self.assertTrue(all(t["side"].startswith("virtual_")
                            for r in records for t in r["trades"]))

    def test_return_and_state_persist_and_duplicate_skipped(self):
        with tempfile.TemporaryDirectory() as d:
            day1 = run_shadow(PASS, prices=PRICES, run_date="2026-12-30",
                              capital=10_000_000, log_dir=d)
            self.assertTrue(os.path.exists(os.path.join(d, "shadow_state.json")))
            # 같은 날 재실행은 중복 거래 없이 건너뛴다
            again = run_shadow(PASS, prices=PRICES, run_date="2026-12-30",
                               capital=10_000_000, log_dir=d)
            self.assertTrue(all(r["status"] == "duplicate_skipped"
                                for r in again))
            self.assertTrue(all(not r["trades"] for r in again))
            # 다음 날 전 종목 +10%면 투자 비중만큼 수익률이 오른다
            up = {c: p * 1.1 for c, p in PRICES.items()}
            day2 = run_shadow(PASS, prices=up, run_date="2026-12-31",
                              capital=10_000_000, log_dir=d)
            by_profile = {r["profile"]: r for r in day2}
            for name in PROFILES:
                r = by_profile[name]
                self.assertGreater(r["return_pct"], 0)
                self.assertGreater(r["daily_return_pct"], 0)
                self.assertGreater(r["equity_krw"], 10_000_000)
            # 대담형이 더 많이 투자했으니 상승장에서 수익률도 크다
            self.assertGreater(by_profile["bold"]["return_pct"],
                               by_profile["cautious"]["return_pct"])
            state = load_state(d, 10_000_000)
            self.assertEqual(state["bold"]["last_date"], "2026-12-31")
            self.assertEqual(day1[0]["return_pct"], 0.0)

    def test_short_term_defer_holds_existing_but_blocks_new(self):
        state = initial_state(10_000_000)
        run_shadow(PASS, prices=PRICES, run_date="2026-12-30",
                   capital=10_000_000, log_dir=None, state=state)
        defer = {"005930": {"decision": "DEFER", "multiplier": 1.0,
                            "order_cap_krw": None}}
        records = run_shadow(PASS, short_term_results=defer, prices=PRICES,
                             run_date="2026-12-31", capital=10_000_000,
                             log_dir=None, state=state)
        for r in records:
            sold = {t["stock_code"] for t in r["trades"]
                    if t["side"] == "virtual_sell"}
            self.assertNotIn("005930", sold)  # 충격만으로 팔지 않음
            self.assertIn("005930", state[r["profile"]]["positions"])

    def test_missing_price_excluded_not_fatal(self):
        records = run_shadow(PASS, prices={"005930": 100_000},
                             run_date="2026-12-30", capital=10_000_000,
                             log_dir=None, state=initial_state(10_000_000))
        bold = {r["profile"]: r for r in records}["bold"]
        self.assertIn("000660", bold["missing_price_codes"])
        self.assertEqual({t["stock_code"] for t in bold["targets"]},
                         {"005930"})


class ShadowDailyIntegrationTest(unittest.TestCase):
    def test_daily_log_and_summary_include_shadow(self):
        with tempfile.TemporaryDirectory() as d:
            records = run_daily(["005930", "000660", "341170"], scores=SCORES,
                                log_dir=d, run_date="2026-12-30",
                                shadow_prices=PRICES)
            shadows = [r for r in records if r["record_type"] == "shadow"]
            decisions = [r for r in records if r["record_type"] == "decision"]
            self.assertEqual(len(decisions), 3)
            self.assertEqual({r["profile"] for r in shadows},
                             {"bold", "cautious", "ml_brake",
                              "ml_no_brake"})
            self.assertFalse(any(r["ordered"] for r in shadows))
            path = os.path.join(d, "decisions-20261230.jsonl")
            with open(path, encoding="utf-8") as fh:
                logged = [json.loads(line) for line in fh]
            self.assertEqual(len([r for r in logged
                                  if r["record_type"] == "shadow"]), 4)
            s = summarize(load_logs(d))
            self.assertEqual(s["total_decisions"], 3)  # 그림자는 판단 수 제외
            self.assertEqual(s["order_count"], 0)
            self.assertIn("bold", s["shadow_profiles"])
            self.assertIn("cautious", s["shadow_profiles"])
            self.assertIsNotNone(s["shadow_profiles"]["bold"]["return_pct"])

    def test_no_shadow_flag(self):
        records = run_daily(["005930"], scores=SCORES, log_dir=None,
                            run_date="2026-12-30", shadow=False)
        self.assertFalse(any(r["record_type"] == "shadow" for r in records))


if __name__ == "__main__":
    unittest.main()
