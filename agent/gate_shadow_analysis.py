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

판정 기준(사전 고정, 운영 중 바꾸지 않는다):
- 조합이 실주문 조합과 실제로 갈린 계획 항목이 20건 미만이면
  결론을 내지 않는다(관측 부족으로 보고).
- 비교 지표는 5거래일 포트폴리오 수익률(미진입=0 포함 평균)과
  진입 종목 중 -5% 이하 손실 비율이다. 실주문 조합보다 두
  지표가 모두 나쁘지 않고 하나가 뚜렷이 나은 조합만 교체
  후보로 올린다. 교체는 자동이 아니라 사람이 결정한다.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import statistics
from collections import defaultdict

from summary import LOG_DIR, dedupe_records, load_logs

HORIZONS = (1, 5, 20)
MIN_DIVERGED_ITEMS = 20


def replay(records: list[dict]) -> dict:
    """계획 항목별 조합 진입 복원.

    반환: {(date, code, tranche): {combo_key: {entered, run_at,
    price, down_pct, up_pct, is_live}}}
    같은 항목의 관측은 run_at 시간순으로 보고, 조합별 첫
    EXECUTE가 진입이다. 그 뒤 관측은 그 조합에 대해 무시한다.
    """
    items: dict[tuple, list[dict]] = defaultdict(list)
    for r in dedupe_records(records):
        if r.get("record_type") != "execution":
            continue
        if not (r.get("gate_shadow") or {}).get("combos"):
            continue
        # 과거 로그 소급 필터: planned<=0 기록은 표본이 아니다.
        planned_amt = r.get("planned_amount_krw")
        if isinstance(planned_amt, (int, float)) and planned_amt <= 0:
            continue
        key = (r.get("date"), r.get("stock_code"), r.get("tranche"))
        items[key].append(r)
    result: dict[tuple, dict] = {}
    for key, observations in items.items():
        observations.sort(key=lambda r: str(r.get("run_at") or ""))
        combos: dict[str, dict] = {}
        for r in observations:
            for c in r["gate_shadow"]["combos"]:
                ckey = f"{c['down_pct']:+g}/{c['up_pct']:+g}"
                entry = combos.setdefault(ckey, {
                    "down_pct": c["down_pct"], "up_pct": c["up_pct"],
                    "is_live": bool(c.get("is_live")),
                    "entered": False, "run_at": None, "price": None})
                if not entry["entered"] and c["action"] == "EXECUTE":
                    entry.update(entered=True, run_at=r.get("run_at"),
                                 price=r.get("current_price"))
        result[key] = combos
    return result


def load_prices(path: str) -> dict[str, list[tuple[str, float]]]:
    """CSV(date,stock_code,close) -> 종목별 날짜순 종가 목록."""
    series: dict[str, list[tuple[str, float]]] = defaultdict(list)
    with open(path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            try:
                close = float(row["close"])
            except (KeyError, TypeError, ValueError):
                continue
            if close > 0:
                series[str(row["stock_code"])].append(
                    (str(row["date"])[:10], close))
    for rows in series.values():
        rows.sort()
    return dict(series)


def forward_return(series: list[tuple[str, float]], entry_date: str,
                   entry_price, horizon: int):
    """진입일 이후 horizon번째 거래일 종가 대비 수익률(%)."""
    if not entry_price:
        return None
    future = [close for d, close in series if d > entry_date]
    if len(future) < horizon:
        return None
    return 100.0 * (future[horizon - 1] / float(entry_price) - 1)


def analyze(records: list[dict], prices: dict | None = None) -> dict:
    replayed = replay(records)
    combo_keys: list[str] = []
    for combos in replayed.values():
        for k in combos:
            if k not in combo_keys:
                combo_keys.append(k)
    combo_keys.sort(key=lambda k: (
        next(c["down_pct"] for c in next(iter(replayed.values())).values()
             if f"{c['down_pct']:+g}/{c['up_pct']:+g}" == k),
        next(c["up_pct"] for c in next(iter(replayed.values())).values()
             if f"{c['down_pct']:+g}/{c['up_pct']:+g}" == k))) \
        if replayed else None

    # 실주문 조합과 진입 여부/시점이 갈린 항목 수
    diverged = 0
    for combos in replayed.values():
        live = next((c for c in combos.values() if c["is_live"]), None)
        if live is None:
            continue
        if any(c["entered"] != live["entered"]
               or c["run_at"] != live["run_at"]
               for c in combos.values()):
            diverged += 1

    rows = []
    for ckey in combo_keys:
        entries = [combos[ckey] for combos in replayed.values()
                   if ckey in combos]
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
        }
        if prices:
            for horizon in HORIZONS:
                portfolio, entered_only = [], []
                for (date, code, _tranche), combos in replayed.items():
                    e = combos.get(ckey)
                    if e is None:
                        continue
                    if not e["entered"]:
                        portfolio.append(0.0)  # 현금 보유
                        continue
                    ret = forward_return(prices.get(code) or [], date,
                                         e["price"], horizon)
                    if ret is None:
                        continue  # 아직 만기 전: 분모에서 제외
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
        rows.append(row)
    return {
        "items": len(replayed),
        "diverged_items": diverged,
        "min_diverged_items": MIN_DIVERGED_ITEMS,
        "conclusion_ready": diverged >= MIN_DIVERGED_ITEMS,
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
          f"{result['diverged_items']}건 "
          f"(결론 기준 {result['min_diverged_items']}건: "
          f"{'충족' if result['conclusion_ready'] else '미달, 관측 부족'})")
    for row in result["combos"]:
        line = (f"  {row['combo']}%{' (실주문)' if row['is_live'] else ''}: "
                f"진입 {row['entered']}/{row['items']} "
                f"({row['entry_rate_pct']}%)")
        if prices:
            line += (f", 5일 포트폴리오 {row.get('portfolio_5d_pct')}% "
                     f"(n={row.get('n_5d')}), 진입 중앙값 "
                     f"{row.get('entered_median_5d_pct')}%, "
                     f"-5% 이하 {row.get('loss_le_-5_5d_pct')}%")
        print(line)


if __name__ == "__main__":
    main()
