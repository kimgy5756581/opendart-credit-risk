"""후보 깔때기: 전 종목 점수에서 출처별 신규 후보를 규칙으로 추린다.

기존 50개 고정 유니버스는 차단 확인용 표본이었다. distress/critical
15개는 확정적으로 차단되므로 운영 후보에 계속 섞을 이유가 없다.
이 모듈은 그 15개를 감시 패널로 분리하고, 신규 매수 후보는 아래
두 출처에서만 만든다.

- liquidity_core(유동성 핵심): safe/grey 중 20일 평균 거래대금
  상위 60개를 씨앗으로 삼아 같은 안전 조건을 통과한 대기열.
- hidden_gem(숨은 진주): safe 중 Z″ 상위 20%이면서 최근 2개
  사업연도 영업이익이 모두 흑자인 종목의 대기열.
- interest_surge(관심 급증): 거래대금 급증 종목. 감시 전용이라
  이 출처만으로는 절대 선택되지 않는다.

공통 안전 조건(사전 고정): 보유/재진입 금지/위험 감시 패널 제외,
20일 평균 거래대금 5억원 이상, 가격 2,000~250,000원, 공시 경고
0단계, 단기 층 PASS. 품질 점수는 같은 날·같은 출처 안에서
Z″/전년 대비 Z″ 변화/영업이익률/낮은 부채비율/낮은 20일 변동성의
백분위를 동일가중 평균한 값이며 대기열 순서만 정한다. 실제 비중은
risk_budget의 위험 예산이 정한다. 결측 백분위는 50으로 둔다.
머신러닝 보조 브레이크(ml_brake 참조): 규칙 통과 종목 중 ML 위험
상위 10%는 차단하지 않고 같은 출처 대기열의 비브레이크 종목 뒤로
보낸다. 공시 경고 0 조건은 공시 경고 기준이라 ML 때문에 후보가
통째로 제외되지는 않는다.

선택 상한: 최대 보유 20종목, 하루 신규 최대 6종목, 출처별 최대
3종목. 한 출처 대기열이 비어도 다른 출처로 채우지 않는다.
같은 종목이 양쪽 대기열에 있으면 한 번만 선택하고 다음 순위를
탐색해 빈자리를 만들지 않는다.
거래대금 순위 조회가 실패하면 유동성 핵심 대기열은 비운다.
순위 없이 시장 자료가 있는 종목(숨은 진주 등)을 핵심으로
라벨링하지 않는다. 스냅샷이 3일을 넘으면 신규 선택을 하지
않는다(오래된 점수로 사지 않는다).
자리가 1개뿐이면 날짜 홀짝으로 출처 우선순위를 번갈아 적용해
한 출처가 자리를 독점하지 않게 한다.
1주 미만 건너뛰기(클로드 재검수 N4): 품질 배수 (품질/50)² 때문에
품질 20 종목은 중립형(배수 1) 목표가 0.8%(80,000원), 확인형
분할 1차는 절반인 40,000원이라 주가 50,000원이면 1주도 못 산다.
그런 후보를 선택하면 출처 쿼터만 쓰고 다음 날 같은 종목이 다시
뽑힌다. 그래서 선택 단계에서 예상 목표 금액(단일 종목 allocate
추정치)의 절반인 1차 금액이 주가보다 작은 후보는 건너뛰고 같은
출처 다음 순위를 탐색하며, 건너뛴 사유를 skipped 기록에 남긴다.
본체 선택은 중립형 기준이고, 공격형(2배)/보수형(절반)은
shadow.select_from_queues_with_skips가 각자 배수 파생 값으로
같은 판정을 따로 한다. 대기열 자체에서는 빼지 않으므로 공격형은
중립형이 건너뛴 종목을 자기 금액으로 다시 뽑을 수 있다.
상한 5%는 목표가 아니라는 원칙과 하루 신규 6/출처당 3은 그대로다.
"""
from __future__ import annotations

import json
import math
import os
import urllib.parse
from collections import Counter
from datetime import date

from config import (CAPITAL_KRW, MAIN_BASE_PCT, MAIN_CAP_PCT,
                    MAIN_RISK_CAP_PCT, MAX_HOLDINGS, MAX_NEW_PER_DAY,
                    MAX_NEW_PER_SOURCE, MAX_PRICE_KRW,
                    MIN_AVG_TRADING_VALUE_20D_KRW)
from guardrail import DEFAULT_SUPABASE_URL, _get
from ml_brake import annotate_ml_brake, apply_ml_brake
from risk_budget import allocate
from short_term import evaluate as evaluate_short_term
from short_term import indicators as short_term_indicators

