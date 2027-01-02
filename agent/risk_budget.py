"""위험 예산 기반 주문 통제.

규칙 엔진(guardrail)이 critical/distress를 차단한 뒤, 통과 종목 사이에서
비중을 나눈다. 종목마다 위험량을 계산하고, 포트폴리오 위험 예산 총량
(기본 100) 안에서 위험량이 클수록 비중이 작아지게 배분한다.
LLM은 경고 단계(0 없음/1 주의/2 강함)만 판정하고, 비중 계산은
이 모듈의 고정 규칙이 한다. LLM이 차단 결정을 뒤집지 못한다.

경고 배수는 보수적 익스포저 통제 계수다. 기본 비중(경고 없는 상태로
계산한 비중)에 배수의 역수를 곱해 줄이고, 줄어든 몫은 다른 종목에
재배분하지 않고 현금으로 유보한다. 그래야 종목이 적어 상한에
걸린 경우에도 경고가 실제로 비중을 줄인다(예: 5% -> 3.33% -> 1.67%).
종목별 상한은 세 유형 모두 5%(50만원)로 고정한다(2026-12-30
최종 결정). 기본 목표는 자리 기준 5%에서 출발하고, grey·경고·
ML 브레이크는 그 아래로 줄인다. 확신 배수는 상한을 넘기지
못하므로 품질이 높아도 5%를 넘지 않는다.
"""
from __future__ import annotations

import math

from config import BASE_RISK_BUDGET, MAIN_CAP_PCT, SEAT_PCT

# 구간 기본 위험량은 백테스트 구간별 1년 이벤트율 비율에서 왔다.
# 확정 표본 8,992건(전체 이벤트율 2.36%, 하위 10% 8.78%)에서
# grey(Z″ -0.67~1.38) 2.69%(37/1,375), safe(Z″ 1.38 이상)
# 1.43%(96/6,700)이라 비율은 1.88배다. safe 1/grey 2는 이를
# 반올림한 값이며, 1.88로 바꾸는 미세 조정은 표본 오차 안이라
# 하지 않는다. 표본이 갱신되면 같은 계산으로 비율을 다시 구해
# 다음 버전 재시작 전에만 반영한다.
BASE_RISK = {"safe": 1.0, "grey": 2.0}
# Z″ 가산(기준 2.6, 기울기 0.5)과 점수 없음 가산 1.0은 데이터
# 근거가 없는 사전 고정값이다. 같은 표본의 Z″ 구간별 이벤트율은
# 단조롭지 않다(grey 안 -0.67~0: 1.90%, 0~0.5: 3.80%,
# 0.5~1.0: 3.13%, 1.0~1.38: 1.83% / safe 안 1.38~2.0: 2.52%,
# 2.0~2.6: 1.05%, 2.6 이상: 1.36%). 즉 기울기 0.5는 측정값이
# 아니라 "Z″가 낮을수록 조금 더 줄인다"는 단조 평활 가정이며,
# 구간 기본값과 겹쳐 grey/safe 실효 위험량 비율(약 2.3배)을
# 이벤트율 비율(1.88배)보다 키운다. 민감도 확인: 기울기
# 0/0.25/0.5/1.0으로 같은 후보 집합의 allocate() 비중 변화를
# 비교한다. 운영 중에는 바꾸지 않는다.
Z2_REFERENCE = 2.6
Z2_SLOPE = 0.5
MISSING_Z2_ADD = 1.0
# 경고 배수 1/1.5/3은 데이터 근거가 없는 보수 계수다. 경고
# 단계별 후속 이벤트율 자료가 없어 단계 간격이 같은지, 2단계가
# 1단계의 2배 위험인지 검증되지 않았다. 민감도 확인: 배수
# (1, 1.25, 2)/(1, 1.5, 3)/(1, 2, 4)로 같은 후보 집합의 비중과
# 현금 유보율을 비교하고, credit_events 이력으로 경고 발생 후
# severity 상승률을 단계별로 재는 것이 데이터 근거를 만드는 길이다.
LLM_MULTIPLIER = {0: 1.0, 1: 1.5, 2: 3.0}
DEFAULT_BUDGET = BASE_RISK_BUDGET
DEFAULT_BASE_PCT = SEAT_PCT   # 기본 목표 5%(자리 기준)
DEFAULT_CAP_PCT = MAIN_CAP_PCT  # 상한 5%(50만원)
# 종목당 위험량 상한(budget_used 단위). 비중 상한과 맞춰야 한다.
# 예전 20.0은 비중 상한보다 훨씬 커서 safe(위험량 1)와
# grey(위험량 2 이상)가 둘 다 비중 상한에 걸려 같은 비중을 받았다.
# risk_cap = cap_pct(5)로 두면 safe 상한 5%, grey 상한 약 1.9%로
# 위험한 구간이 실제로 더 적게 실린다.
# 최종 비중 상한 = min(cap_pct, risk_cap / 기본 위험량).
DEFAULT_RISK_CAP = DEFAULT_CAP_PCT


