"""주문 접수/체결 원장 분리와 장중 이력 연결 테스트."""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from daily_run import (load_position_history,  # noqa: E402
                       load_reconciliation_holds, today_traded_codes)
from execution_window import (build_plan, execute_plan,
                              load_unresolved_buy_codes)  # noqa: E402
from intraday_check import (load_reconciliation_trigger_keys,  # noqa: E402
                            load_sold_trigger_keys)
from order_ledger import (OrderLockUnavailable, acceptance_fields,  # noqa: E402
                          append_order_intent, intent_fields,
                          order_submit_lock, unknown_fields)


def write_log(d, name, rows):
    with open(os.path.join(d, name), "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")


class TestOrderLedger(unittest.TestCase):
    def test_acceptance_is_not_fill(self):
        f = acceptance_fields({"return_code": "0"}, "buy")
        self.assertTrue(f["order_accepted"])
        self.assertEqual(f["fill_status"], "unconfirmed")
        self.assertIsNone(f["filled_qty"])
        self.assertIsNone(f["fill_price_krw"])

    def test_rejection_and_unknown(self):
        # 의미 미검증 비0 코드는 거부로 단정하지 않는다(A').
        f = acceptance_fields({"return_code": "1"}, "sell")
        self.assertIsNone(f["order_accepted"])
        self.assertEqual(f["fill_status"], "unknown")
        self.assertTrue(f["reconciliation_required"])
        u = unknown_fields("sell")
        self.assertIsNone(u["order_accepted"])
        self.assertEqual(u["fill_status"], "unknown")

    def test_strict_three_way_classification(self):
        for rc in (0, "0"):
            f = acceptance_fields({"return_code": rc, "ord_no": "1"}, "buy")
            self.assertIs(f["order_accepted"], True, rc)
        for resp in ({}, {"return_code": None}, {"return_code": ""},
                     {"return_code": "00"}, {"return_code": " 0"},
                     {"return_code": 0.0}, {"return_code": False},
                     {"return_code": True}, {"return_code": -1},
                     {"return_code": "1", "ord_no": "9"},
                     {"ord_no": "9", "return_msg": "주문완료"},
                     None, "ok", 0, []):
            f = acceptance_fields(resp, "buy")
            self.assertIsNone(f["order_accepted"], resp)
            self.assertEqual(f["ledger_stage"], "submission_unknown", resp)
            self.assertTrue(f["reconciliation_required"], resp)

    def test_unknown_consumers_hold_until_reconciliation(self):
        with tempfile.TemporaryDirectory() as d:
            write_log(d, "intraday-20270104.jsonl", [
                {"record_type": "execution", "date": "2027-01-04",
                 "run_at": "2027-01-04T10:30:00+09:00",
                 "stock_code": "005930", "ordered": False,
                 "order_side": "buy", "order_submitted": True,
                 "order_accepted": None, "return_msg": "완료"},
                {"record_type": "intraday", "date": "2027-01-04",
                 "run_at": "2027-01-04T11:00:00+09:00",
                 "stock_code": "000660", "reason_code": "sell_severity3",
                 "trigger_rcept_no": "20270104000001", "sold": False,
                 "order_side": "sell", "order_submitted": True,
                 "order_accepted": None, "return_msg": "완료"},
            ])
            bought, sold = today_traded_codes(d, "2027-01-04")
            self.assertEqual(bought, {"005930"})
            self.assertEqual(sold, {"000660"})
            buy_hold, sell_hold = load_reconciliation_holds(d, "2027-01-05")
            self.assertEqual(buy_hold, {"005930", "000660"})
            self.assertEqual(sell_hold, {"000660"})
            # 불명 트리거는 완료가 아니라 대조 필요로 분리된다.
            self.assertEqual(load_sold_trigger_keys(d), set())
            self.assertEqual(load_reconciliation_trigger_keys(d),
                             {"sev3:000660:20270104000001"})
            # 대조 기록이 남으면 보류가 풀린다.
            write_log(d, "intraday-20270105.jsonl", [
                {"record_type": "reconciliation", "date": "2027-01-05",
                 "run_at": "2027-01-05T09:00:00+09:00",
                 "stock_code": "005930", "order_side": "buy",
                 "reconciliation_resolved": True,
                 "reconciliation_outcome": "accepted"},
                {"record_type": "reconciliation", "date": "2027-01-05",
                 "run_at": "2027-01-05T09:01:00+09:00",
                 "stock_code": "000660", "order_side": "sell",
                 "trigger_key": "sev3:000660:20270104000001",
                 "reconciliation_resolved": True,
                 "reconciliation_outcome": "accepted"},
            ])
            buy_hold, sell_hold = load_reconciliation_holds(d, "2027-01-05")
            self.assertEqual((buy_hold, sell_hold), (set(), set()))
            self.assertEqual(load_reconciliation_trigger_keys(d), set())

    def test_unknown_buy_halts_remaining_buys(self):
        class Client:
            mock = True

            def __init__(self):
                self.orders = []

            def order(self, code, qty, price=0, side="buy", dry_run=True):
                self.orders.append(code)
                if len(self.orders) == 1:
                    return {"return_msg": "완료", "ord_no": "9"}
                return {"return_code": 0, "return_msg": "완료",
                        "ord_no": "10"}

        def decision(code):
            return {"record_type": "decision", "stock_code": code,
                    "corp_name": code, "band": "safe", "weight_pct": 10.0,
                    "blocked": False, "decision": "PASS",
                    "order_status": "dry_run", "order_amount_krw": 1_000_000,
                    "held": False, "short_term": {"decision": "PASS"},
                    "disclosure_events": []}

        plan = build_plan([decision("005930"), decision("000660")],
                          "2027-01-04")
        client = Client()
        quotes = {c: {"price": 100_000, "change_pct": -1.0}
                  for c in ("005930", "000660")}
        records = execute_plan(plan, "11:00", quotes=quotes, execute=True,
                               client=client, run_date="2027-01-04",
                               run_at="2027-01-04T11:00:00+09:00",
                               available_cash_krw=10_000_000)
        self.assertEqual(client.orders, ["005930"])
        self.assertIsNone(records[0]["order_accepted"])
        self.assertFalse(records[0]["ordered"])
        self.assertEqual(records[1]["action"], "WAIT")
        self.assertEqual(records[1]["reason_code"],
                         "unknown_order_reconciliation_halt")
        self.assertEqual(plan["items"][1]["status"], "pending")

    def test_recheck_holes(self):
        # list/dict return_code도 예외 없이 unknown
        for rc in ([], {}, ["0"]):
            f = acceptance_fields({"return_code": rc}, "buy")
            self.assertIsNone(f["order_accepted"], rc)
        with tempfile.TemporaryDirectory() as d:
            write_log(d, "intraday-20270104.jsonl", [
                {"record_type": "execution", "date": "2027-01-04",
                 "run_at": "2027-01-04T10:30:00+09:00",
                 "stock_code": "005930", "order_side": "buy",
                 "order_submitted": True, "order_accepted": None},
                {"record_type": "intraday", "date": "2027-01-04",
                 "run_at": "2027-01-04T11:00:00+09:00",
                 "stock_code": "005930", "reason_code": "sell_severity3",
                 "trigger_rcept_no": "20270104000001", "sold": False,
                 "order_side": "sell", "order_submitted": True,
                 "order_accepted": None},
            ])
            # 매수만 대조해도 sev3 매도 보류는 남는다(교차 해제 방지)
            write_log(d, "intraday-20270105.jsonl", [
                {"record_type": "reconciliation", "date": "2027-01-05",
                 "run_at": "2027-01-05T09:00:00+09:00",
                 "stock_code": "005930", "order_side": "buy",
                 "reconciliation_resolved": True,
                 "reconciliation_outcome": "not_submitted"},
            ])
            buy_hold, sell_hold = load_reconciliation_holds(d, "2027-01-05")
            self.assertEqual(buy_hold, {"005930"})  # sev3 쪽 잔존
            self.assertEqual(sell_hold, {"005930"})
            self.assertEqual(load_unresolved_buy_codes(d), set())
            # 결과 없는 해제 기록은 무효
            write_log(d, "intraday-20270106.jsonl", [
                {"record_type": "reconciliation", "date": "2027-01-06",
                 "run_at": "2027-01-06T09:00:00+09:00",
                 "stock_code": "005930", "order_side": "sell",
                 "reconciliation_resolved": True},
            ])
            self.assertEqual(load_reconciliation_holds(d, "2027-01-06")[1],
                             {"005930"})
            # sev3 접수 확인 대조는 90일 재진입 금지를 복원한다
            write_log(d, "intraday-20270107.jsonl", [
                {"record_type": "reconciliation", "date": "2027-01-07",
                 "run_at": "2027-01-07T09:00:00+09:00",
                 "stock_code": "005930", "order_side": "sell",
                 "reason_code": "sell_severity3",
                 "trigger_key": "sev3:005930:20270104000001",
                 "reconciliation_resolved": True,
                 "reconciliation_outcome": "accepted",
                 "reentry_ban_until": "2027-04-04"},
            ])
            self.assertEqual(load_reconciliation_holds(d, "2027-01-07"),
                             (set(), set()))
            _p, bans = load_position_history(d, "2027-01-08")
            self.assertEqual(bans, {"005930": "2027-04-04"})
        # 로그 전 종료: 계획 ordering만 남아도 unresolved로 잡힌다
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "plan-20270104.json"), "w") as f:
                json.dump({"plan_date": "2027-01-04",
                           "created_at": "2027-01-04T09:00:00+09:00",
                           "items": [{"stock_code": "000660",
                                      "status": "ordering"}]}, f)
            self.assertEqual(load_unresolved_buy_codes(d), {"000660"})


