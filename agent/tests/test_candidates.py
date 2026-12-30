import os
import sys
import tempfile
import unittest
from datetime import date, timedelta

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from candidates import (  # noqa: E402
    SOURCE_HIDDEN_GEM, SOURCE_INTEREST_SURGE, SOURCE_LIQUIDITY_CORE,
    WATCH_PANEL_CODES, add_quality_scores, build_candidates,
    collect_candidate_inputs)
from daily_run import run_daily  # noqa: E402
from kiwoom_client import KiwoomClient  # noqa: E402


def row(code, band="safe", z2=10.0, op=100, prev_op=90, margin=10.0,
        debt=50.0):
    return {
        "stock_code": code,
        "corp_name": f"회사{code}",
        "band": band,
        "z2": z2,
        "prev_z2": z2 - 0.5 if z2 is not None else None,
        "impairment_pct": -10.0,
        "bsns_year": 2025,
        "snapshot_date": "2026-12-30",
        "operating_profit": op,
        "prev_operating_profit": prev_op,
        "revenue": 1000,
        "operating_margin_pct": margin,
        "debt_ratio_pct": debt,
        "companies": {"corp_name": f"회사{code}", "stock_code": code},
    }


def market(price=10_000, avg=1_000_000_000, surge=1.0, vol=1.0):
    return {
        "price": price,
        "avg_trading_value_20d_krw": avg,
        "last_trading_value_krw": int(avg * surge),
        "surge_ratio": surge,
        "volatility_20d_pct": vol,
    }


def fixture():
    rows = {}
    markets = {}
    disclosures = {}
    shorts = {}
    # safe 100개: Z″ 상위 20개가 숨은 진주 1차 풀이다.
    for i in range(100):
        code = f"{i + 1:06d}"
        rows[code] = row(code, z2=20 - i * 0.1, margin=20 - i * 0.1,
                         debt=20 + i)
        markets[code] = market(vol=0.5 + i * 0.01)
        disclosures[code] = {"warning": 0, "reason": "", "events": []}
        shorts[code] = {"decision": "PASS", "multiplier": 1.0,
                        "order_cap_krw": None, "indicators": {},
                        "reasons": []}
    rows["000002"]["prev_operating_profit"] = -1   # 2년 연속 흑자 아님
    rows["000003"]["operating_profit"] = -1        # 2년 연속 흑자 아님
    disclosures["000004"] = {"warning": 1, "reason": "주의", "events": []}
    shorts["000005"] = {"decision": "DEFER", "multiplier": 1.0,
                        "order_cap_krw": None, "indicators": {},
                        "reasons": ["급락"]}
    markets["000001"]["surge_ratio"] = 4.0

    # 유동성 핵심 씨앗: grey 종목들, 거래대금 큰 순서로 준다.
    seed = []
    for i in range(10):
        code = f"100{i + 1:03d}"
        seed.append(code)
        rows[code] = row(code, band="grey", z2=1.0 - i * 0.05,
                         margin=5.0, debt=100 + i)
        markets[code] = market(avg=5_000_000_000 - i * 100_000_000,
                               vol=1.0 + i * 0.1)
        disclosures[code] = {"warning": 0, "reason": "", "events": []}
        shorts[code] = {"decision": "PASS", "multiplier": 1.0,
                        "order_cap_krw": None, "indicators": {},
                        "reasons": []}

    # 관심 급증 distress: 감시만 하고 선택하면 안 된다.
    rows["200001"] = row("200001", band="distress", z2=-2.0)
    markets["200001"] = market(surge=5.0)
    # 위험 감시 패널 중 하나가 회복해도 주문 대상이 아니다.
    rows["328130"] = row("328130", band="safe", z2=30.0)
    markets["328130"] = market(surge=6.0)
    disclosures["328130"] = {"warning": 0, "reason": "", "events": []}
    shorts["328130"] = {"decision": "PASS", "multiplier": 1.0,
                        "order_cap_krw": None, "indicators": {},
                        "reasons": []}
    return rows, markets, disclosures, shorts, seed


