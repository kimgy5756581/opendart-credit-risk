"""그림자 포트폴리오: 실제 주문 없이 기록으로만 굴리는 비교 실험.

같은 날 같은 입력(후보 대기열·공시 경고·단기 층 판정)을 동결해
받고, 유형별 조건으로 판정 엔진을 따로 돌린다. 그래서 종목 선택
자체가 유형마다 달라질 수 있다: 대담형은 grey를 허용하고 ML
브레이크 후순위를 적용하지 않으며, 소극형은 safe만 허용한다.
종목당 상한은 세 유형 모두 5%(50만원), 하루 신규는 세 유형 모두
6종목(출처당 3종목)으로 고정 틀을 같게 두고, 허용 구간·위험
크기·대기열 순서만 유형 파라미터로 바꾼다. 주문 함수는 호출하지 않는다. 체결은 소수점 수량으로
가정하고 수수료/세금/슬리피지는 반영하지 않으므로, 수익률은 실거래
수익이 아니라 규칙 비교용 지표다.

- 대담형(bold): 위험 예산 200(본체 100의 2배), 기본 목표는
  자리 기준의 2배인 10%이나 종목 상한 5%에 걸린다.
  grey 허용 확대를 위해 grey의 구간 기본 위험량을 safe와 같게
  계산하고(Z″ 가산과 경고 배수는 그대로), 대기열에서는 ML
  브레이크 후순위를 적용하지 않고 품질 순서로 뽑는다.
- 소극형(cautious): 위험 예산 50(본체의 절반), 기본 목표는
  자리 기준의 절반인 2.5%, safe 구간만 허용한다. 대기열에서
  grey를 건너뛰고 다음 safe 순위를 탐색하므로 선택이 달라진다.
- ML 브레이크형(ml_brake)/ML 무브레이크형(ml_no_brake): 본체와
  같은 예산 100·기본 목표 5%·상한 5%·safe+grey 조건에서 ML 브레이크만
  켜고 끈 쌍이다. 축소 폭이 검증되지 않아, 브레이크 효과를
  이 쌍의 평가액·수익률·낙폭 차이로 먼저 측정한다.

두 프로필 모두 critical/distress/stale/unknown을 사지 않는다.
그림자 실험이 가드레일 차단을 뒤집는 일은 없다. 단기 DEFER는
신규 매수만 미루고 기존 가상 보유는 팔지 않는다(본체 매도 규칙과
같은 패닉 매도 방지). EXCLUDE(1000원 미만 연속)는 목표 0으로 판다.

상태(현금/가상 보유/마지막 날짜)는 logs/shadow_state.json에 남고,
매일 판단 로그(decisions-YYYYMMDD.jsonl)에 record_type="shadow"
기록으로 평가액과 수익률(누적/당일)이 쌓인다. 같은 날짜를 다시
실행하면 중복 거래하지 않고 duplicate_skipped 기록만 남긴다.
"""
from __future__ import annotations

import json
import os

from config import (BASE_RISK_BUDGET, MAIN_CAP_PCT, MAX_HOLDINGS,
                    MAX_NEW_PER_DAY, MAX_NEW_PER_SOURCE, SEAT_PCT,
                    SHADOW_BOLD_BASE_PCT, SHADOW_BOLD_BUDGET,
                    SHADOW_BOLD_CAP_PCT, SHADOW_BOLD_MULTIPLIER,
                    SHADOW_BOLD_RISK_CAP, SHADOW_CAUTIOUS_BASE_PCT,
                    SHADOW_CAUTIOUS_BUDGET, SHADOW_CAUTIOUS_CAP_PCT,
                    SHADOW_CAUTIOUS_MULTIPLIER, SHADOW_CAUTIOUS_RISK_CAP)
from ml_brake import apply_ml_brake, ml_fields
from risk_budget import allocate
from short_term import apply_short_term

STATE_FILENAME = "shadow_state.json"
NO_TRADE_KRW = 1_000  # 이보다 작은 가상 거래는 먼지라 하지 않는다

