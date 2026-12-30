"""FinanceDataReader 가격 보완 스크립트 테스트 (네트워크 없이 가짜 리더 주입)."""

import importlib.util
import json
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location(
    "price_supplement_fdr", ROOT / "scripts" / "price_supplement_fdr.py"
)
mod = importlib.util.module_from_spec(spec)
sys.modules["price_supplement_fdr"] = mod
spec.loader.exec_module(mod)


class FakeReader:
    def DataReader(self, code, start, end):
        idx = pd.to_datetime([date(2026, 12, 28), date(2026, 12, 29)])
        return pd.DataFrame({"Close": [1000.0, float("nan")]}, index=idx)


class TestOssFdr(unittest.TestCase):
    def test_fetch_close_pairs_drops_nan(self):
        pairs = mod.fetch_close_pairs(
            "005930", "2026-12-01", "2026-12-29", reader=FakeReader()
        )
        self.assertEqual(len(pairs), 1)
        self.assertEqual(pairs[0][1], 1000.0)

    def test_supplement_cache_only_fills_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            (tmp_path / "005930.json").write_text(
                json.dumps({"code": "005930", "suffix": "KS", "pairs": []}),
                encoding="utf-8",
            )
            (tmp_path / "000660.json").write_text(
                json.dumps({"code": "000660", "suffix": "KS", "pairs": [[1, 2.0]]}),
                encoding="utf-8",
            )
            filled = mod.supplement_cache(
                tmp_path, "2026-12-01", "2026-12-29", reader=FakeReader()
            )
            self.assertEqual(filled, 1)
            data = json.loads((tmp_path / "005930.json").read_text(encoding="utf-8"))
            self.assertEqual(data["suffix"], "FDR")
            self.assertEqual(len(data["pairs"]), 1)
            kept = json.loads((tmp_path / "000660.json").read_text(encoding="utf-8"))
            self.assertEqual(kept["suffix"], "KS")


if __name__ == "__main__":
    unittest.main()
