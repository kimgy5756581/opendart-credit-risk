"""클로드 재검수 N3: ML 브레이크 모델 고정 테스트.

실험 기간 기본 실행이 재학습하지 않고, 재학습은 --retrain 명시
실행으로만 일어나며, 그때 버전이 학습일·해시로 바뀌고, 채점
레코드에 모델 버전+해시가 실리는지 고정한다.
DB·sklearn 없이 돈다(고정 산출물은 더미 모델로 검증).
"""
import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..",
                                "scripts"))
import train_ml_brake as tmb  # noqa: E402
from config import ML_BRAKE_FREEZE_ENABLED  # noqa: E402
from ml_brake import annotate_ml_brake, ml_fields  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]


class DummyModel:
    """predict_proba만 있는 더미. fit이 불리면 실패한다."""

    def __init__(self, base=0.1):
        self.base = base
        self.coef_ = np.array([[0.5, -0.25]])
        self.intercept_ = np.array([-1.0])

    def get_params(self, deep=True):
        return {"base": self.base}

    def fit(self, X, y):  # pragma: no cover - 불리면 테스트 실패
        raise AssertionError("고정 채점 경로에서 fit이 불렸습니다.")

    def predict_proba(self, X):
        p = np.linspace(self.base, self.base + 0.1, len(X))
        return np.column_stack([1 - p, p])


def dummy_train():
    return pd.DataFrame({
        "corp_code": ["00000001", "00000002", "00000001"],
        "bsns_year": [2023, 2023, 2024],
        "y": [0, 1, 0],
    })


def dummy_score_rows(n=4):
    rows = {f: [0.1 * (i + 1) for i in range(n)] for f in tmb.FEATURES}
    rows.update({
        "stock_code": [f"00000{i + 1}" for i in range(n)],
        "corp_code": [f"0000000{i + 1}" for i in range(n)],
        "snapshot_date": ["2026-12-30"] * n,
        "bsns_year": [2025] * n,
        "latest_band": ["safe"] * n,
    })
    return pd.DataFrame(rows)


