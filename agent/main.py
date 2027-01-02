"""에이전트 메인 루프: 관찰 -> 판단(규칙 엔진) -> 행동 계획 -> 설명.

차단 결정은 규칙 엔진(guardrail)이 내린다. 공시 확인(disclosure_check)은
통과 종목의 최근 신용 이벤트를 읽고 경고 단계(0/1/2)만 매기며, 단계는
위험 예산(risk_budget)의 위험량 배수로만 반영돼 비중이 줄어든다.
LLM_API_KEY가 있으면 LLM이 경고를 상향할 수 있지만, 차단 결정을
뒤집거나 규칙 기반 경고를 완화하지는 못한다.

경계 방어(2027-01-02 감사): 공시 조회가 실패하거나 통과 종목의
경고가 누락·손상됐으면 경고 0으로 진행하지 않고 그 종목을 매수
계획에서 제외한다(daily_run 운영 경로와 같은 정책). guardrail·
allocate 결과가 깨졌으면 크래시 대신 주문 없이 격리하고, 비중이
0 이하이거나 숫자가 아닌 항목은 BUY_PLAN으로 내보내지 않는다.
차단 목록이 손상됐거나 통과·차단이 상충하면 차단이 우선한다.
배분 결과의 경고가 확정 단계보다 낮아지거나 사라지면 제외한다.
"""
from __future__ import annotations

import json
import math
import re
import sys

from disclosure_check import (DEFAULT_LLM_WARNINGS_PATH, attach_warnings,
                              check_disclosures)
from guardrail import check
from risk_budget import (BASE_RISK, DEFAULT_CAP_PCT, allocate,
                         normalize_warning)

# candidates._CODE_RE와 동일: 대문자 코드만 유효(소문자는 손상)
_CODE_RE = re.compile(r"[0-9A-Z]{6}\Z")


def explain(decision: dict) -> str:
    """차단/통과 이유 + 공시 경고 이유를 한 문장으로."""
    if not isinstance(decision, dict):
        return ""
    parts = []
    for key in ("reason", "disclosure_reason"):
        value = decision.get(key)
        if value is None:
            continue
        text = value if isinstance(value, str) else str(value)
        if text:
            parts.append(text)
    return " / ".join(parts)


def _json_safe(value):
    """격리 기록이 JSON으로 나갈 수 있게 비유한 float·비문자열 키 정리."""
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _blocked_entry(item, reason_code: str, reason: str) -> dict:
    entry = dict(item) if isinstance(item, dict) else {"raw": item}
    original = entry.get("decision")
    if original is not None and original != "BLOCK":
        entry["original_decision"] = original
    entry["decision"] = "BLOCK"
    entry["reason_code"] = reason_code
    entry["reason"] = reason
    entry["explanation"] = explain(entry)
    return _json_safe(entry)


def _valid_code(value) -> bool:
    return isinstance(value, str) and bool(_CODE_RE.match(value))


def _code_key(value) -> str:
    """비교용 정규화 키(candidates.normalize_stock_code와 같은 규칙).

    통과·차단·배분 비교는 전부 이 키로 한다. 표기만 다른 같은
    종목(A12345/012345/a12345)이 상충·중복 검사를 빠져나가지
    않게 하기 위함이다.
    """
    out = str(value).strip().upper()
    if out.startswith("A") and out[1:].isascii() and out[1:].isdigit():
        out = out[1:]
    return out.zfill(6) if out.isascii() and out.isdigit() else out


