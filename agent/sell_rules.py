"""매도/갈아타기 규칙: 보유 종목을 매일 다시 심사해 목표 비중을 정한다.

매수 가드레일이 "사면 안 되는 종목"을 빼는 장치라면, 매도 규칙은
"이미 샀는데 체력이 무너진 종목"을 내보내는 장치다. 한정된 예산
안에서 갈아타려면 매도가 있어야 하고, 매도 대금은 현금으로 두었다가
다음 매수 판단에서 재배분한다(같은 날 즉시 재매수 금지).

사전 고정 규칙(운영 중 바꾸지 않는다. 바꾸면 과적합이자 비교 불가):
- 의무 매도: critical/distress 구간 전환, 또는 매수일 이후 발생한
  severity 3 공시 -> 전량 매도. severity 3은 "최근 30일" 창이 아니라
  매수일 이후 발생 여부로 보므로 31일째에 보유 종목이 되살아나지
  않는다. 매도 후 90일 재진입 금지 기간을 기록한다. 매수일을 모르면
  최근 30일 severity 3을 보수적으로 의무 매도 사유로 본다.
- 경고 축소는 목표 비중 방식이다. 공시 경고 2단계 또는 (60일 고점
  낙폭 -30% 이하 + grey)면 목표 비중을 정상 목표 비중의 50%로
  정하고, 현재 비중이 목표를 넘는 만큼만 판다. 매일 보유량의 절반을
  반복해 파는 방식(100->50->25...)이 아니다. 이미 목표 이하면 팔지
  않는다.
- 무거래 구간: 축소 거래는 목표와의 차이가 자리 비중의 10%
  (0.5%p) 미만이면 하지 않고, 매도 금액이 자리 금액의 10%
  (5만원) 미만이어도 하지 않는다(config.py 파생). 수수료와
  회전율만 늘리는 미세 조정 방지다. 옛 값(1%p/20만원)은 grey
  축소를 사실상 막아 자리 기준으로 고쳤다. 의무 매도는 무거래
  구간과 하루 상한의 예외다.
- 단기 DEFER(급락/급등 충격)만으로는 팔지 않는다(패닉 매도 방지).
- 손절/익절 가격 규칙은 없다. 평가손익 -20% 이하는 매도 사유가
  아니라 검토 기록(review_required)만 남긴다. 가격만으로 팔면
  체력 필터와 단기 층의 역할이 섞이고 패닉 매도가 된다.
- 데이터 조회 실패(공시/현재가 조회 실패) 시 축소 매도는
  금지(fail-safe)하지만, 의무 전량 매도는 멈추지 않는다. 구간이
  critical/distress로 확인됐거나 매수일 이후 severity 3 공시가
  확인되면 현재가를 못 봐도 시장가 전량 매도 수량은 정해지기
  때문이다.
  점수가 없거나 unknown/stale이어도 severity 3 공시가 확인되면
  의무 전량 매도한다. 재무 점수의 유무·신선도와 공시 사건은
  별개 신호라, 점수가 없다고 회생·부도 공시를 무시하지 않는다.
  자본잠식 50% 이상이면 band 표지가 stale/unknown이어도
  critical로 먼저 판정한다.
  단기 지표 조회 실패는 낙폭 규칙만 끄고, 체력/공시 규칙은 그대로
  적용한다(가격을 못 봤다고 회생 공시를 무시하면 안 된다).
- 정상 목표 비중을 모르면 축소하지 않는다. 현재 비중을 정상
  목표로 간주해 보유 절반을 파는 폴백은 임의 매도라 없앴다.
  대신 HOLD로 두고 alert=True 경보를 남겨, 정상 목표를 계산할
  수 있는 다음 판단에서 처리하게 한다.
- 회전율 제한: 하루 축소 매도 종목 수 상한 5개. 의무 매도는 상한
  예외라 전부 실행한다. 상한을 넘는 축소는 다음 날로 미룬다.
- 같은 날 판 종목은 그날 다시 사지 않는다(daily_run이 매수에서 제외).

LLM은 매도 결정에 관여하지 않는다. 공시 경고 단계는
disclosure_check의 고정 규칙이 매기고, 매도는 이 모듈의 고정
규칙이 정한다.
"""
from __future__ import annotations

import math
import os
import sys
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from config import (MAX_HOLDINGS, NO_TRADE_MIN_AMOUNT_KRW,  # noqa: E402
                    NO_TRADE_WEIGHT_GAP_PCT)
