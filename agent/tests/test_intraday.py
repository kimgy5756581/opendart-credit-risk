import json
import os
import sys
import tempfile
import unittest
from datetime import date, timedelta

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from intraday_check import _quote, load_sold_trigger_keys, run_intraday  # noqa: E402

TODAY = date(2026, 12, 30)
RUN_DATE = "2026-12-30"


def score(band, z2=1.0, impairment=0.0):
    return {"band": band, "z2": z2, "impairment_pct": impairment,
            "bsns_year": 2025, "companies": {"corp_name": "삼성전자"}}


def disclosure(warning=0, events=None):
    return {"warning": warning, "reason": "테스트", "events": events or []}


def sev3_event(days_ago=0, rcept_no="20261230000001"):
    dt = (TODAY - timedelta(days=days_ago)).isoformat()
    return {"event_type": "rehab", "severity": 3, "event_dt": dt,
            "rcept_no": rcept_no}


class FakeClient:
    mock = True

    def __init__(self, price=100_000):
        self.price = price
        self.orders = []  # (code, qty, side)

    def stock_info(self, code):
        return {"cur_prc": str(-self.price)}

    def order(self, code, qty, price=0, side="buy", dry_run=True):
        self.orders.append((code, qty, side))
        return {"return_code": 0, "return_msg": "모의투자 매도주문완료",
                "ord_no": "0000003"}


HOLDING = {"stock_code": "005930", "corp_name": "삼성전자", "qty": 10,
           "tradeable_qty": 10, "purchase_date": "2026-12-01"}


class QuoteFieldTest(unittest.TestCase):
    def test_quote_uses_flu_rt_only(self):
        # ka10001 실응답 확인 필드: cur_prc(부호=방향), flu_rt(등락률%).
        class C:
            def stock_info(self, code):
                return {"cur_prc": "-175700", "flu_rt": "-2.98",
                        "prdy_ctrt": "9.99"}
        self.assertEqual(_quote(C(), "005930"),
                         {"price": 175700, "change_pct": -2.98})

    def test_quote_missing_flu_rt_is_none(self):
        class C:
            def stock_info(self, code):
                return {"cur_prc": "+100000"}
        self.assertEqual(_quote(C(), "005930"),
                         {"price": 100000, "change_pct": None})


