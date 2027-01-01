"""intraday_check 보유 경계 회귀 테스트(2027-01-01 감사).

가짜 클라이언트 기록만 본다. 실제 주문 없음.
핵심: 보유를 모르면 매도·계획 매수 모두 금지, 계획/점수/공시
입력이 깨지면 그 입력만 막고 긴급 매도는 유지, 로그의 깨진
intent_id/trigger_key/종목코드가 보류를 지우지 않는다.
"""
import copy
import json
import os
import sys
import tempfile
import unittest
from datetime import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from execution_window import build_plan  # noqa: E402
import intraday_check  # noqa: E402
from intraday_check import (  # noqa: E402
    _error_record, _sev3_rcept_no,
    load_reconciliation_trigger_keys, load_sold_trigger_keys,
    run_intraday)

RUN_DATE = "2026-12-31"
CODE = "005930"


def score(band="critical"):
    return {"band": band,
            "z2": -10.0 if band == "critical" else 5.0,
            "impairment_pct": 150.0 if band == "critical" else 0.0,
            "companies": {"corp_name": "삼성전자"}}


def disc(events=None, warning=0):
    return {"warning": warning, "reason": "t", "events": events or []}


def sev3(event_dt=RUN_DATE):
    return {"event_type": "rehab", "severity": 3,
            "event_dt": event_dt, "rcept_no": "20261231000001"}


def holding(**kw):
    h = {"stock_code": CODE, "corp_name": "삼성전자", "qty": 10,
         "tradeable_qty": 10, "purchase_date": "2026-12-01"}
    h.update(kw)
    return h


def checked(codes=(CODE,)):
    return {c: {"status": "checked", "checked": True,
                "corp_code": "00126380", "raw_count": 0, "events": [],
                "error": None, "date": RUN_DATE} for c in codes}


def make_plan(code=CODE):
    decision = {"record_type": "decision", "stock_code": code,
                "corp_name": "삼성전자", "band": "safe",
                "weight_pct": 10.0, "blocked": False,
                "decision": "PASS", "order_status": "planned",
                "order_amount_krw": 1_000_000, "held": False,
                "short_term": {"decision": "PASS"},
                "disclosure_events": []}
    return build_plan([decision], RUN_DATE,
                      created_at="2026-12-31T09:00:00+09:00")


class FakeClient:
    mock = True

    def __init__(self, holdings_result=None):
        self.orders = []
        self._holdings = holdings_result

    def holdings_detail(self):
        return self._holdings

    def stock_info(self, code):
        return {"cur_prc": "-100000", "flu_rt": "-1.00"}

    def cash_detail(self):
        return {"d2_deposit_krw": 10_000_000,
                "no_receivable_orderable_krw": 10_000_000,
                "cash_receivable_krw": 0}

    def order(self, code, qty, price=0, side="buy", dry_run=True):
        self.orders.append((code, qty, side))
        return {"return_code": 0, "return_msg": "ok", "ord_no": "0001"}


def kwargs(client, **kw):
    d = dict(execute=True, client=client, log_dir=None,
              run_date=RUN_DATE, scores={CODE: score()},
              disclosures={CODE: disc()},
              intraday_disclosures=checked(),
              purchase_dates={}, sold_trigger_keys=set(),
              plan={}, now_time=time(10, 30))
    d.update(kw)
    return d


