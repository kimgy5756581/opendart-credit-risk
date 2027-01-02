"""챗지피티 검수(조건부 통과, 높음 3건) 반영 회귀 테스트.

H1 부분 접수 잔량, H2 tradeable_qty 엄격 검증, H3 계획 종목
필수 입력 완전성, M3 load_plan 예외 격리, M2 trigger_key
재계산 우선, M1 strict JSONL 중단. 클로드 재검수 N1(data_error는
urgent가 아니라 WAIT)·N2(로그 append 한 번 쓰기)·낮은 지적
(대조 기록 의도 키 우선) 회귀도 여기 있다. 챗지피티 재검수
H4(부분 접수 종목 단위 보류)·H5(손상 JSONL 계획 매수 중단)·
H6(tradeable 부재/깨짐 구분+daily 캡)·M4(공시 평가 필수
필드)·M5(깨진 event_type) 회귀도 여기 있다. 챗지피티 최종
재검수 H7(부분 접수 보류 출처 분리)·H8(kiwoom_client 원본
보유 수량 손상 소실 방지)과 비문자열 reason_code 방어도
여기 있다. 가짜 클라이언트 기록만 본다. 실제 주문 없음.
"""
import json
import os
import sys
import tempfile
import unittest
from datetime import time
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import daily_run as dr  # noqa: E402
from daily_run import run_daily  # noqa: E402
from execution_window import (build_plan, execute_plan,  # noqa: E402
                              load_unresolved_buy_codes, save_plan)
from kiwoom_client import KiwoomClient  # noqa: E402
import intraday_check  # noqa: E402
from intraday_check import (  # noqa: E402
    load_reconciliation_trigger_keys, load_sold_trigger_keys,
    run_intraday)

RUN_DATE = "2026-12-31"
CODE = "005930"
RCEPT = "20261231000001"


def score(band="critical"):
    return {"band": band,
            "z2": -10.0 if band == "critical" else 5.0,
            "impairment_pct": 150.0 if band == "critical" else 0.0,
            "companies": {"corp_name": "삼성전자"}}


def disc(events=None, warning=0):
    return {"warning": warning, "reason": "t", "events": events or []}


def sev3(event_dt=RUN_DATE):
    return {"event_type": "rehab", "severity": 3,
            "event_dt": event_dt, "rcept_no": RCEPT}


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

    def __init__(self):
        self.orders = []

    def holdings_detail(self):
        return []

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


