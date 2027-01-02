"""주문 접수와 체결을 분리하는 원장 필드.

키움 주문 API의 return_code=0은 주문이 접수됐다는 뜻이지 체결됐다는
뜻이 아니다. 시장가 주문도 부분 체결·미체결이 가능하므로, 접수
응답만으로 filled 수량이나 체결가를 지어내지 않는다. 체결 확인
조회가 붙기 전까지 fill_status는 unconfirmed로 남고, 중복 주문
방지는 접수 사실(order_accepted/ordered/sold)을 기준으로 한다.

분류는 엄격한 3분류다(2027-01-01 order_ledger 감사 A'):
- accepted: return_code가 int 0 또는 문자열 "0"일 때만.
- rejected: 미접수 의미가 실응답으로 검증된 코드일 때만.
  아직 검증된 비0 코드가 없어 집합은 비어 있다. 모의 실응답
  로그에서 확인된 코드만 여기에 추가한다.
- unknown: 그 외 전부. 코드 없음·None·""·"00"·" 0"·0.0·False,
  의미 미검증 비0 코드, ord_no가 있는데 비0인 모순 응답,
  dict 아닌 응답은 거부로 단정하지 않는다. 접수됐는데 거부로
  기록되면 재진입 금지 누락과 현금 재사용이 생기기 때문이다.
return_msg는 분류에 쓰지 않고 원문만 저장한다.
"""
from __future__ import annotations

import json
import os
import re
import math
import stat
import time as _time
import uuid
from contextlib import contextmanager
from datetime import datetime

# 미접수(거부) 의미가 실응답으로 검증된 return_code 집합.
# 검증 전에는 비워 둔다: 비0 코드는 전부 unknown으로 남는다.
VERIFIED_REJECTED_RETURN_CODES: frozenset = frozenset()


def _ord_no_of(resp) -> str | None:
    if not isinstance(resp, dict):
        return None
    ord_no = resp.get("ord_no")
    if ord_no is None or ord_no == "":
        return None
    return str(ord_no)


def not_submitted_fields(side: str) -> dict:
    return {
        "order_side": side,
        "order_submitted": False,
        "order_accepted": False,
        "fill_status": "not_submitted",
        "filled_qty": None,
        "fill_price_krw": None,
        "fill_confirmed_at": None,
        "ledger_stage": "not_submitted",
        "reconciliation_required": False,
        "classify_reason": "not_submitted",
        "return_code_raw": None,
        "return_msg": None,
        "ord_no": None,
        "ord_no_missing": True,
    }


def acceptance_fields(resp, side: str) -> dict:
    """주문 응답을 accepted/rejected/unknown 중 하나로 분류한다."""
    ord_no = _ord_no_of(resp)
    if not isinstance(resp, dict):
        accepted = None
        reason = "response_not_dict"
        rc_raw = None
        return_msg = None
    else:
        rc = resp.get("return_code")
        rc_raw = repr(rc)
        return_msg = resp.get("return_msg")
        if (type(rc) is int and rc == 0) or rc == "0":
            accepted = True
            reason = "return_code_zero"
        elif type(rc) in (int, str) and rc in VERIFIED_REJECTED_RETURN_CODES and ord_no is None:
            accepted = False
            reason = "verified_rejected_code"
        elif ord_no is not None:
            # 주문번호가 있는데 성공 코드가 아니다. 접수됐을 수
            # 있으므로 거부로 단정하지 않는다.
            accepted = None
            reason = "ord_no_without_success_code"
        else:
            accepted = None
            reason = "unverified_return_code"
    return {
        "order_side": side,
        "order_submitted": True,
        "order_accepted": accepted,
        # 접수 응답에는 체결 수량/가격이 없다. 확인 전까지 모른다.
        "fill_status": ("unconfirmed" if accepted is True
                        else "rejected" if accepted is False
                        else "unknown"),
        "filled_qty": None,
        "fill_price_krw": None,
        "fill_confirmed_at": None,
        "ledger_stage": ("accepted_unconfirmed" if accepted is True
                         else "rejected" if accepted is False
                         else "submission_unknown"),
        # 불명 주문은 잔고만으로 자동 해제하지 않는다. 접수 후
        # 미체결과 미접수가 같은 잔고로 보이기 때문이다. 주문·체결
        # 내역 대조나 수동 확인(reconciliation 기록)으로만 푼다.
        "reconciliation_required": accepted is None,
        "classify_reason": reason,
        "return_code_raw": rc_raw,
        "return_msg": return_msg,
        "ord_no": ord_no,
        "ord_no_missing": ord_no is None,
    }


