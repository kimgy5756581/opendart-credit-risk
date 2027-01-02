"""그림자 포트폴리오: 실제 주문 없이 기록으로만 굴리는 비교 실험.

같은 날 같은 입력(후보 대기열·공시 경고·단기 층 판정)을 동결해
받고, 위험 예산 배수 상수 하나만 바꿔 판정 엔진을 유형마다 따로
돌린다. 중립형(배수 1)은 본체 실제 투자이고, 공격형(배수 2)과
보수형(배수 절반)은 여기서 기록으로만 굴린다. 허용 구간
(safe+grey)·대기열 순서·ML 브레이크·종목당 상한 5%(50만원)·
하루 신규 6종목(출처당 3종목)·최대 보유 20종목은 세 유형 모두
같다. 총예산·기본 목표·종목당 위험량 상한만 배수에서 파생한다.
선택도 유형마다 따로 한다: 같은 대기열을 같은 순서로 보되,
유형의 남은 위험 예산과 현금으로 계획 금액(확인형 분할 1차)을
감당할 수 없는 후보는 건너뛰고 다음 순위를 탐색한다. 그래서
자금·예산이 차는 후반에는 선택 종목 자체가 유형마다 달라진다.
1주 미만 건너뛰기(클로드 재검수 N4)도 유형마다 따로 판정한다:
예상 목표 금액의 절반인 1차 금액이 주가보다 작으면 건너뛰고
같은 출처 다음 순위를 탐색한다. 품질 20 종목은 공격형(2배)
1차 80,000원이라 주가 50,000원을 살 수 있지만 중립형(1배)
40,000원·보수형(절반) 20,000원은 못 사므로, 보수형이 가장
많이 건너뛴다. 건너뛴 사유는 skipped 기록에 남긴다.
계획도 유형마다 따로 남긴다(logs/shadow-plan-v2-<유형>-YYYYMMDD.json).
주문 함수는 호출하지 않는다.

v2(2027-01-04 시작, 사용자 승인 2026-12-30): v1 상태 파일
(logs/shadow_state.json)은 동결해 읽지도 쓰지도 않고, 새 상태 파일
(logs/shadow_state_v2.json)로 현금 100%에서 다시 시작한다. 소수점
보유는 마이그레이션하지 않는다. 가상 체결도 본체와 같은 확인형
분할이다: 첫날 목표의 절반을 정수 주식으로 사고, 다음 실행일에
재심사(허용 구간·단기 층·오늘 목표 금액)를 통과한 종목만 나머지
를 정수 주식으로 산다. 보유 종목은 매일 목표 비중으로 되돌리는
드리프트 리밸런싱을 하지 않고, 목표 목록에서 사라져도 HOLD가
기본이다. 매도는 본체 sell_rules.plan_sells를 그대로 재사용한다
(의무 전량·경고 축소·무거래 구간·하루 축소 상한 동일). 수수료/
세금/슬리피지는 상태에 굽지 않고 매수·매도 금액(buy_krw/sell_krw)
을 거래와 누적에 기록해 보고 단계 시나리오로 계산한다. 그래서
수익률은 비용 미반영 규칙 비교용 지표다. 체결·평가 가격은
현재가 우선이고, 현재가 조회가 실패할 때만 전일 종가로 대체하며
종목별 price_source를 기록한다. 단, 대체 가격
(last_close_fallback)으로는 거래하지 않는다: 신규 매수와 매도는
그날 보류하고 분할 2차 나머지는 취소하지 않고 다음 실행일로
넘겨 다시 심사한다(평가에만 대체 가격을 쓴다). 2차 공식은
본체 build_plan과 다르다: 본체는 오늘 목표를 초기 자본 x 오늘
목표 비중으로 구하고 목표 비중이 없으면 나머지를 공시 경고
배수(1/1.5/3)로 나누며, 현금 비례 축소로 잘린 2차 몫은
remaining_after로 다음 날에 넘긴다. 그림자는 오늘 목표를 현재
평가액 x 오늘 목표 비중(ML·단기 층 반영)으로 구하고 경고 배수
나눗셈이 없으며, 현금 축소로 잘린 몫은 취소한다. 본체 목표
비중은 경고·ML 반영값이지만 단기 층 축소는 금액에만 반영되고
목표 비중 자체에는 반영되지 않는 점도 다르다. 이 차이는
기록 execution_conditions.second_tranche_formula에도 명시한다.
그림자는 아침 09:30 가상 체결이라
본체 장중 안전 게이트(-5%/+7%)와 당일 공시 즉시 매도를 적용하지
않는다. 그래서 그림자 수익률을 본체 실제 수익률과 직접 비교하지
않고, 같은 그림자 조건 안의 유형·ML 쌍 차이로만 해석한다.

- 공격형(bold): 위험 예산 배수 2(총예산 200, 기본 목표 10%,
  종목당 위험량 상한 10단위). 종목 상한 5%에 걸리는 safe는
  중립형과 금액이 같고, grey·경고 종목은 중립형보다 크게 실린다.
- 보수형(cautious): 위험 예산 배수 절반(총예산 50, 기본 목표
  2.5%, 종목당 위험량 상한 2.5단위). 확신 배수가 높아도
  위험량 상한에 걸려 종목당 최대 2.5%까지만 실린다.
- ML 브레이크형(ml_brake)/ML 무브레이크형(ml_no_brake): 본체와
  같은 예산 100·기본 목표 5%·상한 5%·safe+grey 조건에서 ML 브레이크만
  켜고 끈 쌍이다. 축소 폭이 검증되지 않아, 브레이크 효과를
  이 쌍의 평가액·수익률·낙폭 차이로 먼저 측정한다.

두 프로필 모두 critical/distress/stale/unknown을 사지 않는다.
그림자 실험이 가드레일 차단을 뒤집는 일은 없다. 단기 DEFER/EXCLUDE는
신규 매수와 2차 매수만 미루고 기존 가상 보유는 그 사유만으로 팔지
않는다(본체 매도 규칙과 같은 패닉 매도 방지).

상태(현금/가상 보유/분할 나머지/재진입 금지/누적 매수·매도 금액/
마지막 날짜)는 logs/shadow_state_v2.json에 남고, 매일 판단 로그
(decisions-YYYYMMDD.jsonl)에 record_type="shadow", shadow_version=2
기록으로 평가액과 수익률(누적/당일)이 쌓인다. 시작일 전 실행은
v2_not_started 기록만 남기고 v1·v2 상태 파일을 건드리지 않는다.
같은 날짜를 다시 실행하면 중복 거래하지 않고 duplicate_skipped
기록만 남긴다. v2 상태 파일이 깨져 있으면 조용히 초기화하지 않고
오류를 올려 운영 기록에 error로 남긴다(현금 100% 부활 방지).
"""
from __future__ import annotations

import json
import os

from config import (BASE_RISK_BUDGET, CAPITAL_KRW, MAIN_BASE_PCT, MAIN_CAP_PCT,
                    MAIN_RISK_CAP_PCT, MAX_HOLDINGS,
                    MAX_NEW_PER_DAY, MAX_NEW_PER_SOURCE, SEAT_PCT,
                    SHADOW_BOLD_BASE_PCT, SHADOW_BOLD_BUDGET,
                    SHADOW_BOLD_CAP_PCT, SHADOW_BOLD_MULTIPLIER,
                    SHADOW_BOLD_RISK_CAP, SHADOW_CAUTIOUS_BASE_PCT,
                    SHADOW_CAUTIOUS_BUDGET, SHADOW_CAUTIOUS_CAP_PCT,
                    SHADOW_CAUTIOUS_MULTIPLIER, SHADOW_CAUTIOUS_RISK_CAP)
from ml_brake import (_date_present, _is_bool_like, _num,
                      _proven_uplift, _valid_date, apply_ml_brake,
                      ml_fields)
from risk_budget import allocate, normalize_warning
from sell_rules import plan_sells
from short_term import apply_short_term

