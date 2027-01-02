"""거래일·장시간 가드와 중복 실행 방지 마커.

크론이 밤·주말·휴장일에 헛돌거나, SSH가 끊긴 뒤 재실행으로
주문이 중복되는 것을 막는 층이다. 주문 판단은 하지 않는다.

- 휴장일 목록은 KRX 공지 기준 수동 목록이다. 연 1회(연말) 다음 해
  목록을 KRX 휴장일 공지와 대조해 갱신해야 한다. 목록에 없는 연도는
  평일 기준으로만 판단하고 결과에 holiday_list_missing=True를 남긴다.
- 마커는 logs/run_markers/<job>-<slot>.json을 O_EXCL로 만들어
  같은 슬롯의 두 번째 실행을 막는다. 실패한 실행의 마커도 남는다:
  주문이 나갔는지 확인하기 전에는 지우지 않는다.
"""
from __future__ import annotations

import argparse
import json
import os
from datetime import datetime, time, timedelta, timezone

KST = timezone(timedelta(hours=9))

# KRX 휴장일(주말 제외). 연말에 다음 해 공지와 대조해 갱신할 것.
KRX_HOLIDAYS = {
    2026: {
        "2026-01-01",  # 신정
        "2026-02-16", "2026-02-17", "2026-02-18",  # 설날
        "2026-03-02",  # 삼일절 대체
        "2026-05-01",  # 근로자의 날
        "2026-05-05",  # 어린이날
        "2026-05-25",  # 부처님오신날 대체
        "2026-06-03",  # 지방선거
        "2026-07-17",  # 제헌절
        "2026-08-17",  # 광복절 대체
        "2026-09-24", "2026-09-25",  # 추석
        "2026-10-05",  # 개천절 대체
        "2026-10-09",  # 한글날
        "2026-12-25",  # 성탄절
        "2026-12-31",  # 연말 휴장
    },
    2027: {
        "2027-01-01",
        "2027-02-08", "2027-02-09",  # 설날 연휴·대체 (KRX 대조 2026-12-31)
        "2027-03-01",
        "2027-05-05",
        "2027-05-13",  # 부처님오신날
        "2027-05-03",  # 노동절 대체 (KRX 대조 2026-12-31)
        "2027-07-19",  # 제헌절 대체
        "2027-08-16",  # 광복절 대체
        "2027-09-14", "2027-09-15", "2027-09-16",  # 추석
        "2027-10-04",  # 개천절 대체
        "2027-10-11",  # 한글날 대체
        "2027-12-27",  # 성탄절 대체
        "2027-12-31",
    },
}

# 모드별 허용 시간대(KST). daily는 아침 계획, intraday는 실행 창
# (10:00~15:20)을 감싸되 긴급 매도 감시를 위해 장 시작부터 허용,
# close는 강제 실행 구간(15:00~15:20) 직후까지만 허용한다.
MODE_WINDOWS = {
    "daily": (time(9, 0), time(10, 30)),
    "intraday": (time(9, 0), time(15, 30)),
    "close": (time(14, 50), time(15, 30)),
    "any": (time(0, 0), time(23, 59, 59)),
}


def is_trading_day(day) -> tuple[bool, bool]:
    """(거래일 여부, 휴장일 목록 없음 여부)."""
    if day.weekday() >= 5:
        return False, False
    holidays = KRX_HOLIDAYS.get(day.year)
    if holidays is None:
        return True, True
    return day.isoformat() not in holidays, False


def _to_kst(now: datetime) -> datetime:
    if now.tzinfo is None:
        now = now.replace(tzinfo=KST)
    return now.astimezone(KST)


def guard(mode: str, now: datetime | None = None) -> dict:
    """실행해도 되는지 판정한다. 주문/기록은 하지 않는다."""
    if mode not in MODE_WINDOWS:
        raise ValueError(f"알 수 없는 모드: {mode!r}")
    now = _to_kst(now or datetime.now(KST))
    trading, list_missing = is_trading_day(now.date())
    start, end = MODE_WINDOWS[mode]
    # 개장식 날은 정규장이 늦게 열린다. 주문을 낼 수 있는 모든
    # 모드(daily 매도 포함)에 적용한다.
    late_open = {"2027-01-04": time(10, 0)}
    if mode != "any" and now.date().isoformat() in late_open:
        start = max(start, late_open[now.date().isoformat()])
    in_window = start <= now.time() <= end
    if mode == "any":
        allowed, reason = True, "any 모드"
    elif not trading:
        allowed, reason = False, "주말/휴장일"
    elif not in_window:
        allowed, reason = False, f"장시간 밖({mode} 허용 {start}~{end})"
    else:
        allowed, reason = True, "거래일·장시간"
    return {
        "allowed": allowed,
        "reason": reason,
        "mode": mode,
        "now_kst": now.isoformat(timespec="seconds"),
        "trading_day": trading,
        "holiday_list_missing": list_missing,
    }


def slot_for(mode: str, now: datetime) -> str:
    """중복 방지 슬롯. intraday는 시간 단위, 나머지는 날짜 단위.

    슬롯은 KST 기준이다. UTC 등 다른 시간대의 aware datetime이
    들어와도 같은 순간이면 같은 슬롯이어야 중복 방지가 성립한다.
    """
    now = _to_kst(now)
    if mode == "intraday":
        return now.strftime("%Y%m%d-%H")
    return now.strftime("%Y%m%d")


def claim_marker(log_dir: str, mode: str, now: datetime) -> str | None:
    """마커를 원자적으로 만든다. 이미 있으면 None(중복 실행)."""
    now = _to_kst(now)
    marker_dir = os.path.join(log_dir, "run_markers")
    os.makedirs(marker_dir, exist_ok=True)
    path = os.path.join(marker_dir, f"{mode}-{slot_for(mode, now)}.json")
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return None
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"mode": mode, "slot": slot_for(mode, now),
                       "claimed_at": now.isoformat(timespec="seconds"),
                       "status": "running"}, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
    except BaseException:
        # 아직 아무것도 실행하지 않았으므로, 깨진 마커가 슬롯을
        # 영구히 막지 않게 우리가 만든 파일만 지우고 다시 던진다.
        try:
            os.unlink(path)
        except OSError:
            pass
        raise
    return path


def finish_marker(path: str | None, status: str) -> None:
    if not path:
        return
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    data["status"] = status
    data["finished_at"] = datetime.now(KST).isoformat(timespec="seconds")
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def main() -> int:
    ap = argparse.ArgumentParser(description="거래일·장시간 가드 확인")
    ap.add_argument("command", choices=["check"])
    ap.add_argument("--mode", default="intraday",
                    choices=sorted(MODE_WINDOWS))
    ap.add_argument("--now-for-test", default=None,
                    help="테스트 전용 ISO 시각. 운영 크론에서는 쓰지 않는다")
    args = ap.parse_args()
    now = (datetime.fromisoformat(args.now_for_test)
           if args.now_for_test else None)
    result = guard(args.mode, now)
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["allowed"] else 3


if __name__ == "__main__":
    raise SystemExit(main())