# 배수 2배/절반은 데이터 근거가 없는 비교 실험 설계값이다
# (config.py에서 본체 자리 기준에 맞춰 파생). 해석 한계:
# 대담형은 예산·상한뿐 아니라 grey 기본 위험량까지 safe로
# 낮추고 소극형은 safe만 허용하므로, 본체와의 차이는 위험
# 배수 하나의 효과가 아니라 조건 묶음의 효과다. 공정 비교가
# 필요하면 본체와 같은 조건에서 배수만 바꾼 프로필을 따로
# 두는 것이 민감도 확인법이다. 운영 중에는 바꾸지 않는다.
PROFILES: dict[str, dict] = {
    "bold": {
        "label": "대담형",
        "budget_multiplier": SHADOW_BOLD_MULTIPLIER,
        "total_budget": SHADOW_BOLD_BUDGET,
        "base_pct": SHADOW_BOLD_BASE_PCT,
        "cap_pct": SHADOW_BOLD_CAP_PCT,
        "risk_cap": SHADOW_BOLD_RISK_CAP,
        "allowed_bands": ("safe", "grey"),
        "grey_base_risk_as_safe": True,
        "ml_brake_enabled": True,
        "ignore_ml_demotion": True,
    },
    "cautious": {
        "label": "소극형",
        "budget_multiplier": SHADOW_CAUTIOUS_MULTIPLIER,
        "total_budget": SHADOW_CAUTIOUS_BUDGET,
        "base_pct": SHADOW_CAUTIOUS_BASE_PCT,
        "cap_pct": SHADOW_CAUTIOUS_CAP_PCT,
        "risk_cap": SHADOW_CAUTIOUS_RISK_CAP,
        "allowed_bands": ("safe",),
        "grey_base_risk_as_safe": False,
        "ml_brake_enabled": True,
        "ignore_ml_demotion": False,
    },
    # ML 브레이크 측정 쌍: 본체와 같은 조건에서 브레이크만 다르다.
    "ml_brake": {
        "label": "ML 브레이크형",
        "budget_multiplier": 1.0,
        "total_budget": BASE_RISK_BUDGET,
        "base_pct": SEAT_PCT,
        "cap_pct": MAIN_CAP_PCT,
        "risk_cap": MAIN_CAP_PCT,
        "allowed_bands": ("safe", "grey"),
        "grey_base_risk_as_safe": False,
        "ml_brake_enabled": True,
        "ignore_ml_demotion": False,
    },
    "ml_no_brake": {
        "label": "ML 무브레이크형",
        "budget_multiplier": 1.0,
        "total_budget": BASE_RISK_BUDGET,
        "base_pct": SEAT_PCT,
        "cap_pct": MAIN_CAP_PCT,
        "risk_cap": MAIN_CAP_PCT,
        "allowed_bands": ("safe", "grey"),
        "grey_base_risk_as_safe": False,
        "ml_brake_enabled": False,
        "ignore_ml_demotion": True,
    },
}


def _initial_profile(capital: int) -> dict:
    return {"initial_capital_krw": capital, "cash_krw": float(capital),
            "positions": {}, "last_date": None,
            "last_equity_krw": float(capital),
            "peak_equity_krw": float(capital), "max_drawdown_pct": 0.0}


def initial_state(capital: int) -> dict:
    return {name: _initial_profile(capital) for name in PROFILES}


def load_state(log_dir: str | None, capital: int) -> dict:
    """상태 파일 읽기. 없거나 깨졌으면 초기 상태(현금 100%)로 시작한다."""
    state = initial_state(capital)
    if not log_dir:
        return state
    path = os.path.join(log_dir, STATE_FILENAME)
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return state
    if not isinstance(raw, dict):
        return state
    for name in PROFILES:
        saved = raw.get(name)
        if isinstance(saved, dict) and isinstance(saved.get("positions"), dict):
            merged = _initial_profile(
                int(saved.get("initial_capital_krw") or capital))
            merged.update({k: saved[k] for k in merged if k in saved})
            state[name] = merged
    return state


def save_state(log_dir: str | None, state: dict) -> None:
    if not log_dir:
        return
    os.makedirs(log_dir, exist_ok=True)
    path = os.path.join(log_dir, STATE_FILENAME)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def needed_price_codes(state: dict, pass_items: list[dict]) -> list[str]:
    """가격이 필요한 종목: 통과 종목 + 두 프로필의 기존 가상 보유."""
    codes = [p["stock_code"] for p in pass_items]
    for profile in state.values():
        codes += list((profile.get("positions") or {}).keys())
    return list(dict.fromkeys(codes))


