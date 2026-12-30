"""클로드 재검수 N4: 1차 금액으로 1주도 못 사는 후보 건너뛰기.

품질 배수 (품질/50)² 때문에 품질 20 종목은 중립형 목표 0.8%
(80,000원), 확인형 분할 1차 40,000원이라 주가 50,000원이면
1주도 못 산다. 선택 단계에서 건너뛰고 같은 출처 다음 순위를
탐색해야 출처 쿼터가 낭비되지 않는다. 세 유형(공격 2배/중립
1배/보수 절반)은 각자 배수 기준 예상 금액으로 판정하므로
보수형이 가장 많이 건너뛴다.
"""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from candidates import build_candidates  # noqa: E402
from daily_run import run_daily  # noqa: E402
from shadow import (TYPE_PROFILES, initial_state, run_shadow,  # noqa: E402
                    select_from_queues_detailed,
                    select_from_queues_with_skips)

CAPITAL = 10_000_000


def queue_item(code, rank, quality, price, band="safe", z2=5.0):
    return {"stock_code": code, "corp_name": f"회사{code}", "band": band,
            "z2": z2, "llm_warning": 0, "quality_score": quality,
            "quality_rank": rank, "queue_rank": rank, "ml_brake": False,
            "market": {"price": price}}


def select(profile, queues):
    return select_from_queues_with_skips(
        TYPE_PROFILES[profile], queues, {}, set(),
        equity=CAPITAL, cash_krw=CAPITAL)


class Quality20Price50000Test(unittest.TestCase):
    def _queues(self):
        return {"liquidity_core": [
            queue_item("100001", 1, 20, 50_000),   # N4 사례 종목
            queue_item("100002", 2, 80, 10_000),   # 다음 순위
        ]}

    def test_neutral_skips_and_takes_next_rank(self):
        selected, skipped = select("neutral", self._queues())
        self.assertEqual([s["stock_code"] for s in selected], ["100002"])
        self.assertEqual(len(skipped), 1)
        skip = skipped[0]
        self.assertEqual(skip["stock_code"], "100001")
        self.assertEqual(skip["candidate_source"], "liquidity_core")
        self.assertEqual(skip["quality_score"], 20)
        self.assertEqual(skip["price_krw"], 50_000)
        # 목표 0.8% = 80,000원, 1차 절반 40,000원 < 주가 50,000원.
        self.assertEqual(skip["expected_target_amount_krw"], 80_000)
        self.assertEqual(skip["expected_first_tranche_krw"], 40_000)
        self.assertEqual(skip["skip_reason_code"],
                         "first_tranche_below_one_share")
        self.assertIn("40,000원", skip["skipped_reason"])
        self.assertIn("50,000원", skip["skipped_reason"])
        # 1주 사유는 예산 사유가 아니므로 기존 반환 목록에는 없다.
        _sel, skipped_budget = select_from_queues_detailed(
            TYPE_PROFILES["neutral"], self._queues(), {}, set(),
            equity=CAPITAL, cash_krw=CAPITAL)
        self.assertEqual(skipped_budget, [])

    def test_each_type_judges_by_its_own_multiplier(self):
        # 공격형(2배)은 1차 80,000원이라 주가 50,000원을 살 수 있고,
        # 보수형(절반)은 1차 20,000원이라 중립형과 함께 건너뛴다.
        selected, skipped = select("bold", self._queues())
        self.assertEqual([s["stock_code"] for s in selected],
                         ["100001", "100002"])
        self.assertEqual(skipped, [])
        first = selected[0]
        self.assertEqual(first["expected_target_amount_krw"], 160_000)
        self.assertEqual(first["expected_first_tranche_krw"], 80_000)

        selected, skipped = select("cautious", self._queues())
        self.assertEqual([s["stock_code"] for s in selected], ["100002"])
        self.assertEqual(len(skipped), 1)
        self.assertEqual(skipped[0]["expected_target_amount_krw"], 40_000)
        self.assertEqual(skipped[0]["expected_first_tranche_krw"], 20_000)

    def test_first_tranche_equal_to_price_buys_one_share(self):
        queues = {"liquidity_core": [queue_item("100001", 1, 20, 40_000)]}
        selected, skipped = select("neutral", queues)
        self.assertEqual([s["stock_code"] for s in selected], ["100001"])
        self.assertEqual(skipped, [])