class TestIntradayHistory(unittest.TestCase):
    def test_intraday_buy_and_sev3_sell_connect(self):
        with tempfile.TemporaryDirectory() as d:
            write_log(d, "intraday-20261231.jsonl", [
                {"record_type": "execution", "date": "2026-12-31",
                 "run_at": "2026-12-31T10:30:00+09:00",
                 "stock_code": "005930", "ordered": True},
                {"record_type": "intraday", "date": "2026-12-31",
                 "run_at": "2026-12-31T11:00:00+09:00",
                 "stock_code": "000660", "reason_code": "sell_severity3",
                 "sold": True, "sell_qty": 3,
                 "reentry_ban_until": "2027-03-30"},
                # dry-run 계획과 응답 불확실은 금지를 만들지 않는다
                {"record_type": "intraday", "date": "2026-12-31",
                 "run_at": "2026-12-31T11:00:00+09:00",
                 "stock_code": "035420", "reason_code": "sell_severity3",
                 "sold": False, "sell_qty": 3,
                 "reentry_ban_until": "2027-03-30"},
                {"record_type": "sell", "date": "2026-12-31",
                 "run_at": "2026-12-31T09:30:00+09:00",
                 "stock_code": "068270", "reason_code": "sell_severity3",
                 "sold": False, "sell_qty": 1,
                 "sell_status": "sell_error",
                 "reentry_ban_until": "2027-03-30"},
            ])
            purchase, bans = load_position_history(d, "2027-01-01")
            self.assertEqual(purchase["005930"], "2026-12-31")
            self.assertEqual(bans, {"000660": "2027-03-30"})

    def test_unpaired_intent_holds_until_reconciliation(self):
        # 주문 전송 뒤 결과 기록 전에 죽은 경우: 의도만 남는다.
        with tempfile.TemporaryDirectory() as d:
            intent = {"date": "2027-01-04",
                      "run_at": "2027-01-04T10:00:00+09:00",
                      "stock_code": "000660",
                      "reason_code": "sell_severity3",
                      "trigger_rcept_no": "20270104000001",
                      "sell_qty": 2,
                      **intent_fields("sell", "intent-1")}
            write_log(d, "intraday-20270104.jsonl", [intent])
            buy_hold, sell_hold = load_reconciliation_holds(d, "2027-01-04")
            self.assertEqual(buy_hold, {"000660"})   # sev3 매수 보류
            self.assertEqual(sell_hold, {"000660"})
            self.assertEqual(load_reconciliation_trigger_keys(d),
                             {"sev3:000660:20270104000001"})
            _bought, sold = today_traded_codes(d, "2027-01-04")
            self.assertEqual(sold, {"000660"})
            # 대조 기록이 남으면 풀린다.
            write_log(d, "intraday-20270105.jsonl", [
                {"record_type": "reconciliation", "date": "2027-01-05",
                 "run_at": "2027-01-05T09:00:00+09:00",
                 "stock_code": "000660", "order_side": "sell",
                 "intent_id": "intent-1",
                 "trigger_key": "sev3:000660:20270104000001",
                 "reconciliation_resolved": True,
                 "reconciliation_outcome": "not_submitted"}])
            self.assertEqual(load_reconciliation_holds(d, "2027-01-05"),
                             (set(), set()))
            self.assertEqual(load_reconciliation_trigger_keys(d), set())

    def test_paired_intent_follows_outcome(self):
        with tempfile.TemporaryDirectory() as d:
            intent = {"date": "2027-01-04",
                      "run_at": "2027-01-04T10:00:00+09:00",
                      "stock_code": "000660",
                      "reason_code": "sell_severity3",
                      "trigger_rcept_no": "20270104000001",
                      "sell_qty": 2,
                      **intent_fields("sell", "intent-2")}
            accepted = {"record_type": "intraday", "date": "2027-01-04",
                        "run_at": "2027-01-04T10:00:01+09:00",
                        "stock_code": "000660",
                        "reason_code": "sell_severity3",
                        "trigger_rcept_no": "20270104000001",
                        "sold": True, "intent_id": "intent-2",
                        **acceptance_fields({"return_code": 0}, "sell")}
            write_log(d, "intraday-20270104.jsonl", [intent, accepted])
            # 접수된 매도는 보류가 아니라 완료다.
            self.assertEqual(load_reconciliation_holds(d, "2027-01-04"),
                             (set(), set()))
            self.assertEqual(load_reconciliation_trigger_keys(d), set())
            # 결과가 불명이면 결과 기록 쪽에서 보류가 생긴다.
            unknown = dict(accepted, sold=False,
                           **unknown_fields("sell"))
            write_log(d, "intraday-20270104.jsonl", [intent, unknown])
            buy_hold, sell_hold = load_reconciliation_holds(d, "2027-01-04")
            self.assertEqual((buy_hold, sell_hold),
                             ({"000660"}, {"000660"}))

    def test_order_submit_lock_excludes_second_holder(self):
        with tempfile.TemporaryDirectory() as d:
            with order_submit_lock(d, timeout=1.0):
                with self.assertRaises(OrderLockUnavailable):
                    with order_submit_lock(d, timeout=0.1):
                        pass
            # 해제 뒤에는 다시 잡을 수 있다.
            with order_submit_lock(d, timeout=0.1):
                pass

    def test_cross_side_reconciliation_does_not_pair_intent(self):
        # 매수 대조가 같은 intent_id로 sev3 매도 보류를 지우면 안 된다.
        with tempfile.TemporaryDirectory() as d:
            intent = {"date": "2027-01-04",
                      "run_at": "2027-01-04T10:00:00+09:00",
                      "stock_code": "000660",
                      "reason_code": "sell_severity3",
                      "trigger_rcept_no": "20270104000001",
                      "sell_qty": 2,
                      **intent_fields("sell", "intent-3")}
            cross = {"record_type": "reconciliation",
                     "date": "2027-01-04",
                     "run_at": "2027-01-04T11:00:00+09:00",
                     "stock_code": "000660", "order_side": "buy",
                     "intent_id": "intent-3",
                     "reconciliation_resolved": True,
                     "reconciliation_outcome": "accepted"}
            write_log(d, "intraday-20270104.jsonl", [intent, cross])
            buy_hold, sell_hold = load_reconciliation_holds(d, "2027-01-04")
            self.assertEqual(sell_hold, {"000660"})
            self.assertIn("000660", buy_hold)
            # 사유 없는 매도 대조 accepted는 의도의 sev3를 승계해
            # 재진입 금지를 만든다.
            sell_res = dict(cross, order_side="sell")
            write_log(d, "intraday-20270104.jsonl", [intent, sell_res])
            self.assertEqual(load_reconciliation_holds(d, "2027-01-04"),
                             (set(), set()))
            _p, bans = load_position_history(d, "2027-01-05")
            self.assertIn("000660", bans)

    def test_intent_append_after_truncated_tail_is_readable(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "intraday-20270104.jsonl")
            with open(path, "w", encoding="utf-8") as f:
                f.write('{"x":')  # 강제 종료로 잘린 마지막 줄
            intent = {"date": "2027-01-04",
                      "run_at": "2027-01-04T10:00:00+09:00",
                      "stock_code": "000660",
                      "reason_code": "sell_severity3",
                      "trigger_rcept_no": "20270104000001",
                      "sell_qty": 2,
                      **intent_fields("sell", "intent-4")}
            self.assertTrue(append_order_intent(
                d, "intraday-20270104.jsonl", intent))
            buy_hold, sell_hold = load_reconciliation_holds(d, "2027-01-04")
            self.assertEqual((buy_hold, sell_hold),
                             ({"000660"}, {"000660"}))

    def test_accepted_reconciliation_restores_done_state(self):
        # 사유 없는 accepted 대조도 완료 상태가 복원돼 재전송을 막는다.
        from daily_run import today_full_sold_codes
        with tempfile.TemporaryDirectory() as d:
            intent = {"date": "2027-01-04",
                      "run_at": "2027-01-04T10:00:00+09:00",
                      "stock_code": "000660",
                      "reason_code": "sell_severity3",
                      "trigger_rcept_no": "20270104000001",
                      "trigger_key": "sev3:000660:20270104000001",
                      "sell_qty": 2,
                      **intent_fields("sell", "intent-5")}
            res = {"record_type": "reconciliation",
                   "date": "2027-01-04",
                   "run_at": "2027-01-04T11:00:00+09:00",
                   "stock_code": "000660", "order_side": "sell",
                   "intent_id": "intent-5",
                   "reconciliation_resolved": True,
                   "reconciliation_outcome": "accepted"}
            write_log(d, "intraday-20270104.jsonl", [intent, res])
            self.assertEqual(load_reconciliation_holds(d, "2027-01-04"),
                             (set(), set()))
            _b, sold = today_traded_codes(d, "2027-01-04")
            self.assertEqual(sold, {"000660"})
            self.assertEqual(today_full_sold_codes(d, "2027-01-04"),
                             {"000660"})
            self.assertEqual(load_sold_trigger_keys(d),
                             {"sev3:000660:20270104000001"})
            # 다른 ID 대조는 원래 의도 보류를 지우지 못한다.
            write_log(d, "intraday-20270104.jsonl",
                      [intent, dict(res, intent_id="other",
                                    reconciliation_outcome="not_submitted")])
            buy_hold, sell_hold = load_reconciliation_holds(d, "2027-01-04")
            self.assertEqual(sell_hold, {"000660"})
            self.assertIn("000660", buy_hold)
            # 충돌 결과(accepted+rejected)도 보류 유지.
            write_log(d, "intraday-20270104.jsonl",
                      [intent, res,
                       dict(res, reconciliation_outcome="rejected",
                            run_at="2027-01-04T12:00:00+09:00")])
            _bh, sell_hold = load_reconciliation_holds(d, "2027-01-04")
            self.assertEqual(sell_hold, {"000660"})

    def test_unknown_outcome_then_reconciliation_clears(self):
        # 불명 결과 뒤 ID 맞는 대조는 정상 전이라 보류가 풀리고,
        # ID 없는 대조는 풀지 못한다(H7/H8).
        with tempfile.TemporaryDirectory() as d:
            intent = {"date": "2027-01-04",
                      "run_at": "2027-01-04T10:00:00+09:00",
                      "stock_code": "000660",
                      "reason_code": "sell_severity3",
                      "trigger_rcept_no": "20270104000001",
                      "trigger_key": "sev3:000660:20270104000001",
                      "sell_qty": 2,
                      **intent_fields("sell", "intent-6")}
            unknown = {"record_type": "intraday", "date": "2027-01-04",
                       "run_at": "2027-01-04T10:00:01+09:00",
                       "stock_code": "000660",
                       "reason_code": "sell_severity3",
                       "trigger_rcept_no": "20270104000001",
                       "sold": False, "intent_id": "intent-6",
                       **unknown_fields("sell")}
            res = {"record_type": "reconciliation",
                   "date": "2027-01-04",
                   "run_at": "2027-01-04T11:00:00+09:00",
                   "stock_code": "000660", "order_side": "sell",
                   "intent_id": "intent-6",
                   "reconciliation_resolved": True,
                   "reconciliation_outcome": "accepted"}
            write_log(d, "intraday-20270104.jsonl",
                      [intent, unknown, res])
            self.assertEqual(load_reconciliation_holds(d, "2027-01-04"),
                             (set(), set()))
            # ID 없는 대조로는 풀리지 않는다.
            write_log(d, "intraday-20270104.jsonl",
                      [intent, unknown,
                       {k: v for k, v in res.items()
                        if k != "intent_id"}])
            buy_hold, sell_hold = load_reconciliation_holds(d, "2027-01-04")
            self.assertEqual(sell_hold, {"000660"})
            self.assertIn("000660", buy_hold)

    def test_wrong_code_reconciliation_makes_no_done_trigger(self):
        with tempfile.TemporaryDirectory() as d:
            intent = {"date": "2027-01-04",
                      "run_at": "2027-01-04T10:00:00+09:00",
                      "stock_code": "005930",
                      "reason_code": "sell_severity3",
                      "trigger_rcept_no": "20270104000001",
                      "trigger_key": "sev3:005930:20270104000001",
                      "sell_qty": 2,
                      **intent_fields("sell", "intent-7")}
            unknown = {"record_type": "intraday", "date": "2027-01-04",
                       "run_at": "2027-01-04T10:00:01+09:00",
                       "stock_code": "005930",
                       "reason_code": "sell_severity3",
                       "trigger_rcept_no": "20270104000001",
                       "sold": False, "intent_id": "intent-7",
                       **unknown_fields("sell")}
            wrong = {"record_type": "reconciliation",
                     "date": "2027-01-04",
                     "run_at": "2027-01-04T11:00:00+09:00",
                     "stock_code": "000660", "order_side": "sell",
                     "intent_id": "intent-7",
                     "reconciliation_resolved": True,
                     "reconciliation_outcome": "accepted"}
            write_log(d, "intraday-20270104.jsonl",
                      [intent, unknown, wrong])
            self.assertEqual(load_sold_trigger_keys(d), set())
            self.assertEqual(load_reconciliation_trigger_keys(d),
                             {"sev3:005930:20270104000001"})
            _bh, sell_hold = load_reconciliation_holds(d, "2027-01-04")
            self.assertEqual(sell_hold, {"005930"})
            from daily_run import today_full_sold_codes
            self.assertNotIn("000660",
                             today_full_sold_codes(d, "2027-01-04"))
            _p, bans = load_position_history(d, "2027-01-04")
            self.assertNotIn("000660", bans)


if __name__ == "__main__":
    unittest.main()
