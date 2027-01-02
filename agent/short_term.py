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

import math
import re
from decimal import Decimal
import statistics
from datetime import date, datetime, timedelta, timezone

KST = timezone(timedelta(hours=9))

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
# 마지막 완성 일봉이 이보다 오래됐으면(달력일) 오래된 가격으로
# 판단하지 않고 연기한다. 연휴+주말 겹침(최장 약 10일)은 통과하고
# 거래정지·조회 누락으로 멈춘 종목은 걸리는 값이다. 마지막 두 봉
# 사이 간격도 같게 본다(정지 후 재개 첫날의 "전일 수익률"은 실제로는
# 정지 기간 전체 변동이라 하루 충격으로 읽으면 안 된다).
MAX_BAR_AGE_DAYS = 14


_NUM_RE = re.compile(r"^[+-]?(\d{1,3}(,\d{3})+|\d+)(\.\d+)?$")


def _num(value) -> float | None:
    """키움 숫자 문자열 방어 파싱. 부호(하락 음수 표기)는 호출 쪽에서 처리.

    NaN/Infinity 문자열과 "1+2" 같은 깨진 값은 숫자로 받지 않는다.
    NaN 종가가 통과하면 지표 계산이 크래시하거나 비교가 전부
    거짓이 돼 PASS로 샌다.
    """
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    if not _NUM_RE.match(text):
        return None
    try:
        out = float(text.replace(",", ""))
    except ValueError:
        return None
    return out if math.isfinite(out) else None


def _parse_bar_date(value) -> date | None:
    """일봉 날짜를 date로. 형식이 다르거나 없는 날짜(2월 30일)는 None."""
    text = str(value or "").strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        text = text.replace("-", "")
    if not re.fullmatch(r"\d{8}", text):
        return None
    key = text
    try:
        return datetime.strptime(key, "%Y%m%d").date()
    except ValueError:
        return None


class BarList(list):
    """일봉 목록 + 파싱에서 버린 깨진 행의 날짜들.

    깨진 행을 조용히 버리면 급락일이 사라져 PASS가 된다(클로드·
    챗지피티 검수 H1). 버린 행의 날짜를 목록에 붙여 evaluate가
    판정 대상 기간의 손상을 DEFER로 드러내게 한다. 날짜를 모르는
    행은 None으로 남긴다. 목록을 복사하면 이 정보는 사라지므로
    복사본 판정에는 이 보장이 없다.
    """

    def __init__(self, bars=(), invalid_dates=()):
        super().__init__(bars)
        self.invalid_dates = list(invalid_dates)


def parse_bars(rows: list[dict]) -> BarList:
    """ka10081 응답 행들을 날짜 오름차순 정규화 일봉으로 바꾼다.

    필드명이 환경마다 다를 수 있어 후보 키를 순서대로 시도한다.
    깨진 행은 버리되 날짜를 BarList.invalid_dates에 남긴다.
    """
    bars = []
    invalid_dates = []
    for row in rows or []:
        if not isinstance(row, dict):
            invalid_dates.append(None)
            continue
        if all(v is None or str(v).strip() == "" for v in row.values()):
            continue  # 빈 패딩 행

        bar_date = _parse_bar_date(
            row.get("dt") or row.get("date") or row.get("stck_bsop_date"))
        if bar_date is None:
            invalid_dates.append(None)
            continue
        close = _num(row.get("cur_prc", row.get("close",
                       row.get("stck_clpr"))))
        if close is None or close == 0:
            invalid_dates.append(bar_date)
            continue
        close = abs(close)  # 키움은 하락 시 음수 표기
        volume_keys = ("trde_qty", "volume", "acml_vol")
        raw_volume = next((row[k] for k in volume_keys if k in row), None)
        volume = _num(raw_volume)
        if volume is None:
            if any(k in row for k in volume_keys):
                # 필드가 있는데 null/깨진 값이면 손상이다.
                invalid_dates.append(bar_date)
                continue
            volume = 0.0
        # ka10081 trde_prica 단위는 백만원이다(실응답 확인 2026-12-30).
        # 원 단위로 바꾸지 않으면 유동성 상한/하한이 100만분의 1로
        # 계산된다. trading_value/acml_tr_pbmn은 원 단위로 본다.
        value_keys = ("trde_prica", "trading_value", "acml_tr_pbmn")
        if "trde_prica" in row:
            parsed = _num(row.get("trde_prica"))
            value = parsed * 1_000_000 if parsed is not None else None
        else:
            value = _num(next((row[k] for k in value_keys[1:]
                               if k in row), None))
        if value is None:
            if any(k in row for k in value_keys):
                # 거래대금 필드가 있는데 깨졌으면 추정으로 메우지 않는다.
                invalid_dates.append(bar_date)
                continue
            value = close * abs(volume)
        bars.append({"date": bar_date.strftime("%Y%m%d"), "close": close,
                     "volume": abs(volume), "trading_value": abs(value)})
    bars.sort(key=lambda b: b["date"])
    # 같은 날짜 중복: 동일하면 하나로, 상충하면 손상으로 기록한다.
    # 마지막 값으로 덮으면 급락 봉이 정상 봉에 가려진다.
    deduped = []
    for b in bars:
        if deduped and deduped[-1]["date"] == b["date"]:
            prev = deduped[-1]
            if (prev["close"] != b["close"]
                    or prev["trading_value"] != b["trading_value"]):
                invalid_dates.append(_parse_bar_date(b["date"]))
            deduped[-1] = b
        else:
            deduped.append(b)
    return BarList(deduped, invalid_dates)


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
    if avg_value20 is not None and not math.isfinite(avg_value20):
        avg_value20 = None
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


