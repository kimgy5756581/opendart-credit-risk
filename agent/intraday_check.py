"""장중 감시: 보유 종목의 긴급 신호만 앞당겨 확인한다.

매일 아침 daily_run이 전체 판단(매수/매도/비중)을 내리지만, 장중에
회생·부도 같은 severity 3 공시가 새로 뜨거나 보유 종목이 critical
구간으로 바뀌면 다음 날 아침까지 기다릴 이유가 없다. 이 모듈은
장중(예: 1시간 간격)에 보유 종목만 가볍게 확인해 그 두 가지 긴급
신호에서만 매도 판단을 앞당긴다.

사전 고정 규칙(운영 중 바꾸지 않는다):
- 트리거는 두 가지뿐이다: 매수일 이후 발생한 severity 3 공시,
  critical 구간 전환. 둘 다 sell_rules의 의무 전량 매도 판정을
  그대로 쓴다(판단 로직을 따로 만들지 않는다).
- 그 외(distress 전환, 경고 2단계, 낙폭, 가격 급락 등)는 기록만
  남기고 팔지 않는다. 비중 조정과 distress 매도는 매일 아침
  daily_run의 몫이다. 장중 가격 움직임만으로 패닉 매도하지 않는다.
- 잔고 조회 실패 시에는 보유를 모르므로 팔지 않는다(fail-safe).
  다만 현재가 조회 실패는 의무 매도를 막지 않는다. 시장가 전량
  매도 수량은 현재가 없이도 정해지므로, severity 3/critical
  트리거가 확인되면 현재가를 못 봐도 매도한다. 점수가 없거나
  unknown이어도 severity 3 공시가 확인되면 매도한다.
- 이미 판 신호는 다시 팔지 않는다. 같은 severity 3 공시
  (접수번호)나 같은 날 critical 전환으로 이미 매도한 기록이
  장중 로그에 있으면 중복 매도하지 않는다.
- 주문은 dry-run이 기본이다. --execute일 때만 모의 매도 주문을
  넣고, 실계좌 주문은 코드에서 막는다.

로그는 logs/intraday-YYYYMMDD.jsonl에 쌓인다. 매도 대금은
현금으로 남아 다음 daily_run에서 재배분된다.

실행 창 매수: 아침 daily_run --plan-only가 남긴 계획 파일
(logs/plan-YYYYMMDD.json)이 있으면, 보유 종목 감시와 함께 계획
항목을 10:00~15:20 실행 창에서 판정한다(execution_window).
장중 층의 권한은 실행/대기/건너뛰기뿐이다. 계획 금액을 바꾸거나
종목을 추가하거나, 장중 긴급 차단(critical/distress 전환,
severity 3 공시)이 확인된 종목을 통과시키지 못한다. 15:00까지
실행되지 않은 계획은 안전 게이트(당일 -5%/+7%, 새 공시 긴급
차단, 조회 실패)를 통과한 경우에만 그때 실행한다. 강제 실행이
안전 게이트를 풀지 못하며, 게이트에 걸린 계획은 그날 만료된다.
실행 기록은 record_type="execution"으로 같은 로그에 쌓이고,
계획 파일 상태(accepted/skipped)가 갱신돼 중복 실행을 막는다.
장중 작업과 마감 작업이 겹쳐도 계획 파일 단위 프로세스 간
잠금(plan-YYYYMMDD.json.lock)을 공유하므로 한쪽만 주문하고,
잠금을 못 얻은 쪽은 plan_lock_unavailable 기록만 남긴다.

당일 공시 확인(N1 수정, 2026-12-30 클로드 재검수): credit_events는
매일 06:00 KST 수집에서만 갱신되므로, 그것만 읽으면 06:00 이후
공시가 장중 긴급 매도·안전 게이트·09:30 계획 실행에 당일 반영되지
않는다. 그래서 보유·계획 종목은 매 장중 점검마다 OpenDART
list.json을 당일·corp_code 기준으로 직접 조회해
(disclosure_check.check_intraday_disclosures, 키는 환경변수
DART_API_KEY에서만 읽고 값은 기록하지 않음) credit_events 평가에
합친다. severity 3이면 긴급 매도/매수 차단, severity 1 이상 새
공시면 안전 게이트 차단이다. 키가 없거나 조회에 실패하면
"당일 공시 미확인"으로 기록하고 계획 매수는 fail-closed로
막는다(대기, 15:00 강제 실행에서도 미확인이면 건너뜀). 보유
종목은 미확인만으로 팔지 않되 기록에 상태를 남긴다.

보유 경계(2027-01-01 intraday 감사): 잔고 반환·주입 보유는
daily_run._validate_holdings로 검증한다. None/문자열/dict 반환,
중복 행, 깨진 수량이면 보유를 모르는 것으로 보고 매도와 계획
매수를 모두 금지한다(보유 없음으로 둔갑 금지). A 접두사 코드는
정규화한다. 계획·점수·공시·시세 입력이 깨지면 그 입력만
차단(data_error/미확인/계획 매수 금지)하고 다른 신호의 긴급
매도는 유지한다. 로그의 깨진 intent_id·trigger_key·종목코드는
daily_run 로그 정규화를 재사용해 보류가 사라지지 않게 한다.

LLM 경고 파일 격리: 규칙 공시를 먼저 읽고 LLM 경고 파일은 병합 뒤
한 번만 적용한다. 클로드 검수 반영(2027-01-01): error record도 main 출력이 쓰는
reason 키를 갖고, 초기 로더의 깨진 코드 전체 중단(RuntimeError)은
log_abort_no_trade 기록을 남긴 뒤 그대로 중단한다(주입 경계의
TypeError/ValueError는 잡지 않는다). 계획 단계 보류 조회 실패는
매도 기록을 보존하고 계획 매수만 막는다. 정규화 키 충돌은 먼저
값을 조용히 쓰지 않고 해당 입력을 오류/미확인으로 버려 계획
매수를 막되 다른 신호의 긴급 매도는 유지한다. 날짜 없는
severity 3 이벤트는 접수번호 선택에서 가장 오래된 것으로 본다.

챗지피티 검수 반영(2027-01-01, 조건부 통과 높음 3건): 부분
접수(sell_qty<held_qty)는 전량 완료가 아니라 잔량 대조 보류로
기록해 already_sold로 잔량이 막히지 않게 하고(잔량은 다음
daily_run 처리. 전량 수량을 명시한 대조 기록은 완료 상태
전환이며 같은 트리거 잔량 재주문 상태가 되지 않는다. 부분
접수 잔량의 동일 트리거 장중 자동 재주문은 지원하지 않고
별도 잔량 대조나 익일 daily로 처리한다. 전량 대조 기록은
실제 주문 내역 근거가 필수이며 단순 해제를 위해 부분 접수
수량을 전량으로 기록하면 안 된다), tradeable_qty는 원본 손실 전 엄격 검증해
"1,0"·2.9 같은 깨진 값이 정상 수량으로 둔갑하지 않으며,
계획 종목 점수·공시 누락은 계획 매수를 차단한다. load_plan
예외는 격리해 긴급 매도를 유지하고, 저장 trigger_key가 기록
내용과 어긋나면 재계산 키를 쓰며, strict 로그 재확인에서는
깨진 JSONL 행을 건너뛰지 않고 중단한다.

클로드 재검수 반영(2027-01-01): 계획 종목 필수 입력 누락과
data_error는 urgent_blocks에 넣지 않는다. urgent는 아침 이후
새 위험 신호(critical/distress 전환, 새 공시) 전용이고, 데이터
오류를 urgent에 넣으면 일시 오류 한 번이 그날 계획을 영구
SKIP으로 확정해 그림자 표본까지 오염시킨다(N1). 차단은
data_error로 시세를 비워 WAIT로 대기하고, 15:00 이후 첫
실행이면 quote_unavailable_at_force(15:20 초과면
window_expired) SKIP으로 만료된다. 실행 끝 로그 append는
payload 하나로 os.write 한 번만 쓴다(N2, daily_run 공통
헬퍼). 대조 기록의 트리거 키는 짝 의도 키를 우선한다:
대조 기록 날짜로 재계산하면 critical 날짜 키가 어긋난다.

챗지피티 재검수 반영(2027-01-01, 높음 H4~H6·중간 M4~M6):
당일 부분 접수된 긴급 전량 매도(sell_critical/sell_severity3)는
트리거 키 보류에 더해 종목 단위 보류로도 유지해 다른
접수번호나 critical↔severity 3 전환에도 중복 매도하지
않는다(일반 부분 축소 제외, 해제는 익일 daily 또는 전량
대조 기록, 잠금 안 재확인도 같은 로더). 계획 단계 보류
조회는 strict로 손상 JSONL이면 계획 매수를 막고, 잠금 안
load_unresolved_buy_codes도 손상·읽기 실패 시 WAIT로
중단한다. tradeable_qty는 클라이언트가 부재/빈 값을
필드 없음(모름)으로 구분해 daily도 유효값 캡을 적용한다.
공시 평가 events/warning 필수 필드가 불완전하면 data_error
WAIT로 막고, 비문자열 event_type은 안전한 문자열로 바꿔
데이터 오류로 표시하되 severity 3 매도는 버리지 않는다.

깨진 파일(warning=Infinity 등)이 크래시해도
규칙 경고와 severity 3/critical 긴급 매도는 그대로 진행하고,
실패는 기록의 llm_warnings_error에만 남긴다. 등락률 flu_rt가
NaN/inf/파싱 불가면 조회 실패로 취급해 안전 게이트가 계획 매수를
대기/차단한다(NaN 비교는 전부 False라 그냥 두면 게이트를 통과한다).
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from datetime import date, datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from daily_run import (LOG_DIR, NAMES, load_env, load_position_history,  # noqa: E402
                       load_reconciliation_holds,
                       today_full_sold_codes,
                       _abort_unscoped_broken_code_orders,
                       _append_jsonl_records,
                       _sanitize_log_records, _sell_coverage,
                       _valid_code, _validate_holdings)
from disclosure_check import (  # noqa: E402
    apply_llm_warnings_file, check_disclosures,
    check_intraday_disclosures, merge_intraday_disclosures)
from guardrail import fetch_scores  # noqa: E402
from execution_window import (  # noqa: E402
    ACCOUNT_EPOCH, after_account_epoch, execute_plan, load_plan,
    log_file_before_account_epoch, _parse_time)
from risk_budget import normalize_warning  # noqa: E402
from sell_rules import evaluate_holding  # noqa: E402
from order_ledger import (OrderLockUnavailable, acceptance_fields,  # noqa: E402
                          append_order_intent, intent_fields,
                          is_order_intent, is_reconciliation_resolution,
                          needs_reconciliation, new_intent_id,
                          not_submitted_fields, order_submit_lock,
                          intent_by_id, is_valid_outcome,
                          outcome_intent_ids,
                          unknown_fields, unreadable_log_files)

# 장중 매도를 앞당기는 긴급 트리거(sell_rules reason_code 기준).
# distress/경고 축소는 여기 없다: 매일 아침 판단의 몫이다.
INTRADAY_TRIGGER_REASONS = {"sell_critical", "sell_severity3"}

# 계획 매수를 허용할 수 있는 점수 구간. stale/unknown/누락은
# 구간 판단 불가라 계획 매수를 막는다(챗지피티 검수 H3).
VALID_BANDS = {"safe", "grey", "distress", "critical"}


def _price(client, code: str) -> int:
    info = client.stock_info(code)
    return abs(int(str(info.get("cur_prc", "0")).replace(",", "") or 0))


def _finite_float(value) -> float | None:
    """유한한 실수만 통과시킨다. NaN/inf/파싱 불가/bool은 None.

    NaN 등락률은 -5%/+7% 게이트 비교가 전부 False라 그대로 넘기면
    안전 게이트를 통과해 EXECUTE가 된다. 조회 실패(None)로 바꿔
    게이트가 대기/차단하게 한다(fail-closed).
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(str(value).replace(",", "").strip()
                       if isinstance(value, str) else value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _quote(client, code: str) -> dict:
    """현재가와 전일 대비 등락률(%).

    키움 ka10001 실응답으로 확인한 필드만 쓴다(2026-12-30 모의
    계좌 조회): 현재가 cur_prc(부호는 등락 방향), 등락률 flu_rt
    (예: "-2.98", "+1.23"). flu_rt가 없거나 NaN/inf/파싱 불가면
    등락률 조회 실패로 취급해 안전 게이트가 실행을 막는다
    (fail-closed). 현재가도 같은 기준으로 검증한다.
    """
    info = client.stock_info(code)
    if not isinstance(info, dict):
        return {"price": None, "change_pct": None}
    raw_price = _finite_float(info.get("cur_prc"))
    price = int(abs(raw_price)) if raw_price else None
    return {"price": price or None,
            "change_pct": _finite_float(info.get("flu_rt"))}


def _normalize_trigger_key(key) -> str | None:
    """트리거 키 정규화. 비문자열은 None, 코드 부분은 정규화한다.

    로그의 trigger_key가 목록이면 집합에 넣다 크래시해 긴급 매도가
    막히고(2027-01-01 intraday 감사), A 접두사 코드는 현재 키와
    어긋나 중복 방지가 빗나간다.
    """
    if not isinstance(key, str) or not key.strip():
        return None
    key = key.strip()
    parts = key.split(":")
    if len(parts) >= 3 and parts[0] in ("sev3", "critical"):
        code = _valid_code(parts[1])
        if not code:
            return None
        return ":".join([parts[0], code] + parts[2:])
    # 알 수 없는 형식은 버린다. 그대로 두면 완료 기록의 키가
    # 현재 키와 영원히 어긋나 중복 방지가 빗나가고, 버리면
    # reason_code/접수번호로 다시 계산할 수 있다.
    return None


def _trigger_key(record: dict) -> str | None:
    """중복 매도 방지 키. severity 3은 접수번호, critical은 날짜+종목."""
    if not isinstance(record, dict):
        return None
    code = _valid_code(record.get("stock_code"))
    if not code:
        return None
    day = record.get("date")
    day = day if isinstance(day, str) else None
    if record.get("reason_code") == "sell_severity3":
        rcept = record.get("trigger_rcept_no")
        if isinstance(rcept, (str, int)) and not isinstance(rcept, bool) \
                and str(rcept):
            return f"sev3:{code}:{rcept}"
        return f"sev3:{code}:{day}"
    if record.get("reason_code") == "sell_critical":
        return f"critical:{code}:{day}"
    return None


def _precise_trigger_key(record) -> str | None:
    """기록 내용만으로 확정되는 트리거 키.

    severity 3은 접수번호가 있을 때만, critical은 날짜가 있을
    때만 확정이다. 접수번호 없는 severity 3의 날짜 폴백 키와
    날짜 없는 critical의 None 키는 확정 키가 아니다.
    """
    if not isinstance(record, dict):
        return None
    code = _valid_code(record.get("stock_code"))
    if not code:
        return None
    if record.get("reason_code") == "sell_severity3":
        rcept = record.get("trigger_rcept_no")
        if isinstance(rcept, (str, int)) \
                and not isinstance(rcept, bool) and str(rcept):
            return f"sev3:{code}:{rcept}"
    elif record.get("reason_code") == "sell_critical":
        day = record.get("date")
        if isinstance(day, str) and day:
            return f"critical:{code}:{day}"
    return None


def _record_trigger_key(record: dict,
                        intent: dict | None = None) -> str | None:
    """기록의 트리거 키. 저장 키와 재계산 키가 다르면 재계산 우선.

    저장된 trigger_key 내용(종목·접수번호·날짜)이 기록 내용과
    어긋나면 저장 키를 믿지 않는다(챗지피티 검수 M2). 다만
    재계산이 확정 키를 만들 수 없을 때(접수번호 없는
    severity 3 등)는 저장 키가 더 정확할 수 있어 그대로 쓴다.

    대조 기록은 짝 의도 키를 우선한다(클로드 재검수 낮은 지적).
    대조는 며칠 뒤에 남을 수 있어 대조 기록의 날짜·사유로
    재계산하면 critical 날짜 키가 의도 키와 어긋나 보류 해제가
    빗나가고 완료 키도 엉뚱한 날짜로 남는다.
    """
    if is_reconciliation_resolution(record) and intent:
        sources = (intent, record)
    else:
        sources = (record, intent)
    for source in sources:
        key = _precise_trigger_key(source)
        if key:
            return key
    for source in sources:
        if isinstance(source, dict):
            key = _normalize_trigger_key(source.get("trigger_key"))
            if key:
                return key
    return _trigger_key(sources[0]) or _trigger_key(sources[1] or {})


def _read_intraday_log_rows(log_dir: str | None,
                            strict: bool = False):
    """intraday-*.jsonl 기록 목록 [(파일명, 행번호, 기록)].

    strict(주문 직전 잠금 재확인)에서는 파싱 불가 행·dict 아닌
    JSON을 건너뛰지 않고 RuntimeError로 중단한다(챗지피티 검수
    M1, daily_run._iter_jsonl_records와 같은 정책). 빈 줄만
    건너뛴다. 비strict 초기 로드는 기존대로 건너뛴다.
    """
    rows = []
    if not log_dir or not os.path.isdir(log_dir):
        return rows
    for name in sorted(os.listdir(log_dir)):
        if not (name.startswith("intraday-")
                and name.endswith(".jsonl")):
            continue
        if log_file_before_account_epoch(name):
            # 초기화 전 옛 계좌 파일은 strict 중단 근거가
            # 아니다(기록 단위 epoch 필터와 같은 경계).
            # 날짜 판정 불가 파일명은 건너뛰지 않는다.
            continue
        try:
            with open(os.path.join(log_dir, name), encoding="utf-8",
                      errors="replace") as f:
                lines = f.readlines()
        except FileNotFoundError:
            continue
        except OSError:
            if strict:
                raise
            continue
        for idx, line in enumerate(lines):
            if not line.strip():
                continue
            try:
                r = json.loads(line)
            except ValueError:
                if strict:
                    raise RuntimeError(
                        f"로그 행 파싱 불가(fail-closed 중단): "
                        f"{name}:{idx + 1}")
                continue
            if isinstance(r, dict):
                rows.append((name, idx, r))
            elif strict:
                raise RuntimeError(
                    f"로그 행이 dict가 아닙니다(fail-closed 중단): "
                    f"{name}:{idx + 1}")
    return rows


def _clean_log_rows(rows) -> list[dict]:
    """장중 로그 기록 정규화(daily_run 경계 재사용).

    코드 정규화(A 접두사·정수 표기), 깨진 intent_id(목록·공백·
    누락 등, 챗지피티 검수 N2의 intraday 쪽 공백) 분리는
    daily_run._sanitize_log_records가 맡는다. 깨진 의도는 ID만
    떼어 내고 기록 자체는 남아 needs_reconciliation/완료 판정으로
    보류·완료 키가 유지된다. 종목코드가 깨진 접수 성공·불명
    기록은 계정 초기화 이후 범위에서 전체 중단한다(daily_run
    N1과 같은 정책: 보류 범위를 특정할 수 없다).
    """
    cleaned, _invalid = _sanitize_log_records(rows)
    for rec in cleaned:
        if "trigger_key" in rec:
            key = _normalize_trigger_key(rec.get("trigger_key"))
            if key:
                rec["trigger_key"] = key
            else:
                rec.pop("trigger_key", None)
    _abort_unscoped_broken_code_orders(
        cleaned,
        in_scope={id(r) for r in cleaned if after_account_epoch(
            r.get("run_at"), r.get("date"))})
    return cleaned


def _severity(value) -> int | None:
    """공시 심각도 정수 파싱. bool/NaN/문자열 비정수는 None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if math.isfinite(value) \
            and value == int(value) else None
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def _clean_events(events) -> tuple[list[dict], bool]:
    """공시 이벤트 목록 정규화(복사본). (목록, 깨진 항목 있었는지).

    비-dict 이벤트나 심각도가 깨진 이벤트는 버린다. 그대로 두면
    sell_rules/merge가 int(severity)에서 크래시해 긴급 매도 전에
    전체가 죽는다(2027-01-01 intraday 감사). 버린 이벤트가
    severity 3이었을 가능성은 호출자가 data_error/미확인으로
    표시해 계획 매수를 막는 쪽으로 보수 처리한다.
    """
    if events is None:
        return [], False
    if not isinstance(events, (list, tuple)):
        return [], True
    out, broken = [], False
    for ev in events:
        if not isinstance(ev, dict):
            broken = True
            continue
        severity = _severity(ev.get("severity"))
        if severity is None:
            broken = True
            continue
        item = dict(ev)
        item["severity"] = severity
        if not isinstance(item.get("event_type"), str) \
                or not item.get("event_type"):
            # 비문자열 event_type(목록 등)은 sell_rules의
            # EVENT_TYPE_KO.get에서 unhashable 크래시를 내
            # 긴급 매도 전에 전체를 죽인다(챗지피티 재검수 M5).
            # 안전한 문자열로 바꾸고 데이터 오류로 표시하되,
            # severity 3 자체는 버리지 않아 의무 매도는 유지한다.
            item["event_type"] = "unknown"
            broken = True
        rcept = item.get("rcept_no")
        if isinstance(rcept, (str, int)) \
                and not isinstance(rcept, bool):
            item["rcept_no"] = str(rcept) if str(rcept) else None
        elif rcept is not None:
            item["rcept_no"] = None
            broken = True
        event_dt = item.get("event_dt")
        if isinstance(event_dt, date):
            item["event_dt"] = event_dt.isoformat()
        elif event_dt is not None and not isinstance(event_dt, str):
            item["event_dt"] = None
            broken = True
        out.append(item)
    return out, broken


def _clean_scores(scores, watch_codes) -> tuple[dict, dict]:
    """점수 입력 정규화. (종목코드->행, 종목코드->오류).

    키 정규화(A 접두사), 비-dict 행 제거, NaN 수치 제거. 깨진
    행은 data_error로 표시해 계획 매수를 막되, severity 3 공시
    긴급 매도는 점수 없이도 진행하게 둔다.
    """
    if scores is None:
        return {}, {}
    if not isinstance(scores, dict):
        return {}, {c: "점수 입력 형식 깨짐" for c in watch_codes}
    out, errors, seen = {}, {}, set()
    for raw_code, row in scores.items():
        code = _valid_code(raw_code)
        if not code:
            continue
        if code in seen:
            # 정규화 충돌(A 접두사 등): 어느 행이 맞는지 알 수
            # 없어 먼저 행도 버린다. data_error로 계획 매수는
            # 막고 severity 3 긴급 매도는 유지한다.
            out.pop(code, None)
            errors[code] = "점수 키 정규화 충돌"
            continue
        seen.add(code)
        if not isinstance(row, dict):
            errors.setdefault(code, "점수 행 형식 깨짐")
            continue
        item = dict(row)
        companies = item.get("companies")
        item["companies"] = dict(companies) \
            if isinstance(companies, dict) else {}
        item["band"] = item.get("band") \
            if isinstance(item.get("band"), str) else None
        item["z2"] = _finite_float(item.get("z2"))
        item["impairment_pct"] = _finite_float(
            item.get("impairment_pct"))
        if not isinstance(item.get("audit_opinion_class"), str):
            item["audit_opinion_class"] = None
        if not isinstance(item.get("corp_name"), str):
            item["corp_name"] = None
        out[code] = item
    return out, errors


def _valid_warning_level(value) -> bool:
    """경고 단계 필수 필드 검증. 생산자(check_disclosures의
    assess_events)는 warning을 0/1/2 정수로 항상 넣는다."""
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return value in (0, 1, 2)
    if isinstance(value, float):
        return math.isfinite(value) and value in (0.0, 1.0, 2.0)
    if isinstance(value, str):
        return value.strip() in ("0", "1", "2")
    return False


def _clean_disclosures(disclosures, watch_codes) -> tuple[dict, dict]:
    """공시 평가 입력 정규화. (종목코드->평가, 종목코드->오류).

    events/warning 필수 필드를 검증한다(챗지피티 재검수 M4).
    생산자 계약은 check_disclosures가 전 종목에
    {warning: 0/1/2, rule_warning, reason, events: [...],
    source}를 돌려주는 것이고(사건 없음도 events=[] 행),
    merge_intraday_disclosures·LLM 적용도 이 필드를 유지한다.
    빈 dict {} 같은 불완전 평가는 누락과 구분되지 않아 계획
    매수가 통과했으므로 data_error로 표시해 WAIT로 막는다.
    events가 있으면 그대로 살려 severity 3 긴급 매도는
    warning 누락만으로 막지 않는다.
    """
    if disclosures is None:
        return {}, {}
    if not isinstance(disclosures, dict):
        return {}, {c: "공시 입력 형식 깨짐" for c in watch_codes}
    out, errors, seen = {}, {}, set()
    for raw_code, row in disclosures.items():
        code = _valid_code(raw_code)
        if not code:
            continue
        if code in seen:
            out.pop(code, None)
            errors[code] = "공시 키 정규화 충돌"
            continue
        seen.add(code)
        if not isinstance(row, dict):
            errors.setdefault(code, "공시 행 형식 깨짐")
            continue
        item = dict(row)
        # 필수 필드 완전성(M4): events/warning이 없거나 모양이
        # 깨지면 불완전 평가로 data_error를 남긴다. 빈 dict가
        # "사건 없음"으로 둔갑해 계획 매수가 통과하면 안 된다.
        incomplete = []
        if "events" not in item \
                or not isinstance(item.get("events"), (list, tuple)):
            incomplete.append("events 없음/형식 깨짐")
        if "warning" not in item \
                or not _valid_warning_level(item.get("warning")):
            incomplete.append("warning 없음/형식 깨짐")
        if "rule_warning" in item and not _valid_warning_level(
                item.get("rule_warning")):
            incomplete.append("rule_warning 형식 깨짐")
        if incomplete:
            errors.setdefault(
                code, "공시 평가 불완전: " + ", ".join(incomplete))
        events, broken = _clean_events(item.get("events"))
        item["events"] = events
        if broken:
            errors.setdefault(code, "공시 이벤트 형식 깨짐")
        item["warning"] = normalize_warning(item.get("warning", 0))
        if "rule_warning" in item:
            item["rule_warning"] = normalize_warning(
                item.get("rule_warning"))
        if not isinstance(item.get("reason"), str):
            item["reason"] = ""
        if not isinstance(item.get("source"), str):
            item["source"] = "rule"
        out[code] = item
    return out, errors


def _unverified_entry(run_date: str, error: str) -> dict:
    return {"status": "unverified", "checked": False,
            "corp_code": None, "raw_count": None, "events": [],
            "error": error, "date": run_date}


def _clean_intraday_disclosures(raw, watch_codes,
                                run_date: str) -> dict:
    """당일 공시 직접 조회 결과 정규화.

    모양이 깨진 종목은 미확인으로 바꿔 계획 매수를 막는다.
    보유 종목 긴급 매도는 credit_events 쪽 신호로 유지된다.
    """
    if not isinstance(raw, dict):
        return {c: _unverified_entry(
            run_date, "장중 직접 조회 결과 형식 깨짐: 당일 공시 미확인")
            for c in watch_codes}
    out, seen = {}, set()
    for raw_code, check in raw.items():
        code = _valid_code(raw_code)
        if not code:
            continue
        if code in seen:
            out[code] = _unverified_entry(
                run_date, "장중 직접 조회 키 정규화 충돌: "
                          "당일 공시 미확인")
            continue
        seen.add(code)
        if not isinstance(check, dict):
            out[code] = _unverified_entry(
                run_date, "장중 직접 조회 결과 형식 깨짐: "
                          "당일 공시 미확인")
            continue
        item = dict(check)
        events, broken = _clean_events(item.get("events"))
        item["events"] = events
        if broken or item.get("status") != "checked":
            item["status"] = "unverified"
            item["checked"] = False
            if broken and not item.get("error"):
                item["error"] = ("장중 직접 조회 이벤트 형식 깨짐: "
                                 "당일 공시 미확인")
        raw_count = _finite_float(item.get("raw_count"))
        item["raw_count"] = int(raw_count) \
            if raw_count is not None else None
        if not isinstance(item.get("corp_code"), (str, int)) \
                or isinstance(item.get("corp_code"), bool):
            item["corp_code"] = None
        if not isinstance(item.get("error"), str):
            item["error"] = None
        out[code] = item
    return out


def _clean_plan(plan) -> tuple[dict | None, str | None]:
    """계획 모양 검증. 깨졌으면 (None, 사유): 계획 매수만 막는다.

    계획 파일이 JSON 목록이거나 항목에 종목코드가 없으면 기존
    코드는 보유 매도 판단 전에 크래시해 긴급 매도까지 막혔다
    (2027-01-01 intraday 감사). 항목 코드가 정규화 표기가
    아니거나 중복이면 체크섬·긴급 차단 대조가 어긋나므로
    계획 전체를 실행하지 않는다(아침 build_plan은 정규화
    코드·중복 없음이 계약이다).
    """
    if plan is None:
        return None, None
    if not isinstance(plan, dict):
        return None, f"계획 형식 깨짐: {type(plan).__name__}"
    items = plan.get("items")
    if items is None:
        return plan, None
    if not isinstance(items, list):
        return None, "계획 items 형식 깨짐"
    seen = set()
    for item in items:
        if not isinstance(item, dict):
            return None, "계획 항목 형식 깨짐"
        code = item.get("stock_code")
        if not isinstance(code, str) or not code \
                or _valid_code(code) != code:
            return None, f"계획 항목 종목코드 깨짐: {code!r}"
        if code in seen:
            return None, f"계획 항목 종목 중복: {code}"
        seen.add(code)
    return plan, None


def _clean_purchase_dates(raw) -> tuple[dict, dict]:
    """매수일 입력 정규화. (종목코드->매수일, 종목코드->오류).

    깨진 모양은 빈 dict(30일 창 보수 판정). 정규화 키가 충돌하고
    날짜가 다르면 어느 날짜가 맞는지 알 수 없어 버리고 오류로
    표시한다(계획 매수 차단, severity 3은 30일 창 보수 판정).
    같은 날짜의 중복 표기는 충돌이 아니다.
    """
    if not isinstance(raw, dict):
        return {}, {}
    out, errors, seen = {}, {}, {}
    for raw_code, value in raw.items():
        code = _valid_code(raw_code)
        if not code or not isinstance(value, str):
            continue
        try:
            day = date.fromisoformat(value[:10]).isoformat()
        except ValueError:
            continue
        if code in seen and seen[code] != day:
            out.pop(code, None)
            errors[code] = "매수일 키 정규화 충돌"
            continue
        seen[code] = day
        if code not in errors:
            out[code] = day
    return out, errors


def _clean_sold_trigger_keys(raw) -> set[str]:
    """완료 트리거 키 입력 검증. 문자열은 부분 문자열 검사가
    돼 중복 방지가 빗나가므로 거부한다(주입 경계 오류는
    조용히 통과시키지 않는다)."""
    if isinstance(raw, (str, bytes, dict)) or raw is None:
        raise TypeError(
            f"sold_trigger_keys는 키 집합/목록이어야 합니다: "
            f"{type(raw).__name__}")
    out = set()
    for key in raw:
        normalized = _normalize_trigger_key(key)
        if not normalized:
            raise ValueError(
                f"sold_trigger_keys에 유효하지 않은 키: {key!r}")
        out.add(normalized)
    return out


def _clean_prices(raw) -> dict | None:
    """현재가 주입 정규화. 양의 유한 숫자만, 나머지는 없음 처리.

    NaN/문자열/목록 가격이 기록에 그대로 남아 JSONL에 NaN
    토큰이 생기는 것을 막는다. 현재가는 의무 매도를 막지
    않으므로 깨진 가격은 조회 실패 기록으로만 남긴다.
    """
    if raw is None:
        return None
    if not isinstance(raw, dict):
        return {}
    out, seen = {}, set()
    for raw_code, value in raw.items():
        code = _valid_code(raw_code)
        if not code:
            continue
        if code in seen:
            out.pop(code, None)
            continue
        seen.add(code)
        number = _finite_float(value)
        if number is not None and int(number) > 0:
            out[code] = int(number)
    return out


def _clean_plan_quotes(raw) -> dict:
    """계획 시세 주입 정규화. 값 검증은 execution_window 몫."""
    if not isinstance(raw, dict):
        return {}
    out, seen = {}, set()
    for raw_code, quote in raw.items():
        code = _valid_code(raw_code)
        if not code:
            continue
        if code in seen:
            # 충돌한 시세는 조회 실패로 바꿔 안전 게이트가 막는다.
            out[code] = {"price": None, "change_pct": None}
            continue
        seen.add(code)
        out[code] = dict(quote) if isinstance(quote, dict) else quote
    return out


def _error_record(run_date: str, run_at: str, reason_code: str,
                  message: str) -> dict:
    return {
        "record_type": "intraday_error",
        "date": run_date, "run_at": run_at,
        "stock_code": None, "corp_name": None,
        "decision": "HOLD", "trigger": None,
        "reason_code": reason_code,
        "reasons": [message],
        # main() 출력이 r["reason"]을 쓴다. 없으면 error record가
        # 생긴 실행(보유 조회 실패 등)이 출력에서 KeyError로 죽는다
        # (클로드 검수 H1).
        "reason": message,
        "data_error": message,
        "sell_qty": 0, "sold": False,
        "sell_status": "hold", "ord_no": None,
    }


def load_sold_trigger_keys(log_dir: str | None,
                           strict: bool = False) -> set[str]:
    """과거 장중 로그에서 이미 매도 완료한 트리거 키 집합.

    dry-run 계획과 접수 여부 불명 기록은 제외한다. 불명은 완료가
    아니라 대조 필요 상태라 load_reconciliation_trigger_keys가
    따로 잡는다. 실제로 판(sold=True) 신호만 완료로 본다.
    부분 접수(sell_qty<held_qty)는 완료가 아니다: 잔량이 남아
    있어 완료 키에 넣으면 잔량이 already_sold로 영원히 막힌다
    (챗지피티 검수 H1). 부분 접수는 대조 보류 쪽에서 잡는다.
    수량 정보가 없는 옛 기록은 구분할 수 없어 기존대로 완료로
    본다. 저장 trigger_key가 기록 내용과 어긋나면 재계산 키를
    쓴다(M2).
    """
    keys: set[str] = set()
    rows = _clean_log_rows(
        [r for _n, _i, r in _read_intraday_log_rows(log_dir, strict)])
    intents = intent_by_id(rows)
    for r in rows:
        if r.get("intent_id") and is_reconciliation_resolution(r):
            _intent = intents.get(r["intent_id"])
            if _intent is None or not is_valid_outcome(_intent, r):
                continue
        if after_account_epoch(r.get("run_at"), r.get("date")) and (
                r.get("sold") is True
                or (is_reconciliation_resolution(r)
                    and r.get("order_side") == "sell"
                    and r.get("reconciliation_outcome")
                    == "accepted")):
            # 접수 확인된 불명 매도도 완료 트리거로 전환한다.
            # 안 그러면 보류만 풀리고 같은 공시로 재매도한다.
            intent = intents.get(r.get("intent_id"))
            if _sell_coverage(r, intent) == "partial":
                continue  # 잔량 대조 보류(load_reconciliation_*) 몫
            key = _record_trigger_key(r, intent)
            if key:
                keys.add(key)
    return keys


def load_reconciliation_trigger_keys(
        log_dir: str | None, strict: bool = False) -> set[str]:
    """대조 전 중복 매도 보류 트리거 키 집합.

    접수 여부 불명 매도와 부분 접수 매도(잔량 남음)를 잡는다.
    완료(sold 전량)와 구분한다: 전량 완료 기록이나 수량으로
    전량이 확인되는 대조 기록이 남으면 풀리고, 그 전에는 같은
    신호로 다시 팔지 않는다. 부분 접수를 완료로 세지 않되
    자동 재주문은 막아, 상태가 already_sold가 아니라 보류
    (reconciliation_required)로 기록되게 한다(H1). 잔량은
    다음 날 daily_run이 처리한다. 전량 수량을 명시한 대조
    기록은 완료 상태 전환이며 같은 트리거 잔량 재주문 상태가
    되지 않는다(M6). 부분 접수 잔량의 동일 트리거 장중 자동
    재주문은 지원하지 않고 별도 잔량 대조나 익일 daily로
    처리한다. 전량 대조 기록은 실제 주문 내역 근거가 필수이며
    단순 해제를 위해 부분 접수 수량을 전량으로 기록하면
    안 된다.
    """
    keys: set[str] = set()
    records = []
    for name, idx, r in _read_intraday_log_rows(log_dir, strict):
        if after_account_epoch(r.get("run_at"), r.get("date")):
            records.append((str(r.get("date") or ""),
                            str(r.get("run_at") or ""), name, idx, r))
    cleaned = _clean_log_rows([r for *_x, r in records])
    records = [(d, t, n, i, cleaned[k])
               for k, (d, t, n, i, _r) in enumerate(records)]
    paired = outcome_intent_ids([r for *_x, r in records])
    intents = intent_by_id([r for *_x, r in records])
    for _d, _t, _n, _i, r in sorted(records):
        if is_order_intent(r) and r["intent_id"] in paired:
            continue  # 결과 기록 쪽 판정을 따른다
        intent = intents.get(r.get("intent_id"))
        if is_reconciliation_resolution(r) \
                and r.get("order_side") == "sell":
            if r.get("intent_id"):
                if intent is None or not is_valid_outcome(intent, r):
                    continue
            key = _record_trigger_key(r, intent)
            if key:
                if r.get("reconciliation_outcome") == "accepted" \
                        and _sell_coverage(r, intent) == "partial":
                    keys.add(key)  # 부분 접수 확인: 잔량 보류 유지
                else:
                    keys.discard(key)
            # trigger_key 없는 해제는 종목 트리거 전부를 지우지
            # 않는다(재검수 H3). 어느 신호를 대조했는지 특정해야 한다.
            continue
        if needs_reconciliation(r, "sell") \
                or r.get("sell_status") == "sell_error":
            key = _record_trigger_key(r, intent)
            if key:
                keys.add(key)
        elif r.get("sold") is True:
            key = _record_trigger_key(r, intent)
            if key:
                if _sell_coverage(r, intent) == "partial":
                    keys.add(key)  # 부분 접수: 잔량 대조 보류
                else:
                    keys.discard(key)  # 전량 완료가 부분 보류를 푼다
    return keys


def _sev3_rcept_no(disclosure: dict | None) -> str | None:
    """의무 매도 사유가 된 severity 3 이벤트의 접수번호(최신 것)."""
    def event_day(ev) -> str:
        # 날짜 없는 이벤트는 가장 오래된 것으로 본다. str(None)
        # ("None")으로 비교하면 날짜 문자열보다 커져 최신이 된다.
        value = ev.get("event_dt")
        if isinstance(value, date):
            return value.isoformat()
        return value if isinstance(value, str) else ""

    found = None
    events = (disclosure or {}).get("events") \
        if isinstance(disclosure, dict) else None
    for ev in events or []:
        if not isinstance(ev, dict):
            continue
        severity = _severity(ev.get("severity"))
        if severity is not None and severity >= 3 \
                and isinstance(ev.get("rcept_no"), (str, int)) \
                and str(ev.get("rcept_no")):
            if found is None or event_day(ev) > event_day(found):
                found = ev
    return str(found["rcept_no"]) if found else None


def run_intraday(holdings: list[dict] | None = None,
                 scores: dict | None = None,
                 disclosures: dict | None = None,
                 prices: dict | None = None,
                 execute: bool = False,
                 client=None,
                 log_dir: str | None = LOG_DIR,
                 run_date: str | None = None,
                 purchase_dates: dict | None = None,
                 sold_trigger_keys: set[str] | None = None,
                 plan: dict | None = None,
                 plan_quotes: dict | None = None,
                 now_time=None,
                 llm_warnings_path: str | None = None,
                 intraday_disclosures: dict | None = None,
                 corp_code_map: dict | None = None,
                 dart_fetch_rows=None) -> list[dict]:
    """장중 감시 1회. 보유 종목별 기록 목록을 반환하고 JSONL에 추가한다.

    holdings/scores/disclosures/prices를 주입하면 네트워크 없이
    테스트할 수 있다. 실제 실행에서는 잔고(kt00018), risk_scores
    최신 스냅샷, 최근 credit_events, 현재가(ka10001)를 조회하고,
    보유·계획 종목의 당일 공시를 OpenDART list.json으로 직접
    조회해 합친다(credit_events는 매일 06:00 KST 1회만 갱신).
    intraday_disclosures(직접 조회 결과)나 corp_code_map+
    dart_fetch_rows(목 조회 함수)를 주입하면 그 경로도 네트워크
    없이 테스트할 수 있다. 주입이 없으면 환경변수 DART_API_KEY로
    실제 조회하며, 키가 없거나 조회에 실패하면 당일 공시 미확인으로
    기록하고 계획 매수를 fail-closed로 막는다.
    조회가 실패한 종목은 매도하지 않고 실패 사유를 기록한다.
    execute=True일 때만 긴급 트리거 종목에 모의 매도 주문을 넣는다.
    오늘 계획 파일이 있으면 실행 창 매수 판정 기록(record_type=
    "execution")이 뒤에 붙는다. plan/plan_quotes/now_time을 주입하면
    네트워크와 실제 시각 없이 테스트할 수 있다. 잔고 조회가 실패하면
    보유를 모르므로 계획 매수도 실행하지 않는다(fail-safe).
    """
    if run_date is None:
        run_date = date.today().isoformat()
    if not isinstance(run_date, str):
        raise ValueError(f"run_date는 YYYY-MM-DD 문자열이어야 합니다: "
                         f"{run_date!r}")
    try:
        today = date.fromisoformat(run_date)
    except ValueError:
        raise ValueError(f"run_date 형식이 아닙니다: {run_date!r}")
    if log_dir is not None and not isinstance(log_dir, str):
        raise TypeError(f"log_dir는 문자열 또는 None이어야 합니다: "
                        f"{type(log_dir).__name__}")
    if log_dir and os.path.exists(log_dir) \
            and not os.path.isdir(log_dir):
        raise RuntimeError(f"log_dir가 폴더가 아닙니다: {log_dir}")
    run_at = datetime.now().astimezone().isoformat(timespec="seconds")
    if llm_warnings_path is None and log_dir:
        llm_warnings_path = os.path.join(log_dir, "llm_warnings.json")

    if execute:
        # 운영 폴더에 실주문 기록을 남길 때는 날짜가 오늘이어야
        # 한다(클로드 v8 재검수 중간 1). 과거 날짜로 실행하면
        # 기록이 초기화 이전 파일명에 들어가 모든 보류 로더가
        # 건너뛰므로, 부분 접수·불명 매도 보류가 보이지 않아
        # 다음 회차 중복 매도가 가능하다. 테스트 주입 경계
        # (임시 폴더)는 날짜 고정 픽스처를 쓰므로 운영 폴더일
        # 때만 막고, CLI는 cli_guard_error가 따로 막는다.
        if log_dir and os.path.normcase(os.path.realpath(log_dir)) \
                == os.path.normcase(os.path.realpath(LOG_DIR)) \
                and run_date != date.today().isoformat():
            raise RuntimeError(
                "실주문은 --date 변경 불가(오늘 날짜만 기록)")
        if log_dir == "":
            raise RuntimeError(
                "실주문에는 log_dir가 필요합니다(의도 기록·잠금 없이 "
                "주문하지 않음).")
        if log_dir is None and holdings is None:
            # 실제 잔고를 조회해 주문하는 경로는 의도 기록·잠금이
            # 있어야 한다. log_dir=None은 보유를 주입하는 테스트
            # 경계로만 남긴다(daily_run과 같은 주입 경계).
            raise RuntimeError(
                "실주문에는 log_dir가 필요합니다(의도 기록·잠금 없이 "
                "주문하지 않음).")
        if client is None:
            raise RuntimeError("--execute에는 키움 클라이언트가 필요합니다.")
        if not getattr(client, "mock", False):
            raise RuntimeError("실계좌 주문은 비활성화되어 있습니다(모의투자만 허용).")

    # 잔고 조회/검증 실패: 보유를 모르니 매도도 계획 매수도 하지
    # 않는다. 반환값이 None/문자열/dict면 보유 없음으로 둔갑해
    # 계획 매수만 진행되던 구멍을 daily_run 검증 재사용으로 막는다
    # (2027-01-01 intraday 감사). 중복 행·깨진 수량도 같다.
    if holdings is None:
        if client is None:
            raise RuntimeError("보유 종목 조회에는 키움 클라이언트가 필요합니다.")
        try:
            holdings = client.holdings_detail()
        except Exception as e:
            records = [_error_record(
                run_date, run_at, "no_sell_holdings_error",
                f"잔고 조회 실패로 매도·계획 매수 금지(fail-safe): {e}")]
            _append_log(log_dir, run_date, records)
            return records
    try:
        holdings = _validate_holdings(holdings)
    except Exception as e:  # noqa: BLE001 - 보유 불명은 전부 금지
        # _validate_holdings는 모양 위반에 RuntimeError, 반복
        # 불가능한 값(int 등)에 TypeError를 낸다.
        records = [_error_record(
            run_date, run_at, "no_sell_holdings_error",
            f"보유 목록 검증 실패로 매도·계획 매수 금지"
            f"(fail-closed): {e}")]
        _append_log(log_dir, run_date, records)
        return records
    codes = [h["stock_code"] for h in holdings]
    execution_plan = plan
    plan_load_error = None
    if execution_plan is None:
        try:
            execution_plan = load_plan(log_dir, run_date)
        except Exception as e:
            # load_plan은 OSError/ValueError를 None으로 삼키지만
            # 그 밖의 예외(깊게 중첩된 JSON의 RecursionError 등)가
            # 전파되면 긴급 매도 전에 전체가 죽는다(챗지피티 검수
            # M3). 격리해 계획 매수만 막는다.
            execution_plan = None
            plan_load_error = (f"계획 파일 읽기 실패: "
                               f"{type(e).__name__}: {e}")
    # 깨진 계획은 계획 매수만 막고 긴급 매도는 유지한다.
    execution_plan, plan_error = _clean_plan(execution_plan)
    if plan_load_error:
        plan_error = plan_load_error
    plan_items = (execution_plan or {}).get("items") or []
    # 완료 항목도 점수/공시를 본다(게이트 그림자 재생용, 주문 무관).
    all_plan_codes = [i["stock_code"] for i in plan_items]
    watch_codes = list(dict.fromkeys(codes + all_plan_codes))

    data_errors: dict[str, str] = {}
    if purchase_dates is None:
        try:
            purchase_dates, _bans = load_position_history(
                log_dir, run_date)
        except Exception as e:
            # 매수일을 모르면 severity 3은 30일 창 보수 판정으로
            # 매도를 유지하되, 재진입 금지 확인이 안 되므로 계획
            # 매수는 data_error로 막는다.
            purchase_dates = {}
            for c in watch_codes:
                data_errors[c] = f"매수 이력 조회 실패: {e}"
    purchase_dates, _purchase_errors = _clean_purchase_dates(
        purchase_dates)
    for c, msg in _purchase_errors.items():
        data_errors.setdefault(c, msg)
    for h in holdings:
        if not h.get("purchase_date") \
                and purchase_dates.get(h["stock_code"]):
            h["purchase_date"] = purchase_dates[h["stock_code"]]
    try:
        if sold_trigger_keys is None:
            sold_trigger_keys = load_sold_trigger_keys(log_dir)
        else:
            sold_trigger_keys = _clean_sold_trigger_keys(
                sold_trigger_keys)
        reconciliation_trigger_keys = \
            load_reconciliation_trigger_keys(log_dir)
        _buy_hold0, sell_hold_codes = load_reconciliation_holds(
            log_dir, run_date)
    except RuntimeError as e:
        # 깨진 코드 접수·불명 기록의 전체 중단 정책은 유지하되
        # (주문 없이 그대로 raise, CLI exit 유지), 중단 사실은
        # 기록으로 남긴다. 주입 경계 오류(TypeError/ValueError)는
        # 여기서 잡지 않는다(클로드 검수 권장).
        try:
            _append_log(log_dir, run_date, [_error_record(
                run_date, run_at, "log_abort_no_trade",
                f"로그 중단 조건으로 매도·계획 매수 없이 전체 "
                f"중단(fail-closed): {e}")])
        except Exception:
            pass  # 기록 실패가 원래 중단 사유를 가리지 않게 한다
        raise

    # 점수/공시 조회·입력 실패는 종목별 data_error로 바꿔 계획
    # 매수를 막되, 다른 신호의 긴급 매도는 유지한다.
    if scores is None and watch_codes:
        try:
            scores = fetch_scores(watch_codes)
        except Exception as e:
            for c in watch_codes:
                data_errors.setdefault(c, f"점수 조회 실패: {e}")
            scores = {}
    scores, _score_errors = _clean_scores(scores, watch_codes)
    for c, msg in _score_errors.items():
        data_errors.setdefault(c, msg)
    if disclosures is None and watch_codes:
        try:
            # 규칙 공시만 먼저 읽는다. LLM 경고 파일을 여기서 함께
            # 적용하면 깨진 파일(예: warning=Infinity)이 공시 조회
            # 실패로 둔갑해 규칙 severity 3 이벤트까지 버려지고
            # 긴급 매도가 막힌다. LLM 적용은 아래 병합 뒤 한 번만,
            # 실패를 격리해 따로 한다.
            disclosures = check_disclosures(watch_codes, today=today)
        except Exception as e:
            for c in watch_codes:
                data_errors.setdefault(c, f"공시 조회 실패: {e}")
            disclosures = {}
    disclosures, _disc_errors = _clean_disclosures(
        disclosures, watch_codes)
    for c, msg in _disc_errors.items():
        data_errors.setdefault(c, msg)
    # 공시 평가 누락을 병합 전에 잡는다(H3). check_disclosures는
    # 요청한 전 종목에 행을 돌려주므로(사건 없음도 events=[] 행)
    # 행 자체가 없으면 누락이다. merge_intraday_disclosures가
    # 없는 종목에 빈 평가를 만들어 누락이 가려지므로 여기서
    # 먼저 기록한다. 계획 매수 차단은 아래 계획 단계에서 한다.
    missing_disclosure_codes = {c for c in watch_codes
                                if c not in disclosures}
    # 당일 공시 직접 조회: credit_events(06:00 1회 갱신)에 아직 없는
    # 오늘 공시를 보유·계획 종목에 대해 OpenDART list.json으로 확인해
    # 합친다. 미확인 종목은 아래 실행 창에서 매수가 차단된다.
    if intraday_disclosures is None:
        try:
            intraday_disclosures = check_intraday_disclosures(
                watch_codes, corp_code_map=corp_code_map, today=today,
                fetch_rows=dart_fetch_rows)
        except Exception as e:
            intraday_disclosures = {
                c: _unverified_entry(
                    run_date,
                    f"장중 직접 조회 실패: 당일 공시 미확인: {e}")
                for c in watch_codes}
    intraday_disclosures = _clean_intraday_disclosures(
        intraday_disclosures, watch_codes, run_date)
    # 주입 결과에 없는 종목은 확인한 것으로 치지 않는다.
    for code in watch_codes:
        intraday_disclosures.setdefault(code, _unverified_entry(
            run_date, "장중 직접 조회 결과 없음: 당일 공시 미확인"))
    try:
        disclosures = merge_intraday_disclosures(
            disclosures, intraday_disclosures, today=today)
    except Exception as e:
        # 병합 실패가 긴급 매도를 막지 않게 규칙 공시만 유지하고
        # 전 종목 미확인으로 계획 매수를 막는다.
        for code in watch_codes:
            intraday_disclosures[code] = _unverified_entry(
                run_date, f"당일 공시 병합 실패: 미확인: {e}")
    disclosure_unverified = {
        code: (check.get("error") or "당일 공시 미확인")
        for code, check in intraday_disclosures.items()
        if check.get("status") != "checked"}
    # LLM 경고 파일 격리: 깨진 파일이 크래시해도 규칙 경고와
    # severity 3/critical 긴급 매도는 그대로 진행한다. 실패는
    # data_error에 넣지 않는다(data_error는 축소 매도와 계획 매수
    # 시세를 막는 신호라, LLM 파일 문제로 번지면 안 된다).
    # 기록에만 llm_warnings_error로 남긴다.
    llm_warnings_error = None
    if llm_warnings_path and disclosures:
        try:
            disclosures = apply_llm_warnings_file(
                disclosures, llm_warnings_path, today=today)
        except Exception as e:
            llm_warnings_error = (
                f"LLM 경고 파일 적용 실패, 규칙 경고 유지: "
                f"{type(e).__name__}: {e}")
        else:
            disclosures, _llm_errors = _clean_disclosures(
                disclosures, watch_codes)
            for c, msg in _llm_errors.items():
                data_errors.setdefault(c, msg)
    prices = _clean_prices(prices)

    records: list[dict] = []
    for h in holdings:
        code = h["stock_code"]
        row = scores.get(code)
        score = None
        if row is not None:
            score = {"band": row.get("band"), "z2": row.get("z2"),
                     "impairment_pct": row.get("impairment_pct"),
                     "audit_opinion_class": row.get("audit_opinion_class"),
                     "equity": row.get("equity"),
                     "equity_source": row.get("equity_source"),
                     "corp_name": (row.get("companies") or {}).get("corp_name")
                                  or row.get("corp_name")}
        disclosure = disclosures.get(code)

        # 현재가 조회 실패는 기록만 한다. 의무 매도는 막지 않는다.
        current_price = None
        price_error = None
        if prices is not None:
            current_price = prices.get(code)
            if current_price is None:
                price_error = "현재가 없음"
        elif client is not None:
            try:
                current_price = _price(client, code)
            except Exception as e:
                price_error = str(e)
        data_error = data_errors.get(code)
        if price_error and not data_error:
            data_error = f"현재가 조회 실패: {price_error}"

        sell_plan = evaluate_holding(
            h, score, disclosure, data_error=data_error, today=today)
        trigger = (sell_plan["reason_code"]
                   if sell_plan["reason_code"] in INTRADAY_TRIGGER_REASONS
                   and sell_plan["sell_qty"] > 0 else None)
        record = {
            "record_type": "intraday",
            "date": run_date,
            "run_at": run_at,
            "stock_code": code,
            "corp_name": sell_plan.get("corp_name") or h.get("corp_name")
                         or NAMES.get(code),
            "band": sell_plan.get("band"),
            "z2": (score or {}).get("z2"),
            "impairment_pct": (score or {}).get("impairment_pct"),
            "warning": sell_plan.get("warning"),
            "disclosure_source": (disclosure or {}).get("source", "rule"),
            "llm_warnings_error": llm_warnings_error,
            "alert": sell_plan.get("alert", False),
            "alert_reasons": sell_plan.get("alert_reasons", []),
            "disclosure_events": (disclosure or {}).get("events", []),
            "intraday_disclosure_status": (disclosure or {}).get(
                "intraday_disclosure_status"),
            "intraday_disclosure_error": (disclosure or {}).get(
                "intraday_disclosure_error"),
            "intraday_disclosure_raw_count": (disclosure or {}).get(
                "intraday_disclosure_raw_count"),
            "intraday_disclosure_events": (disclosure or {}).get(
                "intraday_disclosure_events", []),
            "held_qty": sell_plan.get("held_qty"),
            "current_price": current_price,
            "price_error": price_error,
            "data_error": data_error,
            "trigger": trigger,
            "trigger_rcept_no": (_sev3_rcept_no(disclosure)
                                 if trigger == "sell_severity3" else None),
            "decision": sell_plan["decision"] if trigger else "HOLD",
            "daily_decision": sell_plan["decision"],
            "reason_code": sell_plan["reason_code"],
            "reasons": sell_plan["reasons"],
            "reason": " / ".join(sell_plan["reasons"]),
            "purchase_date": sell_plan.get("purchase_date"),
            "reentry_ban_until": sell_plan.get("reentry_ban_until"),
            "review_required": sell_plan.get("review_required", False),
            "sell_qty": 0,
            "planned_sell_qty": sell_plan["sell_qty"] if trigger else 0,
            "sold": False,
            **not_submitted_fields("sell"),
            "sell_status": "hold",
            "sell_error": None,
            "ord_no": None,
        }
        if record["intraday_disclosure_status"] != "checked":
            # 미확인만으로 팔지는 않지만, 조용히 통과시키지 않고
            # 기록에 상태를 남긴다. 계획 매수는 아래에서 차단된다.
            record["reasons"] = record["reasons"] + [
                "당일 공시 미확인(장중 OpenDART 직접 조회 실패): "
                f"{record['intraday_disclosure_error']}"]
            record["reason"] = " / ".join(record["reasons"])
        if llm_warnings_error:
            record["reasons"] = record["reasons"] + [llm_warnings_error]
            record["reason"] = " / ".join(record["reasons"])
        if trigger:
            # 매도 가능 수량을 넘기지 않는다(미체결/결제 전 수량 보호).
            # tradeable_qty는 _validate_holdings가 엄격 검증해
            # int 또는 None(깨짐)이다(H2: "1,0"·2.9 같은 깨진
            # 값이 정상 수량으로 둔갑하지 않는다). 있는데 깨졌으면
            # 전량 매도로 폴백하지 않고 0으로 막는다. 필드 자체가
            # 없으면 보유 수량 전량이 상한이다(기존 계약).
            qty = sell_plan["sell_qty"]
            tradeable_broken = False
            if "tradeable_qty" in h:
                tradeable = h.get("tradeable_qty")
                if isinstance(tradeable, int) \
                        and not isinstance(tradeable, bool) \
                        and tradeable >= 0:
                    qty = min(qty, tradeable)
                else:
                    qty = 0
                    tradeable_broken = True
            record["sell_qty"] = qty
            key = _trigger_key(record)
            if code in sell_hold_codes:
                # 트리거 키가 달라도(새 접수번호, critical↔
                # severity 3 전환) 불명 매도·당일 부분 접수된
                # 긴급 전량 매도 종목은 다시 팔지 않는다(H4).
                # load_reconciliation_holds가 종목 단위 보류를
                # 만들고 잠금 안 재확인도 같은 로더를 쓴다.
                record["sell_qty"] = 0
                record["sell_status"] = "reconciliation_required"
                record["reconciliation_required"] = True
                record["reasons"] = record["reasons"] + [
                    "접수 여부 불명 매도 또는 당일 부분 접수된 "
                    "긴급 전량 매도가 있어 종목 단위로 중복 "
                    "매도하지 않음(잔량은 익일 daily 또는 전량 "
                    "대조 기록으로 처리)"]
                record["reason"] = " / ".join(record["reasons"])
            elif key in reconciliation_trigger_keys:
                record["sell_qty"] = 0
                record["sell_status"] = "reconciliation_required"
                record["reconciliation_required"] = True
                record["reasons"] = record["reasons"] + [
                    "접수 여부 불명 매도가 대조 전이라 중복 매도하지 않음"]
                record["reason"] = " / ".join(record["reasons"])
            elif key in sold_trigger_keys:
                record["sell_qty"] = 0
                record["sell_status"] = "already_sold_trigger"
                record["reasons"] = record["reasons"] + [
                    "같은 신호로 이미 매도한 기록이 있어 중복 매도하지 않음"]
                record["reason"] = " / ".join(record["reasons"])
            elif qty <= 0:
                record["sell_status"] = "no_tradeable_qty"
                if tradeable_broken:
                    record["reasons"] = record["reasons"] + [
                        "매도 가능 수량(tradeable_qty)이 깨져 있어 "
                        "전량 매도로 폴백하지 않고 매도하지 않음"]
                    record["reason"] = " / ".join(record["reasons"])
            elif execute:
                # 잠금 안에서 보류를 재확인하고 의도 기록을 먼저
                # 남긴 뒤 주문한다(intent pre-persist).
                try:
                    with order_submit_lock(log_dir):
                        try:
                            _bh, sell_hold_now = \
                                load_reconciliation_holds(
                                    log_dir, run_date, strict=True)
                            sold_keys_now = load_sold_trigger_keys(
                                log_dir, strict=True)
                            recon_keys_now = \
                                load_reconciliation_trigger_keys(
                                    log_dir, strict=True)
                            full_sold_now = today_full_sold_codes(
                                log_dir, run_date, strict=True)
                        except (OSError, RuntimeError) as e:
                            # 초기 로드 뒤에 생긴 깨진 코드 불명
                            # 기록(N1 중단)도 전체를 죽이지 않고
                            # 이 종목 보류로 남긴다(daily_run L-a와
                            # 같은 정책).
                            record["sell_status"] = "log_unreadable"
                            record["sell_error"] = (
                                f"원장 읽기 실패로 주문하지 않음"
                                f"(fail-closed): {e}")
                            records.append(record)
                            continue
                        # 접수 완료된 매도는 보류가 풀려 있어도 다시
                        # 팔지 않는다. 완료/보류 트리거와 오늘 전량
                        # 매도를 잠금 안에서 다시 읽는다(재검수 H1).
                        already_done = (
                            (key and (key in sold_keys_now
                                      or key in recon_keys_now))
                            or code in full_sold_now)
                        if unreadable_log_files(
                                log_dir,
                                before_date=ACCOUNT_EPOCH[:10]):
                            record["sell_status"] = "log_unreadable"
                            record["sell_error"] = (
                                "읽을 수 없는 로그가 있어 "
                                "주문하지 않음(fail-closed)")
                        elif code in sell_hold_now or already_done:
                            record["sell_qty"] = 0
                            if code in sell_hold_now or (
                                    key and key in recon_keys_now):
                                # 불명·부분 접수 잔량 보류는
                                # already_sold가 아니다(H1).
                                record["sell_status"] = \
                                    "reconciliation_required"
                                record["reconciliation_required"] = True
                            else:
                                record["sell_status"] = \
                                    "already_sold_trigger"
                            record["reasons"] = record["reasons"] + [
                                "잠금 재확인에서 불명 매도 기록이 있어 "
                                "중복 매도하지 않음"]
                            record["reason"] = " / ".join(
                                record["reasons"])
                            sell_hold_codes.add(code)
                        else:
                            intent_id = new_intent_id()
                            intent = {
                                "date": run_date, "run_at": run_at,
                                "stock_code": code,
                                "corp_name": record.get("corp_name"),
                                "reason_code": record["reason_code"],
                                "trigger_rcept_no": record.get(
                                    "trigger_rcept_no"),
                                "trigger_key": key,
                                # 부분/전량 구분(H1): 의도에도
                                # 보유·매도 수량을 함께 남긴다.
                                "held_qty": record.get("held_qty"),
                                "sell_qty": qty,
                                "reentry_ban_until": record.get(
                                    "reentry_ban_until"),
                                **intent_fields("sell", intent_id),
                            }
                            if log_dir and not append_order_intent(
                                    log_dir,
                                    f"intraday-{run_date.replace('-', '')}.jsonl",
                                    intent):
                                record["sell_status"] = \
                                    "intent_persist_failed"
                                record["sell_error"] = (
                                    "의도 기록 저장 실패로 "
                                    "주문하지 않음(fail-closed)")
                            else:
                                record["intent_id"] = intent_id
                                try:
                                    resp = client.order(
                                        code, qty, price=0,
                                        side="sell", dry_run=False)
                                    record.update(acceptance_fields(
                                        resp, "sell"))
                                    record["sold"] = \
                                        record["order_accepted"] is True
                                    record["sell_status"] = (
                                        record.get("return_msg")
                                        or "accepted"
                                        if record["sold"] else
                                        "unknown"
                                        if record["order_accepted"] is None
                                        else record.get("return_msg")
                                        or "rejected")
                                    if record["sold"] and key:
                                        if _sell_coverage(
                                                record) == "partial":
                                            # 부분 접수: 완료가
                                            # 아니라 잔량 보류(H1).
                                            # 종목 단위 보류도 함께
                                            # 걸어 트리거가 바뀌어도
                                            # 당일 재주문하지 않는다
                                            # (H4, 다음 실행은 로더가
                                            # 같은 보류를 만든다).
                                            reconciliation_trigger_keys.add(
                                                key)
                                            sell_hold_codes.add(code)
                                            record["reasons"] = \
                                                record["reasons"] + [
                                                    f"부분 접수(보유 "
                                                    f"{record.get('held_qty')}주 중 "
                                                    f"{qty}주): 잔량은 대조 "
                                                    f"보류로 자동 재주문하지 "
                                                    f"않고 다음 daily_run이 "
                                                    f"처리"]
                                            record["reason"] = \
                                                " / ".join(
                                                    record["reasons"])
                                        else:
                                            sold_trigger_keys.add(key)
                                    elif record["order_accepted"] is None:
                                        sell_hold_codes.add(code)
                                        if key:
                                            reconciliation_trigger_keys.add(
                                                key)
                                except Exception as e:
                                    record.update(unknown_fields("sell"))
                                    record["sell_status"] = "sell_error"
                                    record["sell_error"] = str(e)
                                    sell_hold_codes.add(code)
                                    if key:
                                        reconciliation_trigger_keys.add(key)
                                # 결과도 잠금 안에서 즉시 남긴다.
                                if log_dir:
                                    record["outcome_persisted"] = True
                                    if not append_order_intent(
                                            log_dir,
                                            f"intraday-{run_date.replace('-', '')}.jsonl",
                                            record):
                                        record["outcome_persisted"] = False
                except OrderLockUnavailable as e:
                    record["sell_status"] = "order_lock_unavailable"
                    record["sell_error"] = str(e)
            else:
                record["sell_status"] = "dry_run"
        elif sell_plan["sell_qty"] > 0:
            # distress/축소 등 긴급 트리거가 아닌 매도 계획은
            # 장중에는 실행하지 않고 다음 daily_run 판단으로 넘긴다.
            record["sell_status"] = "deferred_to_daily"
            record["reasons"] = record["reasons"] + [
                "장중 긴급 트리거(severity 3/critical)가 아니라 "
                "기록만 남기고 매일 아침 판단에서 처리"]
            record["reason"] = " / ".join(record["reasons"])
        records.append(record)

    # --- 실행 창 매수: 아침 계획 파일을 실행/대기/건너뛰기만 한다 ---
    if plan_error:
        records.append(_error_record(
            run_date, run_at, "plan_broken_no_buy",
            f"계획이 깨져 계획 매수를 실행하지 않음"
            f"(fail-closed, 긴급 매도는 유지): {plan_error}"))
    elif execution_plan and execution_plan.get("items"):
        urgent_blocks: dict[str, str] = {}
        # 불명 매수·불명 severity3 매도 종목은 대조 전까지 매수 보류.
        # 이번 실행에서 방금 생긴 불명 매도도 즉시 포함한다.
        # 이 조회가 매도 뒤에 크래시하면 이미 확정된 매도 기록까지
        # 반환·append가 끊긴다. 실패하면 기록을 보존하고 계획
        # 매수만 fail-closed로 막는다(클로드 검수 (a)).
        plan_load_error = None
        try:
            # strict: 손상 JSONL이 있으면 계획 매수를 실행하지
            # 않는다(H5). 비strict면 깨진 행을 건너뛰어 그 행이
            # 불명 매수였어도 정상 계획 매수가 나갔다. 잠금 안
            # execution_window.load_unresolved_buy_codes도 같은
            # 기준으로 중단하므로 잠금 직전 손상도 막힌다.
            buy_hold, _sell_hold = load_reconciliation_holds(
                log_dir, run_date, strict=True)
        except Exception as e:
            plan_load_error = e
            buy_hold = {i["stock_code"]
                        for i in execution_plan["items"]}
            records.append(_error_record(
                run_date, run_at,
                "plan_reconciliation_error_no_buy",
                f"계획 단계 보류 조회 실패로 계획 매수를 실행하지 "
                f"않음(fail-closed, 매도 기록 보존): "
                f"{type(e).__name__}: {e}"))
        for r in records:
            if needs_reconciliation(r, "buy") or (
                    needs_reconciliation(r, "sell")
                    and r.get("reason_code") == "sell_severity3"):
                buy_hold.add(r.get("stock_code"))
        for i in execution_plan["items"]:
            if i["stock_code"] in buy_hold:
                urgent_blocks[i["stock_code"]] = \
                    "접수 여부 불명 주문 대조 전 매수 보류"
        # 그림자 재생용으로 완료 항목까지 긴급 차단을 판정한다.
        # 실주문 판정은 pending 항목에서만 이 값을 쓴다.
        for code in list(dict.fromkeys(
                i["stock_code"] for i in execution_plan["items"])):
            band = (scores.get(code) or {}).get("band")
            if band in ("critical", "distress"):
                urgent_blocks[code] = f"{band} 구간 전환"
                continue
            item = next(i for i in execution_plan["items"]
                        if i["stock_code"] == code)
            # 안전 게이트: 아침 이후 새 공시(신용 이벤트)는 강제
            # 실행에서도 통과시키지 않는다. 아침에 이미 알고 있던
            # 공시는 다시 세지 않는다. 옛 계획 파일(전체 목록 없음)은
            # severity 3 신규만으로 판정한다.
            known_all = item.get("known_disclosure_rcept_nos")
            known_raw = known_all if known_all is not None \
                else item.get("known_sev3_rcept_nos")
            if known_raw is not None and not isinstance(
                    known_raw, (list, tuple, set)):
                # 목록이 아니면 문자 분해/크래시 대신 차단한다.
                urgent_blocks[code] = "계획의 기지 공시 목록 형식 깨짐"
                continue
            known = {str(v) for v in known_raw or []
                     if isinstance(v, (str, int))
                     and not isinstance(v, bool)}
            new_events = []
            for ev in (disclosures.get(code) or {}).get("events") or []:
                sev = _severity(ev.get("severity")) or 0
                rcept = str(ev.get("rcept_no")) if ev.get("rcept_no") else None
                if known_all is not None:
                    if sev >= 1 and rcept not in known:
                        new_events.append(ev)
                elif sev >= 3 and rcept not in known:
                    new_events.append(ev)
            if new_events:
                top = max(new_events,
                          key=lambda e: _severity(e.get("severity")) or 0)
                urgent_blocks[code] = (
                    "아침 판단 이후 새 공시 발생"
                    f"(심각도 {top.get('severity')}, "
                    f"접수번호 {top.get('rcept_no')})")
        # 계획 종목 필수 입력 완전성(H3): 점수 행이 없거나 band가
        # 유효 구간이 아니거나 공시 평가가 누락이면 계획 매수를
        # 막는다. 점수/공시가 비어 있어도 당일 직접 조회가
        # checked이고 시세가 정상이면 차단 사유가 없어 매수가
        # 나가던 구멍이다. 긴급 매도는 위에서 이미 확정됐고
        # 이 검사는 계획 매수에만 닿는다.
        # 단, data_errors에만 넣고 urgent_blocks에는 넣지 않는다
        # (클로드 재검수 N1). urgent는 아침 이후 새 위험 신호
        # 전용이라, 일시 데이터 오류를 urgent에 넣으면 그날
        # 계획이 영구 SKIP으로 확정되고 그림자 표본도 오염된다.
        # 차단은 아래에서 data_error 종목 시세를 비워 WAIT로
        # 대기시키는 것으로 이미 되고, 15:00 이후 첫 실행이면
        # quote_unavailable_at_force(15:20 초과면 window_expired)
        # SKIP으로 만료된다.
        for code in list(dict.fromkeys(
                i["stock_code"] for i in execution_plan["items"])):
            problems = []
            row = scores.get(code)
            if row is None:
                problems.append("점수 행 없음")
            elif row.get("band") not in VALID_BANDS:
                problems.append(
                    f"점수 구간 유효하지 않음: {row.get('band')!r}")
            if code in missing_disclosure_codes:
                problems.append("공시 평가 누락")
            if problems:
                msg = ("계획 종목 필수 입력 누락으로 계획 매수 차단: "
                       + ", ".join(problems))
                data_errors.setdefault(code, msg)
        quotes = _clean_plan_quotes(plan_quotes)
        if plan_quotes is not None and not isinstance(plan_quotes, dict):
            # 깨진 시세 주입을 클라이언트 조회로 폴백하면 게이트를
            # 우회할 수 있어 전 종목 조회 실패로 막는다.
            quotes = {i["stock_code"]: {"price": None,
                                        "change_pct": None}
                      for i in execution_plan["items"]}
        # 이미 실행/건너뜀 항목도 시세를 계속 본다. 실주문보다
        # 엄격한 게이트 그림자 조합이 늦게 회복해 진입했을지를
        # 기록으로 재생하기 위해서다(주문 경로는 pending만 본다).
        shadow_codes = list(dict.fromkeys(
            i["stock_code"] for i in execution_plan["items"]))
        for code in shadow_codes:
            if code in data_errors:
                # 점수/공시 조회 실패는 안전 게이트다. 주입된 시세가
                # 있어도 게이트 통과로 치지 않는다(강제 실행도 못 풂).
                quotes[code] = {"price": None, "change_pct": None}
                continue
            if code in quotes:
                continue
            if client is not None:
                try:
                    quotes[code] = _quote(client, code)
                except Exception:
                    quotes[code] = {"price": None, "change_pct": None}
        # 계획 파일 단위 잠금(log_dir)으로 실행 구간 전체를 감싼다.
        # 장중 작업과 마감 작업이 겹쳐도 같은 잠금을 공유하므로
        # 한쪽만 주문하고, 다른 쪽은 plan_lock_unavailable 기록만
        # 남긴다. 계획 재읽기와 최종 상태 저장도 잠금 안에서
        # 끝나므로 여기서 사후 저장하지 않는다(낡은 사본이
        # accepted를 pending으로 되돌리는 것 방지).
        plan_now = now_time if now_time is not None \
            else datetime.now().time()
        plan_time_error = None
        try:
            _parse_time(plan_now)
        except (TypeError, ValueError) as e:
            plan_time_error = e
            # 시각이 깨졌으면 실행 창 판정을 할 수 없어 계획
            # 매수만 막는다(긴급 매도 기록은 이미 확정됐다).
            records.append(_error_record(
                run_date, run_at, "plan_time_broken_no_buy",
                f"실행 시각이 깨져 계획 매수를 실행하지 않음"
                f"(fail-closed): {e}"))
        # 보류 조회/시각 오류면 위 error record가 계획 매수 차단을
        # 이미 남겼으므로 execute_plan을 부르지 않는다.
        if plan_load_error is None and plan_time_error is None:
            try:
                execution_records = execute_plan(
                    execution_plan, plan_now, quotes=quotes,
                    execute=execute, client=client,
                    urgent_blocks=urgent_blocks,
                    disclosure_unverified=disclosure_unverified,
                    run_date=run_date, run_at=run_at,
                    log_dir=log_dir)
            except Exception as e:
                # 계획 실행 중 예외로 긴급 매도 기록까지 잃지
                # 않는다. 일부 주문이 나갔을 수 있어 계획 파일
                # ordering 상태와 로그 대조가 필요하다.
                records.append(_error_record(
                    run_date, run_at, "plan_execution_error",
                    f"계획 실행 중 오류로 중단(일부 주문 여부 "
                    f"대조 필요): {type(e).__name__}: {e}"))
            else:
                for r in execution_records:
                    r["llm_warnings_error"] = llm_warnings_error
                records.extend(execution_records)

    _append_log(log_dir, run_date, records)
    return records


def _append_log(log_dir: str | None, run_date: str,
                records: list[dict]) -> None:
    """장중 기록을 한 번의 os.write로 append한다(클로드 재검수 N2).

    잠금 밖 버퍼 쓰기를 기록마다 반복하면 동시 실행 줄과 섞이거나
    잘려 깨진 행이 생기고, strict 재확인이 그 한 줄 때문에 이후
    매도를 전부 보류한다. payload 하나로 만들어 append 모드
    fd에 한 번만 쓰는 daily_run 공통 헬퍼를 쓴다.
    """
    if not log_dir:
        return
    os.makedirs(log_dir, exist_ok=True)
    path = os.path.join(log_dir,
                        f"intraday-{run_date.replace('-', '')}.jsonl")
    _append_jsonl_records(path, records)


def cli_guard_error(args) -> str | None:
    """CLI 인자 조합이 운영 규칙을 어기면 오류 문구, 아니면 None.

    daily_run과 같은 규칙이다(클로드 v8 재검수 중간 1):
    --execute는 --date/--log-dir 변경 불가. 과거 날짜나 다른
    폴더에 실주문 기록이 남으면 보류 로더가 그 기록을 보지
    못해 중복 매도가 가능하다.
    """
    if args.execute and (
            os.path.normcase(os.path.realpath(args.log_dir))
            != os.path.normcase(os.path.realpath(LOG_DIR))
            or (args.date
                and args.date != date.today().isoformat())):
        return "--execute는 --log-dir/--date 변경 불가입니다."
    return None


def main() -> None:
    ap = argparse.ArgumentParser(description="장중 보유 종목 긴급 감시")
    ap.add_argument("--execute", action="store_true",
                    help="긴급 트리거 시 실제 모의 매도 주문 전송(기본 dry-run)")
    ap.add_argument("--log-dir", default=LOG_DIR)
    ap.add_argument("--date", default=None, help="기록 날짜 YYYY-MM-DD(기본 오늘)")
    args = ap.parse_args()
    guard_error = cli_guard_error(args)
    if guard_error:
        ap.error(guard_error)

    load_env()
    from kiwoom_client import KiwoomClient
    client = KiwoomClient()
    records = run_intraday(execute=args.execute, client=client,
                           log_dir=args.log_dir, run_date=args.date)
    triggered = [r for r in records if r.get("trigger")]
    sold = [r for r in records if r.get("sold")]
    executions = [r for r in records if r.get("record_type") == "execution"]
    print(f"{records[0]['date'] if records else args.date} 장중 감시 "
          f"보유 {len([r for r in records if r.get('stock_code')])}종목, "
          f"긴급 트리거 {len(triggered)}건, 매도 {len(sold)}건, "
          f"계획 실행 {len([r for r in executions if r.get('ordered')])}/"
          f"{len(executions)}건"
          f"{'' if args.execute else ' (dry-run)'}")
    for r in records:
        if r.get("record_type") == "execution":
            print(f"  [계획] {r['stock_code']} {r.get('corp_name') or ''} "
                  f"{r['tranche']}차 {r['action']} {r['order_status']} - "
                  f"{r['reason']}")
        else:
            print(f"  {r.get('stock_code') or '-'} {r.get('corp_name') or ''} "
                  f"{r['decision']} {r['sell_status']} - {r['reason']}")


if __name__ == "__main__":
    main()
