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
from datetime import date, datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

HERE = os.path.dirname(os.path.abspath(__file__))
LOG_DIR = os.path.join(HERE, "logs")
RCEPT_RE = re.compile(r"^[0-9]{14}\Z")
CODE_RE = re.compile(r"^[0-9]{6}\Z")


def collect_codes_with_status(
        log_dir: str = LOG_DIR,
        now: datetime | None = None) -> tuple[dict[str, str], dict]:
    """보유+계획 종목과 수집 완전성.

    보유 파일을 못 읽는 것은 "보유 없음"이 아니라 모름이다.
    계획 대상은 계속 수집하되 completeness를 partial/unknown으로
    남겨 경고 누락이 정상 무경고로 기록되지 않게 한다. 오래된
    보유는 제외하지 않고 holdings_stale로 표시만 한다(연휴 뒤
    직전 거래일 보유가 빠지는 것을 막기 위해서다). stale 사용은
    공시 조사 대상 선정까지만이고 매도 수량 근거가 아니다.
    """
    codes: dict[str, str] = {}
    status = {
        "holdings_status": "unknown",
        "holdings_as_of": None,
        "holdings_stale": True,
        "plan_status": "unknown",
        "plan_file_date": None,
        "completeness": "unknown",
        "errors": [],
    }
    private_path = os.path.join(log_dir, "portfolio_private.json")
    try:
        with open(private_path, encoding="utf-8") as f:
            private = json.load(f)
        if not isinstance(private, dict) \
                or not isinstance(private.get("holdings"), list):
            raise ValueError("portfolio_private 구조 오류")
        if private.get("holdings_unknown") is True:
            raise ValueError("보유값 모름으로 표시됨")
        for h in private["holdings"]:
            if not isinstance(h, dict):
                raise ValueError("보유 행 구조 오류")
            code = h.get("stock_code")
            if not isinstance(code, str) or not CODE_RE.match(code):
                raise ValueError("보유 종목코드 오류")
            codes[code] = "holding"
        as_of = private.get("holdings_updated_at")
        status["holdings_as_of"] = as_of \
            if isinstance(as_of, str) else None
        now = now or datetime.now().astimezone()
        try:
            parsed = datetime.fromisoformat(as_of) \
                if isinstance(as_of, str) else None
            if parsed is not None and parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=now.tzinfo)
        except ValueError:
            parsed = None
        if parsed is None or parsed > now:
            status["holdings_status"] = "unknown_as_of"
            status["errors"].append("holdings_as_of 없음/미래")
        elif private.get("holdings_stale") is True \
                or (now - parsed).total_seconds() > 36 * 3600:
            status["holdings_status"] = "stale"
        else:
            status["holdings_status"] = "fresh"
            status["holdings_stale"] = False
    except (OSError, ValueError) as e:
        status["errors"].append(
            f"holdings: {type(e).__name__}: {e}")
    plan_paths = []
    for path in glob.glob(os.path.join(log_dir, "plan-*.json")):
        match = re.fullmatch(r"plan-([0-9]{8})\.json",
                             os.path.basename(path))
        if not match:
            continue
        try:
            day = datetime.strptime(match.group(1), "%Y%m%d").date()
        except ValueError:
            continue
        plan_paths.append((day, path))
    if not plan_paths:
        status["plan_status"] = "missing"
    status["plan_codes"] = []
    # export 표시와 같은 선택 규칙: 최신 유효 계획으로 후퇴하되,
    # 최신 파일이 깨졌거나 종목코드가 잘못됐으면 완전성을
    # partial로 남긴다(유효 종목은 계속 수집).
    for day, path in sorted(plan_paths, reverse=True):
        try:
            with open(path, encoding="utf-8") as f:
                plan = json.load(f)
            items = plan.get("items") if isinstance(plan, dict) \
                else None
            if not isinstance(items, list):
                raise ValueError("계획 items 구조 오류")
            plan_codes = []
            bad_codes = 0
            for item in items:
                if not isinstance(item, dict):
                    bad_codes += 1
                    continue
                code = item.get("stock_code")
                if isinstance(code, str) and CODE_RE.match(code):
                    plan_codes.append(code)
                else:
                    bad_codes += 1
            status["plan_file_date"] = day.isoformat()
            status["plan_codes"] = sorted(set(plan_codes))
            for code in plan_codes:
                if code not in codes:
                    codes[code] = "target"
            if bad_codes:
                status["plan_status"] = "error"
                status["errors"].append(
                    f"plan: 종목코드 오류 {bad_codes}건")
            elif status["errors"] and any(
                    e.startswith("plan:") for e in status["errors"]):
                status["plan_status"] = "ok_fallback"
            else:
                status["plan_status"] = "ok"
            break
        except (OSError, ValueError) as e:
            status["errors"].append(
                f"plan: {type(e).__name__}: {e}")
            continue
    else:
        if plan_paths:
            status["plan_status"] = "error"
    holdings_ok = status["holdings_status"] in ("fresh", "stale")
    plan_ok = status["plan_status"] in ("ok", "missing")
    if holdings_ok and plan_ok:
        status["completeness"] = "complete"
    elif codes:
        status["completeness"] = "partial"
    else:
        status["completeness"] = "unknown"
    return codes, status