def write_intraday_log(td, rows, stamp="20261231"):
    path = os.path.join(td, f"intraday-{stamp}.jsonl")
    with open(path, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(r if isinstance(r, str) else json.dumps(r))
            f.write("\n")
    return path


BASE = {"date": RUN_DATE, "run_at": "2026-12-31T10:00:00+09:00",
        "stock_code": CODE}


class PartialAcceptanceTest(unittest.TestCase):
    """H1: 부분 접수는 전량 완료가 아니라 잔량 대조 보류다."""

    def test_partial_acceptance_remainder_held_not_already_sold(self):
        client = FakeClient()
        with tempfile.TemporaryDirectory() as td:
            records = run_intraday(
                holdings=[holding(tradeable_qty=4)],
                **kwargs(client, log_dir=td, sold_trigger_keys=None))
            self.assertEqual(client.orders, [(CODE, 4, "sell")])
            self.assertTrue(records[0]["sold"])
            self.assertIn("부분 접수", records[0]["reason"])
            # 의도·결과 기록에 held_qty/sell_qty가 보존된다.
            with open(os.path.join(td, "intraday-20261231.jsonl"),
                      encoding="utf-8") as f:
                logged = [json.loads(line) for line in f]
            intent = next(r for r in logged
                           if r.get("record_type") == "order_intent")
            outcome = next(r for r in logged if r.get("sold") is True)
            self.assertEqual((intent["held_qty"], intent["sell_qty"]),
                             (10, 4))
            self.assertEqual((outcome["held_qty"], outcome["sell_qty"]),
                             (10, 4))
            key = f"critical:{CODE}:{RUN_DATE}"
            self.assertEqual(load_sold_trigger_keys(td), set())
            self.assertEqual(load_reconciliation_trigger_keys(td),
                             {key})
            self.assertEqual(dr.today_full_sold_codes(td, RUN_DATE),
                             set())
            # 잔량 6주 보유로 다시 실행해도 자동 재주문하지 않고
            # already_sold가 아니라 보류로 기록된다.
            records = run_intraday(
                holdings=[holding(qty=6, tradeable_qty=6)],
                **kwargs(client, log_dir=td, sold_trigger_keys=None))
            self.assertEqual(client.orders, [(CODE, 4, "sell")])
            self.assertEqual(records[0]["sell_status"],
                             "reconciliation_required")
            self.assertEqual(records[0]["sell_qty"], 0)

    def test_partial_sev3_resolution_needs_full_qty_to_release(self):
        key = f"sev3:{CODE}:{RCEPT}"
        rows = [
            {**BASE, "record_type": "order_intent", "intent_id": "i1",
             "order_side": "sell", "order_submitted": True,
             "order_accepted": None, "reason_code": "sell_severity3",
             "trigger_rcept_no": RCEPT, "trigger_key": key,
             "held_qty": 10, "sell_qty": 4},
            {**BASE, "record_type": "intraday", "intent_id": "i1",
             "order_side": "sell", "order_submitted": True,
             "order_accepted": True, "sold": True,
             "reason_code": "sell_severity3",
             "trigger_rcept_no": RCEPT, "trigger_key": key,
             "held_qty": 10, "sell_qty": 4,
             "ledger_stage": "accepted_unconfirmed"},
        ]
        with tempfile.TemporaryDirectory() as td:
            write_intraday_log(td, rows)
            self.assertEqual(load_sold_trigger_keys(td), set())
            self.assertEqual(load_reconciliation_trigger_keys(td),
                             {key})
            self.assertEqual(dr.today_full_sold_codes(td, RUN_DATE),
                             set())
            # 수량 없는 접수 확인 대조로는 잔량 보류가 풀리지 않는다.
            resolution = {**BASE, "record_type": "reconciliation",
                          "reconciliation_resolved": True,
                          "reconciliation_outcome": "accepted",
                          "order_side": "sell", "intent_id": "i1",
                          "trigger_key": key}
            write_intraday_log(td, rows + [resolution])
            self.assertEqual(load_sold_trigger_keys(td), set())
            self.assertEqual(load_reconciliation_trigger_keys(td),
                             {key})
            # 전량 수량을 명시한 대조 기록이면 완료로 전환된다.
            write_intraday_log(td, rows + [
                {**resolution, "held_qty": 10, "sell_qty": 10}])
            self.assertEqual(load_sold_trigger_keys(td), {key})
            self.assertEqual(load_reconciliation_trigger_keys(td),
                             set())
            self.assertEqual(dr.today_full_sold_codes(td, RUN_DATE),
                             {CODE})

    def test_full_and_legacy_no_qty_still_completed(self):
        key = f"sev3:{CODE}:{RCEPT}"
        full = {**BASE, "record_type": "intraday", "sold": True,
                "reason_code": "sell_severity3",
                "trigger_rcept_no": RCEPT, "trigger_key": key,
                "held_qty": 10, "sell_qty": 10}
        legacy = {k: v for k, v in full.items()
                  if k not in ("held_qty", "sell_qty")}
        for row in (full, legacy):
            with self.subTest(row=row):
                with tempfile.TemporaryDirectory() as td:
                    write_intraday_log(td, [row])
                    self.assertEqual(load_sold_trigger_keys(td), {key})
                    self.assertEqual(
                        load_reconciliation_trigger_keys(td), set())
                    self.assertEqual(
                        dr.today_full_sold_codes(td, RUN_DATE), {CODE})

    def test_next_day_daily_sells_remainder(self):
        # 부분 접수 다음 날 daily_run은 잔량을 처리할 수 있다.
        # (오늘 기록만 보는 today_traded와 코드 단위 보류가
        # 부분 접수를 잡지 않기 때문이다.)
        key = f"sev3:{CODE}:{RCEPT}"
        rows = [{**BASE, "record_type": "intraday", "sold": True,
                 "order_side": "sell", "order_submitted": True,
                 "order_accepted": True,
                 "reason_code": "sell_severity3",
                 "trigger_rcept_no": RCEPT, "trigger_key": key,
                 "held_qty": 10, "sell_qty": 4,
                 "reentry_ban_until": "2027-03-31",
                 "ledger_stage": "accepted_unconfirmed"}]
        client = FakeClient()
        with tempfile.TemporaryDirectory() as td:
            write_intraday_log(td, rows)
            run_daily([CODE], scores={CODE: score()}, execute=True,
                      plan_only=True, client=client, log_dir=td,
                      run_date="2027-01-01", shadow=False,
                      holdings=[holding(qty=6, tradeable_qty=6)],
                      disclosure_warnings={},
                      sell_disclosures={CODE: disc()},
                      short_term_results={})
        self.assertEqual(client.orders, [(CODE, 6, "sell")])


class TradeableQtyStrictTest(unittest.TestCase):
    """H2: 깨진 tradeable_qty가 정상 수량으로 둔갑하지 않는다."""

    def test_parse_policy(self):
        cases = [("1,000", 1000), ("4", 4), (4, 4), (4.0, 4),
                 # 문자열 "4.0"은 보유 수량 파서와 달리 깨짐이다
                 # (클라이언트 int 전제, 문서화만).
                 ("4.0", None),
                 ("1,0", None), ("1,,000", None), (2.9, None),
                 ("2.9", None), (True, None), (-3, None),
                 (float("nan"), None), (float("inf"), None),
                 (None, None), ("abc", None), ([4], None)]
        for raw, expected in cases:
            with self.subTest(raw=repr(raw)):
                out = dr._validate_holdings(
                    [holding(tradeable_qty=raw)])
                self.assertEqual(out[0]["tradeable_qty"], expected)
        # 필드 누락은 깨짐(None)과 구분돼 키 자체가 없다.
        h = holding()
        del h["tradeable_qty"]
        self.assertNotIn("tradeable_qty",
                         dr._validate_holdings([h])[0])

    def test_intraday_broken_zero_valid_comma_sells(self):
        client = FakeClient()
        run_intraday(holdings=[holding(tradeable_qty="1,000")],
                     **kwargs(client))
        self.assertEqual(client.orders, [(CODE, 10, "sell")])
        for tq in ("1,0", "1,,000", 2.9):
            with self.subTest(tradeable_qty=repr(tq)):
                client = FakeClient()
                records = run_intraday(
                    holdings=[holding(tradeable_qty=tq)],
                    **kwargs(client))
                self.assertEqual(client.orders, [])
                self.assertEqual(records[0]["sell_status"],
                                 "no_tradeable_qty")
                self.assertEqual(records[0]["sell_qty"], 0)

    def test_daily_broken_no_full_fallback_missing_sells(self):
        for tq, expected_orders, expected_status in (
                ("1,0", [], "no_tradeable_qty"),
                (2.9, [], "no_tradeable_qty"),
                ("1,000", [(CODE, 10, "sell")], None)):
            with self.subTest(tradeable_qty=repr(tq)):
                client = FakeClient()
                with tempfile.TemporaryDirectory() as td:
                    records = run_daily(
                        [CODE], scores={CODE: score()}, execute=True,
                        plan_only=True, client=client, log_dir=td,
                        run_date=RUN_DATE, shadow=False,
                        holdings=[holding(tradeable_qty=tq)],
                        disclosure_warnings={},
                        sell_disclosures={CODE: disc()},
                        short_term_results={})
                self.assertEqual(client.orders, expected_orders)
                sell = next(r for r in records
                            if r.get("record_type") == "sell")
                if expected_status:
                    self.assertEqual(sell["sell_status"],
                                     expected_status)
                    self.assertEqual(sell["sell_qty"], 0)
        # 필드 자체가 없으면 기존 계약대로 전량 매도한다.
        client = FakeClient()
        h = holding()
        del h["tradeable_qty"]
        with tempfile.TemporaryDirectory() as td:
            run_daily([CODE], scores={CODE: score()}, execute=True,
                      plan_only=True, client=client, log_dir=td,
                      run_date=RUN_DATE, shadow=False, holdings=[h],
                      disclosure_warnings={},
                      sell_disclosures={CODE: disc()},
                      short_term_results={})
        self.assertEqual(client.orders, [(CODE, 10, "sell")])


class PlanInputCompletenessTest(unittest.TestCase):
    """H3+N1: 계획 종목 점수·공시 누락은 urgent가 아니라 WAIT다.

    data_error를 urgent_blocks에 넣으면 일시 오류가 그날 계획을
    영구 SKIP으로 확정한다(클로드 재검수 N1). 차단은 시세를
    비워 WAIT로 대기시키고, 15:00 이후면 SKIP으로 만료된다.
    """

    def _plan_run(self, **kw):
        client = FakeClient()
        records = run_intraday(holdings=[], **kwargs(
            client, plan=make_plan(),
            plan_quotes={CODE: {"price": 100000,
                                "change_pct": -1.0}}, **kw))
        execution = [r for r in records
                     if r.get("record_type") == "execution"]
        return client, execution

    def _assert_wait(self, execution):
        self.assertTrue(execution)
        self.assertEqual(execution[0]["action"], "WAIT")
        self.assertEqual(execution[0]["reason_code"],
                         "quote_unavailable")
        self.assertEqual(execution[0]["order_status"], "waiting")
        self.assertIsNone(execution[0].get("urgent_block_reason"))

    def test_missing_score_and_disclosure_blocks_buy(self):
        # 점수 {} + 공시 {} + 당일 checked + 정상 시세.
        client, execution = self._plan_run(scores={}, disclosures={})
        self.assertEqual(client.orders, [])
        self._assert_wait(execution)

    def test_each_missing_input_blocks_buy(self):
        cases = [
            dict(scores={CODE: score("safe")}, disclosures={}),
            dict(scores={}, disclosures={CODE: disc()}),
            dict(scores={CODE: score("unknown")},
                 disclosures={CODE: disc()}),
            dict(scores={CODE: score("stale")},
                 disclosures={CODE: disc()}),
            dict(scores={CODE: {"band": None}},
                 disclosures={CODE: disc()}),
            dict(scores={CODE: score("SAFE")},
                 disclosures={CODE: disc()}),
        ]
        for kw in cases:
            with self.subTest(kw=kw):
                client, execution = self._plan_run(**kw)
                self.assertEqual(client.orders, [])
                self._assert_wait(execution)

    def test_complete_inputs_buy_control(self):
        client, execution = self._plan_run(
            scores={CODE: score("safe")}, disclosures={CODE: disc()})
        self.assertEqual([o[2] for o in client.orders], ["buy"])
        self.assertTrue(execution)

    def test_data_error_waits_not_urgent_block(self):
        client, execution = self._plan_run(
            scores={CODE: score("safe")},
            disclosures={CODE: disc(events=["x"])})
        self.assertEqual(client.orders, [])
        self._assert_wait(execution)

    def test_transient_missing_input_recovers_next_run(self):
        # N1 핵심: 일시 누락 WAIT 뒤 입력이 회복되면 같은 계획이
        # 다시 판정돼 매수된다. urgent SKIP이면 영구 소멸했다.
        plan = make_plan()
        client = FakeClient()
        records = run_intraday(holdings=[], **kwargs(
            client, plan=plan, scores={}, disclosures={},
            plan_quotes={CODE: {"price": 100000,
                                "change_pct": -1.0}}))
        execution = [r for r in records
                     if r.get("record_type") == "execution"]
        self._assert_wait(execution)
        self.assertEqual(plan["items"][0]["status"], "pending")
        records = run_intraday(holdings=[], **kwargs(
            client, plan=plan, scores={CODE: score("safe")},
            disclosures={CODE: disc()},
            plan_quotes={CODE: {"price": 100000,
                                "change_pct": -1.0}}))
        self.assertEqual([o[2] for o in client.orders], ["buy"])

    def test_first_run_after_force_time_skips(self):
        # 15:00 이후 첫 실행이면 WAIT로 남지 않고 SKIP 만료된다.
        # 15:00~15:20은 quote_unavailable_at_force, 15:20 초과는
        # window_expired(execution_window 판정 순서).
        for now, reason_code in (
                (time(15, 0), "quote_unavailable_at_force"),
                (time(15, 10), "quote_unavailable_at_force"),
                (time(15, 30), "window_expired")):
            with self.subTest(now=now):
                client, execution = self._plan_run(
                    scores={}, disclosures={}, now_time=now)
                self.assertEqual(client.orders, [])
                self.assertEqual(execution[0]["action"], "SKIP")
                self.assertEqual(execution[0]["reason_code"],
                                 reason_code)
                self.assertIsNone(
                    execution[0].get("urgent_block_reason"))

    def test_emergency_sell_independent_of_plan_completeness(self):
        client = FakeClient()
        records = run_intraday(
            holdings=[holding()],
            **kwargs(client, plan=make_plan(), scores={},
                     disclosures={CODE: disc([sev3()], warning=2)},
                     plan_quotes={CODE: {"price": 100000,
                                         "change_pct": -1.0}}))
        self.assertEqual(client.orders, [(CODE, 10, "sell")])
        execution = [r for r in records
                     if r.get("record_type") == "execution"]
        self.assertTrue(execution)
        # urgent는 새 sev3 공시 사유로 남는다. 점수 누락(data_error)이
        # urgent 사유를 덮지 않는다(N1).
        self.assertIn("새 공시",
                      execution[0].get("urgent_block_reason") or "")
        self.assertEqual(execution[0]["reason_code"], "urgent_block")


class LoadPlanIsolationTest(unittest.TestCase):
    """M3: load_plan 예외가 긴급 매도를 막지 않는다."""

    def test_load_plan_exception_blocks_buy_keeps_sell(self):
        original = intraday_check.load_plan

        def boom(log_dir, run_date):
            raise RecursionError("깊게 중첩된 계획 JSON")

        intraday_check.load_plan = boom
        try:
            client = FakeClient()
            records = run_intraday(
                holdings=[holding()], **kwargs(client, plan=None))
        finally:
            intraday_check.load_plan = original
        self.assertEqual(client.orders, [(CODE, 10, "sell")])
        self.assertEqual(records[-1]["reason_code"],
                         "plan_broken_no_buy")
        self.assertIn("계획 파일 읽기 실패", records[-1]["reason"])


class TriggerKeyRecomputeTest(unittest.TestCase):
    """M2: 저장 키와 재계산 키가 다르면 재계산 키를 쓴다."""

    def test_stored_key_mismatch_recomputed(self):
        rows = [
            # 접수번호 불일치
            {**BASE, "record_type": "intraday", "sold": True,
             "reason_code": "sell_severity3",
             "trigger_rcept_no": RCEPT,
             "trigger_key": f"sev3:{CODE}:19990101000001",
             "held_qty": 10, "sell_qty": 10},
        ]
        with tempfile.TemporaryDirectory() as td:
            write_intraday_log(td, rows)
            self.assertEqual(load_sold_trigger_keys(td),
                             {f"sev3:{CODE}:{RCEPT}"})
        # critical 날짜 불일치
        rows = [{**BASE, "record_type": "intraday", "sold": True,
                 "reason_code": "sell_critical",
                 "trigger_key": f"critical:{CODE}:2026-12-01",
                 "held_qty": 10, "sell_qty": 10}]
        with tempfile.TemporaryDirectory() as td:
            write_intraday_log(td, rows)
            self.assertEqual(load_sold_trigger_keys(td),
                             {f"critical:{CODE}:{RUN_DATE}"})
        # 종목 불일치
        rows = [{**BASE, "record_type": "intraday", "sold": True,
                 "reason_code": "sell_severity3",
                 "trigger_rcept_no": RCEPT,
                 "trigger_key": f"sev3:000660:{RCEPT}",
                 "held_qty": 10, "sell_qty": 10}]
        with tempfile.TemporaryDirectory() as td:
            write_intraday_log(td, rows)
            self.assertEqual(load_sold_trigger_keys(td),
                             {f"sev3:{CODE}:{RCEPT}"})

    def test_imprecise_recompute_keeps_stored_key(self):
        # 접수번호가 기록에 없으면 날짜 폴백보다 저장 키가 정확하다.
        rows = [{**BASE, "record_type": "intraday", "sold": True,
                 "reason_code": "sell_severity3",
                 "trigger_key": f"sev3:{CODE}:{RCEPT}",
                 "held_qty": 10, "sell_qty": 10}]
        with tempfile.TemporaryDirectory() as td:
            write_intraday_log(td, rows)
            self.assertEqual(load_sold_trigger_keys(td),
                             {f"sev3:{CODE}:{RCEPT}"})

    def test_reconciliation_prefers_intent_key(self):
        # 클로드 재검수 낮은 지적: 다음 날 대조 기록을 그 날짜로
        # 재계산하면 critical 날짜 키가 의도 키와 어긋나 보류
        # 해제가 빗나가고 완료 키도 엉뚱한 날짜로 남는다.
        key = f"critical:{CODE}:{RUN_DATE}"
        rows = [
            {**BASE, "record_type": "order_intent", "intent_id": "i1",
             "order_side": "sell", "order_submitted": True,
             "order_accepted": None, "reason_code": "sell_critical",
             "trigger_key": key, "held_qty": 10, "sell_qty": 10},
            # 불명 결과: 보류 키가 생긴다.
            {**BASE, "record_type": "intraday", "intent_id": "i2",
             "order_side": "sell", "order_submitted": True,
             "order_accepted": None,
             "reason_code": "sell_critical", "trigger_key": key,
             "held_qty": 10, "sell_qty": 10,
             "ledger_stage": "unknown"},
            # 다음 날 대조 기록: 날짜·trigger_key가 대조일 기준이다.
            {"date": "2027-01-01",
             "run_at": "2027-01-01T09:00:00+09:00",
             "stock_code": CODE, "record_type": "reconciliation",
             "reconciliation_resolved": True,
             "reconciliation_outcome": "accepted",
             "order_side": "sell", "intent_id": "i1",
             "reason_code": "sell_critical",
             "trigger_key": f"critical:{CODE}:2027-01-01",
             "held_qty": 10, "sell_qty": 10},
        ]
        with tempfile.TemporaryDirectory() as td:
            write_intraday_log(td, rows)
            self.assertEqual(load_sold_trigger_keys(td), {key})
            self.assertEqual(load_reconciliation_trigger_keys(td),
                             set())


class AppendLogSingleWriteTest(unittest.TestCase):
    """N2: 실행 끝 로그 append는 payload 한 번 쓰기다."""

    def test_intraday_append_log_one_os_write(self):
        records = [{"record_type": "intraday", "stock_code": CODE,
                    "reason": "가"},
                   {"record_type": "intraday", "stock_code": CODE,
                    "outcome_persisted": True, "reason": "이미 기록"},
                   {"record_type": "execution", "stock_code": CODE,
                    "reason": "나"}]
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(os, "write",
                                   wraps=os.write) as write:
                intraday_check._append_log(td, RUN_DATE, records)
            # Windows에서는 잠금 파일 첫 바이트 쓰기(os.write
            # 1바이트)가 섞일 수 있어 payload 쓰기만 센다.
            payloads = [c[0][1] for c in write.call_args_list
                        if len(c[0][1]) > 1]
            self.assertEqual(len(payloads), 1)
            payload = payloads[0].decode("utf-8")
            lines = [json.loads(line)
                     for line in payload.splitlines()]
            self.assertEqual([r["reason"] for r in lines], ["가", "나"])
            with open(os.path.join(td, "intraday-20261231.jsonl"),
                      encoding="utf-8") as f:
                self.assertEqual(f.read(), payload)

    def test_daily_append_helper_one_os_write(self):
        # daily_run 최종 decisions append도 같은 패턴이라 같은
        # 헬퍼를 쓴다. 의도·결과 기록(append_order_intent)도
        # 같은 log_append_lock 안에서 쓴다.
        records = [{"record_type": "decision", "n": 1},
                   {"record_type": "decision", "n": 2,
                    "outcome_persisted": True},
                   {"record_type": "decision", "n": 3}]
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "decisions-20261231.jsonl")
            with mock.patch.object(os, "write",
                                   wraps=os.write) as write:
                dr._append_jsonl_records(path, records)
            payloads = [c[0][1] for c in write.call_args_list
                        if len(c[0][1]) > 1]
            self.assertEqual(len(payloads), 1)
            with open(path, encoding="utf-8") as f:
                lines = [json.loads(line) for line in f]
            self.assertEqual([r["n"] for r in lines], [1, 3])


