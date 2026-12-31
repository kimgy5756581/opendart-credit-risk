"""daily_run 경계 감사(2027-01-01) 회귀 테스트. 실제 주문 없음."""
import contextlib
import io
import json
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

    def __init__(self, holdings_detail=None, cash=None):
        self.orders = []
        self._hd = [] if holdings_detail is None else holdings_detail
        self._cash = CASH if cash is None else cash

    def holdings_detail(self):
        return self._hd

    def cash_detail(self):
        return self._cash

    def stock_info(self, code):
        return {"cur_prc": "-100000"}

    def order(self, code, qty, price=0, side="buy", dry_run=True):
        self.orders.append((code, qty, side))
        return {"return_code": 0, "return_msg": "ok", "ord_no": "1"}


class HoldingsBoundaryTest(unittest.TestCase):
    def test_none_holdings_detail_aborts(self):
        client = Fake()
        client._hd = None
        with self.assertRaises(RuntimeError):
            run_daily(["005930"], scores=SCORES, execute=True,
                      plan_only=True, client=client, log_dir=None,
                      run_date=DATE, shadow=False)

    def test_duplicate_holdings_abort_no_double_sell(self):
        client = Fake(holdings_detail=[
            {"stock_code": "341170", "qty": 2},
            {"stock_code": "341170", "qty": 2}])
        with self.assertRaises(RuntimeError):
            run_daily(["005930", "341170"], scores=SCORES, execute=True,
                      plan_only=True, client=client, log_dir=None,
                      run_date=DATE, shadow=False)
        self.assertEqual(client.orders, [])

    def test_a_prefix_holding_mandatory_sell(self):
        client = Fake(holdings_detail=[{"stock_code": "A341170", "qty": 2}])
        run_daily(["005930", "341170"], scores=SCORES, execute=True,
                  plan_only=True, client=client, log_dir=None,
                  run_date=DATE, shadow=False,
                  disclosure_warnings={}, short_term_results={})
        self.assertEqual(client.orders, [("341170", 2, "sell")])

    def test_string_inputs_rejected(self):
        with self.assertRaises(TypeError):
            run_daily("005930", scores=SCORES, log_dir=None,
                      run_date=DATE, shadow=False)
        with self.assertRaises(TypeError):
            run_daily(["005930"], scores=SCORES, held_codes="005930",
                      log_dir=None, run_date=DATE, shadow=False)

    def test_duplicate_candidates_single_plan(self):
        records = run_daily(["005930", "005930"], scores=SCORES,
                            execute=True, plan_only=True, client=Fake(),
                            log_dir=None, run_date=DATE, shadow=False)
        decisions = [r for r in records
                     if r.get("record_type") == "decision"]
        self.assertEqual(len(decisions), 1)
        self.assertEqual(decisions[0]["order_status"], "planned")


class FunnelFailureSellTest(unittest.TestCase):
    def _run_with_boom(self, attr):
        client = Fake(holdings_detail=[{"stock_code": "341170", "qty": 2}])
        orig_fetch = dr.fetch_candidate_rows
        orig_scores = dr.fetch_scores
        orig = getattr(dr, attr)
        dr.fetch_candidate_rows = lambda: {"005930": dict(
            SCORES["005930"], stock_code="005930")}
        dr.fetch_scores = lambda codes: SCORES

        def boom(*a, **k):
            raise RuntimeError("boom")
        setattr(dr, attr, boom)
        try:
            records = run_daily(execute=True, plan_only=True, client=client,
                                log_dir=None, run_date=DATE, shadow=False)
        finally:
            dr.fetch_candidate_rows = orig_fetch
            dr.fetch_scores = orig_scores
            setattr(dr, attr, orig)
        return client, records

    def test_collect_failure_still_sells_no_new_buy(self):
        client, records = self._run_with_boom("collect_candidate_inputs")
        self.assertEqual(client.orders, [("341170", 2, "sell")])
        funnel = next(r for r in records
                      if r.get("record_type") == "candidate_funnel")
        self.assertIn("후보 입력 수집 실패", funnel["error"])
        self.assertEqual(funnel["selected"], [])

    def test_build_failure_still_sells(self):
        client, _records = self._run_with_boom("build_candidates")
        self.assertEqual(client.orders, [("341170", 2, "sell")])


