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
    audit_table_exists,
    load_collection_jsonl,
)
from dart_common import connect_db  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="감사의견 수집 결과 적재")
    parser.add_argument("path", help="수집 jsonl 경로")
    args = parser.parse_args()

    opinions = load_collection_jsonl(args.path)
    counts = collections.Counter(p["opinion_class"] for p in opinions.values())
    print(f"적재 대상 {len(opinions)}건, 분류별 {dict(counts)}")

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

    rows = [
        (corp_code, bsns_year, parsed["opinion_class"],
         parsed["opinion_raw"], parsed["adtor"], parsed["rcept_no"],
         parsed["emphs_matter"])
        for (corp_code, bsns_year), parsed in sorted(opinions.items())
    ]
    with conn.cursor() as cur:
        execute_batch(
            cur,
            """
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
