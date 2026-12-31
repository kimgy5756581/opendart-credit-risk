"""운영 기록 요약을 대시보드용 JSON으로 내보낸다.

agent/logs/decisions-*.jsonl을 집계해 docs/ops_summary.json에 쓴다.
대시보드(docs/index.html)가 이 파일을 읽어 운영 기록과 그림자
포트폴리오만 표시한다. 보유 종목/수익률/오늘의 한줄평/오늘의
계획은 공개하지 않고 logs/portfolio_private.json에만 쓴다(git 제외).

- 보유/수익률: 내보내는 시점에 키움 모의 계좌 잔고(kt00018)를
  조회한다. 조회가 실패하면 이전 portfolio_private.json의 마지막
  값을 그대로 유지하고 holdings_stale=True로 표시한다.
- 오늘의 계획: logs/plan-YYYYMMDD.json 중 가장 최근 파일.
- 오늘의 한줄평: logs/daily_comment.json ({"date":..., "comment":...}
  또는 {"text":...}). 없으면 빈칸(None).
"""
from __future__ import annotations

import argparse
import glob
import json
import os
from datetime import datetime

from config import CAPITAL_KRW
from summary import LOG_DIR, load_logs, public_summary, summarize

DEFAULT_OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "..", "docs", "ops_summary.json")


