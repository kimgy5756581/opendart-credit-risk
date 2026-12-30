import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(
    0, os.path.join(os.path.dirname(__file__), "..", "..", "scripts"))
from audit_opinions import classify_opinion, parse_audit_rows  # noqa: E402
from guardrail import decide  # noqa: E402
from sell_rules import evaluate_holding  # noqa: E402


class ClassifyOpinionTest(unittest.TestCase):
    def test_clean_variants(self):
        for raw in ("적정", "적정의견", "적 정", "별도 : 적정\n연결 : 적정",
                    "적정(공정)", "공정"):
            self.assertEqual(classify_opinion([raw]), "clean", raw)

    def test_disclaimer_variants(self):
        for raw in ("의견거절", "거절", "의겨거절", "(별도)의견거절(주1)"):
            self.assertEqual(classify_opinion([raw]), "disclaimer", raw)

    def test_adverse_beats_clean_substring(self):
        # "부적정"이 "적정"을 포함하므로 순서가 중요하다.
        self.assertEqual(classify_opinion(["부적정"]), "adverse")
        self.assertEqual(classify_opinion(["부적정의견"]), "adverse")

    def test_qualified_and_other(self):
        self.assertEqual(classify_opinion(["한정의견"]), "qualified")
        self.assertEqual(classify_opinion([""]), "other")
        self.assertEqual(classify_opinion(["삼일회계법인"]), "other")
        self.assertEqual(classify_opinion([None]), "other")

    def test_worst_row_wins(self):
        # 연결 의견거절 + 별도 적정이면 의견거절로 본다.
        self.assertEqual(
            classify_opinion(["의견거절", "적정의견"]), "disclaimer")
        self.assertEqual(
            classify_opinion(["적정의견", "한정의견"]), "qualified")
        self.assertEqual(
            classify_opinion(["", "적정의견"]), "clean")

    def test_parse_takes_current_period_rows(self):
        rows = [
            {"bsns_year": "제57기 (당기)", "adt_opinion": "의견거절",
             "adtor": "감사법인", "rcept_no": "20260301000001",
             "emphs_matter": "계속기업 불확실성"},
            {"bsns_year": "제56기 (전기)", "adt_opinion": "적정",
             "adtor": "감사법인", "rcept_no": "20250301000001",
             "emphs_matter": None},
        ]
        parsed = parse_audit_rows(rows)
        self.assertEqual(parsed["opinion_class"], "disclaimer")
        self.assertEqual(parsed["rcept_no"], "20260301000001")
        self.assertIsNone(parse_audit_rows([]))


class GuardrailAuditTest(unittest.TestCase):
    def _score(self, band, audit_class):
        return {"000001": {
            "band": band, "z2": 5.0, "impairment_pct": 0.0,
            "bsns_year": 2025, "audit_opinion_class": audit_class,
            "snapshot_date": "2026-12-30",
            "companies": {"corp_name": "테스트"}}}

    def test_disclaimer_blocks_even_if_band_safe(self):
        from datetime import date
        r = decide(["000001"], self._score("safe", "disclaimer"),
                   today=date(2026, 12, 30))
        self.assertEqual(r["pass"], [])
        item = r["block"][0]
        self.assertEqual(item["band"], "critical")
        self.assertEqual(item["reason_code"], "critical_audit_opinion")
        self.assertIn("의견거절", item["reason"])

    def test_adverse_blocks_and_qualified_passes(self):
        from datetime import date
        r = decide(["000001"], self._score("grey", "adverse"),
                   today=date(2026, 12, 30))
        self.assertEqual(r["block"][0]["reason_code"],
                         "critical_audit_opinion")
        self.assertIn("부적정", r["block"][0]["reason"])
        # 한정은 저장만 하고 차단하지 않는다.
        r = decide(["000001"], self._score("safe", "qualified"),
                   today=date(2026, 12, 30))
        self.assertEqual(len(r["pass"]), 1)


class SellAuditTest(unittest.TestCase):
    def test_disclaimer_holding_mandatory_sell(self):
        holding = {"stock_code": "000001", "corp_name": "테스트",
                   "qty": 10, "eval_amount": 100000,
                   "purchase_price": 10000}
        score = {"band": "safe", "z2": 5.0, "impairment_pct": 0.0,
                 "audit_opinion_class": "disclaimer"}
        plan = evaluate_holding(holding, score, {"warning": 0})
        self.assertEqual(plan["decision"], "SELL_ALL")
        self.assertTrue(plan["mandatory"])
        self.assertEqual(plan["reason_code"], "sell_critical")
        self.assertIn("의견거절", plan["reasons"][0])


if __name__ == "__main__":
    unittest.main()
