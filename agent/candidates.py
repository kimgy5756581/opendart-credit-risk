"""후보 깔때기: 전 종목 점수에서 출처별 신규 후보를 규칙으로 추린다.

기존 50개 고정 유니버스는 차단 확인용 표본이었다. distress/critical
15개는 확정적으로 차단되므로 운영 후보에 계속 섞을 이유가 없다.
이 모듈은 그 15개를 감시 패널로 분리하고, 신규 매수 후보는 아래
두 출처에서만 만든다.

- liquidity_core(유동성 핵심): safe/grey 중 20일 평균 거래대금
  상위 60개를 씨앗으로 삼아 같은 안전 조건을 통과한 대기열.
- hidden_gem(숨은 진주): safe 중 Z″ 상위 20%이면서 최근 2개
  사업연도 영업이익이 모두 흑자인 종목의 대기열.
- interest_surge(관심 급증): 거래대금 급증 종목. 감시 전용이라
  이 출처만으로는 절대 선택되지 않는다.

공통 안전 조건(사전 고정): 보유/재진입 금지/위험 감시 패널 제외,
20일 평균 거래대금 5억원 이상, 가격 2,000~250,000원, 공시 경고
0단계, 단기 층 PASS. 품질 점수는 같은 날·같은 출처 안에서
Z″/전년 대비 Z″ 변화/영업이익률/낮은 부채비율/낮은 20일 변동성의
백분위를 동일가중 평균한 값이며 대기열 순서만 정한다. 실제 비중은
risk_budget의 위험 예산이 정한다. 결측 백분위는 50으로 둔다.
머신러닝 보조 브레이크(ml_brake 참조): 규칙 통과 종목 중 ML 위험
상위 10%는 차단하지 않고 같은 출처 대기열의 비브레이크 종목 뒤로
보낸다. 공시 경고 0 조건은 공시 경고 기준이라 ML 때문에 후보가
통째로 제외되지는 않는다.

선택 상한: 최대 보유 20종목, 하루 신규 최대 6종목, 출처별 최대
3종목. 이 상한은 실행 1회가 아니라 하루 누적이다. 오늘 이미
계획·주문한 신규 종목(prior_new_selections, daily_run이 기존
계획 파일과 주문 기록의 합집합으로 만들어 넘긴다)은 개수와
출처별 개수를 차감하고 다시 선택하지 않는다. 미체결 계획 종목은
보유에 없어도 자리 1개를 점유한 것으로 센다(occupies_seat).
당일 매도해도 사용량은 복원되지 않는다. 출처를 모르는 기존
종목은 어느 출처였는지 알 수 없어 두 출처 쿼터 모두에서
1개씩 차감한다(fail-closed, 과소 선택은 있어도 초과는 없다).
한 출처 대기열이 비어도 다른 출처로 채우지 않는다.
같은 종목이 양쪽 대기열에 있으면 한 번만 선택하고 다음 순위를
탐색해 빈자리를 만들지 않는다.
거래대금 순위 조회가 실패하면 유동성 핵심 대기열은 비운다.
순위 없이 시장 자료가 있는 종목(숨은 진주 등)을 핵심으로
라벨링하지 않는다. 스냅샷이 3일을 넘으면 신규 선택을 하지
않는다(오래된 점수로 사지 않는다).
자리가 1개뿐이면 날짜 홀짝으로 출처 우선순위를 번갈아 적용해
한 출처가 자리를 독점하지 않게 한다.
1주 미만 건너뛰기(클로드 재검수 N4): 품질 배수 (품질/50)² 때문에
품질 20 종목은 중립형(배수 1) 목표가 0.8%(80,000원), 확인형
분할 1차는 절반인 40,000원이라 주가 50,000원이면 1주도 못 산다.
그런 후보를 선택하면 출처 쿼터만 쓰고 다음 날 같은 종목이 다시
뽑힌다. 그래서 선택 단계에서 예상 목표 금액(단일 종목 allocate
추정치)의 절반인 1차 금액이 주가보다 작은 후보는 건너뛰고 같은
출처 다음 순위를 탐색하며, 건너뛴 사유를 skipped 기록에 남긴다.
본체 선택은 중립형 기준이고, 공격형(2배)/보수형(절반)은
shadow.select_from_queues_with_skips가 각자 배수 파생 값으로
같은 판정을 따로 한다. 대기열 자체에서는 빼지 않으므로 공격형은
중립형이 건너뛴 종목을 자기 금액으로 다시 뽑을 수 있다.
상한 5%는 목표가 아니라는 원칙과 하루 신규 6/출처당 3은 그대로다.
"""
from __future__ import annotations

import json
import math
import os
import re
import urllib.parse
from collections import Counter
from datetime import date

from config import (CAPITAL_KRW, MAIN_BASE_PCT, MAIN_CAP_PCT,
                    MAIN_RISK_CAP_PCT, MAX_HOLDINGS, MAX_NEW_PER_DAY,
                    MAX_NEW_PER_SOURCE, MAX_PRICE_KRW,
                    MIN_AVG_TRADING_VALUE_20D_KRW)
from guardrail import (AUDIT_BLOCK_CLASSES, DEFAULT_SUPABASE_URL, _audit_broken,
                       _num as _guardrail_num,
                       _audit_class, _get, _parse_snapshot_date, kst_today)
from ml_brake import annotate_ml_brake, apply_ml_brake
from risk_budget import allocate
from short_term import evaluate as evaluate_short_term
from short_term import fetch_calendar
from short_term import indicators as short_term_indicators

RULE_VERSION = "candidate-funnel-v4-20261230-new6"
# 하루 신규 6종목(출처별 3종목)은 config.py가 단일 출처다.
# 옛 2종목은 "점진적으로 계획하고 사라"는 지시를 천천히 사라는
# 뜻으로 잘못 바꾼 값이라 폐기했다. 자체 사전 운영 약 20일 실험에서는 자리 충전이
# 11일 걸리면 절반 기간이 현금이라 측정이 흐려진다(클로드 상담).
# 대기열/씨앗/감시/배치 크기는 계산량 상한용 고정값이라
# 근거가 없다. 대기열이 하루 선택(출처별 3종목)보다 충분히
# 길다는 것만으로 정했다.
QUEUE_SIZE = 15
CORE_SEED_SIZE = 60
SURGE_WATCH_SIZE = 30
# 숨은 진주 상위 20%는 부분 근거만 있다. 확정 표본 8,992건에서
# Z″ 상위 20% 1년 이벤트율은 0.72%로 safe 평균 1.43%의 절반
# 수준이라 좁히는 방향 자체는 맞지만, 상위 10%(0.89%)가
# 10~20% 구간보다 낮지 않아 20%가 최적이라는 근거는 없다.
# 영업이익 2년 흑자 조건까지 붙인 실제 대기열의 이벤트율은
# 측정되지 않았다. 민감도 확인: 비율 10/20/30%로 대기열
# 크기와 통과 종목 Z″ 분포를 비교한다. 운영 중에는 바꾸지 않는다.
GEM_TOP_RATIO = 0.20
# 가격 하한 2,000원은 저가주 기준 1,000원의 2배로 둔 고정값이다.
MIN_PRICE_KRW = 2_000
# 거래대금 급증 3배는 감시 전용 표시 기준이라 근거가 없다.
SURGE_RATIO_MIN = 3.0
MARKET_BATCH_SIZE = 60
SNAPSHOT_MAX_AGE_DAYS = 3  # 3일 초과 스냅샷으로는 신규 매수하지 않는다

SOURCE_LIQUIDITY_CORE = "liquidity_core"
SOURCE_HIDDEN_GEM = "hidden_gem"
SOURCE_INTEREST_SURGE = "interest_surge"
SOURCE_WATCH_PANEL = "watch_panel_risk"
SOURCE_HELD = "held"
SOURCE_STAGED = "staged_confirmation"
BUY_SOURCES = (SOURCE_LIQUIDITY_CORE, SOURCE_HIDDEN_GEM)
SOURCE_LABELS = {
    SOURCE_LIQUIDITY_CORE: "유동성 핵심",
    SOURCE_HIDDEN_GEM: "숨은 진주",
    SOURCE_INTEREST_SURGE: "관심 급증(감시 전용)",
    SOURCE_WATCH_PANEL: "위험 감시 패널",
    SOURCE_HELD: "보유 종목",
    SOURCE_STAGED: "확인형 분할 재심사",
}

