import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from daily_run import run_daily  # noqa: E402
from execution_window import (ACCOUNT_EPOCH, after_account_epoch,  # noqa: E402
                              build_plan, evaluate_item, execute_plan,
                              load_plan, load_staged_state, save_plan,
                              verify_plan)
from kiwoom_client import allocatable_cash_from_detail  # noqa: E402
from intraday_check import run_intraday  # noqa: E402
from summary import load_logs, summarize  # noqa: E402

DATE = "2026-12-30"


def decision(code="005930", amount=999_999, blocked=False,
             status="dry_run", verdict="PASS", held=False):
    return {"record_type": "decision", "stock_code": code,
            "corp_name": "삼성전자", "band": "safe", "weight_pct": 10.0,
            "blocked": blocked,
            "decision": "BLOCK" if blocked else "PASS",
            "order_status": "blocked" if blocked else status,
            "order_amount_krw": amount, "held": held,
            "short_term": {"decision": verdict} if verdict else None,
            "disclosure_events": []}


class FakeClient:
    mock = True

    def __init__(self, price=100_000):
        self.price = price
        self.orders = []

    def cash_detail(self):
        return {"d2_deposit_krw": 10_000_000,
                "no_receivable_orderable_krw": 10_000_000,
                "cash_receivable_krw": 0}

    def stock_info(self, code):
        return {"cur_prc": str(-self.price), "flu_rt": "-1.00"}

    def order(self, code, qty, price=0, side="buy", dry_run=True):
        self.orders.append((code, qty, side))
        return {"return_code": 0, "return_msg": "모의투자 매수주문완료",
                "ord_no": "0000007"}


class BuildPlanTest(unittest.TestCase):
    def test_first_tranche_is_half_of_target(self):
        plan = build_plan([decision()], DATE)
        item = plan["items"][0]
        self.assertEqual(item["tranche"], 1)
        self.assertEqual(item["target_amount_krw"], 999_999)
        self.assertEqual(item["planned_amount_krw"], 500_000)  # 절반 올림
        self.assertEqual(item["remaining_after_krw"], 499_999)
        self.assertEqual(item["status"], "pending")
        self.assertTrue(verify_plan(plan))
        self.assertEqual(plan["window"],
                         {"start": "10:00", "force_at": "15:00",
                          "end": "15:20"})

    def test_blocked_deferred_excluded_held_not_planned(self):
        records = [decision("005930"),
                   decision("000660", blocked=True),
                   decision("035420", status="deferred", verdict="DEFER"),
                   decision("035720", status="excluded_short_term",
                            verdict="EXCLUDE"),
                   decision("068270", status="skip_reentry_ban"),
                   decision("207940", status="skip_held", held=True,
                            amount=0)]
        plan = build_plan(records, DATE)
        self.assertEqual([i["stock_code"] for i in plan["items"]],
                         ["005930"])

    def test_second_tranche_remainder_only_on_repass(self):
        staged = {"005930": {"target_amount_krw": 1_000_001,
                             "remaining_amount_krw": 500_000,
                             "first_date": "2026-12-29"}}
        # 보유 상태여도 재통과하면 나머지가 2차 계획
        plan = build_plan([decision(status="skip_held", held=True,
                                    amount=0)], DATE, staged_state=staged)
        item = plan["items"][0]
        self.assertEqual(item["tranche"], 2)
        self.assertEqual(item["planned_amount_krw"], 500_000)
        self.assertEqual(item["remaining_after_krw"], 0)
        self.assertEqual(plan["cancelled_staged"], [])

    def test_second_tranche_limited_by_today_warning_and_target(self):
        staged = {"005930": {"target_amount_krw": 666_000,
                             "remaining_amount_krw": 333_000,
                             "first_date": "2026-12-29"}}
        # 오늘 목표 비중 3.33%(경고 반영)면 오늘 목표 333,000원에서
        # 1차 333,000원을 이미 샀으므로 2차는 취소된다
        rec = decision(status="skip_held", held=True, amount=0)
        rec["target_weight_pct"] = 3.33
        rec["llm_warning"] = 2
        plan = build_plan([rec], DATE, staged_state=staged,
                          capital_krw=10_000_000)
        self.assertEqual(plan["items"], [])
        self.assertEqual(plan["cancelled_staged"][0]["stock_code"],
                         "005930")
        # 목표 비중이 남아 있으면 그만큼만 2차로 산다
        rec["target_weight_pct"] = 5.0
        plan = build_plan([rec], DATE, staged_state=staged,
                          capital_krw=10_000_000)
        self.assertEqual(plan["items"][0]["planned_amount_krw"], 167_000)
        self.assertEqual(plan["items"][0]["staged_cancelled_krw"], 166_000)
        # 목표가 없으면 오늘 경고 배수로 나눈다(경고 2단계 -> 1/3)
        rec2 = decision(status="skip_held", held=True, amount=0)
        rec2["llm_warning"] = 2
        plan = build_plan([rec2], DATE, staged_state=staged)
        self.assertEqual(plan["items"][0]["planned_amount_krw"], 111_000)

    def test_second_tranche_cancelled_when_repass_fails(self):
        staged = {"005930": {"target_amount_krw": 1_000_001,
                             "remaining_amount_krw": 500_000,
                             "first_date": "2026-12-29"}}
        for bad in (decision(blocked=True),
                    decision(status="deferred", verdict="DEFER")):
            plan = build_plan([bad], DATE, staged_state=staged)
            self.assertEqual(plan["items"], [])
            self.assertEqual(plan["cancelled_staged"][0]["stock_code"],
                             "005930")


