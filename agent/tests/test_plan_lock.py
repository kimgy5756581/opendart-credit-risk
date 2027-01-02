"""계획 파일 잠금(N2): 장중·마감 작업 겹침 시 중복 주문 방지.

ordering 선저장은 순차 실행에서만 유효하므로 execute_plan 실행
구간 전체가 계획 파일 단위 프로세스 간 잠금으로 감싸져야 한다.
실제 자식 프로세스가 주문 중 잠금을 쥔 상태에서 같은 계획을
실행해도 주문이 한 번만 나가는지 검증한다.
"""
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from daily_run import run_daily  # noqa: E402
from execution_window import (  # noqa: E402
    PlanLockUnavailable, build_plan, execute_plan, load_plan,
    plan_file_lock, plan_lock_path, save_plan)

DATE = "2026-12-30"
AGENT_DIR = os.path.join(os.path.dirname(__file__), "..")
QUOTES = {"005930": {"price": 10_000, "change_pct": -1.0}}


def decision(code="005930", amount=20_000):
    return {"record_type": "decision", "stock_code": code,
            "corp_name": "삼성전자", "band": "safe", "weight_pct": 10.0,
            "blocked": False, "decision": "PASS",
            "order_status": "dry_run", "order_amount_krw": amount,
            "held": False, "short_term": {"decision": "PASS"},
            "disclosure_events": []}


class FakeClient:
    mock = True

    def __init__(self):
        self.orders = []

    def cash_detail(self):
        return {"d2_deposit_krw": 10_000_000,
                "no_receivable_orderable_krw": 10_000_000,
                "cash_receivable_krw": 0}

    def order(self, code, qty, price=0, side="buy", dry_run=True):
        self.orders.append((code, qty, side))
        return {"return_code": 0, "return_msg": "모의투자 매수주문완료",
                "ord_no": "0000007"}


def saved_plan(log_dir):
    plan = build_plan([decision()], DATE)
    save_plan(log_dir, plan)
    return plan


