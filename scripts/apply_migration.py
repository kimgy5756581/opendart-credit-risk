#!/usr/bin/env python3
"""migrations/*.sql을 순서대로 DATABASE_URL 데이터베이스에 적용한다.

사용법:
    python scripts/apply_migration.py
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from dart_common import ROOT, connect_db


def main() -> int:
    conn = connect_db()
    if conn is None:
        print("DATABASE_URL이 없습니다. .env를 확인하세요.")
        return 1
    with conn.cursor() as cursor:
        for migration in sorted((ROOT / "migrations").glob("*.sql")):
            print("적용:", migration.name)
            cursor.execute(migration.read_text(encoding="utf-8"))
        cursor.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'public' ORDER BY table_name"
        )
        tables = [row[0] for row in cursor.fetchall()]
    conn.commit()
    conn.close()
    print("적용 완료. public 테이블:", ", ".join(tables))
    return 0


if __name__ == "__main__":
    sys.exit(main())
