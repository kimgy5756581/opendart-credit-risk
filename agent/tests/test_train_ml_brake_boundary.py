"""train_ml_brake 경계 감사(2027-01-01 유휴): 깨진 학습/채점
입력이 조용히 통과해 잘못된 모델·점수·DB 교체를 만들지 못하게
한다. DB 접속·실주문 없음. 탐침 재현 구멍을 테스트로 고정한다.
"""
import hashlib
import io
import json
import math
import os
import pickle
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..",
                                "scripts"))
import train_ml_brake as tmb  # noqa: E402


class DummyModel:
    def __init__(self, proba=None, base=0.1):
        self.proba = proba
        self.base = base
        self.classes_ = np.array([0, 1])
        self.coef_ = np.array([[0.5, -0.25]])
        self.intercept_ = np.array([-1.0])
        self.fitted = False

    def get_params(self, deep=True):
        return {"base": self.base}

    def fit(self, X, y):
        self.fitted = True
        return self

    def predict_proba(self, X):
        if self.proba is not None:
            return np.asarray(self.proba, dtype=float)
        p = np.linspace(self.base, self.base + 0.1, len(X))
        return np.column_stack([1 - p, p])


def feature_rows(n=4, **overrides):
    rows = {f: [0.1 * (i + 1) for i in range(n)] for f in tmb.FEATURES}
    rows.update({
        "stock_code": [f"00000{i + 1}" for i in range(n)],
        "corp_code": [f"0000000{i + 1}" for i in range(n)],
        "snapshot_date": ["2026-12-30"] * n,
        "bsns_year": [2025] * n,
        "latest_band": ["safe"] * n,
    })
    rows.update(overrides)
    return pd.DataFrame(rows)


def valid_train(n=120, events=20):
    rows = {f: [((i * 7) % 13) / 10.0 for i in range(n)]
            for f in tmb.FEATURES}
    rows.update({
        "corp_code": [f"{i:08d}" for i in range(n)],
        "bsns_year": [2024] * n,
        "y": [1.0] * events + [0.0] * (n - events),
    })
    return pd.DataFrame(rows)


def dummy_manifest():
    train = pd.DataFrame({
        "corp_code": ["00000001", "00000002", "00000001"],
        "bsns_year": [2023, 2023, 2024],
        "y": [0, 1, 0],
    })
    return tmb.build_manifest(
        {"logreg": DummyModel(), "rf": DummyModel(base=0.2)},
        train, "20261230")


class ScoreBoundaryTest(unittest.TestCase):
    def test_zero_models_refused_not_nan_top_decile(self):
        with self.assertRaises(ValueError):
            tmb.score_with_models({}, feature_rows())

    def test_nan_and_out_of_range_proba_refused(self):
        nan_proba = [[0.9, 0.1], [0.8, 0.2], [np.nan, np.nan],
                     [0.6, 0.4]]
        with self.assertRaises(ValueError):
            tmb.score_with_models(
                {"m": DummyModel(proba=nan_proba)}, feature_rows())
        bad = [[1.5, -0.5], [0.8, 0.2], [0.7, 0.3], [0.6, 0.4]]
        with self.assertRaises(ValueError):
            tmb.score_with_models(
                {"m": DummyModel(proba=bad)}, feature_rows())

    def test_single_column_proba_refused_not_index_error(self):
        with self.assertRaises(ValueError):
            tmb.score_with_models(
                {"m": DummyModel(proba=[[1.0]] * 4)}, feature_rows())

    def test_duplicate_and_empty_stock_code_refused(self):
        rows = feature_rows()
        rows.loc[1, "stock_code"] = rows.loc[0, "stock_code"]
        with self.assertRaises(ValueError):
            tmb.score_with_models({"m": DummyModel()}, rows)
        rows = feature_rows()
        rows.loc[0, "stock_code"] = ""
        with self.assertRaises(ValueError):
            tmb.score_with_models({"m": DummyModel()}, rows)

    def test_inf_feature_refused(self):
        rows = feature_rows()
        rows.loc[0, "z2"] = np.inf
        with self.assertRaises(ValueError):
            tmb.score_with_models({"m": DummyModel()}, rows)

    def test_valid_scoring_still_works(self):
        scored = tmb.score_with_models({"m": DummyModel()},
                                       feature_rows())
        self.assertEqual(len(scored), 4)
        self.assertTrue(np.isfinite(scored["ml_score"]).all())
        self.assertEqual(int(scored["ml_top_decile"].sum()), 1)


