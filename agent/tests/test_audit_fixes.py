"""2026-12-30 전체 점검 Critical/High 수정 회귀 테스트.

실주문 없음. 전부 가짜 클라이언트/주입 데이터로만 검증한다.
"""
import importlib.util
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from daily_run import run_daily  # noqa: E402
from execution_window import build_plan, execute_plan, load_plan, save_plan  # noqa: E402
from intraday_check import run_intraday  # noqa: E402
from kiwoom_client import KiwoomClient, allocatable_cash_from_detail  # noqa: E402

DATE = "2026-12-30"
SCORES = {
    "005930": {"band": "safe", "z2": 7.97, "impairment_pct": -10.0,
               "bsns_year": 2025, "companies": {"corp_name": "삼성전자"}},
    "000660": {"band": "grey", "z2": 0.5, "impairment_pct": 0.0,
               "bsns_year": 2025, "companies": {"corp_name": "SK하이닉스"}},
}


def decision(code="005930", amount=500_000):
    return {"record_type": "decision", "stock_code": code,
            "corp_name": "삼성전자", "band": "safe", "weight_pct": 5.0,
            "blocked": False, "decision": "PASS",
            "order_status": "dry_run", "order_amount_krw": amount,
            "held": False, "short_term": {"decision": "PASS"},
            "disclosure_events": []}


class FakeClient:
    mock = True

    def __init__(self, price=10_000):
        self.price = price
        self.orders = []

    def stock_info(self, code):
        return {"cur_prc": str(-self.price), "flu_rt": "-1.00"}

    def order(self, code, qty, price=0, side="buy", dry_run=True):
        self.orders.append((code, qty, side))
        return {"return_code": 0, "return_msg": "모의주문완료",
                "ord_no": "0000001"}


class VariableOverwriteTest(unittest.TestCase):
    def test_execution_plan_survives_holdings_loop(self):
        # 보유 종목 매도 계획 변수가 실행 계획을 덮으면 장중 매수
        # 판정이 사라진다. 보유 1종목 + 계획 1건이 같이 있어야 한다.
        plan = build_plan([decision("000660")], DATE)
        records = run_intraday(
            holdings=[{"stock_code": "005930", "corp_name": "삼성전자",
                       "qty": 10, "tradeable_qty": 10,
                       "purchase_date": "2026-12-01"}],
            scores={"005930": SCORES["005930"],
                    "000660": SCORES["000660"]},
            disclosures={"005930": {"warning": 0, "events": []},
                         "000660": {"warning": 0, "events": []}},
            prices={"005930": 100_000},
            plan=plan,
            plan_quotes={"000660": {"price": 10_000, "change_pct": -1.0}},
            # 당일 공시 직접 조회 완료(새 공시 없음) 주입. 없으면
            # N1 fail-closed로 계획 매수가 막히는 것이 정상이다.
            intraday_disclosures={
                code: {"status": "checked", "checked": True,
                       "corp_code": "00000000", "raw_count": 0,
                       "events": [], "error": None, "date": DATE}
                for code in ("005930", "000660")},
            now_time="10:30", log_dir=None, run_date=DATE)
        executions = [r for r in records
                      if r.get("record_type") == "execution"]
        self.assertEqual(len(executions), 1)
        self.assertEqual(executions[0]["stock_code"], "000660")
        self.assertEqual(executions[0]["action"], "EXECUTE")


class CreditEventsRefreshTest(unittest.TestCase):
    def test_refresh_calls_rebuild(self):
        path = os.path.join(os.path.dirname(__file__), "..", "..",
                            "scripts", "daily_ingest.py")
        spec = importlib.util.spec_from_file_location("daily_ingest", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        calls = []

        class Cursor:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql):
                calls.append(sql)

        class Conn:
            def cursor(self):
                return Cursor()

        mod.refresh_credit_events(Conn())
        self.assertEqual(calls, ["CALL rebuild_credit_events()"])


