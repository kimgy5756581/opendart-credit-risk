"""크론 실행 진입점: 가드 → 중복 마커 → 실행 → 결과 파일.

SSH 세션에 묶인 직접 실행은 연결이 끊기면 프로세스가 죽거나,
살아남았는지 몰라 재실행하다 주문이 중복될 수 있다. 그래서
크론은 run_detached.ps1(Win32_Process.Create)로 이 스크립트를
분리 프로세스로 띄우고, 결과는 logs/run_results/latest-<job>.json
파일로 확인한다. 연결이 끊겨도 실행은 계속되고, 재연결 후
결과 파일만 읽으면 된다. 같은 슬롯 재실행은 마커가 막는다.

실계좌 주문은 기존 코드에서 막혀 있고, 여기서도 모의 플래그
(--execute는 모의 주문 실행)만 넘긴다. 규칙·유니버스는 바꾸지
않는다: 후보 깔때기(유동성 핵심/숨은 진주 각 하루 1종목, 관심
급증 감시 전용), 최대 보유 20종목·종목당 5%, 계정 초기화
(ACCOUNT_EPOCH 2026-12-30 11:50 KST) 전 기록 무시 규칙은
daily_run/intraday_check 내부 규칙 그대로다.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ops_guard import KST, claim_marker, finish_marker, guard  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
LOG_DIR = os.path.join(HERE, "logs")

JOBS = {
    # 아침: 매도만 실제 실행, 매수는 계획 파일로(장중 실행 창에서 실행)
    "daily": [["daily_run.py", "--skip-held", "--plan-only", "--execute"],
              ["export_ops.py"]],
    # 장중: 긴급 매도 + 실행 창(10:00~15:20) 계획 매수
    "intraday": [["intraday_check.py", "--execute"]],
    # 마감 전: 미실행 계획 강제 실행 구간 + 운영 요약 내보내기
    "close": [["intraday_check.py", "--execute"],
              ["export_ops.py"]],
}


def _write_result(job: str, payload: dict,
                  update_latest: bool = True) -> str:
    result_dir = os.path.join(LOG_DIR, "run_results")
    os.makedirs(result_dir, exist_ok=True)
    stamp = datetime.now(KST).strftime("%Y%m%d-%H%M%S-%f")
    names = [f"{job}-{stamp}-{os.getpid()}.json"]
    if update_latest:
        names.append(f"latest-{job}.json")
    for name in names:
        path = os.path.join(result_dir, name)
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    return os.path.join(result_dir, f"latest-{job}.json")


def _safe_write_result(job: str, payload: dict,
                       update_latest: bool = True) -> None:
    """결과 파일 쓰기 실패가 실행 결과 자체를 가리지 않게 한다."""
    try:
        _write_result(job, payload, update_latest=update_latest)
    except OSError as e:
        payload["result_write_error"] = f"{type(e).__name__}: {e}"


def _acquire_exec_lock():
    """작업·슬롯과 무관한 전역 실행 잠금(비차단). 못 잡으면 None.

    슬롯 마커는 같은 작업·같은 슬롯만 막는다. daily×intraday,
    intraday×close, 시간 경계를 넘긴 실행이 겹치면 --execute
    자식이 동시에 둘 돌 수 있어, OS 파일 잠금으로 하나만 허용한다.
    프로세스가 죽으면 잠금은 자동으로 풀린다.
    """
    lock_dir = os.path.join(LOG_DIR, "run_markers")
    os.makedirs(lock_dir, exist_ok=True)
    f = open(os.path.join(lock_dir, "execute.lock"), "a+")
    try:
        try:
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        except ImportError:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    return f


def _unresolved_timeouts(log_dir: str) -> list[str]:
    """주문 여부 불명(timeout_unknown) 마커 중 미대조 목록.

    사람이 브로커 주문·체결 조회로 대조한 뒤 <마커>.ack 파일을
    만들기 전까지, 어떤 작업도 --execute를 시작하지 않는다.
    긴급 매도도 함께 막히는 트레이드오프가 있으나, 불명 상태의
    중복 주문보다 안전 방향이다.
    """
    marker_dir = os.path.join(log_dir, "run_markers")
    if not os.path.isdir(marker_dir):
        return []
    out = []
    for name in sorted(os.listdir(marker_dir)):
        path = os.path.join(marker_dir, name)
        if not name.endswith(".json") or os.path.exists(path + ".ack"):
            continue
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get(
                "status") == "timeout_unknown":
            out.append(name)
    return out


def run_job(job: str, now: datetime | None = None,
            check_only: bool = False) -> dict:
    if job not in JOBS:
        raise ValueError(f"알 수 없는 작업: {job!r}")
    now = now or datetime.now(KST)
    if now.tzinfo is None:
        now = now.replace(tzinfo=KST)
    now = now.astimezone(KST)
    decision = guard(job, now)
    base = {"job": job, "started_at": now.isoformat(timespec="seconds"),
            "guard": decision}
    if check_only:
        return {**base, "status": "check_only"}
    if not decision["allowed"]:
        result = {**base, "status": "skipped_guard",
                  "finished_at": datetime.now(KST).isoformat(timespec="seconds")}
        # 건너뛴 실행이 직전 실제 실행의 latest를 덮으면, 운영자가
        # "아직 안 돌았다"고 오해해 수동 재실행할 수 있다.
        _safe_write_result(job, result, update_latest=False)
        return result
    exec_lock = _acquire_exec_lock()
    if exec_lock is None:
        # 다른 작업이 실행 중이다. 슬롯 마커를 만들지 않아
        # 같은 슬롯의 다음 크론이 다시 시도할 수 있다.
        result = {**base, "status": "busy_skipped",
                  "finished_at": datetime.now(KST).isoformat(timespec="seconds")}
        _safe_write_result(job, result, update_latest=False)
        return result
    pending = _unresolved_timeouts(LOG_DIR)
    if pending:
        result = {**base, "status": "blocked_unknown",
                  "pending": pending,
                  "finished_at": datetime.now(KST).isoformat(timespec="seconds")}
        _safe_write_result(job, result, update_latest=False)
        exec_lock.close()
        return result
    try:
        marker = claim_marker(LOG_DIR, job, now)
    except BaseException:
        exec_lock.close()
        raise
    if marker is None:
        result = {**base, "status": "duplicate_skipped",
                  "finished_at": datetime.now(KST).isoformat(timespec="seconds")}
        _safe_write_result(job, result, update_latest=False)
        exec_lock.close()
        return result
    steps = []
    status = "ok"
    current_argv = None
    try:
        for argv in JOBS[job]:
            current_argv = argv
            proc = subprocess.run(
                [sys.executable, os.path.join(HERE, argv[0]), *argv[1:]],
                cwd=os.path.dirname(HERE), capture_output=True,
                text=True, encoding="utf-8", errors="replace",
                timeout=1800)
            steps.append({
                "argv": argv, "returncode": proc.returncode,
                "stdout_tail": (proc.stdout or "")[-4000:],
                "stderr_tail": (proc.stderr or "")[-2000:],
            })
            if proc.returncode != 0:
                status = "failed"
                break
    except subprocess.TimeoutExpired as e:
        # 자식은 subprocess.run이 죽이지만, 주문이 나갔는지는 모른다.
        # 마커를 남겨 같은 슬롯 재실행을 막고, 부분 출력을 보존한다.
        def _tail(v) -> str:
            if v is None:
                return ""
            if isinstance(v, bytes):
                v = v.decode("utf-8", errors="replace")
            return v[-4000:]
        steps.append({"argv": current_argv,
                      "error": f"TimeoutExpired: {e}",
                      "stdout_tail": _tail(e.stdout),
                      "stderr_tail": _tail(e.stderr)})
        if current_argv and current_argv[0] == "export_ops.py":
            # 내보내기 타임아웃은 주문 여부와 무관하다.
            status = "export_timeout"
        else:
            # 주문이 나갔는지 불명이다. 일반 실패와 구분해 대조
            # 대상으로 표시하고, 대조(.ack) 전까지 재진입을 막는다.
            status = "timeout_unknown"
    except Exception as e:
        steps.append({"error": f"{type(e).__name__}: {e}"})
        status = "failed"
    result = {**base, "status": status, "steps": steps,
              "finished_at": datetime.now(KST).isoformat(timespec="seconds")}
    try:
        finish_marker(marker, status)
    except OSError as e:
        result["marker_finish_error"] = f"{type(e).__name__}: {e}"
    _safe_write_result(job, result)
    exec_lock.close()
    return result


def main() -> int:
    ap = argparse.ArgumentParser(description="가드·중복 방지 포함 운영 실행")
    ap.add_argument("job", choices=sorted(JOBS))
    ap.add_argument("--check-only", action="store_true",
                    help="가드 판정만 출력하고 실행/마커/결과 파일을 만들지 않음")
    ap.add_argument("--now-for-test", default=None,
                    help="테스트 전용 ISO 시각. 운영 크론에서는 쓰지 않는다")
    args = ap.parse_args()
    if args.now_for_test is not None and not args.check_only:
        # 가상 시각으로 가드·슬롯을 우회해 실제 실행에 들어가는
        # 경로를 막는다. 테스트 시각은 판정 확인 전용이다.
        ap.error("--now-for-test는 --check-only와 함께만 쓸 수 있다")
    now = (datetime.fromisoformat(args.now_for_test)
           if args.now_for_test else None)
    if now is not None and now.tzinfo is None:
        now = now.replace(tzinfo=KST)
    result = run_job(args.job, now=now, check_only=args.check_only)
    print(json.dumps(result, ensure_ascii=False))
    if result.get("result_write_error") or result.get(
            "marker_finish_error"):
        # 실행 자체와 기록 장애를 구분하되, 기록이 안 남았으면
        # 운영 확인이 불가능하므로 비정상 종료로 알린다.
        return 1
    return 0 if result["status"] in (
        "ok", "skipped_guard", "duplicate_skipped", "check_only") else 1


if __name__ == "__main__":
    raise SystemExit(main())