def _today_kst() -> date:
    return datetime.now(KST).date()


def drop_today_bar(bars: list[dict] | None,
                   today: date | None = None) -> list[dict]:
    """오늘(미완성)·미래·날짜 불명 일봉을 제거한다."""
    today = today or _today_kst()
    kept = []
    for b in bars or []:
        if not isinstance(b, dict):
            continue
        bar_date = _parse_bar_date(b.get("date"))
        if bar_date is not None and bar_date < today:
            kept.append(b)
    return kept


def _sanitize_bars(bars) -> tuple[list[dict], int]:
    """판정 입력 정규화: 날짜 오름차순·중복 마지막 것만.

    종가가 유한한 양수가 아니거나 거래대금이 깨진 봉은 세어서
    돌려준다. 호출부는 깨진 봉이 있으면 DEFER로 드러낸다.
    깨진 봉을 조용히 버리면 그날의 급락이 사라져 PASS가 될 수 있다.
    """
    clean, invalid = [], 0
    for b in bars or []:
        if not isinstance(b, dict):
            invalid += 1
            continue
        bar_date = _parse_bar_date(b.get("date"))
        close = b.get("close")
        value = b.get("trading_value")
        if (bar_date is None or isinstance(close, bool)
                or not isinstance(close, (int, float))
                or not math.isfinite(close) or close <= 0
                or isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value) or value < 0):
            invalid += 1
            continue
        clean.append({"date": bar_date.strftime("%Y%m%d"),
                      "close": float(close),
                      "volume": b.get("volume", 0.0),
                      "trading_value": float(value)})
    clean.sort(key=lambda b: b["date"])
    deduped = []
    for b in clean:
        if deduped and deduped[-1]["date"] == b["date"]:
            prev = deduped[-1]
            if (prev["close"] != b["close"]
                    or prev["trading_value"] != b["trading_value"]):
                invalid += 1
            deduped[-1] = b
        else:
            deduped.append(b)
    return deduped, invalid


CALENDAR_CODE = "069500"  # KODEX 200. 일봉 날짜가 거래일 달력이다.


