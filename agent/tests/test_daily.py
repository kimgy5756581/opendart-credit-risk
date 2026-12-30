import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from daily_run import UNIVERSE, fetch_held_codes, run_daily  # noqa: E402
from kiwoom_client import KiwoomClient  # noqa: E402
from summary import load_logs, summarize  # noqa: E402

SCORES = {
    "005930": {"band": "safe", "z2": 7.97, "impairment_pct": -10.0,
               "bsns_year": 2025, "companies": {"corp_name": "삼성전자"}},
    "000660": {"band": "grey", "z2": 0.5, "impairment_pct": 0.0,
               "bsns_year": 2025, "companies": {"corp_name": "SK하이닉스"}},
    "341170": {"band": "critical", "z2": -17.42, "impairment_pct": 167.2,
               "bsns_year": 2025, "companies": {"corp_name": "퓨쳐메디신"}},
}
CODES = ["005930", "000660", "341170", "999999"]


class FakeClient:
    mock = True

    def __init__(self, price=100_000):
        self.price = price
        self.orders = []

    def stock_info(self, code):
        return {"cur_prc": str(-self.price)}  # 키움은 하락 시 음수 표기

    def order(self, code, qty, price=0, side="buy", dry_run=True):
        self.orders.append((code, qty))
        return {"return_code": 0, "return_msg": "모의투자 매수주문완료",
                "ord_no": "0000001"}

    def holdings(self):
        return {"005930"}


