import json
import os
import sys
import tempfile
import unittest
from datetime import date, datetime

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from llm_warning_pipeline import collect, synthesize  # noqa: E402
from ops_guard import KST, claim_marker, guard, is_trading_day  # noqa: E402

TODAY = date(2026, 12, 30)  # 수요일, 거래일


def frag(**kw):
    base = {"ts": "2026-12-30T08:50:00+09:00", "stock_code": "005930",
            "action": "raise_warning", "warning_from": 0, "warning_to": 1,
            "cited_rcept_no": "20261230000001",
            "judgment": "대규모 손실 공시로 실질 부실 신호다"}
    base.update(kw)
    return base


class GuardTest(unittest.TestCase):
    def test_weekend_and_holiday_blocked(self):
        self.assertFalse(is_trading_day(date(2026, 1, 3))[0])   # 토요일
        self.assertFalse(is_trading_day(date(2026, 12, 25))[0])  # 성탄절
        self.assertFalse(is_trading_day(date(2026, 12, 31))[0])  # 연말 휴장
        self.assertTrue(is_trading_day(TODAY)[0])

    def test_intraday_window(self):
        night = datetime(2026, 12, 30, 2, 0, tzinfo=KST)
        self.assertFalse(guard("intraday", night)["allowed"])
        morning = datetime(2026, 12, 30, 10, 0, tzinfo=KST)
        self.assertTrue(guard("intraday", morning)["allowed"])
        self.assertFalse(guard("close", morning)["allowed"])
        close = datetime(2026, 12, 30, 15, 5, tzinfo=KST)
        self.assertTrue(guard("close", close)["allowed"])

    def test_unknown_year_flagged(self):
        trading, missing = is_trading_day(date(2030, 1, 2))  # 수요일
        self.assertTrue(trading)
        self.assertTrue(missing)

    def test_marker_blocks_duplicate_slot(self):
        with tempfile.TemporaryDirectory() as d:
            now = datetime(2026, 12, 30, 10, 0, tzinfo=KST)
            self.assertIsNotNone(claim_marker(d, "intraday", now))
            self.assertIsNone(claim_marker(d, "intraday", now))
            later = datetime(2026, 12, 30, 11, 0, tzinfo=KST)
            self.assertIsNotNone(claim_marker(d, "intraday", later))


class SynthesizeTest(unittest.TestCase):
    def _run(self, fragments):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "fragments.jsonl")
            with open(path, "w", encoding="utf-8") as f:
                for item in fragments:
                    f.write(item if isinstance(item, str)
                            else json.dumps(item, ensure_ascii=False))
                    f.write("\n")
            return synthesize(path, today=TODAY)

    def test_valid_fragment_becomes_warning(self):
        result = self._run([frag()])
        self.assertEqual(result["payload"]["date"], "2026-12-30")
        w = result["payload"]["warnings"]["005930"]
        self.assertEqual(w["warning"], 1)
        self.assertEqual(w["cited_rcept_no"], "20261230000001")

    def test_no_fragments_safe_empty(self):
        result = synthesize("/nonexistent/fragments.jsonl", today=TODAY)
        self.assertEqual(result["payload"],
                         {"date": "2026-12-30", "warnings": {}})

    def test_rejections(self):
        result = self._run([
            frag(cited_rcept_no=""),                       # 인용 없음
            frag(stock_code="000660", warning_to=2),       # +2 상한 초과
            frag(stock_code="035420", judgment=""),        # 판단 없음
            frag(stock_code="051910",
                 ts="2026-12-29T08:50:00+09:00"),         # 오래된 조각
            frag(action="watch"),                          # 상향 아님
            "not json",
        ])
        self.assertEqual(result["payload"]["warnings"], {})
        self.assertEqual(len(result["rejected"]), 5)


class CollectTest(unittest.TestCase):
    def test_collect_failure_safe_empty(self):
        def boom(codes, today=None):
            raise RuntimeError("network down")
        result = collect(today=TODAY, codes={"005930": "holding"},
                         fetch=boom)
        self.assertEqual(result["candidates"], [])
        self.assertIn("network down", result["collect_error"])

    def test_collect_groups_events(self):
        def fake_fetch(codes, today=None):
            return [{"event_type": "admin_issue", "severity": 2,
                     "event_dt": "2026-12-29",
                     "rcept_no": "20261229000001",
                     "companies": {"corp_name": "삼성전자",
                                   "stock_code": "005930"}}]
        result = collect(today=TODAY, codes={"005930": "holding"},
                         fetch=fake_fetch)
        cand = result["candidates"][0]
        self.assertEqual(cand["scope"], "holding")
        self.assertEqual(cand["rule_warning"], 1)
        self.assertEqual(cand["events"][0]["rcept_no"], "20261229000001")


if __name__ == "__main__":
    unittest.main()