class CautiousSkipsMoreTest(unittest.TestCase):
    def test_skip_counts_grow_as_multiplier_shrinks(self):
        # 품질 20 종목들의 1차 금액: 공격 80,000 / 중립 40,000 /
        # 보수 20,000원. 주가 50,000·30,000·15,000·10,000원 순이면
        # 공격 0개, 중립 1개, 보수 2개를 건너뛰고, 건너뛴 만큼
        # 다음 순위를 탐색해 출처당 3종목 쿼터를 그대로 채운다.
        queues = {"liquidity_core": [
            queue_item("100001", 1, 20, 50_000),
            queue_item("100002", 2, 20, 30_000),
            queue_item("100003", 3, 20, 15_000),
            queue_item("100004", 4, 20, 10_000),
            queue_item("100005", 5, 80, 10_000),
        ]}
        expected = {
            "bold": (["100001", "100002", "100003"], []),
            "neutral": (["100002", "100003", "100004"], ["100001"]),
            "cautious": (["100003", "100004", "100005"],
                         ["100001", "100002"]),
        }
        for profile, (want_selected, want_skipped) in expected.items():
            selected, skipped = select(profile, queues)
            self.assertEqual([s["stock_code"] for s in selected],
                             want_selected, profile)
            self.assertEqual([s["stock_code"] for s in skipped],
                             want_skipped, profile)
            self.assertTrue(all(
                s["skip_reason_code"] == "first_tranche_below_one_share"
                for s in skipped), profile)
            # 하루 신규 6/출처당 3 틀은 그대로다.
            self.assertLessEqual(len(selected), 3, profile)


def grey_fixture():
    """유동성 핵심 grey 대기열: 1위만 주가가 비싸 1주를 못 산다.

    grey z2 0.5는 기본 위험량 3.05라 중립형 목표 비중
    5/3.05 = 1.64%, 목표 164,000원, 1차 82,000원이다.
    1위 주가 100,000원이면 건너뛰고 다음 순위를 뽑아야 한다.
    """
    rows, markets, disclosures, shorts, seed = {}, {}, {}, {}, []
    for i in range(5):
        code = f"100{i + 1:03d}"
        seed.append(code)
        rows[code] = {
            "stock_code": code, "corp_name": f"회사{code}",
            "band": "grey", "z2": 0.5, "prev_z2": 0.0,
            "impairment_pct": -10.0, "bsns_year": 2025,
            "snapshot_date": "2026-12-30",
            "operating_profit": 100, "prev_operating_profit": 90,
            "revenue": 1000, "operating_margin_pct": 10.0,
            "debt_ratio_pct": 100.0,
            "companies": {"corp_name": f"회사{code}",
                          "stock_code": code},
        }
        markets[code] = {
            "price": 100_000 if i == 0 else 10_000,
            "avg_trading_value_20d_krw": 5_000_000_000 - i * 100_000_000,
            "last_trading_value_krw": 1_000_000_000,
            "surge_ratio": 1.0, "volatility_20d_pct": 1.0,
        }
        disclosures[code] = {"warning": 0, "reason": "", "events": []}
        shorts[code] = {"decision": "PASS", "multiplier": 1.0,
                        "order_cap_krw": None, "indicators": {},
                        "reasons": []}
    return rows, markets, disclosures, shorts, seed


