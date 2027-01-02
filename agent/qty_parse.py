"""수량 문자열 엄격 파싱 공용 모듈.

daily_run(보유 검증)과 kiwoom_client(kt00018 원본 파싱)가 같은
규칙을 써야 한다. kiwoom_client가 daily_run을 import하면
daily_run이 kiwoom_client를 import하는 것과 순환이 되므로
(챗지피티 최종 재검수 H8), 규칙을 이 모듈 하나로 분리한다.
원본 수량이 손상됐는데 조용히 사라지면 보유를 모르는 채 계획
매수만 진행되거나 긴급 매도가 누락되므로, 깨진 값은 정상
수량으로 만들지 않는다.
"""
from __future__ import annotations

import math
import re
from decimal import Decimal, InvalidOperation

# 보유 수량 문자열 문법(챗지피티 검수 N3): 쉼표 없는 정수 또는
# 올바른 천단위 쉼표(앞 1~3자리 뒤 3자리씩)만 받고, 소수·지수
# 형식은 Decimal로 정확히 정수일 때만 받는다. float로 파싱하면
# "1,0"이 쉼표 제거로 10이 되고, "1.000...01"은 1.0으로 반올림
# 되며, "0.0001e-400"은 0.0으로 언더플로해 0주 건너뜀이 된다.
# 0주 건너뜀은 정확히 0인 값에만 허용한다.
# 숫자는 ASCII [0-9]만 받는다: 정규식 \d는 아랍·전각 숫자도
# 통과시켜 Decimal/int가 그대로 수량으로 만들었다(2027-01-02
# 경계 감사). 앞뒤 공백도 ASCII 공백만 벗긴다(NBSP 등은 깨짐).
_QTY_TEXT_RE = re.compile(
    r"^[+-]?(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?$")
QTY_MAX = 10 ** 15


def parse_holding_qty(raw) -> int:
    """보유 수량을 정확한 정수로 파싱한다. 실패하면 ValueError.

    음수·0도 파싱 자체는 성공한다: 0주 건너뜀과 음수 차단은
    호출자 정책이다(daily_run._validate_holdings,
    kiwoom_client.holdings_detail 모두 정확히 0만 건너뛰고
    음수는 조회 실패로 막는다).
    """
    if isinstance(raw, bool):
        raise ValueError(f"bool 수량: {raw!r}")
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, float):
        if not math.isfinite(raw) or not raw.is_integer():
            raise ValueError(f"정수가 아닌 수량: {raw!r}")
        value = int(raw)
    elif isinstance(raw, Decimal):
        if not raw.is_finite() or raw != raw.to_integral_value():
            raise ValueError(f"정수가 아닌 수량: {raw!r}")
        if raw and raw.adjusted() > 15:
            raise ValueError(f"수량이 너무 큼: {raw!r}")
        value = int(raw)
    elif isinstance(raw, str):
        text = raw.strip(" \t\r\n")
        if len(text) > 64 or not _QTY_TEXT_RE.match(text):
            raise ValueError(f"수량 문자열 형식 오류: {raw!r}")
        try:
            parsed = Decimal(text.replace(",", ""))
        except (InvalidOperation, ValueError, OverflowError):
            raise ValueError(f"수량 문자열 파싱 실패: {raw!r}")
        if parsed and parsed.adjusted() > 15:
            raise ValueError(f"수량이 너무 큼: {raw!r}")
        if parsed != parsed.to_integral_value():
            raise ValueError(f"정수가 아닌 수량: {raw!r}")
        value = int(parsed)
    else:
        raise ValueError(f"수량 자료형 오류: {raw!r}")
    if abs(value) > QTY_MAX:
        raise ValueError(f"수량이 너무 큼: {raw!r}")
    return value


# 매도 가능 수량 문자열 문법(챗지피티 검수 H2): 쉼표 없는 정수
# 또는 올바른 천단위 쉼표만 받는다. 쉼표를 지우고 float 파싱하면
# "1,0"이 10주가 되고 2.9가 2주로 절단돼, 깨진 값이 정상
# 수량으로 둔갑한다.
_TRADEABLE_TEXT_RE = re.compile(
    r"^\+?(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)$")


def parse_tradeable_qty(raw) -> int | None:
    """매도 가능 수량 엄격 파싱. 깨졌으면 None(깨짐 표시).

    정책: 정수와 정수값 float/Decimal, 올바른 천단위 쉼표
    문자열만 받는다. 소수(2.9, "2.9"), bool, 음수, NaN/inf,
    잘못된 쉼표("1,0", "1,,000"), 그 외 자료형은 전부 깨짐이다.
    문자열 "4.0"도 깨짐이다: 보유 수량 파서(parse_holding_qty)는
    "4.0"을 4로 받지만 이쪽은 받지 않는 불일치가 있다.
    클라이언트(kiwoom_client.holdings_detail)는 trde_able_qty
    부재/빈 값을 필드 없음(모름)으로, 깨진 값을 None으로,
    정상 값을 int로 구분해 넘긴다(챗지피티 재검수 H6).
    필드 자체가 없는 경우와 구분한다: 없는 필드는 호출자가
    기존 계약(보유 전량 상한)으로 처리하고, 있는데 깨진
    필드는 None으로 남아 매도를 0주로 막는다.
    """
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, float):
        if not math.isfinite(raw) or not raw.is_integer():
            return None
        value = int(raw)
    elif isinstance(raw, Decimal):
        if not raw.is_finite() or raw != raw.to_integral_value() \
                or (raw and raw.adjusted() > 15):
            return None
        value = int(raw)
    elif isinstance(raw, str):
        text = raw.strip(" \t\r\n")
        if len(text) > 64 or not _TRADEABLE_TEXT_RE.match(text):
            return None
        value = int(text.replace(",", ""))
    else:
        return None
    if value < 0 or value > QTY_MAX:
        return None
    return value
