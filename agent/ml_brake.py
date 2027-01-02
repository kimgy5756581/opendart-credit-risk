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
import numbers
import os
import re
import sys
import urllib.parse
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from config import (  # noqa: E402
    ML_BRAKE_MODEL_VERSION,
    ML_BRAKE_TOP_RATIO,
    ML_BRAKE_WARNING_UPLIFT,
)
from guardrail import DEFAULT_SUPABASE_URL, _get  # noqa: E402
from risk_budget import normalize_warning  # noqa: E402

PASS_BANDS = ("safe", "grey")


# 숫자 문자열 문법: ASCII 숫자만. 쉼표를 지우고 파싱하면
# "9,9"가 백분위 99가 되고, float()는 "1_0"·전각 숫자도 받는다
# (챗지피티 검수 M3, 2027-01-02).
_NUM_TEXT_RE = re.compile(
    r"^[+-]?[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?$")
# 순위 문자열 문법: 쉼표 없는 정수 또는 올바른 천단위 쉼표만.
# 소수·지수 문자열은 float 반올림으로 정밀도가 손상된 채
# 정수가 될 수 있어 받지 않는다.
_RANK_TEXT_RE = re.compile(r"^(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)$")
_DATE_TEXT_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
# 날짜 표기 정규화용 문법. 구분자(- / .)가 같아야 하고, 압축형
# YYYYMMDD도 받는다. 표기 차이와 달력 오류를 분리하기 위해서다
# (클로드 재검수 N3, 2027-01-02).
_DATE_SEP_RE = re.compile(
    r"^([0-9]{4})([-/.])([0-9]{1,2})\2([0-9]{1,2})$")
_DATE_COMPACT_RE = re.compile(r"^([0-9]{4})([0-9]{2})([0-9]{2})$")
# ISO 시각 부분 문법. 날짜 뒤에 붙은 나머지를 통째로 검증해야
# "2027-01-02Tgarbage"·"2027-01-02 rubbish"·"2027-01-02T25:65"
# 같은 손상 날짜가 정상 날짜로 변환돼 기존 브레이크를 풀지
# 않는다(챗지피티 재검수 H5, 2027-01-02). 허용 문법 전체와
# 일치할 때만 날짜로 인정한다.
_TIME_TEXT_RE = re.compile(
    r"^([0-9]{2}):([0-9]{2})"
    r"(?::([0-9]{2})(?:\.([0-9]{1,9}))?)?"
    r"(Z|[+-][0-9]{2}(?::?[0-9]{2})?)?$")


def _is_numpy_datetime64(value) -> bool:
    # numpy를 import하지 않고 타입명/모듈로만 판정한다. 동명
    # 가짜 타입(다른 모듈)은 받지 않는다.
    cls = type(value)
    return cls.__name__ == "datetime64" \
        and (cls.__module__ or "").split(".")[0] == "numpy"


def _is_missing_date_value(value) -> bool:
    """결측 날짜 값인지. None·pandas NaT/NA·numpy datetime64
    NaT·숫자 NaN은 날짜가 없는 것이지 손상 날짜가 아니다.

    pd.NaT는 datetime 하위형이라 isoformat()이 "NaT"를 반환해
    유효 날짜처럼 기록됐고(클로드 재검수 D2, 2027-01-02),
    NaN은 손상 날짜로 취급돼 invalid_date가 됐다. 결측으로
    보면 한쪽 누락 허용 규칙을 따라, 항목 날짜 결측만으로
    전 종목 브레이크가 풀리지 않는다. 문자열 "NaT"/"nan"은
    결측이 아니라 손상 표기로 남긴다."""
    if value is None:
        return True
    cls = type(value)
    module = (cls.__module__ or "").split(".")[0]
    if cls.__name__ in ("NaTType", "NAType") and module == "pandas":
        return True
    if _is_numpy_datetime64(value):
        return str(value).strip() == "NaT"
    if _is_bool_like(value):
        return False
    if isinstance(value, Decimal):
        return value.is_nan()
    if isinstance(value, numbers.Real):
        try:
            return math.isnan(float(value))
        except (TypeError, ValueError, OverflowError):
            return False
    return False


def _date_present(value) -> bool:
    """날짜 값이 들어 있기는 한지(빈 문자열·None·결측은 없음)."""
    if _is_missing_date_value(value):
        return False
    if isinstance(value, str):
        return bool(value.strip())
    return True


def _valid_time(text: str) -> bool:
    """ISO 시각 부분 전체가 유효한지. 시·분·초 범위와 시간대
    오프셋까지 검증한다(H5)."""
    # fullmatch여야 한다. match+$는 문자열 끝 개행 앞에서
    # 일치해, 날짜·시각 사이 개행("2027-01-02\nT09:00")이
    # 정상 날짜로 통과했다(챗지피티 재검수 H5 잔여, 2027-01-02).
    match = _TIME_TEXT_RE.fullmatch(text)
    if not match:
        return False
    hour, minute, second, _fraction, offset = match.groups()
    try:
        time(int(hour), int(minute), int(second or 0))
    except ValueError:
        return False
    if offset and offset != "Z":
        sign = 1 if offset[0] == "+" else -1
        digits = offset[1:].replace(":", "")
        off_hour = int(digits[:2])
        off_minute = int(digits[2:]) if len(digits) > 2 else 0
        try:
            timezone(sign * timedelta(hours=off_hour,
                                      minutes=off_minute))
        except ValueError:
            return False
        if off_minute > 59:
            return False
    return True


def _valid_date(value) -> str:
    """날짜 표기를 ISO(YYYY-MM-DD)로 정규화해 반환한다.

    "20270102"·"2027/01/02"·"2027.1.2" 같은 표기 차이는 같은
    날짜로 취급하고, 달력에 없는 날짜(2027-02-31·20270231·
    0000-01-01)는 거부해 ""를 반환한다. 표기 차이를 invalid로
    보면 항목 날짜가 비ISO인 것만으로 브레이크가 풀리는 회귀가
    된다(클로드 재검수 N3, 2027-01-02). 윤년(2028-02-29)은
    통과한다. 날짜·시각 객체도 받는다.

    문자열은 허용 문법 전체와 일치할 때만 인정한다. 앞부분만
    잘라 읽으면 "2027-01-02X"·"2027-01-02Tgarbage"·
    "2027-01-02 rubbish"·"2027-01-02T25:65" 같은 손상 날짜가
    정상 날짜로 변환돼 기존 브레이크가 풀린다(챗지피티 재검수
    H5, 2027-01-02). ISO 시각 표기는 날짜·시각 전체 유효성을
    검증한 뒤에만 날짜 부분을 취한다. 날짜·시각 사이 개행·
    캐리지리턴·탭 같은 내부 공백 변형도 거부한다(fullmatch,
    H5 잔여). 앞뒤 공백은 기존 정규화대로 벗긴다.

    numpy datetime64(나노초 포함)도 받는다. 받지 않으면 항목
    날짜가 datetime64인 것만으로 invalid_date가 돼 전 종목
    브레이크가 풀리는 회귀가 된다(클로드 재검수 D1,
    2027-01-02). numpy import 없이 타입명/모듈 확인 후
    문자열로 바꿔 같은 문법 검증을 거친다. pd.NaT·NaN 같은
    결측은 ""다(D2)."""
    if _is_missing_date_value(value):
        return ""
    if _is_numpy_datetime64(value):
        value = str(value)
    if isinstance(value, datetime):
        value = value.date()
    if isinstance(value, date):
        try:
            return date(value.year, value.month,
                        value.day).isoformat()
        except (TypeError, ValueError, OverflowError):
            return ""
    if isinstance(value, int) and not _is_bool_like(value):
        value = str(value)
    if not isinstance(value, str):
        return ""
    text = value.strip()
    # ISO 시각 표기면 시각 부분까지 전체를 검증한다. 구분자
    # 뒤가 유효한 시각이 아니면 손상 날짜로 거부한다.
    for sep in ("T", " "):
        if sep in text:
            date_part, _sep, time_part = text.partition(sep)
            if not _valid_time(time_part):
                return ""
            text = date_part
            break
    match = _DATE_SEP_RE.fullmatch(text) \
        or _DATE_COMPACT_RE.fullmatch(text)
    if not match:
        return ""
    groups = match.groups()
    if len(groups) == 4:
        year, month, day = groups[0], groups[2], groups[3]
    else:
        year, month, day = groups
    try:
        return date(int(year), int(month), int(day)).isoformat()
    except ValueError:
        return ""