class DailyRunTest(unittest.TestCase):
    def test_universe_has_50_mixed_bands(self):
        self.assertEqual(len(UNIVERSE), 50)
        self.assertIn(("005930", "삼성전자", "safe"), UNIVERSE)
        from collections import Counter
        bands = Counter(band for _c, _n, band in UNIVERSE)
        self.assertEqual(bands, {"safe": 25, "grey": 10,
                                 "distress": 10, "critical": 5})
        codes = [c for c, _n, _b in UNIVERSE]
        self.assertEqual(len(set(codes)), 50)

    def test_dry_run_records_and_log(self):
        with tempfile.TemporaryDirectory() as d:
            records = run_daily(CODES, scores=SCORES, log_dir=d,
                                run_date="2026-12-30")
            by_code = {r["stock_code"]: r for r in records}
            self.assertTrue(by_code["341170"]["blocked"])
            self.assertIn("critical", by_code["341170"]["reason"])
            self.assertEqual(by_code["341170"]["z2"], -17.42)
            self.assertTrue(by_code["999999"]["blocked"])  # 점수 없음 차단
            self.assertFalse(by_code["005930"]["blocked"])
            self.assertGreater(by_code["005930"]["weight_pct"], 0)
            self.assertFalse(any(r["ordered"] for r in records))
            self.assertEqual(by_code["005930"]["order_status"], "dry_run")
            path = os.path.join(d, "decisions-20261230.jsonl")
            with open(path, encoding="utf-8") as fh:
                lines = fh.read().strip().splitlines()
            # 판단 4건 + 그림자 포트폴리오 2건
            self.assertEqual(len(lines), 8)  # 판단 3 + 그림자 4 + 매도 1
            first = json.loads(lines[0])
            for field in ("date", "stock_code", "band", "z2",
                          "impairment_pct", "blocked", "reason",
                          "weight_pct", "ordered"):
                self.assertIn(field, first)

    def test_execute_caps_amount_and_orders(self):
        client = FakeClient(price=100_000)
        records = run_daily(CODES, scores=SCORES, execute=True, client=client,
                            capital=10_000_000, max_per_stock=500_000,
                            log_dir=None, run_date="2026-12-30")
        by_code = {r["stock_code"]: r for r in records}
        # 비중 금액이 상한 50만원을 넘지 않고 수량은 금액/현재가
        self.assertLessEqual(by_code["005930"]["order_amount_krw"], 500_000)
        # 비중 상한 5%라 목표 50만원, 10만원 주식 5주
        self.assertEqual(by_code["005930"]["order_qty"], 5)
        self.assertTrue(by_code["005930"]["ordered"])
        self.assertEqual(by_code["005930"]["ord_no"], "0000001")
        self.assertFalse(by_code["341170"]["ordered"])
        self.assertEqual({c for c, _ in client.orders}, {"005930", "000660"})

    def test_execute_real_account_blocked(self):
        client = FakeClient()
        client.mock = False
        with self.assertRaises(RuntimeError):
            run_daily(CODES, scores=SCORES, execute=True, client=client,
                      log_dir=None)

    def test_skip_held(self):
        client = FakeClient()
        held = fetch_held_codes(client)
        self.assertEqual(held, {"005930"})
        records = run_daily(CODES, scores=SCORES, held_codes=held,
                            execute=True, client=client, log_dir=None,
                            run_date="2026-12-30")
        by_code = {r["stock_code"]: r for r in records}
        self.assertEqual(by_code["005930"]["order_status"], "skip_held")
        self.assertFalse(by_code["005930"]["ordered"])
        self.assertEqual(by_code["005930"]["weight_pct"], 0.0)
        self.assertNotIn("005930", {c for c, _ in client.orders})

    def test_price_failure_skips_only_that_stock(self):
        class FlakyPrice(FakeClient):
            def stock_info(self, code):
                if code == "005930":
                    raise RuntimeError("HTTP 429 재시도 소진")
                return super().stock_info(code)
        client = FlakyPrice(price=100_000)
        with tempfile.TemporaryDirectory() as d:
            records = run_daily(CODES, scores=SCORES, execute=True,
                                client=client, log_dir=d,
                                run_date="2026-12-30")
            by_code = {r["stock_code"]: r for r in records}
            # 판단 4건 + 그림자 2건, 전체 중단 없음
            self.assertEqual(len(records), 8)  # 판단 3 + 그림자 4 + 매도 1
            self.assertEqual(by_code["005930"]["order_status"], "price_error")
            self.assertIn("429", by_code["005930"]["price_error"])
            self.assertFalse(by_code["005930"]["ordered"])
            self.assertIsNone(by_code["000660"]["price_error"])
            self.assertTrue(by_code["000660"]["ordered"])  # 다른 종목 정상 주문
            self.assertEqual({c for c, _ in client.orders}, {"000660"})
            path = os.path.join(d, "decisions-20261230.jsonl")
            with open(path, encoding="utf-8") as fh:
                logged = {json.loads(line)["stock_code"]: json.loads(line)
                          for line in fh}
            self.assertIn("429", logged["005930"]["price_error"])

    def test_held_fetch_failure_aborts(self):
        class Broken:
            def holdings(self):
                raise RuntimeError("조회 실패")
        with self.assertRaises(RuntimeError):
            fetch_held_codes(Broken())


class HoldingsParseTest(unittest.TestCase):
    def test_holdings_parses_kt00018(self):
        os.environ["KIWOOM_APP_KEY"] = "test"
        os.environ["KIWOOM_SECRET_KEY"] = "test"
        os.environ["KIWOOM_MOCK"] = "1"
        c = KiwoomClient()
        c.token = "t"
        c._post = lambda path, body, api_id: {
            "return_code": 0,
            "acnt_evlt_remn_indv_tot": [
                {"stk_cd": "A005930", "rmnd_qty": "000000000000001"},
                {"stk_cd": "A000660", "rmnd_qty": "0"},
            ],
        }
        self.assertEqual(c.holdings(), {"005930"})


