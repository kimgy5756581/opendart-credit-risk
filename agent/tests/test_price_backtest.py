"""오프라인 가격 백테스트 테스트 (네트워크 없음, 임시 캐시 사용)."""

import importlib.util
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location(
    "price_backtest", ROOT / "scripts" / "price_backtest.py")
mod = importlib.util.module_from_spec(spec)
sys.modules["price_backtest"] = mod
spec.loader.exec_module(mod)
KST = timezone(timedelta(hours=9))


def epoch(y, m, d):
    return int(datetime(y, m, d, tzinfo=KST).timestamp())


class TestPriceBacktest(unittest.TestCase):
    def _run(self, tmp, pairs, suffix="KS"):
        tmp = Path(tmp)
        (tmp / "005930.json").write_text(json.dumps(
            {"code": "005930", "suffix": suffix, "pairs": pairs}), encoding="utf-8")
        sig = tmp / "signals.csv"
        sig.write_text(
            "corp_code,stock_code,corp_name,bsns_year,signal_dt,y,z2,impairment_pct,decile\n"
            "1,005930,x,2024,2025-01-02,0,1.0,0,1\n"
            "2,999999,y,2024,2025-01-02,1,1.0,0,1\n", encoding="utf-8")
        return mod.run(sig, tmp)

    def test_entry_next_day_and_exit_after_365(self):
        with tempfile.TemporaryDirectory() as tmp:
            out, text = self._run(tmp, [
                [epoch(2025, 1, 2), 50.0],    # 신호일 당일: 진입 아님
                [epoch(2025, 1, 3), 100.0],   # 진입
                [epoch(2025, 6, 2), 40.0],    # 기간내 낙폭
                [epoch(2026, 1, 5), 200.0],   # 종료(2026-01-02 이후 첫 거래일)
            ])
            self.assertEqual(out[0]["entry_dt"], "2025-01-03")
            self.assertEqual(out[0]["exit_dt"], "2026-01-05")
            self.assertAlmostEqual(out[0]["ret12"], 1.0)
            self.assertAlmostEqual(out[0]["maxdd"], -0.6)
            self.assertEqual(out[0]["reach100"], 1)
            self.assertEqual(out[0]["truncated"], 0)
            # 캐시 없는 종목은 priced=0으로 남고 확보율에 드러난다
            self.assertEqual(out[1]["priced"], 0)
            self.assertIn("signals sha256=", text)

    def test_truncated_uses_last_close(self):
        with tempfile.TemporaryDirectory() as tmp:
            out, _ = self._run(tmp, [
                [epoch(2025, 1, 3), 100.0],
                [epoch(2025, 3, 3), 30.0],
            ], suffix="FDR")
            self.assertEqual(out[0]["priced"], 1)
            self.assertEqual(out[0]["truncated"], 1)
            self.assertAlmostEqual(out[0]["ret12"], -0.7)

    def test_nonpositive_prices_excluded_as_invalid(self):
        # 음수 수정종가가 섞인 캐시는 -100% 미만 수익률을 만들므로
        # priced=0으로 제외하고 invalid_nonpositive로 드러나야 한다.
        with tempfile.TemporaryDirectory() as tmp:
            out, text = self._run(tmp, [
                [epoch(2025, 1, 3), 100.0],
                [epoch(2026, 1, 5), -50.0],
            ])
            self.assertEqual(out[0]["priced"], 0)
            self.assertIn("invalid_nonpositive", text)


if __name__ == "__main__":
    unittest.main()