class StrictJsonlTest(unittest.TestCase):
    """M1: strict 재확인에서는 깨진 JSONL 행을 건너뛰지 않는다."""

    def _sold_row(self):
        return {**BASE, "record_type": "intraday", "sold": True,
                "reason_code": "sell_critical",
                "held_qty": 10, "sell_qty": 10}

    def test_strict_loaders_raise_on_broken_line(self):
        for bad in ("{깨진 json", "[1,2]", '"문자열"'):
            with self.subTest(bad=bad):
                with tempfile.TemporaryDirectory() as td:
                    write_intraday_log(td, [self._sold_row(), bad])
                    # 비strict 초기 로드는 기존대로 건너뛴다.
                    self.assertEqual(
                        load_sold_trigger_keys(td),
                        {f"critical:{CODE}:{RUN_DATE}"})
                    with self.assertRaises(RuntimeError):
                        load_sold_trigger_keys(td, strict=True)
                    with self.assertRaises(RuntimeError):
                        load_reconciliation_trigger_keys(td, strict=True)
                    with self.assertRaises(RuntimeError):
                        dr.today_full_sold_codes(td, RUN_DATE,
                                                 strict=True)
                    with self.assertRaises(RuntimeError):
                        dr.today_traded_codes(td, RUN_DATE, strict=True)
                    with self.assertRaises(RuntimeError):
                        dr.load_reconciliation_holds(td, RUN_DATE,
                                                     strict=True)

    def test_strict_empty_line_ok(self):
        with tempfile.TemporaryDirectory() as td:
            write_intraday_log(td, [self._sold_row(), ""])
            self.assertEqual(load_sold_trigger_keys(td, strict=True),
                             {f"critical:{CODE}:{RUN_DATE}"})

    def test_strict_lock_recheck_holds_order(self):
        client = FakeClient()
        with tempfile.TemporaryDirectory() as td:
            write_intraday_log(td, ["{깨진 json"])
            records = run_intraday(
                holdings=[holding()],
                **kwargs(client, log_dir=td, sold_trigger_keys=None))
        self.assertEqual(client.orders, [])
        self.assertEqual(records[0]["sell_status"], "log_unreadable")


