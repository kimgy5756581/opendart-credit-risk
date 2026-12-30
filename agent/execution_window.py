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

장중 실행 조건(사전 고정, 운영 중 바꾸지 않는다):
- 10:00 전: 대기(WAIT). 장 초반 변동성 구간을 피한다.
- 안전 게이트: 당일 등락 -5% 이하 급락 또는 +7% 이상 급등,
  아침 이후 새 공시로 인한 긴급 차단(critical/distress 전환,
  severity 3 신규 공시), 현재가/등락률 조회 실패 중 하나라도
  있으면 실행하지 않는다.
- 10:00~15:00: 안전 게이트를 통과하면 실행. 게이트에 걸리면
  대기한다(회복하면 같은 날 실행 가능).
- 15:00~15:20: 미실행 계획을 강제 실행하되, 안전 게이트는
  풀지 않는다. 게이트에 걸린 계획은 강제 실행에서도 건너뛰고
  (SKIP, fail-closed) 그날 만료된다. "마감 전에 사야 한다"는
  이유로 급락/급등 구간이나 새 위험 공시를 통과시키지 않는다.
- 15:20 이후: 만료(SKIP). 다음 날 아침 판단이 새로 정한다.
"""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, time

WINDOW_START = time(10, 0)   # 실행 창 시작
FORCE_AT = time(15, 0)       # 미실행 계획 강제 실행 시각
WINDOW_END = time(15, 20)    # 실행 창 종료(정규장 마감 전)
# 안전 게이트 임계값. 15:00 강제 실행도 이 게이트를 풀지 못한다.
SAFETY_GATE_DOWN_PCT = -5.0
SAFETY_GATE_UP_PCT = 7.0
# 옛 이름(안전 게이트와 동일 값으로 유지)
INTRADAY_SHOCK_DOWN_PCT = SAFETY_GATE_DOWN_PCT
INTRADAY_SHOCK_UP_PCT = SAFETY_GATE_UP_PCT

# 계획에 들어갈 수 없는 아침 판단 상태. 차단/연기/제외/재진입 금지/
# 같은 날 매도 종목은 장중 층이 되살릴 수 없다.
_INELIGIBLE_STATUSES = {
    "blocked", "deferred", "excluded_short_term",
    "skip_sold_today", "skip_reentry_ban", "price_error",
}


def _checksum(plan_date: str, items: list[dict]) -> str:
    """계획 핵심 필드 체크섬. 상태(status) 변경은 포함하지 않는다."""
    canonical = json.dumps(
        {"plan_date": plan_date,
         "items": [{k: item.get(k) for k in (
             "stock_code", "target_amount_krw", "planned_amount_krw",
             "tranche")} for item in items]},
        ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def verify_plan(plan: dict) -> bool:
    """계획 파일 무결성. 금액 수정/종목 추가 시 False."""
    if not isinstance(plan, dict) or not plan.get("checksum"):
        return False
    return plan["checksum"] == _checksum(plan.get("plan_date"),
                                          plan.get("items") or [])


def _known_sev3(record: dict) -> list[str]:
    """아침 판단 때 이미 알고 있던 severity 3 접수번호(옛 필드)."""
    return sorted(str(ev["rcept_no"])
                  for ev in record.get("disclosure_events") or []
                  if int(ev.get("severity") or 0) >= 3 and ev.get("rcept_no"))


def _known_disclosures(record: dict) -> list[str]:
    """아침 판단 때 이미 알고 있던 신용 이벤트 공시 접수번호 전체.

    장중 안전 게이트의 새 공시 차단은 아침 이후 새로 뜬 공시에만
    적용한다. 아침에 경고로 반영해 비중을 줄인 공시를 장중에 다시
    차단 사유로 쓰면 같은 신호를 두 번 세는 것이다.
    """
    return sorted(str(ev["rcept_no"])
                  for ev in record.get("disclosure_events") or []
                  if ev.get("rcept_no"))


def build_plan(decision_records: list[dict], plan_date: str,
               staged_state: dict | None = None,
               created_at: str | None = None) -> dict:
    """아침 판단 기록으로 실행 계획을 만든다.

    decision_records: daily_run의 매수 판단 기록(record_type=decision).
    staged_state: {종목코드: {target_amount_krw, remaining_amount_krw,
    first_date}} 전날 1차 분할이 실행돼 나머지가 남은 종목.
    재통과한 종목은 나머지 전액이 2차 계획이 되고, 통과하지 못한
    종목은 cancelled_staged에 기록돼 나머지가 취소된다.
    """
    staged_state = staged_state or {}
    items: list[dict] = []
    seen: set[str] = set()
    for r in decision_records:
        if r.get("record_type") not in (None, "decision"):
            continue
        code = r.get("stock_code")
        if not code or code in seen:
            continue
        seen.add(code)
        verdict = (r.get("short_term") or {}).get("decision")
        eligible = (not r.get("blocked")
                    and r.get("decision") == "PASS"
                    and verdict not in ("DEFER", "EXCLUDE")
                    and r.get("order_status") not in _INELIGIBLE_STATUSES)
        staged = staged_state.get(code)
        if staged and staged.get("remaining_amount_krw", 0) > 0:
            if not eligible:
                continue  # 아래에서 취소로 기록
            # 확인형 분할 2차: 재통과했으므로 나머지 전액.
            items.append({
                "stock_code": code,
                "corp_name": r.get("corp_name"),
                "band": r.get("band"),
                "weight_pct": r.get("weight_pct"),
                "target_amount_krw": int(staged["target_amount_krw"]),
                "planned_amount_krw": int(staged["remaining_amount_krw"]),
                "remaining_after_krw": 0,
                "tranche": 2,
                "first_date": staged.get("first_date"),
                "known_sev3_rcept_nos": _known_sev3(r),
                "known_disclosure_rcept_nos": _known_disclosures(r),
                "status": "pending",
            })
            continue
        if not eligible or r.get("held"):
            continue
        target = int(r.get("order_amount_krw") or 0)
        if target <= 0:
            continue
        planned = (target + 1) // 2  # 첫날 목표의 절반(올림)
        items.append({
            "stock_code": code,
            "corp_name": r.get("corp_name"),
            "band": r.get("band"),
            "weight_pct": r.get("weight_pct"),
            "target_amount_krw": target,
            "planned_amount_krw": planned,
            "remaining_after_krw": target - planned,
            "tranche": 1,
            "first_date": plan_date,
            "known_sev3_rcept_nos": _known_sev3(r),
            "known_disclosure_rcept_nos": _known_disclosures(r),
            "status": "pending",
        })

    planned_codes = {i["stock_code"] for i in items}
    cancelled = [{"stock_code": code,
                  "remaining_amount_krw": int(s["remaining_amount_krw"]),
                  "reason": "다음 날 재심사 미통과로 나머지 취소"}
                 for code, s in sorted(staged_state.items())
                 if s.get("remaining_amount_krw", 0) > 0
                 and code not in planned_codes]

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
    plan["checksum"] = _checksum(plan_date, items)
    return plan


def plan_path(log_dir: str, plan_date: str) -> str:
    return os.path.join(log_dir, f"plan-{plan_date.replace('-', '')}.json")


def save_plan(log_dir: str, plan: dict) -> str:
    os.makedirs(log_dir, exist_ok=True)
    path = plan_path(log_dir, plan["plan_date"])
    with open(path, "w", encoding="utf-8") as f:
        json.dump(plan, f, ensure_ascii=False, indent=1)
    return path


def load_plan(log_dir: str | None, plan_date: str) -> dict | None:
    if not log_dir:
        return None
    path = plan_path(log_dir, plan_date)
    if not os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def load_staged_state(log_dir: str | None, before_date: str) -> dict:
    """과거 계획 파일에서 분할 나머지가 남은 종목을 읽는다.

    1차 분할이 실제로 실행(executed)된 종목만 나머지가 남는다.
    실행되지 않은 계획(만료/건너뜀/dry-run)은 나머지를 만들지
    않는다. 2차 실행이나 취소 기록이 있으면 상태가 지워진다.
    """
    state: dict[str, dict] = {}
    if not log_dir or not os.path.isdir(log_dir):
        return state
    for name in sorted(os.listdir(log_dir)):
        if not (name.startswith("plan-") and name.endswith(".json")):
            continue
        try:
            with open(os.path.join(log_dir, name), encoding="utf-8") as f:
                plan = json.load(f)
        except (OSError, ValueError):
            continue
        if str(plan.get("plan_date") or "") >= before_date:
            continue
        for c in plan.get("cancelled_staged") or []:
            state.pop(c.get("stock_code"), None)
        for item in plan.get("items") or []:
            code = item.get("stock_code")
            if item.get("status") != "executed":
                continue
            if item.get("tranche") == 1 \
                    and item.get("remaining_after_krw", 0) > 0:
                state[code] = {
                    "target_amount_krw": item["target_amount_krw"],
                    "remaining_amount_krw": item["remaining_after_krw"],
                    "first_date": item.get("first_date")
                                  or plan.get("plan_date"),
                }
            elif item.get("tranche") == 2:
                state.pop(code, None)
    return state


def _parse_time(value) -> time:
    if isinstance(value, time):
        return value
    if isinstance(value, datetime):
        return value.time()
    text = str(value).strip()
    for fmt in ("%H:%M:%S", "%H:%M"):
        try:
            return datetime.strptime(text, fmt).time()
        except ValueError:
            continue
    raise ValueError(f"시각 형식이 아닙니다: {value!r}")


def evaluate_item(item: dict, now, quote: dict | None = None,
                  urgent_block_reason: str | None = None) -> dict:
    """계획 항목 하나의 장중 판정: EXECUTE / WAIT / SKIP만 낸다.

    quote: {price, change_pct} 현재가와 전일 대비 등락률(%).
    urgent_block_reason: 장중 확인된 긴급 차단 사유(critical/
    distress 전환, 아침 이후 새 공시). 있으면 시간과
    무관하게 SKIP한다. 15:00 강제 실행도 안전 게이트(당일
    -5%/+7%, 새 공시 긴급 차단, 조회 실패)를 풀지 못한다.
    """
    now_t = _parse_time(now)
    if item.get("status") != "pending":
        return {"action": "SKIP", "reason_code": "already_done",
                "reasons": [f"이미 처리된 계획(status={item.get('status')})"]}
    if urgent_block_reason:
        return {"action": "SKIP", "reason_code": "urgent_block",
                "reasons": [f"장중 긴급 차단으로 건너뜀: {urgent_block_reason}"]}
    if now_t < WINDOW_START:
        return {"action": "WAIT", "reason_code": "before_window",
                "reasons": [f"실행 창({WINDOW_START:%H:%M}~{WINDOW_END:%H:%M}) "
                            "시작 전이라 대기"]}
    if now_t > WINDOW_END:
        return {"action": "SKIP", "reason_code": "window_expired",
                "reasons": [f"실행 창 종료({WINDOW_END:%H:%M}) 후라 계획 만료"]}
    price = (quote or {}).get("price")
    change = (quote or {}).get("change_pct")
    # 조회 실패도 안전 게이트다. 현재가나 등락률을 모르면 게이트
    # 통과를 확인할 수 없어 실행하지 않는다. 강제 실행도 못 푼다.
    if not price or int(price) <= 0 or change is None:
        missing = "현재가" if not price or int(price or 0) <= 0 else "등락률"
        if now_t >= FORCE_AT:
            return {"action": "SKIP",
                    "reason_code": "quote_unavailable_at_force",
                    "reasons": [f"강제 실행 시각까지 {missing} 조회 실패로 "
                                "안전 게이트를 통과하지 못해 건너뜀"
                                "(fail-closed, 강제 실행이 게이트를 풀지 못함)"]}
        return {"action": "WAIT", "reason_code": "quote_unavailable",
                "reasons": [f"{missing} 조회 실패로 안전 게이트 확인 불가, 대기"]}
    gated = (float(change) <= SAFETY_GATE_DOWN_PCT
             or float(change) >= SAFETY_GATE_UP_PCT)
    if gated:
        if now_t >= FORCE_AT:
            return {"action": "SKIP",
                    "reason_code": "safety_gate_at_force",
                    "reasons": [f"당일 등락 {float(change):+.2f}%가 안전 게이트"
                                f"({SAFETY_GATE_DOWN_PCT}%/{SAFETY_GATE_UP_PCT:+}%)"
                                "에 걸려 강제 실행에서도 건너뜀"
                                "(강제 실행이 게이트를 풀지 못함)"]}
        return {"action": "WAIT", "reason_code": "safety_gate_wait",
                "reasons": [f"당일 등락 {float(change):+.2f}%가 안전 게이트"
                            f"({SAFETY_GATE_DOWN_PCT}%/{SAFETY_GATE_UP_PCT:+}%)"
                            "에 걸려 대기"]}
    if now_t >= FORCE_AT:
        return {"action": "EXECUTE", "reason_code": "forced_execution",
                "reasons": [f"{FORCE_AT:%H:%M} 강제 실행(안전 게이트 통과)"]}
    return {"action": "EXECUTE", "reason_code": "conditions_met",
            "reasons": ["실행 창 안, 안전 게이트 통과"]}


def execute_plan(plan: dict, now, quotes: dict | None = None,
                 execute: bool = False, client=None,
                 urgent_blocks: dict | None = None,
                 run_date: str | None = None,
                 run_at: str | None = None) -> list[dict]:
    """계획을 장중 판정해 실행/대기/건너뛰기 기록을 반환한다.

    plan 항목 상태는 제자리에서 갱신된다(executed/skipped).
    금액은 계획 금액을 넘기지 않고, 계획에 없는 종목은 만들지
    않으며, 체크섬이 어긋나면 전체를 거부한다. dry-run에서는
    주문하지 않고 상태도 바꾸지 않아 이후 실제 실행이 가능하다.
    """
    quotes = quotes or {}
    urgent_blocks = urgent_blocks or {}
    run_date = run_date or plan.get("plan_date")
    run_at = run_at or datetime.now().astimezone().isoformat(timespec="seconds")
    if execute:
        if client is None:
            raise RuntimeError("--execute에는 키움 클라이언트가 필요합니다.")
        if not getattr(client, "mock", False):
            raise RuntimeError("실계좌 주문은 비활성화되어 있습니다(모의투자만 허용).")

    plan_ok = verify_plan(plan)
    date_ok = plan.get("plan_date") == run_date
    records: list[dict] = []
    for item in plan.get("items") or []:
        code = item["stock_code"]
        record = {
            "record_type": "execution",
            "date": run_date,
            "run_at": run_at,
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
            "current_price": (quotes.get(code) or {}).get("price"),
            "change_pct": (quotes.get(code) or {}).get("change_pct"),
            "order_qty": None,
            "ordered": False,
            "order_status": None,
            "order_error": None,
            "ord_no": None,
        }
        if not plan_ok:
            verdict = {"action": "SKIP", "reason_code": "plan_tampered",
                       "reasons": ["계획 체크섬 불일치로 전체 실행 거부"
                                   "(금액 수정/종목 추가 방지)"]}
        elif not date_ok:
            verdict = {"action": "SKIP", "reason_code": "plan_date_mismatch",
                       "reasons": [f"계획 날짜({plan.get('plan_date')})와 "
                                   f"실행 날짜({run_date})가 달라 만료"]}
        else:
            verdict = evaluate_item(item, now, quotes.get(code),
                                    urgent_blocks.get(code))
        record.update(action=verdict["action"],
                      reason_code=verdict["reason_code"],
                      reasons=verdict["reasons"],
                      reason=" / ".join(verdict["reasons"]))

        if verdict["action"] == "WAIT":
            record["order_status"] = "waiting"
        elif verdict["action"] == "SKIP":
            record["order_status"] = verdict["reason_code"]
            if verdict["reason_code"] != "already_done":
                item["status"] = "skipped"
                item["skip_reason_code"] = verdict["reason_code"]
        else:  # EXECUTE
            price = int(quotes[code]["price"])
            qty = int(item["planned_amount_krw"]) // price
            record["order_qty"] = qty
            if qty <= 0:
                record["action"] = "SKIP"
                record["reason_code"] = "amount_below_price"
                record["reasons"] = record["reasons"] + [
                    "계획 금액이 1주 가격보다 작아 건너뜀"]
                record["reason"] = " / ".join(record["reasons"])
                record["order_status"] = "amount_below_price"
                item["status"] = "skipped"
                item["skip_reason_code"] = "amount_below_price"
            elif not execute:
                record["order_status"] = "dry_run"
            else:
                try:
                    resp = client.order(code, qty, price=0,
                                        side="buy", dry_run=False)
                    record["ordered"] = str(resp.get("return_code")) == "0"
                    record["order_status"] = resp.get("return_msg", "unknown")
                    record["ord_no"] = resp.get("ord_no")
                    if record["ordered"]:
                        item["status"] = "executed"
                        item["executed_at"] = run_at
                        item["executed_qty"] = qty
                        item["executed_price"] = price
                        item["ord_no"] = record["ord_no"]
                except Exception as e:  # 주문 실패는 pending으로 남겨 재시도
                    record["order_status"] = "order_error"
                    record["order_error"] = str(e)
        records.append(record)
    return records
