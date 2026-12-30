"""매일 운영 기록: 후보 유니버스 판단 -> 비중 배분 -> 모의 주문 계획 -> JSONL 로그.

기획서 증거용이다. 매일 한 번 실행하면 agent/logs/decisions-YYYYMMDD.jsonl에
종목별 판단(구간, Z″, 자본잠식률, 차단 여부와 이유, 비중, 주문 여부)이 쌓인다.
규칙을 매일 고치지 않는다. 기록만 쌓고, summary.py로 운영 일수와 차단
비율을 집계해 기획서에 인용한다.

기본은 dry-run이라 주문을 전송하지 않는다. --execute를 줄 때만 모의
주문을 실제로 넣으며, 종목당 최대 금액(--max-per-stock)을 넘지 않는다.
실계좌 주문은 kiwoom_client가 코드에서 막는다.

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

같은 판단으로 그림자 포트폴리오 2종(대담한 놈/소극적인 놈)도
기록으로만 굴린다(shadow 참조). 실제 주문은 나가지 않고, 매일
판단 로그에 record_type="shadow" 기록으로 가상 평가액과 수익률이
남는다. --no-shadow로 끌 수 있다.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import date, datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from disclosure_check import (  # noqa: E402
    apply_llm_warnings_file, attach_warnings, check_disclosures)
from execution_window import build_plan, load_staged_state, save_plan  # noqa: E402
from guardrail import decide, fetch_scores  # noqa: E402
from risk_budget import allocate  # noqa: E402
from sell_rules import SEVERITY3_REENTRY_BAN_DAYS, plan_sells  # noqa: E402
from shadow import load_state as load_shadow_state  # noqa: E402
from shadow import needed_price_codes as shadow_needed_codes  # noqa: E402
from shadow import run_shadow  # noqa: E402
from short_term import apply_short_term, check_short_term, evaluate  # noqa: E402

# 후보 유니버스: 점수 구간이 섞인 50개(2026-12-30 선정, 기준 스냅샷 2026-12-29).
# 대형주만으로는 가드레일 차단이 거의 일어나지 않아, 구간별 표본으로 넓혔다:
# safe 25, grey 10, distress 10, critical 5 (unknown/stale 제외, 나머지는 safe 추가).
# distress/critical은 차단 기록용 표본이라 주문되지 않는다. 유동성을 고려해
# 이름이 알려진 종목 위주로 골랐고, 금융지주는 계정 구조가 달라 제외했다.
# 매일 같은 목록으로 판단해야 운영 기록이 비교 가능해진다. 목록을 바꾸면
# 바꾼 날짜와 기준 스냅샷을 이 주석과 README에 남길 것.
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

DEFAULT_CAPITAL = 10_000_000       # 모의투자 원금(원)
DEFAULT_MAX_PER_STOCK = 2_000_000  # 종목당 최대 주문 금액(원, 원금의 20%)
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
    """잔고(kt00018)에서 보유 종목코드 집합. 실패하면 경고만 하고 빈 집합."""
    try:
        return client.holdings()
    except Exception as e:  # 잔고 조회 실패가 운영 기록을 막으면 안 된다
        print(f"경고: 잔고 조회 실패, 보유 종목 없이 진행: {e}", file=sys.stderr)
        return set()


def _price(client, code: str) -> int:
    info = client.stock_info(code)
    return abs(int(str(info.get("cur_prc", "0")).replace(",", "") or 0))


def load_position_history(log_dir: str | None, run_date: str):
    """과거 로그에서 매수일과 재진입 금지 종목을 읽는다.

    매수일: ordered=True인 매수 기록의 가장 이른 날짜. severity 3
    의무 매도는 매수일 이후 발생 공시만 사유가 되므로 필요하다.
    재진입 금지: severity 3 매도 기록의 reentry_ban_until(옛 기록은
    매도일+90일로 간주)이 run_date 이후인 종목.
    """
    purchase_dates: dict[str, str] = {}
    reentry_bans: dict[str, str] = {}
    if not log_dir or not os.path.isdir(log_dir):
        return purchase_dates, reentry_bans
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
            if r.get("record_type") != "sell" and r.get("ordered"):
                if code not in purchase_dates or rdate < purchase_dates[code]:
                    purchase_dates[code] = rdate
            if r.get("record_type") == "sell" \
                    and r.get("reason_code") == "sell_severity3" \
                    and (r.get("sold") or r.get("sell_qty")):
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
              shadow_state: dict | None = None) -> list[dict]:
    """하루치 판단을 수행하고 기록 목록을 반환한다. log_dir가 있으면 JSONL에 추가.

    순서: 보유 종목 매도 판단 -> 후보 매수 판단. 매도 기록은
    record_type="sell", 매수 판단 기록은 record_type="decision"이다.
    scores/client/disclosure_warnings/holdings를 주입하면 네트워크 없이
    테스트할 수 있다. 실제 실행에서는 잔고(kt00018)로 보유 종목을
    조회해 매도 판단을 먼저 하고, 같은 날 판 종목은 매수에서 제외한다.
    execute=True일 때만 client로 실제 모의 주문(매도 후 매수)을 넣는다.
    plan_only=True면 매수는 주문하지 않고 실행 계획 파일만 남긴다
    (매도는 execute 여부에 따라 아침에 실행). 계획 항목 기록에는
    planned_amount_krw/tranche가 붙고 order_status="planned"가 된다.
    LLM 경고 파일(log_dir/llm_warnings.json, 또는 llm_warnings_path)이
    있으면 규칙 경고 위에 적용한다. 내릴 수 없고 접수번호 인용 시에만
    최대 +1단계다. 파일이 없으면 규칙 경고만 쓴다.
    shadow=True(기본)면 같은 통과 종목/경고/단기 판정으로 그림자
    포트폴리오 2종을 가상 리밸런싱해 record_type="shadow" 기록을
    뒤에 붙인다. 실제 주문은 나가지 않는다. 가격은 shadow_prices
    주입 > 단기 층 전일 종가 > 실제 실행 시 현재가 조회 순으로 채우고,
    가격 없는 종목은 가상 거래에서 빠진다.
    """
    candidates = candidates or [c for c, _n, _b in UNIVERSE]
    run_date = run_date or date.today().isoformat()
    run_at = datetime.now().astimezone().isoformat(timespec="seconds")
    held_codes = set(held_codes or set())
    real_run = scores is None
    # LLM 경고 파일: 명시 경로가 없으면 log_dir 아래 파일을 본다.
    # 파일이 없으면 load 쪽에서 빈 dict가 돼 규칙 경고만 쓴다.
    if llm_warnings_path is None and log_dir:
        llm_warnings_path = os.path.join(log_dir, "llm_warnings.json")

    if execute:
        if client is None:
            raise RuntimeError("--execute에는 키움 클라이언트가 필요합니다.")
        if not getattr(client, "mock", False):
            raise RuntimeError("실계좌 주문은 비활성화되어 있습니다(모의투자만 허용).")

    # 보유 종목: 실제 실행이면 잔고에서 조회. 실패하면 매도 없이 진행
    # (fail-safe: 잔고를 모르면 팔지 않는다).
    if holdings is None and real_run and client is not None:
        try:
            holdings = client.holdings_detail()
        except Exception as e:
            print(f"경고: 잔고 조회 실패, 매도 판단 없이 진행: {e}",
                  file=sys.stderr)
            holdings = []
    holdings = holdings or []
    held_codes |= {h["stock_code"] for h in holdings}
    if purchase_dates is None or reentry_bans is None:
        hist_purchase, hist_bans = load_position_history(log_dir, run_date)
        purchase_dates = hist_purchase if purchase_dates is None else purchase_dates
        reentry_bans = hist_bans if reentry_bans is None else reentry_bans
    banned_codes = set(reentry_bans or {})
    for h in holdings:
        if not h.get("purchase_date") and purchase_dates.get(h["stock_code"]):
            h["purchase_date"] = purchase_dates[h["stock_code"]]

    if real_run:
        scores = fetch_scores(list(dict.fromkeys(
            candidates + sorted(held_codes))))
    result = decide(candidates, scores)

    # --- 매도 판단 (매수보다 먼저) ---
    sell_records: list[dict] = []
    sell_plans: dict[str, dict] = {}
    sold_today: set[str] = set()
    if holdings:
        held_list = [h["stock_code"] for h in holdings]
        data_errors: dict[str, str] = {}
        if sell_disclosures is None:
            if disclosure_warnings is not None:
                sell_disclosures = (apply_llm_warnings_file(
                    disclosure_warnings, llm_warnings_path,
                    today=date.fromisoformat(run_date))
                    if llm_warnings_path else disclosure_warnings)
            elif real_run:
                try:
                    sell_disclosures = check_disclosures(
                        held_list, llm_warnings_path=llm_warnings_path,
                        today=date.fromisoformat(run_date))
                except Exception as e:  # 공시 조회 실패 시 매도 금지
                    data_errors = {c: f"공시 조회 실패: {e}" for c in held_list}
                    sell_disclosures = {}
            else:
                sell_disclosures = {}
        else:
            if llm_warnings_path:
                sell_disclosures = apply_llm_warnings_file(
                    sell_disclosures, llm_warnings_path,
                    today=date.fromisoformat(run_date))
        if sell_short_terms is None:
            if short_term_results is not None:
                sell_short_terms = short_term_results
            elif real_run and client is not None:
                sell_short_terms = check_short_term(client, held_list)
            else:
                sell_short_terms = {}
        score_by_code = {}
        for code in held_list:
            row = scores.get(code)
            if row is not None:
                score_by_code[code] = {
                    "band": row.get("band"), "z2": row.get("z2"),
                    "impairment_pct": row.get("impairment_pct"),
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
                          for a in allocate(
                              [dict(p, llm_warning=0) for p in normal_pool])}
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
                "sell_status": ("deferred_cap" if plan["deferred_cap"]
                                else "hold" if plan["sell_qty"] <= 0
                                else "dry_run"),
                "sell_error": None,
                "ord_no": None,
            }
            if plan["sell_qty"] > 0:
                sold_today.add(plan["stock_code"])
                if execute:
                    try:
                        resp = client.order(plan["stock_code"],
                                            plan["sell_qty"], price=0,
                                            side="sell", dry_run=False)
                        record["sold"] = str(resp.get("return_code")) == "0"
                        record["sell_status"] = resp.get(
                            "return_msg", "unknown")
                        record["ord_no"] = resp.get("ord_no")
                    except Exception as e:  # 매도 실패 종목만 기록하고 계속
                        record["sell_status"] = "sell_error"
                        record["sell_error"] = str(e)
            sell_records.append(record)

    # 공시 경고 단계: 차단 결정은 규칙 엔진 몫이고, 경고는 비중만 줄인다.
    if disclosure_warnings is None and real_run and result["pass"]:
        missing = [p["stock_code"] for p in result["pass"]
                   if p["stock_code"] not in (sell_disclosures or {})]
        disclosure_warnings = dict(sell_disclosures or {})
        if missing:
            try:
                disclosure_warnings.update(check_disclosures(
                    missing,
                    items={p["stock_code"]: p for p in result["pass"]},
                    llm_warnings_path=llm_warnings_path,
                    today=date.fromisoformat(run_date)))
            except Exception as e:  # 공시 조회 실패가 운영 기록을 막으면 안 된다
                print(f"경고: 공시 확인 실패, 경고 0으로 진행: {e}", file=sys.stderr)
    disclosure_warnings = disclosure_warnings or {}
    if llm_warnings_path and disclosure_warnings:
        # 주입된 경고에도 파일 적용. 이미 적용된 종목은 규칙 단계
        # 기준 +1 상한이라 중복 적용으로 더 오르지 않는다.
        disclosure_warnings = apply_llm_warnings_file(
            disclosure_warnings, llm_warnings_path,
            today=date.fromisoformat(run_date))

    # 단기 층: 통과 종목만 본다. 차단 종목을 되살리지 못한다.
    # 실제 실행에서 일봉을 못 가져오면 DEFER(fail-closed)로 기록한다.
    if short_term_results is None and real_run and result["pass"]:
        codes = [p["stock_code"] for p in result["pass"]
                 if p["stock_code"] not in (sell_short_terms or {})]
        short_term_results = dict(sell_short_terms or {})
        if codes:
            if client is not None:
                short_term_results.update(check_short_term(client, codes))
            else:
                short_term_results.update({
                    c: evaluate(None, error="키움 클라이언트 없음")
                    for c in codes})
    short_term_results = short_term_results or {}

    # 보유 종목과 오늘 판 종목은 비중 배분에서 빼서 중복 매수와
    # 같은 날 재매수를 막고 몫을 재배분한다.
    to_allocate = [p for p in attach_warnings(result["pass"],
                                              disclosure_warnings)
                   if p["stock_code"] not in held_codes
                   and p["stock_code"] not in sold_today
                   and p["stock_code"] not in banned_codes]
    allocated = {a["stock_code"]: a for a in allocate(to_allocate)}

    records: list[dict] = []
    for item in result["block"] + result["pass"]:
        code = item["stock_code"]
        blocked = item["decision"] == "BLOCK"
        held = code in held_codes
        alloc = allocated.get(code, {})
        weight = alloc.get("weight_pct", 0.0)
        amount = min(int(capital * weight / 100), max_per_stock) if weight else 0
        verdict = short_term_results.get(code) if not blocked else None
        base_weight = weight
        if verdict and not held:
            # 단기 층은 줄이거나 미룰 수만 있다. 축소분은 현금 유보.
            weight, amount = apply_short_term(weight, amount, verdict)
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
            "blocked": blocked,
            "decision": item["decision"],
            "reason": item.get("reason", ""),
            "llm_warning": (disclosure_warnings.get(code) or {}).get(
                "warning", 0) if not blocked else None,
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
            "weight_pct": weight,
            "base_weight_pct": base_weight,
            "short_term": verdict,
            "risk_units": alloc.get("risk_units"),
            "budget_used": alloc.get("budget_used"),
            "held": held,
            "reentry_ban_until": (reentry_bans or {}).get(code),
            "sell": sell_plans.get(code),
            "order_amount_krw": amount,
            "order_qty": None,
            "price_error": None,
            "ordered": False,
            "order_status": "blocked" if blocked else
                            ("skip_sold_today" if code in sold_today else
                             ("skip_reentry_ban" if code in banned_codes else
                              ("skip_held" if held else
                              ("deferred" if verdict and verdict["decision"] == "DEFER"
                               else "excluded_short_term" if verdict
                               and verdict["decision"] == "EXCLUDE"
                               else "dry_run")))),
            "ord_no": None,
        }
        if execute and not plan_only and not blocked and not held \
                and code not in sold_today and code not in banned_codes \
                and amount > 0:
            try:
                price = _price(client, code)
            except Exception as e:  # 가격 조회 실패는 이 종목만 건너뛴다
                record["price_error"] = str(e)
                record["order_status"] = "price_error"
                records.append(record)
                continue
            qty = amount // price if price > 0 else 0
            record["order_qty"] = qty
            if qty <= 0:
                record["order_status"] = "skip_amount_below_price"
            else:
                resp = client.order(code, qty, price=0, side="buy", dry_run=False)
                record["ordered"] = str(resp.get("return_code")) == "0"
                record["order_status"] = resp.get("return_msg", "unknown")
                record["ord_no"] = resp.get("ord_no")
        records.append(record)

    # 유니버스 순서대로 정렬해 매일 같은 모양의 로그가 되게 한다.
    # 매도 기록이 매수 판단 기록보다 앞에 온다(실행 순서와 같게).
    order = {c: i for i, c in enumerate(candidates)}
    records.sort(key=lambda r: order.get(r["stock_code"], len(order)))
    records = sell_records + records

    if plan_only:
        if staged_state is None:
            staged_state = load_staged_state(log_dir, run_date)
        plan = build_plan([r for r in records
                           if r.get("record_type") == "decision"],
                          run_date, staged_state=staged_state,
                          created_at=run_at)
        plan_items = {i["stock_code"]: i for i in plan["items"]}
        for r in records:
            item = plan_items.get(r["stock_code"]) \
                if r.get("record_type") == "decision" else None
            r["planned_amount_krw"] = item["planned_amount_krw"] if item else None
            r["tranche"] = item["tranche"] if item else None
            if item:
                r["order_status"] = "planned"
        if log_dir:
            save_plan(log_dir, plan)

    if shadow:
        # 그림자 포트폴리오: 본체 보유/오늘 매도와 무관한 독립 실험이라
        # 통과 종목 전체(재진입 금지 제외)를 같은 경고/단기 판정으로 굴린다.
        # 실제 주문은 나가지 않고, 실패해도 본체 판단 기록은 남긴다.
        try:
            shadow_pool = [p for p in attach_warnings(result["pass"],
                                                      disclosure_warnings)
                           if p["stock_code"] not in banned_codes]
            state = shadow_state if shadow_state is not None \
                else load_shadow_state(log_dir, capital)
            prices = dict(shadow_prices or {})
            for code, verdict in short_term_results.items():
                last_close = ((verdict or {}).get("indicators") or {}).get(
                    "last_close")
                if last_close and code not in prices:
                    prices[code] = last_close
            if real_run and client is not None:
                for code in shadow_needed_codes(state, shadow_pool):
                    if code in prices:
                        continue
                    try:
                        prices[code] = _price(client, code)
                    except Exception as e:  # 가격 없는 종목만 가상 거래 제외
                        print(f"경고: 그림자 가격 조회 실패 {code}: {e}",
                              file=sys.stderr)
            records = records + run_shadow(
                shadow_pool, short_term_results=short_term_results,
                prices=prices, run_date=run_date, run_at=run_at,
                capital=capital, log_dir=log_dir, state=state,
                banned_codes=banned_codes)
        except Exception as e:  # 그림자 실패가 운영 기록을 막으면 안 된다
            print(f"경고: 그림자 포트폴리오 실패: {e}", file=sys.stderr)
            records = records + [{
                "record_type": "shadow", "date": run_date, "run_at": run_at,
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
    ap.add_argument("codes", nargs="*", help="후보 종목코드(기본: 유니버스 50개)")
    ap.add_argument("--execute", action="store_true",
                    help="실제 모의 주문 전송(기본 dry-run)")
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
                    help="그림자 포트폴리오 2종 기록을 끈다(기본 켜짐)")
    args = ap.parse_args()

    load_env()
    client = None
    holdings: list[dict] = []
    if args.execute or args.skip_held or os.environ.get("KIWOOM_APP_KEY"):
        from kiwoom_client import KiwoomClient
        try:
            client = KiwoomClient()
        except RuntimeError as e:
            if args.execute or args.skip_held:
                raise
            print(f"경고: {e} 단기 층은 연기 판정으로 기록됩니다.",
                  file=sys.stderr)
    if client is not None:
        # 보유 종목 매도 판단이 매수보다 먼저다. 잔고 조회 실패 시
        # 매도 없이 진행한다(fail-safe).
        try:
            holdings = client.holdings_detail()
        except Exception as e:
            print(f"경고: 잔고 조회 실패, 매도 판단 없이 진행: {e}",
                  file=sys.stderr)

    records = run_daily(candidates=args.codes or None, holdings=holdings,
                        execute=args.execute, client=client,
                        capital=args.capital, max_per_stock=args.max_per_stock,
                        log_dir=args.log_dir, run_date=args.date,
                        plan_only=args.plan_only,
                        shadow=not args.no_shadow)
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
    for r in sells:
        print(f"  [매도] {r['stock_code']} {r['corp_name'] or ''} "
              f"{r['decision']} {r['sell_qty']}/{r['held_qty']}주 "
              f"{r['sell_status']} - {r['reason']}")
    for r in decisions:
        warn = f" 경고{r['llm_warning']}" if r.get("llm_warning") else ""
        print(f"  {r['stock_code']} {r['corp_name'] or ''} {r['decision']} "
              f"비중 {r['weight_pct']}%{warn} {r['order_status']} - {r['reason']}"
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
