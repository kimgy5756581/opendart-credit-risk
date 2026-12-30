import json
import os
import sys
import unittest
import urllib.error

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from guardrail import decide  # noqa: E402
from kiwoom_client import KiwoomClient  # noqa: E402
from risk_budget import allocate, normalize_warning, risk_units  # noqa: E402

SCORES = {
    "005930": {"band": "safe", "z2": 7.97, "impairment_pct": -10.0,
               "bsns_year": 2025, "companies": {"corp_name": "삼성전자"}},
    "341170": {"band": "critical", "z2": -17.42, "impairment_pct": 167.2,
               "bsns_year": 2025, "companies": {"corp_name": "퓨쳐메디신"}},
    "000001": {"band": "distress", "z2": -1.2, "impairment_pct": 10.0,
               "bsns_year": 2025, "companies": {"corp_name": "테스트"}},
    "000002": {"band": "stale", "z2": 3.0, "impairment_pct": 0.0,
               "bsns_year": 2022, "companies": {"corp_name": "오래된기업"}},
}


class GuardrailTest(unittest.TestCase):
    def test_pass_and_block(self):
        r = decide(["005930", "341170", "000001", "000002", "999999"], SCORES)
        self.assertEqual([p["stock_code"] for p in r["pass"]], ["005930"])
        self.assertEqual({b["stock_code"] for b in r["block"]},
                         {"341170", "000001", "000002", "999999"})

    def test_block_reason_has_numbers(self):
        r = decide(["341170"], SCORES)
        self.assertIn("critical", r["block"][0]["reason"])
        self.assertIn("167.2", r["block"][0]["reason"])

    def test_reason_codes(self):
        r = decide(["005930", "341170", "000001", "000002", "999999"], SCORES)
        codes = {x["stock_code"]: x["reason_code"]
                 for x in r["pass"] + r["block"]}
        self.assertEqual(codes, {
            "005930": "pass_safe",
            "341170": "critical_impairment",
            "000001": "distress_score",
            "000002": "stale",
            "999999": "no_score",
        })

    def test_snapshot_stale_warning(self):
        from datetime import date
        # 3일 초과 스냅샷으로는 신규 매수하지 않는다.
        scores = {"005930": dict(SCORES["005930"],
                                 snapshot_date="2026-12-20")}
        r = decide(["005930"], scores, today=date(2026, 12, 30))
        self.assertEqual(r["pass"], [])
        item = r["block"][0]
        self.assertEqual(item["reason_code"], "snapshot_too_old")
        self.assertTrue(item["snapshot_stale"])
        self.assertEqual(item["snapshot_age_days"], 10)
        self.assertIn("10일 전", item["snapshot_warning"])
        # 정확히 3일은 통과, 4일은 차단
        three = decide(["005930"],
                       {"005930": dict(SCORES["005930"],
                                       snapshot_date="2026-12-27")},
                       today=date(2026, 12, 30))
        self.assertEqual(len(three["pass"]), 1)
        four = decide(["005930"],
                      {"005930": dict(SCORES["005930"],
                                      snapshot_date="2026-12-26")},
                      today=date(2026, 12, 30))
        self.assertEqual(four["pass"], [])
        fresh = decide(["005930"],
                       {"005930": dict(SCORES["005930"],
                                       snapshot_date="2026-12-29")},
                       today=date(2026, 12, 30))["pass"][0]
        self.assertFalse(fresh["snapshot_stale"])
        self.assertIsNone(fresh["snapshot_warning"])

    def test_stale_band_with_impairment_is_critical(self):
        # stale 표지가 자본잠식 critical을 가리지 않는다.
        scores = {"000002": dict(SCORES["000002"], impairment_pct=80.0)}
        r = decide(["000002"], scores)
        self.assertEqual(r["block"][0]["band"], "critical")
        self.assertEqual(r["block"][0]["reason_code"],
                         "critical_impairment")