def collect_codes(log_dir: str = LOG_DIR) -> dict[str, str]:
    """보유 종목 + 최근 계획 대상 종목코드 -> 출처(scope)."""
    return collect_codes_with_status(log_dir)[0]


def collect(log_dir: str = LOG_DIR, today: date | None = None,
            codes: dict[str, str] | None = None,
            fetch=None) -> dict:
    """후보 공시 수집. 조회 실패 시 빈 후보로 안전하게 반환한다."""
    today = today or date.today()
    if codes is None:
        codes, collect_status = collect_codes_with_status(log_dir)
    else:
        collect_status = {"completeness": "provided_codes",
                          "errors": []}
    result = {"date": today.isoformat(), "candidates": [],
              "collect_error": None,
              "collect_status": collect_status}
    if collect_status["completeness"] in ("partial", "unknown"):
        result["collect_error"] = (
            "수집 완전성 " + collect_status["completeness"]
            + ": " + "; ".join(collect_status["errors"]))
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
    if not isinstance(events, list):
        result["collect_error"] = "fetch_events 반환이 list 아님"
        return result
    by_code: dict[str, list[dict]] = {c: [] for c in codes}
    names: dict[str, str] = {}
    for ev in events:
        if not isinstance(ev, dict):
            continue
        company = ev.get("companies")
        if not isinstance(company, dict):
            company = {}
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
    raw_reason = frag.get("judgment") or frag.get("reason")
    if not isinstance(raw_reason, str):
        return None, "판단 한 문장 없음(애매하면 올리지 않음)"
    reason = " ".join(raw_reason.split())
    if len(reason) > 1000:
        return None, "판단 문장 과다(1000자 초과)"
    if not reason:
        return None, "판단 한 문장 없음(애매하면 올리지 않음)"
    warning_from = frag.get("warning_from")
    warning_to = frag.get("warning_to")
    if type(warning_from) is not int or type(warning_to) is not int \
            or warning_from not in (0, 1, 2) or warning_to not in (0, 1, 2):
        return None, "warning_from/to 없음 또는 범위 밖"
    if warning_to <= warning_from:
        return None, "상향이 아님"
    if warning_to > warning_from + 1:
        return None, "규칙 +1 상한 초과"
    ts = frag.get("ts")
    if not isinstance(ts, str) or ts[:10] != today.isoformat():
        return None, "오늘 조각이 아님(오래된 판단 재사용 금지)"
    if len(ts) > 10:
        try:
            datetime.fromisoformat(ts)
        except ValueError:
            return None, "조각 ts 형식 오류"
    return {"stock_code": code, "warning": int(warning_to),
            "reason": reason, "cited_rcept_no": cited}, "ok"


