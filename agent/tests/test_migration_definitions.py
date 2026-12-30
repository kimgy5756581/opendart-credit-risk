"""마이그레이션 정의가 코드·연간 정의와 어긋나지 않는지 고정한다.

2026-12-30 클로드 최신 재검수 최소 목록:
- 분기 critical(010/017)의 자본잠식률은 연간 credit_signals(005)와
  같은 (자본금-자본총계)/자본금 정의여야 한다. 이익잉여금 결손만
  쓰면 자본잉여금이 큰 공모 기업이 잘못 critical이 된다.
- delisting 제외 목록에 '해소'가 DB와 코드 양쪽에 있어야 한다.
- 고정 ML 모델 파일이 매니페스트 해시와 함께 존재해야 한다.
  (pickle을 열지 않고 해시만 대조한다.)
"""
import hashlib
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def read(rel):
    return (ROOT / rel).read_text(encoding="utf-8")


class QuarterlyCriticalDefinitionTest(unittest.TestCase):
    def test_impairment_matches_annual_definition(self):
        for rel in ("migrations/010_quarterly_critical.sql",
                    "migrations/017_quarterly_critical_and_"
                    "delisting_resolution.sql"):
            sql = read(rel)
            self.assertIn("(b.capital - b.equity)", sql, rel)
            self.assertNotIn("retained", sql, rel)
            self.assertNotIn("-b.retained", sql, rel)

    def test_annual_definition_is_the_reference(self):
        self.assertIn("(cap - te)", read("migrations/005_clip_and_params.sql"))


class DelistingResolutionTest(unittest.TestCase):
    def test_resolution_excluded_in_db_and_code(self):
        self.assertIn("해소", read(
            "migrations/017_quarterly_critical_and_"
            "delisting_resolution.sql"))
        code = read("agent/disclosure_check.py")
        self.assertIn("철회|해소|이의신청", code)   # delisting
        self.assertIn("철회|해소|개선기간", code)   # delisting_cause


class FrozenModelArtifactTest(unittest.TestCase):
    def test_pkl_exists_and_matches_manifest_hash(self):
        manifest = json.loads(read("agent/models/ml_brake_frozen.json"))
        pkl = ROOT / "agent" / "models" / "ml_brake_frozen.pkl"
        self.assertTrue(pkl.exists(), "고정 ML 모델 파일이 없다")
        digest = hashlib.sha256(pkl.read_bytes()).hexdigest()
        self.assertEqual(digest, manifest["artifact_sha256"])

    def test_sklearn_version_pinned(self):
        req = read("requirements.txt")
        self.assertIn("scikit-learn==", req)


if __name__ == "__main__":
    unittest.main()