class FitBoundaryTest(unittest.TestCase):
    def _fit(self, train):
        with mock.patch.object(
                tmb, "make_models",
                return_value={"m": DummyModel()}):
            return tmb.fit_models(train)

    def test_bad_labels_refused(self):
        for bad_y in (2, 0.5):
            train = valid_train()
            train.loc[0, "y"] = bad_y
            with self.assertRaises(ValueError):
                self._fit(train)

    def test_single_class_and_tiny_sample_refused(self):
        with self.assertRaises(ValueError):
            self._fit(valid_train(events=0))
        with self.assertRaises(ValueError):
            self._fit(valid_train(n=4, events=1))

    def test_duplicate_key_and_all_nan_feature_refused(self):
        train = valid_train()
        train.loc[1, "corp_code"] = train.loc[0, "corp_code"]
        with self.assertRaises(ValueError):
            self._fit(train)
        train = valid_train()
        train["x1c"] = np.nan
        with self.assertRaises(ValueError):
            self._fit(train)

    def test_garbage_feature_refused(self):
        train = valid_train()
        train["x1c"] = train["x1c"].astype(object)
        train.loc[0, "x1c"] = "garbage"
        with self.assertRaises(ValueError):
            self._fit(train)

    def test_valid_train_fits(self):
        models = self._fit(valid_train())
        self.assertTrue(models["m"].fitted)


class SelectRowsBoundaryTest(unittest.TestCase):
    def _frame(self):
        base = {
            "corp_code": "00000001", "stock_code": "000001",
            "bsns_year": 2024, "y": 0, "already_distressed": False,
            "z2": 5.0, "snapshot_date": "2026-12-30",
            "latest_band": "safe", "impairment_pct": -10.0,
            "equity": 100.0,
        }
        rows = []
        variants = [
            {},  # 정상: 학습+채점
            {"corp_code": "00000002", "stock_code": "000002",
             "already_distressed": None},  # 미상: 학습 제외
            {"corp_code": "00000003", "stock_code": "000003",
             "already_distressed": "false", "y": 1},  # 문자열 false
            {"corp_code": "00000004", "stock_code": "000004",
             "z2": np.inf},  # inf: 양쪽 제외
            {"corp_code": "00000005", "stock_code": "000005",
             "equity": np.inf, "y": None},  # equity inf: 채점 제외
            {"corp_code": "00000006", "stock_code": "000006",
             "snapshot_date": "garbage", "y": None},  # 깨진 날짜
            {"corp_code": "00000007", "stock_code": "000007",
             "y": 2},  # 라벨 2: 학습 제외
        ]
        for v in variants:
            row = dict(base)
            row.update(v)
            rows.append(row)
        return pd.DataFrame(rows)

    def test_strict_selection(self):
        train, score_rows = tmb.select_train_and_score_rows(
            self._frame())
        self.assertEqual(
            sorted(train["corp_code"]),
            ["00000001", "00000003"])
        self.assertEqual(
            sorted(score_rows["stock_code"]),
            ["000001", "000002", "000003", "000007"])

    def test_garbage_already_distressed_refused(self):
        frame = self._frame()
        frame.loc[0, "already_distressed"] = "maybe"
        with self.assertRaises(ValueError):
            tmb.select_train_and_score_rows(frame)

    def test_duplicate_train_key_refused(self):
        frame = self._frame()
        frame.loc[1, "corp_code"] = "00000001"
        frame.loc[1, "already_distressed"] = False
        with self.assertRaises(ValueError):
            tmb.select_train_and_score_rows(frame)

    def test_duplicate_score_key_refused_but_years_deduped(self):
        frame = self._frame()
        dup = frame.iloc[[0]].copy()
        with self.assertRaises(ValueError):
            tmb.select_train_and_score_rows(
                pd.concat([frame, dup], ignore_index=True))
        older = frame.iloc[[0]].copy()
        older["bsns_year"] = 2023
        older["y"] = None
        _, score_rows = tmb.select_train_and_score_rows(
            pd.concat([frame, older], ignore_index=True))
        kept = score_rows[score_rows["stock_code"] == "000001"]
        self.assertEqual(len(kept), 1)
        self.assertEqual(int(kept.iloc[0]["bsns_year"]), 2024)