class EvaluateItemTest(unittest.TestCase):
    def setUp(self):
        self.item = build_plan([decision()], DATE)["items"][0]
        self.quote = {"price": 100_000, "change_pct": -1.0}

    def test_before_window_waits(self):
        v = evaluate_item(self.item, "09:30", self.quote)
        self.assertEqual((v["action"], v["reason_code"]),
                         ("WAIT", "before_window"))

    def test_in_window_executes(self):
        v = evaluate_item(self.item, "10:00", self.quote)
        self.assertEqual((v["action"], v["reason_code"]),
                         ("EXECUTE", "conditions_met"))

    def test_safety_gate_waits_and_force_does_not_release_it(self):
        # 당일 -5% 이하/+7% 이상은 안전 게이트. 15:00 강제 실행도
        # 게이트를 풀지 못해 그날은 건너뛴다.
        for change in (-5.0, -8.0, 7.0, 10.0):
            quote = {"price": 90_000, "change_pct": change}
            v = evaluate_item(self.item, "14:00", quote)
            self.assertEqual((v["action"], v["reason_code"]),
                             ("WAIT", "safety_gate_wait"), change)
            v = evaluate_item(self.item, "15:00", quote)
            self.assertEqual((v["action"], v["reason_code"]),
                             ("SKIP", "safety_gate_at_force"), change)
        # 게이트 안쪽(-4.9%/+6.9%)이면 강제 실행된다
        for change in (-4.9, 6.9):
            quote = {"price": 95_000, "change_pct": change}
            v = evaluate_item(self.item, "15:00", quote)
            self.assertEqual((v["action"], v["reason_code"]),
                             ("EXECUTE", "forced_execution"), change)

    def test_after_window_expires(self):
        v = evaluate_item(self.item, "15:21", self.quote)
        self.assertEqual((v["action"], v["reason_code"]),
                         ("SKIP", "window_expired"))
        self.assertEqual(evaluate_item(self.item, "15:20",
                                       self.quote)["action"], "EXECUTE")

    def test_urgent_block_skips_even_at_force(self):
        v = evaluate_item(self.item, "15:00", self.quote,
                          urgent_block_reason="critical 구간 전환")
        self.assertEqual((v["action"], v["reason_code"]),
                         ("SKIP", "urgent_block"))

    def test_quote_failure_waits_then_skips_at_force(self):
        self.assertEqual(evaluate_item(self.item, "11:00", None)["action"],
                         "WAIT")
        v = evaluate_item(self.item, "15:00", {"price": None})
        self.assertEqual((v["action"], v["reason_code"]),
                         ("SKIP", "quote_unavailable_at_force"))
        # 등락률 조회 실패도 안전 게이트라 강제 실행이 풀지 못한다
        no_change = {"price": 100_000, "change_pct": None}
        self.assertEqual(evaluate_item(self.item, "11:00",
                                       no_change)["action"], "WAIT")
        v = evaluate_item(self.item, "15:00", no_change)
        self.assertEqual((v["action"], v["reason_code"]),
                         ("SKIP", "quote_unavailable_at_force"))


