"""021 equity 열 연결 테스트.

기존 문제: guardrail.decide와 sell_rules는 score["equity"]를
읽었지만 risk_scores에 equity 열이 없어 항상 None이었다.
자본금이 결측이라 impairment_pct가 NULL인 자본 음수 기업은
band가 safe로 잘못 저장돼도 재확인을 빠져나갔다.
"""
import os
import sys
import pathlib
import unittest
import urllib.error
from datetime import date
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import guardrail  # noqa: E402
from guardrail import decide  # noqa: E402

TODAY = date(2027, 1, 4)


def row(**kw):
    base = {"band": "safe", "z2": 3.0, "impairment_pct": None,
            "equity": None, "bsns_year": 2025,
            "snapshot_date": "2027-01-04",
            "audit_opinion_class": "unqualified",
            "companies": {"corp_name": "테스트", "stock_code": "000001"}}
    base.update(kw)
    return base


class DecideEquityTest(unittest.TestCase):
    def test_negative_equity_null_impairment_blocks(self):
        out = decide(["000001"], {"000001": row(equity=-100)}, today=TODAY)
        self.assertEqual(out["pass"], [])
        self.assertEqual(out["block"][0]["reason_code"],
                         "critical_negative_equity")
        self.assertEqual(out["block"][0]["equity"], -100)

    def test_positive_equity_passes(self):
        out = decide(["000001"], {"000001": row(equity=100)}, today=TODAY)
        self.assertEqual(len(out["pass"]), 1)
        self.assertEqual(out["pass"][0]["equity"], 100)

    def test_missing_equity_keeps_old_behaviour(self):
        r = row()
        del r["equity"]
        out = decide(["000001"], {"000001": r}, today=TODAY)
        self.assertEqual(len(out["pass"]), 1)


class FetchScoresFallbackTest(unittest.TestCase):
    def test_full_columns_first(self):
        calls = []

        def fake_get(path, base_url, key):
            calls.append(path)
            if "snapshot_date&order" in path:
                return [{"snapshot_date": "2027-01-04"}]
            return [row(equity=-5)]

        with mock.patch.dict(os.environ,
                             {"SUPABASE_ANON_KEY": "test-key"}), \
                mock.patch.object(guardrail, "_get", fake_get):
            scores = guardrail.fetch_scores(["000001"])
        self.assertIn("equity", calls[1])
        self.assertEqual(scores["000001"]["equity"], -5)
        self.assertEqual(scores["000001"]["_dropped_columns"], [])



