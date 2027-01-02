"""리스크 가드레일: 규칙 엔진이 차단 결정을 내린다.

후보 종목코드 목록을 받아 Supabase risk_scores 최신 스냅샷을 조회하고,
critical/distress 구간 종목을 차단한다. 같은 사업연도 감사의견이
의견거절/부적정이면 구간 표지와 무관하게 critical로 차단한다
(점수 계산이 이미 critical로 판정하지만, 이중으로 확인한다).
LLM은 이 결정을 뒤집지 못한다.
"""
from __future__ import annotations

import json
import math
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone

DEFAULT_SUPABASE_URL = "https://xncszelytoeesdaubtzz.supabase.co"
BLOCK_BANDS = {"critical", "distress"}
AUDIT_BLOCK_CLASSES = {"disclaimer", "adverse"}
AUDIT_CLASS_KO = {"disclaimer": "의견거절", "adverse": "부적정"}
AUDIT_KO_TO_CLASS = {ko: cls for cls, ko in AUDIT_CLASS_KO.items()}
SNAPSHOT_STALE_DAYS = 3  # 3일 초과 스냅샷으로는 신규 매수하지 않는다
# 실행 환경 시간대(UTC 러너 등)와 무관하게 한국 날짜로 신선도를
# 판정한다. date.today()를 쓰면 UTC에서는 하루 전 날짜가 돼
# 4일 된 스냅샷이 3일로 보여 신규 매수 차단이 하루 밀린다.
KST = timezone(timedelta(hours=9))


def kst_today() -> date:
    """한국 날짜(고정 오프셋 +9)."""
    return datetime.now(KST).date()


