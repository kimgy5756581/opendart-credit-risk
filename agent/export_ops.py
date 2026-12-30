"""운영 기록 요약을 대시보드용 JSON으로 내보낸다.

agent/logs/decisions-*.jsonl을 집계해 docs/ops_summary.json에 쓴다.
대시보드(docs/index.html)가 이 파일을 읽어 운영 기록 섹션을 표시하고,
파일이 없으면 섹션을 숨긴다. 매일 daily_run 뒤에 실행해 커밋하면
"매일 돌았다"는 기록이 웹사이트에도 남는다.
"""
from __future__ import annotations

import argparse
import json
import os
from datetime import datetime

from summary import LOG_DIR, load_logs, summarize

DEFAULT_OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "..", "docs", "ops_summary.json")


def export(log_dir: str = LOG_DIR, out_path: str = DEFAULT_OUT) -> dict:
    summary = summarize(load_logs(log_dir))
    payload = {
        **summary,
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
        f.write("\n")
    return payload


def main() -> None:
    ap = argparse.ArgumentParser(description="운영 기록 요약 JSON 내보내기")
    ap.add_argument("--log-dir", default=LOG_DIR)
    ap.add_argument("--out", default=DEFAULT_OUT)
    args = ap.parse_args()
    payload = export(args.log_dir, args.out)
    print(f"{args.out}: 운영 {payload['operating_days']}일, "
          f"판단 {payload['total_decisions']}건, "
          f"차단 {payload['blocked_count']}건, "
          f"연기 {payload['deferred_count']}건, "
          f"주문 {payload['order_count']}건")


if __name__ == "__main__":
    main()
