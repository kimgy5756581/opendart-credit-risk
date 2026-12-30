"""머신러닝 보조 브레이크 점수 학습·채점.

검증(2026-12-30, 규칙 통과 종목 안 합본 표본 외)에서 로지스틱+
랜덤포레스트 앙상블 상위 10%의 부실 이벤트율은 4.35%(18/414),
나머지는 1.18%(44/3,726)였다. 이 스크립트는 같은 피처 21개와
같은 모델 설정으로, 라벨이 확정된 전체 종목 행으로 학습하고
최신 스냅샷의 규칙 통과(safe/grey, 자본잠식 50% 미만, 자본
양수) 종목만 채점해 ml_brake_scores 테이블을 교체한다.

브레이크는 차단이 아니다. 에이전트(agent/ml_brake.py)가 상위
10%에 대기열 후순위와 경고 +1단계(비중 축소)만 적용한다.
실주문은 하지 않는다.

실행: python scripts/train_ml_brake.py [--dry-run]
매일 수집 워크플로에서 score_companies.py 뒤에 실행한다.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "..", "agent"))
from config import ML_BRAKE_MODEL_VERSION, ML_BRAKE_TOP_RATIO  # noqa: E402
from dart_common import connect_db  # noqa: E402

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


def score_pass_rows(train: pd.DataFrame,
                    score_rows: pd.DataFrame) -> pd.DataFrame:
    """앙상블 순위 백분위와 상위 10% 표시를 붙인다."""
    if train.empty or score_rows.empty:
        raise ValueError("학습 행 또는 채점 행이 비어 있습니다.")
    percentiles = []
    for model in make_models().values():
        model.fit(train[FEATURES], train["y"].astype(int))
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


def main() -> int:
    ap = argparse.ArgumentParser(description="ML 보조 브레이크 점수 학습·채점")
    ap.add_argument("--dry-run", action="store_true",
                    help="학습·채점만 하고 DB에 쓰지 않음")
    args = ap.parse_args()

    conn = connect_db()
    try:
        df = pd.read_sql(SQL, conn)
        d = build_features(df)
        train, score_rows = select_train_and_score_rows(d)
        scored = score_pass_rows(train, score_rows)
        train_years = (f"{int(train.bsns_year.min())}-"
                       f"{int(train.bsns_year.max())}")
        summary = {
            "model_version": ML_BRAKE_MODEL_VERSION,
            "train_rows": int(len(train)),
            "train_events": int(train["y"].sum()),
            "train_years": train_years,
            "pass_count": int(len(scored)),
            "top_decile_count": int(scored["ml_top_decile"].sum()),
            "snapshot_date": str(scored["snapshot_date"].max())[:10],
            "dry_run": bool(args.dry_run),
        }
        if not args.dry_run:
            rows = []
            for r in scored.itertuples(index=False):
                rows.append((
                    str(r.stock_code).zfill(6), r.corp_code,
                    str(r.snapshot_date)[:10], int(r.bsns_year),
                    r.latest_band, float(r.ml_score),
                    float(r.ml_percentile), int(r.ml_rank),
                    int(r.ml_pass_count), bool(r.ml_top_decile),
                    ML_BRAKE_MODEL_VERSION, train_years,
                ))
            cur = conn.cursor()
            cur.execute("DELETE FROM ml_brake_scores")
            cur.executemany(
                """
                INSERT INTO ml_brake_scores
                    (stock_code, corp_code, snapshot_date, bsns_year,
                     band, ml_score, ml_percentile, ml_rank,
                     ml_pass_count, ml_top_decile, ml_model_version,
                     ml_train_years)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                """, rows)
            conn.commit()
        print(json.dumps(summary, ensure_ascii=False))
        return 0
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
