"""감사의견 분류와 적재 공통 모듈.

OpenDART accnutAdtorNmNdAdtOpinion 응답은 당기/전기/전전기와
연결/별도 행이 섞여 오고, 의견 표기도 제각각이다("적정", "적 정",
"별도 : 적정\\n연결 : 적정", 문장 전체, 빈 값). 당기 행만 취하고,
공백을 지운 뒤 부분 문자열로 분류한다. 순서가 중요하다:
"부적정"이 "적정"을 포함하므로 의견거절 > 부적정 > 한정 > 적정.
연결은 의견거절인데 별도는 적정인 경우처럼 행마다 다르면 나쁜 쪽이
이긴다. 차단 신호는 보수적으로 잡는 쪽이 맞다.

분류값: disclaimer(의견거절) / adverse(부적정) / qualified(한정) /
clean(적정) / other(빈 값·감사인 이름 등 판정 불가).
의견거절·부적정만 차단 신호로 쓰고, 한정은 저장만 한다.

경계 규칙(2027-01-02 감사):
- 전기/전전기로 명시된 행만 있으면 당기 의견이 없는 것으로 본다.
  옛 의견을 당기 것으로 저장하면 차단 신호가 엉뚱한 연도에 붙는다.
- "의견거절은 아니나 한정" 같은 부정 언급은 그 분류로 잡지 않고,
  "공정하게 표시하고 있지 않습니다" 같은 부정문은 적정으로 잡지
  않는다(부적정의 표준 문구라 adverse).
- 전수 수집 jsonl은 깨진 줄·잘못된 기업코드/연도를 줄 번호와 함께
  오류로 드러내고, 나중 빈 행이 먼저 잡힌 차단 의견을 덮지 않는다.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

BLOCK_CLASSES = ("disclaimer", "adverse")
CLASS_KO = {
    "disclaimer": "의견거절",
    "adverse": "부적정",
    "qualified": "한정",
    "clean": "적정",
    "other": "판정 불가",
}

_CORP_CODE_RE = re.compile(r"^[0-9]{8}$")
# "의견거절은 아니", "한정이 아님"처럼 부정된 분류 언급을 지운다.
_NEGATED_MENTION_RE = re.compile(
    r"(의견거절|의겨거절|거절|부적정|한정의견|한정|적정의견|적정)"
    r"(은|는|이|가|으로|로)?(아닙니다|아닌|아니|아님)")
_NEG = r"(않|아니|아닙|아님|못)"
# 부적정·의견거절 표준 문구의 어미 변형을 열거 대신 패턴으로 잡는다.
_ADVERSE_RE = re.compile(
    r"공정하게표시(하고있|되어있|되)?지" + _NEG
    + r"|공정.{0,12}볼수없(?!지않)|공정하게표시할수없")
_DISCLAIMER_RE = re.compile(r"의견을?표명(하지" + _NEG + r"|할수없)")
_NEGATED_CLEAN = ("적정하지않", "공정하지않", "공정하게표시하지않")
# 못 잡은 부정 변형이 clean으로 새지 않게 막는다.
_CLEAN_THEN_NEG_RE = re.compile(r"(적정|공정).*" + _NEG)


_RANK = {"other": 0, "clean": 1, "qualified": 2,
         "adverse": 3, "disclaimer": 4}


def classify_opinion(raw_values) -> str:
    """의견 원문 목록(당기 행들)을 하나의 분류로 접는다.

    행별로 분류한 뒤 나쁜 쪽을 택한다. 행을 이어 붙이면 한 행의
    "의견거절"과 다음 행의 "아니오"가 붙어 부정문으로 오인된다.
    """
    classes = [_classify_one(v) for v in raw_values]
    if not classes:
        return "other"
    return max(classes, key=lambda c: _RANK[c])


def _classify_one(raw_value) -> str:
    compact = "".join(str(raw_value or "").split())
    compact = _NEGATED_MENTION_RE.sub("", compact)
    # "거절" 단독 표기와 "의겨거절" 오타까지 의견거절로 잡는다.
    if "거절" in compact or _DISCLAIMER_RE.search(compact):
        return "disclaimer"
    if "부적정" in compact or _ADVERSE_RE.search(compact):
        return "adverse"
    if "한정" in compact:
        return "qualified"
    if any(s in compact for s in _NEGATED_CLEAN) \
            or _CLEAN_THEN_NEG_RE.search(compact):
        # 적정이 아니라는 것만 알 수 있어 판정 불가로 둔다.
        # 적정으로 통과시키는 것보다 보수적이다.
        return "other"
    if "적정" in compact or "공정" in compact:
        return "clean"
    return "other"


_CLEAN_LABEL = (
    r"(?:(?:별도|연결|개별)[:：]?)?(?:적정(?:의견)?|공정)"
    r"(?:\((?![^)]*(?:의견|표명|제한|불가|거절|한정|부적정))"
    r"[^)]{0,30}\))?")


def is_clean_label(raw) -> bool:
    """적정 라벨 표기인지. 서술형 적정은 분류 미탐일 수 있어 드러낸다."""
    compact = "".join(str(raw or "").split())
    parts = [part for part in re.split(r"[|/,]", compact) if part]
    return bool(parts) and all(
        re.fullmatch(rf"(?:{_CLEAN_LABEL})+", part) for part in parts)


def _join_distinct(values, limit: int = 4000) -> str | None:
    seen: list[str] = []
    for value in values:
        text = str(value or "").strip()
        if text and text not in seen:
            seen.append(text)
    if not seen:
        return None
    return " | ".join(seen)[:limit]


def parse_audit_rows(rows: list[dict],
                     expected_year: int | None = None) -> dict | None:
    """API list 행들에서 당기 감사의견 한 건을 만든다. 행이 없으면 None.

    전기/전전기로 명시된 행은 당기 의견으로 쓰지 않는다. 기간 표기가
    아예 없는 행만 있으면 표기 형식 변경에 대비해 그 행들을 쓴다.
    """
    if not isinstance(rows, list) or not rows:
        return None
    rows = [r for r in rows if isinstance(r, dict)]
    if not rows:
        return None

    def period(row) -> str:
        return "".join(str(row.get("bsns_year") or "").split())

    def numeric_year(row) -> int | None:
        text = period(row)
        return int(text) if re.fullmatch(r"[0-9]{4}", text) else None

    marked_current = [r for r in rows if "당기" in period(r)]
    numeric = [(r, numeric_year(r)) for r in rows
               if numeric_year(r) is not None]
    if numeric:
        target = expected_year if expected_year is not None \
            else max(y for _, y in numeric)
        numeric_current = [r for r, y in numeric if y == target]
    else:
        numeric_current = []
    explicit = marked_current or numeric or any(
        "전기" in period(r) for r in rows)
    if explicit:
        # 명확한 기간 행이 있으면 기간 불명 행은 섞지 않는다.
        current = marked_current + [
            r for r in numeric_current if r not in marked_current]
        if not current:
            return None
    else:
        current = rows
    # 접수번호는 최종 분류를 결정한 행들의 것만 쓴다. 남의 행 번호를
    # 빌리면 강등 가드를 통과할 수 있고, 차단 행 번호를 버리면
    # 과거 보고서로 차단이 풀릴 수 있다. 결정 행 중 하나라도 번호가
    # 없거나 형식이 틀리면 출처 불명(None)으로 둔다.
    opinion_class = classify_opinion(
        [r.get("adt_opinion") for r in current])
    if opinion_class in BLOCK_CLASSES:
        # 차단 해제 기준은 모든 차단 행의 최신 유효 접수번호다.
        # 등급이 달라도(의견거절+부적정) 최신 차단 근거를 버리면
        # 그보다 오래된 보고서로 차단이 풀린다.
        block_rows = [
            r for r in current
            if _classify_one(r.get("adt_opinion")) in BLOCK_CLASSES]
        block_rcepts = [
            str(r.get("rcept_no") or "").strip() for r in block_rows]
        if block_rcepts and all(
                re.fullmatch(r"[0-9]{14}", x) for x in block_rcepts):
            rcept_no = max(block_rcepts)
        else:
            # 번호 없는 차단 행은 최신 근거일 수 있다. 출처 불명
            # 차단은 자동 강등을 막는 보초값으로 저장하고, 해제는
            # 수동 경로(--allow-downgrade)로만 한다.
            rcept_no = "99999999999999"
    else:
        deciding = [r for r in current
                    if _classify_one(r.get("adt_opinion"))
                    == opinion_class]
        rcept_candidates = [
            str(r["rcept_no"]).strip() for r in deciding
            if re.fullmatch(r"[0-9]{14}",
                            str(r.get("rcept_no") or "").strip())]
        rcept_no = min(rcept_candidates) \
            if len(rcept_candidates) == len(deciding) else None
    return {
        "opinion_class": opinion_class,
        "opinion_raw": _join_distinct(
            [r.get("adt_opinion") for r in current]),
        "adtor": _join_distinct([r.get("adtor") for r in current], 500),
        "rcept_no": rcept_no,
        "emphs_matter": _join_distinct(
            [r.get("emphs_matter") for r in current]),
    }


def _validate_key(corp_code, bsns_year) -> tuple[str, int]:
    corp = str(corp_code or "").strip()
    if not _CORP_CODE_RE.match(corp):
        raise ValueError(f"corp_code 형식 오류: {corp_code!r}")
    if isinstance(bsns_year, bool):
        raise ValueError(f"bsns_year 형식 오류: {bsns_year!r}")
    if isinstance(bsns_year, str) and not re.fullmatch(
            r"[0-9]{4}", bsns_year.strip()):
        raise ValueError(f"bsns_year 형식 오류: {bsns_year!r}")
    if isinstance(bsns_year, float) and not bsns_year.is_integer():
        raise ValueError(f"bsns_year 형식 오류: {bsns_year!r}")
    try:
        year = int(bsns_year)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"bsns_year 형식 오류: {bsns_year!r}") from None
    if not 2000 <= year <= 2100:
        raise ValueError(f"bsns_year 범위 오류: {bsns_year!r}")
    return corp, year


def _valid_rcept_no(value) -> bool:
    return isinstance(value, str) \
        and re.fullmatch(r"[0-9]{14}", value.strip()) is not None


def _norm_rcept_no(value) -> str | None:
    """유효한 접수번호만 남긴다. 비정상 값은 출처 불명(None)이다."""
    if _valid_rcept_no(value):
        return value.strip()
    return None


def upsert_audit_opinion(conn, corp_code: str, bsns_year: int,
                         parsed: dict,
                         latest_rcept_no=None) -> str:
    """'saved' / 'downgraded'(차단 해제) / 'preserved'(가드 보존).

    latest_rcept_no는 최신 사업보고서(정정 포함) 접수번호다.
    비차단 응답이 그 접수를 반영했다고 증명하지 못하면(응답
    접수번호가 더 오래됐거나 없거나 깨짐) 기존 차단 의견을
    해제하지 않는다. 예: 기존 disclaimer(20270301000001) 뒤에
    중간 clean(20270310000001)이 오고 최신 정정
    20270320000001의 의견은 아직 확인되지 않은 경우, 중간
    clean으로 차단을 풀면 정정에서 다시 차단이 될 수 있는
    구간을 clean으로 통과시킨다. latest_rcept_no를 주지 않는
    호출자(수동 적재)는 기존 정책(차단보다 최신인 비차단만
    해제)을 그대로 쓴다.

    기존 정상 의견보다 오래된 비차단 응답의 역갱신도 막는다.
    오래된 차단 의견이 정상 의견을 덮는 보수적 저장은 기존
    정책대로 허용한다.
    """
    corp_code, bsns_year = _validate_key(corp_code, bsns_year)
    if not isinstance(parsed, dict) \
            or parsed.get("opinion_class") not in CLASS_KO:
        raise ValueError(f"parsed 의견 형식 오류: {parsed!r}")
    incoming_class = parsed["opinion_class"]
    incoming_rcept = _norm_rcept_no(parsed.get("rcept_no"))
    latest_provided = latest_rcept_no is not None
    latest_rcept = _norm_rcept_no(latest_rcept_no)
    with conn.cursor() as cur:
        cur.execute(
            "SELECT opinion_class, rcept_no FROM audit_opinions "
            "WHERE corp_code = %s AND bsns_year = %s",
            (corp_code, bsns_year))
        row = cur.fetchone()
        previous = row[0] if row else None
        previous_rcept = _norm_rcept_no(row[1]) if row else None
        if previous is not None:
            if previous in BLOCK_CLASSES \
                    and incoming_class not in BLOCK_CLASSES:
                if incoming_class == "other" \
                        or incoming_rcept is None \
                        or previous_rcept is None \
                        or incoming_rcept <= previous_rcept \
                        or (latest_provided
                            and (latest_rcept is None
                                 or incoming_rcept < latest_rcept)):
                    return "preserved"
            elif previous in BLOCK_CLASSES \
                    and incoming_class in BLOCK_CLASSES:
                if incoming_rcept is None or (
                        previous_rcept is not None
                        and incoming_rcept < previous_rcept):
                    return "preserved"
            elif previous not in BLOCK_CLASSES \
                    and incoming_class not in BLOCK_CLASSES:
                # 정상 의견 역갱신 방지. 같은 접수번호 재파싱은 허용.
                if previous_rcept is not None and (
                        incoming_rcept is None
                        or incoming_rcept < previous_rcept):
                    return "preserved"
        cur.execute(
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
            WHERE NOT (
                -- 차단 해제 가드: 최신 정정 미반영 비차단 응답 포함
                (audit_opinions.opinion_class IN
                     ('disclaimer', 'adverse')
                 AND EXCLUDED.opinion_class NOT IN
                     ('disclaimer', 'adverse')
                 AND (EXCLUDED.opinion_class = 'other'
                      OR EXCLUDED.rcept_no IS NULL
                      OR EXCLUDED.rcept_no !~ '^[0-9]{14}$'
                      OR audit_opinions.rcept_no IS NULL
                      OR audit_opinions.rcept_no !~ '^[0-9]{14}$'
                      OR EXCLUDED.rcept_no <= audit_opinions.rcept_no
                      OR (%s AND (%s::char(14) IS NULL
                                  OR EXCLUDED.rcept_no
                                     < %s::char(14)))))
                -- 오래된 차단 의견으로 기존 차단을 교체하지 않는다
                OR (audit_opinions.opinion_class IN
                        ('disclaimer', 'adverse')
                    AND EXCLUDED.opinion_class IN
                        ('disclaimer', 'adverse')
                    AND (EXCLUDED.rcept_no IS NULL
                         OR EXCLUDED.rcept_no !~ '^[0-9]{14}$'
                         OR (audit_opinions.rcept_no IS NOT NULL
                             AND audit_opinions.rcept_no
                                 ~ '^[0-9]{14}$'
                             AND EXCLUDED.rcept_no
                                 < audit_opinions.rcept_no)))
                -- 정상 의견 역갱신 방지. 기존 접수번호가 NULL이면
                -- 역갱신으로 보지 않는다(Python 사전 판정과 동일).
                -- IS NOT NULL을 명시하지 않으면 NULL ~ 정규식이
                -- NULL이 돼 WHERE NOT(NULL)로 갱신 전체가 거부된다
                -- (클로드·챗지피티 v3 지적). 차단 해제 분기는
                -- 건드리지 않는다.
                OR (audit_opinions.opinion_class NOT IN
                        ('disclaimer', 'adverse')
                    AND EXCLUDED.opinion_class NOT IN
                        ('disclaimer', 'adverse')
                    AND audit_opinions.rcept_no IS NOT NULL
                    AND audit_opinions.rcept_no ~ '^[0-9]{14}$'
                    AND (EXCLUDED.rcept_no IS NULL
                         OR EXCLUDED.rcept_no !~ '^[0-9]{14}$'
                         OR EXCLUDED.rcept_no
                            < audit_opinions.rcept_no)))
            """,
            (corp_code, bsns_year, incoming_class,
             parsed.get("opinion_raw"), parsed.get("adtor"),
             incoming_rcept, parsed.get("emphs_matter"),
             latest_provided, latest_rcept, latest_rcept),
        )
        if cur.rowcount == 0:
            return "preserved"
        if previous in BLOCK_CLASSES \
                and parsed["opinion_class"] not in BLOCK_CLASSES:
            return "downgraded"
        return "saved"


