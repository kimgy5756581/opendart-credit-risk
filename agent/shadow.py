"""그림자 포트폴리오: 실제 주문 없이 기록으로만 굴리는 비교 실험.

같은 날 같은 입력(후보 대기열·공시 경고·단기 층 판정)을 동결해
받고, 위험 예산 배수 상수 하나만 바꿔 판정 엔진을 유형마다 따로
돌린다. 중립형(배수 1)은 본체 실제 투자이고, 공격형(배수 2)과
보수형(배수 절반)은 여기서 기록으로만 굴린다. 허용 구간
(safe+grey)·대기열 순서·ML 브레이크·종목당 상한 5%(50만원)·
하루 신규 6종목(출처당 3종목)·최대 보유 20종목은 세 유형 모두
같다. 총예산·기본 목표·종목당 위험량 상한만 배수에서 파생한다.
선택도 유형마다 따로 한다: 같은 대기열을 같은 순서로 보되,
유형의 남은 위험 예산과 현금으로 계획 금액(확인형 분할 1차)을
감당할 수 없는 후보는 건너뛰고 다음 순위를 탐색한다. 그래서
자금·예산이 차는 후반에는 선택 종목 자체가 유형마다 달라진다.
1주 미만 건너뛰기(클로드 재검수 N4)도 유형마다 따로 판정한다:
예상 목표 금액의 절반인 1차 금액이 주가보다 작으면 건너뛰고
같은 출처 다음 순위를 탐색한다. 품질 20 종목은 공격형(2배)
1차 80,000원이라 주가 50,000원을 살 수 있지만 중립형(1배)
40,000원·보수형(절반) 20,000원은 못 사므로, 보수형이 가장
많이 건너뛴다. 건너뛴 사유는 skipped 기록에 남긴다.
계획도 유형마다 따로 남긴다(logs/shadow-plan-<유형>-YYYYMMDD.json).
주문 함수는 호출하지 않는다. 체결은 소수점 수량으로
가정하고 수수료/세금/슬리피지는 반영하지 않으므로, 수익률은 실거래
수익이 아니라 규칙 비교용 지표다.

- 공격형(bold): 위험 예산 배수 2(총예산 200, 기본 목표 10%,
  종목당 위험량 상한 10단위). 종목 상한 5%에 걸리는 safe는
  중립형과 금액이 같고, grey·경고 종목은 중립형보다 크게 실린다.
- 보수형(cautious): 위험 예산 배수 절반(총예산 50, 기본 목표
  2.5%, 종목당 위험량 상한 2.5단위). 확신 배수가 높아도
  위험량 상한에 걸려 종목당 최대 2.5%까지만 실린다.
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

from config import (BASE_RISK_BUDGET, MAIN_BASE_PCT, MAIN_CAP_PCT,
                    MAIN_RISK_CAP_PCT, MAX_HOLDINGS,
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
# (config.py에서 본체 자리 기준에 맞춰 파생). 세 유형은 이
# 배수 하나만 다르므로, 유형 간 차이는 위험 예산 한도의
# 효과로 해석할 수 있다. 운영 중에는 바꾸지 않는다.
# 중립형은 그림자가 아니라 본체 실제 투자다. 아래 NEUTRAL은
# 본체(daily_run allocate 기본값)와 같은 값인지 검증하는 기준이다.
PROFILES: dict[str, dict] = {
    "bold": {
        "label": "공격형",
        "budget_multiplier": SHADOW_BOLD_MULTIPLIER,
        "total_budget": SHADOW_BOLD_BUDGET,
        "base_pct": SHADOW_BOLD_BASE_PCT,
        "cap_pct": SHADOW_BOLD_CAP_PCT,
        "risk_cap": SHADOW_BOLD_RISK_CAP,
        "allowed_bands": ("safe", "grey"),
        "grey_base_risk_as_safe": False,
        "ml_brake_enabled": True,
        "ignore_ml_demotion": False,
    },
    "cautious": {
        "label": "보수형",
        "budget_multiplier": SHADOW_CAUTIOUS_MULTIPLIER,
        "total_budget": SHADOW_CAUTIOUS_BUDGET,
        "base_pct": SHADOW_CAUTIOUS_BASE_PCT,
        "cap_pct": SHADOW_CAUTIOUS_CAP_PCT,
        "risk_cap": SHADOW_CAUTIOUS_RISK_CAP,
        "allowed_bands": ("safe", "grey"),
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

# 중립형(본체 실제 투자) 기준값. 그림자로 따로 굴리지 않는다.
# daily_run의 allocate 호출이 이 값(배수 1)과 같은지 테스트로 고정한다.
NEUTRAL_PROFILE: dict = {
    "label": "중립형",
    "budget_multiplier": 1.0,
    "total_budget": BASE_RISK_BUDGET,
    "base_pct": MAIN_BASE_PCT,
    "cap_pct": MAIN_CAP_PCT,
    "risk_cap": MAIN_RISK_CAP_PCT,
    "allowed_bands": ("safe", "grey"),
    "grey_base_risk_as_safe": False,
    "ml_brake_enabled": True,
    "ignore_ml_demotion": False,
}
# 세 유형: 배수에서 파생되는 값(total_budget/base_pct/risk_cap)과
# 라벨을 빼면 전부 같아야 한다. 테스트가 이 불변식을 고정한다.
TYPE_PROFILES: dict[str, dict] = {
    "bold": PROFILES["bold"],
    "neutral": NEUTRAL_PROFILE,
    "cautious": PROFILES["cautious"],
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


def _candidate_cost(cfg: dict, item: dict,
                    equity: float) -> tuple[float, int, int]:
    """후보 1종목의 위험 예산 사용량, 1차 계획 금액, 예상 목표 금액.

    선택 단계 추정치다. 실제 목표 금액은 선택+보유 전체를 함께
    배분하는 _targets가 정한다. 같은 allocate 규칙을 쓰므로
    유형 차이는 배수 파생 값(base_pct/risk_cap)에서만 나온다.
    1차 계획 금액은 확인형 분할 첫날 금액으로 목표의 절반이다.
    """
    entry = apply_ml_brake(
        [dict(item)], enabled=cfg.get("ml_brake_enabled", True))[0]
    alloc = allocate([entry], total_budget=1e18,
                     cap_pct=cfg["cap_pct"], risk_cap=cfg["risk_cap"],
                     base_pct=cfg["base_pct"])[0]
    target_krw = int(equity * alloc["weight_pct"] / 100)
    return float(alloc["budget_used"]), (target_krw + 1) // 2, target_krw


def _item_price(item: dict, prices: dict | None) -> float | None:
    """선택 판정용 주가: 주입 가격 > 대기열 시장 지표 > 항목 가격."""
    raw = (prices or {}).get(item["stock_code"])
    if raw is None:
        raw = (item.get("market") or {}).get("price")
    if raw is None:
        raw = item.get("price_krw", item.get("price"))
    try:
        price = abs(float(str(raw).replace(",", "")))
    except (TypeError, ValueError):
        return None
    return price if price > 0 else None


def select_from_queues_with_skips(
        cfg: dict, queues: dict, positions: dict,
        banned_codes: set[str], equity: float | None = None,
        cash_krw: float | None = None,
        held_budget_used: float = 0.0,
        prices: dict | None = None) -> tuple[list[dict], list[dict]]:
    """같은 대기열을 같은 순서로 보되 유형 한도로 따로 뽑는다.

    고정 틀: 최대 보유 20, 하루 신규 6, 출처당 3, 중복이면 다음
    순위 탐색, 대기열 순서(queue_rank, ML 후순위 반영)는 세 유형
    동일. 유형 차이는 배수 파생 값으로 계산한 예상 금액, 남은
    위험 예산(total_budget - 보유 사용량), 현금뿐이다. 예상
    1차 금액(목표 절반)이 주가보다 작아 1주도 못 사는 후보(N4)와
    예산·현금 한도를 넘는 후보는 건너뛰고 같은 출처 다음 순위를
    탐색하며, 건너뛴 사유 기록(skipped)을 함께 반환한다.
    주가를 모르면 1주 판정을 할 수 없어 그 사유로는 건너뛰지
    않는다. 1차 금액이 주가와 같으면 1주를 살 수 있어 선택한다.
    """
    seats = max(0, MAX_HOLDINGS - len(positions))
    capacity = min(seats, MAX_NEW_PER_DAY)
    selected, seen = [], set(positions) | set(banned_codes)
    skipped: list[dict] = []
    skipped_keys: set[tuple[str, str, str]] = set()

    def record_skip(item: dict, source: str, reason_code: str,
                    reason: str, price: float | None,
                    target_krw: int, planned: int) -> None:
        key = (source, item["stock_code"], reason_code)
        if key in skipped_keys:
            return
        skipped_keys.add(key)
        skipped.append({
            "stock_code": item["stock_code"],
            "corp_name": item.get("corp_name"),
            "candidate_source": source,
            "queue_rank": item.get("queue_rank"),
            "quality_score": item.get("quality_score"),
            "price_krw": int(price) if price else None,
            "expected_target_amount_krw": target_krw,
            "expected_first_tranche_krw": planned,
            "skipped": True,
            "skip_reason_code": reason_code,
            "skipped_reason": reason,
            "reason": reason,
        })

    sources = [s for s in ("liquidity_core", "hidden_gem")
               if (queues or {}).get(s)]
    ordered_by_source = {}
    for source in sources:
        rank_key = "quality_rank" if cfg.get("ignore_ml_demotion") \
            else "queue_rank"
        ordered_by_source[source] = sorted(
            queues[source], key=lambda r: r.get(rank_key) or 999)
    taken_by_source = {s: 0 for s in sources}
    budget_used = float(held_budget_used)
    planned_total = 0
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
                price = _item_price(item, prices)
                if equity:
                    cost, planned, target_krw = _candidate_cost(
                        cfg, item, equity)
                    if price is not None and planned < price:
                        record_skip(
                            item, source,
                            "first_tranche_below_one_share",
                            f"예상 1차 금액 {planned:,}원이 주가 "
                            f"{int(price):,}원보다 작아 1주도 살 수 없어 "
                            f"건너뜀 (예상 목표 {target_krw:,}원, "
                            f"품질 {item.get('quality_score')}, "
                            f"{cfg.get('label', '')} 배수 "
                            f"{cfg.get('budget_multiplier')})",
                            price, target_krw, planned)
                        continue
                    if budget_used + cost > cfg["total_budget"] + 1e-9:
                        record_skip(
                            item, source, "skipped_budget",
                            f"남은 위험 예산으로 감당할 수 없어 건너뜀 "
                            f"(사용 예정 {budget_used + cost:.2f} > "
                            f"총예산 {cfg['total_budget']})",
                            price, target_krw, planned)
                        continue
                    if cash_krw is not None \
                            and planned_total + planned > cash_krw:
                        record_skip(
                            item, source, "skipped_cash",
                            f"남은 현금으로 1차 금액을 감당할 수 없어 "
                            f"건너뜀 (계획 합계 "
                            f"{planned_total + planned:,}원 > 현금 "
                            f"{int(cash_krw):,}원)",
                            price, target_krw, planned)
                        continue
                else:
                    cost, planned, target_krw = 0.0, 0, 0
                chosen = dict(item)
                chosen["candidate_source"] = source
                chosen["shadow_selected"] = True
                if equity:
                    chosen["expected_target_amount_krw"] = target_krw
                    chosen["expected_first_tranche_krw"] = planned
                    chosen["price_krw"] = int(price) if price else None
                selected.append(chosen)
                seen.add(code)
                taken_by_source[source] += 1
                budget_used += cost
                planned_total += planned
                progressed = True
                break
        if not progressed:
            break
    return selected, skipped


def select_from_queues_detailed(
        cfg: dict, queues: dict, positions: dict,
        banned_codes: set[str], **kwargs) -> tuple[list[dict], list[str]]:
    """선택 목록과 예산·현금 사유로 건너뛴 종목코드 목록을 반환한다.

    1주 미만 사유는 예산 사유가 아니므로 이 목록에 넣지 않는다.
    사유 기록 전체는 select_from_queues_with_skips가 반환한다.
    """
    selected, skipped = select_from_queues_with_skips(
        cfg, queues, positions, banned_codes, **kwargs)
    skipped_budget = list(dict.fromkeys(
        r["stock_code"] for r in skipped
        if r["skip_reason_code"] in ("skipped_budget", "skipped_cash")))
    return selected, skipped_budget


def select_from_queues(cfg: dict, queues: dict, positions: dict,
                       banned_codes: set[str], **kwargs) -> list[dict]:
    """select_from_queues_detailed의 선택 목록만 반환한다."""
    return select_from_queues_detailed(
        cfg, queues, positions, banned_codes, **kwargs)[0]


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
                 selected: list[dict] | None = None,
                 skipped_budget_codes: list[str] | None = None,
                 skipped_records: list[dict] | None = None) -> dict:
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
        "skipped_budget_codes": list(skipped_budget_codes or []),
        "skipped": list(skipped_records or []),
        "skipped_one_share_codes": [
            r["stock_code"] for r in (skipped_records or [])
            if r.get("skip_reason_code")
            == "first_tranche_below_one_share"],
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


def shadow_plan_filename(profile: str, run_date: str) -> str:
    # 본체 계획(plan-YYYYMMDD.json)과 섞이지 않게 접두사를 둔다.
    # load_staged_state/export의 plan-*.json 탐색에 걸리지 않는다.
    return f"shadow-plan-{profile}-{run_date.replace('-', '')}.json"


def build_shadow_plan(record: dict, selected: list[dict] | None,
                      run_date: str, run_at: str) -> dict:
    """유형별 하루 계획. 신규는 확인형 분할 1차(목표 절반)까지만.

    본체 계획과 같은 모양(종목/목표/계획 금액/차수/상태)이되
    virtual=True, ordered=False라 실제 주문 경로와 섞이지 않는다.
    """
    source_by_code = {s["stock_code"]: s.get("candidate_source")
                      for s in (selected or [])}
    items, held_items = [], []
    for t in record.get("targets") or []:
        entry = {
            "stock_code": t["stock_code"],
            "corp_name": t.get("corp_name"),
            "band": t.get("band"),
            "candidate_source": source_by_code.get(t["stock_code"]),
            "weight_pct": t.get("weight_pct"),
            "target_amount_krw": t.get("target_amount_krw"),
        }
        if t["stock_code"] in source_by_code:
            target = int(t.get("target_amount_krw") or 0)
            planned = (target + 1) // 2
            items.append({**entry, "planned_amount_krw": planned,
                          "remaining_after_krw": target - planned,
                          "tranche": 1, "status": "virtual_planned"})
        else:
            held_items.append({**entry, "status": "virtual_held"})
    return {
        "record_type": "shadow_execution_plan",
        "profile": record.get("profile"),
        "profile_label": record.get("profile_label"),
        "plan_date": run_date,
        "created_at": run_at,
        "virtual": True,
        "ordered": False,
        "config": record.get("config"),
        "selected_codes": record.get("selected_codes") or [],
        "selected_by_source": record.get("selected_by_source") or {},
        "skipped_budget_codes": record.get("skipped_budget_codes") or [],
        "skipped": record.get("skipped") or [],
        "skipped_one_share_codes":
            record.get("skipped_one_share_codes") or [],
        "items": items,
        "held_items": held_items,
        "target_total_krw": sum(i["target_amount_krw"] or 0 for i in items),
        "planned_total_krw": sum(i["planned_amount_krw"] for i in items),
        "cash_krw": record.get("cash_krw"),
        "invested_krw": record.get("invested_krw"),
        "equity_krw": record.get("equity_krw"),
    }


def save_shadow_plan(log_dir: str | None, plan: dict) -> str | None:
    if not log_dir:
        return None
    os.makedirs(log_dir, exist_ok=True)
    name = shadow_plan_filename(plan["profile"], plan["plan_date"])
    path = os.path.join(log_dir, name)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(plan, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)
    return name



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
    """프로필마다 하루치 가상 리밸런싱하고 그림자 기록을 반환한다.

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
        profile_state = state[name]
        positions = profile_state.get("positions") or {}
        if queues:
            # 유형별 엔진 실행: 같은 대기열·같은 순서에서 자기
            # 위험 예산·현금 한도로 뽑고, 기존 가상 보유만 유지
            # 대상으로 함께 배분한다.
            held_items = [p for p in pass_items
                          if p["stock_code"] in positions]
            equity_before = float(profile_state.get("cash_krw") or 0) \
                + _position_value(positions, clean)
            held_eligible = [dict(p) for p in held_items
                             if p.get("band") in cfg["allowed_bands"]
                             and p["stock_code"] in clean]
            held_budget_used = sum(
                a["budget_used"] for a in allocate(
                    [apply_ml_brake([p], enabled=cfg.get(
                        "ml_brake_enabled", True))[0]
                     for p in held_eligible],
                    total_budget=1e18, cap_pct=cfg["cap_pct"],
                    risk_cap=cfg["risk_cap"],
                    base_pct=cfg["base_pct"])) if held_eligible else 0.0
            selected, skipped_records = select_from_queues_with_skips(
                cfg, queues, positions, banned,
                equity=equity_before,
                cash_krw=float(profile_state.get("cash_krw") or 0),
                held_budget_used=held_budget_used,
                prices=clean)
            skipped = list(dict.fromkeys(
                r["stock_code"] for r in skipped_records
                if r["skip_reason_code"]
                in ("skipped_budget", "skipped_cash")))
            pool = selected + [p for p in held_items
                               if p["stock_code"] not in
                               {s["stock_code"] for s in selected}]
        else:
            selected, skipped, skipped_records, pool = \
                None, [], [], pass_items
        record = _run_profile(
            name, cfg, profile_state, pool, short_term_results or {},
            clean, banned, run_date, run_at, selected=selected,
            skipped_budget_codes=skipped,
            skipped_records=skipped_records)
        # 계획은 유형마다 따로 남긴다. 중복 실행이면 기존 계획을
        # 덮지 않고 파일 이름만 기록에 붙인다.
        plan_name = shadow_plan_filename(name, run_date)
        if record.get("status") == "virtual_rebalanced":
            plan = build_shadow_plan(record, selected, run_date, run_at)
            record["plan_target_total_krw"] = plan["target_total_krw"]
            record["plan_planned_total_krw"] = plan["planned_total_krw"]
            record["plan_file"] = save_shadow_plan(log_dir, plan) \
                or plan_name
        else:
            record["plan_target_total_krw"] = None
            record["plan_planned_total_krw"] = None
            record["plan_file"] = plan_name if log_dir and os.path.exists(
                os.path.join(log_dir, plan_name)) else None
        records.append(record)
    save_state(log_dir, state)
    return records