class PartialUrgentCodeHoldTest(unittest.TestCase):
    """H4: 당일 부분 접수된 긴급 전량 매도는 종목 단위 보류다.

    트리거 키만 보면 다른 접수번호·critical↔severity 3 전환에서
    잔량+미체결을 넘는 중복 매도가 나간다.
    """

    def _first_partial(self, client, td, **kw):
        records = run_intraday(
            holdings=[holding(tradeable_qty=4)],
            **kwargs(client, log_dir=td, sold_trigger_keys=None,
                     **kw))
        self.assertEqual(client.orders, [(CODE, 4, "sell")])
        self.assertTrue(records[0]["sold"])

    def _second(self, client, td, **kw):
        # 보유 10/가능 10으로 돌아온 상태에서도 추가 주문 없음.
        records = run_intraday(
            holdings=[holding(qty=10, tradeable_qty=10)],
            **kwargs(client, log_dir=td, sold_trigger_keys=None,
                     **kw))
        self.assertEqual(client.orders, [(CODE, 4, "sell")])
        self.assertEqual(records[0]["sell_status"],
                         "reconciliation_required")
        self.assertEqual(records[0]["sell_qty"], 0)

    def test_different_rcept_no_blocked(self):
        client = FakeClient()
        with tempfile.TemporaryDirectory() as td:
            self._first_partial(
                client, td, scores={CODE: score("safe")},
                disclosures={CODE: disc([sev3()], warning=2)})
            _buy, sell_hold = dr.load_reconciliation_holds(
                td, RUN_DATE)
            self.assertEqual(sell_hold, {CODE})
            new_sev3 = {**sev3(), "rcept_no": "20261231000002"}
            self._second(
                client, td, scores={CODE: score("safe")},
                disclosures={CODE: disc([new_sev3], warning=2)})

    def test_critical_to_sev3_blocked(self):
        client = FakeClient()
        with tempfile.TemporaryDirectory() as td:
            self._first_partial(client, td)  # critical 부분 접수
            self._second(
                client, td, scores={CODE: score("safe")},
                disclosures={CODE: disc([sev3()], warning=2)})

    def test_sev3_to_critical_blocked(self):
        client = FakeClient()
        with tempfile.TemporaryDirectory() as td:
            self._first_partial(
                client, td, scores={CODE: score("safe")},
                disclosures={CODE: disc([sev3()], warning=2)})
            self._second(client, td)  # critical 전환

    def test_lock_recheck_applies_code_hold(self):
        # 초기 로드에서 보류를 못 봤더라도 잠금 안 재확인
        # (load_reconciliation_holds strict)이 막는다.
        client = FakeClient()
        with tempfile.TemporaryDirectory() as td:
            self._first_partial(client, td)
            original = intraday_check.load_reconciliation_holds
            calls = {"n": 0}

            def flaky(log_dir, run_date, strict=False):
                calls["n"] += 1
                if calls["n"] == 1:
                    return set(), set()  # 초기 로드만 비어 있음
                return original(log_dir, run_date, strict=strict)

            with mock.patch.object(
                    intraday_check, "load_reconciliation_holds",
                    side_effect=flaky):
                records = run_intraday(
                    holdings=[holding(qty=10, tradeable_qty=10)],
                    **kwargs(client, log_dir=td,
                             sold_trigger_keys=None))
            self.assertEqual(client.orders, [(CODE, 4, "sell")])
            self.assertEqual(records[0]["sell_status"],
                             "reconciliation_required")

    def test_general_partial_reduce_not_held(self):
        # 일반 부분 축소 매도는 종목 단위 보류 대상이 아니다.
        rows = [{**BASE, "record_type": "sell", "sold": True,
                 "order_side": "sell", "order_submitted": True,
                 "order_accepted": True,
                 "reason_code": "reduce_warning2",
                 "held_qty": 10, "sell_qty": 4,
                 "ledger_stage": "accepted_unconfirmed"}]
        client = FakeClient()
        with tempfile.TemporaryDirectory() as td:
            write_intraday_log(td, rows)
            _buy, sell_hold = dr.load_reconciliation_holds(
                td, RUN_DATE)
            self.assertEqual(sell_hold, set())
            records = run_intraday(
                holdings=[holding(qty=6, tradeable_qty=6)],
                **kwargs(client, log_dir=td, sold_trigger_keys=None))
        self.assertEqual(client.orders, [(CODE, 6, "sell")])
        self.assertTrue(records[0]["sold"])

    def test_full_reconciliation_releases_code_hold(self):
        # 전량 대조 기록은 완료 전환이라 종목 보류도 풀린다.
        # 부분 접수 확인 대조는 풀지 않는다.
        key = f"sev3:{CODE}:{RCEPT}"
        rows = [
            {**BASE, "record_type": "order_intent", "intent_id": "i1",
             "order_side": "sell", "order_submitted": True,
             "order_accepted": None, "reason_code": "sell_severity3",
             "trigger_rcept_no": RCEPT, "trigger_key": key,
             "held_qty": 10, "sell_qty": 4},
            {**BASE, "record_type": "intraday", "intent_id": "i1",
             "order_side": "sell", "order_submitted": True,
             "order_accepted": True, "sold": True,
             "reason_code": "sell_severity3",
             "trigger_rcept_no": RCEPT, "trigger_key": key,
             "held_qty": 10, "sell_qty": 4,
             "ledger_stage": "accepted_unconfirmed"},
        ]
        resolution = {**BASE, "record_type": "reconciliation",
                      "reconciliation_resolved": True,
                      "reconciliation_outcome": "accepted",
                      "order_side": "sell", "intent_id": "i1",
                      "trigger_key": key}
        with tempfile.TemporaryDirectory() as td:
            write_intraday_log(td, rows)
            self.assertEqual(
                dr.load_reconciliation_holds(td, RUN_DATE)[1],
                {CODE})
            write_intraday_log(td, rows + [
                {**resolution, "held_qty": 10, "sell_qty": 4}])
            self.assertEqual(
                dr.load_reconciliation_holds(td, RUN_DATE)[1],
                {CODE})
            write_intraday_log(td, rows + [
                {**resolution, "held_qty": 10, "sell_qty": 10}])
            self.assertEqual(
                dr.load_reconciliation_holds(td, RUN_DATE)[1],
                set())