class ExecutePlanTest(unittest.TestCase):
    def setUp(self):
        self.plan = build_plan([decision()], DATE)
        self.quotes = {"005930": {"price": 100_000, "change_pct": -1.0}}

    def test_dry_run_no_order_status_kept_pending(self):
        records = execute_plan(self.plan, "10:30", quotes=self.quotes,
                               execute=False, run_date=DATE)
        r = records[0]
        self.assertEqual(r["action"], "EXECUTE")
        self.assertEqual(r["order_status"], "dry_run")
        self.assertEqual(r["order_qty"], 5)  # 500,001 // 100,000
        self.assertFalse(r["ordered"])
        self.assertEqual(self.plan["items"][0]["status"], "pending")

    def test_execute_orders_within_planned_amount_and_idempotent(self):
        client = FakeClient()
        records = execute_plan(self.plan, "10:30", quotes=self.quotes,
                               execute=True, client=client, run_date=DATE)
        self.assertTrue(records[0]["ordered"])
        self.assertEqual(client.orders, [("005930", 5, "buy")])
        self.assertLessEqual(5 * 100_000,
                             self.plan["items"][0]["planned_amount_krw"])
        self.assertEqual(self.plan["items"][0]["status"], "accepted")
        again = execute_plan(self.plan, "11:00", quotes=self.quotes,
                             execute=True, client=client, run_date=DATE)
        self.assertEqual(again[0]["reason_code"], "already_done")
        self.assertEqual(len(client.orders), 1)  # 중복 실행 없음

    def test_wait_keeps_pending_for_later_run(self):
        client = FakeClient()
        records = execute_plan(self.plan, "09:30", quotes=self.quotes,
                               execute=True, client=client, run_date=DATE)
        self.assertEqual(records[0]["action"], "WAIT")
        self.assertEqual(client.orders, [])
        self.assertEqual(self.plan["items"][0]["status"], "pending")
        records = execute_plan(self.plan, "15:00", quotes=self.quotes,
                               execute=True, client=client, run_date=DATE)
        self.assertTrue(records[0]["ordered"])

    def test_tampered_plan_refused(self):
        self.plan["items"][0]["planned_amount_krw"] = 9_999_999
        client = FakeClient()
        records = execute_plan(self.plan, "10:30", quotes=self.quotes,
                               execute=True, client=client, run_date=DATE)
        self.assertEqual(records[0]["reason_code"], "plan_tampered")
        self.assertEqual(client.orders, [])

    def test_added_stock_refused_by_checksum(self):
        self.plan["items"].append(dict(self.plan["items"][0],
                                       stock_code="000660"))
        self.assertFalse(verify_plan(self.plan))

    def test_tampered_known_disclosure_refused_by_checksum(self):
        # 아침에 알던 공시 목록에 새 공시를 끼워 넣으면 장중 긴급
        # 차단을 우회할 수 있어 체크섬이 덮어야 한다.
        self.plan["items"][0]["known_disclosure_rcept_nos"] = ["999"]
        self.assertFalse(verify_plan(self.plan))

    def test_tampered_remaining_and_created_at_refused(self):
        plan = build_plan([decision()], DATE)
        plan["items"][0]["remaining_after_krw"] = 9_999_999
        self.assertFalse(verify_plan(plan))
        plan = build_plan([decision()], DATE)
        plan["created_at"] = "2027-01-01T09:00:00+09:00"
        self.assertFalse(verify_plan(plan))

    def test_status_change_keeps_checksum_valid(self):
        self.plan["items"][0]["status"] = "accepted"
        self.plan["items"][0]["accepted_qty"] = 5
        self.assertTrue(verify_plan(self.plan))

    def test_stale_plan_not_executed_next_day(self):
        client = FakeClient()
        records = execute_plan(self.plan, "10:30", quotes=self.quotes,
                               execute=True, client=client,
                               run_date="2026-12-31")
        self.assertEqual(records[0]["reason_code"], "plan_date_mismatch")
        self.assertEqual(client.orders, [])

    def test_ordering_saved_before_order(self):
        saved_statuses = []

        def persist(plan):
            saved_statuses.append(plan["items"][0]["status"])
            save_plan(self._tmp.name, plan)

        client = FakeClient()
        with tempfile.TemporaryDirectory() as d:
            self._tmp = type("T", (), {"name": d})()
            records = execute_plan(
                self.plan, "10:30", quotes=self.quotes, execute=True,
                client=client, run_date=DATE, persist_plan=persist)
            self.assertTrue(records[0]["ordered"])
            # 주문 전에 ordering이 먼저 저장됐다
            self.assertEqual(saved_statuses, ["ordering"])
            self.assertEqual(self.plan["items"][0]["status"], "accepted")

    def test_ordering_kept_on_order_exception_no_duplicate(self):
        class BrokenOrder(FakeClient):
            def order(self, code, qty, price=0, side="buy", dry_run=True):
                self.orders.append((code, qty, side))
                raise RuntimeError("응답 없음")

        client = BrokenOrder()
        saved = []
        records = execute_plan(
            self.plan, "10:30", quotes=self.quotes, execute=True,
            client=client, run_date=DATE,
            persist_plan=lambda p: saved.append(
                p["items"][0]["status"]))
        self.assertEqual(saved, ["ordering"])
        self.assertEqual(records[0]["order_status"],
                         "order_error_ordering_kept")
        self.assertEqual(self.plan["items"][0]["status"], "ordering")
        # 다시 실행해도 중복 주문하지 않는다
        again = execute_plan(self.plan, "11:00", quotes=self.quotes,
                             execute=True, client=client, run_date=DATE)
        self.assertEqual(again[0]["reason_code"], "already_done")
        self.assertEqual(len(client.orders), 1)

    def test_ordering_persist_failure_blocks_order(self):
        def broken_persist(plan):
            raise OSError("디스크 오류")

        client = FakeClient()
        records = execute_plan(
            self.plan, "10:30", quotes=self.quotes, execute=True,
            client=client, run_date=DATE,
            persist_plan=broken_persist)
        self.assertEqual(client.orders, [])
        self.assertEqual(records[0]["reason_code"],
                         "ordering_persist_failed")

    def test_real_account_blocked(self):
        client = FakeClient()
        client.mock = False
        with self.assertRaises(RuntimeError):
            execute_plan(self.plan, "10:30", quotes=self.quotes,
                         execute=True, client=client, run_date=DATE)


