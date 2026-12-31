import json
import os
import sys
import tempfile
import unittest
from datetime import date

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from config import (NO_TRADE_MIN_AMOUNT_KRW,  # noqa: E402
                    NO_TRADE_WEIGHT_GAP_PCT, SEAT_AMOUNT_KRW, SEAT_PCT)
from daily_run import run_daily  # noqa: E402
from sell_rules import evaluate_holding, plan_sells  # noqa: E402
from summary import load_logs, summarize  # noqa: E402

TODAY = date(2026, 12, 30)
HOLDING = {"stock_code": "005930", "corp_name": "삼성전자", "qty": 10}
# 축소 계산 가능 보유: 평가액 200만원(현재 20%), 정상 목표 20% -> 목표 10%
REDUCE_HOLDING = dict(HOLDING, qty=20, eval_amount=2_000_000)
REDUCE_KW = {"capital_krw": 10_000_000, "normal_target_weight_pct": 20.0}


def score(band, z2=1.0, impairment=0.0):
    return {"band": band, "z2": z2, "impairment_pct": impairment,
            "bsns_year": 2025, "companies": {"corp_name": "삼성전자"}}


def disclosure(warning=0, events=None):
    return {"warning": warning, "reason": "테스트", "events": events or []}


def sev3_event(days_ago=5):
    from datetime import timedelta
    dt = (TODAY - timedelta(days=days_ago)).isoformat()
    return {"event_type": "rehab", "severity": 3, "event_dt": dt,
            "rcept_no": "20261225000001"}


