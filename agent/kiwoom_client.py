"""키움 REST API 클라이언트 뼈대.

환경변수: KIWOOM_APP_KEY, KIWOOM_SECRET_KEY, KIWOOM_MOCK(1=모의).
주문은 기본 dry_run=True이며 실제 전송하지 않는다.
실계좌 주문 연동은 해커톤 규정상 실격 사유이므로 이 코드에서 활성화하지 않는다.
"""
from __future__ import annotations

import json
import math
import os
import sys
import time
import urllib.error
import urllib.request

# 호출 간격 하한(초)과 HTTP 429 재시도 백오프(초). 키움 호출 제한에
# 걸리지 않게 모든 _post 사이에 최소 간격을 두고, 429면 기다렸다 재시도한다.
MIN_CALL_INTERVAL = 0.5
RETRY_DELAYS = (2, 4, 8)  # 최대 3회 재시도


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
    if not cash:
        return 0
    # 기준 필드는 전부 있어야 한다. 하나라도 없으면 남은 값으로
    # 추정하지 않고 0으로 막는다(fail-closed).
    required = ("d2_deposit_krw", "no_receivable_orderable_krw",
                "cash_receivable_krw")
    if any(cash.get(k) is None for k in required):
        return 0
    try:
        vals = [float(cash[k]) for k in required]
    except (TypeError, ValueError):
        return 0
    import math
    if not all(math.isfinite(v) for v in vals):
        return 0
    if vals[2] > 0:
        return 0
    return max(0, int(min(vals[0], vals[1])))


# 수량 파싱 규칙은 qty_parse 공용 모듈 하나만 쓴다. daily_run을
# import하면 순환이 되므로 분리했고(챗지피티 최종 재검수 H8),
# 보유 수량(rmnd_qty)도 daily_run._validate_holdings와 같은
# 규칙으로 파싱해 손상된 원본이 조용히 사라지지 않게 한다.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from qty_parse import parse_holding_qty  # noqa: E402
from qty_parse import parse_tradeable_qty as _parse_tradeable_raw  # noqa: E402,F401