class CandidateSelectionSkipTest(unittest.TestCase):
    def test_build_candidates_skips_to_next_rank_same_source(self):
        rows, markets, disclosures, shorts, seed = grey_fixture()
        result = build_candidates(
            rows, market=markets, disclosures=disclosures,
            short_terms=shorts, liquidity_seed_codes=seed,
            run_date="2026-12-31", capital_krw=CAPITAL)
        # 1위는 건너뛰고 같은 출처 다음 순위 3종목으로 쿼터를 채운다.
        self.assertEqual([r["stock_code"] for r in result["selected"]],
                         ["100002", "100003", "100004"])
        self.assertEqual(len(result["skipped"]), 1)
        skip = result["skipped"][0]
        self.assertEqual(skip["stock_code"], "100001")
        # 10,000,000 x 1.64%는 부동소수점 절삭으로 163,999원이다
        # (daily_run 실제 금액 계산과 같은 식).
        self.assertEqual(skip["expected_target_amount_krw"], 163_999)
        self.assertEqual(skip["expected_first_tranche_krw"], 82_000)
        self.assertEqual(skip["price_krw"], 100_000)
        self.assertIn("82,000원", skip["skipped_reason"])
        counts = result["stage_counts"]
        self.assertEqual(counts["skipped_one_share_count"], 1)
        self.assertEqual(counts["skipped_one_share_codes"], ["100001"])
        # 대기열에서는 빼지 않는다(공격형이 자기 금액으로 뽑을 수 있게).
        queue_codes = [r["stock_code"] for r in
                       result["queues"]["liquidity_core"]]
        self.assertEqual(queue_codes[0], "100001")

    def test_daily_records_carry_skipped_reason(self):
        rows, markets, disclosures, shorts, seed = grey_fixture()
        records = run_daily(
            log_dir=None, run_date="2026-12-31", plan_only=True,
            shadow=False, candidate_rows=rows,
            candidate_market=markets, candidate_disclosures=disclosures,
            candidate_short_terms=shorts, liquidity_seed_codes=seed)
        funnel = next(r for r in records
                      if r.get("record_type") == "candidate_funnel")
        self.assertEqual([s["stock_code"] for s in funnel["skipped"]],
                         ["100001"])
        self.assertIn("82,000원", funnel["skipped"][0]["skipped_reason"])
        queue_record = next(
            r for r in records
            if r.get("record_type") == "candidate_queue"
            and r["stock_code"] == "100001")
        self.assertEqual(queue_record["order_status"],
                         "skipped_one_share")
        self.assertFalse(queue_record["selected"])
        self.assertIn("100,000원", queue_record["reason"])
        decisions = [r for r in records
                     if r.get("record_type") == "decision"]
        self.assertNotIn("100001", [r["stock_code"] for r in decisions])
        self.assertFalse(any(r.get("ordered") for r in records))


class ShadowRecordSkipTest(unittest.TestCase):
    def test_shadow_record_and_plan_carry_skipped_reason(self):
        queues = {"liquidity_core": [
            queue_item("100001", 1, 20, 50_000),
            queue_item("100002", 2, 80, 10_000),
        ]}
        pool = queues["liquidity_core"]
        prices = {"100001": 50_000, "100002": 10_000}
        with tempfile.TemporaryDirectory() as d:
            records = run_shadow(pool, prices=prices,
                                 run_date="2027-01-04", capital=CAPITAL,
                                 log_dir=d,
                                 state=initial_state(CAPITAL),
                                 queues=queues)
            by = {r["profile"]: r for r in records}
            # 보수형은 품질 20·주가 50,000원을 건너뛰고 다음 순위를 뽑는다.
            cautious = by["cautious"]
            self.assertEqual(cautious["selected_codes"], ["100002"])
            self.assertEqual(cautious["skipped_one_share_codes"],
                             ["100001"])
            self.assertEqual(len(cautious["skipped"]), 1)
            self.assertIn("20,000원",
                          cautious["skipped"][0]["skipped_reason"])
            # 공격형은 1차 80,000원이라 같은 종목을 뽑는다.
            self.assertEqual(by["bold"]["selected_codes"],
                             ["100001", "100002"])
            self.assertEqual(by["bold"]["skipped"], [])
            self.assertFalse(any(r["ordered"] for r in records))
            with open(os.path.join(
                    d, "shadow-plan-v2-cautious-20270104.json"),
                    encoding="utf-8") as fh:
                plan = json.load(fh)
            self.assertEqual(plan["skipped_one_share_codes"], ["100001"])
            self.assertIn("50,000원", plan["skipped"][0]["skipped_reason"])


if __name__ == "__main__":
    unittest.main()
