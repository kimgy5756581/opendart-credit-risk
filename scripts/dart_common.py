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
    """OpenDART GET 호출. 실패하면 간격을 늘리며 재시도한다. 키는 로그에 남기지 않는다.

    한계: urlopen timeout=60은 소켓 연산 단위 제한이라 전체
    호출 시간 상한이 아니다. 응답이 조금씩 계속 오면 한 번의
    호출이 60초를 넘길 수 있다(클로드 v3 재검수 L4). 시간
    예산 계산의 183초·366초는 이 전제 위의 근사이며, 엄밀한
    전체 마감은 audit.md에 한계로 남긴다.
    """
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
            # 4xx(429 제외)는 키·요청 문제라 재시도해도 같다.
            code = getattr(error, "code", None)
            if code is not None and 400 <= code < 500 and code not in (408, 429):
                break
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
            names = [n for n in archive.namelist() if n.endswith(".xml")]
            if not names:
                raise RuntimeError("corpCode 응답 zip에 XML이 없습니다")
            xml_bytes = archive.read(names[0])
    else:
        xml_bytes = raw
    root = ET.fromstring(xml_bytes)
    status_el = root.findtext("status")
    if status_el is not None and status_el.strip() not in ("", "000"):
        raise RuntimeError(
            f"corpCode 오류 status={status_el.strip()} {root.findtext('message') or ''}")
    rows = [
        {child.tag: (child.text or "").strip() for child in entry}
        for entry in root.iter("list")
    ]
    if not rows:
        # 키 오류·사용량 초과면 상태 XML이 온다. 빈 목록으로
        # 통과하면 그날 공시 전부가 마스터 없음으로 버려진다.
        status = root.findtext("status") or "?"
        message = root.findtext("message") or ""
        raise RuntimeError(f"corpCode 목록이 비었습니다 status={status} {message}")
    return rows


def parse_amount(value: str | None) -> int | None:
    """쉼표 문자열 금액을 정수로 바꾼다. 결측 표기는 None."""
    if value is None:
        return None
    if not isinstance(value, str):
        value = str(value)
    text = value.strip().replace(",", "")
    if text in ("", "-", "—"):
        return None
    if text.startswith("(") and text.endswith(")"):  # 회계식 음수 표기
        text = "-" + text[1:-1]
    text = text.replace("−", "-")  # 유니코드 마이너스
    from decimal import Decimal, InvalidOperation

    try:
        value = Decimal(text)
    except InvalidOperation:
        return None
    # NaN·Infinity는 int 변환에서 예외를 내 수집 전체를 죽이고,
    # 정수가 아닌 소수는 금액이 아니므로 결측으로 둔다.
    if not value.is_finite():
        return None
    if value.adjusted() > 18:  # bigint 범위 밖 (1e1000000 Overflow 방지)
        return None
    if value != value.to_integral_value():
        return None
    result = int(value)
    if not -9_223_372_036_854_775_808 <= result <= 9_223_372_036_854_775_807:
        return None
    return result


def parse_date(value: str | None) -> date | None:
    if not value or len(value) != 8 or not value.isdigit():
        return None
    try:
        return date(int(value[:4]), int(value[4:6]), int(value[6:8]))
    except ValueError:  # 20261301 같은 깨진 날짜 한 건이 수집을 죽이지 않게
        return None


def valid_rcept_no(value) -> bool:
    """접수번호는 ASCII 숫자 14자리 고정 형식이다."""
    return (isinstance(value, str) and len(value) == 14
            and value.isascii() and value.isdecimal())


def normalize_rcept_no(value) -> tuple[str | None, str]:
    """(저장값, 종류). 종류는 ok / missing(누락) / bad(비정상).

    누락(None·빈 문자열)과 비정상 문자열을 구분한다. 비정상 값은
    저장값 None으로 돌려주되, 호출자가 행 자체를 갱신 후보에서
    제외하고 partial로 드러내야 한다. 앞뒤 공백만 있는 정상
    번호는 공백을 지운 값을 쓴다.
    """
    if value is None:
        return None, "missing"
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None, "missing"
        if valid_rcept_no(text):
            return text, "ok"
    return None, "bad"


def company_row(raw: dict) -> tuple:
    return (
        raw["corp_code"],
        raw.get("corp_name", ""),
        raw.get("corp_eng_name") or None,
        raw.get("stock_code") or None,
        parse_date(raw.get("modify_date")),
    )


