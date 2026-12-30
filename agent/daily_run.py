"""매일 운영 기록: 후보 유니버스 판단 -> 비중 배분 -> 모의 주문 계획 -> JSONL 로그.

기획서 증거용이다. 매일 한 번 실행하면 agent/logs/decisions-YYYYMMDD.jsonl에
종목별 판단(구간, Z″, 자본잠식률, 차단 여부와 이유, 비중, 주문 여부)이 쌓인다.
규칙을 매일 고치지 않는다. 기록만 쌓고, summary.py로 운영 일수와 차단
비율을 집계해 기획서에 인용한다.

기본은 dry-run이라 주문을 전송하지 않는다. --execute를 줄 때만 모의
주문을 실제로 넣으며, 종목당 최대 금액(--max-per-stock)을 넘지 않는다.
실계좌 주문은 kiwoom_client가 코드에서 막는다.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import date, datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from disclosure_check import attach_warnings, check_disclosures  # noqa: E402
from guardrail import decide, fetch_scores  # noqa: E402
from risk_budget import allocate  # noqa: E402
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


def run_daily(candidates: list[str] | None = None,
              scores: dict | None = None,
              held_codes: set[str] | None = None,
              execute: bool = False,
              client=None,
              capital: int = DEFAULT_CAPITAL,
              max_per_stock: int = DEFAULT_MAX_PER_STOCK,
              log_dir: str | None = LOG_DIR,
              run_date: str | None = None,
              disclosure_warnings: dict | None = None,
              short_term_results: dict | None = None) -> list[dict]:
    """하루치 판단을 수행하고 기록 목록을 반환한다. log_dir가 있으면 JSONL에 추가.

    scores/client/disclosure_warnings를 주입하면 네트워크 없이 테스트할 수 있다.
    disclosure_warnings가 없고 scores도 주입되지 않은 실제 실행에서는
    통과 종목의 최근 공시를 조회해 경고 단계를 비중 배분에 반영한다.
    execute=True일 때만 client로 실제 모의 주문을 넣는다.
    """
    candidates = candidates or [c for c, _n, _b in UNIVERSE]
    run_date = run_date or date.today().isoformat()
    run_at = datetime.now().astimezone().isoformat(timespec="seconds")
    held_codes = held_codes or set()

    real_run = scores is None
    if real_run:
        scores = fetch_scores(candidates)
    result = decide(candidates, scores)

    # 공시 경고 단계: 차단 결정은 규칙 엔진 몫이고, 경고는 비중만 줄인다.
    if disclosure_warnings is None and real_run and result["pass"]:
        try:
            disclosure_warnings = check_disclosures(
                [p["stock_code"] for p in result["pass"]],
                items={p["stock_code"]: p for p in result["pass"]})
        except Exception as e:  # 공시 조회 실패가 운영 기록을 막으면 안 된다
            print(f"경고: 공시 확인 실패, 경고 0으로 진행: {e}", file=sys.stderr)
            disclosure_warnings = {}
    disclosure_warnings = disclosure_warnings or {}

    # 단기 층: 통과 종목만 본다. 차단 종목을 되살리지 못한다.
    # 실제 실행에서 일봉을 못 가져오면 DEFER(fail-closed)로 기록한다.
    if short_term_results is None and real_run and result["pass"]:
        codes = [p["stock_code"] for p in result["pass"]]
        if client is not None:
            short_term_results = check_short_term(client, codes)
        else:
            short_term_results = {
                c: evaluate(None, error="키움 클라이언트 없음") for c in codes}
    short_term_results = short_term_results or {}

    # 보유 종목은 비중 배분에서 빼서 중복 매수를 막고 몫을 재배분한다.
    to_allocate = [p for p in attach_warnings(result["pass"],
                                              disclosure_warnings)
                   if p["stock_code"] not in held_codes]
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
            "weight_pct": weight,
            "base_weight_pct": base_weight,
            "short_term": verdict,
            "risk_units": alloc.get("risk_units"),
            "budget_used": alloc.get("budget_used"),
            "held": held,
            "order_amount_krw": amount,
            "order_qty": None,
            "price_error": None,
            "ordered": False,
            "order_status": "blocked" if blocked else
                            ("skip_held" if held else
                             ("deferred" if verdict and verdict["decision"] == "DEFER"
                              else "excluded_short_term" if verdict
                              and verdict["decision"] == "EXCLUDE"
                              else "dry_run")),
            "ord_no": None,
        }
        if execute and not blocked and not held and amount > 0:
            if client is None:
                raise RuntimeError("--execute에는 키움 클라이언트가 필요합니다.")
            if not getattr(client, "mock", False):
                raise RuntimeError("실계좌 주문은 비활성화되어 있습니다(모의투자만 허용).")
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
    order = {c: i for i, c in enumerate(candidates)}
    records.sort(key=lambda r: order.get(r["stock_code"], len(order)))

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
                    help="잔고 조회로 보유 종목 중복 매수 방지")
    ap.add_argument("--capital", type=int, default=DEFAULT_CAPITAL)
    ap.add_argument("--max-per-stock", type=int, default=DEFAULT_MAX_PER_STOCK)
    ap.add_argument("--log-dir", default=LOG_DIR)
    ap.add_argument("--date", default=None, help="기록 날짜 YYYY-MM-DD(기본 오늘)")
    args = ap.parse_args()

    load_env()
    client = None
    held: set[str] = set()
    if args.execute or args.skip_held or os.environ.get("KIWOOM_APP_KEY"):
        from kiwoom_client import KiwoomClient
        try:
            client = KiwoomClient()
        except RuntimeError as e:
            if args.execute or args.skip_held:
                raise
            print(f"경고: {e} 단기 층은 연기 판정으로 기록됩니다.",
                  file=sys.stderr)
    if args.skip_held:
        held = fetch_held_codes(client)

    records = run_daily(candidates=args.codes or None, held_codes=held,
                        execute=args.execute, client=client,
                        capital=args.capital, max_per_stock=args.max_per_stock,
                        log_dir=args.log_dir, run_date=args.date)
    blocked = [r for r in records if r["blocked"]]
    deferred = [r for r in records if r["order_status"] == "deferred"]
    ordered = [r for r in records if r["ordered"]]
    print(f"{records[0]['date']} 판단 {len(records)}건, "
          f"차단 {len(blocked)}건, 연기 {len(deferred)}건, 주문 {len(ordered)}건"
          f"{'' if args.execute else ' (dry-run)'}")
    for r in records:
        warn = f" 경고{r['llm_warning']}" if r.get("llm_warning") else ""
        print(f"  {r['stock_code']} {r['corp_name'] or ''} {r['decision']} "
              f"비중 {r['weight_pct']}%{warn} {r['order_status']} - {r['reason']}"
              + (f" / {r['disclosure_reason']}" if r.get("disclosure_reason")
                 and r.get("llm_warning") else ""))


if __name__ == "__main__":
    main()
