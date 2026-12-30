"""공시 확인: 최근 신용 이벤트로 경고 단계(0/1/2)를 매긴다.

역할 분리(기획서 핵심):
- 차단 결정은 규칙 엔진(guardrail)만 내린다. 이 모듈은 차단하지 않는다.
- 이 모듈/LLM은 통과 종목에 경고 단계만 매긴다. 단계는 risk_budget의
  위험량 배수(0=1배, 1=1.5배, 2=3배)로만 반영돼 비중이 줄어든다.
- LLM이 규칙 기반 단계보다 낮게 매겨도 규칙 단계가 하한으로 남는다
  (LLM은 경고를 완화할 수 없고, 강하게만 할 수 있다).
- LLM 상향은 근거 공시 접수번호(rcept_no)를 인용할 때만, 최대 +1단계까지
  허용한다. 인용이 없거나 실제 이벤트 목록에 없는 번호면 상향하지 않는다.

경고 규칙(최근 90일 credit_events 기준, 고정 규칙이라 검증 가능):
- 2(강함): severity 3 이벤트가 90일 안에 있거나, severity 2 이상이 2건 이상
- 1(주의): severity 2 이벤트가 90일 안에 있거나, severity 1(거래정지)이 30일 안
- 0(없음): 그 외

LLM 호출은 환경변수 LLM_API_KEY가 있을 때만 시도한다. 없거나 실패하면
규칙 기반 단계를 그대로 쓴다. 본선에서는 주최 측 LLM 키를 여기에 꽂는다.

LLM 경고 파일(logs/llm_warnings.json)도 같은 규칙으로 연결한다.
API 키 없이 LLM(Muse 등)이 판단 기록을 읽고 파일로 경고를 남기면,
daily_run/intraday_check가 그 파일을 읽어 경고 단계를 올린다.
파일이 없거나 깨졌으면 규칙 단계만 쓴다. 파일 경고도 규칙 단계를
내릴 수 없고, 근거 접수번호가 실제 이벤트 목록에 있을 때만,
규칙 단계에서 최대 +1단계까지만 인정된다.

장중 당일 공시 직접 조회(N1 수정, 2026-12-30 클로드 재검수):
credit_events는 매일 06:00 KST 수집(daily_ingest)에서만 갱신되므로
06:00 이후 공시는 다음 날까지 credit_events에 없다. 그래서 장중
감시(intraday_check)는 보유·계획 종목에 대해 OpenDART list.json을
당일·corp_code 기준으로 직접 조회해(check_intraday_disclosures)
같은 분류 규칙으로 severity를 매기고, severity 3이면 장중 긴급
매도/매수 차단에, severity 1 이상 새 공시면 실행 창 안전 게이트에
반영한다. API 키는 환경변수 DART_API_KEY에서만 읽고 값은 기록·
예외 메시지에 남기지 않는다. 키가 없거나 corp_code를 모르거나
조회에 실패하면 "당일 공시 미확인"(unverified)으로 기록하고,
계획 매수는 fail-closed로 막는다(15:00 강제 실행도 풀지 못함).
보유 종목은 미확인만으로 팔지 않되 기록에 상태를 남긴다.

파일 형식(셋 중 하나):
  {"date": "2026-12-30",
   "warnings": {"005930": {"warning": 2, "reason": "한 줄 이유",
                            "cited_rcept_no": "20261230000001"}}}
  {"005930": {"warning": 2, "cited_rcept_no": "20261230000001"}}
  [{"stock_code": "005930", "warning": 2,
    "cited_rcept_no": "20261230000001"}]
date가 있으면 오늘 날짜와 같을 때만 적용한다(오래된 경고 재사용 방지).
"""
from __future__ import annotations

import json
import os
import re
import sys
import urllib.parse
import urllib.request
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from guardrail import DEFAULT_SUPABASE_URL, _get  # noqa: E402
from risk_budget import normalize_warning  # noqa: E402

