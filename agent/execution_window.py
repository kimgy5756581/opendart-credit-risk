"""유연한 실행 창: 아침 판단(계획)과 장중 실행을 분리한다.

09:30 한 번에 사면 장 초반 변동성을 그대로 맞는다. 대신 아침
daily_run은 판단만 내려 계획 파일(logs/plan-YYYYMMDD.json)로 남기고,
실제 매수는 10:00~15:20 실행 창 안에서 장중 감시(intraday_check)가
조건이 맞을 때 실행한다. 15:00까지 실행되지 않은 계획은 안전
게이트를 통과한 경우에만 그때 실행한다(장 마감 동시호가 전,
정규장 안). 강제 실행은 안전 게이트를 풀지 못한다. 15:20을
넘긴 계획은 그날 만료되고 다음 날 아침 판단으로 넘어간다.

확인형 분할: 첫날은 목표 금액의 절반만 계획하고, 다음 날 아침
재심사(가드레일/공시/단기 층)를 다시 통과할 때만 나머지를
계획한다. 재통과에 실패하면 나머지는 취소된다. 하루 지연으로
밤사이 공시를 한 번 더 확인하는 구조다.

계획 파일은 계약이다. 장중 층의 권한은 실행/대기/건너뛰기뿐이다.
- 금액 변경 금지: 계획 금액(planned_amount_krw)을 넘겨 사지 않는다.
  수량은 계획 금액 // 현재가라 실제 주문 금액은 계획 이하이다.
- 종목 추가 금지: 계획에 없는 종목은 장중 층이 만들지 못한다.
- 차단 통과 금지: 장중에 critical/distress 전환이나 severity 3
  공시가 확인되면 계획을 건너뛴다(SKIP). 반대로 아침에 차단된
  종목은 계획에 아예 들어가지 않는다.
- 무결성: 계획 항목의 핵심 필드(종목/목표/계획 금액/차수/날짜)에
  체크섬을 붙인다. 파일이 바뀌면(금액 수정, 종목 추가) 체크섬이
  어긋나 장중 층이 전체 실행을 거부한다.
- 중복 방지: 주문을 내기 전에 항목 상태를 ordering으로 바꿔
  계획 파일에 먼저 저장한다. 주문 후 저장 전에 중단돼도 파일에는
  ordering이 남아 다시 주문하지 않는다. 주문 결과가 불확실하면
  (예외/거부) ordering으로 남겨 중복 주문보다 미실행을 택한다.
  ordering 선저장은 순차 실행에서만 유효하므로, 실행 구간 전체를
  계획 파일 단위 프로세스 간 잠금(plan-YYYYMMDD.json.lock)으로
  감싼다. 장중 작업과 마감 작업이 겹치면 먼저 잠근 쪽만 실행하고,
  잠금을 못 얻은 쪽은 주문하지 않고 사유 기록만 남긴다
  (fail-closed). 잠금 안에서 계획 파일을 다시 읽으므로, 잠금 전에
  읽은 낡은 pending 사본으로 중복 주문하지 않는다. 최종 상태
  저장도 잠금 해제 전에 끝낸다.

장중 실행 조건(사전 고정, 운영 중 바꾸지 않는다):
- 10:00 전: 대기(WAIT). 장 초반 변동성 구간을 피한다.
- 안전 게이트: 당일 등락 -5% 이하 급락 또는 +7% 이상 급등,
  아침 이후 새 공시로 인한 긴급 차단(critical/distress 전환,
  severity 3 신규 공시), 현재가/등락률 조회 실패(없음/NaN·inf 같은
  비유한 값/파싱 불가 포함) 중 하나라도 있으면 실행하지 않는다. 당일 공시는 credit_events(매일 06:00
  KST 1회 갱신)가 아니라 장중 OpenDART list.json 직접 조회로
  확인한다(disclosure_check.check_intraday_disclosures). 키가
  없거나 조회에 실패해 당일 공시를 확인하지 못하면 대기하고,
  15:00 강제 실행 시각에도 미확인이면 건너뛴다(fail-closed).
- 10:00~15:00: 안전 게이트를 통과하면 실행. 게이트에 걸리면
  대기한다(회복하면 같은 날 실행 가능).
- 15:00~15:20: 미실행 계획을 강제 실행하되, 안전 게이트는
  풀지 않는다. 게이트에 걸린 계획은 강제 실행에서도 건너뛰고
  (SKIP, fail-closed) 그날 만료된다. "마감 전에 사야 한다"는
  이유로 급락/급등 구간이나 새 위험 공시를 통과시키지 않는다.
- 15:20 이후: 만료(SKIP). 다음 날 아침 판단이 새로 정한다.
"""
from __future__ import annotations

import copy
import re
import uuid
import hashlib
import json
import math
import os
import tempfile
import time as _time
from contextlib import contextmanager
from datetime import date, timezone, datetime, time, timedelta

from kiwoom_client import allocatable_cash_from_detail  # noqa: E402
from order_ledger import (acceptance_fields, is_reconciliation_resolution,  # noqa: E402
                          log_file_before_date, needs_reconciliation,
                          not_submitted_fields, unknown_fields, sanitize_nonfinite)
from risk_budget import normalize_warning  # noqa: E402

# 계정 초기화 시점(2026-12-30 참가취소 후 재신청 완료). 이 시각
# 전 로그/계획은 옛 계좌 기록이라 매수일·재진입 금지·분할 나머지
# 같은 상태로 되살리지 않는다(유령 2차 방지). 시각이 없는 기록은
# 초기화 날짜 당일이면 옛 기록으로 보고 버린다.
ACCOUNT_EPOCH = "2026-12-30T11:50:00+09:00"

# 실행 창 시각은 전부 KST 벽시계다. 시간대가 붙은 입력은 KST로
# 바꿔서 판정한다(UTC 10:00을 10:00으로 읽으면 19시 KST에 실행).
KST = timezone(timedelta(hours=9))


def _valid_date_str(value) -> str | None:
    """엄격한 YYYY-MM-DD 날짜 문자열만 통과시킨다.

    정수 날짜(20261229)나 "2027-1-4" 같은 오염 표기는 사전식
    비교에서 초기화 날짜보다 크게 읽혀 옛 기록이 되살아난다.
    date/datetime 객체는 날짜 부분만 쓴다.
    """
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if not isinstance(value, str):
        return None
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        return None
    return value if parsed.isoformat() == value else None


def after_account_epoch(timestamp=None, date_str=None) -> bool:
    """기록 시각이 계정 초기화 이후인가. 시각 우선, 없으면 날짜로 판정."""
    epoch = datetime.fromisoformat(ACCOUNT_EPOCH)
    if timestamp:
        if isinstance(timestamp, datetime):
            ts = timestamp
        else:
            try:
                ts = datetime.fromisoformat(str(timestamp))
            except ValueError:
                ts = None
        if ts is not None:
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=epoch.tzinfo)
            return ts >= epoch
    valid = _valid_date_str(date_str)
    if valid:
        return valid > ACCOUNT_EPOCH[:10]
    return False


def log_file_before_account_epoch(name: str) -> bool:
    """로그 파일명 날짜가 계정 초기화 날짜보다 확실히 이전인가.

    decisions-/intraday-YYYYMMDD.jsonl의 날짜가 초기화 날짜
    (ACCOUNT_EPOCH 날짜 부분)보다 앞이면 그 파일 전체가 옛
    계좌 기록이라, strict 로더가 깨진 행 하나로 현재 주문을
    중단할 근거가 없다(클로드 최종 재검수 낮은 지적).
    초기화 당일 파일은 초기화 시각 이후 기록이 섞여 있을 수
    있어 건너뛰지 않는다(after_account_epoch의 날짜 판정이
    당일을 옛 기록으로 보는 것과 같은 경계: 당일은 시각으로
    가려야 한다). 날짜 판정 불가 파일명도 건너뛰지 않는다.
    """
    return log_file_before_date(name, ACCOUNT_EPOCH[:10])

WINDOW_START = time(10, 0)   # 실행 창 시작
FORCE_AT = time(15, 0)       # 미실행 계획 강제 실행 시각
WINDOW_END = time(15, 20)    # 실행 창 종료(정규장 마감 전)
# 안전 게이트 임계값. 15:00 강제 실행도 이 게이트를 풀지 못한다.
SAFETY_GATE_DOWN_PCT = -5.0
SAFETY_GATE_UP_PCT = 7.0
# 옛 이름(안전 게이트와 동일 값으로 유지)
INTRADAY_SHOCK_DOWN_PCT = SAFETY_GATE_DOWN_PCT
INTRADAY_SHOCK_UP_PCT = SAFETY_GATE_UP_PCT

# 게이트 그림자 실험(기록 전용, 실주문 규칙 아님): -5%/+7%는
# 상담에서 온 값이라 데이터 근거가 없다. 같은 장중 점검 시세로
# 아래 9개 조합이 각각 실행/대기/취소 중 무엇을 했을지 기록만
# 남겨, 하루치 기록 재생(replay)으로 조합별 첫 진입 시점·가격과
# 이후 수익률을 비교할 수 있게 한다. 실주문 판정은 위
# SAFETY_GATE_* 값만 쓴다. 조합을 바꾸면 버전을 올린다.
GATE_SHADOW_VERSION = "gate-shadow-v1-20261230"
GATE_SHADOW_DOWN_PCTS = (-3.0, -5.0, -7.0)
GATE_SHADOW_UP_PCTS = (5.0, 7.0, 10.0)

# 주문 경계: 계획 금액이 이 값을 넘거나 차수가 1/2가 아니면
# 실제 주문 경로가 order_boundary로 건너뛴다. 그림자 표본도
# 같은 경계로 거른다(summary.py의 gate_shadow_eligible와 동일
# 규칙 유지). planned가 없거나 비정수인 항목은 한 번도 살 수
# 없으므로 표본이 아니다.
from config import CAPITAL_KRW, MAIN_CAP_AMOUNT_KRW  # noqa: E402
ORDER_BOUNDARY_KRW = MAIN_CAP_AMOUNT_KRW  # 종목당 상한 50만원


def orderable_item(planned, tranche) -> bool:
    return (type(planned) is int
            and 0 < planned <= ORDER_BOUNDARY_KRW
            and type(tranche) is int and tranche in (1, 2))


# 숫자 문자열은 천 단위 쉼표가 제자리일 때만 받는다. 쉼표를
# 무조건 지우면 "1,2,3"이 123으로 둔갑한다(검수 L1).
_NUMERIC_STR = re.compile(
    r"^[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d*)?"
    r"(?:[eE][+-]?\d+)?$|^[+-]?\.\d+(?:[eE][+-]?\d+)?$")


