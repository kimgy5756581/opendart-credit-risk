"""운영 기록 요약을 대시보드용 JSON으로 내보낸다.

agent/logs/decisions-*.jsonl을 집계해 docs/ops_summary.json에 쓴다.
대시보드(docs/index.html)가 이 파일을 읽어 운영 기록과 그림자
포트폴리오만 표시한다. 보유 종목/수익률/오늘의 한줄평/오늘의
계획은 공개하지 않고 logs/portfolio_private.json에만 쓴다(git 제외).

경계 규칙:
- 공개본은 허용 목록만 쓰고, 로그 입력이 불완전하면 부분 집계를
  정상 수치로 덮지 않고 마지막 정상본 본문을 유지한 채
  summary_status="held"와 사유 코드만 붙인다.
- 공개·비공개 모두 같은 폴더 임시파일+fsync+os.replace로 원자
  교체하고 allow_nan=False를 최종 가드로 둔다. 비유한값은 먼저
  None으로 정규화해 섹션 오류로 기록한다.
- 비공개 섹션(보유/계획/그림자 계획/한줄평)은 서로 격리한다.
  한 섹션이 깨져도 나머지와 공개본 갱신은 계속된다.
- 보유 조회 실패 시 이전 값은 holdings_stale, 이전 값 자체를
  읽을 수 없으면 holdings_unknown으로 구분한다. 현금 조회 실패는
  cash_stale로 따로 표시하고 D+2 예수금을 예수금으로 대체하지
  않는다.
"""
from __future__ import annotations

import argparse
import glob
import json
import math
import os
import re
import tempfile
from datetime import date, datetime
from decimal import Decimal

from config import CAPITAL_KRW
from summary import (LOG_DIR, load_logs_with_diagnostics,
                     public_summary, summarize)

DEFAULT_OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "..", "docs", "ops_summary.json")
_CODE_RE = re.compile(r"^[0-9]{6}\Z")
_PLAN_RE = re.compile(r"^plan-([0-9]{8})\.json\Z")
_SHADOW_PLAN_RE = re.compile(
    r"^shadow-plan-(?:v2-.+-)?([0-9]{8})\.json\Z")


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


def _finite(value):
    if type(value) is bool:
        return None
    if isinstance(value, Decimal):
        value = float(value)
    if isinstance(value, (int, float)) and math.isfinite(value):
        return value
    return None


def _nonneg_int(value):
    value = _finite(value)
    if value is None or int(value) != value or value < 0:
        return None
    return int(value)


def _normalize(value, errors: list, path: str = ""):
    """JSON에 쓸 수 없는 값을 None으로 바꾸고 사유를 남긴다."""
    if isinstance(value, dict):
        return {str(k): _normalize(v, errors, f"{path}.{k}")
                for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_normalize(v, errors, f"{path}[]") for v in value]
    if isinstance(value, Decimal):
        value = float(value)
    if isinstance(value, float) and not math.isfinite(value):
        errors.append(f"{path or 'value'}: non_finite")
        return None
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    errors.append(f"{path or 'value'}: unsupported_type")
    return None


def _atomic_write_json(path: str, payload: dict) -> list:
    """정규화 후 원자 교체. 정규화 사유 목록을 돌려준다."""
    errors: list = []
    clean = _normalize(payload, errors)
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", suffix=".json",
                               dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(clean, f, ensure_ascii=False, indent=2,
                      allow_nan=False)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return errors


def _validate_holding_row(row) -> dict | None:
    if not isinstance(row, dict):
        return None
    code = row.get("stock_code")
    qty = _nonneg_int(row.get("qty"))
    purchase_price = _nonneg_int(row.get("purchase_price"))
    eval_amount = _nonneg_int(row.get("eval_amount_krw",
                                     row.get("eval_amount")))
    if not isinstance(code, str) or not _CODE_RE.match(code) \
            or qty is None or purchase_price is None \
            or eval_amount is None:
        return None
    purchase_amount = qty * purchase_price
    return {
        "stock_code": code,
        "corp_name": row.get("corp_name")
        if isinstance(row.get("corp_name"), str) else "",
        "qty": qty,
        "purchase_price": purchase_price,
        "purchase_amount_krw": purchase_amount,
        "eval_amount_krw": eval_amount,
        "profit_krw": eval_amount - purchase_amount,
        "profit_rate_pct": _finite(row.get("profit_rate_pct")),
    }