EVENT_TYPE_KO = {
    "delisting": "상장폐지",
    "rehab": "회생절차",
    "bankruptcy": "부도",
    "dissolution": "해산",
    "admin_issue": "관리종목 지정",
    "audit_opinion": "감사의견 비적정",
    "delisting_cause": "상장폐지 사유",
    "substantive_review": "상장적격성 실질심사",
    "trading_halt": "거래정지",
}
# 공시 창 90일/거래정지 30일은 데이터 근거가 없는 사전 고정값이다.
# 관련 측정으로는 부실 이벤트가 늦게 온다는 것만 있다(1년 안
# 이벤트 212건 중 90일 안 발생은 41건, 19%). 즉 90일은 "사건이
# 다 드러나는 기간"이 아니라 최근 사건만 경고로 세는 신선도
# 창이며, 최적 길이는 검증되지 않았다. 민감도 확인:
# credit_events 이력에 창 30/90/180일을 적용해 경고 단계 분포와
# 단계 변경 건수를 비교한다. 운영 중에는 바꾸지 않는다.
WINDOW_DAYS = 90
HALT_WINDOW_DAYS = 30
# LLM이 경고 판단을 남기는 파일. daily_run/intraday_check는 각자의
# log_dir 아래 같은 이름 파일을 읽는다.
DEFAULT_LLM_WARNINGS_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "logs", "llm_warnings.json")


def dart_url(rcept_no: str) -> str:
    return f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcept_no}"


# --- 장중 당일 공시 직접 조회 -------------------------------------------
# 분류 규칙의 정본은 DB event_rules 테이블(migrations/003 + 009)이다.
# 아래 표는 장중 list.json 응답을 같은 규칙으로 분류하기 위한 사본이며,
# 규칙을 바꾸면 DB와 이 표를 함께 바꾼다. 한 공시에 여러 규칙이 걸리면
# rebuild_credit_events()의 DISTINCT ON ... ORDER BY severity DESC,
# rule_id와 같은 순서로 하나만 고른다.
# (rule_id, pattern, exclude, event_type, severity)
EVENT_RULES = (
    ("delisting", r"상장폐지",
     r"해제|취소|철회|해소|이의신청|관련|우려|정리매매|여부|안내|기간변경|이전상장|합병|자진",
     "delisting", 3),
    ("rehab", r"회생절차",
     r"해제|취소|철회|종결|폐지|자회사|종속회사|타법인", "rehab", 3),
    ("bankruptcy", r"부도",
     r"해제|취소|자회사|종속회사|타법인|출자법인|피보증|계약상대방|부도설",
     "bankruptcy", 3),
    ("dissolution", r"해산", r"취소|철회|종속회사|자회사",
     "dissolution", 3),
    ("admin_issue", r"관리종목\s*지정", r"해제|취소|철회|우려",
     "admin_issue", 2),
    ("audit_opinion", r"감사의견",
     r"(?<![부비])적정|해소|미진행|조회공시", "audit_opinion", 2),
    ("delisting_cause", r"상장폐지\s*사유", r"해제|취소|철회|해소|개선기간",
     "delisting_cause", 2),
    ("substantive_review", r"상장적격성\s*실질심사",
     r"해제|취소|철회|대상 제외|대상제외", "substantive_review", 2),
    ("trading_halt", r"거래정지",
     r"해제|취소|무상증자|병합|분할|액면|감자|전자등록|풍문|기간변경",
     "trading_halt", 1),
)
_COMPILED_EVENT_RULES = tuple(
    (rule_id, re.compile(pattern),
     re.compile(exclude) if exclude else None, event_type, severity)
    for rule_id, pattern, exclude, event_type, severity in EVENT_RULES)
OPENDART_LIST_URL = "https://opendart.fss.or.kr/api/list.json"


def classify_report_name(report_nm: str | None) -> dict | None:
    """보고서명 -> {rule_id, event_type, severity} 또는 None.

    DB event_rules와 같은 판정이다. 걸리는 규칙이 여럿이면
    severity가 높은 쪽, 같으면 rule_id 사전순으로 하나만 고른다.
    """
    name = str(report_nm or "")
    if not name:
        return None
    matched = [
        {"rule_id": rule_id, "event_type": event_type, "severity": severity}
        for rule_id, pattern, exclude, event_type, severity
        in _COMPILED_EVENT_RULES
        if pattern.search(name)
        and not (exclude is not None and exclude.search(name))]
    if not matched:
        return None
    matched.sort(key=lambda r: (-r["severity"], r["rule_id"]))
    return matched[0]