# 2026-12-30 고정 유니버스 중 distress 10 + critical 5.
# 주문 대상이 아니라 차단/회복 여부를 매일 기록하는 감시 패널이다.
WATCH_PANEL: list[tuple[str, str, str]] = [
    ("328130", "루닛", "distress"),
    ("032500", "케이엠더블유", "distress"),
    ("079980", "휴비스", "distress"),
    ("005950", "이수화학", "distress"),
    ("011160", "두산건설", "distress"),
    ("095700", "제넥신", "distress"),
    ("299660", "셀리드", "distress"),
    ("066910", "손오공", "distress"),
    ("061970", "LB세미콘", "distress"),
    ("376930", "노을", "distress"),
    ("011810", "STX", "critical"),
    ("001470", "삼부토건", "critical"),
    ("068240", "다원시스", "critical"),
    ("245620", "EDGC", "critical"),
    ("060240", "스타코링크", "critical"),
]
WATCH_PANEL_CODES = {code for code, _name, _band in WATCH_PANEL}


def normalize_stock_code(code) -> str:
    """종목코드 정규화: 공백·A 접두사 제거, 숫자면 6자리 패딩.

    행 쪽만이 아니라 held/banned/기존 계획·주문 기록 쪽 코드에도
    같은 정규화를 적용해야 제외·누적 차감이 표기 변형으로
    우회되지 않는다(2026-12-31 후보 깔때기 감사 중간 4).
    """
    if isinstance(code, bool) or code is None:
        return ""
    out = str(code).strip().upper()
    if out.startswith("A") and out[1:].isascii() and out[1:].isdigit():
        out = out[1:]
    return out.zfill(6) if out.isascii() and out.isdigit() else out


_CODE_RE = re.compile(r"[0-9A-Z]{6}")
_BAND_RANK = {"safe": 0, "grey": 1, "distress": 2, "critical": 3}


def _impairment_broken(row: dict) -> bool:
    """자본잠식률 손상 여부. 정상 결측(None)과 구분한다."""
    if row.get("_impairment_broken"):
        return True
    # guardrail 파서와 같은 기준: None만 결측, 빈 문자열·비정상
    # 쉼표("4,9"→49 둔갑)·bool·비유한은 손상이다.
    value, broken = _guardrail_num(row.get("impairment_pct"))
    return broken or (value is not None and not math.isfinite(value))


def _equity_broken(row: dict) -> bool:
    if row.get("_equity_broken"):
        return True
    value, broken = _guardrail_num(row.get("equity"))
    return broken or (value is not None and not math.isfinite(value))


def _worse_row(a: dict, b: dict, today: date | None = None) -> dict:
    """중복 행 중 더 나쁜 쪽(차단 우회 방지, 순서 무관).

    후보 단계 차단 근거가 중복 제거에서 사라지면 안 된다.
    우선순위: 명시적 critical 근거(자본잠식 50% 이상·감사의견
    차단·자본총계 음수) > critical 구간 > distress 구간 > 그 밖의
    후보 차단 근거(스냅샷 결측·깨짐·오래됨·미래, 감사의견 형식
    손상, Z″ 결측, 미래 사업연도, 자본잠식률·자본총계 손상) >
    정상 grey > 정상 safe. 구간을 스냅샷보다 먼저 비교하면
    오래된 safe가 정상 grey에 밀려 차단 근거가 소실된다
    (2027-01-02 챗지피티 검수 H1). Z″ 결측 동등값 0.6은
    guardrail과 같다.
    """
    today = today or kst_today()

    def key(r):
        impairment = _num(r.get("impairment_pct"))
        equity = _num(r.get("equity"))
        critical = (
            (impairment is not None and impairment >= 50)
            or (equity is not None and equity < 0)
            or _audit_class(r.get("audit_opinion_class"))
            in AUDIT_BLOCK_CLASSES)
        snap, snap_state = _parse_snapshot_date(r.get("snapshot_date"))
        snap_age = (today - snap).days if snap is not None else None
        snapshot_bad = snap_state != "valid" or (
            snap_age is not None
            and (snap_age < 0 or snap_age > SNAPSHOT_MAX_AGE_DAYS))
        bsns = _num(r.get("bsns_year"))
        candidate_block = (
            snapshot_bad
            or _audit_broken(r.get("audit_opinion_class"))
            or _num(r.get("z2")) is None
            or (bsns is not None and bsns > today.year)
            or _impairment_broken(r) or _equity_broken(r)
            or ((_num(r.get("debt_ratio_pct")) or 0) < 0))
        band = r.get("band")
        if critical:
            tier = 6
        elif band == "critical":
            tier = 5
        elif band == "distress":
            tier = 4
        elif candidate_block or band not in ("safe", "grey"):
            tier = 3
        elif band == "grey":
            tier = 2
        else:
            tier = 1
        z2 = _num(r.get("z2"))
        z2_key = z2 if z2 is not None else 0.6
        return (tier, -z2_key,
                impairment if impairment is not None else -1e18)
    return b if key(b) > key(a) else a


def _raw_codes(codes) -> list:
    if codes is None or codes == "" or (
            isinstance(codes, (list, tuple, set, frozenset, dict))
            and not codes):
        return []
    if isinstance(codes, (str, bytes)) or (
            isinstance(codes, dict) and "stock_code" in codes) \
            or not hasattr(codes, "__iter__"):
        # 숫자 같은 비반복 입력은 크래시 대신 코드 1개로 취급해
        # invalid_code_inputs가 신규 선택을 닫게 한다.
        codes = [codes]
    out = []
    for c in codes:
        if isinstance(c, dict):
            c = c.get("stock_code")
        elif isinstance(c, (list, tuple)):
            c = c[0] if c else None
        out.append(c)
    return out


def invalid_code_inputs(*inputs) -> list:
    """제외·차감 입력 중 6자리 코드가 아닌 항목.

    행 쪽과 달리 제외 집합은 코드가 안 맞으면 제외 누락 =
    초과 매수 방향으로 새므로, 버리지 않고 세서 신규를 닫는다.
    """
    out = []
    for inp in inputs:
        if inp is not None and inp != "" \
                and not isinstance(inp, (str, bytes, dict)) \
                and not hasattr(inp, "__iter__"):
            # 숫자 스칼라는 코드 목록이 아니다. 123을 "000123"으로
            # 읽으면 호출자 버그가 제외 1건으로 둔갑한다.
            out.append(inp)
            continue
        out.extend(c for c in _raw_codes(inp)
                   if not _CODE_RE.fullmatch(normalize_stock_code(c)))
    return out


def normalize_prior_new_selections(prior) -> list[dict]:
    """오늘 이미 계획·주문한 신규 종목 목록을 공통 모양으로 맞춘다.

    입력은 dict 목록({stock_code, candidate_source, occupies_seat}),
    (코드, 출처) 쌍, 코드 문자열(출처 미상), 또는 {코드: 출처}
    매핑을 받는다. 같은 종목은 한 번만 세고 출처는 최초 귀속을
    고정한다(먼저 기록된 매수 출처가 이기고, 미상이면 나중에
    확인된 출처로 채운다). 매수 출처가 아닌 값은 미상으로 둔다.
    """
    if not prior:
        return []
    if isinstance(prior, (str, bytes)):
        prior = [prior.decode() if isinstance(prior, bytes) else prior]
    if isinstance(prior, dict) and "stock_code" in prior:
        prior = [prior]
    if not isinstance(prior, dict) and not hasattr(prior, "__iter__"):
        prior = [prior]
    if isinstance(prior, dict):
        entries = [{"stock_code": code, "candidate_source": source}
                   for code, source in prior.items()]
    else:
        entries = []
        for entry in prior:
            if isinstance(entry, dict):
                entries.append(entry)
            elif isinstance(entry, (list, tuple)) and entry:
                entries.append({
                    "stock_code": entry[0],
                    "candidate_source": entry[1] if len(entry) > 1 else None})
            else:
                entries.append({"stock_code": entry,
                                "candidate_source": None})
    by_code: dict[str, dict] = {}
    for entry in entries:
        code = normalize_stock_code(entry.get("stock_code"))
        if not code:
            continue
        source = entry.get("candidate_source")
        if source not in BUY_SOURCES:
            source = None
        existing = by_code.get(code)
        if existing is None:
            by_code[code] = {
                "stock_code": code,
                "candidate_source": source,
                "occupies_seat": entry.get("occupies_seat", True)
                if isinstance(entry.get("occupies_seat", True), bool)
                else True,
            }
        else:
            if existing["candidate_source"] is None and source is not None:
                existing["candidate_source"] = source
            # 자리 점유는 한 번이라도 점유로 기록되면 유지한다.
            _occ = entry.get("occupies_seat", True)
            existing["occupies_seat"] = bool(
                existing["occupies_seat"]
                or (_occ if isinstance(_occ, bool) else True))
    return list(by_code.values())


