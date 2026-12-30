"""단기 층(Market Risk Overlay): 가격 충격과 변동성으로 매수를 미루거나 줄인다.

두 개의 시계 중 빠른 쪽이다. 체력 필터(guardrail, 연 단위 재무)가
"사면 안 되는 종목"을 빼면, 단기 층(일 단위 가격)은 통과 종목 중
"오늘 사면 안 되는 종목"을 미루고, 흔들리는 종목의 비중을 줄인다.

사전 고정 규칙(운영 중 바꾸지 않는다. 바꾸면 과적합이자 비교 불가):
- 가격 충격: 전일 수익률 -7% 이하 또는 +10% 이상, 5일 수익률 -12%
  이하 -> DEFER(당일 매수 연기). 급락은 추가 하락, 급등은 추격 매수
  위험이라 둘 다 하루 쉰다.
- 60일 고점 대비 낙폭 -30% 이하 -> DEFER. 추세가 무너진 종목은
  체력이 좋아도 단기 손실이 크다.
- 변동성 비율(20일/60일) 1.25~1.75 -> 배수 1.5, 1.75 이상 -> 배수
  2.0. 비중에 배수의 역수를 곱하고 축소분은 현금으로 유보한다.
- 주문 상한 = min(기존 상한, 20일 평균 거래대금의 0.1%). 내 주문이
  시장을 흔들지 않게 한다.
- 종가 1000원 미만 연속 10일 이상 -> 제외. 2026년 저가주 상장폐지
  규정 강화에 대응하는 규정 거리 신호다.
- 데이터 조회 실패/부족 -> DEFER(fail-closed). 정보 없음 != 안전.
- 오늘 일봉은 장중 미완성이라 제거하고 전일 완성 일봉까지만 쓴다.
  60일 지표(변동성 60일/비율, 60일 낙폭)는 일봉 61개 미만이면
  계산하지 않는다(None). 짧은 표본으로 60일인 척하지 않는다.

단기 층은 줄이거나 미룰 수만 있다. 차단 종목을 되살리거나 비중을
늘리지 못한다. 지표는 전일 완성 일봉 기준이라 장중 가격에 흔들리지
않고, 같은 입력이면 같은 판정이 나온다.
"""
from __future__ import annotations

import statistics
from datetime import date

# 사전 고정 임계값. 가격 충격/낙폭/변동성 임계값과 배수는
# 데이터 근거가 없는 고정값이다(저가주 1,000원 10일과 거래대금
# 0.1% 상한만 규정·시장충격 근거가 있다). 급락/급등을 같은
# 크기로 보지 않는 비대칭(-7%/+10%)도 측정값이 아니다.
# 민감도 확인: 일봉 이력에 임계값을 ±30% 흔들어 DEFER 비율과
# 연기 다음 날 수익률 분포를 비교한다. 운영 중에는 바꾸지 않는다.
SHOCK_DOWN_1D = -0.07
SHOCK_UP_1D = 0.10
SHOCK_DOWN_5D = -0.12
DRAWDOWN_DEFER = -0.30
VOL_RATIO_MID = 1.25
VOL_RATIO_HIGH = 1.75
VOL_MULTIPLIER_MID = 1.5
VOL_MULTIPLIER_HIGH = 2.0
LIQUIDITY_CAP_RATIO = 0.001  # 20일 평균 거래대금의 0.1%
PENNY_PRICE = 1000
PENNY_STREAK_EXCLUDE = 10
MIN_BARS = 21  # 20일 지표 계산 최소 일봉 수
MIN_BARS_60D = 61  # 60일 지표는 수익률 60개가 필요해 일봉 61개부터


def _num(value) -> float | None:
    """키움 숫자 문자열 방어 파싱. 부호(하락 음수 표기)는 호출 쪽에서 처리."""
    if value is None:
        return None
    try:
        return float(str(value).replace(",", "").replace("+", "").strip())
    except (TypeError, ValueError):
        return None


