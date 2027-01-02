import json
import os
import sys
import tempfile
import unittest
from datetime import date

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from daily_run import run_daily  # noqa: E402
from export_ops import export, fetch_holdings  # noqa: E402
from kiwoom_client import KiwoomClient  # noqa: E402
from short_term import apply_short_term, drop_today_bar, evaluate, parse_bars  # noqa: E402
from summary import load_logs, summarize  # noqa: E402


def bars(closes, volume=1_000_000):
    return [{"date": f"2026{(i // 28) + 1:02d}{(i % 28) + 1:02d}",
             "close": float(c), "volume": float(volume),
             "trading_value": float(c) * volume}
            for i, c in enumerate(closes)]


def flat(n=70, price=10_000):
    return bars([price] * n)


class ParseBarsTest(unittest.TestCase):
    def test_defensive_parse_and_sort(self):
        rows = [
            {"dt": "20261230", "cur_prc": "-10500", "trde_qty": "1,000"},
            {"dt": "20261229", "cur_prc": "10000", "trde_qty": "2000",
             "trde_prica": "20"},  # 백만원 단위 -> 2,000만원
            {"dt": "20261228", "cur_prc": "0"},          # 버림
            {"dt": "20261227"},                           # 버림
            "junk",
        ]
        out = parse_bars(rows)
        self.assertEqual([b["date"] for b in out], ["20261229", "20261230"])
        self.assertEqual(out[1]["close"], 10500)  # 하락 음수 표기 절댓값
        self.assertEqual(out[0]["trading_value"], 20_000_000)
        self.assertEqual(out[1]["trading_value"], 10500 * 1000)

    def test_daily_bars_calls_ka10081_adjusted(self):
        os.environ["KIWOOM_APP_KEY"] = "test"
        os.environ["KIWOOM_SECRET_KEY"] = "test"
        os.environ["KIWOOM_MOCK"] = "1"
        c = KiwoomClient()
        c.token = "t"
        seen = {}

        def fake_post(path, body, api_id):
            seen.update(path=path, body=body, api_id=api_id)
            return {"return_code": 0, "stk_dt_pole_chart_qry": [
                {"dt": "20261230", "cur_prc": "10000", "trde_qty": "10"}]}
        c._post = fake_post
        out = c.daily_bars("005930", base_dt="20261230")
        self.assertEqual(seen["api_id"], "ka10081")
        # 깨진 행 손상 정보가 클라이언트 경계를 살아남아야 한다.
        def fake_post_broken(path, body, api_id):
            return {"return_code": 0, "stk_dt_pole_chart_qry": [
                {"dt": "20261230", "cur_prc": "", "trde_qty": "100"},
                {"dt": "20261229", "cur_prc": "10000", "trde_qty": "100"}]}
        c._post = fake_post_broken
        out = c.daily_bars("005930", base_dt="20261230")
        self.assertEqual([d.strftime("%Y%m%d") for d in out.invalid_dates],
                         ["20261230"])
        self.assertEqual(seen["body"]["upd_stkpc_tp"], "1")  # 수정주가
        self.assertEqual(out[0]["close"], 10000)