def classify_disclosure_rows(rows: list[dict],
                             stock_code: str | None = None) -> list[dict]:
    """list.json 행 목록 -> credit_events와 같은 모양의 이벤트 목록.

    분류 규칙에 걸린 공시만 남긴다. 걸리지 않은 당일 공시는
    raw_count로만 세고 이벤트로 만들지 않는다.
    """
    events = []
    for row in rows or []:
        classified = classify_report_name(row.get("report_nm"))
        if classified is None:
            continue
        raw_dt = str(row.get("rcept_dt") or "")
        if len(raw_dt) == 8 and raw_dt.isdigit():
            event_dt = f"{raw_dt[:4]}-{raw_dt[4:6]}-{raw_dt[6:]}"
        else:
            event_dt = raw_dt[:10]
        rcept_no = str(row["rcept_no"]) if row.get("rcept_no") else None
        events.append({
            **classified,
            "event_type_ko": EVENT_TYPE_KO.get(classified["event_type"],
                                               classified["event_type"]),
            "event_dt": event_dt,
            "rcept_no": rcept_no,
            "report_nm": row.get("report_nm"),
            "corp_code": row.get("corp_code"),
            "stock_code": row.get("stock_code") or stock_code,
            "source": "opendart_intraday",
            "url": dart_url(rcept_no) if rcept_no else None,
        })
    return events


def fetch_corp_code_map(stock_codes: list[str]) -> dict[str, str]:
    """종목코드 -> corp_code. Supabase companies 테이블 조회."""
    if not stock_codes:
        return {}
    base_url = os.environ.get("SUPABASE_URL", DEFAULT_SUPABASE_URL)
    anon_key = os.environ.get("SUPABASE_ANON_KEY")
    if not anon_key:
        raise RuntimeError("SUPABASE_ANON_KEY 환경변수가 없습니다.")
    codes = ",".join(stock_codes)
    path = ("companies?select=corp_code,stock_code"
            f"&stock_code=in.({urllib.parse.quote(codes, safe=',\"')})")
    rows = _get(path, base_url, anon_key)
    return {r["stock_code"]: r["corp_code"] for r in rows
            if r.get("stock_code") and r.get("corp_code")}


def _sanitize_error(error: Exception, api_key: str | None = None) -> str:
    """예외 문자열에서 API 키가 새지 않게 지운다."""
    text = str(error)
    if api_key:
        text = text.replace(api_key, "***")
    return text