# v1은 동결: 이 파일은 더 이상 읽지도 쓰지도 않는다.
STATE_FILENAME_V1_FROZEN = "shadow_state.json"
STATE_FILENAME = "shadow_state_v2.json"
SHADOW_VERSION = 2
SHADOW_V2_START_DATE = "2027-01-04"
# 늦은 개장일: 2027-01-04는 개장식으로 정규장이 10:00 개장이다
# (한국거래소 안내, 2026-12-30 보도). 09:30 아침 실행의 현재가는
# 사실상 전일 종가이므로 개장 전 가격으로는 거래하지 않는다.
LATE_OPEN_TIMES = {"2027-01-04": "10:00"}
# 비용은 상태에 반영하지 않는다. 매도 제세금 0.20%는 법정 세율
# 참고값으로 기록에만 남기고, 수수료는 모의계좌 요율 미확정이라
# 지어 넣지 않는다. 보고 단계에서 buy_krw/sell_krw로 시나리오 계산.
SELL_TAX_RATE_PCT_REFERENCE = 0.20

# 배수 2배/절반은 데이터 근거가 없는 비교 실험 설계값이다
# (config.py에서 본체 자리 기준에 맞춰 파생). 세 유형은 이
# 배수 하나만 다르므로, 유형 간 차이는 위험 예산 한도의
# 효과로 해석할 수 있다. 운영 중에는 바꾸지 않는다.
# 중립형은 그림자가 아니라 본체 실제 투자다. 아래 NEUTRAL은
# 본체(daily_run allocate 기본값)와 같은 값인지 검증하는 기준이다.
PROFILES: dict[str, dict] = {
    "bold": {
        "label": "공격형",
        "budget_multiplier": SHADOW_BOLD_MULTIPLIER,
        "total_budget": SHADOW_BOLD_BUDGET,
        "base_pct": SHADOW_BOLD_BASE_PCT,
        "cap_pct": SHADOW_BOLD_CAP_PCT,
        "risk_cap": SHADOW_BOLD_RISK_CAP,
        "allowed_bands": ("safe", "grey"),
        "grey_base_risk_as_safe": False,
        "ml_brake_enabled": True,
        "ignore_ml_demotion": False,
    },
    "cautious": {
        "label": "보수형",
        "budget_multiplier": SHADOW_CAUTIOUS_MULTIPLIER,
        "total_budget": SHADOW_CAUTIOUS_BUDGET,
        "base_pct": SHADOW_CAUTIOUS_BASE_PCT,
        "cap_pct": SHADOW_CAUTIOUS_CAP_PCT,
        "risk_cap": SHADOW_CAUTIOUS_RISK_CAP,
        "allowed_bands": ("safe", "grey"),
        "grey_base_risk_as_safe": False,
        "ml_brake_enabled": True,
        "ignore_ml_demotion": False,
    },
    # ML 브레이크 측정 쌍: 본체와 같은 조건에서 브레이크만 다르다.
    "ml_brake": {
        "label": "ML 브레이크형",
        "budget_multiplier": 1.0,
        "total_budget": BASE_RISK_BUDGET,
        "base_pct": SEAT_PCT,
        "cap_pct": MAIN_CAP_PCT,
        "risk_cap": MAIN_CAP_PCT,
        "allowed_bands": ("safe", "grey"),
        "grey_base_risk_as_safe": False,
        "ml_brake_enabled": True,
        "ignore_ml_demotion": False,
    },
    "ml_no_brake": {
        "label": "ML 무브레이크형",
        "budget_multiplier": 1.0,
        "total_budget": BASE_RISK_BUDGET,
        "base_pct": SEAT_PCT,
        "cap_pct": MAIN_CAP_PCT,
        "risk_cap": MAIN_CAP_PCT,
        "allowed_bands": ("safe", "grey"),
        "grey_base_risk_as_safe": False,
        "ml_brake_enabled": False,
        "ignore_ml_demotion": True,
    },
}

# 중립형(본체 실제 투자) 기준값. 그림자로 따로 굴리지 않는다.
# daily_run의 allocate 호출이 이 값(배수 1)과 같은지 테스트로 고정한다.
NEUTRAL_PROFILE: dict = {
    "label": "중립형",
    "budget_multiplier": 1.0,
    "total_budget": BASE_RISK_BUDGET,
    "base_pct": MAIN_BASE_PCT,
    "cap_pct": MAIN_CAP_PCT,
    "risk_cap": MAIN_RISK_CAP_PCT,
    "allowed_bands": ("safe", "grey"),
    "grey_base_risk_as_safe": False,
    "ml_brake_enabled": True,
    "ignore_ml_demotion": False,
}
# 세 유형: 배수에서 파생되는 값(total_budget/base_pct/risk_cap)과
# 라벨을 빼면 전부 같아야 한다. 테스트가 이 불변식을 고정한다.
TYPE_PROFILES: dict[str, dict] = {
    "bold": PROFILES["bold"],
    "neutral": NEUTRAL_PROFILE,
    "cautious": PROFILES["cautious"],
}


def _initial_profile(capital: int) -> dict:
    return {"shadow_version": SHADOW_VERSION,
            "start_date": SHADOW_V2_START_DATE,
            "initial_capital_krw": capital, "cash_krw": float(capital),
            "positions": {}, "staged": {}, "reentry_bans": {},
            "cumulative_buy_krw": 0, "cumulative_sell_krw": 0,
            "last_date": None,
            "last_equity_krw": float(capital),
            "peak_equity_krw": float(capital), "max_drawdown_pct": 0.0}


def initial_state(capital: int) -> dict:
    return {name: _initial_profile(capital) for name in PROFILES}


def load_state(log_dir: str | None, capital: int,
               run_date: str = "") -> dict:
    """v2 상태 파일 읽기. 시작일 당일에 파일이 없을 때만 새로 시작한다.

    시작일 이후 파일이 없거나 파일에 프로필이 빠져 있으면 조용히
    현금 100%로 되살리지 않고 ValueError를 올린다(클로드 재검수
    2026-12-30 지적 2: 로컬·노트북 동기화 중 파일이 사라지면
    실험이 거짓으로 재시작되는 구멍).

    파일이 있는데 깨졌거나 버전이 다르면 조용히 초기화하지 않고
    ValueError를 올린다. 손상된 상태를 현금 100%로 되살리면
    실험 기록이 거짓이 되기 때문이다. v1 파일은 동결이라 보지 않는다.
    """
    state = initial_state(capital)
    if not log_dir:
        return state
    path = os.path.join(log_dir, STATE_FILENAME)
    if not os.path.exists(path):
        if run_date and run_date > SHADOW_V2_START_DATE:
            raise ValueError(
                f"시작일 이후 그림자 v2 상태 파일 없음: {path}")
        return state
    with open(path, encoding="utf-8") as f:
        raw = json.load(f)  # 깨졌으면 ValueError 그대로 올린다
    if not isinstance(raw, dict):
        raise ValueError(f"그림자 v2 상태 파일 형식 오류: {path}")
    for name in PROFILES:
        saved = raw.get(name)
        if saved is None:
            raise ValueError(
                f"그림자 v2 상태 파일 {name} 프로필 누락: {path}")
        if not isinstance(saved, dict) \
                or not isinstance(saved.get("positions"), dict) \
                or saved.get("shadow_version") != SHADOW_VERSION:
            raise ValueError(
                f"그림자 v2 상태 파일 {name} 항목 형식/버전 오류: {path}")
        merged = _initial_profile(
            int(saved.get("initial_capital_krw") or capital))
        merged.update({k: saved[k] for k in merged if k in saved})
        state[name] = merged
    return state


def save_state(log_dir: str | None, state: dict) -> None:
    if not log_dir:
        return
    os.makedirs(log_dir, exist_ok=True)
    path = os.path.join(log_dir, STATE_FILENAME)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def init_state_file(log_dir: str, capital: int) -> tuple[str, bool]:
    """v2 상태 파일을 명시적으로 초기화한다(시작 전 실행용).

    이미 있으면 검증만 하고 덮지 않는다(실험 기록 보호). 없으면
    현금 100% 초기 상태를 저장한다. 시작일이 실패해 파일이 없는
    상태가 영구 오류가 되는 것을 막는 명시 경로다.
    반환: (파일 경로, 새로 만들었는지).
    """
    if not log_dir:
        raise ValueError("그림자 v2 초기화에는 log_dir가 필요합니다")
    os.makedirs(log_dir, exist_ok=True)
    path = os.path.join(log_dir, STATE_FILENAME)
    if os.path.exists(path):
        load_state(log_dir, capital, SHADOW_V2_START_DATE)
        return path, False
    save_state(log_dir, initial_state(capital))
    return path, True


