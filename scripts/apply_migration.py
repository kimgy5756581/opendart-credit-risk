#!/usr/bin/env python3
"""migrations/*.sql을 순서대로 DATABASE_URL 데이터베이스에 적용한다.

사용법:
    python scripts/apply_migration.py

전 파일을 한 트랜잭션으로 적용하도록 구성한다. 실행 실패 시
롤백을 시도하고 종료 코드 1로 끝난다. 트랜잭션 경계가 바뀐
것이 감지되거나 커밋 결과가 불명하면 DB 상태를 따로 확인한다. 파일 목록이 비었거나 이름 형식이 어긋나면
DB에 닿기 전에 중단한다(조용한 성공으로 채점이 옛 스키마로
진행되는 것을 막는다).
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from dart_common import ROOT, connect_db

# 3자리 번호_이름.sql만 허용한다. 문자열 정렬이라 1000_x.sql이나
# 18.sql은 순서가 어긋나고, 번호 없는 파일은 어디에 끼는지 모른다.
NAME_RE = re.compile(r"^([0-9]{3})_[a-z0-9_]+\.sql$")
# 파일 안에 트랜잭션 종료가 있으면 한 트랜잭션 전제가 깨져
# 앞 파일만 적용된 채 남을 수 있다. 주석·문자열·달러 인용(plpgsql
# 본문)을 걷어낸 뒤 문장 단위로 나눠, 문장이 COMMIT/ROLLBACK/
# ABORT/END로 시작하면 거부한다. 완전한 SQL 파서는 아니므로
# 보조 검사다(신규 파일 편입 전 파서 검사는 별도 과제).
TX_END_RE = re.compile(
    r"^(commit|rollback|abort|end|savepoint|release|prepare)\b",
    re.IGNORECASE)
DOLLAR_OPEN_RE = re.compile(r"\$[A-Za-z_][A-Za-z0-9_]*\$|\$\$")


def executable_sql(sql: str) -> str:
    """주석·문자열·달러 인용을 걷어낸 검사 전용 사본."""
    out = []
    i = 0
    while i < len(sql):
        if sql.startswith("--", i):
            end = sql.find("\n", i)
            i = len(sql) if end < 0 else end
        elif sql.startswith("/*", i):
            depth = 1
            i += 2
            while i < len(sql) and depth:
                if sql.startswith("/*", i):
                    depth += 1
                    i += 2
                elif sql.startswith("*/", i):
                    depth -= 1
                    i += 2
                else:
                    i += 1
            out.append(" ")
        elif sql[i] in "'\"":
            quote = sql[i]
            # E'...'는 백슬래시 이스케이프를 쓴다.
            escape = quote == "'" and out and out[-1] in "eE" and (
                len(out) < 2 or not (out[-2].isalnum() or out[-2] == "_"))
            i += 1
            while i < len(sql):
                if escape and sql[i] == "\\":
                    i += 2
                    continue
                if sql[i] == quote:
                    if sql.startswith(quote * 2, i):
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            out.append(quote * 2)
        elif (sql[i] == "$"
              and not (out and (out[-1][-1:].isalnum() or out[-1][-1:] == "_"))
              and (match := DOLLAR_OPEN_RE.match(sql, i))):
            tag = match.group(0)
            end = sql.find(tag, match.end())
            i = len(sql) if end < 0 else end + len(tag)
            out.append(" ")
        else:
            out.append(sql[i])
            i += 1
    return "".join(out)


LOCK_KEY = "opendart_apply_migration"


class MigrationError(RuntimeError):
    pass


def collect_migrations(migrations_dir: Path) -> list[tuple[str, str]]:
    """(파일명, SQL) 목록을 번호 순으로 돌려준다. 어긋나면 예외."""
    if not migrations_dir.is_dir():
        raise MigrationError(f"마이그레이션 폴더가 없습니다: {migrations_dir}")
    files = sorted(
        path for path in migrations_dir.iterdir()
        if path.suffix.lower() == ".sql")
    if not files:
        raise MigrationError(f"마이그레이션 파일이 없습니다: {migrations_dir}")
    seen: dict[str, str] = {}
    collected = []
    for path in files:
        if path.is_symlink() or not path.is_file():
            raise MigrationError(
                f"일반 SQL 파일만 허용합니다: {path.name}")
        match = NAME_RE.match(path.name)
        if not match:
            raise MigrationError(
                f"파일명 형식이 어긋납니다(3자리 번호_이름.sql): {path.name}")
        number = match.group(1)
        if number in seen:
            raise MigrationError(
                f"같은 번호의 파일이 둘입니다: {seen[number]}, {path.name}")
        seen[number] = path.name
        try:
            sql = path.read_text(encoding="utf-8-sig")
        except UnicodeDecodeError as error:
            raise MigrationError(
                f"UTF-8이 아닌 파일입니다: {path.name}") from error
        if "\x00" in sql:
            raise MigrationError(f"NUL 문자가 들어 있습니다: {path.name}")
        body = executable_sql(sql)
        if not body.strip(" \t\r\n;"):
            raise MigrationError(f"빈 마이그레이션 파일입니다: {path.name}")
        for statement in body.split(";"):
            words = statement.split()
            if not words or not TX_END_RE.match(words[0]):
                continue
            raise MigrationError(
                f"트랜잭션 종료 문장이 들어 있습니다: {path.name}")
        collected.append((path.name, sql))
    return collected


def apply_migrations(conn, migrations: list[tuple[str, str]]) -> list[str]:
    """전 파일을 한 트랜잭션으로 적용하고 public 테이블 목록을 돌려준다.

    실패하면 롤백하고 예외를 다시 던진다. 연결 닫기는 호출자 몫이다.
    """
    if getattr(conn, "autocommit", False):
        raise MigrationError(
            "마이그레이션은 autocommit=False 연결이 필요합니다.")
    try:
        with conn.cursor() as cursor:
            # 잠금 대기가 채점을 무기한 늦추지 않게 상한을 둔다.
            cursor.execute("SET LOCAL lock_timeout = '15s'")
            # 수동 실행과 매일 워크플로가 겹쳐 DDL이 섞이지 않게
            # 트랜잭션 단위 잠금을 잡는다. 커밋/롤백 때 풀린다.
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s))", (LOCK_KEY,))
            cursor.execute("SELECT txid_current()")
            txid = cursor.fetchone()[0]
            for name, sql in migrations:
                print("적용:", name)
                cursor.execute(sql)
                # 정적 검사가 놓친 종료 문장의 사후 감지: 트랜잭션
                # 번호가 바뀌었으면 앞부분은 이미 커밋된 상태다.
                cursor.execute("SELECT txid_current()")
                if cursor.fetchone()[0] != txid:
                    raise MigrationError(
                        f"{name} 실행 중 트랜잭션이 끝났습니다. "
                        "그 앞까지는 이미 커밋됐을 수 있습니다(DB 확인 필요).")
            cursor.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = 'public' ORDER BY table_name"
            )
            tables = [row[0] for row in cursor.fetchall()]
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception as rollback_error:  # noqa: BLE001
            print("롤백 실패:", rollback_error, file=sys.stderr)
        raise
    return tables


def main() -> int:
    try:
        migrations = collect_migrations(ROOT / "migrations")
    except (MigrationError, OSError, UnicodeDecodeError) as error:
        print("마이그레이션 목록 확인 실패:", error)
        return 1
    conn = connect_db()
    if conn is None:
        print("DATABASE_URL이 없습니다. .env를 확인하세요.")
        return 1
    try:
        tables = apply_migrations(conn, migrations)
    except Exception as error:  # noqa: BLE001 - 종료 코드로 알린다
        print("마이그레이션 적용 실패(롤백 시도):", error)
        return 1
    finally:
        conn.close()
    print("적용 완료. public 테이블:", ", ".join(tables))
    return 0


if __name__ == "__main__":
    sys.exit(main())
