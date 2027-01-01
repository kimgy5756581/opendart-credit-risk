"""머신러닝 보조 점수 브레이크.

규칙 엔진이 통과시킨 safe/grey 종목 안에서만 작동한다. 점수는
scripts/train_ml_brake.py가 고정 모델(로지스틱+랜덤포레스트
앙상블, 클로드 재검수 N3로 실험 기간 재학습 금지)로 채점해
Supabase ml_brake_scores에 저장하고, 이 모듈은 그 결과를 읽어
위험 상위 10%에 브레이크 표시를 붙인다. 채점 레코드의 모델
버전과 해시(ml_model_version/ml_model_hash)를 판단 기록까지
그대로 실어, 어떤 고정 모델의 판단인지 재현할 수 있게 한다.

브레이크는 차단이 아니다.
- 대기열에서는 같은 출처의 비브레이크 종목 뒤로 보낸다.
- 경고 단계를 1단계 올린다(최대 2단계). risk_budget의 경고
  배수 역수만큼 비중이 줄고 축소분은 현금으로 유보된다.
- 공시 경고 자체는 disclosure_warning에 그대로 남긴다. 후보
  깔때기의 공시 경고 0 조건은 공시 경고 기준이라, ML 때문에
  후보가 통째로 제외되지는 않는다.
- 점수가 없거나 스냅샷이 맞지 않으면 브레이크를 걸지 않고
  ml_score_status에 이유를 남긴다. 보조 점수 조회 실패가
  규칙 엔진 판단을 막지는 않는다.
"""
from __future__ import annotations

import math
import os
import sys
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from config import ML_BRAKE_MODEL_VERSION, ML_BRAKE_WARNING_UPLIFT  # noqa: E402
from guardrail import DEFAULT_SUPABASE_URL, _get  # noqa: E402
from risk_budget import normalize_warning  # noqa: E402

PASS_BANDS = ("safe", "grey")


