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
import re
import shutil
import sys
import tempfile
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

# 경계 감사(2027-01-01): 깨진 학습/채점 입력이 조용히 통과해
# 잘못된 모델·점수를 만들지 않게 막는 하한. 실제 학습 규모
# (8,992행·이벤트 212건)보다 훨씬 낮게 잡은 퇴행 방지선이며,
# 모델·모집단·피처 정의를 바꾸는 값이 아니다.
MIN_TRAIN_ROWS = 100
MIN_TRAIN_EVENTS = 10
MIN_TRAIN_NON_EVENTS = 10
_HEX64 = re.compile(r"^[0-9a-f]{64}$")


def _require_columns(df, columns, context):
    missing = [c for c in columns if c not in df.columns]
    if missing:
        raise ValueError(f"{context}에 필요한 열이 없습니다: {missing}")


def _numeric_series(df, column, context):
    values = pd.to_numeric(df[column], errors="coerce")
    # 원래 값이 있었는데 숫자로 못 바꾼 행은 조용히 결측으로
    # 만들지 않는다. 원래 결측(NaN/None)만 결측으로 허용한다.
    bad = df[column].notna() & values.isna()
    if bad.any():
        raise ValueError(
            f"{context} 열 {column}에 숫자가 아닌 값이 "
            f"{int(bad.sum())}건 있습니다.")
    return values.astype(float)


def _validate_feature_frame(df, context, *, forbid_all_nan=False):
    """피처가 숫자이고 inf가 없는지 본다. NaN은 대체기가 맡는다."""
    _require_columns(df, FEATURES, context)
    for col in FEATURES:
        values = _numeric_series(df, col, context)
        if np.isinf(values.to_numpy()).any():
            raise ValueError(f"{context} 피처 {col}에 inf가 있습니다.")
        if forbid_all_nan and values.isna().all():
            raise ValueError(
                f"{context} 피처 {col}이 전부 결측이라 학습할 수 "
                "없습니다.")


def _validate_labels(train, context="학습 행"):
    """y가 0/1 두 클래스뿐이고 퇴행 표본이 아닌지 본다."""
    _require_columns(train, ["y"], context)
    y = _numeric_series(train, "y", context)
    if y.isna().any() or not set(y.unique()) <= {0.0, 1.0}:
        raise ValueError(
            f"{context} 라벨 y는 0/1만 허용합니다: "
            f"{sorted(set(y.dropna().unique()))}")
    events = int((y == 1).sum())
    non_events = int((y == 0).sum())
    if (len(train) < MIN_TRAIN_ROWS or events < MIN_TRAIN_EVENTS
            or non_events < MIN_TRAIN_NON_EVENTS):
        raise ValueError(
            f"{context} 표본이 너무 작습니다: 행 {len(train)}"
            f"(하한 {MIN_TRAIN_ROWS}), 이벤트 {events}"
            f"(하한 {MIN_TRAIN_EVENTS}), 비이벤트 {non_events}"
            f"(하한 {MIN_TRAIN_NON_EVENTS}). 고정 모델을 덮지 "
            "않습니다.")
    return y.astype(int)


def _validate_no_duplicate_keys(df, keys, context):
    if all(k in df.columns for k in keys):
        dup = df.duplicated(subset=list(keys), keep=False)
        if dup.any():
            raise ValueError(
                f"{context}에 중복 키 {list(keys)}가 "
                f"{int(dup.sum())}건 있습니다. 조인 복제인지 "
                "확인하세요.")


def _validate_train_date(train_date_yyyymmdd):
    text = str(train_date_yyyymmdd)
    try:
        parsed = datetime.strptime(text, "%Y%m%d")
    except (TypeError, ValueError):
        raise ValueError(
            f"학습일 날짜가 YYYYMMDD 형식이 아닙니다: {text!r}"
        ) from None
    if parsed.strftime("%Y%m%d") != text:
        raise ValueError(f"학습일 날짜가 올바르지 않습니다: {text!r}")
    if text > datetime.now(KST).strftime("%Y%m%d"):
        raise ValueError(f"학습일 날짜가 미래입니다: {text}")
    return text


