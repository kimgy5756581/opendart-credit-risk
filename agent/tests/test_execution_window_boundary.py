"""execution_window 경계 테스트 (2027-01-02 감사).

깨진 입력이 차단을 우회하거나 전체 계획을 크래시시키지 않는지
고정한다. 실제 주문 없음(가짜 클라이언트).
"""
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, time, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from execution_window import (  # noqa: E402
    _checksum, _checksum_v1, after_account_epoch, build_plan,
    evaluate_item, execute_plan, gate_shadow_verdicts, load_plan,
    load_staged_state, load_unresolved_buy_codes, save_plan,
    verify_plan)

DATE = "2027-01-04"
CREATED = "2027-01-04T08:00:00+09:00"
QUOTE = {"005930": {"price": 100_000, "change_pct": 0.0}}


def decision(code="005930", amount=1_000_000, **kw):
    r = {"record_type": "decision", "stock_code": code,
         "corp_name": "삼성전자", "band": "safe", "weight_pct": 5.0,
         "blocked": False, "decision": "PASS", "order_status": "planned",
         "order_amount_krw": amount, "held": False,
         "short_term": {"decision": "PASS"}, "disclosure_events": []}
    r.update(kw)
    return r


class FakeClient:
    mock = True

    def __init__(self):
        self.orders = []

    def cash_detail(self):
        return {"d2_deposit_krw": 10_000_000,
                "no_receivable_orderable_krw": 10_000_000,
                "cash_receivable_krw": 0}

    def order(self, code, qty, price=0, side="buy", dry_run=True):
        self.orders.append((code, qty))
        return {"return_code": 0, "return_msg": "ok", "ord_no": "1"}


def item(code="005930", planned=500_000, tranche=1, status="pending"):
    return {"stock_code": code, "corp_name": "x", "band": "safe",
            "weight_pct": 5.0, "target_amount_krw": planned * 2,
            "planned_amount_krw": planned, "remaining_after_krw": planned,
            "tranche": tranche, "first_date": DATE,
            "known_sev3_rcept_nos": [], "known_disclosure_rcept_nos": [],
            "status": status}


def make_plan(items=None):
    plan = build_plan([decision()], DATE, created_at=CREATED)
    if items is not None:
        plan["items"] = items
        plan["checksum"] = _checksum(
            DATE, items, cancelled_staged=plan.get("cancelled_staged"),
            window=plan.get("window"), created_at=CREATED)
    return plan