def audit_table_exists(conn) -> bool:
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass('public.audit_opinions')")
        row = cur.fetchone()
        return bool(row) and row[0] is not None


def load_collection_jsonl_with_stats(
        path: str | Path) -> tuple[dict[tuple[str, int], dict], dict]:
    """전수 수집 jsonl에서 status 000 건만 (기업, 연도)별로 접는다.

    같은 키가 여러 번 나오면 마지막 줄이 이기되, 나중 줄이 판정 불가
    (other)인데 먼저 차단 의견(의견거절·부적정)이 잡혀 있으면 차단
    의견을 유지한다. 재시도 빈 응답이 차단 신호를 지우면 안 된다.
    013(자료 없음)과 ERR은 의견이 아니므로 넣지 않는다.
    깨진 줄·잘못된 키는 줄 번호를 붙여 ValueError로 드러낸다.
    """
    opinions: dict[tuple[str, int], dict] = {}
    stats = {"lines": 0, "skipped_status": 0, "empty_rows": 0,
             "prior_only_rows": 0, "duplicates": 0,
             "block_kept_over_other": 0, "block_conflict_kept": 0}
    with open(path, encoding="utf-8") as handle:
        for lineno, line in enumerate(handle, 1):
            if not line.strip():
                continue
            stats["lines"] += 1
            try:
                record = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    f"{path}:{lineno} JSON 파싱 실패: {exc}") from exc
            if not isinstance(record, dict):
                raise ValueError(f"{path}:{lineno} 레코드가 객체가 아님")
            if record.get("status") != "000":
                stats["skipped_status"] += 1
                continue
            try:
                key = _validate_key(record.get("corp_code"),
                                    record.get("req_year"))
            except ValueError as exc:
                raise ValueError(f"{path}:{lineno} {exc}") from exc
            rows = record.get("rows")
            if rows is not None and not isinstance(rows, list):
                raise ValueError(f"{path}:{lineno} rows가 목록이 아님")
            for row in rows or []:
                if isinstance(row, dict) and row.get("corp_code") \
                        and str(row["corp_code"]).strip() != key[0]:
                    raise ValueError(
                        f"{path}:{lineno} 행 corp_code 불일치: "
                        f"{row['corp_code']!r} != {key[0]!r}")
            parsed = parse_audit_rows(rows or [], expected_year=key[1])
            if parsed is None:
                if rows and all(
                        isinstance(r, dict)
                        and "전기" in "".join(
                            str(r.get("bsns_year") or "").split())
                        for r in rows):
                    stats["prior_only_rows"] += 1
                else:
                    stats["empty_rows"] += 1
                continue
            if key in opinions:
                stats["duplicates"] += 1
                previous = opinions[key]
                if previous["opinion_class"] in BLOCK_CLASSES \
                        and parsed["opinion_class"] in BLOCK_CLASSES \
                        and previous.get("rcept_no") \
                        and (not parsed.get("rcept_no")
                             or parsed["rcept_no"]
                             < previous["rcept_no"]):
                    stats["block_conflict_kept"] += 1
                    continue
                if previous["opinion_class"] in BLOCK_CLASSES \
                        and parsed["opinion_class"] not in BLOCK_CLASSES:
                    # 접수번호·정정 여부를 모르므로 차단 의견을 유지하고
                    # 충돌을 통계로 드러낸다.
                    if parsed["opinion_class"] == "other":
                        stats["block_kept_over_other"] += 1
                    else:
                        stats["block_conflict_kept"] += 1
                    continue
            opinions[key] = parsed
    return opinions, stats


def load_collection_jsonl(path: str | Path) -> dict[tuple[str, int], dict]:
    return load_collection_jsonl_with_stats(path)[0]