class HoldingsBoundaryTest(unittest.TestCase):
    def test_holdings_detail_broken_blocks_sell_and_plan_buy(self):
        for result in (None, CODE, {CODE: 10}, 7, ["x"]):
            with self.subTest(result=repr(result)):
                client = FakeClient(result)
                with tempfile.TemporaryDirectory() as td:
                    records = run_intraday(**kwargs(
                        client, log_dir=td, plan=make_plan(),
                        scores={CODE: score("safe")},
                        plan_quotes={CODE: {"price": 100000,
                                            "change_pct": -1.0}}))
                self.assertEqual(client.orders, [])
                self.assertEqual(records[0]["record_type"],
                                 "intraday_error")
                self.assertEqual(records[0]["reason_code"],
                                 "no_sell_holdings_error")

    def test_injected_holdings_broken_blocks_everything(self):
        cases = [CODE, holding(), ["x"], [{"qty": 10}],
                 [holding(qty="abc")], [holding(qty=float("nan"))],
                 [holding(qty=-5)], [holding(qty=2.5)],
                 [holding(qty=True)], [holding(qty=None)],
                 [{"stock_code": CODE}],
                 [holding(), holding()]]  # 중복 행
        for h in cases:
            with self.subTest(holdings=repr(h)):
                client = FakeClient()
                records = run_intraday(
                    holdings=copy.deepcopy(h), **kwargs(client))
                self.assertEqual(client.orders, [])
                self.assertEqual(records[0]["reason_code"],
                                 "no_sell_holdings_error")

    def test_code_variants_normalized_and_sell(self):
        for code in ("A005930", 5930, " 005930 "):
            with self.subTest(code=code):
                client = FakeClient()
                records = run_intraday(
                    holdings=[holding(stock_code=code)],
                    **kwargs(client))
                self.assertEqual(client.orders, [(CODE, 10, "sell")])
                self.assertEqual(records[0]["stock_code"], CODE)

    def test_tradeable_qty_boundary(self):
        client = FakeClient()
        run_intraday(holdings=[holding(tradeable_qty="4")],
                     **kwargs(client))
        self.assertEqual(client.orders, [(CODE, 4, "sell")])

        # 소수는 내림이 아니라 깨짐이다(챗지피티 검수 H2 정책).
        for tq in ("abc", float("nan"), float("inf"), -3, True,
                   [4], None, 2.9, "1,0", "1,,000", "2.9"):
            with self.subTest(tradeable_qty=repr(tq)):
                client = FakeClient()
                records = run_intraday(
                    holdings=[holding(tradeable_qty=tq)],
                    **kwargs(client))
                self.assertEqual(client.orders, [])
                self.assertEqual(records[0]["sell_status"],
                                 "no_tradeable_qty")
                self.assertEqual(records[0]["sell_qty"], 0)

        # 필드 자체가 없으면 보유 전량이 상한(기존 계약).
        client = FakeClient()
        h = holding()
        del h["tradeable_qty"]
        run_intraday(holdings=[h], **kwargs(client))
        self.assertEqual(client.orders, [(CODE, 10, "sell")])

    def test_caller_dicts_not_mutated(self):
        client = FakeClient()
        h = holding()
        del h["purchase_date"]
        disclosures = {CODE: disc([sev3()], warning=2)}
        scores = {CODE: score("safe")}
        before = copy.deepcopy((h, disclosures, scores))
        run_intraday(holdings=[h], **kwargs(
            client, scores=scores, disclosures=disclosures,
            purchase_dates={CODE: "2026-12-01"}))
        self.assertEqual((h, disclosures, scores), before)
        self.assertEqual(client.orders, [(CODE, 10, "sell")])