class PlanLockPathTest(unittest.TestCase):
    def test_lock_is_per_plan_file(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(
                plan_lock_path(d, DATE),
                os.path.join(d, "plan-20261230.json.lock"))
            # 같은 계획이면 작업 종류와 무관하게 같은 잠금,
            # 날짜나 폴더가 다르면 다른 잠금이다.
            self.assertNotEqual(plan_lock_path(d, DATE),
                                plan_lock_path(d, "2026-12-31"))
            self.assertNotEqual(plan_lock_path(d, DATE),
                                plan_lock_path(d + "-other", DATE))

    def test_lock_reacquirable_after_release_no_stale_file(self):
        with tempfile.TemporaryDirectory() as d:
            with plan_file_lock(d, DATE):
                with self.assertRaises(PlanLockUnavailable):
                    with plan_file_lock(d, DATE):
                        pass
                # 다른 날짜 계획은 막히지 않는다.
                with plan_file_lock(d, "2026-12-31"):
                    pass
            # 잠금 파일이 남아 있어도(OS 잠금이라 stale 아님)
            # 다시 잡을 수 있다.
            self.assertTrue(os.path.exists(plan_lock_path(d, DATE)))
            with plan_file_lock(d, DATE):
                pass


class ExecutePlanLockTest(unittest.TestCase):
    def test_lock_held_blocks_order_and_keeps_pending(self):
        client = FakeClient()
        with tempfile.TemporaryDirectory() as d:
            plan = saved_plan(d)
            with plan_file_lock(d, DATE):
                records = execute_plan(
                    plan, "10:30", quotes=QUOTES, execute=True,
                    client=client, run_date=DATE, log_dir=d)
            self.assertEqual(client.orders, [])
            self.assertEqual(records[0]["action"], "SKIP")
            self.assertEqual(records[0]["reason_code"],
                             "plan_lock_unavailable")
            self.assertEqual(records[0]["order_status"],
                             "plan_lock_unavailable")
            self.assertFalse(records[0]["ordered"])
            self.assertIn("fail-closed", records[0]["reason"])
            # pending으로 남아 다음 작업이 재시도할 수 있다.
            self.assertEqual(load_plan(d, DATE)["items"][0]["status"],
                             "pending")
            records = execute_plan(
                load_plan(d, DATE), "11:00", quotes=QUOTES,
                execute=True, client=client, run_date=DATE, log_dir=d)
            self.assertTrue(records[0]["ordered"])
            self.assertEqual(len(client.orders), 1)

    def test_stale_pending_copy_reloaded_under_lock_no_duplicate(self):
        client = FakeClient()
        with tempfile.TemporaryDirectory() as d:
            saved_plan(d)
            first = load_plan(d, DATE)
            stale = load_plan(d, DATE)  # 둘 다 pending 사본
            records = execute_plan(
                first, "10:30", quotes=QUOTES, execute=True,
                client=client, run_date=DATE, log_dir=d)
            self.assertTrue(records[0]["ordered"])
            # 최종 상태 저장이 잠금 안에서 끝나 호출부 사후 저장
            # 없이도 파일이 accepted다.
            self.assertEqual(load_plan(d, DATE)["items"][0]["status"],
                             "accepted")
            # 낡은 pending 사본으로 다시 실행해도 파일 최신 상태를
            # 잠금 안에서 다시 읽어 중복 주문하지 않는다.
            again = execute_plan(
                stale, "11:00", quotes=QUOTES, execute=True,
                client=client, run_date=DATE, log_dir=d)
            self.assertEqual(again[0]["reason_code"], "already_done")
            self.assertEqual(len(client.orders), 1)
            self.assertEqual(stale["items"][0]["status"], "accepted")

    def test_rewritten_plan_blocked_until_reevaluated(self):
        client = FakeClient()
        with tempfile.TemporaryDirectory() as d:
            saved_plan(d)
            stale = load_plan(d, DATE)
            # 평가 뒤 계획이 다시 쓰이면(체크섬 변경) 그 실행은
            # 막고 다음 작업이 새 계획으로 재평가한다.
            save_plan(d, build_plan([decision(amount=40_000)], DATE))
            records = execute_plan(
                stale, "10:30", quotes=QUOTES, execute=True,
                client=client, run_date=DATE, log_dir=d)
            self.assertEqual(client.orders, [])
            self.assertEqual(records[0]["reason_code"], "plan_changed")
            self.assertEqual(load_plan(d, DATE)["items"][0]["status"],
                             "pending")

    def test_missing_plan_file_fails_closed(self):
        client = FakeClient()
        with tempfile.TemporaryDirectory() as d:
            plan = build_plan([decision()], DATE)  # 파일로 저장 안 함
            records = execute_plan(
                plan, "10:30", quotes=QUOTES, execute=True,
                client=client, run_date=DATE, log_dir=d)
            self.assertEqual(client.orders, [])
            self.assertEqual(records[0]["reason_code"],
                             "plan_file_unavailable")
            self.assertFalse(os.path.exists(
                os.path.join(d, "plan-20261230.json")))


CHILD_SCRIPT = textwrap.dedent("""
    import json
    import os
    import sys
    import time

    sys.path.insert(0, sys.argv[1])
    from execution_window import execute_plan, load_plan

    log_dir, orders_path = sys.argv[2], sys.argv[3]


    class SlowClient:
        mock = True

        def cash_detail(self):
            return {"d2_deposit_krw": 10000000,
                    "no_receivable_orderable_krw": 10000000,
                    "cash_receivable_krw": 0}

        def order(self, code, qty, price=0, side="buy", dry_run=True):
            with open(orders_path, "a", encoding="utf-8") as f:
                f.write(f"{code} {qty} {side}\\n")
                f.flush()
                os.fsync(f.fileno())
            time.sleep(2.0)  # 주문 중 잠금을 쥔 상태를 유지한다
            return {"return_code": 0,
                    "return_msg": "모의투자 매수주문완료",
                    "ord_no": "0000009"}


    plan = load_plan(log_dir, "2026-12-30")
    records = execute_plan(
        plan, "15:05", quotes={"005930": {"price": 10000,
                                          "change_pct": -1.0}},
        execute=True, client=SlowClient(), run_date="2026-12-30",
        log_dir=log_dir)
    print(json.dumps(records, ensure_ascii=False))
""")


class ConcurrentProcessTest(unittest.TestCase):
    def test_overlapping_processes_order_once(self):
        """마감 작업(자식)이 주문 중일 때 장중 작업(부모)이 겹쳐도
        같은 계획 주문은 한 번만 나간다."""
        client = FakeClient()
        with tempfile.TemporaryDirectory() as d:
            saved_plan(d)
            orders_path = os.path.join(d, "orders.txt")
            child = subprocess.Popen(
                [sys.executable, "-c", CHILD_SCRIPT,
                 os.path.abspath(AGENT_DIR), d, orders_path],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True)
            try:
                # 자식이 주문에 들어가 잠금을 쥔 시점까지 기다린다.
                deadline = time.monotonic() + 15
                while not os.path.exists(orders_path):
                    if child.poll() is not None:
                        break
                    if time.monotonic() > deadline:
                        self.fail("자식 프로세스가 주문에 들어가지 못함")
                    time.sleep(0.02)
                # 겹친 실행: 잠금을 못 얻어 주문 없이 사유만 남긴다.
                records = execute_plan(
                    load_plan(d, DATE), "15:05", quotes=QUOTES,
                    execute=True, client=client, run_date=DATE,
                    log_dir=d)
                self.assertEqual(client.orders, [])
                self.assertEqual(records[0]["reason_code"],
                                 "plan_lock_unavailable")
                self.assertFalse(records[0]["ordered"])
                stdout, stderr = child.communicate(timeout=30)
            finally:
                if child.poll() is None:
                    child.kill()
                    child.wait()
            self.assertEqual(child.returncode, 0, stderr)
            child_records = json.loads(stdout)
            self.assertTrue(child_records[0]["ordered"])
            with open(orders_path, encoding="utf-8") as f:
                self.assertEqual(len(f.readlines()), 1)  # 주문 1건뿐
            self.assertEqual(load_plan(d, DATE)["items"][0]["status"],
                             "accepted")
            # 이후 순차 재실행도 중복 주문하지 않는다.
            again = execute_plan(
                load_plan(d, DATE), "15:10", quotes=QUOTES,
                execute=True, client=client, run_date=DATE, log_dir=d)
            self.assertEqual(again[0]["reason_code"], "already_done")
            self.assertEqual(client.orders, [])


SCORES = {"005930": {"band": "safe", "z2": 7.97,
                     "impairment_pct": -10.0, "bsns_year": 2025,
                     "companies": {"corp_name": "삼성전자"}}}


class DailyPlanLockSharingTest(unittest.TestCase):
    def test_daily_plan_write_waits_for_same_lock(self):
        """계획을 쓰는 daily_run도 같은 잠금을 공유한다. 실행이
        잠금을 쥔 동안에는 계획을 덮어쓰지 않고 기다린다."""
        with tempfile.TemporaryDirectory() as d:
            result = {}

            def run():
                result["records"] = run_daily(
                    ["005930"], scores=SCORES, log_dir=d,
                    run_date=DATE, plan_only=True)

            with plan_file_lock(d, DATE):
                thread = threading.Thread(target=run)
                thread.start()
                time.sleep(0.5)
                self.assertTrue(thread.is_alive())  # 잠금 대기 중
                self.assertIsNone(load_plan(d, DATE))
            thread.join(timeout=30)
            self.assertFalse(thread.is_alive())
            plan = load_plan(d, DATE)
            self.assertIsNotNone(plan)
            self.assertEqual([i["stock_code"] for i in plan["items"]],
                             ["005930"])


if __name__ == "__main__":
    unittest.main()