def _holdings_totals(holdings: list) -> dict:
    total_eval = sum(h["eval_amount_krw"] for h in holdings)
    total_purchase = sum(h["purchase_amount_krw"] for h in holdings)
    profit = total_eval - total_purchase
    return {
        "holdings": holdings,
        "holdings_count": len(holdings),
        "total_eval_krw": total_eval,
        "total_purchase_krw": total_purchase,
        "total_profit_krw": profit,
        "total_return_pct": round(100 * profit / total_purchase, 2)
        if total_purchase else None,
    }


def fetch_holdings(client=None) -> dict:
    """키움 모의 계좌 보유 종목과 수익률. 실패하면 예외를 던진다."""
    if client is None:
        _load_env()
        from kiwoom_client import KiwoomClient
        client = KiwoomClient()
    if getattr(client, "mock", None) is not True:
        raise RuntimeError("실계좌 조회는 하지 않습니다(모의투자만).")
    rows = client.holdings_detail()
    if not isinstance(rows, list):
        raise ValueError("보유 조회 반환이 list가 아닙니다.")
    holdings = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("보유 행이 dict가 아닙니다.")
        normalized = _validate_holding_row({
            **row,
            "eval_amount_krw": row.get("eval_amount"),
        })
        if normalized is None:
            raise ValueError("보유 행 검증 실패")
        holdings.append(normalized)
    codes = [h["stock_code"] for h in holdings]
    if len(codes) != len(set(codes)):
        raise ValueError("보유 종목 중복")
    holdings.sort(key=lambda h: -h["eval_amount_krw"])
    # 예수금·원금도 실제 조회값으로 싣는다. 보유가 있을 때 빠져
    # 있으면 총 평가액이 보유 평가액으로 잘못 표시된다
    # (2026-12-30 포트폴리오 사고). cash_krw는 결제 기준인
    # D+2 추정예수금만 뜻하고, 없으면 예수금으로 대체하지 않는다.
    cash = None
    cash_error = None
    if hasattr(client, "cash_detail"):
        try:
            cash = client.cash_detail()
            if not isinstance(cash, dict):
                cash_error = "cash_detail 반환이 dict가 아님"
                cash = None
        except Exception as e:  # 현금 실패는 보유와 분리해 표시
            cash_error = f"{type(e).__name__}: {e}"
    else:
        cash_error = "cash_detail 없음"
    cash = cash or {}
    if cash_error is None and (
            _finite(cash.get("d2_deposit_krw")) is None
            or _finite(cash.get("deposit_krw")) is None):
        cash_error = "현금 필수 금액 누락/비유한"
    result = {
        **_holdings_totals(holdings),
        "principal_krw": CAPITAL_KRW,
        "deposit_krw": _finite(cash.get("deposit_krw")),
        "d2_deposit_krw": _finite(cash.get("d2_deposit_krw")),
        "cash_krw": _finite(cash.get("d2_deposit_krw")),
        "orderable_krw": _finite(cash.get("orderable_krw")),
        "no_receivable_orderable_krw":
            _finite(cash.get("no_receivable_orderable_krw")),
        "cash_receivable_krw": _finite(cash.get("cash_receivable_krw")),
        "holdings_updated_at": datetime.now().astimezone()
        .isoformat(timespec="seconds"),
        "holdings_stale": False,
        "holdings_unknown": False,
        "cash_stale": cash_error is not None,
        "cash_error": cash_error,
    }
    return result