class KiwoomTest(unittest.TestCase):
    def test_missing_key_raises(self):
        for k in ("KIWOOM_APP_KEY", "KIWOOM_SECRET_KEY"):
            os.environ.pop(k, None)
        with self.assertRaises(RuntimeError):
            KiwoomClient()

    def test_dry_run_and_real_order_blocked(self):
        os.environ["KIWOOM_APP_KEY"] = "test"
        os.environ["KIWOOM_SECRET_KEY"] = "test"
        os.environ["KIWOOM_MOCK"] = "0"
        c = KiwoomClient()
        self.assertEqual(c.order("005930", 1)["status"], "dry_run")
        with self.assertRaises(RuntimeError):
            c.order("005930", 1, dry_run=False)


    def _client_with_fake_clock(self):
        os.environ["KIWOOM_APP_KEY"] = "test"
        os.environ["KIWOOM_SECRET_KEY"] = "test"
        os.environ["KIWOOM_MOCK"] = "1"
        c = KiwoomClient()
        clock = {"t": 100.0}
        sleeps = []

        def fake_sleep(sec):
            sleeps.append(sec)
            clock["t"] += sec
        c._now = lambda: clock["t"]
        c._sleep = fake_sleep
        return c, clock, sleeps

    def test_post_min_interval(self):
        c, clock, sleeps = self._client_with_fake_clock()
        calls = []

        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps({"return_code": 0}).encode()
        c._open = lambda req: (calls.append(clock["t"]), Resp())[1]
        c._post("/x", {}, api_id="t1")
        c._post("/x", {}, api_id="t1")  # 즉시 재호출 -> 0.5초 대기
        clock["t"] += 1.0
        c._post("/x", {}, api_id="t1")  # 간격 충분 -> 대기 없음
        self.assertEqual(sleeps, [0.5])
        self.assertEqual(calls, [100.0, 100.5, 101.5])

    def test_post_429_backoff_then_success(self):
        c, clock, sleeps = self._client_with_fake_clock()
        attempts = {"n": 0}

        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps({"return_code": 0}).encode()

        def flaky(req):
            attempts["n"] += 1
            if attempts["n"] <= 2:
                raise urllib.error.HTTPError(req.full_url, 429, "Too Many", {}, None)
            return Resp()
        c._open = flaky
        self.assertEqual(c._post("/x", {}, api_id="t1"), {"return_code": 0})
        self.assertEqual(attempts["n"], 3)
        self.assertEqual(sleeps, [2, 4])  # 지수 백오프, 간격 대기는 백오프에 흡수

    def test_post_429_exhausts_retries(self):
        c, clock, sleeps = self._client_with_fake_clock()
        attempts = {"n": 0}

        def always_429(req):
            attempts["n"] += 1
            raise urllib.error.HTTPError(req.full_url, 429, "Too Many", {}, None)
        c._open = always_429
        with self.assertRaises(urllib.error.HTTPError):
            c._post("/x", {}, api_id="t1")
        self.assertEqual(attempts["n"], 4)  # 최초 + 재시도 3회
        self.assertEqual(sleeps, [2, 4, 8])

    def test_post_non_429_not_retried(self):
        c, clock, sleeps = self._client_with_fake_clock()
        attempts = {"n": 0}

        def err500(req):
            attempts["n"] += 1
            raise urllib.error.HTTPError(req.full_url, 500, "Err", {}, None)
        c._open = err500
        with self.assertRaises(urllib.error.HTTPError):
            c._post("/x", {}, api_id="t1")
        self.assertEqual(attempts["n"], 1)
        self.assertEqual(sleeps, [])