def _clean_prices(prices: dict | None) -> dict[str, float]:
    out = {}
    for code, value in (prices or {}).items():
        try:
            price = abs(float(str(value).replace(",", "")))
        except (TypeError, ValueError):
            continue
        if price > 0:
            out[str(code)] = price
    return out


def _position_value(positions: dict, prices: dict) -> float:
    total = 0.0
    for code, pos in positions.items():
        price = prices.get(code, pos.get("last_price") or 0)
        total += float(pos.get("qty") or 0) * float(price)
    return total


def select_from_queues(cfg: dict, queues: dict, positions: dict,
                       banned_codes: set[str]) -> list[dict]:
    """유형 조건으로 대기열에서 오늘 신규 종목을 따로 뽑는다.

    고정 틀: 최대 보유 20, 하루 신규 6, 출처당 3, 중복이면 다음
    순위 탐색. 유형 파라미터: 허용 구간과 ML 후순위 적용 여부.
    기존 가상 보유는 신규로 다시 뽑지 않는다.
    """
    seats = max(0, MAX_HOLDINGS - len(positions))
    capacity = min(seats, MAX_NEW_PER_DAY)
    selected, seen = [], set(positions) | set(banned_codes)
    sources = [s for s in ("liquidity_core", "hidden_gem")
               if (queues or {}).get(s)]
    ordered_by_source = {}
    for source in sources:
        rank_key = "quality_rank" if cfg.get("ignore_ml_demotion") \
            else "queue_rank"
        ordered_by_source[source] = sorted(
            queues[source], key=lambda r: r.get(rank_key) or 999)
    taken_by_source = {s: 0 for s in sources}
    while len(selected) < capacity:
        progressed = False
        for source in sources:
            if len(selected) >= capacity \
                    or taken_by_source[source] >= MAX_NEW_PER_SOURCE:
                continue
            for item in ordered_by_source[source]:
                code = item["stock_code"]
                if code in seen or item.get("band") not in cfg["allowed_bands"]:
                    continue
                chosen = dict(item)
                chosen["candidate_source"] = source
                chosen["shadow_selected"] = True
                selected.append(chosen)
                seen.add(code)
                taken_by_source[source] += 1
                progressed = True
                break
        if not progressed:
            break
    return selected


def _targets(profile_cfg: dict, pass_items: list[dict],
             short_term_results: dict, prices: dict,
             equity: float, positions: dict,
             banned_codes: set[str]) -> tuple[dict, list[dict], list[str]]:
    """프로필 목표 금액 {code: 금액}, 목표 상세, 가격 없어 빠진 종목."""
    eligible, missing = [], []
    for item in pass_items:
        code = item["stock_code"]
        if item.get("band") not in profile_cfg["allowed_bands"]:
            continue
        if code in banned_codes:
            continue
        if code not in prices:
            missing.append(code)
            continue
        entry = apply_ml_brake(
            [dict(item)], enabled=profile_cfg.get(
                "ml_brake_enabled", True))[0]
        if profile_cfg["grey_base_risk_as_safe"] and entry.get("band") == "grey":
            # grey 허용 확대: 구간 기본 위험량만 safe로 계산한다.
            # 원래 구간은 original_band에 남겨 기록에서 구분한다.
            entry["original_band"] = "grey"
            entry["band"] = "safe"
        eligible.append(entry)

    target_amounts: dict[str, float] = {}
    details: list[dict] = []
    allocated = allocate(eligible,
                         total_budget=profile_cfg["total_budget"],
                         cap_pct=profile_cfg["cap_pct"],
                         risk_cap=profile_cfg["risk_cap"],
                         base_pct=profile_cfg["base_pct"]) if eligible else []
    for alloc in allocated:
        code = alloc["stock_code"]
        weight = alloc["weight_pct"]
        amount = equity * weight / 100
        verdict = short_term_results.get(code)
        if verdict and verdict.get("decision") == "DEFER" \
                and code in positions:
            # 단기 충격만으로 기존 보유를 팔지 않는다(본체와 같은 규칙).
            amount = float(positions[code].get("qty") or 0) * prices[code]
            weight = round(100 * amount / equity, 2) if equity else 0.0
        else:
            weight, amount = apply_short_term(weight, int(amount), verdict)
            amount = float(amount)
        if amount > 0:
            target_amounts[code] = amount
        details.append({
            "stock_code": code,
            "corp_name": alloc.get("corp_name"),
            "band": alloc.get("original_band") or alloc.get("band"),
            "z2": alloc.get("z2"),
            "llm_warning": alloc.get("llm_warning", 0),
            **ml_fields(alloc),
            "quality_score": alloc.get("quality_score"),
            "conviction_multiplier": alloc.get("conviction_multiplier"),
            "desired_weight_pct": alloc.get("desired_weight_pct"),
            "weight_cap_pct": alloc.get("weight_cap_pct"),
            "weight_pct": weight,
            "target_amount_krw": int(round(amount)),
            "price_krw": prices[code],
            "short_term_decision": (verdict or {}).get("decision"),
        })
    return target_amounts, details, missing