class ClaudeReviewFixTest(unittest.TestCase):
    """클로드 검수 H1/M3/L4 반영 확인."""

    def _fetch(self, error_for):
        import io
        import json as _json
        calls = []

        def fake_get(path, base_url, key):
            calls.append(path)
            if "snapshot_date&order" in path:
                return [{"snapshot_date": "2027-01-04"}]
            err = error_for(path)
            if err:
                raise err
            return [row(equity=-5)]

        with mock.patch.dict(os.environ,
                             {"SUPABASE_ANON_KEY": "test-key"}), \
                mock.patch.object(guardrail, "_get", fake_get):
            return calls, guardrail.fetch_scores(["000001"])

    @staticmethod
    def _http(code, body):
        import io
        import json as _json
        return urllib.error.HTTPError(
            "u", code, "err", None,
            io.BytesIO(_json.dumps(body).encode()))

    def test_503_does_not_fall_back(self):
        with self.assertRaises(urllib.error.HTTPError):
            self._fetch(lambda p: self._http(503, {"code": "x"}))

    def test_missing_equity_column_drops_only_equity(self):
        def err(path):
            if ",equity," in path:
                return self._http(400, {
                    "code": "42703",
                    "message": "column risk_scores.equity does not exist"})
            return None
        calls, scores = self._fetch(err)
        self.assertNotIn(",equity,", calls[2])
        self.assertIn("equity_source", calls[2])
        self.assertIn("audit_opinion_class", calls[2])
        self.assertEqual(scores["000001"]["_dropped_columns"], ["equity"])

    def test_critical_without_basis_is_critical_score(self):
        out = decide(["000001"],
                     {"000001": row(band="critical")}, today=TODAY)
        self.assertEqual(out["block"][0]["reason_code"], "critical_score")

    def test_sell_rules_negative_equity_mandatory(self):
        from sell_rules import evaluate_holding
        holding = {"stock_code": "000001", "corp_name": "테스트",
                   "qty": 10, "eval_amount": 100000,
                   "purchase_price": 9000, "profit_rate_pct": 11.1}
        score = decide(["000001"], {"000001": row(equity=-100)},
                       today=TODAY)["block"][0]
        out = evaluate_holding(holding, score, today=TODAY)
        self.assertEqual(out["decision"], "SELL_ALL")
        self.assertTrue(out["mandatory"])

    def test_intraday_negative_equity_triggers_critical_sell(self):
        # 클로드 재검수 M2/M6: 소스 문자열이 아니라 실제 장중 경로로
        # equity가 sell_rules까지 도달하는지 행동으로 확인한다.
        # band=safe로 잘못 저장돼도 자본 음수면 critical 매도여야 한다.
        from intraday_check import run_intraday
        records = run_intraday(
            holdings=[{"stock_code": "000001", "corp_name": "테스트",
                       "qty": 10, "tradeable_qty": 10,
                       "purchase_date": "2026-12-01"}],
            scores={"000001": {"band": "safe", "z2": 5.0,
                               "impairment_pct": None, "equity": -100,
                               "equity_source": "annual",
                               "companies": {"corp_name": "테스트"}}},
            disclosures={"000001": {"warning": 0, "reason": "테스트",
                                    "events": []}},
            prices={"000001": 10000},
            execute=False, log_dir=None, run_date="2026-12-30")
        self.assertEqual(records[0]["trigger"], "sell_critical")
        self.assertEqual(records[0]["band"], "critical")
    def test_daily_funnel_held_equity_from_risk_scores(self):
        # 클로드 재검수 M1': candidate_inputs 행에는 equity가 없어
        # 보유 종목은 risk_scores 행으로 덮어써야 재확인이 산다.
        import daily_run as dr
        from daily_run import run_daily

        class Fake:
            mock = True
            def __init__(self):
                self.orders = []
            def holdings_detail(self):
                return [{"stock_code": "341170", "qty": 2}]
            def cash_detail(self):
                return {"d2_deposit_krw": 10_000_000,
                        "no_receivable_orderable_krw": 10_000_000,
                        "cash_receivable_krw": 0}
            def stock_info(self, code):
                return {"cur_prc": "-100000"}
            def order(self, code, qty, price=0, side="buy", dry_run=True):
                self.orders.append((code, qty, side))
                return {"return_code": 0, "return_msg": "ok", "ord_no": "1"}

        funnel_row = {"band": "safe", "z2": 5.0, "impairment_pct": None,
                      "bsns_year": 2025, "stock_code": "341170",
                      "companies": {"corp_name": "테스트"}}
        risk_row = dict(funnel_row, equity=-100, equity_source="annual")
        client = Fake()
        orig = (dr.fetch_candidate_rows, dr.fetch_scores)
        dr.fetch_candidate_rows = lambda: {"341170": dict(funnel_row)}
        dr.fetch_scores = lambda codes: {"341170": dict(risk_row)}
        try:
            run_daily(execute=True, plan_only=True, client=client,
                      log_dir=None, run_date="2027-01-04", shadow=False)
        finally:
            dr.fetch_candidate_rows, dr.fetch_scores = orig
        self.assertIn(("341170", 2, "sell"), client.orders)

    def test_daily_funnel_new_candidate_equity_blocks_buy(self):
        # 클로드 재검수 M1'': 신규 후보도 risk_scores 행으로
        # 판정해야 자본 음수 재확인이 산다.
        import daily_run as dr
        from daily_run import run_daily

        class Fake:
            mock = True
            def __init__(self):
                self.orders = []
            def holdings_detail(self):
                return []
            def cash_detail(self):
                return {"d2_deposit_krw": 10_000_000,
                        "no_receivable_orderable_krw": 10_000_000,
                        "cash_receivable_krw": 0}
            def stock_info(self, code):
                return {"cur_prc": "-100000"}
            def order(self, code, qty, price=0, side="buy", dry_run=True):
                self.orders.append((code, qty, side))
                return {"return_code": 0, "return_msg": "ok", "ord_no": "1"}

        funnel_row = {"band": "safe", "z2": 7.97, "impairment_pct": -10.0,
                      "bsns_year": 2025, "stock_code": "005930",
                      "snapshot_date": "2027-01-04",
                      "companies": {"corp_name": "삼성전자"}}
        risk_row = dict(funnel_row, equity=-100, equity_source="annual")
        client = Fake()
        selected = dict(funnel_row, candidate_source="hidden_gem",
                        candidate_sources=["hidden_gem"],
                        quality_score=90, queue_rank=1,
                        selection_reason="테스트")
        orig = (dr.fetch_candidate_rows, dr.fetch_scores,
                dr.build_candidates)
        dr.fetch_candidate_rows = lambda: {"005930": dict(funnel_row)}
        dr.fetch_scores = lambda codes: {"005930": dict(risk_row)}
        dr.build_candidates = lambda *a, **k: {
            "rule_version": "test", "selected": [selected],
            "skipped": [], "queues": {}, "surge_watch": [],
            "watch_panel": [],
            "rows_by_code": {"005930": dict(funnel_row)},
            "stage_counts": {"all_scores": 1, "safe_grey": 1,
                             "selected": 1, "interest_surge_watch": 0,
                             "hidden_gem": {"queue": 1},
                             "liquidity_core": {"queue": 0}}}
        try:
            records = run_daily(execute=True, plan_only=True, client=client,
                                log_dir=None, run_date="2027-01-04",
                                shadow=False)
        finally:
            (dr.fetch_candidate_rows, dr.fetch_scores,
             dr.build_candidates) = orig
        self.assertEqual([o for o in client.orders if o[2] == "buy"], [])
        blocked = [r for r in records
                   if r.get("stock_code") == "005930"
                   and r.get("decision") == "BLOCK"]
        self.assertTrue(blocked, records)

    def test_daily_funnel_score_fetch_failure_logged(self):
        # 점수 조회 실패로 신규 매수가 막히면 JSON 로그 후보
        # error에 흔적이 남아야 한다 (클로드 재검수 지적).
        import daily_run as dr
        from daily_run import run_daily

        class Fake:
            mock = True
            def __init__(self):
                self.orders = []
            def holdings_detail(self):
                return []
            def cash_detail(self):
                return {"d2_deposit_krw": 10_000_000,
                        "no_receivable_orderable_krw": 10_000_000,
                        "cash_receivable_krw": 0}
            def stock_info(self, code):
                return {"cur_prc": "-100000"}
            def order(self, code, qty, price=0, side="buy", dry_run=True):
                self.orders.append((code, qty, side))
                return {"return_code": 0, "return_msg": "ok", "ord_no": "1"}

        funnel_row = {"band": "safe", "z2": 7.97, "impairment_pct": -10.0,
                      "bsns_year": 2025, "stock_code": "005930",
                      "snapshot_date": "2027-01-04",
                      "companies": {"corp_name": "삼성전자"}}
        selected = dict(funnel_row, candidate_source="hidden_gem",
                        candidate_sources=["hidden_gem"],
                        quality_score=90, queue_rank=1,
                        selection_reason="테스트")
        client = Fake()
        orig = (dr.fetch_candidate_rows, dr.fetch_scores,
                dr.build_candidates)
        dr.fetch_candidate_rows = lambda: {"005930": dict(funnel_row)}
        def boom(codes):
            raise RuntimeError("조회 실패")
        dr.fetch_scores = boom
        dr.build_candidates = lambda *a, **k: {
            "rule_version": "test", "selected": [selected],
            "skipped": [], "queues": {}, "surge_watch": [],
            "watch_panel": [],
            "rows_by_code": {"005930": dict(funnel_row)},
            "stage_counts": {"all_scores": 1, "safe_grey": 1,
                             "selected": 1, "interest_surge_watch": 0,
                             "hidden_gem": {"queue": 1},
                             "liquidity_core": {"queue": 0}}}
        try:
            records = run_daily(execute=True, plan_only=True, client=client,
                                log_dir=None, run_date="2027-01-04",
                                shadow=False)
        finally:
            (dr.fetch_candidate_rows, dr.fetch_scores,
             dr.build_candidates) = orig
        self.assertEqual([o for o in client.orders if o[2] == "buy"], [])
        funnel = next(r for r in records
                      if r.get("record_type") == "candidate_funnel")
        self.assertIn("후보 점수 조회 실패", funnel["error"])
        self.assertEqual(funnel["score_dropped_codes"], ["005930"])


if __name__ == "__main__":
    unittest.main()
