"""리스크 가드레일: 규칙 엔진이 차단 결정을 내린다.

후보 종목코드 목록을 받아 Supabase risk_scores 최신 스냅샷을 조회하고,
critical/distress 구간 종목을 차단한다. 같은 사업연도 감사의견이
의견거절/부적정이면 구간 표지와 무관하게 critical로 차단한다
(점수 계산이 이미 critical로 판정하지만, 이중으로 확인한다).
LLM은 이 결정을 뒤집지 못한다.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from datetime import date

DEFAULT_SUPABASE_URL = "https://xncszelytoeesdaubtzz.supabase.co"
BLOCK_BANDS = {"critical", "distress"}
AUDIT_BLOCK_CLASSES = {"disclaimer", "adverse"}
AUDIT_CLASS_KO = {"disclaimer": "의견거절", "adverse": "부적정"}
SNAPSHOT_STALE_DAYS = 3  # 3일 초과 스냅샷으로는 신규 매수하지 않는다


def _get(path: str, base_url: str, anon_key: str) -> list[dict]:
    req = urllib.request.Request(
        base_url.rstrip("/") + "/rest/v1/" + path,
        headers={"apikey": anon_key, "Authorization": f"Bearer {anon_key}"},
    )
    with urllib.request.build_opener(urllib.request.ProxyHandler()).open(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_scores(stock_codes: list[str]) -> dict[str, dict]:
    """종목코드 -> 최신 스냅샷 행. 환경변수 SUPABASE_URL/SUPABASE_ANON_KEY 사용."""
    base_url = os.environ.get("SUPABASE_URL", DEFAULT_SUPABASE_URL)
    anon_key = (os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or os.environ.get("SUPABASE_ANON_KEY"))
    if not anon_key:
        raise RuntimeError("SUPABASE_ANON_KEY 환경변수가 없습니다.")
    latest = _get("risk_scores?select=snapshot_date&order=snapshot_date.desc&limit=1",
                  base_url, anon_key)
    if not latest:
        raise RuntimeError("risk_scores 스냅샷이 없습니다.")
    snapshot_date = latest[0]["snapshot_date"]
    codes = ",".join(stock_codes)
    quoted = urllib.parse.quote(codes, safe=',"')
    # 마이그레이션 014 전이면 audit_opinion_class 컬럼이 없어
    # 조회가 실패한다. 그때만 옛 컬럼 목록으로 다시 조회한다.
    for columns in (
            "band,z2,impairment_pct,bsns_year,snapshot_date,"
            "audit_opinion_class,companies!inner(corp_name,stock_code)",
            "band,z2,impairment_pct,bsns_year,snapshot_date,"
            "companies!inner(corp_name,stock_code)"):
        path = (f"risk_scores?select={columns}"
                f"&snapshot_date=eq.{snapshot_date}"
                f"&companies.stock_code=in.({quoted})")
        try:
            rows = _get(path, base_url, anon_key)
            break
        except urllib.error.HTTPError:
            if "audit_opinion_class" not in columns:
                raise
    return {r["companies"]["stock_code"]: r for r in rows}


def _snapshot_freshness(row: dict, today: date) -> dict:
    """스냅샷 날짜 신선도. 3일 초과면 snapshot_stale로 표시하고 신규 매수를 막는다."""
    raw = str(row.get("snapshot_date") or "")[:10]
    try:
        snap = date.fromisoformat(raw)
    except ValueError:
        return {"snapshot_date": row.get("snapshot_date"),
                "snapshot_age_days": None, "snapshot_stale": False,
                "snapshot_warning": "snapshot_date 없음: 최신성 확인 불가"}
    age = (today - snap).days
    stale = age > SNAPSHOT_STALE_DAYS
    return {"snapshot_date": raw, "snapshot_age_days": age,
            "snapshot_stale": stale,
            "snapshot_warning": (f"스냅샷이 {age}일 전({raw}) 자료: "
                                 f"{SNAPSHOT_STALE_DAYS}일 초과, 신규 매수 차단"
                                 if stale else None)}


def decide(stock_codes: list[str], scores: dict[str, dict],
           today: date | None = None) -> dict:
    """순수 로직: 점수 dict로 통과/차단을 나눈다. 네트워크 없음(테스트용).

    결과마다 reason_code를 분리해 단다: critical_audit_opinion,
    critical_impairment, critical_negative_equity, distress_score,
    stale, unknown, no_score, pass_safe, pass_grey, snapshot_too_old.
    감사의견 의견거절/부적정과 자본잠식 50% 이상은 band가
    stale/unknown이어도 critical로 먼저 판정한다. 스냅샷이
    3일을 넘으면 safe/grey여도 신규 매수를 차단한다.
    """
    today = today or date.today()
    passed, blocked = [], []
    for code in stock_codes:
        row = scores.get(code)
        if row is None:
            blocked.append({"stock_code": code, "decision": "BLOCK",
                            "reason_code": "no_score",
                            "reason": "점수 없음(정보 없음은 안전이 아님)",
                            "snapshot_date": None, "snapshot_age_days": None,
                            "snapshot_stale": False,
                            "snapshot_warning": "점수 없음: 최신성 확인 불가"})
            continue
        band = row.get("band")
        audit_class = row.get("audit_opinion_class")
        info = {
            "stock_code": code,
            "corp_name": (row.get("companies") or {}).get("corp_name"),
            "band": band,
            "z2": row.get("z2"),
            "impairment_pct": row.get("impairment_pct"),
            "bsns_year": row.get("bsns_year"),
            "audit_opinion_class": audit_class,
            **_snapshot_freshness(row, today),
        }
        impairment = row.get("impairment_pct")
        equity = row.get("equity")
        # stale/unknown 표지가 감사의견·자본잠식 critical을 가리지 않게 한다.
        if band != "critical" and (
                audit_class in AUDIT_BLOCK_CLASSES
                or (impairment is not None and float(impairment) >= 50)
                or (equity is not None and float(equity) < 0)):
            info["band"] = band = "critical"
        if band == "critical":
            info["decision"] = "BLOCK"
            if audit_class in AUDIT_BLOCK_CLASSES:
                info["reason_code"] = "critical_audit_opinion"
                info["reason"] = (
                    f"critical 구간 (감사의견 "
                    f"{AUDIT_CLASS_KO[audit_class]}, "
                    f"{row.get('bsns_year')} 사업연도, "
                    f"Z\u2033={row.get('z2')})")
            else:
                info["reason_code"] = (
                    "critical_impairment"
                    if impairment is not None and float(impairment) >= 50
                    else "critical_negative_equity")
                info["reason"] = (f"critical 구간 (Z\u2033={row.get('z2')}, "
                                  f"자본잠식률={impairment}%)")
            blocked.append(info)
        elif band == "distress":
            info["decision"] = "BLOCK"
            info["reason_code"] = "distress_score"
            info["reason"] = (f"distress 구간 (Z\u2033={row.get('z2')}, "
                              f"자본잠식률={row.get('impairment_pct')}%)")
            blocked.append(info)
        elif band in ("grey", "safe") and info["snapshot_stale"]:
            info["decision"] = "BLOCK"
            info["reason_code"] = "snapshot_too_old"
            info["reason"] = (f"스냅샷 {info['snapshot_age_days']}일 전"
                              f"({info['snapshot_date']}) 자료라 "
                              f"{SNAPSHOT_STALE_DAYS}일 초과, 신규 매수 차단")
            blocked.append(info)
        elif band in ("grey", "safe"):
            info["decision"] = "PASS"
            info["reason_code"] = f"pass_{band}"
            info["reason"] = f"{band} 구간 (Z\u2033={row.get('z2')})"
            passed.append(info)
        else:  # stale, unknown 등
            info["decision"] = "BLOCK"
            info["reason_code"] = band if band in ("stale", "unknown") else "unknown"
            info["reason"] = f"{band} 구간: 최신 판단 불가"
            blocked.append(info)
    return {"pass": passed, "block": blocked}


def check(stock_codes: list[str]) -> dict:
    return decide(stock_codes, fetch_scores(stock_codes))
