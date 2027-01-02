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
from datetime import date, datetime, timedelta, timezone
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
KST = timezone(timedelta(hours=9))
MAX_PAGES = 10000  # 90일 구간에서 이 이상이면 응답이 깨진 것


def windows(start: date, end: date):
    current = start
    while current <= end:
        window_end = min(current + timedelta(days=89), end)
        yield current, window_end
        current = window_end + timedelta(days=1)


def fetch_window(key: str, start: date, end: date, pblntf_ty: str):
    rows: list[dict] = []
    page = 1
    first_total: int | None = None
    first_count: int | None = None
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
        if not isinstance(data, dict):
            return rows, "response_not_dict"
        status = data.get("status")
        if status == "013":
            # 첫 페이지의 무자료만 정상이다. 중간 013은 뒷페이지 유실이다.
            if page != 1:
                return rows, "013_mid_page"
            if data.get("list") or data.get("total_count"):
                return rows, "013_with_data"
            return rows, None
        if status != "000":
            # status 누락(None)은 정상 완료와 같은 값이라 안 된다.
            return rows, f"bad_status:{status!r}"
        raw_list = data.get("list")
        if not isinstance(raw_list, list):
            return rows, "list_not_a_list"
        if not raw_list:
            # total_page가 더 있다고 해도 빈 페이지 뒤는 신뢰할 수 없다.
            return rows, "empty_page"
        rows.extend(raw_list)
        raw_total = data.get("total_page")
        if isinstance(raw_total, bool) or not (
                isinstance(raw_total, int)
                or (isinstance(raw_total, str) and raw_total.isascii()
                    and raw_total.isdecimal())):
            return rows, "bad_total_page"
        total_page = int(raw_total)
        if total_page < 1 or total_page > MAX_PAGES:
            return rows, "bad_total_page"
        if first_total is None:
            first_total = total_page
        elif total_page != first_total:
            return rows, "total_page_changed"
        # 실측 응답(step1_samples/list_sample.json)에 page_no·
        # total_count가 있다. 요청 페이지와 전체 건수를 대조하지
        # 않으면 엉뚱한 페이지 반복이 success로 닫힌다.
        if isinstance(data.get("page_no"), bool) or data.get("page_no") != page:
            return rows, "page_no_mismatch"
        total_count = data.get("total_count")
        if isinstance(total_count, bool) or not isinstance(total_count, int) \
                or total_count < 0:
            return rows, "bad_total_count"
        if first_count is None:
            first_count = total_count
        elif total_count != first_count:
            return rows, "total_count_changed"
        # page_count=100으로 요청하므로 total_page는
        # ceil(total_count/100)이어야 한다(실측 샘플: 8548건,
        # page_count 5, total_page 1710=ceil(8548/5)).
        if total_page != -(-total_count // 100):
            return rows, "total_page_count_inconsistent"
        if len(raw_list) > 100 or (page < total_page and len(raw_list) != 100):
            return rows, "page_size_inconsistent"
        if page >= total_page:
            if len(rows) != total_count:
                return rows, "total_count_mismatch"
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
    try:
        start = date.fromisoformat(args.start)
    except ValueError:
        parser.error(f"--from 날짜 형식 오류: {args.start!r} (예: 2021-01-01)")
    # 수집 창의 '오늘'은 한국 날짜다. UTC 러너의 date.today()는
    # 06:00 KST에 전날이라 그날 공시가 창 밖에 남는다.
    today = datetime.now(KST).date()
    if start > today:
        parser.error(f"--from이 오늘({today})보다 미래입니다: {start}")
    if start < date(1990, 1, 1):
        parser.error(f"--from이 너무 과거입니다: {start}")

    key = dart_key()
    conn = None if args.dry_run else connect_db()
    if not args.dry_run and conn is None:
        raise SystemExit("DATABASE_URL이 없습니다. 적재하려면 .env를 확인하고, "
                         "확인만 하려면 --dry-run을 명시하세요.")
    master = {row["corp_code"]: row for row in fetch_corp_codes(key)}
    done = done_targets(conn)
    total_fetched = total_upserted = 0
    any_partial = False

    for window_start, window_end in windows(start, today):
        for pblntf_ty in TYPES:
            target = f"disclosures:{window_start:%Y%m%d}-{window_end:%Y%m%d}:{pblntf_ty}"
            if window_end >= today:
                # 오늘 포함 창을 success로 닫으면 그날 나머지 공시가
                # 영구 누락된다. 열린 창으로 남겨 재실행 대상에 둔다.
                target += ":open"
            if target in done and not target.endswith(":open"):
                continue
            run_id = start_run(conn, "backfill_disclosures", target)
            rows: list[dict] = []
            upserted = 0
            failed = []
            try:
                rows, error = fetch_window(key, window_start, window_end, pblntf_ty)
                valid = [d for d in rows if isinstance(d, dict)
                         and isinstance(d.get("corp_code"), str)
                         and len(d["corp_code"]) == 8
                         and d["corp_code"].isascii()
                         and d["corp_code"].isdecimal()
                         and isinstance(d.get("rcept_no"), str)
                         and len(d["rcept_no"]) == 14
                         and d["rcept_no"].isascii()
                         and d["rcept_no"].isdecimal()]
                if len(valid) != len(rows):
                    failed.append(["malformed_rows", len(rows) - len(valid)])
                seen: set = set()
                dup = 0
                for d in valid:
                    if d["rcept_no"] in seen:
                        dup += 1
                    seen.add(d["rcept_no"])
                if dup:
                    # 페이지가 겹치면 빠진 공시가 있을 수 있어 success로
                    # 닫지 않는다(재실행 대상에 남긴다).
                    failed.append(["duplicate_rcept_no", dup])
                known = [d for d in valid if d["corp_code"] in master]
                missing = sorted({d["corp_code"] for d in valid
                                  if d["corp_code"] not in master})
                # dry-run에서도 변환까지 검사한다(적재 성공을 보증하지
                # 못하는 dry-run success 방지).
                converted = [disclosure_row(d) for d in known]
                if conn is not None and known:
                    companies = {d["corp_code"]:
                                 company_row(master[d["corp_code"]])
                                 for d in known}
                    upserted += upsert_companies(conn, list(companies.values()))
                    upserted += upsert_disclosures(conn, converted)
                    conn.commit()
                if error:
                    failed.append(["list", error])
                if missing:
                    failed.append(["missing_master", len(missing), missing[:20]])
            except Exception as error:
                # 깨진 행·적재 실패 한 건이 run을 running으로 남긴 채
                # 전체 백필을 죽이면 안 된다. partial로 닫고 다음 구간으로.
                if conn is not None:
                    conn.rollback()
                upserted = 0  # 롤백된 적재 수를 기록에 남기지 않는다
                failed.append(["exception", type(error).__name__, str(error)[:200]])
            finish_run(
                conn,
                run_id,
                "partial" if failed else "success",
                len(rows),
                upserted,
                json.dumps(failed)[:4000] if failed else None,
            )
            any_partial = any_partial or bool(failed)
            total_fetched += len(rows)
            total_upserted += upserted
            print(
                f"{target} 공시 {len(rows)}건 적재 {upserted} "
                f"{'partial ' + str(failed)[:80] if failed else 'success'}",
                flush=True,
            )
            time.sleep(0.1)
    print(f"완료. fetched={total_fetched} upserted={total_upserted}")
    return 2 if any_partial else 0


if __name__ == "__main__":
    sys.exit(main())
