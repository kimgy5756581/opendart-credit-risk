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
    __version__ = "0.9.211-test"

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
            # 재현성 매니페스트: 버전·구간·행수·해시가 남아야 한다
            lines = (tmp_path / "fdr_manifest.jsonl").read_text(
                encoding="utf-8"
            ).splitlines()
            self.assertEqual(len(lines), 1)
            rec = json.loads(lines[0])
            self.assertEqual(rec["code"], "005930")
            self.assertEqual(rec["fdr_version"], "0.9.211-test")
            self.assertEqual(rec["rows"], 1)
            self.assertEqual(rec["pairs_sha256"], mod.pairs_sha256(data["pairs"]))
            # 매니페스트가 다음 실행의 캐시 스캔에 걸려 깨지지 않는다
            self.assertEqual(
                mod.supplement_cache(
                    tmp_path, "2026-12-01", "2026-12-29", reader=FakeReader()
                ),
                0,
            )


    def test_retroactive_manifest_marks_unrecoverable_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            pairs = [[1700000000, 1000.0], [1700086400, 1010.0]]
            (tmp_path / "001140.json").write_text(
                json.dumps({"code": "001140", "suffix": "FDR", "pairs": pairs}),
                encoding="utf-8",
            )
            (tmp_path / "005930.json").write_text(
                json.dumps({"code": "005930", "suffix": "KS", "pairs": pairs}),
                encoding="utf-8",
            )
            written = mod.retroactive_manifest(
                tmp_path, hashed_at="2026-12-30T19:33:00+09:00"
            )
            self.assertEqual(written, 1)
            lines = (tmp_path / "fdr_manifest.jsonl").read_text(
                encoding="utf-8"
            ).splitlines()
            self.assertEqual(len(lines), 1)
            rec = json.loads(lines[0])
            self.assertEqual(rec["manifest_type"], "retroactive_hash")
            self.assertEqual(rec["pairs_sha256"], mod.pairs_sha256(pairs))
            self.assertEqual(rec["rows"], 2)
            self.assertIsNone(rec["fdr_version"])
            self.assertEqual(rec["fdr_version_status"], "unrecoverable")
            self.assertIsNone(rec["fetched_at"])
            self.assertEqual(rec["fetched_at_status"], "unrecoverable")
            self.assertIsNone(rec["start"])
            self.assertIsNone(rec["end"])
            self.assertEqual(rec["requested_range_status"], "unrecoverable")
            self.assertEqual(rec["hashed_at"], "2026-12-30T19:33:00+09:00")
            # 같은 해시는 재실행해도 중복 기록하지 않는다
            self.assertEqual(mod.retroactive_manifest(tmp_path), 0)


if __name__ == "__main__":
    unittest.main()