def _validate_manifest_identity(manifest, context="매니페스트"):
    """버전·해시·학습일·피처·상위 비율이 서로 맞는 형태인지 본다."""
    if not isinstance(manifest, dict):
        raise FrozenModelError(f"{context}가 JSON 객체가 아닙니다.")
    model_hash = manifest.get("model_hash")
    if not isinstance(model_hash, str) or not _HEX64.fullmatch(model_hash):
        raise FrozenModelError(
            f"{context} model_hash가 SHA-256 형식이 아닙니다.")
    try:
        train_date = _validate_train_date(manifest.get("train_date"))
    except ValueError as e:
        raise FrozenModelError(str(e)) from None
    expected_version = make_model_version(train_date, model_hash)
    if manifest.get("model_version") != expected_version:
        raise FrozenModelError(
            f"{context} model_version이 학습일·해시와 다릅니다: "
            f"{manifest.get('model_version')!r} != "
            f"{expected_version!r}")
    if list(manifest.get("features") or []) != FEATURES:
        raise FrozenModelError(
            f"{context} 피처가 현재 FEATURES와 다릅니다.")
    # 상위 비율이 다르면 같은 모델이라도 처치가 달라진다.
    if manifest.get("top_ratio") != ML_BRAKE_TOP_RATIO:
        raise FrozenModelError(
            f"{context} top_ratio({manifest.get('top_ratio')!r})가 "
            f"현재 설정({ML_BRAKE_TOP_RATIO})과 다릅니다. "
            "채점을 거부합니다.")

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
    _require_columns(
        df,
        ["corp_code", "stock_code", "corp_name", "signal_dt",
         "snapshot_date", "latest_band", "already_distressed",
         "bsns_year", "y", "x1", "x2", "x3", "x4", "z2",
         "impairment_pct", "current_ratio_pct", "debt_ratio_pct",
         "equity", "revenue", "net_income", "ta", "ebit", "te",
         "tl"],
        "피처 입력")
    d = df.copy()
    for col in d.columns:
        if col not in ("corp_code", "stock_code", "corp_name",
                       "signal_dt", "snapshot_date", "latest_band",
                       "already_distressed"):
            original = d[col]
            coerced = pd.to_numeric(original, errors="coerce")
            # 숫자가 아닌 문자열이 조용히 결측이 되지 않게 한다.
            # 원래 결측(None/NaN/빈 문자열)은 정상 결측으로 둔다.
            bad = original.notna() & coerced.isna() & ~original.astype(
                str).str.strip().str.lower().isin(
                    ("", "nan", "none", "nat", "<na>"))
            if bad.any():
                raise ValueError(
                    f"피처 입력 {col}에 숫자가 아닌 값이 있습니다: "
                    f"{original[bad].iloc[0]!r}")
            # inf는 clip 전에 결측으로 바꾼다. clip이 먼저면
            # x1=+inf가 1.0(정상 극단값)이 돼 버린다(검수 M3).
            d[col] = coerced.replace([np.inf, -np.inf], np.nan)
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
    # inf는 극단값이 아니라 깨진 값이다. 한 행 때문에 매일 채점
    # 전체를 거부하지 않도록 결측으로 바꿔 대체기가 맡게 한다.
    # 유한한 입력에서는 기존 피처와 완전히 같다.
    for col in FEATURES:
        d[col] = d[col].replace([np.inf, -np.inf], np.nan)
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
    if series.empty or not np.isfinite(series.to_numpy()).all():
        raise ValueError("순위 백분위 입력이 비었거나 유한하지 않습니다.")
    return ((series.rank(method="average") - 0.5) / len(series)
            * 100.0).to_numpy()


def fit_models(train: pd.DataFrame) -> dict:
    """학습 행으로 앙상블을 학습한다. --retrain 경로에서만 부른다."""
    if train.empty:
        raise ValueError("학습 행이 비어 있습니다.")
    # sklearn을 부르기 전에 막는다. y=2·0.5가 astype(int)로
    # 조용히 바뀌거나 단일 클래스·퇴행 표본이 고정 모델을
    # 덮는 일을 방지한다.
    y = _validate_labels(train)
    _validate_feature_frame(train, "학습 행", forbid_all_nan=True)
    _validate_no_duplicate_keys(
        train, ("corp_code", "bsns_year"), "학습 행")
    models = make_models()
    if not models:
        raise ValueError("학습할 모델이 없습니다.")
    for model in models.values():
        model.fit(train[FEATURES], y)
    return models