class RerunDuplicateTest(unittest.TestCase):
    def test_second_run_same_day_no_duplicate_buy(self):
        # 직접 매수는 금지라 같은 날 재실행해도 주문이 생기지 않고
        # 계획만 다시 만들어진다.
        with tempfile.TemporaryDirectory() as d:
            client = FakeClient()
            with self.assertRaises(RuntimeError):
                run_daily(["005930", "000660"], scores=SCORES,
                          execute=True, client=client, log_dir=d,
                          run_date=DATE, shadow=False)
            first = run_daily(["005930", "000660"], scores=SCORES,
                              execute=True, plan_only=True,
                              client=client, log_dir=d, run_date=DATE,
                              shadow=False)
            second = run_daily(["005930", "000660"], scores=SCORES,
                               execute=True, plan_only=True,
                               client=client, log_dir=d,
                               run_date=DATE, shadow=False)
            self.assertEqual(client.orders, [])
            for records in (first, second):
                statuses = {r["stock_code"]: r["order_status"]
                            for r in records
                            if r.get("record_type") == "decision"}
                self.assertEqual(set(statuses.values()), {"planned"})

    def test_plan_rerun_preserves_executed_item(self):
        with tempfile.TemporaryDirectory() as d:
            run_daily(["005930"], scores=SCORES, log_dir=d, run_date=DATE,
                      plan_only=True, shadow=False)
            plan = load_plan(d, DATE)
            self.assertEqual(len(plan["items"]), 1)
            plan["items"][0]["status"] = "executed"
            save_plan(d, plan)
            run_daily(["005930"], scores=SCORES, log_dir=d, run_date=DATE,
                      plan_only=True, shadow=False)
            plan2 = load_plan(d, DATE)
            self.assertEqual(len(plan2["items"]), 1)
            self.assertEqual(plan2["items"][0]["status"], "executed")


class BalanceFailureTest(unittest.TestCase):
    def test_balance_failure_aborts_daily(self):
        class Broken(FakeClient):
            def holdings_detail(self):
                raise RuntimeError("잔고 조회 실패")

        with self.assertRaises(RuntimeError):
            run_daily(execute=True, plan_only=True, client=Broken(),
                      log_dir=None,
                      run_date=DATE, shadow=False)


class EpochPlanTest(unittest.TestCase):
    def test_pre_epoch_plan_blocked(self):
        plan = build_plan([decision()], DATE,
                          created_at="2026-12-30T09:30:00+09:00")
        client = FakeClient()
        records = execute_plan(
            plan, "10:30",
            quotes={"005930": {"price": 10_000, "change_pct": -1.0}},
            execute=True, client=client, run_date=DATE)
        self.assertEqual(records[0]["action"], "SKIP")
        self.assertEqual(records[0]["reason_code"], "plan_before_epoch")
        self.assertEqual(client.orders, [])

    def test_missing_created_at_blocked(self):
        plan = build_plan([decision()], DATE)
        plan["created_at"] = None
        records = execute_plan(
            plan, "10:30",
            quotes={"005930": {"price": 10_000, "change_pct": -1.0}},
            run_date=DATE)
        # created_at이 체크섬(v2)에 포함돼, 지우면 무결성 검사에서
        # 먼저 걸린다. 어느 쪽이든 실행은 거부된다.
        self.assertEqual(records[0]["reason_code"], "plan_tampered")


class CashFieldTest(unittest.TestCase):
    def test_each_required_field_missing_is_zero(self):
        base = {"d2_deposit_krw": 9_000_000,
                "no_receivable_orderable_krw": 9_000_000,
                "cash_receivable_krw": 0}
        self.assertEqual(allocatable_cash_from_detail(base), 9_000_000)
        for key in base:
            broken = dict(base)
            broken[key] = None
            self.assertEqual(allocatable_cash_from_detail(broken), 0, key)
            del broken[key]
            self.assertEqual(allocatable_cash_from_detail(broken), 0, key)


class OrderBoundaryTest(unittest.TestCase):
    def test_client_order_rejects_out_of_boundary(self):
        os.environ["KIWOOM_APP_KEY"] = "test"
        os.environ["KIWOOM_SECRET_KEY"] = "test"
        os.environ["KIWOOM_MOCK"] = "1"
        client = KiwoomClient()
        for args in [("00593", 1), ("005930", 0), ("005930", -1),
                     ("005930", 1.5), ("005930", True)]:
            with self.assertRaises(ValueError):
                client.order(*args, dry_run=True)
        with self.assertRaises(ValueError):
            client.order("005930", 1, price=-1, dry_run=True)
        with self.assertRaises(ValueError):
            client.order("005930", 1, side="hold", dry_run=True)
        self.assertEqual(
            client.order("005930", 1, dry_run=True)["status"], "dry_run")

    def test_plan_amount_over_capital_blocked(self):
        plan = build_plan([decision(amount=30_000_000)], DATE)
        # 계획 금액은 목표 절반 15,000,000원으로 원금을 넘는다.
        client = FakeClient()
        records = execute_plan(
            plan, "10:30",
            quotes={"005930": {"price": 10_000, "change_pct": -1.0}},
            execute=True, client=client, run_date=DATE)
        self.assertEqual(records[0]["reason_code"], "order_boundary")
        self.assertEqual(client.orders, [])


if __name__ == "__main__":
    unittest.main()