def _record_date(value) -> str | None:
    """기록용 날짜. 유효하면 ISO로 정규화하고, 손상 날짜는
    원본 표기 전체를 남겨 오류 증거를 지우지 않는다.

    앞 10자리를 잘라 남기면 "2027-01-02X"가 기록에서
    "2027-01-02"가 돼 재정규화에서 정상 날짜로 둔갑한다
    (챗지피티 재검수 H5, 2027-01-02). 전체를 남기면
    재정규화에서도 손상 날짜로 남아 정상/누락 어느 쪽으로도
    바뀌지 않지만, 무제한 원문은 기록을 오염시킨다. 64자
    제한을 둔다(클로드 재검수 D6, 2027-01-02). 단순 절단은
    "2027-01-02"+공백 54자+"X"처럼 절단 결과가 정상 날짜+
    공백이 돼 둔갑할 수 있어, 63자+말줄임표로 남긴다.
    말줄임표는 날짜 문법에 없고 strip으로도 사라지지 않으므로
    제한된 기록은 유효 문법과 일치할 수 없다."""
    normalized = _valid_date(value)
    if normalized:
        return normalized
    if _date_present(value):
        text = str(value).strip()
        if not text:
            return None
        if len(text) > 64:
            text = text[:63] + "…"
        return text
    return None

# 브레이크가 서는 상태. code_mismatch도 브레이크지만 top_decile과
# 상태를 나눠 통계에서 분리할 수 있게 한다(챗지피티 검수,
# 2027-01-02: 브레이크 유지+재적용 상속+통계 분리 표기).
BRAKE_STATUSES = ("top_decile", "code_mismatch")
REJECTED_STATUSES = ("snapshot_mismatch", "missing", "not_rule_pass")
TOP_SOURCES = ("flag", "rank", "flag+rank", "inherited")


def _is_bool_like(value) -> bool:
    # numpy bool은 bool의 하위형이 아니다. numpy 1.x에서는
    # 타입명이 "bool_"이고 2.x에서는 "bool"이라 둘 다 보되,
    # 모듈이 numpy일 때만 인정해 동명 가짜 타입을 받지 않는다
    # (클로드 재검수 N2·챗지피티 M1, 2027-01-02).
    if isinstance(value, bool):
        return True
    cls = type(value)
    return cls.__name__ in ("bool_", "bool") \
        and (cls.__module__ or "").split(".")[0] == "numpy"


def _num(value) -> float | None:
    if value is None or _is_bool_like(value):
        return None
    if isinstance(value, str):
        text = value.strip(" \t\r\n")
        if len(text) > 64 or not _NUM_TEXT_RE.fullmatch(text):
            return None
        value = text
    elif not isinstance(value, (numbers.Number, Decimal)):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return out if math.isfinite(out) else None


def _exact_int(value, lo: int, hi: int) -> int | None:
    """정확히 정수인 숫자만 int로. bool·문자열·소수는 None.

    1.0·Decimal(1)·numpy 정수처럼 자료형만 다른 정상 값은 받고,
    반올림으로 정수가 되는 값은 받지 않는다."""
    if value is None or _is_bool_like(value) \
            or isinstance(value, str):
        return None
    if isinstance(value, numbers.Integral):
        out = int(value)
    elif isinstance(value, Decimal):
        if not value.is_finite() \
                or value != value.to_integral_value() \
                or (value and value.adjusted() > 18):
            return None
        out = int(value)
    elif isinstance(value, numbers.Real):
        try:
            num = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        if not math.isfinite(num) or not num.is_integer():
            return None
        out = int(num)
    else:
        return None
    return out if lo <= out <= hi else None


def _norm_code(value) -> str:
    """종목코드 표기 정규화. 항목·점수 dict 키·점수 행이 같은
    규칙을 써야 표기 차이(A 접두사·공백·정수)로 브레이크가
    우회되지 않는다(2027-01-02 경계 감사)."""
    if value is None or _is_bool_like(value):
        return ""
    if isinstance(value, int):
        return str(value).zfill(6) if value >= 0 else ""
    code = str(value).strip()
    if code[:1] in ("A", "a"):
        code = code[1:].strip()
    if code.isdigit():
        code = code.zfill(6)
    return code


def _strict_bool(value) -> bool:
    """상위 표시 파싱. bool("false")가 True가 되는 파이썬 기본
    변환을 쓰지 않는다. DB boolean·JSON true와 명시적 참 표기만
    참이고, 그 밖의 깨진 값은 거짓이다(순위 함의가 따로 받친다).
    자료형만 다른 정상 참(np.True_·1.0·Decimal(1)·numpy 정수 1)은
    참으로 본다(클로드 검수 M2, 2027-01-02)."""
    return _explicit_flag(value) is True


def _explicit_flag(value) -> bool | None:
    """상위 표시의 명시값. 참/거짓 표기가 분명할 때만 bool,
    누락·깨진 값은 None이다. 불완전한 새 점수 행(코드+날짜만)이
    명시적 거짓으로 둔갑해 기존 브레이크를 푸는 것을 막는 데
    쓴다(챗지피티 재검수 H3, 2027-01-02)."""
    if _is_bool_like(value):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("true", "1", "t", "yes", "y"):
            return True
        if text in ("false", "0", "f", "no", "n"):
            return False
        return None
    if isinstance(value, (numbers.Real, Decimal)):
        if value == 1:
            return True
        if value == 0:
            return False
    return None