class ScoreRowsWriteBoundaryTest(unittest.TestCase):
    def _scored(self):
        return tmb.score_with_models({"m": DummyModel()},
                                     feature_rows())

    def test_valid_rows(self):
        rows = tmb.build_score_rows(self._scored(), dummy_manifest())
        self.assertEqual(len(rows), 4)
        self.assertTrue(all(math.isfinite(r[5]) for r in rows))

    def test_nan_out_of_range_and_mismatch_refused(self):
        manifest = dummy_manifest()
        for col, value in (("ml_score", np.nan),
                           ("ml_score", 1.5),
                           ("ml_percentile", 150.0),
                           ("ml_percentile", np.nan)):
            scored = self._scored()
            scored.loc[scored.index[0], col] = value
            with self.assertRaises(ValueError):
                tmb.build_score_rows(scored, manifest)

    def test_garbage_manifest_refused(self):
        scored = self._scored()
        manifest = dummy_manifest()
        manifest["model_version"] = "garbage"
        manifest["model_hash"] = "xyz"
        with self.assertRaises(tmb.FrozenModelError):
            tmb.build_score_rows(scored, manifest)
        manifest = dummy_manifest()
        manifest["top_ratio"] = 0.5
        with self.assertRaises(tmb.FrozenModelError):
            tmb.build_score_rows(scored, manifest)

    def test_rank_and_top_decile_mismatch_refused(self):
        manifest = dummy_manifest()
        scored = self._scored()
        scored.loc[scored.index[1], "ml_rank"] = 1
        with self.assertRaises(ValueError):
            tmb.build_score_rows(scored, manifest)
        scored = self._scored()
        scored["ml_top_decile"] = False
        with self.assertRaises(ValueError):
            tmb.build_score_rows(scored, manifest)

    def test_empty_write_never_deletes(self):
        conn = FakeConn()
        with self.assertRaises(ValueError):
            tmb.write_scores(conn, feature_rows(n=0),
                             dummy_manifest())
        self.assertEqual(conn.calls, [])

    def test_valid_write_deletes_inserts_commits(self):
        conn = FakeConn()
        tmb.write_scores(conn, self._scored(), dummy_manifest())
        self.assertEqual([c[0] for c in conn.calls],
                         ["execute", "executemany", "commit"])
        self.assertEqual(conn.calls[1][1], 4)

    def test_insert_failure_rollbacks(self):
        conn = FakeConn(fail_insert=True)
        with self.assertRaises(RuntimeError):
            tmb.write_scores(conn, self._scored(), dummy_manifest())
        self.assertIn("rollback", [c[0] for c in conn.calls])
        self.assertNotIn("commit", [c[0] for c in conn.calls])


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn

    def execute(self, sql):
        self.conn.calls.append(("execute", sql))

    def executemany(self, sql, rows):
        self.conn.calls.append(("executemany", len(rows)))
        if self.conn.fail_insert:
            raise RuntimeError("insert failed")


class FakeConn:
    def __init__(self, fail_insert=False):
        self.calls = []
        self.fail_insert = fail_insert

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        self.calls.append(("commit",))

    def rollback(self):
        self.calls.append(("rollback",))


