#!/usr/bin/env python3
"""DB 없이 수집 결과를 파일로 덤프한다. 노트북을 끄기 전 데이터 확보용."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "scripts"))
from dart_common import (
    ANNUAL_REPORT,
    company_row,
    dart_key,
    fetch_corp_codes,
    fetch_json,
    financial_rows,
)


def main() -> int:
    key = dart_key()
    companies = [row for row in fetch_corp_codes(key) if row.get("stock_code")]
    print(f"상장사 {len(companies)}개", flush=True)
    with open("dump_companies.json", "w", encoding="utf-8") as file:
        json.dump(
            [[str(v) if v is not None else None for v in company_row(row)] for row in companies],
            file,
            ensure_ascii=False,
        )
    codes = [row["corp_code"] for row in companies]
    total = 0
    with open("dump_financials.jsonl", "w", encoding="utf-8") as file:
        for year in range(2021, 2026):
            year_rows = 0
            for start in range(0, len(codes), 100):
                batch = codes[start : start + 100]
                try:
                    data = fetch_json(
                        "fnlttMultiAcnt.json",
                        {
                            "corp_code": ",".join(batch),
                            "bsns_year": str(year),
                            "reprt_code": ANNUAL_REPORT,
                        },
                        key,
                    )
                except Exception as error:
                    print(f"{year} 배치 {start} 실패: {error}", flush=True)
                    continue
                if data.get("status") != "000":
                    continue
                for row in financial_rows(data.get("list", [])):
                    file.write(json.dumps(row, ensure_ascii=False) + "\n")
                    year_rows += 1
                time.sleep(0.2)
            total += year_rows
            print(f"{year} 재무 행 {year_rows}개", flush=True)
    print(f"완료. 재무 행 총 {total}개")
    return 0


if __name__ == "__main__":
    sys.exit(main())
