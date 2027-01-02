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

경계 가드(2027-01-01 backtest 감사):
- 진입 거래일이 신호 뒤 MAX_ENTRY_LAG_DAYS를 넘으면(장기 거래정지·
  상장 전 신호 등) 12개월 수익률이 아니므로 priced=0으로 빼고
  price_note에 남긴다. 창 종료 뒤에야 가격이 시작하는 종목이
  ret12=0%로 priced 처리되던 구멍을 막는다.
- 종료 거래일이 목표일보다 MAX_EXIT_LAG_DAYS 넘게 늦으면 목표일
  이전 마지막 종가를 쓰고 truncated=1로 표시한다(가격 중단과 동일).
- 창 안에 진입 종가 하나뿐이면(single_price_window) 관측이 아니라
  ret12=0인 가짜 수익률이 되므로 priced=0으로 빼고 사유를 남긴다.
  짧더라도 종가가 둘 이상 관측된 창은 truncated로 유지한다.
- 깨진 캐시(비유한·비양수 종가, 역순 날짜, 값이 다른 중복 날짜,
  깨진 JSON)는 종목 단위로 제외하고 출처 suffix 집계에 사유를
  드러낸다. 같은 날짜·같은 값 중복은 중복 제거로 처리한다.
- 신호 행(decile·y·signal_dt·stock_code·중복)은 계산 전에 검증해
  이상하면 실행을 중단한다. 조용히 집단에 섞이는 쪽이 더 위험하다.