def _previous_holdings(private_path: str) -> dict:
    """이전 보유 값. 읽을 수 없으면 0건이 아니라 모름으로 표시."""
    base = {
        "holdings": [], "holdings_count": None,
        "principal_krw": CAPITAL_KRW,
        "deposit_krw": None, "d2_deposit_krw": None,
        "cash_krw": None, "orderable_krw": None,
        "no_receivable_orderable_krw": None,
        "cash_receivable_krw": None,
        "total_eval_krw": None, "total_purchase_krw": None,
        "total_profit_krw": None, "total_return_pct": None,
        "holdings_updated_at": None,
        "holdings_stale": True, "holdings_unknown": True,
        "cash_stale": True, "cash_error": "이전 보유값 없음",
    }
    try:
        with open(private_path, encoding="utf-8") as f:
            prev = json.load(f)
    except (OSError, ValueError):
        return base
    if not isinstance(prev, dict) \
            or prev.get("holdings_unknown") is True \
            or not isinstance(prev.get("holdings"), list):
        return base
    holdings = []
    for row in prev["holdings"]:
        normalized = _validate_holding_row(row)
        if normalized is None:
            return base
        holdings.append(normalized)
    codes = [h["stock_code"] for h in holdings]
    if len(codes) != len(set(codes)):
        return base
    result = {
        **base,
        **_holdings_totals(holdings),
        "principal_krw": _finite(prev.get("principal_krw"))
        or CAPITAL_KRW,
        "deposit_krw": _finite(prev.get("deposit_krw")),
        "d2_deposit_krw": _finite(prev.get("d2_deposit_krw")),
        "cash_krw": _finite(prev.get("d2_deposit_krw")),
        "orderable_krw": _finite(prev.get("orderable_krw")),
        "no_receivable_orderable_krw":
            _finite(prev.get("no_receivable_orderable_krw")),
        "cash_receivable_krw": _finite(prev.get("cash_receivable_krw")),
        "holdings_updated_at": prev.get("holdings_updated_at")
        if isinstance(prev.get("holdings_updated_at"), str) else None,
        "holdings_stale": True,
        "holdings_unknown": False,
        "cash_stale": True,
        "cash_error": "이전 현금값(조회 실패 시 유지)",
    }
    return result


def _dated_paths(log_dir: str, pattern: str, regex) -> list:
    out = []
    for path in glob.glob(os.path.join(log_dir, pattern)):
        match = regex.match(os.path.basename(path))
        if not match:
            continue
        try:
            day = datetime.strptime(match.group(1), "%Y%m%d").date()
        except ValueError:
            continue
        out.append((day, path))
    return sorted(out)


def load_today_plan_with_status(log_dir: str):
    """가장 최근 유효 계획과 섹션 오류. 깨진 최신 파일은 건너뛴다."""
    errors = []
    for day, path in reversed(_dated_paths(log_dir, "plan-*.json",
                                           _PLAN_RE)):
        try:
            with open(path, encoding="utf-8") as f:
                plan = json.load(f)
        except (OSError, ValueError) as e:
            errors.append(f"{os.path.basename(path)}: "
                          f"{type(e).__name__}")
            continue
        if not isinstance(plan, dict) \
                or not isinstance(plan.get("items"), list):
            errors.append(f"{os.path.basename(path)}: 구조 오류")
            continue
        items = []
        bad = 0
        for item in plan["items"]:
            if not isinstance(item, dict):
                bad += 1
                continue
            code = item.get("stock_code")
            if not isinstance(code, str) or not _CODE_RE.match(code):
                bad += 1
            items.append({
                "stock_code": code
                if isinstance(code, str) else None,
                "corp_name": item.get("corp_name")
                if isinstance(item.get("corp_name"), str) else None,
                "band": item.get("band")
                if isinstance(item.get("band"), str) else None,
                "weight_pct": _finite(item.get("weight_pct")),
                "planned_amount_krw":
                    _finite(item.get("planned_amount_krw")),
                "target_amount_krw":
                    _finite(item.get("target_amount_krw")),
                "tranche": item.get("tranche")
                if type(item.get("tranche")) is int else None,
                "status": item.get("status")
                if isinstance(item.get("status"), str) else None,
            })
        if bad:
            errors.append(
                f"{os.path.basename(path)}: 항목/종목코드 오류 {bad}건")
        cancelled = plan.get("cancelled_staged")
        return {
            "plan_date": plan.get("plan_date")
            if isinstance(plan.get("plan_date"), str)
            else day.isoformat(),
            "plan_file_date": day.isoformat(),
            "created_at": plan.get("created_at")
            if isinstance(plan.get("created_at"), str) else None,
            "window": plan.get("window")
            if isinstance(plan.get("window"), str) else None,
            "items": items,
            "cancelled_staged": cancelled
            if isinstance(cancelled, list) else [],
        }, errors
    return None, errors


def load_today_plan(log_dir: str) -> dict | None:
    return load_today_plan_with_status(log_dir)[0]