class CorruptedJsonlPlanBuyTest(unittest.TestCase):
    """H5: 손상 JSONL이 있어도 계획 매수가 나가지 않는다."""

    def _plan_kwargs(self, client, td, plan):
        return kwargs(
            client, log_dir=td, sold_trigger_keys=None, plan=plan,
            scores={CODE: score("safe")},
            disclosures={CODE: disc()},
            plan_quotes={CODE: {"price": 100000,
                                "change_pct": -1.0}})

    def test_corrupted_jsonl_blocks_plan_buy(self):
        client = FakeClient()
        plan = make_plan()
        with tempfile.TemporaryDirectory() as td:
            save_plan(td, plan)
            write_intraday_log(td, ["{깨진 json"])
            records = run_intraday(
                holdings=[], **self._plan_kwargs(client, td, plan))
            self.assertEqual(client.orders, [])
            errors = [r for r in records
                      if r.get("reason_code")
                      == "plan_reconciliation_error_no_buy"]
            self.assertTrue(errors)
            # 영구 SKIP이 아니다: 계획 항목은 pending으로 남는다.
            self.assertEqual(plan["items"][0]["status"], "pending")

    def test_corruption_just_before_lock_blocks_buy_wait(self):
        # 계획 단계 strict 검사를 통과한 뒤 잠금 직전에 손상이
        # 생겨도 잠금 안 load_unresolved_buy_codes가 WAIT로 막는다.
        client = FakeClient()
        plan = make_plan()
        with tempfile.TemporaryDirectory() as td:
            save_plan(td, plan)
            original = intraday_check.execute_plan

            def corrupt_then_execute(*args, **kw):
                write_intraday_log(td, ["{깨진 json"])
                return original(*args, **kw)

            with mock.patch.object(
                    intraday_check, "execute_plan",
                    side_effect=corrupt_then_execute):
                records = run_intraday(
                    holdings=[],
                    **self._plan_kwargs(client, td, plan))
            self.assertEqual(client.orders, [])
            execution = [r for r in records
                         if r.get("record_type") == "execution"]
            self.assertTrue(execution)
            self.assertEqual(execution[0]["action"], "WAIT")
            self.assertEqual(execution[0]["reason_code"],
                             "log_unreadable_halt")
            self.assertEqual(plan["items"][0]["status"], "pending")

    def test_load_unresolved_corrupted_and_read_failure(self):
        with tempfile.TemporaryDirectory() as td:
            write_intraday_log(td, [""])
            self.assertEqual(load_unresolved_buy_codes(td), set())
            for bad in ("{깨진 json", "[1,2]", '"문자열"'):
                with self.subTest(bad=bad):
                    write_intraday_log(td, [bad])
                    self.assertEqual(
                        load_unresolved_buy_codes(td),
                        {"__log_unreadable__"})
        with tempfile.TemporaryDirectory() as td:
            # 읽기 실패(폴더를 파일처럼 둔 경우)도 중단 표시다.
            os.mkdir(os.path.join(td, "decisions-20261231.jsonl"))
            self.assertEqual(load_unresolved_buy_codes(td),
                             {"__log_unreadable__"})

    def test_execute_plan_direct_corrupted_wait(self):
        client = FakeClient()
        plan = make_plan()
        with tempfile.TemporaryDirectory() as td:
            save_plan(td, plan)
            write_intraday_log(td, ["{깨진 json"])
            from datetime import time as _time
            records = execute_plan(
                plan, _time(10, 30),
                quotes={CODE: {"price": 100000, "change_pct": -1.0}},
                execute=True, client=client, run_date=RUN_DATE,
                log_dir=td)
        self.assertEqual(client.orders, [])
        self.assertEqual(records[0]["action"], "WAIT")
        self.assertEqual(records[0]["reason_code"],
                         "log_unreadable_halt")
        self.assertEqual(plan["items"][0]["status"], "pending")


class TradeableClientAndDailyCapTest(unittest.TestCase):
    """H6: 클라이언트 부재/깨짐 구분 + daily 유효값 캡."""

    def _client_with_row(self, row):
        client = KiwoomClient.__new__(KiwoomClient)
        client.token = "t"
        client._post = lambda path, body, api_id: {
            "return_code": "0",
            "acnt_evlt_remn_indv_tot": [row]}
        return client

    def _row(self, **kw):
        row = {"stk_cd": "A005930", "stk_nm": "삼성전자",
               "rmnd_qty": "10", "pur_pric": "90000",
               "evlt_amt": "1000000", "prft_rt": "1.0"}
        row.update(kw)
        return row

    def test_client_absent_empty_omitted_broken_none(self):
        # 키 부재/빈 값은 모름이라 필드 자체가 없다.
        for row in (self._row(), self._row(trde_able_qty=""),
                    self._row(trde_able_qty="  "),
                    self._row(trde_able_qty=None)):
            with self.subTest(row=row):
                out = self._client_with_row(row).holdings_detail()
                self.assertNotIn("tradeable_qty", out[0])
        # 정상 값은 int, 깨진 값은 None(깨짐 표시)이다.
        cases = [("4", 4), ("1,000", 1000), (4, 4), (0, 0),
                 ("0", 0), (4.0, 4),
                 ("1,0", None), (2.9, None), ("2.9", None),
                 ("abc", None), (-3, None), (True, None),
                 (float("nan"), None), ([4], None)]
        for raw, expected in cases:
            with self.subTest(raw=repr(raw)):
                out = self._client_with_row(
                    self._row(trde_able_qty=raw)).holdings_detail()
                self.assertEqual(out[0]["tradeable_qty"], expected)

    def test_daily_valid_tradeable_caps(self):
        cases = [(0, [], "no_tradeable_qty", 0),
                 (4, [(CODE, 4, "sell")], None, 4),
                 (10, [(CODE, 10, "sell")], None, 10)]
        for tq, expected_orders, expected_status, expected_qty \
                in cases:
            with self.subTest(tradeable_qty=tq):
                client = FakeClient()
                with tempfile.TemporaryDirectory() as td:
                    records = run_daily(
                        [CODE], scores={CODE: score()}, execute=True,
                        plan_only=True, client=client, log_dir=td,
                        run_date=RUN_DATE, shadow=False,
                        holdings=[holding(tradeable_qty=tq)],
                        disclosure_warnings={},
                        sell_disclosures={CODE: disc()},
                        short_term_results={})
                    if tq == 4:
                        # 부분 접수는 당일 종목 단위 보류가 된다(H4).
                        self.assertEqual(
                            dr.load_reconciliation_holds(
                                td, RUN_DATE)[1], {CODE})
                self.assertEqual(client.orders, expected_orders)
                sell = next(r for r in records
                            if r.get("record_type") == "sell")
                self.assertEqual(sell["sell_qty"], expected_qty)
                if expected_status:
                    self.assertEqual(sell["sell_status"],
                                     expected_status)