class FreezeModeTest(unittest.TestCase):
    def test_default_is_not_retrain(self):
        self.assertTrue(ML_BRAKE_FREEZE_ENABLED)
        args = tmb.parse_args([])
        self.assertFalse(args.retrain)
        args = tmb.parse_args(["--score-frozen"])
        self.assertFalse(args.retrain)
        self.assertTrue(args.score_frozen)
        args = tmb.parse_args(["--retrain"])
        self.assertTrue(args.retrain)

    def test_retrain_and_score_frozen_conflict(self):
        with redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit):
                tmb.parse_args(["--retrain", "--score-frozen"])

    def test_resolve_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            artifact = Path(tmp) / "m.pkl"
            manifest = Path(tmp) / "m.json"
            # 고정 파일이 없어도 기본은 재학습이 아니다.
            self.assertEqual(
                tmb.resolve_mode(False, artifact, manifest),
                "frozen_missing")
            artifact.write_bytes(b"x")
            manifest.write_text("{}", encoding="utf-8")
            self.assertEqual(
                tmb.resolve_mode(False, artifact, manifest),
                "score_frozen")
            self.assertEqual(
                tmb.resolve_mode(True, artifact, manifest), "retrain")

    def test_main_missing_frozen_does_not_retrain_or_touch_db(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = io.StringIO()
            with redirect_stdout(out):
                rc = tmb.main([
                    "--artifact", str(Path(tmp) / "none.pkl"),
                    "--manifest", str(Path(tmp) / "none.json"),
                ])
            self.assertEqual(rc, 0)
            summary = json.loads(out.getvalue())
            self.assertEqual(summary["status"], "frozen_model_missing")
            self.assertFalse(summary["retrained"])
            # 산출물을 몰래 만들지 않는다.
            self.assertEqual(list(Path(tmp).iterdir()), [])


class ModelHashVersionTest(unittest.TestCase):
    def test_hash_deterministic_and_sensitive(self):
        params = {"logreg": {"params": {"C": 1.0},
                             "fitted": {"coef_": [["0.5"]]}}}
        scope = {"train_rows": 100, "train_events": 3,
                 "train_years": "2021-2024"}
        h1 = tmb.compute_model_hash(tmb.FEATURES, params, scope)
        h2 = tmb.compute_model_hash(list(tmb.FEATURES), params, scope)
        self.assertEqual(h1, h2)
        self.assertEqual(len(h1), 64)
        # 피처·파라미터·학습 범위 중 하나만 바뀌어도 해시가 바뀐다.
        self.assertNotEqual(
            h1, tmb.compute_model_hash(tmb.FEATURES[:-1], params, scope))
        changed = {"logreg": {"params": {"C": 0.5},
                              "fitted": {"coef_": [["0.5"]]}}}
        self.assertNotEqual(
            h1, tmb.compute_model_hash(tmb.FEATURES, changed, scope))
        self.assertNotEqual(
            h1, tmb.compute_model_hash(
                tmb.FEATURES, params, {**scope, "train_rows": 101}))

    def test_version_changes_with_date_and_hash(self):
        v1 = tmb.make_model_version("20261230", "a" * 64)
        self.assertEqual(v1, "ml-brake-v1-20261230-" + "a" * 12)
        self.assertNotEqual(
            v1, tmb.make_model_version("20261231", "a" * 64))
        self.assertNotEqual(
            v1, tmb.make_model_version("20261230", "b" * 64))

    def test_manifest_records_scope_features_params(self):
        models = {"logreg": DummyModel(), "rf": DummyModel(0.2)}
        manifest = tmb.build_manifest(models, dummy_train(), "20261230")
        self.assertEqual(manifest["features"], tmb.FEATURES)
        self.assertEqual(manifest["train_scope"]["train_rows"], 3)
        self.assertEqual(manifest["train_scope"]["train_events"], 1)
        self.assertEqual(manifest["train_scope"]["train_years"],
                         "2023-2024")
        self.assertIn("coef_", json.dumps(manifest["model_params"]))
        self.assertTrue(manifest["model_version"].endswith(
            manifest["model_hash"][:12]))


class FrozenArtifactTest(unittest.TestCase):
    def _write(self, tmp):
        models = {"logreg": DummyModel(), "rf": DummyModel(0.2)}
        manifest = tmb.build_manifest(models, dummy_train(), "20261230")
        artifact = Path(tmp) / "models" / "ml_brake_frozen.pkl"
        manifest_path = Path(tmp) / "models" / "ml_brake_frozen.json"
        final = tmb.write_frozen_artifact(models, manifest, artifact,
                                          manifest_path)
        return models, final, artifact, manifest_path

    def test_roundtrip_and_artifact_hash_recorded(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, final, artifact, manifest_path = self._write(tmp)
            on_disk = json.loads(manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(on_disk["model_hash"], final["model_hash"])
            self.assertEqual(
                on_disk["artifact_sha256"],
                hashlib.sha256(artifact.read_bytes()).hexdigest())
            models, manifest = tmb.load_frozen_artifact(artifact,
                                                        manifest_path)
            self.assertEqual(set(models), {"logreg", "rf"})
            self.assertEqual(manifest["model_version"],
                             final["model_version"])

    def test_tampered_artifact_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, _, artifact, manifest_path = self._write(tmp)
            with open(artifact, "ab") as fh:
                fh.write(b"tamper")
            with self.assertRaises(tmb.FrozenModelError):
                tmb.load_frozen_artifact(artifact, manifest_path)

    def test_missing_artifact_refused_not_retrained(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(tmb.FrozenModelError):
                tmb.load_frozen_artifact(Path(tmp) / "x.pkl",
                                         Path(tmp) / "x.json")

    def test_frozen_scoring_never_fits(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, final, artifact, manifest_path = self._write(tmp)
            models, manifest = tmb.load_frozen_artifact(artifact,
                                                        manifest_path)
            scored = tmb.score_with_models(models, dummy_score_rows())
            self.assertEqual(len(scored), 4)
            self.assertEqual(int(scored["ml_top_decile"].sum()), 1)
            rows = tmb.build_score_rows(scored, manifest)
            for row in rows:
                # (…, ml_model_version, ml_train_years, ml_model_hash)
                self.assertEqual(row[-3], final["model_version"])
                self.assertEqual(row[-2], "2023-2024")
                self.assertEqual(row[-1], final["model_hash"])


class ScoringRecordHashTest(unittest.TestCase):
    def test_annotate_and_ml_fields_carry_version_and_hash(self):
        entry = {
            "stock_code": "000001", "snapshot_date": "2026-12-30",
            "band": "safe", "ml_score": 0.95, "ml_percentile": 95.0,
            "ml_rank": 1, "ml_pass_count": 100, "ml_top_decile": True,
            "ml_model_version": "ml-brake-v1-20261230-abcdef012345",
            "ml_model_hash": "abcdef012345" + "0" * 52,
        }
        item = {"stock_code": "000001", "band": "safe",
                "snapshot_date": "2026-12-30", "llm_warning": 0}
        out = annotate_ml_brake(item, {"000001": entry})
        self.assertTrue(out["ml_brake"])
        self.assertEqual(out["ml_model_version"],
                         entry["ml_model_version"])
        self.assertEqual(out["ml_model_hash"], entry["ml_model_hash"])
        fields = ml_fields(out)
        self.assertEqual(fields["ml_model_version"],
                         entry["ml_model_version"])
        self.assertEqual(fields["ml_model_hash"], entry["ml_model_hash"])


class WorkflowFreezeTest(unittest.TestCase):
    def test_daily_workflow_scores_frozen_only(self):
        text = (ROOT / ".github" / "workflows"
                / "ingest.yml").read_text(encoding="utf-8")
        self.assertIn("train_ml_brake.py --score-frozen", text)
        self.assertNotIn("--retrain", text.replace(
            "# 재학습은 사람이 --retrain을 명시해 실행할 때만 일어난다.",
            ""))

    def test_migration_adds_hash_column(self):
        text = (ROOT / "migrations"
                / "016_ml_brake_model_hash.sql").read_text(
                    encoding="utf-8")
        self.assertIn("ADD COLUMN IF NOT EXISTS ml_model_hash", text)


if __name__ == "__main__":
    unittest.main()
