#!/usr/bin/env python3
"""매일 증분 수집.

최근 며칠 공시를 받아 disclosures에 넣고, 사업보고서가 새로 접수된 기업은
재무 주요계정까지 같이 적재한다. 같은 날 두 번 실행해도 중복이 생기지 않는다.
창을 벗어난 사업보고서도 감사의견·재무 결측이 남아 있으면 접수 나이
예정일에 따라 재수집한다(partial 재수집, 아래 RETRY_* 상수 참조).

사용법:
    python scripts/daily_ingest.py --dry-run --days 2
    python scripts/daily_ingest.py --days 2
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from audit_opinions import (  # noqa: E402
    audit_table_exists,
    is_clean_label,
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
    safe_rollback,
    start_run,
    truncate_failed_json,
    upsert_companies,
    upsert_disclosures,
    upsert_financials,
)


KST = timezone(timedelta(hours=9))


def kst_today(now: datetime | None = None) -> date:
    """수집 창의 '오늘'은 한국 날짜다.

    GitHub 러너는 UTC라 date.today()를 쓰면 06:00 KST 실행의
    창이 전날에서 끝나, 그날 새벽 공시가 다음 실행까지 밀린다.
    """
    if now is not None and now.tzinfo is None:
        raise ValueError("kst_today에는 시간대가 있는 datetime이 필요하다")
    return (now or datetime.now(KST)).astimezone(KST).date()


MAX_DAYS = 31  # 더 긴 구간은 backfill_disclosures 몫이다.
MAX_PAGES = 1000  # 31일 창에서 이 이상이면 응답이 깨진 것이다.

# partial 재수집(2027-01-02): 사업보고서 공시는 disclosures에 남는데
# 감사의견·재무 수집은 --days 창 안에서만 일어났다. 창을 벗어난 뒤에는
# 실패를 다시 시도할 계기가 없어 영구 누락이 됐다. 별도 큐 테이블은
# 실패 기록 자체가 유실될 수 있어(이중 기록 문제), disclosures와
# 결측 상태(audit_opinions·financial_accounts)에서 대상을 매번
# 도출한다. 대상 도출 자체는 무스키마 원칙을 유지한다. 다만
# 상한 안 선택 순서의 기아를 막으려면 시도 이력이 필요해,
# 정렬 힌트 전용 retry_attempts 표(pending 022, 미적용)를
# 둔다(클로드 v4 M-1 권고). 표가 없거나 이력이 유실돼도
# 대상 도출은 그대로 돌고 홈 슬롯 순서로 떨어지되, 그 사실이
# partial로 드러난다. 이력은 대상 존재를 결정하지 않으므로
# 유실돼도 조용한 누락이 되지 않는다.
RETRY_LOOKBACK_DAYS = 120   # 이보다 오래된 공시는 도출 대상에서 빠진다
RETRY_DUE_AGES = (3, 5, 8, 13, 21, 34, 55, 90)  # 재시도 예정 나이(일)
RETRY_DUE_GRACE_DAYS = 2    # 예정일 실행이 실패해도 이 기간 안이면 시도
# 마지막 예정일(90일)의 유예까지가 재시도 기간이다. 예전에는 만료
# 기준이 90일이라 91·92일 유예가 만료 분기에 막혀 죽은 코드였다
# (클로드·챗지피티 검수 지적). 예정 구간은 3~7, 8~10, 13~15, 21~23,
# 34~36, 55~57, 90~92일로 재시도 가능일은 23일이고, 창 안 시도
# (접수 나이 0~2일, 최대 3일)를 합쳐 최신 접수 1건당 최대 26회다.
# 정정 접수가 오면 최신 접수 기준으로 나이가 리셋돼 새 주기가 된다.
RETRY_ACTIVE_DAYS = RETRY_DUE_AGES[-1] + RETRY_DUE_GRACE_DAYS  # 92
MAX_RETRY_TARGETS_PER_RUN = 50  # 실행당 재시도 상한(기업·연도 단위)
# stale-only·자동 정합화 불가 mismatch처럼 값은 있으나 확인이
# 필요한 후순위 대상에도 실행당 최소 몫을 배분한다(챗지피티
# v3 H1, 클로드 v3 M-B). 상한 50건의 10%이며, 진짜 결측이
# 상한을 다 쓰지 않으면 후순위는 남은 용량을 그대로 받는다.
# 다만 이는 그날 배분 몫의 규칙일 뿐 전 기업 선택 보장이
# 아니다. 후순위 규모가 몫×예정일수를 넘으면 deferred·
# expired partial로 남는다(챗지피티 v6 L2).
RETRY_LOW_PRIORITY_RESERVE = 5
# 만료가 임박한 재시도는 상한 순환보다 먼저 시도한다. 마지막 예정
# 구간(90~92일)뿐 아니라 그 직전 구간도 포함하도록 넉넉히 잡는다.
RETRY_URGENT_AGE_DAYS = 83
# 재시도 시간 예산(클로드·챗지피티 검수 지적): 워크플로 제한은
# 30분(ingest.yml timeout-minutes)이고 그 안에 마이그레이션·수집·
# 채점·ML 채점이 다 들어간다. 재시도 대상은 실행 시작(단조 시계)
# 기준 600초가 지난 뒤에는 새로 시작하지 않는다. 한 대상의 최악
# 소요는 엔드포인트 2개 × (fetch 재시도 3회 × timeout 60초 + 대기
# 1+2초) ≈ 366초라, 예산을 넘겨 시작한 대상까지 포함해도 재시도
# 구간은 실행 시작 후 약 16.5분 안에 끝나는 것이 상한이다. 남은
# 시간으로 채점과 finish_run을 보호한다. 창 안 신규 수집은 기존
# 동작대로 예산과 무관하게 시도한다(약화하지 않는다). 실제 채점
# 소요와 마이그레이션 소요는 워크플로 로그 실측이 필요하다.
RETRY_TIME_BUDGET_SECONDS = 600
# 연속 fetch 실패 차단기: 같은 엔드포인트 호출이 연속 3회
# 실패(예외, dict 아닌 응답, status가 000·013이 아닌 장애
# 응답)하면 그 엔드포인트의 남은 재시도를 그날 중단한다
# (partial 기록). 카운터는 엔드포인트별로 분리한다(챗지피티
# v3 M2): 감사의견만 장애면 재무 수집은 계속되고 그 반대도
# 같다. 013(무자료)은 API가 살아 있다는 응답이라 실패로
# 세지 않고 그 엔드포인트 카운터를 초기화한다. 기업별 문제
# (파싱 실패·기업 불일치)는 fetch 실패로 세지 않으므로,
# 서로 다른 기업에서 연속 실패가 쌓일 때만 전역 장애로 본다.
RETRY_MAX_CONSECUTIVE_FETCH_FAILURES = 3
# 창 안 수집 보호(클로드 N3): 창 안 대상이 장애로 매달리면
# 워크플로 30분 취소로 채점과 finish_run까지 사라진다. 재시도보다
# 관대한 엔드포인트당 연속 실패 10회 차단기와, 실행 시작 후
# 900초가 지나면 창 안 대상을 새로 시작하지 않는 시간 상한을
# 둔다. 근거: 한 엔드포인트 최악 소요는 약 183초(fetch 재시도
# 3회×timeout 60초+대기 3초)라 상한 직전 시작한 호출까지
# 포함해도 창 안 구간은 약 18분 안에 끝나고, 남은 시간으로
# 채점을 보호한다. 창 안 대상은 감사의견 전체를 먼저 받아
# 차단 신호가 재무보다 먼저 들어가게 한다(클로드 v3 H-A).
# 건너뛴 창 안 사업보고서는 disclosures에 있어 다음 날
# 창(--days 2)이나 나이 3일 재시도 도출이 다시 받으며,
# 건너뛴 건수는 전부 세어 stdout과 failed 맨 앞에 남긴다.
WINDOW_MAX_CONSECUTIVE_FETCH_FAILURES = 10
WINDOW_TIME_BUDGET_SECONDS = 900
BLOCK_AUDIT_CLASSES = ("disclaimer", "adverse")
# Z″ 입력 계정(005 credit_signals와 같은 묶음). 행이 있어도 이
# 계정들이 비면 채점 입력이 불완전하므로 재무 결측으로 본다.
CORE_ACCOUNT_GROUPS = (
    ("자산총계",), ("유동자산",), ("유동부채",),
    ("이익잉여금", "이익잉여금(결손금)"),
    ("영업이익", "영업이익(손실)"),
    ("자본총계",), ("부채총계",), ("자본금",),
)
ANNUAL_RE = re.compile(
    r"^((?:\[[^\]]+\]\s*)*)사업보고서\s*\((\d{4})\.(\d{2})\)")


def annual_year(report_nm) -> int | None:
    match = ANNUAL_RE.match(report_nm or "")
    return int(match.group(2)) if match else None


def is_attachment_only_annual(report_nm) -> bool:
    """[첨부추가]·[첨부정정]만 있는 사업보고서인지.

    첨부만 바뀐 접수는 본문(감사의견·재무)이 그대로라, 최신
    접수번호로 삼으면 나이가 리셋되고 API가 원래 접수번호를
    계속 주는 한 stale 재시도·partial이 92일까지 이어지며
    정당한 차단 해제도 막힐 수 있다(클로드 v3 재검수 M3).
    그래서 나이·최신성 판정에서는 본문 접수로 세지 않는다.
    [기재정정]이 함께 있으면 본문 정정으로 본다. 판별 범위는
    명시 규칙 그대로 접두사가 정확히 첨부추가·첨부정정인
    경우만이다(챗지피티 v4 재검수 L2: 예전 "첨부" 부분
    문자열 판정은 [첨부]·[첨부서류추가] 같은 미확인 변형까지
    본문 제외로 넓혔다). 제목 변형(공백, 다른 접두사 조합)의
    실제 DART 형식은 코드·기존 규칙에서 확인되지 않아
    audit.md에 실측 필요로 남긴다.
    """
    match = ANNUAL_RE.match(report_nm or "")
    if not match:
        return False
    prefixes = [prefix.strip() for prefix in
                re.findall(r"\[([^\]]+)\]", match.group(1))]
    return (any(prefix in ("첨부추가", "첨부정정")
                for prefix in prefixes)
            and "기재정정" not in prefixes)


def retry_due(age_days: int) -> bool:
    """접수 나이 기준 재시도 예정일인지. 시도 횟수는 예정 구간 수로
    bounded되고, 간격이 벌어져 영구 결측을 매일 두드리지 않는다."""
    return any(t <= age_days <= t + RETRY_DUE_GRACE_DAYS
               for t in RETRY_DUE_AGES)


# 재시도 가능 나이 전체(23일). attempt_index는 이 목록에서의
# 순번으로, 홈 슬롯·만료 임박 그룹의 기준일 뿐이다. 선택
# 순서는 시도 이력(미시도 우선)이 먼저이고 홈 슬롯은 동률
# 순서로만 쓴다(select_due_targets 참조). 달력 날짜 오프셋
# 방식은 예정 구간 간격을 건너뛰어 기아가 생겨 폐기됐다
# (챗지피티 v2 재검수 반례).
RETRY_DUE_DAYS = tuple(
    age for age in range(RETRY_ACTIVE_DAYS + 1) if retry_due(age))


def attempt_index(age_days: int) -> int:
    """나이의 예정일 순번(0부터). 예정일이 아니면 지난 예정일 수."""
    return sum(1 for day in RETRY_DUE_DAYS if day < age_days)


def core_missing(account_names) -> list[str]:
    present = set(account_names)
    return [group[0] for group in CORE_ACCOUNT_GROUPS
            if not any(name in present for name in group)]


def valid_rcept_no(value) -> bool:
    return (isinstance(value, str) and len(value) == 14
            and value.isascii() and value.isdecimal())


def _rcept_key(value) -> str:
    """최신 접수 비교용 키. 깨진 접수번호는 가장 오래된 것으로 본다."""
    return value if valid_rcept_no(value) else ""


def rcept_is_fresh(stored_rcept_no, latest_rcept_no) -> bool:
    """저장된 행이 최신(정정) 접수를 반영했다고 증명할 수 있는지.

    접수번호가 없거나 형식이 깨진 행은 최신 반영을 증명하지 못한다.
    최신 접수번호 자체가 깨졌으면 어떤 행도 증명할 수 없다.
    """
    return (valid_rcept_no(stored_rcept_no)
            and valid_rcept_no(latest_rcept_no)
            and stored_rcept_no >= latest_rcept_no)


def fin_core_status(entries, latest_rcept_no=None,
                    has_cfs: bool | None = None) -> dict[str, list[str]]:
    """핵심 계정 상태를 채점(fin_primary+credit_signals) 단위로 판정.

    entries: dict 목록(fs_div, sj_div, account_nm, amount, currency,
    rcept_no). fin_primary는 기업·연도·보고서에서 CFS 행이 하나라도
    있으면 CFS만, 없으면 OFS만 고르므로(001/002), CFS 4개+OFS 4개는
    완전이 아니다. credit_signals(005)는 reprt_code 11011과
    currency KRW만 보므로 통화는 제외 조건이지만, sj_div는 채점이
    거르지 않아(MAX(amount)) 여기서도 거르지 않는다. latest_rcept_no를
    주면 핵심 계정별로 그 접수(정정)를 반영한 행이 있어야 완전이다.
    has_cfs는 핵심 계정 밖 행까지 본 CFS 존재 여부(DB 도출용)이며,
    None이면 entries 안에서만 판단한다(API 응답용).

    반환: {"missing": [...], "stale_only": [...], "mismatch": [...]}
    - missing: 채점 단위(picked fs·KRW)에 금액 행 자체가 없다.
    - stale_only: 금액 행은 있는데 최신 접수를 반영한 행이 없다.
      값은 있으나 접수번호만 옛것인 상태로, 진짜 결측과 구분한다.
    - mismatch: 최신 행은 있는데 credit_signals의 MAX(amount)가
      고르는 금액이 최신 유효 금액과 다르다. 계정명 변형 공존
      (과거 영업이익(손실) 100과 최신 영업이익 -10), 이익잉여금
      변형, 같은 계정명 다른 sj_div 공존이 모두 여기 걸린다.
      모델 계산식은 바꾸지 않고 완전성 경계에서 partial로
      드러낸다. 같은 최신 접수번호 행끼리 금액이 다르면 어느
      쪽이 최신인지 알 수 없어 mismatch다.
    DB 도출·API 응답 판정·적재 후 재조회가 모두 이 함수를 쓴다.
    """
    entries = list(entries)
    if has_cfs is None:
        has_cfs = any(e.get("fs_div") == "CFS" for e in entries)
    picked_fs = "CFS" if has_cfs else "OFS"
    status: dict[str, list[str]] = {
        "missing": [], "stale_only": [], "mismatch": []}
    for group in CORE_ACCOUNT_GROUPS:
        rows = [e for e in entries
                if e.get("fs_div") == picked_fs
                and e.get("account_nm") in group
                and e.get("amount") is not None
                and e.get("currency") == "KRW"]
        if not rows:
            status["missing"].append(group[0])
            continue
        if latest_rcept_no is None:
            continue
        fresh = [e for e in rows
                 if rcept_is_fresh(e.get("rcept_no"), latest_rcept_no)]
        if not fresh:
            status["stale_only"].append(group[0])
            continue
        # 최신 유효 금액: 가장 큰 유효 접수번호 행들의 금액.
        # 접수번호가 깨진 행은 최신으로 증명할 수 없어 제외하되,
        # MAX(amount) 비교에는 포함돼 불일치를 드러낸다.
        dated = [e for e in rows if valid_rcept_no(e.get("rcept_no"))]
        newest_rcept = max(e["rcept_no"] for e in dated)
        newest_amounts = {e["amount"] for e in dated
                          if e["rcept_no"] == newest_rcept}
        scoring_amount = max(e["amount"] for e in rows)
        if len(newest_amounts) != 1 \
                or scoring_amount != next(iter(newest_amounts)):
            status["mismatch"].append(group[0])
    return status


def fin_core_missing(entries, latest_rcept_no=None,
                     has_cfs: bool | None = None) -> list[str]:
    """불완전한 핵심 계정 전체(결측+stale-only+MAX 불일치)."""
    status = fin_core_status(entries, latest_rcept_no, has_cfs)
    incomplete = set(status["missing"] + status["stale_only"]
                     + status["mismatch"])
    return [group[0] for group in CORE_ACCOUNT_GROUPS
            if group[0] in incomplete]


def fin_mismatch_detail(entries, latest_rcept_no,
                        has_cfs: bool | None = None) -> dict:
    """mismatch 계정 묶음별로 자동 정합화 가능 여부와 사유를 판정.

    반환: {계정명: {"reconciliable": bool, "reasons": [...],
    "newest_amount": 금액, "newest_rcept": 접수번호}}
    자동 삭제가 가능한 경우는 최신 금액보다 큰 과거 행이 전부
    같은 sj_div의 다른 계정명 변형 최신 행으로 대체됐음이
    접수번호로 증명될 때뿐이다. 그 외(sj_div 다름, 과거 행
    접수번호 없음·깨짐, 같은 계정명 공존, 최신 행끼리 금액
    충돌)는 어느 행이 정본인지 코드가 알 수 없어 삭제하지
    않고 수동 정리 몫으로 드러낸다(챗지피티 v3 H2·M1).
    """
    entries = list(entries)
    status = fin_core_status(entries, latest_rcept_no, has_cfs)
    if not status["mismatch"]:
        return {}
    if has_cfs is None:
        has_cfs = any(e.get("fs_div") == "CFS" for e in entries)
    picked_fs = "CFS" if has_cfs else "OFS"
    detail = {}
    for group in CORE_ACCOUNT_GROUPS:
        if group[0] not in status["mismatch"]:
            continue
        rows = [e for e in entries
                if e.get("fs_div") == picked_fs
                and e.get("account_nm") in group
                and e.get("amount") is not None
                and e.get("currency") == "KRW"]
        dated = [e for e in rows if valid_rcept_no(e.get("rcept_no"))]
        newest_rcept = max(e["rcept_no"] for e in dated)
        newest_amounts = {e["amount"] for e in dated
                          if e["rcept_no"] == newest_rcept}
        if len(newest_amounts) != 1:
            detail[group[0]] = {
                "reconciliable": False,
                "reasons": ["latest_amount_conflict"],
                "newest_amount": None, "newest_rcept": newest_rcept}
            continue
        newest_amount = next(iter(newest_amounts))
        fresh = [e for e in rows
                 if rcept_is_fresh(e.get("rcept_no"), latest_rcept_no)]
        blockers = [e for e in rows if e["amount"] > newest_amount]
        reasons = []
        for old in blockers:
            if not valid_rcept_no(old.get("rcept_no")):
                reasons.append("bad_or_missing_rcept")
                continue
            superseded = any(
                f.get("sj_div") == old.get("sj_div")
                and f.get("account_nm") != old.get("account_nm")
                and f["rcept_no"] > old["rcept_no"]
                for f in fresh)
            if superseded:
                continue
            if any(f.get("account_nm") != old.get("account_nm")
                   for f in fresh):
                reasons.append("sj_div_differs")
            elif any(f.get("account_nm") == old.get("account_nm")
                     for f in fresh):
                reasons.append("same_account_name")
            else:
                reasons.append("not_superseded")
        detail[group[0]] = {
            "reconciliable": bool(blockers) and not reasons,
            "reasons": sorted(set(reasons)),
            "newest_amount": newest_amount,
            "newest_rcept": newest_rcept}
    return detail


def _fin_entries_from_db(conn, corp_codes, years):
    """(has_cfs_map, core_entries_map)을 DB에서 읽는다.

    CFS 존재 여부는 핵심 계정 밖 행도 fin_primary 선택을 바꾸므로
    계정·통화·금액 조건 없이 따로 본다. 핵심 계정 행은 금액·통화·
    접수번호를 Python에서 판정할 수 있게 그대로 가져온다.
    """
    has_cfs: dict[tuple, bool] = {}
    entries: dict[tuple, list] = {}
    core_names = [name for group in CORE_ACCOUNT_GROUPS for name in group]
    with conn.cursor() as cur:
        cur.execute(
            "SELECT corp_code, bsns_year, bool_or(fs_div = 'CFS') "
            "FROM financial_accounts WHERE corp_code = ANY(%s) "
            "AND bsns_year = ANY(%s) AND reprt_code = %s "
            "GROUP BY corp_code, bsns_year",
            (corp_codes, years, ANNUAL_REPORT))
        for corp_code, year, cfs in cur.fetchall():
            has_cfs[(corp_code, year)] = bool(cfs)
        cur.execute(
            "SELECT corp_code, bsns_year, fs_div, sj_div, account_nm, "
            "amount, currency, rcept_no FROM financial_accounts "
            "WHERE corp_code = ANY(%s) AND bsns_year = ANY(%s) "
            "AND reprt_code = %s AND account_nm = ANY(%s)",
            (corp_codes, years, ANNUAL_REPORT, core_names))
        for (corp_code, year, fs_div, sj_div, account_nm, amount,
             currency, rcept_no) in cur.fetchall():
            entries.setdefault((corp_code, year), []).append({
                "fs_div": fs_div, "sj_div": sj_div,
                "account_nm": account_nm, "amount": amount,
                "currency": currency, "rcept_no": rcept_no})
    return has_cfs, entries


def fin_residual_status(conn, corp_code: str, year: int,
                        latest_rcept_no) -> dict[str, list[str]]:
    """적재 뒤 DB를 다시 조회해 핵심 계정이 실제로 찼는지 확인한다.

    upsert_financials의 반환값은 입력 행 수이지 실제 반영 행 수가
    아니다(오래된 접수번호 행은 WHERE 조건으로 거부될 수 있다).
    응답이 완전해도 DB에 결측·MAX 불일치가 남으면 partial로
    드러내기 위한 재조회다. 판정 기준은 fin_core_status 하나로
    DB 도출·API 응답과 같다.
    """
    has_cfs, entries = _fin_entries_from_db(conn, [corp_code], [year])
    return fin_core_status(entries.get((corp_code, year), []),
                           latest_rcept_no,
                           has_cfs=has_cfs.get((corp_code, year), False))


def fin_residual_missing(conn, corp_code: str, year: int,
                         latest_rcept_no) -> list[str]:
    status = fin_residual_status(conn, corp_code, year, latest_rcept_no)
    incomplete = set(status["missing"] + status["stale_only"]
                     + status["mismatch"])
    return [group[0] for group in CORE_ACCOUNT_GROUPS
            if group[0] in incomplete]


def fin_residual_detail(conn, corp_code: str, year: int,
                        latest_rcept_no):
    """적재 후 재조회 상태와 mismatch 상세(정합화 가능 여부)."""
    has_cfs, entries = _fin_entries_from_db(conn, [corp_code], [year])
    rows = entries.get((corp_code, year), [])
    picked = has_cfs.get((corp_code, year), False)
    return (fin_core_status(rows, latest_rcept_no, has_cfs=picked),
            fin_mismatch_detail(rows, latest_rcept_no, has_cfs=picked))


def reconcile_stale_core_variants(conn, corp_code: str, year: int,
                                  latest_rcept_no) -> list[tuple]:
    """mismatch를 일으킨 과거 계정명 변형 행만 정합화(삭제)한다.

    같은 fs_div·같은 sj_div에서 최신 접수를 반영한 변형 행
    (예: 영업이익 -10)이 있고, 다른 변형의 과거 행
    (영업이익(손실) 100)이 최신 금액보다 커서 credit_signals
    MAX(amount)가 과거 금액을 고를 때만 그 과거 행을 지운다
    (챗지피티 v3 H2). 불일치가 없는 과거 변형 행(금액이 같거나
    최신보다 작음)은 지우지 않는다. 최신 행끼리 금액이 충돌하면
    어느 쪽이 정본인지 알 수 없어 자동 삭제하지 않는다.

    DELETE 조건에는 판단에 쓴 기존 행 상태(rcept_no, amount,
    currency)를 그대로 포함하고, 대체 최신 행 존재를 같은
    문장의 EXISTS로 재검증해 동시 갱신으로 상태가 바뀌면
    지우지 않는다. sj_div가 다르거나 과거 행 접수번호가 없거나
    깨진 공존은 fin_mismatch_detail이 정합화 불가로 분류해
    여기서 건드리지 않는다.
    반환: 삭제한 (fs_div, sj_div, account_nm, amount, rcept_no)
    목록. 호출자는 commit/rollback을 책임진다.
    """
    has_cfs, entries_map = _fin_entries_from_db(
        conn, [corp_code], [year])
    entries = entries_map.get((corp_code, year), [])
    picked_cfs = has_cfs.get((corp_code, year), False)
    picked_fs = "CFS" if picked_cfs else "OFS"
    detail = fin_mismatch_detail(entries, latest_rcept_no,
                                 has_cfs=picked_cfs)
    deleted = []
    with conn.cursor() as cur:
        for group in CORE_ACCOUNT_GROUPS:
            info = detail.get(group[0])
            if not info or not info["reconciliable"]:
                continue
            rows = [e for e in entries
                    if e.get("fs_div") == picked_fs
                    and e.get("account_nm") in group
                    and e.get("amount") is not None
                    and e.get("currency") == "KRW"]
            fresh = [e for e in rows
                     if rcept_is_fresh(e.get("rcept_no"),
                                       latest_rcept_no)]
            blockers = [e for e in rows
                        if e["amount"] > info["newest_amount"]]
            for old in blockers:
                superseding = max(
                    (f for f in fresh
                     if f.get("sj_div") == old.get("sj_div")
                     and f.get("account_nm") != old.get("account_nm")
                     and f["rcept_no"] > old["rcept_no"]),
                    key=lambda f: f["rcept_no"])
                cur.execute(
                    "DELETE FROM financial_accounts "
                    "WHERE corp_code = %s AND bsns_year = %s "
                    "AND reprt_code = %s AND fs_div = %s "
                    "AND sj_div = %s AND account_nm = %s "
                    "AND rcept_no = %s "
                    "AND amount IS NOT DISTINCT FROM %s "
                    "AND currency = %s "
                    "AND EXISTS (SELECT 1 FROM financial_accounts f2 "
                    "WHERE f2.corp_code = %s AND f2.bsns_year = %s "
                    "AND f2.reprt_code = %s AND f2.fs_div = %s "
                    "AND f2.sj_div = %s AND f2.account_nm = %s "
                    "AND f2.rcept_no = %s "
                    "AND f2.amount IS NOT DISTINCT FROM %s "
                    "AND f2.currency = 'KRW')",
                    (corp_code, year, ANNUAL_REPORT, picked_fs,
                     old.get("sj_div"), old.get("account_nm"),
                     old.get("rcept_no"), old.get("amount"),
                     old.get("currency"),
                     corp_code, year, ANNUAL_REPORT, picked_fs,
                     superseding.get("sj_div"),
                     superseding.get("account_nm"),
                     superseding.get("rcept_no"),
                     superseding.get("amount")))
                if getattr(cur, "rowcount", 0):
                    deleted.append((picked_fs, old.get("sj_div"),
                                    old.get("account_nm"),
                                    old.get("amount"),
                                    old.get("rcept_no")))
    return deleted


def _target_tier(target) -> int:
    """우선순위 층. 후순위(low_priority)는 재무 stale-only와
    자동 정합화 불가 mismatch만 남은 대상이다. 감사의견
    stale은 현재 의견을 모르는 상태라 후순위가 아니다
    (클로드 v4 L-1)."""
    urgent = target["age_days"] >= RETRY_URGENT_AGE_DAYS
    low = bool(target.get("low_priority",
                          target.get("stale_only")))
    if urgent and not low:
        return 0
    if not low:
        return 1
    return 2 if urgent else 3


def _allocate_tier(cohorts, capacity: int) -> dict:
    """한 층 안에서 나이 집단별로 기업 수에 비례해 배분한다.

    cohorts: [(key, age, size)]. 집단마다 최소 1건을 보장하고
    (용량이 집단 수보다 적으면 나이 많은 집단부터), 나머지는
    기업 수 비례로 나누되 소수 나머지가 큰 집단부터 1건씩
    준다(동률이면 나이 많은 집단 우선). 작은 집단이 몫을 다
    못 쓰면 남은 용량은 다른 집단으로 돌린다.
    """
    result = {key: 0 for key, _age, _size in cohorts}
    active = [(key, age, size) for key, age, size in cohorts
              if size > 0]
    if capacity <= 0 or not active:
        return result
    if capacity < len(active):
        for key, _age, _size in sorted(active, key=lambda c: -c[1]):
            if capacity <= 0:
                break
            result[key] = 1
            capacity -= 1
        return result
    for key, _age, _size in active:
        result[key] = 1
    remaining = capacity - len(active)
    while remaining > 0:
        room = [c for c in active if result[c[0]] < c[2]]
        if not room:
            break
        total = sum(size for _key, _age, size in room)
        shares = []
        given = 0
        for key, age, size in room:
            raw = remaining * size / total
            floor = int(raw)
            add = min(floor, size - result[key])
            result[key] += add
            given += add
            shares.append((key, age, raw - floor))
        leftover = remaining - given
        for key, _age, _frac in sorted(
                shares, key=lambda item: (-item[2], -item[1])):
            if leftover <= 0:
                break
            size = next(size for k, _a, size in room if k == key)
            if result[key] < size:
                result[key] += 1
                leftover -= 1
        if leftover == remaining:
            break
        remaining = leftover
    return result


def _allocate_cohorts(cohorts: dict, capacity: int) -> dict:
    """층 순서대로 배분하되 후순위 층에 최소 몫을 보장한다.

    cohorts: {key: (tier, age, size)}. 진짜 결측 층(0·1)이
    상한을 다 써도 후순위 층(2·3)이 전체 구간 0회 선택이
    되지 않게 RETRY_LOW_PRIORITY_RESERVE건을 남겨 둔다.
    진짜 결측이 그만큼 쓰지 않으면 후순위가 남은 용량을
    전부 받는다.
    """
    result = {key: 0 for key in cohorts}
    tiers: dict[int, list] = {}
    for key, (tier, age, size) in cohorts.items():
        tiers.setdefault(tier, []).append((key, age, size))
    low_total = sum(size for tier, _age, size in cohorts.values()
                    if tier >= 2)
    true_total = sum(size for tier, _age, size in cohorts.values()
                     if tier < 2)
    reserve = min(RETRY_LOW_PRIORITY_RESERVE, low_total, capacity) \
        if low_total and true_total else 0
    used = 0
    for tier in (0, 1, 2, 3):
        if tier not in tiers:
            continue
        budget = capacity - used
        if tier < 2:
            budget = min(budget, capacity - reserve - used)
        allocation = _allocate_tier(tiers[tier], max(0, budget))
        result.update(allocation)
        used += sum(allocation.values())
    return result


def _cohort_map(targets) -> dict:
    """(후순위 여부, 나이) -> (층, 나이, 기업 수)."""
    cohorts: dict[tuple, tuple] = {}
    for target in targets:
        low = bool(target.get("low_priority",
                              target.get("stale_only")))
        key = (low, target["age_days"])
        tier, age, size = cohorts.get(
            key, (_target_tier(target), target["age_days"], 0))
        cohorts[key] = (tier, age, size + 1)
    return cohorts


def _retry_home_slot(target) -> int:
    """기업 고정 슬롯(0..22, 예정일 수와 같다).

    corp_code 숫자값의 23 나머지를 쓴다. corp_code는 순차
    부여되는 식별자라 연속 코드 집단에서는 슬롯 크기가
    거의 균등하고, 성공한 기업이 집단에서 빠져도 남은
    기업의 슬롯은 바뀌지 않는다. 다만 홈 슬롯만으로는
    무작위 코드·실행 누락·복수 접수일 집단에서 미선택이
    남았다(챗지피티 v4 H1, 클로드 v4 M-1). 그래서 슬롯은
    시도 이력이 동률일 때의 순서로만 쓰고, 미시도 우선이
    선택 순서를 결정한다. 숫자가 아닌 코드는 해시로
    떨어뜨린다.
    """
    corp = str(target.get("corp_code") or "")
    if corp.isascii() and corp.isdecimal():
        return int(corp) % len(RETRY_DUE_DAYS)
    digest = hashlib.sha256(corp.encode()).digest()
    return int.from_bytes(digest[:8], "big") % len(RETRY_DUE_DAYS)


def _retry_slot_position(target) -> float:
    """슬롯 안 고정 순서(해시). 집단 구성 변화에 불변이다."""
    key = f"{target.get('corp_code')}:{target.get('year')}"
    digest = hashlib.sha256(key.encode()).digest()
    return int.from_bytes(digest[:8], "big") / 2**64


def _endpoint_attempt_count(target, endpoint: str) -> int:
    """엔드포인트별 유효 시도 횟수(실제 기록+옛 초안 대리값).

    load_retry_attempts가 읽은 대상은 audit_attempt_count·
    fin_attempt_count·legacy_attempt_count를 항상 가진다.
    옛 초안 표에서 온 행은 전체 횟수만 있고 어느
    엔드포인트를 불렀는지 알 수 없다. 예전에는 전체 횟수를
    양쪽 대리값으로 쓰다가, 한쪽 기록이 한 번 붙는 순간
    (전체 10·0/0 → 재무 1) 실제 기록으로 취급해 다른 쪽이
    미시도(0)로 둔갑했다(클로드 v7 L-2). 이제 대리값은
    legacy_attempt_count에 따로 보존돼(022 백필 또는 기록
    SQL의 전이 시점 확정) 실제 기록과 섞여도 양쪽에
    그대로 더해진다: 위 예는 감사 10·재무 11로 읽힌다.
    대리값이 실제 엔드포인트별 옛 횟수(각각 0..전체)의
    상한이라는 설명은 하루에 엔드포인트당 최대 1회만
    호출했다는 전제에서만 성립한다(챗지피티 v8 L2).
    전체 attempt_count는 하루 한 번만 늘어나므로, 같은
    날 중복 호출(재실행·동시 실행)이 있었으면 실제 옛
    횟수가 전체 횟수·대리값을 넘어 유효 횟수를
    과소평가할 수 있고 그 초과분은 전체 횟수로 bounded
    되지 않는다. 전제가 성립하면 과대평가 방향으로만
    왜곡된다. 어느 쪽이든 전체>0이면 대리값>0이라
    시도한 적 있는 엔드포인트가 미시도(0)로 둔갑하지는
    않는다. 실제 기록이 쌓일수록 대리값의 상대 비중은
    줄고, 정정 접수가 오면 새 행이라 대리값도 사라진다.
    legacy 값이 없고 양쪽 0·전체>0인 행(백필
    전)은 전체 횟수를 대리값으로 본다. 이미 전이돼 한쪽만
    기록이 붙은 옛 행은 대리값을 복원할 수 없어 그쪽
    과소평가가 전이 시점 전체 횟수 이하로 남는다.
    전체 횟수만 있는 대상(엔드포인트 값 없음)은 전체
    횟수로 대신한다. 깨진 값은 0회로 본다.
    """
    def parse(raw) -> int:
        try:
            return max(0, int(raw or 0))
        except (TypeError, ValueError):
            return 0

    audit = target.get("audit_attempt_count")
    fin = target.get("fin_attempt_count")
    if audit is None or fin is None:
        return parse(target.get("attempt_count"))
    legacy = parse(target.get("legacy_attempt_count"))
    if legacy == 0 and parse(audit) == 0 and parse(fin) == 0:
        legacy = parse(target.get("attempt_count"))
    return parse(audit if endpoint == "audit" else fin) + legacy


def _needed_endpoint_counts(target) -> list[int]:
    """대상이 필요로 하는 엔드포인트의 유효 시도 횟수 목록."""
    needed = []
    if target.get("need_audit", True):
        needed.append(_endpoint_attempt_count(target, "audit"))
    if target.get("need_fin", True):
        needed.append(_endpoint_attempt_count(target, "fin"))
    if not needed:
        needed = [_endpoint_attempt_count(target, "audit")]
    return needed


def _unrecorded_needed_endpoints(target) -> tuple[str, ...]:
    """필요한데 유효 시도 횟수가 0인 엔드포인트 목록.

    unrecorded_old 후보 판정용이다(챗지피티 v8 L1). 전체
    attempt_count만 보면 이전 실행에서 한쪽만 기록된
    대상(전체 1·감사 0·재무 1)이 후보에서 빠져, 이번
    실행에서 감사 기록이 실패해도 잔여 경보가 생략됐다.
    필요 없는 엔드포인트의 0은 후보 사유가 아니다.
    """
    return tuple(
        endpoint for endpoint in ("audit", "fin")
        if target.get(f"need_{endpoint}", True)
        and _endpoint_attempt_count(target, endpoint) == 0)


def _attempt_order_key(target):
    """시도 이력 정렬 키: 덜 받은 대상이 먼저다.

    키는 (완전 미시도 여부, 필요한 횟수의 최솟값, 필요한
    횟수의 합계, 마지막 시도일)이다. 설계 근거는 두 반례를
    동시에 막는 것이다.

    (1) 한쪽만 반복해 건너뛴 대상이 전체 횟수 동률에
    가려지는 반례(v6 공통 지적): 앞 3개는 한쪽 반복 장애·
    다른 쪽 013, 4번째는 장애 쪽 호출 0회·다른 쪽 013이면
    전체 횟수는 넷 다 같다. 최솟값이 이를 가른다. 4번째
    최솟값 0이 앞 3개의 최솟값 1 이상보다 작아 먼저 온다.
    양방향 23일 테스트가 4번째 호출 22회를 고정한다.

    (2) -max(다른 쪽 많이 불린 쪽 우선)가 시간 예산과
    결합한 완전 미시도 기아(챗지피티 v7 H1): A(감사 10·
    재무 0)는 키 (0, -10)이라 B(0, 0)보다 항상 먼저였고,
    A 감사 호출이 예산을 소진하면 A 재무와 B 전체가 매번
    생략돼 A 감사만 늘어 고착됐다. 그래서 다른 쪽 우대를
    버리고 합계가 작은 쪽을 앞세운다. 완전 미시도(B)는
    별도 우선순위(키 첫 원소 0)로 A보다 먼저이고, 최솟값이
    같은 대상끼리는 지금까지 받은 총서비스가 적은 쪽이
    먼저라 한쪽만 반복해 받은 대상이 예산을 독점하지
    못한다. 굶은 엔드포인트가 있는 대상(A, 최솟값 0)은
    양쪽 다 받은 대상(C(1, 1))보다 여전히 먼저지만, 기업
    내부 실행 순서(_retry_endpoint_order)가 덜 부른
    엔드포인트를 먼저 불러 그날 최솟값이 실제로 늘어나므로
    다음 날에는 A가 뒤로 간다. 정렬만으로 최솟값이 영원히
    0에 머무는 고착이 생기지 않는다.

    대가(정직하게 기록): 한쪽이 오래 굶은 대상(0, 23)은
    완전 미시도(0, 0)보다 뒤다. v6 단위 기대값(굶은 쪽이
    미시도보다 먼저)은 이 설계로 바뀌었다. 굶은 대상은
    양쪽 다 1회 이상 받은 대상보다는 여전히 먼저이고,
    완전 미시도 기업이 계속 새로 들어오는 조건에서는
    뒤로 밀릴 수 있으나 그 사실은 deferred·partial로
    드러난다. 필요 없는 엔드포인트 횟수는 키에 넣지
    않는다. last_attempt_on은 전체 기준이라 동률
    해소용으로만 쓴다(엔드포인트별 마지막 시도일은 표에
    없다).
    """
    needed = _needed_endpoint_counts(target)
    last = target.get("last_attempt_on")
    last_key = last.isoformat() if hasattr(last, "isoformat") \
        else (str(last) if last else "")
    completely_unattempted = 0 if max(needed) == 0 else 1
    return (completely_unattempted, min(needed), sum(needed),
            last_key)


def _retry_endpoint_order(target) -> list[str]:
    """재시도 대상 내부 실행 순서: 덜 부른 엔드포인트 먼저.

    정렬 키만으로는 기업 내부 고착을 못 막는다(챗지피티
    v7 H1): A(감사 10·재무 0)가 실행되면 감사부터 불러
    예산을 소진하고 재무는 매번 생략돼 재무 횟수가 0에
    머물렀다. 덜 부른 쪽을 먼저 부르면 굶은 엔드포인트가
    비싼 호출보다 먼저 기회를 받고, 그날 최솟값이 늘어
    다음 날 정렬에서도 뒤로 간다. 동률이면 감사의견
    먼저다(차단 신호를 재무보다 먼저 받는 기존 순서).
    창 안 수집에는 적용하지 않는다(감사의견 전체를 먼저
    받는 기존 순서를 유지한다).
    """
    endpoints = []
    if target.get("need_audit", True):
        endpoints.append("audit")
    if target.get("need_fin", True):
        endpoints.append("fin")
    if not endpoints:
        endpoints = ["audit"]
    return sorted(
        endpoints,
        key=lambda endpoint: (
            _endpoint_attempt_count(target, endpoint),
            0 if endpoint == "audit" else 1))


def select_due_targets(due, today: date, context=None):
    """상한 안에서 이번 실행에 시도할 대상을 고른다(기아 방지).

    우선순위 층: 진짜 결측 만료 임박 → 진짜 결측 → 후순위
    만료 임박 → 후순위. 후순위(재무 stale-only, 자동 정합화
    불가 mismatch만 남은 대상)에는 최소 몫
    (RETRY_LOW_PRIORITY_RESERVE) 배분 규칙이 있지만, 이는
    그날 배분 몫의 하한 규칙일 뿐 전 기업 선택 보장이
    아니다: 후순위 규모가 몫×예정일수를 넘거나 층 사이
    경합에서 밀리면 일부는 deferred·expired partial로
    남는다(챗지피티 v6 L2). 감사의견 stale은 후순위가
    아니다.

    층 안 배분은 집단 균등이 아니라 기업 수 비례다(최소 보장
    포함). 균등 배분은 하루 차이로 접수된 800+100 집단에서
    큰 집단이 하루 25건씩만 받아 용량 안에서 끝나는데도
    미선택이 남았다(클로드 v3 M-B, 챗지피티 v3 H1).

    집단 안 선택은 시도 이력이 먼저다(챗지피티 v4 H1,
    클로드 v4 M-1). 이때 횟수는 전체 attempt_count가
    아니라 대상이 필요로 하는 엔드포인트별 횟수다(v6
    공통 지적, _attempt_order_key 참조): 한쪽만 반복해
    건너뛴 대상이 전체 횟수 동률에 가려지지 않는다.
    정렬 키는 (완전 미시도, 최솟값, 합계, 마지막 시도일)
    이다(챗지피티 v7 H1: 예전 -max 우대는 시간 예산과
    결합해 완전 미시도 기업을 굶겼다). 홈 슬롯
    (_retry_home_slot) 순서는 이력이 동률일 때만 쓴다.

    실행 순서는 층이 먼저고 층 안에서는 시도 이력이
    먼저다(챗지피티 v5 H1, 클로드 v6 M-2). 배정량이
    집단 크기 이상이라 전원이 선택되는 집단에서도 이력
    정렬을 생략하지 않는다. 집단을 합친 뒤에는 만료
    임박 층(나이 90일 안팎, 이미 여러 번 시도했을 수
    있다)이 나이 3일 미시도 기업 뒤로 밀리지 않게 층을
    먼저 놓고, 같은 층 안에서는 필요한 엔드포인트를
    적게 부른 기업이 먼저 실행된다. 선택만 되고 실행
    순서 뒤쪽에서 시간 예산·차단기에 반복해 걸리면 실제
    호출은 0회인 채 기아가 재발하기 때문이다.

    보장 범위(챗지피티 v5 L3·v6 L2, 실제 보장만 적는다):
    이 함수가 보장하는 것은 정렬 규칙뿐이다. 시도 이력
    표(022)가 정상 적용·기록될 때, 같은 층 안에서는
    완전 미시도 대상이 먼저, 그다음 필요한 엔드포인트
    최솟값·합계가 작은 대상이 먼저 선택·실행되고, 만료
    임박 층이 일반 층보다 먼저 실행된다. 기업 내부에서는
    덜 부른 엔드포인트를 먼저 부른다
    (_retry_endpoint_order, 챗지피티 v7 H1).
    전 기업이 최소 1회 선택·호출되는지는 층·집단별
    배분 몫의 누적, 실행 누락, 그날 시간 예산·차단기가
    정하므로 보장하지 않는다. 예산이 매 실행 첫 호출
    전에 소진되거나 해당 엔드포인트 차단기가 계속 열려
    있으면 호출은 일어나지 않고, 그 사실은
    retry_time_budget_exceeded·retry_skipped_circuit_open
    partial로 드러난다.

    한계(정직하게 기록): 용량 자체가 부족하면(배분 몫 합 <
    기업 수) 일부는 만료까지 선택되지 않고 deferred·
    expired partial로 드러난다. 시도 이력이 유실·초기화되면
    순서만 홈 슬롯으로 떨어지고, 그 사실은 호출자가
    partial로 드러낸다. context와 today는 호출자 호환용이다.
    반환: (selected, deferred)
    """
    cohorts = _cohort_map(due)
    allocation = _allocate_cohorts(cohorts,
                                   MAX_RETRY_TARGETS_PER_RUN)
    members: dict[tuple, list] = {}
    for target in due:
        low = bool(target.get("low_priority",
                              target.get("stale_only")))
        members.setdefault((low, target["age_days"]), []).append(target)
    selected: list = []
    deferred: list = []
    slot_count = len(RETRY_DUE_DAYS)
    for key, cohort in members.items():
        take = allocation.get(key, 0)
        if take <= 0:
            deferred.extend(cohort)
            continue
        if take >= len(cohort):
            # 전원 선택이어도 실행 순서는 이력 우선이다(v5 H1).
            # 정렬을 생략하면 입력 앞쪽의 반복 장애 기업이
            # 시간 예산·차단기를 먼저 소진해 뒤쪽 미시도
            # 기업이 실제 호출 0회로 남는다. 안정 정렬이라
            # 이력이 동률이면 입력 순서를 유지한다.
            selected.extend(sorted(cohort, key=_attempt_order_key))
            continue
        age = key[1]
        attempt = min(attempt_index(age), slot_count - 1)
        # 슬롯별 크기와 슬롯 안 순위(고정 순서 기준)를 구한다.
        by_slot: dict[int, list] = {}
        for target in cohort:
            by_slot.setdefault(_retry_home_slot(target),
                               []).append(target)
        slot_rank: dict[int, int] = {}
        for slot_members in by_slot.values():
            slot_members.sort(key=_retry_slot_position)
            for rank, target in enumerate(slot_members):
                slot_rank[id(target)] = rank
        home_size = len(by_slot.get(attempt, []))
        fill = max(1, take - home_size)

        def order_key(target, attempt=attempt, take=take,
                      by_slot=by_slot, slot_rank=slot_rank,
                      fill=fill):
            slot = _retry_home_slot(target)
            rank = slot_rank[id(target)]
            if slot == attempt:
                return (0, 0, rank)
            if attempt >= slot_count - 3:
                # 만료 임박 3일: 슬롯을 3으로 나눈 나머지가
                # 같은 집단을 채워 남은 날마다 다른 기업을
                # 고른다(늦게 들어온 집단 포함).
                group = attempt - (slot_count - 3)
                if slot % 3 == group:
                    return (1, slot, rank)
                return (2, (slot - group) % 3, slot, rank)
            slot_size = len(by_slot[slot])
            if rank >= take:
                # 그날 몫을 넘치는 꼬리. 지난 슬롯의 밀린
                # 꼬리를 먼저, 앞으로 올 슬롯의 꼬리는 미리
                # 선택한다. 꼬리 안 순서는 예정일마다 회전시켜
                # 같은 꼬리만 반복 선택되지 않게 한다.
                overflow = slot_size - take
                tail_order = ((slot_size - 1 - rank)
                              - attempt * fill) % overflow
                if slot < attempt:
                    return (1, slot, tail_order)
                return (2, slot, tail_order)
            # 남은 몫은 반대쪽 슬롯부터 채우되, 채움 시작
            # 슬롯을 하루 채움 폭만큼 전진시켜 연속한 날의
            # 채움이 같은 기업만 반복하지 않게 한다(상한에
            # 가까운 작은 집단에서 deferred가 다음 날
            # 선택되는 조건).
            fill_slots = max(
                1, round(fill * slot_count / len(cohort)))
            fill_start = (attempt * fill_slots
                          + slot_count // 2) % slot_count
            return (3, (slot - fill_start) % slot_count,
                    -_retry_slot_position(target))

        ordered = sorted(
            cohort,
            key=lambda target: (_attempt_order_key(target),
                                order_key(target)))
        selected.extend(ordered[:take])
        deferred.extend(ordered[take:])
    # 집단 합친 뒤 실행 순서는 층 먼저, 층 안에서는 이력
    # 우선이다(v5 H1, 클로드 v6 M-2). 만료 임박 층이 나이
    # 3일 미시도 기업 뒤로 밀려 만료되지 않게 하고, 같은
    # 층에서는 앞 집단이 시간 예산을 반복 소진해도 뒤
    # 집단의 덜 시도한 기업이 먼저 실행돼 실제 호출
    # 기회를 받는다. 안정 정렬이라 층·이력이 동률이면
    # 집단·입력 순서를 유지한다.
    selected.sort(key=lambda target: (_target_tier(target),
                                      _attempt_order_key(target)))
    return selected, deferred


def expired_key_lines(expired) -> list[str]:
    """만료 전체 목록을 stdout에 남길 줄들(정렬됨, 절단 없음)."""
    keys = sorted((t["corp_code"], t["year"]) for t in expired)
    return [f"retry_expired {corp} {year}" for corp, year in keys]


def retry_budget_exceeded(started_monotonic: float,
                          now_monotonic: float) -> bool:
    return now_monotonic - started_monotonic > RETRY_TIME_BUDGET_SECONDS


def window_budget_exceeded(started_monotonic: float,
                           now_monotonic: float) -> bool:
    return now_monotonic - started_monotonic > WINDOW_TIME_BUDGET_SECONDS


def api_response_kind(data) -> str:
    """API 응답 분류: ok(000) / no_data(013) / error / not_dict.

    013 무자료는 API가 살아 있다는 응답이라 장애와 구분한다.
    그 외 status(한도 초과·서비스 오류·키 오류 등)는 장애
    응답으로 연속 실패 차단기에 센다.
    """
    if not isinstance(data, dict):
        return "not_dict"
    status = data.get("status")
    if status == "000":
        return "ok"
    if status == "013":
        return "no_data"
    return "error"


def record_rollback(conn, failed: list, context: str):
    """rollback 실패를 크래시 없이 partial로 기록하고 오류를 돌려준다.

    연결 끊김으로 rollback 자체가 던지면 DB 상태가 불명하므로
    success로 숨기지 않고 failed에 남긴다. 호출자는 오류가
    있으면 그 연결을 후속 업무 트랜잭션에 재사용하지 않아야
    한다(챗지피티 v3 H3, 클로드 v3 M-C).
    """
    error = safe_rollback(conn)
    if error is not None:
        failed.append(["rollback_failed", context, str(error)[:200]])
    return error


def retry_attempt_table_exists(conn) -> bool:
    """시도 이력 표(pending 022) 적용 여부. 적용 전에도 도출과
    수집은 돌고, 순서만 홈 슬롯으로 떨어진다(이중 경로)."""
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass('public.retry_attempts')")
        row = cur.fetchone()
        return bool(row) and row[0] is not None


def load_retry_attempts(conn, corp_codes, years):
    """시도 이력을 정렬 힌트로 읽는다. 반환: (상태, 이력 dict).

    상태: "ok" / "missing_table"(022 미적용) / "load_failed".
    이력은 대상 존재를 결정하지 않으므로, 읽기에 실패해도
    도출을 죽이지 않고 빈 이력으로 떨어진다. 호출자는 그
    사실을 partial로 드러내야 한다(조용한 누락 방지).
    이력 키는 (corp_code, bsns_year, latest_rcept_no)다.
    정정 접수가 오면 접수번호가 바뀌어 새 주기로 센다.
    값은 (attempt_count, last_attempt_on, audit_attempt_count,
    fin_attempt_count, legacy_attempt_count)다. 정렬은 전체
    횟수가 아니라 대상이 필요로 하는 엔드포인트별 횟수를
    쓴다(v6 공통 지적): 전체 횟수만 읽으면 한쪽만 반복해
    건너뛴 대상이 동률에 가려진다. legacy_attempt_count는
    옛 초안 행의 대리값(어느 엔드포인트를 불렀는지 모르는
    전체 횟수)을 실제 기록과 구분해 보존한 값이다(클로드
    v7 L-2, _endpoint_attempt_count 참조).
    기존 테이블 재사용 검토: collection_runs.error_message는
    절단되는 실행 단위 JSON이라 기업별 이력을 복원할 수 없고,
    audit_opinions·financial_accounts의 collected_at은 성공
    적재 때만 갱신돼 실패 시도를 남기지 못한다. 그래서
    전용 표가 필요하다(audit.md v4 절).
    """
    try:
        if not retry_attempt_table_exists(conn):
            return "missing_table", {}
        with conn.cursor() as cur:
            cur.execute(
                "SELECT corp_code, bsns_year, latest_rcept_no, "
                "attempt_count, last_attempt_on, "
                "audit_attempt_count, fin_attempt_count, "
                "legacy_attempt_count "
                "FROM retry_attempts "
                "WHERE corp_code = ANY(%s) AND bsns_year = ANY(%s)",
                (corp_codes, years))
            rows = cur.fetchall()
    except Exception:
        # 실패한 트랜잭션을 정리해 후속 도출 쿼리가 살게 한다.
        # 이 시점에는 커밋 안 된 업무 쓰기가 없다(도출은 읽기만).
        safe_rollback(conn)
        return "load_failed", {}
    attempts = {}
    for (corp_code, year, rcept_no, count, last_on,
         audit_count, fin_count, legacy_count) in rows:
        key = (str(corp_code).strip(), year,
               str(rcept_no).strip() if rcept_no else rcept_no)
        attempts[key] = (count, last_on, audit_count, fin_count,
                         legacy_count)
    return "ok", attempts


def record_retry_attempt(conn, target, today: date,
                         endpoint: str | None = None) -> None:
    """재시도 API 호출 직전에 시도 이력을 남긴다(정렬 힌트).

    호출자가 commit한다. 기록 실패는 호출자가 partial로
    드러내고 수집은 계속한다. 이력이 없어도 대상 도출은
    disclosures·결측 상태에서 그대로 되므로, 기록 유실이
    대상 소실로 이어지지 않는다.

    endpoint("audit"/"fin")를 주면 엔드포인트별 시도 횟수도
    센다(클로드 v5 L-4). 전체 attempt_count는 하루에 한 번만
    늘어난다: 같은 날 동시 실행·재실행이 같은 기업을 중복
    선택해도 정렬 힌트가 부풀지 않게 하기 위해서다(챗지피티
    v5 M2 최소 수정). last_attempt_on은 GREATEST로 유지해
    과거 날짜 기록이 마지막 시도일을 되돌리지 못하고,
    first_attempt_on은 LEAST로 유지한다. 엔드포인트별 횟수는
    동시 실행 중복 호출까지 셀 수 있다. 동시 실행 자체를
    막는 advisory lock은 설계 검토 후속이다(audit.md v6 절:
    단일 워크플로 전제, 수동 실행 겹침 허용 시에만 필요).

    옛 초안 행(전체 횟수만 있고 엔드포인트 기록이 0/0)에
    첫 실제 기록이 붙을 때는 전체 횟수를
    legacy_attempt_count로 확정해 보존한다(클로드 v7 L-2).
    확정하지 않으면 한쪽 기록이 붙는 순간 다른 쪽이
    미시도(0)로 둔갑한다. 이미 legacy 값이 있으면 그대로
    둔다. 대리값이 실제 옛 횟수의 상한이라는 설명은
    하루 엔드포인트당 최대 1회 호출 전제에서만 성립한다:
    전체 횟수는 하루 한 번만 늘어나므로 같은 날 중복
    호출이 있었으면 실제 횟수가 대리값을 넘을 수 있다
    (챗지피티 v8 L2, _endpoint_attempt_count 참조).
    """
    audit_inc = 1 if endpoint == "audit" else 0
    fin_inc = 1 if endpoint == "fin" else 0
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO retry_attempts "
            "(corp_code, bsns_year, latest_rcept_no, attempt_count, "
            "audit_attempt_count, fin_attempt_count, "
            "legacy_attempt_count, "
            "first_attempt_on, last_attempt_on) "
            "VALUES (%s, %s, %s, 1, %s, %s, 0, %s, %s) "
            "ON CONFLICT (corp_code, bsns_year, latest_rcept_no) "
            "DO UPDATE SET attempt_count = "
            "retry_attempts.attempt_count + CASE WHEN "
            "retry_attempts.last_attempt_on < EXCLUDED.last_attempt_on "
            "THEN 1 ELSE 0 END, "
            "legacy_attempt_count = CASE WHEN "
            "retry_attempts.legacy_attempt_count = 0 "
            "AND retry_attempts.audit_attempt_count = 0 "
            "AND retry_attempts.fin_attempt_count = 0 "
            "AND retry_attempts.attempt_count > 0 "
            "THEN retry_attempts.attempt_count "
            "ELSE retry_attempts.legacy_attempt_count END, "
            "audit_attempt_count = "
            "retry_attempts.audit_attempt_count "
            "+ EXCLUDED.audit_attempt_count, "
            "fin_attempt_count = "
            "retry_attempts.fin_attempt_count "
            "+ EXCLUDED.fin_attempt_count, "
            "first_attempt_on = LEAST("
            "retry_attempts.first_attempt_on, "
            "EXCLUDED.first_attempt_on), "
            "last_attempt_on = GREATEST("
            "retry_attempts.last_attempt_on, "
            "EXCLUDED.last_attempt_on)",
            (target["corp_code"], target["year"],
             target["row"].get("rcept_no"), audit_inc, fin_inc,
             today, today))


def find_retry_targets(conn, today: date, exclude_keys,
                       has_audit_table: bool):
    """창 밖 사업보고서 중 감사의견·재무가 결측인 대상을 도출한다.

    반환: (due, waiting, expired, deferred, audit_unchecked)
    - due: 이번 실행에서 시도할 대상(상한·순환 적용)
    - waiting: 예정일 전 결측
    - expired: 재시도 기간(92일)을 넘겨 API를 부르지 않는 결측(정렬됨)
    - deferred: 상한 초과
    - audit_unchecked: 감사의견 표(014)가 없어 의견을 확인할 수 없는
      창 밖 사업보고서 전체. 재무가 완전해도 이 사실이 success로
      묻히지 않게 호출자가 partial로 드러낸다. 표가 있으면 빈 목록.
    어느 쪽이든 결측·미확인이 남아 있으면 partial이다.

    정정 최신성: 기존 의견과 완전한 재무가 있어도 저장된
    접수번호가 최신 정정 접수번호에 못 미치면 재수집 대상이다.
    차단 의견 행도 최신 정정을 반영하지 못했으면 대상으로
    드러낸다(클로드 v3 재검수 M2: disclaimer 뒤 [기재정정]이
    창 안에서 실패하면 대상·partial이 0건이라 조용히 success가
    됐다). 다만 최신 정정을 반영했다고 증명하지 못하는
    비차단 응답이 차단을 해제하지 못하는 가드는 그대로다.
    [첨부추가]·[첨부정정]만 있는 접수는 본문이 그대로라
    나이·최신성 판정에서 제외한다(is_attachment_only_annual).
    """
    since = today - timedelta(days=RETRY_LOOKBACK_DAYS)
    with conn.cursor() as cur:
        # SQL은 넓게 거르고 최종 판정은 ANNUAL_RE에 맡긴다. 예전
        # LIKE '%사업보고서 (%'는 공백 없는 "사업보고서(2026.12)"를
        # 놓쳤다(클로드·챗지피티 검수 지적).
        cur.execute(
            "SELECT corp_code, corp_name, stock_code, report_nm, "
            "rcept_no, rcept_dt FROM disclosures "
            "WHERE rcept_dt >= %s AND rcept_dt <= %s "
            "AND stock_code IS NOT NULL "
            "AND report_nm LIKE '%%사업보고서%%'",
            (since, today))
        disclosure_rows = cur.fetchall()
    latest: dict[tuple, dict] = {}
    for corp_code, corp_name, stock_code, report_nm, rcept_no, rcept_dt in disclosure_rows:
        year = annual_year(report_nm)
        if year is None or year > today.year:
            continue
        if is_attachment_only_annual(report_nm):
            # 첨부만 바뀐 접수는 본문 최신 접수를 바꾸지 않는다.
            continue
        if isinstance(rcept_dt, str):
            try:
                rcept_dt = date.fromisoformat(rcept_dt)
            except ValueError:
                continue
        if not isinstance(rcept_dt, date):
            continue
        key = (corp_code, year)
        if key in exclude_keys:
            continue
        row = {"corp_code": corp_code, "corp_name": corp_name,
               "stock_code": stock_code, "report_nm": report_nm,
               "rcept_no": rcept_no, "rcept_dt": rcept_dt}
        prior = latest.get(key)
        if prior is None or _rcept_key(rcept_no) > _rcept_key(
                prior["rcept_no"]):
            latest[key] = row
    if not latest:
        return [], [], [], [], []
    corp_codes = sorted({corp for corp, _ in latest})
    years = sorted({year for _, year in latest})
    audit_rows: dict[tuple, tuple] = {}
    with conn.cursor() as cur:
        if has_audit_table:
            cur.execute(
                "SELECT corp_code, bsns_year, opinion_class, rcept_no "
                "FROM audit_opinions WHERE corp_code = ANY(%s) "
                "AND bsns_year = ANY(%s)", (corp_codes, years))
            for corp_code, year, opinion_class, rcept_no in cur.fetchall():
                audit_rows[(corp_code, year)] = (opinion_class, rcept_no)
    has_cfs, fin_entries = _fin_entries_from_db(conn, corp_codes, years)
    # 시도 이력은 정렬 힌트만이다. 표가 없거나 읽기에 실패해도
    # 도출은 계속하고, 상태는 대상에 붙여 호출자가 partial로
    # 드러낸다(022 적용 전후 이중 경로).
    attempt_state, attempts = load_retry_attempts(
        conn, corp_codes, years)
    due, waiting, expired, audit_unchecked = [], [], [], []
    for (corp_code, year), row in latest.items():
        age = (today - row["rcept_dt"]).days
        if not has_audit_table:
            audit_unchecked.append(
                {"corp_code": corp_code, "year": year, "row": row,
                 "need_audit": False, "need_fin": False,
                 "age_days": age})
        opinion_class, stored_rcept = audit_rows.get(
            (corp_code, year), (None, None))
        # other(판정 불가)는 의견이 사실상 없는 상태라 재시도 대상이다.
        # 저장 접수번호가 최신 정정에 못 미치거나 없거나 깨졌으면
        # 차단 의견 행도 재수집 대상이다. 재수집 응답이 최신
        # 정정을 증명하지 못하면 upsert 가드가 차단을 해제하지
        # 않으므로, 대상으로 드러내는 것과 강등 방지는 양립한다.
        audit_missing = has_audit_table \
            and opinion_class in (None, "other")
        audit_stale = has_audit_table and not audit_missing \
            and not rcept_is_fresh(stored_rcept, row["rcept_no"])
        need_audit = audit_missing or audit_stale
        fin_status = fin_core_status(
            fin_entries.get((corp_code, year), []), row["rcept_no"],
            has_cfs=has_cfs.get((corp_code, year), False))
        fin_missing = bool(fin_status["missing"]
                           or fin_status["mismatch"])
        fin_stale = bool(fin_status["stale_only"]) and not fin_missing
        need_fin = fin_missing or fin_stale
        if not need_audit and not need_fin:
            continue
        # 자동 정합화 불가 mismatch(sj_div 다름, 과거 행 접수번호
        # 깨짐, 최신 행 금액 충돌)는 재수집으로 고쳐지지 않아
        # 일반 결측과 구분한다(챗지피티 v3 M1). 채점 SQL·모델은
        # 바꾸지 않고, 수동 정리 전까지 partial로 드러낸다.
        mismatch_detail = fin_mismatch_detail(
            fin_entries.get((corp_code, year), []), row["rcept_no"],
            has_cfs=has_cfs.get((corp_code, year), False)) \
            if fin_status["mismatch"] else {}
        unreconciliable = [name for name, info
                           in mismatch_detail.items()
                           if not info["reconciliable"]]
        reconciliable = [name for name, info
                         in mismatch_detail.items()
                         if info["reconciliable"]]
        # stale_only: 필요한 항목이 전부 "값은 있는데 접수번호만
        # 옛것"인 대상. partial 사유를 분리한다. API 정정
        # 접수번호 실측 필요성은 그대로다.
        stale_only = not audit_missing and not fin_missing
        # 후순위 층: 남은 필요가 재무 stale-only나 자동 정합화
        # 불가 mismatch뿐인 대상. 감사의견 stale(clean 포함)은
        # 정정 뒤 현재 의견을 모르는 상태라 후순위 층에 넣지
        # 않는다(클로드 v4 L-1: stale clean 뒤에 disclaimer
        # 정정이 숨어 있을 수 있다). 재수집으로 해결되지 않는
        # 상태가 진짜 결측 상한을 과도하게 소모하지 않게 하되,
        # 최소 몫을 배분한다. 실제 선택·호출은 시도 이력
        # 표(022) 기록 상태와 층·집단별 배분 몫 누적·예산·
        # 차단기에 달려 있어 보장하지 않는다
        # (select_due_targets 설명, 챗지피티 v5 L3·v6 L2).
        low_priority = not need_audit and (
            stale_only or bool(
                unreconciliable and not reconciliable
                and not fin_status["missing"]))
        (attempt_count, last_attempt_on, audit_attempt_count,
         fin_attempt_count, legacy_attempt_count) = attempts.get(
            (corp_code, year, row["rcept_no"]), (0, None, 0, 0, 0))
        target = {"corp_code": corp_code, "year": year, "row": row,
                  "need_audit": need_audit, "need_fin": need_fin,
                  "age_days": age, "stale_only": stale_only,
                  "low_priority": low_priority,
                  "attempt_count": attempt_count or 0,
                  "audit_attempt_count": audit_attempt_count or 0,
                  "fin_attempt_count": fin_attempt_count or 0,
                  "legacy_attempt_count": legacy_attempt_count or 0,
                  "last_attempt_on": last_attempt_on,
                  "attempt_state": attempt_state,
                  "fin_mismatch_unreconciliable": unreconciliable,
                  "fin_status": fin_status}
        if age > RETRY_ACTIVE_DAYS:
            expired.append(target)
        elif retry_due(age):
            due.append(target)
        else:
            waiting.append(target)
    expired.sort(key=lambda t: (t["corp_code"], t["year"]))
    audit_unchecked.sort(key=lambda t: (t["corp_code"], t["year"]))
    # 선택·실행 순서는 층과 필요한 엔드포인트별 시도 이력이
    # 결정하고 홈 슬롯은 동률 순서로만 쓴다. 전 기업 선택·
    # 호출은 보장하지 않는다(v5 L3·v6 L2). context는
    # 호환용으로만 넘긴다.
    selected, deferred = select_due_targets(
        due, today, context=due + waiting + expired)
    return selected, waiting, expired, deferred, audit_unchecked


def _valid_disclosure(row, bgn: date, end: date) -> bool:
    """적재 전에 행 자체를 검증한다.

    깨진 행 하나가 KeyError로 전체 수집을 죽이거나, 창 밖·미래
    공시가 조용히 들어가면 안 된다. corp_code 8자리·rcept_no
    14자리 숫자는 OpenDART 고정 형식이다(실측 샘플 기준).
    """
    if not isinstance(row, dict):
        return False
    corp = row.get("corp_code")
    rcept = row.get("rcept_no")
    if not (isinstance(corp, str) and len(corp) == 8
            and corp.isascii() and corp.isdecimal()):
        return False
    if not (isinstance(rcept, str) and len(rcept) == 14
            and rcept.isascii() and rcept.isdecimal()):
        return False
    if not isinstance(row.get("report_nm"), str) \
            or not row["report_nm"].strip():
        return False
    rcept_dt = row.get("rcept_dt")
    if not (isinstance(rcept_dt, str) and len(rcept_dt) == 8
            and rcept_dt.isascii() and rcept_dt.isdecimal()):
        return False
    try:
        filed = date(int(rcept_dt[:4]), int(rcept_dt[4:6]),
                     int(rcept_dt[6:8]))
    except ValueError:
        return False
    return bgn <= filed <= end


def _validate_rows(rows, bgn, today):
    """행 검증·중복 격리. 어느 반환 경로든 반드시 거친다.

    동일 중복도 문제로 센다: 선언 건수는 맞는데 고유 접수번호가
    모자라면 다른 공시가 빠진 것이기 때문이다. 상충 중복은 어느
    쪽이 맞는지 알 수 없어 그 접수번호 전체를 격리한다.
    """
    valid, seen, conflicted = [], {}, set()
    problems = 0
    for row in rows:
        if not _valid_disclosure(row, bgn, today):
            problems += 1
            continue
        rcept = row["rcept_no"]
        if rcept in conflicted:
            problems += 1
            continue
        prior = seen.get(rcept)
        if prior is not None:
            problems += 1
            if prior != row:
                conflicted.add(rcept)
                valid = [r for r in valid if r["rcept_no"] != rcept]
            continue
        seen[rcept] = row
        valid.append(row)
    return valid, problems


def fetch_disclosures(key: str, days: int) -> tuple[list[dict], str | None]:
    """창 안 공시를 전부 받아온다.

    오류는 두 종류다. "fatal:" 접두사는 목록 전체의 완전성이
    깨진 경우로, 호출자는 적재·채점을 중단해야 한다. 접두사 없는
    오류(invalid_disclosure_rows)는 행 단위 문제로 partial이다.
    어느 경로든 반환 행은 검증을 거친 행뿐이다.
    """
    if isinstance(days, bool) or not isinstance(days, int) \
            or not 1 <= days <= MAX_DAYS:
        raise ValueError(f"--days는 1..{MAX_DAYS}여야 한다: {days!r}")
    today = kst_today()
    bgn = today - timedelta(days=days)
    rows: list[dict] = []
    page = 1
    first_total = first_count = None

    def finish(error):
        valid, problems = _validate_rows(rows, bgn, today)
        if rows and not valid and not error:
            # 원본은 있는데 전부 탈락하면 스키마 변경 같은
            # 목록 전체 문제다. 빈 적재로 채점을 계속하지 않는다.
            error = "fatal:all_disclosure_rows_invalid"
        parts = [error] if error else []
        if problems:
            parts.append(f"invalid_disclosure_rows:{problems}")
        return valid, ";".join(parts) or None

    while True:
        data = fetch_json(
            "list.json",
            {
                "bgn_de": bgn.strftime("%Y%m%d"),
                "end_de": today.strftime("%Y%m%d"),
                "page_no": str(page),
                "page_count": "100",
            },
            key,
        )
        if not isinstance(data, dict):
            return finish("fatal:response_not_dict")
        status = data.get("status")
        if status == "013":
            if page != 1:
                return finish("fatal:013_mid_page")
            if data.get("list") or data.get("total_count"):
                return finish("fatal:013_with_data")
            return finish(None)
        if status != "000":
            print(f"list.json status={status} {data.get('message')}")
            return finish(f"fatal:bad_status:{status!r}")
        raw_list = data.get("list")
        if not isinstance(raw_list, list):
            return finish("fatal:list_not_a_list")
        if not raw_list:
            return finish("fatal:empty_page")
        rows.extend(raw_list)
        raw_total = data.get("total_page")
        if isinstance(raw_total, bool) or not (
                isinstance(raw_total, int)
                or (isinstance(raw_total, str) and raw_total.isascii()
                    and raw_total.isdecimal())):
            return finish("fatal:bad_total_page")
        total_page = int(raw_total)
        if total_page < 1 or total_page > MAX_PAGES:
            return finish("fatal:bad_total_page")
        if first_total is None:
            first_total = total_page
        elif total_page != first_total:
            return finish("fatal:total_page_changed")
        if isinstance(data.get("page_no"), bool) \
                or data.get("page_no") != page:
            return finish("fatal:page_no_mismatch")
        total_count = data.get("total_count")
        if isinstance(total_count, bool) \
                or not isinstance(total_count, int) or total_count < 0:
            return finish("fatal:bad_total_count")
        if first_count is None:
            first_count = total_count
        elif total_count != first_count:
            return finish("fatal:total_count_changed")
        if total_page != -(-total_count // 100):
            return finish("fatal:total_page_count_inconsistent")
        if len(raw_list) > 100 \
                or (page < total_page and len(raw_list) != 100):
            return finish("fatal:page_size_inconsistent")
        if page >= total_page:
            if len(rows) != total_count:
                return finish("fatal:total_count_mismatch")
            return finish(None)
        page += 1
        time.sleep(0.2)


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
    # 재시도 시간 예산의 기준점(전체 실행 시작, 단조 시계).
    started_monotonic = time.monotonic()
    parser = argparse.ArgumentParser(description="OpenDART 매일 증분 수집")
    parser.add_argument("--days", type=int, default=2, help="최근 며칠 공시를 볼지")
    parser.add_argument("--dry-run", action="store_true",
                        help="DB에 넣지 않고 호출과 변환만 확인")
    args = parser.parse_args()
    if not 1 <= args.days <= MAX_DAYS:
        # 음수 창은 bgn>end라 013 무자료로 success가 됐다.
        parser.error(f"--days는 1..{MAX_DAYS}여야 한다")

    key = dart_key()
    conn = None if args.dry_run else connect_db()
    if not args.dry_run and conn is None:
        # 운영 실행이 조용히 dry-run으로 성공하면 수집이 안 된
        # 채 채점만 돈다. 명시적 --dry-run이 아니면 실패다.
        print("DATABASE_URL이 없어 운영 수집을 중단합니다.")
        return 1
    run_id = start_run(conn, "daily_ingest", f"최근 {args.days}일 공시")
    fetched = upserted = 0
    try:
        disclosures, list_error = fetch_disclosures(key, args.days)
        failed: list = []
        # rollback 실패나 연결 오류로 상태가 불명해진 연결은
        # 후속 업무 트랜잭션에 재사용하지 않는다. 루프를 중단해
        # 저장할 수 없는 API 헛호출을 막는다(챗지피티 v3 H3,
        # 클로드 v3 M-C).
        db_state = {"broken": False}

        def note_rollback(context: str, exc=None) -> None:
            if exc is not None and (
                    getattr(conn, "closed", 0)
                    or type(exc).__name__ in (
                        "OperationalError", "InterfaceError")):
                if not db_state["broken"]:
                    failed.append(["db_connection_lost", context,
                                   str(exc)[:200]])
                db_state["broken"] = True
            if record_rollback(conn, failed, context) is not None:
                db_state["broken"] = True

        if list_error and list_error.startswith("fatal:"):
            # 목록 전체의 완전성이 깨졌다. 부분 적재로
            # credit_events를 재생성하면 빠진 위험 공시가
            # 없는 것처럼 보인다. 적재 없이 실패로 닫아
            # 워크플로 채점까지 멈춘다.
            try:
                finish_run(conn, run_id, "failed", len(disclosures), 0,
                           list_error)
            except Exception as exc:
                print(f"경고: finish_run 기록 실패, run 행이 "
                      f"running으로 남을 수 있습니다: {exc}")
            print(f"목록 수집 실패: {list_error}")
            return 1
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

        source = known if conn is not None else disclosures
        annual_by_key = {}
        for row in source:
            year = annual_year(row.get("report_nm"))
            if is_attachment_only_annual(row.get("report_nm")):
                # 첨부만 바뀐 접수는 본문 감사의견·재무를 다시
                # 받을 계기가 아니다. 원래 접수가 disclosures에
                # 있으면 재시도 도출이 그 접수를 기준으로 판단한다.
                continue
            if year is not None and row.get("stock_code"):
                if year > kst_today().year:
                    # 미래 사업연도 사업보고서는 있을 수 없다.
                    failed.append([row["corp_code"], year,
                                   "annual_future_year"])
                    continue
                # 같은 기업·연도에 원본과 정정이 창 안에 같이 있으면
                # 최대 접수번호 행이 최신이다. 목록 순서에 맡기면
                # 옛 행이 남아 정정 반영 판정이 어긋난다.
                annual_key = (row["corp_code"], year)
                prior = annual_by_key.get(annual_key)
                if prior is None or _rcept_key(
                        row.get("rcept_no")) > _rcept_key(
                        prior.get("rcept_no")):
                    annual_by_key[annual_key] = row
        annual = list(annual_by_key.values())
        print(f"사업보고서 공시 {len(annual)}건")
        # 감사의견 차단 신호: 새 사업보고서가 온 기업은 그 사업연도
        # 감사의견도 같이 받아 audit_opinions에 넣는다. 라벨이 아니라
        # score_companies의 critical 판정에 쓰인다.
        has_audit_table = conn is not None and audit_table_exists(conn)
        if annual and conn is not None and not has_audit_table:
            failed.append(["audit_opinions_table_missing", len(annual)])
        # 창 안 사업보고서는 감사의견·재무를 둘 다 받고(정정 반영),
        # 창 밖 결측은 도출된 재시도 대상만 결측 항목을 다시 받는다.
        targets = [
            {"corp_code": corp, "year": yr, "row": row,
             "need_audit": True, "need_fin": True, "age_days": 0,
             "is_retry": False}
            for (corp, yr), row in annual_by_key.items()]
        # 실행 후 잔여 판정용 상태(v5 M3/L-2, 챗지피티 v6 L1·
        # v7 L1): 기록 성공과 복구 완료를 (대상, 엔드포인트)
        # 단위로 모아 둔다. 예전에는 대상 단위라 한쪽 기록이
        # 성공하면 다른 쪽 기록 실패+미복구 잔여까지 경보에서
        # 빠졌다. 필요한 엔드포인트마다 기록됐거나 복구됐을
        # 때만 미기록 잔여 경보에서 뺀다. 기록이 실패해도
        # 복구된 엔드포인트는 다음 실행에서 도출되지 않으므로
        # 경보 대상이 아니다.
        unrecorded_candidates: list = []
        attempt_recorded: set = set()  # (id(target), endpoint)
        attempt_record_failures: list = []
        attempt_recovered: dict = {}

        def mark_recovered(target, endpoint: str) -> None:
            if not target.get("is_retry"):
                return
            parts = attempt_recovered.setdefault(
                id(target),
                {"audit": not target.get("need_audit"),
                 "fin": not target.get("need_fin")})
            parts[endpoint] = True

        def endpoint_recovered(target, endpoint: str) -> bool:
            if not target.get(f"need_{endpoint}"):
                return True
            parts = attempt_recovered.get(id(target))
            return bool(parts) and parts[endpoint]
        if conn is not None:
            try:
                (due, waiting, expired, deferred,
                 audit_unchecked) = find_retry_targets(
                    conn, kst_today(), set(annual_by_key),
                    has_audit_table)
            except Exception as exc:
                # 재시도 도출 실패가 창 안 수집을 죽이면 안 된다.
                # 다만 조용히 성공으로 닫지도 않는다.
                note_rollback("retry_scan", exc)
                failed.append(["retry_scan_failed", str(exc)[:200]])
                due = waiting = expired = deferred = audit_unchecked = []
            for target in due:
                target["is_retry"] = True
            targets.extend(due)
            # 시도 이력 상태 표면화: 표(022)가 없거나 읽기에
            # 실패하면 선택 순서가 홈 슬롯으로 떨어져 덜
            # 시도한 대상을 앞세우는 정렬 규칙이 성립하지
            # 않는다. 수집은 계속하되 partial로
            # 드러낸다. 표가 있어도 첫 예정 구간(나이 3~7일)을
            # 지나도록 필요한 엔드포인트 중 한쪽이라도 유효
            # 시도 횟수가 0인 대상은 이력 유실·초기화나 반복
            # deferred의 신호다. 후보는 전체 횟수가 아니라
            # 엔드포인트별로 본다(챗지피티 v8 L1): 이전 실행에서
            # 한쪽만 기록된 대상(전체 1·감사 0·재무 1)도
            # 감사 쪽이 후보이고, 필요 없는 엔드포인트의 0은
            # 후보 사유가 아니다. 다만 경보는
            # 실행 후 잔여 상태로 판정한다(챗지피티 v5 M3,
            # 클로드 v5 L-3): 그 실행에서 기록·복구된 대상까지
            # 경보로 남기면 정상 복구 뒤에도 partial이 장기
            # 반복된다. 만료 대상은 재시도 기간이 끝나 경보에서
            # 제외한다(retry_expired가 이미 드러낸다). 실행 전
            # 진단은 stdout 정보로만 남긴다.
            all_retry = due + deferred + waiting + expired
            attempt_states = {t.get("attempt_state")
                              for t in all_retry}
            if "missing_table" in attempt_states:
                failed.append(["retry_attempt_state_missing",
                               len(all_retry)])
            elif "load_failed" in attempt_states:
                failed.append(["retry_attempt_state_load_failed",
                               len(all_retry)])
            else:
                unrecorded_candidates = [
                    t for t in due + deferred + waiting
                    if _unrecorded_needed_endpoints(t)
                    and t["age_days"] > RETRY_DUE_AGES[0] + 4]
                if unrecorded_candidates:
                    print(f"retry_attempt_unrecorded_old 진단"
                          f"(실행 전): {len(unrecorded_candidates)}건, "
                          f"실행 후 잔여분만 partial로 남긴다")
            print(f"재시도 대상 {len(due)}건 (대기 {len(waiting)}, "
                  f"상한 초과 {len(deferred)}, 만료 {len(expired)})")
            # stale-only와 자동 정합화 불가 mismatch는 진짜 결측과
            # partial 사유를 분리한다(챗지피티 v3 M1).
            def retry_category(target) -> str:
                if target.get("fin_mismatch_unreconciliable") \
                        and target.get("low_priority") \
                        and not target.get("stale_only"):
                    return "_unreconciliable_mismatch"
                if target.get("stale_only"):
                    return "_stale_only"
                return ""

            for label, group in (("retry_waiting", waiting),
                                 ("retry_deferred", deferred)):
                for suffix in ("", "_stale_only",
                               "_unreconciliable_mismatch"):
                    members = [t for t in group
                               if retry_category(t) == suffix]
                    if members:
                        failed.append([f"{label}{suffix}",
                                       len(members)])
            if expired:
                # error_message는 4000자로 잘리므로 수동 백필용 전체
                # 목록은 정렬해 stdout(워크플로 로그)에 남긴다.
                for line in expired_key_lines(expired):
                    print(line)
                for suffix in ("", "_stale_only",
                               "_unreconciliable_mismatch"):
                    members = [t for t in expired
                               if retry_category(t) == suffix]
                    if members:
                        failed.append(
                            [f"retry_expired{suffix}", len(members),
                             [[t["corp_code"], t["year"]]
                              for t in members[:20]]])
            if audit_unchecked:
                # 표(014)가 없으면 감사의견을 확인할 수 없다. 재무가
                # 완전해도 그 사실이 success로 묻히면 안 된다. 재무
                # 재시도는 계속하되(마이그레이션 전 환경 호환), 창 밖
                # 사업보고서가 있는 동안은 매일 partial로 드러낸다.
                # 워크플로는 마이그레이션을 먼저 적용하므로 표가 없는
                # 상태 자체가 이상 신호다.
                failed.append(["retry_audit_unchecked_no_table",
                               len(audit_unchecked),
                               [[t["corp_code"], t["year"]]
                                for t in audit_unchecked[:20]]])
        # 연속 실패 카운터는 범위(재시도/창 안)와 엔드포인트
        # (감사의견/재무)별로 분리한다(챗지피티 v3 M2). 한쪽
        # 엔드포인트만 장애면 살아 있는 쪽 수집이 계속되고,
        # 기업별 문제(파싱·기업 불일치)는 fetch 실패로 세지
        # 않는다. 서로 다른 기업에서 연속 실패가 쌓이는 것이
        # 전역 장애 신호다. 기준(재시도 3회, 창 안 10회)은
        # 엔드포인트당 기준으로 그대로 유지한다.
        fetch_failures = {"retry_audit": 0, "retry_fin": 0,
                          "window_audit": 0, "window_fin": 0}
        window_skipped = {"audit": 0, "fin": 0, "targets": set(),
                          "reasons": {}}
        retry_skipped = {"audit": 0, "fin": 0}
        # 차단기로 건너뛴 기업 목록(클로드 v7 L-1): 건수만으로는
        # 어느 기업이 굶는지 알 수 없어 앞 20건을 partial에
        # 남긴다.
        retry_skipped_corps: list = []

        def note_fetch_result(target, endpoint: str, kind: str) -> None:
            scope = "retry" if target.get("is_retry") else "window"
            key = f"{scope}_{endpoint}"
            if kind in ("ok", "no_data"):
                fetch_failures[key] = 0
            else:
                fetch_failures[key] += 1

        def window_blocked_reason(endpoint: str) -> str | None:
            if fetch_failures[f"window_{endpoint}"] \
                    >= WINDOW_MAX_CONSECUTIVE_FETCH_FAILURES:
                return "window_circuit_open"
            if window_budget_exceeded(started_monotonic,
                                      time.monotonic()):
                return "window_time_budget_exceeded"
            return None

        def retry_circuit_open(endpoint: str) -> bool:
            return fetch_failures[f"retry_{endpoint}"] \
                >= RETRY_MAX_CONSECUTIVE_FETCH_FAILURES

        def note_window_skip(target, endpoint: str, reason: str) -> None:
            # 건너뛴 창 안 대상을 전부 세고 stdout에 남긴다
            # (클로드 v3 H-A). 요약은 failed 맨 앞에 넣어
            # error_message 4000자 절단에도 남긴다.
            window_skipped[endpoint] += 1
            window_skipped["targets"].add(
                (target["corp_code"], target["year"]))
            reasons = window_skipped["reasons"]
            reasons[reason] = reasons.get(reason, 0) + 1
            print(f"window_skipped {target['corp_code']} "
                  f"{target['year']} {endpoint} {reason}")

        recorded_endpoints: set = set()

        def record_attempt_before_call(target, endpoint: str) -> None:
            """실제 엔드포인트 호출 직전에만 시도 이력을 남긴다.

            차단기·시간 예산 검사를 통과해 호출이 바로 이어지는
            지점에서만 부른다(챗지피티 v5 M1). 예전에는 대상
            진입 시점에 기록해, 재무 전용 대상이 진입 검사
            (599.9초)를 통과한 뒤 재무 호출 직전 예산 검사
            (601초)에서 중단되면 호출 0회인데 시도 1회로
            남았다. 열린 차단기로 전부 건너뛰는 대상도 기록하지
            않아 미시도 우선순위를 유지한다. 기록 실패는 대상별
            200자씩 붙이지 않고 건수+대표 사유로 모아 뒤에서
            한 항목으로 남긴다(클로드 v5 L-2). 수집은 계속한다.
            """
            if conn is None or not target.get("is_retry") \
                    or target.get("attempt_state") != "ok":
                return
            key = (id(target), endpoint)
            if key in recorded_endpoints:
                return
            recorded_endpoints.add(key)
            try:
                record_retry_attempt(conn, target, kst_today(),
                                     endpoint)
                conn.commit()
            except Exception as exc:
                note_rollback("retry_attempt_record", exc)
                attempt_record_failures.append(str(exc)[:200])
            else:
                attempt_recorded.add((id(target), endpoint))

        # 창 안 대상은 감사의견 전체를 먼저 받아 차단 신호가
        # 재무보다 먼저 들어가게 하고, 재무는 2차로 받는다
        # (창 안 순서는 바꾸지 않는다). 재시도는 대상 안에서
        # 덜 부른 엔드포인트를 먼저 부른다(챗지피티 v7 H1,
        # _retry_endpoint_order 참조). 작업 단위는
        # (대상, 엔드포인트, 대상 안 순서)다.
        window_targets = [t for t in targets if not t.get("is_retry")]
        retry_targets = [t for t in targets if t.get("is_retry")]
        tasks = ([(t, "audit", None) for t in window_targets]
                 + [(t, "fin", None) for t in window_targets])
        for retry_target in retry_targets:
            for endpoint_index, endpoint in enumerate(
                    _retry_endpoint_order(retry_target)):
                tasks.append((retry_target, endpoint,
                              endpoint_index))

        def remaining_retry(from_index, tier=None):
            """남은 재시도 대상(중복 제거, 순서 유지)."""
            seen, out = set(), []
            for cand, _phase, _index in tasks[from_index:]:
                if not cand.get("is_retry") or id(cand) in seen:
                    continue
                if tier is not None \
                        and _target_tier(cand) != tier:
                    continue
                seen.add(id(cand))
                out.append(cand)
            return out

        # 층이 바뀌면 재시도 연속 실패 카운터를 초기화한다
        # (클로드 v7 L-1): 앞 층 끝의 반복 실패가 다음 층
        # 같은 엔드포인트를 매 실행 막아 후순위 재무가 20일
        # 내내 0회였다. 초기화는 재시도 카운터만 건드리고
        # 창 안 차단기(window_*)는 약화하지 않는다. 층이
        # 최대 4개라 한 실행에서 엔드포인트당 연속 실패
        # 허용은 층당 임계(3회)로 bounded되고, 시간 예산이
        # 전체를 캡한다.
        current_retry_tier = None
        circuit_stopped_tiers: set = set()
        for task_index, (target, phase, endpoint_index) in \
                enumerate(tasks):
            corp_code, year, row = (target["corp_code"],
                                    target["year"], target["row"])
            if db_state["broken"]:
                remaining = len(tasks) - task_index
                print(f"db_connection_lost: 남은 작업 {remaining}건 중단")
                failed.append(["db_connection_lost_remaining",
                               remaining])
                break
            if target.get("is_retry"):
                tier = _target_tier(target)
                if current_retry_tier is not None \
                        and tier != current_retry_tier:
                    fetch_failures["retry_audit"] = 0
                    fetch_failures["retry_fin"] = 0
                current_retry_tier = tier
                if tier in circuit_stopped_tiers:
                    continue
                if endpoint_index == 0 and retry_budget_exceeded(
                        started_monotonic, time.monotonic()):
                    # 재시도가 워크플로 30분 제한을 소진해 채점과
                    # finish_run을 막으면 안 된다. 남은 재시도는
                    # partial로 기록하고 중단한다(결측이 남아
                    # 다음 예정일에 다시 도출된다). 시간 예산은
                    # 층과 무관하게 전체 중단이다.
                    remaining = remaining_retry(task_index)
                    reason = "retry_time_budget_exceeded"
                    print(f"{reason}: 남은 재시도 "
                          f"{len(remaining)}건 중단")
                    failed.append(
                        [reason, len(remaining),
                         [[t["corp_code"], t["year"]]
                          for t in remaining[:20]]])
                    break
                if retry_circuit_open("audit") \
                        and retry_circuit_open("fin"):
                    # 전체 중단은 두 엔드포인트 모두 열렸을
                    # 때만이다(공통 v4 중간). 한쪽만 열리면
                    # 그쪽 호출만 건너뛰고 다른 쪽은 계속한다.
                    # 중단 범위는 같은 층 남은 대상까지다
                    # (클로드 v7 L-1): 다음 층은 카운터
                    # 초기화 뒤 자기 기회를 받는다.
                    remaining = remaining_retry(task_index, tier)
                    print(f"retry_circuit_open: 층 {tier} 남은 "
                          f"재시도 {len(remaining)}건 중단")
                    failed.append(
                        ["retry_circuit_open", len(remaining),
                         [[t["corp_code"], t["year"]]
                          for t in remaining[:20]]])
                    circuit_stopped_tiers.add(tier)
                    continue
            do_audit = target["need_audit"] and phase == "audit"
            if do_audit and not target.get("is_retry"):
                blocked = window_blocked_reason("audit")
                if blocked:
                    # 창 안 대상을 건너뛰어도 disclosures에 있어
                    # 다음 날 창/재시도가 다시 받는다. 채점과
                    # finish_run을 보호하는 것이 우선이다.
                    do_audit = False
                    note_window_skip(target, "audit", blocked)
            if do_audit and target.get("is_retry") \
                    and endpoint_index == 1 \
                    and retry_budget_exceeded(
                        started_monotonic, time.monotonic()):
                # 재무를 먼저 부른 대상(덜 부른 쪽 우선)에서는
                # 감사의견이 두 번째라 진입 검사만으로는 부족하다.
                # 재무 호출이 예산을 소진했으면 감사의견에
                # 진입하지 않고 남은 재시도를 중단한다.
                remaining = remaining_retry(task_index)
                reason = "retry_time_budget_exceeded_before_audit"
                print(f"{reason}: 남은 재시도 {len(remaining)}건 중단")
                failed.append([reason, len(remaining),
                               [[t["corp_code"], t["year"]]
                                for t in remaining[:20]]])
                break
            if do_audit and target.get("is_retry") \
                    and retry_circuit_open("audit"):
                do_audit = False
                retry_skipped["audit"] += 1
                retry_skipped_corps.append(
                    [corp_code, year, "audit"])
                print(f"retry_skipped {corp_code} {year} audit "
                      f"retry_circuit_open")
            if do_audit:
                # 한 기업의 호출 실패(네트워크·한도)가 나머지 기업과
                # 재무 수집을 죽이지 않게 격리한다. 실패는 partial로
                # 남고, 결측이 유지되므로 다음 예정일에 다시 도출된다.
                # 예외와 정상 반환된 JSON null(None)을 분리한다:
                # null도 dict 아닌 응답이라 실패 partial이어야 한다.
                # 차단기 검사를 통과해 호출이 바로 이어지는
                # 지점이라 여기서 시도 이력을 남긴다(v5 M1).
                record_attempt_before_call(target, "audit")
                audit_fetch_failed = False
                try:
                    audit_data = fetch_json(
                        "accnutAdtorNmNdAdtOpinion.json",
                        {"corp_code": corp_code,
                         "bsns_year": str(year),
                         "reprt_code": ANNUAL_REPORT},
                        key)
                except Exception as exc:
                    failed.append([corp_code, year, "audit_fetch",
                                   str(exc)[:200]])
                    audit_data = None
                    audit_fetch_failed = True
                    note_fetch_result(target, "audit", "error")
                if not audit_fetch_failed:
                    kind = api_response_kind(audit_data)
                    note_fetch_result(target, "audit", kind)
                    if kind == "not_dict":
                        failed.append([corp_code, year, "audit",
                                       "response_not_dict"])
                    if isinstance(audit_data, dict) \
                            and audit_data.get("status") == "000":
                        raw_audit = audit_data.get("list")
                        mismatch = isinstance(raw_audit, list) and any(
                            isinstance(r, dict) and r.get("corp_code")
                            and r["corp_code"] != corp_code
                            for r in raw_audit)
                        parsed = None
                        if mismatch:
                            # 남의 감사의견을 이 기업 것으로 저장하면
                            # 차단 신호가 엉뚱한 기업에 붙는다.
                            failed.append([corp_code, year,
                                           "audit_corp_mismatch"])
                        elif isinstance(raw_audit, list):
                            try:
                                parsed = parse_audit_rows(
                                    raw_audit, expected_year=year)
                            except Exception as exc:
                                failed.append(
                                    [corp_code, year, "audit_parse",
                                     str(exc)[:200]])
                                parsed = None
                                mismatch = True
                        if parsed is None:
                            if not mismatch:
                                failed.append([corp_code, year,
                                               "audit_empty"])
                        else:
                            fetched += 1
                            if parsed["opinion_class"] == "clean" \
                                    and not is_clean_label(
                                        parsed["opinion_raw"]):
                                failed.append(
                                    [corp_code, year,
                                     "audit_clean_sentence",
                                     (parsed["opinion_raw"] or "")[:80]])
                            if parsed["opinion_class"] == "other":
                                failed.append(
                                    [corp_code, year,
                                     "audit_unclassified",
                                     (parsed["opinion_raw"] or "")[:80]])
                            elif not rcept_is_fresh(
                                    parsed.get("rcept_no"),
                                    row.get("rcept_no")):
                                # 응답 의견이 최신 정정 접수를 반영했다고
                                # 증명할 수 없다. success로 닫지 않고,
                                # 아래 upsert 가드가 기존 차단 의견을
                                # 이 응답으로 해제하지 못하게 막는다.
                                failed.append(
                                    [corp_code, year,
                                     "audit_stale_rcept",
                                     parsed.get("rcept_no"),
                                     row.get("rcept_no")])
                            if has_audit_table:
                                try:
                                    saved = upsert_audit_opinion(
                                        conn, corp_code, year, parsed,
                                        latest_rcept_no=row.get(
                                            "rcept_no"))
                                    conn.commit()
                                except Exception as exc:
                                    note_rollback("audit_upsert", exc)
                                    failed.append(
                                        [corp_code, year, "audit_upsert",
                                         str(exc)[:200]])
                                else:
                                    if saved != "preserved":
                                        upserted += 1
                                        if parsed["opinion_class"] \
                                                != "other" \
                                                and rcept_is_fresh(
                                                    parsed.get(
                                                        "rcept_no"),
                                                    row.get(
                                                        "rcept_no")):
                                            # 최신 접수를 반영한
                                            # 의견이 저장돼 이
                                            # 항목은 복구 완료다
                                            # (v6 L1 경보 제외용).
                                            mark_recovered(
                                                target, "audit")
                                        if saved == "downgraded":
                                            failed.append(
                                                [corp_code, year,
                                                 "audit_block_downgraded",
                                                 (parsed["opinion_raw"]
                                                  or "")[:80]])
                                    else:
                                        # 기존 의견 보존(차단 해제 방지
                                        # 또는 역갱신 방지). 성공으로
                                        # 세지 않고 드러낸다.
                                        failed.append(
                                            [corp_code, year,
                                             "audit_preserved",
                                             parsed["opinion_class"]])
                            print(f"  {row.get('corp_name')} {year} "
                                  f"감사의견 {parsed['opinion_class']}")
                    elif isinstance(audit_data, dict):
                        # 013(무자료)과 장애 응답을 구분한다.
                        # 어느 쪽이든 사업보고서는 왔는데 감사의견이
                        # 없으면 partial이다.
                        label = ("audit_no_data"
                                 if audit_data.get("status") == "013"
                                 else "audit_api_error")
                        failed.append([corp_code, year, label,
                                       audit_data.get("status")])
                time.sleep(0.2)
            do_fin = target["need_fin"] and phase == "fin" \
                and not db_state["broken"]
            if do_fin and target.get("is_retry") \
                    and (endpoint_index == 1
                         or not target["need_audit"]) \
                    and retry_budget_exceeded(
                        started_monotonic, time.monotonic()):
                # 앞선 호출이 예산을 소진했으면 재무 호출에
                # 진입하지 않는다. 남은 재시도는 partial로
                # 기록하고 중단해 채점과 finish_run을 보호한다.
                # 재무 전용 대상도 진입 검사 뒤 이 검사를
                # 거친다(v5 M1 재현: 진입 599.9초 통과 뒤
                # 재무 직전 601초 중단이면 호출도 기록도 없다).
                # 재무가 첫 번째인 양쪽 필요 대상은 진입
                # 검사가 이미 이 호출을 덮는다.
                remaining = remaining_retry(task_index)
                reason = "retry_time_budget_exceeded_before_fin"
                print(f"{reason}: 남은 재시도 {len(remaining)}건 중단")
                failed.append([reason, len(remaining),
                               [[t["corp_code"], t["year"]]
                                for t in remaining[:20]]])
                break
            if do_fin and not target.get("is_retry"):
                blocked = window_blocked_reason("fin")
                if blocked:
                    do_fin = False
                    note_window_skip(target, "fin", blocked)
            if do_fin and target.get("is_retry") \
                    and retry_circuit_open("fin"):
                do_fin = False
                retry_skipped["fin"] += 1
                retry_skipped_corps.append([corp_code, year, "fin"])
                print(f"retry_skipped {corp_code} {year} fin "
                      f"retry_circuit_open")
            if do_fin:
                # 감사의견과 마찬가지로 예외와 JSON null(None)을
                # 분리한다. null은 dict 아닌 응답이라 실패 partial이다.
                # 시간 예산·차단기 검사를 통과한 뒤라 여기서
                # 시도 이력을 남긴다(v5 M1: 예산 초과로 중단되는
                # 대상은 호출도 기록도 없다).
                record_attempt_before_call(target, "fin")
                fin_fetch_failed = False
                try:
                    data = fetch_json(
                        "fnlttSinglAcnt.json",
                        {"corp_code": corp_code,
                         "bsns_year": str(year),
                         "reprt_code": ANNUAL_REPORT},
                        key)
                except Exception as exc:
                    failed.append([corp_code, year, "fin_fetch",
                                   str(exc)[:200]])
                    data = None
                    fin_fetch_failed = True
                    note_fetch_result(target, "fin", "error")
                if not fin_fetch_failed:
                    note_fetch_result(target, "fin",
                                      api_response_kind(data))
                    if not isinstance(data, dict) \
                            or data.get("status") != "000":
                        status = data.get("status") \
                            if isinstance(data, dict) \
                            else "response_not_dict"
                        print(f"  {row.get('corp_name')} status={status}")
                        # 013 무자료와 장애 응답을 구분한다.
                        if status == "013":
                            failed.append([corp_code, year,
                                           "fin_no_data", status])
                        elif status == "response_not_dict":
                            failed.append([corp_code, year, status])
                        else:
                            failed.append([corp_code, year,
                                           "fin_api_error", status])
                    else:
                        raw_fin = data.get("list")
                        if not isinstance(raw_fin, list) or not raw_fin:
                            failed.append([corp_code, year,
                                           "fin_empty_list"])
                        else:
                            fin_stats: dict = {}
                            rows = financial_rows(raw_fin, fin_stats)
                            if fin_stats:
                                failed.append([corp_code, year,
                                               "fin_parse", fin_stats])
                            if not rows:
                                failed.append([corp_code, year,
                                               "fin_all_skipped"])
                            # 요청한 기업·연도·보고서가 아닌 행은
                            # 남의 재무이므로 대조해 버린다.
                            matched = [r for r in rows
                                       if r[0] == corp_code
                                       and r[1] == year
                                       and r[2] == ANNUAL_REPORT]
                            if len(matched) != len(rows):
                                failed.append(
                                    [corp_code, year, "fin_mismatch",
                                     len(rows) - len(matched)])
                                rows = matched
                            if rows:
                                # 완전성은 채점 단위(fin_primary의
                                # CFS/OFS 선택 + KRW + 최신 정정
                                # 접수번호 반영 + MAX 금액 일치)로
                                # 본다. 사유는 결측·stale-only·
                                # MAX 불일치로 분리한다.
                                response_status = fin_core_status(
                                    ({"fs_div": r[3], "sj_div": r[4],
                                      "account_nm": r[5],
                                      "amount": r[6],
                                      "currency": r[8],
                                      "rcept_no": r[9]}
                                     for r in rows),
                                    row.get("rcept_no"))
                                missing_core = (
                                    response_status["missing"]
                                    + response_status["stale_only"]
                                    + response_status["mismatch"])
                                for label, groups in (
                                        ("fin_core_incomplete",
                                         response_status["missing"]),
                                        ("fin_stale_only",
                                         response_status["stale_only"]),
                                        ("fin_core_mismatch",
                                         response_status["mismatch"])):
                                    if groups:
                                        failed.append(
                                            [corp_code, year, label,
                                             groups])
                                fetched += len(rows)
                                if conn is not None:
                                    fin_upsert_ok = False
                                    try:
                                        # 반환값은 입력 행 수이지 실제
                                        # 반영 행 수가 아니다. 아래
                                        # 재조회로 실제 반영을 확인한다.
                                        upserted += upsert_financials(
                                            conn, rows)
                                        conn.commit()
                                        fin_upsert_ok = True
                                    except Exception as exc:
                                        note_rollback("fin_upsert", exc)
                                        failed.append(
                                            [corp_code, year,
                                             "fin_upsert",
                                             str(exc)[:200]])
                                    if fin_upsert_ok:
                                        # 재조회로 실제 반영을 확인하고,
                                        # mismatch일 때만 정합화를
                                        # 호출한다(DB 왕복 절약,
                                        # 챗지피티 v3 H2). 응답이
                                        # 완전해도 upsert가 오래된
                                        # 접수번호 등으로 거부돼 DB에
                                        # 결측·불일치가 남을 수 있다.
                                        residual = None
                                        residual_detail = {}
                                        try:
                                            residual, residual_detail = \
                                                fin_residual_detail(
                                                    conn, corp_code, year,
                                                    row.get("rcept_no"))
                                        except Exception as exc:
                                            note_rollback(
                                                "fin_recheck", exc)
                                            failed.append(
                                                [corp_code, year,
                                                 "fin_recheck_failed",
                                                 str(exc)[:200]])
                                        if residual is not None \
                                                and residual["mismatch"]:
                                            try:
                                                deleted = \
                                                    reconcile_stale_core_variants(
                                                        conn, corp_code,
                                                        year,
                                                        row.get(
                                                            "rcept_no"))
                                                conn.commit()
                                                for (d_fs, d_sj, d_account,
                                                     d_amount,
                                                     d_rcept) in deleted:
                                                    print(
                                                        f"  {row.get('corp_name')}"
                                                        f" 과거 변형 행 "
                                                        f"정합화 삭제: "
                                                        f"fs={d_fs} "
                                                        f"sj={d_sj} "
                                                        f"account={d_account} "
                                                        f"amount={d_amount} "
                                                        f"rcept_no={d_rcept}")
                                            except Exception as exc:
                                                note_rollback(
                                                    "fin_variant_reconcile",
                                                    exc)
                                                failed.append(
                                                    [corp_code, year,
                                                     "fin_variant_"
                                                     "reconcile_failed",
                                                     str(exc)[:200]])
                                            else:
                                                try:
                                                    residual, \
                                                        residual_detail = \
                                                        fin_residual_detail(
                                                            conn, corp_code,
                                                            year,
                                                            row.get(
                                                                "rcept_no"))
                                                except Exception as exc:
                                                    note_rollback(
                                                        "fin_recheck", exc)
                                                    failed.append(
                                                        [corp_code, year,
                                                         "fin_recheck_failed",
                                                         str(exc)[:200]])
                                                    residual = None
                                        if residual is not None:
                                            # 응답이 불완전하면 그 사유가
                                            # 이미 partial이라 잔존 결측은
                                            # 중복 기록하지 않되, 정합화
                                            # 뒤에도 남은 mismatch는
                                            # 자동 정합화 불가 여부를
                                            # 구분해 드러낸다(M1).
                                            if not missing_core:
                                                for label, groups in (
                                                        ("fin_residual_"
                                                         "incomplete",
                                                         residual[
                                                             "missing"]),
                                                        ("fin_residual_"
                                                         "stale_only",
                                                         residual[
                                                             "stale_only"])):
                                                    if groups:
                                                        failed.append(
                                                            [corp_code,
                                                             year, label,
                                                             groups])
                                            if residual["mismatch"]:
                                                unreconciliable = [
                                                    name for name, info
                                                    in residual_detail
                                                    .items()
                                                    if not info[
                                                        "reconciliable"]]
                                                reconciliable = [
                                                    name for name, info
                                                    in residual_detail
                                                    .items()
                                                    if info[
                                                        "reconciliable"]]
                                                if unreconciliable:
                                                    failed.append(
                                                        [corp_code, year,
                                                         "fin_residual_"
                                                         "mismatch_"
                                                         "unreconciliable",
                                                         unreconciliable,
                                                         {name:
                                                          residual_detail[
                                                              name][
                                                              "reasons"]
                                                          for name in
                                                          unreconciliable}])
                                                if reconciliable:
                                                    failed.append(
                                                        [corp_code, year,
                                                         "fin_residual_"
                                                         "mismatch",
                                                         reconciliable])
                                            if not missing_core \
                                                    and not residual[
                                                        "missing"] \
                                                    and not residual[
                                                        "stale_only"] \
                                                    and not residual[
                                                        "mismatch"]:
                                                # 응답·적재·재조회가
                                                # 모두 완전해 재무
                                                # 항목은 복구 완료다
                                                # (v6 L1 경보 제외용).
                                                mark_recovered(
                                                    target, "fin")
                                print(f"  {row.get('corp_name')} {year} "
                                      f"재무 행 {len(rows)}개")
                time.sleep(0.2)

        if attempt_record_failures:
            # 기록 실패는 건수+대표 사유 한 항목으로 축약한다
            # (클로드 v5 L-2: 대상별 200자씩 붙으면 실제 사유가
            # 4000자 절단에서 밀려난다).
            failed.append(["retry_attempt_record_failed",
                           len(attempt_record_failures),
                           attempt_record_failures[0]])
        # unrecorded_old 경보는 실행 후 잔여 기준이다(v5 M3):
        # 만료는 후보에서 이미 제외했다. 판정은 (대상,
        # 엔드포인트) 단위다(챗지피티 v7 L1, v8 L1): 실행
        # 전에 유효 횟수가 0이던 필요한 엔드포인트마다
        # 이번 실행에서 기록됐거나 복구됐을 때만 경보에서
        # 뺀다. 한쪽 기록 성공이 다른 쪽 기록 실패+미복구
        # 잔여를 가리지 않는다. 반대로 실행 전부터 기록이
        # 있던 엔드포인트는 이번 실행에서 기록이 실패하거나
        # 시도하지 못해도 미기록 잔여가 아니다(과잉 경보
        # 방지). 대상의 시도 횟수는 실행 중 바뀌지 않으므로
        # _unrecorded_needed_endpoints 재계산이 실행 전
        # 상태와 같다. 기록 실패 자체는 위
        # retry_attempt_record_failed partial로 남는다.
        # 예산·차단기·상한으로 시도조차 못 한, 실행 전
        # 0이던 엔드포인트가 남은 대상도 경보를 유지한다.
        def has_unrecorded_residual(target) -> bool:
            for endpoint in _unrecorded_needed_endpoints(target):
                if (id(target), endpoint) in attempt_recorded:
                    continue
                if endpoint_recovered(target, endpoint):
                    continue
                return True
            return False

        unrecorded_residual = [
            t for t in unrecorded_candidates
            if has_unrecorded_residual(t)]
        if unrecorded_residual:
            failed.append(
                ["retry_attempt_unrecorded_old",
                 len(unrecorded_residual),
                 [[t["corp_code"], t["year"]]
                  for t in unrecorded_residual[:20]]])
        if window_skipped["audit"] or window_skipped["fin"]:
            # 건너뛴 창 안 대상 요약을 맨 앞에 넣어
            # error_message 4000자 절단에도 남긴다(클로드 v3 H-A).
            skipped_total = window_skipped["audit"] \
                + window_skipped["fin"]
            failed.insert(0, ["window_skipped", skipped_total,
                              {"audit": window_skipped["audit"],
                               "fin": window_skipped["fin"],
                               "targets": len(window_skipped["targets"]),
                               "reasons": window_skipped["reasons"]}])
            print(f"window_skipped 합계 {skipped_total}건 "
                  f"(감사의견 {window_skipped['audit']}, "
                  f"재무 {window_skipped['fin']}, "
                  f"대상 {len(window_skipped['targets'])}건, "
                  f"{window_skipped['reasons']})")
        if retry_skipped["audit"] or retry_skipped["fin"]:
            failed.append(["retry_skipped_circuit_open",
                           retry_skipped["audit"]
                           + retry_skipped["fin"],
                           dict(retry_skipped),
                           retry_skipped_corps[:20]])
        try:
            final_status = finish_run(
                conn, run_id, "partial" if failed else "success",
                fetched, upserted,
                truncate_failed_json(failed) if failed else None)
        except Exception as exc:
            # 기록 자체가 실패해도 채점 단계가 자기 연결로
            # 진행할 수 있게 partial(10)로 끝낸다. run 행이
            # running으로 남을 수 있음을 드러낸다.
            print(f"경고: finish_run 기록 실패, run 행이 running으로 "
                  f"남을 수 있습니다: {exc}")
            print(f"완료(partial). fetched={fetched} upserted={upserted}")
            return 10
        print(f"완료. fetched={fetched} upserted={upserted}")
        # partial을 0으로 끝내면 워크플로가 성공으로 보여 부분
        # 수집을 아무도 모른다. 2는 argparse·파일 없음과 겹쳐
        # partial 전용으로 10을 쓴다. 워크플로는 10을 받아
        # 채점은 계속하고 마지막에 실패로 표시한다.
        # finish_run이 rollback 실패로 partial 강등한 경우도
        # 종료 코드에 반영한다(챗지피티 v3 H3).
        if failed or final_status == "partial":
            return 10
        return 1 if final_status == "failed" else 0
    except Exception as error:
        try:
            finish_run(conn, run_id, "failed", fetched, upserted,
                       str(error))
        except Exception as exc:
            print(f"경고: finish_run 기록 실패, run 행이 running으로 "
                  f"남을 수 있습니다: {exc}")
        raise


if __name__ == "__main__":
    sys.exit(main())