class CashAndCapitalTest(unittest.TestCase):
    def test_cash_detail_none_blocks_buy_amount(self):
        client = Fake()
        client._cash = None
        records = run_daily(["005930"], scores=SCORES, execute=True,
                            plan_only=True, client=client, log_dir=None,
                            run_date=DATE, shadow=False)
        dec = next(r for r in records if r.get("record_type") == "decision")
        self.assertEqual(dec["allocatable_cash_krw"], 0)

    def test_nan_capital_rejected(self):
        with self.assertRaises(ValueError):
            run_daily(["005930"], scores=SCORES, capital=float("nan"),
                      log_dir=None, run_date=DATE, shadow=False)

    def test_negative_today_ordered_clamped(self):
        self.assertEqual(
            dr.allocatable_cash(10_000_000, None, -5_000_000), 10_000_000)
        self.assertEqual(dr.allocatable_cash(
            10_000_000, None, 0, injected_cash=float("nan")), 0)


class LogBoundaryTest(unittest.TestCase):
    def _log(self, lines):
        d = tempfile.mkdtemp()
        with open(os.path.join(d, "decisions-20270104.jsonl"), "w",
                  encoding="utf-8") as f:
            for ln in lines:
                f.write(ln + "\n")
        return d

    def test_non_dict_and_broken_intent_lines(self):
        d = self._log([
            "[1,2]",
            json.dumps({"stock_code": "005930", "date": DATE,
                        "record_type": "order_intent",
                        "intent_id": ["x"], "order_side": "sell"}),
        ])
        self.assertEqual(dr.load_position_history(d, DATE), ({}, {}))
        bought, sold = dr.today_traded_codes(d, DATE)
        self.assertEqual((bought, sold), ({"005930"}, {"005930"}))

    def test_int_and_a_prefix_codes_normalized(self):
        d = self._log([json.dumps(
            {"stock_code": 5930, "date": DATE, "record_type": "sell",
             "sold": True})])
        self.assertEqual(dr.today_traded_codes(d, DATE)[1], {"005930"})

    def test_malformed_ordered_amount_counts_as_capital(self):
        d = self._log([json.dumps(
            {"stock_code": "005930", "date": DATE, "ordered": True,
             "order_amount_krw": -5_000_000})])
        self.assertEqual(dr.today_ordered_amount(d, DATE),
                         dr.DEFAULT_CAPITAL)

    def test_nan_quality_ignored(self):
        d = self._log(['{"stock_code":"005930","date":"2027-01-04",'
                       '"quality_score":NaN}'])
        self.assertEqual(dr.load_quality_history(d, DATE), {})


