"""주문 접수/체결 원장 분리와 장중 이력 연결 테스트."""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from daily_run import load_position_history  # noqa: E402
from order_ledger import acceptance_fields, unknown_fields  # noqa: E402


def write_log(d, name, rows):
    with open(os.path.join(d, name), "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")


class TestOrderLedger(unittest.TestCase):
    def test_acceptance_is_not_fill(self):
        f = acceptance_fields({"return_code": "0"}, "buy")
        self.assertTrue(f["order_accepted"])
        self.assertEqual(f["fill_status"], "unconfirmed")
        self.assertIsNone(f["filled_qty"])
        self.assertIsNone(f["fill_price_krw"])

    def test_rejection_and_unknown(self):
        self.assertEqual(
            acceptance_fields({"return_code": "1"}, "sell")["fill_status"],
            "rejected")
        u = unknown_fields("sell")
        self.assertIsNone(u["order_accepted"])
        self.assertEqual(u["fill_status"], "unknown")


class TestIntradayHistory(unittest.TestCase):
    def test_intraday_buy_and_sev3_sell_connect(self):
        with tempfile.TemporaryDirectory() as d:
            write_log(d, "intraday-20261231.jsonl", [
                {"record_type": "execution", "date": "2026-12-31",
                 "run_at": "2026-12-31T10:30:00+09:00",
                 "stock_code": "005930", "ordered": True},
                {"record_type": "intraday", "date": "2026-12-31",
                 "run_at": "2026-12-31T11:00:00+09:00",
                 "stock_code": "000660", "reason_code": "sell_severity3",
                 "sold": True, "sell_qty": 3,
                 "reentry_ban_until": "2027-03-30"},
                # dry-run 계획과 응답 불확실은 금지를 만들지 않는다
                {"record_type": "intraday", "date": "2026-12-31",
                 "run_at": "2026-12-31T11:00:00+09:00",
                 "stock_code": "035420", "reason_code": "sell_severity3",
                 "sold": False, "sell_qty": 3,
                 "reentry_ban_until": "2027-03-30"},
                {"record_type": "sell", "date": "2026-12-31",
                 "run_at": "2026-12-31T09:30:00+09:00",
                 "stock_code": "068270", "reason_code": "sell_severity3",
                 "sold": False, "sell_qty": 1,
                 "sell_status": "sell_error",
                 "reentry_ban_until": "2027-03-30"},
            ])
            purchase, bans = load_position_history(d, "2027-01-01")
            self.assertEqual(purchase["005930"], "2026-12-31")
            self.assertEqual(bans, {"000660": "2027-03-30"})


if __name__ == "__main__":
    unittest.main()
