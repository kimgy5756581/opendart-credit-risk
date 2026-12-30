"""운영 기록 요약: agent/logs/decisions-*.jsonl을 읽어 기획서 인용 숫자를 낸다.

운영 일수, 총 판단 수, 차단 수/비율, 차단 종목 목록, 주문 수를 출력한다.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
from collections import Counter

LOG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")


def load_logs(log_dir: str = LOG_DIR) -> list[dict]:
    records = []
    for path in sorted(glob.glob(os.path.join(log_dir, "decisions-*.jsonl"))):
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    records.append(json.loads(line))
    return records


def summarize(records: list[dict]) -> dict:
    dates = sorted({r["date"] for r in records})
    blocked = [r for r in records if r.get("blocked")]
    ordered = [r for r in records if r.get("ordered")]
    deferred = [r for r in records if r.get("order_status") == "deferred"
                or (r.get("short_term") or {}).get("decision") == "DEFER"]
    excluded_st = [r for r in records
                   if r.get("order_status") == "excluded_short_term"
                   or (r.get("short_term") or {}).get("decision") == "EXCLUDE"]
    blocked_counter = Counter(
        (r["stock_code"], r.get("corp_name") or "") for r in blocked)
    return {
        "operating_days": len(dates),
        "first_date": dates[0] if dates else None,
        "last_date": dates[-1] if dates else None,
        "total_decisions": len(records),
        "blocked_count": len(blocked),
        "blocked_ratio_pct": round(100 * len(blocked) / len(records), 1)
                             if records else 0.0,
        "passed_count": len(records) - len(blocked),
        "order_count": len(ordered),
        "deferred_count": len(deferred),
        "excluded_short_term_count": len(excluded_st),
        "blocked_stocks": [
            {"stock_code": code, "corp_name": name, "times_blocked": n}
            for (code, name), n in blocked_counter.most_common()
        ],
    }


def format_summary(s: dict) -> str:
    if not s["total_decisions"]:
        return "운영 기록이 없습니다. daily_run.py를 먼저 실행하세요."
    lines = [
        f"운영 일수: {s['operating_days']}일 ({s['first_date']} ~ {s['last_date']})",
        f"총 판단: {s['total_decisions']}건 "
        f"(통과 {s['passed_count']}건, 차단 {s['blocked_count']}건, "
        f"차단 비율 {s['blocked_ratio_pct']}%)",
        f"단기 연기: {s.get('deferred_count', 0)}건, "
        f"단기 제외: {s.get('excluded_short_term_count', 0)}건",
        f"모의 주문: {s['order_count']}건",
        "차단 종목:",
    ]
    if s["blocked_stocks"]:
        for b in s["blocked_stocks"]:
            lines.append(f"  {b['stock_code']} {b['corp_name']} "
                         f"({b['times_blocked']}회 차단)")
    else:
        lines.append("  없음")
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser(description="운영 기록 요약")
    ap.add_argument("--log-dir", default=LOG_DIR)
    ap.add_argument("--json", action="store_true", help="JSON으로 출력")
    args = ap.parse_args()
    s = summarize(load_logs(args.log_dir))
    print(json.dumps(s, ensure_ascii=False, indent=2) if args.json
          else format_summary(s))


if __name__ == "__main__":
    main()