def fetch_calendar(client, today: date) -> list[str] | None:
    """기준 종목 일봉 날짜로 거래일 달력을 만든다. 실패하면 None.

    달력이 없으면 14일 신선도 규칙만으로 판정한다(주장 한계).
    달력 조회 실패로 전 종목을 막지는 않는다. 기준 종목 조회가
    실응답에서 되는지는 아직 확인되지 않았다.
    """
    try:
        bars = client.daily_bars(CALENDAR_CODE)
    except Exception:
        return None
    days = sorted({b["date"] for b in bars or []
                   if isinstance(b, dict)
                   and _parse_bar_date(b.get("date")) is not None
                   and _parse_bar_date(b.get("date")) < today})
    if len(days) < MIN_BARS:
        return None
    # 달력 손상도 종목과 같은 창 제한을 적용한다. 창 밖 옛 행
    # 하나로 달력 보호가 영구히 꺼지면 안 된다.
    start = (_parse_bar_date(days[-MIN_BARS_60D])
             if len(days) >= MIN_BARS_60D else None)
    if any(d is None or (d < today and (start is None or d >= start))
           for d in getattr(bars, "invalid_dates", [])):
        return None
    last = _parse_bar_date(days[-1])
    if (today - last).days > MAX_BAR_AGE_DAYS:
        return None
    return days