from disclosure_check import EVENT_TYPE_KO, _event_date  # noqa: E402
from risk_budget import normalize_warning  # noqa: E402

# 사전 고정 임계값. 아래 값들은 데이터 근거가 없는 고정값이다
# (무거래 구간만 config 자리 기준 파생). 운영 중 모의 결과에
# 맞춰 바꾸지 않으며, 민감도 확인은 판단 로그 재생으로만 한다:
# 재진입 금지 30/90/180일이면 재진입 차단 건수가, 하루 축소
# 상한 3/5/10개면 연기 건수와 회전율이, 낙폭 -20/-30/-40%와
# 축소 목표 25/50/75%면 축소 건수와 축소 후 낙폭이 어떻게
# 달라지는지 본다. 변경은 다음 버전 재시작 전에만 결정한다.
SEVERITY3_UNKNOWN_PURCHASE_WINDOW_DAYS = 30
# 재진입 금지 90일은 공시 경고 창(90일)과 맞춘 값일 뿐,
# severity 3 이후 회복 기간을 측정한 값이 아니다.
SEVERITY3_REENTRY_BAN_DAYS = 90
DRAWDOWN_REDUCE_PCT = -30.0
REDUCE_TARGET_RATIO = 0.5  # 경고 시 목표 = 정상 목표의 50%
# 하루 축소 상한은 최대 보유의 1/4이다. 비율 자체는 회전율
# 제한용 고정값이라 근거가 없다.
MAX_REDUCES_PER_DAY = MAX_HOLDINGS // 4  # 5
MAX_SELLS_PER_DAY = MAX_REDUCES_PER_DAY  # 옛 이름(축소 상한)
# 무거래 구간: config 자리 기준 파생(자리의 10% = 0.5%p/5만원)
REVIEW_LOSS_PCT = -20.0           # 검토 기록만, 매도 사유 아님
# 이 구간이면 판단 자료가 없어 매도하지 않는다(fail-safe).
# 예외: 점수 없음/unknown/stale이어도 severity 3 공시가 확인되면
# 의무 매도한다.
NO_DATA_BANDS = {None, "stale", "unknown"}
MANDATORY_REASONS = {"sell_critical", "sell_distress", "sell_severity3"}


def _parse_date(value) -> date | None:
    if isinstance(value, date):
        return value
    raw = str(value or "")[:10]
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def _purchase_date(holding: dict) -> date | None:
    for key in ("purchase_date", "bought_at", "first_buy_date", "buy_date"):
        dt = _parse_date(holding.get(key))
        if dt is not None:
            return dt
    return None


def _severity3_after_purchase(disclosure: dict | None, today: date,
                              purchase_dt: date | None) -> dict | None:
    """의무 매도 사유가 되는 severity 3 이벤트를 반환한다.

    매수일을 알면 매수일 이후(당일 포함) 발생한 이벤트가 기준이다.
    기간 창이 없어 31일째 재진입 구멍이 없다. 매수일을 모르면
    최근 30일 이벤트를 보수적으로 잡는다.
    """
    found = None
    for ev in (disclosure or {}).get("events") or []:
        if int(ev.get("severity") or 0) < 3:
            continue
        dt = _event_date(ev)
        if dt is None or dt > today:
            continue
        if purchase_dt is not None:
            if dt < purchase_dt:
                continue
        elif (today - dt).days > SEVERITY3_UNKNOWN_PURCHASE_WINDOW_DAYS:
            continue
        if found is None or dt > _event_date(found):
            found = ev
    return found