def score_with_models(models: dict,
                      score_rows: pd.DataFrame) -> pd.DataFrame:
    """이미 학습된(고정) 모델로 앙상블 순위 백분위·상위 10%를 붙인다.

    학습을 하지 않는다. 매일 채점은 이 경로만 쓴다.
    """
    if score_rows.empty:
        raise ValueError("채점 행이 비어 있습니다.")
    if not isinstance(models, dict) or not models:
        raise ValueError("채점할 모델이 없습니다.")
    _require_columns(score_rows, ["stock_code"], "채점 행")
    _validate_feature_frame(score_rows, "채점 행")
    stock = score_rows["stock_code"].astype(str).str.strip()
    if (score_rows["stock_code"].isna() | (stock == "")
            | (stock.str.lower() == "nan")).any():
        raise ValueError("채점 행에 빈 stock_code가 있습니다.")
    _validate_no_duplicate_keys(score_rows, ("stock_code",), "채점 행")
    percentiles = []
    for name, model in models.items():
        # [:, 1]이 양성 확률인 것은 classes_가 [0, 1]일 때뿐이다.
        classes = getattr(model, "classes_", None)
        if classes is not None and list(classes) != [0, 1]:
            raise ValueError(
                f"모델 {name}의 classes_가 [0, 1]이 아닙니다: "
                f"{list(classes)}")
        proba = np.asarray(
            model.predict_proba(score_rows[FEATURES]), dtype=float)
        if proba.shape != (len(score_rows), 2):
            raise ValueError(
                f"모델 {name}의 predict_proba 모양이 "
                f"{proba.shape}입니다. 기대값 "
                f"({len(score_rows)}, 2).")
        if (not np.isfinite(proba).all() or (proba < 0).any()
                or (proba > 1).any()
                or not np.allclose(proba.sum(axis=1), 1.0,
                                   atol=1e-6)):
            raise ValueError(
                f"모델 {name}의 predict_proba가 확률이 아닙니다"
                "(NaN/inf/범위 밖/행 합 != 1). 채점을 거부합니다.")
        percentiles.append(_rank_percentile(proba[:, 1]))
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
    _require_columns(train, ["bsns_year", "y"], "학습 범위")
    if train.empty:
        raise ValueError("학습 범위를 만들 행이 비어 있습니다.")
    years = _numeric_series(train, "bsns_year", "학습 범위")
    if (years.isna().any() or not np.isfinite(years).all()
            or (years % 1 != 0).any()
            or not years.between(1990, 2100).all()):
        raise ValueError("학습 범위 bsns_year가 올바르지 않습니다.")
    y = _numeric_series(train, "y", "학습 범위")
    if y.isna().any() or not set(y.unique()) <= {0.0, 1.0}:
        raise ValueError("학습 범위 라벨 y는 0/1만 허용합니다.")
    year_min = int(years.min())
    year_max = int(years.max())
    return {
        "train_rows": int(len(train)),
        "train_events": int((y == 1).sum()),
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
    if not isinstance(models, dict) or not models:
        raise ValueError("매니페스트를 만들 모델이 없습니다.")
    train_date_yyyymmdd = _validate_train_date(train_date_yyyymmdd)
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
    if not isinstance(models, dict) or not models:
        raise ValueError("고정할 모델이 없습니다.")
    _validate_manifest_identity(manifest)
    artifact_path = Path(artifact_path)
    manifest_path = Path(manifest_path)
    if artifact_path.resolve() == manifest_path.resolve():
        raise ValueError("산출물과 매니페스트 경로가 같습니다.")
    artifact_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    # 임시 파일에 다 쓴 뒤 교체한다. 중간 크래시로 기존 고정
    # 모델이 반쯤 덮인 파일로 사라지지 않게 하고, 교체 직전
    # 기존 쌍은 .bak 한 세대로 남겨 복구할 수 있게 한다.
    tmp_artifact = tmp_manifest = None
    try:
        with tempfile.NamedTemporaryFile(
                dir=artifact_path.parent, suffix=".tmp",
                delete=False) as fh:
            tmp_artifact = Path(fh.name)
            pickle.dump({"models": models, "manifest": manifest}, fh,
                        protocol=4)
        final = dict(manifest)
        final["artifact_sha256"] = _sha256_file(tmp_artifact)
        with tempfile.NamedTemporaryFile(
                dir=manifest_path.parent, suffix=".tmp", mode="w",
                encoding="utf-8", delete=False) as fh:
            tmp_manifest = Path(fh.name)
            fh.write(json.dumps(final, ensure_ascii=False, indent=2,
                                sort_keys=True) + "\n")
        for src in (artifact_path, manifest_path):
            if src.exists():
                shutil.copy2(src, src.with_name(src.name + ".bak"))
        os.replace(tmp_artifact, artifact_path)
        tmp_artifact = None
        os.replace(tmp_manifest, manifest_path)
        tmp_manifest = None
        return final
    finally:
        for tmp in (tmp_artifact, tmp_manifest):
            if tmp is not None and tmp.exists():
                tmp.unlink()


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
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise FrozenModelError(
            f"고정 모델 매니페스트를 읽을 수 없습니다: {e}") from None
    # dict 형태·버전·해시·학습일·피처·top_ratio 정합을 먼저 본다.
    # top_ratio가 변조되면 같은 모델이라도 처치가 달라지므로 거부.
    _validate_manifest_identity(manifest)
    artifact_sha = manifest.get("artifact_sha256")
    if not isinstance(artifact_sha, str) \
            or not _HEX64.fullmatch(artifact_sha):
        raise FrozenModelError(
            "고정 모델 매니페스트 artifact_sha256가 SHA-256 형식이 "
            "아닙니다. 채점을 거부합니다.")
    actual = _sha256_file(artifact_path)
    if artifact_sha != actual:
        raise FrozenModelError(
            "고정 모델 산출물 해시가 매니페스트와 다릅니다"
            f"(manifest={artifact_sha}, actual={actual}). "
            "채점을 거부합니다.")
    try:
        with open(artifact_path, "rb") as fh:
            payload = pickle.load(fh)  # noqa: S301 - 저장소 자체 산출물만
    except Exception as e:  # noqa: BLE001 - 깨진 산출물은 거부로 통일
        raise FrozenModelError(
            f"고정 모델 산출물을 읽을 수 없습니다: {e}") from None
    if not isinstance(payload, dict):
        raise FrozenModelError(
            "고정 모델 산출물이 dict 형태가 아닙니다. 채점을 거부합니다.")
    models = payload.get("models")
    if not isinstance(models, dict) or not models:
        raise FrozenModelError(
            "고정 모델 산출물에 models가 없습니다. 채점을 거부합니다.")
    for name, model in models.items():
        if not callable(getattr(model, "predict_proba", None)):
            raise FrozenModelError(
                f"고정 모델 {name}에 predict_proba가 없습니다. "
                "채점을 거부합니다.")
    embedded = payload.get("manifest")
    if not isinstance(embedded, dict):
        raise FrozenModelError(
            "고정 모델 산출물에 매니페스트가 없습니다. 채점을 거부합니다.")
    _validate_manifest_identity(embedded, "산출물 안 매니페스트")
    for key in ("model_version", "model_hash", "train_date",
                "features", "top_ratio", "train_scope",
                "model_params"):
        if embedded.get(key) != manifest.get(key):
            raise FrozenModelError(
                f"고정 모델 매니페스트 {key}가 산출물과 다릅니다. "
                "채점을 거부합니다.")
    return models, manifest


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


_TRUE_VALUES = {True, 1, 1.0, "t", "true", "y", "yes", "1"}
_FALSE_VALUES = {False, 0, 0.0, "f", "false", "n", "no", "0"}


def _strict_bool_or_none(value):
    """already_distressed 엄격 변환. 미상(None/NaN)은 None으로 둔다.

    문자열 'false'를 참으로 읽거나 미상을 '아직 부실 아님'으로
    채우면 이미 부실인 행이 학습에 섞인다. 모르는 값은 오류다.
    """
    if value is None:
        return None
    if isinstance(value, float) and math.isnan(value):
        return None
    if isinstance(value, str):
        value = value.strip().lower()
    try:
        if value in _TRUE_VALUES:
            return True
        if value in _FALSE_VALUES:
            return False
    except TypeError:
        pass
    raise ValueError(f"already_distressed 값을 해석할 수 없습니다: "
                     f"{value!r}")


def _valid_snapshot_date(value) -> bool:
    """snapshot_date가 실제 YYYY-MM-DD 날짜인지 본다.

    앞 10자리만 보지 않는다('2099-01-01oops' 거부, 검수 M6).
    datetime 객체는 날짜 부분만 취하고, 미래 날짜(KST 오늘
    이후)는 거부한다. 휴장일 때문에 과거 날짜인 것은 정상이다.
    """
    if value is None:
        return False
    try:
        if pd.isna(value):
            return False
    except (TypeError, ValueError):
        pass
    if isinstance(value, datetime):
        text = value.strftime("%Y-%m-%d")
    else:
        text = str(value).strip()
        if len(text) != 10:
            return False
    try:
        parsed = datetime.strptime(text, "%Y-%m-%d")
    except (TypeError, ValueError):
        return False
    if parsed.strftime("%Y-%m-%d") != text:
        return False
    return text <= datetime.now(KST).strftime("%Y-%m-%d")


def select_train_and_score_rows(d: pd.DataFrame, *,
                                strict_train: bool = True):
    """학습 행(라벨 확정 전체)과 채점 행(최신 규칙 통과)을 나눈다.

    경계 감사(2027-01-01): already_distressed 미상 행은 학습에서
    빼고(부실 아님으로 단정하지 않는다), inf·깨진 snapshot_date
    행은 채점에서 빼며, 중복 키는 조인 복제 신호라 거부한다.
    """
    _require_columns(
        d, ["corp_code", "bsns_year", "y", "already_distressed",
            "z2", "snapshot_date", "stock_code", "latest_band",
            "impairment_pct", "equity"], "행 선택 입력")
    y = pd.to_numeric(d["y"], errors="coerce")
    # already_distressed 해석은 라벨 확정 행에서만 한다. 채점과
    # 무관한 행의 이상값이 매일 채점 전체를 죽이지 않게(검수 M4).
    distressed = pd.Series(None, index=d.index, dtype=object)
    labeled = y.isin([0, 1])
    distressed[labeled] = d.loc[labeled, "already_distressed"].map(
        _strict_bool_or_none)
    z2 = pd.to_numeric(d["z2"], errors="coerce")
    impairment = pd.to_numeric(d["impairment_pct"], errors="coerce")
    equity = pd.to_numeric(d["equity"], errors="coerce")
    year = pd.to_numeric(d["bsns_year"], errors="coerce")
    train = d[
        y.isin([0, 1])
        & (distressed == False)  # noqa: E712 - 미상(None)은 제외
        & np.isfinite(z2)
    ].copy()
    if strict_train:
        _validate_no_duplicate_keys(
            train, ("corp_code", "bsns_year"), "학습 행")
    stock = d["stock_code"].astype(str).str.strip()
    score_rows = d[
        d["snapshot_date"].map(_valid_snapshot_date)
        & d["stock_code"].notna()
        & (stock != "") & (stock.str.lower() != "nan")
        & d["latest_band"].isin(["safe", "grey"])
        & np.isfinite(impairment) & (impairment < 50)
        & np.isfinite(equity) & (equity >= 0)
        & np.isfinite(z2)
        & np.isfinite(year) & (year % 1 == 0)
    ].copy()
    _validate_no_duplicate_keys(
        score_rows, ("stock_code", "bsns_year"), "채점 행")
    # 같은 종목의 여러 사업연도가 남으면 최신 사업연도 하나만 남긴다.
    score_rows = score_rows.sort_values(
        ["stock_code", "bsns_year"]).drop_duplicates(
            "stock_code", keep="last")
    if not strict_train:
        # 채점 기업의 과거 중복 행은 delta 피처를 오염시키므로
        # 고정 채점에서도 거부한다. 채점 무관 기업만 봐준다.
        scored_corps = set(score_rows["corp_code"].astype(str))
        # delta 피처는 필터 전 전체 행으로 계산되므로 검사도
        # 전체 행에서 한다(클로드 재검수 #5).
        affecting = d[d["corp_code"].astype(str).isin(scored_corps)]
        _validate_no_duplicate_keys(
            affecting, ("corp_code", "bsns_year"),
            "채점 기업 학습 행")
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
    args = ap.parse_args(argv)
    if args.retrain_date is not None:
        # 재학습 없이 날짜만 주면 조용히 무시되지 않게 거부한다.
        # 형식이 깨졌으면 DB에 닿기 전에 거부한다.
        if not args.retrain:
            ap.error("--retrain-date는 --retrain과 함께만 쓸 수 "
                     "있습니다.")
        try:
            _validate_train_date(args.retrain_date)
        except ValueError as e:
            ap.error(str(e))
    return args


_TRAIN_YEARS = re.compile(r"^(\d{4})-(\d{4})$")
_STOCK_CODE = re.compile(r"^[0-9A-Z]{6}$")


def build_score_rows(scored: pd.DataFrame, manifest: dict) -> list:
    """ml_brake_scores 삽입 행. 버전+해시가 모든 레코드에 실린다.

    경계 감사(2027-01-01): 빈 결과·NaN/범위 밖 점수·순위 불일치·
    깨진 버전/해시가 DB 교체로 이어지지 않게 여기서 거부한다.
    """
    _validate_manifest_identity(manifest)
    scope = manifest.get("train_scope")
    train_years = scope.get("train_years") \
        if isinstance(scope, dict) else None
    match = _TRAIN_YEARS.match(train_years) \
        if isinstance(train_years, str) else None
    if not match or int(match.group(1)) > int(match.group(2)):
        raise ValueError(
            f"매니페스트 train_years가 올바르지 않습니다: "
            f"{train_years!r}")
    if scored is None or len(scored) == 0:
        raise ValueError(
            "채점 결과가 비어 있습니다. 기존 점수를 빈 결과로 "
            "교체하지 않습니다.")
    _require_columns(
        scored,
        ["stock_code", "corp_code", "snapshot_date", "bsns_year",
         "latest_band", "ml_score", "ml_percentile", "ml_rank",
         "ml_pass_count", "ml_top_decile"], "채점 결과")
    # 정규화(strip+zfill) 뒤 기준으로 중복을 본다. '1'과
    # '000001'이 같은 저장 코드가 되는 경우를 잡는다(검수 M5).
    normalized = scored["stock_code"].astype(str).str.strip().str.zfill(6)
    if normalized.duplicated().any():
        raise ValueError(
            "채점 결과에 정규화 후 중복 stock_code가 있습니다: "
            f"{sorted(normalized[normalized.duplicated()].unique())}")
    if scored["snapshot_date"].astype(str).str.strip().nunique() != 1:
        raise ValueError(
            "채점 결과 snapshot_date가 하나로 모이지 않습니다: "
            f"{sorted(scored['snapshot_date'].astype(str).unique())}")
    n = len(scored)
    top_count = int(math.ceil(ML_BRAKE_TOP_RATIO * n))
    ranks = []
    rows = []
    for r in scored.itertuples(index=False):
        stock_code = str(r.stock_code).strip().zfill(6)
        if not _STOCK_CODE.match(stock_code):
            raise ValueError(
                f"채점 결과 stock_code가 올바르지 않습니다: "
                f"{r.stock_code!r}")
        corp_code = str(r.corp_code).strip()
        if r.corp_code is None or not corp_code \
                or corp_code.lower() in ("nan", "none", "nat", "<na>"):
            raise ValueError("채점 결과에 빈 corp_code가 있습니다.")
        if not _valid_snapshot_date(r.snapshot_date):
            raise ValueError(
                f"채점 결과 snapshot_date가 올바르지 않습니다: "
                f"{r.snapshot_date!r}")
        year = pd.to_numeric(pd.Series([r.bsns_year]),
                              errors="coerce").iloc[0]
        if not np.isfinite(year) or year % 1 != 0 \
                or not 1990 <= year <= 2100:
            raise ValueError(
                f"채점 결과 bsns_year가 올바르지 않습니다: "
                f"{r.bsns_year!r}")
        if r.latest_band not in ("safe", "grey"):
            raise ValueError(
                f"채점 결과 band가 safe/grey가 아닙니다: "
                f"{r.latest_band!r}")
        score = float(r.ml_score)
        percentile = float(r.ml_percentile)
        if not math.isfinite(score) or not 0.0 <= score <= 1.0:
            raise ValueError(
                f"채점 결과 ml_score가 [0, 1] 밖입니다: {score}")
        if not math.isfinite(percentile) \
                or not 0.0 <= percentile <= 100.0:
            raise ValueError(
                f"채점 결과 ml_percentile이 [0, 100] 밖입니다: "
                f"{percentile}")
        if abs(score * 100.0 - percentile) > 1e-4:
            raise ValueError(
                "채점 결과 ml_score와 ml_percentile이 어긋납니다: "
                f"{score} vs {percentile}")
        rank = pd.to_numeric(pd.Series([r.ml_rank]),
                              errors="coerce").iloc[0]
        pass_count = pd.to_numeric(pd.Series([r.ml_pass_count]),
                                    errors="coerce").iloc[0]
        if not np.isfinite(rank) or rank % 1 != 0 \
                or not 1 <= rank <= n:
            raise ValueError(
                f"채점 결과 ml_rank가 올바르지 않습니다: {r.ml_rank!r}")
        if pass_count != n:
            raise ValueError(
                f"채점 결과 ml_pass_count({r.ml_pass_count!r})가 "
                f"행 수({n})와 다릅니다.")
        if not isinstance(r.ml_top_decile, (bool, np.bool_)):
            raise ValueError(
                f"채점 결과 ml_top_decile이 bool이 아닙니다: "
                f"{r.ml_top_decile!r}")
        if bool(r.ml_top_decile) != (int(rank) <= top_count):
            raise ValueError(
                "채점 결과 ml_top_decile이 순위·상위 비율과 "
                "어긋납니다.")
        ranks.append(int(rank))
        rows.append((
            stock_code, corp_code,
            str(r.snapshot_date).strip()[:10], int(year),
            r.latest_band, score, percentile, int(rank), n,
            bool(r.ml_top_decile),
            manifest["model_version"], train_years,
            manifest["model_hash"],
        ))
    if sorted(ranks) != list(range(1, n + 1)):
        raise ValueError(
            f"채점 결과 ml_rank가 1..{n} 순열이 아닙니다: "
            f"{sorted(ranks)}")
    # 백분위 내림차순·종목코드 오름차순(score_with_models 정렬
    # 기준)으로 순위를 다시 대조한다. 점수와 순위가 반대로
    # 배정된 결과가 저장 경계를 통과하지 않게(검수 M2).
    expected = sorted(rows, key=lambda row: (-row[6], row[0]))
    for index, row in enumerate(expected, start=1):
        if row[7] != index:
            raise ValueError(
                "채점 결과 ml_rank가 백분위 순서와 어긋납니다: "
                f"{row[0]} 백분위 {row[6]} 순위 {row[7]}, "
                f"기대 순위 {index}")
    return rows


def write_scores(conn, scored: pd.DataFrame, manifest: dict) -> None:
    """채점 결과를 교체한다. ml_model_hash 컬럼은 마이그레이션 016.

    검증을 통과한 행이 있을 때만 DELETE를 실행한다. 빈 결과로
    기존 점수를 지우는 일은 없다.
    """
    rows = build_score_rows(scored, manifest)
    if getattr(conn, "autocommit", False):
        raise ValueError(
            "DB 연결이 autocommit이라 DELETE 뒤 rollback으로 "
            "기존 점수를 복구할 수 없습니다. 채점 교체를 거부합니다.")
    cur = conn.cursor()
    try:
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
    except Exception:
        rollback = getattr(conn, "rollback", None)
        if callable(rollback):
            rollback()
        raise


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
        train, score_rows = select_train_and_score_rows(
            d, strict_train=(mode == "retrain"))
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
        if args.dry_run:
            # dry-run도 최종 저장 행 검증까지는 실행한다.
            # DB 변경만 생략한다(검수 M1).
            build_score_rows(scored, manifest)
        else:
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
