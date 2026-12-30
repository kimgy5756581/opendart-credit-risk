"""머신러닝 보조 브레이크 점수 고정 모델 채점·(명시) 재학습.

검증(2026-12-30, 규칙 통과 종목 안 합본 표본 외)에서 로지스틱+
랜덤포레스트 앙상블 상위 10%의 부실 이벤트율은 4.35%(18/414),
나머지는 1.18%(44/3,726)였다. 같은 피처 21개와 같은 모델
설정으로, 라벨이 확정된 전체 종목 행으로 학습한 모델을 고정해
최신 스냅샷의 규칙 통과(safe/grey, 자본잠식 50% 미만, 자본
양수) 종목만 채점해 ml_brake_scores 테이블을 교체한다.

클로드 재검수 N3(2026-12-30) 모델 고정: 실험 기간에는 매일
재학습하지 않는다. 기본 실행과 --score-frozen은 고정 산출물
(agent/models/ml_brake_frozen.pkl + 매니페스트 json)로 채점만
하고, 고정 파일이 없으면 재학습으로 대체하지 않고
frozen_model_missing 상태만 남긴다. 재학습은 --retrain을 명시한
의도적 실행으로만 일어나며, 그때 버전 문자열이
ml-brake-v1-<학습일 YYYYMMDD>-<모델 해시 앞 12자리>로 바뀐다.
모델 해시는 모델 파라미터·피처·학습 데이터 범위 기준 SHA-256
이고 매니페스트와 채점 레코드(ml_model_version/ml_model_hash)에
함께 남는다. 채점 전에 산출물 파일 해시가 매니페스트와 같은지
검증하고, 다르면 채점을 거부한다.

브레이크는 차단이 아니다. 에이전트(agent/ml_brake.py)가 상위
10%에 대기열 후순위와 경고 +1단계(비중 축소)만 적용한다.
실주문은 하지 않는다.

실행:
  python scripts/train_ml_brake.py [--score-frozen] [--dry-run]
  python scripts/train_ml_brake.py --retrain [--dry-run]
매일 수집 워크플로는 --score-frozen으로만 실행한다.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import pickle
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "..", "agent"))
from config import (  # noqa: E402
    ML_BRAKE_FROZEN_ARTIFACT, ML_BRAKE_FROZEN_MANIFEST,
    ML_BRAKE_MODEL_FAMILY, ML_BRAKE_TOP_RATIO,
)
from dart_common import connect_db  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_ARTIFACT_PATH = ROOT / ML_BRAKE_FROZEN_ARTIFACT
DEFAULT_MANIFEST_PATH = ROOT / ML_BRAKE_FROZEN_MANIFEST
KST = timezone(timedelta(hours=9))


class FrozenModelError(RuntimeError):
    """고정 모델이 없거나 해시가 어긋나 채점할 수 없을 때."""

FEATURES = [
    "x1c", "x2c", "x3c", "x4c", "z2", "impairment", "current_ratio",
    "debt_ratio", "op_margin", "net_margin", "roa", "asset_turnover",
    "liab_asset", "equity_ratio", "log_assets", "op_loss",
    "equity_negative", "impairment_ge50", "z2_delta", "x3_delta",
    "revenue_growth",
]

SQL = """
WITH extra AS (
    SELECT corp_code, bsns_year,
        MAX(amount) FILTER (WHERE account_nm IN
            ('매출액','수익(매출액)','영업수익')) AS revenue,
        MAX(amount) FILTER (WHERE account_nm IN
            ('당기순이익','당기순이익(손실)','당기순손실')) AS net_income,
        MAX(amount) FILTER (WHERE account_nm IN
            ('현금및현금성자산','현금및현금성자산의증가')) AS cash,
        MAX(amount) FILTER (WHERE account_nm = '자산총계') AS ta,
        MAX(amount) FILTER (WHERE account_nm IN
            ('영업이익','영업이익(손실)')) AS ebit,
        MAX(amount) FILTER (WHERE account_nm = '자본총계') AS te,
        MAX(amount) FILTER (WHERE account_nm = '부채총계') AS tl,
        MAX(amount) FILTER (WHERE account_nm = '유동자산') AS ca,
        MAX(amount) FILTER (WHERE account_nm = '유동부채') AS cl
    FROM fin_primary
    WHERE reprt_code = '11011' AND currency = 'KRW'
    GROUP BY corp_code, bsns_year
),
latest_snapshot AS (
    SELECT MAX(snapshot_date) AS snapshot_date FROM risk_scores
)
SELECT c.stock_code, c.corp_name, s.corp_code, s.bsns_year,
       l.signal_dt, l.y, l.already_distressed,
       s.x1, s.x2, s.x3, s.x4, s.z2, s.impairment_pct,
       s.current_ratio_pct, s.debt_ratio_pct, s.equity,
       e.revenue, e.net_income, e.cash, e.ta, e.ebit, e.te, e.tl,
       e.ca, e.cl,
       r.snapshot_date, r.band AS latest_band
