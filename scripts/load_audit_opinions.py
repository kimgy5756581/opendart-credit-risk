#!/usr/bin/env python3
"""감사의견 전수 수집 jsonl을 audit_opinions 테이블에 적재한다.

수집 자체는 일회성 전수 작업(기업 3,011개 x 2021~2025년)이라
수집기는 저장소에 두지 않고, 결과 파일 적재만 재현 가능하게 남긴다.
이후 새 사업보고서의 감사의견은 daily_ingest.py가 매일 받아 넣는다.

사용법:
    python scripts/load_audit_opinions.py _aux/20261230/audit_opinions.jsonl
"""

from __future__ import annotations

import argparse
import collections
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from audit_opinions import (  # noqa: E402
    BLOCK_CLASSES,
    audit_table_exists,
    is_clean_label,
    load_collection_jsonl_with_stats,
)
from dart_common import connect_db  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="감사의견 수집 결과 적재")
    parser.add_argument("path", help="수집 jsonl 경로")
    parser.add_argument(
        "--allow-downgrade", action="store_true",
        help="기존 차단 의견(의견거절·부적정)을 비차단으로 덮는 것을 허용")
    args = parser.parse_args()

    try:
        opinions, stats = load_collection_jsonl_with_stats(args.path)
    except (OSError, ValueError) as exc:
        print(f"수집 파일 읽기 실패: {exc}")
        return 1
    counts = collections.Counter(p["opinion_class"] for p in opinions.values())
    print(f"적재 대상 {len(opinions)}건, 분류별 {dict(counts)}, 통계 {stats}")
    if not opinions:
        # 빈 파일 적재 성공으로 끝나면 수집 실패를 놓친다.
        print("적재 대상이 0건이라 중단합니다. 수집 파일을 확인하세요.")
        return 1

    conn = connect_db()
    if conn is None:
        print("DATABASE_URL이 없습니다. .env를 확인하세요.")
        return 1
    if not audit_table_exists(conn):
        print("audit_opinions 테이블이 없습니다. "
              "먼저 python scripts/apply_migration.py 를 실행하세요.")
        conn.close()
        return 1
    # 한 건씩 넣으면 원격 DB 왕복이 1만 번 넘어 중간에 끊길 수 있다.
    # execute_batch로 묶어 넣고 한 번에 커밋한다.
    from psycopg2.extras import execute_batch

    # 잘린 수집 파일을 다시 넣으면 기존 차단 의견이 적정/판정 불가로
    # 덮여 차단 신호가 사라질 수 있다. 강등은 명시 허용 때만 한다.
    with conn.cursor() as cur:
        cur.execute(
            "SELECT corp_code, bsns_year, opinion_class "
            "FROM audit_opinions WHERE opinion_class = ANY(%s)",
            (list(BLOCK_CLASSES),))
        existing_block = {(str(r[0]).strip(), int(r[1])): r[2]
                          for r in cur.fetchall()}
    downgrades = [
        (key, existing_block[key], parsed["opinion_class"])
        for key, parsed in sorted(opinions.items())
        if key in existing_block
        and parsed["opinion_class"] not in BLOCK_CLASSES]
    if downgrades and not args.allow_downgrade:
        print(f"기존 차단 의견 {len(downgrades)}건이 비차단으로 "
              f"덮이려 합니다. 예: {downgrades[:5]}")
        print("의도한 교체면 --allow-downgrade를 붙여 다시 실행하세요.")
        conn.close()
        return 1
    if downgrades:
        print(f"--allow-downgrade: 차단 의견 강등 {len(downgrades)}건 허용")
    suspects = [
        (key, (parsed["opinion_raw"] or "")[:60])
        for key, parsed in sorted(opinions.items())
        if parsed["opinion_class"] == "other"
        or (parsed["opinion_class"] == "clean"
            and not is_clean_label(parsed["opinion_raw"]))]
    print(f"확인 필요 {len(suspects)}건 (서술형 적정·판정 불가). "
          f"예: {suspects[:10]}")
    if suspects:
        suspects_path = f"{args.path}.suspects.txt"
        with open(suspects_path, "w", encoding="utf-8") as handle:
            for key, raw in suspects:
                handle.write(f"{key[0]}\t{key[1]}\t{raw}\n")
        print(f"확인 필요 전체 목록: {suspects_path}")

    rows = [
        (corp_code, bsns_year, parsed["opinion_class"],
         parsed["opinion_raw"], parsed["adtor"], parsed["rcept_no"],
         parsed["emphs_matter"])
        for (corp_code, bsns_year), parsed in sorted(opinions.items())
    ]
    # --allow-downgrade는 사람이 강등 목록을 보고 승인한 경우라
    # SQL 가드를 끈다. 없으면 가드가 차단 의견을 보존한다.
    guard = ("""WHERE NOT (audit_opinions.opinion_class IN
                           ('disclaimer', 'adverse')
                       AND EXCLUDED.opinion_class = 'other')"""
             if args.allow_downgrade else """
            WHERE NOT (audit_opinions.opinion_class IN
                           ('disclaimer', 'adverse')
                       AND ((EXCLUDED.opinion_class NOT IN
                                 ('disclaimer', 'adverse')
                             AND (EXCLUDED.opinion_class = 'other'
                                  OR EXCLUDED.rcept_no IS NULL
                                  OR audit_opinions.rcept_no IS NULL
                                  OR EXCLUDED.rcept_no
                                     <= audit_opinions.rcept_no))
                            OR (EXCLUDED.opinion_class IN
                                    ('disclaimer', 'adverse')
                                AND (EXCLUDED.rcept_no IS NULL
                                     OR (audit_opinions.rcept_no
                                             IS NOT NULL
                                         AND EXCLUDED.rcept_no
                                             < audit_opinions
                                                 .rcept_no)))))
    """)
    with conn.cursor() as cur:
        execute_batch(
            cur,
            f"""
            INSERT INTO audit_opinions
                (corp_code, bsns_year, opinion_class, opinion_raw,
                 adtor, rcept_no, emphs_matter)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (corp_code, bsns_year) DO UPDATE SET
                opinion_class = EXCLUDED.opinion_class,
                opinion_raw = EXCLUDED.opinion_raw,
                adtor = EXCLUDED.adtor,
                rcept_no = EXCLUDED.rcept_no,
                emphs_matter = EXCLUDED.emphs_matter,
                collected_at = now()
            {guard}
            """,
            rows,
            page_size=500,
        )
    conn.commit()
    with conn.cursor() as cur:
        cur.execute(
            "SELECT opinion_class, COUNT(*) FROM audit_opinions "
            "GROUP BY opinion_class ORDER BY opinion_class")
        print("DB 분류별 건수:", cur.fetchall())
        cur.execute("SELECT COUNT(*) FROM audit_opinions")
        print("DB 전체 건수:", cur.fetchone()[0])
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