class PlanBoundaryTest(unittest.TestCase):
    def test_broken_plan_blocks_buy_keeps_emergency_sell(self):
        plans = [[{"stock_code": CODE}], "plan",
                 {"items": {CODE: {"status": "pending"}}},
                 {"items": CODE},
                 {"items": [{"status": "pending"}]},
                 {"items": ["x"]},
                 {"items": [{"stock_code": [CODE],
                             "status": "pending"}]},
                 {"items": [{"stock_code": "A005930",
                             "status": "pending"}]},
                 {"items": [{"stock_code": CODE, "status": "pending"},
                            {"stock_code": CODE,
                             "status": "pending"}]}]
        for plan in plans:
            with self.subTest(plan=repr(plan)):
                client = FakeClient()
                records = run_intraday(
                    holdings=[holding()],
                    **kwargs(client, plan=copy.deepcopy(plan)))
                self.assertEqual(client.orders, [(CODE, 10, "sell")])
                self.assertEqual(records[-1]["reason_code"],
                                 "plan_broken_no_buy")

    def test_plan_file_json_list_keeps_sell(self):
        client = FakeClient()
        with tempfile.TemporaryDirectory() as td:
            with open(os.path.join(td, "plan-20261231.json"),
                      "w") as f:
                json.dump([{"stock_code": CODE}], f)
            records = run_intraday(
                holdings=[holding()],
                **kwargs(client, log_dir=td, plan=None))
        self.assertEqual(client.orders, [(CODE, 10, "sell")])
        self.assertEqual(records[-1]["reason_code"],
                         "plan_broken_no_buy")

    def test_broken_plan_quotes_and_time_block_buy_keep_sell(self):
        client = FakeClient()
        records = run_intraday(holdings=[holding()], **kwargs(
            client, plan=make_plan(), plan_quotes=[CODE]))
        self.assertEqual(client.orders, [(CODE, 10, "sell")])
        self.assertNotIn("buy", [o[2] for o in client.orders])
        self.assertTrue(any(r.get("record_type") == "execution"
                            for r in records))

        client = FakeClient()
        records = run_intraday(holdings=[holding()], **kwargs(
            client, plan=make_plan(), now_time="25:99"))
        self.assertEqual(client.orders, [(CODE, 10, "sell")])
        self.assertEqual(records[-1]["reason_code"],
                         "plan_time_broken_no_buy")

    def test_known_disclosure_list_broken_blocks_buy(self):
        client = FakeClient()
        plan = make_plan()
        plan["items"][0]["known_disclosure_rcept_nos"] = 123
        records = run_intraday(holdings=[], **kwargs(
            client, plan=plan, scores={CODE: score("safe")},
            plan_quotes={CODE: {"price": 100000,
                                "change_pct": -1.0}}))
        self.assertEqual(client.orders, [])
        self.assertTrue(any(
            "기지 공시" in (r.get("urgent_block_reason") or "")
            for r in records))