class StagedStateFileTest(unittest.TestCase):
    def test_executed_first_tranche_leaves_remainder(self):
        with tempfile.TemporaryDirectory() as d:
            plan = build_plan([decision()], "2026-12-29")
            save_plan(d, plan)
            # 실행 전에는 나머지가 없다
            self.assertEqual(load_staged_state(d, DATE), {})
            execute_plan(plan, "10:30",
                         quotes={"005930": {"price": 100_000,
                                            "change_pct": 0.0}},
                         execute=True, client=FakeClient(),
                         run_date="2026-12-29")
            save_plan(d, plan)
            state = load_staged_state(d, DATE)
            self.assertEqual(state["005930"]["remaining_amount_krw"],
                             499_999)
            self.assertEqual(load_plan(d, "2026-12-29")["plan_date"],
                             "2026-12-29")

    def test_tampered_plan_leaves_no_remainder(self):
        with tempfile.TemporaryDirectory() as d:
            plan = build_plan([decision()], "2026-12-29")
            plan["items"][0]["status"] = "accepted"
            plan["items"][0]["remaining_after_krw"] = 9_999_999
            save_plan(d, plan)
            self.assertEqual(load_staged_state(d, DATE), {})

    def _staged_dir(self, d, second_status, cash=None, warning=0):
        """1차 접수 -> 2차 계획(second_status)까지 저장하고 다음 날 상태를 낸다."""
        p1 = build_plan([decision(amount=1_000_000)], "2026-12-31",
                        created_at="2026-12-31T09:30:00+09:00")
        p1["items"][0]["status"] = "accepted"
        save_plan(d, p1)
        staged = load_staged_state(d, "2027-01-02")
        rec = decision(amount=0, held=True)
        rec["llm_warning"] = warning
        p2 = build_plan([rec], "2027-01-02", staged_state=staged,
                        held_codes={"005930"},
                        created_at="2027-01-02T09:30:00+09:00",
                        allocatable_cash_krw=cash)
        if second_status is not None:
            p2["items"][0]["status"] = second_status
        save_plan(d, p2)
        return p2, load_staged_state(d, "2027-01-03")

    def test_skipped_second_tranche_does_not_revive(self):
        for status in ("skipped", "pending", "ordering"):
            with tempfile.TemporaryDirectory() as d:
                _, state = self._staged_dir(d, status)
                self.assertEqual(state, {}, status)

    def test_warning_cut_second_tranche_skipped_stays_cancelled(self):
        with tempfile.TemporaryDirectory() as d:
            p2, state = self._staged_dir(d, "skipped", warning=2)
            self.assertGreater(p2["items"][0]["staged_cancelled_krw"], 0)
            self.assertEqual(state, {})

    def test_cash_capped_second_tranche_carries_cut_only(self):
        with tempfile.TemporaryDirectory() as d:
            p2, state = self._staged_dir(d, "accepted", cash=100_000)
            self.assertEqual(p2["items"][0]["planned_amount_krw"], 100_000)
            self.assertEqual(state["005930"]["remaining_amount_krw"],
                             400_000)
            self.assertEqual(state["005930"]["target_amount_krw"],
                             1_000_000)
            self.assertEqual(state["005930"]["first_date"], "2026-12-31")

    def test_zero_cash_second_tranche_defers_not_cancels(self):
        with tempfile.TemporaryDirectory() as d:
            p2, state = self._staged_dir(d, None, cash=0)
            self.assertEqual(p2["items"][0]["status"], "cash_deferred")
            self.assertEqual(p2["cancelled_staged"], [])
            self.assertTrue(verify_plan(p2))
            self.assertEqual(state["005930"]["remaining_amount_krw"],
                             500_000)
            client = FakeClient()
            execute_plan(p2, "10:30",
                         quotes={"005930": {"price": 100_000,
                                            "change_pct": 0.0}},
                         execute=True, client=client,
                         run_date="2027-01-02")
            self.assertEqual(client.orders, [])
            self.assertEqual(p2["items"][0]["status"], "cash_deferred")

    def test_warning_cut_plus_cash_cap_keeps_already_exact(self):
        with tempfile.TemporaryDirectory() as d:
            # 경고 2단계: 2차 166,666 계획, 333,334 취소. 현금 100,000 축소.
            _, state = self._staged_dir(d, "accepted", cash=100_000,
                                        warning=2)
            s = state["005930"]
            self.assertEqual(s["remaining_amount_krw"], 66_666)
            # 이미 산 금액 = 1차 500,000 + 2차 100,000
            self.assertEqual(s["target_amount_krw"]
                             - s["remaining_amount_krw"], 600_000)

    def test_unverifiable_second_plan_clears_remainder(self):
        for corrupt in ("checksum", "json"):
            with tempfile.TemporaryDirectory() as d:
                p2, _ = self._staged_dir(d, "accepted")
                path = os.path.join(d, "plan-20270102.json")
                if corrupt == "checksum":
                    p2["items"][0]["corp_name"] = "바뀐이름"
                    save_plan(d, p2)
                else:
                    with open(path, "w", encoding="utf-8") as f:
                        f.write("{깨진 json")
                self.assertEqual(load_staged_state(d, "2027-01-03"), {},
                                 corrupt)

    def test_ordering_plus_cash_cap_carries_cut_only(self):
        with tempfile.TemporaryDirectory() as d:
            _, state = self._staged_dir(d, "ordering", cash=100_000)
            self.assertEqual(state["005930"]["remaining_amount_krw"],
                             400_000)