def _pos_int(value) -> int | None:
    """순위·모수 파싱. 정확히 정수인 숫자나 엄격한 정수 문자열만.

    쉼표 오형식("1,0")·소수 문자열("1.000...01")·지수·언더스코어·
    비ASCII 숫자는 float 반올림/쉼표 제거로 다른 순위가 되므로
    받지 않는다(챗지피티 검수 M3, 2027-01-02)."""
    if isinstance(value, str):
        text = value.strip(" \t\r\n")
        if len(text) > 16 or not _RANK_TEXT_RE.fullmatch(text):
            return None
        out = int(text.replace(",", ""))
        return out if 1 <= out <= 10 ** 9 else None
    return _exact_int(value, 1, 10 ** 9)


def normalize_score_entry(raw: dict | None) -> dict | None:
    if not isinstance(raw, dict):
        return None
    code = _norm_code(raw.get("stock_code"))
    if not code:
        return None
    # 채점 writer가 보장하는 범위(백분위 0~100, 점수 0~1) 밖 값은
    # 깨진 입력이라 기록에 그대로 싣지 않고 반대쪽 값으로 대체한다.
    percentile = _num(raw.get("ml_percentile"))
    if percentile is not None and not 0.0 <= percentile <= 100.0:
        percentile = None
    score = _num(raw.get("ml_score"))
    if score is not None and not 0.0 <= score <= 1.0:
        score = None
    # 파생값 표기: 점수에서 만든 백분위는 원본 증거가 아니다.
    # 명시 플래그 거짓+점수만 있는 행이 파생 백분위 덕에 증거
    # 완전으로 둔갑해 기존 브레이크를 푸는 것을 막는다. 한 번
    # 파생으로 기록된 값은 재 정규화에서도 파생으로 남는다
    # (공통 지적, 2027-01-02 2차 재검수).
    percentile_derived = percentile is None and score is not None
    score_derived = score is None and percentile is not None
    if percentile_derived:
        percentile = score * 100.0
    if score_derived:
        score = percentile / 100.0
    percentile_derived = percentile_derived or (
        raw.get("ml_percentile_derived") is True
        and percentile is not None)
    score_derived = score_derived or (
        raw.get("ml_score_derived") is True and score is not None)
    rank = _pos_int(raw.get("ml_rank"))
    pass_count = _pos_int(raw.get("ml_pass_count"))
    if rank is not None and pass_count is not None and rank > pass_count:
        rank = pass_count = None
    # 원본 플래그(ml_top_flag)가 있으면 그것을 쓴다. 정규화
    # 출력의 ml_top_decile은 순위 복원까지 합친 판정 결과라,
    # 재 정규화에서 원본 플래그로 읽으면 rank 출처가
    # flag+rank로 변질된다(fetch 이중 정규화, 공통 지적).
    if "ml_top_flag" in raw:
        flag_state = _explicit_flag(raw.get("ml_top_flag"))
    else:
        flag_state = _explicit_flag(raw.get("ml_top_decile"))
    flag = flag_state is True
    # writer 불변식: top = rank <= ceil(top_ratio * pass_count).
    # 플래그만 깨져 False여도 순위가 상위면 브레이크를 건다
    # (fail-closed). 플래그가 True인데 순위가 밖이면 플래그를
    # 믿어 축소 방향을 유지한다. 어느 쪽으로 상위가 됐는지는
    # ml_top_source에 남겨, 순위 복원이 측정 정의를 바꾸는지
    # 사후에 분리해 셀 수 있게 한다(클로드 검수, 2027-01-02).
    rank_top = rank is not None and pass_count is not None \
        and rank <= math.ceil(ML_BRAKE_TOP_RATIO * pass_count)
    top = flag or rank_top
    if flag and rank_top:
        top_source = "flag+rank"
    elif flag:
        top_source = "flag"
    elif rank_top:
        top_source = "rank"
    else:
        top_source = None
    # 설명 불가 상충 조합은 해제 근거로 쓰지 않는다(fail-closed).
    # ml_top_flag가 None/False로 손상됐는데 원래 ml_top_decile이
    # True이거나, 브레이크 출처(ml_top_source)·ml_brake=True가
    # 기록돼 있는데 플래그·순위 어느 쪽으로도 상위가 설명되지
    # 않으면 상위로 본다. flag=False+rank_top=True처럼 순위로
    # 설명되는 정상 조합은 위에서 이미 top이라 여기 걸리지
    # 않는다(클로드 재검수 N4·챗지피티 M1, 2027-01-02).
    declared_brake = (
        _explicit_flag(raw.get("ml_top_decile")) is True
        or _strict_bool(raw.get("ml_brake"))
        or raw.get("ml_top_source") in TOP_SOURCES)
    # 상충 행(선언은 브레이크인데 플래그·순위 어느 쪽으로도
    # 설명되지 않음)은 출처를 항상 inherited로 찍고 별도
    # 상충 표시(ml_top_conflict)를 남긴다. 기록된 출처가
    # rank여도 그대로 이으면 순위 복원 통계가 상충 행으로
    # 오염되고, 상충으로 선 브레이크를 측정에서 분리할 수
    # 없다(클로드 재검수 R1·챗지피티 M2, 2027-01-02).
    # 비중 동작(브레이크 유지)은 바꾸지 않는다.
    top_conflict = bool(declared_brake and not top)
    if top_conflict:
        top = True
        top_source = "inherited"
    # 이미 출처가 기록된 행은 재 정규화에서 출처를 바꾸지
    # 않는다(멱등성). 출처는 기록 표기일 뿐 브레이크 판정을
    # 바꾸지 않는다. 단 상충 행은 위 규칙이 우선이라 기록된
    # rank/flag 출처로 되돌리지 않는다. 순위 전용 정상 행의
    # rank 출처는 그대로 유지된다.
    if top and not top_conflict \
            and raw.get("ml_top_source") in TOP_SOURCES \
            and raw.get("ml_top_source") != "inherited":
        top_source = raw["ml_top_source"]
    # 증거 완전성: 채점 writer는 rank·pass_count·플래그·점수를
    # 전부 쓴다. 순위 쌍이 있거나, 명시적 플래그와 백분위가
    # 함께 있을 때만 비브레이크 판정을 입증할 수 있다. 코드+
    # 날짜만 있는 불완전 행은 False다. 한 번 불완전으로 기록된
    # 행(ml_evidence_complete=False)은 재 정규화에서 명시적
    # 거짓 플래그가 생긴 것처럼 보여도 완전해지지 않는다.
    evidence_complete = (
        (rank is not None and pass_count is not None)
        or (flag_state is not None and percentile is not None
            and not percentile_derived)
    ) and raw.get("ml_evidence_complete") is not False
    return {
        "stock_code": code,
        "corp_code": raw.get("corp_code"),
        "snapshot_date": _record_date(raw.get("snapshot_date")),
        "bsns_year": raw.get("bsns_year"),
        "band": raw.get("band"),
        "ml_score": score,
        "ml_percentile": percentile,
        "ml_rank": rank,
        "ml_pass_count": pass_count,
        "ml_top_decile": top,
        "ml_top_flag": flag_state,
        "ml_top_source": top_source,
        "ml_top_conflict": top_conflict,
        "ml_percentile_derived": bool(percentile_derived),
        "ml_score_derived": bool(score_derived),
        "ml_evidence_complete": bool(evidence_complete),
        "ml_model_version": raw.get("ml_model_version")
        or ML_BRAKE_MODEL_VERSION,
        "ml_model_hash": raw.get("ml_model_hash"),
        "ml_train_years": raw.get("ml_train_years"),
        # embedded 재적용 입력은 ml_generated_at 이름으로 온다.
        "ml_generated_at": raw.get("generated_at")
        or raw.get("ml_generated_at"),
    }