class CandidateFunnelTest(unittest.TestCase):
    def test_funnel_counts_queues_and_selection(self):
        rows, markets, disclosures, shorts, seed = fixture()
        held = {f"900{i:03d}" for i in range(28)}
        result = build_candidates(
            rows, market=markets, disclosures=disclosures,
            short_terms=shorts, held_codes=held,
            liquidity_seed_codes=seed, run_date="2026-12-31")
        counts = result["stage_counts"]
        self.assertEqual(counts["hidden_gem"]["top20_count"], 20)
        self.assertEqual(
            counts["hidden_gem"]["operating_profit_2y_positive"], 18)
        self.assertEqual(counts["hidden_gem"]["queue"], 15)
        self.assertEqual(counts["liquidity_core"]["seed_top60"], 10)
        self.assertEqual(counts["seats"], 2)
        self.assertEqual(counts["selected"], 2)
        self.assertEqual(
            {r["candidate_source"] for r in result["selected"]},
            {SOURCE_HIDDEN_GEM, SOURCE_LIQUIDITY_CORE})
        gem_queue = [r["stock_code"]
                     for r in result["queues"][SOURCE_HIDDEN_GEM]]
        self.assertEqual(gem_queue[0], "000001")
        for excluded in ("000002", "000003", "000004", "000005", "328130"):
            self.assertNotIn(excluded, gem_queue)
        surge_codes = [r["stock_code"] for r in result["surge_watch"]]
        self.assertIn("200001", surge_codes)
        self.assertNotIn("200001",
                         [r["stock_code"] for r in result["selected"]])
        selected_gem = next(r for r in result["selected"]
                            if r["candidate_source"] == SOURCE_HIDDEN_GEM)
        self.assertIn(SOURCE_INTEREST_SURGE,
                      selected_gem["candidate_sources"])
        panel = {r["stock_code"]: r for r in result["watch_panel"]}
        self.assertEqual(set(panel), WATCH_PANEL_CODES)
        self.assertTrue(panel["328130"]["recovered"])
        self.assertTrue(panel["328130"]["watch_only"])

    def test_missing_market_data_does_not_crash_sort(self):
        # 시장 자료가 없는 종목의 거래대금은 0으로 취급한다.
        # -(None) 연산으로 정렬이 죽던 버그의 회귀 테스트.
        rows, markets, disclosures, shorts, seed = fixture()
        markets["100001"] = {"price": 10_000,
                             "avg_trading_value_20d_krw": None,
                             "surge_ratio": None,
                             "volatility_20d_pct": None}
        result = build_candidates(
            rows, market=markets, disclosures=disclosures,
            short_terms=shorts, liquidity_seed_codes=seed,
            run_date="2026-12-31")
        self.assertEqual(result["stage_counts"]["selected"], 2)
        core_queue = [r["stock_code"]
                      for r in result["queues"][SOURCE_LIQUIDITY_CORE]]
        self.assertNotIn("100001", core_queue)

    def test_no_fill_when_one_source_empty_and_seat_limit(self):
        rows, markets, disclosures, shorts, seed = fixture()
        for code in list(disclosures):
            if code.startswith("0000"):
                disclosures[code] = {"warning": 2, "reason": "강함",
                                     "events": []}
        result = build_candidates(
            rows, market=markets, disclosures=disclosures,
            short_terms=shorts, held_codes=set(),
            liquidity_seed_codes=seed, run_date="2026-12-31")
        # 자리가 많아도 하루 신규 2개, 한 출처가 비면 다른 출처 1개만.
        self.assertEqual(len(result["selected"]), 1)
        self.assertEqual(result["selected"][0]["candidate_source"],
                         SOURCE_LIQUIDITY_CORE)

        rows, markets, disclosures, shorts, seed = fixture()
        held29 = {f"900{i:03d}" for i in range(29)}
        result = build_candidates(
            rows, market=markets, disclosures=disclosures,
            short_terms=shorts, held_codes=held29,
            liquidity_seed_codes=seed, run_date="2026-12-31")
        self.assertEqual(result["stage_counts"]["seats"], 1)
        self.assertEqual(len(result["selected"]), 1)

    def test_quality_missing_percentile_and_tie_break(self):
        items = [
            dict(row("000002", z2=5.0, margin=None, debt=None),
                 market=market(avg=2_000_000_000, vol=None)),
            dict(row("000001", z2=5.0, margin=None, debt=None),
                 market=market(avg=1_000_000_000, vol=None)),
        ]
        scored = add_quality_scores(items)
        self.assertEqual(scored[0]["stock_code"], "000002")  # 유동성 동점 해소
        self.assertEqual(scored[0]["quality_components_pct"]
                         ["operating_margin"], 50.0)

    def test_collect_inputs_batches_and_ranking_seed(self):
        rows, _markets, _disclosures, _shorts, seed = fixture()

        class FakeClient:
            def trading_value_ranking(self):
                return [{"stock_code": code, "rank": i + 1}
                        for i, code in enumerate(seed + ["200001"])]

            def daily_bars(self, code):
                start = date(2026, 11, 20)
                count = 5 if code == "000001" else 30  # 지표 결측 회귀
                return [{
                    "date": (start + timedelta(days=i)).strftime("%Y%m%d"),
                    "close": 10_000.0,
                    "volume": 100_000.0,
                    "trading_value": 1_000_000_000.0,
                } for i in range(count)]

        inputs = collect_candidate_inputs(
            rows, FakeClient(),
            disclosure_checker=lambda codes: {
                code: {"warning": 0, "reason": "", "events": []}
                for code in codes},
            run_date="2026-12-31")
        self.assertEqual(inputs["liquidity_seed_codes"][:len(seed)], seed)
        self.assertGreater(inputs["fetch_counts"]["daily_bars_calls"], 0)
        self.assertIn("000001", inputs["market"])
        self.assertEqual(inputs["short_terms"]["000001"]["decision"], "DEFER")
        self.assertEqual(inputs["short_terms"]["000006"]["decision"], "PASS")

    def test_ranking_failure_empties_liquidity_core_queue(self):
        rows, markets, disclosures, shorts, seed = fixture()
        # 순위 실패면 핵심 대기열은 비고, 숨은 진주만 선택된다.
        result = build_candidates(
            rows, market=markets, disclosures=disclosures,
            short_terms=shorts, liquidity_seed_codes=[],
            liquidity_ranking_failed=True, run_date="2026-12-31")
        self.assertEqual(
            result["queues"][SOURCE_LIQUIDITY_CORE], [])
        self.assertEqual(
            result["stage_counts"]["liquidity_core"]["queue"], 0)
        self.assertTrue(
            result["stage_counts"]["liquidity_ranking_failed"])
        self.assertEqual(
            {r["candidate_source"] for r in result["selected"]},
            {SOURCE_HIDDEN_GEM})
        # 수집 단계에서 순위 조회가 죽어도 같은 플래그가 선다.
        class BrokenRanking:
            def trading_value_ranking(self):
                raise RuntimeError("순위 조회 실패")

            def daily_bars(self, code):
                start = date(2026, 11, 20)
                return [{
                    "date": (start + timedelta(days=i)).strftime("%Y%m%d"),
                    "close": 10_000.0, "volume": 100_000.0,
                    "trading_value": 1_000_000_000.0,
                } for i in range(30)]

        inputs = collect_candidate_inputs(
            rows, BrokenRanking(),
            disclosure_checker=lambda codes: {
                code: {"warning": 0, "reason": "", "events": []}
                for code in codes},
            run_date="2026-12-31")
        self.assertTrue(inputs["liquidity_ranking_failed"])
        self.assertEqual(inputs["liquidity_seed_codes"], [])
        result = build_candidates(
            rows, market=inputs["market"],
            disclosures=inputs["disclosures"],
            short_terms=inputs["short_terms"],
            liquidity_seed_codes=inputs["liquidity_seed_codes"],
            liquidity_ranking_failed=inputs["liquidity_ranking_failed"],
            run_date="2026-12-31")
        self.assertEqual(result["queues"][SOURCE_LIQUIDITY_CORE], [])

    def test_old_snapshot_blocks_new_selection(self):
        rows, markets, disclosures, shorts, seed = fixture()
        # 스냅샷 2026-12-30, 실행 2027-01-03 = 4일 초과라 선택 없음
        result = build_candidates(
            rows, market=markets, disclosures=disclosures,
            short_terms=shorts, liquidity_seed_codes=seed,
            run_date="2027-01-03")
        self.assertEqual(result["selected"], [])
        self.assertEqual(result["queues"][SOURCE_HIDDEN_GEM], [])
        self.assertEqual(result["queues"][SOURCE_LIQUIDITY_CORE], [])
        self.assertTrue(result["stage_counts"]["snapshot_blocked"])
        self.assertEqual(result["stage_counts"]["snapshot_age_days"], 4)
        # 정확히 3일이면 선택된다
        result = build_candidates(
            rows, market=markets, disclosures=disclosures,
            short_terms=shorts, liquidity_seed_codes=seed,
            run_date="2027-01-02")
        self.assertEqual(len(result["selected"]), 2)
        self.assertFalse(result["stage_counts"]["snapshot_blocked"])

    def test_ranking_client_parse(self):
        os.environ["KIWOOM_APP_KEY"] = "test"
        os.environ["KIWOOM_SECRET_KEY"] = "test"
        os.environ["KIWOOM_MOCK"] = "1"
        client = KiwoomClient()
        client.token = "t"
        seen = {}

        def fake_post(path, body, api_id):
            seen.update(path=path, body=body, api_id=api_id)
            return {"return_code": 0, "trde_prica_upper": [
                {"stk_cd": "A005930", "stk_nm": "삼성전자",
                 "now_rank": "1", "pred_rank": "2", "cur_prc": "-176900",
                 "flu_rt": "-2.98", "trde_prica": "123456"}]}

        client._post = fake_post
        ranking = client.trading_value_ranking()
        self.assertEqual(seen["api_id"], "ka10032")
        self.assertEqual(ranking[0]["stock_code"], "005930")
        self.assertEqual(ranking[0]["trading_value_krw"], 123_456_000_000)