class SummaryTest(unittest.TestCase):
    def test_summarize(self):
        with tempfile.TemporaryDirectory() as d:
            run_daily(CODES, scores=SCORES, log_dir=d, run_date="2026-12-30")
            run_daily(CODES, scores=SCORES, log_dir=d, run_date="2026-12-31")
            s = summarize(load_logs(d))
            self.assertEqual(s["operating_days"], 2)
            self.assertEqual(s["first_date"], "2026-12-30")
            self.assertEqual(s["last_date"], "2026-12-31")
            self.assertEqual(s["total_decisions"], 8)
            self.assertEqual(s["blocked_count"], 4)
            self.assertEqual(s["blocked_ratio_pct"], 50.0)
            self.assertEqual(s["order_count"], 0)
            blocked_codes = {b["stock_code"] for b in s["blocked_stocks"]}
            self.assertEqual(blocked_codes, {"341170", "999999"})

    def test_summarize_dedupes_rerun_records(self):
        # 같은 실행이 통째로 반복 append돼도 공개 숫자가 부풀지 않고,
        # 다른 실행의 같은 기록은 각각 센다.
        def rec(run_at, code="005930", ord_no="1"):
            return {"date": "2026-12-30", "record_type": "decision",
                    "stock_code": code, "corp_name": "삼성전자",
                    "blocked": False, "ordered": True, "ord_no": ord_no,
                    "run_at": run_at}
        run1 = [rec("2026-12-30T10:44:00+09:00"),
                rec("2026-12-30T10:44:00+09:00", "000660", "2")]
        rerun = [dict(r, run_at="2026-12-30T10:45:00+09:00")
                 for r in run1]
        other = [rec("2026-12-30T10:46:00+09:00")]  # 다른 실행, 같은 기록
        s = summarize(run1 + rerun + other)
        self.assertEqual(s["total_decisions"], 3)
        self.assertEqual(s["order_count"], 3)
        self.assertEqual(s["duplicate_records_removed"], 2)


if __name__ == "__main__":
    unittest.main()


class CashAllocationTest(unittest.TestCase):
    """2026-12-30 이중 배분 사고 재발 방지."""

    def test_total_orders_capped_by_available_cash(self):
        client = FakeClient(price=10_000)
        records = run_daily(CODES, scores=SCORES, execute=True,
                            client=client, capital=10_000_000,
                            available_cash_krw=300_000,
                            log_dir=None, run_date="2026-12-30")
        total = sum(r["order_amount_krw"] for r in records
                    if r.get("record_type") == "decision")
        self.assertLessEqual(total, 300_000)
        spent = sum(qty * 10_000 for _c, qty in client.orders)
        self.assertLessEqual(spent, 300_000)

    def test_today_ordered_deducted(self):
        records = run_daily(CODES, scores=SCORES, capital=10_000_000,
                            today_ordered_krw=9_900_000,
                            log_dir=None, run_date="2026-12-30")
        total = sum(r["order_amount_krw"] for r in records
                    if r.get("record_type") == "decision")
        self.assertLessEqual(total, 100_000)

    def test_second_run_same_day_uses_remaining_cash(self):
        with tempfile.TemporaryDirectory() as d:
            client = FakeClient(price=10_000)
            first = run_daily(CODES, scores=SCORES, execute=True,
                              client=client, capital=1_000_000,
                              log_dir=d, run_date="2026-12-30")
            first_total = sum(r["order_amount_krw"] for r in first
                              if r.get("record_type") == "decision"
                              and r["ordered"])
            second = run_daily(CODES, scores=SCORES, execute=True,
                               client=client, capital=1_000_000,
                               log_dir=d, run_date="2026-12-30")
            second_total = sum(r["order_amount_krw"] for r in second
                               if r.get("record_type") == "decision")
            self.assertLessEqual(first_total + second_total, 1_000_000)
            self.assertGreater(
                [r for r in second
                 if r.get("record_type") == "decision"][0]
                ["today_ordered_krw"], 0)

    def test_no_cash_no_orders(self):
        client = FakeClient(price=10_000)
        records = run_daily(CODES, scores=SCORES, execute=True,
                            client=client, available_cash_krw=0,
                            log_dir=None, run_date="2026-12-30")
        self.assertEqual(client.orders, [])
        self.assertFalse(any(r["ordered"] for r in records))