class EvaluateTest(unittest.TestCase):
    def test_flat_passes_with_liquidity_cap(self):
        v = evaluate(flat(), today=date(2026, 3, 15))
        self.assertEqual(v["decision"], "PASS")
        self.assertEqual(v["multiplier"], 1.0)
        # 평균 거래대금 100억 x 0.1% = 1,000만원
        self.assertEqual(v["order_cap_krw"], 10_000_000)
        self.assertEqual(v["indicators"]["return_1d_pct"], 0.0)

    def test_shock_down_defers(self):
        v = evaluate(bars([10_000] * 69 + [9_200]), today=date(2026, 3, 15))  # 전일 -8%
        self.assertEqual(v["decision"], "DEFER")
        self.assertIn("급락", v["reasons"][0])

    def test_shock_up_defers(self):
        v = evaluate(bars([10_000] * 69 + [11_100]), today=date(2026, 3, 15))  # 전일 +11%
        self.assertEqual(v["decision"], "DEFER")

    def test_five_day_drop_defers(self):
        closes = [10_000] * 65 + [9_700, 9_400, 9_100, 8_900, 8_700]
        v = evaluate(bars(closes), today=date(2026, 3, 15))  # 5일 -13%, 전일은 -2.2%
        self.assertEqual(v["decision"], "DEFER")
        self.assertIn("5일", v["reasons"][0])

    def test_drawdown_defers(self):
        closes = [10_000] * 10 + [14_000] + [9_700] * 59  # 고점 대비 -30.7%
        v = evaluate(bars(closes), today=date(2026, 3, 15))
        self.assertEqual(v["decision"], "DEFER")
        self.assertIn("낙폭", v["reasons"][0])

    def test_penny_streak_excludes(self):
        v = evaluate(bars([900] * 70), today=date(2026, 3, 15))
        self.assertEqual(v["decision"], "EXCLUDE")
        self.assertEqual(v["indicators"]["below_1000_streak_days"], 70)

    def test_volatility_multiplier(self):
        # 앞 50일 평탄, 최근 20일 출렁임 -> 변동성 비율 상승
        closes = [10_000] * 50
        price = 10_000
        for i in range(20):
            price = int(price * (1.03 if i % 2 == 0 else 0.97))
            closes.append(price)
        v = evaluate(bars(closes), today=date(2026, 3, 15))
        self.assertGreater(v["indicators"]["volatility_ratio"], 1.25)
        self.assertIn(v["multiplier"], (1.5, 2.0))

    def test_failure_is_defer_fail_closed(self):
        self.assertEqual(evaluate(None, error="429")["decision"], "DEFER")
        self.assertEqual(evaluate(flat(10))["decision"], "DEFER")  # 일봉 부족


    def test_today_incomplete_bar_removed(self):
        rows = flat(70) + [{"date": "20260315", "close": 5000.0,
                            "volume": 1.0, "trading_value": 5000.0}]
        kept = drop_today_bar(rows, today=date(2026, 3, 15))
        self.assertEqual(len(kept), 70)
        v = evaluate(rows, today=date(2026, 3, 15))
        # 오늘 -50% 미완성 봉이 판정에 들어가지 않는다
        self.assertEqual(v["decision"], "PASS")
        self.assertEqual(v["indicators"]["bars"], 70)

    def test_60d_indicators_none_below_61_bars(self):
        v = evaluate(flat(40), today=date(2026, 2, 13))
        self.assertIsNone(v["indicators"]["volatility_60d_pct"])
        self.assertIsNone(v["indicators"]["volatility_ratio"])
        self.assertIsNone(v["indicators"]["drawdown_60d_pct"])
        self.assertIsNotNone(v["indicators"]["volatility_20d_pct"])
        v61 = evaluate(flat(61), today=date(2026, 3, 6))
        self.assertIsNotNone(v61["indicators"]["drawdown_60d_pct"])

    def test_apply_only_shrinks(self):
        defer = {"decision": "DEFER", "multiplier": 1.0, "order_cap_krw": None}
        self.assertEqual(apply_short_term(10.0, 1_000_000, defer), (0.0, 0))
        shrink = {"decision": "PASS", "multiplier": 2.0,
                  "order_cap_krw": 300_000}
        w, amt = apply_short_term(10.0, 1_000_000, shrink)
        self.assertEqual(amt, 300_000)  # 유동성 상한이 더 작다
        self.assertEqual(w, 3.0)  # 상한 비율만큼 비중도 함께 준다
        # 배수가 1 미만인 판정은 깨진 판정이라 0으로 막는다
        bad = {"decision": "PASS", "multiplier": 0.5, "order_cap_krw": None}
        self.assertEqual(apply_short_term(10.0, 1_000_000, bad), (0.0, 0))