class EvaluateHoldingTest(unittest.TestCase):
    def test_critical_sells_all(self):
        p = evaluate_holding(HOLDING, score("critical", -10, 150),
                             disclosure(), today=TODAY)
        self.assertEqual(p["decision"], "SELL_ALL")
        self.assertEqual(p["sell_qty"], 10)
        self.assertEqual(p["target_factor"], 0.0)
        self.assertEqual(p["reason_code"], "sell_critical")

    def test_distress_sells_all(self):
        p = evaluate_holding(HOLDING, score("distress", -1),
                             disclosure(), today=TODAY)
        self.assertEqual(p["decision"], "SELL_ALL")
        self.assertEqual(p["reason_code"], "sell_distress")

    def test_severity3_recent_sells_all_even_if_safe(self):
        p = evaluate_holding(HOLDING, score("safe", 5),
                             disclosure(2, [sev3_event(5)]), today=TODAY)
        self.assertEqual(p["decision"], "SELL_ALL")
        self.assertEqual(p["reason_code"], "sell_severity3")

    def test_severity3_old_does_not_sell_all(self):
        # 31일 전 severity 3은 전량 매도 아님. 경고 2단계면 절반 축소.
        p = evaluate_holding(REDUCE_HOLDING, score("safe", 5),
                             disclosure(2, [sev3_event(31)]), today=TODAY,
                             **REDUCE_KW)
        self.assertEqual(p["decision"], "REDUCE")

    def test_warning2_reduces_to_half_of_normal_target(self):
        p = evaluate_holding(REDUCE_HOLDING, score("safe", 5),
                             disclosure(2), today=TODAY, **REDUCE_KW)
        self.assertEqual(p["decision"], "REDUCE")
        self.assertEqual(p["sell_qty"], 10)
        self.assertEqual(p["target_factor"], 0.5)

    def test_reduce_exact_integer_boundary_no_extra_share(self):
        # 자본 1,000만원, 정상 목표 5% -> 축소 목표 2.5%(25만원).
        # 주가 1만원이면 25주 보유가 목표라 31주 보유는 6주만 판다.
        # 부동소수점으로 6.000000000000001이 돼 7주 팔던 오류 방지.
        holding = dict(HOLDING, qty=31, eval_amount=310_000)
        p = evaluate_holding(holding, score("safe", 5), disclosure(2),
                             today=TODAY, capital_krw=10_000_000,
                             normal_target_weight_pct=5.0)
        self.assertEqual(p["decision"], "REDUCE")
        self.assertEqual(p["sell_qty"], 6)

    def test_warning2_without_normal_target_holds_with_alert(self):
        # 정상 목표가 없으면 폴백 절반 축소 없이 HOLD+경보
        p = evaluate_holding(REDUCE_HOLDING, score("safe", 5),
                             disclosure(2), today=TODAY,
                             capital_krw=10_000_000)
        self.assertEqual(p["decision"], "HOLD")
        self.assertEqual(p["sell_qty"], 0)
        self.assertTrue(p["alert"])
        self.assertTrue(p["alert_reasons"])
        self.assertEqual(p["reason_code"],
                         "hold_no_normal_target_alert")

    def test_warning1_holds(self):
        p = evaluate_holding(HOLDING, score("grey", 1),
                             disclosure(1), today=TODAY)
        self.assertEqual(p["decision"], "HOLD")
        self.assertEqual(p["sell_qty"], 0)

    def test_defer_alone_does_not_sell(self):
        st = {"decision": "DEFER",
              "indicators": {"drawdown_60d_pct": -10.0}}
        p = evaluate_holding(HOLDING, score("safe", 5), disclosure(),
                             short_term=st, today=TODAY)
        self.assertEqual(p["decision"], "HOLD")
        self.assertIn("패닉 매도 방지", p["reasons"][0])

    def test_drawdown_grey_halves_but_safe_holds(self):
        st = {"decision": "DEFER",
              "indicators": {"drawdown_60d_pct": -35.0}}
        grey = evaluate_holding(REDUCE_HOLDING, score("grey", 1),
                                disclosure(), short_term=st, today=TODAY,
                                **REDUCE_KW)
        self.assertEqual(grey["decision"], "REDUCE")
        self.assertEqual(grey["reason_code"], "reduce_drawdown_grey")
        safe = evaluate_holding(REDUCE_HOLDING, score("safe", 5),
                                disclosure(), short_term=st, today=TODAY,
                                **REDUCE_KW)
        self.assertEqual(safe["decision"], "HOLD")

    def test_no_data_never_sells_except_stale_severity3(self):
        # 점수 없음/unknown이어도 severity 3 공시는 의무 전량 매도
        for band in (None, "unknown"):
            p = evaluate_holding(HOLDING, score(band) if band else None,
                                 disclosure(2, [sev3_event(1)]),
                                 today=TODAY)
            self.assertEqual(p["decision"], "SELL_ALL", band)
            self.assertEqual(p["reason_code"], "sell_severity3", band)
            self.assertEqual(p["sell_qty"], 10, band)
        # severity 3이 없으면 점수 없음/unknown은 팔지 않는다
        for band in (None, "unknown"):
            p = evaluate_holding(HOLDING, score(band) if band else None,
                                 disclosure(2), today=TODAY)
            self.assertEqual(p["decision"], "HOLD", band)
            self.assertEqual(p["sell_qty"], 0, band)
        # stale 점수여도 severity 3 공시는 의무 전량 매도
        p = evaluate_holding(HOLDING, score("stale"),
                             disclosure(2, [sev3_event(1)]), today=TODAY)
        self.assertEqual(p["decision"], "SELL_ALL")
        self.assertEqual(p["reason_code"], "sell_severity3")
        self.assertTrue(p["mandatory"])
        self.assertEqual(p["sell_qty"], 10)
        # stale인데 severity 3이 없으면 팔지 않는다
        p = evaluate_holding(HOLDING, score("stale"), disclosure(2),
                             today=TODAY)
        self.assertEqual(p["decision"], "HOLD")
        self.assertEqual(p["sell_qty"], 0)
        # 공시 조회 실패여도 critical/distress 의무 매도는 멈추지 않는다
        for band in ("critical", "distress"):
            p = evaluate_holding(HOLDING, score(band, -10, 150),
                                 disclosure(), data_error="공시 조회 실패",
                                 today=TODAY)
            self.assertEqual(p["decision"], "SELL_ALL", band)
            self.assertTrue(p["mandatory"], band)
        # 의무 사유가 없으면 공시 실패 시 축소하지 않는다
        p = evaluate_holding(HOLDING, score("safe", 5), disclosure(2),
                             data_error="공시 조회 실패", today=TODAY)
        self.assertEqual(p["decision"], "HOLD")
        self.assertEqual(p["reason_code"], "no_sell_data_error")
        # 현재가 조회 실패도 의무 매도를 막지 않는다
        p = evaluate_holding(HOLDING, score("critical", -10, 150),
                             disclosure(),
                             data_error="현재가 조회 실패: 429",
                             data_error_blocks_mandatory=True,
                             today=TODAY)
        self.assertEqual(p["decision"], "SELL_ALL")
        # stale 표지 + 자본잠식 50% 이상은 critical 먼저
        p = evaluate_holding(HOLDING, score("stale", 3.0, 80.0),
                             disclosure(), today=TODAY)
        self.assertEqual(p["decision"], "SELL_ALL")
        self.assertEqual(p["reason_code"], "sell_critical")
        self.assertEqual(p["band"], "critical")

    def test_half_of_one_share_holds(self):
        p = evaluate_holding({"stock_code": "005930", "qty": 1},
                             score("safe", 5), disclosure(2), today=TODAY)
        self.assertEqual(p["decision"], "HOLD")
        self.assertEqual(p["sell_qty"], 0)