SCORES = {
    "005930": {"band": "safe", "z2": 7.97, "impairment_pct": -10.0,
               "bsns_year": 2025, "companies": {"corp_name": "삼성전자"}},
    "341170": {"band": "critical", "z2": -17.42, "impairment_pct": 167.2,
               "bsns_year": 2025, "companies": {"corp_name": "퓨쳐메디신"}},
}


class DailyPlanOnlyTest(unittest.TestCase):
    def test_plan_only_writes_plan_without_buy_orders(self):
        client = FakeClient()
        with tempfile.TemporaryDirectory() as d:
            records = run_daily(["005930", "341170"], scores=SCORES,
                                execute=True, client=client, log_dir=d,
                                run_date=DATE, plan_only=True)
            self.assertEqual(client.orders, [])  # 매수 주문 없음
            by_code = {r["stock_code"]: r for r in records}
            self.assertEqual(by_code["005930"]["order_status"], "planned")
            self.assertEqual(by_code["005930"]["tranche"], 1)
            self.assertGreater(by_code["005930"]["planned_amount_krw"], 0)
            self.assertLess(by_code["005930"]["planned_amount_krw"],
                            by_code["005930"]["order_amount_krw"])
            self.assertEqual(by_code["341170"]["order_status"], "blocked")
            plan = load_plan(d, DATE)
            self.assertEqual([i["stock_code"] for i in plan["items"]],
                             ["005930"])  # 차단 종목은 계획에 없음
            self.assertTrue(verify_plan(plan))