def _entry_key(entry: dict, code: str, item_date: str = "") -> tuple:
    """중복 점수 행 선택 순서(클수록 우선).

    같은 종목 행이 여럿이면 조회/삽입 순서가 아니라 최신
    스냅샷·생성 시각이 이긴다. 오래된 상위 행이 새 정상 행을
    밀어내면 순서 의존 거짓 브레이크가 된다(챗지피티 검수 M1).
    날짜까지 같으면 브레이크 쪽(다른 종목 행 > 상위 > 정상)을
    남겨 fail-closed로 닫는다. 항목 날짜가 있으면 그 날짜에
    적용 가능한 행(날짜 일치·날짜 없음)을 먼저 본다."""
    snapshot = _valid_date(entry.get("snapshot_date"))
    generated = str(entry.get("ml_generated_at") or "")
    if not _valid_date(generated):
        # 앞부분만 보고 생성 시각으로 인정하면 손상 시각이
        # 선택 순서를 흔든다(H5와 같은 전체 일치 원칙).
        generated = ""
    # 날짜 등급 우선순위(챗지피티 재검수 M2, 2027-01-02):
    # 항목 날짜 일치 정상 > 날짜 없음 > 다른 정상 날짜 > 손상
    # 날짜. 날짜 없음 행과 손상 날짜(2027-02-31) 행은 둘 다
    # 정규화 날짜가 ""라, 등급이 없으면 반환 순서에 따라
    # 브레이크가 서기도 풀리기도 했다. 항목 날짜가 없으면
    # 정상 날짜 행끼리는 아래 snapshot 최신순이 이긴다.
    if snapshot and item_date and snapshot == item_date:
        date_class = 3
    elif not _date_present(entry.get("snapshot_date")):
        date_class = 2
    elif snapshot:
        date_class = 1 if item_date else 2
    else:
        date_class = 0
    if code and entry.get("stock_code") != code:
        brake_rank = 2
    elif entry.get("ml_top_decile"):
        brake_rank = 1
    else:
        brake_rank = 0
    percentile = entry.get("ml_percentile")
    score = entry.get("ml_score")
    rank = entry.get("ml_rank")
    # 같은 스냅샷 날짜 안에서는 생성 시각보다 브레이크 쪽이
    # 먼저다. 같은 날짜의 상위 행과 정상 행이 함께 있으면
    # 어느 쪽이 정정본인지 입증되지 않아 fail-closed로 닫는다.
    # 증거가 완전한 행이 불완전 행보다 먼저다.
    return (date_class, snapshot, brake_rank,
            1 if entry.get("ml_evidence_complete") else 0,
            generated,
            percentile if percentile is not None else -1.0,
            score if score is not None else -1.0,
            -rank if rank else -(10 ** 9),
            entry.get("stock_code") or "",
            str(entry.get("ml_model_version") or ""),
            str(entry.get("ml_model_hash") or ""))


def _select_entry(entries: list[dict], code: str,
                  item_date: str = "") -> dict:
    return max(entries, key=lambda e: _entry_key(e, code, item_date))


def fetch_ml_scores(page_size: int = 1000) -> dict[str, list[dict]]:
    """Supabase ml_brake_scores 전 행. 실패하면 예외를 던진다.

    종목당 행 목록을 전부 반환한다. 종목당 최신 행 하나로 먼저
    줄이면 항목 날짜에 적용 가능한 행이 버려진다(예: 항목
    01-02, 01-02 상위 행과 01-03 정상 행이 함께 있으면 최신
    행만 남아 snapshot_mismatch로 브레이크가 풀린다. 클로드
    재검수 N1·챗지피티 M2, 2027-01-02). 날짜 인지 선택은
    annotate_ml_brake가 항목 날짜를 보고 한다.

    호출 쪽(daily_run)이 실패를 ml_score_status로 기록하고
    브레이크 없이 진행한다. 테이블이 아직 없는 배포 순서에서도
    규칙 엔진 판단이 죽지 않게 하기 위해서다.
    """
    if _is_bool_like(page_size) or not isinstance(page_size, int) \
            or page_size < 1:
        # 0 이하이면 offset이 전진하지 않아 무한 조회가 된다.
        raise ValueError(f"page_size 오류: {page_size!r}")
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
        rows: dict[str, list[dict]] = {}
        offset = 0
        try:
            while True:
                # 보조 정렬키: stock_code만으로는 같은 종목
                # 여러 행의 페이지 경계가 결정적이지 않아
                # 행이 중복/누락될 수 있다(F1, 2027-01-02
                # 2차 재검수). 날짜·생성 시각·법인코드까지
                # 정렬해 페이지네이션을 결정적으로 만든다.
                path = (
                    "ml_brake_scores?select="
                    f"{urllib.parse.quote(select, safe=',')}"
                    "&order=stock_code.asc,snapshot_date.asc,"
                    "generated_at.asc,corp_code.asc"
                    f"&limit={page_size}&offset={offset}"
                )
                page = _get(path, base_url, anon_key)
                if not isinstance(page, list):
                    # 오류 dict/문자열을 빈 결과로 삼키면 전 종목
                    # 브레이크가 조용히 풀린다. 조회 실패로 던져
                    # 호출 쪽이 실패 상태로 기록하게 한다.
                    raise RuntimeError(
                        f"ml_brake_scores 응답이 목록이 아님: "
                        f"{type(page).__name__}")
                for raw in page:
                    entry = normalize_score_entry(raw)
                    if entry:
                        # 전 행을 남긴다. 선택은 항목 날짜를 아는
                        # annotate_ml_brake 몫이다(N1/M2).
                        rows.setdefault(
                            entry["stock_code"], []).append(entry)
                if len(page) < page_size:
                    return rows
                offset += page_size
        except Exception as exc:  # noqa: BLE001 - 옛 컬럼 목록으로 재시도
            if rows:
                raise
            last_error = exc
    raise last_error


def _proven_calm(entry: dict | None, code: str,
                 item_date: str) -> bool:
    """새 점수 행이 비브레이크를 입증하는지.

    기존 브레이크는 이 입증이 있을 때만 풀린다. 코드+날짜만
    있는 불완전 행, 날짜가 없거나 깨졌거나 항목 날짜와 다른
    행은 입증이 아니다. 백분위가 상위 구간인데 순위만 정상인
    행도, 파생값(점수에서 만든 백분위 등)은 해제 근거로 쓰지
    않으므로 입증이 아니다(챗지피티 재검수 H3·공통2,
    2027-01-02)."""
    if not entry or not code or entry.get("stock_code") != code:
        return False
    if entry.get("ml_top_decile"):
        return False
    if not entry.get("ml_evidence_complete"):
        return False
    if not item_date \
            or _valid_date(entry.get("snapshot_date")) != item_date:
        return False
    percentile = entry.get("ml_percentile")
    if percentile is not None and percentile >= (
            1.0 - ML_BRAKE_TOP_RATIO) * 100.0:
        return False
    return True