def parse_bars(rows: list[dict]) -> list[dict]:
    """ka10081 응답 행들을 날짜 오름차순 정규화 일봉으로 바꾼다.

    필드명이 환경마다 다를 수 있어 후보 키를 순서대로 시도한다.
    종가가 없거나 0 이하인 행은 버린다.
    """
    bars = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        date = str(row.get("dt") or row.get("date") or row.get("stck_bsop_date")
                   or "").strip()
        close = _num(row.get("cur_prc", row.get("close",
                       row.get("stck_clpr"))))
        if close is None or close == 0:
            continue
        close = abs(close)  # 키움은 하락 시 음수 표기
        volume = _num(row.get("trde_qty", row.get("volume",
                        row.get("acml_vol")))) or 0.0
        # ka10081 trde_prica 단위는 백만원이다(실응답 확인 2026-12-30).
        # 원 단위로 바꾸지 않으면 유동성 상한/하한이 100만분의 1로
        # 계산된다. trading_value/acml_tr_pbmn은 원 단위로 본다.
        if row.get("trde_prica") is not None:
            value = _num(row.get("trde_prica"))
            value = value * 1_000_000 if value is not None else None
        else:
            value = _num(row.get("trading_value",
                           row.get("acml_tr_pbmn")))
        if value is None:
            value = close * abs(volume)
        bars.append({"date": date, "close": close,
                     "volume": abs(volume), "trading_value": abs(value)})
    bars.sort(key=lambda b: b["date"])
    # 같은 날짜 중복은 마지막 것만
    deduped = []
    for b in bars:
        if deduped and deduped[-1]["date"] == b["date"] and b["date"]:
            deduped[-1] = b
        else:
            deduped.append(b)
    return deduped


def _returns(closes: list[float]) -> list[float]:
    return [closes[i] / closes[i - 1] - 1
            for i in range(1, len(closes)) if closes[i - 1] > 0]


def _volatility(returns: list[float]) -> float | None:
    if len(returns) < 2:
        return None
    return statistics.pstdev(returns)


def indicators(bars: list[dict]) -> dict:
    """전일 완성 일봉 기준 단기 지표. bars는 날짜 오름차순."""
    closes = [b["close"] for b in bars]
    rets = _returns(closes)
    vol20 = _volatility(rets[-20:])
    enough_60d = len(bars) >= MIN_BARS_60D
    vol60 = _volatility(rets[-60:]) if enough_60d else None
    high60 = max(closes[-60:]) if enough_60d else None
    streak = 0
    for c in reversed(closes):
        if c < PENNY_PRICE:
            streak += 1
        else:
            break
    avg_value20 = (sum(b["trading_value"] for b in bars[-20:]) / 20
                   if len(bars) >= 20 else None)
    return {
        "bars": len(bars),
        "last_date": bars[-1]["date"] if bars else None,
        "last_close": closes[-1] if closes else None,
        "return_1d_pct": round((closes[-1] / closes[-2] - 1) * 100, 2)
                         if len(closes) >= 2 else None,
        "return_5d_pct": round((closes[-1] / closes[-6] - 1) * 100, 2)
                         if len(closes) >= 6 else None,
        "volatility_20d_pct": round(vol20 * 100, 2) if vol20 is not None else None,
        "volatility_60d_pct": round(vol60 * 100, 2) if vol60 is not None else None,
        "volatility_ratio": round(vol20 / vol60, 3)
                            if vol20 is not None and vol60 else None,
        "avg_trading_value_20d_krw": int(avg_value20)
                                     if avg_value20 is not None else None,
        "drawdown_60d_pct": round((closes[-1] / high60 - 1) * 100, 2)
                            if high60 else None,
        "below_1000_streak_days": streak,
    }


def _bar_date_key(value) -> str:
    return str(value or "").replace("-", "")[:8]


def drop_today_bar(bars: list[dict] | None,
                   today: date | None = None) -> list[dict]:
    """오늘(미완성) 일봉과 미래 날짜 일봉을 제거한다."""
    today_key = (today or date.today()).strftime("%Y%m%d")
    return [b for b in (bars or [])
            if _bar_date_key(b.get("date")) < today_key
            or not _bar_date_key(b.get("date"))]