def checked_intraday(*codes):
    """당일 공시 직접 조회 완료(새 공시 없음) 주입. 없으면 N1
    fail-closed로 계획 매수가 막히는 것이 정상 동작이다."""
    return {code: {"status": "checked", "checked": True,
                   "corp_code": "00000000", "raw_count": 0,
                   "events": [], "error": None, "date": DATE}
            for code in codes}


class IntradayPlanExecutionTest(unittest.TestCase):
    def _run(self, d, now_time, client, scores=None, disclosures=None):
        return run_intraday(
            holdings=[], execute=True, client=client,
            scores=scores if scores is not None else SCORES,
            # check_disclosures 계약: 사건 없어도 종목 행이 있다.
            # 행 누락은 H3 완전성 검사에서 계획 매수 차단이다.
            disclosures=disclosures if disclosures is not None else {
                c: {"warning": 0, "reason": "없음", "events": []}
                for c in ("005930", "341170")},
            intraday_disclosures=checked_intraday("005930", "341170"),
            log_dir=d, run_date=DATE, now_time=now_time)

    def test_intraday_waits_before_window_executes_in_window(self):
        client = FakeClient()
        with tempfile.TemporaryDirectory() as d:
            run_daily(["005930"], scores=SCORES, log_dir=d,
                      run_date=DATE, plan_only=True)
            records = self._run(d, "09:30", client)
            execution = [r for r in records
                         if r["record_type"] == "execution"]
            self.assertEqual(execution[0]["action"], "WAIT")
            self.assertEqual(client.orders, [])
            records = self._run(d, "10:30", client)
            execution = [r for r in records
                         if r["record_type"] == "execution"]
            self.assertEqual(execution[0]["action"], "EXECUTE")
            self.assertTrue(execution[0]["ordered"])
            self.assertEqual(len(client.orders), 1)
            # 계획 파일 상태가 갱신돼 다시 실행되지 않는다
            self.assertEqual(load_plan(d, DATE)["items"][0]["status"],
                             "accepted")
            records = self._run(d, "11:00", client)
            execution = [r for r in records
                         if r["record_type"] == "execution"]
            self.assertEqual(execution[0]["reason_code"], "already_done")
            self.assertEqual(len(client.orders), 1)
            with open(os.path.join(d, "intraday-20261230.jsonl"),
                      encoding="utf-8") as fh:
                logged = [json.loads(line) for line in fh]
            self.assertTrue(any(r["record_type"] == "execution"
                                for r in logged))

    def test_intraday_urgent_block_skips_plan(self):
        client = FakeClient()
        with tempfile.TemporaryDirectory() as d:
            run_daily(["005930"], scores=SCORES, log_dir=d,
                      run_date=DATE, plan_only=True)
            critical = {"005930": dict(SCORES["005930"], band="critical")}
            records = self._run(d, "15:00", client, scores=critical)
            execution = [r for r in records
                         if r["record_type"] == "execution"]
            self.assertEqual(execution[0]["action"], "SKIP")
            self.assertEqual(execution[0]["reason_code"], "urgent_block")
            self.assertEqual(client.orders, [])  # 차단 통과 금지

    def test_intraday_new_severity3_skips_plan(self):
        client = FakeClient()
        with tempfile.TemporaryDirectory() as d:
            run_daily(["005930"], scores=SCORES, log_dir=d,
                      run_date=DATE, plan_only=True)
            disclosures = {"005930": {"warning": 2, "reason": "테스트",
                                      "events": [{
                                          "event_type": "rehab",
                                          "severity": 3,
                                          "event_dt": DATE,
                                          "rcept_no": "20261230000009"}]}}
            records = self._run(d, "10:30", client,
                                disclosures=disclosures)
            execution = [r for r in records
                         if r["record_type"] == "execution"]
            self.assertEqual(execution[0]["reason_code"], "urgent_block")
            self.assertEqual(client.orders, [])


    def test_intraday_new_disclosure_skips_even_at_force(self):
        # 아침 이후 새 공시(심각도 2)도 안전 게이트라 15:00 강제
        # 실행이 풀지 못한다
        client = FakeClient()
        with tempfile.TemporaryDirectory() as d:
            run_daily(["005930"], scores=SCORES, log_dir=d,
                      run_date=DATE, plan_only=True)
            disclosures = {"005930": {"warning": 1, "reason": "테스트",
                                      "events": [{
                                          "event_type": "admin_issue",
                                          "severity": 2,
                                          "event_dt": DATE,
                                          "rcept_no": "20261230000010"}]}}
            records = self._run(d, "15:00", client,
                                disclosures=disclosures)
            execution = [r for r in records
                         if r["record_type"] == "execution"]
            self.assertEqual(execution[0]["action"], "SKIP")
            self.assertEqual(execution[0]["reason_code"], "urgent_block")
            self.assertIn("새 공시", execution[0]["reason"])
            self.assertEqual(client.orders, [])