RULE_VERSION = "candidate-funnel-v4-20261230-new6"
# 하루 신규 6종목(출처별 3종목)은 config.py가 단일 출처다.
# 옛 2종목은 "점진적으로 계획하고 사라"는 지시를 천천히 사라는
# 뜻으로 잘못 바꾼 값이라 폐기했다. 자체 사전 운영 약 20일 실험에서는 자리 충전이
# 11일 걸리면 절반 기간이 현금이라 측정이 흐려진다(클로드 상담).
# 대기열/씨앗/감시/배치 크기는 계산량 상한용 고정값이라
# 근거가 없다. 대기열이 하루 선택(출처별 3종목)보다 충분히
# 길다는 것만으로 정했다.
QUEUE_SIZE = 15
CORE_SEED_SIZE = 60
SURGE_WATCH_SIZE = 30
# 숨은 진주 상위 20%는 부분 근거만 있다. 확정 표본 8,992건에서
# Z″ 상위 20% 1년 이벤트율은 0.72%로 safe 평균 1.43%의 절반
# 수준이라 좁히는 방향 자체는 맞지만, 상위 10%(0.89%)가
# 10~20% 구간보다 낮지 않아 20%가 최적이라는 근거는 없다.
# 영업이익 2년 흑자 조건까지 붙인 실제 대기열의 이벤트율은
# 측정되지 않았다. 민감도 확인: 비율 10/20/30%로 대기열
# 크기와 통과 종목 Z″ 분포를 비교한다. 운영 중에는 바꾸지 않는다.
GEM_TOP_RATIO = 0.20
# 가격 하한 2,000원은 저가주 기준 1,000원의 2배로 둔 고정값이다.
MIN_PRICE_KRW = 2_000
# 거래대금 급증 3배는 감시 전용 표시 기준이라 근거가 없다.
SURGE_RATIO_MIN = 3.0
MARKET_BATCH_SIZE = 60
SNAPSHOT_MAX_AGE_DAYS = 3  # 3일 초과 스냅샷으로는 신규 매수하지 않는다

SOURCE_LIQUIDITY_CORE = "liquidity_core"
SOURCE_HIDDEN_GEM = "hidden_gem"
SOURCE_INTEREST_SURGE = "interest_surge"
SOURCE_WATCH_PANEL = "watch_panel_risk"
SOURCE_HELD = "held"
SOURCE_STAGED = "staged_confirmation"
BUY_SOURCES = (SOURCE_LIQUIDITY_CORE, SOURCE_HIDDEN_GEM)
SOURCE_LABELS = {
    SOURCE_LIQUIDITY_CORE: "유동성 핵심",
    SOURCE_HIDDEN_GEM: "숨은 진주",
    SOURCE_INTEREST_SURGE: "관심 급증(감시 전용)",
    SOURCE_WATCH_PANEL: "위험 감시 패널",
    SOURCE_HELD: "보유 종목",
    SOURCE_STAGED: "확인형 분할 재심사",
}

# 2026-12-30 고정 유니버스 중 distress 10 + critical 5.
# 주문 대상이 아니라 차단/회복 여부를 매일 기록하는 감시 패널이다.
WATCH_PANEL: list[tuple[str, str, str]] = [
    ("328130", "루닛", "distress"),
    ("032500", "케이엠더블유", "distress"),
    ("079980", "휴비스", "distress"),
    ("005950", "이수화학", "distress"),
    ("011160", "두산건설", "distress"),
    ("095700", "제넥신", "distress"),
    ("299660", "셀리드", "distress"),
    ("066910", "손오공", "distress"),
    ("061970", "LB세미콘", "distress"),
    ("376930", "노을", "distress"),
    ("011810", "STX", "critical"),
    ("001470", "삼부토건", "critical"),
    ("068240", "다원시스", "critical"),
    ("245620", "EDGC", "critical"),
    ("060240", "스타코링크", "critical"),
]
WATCH_PANEL_CODES = {code for code, _name, _band in WATCH_PANEL}