def load_shadow_plans_with_status(log_dir: str):
    """유형별 가장 최근 그림자 계획. 깨진 파일은 격리한다."""
    plans: dict = {}
    errors = []
    for _day, path in _dated_paths(log_dir, "shadow-plan-*.json",
                                   _SHADOW_PLAN_RE):
        try:
            with open(path, encoding="utf-8") as f:
                plan = json.load(f)
        except (OSError, ValueError) as e:
            errors.append(f"{os.path.basename(path)}: "
                          f"{type(e).__name__}")
            continue
        if not isinstance(plan, dict):
            errors.append(f"{os.path.basename(path)}: 구조 오류")
            continue
        profile = plan.get("profile")
        if isinstance(profile, str) and profile:
            plans[profile] = plan
        else:
            errors.append(f"{os.path.basename(path)}: profile 없음")
    return plans, errors


def load_shadow_plans(log_dir: str) -> dict:
    return load_shadow_plans_with_status(log_dir)[0]


def load_daily_comment_with_status(log_dir: str):
    path = os.path.join(log_dir, "daily_comment.json")
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except FileNotFoundError:
        return None, []
    except (OSError, ValueError) as e:
        return None, [f"daily_comment.json: {type(e).__name__}"]
    if isinstance(raw, str) and raw:
        return {"date": None, "comment": raw}, []
    if isinstance(raw, dict):
        comment = raw.get("comment") or raw.get("text")
        if isinstance(comment, str) and comment:
            day = raw.get("date")
            return {"date": day if isinstance(day, str) else None,
                    "comment": comment}, []
    return None, ["daily_comment.json: 구조 오류"]


def load_daily_comment(log_dir: str) -> dict | None:
    return load_daily_comment_with_status(log_dir)[0]


def _last_good_public(out_path: str) -> dict | None:
    """기존 공개본에서 허용 목록만 다시 뽑는다(실명 재유출 방지)."""
    try:
        with open(out_path, encoding="utf-8") as f:
            prev = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(prev, dict):
        return None
    if _finite(prev.get("operating_days")) is None \
            or _finite(prev.get("total_decisions")) is None:
        return None
    body = public_summary(prev)
    # public_summary는 중첩 구조를 다시 만들므로 기존 값이
    # 구조를 갖췄을 때만 정상본으로 인정한다.
    if not isinstance(prev.get("shadow_profiles"), dict) \
            or not isinstance(prev.get("gate_shadow"), dict) \
            or not isinstance(prev.get("ml_brake"), dict):
        return None
    if prev.get("summary_status") not in ("fresh", "held") \
            or "ml_shadow_pair_status" not in prev:
        # 게이트 이전 공개본은 숫자 본문만 재사용하고 검증 안 된
        # ML 쌍 차이는 버린다.
        body["ml_shadow_pair"] = None
        body["ml_shadow_pair_status"] = "legacy_unverified"
    if isinstance(prev.get("generated_at"), str):
        body["generated_at"] = prev["generated_at"]
    if prev.get("summary_status") == "held" and isinstance(
            prev.get("held_since"), str):
        body["held_since"] = prev["held_since"]
    return body


def _check_paths(log_dir: str, out_path: str, private_path: str):
    out_real = os.path.realpath(out_path)
    private_real = os.path.realpath(private_path)
    if out_real == private_real \
            or os.path.basename(out_real) == "portfolio_private.json":
        raise ValueError("공개 출력과 비공개 파일 경로가 겹칩니다.")
    if os.path.islink(private_path):
        raise ValueError("비공개 파일이 심볼릭 링크입니다.")
    docs_dir = os.path.realpath(os.path.dirname(
        os.path.abspath(DEFAULT_OUT)))
    private_parent = os.path.realpath(os.path.dirname(
        os.path.abspath(private_path)))
    try:
        inside_docs = os.path.commonpath(
            [private_parent, docs_dir]) == docs_dir
    except ValueError:
        inside_docs = False
    if inside_docs:
        raise ValueError(
            "비공개 파일이 공개 폴더(docs) 안에 생기는 경로입니다.")


