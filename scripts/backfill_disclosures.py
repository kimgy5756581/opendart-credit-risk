#!/usr/bin/env python3
"""공시 이력 백필.

2021-01-01부터 오늘까지 3개월 단위로 나눠 정기공시(A), 주요사항보고(B),
거래소공시(I)를 받아 disclosures에 적재한다. corp_code 없이 조회하면
검색 기간이 3개월로 제한되기 때문이다.

이미 success로 끝난 구간은 collection_runs.target 기록을 보고 건너뛴다.
중간에 끊겨도 다시 실행하면 남은 구간만 이어서 받는다.

사용법:
    python scripts/backfill_disclosures.py --dry-run --from 2026-10-01
    python scripts/backfill_disclosures.py
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from dart_common import (
    company_row,
    connect_db,
    dart_key,
    disclosure_row,
    fetch_corp_codes,
    fetch_json,
    finish_run,
    start_run,
    upsert_companies,
    upsert_disclosures,
)

TYPES = ("A", "B", "I")


def windows(start: date, end: date):
    current = start
    while current <= end:
        window_end = min(current + timedelta(days=89), end)
        yield current, window_end
        current = window_end + timedelta(days=1)


def fetch_window(key: str, start: date, end: date, pblntf_ty: str):
    rows: list[dict] = []
    page = 1
    while True:
        data = fetch_json(
            "list.json",
            {
                "bgn_de": start.strftime("%Y%m%d"),
                "end_de": end.strftime("%Y%m%d"),
                "pblntf_ty": pblntf_ty,
                "page_no": str(page),
                "page_count": "100",
            },
            key,
        )
        status = data.get("status")
        if status == "013":
            return rows, None
        if status != "000":
            return rows, status
        rows.extend(data.get("list", []))
        if page >= int(data.get("total_page") or 1):
            return rows, None
        page += 1
        time.sleep(0.1)


def done_targets(conn) -> set[str]:
    if conn is None:
        return set()
    with conn.cursor() as cursor:
        cursor.execute(
            "SELECT target FROM collection_runs "
            "WHERE job_type = 'backfill_disclosures' AND status = 'success'"
        )
        return {row[0] for row in cursor.fetchall()}


def main() -> int:
    parser = argparse.ArgumentParser(description="공시 백필")
    parser.add_argument("--from", dest="start", default="2021-01-01")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    start = date.fromisoformat(args.start)
    today = date.today()

    key = dart_key()
    conn = None if args.dry_run else connect_db()
    if not args.dry_run and conn is None:
        print("DATABASE_URL이 없어 dry-run으로 진행합니다.")
    master = {row["corp_code"]: row for row in fetch_corp_codes(key)}
    done = done_targets(conn)
    total_fetched = total_upserted = 0

    for window_start, window_end in windows(start, today):
        for pblntf_ty in TYPES:
            target = f"disclosures:{window_start:%Y%m%d}-{window_end:%Y%m%d}:{pblntf_ty}"
            if target in done:
                continue
            run_id = start_run(conn, "backfill_disclosures", target)
            rows, error = fetch_window(key, window_start, window_end, pblntf_ty)
            known = [d for d in rows if d["corp_code"] in master]
            missing = sorted({d["corp_code"] for d in rows if d["corp_code"] not in master})
            upserted = 0
            if conn is not None and known:
                upserted += upsert_companies(
                    conn, [company_row(master[d["corp_code"]]) for d in known]
                )
                upserted += upsert_disclosures(
                    conn, [disclosure_row(d) for d in known]
                )
                conn.commit()
            failed = []
            if error:
                failed.append(["list", error])
            if missing:
                failed.append(["missing_master", len(missing), missing[:20]])
            finish_run(
                conn,
                run_id,
                "partial" if failed else "success",
                len(rows),
                upserted,
                json.dumps(failed)[:4000] if failed else None,
            )
            total_fetched += len(rows)
            total_upserted += upserted
            print(
                f"{target} 공시 {len(rows)}건 적재 {upserted} "
                f"{'partial ' + str(failed)[:80] if failed else 'success'}",
                flush=True,
            )
            time.sleep(0.1)
    print(f"완료. fetched={total_fetched} upserted={total_upserted}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