class FrozenArtifactBoundaryTest(unittest.TestCase):
    def _write(self, tmp):
        models = {"logreg": DummyModel(), "rf": DummyModel(base=0.2)}
        artifact = Path(tmp) / "m.pkl"
        manifest_path = Path(tmp) / "m.json"
        final = tmb.write_frozen_artifact(
            models, dummy_manifest(), artifact, manifest_path)
        return artifact, manifest_path, final

    def test_overwrite_keeps_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            artifact, manifest_path, _ = self._write(tmp)
            first = artifact.read_bytes()
            self._write(tmp)
            self.assertEqual(
                Path(str(artifact) + ".bak").read_bytes(), first)
            self.assertTrue(
                Path(str(manifest_path) + ".bak").exists())
            # 임시 파일이 남지 않는다.
            self.assertEqual(
                sorted(p.name for p in Path(tmp).iterdir()),
                ["m.json", "m.json.bak", "m.pkl", "m.pkl.bak"])

    def test_tampered_top_ratio_and_version_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            artifact, manifest_path, _ = self._write(tmp)
            manifest = json.loads(
                manifest_path.read_text(encoding="utf-8"))
            manifest["top_ratio"] = 0.5
            manifest_path.write_text(json.dumps(manifest),
                                     encoding="utf-8")
            with self.assertRaises(tmb.FrozenModelError):
                tmb.load_frozen_artifact(artifact, manifest_path)
            manifest["top_ratio"] = tmb.ML_BRAKE_TOP_RATIO
            manifest["model_version"] = "garbage"
            manifest_path.write_text(json.dumps(manifest),
                                     encoding="utf-8")
            with self.assertRaises(tmb.FrozenModelError):
                tmb.load_frozen_artifact(artifact, manifest_path)

    def test_list_manifest_and_missing_models_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            artifact, manifest_path, final = self._write(tmp)
            manifest_path.write_text("[]", encoding="utf-8")
            with self.assertRaises(tmb.FrozenModelError):
                tmb.load_frozen_artifact(artifact, manifest_path)
            # models 없는 payload + 해시 맞는 매니페스트
            payload = pickle.dumps({"manifest": dummy_manifest()})
            artifact.write_bytes(payload)
            manifest = dict(final)
            manifest["artifact_sha256"] = hashlib.sha256(
                payload).hexdigest()
            manifest_path.write_text(json.dumps(manifest),
                                     encoding="utf-8")
            with self.assertRaises(tmb.FrozenModelError):
                tmb.load_frozen_artifact(artifact, manifest_path)


class ManifestDateScopeBoundaryTest(unittest.TestCase):
    def test_garbage_and_future_train_date_refused(self):
        models = {"m": DummyModel()}
        train = valid_train()
        with self.assertRaises(ValueError):
            tmb.build_manifest(models, train, "not-a-date")
        with self.assertRaises(ValueError):
            tmb.build_manifest(models, train, "29990101")

    def test_train_scope_rejects_label_two(self):
        train = valid_train()
        train.loc[0, "y"] = 2
        with self.assertRaises(ValueError):
            tmb.train_scope_dict(train)

    def test_retrain_date_without_retrain_refused(self):
        with redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                tmb.parse_args(["--retrain-date", "20261230"])
            with self.assertRaises(SystemExit):
                tmb.parse_args(["--retrain", "--retrain-date",
                                "garbage"])
        args = tmb.parse_args(["--retrain", "--retrain-date",
                               "20261230"])
        self.assertTrue(args.retrain)