class DisclosureCompletenessTest(unittest.TestCase):
    """M4/M5: 빈 공시 평가·깨진 event_type 경계."""

    def _plan_run(self, disclosures):
        client = FakeClient()
        records = run_intraday(holdings=[], **kwargs(
            client, plan=make_plan(), scores={CODE: score("safe")},
            disclosures=disclosures,
            plan_quotes={CODE: {"price": 100000,
                                "change_pct": -1.0}}))
        execution = [r for r in records
                     if r.get("record_type") == "execution"]
        return client, execution

    def test_empty_or_incomplete_disclosure_waits(self):
        cases = [{CODE: {}},
                 {CODE: {"events": []}},
                 {CODE: {"warning": 0}},
                 {CODE: {"warning": "x", "events": []}},
                 {CODE: {"warning": 5, "events": []}},
                 {CODE: {"warning": 0, "events": "x"}},
                 {CODE: {"warning": 0, "events": [],
                         "rule_warning": "x"}}]
        for disclosures in cases:
            with self.subTest(disclosures=disclosures):
                client, execution = self._plan_run(disclosures)
                self.assertEqual(client.orders, [])
                self.assertTrue(execution)
                self.assertEqual(execution[0]["action"], "WAIT")
                self.assertEqual(execution[0]["reason_code"],
                                 "quote_unavailable")
                self.assertIsNone(
                    execution[0].get("urgent_block_reason"))

    def test_sev3_sell_kept_despite_missing_warning(self):
        client = FakeClient()
        records = run_intraday(
            holdings=[holding()],
            **kwargs(client, scores={CODE: score("safe")},
                     disclosures={CODE: {"events": [sev3()]}}))
        self.assertEqual(client.orders, [(CODE, 10, "sell")])
        self.assertTrue(records[0]["sold"])

    def test_broken_event_type_sanitized_sev3_kept(self):
        events, broken = intraday_check._clean_events(
            [{**sev3(), "event_type": ["rehab"]}])
        self.assertTrue(broken)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["event_type"], "unknown")
        self.assertEqual(events[0]["severity"], 3)
        _out, errors = intraday_check._clean_disclosures(
            {CODE: disc([{**sev3(), "event_type": {"x": 1}}],
                        warning=2)}, [CODE])
        self.assertIn(CODE, errors)
        # sell_rules 크래시 없이 severity 3 매도가 나간다.
        client = FakeClient()
        records = run_intraday(
            holdings=[holding()],
            **kwargs(client, scores={CODE: score("safe")},
                     disclosures={CODE: disc(
                         [{**sev3(), "event_type": ["rehab"]}],
                         warning=2)}))
        self.assertEqual(client.orders, [(CODE, 10, "sell")])
        self.assertTrue(records[0]["sold"])


class PartialHoldSourceTest(unittest.TestCase):
    """H7: 부분 접수 보류는 출처가 맞는 대조로만 풀린다.

    ID 있는 부분 접수를 종목 단위 sell_hold에 섞으면 ID 없는
    매도 대조나 다른 ID 대조 한 건이 보류를 해제해 잔량+
    미체결을 넘는 중복 매도가 가능해진다.
    """

    def _rows(self, intent_qty=True):
        key = f"sev3:{CODE}:{RCEPT}"
        intent = {**BASE, "record_type": "order_intent",
                  "intent_id": "i1", "order_side": "sell",
                  "order_submitted": True, "order_accepted": None,
                  "reason_code": "sell_severity3",
                  "trigger_rcept_no": RCEPT, "trigger_key": key}
        if intent_qty:
            intent.update(held_qty=10, sell_qty=4)
        return [intent,
                {**BASE, "record_type": "intraday",
                 "intent_id": "i1", "order_side": "sell",
                 "order_submitted": True, "order_accepted": True,
                 "sold": True, "reason_code": "sell_severity3",
                 "trigger_rcept_no": RCEPT, "trigger_key": key,
                 "held_qty": 10, "sell_qty": 4,
                 "ledger_stage": "accepted_unconfirmed"}]

    def _resolution(self, **kw):
        row = {**BASE, "record_type": "reconciliation",
               "reconciliation_resolved": True,
               "reconciliation_outcome": "accepted",
               "order_side": "sell"}
        row.update(kw)
        return row

    def _sell_hold(self, rows, run_date=RUN_DATE):
        with tempfile.TemporaryDirectory() as td:
            write_intraday_log(td, rows)
            return dr.load_reconciliation_holds(td, run_date)[1]

    def test_idless_full_reconciliation_keeps_partial_hold(self):
        rows = self._rows()
        self.assertEqual(self._sell_hold(rows), {CODE})
        rows.append(self._resolution(held_qty=10, sell_qty=10))
        self.assertEqual(self._sell_hold(rows), {CODE})

    def test_other_id_full_reconciliation_keeps_partial_hold(self):
        rows = self._rows() + [
            {**BASE, "record_type": "order_intent",
             "intent_id": "i2", "order_side": "sell",
             "order_submitted": True, "order_accepted": None,
             "reason_code": "reduce_warning2",
             "held_qty": 10, "sell_qty": 10},
            self._resolution(intent_id="i2",
                             held_qty=10, sell_qty=10)]
        self.assertEqual(self._sell_hold(rows), {CODE})

    def test_same_id_partial_or_unknown_confirmation_keeps_hold(self):
        # 같은 ID 부분 접수 확인은 해제가 아니다. 수량 없는
        # 확인(의도에도 수량이 없어 coverage unknown)도
        # 풀지 않는다.
        rows = self._rows(intent_qty=False)
        partial = self._resolution(intent_id="i1",
                                   held_qty=10, sell_qty=4)
        self.assertEqual(self._sell_hold(rows + [partial]), {CODE})
        unknown = self._resolution(intent_id="i1")
        self.assertEqual(self._sell_hold(rows + [unknown]), {CODE})

    def test_same_id_full_confirmation_or_next_day_releases(self):
        rows = self._rows()
        full = self._resolution(intent_id="i1",
                                held_qty=10, sell_qty=10)
        self.assertEqual(self._sell_hold(rows + [full]), set())
        # 익일 정책: 시도 날짜가 과거면 보류가 아니고 daily가
        # 잔량을 처리한다.
        self.assertEqual(
            self._sell_hold(rows, run_date="2027-01-01"), set())


class PartialUrgentReasonCodeTest(unittest.TestCase):
    """중간: 비문자열 reason_code가 크래시하지 않는다."""

    def test_non_string_reason_code_no_crash(self):
        base = {"order_accepted": True, "held_qty": 10,
                "sell_qty": 4, "date": RUN_DATE}
        for bad in (["sell_critical"], {"x": 1}, 3, None):
            with self.subTest(reason_code=repr(bad)):
                self.assertFalse(dr._is_partial_urgent_sell(
                    {**base, "reason_code": bad}, None, RUN_DATE))
        # 사유가 깨졌어도 trigger_key 접두사로 특정되면
        # 부분 접수 보류 판정은 유지된다(fail-closed).
        self.assertTrue(dr._is_partial_urgent_sell(
            {**base, "reason_code": ["x"],
             "trigger_key": f"sev3:{CODE}:{RCEPT}"},
            None, RUN_DATE))
        # 기록 사유가 깨졌으면 의도 사유를 본다.
        self.assertTrue(dr._is_partial_urgent_sell(
            {**base, "reason_code": ["x"]},
            {"reason_code": "sell_critical"}, RUN_DATE))