def normalize_warning(value) -> int:
    """LLM 경고 입력 정규화. 누락/None/해석 불가 문자열은 0(경고 없음).

    숫자 문자열("1")은 그 단계로, 범위 밖 숫자는 0~2로 자른다.
    경고 정보가 깨졌다고 주문 판단 전체가 죽으면 안 되므로 예외를
    던지지 않는다. 단, 깨진 입력을 경고로 승격하지도 않는다.
    """
    if value is None or isinstance(value, bool):
        return 0
    if isinstance(value, int):
        # 거대한 int는 float 변환에서 OverflowError가 나 0으로
        # 떨어졌다. 양수면 범위 밖 큰 값이라 2로 자른다.
        return max(0, min(2, value))
    try:
        f = float(value)
        if not math.isfinite(f):
            return 2  # 깨진 경고는 강한 경고로 취급(축소 방향)
        level = int(f)
    except (TypeError, ValueError, OverflowError):
        return 0
    return max(0, min(2, level))


def base_risk_units(item: dict) -> float:
    """경고를 뺀 기본 위험량. 구간 기본값 + Z″가 낮을수록 가산."""
    band = item.get("band")
    # list/dict 구간은 해시 불가라 dict 멤버십 검사에서 TypeError로
    # 죽는다. 문자열이 아니면 주문 대상이 아닌 구간으로 거부한다.
    if not isinstance(band, str) or band not in BASE_RISK:
        raise ValueError(f"주문 대상이 아닌 구간: {band}")
    risk = BASE_RISK[band]
    z2 = item.get("z2")
    if isinstance(z2, bool):
        z2 = None  # bool은 점수가 아니다(True=1.0으로 읽으면 위험량 축소)
    try:
        z2 = float(z2) if z2 is not None else None
    except (TypeError, ValueError, OverflowError):
        z2 = None
    if z2 is not None and not math.isfinite(z2):
        z2 = None
    if z2 is None:
        risk += MISSING_Z2_ADD  # 점수 없음은 안전이 아님
    else:
        # Z″ 기준값 아래로 내려갈수록 위험량 가산(근거는 상단 주석)
        risk += max(0.0, Z2_REFERENCE - float(z2)) * Z2_SLOPE
    return risk


def risk_units(item: dict) -> float:
    """종목 위험량. 기본 위험량 x LLM 경고 배수(익스포저 통제 계수)."""
    warning = normalize_warning(item.get("llm_warning", 0))
    return base_risk_units(item) * LLM_MULTIPLIER[warning]


def conviction_multiplier(item: dict) -> float:
    """상한 쪽으로 키울 근거의 크기. 근거 없으면 1(기본 목표).

    품질 점수(후보 깔때기 대기열 안 상대 백분위 평균, 0~100)를
    쓴다. 점수 50에서 배수 1, 75에서 2.25, 100에서 4로 볼록하게
    커진다((점수/50)^2). 다만 종목 상한 5%를 넘지 못한다. 품질 점수가 없으면(보유 종목 등) 배수 1로 기본
    목표만 준다. grey와 ML 브레이크 종목은 배수를 1로 묶는다:
    체력이 약하거나 보조 점수가 위험하다고 본 종목은 상한 쪽으로
    키우지 않는다. 품질 점수는 상대 순위라 기대수익 근거가
    아니며, 이 배수 곡선은 데이터로 검증되지 않은 사전 고정값이다.
    민감도 확인: 배수 곡선을 선형/볼록/상한 2배로 바꿔 판단
    로그의 목표 비중과 현금 비중 변화를 비교한다.
    """
    if not isinstance(item, dict):
        return 1.0
    raw = item.get("quality_score")
    if raw is None:
        raw = item.get("candidate_quality_score")
    if isinstance(raw, int) and not isinstance(raw, bool):
        raw = max(0, min(100, raw))  # 거대한 int의 float 변환 실패 방지
    try:
        quality = float(raw)
    except (TypeError, ValueError, OverflowError):
        return 1.0
    if not math.isfinite(quality):
        return 1.0
    quality = max(0.0, min(100.0, quality))
    mult = round((quality / 50.0) ** 2, 4)
    # grey·ML 브레이크는 감액만 보존: 배수를 1로 복원해 저품질
    # 감액을 지우지 않는다(축소 전용 불변식).
    if item.get("band") != "safe" or item.get("ml_brake"):
        return min(1.0, mult)
    return mult