class RiskBudgetTest(unittest.TestCase):
    def test_risk_units_ordering(self):
        safe = risk_units({"band": "safe", "z2": 7.97})
        grey = risk_units({"band": "grey", "z2": 0.5})
        warned = risk_units({"band": "safe", "z2": 7.97, "llm_warning": 2})
        self.assertLess(safe, grey)
        self.assertEqual(warned, safe * 3.0)
        with self.assertRaises(ValueError):
            risk_units({"band": "critical", "z2": -5.0})

    def test_allocate_cap_and_budget(self):
        items = [{"stock_code": str(i), "band": "safe", "z2": 8.0}
                 for i in range(10)]
        out = allocate(items)
        # 품질 근거가 없으면 기본 목표 5%에 머문다(상한 20% 아님)
        self.assertTrue(all(o["weight_pct"] == 5.0 for o in out))
        self.assertAlmostEqual(sum(o["weight_pct"] for o in out), 50.0, places=1)
        self.assertLessEqual(sum(o["budget_used"] for o in out), 100.01)

    def test_allocate_riskier_gets_less(self):
        items = [{"stock_code": "A", "band": "safe", "z2": 8.0},
                 {"stock_code": "B", "band": "grey", "z2": 0.0,
                  "llm_warning": 2}] + \
                [{"stock_code": str(i), "band": "safe", "z2": 8.0}
                 for i in range(8)]
        out = {o["stock_code"]: o for o in allocate(items)}
        self.assertLess(out["B"]["weight_pct"], out["A"]["weight_pct"])

    def test_allocate_few_stocks_leaves_cash(self):
        out = allocate([{"stock_code": "A", "band": "safe", "z2": 8.0}])
        self.assertEqual(out[0]["weight_pct"], 5.0)

    def test_warning_reduces_single_capped_stock(self):
        # 상한 5%에 걸린 종목 1개라도 경고가 비중을 실제로 줄이고
        # 축소분은 현금으로 남는다: 5 -> 3.33 -> 1.67
        weights = []
        for w in (0, 1, 2):
            out = allocate([{"stock_code": "A", "band": "safe", "z2": 8.0,
                             "llm_warning": w}])
            weights.append(out[0]["weight_pct"])
            self.assertAlmostEqual(
                out[0]["weight_pct"] + out[0]["cash_reserved_pct"],
                5.0, places=1)
        self.assertEqual(weights, [5.0, 3.33, 1.67])

    def test_warning_reduction_not_redistributed(self):
        items = [{"stock_code": "A", "band": "safe", "z2": 8.0},
                 {"stock_code": "B", "band": "safe", "z2": 8.0,
                  "llm_warning": 2}] + \
                [{"stock_code": str(i), "band": "safe", "z2": 8.0}
                 for i in range(8)]
        out = {o["stock_code"]: o for o in allocate(items)}
        self.assertEqual(out["A"]["weight_pct"], 5.0)  # 다른 종목 무영향
        self.assertEqual(out["B"]["weight_pct"], 1.67)
        self.assertAlmostEqual(sum(o["weight_pct"] for o in out.values()),
                               46.67, places=1)  # 축소분은 현금

    def test_per_stock_risk_cap(self):
        # 종목당 위험량 상한은 비중 상한(20%)과 맞춘다. grey(z2=0,
        # 기본 위험량 3.3)의 상한은 20/3.3=6.06%지만, 확신 배수가
        # 1이라 희망 비중은 기본 목표 5/3.3=1.52%에 머문다.
        # 상한까지 무조건 채우지 않는다는 뜻이다.
        out = allocate([{"stock_code": "G", "band": "grey", "z2": 0.0}],
                       cap_pct=20.0)
        self.assertEqual(out[0]["weight_pct"], 1.52)
        self.assertLessEqual(out[0]["budget_used"], 5.01)
        self.assertEqual(out[0]["weight_cap_pct"], 6.06)
        pair = {o["stock_code"]: o for o in allocate([
            {"stock_code": "S", "band": "safe", "z2": 8.0},
            {"stock_code": "G", "band": "grey", "z2": 1.0}])}
        self.assertEqual(pair["S"]["weight_pct"], 5.0)
        self.assertLess(pair["G"]["weight_pct"], pair["S"]["weight_pct"])

    def test_cap_is_not_target_without_quality(self):
        # 종목이 1개뿐이어도 상한 20%(200만원)까지 채우지 않는다.
        out = allocate([{"stock_code": "A", "band": "safe", "z2": 8.0}])
        self.assertEqual(out[0]["weight_pct"], 5.0)
        self.assertEqual(out[0]["cap_pct"], 20.0)
        self.assertEqual(out[0]["conviction_multiplier"], 1.0)

    def test_quality_conviction_scales_toward_cap(self):
        # 품질 75면 배수 2.25로 11.25%, 품질 100에서만 상한 20%.
        for quality, expected in ((50, 5.0), (75, 11.25), (100, 20.0)):
            out = allocate([{"stock_code": "A", "band": "safe", "z2": 8.0,
                             "quality_score": quality}])
            self.assertEqual(out[0]["weight_pct"], expected)
        # grey와 ML 브레이크는 품질이 높아도 키우지 않는다.
        grey = allocate([{"stock_code": "G", "band": "grey", "z2": 1.0,
                          "quality_score": 100}])[0]
        self.assertLess(grey["weight_pct"], 5.0)
        self.assertEqual(grey["conviction_multiplier"], 1.0)
        braked = allocate([{"stock_code": "A", "band": "safe", "z2": 8.0,
                            "quality_score": 100, "ml_brake": True}])[0]
        self.assertEqual(braked["weight_pct"], 5.0)

    def test_cap_amounts(self):
        from config import (MAIN_CAP_AMOUNT_KRW,
                            SHADOW_BOLD_CAP_AMOUNT_KRW,
                            SHADOW_CAUTIOUS_CAP_AMOUNT_KRW)
        self.assertEqual(SHADOW_BOLD_CAP_AMOUNT_KRW, 4_000_000)
        self.assertEqual(MAIN_CAP_AMOUNT_KRW, 2_000_000)
        self.assertEqual(SHADOW_CAUTIOUS_CAP_AMOUNT_KRW, 1_000_000)

    def test_warning_input_safety(self):
        self.assertEqual(normalize_warning(None), 0)
        self.assertEqual(normalize_warning("high"), 0)
        self.assertEqual(normalize_warning(""), 0)
        self.assertEqual(normalize_warning("1"), 1)
        self.assertEqual(normalize_warning(5), 2)
        base = risk_units({"band": "safe", "z2": 8.0})
        for bad in (None, "high", ""):
            self.assertEqual(
                risk_units({"band": "safe", "z2": 8.0, "llm_warning": bad}),
                base)
        out = allocate([{"stock_code": "A", "band": "safe", "z2": 8.0,
                         "llm_warning": None}])
        self.assertEqual(out[0]["llm_warning"], 0)
        self.assertEqual(out[0]["weight_pct"], 5.0)


if __name__ == "__main__":
    unittest.main()