def is_preopen(run_date: str, run_at: str) -> bool:
    """늦은 개장일 개장 전 실행인지. run_at 시각이 없으면 False."""
    open_time = LATE_OPEN_TIMES.get(run_date or "")
    if not open_time or not run_at:
        return False
    text = str(run_at)
    if text[:10] != run_date:
        return False
    clock = text[11:16] if len(text) >= 16 and text[10] in "T " else ""
    return bool(clock) and clock < open_time


def needed_price_codes(state: dict, pass_items: list[dict]) -> list[str]:
    """가격이 필요한 종목: 통과 종목 + 프로필별 기존 보유·분할 나머지."""
    codes = [p["stock_code"] for p in pass_items]
    for profile in state.values():
        codes += list((profile.get("positions") or {}).keys())
        codes += list((profile.get("staged") or {}).keys())
    return list(dict.fromkeys(codes))


def _clean_prices(prices: dict | None) -> dict[str, float]:
    out = {}
    for code, value in (prices or {}).items():
        try:
            price = abs(float(str(value).replace(",", "")))
        except (TypeError, ValueError):
            continue
        if price > 0:
            out[str(code)] = price
    return out


def _position_value(positions: dict, prices: dict) -> float:
    total = 0.0
    for code, pos in positions.items():
        price = prices.get(code, pos.get("last_price") or 0)
        total += float(pos.get("qty") or 0) * float(price)
    return total


# 본판단이 거부한 ML 점수 상태. 그림자 재판정(embedded 재적용)은
# ml_percentile/ml_top_decile만 보고 날짜를 항목 날짜로 바꿔
# 브레이크를 되살리므로, 이 상태는 프로필 재판정에서 상속한다.
_ML_REJECTED_STATUSES = ("snapshot_mismatch", "missing",
                         "not_rule_pass")


def _base_warning(item: dict) -> int:
    """ML 가산 전 공시/LLM 경고. 본체 가산이 섞인 llm_warning을
    그대로 쓰면 ml_no_brake 대조군이 오염되므로 가산 전 값에서
    프로필별로 다시 계산한다.

    차감은 ml_brake._proven_uplift로 입증될 때만 한다. 이전
    구현은 warning_before_ml이 없으면 가산분을 입증 없이 빼서
    손상된 가산분(uplift 2 등)이 실제 경고를 지웠고,
    warning_before_ml만 믿으면 그 뒤 외부에서 오른 경고도
    사라졌다(챗지피티 재검수 M5, 2027-01-02). 본체
    apply_ml_brake와 같은 기준값 복원을 쓴다."""
    disc_raw = item.get("disclosure_warning")
    disc_valid = disc_raw is not None \
        and not _is_bool_like(disc_raw) \
        and _num(disc_raw) is not None
    uplift_prev = _proven_uplift(
        item, disc_valid, normalize_warning(disc_raw))
    llm_base = max(0, normalize_warning(
        item.get("llm_warning", 0)) - uplift_prev)
    if disc_valid:
        return max(normalize_warning(disc_raw), llm_base)
    return llm_base


def _ml_score_rejected(item: dict) -> str | None:
    """거부된 점수면 거부 사유 상태, 아니면 None.

    날짜 비교는 본체 ml_brake와 같은 정규화를 쓴다. 앞
    10자리만 비교하면 "20270102"와 "2027-01-02" 같은 같은
    날짜 표기 차이가 mismatch가 되고, 반대로
    "2027-01-02X" 같은 손상 날짜가 정상 날짜와 같아 보여
    거부해야 할 점수가 되살아난다(챗지피티 재검수 M1·H5,
    2027-01-02). 날짜가 있는데 손상됐으면 본체와 같이
    snapshot_mismatch로 거부하고, 한쪽이 아예 없으면 기존
    동작대로 거부하지 않는다."""
    status = item.get("ml_score_status")
    if status in _ML_REJECTED_STATUSES:
        return status
    ml_raw = item.get("ml_snapshot_date")
    item_raw = item.get("snapshot_date")
    ml_date = _valid_date(ml_raw)
    item_date = _valid_date(item_raw)
    if (_date_present(ml_raw) and not ml_date) \
            or (_date_present(item_raw) and not item_date):
        return "snapshot_mismatch"
    if ml_date and item_date and ml_date != item_date:
        return "snapshot_mismatch"
    return None


def _apply_profile_ml(item: dict, enabled: bool) -> dict:
    """프로필 조건으로 ML 브레이크를 독립 적용한 복사본.

    입력 llm_warning에 본체 ML 가산이 이미 섞여 있어도 가산 전
    경고에서 다시 계산하므로 ml_no_brake는 가산이 빠지고,
    브레이크 켠 프로필은 한 번만 가산된다. 본판단이 거부한
    점수(snapshot_mismatch 등)는 어떤 프로필에서도 되살리지
    않는다(점수 필드는 기록용으로만 남기고 ml_brake=False).
    """
    row = dict(item)
    base = _base_warning(row)
    row["llm_warning"] = base
    row["disclosure_warning"] = base
    rejected = _ml_score_rejected(row)
    if rejected is None:
        return apply_ml_brake([row], enabled=enabled)[0]
    saved = {k: row.get(k) for k in (
        "ml_score", "ml_percentile", "ml_rank", "ml_pass_count",
        "ml_top_decile", "ml_model_version", "ml_model_hash",
        "ml_snapshot_date")}
    for key in ("ml_score", "ml_percentile", "ml_rank",
                "ml_pass_count"):
        row[key] = None
    row["ml_top_decile"] = False
    out = apply_ml_brake([row], enabled=enabled)[0]
    out.update(saved)
    out["ml_brake"] = False
    out["ml_score_status"] = rejected
    out["ml_warning_uplift"] = 0
    out["disclosure_warning"] = base
    out["warning_before_ml"] = base
    out["warning_after_ml"] = base
    out["llm_warning"] = base
    return out


def _candidate_cost(cfg: dict, item: dict,
                    equity: float) -> tuple[float, int, int]:
    """후보 1종목의 위험 예산 사용량, 1차 계획 금액, 예상 목표 금액.

    선택 단계 추정치다. 실제 목표 금액은 선택+보유 전체를 함께
    배분하는 _targets가 정한다. 같은 allocate 규칙을 쓰므로
    유형 차이는 배수 파생 값(base_pct/risk_cap)에서만 나온다.
    1차 계획 금액은 확인형 분할 첫날 금액으로 목표의 절반이다.
    """
    entry = _apply_profile_ml(
        item, enabled=cfg.get("ml_brake_enabled", True))
    alloc = allocate([entry], total_budget=1e18,
                     cap_pct=cfg["cap_pct"], risk_cap=cfg["risk_cap"],
                     base_pct=cfg["base_pct"])[0]
    target_krw = int(equity * alloc["weight_pct"] / 100)
    return float(alloc["budget_used"]), (target_krw + 1) // 2, target_krw


def _item_price(item: dict, prices: dict | None) -> float | None:
    """선택 판정용 주가: 주입 가격 > 대기열 시장 지표 > 항목 가격."""
    raw = (prices or {}).get(item["stock_code"])
    if raw is None:
        raw = (item.get("market") or {}).get("price")
    if raw is None:
        raw = item.get("price_krw", item.get("price"))
    try:
        price = abs(float(str(raw).replace(",", "")))
    except (TypeError, ValueError):
        return None
    return price if price > 0 else None