class HoldingsDetailQtyTest(unittest.TestCase):
    """H8: 원본 보유 수량 손상이 조용히 사라지지 않는다.

    음수·비정수·잘못된 쉼표·빈 종목코드+양수 수량은 보유
    조회 실패(예외)라 호출자가 매도·계획 매수 양쪽을 막는다.
    정확히 0주만 건너뛰고 유효한 양의 정수만 반환한다.
    """

    def _client_with_rows(self, rows):
        client = KiwoomClient.__new__(KiwoomClient)
        client.token = "t"
        client._post = lambda path, body, api_id: {
            "return_code": "0",
            "acnt_evlt_remn_indv_tot": rows}
        return client

    def _row(self, **kw):
        row = {"stk_cd": "A005930", "stk_nm": "삼성전자",
               "rmnd_qty": "10", "pur_pric": "90000",
               "evlt_amt": "1000000", "prft_rt": "1.0"}
        row.update(kw)
        return row

    def test_broken_qty_or_empty_code_raises(self):
        cases = [self._row(rmnd_qty="-1"),
                 self._row(rmnd_qty=-1),
                 self._row(rmnd_qty="0.9"),
                 self._row(rmnd_qty=0.9),
                 self._row(rmnd_qty="1,0"),
                 self._row(rmnd_qty="1,,000"),
                 self._row(rmnd_qty=True),
                 self._row(rmnd_qty=None),
                 self._row(rmnd_qty=""),
                 self._row(stk_cd="", rmnd_qty="10"),
                 self._row(stk_cd="  ", rmnd_qty=10),
                 self._row(stk_cd=None, rmnd_qty="10"),
                 self._row(stk_cd=["005930"], rmnd_qty="10")]
        # rmnd_qty 키 자체가 없는 행도 손상이다.
        missing = self._row()
        del missing["rmnd_qty"]
        cases.append(missing)
        for row in cases:
            with self.subTest(row=row):
                with self.assertRaises(RuntimeError):
                    self._client_with_rows([row]).holdings_detail()

    def test_exact_zero_skipped_and_valid_qty_returned(self):
        out = self._client_with_rows([
            self._row(stk_cd="A000660", rmnd_qty="0"),
            self._row(stk_cd="", rmnd_qty="0"),
            self._row(rmnd_qty="1,000"),
        ]).holdings_detail()
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["stock_code"], CODE)
        self.assertEqual(out[0]["qty"], 1000)
        # 0주 행이 같은 종목 양수 행을 중복으로 막지 않는다.
        out = self._client_with_rows([
            self._row(rmnd_qty="0"),
            self._row(rmnd_qty="000000000000010"),
        ]).holdings_detail()
        self.assertEqual([h["qty"] for h in out], [10])

    def test_qty_rules_shared_module_equivalence(self):
        # daily_run과 kiwoom_client가 같은 공용 모듈 규칙을
        # 쓴다(역방향 import 없이 동등성 고정).
        import kiwoom_client
        import qty_parse
        self.assertIs(dr._parse_holding_qty,
                      qty_parse.parse_holding_qty)
        self.assertIs(dr._parse_tradeable_qty,
                      qty_parse.parse_tradeable_qty)
        self.assertIs(kiwoom_client.parse_holding_qty,
                      qty_parse.parse_holding_qty)
        self.assertIs(kiwoom_client._parse_tradeable_raw,
                      qty_parse.parse_tradeable_qty)


