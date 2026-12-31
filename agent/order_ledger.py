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
import time as _time
import uuid
from contextlib import contextmanager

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


def append_order_intent(log_dir: str | None, filename: str,
                        record: dict) -> bool:
    """의도 기록 한 줄을 로그에 즉시 append하고 fsync한다.

    실패하면 False. 호출자는 주문하지 않아야 한다.
    """
    if not log_dir:
        return False
    try:
        os.makedirs(log_dir, exist_ok=True)
        path = os.path.join(log_dir, filename)
        # 마지막 줄이 잘린 채 끝난 로그(강제 종료 흔적)에 그대로
        # 붙이면 의도까지 한 줄로 합쳐져 읽히지 않는다(재검수 H3).
        # 구분 개행을 먼저 넣어 의도 줄을 분리한다. 잘린 조각은
        # 그 자체로 건너뛰어지고, 그 주문의 의도는 짝 없이 남아
        # 보류가 유지된다.
        prefix = ""
        if os.path.exists(path) and os.path.getsize(path) > 0:
            with open(path, "rb") as fh:
                fh.seek(-1, os.SEEK_END)
                if fh.read(1) != b"\n":
                    prefix = "\n"
        with open(path, "a", encoding="utf-8") as f:
            f.write(prefix + json.dumps(record, ensure_ascii=False)
                    + "\n")
            f.flush()
            os.fsync(f.fileno())
    except (OSError, TypeError, ValueError):
        return False
    return True


def unreadable_log_files(log_dir: str | None) -> list:
    """읽을 수 없는 판단/장중 로그 파일 목록.

    읽지 못한 원장을 "기록 없음"으로 취급하면 보류가 사라진다.
    주문 전 잠금 재확인에서 이 목록이 비어 있지 않으면 주문하지
    않는다(재검수 H3).
    """
    bad = []
    if not log_dir or not os.path.isdir(log_dir):
        return bad
    for name in sorted(os.listdir(log_dir)):
        if not ((name.startswith("decisions-")
                 or name.startswith("intraday-"))
                and name.endswith(".jsonl")):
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
    path = os.path.join(log_dir, "order-submit.lock")
    fd = os.open(path, os.O_CREAT | os.O_RDWR
                 | getattr(os, "O_NOFOLLOW", 0), 0o644)
    deadline = _time.monotonic() + max(0.0, timeout)
    try:
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    if os.fstat(fd).st_size == 0:
                        os.write(fd, b"\0")
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as e:
                remaining = deadline - _time.monotonic()
                if remaining <= 0:
                    raise OrderLockUnavailable(
                        f"주문 잠금 획득 실패({path}): {e}") from e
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
                pass
    finally:
        os.close(fd)