class SummaryExecutionCountTest(unittest.TestCase):
    def test_summary_counts_execution_window_orders(self):
        client = FakeClient()
        with tempfile.TemporaryDirectory() as d:
            run_daily(["005930", "341170"], scores=SCORES, log_dir=d,
                      run_date=DATE, plan_only=True)
            run_intraday(holdings=[], execute=True, client=client,
                         scores=SCORES, log_dir=d,
                         disclosures={c: {"warning": 0,
                                          "reason": "없음",
                                          "events": []}
                                      for c in SCORES},
                         intraday_disclosures=checked_intraday(
                             "005930", "341170"),
                         run_date=DATE, now_time="10:30")
            s = summarize(load_logs(d))
            self.assertEqual(s["total_decisions"], 2)  # 실행 기록 제외
            self.assertEqual(s["planned_count"], 1)
            self.assertEqual(s["execution_count"], 1)
            self.assertEqual(s["order_count"], 1)


class CashBasisTest(unittest.TestCase):
    """배분 기준은 D+2/미수불가, 아침·장중 같은 함수."""

    def test_min_of_d2_and_no_receivable(self):
        cash = {"deposit_krw": 10_000_000, "orderable_krw": 40_000_000,
                "d2_deposit_krw": 9_000_000,
                "no_receivable_orderable_krw": 8_500_000,
                "cash_receivable_krw": 0}
        # 예수금/일반 주문가능금액(증거금 부풀림)은 기준이 아니다
        self.assertEqual(allocatable_cash_from_detail(cash), 8_500_000)
        cash["no_receivable_orderable_krw"] = 9_500_000
        self.assertEqual(allocatable_cash_from_detail(cash), 9_000_000)

    def test_receivable_or_missing_fields_fail_closed(self):
        base = {"d2_deposit_krw": 9_000_000,
                "no_receivable_orderable_krw": 9_000_000,
                "cash_receivable_krw": 0}
        self.assertEqual(allocatable_cash_from_detail(
            dict(base, cash_receivable_krw=100_000)), 0)
        self.assertEqual(allocatable_cash_from_detail(
            {"deposit_krw": 10_000_000, "orderable_krw": 10_000_000}), 0)
        self.assertEqual(allocatable_cash_from_detail(None), 0)

    def test_intraday_uses_same_cash_basis(self):
        class CashClient(FakeClient):
            def cash_detail(self):
                return {"deposit_krw": 10_000_000,
                        "orderable_krw": 40_000_000,
                        "d2_deposit_krw": 300_000,
                        "no_receivable_orderable_krw": 250_000,
                        "cash_receivable_krw": 0}
        plan = build_plan([decision()], DATE)
        client = CashClient()
        records = execute_plan(
            plan, "10:30",
            quotes={"005930": {"price": 100_000, "change_pct": -1.0}},
            execute=True, client=client, run_date=DATE)
        # 계획 500,001원이어도 미수불가 현금 25만원 안에서만 2주
        self.assertEqual(records[0]["order_qty"], 2)
        self.assertTrue(records[0]["cash_capped"])