def _num(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def normalize_row(row: dict) -> dict:
    """candidate_inputs 행 또는 테스트 행을 공통 모양으로 맞춘다."""
    companies = row.get("companies") or {}
    code = str(row.get("stock_code") or companies.get("stock_code")
               or "").strip().lstrip("A")
    if code.isdigit():
        code = code.zfill(6)
    out = dict(row)
    out["stock_code"] = code
    out["corp_name"] = row.get("corp_name") or companies.get("corp_name")
    out["companies"] = {"corp_name": out["corp_name"], "stock_code": code}
    for field in ("z2", "prev_z2", "z2_change", "impairment_pct",
                  "current_ratio_pct", "debt_ratio_pct",
                  "operating_profit", "prev_operating_profit", "revenue",
                  "operating_margin_pct"):
        out[field] = _num(row.get(field))
    if out["z2_change"] is None and out["z2"] is not None \
            and out["prev_z2"] is not None:
        out["z2_change"] = round(out["z2"] - out["prev_z2"], 4)
    if out["operating_margin_pct"] is None \
            and out["operating_profit"] is not None \
            and out["revenue"] not in (None, 0):
        out["operating_margin_pct"] = round(
            100.0 * out["operating_profit"] / out["revenue"], 4)
    return out


def fetch_candidate_rows(page_size: int = 1000) -> dict[str, dict]:
    """Supabase candidate_inputs 전 행을 페이지 단위로 읽는다."""
    base_url = os.environ.get("SUPABASE_URL", DEFAULT_SUPABASE_URL)
    anon_key = os.environ.get("SUPABASE_ANON_KEY")
    if not anon_key:
        raise RuntimeError("SUPABASE_ANON_KEY 환경변수가 없습니다.")
    select = (
        "stock_code,corp_name,corp_code,snapshot_date,bsns_year,band,z2,"
        "prev_z2,z2_change,impairment_pct,current_ratio_pct,debt_ratio_pct,"
        "operating_profit,prev_operating_profit,revenue,operating_margin_pct"
    )
    rows: dict[str, dict] = {}
    offset = 0
    while True:
        path = (
            f"candidate_inputs?select={urllib.parse.quote(select, safe=',')}"
            f"&order=stock_code.asc&limit={page_size}&offset={offset}"
        )
        page = _get(path, base_url, anon_key)
        for raw in page:
            row = normalize_row(raw)
            if row["stock_code"]:
                rows[row["stock_code"]] = row
        if len(page) < page_size:
            return rows
        offset += page_size


def _percentiles(values: list[float | None], higher_is_better: bool) -> list[float]:
    """평균 순위 백분위(0~100). 결측은 50, 동점은 같은 값."""
    present = sorted(v for v in values if v is not None)
    if not present:
        return [50.0] * len(values)
    out = []
    for value in values:
        if value is None:
            out.append(50.0)
            continue
        less = sum(1 for v in present if v < value)
        equal = sum(1 for v in present if v == value)
        pct = 100.0 * (less + 0.5 * equal) / len(present)
        out.append(pct if higher_is_better else 100.0 - pct)
    return out


def add_quality_scores(items: list[dict]) -> list[dict]:
    """같은 출처 풀 안에서 품질 점수를 붙여 대기열 순서로 정렬한다."""
    if not items:
        return []
    components = [
        _percentiles([_num(i.get("z2")) for i in items], True),
        _percentiles([_num(i.get("z2_change")) for i in items], True),
        _percentiles([_num(i.get("operating_margin_pct")) for i in items], True),
        _percentiles([_num(i.get("debt_ratio_pct")) for i in items], False),
        _percentiles([_num((i.get("market") or {}).get(
            "volatility_20d_pct")) for i in items], False),
    ]
    scored = []
    for idx, item in enumerate(items):
        row = dict(item)
        row["quality_components_pct"] = {
            "z2": round(components[0][idx], 2),
            "z2_change": round(components[1][idx], 2),
            "operating_margin": round(components[2][idx], 2),
            "low_debt_ratio": round(components[3][idx], 2),
            "low_volatility_20d": round(components[4][idx], 2),
        }
        row["quality_score"] = round(
            sum(c[idx] for c in components) / len(components), 2)
        scored.append(row)
    scored.sort(key=lambda r: (
        -r["quality_score"],
        -(_num((r.get("market") or {}).get(
            "avg_trading_value_20d_krw")) or 0),
        r["stock_code"],
    ))
    for rank, row in enumerate(scored, 1):
        row["quality_rank"] = rank
    # ML 브레이크 후순위: 품질 순서는 보존하되 브레이크 종목을
    # 같은 출처의 비브레이크 종목 뒤로 보낸다. 전부 브레이크면
    # 품질 순서 그대로라 차단으로 작동하지 않는다.
    scored.sort(key=lambda r: (bool(r.get("ml_brake")),
                               r["quality_rank"]))
    for rank, row in enumerate(scored, 1):
        row["queue_rank"] = rank
        row["ml_queue_demoted"] = bool(
            row.get("ml_brake") and rank > row["quality_rank"])
    return scored


def _market_metric(raw: dict | None) -> dict | None:
    if not raw:
        return None
    price = _num(raw.get("price", raw.get("last_close")))
    avg_value = _num(raw.get("avg_trading_value_20d_krw"))
    last_value = _num(raw.get("last_trading_value_krw"))
    surge = _num(raw.get("surge_ratio"))
    if surge is None and last_value is not None and avg_value:
        surge = last_value / avg_value
    return {
        "price": int(abs(price)) if price else None,
        "avg_trading_value_20d_krw": int(avg_value) if avg_value else None,
        "last_trading_value_krw": int(last_value) if last_value else None,
        "surge_ratio": round(surge, 3) if surge is not None else None,
        "volatility_20d_pct": _num(raw.get("volatility_20d_pct")),
    }


def _warning(disclosures: dict | None, code: str) -> int | None:
    if disclosures is None:
        return None
    item = disclosures.get(code)
    if item is None:
        return None
    return int(item.get("warning") or 0)


def _short_decision(short_terms: dict | None, code: str) -> str | None:
    if short_terms is None:
        return None
    item = short_terms.get(code)
    return item.get("decision") if item else None


def _eligible_queue(pool: list[dict], source: str,
                    market: dict, disclosures: dict | None,
                    short_terms: dict | None) -> tuple[list[dict], dict]:
    """공통 안전 조건을 적용하고 단계별 통과 수를 센다."""
    counts = {
        "pool": len(pool),
        "market_checked": 0,
        "liquidity_price_pass": 0,
        "warning0_pass": 0,
        "short_pass": 0,
    }
    eligible = []
    for row in pool:
        code = row["stock_code"]
        metric = _market_metric(market.get(code))
        if metric is None:
            continue
        counts["market_checked"] += 1
        if not metric["avg_trading_value_20d_krw"] \
                or metric["avg_trading_value_20d_krw"] \
                < MIN_AVG_TRADING_VALUE_20D_KRW \
                or not metric["price"] \
                or not MIN_PRICE_KRW <= metric["price"] <= MAX_PRICE_KRW:
            continue
        counts["liquidity_price_pass"] += 1
        if _warning(disclosures, code) != 0:
            continue
        counts["warning0_pass"] += 1
        if _short_decision(short_terms, code) != "PASS":
            continue
        counts["short_pass"] += 1
        item = dict(row)
        item["candidate_source"] = source
        item["candidate_source_label"] = SOURCE_LABELS[source]
        item["market"] = metric
        item["disclosure_warning"] = 0
        item["short_term_decision"] = "PASS"
        eligible.append(item)
    queue = add_quality_scores(eligible)[:QUEUE_SIZE]
    counts["queue"] = len(queue)
    return queue, counts


def _source_priority(run_date: str | date | None) -> tuple[str, str]:
    """자리가 1개뿐일 때 날짜 홀짝으로 출처 우선순위를 번갈아 둔다."""
    try:
        day = date.fromisoformat(str(run_date)[:10]) if run_date else date.today()
        ordinal = day.toordinal()
    except ValueError:
        ordinal = date.today().toordinal()
    if ordinal % 2:
        return BUY_SOURCES
    return tuple(reversed(BUY_SOURCES))


def expected_amounts(item: dict, capital_krw: float) -> tuple[int, int]:
    """중립형(배수 1) 예상 목표 금액과 확인형 분할 1차 금액(절반).

    선택 단계 추정치다. 실제 목표는 선택+보유 전체를 함께 배분하는
    daily_run allocate가 정하지만, 같은 allocate 규칙(품질 배수,
    구간 위험량, ML 브레이크 경고, 상한 5%)을 단일 종목에 적용하므로
    품질 20·safe·Z″ 2.6 이상이면 목표 0.8%·1차 0.4%가 나온다.
    """
    entry = apply_ml_brake([dict(item)])[0]
    alloc = allocate([entry], total_budget=1e18,
                     cap_pct=MAIN_CAP_PCT, risk_cap=MAIN_RISK_CAP_PCT,
                     base_pct=MAIN_BASE_PCT)[0]
    target_krw = int(capital_krw * alloc["weight_pct"] / 100)
    return target_krw, (target_krw + 1) // 2


def one_share_skip_record(item: dict, source: str,
                          capital_krw: float) -> dict | None:
    """1차 금액으로 1주도 못 사면 건너뛴 사유 기록, 살 수 있으면 None.

    주가를 모르면 판정할 수 없어 건너뛰지 않는다(대기열 종목은
    시장 지표가 있어야 들어오므로 실제로는 주가가 있다).
    1차 금액이 주가와 같으면 1주를 살 수 있어 선택한다.
    """
    price = _num((item.get("market") or {}).get("price"))
    if not price or price <= 0 or not capital_krw:
        return None
    target_krw, first_tranche_krw = expected_amounts(item, capital_krw)
    if first_tranche_krw >= price:
        return None
    reason = (
        f"예상 1차 금액 {first_tranche_krw:,}원이 주가 {int(price):,}원보다 "
        f"작아 1주도 살 수 없어 건너뜀 "
        f"(예상 목표 {target_krw:,}원, 품질 {item.get('quality_score')})")
    return {
        "stock_code": item["stock_code"],
        "corp_name": item.get("corp_name"),
        "candidate_source": source,
        "queue_rank": item.get("queue_rank"),
        "quality_score": item.get("quality_score"),
        "price_krw": int(price),
        "expected_target_amount_krw": target_krw,
        "expected_first_tranche_krw": first_tranche_krw,
        "skipped": True,
        "skip_reason_code": "first_tranche_below_one_share",
        "skipped_reason": reason,
        "reason": reason,
    }


def build_candidates(rows: dict[str, dict] | list[dict],
                     market: dict | None = None,
                     disclosures: dict | None = None,
                     short_terms: dict | None = None,
                     held_codes: set[str] | None = None,
                     banned_codes: set[str] | None = None,
                     liquidity_seed_codes: list[str] | None = None,
                     run_date: str | None = None,
                     max_holdings: int = MAX_HOLDINGS,
                     liquidity_ranking_failed: bool = False,
                     ml_scores: dict | None = None,
                     capital_krw: float = CAPITAL_KRW) -> dict:
    """순수 깔때기. 네트워크 없이 단계별 개수와 선택 결과를 낸다.

    rows는 전 종목 candidate_inputs 행, market은 종목별 시장 지표,
    disclosures/short_terms는 종목별 공시 경고/단기 판정이다.
    시장·공시·단기 자료가 없는 종목은 통과시키지 않는다(fail-closed).
    """
    market = market or {}
    held_codes = set(held_codes or set())
    banned_codes = set(banned_codes or set())
    if isinstance(rows, dict):
        all_rows = [normalize_row(r) for r in rows.values()]
    else:
        all_rows = [normalize_row(r) for r in rows]
    # 같은 종목 중복 행은 마지막 것만 남긴다.
    by_code = {r["stock_code"]: r for r in all_rows if r["stock_code"]}
    # ML 브레이크 표시를 전 행에 붙인다. 점수가 없으면 표시만
    # missing으로 남고 대기열 순서는 품질 순서 그대로다.
    by_code = {code: annotate_ml_brake(row, ml_scores)
               for code, row in by_code.items()}
    all_rows = list(by_code.values())
    band_counts = Counter(r.get("band") or "unknown" for r in all_rows)
    excluded = held_codes | banned_codes | WATCH_PANEL_CODES
    # 스냅샷 신선도: 가장 최신 snapshot_date 기준 3일 초과면 신규
    # 선택을 막는다. 날짜가 아예 없으면 여기서 막지 않고(테스트
    # 주입 등) 가드레일/실제 입력의 날짜로 판정한다.
    try:
        _run_day = date.fromisoformat(str(run_date)[:10]) if run_date \
            else date.today()
    except ValueError:
        _run_day = date.today()
    _snap_dates = []
    for r in all_rows:
        try:
            _snap_dates.append(date.fromisoformat(
                str(r.get("snapshot_date") or "")[:10]))
        except ValueError:
            continue
    snapshot_date = max(_snap_dates) if _snap_dates else None
    snapshot_age_days = ((_run_day - snapshot_date).days
                         if snapshot_date else None)
    snapshot_blocked = (snapshot_age_days is not None
                        and snapshot_age_days > SNAPSHOT_MAX_AGE_DAYS)

    safe_rows = [r for r in all_rows
                 if r.get("band") == "safe" and r.get("z2") is not None]
    safe_rows.sort(key=lambda r: (-r["z2"], r["stock_code"]))
    gem_cut_count = int(len(safe_rows) * GEM_TOP_RATIO)
    gem_top = safe_rows[:gem_cut_count]
    gem_threshold = gem_top[-1]["z2"] if gem_top else None
    gem_profit = [
        r for r in gem_top
        if (r.get("operating_profit") or 0) > 0
        and (r.get("prev_operating_profit") or 0) > 0
    ]
    gem_pool = [r for r in gem_profit if r["stock_code"] not in excluded]
    gem_queue, gem_counts = _eligible_queue(
        gem_pool, SOURCE_HIDDEN_GEM, market, disclosures, short_terms)

    safe_grey = [r for r in all_rows if r.get("band") in ("safe", "grey")]
    if liquidity_ranking_failed:
        # 순위 조회 실패: 핵심 대기열을 비운다. 시장 자료가 있는
        # 다른 출처 종목을 핵심으로 라벨링하지 않는다.
        core_seed = []
    elif liquidity_seed_codes is not None:
        seed_order = {code: i for i, code in enumerate(liquidity_seed_codes)}
        core_seed = [by_code[code] for code in liquidity_seed_codes
                     if code in by_code
                     and by_code[code].get("band") in ("safe", "grey")]
        core_seed.sort(key=lambda r: (
            -((_market_metric(market.get(r["stock_code"])) or {}).get(
                "avg_trading_value_20d_krw") or 0),
            seed_order.get(r["stock_code"], len(seed_order)),
            r["stock_code"],
        ))
    else:
        core_seed = sorted(
            safe_grey,
            key=lambda r: (
                -((_market_metric(market.get(r["stock_code"])) or {}).get(
                    "avg_trading_value_20d_krw") or 0),
                r["stock_code"],
            ))
        core_seed = [r for r in core_seed
                     if (_market_metric(market.get(r["stock_code"])) or {})
                     .get("avg_trading_value_20d_krw")]
    core_seed = core_seed[:CORE_SEED_SIZE]
    core_pool = [r for r in core_seed if r["stock_code"] not in excluded]
    core_queue, core_counts = _eligible_queue(
        core_pool, SOURCE_LIQUIDITY_CORE, market, disclosures, short_terms)

    # 관심 급증은 감시 전용이다. 차단 구간이어도 기록은 하되 선택하지 않는다.
    surge = []
    for row in all_rows:
        metric = _market_metric(market.get(row["stock_code"]))
        if not metric or metric["surge_ratio"] is None \
                or metric["surge_ratio"] < SURGE_RATIO_MIN:
            continue
        item = dict(row)
        item["candidate_source"] = SOURCE_INTEREST_SURGE
        item["candidate_source_label"] = SOURCE_LABELS[SOURCE_INTEREST_SURGE]
        item["market"] = metric
        item["watch_only"] = True
        surge.append(item)
    surge.sort(key=lambda r: (-r["market"]["surge_ratio"], r["stock_code"]))
    surge = surge[:SURGE_WATCH_SIZE]
    surge_codes = {r["stock_code"] for r in surge}

    queues = {
        SOURCE_LIQUIDITY_CORE: core_queue,
        SOURCE_HIDDEN_GEM: gem_queue,
    }
    if snapshot_blocked:
        queues = {source: [] for source in queues}
    seats = max(0, max_holdings - len(held_codes))
    capacity = min(seats, MAX_NEW_PER_DAY)
    priority = _source_priority(run_date)
    selected: list[dict] = []
    selected_codes: set[str] = set()
    skipped: list[dict] = []
    skipped_keys: set[tuple[str, str]] = set()
    # 출처를 번갈아 뽑는다: 자리가 적어도 한 출처가 독점하지 않고,
    # 중복 종목과 1주도 못 사는 종목(N4)은 건너뛰고 같은 출처
    # 다음 순위를 탐색한다. 건너뛴 종목은 출처 쿼터를 쓰지 않는다.
    taken_by_source = {source: 0 for source in priority}
    while len(selected) < capacity:
        progressed = False
        for source in priority:
            if len(selected) >= capacity \
                    or taken_by_source[source] >= MAX_NEW_PER_SOURCE:
                continue
            for item in queues[source]:
                if item["stock_code"] in selected_codes:
                    continue
                skip = one_share_skip_record(item, source, capital_krw)
                if skip is not None:
                    key = (source, item["stock_code"])
                    if key not in skipped_keys:
                        skipped_keys.add(key)
                        skipped.append(skip)
                    continue
                chosen = dict(item)
                target_krw, first_tranche_krw = expected_amounts(
                    item, capital_krw)
                chosen["expected_target_amount_krw"] = target_krw
                chosen["expected_first_tranche_krw"] = first_tranche_krw
                chosen["candidate_sources"] = [source] + (
                    [SOURCE_INTEREST_SURGE]
                    if item["stock_code"] in surge_codes else [])
                chosen["selected"] = True
                chosen["selection_reason"] = (
                    f"{SOURCE_LABELS[source]} 대기열 {item['queue_rank']}위, "
                    f"품질 점수 {item['quality_score']}"
                    + (f", ML 브레이크(위험 백분위 "
                       f"{item.get('ml_percentile'):.1f}) 후순위 적용"
                       if item.get("ml_brake")
                       and item.get("ml_percentile") is not None else ""))
                selected.append(chosen)
                selected_codes.add(item["stock_code"])
                taken_by_source[source] += 1
                progressed = True
                break
        if not progressed:
            break

    panel = []
    for code, name, selected_band in WATCH_PANEL:
        row = dict(by_code.get(code) or {
            "stock_code": code, "corp_name": name, "band": None,
            "z2": None, "impairment_pct": None, "bsns_year": None,
            "companies": {"corp_name": name, "stock_code": code},
        })
        row["corp_name"] = row.get("corp_name") or name
        row["candidate_source"] = SOURCE_WATCH_PANEL
        row["candidate_source_label"] = SOURCE_LABELS[SOURCE_WATCH_PANEL]
        row["selected_band"] = selected_band
        row["watch_only"] = True
        row["recovered"] = row.get("band") in ("safe", "grey")
        panel.append(row)

    stage_counts = {
        "all_scores": len(all_rows),
        "band_counts": dict(sorted(band_counts.items())),
        "safe_grey": len(safe_grey),
        "held_count": len(held_codes),
        "max_holdings": max_holdings,
        "seats": seats,
        "new_capacity": capacity,
        "source_priority": list(priority),
        "hidden_gem": {
            "safe_with_z2": len(safe_rows),
            "top20_count": len(gem_top),
            "z2_threshold": gem_threshold,
            "operating_profit_2y_positive": len(gem_profit),
            "after_exclusions": len(gem_pool),
            **gem_counts,
        },
        "liquidity_core": {
            "seed_top60": len(core_seed),
            "after_exclusions": len(core_pool),
            **core_counts,
        },
        "interest_surge_watch": len(surge),
        "watch_panel": len(panel),
        "selected_by_source": dict(Counter(
            r["candidate_source"] for r in selected)),
        "selected": len(selected),
        "skipped_one_share_count": len(skipped),
        "skipped_one_share_codes": [r["stock_code"] for r in skipped],
        "ml_brake": {
            "scores_available": bool(ml_scores),
            "rule_pass_scored": sum(
                1 for r in all_rows
                if r.get("ml_score_status") in ("scored", "top_decile")),
            "top_decile": sum(1 for r in all_rows if r.get("ml_brake")),
            "queue_top_decile": sum(
                1 for queue in queues.values() for r in queue
                if r.get("ml_brake")),
            "queue_demoted": sum(
                1 for queue in queues.values() for r in queue
                if r.get("ml_queue_demoted")),
            "selected_top_decile": sum(
                1 for r in selected if r.get("ml_brake")),
        },
        "liquidity_ranking_failed": liquidity_ranking_failed,
        "snapshot_date": (snapshot_date.isoformat()
                          if snapshot_date else None),
        "snapshot_age_days": snapshot_age_days,
        "snapshot_blocked": snapshot_blocked,
    }
    return {
        "rule_version": RULE_VERSION,
        "selected": selected,
        "skipped": skipped,
        "queues": queues,
        "surge_watch": surge,
        "watch_panel": panel,
        "stage_counts": stage_counts,
        "rows_by_code": by_code,
    }


def _bars_metric(bars: list[dict], today: date) -> tuple[dict, dict]:
    verdict = evaluate_short_term(bars, today=today)
    completed = [b for b in bars
                 if str(b.get("date") or "").replace("-", "")[:8]
                 < today.strftime("%Y%m%d")]
    ind = verdict.get("indicators") or (
        short_term_indicators(completed) if completed else {})
    metric = {
        "price": ind.get("last_close"),
        "avg_trading_value_20d_krw": ind.get("avg_trading_value_20d_krw"),
        "last_trading_value_krw": (
            int(completed[-1]["trading_value"]) if completed else None),
        "volatility_20d_pct": ind.get("volatility_20d_pct"),
    }
    if metric["last_trading_value_krw"] and metric["avg_trading_value_20d_krw"]:
        metric["surge_ratio"] = round(
            metric["last_trading_value_krw"]
            / metric["avg_trading_value_20d_krw"], 3)
    return metric, verdict


def collect_candidate_inputs(rows: dict[str, dict], client,
                             held_codes: set[str] | None = None,
                             banned_codes: set[str] | None = None,
                             disclosure_checker=None,
                             run_date: str | None = None,
                             ml_scores: dict | None = None) -> dict:
    """실제 실행용 입력 수집. DB 필터를 먼저 적용해 일봉 호출을 줄인다.

    유동성 핵심 씨앗은 키움 거래대금 상위 순위(ka10032)에서 받고,
    숨은 진주는 DB 조건 통과 종목을 품질 예비 순서로 60개씩 확인해
    대기열 15개를 채우면 멈춘다. 관심 급증 씨앗도 순위 종목의
    일봉으로 검증한다. 주문은 하지 않는다.
    """
    today = date.fromisoformat(run_date) if run_date else date.today()
    held_codes = set(held_codes or set())
    banned_codes = set(banned_codes or set())
    excluded = held_codes | banned_codes | WATCH_PANEL_CODES
    # 숨은 진주 예비 순서에도 ML 후순위를 적용해, 브레이크 종목만
    # 먼저 확인하다 대기열이 차서 비브레이크 종목을 못 보는 일을 막는다.
    by_code = {code: annotate_ml_brake(normalize_row(row), ml_scores)
               for code, row in rows.items()}
    market: dict[str, dict] = {}
    short_terms: dict[str, dict] = {}
    disclosures: dict[str, dict] = {}
    fetch_counts = Counter()

    def fetch_bars(codes: list[str]) -> None:
        for code in dict.fromkeys(codes):
            if code in market or code in short_terms:
                continue
            fetch_counts["daily_bars_calls"] += 1
            try:
                bars = client.daily_bars(code)
                metric, verdict = _bars_metric(bars, today)
                market[code] = metric
                short_terms[code] = verdict
            except Exception as e:  # 한 종목 실패는 그 종목만 연기
                short_terms[code] = evaluate_short_term(
                    None, error=str(e), today=today)

    def fetch_disclosures(codes: list[str]) -> None:
        missing = [c for c in dict.fromkeys(codes) if c not in disclosures]
        if not missing or disclosure_checker is None:
            return
        fetch_counts["disclosure_batches"] += 1
        fetch_counts["disclosure_codes"] += len(missing)
        try:
            disclosures.update(disclosure_checker(missing))
        except Exception:
            # 공시 확인 실패 종목은 경고 미확인으로 남아 큐에 들지 못한다.
            fetch_counts["disclosure_failures"] += 1

    seed_codes: list[str] = []
    ranking_failed = False
    if client is not None and hasattr(client, "trading_value_ranking"):
        try:
            ranking = client.trading_value_ranking()
            seed_codes = [str(r.get("stock_code") or "").lstrip("A").zfill(6)
                          for r in ranking if r.get("stock_code")]
            fetch_counts["ranking_rows"] = len(seed_codes)
            if not seed_codes:
                ranking_failed = True
                fetch_counts["ranking_failures"] += 1
        except Exception:
            ranking_failed = True
            fetch_counts["ranking_failures"] += 1
    elif client is not None:
        ranking_failed = True

    if client is not None:
        # 유동성 핵심 씨앗 60개와 관심 급증 검증용 순위 종목을 확인한다.
        core_seed = [c for c in seed_codes
                     if c in by_code
                     and by_code[c].get("band") in ("safe", "grey")
                     and c not in excluded][:CORE_SEED_SIZE]
        fetch_bars(core_seed)
        fetch_bars([c for c in seed_codes if c in by_code][:SURGE_WATCH_SIZE])
        fetch_disclosures([
            c for c in core_seed
            if ((_market_metric(market.get(c)) or {}).get(
                "avg_trading_value_20d_krw") or 0)
            >= MIN_AVG_TRADING_VALUE_20D_KRW
            and _short_decision(short_terms, c) == "PASS"
        ])

        # 숨은 진주 DB 풀을 품질 예비 순서로 배치 확인한다.
        safe_rows = [r for r in by_code.values()
                     if r.get("band") == "safe" and r.get("z2") is not None]
        safe_rows.sort(key=lambda r: (-r["z2"], r["stock_code"]))
        gem_top = safe_rows[:int(len(safe_rows) * GEM_TOP_RATIO)]
        gem_pool = [r for r in gem_top
                    if (r.get("operating_profit") or 0) > 0
                    and (r.get("prev_operating_profit") or 0) > 0
                    and r["stock_code"] not in excluded]
        provisional = add_quality_scores([
            dict(r, market=_market_metric(market.get(r["stock_code"])) or {})
            for r in gem_pool
        ])
        eligible = 0
        for start in range(0, len(provisional), MARKET_BATCH_SIZE):
            batch = provisional[start:start + MARKET_BATCH_SIZE]
            fetch_bars([r["stock_code"] for r in batch])
            fetch_disclosures([
                r["stock_code"] for r in batch
                if ((_market_metric(market.get(r["stock_code"])) or {}).get(
                    "avg_trading_value_20d_krw") or 0)
                >= MIN_AVG_TRADING_VALUE_20D_KRW
                and MIN_PRICE_KRW <= ((_market_metric(
                    market.get(r["stock_code"])) or {}).get("price") or 0)
                <= MAX_PRICE_KRW
                and _short_decision(short_terms, r["stock_code"]) == "PASS"
            ])
            queue, _counts = _eligible_queue(
                gem_pool, SOURCE_HIDDEN_GEM, market, disclosures, short_terms)
            eligible = len(queue)
            fetch_counts["hidden_gem_batches"] += 1
            if eligible >= QUEUE_SIZE:
                break

    return {
        "market": market,
        "short_terms": short_terms,
        "disclosures": disclosures,
        "liquidity_seed_codes": seed_codes,
        "liquidity_ranking_failed": ranking_failed,
        "fetch_counts": dict(fetch_counts),
    }


def main() -> None:
    """주문/로그 없이 현재 깔때기 단계별 개수와 대기열만 출력한다."""
    from daily_run import load_env
    from disclosure_check import check_disclosures

    load_env()
    rows = fetch_candidate_rows()
    from ml_brake import fetch_ml_scores
    try:
        ml_scores = fetch_ml_scores()
    except Exception:
        ml_scores = {}
    client = None
    if os.environ.get("KIWOOM_APP_KEY"):
        from kiwoom_client import KiwoomClient
        client = KiwoomClient()
    inputs = collect_candidate_inputs(
        rows, client,
        disclosure_checker=lambda codes: check_disclosures(codes),
        ml_scores=ml_scores)
    result = build_candidates(
        rows, market=inputs["market"], disclosures=inputs["disclosures"],
        short_terms=inputs["short_terms"],
        liquidity_seed_codes=inputs["liquidity_seed_codes"],
        liquidity_ranking_failed=inputs["liquidity_ranking_failed"],
        ml_scores=ml_scores)
    print(json.dumps({
        "stage_counts": result["stage_counts"],
        "fetch_counts": inputs["fetch_counts"],
        "selected": [
            {k: r.get(k) for k in (
                "stock_code", "corp_name", "candidate_source",
                "quality_score", "queue_rank", "band", "z2",
                "ml_percentile", "ml_brake")}
            for r in result["selected"]],
        "skipped": result["skipped"],
        "queues": {
            source: [
                {k: r.get(k) for k in (
                    "stock_code", "corp_name", "quality_score",
                    "queue_rank", "band", "z2",
                    "ml_percentile", "ml_brake", "ml_queue_demoted")}
                for r in queue]
            for source, queue in result["queues"].items()},
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