def select_from_queues_with_skips(
        cfg: dict, queues: dict, positions: dict,
        banned_codes: set[str], equity: float | None = None,
        cash_krw: float | None = None,
        held_budget_used: float = 0.0,
        prices: dict | None = None) -> tuple[list[dict], list[dict]]:
    """같은 대기열을 같은 순서로 보되 유형 한도로 따로 뽑는다.

    고정 틀: 최대 보유 20, 하루 신규 6, 출처당 3, 중복이면 다음
    순위 탐색, 대기열 순서(queue_rank, ML 후순위 반영)는 세 유형
    동일. 유형 차이는 배수 파생 값으로 계산한 예상 금액, 남은
    위험 예산(total_budget - 보유 사용량), 현금뿐이다. 예상
    1차 금액(목표 절반)이 주가보다 작아 1주도 못 사는 후보(N4)와
    예산·현금 한도를 넘는 후보는 건너뛰고 같은 출처 다음 순위를
    탐색하며, 건너뛴 사유 기록(skipped)을 함께 반환한다.
    주가를 모르면 1주 판정을 할 수 없어 그 사유로는 건너뛰지
    않는다. 1차 금액이 주가와 같으면 1주를 살 수 있어 선택한다.
    """
    seats = max(0, MAX_HOLDINGS - len(positions))
    capacity = min(seats, MAX_NEW_PER_DAY)
    selected, seen = [], set(positions) | set(banned_codes)
    skipped: list[dict] = []
    skipped_keys: set[tuple[str, str, str]] = set()

    def record_skip(item: dict, source: str, reason_code: str,
                    reason: str, price: float | None,
                    target_krw: int, planned: int) -> None:
        key = (source, item["stock_code"], reason_code)
        if key in skipped_keys:
            return
        skipped_keys.add(key)
        skipped.append({
            "stock_code": item["stock_code"],
            "corp_name": item.get("corp_name"),
            "candidate_source": source,
            "queue_rank": item.get("queue_rank"),
            "quality_score": item.get("quality_score"),
            "price_krw": int(price) if price else None,
            "expected_target_amount_krw": target_krw,
            "expected_first_tranche_krw": planned,
            "skipped": True,
            "skip_reason_code": reason_code,
            "skipped_reason": reason,
            "reason": reason,
        })

    sources = [s for s in ("liquidity_core", "hidden_gem")
               if (queues or {}).get(s)]
    ordered_by_source = {}
    for source in sources:
        rank_key = "quality_rank" if cfg.get("ignore_ml_demotion") \
            else "queue_rank"
        ordered_by_source[source] = sorted(
            queues[source], key=lambda r: r.get(rank_key) or 999)
    taken_by_source = {s: 0 for s in sources}
    budget_used = float(held_budget_used)
    planned_total = 0
    while len(selected) < capacity:
        progressed = False
        for source in sources:
            if len(selected) >= capacity \
                    or taken_by_source[source] >= MAX_NEW_PER_SOURCE:
                continue
            for item in ordered_by_source[source]:
                code = item["stock_code"]
                if code in seen or item.get("band") not in cfg["allowed_bands"]:
                    continue
                price = _item_price(item, prices)
                if equity:
                    cost, planned, target_krw = _candidate_cost(
                        cfg, item, equity)
                    if price is not None and planned < price:
                        record_skip(
                            item, source,
                            "first_tranche_below_one_share",
                            f"예상 1차 금액 {planned:,}원이 주가 "
                            f"{int(price):,}원보다 작아 1주도 살 수 없어 "
                            f"건너뜀 (예상 목표 {target_krw:,}원, "
                            f"품질 {item.get('quality_score')}, "
                            f"{cfg.get('label', '')} 배수 "
                            f"{cfg.get('budget_multiplier')})",
                            price, target_krw, planned)
                        continue
                    if budget_used + cost > cfg["total_budget"] + 1e-9:
                        record_skip(
                            item, source, "skipped_budget",
                            f"남은 위험 예산으로 감당할 수 없어 건너뜀 "
                            f"(사용 예정 {budget_used + cost:.2f} > "
                            f"총예산 {cfg['total_budget']})",
                            price, target_krw, planned)
                        continue
                    if cash_krw is not None \
                            and planned_total + planned > cash_krw:
                        record_skip(
                            item, source, "skipped_cash",
                            f"남은 현금으로 1차 금액을 감당할 수 없어 "
                            f"건너뜀 (계획 합계 "
                            f"{planned_total + planned:,}원 > 현금 "
                            f"{int(cash_krw):,}원)",
                            price, target_krw, planned)
                        continue
                else:
                    cost, planned, target_krw = 0.0, 0, 0
                chosen = dict(item)
                chosen["candidate_source"] = source
                chosen["shadow_selected"] = True
                if equity:
                    chosen["expected_target_amount_krw"] = target_krw
                    chosen["expected_first_tranche_krw"] = planned
                    chosen["price_krw"] = int(price) if price else None
                selected.append(chosen)
                seen.add(code)
                taken_by_source[source] += 1
                budget_used += cost
                planned_total += planned
                progressed = True
                break
        if not progressed:
            break
    return selected, skipped


def select_from_queues_detailed(
        cfg: dict, queues: dict, positions: dict,
        banned_codes: set[str], **kwargs) -> tuple[list[dict], list[str]]:
    """선택 목록과 예산·현금 사유로 건너뛴 종목코드 목록을 반환한다.

    1주 미만 사유는 예산 사유가 아니므로 이 목록에 넣지 않는다.
    사유 기록 전체는 select_from_queues_with_skips가 반환한다.
    """
    selected, skipped = select_from_queues_with_skips(
        cfg, queues, positions, banned_codes, **kwargs)
    skipped_budget = list(dict.fromkeys(
        r["stock_code"] for r in skipped
        if r["skip_reason_code"] in ("skipped_budget", "skipped_cash")))
    return selected, skipped_budget


def select_from_queues(cfg: dict, queues: dict, positions: dict,
                       banned_codes: set[str], **kwargs) -> list[dict]:
    """select_from_queues_detailed의 선택 목록만 반환한다."""
    return select_from_queues_detailed(
        cfg, queues, positions, banned_codes, **kwargs)[0]


def _targets(profile_cfg: dict, pass_items: list[dict],
             short_term_results: dict, prices: dict,
             equity: float, positions: dict,
             banned_codes: set[str],
             price_sources: dict | None = None) -> tuple[dict, list[dict], list[str]]:
    """프로필 목표 금액 {code: 금액}, 목표 상세, 가격 없어 빠진 종목."""
    eligible, missing = [], []
    for item in pass_items:
        code = item["stock_code"]
        if item.get("band") not in profile_cfg["allowed_bands"]:
            continue
        if code in banned_codes:
            continue
        if code not in prices:
            missing.append(code)
            continue
        entry = _apply_profile_ml(
            item, enabled=profile_cfg.get("ml_brake_enabled", True))
        if profile_cfg["grey_base_risk_as_safe"] and entry.get("band") == "grey":
            # grey 허용 확대: 구간 기본 위험량만 safe로 계산한다.
            # 원래 구간은 original_band에 남겨 기록에서 구분한다.
            entry["original_band"] = "grey"
            entry["band"] = "safe"
        eligible.append(entry)

    target_amounts: dict[str, float] = {}
    details: list[dict] = []
    allocated = allocate(eligible,
                         total_budget=profile_cfg["total_budget"],
                         cap_pct=profile_cfg["cap_pct"],
                         risk_cap=profile_cfg["risk_cap"],
                         base_pct=profile_cfg["base_pct"]) if eligible else []
    for alloc in allocated:
        code = alloc["stock_code"]
        weight = alloc["weight_pct"]
        amount = equity * weight / 100
        verdict = short_term_results.get(code)
        if verdict and verdict.get("decision") == "DEFER" \
                and code in positions:
            # 단기 충격만으로 기존 보유를 팔지 않는다(본체와 같은 규칙).
            amount = float(positions[code].get("qty") or 0) * prices[code]
            weight = round(100 * amount / equity, 2) if equity else 0.0
        else:
            weight, amount = apply_short_term(weight, int(amount), verdict)
            amount = float(amount)
        if amount > 0:
            target_amounts[code] = amount
        details.append({
            "stock_code": code,
            "corp_name": alloc.get("corp_name"),
            "band": alloc.get("original_band") or alloc.get("band"),
            "z2": alloc.get("z2"),
            "llm_warning": alloc.get("llm_warning", 0),
            **ml_fields(alloc),
            "quality_score": alloc.get("quality_score"),
            "conviction_multiplier": alloc.get("conviction_multiplier"),
            "desired_weight_pct": alloc.get("desired_weight_pct"),
            "weight_cap_pct": alloc.get("weight_cap_pct"),
            "weight_pct": weight,
            "allocate_blocked_reason": alloc.get(
                "allocate_blocked_reason"),
            "target_amount_krw": int(round(amount)),
            "price_krw": prices[code],
            "price_source": (price_sources or {}).get(code, "injected"),
            "short_term_decision": (verdict or {}).get("decision"),
        })
    return target_amounts, details, missing