class BuildPlanBoundaryTest(unittest.TestCase):
    def test_broken_rows_isolated(self):
        plan = build_plan(
            ["broken", decision(code="000660"),
             decision(short_term="PASS"),
             decision(code="035420", disclosure_events=[{"severity": "x"}]),
             decision(code="035720", amount=float("nan")),
             decision(code=["005930"]), decision(code=5930),
             decision(code="051910", amount=True)],
            DATE, created_at=CREATED)
        self.assertEqual([i["stock_code"] for i in plan["items"]],
                         ["000660"])

    def test_staged_broken_no_revival(self):
        for staged in ({"005930": "x"},
                       {"005930": {"target_amount_krw": 1_000_000,
                                   "remaining_amount_krw": float("nan"),
                                   "first_date": DATE}},
                       ["x"]):
            plan = build_plan([decision()], DATE, staged_state=staged,
                              created_at=CREATED)
            self.assertEqual(plan["items"], [], staged)

    def test_staged_remaining_over_target_cancelled(self):
        plan = build_plan(
            [decision(held=True)], DATE, created_at=CREATED,
            staged_state={"005930": {"target_amount_krw": 100_000,
                                     "remaining_amount_krw": 400_000,
                                     "first_date": DATE}})
        self.assertEqual(plan["items"], [])
        self.assertEqual(plan["cancelled_staged"][0]
                         ["remaining_amount_krw"], 400_000)

    def test_allocatable_broken_cash_is_zero(self):
        for cash in (float("nan"), float("inf"), -100_000, True, "x"):
            plan = build_plan([decision()], DATE, created_at=CREATED,
                              allocatable_cash_krw=cash)
            self.assertEqual(plan["items"], [], cash)
        plan = build_plan([decision()], DATE, created_at=CREATED,
                          allocatable_cash_krw="100000")
        self.assertEqual(plan["items"][0]["planned_amount_krw"], 100_000)

    def test_negative_cash_does_not_inflate_remaining(self):
        plan = build_plan(
            [decision(held=True)], DATE, created_at=CREATED,
            allocatable_cash_krw=-100_000,
            staged_state={"005930": {"target_amount_krw": 1_000_000,
                                     "remaining_amount_krw": 500_000,
                                     "first_date": DATE}})
        self.assertEqual(plan["items"][0]["planned_amount_krw"], 0)
        self.assertEqual(plan["items"][0]["remaining_after_krw"], 500_000)
        self.assertEqual(plan["items"][0]["status"], "cash_deferred")

    def test_target_weight_over_100_uses_warning_multiplier(self):
        # 검수 반영으로 계약 변경: 100 초과 목표 비중은 경고 배수
        # 경로가 아니라 2차 취소다(아래 ReviewFixTest 참조).
        plan = build_plan(
            [decision(held=True, target_weight_pct=1000.0, llm_warning=2)],
            DATE, created_at=CREATED, capital_krw=10_000_000,
            staged_state={"005930": {"target_amount_krw": 1_000_000,
                                     "remaining_amount_krw": 500_000,
                                     "first_date": DATE}})
        self.assertEqual(plan["items"], [])
        self.assertEqual(plan["cancelled_staged"][0]
                         ["remaining_amount_krw"], 500_000)

    def test_held_codes_string_not_substring(self):
        plan = build_plan(
            [decision(code="0593")], DATE, created_at=CREATED,
            held_codes="005930",
            staged_state={"0593": {"target_amount_krw": 1_000_000,
                                   "remaining_amount_krw": 500_000,
                                   "first_date": DATE}})
        self.assertEqual(plan["items"], [])