def export(log_dir: str = LOG_DIR, out_path: str = DEFAULT_OUT,
           client=None, fetch: bool = True) -> dict:
    private_path = os.path.join(log_dir, "portfolio_private.json")
    _check_paths(log_dir, out_path, private_path)
    records, diag = load_logs_with_diagnostics(log_dir)
    generated_at = datetime.now().astimezone().isoformat(
        timespec="seconds")
    section_errors: dict[str, list] = {}

    # 공개 파일: 허용 목록만. 입력이 불완전하면 마지막 정상본
    # 본문을 유지하고 보류 상태만 붙인다.
    if diag["hold_reasons"]:
        body = _last_good_public(out_path)
        if body is None:
            body = public_summary(summarize([]))
            body["generated_at"] = generated_at
        payload = {
            **body,
            "summary_status": "held",
            "held_reasons": diag["hold_reasons"],
            "held_since": body.get("held_since") or generated_at,
            "held_checked_at": generated_at,
            "input_diagnostics": {
                k: diag[k] for k in (
                    "log_file_count", "record_count",
                    "corrupt_line_count", "incomplete_tail_count",
                    "non_dict_count", "invalid_date_count",
                    "invalid_field_count", "dry_run_record_count",
                    "quarantined_count")
            },
        }
    else:
        payload = {
            **public_summary(summarize(records)),
            "generated_at": generated_at,
            "summary_status": "fresh",
            "held_reasons": [],
            "input_diagnostics": {
                k: diag[k] for k in (
                    "log_file_count", "record_count",
                    "corrupt_line_count", "incomplete_tail_count",
                    "non_dict_count", "invalid_date_count",
                    "invalid_field_count", "dry_run_record_count",
                    "quarantined_count")
            },
        }
    normalize_errors: list = []
    payload = _normalize(payload, normalize_errors)
    if normalize_errors:
        payload["normalize_errors"] = normalize_errors
    _atomic_write_json(out_path, payload)

    # 비공개 파일: 섹션별 격리. 공개 갱신 뒤에 쓰되 한 섹션
    # 실패가 다른 섹션을 지우지 않는다.
    if fetch:
        try:
            holdings = fetch_holdings(client)
        except Exception as e:
            holdings = _previous_holdings(private_path)
            section_errors["holdings"] = [
                f"{type(e).__name__}: {e}"]
    else:
        holdings = _previous_holdings(private_path)
    today_plan, plan_errors = load_today_plan_with_status(log_dir)
    if plan_errors:
        section_errors["today_plan"] = plan_errors
    shadow_plans, shadow_errors = \
        load_shadow_plans_with_status(log_dir)
    if shadow_errors:
        section_errors["shadow_plans"] = shadow_errors
    daily_comment, comment_errors = \
        load_daily_comment_with_status(log_dir)
    if comment_errors:
        section_errors["daily_comment"] = comment_errors
    private = {
        **holdings,
        "today_plan": today_plan,
        "shadow_plans": shadow_plans,
        "daily_comment": daily_comment,
        "section_errors": section_errors,
        "generated_at": generated_at,
    }
    normalize_errors = []
    private = _normalize(private, normalize_errors)
    if normalize_errors:
        section_errors["private_normalize"] = normalize_errors
        private["section_errors"] = section_errors
    _atomic_write_json(private_path, private)
    return {**payload, **private,
            "summary_status": payload["summary_status"],
            "section_errors": section_errors}


def main() -> None:
    ap = argparse.ArgumentParser(description="운영 기록 요약 JSON 내보내기")
    ap.add_argument("--log-dir", default=LOG_DIR)
    ap.add_argument("--out", default=DEFAULT_OUT)
    ap.add_argument("--no-fetch", action="store_true",
                    help="키움 잔고 조회를 건너뛰고 마지막 값 유지")
    args = ap.parse_args()
    payload = export(args.log_dir, args.out, fetch=not args.no_fetch)
    holdings_count = payload.get("holdings_count")
    print(f"{args.out}: 운영 {payload['operating_days']}일, "
          f"판단 {payload['total_decisions']}건, "
          f"차단 {payload['blocked_count']}건, "
          f"연기 {payload['deferred_count']}건, "
          f"주문 {payload['order_count']}건, "
          f"보유 {holdings_count if holdings_count is not None else '모름'}종목"
          f"{' (조회 실패, 마지막 값)' if payload['holdings_stale'] else ''}"
          f"{' (공개본 보류: ' + ','.join(payload['held_reasons']) + ')' if payload.get('summary_status') == 'held' else ''}")


if __name__ == "__main__":
    main()
