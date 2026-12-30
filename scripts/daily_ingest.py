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
import json
import re
import sys
import time
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from audit_opinions import (  # noqa: E402
    audit_table_exists,
    parse_audit_rows,
    upsert_audit_opinion,
)
from dart_common import (  # noqa: E402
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


def fetch_disclosures(key: str, days: int) -> tuple[list[dict], str | None]:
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
        if data.get("status") == "013":
            break
        if data.get("status") != "000":
            print(f"list.json status={data.get('status')} {data.get('message')}")
            return rows, data.get("status")
        rows.extend(data.get("list", []))
        if page >= int(data.get("total_page") or 1):
            break
        page += 1
        time.sleep(0.2)
    return rows, None


def refresh_credit_events(conn) -> None:
    """새 공시를 credit_events에 반영한다.

    매일 수집이 disclosures만 넣고 credit_events를 다시 만들지
    않으면 새 severity 공시가 경고/매도 판단에 영영 안 들어간다.
    호출자는 같은 트랜잭션에서 commit해야 한다. 재생성 도중
    실패하면 DELETE까지 롤백돼 옛 이벤트가 남는다.
    """
    with conn.cursor() as cur:
        cur.execute("CALL rebuild_credit_events()")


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
        disclosures, list_error = fetch_disclosures(key, args.days)
        failed: list = []
        if list_error:
            failed.append(["list", list_error])
        print(f"공시 {len(disclosures)}건")
        fetched += len(disclosures)

        known = disclosures
        if conn is not None:
            # 공시에 등장한 기업이 마스터에 없을 수 있어 먼저 채운다.
            master = {row["corp_code"]: row for row in fetch_corp_codes(key)}
            known = [d for d in disclosures if d["corp_code"] in master]
            missing = [d["rcept_no"] for d in disclosures if d["corp_code"] not in master]
            if missing:
                print(f"마스터에 없는 기업 공시 {len(missing)}건 건너뜀: {missing[:5]}")
                failed.append(["missing_master", len(missing), missing[:20]])
            companies = [master[d["corp_code"]] for d in known]
            upserted += upsert_companies(conn, [company_row(row) for row in companies])
            upserted += upsert_disclosures(
                conn, [disclosure_row(row) for row in known]
            )
            refresh_credit_events(conn)
            conn.commit()

        annual_re = re.compile(r"^(?:\[[^\]]+\])*\s*사업보고서\s*\((\d{4})\.(\d{2})\)")
        source = known if conn is not None else disclosures
        annual_by_key = {}
        for row in source:
            match = annual_re.match(row.get("report_nm") or "")
            if match and row.get("stock_code"):
                annual_by_key[(row["corp_code"], int(match.group(1)))] = row
        annual = list(annual_by_key.values())
        print(f"사업보고서 공시 {len(annual)}건")
        # 감사의견 차단 신호: 새 사업보고서가 온 기업은 그 사업연도
        # 감사의견도 같이 받아 audit_opinions에 넣는다. 라벨이 아니라
        # score_companies의 critical 판정에 쓰인다.
        has_audit_table = conn is not None and audit_table_exists(conn)
        if annual and conn is not None and not has_audit_table:
            failed.append(["audit_opinions_table_missing", len(annual)])
        for (corp_code, year), row in annual_by_key.items():
            audit_data = fetch_json(
                "accnutAdtorNmNdAdtOpinion.json",
                {
                    "corp_code": corp_code,
                    "bsns_year": str(year),
                    "reprt_code": ANNUAL_REPORT,
                },
                key,
            )
            if audit_data.get("status") == "000":
                parsed = parse_audit_rows(audit_data.get("list", []))
                if parsed is not None:
                    fetched += 1
                    if has_audit_table:
                        upsert_audit_opinion(conn, corp_code, year, parsed)
                        conn.commit()
                        upserted += 1
                    print(f"  {row.get('corp_name')} {year} 감사의견 "
                          f"{parsed['opinion_class']}")
            elif audit_data.get("status") != "013":
                failed.append([corp_code, year, "audit",
                               audit_data.get("status")])
            time.sleep(0.2)
            for year in (year,):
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
                    failed.append([corp_code, year, data.get("status")])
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
