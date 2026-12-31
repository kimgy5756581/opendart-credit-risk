#!/usr/bin/env python3
"""오프라인 주가 백테스트: Z'' 신호 CSV와 로컬 가격 캐시만으로 12개월 수익률을 계산한다.

기존 hidden_files/price_backtest.py는 Yahoo 수집과 계산이 한 파일에 섞여 있고
입력·출력 경로와 조회 종료일이 고정돼 있어 저장소에서 재현하기 어려웠다.
이 스크립트는 네트워크를 호출하지 않는다. 가격 수집은 별도 단계이며,
여기서는 이미 받은 캐시(signal_export.csv + price_cache/*.json)만 읽는다.

방법(기존 백테스트와 동일):
- 진입: signal_dt 이후 첫 거래일 종가
- 종료: signal_dt+365일 이후 첫 거래일 종가(당일 포함)
- 가격 중단 시 마지막 종가 사용 + truncated 표시
- 가격 자체가 없는 종목은 priced=0으로 남기고 확보율로 드러낸다(생존편향 주의)
"""

import argparse
import csv
import hashlib
import json
import statistics
from bisect import bisect_left, bisect_right
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

KST = timezone(timedelta(hours=9))


def sha256_file(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def load_series(cache_dir, codes):
    """캐시에서 종목별 (날짜 목록, 종가 목록)과 출처 suffix를 읽는다."""
    cache = Path(cache_dir)
    series, suffixes = {}, Counter()
    for code in codes:
        cf = cache / f"{code}.json"
        if not cf.exists():
            suffixes["missing_file"] += 1
            continue
        data = json.loads(cf.read_text(encoding="utf-8"))
        pairs = data.get("pairs") or []
        if pairs and any(float(v) <= 0 for _, v in pairs):
            # 수정종가가 음수로 깨진 캐시(예: 036630 세종텔레콤 495개 음수)가
            # -100% 미만 수익률을 만들지 않게 통째로 제외하고 드러낸다.
            suffixes["invalid_nonpositive"] += 1
            continue
        suffixes[str(data.get("suffix"))] += 1
        if not pairs:
            continue
        ds = [datetime.fromtimestamp(t, tz=KST).date() for t, _ in pairs]
        vs = [float(v) for _, v in pairs]
        series[code] = (ds, vs)
    return series, suffixes


def evaluate_row(row, series):
    rec = {**row, "priced": 0, "truncated": 0, "ret12": None,
           "maxdd": None, "reach100": None, "entry_dt": None, "exit_dt": None}
    got = series.get(row["stock_code"])
    if not got:
        return rec
    ds, vs = got
    sig = date.fromisoformat(row["signal_dt"])
    i = bisect_right(ds, sig)
    target = sig + timedelta(days=365)
    j = bisect_left(ds, target)
    if i < len(ds) and vs[i] > 0:
        truncated = 0
        if j >= len(ds):
            j = len(ds) - 1
            truncated = 1 if ds[j] < target else 0
        if j >= i:
            entry, window = vs[i], vs[i:j + 1]
            rec.update(priced=1, truncated=truncated,
                       ret12=vs[j] / entry - 1,
                       maxdd=min(window) / entry - 1,
                       reach100=1 if max(window) >= 2 * entry else 0,
                       entry_dt=str(ds[i]), exit_dt=str(ds[j]))
    return rec


def stats_line(group, label):
    n_all = len(group)
    p = [x for x in group if x["priced"]]
    n = len(p)
    if n == 0:
        return f"| {label} | {n_all} | 0 | 0.0% | - | - | - | - | - | - |"
    rets = [x["ret12"] for x in p]
    m50 = sum(1 for x in p if x["ret12"] <= -0.5)
    dd50 = sum(1 for x in p if x["maxdd"] <= -0.5)
    r100 = sum(x["reach100"] for x in p)
    trunc = sum(x["truncated"] for x in p)
    return (f"| {label} | {n_all} | {n} | {n/n_all:.1%} | "
            f"{statistics.median(rets):.1%} | {statistics.mean(rets):.1%} | "
            f"{m50/n:.1%} ({m50}) | {dd50/n:.1%} ({dd50}) | "
            f"{r100/n:.1%} ({r100}) | "
            f"{sum(1 for x in p if x['ret12'] >= 1.0)/n:.1%} | {trunc} |")


HDR = ("| 집단 | 신호 n | 가격확보 n | 확보율 | 12개월 수익률 중앙값 | 평균 | "
       "최종 -50% 이하 | 기간내 낙폭 -50% 이하 | 기간내 +100% 도달 | "
       "최종 +100% 이상 | 가격중단(마지막종가 사용) n |\n"
       "|---|---|---|---|---|---|---|---|---|---|---|")


def run(signals_path, cache_dir, out_rows=None, out_md=None):
    with open(signals_path, encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    codes = sorted({r["stock_code"] for r in rows})
    series, suffixes = load_series(cache_dir, codes)
    out = [evaluate_row(r, series) for r in rows]
    if out_rows:
        with open(out_rows, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=list(out[0].keys()))
            w.writeheader()
            w.writerows(out)
    lines = [
        "# 주가 수익률 백테스트 (Z″ 신호 → 12개월 주가, 오프라인 재현)",
        "",
        f"- 신호 행: {len(rows)} (decile 1 = Z″ 하위 10%), 종목 {len(codes)}개 중 "
        f"가격 확보 {len(series)}개 ({len(series)/len(codes):.1%})",
        f"- 입력 해시: signals sha256={sha256_file(signals_path)}",
        f"- 가격 출처 suffix(종목 수): {dict(sorted(suffixes.items()))}. "
        "KS/KQ는 Yahoo 수정종가, FDR은 FinanceDataReader 종가로 배당 조정 기준이 다를 수 있다.",
        "- 진입: signal_dt 이후 첫 거래일 종가. 종료: signal_dt+365일 이후 첫 거래일 종가.",
        "- 가격 중단 시 마지막 종가로 계산하고 truncated로 표시한다. 가격 없는 종목은 "
        "제외되며 상장폐지 종목이 빠지는 생존편향이 있어 실제 손실은 표보다 클 수 있다.",
        "",
        "## 집단별", "", HDR,
        stats_line(out, "전체"),
        stats_line([x for x in out if x["decile"] == "1"], "decile 1 (Z″ 하위 10%)"),
        stats_line([x for x in out if x["decile"] != "1"], "decile 2-10"),
        "", "## decile별", "", HDR,
    ]
    lines += [stats_line([x for x in out if x["decile"] == str(d)], f"decile {d}")
              for d in range(1, 11)]
    d1 = [x for x in out if x["decile"] == "1"]
    lines += ["", "## 참고: decile 1 내부 이벤트 유무", "", HDR,
              stats_line([x for x in d1 if x["y"] == "1"], "decile1 & 이벤트 발생"),
              stats_line([x for x in d1 if x["y"] == "0"], "decile1 & 이벤트 없음"),
              "", "## 한계",
              "- 같은 기업이 여러 해 반복 등장하므로 행 단위 통계이며 독립 표본이 아니다.",
              "- 거래비용·슬리피지·거래정지 중 매도 불가는 반영하지 않았다.", ""]
    text = "\n".join(lines)
    if out_md:
        Path(out_md).write_text(text, encoding="utf-8")
    return out, text


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--signals", required=True, help="signal_export.csv 경로")
    ap.add_argument("--cache", required=True, help="가격 캐시 폴더")
    ap.add_argument("--out-rows", default=None)
    ap.add_argument("--out-md", default=None)
    args = ap.parse_args()
    _, text = run(args.signals, args.cache, args.out_rows, args.out_md)
    print(text)


if __name__ == "__main__":
    main()