class ClaudeReviewFixTest(unittest.TestCase):
    """클로드 조건부 통과 지적 M1~M4·H1 반영 회귀 테스트."""

    def _log(self, lines, extra_files=None):
        d = tempfile.mkdtemp()
        with open(os.path.join(d, "decisions-20270104.jsonl"), "w",
                  encoding="utf-8") as f:
            for ln in lines:
                f.write(ln + "\n")
        for name, content in (extra_files or {}).items():
            with open(os.path.join(d, name), "w", encoding="utf-8") as f:
                f.write(content)
        return d

    # H1 예방: 0주 행은 중복 검사 전에 건너뛰고, 음수·NaN은 중단.
    def test_zero_qty_row_skipped_before_duplicate_check(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            out = dr._validate_holdings([
                {"stock_code": "341170", "qty": 0},
                {"stock_code": "341170", "qty": 2},
                {"stock_code": "005930", "qty": "0"}])
        self.assertEqual([(h["stock_code"], h["qty"]) for h in out],
                         [("341170", 2)])
        self.assertIn("보유 수량 0 행 건너뜀: 341170", err.getvalue())
        # 양수 행 뒤의 0주 중복 행도 중단 사유가 아니다.
        with contextlib.redirect_stderr(io.StringIO()):
            out = dr._validate_holdings([
                {"stock_code": "341170", "qty": 2},
                {"stock_code": "341170", "qty": 0}])
        self.assertEqual(len(out), 1)

    def test_negative_and_nan_qty_still_abort(self):
        for qty in (-1, float("nan"), float("inf"), True):
            with self.assertRaises(RuntimeError):
                dr._validate_holdings(
                    [{"stock_code": "341170", "qty": qty}])

    # M1: 문자열 숫자 필드 파싱(쉼표 제거·유한성·실패 시 None).
    def test_string_numeric_holding_fields_parsed(self):
        out = dr._validate_holdings([{
            "stock_code": "005930", "qty": 2,
            "tradeable_qty": "2", "profit_rate_pct": "-0.9",
            "eval_amount": "200,000", "purchase_price": "100,000"}])
        self.assertEqual(out[0]["tradeable_qty"], 2)
        self.assertEqual(out[0]["profit_rate_pct"], -0.9)
        self.assertEqual(out[0]["eval_amount"], 200000)
        self.assertEqual(out[0]["purchase_price"], 100000)
        out = dr._validate_holdings([{
            "stock_code": "005930", "qty": 2,
            "tradeable_qty": "많음", "profit_rate_pct": "nan",
            "eval_amount": "inf", "purchase_price": [100]}])
        for key in ("tradeable_qty", "profit_rate_pct", "eval_amount",
                    "purchase_price"):
            self.assertIsNone(out[0][key])

    # M2: staged_state 비-dict면 후보 입력을 비워 신규 매수 차단,
    # 의무 매도는 계속한다(조회 예외 경로와 동일).
    def test_non_dict_staged_state_blocks_new_buy_still_sells(self):
        client = Fake(holdings_detail=[{"stock_code": "341170",
                                        "qty": 2}])
        orig = (dr.load_staged_state, dr.fetch_candidate_rows,
                dr.fetch_scores)
        dr.load_staged_state = lambda *a, **k: ["broken"]
        dr.fetch_candidate_rows = lambda: {"005930": dict(
            SCORES["005930"], stock_code="005930")}
        dr.fetch_scores = lambda codes: SCORES
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                records = run_daily(execute=True, plan_only=True,
                                    client=client, log_dir=None,
                                    run_date=DATE, shadow=False)
        finally:
            (dr.load_staged_state, dr.fetch_candidate_rows,
             dr.fetch_scores) = orig
        self.assertEqual(client.orders, [("341170", 2, "sell")])
        funnel = next(r for r in records
                      if r.get("record_type") == "candidate_funnel")
        self.assertIn("분할 상태 형식이 깨짐", funnel["error"])
        self.assertEqual(funnel["selected"], [])
        planned = [r for r in records
                   if r.get("record_type") == "decision"
                   and r.get("order_status") == "planned"]
        self.assertEqual(planned, [])

    # M3: 불명 의도의 종목코드가 깨지면 보류가 사라지지 않게 중단.
    def test_broken_intent_broken_code_aborts(self):
        d = self._log([json.dumps(
            {"stock_code": ["005930"], "date": DATE,
             "record_type": "order_intent", "intent_id": ["x"],
             "order_side": "sell"})])
        with self.assertRaises(RuntimeError):
            dr.today_traded_codes(d, DATE)
        with self.assertRaises(RuntimeError):
            dr.load_reconciliation_holds(d, DATE)

    def test_unpaired_intent_broken_code_aborts(self):
        d = self._log([json.dumps(
            {"stock_code": {"code": "005930"}, "date": DATE,
             "record_type": "order_intent", "intent_id": "intent-1",
             "order_side": "buy"})])
        with self.assertRaises(RuntimeError):
            dr.today_traded_codes(d, DATE)
        with self.assertRaises(RuntimeError):
            dr.load_reconciliation_holds(d, DATE)

    def _paired_broken_code_log(self, outcome):
        intent = {"stock_code": ["005930"], "date": DATE,
                  "record_type": "order_intent",
                  "intent_id": "intent-1", "order_side": "sell",
                  "order_submitted": True, "order_accepted": None,
                  "ledger_stage": "intent_persisted"}
        result = {"stock_code": ["005930"], "date": DATE,
                  "record_type": "sell", "intent_id": "intent-1",
                  "order_side": "sell", "order_submitted": True}
        result.update(outcome)
        return self._log([json.dumps(intent), json.dumps(result)])

    def test_paired_intent_broken_code_accepted_aborts(self):
        # 챗지피티 검수 N1: 짝이 있어도 접수 성공이면 중단한다.
        # 코드가 깨져 종목 단위 기록을 만들 수 없어 접수된
        # 주문이 조용히 사라지기 때문이다.
        d = self._paired_broken_code_log({
            "ledger_stage": "accepted_unconfirmed",
            "order_accepted": True, "sold": True})
        with self.assertRaises(RuntimeError):
            dr.today_traded_codes(d, DATE)
        with self.assertRaises(RuntimeError):
            dr.load_reconciliation_holds(d, DATE)
        with self.assertRaises(RuntimeError):
            dr.today_full_sold_codes(d, DATE)

    def test_paired_intent_broken_code_definite_rejection_ok(self):
        # 확정 거절·미제출만 허용한다(주문번호 없는 거절).
        for outcome in (
                {"ledger_stage": "rejected", "order_accepted": False,
                 "ord_no": None},
                {"ledger_stage": "not_submitted",
                 "order_submitted": False, "order_accepted": False}):
            d = self._paired_broken_code_log(outcome)
            self.assertEqual(dr.today_traded_codes(d, DATE),
                             (set(), set()))
            self.assertEqual(dr.load_reconciliation_holds(d, DATE),
                             (set(), set()))
            self.assertEqual(dr.today_full_sold_codes(d, DATE), set())

    # L-a: 초기 로드 뒤 잠금 안 재확인 시점에 M3 기록(종목코드
    # 깨진 불명 의도)이 생기면, RuntimeError가 전체 실행을 죽이지
    # 않고 해당 종목 매도 보류(log_unreadable)로 기록돼야 한다.
    def test_m3_abort_inside_lock_records_sell_hold_no_order(self):
        client = Fake(holdings_detail=[{"stock_code": "341170",
                                        "qty": 2}])
        orig = (dr.collect_candidate_inputs, dr.fetch_candidate_rows,
                dr.fetch_scores)
        with tempfile.TemporaryDirectory() as d:
            def collect_then_broken_log(*a, **k):
                # 다른 실행이 초기 로드 이후에 깨진 의도를 남긴
                # 경합을 흉내 낸다.
                with open(os.path.join(
                        d, "decisions-20270104.jsonl"), "a",
                        encoding="utf-8") as f:
                    f.write(json.dumps(
                        {"stock_code": ["005930"], "date": DATE,
                         "record_type": "order_intent",
                         "intent_id": ["x"],
                         "order_side": "sell"}) + "\n")
                raise RuntimeError("boom")
            dr.collect_candidate_inputs = collect_then_broken_log
            dr.fetch_candidate_rows = lambda: {"005930": dict(
                SCORES["005930"], stock_code="005930")}
            dr.fetch_scores = lambda codes: SCORES
            try:
                with contextlib.redirect_stderr(io.StringIO()):
                    records = run_daily(
                        execute=True, plan_only=True, client=client,
                        log_dir=d, run_date=DATE, shadow=False,
                        ml_scores={})
            finally:
                (dr.collect_candidate_inputs, dr.fetch_candidate_rows,
                 dr.fetch_scores) = orig
            self.assertEqual(client.orders, [])
            sell = next(r for r in records
                        if r.get("record_type") == "sell"
                        and r.get("stock_code") == "341170")
            self.assertEqual(sell["sell_status"], "log_unreadable")
            self.assertFalse(sell["sold"])
            self.assertIn("보류 범위를 특정할 수 없습니다",
                          sell["sell_error"])
            with open(os.path.join(d, "decisions-20270104.jsonl"),
                      encoding="utf-8") as f:
                logged = [json.loads(line) for line in f
                          if line.strip()]
            self.assertTrue(any(
                r.get("record_type") == "sell"
                and r.get("stock_code") == "341170"
                and r.get("sell_status") == "log_unreadable"
                for r in logged))

    # M4: today_new_selection_usage는 깨진 로그 값에 크래시하지
    # 않고(매도 전 호출), 코드 깨진 증거는 출처 미상으로 센다.
    def test_new_selection_usage_broken_log_values(self):
        d = self._log([
            json.dumps({"record_type": "candidate_funnel",
                        "date": DATE, "selected": 123}),
            json.dumps({"stock_code": ["005930"], "date": DATE,
                        "ordered": True}),
            json.dumps({"stock_code": "000660", "date": DATE,
                        "ordered": True,
                        "candidate_source": "liquidity_core"}),
        ], extra_files={"plan-20270104.json": "[1, 2]"})
        usage = dr.today_new_selection_usage(
            d, DATE, sold_codes={("005930",)})
        self.assertEqual(usage["count"], 2)
        self.assertEqual(usage["unknown_source_count"], 1)
        self.assertTrue(usage["plan_present"])
        self.assertFalse(usage["plan_checksum_valid"])


class ChatGPTReviewFixTest(unittest.TestCase):
    """챗지피티 조건부 통과 지적 N1~N5 반영 회귀 테스트."""

    def _log(self, lines, extra_files=None):
        d = tempfile.mkdtemp()
        with open(os.path.join(d, "decisions-20270104.jsonl"), "w",
                  encoding="utf-8") as f:
            for ln in lines:
                f.write(ln + "\n")
        for name, content in (extra_files or {}).items():
            with open(os.path.join(d, name), "w", encoding="utf-8") as f:
                f.write(content)
        return d

    # N1: 짝 있는 불명, 주문번호 있는 거절(오분류 의심),
    # 짝 없는 일반 접수 기록도 코드가 깨지면 중단한다.
    def test_broken_code_unknown_and_suspected_rejection_abort(self):
        intent = {"stock_code": ["005930"], "date": DATE,
                   "record_type": "order_intent", "intent_id": "i1",
                   "order_side": "sell", "order_submitted": True,
                   "order_accepted": None,
                   "ledger_stage": "intent_persisted"}
        for outcome in (
                {"ledger_stage": "submission_unknown",
                 "order_accepted": None},
                {"ledger_stage": "rejected", "order_accepted": False,
                 "ord_no": "12345"}):
            result = {"stock_code": ["005930"], "date": DATE,
                      "record_type": "sell", "intent_id": "i1",
                      "order_side": "sell", "order_submitted": True}
            result.update(outcome)
            d = self._log([json.dumps(intent), json.dumps(result)])
            with self.assertRaises(RuntimeError):
                dr.today_traded_codes(d, DATE)
            with self.assertRaises(RuntimeError):
                dr.load_reconciliation_holds(d, DATE)
        # 의도 없이 접수 성공만 있는 일반 기록도 중단한다.
        d = self._log([json.dumps(
            {"stock_code": ["005930"], "date": DATE,
             "record_type": "sell", "sold": True})])
        with self.assertRaises(RuntimeError):
            dr.today_traded_codes(d, DATE)
        # 확정 거절 일반 기록은 허용한다.
        d = self._log([json.dumps(
            {"stock_code": ["005930"], "date": DATE,
             "record_type": "sell", "order_submitted": True,
             "order_accepted": False, "ledger_stage": "rejected",
             "ord_no": None})])
        self.assertEqual(dr.today_traded_codes(d, DATE), (set(), set()))
        self.assertEqual(dr.load_reconciliation_holds(d, DATE),
                         (set(), set()))

    # N2: order_intent의 intent_id 누락·None·빈/공백·비문자열은
    # 깨진 의도다. 코드가 멀쩡하면 양쪽 보류, 깨지면 중단한다.
    def test_malformed_intent_id_variants(self):
        for marker in ("missing", None, "", "   ", ["x"], 123):
            intent = {"stock_code": "005930", "date": DATE,
                      "record_type": "order_intent",
                      "order_side": "sell", "order_submitted": True,
                      "order_accepted": None,
                      "ledger_stage": "intent_persisted"}
            if marker != "missing":
                intent["intent_id"] = marker
            d = self._log([json.dumps(intent)])
            self.assertEqual(dr.today_traded_codes(d, DATE),
                             ({"005930"}, {"005930"}), marker)
            self.assertEqual(dr.load_reconciliation_holds(d, DATE),
                             ({"005930"}, {"005930"}), marker)
            broken = dict(intent, stock_code=["005930"])
            d = self._log([json.dumps(broken)])
            with self.assertRaises(RuntimeError, msg=repr(marker)):
                dr.today_traded_codes(d, DATE)
            with self.assertRaises(RuntimeError, msg=repr(marker)):
                dr.load_reconciliation_holds(d, DATE)

    # N2 호환: 일반 결과 기록의 intent_id 누락·None·빈/공백은
    # 옛 형식으로 그대로 판정한다(깨진 의도로 만들지 않는다).
    def test_general_outcome_without_intent_id_compatible(self):
        for marker in ("missing", None, "", "   "):
            sell = {"stock_code": "005930", "date": DATE,
                    "record_type": "sell", "sold": True}
            buy = {"stock_code": "000660", "date": DATE,
                   "record_type": "decision", "ordered": True}
            if marker != "missing":
                sell["intent_id"] = marker
                buy["intent_id"] = marker
            d = self._log([json.dumps(sell), json.dumps(buy)])
            self.assertEqual(dr.today_traded_codes(d, DATE),
                             ({"000660"}, {"005930"}), marker)

    # N3: 수량 문자열 엄격 검사.
    def test_quantity_string_strict(self):
        for qty in ("1,0", "10,00", "1,0000", ",100", "100,",
                    "1,,000", "1_000", "1.00000000000000000001",
                    "0.0001e-400", "1e-400", "0.0001", "2.5",
                    ".5", "5.", "nan", "inf", "", "  ", "두주",
                    None, ["2"], True, -1, "-2", 2.5,
                    float("nan"), float("inf")):
            with self.assertRaises(RuntimeError, msg=repr(qty)):
                dr._validate_holdings(
                    [{"stock_code": "005930", "qty": qty}])
        for qty, expected in (("1,000", 1000), ("12,345", 12345),
                              ("2.0", 2), ("2.000", 2), (" 2 ", 2),
                              ("+2", 2), ("1e3", 1000), (3, 3),
                              (3.0, 3)):
            out = dr._validate_holdings(
                [{"stock_code": "005930", "qty": qty}])
            self.assertEqual(out[0]["qty"], expected, qty)
        # 0주 건너뜀은 정확히 0인 값만 허용한다.
        for qty in ("0", "0.0", "0.000", 0, 0.0):
            with contextlib.redirect_stderr(io.StringIO()):
                out = dr._validate_holdings(
                    [{"stock_code": "005930", "qty": qty}])
            self.assertEqual(out, [], qty)

    # N4: 정규화 키 충돌은 신규 선택 차단, 음수는 손상 분류,
    # 0원은 완료 유지.
    def test_staged_state_collision_negative_zero(self):
        clean, block = dr._clean_staged_state({
            "A005930": {"remaining_amount_krw": 0,
                        "target_amount_krw": 100},
            "005930": {"remaining_amount_krw": 500_000,
                       "target_amount_krw": 1_000_000}})
        self.assertTrue(block)
        self.assertTrue(clean["005930"]["staged_state_invalid"])
        self.assertEqual(clean["005930"]["remaining_amount_krw"], 0)
        clean, block = dr._clean_staged_state(
            {"005930": {"remaining_amount_krw": -1,
                        "target_amount_krw": 100}})
        self.assertFalse(block)
        self.assertTrue(clean["005930"]["staged_state_invalid"])
        clean, block = dr._clean_staged_state(
            {"005930": {"remaining_amount_krw": 0,
                        "target_amount_krw": 100}})
        self.assertFalse(block)
        self.assertNotIn("staged_state_invalid", clean["005930"])
        self.assertEqual(clean["005930"]["remaining_amount_krw"], 0)
        # 깨진 키도 신규 선택을 막는다.
        clean, block = dr._clean_staged_state(
            {("005930",): {"remaining_amount_krw": 100}})
        self.assertTrue(block)
        self.assertEqual(clean, {})

    def test_staged_collision_blocks_new_buy_still_sells(self):
        client = Fake(holdings_detail=[{"stock_code": "341170",
                                        "qty": 2}])
        orig = (dr.fetch_candidate_rows, dr.fetch_scores)
        dr.fetch_candidate_rows = lambda: {"005930": dict(
            SCORES["005930"], stock_code="005930")}
        dr.fetch_scores = lambda codes: SCORES
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                records = run_daily(
                    execute=True, plan_only=True, client=client,
                    log_dir=None, run_date=DATE, shadow=False,
                    staged_state={
                        "A005930": {"remaining_amount_krw": 0,
                                    "target_amount_krw": 100},
                        "005930": {"remaining_amount_krw": 500_000,
                                   "target_amount_krw": 1_000_000}})
        finally:
            dr.fetch_candidate_rows, dr.fetch_scores = orig
        self.assertEqual(client.orders, [("341170", 2, "sell")])
        funnel = next(r for r in records
                      if r.get("record_type") == "candidate_funnel")
        self.assertIn("충돌", funnel["error"])
        self.assertEqual(funnel["selected"], [])
        planned = [r for r in records
                   if r.get("record_type") == "decision"
                   and r.get("order_status") == "planned"]
        self.assertEqual(planned, [])

    # N5: 깨진 사용 증거는 건마다 센다(계획 항목+로그 기록).
    def test_multiple_broken_evidence_counted_each(self):
        plan = {"plan_date": DATE, "items": [
            {"stock_code": ["005930"], "tranche": 1,
             "status": "pending"},
            {"stock_code": {"code": "000660"}, "tranche": 1,
             "status": "pending"},
            {"stock_code": "035420", "tranche": 1,
             "status": "pending",
             "candidate_source": "liquidity_core"}]}
        d = self._log([
            json.dumps({"stock_code": None, "date": DATE,
                        "order_status": "planned"}),
            json.dumps({"stock_code": ["000660"], "date": DATE,
                        "order_status": "planned"}),
        ], extra_files={"plan-20270104.json": json.dumps(plan)})
        usage = dr.today_new_selection_usage(d, DATE)
        self.assertEqual(usage["broken_evidence_count"], 4)
        self.assertEqual(usage["count"], 5)
        self.assertEqual(usage["unknown_source_count"], 4)
        broken_codes = [c for c in usage["codes"]
                        if c.startswith("__BROKEN_STOCK_CODE_")]
        self.assertEqual(len(broken_codes), 4)
        self.assertEqual(len(set(broken_codes)), 4)

    # N5 통합: 깨진 계획 증거 6건이면 신규 계획이 잘리고
    # 의무 매도는 그대로 나간다.
    def test_broken_evidence_exhausts_quota_sell_maintained(self):
        client = Fake(holdings_detail=[{"stock_code": "341170",
                                        "qty": 2}])
        lines = [json.dumps({"stock_code": [f"00000{i}"],
                             "date": DATE,
                             "order_status": "planned"})
                 for i in range(6)]
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "decisions-20270104.jsonl"),
                      "w", encoding="utf-8") as f:
                for ln in lines:
                    f.write(ln + "\n")
            with contextlib.redirect_stderr(io.StringIO()):
                records = run_daily(
                    ["005930", "341170"], scores=SCORES,
                    execute=True, plan_only=True, client=client,
                    log_dir=d, run_date=DATE, shadow=False,
                    disclosure_warnings={}, short_term_results={})
        self.assertEqual(client.orders, [("341170", 2, "sell")])
        dec = next(r for r in records
                   if r.get("record_type") == "decision"
                   and r.get("stock_code") == "005930")
        self.assertNotEqual(dec["order_status"], "planned")