def _finite_number(value) -> float | None:
    """배분 결과 숫자 검증. 문자열·bool은 생산자 계약 위반이라 거부."""
    if isinstance(value, bool) or isinstance(value, (str, bytes)):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _warning_level(value) -> int | None:
    """확정 가능한 경고 단계만 통과. 손상 값은 None(매수 제외).

    숫자·숫자 문자열은 기존 normalize_warning 정책대로 읽고
    (99·"2" -> 2), None·bool·목록·dict·빈/비숫자 문자열은
    경고 미확인으로 본다. NaN/inf는 normalize_warning이 강한
    경고(2)로 읽는 축소 방향이라 그대로 둔다.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            float(text)
        except ValueError:
            return None
    elif not isinstance(value, (int, float)):
        return None
    # 소수점 경고(1.7)는 절삭하면 약한 쪽으로 읽히므로 손상으로 본다.
    numeric = float(value) if not isinstance(value, int) else None
    if numeric is not None and math.isfinite(numeric) \
            and not numeric.is_integer():
        return None
    level = normalize_warning(value)
    if level == 0 and not (type(value) in (int, float) and value == 0):
        # -1·0.5·"0"처럼 0으로 내려가는 값은 진짜 경고 0이 아니다.
        return None
    return level


def run(candidates: list[str], warnings: dict | None = None) -> dict:
    """warnings를 주입하면 공시 조회 없이 테스트할 수 있다."""
    if isinstance(candidates, (list, tuple)):
        deduped, seen_input = [], set()
        for code in candidates:
            try:
                if code in seen_input:
                    continue
                seen_input.add(code)
            except TypeError:
                pass
            deduped.append(code)
        candidates = deduped
    try:
        result = check(candidates)
    except Exception as e:
        print(f"경고: 가드레일 조회 실패, 매수 계획 없음: {e}",
              file=sys.stderr)
        return {"orders": [], "blocked": [_blocked_entry(
            None, "guardrail_check_failed",
            "가드레일 조회에 실패해 매수 계획을 만들지 않음")]}
    if not isinstance(result, dict):
        return {"orders": [], "blocked": [_blocked_entry(
            None, "guardrail_result_invalid",
            "가드레일 결과가 dict가 아니라 매수 계획을 만들지 않음")]}
    passed_raw = result.get("pass")
    blocked_raw = result.get("block")
    if not isinstance(passed_raw, list) or not isinstance(blocked_raw, list):
        # 차단 목록을 읽을 수 없으면 통과 목록도 신뢰하지 않는다.
        return {"orders": [], "blocked": [_blocked_entry(
            None, "guardrail_result_invalid",
            "가드레일 통과/차단 목록 형식이 깨져 매수 계획을 "
            "만들지 않음")]}

    blocked = []
    blocked_codes = set()
    block_unidentifiable = False
    for item in blocked_raw:
        # 손상된 차단 행이라도 종목을 식별할 수 있으면 그 종목은
        # 차단으로 읽고, 식별 자체가 불가능하면 통과 목록 전체를
        # 신뢰하지 않는다(차단 대상을 복원할 수 없음).
        raw_code = item.get("stock_code") if isinstance(item, dict) else item
        # candidates.normalize_stock_code와 같은 정규화: 공백·A
        # 접두사 제거, 숫자는 6자리 패딩("5930"·"A005930"도
        # 005930 차단으로 읽는다). 그래도 유효 코드가 안 되면
        # 누구를 막았는지 알 수 없어 전체를 신뢰하지 않는다.
        if isinstance(raw_code, bool) or raw_code is None:
            block_unidentifiable = True
        elif isinstance(raw_code, (str, int)):
            normalized = _code_key(raw_code)
            if _valid_code(normalized):
                blocked_codes.add(normalized)
                # 정규화 비대칭 방지: 유효한 원본 표기도 함께 막는다
                # ("A12345"·"abc123"이 정규화형과 달라 우회되지 않게).
                raw_text = str(raw_code).strip()
                if _valid_code(raw_text):
                    blocked_codes.add(raw_text)
            else:
                block_unidentifiable = True
        else:
            block_unidentifiable = True
        if isinstance(item, dict):
            entry = dict(item)
            original = entry.get("decision")
            if original is not None and original != "BLOCK":
                entry["original_decision"] = original
            entry["decision"] = "BLOCK"
            entry["explanation"] = explain(entry)
            blocked.append(_json_safe(entry))
        else:
            blocked.append(_blocked_entry(
                item, "guardrail_block_invalid",
                "차단 항목 형식이 깨져 격리함"))
    if block_unidentifiable:
        blocked.append(_blocked_entry(
            None, "guardrail_block_unidentifiable",
            "차단 대상을 식별할 수 없는 차단 행이 있어 매수 계획을 "
            "만들지 않음"))
        return {"orders": [], "blocked": blocked}

    passed = []
    pass_counts: dict[str, int] = {}
    for item in passed_raw:
        if isinstance(item, dict) and _valid_code(item.get("stock_code")):
            key = _code_key(item["stock_code"])
            pass_counts[key] = pass_counts.get(key, 0) + 1
    for item in passed_raw:
        if (not isinstance(item, dict)
                or not _valid_code(item.get("stock_code"))
                or _code_key(item["stock_code"]) != item["stock_code"]
                or not isinstance(item.get("band"), str)
                or item["band"] not in BASE_RISK):
            blocked.append(_blocked_entry(
                item, "guardrail_pass_invalid",
                "통과 항목의 종목코드·구간이 유효하지 않아 매수 "
                "계획에서 제외함"))
            continue
        code = item["stock_code"]
        if (code in blocked_codes or _code_key(code) in blocked_codes
                or item.get("decision") != "PASS"):
            blocked.append(_blocked_entry(
                item, "guardrail_pass_block_conflict",
                "통과와 차단이 상충해 차단 우선으로 매수 제외함"))
            continue
        if pass_counts.get(_code_key(code), 0) > 1:
            blocked.append(_blocked_entry(
                item, "guardrail_pass_duplicate",
                "통과 목록에 같은 종목이 중복돼 어느 행이 맞는지 "
                "알 수 없어 매수 제외함"))
            continue
        passed.append(item)

    if warnings is None:
        try:
            warnings = check_disclosures(
                [p["stock_code"] for p in passed],
                items={p["stock_code"]: p for p in passed},
                llm_warnings_path=DEFAULT_LLM_WARNINGS_PATH)
        except Exception as e:  # 공시 미확인은 안전이 아니다
            print(f"경고: 공시 확인 실패, 해당 종목 매수 제외: {e}",
                  file=sys.stderr)
            blocked.extend(_blocked_entry(
                p, "disclosure_check_failed",
                "공시 확인에 실패해 경고 미확인 상태라 매수 제외함")
                for p in passed)
            return {"orders": [], "blocked": blocked}
    if not isinstance(warnings, dict):
        blocked.extend(_blocked_entry(
            p, "disclosure_warning_invalid",
            "공시 경고 결과가 dict가 아니라 매수 제외함") for p in passed)
        return {"orders": [], "blocked": blocked}

    confirmed = []
    confirmed_levels: dict[str, int] = {}
    for item in passed:
        warning = warnings.get(item["stock_code"])
        level = (_warning_level(warning.get("warning"))
                 if isinstance(warning, dict) and "warning" in warning
                 else None)
        if level is None:
            blocked.append(_blocked_entry(
                item, "disclosure_warning_missing",
                "공시 경고가 누락·손상돼 경고 미확인 상태라 매수 제외함"))
            continue
        confirmed.append(item)
        confirmed_levels[item["stock_code"]] = level

    try:
        allocated = allocate(attach_warnings(confirmed, warnings))
    except Exception as e:
        print(f"경고: 배분 실패, 매수 계획 없음: {e}", file=sys.stderr)
        blocked.append(_blocked_entry(
            None, "allocation_failed",
            "배분에 실패해 매수 계획을 만들지 않음"))
        return {"orders": [], "blocked": blocked}
    if not isinstance(allocated, list):
        blocked.append(_blocked_entry(
            None, "allocation_result_invalid",
            "배분 결과가 목록이 아니라 매수 계획을 만들지 않음"))
        return {"orders": [], "blocked": blocked}

    alloc_counts: dict[str, int] = {}
    for item in allocated:
        if isinstance(item, dict) and _valid_code(item.get("stock_code")):
            key = _code_key(item["stock_code"])
            alloc_counts[key] = alloc_counts.get(key, 0) + 1

    orders = []
    total_weight = 0.0
    for item in allocated:
        if not isinstance(item, dict):
            blocked.append(_blocked_entry(
                item, "allocation_item_invalid",
                "배분 항목 형식이 깨져 매수 계획에서 제외함"))
            continue
        code = item.get("stock_code")
        weight = _finite_number(item.get("weight_pct"))
        risk_units = _finite_number(item.get("risk_units"))
        budget_used = _finite_number(item.get("budget_used"))
        level = (_warning_level(item.get("llm_warning"))
                 if "llm_warning" in item else None)
        if (not _valid_code(code)
                or code not in confirmed_levels
                or alloc_counts.get(_code_key(code), 0) > 1
                or weight is None or weight <= 0
                or weight > DEFAULT_CAP_PCT + 1e-9
                or risk_units is None or risk_units <= 0
                or budget_used is None or budget_used <= 0
                or level is None or level < confirmed_levels[code]):
            blocked.append(_blocked_entry(
                item, "allocation_item_invalid",
                "배분 결과가 확인된 통과 종목이 아니거나 비중·위험량·"
                "경고가 유효하지 않아 매수 계획에서 제외함"))
            continue
        total_weight += weight
        orders.append({
            "stock_code": code,
            "corp_name": item.get("corp_name"),
            "action": "BUY_PLAN",
            "dry_run": True,
            "weight_pct": weight,
            "risk_units": risk_units,
            "budget_used": budget_used,
            "llm_warning": level,
            "disclosure_reason": item.get("disclosure_reason", ""),
            "disclosure_events": item.get("disclosure_events", []),
            "explanation": explain(item),
        })
    allocated_codes = {i["stock_code"] for i in allocated
                       if isinstance(i, dict)
                       and _valid_code(i.get("stock_code"))}
    for item in confirmed:
        if item["stock_code"] not in allocated_codes:
            blocked.append(_blocked_entry(
                item, "allocation_missing",
                "배분 결과에 종목이 없어 매수 계획에서 제외함"))
    if total_weight > 100.0 + 1e-9:
        blocked.append(_blocked_entry(
            None, "allocation_total_invalid",
            "배분 비중 합계가 100%를 넘어 매수 계획 전체를 버림"))
        return {"orders": [], "blocked": blocked}
    return {"orders": orders, "blocked": blocked}


if __name__ == "__main__":
    codes = sys.argv[1:] or ["005930", "341170"]
    print(json.dumps(run(codes), ensure_ascii=False, indent=2))