class KiwoomClient:
    def __init__(self) -> None:
        self.app_key = os.environ.get("KIWOOM_APP_KEY")
        self.secret_key = os.environ.get("KIWOOM_SECRET_KEY")
        if not self.app_key or not self.secret_key:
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
                    return json.loads(resp.read().decode("utf-8"))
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
        self.token = data.get("token")
        if not self.token:
            raise RuntimeError(f"토큰 발급 실패: {data.get('return_msg', data)}")
        return self.token

    def stock_info(self, stock_code: str) -> dict:
        """주식 기본정보/현재가 조회 (ka10001)."""
        if not self.token:
            self.issue_token()
        data = self._post("/api/dostk/stkinfo", {"stk_cd": stock_code}, api_id="ka10001")
        if str(data.get("return_code")) != "0":
            raise RuntimeError(f"종목 조회 실패: {data.get('return_msg', data)}")
        return data

    def daily_bars(self, stock_code: str, base_dt: str | None = None) -> list[dict]:
        """주식 일봉 차트 조회 (ka10081, 수정주가). 정규화 일봉 목록 반환.

        upd_stkpc_tp=1이 수정주가다. 응답 행 키는 short_term.parse_bars가
        방어적으로 파싱한다. 전일 완성 일봉 기준 판정에 쓴다.
        """
        from datetime import date
        from short_term import parse_bars
        if not self.token:
            self.issue_token()
        body = {"stk_cd": stock_code,
                "base_dt": base_dt or date.today().strftime("%Y%m%d"),
                "upd_stkpc_tp": "1"}
        data = self._post("/api/dostk/chart", body, api_id="ka10081")
        if str(data.get("return_code")) != "0":
            raise RuntimeError(f"일봉 조회 실패: {data.get('return_msg', data)}")
        rows = None
        for key in ("stk_dt_pole_chart_qry", "stk_dt_pole_chart",
                    "chart_qry", "output", "list"):
            if isinstance(data.get(key), list):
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
        if str(data.get("return_code")) != "0":
            raise RuntimeError(
                f"거래대금 순위 조회 실패: {data.get('return_msg', data)}")

        def num(row, key):
            try:
                return float(str(row.get(key, "0")).replace(",", "") or 0)
            except ValueError:
                return 0.0

        out = []
        for row in data.get("trde_prica_upper") or []:
            code = str(row.get("stk_cd", "")).lstrip("A")
            if not code:
                continue
            out.append({
                "stock_code": code.zfill(6) if code.isdigit() else code,
                "corp_name": row.get("stk_nm"),
                "rank": int(num(row, "now_rank")) or None,
                "prev_rank": int(num(row, "pred_rank")) or None,
                "price": int(abs(num(row, "cur_prc"))) or None,
                "change_pct": num(row, "flu_rt"),
                "trading_value_krw": int(abs(num(row, "trde_prica")) * 1_000_000),
            })
        out.sort(key=lambda r: r["rank"] or 10**9)
        return out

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
        if str(data.get("return_code")) != "0":
            raise RuntimeError(f"잔고 조회 실패: {data.get('return_msg', data)}")

        def num(row, key):
            try:
                return float(str(row.get(key, "0")).replace(",", "") or 0)
            except ValueError:
                return 0.0

        rows = data.get("acnt_evlt_remn_indv_tot")
        if not isinstance(rows, list):
            raise RuntimeError("잔고 응답에 보유 목록 키가 없습니다(fail-closed)")
        out = []
        seen = set()
        for row in rows:
            if not isinstance(row, dict):
                raise RuntimeError("잔고 행 형식이 깨졌습니다(fail-closed)")
            raw_code = row.get("stk_cd")
            if isinstance(raw_code, bool) \
                    or not isinstance(raw_code, (str, int)):
                code = ""
            else:
                code = str(raw_code).strip().lstrip("A")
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
                continue  # 정확히 0주인 행만 건너뛴다(H8)
            if not code:
                raise RuntimeError(
                    "종목코드가 비었는데 보유 수량이 양수입니다"
                    f"(fail-closed): {row.get('rmnd_qty')!r}")
            if code in seen:
                raise RuntimeError("보유 종목 중복 행(fail-closed)")
            seen.add(code)
            entry = {
                "stock_code": code,
                "corp_name": row.get("stk_nm"),
                "qty": qty,
                "purchase_price": int(num(row, "pur_pric")),
                "eval_amount": int(abs(num(row, "evlt_amt"))),
                "profit_rate_pct": num(row, "prft_rt"),
            }
            # trde_able_qty 부재/빈 값은 모름이라 필드를 넣지
            # 않는다(H6). num() 기본값 0으로 만들면 필드 없는
            # 응답에서 전 의무 매도가 막힌다. 깨진 값은 None
            # (깨짐 표시), 정상 값은 int다.
            if "trde_able_qty" in row:
                raw_tradeable = row.get("trde_able_qty")
                if raw_tradeable is not None and not (
                        isinstance(raw_tradeable, str)
                        and not raw_tradeable.strip()):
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
        if str(data.get("return_code")) != "0":
            raise RuntimeError(f"예수금 조회 실패: {data.get('return_msg', data)}")

        def num(key):
            # 깨진 값은 0이 아니라 None: 배분 기준이 fail-closed로 막힌다
            try:
                v = float(str(data.get(key)).replace(",", ""))
            except (TypeError, ValueError):
                return None
            import math
            return int(v) if math.isfinite(v) else None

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
        if not (isinstance(stock_code, str) and len(stock_code) == 6
                and stock_code.isdigit()):
            raise ValueError(f"종목코드 형식이 아닙니다: {stock_code!r}")
        if isinstance(qty, bool) or not isinstance(qty, int) or qty <= 0:
            raise ValueError(f"주문 수량은 양의 정수여야 합니다: {qty!r}")
        if isinstance(price, bool) or not isinstance(price, int) or price < 0:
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