class InputBoundaryTest(unittest.TestCase):
    def test_broken_scores_keep_sev3_sell(self):
        client = FakeClient()
        records = run_intraday(holdings=[holding()], **kwargs(
            client, scores=[CODE],
            disclosures={CODE: disc([sev3()], warning=2)}))
        self.assertEqual(client.orders, [(CODE, 10, "sell")])
        self.assertEqual(records[0]["trigger"], "sell_severity3")

    def test_score_key_a_prefix_and_nan_z2(self):
        client = FakeClient()
        row = {**score(), "z2": float("nan"), "companies": "삼성"}
        records = run_intraday(holdings=[holding()], **kwargs(
            client, scores={"A005930": row}))
        self.assertEqual(client.orders, [(CODE, 10, "sell")])
        self.assertIsNone(records[0]["z2"])

    def test_broken_disclosures_keep_critical_sell(self):
        for disclosures in ([CODE], {CODE: "x"},
                            {CODE: disc(events="sev3")},
                            {CODE: disc(events=["x"], warning=2)}):
            with self.subTest(disclosures=repr(disclosures)):
                client = FakeClient()
                run_intraday(holdings=[holding()], **kwargs(
                    client,
                    disclosures=copy.deepcopy(disclosures)))
                self.assertEqual(client.orders, [(CODE, 10, "sell")])

    def test_severity_string_sells_bad_severity_no_crash(self):
        client = FakeClient()
        run_intraday(holdings=[holding()], **kwargs(
            client, scores={CODE: score("safe")},
            disclosures={CODE: disc(
                [{**sev3(), "severity": "3"}], warning=2)}))
        self.assertEqual(client.orders, [(CODE, 10, "sell")])

        for sev in ("high", float("nan"), None, True):
            with self.subTest(severity=repr(sev)):
                client = FakeClient()
                records = run_intraday(holdings=[holding()], **kwargs(
                    client, scores={CODE: score("safe")},
                    disclosures={CODE: disc(
                        [{**sev3(), "severity": sev}], warning=2)}))
                self.assertEqual(client.orders, [])
                self.assertIsNone(records[0]["trigger"])

    def test_broken_intraday_disclosures_keep_sell_block_buy(self):
        for raw in ([CODE], {CODE: "checked"},
                    {CODE: {"status": "checked", "checked": True,
                            "events": ["x"], "error": None}}):
            with self.subTest(raw=repr(raw)):
                client = FakeClient()
                run_intraday(holdings=[holding()], **kwargs(
                    client,
                    intraday_disclosures=copy.deepcopy(raw)))
                self.assertEqual(client.orders, [(CODE, 10, "sell")])

        client = FakeClient()
        records = run_intraday(holdings=[], **kwargs(
            client, plan=make_plan(), scores={CODE: score("safe")},
            intraday_disclosures={CODE: "checked"},
            plan_quotes={CODE: {"price": 100000,
                                "change_pct": -1.0}}))
        self.assertEqual(client.orders, [])
        self.assertTrue(any(r.get("record_type") == "execution"
                            for r in records))

    def test_prices_boundary(self):
        for price in (float("nan"), float("inf"), "abc", -100000,
                      True, [100000]):
            with self.subTest(price=repr(price)):
                client = FakeClient()
                records = run_intraday(holdings=[holding()], **kwargs(
                    client, prices={CODE: price}))
                self.assertEqual(client.orders, [(CODE, 10, "sell")])
                self.assertIsNone(records[0]["current_price"])
        client = FakeClient()
        records = run_intraday(holdings=[holding()], **kwargs(
            client, prices={CODE: "100000"}))
        self.assertEqual(records[0]["current_price"], 100000)

    def test_sold_trigger_keys_shape_rejected(self):
        for bad in (CODE, f"critical:{CODE}:{RUN_DATE}", [["x"]],
                    {CODE: 1}):
            with self.subTest(bad=repr(bad)):
                client = FakeClient()
                with self.assertRaises((TypeError, ValueError)):
                    run_intraday(holdings=[holding()], **kwargs(
                        client, sold_trigger_keys=bad))
                self.assertEqual(client.orders, [])

    def test_purchase_dates_boundary(self):
        # 문자열/목록 입력은 크래시 없이 매수일 미상으로 처리.
        for raw in (CODE, [CODE]):
            with self.subTest(raw=repr(raw)):
                client = FakeClient()
                run_intraday(holdings=[holding()], **kwargs(
                    client, purchase_dates=raw))
                self.assertEqual(client.orders, [(CODE, 10, "sell")])
        # A 접두사 키도 매수일로 적용돼 매수 전 sev3를 팔지 않는다.
        client = FakeClient()
        h = holding()
        del h["purchase_date"]
        records = run_intraday(holdings=[h], **kwargs(
            client, purchase_dates={"A005930": RUN_DATE},
            scores={CODE: score("safe")},
            disclosures={CODE: disc([sev3("2026-12-30")],
                                    warning=2)}))
        self.assertEqual(client.orders, [])
        self.assertIsNone(records[0]["trigger"])

    def test_execute_log_dir_boundary(self):
        # 실제 잔고 조회 경로 + log_dir 없음: 의도 기록 없이
        # 주문하지 않는다.
        client = FakeClient([holding()])
        with self.assertRaises(RuntimeError):
            run_intraday(**kwargs(client, log_dir=None))
        self.assertEqual(client.orders, [])
        client = FakeClient()
        with self.assertRaises(RuntimeError):
            run_intraday(holdings=[holding()],
                         **kwargs(client, log_dir=""))
        self.assertEqual(client.orders, [])

    def test_run_date_boundary(self):
        for bad in ("2026-13-40", 20261231, "어제"):
            with self.subTest(run_date=repr(bad)):
                client = FakeClient()
                with self.assertRaises(ValueError):
                    run_intraday(holdings=[holding()],
                                 **kwargs(client, run_date=bad))
                self.assertEqual(client.orders, [])


BASE_LOG = {"date": RUN_DATE,
            "run_at": "2026-12-31T10:00:00+09:00",
            "stock_code": CODE, "reason_code": "sell_severity3",
            "trigger_rcept_no": "20261231000001"}


def write_log(td, rows):
    with open(os.path.join(td, "intraday-20261231.jsonl"), "w") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")