def unknown_fields(side: str) -> dict:
    """응답을 못 받아 접수 여부 자체를 모르는 경우."""
    return {
        "order_side": side,
        "order_submitted": True,
        "order_accepted": None,
        "fill_status": "unknown",
        "filled_qty": None,
        "fill_price_krw": None,
        "fill_confirmed_at": None,
        "ledger_stage": "submission_unknown",
        "reconciliation_required": True,
        "classify_reason": "no_response",
        "return_code_raw": None,
        "return_msg": None,
        "ord_no": None,
        "ord_no_missing": True,
    }


def is_unknown_submission(record, side: str | None = None) -> bool:
    """제출됐으나 접수 여부가 불명인 기록인가(소비자 공통 조건).

    sell_status 같은 표시 문자열이 아니라 원장 필드로 판정한다.
    return_msg가 있는 불명 케이스를 표시 조건은 놓친다(감사 B').
    """
    if not isinstance(record, dict):
        return False
    if side is not None and record.get("order_side") != side:
        return False
    return (record.get("order_submitted") is True
            and record.get("order_accepted") is None)


def is_suspected_misclassified(record, side: str | None = None) -> bool:
    """옛 분류로 거부 기록됐지만 ord_no가 있어 오분류 의심인 기록."""
    if not isinstance(record, dict):
        return False
    if side is not None and record.get("order_side") != side:
        return False
    return (record.get("order_submitted") is True
            and record.get("order_accepted") is False
            and bool(record.get("ord_no")))


def needs_reconciliation(record, side: str | None = None) -> bool:
    """대조 전까지 보류해야 하는 제출 기록인가."""
    return (is_unknown_submission(record, side)
            or is_suspected_misclassified(record, side))


def is_reconciliation_resolution(record) -> bool:
    """수동/내역 대조로 불명 주문을 해제한 기록인가.

    자동 해제는 없다. 대조를 마친 사람이 record_type=
    "reconciliation", reconciliation_resolved=True 기록을 로그에
    남길 때만 보류가 풀린다. stock_code·order_side·
    reconciliation_outcome(accepted/not_submitted/rejected)이
    모두 있어야 하며, 쪽이 없거나 결과가 없으면 해제하지 않는다
    (매수 대조가 sev3 매도 보류까지 지우는 교차 해제 방지,
    2027-01-01 재검수 H2/H3). trigger_key는 범위를 좁힌다.
    거절·미제출 대조에 주문번호가 있으면 해제하지 않는다
    (2027-01-01 챗지피티 최종 M7): 대조 기록을 만드는 코드가
    없어 사람이 수동으로 남기는 기록이고, 주문번호를 참고용으로
    넣는 설계가 코드 어디에도 없다. 주문번호는 다른 모든 곳에서
    접수 증거이므로(acceptance_fields·
    is_suspected_misclassified), 거절·미제출 확정과 양립할 수
    없어 불명으로 남긴다. 접수 확인(accepted) 대조의 주문번호는
    모순이 아니라 그대로 유효하다.
    """
    if not isinstance(record, dict):
        return False
    outcome = record.get("reconciliation_outcome")
    if outcome in ("not_submitted", "rejected") \
            and record.get("ord_no"):
        return False
    return (record.get("record_type") == "reconciliation"
            and record.get("reconciliation_resolved") is True
            and record.get("order_side") in ("buy", "sell")
            and outcome in ("accepted", "not_submitted", "rejected"))


