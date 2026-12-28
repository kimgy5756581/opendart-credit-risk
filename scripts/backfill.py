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
import sys
import time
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


def parse_years(text: str) -> list[int]:
    if "-" in text:
        start, end = text.split("-", 1)
        return list(range(int(start), int(end) + 1))
    return [int(part) for part in text.split(",") if part.strip()]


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
    years = parse_years(args.years)

    key = dart_key()
    conn = None if args.dry_run else connect_db()
    if not args.dry_run and conn is None:
        print("DATABASE_URL이 없어 dry-run으로 진행합니다. .env를 확인하세요.")
    run_id = start_run(conn, "backfill", f"{years} 사업보고서")
    fetched = upserted = 0
    failed: list = []
    try:
        companies = [row for row in fetch_corp_codes(key) if row.get("stock_code")]
        if args.corp_codes:
            wanted = {code.strip() for code in args.corp_codes.split(",") if code.strip()}
            companies = [row for row in companies if row["corp_code"] in wanted]
        if args.limit_companies:
            companies = companies[: args.limit_companies]
        print(f"상장사 {len(companies)}개")
        fetched += len(companies)
        if conn is not None:
            upserted += upsert_companies(conn, [company_row(row) for row in companies])
            conn.commit()

        codes = [row["corp_code"] for row in companies]
        for reprt_code in [c.strip() for c in args.reprt_codes.split(',') if c.strip()]:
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
                        failed.append([year, start, str(error)[:200]])
                        continue
                    if data.get("status") == "013":
                        continue  # 해당 배치에 데이터 없음: 정상
                    if data.get("status") != "000":
                        print(f"  {year} 배치 {start} status={data.get('status')} "
                              f"{data.get('message')}")
                        failed.append([year, start, data.get("status")])
                        continue
                    rows = financial_rows(data.get("list", []))
                    year_rows += len(rows)
                    fetched += len(rows)
                    if conn is not None and rows:
                        upserted += upsert_financials(conn, rows)
                        conn.commit()
                    time.sleep(args.delay)
                print(f"{year} reprt={reprt_code} 재무 행 {year_rows}개")
        finish_run(conn, run_id, "partial" if failed else "success",
                   fetched, upserted,
                   json.dumps(failed)[:4000] if failed else None)
        print(f"완료. fetched={fetched} upserted={upserted}")
        return 0
    except Exception as error:
        finish_run(conn, run_id, "failed", fetched, upserted, str(error))
        raise


if __name__ == "__main__":
    sys.exit(main())