class IntradayTriggerTest(unittest.TestCase):
    def test_severity3_new_event_sells_all_on_execute(self):
        client = FakeClient()
        records = run_intraday(
            holdings=[dict(HOLDING)], execute=True, client=client,
            scores={"005930": score("safe", 5)},
            disclosures={"005930": disclosure(2, [sev3_event(0)])},
            log_dir=None, run_date=RUN_DATE)
        r = records[0]
        self.assertEqual(r["trigger"], "sell_severity3")
        self.assertEqual(r["decision"], "SELL_ALL")
        self.assertEqual(r["sell_qty"], 10)
        self.assertTrue(r["sold"])
        self.assertEqual(r["current_price"], 100_000)
        self.assertEqual(client.orders, [("005930", 10, "sell")])

    def test_critical_transition_sells_all_on_execute(self):
        client = FakeClient()
        records = run_intraday(
            holdings=[dict(HOLDING)], execute=True, client=client,
            scores={"005930": score("critical", -10, 150)},
            disclosures={"005930": disclosure()},
            log_dir=None, run_date=RUN_DATE)
        r = records[0]
        self.assertEqual(r["trigger"], "sell_critical")
        self.assertTrue(r["sold"])
        self.assertEqual(client.orders, [("005930", 10, "sell")])

    def test_stale_score_severity3_still_sells_intraday(self):
        client = FakeClient()
        records = run_intraday(
            holdings=[dict(HOLDING)], execute=True, client=client,
            scores={"005930": score("stale")},
            disclosures={"005930": disclosure(2, [sev3_event(0)])},
            log_dir=None, run_date=RUN_DATE)
        self.assertEqual(records[0]["trigger"], "sell_severity3")
        self.assertTrue(records[0]["sold"])
        self.assertEqual(client.orders, [("005930", 10, "sell")])

    def test_dry_run_records_plan_without_order(self):
        client = FakeClient()
        records = run_intraday(
            holdings=[dict(HOLDING)], execute=False, client=client,
            scores={"005930": score("critical", -10, 150)},
            disclosures={"005930": disclosure()},
            log_dir=None, run_date=RUN_DATE)
        r = records[0]
        self.assertEqual(r["trigger"], "sell_critical")
        self.assertEqual(r["sell_qty"], 10)
        self.assertEqual(r["sell_status"], "dry_run")
        self.assertFalse(r["sold"])
        self.assertEqual(client.orders, [])

    def test_distress_and_warning2_record_only_intraday(self):
        # distress 전환/경고 2단계는 장중 트리거가 아니다.
        # 기록만 남기고 매일 아침 daily_run 판단으로 넘긴다.
        client = FakeClient()
        holdings = [dict(HOLDING),
                    {"stock_code": "000660", "corp_name": "SK하이닉스",
                     "qty": 5, "tradeable_qty": 5}]
        records = run_intraday(
            holdings=holdings, execute=True, client=client,
            scores={"005930": score("distress", -1),
                    "000660": score("safe", 5)},
            disclosures={"005930": disclosure(),
                         "000660": disclosure(2)},
            log_dir=None, run_date=RUN_DATE)
        self.assertEqual(client.orders, [])
        for r in records:
            self.assertIsNone(r["trigger"])
            self.assertEqual(r["decision"], "HOLD")
            self.assertEqual(r["sell_qty"], 0)
        # distress는 아침 판단으로 연기, 경고 2단계는 장중에 정상
        # 목표 비중을 모르므로 축소 없이 HOLD+경보로 남긴다
        self.assertEqual(records[0]["sell_status"], "deferred_to_daily")
        self.assertEqual(records[0]["daily_decision"], "SELL_ALL")
        self.assertEqual(records[1]["daily_decision"], "HOLD")
        self.assertTrue(records[1]["alert"])
        self.assertEqual(records[1]["reason_code"],
                         "hold_no_normal_target_alert")

    def test_healthy_holding_holds_with_price_recorded(self):
        records = run_intraday(
            holdings=[dict(HOLDING)], execute=True, client=FakeClient(),
            scores={"005930": score("safe", 5)},
            disclosures={"005930": disclosure()},
            log_dir=None, run_date=RUN_DATE)
        r = records[0]
        self.assertEqual(r["decision"], "HOLD")
        self.assertEqual(r["sell_status"], "hold")
        self.assertEqual(r["current_price"], 100_000)
        self.assertEqual(r["band"], "safe")


class IntradayFailSafeTest(unittest.TestCase):
    def test_price_failure_does_not_block_mandatory_sell(self):
        class BrokenPrice(FakeClient):
            def stock_info(self, code):
                raise RuntimeError("HTTP 429 재시도 소진")
        client = BrokenPrice()
        records = run_intraday(
            holdings=[dict(HOLDING)], execute=True, client=client,
            scores={"005930": score("critical", -10, 150)},
            disclosures={"005930": disclosure()},
            log_dir=None, run_date=RUN_DATE)
        r = records[0]
        # 현재가를 못 봐도 critical 의무 매도는 시장가로 나간다
        self.assertEqual(client.orders, [("005930", 10, "sell")])
        self.assertEqual(r["decision"], "SELL_ALL")
        self.assertEqual(r["trigger"], "sell_critical")
        self.assertTrue(r["sold"])
        self.assertIn("429", r["price_error"])

    def test_no_score_severity3_still_sells(self):
        client = FakeClient()
        records = run_intraday(
            holdings=[dict(HOLDING)], execute=True, client=client,
            scores={},
            disclosures={"005930": disclosure(2, [sev3_event(0)])},
            prices={"005930": 100_000},
            log_dir=None, run_date=RUN_DATE)
        # 점수가 없어도 severity 3 공시는 의무 매도
        self.assertEqual(client.orders, [("005930", 10, "sell")])
        self.assertEqual(records[0]["decision"], "SELL_ALL")
        self.assertEqual(records[0]["trigger"], "sell_severity3")
        self.assertTrue(records[0]["sold"])

    def test_holdings_failure_records_error_without_sell(self):
        class BrokenHoldings(FakeClient):
            def holdings_detail(self):
                raise RuntimeError("잔고 조회 실패")
        with tempfile.TemporaryDirectory() as d:
            records = run_intraday(execute=True, client=BrokenHoldings(),
                                   log_dir=d, run_date=RUN_DATE)
            self.assertEqual(records[0]["record_type"], "intraday_error")
            self.assertEqual(records[0]["decision"], "HOLD")
            self.assertFalse(records[0]["sold"])
            with open(os.path.join(d, "intraday-20261230.jsonl"),
                      encoding="utf-8") as fh:
                logged = [json.loads(line) for line in fh]
            self.assertEqual(logged[0]["record_type"], "intraday_error")

    def test_execute_real_account_blocked(self):
        client = FakeClient()
        client.mock = False
        with self.assertRaises(RuntimeError):
            run_intraday(holdings=[dict(HOLDING)], execute=True,
                         client=client, scores={}, disclosures={},
                         prices={}, log_dir=None, run_date=RUN_DATE)

    def test_sell_failure_recorded_not_fatal(self):
        class BrokenSell(FakeClient):
            def order(self, code, qty, price=0, side="buy", dry_run=True):
                raise RuntimeError("매도 거부")
        records = run_intraday(
            holdings=[dict(HOLDING)], execute=True, client=BrokenSell(),
            scores={"005930": score("critical", -10, 150)},
            disclosures={"005930": disclosure()},
            log_dir=None, run_date=RUN_DATE)
        r = records[0]
        self.assertEqual(r["sell_status"], "sell_error")
        self.assertIn("매도 거부", r["sell_error"])
        self.assertFalse(r["sold"])


