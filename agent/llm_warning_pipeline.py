"""LLM 경고 자동화 파이프라인: 후보 수집 → 조각 판단 → 아침 종합.

실제 판단은 Muse(LLM 층)가 한다. 이 스크립트는 판단하지 않는다.

1. collect: 보유 종목(portfolio_private.json)과 최근 계획 파일의
   대상 종목 공시(credit_events)를 모아 후보 JSON으로 낸다.
   Muse가 이걸 읽고 judgment_store/fragments/YYYY-MM-DD.jsonl에
   조각 판단을 쌓는다(형식: fragment_format.md).
2. synthesize: 조각 중 action=raise_warning만 골라 검증한 뒤
   logs/llm_warnings.json 형식으로 쓴다.
   - cited_rcept_no(14자리) 인용 필수, 없으면 버린다
   - warning_to는 warning_from+1을 넘을 수 없다(규칙 +1 상한)
   - judgment/reason 한 문장이 없으면 버린다(애매하면 올리지 않음)
   - 유효한 조각이 없으면 빈 경고 파일을 쓴다. 오래된 경고가
     남지 않게 날짜를 오늘로 갱신하므로, 판단이 없을 때도
     안전하게 규칙 경고만으로 동작한다.
   엔진(disclosure_check)도 같은 경계를 다시 검증한다(이중 확인).
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import sys
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

HERE = os.path.dirname(os.path.abspath(__file__))
LOG_DIR = os.path.join(HERE, "logs")
RCEPT_RE = re.compile(r"^\d{14}$")
CODE_RE = re.compile(r"^\d{6}$")


def collect_codes(log_dir: str = LOG_DIR) -> dict[str, str]:
    """보유 종목 + 최근 계획 대상 종목코드 -> 출처(scope)."""
    codes: dict[str, str] = {}
    private_path = os.path.join(log_dir, "portfolio_private.json")
    try:
        with open(private_path, encoding="utf-8") as f:
            private = json.load(f)
        for h in private.get("holdings") or []:
            code = str(h.get("stock_code") or "")
            if CODE_RE.match(code):
                codes[code] = "holding"
    except (OSError, ValueError):
        pass
    for path in sorted(glob.glob(os.path.join(log_dir, "plan-*.json")),
                       reverse=True)[:1]:
        try:
            with open(path, encoding="utf-8") as f:
                plan = json.load(f)
            for item in plan.get("items") or []:
                code = str(item.get("stock_code") or "")
                if CODE_RE.match(code) and code not in codes:
                    codes[code] = "target"
        except (OSError, ValueError):
            continue
    return codes


def collect(log_dir: str = LOG_DIR, today: date | None = None,
            codes: dict[str, str] | None = None,
            fetch=None) -> dict:
    """후보 공시 수집. 조회 실패 시 빈 후보로 안전하게 반환한다."""
    today = today or date.today()
    codes = codes if codes is not None else collect_codes(log_dir)
    result = {"date": today.isoformat(), "candidates": [],
              "collect_error": None}
    if not codes:
        return result
    try:
        if fetch is None:
            from daily_run import load_env
            load_env()
            from disclosure_check import fetch_events
            fetch = fetch_events
        events = fetch(sorted(codes), today=today)
    except Exception as e:
        result["collect_error"] = f"{type(e).__name__}: {e}"
        return result
    from disclosure_check import assess_events
    by_code: dict[str, list[dict]] = {c: [] for c in codes}
    names: dict[str, str] = {}
    for ev in events:
        company = ev.get("companies") or {}
        code = str(company.get("stock_code") or "")
        if code in by_code:
            by_code[code].append(ev)
            names[code] = company.get("corp_name") or ""
    for code in sorted(codes):
        assessed = assess_events(by_code[code], today=today)
        result["candidates"].append({
            "stock_code": code,
            "corp_name": names.get(code, ""),
            "scope": codes[code],
            "rule_warning": assessed["warning"],
            "rule_reason": assessed["reason"],
            "events": assessed["events"],
        })
    return result


def _validate_fragment(frag: dict, today: date) -> tuple[dict | None, str]:
    """조각 하나 검증. 통과하면 경고 항목, 아니면 (None, 버린 이유)."""
    if frag.get("action") != "raise_warning":
        return None, "raise_warning 아님"
    code = str(frag.get("stock_code") or "")
    if not CODE_RE.match(code):
        return None, "종목코드 형식 오류"
    cited = str(frag.get("cited_rcept_no") or "").strip()
    if not RCEPT_RE.match(cited):
        return None, "근거 접수번호 인용 없음/형식 오류"
    reason = str(frag.get("judgment") or frag.get("reason") or "").strip()
    if not reason:
        return None, "판단 한 문장 없음(애매하면 올리지 않음)"
    warning_from = frag.get("warning_from")
    warning_to = frag.get("warning_to")
    if warning_from not in (0, 1, 2) or warning_to not in (0, 1, 2):
        return None, "warning_from/to 없음 또는 범위 밖"
    if warning_to <= warning_from:
        return None, "상향이 아님"
    if warning_to > warning_from + 1:
        return None, "규칙 +1 상한 초과"
    ts = str(frag.get("ts") or "")[:10]
    if ts and ts != today.isoformat():
        return None, "오늘 조각이 아님(오래된 판단 재사용 금지)"
    return {"stock_code": code, "warning": int(warning_to),
            "reason": reason, "cited_rcept_no": cited}, "ok"


def synthesize(fragments_path: str, today: date | None = None) -> dict:
    """조각 파일 -> llm_warnings 형식 + 검증 내역. 파일이 없으면 빈 경고."""
    today = today or date.today()
    warnings: dict[str, dict] = {}
    rejected: list[dict] = []
    total = 0
    try:
        with open(fragments_path, encoding="utf-8") as f:
            lines = f.readlines()
    except OSError:
        lines = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        total += 1
        try:
            frag = json.loads(line)
        except ValueError:
            rejected.append({"reason": "JSON 파싱 실패", "line": line[:120]})
            continue
        entry, why = _validate_fragment(frag, today)
        if entry is None:
            if frag.get("action") == "raise_warning":
                rejected.append({"stock_code": frag.get("stock_code"),
                                 "reason": why})
            continue
        code = entry.pop("stock_code")
        prev = warnings.get(code)
        if prev is None or entry["warning"] > prev["warning"]:
            warnings[code] = entry
    return {
        "payload": {"date": today.isoformat(), "warnings": warnings},
        "fragments_total": total,
        "accepted": len(warnings),
        "rejected": rejected,
    }


def _write_json_atomic(path: str, payload: dict) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def _write_synthesis_md(path: str, result: dict) -> None:
    payload = result["payload"]
    lines = [f"# 아침 종합 {payload['date']}", "",
             f"- 조각 {result['fragments_total']}건, "
             f"경고 상향 {result['accepted']}종목, "
             f"검증에서 버린 상향 조각 {len(result['rejected'])}건", ""]
    if payload["warnings"]:
        lines.append("## 경고 상향")
        for code, w in sorted(payload["warnings"].items()):
            lines.append(f"- {code}: 경고 {w['warning']}단계, "
                         f"근거 {w['cited_rcept_no']}, {w['reason']}")
    else:
        lines.append("## 경고 상향\n- 없음(규칙 경고만 적용)")
    if result["rejected"]:
        lines.append("\n## 버린 조각")
        for r in result["rejected"]:
            lines.append(f"- {r.get('stock_code') or '?'}: {r['reason']}")
    lines.append("")
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))


def main() -> int:
    ap = argparse.ArgumentParser(description="LLM 경고 후보 수집/아침 종합")
    sub = ap.add_subparsers(dest="command", required=True)
    c = sub.add_parser("collect", help="보유/계획 종목 공시 후보 수집")
    c.add_argument("--log-dir", default=LOG_DIR)
    c.add_argument("--out", default=os.path.join(LOG_DIR, "llm_candidates.json"))
    c.add_argument("--date", default=None)
    s = sub.add_parser("synthesize", help="조각 판단 -> llm_warnings.json")
    s.add_argument("--fragments", required=True)
    s.add_argument("--out", default=os.path.join(LOG_DIR, "llm_warnings.json"))
    s.add_argument("--synthesis-out", default=None)
    s.add_argument("--date", default=None)
    args = ap.parse_args()
    today = date.fromisoformat(args.date) if args.date else date.today()
    if args.command == "collect":
        result = collect(log_dir=args.log_dir, today=today)
        _write_json_atomic(args.out, result)
        print(json.dumps({"date": result["date"],
                          "candidates": len(result["candidates"]),
                          "collect_error": result["collect_error"],
                          "out": args.out}, ensure_ascii=False))
        return 0
    result = synthesize(args.fragments, today=today)
    _write_json_atomic(args.out, result["payload"])
    if args.synthesis_out:
        _write_synthesis_md(args.synthesis_out, result)
    print(json.dumps({"date": result["payload"]["date"],
                      "warnings": result["accepted"],
                      "rejected": len(result["rejected"]),
                      "out": args.out}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