def _run_profile(name: str, cfg: dict, profile: dict,
                 pass_items: list[dict], short_term_results: dict,
                 prices: dict, banned_codes: set[str],
                 run_date: str, run_at: str,
                 selected: list[dict] | None = None) -> dict:
    positions = profile.setdefault("positions", {})
    initial = float(profile.get("initial_capital_krw") or 0)
    last_equity = float(profile.get("last_equity_krw") or initial)
    equity_before = float(profile.get("cash_krw") or 0) \
        + _position_value(positions, prices)
    base = {
        "record_type": "shadow",
        "date": run_date,
        "run_at": run_at,
        "stock_code": None,
        "corp_name": None,
        "profile": name,
        "profile_label": cfg["label"],
        "virtual": True,
        "ordered": False,
        "config": {
            "budget_multiplier": cfg["budget_multiplier"],
            "total_budget": cfg["total_budget"],
            "base_pct": cfg["base_pct"],
            "cap_pct": cfg["cap_pct"],
            "risk_cap": cfg["risk_cap"],
            "allowed_bands": list(cfg["allowed_bands"]),
            "grey_base_risk_as_safe": cfg["grey_base_risk_as_safe"],
            "ml_brake_enabled": cfg.get("ml_brake_enabled", True),
            "ignore_ml_demotion": cfg.get("ignore_ml_demotion", False),
            "max_new_per_day": MAX_NEW_PER_DAY,
            "max_new_per_source": MAX_NEW_PER_SOURCE,
            "max_holdings": MAX_HOLDINGS,
        },
        "selected_codes": [s["stock_code"] for s in (selected or [])],
        "selected_by_source": {
            src: [s["stock_code"] for s in (selected or [])
                  if s.get("candidate_source") == src]
            for src in ("liquidity_core", "hidden_gem")},
        "initial_capital_krw": int(initial),
    }

    def finish(status: str, equity: float, trades: list[dict],
               details: list[dict], missing: list[str],
               stale: list[str], turnover: float) -> dict:
        invested = _position_value(positions, prices)
        peak = max(float(profile.get("peak_equity_krw") or equity), equity)
        drawdown = round((equity / peak - 1) * 100, 2) if peak else 0.0
        return {
            **base,
            "status": status,
            "equity_krw": int(round(equity)),
            "cash_krw": int(round(float(profile.get("cash_krw") or 0))),
            "invested_krw": int(round(invested)),
            "cash_pct": round(100 * float(profile.get("cash_krw") or 0)
                              / equity, 2) if equity else 0.0,
            "invested_pct": round(100 * invested / equity, 2)
                            if equity else 0.0,
            "return_pct": round((equity / initial - 1) * 100, 2)
                          if initial else None,
            "daily_return_pct": round((equity_before / last_equity - 1) * 100, 2)
                                if last_equity and status == "virtual_rebalanced"
                                else 0.0,
            "max_drawdown_pct": min(
                float(profile.get("max_drawdown_pct") or 0.0), drawdown),
            "position_count": len(positions),
            "turnover_pct": round(turnover, 2),
            "targets": details,
            "trades": trades,
            "missing_price_codes": missing,
            "stale_price_codes": stale,
            "reason": "실제 주문 없음, 기록 전용 가상 리밸런싱"
                      " (수수료/세금/슬리피지 미반영)",
        }

    last_date = profile.get("last_date")
    if last_date and run_date <= last_date:
        status = "duplicate_skipped" if run_date == last_date \
            else "out_of_order_skipped"
        return finish(status, last_equity, [], [], [], [], 0.0)
    if equity_before <= 0 or initial <= 0:
        return finish("error_no_equity", equity_before, [], [], [], [], 0.0)

    target_amounts, details, missing = _targets(
        cfg, pass_items, short_term_results, prices, equity_before,
        positions, banned_codes)
    stale = [c for c in positions if c not in prices]

    trades: list[dict] = []
    turnover_krw = 0.0
    names = {p["stock_code"]: p for p in pass_items}
    for code in sorted(set(positions) | set(target_amounts)):
        price = prices.get(code)
        if not price:
            continue  # 가격 없으면 가상 거래도 하지 않는다
        current_qty = float((positions.get(code) or {}).get("qty") or 0)
        current_value = current_qty * price
        target_value = target_amounts.get(code, 0.0)
        delta = target_value - current_value
        if abs(delta) < NO_TRADE_KRW:
            if code in positions:
                positions[code]["last_price"] = price
            continue
        qty_delta = delta / price
        new_qty = current_qty + qty_delta
        profile["cash_krw"] = float(profile.get("cash_krw") or 0) - delta
        turnover_krw += abs(delta)
        trades.append({
            "stock_code": code,
            "corp_name": (names.get(code) or {}).get("corp_name")
                         or (positions.get(code) or {}).get("corp_name"),
            "side": "virtual_buy" if delta > 0 else "virtual_sell",
            "qty": round(abs(qty_delta), 6),
            "amount_krw": int(round(abs(delta))),
            "price_krw": price,
        })
        if new_qty <= 1e-9:
            positions.pop(code, None)
        else:
            item = names.get(code) or {}
            positions[code] = {
                "qty": round(new_qty, 6),
                "last_price": price,
                "corp_name": item.get("corp_name")
                             or (positions.get(code) or {}).get("corp_name"),
                "band": item.get("band")
                        or (positions.get(code) or {}).get("band"),
            }
    # 거래하지 않은 보유도 최신 가격으로 평가 기준을 갱신한다.
    for code, pos in positions.items():
        if code in prices:
            pos["last_price"] = prices[code]

    equity_after = float(profile.get("cash_krw") or 0) \
        + _position_value(positions, prices)
    profile["last_date"] = run_date
    profile["last_equity_krw"] = equity_after
    profile["peak_equity_krw"] = max(
        float(profile.get("peak_equity_krw") or equity_after), equity_after)
    if profile["peak_equity_krw"]:
        profile["max_drawdown_pct"] = min(
            float(profile.get("max_drawdown_pct") or 0.0),
            round((equity_after / profile["peak_equity_krw"] - 1) * 100, 2))
    turnover = 100 * turnover_krw / equity_before if equity_before else 0.0
    return finish("virtual_rebalanced", equity_after, trades, details,
                  missing, stale, turnover)


