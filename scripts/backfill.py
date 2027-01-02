#!/usr/bin/env python3
"""과거 데이터 일괄 수집 (백필).

상장사 목록을 받아 기업 마스터를 채우고, 연도별 사업보고서 주요계정을
다중회사 호출로 묶어 적재한다. 같은 명령을 다시 실행해도 중복이 생기지 않는다.

사용법:
    python scripts/backfill.py --dry-run --limit-companies 5 --years 2025
    python scripts/backfill.py --years 2021-2025
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from dart_common import (
    ANNUAL_REPORT,
    company_row,
    connect_db,
    dart_key,
    fetch_corp_codes,
    fetch_json,
    financial_rows,
    finish_run,
    start_run,
    upsert_companies,
    upsert_financials,
)


KST = timezone(timedelta(hours=9))
REPRT_CODES = ("11011", "11012", "11013", "11014")


def parse_years(text: str) -> list[int]:
    text = text.strip()
    if not text:
        raise ValueError("--years가 비었습니다")
    if "-" in text:
        parts = text.split("-")
        if len(parts) != 2 or not all(p.strip().isdecimal() for p in parts):
            raise ValueError(f"--years 형식 오류: {text!r} (예: 2021-2025)")
        start, end = (int(p) for p in parts)
        if not (1990 <= start <= end <= datetime.now(KST).year):
            raise ValueError(f"--years 범위 오류: {text!r}")
        if start > end:
            raise ValueError(f"--years 역순 구간: {text!r}")
        years = list(range(start, end + 1))
    else:
        parts = [p.strip() for p in text.split(",")]
        if not all(p.isdecimal() for p in parts):
            raise ValueError(f"--years 형식 오류: {text!r} (예: 2024,2025)")
        years = [int(p) for p in parts]
    current = datetime.now(KST).year
    if any(y < 1990 or y > current for y in years):
        raise ValueError(f"--years는 1990~{current} 범위여야 합니다: {years}")
    return list(dict.fromkeys(years))


def parse_reprt_codes(text: str) -> list[str]:
    codes = [c.strip() for c in text.split(",") if c.strip()]
    bad = [c for c in codes if c not in REPRT_CODES]
    if not codes or bad:
        raise ValueError(f"--reprt-codes 오류: {text!r} (허용 {REPRT_CODES})")
    return list(dict.fromkeys(codes))


def main() -> int:
    parser = argparse.ArgumentParser(description="OpenDART 백필")
    parser.add_argument("--years", default="2021-2025", help="예: 2021-2025 또는 2025")
    parser.add_argument("--limit-companies", type=int, default=0,
                        help="앞에서 N개 기업만 (0이면 상장사 전체)")
    parser.add_argument("--corp-codes", default="",
                        help="특정 기업만 쉼표로 지정 (예: 00126380)")
    parser.add_argument("--batch-size", type=int, default=100,
                        help="다중회사 호출 1회당 기업 수")
    parser.add_argument("--reprt-codes", default=ANNUAL_REPORT,
                        help="쉼표 구분. 11011 사업, 11012 반기, 11013 1분기, 11014 3분기")
    parser.add_argument("--delay", type=float, default=0.2, help="호출 간 대기(초)")
    parser.add_argument("--dry-run", action="store_true",
                        help="DB에 넣지 않고 호출과 변환만 확인")
    args = parser.parse_args()
    try:
        years = parse_years(args.years)
        reprt_codes = parse_reprt_codes(args.reprt_codes)
        if not 1 <= args.batch_size <= 100:
            raise ValueError("--batch-size는 1~100이어야 합니다")
        if args.limit_companies < 0:
            raise ValueError("--limit-companies는 0 이상이어야 합니다")
        if not math.isfinite(args.delay) or not 0 <= args.delay <= 60:
            raise ValueError("--delay는 0~60초의 유한한 값이어야 합니다")
        wanted = {c.strip() for c in args.corp_codes.split(",") if c.strip()}
        if args.corp_codes.strip() and not wanted:
            raise ValueError("--corp-codes에 유효한 코드가 없습니다")
        if any(len(c) != 8 or not c.isascii() or not c.isdecimal() for c in wanted):
            raise ValueError("--corp-codes는 8자리 숫자여야 합니다")
        if wanted and args.limit_companies:
            raise ValueError("--corp-codes와 --limit-companies는 함께 쓸 수 없습니다")
    except ValueError as error:
        parser.error(str(error))

    key = dart_key()
    conn = None if args.dry_run else connect_db()
    if not args.dry_run and conn is None:
        raise SystemExit("DATABASE_URL이 없습니다. 적재하려면 .env를 확인하고, "
                         "확인만 하려면 --dry-run을 명시하세요.")
    run_id = start_run(conn, "backfill", f"{years} reprt={reprt_codes}")
    fetched = upserted = 0
    failed: list = []
    try:
        companies = [row for row in fetch_corp_codes(key)
                     if row.get("stock_code") and row.get("corp_code")]
        if wanted:
            companies = [row for row in companies if row["corp_code"] in wanted]
            missing = sorted(wanted - {row["corp_code"] for row in companies})
            if missing:
                # 지정한 기업이 상장 목록에 없으면 조용히 0건 success로
                # 끝내지 않는다. 오타·상장폐지를 partial로 남긴다.
                failed.append(["corp_codes_not_listed", missing])
        if not companies:
            raise RuntimeError("대상 상장사가 0개입니다")
        if args.limit_companies:
            companies = companies[: args.limit_companies]
        print(f"상장사 {len(companies)}개")
        fetched += len(companies)
        if conn is not None:
            upserted += upsert_companies(conn, [company_row(row) for row in companies])
            conn.commit()

        codes = [row["corp_code"] for row in companies]
        for reprt_code in reprt_codes:
         for year in years:
                year_rows = 0
                for start in range(0, len(codes), args.batch_size):
                    batch = codes[start : start + args.batch_size]
                    try:
                        data = fetch_json(
                            "fnlttMultiAcnt.json",
                            {
                                "corp_code": ",".join(batch),
                                "bsns_year": str(year),
                                "reprt_code": reprt_code,
                            },
                            key,
                        )
                    except Exception as error:
                        print(f"  {year} 배치 {start} 실패, 건너뜀: {error}")
                        failed.append([reprt_code, year, start, str(error)[:200]])
                        continue
                    if not isinstance(data, dict):
                        failed.append([reprt_code, year, start, "response_not_dict"])
                        continue
                    if data.get("status") == "013":
                        continue  # 해당 배치에 데이터 없음: 정상
                    if data.get("status") != "000":
                        print(f"  {year} 배치 {start} status={data.get('status')} "
                              f"{data.get('message')}")
                        failed.append([reprt_code, year, start, data.get("status")])
                        continue
                    raw_list = data.get("list")
                    if not isinstance(raw_list, list):
                        failed.append([reprt_code, year, start, "list_not_a_list"])
                        continue
                    fin_stats: dict = {}
                    rows = financial_rows(raw_list, fin_stats)
                    if fin_stats:
                        # 깨진 행 격리는 조용한 손실이 아니다.
                        failed.append([reprt_code, year, start, "financial_rows", fin_stats])
                    year_rows += len(rows)
                    fetched += len(rows)
                    if conn is not None and rows:
                        upserted += upsert_financials(conn, rows)
                        conn.commit()
                    time.sleep(args.delay)
                if year_rows == 0 and not wanted and not args.limit_companies:
                    # 전체 상장사에서 한 연도·보고서가 통째로 비면
                    # 제출 전 연도이거나 수집 실패다. success로 닫지 않는다.
                    failed.append([reprt_code, year, "year_empty"])
                print(f"{year} reprt={reprt_code} 재무 행 {year_rows}개")
        finish_run(conn, run_id, "partial" if failed else "success",
                   fetched, upserted,
                   json.dumps(failed)[:4000] if failed else None)
        print(f"완료. fetched={fetched} upserted={upserted}")
        return 2 if failed else 0
    except Exception as error:
        if conn is not None:
            conn.rollback()
        finish_run(conn, run_id, "failed", fetched, upserted, str(error))
        raise


if __name__ == "__main__":
    sys.exit(main())
