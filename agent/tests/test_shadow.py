import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from daily_run import collect_shadow_prices, run_daily  # noqa: E402
from shadow import (PROFILES, TYPE_PROFILES, initial_state,  # noqa: E402
                    init_state_file, is_preopen, load_state, run_shadow,
                    select_from_queues_detailed)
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
    def test_types_differ_only_by_budget_multiplier(self):
        # 세 유형은 배수 파생 값과 라벨을 빼면 전부 같아야 한다.
        derived = {"label", "budget_multiplier", "total_budget",
                   "base_pct", "risk_cap"}
        base = {k: v for k, v in TYPE_PROFILES["neutral"].items()
                if k not in derived}
        for name in ("bold", "cautious"):
            cfg = {k: v for k, v in TYPE_PROFILES[name].items()
                   if k not in derived}
            self.assertEqual(cfg, base, name)
        self.assertEqual(
            [TYPE_PROFILES[n]["total_budget"]
             for n in ("bold", "neutral", "cautious")],
            [200.0, 100.0, 50.0])
        self.assertEqual(
            [TYPE_PROFILES[n]["base_pct"]
             for n in ("bold", "neutral", "cautious")],
            [10.0, 5.0, 2.5])
        self.assertEqual(
            [TYPE_PROFILES[n]["risk_cap"]
             for n in ("bold", "neutral", "cautious")],
            [10.0, 5.0, 2.5])

    def test_bold_and_cautious_amounts_from_multiplier_only(self):
        records = run_shadow(PASS, prices=PRICES, run_date="2027-01-04",
                             run_at="2027-01-04T10:05:00+09:00",
                             capital=10_000_000, log_dir=None,
                             state=initial_state(10_000_000))
        by_profile = {r["profile"]: r for r in records}
        bold, cautious = by_profile["bold"], by_profile["cautious"]
        self.assertEqual(bold["config"]["total_budget"], 200.0)
        self.assertEqual(cautious["config"]["total_budget"], 50.0)
        # 상한은 세 유형 모두 5%(50만원). 기본 목표와 위험량
        # 상한만 배수에서 파생한다(공격 10%/10단위, 보수 2.5%/2.5단위).
        for rec, base_pct, risk_cap in ((bold, 10.0, 10.0),
                                        (cautious, 2.5, 2.5)):
            self.assertEqual(rec["config"]["cap_pct"], 5.0)
            self.assertEqual(rec["config"]["base_pct"], base_pct)
            self.assertEqual(rec["config"]["risk_cap"], risk_cap)
            self.assertEqual(rec["config"]["allowed_bands"],
                             ["safe", "grey"])
            for target in rec["targets"]:
                self.assertLessEqual(target["weight_pct"], 5.0)
        bold_codes = {t["stock_code"] for t in bold["targets"]}
        cautious_codes = {t["stock_code"] for t in cautious["targets"]}
        # 허용 구간이 같으므로 grey는 둘 다 사고 distress는 둘 다 막는다.
        self.assertIn("000660", bold_codes)
        self.assertIn("000660", cautious_codes)
        self.assertNotIn("328130", bold_codes)
        self.assertNotIn("328130", cautious_codes)
        # 금액은 배수만큼 갈린다: 보수형 종목당 최대 2.5%(25만원).
        self.assertTrue(all(t["target_amount_krw"] <= 250_000
                            for t in cautious["targets"]))
        self.assertGreater(bold["invested_krw"], cautious["invested_krw"])
        self.assertFalse(any(r["ordered"] for r in records))
        self.assertTrue(all(r["virtual"] for r in records))
        self.assertTrue(all(t["side"].startswith("virtual_")
                            for r in records for t in r["trades"]))

    def test_return_and_state_persist_and_duplicate_skipped(self):
        with tempfile.TemporaryDirectory() as d:
            day1 = run_shadow(PASS, prices=PRICES, run_date="2027-01-04",
                              capital=10_000_000, log_dir=d)
            self.assertTrue(os.path.exists(os.path.join(d, "shadow_state_v2.json")))
            # 같은 날 재실행은 중복 거래 없이 건너뛴다
            again = run_shadow(PASS, prices=PRICES, run_date="2027-01-04",
                               capital=10_000_000, log_dir=d)
            self.assertTrue(all(r["status"] == "duplicate_skipped"
                                for r in again))
            self.assertTrue(all(not r["trades"] for r in again))
            # 다음 날 전 종목 +10%면 투자 비중만큼 수익률이 오른다
            up = {c: p * 1.1 for c, p in PRICES.items()}
            day2 = run_shadow(PASS, prices=up, run_date="2027-01-05",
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
            self.assertEqual(state["bold"]["last_date"], "2027-01-05")
            self.assertEqual(day1[0]["return_pct"], 0.0)

    def test_short_term_defer_holds_existing_but_blocks_new(self):
        state = initial_state(10_000_000)
        run_shadow(PASS, prices=PRICES, run_date="2027-01-04",
                   capital=10_000_000, log_dir=None, state=state)
        defer = {"005930": {"decision": "DEFER", "multiplier": 1.0,
                            "order_cap_krw": None}}
        records = run_shadow(PASS, short_term_results=defer, prices=PRICES,
                             run_date="2027-01-05", capital=10_000_000,
                             log_dir=None, state=state)
        for r in records:
            sold = {t["stock_code"] for t in r["trades"]
                    if t["side"] == "virtual_sell"}
            self.assertNotIn("005930", sold)  # 충격만으로 팔지 않음
            self.assertIn("005930", state[r["profile"]]["positions"])

    def test_missing_price_excluded_not_fatal(self):
        records = run_shadow(PASS, prices={"005930": 100_000},
                             run_date="2027-01-04", capital=10_000_000,
                             log_dir=None, state=initial_state(10_000_000))
        bold = {r["profile"]: r for r in records}["bold"]
        self.assertIn("000660", bold["missing_price_codes"])
        self.assertEqual({t["stock_code"] for t in bold["targets"]},
                         {"005930"})


class ShadowV2Test(unittest.TestCase):
    ONE = [{"stock_code": "005930", "corp_name": "삼성전자",
            "band": "safe", "z2": 7.97, "llm_warning": 0}]

    def test_before_start_v1_frozen_and_no_v2_state(self):
        with tempfile.TemporaryDirectory() as d:
            v1 = os.path.join(d, "shadow_state.json")
            with open(v1, "w", encoding="utf-8") as fh:
                fh.write('{"bold": {"positions": {"005930": {"qty": 1.5}}}}')
            records = run_shadow(self.ONE, prices={"005930": 30_000},
                                 run_date="2026-12-30",
                                 capital=10_000_000, log_dir=d)
            self.assertTrue(all(r["status"] == "v2_not_started"
                                for r in records))
            self.assertTrue(all(r["shadow_version"] == 2 for r in records))
            self.assertTrue(all(not r["trades"] for r in records))
            with open(v1, encoding="utf-8") as fh:
                self.assertIn("1.5", fh.read())
            self.assertFalse(os.path.exists(
                os.path.join(d, "shadow_state_v2.json")))

    def test_first_half_integer_then_second_next_day(self):
        state = initial_state(10_000_000)
        day1 = run_shadow(self.ONE, prices={"005930": 30_000},
                          run_date="2027-01-04", capital=10_000_000,
                          log_dir=None, state=state)
        rec = {r["profile"]: r for r in day1}["ml_brake"]
        # 목표 50만원, 1차 계획 25만원, 정수 8주=24만원만 체결.
        self.assertEqual(rec["status"], "virtual_v2")
        self.assertEqual(rec["trades"][0]["qty"], 8)
        self.assertEqual(rec["trades"][0]["tranche"], 1)
        self.assertEqual(rec["buy_krw"], 240_000)
        self.assertEqual(rec["cost"]["applied"], False)
        self.assertEqual(state["ml_brake"]["positions"]["005930"]["qty"], 8)
        self.assertEqual(
            state["ml_brake"]["staged"]["005930"]["remaining_amount_krw"],
            250_000)
        day2 = run_shadow(self.ONE, prices={"005930": 30_000},
                          run_date="2027-01-05", capital=10_000_000,
                          log_dir=None, state=state)
        rec2 = {r["profile"]: r for r in day2}["ml_brake"]
        self.assertEqual(rec2["trades"][0]["qty"], 8)
        self.assertEqual(rec2["trades"][0]["tranche"], 2)
        self.assertEqual(state["ml_brake"]["positions"]["005930"]["qty"], 16)
        self.assertEqual(state["ml_brake"]["staged"], {})
        self.assertEqual(rec2["cumulative_buy_krw"], 480_000)
        self.assertEqual(rec2["cumulative_sell_krw"], 0)

    def test_second_cancelled_when_item_disappears_but_hold(self):
        state = initial_state(10_000_000)
        run_shadow(self.ONE, prices={"005930": 30_000},
                   run_date="2027-01-04", capital=10_000_000,
                   log_dir=None, state=state)
        day2 = run_shadow([], prices={"005930": 30_000},
                          run_date="2027-01-05", capital=10_000_000,
                          log_dir=None, state=state)
        rec = {r["profile"]: r for r in day2}["ml_brake"]
        self.assertEqual(rec["trades"], [])
        self.assertEqual(len(rec["cancelled_staged"]), 1)
        self.assertIn("005930", state["ml_brake"]["positions"])

    def test_no_drift_rebalance_after_staged_done(self):
        state = initial_state(10_000_000)
        for day, price in (("2027-01-04", 30_000), ("2027-01-05", 30_000)):
            run_shadow(self.ONE, prices={"005930": price}, run_date=day,
                       capital=10_000_000, log_dir=None, state=state)
        # 가격 2배로 목표 비중을 넘어도 드리프트 매도는 없다.
        day3 = run_shadow(self.ONE, prices={"005930": 60_000},
                          run_date="2027-01-06", capital=10_000_000,
                          log_dir=None, state=state)
        rec = {r["profile"]: r for r in day3}["ml_brake"]
        self.assertEqual(rec["trades"], [])
        self.assertEqual(state["ml_brake"]["positions"]["005930"]["qty"], 16)

    def test_mandatory_sell_reuses_plan_sells(self):
        state = initial_state(10_000_000)
        run_shadow(self.ONE, prices={"005930": 30_000},
                   run_date="2027-01-04", capital=10_000_000,
                   log_dir=None, state=state)
        critical = [dict(self.ONE[0], band="critical", z2=-5.0)]
        day2 = run_shadow(critical, prices={"005930": 30_000},
                          run_date="2027-01-05", capital=10_000_000,
                          log_dir=None, state=state)
        rec = {r["profile"]: r for r in day2}["ml_brake"]
        self.assertEqual(rec["sell_plans"][0]["decision"], "SELL_ALL")
        self.assertEqual(rec["trades"][0]["side"], "virtual_sell")
        self.assertEqual(rec["trades"][0]["qty"], 8)
        self.assertEqual(rec["sell_krw"], 240_000)
        self.assertNotIn("005930", state["ml_brake"]["positions"])
        self.assertEqual(state["ml_brake"]["staged"], {})

    def test_warning_reduce_reuses_plan_sells(self):
        state = initial_state(10_000_000)
        profile = state["ml_brake"]
        profile["cash_krw"] = 10_000_000 - 310_000
        profile["positions"] = {"005930": {
            "qty": 31, "last_price": 10_000, "corp_name": "삼성전자",
            "band": "safe", "purchase_date": "2027-01-04",
            "normal_target_weight_pct": 5.0}}
        item = [dict(self.ONE[0], llm_warning=2)]
        records = run_shadow(item, prices={"005930": 10_000},
                             run_date="2027-01-05", capital=10_000_000,
                             log_dir=None, state=state)
        rec = {r["profile"]: r for r in records}["ml_brake"]
        self.assertEqual(rec["sell_plans"][0]["decision"], "REDUCE")
        self.assertEqual(rec["trades"][0]["qty"], 6)
        self.assertEqual(profile["positions"]["005930"]["qty"], 25)

    def test_fallback_price_holds_new_buy_and_marks_formula_diff(self):
        state = initial_state(10_000_000)
        records = run_shadow(
            self.ONE, prices={"005930": 20_000}, run_date="2027-01-04",
            capital=10_000_000, log_dir=None, state=state,
            price_sources={"005930": "last_close_fallback"})
        rec = {r["profile"]: r for r in records}["ml_brake"]
        self.assertEqual(rec["trades"], [])
        self.assertEqual(rec["fallback_price_codes"], ["005930"])
        self.assertEqual(rec["deferred_trades"][0]["reason_code"],
                         "fallback_price_trade_held")
        self.assertEqual(state["ml_brake"]["positions"], {})
        cond = rec["execution_conditions"]
        self.assertTrue(cond["fallback_price_trade_held"])
        self.assertTrue(
            cond["second_tranche_formula"]["differs_from_main"])
        self.assertIn("warning multiplier",
                      cond["second_tranche_formula"]["main_build_plan"])

    def test_fallback_price_holds_second_and_sell_keeps_staged(self):
        state = initial_state(10_000_000)
        run_shadow(self.ONE, prices={"005930": 30_000},
                   run_date="2027-01-04", capital=10_000_000,
                   log_dir=None, state=state,
                   price_sources={"005930": "current"})
        critical = [dict(self.ONE[0], band="critical", z2=-5.0)]
        records = run_shadow(
            critical, prices={"005930": 20_000}, run_date="2027-01-05",
            capital=10_000_000, log_dir=None, state=state,
            price_sources={"005930": "last_close_fallback"})
        rec = {r["profile"]: r for r in records}["ml_brake"]
        self.assertEqual(rec["trades"], [])
        self.assertEqual(
            {d["side"] for d in rec["deferred_trades"]},
            {"virtual_sell", "virtual_buy"})
        self.assertIn("005930", state["ml_brake"]["positions"])
        self.assertIn("005930", state["ml_brake"]["staged"])
        self.assertEqual(rec["cancelled_staged"], [])

    def test_corrupt_v2_state_raises_not_reset(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "shadow_state_v2.json"), "w",
                      encoding="utf-8") as fh:
                fh.write("{broken")
            with self.assertRaises(ValueError):
                load_state(d, 10_000_000)

    def test_missing_profile_in_v2_state_raises_not_reset(self):
        # 클로드 재검수 2026-12-30 지적 2: 프로필이 빠지면 그
        # 프로필만 현금 100%로 조용히 부활하면 안 된다.
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "shadow_state_v2.json"), "w",
                      encoding="utf-8") as fh:
                json.dump({}, fh)
            with self.assertRaises(ValueError):
                load_state(d, 10_000_000, "2027-01-05")

    def test_preopen_late_open_day_holds_trades(self):
        # 2027-01-04 정규장은 10:00 개장이라 09:30 가격은 전일
        # 종가다. 그 가격으로 사면 밤사이 갭을 피하게 된다.
        self.assertTrue(is_preopen("2027-01-04",
                                   "2027-01-04T09:30:00+09:00"))
        self.assertFalse(is_preopen("2027-01-04",
                                    "2027-01-04T10:05:00+09:00"))
        self.assertFalse(is_preopen("2027-01-05",
                                    "2027-01-05T09:30:00+09:00"))
        state = initial_state(10_000_000)
        records = run_shadow(
            self.ONE, prices={"005930": 20_000}, run_date="2027-01-04",
            run_at="2027-01-04T09:30:00+09:00", capital=10_000_000,
            log_dir=None, state=state,
            price_sources={"005930": "current"})
        rec = {r["profile"]: r for r in records}["ml_brake"]
        self.assertEqual(rec["trades"], [])
        self.assertEqual(rec["price_sources"]["005930"],
                         "preopen_last_close")
        self.assertTrue(rec["execution_conditions"]
                        ["preopen_price_trade_held"])
        self.assertEqual(rec["execution_conditions"]
                         ["market_open_time"], "10:00")
        self.assertEqual(state["ml_brake"]["positions"], {})

    def test_init_state_file_creates_then_keeps_existing(self):
        with tempfile.TemporaryDirectory() as d:
            path, created = init_state_file(d, 10_000_000)
            self.assertTrue(created)
            self.assertTrue(os.path.exists(path))
            # 시작일 이후에도 파일이 있어 조용히 재시작하지 않는다.
            state = load_state(d, 10_000_000, "2027-01-05")
            self.assertEqual(set(state), set(PROFILES))
            path2, created2 = init_state_file(d, 10_000_000)
            self.assertEqual(path2, path)
            self.assertFalse(created2)

    def test_missing_v2_state_after_start_raises(self):
        with tempfile.TemporaryDirectory() as d:
            # 시작일 당일에는 파일 없음이 정상(첫 시작)이다.
            state = load_state(d, 10_000_000, "2027-01-04")
            self.assertEqual(set(state), set(PROFILES))
            with self.assertRaises(ValueError):
                load_state(d, 10_000_000, "2027-01-05")