def synthesize(fragments_path: str, today: date | None = None) -> dict:
    """조각 파일 -> llm_warnings 형식 + 검증 내역. 파일이 없으면 빈 경고."""
    today = today or date.today()
    warnings: dict[str, dict] = {}
    rejected: list[dict] = []
    total = 0
    usable = 0  # 판단 완료 근거: 파싱된 조각 중 상향이 아닌 것 포함
    fragments_missing = False
    try:
        with open(fragments_path, "rb") as f:
            raw_lines = f.readlines()
    except OSError:
        raw_lines = []
        fragments_missing = True
    lines = []
    for raw in raw_lines:
        try:
            lines.append(raw.decode("utf-8-sig"))
        except UnicodeDecodeError:
            lines.append(None)  # 줄 단위 격리, 아래에서 거부 기록
    for line in lines:
        if line is None:
            total += 1
            rejected.append({"reason": "UTF-8 아님(줄 격리)"})
            continue
        line = line.strip()
        if not line:
            continue
        total += 1
        try:
            frag = json.loads(line)
        except ValueError:
            rejected.append({"reason": "JSON 파싱 실패", "line": line[:120]})
            continue
        if not isinstance(frag, dict):
            rejected.append({"reason": "조각이 객체 아님",
                             "line": line[:120]})
            continue
        action = frag.get("action")
        ts = frag.get("ts")
        if isinstance(action, str) and action and action == action.lower() \
                and action != "raise_warning" \
                and CODE_RE.match(str(frag.get("stock_code") or "")) \
                and isinstance(ts, str) \
                and ts[:10] == today.isoformat():
            usable += 1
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
        "fragments_missing": fragments_missing,
        "usable_fragments": usable,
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
            code = r.get("stock_code")
            code = code if isinstance(code, str) and CODE_RE.match(code) \
                else "?"
            lines.append(f"- {code}: {r['reason']}")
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
                          "completeness": result.get(
                              "collect_status", {}).get(
                                  "completeness"),
                          "out": args.out}, ensure_ascii=False))
        return 2 if result["collect_error"] else 0
    result = synthesize(args.fragments, today=today)
    if result["accepted"] == 0 and result["usable_fragments"] == 0:
        try:
            with open(args.out, encoding="utf-8") as f:
                existing = json.load(f)
        except (OSError, ValueError):
            existing = None
        if isinstance(existing, dict) \
                and existing.get("date") == today.isoformat() \
                and existing.get("warnings"):
            print(json.dumps({"error": "판단 완료 근거 없음(조각 "
                              "부재·빈 파일·전량 거부): 오늘 경고 "
                              "파일을 빈 경고로 덮지 않음",
                              "out": args.out}, ensure_ascii=False))
            return 2
    merged = 0
    try:
        with open(args.out, encoding="utf-8") as f:
            existing = json.load(f)
    except (OSError, ValueError):
        existing = None
    if isinstance(existing, dict) \
            and existing.get("date") == today.isoformat() \
            and isinstance(existing.get("warnings"), dict):
        for code, entry in existing["warnings"].items():
            if not isinstance(entry, dict):
                continue
            cur = result["payload"]["warnings"].get(code)
            if cur is None or (type(entry.get("warning")) is int
                               and entry["warning"] > cur["warning"]):
                result["payload"]["warnings"][code] = entry
                merged += 1
        result["accepted"] = len(result["payload"]["warnings"])
    _write_json_atomic(args.out, result["payload"])
    if args.synthesis_out:
        _write_synthesis_md(args.synthesis_out, result)
    print(json.dumps({"date": result["payload"]["date"],
                      "warnings": result["accepted"],
                      "rejected": len(result["rejected"]),
                      "fragments_missing": result["fragments_missing"],
                      "merged_existing": merged,
                      "out": args.out}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
