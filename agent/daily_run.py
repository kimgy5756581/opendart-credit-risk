"""매일 운영 기록: 후보 유니버스 판단 -> 비중 배분 -> 모의 주문 계획 -> JSONL 로그.

기획서 증거용이다. 매일 한 번 실행하면 agent/logs/decisions-YYYYMMDD.jsonl에
종목별 판단(구간, Z″, 자본잠식률, 차단 여부와 이유, 비중, 주문 여부)이 쌓인다.
규칙을 매일 고치지 않는다. 기록만 쌓고, summary.py로 운영 일수와 차단
비율을 집계해 기획서에 인용한다.

기본은 dry-run이라 주문을 전송하지 않는다. --execute는 --plan-only와
함께일 때만 허용한다(매도만 아침에 실행, 매수는 실행 계획으로).
--execute만 주면 확인형 분할을 우회해 목표 전액을 바로 사므로
코드에서 거부한다(2026-12-30 우회 사고 재발 방지). 실제 매수는
장중 감시가 계획 항목을 실행 창에서 주문한다. 실계좌 주문은
kiwoom_client가 코드에서 막는다.

매수 판단 전에 보유 종목 매도 판단을 먼저 실행한다(sell_rules).
체력이 무너진 보유 종목(critical/distress 전환, severity 3 공시)을
내보내고, 매도 대금은 현금으로 두어 다음 매수 판단에서 재배분한다.
같은 날 판 종목은 그날 다시 사지 않는다.

--plan-only면 매수 주문을 바로 넣지 않고 판단만으로 실행 계획
파일(logs/plan-YYYYMMDD.json)을 남긴다. 실제 매수는 10:00~15:20
실행 창에서 장중 감시가 조건 충족 시 실행하고, 확인형 분할이라
첫날은 목표의 절반, 다음 날 재통과 시 나머지를 계획한다
(execution_window 참조). 매도 판단은 계획 모드에서도 아침에
실행된다(의무 매도를 장중까지 미루지 않는다).

같은 판단으로 그림자 포트폴리오 v2(공격형/보수형과 ML 브레이크
측정 쌍, 2027-01-04 시작)도 기록으로만 굴린다(shadow 참조). 실제 주문은 나가지
않고, 매일 판단 로그에 record_type="shadow" 기록으로 가상
평가액과 수익률이 남는다. --no-shadow로 끌 수 있다.

머신러닝 보조 브레이크(ml_brake 참조): 규칙 통과 종목 중 ML
위험 상위 10%는 차단하지 않고 대기열 후순위와 경고 +1단계
(비중 축소)로만 반영한다. 점수 조회가 실패하면 브레이크 없이
진행하고 실패를 기록한다.

종목코드를 주지 않으면 고정 유니버스가 아니라 후보 깔때기
(candidates 참조)를 쓴다. 전 종목 점수에서 유동성 핵심과 숨은
진주 대기열을 만들고, 최대 보유 20종목 안에서 하루 신규 최대
6종목(출처별 3종목)만 매수 판단 대상으로 삼는다. 관심 급증은
감시 전용이고, 옛 distress/critical 15개는 주문 대상에서 제외한
위험 감시 패널로만 기록한다. 단계별 통과 수와 출처 태그도
판단 로그에 남는다. 종목코드를 명시하면 그 목록만 판단하는
기존 방식이다.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import date, datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from config import (BASE_RISK_BUDGET, CAPITAL_KRW,  # noqa: E402
                    MAIN_BASE_PCT, MAIN_CAP_AMOUNT_KRW, MAIN_CAP_PCT,
                    MAIN_RISK_CAP_PCT)
from candidates import (  # noqa: E402
    SOURCE_HELD, SOURCE_STAGED, WATCH_PANEL_CODES, build_candidates,
    collect_candidate_inputs, fetch_candidate_rows)
from disclosure_check import (  # noqa: E402
    apply_llm_warnings_file, attach_warnings, check_disclosures)
from execution_window import (  # noqa: E402
    PlanLockUnavailable, _checksum, after_account_epoch, build_plan,
    load_plan, load_staged_state, plan_file_lock, save_plan)
from kiwoom_client import allocatable_cash_from_detail  # noqa: E402
from guardrail import decide, fetch_scores  # noqa: E402
from ml_brake import apply_ml_brake, fetch_ml_scores, ml_fields  # noqa: E402
from order_ledger import acceptance_fields, not_submitted_fields, unknown_fields  # noqa: E402
from risk_budget import allocate  # noqa: E402
from sell_rules import SEVERITY3_REENTRY_BAN_DAYS, plan_sells  # noqa: E402
from shadow import init_state_file as init_shadow_state_file  # noqa: E402
from shadow import load_state as load_shadow_state  # noqa: E402
from shadow import needed_price_codes as shadow_needed_codes  # noqa: E402
from shadow import SHADOW_V2_START_DATE, run_shadow  # noqa: E402
from short_term import apply_short_term, check_short_term, evaluate  # noqa: E402

# 옛 후보 유니버스: 점수 구간이 섞인 50개(2026-12-30 선정, 기준 스냅샷 2026-12-29).
# 차단 확인용 표본이었고, 2026-12-30 후보 깔때기 도입 뒤 기본 운영에서는
# 쓰지 않는다. distress/critical 15개는 candidates.WATCH_PANEL로 분리돼
# 주문 대상에서 제외되고 감시 기록만 남는다. 이 목록은 종목코드를
# 명시한 진단 실행과 이름 조회에만 남긴다.
# 형식: (종목코드, 이름, 선정 당시 구간)
UNIVERSE: list[tuple[str, str, str]] = [
    # safe 25
    ("005930", "삼성전자", "safe"),
    ("000660", "SK하이닉스", "safe"),
    ("005380", "현대자동차", "safe"),
    ("000270", "기아", "safe"),
    ("005490", "POSCO홀딩스", "safe"),
    ("035420", "NAVER", "safe"),
    ("035720", "카카오", "safe"),
    ("068270", "셀트리온", "safe"),
    ("207940", "삼성바이오로직스", "safe"),
    ("066570", "LG전자", "safe"),
    ("086280", "현대글로비스", "safe"),
    ("012330", "현대모비스", "safe"),
    ("028260", "삼성물산", "safe"),
    ("006400", "삼성SDI", "safe"),
    ("051910", "LG화학", "safe"),
    ("003550", "LG", "safe"),
    ("017670", "SK텔레콤", "safe"),
    ("058470", "리노공업", "safe"),
    ("403870", "HPSP", "safe"),
    ("145020", "휴젤", "safe"),
    ("042700", "한미반도체", "safe"),
    ("352820", "하이브", "safe"),
    ("259960", "크래프톤", "safe"),
    ("036570", "NC", "safe"),
    ("051900", "LG생활건강", "safe"),
    # grey 10
    ("012450", "한화에어로스페이스", "grey"),
    ("034730", "SK", "grey"),
    ("015760", "한국전력공사", "grey"),
    ("001740", "SK네트웍스", "grey"),
    ("000120", "CJ대한통운", "grey"),
    ("034020", "두산에너빌리티", "grey"),
    ("161890", "한국콜마", "grey"),
    ("329180", "HD현대중공업", "grey"),
    ("086520", "에코프로", "grey"),
    ("097950", "CJ제일제당", "grey"),
    # distress 10 (차단 기록용)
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
    # critical 5 (차단 기록용)
    ("011810", "STX", "critical"),
    ("001470", "삼부토건", "critical"),
    ("068240", "다원시스", "critical"),
    ("245620", "EDGC", "critical"),
    ("060240", "스타코링크", "critical"),
]
NAMES = {code: name for code, name, _band in UNIVERSE}

DEFAULT_CAPITAL = CAPITAL_KRW     # 모의투자 원금(원)
# 종목당 최대 주문 금액(원). 최대 보유 20종목 자리 기준 5%.
DEFAULT_MAX_PER_STOCK = MAIN_CAP_AMOUNT_KRW  # 상한 50만원(5%)
LOG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")


def load_env() -> None:
    """프로젝트 루트 .env를 읽고 키움 모의 키 이름을 클라이언트 이름으로 잇는다.

    이미 설정된 환경변수는 덮지 않는다. 키 값은 출력하지 않는다.
    """
    here = os.path.dirname(os.path.abspath(__file__))
    for path in (os.path.join(here, "..", ".env"), os.path.join(here, ".env")):
        if not os.path.exists(path):
            continue
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if "=" in line and not line.startswith("#"):
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip())
        break
    if not os.environ.get("KIWOOM_APP_KEY") and os.environ.get("KIWOOM_MOCK_APP_KEY"):
        os.environ["KIWOOM_APP_KEY"] = os.environ["KIWOOM_MOCK_APP_KEY"]
    if not os.environ.get("KIWOOM_SECRET_KEY") and os.environ.get("KIWOOM_MOCK_SECRET_KEY"):
        os.environ["KIWOOM_SECRET_KEY"] = os.environ["KIWOOM_MOCK_SECRET_KEY"]
    os.environ.setdefault("KIWOOM_MOCK", "1")
    if not os.environ.get("SUPABASE_ANON_KEY"):
        # 공개 anon 키는 대시보드(docs/index.html)에 이미 공개돼 있다.
        html = os.path.join(here, "..", "docs", "index.html")
        if os.path.exists(html):
            m = re.search(r'ANON_KEY\s*=\s*"([^"]+)"',
                          open(html, encoding="utf-8").read())
            if m:
                os.environ["SUPABASE_ANON_KEY"] = m.group(1)


def fetch_held_codes(client) -> set[str]:
    """잔고(kt00018)에서 보유 종목코드 집합.

    실패하면 빈 집합으로 속이지 않고 중단한다. 보유를 모른 채
    진행하면 이미 가진 종목을 다시 사거나 의무 매도를 놓친다.
    """
    try:
        return client.holdings()
    except Exception as e:
        raise RuntimeError(f"잔고 조회 실패로 중단: {e}") from e


def today_traded_codes(log_dir: str | None, run_date: str):
    """오늘 이미 주문/매도한 종목 집합(재실행 중복 방지).

    매수 ordered, 매도 sold, 그리고 응답을 못 받은 매도
    (sell_error, 체결 여부 불확실)를 포함한다. 계정 초기화 전
    기록은 제외한다.
    """
    bought: set[str] = set()
    sold: set[str] = set()
    if not log_dir:
        return bought, sold
    stamp = run_date.replace("-", "")
    for name in (f"decisions-{stamp}.jsonl", f"intraday-{stamp}.jsonl"):
        path = os.path.join(log_dir, name)
        if not os.path.exists(path):
            continue
        try:
            with open(path, encoding="utf-8") as fh:
                lines = fh.readlines()
        except OSError:
            continue
        for line in lines:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            code = r.get("stock_code")
            if not code or not after_account_epoch(
                    r.get("run_at"), r.get("date")):
                continue
            if r.get("record_type") == "sell" or r.get("record_type") == "intraday":
                if r.get("sold") or r.get("sell_status") == "sell_error":
                    sold.add(code)
            elif r.get("ordered"):
                bought.add(code)
    return bought, sold


def _price(client, code: str) -> int:
    info = client.stock_info(code)
    return abs(int(str(info.get("cur_prc", "0")).replace(",", "") or 0))


def collect_shadow_prices(client, needed_codes, injected_prices=None,
                          short_term_results=None):
    """그림자 체결·평가 가격: 현재가 우선, 실패 시 전일 종가 대체.

    전일 종가로 먼저 채우면 밤사이 악재의 갭 하락을 그림자만
    피한다(클로드 v2 재검수 치명 지적). 그래서 클라이언트가 있으면
    필요한 종목마다 현재가를 먼저 조회하고, 조회 실패나 0원일 때만
    단기 층 전일 종가(last_close)로 대체한다. 종목별 출처를
    price_sources에 남긴다(current/last_close_fallback/injected).
    주입 가격은 테스트·진단용으로 그대로 쓰되 출처를 injected로
    표시한다. 실제 주문은 내지 않는다.
    """
    prices = dict(injected_prices or {})
    sources = {code: "injected" for code in prices}
    last_closes = {}
    for code, verdict in (short_term_results or {}).items():
        last_close = ((verdict or {}).get("indicators") or {}).get(
            "last_close")
        if last_close:
            last_closes[code] = last_close
    for code in needed_codes:
        if code in prices:
            continue
        if client is not None:
            try:
                current = _price(client, code)
            except Exception as e:
                print(f"경고: 그림자 현재가 조회 실패 {code}: {e}",
                      file=sys.stderr)
                current = 0
            if current > 0:
                prices[code] = current
                sources[code] = "current"
                continue
        if code in last_closes:
            prices[code] = last_closes[code]
            sources[code] = "last_close_fallback"
    return prices, sources


def load_position_history(log_dir: str | None, run_date: str):
    """과거 로그에서 매수일과 재진입 금지 종목을 읽는다.

    매수일: 주문 접수(ordered=True) 기록의 가장 이른 날짜. 아침 판단
    로그(decisions-*)뿐 아니라 장중 실행 로그(intraday-*)의 매수
    접수와 severity 3 매도 접수도 읽는다. 장중 매수만 있고 아침
    로그가 없으면 매수일이 비어 severity 3 판정이 흔들리기 때문이다.
    재진입 금지: 접수된 severity 3 매도(sold=True)의
    reentry_ban_until(옛 기록은 매도일+90일)이 run_date 이후인 종목.
    dry-run 계획(sell_qty만 있음)이나 응답 불확실(sell_error)은
    실제로 판 것이 아니므로 금지를 만들지 않는다.
    """
    purchase_dates: dict[str, str] = {}
    reentry_bans: dict[str, str] = {}
    if not log_dir or not os.path.isdir(log_dir):
        return purchase_dates, reentry_bans
    for name in sorted(os.listdir(log_dir)):
        if not ((name.startswith("decisions-")
                 or name.startswith("intraday-"))
                and name.endswith(".jsonl")):
            continue
        try:
            with open(os.path.join(log_dir, name), encoding="utf-8") as f:
                lines = f.readlines()
        except OSError:
            continue
        for line in lines:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            code = r.get("stock_code")
            rdate = str(r.get("date") or "")
            if not code or not rdate or rdate > run_date:
                continue
            if not after_account_epoch(r.get("run_at"), rdate):
                continue  # 초기화 전 옛 계좌 기록은 상태로 되살리지 않음
            if r.get("record_type") not in ("sell", "intraday") \
                    and r.get("ordered"):
                if code not in purchase_dates or rdate < purchase_dates[code]:
                    purchase_dates[code] = rdate
            if r.get("record_type") in ("sell", "intraday") \
                    and r.get("reason_code") == "sell_severity3" \
                    and r.get("sold"):
                ban = r.get("reentry_ban_until")
                if not ban:
                    try:
                        ban = (date.fromisoformat(rdate) + timedelta(
                            days=SEVERITY3_REENTRY_BAN_DAYS)).isoformat()
                    except ValueError:
                        ban = None
                if ban and ban >= run_date:
                    if code not in reentry_bans or ban > reentry_bans[code]:
                        reentry_bans[code] = ban
    return purchase_dates, reentry_bans



def load_quality_history(log_dir: str | None, run_date: str) -> dict:
    """과거 판단 로그에서 종목별 최근 품질 점수.

    보유 종목은 오늘 후보가 아니라 품질 점수가 없다. 매수 당시
    품질 점수를 이어붙여야 정상 목표 비중이 확신 배수를 잃지
    않는다(경고 축소 목표가 과도하게 작아지는 것 방지).
    """
    quality: dict[str, float] = {}
    if not log_dir or not os.path.isdir(log_dir):
        return quality
    for name in sorted(os.listdir(log_dir)):
        if not (name.startswith("decisions-") and name.endswith(".jsonl")):
            continue
        try:
            with open(os.path.join(log_dir, name), encoding="utf-8") as f:
                lines = f.readlines()
        except OSError:
            continue
        for line in lines:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            code = r.get("stock_code")
            rdate = str(r.get("date") or "")
            if not code or not rdate or rdate > run_date:
                continue
            if not after_account_epoch(r.get("run_at"), rdate):
                continue
            q = r.get("candidate_quality_score")
            if q is None:
                q = r.get("quality_score")
            if q is not None and r.get("record_type") in (None, "decision"):
                try:
                    quality[code] = float(q)
                except (TypeError, ValueError):
                    pass
    return quality


def attach_quality(items: list[dict], selected_by_code: dict,
                   quality_history: dict) -> list[dict]:
    """배분 입력에 품질 점수를 붙인다. 오늘 선택분이 이력보다 우선."""
    out = []
    for item in items:
        e = dict(item)
        code = e.get("stock_code")
        selected = selected_by_code.get(code) or {}
        q = selected.get("quality_score")
        if q is None:
            q = e.get("quality_score", quality_history.get(code))
        if q is not None:
            e["quality_score"] = q
        out.append(e)
    return out

def today_ordered_amount(log_dir: str | None, run_date: str) -> int:
    """오늘 이미 주문한 매수 금액 합계(판단 로그 + 장중 실행 로그).

    같은 날 두 번 실행하면 각 실행이 원금 전체를 다시 나눠 총
    매입이 원금을 넘는 사고가 있었다(2026-12-30). 배분 전에 오늘
    주문분을 차감하는 가드의 입력이다. 수량x가격이 있으면 그 값을,
    없으면 계획 금액(order_amount_krw/planned_amount_krw)을 쓴다.
    """
    if not log_dir:
        return 0
    total = 0
    stamp = run_date.replace("-", "")
    for name in (f"decisions-{stamp}.jsonl", f"intraday-{stamp}.jsonl"):
        path = os.path.join(log_dir, name)
        if not os.path.exists(path):
            continue
        try:
            with open(path, encoding="utf-8") as fh:
                lines = fh.readlines()
        except OSError:
            continue
        for line in lines:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if not r.get("ordered") or r.get("record_type") == "sell":
                continue
            if not after_account_epoch(r.get("run_at"), r.get("date")):
                continue  # 옛 계좌 주문분이 새 계좌 현금을 깎지 않게
            qty, price = r.get("order_qty"), r.get("current_price")
            if qty and price:
                total += int(qty) * int(price)
            else:
                total += int(r.get("order_amount_krw")
                             or r.get("planned_amount_krw") or 0)
    return total


def allocatable_cash(capital: int, cash: dict | None,
                     today_ordered: int,
                     injected_cash: int | None = None) -> int:
    """이번 실행에서 매수에 쓸 수 있는 현금 상한.

    실제 계좌 조회가 있으면 장중 실행과 같은 함수
    (allocatable_cash_from_detail)로 D+2 추정예수금과 미수불가
    100% 주문가능금액 중 작은 쪽을 쓴다. 둘 다 오늘 체결분이
    반영돼 있어 today_ordered를 다시 빼지 않는다. 조회가 없으면
    (테스트/진단) 원금에서 오늘 주문분을 뺀다.
    """
    if injected_cash is not None:
        return max(0, int(injected_cash) - today_ordered)
    if cash is not None:
        return allocatable_cash_from_detail(cash)
    return max(0, capital - today_ordered)


def run_daily(candidates: list[str] | None = None,
              scores: dict | None = None,
              held_codes: set[str] | None = None,
              holdings: list[dict] | None = None,
              execute: bool = False,
              client=None,
              capital: int = DEFAULT_CAPITAL,
              max_per_stock: int = DEFAULT_MAX_PER_STOCK,
              log_dir: str | None = LOG_DIR,
              run_date: str | None = None,
              disclosure_warnings: dict | None = None,
              short_term_results: dict | None = None,
              sell_disclosures: dict | None = None,
              sell_short_terms: dict | None = None,
              purchase_dates: dict | None = None,
              reentry_bans: dict | None = None,
              plan_only: bool = False,
              staged_state: dict | None = None,
              llm_warnings_path: str | None = None,
              shadow: bool = True,
              shadow_prices: dict | None = None,
              shadow_state: dict | None = None,
              shadow_disclosure_failed_codes: set[str] | None = None,
              use_funnel: bool | None = None,
              candidate_rows: dict | None = None,
              candidate_market: dict | None = None,
              candidate_disclosures: dict | None = None,
              candidate_short_terms: dict | None = None,
              liquidity_seed_codes: list[str] | None = None,
              liquidity_ranking_failed: bool = False,
              available_cash_krw: int | None = None,
              today_ordered_krw: int | None = None,
              ml_scores: dict | None = None,
              ml_brake_enabled: bool = True) -> list[dict]:
    """하루치 판단을 수행하고 기록 목록을 반환한다. log_dir가 있으면 JSONL에 추가.

    순서: 보유 종목 매도 판단 -> 후보 매수 판단. 매도 기록은
    record_type="sell", 매수 판단 기록은 record_type="decision"이다.
    scores/client/disclosure_warnings/holdings를 주입하면 네트워크 없이
    테스트할 수 있다. 실제 실행에서는 잔고(kt00018)로 보유 종목을
    조회해 매도 판단을 먼저 하고, 같은 날 판 종목은 매수에서 제외한다.
    execute=True는 plan_only=True와 함께일 때만 허용한다. 매도는
    아침에 실행하고 매수는 실행 계획 파일만 남긴다. execute만으로
    매수를 직접 주문하는 경로는 확인형 분할 우회라 거부한다.
    계획 항목 기록에는
    planned_amount_krw/tranche가 붙고 order_status="planned"가 된다.
    LLM 경고 파일(log_dir/llm_warnings.json, 또는 llm_warnings_path)이
    있으면 규칙 경고 위에 적용한다. 내릴 수 없고 접수번호 인용 시에만
    최대 +1단계다. 파일이 없으면 규칙 경고만 쓴다.
    shadow=True(기본)면 같은 통과 종목/경고/단기 판정으로 그림자
    포트폴리오 2종을 가상 리밸런싱해 record_type="shadow" 기록을
    뒤에 붙인다. 실제 주문은 나가지 않는다. 가격은 shadow_prices
    주입 > 단기 층 전일 종가 > 실제 실행 시 현재가 조회 순으로 채우고,
    가격 없는 종목은 가상 거래에서 빠진다.
    candidates를 주지 않으면 후보 깔때기를 쓴다(use_funnel=False면
    옛 50개 유니버스). 깔때기에서는 보유 종목과 선택된 신규 최대
    6종목만 매수 판단 기록이 되고, 단계별 통과 수/대기열/관심 급증/
    위험 감시 패널은 별도 record_type으로 남는다. candidate_*를
    주입하면 네트워크 없이 깔때기를 테스트할 수 있다.
    """
    explicit_candidates = list(candidates) if candidates else None
    run_date = run_date or date.today().isoformat()
    run_at = datetime.now().astimezone().isoformat(timespec="seconds")
    held_codes = set(held_codes or set())
    real_run = scores is None and candidate_rows is None
    if use_funnel is None:
        use_funnel = explicit_candidates is None and (
            real_run or candidate_rows is not None)
    candidates = explicit_candidates or [c for c, _n, _b in UNIVERSE]
    # LLM 경고 파일: 명시 경로가 없으면 log_dir 아래 파일을 본다.
    # 파일이 없으면 load 쪽에서 빈 dict가 돼 규칙 경고만 쓴다.
    if llm_warnings_path is None and log_dir:
        llm_warnings_path = os.path.join(log_dir, "llm_warnings.json")

    if execute and not plan_only:
        # 직접 매수는 확인형 분할(첫날 절반, 다음 날 재통과 시
        # 나머지)을 우회한다. 2026-12-30에 이 경로로 목표 전액이
        # 주문된 사고가 있어 진입점에서 거부한다. 매도 실행과
        # 매수 계획은 --plan-only --execute, 실제 매수는 장중
        # 실행 창(intraday_check)이 계획 항목으로만 한다.
        raise RuntimeError(
            "직접 매수 실행은 확인형 분할 우회라 금지합니다. "
            "--plan-only --execute로 계획만 만들고 장중 실행 창에서 "
            "주문하세요.")
    if execute:
        if client is None:
            raise RuntimeError("--execute에는 키움 클라이언트가 필요합니다.")
        if not getattr(client, "mock", False):
            raise RuntimeError("실계좌 주문은 비활성화되어 있습니다(모의투자만 허용).")

    # 보유 종목: 실제 실행이면 잔고에서 조회. 실패하면 전체 중단.
    # 보유를 모른 채 매수하면 중복 매수와 의무 매도 누락이 생긴다.
    if holdings is None and real_run and client is not None:
        try:
            holdings = client.holdings_detail()
        except Exception as e:
            raise RuntimeError(f"잔고 조회 실패로 중단: {e}") from e
    already_bought_today, already_sold_today = today_traded_codes(
        log_dir, run_date)
    holdings = holdings or []
    held_codes |= {h["stock_code"] for h in holdings}
    if purchase_dates is None or reentry_bans is None:
        hist_purchase, hist_bans = load_position_history(log_dir, run_date)
        purchase_dates = hist_purchase if purchase_dates is None else purchase_dates
        reentry_bans = hist_bans if reentry_bans is None else reentry_bans
    quality_history = load_quality_history(log_dir, run_date)
    banned_codes = set(reentry_bans or {})
    for h in holdings:
        if not h.get("purchase_date") and purchase_dates.get(h["stock_code"]):
            h["purchase_date"] = purchase_dates[h["stock_code"]]

    # ML 보조 점수: 실제 실행에서만 조회한다. 실패하면 브레이크
    # 없이 진행하되 기록에 남긴다(보조 층 실패가 규칙 판단을
    # 막지 않는다). 주입된 점수가 있으면 그대로 쓴다(테스트).
    ml_score_error = None
    if ml_scores is None and real_run and ml_brake_enabled:
        try:
            ml_scores = fetch_ml_scores()
        except Exception as e:
            ml_scores = {}
            ml_score_error = f"ML 점수 조회 실패: {e}"
            print(f"경고: {ml_score_error}, 브레이크 없이 진행",
                  file=sys.stderr)
    ml_scores = ml_scores or {}

    candidate_result = None
    candidate_fetch_counts: dict = {}
    candidate_error = None
    selected_by_code: dict[str, dict] = {}
    if use_funnel:
        if staged_state is None:
            staged_state = load_staged_state(log_dir, run_date)
        if candidate_rows is None:
            try:
                candidate_rows = fetch_candidate_rows()
            except Exception as e:
                # 깔때기 입력 실패 시 옛 유니버스로 되돌아가지 않는다.
                # 신규 후보 없이 보유 종목 판단만 남긴다(fail-closed).
                candidate_rows = {}
                candidate_error = f"후보 입력 조회 실패: {e}"
                print(f"경고: {candidate_error}", file=sys.stderr)
        if candidate_market is None or candidate_disclosures is None \
                or candidate_short_terms is None:
            if real_run and client is not None and candidate_rows:
                inputs = collect_candidate_inputs(
                    candidate_rows, client, held_codes=held_codes,
                    banned_codes=banned_codes,
                    disclosure_checker=lambda codes: check_disclosures(
                        codes, llm_warnings_path=llm_warnings_path,
                        today=date.fromisoformat(run_date)),
                    run_date=run_date,
                    ml_scores=ml_scores if ml_brake_enabled else {})
                candidate_market = inputs["market"] \
                    if candidate_market is None else candidate_market
                candidate_disclosures = inputs["disclosures"] \
                    if candidate_disclosures is None else candidate_disclosures
                candidate_short_terms = inputs["short_terms"] \
                    if candidate_short_terms is None else candidate_short_terms
                if liquidity_seed_codes is None:
                    liquidity_seed_codes = inputs["liquidity_seed_codes"]
                liquidity_ranking_failed = (
                    liquidity_ranking_failed
                    or inputs.get("liquidity_ranking_failed", False))
                candidate_fetch_counts = inputs["fetch_counts"]
            else:
                candidate_market = candidate_market or {}
                candidate_disclosures = candidate_disclosures or {}
                candidate_short_terms = candidate_short_terms or {}
        candidate_result = build_candidates(
            candidate_rows, market=candidate_market,
            disclosures=candidate_disclosures,
            short_terms=candidate_short_terms,
            held_codes=held_codes, banned_codes=banned_codes,
            liquidity_seed_codes=liquidity_seed_codes,
            liquidity_ranking_failed=liquidity_ranking_failed,
            run_date=run_date,
            ml_scores=ml_scores if ml_brake_enabled else {},
            # 1주 미만 건너뛰기(N4) 예상 금액은 실제 자본금 기준이다.
            capital_krw=capital)
        selected_by_code = {r["stock_code"]: r
                            for r in candidate_result["selected"]}
        staged_codes = {c for c, s in (staged_state or {}).items()
                        if s.get("remaining_amount_krw", 0) > 0}
        candidates = list(dict.fromkeys(
            [r["stock_code"] for r in candidate_result["selected"]]
            + sorted(held_codes | staged_codes)))
        scores = dict(candidate_result["rows_by_code"])
        if scores is not None and real_run:
            missing_scores = [c for c in candidates if c not in scores]
            if missing_scores:
                try:
                    scores.update(fetch_scores(missing_scores))
                except Exception as e:
                    print(f"경고: 보유 종목 점수 조회 실패: {e}",
                          file=sys.stderr)
        if disclosure_warnings is None:
            disclosure_warnings = dict(candidate_disclosures or {})
        if short_term_results is None:
            short_term_results = dict(candidate_short_terms or {})
    elif real_run:
        scores = fetch_scores(list(dict.fromkeys(
            candidates + sorted(held_codes))))
    scores = scores or {}
    result = decide(candidates, scores,
                    today=date.fromisoformat(run_date))

    # --- 매도 판단 (매수보다 먼저) ---
    sell_records: list[dict] = []
    sell_plans: dict[str, dict] = {}
    sold_today: set[str] = set()
    if holdings:
        held_list = [h["stock_code"] for h in holdings]
        data_errors: dict[str, str] = {}
        if sell_disclosures is None:
            sell_disclosures = dict(disclosure_warnings or {})
            missing_held = [c for c in held_list
                            if c not in sell_disclosures]
            if missing_held and real_run:
                try:
                    sell_disclosures.update(check_disclosures(
                        missing_held, llm_warnings_path=llm_warnings_path,
                        today=date.fromisoformat(run_date)))
                except Exception as e:  # 공시 조회 실패 시 매도 금지
                    data_errors = {c: f"공시 조회 실패: {e}"
                                   for c in missing_held}
            if llm_warnings_path:
                sell_disclosures = apply_llm_warnings_file(
                    sell_disclosures, llm_warnings_path,
                    today=date.fromisoformat(run_date))
        else:
            if llm_warnings_path:
                sell_disclosures = apply_llm_warnings_file(
                    sell_disclosures, llm_warnings_path,
                    today=date.fromisoformat(run_date))
        if sell_short_terms is None:
            sell_short_terms = dict(short_term_results or {})
            missing_short = [c for c in held_list
                             if c not in sell_short_terms]
            if missing_short and real_run and client is not None:
                sell_short_terms.update(
                    check_short_term(client, missing_short))
        score_by_code = {}
        for code in held_list:
            row = scores.get(code)
            if row is not None:
                score_by_code[code] = {
                    "band": row.get("band"), "z2": row.get("z2"),
                    "impairment_pct": row.get("impairment_pct"),
                    "audit_opinion_class": row.get("audit_opinion_class"),
                    "corp_name": (row.get("companies") or {}).get("corp_name"),
                }
        # 정상 목표 비중: 경고 0 기준으로 통과 종목 전체(보유 포함)를
        # 배분한 비중. 경고 축소는 이 정상 목표의 50%까지만 줄인다.
        normal_pool = list(result["pass"])
        pool_codes = {p["stock_code"] for p in normal_pool}
        for code in held_list:
            if code not in pool_codes and score_by_code.get(code, {}).get(
                    "band") in ("safe", "grey"):
                normal_pool.append({"stock_code": code,
                                    "band": score_by_code[code]["band"],
                                    "z2": score_by_code[code].get("z2"),
                                    "llm_warning": 0})
        normal_targets = {a["stock_code"]: a["weight_pct"]
                          for a in allocate(apply_ml_brake(
                              attach_quality(
                                  [dict(p, llm_warning=0,
                                        disclosure_warning=0)
                                   for p in normal_pool],
                                  selected_by_code, quality_history),
                              ml_scores,
                              enabled=ml_brake_enabled))}
        for plan in plan_sells(holdings, score_by_code,
                               disclosures=sell_disclosures,
                               short_terms=sell_short_terms,
                               data_errors=data_errors,
                               today=date.fromisoformat(run_date),
                               capital_krw=capital,
                               normal_targets=normal_targets):
            sell_plans[plan["stock_code"]] = plan
            record = {
                "record_type": "sell",
                "date": run_date,
                "run_at": run_at,
                "stock_code": plan["stock_code"],
                "corp_name": plan.get("corp_name")
                             or NAMES.get(plan["stock_code"]),
                "band": plan.get("band"),
                "warning": plan.get("warning"),
                "held_qty": plan.get("held_qty"),
                "decision": plan["decision"],
                "target_factor": plan["target_factor"],
                "planned_sell_qty": plan["planned_sell_qty"],
                "sell_qty": plan["sell_qty"],
                "deferred_cap": plan["deferred_cap"],
                "mandatory": plan.get("mandatory", False),
                "alert": plan.get("alert", False),
                "alert_reasons": plan.get("alert_reasons", []),
                "disclosure_source": (sell_disclosures.get(
                    plan["stock_code"]) or {}).get("source", "rule"),
                "current_weight_pct": plan.get("current_weight_pct"),
                "normal_target_weight_pct": plan.get(
                    "normal_target_weight_pct"),
                "target_weight_pct": plan.get("target_weight_pct"),
                "estimated_sell_amount_krw": plan.get(
                    "estimated_sell_amount_krw"),
                "no_trade": plan.get("no_trade", False),
                "purchase_date": plan.get("purchase_date"),
                "reentry_ban_until": plan.get("reentry_ban_until"),
                "review_required": plan.get("review_required", False),
                "review_reasons": plan.get("review_reasons", []),
                "profit_rate_pct": plan.get("profit_rate_pct"),
                "reason_code": plan["reason_code"],
                "reasons": plan["reasons"],
                "reason": " / ".join(plan["reasons"]),
                "sold": False,
                **not_submitted_fields("sell"),
                "sell_status": ("deferred_cap" if plan["deferred_cap"]
                                else "hold" if plan["sell_qty"] <= 0
                                else "dry_run"),
                "sell_error": None,
                "ord_no": None,
            }
            if plan["stock_code"] in already_sold_today \
                    and plan["sell_qty"] > 0:
                record["sell_qty"] = 0
                record["sell_status"] = "already_sold_today"
                record["reasons"] = record["reasons"] + [
                    "오늘 이미 매도한 기록이 있어 중복 매도하지 않음"]
                record["reason"] = " / ".join(record["reasons"])
                sold_today.add(plan["stock_code"])
            elif plan["sell_qty"] > 0:
                sold_today.add(plan["stock_code"])
                if execute:
                    try:
                        resp = client.order(plan["stock_code"],
                                            plan["sell_qty"], price=0,
                                            side="sell", dry_run=False)
                        record.update(acceptance_fields(resp, "sell"))
                        record["sold"] = record["order_accepted"]
                        record["sell_status"] = resp.get(
                            "return_msg", "unknown")
                        record["ord_no"] = resp.get("ord_no")
                    except Exception as e:  # 매도 실패 종목만 기록하고 계속
                        record.update(unknown_fields("sell"))
                        record["sell_status"] = "sell_error"
                        record["sell_error"] = str(e)
            sell_records.append(record)

    # 공시 경고 단계: 차단 결정은 규칙 엔진 몫이고, 경고는 비중만 줄인다.
    disclosure_warnings = dict(disclosure_warnings or {})
    disclosure_failed_codes: set[str] = set()
    for code, warning in (sell_disclosures or {}).items():
        disclosure_warnings.setdefault(code, warning)
    if real_run and result["pass"]:
        missing = [p["stock_code"] for p in result["pass"]
                   if p["stock_code"] not in disclosure_warnings]
        if missing:
            try:
                disclosure_warnings.update(check_disclosures(
                    missing,
                    items={p["stock_code"]: p for p in result["pass"]},
                    llm_warnings_path=llm_warnings_path,
                    today=date.fromisoformat(run_date)))
            except Exception as e:
                # 공시를 못 보면 경고 0으로 속이지 않는다. 해당
                # 종목은 오늘 매수에서 제외한다(fail-closed).
                print(f"경고: 공시 확인 실패, 해당 종목 매수 제외: {e}",
                      file=sys.stderr)
                disclosure_failed_codes.update(missing)
    if llm_warnings_path and disclosure_warnings:
        # 주입된 경고에도 파일 적용. 이미 적용된 종목은 규칙 단계
        # 기준 +1 상한이라 중복 적용으로 더 오르지 않는다.
        disclosure_warnings = apply_llm_warnings_file(
            disclosure_warnings, llm_warnings_path,
            today=date.fromisoformat(run_date))

    # 단기 층: 통과 종목만 본다. 차단 종목을 되살리지 못한다.
    # 실제 실행에서 일봉을 못 가져오면 DEFER(fail-closed)로 기록한다.
    short_term_results = dict(short_term_results or {})
    for code, verdict in (sell_short_terms or {}).items():
        short_term_results.setdefault(code, verdict)
    if real_run and result["pass"]:
        codes = [p["stock_code"] for p in result["pass"]
                 if p["stock_code"] not in short_term_results]
        if codes:
            if client is not None:
                short_term_results.update(check_short_term(client, codes))
            else:
                short_term_results.update({
                    c: evaluate(None, error="키움 클라이언트 없음")
                    for c in codes})

    # 비중 배분: 깔때기에서는 보유+선택 신규를 한 포트폴리오로 보고
    # 위험 예산을 나눈다. 신규 2종목만 배분하면 종목당 목표가
    # 최대 보유 20종목 기준보다 과도하게 커지기 때문이다. 보유
    # 종목은 목표 비중만 기록하고 주문하지 않는다. 명시 목록 방식은
    # 기존처럼 보유를 빼고 재배분한다.
    to_allocate = [p for p in apply_ml_brake(
                       attach_quality(
                           attach_warnings(result["pass"],
                                           disclosure_warnings),
                           selected_by_code, quality_history),
                       ml_scores, enabled=ml_brake_enabled)
                   if (use_funnel or p["stock_code"] not in held_codes)
                   and p["stock_code"] not in sold_today
                   and p["stock_code"] not in banned_codes
                   and p["stock_code"] not in already_bought_today
                   and p["stock_code"] not in disclosure_failed_codes]
    # 중립형(본체 실제 투자)은 위험 예산 배수 1이다. 공격형(2배)과
    # 보수형(절반)은 shadow.py가 같은 allocate 규칙에 배수 파생
    # 값만 바꿔 따로 돌린다. 허용 구간·대기열·상한은 세 유형 동일.
    allocated = {a["stock_code"]: a for a in allocate(
        to_allocate, total_budget=BASE_RISK_BUDGET,
        cap_pct=MAIN_CAP_PCT, risk_cap=MAIN_RISK_CAP_PCT,
        base_pct=MAIN_BASE_PCT)}

    # 배분 현금 상한: 고정 원금이 아니라 실제 주문가능 현금 기준.
    # 같은 날 이미 주문한 금액을 차감하고, 총 주문이 현금을 넘으면
    # 비례 축소한다(2026-12-30 이중 배분 사고 재발 방지).
    if today_ordered_krw is None:
        today_ordered_krw = today_ordered_amount(log_dir, run_date)
    cash_detail = None
    if available_cash_krw is None and real_run and client is not None \
            and hasattr(client, "cash_detail"):
        try:
            cash_detail = client.cash_detail()
        except Exception as e:
            if execute or plan_only:
                # 현금을 모르면 주문/계획을 만들지 않는다(fail-closed).
                print(f"경고: 예수금 조회 실패, 매수 금액 0으로 진행: {e}",
                      file=sys.stderr)
                cash_detail = {"deposit_krw": 0, "orderable_krw": 0,
                               "d2_deposit_krw": 0,
                               "no_receivable_orderable_krw": 0}
            else:
                print(f"경고: 예수금 조회 실패, 원금 기준으로 기록: {e}",
                      file=sys.stderr)
    allocatable = allocatable_cash(capital, cash_detail,
                                   today_ordered_krw,
                                   injected_cash=available_cash_krw)

    # 종목별 원금액을 먼저 계산해 총합이 배분 현금을 넘으면 비례 축소.
    raw_amounts: dict[str, int] = {}
    for item in result["block"] + result["pass"]:
        code0 = item["stock_code"]
        if item["decision"] == "BLOCK":
            continue
        alloc0 = allocated.get(code0, {})
        w0 = 0.0 if code0 in held_codes and use_funnel \
            else alloc0.get("weight_pct", 0.0)
        amt0 = min(int(capital * w0 / 100), max_per_stock) if w0 else 0
        verdict0 = short_term_results.get(code0)
        if verdict0 and code0 not in held_codes:
            _w, amt0 = apply_short_term(w0, amt0, verdict0)
        if code0 in sold_today or code0 in banned_codes \
                or code0 in already_bought_today \
                or code0 in disclosure_failed_codes:
            amt0 = 0
        raw_amounts[code0] = amt0
    total_raw = sum(raw_amounts.values())
    cash_scale = min(1.0, allocatable / total_raw) if total_raw > 0 else 1.0
    scaled_amounts = {c: int(a * cash_scale)
                      for c, a in raw_amounts.items()}

    records: list[dict] = []
    for item in result["block"] + result["pass"]:
        code = item["stock_code"]
        blocked = item["decision"] == "BLOCK"
        held = code in held_codes
        alloc = allocated.get(code, {})
        target_weight = alloc.get("weight_pct", 0.0)
        weight = 0.0 if held and use_funnel else target_weight
        amount = scaled_amounts.get(code, 0)
        verdict = short_term_results.get(code) if not blocked else None
        base_weight = alloc.get("base_weight_pct", target_weight)
        if verdict and not held:
            # 단기 층 축소는 raw_amounts 계산에 이미 반영됐다.
            weight, _amt = apply_short_term(weight, amount, verdict)
        selected_item = selected_by_code.get(code) or {}
        staged_item = (staged_state or {}).get(code) \
            if use_funnel else None
        candidate_source = selected_item.get("candidate_source") or (
            SOURCE_STAGED if staged_item and staged_item.get(
                "remaining_amount_krw", 0) > 0 else
            SOURCE_HELD if held and use_funnel else None)
        disclosure_warning = (disclosure_warnings.get(code) or {}).get(
            "warning", 0)
        if blocked:
            ml_item = {}
            effective_warning = None
        elif alloc:
            ml_item = alloc
            effective_warning = alloc.get("llm_warning", disclosure_warning)
        else:
            ml_item = apply_ml_brake(
                [dict(item, llm_warning=disclosure_warning,
                      disclosure_warning=disclosure_warning)],
                ml_scores, enabled=ml_brake_enabled)[0]
            effective_warning = ml_item.get("llm_warning",
                                            disclosure_warning)
        record = {
            "record_type": "decision",
            "date": run_date,
            "run_at": run_at,
            "stock_code": code,
            "corp_name": item.get("corp_name") or NAMES.get(code),
            "band": item.get("band"),
            "z2": item.get("z2"),
            "impairment_pct": item.get("impairment_pct"),
            "bsns_year": item.get("bsns_year"),
            "snapshot_date": item.get("snapshot_date"),
            "snapshot_age_days": item.get("snapshot_age_days"),
            "blocked": blocked,
            "decision": item["decision"],
            "reason": item.get("reason", ""),
            "candidate_source": candidate_source,
            "candidate_sources": selected_item.get(
                "candidate_sources") or (
                    [candidate_source] if candidate_source else []),
            "candidate_quality_score": selected_item.get("quality_score"),
            "candidate_queue_rank": selected_item.get("queue_rank"),
            "candidate_selection_reason": selected_item.get(
                "selection_reason"),
            **ml_fields(ml_item),
            "ml_score_error": ml_score_error,
            "disclosure_warning": disclosure_warning if not blocked else None,
            "llm_warning": effective_warning,
            "disclosure_reason": (disclosure_warnings.get(code) or {}).get(
                "reason", "") if not blocked else "",
            "disclosure_events": (disclosure_warnings.get(code) or {}).get(
                "events", []) if not blocked else [],
            "disclosure_source": (disclosure_warnings.get(code) or {}).get(
                "source", "rule") if not blocked else None,
            "rule_warning": (disclosure_warnings.get(code) or {}).get(
                "rule_warning") if not blocked else None,
            "cited_rcept_no": (disclosure_warnings.get(code) or {}).get(
                "cited_rcept_no") if not blocked else None,
            "llm_uplift_rejected": (disclosure_warnings.get(code) or {}).get(
                "llm_uplift_rejected") if not blocked else None,
            "quality_score": alloc.get("quality_score"),
            "conviction_multiplier": alloc.get("conviction_multiplier"),
            "desired_weight_pct": alloc.get("desired_weight_pct"),
            "weight_cap_pct": alloc.get("weight_cap_pct"),
            "cap_pct": alloc.get("cap_pct"),
            "weight_pct": weight,
            "target_weight_pct": target_weight,
            "base_weight_pct": base_weight,
            "short_term": verdict,
            "risk_units": alloc.get("risk_units"),
            "budget_used": alloc.get("budget_used"),
            "held": held,
            "reentry_ban_until": (reentry_bans or {}).get(code),
            "sell": sell_plans.get(code),
            "order_amount_krw": amount,
            "allocatable_cash_krw": allocatable,
            "today_ordered_krw": today_ordered_krw,
            "cash_scale": round(cash_scale, 4),
            "order_qty": None,
            "price_error": None,
            "ordered": False,
            "order_status": "blocked" if blocked else
                            ("skip_sold_today" if code in sold_today else
                             ("skip_already_ordered_today"
                              if code in already_bought_today else
                              ("skip_disclosure_error"
                               if code in disclosure_failed_codes else
                               ("skip_reentry_ban" if code in banned_codes else
                              ("skip_held" if held else
                              ("deferred" if verdict and verdict["decision"] == "DEFER"
                               else "excluded_short_term" if verdict
                               and verdict["decision"] == "EXCLUDE"
                               else "dry_run")))))),
            "ord_no": None,
        }
        # 매수 주문은 여기서 내지 않는다. plan_only 계획 항목을
        # 장중 실행 창이 확인형 분할로만 주문한다(직접 매수 경로
        # 자체를 두지 않아 분할 우회가 코드로 불가능하다).
        records.append(record)

    # 후보 순서대로 정렬해 매일 같은 모양의 로그가 되게 한다.
    # 매도 기록이 매수 판단 기록보다 앞에 온다(실행 순서와 같게).
    order = {c: i for i, c in enumerate(candidates)}
    records.sort(key=lambda r: order.get(r["stock_code"], len(order)))
    records = sell_records + records

    if candidate_result is not None:
        selected_codes = set(selected_by_code)
        candidate_records = [{
            "record_type": "candidate_funnel",
            "date": run_date,
            "run_at": run_at,
            "stock_code": None,
            "corp_name": None,
            "rule_version": candidate_result["rule_version"],
            "stage_counts": candidate_result["stage_counts"],
            "fetch_counts": candidate_fetch_counts,
            "error": candidate_error,
            "ml_score_error": ml_score_error,
            "selected": [
                {k: r.get(k) for k in (
                    "stock_code", "corp_name", "candidate_source",
                    "candidate_sources", "quality_score", "queue_rank",
                    "band", "z2", "selection_reason",
                    "ml_percentile", "ml_brake", "ml_queue_demoted")}
                for r in candidate_result["selected"]],
            # 1주도 못 사서 건너뛴 후보와 사유(N4)를 기록에 남긴다.
            "skipped": candidate_result.get("skipped") or [],
            "ordered": False,
            "reason": "전 종목 후보 깔때기 단계별 통과 수",
        }]
        skipped_by_key = {
            (r["candidate_source"], r["stock_code"]): r
            for r in (candidate_result.get("skipped") or [])}
        for source, queue in candidate_result["queues"].items():
            for item in queue:
                skip = skipped_by_key.get((source, item["stock_code"]))
                is_selected = item["stock_code"] in selected_codes
                candidate_records.append({
                    "record_type": "candidate_queue",
                    "date": run_date,
                    "run_at": run_at,
                    "stock_code": item["stock_code"],
                    "corp_name": item.get("corp_name"),
                    "band": item.get("band"),
                    "z2": item.get("z2"),
                    "candidate_source": source,
                    "candidate_source_label": item.get(
                        "candidate_source_label"),
                    "quality_score": item.get("quality_score"),
                    "quality_components_pct": item.get(
                        "quality_components_pct"),
                    "quality_rank": item.get("quality_rank"),
                    "queue_rank": item.get("queue_rank"),
                    **ml_fields(item),
                    "ml_queue_demoted": bool(item.get("ml_queue_demoted")),
                    "market": item.get("market"),
                    "selected": is_selected,
                    "skipped": bool(skip) and not is_selected,
                    "skip_reason_code": (skip or {}).get(
                        "skip_reason_code"),
                    "skipped_reason": (skip or {}).get("skipped_reason"),
                    "expected_target_amount_krw": (skip or {}).get(
                        "expected_target_amount_krw"),
                    "expected_first_tranche_krw": (skip or {}).get(
                        "expected_first_tranche_krw"),
                    "watch_only": False,
                    "ordered": False,
                    "order_status": (
                        "selected" if is_selected
                        else "skipped_one_share" if skip
                        else "waiting_quota"),
                    "reason": (
                        "하루 신규 상한/출처별 상한으로 선택"
                        if is_selected else
                        skip["skipped_reason"] if skip else
                        "대기열 기록, 오늘 신규 상한으로 미선택"),
                })
        for item in candidate_result["surge_watch"]:
            candidate_records.append({
                "record_type": "candidate_watch",
                "date": run_date,
                "run_at": run_at,
                "stock_code": item["stock_code"],
                "corp_name": item.get("corp_name"),
                "band": item.get("band"),
                "z2": item.get("z2"),
                "candidate_source": item["candidate_source"],
                "candidate_source_label": item.get(
                    "candidate_source_label"),
                "market": item.get("market"),
                "selected": False,
                "watch_only": True,
                "ordered": False,
                "order_status": "watch_only",
                "reason": "관심 급증은 감시 전용, 이 출처만으로 매수하지 않음",
            })
        for item in candidate_result["watch_panel"]:
            candidate_records.append({
                "record_type": "watch_panel",
                "date": run_date,
                "run_at": run_at,
                "stock_code": item["stock_code"],
                "corp_name": item.get("corp_name"),
                "band": item.get("band"),
                "selected_band": item.get("selected_band"),
                "z2": item.get("z2"),
                "impairment_pct": item.get("impairment_pct"),
                "bsns_year": item.get("bsns_year"),
                "candidate_source": item["candidate_source"],
                "candidate_source_label": item.get(
                    "candidate_source_label"),
                "recovered": item.get("recovered", False),
                "selected": False,
                "watch_only": True,
                "ordered": False,
                "order_status": "watch_only",
                "reason": "위험 감시 패널, 주문 대상에서 제외",
            })
        records = records + candidate_records

    if plan_only:
        if staged_state is None:
            staged_state = load_staged_state(log_dir, run_date)
        plan = build_plan([r for r in records
                           if r.get("record_type") == "decision"],
                          run_date, staged_state=staged_state,
                          created_at=run_at,
                          allocatable_cash_krw=allocatable,
                          held_codes=held_codes,
                          capital_krw=capital)
        # 재실행이 오늘 계획을 덮어써 실행 완료 항목을 pending으로
        # 되돌리면 중복 매수가 된다. 비pending 항목은 보존하고
        # 같은 종목의 새 항목은 버린다. 읽고-합치고-저장하는 구간
        # 전체를 장중 실행과 같은 계획 파일 잠금 안에서 한다.
        # 실행과 겹치면 끝날 때까지 기다렸다가 accepted를 보존하고,
        # 끝내 잠금을 못 얻으면 덮어쓰지 않는다(fail-closed).
        plan_saved = True
        if log_dir:
            try:
                with plan_file_lock(log_dir, run_date, timeout=120):
                    existing_plan = load_plan(log_dir, run_date)
                    if existing_plan:
                        preserved = [
                            i for i in existing_plan.get("items") or []
                            if i.get("status") != "pending"]
                        if preserved:
                            preserved_codes = {
                                i["stock_code"] for i in preserved}
                            plan["items"] = preserved + [
                                i for i in plan["items"]
                                if i["stock_code"] not in preserved_codes]
                            plan["checksum"] = _checksum(
                                run_date, plan["items"],
                                cancelled_staged=plan.get(
                                    "cancelled_staged"),
                                window=plan.get("window"),
                                created_at=plan.get("created_at"))
                    save_plan(log_dir, plan)
            except PlanLockUnavailable:
                plan_saved = False
        plan_items = {i["stock_code"]: i for i in plan["items"]
                      if i.get("status") == "pending"} \
            if plan_saved else {}
        pending_codes = {i["stock_code"] for i in plan["items"]
                         if i.get("status") == "pending"}
        for r in records:
            item = plan_items.get(r["stock_code"]) \
                if r.get("record_type") == "decision" else None
            r["planned_amount_krw"] = item["planned_amount_krw"] if item else None
            r["tranche"] = item["tranche"] if item else None
            if item:
                r["order_status"] = "planned"
            elif not plan_saved \
                    and r.get("record_type") == "decision" \
                    and r["stock_code"] in pending_codes:
                r["order_status"] = "plan_lock_unavailable"
                if isinstance(r.get("reasons"), list):
                    r["reasons"] = r["reasons"] + [
                        "계획 잠금을 얻지 못해 오늘 계획을 덮어쓰지 "
                        "않음(fail-closed)"]

    if shadow:
        # 그림자 v2: 같은 대기열·경고·단기 판정을 동결해 위험 예산
        # 배수만 바꿔 유형마다 따로 돌린다. v1 상태는 동결하고
        # 2027-01-04부터 새 상태 파일로 정수 주식 확인형 분할로
        # 가상 체결한다. 선택·계획·금액이 유형마다 따로 관리된다.
        # 실제 주문 없음.
        try:
            shadow_started = run_date >= SHADOW_V2_START_DATE
            state = shadow_state if shadow_state is not None else (
                load_shadow_state(log_dir, capital, run_date)
                if shadow_started else None)
            shadow_held_codes: set[str] = set()
            if state:
                for profile_state in state.values():
                    shadow_held_codes |= set(
                        (profile_state.get("positions") or {}).keys())
                    shadow_held_codes |= set(
                        (profile_state.get("staged") or {}).keys())
            # 그림자 보유 종목은 본체 후보 풀에 없어도 현재 구간·공시·
            # 단기 판정을 따로 가져온다. 안 그러면 critical 전환이나
            # severity 3 공시를 plan_sells가 보지 못해 의무 매도가
            # 그림자에서만 빠진다.
            shadow_scores = dict(scores or {})
            shadow_disclosures = dict(disclosure_warnings or {})
            for code, warning in (sell_disclosures or {}).items():
                shadow_disclosures.setdefault(code, warning)
            shadow_short_terms = dict(short_term_results or {})
            shadow_disclosure_failed = set(
                shadow_disclosure_failed_codes or set())
            shadow_disclosure_failed.update(
                c for c in disclosure_failed_codes
                if c in shadow_held_codes)
            for code, warning in shadow_disclosures.items():
                if code in shadow_held_codes and isinstance(warning, dict) \
                        and warning.get("error"):
                    shadow_disclosure_failed.add(code)
            if shadow_started and real_run and shadow_held_codes:
                missing_scores = [c for c in sorted(shadow_held_codes)
                                  if c not in shadow_scores]
                if missing_scores:
                    try:
                        shadow_scores.update(fetch_scores(missing_scores))
                    except Exception as e:
                        print(f"경고: 그림자 보유 점수 조회 실패: {e}",
                              file=sys.stderr)
                missing_disc = [c for c in sorted(shadow_held_codes)
                                if c not in shadow_disclosures]
                if missing_disc:
                    try:
                        shadow_disclosures.update(check_disclosures(
                            missing_disc,
                            llm_warnings_path=llm_warnings_path,
                            today=date.fromisoformat(run_date)))
                    except Exception as e:
                        # 경고 0으로 속이지 않는다. 해당 보유는 2차
                        # 보류·공시 매도 없음으로 본체와 같게 처리한다.
                        shadow_disclosure_failed.update(missing_disc)
                        print(f"경고: 그림자 보유 공시 조회 실패: {e}",
                              file=sys.stderr)
                for code in shadow_held_codes:
                    warning = shadow_disclosures.get(code)
                    if isinstance(warning, dict) and warning.get("error"):
                        shadow_disclosure_failed.add(code)
                if client is not None:
                    missing_short = [c for c in sorted(shadow_held_codes)
                                     if c not in shadow_short_terms]
                    if missing_short:
                        shadow_short_terms.update(
                            check_short_term(client, missing_short))
            if llm_warnings_path and shadow_disclosures:
                shadow_disclosures = apply_llm_warnings_file(
                    shadow_disclosures, llm_warnings_path,
                    today=date.fromisoformat(run_date))
            shadow_pool = [p for p in apply_ml_brake(
                               attach_quality(
                                   attach_warnings(result["pass"],
                                                   shadow_disclosures),
                                   selected_by_code, quality_history),
                               ml_scores, enabled=ml_brake_enabled)
                           if (p["stock_code"] not in banned_codes
                               and p["stock_code"]
                               not in shadow_disclosure_failed)
                           or p["stock_code"] in shadow_held_codes]
            shadow_queues = None
            if candidate_result is not None:
                # 대기열 전 종목을 가격 조회·유지 대상 풀에 넣는다.
                # 경고는 대기열 조건상 0, 품질·ML 표시는 그대로 쓴다.
                shadow_queues = {
                    src: [i for i in items
                          if i["stock_code"]
                          not in shadow_disclosure_failed
                          or i["stock_code"] in shadow_held_codes]
                    for src, items in candidate_result["queues"].items()}
                known = {p["stock_code"] for p in shadow_pool}
                for queue in shadow_queues.values():
                    for item in queue:
                        if item["stock_code"] not in known \
                                and (item["stock_code"] not in banned_codes
                                     or item["stock_code"]
                                     in shadow_held_codes):
                            # 대기열 항목에도 공시 이벤트를 붙인다.
                            # 안 붙이면 보유 종목이 대기열 경로로만
                            # 들어올 때 severity 3 의무 매도가
                            # 그림자에서 빠진다(클로드 재검수 지적 1).
                            entry = attach_warnings(
                                [dict(item)], shadow_disclosures)[0]
                            shadow_pool.append(entry)
                            known.add(entry["stock_code"])
            # 차단 구간으로 바뀐 그림자 보유도 풀에 넣는다(매수 대상이
            # 아니라 plan_sells 의무 매도 판정용이다).
            known = {p["stock_code"] for p in shadow_pool}
            result_by_code = {p["stock_code"]: p
                              for p in result["pass"] + result["block"]}
            for code in sorted(shadow_held_codes - known):
                item = result_by_code.get(code)
                if item is None:
                    row = shadow_scores.get(code) or {}
                    item = {
                        "stock_code": code,
                        "corp_name": (row.get("companies") or {}).get(
                            "corp_name") or NAMES.get(code),
                        "band": row.get("band"),
                        "z2": row.get("z2"),
                        "impairment_pct": row.get("impairment_pct"),
                        "audit_opinion_class": row.get(
                            "audit_opinion_class"),
                    }
                entry = attach_warnings([dict(item)],
                                        shadow_disclosures)[0]
                shadow_pool.append(entry)
            needed = shadow_needed_codes(state, shadow_pool) if state \
                else [p["stock_code"] for p in shadow_pool]
            prices, price_sources = collect_shadow_prices(
                client if shadow_started else None, needed,
                injected_prices=shadow_prices,
                short_term_results=shadow_short_terms)
            records = records + run_shadow(
                shadow_pool, short_term_results=shadow_short_terms,
                prices=prices, run_date=run_date, run_at=run_at,
                capital=capital, log_dir=log_dir, state=state,
                banned_codes=banned_codes, queues=shadow_queues,
                price_sources=price_sources,
                disclosure_failed_codes=shadow_disclosure_failed)
        except Exception as e:  # 그림자 실패가 운영 기록을 막으면 안 된다
            print(f"경고: 그림자 포트폴리오 실패: {e}", file=sys.stderr)
            records = records + [{
                "record_type": "shadow", "shadow_version": 2,
                "date": run_date, "run_at": run_at,
                "stock_code": None, "corp_name": None, "profile": None,
                "profile_label": None, "virtual": True, "ordered": False,
                "status": "error", "error": str(e),
                "reason": "그림자 포트폴리오 계산 실패, 실제 주문 없음",
            }]

    if log_dir:
        os.makedirs(log_dir, exist_ok=True)
        path = os.path.join(log_dir, f"decisions-{run_date.replace('-', '')}.jsonl")
        with open(path, "a", encoding="utf-8") as f:
            for r in records:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
    return records


def main() -> None:
    ap = argparse.ArgumentParser(description="매일 운영 판단 기록")
    ap.add_argument("codes", nargs="*",
                    help="후보 종목코드(기본: 전 종목 후보 깔때기)")
    ap.add_argument("--legacy-universe", action="store_true",
                    help="옛 고정 유니버스 50개로 판단(진단용)")
    ap.add_argument("--execute", action="store_true",
                    help="매도만 실제 모의 주문 전송. --plan-only와 "
                         "함께만 허용(직접 매수는 분할 우회라 거부)")
    ap.add_argument("--skip-held", action="store_true",
                    help="잔고 조회로 보유 종목 매도 판단 + 중복 매수 방지"
                         "(클라이언트가 있으면 기본으로 조회한다)")
    ap.add_argument("--capital", type=int, default=DEFAULT_CAPITAL)
    ap.add_argument("--max-per-stock", type=int, default=DEFAULT_MAX_PER_STOCK)
    ap.add_argument("--log-dir", default=LOG_DIR)
    ap.add_argument("--date", default=None, help="기록 날짜 YYYY-MM-DD(기본 오늘)")
    ap.add_argument("--plan-only", action="store_true",
                    help="매수는 주문하지 않고 실행 계획 파일만 남긴다"
                         "(장중 감시가 10:00~15:20에 실행, 확인형 분할)")
    ap.add_argument("--no-shadow", action="store_true",
                    help="그림자 포트폴리오 기록을 끈다(기본 켜짐)")
    ap.add_argument("--init-shadow-v2", action="store_true",
                    help="그림자 v2 상태 파일만 명시 초기화하고 종료"
                         "(이미 있으면 검증만 하고 덮지 않음, 주문 없음)")
    ap.add_argument("--no-ml-brake", action="store_true",
                    help="머신러닝 보조 브레이크를 끈다(진단용, 기본 켜짐)")
    args = ap.parse_args()
    if args.init_shadow_v2:
        path, created = init_shadow_state_file(args.log_dir, args.capital)
        print(f"그림자 v2 상태 파일 {'초기화' if created else '기존 유지'}: {path}")
        return
    if (args.execute or args.plan_only) and (
            args.codes or args.legacy_universe):
        # 실제 운영의 후보 원천은 후보 깔때기 하나다. 명시 종목이나
        # 옛 유니버스로 실행 계획을 만들면 하루 신규 상한·출처별
        # 제한을 우회한다. 진단용 dry-run(계획·실행 없음)만 허용.
        ap.error("명시 종목/--legacy-universe는 진단용 dry-run 전용입니다. "
                 "--execute/--plan-only와 함께 쓸 수 없습니다.")

    load_env()
    client = None
    holdings = None
    if args.execute or args.skip_held or os.environ.get("KIWOOM_APP_KEY"):
        from kiwoom_client import KiwoomClient
        try:
            client = KiwoomClient()
        except RuntimeError as e:
            if args.execute or args.skip_held:
                raise
            print(f"경고: {e} 단기 층은 연기 판정으로 기록됩니다.",
                  file=sys.stderr)
    records = run_daily(candidates=args.codes or None, holdings=holdings,
                        execute=args.execute, client=client,
                        capital=args.capital, max_per_stock=args.max_per_stock,
                        log_dir=args.log_dir, run_date=args.date,
                        plan_only=args.plan_only,
                        shadow=not args.no_shadow,
                        ml_brake_enabled=not args.no_ml_brake,
                        use_funnel=False if args.legacy_universe else None)
    decisions = [r for r in records
                 if r.get("record_type") in (None, "decision")]
    sells = [r for r in records if r.get("record_type") == "sell"]
    shadows = [r for r in records if r.get("record_type") == "shadow"]
    blocked = [r for r in decisions if r["blocked"]]
    deferred = [r for r in decisions if r["order_status"] == "deferred"]
    ordered = [r for r in decisions if r["ordered"]]
    planned = [r for r in decisions if r["order_status"] == "planned"]
    sold = [r for r in sells if r["sold"]]
    planned_sells = [r for r in sells if r["sell_qty"] > 0]
    print(f"{records[0]['date']} 판단 {len(decisions)}건, "
          f"차단 {len(blocked)}건, 연기 {len(deferred)}건, "
          f"매도 {len(sold) if args.execute else len(planned_sells)}건, "
          f"주문 {len(ordered)}건"
          + (f", 계획 {len(planned)}건(장중 실행 창)" if args.plan_only else "")
          + f"{'' if args.execute else ' (dry-run)'}")
    for r in records:
        if r.get("record_type") == "candidate_funnel":
            counts = r["stage_counts"]
            print(f"  [깔때기] 전 종목 {counts['all_scores']}개, "
                  f"safe+grey {counts['safe_grey']}개, "
                  f"숨은 진주 대기열 {counts['hidden_gem']['queue']}개, "
                  f"유동성 핵심 대기열 {counts['liquidity_core']['queue']}개, "
                  f"관심 급증 감시 {counts['interest_surge_watch']}개, "
                  f"신규 선택 {counts['selected']}개")
    for r in sells:
        print(f"  [매도] {r['stock_code']} {r['corp_name'] or ''} "
              f"{r['decision']} {r['sell_qty']}/{r['held_qty']}주 "
              f"{r['sell_status']} - {r['reason']}")
    for r in decisions:
        warn = f" 경고{r['llm_warning']}" if r.get("llm_warning") else ""
        source = f" [{r['candidate_source']}]" \
            if r.get("candidate_source") else ""
        print(f"  {r['stock_code']} {r['corp_name'] or ''}{source} "
              f"{r['decision']} 비중 {r['weight_pct']}%{warn} "
              f"{r['order_status']} - {r['reason']}"
              + (f" / {r['disclosure_reason']}" if r.get("disclosure_reason")
                 and r.get("llm_warning") else ""))
    for r in shadows:
        if r.get("profile"):
            print(f"  [그림자] {r['profile_label']} 평가액 "
                  f"{r['equity_krw']:,}원 누적 {r['return_pct']:+.2f}% "
                  f"당일 {r['daily_return_pct']:+.2f}% "
                  f"투자 {r['invested_pct']}% 현금 {r['cash_pct']}% "
                  f"({r['status']}, 실제 주문 없음)")
        else:
            print(f"  [그림자] 실패: {r.get('error')}")


if __name__ == "__main__":
    main()
