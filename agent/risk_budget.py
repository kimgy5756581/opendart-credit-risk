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
종목별 비중 상한은 최대 보유 20종목 자리 기준 5%다. 하루
신규 2종목씩 천천히 채우는 구조라 첫날부터 큰 비중을 싣지 않는다.
"""
from __future__ import annotations

from config import BASE_RISK_BUDGET, MAX_HOLDINGS, SEAT_PCT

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
DEFAULT_CAP_PCT = SEAT_PCT  # 5%
# 종목당 위험량 상한(budget_used 단위). 비중 상한과 맞춰야 한다.
# 예전 20.0은 비중 상한보다 훨씬 커서 safe(위험량 1)와
# grey(위험량 2 이상)가 둘 다 비중 상한에 걸려 같은 비중을 받았다.
# risk_cap = cap_pct로 두면 safe 상한 5%, grey 상한 약 2.5%로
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
    try:
        level = int(float(value)) if isinstance(value, str) else int(value)
    except (TypeError, ValueError):
        return 0
    return max(0, min(2, level))


def base_risk_units(item: dict) -> float:
    """경고를 뺀 기본 위험량. 구간 기본값 + Z″가 낮을수록 가산."""
    band = item.get("band")
    if band not in BASE_RISK:
        raise ValueError(f"주문 대상이 아닌 구간: {band}")
    risk = BASE_RISK[band]
    z2 = item.get("z2")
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


def allocate(items: list[dict], total_budget: float = DEFAULT_BUDGET,
             cap_pct: float = DEFAULT_CAP_PCT,
             risk_cap: float = DEFAULT_RISK_CAP) -> list[dict]:
    """통과 종목에 비중(%) 배분.

    1) 경고 없는 기본 위험량 역수로 기본 비중을 나눈다. 종목별 상한은
       비중 상한(cap_pct)과 종목당 위험량 상한(risk_cap / 기본 위험량)
       중 작은 쪽이다. 상한 초과분은 나머지에 재배분하고, 종목이 적으면
       현금으로 남는다.
    2) 각 종목 기본 비중에 경고 배수 역수를 곱한다. 축소분은
       재배분하지 않고 현금으로 유보한다(cash_reserved_pct). 경고받은
       종목만 비중이 줄고 다른 종목은 영향받지 않는다.
    3) budget_used = 비중 x 위험량 합이 위험 예산 총량을 넘으면
       전체를 비례 축소한다(축소분도 현금).
    """
    if not items:
        return []
    enriched = []
    for item in items:
        e = dict(item)
        e["llm_warning"] = normalize_warning(item.get("llm_warning", 0))
        e["base_risk_units"] = round(base_risk_units(item), 3)
        e["risk_units"] = round(risk_units(item), 3)
        e["warning_multiplier"] = LLM_MULTIPLIER[e["llm_warning"]]
        enriched.append(e)

    # 1) 기본 비중: 기본 위험량 역수 가중 + 종목별 상한 반복 재배분
    #    상한 = min(비중 상한, 종목당 위험량 상한 / 기본 위험량)
    caps = [min(cap_pct, risk_cap / e["base_risk_units"]) for e in enriched]
    base_weights = [0.0] * len(enriched)
    remaining = 100.0
    active = list(range(len(enriched)))
    while active and remaining > 1e-9:
        inv = {i: 1.0 / enriched[i]["base_risk_units"] for i in active}
        total_inv = sum(inv.values())
        capped = []
        for i in active:
            share = remaining * inv[i] / total_inv
            if share >= caps[i]:
                base_weights[i] = caps[i]
                capped.append(i)
        if not capped:
            for i in active:
                base_weights[i] = remaining * inv[i] / total_inv
            break
        for i in capped:
            remaining -= caps[i]
            active.remove(i)

    # 2) 경고 배수 역수 적용, 축소분은 현금 유보(재배분 없음)
    weights = [bw / e["warning_multiplier"]
               for bw, e in zip(base_weights, enriched)]

    # 3) 위험 예산 총량 검사
    used = [w * e["risk_units"] for w, e in zip(weights, enriched)]
    total_used = sum(used)
    if total_used > total_budget:
        scale = total_budget / total_used
        weights = [w * scale for w in weights]
        used = [u * scale for u in used]

    for e, bw, w, u, cap in zip(enriched, base_weights, weights, used, caps):
        e["weight_cap_pct"] = round(cap / e["warning_multiplier"], 2)
        e["base_weight_pct"] = round(bw, 2)
        e["weight_pct"] = round(w, 2)
        e["cash_reserved_pct"] = round(bw - w, 2)
        e["budget_used"] = round(u, 2)
    return enriched