def annotate_ml_brake(item: dict, ml_scores: dict | None,
                      enabled: bool = True) -> dict:
    """종목 dict에 ML 점수와 브레이크 표시를 붙인 복사본 반환.

    브레이크 조건은 전부 만족할 때만 선다: 기능 켜짐, 구간
    safe/grey, 점수 존재, 스냅샷 날짜 일치(양쪽 다 있을 때),
    상위 10% 표시. 하나라도 어긋나면 ml_brake=False이고
    ml_score_status에 이유가 남는다.
    """
    out = dict(item)
    if isinstance(enabled, str):
        enabled = enabled.strip().lower() not in (
            "false", "0", "no", "n", "")
    code = _norm_code(out.get("stock_code"))
    prior_status = out.get("ml_score_status")
    if prior_status not in BRAKE_STATUSES + REJECTED_STATUSES \
            + ("scored", "disabled"):
        prior_status = None
    item_date = _valid_date(out.get("snapshot_date"))
    entry = None
    external = False
    if ml_scores and code:
        # 키 표기가 다른 점수 dict(A 접두사·공백·정수 키)도 같은
        # 종목으로 찾는다. 정규화 뒤 키가 충돌하면(예: "000001"과
        # "A000001") 정확한 키 하나만 보고 상위 행을 놓치지 않게
        # 전부 모아 중복 행 선택 규칙으로 고른다(챗지피티 검수
        # M2, 2027-01-02). 값은 행 하나(dict)일 수도, fetch가
        # 반환하는 행 목록(list)일 수도 있다(N1/M2 재검수).
        entries = []
        for key, value in ml_scores.items():
            if _norm_code(key) == code:
                values = value if isinstance(
                    value, (list, tuple)) else (value,)
                for raw_entry in values:
                    normalized = normalize_score_entry(raw_entry)
                    if normalized:
                        entries.append(normalized)
        if entries:
            entry = _select_entry(entries, code, item_date)
            external = True
    # 이미 붙은 ML 필드가 있으면 점수 dict 없이도 그대로 쓴다
    # (그림자 프로필이 같은 항목을 다시 판정할 때). 백분위가
    # 없어도 순위·플래그만으로 선 브레이크와 code_mismatch
    # 브레이크는 재판정에서 풀리지 않게 상속한다. embedded
    # 필드만으로 다시 만들면 다른 종목 행이 자기 종목 행으로
    # 둔갑하고, 순위 복원 브레이크는 missing으로 사라진다
    # (챗지피티 검수 H2·클로드 검수 M1, 2027-01-02).
    # 외부 행이 있어도 embedded는 따로 만들어 둔다: 불완전한
    # 새 행이 기존 브레이크를 푸는지 판정하려면 이전 브레이크
    # 증거가 필요하기 때문이다(H3 재검수).
    embedded_entry = None
    if prior_status not in REJECTED_STATUSES:
        has_embedded = prior_status in BRAKE_STATUSES or any(
            out.get(field) is not None for field in (
                "ml_percentile", "ml_score", "ml_rank",
                "ml_top_decile"))
        if has_embedded and (_date_present(
                out.get("ml_snapshot_date"))
                or prior_status in BRAKE_STATUSES):
            # 재판정 입력의 snapshot_date는 종목 날짜이고 점수
            # 날짜는 ml_snapshot_date다. 점수 날짜로 바꿔 넣어야
            # snapshot_mismatch였던 오래된 점수가 되살아나지
            # 않는다(챗지피티 검수 H1, 2027-01-01). 점수 행의
            # 원래 종목코드(ml_score_stock_code)도 되돌려야
            # code_mismatch가 자기 종목 행으로 둔갑하지 않는다.
            embedded = dict(out)
            embedded["stock_code"] = \
                out.get("ml_score_stock_code") or out.get("stock_code")
            if _date_present(out.get("ml_snapshot_date")):
                embedded["snapshot_date"] = out["ml_snapshot_date"]
            embedded_entry = normalize_score_entry(embedded)
    embedded_rejected = prior_status \
        if not external and prior_status in REJECTED_STATUSES else None
    # 이전 브레이크 상속은 같은 스냅샷 날짜 안에서만이다.
    # 항목 날짜가 이전 점수 날짜와 달라지면 이전 브레이크는
    # 만료된다. 특히 code_mismatch는 깨진 입력에 대한 축소라
    # 날짜가 바뀌면 상속을 끝내 과잉 축소를 막고, 같은 날
    # 재적용에서만 유지한다(챗지피티 재검수 M3, 2027-01-02).
    prior_ml_date = _valid_date(out.get("ml_snapshot_date"))
    date_changed = bool(item_date and prior_ml_date
                        and item_date != prior_ml_date)
    # 상태 없는 레거시 항목의 embedded 점수 행이 다른 종목이면
    # ml_brake 선언 유무와 무관하게 분리한다(클로드 재검수
    # R2·D5, 챗지피티 재검수 M2, 2027-01-02). 상위 근거로
    # 쓰이는 행(상위 표시·순위 복원·상충 선언)이거나
    # ml_brake=True 선언이 있으면 code_mismatch로 브레이크를
    # 유지하고, 그 외(ml_brake=False·선언 없음의 정상/불완전
    # 행)는 다른 종목 점수를 이 종목 점수로 세지 않게 점수
    # 필드를 버리고 missing이다. 날짜가 바뀐 레거시 행은
    # 상속이 만료됐으므로 브레이크를 다시 세우지 않고 같은
    # 버리기 규칙을 따른다. 외부 행이 있으면 외부 행이
    # 판정하므로 버리기 규칙은 적용하지 않는다.
    legacy_other_code = bool(
        prior_status is None and embedded_entry is not None and code
        and embedded_entry["stock_code"] != code)
    legacy_code_mismatch = bool(
        legacy_other_code
        and (embedded_entry.get("ml_top_decile")
             or _strict_bool(item.get("ml_brake"))))
    legacy_discard = bool(
        legacy_other_code and not external
        and (not legacy_code_mismatch or date_changed))
    inherited = None
    if not date_changed:
        if prior_status in BRAKE_STATUSES:
            inherited = prior_status
        elif legacy_code_mismatch:
            inherited = "code_mismatch"
        elif embedded_entry is not None and code and prior_status \
                in ("disabled", "not_rule_pass"):
            # 비활성 프로필을 거친 항목처럼 이전 판정이 있었는데
            # 상태만 브레이크가 아닌 경우 embedded 증거를 잇는다.
            # 이전 판정이 없는 항목의 embedded 필드는 점수 재료일
            # 뿐이라, 날짜가 어긋난 외부 행 판정을 뒤집지 않는다.
            if embedded_entry["stock_code"] != code:
                inherited = "code_mismatch"
            elif embedded_entry.get("ml_top_decile"):
                inherited = "top_decile"
    code_mismatch = bool(entry and code
                         and entry["stock_code"] != code)
    # 새 행이 유효한 비브레이크를 입증할 때만 기존 브레이크를
    # 푼다. 불완전·날짜 오류 행은 상속 브레이크를 유지한다(H3).
    proven_calm = _proven_calm(entry, code, item_date)
    proven_top = bool(
        entry and code and entry["stock_code"] == code
        and entry.get("ml_top_decile") and item_date
        and _valid_date(entry.get("snapshot_date")) == item_date)
    retain = inherited if inherited and not proven_calm \
        and not proven_top else None
    # 다른 날짜(또는 날짜 없음/깨짐)의 code_mismatch 행이 기존
    # top_decile 기록을 덮으면, 재적용에서 snapshot_mismatch로
    # 브레이크가 풀렸다(H4, 2027-01-02 2차 재검수). 기존
    # 브레이크가 있으면 깨진 행으로 기록을 덮지 않고 이전
    # 브레이크를 보존하며 오류 표기만 남긴다. 기존이
    # code_mismatch이고 새 행 날짜가 항목 날짜와 같을 때만
    # 그날의 오류 기록으로 갱신한다.
    mismatch_same_date = bool(
        code_mismatch and item_date
        and _valid_date(entry.get("snapshot_date")) == item_date)
    suppress_mismatch = bool(
        code_mismatch and retain
        and (retain == "top_decile" or not mismatch_same_date))
    # 기록에 쓸 행. 상속을 유지하는데 새 행이 입증되지 않았으면
    # 새 행으로 기록을 덮지 않고 이전 기록을 남긴다.
    record_entry = entry
    if retain and entry is not None \
            and (not code_mismatch or suppress_mismatch):
        record_entry = None
    if record_entry is None and not external:
        record_entry = embedded_entry if not retain else None
    if legacy_discard:
        # 다른 종목 점수 필드를 기록에 남기지 않는다(D5/M2).
        record_entry = None
    band = str(out.get("band") or "").strip().lower()
    judged_entry = entry if external else embedded_entry
    # 표기 차이는 정규화해 비교한다(N3). "20270102"와
    # "2027-01-02"는 같은 날짜라 mismatch가 아니다.
    judged_date = _valid_date(judged_entry.get("snapshot_date")) \
        if judged_entry else ""
    snapshot_mismatch = bool(
        judged_date and item_date and judged_date != item_date)
    # 존재하지 않는 날짜(2027-02-31 등)가 양쪽에 같게 있어도
    # 일치로 보지 않는다. 날짜가 있는데 달력에 없으면 적용
    # 증거가 아니다(공통 지적). 날짜가 아예 없는 행은 기존
    # 동작(한쪽 누락 허용)을 유지하되 아래 만료 스탬프로
    # 상속 기간을 제한한다.
    invalid_date = bool(
        (_date_present(out.get("snapshot_date")) and not item_date)
        or (judged_entry
            and _date_present(judged_entry.get("snapshot_date"))
            and not judged_date))
    if not enabled:
        status = "disabled"
    elif band not in PASS_BANDS:
        status = "not_rule_pass"
    elif embedded_rejected:
        status = embedded_rejected
    elif code_mismatch and not suppress_mismatch:
        # 다른 종목 점수가 이 종목 키에 들어온 깨진 입력이다.
        # 상위 표시가 거짓이라는 이유로 비중을 늘리지 않게
        # 브레이크 방향으로 닫고, top_decile과 나눈 상태로
        # 남겨 통계에서 분리한다. 재판정에서도 상속한다.
        status = "code_mismatch"
    elif retain:
        status = retain
    elif legacy_discard:
        status = "missing"
    elif snapshot_mismatch or invalid_date:
        status = "snapshot_mismatch"
    elif judged_entry is None:
        status = "missing"
    elif judged_entry.get("ml_top_decile"):
        status = "top_decile"
    elif not judged_entry.get("ml_evidence_complete"):
        # 신선한 항목에 불완전 행만 오면 scored로 집계돼
        # candidates의 rule_pass_scored가 부풀었다(공통 지적).
        # 소비자 확인: candidates는 scored/top_decile만 세고
        # summary는 missing을 세며 shadow는 missing을 거부
        # 상태로 상속하므로, missing으로 바꾸면 집계가
        # 왜곡되지 않고 거부 상속도 유지된다.
        status = "missing"
    else:
        status = "scored"

    # 기록 필드. 브레이크를 상속한 경우 이전 기록 값을 지우지
    # 않는다(재판정을 거듭해도 상속이 유지되고 사후 대조가
    # 실제 판정과 어긋나지 않는다).
    keep_prior = retain is not None and record_entry is None
    prior_percentile = _num(out.get("ml_percentile"))
    if prior_percentile is not None \
            and not 0.0 <= prior_percentile <= 100.0:
        prior_percentile = None
    prior_score = _num(out.get("ml_score"))
    if prior_score is not None and not 0.0 <= prior_score <= 1.0:
        prior_score = None
    out["ml_score"] = record_entry.get("ml_score") \
        if record_entry else (prior_score if keep_prior else None)
    out["ml_percentile"] = record_entry.get("ml_percentile") \
        if record_entry else (
            prior_percentile if keep_prior else None)
    out["ml_rank"] = record_entry.get("ml_rank") if record_entry \
        else (_pos_int(out.get("ml_rank")) if keep_prior else None)
    out["ml_pass_count"] = record_entry.get("ml_pass_count") \
        if record_entry else (
            _pos_int(out.get("ml_pass_count")) if keep_prior else None)
    out["ml_top_decile"] = bool(
        (record_entry and record_entry.get("ml_top_decile"))
        or (keep_prior and (retain == "top_decile"
                            or _strict_bool(
                                item.get("ml_top_decile")))))
    out["ml_evidence_complete"] = bool(
        record_entry.get("ml_evidence_complete")) \
        if record_entry else bool(
            keep_prior and item.get("ml_evidence_complete") is True)
    prior_top_source = item.get("ml_top_source")
    if status not in BRAKE_STATUSES:
        # 브레이크가 아닌 상태에 상위 출처가 남으면 통계가
        # status 없이 출처만 보고 브레이크로 셀 수 있다.
        # 출처는 브레이크 상태일 때만 값을 갖는다(챗지피티
        # 재검수 M4, 2027-01-02).
        out["ml_top_source"] = None
    elif keep_prior and prior_top_source in TOP_SOURCES:
        # embedded 재적용 입력의 ml_top_decile은 판정 결과라,
        # 순위 복원(rank)이 flag+rank로 둔갑하지 않게 이전
        # 출처를 그대로 잇는다.
        out["ml_top_source"] = prior_top_source
    elif record_entry and record_entry.get("ml_top_source"):
        out["ml_top_source"] = record_entry["ml_top_source"]
    elif status == "top_decile":
        out["ml_top_source"] = "inherited"
    else:
        out["ml_top_source"] = None
    out["ml_score_stock_code"] = \
        record_entry.get("stock_code") if record_entry \
        else (_norm_code(out.get("ml_score_stock_code")) or None) \
        if keep_prior else None
    out["ml_model_version"] = \
        record_entry.get("ml_model_version") if record_entry \
        else out.get("ml_model_version") if keep_prior else None
    out["ml_model_hash"] = \
        record_entry.get("ml_model_hash") if record_entry \
        else out.get("ml_model_hash") if keep_prior else None
    out["ml_snapshot_date"] = \
        record_entry.get("snapshot_date") if record_entry \
        else _record_date(out.get("ml_snapshot_date")) \
        if keep_prior else None
    out["ml_top_flag"] = \
        record_entry.get("ml_top_flag") if record_entry \
        else _explicit_flag(item.get("ml_top_flag")) \
        if keep_prior else None
    out["ml_percentile_derived"] = bool(
        record_entry.get("ml_percentile_derived")) \
        if record_entry else bool(
            keep_prior and item.get("ml_percentile_derived") is True)
    out["ml_score_derived"] = bool(
        record_entry.get("ml_score_derived")) \
        if record_entry else bool(
            keep_prior and item.get("ml_score_derived") is True)
    # 날짜 없는/깨진 날짜 행으로 선 브레이크와 날짜 없는 이전
    # 브레이크 상태는 항목 날짜를 적용일로 스탬프해, 항목
    # 날짜가 바뀌면 만료되게 한다. 스탬프가 없으면 날짜 없는
    # 상속이 영원히 이어졌다(F2, 2027-01-02 2차 재검수).
    # code_mismatch는 그날의 깨진 입력에 대한 축소라 행 날짜가
    # 달라도 적용일로 스탬프하고 원래 행 날짜는 따로 남긴다.
    stamped = False
    if status in BRAKE_STATUSES and item_date \
            and _valid_date(out.get("ml_snapshot_date")) != item_date \
            and (status == "code_mismatch"
                 or not _valid_date(out.get("ml_snapshot_date"))):
        out["ml_snapshot_date"] = item_date
        stamped = True
    # 정상 날짜를 가진 새 점수가 기록을 교체하면 inferred는
    # False로 돌아간다. 이전 inferred를 그대로 이으면 실제
    # 날짜인데도 추론 날짜로 기록돼 사후 대조가 어긋난다
    # (챗지피티 재검수 L2, 2027-01-02). 외부 행 없이 이전
    # 기록을 잇는 재적용에서는 inferred를 유지한다.
    external_real_date = bool(
        external and record_entry
        and _valid_date(record_entry.get("snapshot_date")))
    out["ml_snapshot_date_inferred"] = bool(
        stamped or (status in BRAKE_STATUSES
                    and not external_real_date
                    and item.get("ml_snapshot_date_inferred") is True
                    and item_date
                    and _valid_date(out.get("ml_snapshot_date"))
                    == item_date))
    # code_mismatch 오류 표기는 같은 날짜 안의 정상 재적용에서
    # 사라지지 않게 보존한다(클로드 재검수 N5·챗지피티 L1,
    # 2027-01-02). 보존 경계는 이전 점수 날짜가 아니라 오류
    # 발생 당시 항목 날짜(ml_code_mismatch_error_date)로
    # 판단한다. 이전 점수 날짜 기준이면 날짜 없는 행을 거쳐
    # ml_snapshot_date가 지워지거나 항목 날짜가 달력에 없는
    # 날짜를 거칠 때 다음 날까지 오류 표기가 남았다(클로드
    # 재검수 R3·챗지피티 M3, 2027-01-02). 같은 유효 날짜임이
    # 입증될 때만 보존하고, 날짜가 바뀌거나 입증할 수 없으면
    # 지운다. 오류 날짜 필드가 없는 레거시 항목은 이전 점수
    # 날짜가 항목 날짜와 같을 때만 그 날짜를 오류 날짜로
    # 이어받는다.
    prior_error_date = _valid_date(
        item.get("ml_code_mismatch_error_date"))
    if not prior_error_date \
            and "ml_code_mismatch_error_date" not in item \
            and prior_ml_date:
        prior_error_date = prior_ml_date
    # 단, code_mismatch 상태 자체가 상속으로 유지되는 동안은
    # 항목 날짜가 손상/결측이라 같은 날짜를 입증할 수 없어도
    # 오류 표기를 함께 유지한다. 상태는 브레이크인데 오류
    # 표기만 지워지면 사후 대조가 어긋난다(클로드 재검수 D3,
    # 2027-01-02). 날짜가 실제로 바뀌어 상속이 만료되면
    # status가 code_mismatch가 아니므로 표기도 지워진다.
    preserve_error = bool(
        item.get("ml_code_mismatch_error") is True
        and ((item_date and prior_error_date == item_date)
             or (status == "code_mismatch"
                 and retain == "code_mismatch")))
    new_error = bool(
        code_mismatch
        or (legacy_code_mismatch and status == "code_mismatch")
        or legacy_discard)
    out["ml_code_mismatch_error"] = bool(
        new_error or preserve_error)
    out["ml_code_mismatch_error_date"] = \
        (item_date or None) if new_error \
        else prior_error_date if preserve_error else None
    if code_mismatch:
        out["ml_mismatch_snapshot_date"] = \
            entry.get("snapshot_date")
    elif new_error:
        out["ml_mismatch_snapshot_date"] = \
            embedded_entry.get("snapshot_date") \
            if embedded_entry else None
    elif preserve_error:
        out["ml_mismatch_snapshot_date"] = _record_date(
            item.get("ml_mismatch_snapshot_date"))
    else:
        out["ml_mismatch_snapshot_date"] = None
    # 상충으로 선 브레이크 표시(챗지피티 재검수 M2). 기록 행이
    # 상충이거나 이전 상충 브레이크를 상속한 경우에만 참이다.
    # 비활성 프로필(disabled)을 거칠 때는 브레이크가 꺼진
    # 상태에서도 휴면 증거로 보존한다. 지우면 재활성화 뒤
    # 상충 표시가 소실돼 상충 브레이크가 정상 브레이크처럼
    # 집계된다(챗지피티 재검수 M1, 2027-01-02). 날짜가
    # 바뀌어 상속이 만료된 disabled와 입증된 calm으로 풀린
    # 상태에서는 지운다.
    out["ml_top_conflict"] = bool(
        (status in BRAKE_STATUSES
         or (status == "disabled" and not date_changed)) and (
            (record_entry
             and record_entry.get("ml_top_conflict") is True)
            or (keep_prior and (
                item.get("ml_top_conflict") is True
                or (embedded_entry
                    and embedded_entry.get("ml_top_conflict")
                    is True)))))
    out["ml_brake_enabled"] = bool(enabled)
    out["ml_score_status"] = status
    out["ml_brake"] = status in BRAKE_STATUSES
    # 통계 분리용 표기: 브레이크 이유가 상위인지 코드 불일치인지.
    out["ml_brake_reason"] = status if out["ml_brake"] else None
    return out


