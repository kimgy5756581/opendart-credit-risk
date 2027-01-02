"""키움 REST API 클라이언트 뼈대.

환경변수: KIWOOM_APP_KEY, KIWOOM_SECRET_KEY, KIWOOM_MOCK(1=모의).
주문은 기본 dry_run=True이며 실제 전송하지 않는다.
실계좌 주문 연동은 해커톤 규정상 실격 사유이므로 이 코드에서 활성화하지 않는다.
"""
from __future__ import annotations

import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

# 호출 간격 하한(초)과 HTTP 429 재시도 백오프(초). 키움 호출 제한에
# 걸리지 않게 모든 _post 사이에 최소 간격을 두고, 429면 기다렸다 재시도한다.
MIN_CALL_INTERVAL = 0.5
RETRY_DELAYS = (2, 4, 8)  # 최대 3회 재시도

# 실행 날짜는 KST 벽시계다(guardrail/short_term과 같은 고정).
# date.today()는 UTC 러너에서 하루 전 날짜가 돼 일봉 기준일이
# 어긋난다(2027-01-02 경계 감사: KST 06:51에 base_dt=20270101).
KST = timezone(timedelta(hours=9))

# 금액 상한(원). qty_parse.QTY_MAX와 같은 자릿수다. 이보다 큰
# 금액은 정상 잔고가 아니라 깨진 응답으로 본다: float 변환
# 정밀도 손실로 입력보다 큰 배분 현금이 만들어지는 것도 막는다.
MONEY_MAX = 10 ** 15

# 숫자 문자열 문법: ASCII 숫자, 올바른 천단위 쉼표, 소수만 받는다.
# float() 직접 파싱은 "nan"/"inf"/"1e9"/"1_000"/전각 숫자를 받고
# 쉼표 제거는 "1,0"을 10으로 만든다(qty_parse와 같은 이유).
_NUM_TEXT_RE = re.compile(
    r"^[+-]?(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?$")
# KRX 코드는 숫자로 시작한다(신형 0080G0 포함). 첫 글자 숫자
# 강제는 "A05930"이 A 접두사 제거를 피해 영숫자 코드로 통과해
# 중복 보유 검사를 우회하는 것을 막는다(클로드 검수 2027-01-02).
_CODE_RE = re.compile(r"^[0-9][0-9A-Z]{5}$")


def _strict_decimal(raw, cap: float = MONEY_MAX) -> Decimal | None:
    """응답 숫자를 Decimal로 정확히 파싱. 깨졌으면 None.

    float를 거치면 "8499999.99999999999"가 8500000으로 반올림되고
    JSON 숫자 1e-400이 0.0으로 언더플로해 미수금 0으로 둔갑한다
    (챗지피티 검수 H1·M1, 2027-01-02). 정수 여부와 상한은
    float 변환 전에 Decimal로 검사한다.
    """
    if isinstance(raw, bool):
        return None
    if isinstance(raw, Decimal):
        value = raw
    elif isinstance(raw, int):
        if abs(raw) > cap:
            return None
        value = Decimal(raw)
    elif isinstance(raw, float):
        if not math.isfinite(raw):
            return None
        value = Decimal(str(raw))
    elif isinstance(raw, str):
        text = raw.strip(" \t\r\n")
        if len(text) > 64 or not _NUM_TEXT_RE.match(text):
            return None
        try:
            value = Decimal(text.replace(",", ""))
        except InvalidOperation:
            return None
    else:
        return None
    if not value.is_finite() or value.copy_abs() > Decimal(cap):
        return None
    return value


def _strict_float(raw, cap: float = MONEY_MAX) -> float | None:
    """응답 숫자 엄격 파싱. 깨졌으면 None(정상 값으로 만들지 않음)."""
    value = _strict_decimal(raw, cap)
    return float(value) if value is not None else None


def _strict_int(raw, cap: float = MONEY_MAX) -> int | None:
    """정수 금액 파싱. 소수는 절단하지 않고 깨짐(None)이다.

    현금미수금 "0.9"를 int 절단으로 0으로 만들면 미수금이
    사라진 것처럼 보여 신규 매수가 열린다.
    """
    value = _strict_decimal(raw, cap)
    if value is None or value != value.to_integral_value():
        return None
    return int(value)