class ShadowDailyIntegrationTest(unittest.TestCase):
    def test_daily_log_and_summary_include_shadow(self):
        with tempfile.TemporaryDirectory() as d:
            records = run_daily(["005930", "000660", "341170"], scores=SCORES,
                                log_dir=d, run_date="2027-01-04",
                                shadow_prices=PRICES)
            shadows = [r for r in records if r["record_type"] == "shadow"]
            decisions = [r for r in records if r["record_type"] == "decision"]
            self.assertEqual(len(decisions), 3)
            self.assertEqual({r["profile"] for r in shadows},
                             {"bold", "cautious", "ml_brake",
                              "ml_no_brake"})
            self.assertFalse(any(r["ordered"] for r in shadows))
            path = os.path.join(d, "decisions-20270104.jsonl")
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

    def test_current_price_first_last_close_only_fallback(self):
        class Client:
            def stock_info(self, code):
                if code == "000660":
                    raise RuntimeError("429")
                return {"cur_prc": "-30000"}
        short = {
            "005930": {"decision": "PASS",
                       "indicators": {"last_close": 20_000}},
            "000660": {"decision": "PASS",
                       "indicators": {"last_close": 20_000}},
        }
        prices, sources = collect_shadow_prices(
            Client(), ["005930", "000660"], short_term_results=short)
        self.assertEqual(prices, {"005930": 30_000, "000660": 20_000})
        self.assertEqual(sources, {"005930": "current",
                                   "000660": "last_close_fallback"})

    def test_daily_shadow_connection_uses_current_and_marks_conditions(self):
        class Client:
            mock = True
            def stock_info(self, code):
                return {"cur_prc": "30000"}
            def holdings(self):
                return set()
        short = {"005930": {"decision": "PASS", "multiplier": 1.0,
                            "order_cap_krw": None,
                            "indicators": {"last_close": 20_000}}}
        records = run_daily(["005930"], scores=SCORES, client=Client(),
                            log_dir=None, run_date="2027-01-04",
                            short_term_results=short,
                            shadow_state=initial_state(10_000_000))
        rec = [r for r in records if r["record_type"] == "shadow"
               and r["profile"] == "ml_brake"][0]
        self.assertEqual(rec["price_sources"]["005930"], "current")
        self.assertEqual(rec["trades"][0]["price_krw"], 30_000)
        self.assertEqual(rec["trades"][0]["price_source"], "current")
        self.assertFalse(
            rec["execution_conditions"]["intraday_gate_applied"])
        self.assertFalse(
            rec["execution_conditions"]["direct_comparison_with_main"])

    def test_disclosure_failure_holds_second_and_no_disclosure_sell(self):
        state = initial_state(10_000_000)
        run_shadow(ShadowV2Test.ONE, prices={"005930": 30_000},
                   run_date="2027-01-04", capital=10_000_000,
                   log_dir=None, state=state)
        warned = [dict(ShadowV2Test.ONE[0], llm_warning=2)]
        records = run_shadow(
            warned, prices={"005930": 30_000}, run_date="2027-01-05",
            capital=10_000_000, log_dir=None, state=state,
            disclosure_failed_codes={"005930"})
        rec = {r["profile"]: r for r in records}["ml_brake"]
        self.assertEqual(rec["disclosure_failed_codes"], ["005930"])
        self.assertEqual(rec["trades"], [])
        self.assertEqual(len(rec["cancelled_staged"]), 1)
        self.assertIn("공시 조회 실패", rec["cancelled_staged"][0]["reason"])
        self.assertIn("005930", state["ml_brake"]["positions"])
        self.assertNotEqual(rec["sell_plans"][0]["decision"], "REDUCE")

    def test_daily_missing_state_after_start_not_silent_restart(self):
        # daily_run 경로가 run_date를 넘기지 않으면 시작일 이후
        # 빈 로그 폴더에서 현금 100%로 조용히 재시작된다.
        with tempfile.TemporaryDirectory() as d:
            records = run_daily(["005930"], scores=SCORES, log_dir=d,
                                run_date="2027-01-05",
                                shadow_prices=PRICES)
            shadows = [r for r in records
                       if r["record_type"] == "shadow"]
            self.assertEqual(len(shadows), 1)
            self.assertEqual(shadows[0]["status"], "error")
            self.assertIn("상태 파일 없음", shadows[0]["error"])
            self.assertFalse(os.path.exists(
                os.path.join(d, "shadow_state_v2.json")))

    def test_no_shadow_flag(self):
        records = run_daily(["005930"], scores=SCORES, log_dir=None,
                            run_date="2027-01-04", shadow=False)
        self.assertFalse(any(r["record_type"] == "shadow" for r in records))


