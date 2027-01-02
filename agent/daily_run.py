"""매일 운영 기록: 후보 유니버스 판단 -> 비중 배분 -> 모의 주문 계획 -> JSONL 로그.

기획서 증거용이다. 매일 한 번 실행하면 agent/logs/decisions-YYYYMMDD.jsonl에
종목별 판단(구간, Z″, 자본잠식률, 차단 여부와 이유, 비중, 주문 여부)이 쌓인다.
규칙을 매일 고치지 않는다. 기록만 쌓고, summary.py로 운영 일수와 차단
비율을 집계해 기획서에 인용한다.

기본은 dry-run이라 주문을 전송하지 않는다. --execute는 --plan-only와
함께일 때만 허용한다(매도만 아침에 실행, 매수는 실행 계획으로).
--execute만 주면 확인형 분할을 우회해 목표 전액을 바로 사므로
코드에서 거부한다(2026-12-30 우회 사고 재발 방지). 실제 매수는
장중 감시가 계획 항목을 실행 창에서 주문한다. 실계좌 주문은
kiwoom_client가 코드에서 막는다.

매수 판단 전에 보유 종목 매도 판단을 먼저 실행한다(sell_rules).
체력이 무너진 보유 종목(critical/distress 전환, severity 3 공시)을
내보내고, 매도 대금은 현금으로 두어 다음 매수 판단에서 재배분한다.
같은 날 판 종목은 그날 다시 사지 않는다.

--plan-only면 매수 주문을 바로 넣지 않고 판단만으로 실행 계획
파일(logs/plan-YYYYMMDD.json)을 남긴다. 실제 매수는 10:00~15:20
실행 창에서 장중 감시가 조건 충족 시 실행하고, 확인형 분할이라
첫날은 목표의 절반, 다음 날 재통과 시 나머지를 계획한다
(execution_window 참조). 매도 판단은 계획 모드에서도 아침에
실행된다(의무 매도를 장중까지 미루지 않는다).

같은 판단으로 그림자 포트폴리오 v2(공격형/보수형과 ML 브레이크
측정 쌍, 2027-01-04 시작)도 기록으로만 굴린다(shadow 참조). 실제 주문은 나가지
않고, 매일 판단 로그에 record_type="shadow" 기록으로 가상
평가액과 수익률이 남는다. --no-shadow로 끌 수 있다.

머신러닝 보조 브레이크(ml_brake 참조): 규칙 통과 종목 중 ML
위험 상위 10%는 차단하지 않고 대기열 후순위와 경고 +1단계
(비중 축소)로만 반영한다. 점수 조회가 실패하면 브레이크 없이
진행하고 실패를 기록한다.

종목코드를 주지 않으면 고정 유니버스가 아니라 후보 깔때기
(candidates 참조)를 쓴다. 전 종목 점수에서 유동성 핵심과 숨은
진주 대기열을 만들고, 최대 보유 20종목 안에서 하루 신규 최대
6종목(출처별 3종목)만 매수 판단 대상으로 삼는다. 관심 급증은
감시 전용이고, 옛 distress/critical 15개는 주문 대상에서 제외한
위험 감시 패널로만 기록한다. 단계별 통과 수와 출처 태그도
판단 로그에 남는다. 종목코드를 명시하면 그 목록만 판단하는
기존 방식이다.

하루 신규 6종목·출처당 3종목·최대 보유 20종목은 실행 1회가
아니라 하루 누적 상한이다. 재실행하면 오늘 기존 계획 파일의
1차 항목과 판단·장중 로그의 계획/주문 기록 합집합을 먼저 세어
깔때기 용량에서 차감하고, 계획 저장 시점에도 계획 파일 잠금
안에서 다시 세어 초과분을 잘라낸다(동시 실행 경합 방지).
계획 항목에는 candidate_source를 저장해 다음 실행이 출처별
누적을 복원할 수 있게 한다. 기존 계획 항목은 pending까지
보존한다. 보존하지 않으면 재실행 선택에서 제외된 기존 pending
종목이 계획에서 사라지기 때문이다.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import stat
import sys
from datetime import date, datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from config import (BASE_RISK_BUDGET, CAPITAL_KRW,  # noqa: E402
                    MAIN_BASE_PCT, MAIN_CAP_AMOUNT_KRW, MAIN_CAP_PCT,
                    MAIN_RISK_CAP_PCT, MAX_HOLDINGS, MAX_NEW_PER_DAY,
                    MAX_NEW_PER_SOURCE)
from candidates import (  # noqa: E402
    BUY_SOURCES, SOURCE_HELD, SOURCE_STAGED, WATCH_PANEL_CODES,
    build_candidates, collect_candidate_inputs, fetch_candidate_rows,
    normalize_prior_new_selections, normalize_stock_code)
from disclosure_check import (  # noqa: E402
    apply_llm_warnings_file, attach_warnings, check_disclosures)
from execution_window import (  # noqa: E402
    ACCOUNT_EPOCH, PlanLockUnavailable, _checksum,
    after_account_epoch, build_plan, load_plan, load_staged_state,
    log_file_before_account_epoch, plan_file_lock, save_plan,
    verify_plan, plan_path)
from kiwoom_client import allocatable_cash_from_detail  # noqa: E402
from qty_parse import parse_holding_qty as _parse_holding_qty  # noqa: E402
from qty_parse import parse_tradeable_qty as _parse_tradeable_qty  # noqa: E402,F401
from guardrail import decide, fetch_scores, kst_today  # noqa: E402
from ml_brake import apply_ml_brake, fetch_ml_scores, ml_fields  # noqa: E402
from order_ledger import (OrderLockUnavailable, acceptance_fields,  # noqa: E402
                          append_order_intent, intent_fields,
                          is_order_intent, is_reconciliation_resolution,
                          log_append_lock, needs_reconciliation,
                          new_intent_id,
                          intent_by_id, is_valid_outcome,
                          not_submitted_fields,
                          order_submit_lock, outcome_intent_ids,
                          unknown_fields, unreadable_log_files, sanitize_nonfinite)
from risk_budget import allocate  # noqa: E402
from sell_rules import SEVERITY3_REENTRY_BAN_DAYS, plan_sells  # noqa: E402
from shadow import init_state_file as init_shadow_state_file  # noqa: E402
from shadow import load_state as load_shadow_state  # noqa: E402
from shadow import needed_price_codes as shadow_needed_codes  # noqa: E402
from shadow import SHADOW_V2_START_DATE, run_shadow  # noqa: E402
from short_term import apply_short_term, check_short_term, evaluate  # noqa: E402

# 옛 후보 유니버스: 점수 구간이 섞인 50개(2026-12-30 선정, 기준 스냅샷 2026-12-29).
# 차단 확인용 표본이었고, 2026-12-30 후보 깔때기 도입 뒤 기본 운영에서는
# 쓰지 않는다. distress/critical 15개는 candidates.WATCH_PANEL로 분리돼
# 주문 대상에서 제외되고 감시 기록만 남는다. 이 목록은 종목코드를
# 명시한 진단 실행과 이름 조회에만 남긴다.
# 형식: (종목코드, 이름, 선정 당시 구간)
UNIVERSE: list[tuple[str, str, str]] = [
    # safe 25
    ("005930", "삼성전자", "safe"),
    ("000660", "SK하이닉스", "safe"),
    ("005380", "현대자동차", "safe"),
    ("000270", "기아", "safe"),
    ("005490", "POSCO홀딩스", "safe"),
    ("035420", "NAVER", "safe"),
    ("035720", "카카오", "safe"),
    ("068270", "셀트리온", "safe"),
    ("207940", "삼성바이오로직스", "safe"),
    ("066570", "LG전자", "safe"),
    ("086280", "현대글로비스", "safe"),
    ("012330", "현대모비스", "safe"),
    ("028260", "삼성물산", "safe"),
    ("006400", "삼성SDI", "safe"),
    ("051910", "LG화학", "safe"),
    ("003550", "LG", "safe"),
    ("017670", "SK텔레콤", "safe"),
    ("058470", "리노공업", "safe"),
    ("403870", "HPSP", "safe"),
    ("145020", "휴젤", "safe"),
    ("042700", "한미반도체", "safe"),
    ("352820", "하이브", "safe"),
    ("259960", "크래프톤", "safe"),
    ("036570", "NC", "safe"),
    ("051900", "LG생활건강", "safe"),
    # grey 10
    ("012450", "한화에어로스페이스", "grey"),
    ("034730", "SK", "grey"),
    ("015760", "한국전력공사", "grey"),
    ("001740", "SK네트웍스", "grey"),
    ("000120", "CJ대한통운", "grey"),
    ("034020", "두산에너빌리티", "grey"),
    ("161890", "한국콜마", "grey"),
    ("329180", "HD현대중공업", "grey"),
    ("086520", "에코프로", "grey"),
    ("097950", "CJ제일제당", "grey"),
    # distress 10 (차단 기록용)
    ("328130", "루닛", "distress"),
    ("032500", "케이엠더블유", "distress"),
    ("079980", "휴비스", "distress"),
    ("005950", "이수화학", "distress"),
    ("011160", "두산건설", "distress"),
    ("095700", "제넥신", "distress"),
    ("299660", "셀리드", "distress"),
    ("066910", "손오공", "distress"),
    ("061970", "LB세미콘", "distress"),
    ("376930", "노을", "distress"),
    # critical 5 (차단 기록용)
    ("011810", "STX", "critical"),
    ("001470", "삼부토건", "critical"),
    ("068240", "다원시스", "critical"),
    ("245620", "EDGC", "critical"),
    ("060240", "스타코링크", "critical"),
]
NAMES = {code: name for code, name, _band in UNIVERSE}

DEFAULT_CAPITAL = CAPITAL_KRW     # 모의투자 원금(원)
# 종목당 최대 주문 금액(원). 최대 보유 20종목 자리 기준 5%.
DEFAULT_MAX_PER_STOCK = MAIN_CAP_AMOUNT_KRW  # 상한 50만원(5%)
LOG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")


def _append_jsonl_records(path: str, records: list[dict]) -> None:
    """기록 묶음을 JSONL 파일 끝에 한 번의 쓰기로 append한다.

    실행 끝 일괄 기록은 주문 잠금 밖에서 일어나므로, 기록마다
    버퍼 쓰기를 반복하면 동시 실행의 줄과 섞이거나 잘려 깨진
    행이 생길 수 있고, strict 재확인이 그 한 줄 때문에 이후
    매도를 전부 보류한다(클로드 재검수 N2). 전체 payload를
    문자열 하나로 만들어 append 모드 fd에 os.write 한 번으로
    쓴다. 다만 운영 환경 Windows에서는 append 한 번 쓰기도
    원자적이라는 보장이 없어, 별도 log-append.lock 잠금으로
    감싼다(클로드 최종 재검수 운영 확인 4). order-submit.lock
    재사용은 금지다: 의도·결과 append(append_order_intent)가
    주문 잠금 안에서 같은 log_append_lock를 잡으므로 잠금
    순서는 order_submit -> log_append 한 방향이고, 이 함수는
    log_append_lock 안에서 다시 호출되지 않는다(호출부는
    daily 실행 끝과 intraday _append_log뿐이며 둘 다 잠금
    밖이다). outcome_persisted 기록은 주문 직후 이미
    기록됐으므로 건너뛴다. 부분 쓰기는 조용히 넘기지 않고
    OSError로 알린다. 잠금 획득 실패는
    LogAppendLockUnavailable로 전파돼 기록 없이 조용히
    넘어가지 않는다.
    """
    payload = "".join(
        json.dumps(sanitize_nonfinite(r), ensure_ascii=False,
                   allow_nan=False) + "\n"
        for r in records if not r.get("outcome_persisted")
    ).encode("utf-8")
    log_dir = os.path.dirname(os.path.abspath(path))
    with log_append_lock(log_dir):
        # 마지막 줄이 잘린 조각이면 개행을 먼저 넣어 정상
        # 기록이 그 조각과 한 줄로 합쳐지지 않게 한다(클로드
        # v8 재검수 낮음 2). 합쳐지면 복구 때 정상 기록까지
        # 함께 지워야 한다. 잠금 안이라 마지막 바이트 확인과
        # append 사이에 다른 쓰기가 끼지 않는다. 확인 방식은
        # append_order_intent와 같은 open("rb")+seek다:
        # os.pread는 Unix 전용이라 운영 Windows에서
        # AttributeError가 난다(클로드 v9 재검수 높음).
        if payload and os.path.exists(path) \
                and os.path.getsize(path) > 0:
            with open(path, "rb") as fh:
                fh.seek(-1, os.SEEK_END)
                if fh.read(1) != b"\n":
                    payload = b"\n" + payload
        # 심볼릭 링크·비정규 파일(/dev/null 등)에 쓰면 성공처럼
        # 보이며 기록이 사라진다(write-ahead 감사). 거부한다.
        if os.path.islink(path):
            raise OSError(f"로그가 심볼릭 링크임: {path}")
        existed = os.path.lexists(path)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND
                     | getattr(os, "O_NOFOLLOW", 0), 0o644)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError(f"로그가 정규 파일이 아님: {path}")
            view = payload
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise OSError(
                        f"로그 부분 쓰기: {path} "
                        f"{len(payload) - len(view)}/{len(payload)}바이트")
                view = view[written:]
            # 일괄 기록에도 매수 접수·매도 결과가 실린다. 의도
            # 기록만 fsync하고 결과 묶음을 OS 버퍼에만 두면
            # 전원 상실 때 결과만 사라져 짝 없는 의도 보류가
            # 남는다. 안전 쪽이지만 대조 부담이라 같이 내구화한다.
            if payload:
                os.fsync(fd)
        finally:
            os.close(fd)
        if payload and not existed and os.name != "nt":
            dir_fd = os.open(log_dir, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)


def load_env() -> None:
    """프로젝트 루트 .env를 읽고 키움 모의 키 이름을 클라이언트 이름으로 잇는다.

    이미 설정된 환경변수는 덮지 않는다. 키 값은 출력하지 않는다.
    """
    here = os.path.dirname(os.path.abspath(__file__))
    for path in (os.path.join(here, "..", ".env"), os.path.join(here, ".env")):
        if not os.path.exists(path):
            continue
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if "=" in line and not line.startswith("#"):
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip())
        break
    if not os.environ.get("KIWOOM_APP_KEY") and os.environ.get("KIWOOM_MOCK_APP_KEY"):
        os.environ["KIWOOM_APP_KEY"] = os.environ["KIWOOM_MOCK_APP_KEY"]
    if not os.environ.get("KIWOOM_SECRET_KEY") and os.environ.get("KIWOOM_MOCK_SECRET_KEY"):
        os.environ["KIWOOM_SECRET_KEY"] = os.environ["KIWOOM_MOCK_SECRET_KEY"]
    os.environ.setdefault("KIWOOM_MOCK", "1")
    if not os.environ.get("SUPABASE_SERVICE_ROLE_KEY"):
        # 회수(018/020) 뒤 anon 폴백은 후보 조회가 실패해
        # 신규 매수는 막히지만 ML 브레이크는 조용히 빠진다.
        # 멈추지 않고 크게 남긴다.
        print("경고: SUPABASE_SERVICE_ROLE_KEY 없음, anon으로 폴백",
              file=sys.stderr)
    if not os.environ.get("SUPABASE_SERVICE_ROLE_KEY") and not os.environ.get("SUPABASE_ANON_KEY"):
        # 공개 anon 키는 대시보드(docs/index.html)에 이미 공개돼 있다.
        html = os.path.join(here, "..", "docs", "index.html")
        if os.path.exists(html):
            m = re.search(r'ANON_KEY\s*=\s*"([^"]+)"',
                          open(html, encoding="utf-8").read())
            if m:
                os.environ["SUPABASE_ANON_KEY"] = m.group(1)


def _is_finite_number(value) -> bool:
    return (isinstance(value, (int, float))
            and not isinstance(value, bool) and math.isfinite(value))


def _valid_code(value) -> str:
    """종목코드 정규화. 문자열/정수 아닌 값은 빈 문자열(무효)."""
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return ""
    return normalize_stock_code(value)


def _code_set_input(codes, name: str) -> set[str]:
    """코드 집합 입력 검증. 문자열은 문자 분해되므로 거부한다."""
    if codes is None:
        return set()
    if isinstance(codes, (str, bytes, dict)):
        raise TypeError(f"{name}는 종목코드 집합/목록이어야 합니다: "
                        f"{type(codes).__name__}")
    out = set()
    for c in codes:
        code = _valid_code(c)
        if not code:
            raise ValueError(f"{name}에 유효하지 않은 종목코드: {c!r}")
        out.add(code)
    return out


def _parse_optional_number(value):
    """선택 숫자 필드 파싱. 문자열 숫자(쉼표 포함)도 받는다.

    유한한 숫자/문자열 숫자만 숫자로 바꾸고(정수값은 int),
    bool·NaN/inf·파싱 실패는 None이다(클로드 검수 M1: 문자열로
    온 평가금액을 버리면 매도 비중 계산이 근거를 잃는다).
    """
    if _is_finite_number(value):
        return value
    if isinstance(value, str):
        try:
            parsed = float(value.strip().replace(",", ""))
        except ValueError:
            return None
        if math.isfinite(parsed):
            return int(parsed) if parsed == int(parsed) else parsed
    return None


# 보유·매도 가능 수량 파싱은 qty_parse 공용 모듈이 맡는다.
# kiwoom_client(kt00018 원본)와 같은 규칙을 써야 하는데
# kiwoom_client가 daily_run을 import하면 순환이 되므로
# 분리했다(챗지피티 최종 재검수 H8). 위 import의
# _parse_holding_qty/_parse_tradeable_qty 별칭이 그 규칙이다.


def _validate_holdings(holdings) -> list[dict]:
    """보유 목록 검증·정규화(복사본 반환, 호출자 dict 불변).

    조회 실패를 빈 목록으로 뭉개지 않는다: None/문자열/dict 반환,
    코드 없음, 중복 행, 음수·비유한 수량은 전부 중단한다.
    중복 행을 그대로 두면 같은 보유를 두 번 파는 주문이 나간다.
    A 접두사 코드는 정규화해야 점수 조회와 의무 매도가 닿는다.
    예외는 수량 0 행 하나뿐이다: 전량 매도 뒤 남은 0주 행이
    잔고에 섞여 오면 그 행 하나 때문에 의무 매도를 포함한
    전체가 중단되므로, 중복 검사 전에 경고만 남기고 건너뛴다
    (클로드 검수 H1 예방). 음수·NaN은 여전히 중단이다.
    """
    if isinstance(holdings, (str, bytes, dict)) or holdings is None:
        raise RuntimeError(
            f"보유 목록 형식이 아닙니다(fail-closed): "
            f"{type(holdings).__name__}")
    out, seen = [], set()
    for h in holdings:
        if not isinstance(h, dict):
            raise RuntimeError("보유 행 형식이 깨졌습니다(fail-closed)")
        code = _valid_code(h.get("stock_code"))
        if not code:
            raise RuntimeError("보유 행에 종목코드가 없습니다(fail-closed)")
        raw_qty = h.get("qty")
        try:
            qty = _parse_holding_qty(raw_qty)
        except ValueError:
            raise RuntimeError(
                f"보유 수량이 양의 정수가 아닙니다(fail-closed): "
                f"{code} {raw_qty!r}")
        if qty == 0:
            print(f"경고: 보유 수량 0 행 건너뜀: {code}",
                  file=sys.stderr)
            continue
        if qty < 0:
            raise RuntimeError(
                f"보유 수량이 양의 정수가 아닙니다(fail-closed): "
                f"{code} {raw_qty!r}")
        if code in seen:
            raise RuntimeError(f"보유 종목 중복 행(fail-closed): {code}")
        seen.add(code)
        entry = dict(h)
        entry["stock_code"] = code
        entry["qty"] = qty
        for key in ("profit_rate_pct", "eval_amount", "purchase_price"):
            if key in entry:
                entry[key] = _parse_optional_number(entry[key])
        if "tradeable_qty" in entry:
            # 원본이 사라지기 전에 엄격 검증한다(H2). 깨진 값은
            # None으로 표시해 intraday/daily 매도가 0주로 막히고,
            # 필드 누락(키 없음)과 구분된다.
            entry["tradeable_qty"] = _parse_tradeable_qty(
                entry["tradeable_qty"])
        out.append(entry)
    return out


def _sell_coverage(record: dict, intent: dict | None = None) -> str:
    """접수된 매도가 전량인지 부분인지: full/partial/unknown.

    held_qty/sell_qty를 기록에서, 없으면 짝 의도에서 읽는다.
    수량 정보가 없거나 깨진 옛 기록은 unknown이며 호출자는
    기존 동작(전량 완료로 취급)을 유지한다. 부분 접수
    (sell_qty<held_qty)를 전량 완료로 세면 잔량이 영원히
    already_sold로 막힌다(챗지피티 검수 H1).
    """
    def qty(key):
        for source in (record, intent):
            if isinstance(source, dict) and key in source:
                try:
                    return _parse_holding_qty(source[key])
                except ValueError:
                    return None
        return None

    held = qty("held_qty")
    sell = qty("sell_qty")
    if held is None or sell is None or held <= 0 or sell < 0:
        return "unknown"
    return "partial" if sell < held else "full"


# 긴급 전량 매도 사유. 부분 접수 종목 단위 보류(H4)는 이 둘만
# 대상이다. 일반 부분 축소 매도(reduce_*)는 제외한다.
URGENT_SELL_REASONS = {"sell_critical", "sell_severity3"}


def _is_partial_urgent_sell(record: dict, intent: dict | None,
                            run_date: str) -> bool:
    """당일 부분 수량으로 접수된 긴급 전량 매도 시도인가(H4).

    트리거 키 단위 보류만으로는 부족하다: 부분 접수 뒤 다른
    severity 3 접수번호가 뜨거나 critical↔severity 3으로
    트리거가 바뀌면 잔량+기존 미체결을 넘는 주문이 나갈 수
    있다(보유 10/가능 4 접수 뒤 보유 10/가능 10으로 10주 추가
    재현, 챗지피티 재검수 H4). 그래서 당일 부분 접수된 긴급
    전량 매도는 종목 단위 보류로도 유지한다. 해제는 익일
    daily 처리(시도 날짜가 run_date보다 과거면 보류 아님)나
    전량 대조 기록(load_reconciliation_holds의 해제 경로)이다.
    대조 기록은 시도 날짜를 짝 의도 날짜로 본다: 다음 날
    부분 접수를 확인한 대조가 그날 daily 잔량 처리를 막으면
    안 된다. 날짜를 모르거나 깨졌으면 보류 쪽으로 본다.
    """
    # 비문자열 reason_code(목록 등)는 집합 조회에서 unhashable
    # 크래시가 난다. 문자열인 쪽만 사유로 본다. trigger_key
    # 접두사 폴백은 사유가 없거나 비문자열일 때만 쓴다(클로드
    # 최종 재검수 낮은 지적): 문자열 사유가 긴급이 아니면
    # (reduce_* 등) trigger_key가 sev3:/critical:여도 긴급
    # 부분 접수로 보지 않는다. 명시된 사유가 트리거 키보다
    # 우선한다. 빈 문자열은 사유 없음으로 본다.
    # 단 대조 기록은 예외다(클로드 v8 재검수 중간 2): 대조
    # 기록은 생성기 없이 수동으로 쓰므로 거기에 적힌 사유가
    # 의도의 긴급 사유를 덮으면 부분 접수 보류가 풀려 다른
    # 트리거로 초과 매도가 가능하다. _record_trigger_key와
    # 같은 우선순위로 의도 사유를 먼저 본다.
    if is_reconciliation_resolution(record) and intent:
        sources = (intent, record)
    else:
        sources = (record, intent or {})
    reason = None
    for source in sources:
        candidate = source.get("reason_code")
        if isinstance(candidate, str) and candidate.strip():
            reason = candidate
            break
    if reason is None:
        # 사유가 없는 대조 기록은 trigger_key 접두사로 특정한다.
        keys = [record.get("trigger_key"),
                (intent or {}).get("trigger_key")]
        if not any(isinstance(k, str)
                   and k.startswith(("sev3:", "critical:"))
                   for k in keys):
            return False
    elif reason not in URGENT_SELL_REASONS:
        return False
    if _order_record_verdict(record) != "accepted":
        return False
    if _sell_coverage(record, intent) != "partial":
        return False
    if is_reconciliation_resolution(record) and intent:
        attempt_date = intent.get("date")
    else:
        attempt_date = record.get("date")
    if isinstance(attempt_date, str):
        try:
            if date.fromisoformat(attempt_date[:10]).isoformat() \
                    < run_date:
                return False  # 익일 daily가 잔량을 처리한다
        except ValueError:
            pass  # 날짜 깨짐은 보류 유지(fail-closed)
    return True


def _valid_intent_id(value) -> bool:
    """intent_id로 쓸 수 있는 값인가(비어 있지 않은 문자열만).

    order_ledger 헬퍼(is_order_intent·outcome_intent_ids·
    intent_by_id)는 bool(intent_id)만 보므로 공백 문자열 " "도
    유효한 ID로 취급돼 서로 다른 의도가 한 ID로 충돌한다
    (챗지피티 검수 N2, 로컬 전수 확인). daily_run 경계에서
    먼저 걸러 헬퍼에는 멀쩡한 ID만 넘긴다.
    """
    return isinstance(value, str) and bool(value.strip())


def _order_record_verdict(record: dict):
    """주문 기록 하나의 접수 판정: accepted/unknown/no_order/None.

    - accepted: 접수 성공 신호(order_accepted/ordered/sold True,
      accepted_unconfirmed, 대조 accepted).
    - unknown: 제출됐으나 접수 불명(원장 필드 기준), 의도 기록,
      sell_error, 서로 모순되는 단계 표기.
    - no_order: 확정 거절(주문번호 없는 order_accepted False,
      rejected 단계) 또는 미제출(order_submitted False,
      not_submitted 단계, 주문번호 없는 대조
      rejected/not_submitted)만.
      주문번호가 있는 거절·미제출 기록은 오분류 의심이라
      unknown이다(챗지피티 재검수 M6 명시 방어: 원장 헬퍼
      needs_reconciliation은 제출 True+거절+주문번호만 잡으므로,
      제출·접수 필드가 누락·False인 rejected 단계 기록이
      no_order로 새지 않게 여기서 직접 막는다). 대조 기록도
      같다(M7): 대조 기록 생성기가 없어 수동 기록이며
      주문번호를 참고용으로 넣는 설계가 없으므로, 거절·미제출
      대조에 주문번호가 있으면 unknown이다. 접수 확인 대조의
      주문번호는 모순이 아니다.
    - None: 주문 증거가 아닌 기록(계획·dry-run·감시 등).
    접수 신호와 거절 신호가 같이 있으면 accepted로 본다.
    """
    if record.get("record_type") == "reconciliation":
        outcome = record.get("reconciliation_outcome")
        if outcome == "accepted":
            return "accepted"
        if outcome in ("rejected", "not_submitted") \
                and record.get("ord_no"):
            # M7: 주문번호는 접수 증거라 거절·미제출 확정과
            # 양립할 수 없다.
            return "unknown"
        if outcome in ("rejected", "not_submitted") \
                and record.get("reconciliation_resolved") is True:
            return "no_order"
        if record.get("reconciliation_resolved") is True:
            return "unknown"
        return None
    if record.get("order_accepted") is True \
            or record.get("ordered") is True \
            or record.get("sold") is True \
            or record.get("ledger_stage") == "accepted_unconfirmed":
        return "accepted"
    stage = record.get("ledger_stage")
    if record.get("ord_no") and (
            record.get("order_accepted") is False
            or record.get("order_submitted") is False
            or stage in ("rejected", "not_submitted")
            or record.get("fill_status") in ("rejected",
                                             "not_submitted")):
        # M6: 주문번호가 있으면 거절·미제출로 확정할 수 없다.
        return "unknown"
    if needs_reconciliation(record) \
            or stage in ("submission_unknown", "intent_persisted") \
            or record.get("sell_status") == "sell_error" \
            or (record.get("order_submitted") is True
                and record.get("order_accepted") is not False) \
            or (stage == "not_submitted"
                and record.get("order_submitted") is True):
        return "unknown"
    if record.get("record_type") == "order_intent":
        # 의도 기록 자체는 "제출됐을 수 있음"이다. 아래 확정
        # 거절·미제출 표기가 같이 있을 때만 no_order로 내린다.
        if record.get("order_submitted") is False \
                or stage == "not_submitted" \
                or (record.get("order_accepted") is False
                    and not record.get("ord_no")):
            return "no_order"
        return "unknown"
    if record.get("order_submitted") is False \
            or stage == "not_submitted" \
            or record.get("fill_status") == "not_submitted":
        return "no_order"
    if record.get("order_accepted") is False \
            and not record.get("ord_no"):
        return "no_order"
    if stage == "rejected" or record.get("fill_status") == "rejected":
        return "no_order"
    return None


def _sanitize_log_records(rows, strict_unknown_code: bool = False):
    """로그 기록 정규화: 코드 정규화, 깨진 intent_id 분리.

    intent_id가 해시 불가능한 값이면 원장 헬퍼가 크래시해 의무
    매도까지 막힌다. 그런 의도는 접수 여부 불명으로 보고 해당
    종목을 양쪽 보류로 돌린다(중복 거래 방지).
    order_intent 기록의 intent_id 누락·None·빈/공백 문자열·
    비문자열도 같은 깨진 의도다(N2): 코드가 멀쩡하면 양쪽
    보류, 코드까지 깨졌으면 strict 호출자에서 전체 중단한다.
    단, 확정 거절·미제출로 판정되는 기록은 주문이 없었던 것이
    확정이라 보류·중단 없이 ID만 떼고 통과시킨다(N1).
    일반 결과 기록(record_type이 order_intent가 아닌 기록)의
    intent_id 누락·None·빈 문자열은 옛 형식이라 그대로 두고,
    공백 문자열은 ID 없는 일반 기록으로 정규화한다(과거 일반
    결과 호환 유지). 비문자열 ID는 기존대로 깨진 의도로 본다.
    종목코드까지 깨져 있으면 보류를 걸 종목이 없어 보류가
    조용히 사라진다. 보류 집합은 종목코드 키라 범위 불명을
    표현할 수 없고, daily_run 밖 소비자(intraday_check)까지
    닿는 전체 보류 표시가 없으므로, 잔고·로그 읽기 실패와
    같은 기존 설계대로 전체 중단한다(클로드 검수 M3).
    strict_unknown_code는 오늘 기록·계정 초기화 이후 기록만
    읽는 호출자(today_traded_codes 등)가 켠다. 전체 이력을
    읽는 load_position_history는 옛 계좌 기록 하나로 영구
    중단되지 않게 끄고, 보류 판정은 strict 호출자가 맡는다.
    반환: (정규화된 기록, 깨진 의도 종목 집합)
    """
    out, invalid_intent_codes = [], set()
    for r in rows:
        if not isinstance(r, dict):
            continue
        rec = dict(r)
        rec["stock_code"] = _valid_code(rec.get("stock_code")) or None
        intent_id = rec.get("intent_id")
        if rec.get("record_type") == "order_intent":
            malformed_id = not _valid_intent_id(intent_id)
            blank_id = False
        elif isinstance(intent_id, str) and intent_id \
                and not intent_id.strip():
            # 일반 기록의 공백 ID는 짝짓기에 쓰지 않고 떼어 낸다.
            malformed_id = False
            blank_id = True
        else:
            malformed_id = ("intent_id" in rec
                            and intent_id is not None
                            and intent_id != ""
                            and not _valid_intent_id(intent_id))
            blank_id = False
        if blank_id:
            rec.pop("intent_id", None)
        elif malformed_id:
            if _order_record_verdict(rec) == "no_order":
                rec.pop("intent_id", None)
            elif not rec["stock_code"]:
                if strict_unknown_code:
                    raise RuntimeError(
                        "접수 여부 불명 의도의 종목코드가 깨져 보류 "
                        "범위를 특정할 수 없습니다(fail-closed 중단): "
                        f"{r.get('stock_code')!r}")
                rec.pop("intent_id", None)
            else:
                invalid_intent_codes.add(rec["stock_code"])
                rec.pop("intent_id", None)
        out.append(rec)
    return out, invalid_intent_codes


def _abort_unscoped_broken_code_orders(rows, paired=None,
                                       in_scope=None) -> None:
    """종목코드가 깨진 접수 성공·불명 기록은 전체 중단한다(N1).

    짝이 있어도 마찬가지다: 의도와 결과가 모두 코드가 깨져
    있으면 종목 단위 보류·거래 기록을 만들 수 없어 접수된
    주문이 조용히 사라진다. 허용하는 것은 확정 거절·미제출뿐
    이다. 의도 기록은 같은 intent_id의 확정 거절·미제출 결과
    (방향 일치)가 있을 때만 통과하고, 불명 결과는 대조 기록이
    rejected/not_submitted로 확정했을 때만 통과한다. 그룹 안에
    접수 성공이 하나라도 있으면 중단한다.
    rows는 정규화된 전체 기록, in_scope는 중단 검사 대상
    기록의 id 집합이다(None이면 전부). 호출자가 계정 초기화
    이후 기록만 대상으로 넘기며, 확정 판정은 대상 안의 결과
    기록으로만 인정한다(옛 결과로 새 의도를 풀지 않는다).
    대조 해제는 방향이 유효하고(buy/sell) 원래 기록과 일치할
    때만 인정한다(챗지피티 재검수 H5: 반대 방향·방향 누락
    대조가 불명 결과를 해제하면 안 된다).
    paired는 옛 호출 호환용으로 받기만 하고 쓰지 않는다.
    """
    by_intent: dict[str, list[dict]] = {}
    for r in rows:
        if _valid_intent_id(r.get("intent_id")):
            by_intent.setdefault(r["intent_id"], []).append(r)

    def scoped(r) -> bool:
        return in_scope is None or id(r) in in_scope

    for r in rows:
        if r.get("stock_code") or not scoped(r):
            continue
        verdict = _order_record_verdict(r)
        if verdict in (None, "no_order"):
            continue
        # 접수 성공·불명인데 코드가 깨진 기록. 확정 거절·미제출
        # 로 끝난 그룹인지 확인한다.
        group = by_intent.get(r.get("intent_id"), []) \
            if _valid_intent_id(r.get("intent_id")) else []
        group_verdicts = [_order_record_verdict(g) for g in group]
        if "accepted" not in group_verdicts:
            if is_order_intent(r):
                # 의도는 방향이 맞는 확정 거절·미제출 결과가
                # 대상 범위 안에 있을 때만 통과한다. 대조 확정은
                # 앞선 불명 결과를 덮지만, 일반 거절 결과와 불명
                # 결과가 같이 있으면 충돌이라 통과시키지 않는다.
                def _settled_by(record_type):
                    return any(
                        scoped(g) and not is_order_intent(g)
                        and (g.get("record_type") == "reconciliation")
                        == (record_type == "reconciliation")
                        and r.get("order_side") in ("buy", "sell")
                        and g.get("order_side") == r.get("order_side")
                        and _order_record_verdict(g) == "no_order"
                        for g in group)
                unknown_outcome = any(
                    not is_order_intent(g)
                    and _order_record_verdict(g) == "unknown"
                    for g in group)
                if _settled_by("reconciliation") or (
                        _settled_by("outcome")
                        and not unknown_outcome):
                    continue
            elif verdict == "unknown":
                # 불명 결과는 방향이 일치하는 대조 확정
                # (rejected/not_submitted)이 있을 때만 통과한다
                # (H5). 원래 기록 방향이 buy/sell이 아니면
                # 방향 누락 대조와 같아도 통과시키지 않는다.
                if any(scoped(g)
                       and g.get("record_type") == "reconciliation"
                       and r.get("order_side") in ("buy", "sell")
                       and g.get("order_side") == r.get("order_side")
                       and _order_record_verdict(g) == "no_order"
                       for g in group):
                    continue
        raise RuntimeError(
            "종목코드가 깨진 접수 성공·불명 주문 기록이 있어 보류 "
            "범위를 특정할 수 없습니다(fail-closed 중단): "
            f"record_type={r.get('record_type')!r} "
            f"intent_id={r.get('intent_id')!r} 판정={verdict}")


# 옛 이름 호환: 의미는 N1로 넓어졌다(짝 있는 접수·불명도 중단).
_abort_unscoped_unknown_intents = _abort_unscoped_broken_code_orders


def fetch_held_codes(client) -> set[str]:
    """잔고(kt00018)에서 보유 종목코드 집합.

    실패하면 빈 집합으로 속이지 않고 중단한다. 보유를 모른 채
    진행하면 이미 가진 종목을 다시 사거나 의무 매도를 놓친다.
    """
    try:
        held = client.holdings()
        if held is None:
            raise RuntimeError("잔고 조회 결과가 None입니다")
    except Exception as e:
        raise RuntimeError(f"잔고 조회 실패로 중단: {e}") from e
    # 반환 모양도 검증한다. 문자열/None을 그대로 돌려주면 호출자가
    # 문자 분해하거나 보유 없음으로 오인한다.
    try:
        return _code_set_input(held, "보유 종목")
    except (TypeError, ValueError) as e:
        raise RuntimeError(f"잔고 조회 결과가 깨졌습니다: {e}") from e


def today_traded_codes(log_dir: str | None, run_date: str,
                       strict: bool = False):
    """오늘 이미 주문/매도한 종목 집합(재실행 중복 방지).

    매수 ordered, 매도 sold, 그리고 접수 여부 불명 주문
    (원장 필드 기준, 체결 여부 불확실)을 포함한다. 계정 초기화 전
    기록은 제외한다.
    """
    bought: set[str] = set()
    sold: set[str] = set()
    if not log_dir:
        return bought, sold
    stamp = run_date.replace("-", "")
    rows = []
    for name in (f"decisions-{stamp}.jsonl", f"intraday-{stamp}.jsonl"):
        rows.extend(_iter_jsonl_records(
            os.path.join(log_dir, name), strict=strict))
    rows, invalid_intent_codes = _sanitize_log_records(
        rows, strict_unknown_code=True)
    bought |= invalid_intent_codes
    sold |= invalid_intent_codes
    paired = outcome_intent_ids(rows)
    _abort_unscoped_broken_code_orders(
        rows, paired,
        in_scope={id(r) for r in rows if after_account_epoch(
            r.get("run_at"), r.get("date"))})
    intents_map = intent_by_id(rows)
    for r in rows:
        code = r.get("stock_code")
        if not code or not after_account_epoch(
                r.get("run_at"), r.get("date")):
            continue
        if is_order_intent(r):
            # 결과 기록이 짝지어지지 않은 의도는 제출됐을 수
            # 있어 오늘 다시 거래하지 않는다. 짝이 있으면 결과
            # 기록 쪽 판정을 따른다.
            if r["intent_id"] not in paired:
                if r.get("order_side") == "sell":
                    sold.add(code)
                elif r.get("order_side") == "buy":
                    bought.add(code)
        elif r.get("record_type") in ("sell", "intraday"):
            # 불명 매도(원장 필드 기준)도 오늘은 다시 팔지
            # 않는다. return_msg가 있는 불명을 sell_status
            # 조건은 놓친다(2027-01-01 감사 B').
            if r.get("sold") is True or r.get("sell_status") == "sell_error" \
                    or needs_reconciliation(r, "sell"):
                sold.add(code)
        elif is_reconciliation_resolution(r) \
                and r.get("reconciliation_outcome") == "accepted" \
                and (not r.get("intent_id")
                     or (intents_map.get(r["intent_id"]) is not None
                         and is_valid_outcome(
                             intents_map[r["intent_id"]], r))):
            # 대조로 접수 확인된 주문도 오늘 거래한 것이다.
            if r.get("order_side") == "sell":
                sold.add(code)
            elif r.get("order_side") == "buy":
                bought.add(code)
        elif r.get("ordered") is True or needs_reconciliation(r, "buy"):
            bought.add(code)
    return bought, sold


def today_full_sold_codes(log_dir: str | None, run_date: str,
                          strict: bool = False) -> set:
    """오늘 전량 매도(severity3/critical)가 접수된 종목.

    부분 축소 뒤 장중 severity3로 잔량을 파는 경로는 막지 않는다.
    전량 매도가 이미 접수됐는데 장중이 같은 종목을 다시 파는 것만
    막는다(2027-01-01 재검수 H1). 부분 접수(sell_qty<held_qty,
    예: 보유 10주 중 매도 가능 4주만 접수)는 전량이 아니므로
    세지 않는다(챗지피티 검수 H1). 수량 정보가 없는 옛 기록은
    구분할 수 없어 기존대로 전량으로 센다.
    """
    codes = set()
    if not log_dir:
        return codes
    stamp = run_date.replace("-", "")
    rows = []
    for name in (f"decisions-{stamp}.jsonl", f"intraday-{stamp}.jsonl"):
        rows.extend(_iter_jsonl_records(
            os.path.join(log_dir, name), strict=strict))
    rows, _invalid = _sanitize_log_records(
        rows, strict_unknown_code=True)
    _abort_unscoped_broken_code_orders(
        rows, outcome_intent_ids(rows),
        in_scope={id(r) for r in rows if after_account_epoch(
            r.get("run_at"), r.get("date"))})
    intents = intent_by_id(rows)
    for r in rows:
        reason = r.get("reason_code") or (
            intents.get(r.get("intent_id")) or {}).get("reason_code")
        accepted = r.get("sold") is True or (
            is_reconciliation_resolution(r)
            and r.get("order_side") == "sell"
            and r.get("reconciliation_outcome") == "accepted"
            and (not r.get("intent_id")
                 or (intents.get(r["intent_id"]) is not None
                     and is_valid_outcome(
                         intents[r["intent_id"]], r))))
        if (accepted
                and reason in ("sell_severity3", "sell_critical")
                and _sell_coverage(
                    r, intents.get(r.get("intent_id"))) != "partial"
                and after_account_epoch(r.get("run_at"),
                                        r.get("date"))):
            codes.add(r.get("stock_code"))
    codes.discard(None)
    return codes


def _iter_jsonl_records(path: str, strict: bool = False):
    """JSONL 기록 순회. strict면 깨진 행에서 중단한다(M1).

    비strict는 깨진 행을 건너뛴다(초기 로드·이력 조회). strict는
    주문 직전 잠금 재확인용이라, 파싱 불가 행이나 dict 아닌
    JSON을 조용히 건너뛰면 그 행이 접수·불명 증거였을 때
    보류가 사라진다. 빈 줄만 건너뛰고 나머지는 RuntimeError로
    중단해 호출자가 log_unreadable 보류로 남기게 한다. 운영
    로그에 깨진 행이 있으면 주문이 보류되므로 개장 전 전체
    파싱 사전 점검이 필요하다(감사 문서 체크리스트).
    """
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
    except FileNotFoundError:
        return
    except OSError:
        if strict:
            raise
        return
    for idx, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError:
            if strict:
                raise RuntimeError(
                    f"로그 행 파싱 불가(fail-closed 중단): "
                    f"{os.path.basename(path)}:{idx}")
            continue
        if isinstance(record, dict):
            yield record
        elif strict:
            raise RuntimeError(
                f"로그 행이 dict가 아닙니다(fail-closed 중단): "
                f"{os.path.basename(path)}:{idx}")


def _is_new_buy_evidence(record: dict, run_date: str) -> bool:
    """기록이 오늘 신규 매수 쿼터를 이미 쓴 증거인지.

    계획됨(planned)·주문 접수(ordered/order_accepted)·접수 여부
    불명(order_submitted이지만 응답 없음)은 모두 점유로 센다.
    확인형 분할 2차(tranche=2)는 신규가 아니다. dry-run 판단과
    매도 기록은 세지 않는다.
    """
    if record.get("record_type") in ("sell", "candidate_queue",
                                     "candidate_watch", "watch_panel",
                                     "candidate_funnel", "shadow"):
        return False
    if record.get("order_side") == "sell" or record.get("sold") is True:
        return False
    tranche = record.get("tranche")
    if tranche == 2 and str(record.get("first_date") or "")[:10] != run_date:
        return False
    return bool(record.get("ordered")
                or record.get("order_accepted")
                or record.get("order_submitted")
                or record.get("order_status") == "planned")


def today_new_selection_usage(log_dir: str | None, run_date: str,
                              sold_codes: set[str] | None = None) -> dict:
    """오늘 이미 계획·주문한 신규 종목 합집합(누적 상한 차감 입력).

    출처는 기존 계획 파일 1차 항목, 판단 로그의 planned/주문
    기록, 장중 로그의 주문 기록이다. 어느 한쪽이 지워져도 다른
    쪽이 남도록 합집합으로 세고 종목당 한 번만 센다. 출처
    귀속은 최초 기록을 고정한다: 판단 로그(선택 시점) -> 계획
    파일(candidate_source 저장분) -> 장중 로그 순으로 처음 본
    매수 출처를 쓴다. 옛 계획처럼 출처가 없으면 미상으로 남아
    깔때기가 두 출처 모두에서 차감한다(fail-closed).
    당일 매도한 종목도 쿼터 사용량은 복원되지 않지만, 자리는
    비므로 occupies_seat=False로 표시한다.
    계정 초기화 전 기록·계획은 제외한다. 생성 시각이 없는
    계획은 초기화 이후인지 증명할 수 없어 보수적으로 센다.
    이 함수는 매도 판단 전에 호출되므로 깨진 로그 값으로
    크래시하면 의무 매도가 막힌다(클로드 검수 M4).
    normalize_stock_code(list)는 크래시하지 않고 문자열화한
    가짜 코드를 만들 뿐이라, 코드 검증은 _valid_code로 하고
    코드가 깨진 사용 증거는 건마다 출처 미상 자리 표시를 따로
    만들어 세어 쿼터가 복원되지 않게 한다(챗지피티 검수 N5:
    복수 증거를 1건으로 뭉개면 그만큼 쿼터·자리가 되살아난다.
    같은 종목의 중복 증거인지 코드가 깨져 구분할 수 없으므로
    건별 집계가 보수적이며, 기존 출처 미상 차감 설계와 같은
    방향이라 신규 선택 전면 차단 대신 이쪽을 택했다).
    selected/items/계획 자체가 목록·dict가 아닌 경우도
    크래시 없이 건너뛴다.
    """
    sold = {_valid_code(c) for c in (sold_codes or set())} - {""}
    source_by_code: dict[str, str] = {}
    evidence: dict[str, list[str]] = {}

    def note_source(code: str, source) -> None:
        if code and source in BUY_SOURCES \
                and code not in source_by_code:
            source_by_code[code] = source

    def note_evidence(code: str, label: str) -> None:
        if code and label not in evidence.setdefault(code, []):
            evidence[code].append(label)

    raw_plan = load_plan(log_dir, run_date) if log_dir else None
    plan = raw_plan if isinstance(raw_plan, dict) else None
    plan_before_epoch = bool(
        plan and plan.get("created_at")
        and not after_account_epoch(plan.get("created_at"), None))
    plan_items = []
    if plan and not plan_before_epoch \
            and str(plan.get("plan_date") or run_date)[:10] == run_date:
        items = plan.get("items")
        plan_items = [i for i in items if isinstance(i, dict)] \
            if isinstance(items, (list, tuple)) else []

    stamp = run_date.replace("-", "")
    decision_records = list(_iter_jsonl_records(
        os.path.join(log_dir, f"decisions-{stamp}.jsonl"))) \
        if log_dir else []
    intraday_records = list(_iter_jsonl_records(
        os.path.join(log_dir, f"intraday-{stamp}.jsonl"))) \
        if log_dir else []

    # 출처 귀속(최초 고정): 선택 시점 기록인 판단 로그가 먼저다.
    for r in decision_records:
        if not after_account_epoch(r.get("run_at"), r.get("date")):
            continue
        code = _valid_code(r.get("stock_code"))
        if r.get("record_type") == "candidate_funnel":
            selected = r.get("selected")
            for item in selected if isinstance(
                    selected, (list, tuple)) else []:
                if isinstance(item, dict):
                    note_source(_valid_code(item.get("stock_code")),
                                item.get("candidate_source"))
        elif r.get("record_type") in (None, "decision",
                                      "candidate_queue"):
            if r.get("record_type") != "candidate_queue" \
                    or r.get("selected"):
                note_source(code, r.get("candidate_source"))
    for item in plan_items:
        note_source(_valid_code(item.get("stock_code")),
                    item.get("candidate_source"))
    for r in intraday_records:
        if after_account_epoch(r.get("run_at"), r.get("date")):
            note_source(_valid_code(r.get("stock_code")),
                        r.get("candidate_source"))

    # 사용 증거 합집합. 코드가 깨진 증거는 건마다 다른 출처
    # 미상 자리 표시로 세어 쿼터·자리가 복원되지 않게 한다
    # (M4·N5). 자리 표시는 정규화(normalize_stock_code)를
    # 거쳐도 그대로 남는 대문자 형태로 둔다.
    broken_evidence_count = 0

    def broken_placeholder() -> str:
        nonlocal broken_evidence_count
        broken_evidence_count += 1
        return f"__BROKEN_STOCK_CODE_{broken_evidence_count}__"

    for item in plan_items:
        tranche = item.get("tranche")
        if tranche == 2 and str(
                item.get("first_date") or "")[:10] != run_date:
            continue
        code = _valid_code(item.get("stock_code")) \
            or broken_placeholder()
        # pending/ordering/accepted/skipped 등 상태와 무관하게
        # 오늘 계획에 들어간 1차 종목은 쿼터를 쓴 것으로 센다.
        note_evidence(code, f"plan:{item.get('status') or 'unknown'}")
    for label, records in (("decisions", decision_records),
                           ("intraday", intraday_records)):
        for r in records:
            if not after_account_epoch(r.get("run_at"), r.get("date")):
                continue
            if _is_new_buy_evidence(r, run_date):
                note_evidence(
                    _valid_code(r.get("stock_code"))
                    or broken_placeholder(),
                    label)

    selections = [{
        "stock_code": code,
        "candidate_source": source_by_code.get(code),
        "occupies_seat": code not in sold,
        "evidence": labels,
    } for code, labels in evidence.items() if code]
    normalized = normalize_prior_new_selections(selections)
    evidence_by_code = {s["stock_code"]: s["evidence"]
                        for s in selections}
    for entry in normalized:
        entry["evidence"] = evidence_by_code.get(entry["stock_code"], [])
    by_source = {source: 0 for source in BUY_SOURCES}
    unknown = 0
    for entry in normalized:
        if entry["candidate_source"] in by_source:
            by_source[entry["candidate_source"]] += 1
        else:
            unknown += 1
    return {
        "selections": normalized,
        "codes": {e["stock_code"] for e in normalized},
        "source_by_code": {e["stock_code"]: e["candidate_source"]
                           for e in normalized},
        "count": len(normalized),
        "by_source": by_source,
        "unknown_source_count": unknown,
        "broken_evidence_count": broken_evidence_count,
        "plan_present": raw_plan is not None,
        "plan_before_epoch": plan_before_epoch,
        "plan_checksum_valid": bool(plan and verify_plan(plan)),
    }


def _price(client, code: str) -> int:
    info = client.stock_info(code)
    return abs(int(str(info.get("cur_prc", "0")).replace(",", "") or 0))


def collect_shadow_prices(client, needed_codes, injected_prices=None,
                          short_term_results=None):
    """그림자 체결·평가 가격: 현재가 우선, 실패 시 전일 종가 대체.

    전일 종가로 먼저 채우면 밤사이 악재의 갭 하락을 그림자만
    피한다(클로드 v2 재검수 치명 지적). 그래서 클라이언트가 있으면
    필요한 종목마다 현재가를 먼저 조회하고, 조회 실패나 0원일 때만
    단기 층 전일 종가(last_close)로 대체한다. 종목별 출처를
    price_sources에 남긴다(current/last_close_fallback/injected).
    주입 가격은 테스트·진단용으로 그대로 쓰되 출처를 injected로
    표시한다. 실제 주문은 내지 않는다.
    """
    prices = dict(injected_prices or {})
    sources = {code: "injected" for code in prices}
    last_closes = {}
    for code, verdict in (short_term_results or {}).items():
        last_close = ((verdict or {}).get("indicators") or {}).get(
            "last_close")
        if last_close:
            last_closes[code] = last_close
    for code in needed_codes:
        if code in prices:
            continue
        if client is not None:
            try:
                current = _price(client, code)
            except Exception as e:
                print(f"경고: 그림자 현재가 조회 실패 {code}: {e}",
                      file=sys.stderr)
                current = 0
            if current > 0:
                prices[code] = current
                sources[code] = "current"
                continue
        if code in last_closes:
            prices[code] = last_closes[code]
            sources[code] = "last_close_fallback"
    return prices, sources


def load_position_history(log_dir: str | None, run_date: str):
    """과거 로그에서 매수일과 재진입 금지 종목을 읽는다.

    매수일: 주문 접수(ordered=True) 기록의 가장 이른 날짜. 아침 판단
    로그(decisions-*)뿐 아니라 장중 실행 로그(intraday-*)의 매수
    접수와 severity 3 매도 접수도 읽는다. 장중 매수만 있고 아침
    로그가 없으면 매수일이 비어 severity 3 판정이 흔들리기 때문이다.
    재진입 금지: 접수된 severity 3 매도(sold=True)의
    reentry_ban_until(옛 기록은 매도일+90일)이 run_date 이후인 종목.
    dry-run 계획(sell_qty만 있음)이나 응답 불확실(sell_error)은
    실제로 판 것이 아니므로 금지를 만들지 않는다.
    """
    purchase_dates: dict[str, str] = {}
    reentry_bans: dict[str, str] = {}
    if not log_dir or not os.path.isdir(log_dir):
        return purchase_dates, reentry_bans
    # 대조 기록에 사유가 없어도 원래 의도가 severity3면 승계한다.
    _intents = {}
    for _name in sorted(os.listdir(log_dir)):
        if (_name.startswith("decisions-")
                or _name.startswith("intraday-")) \
                and _name.endswith(".jsonl"):
            _recs, _inv = _sanitize_log_records(list(_iter_jsonl_records(
                os.path.join(log_dir, _name))))
            _intents.update(intent_by_id(_recs))
    for name in sorted(os.listdir(log_dir)):
        if not ((name.startswith("decisions-")
                 or name.startswith("intraday-"))
                and name.endswith(".jsonl")):
            continue
        try:
            with open(os.path.join(log_dir, name), encoding="utf-8",
                     errors="replace") as f:
                lines = f.readlines()
        except OSError:
            continue
        for line in lines:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if not isinstance(r, dict):
                continue
            r = _sanitize_log_records([r])[0][0]
            code = r.get("stock_code")
            rdate = str(r.get("date") or "")
            if not code or not rdate or rdate > run_date:
                continue
            if not after_account_epoch(r.get("run_at"), rdate):
                continue  # 초기화 전 옛 계좌 기록은 상태로 되살리지 않음
            if r.get("record_type") not in ("sell", "intraday") \
                    and r.get("ordered"):
                if code not in purchase_dates or rdate < purchase_dates[code]:
                    purchase_dates[code] = rdate
            if ((r.get("record_type") in ("sell", "intraday")
                    and r.get("reason_code") == "sell_severity3"
                    and r.get("sold"))
                    or (r.get("record_type") == "reconciliation"
                        and r.get("order_side") == "sell"
                        and r.get("reconciliation_resolved") is True
                        and r.get("reconciliation_outcome") == "accepted"
                        and (not r.get("intent_id")
                             or (_intents.get(r["intent_id"]) is not None
                                 and is_valid_outcome(
                                     _intents[r["intent_id"]], r)))
                        and (r.get("reason_code") == "sell_severity3"
                             or str(r.get("trigger_key") or "")
                             .startswith("sev3:")
                             or (_intents.get(r.get("intent_id")) or {})
                             .get("reason_code")
                             == "sell_severity3"))):
                ban = r.get("reentry_ban_until")
                if not ban:
                    try:
                        ban = (date.fromisoformat(rdate) + timedelta(
                            days=SEVERITY3_REENTRY_BAN_DAYS)).isoformat()
                    except ValueError:
                        ban = None
                if ban and ban >= run_date:
                    if code not in reentry_bans or ban > reentry_bans[code]:
                        reentry_bans[code] = ban
    return purchase_dates, reentry_bans



def load_manual_exclusions(log_dir: str | None) -> set[str]:
    """수동 제외 종목코드 (logs/manual_exclusions.txt, 한 줄 한 종목).

    개장일 아침 정합성 검사에서 차단 우회 종목이 새로 나와도
    코드 패치 없이 종목코드만 추가해 신규 매수에서 빼기 위한
    입력이다(2027-01-01 개장 전 체크리스트 클로드 검수 M2).
    파일이 없으면 빈 집합이 기본값이다. '#' 뒤는 주석이다.
    유효하지 않은 줄은 조용히 무시하지 않고 예외를 낸다:
    제외하려던 종목이 오타로 빠지는 쪽이 더 위험하다.
    이 집합은 banned_codes에만 합쳐지며 매도 경로에는 쓰이지
    않으므로, 보유 종목을 넣어도 의무 매도는 막히지 않는다.
    """
    if not log_dir:
        return set()
    path = os.path.join(log_dir, "manual_exclusions.txt")
    if not os.path.isfile(path):
        return set()
    out: set[str] = set()
    with open(path, encoding="utf-8") as f:
        for lineno, line in enumerate(f, 1):
            token = line.split("#", 1)[0].strip()
            if not token:
                continue
            code = _valid_code(token)
            if not code or len(code) != 6 or not code.isascii() \
                    or not code.isalnum():
                raise ValueError(
                    f"manual_exclusions.txt {lineno}행 종목코드 무효: "
                    f"{token!r}")
            out.add(code)
    return out


def load_reconciliation_holds(log_dir: str | None, run_date: str,
                              strict: bool = False):
    """대조 전까지 보류할 종목 집합 (매수 보류, 매도 보류).

    불명 매수와 불명 severity3 매도는 대조 전까지 신규 매수·
    재계획을 보류한다(재진입 금지 누락을 메우는 장치, 감사 B').
    불명 매도는 같은 종목을 다시 팔아 목표를 넘기지 않도록
    매도도 보류한다. 해제는 잔고 자동 대조가 아니라
    reconciliation 기록으로만 한다. 계정 초기화 전 기록 제외.
    당일 부분 수량으로 접수된 긴급 전량 매도(sell_critical/
    sell_severity3, sell_qty<held_qty)도 종목 단위 매도 보류에
    넣는다(챗지피티 재검수 H4): 트리거 키가 바뀌어도(다른
    접수번호, critical↔severity 3 전환) 잔량+미체결을 넘는
    중복 매도를 막는다. 일반 부분 축소 매도는 제외한다.
    해제는 익일 daily 처리(시도 날짜가 과거면 보류 아님)나
    전량 대조 기록이다. 전량 대조는 완료 상태 전환이지 같은
    트리거 잔량 재주문이 아니며, 실제 주문 내역 근거가 있어야
    한다(부분 접수 4주를 10주로 기록해 해제 금지, M6).
    부분 접수 보류는 출처별로 따로 관리한다(챗지피티 최종
    재검수 H7): intent_id가 있는 부분 접수는 ID별 보류라
    ID 없는 대조나 다른 ID 대조로 풀리지 않고, 같은 ID의
    부분 접수 확인 대조도 보류를 유지하며, 같은 ID의 유효한
    전량 확인(sell_qty>=held_qty 명시)이나 익일 정책으로만
    풀린다. 수량 없는 접수 확인으로는 풀리지 않는다.
    ID 없는 부분 접수는 ID 없는 대조의 전량 확인으로만
    풀리는 구형 출처로 따로 둔다.
    """
    buy_hold_from_buy: set[str] = set()
    buy_hold_from_sev3_sell: set[str] = set()
    sell_hold: set[str] = set()
    if not log_dir or not os.path.isdir(log_dir):
        return set(), sell_hold
    records = []
    for name in sorted(os.listdir(log_dir)):
        if not ((name.startswith("decisions-")
                 or name.startswith("intraday-"))
                and name.endswith(".jsonl")):
            continue
        if log_file_before_account_epoch(name):
            # 초기화 전 옛 계좌 파일은 strict 중단 근거가
            # 아니다. 기록 단위 epoch 필터와 같은 경계다.
            continue
        for idx, r in enumerate(_iter_jsonl_records(
                os.path.join(log_dir, name), strict=strict)):
            rdate = str(r.get("date") or "")
            if rdate and rdate > run_date:
                continue
            if not after_account_epoch(r.get("run_at"), rdate or None):
                continue
            records.append((rdate, str(r.get("run_at") or ""), name, idx, r))
    _sanitized, invalid_intent_codes = _sanitize_log_records(
        [r for *_x, r in records], strict_unknown_code=True)
    records = [(d, t, n, i, _sanitized[k])
               for k, (d, t, n, i, _r) in enumerate(records)]
    buy_hold_from_buy |= invalid_intent_codes
    sell_hold |= invalid_intent_codes
    paired = outcome_intent_ids([r for *_x, r in records])
    _abort_unscoped_broken_code_orders(
        [r for *_x, r in records], paired)
    intents_map = intent_by_id([r for *_x, r in records])
    # 짝 없는 의도에서 온 보류는 ID가 맞는 대조로만 풀린다.
    # 다른 ID·ID 없는 대조가 종목 단위로 지우지 못하게 분리한다
    # (재검수 H5). 충돌 결과가 있는 의도는 paired에 없어 남는다.
    intent_hold_by_id: dict = {}
    # 부분 접수 보류 출처(H7). 종목 단위 sell_hold에 섞으면
    # ID 없는/다른 ID 매도 대조 한 건이 sell_hold를 지워
    # 부분 접수 보류까지 해제해 버린다. ID 있는 부분 접수는
    # ID별로, ID 없는 부분 접수는 구형 출처로 분리한다.
    partial_hold_by_id: dict = {}
    partial_hold_no_id: set[str] = set()
    for _d, _t, _n, _i, r in sorted(records):
        code = r.get("stock_code")
        if not code:
            continue
        if is_order_intent(r):
            if r["intent_id"] in paired:
                continue  # 결과 기록 쪽 판정을 따른다
            intent_hold_by_id[r["intent_id"]] = (
                code, r.get("order_side"), r.get("reason_code"))
            continue
        if is_reconciliation_resolution(r):
            # 쪽별로만 해제한다(교차 해제 방지). intent_id가 있는
            # 대조는 그 의도가 검증된 짝일 때만 유효하고, ID 없는
            # 대조는 의도 보류를 지우지 못한다.
            rid = r.get("intent_id")
            intent = intents_map.get(rid) if rid else None
            if rid:
                if (rid not in paired or intent is None
                        or not is_valid_outcome(intent, r)):
                    continue
                intent_hold_by_id.pop(rid, None)
            # ID 없는 대조는 ID 없는 구형 기록의 보류만 푼다.
            # intent_id가 있는 주문은 ID 단위로만 풀린다.
            # 부분 접수 보류도 출처가 맞는 대조로만 풀린다(H7):
            # ID 있는 부분 접수는 같은 ID 전량 확인으로만,
            # ID 없는 부분 접수는 ID 없는 전량 확인으로만.
            if r.get("order_side") == "buy":
                if not rid:
                    buy_hold_from_buy.discard(code)
            elif r.get("order_side") == "sell":
                if _is_partial_urgent_sell(r, intent, run_date):
                    # 부분 접수 확인 대조는 해제가 아니다: 당일
                    # 종목 단위 보류를 출처별로 유지한다(H4/H7).
                    # 전량 대조(sell_qty>=held_qty)만 아래
                    # 해제로 간다.
                    if rid:
                        partial_hold_by_id[rid] = code
                    else:
                        partial_hold_no_id.add(code)
                else:
                    if _sell_coverage(r, intent) == "full":
                        # 유효한 전량 확인만 부분 접수 보류를
                        # 푼다. 수량 없는 확인(unknown)은 풀지
                        # 않는다(H1/M6).
                        if rid:
                            partial_hold_by_id.pop(rid, None)
                        else:
                            partial_hold_no_id.discard(code)
                    if not rid:
                        sell_hold.discard(code)
                        buy_hold_from_sev3_sell.discard(code)
            continue
        if needs_reconciliation(r, "buy") or \
                needs_reconciliation(r, "sell"):
            if r.get("intent_id"):
                intent_hold_by_id[r["intent_id"]] = (
                    code, r.get("order_side"), r.get("reason_code"))
            elif needs_reconciliation(r, "buy"):
                buy_hold_from_buy.add(code)
            else:
                sell_hold.add(code)
                if r.get("reason_code") == "sell_severity3":
                    buy_hold_from_sev3_sell.add(code)
        elif _is_partial_urgent_sell(
                r, intents_map.get(r.get("intent_id")), run_date):
            # 당일 부분 접수된 긴급 전량 매도는 트리거가 바뀌어도
            # 종목 단위로 보류한다(H4). 일반 부분 축소는 제외.
            # 보류 출처를 분리한다(H7): ID 있으면 ID별, 없으면
            # 구형 출처. ID 없는/다른 ID 대조로 풀리지 않는다.
            if _valid_intent_id(r.get("intent_id")):
                partial_hold_by_id[r["intent_id"]] = code
            else:
                partial_hold_no_id.add(code)
    intent_buy_hold = {c for c, side, reason
                       in intent_hold_by_id.values()
                       if side == "buy" or reason == "sell_severity3"}
    intent_sell_hold = {c for c, side, _r
                        in intent_hold_by_id.values()
                        if side == "sell"}
    return (buy_hold_from_buy | buy_hold_from_sev3_sell
            | intent_buy_hold), (sell_hold | intent_sell_hold
                                 | set(partial_hold_by_id.values())
                                 | partial_hold_no_id)


def load_quality_history(log_dir: str | None, run_date: str) -> dict:
    """과거 판단 로그에서 종목별 최근 품질 점수.

    보유 종목은 오늘 후보가 아니라 품질 점수가 없다. 매수 당시
    품질 점수를 이어붙여야 정상 목표 비중이 확신 배수를 잃지
    않는다(경고 축소 목표가 과도하게 작아지는 것 방지).
    """
    quality: dict[str, float] = {}
    if not log_dir or not os.path.isdir(log_dir):
        return quality
    for name in sorted(os.listdir(log_dir)):
        if not (name.startswith("decisions-") and name.endswith(".jsonl")):
            continue
        try:
            with open(os.path.join(log_dir, name), encoding="utf-8",
                     errors="replace") as f:
                lines = f.readlines()
        except OSError:
            continue
        for line in lines:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if not isinstance(r, dict):
                continue
            code = _valid_code(r.get("stock_code"))
            rdate = str(r.get("date") or "")
            if not code or not rdate or rdate > run_date:
                continue
            if not after_account_epoch(r.get("run_at"), rdate):
                continue
            q = r.get("candidate_quality_score")
            if q is None:
                q = r.get("quality_score")
            # NaN/inf/bool 품질은 기록에 NaN을 남기고 배분을 흔든다.
            if _is_finite_number(q) \
                    and r.get("record_type") in (None, "decision"):
                quality[code] = float(q)
    return quality


def attach_quality(items: list[dict], selected_by_code: dict,
                   quality_history: dict) -> list[dict]:
    """배분 입력에 품질 점수를 붙인다. 오늘 선택분이 이력보다 우선."""
    out = []
    for item in items:
        e = dict(item)
        code = e.get("stock_code")
        selected = selected_by_code.get(code) or {}
        q = selected.get("quality_score")
        if q is None:
            q = e.get("quality_score", quality_history.get(code))
        if q is not None:
            e["quality_score"] = q
        out.append(e)
    return out

def today_ordered_amount(log_dir: str | None, run_date: str) -> int:
    """오늘 이미 주문한 매수 금액 합계(판단 로그 + 장중 실행 로그).

    같은 날 두 번 실행하면 각 실행이 원금 전체를 다시 나눠 총
    매입이 원금을 넘는 사고가 있었다(2026-12-30). 배분 전에 오늘
    주문분을 차감하는 가드의 입력이다. 수량x가격이 있으면 그 값을,
    없으면 계획 금액(order_amount_krw/planned_amount_krw)을 쓴다.
    """
    if not log_dir:
        return 0
    total = 0
    stamp = run_date.replace("-", "")
    for name in (f"decisions-{stamp}.jsonl", f"intraday-{stamp}.jsonl"):
        path = os.path.join(log_dir, name)
        if not os.path.exists(path):
            continue
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                lines = fh.readlines()
        except OSError:
            continue
        for line in lines:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if not isinstance(r, dict) or r.get("record_type") == "sell":
                continue
            # 불명 매수도 현금이 쓰였을 수 있어 차감한다(감사 E').
            if r.get("ordered") is not True \
                    and not needs_reconciliation(r, "buy"):
                continue
            if not after_account_epoch(r.get("run_at"), r.get("date")):
                continue  # 옛 계좌 주문분이 새 계좌 현금을 깎지 않게
            qty, price = r.get("order_qty"), r.get("current_price")
            amount = None
            if _is_finite_number(qty) and _is_finite_number(price) \
                    and qty > 0 and price != 0:
                # 키움 현재가는 하락 시 음수 표기라 절댓값이 금액이다.
                amount = int(qty) * abs(int(price))
            else:
                for key in ("order_amount_krw", "planned_amount_krw"):
                    v = r.get(key)
                    if _is_finite_number(v) and v > 0:
                        amount = int(v)
                        break
            if amount is None:
                # 주문했는데 금액을 모르면 현금이 다 쓰인 것으로 본다.
                # 음수/NaN/문자열 금액으로 차감이 음수가 되거나
                # 크래시해 계획·로그가 끊기는 것을 막는다.
                amount = DEFAULT_CAPITAL
            total += amount
    return total


def allocatable_cash(capital: int, cash: dict | None,
                     today_ordered: int,
                     injected_cash: int | None = None) -> int:
    """이번 실행에서 매수에 쓸 수 있는 현금 상한.

    실제 계좌 조회가 있으면 장중 실행과 같은 함수
    (allocatable_cash_from_detail)로 D+2 추정예수금과 미수불가
    100% 주문가능금액 중 작은 쪽을 쓴다. 둘 다 오늘 체결분이
    반영돼 있어 today_ordered를 다시 빼지 않는다. 조회가 없으면
    (테스트/진단) 원금에서 오늘 주문분을 뺀다.
    """
    ordered = today_ordered if _is_finite_number(today_ordered) else 0
    ordered = max(0, int(ordered))
    if injected_cash is not None:
        if not _is_finite_number(injected_cash):
            return 0
        return max(0, int(injected_cash) - ordered)
    if cash is not None:
        return allocatable_cash_from_detail(cash)
    if not _is_finite_number(capital):
        return 0
    return max(0, int(capital) - ordered)


def _attach_candidate_sources(items: list[dict], records: list[dict],
                              source_by_code: dict | None = None) -> None:
    """계획 항목에 candidate_source를 저장한다(출처별 누적 복원용).

    우선순위는 최초 귀속(source_by_code: 판단 로그 -> 기존 계획)
    > 항목에 이미 저장된 출처 > 이번 실행 판단 기록이다. 분할
    2차는 매수 출처를 모르면 staged_confirmation으로 표시한다.
    execution_window 체크섬 필드에 candidate_source가 없어
    저장해도 계획 무결성 검증은 깨지지 않는다. 출처 변조는
    판단 로그의 최초 귀속이 우선하므로 쿼터 계산에 닿지 않는다.
    """
    record_source = {}
    for r in records or []:
        if r.get("record_type") in (None, "decision"):
            code = normalize_stock_code(r.get("stock_code"))
            if code and r.get("candidate_source"):
                record_source.setdefault(code, r["candidate_source"])
    for item in items or []:
        code = normalize_stock_code(item.get("stock_code"))
        item["stock_code"] = code
        source = (source_by_code or {}).get(code)
        if source not in BUY_SOURCES:
            source = item.get("candidate_source")
        if source not in BUY_SOURCES:
            source = record_source.get(code)
        if source not in BUY_SOURCES and item.get("tranche") == 2:
            source = SOURCE_STAGED
        if source not in BUY_SOURCES and source != SOURCE_STAGED:
            source = None
        item["candidate_source"] = source
        item["candidate_sources"] = [source] if source else []


def _trim_new_plan_items(new_items: list[dict], prior_selections,
                         held_codes: set[str] | None = None,
                         reserved_codes: set[str] | None = None,
                         run_date: str | None = None):
    """계획 저장 직전 하루 누적 상한 재검사(잠금 안에서 호출).

    선택 시점 차감 뒤 동시 실행·장중 주문으로 사용량이 늘었을 수
    있어, 새 1차 항목을 기존 사용량에 합산해 하루 6·출처당 3·
    보유 자리 20을 넘는 항목을 잘라낸다. 출처 미상은 두 출처
    모두에서 차감한다. 분할 2차는 신규가 아니라 자르지 않는다.
    반환: (남긴 항목, 잘린 항목[{stock_code, reason}]).
    """
    prior = normalize_prior_new_selections(prior_selections)
    prior_codes = {e["stock_code"] for e in prior}
    taken = {source: 0 for source in BUY_SOURCES}
    for entry in prior:
        if entry["candidate_source"] in taken:
            taken[entry["candidate_source"]] += 1
        else:
            for source in BUY_SOURCES:
                taken[source] += 1
    total = len(prior)
    seat_occupied = {normalize_stock_code(c)
                     for c in (held_codes or set())}
    seat_occupied |= {normalize_stock_code(c)
                      for c in (reserved_codes or set())}
    seat_occupied |= {e["stock_code"] for e in prior
                      if e["occupies_seat"]}
    seat_occupied.discard("")
    kept: list[dict] = []
    dropped: list[dict] = []
    for item in new_items or []:
        code = normalize_stock_code(item.get("stock_code"))
        item["stock_code"] = code
        if item.get("tranche") == 2 and str(
                item.get("first_date") or "")[:10] != (run_date or ""):
            kept.append(item)
            continue
        source = item.get("candidate_source")
        if source not in BUY_SOURCES:
            source = None
        if code in prior_codes:
            dropped.append({"stock_code": code,
                            "reason": "오늘 기존 계획·주문과 중복"})
            continue
        if total >= MAX_NEW_PER_DAY:
            dropped.append({"stock_code": code,
                            "reason": f"하루 신규 {MAX_NEW_PER_DAY}종목 "
                                      "누적 상한 도달"})
            continue
        if source is not None and taken[source] >= MAX_NEW_PER_SOURCE:
            dropped.append({"stock_code": code,
                            "reason": f"출처당 {MAX_NEW_PER_SOURCE}종목 "
                                      "누적 상한 도달"})
            continue
        if source is None and any(
                taken[s] >= MAX_NEW_PER_SOURCE for s in BUY_SOURCES):
            dropped.append({"stock_code": code,
                            "reason": "출처 미상이라 출처당 누적 상한을 "
                                      "보장할 수 없어 제외"})
            continue
        if code not in seat_occupied \
                and len(seat_occupied) >= MAX_HOLDINGS:
            dropped.append({"stock_code": code,
                            "reason": f"최대 보유 {MAX_HOLDINGS}종목 "
                                      "자리 없음(미체결 계획 포함)"})
            continue
        kept.append(item)
        total += 1
        if source is not None:
            taken[source] += 1
        else:
            for s in BUY_SOURCES:
                taken[s] += 1
        seat_occupied.add(code)
    return kept, dropped


def _clean_staged_state(staged_state: dict):
    """분할 상태 정규화. 반환: (정리된 dict, 신규 선택 차단 여부).

    - 정규화 키 충돌(A 접두사·정수 표기 등 같은 종목이 두 키로
      들어옴)은 어느 쪽 금액이 맞는지 알 수 없어 해당 종목을
      자리 점유만 남긴 손상 항목으로 만들고 신규 선택을 막는다
      (챗지피티 검수 N4). 깨진 키도 자리 범위를 알 수 없어
      같은 방식으로 신규 선택을 막는다.
    - 음수·비유한 remaining_amount_krw, 음수·비유한
      target_amount_krw, dict 아닌 항목, 이미 손상으로 표시된
      항목은 손상 분류(금액 0, 자리 점유)로 남긴다. 음수를
      완료로 보면 자리가 풀려 신규 쿼터가 되살아난다.
    - remaining 0원은 완료 상태로 그대로 둔다(자리 점유 아님,
      손상 아님).
    """
    clean: dict[str, dict] = {}
    block_new = False
    invalid = {"remaining_amount_krw": 0, "staged_state_invalid": True}
    for raw_code, state in staged_state.items():
        code = _valid_code(raw_code)
        if not code:
            block_new = True
            continue
        if code in clean:
            block_new = True
            clean[code] = dict(invalid)
            continue
        if not isinstance(state, dict) \
                or state.get("staged_state_invalid") is True:
            clean[code] = dict(invalid)
            continue
        remaining = state.get("remaining_amount_krw")
        target = state.get("target_amount_krw")
        if not _is_finite_number(remaining) or remaining < 0 \
                or ("target_amount_krw" in state
                    and (not _is_finite_number(target) or target < 0)):
            clean[code] = dict(invalid)
            continue
        clean[code] = dict(state)
    return clean, block_new


def run_daily(candidates: list[str] | None = None,
              scores: dict | None = None,
              held_codes: set[str] | None = None,
              holdings: list[dict] | None = None,
              execute: bool = False,
              client=None,
              capital: int = DEFAULT_CAPITAL,
              max_per_stock: int = DEFAULT_MAX_PER_STOCK,
              log_dir: str | None = LOG_DIR,
              run_date: str | None = None,
              disclosure_warnings: dict | None = None,
              short_term_results: dict | None = None,
              sell_disclosures: dict | None = None,
              sell_short_terms: dict | None = None,
              purchase_dates: dict | None = None,
              reentry_bans: dict | None = None,
              plan_only: bool = False,
              staged_state: dict | None = None,
              llm_warnings_path: str | None = None,
              shadow: bool = True,
              shadow_prices: dict | None = None,
              shadow_state: dict | None = None,
              shadow_disclosure_failed_codes: set[str] | None = None,
              use_funnel: bool | None = None,
              candidate_rows: dict | None = None,
              candidate_market: dict | None = None,
              candidate_disclosures: dict | None = None,
              candidate_short_terms: dict | None = None,
              liquidity_seed_codes: list[str] | None = None,
              liquidity_ranking_failed: bool = False,
              available_cash_krw: int | None = None,
              today_ordered_krw: int | None = None,
              ml_scores: dict | None = None,
              ml_brake_enabled: bool = True,
              prior_new_selections=None) -> list[dict]:
    """하루치 판단을 수행하고 기록 목록을 반환한다. log_dir가 있으면 JSONL에 추가.

    순서: 보유 종목 매도 판단 -> 후보 매수 판단. 매도 기록은
    record_type="sell", 매수 판단 기록은 record_type="decision"이다.
    scores/client/disclosure_warnings/holdings를 주입하면 네트워크 없이
    테스트할 수 있다. 실제 실행에서는 잔고(kt00018)로 보유 종목을
    조회해 매도 판단을 먼저 하고, 같은 날 판 종목은 매수에서 제외한다.
    execute=True는 plan_only=True와 함께일 때만 허용한다. 매도는
    아침에 실행하고 매수는 실행 계획 파일만 남긴다. execute만으로
    매수를 직접 주문하는 경로는 확인형 분할 우회라 거부한다.
    계획 항목 기록에는
    planned_amount_krw/tranche가 붙고 order_status="planned"가 된다.
    LLM 경고 파일(log_dir/llm_warnings.json, 또는 llm_warnings_path)이
    있으면 규칙 경고 위에 적용한다. 내릴 수 없고 접수번호 인용 시에만
    최대 +1단계다. 파일이 없으면 규칙 경고만 쓴다.
    shadow=True(기본)면 같은 통과 종목/경고/단기 판정으로 그림자
    포트폴리오 2종을 가상 리밸런싱해 record_type="shadow" 기록을
    뒤에 붙인다. 실제 주문은 나가지 않는다. 가격은 shadow_prices
    주입 > 단기 층 전일 종가 > 실제 실행 시 현재가 조회 순으로 채우고,
    가격 없는 종목은 가상 거래에서 빠진다.
    candidates를 주지 않으면 후보 깔때기를 쓴다(use_funnel=False면
    옛 50개 유니버스). 깔때기에서는 보유 종목과 선택된 신규 최대
    6종목만 매수 판단 기록이 되고, 단계별 통과 수/대기열/관심 급증/
    위험 감시 패널은 별도 record_type으로 남는다. candidate_*를
    주입하면 네트워크 없이 깔때기를 테스트할 수 있다.
    """
    # 자본·상한은 NaN이면 비교가 전부 거짓이라 가드를 통과한다.
    if not _is_finite_number(capital) or capital <= 0 \
            or not _is_finite_number(max_per_stock) \
            or max_per_stock <= 0:
        raise ValueError("원금·종목당 상한은 양의 유한한 숫자여야 합니다.")
    for _name, _val in (
            ("scores", scores), ("candidate_market", candidate_market),
            ("candidate_disclosures", candidate_disclosures),
            ("candidate_short_terms", candidate_short_terms),
            ("disclosure_warnings", disclosure_warnings),
            ("short_term_results", short_term_results),
            ("sell_disclosures", sell_disclosures),
            ("sell_short_terms", sell_short_terms),
            ("purchase_dates", purchase_dates),
            ("reentry_bans", reentry_bans),
            ("ml_scores", ml_scores),
            ("shadow_prices", shadow_prices),
            ("shadow_state", shadow_state)):
        if _val is not None and not isinstance(_val, dict):
            raise TypeError(f"{_name}는 dict여야 합니다: "
                            f"{type(_val).__name__}")
    if candidate_rows is not None and not isinstance(
            candidate_rows, (dict, list, tuple)):
        raise TypeError("candidate_rows는 dict/목록이어야 합니다: "
                        f"{type(candidate_rows).__name__}")
    if (execute or plan_only) and (capital <= 0
                                   or capital > DEFAULT_CAPITAL
                                   or max_per_stock <= 0
                                   or max_per_stock
                                   > DEFAULT_MAX_PER_STOCK):
        # CLI 가드와 같은 규칙을 함수 진입점에도 둔다. import 직접
        # 호출이 config 단일 출처를 우회하면 안 된다(클로드 지적).
        raise ValueError("실행 경로의 원금·종목당 상한은 config 값을 "
                         "넘을 수 없습니다.")
    if candidates is not None:
        # 문자열은 문자 분해되고 중복 후보는 계획 중복이 된다.
        explicit_candidates = []
        _seen_c: set[str] = set()
        if isinstance(candidates, (str, bytes, dict)):
            raise TypeError("candidates는 종목코드 목록이어야 합니다: "
                            f"{type(candidates).__name__}")
        for _c in candidates:
            _code = _valid_code(_c)
            if not _code:
                raise ValueError(
                    f"candidates에 유효하지 않은 종목코드: {_c!r}")
            if _code not in _seen_c:
                _seen_c.add(_code)
                explicit_candidates.append(_code)
        explicit_candidates = explicit_candidates or None
    else:
        explicit_candidates = None
    run_date = run_date or kst_today().isoformat()  # decide 신선도 기준일
    if not isinstance(run_date, str):
        raise TypeError(f"run_date는 YYYY-MM-DD 문자열이어야 합니다: "
                        f"{run_date!r}")
    # 날짜 형식이 깨지면 신선도·로그 파일명이 전부 어긋난다.
    run_date = date.fromisoformat(run_date).isoformat()
    run_at = datetime.now().astimezone().isoformat(timespec="seconds")
    held_codes = _code_set_input(held_codes, "held_codes")
    real_run = scores is None and candidate_rows is None
    if use_funnel is None:
        use_funnel = explicit_candidates is None and (
            real_run or candidate_rows is not None)
    candidates = explicit_candidates or [c for c, _n, _b in UNIVERSE]
    # LLM 경고 파일: 명시 경로가 없으면 log_dir 아래 파일을 본다.
    # 파일이 없으면 load 쪽에서 빈 dict가 돼 규칙 경고만 쓴다.
    if llm_warnings_path is None and log_dir:
        llm_warnings_path = os.path.join(log_dir, "llm_warnings.json")

    if execute and not plan_only:
        # 직접 매수는 확인형 분할(첫날 절반, 다음 날 재통과 시
        # 나머지)을 우회한다. 2026-12-30에 이 경로로 목표 전액이
        # 주문된 사고가 있어 진입점에서 거부한다. 매도 실행과
        # 매수 계획은 --plan-only --execute, 실제 매수는 장중
        # 실행 창(intraday_check)이 계획 항목으로만 한다.
        raise RuntimeError(
            "직접 매수 실행은 확인형 분할 우회라 금지합니다. "
            "--plan-only --execute로 계획만 만들고 장중 실행 창에서 "
            "주문하세요.")
    if execute:
        if log_dir == "":
            raise RuntimeError(
                "실주문에는 log_dir가 필요합니다(의도 기록·잠금 없이 "
                "주문하지 않음).")
        if client is None:
            raise RuntimeError("--execute에는 키움 클라이언트가 필요합니다.")
        if not getattr(client, "mock", False):
            raise RuntimeError("실계좌 주문은 비활성화되어 있습니다(모의투자만 허용).")

    # 보유 종목: 실제 실행이면 잔고에서 조회. 실패하면 전체 중단.
    # 보유를 모른 채 매수하면 중복 매수와 의무 매도 누락이 생긴다.
    if holdings is None and client is not None and (
            real_run or ((execute or plan_only)
                         and hasattr(client, "holdings_detail"))):
        try:
            holdings = _validate_holdings(client.holdings_detail())
        except Exception as e:
            raise RuntimeError(f"잔고 조회 실패로 중단: {e}") from e
    already_bought_today, already_sold_today = today_traded_codes(
        log_dir, run_date)
    # 조회 결과가 None/깨진 모양이면 보유 없음으로 속이지 않는다.
    # 주입된 보유도 같은 검증을 거친다(중복 매도·중복 행 방지).
    holdings = _validate_holdings(holdings) if holdings is not None else []
    held_codes |= {h["stock_code"] for h in holdings}
    # 하루 누적 상한: 오늘 기존 계획·주문 기록에서 이미 쓴 신규
    # 쿼터를 먼저 센다. 재실행해도 6/3/20이 리셋되지 않는다.
    if prior_new_selections is None:
        prior_usage = today_new_selection_usage(
            log_dir, run_date, sold_codes=already_sold_today)
        prior_new_selections = prior_usage["selections"]
    else:
        prior_new_selections = normalize_prior_new_selections(
            prior_new_selections)
        prior_usage = {
            "selections": prior_new_selections,
            "codes": {e["stock_code"] for e in prior_new_selections},
            "source_by_code": {
                e["stock_code"]: e["candidate_source"]
                for e in prior_new_selections},
            "count": len(prior_new_selections),
            "injected": True,
        }
    prior_new_codes = {e["stock_code"] for e in prior_new_selections}
    if purchase_dates is None or reentry_bans is None:
        hist_purchase, hist_bans = load_position_history(log_dir, run_date)
        purchase_dates = hist_purchase if purchase_dates is None else purchase_dates
        reentry_bans = hist_bans if reentry_bans is None else reentry_bans
    quality_history = load_quality_history(log_dir, run_date)
    purchase_dates = {_valid_code(k): v
                      for k, v in (purchase_dates or {}).items()
                      if _valid_code(k)}
    reentry_bans = {_valid_code(k): v
                    for k, v in (reentry_bans or {}).items()
                    if _valid_code(k)}
    banned_codes = set(reentry_bans)
    # 불명 주문 대조 보류: 90일 재진입 금지와 다른 상태다.
    # 대조 기록이 남기 전까지 신규 매수·재계획에서 뺀다.
    reconciliation_buy_hold, reconciliation_sell_hold = \
        load_reconciliation_holds(log_dir, run_date)
    banned_codes |= reconciliation_buy_hold
    # 수동 제외: 신규 매수만 막고 매도 경로는 건드리지 않는다.
    banned_codes |= load_manual_exclusions(log_dir)
    for h in holdings:
        if not h.get("purchase_date") and purchase_dates.get(h["stock_code"]):
            h["purchase_date"] = purchase_dates[h["stock_code"]]

    # ML 보조 점수: 실제 실행에서만 조회한다. 실패하면 브레이크
    # 없이 진행하되 기록에 남긴다(보조 층 실패가 규칙 판단을
    # 막지 않는다). 주입된 점수가 있으면 그대로 쓴다(테스트).
    ml_score_error = None
    if ml_scores is None and real_run and ml_brake_enabled:
        try:
            ml_scores = fetch_ml_scores()
        except Exception as e:
            ml_scores = {}
            ml_score_error = f"ML 점수 조회 실패: {e}"
            print(f"경고: {ml_score_error}, 브레이크 없이 진행",
                  file=sys.stderr)
    ml_scores = ml_scores or {}

    candidate_result = None
    staged_reserved_codes: set[str] = set()
    staged_block_new = False
    candidate_fetch_counts: dict = {}
    candidate_error = None
    score_dropped_codes: list[str] = []
    selected_by_code: dict[str, dict] = {}
    if use_funnel:
        if staged_state is None:
            try:
                staged_state = load_staged_state(log_dir, run_date)
            except Exception as e:
                # 분할 상태를 모르면 신규 매수는 막고(아래 깔때기
                # 실패 처리) 보유 매도 판단은 계속한다.
                staged_state = {}
                candidate_rows = {}
                candidate_error = f"분할 상태 조회 실패: {e}"
                print(f"경고: {candidate_error}", file=sys.stderr)
        if not isinstance(staged_state, dict):
            # 조회 예외 경로와 동일하게 신규 매수를 막는다.
            # 형식만 비우고 후보 입력을 남기면 분할 2차 대기
            # 자리를 모른 채 신규 선택이 진행된다(검수 M2).
            staged_state = {}
            candidate_rows = {}
            candidate_error = candidate_error or "분할 상태 형식이 깨짐"
            print(f"경고: {candidate_error}", file=sys.stderr)
        # 깨진 분할 항목은 자리 점유로만 남기고 금액은 0으로 둔다.
        # 정규화 키 충돌·깨진 키는 신규 선택 자체를 막는다(N4).
        staged_state, staged_block_new = _clean_staged_state(
            staged_state)
        if staged_block_new:
            candidate_rows = {}
            candidate_error = candidate_error or (
                "분할 상태 종목코드 충돌/깨진 키로 신규 선택 차단")
            print(f"경고: {candidate_error}", file=sys.stderr)
        # 확인형 분할 2차 대기 종목은 신규 쿼터를 쓰지 않지만
        # 보유 자리는 점유한다(보유에 이미 있으면 이중 계산 없음).
        staged_reserved_codes = {
            c for c, s in staged_state.items()
            if s.get("remaining_amount_krw", 0) > 0
            or s.get("staged_state_invalid")}
        if candidate_rows is None:
            try:
                candidate_rows = fetch_candidate_rows()
            except Exception as e:
                # 깔때기 입력 실패 시 옛 유니버스로 되돌아가지 않는다.
                # 신규 후보 없이 보유 종목 판단만 남긴다(fail-closed).
                candidate_rows = {}
                candidate_error = f"후보 입력 조회 실패: {e}"
                print(f"경고: {candidate_error}", file=sys.stderr)
        if candidate_market is None or candidate_disclosures is None \
                or candidate_short_terms is None:
            if real_run and client is not None and candidate_rows:
                try:
                  inputs = collect_candidate_inputs(
                      candidate_rows, client, held_codes=held_codes,
                      banned_codes=banned_codes,
                      disclosure_checker=lambda codes: check_disclosures(
                          codes, llm_warnings_path=llm_warnings_path,
                          today=date.fromisoformat(run_date)),
                      run_date=run_date,
                      ml_scores=ml_scores if ml_brake_enabled else {},
                      prior_new_selections=prior_new_selections,
                      reserved_codes=staged_reserved_codes)
                  candidate_market = inputs["market"] \
                      if candidate_market is None else candidate_market
                  candidate_disclosures = inputs["disclosures"] \
                      if candidate_disclosures is None else candidate_disclosures
                  candidate_short_terms = inputs["short_terms"] \
                      if candidate_short_terms is None else candidate_short_terms
                  if liquidity_seed_codes is None:
                      liquidity_seed_codes = inputs["liquidity_seed_codes"]
                  liquidity_ranking_failed = (
                      liquidity_ranking_failed
                      or inputs.get("liquidity_ranking_failed", False))
                  candidate_fetch_counts = inputs["fetch_counts"]
                except Exception as e:
                  # 입력 수집 실패가 의무 매도를 막으면 안 된다.
                  # 신규 후보 없이 보유 판단만 남긴다(fail-closed).
                  candidate_error = f"후보 입력 수집 실패: {e}"
                  print(f"경고: {candidate_error}", file=sys.stderr)
                  candidate_rows = {}
                  candidate_market = {}
                  candidate_disclosures = {}
                  candidate_short_terms = {}
            else:
                candidate_market = candidate_market or {}
                candidate_disclosures = candidate_disclosures or {}
                candidate_short_terms = candidate_short_terms or {}
        try:
            candidate_result = build_candidates(
            candidate_rows, market=candidate_market,
            disclosures=candidate_disclosures,
            short_terms=candidate_short_terms,
            held_codes=held_codes, banned_codes=banned_codes,
            liquidity_seed_codes=liquidity_seed_codes,
            liquidity_ranking_failed=liquidity_ranking_failed,
            run_date=run_date,
            ml_scores=ml_scores if ml_brake_enabled else {},
            # 1주 미만 건너뛰기(N4) 예상 금액은 실제 자본금 기준이다.
            capital_krw=capital,
            prior_new_selections=prior_new_selections,
            reserved_codes=staged_reserved_codes)
        except Exception as e:
            # 깔때기 계산 실패도 신규 매수만 막고 매도는 계속한다.
            candidate_error = f"후보 깔때기 계산 실패: {e}"
            print(f"경고: {candidate_error}", file=sys.stderr)
            # 빈 입력 재호출도 같은 이유로 실패할 수 있어 최소
            # 결과 모양을 직접 만든다(신규 선택 0).
            candidate_result = {
                "rule_version": "funnel_error",
                "selected": [], "skipped": [], "queues": {},
                "surge_watch": [], "watch_panel": [],
                "rows_by_code": {},
                "stage_counts": {
                    "all_scores": 0, "safe_grey": 0, "selected": 0,
                    "interest_surge_watch": 0,
                    "hidden_gem": {"queue": 0},
                    "liquidity_core": {"queue": 0},
                },
            }
            candidate_disclosures = {}
            candidate_short_terms = {}
        selected_by_code = {r["stock_code"]: r
                            for r in candidate_result["selected"]}
        staged_codes = {c for c, s in (staged_state or {}).items()
                        if s.get("remaining_amount_krw", 0) > 0}
        candidates = list(dict.fromkeys(
            [r["stock_code"] for r in candidate_result["selected"]]
            + sorted(held_codes | staged_codes)))
        scores = dict(candidate_result["rows_by_code"])
        if scores is not None and real_run:
            # candidate_inputs 행에는 equity·audit_opinion_class가
            # 없어(021은 risk_scores에만 열 추가) 깔때기 행만으로는
            # 자본 음수·감사의견 재확인이 죽는다. 후보 전체(신규
            # 최대 6+보유·분할)를 risk_scores 행으로 덮어쓴다.
            # 조회가 실패하거나 행이 없으면 신규 후보는 점수를
            # 지워 no_score로 막고(재확인 없는 통과 금지), 보유·
            # 분할은 깔때기 행으로 매도 판정을 계속한다.
            try:
                fetched = fetch_scores(list(candidates))
            except Exception as e:
                fetched = {}
                candidate_error = candidate_error or \
                    f"후보 점수 조회 실패: {e}"
                print(f"경고: {candidate_error}", file=sys.stderr)
            for c in candidates:
                if c in fetched:
                    scores[c] = fetched[c]
                elif c not in held_codes and c not in staged_codes:
                    if scores.pop(c, None) is not None:
                        score_dropped_codes.append(c)
        if disclosure_warnings is None:
            disclosure_warnings = dict(candidate_disclosures or {})
        if short_term_results is None:
            short_term_results = dict(candidate_short_terms or {})
    elif real_run:
        scores = fetch_scores(list(dict.fromkeys(
            candidates + sorted(held_codes))))
    scores = scores or {}
    result = decide(candidates, scores,
                    today=date.fromisoformat(run_date))

    # --- 매도 판단 (매수보다 먼저) ---
    sell_records: list[dict] = []
    sell_plans: dict[str, dict] = {}
    sold_today: set[str] = set()
    if holdings:
        held_list = [h["stock_code"] for h in holdings]
        data_errors: dict[str, str] = {}
        if sell_disclosures is None:
            sell_disclosures = dict(disclosure_warnings or {})
            missing_held = [c for c in held_list
                            if c not in sell_disclosures]
            if missing_held and real_run:
                try:
                    sell_disclosures.update(check_disclosures(
                        missing_held, llm_warnings_path=llm_warnings_path,
                        today=date.fromisoformat(run_date)))
                except Exception as e:  # 공시 조회 실패 시 매도 금지
                    data_errors = {c: f"공시 조회 실패: {e}"
                                   for c in missing_held}
            if llm_warnings_path:
                sell_disclosures = apply_llm_warnings_file(
                    sell_disclosures, llm_warnings_path,
                    today=date.fromisoformat(run_date))
        else:
            if llm_warnings_path:
                sell_disclosures = apply_llm_warnings_file(
                    sell_disclosures, llm_warnings_path,
                    today=date.fromisoformat(run_date))
        if sell_short_terms is None:
            sell_short_terms = dict(short_term_results or {})
            missing_short = [c for c in held_list
                             if not sell_short_terms.get(c)]
            if missing_short and real_run and client is not None:
                sell_short_terms.update(
                    check_short_term(client, missing_short,
                                 today=date.fromisoformat(run_date)))
        score_by_code = {}
        for code in held_list:
            row = scores.get(code)
            if row is not None:
                score_by_code[code] = {
                    "band": row.get("band"), "z2": row.get("z2"),
                    "impairment_pct": row.get("impairment_pct"),
                    "audit_opinion_class": row.get("audit_opinion_class"),
                    "equity": row.get("equity"),
                    "equity_source": row.get("equity_source"),
                    "corp_name": (row.get("companies") or {}).get("corp_name"),
                }
        # 정상 목표 비중: 경고 0 기준으로 통과 종목 전체(보유 포함)를
        # 배분한 비중. 경고 축소는 이 정상 목표의 50%까지만 줄인다.
        normal_pool = list(result["pass"])
        pool_codes = {p["stock_code"] for p in normal_pool}
        for code in held_list:
            if code not in pool_codes and score_by_code.get(code, {}).get(
                    "band") in ("safe", "grey"):
                normal_pool.append({"stock_code": code,
                                    "band": score_by_code[code]["band"],
                                    "z2": score_by_code[code].get("z2"),
                                    "llm_warning": 0})
        normal_targets = {a["stock_code"]: a["weight_pct"]
                          for a in allocate(apply_ml_brake(
                              attach_quality(
                                  [dict(p, llm_warning=0,
                                        disclosure_warning=0)
                                   for p in normal_pool],
                                  selected_by_code, quality_history),
                              ml_scores,
                              enabled=ml_brake_enabled))}
        holding_by_code = {h["stock_code"]: h for h in holdings}
        for plan in plan_sells(holdings, score_by_code,
                               disclosures=sell_disclosures,
                               short_terms=sell_short_terms,
                               data_errors=data_errors,
                               today=date.fromisoformat(run_date),
                               capital_krw=capital,
                               normal_targets=normal_targets):
            sell_plans[plan["stock_code"]] = plan
            record = {
                "record_type": "sell",
                "date": run_date,
                "run_at": run_at,
                "stock_code": plan["stock_code"],
                "corp_name": plan.get("corp_name")
                             or NAMES.get(plan["stock_code"]),
                "band": plan.get("band"),
                "warning": plan.get("warning"),
                "held_qty": plan.get("held_qty"),
                "decision": plan["decision"],
                "target_factor": plan["target_factor"],
                "planned_sell_qty": plan["planned_sell_qty"],
                "sell_qty": plan["sell_qty"],
                "deferred_cap": plan["deferred_cap"],
                "mandatory": plan.get("mandatory", False),
                "alert": plan.get("alert", False),
                "alert_reasons": plan.get("alert_reasons", []),
                "disclosure_source": (sell_disclosures.get(
                    plan["stock_code"]) or {}).get("source", "rule"),
                "current_weight_pct": plan.get("current_weight_pct"),
                "normal_target_weight_pct": plan.get(
                    "normal_target_weight_pct"),
                "target_weight_pct": plan.get("target_weight_pct"),
                "estimated_sell_amount_krw": plan.get(
                    "estimated_sell_amount_krw"),
                "no_trade": plan.get("no_trade", False),
                "purchase_date": plan.get("purchase_date"),
                "reentry_ban_until": plan.get("reentry_ban_until"),
                "review_required": plan.get("review_required", False),
                "review_reasons": plan.get("review_reasons", []),
                "profit_rate_pct": plan.get("profit_rate_pct"),
                "reason_code": plan["reason_code"],
                "reasons": plan["reasons"],
                "reason": " / ".join(plan["reasons"]),
                "sold": False,
                **not_submitted_fields("sell"),
                "sell_status": ("deferred_cap" if plan["deferred_cap"]
                                else "hold" if plan["sell_qty"] <= 0
                                else "dry_run"),
                "sell_error": None,
                "ord_no": None,
            }
            # 유효한 tradeable_qty 캡(H6): 클라이언트가 키 부재/
            # 빈 값을 필드 없음(모름)으로 구분하므로, 필드가 있고
            # 정상 int면 그 수량을 넘기지 않는다(0주면 0주,
            # 4주면 최대 4주). 필드 없음은 기존 전량, 깨짐(None)은
            # 아래 분기에서 0주다. 캡으로 부분 접수가 되면 H4
            # 종목 단위 보류가 당일 중복 매도를 막는다.
            _holding = holding_by_code.get(plan["stock_code"], {})
            _sell_qty_before_cap = plan["sell_qty"]
            _tradeable = _holding.get("tradeable_qty")
            _tradeable_zero = False
            if plan["sell_qty"] > 0 \
                    and isinstance(_tradeable, int) \
                    and not isinstance(_tradeable, bool) \
                    and _tradeable >= 0 \
                    and _tradeable < plan["sell_qty"]:
                record["reasons"] = record["reasons"] + [
                    f"매도 가능 수량(tradeable_qty) {_tradeable}주로 "
                    f"제한(계획 {plan['sell_qty']}주)"]
                record["reason"] = " / ".join(record["reasons"])
                plan["sell_qty"] = _tradeable
                record["sell_qty"] = _tradeable
                _tradeable_zero = _tradeable == 0
            if plan["stock_code"] in reconciliation_sell_hold \
                    and _sell_qty_before_cap > 0:
                record["sell_qty"] = 0
                record["sell_status"] = "reconciliation_required"
                record["reconciliation_required"] = True
                record["reasons"] = record["reasons"] + [
                    "접수 여부 불명 매도가 대조 전이라 중복 매도하지 않음"]
                record["reason"] = " / ".join(record["reasons"])
                sold_today.add(plan["stock_code"])
            elif plan["stock_code"] in already_sold_today \
                    and _sell_qty_before_cap > 0:
                record["sell_qty"] = 0
                record["sell_status"] = "already_sold_today"
                record["reasons"] = record["reasons"] + [
                    "오늘 이미 매도한 기록이 있어 중복 매도하지 않음"]
                record["reason"] = " / ".join(record["reasons"])
                sold_today.add(plan["stock_code"])
            elif _tradeable_zero or (plan["sell_qty"] > 0
                    and "tradeable_qty" in _holding
                    and _holding["tradeable_qty"] is None):
                # tradeable_qty가 있는데 깨졌으면(_validate_holdings
                # 엄격 검증에서 None) 전량 매도로 폴백하지 않는다
                # (챗지피티 검수 H2). 유효값 0도 0주다(H6).
                # 필드 자체가 없으면(클라이언트가 부재/빈 값을
                # 모름으로 구분) 기존 계약대로 보유 전량을 판다.
                record["sell_qty"] = 0
                record["sell_status"] = "no_tradeable_qty"
                if not _tradeable_zero:
                    record["reasons"] = record["reasons"] + [
                        "매도 가능 수량(tradeable_qty)이 깨져 있어 "
                        "전량 매도로 폴백하지 않고 매도하지 않음"]
                    record["reason"] = " / ".join(record["reasons"])
                sold_today.add(plan["stock_code"])
            elif plan["sell_qty"] > 0:
                sold_today.add(plan["stock_code"])
                if execute:
                    # 잠금 안에서 보류를 재확인하고 의도 기록을 먼저
                    # 남긴 뒤 주문한다. 전송 뒤 죽어도 의도가 남아
                    # 중복 매도를 막는다(intent pre-persist).
                    try:
                        with order_submit_lock(log_dir):
                            if unreadable_log_files(
                                    log_dir,
                                    before_date=ACCOUNT_EPOCH[:10]):
                                record["sell_status"] = \
                                    "log_unreadable"
                                record["sell_error"] = (
                                    "읽을 수 없는 로그가 있어 "
                                    "주문하지 않음(fail-closed)")
                                sell_records.append(record)
                                continue
                            try:
                                _bh, sell_hold_now = \
                                    load_reconciliation_holds(
                                        log_dir, run_date, strict=True)
                                _bt, sold_now = today_traded_codes(
                                    log_dir, run_date, strict=True)
                            except (OSError, RuntimeError) as e:
                                # RuntimeError는 M3(종목코드 깨진 불명
                                # 의도) 중단이다. 잠금 재확인 시점에
                                # 생긴 기록이면 전체를 죽이지 않고
                                # 이 종목 주문 보류로 기록한다(L-a).
                                record["sell_status"] = "log_unreadable"
                                record["sell_error"] = (
                                    f"원장 읽기 실패로 주문하지 않음"
                                    f"(fail-closed): {e}")
                                sell_records.append(record)
                                continue
                            if plan["stock_code"] in sell_hold_now \
                                    or plan["stock_code"] in sold_now:
                                record["sell_qty"] = 0
                                record["sell_status"] = \
                                    "reconciliation_required"
                                record["reconciliation_required"] = True
                                record["reasons"] = record["reasons"] + [
                                    "잠금 재확인에서 불명 매도/오늘 매도 "
                                    "기록이 있어 중복 매도하지 않음"]
                                record["reason"] = " / ".join(
                                    record["reasons"])
                            else:
                                intent_id = new_intent_id()
                                intent = {
                                    "date": run_date, "run_at": run_at,
                                    "stock_code": plan["stock_code"],
                                    "corp_name": record["corp_name"],
                                    "reason_code": plan["reason_code"],
                                    # 부분/전량 구분(H1): 의도에도
                                    # 보유·매도 수량을 함께 남긴다.
                                    "held_qty": plan.get("held_qty"),
                                    "sell_qty": plan["sell_qty"],
                                    "reentry_ban_until": plan.get(
                                        "reentry_ban_until"),
                                    **intent_fields("sell", intent_id),
                                }
                                if log_dir and not append_order_intent(
                                        log_dir,
                                        f"decisions-{run_date.replace('-', '')}.jsonl",
                                        intent):
                                    record["sell_status"] = \
                                        "intent_persist_failed"
                                    record["sell_error"] = (
                                        "의도 기록 저장 실패로 "
                                        "주문하지 않음(fail-closed)")
                                else:
                                    record["intent_id"] = intent_id
                                    try:
                                        resp = client.order(
                                            plan["stock_code"],
                                            plan["sell_qty"], price=0,
                                            side="sell", dry_run=False)
                                        record.update(acceptance_fields(
                                            resp, "sell"))
                                        record["sold"] = \
                                            record["order_accepted"] is True
                                        record["sell_status"] = (
                                            record.get("return_msg")
                                            or "accepted"
                                            if record["sold"] else
                                            "unknown"
                                            if record["order_accepted"]
                                            is None else
                                            record.get("return_msg")
                                            or "rejected")
                                    except Exception as e:
                                        record.update(unknown_fields("sell"))
                                        record["sell_status"] = "sell_error"
                                        record["sell_error"] = str(e)
                                    # 결과도 잠금 안에서 즉시 남긴다.
                                    # 실행 끝 일괄 기록 전에 죽어도
                                    # 정상 매도가 짝 없는 의도로
                                    # 영구 보류되지 않게 한다.
                                    if log_dir:
                                        record["outcome_persisted"] = True
                                        if not append_order_intent(
                                                log_dir,
                                                f"decisions-{run_date.replace('-', '')}.jsonl",
                                                record):
                                            record["outcome_persisted"] = \
                                                False
                    except OrderLockUnavailable as e:
                        record["sell_status"] = "order_lock_unavailable"
                        record["sell_error"] = str(e)
            sell_records.append(record)

    # 공시 경고 단계: 차단 결정은 규칙 엔진 몫이고, 경고는 비중만 줄인다.
    disclosure_warnings = dict(disclosure_warnings or {})
    disclosure_failed_codes: set[str] = set()
    for code, warning in (sell_disclosures or {}).items():
        disclosure_warnings.setdefault(code, warning)
    if real_run and result["pass"]:
        missing = [p["stock_code"] for p in result["pass"]
                   if p["stock_code"] not in disclosure_warnings]
        if missing:
            try:
                disclosure_warnings.update(check_disclosures(
                    missing,
                    items={p["stock_code"]: p for p in result["pass"]},
                    llm_warnings_path=llm_warnings_path,
                    today=date.fromisoformat(run_date)))
            except Exception as e:
                # 공시를 못 보면 경고 0으로 속이지 않는다. 해당
                # 종목은 오늘 매수에서 제외한다(fail-closed).
                print(f"경고: 공시 확인 실패, 해당 종목 매수 제외: {e}",
                      file=sys.stderr)
                disclosure_failed_codes.update(missing)
    if llm_warnings_path and disclosure_warnings:
        # 주입된 경고에도 파일 적용. 이미 적용된 종목은 규칙 단계
        # 기준 +1 상한이라 중복 적용으로 더 오르지 않는다.
        disclosure_warnings = apply_llm_warnings_file(
            disclosure_warnings, llm_warnings_path,
            today=date.fromisoformat(run_date))

    # 단기 층: 통과 종목만 본다. 차단 종목을 되살리지 못한다.
    # 실제 실행에서 일봉을 못 가져오면 DEFER(fail-closed)로 기록한다.
    short_term_results = dict(short_term_results or {})
    for code, verdict in (sell_short_terms or {}).items():
        short_term_results.setdefault(code, verdict)
    if real_run and result["pass"]:
        codes = [p["stock_code"] for p in result["pass"]
                 if not short_term_results.get(p["stock_code"])]
        if codes:
            if client is not None:
                short_term_results.update(check_short_term(client, codes,
                                                 today=date.fromisoformat(run_date)))
            else:
                short_term_results.update({
                    c: evaluate(None, error="키움 클라이언트 없음")
                    for c in codes})

    # 비중 배분: 깔때기에서는 보유+선택 신규를 한 포트폴리오로 보고
    # 위험 예산을 나눈다. 신규 2종목만 배분하면 종목당 목표가
    # 최대 보유 20종목 기준보다 과도하게 커지기 때문이다. 보유
    # 종목은 목표 비중만 기록하고 주문하지 않는다. 명시 목록 방식은
    # 기존처럼 보유를 빼고 재배분한다.
    to_allocate = [p for p in apply_ml_brake(
                       attach_quality(
                           attach_warnings(result["pass"],
                                           disclosure_warnings),
                           selected_by_code, quality_history),
                       ml_scores, enabled=ml_brake_enabled)
                   if (use_funnel or p["stock_code"] not in held_codes)
                   and p["stock_code"] not in sold_today
                   and p["stock_code"] not in banned_codes
                   and p["stock_code"] not in already_bought_today
                   # 오늘 이미 계획·주문한 신규 종목은 다시 배분하지
                   # 않는다(기존 계획 보존분이 그 몫이다). 분할 2차
                   # 대기 종목만 목표 비중 계산을 위해 남긴다.
                   and (p["stock_code"] not in prior_new_codes
                        or p["stock_code"] in staged_reserved_codes)
                   and p["stock_code"] not in disclosure_failed_codes]
    # 중립형(본체 실제 투자)은 위험 예산 배수 1이다. 공격형(2배)과
    # 보수형(절반)은 shadow.py가 같은 allocate 규칙에 배수 파생
    # 값만 바꿔 따로 돌린다. 허용 구간·대기열·상한은 세 유형 동일.
    allocated = {a["stock_code"]: a for a in allocate(
        to_allocate, total_budget=BASE_RISK_BUDGET,
        cap_pct=MAIN_CAP_PCT, risk_cap=MAIN_RISK_CAP_PCT,
        base_pct=MAIN_BASE_PCT)}

    # 배분 현금 상한: 고정 원금이 아니라 실제 주문가능 현금 기준.
    # 같은 날 이미 주문한 금액을 차감하고, 총 주문이 현금을 넘으면
    # 비례 축소한다(2026-12-30 이중 배분 사고 재발 방지).
    if today_ordered_krw is None:
        today_ordered_krw = today_ordered_amount(log_dir, run_date)
    cash_detail = None
    if available_cash_krw is None and client is not None \
            and hasattr(client, "cash_detail") \
            and (real_run or execute or plan_only):
        try:
            cash_detail = client.cash_detail()
            if not isinstance(cash_detail, dict):
                raise RuntimeError(
                    "예수금 조회 결과가 dict가 아닙니다: "
                    f"{type(cash_detail).__name__}")
        except Exception as e:
            if execute or plan_only:
                # 현금을 모르면 주문/계획을 만들지 않는다(fail-closed).
                print(f"경고: 예수금 조회 실패, 매수 금액 0으로 진행: {e}",
                      file=sys.stderr)
                cash_detail = {"deposit_krw": 0, "orderable_krw": 0,
                               "d2_deposit_krw": 0,
                               "no_receivable_orderable_krw": 0}
            else:
                print(f"경고: 예수금 조회 실패, 원금 기준으로 기록: {e}",
                      file=sys.stderr)
    allocatable = allocatable_cash(capital, cash_detail,
                                   today_ordered_krw,
                                   injected_cash=available_cash_krw)

    # 종목별 원금액을 먼저 계산해 총합이 배분 현금을 넘으면 비례 축소.
    raw_amounts: dict[str, int] = {}
    for item in result["block"] + result["pass"]:
        code0 = item["stock_code"]
        if item["decision"] == "BLOCK":
            continue
        alloc0 = allocated.get(code0, {})
        w0 = 0.0 if code0 in held_codes and use_funnel \
            else alloc0.get("weight_pct", 0.0)
        amt0 = min(int(capital * w0 / 100), max_per_stock) if w0 else 0
        verdict0 = short_term_results.get(code0)
        if verdict0 and code0 not in held_codes:
            _w, amt0 = apply_short_term(w0, amt0, verdict0)
        if code0 in sold_today or code0 in banned_codes \
                or code0 in already_bought_today \
                or (code0 in prior_new_codes
                    and code0 not in staged_reserved_codes) \
                or code0 in disclosure_failed_codes:
            amt0 = 0
        raw_amounts[code0] = amt0
    total_raw = sum(raw_amounts.values())
    cash_scale = min(1.0, allocatable / total_raw) if total_raw > 0 else 1.0
    scaled_amounts = {c: int(a * cash_scale)
                      for c, a in raw_amounts.items()}

    records: list[dict] = []
    for item in result["block"] + result["pass"]:
        code = item["stock_code"]
        blocked = item["decision"] == "BLOCK"
        held = code in held_codes
        alloc = allocated.get(code, {})
        target_weight = alloc.get("weight_pct", 0.0)
        weight = 0.0 if held and use_funnel else target_weight
        amount = scaled_amounts.get(code, 0)
        verdict = short_term_results.get(code) if not blocked else None
        base_weight = alloc.get("base_weight_pct", target_weight)
        if verdict and not held:
            # 단기 층 축소는 raw_amounts 계산에 이미 반영됐다.
            weight, _amt = apply_short_term(weight, amount, verdict)
        selected_item = selected_by_code.get(code) or {}
        staged_item = (staged_state or {}).get(code) \
            if use_funnel else None
        candidate_source = selected_item.get("candidate_source") or (
            SOURCE_STAGED if staged_item and staged_item.get(
                "remaining_amount_krw", 0) > 0 else
            # 오늘 이미 계획·주문한 종목은 최초 귀속 출처를 이어 쓴다.
            prior_usage.get("source_by_code", {}).get(code) or (
                SOURCE_HELD if held and use_funnel else None))
        disclosure_warning = (disclosure_warnings.get(code) or {}).get(
            "warning", 0)
        if blocked:
            ml_item = {}
            effective_warning = None
        elif alloc:
            ml_item = alloc
            effective_warning = alloc.get("llm_warning", disclosure_warning)
        else:
            ml_item = apply_ml_brake(
                [dict(item, llm_warning=disclosure_warning,
                      disclosure_warning=disclosure_warning)],
                ml_scores, enabled=ml_brake_enabled)[0]
            effective_warning = ml_item.get("llm_warning",
                                            disclosure_warning)
        record = {
            "record_type": "decision",
            "date": run_date,
            "run_at": run_at,
            "stock_code": code,
            "corp_name": item.get("corp_name") or NAMES.get(code),
            "band": item.get("band"),
            "z2": item.get("z2"),
            "impairment_pct": item.get("impairment_pct"),
            "bsns_year": item.get("bsns_year"),
            "snapshot_date": item.get("snapshot_date"),
            "snapshot_age_days": item.get("snapshot_age_days"),
            "blocked": blocked,
            "decision": item["decision"],
            "reason": item.get("reason", ""),
            "candidate_source": candidate_source,
            "candidate_sources": selected_item.get(
                "candidate_sources") or (
                    [candidate_source] if candidate_source else []),
            "candidate_quality_score": selected_item.get("quality_score"),
            "candidate_queue_rank": selected_item.get("queue_rank"),
            "candidate_selection_reason": selected_item.get(
                "selection_reason"),
            "prior_new_today": code in prior_new_codes,
            "prior_new_count_today": prior_usage.get("count", 0),
            **ml_fields(ml_item),
            "ml_score_error": ml_score_error,
            "disclosure_warning": disclosure_warning if not blocked else None,
            "llm_warning": effective_warning,
            "disclosure_reason": (disclosure_warnings.get(code) or {}).get(
                "reason", "") if not blocked else "",
            "disclosure_events": (disclosure_warnings.get(code) or {}).get(
                "events", []) if not blocked else [],
            "disclosure_source": (disclosure_warnings.get(code) or {}).get(
                "source", "rule") if not blocked else None,
            "rule_warning": (disclosure_warnings.get(code) or {}).get(
                "rule_warning") if not blocked else None,
            "cited_rcept_no": (disclosure_warnings.get(code) or {}).get(
                "cited_rcept_no") if not blocked else None,
            "llm_uplift_rejected": (disclosure_warnings.get(code) or {}).get(
                "llm_uplift_rejected") if not blocked else None,
            "quality_score": alloc.get("quality_score"),
            "conviction_multiplier": alloc.get("conviction_multiplier"),
            "desired_weight_pct": alloc.get("desired_weight_pct"),
            "weight_cap_pct": alloc.get("weight_cap_pct"),
            "cap_pct": alloc.get("cap_pct"),
            "weight_pct": weight,
            "target_weight_pct": target_weight,
            "base_weight_pct": base_weight,
            "short_term": verdict,
            "risk_units": alloc.get("risk_units"),
            "budget_used": alloc.get("budget_used"),
            "held": held,
            "reentry_ban_until": (reentry_bans or {}).get(code),
            "reconciliation_required": code in reconciliation_buy_hold,
            "sell": sell_plans.get(code),
            "order_amount_krw": amount,
            "allocatable_cash_krw": allocatable,
            "today_ordered_krw": today_ordered_krw,
            "cash_scale": round(cash_scale, 4),
            "order_qty": None,
            "price_error": None,
            "ordered": False,
            "order_status": "blocked" if blocked else
                            ("skip_sold_today" if code in sold_today else
                             ("skip_already_ordered_today"
                              if code in already_bought_today else
                              ("skip_prior_new_today"
                               if code in prior_new_codes and not held
                               and code not in staged_reserved_codes else
                              ("skip_disclosure_error"
                               if code in disclosure_failed_codes else
                               ("skip_reentry_ban" if code in banned_codes else
                              ("skip_held" if held else
                              ("deferred" if verdict and verdict["decision"] == "DEFER"
                               else "excluded_short_term" if verdict
                               and verdict["decision"] == "EXCLUDE"
                               else "dry_run"))))))),
            "ord_no": None,
        }
        # 매수 주문은 여기서 내지 않는다. plan_only 계획 항목을
        # 장중 실행 창이 확인형 분할로만 주문한다(직접 매수 경로
        # 자체를 두지 않아 분할 우회가 코드로 불가능하다).
        records.append(record)

    # 후보 순서대로 정렬해 매일 같은 모양의 로그가 되게 한다.
    # 매도 기록이 매수 판단 기록보다 앞에 온다(실행 순서와 같게).
    order = {c: i for i, c in enumerate(candidates)}
    records.sort(key=lambda r: order.get(r["stock_code"], len(order)))
    records = sell_records + records

    if candidate_result is not None:
        selected_codes = set(selected_by_code)
        candidate_records = [{
            "record_type": "candidate_funnel",
            "date": run_date,
            "run_at": run_at,
            "stock_code": None,
            "corp_name": None,
            "rule_version": candidate_result["rule_version"],
            "stage_counts": candidate_result["stage_counts"],
            "fetch_counts": candidate_fetch_counts,
            "error": candidate_error,
            "score_dropped_codes": score_dropped_codes,
            "ml_score_error": ml_score_error,
            "selected": [
                {k: r.get(k) for k in (
                    "stock_code", "corp_name", "candidate_source",
                    "candidate_sources", "quality_score", "queue_rank",
                    "band", "z2", "selection_reason",
                    "ml_percentile", "ml_brake", "ml_queue_demoted")}
                for r in candidate_result["selected"]],
            # 1주도 못 사서 건너뛴 후보와 사유(N4)를 기록에 남긴다.
            "skipped": candidate_result.get("skipped") or [],
            # 하루 누적 상한 차감 내역: 오늘 기존 계획·주문 합집합.
            "prior_new_selections": prior_new_selections,
            "prior_new_count": prior_usage.get("count", 0),
            "prior_new_by_source": prior_usage.get("by_source"),
            "prior_new_unknown_source_count": prior_usage.get(
                "unknown_source_count"),
            "ordered": False,
            "reason": "전 종목 후보 깔때기 단계별 통과 수",
        }]
        skipped_by_key = {
            (r["candidate_source"], r["stock_code"]): r
            for r in (candidate_result.get("skipped") or [])}
        for source, queue in candidate_result["queues"].items():
            for item in queue:
                skip = skipped_by_key.get((source, item["stock_code"]))
                is_selected = item["stock_code"] in selected_codes
                candidate_records.append({
                    "record_type": "candidate_queue",
                    "date": run_date,
                    "run_at": run_at,
                    "stock_code": item["stock_code"],
                    "corp_name": item.get("corp_name"),
                    "band": item.get("band"),
                    "z2": item.get("z2"),
                    "candidate_source": source,
                    "candidate_source_label": item.get(
                        "candidate_source_label"),
                    "quality_score": item.get("quality_score"),
                    "quality_components_pct": item.get(
                        "quality_components_pct"),
                    "quality_rank": item.get("quality_rank"),
                    "queue_rank": item.get("queue_rank"),
                    **ml_fields(item),
                    "ml_queue_demoted": bool(item.get("ml_queue_demoted")),
                    "market": item.get("market"),
                    "selected": is_selected,
                    "skipped": bool(skip) and not is_selected,
                    "skip_reason_code": (skip or {}).get(
                        "skip_reason_code"),
                    "skipped_reason": (skip or {}).get("skipped_reason"),
                    "expected_target_amount_krw": (skip or {}).get(
                        "expected_target_amount_krw"),
                    "expected_first_tranche_krw": (skip or {}).get(
                        "expected_first_tranche_krw"),
                    "watch_only": False,
                    "ordered": False,
                    "order_status": (
                        "selected" if is_selected
                        else "skipped_one_share" if skip
                        else "waiting_quota"),
                    "reason": (
                        "하루 신규 상한/출처별 상한으로 선택"
                        if is_selected else
                        skip["skipped_reason"] if skip else
                        "대기열 기록, 오늘 신규 상한으로 미선택"),
                })
        for item in candidate_result["surge_watch"]:
            candidate_records.append({
                "record_type": "candidate_watch",
                "date": run_date,
                "run_at": run_at,
                "stock_code": item["stock_code"],
                "corp_name": item.get("corp_name"),
                "band": item.get("band"),
                "z2": item.get("z2"),
                "candidate_source": item["candidate_source"],
                "candidate_source_label": item.get(
                    "candidate_source_label"),
                "market": item.get("market"),
                "selected": False,
                "watch_only": True,
                "ordered": False,
                "order_status": "watch_only",
                "reason": "관심 급증은 감시 전용, 이 출처만으로 매수하지 않음",
            })
        for item in candidate_result["watch_panel"]:
            candidate_records.append({
                "record_type": "watch_panel",
                "date": run_date,
                "run_at": run_at,
                "stock_code": item["stock_code"],
                "corp_name": item.get("corp_name"),
                "band": item.get("band"),
                "selected_band": item.get("selected_band"),
                "z2": item.get("z2"),
                "impairment_pct": item.get("impairment_pct"),
                "bsns_year": item.get("bsns_year"),
                "candidate_source": item["candidate_source"],
                "candidate_source_label": item.get(
                    "candidate_source_label"),
                "recovered": item.get("recovered", False),
                "selected": False,
                "watch_only": True,
                "ordered": False,
                "order_status": "watch_only",
                "reason": "위험 감시 패널, 주문 대상에서 제외",
            })
        records = records + candidate_records

    if plan_only:
        if staged_state is None:
            staged_state = load_staged_state(log_dir, run_date)
        if not isinstance(staged_state, dict):
            # 깔때기 밖 경로에서도 build_plan이 깨진 분할 상태로
            # 크래시하지 않게 한다(2차 계획만 만들지 않음).
            staged_state = {}
        else:
            staged_state, _staged_block = _clean_staged_state(
                staged_state)
            staged_block_new = staged_block_new or _staged_block
        plan = build_plan([r for r in records
                           if r.get("record_type") == "decision"],
                          run_date, staged_state=staged_state,
                          created_at=run_at,
                          allocatable_cash_krw=allocatable,
                          held_codes=held_codes,
                          capital_krw=capital)
        if staged_block_new:
            # 분할 상태 충돌 시 신규 1차 계획은 만들지 않는다.
            # 멀쩡한 종목의 2차 계획은 그대로 둔다(N4).
            plan["items"] = [i for i in plan["items"]
                             if i.get("tranche") == 2]
            plan["checksum"] = _checksum(
                run_date, plan["items"],
                cancelled_staged=plan.get("cancelled_staged"),
                window=plan.get("window"),
                created_at=plan.get("created_at"))
        # 재실행이 오늘 계획을 덮어써 실행 완료 항목을 pending으로
        # 되돌리면 중복 매수가 된다. 기존 항목은 pending까지 전부
        # 보존한다. 선택 단계에서 기존 종목이 제외되므로 pending을
        # 보존하지 않으면 그 종목이 계획에서 사라진다. 읽고-합치고-
        # 저장하는 구간 전체를 장중 실행과 같은 계획 파일 잠금
        # 안에서 하고, 잠금 안에서 오늘 사용량을 다시 세어 하루
        # 누적 상한(6/3/20) 초과분을 잘라낸다(동시 실행 경합 방지).
        # 기존 계획 체크섬이 깨졌으면 덮어쓰지 않는다(fail-closed).
        # 계정 초기화 전 계획은 실행 자체가 거부되는 죽은 계획이라
        # 보존하지 않고 새 계획으로 교체한다.
        _attach_candidate_sources(
            plan["items"], records,
            source_by_code=prior_usage.get("source_by_code"))
        plan_saved = True
        plan_block_reason = None
        dropped_new_items: list[dict] = []
        if not log_dir:
            plan["items"], dropped_new_items = _trim_new_plan_items(
                plan["items"], prior_new_selections,
                held_codes=held_codes,
                reserved_codes=staged_reserved_codes,
                run_date=run_date)
        if log_dir:
            try:
                with plan_file_lock(log_dir, run_date, timeout=120):
                    existing_plan = load_plan(log_dir, run_date)
                    # 초기화 전 계획으로 교체하려면 체크섬까지
                    # 유효해야 한다. created_at만 깨뜨리거나 과거로
                    # 변조해 체크섬 검증을 우회하고 ordering 증거를
                    # 덮는 경로 차단(챗지피티 최종 재검수 H1).
                    existing_before_epoch = bool(
                        existing_plan
                        and isinstance(existing_plan, dict)
                        and verify_plan(existing_plan)
                        and existing_plan.get("created_at")
                        and not after_account_epoch(
                            existing_plan.get("created_at"), None))
                    if os.path.lexists(plan_path(log_dir, run_date)) \
                            and existing_plan is None:
                        # 파일은 있는데 못 읽으면 ordering 증거가
                        # 있을 수 있다. 없는 계획으로 취급해 덮으면
                        # 증거가 사라진다(챗지피티 재검수 H1).
                        plan_saved = False
                        plan_block_reason = "existing_plan_unreadable"
                    elif existing_plan and not existing_before_epoch \
                            and not verify_plan(existing_plan):
                        plan_saved = False
                        plan_block_reason = "existing_plan_checksum_invalid"
                    else:
                        fresh_usage = today_new_selection_usage(
                            log_dir, run_date,
                            sold_codes=already_sold_today)
                        # 선택 시점 사용량과 저장 시점 사용량의 합집합.
                        # 출처는 저장 시점 최초 귀속을 먼저 둔다.
                        prior_for_trim = normalize_prior_new_selections(
                            fresh_usage["selections"]
                            + list(prior_new_selections))
                        preserved = []
                        if existing_plan and not existing_before_epoch:
                            preserved = [
                                dict(i) for i in
                                existing_plan.get("items") or []
                                if isinstance(i, dict)]
                            _attach_candidate_sources(
                                preserved, records,
                                source_by_code=fresh_usage.get(
                                    "source_by_code"))
                        preserved_codes = {
                            normalize_stock_code(i.get("stock_code"))
                            for i in preserved}
                        new_items = [
                            i for i in plan["items"]
                            if normalize_stock_code(i.get("stock_code"))
                            not in preserved_codes]
                        kept_new, dropped_new_items = _trim_new_plan_items(
                            new_items, prior_for_trim,
                            held_codes=held_codes,
                            reserved_codes=staged_reserved_codes,
                            run_date=run_date)
                        plan["items"] = preserved + kept_new
                        final_codes = {
                            normalize_stock_code(i.get("stock_code"))
                            for i in plan["items"]}
                        plan["cancelled_staged"] = [
                            c for c in plan.get("cancelled_staged") or []
                            if normalize_stock_code(c.get("stock_code"))
                            not in final_codes]
                        plan["checksum"] = _checksum(
                            run_date, plan["items"],
                            cancelled_staged=plan.get("cancelled_staged"),
                            window=plan.get("window"),
                            created_at=plan.get("created_at"))
                        save_plan(log_dir, plan)
            except PlanLockUnavailable:
                plan_saved = False
                plan_block_reason = "plan_lock_unavailable"
        plan_items = {i["stock_code"]: i for i in plan["items"]
                      if i.get("status") == "pending"} \
            if plan_saved else {}
        pending_codes = {i["stock_code"] for i in plan["items"]
                         if i.get("status") == "pending"}
        dropped_by_code = {d["stock_code"]: d["reason"]
                           for d in dropped_new_items}
        for r in records:
            item = plan_items.get(r["stock_code"]) \
                if r.get("record_type") == "decision" else None
            r["planned_amount_krw"] = item["planned_amount_krw"] if item else None
            r["tranche"] = item["tranche"] if item else None
            if item:
                r["order_status"] = "planned"
                if item.get("candidate_source"):
                    r["candidate_source"] = item["candidate_source"]
            elif r.get("record_type") == "decision" \
                    and r["stock_code"] in dropped_by_code:
                r["order_status"] = "skip_daily_quota_rerun"
                r["quota_dropped_reason"] = dropped_by_code[r["stock_code"]]
            elif staged_block_new \
                    and r.get("record_type") == "decision" \
                    and r.get("order_status") == "dry_run":
                r["order_status"] = "skip_staged_state_conflict"
            elif not plan_saved \
                    and r.get("record_type") == "decision" \
                    and r["stock_code"] in pending_codes:
                r["order_status"] = plan_block_reason \
                    or "plan_lock_unavailable"
                if isinstance(r.get("reasons"), list):
                    r["reasons"] = r["reasons"] + [
                        "계획을 저장하지 못해 오늘 계획을 덮어쓰지 "
                        "않음(fail-closed)"]

    if shadow:
        # 그림자 v2: 같은 대기열·경고·단기 판정을 동결해 위험 예산
        # 배수만 바꿔 유형마다 따로 돌린다. v1 상태는 동결하고
        # 2027-01-04부터 새 상태 파일로 정수 주식 확인형 분할로
        # 가상 체결한다. 선택·계획·금액이 유형마다 따로 관리된다.
        # 실제 주문 없음.
        try:
            shadow_started = run_date >= SHADOW_V2_START_DATE
            state = shadow_state if shadow_state is not None else (
                load_shadow_state(log_dir, capital, run_date)
                if shadow_started else None)
            shadow_held_codes: set[str] = set()
            if state:
                for profile_state in state.values():
                    shadow_held_codes |= set(
                        (profile_state.get("positions") or {}).keys())
                    shadow_held_codes |= set(
                        (profile_state.get("staged") or {}).keys())
            # 그림자 보유 종목은 본체 후보 풀에 없어도 현재 구간·공시·
            # 단기 판정을 따로 가져온다. 안 그러면 critical 전환이나
            # severity 3 공시를 plan_sells가 보지 못해 의무 매도가
            # 그림자에서만 빠진다.
            shadow_scores = dict(scores or {})
            shadow_disclosures = dict(disclosure_warnings or {})
            for code, warning in (sell_disclosures or {}).items():
                shadow_disclosures.setdefault(code, warning)
            shadow_short_terms = dict(short_term_results or {})
            shadow_disclosure_failed = set(
                shadow_disclosure_failed_codes or set())
            shadow_disclosure_failed.update(
                c for c in disclosure_failed_codes
                if c in shadow_held_codes)
            for code, warning in shadow_disclosures.items():
                if code in shadow_held_codes and isinstance(warning, dict) \
                        and warning.get("error"):
                    shadow_disclosure_failed.add(code)
            if shadow_started and real_run and shadow_held_codes:
                # 그림자 보유도 깔때기 행이면 equity·감사의견이
                # 없어 본체와 판정 근거가 갈라진다. 전부 덮어쓴다.
                missing_scores = sorted(shadow_held_codes)
                if missing_scores:
                    try:
                        shadow_scores.update(fetch_scores(missing_scores))
                    except Exception as e:
                        print(f"경고: 그림자 보유 점수 조회 실패: {e}",
                              file=sys.stderr)
                missing_disc = [c for c in sorted(shadow_held_codes)
                                if c not in shadow_disclosures]
                if missing_disc:
                    try:
                        shadow_disclosures.update(check_disclosures(
                            missing_disc,
                            llm_warnings_path=llm_warnings_path,
                            today=date.fromisoformat(run_date)))
                    except Exception as e:
                        # 경고 0으로 속이지 않는다. 해당 보유는 2차
                        # 보류·공시 매도 없음으로 본체와 같게 처리한다.
                        shadow_disclosure_failed.update(missing_disc)
                        print(f"경고: 그림자 보유 공시 조회 실패: {e}",
                              file=sys.stderr)
                for code in shadow_held_codes:
                    warning = shadow_disclosures.get(code)
                    if isinstance(warning, dict) and warning.get("error"):
                        shadow_disclosure_failed.add(code)
                if client is not None:
                    missing_short = [c for c in sorted(shadow_held_codes)
                                     if not shadow_short_terms.get(c)]
                    if missing_short:
                        shadow_short_terms.update(
                            check_short_term(client, missing_short,
                                 today=date.fromisoformat(run_date)))
            if llm_warnings_path and shadow_disclosures:
                shadow_disclosures = apply_llm_warnings_file(
                    shadow_disclosures, llm_warnings_path,
                    today=date.fromisoformat(run_date))
            shadow_pool = [p for p in apply_ml_brake(
                               attach_quality(
                                   attach_warnings(result["pass"],
                                                   shadow_disclosures),
                                   selected_by_code, quality_history),
                               ml_scores, enabled=ml_brake_enabled)
                           if (p["stock_code"] not in banned_codes
                               and p["stock_code"]
                               not in shadow_disclosure_failed)
                           or p["stock_code"] in shadow_held_codes]
            shadow_queues = None
            if candidate_result is not None:
                # 대기열 전 종목을 가격 조회·유지 대상 풀에 넣는다.
                # 경고는 대기열 조건상 0, 품질·ML 표시는 그대로 쓴다.
                shadow_queues = {
                    src: [i for i in items
                          if i["stock_code"]
                          not in shadow_disclosure_failed
                          or i["stock_code"] in shadow_held_codes]
                    for src, items in candidate_result["queues"].items()}
                known = {p["stock_code"] for p in shadow_pool}
                for queue in shadow_queues.values():
                    for item in queue:
                        if item["stock_code"] not in known \
                                and (item["stock_code"] not in banned_codes
                                     or item["stock_code"]
                                     in shadow_held_codes):
                            # 대기열 항목에도 공시 이벤트를 붙인다.
                            # 안 붙이면 보유 종목이 대기열 경로로만
                            # 들어올 때 severity 3 의무 매도가
                            # 그림자에서 빠진다(클로드 재검수 지적 1).
                            entry = attach_warnings(
                                [dict(item)], shadow_disclosures)[0]
                            shadow_pool.append(entry)
                            known.add(entry["stock_code"])
            # 차단 구간으로 바뀐 그림자 보유도 풀에 넣는다(매수 대상이
            # 아니라 plan_sells 의무 매도 판정용이다).
            known = {p["stock_code"] for p in shadow_pool}
            result_by_code = {p["stock_code"]: p
                              for p in result["pass"] + result["block"]}
            for code in sorted(shadow_held_codes - known):
                item = result_by_code.get(code)
                if item is None:
                    row = shadow_scores.get(code) or {}
                    item = {
                        "stock_code": code,
                        "corp_name": (row.get("companies") or {}).get(
                            "corp_name") or NAMES.get(code),
                        "band": row.get("band"),
                        "z2": row.get("z2"),
                        "impairment_pct": row.get("impairment_pct"),
                        "audit_opinion_class": row.get(
                            "audit_opinion_class"),
                        "equity": row.get("equity"),
                        "equity_source": row.get("equity_source"),
                    }
                entry = attach_warnings([dict(item)],
                                        shadow_disclosures)[0]
                shadow_pool.append(entry)
            needed = shadow_needed_codes(state, shadow_pool) if state \
                else [p["stock_code"] for p in shadow_pool]
            prices, price_sources = collect_shadow_prices(
                client if shadow_started else None, needed,
                injected_prices=shadow_prices,
                short_term_results=shadow_short_terms)
            records = records + run_shadow(
                shadow_pool, short_term_results=shadow_short_terms,
                prices=prices, run_date=run_date, run_at=run_at,
                capital=capital, log_dir=log_dir, state=state,
                banned_codes=banned_codes, queues=shadow_queues,
                price_sources=price_sources,
                disclosure_failed_codes=shadow_disclosure_failed)
        except Exception as e:  # 그림자 실패가 운영 기록을 막으면 안 된다
            print(f"경고: 그림자 포트폴리오 실패: {e}", file=sys.stderr)
            records = records + [{
                "record_type": "shadow", "shadow_version": 2,
                "date": run_date, "run_at": run_at,
                "stock_code": None, "corp_name": None, "profile": None,
                "profile_label": None, "virtual": True, "ordered": False,
                "status": "error", "error": str(e),
                "reason": "그림자 포트폴리오 계산 실패, 실제 주문 없음",
            }]

    if log_dir:
        os.makedirs(log_dir, exist_ok=True)
        path = os.path.join(log_dir, f"decisions-{run_date.replace('-', '')}.jsonl")
        # 잠금 밖 일괄 기록이라 한 번의 os.write로 append한다(N2).
        _append_jsonl_records(path, records)
    return records


def _quota_funnel_kwargs():
    from candidates import _quota_test_inputs
    rows, market, disclosures, short_terms, seed = _quota_test_inputs()
    return dict(candidate_rows=rows, candidate_market=market,
                candidate_disclosures=disclosures,
                candidate_short_terms=short_terms,
                liquidity_seed_codes=seed)


def test_rerun_deducts_prior_plan_and_stores_candidate_source():
    import tempfile
    from collections import Counter
    with tempfile.TemporaryDirectory() as d:
        # 1차: 오늘 이미 2종목(출처당 1)을 쓴 상태에서 4종목만 계획.
        first = run_daily(
            log_dir=d, run_date="2026-12-31", plan_only=True,
            shadow=False, prior_new_selections=[
                {"stock_code": "900001",
                 "candidate_source": "hidden_gem"},
                {"stock_code": "900002",
                 "candidate_source": "liquidity_core"}],
            **_quota_funnel_kwargs())
        funnel = next(r for r in first
                      if r.get("record_type") == "candidate_funnel")
        assert funnel["stage_counts"]["selected"] == 4, funnel
        plan = load_plan(d, "2026-12-31")
        assert len(plan["items"]) == 4
        # 계획 항목에 candidate_source가 저장돼야 다음 실행이 복원한다.
        assert all(i.get("candidate_source") in BUY_SOURCES
                   for i in plan["items"]), plan["items"]
        assert Counter(i["candidate_source"]
                       for i in plan["items"]) == {
                           "hidden_gem": 2, "liquidity_core": 2}
        assert verify_plan(plan)
        # 2차 재실행: 저장된 계획 4종목을 차감해 2종목(출처당 1)만
        # 추가되고, 기존 pending은 보존돼 합계 6·출처당 3을 지킨다.
        second = run_daily(
            log_dir=d, run_date="2026-12-31", plan_only=True,
            shadow=False, **_quota_funnel_kwargs())
        funnel2 = next(r for r in second
                       if r.get("record_type") == "candidate_funnel")
        assert funnel2["prior_new_count"] == 4, funnel2
        assert funnel2["stage_counts"]["selected"] == 2, funnel2
        plan2 = load_plan(d, "2026-12-31")
        assert len(plan2["items"]) == 6, plan2["items"]
        assert Counter(i["candidate_source"]
                       for i in plan2["items"]) == {
                           "hidden_gem": 3, "liquidity_core": 3}
        assert verify_plan(plan2)
        # 3차 재실행: 쿼터 소진이라 신규 0, 계획은 그대로 6종목.
        third = run_daily(
            log_dir=d, run_date="2026-12-31", plan_only=True,
            shadow=False, **_quota_funnel_kwargs())
        funnel3 = next(r for r in third
                       if r.get("record_type") == "candidate_funnel")
        assert funnel3["prior_new_count"] == 6, funnel3
        assert funnel3["stage_counts"]["selected"] == 0, funnel3
        assert len(load_plan(d, "2026-12-31")["items"]) == 6


def test_old_plan_without_candidate_source_counts_unknown():
    import tempfile
    from execution_window import build_plan, save_plan
    with tempfile.TemporaryDirectory() as d:
        # candidate_source 없는 옛 계획 1종목(출처 미상).
        old = build_plan([{
            "record_type": "decision", "stock_code": "900001",
            "corp_name": "옛종목", "band": "safe", "weight_pct": 5.0,
            "blocked": False, "decision": "PASS",
            "order_status": "dry_run", "order_amount_krw": 500_000,
            "held": False, "short_term": {"decision": "PASS"},
            "disclosure_events": []}],
            "2026-12-31", created_at="2026-12-31T09:00:00+09:00")
        assert "candidate_source" not in old["items"][0]
        save_plan(d, old)
        usage = today_new_selection_usage(d, "2026-12-31")
        assert usage["count"] == 1 and usage["unknown_source_count"] == 1
        records = run_daily(
            log_dir=d, run_date="2026-12-31", plan_only=True,
            shadow=False, **_quota_funnel_kwargs())
        funnel = next(r for r in records
                      if r.get("record_type") == "candidate_funnel")
        # 미상 1개가 두 출처 모두에서 차감돼 신규는 2+2=4종목.
        assert funnel["stage_counts"]["selected"] == 4, funnel
        plan = load_plan(d, "2026-12-31")
        assert len(plan["items"]) == 5
        old_item = next(i for i in plan["items"]
                        if i["stock_code"] == "900001")
        assert old_item["candidate_source"] is None
        assert verify_plan(plan)


def test_usage_union_tranche2_and_sold_seat():
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        stamp = "20261231"
        with open(os.path.join(d, f"decisions-{stamp}.jsonl"), "w",
                  encoding="utf-8") as f:
            # 계획된 1차(출처 있음), 분할 2차(신규 아님), dry-run(아님)
            for r in (
                    {"record_type": "decision", "date": "2026-12-31",
                     "run_at": "2026-12-31T09:00:00+09:00",
                     "stock_code": "000001", "order_status": "planned",
                     "tranche": 1, "candidate_source": "hidden_gem"},
                    {"record_type": "decision", "date": "2026-12-31",
                     "run_at": "2026-12-31T09:00:00+09:00",
                     "stock_code": "000002", "order_status": "planned",
                     "tranche": 2, "first_date": "2026-12-30",
                     "candidate_source": "staged_confirmation"},
                    {"record_type": "decision", "date": "2026-12-31",
                     "run_at": "2026-12-31T09:00:00+09:00",
                     "stock_code": "000003", "order_status": "dry_run",
                     "candidate_source": "liquidity_core"}):
                f.write(json.dumps(r) + "\n")
        with open(os.path.join(d, f"intraday-{stamp}.jsonl"), "w",
                  encoding="utf-8") as f:
            # 접수 불명 주문도 점유, 매도는 아님.
            for r in (
                    {"record_type": "execution", "date": "2026-12-31",
                     "run_at": "2026-12-31T10:00:00+09:00",
                     "stock_code": "000004", "tranche": 1,
                     "order_side": "buy", "order_submitted": True,
                     "order_accepted": None, "ordered": False},
                    {"record_type": "intraday", "date": "2026-12-31",
                     "run_at": "2026-12-31T10:00:00+09:00",
                     "stock_code": "000001", "sold": True,
                     "order_side": "sell"}):
                f.write(json.dumps(r) + "\n")
        usage = today_new_selection_usage(
            d, "2026-12-31", sold_codes={"000001"})
        assert usage["codes"] == {"000001", "000004"}, usage
        assert usage["by_source"]["hidden_gem"] == 1
        assert usage["unknown_source_count"] == 1
        by_code = {e["stock_code"]: e for e in usage["selections"]}
        # 당일 매도해도 쿼터는 남고 자리만 비운다.
        assert by_code["000001"]["occupies_seat"] is False
        assert by_code["000004"]["occupies_seat"] is True


def test_trim_new_plan_items_rechecks_quota_at_save():
    # 선택 뒤 사용량이 늘어난 경합: 기존 5종목(숨은 진주 3·핵심 2)에
    # 새 항목 3개를 합치면 핵심 1개만 남는다(합계 6·출처당 3).
    prior = ([{"stock_code": f"90000{i}",
               "candidate_source": "hidden_gem"} for i in range(3)]
             + [{"stock_code": f"90001{i}",
                 "candidate_source": "liquidity_core"} for i in range(2)])
    new_items = [
        {"stock_code": "000001", "candidate_source": "hidden_gem",
         "tranche": 1},
        {"stock_code": "100001", "candidate_source": "liquidity_core",
         "tranche": 1},
        {"stock_code": "100002", "candidate_source": "liquidity_core",
         "tranche": 1},
        {"stock_code": "000002", "candidate_source": "staged_confirmation",
         "tranche": 2, "first_date": "2026-12-30"},
    ]
    kept, dropped = _trim_new_plan_items(
        new_items, prior, held_codes=set(), run_date="2026-12-31")
    assert [i["stock_code"] for i in kept] == ["100001", "000002"], kept
    assert {d["stock_code"] for d in dropped} == {"000001", "100002"}
    # 보유 19 + 미체결 기존 1 = 자리 20, 새 종목은 잘린다.
    kept, dropped = _trim_new_plan_items(
        [{"stock_code": "000001", "candidate_source": "hidden_gem",
          "tranche": 1}],
        [{"stock_code": "900001", "candidate_source": "hidden_gem"}],
        held_codes={f"800{i:03d}" for i in range(19)},
        run_date="2026-12-31")
    assert kept == [] and dropped[0]["stock_code"] == "000001"


def cli_guard_error(args) -> str | None:
    """CLI 인자 조합이 운영 규칙을 어기면 오류 문구, 아니면 None.

    순수 함수로 분리해 ops_runner 실제 인자(--skip-held
    --plan-only --execute)가 허용되는지 테스트로 고정한다.
    거부만 검사하면 전부 거부하는 버그를 못 잡는다(클로드 지적).
    """
    live = args.execute or args.plan_only or args.init_shadow_v2
    overridden = (args.capital != DEFAULT_CAPITAL
                  or args.max_per_stock != DEFAULT_MAX_PER_STOCK)
    prod_dir = (os.path.normcase(os.path.realpath(args.log_dir))
                == os.path.normcase(os.path.realpath(LOG_DIR)))
    if live and overridden:
        return ("--capital/--max-per-stock 변경은 진단용 dry-run "
                "전용입니다.")
    if live and (not prod_dir or (args.date and args.date
                                  != kst_today().isoformat())):
        return "--execute/--plan-only/--init-shadow-v2는 --log-dir/--date 변경 불가입니다."
    if live and args.no_ml_brake:
        return "--no-ml-brake는 진단용 dry-run 전용입니다."
    if live and args.no_shadow:
        return "--no-shadow는 진단용 dry-run 전용입니다."
    if not live and prod_dir:
        return ("진단 dry-run은 운영 폴더에 기록하지 않습니다. "
                "--log-dir로 별도 폴더를 지정해야 합니다.")
    return None


def main() -> None:
    ap = argparse.ArgumentParser(description="매일 운영 판단 기록")
    ap.add_argument("codes", nargs="*",
                    help="후보 종목코드(기본: 전 종목 후보 깔때기)")
    ap.add_argument("--legacy-universe", action="store_true",
                    help="옛 고정 유니버스 50개로 판단(진단용)")
    ap.add_argument("--execute", action="store_true",
                    help="매도만 실제 모의 주문 전송. --plan-only와 "
                         "함께만 허용(직접 매수는 분할 우회라 거부)")
    ap.add_argument("--skip-held", action="store_true",
                    help="잔고 조회로 보유 종목 매도 판단 + 중복 매수 방지"
                         "(클라이언트가 있으면 기본으로 조회한다)")
    ap.add_argument("--capital", type=int, default=DEFAULT_CAPITAL)
    ap.add_argument("--max-per-stock", type=int, default=DEFAULT_MAX_PER_STOCK)
    ap.add_argument("--log-dir", default=LOG_DIR)
    ap.add_argument("--date", default=None, help="기록 날짜 YYYY-MM-DD(기본 오늘)")
    ap.add_argument("--plan-only", action="store_true",
                    help="매수는 주문하지 않고 실행 계획 파일만 남긴다"
                         "(장중 감시가 10:00~15:20에 실행, 확인형 분할)")
    ap.add_argument("--no-shadow", action="store_true",
                    help="그림자 포트폴리오 기록을 끈다(기본 켜짐)")
    ap.add_argument("--init-shadow-v2", action="store_true",
                    help="그림자 v2 상태 파일만 명시 초기화하고 종료"
                         "(이미 있으면 검증만 하고 덮지 않음, 주문 없음)")
    ap.add_argument("--no-ml-brake", action="store_true",
                    help="머신러닝 보조 브레이크를 끈다(진단용, 기본 켜짐)")
    args = ap.parse_args()
    guard_error = cli_guard_error(args)
    if guard_error:
        ap.error(guard_error)
    if args.init_shadow_v2:
        path, created = init_shadow_state_file(args.log_dir, args.capital)
        print(f"그림자 v2 상태 파일 {'초기화' if created else '기존 유지'}: {path}")
        return
    if (args.execute or args.plan_only) and (
            args.codes or args.legacy_universe):
        # 실제 운영의 후보 원천은 후보 깔때기 하나다. 명시 종목이나
        # 옛 유니버스로 실행 계획을 만들면 하루 신규 상한·출처별
        # 제한을 우회한다. 진단용 dry-run(계획·실행 없음)만 허용.
        ap.error("명시 종목/--legacy-universe는 진단용 dry-run 전용입니다. "
                 "--execute/--plan-only와 함께 쓸 수 없습니다.")

    load_env()
    client = None
    holdings = None
    if args.execute or args.skip_held or os.environ.get("KIWOOM_APP_KEY"):
        from kiwoom_client import KiwoomClient
        try:
            client = KiwoomClient()
        except RuntimeError as e:
            if args.execute or args.plan_only or args.skip_held:
                raise
            print(f"경고: {e} 단기 층은 연기 판정으로 기록됩니다.",
                  file=sys.stderr)
    if args.plan_only and client is None:
        # 보유·현금을 모른 채 실행 계획을 만들지 않는다.
        ap.error("--plan-only에는 키움 클라이언트(잔고·예수금 조회)가 "
                 "필요합니다.")
    records = run_daily(candidates=args.codes or None, holdings=holdings,
                        execute=args.execute, client=client,
                        capital=args.capital, max_per_stock=args.max_per_stock,
                        log_dir=args.log_dir, run_date=args.date,
                        plan_only=args.plan_only,
                        shadow=not args.no_shadow,
                        ml_brake_enabled=not args.no_ml_brake,
                        use_funnel=False if args.legacy_universe else None)
    decisions = [r for r in records
                 if r.get("record_type") in (None, "decision")]
    sells = [r for r in records if r.get("record_type") == "sell"]
    shadows = [r for r in records if r.get("record_type") == "shadow"]
    blocked = [r for r in decisions if r["blocked"]]
    deferred = [r for r in decisions if r["order_status"] == "deferred"]
    ordered = [r for r in decisions if r["ordered"]]
    planned = [r for r in decisions if r["order_status"] == "planned"]
    sold = [r for r in sells if r["sold"]]
    planned_sells = [r for r in sells if r["sell_qty"] > 0]
    print(f"{records[0]['date']} 판단 {len(decisions)}건, "
          f"차단 {len(blocked)}건, 연기 {len(deferred)}건, "
          f"매도 {len(sold) if args.execute else len(planned_sells)}건, "
          f"주문 {len(ordered)}건"
          + (f", 계획 {len(planned)}건(장중 실행 창)" if args.plan_only else "")
          + f"{'' if args.execute else ' (dry-run)'}")
    for r in records:
        if r.get("record_type") == "candidate_funnel":
            counts = r["stage_counts"]
            print(f"  [깔때기] 전 종목 {counts['all_scores']}개, "
                  f"safe+grey {counts['safe_grey']}개, "
                  f"숨은 진주 대기열 {counts['hidden_gem']['queue']}개, "
                  f"유동성 핵심 대기열 {counts['liquidity_core']['queue']}개, "
                  f"관심 급증 감시 {counts['interest_surge_watch']}개, "
                  f"신규 선택 {counts['selected']}개")
    for r in sells:
        print(f"  [매도] {r['stock_code']} {r['corp_name'] or ''} "
              f"{r['decision']} {r['sell_qty']}/{r['held_qty']}주 "
              f"{r['sell_status']} - {r['reason']}")
    for r in decisions:
        warn = f" 경고{r['llm_warning']}" if r.get("llm_warning") else ""
        source = f" [{r['candidate_source']}]" \
            if r.get("candidate_source") else ""
        print(f"  {r['stock_code']} {r['corp_name'] or ''}{source} "
              f"{r['decision']} 비중 {r['weight_pct']}%{warn} "
              f"{r['order_status']} - {r['reason']}"
              + (f" / {r['disclosure_reason']}" if r.get("disclosure_reason")
                 and r.get("llm_warning") else ""))
    for r in shadows:
        if r.get("profile"):
            print(f"  [그림자] {r['profile_label']} 평가액 "
                  f"{r['equity_krw']:,}원 누적 {r['return_pct']:+.2f}% "
                  f"당일 {r['daily_return_pct']:+.2f}% "
                  f"투자 {r['invested_pct']}% 현금 {r['cash_pct']}% "
                  f"({r['status']}, 실제 주문 없음)")
        else:
            print(f"  [그림자] 실패: {r.get('error')}")


if __name__ == "__main__":
    main()
