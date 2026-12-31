import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from execution_window import (  # noqa: E402
    GATE_SHADOW_DOWN_PCTS, GATE_SHADOW_UP_PCTS, build_plan,
    evaluate_item, execute_plan, gate_shadow_verdicts)
from gate_shadow_analysis import analyze, forward_return, replay  # noqa: E402
from summary import summarize  # noqa: E402


def make_plan():
    records = [{
        "record_type": "decision", "stock_code": "005930",
        "corp_name": "삼성전자", "band": "safe", "decision": "PASS",
        "blocked": False, "held": False, "order_amount_krw": 500000,
        "order_status": "planned",
        "short_term": {"decision": "PASS"}, "disclosure_events": [],
    }]
    return build_plan(records, "2026-12-31",
                      created_at="2026-12-31T09:30:00+09:00")


class GateShadowTest(unittest.TestCase):
    def test_nine_combos_and_live_matches_real_verdict(self):
        item = {"stock_code": "005930", "status": "pending"}
        for change in (-8.0, -6.0, -4.0, 0.0, 6.0, 8.0, 11.0):
            quote = {"price": 10000, "change_pct": change}
            shadow = gate_shadow_verdicts(item, "11:00", quote)
            self.assertEqual(len(shadow["combos"]), 9)
            live = next(c for c in shadow["combos"] if c["is_live"])
            real = evaluate_item(item, "11:00", quote)
            self.assertEqual(live["action"], real["action"], change)
            self.assertEqual(live["reason_code"], real["reason_code"],
                             change)

    def test_combos_diverge_at_thresholds(self):
        item = {"stock_code": "005930", "status": "pending"}
        # -4%: -3 조합만 게이트, -5/-7 조합은 실행
        shadow = gate_shadow_verdicts(
            item, "11:00", {"price": 10000, "change_pct": -4.0})
        by_down = {c["down_pct"]: c["action"]
                   for c in shadow["combos"] if c["up_pct"] == 7.0}
        self.assertEqual(by_down[-3.0], "WAIT")
        self.assertEqual(by_down[-5.0], "EXECUTE")
        self.assertEqual(by_down[-7.0], "EXECUTE")
        # +8%: +5/+7 조합은 게이트, +10 조합은 실행
        shadow = gate_shadow_verdicts(
            item, "11:00", {"price": 10000, "change_pct": 8.0})
        by_up = {c["up_pct"]: c["action"]
                 for c in shadow["combos"] if c["down_pct"] == -5.0}
        self.assertEqual(by_up[5.0], "WAIT")
        self.assertEqual(by_up[7.0], "WAIT")
        self.assertEqual(by_up[10.0], "EXECUTE")
        # 강제 실행 시각에는 게이트가 취소로 바뀐다
        shadow = gate_shadow_verdicts(
            item, "15:00", {"price": 10000, "change_pct": -4.0})
        by_down = {c["down_pct"]: c["action"]
                   for c in shadow["combos"] if c["up_pct"] == 7.0}
        self.assertEqual(by_down[-3.0], "SKIP")
        self.assertEqual(by_down[-5.0], "EXECUTE")

    def test_execute_plan_records_shadow_without_changing_order(self):
        plan = make_plan()
        records = execute_plan(
            plan, "11:00",
            quotes={"005930": {"price": 10000, "change_pct": -4.0}},
            execute=False, run_date="2026-12-31",
            run_at="2026-12-31T11:00:00+09:00")
        self.assertEqual(records[0]["action"], "EXECUTE")  # 실주문 규칙 유지
        self.assertFalse(records[0]["ordered"])  # dry-run
        combos = records[0]["gate_shadow"]["combos"]
        self.assertEqual(len(combos), 9)
        strict = next(c for c in combos
                      if c["down_pct"] == -3.0 and c["up_pct"] == 7.0)
        self.assertEqual(strict["action"], "WAIT")
        self.assertTrue(strict["gated"])

    def test_shadow_observes_done_item_for_recovery(self):
        # 실주문이 이미 실행된 항목도 그림자는 pending으로 판정해
        # 엄격한 조합의 늦은 회복 진입을 재생할 수 있다.
        item = {"stock_code": "005930", "status": "executed"}
        shadow = gate_shadow_verdicts(
            item, "14:00", {"price": 9000, "change_pct": -1.0})
        strict = next(c for c in shadow["combos"]
                      if c["down_pct"] == -3.0 and c["up_pct"] == 5.0)
        self.assertEqual(strict["action"], "EXECUTE")

    def test_replay_first_entry_and_forward_return(self):
        def obs(run_at, change, price):
            item = {"stock_code": "005930", "status": "pending"}
            return {
                "record_type": "execution", "date": "2026-12-31",
                "run_at": run_at, "stock_code": "005930", "tranche": 1,
                "planned_amount_krw": 500000, "dry_run": False,
                "current_price": price, "change_pct": change,
                "gate_shadow": gate_shadow_verdicts(
                    item, run_at[11:16],
                    {"price": price, "change_pct": change}),
            }
        records = [obs("2026-12-31T11:00:00+09:00", -4.0, 9600),
                   obs("2026-12-31T14:00:00+09:00", -1.0, 9900)]
        replayed = replay(records)
        combos = replayed[("2026-12-31", "005930", 1)]
        self.assertEqual(combos["-5/+7"]["price"], 9600)   # 실주문 즉시 진입
        self.assertEqual(combos["-3/+7"]["price"], 9900)   # 엄격 조합은 회복 후
        prices = {"005930": [("2027-01-04", 10000.0),
                             ("2027-01-05", 11000.0)]}
        result = analyze(records, prices)
        self.assertEqual(result["items"], 1)
        self.assertEqual(result["diverged_items"], 1)
        self.assertFalse(result["conclusion_ready"])
        live = next(r for r in result["combos"] if r["is_live"])
        self.assertEqual(live["entered"], 1)
        self.assertAlmostEqual(
            forward_return(prices["005930"], "2026-12-31", 10000, 2),
            10.0)

    def test_summary_aggregates_gate_shadow(self):
        plan = make_plan()
        records = execute_plan(
            plan, "11:00",
            quotes={"005930": {"price": 10000, "change_pct": -4.0}},
            execute=False, run_date="2026-12-31",
            run_at="2026-12-31T11:00:00+09:00")
        # dry-run 원본은 집계에서 제외된다.
        self.assertEqual(
            summarize(records)["gate_shadow"]["observations"], 0)
        self.assertEqual(replay(records), {})
        for r in records:
            r["date"] = "2026-12-31"
            # dry-run 관측은 표본이 아니므로, 정규 실행 관측으로
            # 바꿔 집계 자체를 검증한다.
            r["dry_run"] = False
            r["order_status"] = "accepted"
        summary = summarize(records)
        gate = summary["gate_shadow"]
        self.assertEqual(gate["observations"], 1)
        self.assertEqual(len(gate["combos"]), 9)
        strict = next(c for c in gate["combos"]
                      if c["down_pct"] == -3.0 and c["up_pct"] == 7.0)
        self.assertEqual(strict["gated"], 1)
        self.assertEqual(strict["differs_from_live"], 1)

    def test_zero_planned_item_has_no_shadow_sample(self):
        # 현금 축소로 0원 된 항목은 살 수 없어 그림자 표본이 아니다.
        plan = make_plan()
        plan["items"][0]["planned_amount_krw"] = 0
        plan["items"][0]["status"] = "cash_deferred"
        plan["items"][0]["tranche"] = 2
        # 체크섬은 금액·window·created_at을 포함하므로 전부 넣어
        # 재계산해야 유효한 계획이 된다(빠뜨리면 plan_tampered로
        # 걸러져 테스트가 헛통과한다).
        from execution_window import _checksum
        plan["checksum"] = _checksum(
            plan["plan_date"], plan["items"],
            cancelled_staged=plan.get("cancelled_staged"),
            window=plan.get("window"), created_at=plan.get("created_at"))
        records = execute_plan(
            plan, "11:00",
            quotes={"005930": {"price": 10000, "change_pct": -1.0}},
            execute=False, run_date="2026-12-31",
            run_at="2026-12-31T11:00:00+09:00")
        self.assertEqual(records[0]["reason_code"], "already_done")
        self.assertNotIn("gate_shadow", records[0])
        self.assertEqual(plan["items"][0]["status"], "cash_deferred")
        # pending인데 planned=0이어도 표본이 아니다(order_boundary).
        plan2 = make_plan()
        plan2["items"][0]["planned_amount_krw"] = 0
        plan2["checksum"] = _checksum(
            plan2["plan_date"], plan2["items"],
            cancelled_staged=plan2.get("cancelled_staged"),
            window=plan2.get("window"),
            created_at=plan2.get("created_at"))
        records2 = execute_plan(
            plan2, "11:00",
            quotes={"005930": {"price": 10000, "change_pct": -1.0}},
            execute=False, run_date="2026-12-31",
            run_at="2026-12-31T11:00:00+09:00")
        self.assertEqual(records2[0]["reason_code"], "order_boundary")
        self.assertNotIn("gate_shadow", records2[0])

    def test_next_day_run_preserves_done_status(self):
        # 어제 계획이 오늘 호출돼도 accepted/ordering이 skipped로
        # 덮이면 2차 나머지가 사라진다. pending만 skipped가 된다.
        plan = make_plan()
        plan["items"][0]["status"] = "accepted"
        records = execute_plan(
            plan, "11:00",
            quotes={"005930": {"price": 10000, "change_pct": -1.0}},
            execute=False, run_date="2027-01-04",
            run_at="2027-01-04T11:00:00+09:00")
        self.assertEqual(records[0]["reason_code"], "plan_date_mismatch")
        self.assertEqual(plan["items"][0]["status"], "accepted")
        plan2 = make_plan()
        records2 = execute_plan(
            plan2, "11:00",
            quotes={"005930": {"price": 10000, "change_pct": -1.0}},
            execute=False, run_date="2027-01-04",
            run_at="2027-01-04T11:00:00+09:00")
        # dry-run은 상태를 바꾸지 않는다.
        self.assertEqual(plan2["items"][0]["status"], "pending")
        # 실제 실행에서만 pending이 skipped가 된다.
        class FakeClient:
            mock = True

            def cash_detail(self):
                return {"ord_psbl_cash": "10000000"}

            def order(self, *args, **kwargs):
                raise AssertionError("SKIP이라 주문하면 안 된다")
        plan3 = make_plan()
        execute_plan(
            plan3, "11:00",
            quotes={"005930": {"price": 10000, "change_pct": -1.0}},
            execute=True, client=FakeClient(), run_date="2027-01-04",
            run_at="2027-01-04T11:00:00+09:00")
        self.assertEqual(plan3["items"][0]["status"], "skipped")

    def test_replay_excludes_zero_planned_past_logs(self):
        item = {"stock_code": "005930", "status": "pending"}
        rec = {
            "record_type": "execution", "date": "2026-12-31",
            "run_at": "2026-12-31T11:00:00+09:00",
            "stock_code": "005930", "tranche": 2,
            "planned_amount_krw": 0,
            "current_price": 10000, "change_pct": -1.0,
            "gate_shadow": gate_shadow_verdicts(
                item, "11:00", {"price": 10000, "change_pct": -1.0}),
        }
        self.assertEqual(replay([rec]), {})

    def _obs(self, run_at, change, price, planned=500000,
             dry_run=False):
        item = {"stock_code": "005930", "status": "pending"}
        return {
            "record_type": "execution", "date": "2026-12-31",
            "run_at": run_at, "stock_code": "005930", "tranche": 1,
            "planned_amount_krw": planned, "dry_run": dry_run,
            "current_price": price, "change_pct": change,
            "gate_shadow": gate_shadow_verdicts(
                item, run_at[11:16],
                {"price": price, "change_pct": change}),
        }

    def test_amount_below_price_combo_terminal_strict_recovers(self):
        # 하루 종일 한 주도 살 수 없으면 항목 자체가 표본에서
        # 빠진다.
        # 상승 게이트 사례(전일 종가 10,000원): +7% 조합은
        # 10,600원에 금액 부족 종결, +5% 조합은 기다렸다가
        # 10,400원에 진입한다.
        records = [self._obs("2026-12-31T11:00:00+09:00", 6.0,
                             10600, planned=10500),
                   self._obs("2026-12-31T14:00:00+09:00", 4.0,
                             10400, planned=10500)]
        combos = replay(records)[("2026-12-31", "005930", 1)]
        self.assertFalse(combos["-5/+7"]["entered"])
        self.assertTrue(combos["-5/+5"]["entered"])
        self.assertEqual(combos["-5/+5"]["price"], 10400)
        only_expensive = records[:1]
        self.assertEqual(replay(only_expensive), {})

    def test_skip_is_terminal_in_replay(self):
        # 15:00 강제 시각 게이트 SKIP 뒤 15:10 회복해도 진입이
        # 생기지 않는다. WAIT 뒤 회복 진입은 유지된다.
        records = [self._obs("2026-12-31T15:00:00+09:00", -6.0, 9400),
                   self._obs("2026-12-31T15:10:00+09:00", -1.0, 9900)]
        combos = replay(records)[("2026-12-31", "005930", 1)]
        self.assertFalse(combos["-5/+7"]["entered"])
        self.assertTrue(combos["-7/+7"]["entered"])
        self.assertEqual(combos["-7/+7"]["run_at"],
                         records[0]["run_at"])
        self.assertEqual(combos["-7/+7"]["price"], 9400)

    def test_order_boundary_and_dry_run_not_sample(self):
        for planned in (20000000, 500000.0, None, True):
            rec = self._obs("2026-12-31T11:00:00+09:00", -1.0,
                            10000, planned=planned)
            self.assertEqual(replay([rec]), {}, planned)
        dry = self._obs("2026-12-31T11:00:00+09:00", -1.0, 10000,
                        dry_run=True)
        self.assertEqual(replay([dry]), {})
        # 현금 상한은 표본 조건이 아니다: planned 기준 진입 유지.
        cash_capped = self._obs("2026-12-31T11:00:00+09:00", -4.0,
                                10000)
        cash_capped.update(cash_capped=True,
                           available_cash_krw=5000,
                           reason_code="amount_below_price")
        combos = replay([cash_capped])[("2026-12-31", "005930", 1)]
        self.assertTrue(combos["-5/+7"]["entered"])

    def test_dry_run_keeps_status_for_all_skip_reasons(self):
        import copy
        for now, change, planned, reason in (
                ("15:00", -8.0, None, "safety_gate_at_force"),
                ("11:00", -1.0, 5000, "amount_below_price"),
                ("11:00", -1.0, 20000000, "order_boundary")):
            plan = make_plan()
            if planned is not None:
                plan["items"][0]["planned_amount_krw"] = planned
                from execution_window import _checksum
                plan["checksum"] = _checksum(
                    plan["plan_date"], plan["items"],
                    cancelled_staged=plan.get("cancelled_staged"),
                    window=plan.get("window"),
                    created_at=plan.get("created_at"))
            before = copy.deepcopy(plan)
            records = execute_plan(
                plan, now,
                quotes={"005930": {"price": 10000,
                                   "change_pct": change}},
                execute=False, run_date="2026-12-31",
                run_at=f"2026-12-31T{now}:00+09:00")
            self.assertEqual(plan, before, (now, change, planned))
            self.assertEqual(records[0]["action"], "SKIP")
            self.assertEqual(records[0]["reason_code"], reason)
            self.assertTrue(records[0]["dry_run"])

    def test_old_records_without_dry_run_flag_not_sample(self):
        rec = self._obs("2026-12-31T11:00:00+09:00", -1.0, 10000)
        del rec["dry_run"]
        self.assertEqual(replay([rec]), {})
        # 문자열 시세도 주문 경로처럼 정수로 읽는다.
        rec2 = self._obs("2026-12-31T11:00:00+09:00", -1.0, 10000)
        rec2["current_price"] = "10000"
        combos = replay([rec2])[("2026-12-31", "005930", 1)]
        self.assertTrue(combos["-5/+7"]["entered"])
        # tranche 비정상 기록은 소급 제외된다.
        rec3 = self._obs("2026-12-31T11:00:00+09:00", -1.0, 10000)
        rec3["tranche"] = 3
        self.assertEqual(replay([rec3]), {})

    def test_wait_then_recovery_entry_counts(self):
        records = [self._obs("2026-12-31T11:00:00+09:00", -4.0, 9600),
                   self._obs("2026-12-31T14:00:00+09:00", -1.0, 9900)]
        combos = replay(records)[("2026-12-31", "005930", 1)]
        self.assertTrue(combos["-3/+7"]["entered"])
        self.assertEqual(combos["-3/+7"]["price"], 9900)

    def test_caller_shadow_key_uses_order_boundary(self):
        from execution_window import _checksum, orderable_item
        from summary import gate_shadow_eligible
        for planned, tranche in ((500000, 1), (500001, 1),
                                 (500000, 3), (500000.0, 1),
                                 (None, 1), (500000, 2)):
            eligible = orderable_item(planned, tranche)
            self.assertEqual(eligible, gate_shadow_eligible({
                "planned_amount_krw": planned, "tranche": tranche,
                "dry_run": False}), (planned, tranche))
        plan = make_plan()
        plan["items"][0]["planned_amount_krw"] = 20000000
        plan["checksum"] = _checksum(
            plan["plan_date"], plan["items"],
            cancelled_staged=plan.get("cancelled_staged"),
            window=plan.get("window"),
            created_at=plan.get("created_at"))
        records = execute_plan(
            plan, "11:00",
            quotes={"005930": {"price": 10000, "change_pct": -1.0}},
            execute=False, run_date="2026-12-31",
            run_at="2026-12-31T11:00:00+09:00")
        self.assertEqual(records[0]["reason_code"], "order_boundary")
        self.assertNotIn("gate_shadow", records[0])

    def test_dry_run_does_not_persist_plan_file(self):
        import tempfile
        from execution_window import load_plan, save_plan
        with tempfile.TemporaryDirectory() as log_dir:
            plan = make_plan()
            save_plan(log_dir, plan)
            calls = []
            records = execute_plan(
                plan, "15:00",
                quotes={"005930": {"price": 10000,
                                   "change_pct": -8.0}},
                execute=False, run_date="2026-12-31",
                run_at="2026-12-31T15:00:00+09:00",
                persist_plan=lambda p: calls.append(p),
                log_dir=log_dir)
            self.assertEqual(records[0]["reason_code"],
                             "safety_gate_at_force")
            self.assertEqual(calls, [])
            saved = load_plan(log_dir, "2026-12-31")
            self.assertEqual(saved["items"][0]["status"], "pending")

    def test_summary_excludes_unaffordable_observation(self):
        rec = self._obs("2026-12-31T11:00:00+09:00", -4.0, 10000,
                        planned=5000)
        rec["date"] = "2026-12-31"
        gate = summarize([rec])["gate_shadow"]
        self.assertEqual(gate["observations"], 0)

    def test_combo_grid_is_the_agreed_one(self):
        self.assertEqual(GATE_SHADOW_DOWN_PCTS, (-3.0, -5.0, -7.0))
        self.assertEqual(GATE_SHADOW_UP_PCTS, (5.0, 7.0, 10.0))

    def _assert_same_denominator(self, result):
        self.assertEqual(len(result["combos"]), 9)
        for h in (1, 5, 20):
            ns = {r[f"n_{h}d"] for r in result["combos"]}
            self.assertEqual(
                ns, {result["maturity_counts"][f"{h}d"]["mature"]},
                (h, ns))

    def test_e3_immature_excludes_entered_and_not_entered(self):
        # 15:00 -6%: 실주문 SKIP(미진입), -7 조합 진입.
        records = [self._obs("2026-12-31T15:00:00+09:00", -6.0, 9400)]
        four = {"005930": [("2026-12-31", 9400.0)] +
                [(f"2027-01-0{d}", 9000.0) for d in (4, 5, 6, 7)]}
        result = analyze(records, four)
        self._assert_same_denominator(result)
        for row in result["combos"]:
            self.assertEqual(row["n_5d"], 0, row["combo"])
            self.assertIsNone(row["portfolio_5d_pct"])
        self.assertEqual(result["maturity_counts"]["5d"]["immature"], 1)
        five = {"005930": [("2026-12-31", 9400.0)] +
                [(f"2027-01-0{d}", 9870.0) for d in (4, 5, 6, 7, 8)]}
        result = analyze(records, five)
        self._assert_same_denominator(result)
        by = {r["combo"]: r for r in result["combos"]}
        self.assertEqual(by["-5/+7"]["n_5d"], 1)
        self.assertEqual(by["-5/+7"]["portfolio_5d_pct"], 0.0)
        # E4: 계획 50만원 중 53주×9,400=498,200원만 투자돼 현금 드래그 반영.
        self.assertEqual(by["-7/+7"]["portfolio_5d_pct"], 4.982)
        self.assertEqual(by["-5/+7"]["diverged_mature_5d_vs_live"], 0)
        self.assertEqual(by["-7/+7"]["diverged_mature_5d_vs_live"], 1)

    def test_e3_no_prices_stalled_and_empty_prices(self):
        records = [self._obs("2026-12-31T15:00:00+09:00", -6.0, 9400)]
        other_only = {"000660": [("2026-12-31", 1000.0)] +
                      [(f"2027-01-0{d}", 1000.0) for d in (4, 5, 6, 7, 8)]}
        result = analyze(records, other_only)
        self._assert_same_denominator(result)
        self.assertTrue(all(r["n_5d"] == 0 for r in result["combos"]))
        self.assertEqual(result["maturity_counts"]["5d"]["no_prices"], 1)
        # 시장은 5일 지났는데 이 종목만 5일째 종가 없음 = stalled.
        stalled = {"005930": [("2026-12-31", 9400.0),
                              ("2027-01-04", 9000.0),
                              ("2027-01-05", 9000.0),
                              ("2027-01-13", 7800.0)],
                   "000660": [("2026-12-31", 1000.0)] +
                   [(f"2027-01-0{d}", 1000.0) for d in (4, 5, 6, 7, 8)]}
        result = analyze(records, stalled)
        # E6: 재개 후 종가가 있어도 주 분석에는 넣지 않고 따로 센다.
        self.assertTrue(all(r["n_5d"] == 0 for r in result["combos"]))
        self.assertEqual(
            result["maturity_counts"]["5d"]["stalled_resolved"], 1)
        self.assertEqual(result["stalled_diverged_5d"], 0)
        # prices={}는 분석 요청이나 유효 가격 없음, None은 미요청.
        empty = analyze(records, {})
        self.assertTrue(all(r["n_5d"] == 0 for r in empty["combos"]))
        self.assertFalse(empty["conclusion_ready"])
        none = analyze(records, None)
        self.assertNotIn("n_5d", none["combos"][0])
        self.assertIsNone(none["diverged_mature_5d"])
        self.assertFalse(none["conclusion_ready"])

    def test_e3_duplicate_and_date_format(self):
        records = [self._obs("2026-12-31T15:00:00+09:00", -6.0, 9400)]
        # 미래 4일 + 중복 1행은 만기가 아니다. 당일 행도 미래가 아니다.
        dup = {"005930": [("20261231", 9400.0), ("2027-01-04", 9000.0),
                          ("2027-01-04", 9000.0), ("20270105", 9000.0),
                          ("2027-01-06", 9000.0), ("2027-01-07", 9000.0)]}
        result = analyze(records, dup)
        self.assertTrue(all(r["n_5d"] == 0 for r in result["combos"]))
        self.assertTrue(all(r["n_1d"] == 1 for r in result["combos"]))
        conflict = {"005930": [("2027-01-04", 9000.0),
                               ("2027-01-04", 9100.0)]}
        with self.assertRaises(ValueError):
            analyze(records, conflict)

    def test_e3_incomplete_combo_item_excluded(self):
        good = self._obs("2026-12-31T15:00:00+09:00", -6.0, 9400)
        bad = self._obs("2026-12-31T15:00:00+09:00", -6.0, 9400)
        bad["stock_code"] = "000660"
        bad["gate_shadow"] = {"combos":
                              bad["gate_shadow"]["combos"][:8]}
        prices = {code: [("2026-12-31", 9400.0)] +
                  [(f"2027-01-0{d}", 9870.0) for d in (4, 5, 6, 7, 8)]
                  for code in ("005930", "000660")}
        result = analyze([good, bad], prices)
        self.assertEqual(result["items"], 1)
        self.assertEqual(result["excluded_incomplete_items"], 1)
        self._assert_same_denominator(result)

    def test_e3_conclusion_requires_mature_diverged(self):
        def make(n_mature, n_total=20):
            records, prices = [], {}
            for i in range(n_total):
                code = f"{i:06d}"
                item = {"stock_code": code, "status": "pending"}
                records.append({
                    "record_type": "execution", "date": "2026-12-31",
                    "run_at": "2026-12-31T15:00:00+09:00",
                    "stock_code": code, "tranche": 1,
                    "planned_amount_krw": 500000, "dry_run": False,
                    "current_price": 9400, "change_pct": -6.0,
                    "gate_shadow": gate_shadow_verdicts(
                        item, "15:00",
                        {"price": 9400, "change_pct": -6.0})})
                days = (4, 5, 6, 7, 8) if i < n_mature else (4, 5)
                prices[code] = [("2026-12-31", 9400.0)] + \
                    [(f"2027-01-0{d}", 9000.0) for d in days]
            # 달력은 전체 합집합이라 미만기 종목도 시장 기준으로는
            # 만기 판정 뒤 stalled가 된다. 결론 기준 검증에는
            # 만기 갈림 수만 본다.
            return analyze(records, prices)
        r19 = make(19)
        self.assertTrue(r19["observation_ready"])
        self.assertEqual(r19["diverged_mature_5d"], 19)
        self.assertFalse(r19["conclusion_ready"])
        r20 = make(20)
        self.assertEqual(r20["diverged_mature_5d"], 20)
        self.assertTrue(r20["conclusion_ready"])
        by = {r["combo"]: r for r in r20["combos"]}
        self.assertTrue(by["-7/+7"]["conclusion_ready"])
        self.assertFalse(by["-3/+5"]["conclusion_ready"])
        self.assertIsNone(by["-5/+7"]["conclusion_ready"])
        self.assertEqual(by["-5/+7"]["diverged_vs_live"], 0)
        self._assert_same_denominator(r20)


    def test_e3_uncovered_and_weekend_calendar(self):
        records = [self._obs("2026-12-31T15:00:00+09:00", -6.0, 9400)]
        # 최근 가격만 받은 경우: 진입일이 달력에 없어 판정 불가.
        recent = {"005930": [(f"2027-02-0{d}", 9870.0)
                             for d in (1, 2, 3, 4, 5)]}
        result = analyze(records, recent)
        self.assertEqual(result["maturity_counts"]["5d"]["uncovered"], 1)
        self.assertTrue(all(r["n_5d"] == 0 for r in result["combos"]))
        # 주말 행 하나가 달력 전체를 오염시키므로 오류로 막는다.
        weekend = {"005930": [("2026-12-31", 9400.0),
                              ("2027-01-09", 9000.0)]}  # 토요일
        with self.assertRaises(ValueError):
            analyze(records, weekend)

    def test_e3_all_items_missing_same_combo_excluded(self):
        # 모든 항목이 같은 조합을 누락해도 기대 사양은 9개 고정.
        records = []
        for code in ("005930", "000660"):
            rec = self._obs("2026-12-31T15:00:00+09:00", -6.0, 9400)
            rec["stock_code"] = code
            rec["gate_shadow"] = {"combos":
                                  rec["gate_shadow"]["combos"][:8]}
            records.append(rec)
        result = analyze(records, {})
        self.assertEqual(result["items"], 0)
        self.assertEqual(result["excluded_incomplete_items"], 2)
        self.assertFalse(result["conclusion_ready"])
        # 오전 관측만 불완전해도 항목 전체가 제외된다.
        morning = self._obs("2026-12-31T11:00:00+09:00", -6.0, 9400)
        morning["gate_shadow"] = {"combos":
                                  morning["gate_shadow"]["combos"][:8]}
        afternoon = self._obs("2026-12-31T14:00:00+09:00", -1.0, 9900)
        self.assertEqual(replay([morning, afternoon]), {})


    def test_e3_empty_combos_observation_not_bypassed(self):
        afternoon = self._obs("2026-12-31T14:00:00+09:00", -1.0, 9900)
        for broken in ({"combos": []}, {}):
            morning = self._obs("2026-12-31T11:00:00+09:00", -6.0, 9400)
            morning["gate_shadow"] = broken
            self.assertEqual(replay([morning, afternoon]), {}, broken)
        # 키 자체가 없으면 의도적 미기록이라 오후 관측으로 재생된다.
        morning = self._obs("2026-12-31T11:00:00+09:00", -6.0, 9400)
        del morning["gate_shadow"]
        self.assertIn(("2026-12-31", "005930", 1),
                      replay([morning, afternoon]))


    def test_e3_calendar_gap_rejected(self):
        records = [self._obs("2026-12-31T15:00:00+09:00", -6.0, 9400)]
        gapped = {"005930": [("2026-12-31", 9400.0)] +
                  [(f"2027-01-{d}", 9870.0)
                   for d in (11, 12, 13, 14, 15)]}
        with self.assertRaises(ValueError):
            analyze(records, gapped)


if __name__ == "__main__":
    unittest.main()