def _normalize_code(raw) -> str:
    """종목코드 정규화. 유효하지 않으면 빈 문자열.

    candidates.normalize_stock_code와 같은 방향이다: 공백 제거,
    대문자화, A 접두사는 뒤가 유효 코드일 때 하나만 제거,
    숫자 코드는 6자리 패딩. lstrip("A")는 "AA005930"과
    "ABCDEF"까지 깎아 다른 코드로 만들었고, 소문자 a 접두사는
    그대로 남아 중복 보유 검사를 우회했다(2027-01-02 감사).
    """
    if isinstance(raw, bool) or not isinstance(raw, (str, int)):
        return ""
    text = str(raw).strip(" \t\r\n")
    if not text.isascii():
        # 대문자 변환이 비ASCII를 ASCII 여러 글자로 바꿀 수 있다
        # ("1ß234"→"1SS234", 챗지피티 검수 L1).
        return ""
    text = text.upper()
    if len(text) == 7 and text.startswith("A") \
            and _CODE_RE.match(text[1:]):
        text = text[1:]
    if text.isascii() and text.isdigit() and len(text) <= 6:
        text = text.zfill(6)
    return text if _CODE_RE.match(text) else ""


def _return_ok(data) -> bool:
    """성공 return_code는 int 0 또는 문자열 "0"만이다.

    order_ledger.acceptance_fields와 같은 기준이다. "00"/0.0/
    False/None/누락은 성공이 아니다.
    """
    rc = data.get("return_code") if isinstance(data, dict) else None
    return (type(rc) is int and rc == 0) or rc == "0"


def allocatable_cash_from_detail(cash: dict | None) -> int:
    """배분 기준 현금(원). 아침 계획과 장중 실행이 같은 함수를 쓴다.

    기준은 D+2 추정예수금(d2_entra)과 미수불가 100% 주문가능금액
    (100stk_ord_alow_amt) 중 작은 쪽이다. 예수금(entr)은 결제 전
    잔고라 오늘 매수가 아직 안 빠져 있고, 일반 주문가능금액
    (ord_alow_amt)은 증거금률만큼 부풀 수 있어 둘 다 기준으로
    쓰지 않는다. D+2와 미수불가 금액은 오늘 체결분이 이미
    반영돼 있어 오늘 주문분을 다시 빼지 않는다(이중 차감 방지).
    현금미수금이 있으면 신규 매수를 멈춘다. 기준 필드가 둘 다
    없으면 0(fail-closed).
    """
    if not isinstance(cash, dict) or not cash:
        return 0
    # 기준 필드는 전부 있어야 한다. 하나라도 없으면 남은 값으로
    # 추정하지 않고 0으로 막는다(fail-closed). bool(True=1원),
    # 소수 절단, 음수 미수금(부호 깨짐), 상한 초과 금액도
    # 깨진 값이라 0이다.
    required = ("d2_deposit_krw", "no_receivable_orderable_krw",
                "cash_receivable_krw")
    vals = [_strict_int(cash.get(k)) for k in required]
    if any(v is None for v in vals):
        return 0
    if vals[2] != 0:
        # 미수금이 있으면(양수) 멈추고, 음수는 부호가 깨진
        # 응답이라 역시 멈춘다.
        return 0
    return max(0, min(vals[0], vals[1]))


# 수량 파싱 규칙은 qty_parse 공용 모듈 하나만 쓴다. daily_run을
# import하면 순환이 되므로 분리했고(챗지피티 최종 재검수 H8),
# 보유 수량(rmnd_qty)도 daily_run._validate_holdings와 같은
# 규칙으로 파싱해 손상된 원본이 조용히 사라지지 않게 한다.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from qty_parse import parse_holding_qty  # noqa: E402
from qty_parse import parse_tradeable_qty as _parse_tradeable_raw  # noqa: E402,F401


def _no_duplicate_keys(pairs):
    """JSON 중복 키 거부. 기본 파서는 마지막 값만 남겨
    {"ch_uncla":100,"ch_uncla":0}이 미수금 0으로, 보유 목록
    중복 키가 무보유로 둔갑한다(챗지피티 검수 H2)."""
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"JSON 중복 키(fail-closed): {key!r}")
        obj[key] = value
    return obj


