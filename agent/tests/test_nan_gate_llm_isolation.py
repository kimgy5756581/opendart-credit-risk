import json
import math
import os
import sys
import tempfile
import unittest

AGENT = os.path.expanduser(
    "~/workspace/goals/opendart-credit-risk-signal-pipeline/files/"
    "opendart-credit-risk/agent")
sys.path.insert(0, AGENT)
from execution_window import (build_plan, evaluate_item, execute_plan,  # noqa: E402
                              gate_shadow_verdicts)
from intraday_check import _quote, run_intraday  # noqa: E402

DATE = "2026-12-30"
BAD_CHANGES = [float("nan"), float("inf"), float("-inf"), "nan", "inf",
               "-inf", "abc", "", None, True, [], {}, "1e999"]


def decision(**kw):
    base = {"record_type": "decision", "stock_code": "005930",
            "corp_name": "삼성전자", "band": "safe", "weight_pct": 5.0,
            "blocked": False, "decision": "PASS",
            "order_status": "dry_run", "order_amount_krw": 1_000_000,
            "held": False, "short_term": {"decision": "PASS"},
            "disclosure_events": []}
    base.update(kw)
    return base


def make_plan():
    return build_plan([decision()], DATE,
                      created_at="2026-12-30T09:30:00+09:00")


class FakeClient:
    mock = True

    def __init__(self, flu_rt="-1.00"):
        self.flu_rt = flu_rt
        self.orders = []

    def stock_info(self, code):
        return {"cur_prc": "-100000", "flu_rt": self.flu_rt}

    def order(self, code, qty, price=0, side="buy", dry_run=True):
        self.orders.append((code, qty, side))
        return {"return_code": 0, "return_msg": "ok", "ord_no": "1"}


class NanGateTest(unittest.TestCase):
    def setUp(self):
        self.item = make_plan()["items"][0]

    def test_bad_change_waits_then_skips_at_force(self):
        for change in BAD_CHANGES:
            quote = {"price": 100_000, "change_pct": change}
            v = evaluate_item(self.item, "11:00", quote)
            self.assertEqual((v["action"], v["reason_code"]),
                             ("WAIT", "quote_unavailable"), repr(change))
            v = evaluate_item(self.item, "15:00", quote)
            self.assertEqual((v["action"], v["reason_code"]),
                             ("SKIP", "quote_unavailable_at_force"),
                             repr(change))

    def test_bad_price_waits_then_skips_at_force(self):
        for price in [float("nan"), float("inf"), "abc", None, 0, -5,
                      True, [], {}]:
            quote = {"price": price, "change_pct": 0.0}
            self.assertEqual(evaluate_item(self.item, "11:00", quote)
                             ["action"], "WAIT", repr(price))
            self.assertEqual(evaluate_item(self.item, "15:00", quote)
                             ["action"], "SKIP", repr(price))

    def test_broken_quote_shape_blocked(self):
        for quote in [None, [], "x", 3]:
            self.assertEqual(evaluate_item(self.item, "11:00", quote)
                             ["action"], "WAIT", repr(quote))

    def test_valid_change_still_executes_and_gates(self):
        for change, action in [(-4.9, "EXECUTE"), (6.9, "EXECUTE"),
                               ("-1.5", "EXECUTE"), (-5.0, "WAIT"),
                               (7.0, "WAIT")]:
            v = evaluate_item(self.item, "11:00",
                              {"price": 100_000, "change_pct": change})
            self.assertEqual(v["action"], action, change)

    def test_shadow_bad_change_gated_none_no_execute(self):
        out = gate_shadow_verdicts(
            self.item, "11:00",
            {"price": 100_000, "change_pct": float("nan")})
        for combo in out["combos"]:
            self.assertIsNone(combo["gated"])
            self.assertEqual(combo["action"], "WAIT")

    def test_execute_plan_nan_no_order_record_sanitized(self):
        plan = make_plan()
        client = FakeClient()
        records = execute_plan(
            plan, "15:00", execute=True, client=client, run_date=DATE,
            quotes={"005930": {"price": 100_000,
                               "change_pct": float("nan")}})
        self.assertEqual(client.orders, [])
        self.assertEqual(records[0]["action"], "SKIP")
        self.assertIsNone(records[0]["change_pct"])
        self.assertEqual(records[0]["current_price"], 100_000)
        # JSONL에 비표준 NaN 토큰이 남지 않는다
        json.dumps(records[0], allow_nan=False)
        self.assertEqual(plan["items"][0]["status"], "skipped")

    def test_quote_flu_rt_nonfinite_is_none(self):
        for flu in ["NaN", "inf", "-Infinity", "abc", "", None,
                    float("nan"), float("inf"), True, []]:
            class C:
                def stock_info(self, code, flu=flu):
                    return {"cur_prc": "-100000", "flu_rt": flu}
            self.assertEqual(_quote(C(), "005930"),
                             {"price": 100000, "change_pct": None},
                             repr(flu))
        class C2:
            def stock_info(self, code):
                return {"cur_prc": "abc", "flu_rt": "-2.98"}
        self.assertEqual(_quote(C2(), "005930"),
                         {"price": None, "change_pct": -2.98})