def run_shadow(pass_items: list[dict],
               short_term_results: dict | None = None,
               prices: dict | None = None,
               run_date: str = "",
               run_at: str = "",
               capital: int = 10_000_000,
               log_dir: str | None = None,
               state: dict | None = None,
               banned_codes: set[str] | None = None,
               queues: dict | None = None) -> list[dict]:
    """두 프로필을 하루치 가상 리밸런싱하고 그림자 기록 2건을 반환한다.

    pass_items는 가드레일 통과 + 공시 경고가 붙은 종목 목록이다.
    차단 종목이 섞여 들어와도 허용 구간(safe/grey) 밖이라 사지 않는다.
    실제 주문은 어떤 경우에도 나가지 않는다.
    """
    if state is None:
        state = load_state(log_dir, capital)
    clean = _clean_prices(prices)
    banned = set(banned_codes or set())
    records = []
    for name, cfg in PROFILES.items():
        if queues:
            # 유형별 엔진 실행: 같은 대기열에서 자기 조건으로 뽑고,
            # 기존 가상 보유만 유지 대상으로 함께 배분한다.
            selected = select_from_queues(
                cfg, queues, state[name].get("positions") or {}, banned)
            held_items = [p for p in pass_items
                          if p["stock_code"]
                          in (state[name].get("positions") or {})]
            pool = selected + [p for p in held_items
                               if p["stock_code"] not in
                               {s["stock_code"] for s in selected}]
        else:
            selected, pool = None, pass_items
        records.append(_run_profile(
            name, cfg, state[name], pool, short_term_results or {},
            clean, banned, run_date, run_at, selected=selected))
    save_state(log_dir, state)
    return records