if __name__ == "__main__":
    unittest.main()


class ShadowSelectionSeparationTest(unittest.TestCase):
    def _queues(self):
        def item(code, band, qrank, queue_rank, ml=False):
            return {"stock_code": code, "corp_name": code, "band": band,
                    "z2": 5.0 if band == "safe" else 0.5,
                    "llm_warning": 0, "quality_score": 90 - qrank,
                    "quality_rank": qrank, "queue_rank": queue_rank,
                    "ml_brake": ml}
        return {
            "liquidity_core": [
                item("100001", "grey", 1, 1),
                item("100002", "safe", 2, 3, ml=True),
                item("100003", "safe", 3, 2),
                item("100004", "safe", 4, 4),
                item("100005", "safe", 5, 5),
            ],
            "hidden_gem": [
                item("200001", "safe", 1, 1),
                item("100001", "grey", 2, 2),  # 중복: 다음 순위 탐색
                item("200003", "safe", 3, 3),
                item("200004", "safe", 4, 4),
            ],
        }

    def test_same_queues_same_order_amounts_differ_by_multiplier(self):
        queues = self._queues()
        pool = [i for q in queues.values() for i in q]
        prices = {i["stock_code"]: 10_000 for i in pool}
        with tempfile.TemporaryDirectory() as d:
            records = run_shadow(pool, prices=prices,
                                 run_date="2027-01-04",
                                 capital=10_000_000, log_dir=d,
                                 state=initial_state(10_000_000),
                                 queues=queues)
            by = {r["profile"]: r for r in records}
            # 하루 신규 6, 출처당 3, 상한 5%는 세 유형 공통 틀.
            for r in records:
                self.assertEqual(len(r["selected_codes"]), 6, r["profile"])
                self.assertEqual(
                    len(r["selected_by_source"]["liquidity_core"]), 3)
                self.assertEqual(
                    len(r["selected_by_source"]["hidden_gem"]), 3)
                self.assertEqual(r["config"]["cap_pct"], 5.0)
                self.assertFalse(r["ordered"])
                self.assertEqual(len(set(r["selected_codes"])), 6)
            # 허용 구간·대기열 순서가 같아 첫날 선택은 같고,
            # 금액만 배수만큼 갈린다(공격 > 중립 쌍 > 보수).
            self.assertEqual(by["bold"]["selected_codes"],
                             by["cautious"]["selected_codes"])
            self.assertEqual(by["bold"]["selected_codes"],
                             by["ml_brake"]["selected_codes"])
            self.assertGreater(by["bold"]["invested_krw"],
                               by["ml_brake"]["invested_krw"])
            self.assertGreater(by["ml_brake"]["invested_krw"],
                               by["cautious"]["invested_krw"])
            # 계획 파일이 유형마다 따로 남고 본체 계획과 섞이지 않는다.
            for name in ("bold", "cautious"):
                path = os.path.join(
                    d, f"shadow-plan-v2-{name}-20270104.json")
                self.assertTrue(os.path.exists(path), path)
                with open(path, encoding="utf-8") as fh:
                    plan = json.load(fh)
                self.assertEqual(plan["profile"], name)
                self.assertTrue(plan["virtual"])
                self.assertFalse(plan["ordered"])
                self.assertEqual(len(plan["items"]), 6)
                self.assertEqual(
                    plan["planned_total_krw"],
                    by[name]["plan_planned_total_krw"])
                self.assertTrue(all(
                    i["planned_amount_krw"]
                    == (i["target_amount_krw"] + 1) // 2
                    for i in plan["items"]))
            self.assertFalse(os.path.exists(
                os.path.join(d, "plan-20270104.json")))

    def test_budget_limit_skips_to_next_rank(self):
        # 예산이 차면 비싼 후보를 건너뛰고 다음 순위를 탐색한다.
        # 보수형(예산 50)에 보유 사용량 48을 주면 종목당 사용량
        # 2.5인 safe 후보 1개만 들어가고 나머지는 건너뛴다.
        queues = self._queues()
        selected, skipped = select_from_queues_detailed(
            TYPE_PROFILES["cautious"], queues, {}, set(),
            equity=10_000_000, cash_krw=10_000_000,
            held_budget_used=48.0)
        self.assertLessEqual(len(selected), 1)
        self.assertTrue(skipped)
        # 같은 조건에서 공격형(예산 200)은 6종목을 다 뽑는다.
        selected_bold, skipped_bold = select_from_queues_detailed(
            TYPE_PROFILES["bold"], queues, {}, set(),
            equity=10_000_000, cash_krw=10_000_000,
            held_budget_used=48.0)
        self.assertEqual(len(selected_bold), 6)
        self.assertEqual(skipped_bold, [])