"""

import argparse
import csv
import hashlib
import json
import math
import re
import statistics
from bisect import bisect_left, bisect_right
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

KST = timezone(timedelta(hours=9))
# 정상 거래일 간격은 연휴를 끼어도 대략 10일 안이다. 동결 표본
# (signal_export.csv 8,992행) 진입·종료 지연 p99는 3일/2일이라
# 14일을 넘는 지연은 거래정지·상장 전후 같은 비정상 구간으로 본다.
MAX_ENTRY_LAG_DAYS = 14
MAX_EXIT_LAG_DAYS = 14
REQUIRED_COLUMNS = ("corp_code", "stock_code", "bsns_year", "signal_dt",
                    "y", "decile")
_CODE_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z_-]*$")


def sha256_file(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _parse_pairs(pairs):
    """pairs를 검증해 (날짜 목록, 종가 목록) 또는 제외 사유 문자열을 돌려준다."""
    if not isinstance(pairs, list):
        return "invalid_shape"
    if not pairs:
        return "empty_pairs"
    ds, vs = [], []
    for pair in pairs:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            return "invalid_shape"
        t, v = pair
        if isinstance(t, bool) or isinstance(v, bool):
            return "invalid_shape"
        if not isinstance(t, (int, float)) or not isinstance(v, (int, float)):
            return "invalid_shape"
        if not math.isfinite(t) or not math.isfinite(v):
            # NaN/Infinity 종가는 보고서에 nan%/inf%를 찍는다.
            return "invalid_nonfinite"
        if v <= 0:
            # 수정종가가 음수로 깨진 캐시(예: 036630 세종텔레콤 495개 음수)가
            # -100% 미만 수익률을 만들지 않게 통째로 제외하고 드러낸다.
            return "invalid_nonpositive"
        try:
            d = datetime.fromtimestamp(t, tz=KST).date()
        except (OverflowError, OSError, ValueError):
            return "invalid_timestamp"
        if not 1990 <= d.year <= 2100:
            return "invalid_timestamp"
        ds.append(d)
        vs.append(float(v))
    # 역순 날짜는 bisect 전제를 깨서 entry>exit인 창을 만든다.
    # 같은 날짜·같은 값 중복은 정보가 같으므로 중복 제거로 처리하고,
    # 같은 날짜에 다른 값이 있으면 어느 종가인지 정할 수 없어 제외한다.
    dedup_ds, dedup_vs = [], []
    for d, v in zip(ds, vs):
        if dedup_ds and d < dedup_ds[-1]:
            return "invalid_order"
        if dedup_ds and d == dedup_ds[-1]:
            if v != dedup_vs[-1]:
                return "invalid_order"
            continue
        dedup_ds.append(d)
        dedup_vs.append(v)
    return dedup_ds, dedup_vs


def load_series(cache_dir, codes):
    """캐시에서 종목별 (날짜 목록, 종가 목록)과 출처 suffix를 읽는다.

    깨진 캐시는 전체 실행을 죽이지 않고 종목 단위로 제외하되,
    사유를 suffix 집계에 남겨 보고서에서 드러나게 한다.
    """
    cache = Path(cache_dir)
    series, suffixes = {}, Counter()
    for code in codes:
        if not isinstance(code, str) or not _CODE_RE.match(code):
            # "../outside" 같은 코드가 캐시 폴더 밖 파일을 읽지 않게 막는다.
            suffixes["invalid_code"] += 1
            continue
        cf = cache / f"{code}.json"
        if not cf.exists():
            suffixes["missing_file"] += 1
            continue
        try:
            data = json.loads(cf.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            suffixes["invalid_json"] += 1
            continue
        if not isinstance(data, dict):
            suffixes["invalid_shape"] += 1
            continue
        parsed = _parse_pairs(data.get("pairs"))
        if isinstance(parsed, str):
            suffixes[parsed] += 1
            continue
        suffixes[str(data.get("suffix"))] += 1
        series[code] = parsed
    return series, suffixes


def evaluate_row(row, series):
    rec = {**row, "priced": 0, "truncated": 0, "ret12": None,
           "maxdd": None, "reach100": None, "entry_dt": None, "exit_dt": None,
           "price_note": ""}
    # 신호일이 깨진 행은 캐시 유무와 무관하게 드러나야 한다.
    sig = date.fromisoformat(row["signal_dt"])
    got = series.get(row["stock_code"])
    if not got:
        rec["price_note"] = "no_series"
        return rec
    ds, vs = got
    i = bisect_right(ds, sig)
    target = sig + timedelta(days=365)
    if i >= len(ds):
        rec["price_note"] = "no_entry"
        return rec
    if (ds[i] - sig).days > MAX_ENTRY_LAG_DAYS:
        # 진입이 너무 늦으면 12개월 창이 아니다. 창 종료 뒤에야
        # 가격이 시작하면 entry=exit로 ret12=0%가 되던 구멍 포함.
        rec["price_note"] = "entry_lag_too_long"
        return rec
    if not math.isfinite(vs[i]) or vs[i] <= 0:
        rec["price_note"] = "invalid_entry_price"
        return rec
    j = bisect_left(ds, target)
    truncated = 0
    if j >= len(ds):
        j = len(ds) - 1
        truncated = 1 if ds[j] < target else 0
    elif (ds[j] - target).days > MAX_EXIT_LAG_DAYS:
        # 목표일 뒤 거래 재개가 너무 늦으면 목표일 이전 마지막
        # 종가로 계산하고 가격 중단으로 표시한다. 진입 지연 가드
        # 덕분에 ds[i] < target이라 j-1 >= i가 보장된다.
        j -= 1
        truncated = 1
    if j == i:
        # 진입 종가 하나뿐인 창은 수익률 관측이 아니라 ret12=0인
        # 가짜 숫자다. 짧더라도 종가가 둘 이상인 truncated 창과
        # 구분해 제외하고 사유를 남긴다.
        rec["price_note"] = "single_price_window"
        return rec
    entry, window = vs[i], vs[i:j + 1]
    if not all(math.isfinite(v) and v > 0 for v in window):
        rec["price_note"] = "invalid_window_price"
        return rec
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
    for x in p:
        if not (math.isfinite(x["ret12"]) and math.isfinite(x["maxdd"])
                and x["reach100"] in (0, 1) and x["truncated"] in (0, 1)):
            raise ValueError(f"priced 행에 비유한/이상 값이 있습니다: {x!r}")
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


def _validate_signals(rows, fieldnames):
    """신호 행이 집단 분류 전제를 지키는지 계산 전에 검증한다."""
    missing = [c for c in REQUIRED_COLUMNS if c not in (fieldnames or [])]
    if missing:
        raise ValueError(f"신호 CSV에 필수 열이 없습니다: {missing}")
    if not rows:
        raise ValueError("신호 행이 없습니다. 빈 입력으로 보고서를 만들지 않습니다.")
    seen = set()
    for idx, r in enumerate(rows, start=2):  # CSV 1행은 헤더
        if None in r or any(r[c] is None or str(r[c]).strip() == ""
                            for c in REQUIRED_COLUMNS):
            raise ValueError(f"신호 CSV {idx}행에 빈/초과 필드가 있습니다: {r!r}")
        if r["decile"] not in {str(d) for d in range(1, 11)}:
            raise ValueError(f"신호 CSV {idx}행 decile 이상: {r['decile']!r}")
        if r["y"] not in ("0", "1"):
            raise ValueError(f"신호 CSV {idx}행 y 이상: {r['y']!r}")
        if not _CODE_RE.match(r["stock_code"]):
            raise ValueError(f"신호 CSV {idx}행 stock_code 이상: {r['stock_code']!r}")
        try:
            date.fromisoformat(r["signal_dt"])
        except ValueError:
            raise ValueError(
                f"신호 CSV {idx}행 signal_dt 이상: {r['signal_dt']!r}") from None
        key = (r["corp_code"], r["bsns_year"])
        if key in seen:
            raise ValueError(f"신호 CSV {idx}행 중복 (corp_code, bsns_year): {key}")
        seen.add(key)


def run(signals_path, cache_dir, out_rows=None, out_md=None):
    signals_resolved = Path(signals_path).resolve()
    for out_path in (out_rows, out_md):
        if out_path and Path(out_path).resolve() == signals_resolved:
            raise ValueError("출력 경로가 입력 신호 CSV와 같아 원본을 덮습니다.")
    if out_rows and out_md and Path(out_rows).resolve() == Path(out_md).resolve():
        raise ValueError("--out-rows와 --out-md 경로가 같습니다.")
    with open(signals_path, encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        rows = list(reader)
        fieldnames = reader.fieldnames
    _validate_signals(rows, fieldnames)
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
        f"- 진입 거래일이 신호 뒤 {MAX_ENTRY_LAG_DAYS}일을 넘으면 12개월 창이 아니라 "
        "제외하고, 종료 거래일이 목표일보다 "
        f"{MAX_EXIT_LAG_DAYS}일 넘게 늦으면 목표일 이전 마지막 종가(truncated)로 계산한다. "
        "창 안에 진입 종가 하나뿐인 행(single_price_window)도 제외한다. "
        # 제외가 decile 1에 몰리면 생존편향 방향이 달라지므로 집단을 나눠 공개한다.
        f"가격 미확보 사유(행 수): decile1 "
        f"{dict(sorted(Counter(x['price_note'] for x in out if not x['priced'] and x['decile'] == '1').items()))}, "
        f"decile2-10 "
        f"{dict(sorted(Counter(x['price_note'] for x in out if not x['priced'] and x['decile'] != '1').items()))}",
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