FROM credit_signals s
JOIN companies c USING (corp_code)
LEFT JOIN labels l
  ON l.corp_code = s.corp_code AND l.bsns_year = s.bsns_year
LEFT JOIN extra e
  ON e.corp_code = s.corp_code AND e.bsns_year = s.bsns_year
LEFT JOIN risk_scores r
  ON r.corp_code = s.corp_code AND r.bsns_year = s.bsns_year
 AND r.snapshot_date = (SELECT snapshot_date FROM latest_snapshot)
WHERE c.corp_name !~ '스팩|기업인수목적'
ORDER BY s.bsns_year, s.corp_code
"""


def _clip(series, lo, hi):
    return series.clip(lower=lo, upper=hi)


def build_features(df: pd.DataFrame) -> pd.DataFrame:
    """검증 실험과 같은 피처 21개를 만든다."""
    d = df.copy()
    for col in d.columns:
        if col not in ("corp_code", "stock_code", "corp_name",
                       "signal_dt", "snapshot_date", "latest_band",
                       "already_distressed"):
            d[col] = pd.to_numeric(d[col], errors="coerce")
    d["x1c"] = _clip(d.x1, -1, 1)
    d["x2c"] = _clip(d.x2, -1, 1)
    d["x3c"] = _clip(d.x3, -1, 1)
    d["x4c"] = _clip(d.x4, -1, 5)
    d["impairment"] = _clip(d.impairment_pct / 100.0, -2, 3)
    d["current_ratio"] = _clip(d.current_ratio_pct / 100.0, 0, 10)
    d["debt_ratio"] = _clip(d.debt_ratio_pct / 100.0, -20, 20)
    d["op_margin"] = _clip(d.ebit / d.revenue.replace(0, np.nan), -2, 2)
    d["net_margin"] = _clip(
        d.net_income / d.revenue.replace(0, np.nan), -2, 2)
    d["roa"] = _clip(d.net_income / d.ta.replace(0, np.nan), -2, 2)
    d["asset_turnover"] = _clip(
        d.revenue / d.ta.replace(0, np.nan), 0, 5)
    d["liab_asset"] = _clip(d.tl / d.ta.replace(0, np.nan), 0, 3)
    d["equity_ratio"] = _clip(d.te / d.ta.replace(0, np.nan), -2, 1)
    d["log_assets"] = np.log(d.ta.where(d.ta > 0))
    d["op_loss"] = (d.x3 < 0).astype(float)
    d["equity_negative"] = (d.equity < 0).astype(float)
    d["impairment_ge50"] = (d.impairment_pct >= 50).astype(float)
    d = d.sort_values(["corp_code", "bsns_year"])
    group = d.groupby("corp_code")
    prev_year = group["bsns_year"].shift(1)
    ok = (d.bsns_year - prev_year) == 1
    d["z2_delta"] = np.where(ok, d.z2 - group["z2"].shift(1), np.nan)
    d["x3_delta"] = np.where(ok, d.x3c - group["x3c"].shift(1), np.nan)
    prev_revenue = group["revenue"].shift(1)
    d["revenue_growth"] = np.where(
        ok & (prev_revenue > 0),
        _clip(d.revenue / prev_revenue - 1, -1, 3), np.nan)
    return d


def make_models() -> dict:
    """검증과 같은 설정. sklearn은 학습 시점에만 필요하다."""
    from sklearn.ensemble import RandomForestClassifier
    from sklearn.impute import SimpleImputer
    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import Pipeline
    from sklearn.preprocessing import StandardScaler

    return {
        "logreg": Pipeline([
            ("imp", SimpleImputer(strategy="median")),
            ("sc", StandardScaler()),
            ("m", LogisticRegression(max_iter=2000, C=1.0,
                                     class_weight="balanced")),
        ]),
        "rf": Pipeline([
            ("imp", SimpleImputer(strategy="median")),
            ("m", RandomForestClassifier(
                n_estimators=500, min_samples_leaf=20,
                max_features="sqrt", class_weight="balanced_subsample",
                n_jobs=-1, random_state=42)),
        ]),
    }


def _rank_percentile(values: np.ndarray) -> np.ndarray:
    """평균 순위 백분위(0~100). 동점은 같은 값."""
    series = pd.Series(values, dtype=float)
    return ((series.rank(method="average") - 0.5) / len(series)
            * 100.0).to_numpy()


def fit_models(train: pd.DataFrame) -> dict:
    """학습 행으로 앙상블을 학습한다. --retrain 경로에서만 부른다."""
    if train.empty:
        raise ValueError("학습 행이 비어 있습니다.")
    models = make_models()
    for model in models.values():
        model.fit(train[FEATURES], train["y"].astype(int))
    return models


def score_with_models(models: dict,
                      score_rows: pd.DataFrame) -> pd.DataFrame:
    """이미 학습된(고정) 모델로 앙상블 순위 백분위·상위 10%를 붙인다.

    학습을 하지 않는다. 매일 채점은 이 경로만 쓴다.
    """
    if score_rows.empty:
        raise ValueError("채점 행이 비어 있습니다.")
    percentiles = []
    for model in models.values():
        proba = model.predict_proba(score_rows[FEATURES])[:, 1]
        percentiles.append(_rank_percentile(proba))
    out = score_rows.copy()
    out["ml_percentile"] = np.mean(percentiles, axis=0)
    out["ml_score"] = out["ml_percentile"] / 100.0
    out = out.sort_values(
        ["ml_percentile", "stock_code"], ascending=[False, True]
    ).reset_index(drop=True)
    out["ml_rank"] = np.arange(1, len(out) + 1)
    out["ml_pass_count"] = len(out)
    top_count = int(math.ceil(ML_BRAKE_TOP_RATIO * len(out)))
    out["ml_top_decile"] = out["ml_rank"] <= top_count
    return out


def score_pass_rows(train: pd.DataFrame,
                    score_rows: pd.DataFrame) -> pd.DataFrame:
    """학습+채점 일괄(검증·백테스트용). 매일 운영 경로는 아니다."""
    return score_with_models(fit_models(train), score_rows)


# --- 모델 고정: 해시·버전·매니페스트·산출물 (클로드 재검수 N3) ---

def _canonical(value):
    """해시 입력용 정규화. 같은 값이면 항상 같은 JSON이 된다."""
    if isinstance(value, dict):
        return {str(k): _canonical(value[k]) for k in sorted(value, key=str)}
    if isinstance(value, (list, tuple)):
        return [_canonical(v) for v in value]
    if isinstance(value, np.ndarray):
        return _canonical(value.tolist())
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.floating, float)):
        return repr(float(value))
    if isinstance(value, (np.bool_, bool)):
        return bool(value)
    if value is None or isinstance(value, (str, int)):
        return value
    # 추정기 등 복합 객체는 클래스 이름만 남긴다(메모리 주소 금지).
    return type(value).__name__


def _fitted_attrs(estimator) -> dict:
    """학습된 파라미터 중 재현에 필요한 배열·스칼라를 모은다."""
    attrs = {}
    for name in ("statistics_", "mean_", "scale_", "coef_", "intercept_",
                 "feature_importances_", "classes_", "n_features_in_"):
        if hasattr(estimator, name):
            attrs[name] = _canonical(getattr(estimator, name))
    steps = getattr(estimator, "named_steps", None)
    if steps:
        attrs["steps"] = {step_name: _fitted_attrs(step)
                          for step_name, step in steps.items()}
    return attrs


def extract_model_params(models: dict) -> dict:
    """모델별 설정 파라미터와 학습된 파라미터를 해시 가능한 형태로."""
    out = {}
    for name, model in models.items():
        params = {}
        get_params = getattr(model, "get_params", None)
        if callable(get_params):
            try:
                params = _canonical(get_params(deep=True))
            except Exception:  # noqa: BLE001 - 해시용 추출 실패는 비운다
                params = {}
        out[name] = {"params": params, "fitted": _fitted_attrs(model)}
    return out


def train_scope_dict(train: pd.DataFrame) -> dict:
    """학습 데이터 범위(행·이벤트·연도·종목 수). 해시 입력이다."""
    year_min = int(train.bsns_year.min())
    year_max = int(train.bsns_year.max())
    return {
        "train_rows": int(len(train)),
        "train_events": int(train["y"].sum()),
        "train_year_min": year_min,
        "train_year_max": year_max,
        "train_years": f"{year_min}-{year_max}",
        "train_corp_count": int(train["corp_code"].nunique())
        if "corp_code" in train.columns else None,
    }


def compute_model_hash(features, model_params: dict,
                       train_scope: dict) -> str:
    """모델 파라미터·피처·학습 데이터 범위 기준 SHA-256."""
    payload = {
        "features": list(features),
        "model_params": _canonical(model_params),
        "train_scope": _canonical(train_scope),
        "top_ratio": repr(float(ML_BRAKE_TOP_RATIO)),
    }
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def make_model_version(train_date_yyyymmdd: str, model_hash: str) -> str:
    """재학습마다 바뀌는 버전: ml-brake-v1-<학습일>-<해시 앞 12자리>."""
    return f"{ML_BRAKE_MODEL_FAMILY}-{train_date_yyyymmdd}-{model_hash[:12]}"


def build_manifest(models: dict, train: pd.DataFrame,
                   train_date_yyyymmdd: str) -> dict:
    """고정 모델 매니페스트(버전·해시·피처·학습 범위·파라미터)."""
    model_params = extract_model_params(models)
    scope = train_scope_dict(train)
    model_hash = compute_model_hash(FEATURES, model_params, scope)
    return {
        "model_version": make_model_version(train_date_yyyymmdd,
                                            model_hash),
        "model_hash": model_hash,
        "train_date": train_date_yyyymmdd,
        "features": list(FEATURES),
        "top_ratio": ML_BRAKE_TOP_RATIO,
        "train_scope": scope,
        "model_params": model_params,
    }


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_frozen_artifact(models: dict, manifest: dict,
                          artifact_path=DEFAULT_ARTIFACT_PATH,
                          manifest_path=DEFAULT_MANIFEST_PATH) -> dict:
    """고정 산출물(pickle)과 매니페스트(json)를 쓰고 최종 매니페스트 반환.

    매니페스트에는 산출물 파일 자체의 SHA-256(artifact_sha256)도
    남겨, 채점 때 파일이 바뀌었는지 검증할 수 있게 한다.
    pickle은 이 저장소가 만든 파일만 읽는다는 전제다(외부 파일 금지).
    """
    artifact_path = Path(artifact_path)
    manifest_path = Path(manifest_path)
    artifact_path.parent.mkdir(parents=True, exist_ok=True)
    with open(artifact_path, "wb") as fh:
        pickle.dump({"models": models, "manifest": manifest}, fh,
                    protocol=4)
    final = dict(manifest)
    final["artifact_sha256"] = _sha256_file(artifact_path)
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(
        json.dumps(final, ensure_ascii=False, indent=2, sort_keys=True)
        + "\n", encoding="utf-8")
    return final


def load_frozen_artifact(artifact_path=DEFAULT_ARTIFACT_PATH,
                         manifest_path=DEFAULT_MANIFEST_PATH):
    """고정 모델을 해시 검증 후 읽는다. 어긋나면 채점을 거부한다."""
    artifact_path = Path(artifact_path)
    manifest_path = Path(manifest_path)
    if not artifact_path.exists() or not manifest_path.exists():
        raise FrozenModelError(
            f"고정 모델 파일이 없습니다: {artifact_path} / {manifest_path}. "
            "재학습으로 대체하지 않습니다. 의도적 재학습은 "
            "--retrain으로만 하세요.")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    actual = _sha256_file(artifact_path)
    if manifest.get("artifact_sha256") != actual:
        raise FrozenModelError(
            "고정 모델 산출물 해시가 매니페스트와 다릅니다"
            f"(manifest={manifest.get('artifact_sha256')}, "
            f"actual={actual}). 채점을 거부합니다.")
    with open(artifact_path, "rb") as fh:
        payload = pickle.load(fh)  # noqa: S301 - 저장소 자체 산출물만
    embedded = payload.get("manifest") or {}
    for key in ("model_version", "model_hash"):
        if embedded.get(key) != manifest.get(key):
            raise FrozenModelError(
                f"고정 모델 매니페스트 {key}가 산출물과 다릅니다. "
                "채점을 거부합니다.")
    if list(manifest.get("features") or []) != FEATURES:
        raise FrozenModelError(
            "고정 모델 피처가 현재 FEATURES와 다릅니다. 채점을 "
            "거부합니다. 의도적 재학습은 --retrain으로만 하세요.")
    return payload["models"], manifest


def frozen_files_exist(artifact_path=DEFAULT_ARTIFACT_PATH,
                       manifest_path=DEFAULT_MANIFEST_PATH) -> bool:
    return Path(artifact_path).exists() and Path(manifest_path).exists()


def resolve_mode(retrain: bool, artifact_path=DEFAULT_ARTIFACT_PATH,
                 manifest_path=DEFAULT_MANIFEST_PATH) -> str:
    """실행 모드 결정. 기본은 고정 채점이며 재학습은 명시할 때만."""
    if retrain:
        return "retrain"
    if frozen_files_exist(artifact_path, manifest_path):
        return "score_frozen"
    return "frozen_missing"


def select_train_and_score_rows(d: pd.DataFrame):
    """학습 행(라벨 확정 전체)과 채점 행(최신 규칙 통과)을 나눈다."""
    train = d[d["y"].notna() & ~d["already_distressed"].fillna(False)
              & d["z2"].notna()].copy()
    score_rows = d[
        d["snapshot_date"].notna()
        & d["stock_code"].notna()
        & d["latest_band"].isin(["safe", "grey"])
        & (d["impairment_pct"] < 50)
        & (d["equity"] >= 0)
        & d["z2"].notna()
    ].copy()
    # 같은 종목이 중복되면 최신 사업연도 하나만 남긴다.
    score_rows = score_rows.sort_values(
        ["stock_code", "bsns_year"]).drop_duplicates(
            "stock_code", keep="last")
    return train, score_rows


def parse_args(argv=None):
    ap = argparse.ArgumentParser(
        description="ML 보조 브레이크 고정 모델 채점·(명시) 재학습")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument(
        "--score-frozen", action="store_true",
        help="고정 모델로 채점만 한다(기본값). 재학습하지 않는다.")
    mode.add_argument(
        "--retrain", action="store_true",
        help="의도적 재학습: 새로 학습해 고정 산출물·매니페스트를 "
             "교체하고 버전 문자열을 학습일·해시로 바꾼다. "
             "실험 기간 매일 실행 금지.")
    ap.add_argument("--dry-run", action="store_true",
                    help="DB와 고정 산출물 파일에 쓰지 않음")
    ap.add_argument("--artifact", default=None,
                    help="고정 산출물 경로(기본 agent/models/...)")
    ap.add_argument("--manifest", default=None,
                    help="고정 매니페스트 경로(기본 agent/models/...)")
    ap.add_argument("--retrain-date", default=None,
                    help="재학습 버전 날짜 YYYYMMDD(기본 오늘 KST)")
    return ap.parse_args(argv)


def build_score_rows(scored: pd.DataFrame, manifest: dict) -> list:
    """ml_brake_scores 삽입 행. 버전+해시가 모든 레코드에 실린다."""
    scope = manifest.get("train_scope") or {}
    rows = []
    for r in scored.itertuples(index=False):
        rows.append((
            str(r.stock_code).zfill(6), r.corp_code,
            str(r.snapshot_date)[:10], int(r.bsns_year),
            r.latest_band, float(r.ml_score),
            float(r.ml_percentile), int(r.ml_rank),
            int(r.ml_pass_count), bool(r.ml_top_decile),
            manifest["model_version"], scope.get("train_years"),
            manifest["model_hash"],
        ))
    return rows


def write_scores(conn, scored: pd.DataFrame, manifest: dict) -> None:
    """채점 결과를 교체한다. ml_model_hash 컬럼은 마이그레이션 016."""
    rows = build_score_rows(scored, manifest)
    cur = conn.cursor()
    cur.execute("DELETE FROM ml_brake_scores")
    cur.executemany(
        """
        INSERT INTO ml_brake_scores
            (stock_code, corp_code, snapshot_date, bsns_year,
             band, ml_score, ml_percentile, ml_rank,
             ml_pass_count, ml_top_decile, ml_model_version,
             ml_train_years, ml_model_hash)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        """, rows)
    conn.commit()


def main(argv=None) -> int:
    args = parse_args(argv)
    artifact_path = Path(args.artifact) if args.artifact \
        else DEFAULT_ARTIFACT_PATH
    manifest_path = Path(args.manifest) if args.manifest \
        else DEFAULT_MANIFEST_PATH
    mode = resolve_mode(args.retrain, artifact_path, manifest_path)

    if mode == "frozen_missing":
        # 고정 파일이 없다고 매일 재학습으로 대체하지 않는다.
        # 브레이크 없이 진행되도록 상태만 남기고 정상 종료한다
        # (점수 스냅샷 불일치/없음으로 기록되는 기존 실패 방식).
        print(json.dumps({
            "status": "frozen_model_missing",
            "mode": mode,
            "retrained": False,
            "artifact": str(artifact_path),
            "manifest": str(manifest_path),
            "hint": "의도적 재학습은 --retrain으로만 실행하세요.",
            "dry_run": bool(args.dry_run),
        }, ensure_ascii=False))
        return 0

    models = manifest = None
    if mode == "score_frozen":
        # DB에 닿기 전에 해시 검증을 끝낸다. 어긋나면 거부한다.
        models, manifest = load_frozen_artifact(artifact_path,
                                                manifest_path)

    conn = connect_db()
    try:
        df = pd.read_sql(SQL, conn)
        d = build_features(df)
        train, score_rows = select_train_and_score_rows(d)
        artifact_written = False
        if mode == "retrain":
            models = fit_models(train)
            train_date = args.retrain_date or datetime.now(KST).strftime(
                "%Y%m%d")
            manifest = build_manifest(models, train, train_date)
            scored = score_with_models(models, score_rows)
            if not args.dry_run:
                # 산출물을 먼저 고정하고 그다음 DB 점수를 교체한다.
                manifest = write_frozen_artifact(
                    models, manifest, artifact_path, manifest_path)
                artifact_written = True
        else:
            scored = score_with_models(models, score_rows)
        scope = manifest.get("train_scope") or {}
        summary = {
            "status": "ok",
            "mode": mode,
            "retrained": mode == "retrain",
            "model_version": manifest["model_version"],
            "model_hash": manifest["model_hash"],
            "artifact_sha256": manifest.get("artifact_sha256"),
            "artifact_written": artifact_written,
            "train_rows": scope.get("train_rows"),
            "train_events": scope.get("train_events"),
            "train_years": scope.get("train_years"),
            "pass_count": int(len(scored)),
            "top_decile_count": int(scored["ml_top_decile"].sum()),
            "snapshot_date": str(scored["snapshot_date"].max())[:10],
            "dry_run": bool(args.dry_run),
        }
        if not args.dry_run:
            write_scores(conn, scored, manifest)
        print(json.dumps(summary, ensure_ascii=False))
        return 0
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