def _constant(name: str, value) -> float:
    """배분 상수 검증. 음수·bool·비숫자는 음수 비중을 만들 수 있어 거부한다."""
    if isinstance(value, bool) or isinstance(value, (str, bytes)):
        raise ValueError(f"배분 상수 {name} 모양이 깨짐: {value!r}")
    try:
        out = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"배분 상수 {name} 모양이 깨짐: {value!r}")
    if not math.isfinite(out) or out < 0:
        raise ValueError(f"배분 상수 {name}가 음수이거나 유한하지 않음: {value!r}")
    return out


# allocate가 이번 호출에서 만드는 파생 필드. 입력에 이미 있으면
# 이전 호출의 옛 병합·배분 결과이므로 입력 시점에 제거한다.
# 남겨 두면 재사용된 effective_quality_score(옛 병합값)가 현재
# quality_score의 감액을 지우거나, 옛 allocate_blocked_reason이
# 이번에 배분된 종목에 붙어 하류를 속인다(챗지피티 M5).
_DERIVED_FIELDS = (
    "effective_quality_score", "effective_z2", "duplicate_merged",
    "allocate_blocked_reason", "base_risk_units", "risk_units",
    "warning_multiplier", "conviction_multiplier", "cap_pct",
    "base_pct", "weight_cap_pct", "desired_weight_pct",
    "base_weight_pct", "weight_pct", "cash_reserved_pct",
    "budget_used",
)


def _strip_derived(item: dict) -> dict:
    """입력 항목 복사본에서 옛 파생 필드를 제거한다."""
    e = dict(item)
    for field in _DERIVED_FIELDS:
        e.pop(field, None)
    return e


def _blocked_entry(item, reason: str, cap_pct: float,
                   base_pct: float) -> dict:
    """배분에서 격리된 종목의 비중 0 기록. 목록 길이는 유지한다."""
    e = _strip_derived(item) if isinstance(item, dict) \
        else {"stock_code": None}
    warning = normalize_warning(e.get("llm_warning", 0))
    e["llm_warning"] = warning
    try:
        e["base_risk_units"] = round(base_risk_units(e), 3)
        e["risk_units"] = round(risk_units(e), 3)
    except (ValueError, TypeError, AttributeError):
        e["base_risk_units"] = None
        e["risk_units"] = None
    e["warning_multiplier"] = LLM_MULTIPLIER[warning]
    e["conviction_multiplier"] = 1.0
    e["cap_pct"] = cap_pct
    e["base_pct"] = base_pct
    e["weight_cap_pct"] = 0.0
    e["desired_weight_pct"] = 0.0
    e["base_weight_pct"] = 0.0
    e["weight_pct"] = 0.0
    e["cash_reserved_pct"] = 0.0
    e["budget_used"] = 0.0
    e["allocate_blocked_reason"] = reason
    return e


def _norm_band(item) -> str | None:
    """구간 표기 정규화(비교용). 통과 승격이 아니라 신호 인식용이다."""
    band = item.get("band") if isinstance(item, dict) else None
    return band.strip().lower() if isinstance(band, str) else None


def _is_block_decision(item) -> bool:
    """guardrail 차단 결정 표지인지. 표기 변형도 차단으로 읽는다."""
    decision = item.get("decision") if isinstance(item, dict) else None
    return isinstance(decision, str) \
        and decision.strip().upper() == "BLOCK"


