"""OpenDART 수집 공통 모듈.

키 관리: DART_API_KEY는 환경변수 또는 프로젝트 루트 .env에서만 읽는다.
DB 접속: DATABASE_URL이 있을 때만 psycopg2를 불러온다. 없으면 dry-run만 가능하다.
"""

from __future__ import annotations

import io
import json
import os
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from datetime import date
from pathlib import Path

BASE = "https://opendart.fss.or.kr/api"
ROOT = Path(__file__).resolve().parent.parent

ANNUAL_REPORT = "11011"


def load_env() -> None:
    env_file = ROOT / ".env"
    if not env_file.exists():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        os.environ.setdefault(name.strip(), value.strip().strip("'\""))


def dart_key() -> str:
    load_env()
    key = os.environ.get("DART_API_KEY", "").strip()
    if not key:
        raise SystemExit("DART_API_KEY가 없습니다. .env에 키를 넣어주세요.")
    return key


def fetch(path: str, params: dict, key: str, retries: int = 3) -> bytes:
    """OpenDART GET 호출. 실패하면 간격을 늘리며 재시도한다. 키는 로그에 남기지 않는다."""
    query = urllib.parse.urlencode({"crtfc_key": key, **params})
    url = f"{BASE}/{path}?{query}"
    last_error: Exception | None = None
    for attempt in range(retries):
        try:
            request = urllib.request.Request(
                url, headers={"User-Agent": "opendart-credit-risk"}
            )
            with urllib.request.urlopen(request, timeout=60) as response:
                return response.read()
        except Exception as error:  # 네트워크 오류는 재시도 대상
            last_error = error
            if attempt < retries - 1:
                time.sleep(2**attempt)
    raise RuntimeError(f"{path} 호출 실패: {last_error}")


def fetch_json(path: str, params: dict, key: str) -> dict:
    return json.loads(fetch(path, params, key).decode("utf-8"))