def _num(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def evaluate_holding(holding: dict, score: dict | None,
                     disclosure: dict | None = None,
                     short_term: dict | None = None,
                     data_error: str | None = None,
                     data_error_blocks_mandatory: bool = False,
                     today: date | None = None,
                     capital_krw: float | None = None,
                     normal_target_weight_pct: float | None = None) -> dict:
    """보유 종목 1개의 매도 판정. 순수 로직, 네트워크 없음.

    holding: {stock_code, corp_name, qty, eval_amount, purchase_price,
        profit_rate_pct, purchase_date, normal_target_weight_pct, ...}
    score: guardrail decide 항목 또는 risk_scores 행(band 포함).
    disclosure: disclosure_check 평가 dict(warning, events).
    short_term: short_term.evaluate 판정 dict. 없으면 낙폭 규칙만 끈다.
    capital_krw/normal_target_weight_pct: 목표 비중 방식 축소의 입력.
        없으면 holding의 같은 이름 필드를 쓴다. 정상 목표 비중이
        없거나 0 이하면 축소하지 않고 HOLD+alert 경보를 반환한다.
    반환: decision(HOLD/SELL_ALL/REDUCE), mandatory, alert, 목표/현재
    비중, sell_qty, 예상 매도 금액, 무거래 구간 여부, 검토 기록,
    재진입 금지 종료일, reason_code, reasons.
    """
    today = today or date.today()
    code = holding.get("stock_code")
    qty = int(holding.get("qty") or 0)
    band = (score or {}).get("band")
    _impairment = _num((score or {}).get("impairment_pct"))
    _equity = _num((score or {}).get("equity"))
    _audit_class = (score or {}).get("audit_opinion_class")
    if band != "critical" and (_audit_class in ("disclaimer", "adverse")
                               or (_impairment is not None
                                   and _impairment >= 50)
                               or (_equity is not None and _equity < 0)):
        band = "critical"  # stale/unknown 표지가 critical을 가리지 않게
    warning = normalize_warning((disclosure or {}).get("warning", 0))
    purchase_dt = _purchase_date(holding)
    profit_rate = _num(holding.get("profit_rate_pct"))
    review_required = profit_rate is not None and profit_rate <= REVIEW_LOSS_PCT
    review_reasons = ([f"평가손익 {profit_rate}% (≤{REVIEW_LOSS_PCT}%): "
                       "손절 규칙 없이 검토 기록만 남김"]
                      if review_required else [])

    eval_amount = _num(holding.get("eval_amount"))
    price = None
    if eval_amount and qty > 0:
        price = eval_amount / qty
    elif _num(holding.get("current_price")):
        price = _num(holding.get("current_price"))
    elif _num(holding.get("purchase_price")):
        price = _num(holding.get("purchase_price"))
        if eval_amount is None:
            eval_amount = price * qty
    capital = _num(capital_krw) or _num(holding.get("capital_krw"))
    current_weight = _num(holding.get("current_weight_pct"))
    if current_weight is None and eval_amount is not None and capital:
        current_weight = eval_amount / capital * 100
    normal_target = (_num(normal_target_weight_pct)
                     if normal_target_weight_pct is not None else
                     _num(holding.get("normal_target_weight_pct",
                                      holding.get("target_weight_pct"))))

    base = {"stock_code": code,
            "corp_name": holding.get("corp_name")
                         or (score or {}).get("corp_name"),
            "held_qty": qty, "band": band, "warning": warning,
            "decision": "HOLD", "mandatory": False,
            "alert": False, "alert_reasons": [],
            "target_factor": 1.0, "sell_qty": 0,
            "current_weight_pct": (round(current_weight, 4)
                                   if current_weight is not None else None),
            "normal_target_weight_pct": normal_target,
            "target_weight_pct": None,
            "estimated_sell_amount_krw": 0,
            "no_trade": False,
            "purchase_date": purchase_dt.isoformat() if purchase_dt else None,
            "reentry_ban_until": None,
            "review_required": review_required,
            "review_reasons": review_reasons,
            "profit_rate_pct": profit_rate,
            "reason_code": "hold", "reasons": []}

    if qty <= 0:
        base["reasons"] = ["보유 수량 없음"]
        return base
    sev3 = _severity3_after_purchase(disclosure, today, purchase_dt)
    # 점수 없음/unknown/stale이어도 severity 3 공시는 의무 매도한다.
    # 점수 유무·신선도와 공시 사건은 별개 신호다. 공시/현재가 조회
    # 실패(data_error)도 의무 매도를 막지 않는다. 시장가 전량 매도
    # 수량은 현재가 없이도 정해진다. data_error_blocks_mandatory는
    # 옛 호출 호환용으로 받기만 하고 의무 매도를 막지 않는다.
    _ = data_error_blocks_mandatory
    if band in NO_DATA_BANDS and sev3 is None:
        base["reason_code"] = "no_sell_no_data"
        base["reasons"] = [f"구간 판단 불가({band}): 정보 없음으로 강제 매도하지 않음"]
        return base

    if band == "critical":
        code_r = "sell_critical"
        if _audit_class in ("disclaimer", "adverse"):
            audit_ko = ("의견거절" if _audit_class == "disclaimer"
                        else "부적정")
            reasons = [f"critical 구간 전환 (감사의견 {audit_ko}, "
                       f"Z″={(score or {}).get('z2')}) 의무 전량 매도"]
        else:
            reasons = [f"critical 구간 전환 (Z″={(score or {}).get('z2')}, "
                       f"자본잠식률={(score or {}).get('impairment_pct')}%) "
                       "의무 전량 매도"]
    elif sev3 is not None:
        name = EVENT_TYPE_KO.get(sev3.get("event_type"),
                                 sev3.get("event_type"))
        code_r = "sell_severity3"
        basis = (f"매수일 {purchase_dt.isoformat()} 이후"
                 if purchase_dt else "매수일 미상, 최근 30일 안")
        reasons = [f"{basis} severity 3 공시: "
                   f"{str(sev3.get('event_dt'))[:10]} {name} 의무 전량 매도"
                   + (f" (점수 {band}이어도 공시 사건으로 매도)"
                      if band in NO_DATA_BANDS else "")]
    elif band == "distress":
        code_r = "sell_distress"
        reasons = [f"distress 구간 전환 (Z″={(score or {}).get('z2')}) "
                   "의무 전량 매도"]
    else:
        code_r = None
        reasons = []

    if code_r in MANDATORY_REASONS:
        # 의무 매도: 무거래 구간/하루 상한 예외, 전량.
        ban_until = None
        if code_r == "sell_severity3":
            ban_until = today + timedelta(days=SEVERITY3_REENTRY_BAN_DAYS)
            reasons = reasons + [
                f"매도 후 재진입 금지 {SEVERITY3_REENTRY_BAN_DAYS}일 "
                f"(~{ban_until.isoformat()})"]
        base.update({
            "decision": "SELL_ALL", "mandatory": True,
            "target_factor": 0.0, "target_weight_pct": 0.0,
            "sell_qty": qty,
            "estimated_sell_amount_krw": int(price * qty) if price else None,
            "reentry_ban_until": ban_until.isoformat() if ban_until else None,
            "reason_code": code_r,
            "reasons": reasons + ([f"데이터 조회 실패({data_error})에도 "
                                   "의무 매도는 실행"]
                                  if data_error else [])
                       + review_reasons})
        return base

    # 의무 매도(critical/distress/severity 3)는 위에서 이미 반환됐다.
    # 공시 조회 실패는 여기 축소 판단만 막는다(fail-safe).
    if data_error:
        base["reason_code"] = "no_sell_data_error"
        base["reasons"] = [f"데이터 조회 실패로 축소 매도 금지(fail-safe): "
                           f"{data_error} (의무 매도 사유는 없음)"]
        return base

    # --- 축소(목표 비중 방식) ---
    if warning >= 2:
        code_r = "reduce_warning2"
        trigger = (f"공시 경고 2단계 ({(disclosure or {}).get('reason', '')})")
    else:
        ind = (short_term or {}).get("indicators") or {}
        drawdown = ind.get("drawdown_60d_pct")
        if (drawdown is not None and drawdown <= DRAWDOWN_REDUCE_PCT
                and band == "grey"):
            code_r = "reduce_drawdown_grey"
            trigger = f"60일 고점 대비 {drawdown}% 낙폭 + grey 구간"
        else:
            if (short_term or {}).get("decision") == "DEFER":
                base["reasons"] = ["단기 충격(DEFER)만으로는 매도하지 않음"
                                   "(패닉 매도 방지), 체력/공시 이상 없음"]
            else:
                base["reasons"] = [f"{band} 구간, 경고 {warning}단계: 유지"]
            base["reasons"] += review_reasons
            return base

    # 목표 비중 = 정상 목표의 50%. 정상 목표를 모르면 현재 비중을
    # 정상 목표로 간주해 보유 절반을 파는 폴백을 쓰지 않는다.
    # 임의 축소 대신 HOLD+경보로 남겨, 정상 목표를 계산할 수 있는
    # 판단(daily_run 위험 예산 배분)에서 처리하게 한다.
    effective_normal = normal_target
    if effective_normal is None or effective_normal <= 0:
        alert = (f"{trigger}: 정상 목표 비중이 없어 축소하지 않고 "
                 "HOLD+경보(폴백 절반 축소 금지)")
        base["alert"] = True
        base["alert_reasons"] = [alert]
        base["reason_code"] = "hold_no_normal_target_alert"
        base["reasons"] = [alert] + review_reasons
        return base
    if current_weight is None or not capital or not price:
        alert = (f"{trigger}: 현재 비중/원금/가격 자료가 없어 목표 "
                 "축소량을 계산할 수 없음, HOLD+경보")
        base["alert"] = True
        base["alert_reasons"] = [alert]
        base["reason_code"] = "hold_reduce_data_missing_alert"
        base["reasons"] = [alert] + review_reasons
        return base

    target_weight = effective_normal * REDUCE_TARGET_RATIO
    gap = current_weight - target_weight
    base["target_weight_pct"] = round(target_weight, 4)
    if gap <= 0:
        base["reason_code"] = "already_at_target"
        base["reasons"] = [f"{trigger}: 현재 비중 {current_weight:.2f}%가 "
                           f"목표 {target_weight:.2f}% 이하라 추가 축소 없음"
                           "(목표 비중 방식)"] + review_reasons
        return base
    sell_amount = capital * gap / 100
    # 무거래 구간: 차이/금액이 자리 기준 하한 미만이면 거래 없음.
    if gap < NO_TRADE_WEIGHT_GAP_PCT or sell_amount < NO_TRADE_MIN_AMOUNT_KRW:
        base["no_trade"] = True
        base["reason_code"] = "no_trade_band"
        base["reasons"] = [f"{trigger}: 목표와 차이 {gap:.2f}%p, "
                           f"매도 금액 약 {int(sell_amount):,}원으로 "
                           f"무거래 구간({NO_TRADE_WEIGHT_GAP_PCT:g}%p/"
                           f"{NO_TRADE_MIN_AMOUNT_KRW:,}원 미만), 거래 없음"] \
            + review_reasons
        return base
    # 부동소수점 경계 보호: 정확히 정수여야 할 값이
    # 6.000000000000001로 계산돼 1주 더 파는 오류 방지
    # (2026-12-30 챗지피티 검수에서 재현, 로컬 확인).
    sell_qty = min(qty, math.ceil(sell_amount / price - 1e-9))
    if sell_qty <= 0:
        base["reason_code"] = "reduce_below_one_share"
        base["reasons"] = [f"{trigger}: 축소 수량이 0주, 유지"] + review_reasons
        return base
    base.update({
        "decision": "REDUCE",
        "target_factor": round(target_weight / current_weight, 4)
                         if current_weight else REDUCE_TARGET_RATIO,
        "sell_qty": sell_qty,
        "estimated_sell_amount_krw": int(price * sell_qty),
        "reason_code": code_r,
        "reasons": [f"{trigger}: 목표 비중 {target_weight:.2f}%"
                    f"(정상 {effective_normal:.2f}%의 50%)까지 축소, "
                    f"현재 {current_weight:.2f}%"] + review_reasons})
    return base


def plan_sells(holdings: list[dict], scores: dict[str, dict],
               disclosures: dict[str, dict] | None = None,
               short_terms: dict[str, dict] | None = None,
               data_errors: dict[str, str] | None = None,
               today: date | None = None,
               max_sells: int = MAX_REDUCES_PER_DAY,
               capital_krw: float | None = None,
               normal_targets: dict[str, float] | None = None) -> list[dict]:
    """보유 전체 매도 계획.

    하루 상한(max_sells)은 축소 매도에만 적용된다. 의무 매도
    (critical/distress/severity 3)는 상한 예외로 전부 실행한다.
    상한을 넘는 축소는 sell_qty를 0으로 하고 deferred_cap=True로
    표시해 다음 날 다시 판단한다. 반환 순서는 보유 목록 순서다.
    """
    disclosures = disclosures or {}
    short_terms = short_terms or {}
    data_errors = data_errors or {}
    normal_targets = normal_targets or {}
    plans = [evaluate_holding(
                 h, scores.get(h.get("stock_code")),
                 disclosures.get(h.get("stock_code")),
                 short_terms.get(h.get("stock_code")),
                 data_error=data_errors.get(h.get("stock_code")),
                 today=today, capital_krw=capital_krw,
                 normal_target_weight_pct=normal_targets.get(
                     h.get("stock_code")))
             for h in holdings]
    reduces = [p for p in plans if p["sell_qty"] > 0 and not p["mandatory"]]
    for p in reduces[max_sells:]:
        p["planned_sell_qty"] = p["sell_qty"]
        p["sell_qty"] = 0
        p["deferred_cap"] = True
        p["reasons"] = p["reasons"] + [
            f"하루 축소 매도 상한 {max_sells}종목 초과, 다음 날로 연기"
            "(의무 매도는 상한 예외)"]
    for p in plans:
        p.setdefault("planned_sell_qty", p["sell_qty"])
        p.setdefault("deferred_cap", False)
    return plans