def _num(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def normalize_score_entry(raw: dict | None) -> dict | None:
    if not isinstance(raw, dict):
        return None
    code = str(raw.get("stock_code") or "").strip().lstrip("A")
    if code.isdigit():
        code = code.zfill(6)
    if not code:
        return None
    percentile = _num(raw.get("ml_percentile"))
    if percentile is None:
        score = _num(raw.get("ml_score"))
        percentile = score * 100.0 if score is not None else None
    return {
        "stock_code": code,
        "corp_code": raw.get("corp_code"),
        "snapshot_date": str(raw.get("snapshot_date") or "")[:10] or None,
        "bsns_year": raw.get("bsns_year"),
        "band": raw.get("band"),
        "ml_score": _num(raw.get("ml_score")),
        "ml_percentile": percentile,
        "ml_rank": raw.get("ml_rank"),
        "ml_pass_count": raw.get("ml_pass_count"),
        "ml_top_decile": bool(raw.get("ml_top_decile")),
        "ml_model_version": raw.get("ml_model_version")
        or ML_BRAKE_MODEL_VERSION,
        "ml_model_hash": raw.get("ml_model_hash"),
        "ml_train_years": raw.get("ml_train_years"),
        "ml_generated_at": raw.get("generated_at"),
    }


def fetch_ml_scores(page_size: int = 1000) -> dict[str, dict]:
    """Supabase ml_brake_scores 전 행. 실패하면 예외를 던진다.

    호출 쪽(daily_run)이 실패를 ml_score_status로 기록하고
    브레이크 없이 진행한다. 테이블이 아직 없는 배포 순서에서도
    규칙 엔진 판단이 죽지 않게 하기 위해서다.
    """
    base_url = os.environ.get("SUPABASE_URL", DEFAULT_SUPABASE_URL)
    anon_key = (os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or os.environ.get("SUPABASE_ANON_KEY"))
    if not anon_key:
        raise RuntimeError("SUPABASE_ANON_KEY 환경변수가 없습니다.")
    # 마이그레이션 016 전이면 ml_model_hash 컬럼이 없어 조회가
    # 실패한다. 그때만 옛 컬럼 목록으로 다시 조회한다(해시는 None).
    base_select = (
        "stock_code,corp_code,snapshot_date,bsns_year,band,ml_score,"
        "ml_percentile,ml_rank,ml_pass_count,ml_top_decile,"
        "ml_model_version,ml_train_years,generated_at"
    )
    selects = (base_select + ",ml_model_hash", base_select)
    last_error = None
    for select in selects:
        rows: dict[str, dict] = {}
        offset = 0
        try:
            while True:
                path = (
                    "ml_brake_scores?select="
                    f"{urllib.parse.quote(select, safe=',')}"
                    f"&order=stock_code.asc&limit={page_size}"
                    f"&offset={offset}"
                )
                page = _get(path, base_url, anon_key)
                for raw in page:
                    entry = normalize_score_entry(raw)
                    if entry:
                        rows[entry["stock_code"]] = entry
                if len(page) < page_size:
                    return rows
                offset += page_size
        except Exception as exc:  # noqa: BLE001 - 옛 컬럼 목록으로 재시도
            if rows:
                raise
            last_error = exc
    raise last_error


def annotate_ml_brake(item: dict, ml_scores: dict | None,
                      enabled: bool = True) -> dict:
    """종목 dict에 ML 점수와 브레이크 표시를 붙인 복사본 반환.

    브레이크 조건은 전부 만족할 때만 선다: 기능 켜짐, 구간
    safe/grey, 점수 존재, 스냅샷 날짜 일치(양쪽 다 있을 때),
    상위 10% 표시. 하나라도 어긋나면 ml_brake=False이고
    ml_score_status에 이유가 남는다.
    """
    out = dict(item)
    code = str(out.get("stock_code") or "")
    entry = normalize_score_entry((ml_scores or {}).get(code)) \
        if ml_scores else None
    # 이미 붙은 ML 필드가 있으면 점수 dict 없이도 그대로 쓴다
    # (그림자 프로필이 같은 항목을 다시 판정할 때).
    if entry is None and out.get("ml_percentile") is not None:
        entry = normalize_score_entry(out)
    out["ml_score"] = entry.get("ml_score") if entry else None
    out["ml_percentile"] = entry.get("ml_percentile") if entry else None
    out["ml_rank"] = entry.get("ml_rank") if entry else None
    out["ml_pass_count"] = entry.get("ml_pass_count") if entry else None
    out["ml_top_decile"] = bool(entry.get("ml_top_decile")) if entry else False
    out["ml_model_version"] = entry.get("ml_model_version") if entry else None
    out["ml_model_hash"] = entry.get("ml_model_hash") if entry else None
    out["ml_snapshot_date"] = entry.get("snapshot_date") if entry else None
    out["ml_brake_enabled"] = bool(enabled)

    if not enabled:
        status = "disabled"
    elif out.get("band") not in PASS_BANDS:
        status = "not_rule_pass"
    elif entry is None:
        status = "missing"
    elif entry.get("snapshot_date") and out.get("snapshot_date") \
            and str(entry["snapshot_date"])[:10] \
            != str(out["snapshot_date"])[:10]:
        status = "snapshot_mismatch"
    elif out["ml_top_decile"]:
        status = "top_decile"
    else:
        status = "scored"
    out["ml_score_status"] = status
    out["ml_brake"] = status == "top_decile"
    return out


def apply_ml_brake(items: list[dict], ml_scores: dict | None = None,
                   enabled: bool = True) -> list[dict]:
    """통과 종목 목록에 ML 브레이크와 유효 경고 단계를 붙인다.

    입력 항목의 llm_warning은 공시/LLM 경고다. 브레이크 종목은
    유효 경고(llm_warning)를 1단계 올리고, 원래 경고는
    disclosure_warning과 warning_before_ml에 남긴다. 비중 축소는
    risk_budget.allocate가 유효 경고 배수로 수행하므로 여기서
    금액을 직접 줄이지 않는다(이중 축소 방지).
    """
    out = []
    for item in items:
        row = annotate_ml_brake(item, ml_scores, enabled=enabled)
        before = normalize_warning(
            row.get("disclosure_warning", row.get("llm_warning", 0)))
        after = min(2, before + ML_BRAKE_WARNING_UPLIFT) \
            if row["ml_brake"] else before
        row["disclosure_warning"] = before
        row["warning_before_ml"] = before
        row["warning_after_ml"] = after
        row["ml_warning_uplift"] = after - before
        row["llm_warning"] = after
        out.append(row)
    return out


def ml_fields(item: dict | None) -> dict:
    """판단/대기열/그림자 기록에 공통으로 남길 ML 필드."""
    item = item or {}
    return {
        "ml_score": item.get("ml_score"),
        "ml_percentile": item.get("ml_percentile"),
        "ml_rank": item.get("ml_rank"),
        "ml_pass_count": item.get("ml_pass_count"),
        "ml_top_decile": bool(item.get("ml_top_decile")),
        "ml_brake": bool(item.get("ml_brake")),
        "ml_score_status": item.get("ml_score_status"),
        "ml_model_version": item.get("ml_model_version"),
        "ml_model_hash": item.get("ml_model_hash"),
        "ml_warning_uplift": item.get("ml_warning_uplift", 0),
        "warning_before_ml": item.get("warning_before_ml"),
        "warning_after_ml": item.get("warning_after_ml"),
    }