def _run_profile(name: str, cfg: dict, profile: dict,
                 pass_items: list[dict], short_term_results: dict,
                 prices: dict, banned_codes: set[str],
                 run_date: str, run_at: str,
                 selected: list[dict] | None = None,
                 skipped_budget_codes: list[str] | None = None,
                 skipped_records: list[dict] | None = None,
                 price_sources: dict | None = None,
                 disclosure_failed_codes: set[str] | None = None) -> dict:
    """그림자 v2 하루 실행. 실제 주문 없이 정수 주식으로만 가상 체결한다.

    순서: plan_sells 매도 -> 분할 2차 재심사 -> 신규 1차 절반.
    보유 종목은 목표 비중으로 되돌리지 않는다(드리프트 리밸런싱
    제거). 목표 목록에서 사라진 보유도 HOLD가 기본이고, 매도는
    plan_sells 판정(critical/distress/severity3/경고 축소)만으로 한다.
    """
    from datetime import date as _date

    price_sources = dict(price_sources or {})
    fallback_codes = {c for c, s in price_sources.items()
                      if s in ("last_close_fallback",
                               "preopen_last_close")}
    deferred_trades: list[dict] = []
    disclosure_failed = set(disclosure_failed_codes or set())
    positions = profile.setdefault("positions", {})
    staged = profile.setdefault("staged", {})
    reentry_bans = profile.setdefault("reentry_bans", {})
    initial = float(profile.get("initial_capital_krw") or 0)
    last_equity = float(profile.get("last_equity_krw") or initial)
    equity_before = float(profile.get("cash_krw") or 0) \
        + _position_value(positions, prices)
    base = {
        "record_type": "shadow",
        "shadow_version": SHADOW_VERSION,
        "shadow_start_date": SHADOW_V2_START_DATE,
        "state_file": STATE_FILENAME,
        "date": run_date,
        "run_at": run_at,
        "stock_code": None,
        "corp_name": None,
        "profile": name,
        "profile_label": cfg["label"],
        "virtual": True,
        "ordered": False,
        "config": {
            "budget_multiplier": cfg["budget_multiplier"],
            "total_budget": cfg["total_budget"],
            "base_pct": cfg["base_pct"],
            "cap_pct": cfg["cap_pct"],
            "risk_cap": cfg["risk_cap"],
            "allowed_bands": list(cfg["allowed_bands"]),
            "grey_base_risk_as_safe": cfg["grey_base_risk_as_safe"],
            "ml_brake_enabled": cfg.get("ml_brake_enabled", True),
            "ignore_ml_demotion": cfg.get("ignore_ml_demotion", False),
            "max_new_per_day": MAX_NEW_PER_DAY,
            "max_new_per_source": MAX_NEW_PER_SOURCE,
            "max_holdings": MAX_HOLDINGS,
            "fill_rule": "integer_shares_confirmation_split",
            "cost_applied": False,
        },
        "selected_codes": [s["stock_code"] for s in (selected or [])],
        "selected_by_source": {
            src: [s["stock_code"] for s in (selected or [])
                  if s.get("candidate_source") == src]
            for src in ("liquidity_core", "hidden_gem")},
        "skipped_budget_codes": list(skipped_budget_codes or []),
        "skipped": list(skipped_records or []),
        "skipped_one_share_codes": [
            r["stock_code"] for r in (skipped_records or [])
            if r.get("skip_reason_code")
            == "first_tranche_below_one_share"],
        "initial_capital_krw": int(initial),
        "price_sources": price_sources,
        "disclosure_failed_codes": sorted(disclosure_failed),
        "execution_conditions": {
            "fill_timing": "morning_0930_virtual",
            "price_priority": "current_price_then_last_close_fallback",
            "fallback_price_trade_held": True,
            "fallback_price_use": "valuation_only_no_trade",
            "market_open_time": LATE_OPEN_TIMES.get(run_date, "09:00"),
            "preopen_price_trade_held": is_preopen(run_date, run_at),
            "second_tranche_formula": {
                "shadow": "min(remaining, max(0, equity_before x "
                          "today_weight_pct(ML/short-term applied) "
                          "- already_planned_first_tranche)); "
                          "cash-scaled cut is cancelled",
                "main_build_plan": "min(remaining, max(0, initial "
                                   "capital x today_target_weight_pct "
                                   "- already_planned_first_tranche)), "
                                   "or remaining / warning multiplier "
                                   "(1/1.5/3) when no target pct; "
                                   "target pct reflects warning/ML but "
                                   "not short-term scaling; cash-scaled "
                                   "cut carries to next day",
                "differs_from_main": True,
            },
            "intraday_gate_applied": False,
            "intraday_disclosure_sell_applied": False,
            "direct_comparison_with_main": False,
            "note": "그림자는 본체 장중 안전 게이트와 당일 공시 즉시 "
                    "매도를 적용하지 않으므로 본체 실제 수익률과 직접 "
                    "비교하지 않고 그림자 내부 유형·ML 쌍 차이로만 해석",
        },
    }

    def finish(status: str, equity: float, trades: list[dict],
               details: list[dict], missing: list[str],
               stale: list[str], turnover: float,
               sell_plans: list[dict] | None = None,
               cancelled_staged: list[dict] | None = None) -> dict:
        invested = _position_value(positions, prices)
        peak = max(float(profile.get("peak_equity_krw") or equity), equity)
        drawdown = round((equity / peak - 1) * 100, 2) if peak else 0.0
        buy_krw = sum(t.get("buy_krw") or 0 for t in trades)
        sell_krw = sum(t.get("sell_krw") or 0 for t in trades)
        return {
            **base,
            "status": status,
            "equity_krw": int(round(equity)),
            "cash_krw": int(round(float(profile.get("cash_krw") or 0))),
            "invested_krw": int(round(invested)),
            "cash_pct": round(100 * float(profile.get("cash_krw") or 0)
                              / equity, 2) if equity else 0.0,
            "invested_pct": round(100 * invested / equity, 2)
                            if equity else 0.0,
            "return_pct": round((equity / initial - 1) * 100, 2)
                          if initial else None,
            "daily_return_pct": round(
                (equity_before / last_equity - 1) * 100, 2)
                if last_equity and status == "virtual_v2" else 0.0,
            "max_drawdown_pct": min(
                float(profile.get("max_drawdown_pct") or 0.0), drawdown),
            "position_count": len(positions),
            "positions": {
                code: {"qty": int(pos.get("qty") or 0),
                       "corp_name": pos.get("corp_name"),
                       "band": pos.get("band"),
                       "purchase_date": pos.get("purchase_date"),
                       "last_price": pos.get("last_price")}
                for code, pos in sorted(positions.items())},
            "staged_after": [
                {"stock_code": code, **dict(info)}
                for code, info in sorted(staged.items())],
            "cancelled_staged": cancelled_staged or [],
            "deferred_trades": list(deferred_trades),
            "fallback_price_codes": sorted(fallback_codes),
            "sell_plans": sell_plans or [],
            "turnover_pct": round(turnover, 2),
            "buy_krw": int(buy_krw),
            "sell_krw": int(sell_krw),
            "cumulative_buy_krw": int(
                profile.get("cumulative_buy_krw") or 0),
            "cumulative_sell_krw": int(
                profile.get("cumulative_sell_krw") or 0),
            "cost": {
                "applied": False,
                "status": "recorded_for_scenario_not_applied",
                "buy_krw": int(buy_krw),
                "sell_krw": int(sell_krw),
                "sell_tax_rate_pct_reference":
                    SELL_TAX_RATE_PCT_REFERENCE,
                "fee_rate_pct": None,
                "fee_note": "모의계좌 수수료 요율 미확정이라 지어 넣지 않음",
                "slippage_krw": None,
            },
            "targets": details,
            "trades": trades,
            "missing_price_codes": missing,
            "stale_price_codes": stale,
            "reason": "실제 주문 없음, 그림자 v2 정수 주식 확인형 분할 "
                      "가상 체결 (비용은 기록만 하고 미반영)",
        }

    # 시작일 전에는 v1 동결·v2 미시작이라 상태를 건드리지 않는다.
    if not run_date or run_date < SHADOW_V2_START_DATE:
        return finish("v2_not_started", equity_before, [], [], [], [], 0.0)
    last_date = profile.get("last_date")
    if last_date and run_date <= last_date:
        status = "duplicate_skipped" if run_date == last_date \
            else "out_of_order_skipped"
        return finish(status, last_equity, [], [], [], [], 0.0)
    if equity_before <= 0 or initial <= 0:
        return finish("error_no_equity", equity_before, [], [], [], [], 0.0)

    target_amounts, details, missing = _targets(
        cfg, pass_items, short_term_results, prices, equity_before,
        positions, banned_codes, price_sources=price_sources)
    detail_by_code = {d["stock_code"]: d for d in details}
    items_by_code = {p["stock_code"]: p for p in pass_items}
    stale = [c for c in positions if c not in prices]

    # 정상 목표 비중(경고 0 기준): plan_sells 경고 축소의 기준이다.
    normal_items = [dict(p, llm_warning=0, disclosure_warning=0,
                         warning_before_ml=0, warning_after_ml=0,
                         ml_warning_uplift=0)
                    for p in pass_items]
    _nt, normal_details, _nm = _targets(
        cfg, normal_items, {}, prices, equity_before, positions,
        banned_codes, price_sources=price_sources)
    # 비중 0(allocate 격리·품질 0)도 목표 없음(0)으로 명시한다.
    # 빼 버리면 아래 보유 기록의 옛 normal_target으로 폴백해
    # 차단된 종목이 옛 목표로 경고 축소 매도되는 측정 오염이
    # 생긴다(클로드 M2). 같은 코드가 중복이면 carrier의 큰
    # 비중을 남기고, 전부 0이면 0이 남는다.
    normal_targets: dict[str, float] = {}
    for d in normal_details:
        weight = d.get("weight_pct") or 0.0
        code = d["stock_code"]
        if code not in normal_targets or weight > normal_targets[code]:
            normal_targets[code] = weight

    active_bans = {code for code, until in reentry_bans.items()
                   if str(until or "") >= run_date}
    banned_all = set(banned_codes) | active_bans

    trades: list[dict] = []
    cancelled_staged: list[dict] = []

    def record_trade(code: str, side: str, qty: int, price: float,
                     tranche: int | None, reason_code: str) -> int:
        amount = int(round(qty * price))
        trades.append({
            "stock_code": code,
            "corp_name": (items_by_code.get(code) or {}).get("corp_name")
                         or (positions.get(code) or {}).get("corp_name"),
            "side": side,
            "qty": int(qty),
            "amount_krw": amount,
            "buy_krw": amount if side == "virtual_buy" else 0,
            "sell_krw": amount if side == "virtual_sell" else 0,
            "price_krw": price,
            "price_source": price_sources.get(code, "injected"),
            "tranche": tranche,
            "reason_code": reason_code,
            "cost_applied": False,
            "fee_krw": None,
            "tax_krw": None,
            "slippage_krw": None,
        })
        return amount

    # --- 매도: 본체 plan_sells 재사용 (HOLD 기본) ---
    holdings = []
    for code, pos in sorted(positions.items()):
        raw_qty = float(pos.get("qty") or 0)
        if raw_qty != int(raw_qty):
            raise ValueError(
                f"그림자 v2 보유 수량이 정수가 아님: {code} {raw_qty}")
        price = prices.get(code) or pos.get("last_price") or 0
        holdings.append({
            "stock_code": code,
            "corp_name": pos.get("corp_name"),
            "qty": int(raw_qty),
            "eval_amount": int(raw_qty) * float(price) if price else None,
            "current_price": price or None,
            "purchase_date": pos.get("purchase_date"),
            "normal_target_weight_pct": normal_targets.get(
                code, pos.get("normal_target_weight_pct")),
        })
    scores = {}
    disclosures = {}
    for code in positions:
        item = items_by_code.get(code)
        if item is not None:
            scores[code] = {
                "band": item.get("band"), "z2": item.get("z2"),
                "impairment_pct": item.get("impairment_pct"),
                "equity": item.get("equity"),
                "audit_opinion_class": item.get("audit_opinion_class"),
                "corp_name": item.get("corp_name"),
            }
            disclosures[code] = {
                # 매도 경고도 프로필별로 독립 계산한다. 공통 입력의
                # llm_warning(본체 ML 가산 포함)을 그대로 넘기면
                # ml_no_brake까지 경고 축소 매도를 한다.
                "warning": 0 if code in disclosure_failed
                           else _apply_profile_ml(
                               item, enabled=cfg.get(
                                   "ml_brake_enabled", True)
                           )["llm_warning"],
                "events": [] if code in disclosure_failed
                          else item.get("disclosure_events") or [],
                "reason": item.get("disclosure_reason", ""),
            }
    sell_plans = plan_sells(
        holdings, scores, disclosures=disclosures,
        data_errors={c: "그림자 보유 공시 조회 실패"
                     for c in disclosure_failed if c in positions},
        short_terms=short_term_results,
        today=_date.fromisoformat(run_date),
        capital_krw=initial, normal_targets=normal_targets) \
        if holdings else []
    sold_today: set[str] = set()
    sell_decision_codes: set[str] = set()
    for plan in sell_plans:
        code = plan["stock_code"]
        if plan.get("decision") in ("SELL_ALL", "REDUCE"):
            sell_decision_codes.add(code)
        sell_qty = int(plan.get("sell_qty") or 0)
        if sell_qty <= 0:
            continue
        if code in fallback_codes:
            # 대체 가격(전일 종가)으로는 팔지 않는다. 판정은 다음
            # 실행일에 현재가로 다시 내리며 재진입 금지도 걸지 않는다.
            plan["virtual_sell_deferred"] = "fallback_price_trade_held"
            deferred_trades.append({
                "stock_code": code, "side": "virtual_sell",
                "qty": sell_qty, "price_source": price_sources.get(code, "last_close_fallback"),
                "reason_code": "fallback_price_trade_held",
                "reason": "현재가 조회 실패로 전일 종가 대체, "
                          "대체 가격 거래 보류"})
            continue
        price = prices.get(code)
        if not price:
            plan["virtual_sell_deferred"] = "missing_price"
            continue
        sell_qty = min(sell_qty, int(positions[code].get("qty") or 0))
        if sell_qty <= 0:
            continue
        amount = record_trade(code, "virtual_sell", sell_qty, price,
                              None, plan.get("reason_code") or "sell")
        profile["cash_krw"] = float(profile.get("cash_krw") or 0) + amount
        profile["cumulative_sell_krw"] = int(
            profile.get("cumulative_sell_krw") or 0) + amount
        sold_today.add(code)
        remaining_qty = int(positions[code].get("qty") or 0) - sell_qty
        if remaining_qty <= 0:
            positions.pop(code, None)
        else:
            positions[code]["qty"] = remaining_qty
            positions[code]["last_price"] = price
        if plan.get("reentry_ban_until"):
            reentry_bans[code] = plan["reentry_ban_until"]

    # --- 매수 의도: 분할 2차 재심사 + 신규 1차 절반 ---
    # 현금 상한은 본체처럼 전체 계획 총액 비례 축소로 적용한다.
    intents: list[dict] = []

    def cancel_staged(code: str, info: dict, reason: str) -> None:
        cancelled_staged.append({
            "stock_code": code,
            "remaining_amount_krw": int(
                info.get("remaining_amount_krw") or 0),
            "first_date": info.get("first_date"),
            "reason": reason,
        })

    for code, info in list(staged.items()):
        if str(info.get("first_date") or "") >= run_date:
            continue  # 같은 날 2차는 없다(다음 실행일 재심사)
        remaining = int(info.get("remaining_amount_krw") or 0)
        item = items_by_code.get(code)
        verdict = (short_term_results.get(code) or {}).get("decision")
        if remaining <= 0:
            staged.pop(code, None)
            continue
        if code in fallback_codes:
            # 대체 가격으로는 2차를 사지 않되 나머지는 취소하지
            # 않고 다음 실행일 재심사로 넘긴다.
            deferred_trades.append({
                "stock_code": code, "side": "virtual_buy", "tranche": 2,
                "remaining_amount_krw": remaining,
                "price_source": price_sources.get(code, "last_close_fallback"),
                "reason_code": "fallback_price_trade_held",
                "reason": "현재가 조회 실패로 전일 종가 대체, "
                          "대체 가격 거래 보류(2차 나머지는 유지)"})
            continue
        if code not in positions:
            cancel_staged(code, info, "보유 없음으로 분할 나머지 취소")
        elif code in sell_decision_codes:
            cancel_staged(code, info,
                          "같은 날 매도/축소 판정과 충돌해 2차 취소")
        elif code in disclosure_failed:
            cancel_staged(code, info,
                          "공시 조회 실패로 2차 보류·취소, 보유는 HOLD"
                          "(공시 매도 없음)")
        elif code in banned_all:
            cancel_staged(code, info, "재진입 금지로 분할 나머지 취소")
        elif item is None or item.get("band") not in cfg["allowed_bands"]:
            cancel_staged(code, info,
                          "다음 날 재심사 미통과(허용 구간 밖/목록 없음)"
                          "로 나머지 취소, 보유는 HOLD")
        elif verdict in ("DEFER", "EXCLUDE"):
            cancel_staged(code, info,
                          f"단기 층 {verdict}로 2차 취소, 보유는 HOLD")
        elif code not in prices:
            cancel_staged(code, info, "가격 없어 2차 취소, 보유는 HOLD")
        else:
            today_target = int(
                (detail_by_code.get(code) or {}).get(
                    "target_amount_krw") or 0)
            already = int(info.get("target_amount_krw") or 0) - remaining
            planned = min(remaining, max(0, today_target - already))
            if planned <= 0:
                cancel_staged(
                    code, info,
                    f"오늘 목표 {today_target:,}원이 1차 {already:,}원"
                    " 이하라 2차 취소")
            else:
                intents.append({
                    "stock_code": code, "tranche": 2,
                    "target_amount_krw": int(
                        info.get("target_amount_krw") or 0),
                    "planned_amount_krw": planned,
                    "staged_remaining_krw": remaining,
                    "staged_cancelled_krw": remaining - planned,
                    "first_date": info.get("first_date"),
                })
                continue
        staged.pop(code, None)

    if selected is not None:
        new_codes = [s["stock_code"] for s in selected]
    else:
        new_codes = [d["stock_code"] for d in details
                     if d["stock_code"] not in positions]
    new_count = 0
    for code in new_codes:
        if new_count >= MAX_NEW_PER_DAY:
            break
        if code in positions or code in sold_today \
                or code in banned_all or code in staged \
                or code in disclosure_failed:
            continue
        if code in fallback_codes:
            deferred_trades.append({
                "stock_code": code, "side": "virtual_buy", "tranche": 1,
                "price_source": price_sources.get(code, "last_close_fallback"),
                "reason_code": "fallback_price_trade_held",
                "reason": "현재가 조회 실패로 전일 종가 대체, "
                          "대체 가격 거래 보류"})
            continue
        detail = detail_by_code.get(code)
        if not detail or code not in prices:
            continue
        verdict = (short_term_results.get(code) or {}).get("decision")
        if verdict in ("DEFER", "EXCLUDE"):
            continue
        target = int(detail.get("target_amount_krw") or 0)
        if target <= 0:
            continue
        planned = (target + 1) // 2  # 첫날 목표의 절반(올림, 본체 동일)
        intents.append({
            "stock_code": code, "tranche": 1,
            "target_amount_krw": target,
            "planned_amount_krw": planned,
        })
        new_count += 1

    cash = float(profile.get("cash_krw") or 0)
    total_planned = sum(i["planned_amount_krw"] for i in intents)
    scale = min(1.0, cash / total_planned) if total_planned > 0 else 1.0
    for intent in intents:
        code = intent["stock_code"]
        price = prices[code]
        scaled_planned = int(intent["planned_amount_krw"] * scale)
        qty = int(scaled_planned // price) if price else 0
        # 자리 상한: 최대 보유를 넘겨 새로 사지 않는다.
        if intent["tranche"] == 1 and code not in positions \
                and len(positions) >= MAX_HOLDINGS:
            qty = 0
        if qty <= 0:
            if intent["tranche"] == 2:
                info = staged.pop(code, {})
                cancel_staged(code, info,
                              "현금/주가로 1주도 살 수 없어 2차 취소")
            continue
        amount = record_trade(
            code, "virtual_buy", qty, price, intent["tranche"],
            "staged_second_tranche" if intent["tranche"] == 2
            else "new_first_tranche")
        profile["cash_krw"] = float(profile.get("cash_krw") or 0) - amount
        profile["cumulative_buy_krw"] = int(
            profile.get("cumulative_buy_krw") or 0) + amount
        item = items_by_code.get(code) or {}
        if code in positions:
            positions[code]["qty"] = int(
                positions[code].get("qty") or 0) + qty
            positions[code]["last_price"] = price
        else:
            positions[code] = {
                "qty": qty,
                "last_price": price,
                "corp_name": item.get("corp_name"),
                "band": item.get("band"),
                "purchase_date": run_date,
                "normal_target_weight_pct": normal_targets.get(code),
                "target_amount_krw": intent["target_amount_krw"],
            }
        if intent["tranche"] == 2:
            info = staged.pop(code, {})
            cancelled_krw = int(intent.get("staged_remaining_krw") or 0) \
                - scaled_planned
            if cancelled_krw > 0:
                cancelled_staged.append({
                    "stock_code": code,
                    "remaining_amount_krw": cancelled_krw,
                    "first_date": intent.get("first_date"),
                    "reason": "오늘 목표/현금 제한으로 잘린 2차 몫 취소"
                              "(다음 날로 넘기지 않음)",
                })
            _ = info
        else:
            remaining_after = intent["target_amount_krw"] - scaled_planned
            if remaining_after > 0:
                staged[code] = {
                    "target_amount_krw": intent["target_amount_krw"],
                    "remaining_amount_krw": remaining_after,
                    "first_date": run_date,
                    "first_tranche_planned_krw":
                        intent["planned_amount_krw"],
                    "first_tranche_scaled_krw": scaled_planned,
                    "first_buy_amount_krw": amount,
                    "corp_name": item.get("corp_name"),
                    "band": item.get("band"),
                }

    for code, pos in positions.items():
        if code in prices:
            pos["last_price"] = prices[code]

    equity_after = float(profile.get("cash_krw") or 0) \
        + _position_value(positions, prices)
    profile["last_date"] = run_date
    profile["last_equity_krw"] = equity_after
    profile["peak_equity_krw"] = max(
        float(profile.get("peak_equity_krw") or equity_after), equity_after)
    if profile["peak_equity_krw"]:
        profile["max_drawdown_pct"] = min(
            float(profile.get("max_drawdown_pct") or 0.0),
            round((equity_after / profile["peak_equity_krw"] - 1) * 100, 2))
    turnover_krw = sum(t["amount_krw"] for t in trades)
    turnover = 100 * turnover_krw / equity_before if equity_before else 0.0
    return finish("virtual_v2", equity_after, trades, details,
                  missing, stale, turnover, sell_plans=sell_plans,
                  cancelled_staged=cancelled_staged)



def shadow_plan_filename(profile: str, run_date: str) -> str:
    # 본체 계획(plan-YYYYMMDD.json)과 섞이지 않게 접두사를 둔다.
    # load_staged_state/export의 plan-*.json 탐색에 걸리지 않는다.
    return f"shadow-plan-v2-{profile}-{run_date.replace('-', '')}.json"


def build_shadow_plan(record: dict, selected: list[dict] | None,
                      run_date: str, run_at: str) -> dict:
    """유형별 하루 계획. 신규는 확인형 분할 1차(목표 절반)까지만.

    본체 계획과 같은 모양(종목/목표/계획 금액/차수/상태)이되
    virtual=True, ordered=False라 실제 주문 경로와 섞이지 않는다.
    """
    source_by_code = {s["stock_code"]: s.get("candidate_source")
                      for s in (selected or [])}
    items, held_items = [], []
    for t in record.get("targets") or []:
        entry = {
            "stock_code": t["stock_code"],
            "corp_name": t.get("corp_name"),
            "band": t.get("band"),
            "candidate_source": source_by_code.get(t["stock_code"]),
            "weight_pct": t.get("weight_pct"),
            "target_amount_krw": t.get("target_amount_krw"),
        }
        if t["stock_code"] in source_by_code:
            target = int(t.get("target_amount_krw") or 0)
            planned = (target + 1) // 2
            items.append({**entry, "planned_amount_krw": planned,
                          "remaining_after_krw": target - planned,
                          "tranche": 1, "status": "virtual_planned"})
        else:
            held_items.append({**entry, "status": "virtual_held"})
    trade_by_code = {t["stock_code"]: t for t in record.get("trades") or []
                     if t.get("side") == "virtual_buy"}
    for entry in items:
        trade = trade_by_code.get(entry["stock_code"]) or {}
        entry["virtual_qty"] = trade.get("qty")
        entry["virtual_amount_krw"] = trade.get("amount_krw")
        entry["status"] = "virtual_filled" if trade else "virtual_planned"
    return {
        "record_type": "shadow_execution_plan",
        "shadow_version": SHADOW_VERSION,
        "shadow_start_date": SHADOW_V2_START_DATE,
        "profile": record.get("profile"),
        "profile_label": record.get("profile_label"),
        "plan_date": run_date,
        "created_at": run_at,
        "virtual": True,
        "ordered": False,
        "config": record.get("config"),
        "selected_codes": record.get("selected_codes") or [],
        "selected_by_source": record.get("selected_by_source") or {},
        "skipped_budget_codes": record.get("skipped_budget_codes") or [],
        "skipped": record.get("skipped") or [],
        "skipped_one_share_codes":
            record.get("skipped_one_share_codes") or [],
        "items": items,
        "held_items": held_items,
        "positions": record.get("positions") or {},
        "staged_after": record.get("staged_after") or [],
        "cancelled_staged": record.get("cancelled_staged") or [],
        "deferred_trades": record.get("deferred_trades") or [],
        "fallback_price_codes": record.get("fallback_price_codes") or [],
        "sell_plans": record.get("sell_plans") or [],
        "trades": record.get("trades") or [],
        "buy_krw": record.get("buy_krw"),
        "sell_krw": record.get("sell_krw"),
        "cumulative_buy_krw": record.get("cumulative_buy_krw"),
        "cumulative_sell_krw": record.get("cumulative_sell_krw"),
        "cost": record.get("cost"),
        "price_sources": record.get("price_sources") or {},
        "disclosure_failed_codes":
            record.get("disclosure_failed_codes") or [],
        "execution_conditions": record.get("execution_conditions"),
        "target_total_krw": sum(i["target_amount_krw"] or 0 for i in items),
        "planned_total_krw": sum(i["planned_amount_krw"] for i in items),
        "cash_krw": record.get("cash_krw"),
        "invested_krw": record.get("invested_krw"),
        "equity_krw": record.get("equity_krw"),
    }


def save_shadow_plan(log_dir: str | None, plan: dict) -> str | None:
    if not log_dir:
        return None
    os.makedirs(log_dir, exist_ok=True)
    name = shadow_plan_filename(plan["profile"], plan["plan_date"])
    path = os.path.join(log_dir, name)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(plan, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)
    return name



def run_shadow(pass_items: list[dict],
               short_term_results: dict | None = None,
               prices: dict | None = None,
               run_date: str = "",
               run_at: str = "",
               capital: int = CAPITAL_KRW,
               log_dir: str | None = None,
               state: dict | None = None,
               banned_codes: set[str] | None = None,
               queues: dict | None = None,
               price_sources: dict | None = None,
               disclosure_failed_codes: set[str] | None = None
               ) -> list[dict]:
    """프로필마다 하루치 그림자 v2 가상 체결하고 기록을 반환한다.

    pass_items는 통과 종목에 더해 그림자 보유 종목의 현재 구간·공시
    정보까지 담은 목록이다. 차단 구간 보유가 섞여 들어와도 사지는
    않고 plan_sells 의무 매도 판정에만 쓴다. 시작일 전에는 상태
    파일을 읽지도 쓰지도 않고 v2_not_started 기록만 반환한다.
    실제 주문은 어떤 경우에도 나가지 않는다.
    """
    started = bool(run_date) and run_date >= SHADOW_V2_START_DATE
    if state is None:
        state = load_state(log_dir, capital, run_date) if started \
            else initial_state(capital)
    clean = _clean_prices(prices)
    if started and is_preopen(run_date, run_at):
        # 개장 전 현재가는 전일 종가와 같아 밤사이 갭을 피하게
        # 된다. 출처를 개장 전으로 다시 표시해 거래를 보류한다.
        price_sources = {c: "preopen_last_close" for c in clean}
    banned = set(banned_codes or set())
    records = []
    for name, cfg in PROFILES.items():
        profile_state = state[name]
        positions = profile_state.get("positions") or {}
        own_bans = {code for code, until in
                    (profile_state.get("reentry_bans") or {}).items()
                    if str(until or "") >= run_date}
        if queues and started:
            # 유형별 엔진 실행: 같은 대기열·같은 순서에서 자기
            # 위험 예산·현금 한도로 뽑고, 기존 가상 보유만 유지
            # 대상으로 함께 배분한다.
            held_items = [p for p in pass_items
                          if p["stock_code"] in positions]
            equity_before = float(profile_state.get("cash_krw") or 0) \
                + _position_value(positions, clean)
            held_eligible = [dict(p) for p in held_items
                             if p.get("band") in cfg["allowed_bands"]
                             and p["stock_code"] in clean]
            held_budget_used = sum(
                a["budget_used"] for a in allocate(
                    [_apply_profile_ml(p, enabled=cfg.get(
                        "ml_brake_enabled", True))
                     for p in held_eligible],
                    total_budget=1e18, cap_pct=cfg["cap_pct"],
                    risk_cap=cfg["risk_cap"],
                    base_pct=cfg["base_pct"])) if held_eligible else 0.0
            selected, skipped_records = select_from_queues_with_skips(
                cfg, queues, positions, banned | own_bans,
                equity=equity_before,
                cash_krw=float(profile_state.get("cash_krw") or 0),
                held_budget_used=held_budget_used,
                prices=clean)
            skipped = list(dict.fromkeys(
                r["stock_code"] for r in skipped_records
                if r["skip_reason_code"]
                in ("skipped_budget", "skipped_cash")))
            pool = selected + [p for p in held_items
                               if p["stock_code"] not in
                               {s["stock_code"] for s in selected}]
        else:
            selected, skipped, skipped_records, pool = \
                None, [], [], pass_items
        record = _run_profile(
            name, cfg, profile_state, pool, short_term_results or {},
            clean, banned, run_date, run_at, selected=selected,
            skipped_budget_codes=skipped,
            skipped_records=skipped_records,
            price_sources=price_sources,
            disclosure_failed_codes=disclosure_failed_codes)
        # 계획은 유형마다 따로 남긴다. 중복 실행이면 기존 계획을
        # 덮지 않고 파일 이름만 기록에 붙인다.
        plan_name = shadow_plan_filename(name, run_date)
        if record.get("status") == "virtual_v2":
            plan = build_shadow_plan(record, selected, run_date, run_at)
            record["plan_target_total_krw"] = plan["target_total_krw"]
            record["plan_planned_total_krw"] = plan["planned_total_krw"]
            record["plan_file"] = save_shadow_plan(log_dir, plan) \
                or plan_name
        else:
            record["plan_target_total_krw"] = None
            record["plan_planned_total_krw"] = None
            record["plan_file"] = plan_name if log_dir and os.path.exists(
                os.path.join(log_dir, plan_name)) else None
        records.append(record)
    if started:
        save_state(log_dir, state)
    return records