def evaluate(bars: list[dict] | None, error: str | None = None,
             today: date | None = None) -> dict:
    """단기 판정. decision: PASS / DEFER / EXCLUDE.

    multiplier는 비중에 역수를 곱하는 익스포저 통제 계수(1.0 이상만).
    order_cap_krw는 유동성 상한(None이면 기존 상한만 적용).
    오늘 미완성 일봉은 제거하고 전일 완성 일봉까지만 본다.
    """
    bars = drop_today_bar(bars, today=today)
    if error or not bars or len(bars) < MIN_BARS:
        reason = error or f"일봉 부족({len(bars) if bars else 0}개)"
        return {"decision": "DEFER", "multiplier": 1.0,
                "order_cap_krw": None, "indicators": None,
                "reasons": [f"데이터 조회 실패로 연기(fail-closed): {reason}"]}
    ind = indicators(bars)
    reasons: list[str] = []
    decision = "PASS"
    multiplier = 1.0

    if ind["below_1000_streak_days"] >= PENNY_STREAK_EXCLUDE:
        decision = "EXCLUDE"
        reasons.append(
            f"종가 1000원 미만 {ind['below_1000_streak_days']}일 연속 "
            f"(규정 거리)")

    r1 = ind["return_1d_pct"] / 100 if ind["return_1d_pct"] is not None else None
    r5 = ind["return_5d_pct"] / 100 if ind["return_5d_pct"] is not None else None
    if decision == "PASS":
        if r1 is not None and r1 <= SHOCK_DOWN_1D:
            decision = "DEFER"
            reasons.append(f"전일 {ind['return_1d_pct']}% 급락 충격")
        elif r1 is not None and r1 >= SHOCK_UP_1D:
            decision = "DEFER"
            reasons.append(f"전일 {ind['return_1d_pct']}% 급등, 추격 매수 방지")
        elif r5 is not None and r5 <= SHOCK_DOWN_5D:
            decision = "DEFER"
            reasons.append(f"5일 {ind['return_5d_pct']}% 하락 충격")
        elif (ind["drawdown_60d_pct"] is not None
              and ind["drawdown_60d_pct"] / 100 <= DRAWDOWN_DEFER):
            decision = "DEFER"
            reasons.append(f"60일 고점 대비 {ind['drawdown_60d_pct']}% 낙폭")

    ratio = ind["volatility_ratio"]
    if ratio is not None:
        if ratio >= VOL_RATIO_HIGH:
            multiplier = VOL_MULTIPLIER_HIGH
            reasons.append(f"변동성 비율 {ratio}배, 비중 절반")
        elif ratio >= VOL_RATIO_MID:
            multiplier = VOL_MULTIPLIER_MID
            reasons.append(f"변동성 비율 {ratio}배, 비중 축소")

    cap = None
    if ind["avg_trading_value_20d_krw"]:
        cap = int(ind["avg_trading_value_20d_krw"] * LIQUIDITY_CAP_RATIO)
    if not reasons:
        reasons.append("단기 이상 없음")
    return {"decision": decision, "multiplier": multiplier,
            "order_cap_krw": cap, "indicators": ind, "reasons": reasons}


def check_short_term(client, codes: list[str]) -> dict[str, dict]:
    """종목별 일봉 조회 + 단기 판정. 조회 실패 종목은 DEFER로 남긴다."""
    results = {}
    for code in codes:
        try:
            bars = client.daily_bars(code)
            results[code] = evaluate(bars, today=date.today())
        except Exception as e:  # 한 종목 실패가 전체 판단을 막으면 안 된다
            results[code] = evaluate(None, error=str(e))
    return results


def apply_short_term(weight_pct: float, amount_krw: int,
                     verdict: dict | None) -> tuple[float, int]:
    """비중/금액에 단기 층 적용. 줄이거나 0으로 만들 수만 있다."""
    if not verdict:
        return weight_pct, amount_krw
    if verdict["decision"] in ("DEFER", "EXCLUDE"):
        return 0.0, 0
    multiplier = max(1.0, float(verdict.get("multiplier") or 1.0))
    new_weight = round(weight_pct / multiplier, 2)
    new_amount = int(amount_krw / multiplier)
    cap = verdict.get("order_cap_krw")
    if cap is not None:
        new_amount = min(new_amount, int(cap))
    return new_weight, max(0, new_amount)