class DailyFunnelIntegrationTest(unittest.TestCase):
    def test_daily_run_records_funnel_and_excludes_panel(self):
        rows, markets, disclosures, shorts, seed = fixture()
        held_code = "300001"
        rows[held_code] = row(held_code, z2=8.0)
        markets[held_code] = market()
        disclosures[held_code] = {"warning": 0, "reason": "", "events": []}
        shorts[held_code] = {"decision": "PASS", "multiplier": 1.0,
                             "order_cap_krw": None, "indicators": {},
                             "reasons": []}
        held = {held_code} | {f"900{i:03d}" for i in range(27)}
        with tempfile.TemporaryDirectory() as d:
            records = run_daily(
                holdings=[{"stock_code": held_code, "corp_name": "보유",
                           "qty": 1, "tradeable_qty": 1,
                           "purchase_price": 10_000,
                           "eval_amount": 10_000,
                           "profit_rate_pct": 0.0}],
                held_codes=held, log_dir=d, run_date="2026-12-31",
                plan_only=True, shadow=False,
                candidate_rows=rows, candidate_market=markets,
                candidate_disclosures=disclosures,
                candidate_short_terms=shorts,
                liquidity_seed_codes=seed,
                sell_disclosures={held_code: disclosures[held_code]},
                sell_short_terms={held_code: shorts[held_code]})
            decisions = [r for r in records
                         if r.get("record_type") == "decision"]
            self.assertEqual(len(decisions), 30)  # 보유 28 + 신규 2
            self.assertTrue(all(r["stock_code"] not in WATCH_PANEL_CODES
                                for r in decisions))
            selected = [r for r in decisions if not r["held"]]
            self.assertEqual(len(selected), 2)
            self.assertTrue(all(r["candidate_source"] for r in selected))
            self.assertTrue(all(r["order_status"] == "planned"
                                for r in selected))
            held_record = next(r for r in decisions
                               if r["stock_code"] == held_code)
            self.assertEqual(held_record["weight_pct"], 0.0)
            self.assertGreater(held_record["target_weight_pct"], 0)
            types = [r.get("record_type") for r in records]
            self.assertIn("candidate_funnel", types)
            self.assertIn("candidate_queue", types)
            self.assertIn("candidate_watch", types)
            self.assertEqual(types.count("watch_panel"), 15)
            funnel = next(r for r in records
                          if r.get("record_type") == "candidate_funnel")
            self.assertEqual(funnel["stage_counts"]["selected"], 2)


if __name__ == "__main__":
    unittest.main()