class LogAppendLockTest(unittest.TestCase):
    """클로드 최종 재검수 운영 확인 4: Windows append 잠금.

    append 한 번 쓰기가 Windows에서 원자적이라는 보장이 없어
    별도 log-append.lock으로 감싼다. order-submit.lock 재사용
    금지(주문 잠금 안 의도 append가 자기 교착).
    """

    def test_append_creates_separate_lock_file(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "decisions-20261231.jsonl")
            dr._append_jsonl_records(path, [{"n": 1}])
            self.assertTrue(os.path.exists(
                os.path.join(td, "log-append.lock")))
            self.assertFalse(os.path.exists(
                os.path.join(td, "order-submit.lock")))

    def test_log_append_lock_excludes_and_is_separate(self):
        from order_ledger import (LogAppendLockUnavailable,
                                  log_append_lock, order_submit_lock)
        with tempfile.TemporaryDirectory() as td:
            with log_append_lock(td, timeout=1.0):
                with self.assertRaises(LogAppendLockUnavailable):
                    with log_append_lock(td, timeout=0.1):
                        pass
                # 주문 잠금은 별도 파일이라 같이 잡을 수 있다.
                with order_submit_lock(td, timeout=0.1):
                    pass
            with log_append_lock(td, timeout=0.1):
                pass

    def test_intent_append_inside_order_lock_no_deadlock(self):
        # 잠금 순서 order_submit -> log_append. 의도 append가
        # 주문 잠금 안에서 log_append_lock를 잡아도 교착 없다.
        from order_ledger import append_order_intent, order_submit_lock
        with tempfile.TemporaryDirectory() as td:
            with order_submit_lock(td, timeout=1.0):
                from order_ledger import intent_fields
                self.assertTrue(append_order_intent(
                    td, "intraday-20261231.jsonl",
                    {"date": "2026-12-31", "stock_code": "005930", "n": 1,
                     **intent_fields("sell", "intent-lock")}))
            with open(os.path.join(td, "intraday-20261231.jsonl"),
                      encoding="utf-8") as f:
                self.assertEqual([json.loads(line)["n"] for line in f],
                                 [1])

    def test_concurrent_append_lines_intact(self):
        import threading
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "intraday-20261231.jsonl")
            errors = []

            def worker(base):
                try:
                    for i in range(20):
                        dr._append_jsonl_records(path, [
                            {"n": base + i * 5 + j, "pad": "x" * 200}
                            for j in range(5)])
                except Exception as e:  # noqa: BLE001
                    errors.append(e)

            threads = [threading.Thread(target=worker,
                                         args=(t * 1000,))
                       for t in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(errors, [])
            with open(path, encoding="utf-8") as f:
                rows = [json.loads(line) for line in f if line.strip()]
            self.assertEqual(len(rows), 8 * 20 * 5)
            self.assertEqual(len({r["n"] for r in rows}), len(rows))


class PreEpochStrictScopeTest(unittest.TestCase):
    """클로드 최종 재검수 낮은 지적: strict 로더 범위 축소.

    계정 초기화(2026-12-30) 이전 날짜 파일의 깨진 행은 현재
    주문을 중단하지 않는다. 초기화 당일·날짜 판정 불가
    파일명은 기존대로 strict다.
    """

    def _write(self, td, name, text):
        with open(os.path.join(td, name), "w", encoding="utf-8") as f:
            f.write(text)

    def test_helper_boundary(self):
        from execution_window import log_file_before_account_epoch
        self.assertTrue(log_file_before_account_epoch(
            "decisions-20261229.jsonl"))
        self.assertTrue(log_file_before_account_epoch(
            "intraday-20261229.jsonl"))
        # 초기화 당일은 시각으로 가려야 해 건너뛰지 않는다.
        self.assertFalse(log_file_before_account_epoch(
            "decisions-20261230.jsonl"))
        self.assertFalse(log_file_before_account_epoch(
            "intraday-20261231.jsonl"))
        # 날짜 판정 불가: 기존대로 strict.
        for name in ("decisions-abc.jsonl",
                     "decisions-20261301.jsonl",
                     "decisions-20261229-backup.jsonl",
                     "intraday-2026129.jsonl",
                     "plan-20261229.json"):
            with self.subTest(name=name):
                self.assertFalse(
                    log_file_before_account_epoch(name))

    def test_pre_epoch_broken_line_no_strict_abort(self):
        sold = {**BASE, "record_type": "intraday", "sold": True,
                "reason_code": "sell_critical",
                "held_qty": 10, "sell_qty": 10}
        with tempfile.TemporaryDirectory() as td:
            self._write(td, "intraday-20261229.jsonl", "{깨진 json\n")
            self._write(td, "decisions-20261229.jsonl", "{깨진 json\n")
            write_intraday_log(td, [sold])
            self.assertEqual(load_sold_trigger_keys(td, strict=True),
                             {f"critical:{CODE}:{RUN_DATE}"})
            self.assertEqual(
                load_reconciliation_trigger_keys(td, strict=True),
                set())
            buy_hold, sell_hold = dr.load_reconciliation_holds(
                td, RUN_DATE, strict=True)
            self.assertEqual((buy_hold, sell_hold), (set(), set()))
            self.assertNotIn("__log_unreadable__",
                             load_unresolved_buy_codes(td))

    def test_epoch_day_and_unparseable_still_strict(self):
        for name in ("intraday-20261230.jsonl",
                     "intraday-abc.jsonl"):
            with self.subTest(name=name):
                with tempfile.TemporaryDirectory() as td:
                    self._write(td, name, "{깨진 json\n")
                    with self.assertRaises(RuntimeError):
                        load_sold_trigger_keys(td, strict=True)
        for name in ("decisions-20261230.jsonl",
                     "decisions-xyz.jsonl"):
            with self.subTest(name=name):
                with tempfile.TemporaryDirectory() as td:
                    self._write(td, name, "{깨진 json\n")
                    with self.assertRaises(RuntimeError):
                        dr.load_reconciliation_holds(
                            td, RUN_DATE, strict=True)
                    self.assertIn("__log_unreadable__",
                                  load_unresolved_buy_codes(td))

    def test_unreadable_gate_skips_pre_epoch(self):
        from order_ledger import unreadable_log_files
        with tempfile.TemporaryDirectory() as td:
            # 디렉터리인 .jsonl은 open에서 OSError다.
            os.makedirs(os.path.join(td, "decisions-20261229.jsonl"))
            os.makedirs(os.path.join(td, "decisions-20261230.jsonl"))
            self.assertEqual(
                unreadable_log_files(td, before_date="2026-12-30"),
                ["decisions-20261230.jsonl"])
            self.assertEqual(len(unreadable_log_files(td)), 2)


class PartialUrgentReasonNarrowTest(unittest.TestCase):
    """클로드 최종 재검수 낮은 지적: trigger_key 폴백 축소.

    문자열 사유가 긴급이 아니면 trigger_key가 sev3:/critical:
    여도 긴급 부분 접수가 아니다. 폴백은 사유 없음/비문자열
    일 때만이다.
    """

    def _partial(self, record, intent=None):
        base = {"order_accepted": True, "held_qty": 10,
                "sell_qty": 4, "date": RUN_DATE}
        return dr._is_partial_urgent_sell(
            {**base, **record}, intent, RUN_DATE)

    def test_string_non_urgent_reason_no_fallback(self):
        for reason in ("reduce_warning", "sell_distress", "hold"):
            with self.subTest(reason=reason):
                self.assertFalse(self._partial({
                    "reason_code": reason,
                    "trigger_key": f"sev3:{CODE}:{RCEPT}"}))
                self.assertFalse(self._partial({
                    "reason_code": reason,
                    "trigger_key": f"critical:{CODE}:{RUN_DATE}"}))

    def test_reason_precedence(self):
        # 기록 사유가 명시됐으면 의도 사유로 뒤집지 않는다.
        self.assertFalse(self._partial(
            {"reason_code": "reduce_warning",
             "trigger_key": f"sev3:{CODE}:{RCEPT}"},
            {"reason_code": "sell_critical"}))
        # 기록 사유가 비문자열이면 의도 문자열 사유가 결정한다.
        self.assertFalse(self._partial(
            {"reason_code": ["x"],
             "trigger_key": f"sev3:{CODE}:{RCEPT}"},
            {"reason_code": "reduce_warning"}))
        self.assertTrue(self._partial(
            {"reason_code": ["x"]},
            {"reason_code": "sell_critical"}))

    def test_absent_or_non_string_reason_fallback_kept(self):
        self.assertTrue(self._partial(
            {"trigger_key": f"sev3:{CODE}:{RCEPT}"}))
        self.assertTrue(self._partial(
            {"reason_code": "",
             "trigger_key": f"critical:{CODE}:{RUN_DATE}"}))
        self.assertTrue(self._partial(
            {"reason_code": ["x"],
             "trigger_key": f"sev3:{CODE}:{RCEPT}"}))
        self.assertFalse(self._partial({}))


class ClaudeV8ReviewTest(unittest.TestCase):
    """클로드 v8 재검수(높음 없음, 중간 2·낮음 2 반영) 회귀.

    중간 1: intraday --execute --date 과거/--log-dir 변경 차단.
    중간 2: 대조 기록 사유가 의도 긴급 사유를 덮지 않음.
    낮음 2: 잘린 마지막 줄 뒤 일괄 append 개행 prefix.
    """

    def test_execute_cli_guard(self):
        from types import SimpleNamespace
        from datetime import date as _date
        today = _date.today().isoformat()
        base = {"execute": True, "log_dir": dr.LOG_DIR,
                "date": None}
        self.assertIsNone(intraday_check.cli_guard_error(
            SimpleNamespace(**base)))
        self.assertIsNone(intraday_check.cli_guard_error(
            SimpleNamespace(**{**base, "date": today})))
        self.assertIsNotNone(intraday_check.cli_guard_error(
            SimpleNamespace(**{**base, "date": "2026-12-29"})))
        self.assertIsNotNone(intraday_check.cli_guard_error(
            SimpleNamespace(**{**base, "log_dir": "/tmp/elsewhere"})))
        # dry-run은 진단용 날짜·폴더 변경 허용.
        self.assertIsNone(intraday_check.cli_guard_error(
            SimpleNamespace(execute=False, log_dir="/tmp/x",
                            date="2026-12-29")))

    def test_execute_prod_dir_past_date_rejected(self):
        class FakeClient:
            mock = True
        with self.assertRaises(RuntimeError):
            run_intraday(holdings=[], scores={}, disclosures={},
                         prices={}, execute=True,
                         client=FakeClient(), log_dir=dr.LOG_DIR,
                         run_date="2026-12-29")

    def test_reconciliation_reason_does_not_override_intent(self):
        record = {
            "record_type": "reconciliation",
            "reconciliation_resolved": True,
            "reconciliation_outcome": "accepted",
            "stock_code": CODE, "order_side": "sell",
            "reason_code": "reduce_warning",
            "held_qty": 10, "sell_qty": 4, "date": RUN_DATE,
            "trigger_key": f"critical:{CODE}:{RUN_DATE}"}
        intent = {"reason_code": "sell_critical",
                  "date": RUN_DATE}
        self.assertTrue(dr._is_partial_urgent_sell(
            record, intent, RUN_DATE))
        # 대조가 아닌 일반 기록은 기존대로 기록 사유가 우선.
        plain = {**record, "record_type": "intraday"}
        del plain["reconciliation_resolved"]
        del plain["reconciliation_outcome"]
        self.assertFalse(dr._is_partial_urgent_sell(
            plain, intent, RUN_DATE))

    def test_append_after_truncated_line_keeps_records_separate(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "intraday-20261231.jsonl")
            with open(path, "w", encoding="utf-8") as f:
                f.write('{"stock_code":"000660","sold":tr')
            dr._append_jsonl_records(path, [{"n": 1}])
            with open(path, encoding="utf-8") as f:
                lines = f.read().splitlines()
            self.assertEqual(len(lines), 2)
            self.assertEqual(json.loads(lines[1]), {"n": 1})
            # 정상 개행 뒤에는 빈 줄을 만들지 않는다.
            dr._append_jsonl_records(path, [{"n": 2}])
            with open(path, encoding="utf-8") as f:
                lines = f.read().splitlines()
            self.assertEqual(len(lines), 3)
            self.assertEqual(json.loads(lines[2]), {"n": 2})

    def test_append_nonempty_file_without_os_pread(self):
        # os.pread는 Unix 전용이라 운영 Windows에 없다(클로드
        # v9 재검수 높음). pread를 지운 상태에서도 비어 있지
        # 않은 파일 append가 동작해야 한다.
        # Windows에는 원래 pread가 없다: 있을 때만 잠시 지우고
        # 반드시 되돌린다(클로드 v10 재검수 낮음).
        saved = getattr(os, "pread", None)
        if saved is not None:
            del os.pread
        try:
            with tempfile.TemporaryDirectory() as td:
                path = os.path.join(td, "intraday-20261231.jsonl")
                with open(path, "w", encoding="utf-8") as f:
                    f.write('{"n": 0}\n')
                dr._append_jsonl_records(path, [{"n": 1}])
                with open(path, encoding="utf-8") as f:
                    rows = [json.loads(line) for line in f]
                self.assertEqual(rows, [{"n": 0}, {"n": 1}])
        finally:
            if saved is not None:
                os.pread = saved


if __name__ == "__main__":
    unittest.main()
