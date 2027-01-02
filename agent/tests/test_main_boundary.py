"""main.py 경계 테스트 (2027-01-02 유휴 감사).

공시 조회 실패·경고 누락이 경고 0 매수 계획으로 새지 않고,
깨진 guardrail/allocate 결과가 크래시 없이 격리되는지 본다.
"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import main  # noqa: E402

PASSED = {"stock_code": "005930", "corp_name": "삼성전자",
          "band": "safe", "decision": "PASS", "reason": "safe 구간"}


def _check(passed=None, blocked=None):
    return lambda codes: {
        "pass": [dict(PASSED)] if passed is None else passed,
        "block": [] if blocked is None else blocked,
    }


class MainBoundaryTest(unittest.TestCase):
    def run_main(self, check=None, warnings=None, **patches):
        import contextlib
        with contextlib.ExitStack() as stack:
            stack.enter_context(
                mock.patch.object(main, "check", check or _check()))
            for name, value in patches.items():
                stack.enter_context(
                    mock.patch.object(main, name, value))
            return main.run(["005930"], warnings=warnings)

    def test_disclosure_failure_excludes_buy(self):
        def boom(*a, **k):
            raise RuntimeError("DART down")
        res = self.run_main(check_disclosures=boom)
        self.assertEqual(res["orders"], [])
        self.assertEqual(res["blocked"][0]["reason_code"],
                         "disclosure_check_failed")

    def test_missing_or_broken_warning_excludes_buy(self):
        for warnings in ({}, {"005930": "broken"},
                         {"005930": {"reason": "단계 없음"}}):
            res = self.run_main(warnings=warnings)
            self.assertEqual(res["orders"], [], warnings)
            self.assertEqual(res["blocked"][0]["reason_code"],
                             "disclosure_warning_missing")

    def test_warnings_not_dict_excludes_buy(self):
        res = self.run_main(warnings=["005930"])
        self.assertEqual(res["orders"], [])
        self.assertEqual(res["blocked"][0]["reason_code"],
                         "disclosure_warning_invalid")

    def test_confirmed_warning_still_plans(self):
        res = self.run_main(warnings={"005930": {"warning": 0}})
        self.assertEqual(len(res["orders"]), 1)
        self.assertGreater(res["orders"][0]["weight_pct"], 0)

    def test_broken_guardrail_result_no_crash_no_orders(self):
        for result in (None, {}, {"pass": None, "block": None},
                       {"pass": "005930", "block": []}):
            res = self.run_main(check=lambda codes, r=result: r,
                                warnings={})
            self.assertEqual(res["orders"], [], result)
            self.assertTrue(res["blocked"], result)

    def test_pass_without_code_and_block_not_dict(self):
        res = self.run_main(
            check=_check(passed=[{"corp_name": "코드없음"}],
                         blocked=["005930"]),
            warnings={})
        self.assertEqual(res["orders"], [])
        codes = {b.get("reason_code") for b in res["blocked"]}
        self.assertEqual(codes, {"guardrail_pass_invalid",
                                 "guardrail_block_invalid"})

    def test_broken_allocation_items_excluded(self):
        broken = [
            [{"stock_code": "005930"}],
            [{"stock_code": "005930", "weight_pct": 0,
              "risk_units": 2.0, "budget_used": 0.0}],
            [{"stock_code": "005930", "weight_pct": float("nan"),
              "risk_units": 2.0, "budget_used": 0.0}],
            [{"stock_code": "999999", "weight_pct": 2.5,
              "risk_units": 2.0, "budget_used": 5.0}],
            "not-a-list",
        ]
        for allocated in broken:
            res = self.run_main(
                warnings={"005930": {"warning": 0}},
                allocate=lambda items, a=allocated: a)
            self.assertEqual(res["orders"], [], allocated)

    def test_explain_tolerates_broken_input(self):
        self.assertEqual(main.explain(None), "")
        self.assertEqual(main.explain({"reason": 123}), "123")
        self.assertEqual(
            main.explain({"reason": "차단", "disclosure_reason": None}),
            "차단")

    def test_broken_warning_values_exclude_buy(self):
        for value in (None, "broken", True, -1, 0.5, [], {}, "", "0"):
            res = self.run_main(warnings={"005930": {"warning": value}})
            self.assertEqual(res["orders"], [], value)
        for value in (0, 1, 2, 99, "2"):
            res = self.run_main(warnings={"005930": {"warning": value}})
            self.assertEqual(len(res["orders"]), 1, value)

    def test_block_list_damage_and_conflict_block_wins(self):
        for blocked in (None, {}, "005930"):
            res = self.run_main(
                check=lambda codes, b=blocked: {
                    "pass": [dict(PASSED)], "block": b},
                warnings={"005930": {"warning": 0}})
            self.assertEqual(res["orders"], [], blocked)
        res = self.run_main(
            check=_check(blocked=[{"stock_code": "005930",
                                   "decision": "BLOCK"}]),
            warnings={"005930": {"warning": 0}})
        self.assertEqual(res["orders"], [])
        self.assertIn("guardrail_pass_block_conflict",
                      {b.get("reason_code") for b in res["blocked"]})

    def test_allocation_cap_negative_and_warning_loss(self):
        base = {"stock_code": "005930", "weight_pct": 2.5,
                "risk_units": 2.0, "budget_used": 5.0,
                "llm_warning": 2}
        for patch in ({"weight_pct": 50}, {"risk_units": -1},
                      {"budget_used": -1}, {"llm_warning": 0},
                      {"weight_pct": "2.5"}):
            item = {**base, **patch}
            res = self.run_main(
                warnings={"005930": {"warning": 2}},
                allocate=lambda items, i=item: [i])
            self.assertEqual(res["orders"], [], patch)
        no_warning = {k: v for k, v in base.items()
                      if k != "llm_warning"}
        res = self.run_main(
            warnings={"005930": {"warning": 2}},
            allocate=lambda items: [no_warning])
        self.assertEqual(res["orders"], [])

    def test_bad_band_isolated_not_whole_crash(self):
        bad = {**PASSED, "stock_code": "000660", "band": "critical"}
        res = self.run_main(
            check=_check(passed=[bad, dict(PASSED)]),
            warnings={"005930": {"warning": 0},
                      "000660": {"warning": 0}})
        self.assertEqual([o["stock_code"] for o in res["orders"]],
                         ["005930"])

    def test_blocked_decision_forced_block(self):
        res = self.run_main(warnings={})
        entry = res["blocked"][0]
        self.assertEqual(entry["decision"], "BLOCK")
        self.assertEqual(entry["original_decision"], "PASS")

    def test_allocation_missing_recorded(self):
        res = self.run_main(warnings={"005930": {"warning": 0}},
                            allocate=lambda items: [])
        self.assertEqual(res["orders"], [])
        self.assertEqual(res["blocked"][0]["reason_code"],
                         "allocation_missing")

    def test_damaged_block_row_still_blocks(self):
        for blocked in (["005930"], [{"stock_code": "005930 "}],
                        [5930], [{"stock_code": "5930"}],
                        [{"stock_code": "A005930"}],
                        [{"stock_code": "???"}],
                        [{"corp_name": "코드없음"}]):
            res = self.run_main(
                check=_check(blocked=blocked),
                warnings={"005930": {"warning": 0}})
            self.assertEqual(res["orders"], [], blocked)

    def test_band_non_string_and_decision_variants(self):
        for patch in ({"band": []}, {"band": {}},
                      {"decision": "BLOCK "}, {"decision": "block"},
                      {"decision": None}):
            item = {**PASSED, **patch}
            res = self.run_main(
                check=_check(passed=[item]),
                warnings={"005930": {"warning": 0}})
            self.assertEqual(res["orders"], [], patch)

    def test_fractional_warning_and_duplicate_candidates(self):
        for value in (1.7, "1.9", 0.5):
            res = self.run_main(warnings={"005930": {"warning": value}})
            self.assertEqual(res["orders"], [], value)
        seen = []
        def check(codes):
            seen.append(list(codes))
            return {"pass": [dict(PASSED)], "block": []}
        with mock.patch.object(main, "check", check):
            res = main.run(["005930", "005930"],
                           warnings={"005930": {"warning": 0}})
        self.assertEqual(seen, [["005930"]])
        self.assertEqual(len(res["orders"]), 1)

    def test_block_code_normalization_asymmetry(self):
        for code in ("A12345", "abc123", "00593a"):
            item = {**PASSED, "stock_code": code}
            res = self.run_main(
                check=_check(passed=[item],
                             blocked=[{"stock_code": code}]),
                warnings={code: {"warning": 0}})
            self.assertEqual(res["orders"], [], code)

    def test_mixed_notation_same_stock_blocked(self):
        for pass_code, block_code in (("A12345", "a12345"),
                                      ("A12345", "012345"),
                                      ("012345", "A12345")):
            item = {**PASSED, "stock_code": pass_code}
            res = self.run_main(
                check=_check(passed=[item],
                             blocked=[{"stock_code": block_code}]),
                warnings={pass_code: {"warning": 0}})
            self.assertEqual(res["orders"], [], (pass_code, block_code))

    def test_noncanonical_pass_code_isolated(self):
        item = {**PASSED, "stock_code": "A05930"}
        res = self.run_main(
            check=_check(passed=[item]),
            warnings={"A05930": {"warning": 0},
                      "005930": {"warning": 2}})
        self.assertEqual(res["orders"], [])
        self.assertEqual(res["blocked"][0]["reason_code"],
                         "guardrail_pass_invalid")


if __name__ == "__main__":
    unittest.main()
