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
WINDOW_DAYS = 90
HALT_WINDOW_DAYS = 30


def dart_url(rcept_no: str) -> str:
    return f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcept_no}"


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
    return {"warning": level, "reason": _reason(level, events, today),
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


def apply_llm_uplift(assessment: dict, llm_text: str) -> dict:
    """LLM 상향 적용 규칙(순수 로직).

    - 규칙 단계가 하한: LLM이 낮게 매겨도 내리지 않는다.
    - 상향은 근거 접수번호가 실제 이벤트 목록에 있을 때만 인정한다.
    - 상향 폭은 최대 +1단계. 규칙 0에서 LLM 2를 불러도 1까지만.
    """
    parsed = parse_llm_response(llm_text)
    llm_level = parsed["warning"]
    rule_level = int(assessment.get("warning") or 0)
    if llm_level is None or llm_level <= rule_level:
        return assessment
    known = {str(ev.get("rcept_no")) for ev in assessment.get("events", [])
             if ev.get("rcept_no")}
    cited = parsed["cited_rcept_no"]
    if not cited or cited not in known:
        return dict(assessment, llm_uplift_rejected=(
            f"LLM {llm_level}단계 상향 거부: 근거 접수번호 인용 없음/불일치"))
    new_level = min(llm_level, rule_level + 1, 2)
    return dict(assessment, warning=new_level, source="llm",
                cited_rcept_no=cited,
                reason=assessment["reason"]
                + f" / LLM이 접수번호 {cited} 인용해 {new_level}단계로 상향"
                + (f" ({parsed['reason']})" if parsed["reason"] else ""))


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
                      today: date | None = None) -> dict[str, dict]:
    """종목코드 -> 경고 평가 dict. events를 주입하면 네트워크 없이 동작.

    items(종목코드 -> 점수 dict)가 있고 LLM_API_KEY가 있으면 LLM 단계를
    시도한다. 상향은 접수번호 인용 시에만 최대 +1단계(apply_llm_uplift).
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

    result = {}
    for code in stock_codes:
        assessment = assess_events(by_code[code], today)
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
        out.append(item)
    return out
