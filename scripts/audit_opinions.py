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
"""

from __future__ import annotations

import json
from pathlib import Path

BLOCK_CLASSES = ("disclaimer", "adverse")
CLASS_KO = {
    "disclaimer": "의견거절",
    "adverse": "부적정",
    "qualified": "한정",
    "clean": "적정",
    "other": "판정 불가",
}


def classify_opinion(raw_values) -> str:
    """의견 원문 목록(당기 행들)을 하나의 분류로 접는다."""
    text = " ".join(str(v or "") for v in raw_values)
    compact = "".join(text.split())
    # "거절" 단독 표기와 "의겨거절" 오타까지 의견거절로 잡는다.
    if "거절" in compact:
        return "disclaimer"
    if "부적정" in compact:
        return "adverse"
    if "한정" in compact:
        return "qualified"
    if "적정" in compact or "공정" in compact:
        return "clean"
    return "other"


def _join_distinct(values, limit: int = 4000) -> str | None:
    seen: list[str] = []
    for value in values:
        text = str(value or "").strip()
        if text and text not in seen:
            seen.append(text)
    if not seen:
        return None
    return " | ".join(seen)[:limit]


def parse_audit_rows(rows: list[dict]) -> dict | None:
    """API list 행들에서 당기 감사의견 한 건을 만든다. 행이 없으면 None."""
    if not rows:
        return None
    current = [r for r in rows if "당기" in (r.get("bsns_year") or "")]
    if not current:
        current = rows[:1]
    return {
        "opinion_class": classify_opinion(
            [r.get("adt_opinion") for r in current]),
        "opinion_raw": _join_distinct(
            [r.get("adt_opinion") for r in current]),
        "adtor": _join_distinct([r.get("adtor") for r in current], 500),
        "rcept_no": next(
            (r.get("rcept_no") for r in current if r.get("rcept_no")), None),
        "emphs_matter": _join_distinct(
            [r.get("emphs_matter") for r in current]),
    }


def upsert_audit_opinion(conn, corp_code: str, bsns_year: int,
                         parsed: dict) -> None:
    with conn.cursor() as cur:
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
            """,
            (corp_code, bsns_year, parsed["opinion_class"],
             parsed["opinion_raw"], parsed["adtor"], parsed["rcept_no"],
             parsed["emphs_matter"]),
        )


def audit_table_exists(conn) -> bool:
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass('public.audit_opinions')")
        return cur.fetchone()[0] is not None


def load_collection_jsonl(path: str | Path) -> dict[tuple[str, int], dict]:
    """전수 수집 jsonl에서 status 000 건만 (기업, 연도)별로 접는다.

    같은 키가 여러 번 나오면 마지막 줄이 이긴다(재시도 성공분).
    013(자료 없음)과 ERR은 의견이 아니므로 넣지 않는다.
    """
    opinions: dict[tuple[str, int], dict] = {}
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            record = json.loads(line)
            if record.get("status") != "000":
                continue
            parsed = parse_audit_rows(record.get("rows") or [])
            if parsed is None:
                continue
            opinions[(record["corp_code"], int(record["req_year"]))] = parsed
    return opinions
