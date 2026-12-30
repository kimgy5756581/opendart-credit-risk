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


def _write_result(job: str, payload: dict) -> str:
    result_dir = os.path.join(LOG_DIR, "run_results")
    os.makedirs(result_dir, exist_ok=True)
    stamp = datetime.now(KST).strftime("%Y%m%d-%H%M%S")
    for name in (f"{job}-{stamp}.json", f"latest-{job}.json"):
        path = os.path.join(result_dir, name)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    return os.path.join(result_dir, f"latest-{job}.json")


def run_job(job: str, now: datetime | None = None,
            check_only: bool = False) -> dict:
    now = now or datetime.now(KST)
    decision = guard(job, now)
    base = {"job": job, "started_at": now.isoformat(timespec="seconds"),
            "guard": decision}
    if check_only:
        return {**base, "status": "check_only"}
    if not decision["allowed"]:
        result = {**base, "status": "skipped_guard",
                  "finished_at": datetime.now(KST).isoformat(timespec="seconds")}
        _write_result(job, result)
        return result
    marker = claim_marker(LOG_DIR, job, now)
    if marker is None:
        result = {**base, "status": "duplicate_skipped",
                  "finished_at": datetime.now(KST).isoformat(timespec="seconds")}
        _write_result(job, result)
        return result
    steps = []
    status = "ok"
    try:
        for argv in JOBS[job]:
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
    except Exception as e:  # 타임아웃 포함: 결과 파일에 남기고 끝낸다
        steps.append({"error": f"{type(e).__name__}: {e}"})
        status = "failed"
    finish_marker(marker, status)
    result = {**base, "status": status, "steps": steps,
              "finished_at": datetime.now(KST).isoformat(timespec="seconds")}
    _write_result(job, result)
    return result


def main() -> int:
    ap = argparse.ArgumentParser(description="가드·중복 방지 포함 운영 실행")
    ap.add_argument("job", choices=sorted(JOBS))
    ap.add_argument("--check-only", action="store_true",
                    help="가드 판정만 출력하고 실행/마커/결과 파일을 만들지 않음")
    ap.add_argument("--now-for-test", default=None,
                    help="테스트 전용 ISO 시각. 운영 크론에서는 쓰지 않는다")
    args = ap.parse_args()
    now = (datetime.fromisoformat(args.now_for_test)
           if args.now_for_test else None)
    if now is not None and now.tzinfo is None:
        now = now.replace(tzinfo=KST)
    result = run_job(args.job, now=now, check_only=args.check_only)
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] in (
        "ok", "skipped_guard", "duplicate_skipped", "check_only") else 1


if __name__ == "__main__":
    raise SystemExit(main())
