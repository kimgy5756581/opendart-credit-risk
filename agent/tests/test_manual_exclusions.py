"""수동 제외 입력(manual_exclusions.txt) 회귀 테스트. 실제 주문 없음.

개장일 아침 정합성 검사에서 차단 우회 종목이 새로 나와도 코드
패치 없이 종목코드만 추가해 신규 매수에서 빼기 위한 장치다.
보유 종목을 넣어도 의무 매도는 막히지 않아야 한다.
"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import daily_run as dr  # noqa: E402
from daily_run import run_daily  # noqa: E402

SCORES = {
    "005930": {"band": "safe", "z2": 7.97, "impairment_pct": -10.0,
               "bsns_year": 2025, "companies": {"corp_name": "삼성전자"}},
    "341170": {"band": "critical", "z2": -17.42, "impairment_pct": 167.2,
               "bsns_year": 2025, "companies": {"corp_name": "퓨쳐메디신"}},
}
DATE = "2027-01-04"
CASH = {"d2_deposit_krw": 10_000_000,
        "no_receivable_orderable_krw": 10_000_000,
        "cash_receivable_krw": 0}


class Fake:
    mock = True

    def __init__(self, holdings_detail=None):
        self.orders = []
        self._hd = [] if holdings_detail is None else holdings_detail

    def holdings_detail(self):
        return self._hd

    def cash_detail(self):
        return CASH

    def stock_info(self, code):
        return {"cur_prc": "-100000"}

    def order(self, code, qty, price=0, side="buy", dry_run=True):
        self.orders.append((code, qty, side))
        return {"return_code": 0, "return_msg": "ok", "ord_no": "1"}


def _write(log_dir, text):
    with open(os.path.join(log_dir, "manual_exclusions.txt"), "w",
              encoding="utf-8") as f:
        f.write(text)


class LoaderTest(unittest.TestCase):
    def test_missing_file_is_empty_default(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(dr.load_manual_exclusions(d), set())
        self.assertEqual(dr.load_manual_exclusions(None), set())

    def test_parse_comments_and_a_prefix(self):
        with tempfile.TemporaryDirectory() as d:
            _write(d, "# 정합성 검사 제외\n005930  # 차단 우회\n\nA341170\n")
            self.assertEqual(dr.load_manual_exclusions(d),
                             {"005930", "341170"})

    def test_invalid_line_raises_not_silent(self):
        with tempfile.TemporaryDirectory() as d:
            _write(d, "0059300\n")
            with self.assertRaises(ValueError):
                dr.load_manual_exclusions(d)


class IntegrationTest(unittest.TestCase):
    def test_excluded_candidate_not_bought(self):
        with tempfile.TemporaryDirectory() as d:
            _write(d, "005930\n")
            client = Fake()
            records = run_daily(["005930"], scores=SCORES, execute=True,
                                plan_only=True, client=client, log_dir=d,
                                run_date=DATE, shadow=False,
                                disclosure_warnings={},
                                short_term_results={})
            self.assertEqual(
                [o for o in client.orders if o[2] == "buy"], [])
            planned = [r for r in records
                       if r.get("record_type") == "decision"
                       and r.get("order_status") == "planned"]
            self.assertEqual(planned, [])

    def test_excluded_holding_still_mandatory_sell(self):
        with tempfile.TemporaryDirectory() as d:
            _write(d, "341170\n")
            client = Fake(holdings_detail=[
                {"stock_code": "341170", "qty": 2}])
            run_daily(["005930", "341170"], scores=SCORES, execute=True,
                      plan_only=True, client=client, log_dir=d,
                      run_date=DATE, shadow=False,
                      disclosure_warnings={}, short_term_results={})
            self.assertIn(("341170", 2, "sell"), client.orders)

    def test_control_without_file_candidate_is_planned(self):
        # 대조군: 파일이 없으면 같은 설정에서 planned가 나와야
        # 제외 테스트가 제외 장치의 효과임을 증명한다.
        with tempfile.TemporaryDirectory() as d:
            client = Fake()
            records = run_daily(["005930"], scores=SCORES, execute=True,
                                plan_only=True, client=client, log_dir=d,
                                run_date=DATE, shadow=False,
                                disclosure_warnings={},
                                short_term_results={})
            planned = [r for r in records
                       if r.get("record_type") == "decision"
                       and r.get("order_status") == "planned"]
            self.assertEqual(len(planned), 1)

    def test_log_loaders_ignore_exclusions_file(self):
        # logs/의 .txt가 JSONL 로더에 걸려 파싱 중단되지 않아야 한다.
        with tempfile.TemporaryDirectory() as d:
            _write(d, "# 주석\n005930\n")
            self.assertEqual(dr.load_reconciliation_holds(d, DATE),
                             (set(), set()))
            dr.load_position_history(d, DATE)


if __name__ == "__main__":
    unittest.main()
