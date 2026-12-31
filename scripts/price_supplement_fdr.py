#!/usr/bin/env python3
"""Yahoo 가격 캐시의 빈 종목을 FinanceDataReader 종가로 보완한다.

오픈소스 채택 기록 (2026-12-30 판단):
- FinanceDataReader (https://github.com/FinanceData/FinanceDataReader, MIT)
  채택. 가격 백테스트에서 Yahoo 확보 실패 종목 132개의 종가를 실제로
  채운 실적이 있어, 숨은 보조 스크립트에서 저장소 정식 스크립트로 승격했다.
  단 KRX 상장폐지 목록(StockListing('KRX-DELISTING'))은 이 환경에서
  KRX HTTP 403으로 실패해 라벨 재현율 대조에는 쓰지 않는다.
- 데이터 자체의 저작권은 KRX 등 제공처에 있다. 받은 가격은 캐시에만
  두고 재배포하지 않는다. 종가는 배당 조정 기준이 Yahoo 수정종가와
  다를 수 있어 캐시 파일에 suffix="FDR"로 출처를 남긴다.
"""

import argparse
import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

KST = timezone(timedelta(hours=9))
MANIFEST_NAME = "fdr_manifest.jsonl"


def pairs_sha256(pairs):
    """pairs의 정규 JSON 해시. 원자료 동결·재현 대조용."""
    canonical = json.dumps(pairs, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def fetch_close_pairs(code, start, end, reader=None):
    """종목코드의 일별 종가를 [epoch, close] 쌍 목록으로 반환한다."""
    if reader is None:
        import FinanceDataReader as reader  # 지연 임포트: 테스트에서 주입 가능

    df = reader.DataReader(code, start, end)
    if df is None or len(df) == 0 or "Close" not in df:
        return []
    pairs = []
    for dt, close in zip(df.index, df["Close"]):
        if close is None or close != close or close <= 0:  # NaN/비정상 제외
            continue
        epoch = int(datetime(dt.year, dt.month, dt.day, tzinfo=KST).timestamp())
        pairs.append([epoch, float(close)])
    return pairs


def retroactive_manifest(cache_dir, hashed_at=None):
    """매니페스트 없이 채워진 기존 FDR 캐시에 소급 해시를 남긴다.

    지금 파일에 있는 pairs의 해시·행수·실제 구간은 확정할 수 있지만,
    원래 받은 시각과 그때 쓴 FDR 버전, 요청 구간은 파일에 없어 복원할 수
    없다. 그 셋은 null과 "unrecoverable"로 명시해, 소급 기록이 실제
    수집 기록인 것처럼 읽히지 않게 한다. hashed_at은 해시를 만든 시각일
    뿐 받은 시각이 아니다. 같은 종목·같은 해시가 이미 있으면 다시 쓰지
    않는다. 새로 쓴 줄 수를 반환한다.
    """
    cache = Path(cache_dir)
    manifest = cache / MANIFEST_NAME
    existing = set()
    if manifest.exists():
        for line in manifest.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            rec = json.loads(line)
            existing.add((rec.get("code"), rec.get("pairs_sha256")))
    if hashed_at is None:
        hashed_at = datetime.now(KST).isoformat(timespec="seconds")
    written = 0
    for cf in sorted(cache.glob("*.json")):
        data = json.loads(cf.read_text(encoding="utf-8"))
        if data.get("suffix") != "FDR" or not data.get("pairs"):
            continue
        pairs = data["pairs"]
        digest = pairs_sha256(pairs)
        if (data["code"], digest) in existing:
            continue
        record = {
            "code": data["code"],
            "source": "FinanceDataReader",
            "manifest_type": "retroactive_hash",
            "cache_file": cf.name,
            "fdr_version": None,
            "fdr_version_status": "unrecoverable",
            "start": None,
            "end": None,
            "requested_range_status": "unrecoverable",
            "rows": len(pairs),
            "first_epoch": pairs[0][0],
            "last_epoch": pairs[-1][0],
            "pairs_sha256": digest,
            "file_sha256": hashlib.sha256(cf.read_bytes()).hexdigest(),
            "fetched_at": None,
            "fetched_at_status": "unrecoverable",
            "hashed_at": hashed_at,
        }
        with manifest.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        existing.add((data["code"], digest))
        written += 1
    print(f"retroactive_manifest_written={written}")
    return written


def supplement_cache(cache_dir, start, end, reader=None, limit=None):
    """캐시에서 pairs가 빈 종목만 골라 FDR 종가로 채운다. 채운 수를 반환."""
    cache = Path(cache_dir)
    if reader is None:
        import FinanceDataReader as reader  # 버전 기록까지 같은 모듈로
    missing = []
    for cf in sorted(cache.glob("*.json")):
        data = json.loads(cf.read_text(encoding="utf-8"))
        if not data.get("pairs"):
            missing.append((cf, data["code"]))
    if limit:
        missing = missing[:limit]
    filled = 0
    for cf, code in missing:
        try:
            pairs = fetch_close_pairs(code, start, end, reader=reader)
        except Exception as exc:  # 한 종목 실패가 전체를 멈추지 않는다
            print(code, "err", type(exc).__name__, flush=True)
            continue
        if not pairs:
            print(code, "empty", flush=True)
            continue
        cf.write_text(
            json.dumps({"code": code, "suffix": "FDR", "pairs": pairs}),
            encoding="utf-8",
        )
        # 재현성 기록: 어떤 버전으로 언제 어떤 구간을 받아 해시가 무엇인지.
        # 캐시 폴더 안 .jsonl이라 위 *.json 스캔에 다시 걸리지 않는다.
        record = {
            "code": code,
            "source": "FinanceDataReader",
            "fdr_version": getattr(reader, "__version__", "unknown")
            if reader is not None
            else "unknown",
            "start": start,
            "end": end,
            "rows": len(pairs),
            "first_epoch": pairs[0][0],
            "last_epoch": pairs[-1][0],
            "pairs_sha256": pairs_sha256(pairs),
            "fetched_at": datetime.now(KST).isoformat(timespec="seconds"),
        }
        with (cache / MANIFEST_NAME).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        filled += 1
        print(code, "filled", len(pairs), flush=True)
    print(f"filled={filled}/{len(missing)}")
    return filled


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", required=True, help="가격 캐시 폴더")
    parser.add_argument("--start", default="2021-01-01")
    parser.add_argument("--end", default="2026-12-29")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument(
        "--retroactive-manifest",
        action="store_true",
        help="기존 FDR 캐시에 소급 해시만 남긴다(네트워크·주문 없음)",
    )
    args = parser.parse_args()
    if args.retroactive_manifest:
        retroactive_manifest(args.cache)
        return
    supplement_cache(args.cache, args.start, args.end, limit=args.limit)


if __name__ == "__main__":
    main()