def _proven_uplift(item: dict, disc_valid: bool,
                   disc_norm: int) -> int:
    """이전 ML 가산분 중 차감이 입증되는 양(없으면 0).

    가산분 필드만 믿고 빼면 손상된 값이 실제 경고를 지운다:
    정책 최대(ML_BRAKE_WARNING_UPLIFT=1)를 넘는 가산분, 점수·
    브레이크 증거 없는 가산분, warning_before/after와 맞지 않는
    가산분은 전부 차감하지 않는다(fail-closed). 입증 조건은
    이전 적용이 남긴 기록이 서로 맞는 것이다: 가산분이 정책
    범위 안, before/after 차이와 일치, 이전 상태가 브레이크
    상태이고 ml_brake가 참, 현재 llm_warning이 after 이상
    (외부 상승은 허용), disclosure가 before보다 낮지 않음.
    그림자 프로필처럼 llm을 기준값으로 되돌린 입력은 llm<after
    라 차감하지 않으며, 그 경우 llm 자체가 기준값이라 맞다
    (챗지피티 검수 H1·클로드 검수 M3, 2027-01-02)."""
    uplift = _exact_int(item.get("ml_warning_uplift"), 0,
                        ML_BRAKE_WARNING_UPLIFT)
    if not uplift:
        return 0
    before = _exact_int(item.get("warning_before_ml"), 0, 2)
    after = _exact_int(item.get("warning_after_ml"), 0, 2)
    llm = _exact_int(item.get("llm_warning"), 0, 2)
    if before is None or after is None or llm is None:
        return 0
    if after - before != uplift:
        return 0
    if after != min(2, before + ML_BRAKE_WARNING_UPLIFT):
        return 0
    if item.get("ml_score_status") not in BRAKE_STATUSES:
        return 0
    if not _strict_bool(item.get("ml_brake")):
        return 0
    if llm < after:
        return 0
    if disc_valid and disc_norm < before:
        return 0
    return uplift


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
        # 가산 전 경고 기준값. disclosure_warning이 깨진 값
        # (None·문자열·bool)으로 들어오면 normalize_warning이
        # 0으로 떨어뜨려 llm_warning의 실제 경고 2가 1로
        # 내려가고 비중이 늘어난다(2027-01-02 경계 감사).
        # 깨진 disclosure는 없는 것으로 보고 llm_warning에서
        # 입증된 기존 ML 가산분만 빼서 기준값을 복원한다.
        # 입증되지 않은 가산분은 빼지 않는다(_proven_uplift).
        # disclosure가 정상이어도 llm_warning이 가산분 이상으로
        # 더 높으면 외부에서 오른 경고이므로 그만큼 기준값을
        # 올린다. 정상 재적용(disclosure 0, llm 1, uplift 1,
        # before 0, after 1)에서는 max(0, 1-1)=0이라 이중
        # 가산이 되지 않는다.
        disc_raw = row.get("disclosure_warning")
        disc_valid = disc_raw is not None \
            and not _is_bool_like(disc_raw) \
            and _num(disc_raw) is not None
        uplift_prev = _proven_uplift(
            item, disc_valid, normalize_warning(disc_raw))
        llm_base = max(0, normalize_warning(
            row.get("llm_warning", 0)) - uplift_prev)
        before = max(normalize_warning(disc_raw), llm_base) \
            if disc_valid else llm_base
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
    """판단/대기열/그림자 기록에 공통으로 남길 ML 필드.

    깨진 값이 기록으로 새지 않게 정리한다: 문자열 "false"가
    True로 기록되거나 NaN 가산분이 JSON에 남으면 사후 대조가
    실제 판정과 어긋난다.
    """
    item = item or {}
    # 가산분은 정책 최대(1)를 넘는 값을 기록하지 않는다. 손상된
    # 가산분이 기록에 남으면 재적용 차감의 근거로 오인된다.
    uplift = _exact_int(item.get("ml_warning_uplift", 0), 0,
                        ML_BRAKE_WARNING_UPLIFT)
    percentile = _num(item.get("ml_percentile"))
    if percentile is not None and not 0.0 <= percentile <= 100.0:
        percentile = None
    score = _num(item.get("ml_score"))
    if score is not None and not 0.0 <= score <= 1.0:
        score = None
    top_source = item.get("ml_top_source")
    # 출처는 브레이크 상태일 때만 기록한다(M4 재검수). 상태가
    # 없고 ml_brake만 참인 기록은 브레이크로 보고 출처를 남긴다.
    brake_record = item.get("ml_score_status") in BRAKE_STATUSES \
        or (item.get("ml_score_status") is None
            and _strict_bool(item.get("ml_brake")))
    if not brake_record:
        top_source = None
    brake_reason = item.get("ml_brake_reason")
    if not brake_record:
        brake_reason = None
    return {
        "ml_score": score,
        "ml_percentile": percentile,
        "ml_rank": _pos_int(item.get("ml_rank")),
        "ml_pass_count": _pos_int(item.get("ml_pass_count")),
        "ml_top_decile": _strict_bool(item.get("ml_top_decile")),
        "ml_top_flag": _explicit_flag(item.get("ml_top_flag")),
        "ml_top_source": top_source if top_source in TOP_SOURCES
        else None,
        # 상충 선언으로 선 브레이크 분리 표기(챗지피티 재검수
        # M2). 브레이크 상태와 비활성 프로필(disabled) 휴면
        # 상태에서만 남긴다. disabled 기록에서 지우면 기록을
        # 거쳐 재활성화할 때 상충 표시가 소실된다(M1 재검수).
        "ml_top_conflict": bool(
            item.get("ml_top_conflict") is True
            and (brake_record
                 or item.get("ml_score_status") == "disabled")),
        "ml_evidence_complete":
            item.get("ml_evidence_complete") is True,
        "ml_percentile_derived":
            item.get("ml_percentile_derived") is True,
        "ml_score_derived":
            item.get("ml_score_derived") is True,
        "ml_code_mismatch_error":
            item.get("ml_code_mismatch_error") is True,
        # 오류 발생 당시 항목 날짜(R3/M3 재검수). 유효한
        # 날짜만 ISO로 기록한다.
        "ml_code_mismatch_error_date":
            _valid_date(item.get("ml_code_mismatch_error_date"))
            or None,
        # 다른 종목 행의 원래 날짜. 유효한 날짜만 ISO로
        # 기록하고 손상 날짜는 None으로 두되 오류 표기는 남긴다
        # (클로드 재검수 N5·챗지피티 L1, 2027-01-02).
        "ml_mismatch_snapshot_date":
            _valid_date(item.get("ml_mismatch_snapshot_date"))
            or None,
        "ml_snapshot_date":
            _valid_date(item.get("ml_snapshot_date")) or None,
        "ml_snapshot_date_inferred":
            item.get("ml_snapshot_date_inferred") is True,
        "ml_brake": _strict_bool(item.get("ml_brake")),
        # 브레이크 이유 분리 표기(top_decile 대 code_mismatch).
        "ml_brake_reason": brake_reason
        if brake_reason in BRAKE_STATUSES else None,
        "ml_score_stock_code":
            _norm_code(item.get("ml_score_stock_code")) or None,
        "ml_score_status": item.get("ml_score_status"),
        "ml_model_version": item.get("ml_model_version"),
        "ml_model_hash": item.get("ml_model_hash"),
        "ml_warning_uplift": uplift if uplift is not None else 0,
        "warning_before_ml": _exact_int(
            item.get("warning_before_ml"), 0, 2),
        "warning_after_ml": _exact_int(
            item.get("warning_after_ml"), 0, 2),
    }
