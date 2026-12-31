import os, sys, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from risk_budget import allocate, conviction_multiplier, normalize_warning
from ops_guard import guard
from datetime import datetime, timezone, timedelta
KST = timezone(timedelta(hours=9))

class Jan4FixTest(unittest.TestCase):
    def test_ml_grey_preserve_discount(self):
        base = {"band": "safe", "z2": 3.0, "quality_score": 20}
        self.assertAlmostEqual(conviction_multiplier(base), 0.16)
        self.assertAlmostEqual(conviction_multiplier({**base, "ml_brake": True}), 0.16)
        self.assertAlmostEqual(conviction_multiplier({**base, "band": "grey"}), 0.16)
        hi = {"band": "safe", "z2": 3.0, "quality_score": 100}
        self.assertEqual(conviction_multiplier({**hi, "ml_brake": True}), 1.0)
        # 단조성: 브레이크/grey가 비중을 늘리지 않음
        w = lambda it: allocate([it])[0]["weight_pct"]
        self.assertLessEqual(w({**base, "ml_brake": True}), w(base) + 1e-9)
    def test_nan_quality_and_z2(self):
        self.assertEqual(conviction_multiplier(
            {"band": "safe", "quality_score": float("nan")}), 1.0)
        out = allocate([{"band": "safe", "z2": float("nan")}])
        self.assertLess(out[0]["weight_pct"], 5.0)
    def test_warning_inf(self):
        self.assertEqual(normalize_warning(float("inf")), 2)
        self.assertEqual(normalize_warning("nan"), 2)
    def test_late_open(self):
        self.assertFalse(guard("intraday", datetime(2027,1,4,9,30,tzinfo=KST))["allowed"])
        self.assertTrue(guard("intraday", datetime(2027,1,4,10,0,tzinfo=KST))["allowed"])
        self.assertTrue(guard("intraday", datetime(2027,1,5,9,30,tzinfo=KST))["allowed"])
    def test_holidays_2027(self):
        self.assertFalse(guard("intraday", datetime(2027,2,9,10,0,tzinfo=KST))["allowed"])
        self.assertTrue(guard("intraday", datetime(2027,2,5,10,0,tzinfo=KST))["allowed"])

if __name__ == "__main__":
    unittest.main()