SCORES = {
    "005930": {"band": "safe", "z2": 7.97, "impairment_pct": -10.0,
               "bsns_year": 2025, "companies": {"corp_name": "삼성전자"}},
    "341170": {"band": "critical", "z2": -17.42, "impairment_pct": 167.2,
               "bsns_year": 2025, "companies": {"corp_name": "퓨쳐메디신"}},
}


class DailyRunShortTermTest(unittest.TestCase):
    def test_deferred_stock_not_ordered_and_logged(self):
        verdicts = {"005930": evaluate(bars([10_000] * 69 + [9_200]), today=date(2026, 3, 15))}

        class FakeClient:
            mock = True
            orders = []

            def stock_info(self, code):
                return {"cur_prc": "100000"}

            def order(self, code, qty, price=0, side="buy", dry_run=True):
                self.orders.append(code)
                return {"return_code": 0, "return_msg": "완료", "ord_no": "1"}

        with tempfile.TemporaryDirectory() as d:
            records = run_daily(["005930", "341170"], scores=SCORES,
                                execute=True, plan_only=True,
                                client=FakeClient(),
                                short_term_results=verdicts, log_dir=d,
                                run_date="2026-12-30")
            by_code = {r["stock_code"]: r for r in records}
            self.assertEqual(by_code["005930"]["order_status"], "deferred")
            self.assertEqual(by_code["005930"]["weight_pct"], 0.0)
            self.assertGreater(by_code["005930"]["base_weight_pct"], 0)
            self.assertFalse(by_code["005930"]["ordered"])
            self.assertEqual(by_code["005930"]["short_term"]["decision"],
                             "DEFER")
            # 차단 종목은 단기 층이 되살리지 않는다
            self.assertIsNone(by_code["341170"]["short_term"])
            self.assertTrue(by_code["341170"]["blocked"])
            s = summarize(load_logs(d))
            self.assertEqual(s["deferred_count"], 1)
            self.assertEqual(s["blocked_count"], 1)

    def test_export_ops_writes_dashboard_json(self):
        with tempfile.TemporaryDirectory() as d:
            run_daily(["005930"], scores=SCORES, log_dir=d,
                      run_date="2026-12-30",
                      short_term_results={"005930": evaluate(flat(), today=date(2026, 3, 15))})
            out = os.path.join(d, "ops_summary.json")
            payload = export(log_dir=d, out_path=out)
            self.assertEqual(payload["operating_days"], 1)
            self.assertEqual(payload["total_decisions"], 1)
            self.assertIn("deferred_count", payload)
            with open(out, encoding="utf-8") as f:
                self.assertEqual(json.load(f)["order_count"], 0)

    def test_fetch_holdings_includes_cash_and_principal(self):
        # 보유가 있어도 예수금·원금이 빠지면 총 평가액이 보유
        # 평가액으로 잘못 표시된다. 실제 조회값을 함께 싣는다.
        class Client:
            mock = True

            def holdings_detail(self):
                return [{"stock_code": "145020", "corp_name": "휴젤",
                         "qty": 2, "purchase_price": 207_000,
                         "eval_amount": 414_000,
                         "profit_rate_pct": -0.9}]

            def cash_detail(self):
                return {"deposit_krw": 10_000_000,
                        "d2_deposit_krw": 9_202_830,
                        "orderable_krw": 9_202_830,
                        "no_receivable_orderable_krw": 9_202_830,
                        "cash_receivable_krw": 0}

        h = fetch_holdings(Client())
        self.assertEqual(h["total_purchase_krw"], 414_000)
        self.assertEqual(h["principal_krw"], 10_000_000)
        self.assertEqual(h["deposit_krw"], 10_000_000)
        self.assertEqual(h["cash_krw"], 9_202_830)


if __name__ == "__main__":
    unittest.main()