def _num(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def normalize_row(row: dict) -> dict:
    """candidate_inputs 행 또는 테스트 행을 공통 모양으로 맞춘다."""
    companies = row.get("companies")
    if not isinstance(companies, dict):
        companies = {}
    code = normalize_stock_code(
        row.get("stock_code") or companies.get("stock_code"))
    out = dict(row)
    # candidate_inputs에는 감사의견 열이 없어 보통 키가 없지만,
    # 결측이 NaN으로 실려 온 행은 생산자 경계에서 None으로
    # 바꾼다(guardrail이 NaN을 형식 손상으로 막지 않게, 클로드 M1).
    audit_value = out.get("audit_opinion_class")
    if isinstance(audit_value, float) and math.isnan(audit_value):
        out["audit_opinion_class"] = None
    out["stock_code"] = code
    out["corp_name"] = row.get("corp_name") or companies.get("corp_name")
    out["companies"] = {"corp_name": out["corp_name"], "stock_code": code}
    for field in ("z2", "prev_z2", "z2_change", "impairment_pct",
                  "current_ratio_pct", "debt_ratio_pct",
                  "operating_profit", "prev_operating_profit", "revenue",
                  "operating_margin_pct"):
        out[field] = _num(row.get(field))
    # 손상된 자본잠식률("oops"·bool·NaN·inf)을 정상 결측으로
    # 바꾸지 않는다. guardrail처럼 손상 여부를 따로 보존한다.
    out["_impairment_broken"] = _impairment_broken(row)
    if "equity" in row:
        out["equity"] = _num(row.get("equity"))
        out["_equity_broken"] = _equity_broken(row)
    if out["z2_change"] is None and out["z2"] is not None \
            and out["prev_z2"] is not None:
        out["z2_change"] = round(out["z2"] - out["prev_z2"], 4)
    if out["operating_margin_pct"] is None \
            and out["operating_profit"] is not None \
            and out["revenue"] not in (None, 0):
        out["operating_margin_pct"] = round(
            100.0 * out["operating_profit"] / out["revenue"], 4)
    return out


def fetch_candidate_rows(page_size: int = 1000) -> dict[str, dict]:
    """Supabase candidate_inputs 전 행을 페이지 단위로 읽는다."""
    base_url = os.environ.get("SUPABASE_URL", DEFAULT_SUPABASE_URL)
    anon_key = (os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or os.environ.get("SUPABASE_ANON_KEY"))
    if not anon_key:
        raise RuntimeError("SUPABASE_ANON_KEY 환경변수가 없습니다.")
    select = (
        "stock_code,corp_name,corp_code,snapshot_date,bsns_year,band,z2,"
        "prev_z2,z2_change,impairment_pct,current_ratio_pct,debt_ratio_pct,"
        "operating_profit,prev_operating_profit,revenue,operating_margin_pct"
    )
    if isinstance(page_size, bool) or not isinstance(page_size, int) \
            or page_size <= 0:
        # 0 이하 페이지 크기는 offset이 안 늘어 무한 루프가 된다.
        raise ValueError(f"page_size가 잘못됨: {page_size!r}")
    rows: dict[str, dict] = {}
    offset = 0
    while True:
        path = (
            f"candidate_inputs?select={urllib.parse.quote(select, safe=',')}"
            f"&order=stock_code.asc&limit={page_size}&offset={offset}"
        )
        page = _get(path, base_url, anon_key)
        if not isinstance(page, list) or any(
                not isinstance(raw, dict) for raw in page):
            raise RuntimeError("candidate_inputs 응답 모양이 깨짐")
        for raw in page:
            row = normalize_row(raw)
            if row["stock_code"]:
                prev = rows.get(row["stock_code"])
                rows[row["stock_code"]] = (
                    _worse_row(prev, row) if prev else row)
        if len(page) < page_size:
            return rows
        offset += page_size


def _code_set(codes) -> set[str]:
    """코드 집합 정규화. 검사와 같은 해석기(_raw_codes)를 쓴다."""
    out = {normalize_stock_code(c) for c in _raw_codes(codes)}
    out.discard("")
    return out


def _keyed_by_code(mapping: dict | None, kind: str = "market") -> dict:
    """종목코드 키 dict의 키를 정규화한다(A 접두사 표기 차이 흡수).

    같은 종목이 두 표기로 충돌하면 위험 판정이 사라지지 않게
    나쁜 쪽을 남긴다: 공시는 경고 최댓값(불명 포함 시 차단),
    단기는 PASS 아닌 쪽, 시장은 상충 시 제외(None).
    """
    if not isinstance(mapping, dict):
        return {}
    out = {}
    for key, value in mapping.items():
        code = normalize_stock_code(key)
        if not code:
            continue
        if code not in out:
            out[code] = value
            continue
        prev = out[code]
        if kind == "disclosures":
            def _w(v):
                if isinstance(v, dict) and type(v.get("warning")) is int \
                        and v["warning"] in (0, 1, 2):
                    return v["warning"]
                return None
            pw, vw = _w(prev), _w(value)
            out[code] = ({"warning": max(pw, vw)}
                         if pw is not None and vw is not None
                         else {"warning": None})
        elif prev == value and type(prev) is type(value):
            continue
        elif kind == "short_terms":
            def _d(v):
                return v.get("decision") if isinstance(v, dict) else None
            out[code] = prev if _d(prev) != "PASS" else value
        else:
            out[code] = None
    return out


def _percentiles(values: list[float | None], higher_is_better: bool) -> list[float]:
    """평균 순위 백분위(0~100). 결측은 50, 동점은 같은 값."""
    present = sorted(v for v in values if v is not None)
    if not present:
        return [50.0] * len(values)
    out = []
    for value in values:
        if value is None:
            out.append(50.0)
            continue
        less = sum(1 for v in present if v < value)
        equal = sum(1 for v in present if v == value)
        pct = 100.0 * (less + 0.5 * equal) / len(present)
        out.append(pct if higher_is_better else 100.0 - pct)
    return out


def add_quality_scores(items: list[dict]) -> list[dict]:
    """같은 출처 풀 안에서 품질 점수를 붙여 대기열 순서로 정렬한다."""
    if not items:
        return []
    components = [
        _percentiles([_num(i.get("z2")) for i in items], True),
        _percentiles([_num(i.get("z2_change")) for i in items], True),
        _percentiles([_num(i.get("operating_margin_pct")) for i in items], True),
        _percentiles([_num(i.get("debt_ratio_pct")) for i in items], False),
        _percentiles([_num((i.get("market") or {}).get(
            "volatility_20d_pct")) for i in items], False),
    ]
    scored = []
    for idx, item in enumerate(items):
        row = dict(item)
        row["quality_components_pct"] = {
            "z2": round(components[0][idx], 2),
            "z2_change": round(components[1][idx], 2),
            "operating_margin": round(components[2][idx], 2),
            "low_debt_ratio": round(components[3][idx], 2),
            "low_volatility_20d": round(components[4][idx], 2),
        }
        row["quality_score"] = round(
            sum(c[idx] for c in components) / len(components), 2)
        scored.append(row)
    scored.sort(key=lambda r: (
        -r["quality_score"],
        -(_num((r.get("market") or {}).get(
            "avg_trading_value_20d_krw")) or 0),
        r["stock_code"],
    ))
    for rank, row in enumerate(scored, 1):
        row["quality_rank"] = rank
    # ML 브레이크 후순위: 품질 순서는 보존하되 브레이크 종목을
    # 같은 출처의 비브레이크 종목 뒤로 보낸다. 전부 브레이크면
    # 품질 순서 그대로라 차단으로 작동하지 않는다.
    scored.sort(key=lambda r: (bool(r.get("ml_brake")),
                               r["quality_rank"]))
    for rank, row in enumerate(scored, 1):
        row["queue_rank"] = rank
        row["ml_queue_demoted"] = bool(
            row.get("ml_brake") and rank > row["quality_rank"])
    return scored


def _market_metric(raw: dict | None) -> dict | None:
    if not isinstance(raw, dict) or not raw:
        return None
    price = _num(raw.get("price", raw.get("last_close")))
    avg_value = _num(raw.get("avg_trading_value_20d_krw"))
    last_value = _num(raw.get("last_trading_value_krw"))
    surge = _num(raw.get("surge_ratio"))
    if surge is None and last_value is not None and avg_value:
        surge = last_value / avg_value
    volatility = _num(raw.get("volatility_20d_pct"))
    return {
        # 원 단위 주가는 정수다. 250,000.9를 절단해 가격 상한을
        # 통과시키지 않는다.
        "price": (int(price) if price and price > 0
                  and price == int(price) else None),
        "avg_trading_value_20d_krw": (
            int(avg_value) if avg_value and avg_value > 0 else None),
        "last_trading_value_krw": (
            int(last_value) if last_value and last_value > 0 else None),
        "surge_ratio": (round(surge, 3)
                        if surge is not None and surge >= 0 else None),
        "volatility_20d_pct": (
            volatility if volatility is not None and volatility >= 0
            else None),
    }


def _warning(disclosures: dict | None, code: str) -> int | None:
    if disclosures is None:
        return None
    item = disclosures.get(code)
    if not isinstance(item, dict):
        return None
    warning = item.get("warning")
    # 0.9를 int로 잘라 0(경고 없음)으로 만들지 않는다. 생산자는
    # 정수만 내므로 정수가 아니면 미확인으로 막는다.
    if type(warning) is not int or warning not in (0, 1, 2):
        return None
    return warning


def _short_decision(short_terms: dict | None, code: str) -> str | None:
    if short_terms is None:
        return None
    item = short_terms.get(code)
    return item.get("decision") if isinstance(item, dict) else None


def _eligible_queue(pool: list[dict], source: str,
                    market: dict, disclosures: dict | None,
                    short_terms: dict | None,
                    run_day: date | None = None) -> tuple[list[dict], dict]:
    """공통 안전 조건을 적용하고 단계별 통과 수를 센다."""
    counts = {
        "pool": len(pool),
        "snapshot_row_blocked": 0,
        "market_checked": 0,
        "liquidity_price_pass": 0,
        "warning0_pass": 0,
        "short_pass": 0,
    }
    eligible = []
    seen_codes: set[str] = set()
    for row in pool:
        code = row["stock_code"]
        if code in seen_codes:
            continue
        seen_codes.add(code)
        if run_day is not None:
            # 스냅샷 날짜가 없으면 신선도를 확인할 수 없어
            # 통과시키지 않는다. 오염 문자열("2027-01-01xyz")도
            # 앞 10자만 읽지 않고 guardrail과 같은 엄격 파서를 쓴다.
            _snap, _snap_state = _parse_snapshot_date(
                row.get("snapshot_date"))
            if _snap_state != "valid" or _snap is None:
                counts["snapshot_row_blocked"] += 1
                continue
            _age = (run_day - _snap).days
            if _age < 0 or _age > SNAPSHOT_MAX_AGE_DAYS:
                counts["snapshot_row_blocked"] += 1
                continue
            _bsns = _num(row.get("bsns_year"))
            if _bsns is not None and _bsns > run_day.year:
                continue
        # 자본잠식 50% 이상·감사의견 차단은 guardrail이 막지만,
        # 대기열에 남으면 출처 쿼터와 그림자 선택을 오염시킨다.
        _impairment = _num(row.get("impairment_pct"))
        if _impairment is not None and _impairment >= 50:
            continue
        if _impairment_broken(row) or _equity_broken(row):
            continue
        _equity = _num(row.get("equity"))
        if _equity is not None and _equity < 0:
            continue
        # 음수 부채비율은 자본총계 음수와 같은 근거다(부채가
        # 음수일 수 없으므로). 품질 점수에서 최고점을 받는
        # 방향이라 대기열 진입 자체를 막는다.
        _debt = _num(row.get("debt_ratio_pct"))
        if _debt is not None and _debt < 0:
            continue
        if _audit_class(row.get("audit_opinion_class")) \
                in AUDIT_BLOCK_CLASSES \
                or _audit_broken(row.get("audit_opinion_class")):
            continue
        metric = _market_metric(market.get(code))
        if metric is None:
            continue
        counts["market_checked"] += 1
        if not metric["avg_trading_value_20d_krw"] \
                or metric["avg_trading_value_20d_krw"] \
                < MIN_AVG_TRADING_VALUE_20D_KRW \
                or not metric["price"] \
                or not MIN_PRICE_KRW <= metric["price"] <= MAX_PRICE_KRW:
            continue
        counts["liquidity_price_pass"] += 1
        if _warning(disclosures, code) != 0:
            continue
        counts["warning0_pass"] += 1
        if _short_decision(short_terms, code) != "PASS":
            continue
        counts["short_pass"] += 1
        item = dict(row)
        item["candidate_source"] = source
        item["candidate_source_label"] = SOURCE_LABELS[source]
        item["market"] = metric
        item["disclosure_warning"] = 0
        item["short_term_decision"] = "PASS"
        eligible.append(item)
    queue = add_quality_scores(eligible)[:QUEUE_SIZE]
    counts["queue"] = len(queue)
    return queue, counts


def _source_priority(run_date: str | date | None) -> tuple[str, str]:
    """자리가 1개뿐일 때 날짜 홀짝으로 출처 우선순위를 번갈아 둔다."""
    try:
        day = date.fromisoformat(str(run_date)[:10]) if run_date \
            else kst_today()
        ordinal = day.toordinal()
    except ValueError:
        ordinal = kst_today().toordinal()
    if ordinal % 2:
        return BUY_SOURCES
    return tuple(reversed(BUY_SOURCES))


def expected_amounts(item: dict, capital_krw: float) -> tuple[int, int]:
    """중립형(배수 1) 예상 목표 금액과 확인형 분할 1차 금액(절반).

    선택 단계 추정치다. 실제 목표는 선택+보유 전체를 함께 배분하는
    daily_run allocate가 정하지만, 같은 allocate 규칙(품질 배수,
    구간 위험량, ML 브레이크 경고, 상한 5%)을 단일 종목에 적용하므로
    품질 20·safe·Z″ 2.6 이상이면 목표 0.8%·1차 0.4%가 나온다.
    """
    entry = apply_ml_brake([dict(item)])[0]
    alloc = allocate([entry], total_budget=1e18,
                     cap_pct=MAIN_CAP_PCT, risk_cap=MAIN_RISK_CAP_PCT,
                     base_pct=MAIN_BASE_PCT)[0]
    target_krw = int(capital_krw * alloc["weight_pct"] / 100)
    return target_krw, (target_krw + 1) // 2


def one_share_skip_record(item: dict, source: str,
                          capital_krw: float) -> dict | None:
    """1차 금액으로 1주도 못 사면 건너뛴 사유 기록, 살 수 있으면 None.

    주가를 모르면 판정할 수 없어 건너뛰지 않는다(대기열 종목은
    시장 지표가 있어야 들어오므로 실제로는 주가가 있다).
    1차 금액이 주가와 같으면 1주를 살 수 있어 선택한다.
    """
    price = _num((item.get("market") or {}).get("price"))
    if not price or price <= 0 or not capital_krw \
            or not math.isfinite(capital_krw):
        return None
    target_krw, first_tranche_krw = expected_amounts(item, capital_krw)
    if first_tranche_krw >= price:
        return None
    reason = (
        f"예상 1차 금액 {first_tranche_krw:,}원이 주가 {int(price):,}원보다 "
        f"작아 1주도 살 수 없어 건너뜀 "
        f"(예상 목표 {target_krw:,}원, 품질 {item.get('quality_score')})")
    return {
        "stock_code": item["stock_code"],
        "corp_name": item.get("corp_name"),
        "candidate_source": source,
        "queue_rank": item.get("queue_rank"),
        "quality_score": item.get("quality_score"),
        "price_krw": int(price),
        "expected_target_amount_krw": target_krw,
        "expected_first_tranche_krw": first_tranche_krw,
        "skipped": True,
        "skip_reason_code": "first_tranche_below_one_share",
        "skipped_reason": reason,
        "reason": reason,
    }


def build_candidates(rows: dict[str, dict] | list[dict],
                     market: dict | None = None,
                     disclosures: dict | None = None,
                     short_terms: dict | None = None,
                     held_codes: set[str] | None = None,
                     banned_codes: set[str] | None = None,
                     liquidity_seed_codes: list[str] | None = None,
                     run_date: str | None = None,
                     max_holdings: int = MAX_HOLDINGS,
                     liquidity_ranking_failed: bool = False,
                     ml_scores: dict | None = None,
                     capital_krw: float = CAPITAL_KRW,
                     prior_new_selections=None,
                     reserved_codes: set[str] | None = None) -> dict:
    """순수 깔때기. 네트워크 없이 단계별 개수와 선택 결과를 낸다.

    rows는 전 종목 candidate_inputs 행, market은 종목별 시장 지표,
    disclosures/short_terms는 종목별 공시 경고/단기 판정이다.
    시장·공시·단기 자료가 없는 종목은 통과시키지 않는다(fail-closed).
    prior_new_selections는 오늘 이미 계획·주문한 신규 종목으로,
    하루 신규 6·출처당 3·최대 보유 20 자리에서 누적 차감한다
    (재실행해도 상한이 리셋되지 않는다). reserved_codes는 신규
    쿼터는 쓰지 않지만 자리만 점유하는 종목(확인형 분할 2차
    대기 등)이다.
    """
    def _mat(x):
        return list(x) if hasattr(x, "__next__") else x
    prior_new_selections = _mat(prior_new_selections)
    held_codes, banned_codes, reserved_codes = (
        _mat(held_codes), _mat(banned_codes), _mat(reserved_codes))
    invalid_inputs = invalid_code_inputs(
        prior_new_selections, held_codes, banned_codes, reserved_codes)
    market = _keyed_by_code(market)
    disclosures = (_keyed_by_code(disclosures, "disclosures")
                   if disclosures else disclosures)
    short_terms = (_keyed_by_code(short_terms, "short_terms")
                   if short_terms else short_terms)
    held_codes = _code_set(held_codes)
    banned_codes = _code_set(banned_codes)
    prior_new = normalize_prior_new_selections(prior_new_selections)
    prior_codes = {r["stock_code"] for r in prior_new}
    reserved = _code_set(reserved_codes)
    if isinstance(rows, dict):
        raw_rows = list(rows.values())
    elif isinstance(rows, (list, tuple)):
        raw_rows = list(rows)
    else:
        raw_rows = []
    # dict가 아닌 행이 섞이면 전 종목 자료가 깨진 것으로 보고
    # 크래시 대신 신규 선택을 닫는다(제외 입력 깨짐과 같은 방향).
    broken_rows = sum(1 for r in raw_rows if not isinstance(r, dict))
    if broken_rows:
        invalid_inputs = invalid_inputs + [
            f"broken_row:{broken_rows}"]
    all_rows = [normalize_row(r) for r in raw_rows
                if isinstance(r, dict)]
    # 같은 종목 중복 행은 더 나쁜 구간·낮은 Z″ 쪽을 남긴다.
    # 마지막 행이 안전 구간으로 덮어써 차단을 우회하지 못하게 한다.
    try:
        _run_day_early = date.fromisoformat(str(run_date)[:10]) \
            if run_date else kst_today()
    except ValueError:
        _run_day_early = kst_today()
    by_code: dict[str, dict] = {}
    for r in all_rows:
        code = r["stock_code"]
        if not code:
            continue
        prev = by_code.get(code)
        by_code[code] = (_worse_row(prev, r, today=_run_day_early)
                         if prev else r)
    # ML 브레이크 표시를 전 행에 붙인다. 점수가 없으면 표시만
    # missing으로 남고 대기열 순서는 품질 순서 그대로다.
    by_code = {code: annotate_ml_brake(row, ml_scores)
               for code, row in by_code.items()}
    all_rows = list(by_code.values())
    band_counts = Counter(r.get("band") or "unknown" for r in all_rows)
    excluded = (held_codes | banned_codes | WATCH_PANEL_CODES
                | prior_codes | reserved)
    # 스냅샷 신선도: 가장 최신 snapshot_date 기준 3일 초과면 신규
    # 선택을 막는다. 행별 날짜 결측·깨짐도 _eligible_queue에서
    # 막는다(guardrail은 결측을 경고만 하고 통과시키므로 후보
    # 단계가 더 엄격하다).
    try:
        _run_day = date.fromisoformat(str(run_date)[:10]) if run_date \
            else kst_today()
    except ValueError:
        _run_day = kst_today()
    _snap_dates = []
    for r in all_rows:
        _snap, _state = _parse_snapshot_date(r.get("snapshot_date"))
        if _state == "valid" and _snap is not None:
            _snap_dates.append(_snap)
    def _valid_snap(r):
        return _parse_snapshot_date(r.get("snapshot_date"))[1] == "valid"
    # 미래 날짜 행은 행별로 빠지므로 기준일 계산에서 뺀다.
    # 한 행의 미래 날짜가 전체 선택을 닫거나 오래된 스냅샷을
    # 가리지 않게 한다.
    _past_dates = [d for d in _snap_dates if d <= _run_day]
    snapshot_date = max(_past_dates) if _past_dates else None
    snapshot_age_days = ((_run_day - snapshot_date).days
                         if snapshot_date else None)
    snapshot_blocked = (
        (snapshot_age_days is not None
         and snapshot_age_days > SNAPSHOT_MAX_AGE_DAYS)
        or (bool(all_rows) and snapshot_date is None))

    safe_rows = [r for r in all_rows
                 if r.get("band") == "safe" and r.get("z2") is not None]
    safe_rows.sort(key=lambda r: (-r["z2"], r["stock_code"]))
    gem_cut_count = int(len(safe_rows) * GEM_TOP_RATIO)
    gem_top = safe_rows[:gem_cut_count]
    gem_threshold = gem_top[-1]["z2"] if gem_top else None
    gem_profit = [
        r for r in gem_top
        if (r.get("operating_profit") or 0) > 0
        and (r.get("prev_operating_profit") or 0) > 0
    ]
    gem_pool = [r for r in gem_profit if r["stock_code"] not in excluded]
    gem_queue, gem_counts = _eligible_queue(
        gem_pool, SOURCE_HIDDEN_GEM, market, disclosures, short_terms,
        run_day=_run_day)

    # Z″가 없는 safe/grey는 구간 근거를 확인할 수 없어 핵심
    # 후보로 쓰지 않는다(숨은 진주와 같은 기준).
    safe_grey = [r for r in all_rows
                 if r.get("band") in ("safe", "grey")
                 and r.get("z2") is not None]
    if liquidity_ranking_failed:
        # 순위 조회 실패: 핵심 대기열을 비운다. 시장 자료가 있는
        # 다른 출처 종목을 핵심으로 라벨링하지 않는다.
        core_seed = []
    elif liquidity_seed_codes is not None:
        _seeds = ([liquidity_seed_codes]
                  if isinstance(liquidity_seed_codes, (str, bytes))
                  else liquidity_seed_codes
                  if hasattr(liquidity_seed_codes, "__iter__")
                  else [])
        # 숫자 씨앗 123을 "000123"으로 읽지 않는다. 순위 코드는
        # 문자열이므로 문자열 아닌 항목은 버린다.
        _seeds = [c for c in _seeds if isinstance(c, (str, bytes))]
        # 중복 씨앗이 대기열을 같은 종목으로 채우지 않게 순서를
        # 유지하며 한 번만 센다.
        seed_codes = list(dict.fromkeys(
            normalize_stock_code(c) for c in _seeds))
        seed_order = {code: i for i, code in enumerate(seed_codes)}
        core_seed = [by_code[code] for code in seed_codes
                     if code in by_code
                     and by_code[code].get("band") in ("safe", "grey")
                     and by_code[code].get("z2") is not None]
        core_seed.sort(key=lambda r: (
            -((_market_metric(market.get(r["stock_code"])) or {}).get(
                "avg_trading_value_20d_krw") or 0),
            seed_order.get(r["stock_code"], len(seed_order)),
            r["stock_code"],
        ))
    else:
        core_seed = sorted(
            safe_grey,
            key=lambda r: (
                -((_market_metric(market.get(r["stock_code"])) or {}).get(
                    "avg_trading_value_20d_krw") or 0),
                r["stock_code"],
            ))
        core_seed = [r for r in core_seed
                     if (_market_metric(market.get(r["stock_code"])) or {})
                     .get("avg_trading_value_20d_krw")]
    core_seed = core_seed[:CORE_SEED_SIZE]
    core_pool = [r for r in core_seed if r["stock_code"] not in excluded]
    core_queue, core_counts = _eligible_queue(
        core_pool, SOURCE_LIQUIDITY_CORE, market, disclosures, short_terms,
        run_day=_run_day)

    # 관심 급증은 감시 전용이다. 차단 구간이어도 기록은 하되 선택하지 않는다.
    surge = []
    for row in all_rows:
        metric = _market_metric(market.get(row["stock_code"]))
        if not metric or metric["surge_ratio"] is None \
                or metric["surge_ratio"] < SURGE_RATIO_MIN:
            continue
        item = dict(row)
        item["candidate_source"] = SOURCE_INTEREST_SURGE
        item["candidate_source_label"] = SOURCE_LABELS[SOURCE_INTEREST_SURGE]
        item["market"] = metric
        item["watch_only"] = True
        surge.append(item)
    surge.sort(key=lambda r: (-r["market"]["surge_ratio"], r["stock_code"]))
    surge = surge[:SURGE_WATCH_SIZE]
    surge_codes = {r["stock_code"] for r in surge}

    queues = {
        SOURCE_LIQUIDITY_CORE: core_queue,
        SOURCE_HIDDEN_GEM: gem_queue,
    }
    if snapshot_blocked or invalid_inputs:
        queues = {source: [] for source in queues}
    # 자리: 보유 + 미체결 계획 등 자리 점유 기존 종목 + 예약 종목.
    # 이미 보유가 된 기존 종목은 held_codes에 있어 이중으로 세지
    # 않는다. 당일 매도한 종목은 daily_run이 occupies_seat=False로
    # 넘겨 자리는 비지만 하루 쿼터 사용량은 그대로 남는다.
    if isinstance(max_holdings, bool) \
            or not isinstance(max_holdings, int) or max_holdings < 0:
        max_holdings = 0
    max_holdings = min(max_holdings, MAX_HOLDINGS)
    seat_occupied = held_codes | reserved | {
        r["stock_code"] for r in prior_new if r["occupies_seat"]}
    seats = max(0, max_holdings - len(seat_occupied))
    prior_by_source = Counter(
        r["candidate_source"] for r in prior_new
        if r["candidate_source"] in BUY_SOURCES)
    prior_unknown_source = sum(
        1 for r in prior_new if r["candidate_source"] is None)
    capacity = min(seats, max(0, MAX_NEW_PER_DAY - len(prior_new)))
    if isinstance(capital_krw, bool) \
            or not isinstance(capital_krw, (int, float)) \
            or not math.isfinite(capital_krw) or capital_krw <= 0:
        # 자본금을 모르면 1주 판정도 예상 금액도 만들 수 없어
        # 신규 선택을 하지 않는다(NaN 크래시 방지 포함).
        capacity = 0
    if invalid_inputs:
        capacity = 0
    priority = _source_priority(run_date)
    selected: list[dict] = []
    selected_codes: set[str] = set()
    skipped: list[dict] = []
    skipped_keys: set[tuple[str, str]] = set()
    # 출처를 번갈아 뽑는다: 자리가 적어도 한 출처가 독점하지 않고,
    # 중복 종목과 1주도 못 사는 종목(N4)은 건너뛰고 같은 출처
    # 다음 순위를 탐색한다. 건너뛴 종목은 출처 쿼터를 쓰지 않는다.
    # 출처별 누적: 오늘 이미 쓴 개수에서 시작한다. 출처 미상은
    # 어느 출처였는지 몰라 두 출처 모두에서 차감한다(fail-closed).
    taken_by_source = {
        source: prior_by_source.get(source, 0) + prior_unknown_source
        for source in priority}
    remaining_by_source_before = {
        source: max(0, MAX_NEW_PER_SOURCE - taken_by_source[source])
        for source in BUY_SOURCES}
    while len(selected) < capacity:
        progressed = False
        for source in priority:
            if len(selected) >= capacity \
                    or taken_by_source[source] >= MAX_NEW_PER_SOURCE:
                continue
            for item in queues[source]:
                if item["stock_code"] in selected_codes:
                    continue
                skip = one_share_skip_record(item, source, capital_krw)
                if skip is not None:
                    key = (source, item["stock_code"])
                    if key not in skipped_keys:
                        skipped_keys.add(key)
                        skipped.append(skip)
                    continue
                chosen = dict(item)
                target_krw, first_tranche_krw = expected_amounts(
                    item, capital_krw)
                chosen["expected_target_amount_krw"] = target_krw
                chosen["expected_first_tranche_krw"] = first_tranche_krw
                chosen["candidate_sources"] = [source] + (
                    [SOURCE_INTEREST_SURGE]
                    if item["stock_code"] in surge_codes else [])
                chosen["selected"] = True
                chosen["selection_reason"] = (
                    f"{SOURCE_LABELS[source]} 대기열 {item['queue_rank']}위, "
                    f"품질 점수 {item['quality_score']}"
                    + (f", ML 브레이크(위험 백분위 "
                       f"{item.get('ml_percentile'):.1f}) 후순위 적용"
                       if item.get("ml_brake")
                       and item.get("ml_percentile") is not None else ""))
                selected.append(chosen)
                selected_codes.add(item["stock_code"])
                taken_by_source[source] += 1
                progressed = True
                break
        if not progressed:
            break

    panel = []
    for code, name, selected_band in WATCH_PANEL:
        row = dict(by_code.get(code) or {
            "stock_code": code, "corp_name": name, "band": None,
            "z2": None, "impairment_pct": None, "bsns_year": None,
            "companies": {"corp_name": name, "stock_code": code},
        })
        row["corp_name"] = row.get("corp_name") or name
        row["candidate_source"] = SOURCE_WATCH_PANEL
        row["candidate_source_label"] = SOURCE_LABELS[SOURCE_WATCH_PANEL]
        row["selected_band"] = selected_band
        row["watch_only"] = True
        row["recovered"] = row.get("band") in ("safe", "grey")
        panel.append(row)

    stage_counts = {
        "all_scores": len(all_rows),
        "band_counts": dict(sorted(band_counts.items())),
        "safe_grey": len(safe_grey),
        "held_count": len(held_codes),
        "max_holdings": max_holdings,
        "seats": seats,
        "seat_occupied_count": len(seat_occupied),
        "reserved_codes": sorted(reserved),
        # 하루 누적 상한 차감 내역(재실행 리셋 방지 증거).
        "prior_new_count": len(prior_new),
        "prior_new_codes": sorted(prior_codes),
        "prior_new_by_source": {
            source: prior_by_source.get(source, 0)
            for source in BUY_SOURCES},
        "prior_new_unknown_source_count": prior_unknown_source,
        "max_new_per_day": MAX_NEW_PER_DAY,
        "max_new_per_source": MAX_NEW_PER_SOURCE,
        "remaining_new_capacity": capacity,
        "invalid_exclusion_inputs": [repr(c) for c in invalid_inputs],
        "remaining_by_source_before_selection":
            remaining_by_source_before,
        "remaining_by_source": {
            source: max(0, MAX_NEW_PER_SOURCE - taken_by_source[source])
            for source in BUY_SOURCES},
        "new_capacity": capacity,
        "source_priority": list(priority),
        "hidden_gem": {
            "safe_with_z2": len(safe_rows),
            "top20_count": len(gem_top),
            "z2_threshold": gem_threshold,
            "operating_profit_2y_positive": len(gem_profit),
            "after_exclusions": len(gem_pool),
            **gem_counts,
        },
        "liquidity_core": {
            "seed_top60": len(core_seed),
            "after_exclusions": len(core_pool),
            **core_counts,
        },
        "interest_surge_watch": len(surge),
        "watch_panel": len(panel),
        "selected_by_source": dict(Counter(
            r["candidate_source"] for r in selected)),
        "selected": len(selected),
        "skipped_one_share_count": len(skipped),
        "skipped_one_share_codes": [r["stock_code"] for r in skipped],
        "ml_brake": {
            "scores_available": bool(ml_scores),
            "rule_pass_scored": sum(
                1 for r in all_rows
                if r.get("ml_score_status") in ("scored", "top_decile")),
            "top_decile": sum(1 for r in all_rows if r.get("ml_brake")),
            "queue_top_decile": sum(
                1 for queue in queues.values() for r in queue
                if r.get("ml_brake")),
            "queue_demoted": sum(
                1 for queue in queues.values() for r in queue
                if r.get("ml_queue_demoted")),
            "selected_top_decile": sum(
                1 for r in selected if r.get("ml_brake")),
        },
        "liquidity_ranking_failed": liquidity_ranking_failed,
        "snapshot_date": (snapshot_date.isoformat()
                          if snapshot_date else None),
        "snapshot_age_days": snapshot_age_days,
        "snapshot_blocked": snapshot_blocked,
        "snapshot_future_count": sum(
            1 for d in _snap_dates if d > _run_day),
        "snapshot_stale_count": sum(
            1 for d in _snap_dates
            if (_run_day - d).days > SNAPSHOT_MAX_AGE_DAYS),
        "snapshot_missing_count": sum(
            1 for r in all_rows if not r.get("snapshot_date")),
        "snapshot_invalid_count": sum(
            1 for r in all_rows if r.get("snapshot_date") and not _valid_snap(r)),
    }
    return {
        "rule_version": RULE_VERSION,
        "prior_new_selections": prior_new,
        "selected": selected,
        "skipped": skipped,
        "queues": queues,
        "surge_watch": surge,
        "watch_panel": panel,
        "stage_counts": stage_counts,
        "rows_by_code": by_code,
    }


def _bars_metric(bars: list[dict], today: date,
                 calendar: list[str] | None = None) -> tuple[dict, dict]:
    verdict = evaluate_short_term(bars, today=today, calendar=calendar)
    completed = [b for b in bars
                 if str(b.get("date") or "").replace("-", "")[:8]
                 < today.strftime("%Y%m%d")]
    ind = verdict.get("indicators") or (
        short_term_indicators(completed) if completed else {})
    metric = {
        "price": ind.get("last_close"),
        "avg_trading_value_20d_krw": ind.get("avg_trading_value_20d_krw"),
        "last_trading_value_krw": (
            int(completed[-1]["trading_value"]) if completed else None),
        "volatility_20d_pct": ind.get("volatility_20d_pct"),
    }
    if metric["last_trading_value_krw"] and metric["avg_trading_value_20d_krw"]:
        metric["surge_ratio"] = round(
            metric["last_trading_value_krw"]
            / metric["avg_trading_value_20d_krw"], 3)
    return metric, verdict


def collect_candidate_inputs(rows: dict[str, dict], client,
                             held_codes: set[str] | None = None,
                             banned_codes: set[str] | None = None,
                             disclosure_checker=None,
                             run_date: str | None = None,
                             ml_scores: dict | None = None,
                             prior_new_selections=None,
                             reserved_codes: set[str] | None = None) -> dict:
    """실제 실행용 입력 수집. DB 필터를 먼저 적용해 일봉 호출을 줄인다.

    유동성 핵심 씨앗은 키움 거래대금 상위 순위(ka10032)에서 받고,
    숨은 진주는 DB 조건 통과 종목을 품질 예비 순서로 60개씩 확인해
    대기열 15개를 채우면 멈춘다. 관심 급증 씨앗도 순위 종목의
    일봉으로 검증한다. 주문은 하지 않는다.
    """
    today = date.fromisoformat(run_date) if run_date else kst_today()
    held_codes = _code_set(held_codes)
    banned_codes = _code_set(banned_codes)
    # 오늘 이미 계획·주문한 신규 종목과 자리 예약 종목은 다시
    # 후보로 수집하지 않는다(누적 상한 차감과 같은 제외 집합).
    prior_codes = {r["stock_code"] for r in
                   normalize_prior_new_selections(prior_new_selections)}
    reserved = _code_set(reserved_codes)
    excluded = (held_codes | banned_codes | WATCH_PANEL_CODES
                | prior_codes | reserved)
    # 숨은 진주 예비 순서에도 ML 후순위를 적용해, 브레이크 종목만
    # 먼저 확인하다 대기열이 차서 비브레이크 종목을 못 보는 일을 막는다.
    # 키 표기 변형("005930"/"A005930") 중복은 정규화 코드로
    # 합치고 더 나쁜 행을 남긴다. 키와 행 코드가 다르면 행
    # 코드를 기준으로 삼아 제외 집합과 어긋나지 않게 한다.
    by_code: dict[str, dict] = {}
    for row in (rows.values() if isinstance(rows, dict) else []):
        if not isinstance(row, dict):
            continue
        normalized = annotate_ml_brake(normalize_row(row), ml_scores)
        code = normalized["stock_code"]
        if not code:
            continue
        prev = by_code.get(code)
        by_code[code] = (_worse_row(prev, normalized, today=today)
                         if prev else normalized)
    market: dict[str, dict] = {}
    short_terms: dict[str, dict] = {}
    disclosures: dict[str, dict] = {}
    fetch_counts = Counter()

    calendar_box: dict = {}

    def fetch_bars(codes: list[str]) -> None:
        if "calendar" not in calendar_box:
            # 거래일 달력은 수집 1회당 한 번만 조회한다.
            calendar_box["calendar"] = fetch_calendar(client, today) \
                if client is not None else None
            fetch_counts["calendar_calls"] += 1
        for code in dict.fromkeys(codes):
            if code in market or code in short_terms:
                continue
            fetch_counts["daily_bars_calls"] += 1
            try:
                bars = client.daily_bars(code)
                metric, verdict = _bars_metric(bars, today,
                                               calendar_box["calendar"])
                market[code] = metric
                short_terms[code] = verdict
            except Exception as e:  # 한 종목 실패는 그 종목만 연기
                short_terms[code] = evaluate_short_term(
                    None, error=str(e), today=today)

    def fetch_disclosures(codes: list[str]) -> None:
        missing = [c for c in dict.fromkeys(codes) if c not in disclosures]
        if not missing or disclosure_checker is None:
            return
        fetch_counts["disclosure_batches"] += 1
        fetch_counts["disclosure_codes"] += len(missing)
        try:
            checked = disclosure_checker(missing)
            if not isinstance(checked, dict):
                raise TypeError("공시 확인 결과 모양이 깨짐")
            disclosures.update(checked)
        except Exception:
            # 공시 확인 실패 종목은 경고 미확인으로 남아 큐에 들지 못한다.
            fetch_counts["disclosure_failures"] += 1

    seed_codes: list[str] = []
    ranking_failed = False
    if client is not None and hasattr(client, "trading_value_ranking"):
        try:
            ranking = client.trading_value_ranking()
            seed_codes = list(dict.fromkeys(
                normalize_stock_code(r.get("stock_code"))
                for r in ranking
                if isinstance(r, dict)
                and isinstance(r.get("stock_code"), (str, bytes))
                and r.get("stock_code")))
            fetch_counts["ranking_rows"] = len(seed_codes)
            if not seed_codes:
                ranking_failed = True
                fetch_counts["ranking_failures"] += 1
        except Exception:
            ranking_failed = True
            fetch_counts["ranking_failures"] += 1
    elif client is not None:
        ranking_failed = True

    if client is not None:
        # 유동성 핵심 씨앗 60개와 관심 급증 검증용 순위 종목을 확인한다.
        core_seed = [c for c in seed_codes
                     if c in by_code
                     and by_code[c].get("band") in ("safe", "grey")
                     and by_code[c].get("z2") is not None
                     and c not in excluded][:CORE_SEED_SIZE]
        fetch_bars(core_seed)
        fetch_bars([c for c in seed_codes if c in by_code][:SURGE_WATCH_SIZE])
        fetch_disclosures([
            c for c in core_seed
            if ((_market_metric(market.get(c)) or {}).get(
                "avg_trading_value_20d_krw") or 0)
            >= MIN_AVG_TRADING_VALUE_20D_KRW
            and _short_decision(short_terms, c) == "PASS"
        ])

        # 숨은 진주 DB 풀을 품질 예비 순서로 배치 확인한다.
        safe_rows = [r for r in by_code.values()
                     if r.get("band") == "safe" and r.get("z2") is not None]
        safe_rows.sort(key=lambda r: (-r["z2"], r["stock_code"]))
        gem_top = safe_rows[:int(len(safe_rows) * GEM_TOP_RATIO)]
        gem_pool = [r for r in gem_top
                    if (r.get("operating_profit") or 0) > 0
                    and (r.get("prev_operating_profit") or 0) > 0
                    and r["stock_code"] not in excluded]
        provisional = add_quality_scores([
            dict(r, market=_market_metric(market.get(r["stock_code"])) or {})
            for r in gem_pool
        ])
        eligible = 0
        for start in range(0, len(provisional), MARKET_BATCH_SIZE):
            batch = provisional[start:start + MARKET_BATCH_SIZE]
            fetch_bars([r["stock_code"] for r in batch])
            fetch_disclosures([
                r["stock_code"] for r in batch
                if ((_market_metric(market.get(r["stock_code"])) or {}).get(
                    "avg_trading_value_20d_krw") or 0)
                >= MIN_AVG_TRADING_VALUE_20D_KRW
                and MIN_PRICE_KRW <= ((_market_metric(
                    market.get(r["stock_code"])) or {}).get("price") or 0)
                <= MAX_PRICE_KRW
                and _short_decision(short_terms, r["stock_code"]) == "PASS"
            ])
            queue, _counts = _eligible_queue(
                gem_pool, SOURCE_HIDDEN_GEM, market, disclosures,
                short_terms, run_day=today)
            eligible = len(queue)
            fetch_counts["hidden_gem_batches"] += 1
            if eligible >= QUEUE_SIZE:
                break

    return {
        "market": market,
        "short_terms": short_terms,
        "disclosures": disclosures,
        "liquidity_seed_codes": seed_codes,
        "liquidity_ranking_failed": ranking_failed,
        "fetch_counts": dict(fetch_counts),
    }


def _quota_test_inputs():
    """누적 상한 테스트용 입력: 숨은 진주·유동성 핵심 대기열이 찬다."""
    rows, market, disclosures, short_terms = {}, {}, {}, {}
    for i in range(100):
        code = f"{i + 1:06d}"
        rows[code] = {
            "stock_code": code, "corp_name": f"회사{code}",
            "band": "safe", "z2": 20 - i * 0.1,
            "prev_z2": 19.5 - i * 0.1, "impairment_pct": -10.0,
            "bsns_year": 2025, "snapshot_date": "2026-12-30",
            "operating_profit": 100, "prev_operating_profit": 90,
            "revenue": 1000, "operating_margin_pct": 10.0,
            "debt_ratio_pct": 50.0}
        market[code] = {"price": 10_000,
                        "avg_trading_value_20d_krw": 1_000_000_000,
                        "last_trading_value_krw": 1_000_000_000,
                        "surge_ratio": 1.0, "volatility_20d_pct": 1.0}
        disclosures[code] = {"warning": 0}
        short_terms[code] = {"decision": "PASS"}
    seed = []
    for i in range(10):
        code = f"100{i + 1:03d}"
        seed.append(code)
        rows[code] = dict(rows["000001"], stock_code=code,
                          corp_name=f"회사{code}", band="grey", z2=1.0)
        market[code] = dict(market["000001"],
                            avg_trading_value_20d_krw=5_000_000_000)
        disclosures[code] = {"warning": 0}
        short_terms[code] = {"decision": "PASS"}
    return rows, market, disclosures, short_terms, seed


def test_prior_new_selections_deduct_daily_and_source_quota():
    rows, market, disclosures, short_terms, seed = _quota_test_inputs()
    prior = [
        {"stock_code": "900001", "candidate_source": SOURCE_HIDDEN_GEM},
        {"stock_code": "900002", "candidate_source": SOURCE_LIQUIDITY_CORE},
    ]
    result = build_candidates(
        rows, market=market, disclosures=disclosures,
        short_terms=short_terms, liquidity_seed_codes=seed,
        run_date="2026-12-31", prior_new_selections=prior)
    selected = result["selected"]
    # 하루 6 중 2개를 이미 썼으므로 이번 실행은 4개, 출처당 합계 3 이하.
    assert len(selected) == 4, selected
    by_source = Counter(r["candidate_source"] for r in selected)
    assert by_source[SOURCE_HIDDEN_GEM] <= 2
    assert by_source[SOURCE_LIQUIDITY_CORE] <= 2
    assert not ({"900001", "900002"}
                & {r["stock_code"] for r in selected})
    counts = result["stage_counts"]
    assert counts["prior_new_count"] == 2
    assert counts["remaining_new_capacity"] == 4


def test_prior_new_exhausted_and_unknown_source_fail_closed():
    rows, market, disclosures, short_terms, seed = _quota_test_inputs()
    six = [{"stock_code": f"90000{i}",
            "candidate_source": BUY_SOURCES[i % 2]} for i in range(6)]
    result = build_candidates(
        rows, market=market, disclosures=disclosures,
        short_terms=short_terms, liquidity_seed_codes=seed,
        run_date="2026-12-31", prior_new_selections=six)
    assert result["selected"] == []
    # 출처 미상 1개는 두 출처 모두에서 차감돼 이번 선택은 2+2=4개 이하.
    result = build_candidates(
        rows, market=market, disclosures=disclosures,
        short_terms=short_terms, liquidity_seed_codes=seed,
        run_date="2026-12-31",
        prior_new_selections=[{"stock_code": "900001"}])
    assert len(result["selected"]) == 4, result["selected"]
    assert result["stage_counts"]["prior_new_unknown_source_count"] == 1


def test_unfilled_prior_occupies_holding_seat():
    rows, market, disclosures, short_terms, seed = _quota_test_inputs()
    held = {f"800{i:03d}" for i in range(19)}
    prior = [{"stock_code": "900001",
              "candidate_source": SOURCE_HIDDEN_GEM}]
    result = build_candidates(
        rows, market=market, disclosures=disclosures,
        short_terms=short_terms, held_codes=held,
        liquidity_seed_codes=seed, run_date="2026-12-31",
        prior_new_selections=prior)
    # 보유 19 + 미체결 계획 1 = 자리 20개가 차서 신규 0.
    assert result["stage_counts"]["seats"] == 0
    assert result["selected"] == []
    # 그 종목이 체결돼 보유에 들어오면 이중으로 세지 않는다.
    result = build_candidates(
        rows, market=market, disclosures=disclosures,
        short_terms=short_terms, held_codes=held | {"900001"},
        liquidity_seed_codes=seed, run_date="2026-12-31",
        prior_new_selections=prior)
    assert result["stage_counts"]["seats"] == 0  # 보유 20
    result = build_candidates(
        rows, market=market, disclosures=disclosures,
        short_terms=short_terms,
        held_codes={f"800{i:03d}" for i in range(18)} | {"900001"},
        liquidity_seed_codes=seed, run_date="2026-12-31",
        prior_new_selections=prior)
    assert result["stage_counts"]["seats"] == 1
    assert len(result["selected"]) == 1


def main() -> None:
    """주문/로그 없이 현재 깔때기 단계별 개수와 대기열만 출력한다."""
    from daily_run import load_env
    from disclosure_check import check_disclosures

    load_env()
    rows = fetch_candidate_rows()
    from ml_brake import fetch_ml_scores
    try:
        ml_scores = fetch_ml_scores()
    except Exception:
        ml_scores = {}
    client = None
    if os.environ.get("KIWOOM_APP_KEY"):
        from kiwoom_client import KiwoomClient
        client = KiwoomClient()
    inputs = collect_candidate_inputs(
        rows, client,
        disclosure_checker=lambda codes: check_disclosures(codes),
        ml_scores=ml_scores)
    result = build_candidates(
        rows, market=inputs["market"], disclosures=inputs["disclosures"],
        short_terms=inputs["short_terms"],
        liquidity_seed_codes=inputs["liquidity_seed_codes"],
        liquidity_ranking_failed=inputs["liquidity_ranking_failed"],
        ml_scores=ml_scores)
    print(json.dumps({
        "stage_counts": result["stage_counts"],
        "fetch_counts": inputs["fetch_counts"],
        "selected": [
            {k: r.get(k) for k in (
                "stock_code", "corp_name", "candidate_source",
                "quality_score", "queue_rank", "band", "z2",
                "ml_percentile", "ml_brake")}
            for r in result["selected"]],
        "skipped": result["skipped"],
        "queues": {
            source: [
                {k: r.get(k) for k in (
                    "stock_code", "corp_name", "quality_score",
                    "queue_rank", "band", "z2",
                    "ml_percentile", "ml_brake", "ml_queue_demoted")}
                for r in queue]
            for source, queue in result["queues"].items()},
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