# --- 주문 전 의도 기록(intent pre-persist, 2027-01-01) ---
# 매도 기록은 실행 끝에 한 번에 append되므로, 주문 전송 뒤 프로세스가
# 죽으면 기록 자체가 사라져 중복 매도·재진입 금지 누락이 생긴다.
# 주문 직전에 의도 기록 한 줄을 먼저 fsync로 남기고, 결과 기록이
# 같은 intent_id로 짝지어지지 않은 의도는 "제출됐을 수 있음"으로
# 취급해 대조 보류에 넣는다. 의도 기록을 못 남기면 주문하지 않는다
# (fail-closed). 매수는 계획 파일 ordering 선저장이 같은 역할을 한다.

def new_intent_id() -> str:
    return uuid.uuid4().hex


def intent_fields(side: str, intent_id: str) -> dict:
    """주문 직전에 남기는 의도 기록의 원장 필드.

    order_submitted=True는 "이미 제출했다"가 아니라 "제출됐을 수
    있다"는 뜻이다. 의도 기록과 실제 제출 사이에서 죽어도 같은
    보류가 걸려야 하기 때문이다.
    """
    return {
        "record_type": "order_intent",
        "intent_id": intent_id,
        "order_side": side,
        "order_submitted": True,
        "order_accepted": None,
        "fill_status": "unknown",
        "filled_qty": None,
        "fill_price_krw": None,
        "fill_confirmed_at": None,
        "ledger_stage": "intent_persisted",
        "reconciliation_required": True,
        "classify_reason": "intent_without_outcome",
        "return_code_raw": None,
        "return_msg": None,
        "ord_no": None,
        "ord_no_missing": True,
        "sold": False,
        "ordered": False,
    }


def is_order_intent(record) -> bool:
    return (isinstance(record, dict)
            and record.get("record_type") == "order_intent"
            and bool(record.get("intent_id")))


def is_valid_outcome(intent: dict, record: dict) -> bool:
    """intent와 짝지을 수 있는 결과 기록인가.

    종목·방향이 일치하고, 실제 주문 결과 기록(ledger_stage 보유)이거나
    유효한 대조 기록이어야 한다. 반대 방향 대조가 sev3 매도 보류를
    지우는 교차 해제를 막는다(2027-01-01 재검수 H2).
    """
    if record.get("stock_code") != intent.get("stock_code"):
        return False
    if record.get("order_side") != intent.get("order_side"):
        return False
    if record.get("record_type") == "reconciliation":
        return is_reconciliation_resolution(record)
    return (record.get("record_type") in ("sell", "intraday",
                                          "execution", "decision")
            and bool(record.get("ledger_stage"))
            and record.get("order_submitted") is True)


def outcome_intent_ids(records) -> set:
    """검증된 결과 기록이 짝지어진 intent_id 집합.

    결과 자체가 불명이면 그 기록이 따로 보류를 만든다. 같은 ID에
    서로 충돌하는 결과가 여럿이면 짝짓지 않는다(보류 유지).
    """
    intents = {}
    outcomes = {}
    for r in records:
        if not isinstance(r, dict) or not r.get("intent_id"):
            continue
        if is_order_intent(r):
            intents.setdefault(r["intent_id"], r)
        else:
            outcomes.setdefault(r["intent_id"], []).append(r)
    paired = set()
    for intent_id, intent in intents.items():
        valid = [r for r in outcomes.get(intent_id, [])
                 if is_valid_outcome(intent, r)]
        if not valid:
            continue
        # 불명(unknown)은 확정 판정이 아니다. 불명 뒤 대조로
        # 확정되는 정상 전이를 충돌로 보지 않는다(재검수 H7).
        verdicts = set()
        for r in valid:
            if r.get("reconciliation_outcome") == "accepted":
                verdicts.add(True)
            elif r.get("reconciliation_outcome") in (
                    "not_submitted", "rejected"):
                verdicts.add(False)
            elif r.get("order_accepted") in (True, False):
                verdicts.add(r["order_accepted"])
        if len(verdicts) <= 1:
            paired.add(intent_id)
    return paired