def _evaluate(bars: list[dict] | None, error: str | None = None,
             today: date | None = None,
             calendar: list[str] | None = None) -> dict:
    """단기 판정. decision: PASS / DEFER / EXCLUDE.

    multiplier는 비중에 역수를 곱하는 익스포저 통제 계수(1.0 이상만).
    order_cap_krw는 유동성 상한(None이면 기존 상한만 적용).
    오늘 미완성 일봉은 제거하고 전일 완성 일봉까지만 본다.
    calendar(거래일 날짜 목록)가 있으면 창 안 누락 거래일과 마지막
    봉 날짜를 대조한다.
    """
    # 실행일이 미래로 잘못 넘어와도 오늘 미완성 봉을 완성으로 보지 않는다.
    today = min(today or _today_kst(), _today_kst())
    # 오늘·미래 봉만 먼저 뺀다. 날짜 불명 봉은 빼지 않고 아래
    # 정규화에서 깨진 봉으로 세어 DEFER로 드러낸다.
    past = []
    for b in bars or []:
        bar_date = _parse_bar_date(b.get("date")) if isinstance(b, dict) \
            else None
        if bar_date is not None and bar_date >= today:
            continue
        past.append(b)
    raw_invalid_dates = getattr(bars, "invalid_dates", [])
    bars, invalid = _sanitize_bars(past)
    # 손상은 판정 창(최근 61봉) 안의 것만 센다. 창 밖 옛 행 하나로
    # 영구 DEFER가 되면 안 된다. 날짜 불명 손상은 항상 센다.
    window_start = (_parse_bar_date(bars[-MIN_BARS_60D]["date"])
                    if len(bars) >= MIN_BARS_60D else None)
    invalid += sum(
        1 for d in raw_invalid_dates
        if d is None or (d < today
                         and (window_start is None or d >= window_start)))
    if error or invalid or not bars or len(bars) < MIN_BARS:
        reason = error or (f"깨진 일봉 {invalid}개" if invalid
                           else f"일봉 부족({len(bars)}개)")
        return {"decision": "DEFER", "multiplier": 1.0,
                "order_cap_krw": None, "indicators": None,
                "reasons": [f"데이터 조회 실패로 연기(fail-closed): {reason}"]}
    last_date = _parse_bar_date(bars[-1]["date"])
    age = (today - last_date).days
    # 마지막 두 봉만이 아니라 판정 창 전체의 간격을 본다. 장기
    # 정지 후 재개 2일째부터는 정지 점프가 창 안에 남은 채
    # 마지막 간격만 정상으로 보인다.
    window = bars[-MIN_BARS_60D:]
    max_gap = max((_parse_bar_date(window[i]["date"])
                   - _parse_bar_date(window[i - 1]["date"])).days
                  for i in range(1, len(window)))
    if age > MAX_BAR_AGE_DAYS or max_gap > MAX_BAR_AGE_DAYS:
        return {"decision": "DEFER", "multiplier": 1.0,
                "order_cap_krw": None, "indicators": indicators(bars),
                "reasons": [f"일봉이 오래돼 연기(fail-closed): 마지막 봉 "
                            f"{bars[-1]['date']}({age}일 전, 창 안 최대 "
                            f"{max_gap}일 간격)"]}
    if bars[-1]["trading_value"] == 0:
        # 정지일이 거래량 0 봉으로 채워져 오면 날짜 검사가 무력하다.
        # 전일 거래가 없었던 종목은 오늘 사지 않는다.
        return {"decision": "DEFER", "multiplier": 1.0,
                "order_cap_krw": None, "indicators": indicators(bars),
                "reasons": ["전일 거래대금 0으로 연기(fail-closed): "
                            f"마지막 봉 {bars[-1]['date']}"]}
    if calendar:
        have = {b["date"] for b in bars}
        cal_window = [d for d in calendar[-MIN_BARS_60D:]
                      if d >= bars[0]["date"]]
        missing = [d for d in cal_window if d not in have]
        if missing or bars[-1]["date"] != calendar[-1]:
            return {"decision": "DEFER", "multiplier": 1.0,
                    "order_cap_krw": None, "indicators": indicators(bars),
                    "reasons": [f"거래일 누락으로 연기(fail-closed): "
                                f"누락 {len(missing)}일"
                                f"({missing[:3]}), 마지막 봉 "
                                f"{bars[-1]['date']} 대 시장 "
                                f"{calendar[-1]}"]}
    ind = indicators(bars)
    reasons: list[str] = []
    decision = "PASS"
    multiplier = 1.0

    if ind["below_1000_streak_days"] >= PENNY_STREAK_EXCLUDE:
        decision = "EXCLUDE"
        reasons.append(
            f"종가 1000원 미만 {ind['below_1000_streak_days']}일 연속 "
            f"(규정 거리)")

    # 판정은 반올림 전 원값으로 한다. 표시용 반올림값(-6.996% ->
    # -7.0%)으로 판정하면 임계값에 못 미친 종목이 연기된다.
    closes = [b["close"] for b in bars]
    # 경계 비교는 Decimal로 한다. float로는 정확히 -7%인
    # 9300/10000-1이 -0.06999...가 돼 임계값을 빠져나간다.
    dec = [Decimal(repr(c)) for c in closes]
    if decision == "PASS":
        if dec[-1] <= dec[-2] * (1 + Decimal(str(SHOCK_DOWN_1D))):
            decision = "DEFER"
            reasons.append(f"전일 {ind['return_1d_pct']}% 급락 충격")
        elif dec[-1] >= dec[-2] * (1 + Decimal(str(SHOCK_UP_1D))):
            decision = "DEFER"
            reasons.append(f"전일 {ind['return_1d_pct']}% 급등, 추격 매수 방지")
        elif dec[-1] <= dec[-6] * (1 + Decimal(str(SHOCK_DOWN_5D))):
            decision = "DEFER"
            reasons.append(f"5일 {ind['return_5d_pct']}% 하락 충격")
        elif (len(bars) >= MIN_BARS_60D
              and dec[-1] <= max(dec[-60:]) * (1 + Decimal(str(DRAWDOWN_DEFER)))):
            decision = "DEFER"
            reasons.append(f"60일 고점 대비 {ind['drawdown_60d_pct']}% 낙폭")

    rets = _returns(closes)
    vol20 = _volatility(rets[-20:])
    vol60 = _volatility(rets[-60:]) if len(bars) >= MIN_BARS_60D else None
    ratio = vol20 / vol60 if vol20 is not None and vol60 else None
    if ratio is not None:
        if ratio >= VOL_RATIO_HIGH:
            multiplier = VOL_MULTIPLIER_HIGH
            reasons.append(f"변동성 비율 {ind['volatility_ratio']}배, 비중 절반")
        elif ratio >= VOL_RATIO_MID:
            multiplier = VOL_MULTIPLIER_MID
            reasons.append(f"변동성 비율 {ind['volatility_ratio']}배, 비중 축소")

    # 평균 거래대금이 0이면 상한도 0이다. None(상한 없음)으로
    # 두면 거래가 없는 종목에 유동성 상한이 사라진다.
    if ind["avg_trading_value_20d_krw"] is None:
        return {"decision": "DEFER", "multiplier": 1.0,
                "order_cap_krw": None, "indicators": ind,
                "reasons": ["평균 거래대금을 계산할 수 없어 연기"
                            "(fail-closed)"]}
    cap = int(ind["avg_trading_value_20d_krw"] * LIQUIDITY_CAP_RATIO)
    if not reasons:
        reasons.append("단기 이상 없음")
    return {"decision": decision, "multiplier": multiplier,
            "order_cap_krw": cap, "indicators": ind, "reasons": reasons}