class BrokenLlmWarningsTest(unittest.TestCase):
    HOLDING = {"stock_code": "005930", "corp_name": "삼성전자", "qty": 10,
               "tradeable_qty": 10, "purchase_date": "2026-12-01"}
    SCORES = {"005930": {"band": "safe", "z2": 5.0, "impairment_pct": 0.0,
                         "companies": {"corp_name": "삼성전자"}}}
    DISCLOSURES = {"005930": {
        "warning": 2, "rule_warning": 2, "reason": "규칙",
        "events": [{"event_type": "rehab", "severity": 3,
                    "event_dt": DATE, "rcept_no": "20261230000001"}]}}
    CHECKED = {"005930": {"status": "checked", "checked": True,
                          "corp_code": "1", "raw_count": 0, "events": [],
                          "error": None, "date": DATE}}
    BROKEN = [
        '{"warnings":{"005930":{"warning":Infinity,'
        '"cited_rcept_no":"20261230000001"}}}',
        '{"warnings":{"005930":{"warning":1e999,'
        '"cited_rcept_no":"20261230000001"}}}',
        "[" * 100000 + "]" * 100000,
        "{깨진 json",
    ]

    def _run(self, content, scores=None, disclosures=None):
        client = FakeClient()
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "llm_warnings.json")
            with open(path, "w", encoding="utf-8") as f:
                f.write(content)
            records = run_intraday(
                holdings=[dict(self.HOLDING)], execute=True,
                client=client, scores=scores or self.SCORES,
                disclosures=disclosures or {
                    k: dict(v) for k, v in self.DISCLOSURES.items()},
                intraday_disclosures=dict(self.CHECKED),
                log_dir=None, run_date=DATE, llm_warnings_path=path)
        return records, client

    def test_broken_llm_file_does_not_block_sev3_sell(self):
        for content in self.BROKEN:
            records, client = self._run(content)
            r = records[0]
            self.assertEqual(r["trigger"], "sell_severity3", content[:40])
            self.assertTrue(r["sold"], content[:40])
            self.assertEqual(client.orders, [("005930", 10, "sell")])
            self.assertEqual(r["warning"], 2)  # 규칙 경고 유지

    def test_broken_llm_file_error_recorded_not_data_error(self):
        # 날짜 없는 깨진 파일은 정규화에서 거부되고, 오늘 날짜가
        # 찍힌 Infinity 경고도 엔진 정수 검사에서 거부돼 예외
        # 없이 규칙 경고만 남는다(2027-01-01 경계 감사).
        dated_broken = ('{"date":"' + DATE + '","warnings":{"005930":'
                        '{"warning":Infinity,'
                        '"cited_rcept_no":"20261230000001"}}}')
        records, _ = self._run(dated_broken)
        r = records[0]
        self.assertIsNone(r["llm_warnings_error"])
        self.assertEqual(r["warning"], 2)  # 규칙 경고 유지
        self.assertIsNone(r["data_error"])

    def test_broken_llm_file_does_not_block_critical_sell(self):
        scores = {"005930": {"band": "critical", "z2": -10.0,
                             "impairment_pct": 150.0,
                             "companies": {"corp_name": "삼성전자"}}}
        disclosures = {"005930": {"warning": 1, "rule_warning": 1,
                                  "reason": "규칙", "events": []}}
        records, client = self._run(self.BROKEN[0], scores=scores,
                                    disclosures=disclosures)
        self.assertEqual(records[0]["trigger"], "sell_critical")
        self.assertTrue(records[0]["sold"])
        self.assertEqual(records[0]["warning"], 1)

    def test_valid_llm_file_still_applies(self):
        # 규칙 0 + 인용 있는 LLM 1단계 상향은 그대로 적용된다
        # severity 1 + 30일 지난 이벤트는 규칙 0단계라, 1단계가 되면
        # LLM 상향이 실제로 적용된 것이다
        disclosures = {"005930": {
            "warning": 0, "rule_warning": 0, "reason": "규칙",
            "events": [{"event_type": "trading_halt", "severity": 1,
                        "event_dt": "2026-11-01",
                        "rcept_no": "20261230000002"}]}}
        content = json.dumps({"date": DATE, "warnings": {"005930": {
            "warning": 1, "cited_rcept_no": "20261230000002",
            "reason": "테스트"}}})
        records, client = self._run(content, disclosures=disclosures)
        self.assertEqual(records[0]["warning"], 1)
        self.assertIsNone(records[0]["llm_warnings_error"])
        self.assertEqual(client.orders, [])  # 경고만으로 팔지 않음