class IntradayDedupLogTest(unittest.TestCase):
    def test_same_severity3_not_sold_twice(self):
        client = FakeClient()
        with tempfile.TemporaryDirectory() as d:
            kwargs = dict(
                holdings=[dict(HOLDING)], execute=True, client=client,
                scores={"005930": score("safe", 5)},
                disclosures={"005930": disclosure(2, [sev3_event(0)])},
                log_dir=d, run_date=RUN_DATE)
            first = run_intraday(**kwargs)
            self.assertTrue(first[0]["sold"])
            second = run_intraday(**kwargs)
            self.assertFalse(second[0]["sold"])
            self.assertEqual(second[0]["sell_status"],
                             "already_sold_trigger")
            self.assertEqual(len(client.orders), 1)
            # 로그 파일에 두 번의 감시 기록이 쌓인다
            with open(os.path.join(d, "intraday-20261230.jsonl"),
                      encoding="utf-8") as fh:
                lines = [json.loads(line) for line in fh]
            # 의도 기록 1줄 + 감시 기록 2줄. 의도는 결과와 짝지어진다.
            self.assertEqual(len(lines), 3)
            self.assertEqual(lines[0]["record_type"], "order_intent")
            self.assertEqual(lines[1]["record_type"], "intraday")
            self.assertEqual(lines[0]["intent_id"],
                             lines[1]["intent_id"])
            keys = load_sold_trigger_keys(d)
            self.assertIn("sev3:005930:20261230000001", keys)

    def test_stale_trigger_keys_still_blocked_in_lock(self):
        # 실행 초기에 읽은 완료 트리거가 낡아 있어도(동시 실행이
        # 그 사이 접수 완료) 잠금 재확인이 중복 매도를 막는다.
        client = FakeClient()
        with tempfile.TemporaryDirectory() as d:
            kwargs = dict(
                holdings=[dict(HOLDING)], execute=True, client=client,
                scores={"005930": score("safe", 5)},
                disclosures={"005930": disclosure(2, [sev3_event(0)])},
                log_dir=d, run_date=RUN_DATE)
            first = run_intraday(**kwargs)
            self.assertTrue(first[0]["sold"])
            second = run_intraday(sold_trigger_keys=set(), **kwargs)
            self.assertFalse(second[0]["sold"])
            self.assertEqual(len(client.orders), 1)

    def test_tradeable_qty_caps_sell(self):
        client = FakeClient()
        holding = dict(HOLDING, tradeable_qty=4)
        records = run_intraday(
            holdings=[holding], execute=True, client=client,
            scores={"005930": score("critical", -10, 150)},
            disclosures={"005930": disclosure()},
            log_dir=None, run_date=RUN_DATE)
        self.assertEqual(records[0]["sell_qty"], 4)
        self.assertEqual(client.orders, [("005930", 4, "sell")])


if __name__ == "__main__":
    unittest.main()
