#!/usr/bin/env python3
"""STEP 1: OpenDART 실제 응답 구조 확인.

네 개 엔드포인트를 각각 1회씩 호출해서 필드명·타입·예시값을 출력한다.
스키마는 이 결과를 보고 정한다 (추측으로 짜지 않는다).

사용법:
    1. 프로젝트 루트에 .env 파일을 만들고 DART_API_KEY=발급받은키 를 넣는다.
       (키는 코드·채팅·커밋에 넣지 않는다)
    2. python scripts/step1_check.py

의존성: 표준 라이브러리만 사용한다 (requests 불필요).
"""

from __future__ import annotations

import io
import json
import os
import sys
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from datetime import date, timedelta
from pathlib import Path

BASE = "https://opendart.fss.or.kr/api"
ROOT = Path(__file__).resolve().parent.parent
SAMPLE_DIR = ROOT / "step1_samples"

# 삼성전자 고유번호 (OpenDART 개발가이드 예시값)
SAMSUNG_CORP_CODE = "00126380"


def load_key() -> str | None:
    """환경변수 또는 프로젝트 루트 .env에서 DART_API_KEY를 읽는다."""
    key = os.environ.get("DART_API_KEY", "").strip()
    if key:
        return key
    env_file = ROOT / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("DART_API_KEY="):
                return line.split("=", 1)[1].strip().strip("'\"") or None
    return None


def fetch(path: str, params: dict, key: str) -> bytes:
    """OpenDART GET 호출. 키는 URL에만 붙이고 로그에는 남기지 않는다."""
    query = urllib.parse.urlencode({"crtfc_key": key, **params})
    url = f"{BASE}/{path}?{query}"
    request = urllib.request.Request(url, headers={"User-Agent": "opendart-step1-check"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return response.read()


def fetch_json(path: str, params: dict, key: str) -> dict:
    return json.loads(fetch(path, params, key).decode("utf-8"))


def save_sample(name: str, payload) -> None:
    SAMPLE_DIR.mkdir(exist_ok=True)
    (SAMPLE_DIR / name).write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def summarize(label: str, rows: list[dict]) -> None:
    print(f"\n[{label}] 행 수: {len(rows)}")
    if not rows:
        print("  (빈 응답)")
        return
    fields = sorted({field for row in rows for field in row})
    print("  필드:")
    for field in fields:
        example = next((row[field] for row in rows if row.get(field) not in (None, "")), "")
        example = str(example)[:40]
        print(f"    - {field}: {type(rows[0].get(field)).__name__}  예) {example}")
    print("  첫 행:")
    print("   ", json.dumps(rows[0], ensure_ascii=False)[:300])


def check_corp_codes(key: str) -> list[str]:
    """고유번호 전체 목록 (corpCode.xml, ZIP 안 XML). 상장사 코드 목록을 반환한다."""
    print("\n=== 1) 고유번호 전체 목록 (corpCode.xml) ===")
    raw = fetch("corpCode.xml", {}, key)
    if raw[:2] == b"PK":  # ZIP 파일
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            xml_name = next(name for name in archive.namelist() if name.endswith(".xml"))
            xml_bytes = archive.read(xml_name)
    else:
        xml_bytes = raw
    root = ET.fromstring(xml_bytes)
    rows = [
        {child.tag: (child.text or "").strip() for child in entry}
        for entry in root.iter("list")
    ]
    listed = [row for row in rows if row.get("stock_code")]
    print(f"전체 기업 수: {len(rows)}, 상장사(stock_code 있음): {len(listed)}")
    summarize("corpCode", rows[:3])
    save_sample("corp_code_sample.json", rows[:5])
    return [row["corp_code"] for row in listed[:5]]


def check_disclosures(key: str) -> None:
    """공시검색 (list.json). 최근 14일 공시 5건."""
    print("\n=== 2) 공시검색 (list.json) ===")
    today = date.today()
    data = fetch_json(
        "list.json",
        {
            "bgn_de": (today - timedelta(days=14)).strftime("%Y%m%d"),
            "end_de": today.strftime("%Y%m%d"),
            "page_no": "1",
            "page_count": "5",
        },
        key,
    )
    print(f"status={data.get('status')} message={data.get('message')} "
          f"total_count={data.get('total_count')}")
    summarize("list", data.get("list", []))
    save_sample("list_sample.json", data)


def check_financials(key: str, listed_codes: list[str]) -> None:
    """단일/다중회사 주요계정. 사업보고서(11011), 연도는 확정된 최근 연도부터 시도."""
    for year in (date.today().year - 1, date.today().year - 2):
        print(f"\n=== 3) 단일회사 주요계정 (fnlttSinglAcnt.json, {year} 사업보고서) ===")
        data = fetch_json(
            "fnlttSinglAcnt.json",
            {"corp_code": SAMSUNG_CORP_CODE, "bsns_year": str(year), "reprt_code": "11011"},
            key,
        )
        print(f"status={data.get('status')} message={data.get('message')}")
        rows = data.get("list", [])
        if rows:
            summarize("fnlttSinglAcnt", rows)
            print("  계정명:", ", ".join(sorted({row.get('account_nm', '') for row in rows})))
            print("  fs_div 값:", sorted({row.get('fs_div', '') for row in rows}),
                  "/ sj_div 값:", sorted({row.get('sj_div', '') for row in rows}))
            save_sample("fnltt_singl_sample.json", data)
            break
        print("  데이터 없음, 이전 연도로 재시도")

    codes = [SAMSUNG_CORP_CODE] + [code for code in listed_codes if code != SAMSUNG_CORP_CODE][:1]
    print(f"\n=== 4) 다중회사 주요계정 (fnlttMultiAcnt.json, 기업 {len(codes)}개) ===")
    data = fetch_json(
        "fnlttMultiAcnt.json",
        {"corp_code": ",".join(codes), "bsns_year": str(date.today().year - 2),
         "reprt_code": "11011"},
        key,
    )
    print(f"status={data.get('status')} message={data.get('message')}")
    summarize("fnlttMultiAcnt", data.get("list", []))
    save_sample("fnltt_multi_sample.json", data)


def main() -> int:
    key = load_key()
    if not key:
        print("DART_API_KEY가 없습니다.")
        print("1) opendart.fss.or.kr에서 인증키를 발급받으세요 (개인 신청은 즉시 발급).")
        print("2) 프로젝트 루트에 .env 파일을 만들고 아래 한 줄을 넣으세요.")
        print("   DART_API_KEY=발급받은40자리키")
        print("키는 채팅·코드·커밋에 넣지 마세요.")
        return 1
    listed_codes = check_corp_codes(key)
    check_disclosures(key)
    check_financials(key, listed_codes)
    print(f"\n샘플 응답을 {SAMPLE_DIR}에 저장했습니다. 이걸 보고 스키마를 정하면 됩니다.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