class BuildPlanBrokenWarningTest(unittest.TestCase):
    def test_broken_llm_warning_does_not_crash_tranche2(self):
        staged = {"005930": {"target_amount_krw": 1_000_000,
                             "remaining_amount_krw": 500_000,
                             "first_date": "2026-12-29"}}
        for warning in [float("inf"), float("nan"), "x", [], {}]:
            rec = decision(held=True, order_amount_krw=0,
                           order_status="skip_held")
            rec["llm_warning"] = warning
            plan = build_plan([rec], DATE, staged_state=staged,
                              held_codes={"005930"})
            self.assertEqual(len(plan["items"]), 1, repr(warning))
            # 비유한 경고는 2단계(1/3), 파싱 불가는 규약대로 0단계
            expected = 166_666 if isinstance(warning, float) else 500_000
            self.assertEqual(plan["items"][0]["planned_amount_krw"],
                             expected, repr(warning))

    def test_nan_target_pct_cancels_tranche2(self):
        # 재검수 M2: pct 키가 있는데 읽을 수 없으면(NaN 포함)
        # 경고 배수 경로로 우회하지 않고 2차를 취소한다. 키 자체가
        # 없을 때만 경고 배수 경로를 탄다.
        staged = {"005930": {"target_amount_krw": 1_000_000,
                             "remaining_amount_krw": 500_000,
                             "first_date": "2026-12-29"}}
        rec = decision(held=True, order_amount_krw=0,
                       order_status="skip_held")
        rec["llm_warning"] = 2
        plan = build_plan([rec], DATE, staged_state=staged,
                          held_codes={"005930"},
                          capital_krw=10_000_000)
        self.assertEqual(plan["items"][0]["planned_amount_krw"], 166_666)
        rec["target_weight_pct"] = float("nan")
        plan = build_plan([rec], DATE, staged_state=staged,
                          held_codes={"005930"},
                          capital_krw=10_000_000)
        self.assertEqual(plan["items"], [])
        self.assertEqual(len(plan["cancelled_staged"]), 1)


if __name__ == "__main__":
    unittest.main()