def fetch_corp_codes(key: str) -> list[dict]:
    """고유번호 전체 목록을 받아 기업 행 목록으로 돌려준다."""
    raw = fetch("corpCode.xml", {}, key)
    if raw[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            xml_name = next(n for n in archive.namelist() if n.endswith(".xml"))
            xml_bytes = archive.read(xml_name)
    else:
        xml_bytes = raw
    root = ET.fromstring(xml_bytes)
    return [
        {child.tag: (child.text or "").strip() for child in entry}
        for entry in root.iter("list")
    ]


def parse_amount(value: str | None) -> int | None:
    """쉼표 문자열 금액을 정수로 바꾼다. 결측 표기는 None."""
    if value is None:
        return None
    text = value.strip().replace(",", "")
    if text in ("", "-", "—"):
        return None
    if text.startswith("(") and text.endswith(")"):  # 회계식 음수 표기
        text = "-" + text[1:-1]
    text = text.replace("−", "-")  # 유니코드 마이너스
    from decimal import Decimal, InvalidOperation

    try:
        return int(Decimal(text))
    except InvalidOperation:
        return None


def parse_date(value: str | None) -> date | None:
    if not value or len(value) != 8 or not value.isdigit():
        return None
    return date(int(value[:4]), int(value[4:6]), int(value[6:8]))


def company_row(raw: dict) -> tuple:
    return (
        raw["corp_code"],
        raw.get("corp_name", ""),
        raw.get("corp_eng_name") or None,
        raw.get("stock_code") or None,
        parse_date(raw.get("modify_date")),
    )


def financial_rows(raw_rows: list[dict]) -> list[tuple]:
    """재무 응답 행을 financial_accounts 적재용 튜플로 바꾼다. 당기 금액만 쓴다."""
    rows = []
    for raw in raw_rows:
        rows.append(
            (
                raw["corp_code"],
                int(raw["bsns_year"]),
                raw["reprt_code"],
                raw["fs_div"],
                raw["sj_div"],
                raw["account_nm"].strip(),
                parse_amount(raw.get("thstrm_amount")),
                parse_amount(raw.get("frmtrm_amount")),
                raw.get("currency") or "KRW",
                raw.get("rcept_no") or None,
                int(raw["ord"]) if str(raw.get("ord", "")).isdigit() else None,
            )
        )
    return rows


def disclosure_row(raw: dict) -> tuple:
    return (
        raw["rcept_no"],
        raw["corp_code"],
        raw.get("corp_name") or None,
        raw.get("stock_code") or None,
        raw.get("corp_cls") or None,
        (raw.get("report_nm") or "").strip(),
        raw.get("flr_nm") or None,
        parse_date(raw.get("rcept_dt")),
        (raw.get("rm") or "").strip() or None,
    )


def connect_db():
    """DATABASE_URL이 있으면 연결을 돌려주고, 없으면 None (dry-run)."""
    load_env()
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        return None
    import psycopg2

    return psycopg2.connect(url)


def upsert_companies(conn, rows: list[tuple]) -> int:
    from psycopg2.extras import execute_values

    rows = list({row[0]: row for row in rows}.values())

    with conn.cursor() as cursor:
        execute_values(
            cursor,
            """
            INSERT INTO companies (corp_code, corp_name, corp_eng_name, stock_code, modify_date)
            VALUES %s
            ON CONFLICT (corp_code) DO UPDATE SET
                corp_name = EXCLUDED.corp_name,
                corp_eng_name = EXCLUDED.corp_eng_name,
                stock_code = EXCLUDED.stock_code,
                modify_date = EXCLUDED.modify_date,
                updated_at = now()
            """,
            rows,
        )
        history = [
            (row[0], row[4], row[1], row[3]) for row in rows if row[4] is not None
        ]
        execute_values(
            cursor,
            """
            INSERT INTO company_history (corp_code, modify_date, corp_name, stock_code)
            VALUES %s
            ON CONFLICT (corp_code, modify_date) DO NOTHING
            """,
            history,
        )
    return len(rows)


def upsert_financials(conn, rows: list[tuple]) -> int:
    from psycopg2.extras import execute_values

    # 같은 PK가 한 배치에 두 번 오면 접수번호가 최신인 행을 남긴다.
    # 2026-12-27 확인: 중복 23,004건은 전부 같은 접수번호·같은 금액이었다
    # (당기순이익이 ord 29와 61에 반복). 금액까지 다른 충돌은 따로 센다.
    best: dict[tuple, tuple] = {}
    conflicts = 0
    for row in rows:
        key = row[:6]
        if key in best and best[key][6] != row[6]:
            conflicts += 1
        if (key not in best or (row[9] or "") > (best[key][9] or "")
                or (row[9] == best[key][9]
                    and (row[10] or 999) < (best[key][10] or 999))):
            best[key] = row
    if conflicts:
        print(f"경고: 금액이 다른 중복 PK {conflicts}건")
    rows = list(best.values())

    with conn.cursor() as cursor:
        execute_values(
            cursor,
            """
            INSERT INTO financial_accounts
                (corp_code, bsns_year, reprt_code, fs_div, sj_div, account_nm,
                 amount, prev_amount, currency, rcept_no, ord)
            VALUES %s
            ON CONFLICT (corp_code, bsns_year, reprt_code, fs_div, sj_div, account_nm)
            DO UPDATE SET
                amount = EXCLUDED.amount,
                prev_amount = EXCLUDED.prev_amount,
                currency = EXCLUDED.currency,
                rcept_no = EXCLUDED.rcept_no,
                ord = EXCLUDED.ord,
                collected_at = now()
            WHERE financial_accounts.amount IS DISTINCT FROM EXCLUDED.amount
               OR financial_accounts.prev_amount IS DISTINCT FROM EXCLUDED.prev_amount
            """,
            rows,
        )
    return len(rows)


def upsert_disclosures(conn, rows: list[tuple]) -> int:
    from psycopg2.extras import execute_values

    with conn.cursor() as cursor:
        execute_values(
            cursor,
            """
            INSERT INTO disclosures
                (rcept_no, corp_code, corp_name, stock_code, corp_cls,
                 report_nm, flr_nm, rcept_dt, rm)
            VALUES %s
            ON CONFLICT (rcept_no) DO NOTHING
            """,
            rows,
        )
    return len(rows)


def start_run(conn, job_type: str, target: str) -> int | None:
    if conn is None:
        return None
    with conn.cursor() as cursor:
        cursor.execute(
            "INSERT INTO collection_runs (job_type, target) VALUES (%s, %s) RETURNING id",
            (job_type, target),
        )
        run_id = cursor.fetchone()[0]
    conn.commit()
    return run_id


def finish_run(conn, run_id: int | None, status: str, fetched: int,
               upserted: int, error: str | None = None) -> None:
    if conn is None or run_id is None:
        return
    conn.rollback()
    with conn.cursor() as cursor:
        cursor.execute(
            """
            UPDATE collection_runs
            SET finished_at = now(), status = %s, rows_fetched = %s,
                rows_upserted = %s, error_message = %s
            WHERE id = %s
            """,
            (status, fetched, upserted, error, run_id),
        )
    conn.commit()