def _load_env() -> None:
    """프로젝트 루트 .env를 읽고 키움 모의 키 이름을 잇는다."""
    here = os.path.dirname(os.path.abspath(__file__))
    for path in (os.path.join(here, "..", ".env"),
                 os.path.join(here, ".env")):
        try:
            with open(path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        k, v = line.split("=", 1)
                        os.environ.setdefault(k.strip(), v.strip())
        except OSError:
            continue
    if not os.environ.get("KIWOOM_APP_KEY") \
            and os.environ.get("KIWOOM_MOCK_APP_KEY"):
        os.environ["KIWOOM_APP_KEY"] = os.environ["KIWOOM_MOCK_APP_KEY"]
    if not os.environ.get("KIWOOM_SECRET_KEY") \
            and os.environ.get("KIWOOM_MOCK_SECRET_KEY"):
        os.environ["KIWOOM_SECRET_KEY"] = \
            os.environ["KIWOOM_MOCK_SECRET_KEY"]
    os.environ.setdefault("KIWOOM_MOCK", "1")


def fetch_holdings(client=None) -> dict:
    """키움 모의 계좌 보유 종목과 수익률. 실패하면 예외를 던진다."""
    if client is None:
        _load_env()
        from kiwoom_client import KiwoomClient
        client = KiwoomClient()
        if not client.mock:
            raise RuntimeError("실계좌 조회는 하지 않습니다(모의투자만).")
    rows = client.holdings_detail()
    holdings = []
    total_eval = 0
    total_purchase = 0
    for r in rows:
        qty = int(r.get("qty") or 0)
        purchase_price = int(r.get("purchase_price") or 0)
        eval_amount = int(r.get("eval_amount") or 0)
        purchase_amount = qty * purchase_price
        total_eval += eval_amount
        total_purchase += purchase_amount
        holdings.append({
            "stock_code": r.get("stock_code"),
            "corp_name": r.get("corp_name"),
            "qty": qty,
            "purchase_price": purchase_price,
            "purchase_amount_krw": purchase_amount,
            "eval_amount_krw": eval_amount,
            "profit_krw": eval_amount - purchase_amount,
            "profit_rate_pct": r.get("profit_rate_pct"),
        })
    holdings.sort(key=lambda h: -h["eval_amount_krw"])
    profit = total_eval - total_purchase
    # 예수금·원금도 실제 조회값으로 싣는다. 보유가 있을 때 빠져
    # 있으면 총 평가액이 보유 평가액으로 잘못 표시된다
    # (2026-12-30 포트폴리오 사고). cash_krw는 결제 기준인
    # D+2 추정예수금, deposit_krw는 결제 전 예수금이라 다르다.
    cash = {}
    if hasattr(client, "cash_detail"):
        try:
            cash = client.cash_detail() or {}
        except Exception:
            cash = {}
    d2 = cash.get("d2_deposit_krw")
    return {
        "holdings": holdings,
        "holdings_count": len(holdings),
        "principal_krw": CAPITAL_KRW,
        "deposit_krw": cash.get("deposit_krw"),
        "d2_deposit_krw": d2,
        "cash_krw": d2 if d2 is not None else cash.get("deposit_krw"),
        "orderable_krw": cash.get("orderable_krw"),
        "no_receivable_orderable_krw":
            cash.get("no_receivable_orderable_krw"),
        "cash_receivable_krw": cash.get("cash_receivable_krw"),
        "total_eval_krw": total_eval,
        "total_purchase_krw": total_purchase,
        "total_profit_krw": profit,
        "total_return_pct": round(100 * profit / total_purchase, 2)
        if total_purchase else None,
        "holdings_updated_at": datetime.now().astimezone()
        .isoformat(timespec="seconds"),
        "holdings_stale": False,
    }


def _previous_holdings(private_path: str) -> dict:
    """이전 portfolio_private.json의 보유 값(조회 실패 시 마지막 값 유지)."""
    try:
        with open(private_path, encoding="utf-8") as f:
            prev = json.load(f)
    except (OSError, ValueError):
        prev = {}
    keys = ("holdings", "holdings_count", "principal_krw",
            "deposit_krw", "d2_deposit_krw", "cash_krw",
            "orderable_krw", "no_receivable_orderable_krw",
            "cash_receivable_krw", "total_eval_krw",
            "total_purchase_krw", "total_profit_krw",
            "total_return_pct", "holdings_updated_at")
    kept = {k: prev.get(k) for k in keys}
    if kept["holdings"] is None:
        kept["holdings"] = []
        kept["holdings_count"] = 0
    kept["holdings_stale"] = True
    return kept


def load_today_plan(log_dir: str) -> dict | None:
    """가장 최근 실행 계획 파일의 표시용 요약. 없으면 None."""
    paths = sorted(glob.glob(os.path.join(log_dir, "plan-*.json")))
    for path in reversed(paths):
        try:
            with open(path, encoding="utf-8") as f:
                plan = json.load(f)
        except (OSError, ValueError):
            continue
        items = [{
            "stock_code": i.get("stock_code"),
            "corp_name": i.get("corp_name"),
            "band": i.get("band"),
            "weight_pct": i.get("weight_pct"),
            "planned_amount_krw": i.get("planned_amount_krw"),
            "target_amount_krw": i.get("target_amount_krw"),
            "tranche": i.get("tranche"),
            "status": i.get("status"),
        } for i in plan.get("items") or []]
        return {
            "plan_date": plan.get("plan_date"),
            "created_at": plan.get("created_at"),
            "window": plan.get("window"),
            "items": items,
            "cancelled_staged": plan.get("cancelled_staged") or [],
        }
    return None


def load_shadow_plans(log_dir: str) -> dict:
    """유형별 가장 최근 그림자 계획. 본체 계획과 따로 관리한다."""
    plans: dict = {}
    for path in sorted(glob.glob(
            os.path.join(log_dir, "shadow-plan-*.json"))):
        try:
            with open(path, encoding="utf-8") as f:
                plan = json.load(f)
        except (OSError, ValueError):
            continue
        profile = plan.get("profile")
        if profile:
            plans[profile] = plan  # 파일명 날짜순이라 마지막이 최신
    return plans


def load_daily_comment(log_dir: str) -> dict | None:
    """logs/daily_comment.json의 한줄평. 없으면 None(빈칸)."""
    path = os.path.join(log_dir, "daily_comment.json")
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return None
    if isinstance(raw, str):
        return {"date": None, "comment": raw}
    if isinstance(raw, dict):
        comment = raw.get("comment") or raw.get("text") or ""
        if comment:
            return {"date": raw.get("date"), "comment": comment}
    return None


def export(log_dir: str = LOG_DIR, out_path: str = DEFAULT_OUT,
           client=None, fetch: bool = True) -> dict:
    summary = summarize(load_logs(log_dir))
    private_path = os.path.join(log_dir, "portfolio_private.json")
    if fetch:
        try:
            holdings = fetch_holdings(client)
        except Exception:
            holdings = _previous_holdings(private_path)
    else:
        holdings = _previous_holdings(private_path)
    generated_at = datetime.now().astimezone().isoformat(timespec="seconds")
    # 공개 파일: 허용 목록(public_summary)만. 보유/수익률/한줄평/
    # 계획과 매도·차단 종목 실명, 그림자 선택 종목·계획 파일·
    # 계획 금액·cost는 제외한다. summarize 전체를 펼치면 새 키가
    # 자동으로 공개되므로 펼치지 않는다.
    payload = {**public_summary(summary),
               "generated_at": generated_at}
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
        f.write("\n")
    # 비공개 파일: git에 올리지 않는다(.gitignore의 agent/logs/).
    private = {
        **holdings,
        "today_plan": load_today_plan(log_dir),
        "shadow_plans": load_shadow_plans(log_dir),
        "daily_comment": load_daily_comment(log_dir),
        "generated_at": generated_at,
    }
    os.makedirs(log_dir, exist_ok=True)
    with open(private_path, "w", encoding="utf-8") as f:
        json.dump(private, f, ensure_ascii=False, indent=2)
        f.write("\n")
    return {**payload, **private}


def main() -> None:
    ap = argparse.ArgumentParser(description="운영 기록 요약 JSON 내보내기")
    ap.add_argument("--log-dir", default=LOG_DIR)
    ap.add_argument("--out", default=DEFAULT_OUT)
    ap.add_argument("--no-fetch", action="store_true",
                    help="키움 잔고 조회를 건너뛰고 마지막 값 유지")
    args = ap.parse_args()
    payload = export(args.log_dir, args.out, fetch=not args.no_fetch)
    print(f"{args.out}: 운영 {payload['operating_days']}일, "
          f"판단 {payload['total_decisions']}건, "
          f"차단 {payload['blocked_count']}건, "
          f"연기 {payload['deferred_count']}건, "
          f"주문 {payload['order_count']}건, "
          f"보유 {payload['holdings_count']}종목"
          f"{' (조회 실패, 마지막 값)' if payload['holdings_stale'] else ''}")


if __name__ == "__main__":
    main()