class AccountEpochTest(unittest.TestCase):
    """옛 로그 유령 2차 방지."""

    def test_epoch_boundary(self):
        self.assertFalse(after_account_epoch(
            "2026-12-30T10:24:00+09:00", "2026-12-30"))
        self.assertTrue(after_account_epoch(ACCOUNT_EPOCH, "2026-12-30"))
        self.assertFalse(after_account_epoch(None, "2026-12-30"))
        self.assertTrue(after_account_epoch(None, "2026-12-31"))

    def test_old_plan_makes_no_staged_remainder(self):
        with tempfile.TemporaryDirectory() as d:
            plan = build_plan([decision()], "2026-12-30",
                              created_at="2026-12-30T09:30:00+09:00")
            plan["items"][0]["status"] = "executed"
            save_plan(d, plan)
            self.assertEqual(load_staged_state(d, "2026-12-31"), {})

    def test_second_tranche_requires_actual_holding(self):
        staged = {"005930": {"target_amount_krw": 1_000_001,
                             "remaining_amount_krw": 500_000,
                             "first_date": "2026-12-30"}}
        # 재통과해도 실제 보유가 없으면 2차 없음(취소 기록)
        plan = build_plan([decision(held=False)], DATE,
                          staged_state=staged, held_codes=set())
        self.assertEqual(plan["items"], [])
        self.assertEqual(plan["cancelled_staged"][0]["stock_code"],
                         "005930")
        # 실제 보유면 2차 계획
        plan = build_plan([decision(status="skip_held", held=True,
                                    amount=0)], DATE,
                          staged_state=staged, held_codes={"005930"})
        self.assertEqual(plan["items"][0]["tranche"], 2)


if __name__ == "__main__":
    unittest.main()