class VerifyAndStagedLoadTest(unittest.TestCase):
    def test_verify_broken_structure_false_not_crash(self):
        for plan in ({"checksum": "x", "plan_date": DATE, "items": "abc"},
                     {"checksum": "x", "plan_date": DATE, "items": ["x"]},
                     {"checksum": "x", "plan_date": DATE, "items": [],
                      "cancelled_staged": ["x"]},
                     {"checksum": "x", "plan_date": DATE, "items": [],
                      "window": {"a"}}):
            self.assertFalse(verify_plan(plan), plan)

    def _write(self, d, name, obj):
        with open(os.path.join(d, name), "w", encoding="utf-8") as f:
            json.dump(obj, f)

    def test_load_staged_broken_plan_clears_prior(self):
        with tempfile.TemporaryDirectory() as d:
            good = make_plan([dict(item(), status="accepted")])
            good["plan_date"] = "2026-12-31"
            good["created_at"] = "2026-12-31T08:00:00+09:00"
            good["checksum"] = _checksum(
                "2026-12-31", good["items"], cancelled_staged=[],
                window=good["window"], created_at=good["created_at"])
            self._write(d, "plan-20261231.json", good)
            self.assertIn("005930", load_staged_state(d, DATE))
            for broken in ([1, 2],
                           {"plan_date": "2027-01-01", "checksum": "x",
                            "items": ["x"], "created_at": CREATED}):
                self._write(d, "plan-20270101.json", broken)
                self.assertEqual(load_staged_state(d, DATE), {}, broken)

    def test_load_staged_v1_broken_remaining_clears(self):
        with tempfile.TemporaryDirectory() as d:
            items = [dict(item(), status="accepted",
                          remaining_after_krw="abc")]
            self._write(d, "plan-20270101.json", {
                "plan_date": "2027-01-01", "items": items,
                "created_at": "2027-01-01T08:00:00+09:00",
                "cancelled_staged": [],
                "checksum": _checksum_v1("2027-01-01", items)})
            self.assertEqual(load_staged_state(d, DATE), {})

    def test_load_staged_tranche_bool_and_carry_over_target(self):
        with tempfile.TemporaryDirectory() as d:
            for items in ([dict(item(), status="accepted", tranche=True)],
                          [dict(item(), status="accepted",
                                remaining_after_krw=2_000_000)]):
                plan = {"plan_date": "2027-01-01", "items": items,
                        "created_at": "2027-01-01T08:00:00+09:00",
                        "cancelled_staged": [], "window": None}
                plan["checksum"] = _checksum(
                    "2027-01-01", items, cancelled_staged=[],
                    created_at=plan["created_at"])
                self._write(d, "plan-20270101.json", plan)
                self.assertEqual(load_staged_state(d, DATE), {}, items)

    def test_load_plan_rejects_path_date(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(load_plan(d, "../../evil"))
            plan = make_plan()
            save_plan(d, plan)
            self.assertEqual(load_plan(d, DATE)["plan_date"], DATE)


class EvaluateBoundaryTest(unittest.TestCase):
    def test_aware_time_converted_to_kst(self):
        it = item()
        # UTC 01:00 = KST 10:00 실행 창 시작
        v = evaluate_item(it, datetime(2027, 1, 4, 1, 0,
                                       tzinfo=timezone.utc),
                          QUOTE["005930"])
        self.assertEqual(v["action"], "EXECUTE")
        # UTC 10:00 = KST 19:00 창 종료 후
        v = evaluate_item(it, time(10, 0, tzinfo=timezone.utc),
                          QUOTE["005930"])
        self.assertEqual((v["action"], v["reason_code"]),
                         ("SKIP", "window_expired"))
        v = evaluate_item(it, "01:00+00:00", QUOTE["005930"])
        self.assertEqual(v["action"], "EXECUTE")
        v = evaluate_item(it, "10:00:00.500000", QUOTE["005930"])
        self.assertEqual(v["action"], "EXECUTE")

    def test_broken_threshold_blocks_not_crash(self):
        for kw in ({"down_pct": None}, {"up_pct": "7"},
                   {"down_pct": float("nan")}):
            v = evaluate_item(item(), "11:00",
                              {"price": 100_000, "change_pct": -6.0}, **kw)
            self.assertEqual(v["action"], "WAIT", kw)

    def test_non_dict_item_skips(self):
        self.assertEqual(evaluate_item("x", "11:00", QUOTE["005930"])
                         ["reason_code"], "item_broken")
        combos = gate_shadow_verdicts("x", "11:00",
                                      QUOTE["005930"])["combos"]
        self.assertEqual(len(combos), 9)

    def test_before_window_waits(self):
        v = evaluate_item(item(), "09:59", QUOTE["005930"])
        self.assertEqual((v["action"], v["reason_code"]),
                         ("WAIT", "before_window"))


class ExecuteBoundaryTest(unittest.TestCase):
    def _run(self, plan, client=None, **kw):
        client = client or FakeClient()
        args = {"quotes": QUOTE, "execute": True, "client": client,
                "run_date": DATE, "run_at": CREATED}
        args.update(kw)
        return execute_plan(plan, kw.pop("now", "11:00")
                            if "now" in kw else "11:00", **args), client

    def test_duplicate_code_orders_once(self):
        records, client = self._run(make_plan([item(), item()]))
        self.assertEqual(client.orders, [("005930", 5)])
        self.assertEqual(records[1]["reason_code"], "duplicate_plan_item")

    def test_broken_item_isolated_good_item_orders(self):
        bad = item(code="000660")
        del bad["stock_code"]
        records, client = self._run(make_plan([bad, item()]))
        self.assertEqual(client.orders, [("005930", 5)])
        self.assertEqual(records[0]["reason_code"], "item_broken")

    def test_broken_block_lists_fail_closed(self):
        records, client = self._run(make_plan(), quotes=[1])
        self.assertEqual(client.orders, [])
        self.assertEqual(records[0]["action"], "WAIT")
        records, client = self._run(make_plan(),
                                    urgent_blocks=["005930"])
        self.assertEqual(client.orders, [])
        self.assertEqual(records[0]["reason_code"], "urgent_block")
        records, client = self._run(
            make_plan(), disclosure_unverified=["005930"])
        self.assertEqual(client.orders, [])
        self.assertEqual(records[0]["action"], "WAIT")

    def test_broken_cash_no_order_and_float_cash_int_qty(self):
        for cash in (float("inf"), float("nan"), -1, True, "x"):
            records, client = self._run(make_plan(),
                                        available_cash_krw=cash)
            self.assertEqual(client.orders, [], cash)
        records, client = self._run(make_plan(),
                                    available_cash_krw=450_000.0)
        self.assertEqual(client.orders, [("005930", 4)])
        self.assertIsInstance(client.orders[0][1], int)

    def test_mock_must_be_true(self):
        class StrMock(FakeClient):
            mock = "false"
        with self.assertRaises(RuntimeError):
            self._run(make_plan(), client=StrMock())

    def test_now_datetime_other_date_blocks(self):
        client = FakeClient()
        records = execute_plan(make_plan(), datetime(2027, 1, 5, 11, 0),
                               quotes=QUOTE, execute=True, client=client,
                               run_date=DATE, run_at=CREATED)
        self.assertEqual(client.orders, [])
        self.assertEqual(records[0]["reason_code"], "now_date_mismatch")

    def test_plan_date_traversal_blocked_without_file(self):
        with tempfile.TemporaryDirectory() as d:
            log = os.path.join(d, "a", "logs")
            os.makedirs(log)
            plan = make_plan()
            plan["plan_date"] = "../../evil"
            client = FakeClient()
            records = execute_plan(plan, "11:00", quotes=QUOTE,
                                   execute=True, client=client,
                                   run_date="../../evil", run_at=CREATED,
                                   log_dir=log)
            self.assertEqual(client.orders, [])
            self.assertEqual(records[0]["reason_code"],
                             "plan_file_unavailable")
            self.assertFalse(os.path.exists(
                os.path.join(d, "evil.json.lock")))

    def test_fresh_plan_list_json_blocked(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "plan-20270104.json"), "w") as f:
                json.dump([1, 2], f)
            records, client = self._run(make_plan(), log_dir=d)
            self.assertEqual(client.orders, [])
            self.assertEqual(records[0]["reason_code"],
                             "plan_file_unavailable")