class PlanSellsTest(unittest.TestCase):
    def test_mandatory_sells_exempt_from_daily_cap(self):
        holdings = [{"stock_code": f"00000{i}", "qty": 20,
                     "eval_amount": 2_000_000} for i in range(7)]
        scores = {f"00000{i}": score("safe", 5) for i in range(7)}
        # 앞 2개는 경고 2(축소), 뒤 5개는 distress(의무 전량)
        disclosures = {f"00000{i}": disclosure(2) for i in range(2)}
        for i in range(2, 7):
            scores[f"00000{i}"] = score("distress", -1)
        plans = plan_sells(holdings, scores, disclosures=disclosures,
                           today=TODAY, capital_krw=10_000_000,
                           normal_targets={f"00000{i}": 20.0
                                           for i in range(7)})
        active = [p for p in plans if p["sell_qty"] > 0]
        # 의무 매도 5개는 상한 예외, 축소 2개도 상한 5 안이라 전부 실행
        self.assertEqual(len(active), 7)
        self.assertEqual(sum(1 for p in active if p["mandatory"]), 5)
        self.assertFalse(any(p["deferred_cap"] for p in plans))

    def test_reduce_cap_defers_beyond_five(self):
        holdings = [{"stock_code": f"00000{i}", "qty": 20,
                     "eval_amount": 2_000_000} for i in range(7)]
        scores = {f"00000{i}": score("safe", 5) for i in range(7)}
        disclosures = {f"00000{i}": disclosure(2) for i in range(7)}
        plans = plan_sells(holdings, scores, disclosures=disclosures,
                           today=TODAY, capital_krw=10_000_000,
                           normal_targets={f"00000{i}": 20.0
                                           for i in range(7)})
        active = [p for p in plans if p["sell_qty"] > 0]
        self.assertEqual(len(active), 5)
        deferred = [p for p in plans if p["deferred_cap"]]
        self.assertEqual(len(deferred), 2)
        self.assertTrue(all(p["planned_sell_qty"] == 10 for p in deferred))