class ChatGPTReReviewFixTest(unittest.TestCase):
    """챗지피티 재검수 H5(P0)·M6 반영 회귀 테스트."""

    def _log(self, lines):
        d = tempfile.mkdtemp()
        with open(os.path.join(d, "decisions-20270104.jsonl"), "w",
                  encoding="utf-8") as f:
            for ln in lines:
                f.write(ln + "\n")
        return d

    def _unknown_recon_log(self, unknown_side, recon_side, outcome,
                           ord_no=None):
        unknown = {"stock_code": ["005930"], "date": DATE,
                   "record_type": "sell", "intent_id": "i1",
                   "order_side": unknown_side,
                   "order_submitted": True, "order_accepted": None,
                   "ledger_stage": "submission_unknown"}
        recon = {"stock_code": ["005930"], "date": DATE,
                 "record_type": "reconciliation", "intent_id": "i1",
                 "reconciliation_resolved": True,
                 "reconciliation_outcome": outcome}
        if recon_side is not None:
            recon["order_side"] = recon_side
        if ord_no is not None:
            recon["ord_no"] = ord_no
        return self._log([json.dumps(unknown), json.dumps(recon)])

    # H5(P0): 코드 깨진 불명 결과는 방향이 일치하는 대조
    # 확정으로만 해제된다.
    def test_broken_code_unknown_reconciliation_side_must_match(self):
        for unknown_side, recon_side, outcome in (
                ("sell", "buy", "rejected"),        # 불명매도+매수거절
                ("sell", None, "rejected"),          # 불명매도+방향누락
                ("buy", "sell", "not_submitted")):   # 불명매수+매도미제출
            d = self._unknown_recon_log(unknown_side, recon_side,
                                        outcome)
            with self.assertRaises(RuntimeError,
                                   msg=(unknown_side, recon_side)):
                dr.today_traded_codes(d, DATE)
            with self.assertRaises(RuntimeError,
                                   msg=(unknown_side, recon_side)):
                dr.load_reconciliation_holds(d, DATE)
            with self.assertRaises(RuntimeError,
                                   msg=(unknown_side, recon_side)):
                dr.today_full_sold_codes(d, DATE)
        # 불명매도+매도거절은 허용한다.
        d = self._unknown_recon_log("sell", "sell", "rejected")
        self.assertEqual(dr.today_traded_codes(d, DATE), (set(), set()))
        self.assertEqual(dr.load_reconciliation_holds(d, DATE),
                         (set(), set()))
        self.assertEqual(dr.today_full_sold_codes(d, DATE), set())

    # M6: 주문번호가 있는 거절·미제출 확정 신호는 unknown이다.
    # 원장 헬퍼(제출 True+거절+주문번호)가 못 잡는 누락·False
    # 조합도 no_order로 새지 않는다.
    def test_rejection_with_ord_no_is_unknown(self):
        for record in (
                {"ledger_stage": "rejected", "ord_no": "12345"},
                {"fill_status": "rejected", "ord_no": "12345"},
                {"order_submitted": False,
                 "order_accepted": False, "ord_no": "12345"},
                {"order_accepted": False, "ord_no": "12345"},
                {"ledger_stage": "not_submitted",
                 "order_submitted": False, "ord_no": "12345"},
                {"record_type": "order_intent",
                 "order_submitted": False, "ord_no": "12345"}):
            self.assertEqual(dr._order_record_verdict(record),
                             "unknown", record)
        # 주문번호 없는 거절은 확정 거절 그대로다.
        self.assertEqual(dr._order_record_verdict(
            {"ledger_stage": "rejected", "order_accepted": False,
             "ord_no": None}), "no_order")
        # 코드까지 깨진 거절+주문번호 기록은 중단 대상이다.
        d = self._log([json.dumps(
            {"stock_code": ["005930"], "date": DATE,
             "record_type": "sell", "ledger_stage": "rejected",
             "ord_no": "12345"})])
        with self.assertRaises(RuntimeError):
            dr.today_traded_codes(d, DATE)
        with self.assertRaises(RuntimeError):
            dr.load_reconciliation_holds(d, DATE)

    # M7: 거절·미제출 대조 기록에 주문번호가 있으면 unknown이다.
    # 대조 기록 생성기가 없어 수동 기록이고 주문번호를 참고용으로
    # 넣는 설계가 없으므로, 주문번호(접수 증거)와 거절·미제출
    # 확정은 양립할 수 없다. 보류도 풀리지 않는다.
    def test_reconciliation_rejection_with_ord_no_is_unknown(self):
        from order_ledger import is_reconciliation_resolution
        for outcome in ("rejected", "not_submitted"):
            record = {"record_type": "reconciliation",
                      "reconciliation_resolved": True,
                      "reconciliation_outcome": outcome,
                      "order_side": "sell", "ord_no": "12345"}
            self.assertEqual(dr._order_record_verdict(record),
                             "unknown", record)
            self.assertFalse(is_reconciliation_resolution(record),
                             record)
            # 주문번호 없는 거절·미제출 대조는 확정 그대로다.
            record = dict(record, ord_no=None)
            self.assertEqual(dr._order_record_verdict(record),
                             "no_order", record)
            self.assertTrue(is_reconciliation_resolution(record),
                            record)
        # 접수 확인 대조의 주문번호는 모순이 아니다.
        record = {"record_type": "reconciliation",
                  "reconciliation_resolved": True,
                  "reconciliation_outcome": "accepted",
                  "order_side": "sell", "ord_no": "12345"}
        self.assertEqual(dr._order_record_verdict(record), "accepted")
        self.assertTrue(is_reconciliation_resolution(record))
        # 코드 깨진 불명 매도는 주문번호 있는 거절 대조로 풀리지
        # 않는다(방향이 맞아도).
        d = self._unknown_recon_log("sell", "sell", "rejected",
                                    ord_no="12345")
        with self.assertRaises(RuntimeError):
            dr.today_traded_codes(d, DATE)
        with self.assertRaises(RuntimeError):
            dr.load_reconciliation_holds(d, DATE)
        with self.assertRaises(RuntimeError):
            dr.today_full_sold_codes(d, DATE)
        # 코드 멀쩡한 불명 매수도 보류가 남는다.
        intent = {"stock_code": "005930", "date": DATE,
                  "record_type": "order_intent", "intent_id": "i1",
                  "order_side": "buy", "order_submitted": True,
                  "order_accepted": None,
                  "ledger_stage": "intent_persisted"}
        unknown = {"stock_code": "005930", "date": DATE,
                   "record_type": "decision", "intent_id": "i1",
                   "order_side": "buy", "order_submitted": True,
                   "order_accepted": None,
                   "ledger_stage": "submission_unknown"}
        recon = {"stock_code": "005930", "date": DATE,
                 "record_type": "reconciliation", "intent_id": "i1",
                 "order_side": "buy",
                 "reconciliation_resolved": True,
                 "reconciliation_outcome": "not_submitted",
                 "ord_no": "12345"}
        d = self._log([json.dumps(intent), json.dumps(unknown),
                       json.dumps(recon)])
        buy_hold, _sell_hold = dr.load_reconciliation_holds(d, DATE)
        self.assertIn("005930", buy_hold)
        # 주문번호를 빼면 같은 대조로 보류가 풀린다.
        recon = dict(recon, ord_no=None)
        d = self._log([json.dumps(intent), json.dumps(unknown),
                       json.dumps(recon)])
        self.assertEqual(dr.load_reconciliation_holds(d, DATE),
                         (set(), set()))


if __name__ == "__main__":
    unittest.main()