def _quality_value(item: dict) -> float | None:
    """병합 비교용 품질값. 결측·깨짐은 None(배수 1 상당으로 환산)."""
    raw = item.get("quality_score")
    if raw is None:
        raw = item.get("candidate_quality_score")
    if isinstance(raw, int) and not isinstance(raw, bool):
        return float(max(0, min(100, raw)))
    try:
        quality = float(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    return quality if math.isfinite(quality) else None



def allocate(items: list[dict], total_budget: float = DEFAULT_BUDGET,
             cap_pct: float = DEFAULT_CAP_PCT,
             risk_cap: float = DEFAULT_RISK_CAP,
             base_pct: float = DEFAULT_BASE_PCT) -> list[dict]:
    """통과 종목에 비중(%) 배분. 상한은 목표가 아니다.

    1) 종목별 희망 비중 = 기본 목표(base_pct) x 확신 배수 /
       기본 위험량. 확신 배수는 품질 점수 근거가 있을 때만
       1보다 커진다(conviction_multiplier). 희망 비중은 비중
       상한(cap_pct)과 종목당 위험량 상한(risk_cap / 기본 위험량)
       중 작은 쪽을 넘지 못한다. 종목이 적어도 상한까지 채우지
       않으며, 희망 비중 합이 100%를 넘을 때만 비례 축소한다.
    2) 각 종목 희망 비중에 경고 배수 역수를 곱한다. 축소분은
       재배분하지 않고 현금으로 유보한다(cash_reserved_pct).
    3) budget_used = 비중 x 위험량 합이 위험 예산 총량을 넘으면
       전체를 비례 축소한다(축소분도 현금).

    경계 방어(2027-01-02 감사): 주문 대상이 아닌 구간·깨진 항목·
    중복 종목은 전체 배분을 죽이지 않고 비중 0으로 격리한다.
    중복은 첫 항목만 배분하고, 같은 종목 항목들의 더 강한 경고·
    grey 구간(변형 표기 포함)·낮은 품질·ML 브레이크·보수적 Z″는
    첫 항목에 합친다(같은 종목에 상한을 두 번 주지 않는다).
    같은 종목에 차단 결정이나 주문 불가 구간 항목이 하나라도
    있으면 그 종목 전체를 격리한다. 음수 상수는 거부한다.
    입력에 이미 있는 파생 필드(effective_* 등 이전 호출 결과)는
    제거하고 다시 계산한다. stock_code 키가 있는데 표기가 깨진
    항목(비문자열·빈 문자열·공백 포함)은 격리하되, 같은 종목
    변형으로 보이는 차단·병합 신호는 정확한 코드 항목에 전파한다.
    키 자체가 없는 계산용 입력은 기존대로 코드 없이 배분한다.
    """
    if not items:
        return []
    total_budget = _constant("total_budget", total_budget)
    cap_pct = _constant("cap_pct", cap_pct)
    risk_cap = _constant("risk_cap", risk_cap)
    base_pct = _constant("base_pct", base_pct)
    results: list[dict | None] = [None] * len(items)
    enriched = []
    positions = []

    def _code_state(item):
        """(상태, 그룹 키). 상태는 missing/valid/invalid.

        stock_code 키 자체가 없는 항목은 기존 계산용 입력이라
        코드 없이 배분한다. 키가 있는데 비문자열(정수 등)·빈
        문자열·공백 포함이면 형식 손상으로 격리한다(챗지피티
        M6/클로드 L1). 다만 공백만 걷어낸 문자열·정수 코드는
        같은 종목의 표기 변형일 수 있어 그룹 키를 돌려준다:
        변형 항목 자체는 비중을 받지 못하지만, 그 차단 신호는
        정확한 코드 carrier를 오염시키고 safe/grey 신호는
        carrier에 병합돼 표기 변형으로 우회되지 않는다.
        빈 문자열·None·bool 등은 정체를 알 수 없어 그룹이 없다.
        """
        if not isinstance(item, dict) or "stock_code" not in item:
            return "missing", None
        code = item["stock_code"]
        if isinstance(code, str) and code \
                and not any(ch.isspace() for ch in code):
            return "valid", code
        if isinstance(code, str) and code.strip():
            return "invalid", code.strip()
        if isinstance(code, bool):
            return "invalid", None
        if isinstance(code, int):
            return "invalid", str(code)
        if isinstance(code, float) and math.isfinite(code) \
                and code.is_integer():
            return "invalid", str(int(code))
        return "invalid", None

    # 같은 종목에 차단 신호(decision=BLOCK, critical/distress/
    # stale/unknown 및 그 변형, 구간 결측·형식 손상)가 하나라도
    # 있으면 그 종목 safe/grey 항목도 함께 격리한다. 하류가
    # allocate 결과를 stock_code dict로 만들면 나중 항목이 이기므로,
    # safe 항목 하나라도 비중을 받으면 차단이 덮일 수 있다.
    # safe/grey 변형("Grey" 등)은 차단 신호가 아니라 병합 신호다:
    # 단독으로는 승격하지 않지만, 같은 종목의 정확한 safe/grey
    # 항목에는 grey·경고·품질·Z″ 신호를 보수적으로 합친다.
    # 종목코드 표기 변형("A "·정수 코드)도 같은 그룹으로 본다.
    poison: dict[str, str] = {}
    for item in items:
        _, code = _code_state(item)
        if code is None or code in poison:
            continue
        if _is_block_decision(item):
            poison[code] = "차단 결정(BLOCK) 항목이 같은 종목에 있음"
        elif _norm_band(item) not in BASE_RISK:
            poison[code] = (f"주문 대상이 아닌 구간 항목이 같은 "
                            f"종목에 있음: {item.get('band')}")
    # 배분 carrier: 종목마다 코드 표기가 정확한 safe/grey 첫
    # 항목 하나만. 코드 변형 항목은 carrier가 될 수 없다.
    carrier: dict[str, int] = {}
    for idx, item in enumerate(items):
        state, code = _code_state(item)
        if state == "valid" and code not in poison \
                and code not in carrier \
                and item.get("band") in BASE_RISK \
                and not _is_block_decision(item):
            carrier[code] = idx
    # 병합 신호: 같은 그룹의 safe/grey(구간·코드 변형 포함) 전부.
    merge_sources: dict[str, list[dict]] = {}
    for item in items:
        _, code = _code_state(item)
        if code is not None and code in carrier \
                and _norm_band(item) in BASE_RISK:
            merge_sources.setdefault(code, []).append(item)

    for idx, item in enumerate(items):
        state, code = _code_state(item)
        if code is not None and code in poison:
            if _is_block_decision(item):
                reason = "차단 결정(BLOCK) 항목"
            elif _norm_band(item) not in BASE_RISK:
                reason = f"주문 대상이 아닌 구간: {item.get('band')}"
            elif state == "invalid":
                reason = f"종목코드 형식 깨짐: {item.get('stock_code')!r}"
            else:
                reason = poison[code]
            results[idx] = _blocked_entry(item, reason, cap_pct, base_pct)
            continue
        if state == "invalid":
            # 코드 변형 항목 자체는 승격하지 않는다. safe/grey
            # 신호는 위에서 carrier에 병합됐고, carrier가 없으면
            # 이 종목은 비중을 받지 못한다.
            results[idx] = _blocked_entry(
                item, f"종목코드 형식 깨짐: {item.get('stock_code')!r}",
                cap_pct, base_pct)
            continue
        if code is not None and code in carrier \
                and carrier[code] != idx \
                and _norm_band(item) in BASE_RISK:
            # 정확한 중복과 safe/grey 변형 중복 모두 carrier에만
            # 배분하고 신호는 carrier에 병합됐다.
            results[idx] = _blocked_entry(
                item, "중복 종목: 첫 항목에만 배분", cap_pct, base_pct)
            continue
        if not isinstance(item, dict) \
                or not isinstance(item.get("band"), str) \
                or item.get("band") not in BASE_RISK \
                or _is_block_decision(item):
            band = item.get("band") if isinstance(item, dict) else None
            reason = ("차단 결정(BLOCK) 항목" if _is_block_decision(item)
                      else f"주문 대상이 아닌 구간: {band}")
            results[idx] = _blocked_entry(item, reason, cap_pct, base_pct)
            continue
        if code is not None and carrier.get(code) != idx:
            results[idx] = _blocked_entry(
                item, "중복 종목: 첫 항목에만 배분", cap_pct, base_pct)
            continue
        e = _strip_derived(item)
        sources = merge_sources.get(code, []) if code else []
        if len(sources) > 1:
            # 중복 항목의 보수 신호를 carrier에 합친다.
            e["llm_warning"] = max(
                normalize_warning(src.get("llm_warning", 0))
                for src in sources)
            merged_band = ("grey" if any(
                _norm_band(src) == "grey" for src in sources)
                else "safe")
            e["band"] = merged_band
            if any(src.get("ml_brake") for src in sources):
                e["ml_brake"] = True
            # 품질 결측은 배수 1(품질 50 상당)이라 그 기준으로
            # 낮은 쪽을 취한다. 원본 quality_score 기록은 덮지
            # 않고 병합 유효값을 따로 남긴다(하류 기록이 원본
            # 품질과 병합 품질을 구분할 수 있게).
            effective = [q if q is not None else 50.0
                         for q in (_quality_value(src)
                                   for src in sources)]
            e["effective_quality_score"] = min(effective)
            # Z″도 보수적으로: 병합 구간 기준으로 기본 위험량이
            # 더 큰 쪽 값을 유지한다. 결측 가산(+1.0)이 있어
            # 단순 min(Z″)이 아니다(결측이 낮은 Z″보다 클 수도,
            # 작을 수도 있다). 동점이면 carrier 값을 유지한다.
            chosen_z2 = e.get("z2")
            chosen_risk = base_risk_units(
                {"band": merged_band, "z2": chosen_z2})
            for src in sources:
                risk = base_risk_units(
                    {"band": merged_band, "z2": src.get("z2")})
                if risk > chosen_risk:
                    chosen_risk = risk
                    chosen_z2 = src.get("z2")
            e["z2"] = chosen_z2
            e["effective_z2"] = chosen_z2
            e["duplicate_merged"] = True
        enriched.append(e)
        positions.append(idx)
    for e in enriched:
        e["llm_warning"] = normalize_warning(e.get("llm_warning", 0))
        e["base_risk_units"] = round(base_risk_units(e), 3)
        e["risk_units"] = round(risk_units(e), 3)
        e["warning_multiplier"] = LLM_MULTIPLIER[e["llm_warning"]]
        if "effective_quality_score" in e:
            e["conviction_multiplier"] = conviction_multiplier(
                {**e, "quality_score": e["effective_quality_score"]})
        else:
            e["conviction_multiplier"] = conviction_multiplier(e)

    caps = [min(cap_pct, risk_cap / e["base_risk_units"]) for e in enriched]
    desired = [min(cap, base_pct * e["conviction_multiplier"]
                   / e["base_risk_units"])
               for e, cap in zip(enriched, caps)]
    total_desired = sum(desired)
    if total_desired > 100.0:
        desired = [d * 100.0 / total_desired for d in desired]
    base_weights = desired

    weights = [bw / e["warning_multiplier"]
               for bw, e in zip(base_weights, enriched)]

    used = [w * e["risk_units"] for w, e in zip(weights, enriched)]
    total_used = sum(used)
    if total_used > total_budget:
        scale = total_budget / total_used
        weights = [w * scale for w in weights]
        used = [u * scale for u in used]

    for pos, e, bw, w, u, cap in zip(positions, enriched, base_weights,
                                     weights, used, caps):
        e["cap_pct"] = cap_pct
        e["base_pct"] = base_pct
        # 반올림이 종목당 상한(cap_pct)을 넘지 않게 자른다.
        # 유효 상한(risk_cap/위험량·경고 반영)보다 최대 0.005%p
        # 넘는 기존 반올림은 테스트에 고정된 동작이라 유지한다.
        e["weight_cap_pct"] = min(
            round(cap / e["warning_multiplier"], 2), cap_pct)
        e["desired_weight_pct"] = min(round(bw, 2), cap_pct)
        e["base_weight_pct"] = min(round(bw, 2), cap_pct)
        e["weight_pct"] = min(round(w, 2), cap_pct)
        e["cash_reserved_pct"] = round(bw - w, 2)
        e["budget_used"] = round(u, 2)
        results[pos] = e
    return results