class LogBoundaryTest(unittest.TestCase):
    def test_broken_intent_id_hold_preserved(self):
        for intent_id in (["x"], " ", None, 123):
            with self.subTest(intent_id=repr(intent_id)):
                row = {**BASE_LOG, "record_type": "order_intent",
                       "order_side": "sell", "order_submitted": True,
                       "order_accepted": None}
                if intent_id is not None:
                    row["intent_id"] = intent_id
                with tempfile.TemporaryDirectory() as td:
                    write_log(td, [row])
                    self.assertEqual(
                        load_reconciliation_trigger_keys(td),
                        {f"sev3:{CODE}:20261231000001"})
                    self.assertEqual(load_sold_trigger_keys(td),
                                     set())

    def test_log_code_and_trigger_key_normalized(self):
        for code in ("A005930", 5930, " 005930 "):
            with self.subTest(code=repr(code)):
                with tempfile.TemporaryDirectory() as td:
                    write_log(td, [{**BASE_LOG, "stock_code": code,
                                    "sold": True}])
                    self.assertEqual(
                        load_sold_trigger_keys(td),
                        {f"sev3:{CODE}:20261231000001"})
        with tempfile.TemporaryDirectory() as td:
            write_log(td, [{**BASE_LOG, "sold": True,
                            "trigger_key": ["x"]}])
            self.assertEqual(load_sold_trigger_keys(td),
                             {f"sev3:{CODE}:20261231000001"})
        with tempfile.TemporaryDirectory() as td:
            write_log(td, [{**BASE_LOG, "sold": True,
                            "trigger_key":
                            "sev3:A005930:20261231000001"}])
            self.assertEqual(load_sold_trigger_keys(td),
                             {f"sev3:{CODE}:20261231000001"})
        # 알 수 없는 형식의 키는 버리고 사유/접수번호로 재계산한다.
        with tempfile.TemporaryDirectory() as td:
            write_log(td, [{**BASE_LOG, "sold": True,
                            "trigger_key": "garbage"}])
            self.assertEqual(load_sold_trigger_keys(td),
                             {f"sev3:{CODE}:20261231000001"})

    def test_broken_code_accepted_or_unknown_aborts(self):
        rows_list = [
            [{**BASE_LOG, "stock_code": ["x"], "sold": True}],
            [{**BASE_LOG, "stock_code": None,
              "record_type": "order_intent", "intent_id": "abc",
              "order_side": "sell", "order_submitted": True,
              "order_accepted": None}],
        ]
        for rows in rows_list:
            with tempfile.TemporaryDirectory() as td:
                write_log(td, rows)
                with self.assertRaises(RuntimeError):
                    load_sold_trigger_keys(td)
                with self.assertRaises(RuntimeError):
                    load_reconciliation_trigger_keys(td)

    def test_broken_intent_log_blocks_emergency_sell(self):
        client = FakeClient()
        with tempfile.TemporaryDirectory() as td:
            write_log(td, [{**BASE_LOG,
                            "record_type": "order_intent",
                            "intent_id": ["x"], "order_side": "sell",
                            "order_submitted": True,
                            "order_accepted": None}])
            records = run_intraday(holdings=[holding()], **kwargs(
                client, log_dir=td, sold_trigger_keys=None,
                purchase_dates=None, scores={CODE: score("safe")},
                disclosures={CODE: disc([sev3()], warning=2)}))
        self.assertEqual(client.orders, [])
        self.assertEqual(records[0]["sell_status"],
                         "reconciliation_required")