def _finite_float(value) -> float | None:
    """유한한 실수만 통과시킨다. 그 외는 None(조회 실패로 취급).

    NaN은 -5%/+7% 게이트 비교가 전부 False라 그대로 두면
    EXECUTE로 새고, inf/-inf와 파싱 불가 값은 판정을 크래시시키거나
    게이트를 왜곡한다. bool은 숫자가 아니므로 거부한다(True=1.0으로
    등락률이 둔갑하면 안 된다). 숫자 문자열은 기존 동작대로 받되
    "nan"/"inf" 문자열도 비유한이라 거부되고, 쉼표는 천 단위
    자리일 때만 허용한다("1,000,000" 가능, "1,2,3" 거부).
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        text = value.strip()
        if not _NUMERIC_STR.match(text):
            return None
        value = text.replace(",", "")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _valid_price(value) -> int | None:
    """양의 유한한 현재가만 int로. 비유한/파싱 불가/0 이하는 None."""
    number = _finite_float(value)
    if number is None or int(number) <= 0:
        return None
    return int(number)


def _money_int(value) -> int | None:
    """금액을 int로. 비유한/bool/파싱 불가는 None(깨진 값).

    int(float('nan'))은 ValueError, int(inf)는 OverflowError라
    깨진 금액 하나가 계획 생성 전체를 크래시시킨다. 숫자 문자열은
    기존 동작대로 받는다(_finite_float의 쉼표 제거 포함).
    """
    number = _finite_float(value)
    return None if number is None else int(number)


def _quote_fields(quote) -> tuple[int | None, float | None]:
    """quote dict에서 (현재가, 등락률)을 검증해 꺼낸다.

    깨진 quote(비dict, NaN/inf/파싱 불가 값)는 해당 필드를 None으로
    바꿔 안전 게이트가 조회 실패로 차단하게 하고, 기록에도 NaN이
    남아 JSONL을 깨뜨리지 않게 한다.
    """
    if not isinstance(quote, dict):
        return None, None
    return _valid_price(quote.get("price")), _finite_float(
        quote.get("change_pct"))


# 계획에 들어갈 수 없는 아침 판단 상태. 차단/연기/제외/재진입 금지/
# 같은 날 매도 종목은 장중 층이 되살릴 수 없다.
_INELIGIBLE_STATUSES = {
    "blocked", "deferred", "excluded_short_term",
    "skip_sold_today", "skip_reentry_ban", "price_error",
    "skip_already_ordered_today", "skip_disclosure_error",
}

# 계획 항목 상태 전수. 이 밖의 값은 손상으로 본다(load_unresolved).
_KNOWN_PLAN_ITEM_STATUSES = {
    "pending", "ordering", "accepted", "executed", "skipped",
    "cash_deferred",
}


_CHECKSUM_ITEM_FIELDS = (
    "stock_code", "corp_name", "band", "weight_pct",
    "target_amount_krw", "planned_amount_krw", "remaining_after_krw",
    "tranche", "first_date", "known_sev3_rcept_nos",
    "known_disclosure_rcept_nos", "staged_cancelled_krw",
    "staged_limit_reason", "cash_capped",
)


def _checksum(plan_date: str, items: list[dict],
              cancelled_staged: list[dict] | None = None,
              window: dict | None = None,
              created_at: str | None = None) -> str:
    """계획 핵심 필드 체크섬(v2). 상태(status) 변경은 포함하지 않는다.

    금액·종목만이 아니라 분할 나머지(remaining_after_krw), 아침에
    이미 알던 공시 목록(장중 긴급 차단을 우회할 수 있는 필드),
    취소된 분할, 실행 창, 생성 시각(계정 초기화 판정 입력)까지
    덮는다. ordering/accepted 같은 실행 상태 필드는 제외한다.
    """
    canonical = json.dumps(
        {"version": 2, "plan_date": plan_date, "created_at": created_at,
         "window": window,
         "items": [{k: item.get(k) for k in _CHECKSUM_ITEM_FIELDS}
                   for item in items],
         "cancelled_staged": [
             {k: c.get(k) for k in (
                 "stock_code", "remaining_amount_krw", "reason")}
             for c in (cancelled_staged or [])]},
        ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _checksum_v1(plan_date: str, items: list[dict]) -> str:
    """2026-12-30 이전 계획 파일의 옛 체크섬(전이 기간 읽기 전용)."""
    canonical = json.dumps(
        {"plan_date": plan_date,
         "items": [{k: item.get(k) for k in (
             "stock_code", "target_amount_krw", "planned_amount_krw",
             "tranche")} for item in items]},
        ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _checksum_kind(plan) -> str | None:
    """체크섬이 v2/v1 중 무엇으로 맞는가. 둘 다 아니면 None."""
    if not isinstance(plan, dict) \
            or not isinstance(plan.get("checksum"), str) \
            or not plan["checksum"]:
        return None
    items = plan.get("items") or []
    cancelled = plan.get("cancelled_staged")
    # 깨진 구조(items가 문자열/비-dict 행 등)는 체크섬 불일치와
    # 같은 거부다. 크래시하면 아침 계획·장중 실행 전체가 죽는다.
    if not isinstance(items, list) \
            or any(not isinstance(i, dict) for i in items) \
            or (cancelled is not None
                and (not isinstance(cancelled, list)
                     or any(not isinstance(c, dict) for c in cancelled))):
        return None
    try:
        if plan["checksum"] == _checksum(
                plan.get("plan_date"), items,
                cancelled_staged=cancelled,
                window=plan.get("window"),
                created_at=plan.get("created_at")):
            return "v2"
        if plan["checksum"] == _checksum_v1(plan.get("plan_date"), items):
            return "v1"
    except (TypeError, ValueError, AttributeError):
        return None
    return None


def verify_plan(plan: dict) -> bool:
    """계획 파일 무결성. 금액 수정/종목 추가/공시 목록 수정 시 False.

    새 계획은 v2 체크섬만 맞고, 옛 계획 파일은 v1으로도 통과한다
    (전이 기간: 오늘 만든 계획의 분할 나머지가 내일 살아남아야
    한다). v2로 만든 계획을 고치면 v1 값과도 어긋나 거부된다.
    """
    return _checksum_kind(plan) is not None


# v1 체크섬 전이 상한. build_plan은 2026-12-30부터 v2만 만들므로
# 그 뒤 날짜의 v1 계획은 전이 기간(개장 전 마지막 날)까지만
# 인정한다. v1은 created_at·remaining_after·공시 목록을 덮지 않아
# 무기한 인정하면 변조 표면이 남는다(검수 M5). 이 날짜 뒤 v1
# 계획이 실제로 남아 있으면 노트북 로그 확인 후 결정할 일이다.
_V1_CHECKSUM_LAST_PLAN_DATE = "2027-01-03"


def _plan_epoch_state(plan) -> bool | None:
    """계획이 계정 초기화 이후인가. True/False, 증명 불가면 None.

    v2는 체크섬이 덮는 created_at으로 판정한다. v1은 created_at을
    덮지 않으므로 변조된 created_at으로 초기화 전 계획이
    되살아나지 않게, v1 체크섬이 덮는 plan_date로 판정한다
    (검수 클로드 v1·챗지피티 M5). 초기화 날짜 당일 v1 계획은
    시각을 증명할 수 없어 옛 계획으로 본다.
    """
    kind = _checksum_kind(plan)
    if kind == "v2":
        created = plan.get("created_at")
        if isinstance(created, datetime):
            ts = created
        else:
            try:
                ts = datetime.fromisoformat(str(created))
            except (TypeError, ValueError):
                return None
        epoch = datetime.fromisoformat(ACCOUNT_EPOCH)
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=epoch.tzinfo)
        return ts >= epoch
    if kind == "v1":
        plan_date = _valid_date_str(plan.get("plan_date"))
        if plan_date is None \
                or plan_date > _V1_CHECKSUM_LAST_PLAN_DATE:
            return None
        return plan_date > ACCOUNT_EPOCH[:10]
    return None


def _severity_int(value) -> int | None:
    """severity를 int로. 깨진 값(bool/NaN/문자열 등)은 None."""
    if value is None:
        return 0
    number = _finite_float(value)
    return None if number is None else int(number)


def _disclosure_events_broken(record: dict) -> bool:
    """공시 이벤트 구조가 깨졌는가. 깨진 행은 계획에서 격리한다.

    비-list/비-dict 이벤트나 읽을 수 없는 severity가 있으면 아침
    판단이 무엇을 보고 통과시켰는지 알 수 없어 그 종목만 뺀다.
    """
    events = record.get("disclosure_events")
    if events is None:
        return False
    if not isinstance(events, list):
        return True
    return any(not isinstance(ev, dict)
               or _severity_int(ev.get("severity")) is None
               for ev in events)


def _known_sev3(record: dict) -> list[str]:
    """아침 판단 때 이미 알고 있던 severity 3 접수번호(옛 필드)."""
    events = record.get("disclosure_events")
    if not isinstance(events, list):
        return []
    return sorted(str(ev["rcept_no"]) for ev in events
                  if isinstance(ev, dict) and ev.get("rcept_no")
                  and (_severity_int(ev.get("severity")) or 0) >= 3)


def _known_disclosures(record: dict) -> list[str]:
    """아침 판단 때 이미 알고 있던 신용 이벤트 공시 접수번호 전체.

    장중 안전 게이트의 새 공시 차단은 아침 이후 새로 뜬 공시에만
    적용한다. 아침에 경고로 반영해 비중을 줄인 공시를 장중에 다시
    차단 사유로 쓰면 같은 신호를 두 번 세는 것이다.
    """
    events = record.get("disclosure_events")
    if not isinstance(events, list):
        return []
    return sorted(str(ev["rcept_no"]) for ev in events
                  if isinstance(ev, dict) and ev.get("rcept_no"))


def build_plan(decision_records: list[dict], plan_date: str,
               staged_state: dict | None = None,
               created_at: str | None = None,
               allocatable_cash_krw: int | None = None,
               held_codes: set[str] | None = None,
               capital_krw: int | None = None) -> dict:
    """아침 판단 기록으로 실행 계획을 만든다.

    decision_records: daily_run의 매수 판단 기록(record_type=decision).
    staged_state: {종목코드: {target_amount_krw, remaining_amount_krw,
    first_date}} 전날 1차 분할이 실행돼 나머지가 남은 종목.
    재통과한 종목은 나머지 전액이 2차 계획이 되고, 통과하지 못한
    종목은 cancelled_staged에 기록돼 나머지가 취소된다.
    """
    # 깨진 입력은 그 행/종목만 격리하고 나머지는 계획한다.
    # 분할 상태 자체가 깨졌으면 어느 종목에 나머지가 있는지 알 수
    # 없어 신규·2차 모두 만들지 않는다(모르면 보류).
    staged_broken = staged_state is not None \
        and not isinstance(staged_state, dict)
    if not isinstance(staged_state, dict):
        staged_state = {}
    if isinstance(held_codes, str):
        held_set: set[str] | None = {held_codes}
    elif isinstance(held_codes, (set, list, tuple, dict)):
        held_set = {c for c in held_codes if isinstance(c, str)}
    else:
        held_set = None
    try:
        records = list(decision_records) \
            if decision_records is not None else []
    except TypeError:
        records = []
    # 같은 종목에 차단 행이 하나라도 있으면 순서와 무관하게 종목
    # 전체를 차단한다([PASS, blocked]에서 뒤 차단을 무시하면 안
    # 된다, 검수 클로드). 반대로 구조가 깨진 행(금액 NaN, 깨진
    # 단기 층 등)은 정상 행을 막지 않는다(검수 챗지피티 L2):
    # seen은 계획/취소 같은 확정 결과가 나온 뒤에만 넣는다.
    hard_blocked: set[str] = set()
    held_row_codes: set[str] = set()
    held_suspect_codes: set[str] = set()
    for r in records:
        if not isinstance(r, dict) \
                or r.get("record_type") not in (None, "decision"):
            continue
        code = r.get("stock_code")
        if not isinstance(code, str) or not code:
            continue
        if r.get("held") is True:
            held_row_codes.add(code)
        elif "held" in r and not isinstance(r.get("held"), bool):
            # held="true"/1/None 같은 비bool 값은 보유 여부를
            # 증명하지 못한다. "true"를 미보유로 읽으면 보유
            # 종목이 1차 신규로 재진입하고, "false"를 미보유로
            # 읽는 것도 같은 손상을 반대 방향으로 믿는 것이다
            # (재검수 M3). 키 자체가 없는 옛 기록은 기존 계약대로
            # 미보유로 보되, 키가 있는데 bool이 아니면 종목 전체를
            # 차단 쪽으로 둔다(2차 나머지는 취소 기록).
            held_suspect_codes.add(code)
        order_status = r.get("order_status")
        short_term = r.get("short_term")
        if r.get("blocked") \
                or (isinstance(r.get("decision"), str)
                    and r.get("decision") != "PASS") \
                or (isinstance(order_status, str)
                    and order_status in _INELIGIBLE_STATUSES) \
                or (isinstance(order_status, (list, tuple, set))
                    and any(isinstance(s, str)
                            and s in _INELIGIBLE_STATUSES
                            for s in order_status)) \
                or (isinstance(short_term, dict)
                    and short_term.get("decision") in ("DEFER", "EXCLUDE")):
            hard_blocked.add(code)
    items: list[dict] = []
    seen: set[str] = set()
    for r in records:
        if staged_broken or not isinstance(r, dict):
            continue
        if r.get("record_type") not in (None, "decision"):
            continue
        code = r.get("stock_code")
        if not isinstance(code, str) or not code or code in seen \
                or code in hard_blocked or code in held_suspect_codes:
            continue
        # 구조가 깨진 행은 그 행만 버리고 seen에 넣지 않는다.
        # order_status가 list면 집합 조회가 크래시하고, 단기 층
        # dict에 판정이 없으면(빈 dict 포함) 통과로 읽으면 안
        # 된다(검수 M1/M3). short_term=None은 단기 층 없음이라는
        # 기존 계약이라 그대로 받는다.
        order_status = r.get("order_status")
        if order_status is not None \
                and not isinstance(order_status, str):
            continue
        short_term = r.get("short_term")
        if short_term is None:
            verdict = None
        elif isinstance(short_term, dict) \
                and short_term.get("decision") in (
                    "PASS", "DEFER", "EXCLUDE"):
            verdict = short_term.get("decision")
        else:
            continue
        if r.get("decision") != "PASS" \
                or _disclosure_events_broken(r):
            continue
        eligible = True
        # 키가 있는데 값이 None인 분할 상태는 손상이다. 없는 것과
        # 같게 읽으면 1차 신규로 되살아난다(검수 H2).
        staged_present = code in staged_state
        staged = staged_state.get(code)
        staged_remaining = _money_int(staged.get("remaining_amount_krw")) \
            if isinstance(staged, dict) else None
        if staged_present and (not isinstance(staged, dict)
                               or staged_remaining is None
                               or staged_remaining < 0):
            # 나머지가 있는데 금액을 읽을 수 없으면 1차 신규로
            # 되살리지 않는다(중복 매수 방지). 취소 기록도 금액을
            # 몰라 남기지 않는다.
            seen.add(code)
            continue
        if staged_remaining:
            # 2차는 실제 보유 종목만. 옛 로그의 분할 나머지가
            # 보유 없는 종목으로 되살아나면 유령 매수가 된다.
            # held는 정확히 True만 보유다("false" 문자열은 보유가
            # 아니다, 검수 클로드).
            actually_held = r.get("held") is True \
                or code in held_row_codes \
                or (held_set is not None and code in held_set)
            staged_target = _money_int(staged.get("target_amount_krw"))
            if not eligible or not actually_held \
                    or staged_target is None or staged_target <= 0 \
                    or staged_remaining > staged_target:
                # 나머지가 목표를 넘으면 이미 산 금액 계산이 음수가
                # 돼 목표 초과 매수가 된다. 깨진 상태로 보고 취소.
                seen.add(code)
                continue  # 아래에서 취소로 기록
            # 확인형 분할 2차: 나머지 전액이 기본이지만, 오늘 판단이
            # 제한한다. 오늘 목표 비중(공시 경고가 이미 반영된 값)이
            # 있으면 오늘 목표 금액에서 1차로 산 금액을 뺀 만큼까지만,
            # 목표가 없으면 오늘 공시 경고 배수(1/1.5/3)로 나눈 만큼만
            # 산다. 제한으로 잘린 몫은 취소다(다음 날로 넘기지 않음).
            remaining = staged_remaining
            already = staged_target - remaining
            # 깨진 경고/목표 비중이 계획 생성을 크래시시키지 않게
            # 격리한다. 경고는 risk_budget 규약대로 정규화한다
            # (비유한 값은 2단계로 축소 방향).
            warning = normalize_warning(r.get("llm_warning"))
            # 목표 비중 키가 있는데 읽을 수 없으면("bad"/False/
            # None/NaN) 목표 없음이 아니라 2차 취소다(재검수 M2).
            # 경고 배수 경로로 읽으면 경고 0일 때 나머지 전액이
            # 계획돼 오늘 목표 제한이 사라진다. 키 자체가 없는
            # 기록만 기존 계약대로 경고 배수 경로를 탄다
            # (daily_run은 항상 키를 넣고, 키 없는 호출은 옛
            # 기록·직접 호출뿐임을 grep으로 확인했다).
            if "target_weight_pct" in r:
                today_target_pct = _finite_float(
                    r.get("target_weight_pct"))
                if today_target_pct is None \
                        or not 0 < today_target_pct <= 100:
                    seen.add(code)
                    continue  # 아래에서 취소로 기록
            else:
                today_target_pct = None
            capital = _finite_float(capital_krw)
            # 목표 비중이 있는데 자본이 깨졌거나 원금 상한
            # (config CAPITAL_KRW, daily_run 실행 경로 가드와
            # 같은 값)을 넘으면 경고 배수 경로로 우회하지 않고
            # 취소한다. capital=1e308·pct=100이면 곱셈이 inf가
            # 돼 int 변환에서 전체 계획이 크래시한다(재검수 L1).
            # capital_krw=None(인자 미전달)만 기존대로 경고 배수
            # 경로를 탄다.
            if today_target_pct is not None \
                    and capital_krw is not None \
                    and (capital is None or capital <= 0
                         or capital > CAPITAL_KRW):
                seen.add(code)
                continue  # 아래에서 취소로 기록
            if today_target_pct is not None \
                    and capital is not None and capital > 0:
                today_target_raw = capital * today_target_pct / 100
                if not math.isfinite(today_target_raw):
                    seen.add(code)
                    continue  # 아래에서 취소로 기록
                today_target = int(today_target_raw)
                planned = min(remaining, max(0, today_target - already))
                limit_reason = (f"오늘 목표 {today_target:,}원"
                                f"(목표 비중 {today_target_pct}%, "
                                f"경고 {warning}단계 반영)"
                                f" - 1차 {already:,}원")
            else:
                multiplier = {0: 1.0, 1: 1.5, 2: 3.0}[warning]
                planned = int(remaining / multiplier)
                limit_reason = f"오늘 공시 경고 {warning}단계 배수 {multiplier}"
            if planned <= 0:
                seen.add(code)
                continue  # 아래에서 취소로 기록
            seen.add(code)
            items.append({
                "stock_code": code,
                "corp_name": r.get("corp_name"),
                "band": r.get("band"),
                "weight_pct": _finite_float(r.get("weight_pct")),
                "target_amount_krw": staged_target,
                "planned_amount_krw": planned,
                "staged_limit_reason": limit_reason,
                "staged_cancelled_krw": remaining - planned,
                "remaining_after_krw": 0,
                "tranche": 2,
                "first_date": staged.get("first_date"),
                "known_sev3_rcept_nos": _known_sev3(r),
                "known_disclosure_rcept_nos": _known_disclosures(r),
                "status": "pending",
            })
            continue
        # 1차도 실제 보유 종목을 다시 사지 않는다. held 필드만
        # 보면 held_codes에만 있는 보유 종목이 신규로 재진입한다
        # (검수 H1).
        if r.get("held") is True or code in held_row_codes \
                or (held_set is not None and code in held_set):
            seen.add(code)
            continue
        target = _money_int(r.get("order_amount_krw"))
        if target is None or target <= 0:
            continue  # 깨진 금액 행은 정상 행을 막지 않는다(L2)
        seen.add(code)
        planned = (target + 1) // 2  # 첫날 목표의 절반(올림)
        items.append({
            "stock_code": code,
            "corp_name": r.get("corp_name"),
            "band": r.get("band"),
            "weight_pct": _finite_float(r.get("weight_pct")),
            "target_amount_krw": target,
            "planned_amount_krw": planned,
            "remaining_after_krw": target - planned,
            "tranche": 1,
            "first_date": plan_date,
            "known_sev3_rcept_nos": _known_sev3(r),
            "known_disclosure_rcept_nos": _known_disclosures(r),
            "status": "pending",
        })

    if allocatable_cash_krw is not None:
        # 배분 현금이 깨진 값(NaN/inf/음수/bool)이면 현금 상한이
        # 없는 것으로 읽지 않고 0으로 본다. 음수를 그대로 쓰면
        # 축소분이 음수가 돼 remaining_after가 원래 나머지보다
        # 부풀어 다음 날 초과 매수가 된다.
        cash_cap = _money_int(allocatable_cash_krw)
        allocatable_cash_krw = max(0, cash_cap) \
            if cash_cap is not None else 0
        # 계획 총액이 배분 현금을 넘으면 비례 축소한다. 축소분은
        # remaining_after로 넘겨 다음 날 재심사에서 다시 판단한다.
        total_planned = sum(i["planned_amount_krw"] for i in items)
        if total_planned > allocatable_cash_krw:
            scale = allocatable_cash_krw / total_planned \
                if total_planned > 0 else 0.0
            for i in items:
                scaled = int(i["planned_amount_krw"] * scale)
                i["remaining_after_krw"] += i["planned_amount_krw"] - scaled
                i["planned_amount_krw"] = scaled
                i["cash_capped"] = True
                if scaled <= 0 and i["tranche"] == 2:
                    # 0원이 된 2차도 항목으로 남겨 축소분을 이월한다. 지우면
                    # 아래 cancelled_staged에 '재심사 미통과'로 잘못 취소된다.
                    # pending이 아니라 장중 층은 already_done으로 손대지 않는다.
                    i["status"] = "cash_deferred"
            items = [i for i in items if i["planned_amount_krw"] > 0
                     or i.get("status") == "cash_deferred"]

    planned_codes = {i["stock_code"] for i in items}
    cancelled = []
    for code in sorted(c for c in staged_state if isinstance(c, str)):
        s = staged_state[code]
        remaining = _money_int(s.get("remaining_amount_krw")) \
            if isinstance(s, dict) else None
        if remaining is not None and remaining > 0 \
                and code not in planned_codes:
            cancelled.append({
                "stock_code": code,
                "remaining_amount_krw": remaining,
                "reason": "다음 날 재심사 미통과로 나머지 취소"})

    plan = {
        "record_type": "execution_plan",
        "plan_date": plan_date,
        "created_at": created_at or datetime.now().astimezone()
                        .isoformat(timespec="seconds"),
        "window": {"start": WINDOW_START.strftime("%H:%M"),
                   "force_at": FORCE_AT.strftime("%H:%M"),
                   "end": WINDOW_END.strftime("%H:%M")},
        "items": items,
        "cancelled_staged": cancelled,
    }
    plan["checksum"] = _checksum(
        plan_date, items, cancelled_staged=cancelled,
        window=plan["window"], created_at=plan["created_at"])
    return plan


def plan_path(log_dir: str, plan_date: str) -> str:
    return os.path.join(log_dir, f"plan-{plan_date.replace('-', '')}.json")


def save_plan(log_dir: str, plan: dict) -> str:
    # plan_date가 경로 조각이면 계획 파일이 log_dir 밖으로
    # 나가 독자가 못 본다. 날짜 형식을 먼저 고정한다.
    plan_date = plan.get("plan_date") if isinstance(plan, dict) else None
    if _valid_date_str(plan_date) != plan_date or plan_date is None:
        raise ValueError(f"plan_date 형식이 아닙니다: {plan_date!r}")
    os.makedirs(log_dir, exist_ok=True)
    path = plan_path(log_dir, plan_date)
    # 예측 가능한 tmp 이름은 심볼릭 링크 선점으로 임의 파일을
    # 덮을 수 있다(write-ahead 감사 탐침). 고유 이름+O_EXCL로
    # 새로 만든 정규 파일에만 쓴다.
    tmp = f"{path}.tmp-{os.getpid()}-{uuid.uuid4().hex}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                 | getattr(os, "O_NOFOLLOW", 0), 0o644)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(sanitize_nonfinite(plan), f,
                      ensure_ascii=False, indent=1,
                      allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)  # 중단돼도 반쪽 파일이 남지 않는다
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    if os.name != "nt":
        dir_fd = os.open(log_dir, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    return path


def load_plan(log_dir: str | None, plan_date: str) -> dict | None:
    # 날짜 형식이 깨졌으면 경로 조각으로 log_dir 밖을 읽지 않는다.
    # dict가 아닌 JSON은 그대로 반환한다: 호출부(daily/intraday)가
    # "계획 파일은 있는데 깨졌다"와 "계획 없음"을 구분한다.
    if not log_dir or _valid_date_str(plan_date) != plan_date:
        return None
    path = plan_path(log_dir, plan_date)
    if not os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            plan = json.load(f)
    except (OSError, ValueError):
        return None
    return plan


class PlanLockUnavailable(RuntimeError):
    """계획 잠금을 얻지 못함. 주문하지 않고 기록만 남긴다(fail-closed)."""


def plan_lock_path(log_dir: str, plan_date: str) -> str:
    """계획 파일 단위 잠금 파일 경로. 같은 계획이면 작업 종류와
    무관하게 같은 잠금을 공유한다(장중/마감 작업 겹침 방지)."""
    return plan_path(log_dir, plan_date) + ".lock"


@contextmanager
def _file_lock(path: str, timeout: float = 0.0):
    """프로세스 간 배타 잠금. Windows는 msvcrt, 그 외는 fcntl.

    O_CREAT|O_EXCL 잠금 파일과 달리 OS 잠금은 프로세스가 죽으면
    자동 해제돼 stale 잠금 파일 처리가 필요 없다. 잠금 파일 자체는
    지우지 않는다. 지우면 지운 쪽과 새로 만든 쪽이 서로 다른
    파일에 잠금을 걸어 배제가 깨진다. timeout=0이면 한 번만
    시도하고 실패 시 PlanLockUnavailable을 던진다. 재진입 불가:
    같은 프로세스에서 같은 잠금을 다시 잡으려 해도 실패한다.
    """
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR
                 | getattr(os, "O_NOFOLLOW", 0), 0o644)
    # NaN/inf 타임아웃은 마감 비교가 깨져 무한 대기가 된다.
    # 깨진 값은 한 번만 시도하는 0으로 본다(fail-closed).
    timeout_f = _finite_float(timeout)
    deadline = _time.monotonic() + max(
        0.0, timeout_f if timeout_f is not None else 0.0)
    try:
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    if os.fstat(fd).st_size == 0:
                        os.write(fd, b"\0")  # 잠글 바이트를 만든다
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as e:
                remaining = deadline - _time.monotonic()
                if remaining <= 0:
                    raise PlanLockUnavailable(
                        f"계획 잠금 획득 실패({path}): {e}") from e
                _time.sleep(min(0.05, remaining))
        try:
            yield path
        finally:
            try:
                if os.name == "nt":
                    import msvcrt
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass  # fd를 닫으면 OS가 해제한다
    finally:
        os.close(fd)


@contextmanager
def plan_file_lock(log_dir: str, plan_date: str, timeout: float = 0.0):
    """계획 파일(plan-YYYYMMDD.json) 단위 프로세스 간 잠금."""
    with _file_lock(plan_lock_path(log_dir, plan_date),
                    timeout=timeout) as path:
        yield path


def _memory_plan_lock_path(plan: dict) -> str:
    """계획 파일 없이 메모리로만 호출될 때의 잠금 경로.

    실제 운영 호출부(intraday_check)는 log_dir를 넘겨 계획 파일
    단위 잠금을 쓴다. 파일이 없는 호출(테스트 등)도 같은 계획
    내용이면 같은 잠금을 공유하게 체크섬으로 키를 만든다. 다만
    공유 파일 상태가 없어 순차 실행의 낡은 사본까지는 막지
    못하므로, 실제 주문 경로는 반드시 log_dir를 넘겨야 한다.
    """
    raw_items = plan.get("items")
    key = json.dumps(
        {"plan_date": str(plan.get("plan_date")),
         "checksum": str(plan.get("checksum")),
         "items": [{k: (i.get(k) if isinstance(i, dict) else None)
                    for k in ("stock_code", "planned_amount_krw",
                              "tranche")}
                   for i in raw_items] if isinstance(raw_items, list)
         else []},
        ensure_ascii=False, sort_keys=True, default=str)
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    return os.path.join(tempfile.gettempdir(),
                        f"opendart-plan-{digest}.lock")


def load_staged_state(log_dir: str | None, before_date: str) -> dict:
    """과거 계획 파일에서 분할 나머지가 남은 종목을 읽는다.

    1차 분할 주문이 접수(accepted, 옛 기록 executed)된 종목만 나머지가 남는다.
    접수만으로 체결을 단정하지 않으며, 2차는 실제 보유 확인을 다시 거친다.
    실행되지 않은 계획(만료/건너뜀/dry-run)은 나머지를 만들지
    않는다. 2차 실행이나 취소 기록이 있으면 상태가 지워진다.
    """
    state: dict[str, dict] = {}
    if not log_dir or not os.path.isdir(log_dir) \
            or _valid_date_str(before_date) != before_date:
        return state
    for name in sorted(os.listdir(log_dir)):
        if not (name.startswith("plan-") and name.endswith(".json")):
            continue
        if name[5:13] >= before_date.replace("-", ""):
            continue
        try:
            with open(os.path.join(log_dir, name), encoding="utf-8") as f:
                plan = json.load(f)
        except (OSError, ValueError):
            # 읽지 못한 계획에 2차 접수가 있었는지 알 수 없다. 이전
            # 나머지를 살려 두면 2차를 다시 사게 되므로 버린다(fail-closed).
            state.clear()
            continue
        if not isinstance(plan, dict):
            state.clear()  # dict 아닌 계획은 읽지 못한 것과 같다
            continue
        if str(plan.get("plan_date") or "") >= before_date:
            continue
        if not verify_plan(plan):
            # 체크섬이 어긋난 계획은 나머지를 만들지 않을 뿐 아니라, 그
            # 안의 2차 기록도 믿을 수 없으니 이전 나머지도 버린다
            # (필드 수정·체크섬 필드 변경 배포 후 2차 재매수 방지).
            state.clear()
            continue
        epoch_state = _plan_epoch_state(plan)
        if epoch_state is False:
            continue  # 초기화 전 옛 계좌 계획은 나머지를 만들지 않는다
        if epoch_state is None:
            # 초기화 이후인지 증명할 수 없는 계획(v2 created_at
            # 손상, 전이 상한을 넘긴 v1 등) 안의 소비·취소 기록을
            # 믿을 수 없어 이전 나머지도 버린다(fail-closed).
            state.clear()
            continue
        # 구조가 깨진 계획(비-list/비-dict 행, 읽을 수 없는 금액,
        # 차수 bool 등)은 그 안의 소비·취소 기록을 믿을 수 없어
        # 이전 나머지도 버린다. v1 체크섬은 remaining_after 등을
        # 덮지 않으므로 체크섬 통과만으로 필드 형식이 보장되지 않는다.
        items = plan.get("items")
        cancelled = plan.get("cancelled_staged")
        if (items is not None and not isinstance(items, list)) \
                or (cancelled is not None
                    and not isinstance(cancelled, list)):
            state.clear()
            continue
        broken = False
        for c in cancelled or []:
            if not isinstance(c, dict) \
                    or not isinstance(c.get("stock_code"), str):
                broken = True
                break
            state.pop(c["stock_code"], None)
        if broken:
            state.clear()
            continue
        for item in items or []:
            if not isinstance(item, dict):
                broken = True
                break
            code = item.get("stock_code")
            status = item.get("status")
            tranche = item.get("tranche")
            carry = _money_int(item.get("remaining_after_krw", 0))
            if not isinstance(code, str) or not code \
                    or type(tranche) is not int or tranche not in (1, 2) \
                    or carry is None or carry < 0:
                broken = True
                break
            if tranche == 1:
                # 1차는 접수돼야만 나머지가 생긴다(미실행 1차는 다음 날 새 판단).
                if status not in ("accepted", "executed") or carry <= 0:
                    continue
            else:
                # 2차가 계획된 날 1차 나머지는 소비된다. planned 몫은 결과
                # (접수/건너뜀/만료/ordering)와 무관하게 되살리지 않는다:
                # 건너뜀은 취소, ordering은 체결 미상이라 재계획하면 중복 주문.
                # 이월은 현금 축소분 remaining_after뿐이다.
                if carry <= 0:
                    state.pop(code, None)
                    continue
            target = _money_int(item.get("target_amount_krw"))
            staged_cancelled = _money_int(
                item.get("staged_cancelled_krw", 0))
            if target is None or staged_cancelled is None \
                    or staged_cancelled < 0 \
                    or target - staged_cancelled <= 0 \
                    or carry > target - staged_cancelled:
                # 나머지가 목표를 넘으면 다음 날 초과 매수가 된다.
                broken = True
                break
            state[code] = {
                # 2차에서 경고 제한으로 취소된 몫은 목표에서 뺀다. 그래야
                # 다음 날 build_plan의 already(목표-나머지)가 실제 매수액이다.
                "target_amount_krw": target - staged_cancelled,
                "remaining_amount_krw": carry,
                "first_date": item.get("first_date")
                              or plan.get("plan_date"),
            }
        if broken:
            state.clear()
    return state

def _to_kst_time(value: time) -> time:
    """시간대가 붙은 시각을 KST 벽시계로 바꾼다. naive는 그대로."""
    offset = value.utcoffset() if value.tzinfo is not None else None
    if offset is None:
        return value.replace(tzinfo=None)
    minutes = (value.hour * 60 + value.minute
               - int(offset.total_seconds() // 60) + 9 * 60) % (24 * 60)
    return time(minutes // 60, minutes % 60, value.second,
                value.microsecond)


def _parse_time(value) -> time:
    """실행 판정 시각(KST 벽시계). 시간대 붙은 입력은 KST로 변환.

    naive 입력은 KST로 본다(호출부 규약). UTC 10:00을 그대로
    10:00으로 읽으면 19시 KST에 실행 창이 열린 것으로 판정한다.
    읽을 수 없는 값은 ValueError(호출부가 매수를 막는다).
    """
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(KST).time()
        return value.time()
    if isinstance(value, time):
        return _to_kst_time(value)
    text = str(value).strip()
    for fmt in ("%H:%M:%S", "%H:%M"):
        try:
            return datetime.strptime(text, fmt).time()
        except ValueError:
            continue
    try:
        return _to_kst_time(time.fromisoformat(text))
    except ValueError:
        pass
    raise ValueError(f"시각 형식이 아닙니다: {value!r}")


def evaluate_item(item: dict, now, quote: dict | None = None,
                  urgent_block_reason: str | None = None,
                  down_pct: float = SAFETY_GATE_DOWN_PCT,
                  up_pct: float = SAFETY_GATE_UP_PCT,
                  disclosure_unverified_reason: str | None = None) -> dict:
    """계획 항목 하나의 장중 판정: EXECUTE / WAIT / SKIP만 낸다.

    quote: {price, change_pct} 현재가와 전일 대비 등락률(%).
    urgent_block_reason: 장중 확인된 긴급 차단 사유(critical/
    distress 전환, 아침 이후 새 공시). 있으면 시간과
    무관하게 SKIP한다. 15:00 강제 실행도 안전 게이트(당일
    -5%/+7%, 새 공시 긴급 차단, 조회 실패)를 풀지 못한다.
    down_pct/up_pct는 그림자 실험이 같은 판정 로직으로 다른
    임계값을 재생하기 위한 인자다. 기본값이 실주문 규칙이며,
    실주문 경로는 이 인자를 넘기지 않는다.
    disclosure_unverified_reason: 장중 OpenDART 직접 조회로 당일
    공시를 확인하지 못한 사유. 있으면 실행하지 않는다. 강제
    실행 시각 전에는 다음 장중 점검에서 다시 확인할 수 있게
    대기하고, 강제 실행 시각 이후에도 미확인이면 건너뛴다.
    """
    now_t = _parse_time(now)
    if not isinstance(item, dict):
        return {"action": "SKIP", "reason_code": "item_broken",
                "reasons": ["계획 항목이 dict가 아니라 건너뜀"]}
    if item.get("status") != "pending":
        return {"action": "SKIP", "reason_code": "already_done",
                "reasons": [f"이미 처리된 계획(status={item.get('status')})"]}
    if urgent_block_reason:
        return {"action": "SKIP", "reason_code": "urgent_block",
                "reasons": [f"장중 긴급 차단으로 건너뜀: {urgent_block_reason}"]}
    if disclosure_unverified_reason:
        if now_t > WINDOW_END:
            return {"action": "SKIP", "reason_code": "window_expired",
                    "reasons": [f"실행 창 종료({WINDOW_END:%H:%M}) 후라 계획 만료"]}
        if now_t >= FORCE_AT:
            return {"action": "SKIP",
                    "reason_code": "disclosure_unverified_at_force",
                    "reasons": [f"당일 공시 미확인으로 강제 실행에서도 건너뜀"
                                f"(fail-closed): {disclosure_unverified_reason}"]}
        return {"action": "WAIT", "reason_code": "disclosure_unverified",
                "reasons": [f"당일 공시 미확인으로 매수 차단, 다음 장중 점검에서 "
                            f"재확인 대기(fail-closed): "
                            f"{disclosure_unverified_reason}"]}
    if now_t < WINDOW_START:
        return {"action": "WAIT", "reason_code": "before_window",
                "reasons": [f"실행 창({WINDOW_START:%H:%M}~{WINDOW_END:%H:%M}) "
                            "시작 전이라 대기"]}
    if now_t > WINDOW_END:
        return {"action": "SKIP", "reason_code": "window_expired",
                "reasons": [f"실행 창 종료({WINDOW_END:%H:%M}) 후라 계획 만료"]}
    price, change = _quote_fields(quote)
    # 조회 실패도 안전 게이트다. 현재가나 등락률을 모르면 게이트
    # 통과를 확인할 수 없어 실행하지 않는다. 강제 실행도 못 푼다.
    # NaN 등락률은 게이트 비교가 전부 False라 조회 실패로 취급하지
    # 않으면 EXECUTE로 새고, inf/파싱 불가 값도 마찬가지다.
    if price is None or change is None:
        missing = "현재가" if price is None else "등락률"
        if now_t >= FORCE_AT:
            return {"action": "SKIP",
                    "reason_code": "quote_unavailable_at_force",
                    "reasons": [f"강제 실행 시각까지 {missing} 조회 실패"
                                "(없음/비유한/파싱 불가)로 "
                                "안전 게이트를 통과하지 못해 건너뜀"
                                "(fail-closed, 강제 실행이 게이트를 풀지 못함)"]}
        return {"action": "WAIT", "reason_code": "quote_unavailable",
                "reasons": [f"{missing} 조회 실패(없음/비유한/파싱 불가)로 "
                            "안전 게이트 확인 불가, 대기"]}
    down = _finite_float(down_pct)
    up = _finite_float(up_pct)
    # 임계값 자체가 깨졌으면 게이트 통과를 증명할 수 없어 차단한다.
    gated = (down is None or up is None
             or change <= down or change >= up)
    if gated:
        # 사유 문구는 검증된 임계값으로 쓴다. 원본이 문자열/None이면
        # 서식 지정이 크래시해 차단 판정 자체가 사라진다.
        gate_text = (f"{down if down is not None else '?'}%/"
                     f"{up:+}%" if up is not None else
                     f"{down if down is not None else '?'}%/?%")
        if now_t >= FORCE_AT:
            return {"action": "SKIP",
                    "reason_code": "safety_gate_at_force",
                    "reasons": [f"당일 등락 {change:+.2f}%가 안전 게이트"
                                f"({gate_text})"
                                "에 걸려 강제 실행에서도 건너뜀"
                                "(강제 실행이 게이트를 풀지 못함)"]}
        return {"action": "WAIT", "reason_code": "safety_gate_wait",
                "reasons": [f"당일 등락 {change:+.2f}%가 안전 게이트"
                            f"({gate_text})"
                            "에 걸려 대기"]}
    if now_t >= FORCE_AT:
        return {"action": "EXECUTE", "reason_code": "forced_execution",
                "reasons": [f"{FORCE_AT:%H:%M} 강제 실행(안전 게이트 통과)"]}
    return {"action": "EXECUTE", "reason_code": "conditions_met",
            "reasons": ["실행 창 안, 안전 게이트 통과"]}


def gate_shadow_verdicts(item: dict, now, quote: dict | None = None,
                         urgent_block_reason: str | None = None,
                         disclosure_unverified_reason: str | None = None) -> dict:
    """그림자 조합 9개의 가상 판정(기록 전용, 주문에 영향 없음).

    실제 항목이 이미 실행/건너뜀 상태여도 pending으로 놓고
    판정한다. 실주문보다 엄격한 조합이 그날 늦게 회복해
    진입했을지를 재생으로 볼 수 있어야 하기 때문이다. 실제
    상태는 실행 기록의 action/order_status가 따로 남긴다.
    gated는 등락률이 그 조합 임계값을 넘었는지 여부로,
    등락률을 모르면 None이다.
    """
    probe = dict(item, status="pending") if isinstance(item, dict) \
        else {"status": "pending"}
    _price, change = _quote_fields(quote)
    combos = []
    for down in GATE_SHADOW_DOWN_PCTS:
        for up in GATE_SHADOW_UP_PCTS:
            v = evaluate_item(probe, now, quote, urgent_block_reason,
                              down_pct=down, up_pct=up,
                              disclosure_unverified_reason=(
                                  disclosure_unverified_reason))
            combos.append({
                "down_pct": down,
                "up_pct": up,
                "action": v["action"],
                "reason_code": v["reason_code"],
                "gated": (None if change is None else bool(
                    change <= down or change >= up)),
                "is_live": down == SAFETY_GATE_DOWN_PCT
                           and up == SAFETY_GATE_UP_PCT,
            })
    return {"version": GATE_SHADOW_VERSION, "combos": combos}


_EPOCH_DT = datetime.fromisoformat(ACCOUNT_EPOCH)
_EPOCH_TZ = _EPOCH_DT.tzinfo


def _parse_ts_or_none(value):
    """ISO 시각을 시간대 포함 datetime으로. 못 읽으면 None.

    naive 시각은 계정 기준과 같은 KST로 본다. UTC로 보면 손으로
    쓴 대조 기록이 9시간 늦게 읽혀 주문 전 대조가 주문 뒤 대조로
    둔갑한다(클로드 재검수). 못 읽는 시각을 가장 이른 값으로
    바꾸면 깨진 불명 매수가 과거 대조로 해제되고(재검수 H1),
    가장 늦은 값으로 바꾸면 깨진 대조가 해제 증거가 되므로,
    읽을 수 없음 자체를 None으로 남겨 양쪽 다 fail-closed로
    처리한다.
    """
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str) and value.strip():
        try:
            dt = datetime.fromisoformat(value.strip())
        except ValueError:
            return None
    else:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=_EPOCH_TZ)


# 주문이 이미 나갔음을 보여 주는 계획 항목 필드. status가
# pending인데 이 증거가 있으면 accepted/ordering에서 상태만
# 되돌린 것으로 보고 재주문하지 않는다(재검수 H2). status는
# 체크섬 밖이라 상태만 되돌리면 체크섬이 유지된 채 두 번
# 주문하게 된다.
_ORDER_EVIDENCE_FIELDS = (
    "accepted_at", "accepted_qty", "ord_no",
    "ordering_at", "ordering_qty",
)


def _order_evidence_fields(item: dict) -> list[str]:
    return [f for f in _ORDER_EVIDENCE_FIELDS
            if item.get(f) is not None and item.get(f) != ""
            and item.get(f) is not False]


def load_unresolved_buy_codes(log_dir: str | None) -> set[str]:
    """대조 전 불명 매수 종목 집합(재실행에서도 확인, 감사 E').

    불명 매수가 하나라도 남아 있으면 현금이 이미 쓰였을 수 있어
    남은 신규 매수를 중단한다. 해제는 reconciliation 기록으로만.
    손상 JSONL 행(파싱 불가·dict 아님)이나 읽기 실패가 있으면
    그 행이 불명 매수였을 가능성을 배제할 수 없어
    "__log_unreadable__" 표시를 넣어 신규 매수를 중단한다
    (챗지피티 재검수 H5). 중단 판정은 영구 SKIP이 아니라
    재판정 가능 대기(WAIT)다(_execute_plan_locked). 빈 줄만
    건너뛴다.
    """
    codes: set[str] = set()
    if not log_dir or not os.path.isdir(log_dir):
        return codes
    try:
        names = sorted(os.listdir(log_dir))
    except OSError:
        return {"__log_unreadable__"}
    records = []
    for name in names:
        if not ((name.startswith("decisions-")
                 or name.startswith("intraday-"))
                and name.endswith(".jsonl")):
            continue
        if log_file_before_account_epoch(name):
            continue  # 초기화 전 옛 계좌 파일은 중단 근거 아님
        try:
            with open(os.path.join(log_dir, name), encoding="utf-8") as f:
                lines = f.readlines()
        except FileNotFoundError:
            continue
        except (OSError, UnicodeError):
            codes.add("__log_unreadable__")
            continue
        for idx, line in enumerate(lines):
            if not line.strip():
                continue
            try:
                r = json.loads(line)
            except ValueError:
                codes.add("__log_unreadable__")
                continue
            if not isinstance(r, dict):
                codes.add("__log_unreadable__")
                continue
            ts = _parse_ts_or_none(r.get("run_at"))
            if ts is not None:
                if ts >= _EPOCH_DT:
                    records.append((name, idx, ts, r))
            else:
                # 시각을 못 읽는 기록은 날짜가 초기화보다 확실히
                # 이전일 때만 옛 기록으로 버린다. 초기화 당일이거나
                # 날짜까지 깨졌으면 초기화 이후 기록일 수 있어
                # 버리지 않는다(깨진 불명 매수가 사라지면 현금
                # 재사용이 열린다).
                rec_date = _valid_date_str(r.get("date"))
                if rec_date is None or rec_date >= ACCOUNT_EPOCH[:10]:
                    records.append((name, idx, None, r))
    # 깨진 시각 기록은 해제 증거로도, 해제 대상 판정으로도 쓰지
    # 않는다(재검수 H1·클로드 정렬 지적의 확정 방향):
    # - 시각을 못 읽는 대조 기록은 날짜가 뒤여도 해제하지 못한다.
    #   수동으로 run_at을 바로잡은 대조 기록이 필요하다.
    # - 시각을 못 읽는 불명 매수는 어떤 대조로도 해제되지 않고
    #   수동 확인 전까지 보류로 남는다.
    # 정상 시각 기록끼리는 기존 동작(시각 순서대로 뒤 대조만
    # 해제)을 유지한다. 문자열 정렬은 오프셋이 섞인 기록의
    # 순서를 뒤집으므로 파싱한 시각으로 정렬한다.
    broken_unresolved: set[str] = set()
    for _n, _i, ts, r in sorted(
            records,
            key=lambda x: (x[2] is None, x[2] or _EPOCH_DT,
                           x[0], x[1])):
        code = r.get("stock_code")
        is_resolution = is_reconciliation_resolution(r) \
            and r.get("order_side") == "buy"
        if not isinstance(code, str) or not code:
            # 종목코드를 읽을 수 없는 불명 매수/대조 기록은 어느
            # 종목의 현금인지 알 수 없어 손상 로그와 같이 중단한다.
            if is_resolution or needs_reconciliation(r, "buy"):
                codes.add("__log_unreadable__")
            continue
        if is_resolution:
            if ts is not None and code not in broken_unresolved:
                codes.discard(code)
        elif needs_reconciliation(r, "buy"):
            codes.add(code)
            if ts is None:
                broken_unresolved.add(code)
    # 로그 기록 전에 죽으면 불명 매수는 계획 파일 ordering으로만
    # 남는다. ordering 항목도 대조 전 불명으로 세어 재실행·익일
    # 현금 재사용을 막는다(재검수 H1/H5). 해제는 위와 같은
    # reconciliation 기록으로만 하며, 계획 파일 자체는 고치지
    # 않으므로 해제된 종목은 codes에서 이미 빠진 뒤 다시 넣지
    # 않도록 해제 집합을 따로 본다.
    resolved_at = {}
    for _n, _i, ts, r in records:
        code = r.get("stock_code")
        if ts is not None and isinstance(code, str) and code \
                and is_reconciliation_resolution(r) \
                and r.get("order_side") == "buy":
            if code not in resolved_at or ts > resolved_at[code]:
                resolved_at[code] = ts
    for name in names:
        if not (name.startswith("plan-") and name.endswith(".json")):
            continue
        try:
            with open(os.path.join(log_dir, name), encoding="utf-8") as f:
                plan = json.load(f)
        except (OSError, ValueError):
            codes.add("__plan_unreadable__")  # 못 읽으면 halt(fail-closed)
            continue
        if not isinstance(plan, dict):
            codes.add("__plan_unreadable__")
            continue
        # v1 체크섬 계획만 plan_date로 판정한다(created_at 변조로
        # 초기화 전 계획이 되살아나는 경로 차단). 체크섬이 없거나
        # 깨진 계획도 ordering 증거는 버리지 않으므로 기존대로
        # created_at으로 판정한다.
        if _checksum_kind(plan) == "v1":
            epoch_state = _plan_epoch_state(plan)
            if epoch_state is False:
                continue  # 확실히 초기화 전 v1 계획
        else:
            epoch_state = True if after_account_epoch(
                plan.get("created_at"), None) else None
        if epoch_state is None:
            # created_at이 깨진 최근 계획은 초기화 전으로 단정할
            # 수 없다. ordering 증거를 버리지 않게 halt한다
            # (챗지피티 최종 재검수 H1). 파일명 날짜가 초기화
            # 날짜보다 확실히 이전일 때만 옛 계획으로 건너뛴다.
            file_date = name[5:13]
            if file_date.isdigit() and file_date >= \
                    ACCOUNT_EPOCH[:10].replace("-", ""):
                codes.add("__plan_unreadable__")
            continue
        plan_items = plan.get("items")
        if not isinstance(plan_items, list):
            # items가 없거나 None인 계획은 손상이다. ordering
            # 증거가 숨어 있을 수 있어 중단한다(검수 H5).
            codes.add("__plan_unreadable__")
            continue
        for item in plan_items:
            if not isinstance(item, dict):
                codes.add("__plan_unreadable__")
                continue
            status = item.get("status")
            if not isinstance(status, str) \
                    or status not in _KNOWN_PLAN_ITEM_STATUSES:
                # "orderin" 같은 알 수 없는 상태는 ordering의
                # 손상일 수 있어 불명 매수 중단 쪽으로 본다(검수
                # H5). list/dict status는 집합 조회가 TypeError로
                # 전체를 크래시시키므로 문자열인지 먼저 본다
                # (재검수 M1). status는 체크섬에 넣지 않는다:
                # 실행 중 상태 전이마다 체크섬이 바뀌고 기존 계획
                # 파일 호환이 깨지는 설계 변경이라 최소 방어만 한다.
                codes.add("__plan_unreadable__")
                continue
            if status == "pending" and _order_evidence_fields(item):
                # accepted/ordering 증거가 남은 pending은 상태만
                # 되돌린 것으로 보고 대조 보류에 넣는다(재검수
                # H2). 대조 기록만으로는 풀리지 않고, 사람이
                # 실제 상태를 확인해 status를 바로잡아야 한다.
                code = item.get("stock_code")
                if isinstance(code, str) and code:
                    codes.add(code)
                else:
                    codes.add("__plan_unreadable__")
                continue
            if status == "ordering":
                code = item.get("stock_code")
                if not isinstance(code, str) or not code:
                    # 어느 종목 주문인지 몰라도 현금은 쓰였을 수 있다.
                    codes.add("__plan_unreadable__")
                    continue
                # 대조 해제는 그 주문 시도(ordering_at)보다 뒤의
                # 대조만 유효하다. 계획 생성 뒤·주문 전 대조가
                # 새 ordering 보류를 해제하면 현금 재사용이
                # 열린다(챗지피티 검수 H1). ordering_at을 못
                # 읽으면 깨진 시각 불명 매수와 같은 규칙으로
                # 대조로 해제되지 않고 수동 확인 전까지 남는다.
                ordering_ts = _parse_ts_or_none(item.get("ordering_at"))
                resolved_ts = resolved_at.get(code)
                if ordering_ts is None or resolved_ts is None \
                        or resolved_ts <= ordering_ts:
                    codes.add(code)
    return codes


def _block_reason(mapping, code, broken_reason: str):
    """종목별 차단 사유 dict 조회. dict가 아니면 전부 차단으로 본다.

    긴급 차단/공시 미확인 목록이 깨진 형식이면 어느 종목이
    차단인지 알 수 없어 차단을 풀지 않는다(fail-closed). 키가
    있는데 사유가 None/빈 문자열인 경우도 차단이다: 값의
    truthiness로 판정하면 차단 목록에 오른 종목이 우회한다
    (검수 H3).
    """
    if mapping is None:
        return None
    if not isinstance(mapping, dict):
        return broken_reason
    if code not in mapping:
        return None
    reason = mapping[code]
    return reason if reason else broken_reason


def _execute_plan_locked(plan: dict, now, quotes: dict | None = None,
                         execute: bool = False, client=None,
                         urgent_blocks: dict | None = None,
                         run_date: str | None = None,
                         run_at: str | None = None,
                         available_cash_krw: int | None = None,
                         persist_plan=None,
                         disclosure_unverified: dict | None = None,
                         unresolved_buy_codes: set[str] | None = None
                         ) -> list[dict]:
    """잠금을 잡은 상태에서만 부르는 실행 본체(execute_plan 참조).

    plan 항목 상태는 제자리에서 갱신된다(accepted/skipped 등).
    금액은 계획 금액을 넘기지 않고, 계획에 없는 종목은 만들지
    않으며, 체크섬이 어긋나면 전체를 거부한다. dry-run에서는
    주문하지 않고 상태도 바꾸지 않아 이후 실제 실행이 가능하다.
    persist_plan(plan) 콜백이 있으면 주문 전에 ordering 상태를
    먼저 저장한다. 저장에 실패하면 주문하지 않는다(fail-closed).
    disclosure_unverified: {종목코드: 사유} 당일 공시를 장중 직접
    조회로 확인하지 못한 종목. 해당 계획은 실행하지 않는다.
    """
    quotes = quotes if isinstance(quotes, dict) else {}
    run_date = run_date or plan.get("plan_date")
    run_at = run_at or datetime.now().astimezone().isoformat(timespec="seconds")
    # 판정 시각을 따로 남긴다. run_at은 실행 시작 시각이라 시세·공시
    # 조회 뒤 판정 시각과 15:00 경계를 사이에 두고 갈릴 수 있고,
    # 게이트 그림자 재생 분석은 판정 시각으로 대조해야 한다.
    try:
        verdict_at = f"{run_date}T{_parse_time(now).isoformat()}+09:00"
    except (TypeError, ValueError):
        verdict_at = None
    if execute:
        if client is None:
            raise RuntimeError("--execute에는 키움 클라이언트가 필요합니다.")
        # mock="false" 같은 truthy 문자열이 모의 확인을 통과하면
        # 안 된다. 정확히 True일 때만 모의로 본다. 실제
        # KiwoomClient는 mock=True(bool)로 고정되고 KIWOOM_MOCK이
        # "1"이 아니면 생성 자체가 거부되므로(kiwoom_client.py),
        # 1/"true" 거부가 실제 하루를 잃게 하지 않는다.
        if getattr(client, "mock", False) is not True:
            raise RuntimeError("실계좌 주문은 비활성화되어 있습니다(모의투자만 허용).")

    # 실행 시점 현금 상한: 계획이 아침에 만들어졌어도 지금 주문가능
    # 현금을 넘는 주문은 내지 않는다. 남은 현금을 순서대로 차감한다.
    # 깨진 현금 값(NaN/inf/음수/bool/문자열)은 0으로 본다.
    # float 현금을 그대로 쓰면 수량이 float가 된다.
    cash_unknown = False
    if available_cash_krw is None:
        cash_remaining = None
    else:
        cash_int = _money_int(available_cash_krw)
        cash_remaining = max(0, cash_int) if cash_int is not None else 0
    if execute and cash_remaining is None:
        cash_detail = getattr(client, "cash_detail", None) \
            if client is not None else None
        if callable(cash_detail):
            try:
                # 아침 계획과 같은 현금 함수(D+2/미수불가 기준).
                # 반환값을 그대로 믿지 않고 정규화한다: None이면
                # 상한 없음, float면 float 수량, 문자열이면 크래시가
                # 된다(검수 클로드 높음).
                cash_int = _money_int(
                    allocatable_cash_from_detail(cash_detail()))
                cash_remaining = max(0, cash_int) \
                    if cash_int is not None else 0
            except Exception:
                cash_remaining = 0  # 현금을 모르면 사지 않는다(fail-closed)
        else:
            # 현금 조회 기능 자체가 없으면 무제한으로 사지 않고
            # 보류한다(검수 M4). 실제 키움 클라이언트는
            # cash_detail을 항상 가진다.
            cash_unknown = True
            cash_remaining = 0
    plan_ok = verify_plan(plan)
    date_ok = plan.get("plan_date") == run_date
    # 계정 초기화 전 계획은 같은 날짜라도 실행하지 않는다.
    # 초기화 이후임을 증명할 수 없으면 차단한다(v1은 plan_date로
    # 판정, _plan_epoch_state 참조).
    epoch_ok = _plan_epoch_state(plan) is True
    # 판정 시각(now)이 datetime이면 그 날짜(KST)도 실행 날짜와
    # 같아야 한다. 시각만 보고 날짜를 버리면 내일 11시 판정으로
    # 오늘 계획이 실행된다.
    run_day = _valid_date_str(run_date)
    now_day = None
    if isinstance(now, datetime):
        now_day = (now.astimezone(KST) if now.tzinfo is not None
                   else now).date().isoformat()
    now_date_ok = now_day is None or now_day == run_day
    # 불명 매수가 남아 있으면 남은 신규 매수를 중단한다(E').
    # 기준가 현금 유보는 체결가보다 작을 수 있어 중단으로 한다.
    halt_new_buys = bool(unresolved_buy_codes)
    # 손상 JSONL·읽기 실패(H5)는 불명 매수 대조와 구분한다.
    # 어느 쪽이든 영구 SKIP이 아니라 pending을 남기는 WAIT다.
    log_unreadable_halt = bool(unresolved_buy_codes) and (
        "__log_unreadable__" in unresolved_buy_codes
        or "__plan_unreadable__" in unresolved_buy_codes)
    halt_reason = (
        "로그/계획 파일을 읽을 수 없어(손상 JSONL·읽기 실패) "
        "불명 매수 여부를 확인할 수 없으므로 신규 매수를 "
        "중단하고 재판정 대기로 둠(fail-closed)"
        if log_unreadable_halt else
        "접수 여부 불명 매수가 대조 전이라 남은 신규 "
        "매수를 중단함(현금 재사용 방지)")
    records: list[dict] = []
    raw_items = plan.get("items")
    seen_codes: set[str] = set()
    for raw_item in raw_items if isinstance(raw_items, list) else []:
        # 깨진 항목 하나가 나머지 항목 실행까지 죽이지 않게 격리한다.
        item = raw_item if isinstance(raw_item, dict) else {}
        raw_code = item.get("stock_code")
        code = raw_code if isinstance(raw_code, str) and raw_code \
            else None
        duplicate = code is not None and code in seen_codes
        if code is not None:
            seen_codes.add(code)
        urgent_reason = _block_reason(
            urgent_blocks, code, "긴급 차단 목록 형식 오류로 차단")
        disclosure_reason = _block_reason(
            disclosure_unverified, code,
            "공시 미확인 목록 형식 오류로 미확인 처리")
        # 기록에는 검증된 시세만 남긴다. NaN/inf/파싱 불가 값은
        # None으로 바꿔 게이트 차단 사유와 기록이 어긋나지 않고
        # JSONL에 비표준 NaN 토큰이 남지 않게 한다.
        quote_price, quote_change = _quote_fields(
            quotes.get(code) if code else None)
        record = {
            "record_type": "execution",
            "date": run_date,
            "run_at": run_at,
            "verdict_at": verdict_at,
            "plan_checksum": plan.get("checksum"),
            "urgent_block_reason": urgent_reason,
            "plan_date": plan.get("plan_date"),
            "stock_code": code,
            "corp_name": item.get("corp_name"),
            "band": item.get("band"),
            "tranche": item.get("tranche"),
            "target_amount_krw": item.get("target_amount_krw"),
            "planned_amount_krw": item.get("planned_amount_krw"),
            "remaining_after_krw": item.get("remaining_after_krw"),
            "action": None,
            "reason_code": None,
            "reasons": [],
            "current_price": quote_price,
            "change_pct": quote_change,
            "order_qty": None,
            "ordered": False,
            **not_submitted_fields("buy"),
            "order_status": None,
            "order_error": None,
            "ord_no": None,
            "disclosure_unverified_reason": disclosure_reason,
            # dry-run 관측은 그림자 표본이 아니다(관측 주기가
            # 정규 실행과 달라 진입 시점을 만들 수 있다).
            "dry_run": not execute,
        }
        # pending인데 주문 증거가 있으면 상태만 되돌린 것으로
        # 보고 재주문하지 않는다(재검수 H2). SKIP으로 소멸시키지
        # 않고 WAIT·수동 대조 보류로 남겨 사람이 실제 상태를
        # 확인해 status를 바로잡을 수 있게 한다. 체크섬/날짜
        # 검사보다 먼저 본다: 그 검사들의 SKIP이 pending을
        # skipped로 덮으면 증거 신호가 사라진다.
        evidence_fields = _order_evidence_fields(item) \
            if item.get("status") == "pending" else []
        if evidence_fields:
            verdict = {
                "action": "WAIT",
                "reason_code": "pending_with_order_evidence",
                "reasons": [
                    "pending 항목에 주문 증거("
                    + ", ".join(evidence_fields)
                    + ")가 남아 있어 이미 주문이 나간 것으로 보고 "
                    "재주문을 차단함(수동 대조 보류, fail-closed)"]}
        elif not plan_ok:
            verdict = {"action": "SKIP", "reason_code": "plan_tampered",
                       "reasons": ["계획 체크섬 불일치로 전체 실행 거부"
                                   "(금액 수정/종목 추가 방지)"]}
        elif not epoch_ok:
            verdict = {"action": "SKIP", "reason_code": "plan_before_epoch",
                       "reasons": ["계정 초기화 이전에 만든 계획이라 실행 거부"]}
        elif not date_ok:
            verdict = {"action": "SKIP", "reason_code": "plan_date_mismatch",
                       "reasons": [f"계획 날짜({plan.get('plan_date')})와 "
                                   f"실행 날짜({run_date})가 달라 만료"]}
        elif not now_date_ok:
            verdict = {"action": "SKIP", "reason_code": "now_date_mismatch",
                       "reasons": [f"판정 날짜({now_day})와 실행 날짜"
                                   f"({run_date})가 달라 실행 거부"]}
        elif code is None:
            verdict = {"action": "SKIP", "reason_code": "item_broken",
                       "reasons": ["계획 항목 종목코드가 없어 건너뜀"
                                   "(나머지 항목은 계속 판정)"]}
        else:
            verdict = evaluate_item(
                item, now, quotes.get(code), urgent_reason,
                disclosure_unverified_reason=disclosure_reason)
        record.update(action=verdict["action"],
                      reason_code=verdict["reason_code"],
                      reasons=verdict["reasons"],
                      reason=" / ".join(verdict["reasons"]))
        # 게이트 그림자 실험: 같은 시세로 9개 조합의 가상 판정을
        # 기록만 한다. 실주문 판정(verdict)은 바꾸지 않는다.
        # 계획 무결성/날짜/초기화 검사를 통과한 경우에만 남긴다.
        # 주문 경계 밖 항목(planned<=0·상한 초과·비정수·차수
        # 비정상)은 한 번도 살 수 없어 그림자 표본이 아니다.
        # 키 없음=표본 아님 규칙을 유지한다. planned보다 비싼
        # 관측은 기록을 남긴다: 그 조합은 금액 부족으로 종결
        # 되지만, 기다리던 엄격한 조합이 가격 하락 뒤 진입하는
        # 경우는 게이트가 만든 실제 차이라 재생에서 봐야 한다
        # (조합별 종결은 gate_shadow_analysis.replay가 맡는다).
        shadow_sample = orderable_item(item.get("planned_amount_krw"),
                                       item.get("tranche")) \
            and not evidence_fields
        if plan_ok and date_ok and epoch_ok \
                and now_date_ok and code is not None and shadow_sample:
            record["gate_shadow"] = gate_shadow_verdicts(
                item, now, quotes.get(code), urgent_reason,
                disclosure_unverified_reason=disclosure_reason)

        if verdict["action"] == "WAIT":
            if verdict["reason_code"] == \
                    "pending_with_order_evidence":
                record["order_status"] = "waiting_reconciliation"
                record["reconciliation_required"] = True
            else:
                record["order_status"] = "waiting"
        elif verdict["action"] == "SKIP":
            record["order_status"] = verdict["reason_code"]
            # pending만 skipped로 바꾼다. 이미 주문이 나간 상태
            # (accepted/ordering 등)를 날짜·체크섬·초기화 검사가
            # skipped로 덮으면 2차 나머지가 사라진다.
            # dry-run은 상태를 바꾸지 않는다(문서화된 계약).
            # dry-run이 skipped로 만들면 이후 실제 실행이
            # already_done으로 기회를 잃는다.
            if execute and item.get("status") == "pending":
                item["status"] = "skipped"
                item["skip_reason_code"] = verdict["reason_code"]
        elif duplicate:
            # 같은 종목 항목이 계획에 두 개면 계획 금액을 두 번
            # 사게 된다. 첫 항목만 판정하고 나머지는 건너뛴다.
            record["action"] = "SKIP"
            record["reason_code"] = "duplicate_plan_item"
            record["reasons"] = record["reasons"] + [
                "같은 종목 계획 항목이 중복돼 건너뜀(중복 매수 방지)"]
            record["reason"] = " / ".join(record["reasons"])
            record["order_status"] = "duplicate_plan_item"
            if execute:
                item["status"] = "skipped"
                item["skip_reason_code"] = "duplicate_plan_item"
        elif not orderable_item(item.get("planned_amount_krw"),
                                item.get("tranche")):
            record["action"] = "SKIP"
            record["reason_code"] = "order_boundary"
            record["reasons"] = record["reasons"] + [
                "계획 금액/차수가 주문 경계 밖이라 건너뜀"]
            record["reason"] = " / ".join(record["reasons"])
            record["order_status"] = "order_boundary"
            if execute:
                item["status"] = "skipped"
                item["skip_reason_code"] = "order_boundary"
        elif halt_new_buys and execute:
            # 항목 상태는 pending으로 남긴다. 대조/복구 뒤 다음
            # 실행에서 다시 판정할 수 있어야 하고, skipped로
            # 소멸시키지 않는다(읽기 오류도 WAIT, H5).
            record["action"] = "WAIT"
            record["reason_code"] = (
                "log_unreadable_halt" if log_unreadable_halt
                else "unknown_order_reconciliation_halt")
            record["reasons"] = record["reasons"] + [halt_reason]
            record["reason"] = " / ".join(record["reasons"])
            record["order_status"] = (
                "waiting" if log_unreadable_halt
                else "waiting_reconciliation")
            if not log_unreadable_halt:
                record["reconciliation_required"] = True
        elif cash_unknown and execute:
            # 현금 상한을 확인할 방법이 없어 보류한다. pending을
            # 남겨 현금 조회가 되는 다음 실행에서 재판정한다(M4).
            record["action"] = "WAIT"
            record["reason_code"] = "cash_unknown"
            record["reasons"] = record["reasons"] + [
                "주문가능 현금을 확인할 수 없어(현금 조회 기능 없음) "
                "신규 매수를 보류함(fail-closed)"]
            record["reason"] = " / ".join(record["reasons"])
            record["order_status"] = "waiting"
        else:  # EXECUTE
            # EXECUTE 판정은 검증된 현재가가 있을 때만 나오므로
            # quote_price는 None이 아니다(evaluate_item과 같은 검증).
            price = quote_price
            budget = int(item["planned_amount_krw"])
            if cash_remaining is not None:
                budget = min(budget, max(0, cash_remaining))
                record["cash_capped"] = budget < int(
                    item["planned_amount_krw"])
                record["available_cash_krw"] = cash_remaining
            qty = budget // price
            record["order_qty"] = qty
            if qty <= 0:
                record["action"] = "SKIP"
                record["reason_code"] = "amount_below_price"
                record["reasons"] = record["reasons"] + [
                    "계획 금액이 1주 가격보다 작아 건너뜀"]
                record["reason"] = " / ".join(record["reasons"])
                record["order_status"] = "amount_below_price"
                if execute:
                    item["status"] = "skipped"
                    item["skip_reason_code"] = "amount_below_price"
            elif not execute:
                record["order_status"] = "dry_run"
            else:
                # 주문 전에 ordering 상태를 먼저 저장한다. 주문 후
                # 저장 전에 죽어도 파일에 ordering이 남아 중복
                # 주문하지 않는다.
                item["status"] = "ordering"
                item["ordering_at"] = run_at
                item["ordering_qty"] = qty
                item["ordering_price"] = price
                try:
                    if persist_plan is not None:
                        persist_plan(plan)
                except Exception as e:
                    # 저장 못 하면 주문하지 않는다(fail-closed).
                    record["action"] = "SKIP"
                    record["reason_code"] = "ordering_persist_failed"
                    record["reasons"] = record["reasons"] + [
                        f"ordering 상태 저장 실패로 주문하지 않음: {e}"]
                    record["reason"] = " / ".join(record["reasons"])
                    record["order_status"] = "ordering_persist_failed"
                    record["order_error"] = str(e)
                    records.append(record)
                    continue
                try:
                    resp = client.order(code, qty, price=0,
                                        side="buy", dry_run=False)
                    record.update(acceptance_fields(resp, "buy"))
                    record["ordered"] = record["order_accepted"] is True
                    record["order_status"] = (
                        record.get("return_msg") or "accepted"
                        if record["ordered"] else
                        "unknown" if record["order_accepted"] is None
                        else record.get("return_msg") or "rejected")
                    if record["order_accepted"] is None:
                        halt_new_buys = True
                    if record["ordered"]:
                        if cash_remaining is not None:
                            cash_remaining -= qty * price
                        # 접수(accepted)와 체결은 다르다. 체결 수량/가격은
                        # 확인 조회 전까지 비워 둔다.
                        item["status"] = "accepted"
                        item["accepted_at"] = run_at
                        item["accepted_qty"] = qty
                        item["accepted_reference_price"] = price
                        item["fill_status"] = "unconfirmed"
                        item["filled_qty"] = None
                        item["fill_price_krw"] = None
                        item["ord_no"] = record["ord_no"]
                    # 거부/불확실이면 ordering으로 남긴다. 같은 날
                    # 재주문으로 중복 체결되는 쪽이 더 위험하다.
                except Exception as e:
                    # 응답을 못 받은 경우 체결 여부를 모른다.
                    # ordering으로 남겨 중복 주문을 막는다.
                    record.update(unknown_fields("buy"))
                    record["order_status"] = "order_error_ordering_kept"
                    record["order_error"] = str(e)
                    halt_new_buys = True
        records.append(record)
    return records


def _blocked_records(plan: dict, quotes: dict, run_date, run_at,
                     reason_code: str, reason: str,
                     disclosure_unverified: dict | None = None
                     ) -> list[dict]:
    """잠금/계획 파일 문제로 실행 자체를 막을 때의 항목별 기록.

    주문하지 않고 항목 상태도 바꾸지 않는다. pending은 그대로
    남아 다음 작업이 다시 시도할 수 있다(fail-closed).
    """
    records = []
    raw_items = plan.get("items") if isinstance(plan, dict) else None
    for raw_item in raw_items if isinstance(raw_items, list) else []:
        item = raw_item if isinstance(raw_item, dict) else {}
        raw_code = item.get("stock_code")
        code = raw_code if isinstance(raw_code, str) and raw_code \
            else None
        quote_price, quote_change = _quote_fields(
            quotes.get(code) if isinstance(quotes, dict) and code
            else None)
        records.append({
            "record_type": "execution",
            "date": run_date,
            "run_at": run_at,
            "verdict_at": None,
            "plan_checksum": plan.get("checksum"),
            "plan_date": plan.get("plan_date"),
            "stock_code": code,
            "corp_name": item.get("corp_name"),
            "band": item.get("band"),
            "tranche": item.get("tranche"),
            "target_amount_krw": item.get("target_amount_krw"),
            "planned_amount_krw": item.get("planned_amount_krw"),
            "remaining_after_krw": item.get("remaining_after_krw"),
            "action": "SKIP",
            "reason_code": reason_code,
            "reasons": [reason],
            "reason": reason,
            "current_price": quote_price,
            "change_pct": quote_change,
            "order_qty": None,
            "ordered": False,
            **not_submitted_fields("buy"),
            "order_status": reason_code,
            "order_error": reason,
            "ord_no": None,
            "disclosure_unverified_reason": _block_reason(
                disclosure_unverified, code,
                "공시 미확인 목록 형식 오류로 미확인 처리"),
        })
    return records


def execute_plan(plan: dict, now, quotes: dict | None = None,
                 execute: bool = False, client=None,
                 urgent_blocks: dict | None = None,
                 run_date: str | None = None,
                 run_at: str | None = None,
                 available_cash_krw: int | None = None,
                 persist_plan=None,
                 disclosure_unverified: dict | None = None,
                 log_dir: str | None = None) -> list[dict]:
    """계획을 장중 판정해 실행/대기/건너뛰기 기록을 반환한다.

    실행 구간 전체(판정, ordering 선저장, 주문, 최종 상태 저장)를
    계획 파일 단위 프로세스 간 잠금으로 감싼다. 장중 작업과 마감
    작업이 겹쳐도 먼저 잠근 쪽만 실행하고, 잠금을 못 얻은 쪽은
    주문하지 않고 plan_lock_unavailable 기록만 남긴다(fail-closed,
    항목은 pending으로 남아 다음 작업이 재시도한다).

    log_dir를 주면 잠금은 logs/plan-YYYYMMDD.json.lock이고, 잠금
    안에서 계획 파일을 다시 읽어 그 상태로 실행한다. 잠금 전에
    읽은 낡은 pending 사본이 있어도 이미 ordering/accepted인
    항목을 다시 주문하지 않는다. 최종 상태도 잠금 해제 전에
    저장하므로 호출부가 잠금 밖에서 사후 저장해 accepted를 낡은
    pending으로 되돌리는 일이 없다. 계획 파일이 없거나 깨졌으면
    메모리 사본으로 되살리지 않고 plan_file_unavailable로 막는다.
    실제 주문 경로는 반드시 log_dir를 넘겨야 한다. log_dir가
    없으면(테스트 등 메모리 호출) 같은 계획 내용끼리만 잠금을
    공유하고 파일 상태 재읽기는 없다.
    """
    if not isinstance(plan, dict):
        raise ValueError("plan은 dict여야 합니다.")
    if not execute:
        # dry-run은 호출자 객체도 바꾸지 않는다. 잠금 안 파일
        # 재조회가 plan을 교체하므로 지역 사본으로 평가한다.
        plan = copy.deepcopy(plan)
    quotes = quotes if isinstance(quotes, dict) else {}
    run_date = run_date or plan.get("plan_date")
    run_at = run_at or datetime.now().astimezone() \
        .isoformat(timespec="seconds")
    if execute:
        if client is None:
            raise RuntimeError("--execute에는 키움 클라이언트가 필요합니다.")
        if getattr(client, "mock", False) is not True:
            raise RuntimeError(
                "실계좌 주문은 비활성화되어 있습니다(모의투자만 허용).")

    def run_locked(persist):
        return _execute_plan_locked(
            plan, now, quotes=quotes, execute=execute, client=client,
            urgent_blocks=urgent_blocks, run_date=run_date,
            run_at=run_at, available_cash_krw=available_cash_krw,
            persist_plan=persist,
            disclosure_unverified=disclosure_unverified,
            unresolved_buy_codes=load_unresolved_buy_codes(log_dir)
            if execute else None)

    if not log_dir:
        try:
            with _file_lock(_memory_plan_lock_path(plan)):
                return run_locked(persist_plan)
        except PlanLockUnavailable as e:
            return _blocked_records(
                plan, quotes, run_date, run_at, "plan_lock_unavailable",
                "다른 작업이 같은 계획을 실행 중이라 주문하지 않음"
                f"(fail-closed): {e}", disclosure_unverified)

    lock_date = plan.get("plan_date") or run_date
    if _valid_date_str(lock_date) != lock_date:
        # 날짜가 경로 조각이면 잠금 파일이 log_dir 밖으로 나간다.
        return _blocked_records(
            plan, quotes, run_date, run_at, "plan_file_unavailable",
            "계획 날짜 형식이 깨져 계획 파일을 열지 않음"
            "(fail-closed)", disclosure_unverified)
    try:
        with plan_file_lock(log_dir, lock_date):
            fresh = load_plan(log_dir, plan.get("plan_date")) \
                if plan.get("plan_date") else None
            if not isinstance(fresh, dict):
                return _blocked_records(
                    plan, quotes, run_date, run_at,
                    "plan_file_unavailable",
                    "계획 파일을 잠금 안에서 다시 읽지 못해 주문하지 "
                    "않음(fail-closed, 메모리 사본으로 되살리지 않음)",
                    disclosure_unverified)
            if fresh.get("checksum") != plan.get("checksum"):
                # 호출부가 시세/긴급 차단을 계산한 뒤 계획이 다시
                # 쓰였다. 평가하지 않은 새 항목을 실행하지 않고
                # 다음 작업이 새 계획으로 재평가하게 막는다.
                # 상태(status)만 바뀐 경우 체크섬은 같아 통과한다.
                plan.clear()
                plan.update(fresh)
                return _blocked_records(
                    plan, quotes, run_date, run_at, "plan_changed",
                    "평가한 계획과 파일 계획이 달라(재작성됨) 주문하지 "
                    "않음(fail-closed, 다음 작업에서 재평가)",
                    disclosure_unverified)
            # 호출부가 들고 있는 dict를 파일 최신 상태로 교체한다.
            plan.clear()
            plan.update(fresh)
            persist = persist_plan or (lambda p: save_plan(log_dir, p))
            records = run_locked(persist)
            if not execute:
                # dry-run은 계획 파일을 쓰지 않는다. 상태 변경
                # 차단과 함께, 점검 실행이 실제 실행 기회를
                # 소멸시키지 않게 한다.
                return records
            try:
                persist(plan)  # 최종 상태 저장까지 잠금 안에서 끝낸다
            except Exception as e:
                # ordering 선저장이 이미 중복 주문을 막고 있다.
                # 기록을 잃지 않게 사유만 붙여 반환한다.
                for r in records:
                    r["plan_persist_error"] = str(e)
                    r["reasons"] = (r.get("reasons") or []) + [
                        "계획 최종 상태 저장 실패로 파일 상태가 이전 "
                        f"상태로 남음: {e}"]
                    r["reason"] = " / ".join(r["reasons"])
            return records
    except PlanLockUnavailable as e:
        return _blocked_records(
            plan, quotes, run_date, run_at, "plan_lock_unavailable",
            "다른 작업이 같은 계획을 실행 중이라 주문하지 않음"
            f"(fail-closed): {e}", disclosure_unverified)
