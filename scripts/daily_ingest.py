#!/usr/bin/env python3
"""매일 증분 수집.

최근 며칠 공시를 받아 disclosures에 넣고, 사업보고서가 새로 접수된 기업은
재무 주요계정까지 같이 적재한다. 같은 날 두 번 실행해도 중복이 생기지 않는다.

사용법:
    python scripts/daily_ingest.py --dry-run --days 2
    python scripts/daily_ingest.py --days 2
"""

from __future__ import annotations

import argparse
import re
import sys
import time
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from dart_common import (
    ANNUAL_REPORT,
    company_row,
    connect_db,
    dart_key,
    disclosure_row,
    fetch_corp_codes,
    fetch_json,
    financial_rows,
    finish_run,
    start_run,
    upsert_companies,
    upsert_disclosures,
    upsert_financials,
)


def fetch_disclosures(key: str, days: int) -> list[dict]:
    today = date.today()
    rows: list[dict] = []
    page = 1
    while True:
        data = fetch_json(
            "list.json",
            {
                "bgn_de": (today - timedelta(days=days)).strftime("%Y%m%d"),
                "end_de": today.strftime("%Y%m%d"),
                "page_no": str(page),
                "page_count": "100",
            },
            key,
        )
        if data.get("status") != "000":
            print(f"list.json status={data.get('status')} {data.get('message')}")
            break
        rows.extend(data.get("list", []))
        if page >= int(data.get("total_page") or 1):
            break
        page += 1
        time.sleep(0.2)
    return rows


def main() -> int:
    parser = argparse.ArgumentParser(description="OpenDART 매일 증분 수집")
    parser.add_argument("--days", type=int, default=2, help="최근 며칠 공시를 볼지")
    parser.add_argument("--dry-run", action="store_true",
                        help="DB에 넣지 않고 호출과 변환만 확인")
    args = parser.parse_args()

    key = dart_key()
    conn = None if args.dry_run else connect_db()
    if not args.dry_run and conn is None:
        print("DATABASE_URL이 없어 dry-run으로 진행합니다. .env를 확인하세요.")
    run_id = start_run(conn, "daily_ingest", f"최근 {args.days}일 공시")
    fetched = upserted = 0
    try:
        disclosures = fetch_disclosures(key, args.days)
        print(f"공시 {len(disclosures)}건")
        fetched += len(disclosures)

        if conn is not None:
            # 공시에 등장한 기업이 마스터에 없을 수 있어 먼저 채운다.
            master = {row["corp_code"]: row for row in fetch_corp_codes(key)}
            known = [d for d in disclosures if d["corp_code"] in master]
            missing = [d["rcept_no"] for d in disclosures if d["corp_code"] not in master]
            if missing:
                print(f"마스터에 없는 기업 공시 {len(missing)}건 건너뜀: {missing[:5]}")
            companies = [master[d["corp_code"]] for d in known]
            upserted += upsert_companies(conn, [company_row(row) for row in companies])
            upserted += upsert_disclosures(
                conn, [disclosure_row(row) for row in known]
            )
            conn.commit()

        def report_year(row: dict) -> int:
            match = re.search(r"\((\d{4})\.(\d{2})\)", row.get("report_nm") or "")
            if match:
                return int(match.group(1))
            return int(row["rcept_dt"][:4]) - 1

        annual_by_key = {
            (row["corp_code"], report_year(row)): row
            for row in disclosures
            if "사업보고서" in (row.get("report_nm") or "")
            and row.get("stock_code")
        }
        annual = list(annual_by_key.values())
        print(f"사업보고서 공시 {len(annual)}건")
        for row in annual:
            for year in (report_year(row),):
                data = fetch_json(
                    "fnlttSinglAcnt.json",
                    {
                        "corp_code": row["corp_code"],
                        "bsns_year": str(year),
                        "reprt_code": ANNUAL_REPORT,
                    },
                    key,
                )
                if data.get("status") not in ("000", "013"):
                    print(f"  {row.get('corp_name')} status={data.get('status')} "
                          f"{data.get('message')}")
                    continue
                rows = financial_rows(data.get("list", []))
                if rows:
                    fetched += len(rows)
                    if conn is not None:
                        upserted += upsert_financials(conn, rows)
                        conn.commit()
                    print(f"  {row.get('corp_name')} {year} 재무 행 {len(rows)}개")
                    break
            time.sleep(0.2)

        finish_run(conn, run_id, "success", fetched, upserted)
        print(f"완료. fetched={fetched} upserted={upserted}")
        return 0
    except Exception as error:
        finish_run(conn, run_id, "failed", fetched, upserted, str(error))
        raise


if __name__ == "__main__":
    sys.exit(main())