class ReviewFixBoundaryTest(unittest.TestCase):
    """클로드·챗지피티 검수(2027-01-01) 지적 반영 회귀 테스트."""

    def scored_frame(self, n=4):
        rows = feature_rows(n)
        rows["ml_percentile"] = [10.0, 20.0, 30.0, 40.0][:n]
        rows["ml_score"] = rows["ml_percentile"] / 100.0
        rows["ml_rank"] = [4, 3, 2, 1][:n]
        rows["ml_pass_count"] = n
        rows["ml_top_decile"] = [False, False, False, True][:n]
        return rows

    def test_rank_percentile_reversal_refused(self):
        rows = self.scored_frame()
        rows["ml_rank"] = [1, 2, 3, 4]
        rows["ml_top_decile"] = [True, False, False, False]
        with self.assertRaises(ValueError):
            tmb.build_score_rows(rows, dummy_manifest())

    def test_normalized_stock_code_duplicate_refused(self):
        rows = self.scored_frame()
        rows.loc[1, "stock_code"] = "1"
        with self.assertRaises(ValueError):
            tmb.build_score_rows(rows, dummy_manifest())

    def test_snapshot_garbage_suffix_and_future_refused(self):
        for bad in ("2026-12-30oops", "2099-01-01"):
            rows = self.scored_frame()
            rows["snapshot_date"] = bad
            with self.assertRaises(ValueError):
                tmb.build_score_rows(rows, dummy_manifest())

    def test_mixed_snapshot_dates_refused(self):
        rows = self.scored_frame()
        rows.loc[0, "snapshot_date"] = "2026-12-29"
        with self.assertRaises(ValueError):
            tmb.build_score_rows(rows, dummy_manifest())

    def test_autocommit_write_refused_before_delete(self):
        class Conn:
            autocommit = True
            def cursor(self):
                raise AssertionError("DELETE 전에 거부돼야 한다")
        with self.assertRaises(ValueError):
            tmb.write_scores(Conn(), self.scored_frame(),
                             dummy_manifest())

    def test_inf_clipped_feature_becomes_nan_not_extreme(self):
        base = {
            "stock_code": "000001", "corp_name": "회사",
            "corp_code": "00000001", "bsns_year": 2025,
            "signal_dt": "2026-03-31", "y": None,
            "already_distressed": False, "x1": np.inf, "x2": 0.3,
            "x3": -np.inf, "x4": np.inf, "z2": 5.0,
            "impairment_pct": -10.0, "current_ratio_pct": np.inf,
            "debt_ratio_pct": 50.0, "equity": 100, "revenue": 1000,
            "net_income": 50, "ta": 1000, "ebit": 100, "te": 600,
            "tl": 400, "snapshot_date": "2026-12-30",
            "latest_band": "safe",
        }
        d = tmb.build_features(pd.DataFrame([base]))
        for col in ("x1c", "x3c", "x4c", "current_ratio"):
            self.assertTrue(math.isnan(d.iloc[0][col]), col)
        bad = dict(base, x1="abc")
        with self.assertRaises(ValueError):
            tmb.build_features(pd.DataFrame([bad]))

    def test_score_mode_survives_unrelated_train_duplicate(self):
        def row(corp, stock, year, y, band=None):
            return {"corp_code": corp, "stock_code": stock,
                    "bsns_year": year, "y": y,
                    "already_distressed": False, "z2": 5.0,
                    "snapshot_date": "2026-12-30",
                    "latest_band": band, "impairment_pct": -10.0,
                    "equity": 100}
        rows = [row("00000009", "000009", 2021, 0),
                row("00000009", "000009", 2021, 0),
                row("00000001", "000001", 2025, None, "safe")]
        d = pd.DataFrame(rows)
        with self.assertRaises(ValueError):
            tmb.select_train_and_score_rows(d)
        train, score = tmb.select_train_and_score_rows(
            d, strict_train=False)
        self.assertEqual(len(score), 1)
        # 채점 기업 자신의 과거 중복은 score 모드에서도 거부
        rows[0]["corp_code"] = rows[1]["corp_code"] = "00000001"
        with self.assertRaises(ValueError):
            tmb.select_train_and_score_rows(
                pd.DataFrame(rows), strict_train=False)

    def test_stale_score_not_revived_on_rejudge(self):
        from ml_brake import annotate_ml_brake
        item = {"stock_code": "000001", "band": "safe",
                "snapshot_date": "2027-01-04"}
        scores = {"000001": {
            "stock_code": "000001", "snapshot_date": "2026-12-30",
            "ml_score": 0.95, "ml_percentile": 95.0,
            "ml_top_decile": True}}
        first = annotate_ml_brake(item, scores)
        self.assertEqual(first["ml_score_status"], "snapshot_mismatch")
        self.assertFalse(first["ml_brake"])
        second = annotate_ml_brake(dict(first), None)
        self.assertEqual(second["ml_score_status"],
                         "snapshot_mismatch")
        self.assertFalse(second["ml_brake"])



if __name__ == "__main__":
    unittest.main()