class UnresolvedBoundaryTest(unittest.TestCase):
    def test_ordering_without_code_halts(self):
        with tempfile.TemporaryDirectory() as d:
            plan = make_plan([dict(item(), status="ordering",
                                   ordering_at=CREATED)])
            del plan["items"][0]["stock_code"]
            with open(os.path.join(d, "plan-20270104.json"), "w") as f:
                json.dump(plan, f)
            self.assertIn("__plan_unreadable__",
                          load_unresolved_buy_codes(d))

    def test_items_not_list_halts(self):
        with tempfile.TemporaryDirectory() as d:
            plan = make_plan()
            plan["items"] = {"005930": dict(item(), status="ordering")}
            with open(os.path.join(d, "plan-20270104.json"), "w") as f:
                json.dump(plan, f)
            self.assertIn("__plan_unreadable__",
                          load_unresolved_buy_codes(d))

    def test_broken_code_log_halts_not_crash(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "intraday-20270104.jsonl"),
                      "w") as f:
                f.write(json.dumps({
                    "stock_code": ["005930"], "date": DATE,
                    "run_at": CREATED, "order_side": "buy",
                    "order_submitted": True, "order_accepted": None,
                    "reconciliation_required": True}) + "\n")
            self.assertIn("__log_unreadable__",
                          load_unresolved_buy_codes(d))

    def test_broken_run_at_resolution_does_not_release(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "intraday-20270104.jsonl"),
                      "w") as f:
                f.write(json.dumps({
                    "stock_code": "005930", "date": DATE,
                    "run_at": CREATED, "order_side": "buy",
                    "order_submitted": True, "order_accepted": None,
                    "reconciliation_required": True}) + "\n")
                f.write(json.dumps({
                    "record_type": "reconciliation",
                    "stock_code": "005930", "date": DATE,
                    "run_at": "broken", "order_side": "buy",
                    "reconciliation_resolved": True,
                    "reconciliation_outcome": "not_submitted"}) + "\n")
            self.assertIn("005930", load_unresolved_buy_codes(d))

    def test_after_epoch_strict_date(self):
        self.assertFalse(after_account_epoch(None, 20261229))
        self.assertFalse(after_account_epoch(None, "2027-1-4"))
        self.assertTrue(after_account_epoch(None, "2026-12-31"))
        self.assertTrue(after_account_epoch("2026-12-30T02:50:00Z"))