class TargetWeightTest(unittest.TestCase):
    # 원금 1000만원, 보유 평가액 200만원(20%), 정상 목표 20%
    HOLD = {"stock_code": "005930", "corp_name": "삼성전자", "qty": 20,
            "eval_amount": 2_000_000}

    def test_warning2_reduces_to_half_of_normal_target(self):
        p = evaluate_holding(self.HOLD, score("safe", 5), disclosure(2),
                             today=TODAY, capital_krw=10_000_000,
                             normal_target_weight_pct=20.0)
        self.assertEqual(p["decision"], "REDUCE")
        self.assertEqual(p["target_weight_pct"], 10.0)
        self.assertEqual(p["sell_qty"], 10)  # 20% -> 10%

    def test_no_repeat_halving_when_already_at_target(self):
        # 이미 목표(10%)까지 줄어든 상태면 다음 날 또 절반 팔지 않는다
        hold = dict(self.HOLD, qty=10, eval_amount=1_000_000)
        p = evaluate_holding(hold, score("safe", 5), disclosure(2),
                             today=TODAY, capital_krw=10_000_000,
                             normal_target_weight_pct=20.0)
        self.assertEqual(p["decision"], "HOLD")
        self.assertEqual(p["sell_qty"], 0)
        self.assertEqual(p["reason_code"], "already_at_target")

    def test_no_trade_band_derived_from_seat(self):
        # 무거래 하한은 자리 기준의 10% 파생값이어야 한다
        self.assertEqual(NO_TRADE_WEIGHT_GAP_PCT, SEAT_PCT * 0.1)
        self.assertEqual(NO_TRADE_MIN_AMOUNT_KRW, SEAT_AMOUNT_KRW // 10)

    def test_no_trade_band_small_gap(self):
        # 현재 10.4%, 목표 10% -> 차이 0.4%p < 0.5%p, 거래 없음
        hold = dict(self.HOLD, qty=104, eval_amount=1_040_000)
        p = evaluate_holding(hold, score("safe", 5), disclosure(2),
                             today=TODAY, capital_krw=10_000_000,
                             normal_target_weight_pct=20.0)
        self.assertEqual(p["decision"], "HOLD")
        self.assertTrue(p["no_trade"])
        self.assertEqual(p["reason_code"], "no_trade_band")

    def test_no_trade_band_small_amount(self):
        # 차이 1.5%p지만 원금이 작아 매도 금액 3만원 < 5만원
        hold = {"stock_code": "005930", "qty": 23,
                "eval_amount": 230_000}
        p = evaluate_holding(hold, score("safe", 5), disclosure(2),
                             today=TODAY, capital_krw=2_000_000,
                             normal_target_weight_pct=20.0)
        # 현재 11.5%, 목표 10%, 차이 1.5%p, 금액 3만원
        self.assertEqual(p["decision"], "HOLD")
        self.assertTrue(p["no_trade"])

    def test_grey_sized_reduce_is_not_blocked_by_no_trade_band(self):
        # grey 정상 목표 1.6%를 절반으로 줄이면 차이 0.8%p,
        # 금액 8만원이라 옛 하한(1%p/20만원)에는 막혔지만
        # 자리 파생 하한(0.5%p/5만원)에서는 축소가 실행돼야 한다
        hold = {"stock_code": "005930", "qty": 160,
                "eval_amount": 160_000}
        p = evaluate_holding(hold, score("grey", 0.5), disclosure(2),
                             today=TODAY, capital_krw=10_000_000,
                             normal_target_weight_pct=1.6)
        self.assertEqual(p["decision"], "REDUCE")
        self.assertFalse(p["no_trade"])
        self.assertEqual(p["sell_qty"], 80)

    def test_mandatory_ignores_no_trade_band(self):
        hold = dict(self.HOLD, qty=1, eval_amount=50_000)
        p = evaluate_holding(hold, score("critical", -10, 150),
                             disclosure(), today=TODAY,
                             capital_krw=10_000_000,
                             normal_target_weight_pct=20.0)
        self.assertEqual(p["decision"], "SELL_ALL")
        self.assertTrue(p["mandatory"])
        self.assertEqual(p["sell_qty"], 1)


class Severity3PurchaseDateTest(unittest.TestCase):
    def test_event_after_purchase_sells_even_after_30_days(self):
        hold = dict(HOLDING, purchase_date="2026-11-01")
        p = evaluate_holding(hold, score("safe", 5),
                             disclosure(2, [sev3_event(45)]), today=TODAY)
        self.assertEqual(p["decision"], "SELL_ALL")
        self.assertEqual(p["reason_code"], "sell_severity3")
        self.assertTrue(p["mandatory"])
        # 재진입 금지 90일 기록
        self.assertEqual(p["reentry_ban_until"], "2027-03-30")

    def test_event_before_purchase_does_not_force_sell(self):
        hold = dict(HOLDING, purchase_date="2026-12-29")
        p = evaluate_holding(hold, score("safe", 5),
                             disclosure(0, [sev3_event(5)]), today=TODAY)
        self.assertEqual(p["decision"], "HOLD")


class ReviewOnlyLossTest(unittest.TestCase):
    def test_minus20_is_review_record_not_sell(self):
        hold = dict(HOLDING, profit_rate_pct=-25.0)
        p = evaluate_holding(hold, score("safe", 5), disclosure(),
                             today=TODAY)
        self.assertEqual(p["decision"], "HOLD")
        self.assertEqual(p["sell_qty"], 0)
        self.assertTrue(p["review_required"])
        self.assertTrue(p["review_reasons"])

    def test_profit_no_review(self):
        hold = dict(HOLDING, profit_rate_pct=15.0)
        p = evaluate_holding(hold, score("safe", 5), disclosure(),
                             today=TODAY)
        self.assertFalse(p["review_required"])


class FakeClient:
    mock = True

    def __init__(self, price=100_000):
        self.price = price
        self.orders = []  # (code, qty, side)

    def stock_info(self, code):
        return {"cur_prc": str(-self.price)}

    def order(self, code, qty, price=0, side="buy", dry_run=True):
        self.orders.append((code, qty, side))
        return {"return_code": 0,
                "return_msg": f"모의투자 {side}주문완료",
                "ord_no": "0000002"}


SCORES = {
    "005930": score("safe", 7.97),
    "000660": score("grey", 0.5),
    "341170": score("critical", -17.42, 167.2),
}
CODES = ["005930", "000660", "341170"]


class DailySellIntegrationTest(unittest.TestCase):
    def test_sell_before_buy_and_no_same_day_rebuy(self):
        client = FakeClient()
        holdings = [{"stock_code": "341170", "corp_name": "퓨쳐메디신",
                     "qty": 4}]
        with tempfile.TemporaryDirectory() as d:
            records = run_daily(CODES, scores=SCORES, holdings=holdings,
                                execute=True, plan_only=True,
                                client=client, log_dir=d,
                                run_date="2026-12-30",
                                disclosure_warnings={},
                                short_term_results={})
            # 매도 기록이 먼저, 매도 주문이 매수 주문보다 먼저
            self.assertEqual(records[0]["record_type"], "sell")
            self.assertEqual(client.orders[0], ("341170", 4, "sell"))
            sell = records[0]
            self.assertTrue(sell["sold"])
            self.assertEqual(sell["decision"], "SELL_ALL")
            decisions = {r["stock_code"]: r for r in records
                         if r["record_type"] == "decision"}
            self.assertEqual(decisions["341170"]["sell"]["decision"],
                             "SELL_ALL")
            # 판 종목은 그날 다시 사지 않는다
            self.assertNotIn(("341170", "buy"),
                             {(c, s) for c, _q, s in client.orders})
            self.assertEqual(decisions["005930"]["order_status"],
                             "planned")  # 매수는 계획만, 직접 주문 없음
            # 로그와 summary 집계
            s = summarize(load_logs(d))
            self.assertEqual(s["total_decisions"], 3)
            self.assertEqual(s["sell_check_count"], 1)
            self.assertEqual(s["sell_planned_count"], 1)
            self.assertEqual(s["sell_count"], 1)
            self.assertEqual(s["sold_stocks"][0]["stock_code"], "341170")
            with open(os.path.join(d, "decisions-20261230.jsonl"),
                      encoding="utf-8") as fh:
                lines = [json.loads(line) for line in fh]
            # 주문 전 의도 기록이 먼저, 결과 기록이 짝으로 뒤에 온다.
            self.assertEqual(lines[0]["record_type"], "order_intent")
            sell_line = next(r for r in lines
                             if r["record_type"] == "sell")
            self.assertEqual(lines[0]["intent_id"],
                             sell_line["intent_id"])

    def test_dry_run_plans_sell_without_order(self):
        client = FakeClient()
        holdings = [{"stock_code": "005930", "corp_name": "삼성전자",
                     "qty": 10, "eval_amount": 2_000_000}]
        records = run_daily(CODES, scores=SCORES, holdings=holdings,
                            execute=False, client=client, log_dir=None,
                            run_date="2026-12-30",
                            disclosure_warnings={
                                "005930": disclosure(2)},
                            short_term_results={})
        sell = records[0]
        self.assertEqual(sell["decision"], "REDUCE")
        # 정상 목표가 자리 기준 5%라 20% 보유는 경고 축소로
        # 목표의 절반(2.5%)까지 9주 줄인다
        self.assertEqual(sell["sell_qty"], 9)
        self.assertEqual(sell["sell_status"], "dry_run")
        self.assertFalse(sell["sold"])
        self.assertEqual(client.orders, [])
        decisions = {r["stock_code"]: r for r in records
                     if r["record_type"] == "decision"}
        self.assertEqual(decisions["005930"]["order_status"],
                         "skip_sold_today")

    def test_held_safe_stock_holds_and_skips_buy(self):
        holdings = [{"stock_code": "005930", "corp_name": "삼성전자",
                     "qty": 3}]
        records = run_daily(CODES, scores=SCORES, holdings=holdings,
                            log_dir=None, run_date="2026-12-30",
                            disclosure_warnings={},
                            short_term_results={})
        self.assertEqual(records[0]["decision"], "HOLD")
        decisions = {r["stock_code"]: r for r in records
                     if r["record_type"] == "decision"}
        self.assertEqual(decisions["005930"]["order_status"], "skip_held")

    def test_sell_failure_recorded_not_fatal(self):
        class BrokenSell(FakeClient):
            def order(self, code, qty, price=0, side="buy", dry_run=True):
                if side == "sell":
                    raise RuntimeError("매도 거부")
                return super().order(code, qty, price, side, dry_run)
        client = BrokenSell()
        holdings = [{"stock_code": "341170", "qty": 2}]
        records = run_daily(CODES, scores=SCORES, holdings=holdings,
                            execute=True, plan_only=True, client=client,
                            log_dir=None,
                            run_date="2026-12-30",
                            disclosure_warnings={},
                            short_term_results={})
        self.assertEqual(records[0]["sell_status"], "sell_error")
        self.assertIn("매도 거부", records[0]["sell_error"])
        decisions = {r["stock_code"]: r for r in records
                     if r["record_type"] == "decision"}
        self.assertEqual(decisions["005930"]["order_status"],
                         "planned")  # 매수 계획은 계속

    def test_reentry_ban_blocks_buy(self):
        records = run_daily(CODES, scores=SCORES, holdings=[],
                            log_dir=None, run_date="2026-12-30",
                            disclosure_warnings={}, short_term_results={},
                            reentry_bans={"005930": "2027-03-30"})
        decisions = {r["stock_code"]: r for r in records
                     if r["record_type"] == "decision"}
        self.assertEqual(decisions["005930"]["order_status"],
                         "skip_reentry_ban")
        self.assertEqual(decisions["005930"]["weight_pct"], 0.0)
        self.assertEqual(decisions["005930"]["reentry_ban_until"],
                         "2027-03-30")


if __name__ == "__main__":
    unittest.main()