def financial_rows(raw_rows: list[dict], stats: dict | None = None) -> list[tuple]:
    """재무 응답 행을 financial_accounts 적재용 튜플로 바꾼다. 당기 금액만 쓴다.

    깨진 행은 건너뛰되 stats에 세어 호출자가 run을 partial로
    남길 수 있게 한다. 조용한 손실이 success로 끝나면 안 된다.
    """
    stats = stats if stats is not None else {}
    rows = []
    for raw in raw_rows:
        if not isinstance(raw, dict):
            stats["skipped"] = stats.get("skipped", 0) + 1
            continue
        year = str(raw.get("bsns_year") or "")
        name = raw.get("account_nm")
        name = name.strip() if isinstance(name, str) else ""
        if (not year.isdecimal() or not name
                or not all(str(raw.get(k) or "").strip() for k in
                           ("corp_code", "reprt_code", "fs_div", "sj_div"))):
            stats["skipped"] = stats.get("skipped", 0) + 1
            continue
        amount = parse_amount(raw.get("thstrm_amount"))
        text = raw.get("thstrm_amount")
        text = text.strip() if isinstance(text, str) else text
        if amount is None and text not in (None, "", "-", "—"):
            # 파싱 실패 행을 넣으면 기존 정상 금액이 NULL로 덮인다.
            stats["bad_amount"] = stats.get("bad_amount", 0) + 1
            continue
        prev_amount = parse_amount(raw.get("frmtrm_amount"))
        prev_text = raw.get("frmtrm_amount")
        prev_text = prev_text.strip() if isinstance(prev_text, str) else prev_text
        if prev_amount is None and prev_text not in (None, "", "-", "—"):
            stats["bad_amount"] = stats.get("bad_amount", 0) + 1
            continue
        # 접수번호 형식 오류 행은 기존 정상 행을 오염시키거나(문자열
        # 비교로 최신인 척) 이후 갱신을 막을 수 있어 갱신 후보에서
        # 제외한다. 누락은 행을 유지하되 stats로 구분해 드러낸다.
        rcept_no, rcept_kind = normalize_rcept_no(raw.get("rcept_no"))
        if rcept_kind == "bad":
            stats["bad_rcept_no"] = stats.get("bad_rcept_no", 0) + 1
            continue
        if rcept_kind == "missing":
            stats["rcept_missing"] = stats.get("rcept_missing", 0) + 1
        ord_text = str(raw.get("ord") or "")
        rows.append(
            (
                raw["corp_code"],
                int(year),
                raw["reprt_code"],
                raw["fs_div"],
                raw["sj_div"],
                name,
                amount,
                prev_amount,
                raw.get("currency") or "KRW",
                rcept_no,
                int(ord_text) if ord_text.isdecimal() else None,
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
    if not rows:
        return 0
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
    if not rows:
        return 0
    # 경계 방어: 비정상 접수번호 행은 financial_rows를 거치지 않은
    # 호출자(backfill 등)에서도 기존 정상 행을 덮거나 이후 갱신을
    # 막지 못하게 여기서 제외한다. 누락(None)은 기존 정책대로
    # 유지한다(기존 접수번호 있는 행은 아래 WHERE가 보호한다).
    kept = []
    bad_rcept = 0
    for row in rows:
        rcept_no, kind = normalize_rcept_no(row[9])
        if kind == "bad":
            bad_rcept += 1
            continue
        kept.append(row[:9] + (rcept_no,) + row[10:])
    if bad_rcept:
        print(f"경고: 접수번호 형식 오류 재무 행 {bad_rcept}건 제외")
    rows = kept
    if not rows:
        return 0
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
                rcept_no = COALESCE(EXCLUDED.rcept_no, financial_accounts.rcept_no),
                ord = COALESCE(EXCLUDED.ord, financial_accounts.ord),
                collected_at = now()
            WHERE (financial_accounts.amount IS DISTINCT FROM EXCLUDED.amount
               OR financial_accounts.prev_amount IS DISTINCT FROM EXCLUDED.prev_amount
               OR financial_accounts.currency IS DISTINCT FROM EXCLUDED.currency
               OR financial_accounts.rcept_no IS DISTINCT FROM EXCLUDED.rcept_no
               OR financial_accounts.ord IS DISTINCT FROM EXCLUDED.ord)
              AND (EXCLUDED.rcept_no IS NULL
                   OR EXCLUDED.rcept_no ~ '^[0-9]{14}$')
              AND (financial_accounts.rcept_no IS NULL
                   OR (financial_accounts.rcept_no !~ '^[0-9]{14}$'
                       AND EXCLUDED.rcept_no ~ '^[0-9]{14}$')
                   OR EXCLUDED.rcept_no >= financial_accounts.rcept_no)
            """,
            rows,
        )
    return len(rows)


def upsert_disclosures(conn, rows: list[tuple]) -> int:
    if not rows:
        return 0
    # DO UPDATE는 한 문장 안 같은 키 2건을 거부한다. 뒤 행이 최신.
    rows = list({row[0]: row for row in rows}.values())
    from psycopg2.extras import execute_values

    with conn.cursor() as cursor:
        execute_values(
            cursor,
            """
            INSERT INTO disclosures
                (rcept_no, corp_code, corp_name, stock_code, corp_cls,
                 report_nm, flr_nm, rcept_dt, rm)
            VALUES %s
            ON CONFLICT (rcept_no) DO UPDATE SET
                report_nm = EXCLUDED.report_nm,
                rm = EXCLUDED.rm
            WHERE disclosures.report_nm IS DISTINCT FROM EXCLUDED.report_nm
               OR disclosures.rm IS DISTINCT FROM EXCLUDED.rm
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


def safe_rollback(conn) -> Exception | None:
    """rollback 자체가 던져도 크래시로 번지지 않게 격리한다.

    연결이 끊긴 상태에서는 rollback이 예외를 던질 수 있다. 그
    경우 DB 상태가 불명하므로 호출자가 partial로 드러내야 한다.
    성공하면 None, 실패하면 예외를 돌려준다.
    """
    if conn is None:
        return None
    try:
        conn.rollback()
    except Exception as exc:  # noqa: BLE001 - 격리 후 호출자가 기록
        return exc
    return None


# 절단에서도 살아남아야 하는 요약·상태 불명 항목(클로드 v5 L-1,
# 챗지피티 v5 L1). rollback_failed가 목록 뒤쪽에 붙는다는 이유로
# 4000자 절단에서 사라지면 DB 상태 불명 사실 자체가 묻힌다.
TRUNCATE_PRIORITY_LABELS = frozenset({
    "rollback_failed",
    "window_skipped",
    "db_connection_lost",
    "retry_attempt_state_missing",
    "retry_attempt_state_load_failed",
    "retry_attempt_unrecorded_old",
    "retry_attempt_record_failed",
    # 차단기로 건너뛴 기업 목록(앞 20건)이 절단에서
    # 사라지면 어느 기업이 굶는지 알 수 없다(클로드 v7 L-1).
    "retry_skipped_circuit_open",
    "retry_circuit_open",
})


def _failed_entry_label(entry):
    if isinstance(entry, (list, tuple)) and entry:
        return entry[0]
    return None


def truncate_failed_json(failed, limit: int = 4000) -> str:
    """partial 사유 목록을 깨지지 않는 JSON으로 limit 안에 담는다.

    json.dumps(failed)[:4000]은 문자열 중간에서 잘려 JSON이
    손상된다(챗지피티 v3 재검수 L2). 우선순위 항목
    (TRUNCATE_PRIORITY_LABELS: rollback·요약)은 공간을 먼저
    예약해 목록 뒤쪽에 있어도 살아남고, 나머지는 앞 항목부터
    담되 안 들어가는 큰 항목은 건너뛰고 뒤의 작은 항목을
    담는다. 빠진 항목이 있으면 ["truncated", 빠진 수]를
    마지막에 붙인다. 이미 절단된 목록에 항목을 덧붙여 다시
    절단할 때(append_failed_entry) 기존 ["truncated", N]은
    항목으로 세지 않고 빠진 수에 합산한다. 예전에는 그
    표지가 일반 항목으로 세어져 원래 빠진 수가 사라졌다
    (v5 L-1/L1 오기록). daily_ingest와 finish_run이 같은
    절단을 쓰도록 여기 둔다.
    """
    if not failed:
        return "[]"
    entries: list = []
    prior_omitted = 0
    for entry in failed:
        if _failed_entry_label(entry) == "truncated" \
                and len(entry) >= 2 \
                and isinstance(entry[1], int) \
                and not isinstance(entry[1], bool):
            prior_omitted += max(0, entry[1])
        else:
            entries.append(entry)
    if not entries:
        return json.dumps([["truncated", prior_omitted]],
                          ensure_ascii=False) \
            if prior_omitted else "[]"

    def fits(indices, omitted: int) -> bool:
        candidate = [entries[i] for i in indices]
        if omitted:
            candidate = candidate + [["truncated", omitted]]
        return len(json.dumps(candidate,
                              ensure_ascii=False)) <= limit

    # 빠진 수 표지 공간을 최악 자릿수로 예약한다.
    marker_reserve_omitted = prior_omitted + len(entries)
    kept_indices: list[int] = []
    # 1) 우선순위 항목 공간 예약(원래 순서).
    for index, entry in enumerate(entries):
        if _failed_entry_label(entry) in TRUNCATE_PRIORITY_LABELS:
            trial = kept_indices + [index]
            omitted = prior_omitted + len(entries) - len(trial)
            if fits(trial, omitted or marker_reserve_omitted):
                kept_indices = trial
    # 2) 나머지 항목을 원래 순서로 채운다. 안 들어가는 항목은
    # 건너뛰어 뒤의 작은 항목이 들어갈 수 있게 한다.
    for index, entry in enumerate(entries):
        if index in kept_indices:
            continue
        trial = sorted(kept_indices + [index])
        omitted = prior_omitted + len(entries) - len(trial)
        if fits(trial, omitted):
            kept_indices = trial
    kept = [entries[i] for i in sorted(kept_indices)]
    omitted = prior_omitted + len(entries) - len(kept)
    if not kept:
        # 항목 하나만으로 한도를 넘는 경우에도 유효한 JSON과
        # 빠진 수를 남긴다. 우선순위 항목이면 그 라벨을 살린다.
        first = entries[0]
        label = _failed_entry_label(first)
        text = json.dumps(first, ensure_ascii=False)
        head = [label, text] if label in TRUNCATE_PRIORITY_LABELS \
            else ["truncated_entry", text]
        kept = [head, ["truncated", omitted]]
        while len(json.dumps(kept, ensure_ascii=False)) > limit \
                and kept[0][1]:
            kept[0][1] = kept[0][1][:-10]
        return json.dumps(kept, ensure_ascii=False)
    if omitted:
        kept = kept + [["truncated", omitted]]
    return json.dumps(kept, ensure_ascii=False)


def append_failed_entry(error: str | None, entry,
                        limit: int = 4000) -> str:
    """기존 error_message에 사유 항목을 JSON을 깨지 않고 덧붙인다.

    error가 JSON 목록이면 항목으로 넣고 같은 절단을 다시
    적용한다. 예전 finish_run은 JSON 뒤에
    ";rollback_failed:..."를 문자열로 붙여 partial 오류
    JSON을 다시 손상시켰다(챗지피티 v4 재검수 M2). error가
    없으면 항목 하나짜리 JSON 목록을 만들고, JSON이 아닌
    옛 형식(예외 문자열)은 그대로 뒤에 붙인다.
    """
    if not error:
        return truncate_failed_json([entry], limit)
    try:
        parsed = json.loads(error)
    except (ValueError, TypeError):
        parsed = None
    if isinstance(parsed, list):
        return truncate_failed_json(parsed + [entry], limit)
    return f"{error};{entry[0]}:{entry[1]}" \
        if isinstance(entry, (list, tuple)) and len(entry) >= 2 \
        else f"{error};{entry}"


def finish_run(conn, run_id: int | None, status: str, fetched: int,
               upserted: int, error: str | None = None) -> str:
    """최종 상태를 돌려준다. rollback 실패로 success가 partial로
    강등되면 호출자가 종료 코드에 반영해야 한다(챗지피티 v3 H3:
    DB는 partial인데 프로세스가 0으로 끝나면 워크플로가 성공으로
    본다). 기록 UPDATE 자체가 실패하면 예외가 그대로 드러나고,
    호출자가 partial 종료로 처리한다."""
    if conn is None or run_id is None:
        return status
    rollback_error = safe_rollback(conn)
    if rollback_error is not None:
        # 상태 불명을 success로 숨기지 않는다. 기록 자체가
        # 실패하면 아래 UPDATE에서 예외가 그대로 드러난다.
        print(f"경고: finish_run rollback 실패: {rollback_error}")
        if status == "success":
            status = "partial"
        # JSON 목록 뒤에 문자열을 붙이면 partial 오류 JSON이
        # 깨진다. 항목으로 넣고 절단을 다시 적용한다(v4 M2).
        error = append_failed_entry(
            error, ["rollback_failed", str(rollback_error)[:200]])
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
    return status