def _get(path: str, base_url: str, anon_key: str) -> list[dict]:
    req = urllib.request.Request(
        base_url.rstrip("/") + "/rest/v1/" + path,
        headers={"apikey": anon_key, "Authorization": f"Bearer {anon_key}"},
    )
    with urllib.request.build_opener(urllib.request.ProxyHandler()).open(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


# 021/014 적용 전까지만 쓰는 임시 허용 목록. 적용 뒤에는
# 해당 열을 빼서 열이 사라지면 조회 실패로 올라가게 한다.
OPTIONAL_COLUMNS = ("equity", "equity_source", "audit_opinion_class")


def _missing_optional_column(err: urllib.error.HTTPError) -> str | None:
    """PostgREST 400 + code 42703일 때만 빠진 선택 열 이름을 돌려준다."""
    if err.code != 400:
        return None
    try:
        body = json.loads(err.read().decode("utf-8"))
    except Exception:
        return None
    if body.get("code") != "42703":
        return None
    message = str(body.get("message", ""))
    match = re.search(r"column \w+\.(\w+) does not exist", message)
    col = match.group(1) if match else None
    return col if col in OPTIONAL_COLUMNS else None


_CODE_RE = re.compile(r"[0-9A-Za-z]{6}\Z")
# PostgREST 기본 행 상한(1000)에 걸려 뒤쪽 종목이 조용히 빠지지
# 않게 청크로 나눠 조회한다. 빠진 종목은 no_score로 차단되는
# 안전 방향이지만, 보유 종목 매도 판정까지 정보가 사라진다.
_FETCH_CHUNK = 200


def _num(value) -> tuple[float | None, bool]:
    """(숫자, 깨짐 여부). None은 결측(깨짐 아님), bool·비숫자는 깨짐.

    숫자 문자열은 기존 동작대로 받는다. 거대한 int는 부호 있는
    무한대로 바꿔 호출자가 방향(차단/깨짐)을 정하게 한다.
    """
    if value is None:
        return None, False
    if isinstance(value, bool):
        return None, True
    try:
        return float(value), False
    except OverflowError:
        return (math.inf if value > 0 else -math.inf), False
    except (TypeError, ValueError):
        return None, True


def _audit_class(value) -> str | None:
    """감사의견 분류 정규화. 대소문자·공백 변형이 차단을 우회하면 안 된다.

    한글 표기("의견거절"/"부적정")도 차단 클래스로 읽는다(차단
    방향). 내부 공백도 걷어내 "의견 거절" 같은 띄어쓰기 변형이
    차단을 우회하지 못하게 한다(클로드 L2). 비문자열은 여기서
    None이지만 _audit_broken이 따로 형식 손상으로 차단한다.
    """
    if not isinstance(value, str):
        return None
    normalized = "".join(value.split()).lower()
    if not normalized:
        return None
    return AUDIT_KO_TO_CLASS.get(normalized, normalized)


def _audit_broken(value) -> bool:
    """감사의견 형식 손상 여부. None/결측·빈 문자열은 기존대로 결측.

    float NaN만 결측으로 본다(클로드 M1): NaN은 클래스 값이
    아니라 결측 센티넬이라, 생산자가 결측을 NaN으로 실어 보내면
    safe 전체가 unknown으로 막힌다. 현재 생산자는 결측을
    None/키 없음으로 내지만(candidate_inputs에는 감사의견 열
    자체가 없고 risk_scores 조회는 JSON null), 생산자 경계
    (fetch_scores·candidates.normalize_row)에서도 NaN을 None으로
    바꿔 기록에 남기지 않는다. 리스트·dict·숫자·bool 같은 다른
    비문자열은 형식 손상 차단을 유지한다.
    """
    if value is None or isinstance(value, str):
        return False
    return not (isinstance(value, float) and math.isnan(value))


_SNAPSHOT_RE = re.compile(
    r"(\d{4}-\d{2}-\d{2})"
    r"(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?"
    r"(?:Z|[+-]\d{2}:?\d{2})?)?\Z")


def _parse_snapshot_date(value) -> tuple[date | None, str]:
    """(날짜, 상태). 상태는 missing/valid/broken.

    문자열은 전체 형식을 검증한다. 앞 10자만 읽으면
    "2027-01-04xyz" 같은 오염 문자열이 정상 날짜로 통과한다.
    ISO datetime 접미사("2027-01-04T00:00:00+09:00")는 허용한다.
    """
    if value is None or value == "":
        return None, "missing"
    if isinstance(value, datetime):
        return value.date(), "valid"
    if isinstance(value, date):
        return value, "valid"
    if isinstance(value, str) and _SNAPSHOT_RE.match(value):
        try:
            snap = date.fromisoformat(value[:10])
            if len(value) > 10:
                datetime.fromisoformat(value.replace("Z", "+00:00"))
            return snap, "valid"
        except ValueError:
            return None, "broken"
    return None, "broken"


def _row_severity(row: dict, today: date | None = None) -> tuple:
    """중복 행 중 더 나쁜 쪽을 고르기 위한 키(클수록 나쁨).

    decide 판정식과 같은 순서로 tier를 매긴다: 명시적 critical
    근거(감사의견 차단·자본잠식 50% 이상·자본총계 음수)가 가장
    나쁘고 unknown 표지에 밀리지 않으며, 깨진 숫자(NaN 포함)·
    깨진 감사의견 형식·깨지거나 오래된 스냅샷을 가진 safe/grey는
    정상 grey보다 나쁘다(decide에서 차단되는 행이 통과 행을
    이겨야 한다). 통과 구간 표지는 정확한 safe/grey만 인정하고
    변형("SAFE"/"Grey")은 decide처럼 unknown으로 본다.
    """
    today = today or kst_today()
    band = row.get("band")
    normalized = band.strip().lower() if isinstance(band, str) else None
    impairment, imp_broken = _num(row.get("impairment_pct"))
    equity, eq_broken = _num(row.get("equity"))
    audit_block = _audit_class(row.get("audit_opinion_class")) \
        in AUDIT_BLOCK_CLASSES
    audit_broken = _audit_broken(row.get("audit_opinion_class"))
    critical_impairment = impairment is not None and impairment >= 50
    critical_equity = equity is not None and equity < 0
    # NaN은 비교가 전부 거짓이라 명시적으로 깨짐에 넣는다.
    numeric_broken = imp_broken or eq_broken or (
        impairment is not None and not math.isfinite(impairment)
        and not critical_impairment) or (
        equity is not None and not math.isfinite(equity)
        and not critical_equity)
    snap, snap_state = _parse_snapshot_date(row.get("snapshot_date"))
    snap_age = (today - snap).days if snap is not None else None
    snapshot_block = snap_state == "broken" or (
        snap_age is not None
        and (snap_age < 0 or snap_age > SNAPSHOT_STALE_DAYS))
    if audit_block or critical_impairment or critical_equity:
        tier = 5
    elif normalized == "critical":
        tier = 4
    elif normalized == "distress":
        tier = 3
    elif band not in ("safe", "grey") or numeric_broken \
            or audit_broken or snapshot_block:
        tier = 2
    elif band == "grey":
        tier = 1
    else:
        tier = 0
    # 날짜 상태: 깨짐/미래/오래됨(2) > 없음(1) > 정상(0).
    # 같은 tier 안에서는 날짜가 나쁜 쪽이 이기고, 정확한 나이는
    # 마지막 동점 해소로만 쓴다(오래된 쪽이 보수적).
    date_bucket = 2 if snapshot_block else (
        1 if snap_state == "missing" else 0)
    z2, _ = _num(row.get("z2"))
    # Z″ 결측은 배분 위험량과 같은 동등값으로 비교한다
    # (챗지피티 L3). risk_budget은 결측에 위험량 +1.0을 더하는데
    # 이는 기준 2.6·기울기 0.5에서 Z″=0.6인 행과 같다. 결측을
    # 무조건 가장 나쁘게 보면 결측 행이 Z″=-2 행(위험량 더 큼)을
    # 이겨 비중이 커진다. 비유한·bool·읽을 수 없는 Z″도
    # risk_budget이 결측으로 취급하므로 같은 동등값을 쓴다.
    z2_key = z2 if z2 is not None and math.isfinite(z2) else 0.6
    imp_key = impairment if impairment is not None \
        and math.isfinite(impairment) else (
            1e18 if impairment == math.inf else -1e18)
    eq_key = equity if equity is not None \
        and math.isfinite(equity) else (
            -1e18 if equity == -math.inf else 1e18)
    return (tier, date_bucket, audit_block,
            bool(numeric_broken or audit_broken), -z2_key,
            imp_key, -eq_key,
            abs(snap_age) if snap_age is not None else 10 ** 9)


def fetch_scores(stock_codes: list[str]) -> dict[str, dict]:
    """종목코드 -> 최신 스냅샷 행. 환경변수 SUPABASE_URL과 SERVICE_ROLE(우선)/ANON 키 사용.

    형식이 맞는 6자리 코드만 조회한다. 쉼표·따옴표가 든 코드는
    in.() 필터를 깨뜨릴 수 있어 조회에서 빼고, 그 종목은 호출자
    쪽에서 no_score로 차단된다. 조회할 코드가 없으면 네트워크
    없이 빈 dict를 돌려준다.
    """
    if isinstance(stock_codes, (str, bytes)):
        stock_codes = [stock_codes]
    codes = []
    for code in stock_codes or []:
        if isinstance(code, str) and _CODE_RE.match(code) \
                and code not in codes:
            codes.append(code)
    if not codes:
        return {}
    base_url = os.environ.get("SUPABASE_URL", DEFAULT_SUPABASE_URL)
    anon_key = (os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or os.environ.get("SUPABASE_ANON_KEY"))
    if not anon_key:
        raise RuntimeError("SUPABASE_SERVICE_ROLE_KEY/ANON_KEY 환경변수가 없습니다.")
    latest = _get("risk_scores?select=snapshot_date&order=snapshot_date.desc&limit=1",
                  base_url, anon_key)
    if not latest:
        raise RuntimeError("risk_scores 스냅샷이 없습니다.")
    raw_date = latest[0].get("snapshot_date") \
        if isinstance(latest, list) and isinstance(latest[0], dict) else None
    try:
        snapshot_date = date.fromisoformat(str(raw_date)[:10]).isoformat()
    except (TypeError, ValueError):
        raise RuntimeError(
            f"risk_scores 최신 snapshot_date 모양이 깨짐: {raw_date!r}")
    # 마이그레이션 014/021 전이면 audit_opinion_class/equity
    # 컬럼이 없어 조회가 400(42703 undefined_column)으로 실패한다.
    # 그때만 빠진 열 하나를 빼고 다시 조회한다. 5xx·401·429 같은
    # 진짜 오류는 폴백으로 가리지 않고 그대로 올린다(클로드 검수
    # H1: 일시 장애로 재확인이 흔적 없이 꺼지면 안 된다).
    cols = ["band", "z2", "impairment_pct", "equity", "equity_source",
            "bsns_year",
            "snapshot_date", "audit_opinion_class"]
    dropped = []
    out: dict[str, dict] = {}
    severity_today = kst_today()
    for start in range(0, len(codes), _FETCH_CHUNK):
        chunk = codes[start:start + _FETCH_CHUNK]
        quoted = urllib.parse.quote(",".join(chunk), safe=",")
        while True:
            select = ",".join(cols) + ",companies!inner(corp_name,stock_code)"
            path = (f"risk_scores?select={select}"
                    f"&snapshot_date=eq.{snapshot_date}"
                    f"&companies.stock_code=in.({quoted})")
            try:
                rows = _get(path, base_url, anon_key)
                break
            except urllib.error.HTTPError as err:
                col = _missing_optional_column(err)
                if col is None or col not in cols:
                    raise
                cols.remove(col)
                dropped.append(col)
        if not isinstance(rows, list):
            raise RuntimeError(
                f"risk_scores 조회 응답이 목록이 아님: {type(rows).__name__}")
        for r in rows:
            # 깨진 행 하나가 전체 조회를 죽이지 않게 격리한다.
            # 빠진 종목은 no_score로 차단된다.
            if not isinstance(r, dict):
                continue
            companies = r.get("companies")
            code = companies.get("stock_code") \
                if isinstance(companies, dict) else None
            if code not in chunk:
                continue
            # 감사의견 결측 센티넬 NaN은 생산자 경계에서 None으로
            # 바꾼다(_audit_broken 주석 참조). 기록·JSON에도
            # NaN이 남지 않는다.
            audit_value = r.get("audit_opinion_class")
            if isinstance(audit_value, float) \
                    and math.isnan(audit_value):
                r["audit_opinion_class"] = None
            r["_dropped_columns"] = list(dropped)
            prev = out.get(code)
            # 중복 행은 나중 행이 아니라 더 나쁜 행이 이긴다
            # (candidates._worse_row와 같은 원칙).
            if prev is None or _row_severity(r, severity_today) \
                    > _row_severity(prev, severity_today):
                out[code] = r
    return out


def _snapshot_freshness(row: dict, today: date) -> dict:
    """스냅샷 날짜 신선도. 3일 초과면 snapshot_stale로 표시하고 신규 매수를 막는다.

    날짜가 아예 없는 행은 기존 계약대로 경고만 남기고 통과시킨다
    (날짜 없는 행을 통과로 기대하는 기존 테스트·호출 경로가 있다).
    반면 날짜가 있는데 깨졌거나(전체 형식 검증, "2027-01-04xyz"
    같은 접미사 오염 포함) 미래 날짜면 자료가 오염된 것이므로
    snapshot_stale로 표시해 신규 매수를 막는다. ISO datetime
    접미사는 허용한다.
    """
    value = row.get("snapshot_date")
    snap, state = _parse_snapshot_date(value)
    if state == "missing":
        return {"snapshot_date": value,
                "snapshot_age_days": None, "snapshot_stale": False,
                "snapshot_warning": "snapshot_date 없음: 최신성 확인 불가"}
    if state == "broken":
        return {"snapshot_date": value,
                "snapshot_age_days": None, "snapshot_stale": True,
                "snapshot_warning": (f"snapshot_date 깨짐({value!r}): "
                                     f"최신성 확인 불가, 신규 매수 차단")}
    raw = snap.isoformat()
    age = (today - snap).days
    if age < 0:
        return {"snapshot_date": raw, "snapshot_age_days": age,
                "snapshot_stale": True,
                "snapshot_warning": (f"스냅샷 날짜가 미래({raw}): "
                                     f"자료 오염 의심, 신규 매수 차단")}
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
    critical_impairment, critical_negative_equity, critical_score,
    distress_score,
    stale, unknown, no_score, pass_safe, pass_grey, snapshot_too_old,
    snapshot_invalid.
    감사의견 의견거절/부적정, 자본잠식 50% 이상, 자본총계 음수는 band가
    stale/unknown이어도 critical로 먼저 판정한다. 스냅샷이
    3일을 넘으면 safe/grey여도 신규 매수를 차단한다.

    경계 방어(2027-01-02 감사): 한 종목 행이 깨져도 그 종목만
    차단하고 나머지 판정은 계속한다. 감사의견·차단 구간 표지는
    대소문자·공백 변형까지 차단으로 읽되, safe/grey 통과 표지는
    정확한 표기일 때만 통과시킨다(변형은 unknown 차단). 자본잠식률·
    자본총계가 있는데 숫자로 읽을 수 없거나 NaN이면 정보 없음이
    아니라 깨진 정보로 보고 차단한다.
    """
    today = today or kst_today()
    if isinstance(stock_codes, (str, bytes)):
        stock_codes = [stock_codes]
    if not isinstance(scores, dict):
        scores = {}
    passed, blocked = [], []
    seen = []
    for code in stock_codes or []:
        if code in seen:  # 중복 코드는 한 번만 판정한다(이중 주문 방지)
            continue
        seen.append(code)
        try:
            row = scores.get(code)
        except TypeError:  # 해시 불가 코드 등
            row = None
        if row is None:
            blocked.append({"stock_code": code, "decision": "BLOCK",
                            "reason_code": "no_score",
                            "reason": "점수 없음(정보 없음은 안전이 아님)",
                            "snapshot_date": None, "snapshot_age_days": None,
                            "snapshot_stale": False,
                            "snapshot_warning": "점수 없음: 최신성 확인 불가"})
            continue
        if not isinstance(row, dict):
            blocked.append({"stock_code": code, "decision": "BLOCK",
                            "reason_code": "unknown",
                            "reason": f"점수 행 모양 깨짐({type(row).__name__}): 판단 불가",
                            "snapshot_date": None, "snapshot_age_days": None,
                            "snapshot_stale": False,
                            "snapshot_warning": "점수 행 깨짐: 최신성 확인 불가"})
            continue
        band = row.get("band")
        # 차단 구간 변형("CRITICAL" 등)은 차단으로 읽고, 통과 구간
        # 변형("SAFE" 등)은 통과로 승격하지 않는다.
        if isinstance(band, str) and band not in ("safe", "grey"):
            normalized = band.strip().lower()
            if normalized in ("critical", "distress", "stale", "unknown"):
                band = normalized
        audit_class = row.get("audit_opinion_class")
        audit_norm = _audit_class(audit_class)
        companies = row.get("companies")
        info = {
            "stock_code": code,
            "corp_name": companies.get("corp_name")
            if isinstance(companies, dict) else None,
            "band": band,
            "z2": row.get("z2"),
            "impairment_pct": row.get("impairment_pct"),
            "equity": row.get("equity"),
            "equity_source": row.get("equity_source"),
            "dropped_columns": row.get("_dropped_columns") or [],
            "bsns_year": row.get("bsns_year"),
            "audit_opinion_class": audit_class,
            **_snapshot_freshness(row, today),
        }
        impairment_raw = row.get("impairment_pct")
        equity_raw = row.get("equity")
        impairment, imp_broken = _num(impairment_raw)
        equity, eq_broken = _num(equity_raw)
        critical_impairment = impairment is not None and impairment >= 50
        critical_equity = equity is not None and equity < 0
        # NaN·읽을 수 없는 값은 비교가 전부 거짓이라 그냥 두면
        # safe로 통과한다. 방향이 이미 차단인 무한대(잠식률 +inf,
        # 자본총계 -inf)만 critical 근거로 쓰고 나머지는 깨짐이다.
        numeric_broken = imp_broken or eq_broken or (
            impairment is not None and not math.isfinite(impairment)
            and not critical_impairment) or (
            equity is not None and not math.isfinite(equity)
            and not critical_equity)
        # 감사의견이 있는데 문자열이 아니면(리스트 등) 형식
        # 손상이다. None/결측은 기존대로 통과시키되, 깨진 형식을
        # "의견 없음"으로 읽어 safe를 통과시키지 않는다.
        audit_broken = _audit_broken(audit_class)
        # stale/unknown 표지가 감사의견·자본잠식 critical을 가리지 않게 한다.
        if band != "critical" and (
                audit_norm in AUDIT_BLOCK_CLASSES
                or critical_impairment or critical_equity):
            info["band"] = band = "critical"
        if band == "critical":
            info["decision"] = "BLOCK"
            if audit_norm in AUDIT_BLOCK_CLASSES:
                info["reason_code"] = "critical_audit_opinion"
                info["reason"] = (
                    f"critical 구간 (감사의견 "
                    f"{AUDIT_CLASS_KO[audit_norm]}, "
                    f"{row.get('bsns_year')} 사업연도, "
                    f"Z\u2033={row.get('z2')})")
            else:
                if critical_impairment:
                    info["reason_code"] = "critical_impairment"
                elif critical_equity:
                    info["reason_code"] = "critical_negative_equity"
                else:
                    # 근거 열 없이 band만 critical인 경우. 없는
                    # 근거로 라벨을 붙이지 않는다(클로드 검수 M3).
                    info["reason_code"] = "critical_score"
                info["reason"] = (f"critical 구간 (Z\u2033={row.get('z2')}, "
                                  f"자본잠식률={impairment_raw}%, "
                                  f"자본총계={equity_raw})")
            blocked.append(info)
        elif band == "distress":
            info["decision"] = "BLOCK"
            info["reason_code"] = "distress_score"
            info["reason"] = (f"distress 구간 (Z\u2033={row.get('z2')}, "
                              f"자본잠식률={row.get('impairment_pct')}%)")
            blocked.append(info)
        elif band in ("grey", "safe") and (numeric_broken
                                           or audit_broken):
            info["decision"] = "BLOCK"
            info["reason_code"] = "unknown"
            info["reason"] = (f"자본잠식률/자본총계/감사의견 값 깨짐"
                              f"(자본잠식률={impairment_raw!r}, "
                              f"자본총계={equity_raw!r}, "
                              f"감사의견={audit_class!r}): 판단 불가")
            blocked.append(info)
        elif band in ("grey", "safe") and info["snapshot_stale"]:
            info["decision"] = "BLOCK"
            age = info["snapshot_age_days"]
            if age is not None and age > SNAPSHOT_STALE_DAYS:
                info["reason_code"] = "snapshot_too_old"
                info["reason"] = (f"스냅샷 {age}일 전"
                                  f"({info['snapshot_date']}) 자료라 "
                                  f"{SNAPSHOT_STALE_DAYS}일 초과, 신규 매수 차단")
            else:  # 깨진 날짜·미래 날짜
                info["reason_code"] = "snapshot_invalid"
                info["reason"] = info["snapshot_warning"]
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