STAGED = {"005930": {"target_amount_krw": 1_000_000,
                     "remaining_amount_krw": 500_000,
                     "first_date": "2027-01-02"}}


class ReviewFixTest(unittest.TestCase):
    """클로드·챗지피티 검수 지적 반영 (2027-01-02 2차)."""

    def _run(self, plan, client=None, **kw):
        client = client or FakeClient()
        args = {"quotes": QUOTE, "execute": True, "client": client,
                "run_date": DATE, "run_at": CREATED}
        args.update(kw)
        return execute_plan(plan, "11:00", **args), client

    def test_cash_detail_result_normalized(self):
        import execution_window as ew
        orig = ew.allocatable_cash_from_detail
        try:
            for ret, orders in [(None, []), ("x", []),
                                (450_000.0, [("005930", 4)]),
                                ("450000", [("005930", 4)])]:
                ew.allocatable_cash_from_detail = \
                    lambda detail, r=ret: r
                records, client = self._run(make_plan())
                self.assertEqual(client.orders, orders, ret)
                if orders:
                    self.assertIsInstance(client.orders[0][1], int)
        finally:
            ew.allocatable_cash_from_detail = orig

    def test_no_cash_info_waits_not_unlimited(self):
        class NoCash:
            mock = True

            def __init__(self):
                self.orders = []

            def order(self, code, qty, price=0, side="buy",
                      dry_run=True):
                self.orders.append((code, qty))
                return {"return_code": 0, "return_msg": "ok",
                        "ord_no": "1"}
        plan = make_plan()
        records, client = self._run(plan, client=NoCash())
        self.assertEqual(client.orders, [])
        self.assertEqual((records[0]["action"],
                          records[0]["reason_code"]),
                         ("WAIT", "cash_unknown"))
        self.assertEqual(plan["items"][0]["status"], "pending")

    def test_mock_non_bool_rejected(self):
        for mock in (1, "true"):
            class C(FakeClient):
                pass
            C.mock = mock
            with self.assertRaises(RuntimeError):
                self._run(make_plan(), client=C())

    def test_target_weight_nonpositive_or_over_100_cancels(self):
        for pct in (0, -5.0, 1000.0):
            plan = build_plan(
                [decision(held=True, target_weight_pct=pct,
                          llm_warning=0)],
                DATE, created_at=CREATED, capital_krw=10_000_000,
                staged_state=dict(STAGED))
            self.assertEqual(plan["items"], [], pct)
            self.assertEqual(plan["cancelled_staged"][0]
                             ["remaining_amount_krw"], 500_000, pct)

    def test_order_status_unhashable_isolated(self):
        plan = build_plan(
            [decision(order_status=["x"]), decision(code="000660")],
            DATE, created_at=CREATED)
        self.assertEqual([i["stock_code"] for i in plan["items"]],
                         ["000660"])

    def test_held_string_not_held(self):
        plan = build_plan([decision(held="false")], DATE,
                          created_at=CREATED, staged_state=dict(STAGED),
                          held_codes=set())
        self.assertEqual(plan["items"], [])

    def test_later_blocked_row_blocks_code(self):
        plan = build_plan(
            [decision(), decision(blocked=True, decision="BLOCK",
                                  order_status="blocked")],
            DATE, created_at=CREATED)
        self.assertEqual(plan["items"], [])
        # 차단 행이 2차 재심사를 떨어뜨리면 나머지도 취소된다.
        plan = build_plan(
            [decision(held=True),
             decision(blocked=True, decision="BLOCK",
                      order_status="blocked")],
            DATE, created_at=CREATED, staged_state=dict(STAGED))
        self.assertEqual(plan["items"], [])
        self.assertEqual(plan["cancelled_staged"][0]
                         ["remaining_amount_krw"], 500_000)

    def test_broken_first_row_does_not_block_good_row(self):
        plan = build_plan(
            [decision(amount=float("nan")), decision()],
            DATE, created_at=CREATED)
        self.assertEqual(len(plan["items"]), 1)

    def test_held_codes_blocks_tranche1(self):
        plan = build_plan([decision(held=False)], DATE,
                          created_at=CREATED, held_codes={"005930"})
        self.assertEqual(plan["items"], [])

    def test_staged_none_value_no_revival(self):
        plan = build_plan([decision()], DATE, created_at=CREATED,
                          staged_state={"005930": None})
        self.assertEqual(plan["items"], [])

    def test_block_key_presence_blocks(self):
        for kw in ({"urgent_blocks": {"005930": None}},
                   {"urgent_blocks": {"005930": ""}},
                   {"disclosure_unverified": {"005930": ""}},
                   {"disclosure_unverified": {"005930": None}}):
            records, client = self._run(make_plan(), **kw)
            self.assertEqual(client.orders, [], kw)
            self.assertIn(records[0]["action"], ("SKIP", "WAIT"), kw)

    def test_broken_short_term_dict_blocks(self):
        for st in ({}, {"multiplier": 1.0}, {"decision": "pass"},
                   {"decision": 123}):
            plan = build_plan([decision(short_term=st)], DATE,
                              created_at=CREATED)
            self.assertEqual(plan["items"], [], st)
        # short_term=None은 기존 계약대로 단기 층 없음이다.
        plan = build_plan([decision(short_term=None)], DATE,
                          created_at=CREATED)
        self.assertEqual(len(plan["items"]), 1)

    def test_unresolved_corrupt_plan_halts(self):
        with tempfile.TemporaryDirectory() as d:
            def write(obj):
                with open(os.path.join(d, "plan-20270104.json"),
                          "w") as f:
                    json.dump(obj, f)
            for mutate in (
                    lambda p: p.update(items=None),
                    lambda p: p.pop("items"),
                    lambda p: p["items"][0].update(status="orderin"),
                    lambda p: p["items"][0].pop("status")):
                plan = make_plan()
                mutate(plan)
                write(plan)
                self.assertIn("__plan_unreadable__",
                              load_unresolved_buy_codes(d))

    def test_unresolved_offset_sort(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "intraday-20270104.jsonl"),
                      "w") as f:
                # 불명 12:00 KST, 대조 11:30 KST(주문 전 대조)
                f.write(json.dumps({
                    "stock_code": "005930", "date": DATE,
                    "run_at": "2027-01-04T03:00:00+00:00",
                    "order_side": "buy", "order_submitted": True,
                    "order_accepted": None,
                    "reconciliation_required": True}) + "\n")
                f.write(json.dumps({
                    "record_type": "reconciliation",
                    "stock_code": "005930", "date": DATE,
                    "run_at": "2027-01-04T11:30:00+09:00",
                    "order_side": "buy",
                    "reconciliation_resolved": True,
                    "reconciliation_outcome": "not_submitted"}) + "\n")
            self.assertIn("005930", load_unresolved_buy_codes(d))

    def test_v1_plan_date_epoch_judgment(self):
        with tempfile.TemporaryDirectory() as d:
            def write(name, plan_date, created, remaining=400_000):
                items = [dict(item(), status="accepted",
                              remaining_after_krw=remaining)]
                with open(os.path.join(d, name), "w") as f:
                    json.dump({"plan_date": plan_date, "items": items,
                               "created_at": created,
                               "cancelled_staged": [],
                               "checksum": _checksum_v1(plan_date, items)},
                              f)
            # 초기화 전 v1 + created_at 변조: 되살아나지 않는다.
            write("plan-20261229.json", "2026-12-29",
                  "2027-01-01T08:00:00+09:00")
            self.assertEqual(load_staged_state(d, DATE), {})
            os.remove(os.path.join(d, "plan-20261229.json"))
            # 초기화 뒤 전이 기간 v1 나머지는 폴백 유지.
            write("plan-20270101.json", "2027-01-01",
                  "2027-01-01T08:00:00+09:00")
            state = load_staged_state(d, DATE)
            self.assertEqual(state["005930"]["remaining_amount_krw"],
                             400_000)
        # 전이 상한 뒤 날짜의 v1 계획은 실행되지 않는다.
        items = [item()]
        v1 = {"plan_date": DATE, "items": items, "created_at": CREATED,
              "cancelled_staged": [], "window": None,
              "checksum": _checksum_v1(DATE, items)}
        records, client = self._run(v1)
        self.assertEqual(client.orders, [])
        self.assertEqual(records[0]["reason_code"], "plan_before_epoch")

    def test_money_int_strict_commas(self):
        import execution_window as ew
        self.assertEqual(ew._money_int("1,000,000"), 1_000_000)
        for bad in ("1,2,3", "12,34", ",100", "100,"):
            self.assertIsNone(ew._money_int(bad), bad)


