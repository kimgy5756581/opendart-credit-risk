"""게이트 그림자 실험 재생 분석: -5%/+7% 임계값 검증용.

장중 실행 기록(record_type="execution")의 gate_shadow에는 같은
시세로 9개 조합(-3/-5/-7% × +5/+7/+10%)이 각각 실행/대기/취소
중 무엇을 했을지가 남는다. 이 스크립트는 계획 항목(날짜+종목+
차수)마다 하루치 관측을 시간순으로 재생해 조합별 첫 진입
시점·가격을 복원한다. 진입하지 못한 조합은 현금(수익률 0)으로
둔다. 게이트의 이득(급락/급등 구간 진입 회피)과 비용(진입
포기·지연)을 같은 잣대로 보기 위해서다.

--prices CSV(date,stock_code,close)를 주면 진입가 대비 이후
1/5/20거래일 종가 수익률을 계산한다. 거래일은 CSV에 있는
날짜 순서로 센다. 가격 파일이 없으면 진입 통계만 낸다.

표본 정의: 유효한 아침 계획 금액으로 한 주 이상 매수 가능한
정규 운영 관측에서 각 조합의 대기·진입·종료를 독립적으로
재생한다. 장중 계좌 현금 경쟁은 반영하지 않는다. is_live는
실제 체결 여부가 아니라 실주문에 쓰는 임계값 조합을 뜻한다.
dry_run=False가 명시되지 않은 옛 기록은 표본에서 제외한다
(일부만 제외하면 실주문 판정 기준 비대칭이 생긴다).

판정 기준(사전 고정, 운영 중 바꾸지 않는다):
- 조합이 실주문 조합과 실제로 갈린 계획 항목이 20건 미만이면
  결론을 내지 않는다(관측 부족으로 보고).
- 비교 지표는 5거래일 포트폴리오 수익률(미진입=0 포함 평균)과
  진입 종목 중 -5% 이하 손실 비율이다. 실주문 조합보다 두
  지표가 모두 나쁘지 않고 하나가 뚜렷이 나은 조합만 교체
  후보로 올린다. 교체는 자동이 아니라 사람이 결정한다.

E3 개정(2026-12-30, 클로드·챗지피티 실제 파일 상담): 기존
갈림 20건 기준은 observation_ready(관측 충족)로 유지하고,
conclusion_ready는 5거래일 만기된 갈린 항목 20건으로 강화한다
(결론을 늦출 수만 있는 방향). 만기는 종목별 행 개수가 아니라
가격 CSV 전체 날짜 합집합(시장 거래일 달력)으로 세며, 미진입
0%도 만기 후에만 분모에 넣는다. 시장은 지났는데 해당 종목
종가만 없으면 stalled(거래정지·폐지 추정)로 제외하되 따로
세어 보고한다. 마지막 가격 강제 만기는 쓰지 않는다.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import os
import statistics
from datetime import date as _date, timedelta as _timedelta
from collections import defaultdict

from summary import (LOG_DIR, dedupe_records, gate_shadow_eligible,
                     load_logs)

HORIZONS = (1, 5, 20)
MIN_DIVERGED_ITEMS = 20
# 실험 사양 고정 (execution_window.GATE_SHADOW_*와 동일해야 한다.
# 조합을 바꾸면 게이트 그림자 버전을 올리고 여기도 함께 바꾼다.)
EXPECTED_COMBOS = frozenset(
    f"{down:+g}/{up:+g}"
    for down in (-3.0, -5.0, -7.0) for up in (5.0, 7.0, 10.0))
LIVE_COMBO = "-5/+7"


def _affordable(record: dict) -> bool:
    """계획 금액으로 한 주 이상 살 수 있는 관측인지 여부.

    현금 상한(장중 잔액·주문 순서)은 표본 조건이 아니다.
    조합마다 현금 경로가 달라 실주문 조합의 현금 부족으로
    표본을 고르면 비교가 비대칭이 된다. 기준은 아침 계획에
    확정된 planned 금액이다.
    """
    planned = record.get("planned_amount_krw")
    try:
        price = int(record.get("current_price"))
    except (TypeError, ValueError, OverflowError):
        return False
    return (price > 0 and isinstance(planned, (int, float))
            and price <= planned)


def _observation_complete(record: dict) -> bool:
    combos = (record.get("gate_shadow") or {}).get("combos") or []
    keys = []
    live = []
    for c in combos:
        try:
            key = f"{c['down_pct']:+g}/{c['up_pct']:+g}"
        except (KeyError, TypeError, ValueError):
            return False
        keys.append(key)
        if c.get("is_live"):
            live.append(key)
        if c.get("action") not in ("EXECUTE", "WAIT", "SKIP"):
            return False
    return (len(keys) == len(set(keys))
            and set(keys) == EXPECTED_COMBOS
            and live == [LIVE_COMBO])


def replay(records: list[dict]) -> dict:
    return _replay_with_excluded(records)[0]


def _replay_with_excluded(records: list[dict]):
    """계획 항목별 조합 진입 복원.

    반환은 (재생 결과, 불완전 관측으로 제외된 항목 수).

    반환: {(date, code, tranche): {combo_key: {entered, run_at,
    price, down_pct, up_pct, is_live}}}
    같은 항목의 관측은 run_at 시간순으로 본다. 조합별로 첫
    EXECUTE(한 주를 살 수 있는 관측)가 진입이고, SKIP은 그
    조합의 그날 종결이다. planned보다 비싼 관측에서 EXECUTE한
    조합도 금액 부족(amount_below_price)으로 종결돼 이후
    가격 하락에 되살아나지 않는다. 기다리던(WAIT) 조합은
    이후 관측에서 진입할 수 있다. 하루 종일 한 주도 살 수
    없었던 항목은 표본에서 뺀다(분모 오염 방지).
    """
    items: dict[tuple, list[dict]] = defaultdict(list)
    for r in dedupe_records(records):
        if r.get("record_type") != "execution":
            continue
        # 과거 로그 소급 필터: 주문 경계 밖·dry-run 기록은
        # 표본이 아니다(summary.gate_shadow_eligible와 동일).
        if not gate_shadow_eligible(r):
            continue
        # gate_shadow 키 자체가 없으면 의도적 미기록으로 건너뛴다.
        # 키가 있는데 combos가 비었거나 없으면 손상된 관측이라
        # 항목에 넣어 완전성 검사에서 제외시킨다.
        if "gate_shadow" not in r:
            continue
        key = (r.get("date"), r.get("stock_code"), r.get("tranche"))
        items[key].append(r)
    result: dict[tuple, dict] = {}
    excluded_incomplete = 0
    for key, observations in items.items():
        # 관측 하나라도 조합이 누락·중복이거나 실주문 조합이
        # 다르면 진입·종결 복원이 틀어지므로 항목 전체 제외.
        if not all(_observation_complete(r) for r in observations):
            excluded_incomplete += 1
            continue
        if not any(_affordable(r) for r in observations):
            continue
        observations.sort(key=lambda r: str(r.get("run_at") or ""))
        combos: dict[str, dict] = {}
        closed: set[str] = set()
        for r in observations:
            for c in r["gate_shadow"]["combos"]:
                ckey = f"{c['down_pct']:+g}/{c['up_pct']:+g}"
                entry = combos.setdefault(ckey, {
                    "down_pct": c["down_pct"], "up_pct": c["up_pct"],
                    "is_live": bool(c.get("is_live")),
                    "entered": False, "run_at": None, "price": None})
                if ckey in closed:
                    continue
                if c["action"] == "SKIP":
                    closed.add(ckey)
                elif c["action"] == "EXECUTE":
                    closed.add(ckey)
                    if _affordable(r):
                        entry.update(entered=True,
                                     run_at=r.get("run_at"),
                                     price=r.get("current_price"))
        result[key] = combos
    return result, excluded_incomplete


def _normalize_date(value) -> str | None:
    """날짜를 ISO(YYYY-MM-DD)로 정규화한다. 형식이 틀리면 None.

    '20261231' 같은 형식을 그대로 문자열 비교하면 '-'보다
    숫자가 커서 당일 종가가 미래로 잡히는 사고가 난다.
    """
    text = str(value or "").strip()[:10]
    if len(text) == 8 and text.isdigit():
        text = f"{text[:4]}-{text[4:6]}-{text[6:]}"
    try:
        return _date.fromisoformat(text).isoformat()
    except ValueError:
        return None


def _clean_series(rows) -> dict[str, float]:
    """(날짜, 종가) 목록 -> {ISO 날짜: 종가}. 중복·비정상 정리.

    같은 날짜·같은 종가는 하나로 합치고, 같은 날짜에 다른
    종가가 있으면 데이터 오류로 ValueError를 낸다. 비유한·
    0 이하 종가와 날짜 형식 오류 행은 버린다.
    """
    cleaned: dict[str, float] = {}
    for raw_date, raw_close in rows or []:
        day = _normalize_date(raw_date)
        try:
            close = float(raw_close)
        except (TypeError, ValueError, OverflowError):
            continue
        if day is None or not math.isfinite(close) or close <= 0:
            continue
        if day in cleaned and cleaned[day] != close:
            raise ValueError(
                f"같은 날짜에 다른 종가: {day} {cleaned[day]} vs {close}")
        cleaned[day] = close
    return cleaned


def load_prices(path: str) -> dict[str, list[tuple[str, float]]]:
    """CSV(date,stock_code,close) -> 종목별 날짜순 종가 목록."""
    raw: dict[str, list[tuple[str, float]]] = defaultdict(list)
    with open(path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            try:
                close = float(row["close"])
            except (KeyError, TypeError, ValueError):
                continue
            raw[str(row["stock_code"]).strip()].append(
                (str(row["date"]), close))
    return {code: sorted(_clean_series(rows).items())
            for code, rows in raw.items()}


def _classify_maturity(code, item_date, horizon, cleaned, calendar):
    """항목 단위 만기 판정. 조합과 무관하게 항목당 한 번만 한다.

    반환 (상태, 평가 종가): immature(시장이 horizon거래일
    미경과) / no_prices(종목 시계열 없음) / stalled(시장
    horizon거래일째 종가 없음=정지·폐지 추정) / mature.
    """
    day = _normalize_date(item_date)
    if day is None:
        return "no_prices", None
    series = cleaned.get(code)
    if not series:
        return "no_prices", None
    if day not in set(calendar):
        # 진입일이 달력에 없으면 CSV가 진입일 직후 구간을
        # 덮는지 알 수 없다(최근 가격만 받은 경우 등).
        return "uncovered", None
    after = [d for d in calendar if d > day]
    if len(after) < horizon:
        return "immature", None
    close = series.get(after[horizon - 1])
    if close is None:
        return "stalled", None
    return "mature", close


def forward_return(series: list[tuple[str, float]], entry_date: str,
                   entry_price, horizon: int):
    """진입일 이후 horizon번째 거래일 종가 대비 수익률(%).

    종목 시계열 기준의 보조 함수다. analyze의 만기·평가 종가는
    시장 달력(_classify_maturity)을 쓴다.
    """
    try:
        price = float(entry_price)
    except (TypeError, ValueError, OverflowError):
        return None
    day = _normalize_date(entry_date)
    if day is None or not math.isfinite(price) or price <= 0:
        return None
    cleaned = _clean_series(series)
    future = [cleaned[d] for d in sorted(cleaned) if d > day]
    if len(future) < horizon:
        return None
    return 100.0 * (future[horizon - 1] / price - 1)


def _valid_entry_price(value) -> bool:
    try:
        price = float(value)
    except (TypeError, ValueError, OverflowError):
        return False
    return math.isfinite(price) and price > 0


def analyze(records: list[dict], prices: dict | None = None) -> dict:
    replayed_all, excluded_incomplete = _replay_with_excluded(records)
    # 조합 완전성: 기대 조합 집합(전체 합집합)을 다 갖추고
    # 실주문 조합이 정확히 하나이며 진입가가 유효한 항목만
    # 공통 비교 표본으로 쓴다. 누락 조합을 미진입으로 간주하면
    # 분모가 다시 갈린다.
    expected = EXPECTED_COMBOS
    replayed = {}
    for key, combos in replayed_all.items():
        live_keys = {k for k, c in combos.items() if c["is_live"]}
        bad_price = any(c["entered"] and not _valid_entry_price(c["price"])
                        for c in combos.values())
        if set(combos) != expected or live_keys != {LIVE_COMBO} or bad_price:
            excluded_incomplete += 1
            continue
        replayed[key] = combos

    combo_keys = sorted(expected, key=lambda k: (
        float(k.split("/")[0]), float(k.split("/")[1]))) if replayed else []

    def diverged_vs_live(combos, ckey=None):
        live = next(c for c in combos.values() if c["is_live"])
        targets = ([combos[ckey]] if ckey else
                   [c for c in combos.values() if not c["is_live"]])
        return any(c["entered"] != live["entered"]
                   or c["run_at"] != live["run_at"] for c in targets)

    diverged = sum(1 for combos in replayed.values()
                   if diverged_vs_live(combos))

    # 항목·horizon 단위 공통 만기 판정 (E3). prices=None은
    # 가격 분석 미요청, prices={}는 요청했으나 유효 가격 없음.
    maturity: dict[tuple, tuple[str, float | None]] = {}
    maturity_counts: dict[int, dict[str, int]] = {}
    if prices is not None:
        cleaned = {str(code).strip(): _clean_series(rows)
                   for code, rows in prices.items()}
        calendar = sorted({d for series in cleaned.values()
                           for d in series})
        weekend = [d for d in calendar
                   if _date.fromisoformat(d).weekday() >= 5]
        if weekend:
            raise ValueError(f"주말 날짜 행이 달력을 오염시킨다: {weekend[:5]}")
        # 달력 내부 구멍: 진입일 직후 구간이 통째로 비면 h번째
        # 거래일이 엉뚱한 날로 밀린다. 평일 5일 누락까지는 긴
        # 연휴로 허용한다.
        for prev, nxt in zip(calendar, calendar[1:]):
            a = _date.fromisoformat(prev)
            b = _date.fromisoformat(nxt)
            missing = sum(1 for k in range(1, (b - a).days)
                          if (a + _timedelta(days=k)).weekday() < 5)
            if missing > 5:
                raise ValueError(
                    f"달력 구멍: {prev}->{nxt} 평일 {missing}일 누락")
        for horizon in HORIZONS:
            counts = {"mature": 0, "immature": 0, "no_prices": 0,
                      "stalled": 0, "uncovered": 0}
            for (date, code, _tranche) in replayed:
                status, close = _classify_maturity(
                    code, date, horizon, cleaned, calendar)
                maturity[(date, code, _tranche, horizon)] = (status, close)
                counts[status] += 1
            maturity_counts[horizon] = counts

    def is_mature(key, horizon):
        return maturity.get((*key, horizon), (None, None))[0] == "mature"

    diverged_mature_5d = None
    stalled_diverged_5d = None
    if prices is not None:
        diverged_mature_5d = sum(
            1 for key, combos in replayed.items()
            if is_mature(key, 5) and diverged_vs_live(combos))
        stalled_diverged_5d = sum(
            1 for key, combos in replayed.items()
            if maturity.get((*key, 5), (None,))[0] == "stalled"
            and diverged_vs_live(combos))

    rows = []
    for ckey in combo_keys:
        entries = [combos[ckey] for combos in replayed.values()]
        entered = [e for e in entries if e["entered"]]
        row = {
            "combo": ckey,
            "down_pct": entries[0]["down_pct"] if entries else None,
            "up_pct": entries[0]["up_pct"] if entries else None,
            "is_live": bool(entries and entries[0]["is_live"]),
            "items": len(entries),
            "entered": len(entered),
            "entry_rate_pct": round(100 * len(entered) / len(entries), 1)
                              if entries else None,
            "diverged_vs_live": sum(
                1 for combos in replayed.values()
                if diverged_vs_live(combos, ckey)),
            "diverged_mature_5d_vs_live": (
                sum(1 for key, combos in replayed.items()
                    if is_mature(key, 5)
                    and diverged_vs_live(combos, ckey))
                if prices is not None else None),
        }
        # 결론 기준은 조합별이다(실주문 조합 자체는 None).
        row["conclusion_ready"] = (
            None if row["is_live"] else bool(
                prices is not None
                and row["diverged_mature_5d_vs_live"] is not None
                and row["diverged_mature_5d_vs_live"]
                >= MIN_DIVERGED_ITEMS))
        if prices is not None:
            for horizon in HORIZONS:
                portfolio, entered_only = [], []
                for key, combos in replayed.items():
                    status, close = maturity[(*key, horizon)]
                    if status != "mature":
                        continue  # 진입·미진입 모두 같은 분모
                    e = combos[ckey]
                    if not e["entered"]:
                        portfolio.append(0.0)  # 현금 보유, 만기 후에만
                        continue
                    ret = 100.0 * (close / float(e["price"]) - 1)
                    portfolio.append(ret)
                    entered_only.append(ret)
                row[f"portfolio_{horizon}d_pct"] = (
                    round(statistics.mean(portfolio), 3)
                    if portfolio else None)
                row[f"entered_median_{horizon}d_pct"] = (
                    round(statistics.median(entered_only), 3)
                    if entered_only else None)
                row[f"loss_le_-5_{horizon}d_pct"] = (
                    round(100 * sum(1 for x in entered_only if x <= -5)
                          / len(entered_only), 1)
                    if entered_only else None)
                row[f"n_{horizon}d"] = len(portfolio)
                row[f"n_entered_{horizon}d"] = len(entered_only)
        rows.append(row)
    return {
        "items": len(replayed),
        "excluded_incomplete_items": excluded_incomplete,
        "diverged_items": diverged,
        "min_diverged_items": MIN_DIVERGED_ITEMS,
        "observation_ready": diverged >= MIN_DIVERGED_ITEMS,
        "diverged_mature_5d": diverged_mature_5d,
        "stalled_diverged_5d": stalled_diverged_5d,
        "maturity_counts": {f"{h}d": maturity_counts[h]
                            for h in HORIZONS} if prices is not None
                           else None,
        # E3 강화: 결론은 조합별 5일 만기 갈림 20건 기준.
        # 상단 값은 ready인 조합이 하나라도 있는지를 뜻한다.
        "conclusion_ready": any(r["conclusion_ready"] for r in rows),
        "combos": rows,
    }


def main() -> None:
    ap = argparse.ArgumentParser(
        description="게이트 그림자 실험 재생 분석(기록 전용)")
    ap.add_argument("--log-dir", default=LOG_DIR)
    ap.add_argument("--prices", default=None,
                    help="종가 CSV(date,stock_code,close)")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    prices = load_prices(args.prices) if args.prices else None
    result = analyze(load_logs(args.log_dir), prices)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    print(f"계획 항목 {result['items']}건, 조합이 갈린 항목 "
          f"{result['diverged_items']}건, 5일 만기 갈림 "
          f"{result['diverged_mature_5d']}건 "
          f"(결론 기준 만기 {result['min_diverged_items']}건: "
          f"{'충족' if result['conclusion_ready'] else '미달, 관측 부족'})")
    print(f"  불완전 관측 제외 항목 {result['excluded_incomplete_items']}건")
    if result["maturity_counts"]:
        print(f"  5일 만기 상태: {result['maturity_counts']['5d']}, "
              f"정지 추정 갈림 {result['stalled_diverged_5d']}건"
              f"{' (정지 항목 검토 필요)' if result['stalled_diverged_5d'] else ''}")
    for row in result["combos"]:
        line = (f"  {row['combo']}%{' (실주문)' if row['is_live'] else ''}: "
                f"진입 {row['entered']}/{row['items']} "
                f"({row['entry_rate_pct']}%)")
        if prices is not None:
            line += (f", 5일 포트폴리오 {row.get('portfolio_5d_pct')}% "
                     f"(n={row.get('n_5d')}), 진입 중앙값 "
                     f"{row.get('entered_median_5d_pct')}%, "
                     f"-5% 이하 {row.get('loss_le_-5_5d_pct')}%")
        print(line)


if __name__ == "__main__":
    main()