class ClaudeReviewTest(unittest.TestCase):
    """클로드 검수 H1·권장·(a)(b)(c) 회귀."""

    def test_error_record_has_reason_for_main_output(self):
        # H1: main()이 r["reason"]을 출력한다. error record에
        # reason이 없으면 보유 조회 실패 등에서 KeyError로 죽는다.
        rec = _error_record(RUN_DATE, "2026-12-31T10:00:00+09:00",
                            "no_sell_holdings_error", "잔고 조회 실패")
        self.assertEqual(rec["reason"], "잔고 조회 실패")
        line = (f"{rec.get('stock_code') or '-'} "
                f"{rec['decision']} {rec['sell_status']} - "
                f"{rec['reason']}")
        self.assertIn("잔고 조회 실패", line)
        # 실제 경로: 보유 조회 실패 기록도 같은 키를 갖는다.
        client = FakeClient(None)
        with tempfile.TemporaryDirectory() as td:
            records = run_intraday(**kwargs(client, log_dir=td))
        self.assertEqual(records[0]["reason"],
                         records[0]["reasons"][0])
        # 계획 깨짐 기록도 같다.
        client = FakeClient()
        records = run_intraday(holdings=[holding()], **kwargs(
            client, plan=[{"stock_code": CODE}]))
        self.assertEqual(records[-1]["reason_code"],
                         "plan_broken_no_buy")
        self.assertEqual(records[-1]["reason"],
                         records[-1]["reasons"][0])

    def test_initial_loader_abort_logs_then_raises(self):
        # 권장: 깨진 코드 접수 기록의 전체 중단은 유지하되
        # log_abort_no_trade 기록을 남긴 뒤 raise한다.
        client = FakeClient()
        with tempfile.TemporaryDirectory() as td:
            write_log(td, [{**BASE_LOG, "stock_code": ["x"],
                            "sold": True}])
            with self.assertRaises(RuntimeError):
                run_intraday(holdings=[holding()], **kwargs(
                    client, log_dir=td, sold_trigger_keys=None))
            with open(os.path.join(
                    td, "intraday-20261231.jsonl")) as f:
                rows = [json.loads(line) for line in f]
        self.assertEqual(client.orders, [])
        abort = [r for r in rows
                 if r.get("reason_code") == "log_abort_no_trade"]
        self.assertEqual(len(abort), 1)
        self.assertEqual(abort[0]["reason"], abort[0]["reasons"][0])
        self.assertFalse(abort[0]["sold"])

    def test_injection_boundary_error_not_logged_as_abort(self):
        # 주입 경계 TypeError/ValueError는 잡지 않고, 중단 기록도
        # 남기지 않는다.
        client = FakeClient()
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises((TypeError, ValueError)):
                run_intraday(holdings=[holding()], **kwargs(
                    client, log_dir=td, sold_trigger_keys=CODE))
            self.assertFalse(os.path.exists(
                os.path.join(td, "intraday-20261231.jsonl")))
        self.assertEqual(client.orders, [])

    def test_plan_stage_holds_failure_preserves_sell_record(self):
        # (a): 계획 단계 보류 조회가 매도 뒤에 실패해도 매도
        # 기록이 보존되고 계획 매수는 fail-closed로 막힌다.
        client = FakeClient()
        original = intraday_check.load_reconciliation_holds
        calls = {"n": 0}

        def flaky(log_dir, run_date, strict=False):
            calls["n"] += 1
            if calls["n"] >= 3:  # 초기·매도 잠금 뒤 계획 단계
                raise RuntimeError("깨진 코드 불명 기록")
            return original(log_dir, run_date, strict=strict)

        intraday_check.load_reconciliation_holds = flaky
        try:
            with tempfile.TemporaryDirectory() as td:
                records = run_intraday(holdings=[holding()], **kwargs(
                    client, log_dir=td, plan=make_plan(),
                    plan_quotes={CODE: {"price": 100000,
                                        "change_pct": -1.0}}))
                with open(os.path.join(
                        td, "intraday-20261231.jsonl")) as f:
                    logged = [json.loads(line) for line in f]
        finally:
            intraday_check.load_reconciliation_holds = original
        self.assertEqual(client.orders, [(CODE, 10, "sell")])
        self.assertEqual(records[-1]["reason_code"],
                         "plan_reconciliation_error_no_buy")
        self.assertEqual(records[-1]["reason"],
                         records[-1]["reasons"][0])
        self.assertTrue(any(r.get("sold") is True for r in logged))
        self.assertTrue(any(
            r.get("reason_code") == "plan_reconciliation_error_no_buy"
            for r in logged))

    def test_normalized_key_collision_drops_input(self):
        # (b) 점수 충돌: 먼저/나중 값 어느 쪽도 쓰지 않는다.
        # critical 신호만으로는 팔지 않고, severity 3 공시가
        # 있으면 그 신호로 판다. 계획 매수는 data_error로 막힌다.
        for scores in ({CODE: score("safe"),
                        "A005930": score()},
                       {CODE: score(),
                        "A005930": score("safe")}):
            client = FakeClient()
            records = run_intraday(holdings=[holding()], **kwargs(
                client, scores=scores))
            self.assertEqual(client.orders, [])
            self.assertIn("충돌", records[0]["data_error"])
        client = FakeClient()
        records = run_intraday(holdings=[holding()], **kwargs(
            client,
            scores={CODE: score("safe"), "A005930": score()},
            disclosures={CODE: disc([sev3()], warning=2)}))
        self.assertEqual(client.orders, [(CODE, 10, "sell")])
        self.assertEqual(records[0]["trigger"], "sell_severity3")

        # 공시 충돌: severity 3을 버리되 critical 매도는 유지.
        client = FakeClient()
        run_intraday(holdings=[holding()], **kwargs(
            client, disclosures={CODE: disc([sev3()], warning=2),
                                 "A005930": disc()}))
        self.assertEqual(client.orders, [(CODE, 10, "sell")])
        client = FakeClient()
        records = run_intraday(holdings=[holding()], **kwargs(
            client, scores={CODE: score("safe")},
            disclosures={CODE: disc([sev3()], warning=2),
                         "A005930": disc()}))
        self.assertEqual(client.orders, [])
        self.assertIn("충돌", records[0]["data_error"])

        # 당일 공시 직접 조회 충돌: 미확인으로 계획 매수 차단.
        client = FakeClient()
        both = {**checked(), **checked(("A005930",))}
        records = run_intraday(holdings=[], **kwargs(
            client, plan=make_plan(), scores={CODE: score("safe")},
            intraday_disclosures=both,
            plan_quotes={CODE: {"price": 100000,
                                "change_pct": -1.0}}))
        self.assertEqual(client.orders, [])
        self.assertTrue(any(r.get("record_type") == "execution"
                            for r in records))

        # 계획 시세 충돌: 조회 실패로 게이트가 막는다.
        client = FakeClient()
        run_intraday(holdings=[], **kwargs(
            client, plan=make_plan(), scores={CODE: score("safe")},
            plan_quotes={CODE: {"price": 100000, "change_pct": -1.0},
                         "A005930": {"price": 100000,
                                     "change_pct": -1.0}}))
        self.assertEqual(client.orders, [])

        # 현재가 충돌: 가격만 버리고 긴급 매도는 유지.
        client = FakeClient()
        records = run_intraday(holdings=[holding()], **kwargs(
            client, prices={CODE: 100000, "A005930": 100000}))
        self.assertEqual(client.orders, [(CODE, 10, "sell")])
        self.assertIsNone(records[0]["current_price"])

        # 매수일 충돌(날짜 다름): 버리고 data_error로 표시.
        client = FakeClient()
        h = holding()
        del h["purchase_date"]
        records = run_intraday(holdings=[h], **kwargs(
            client, purchase_dates={CODE: "2026-12-01",
                                    "A005930": "2026-12-20"}))
        self.assertEqual(client.orders, [(CODE, 10, "sell")])
        self.assertIn("충돌", records[0]["data_error"])

    def test_sev3_rcept_no_dateless_is_oldest(self):
        # (c): 날짜 없는 이벤트가 str(None) 비교로 최신이 되면
        # 안 된다. 순서와 무관하게 날짜 있는 최신 것을 고른다.
        dated = {**sev3("2026-12-30"),
                 "rcept_no": "20261230000001"}
        undated = {**sev3(None), "rcept_no": "20261231000099"}
        for events in ([dated, undated], [undated, dated]):
            self.assertEqual(
                _sev3_rcept_no({"events": events}),
                "20261230000001")
        self.assertEqual(_sev3_rcept_no({"events": [undated]}),
                         "20261231000099")
        newer = {**sev3(RUN_DATE), "rcept_no": "20261231000002"}
        self.assertEqual(
            _sev3_rcept_no({"events": [dated, undated, newer]}),
            "20261231000002")


if __name__ == "__main__":
    unittest.main()