class ReReviewFixTest(unittest.TestCase):
    """v2 재검수 잔여 지적 반영 (2027-01-02 3차)."""

    def _codes(self, rows, plan=None):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "intraday-20270105.jsonl"),
                      "w") as f:
                for r in rows:
                    f.write(json.dumps(r) + "\n")
            if plan is not None:
                with open(os.path.join(d, "plan-20270104.json"),
                          "w") as f:
                    json.dump(plan, f)
            return load_unresolved_buy_codes(d)

    @staticmethod
    def _unknown(run_at=CREATED, date=DATE):
        r = {"stock_code": "005930", "date": date,
             "order_side": "buy", "order_submitted": True,
             "order_accepted": None, "reconciliation_required": True}
        if run_at is not Ellipsis:
            r["run_at"] = run_at
        return r

    @staticmethod
    def _resolution(run_at=CREATED, date=DATE):
        r = {"record_type": "reconciliation",
             "stock_code": "005930", "date": date,
             "order_side": "buy", "reconciliation_resolved": True,
             "reconciliation_outcome": "not_submitted"}
        if run_at is not Ellipsis:
            r["run_at"] = run_at
        return r

    def test_broken_time_unknown_never_released(self):
        # 과거 대조도, 뒤 대조도 깨진 시각 불명 매수를 못 푼다.
        for res in (
                self._resolution("2027-01-03T10:00:00+09:00",
                                 "2027-01-03"),
                self._resolution("2027-01-05T09:00:00+09:00",
                                 "2027-01-05")):
            codes = self._codes([res, self._unknown(run_at="bad")])
            self.assertIn("005930", codes, res)

    def test_broken_time_resolution_never_releases(self):
        # 날짜가 뒤여도 run_at 없는 대조는 해제 증거가 아니다.
        codes = self._codes([
            self._unknown(),
            self._resolution(Ellipsis, "2027-01-05")])
        self.assertIn("005930", codes)
        # 정상 시각끼리는 뒤 대조가 해제한다(기존 동작 유지).
        codes = self._codes([
            self._unknown(),
            self._resolution("2027-01-05T09:00:00+09:00",
                             "2027-01-05")])
        self.assertNotIn("005930", codes)

    def test_pending_with_order_evidence_not_reordered(self):
        for field, value in (("accepted_at", CREATED),
                             ("accepted_qty", 5), ("ord_no", "123"),
                             ("ordering_at", CREATED),
                             ("ordering_qty", 5)):
            plan = make_plan()
            plan["items"][0][field] = value
            client = FakeClient()
            records = execute_plan(
                plan, "11:00", quotes=QUOTE, execute=True,
                client=client, run_date=DATE, run_at=CREATED)
            self.assertEqual(client.orders, [], field)
            self.assertEqual(
                (records[0]["action"], records[0]["reason_code"]),
                ("WAIT", "pending_with_order_evidence"), field)
            self.assertEqual(plan["items"][0]["status"], "pending",
                             field)
            self.assertIn("005930", self._codes([], plan=plan), field)

    def test_unhashable_status_halts_not_crash(self):
        for bad in (["pending"], {"s": "pending"}):
            plan = make_plan()
            plan["items"][0]["status"] = bad
            self.assertIn("__plan_unreadable__",
                          self._codes([], plan=plan), bad)

    def test_unreadable_target_pct_cancels_tranche2(self):
        for pct in ("bad", False, None, float("nan"), float("inf")):
            plan = build_plan(
                [decision(held=True, target_weight_pct=pct,
                          llm_warning=0)],
                DATE, created_at=CREATED, capital_krw=10_000_000,
                staged_state=dict(STAGED))
            self.assertEqual(plan["items"], [], pct)
            self.assertEqual(
                plan["cancelled_staged"][0]["remaining_amount_krw"],
                500_000, pct)
        # 키 자체가 없으면 경고 배수 경로 유지(기존 계약).
        plan = build_plan([decision(held=True, llm_warning=2)], DATE,
                          created_at=CREATED,
                          capital_krw=10_000_000,
                          staged_state=dict(STAGED))
        self.assertEqual(plan["items"][0]["planned_amount_krw"],
                         166_666)

    def test_non_bool_held_blocks(self):
        for held in ("true", "false", 1, None):
            plan = build_plan([decision(held=held)], DATE,
                              created_at=CREATED)
            self.assertEqual(plan["items"], [], held)
            plan = build_plan([decision(held=held)], DATE,
                              created_at=CREATED,
                              staged_state=dict(STAGED))
            self.assertEqual(plan["items"], [], held)
            self.assertEqual(len(plan["cancelled_staged"]), 1, held)
        # held 키 자체가 없는 옛 기록은 기존대로 계획한다.
        rec = decision()
        del rec["held"]
        plan = build_plan([rec], DATE, created_at=CREATED)
        self.assertEqual(len(plan["items"]), 1)

    def test_huge_capital_cancels_not_crash(self):
        for capital in (1e308, 10_000_001, float("inf"), "bad", 0):
            plan = build_plan(
                [decision(held=True, target_weight_pct=100.0,
                          llm_warning=0)],
                DATE, created_at=CREATED, capital_krw=capital,
                staged_state=dict(STAGED))
            self.assertEqual(plan["items"], [], capital)
            self.assertEqual(len(plan["cancelled_staged"]), 1,
                             capital)


if __name__ == "__main__":
    unittest.main()