def check_short_term(client, codes: list[str],
                     today: date | None = None) -> dict[str, dict]:
    """종목별 일봉 조회 + 단기 판정. 조회 실패 종목은 DEFER로 남긴다.

    today는 실행일(KST)이다. 호출부가 run_date를 넘기면 재실행·
    재생에서도 같은 판정이 나온다.
    """
    today = min(today or _today_kst(), _today_kst())
    codes = list(dict.fromkeys(codes or []))
    calendar = fetch_calendar(client, today) if codes else None
    results = {}
    for code in codes:
        try:
            bars = client.daily_bars(code)
            results[code] = evaluate(bars, today=today, calendar=calendar)
        except Exception as e:  # 한 종목 실패가 전체 판단을 막으면 안 된다
            results[code] = evaluate(None, error=str(e), today=today)
    return results


def apply_short_term(weight_pct: float, amount_krw: int,
                     verdict: dict | None) -> tuple[float, int]:
    """비중/금액에 단기 층 적용. 줄이거나 0으로 만들 수만 있다.

    verdict가 None이면 단기 층을 보지 않은 계획 모드라 그대로 둔다.
    판정이 있는데 깨졌으면(모르는 decision, NaN 배수·상한) 0으로
    막는다. 깨진 판정을 PASS로 읽으면 단기 층이 사라진다.
    """
    if verdict is None:
        return weight_pct, amount_krw
    if not isinstance(verdict, dict):
        return 0.0, 0
    decision = verdict.get("decision")
    if decision in ("DEFER", "EXCLUDE"):
        return 0.0, 0
    if decision != "PASS":
        return 0.0, 0
    if (isinstance(weight_pct, bool) or isinstance(amount_krw, bool)
            or not isinstance(weight_pct, (int, float))
            or not isinstance(amount_krw, (int, float))
            or not math.isfinite(weight_pct)
            or not math.isfinite(amount_krw)
            or weight_pct < 0 or amount_krw < 0):
        return 0.0, 0
    if "multiplier" not in verdict or "order_cap_krw" not in verdict:
        # evaluate가 만든 PASS에는 두 키가 모두 있다. 없는 판정은
        # 불완전한 주입이라 막는다.
        return 0.0, 0
    multiplier = verdict.get("multiplier")
    if (isinstance(multiplier, bool)
            or not isinstance(multiplier, (int, float))
            or not math.isfinite(multiplier)):
        return 0.0, 0
    if multiplier < 1.0:
        # 배수가 1 미만인 판정은 깨진 판정이다. 1로 올려 통과시키지 않는다.
        return 0.0, 0
    multiplier = float(multiplier)
    new_weight = min(weight_pct,
                     math.floor(round(weight_pct / multiplier * 100, 6)) / 100)
    new_amount = int(amount_krw / multiplier)
    cap = verdict.get("order_cap_krw")
    if cap is not None:
        if (isinstance(cap, bool) or not isinstance(cap, (int, float))
                or not math.isfinite(cap) or cap < 0):
            return 0.0, 0
        if int(cap) < new_amount:
            # 상한이 금액을 줄이면 비중도 같은 비율로 줄인다.
            # 비중만 남으면 비중 기준 수량 계산이 상한을 우회한다.
            if new_amount > 0:
                new_weight = min(new_weight, math.floor(round(
                    new_weight * int(cap) / new_amount * 100, 6)) / 100)
            new_amount = int(cap)
    return new_weight, max(0, new_amount)


def evaluate(bars: list[dict] | None, error: str | None = None,
             today: date | None = None,
             calendar: list[str] | None = None) -> dict:
    """단기 판정. calendar_checked로 달력 대조 여부를 기록한다.

    달력 없이 통과한 PASS와 달력을 대조한 PASS를 로그에서
    구분할 수 있어야 폴백이 측정 가능하다.
    """
    verdict = _evaluate(bars, error=error, today=today, calendar=calendar)
    verdict["calendar_checked"] = bool(calendar)
    return verdict