def fetch_today_disclosure_rows(corp_code: str, today: date | None = None,
                                api_key: str | None = None,
                                opener=None, timeout: int = 30) -> list[dict]:
    """OpenDART list.json 당일 공시 행 목록(corp_code 기준, 전 페이지).

    키는 인자나 환경변수 DART_API_KEY에서만 읽는다. 요청 URL에 키가
    들어가므로 네트워크 예외는 종류만 남기고 문자열을 그대로
    올리지 않는다. status 013(조회된 데이터 없음)은 빈 목록이다.
    """
    today = today or date.today()
    key = api_key if api_key is not None else os.environ.get("DART_API_KEY")
    if not key:
        raise RuntimeError("DART_API_KEY 환경변수가 없습니다.")
    if opener is None:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler())
    rows: list[dict] = []
    page = 1
    while True:
        query = urllib.parse.urlencode({
            "crtfc_key": key,
            "corp_code": corp_code,
            "bgn_de": today.strftime("%Y%m%d"),
            "end_de": today.strftime("%Y%m%d"),
            "page_no": str(page),
            "page_count": "100",
        })
        req = urllib.request.Request(
            f"{OPENDART_LIST_URL}?{query}",
            headers={"User-Agent": "opendart-credit-risk"})
        try:
            with opener.open(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except Exception as e:  # URL(키 포함)이 예외에 섞일 수 있어 종류만
            raise RuntimeError(
                f"OpenDART list.json 조회 실패(corp_code={corp_code}): "
                f"{type(e).__name__}") from None
        status = str(data.get("status") or "")
        if status == "013":  # 조회된 데이터가 없습니다
            break
        if status != "000":
            message = _sanitize_error(
                RuntimeError(str(data.get("message") or "")), key)
            raise RuntimeError(
                f"OpenDART list.json status={status} {message}".strip())
        rows.extend(data.get("list") or [])
        try:
            total_page = int(data.get("total_page") or 1)
        except (TypeError, ValueError):
            total_page = 1
        if page >= total_page:
            break
        page += 1
    return rows


def check_intraday_disclosures(stock_codes: list[str],
                               corp_code_map: dict | None = None,
                               today: date | None = None,
                               api_key: str | None = None,
                               fetch_rows=None) -> dict[str, dict]:
    """보유·계획 종목의 당일 공시를 OpenDART에서 직접 조회한다.

    반환: 종목코드 -> {status: "checked"|"unverified", checked: bool,
    corp_code, raw_count(당일 공시 전체 건수), events(분류된 신용
    이벤트), error}. 키 없음/corp_code 없음/조회 실패는 예외를
    올리지 않고 unverified로 남긴다. 호출자(intraday_check)가
    계획 매수를 fail-closed로 막고 기록에 상태를 남긴다.
    fetch_rows(corp_code, today) -> 행 목록을 주입하면 네트워크
    없이 테스트할 수 있고, 그때는 키가 없어도 된다(목 전용).
    """
    today = today or date.today()
    codes = list(dict.fromkeys(stock_codes or []))
    result = {code: {"status": "unverified", "checked": False,
                     "corp_code": None, "raw_count": None,
                     "events": [], "error": None, "date": today.isoformat()}
              for code in codes}
    if not codes:
        return result
    key = api_key if api_key is not None else os.environ.get("DART_API_KEY")
    if fetch_rows is None and not key:
        for entry in result.values():
            entry["error"] = ("DART_API_KEY 환경변수 없음: "
                              "당일 공시 미확인")
        return result
    if corp_code_map is None:
        try:
            corp_code_map = fetch_corp_code_map(codes)
        except Exception as e:
            for entry in result.values():
                entry["error"] = (f"corp_code 조회 실패: "
                                  f"{_sanitize_error(e, key)}")
            return result
    for code in codes:
        entry = result[code]
        corp_code = (corp_code_map or {}).get(code)
        entry["corp_code"] = corp_code
        if not corp_code:
            entry["error"] = "corp_code 없음: 당일 공시 미확인"
            continue
        try:
            if fetch_rows is not None:
                rows = fetch_rows(corp_code, today)
            else:
                rows = fetch_today_disclosure_rows(
                    corp_code, today=today, api_key=key)
        except Exception as e:
            entry["error"] = _sanitize_error(e, key)
            continue
        entry.update(status="checked", checked=True,
                     raw_count=len(rows or []),
                     events=classify_disclosure_rows(rows, stock_code=code),
                     error=None)
    return result


def merge_intraday_disclosures(disclosures: dict | None,
                               intraday: dict | None,
                               today: date | None = None) -> dict:
    """credit_events 평가에 장중 직접 조회 결과를 합친 새 dict.

    같은 접수번호는 한 번만 센다. 경고 단계는 기존 단계와 합친
    이벤트 기준 규칙 단계 중 높은 쪽이라, 장중 공시로 단계가
    내려가지 않는다. 미확인 종목은 상태·사유를 평가에 남긴다.
    """
    today = today or date.today()
    out = {code: dict(assessment)
           for code, assessment in (disclosures or {}).items()}
    for code, check in (intraday or {}).items():
        base = dict(out.get(code) or {"warning": 0, "rule_warning": 0,
                                      "reason": "최근 90일 신용 이벤트 없음",
                                      "events": [], "source": "rule"})
        existing = list(base.get("events") or [])
        known = {str(ev.get("rcept_no")) for ev in existing
                 if ev.get("rcept_no")}
        new_events = [ev for ev in check.get("events") or []
                      if str(ev.get("rcept_no")) not in known]
        merged = sorted(new_events + existing,
                        key=lambda e: str(e.get("event_dt")), reverse=True)
        for ev in merged:
            ev.setdefault("event_type_ko",
                          EVENT_TYPE_KO.get(ev.get("event_type"),
                                            ev.get("event_type")))
            if ev.get("rcept_no") and not ev.get("url"):
                ev["url"] = dart_url(str(ev["rcept_no"]))
        rule_level = warning_level(merged, today)
        base["warning"] = max(int(base.get("warning") or 0), rule_level)
        base["rule_warning"] = max(int(base.get("rule_warning") or 0),
                                   rule_level)
        base["events"] = merged
        base["intraday_disclosure_status"] = check.get("status")
        base["intraday_disclosure_error"] = check.get("error")
        base["intraday_disclosure_raw_count"] = check.get("raw_count")
        base["intraday_disclosure_events"] = check.get("events") or []
        base["corp_code"] = check.get("corp_code")
        reason = str(base.get("reason") or "")
        if new_events:
            top = max(int(ev.get("severity") or 0) for ev in new_events)
            reason += (f" / 장중 직접 조회 새 공시 {len(new_events)}건"
                       f"(최대 심각도 {top})")
            if base.get("source") in (None, "rule"):
                base["source"] = "rule+opendart_intraday"
        elif check.get("status") != "checked":
            reason += f" / 당일 공시 미확인({check.get('error')})"
        base["reason"] = reason
        out[code] = base
    return out


def fetch_events(stock_codes: list[str], days: int = WINDOW_DAYS,
                 today: date | None = None) -> list[dict]:
    """최근 days일 credit_events 행 목록. SUPABASE_URL/SUPABASE_ANON_KEY 사용."""
    if not stock_codes:
        return []
    base_url = os.environ.get("SUPABASE_URL", DEFAULT_SUPABASE_URL)
    anon_key = os.environ.get("SUPABASE_ANON_KEY")
    if not anon_key:
        raise RuntimeError("SUPABASE_ANON_KEY 환경변수가 없습니다.")
    since = ((today or date.today()) - timedelta(days=days)).isoformat()
    codes = ",".join(stock_codes)
    path = (
        "credit_events?select=event_type,severity,event_dt,rcept_no,"
        "companies!inner(corp_name,stock_code)"
        f"&event_dt=gte.{since}"
        f"&companies.stock_code=in.({urllib.parse.quote(codes, safe=',\"')})"
        "&order=event_dt.desc&limit=500"
    )
    return _get(path, base_url, anon_key)


def _event_date(ev: dict) -> date | None:
    raw = str(ev.get("event_dt") or "")[:10]
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def warning_level(events: list[dict], today: date | None = None) -> int:
    """순수 로직: 한 종목의 이벤트 목록 -> 경고 단계 0/1/2. 네트워크 없음."""
    today = today or date.today()
    sev2_count = 0
    level = 0
    for ev in events:
        dt = _event_date(ev)
        if dt is None:
            continue
        age = (today - dt).days
        if age < 0 or age > WINDOW_DAYS:
            continue
        sev = int(ev.get("severity") or 0)
        if sev >= 3:
            return 2
        if sev == 2:
            sev2_count += 1
            level = max(level, 1)
        elif sev == 1 and age <= HALT_WINDOW_DAYS:
            level = max(level, 1)
    if sev2_count >= 2:
        return 2
    return level


def _reason(level: int, events: list[dict], today: date) -> str:
    if level == 0 or not events:
        return "최근 90일 신용 이벤트 없음"
    recent = [e for e in events
              if (d := _event_date(e)) is not None
              and 0 <= (today - d).days <= WINDOW_DAYS]
    if not recent:
        return "최근 90일 신용 이벤트 없음"
    top = max(recent, key=lambda e: (int(e.get("severity") or 0),
                                     str(e.get("event_dt"))))
    name = EVENT_TYPE_KO.get(top.get("event_type"), top.get("event_type"))
    return (f"경고 {level}단계: {str(top.get('event_dt'))[:10]} {name}"
            f"(심각도 {top.get('severity')}) 등 최근 90일 {len(recent)}건")


def assess_events(events: list[dict], today: date | None = None) -> dict:
    """한 종목 이벤트 목록 -> {warning, reason, events(링크 포함), source}."""
    today = today or date.today()
    level = warning_level(events, today)
    enriched = []
    for ev in sorted(events, key=lambda e: str(e.get("event_dt")), reverse=True):
        enriched.append({
            "event_type": ev.get("event_type"),
            "event_type_ko": EVENT_TYPE_KO.get(ev.get("event_type"),
                                               ev.get("event_type")),
            "severity": ev.get("severity"),
            "event_dt": str(ev.get("event_dt"))[:10],
            "rcept_no": ev.get("rcept_no"),
            "url": dart_url(ev["rcept_no"]) if ev.get("rcept_no") else None,
        })
    return {"warning": level, "rule_warning": level,
            "reason": _reason(level, events, today),
            "events": enriched, "source": "rule"}


# --- LLM 인터페이스 -------------------------------------------------------
# LLM은 경고 단계(0/1/2)와 한 줄 이유만 낸다. 차단 여부, 비중, 주문
# 수량은 LLM이 정하지 않는다. 그건 guardrail/risk_budget 고정 규칙이다.

def build_llm_prompt(item: dict, events: list[dict]) -> str:
    """종목 정보(점수 포함)와 최근 공시 목록으로 LLM 프롬프트를 만든다."""
    lines = [
        "너는 주식 리스크 조사관이다. 아래 종목의 최근 공시를 읽고",
        "경고 단계만 판정하라. 매수 차단 여부는 규칙 엔진이 이미 정했으므로",
        "차단/매수 결정을 내리지 마라. 숫자 계산도 하지 마라.",
        "",
        f"종목: {item.get('corp_name') or ''} ({item.get('stock_code')})",
        f"리스크 구간: {item.get('band')}, Z″ 점수: {item.get('z2')}, "
        f"자본잠식률: {item.get('impairment_pct')}%",
        "",
        "최근 90일 신용 이벤트 공시:",
    ]
    if events:
        for ev in events:
            name = EVENT_TYPE_KO.get(ev.get("event_type"), ev.get("event_type"))
            lines.append(f"- {str(ev.get('event_dt'))[:10]} {name} "
                         f"(심각도 {ev.get('severity')}, "
                         f"접수번호 {ev.get('rcept_no')}) {ev.get('url') or ''}")
    else:
        lines.append("- 없음")
    lines += [
        "",
        "경고 단계 기준: 0=없음, 1=주의(관리종목 지정 등), "
        "2=강함(회생·부도·상장폐지급).",
        "규칙 단계보다 높게 매기려면 근거 공시의 접수번호를 반드시 인용하라.",
        "접수번호 인용이 없으면 상향은 인정되지 않는다.",
        'JSON 하나로만 답하라: {"warning": 0, "reason": "한 줄 이유", '
        '"cited_rcept_no": "근거 접수번호 또는 null"}',
    ]
    return "\n".join(lines)


def parse_llm_warning(text: str) -> int | None:
    """LLM 응답에서 경고 단계 0/1/2를 파싱한다. 실패하면 None."""
    if not text:
        return None
    m = re.search(r"\{[^{}]*\}", text, re.S)
    if m:
        try:
            value = json.loads(m.group(0)).get("warning")
            if value in (0, 1, 2):
                return int(value)
        except (ValueError, AttributeError):
            pass
    m = re.search(r"(?:warning|경고(?:\s*단계)?)\s*[:=]?\s*([0-2])", text)
    if m:
        return int(m.group(1))
    stripped = text.strip()
    if stripped in ("0", "1", "2"):
        return int(stripped)
    return None


def parse_llm_response(text: str) -> dict:
    """LLM 응답 -> {warning, cited_rcept_no, reason}. 실패 시 warning None."""
    result = {"warning": parse_llm_warning(text),
              "cited_rcept_no": None, "reason": ""}
    if not text:
        return result
    m = re.search(r"\{[^{}]*\}", text, re.S)
    if m:
        try:
            data = json.loads(m.group(0))
            cited = data.get("cited_rcept_no") or data.get("rcept_no")
            if cited:
                result["cited_rcept_no"] = str(cited).strip()
            result["reason"] = str(data.get("reason") or "")
        except (ValueError, AttributeError):
            pass
    if not result["cited_rcept_no"]:
        # 본문에 접수번호(14자리 숫자)를 직접 인용한 경우도 인정
        m = re.search(r"\b\d{14}\b", text)
        if m:
            result["cited_rcept_no"] = m.group(0)
    return result


def _apply_llm_level(assessment: dict, llm_level, cited,
                     reason_text: str = "", source: str = "llm") -> dict:
    """LLM 상향 공통 규칙(API 응답과 경고 파일이 같은 경계를 쓴다).

    - 규칙 단계(rule_warning)가 하한: LLM이 낮게 매겨도 내리지 않는다.
    - 상향은 근거 접수번호가 실제 이벤트 목록에 있을 때만 인정한다.
    - 상향 폭은 규칙 단계에서 최대 +1. 파일과 API가 겹쳐도 합쳐서
      +1을 넘지 않는다(rule_warning 기준 상한).
    """
    rule_level = int(assessment.get("rule_warning",
                                    assessment.get("warning") or 0))
    current = int(assessment.get("warning") or 0)
    if llm_level is None or isinstance(llm_level, bool):
        return assessment
    try:
        llm_level = int(llm_level)
    except (TypeError, ValueError):
        return assessment
    if llm_level not in (0, 1, 2):
        return dict(assessment, llm_uplift_rejected=(
            f"LLM 경고 단계 {llm_level} 거부: 0/1/2만 허용"))
    if llm_level <= current:
        # 내릴 수 없다. 파일/API 판단 자체는 기록으로 남긴다.
        return dict(assessment, rule_warning=rule_level,
                    llm_file_warning=llm_level if source == "llm_file"
                    else assessment.get("llm_file_warning"))
    known = {str(ev.get("rcept_no")) for ev in assessment.get("events", [])
             if ev.get("rcept_no")}
    cited = str(cited).strip() if cited else None
    if not cited or cited not in known:
        return dict(assessment, rule_warning=rule_level,
                    llm_uplift_rejected=(
                        f"LLM {llm_level}단계 상향 거부: "
                        "근거 접수번호 인용 없음/불일치"))
    new_level = min(llm_level, rule_level + 1, 2)
    if new_level <= current:
        return dict(assessment, rule_warning=rule_level)
    label = "LLM 경고 파일이" if source == "llm_file" else "LLM이"
    return dict(assessment, warning=new_level, rule_warning=rule_level,
                source=source, cited_rcept_no=cited,
                reason=assessment.get("reason", "")
                + f" / {label} 접수번호 {cited} 인용해 {new_level}단계로 상향"
                + (f" ({reason_text})" if reason_text else ""))


def apply_llm_uplift(assessment: dict, llm_text: str) -> dict:
    """LLM API 응답 상향 적용(순수 로직). 경계는 _apply_llm_level 참조."""
    parsed = parse_llm_response(llm_text)
    return _apply_llm_level(assessment, parsed["warning"],
                            parsed["cited_rcept_no"], parsed["reason"],
                            source="llm")


def _normalize_llm_warning_entries(data, today: date) -> dict[str, dict]:
    """경고 파일 내용 -> {종목코드: entry}. 형식이 달라도 받아준다."""
    if isinstance(data, dict) and isinstance(data.get("warnings"),
                                             (dict, list)):
        file_date = str(data.get("date") or data.get("generated_at")
                        or "")[:10]
        if file_date and file_date != today.isoformat():
            return {}  # 오래된 경고 파일은 재사용하지 않는다
        data = data["warnings"]
    entries: dict[str, dict] = {}
    if isinstance(data, dict):
        items = data.items()
    elif isinstance(data, list):
        items = [(e.get("stock_code") or e.get("code"), e)
                 for e in data if isinstance(e, dict)]
    else:
        return {}
    for code, entry in items:
        if not code:
            continue
        if isinstance(entry, (int, float)) and not isinstance(entry, bool):
            entry = {"warning": entry}  # 인용이 없어 상향은 거부된다
        if not isinstance(entry, dict):
            continue
        entry_date = str(entry.get("date") or "")[:10]
        if entry_date and entry_date != today.isoformat():
            continue
        entries[str(code)] = entry
    return entries


def load_llm_warnings(path: str | None = None,
                      today: date | None = None) -> dict[str, dict]:
    """logs/llm_warnings.json 읽기. 없거나 깨졌으면 빈 dict(규칙만)."""
    today = today or date.today()
    path = path or DEFAULT_LLM_WARNINGS_PATH
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return _normalize_llm_warning_entries(data, today)


def apply_llm_warning_entries(assessments: dict[str, dict],
                              entries: dict[str, dict] | None) -> dict:
    """경고 파일 항목을 평가 dict들에 적용한 새 dict 반환.

    내릴 수 없고, 접수번호 인용 필수, 규칙 단계에서 최대 +1.
    항목이 없는 종목은 그대로다.
    """
    if not entries:
        return assessments
    out = {}
    for code, assessment in assessments.items():
        entry = entries.get(code)
        if not entry:
            out[code] = assessment
            continue
        cited = entry.get("cited_rcept_no") or entry.get("rcept_no")
        out[code] = _apply_llm_level(
            assessment, entry.get("warning"), cited,
            str(entry.get("reason") or ""), source="llm_file")
    return out


def apply_llm_warnings_file(assessments: dict[str, dict],
                            path: str | None = None,
                            today: date | None = None) -> dict:
    """경고 파일을 읽어 적용한다. 파일이 없으면 규칙 단계 그대로."""
    return apply_llm_warning_entries(
        assessments, load_llm_warnings(path, today=today))


def _call_llm(prompt: str) -> str:
    """LLM_API_KEY가 있을 때만 호출하는 자리(OpenAI 호환 chat completions).

    본선 주최 측 키/엔드포인트가 정해지면 LLM_API_URL/LLM_MODEL로 맞춘다.
    """
    api_key = os.environ["LLM_API_KEY"]
    url = os.environ.get("LLM_API_URL",
                         "https://api.openai.com/v1/chat/completions")
    model = os.environ.get("LLM_MODEL", "gpt-4o-mini")
    body = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0,
    }).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
    })
    opener = urllib.request.build_opener(urllib.request.ProxyHandler())
    with opener.open(req, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data["choices"][0]["message"]["content"]


def check_disclosures(stock_codes: list[str],
                      items: dict[str, dict] | None = None,
                      events: list[dict] | None = None,
                      today: date | None = None,
                      llm_warnings: dict | None = None,
                      llm_warnings_path: str | None = None) -> dict[str, dict]:
    """종목코드 -> 경고 평가 dict. events를 주입하면 네트워크 없이 동작.

    llm_warnings(항목 dict)나 llm_warnings_path(logs/llm_warnings.json)를
    주면 LLM 경고 파일을 규칙 단계 위에 적용한다. 파일이 없으면 규칙만
    쓴다. items가 있고 LLM_API_KEY가 있으면 LLM API 단계도 시도한다.
    어느 쪽이든 상향은 접수번호 인용 시에만, 규칙 단계에서 최대 +1까지다.
    LLM 실패 시 규칙 단계만 쓴다.
    """
    today = today or date.today()
    if events is None:
        events = fetch_events(stock_codes, today=today)
    by_code: dict[str, list[dict]] = {c: [] for c in stock_codes}
    for ev in events:
        code = (ev.get("companies") or {}).get("stock_code") \
            or ev.get("stock_code")
        if code in by_code:
            by_code[code].append(ev)

    if llm_warnings is None and llm_warnings_path:
        llm_warnings = load_llm_warnings(llm_warnings_path, today=today)
    result = {}
    for code in stock_codes:
        assessment = assess_events(by_code[code], today)
        if llm_warnings:
            assessment = apply_llm_warning_entries(
                {code: assessment}, llm_warnings)[code]
        if items and os.environ.get("LLM_API_KEY"):
            try:
                prompt = build_llm_prompt(items.get(code, {"stock_code": code}),
                                          assessment["events"])
                assessment = apply_llm_uplift(assessment, _call_llm(prompt))
            except Exception as e:  # LLM 실패가 운영 기록을 막으면 안 된다
                print(f"경고: LLM 공시 확인 실패({code}), 규칙 단계 사용: {e}",
                      file=sys.stderr)
        result[code] = assessment
    return result


def attach_warnings(passed: list[dict],
                    warnings: dict[str, dict]) -> list[dict]:
    """통과 종목 dict에 llm_warning/공시 이유/이벤트를 붙인 새 목록 반환."""
    out = []
    for item in passed:
        item = dict(item)
        w = warnings.get(item["stock_code"]) or {}
        item["llm_warning"] = normalize_warning(w.get("warning", 0))
        item["disclosure_reason"] = w.get("reason", "")
        item["disclosure_events"] = w.get("events", [])
        item["disclosure_source"] = w.get("source", "rule")
        item["rule_warning"] = w.get("rule_warning")
        item["cited_rcept_no"] = w.get("cited_rcept_no")
        item["llm_uplift_rejected"] = w.get("llm_uplift_rejected")
        out.append(item)
    return out