def intent_by_id(records) -> dict:
    return {r["intent_id"]: r for r in records
            if is_order_intent(r)}


def sanitize_nonfinite(value):
    """비유한 float를 None으로 바꾼 사본(표준 JSON 보장).

    결과 기록의 부가 float(NaN 등) 때문에 즉시 기록이 거부돼
    짝 없는 의도 보류가 생기는 것을 막는다(클로드·챗지피티
    검수 M2). 핵심 필드 검증은 호출자 몫이다.
    """
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: sanitize_nonfinite(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [sanitize_nonfinite(v) for v in value]
    return value


def _valid_intent_record(record) -> bool:
    """의도/결과 기록으로 읽힐 수 있는 모양인가.

    append 성공만으로 주문을 허용하므로, 독자가 의도로 읽지
    못하는 기록(목록, intent_id 없음, 방향 없음)을 썼다고
    성공을 돌려주면 write-ahead가 없는 것과 같다
    (2027-01-01 write-ahead 감사).
    """
    if not isinstance(record, dict):
        return False
    if not isinstance(record.get("intent_id"), str) \
            or not record["intent_id"]:
        return False
    if not isinstance(record.get("stock_code"), str) \
            or not record["stock_code"]:
        return False
    if record.get("order_side") not in ("buy", "sell"):
        return False
    # 독자의 epoch 필터(run_at/date)가 버리는 기록은 보류가
    # 생기지 않는다(클로드 검수 H3).
    if not (record.get("run_at") or record.get("date")):
        return False
    if record.get("record_type") == "order_intent":
        return (record.get("order_submitted") is True
                and record.get("order_accepted") is None)
    return (bool(record.get("ledger_stage"))
            and record.get("order_submitted") is True)


def _fsync_dir(path: str) -> None:
    """새 파일/rename의 디렉터리 항목까지 내구화한다(POSIX).

    Windows는 디렉터리 fd fsync가 없어 파일 fsync까지만 한다.
    """
    if os.name == "nt":
        return
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def append_order_intent(log_dir: str | None, filename: str,
                        record: dict) -> bool:
    """의도/결과 기록 한 줄을 로그에 즉시 append하고 fsync한다.

    실패하면 False. 호출자는 주문하지 않아야 한다. 쓰기는
    log_append_lock 안에서 한다: 실행 끝 일괄 append
    (daily_run._append_jsonl_records)와 같은 파일을 쓰므로,
    Windows에서 append 한 번 쓰기가 원자적이라는 보장이 없어
    두 쓰기가 섞이면 깨진 행이 생기고 strict 재확인이 이후
    주문을 전부 보류한다(클로드 최종 재검수 운영 확인 4).
    잠금 순서는 order_submit_lock -> log_append_lock 한
    방향뿐이고, 일괄 append는 log_append_lock만 잡으므로
    순환 대기는 없다. 이 함수는 log_append_lock 안에서 다시
    호출되지 않는다(재진입 불가 잠금).

    파일명은 decisions-/intraday-YYYYMMDD.jsonl만 허용한다:
    경로 탈출로 독자가 못 보는 곳에 쓰면 성공으로 돌려줘도
    보류가 생기지 않는다. 심볼릭 링크·비정규 파일도 거부하고
    (O_NOFOLLOW+정규 파일 확인), 쓴 뒤 마지막 줄을 다시 읽어
    같은 intent_id로 파싱되는지 확인한 뒤에만 True다.
    NaN/Infinity는 표준 JSON이 아니라 거부한다.
    """
    if not log_dir or not _valid_intent_record(record):
        return False
    if log_file_date(filename) is None:
        return False
    try:
        line = json.dumps(sanitize_nonfinite(record),
                          ensure_ascii=False,
                          allow_nan=False)
    except (TypeError, ValueError):
        return False
    try:
        os.makedirs(log_dir, exist_ok=True)
        path = os.path.join(log_dir, filename)
        with log_append_lock(log_dir):
            if os.path.islink(path):
                return False
            existed = os.path.lexists(path)
            prefix = ""
            if existed and os.path.getsize(path) > 0:
                with open(path, "rb") as fh:
                    fh.seek(-1, os.SEEK_END)
                    if fh.read(1) != b"\n":
                        prefix = "\n"
            fd = os.open(path, os.O_WRONLY | os.O_CREAT
                         | os.O_APPEND
                         | getattr(os, "O_NOFOLLOW", 0), 0o644)
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    return False
                payload = (prefix + line + "\n").encode("utf-8")
                view = payload
                while view:
                    written = os.write(fd, view)
                    if written <= 0:
                        return False
                    view = view[written:]
                os.fsync(fd)
            finally:
                os.close(fd)
            if not existed:
                _fsync_dir(log_dir)
            # 읽기 재확인: 쓴 줄이 독자에게 같은 의도로 보이는지
            # 잠금 안에서 확인한다. 마지막 줄이 우리 줄이 아니면
            # 성공으로 치지 않는다.
            with open(path, "rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                fh.seek(max(0, size - len(line.encode("utf-8")) - 2))
                tail = fh.read()
            last = [ln for ln in tail.split(b"\n") if ln.strip()]
            if not last:
                return False
            parsed = json.loads(last[-1])
            if not isinstance(parsed, dict) \
                    or parsed.get("intent_id") != record["intent_id"] \
                    or parsed.get("stock_code") != record["stock_code"] \
                    or parsed.get("order_side") != record["order_side"]:
                return False
    except (OSError, TypeError, ValueError,
            LogAppendLockUnavailable):
        return False
    return True


_LOG_FILE_RE = re.compile(
    r"(?:decisions|intraday)-([0-9]{8})\.jsonl")


def log_file_date(name: str) -> str | None:
    """decisions-/intraday-YYYYMMDD.jsonl 파일명 날짜(ISO).

    형식이 정확히 맞고 달력상 유효한 날짜일 때만 돌려준다.
    그 밖(decisions-abc.jsonl, 20261340 같은 무효 날짜,
    접미사가 붙은 이름)은 None이라 호출자가 날짜 판정 불가로
    보고 기존 strict 정책을 유지한다.
    """
    match = _LOG_FILE_RE.fullmatch(name or "")
    if not match:
        return None
    try:
        return datetime.strptime(
            match.group(1), "%Y%m%d").date().isoformat()
    except ValueError:
        return None


def log_file_before_date(name: str, cutoff_date: str) -> bool:
    """파일명 날짜가 기준 날짜보다 확실히 이전인가.

    날짜 판정 불가 파일은 False다(건너뛰지 않는다).
    """
    file_date = log_file_date(name)
    return file_date is not None and file_date < cutoff_date


def unreadable_log_files(log_dir: str | None,
                         before_date: str | None = None) -> list:
    """읽을 수 없는 판단/장중 로그 파일 목록.

    읽지 못한 원장을 "기록 없음"으로 취급하면 보류가 사라진다.
    주문 전 잠금 재확인에서 이 목록이 비어 있지 않으면 주문하지
    않는다(재검수 H3). before_date(계정 초기화 날짜)를 주면
    파일명 날짜가 그보다 확실히 이전인 옛 계좌 파일은 건너뛴다:
    초기화 전 기록은 어느 로더도 상태로 되살리지 않으므로,
    그 파일을 못 읽는다는 이유로 현재 주문을 막을 근거가 없다
    (클로드 최종 재검수 낮은 지적). 날짜 판정 불가 파일은
    기존대로 검사한다.
    """
    bad = []
    if not log_dir or not os.path.isdir(log_dir):
        return bad
    for name in sorted(os.listdir(log_dir)):
        if not ((name.startswith("decisions-")
                 or name.startswith("intraday-"))
                and name.endswith(".jsonl")):
            continue
        if before_date and log_file_before_date(name, before_date):
            continue
        try:
            # 소비자와 같은 텍스트 읽기로 전체를 읽는다.
            with open(os.path.join(log_dir, name),
                      encoding="utf-8", errors="replace") as fh:
                fh.readlines()
        except OSError:
            bad.append(name)
    return bad


class OrderLockUnavailable(RuntimeError):
    pass


class LogAppendLockUnavailable(RuntimeError):
    pass


@contextmanager
def _os_file_lock(path: str, timeout: float, unavailable, label: str):
    """프로세스 간 배타 잠금 공용 구현. Windows는 msvcrt, 그 외는
    fcntl. OS 잠금이라 프로세스가 죽으면 자동 해제돼 stale 잠금
    파일 처리가 필요 없다. 잠금 파일 자체는 지우지 않는다.
    지우면 지운 쪽과 새로 만든 쪽이 서로 다른 파일에 잠금을
    걸어 배제가 깨진다. 재진입 불가: 같은 프로세스에서 같은
    잠금을 다시 잡으려 하면 timeout 뒤 실패한다.

    execution_window._file_lock도 같은 구현이지만 그쪽은
    PlanLockUnavailable을 던지는 계획 전용이고, 이 모듈을
    execution_window가 import하므로 여기서 그쪽을 가져오면
    순환이 된다. 그래서 잠금 구현은 이 모듈(order_ledger)이
    공용으로 갖고, 계획 잠금은 기존대로 둔다.
    """
    os.makedirs(os.path.dirname(os.path.abspath(path)),
                exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR
                 | getattr(os, "O_NOFOLLOW", 0), 0o644)
    deadline = _time.monotonic() + max(0.0, timeout)
    try:
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    if os.fstat(fd).st_size == 0:
                        os.write(fd, b"\0")  # 잠글 바이트를 만든다
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as e:
                remaining = deadline - _time.monotonic()
                if remaining <= 0:
                    raise unavailable(
                        f"{label} 잠금 획득 실패({path}): {e}") from e
                _time.sleep(min(0.05, remaining))
        try:
            yield path
        finally:
            try:
                if os.name == "nt":
                    import msvcrt
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass  # fd를 닫으면 OS가 해제한다
    finally:
        os.close(fd)


@contextmanager
def order_submit_lock(log_dir: str | None, timeout: float = 120.0):
    """주문 전송 구간 프로세스 간 배타 잠금.

    daily 매도와 intraday 매도가 겹쳐도 한쪽만 [보류 재확인 ->
    의도 기록 -> 주문]을 진행한다. OS 잠금이라 프로세스가 죽으면
    자동 해제된다. log_dir가 없으면 잠금 없이 진행한다(의도 기록
    단계에서 fail-closed로 막힌다).
    """
    if not log_dir:
        yield None
        return
    os.makedirs(log_dir, exist_ok=True)
    with _os_file_lock(os.path.join(log_dir, "order-submit.lock"),
                       timeout, OrderLockUnavailable, "주문") as path:
        yield path


@contextmanager
def log_append_lock(log_dir: str, timeout: float = 120.0):
    """로그 JSONL append 구간 프로세스 간 배타 잠금.

    order-submit.lock와 별도 파일(log-append.lock)을 쓴다:
    실행 끝 일괄 append는 주문 잠금 밖에서 일어나고, 의도·결과
    append는 주문 잠금 안에서 일어나므로, 같은 잠금을 재사용하면
    주문 잠금 안 경로가 자기 교착에 빠진다. 잠금 순서는
    order_submit_lock -> log_append_lock 한 방향뿐이다.
    일괄 append(daily_run._append_jsonl_records)는 이 잠금만
    잡고 그 안에서 다른 잠금을 잡지 않으며, 이 잠금 안에서
    다시 호출되는 append 경로는 없다(재진입 불가).
    Windows에서는 append 모드 한 번 쓰기도 원자적이라는 보장이
    없어(클로드 최종 재검수 운영 확인 4), 동시 append의 줄
    섞임·잘림을 이 잠금으로 막는다. fsync는 아니다.
    """
    os.makedirs(log_dir, exist_ok=True)
    with _os_file_lock(os.path.join(log_dir, "log-append.lock"),
                       timeout, LogAppendLockUnavailable,
                       "로그 append") as path:
        yield path