def _reject_json_constant(name):
    raise ValueError(f"JSON 비유한 상수(fail-closed): {name}")


class KiwoomClient:
    def __init__(self) -> None:
        self.app_key = os.environ.get("KIWOOM_APP_KEY")
        self.secret_key = os.environ.get("KIWOOM_SECRET_KEY")
        # 공백뿐인 키나 앞뒤 공백이 붙은 키는 발급받은 키가
        # 아니다. 그대로 보내면 인증 실패로만 나타나 원인
        # 추적이 늦어지므로 생성 시점에 거부한다.
        if not self.app_key or not self.secret_key \
                or self.app_key != self.app_key.strip() \
                or self.secret_key != self.secret_key.strip():
            raise RuntimeError(
                "KIWOOM_APP_KEY / KIWOOM_SECRET_KEY 환경변수가 없습니다. "
                "키움 계좌 개설 후 REST API 앱키를 발급받아 설정하세요.")
        mock_env = os.environ.get("KIWOOM_MOCK", "1")
        if mock_env != "1":
            # 모의 전용 프로젝트다. "0"/"true"/빈 값 등이 실서버로
            # 새면 실계좌 조회와 모의 계획이 섞인다(챗지피티 지적).
            raise RuntimeError(
                "KIWOOM_MOCK은 1(모의)만 허용합니다: " + repr(mock_env))
        self.mock = True
        self.base = "https://mockapi.kiwoom.com" if self.mock else "https://api.kiwoom.com"
        self.token: str | None = None
        self._last_call_at: float | None = None  # 마지막 _post 시작 시각(monotonic)
        self._now = time.monotonic  # 테스트에서 교체 가능
        self._sleep = time.sleep    # 테스트에서 교체 가능

    def _wait_turn(self) -> None:
        """직전 호출로부터 최소 간격이 지나도록 기다린다."""
        if self._last_call_at is not None:
            wait = MIN_CALL_INTERVAL - (self._now() - self._last_call_at)
            if wait > 0:
                self._sleep(wait)

    def _open(self, req):
        return urllib.request.build_opener(
            urllib.request.ProxyHandler()).open(req, timeout=30)

    def _post(self, path: str, body: dict, api_id: str,
              retry: bool = True) -> dict:
        headers = {"Content-Type": "application/json;charset=UTF-8", "api-id": api_id}
        if self.token:
            headers["authorization"] = f"Bearer {self.token}"
        payload = json.dumps(body).encode("utf-8")
        for attempt in range(len(RETRY_DELAYS) + 1):
            self._wait_turn()
            self._last_call_at = self._now()
            req = urllib.request.Request(
                self.base + path, data=payload,
                headers=headers, method="POST")
            try:
                with self._open(req) as resp:
                    raw_body = resp.read()
                try:
                    data = json.loads(raw_body.decode("utf-8"),
                                      parse_float=Decimal,
                                      parse_constant=_reject_json_constant,
                                      object_pairs_hook=_no_duplicate_keys)
                except ArithmeticError as e:
                    # 거대 지수(1e999...)는 decimal.InvalidOperation
                    # 으로 새는데 ValueError 계열이 아니라 호출부
                    # 좁은 except를 빠져나간다(클로드 재검수).
                    raise ValueError(
                        "키움 응답 숫자 파싱 실패(fail-closed)") from e
                if not isinstance(data, dict):
                    # 호출부는 전부 dict 응답을 전제한다. list/str/
                    # null이 새면 .get AttributeError로 죽어 조회
                    # 실패와 구분이 안 된다. 주문 응답이어도
                    # 예외는 호출자가 접수 불명(unknown)으로
                    # 처리해 중복 주문을 막는다.
                    raise RuntimeError(
                        f"키움 응답이 객체가 아닙니다(fail-closed): "
                        f"{type(data).__name__}")
                return data
            except urllib.error.HTTPError as e:
                if retry and e.code == 429 and attempt < len(RETRY_DELAYS):
                    self._sleep(RETRY_DELAYS[attempt])  # 2, 4, 8초 백오프
                    continue
                raise

    def issue_token(self) -> str:
        data = self._post("/oauth2/token", {
            "grant_type": "client_credentials",
            "appkey": self.app_key,
            "secretkey": self.secret_key,
        }, api_id="au10001")
        token = data.get("token")
        # 숫자·리스트·공백 토큰을 그대로 저장하면 이후 모든
        # 호출이 깨진 Authorization 헤더로 나가고, 토큰이
        # truthy라 재발급도 안 된다. 검증 전에는 저장하지
        # 않는다(기존 토큰이 있으면 덮지 않는다).
        if not isinstance(token, str) or not token.strip() \
                or token != token.strip() \
                or any(not (33 <= ord(c) <= 126) for c in token) \
                or ("return_code" in data and not _return_ok(data)):
            # 원본 응답을 오류에 넣지 않는다: 실패 응답에 토큰이
            # 섞여 있으면 로그로 샌다(챗지피티 검수 M2).
            msg = data.get("return_msg")
            raise RuntimeError(
                f"토큰 발급 실패: {msg if isinstance(msg, str) else '응답 형식 오류'}")
        self.token = token
        return self.token

    def stock_info(self, stock_code: str) -> dict:
        """주식 기본정보/현재가 조회 (ka10001)."""
        code = _normalize_code(stock_code)
        if not code:
            raise ValueError(f"종목코드 형식이 아닙니다: {stock_code!r}")
        if not self.token:
            self.issue_token()
        data = self._post("/api/dostk/stkinfo", {"stk_cd": code}, api_id="ka10001")
        if not _return_ok(data):
            raise RuntimeError(f"종목 조회 실패: {data.get('return_msg', data)}")
        return data

    def daily_bars(self, stock_code: str, base_dt: str | None = None) -> list[dict]:
        """주식 일봉 차트 조회 (ka10081, 수정주가). 정규화 일봉 목록 반환.

        upd_stkpc_tp=1이 수정주가다. 응답 행 키는 short_term.parse_bars가
        방어적으로 파싱한다. 전일 완성 일봉 기준 판정에 쓴다.
        """
        from datetime import date
        from short_term import parse_bars
        code = _normalize_code(stock_code)
        if not code:
            raise ValueError(f"종목코드 형식이 아닙니다: {stock_code!r}")
        if base_dt is None:
            # KST 오늘. date.today()는 UTC에서 하루 전이다.
            base_dt = datetime.now(KST).date().strftime("%Y%m%d")
        elif not (isinstance(base_dt, str) and len(base_dt) == 8
                  and base_dt.isascii() and base_dt.isdigit()):
            raise ValueError(f"base_dt 형식이 아닙니다: {base_dt!r}")
        else:
            try:
                parsed_dt = date(int(base_dt[:4]), int(base_dt[4:6]),
                                 int(base_dt[6:]))
            except ValueError:
                raise ValueError(
                    f"base_dt가 실제 날짜가 아닙니다: {base_dt!r}")
            if parsed_dt > datetime.now(KST).date():
                raise ValueError(f"base_dt가 미래입니다: {base_dt!r}")
        if not self.token:
            self.issue_token()
        body = {"stk_cd": code,
                "base_dt": base_dt,
                "upd_stkpc_tp": "1"}
        data = self._post("/api/dostk/chart", body, api_id="ka10081")
        if not _return_ok(data):
            raise RuntimeError(f"일봉 조회 실패: {data.get('return_msg', data)}")
        rows = None
        for key in ("stk_dt_pole_chart_qry", "stk_dt_pole_chart",
                    "chart_qry", "output", "list"):
            if key in data:
                if not isinstance(data[key], list):
                    # 아는 키인데 목록이 아니면 깨진 응답이다.
                    # 다른 리스트를 추측해 쓰지 않는다.
                    raise RuntimeError(
                        "일봉 응답 목록 형식이 깨졌습니다(fail-closed)")
                rows = data[key]
                break
        if rows is None:  # 모르는 응답 모양이면 리스트 값 중 가장 긴 것
            lists = [v for v in data.values() if isinstance(v, list)]
            rows = max(lists, key=len) if lists else []
        return parse_bars(rows)

    def trading_value_ranking(self) -> list[dict]:
        """거래대금 상위 순위 (ka10032, 전체 시장/KRX/관리종목 제외).

        후보 깔때기의 유동성 핵심 씨앗과 관심 급증 검증 씨앗으로만
        쓴다. 순위 자체로 매수하지 않고 일봉 20일 평균 거래대금으로
        다시 검증한다. 거래대금 단위는 백만원으로 가정해 원으로 바꿔
        반환하지만, ka10081(백만원, 실응답 확인)과 같은 종목·같은 날로
        대조한 적은 없다(2026-12-30 기준 미검증). 현재 하위 코드는
        순위에서 종목코드만 쓰고 trading_value_krw를 판정에 쓰지
        않으므로 단위가 틀려도 매수 판정에는 영향이 없다. 이 값을
        판정에 쓰기 전에 실응답 대조부터 할 것.
        """
        if not self.token:
            self.issue_token()
        data = self._post("/api/dostk/rkinfo", {
            "mrkt_tp": "000", "mang_stk_incls": "0", "stex_tp": "1",
        }, api_id="ka10032")
        if not _return_ok(data):
            raise RuntimeError(
                f"거래대금 순위 조회 실패: {data.get('return_msg', data)}")
        rows = data.get("trde_prica_upper")
        if not isinstance(rows, list):
            # 목록 키가 없거나 목록이 아니면 빈 순위로 뭉개지
            # 않는다. 호출자는 조회 실패로 보고 씨앗을 버린다.
            raise RuntimeError(
                "거래대금 순위 응답에 목록이 없습니다(fail-closed)")

        def rank_of(row, key):
            value = _strict_int(row.get(key), cap=10 ** 6)
            # 음수 순위는 정렬에서 1위가 돼 깨진 행이 핵심
            # 씨앗으로 승격된다. 0·소수·깨진 값도 모름(None).
            return value if value is not None and value > 0 else None

        out = []
        for row in rows:
            if not isinstance(row, dict):
                continue  # 깨진 행 하나는 버린다(씨앗 전용 조회)
            code = _normalize_code(row.get("stk_cd"))
            if not code:
                continue
            price = _strict_int(row.get("cur_prc"))
            change = _strict_float(row.get("flu_rt"), cap=10 ** 6)
            value = _strict_float(row.get("trde_prica"))
            out.append({
                "stock_code": code,
                "corp_name": row.get("stk_nm")
                if isinstance(row.get("stk_nm"), str) else None,
                "rank": rank_of(row, "now_rank"),
                "prev_rank": rank_of(row, "pred_rank"),
                # 현재가 부호는 등락 방향 표기라 절댓값이 가격이다.
                "price": abs(price) if price else None,
                "change_pct": change,
                "trading_value_krw": int(abs(value) * 1_000_000)
                if value is not None else None,
            })
        out.sort(key=lambda r: r["rank"] or 10**9)
        # 중복 행은 가장 좋은 순위 하나만 남긴다.
        seen, deduped = set(), []
        for entry in out:
            if entry["stock_code"] in seen:
                continue
            seen.add(entry["stock_code"])
            deduped.append(entry)
        return deduped

    def holdings_detail(self) -> list[dict]:
        """보유 종목 상세 목록 (계좌평가잔고내역 kt00018).

        [{stock_code, corp_name, qty, purchase_price, eval_amount,
        profit_rate_pct}] 정확히 0주인 행만 뺀다. 매도 판단의
        입력이다. rmnd_qty가 음수·비정수·잘못된 쉼표("1,0")거나
        종목코드가 비었는데 수량이 양수면 손상된 보유가 조용히
        사라지지 않게 예외를 던진다(챗지피티 최종 재검수 H8):
        호출자는 보유 조회 실패로 보고 매도·계획 매수 양쪽을
        막아야 한다. float 절단으로 "0.9"를 0주로 만들거나
        쉼표 제거로 "1,0"을 10주로 만들지 않는다. 파싱 규칙은
        daily_run._validate_holdings와 같은 qty_parse 공용
        모듈이다.
        tradeable_qty(매도 가능 수량)는 trde_able_qty 키가 있고
        빈 값이 아닐 때만 넣는다. 키 부재/빈 값은 "모름"이라
        필드 자체를 넣지 않는다: 0으로 만들면 필드가 없는 응답에서
        의무 매도가 전부 막힌다(챗지피티 재검수 H6). 값이 있는데
        깨졌으면(소수·음수·잘못된 쉼표 등) None으로 표시해
        호출자(daily_run._validate_holdings)가 깨짐으로 보고
        매도를 0주로 막게 하고, 정상 값은 int로 넣는다.
        """
        if not self.token:
            self.issue_token()
        data = self._post("/api/dostk/acnt",
                          {"qry_tp": "1", "dmst_stex_tp": "KRX"},
                          api_id="kt00018")
        if not _return_ok(data):
            raise RuntimeError(f"잔고 조회 실패: {data.get('return_msg', data)}")

        def money(row, key):
            # 키 부재는 기존 계약대로 0, 있는데 깨진 값(NaN/inf/
            # 잘못된 쉼표/소수/bool)은 None이다. float 절단이나
            # int(nan) 크래시로 만들지 않는다.
            if key not in row:
                return 0
            return _strict_int(row.get(key))

        rows = data.get("acnt_evlt_remn_indv_tot")
        if not isinstance(rows, list):
            raise RuntimeError("잔고 응답에 보유 목록 키가 없습니다(fail-closed)")
        out = []
        seen = set()
        for row in rows:
            if not isinstance(row, dict):
                raise RuntimeError("잔고 행 형식이 깨졌습니다(fail-closed)")
            raw_code = row.get("stk_cd")
            code = _normalize_code(raw_code)
            try:
                qty = parse_holding_qty(row.get("rmnd_qty"))
            except ValueError:
                raise RuntimeError(
                    "보유 수량 파싱 실패(fail-closed): "
                    f"{code or raw_code!r} {row.get('rmnd_qty')!r}")
            if qty < 0:
                raise RuntimeError(
                    "보유 수량이 음수입니다(fail-closed): "
                    f"{code or raw_code!r} {row.get('rmnd_qty')!r}")
            if qty == 0:
                # 0주인데 매도 가능 수량이 양수/깨짐이면 모순 행이다.
                # 그냥 건너뛰면 무보유로 둔갑해 신규 매수 후보로
                # 다시 들어간다(챗지피티 재검수 H3).
                raw_t = row.get("trde_able_qty")
                if raw_t is not None and not (
                        isinstance(raw_t, str)
                        and not raw_t.strip(" \t\r\n")):
                    parsed_t = _parse_tradeable_raw(raw_t)
                    if parsed_t is None or parsed_t > 0:
                        raise RuntimeError(
                            "보유 0주인데 매도 가능 수량이 양수/깨짐"
                            f"(fail-closed): {code or raw_code!r} {raw_t!r}")
                continue  # 정확히 0주인 행만 건너뛴다(H8)
            if not code:
                raise RuntimeError(
                    "종목코드가 유효하지 않은데 보유 수량이 양수입니다"
                    f"(fail-closed): {raw_code!r} {row.get('rmnd_qty')!r}")
            if code in seen:
                raise RuntimeError("보유 종목 중복 행(fail-closed)")
            seen.add(code)
            purchase_price = money(row, "pur_pric")
            if purchase_price is not None and purchase_price < 0:
                purchase_price = None  # 매입가는 음수가 될 수 없다
            eval_amount = money(row, "evlt_amt")
            profit_rate = _strict_float(row.get("prft_rt"), cap=10 ** 6) \
                if "prft_rt" in row else 0.0
            entry = {
                "stock_code": code,
                "corp_name": row.get("stk_nm")
                if isinstance(row.get("stk_nm"), str) else None,
                "qty": qty,
                "purchase_price": purchase_price,
                # 평가금액 부호는 기존대로 절댓값으로 읽는다.
                "eval_amount": abs(eval_amount)
                if eval_amount is not None else None,
                "profit_rate_pct": profit_rate,
            }
            # trde_able_qty 부재/빈 값은 모름이라 필드를 넣지
            # 않는다(H6). num() 기본값 0으로 만들면 필드 없는
            # 응답에서 전 의무 매도가 막힌다. 깨진 값은 None
            # (깨짐 표시), 정상 값은 int다.
            if "trde_able_qty" in row:
                raw_tradeable = row.get("trde_able_qty")
                if raw_tradeable is not None and not (
                        isinstance(raw_tradeable, str)
                        and not raw_tradeable.strip(" \t\r\n")):
                    entry["tradeable_qty"] = _parse_tradeable_raw(
                        raw_tradeable)
            out.append(entry)
        return out

    def cash_detail(self) -> dict:
        """예수금 상세 (kt00001). 배분 기준 현금 조회.

        entr=예수금(결제 전 잔고), ord_alow_amt=주문가능금액(증거금률
        반영이라 예수금보다 커 보일 수 있음), d2_entra=D+2 추정예수금,
        100stk_ord_alow_amt=미수불가 100% 주문가능금액,
        ch_uncla=현금미수금. 배분 기준은 allocatable_cash_from_detail
        참조. 증거금(profa_ch)은 매수 대금의 일부만 잡히므로 쓴
        돈으로 착각하면 안 된다(2026-12-30 사고).
        """
        if not self.token:
            self.issue_token()
        data = self._post("/api/dostk/acnt", {"qry_tp": "3"}, api_id="kt00001")
        if not _return_ok(data):
            raise RuntimeError(f"예수금 조회 실패: {data.get('return_msg', data)}")

        def num(key):
            # 깨진 값은 0이 아니라 None: 배분 기준이 fail-closed로
            # 막힌다. 소수("0.9" 미수금)는 절단해 0으로 만들지
            # 않고 깨짐으로 본다.
            return _strict_int(data.get(key))

        return {"deposit_krw": num("entr") or 0,
                "orderable_krw": num("ord_alow_amt") or 0,
                "d2_deposit_krw": num("d2_entra")
                if "d2_entra" in data else None,
                "no_receivable_orderable_krw":
                num("100stk_ord_alow_amt")
                if "100stk_ord_alow_amt" in data else None,
                "cash_receivable_krw": num("ch_uncla")
                if "ch_uncla" in data else None}

    def holdings(self) -> set[str]:
        """보유 종목코드 집합 (계좌평가잔고내역 kt00018)."""
        return {h["stock_code"] for h in self.holdings_detail()}

    def order(self, stock_code: str, qty: int, price: int = 0,
              side: str = "buy", dry_run: bool = True) -> dict:
        """모의 주문. dry_run=True(기본)면 전송하지 않고 계획만 반환한다.

        주문 경계 가드: 종목코드/수량/가격/방향이 경계 밖이면
        dry-run이어도 거부한다. 잘못된 방향이 매도로 해석되거나
        0/음수 수량이 전송되는 일을 막는다.
        """
        # dry_run은 bool만 받는다. 0/None/"" 같은 falsy 값이
        # 실전송으로, "false" 문자열이 dry-run으로 해석되는
        # truthiness 사고를 막는다.
        if not isinstance(dry_run, bool):
            raise ValueError(f"dry_run은 bool이어야 합니다: {dry_run!r}")
        # isdigit()은 전각·아랍 숫자도 통과시킨다. ASCII만 받는다.
        if not (isinstance(stock_code, str) and len(stock_code) == 6
                and stock_code.isascii() and stock_code.isdigit()):
            raise ValueError(f"종목코드 형식이 아닙니다: {stock_code!r}")
        if isinstance(qty, bool) or not isinstance(qty, int) \
                or qty <= 0 or qty > 10 ** 15:
            raise ValueError(f"주문 수량은 양의 정수여야 합니다: {qty!r}")
        if isinstance(price, bool) or not isinstance(price, int) \
                or price < 0 or price > MONEY_MAX:
            raise ValueError(f"주문 가격은 0 이상 정수여야 합니다: {price!r}")
        if side not in ("buy", "sell"):
            raise ValueError(f"주문 방향은 buy/sell만 허용합니다: {side!r}")
        plan = {"stock_code": stock_code, "qty": qty, "price": price,
                "side": side, "mock": self.mock, "dry_run": dry_run}
        if dry_run:
            return {"status": "dry_run", "plan": plan}
        if not self.mock:
            raise RuntimeError("실계좌 주문은 비활성화되어 있습니다(모의투자만 허용).")
        if not self.token:
            self.issue_token()
        api_id = "kt10000" if side == "buy" else "kt10001"
        body = {"dmst_stex_tp": "KRX", "stk_cd": stock_code, "ord_qty": str(qty),
                "ord_uv": str(price), "trde_tp": "3" if price == 0 else "0",
                "cond_uv": ""}
        # 주문 POST는 재전송 금지(중복 주문 방지)
        return self._post("/api/dostk/ordr", body, api_id=api_id, retry=False)
