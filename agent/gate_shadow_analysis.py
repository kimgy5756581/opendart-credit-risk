"""게이트 그림자 실험 재생 분석: -5%/+7% 임계값 검증용.

장중 실행 기록(record_type="execution")의 gate_shadow에는 같은
시세로 9개 조합(-3/-5/-7% × +5/+7/+10%)이 각각 실행/대기/취소
중 무엇을 했을지가 남는다. 이 스크립트는 계획 항목(날짜+종목+
차수)마다 하루치 관측을 시간순으로 재생해 조합별 첫 진입
시점·가격을 복원한다. 진입하지 못한 조합은 현금(수익률 0)으로
둔다. 게이트의 이득(급락/급등 구간 진입 회피)과 비용(진입
포기·지연)을 같은 잣대로 보기 위해서다.

--prices CSV(date,stock_code,close)를 주면 진입가 대비 이후
1/5/20거래일 종가 수익률을 계산한다. 거래일은 CSV에 있는
날짜 순서로 센다. 가격 파일이 없으면 진입 통계만 낸다.

표본 정의: 유효한 아침 계획 금액으로 한 주 이상 매수 가능한
정규 운영 관측에서 각 조합의 대기·진입·종료를 독립적으로
재생한다. 장중 계좌 현금 경쟁은 반영하지 않는다. is_live는
실제 체결 여부가 아니라 실주문에 쓰는 임계값 조합을 뜻한다.
dry_run=False가 명시되지 않은 옛 기록은 표본에서 제외한다
(일부만 제외하면 실주문 판정 기준 비대칭이 생긴다).

판정 기준(사전 고정, 운영 중 바꾸지 않는다):
- 조합이 실주문 조합과 실제로 갈린 계획 항목이 20건 미만이면
  결론을 내지 않는다(관측 부족으로 보고).
- 비교 지표는 5거래일 포트폴리오 수익률(미진입=0 포함 평균)과
  진입 종목 중 -5% 이하 손실 비율이다. 실주문 조합보다 두
  지표가 모두 나쁘지 않고 하나가 뚜렷이 나은 조합만 교체
  후보로 올린다. 교체는 자동이 아니라 사람이 결정한다.

E3 개정(2026-12-30, 클로드·챗지피티 실제 파일 상담): 기존
갈림 20건 기준은 observation_ready(관측 충족)로 유지하고,
conclusion_ready는 5거래일 만기된 갈린 항목 20건으로 강화한다
(결론을 늦출 수만 있는 방향). 만기는 종목별 행 개수가 아니라
가격 CSV 전체 날짜 합집합(시장 거래일 달력)으로 세며, 미진입
0%도 만기 후에만 분모에 넣는다. 시장은 지났는데 해당 종목
종가만 없으면 stalled(거래정지·폐지 추정)로 제외하되 따로
세어 보고한다. 마지막 가격 강제 만기는 쓰지 않는다.

E4 개정(2027-01-01 유휴 감사): 하루가 종결되지 않은 항목
(마지막 관측에도 WAIT 조합이 남음)은 미진입 0%로 확정하지 않고
결론 표본에서 빼 따로 센다. 게이트 그림자 버전·사유 코드·
등락률·실행 창이 서로 어긋난 관측이 하나라도 있으면 항목 전체를
제외한다. 날짜 표기(20261231/2026-12-31)는 하나로 합치고,
run_at은 시간대를 포함해 실제 시각순으로 정렬하며 항목 날짜와
다르면 제외한다. 포트폴리오 수익률은 계획 금액 중 실제 주식에
들어가는 몫(수량×진입가/계획금액)만 반영한다(현금 드래그).
갈림은 진입 여부나 진입가가 실제로 다를 때만 센다.

E5 개정(2027-01-01 클로드 실제 파일 상담 반영): 판정 시각
(verdict_at)이 있으면 그 시각으로 대조한다(run_at은 실행 시작
시각이라 경계에서 갈릴 수 있다). 결론 기준에 데이터 완결을
더한다: 달력상 만기가 지났는데 가격이 없는 갈린 항목(no_prices·
uncovered)이나 아직 해소되지 않은 정지(stalled) 갈린 항목이
있으면 conclusion_ready가 아니다. 정지는 재개 후 첫 종가로
평가해 해소한다(미래 방향, E6에서 주 분석 제외로 개정). 종가 간
±32%를 넘는 변동은 분할 등 기업행위 신호로 보고 분석을 거부한다.

E6 개정(2027-01-01 챗지피티 실제 파일 상담 반영): 가격 CSV는
장중 진입가와 같은 원시 종가 기준이어야 한다(수정 종가 혼용
금지). 정지 해소분은 주 분석(정확한 5거래일 평가)에 넣지 않고
따로 세며, 진입한 항목의 평가 가격이 없으면(공통 진입 포함)
결론을 막는다. ±32% 검사는 표본 종목의 연속 거래일만 본다.
run_at·verdict_at 양쪽 날짜와 순서를 대조하고, 계획 체크섬이
관측 간 다르면 항목을 제외한다.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import os
import statistics
from datetime import (date as _date, datetime as _datetime,
                      time as _time, timedelta as _timedelta,
                      timezone as _timezone)
from collections import defaultdict

from summary import (LOG_DIR, dedupe_records, gate_shadow_eligible,
                     load_logs)

HORIZONS = (1, 5, 20)
MIN_DIVERGED_ITEMS = 20
# 실험 사양 고정 (execution_window.GATE_SHADOW_*와 동일해야 한다.
# 조합을 바꾸면 게이트 그림자 버전을 올리고 여기도 함께 바꾼다.)
EXPECTED_COMBOS = frozenset(
    f"{down:+g}/{up:+g}"
    for down in (-3.0, -5.0, -7.0) for up in (5.0, 7.0, 10.0))
LIVE_COMBO = "-5/+7"
# execution_window.GATE_SHADOW_VERSION과 동일해야 한다. 버전이
# 다르면 판정 의미가 달라졌을 수 있어 옛 기록과 섞지 않는다.
EXPECTED_VERSION = "gate-shadow-v1-20261230"
_KST = _timezone(_timedelta(hours=9))
# 버전 v1 판정 사유와 행동의 고정 대응(execution_window.evaluate_item).
_REASON_ACTION = {
    "urgent_block": "SKIP", "window_expired": "SKIP",
    "disclosure_unverified": "WAIT",
    "disclosure_unverified_at_force": "SKIP",
    "before_window": "WAIT", "quote_unavailable": "WAIT",
    "quote_unavailable_at_force": "SKIP",
    "safety_gate_wait": "WAIT", "safety_gate_at_force": "SKIP",
    "conditions_met": "EXECUTE", "forced_execution": "EXECUTE",
}
# 임계값과 무관한 사유: 한 조합에 있으면 전 조합이 같아야 한다.
_INDEPENDENT_REASONS = frozenset({
    "urgent_block", "window_expired", "disclosure_unverified",
    "disclosure_unverified_at_force", "before_window",
    "quote_unavailable", "quote_unavailable_at_force"})


def _finite_float(value):
    try:
        out = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return out if math.isfinite(out) else None


def _parse_run_at(value):
    """run_at을 KST datetime으로. 시간대 없으면 KST로 본다.

    문자열 정렬은 시간대 표기가 다르면 실제 순서와 어긋나므로
    반드시 시각으로 파싱해 정렬한다. 못 읽으면 None.
    """
    try:
        dt = _datetime.fromisoformat(str(value).strip())
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_KST)
    return dt.astimezone(_KST)


def _affordable(record: dict) -> bool:
    """계획 금액으로 한 주 이상 살 수 있는 관측인지 여부.

    현금 상한(장중 잔액·주문 순서)은 표본 조건이 아니다.
    조합마다 현금 경로가 달라 실주문 조합의 현금 부족으로
    표본을 고르면 비교가 비대칭이 된다. 기준은 아침 계획에
    확정된 planned 금액이다.
    """
    planned = record.get("planned_amount_krw")
    try:
        price = int(record.get("current_price"))
    except (TypeError, ValueError, OverflowError):
        return False
    return (price > 0 and isinstance(planned, (int, float))
            and price <= planned)


def _observation_complete(record: dict, item_date=None) -> bool:
    shadow = record.get("gate_shadow")
    if not isinstance(shadow, dict):
        return False
    if shadow.get("version") != EXPECTED_VERSION:
        return False
    started_at = _parse_run_at(record.get("run_at"))
    if started_at is None:
        return False
    # 판정 시각이 기록돼 있으면 그것으로, 없으면 run_at으로 대조.
    # 양쪽 날짜가 항목 날짜와 같고 시작이 판정보다 늦지 않아야 한다.
    run_at = _parse_run_at(record.get("verdict_at")
                           or record.get("run_at"))
    if run_at is None or started_at > run_at:
        return False
    if item_date is not None and (
            run_at.date().isoformat() != item_date
            or started_at.date().isoformat() != item_date):
        return False
    combos = shadow.get("combos") or []
    if not isinstance(combos, list):
        return False
    change = _finite_float(record.get("change_pct"))
    price = _finite_float(record.get("current_price"))
    keys, live, reasons = [], [], []
    for c in combos:
        if not isinstance(c, dict):
            return False
        try:
            key = f"{c['down_pct']:+g}/{c['up_pct']:+g}"
        except (KeyError, TypeError, ValueError):
            return False
        down = _finite_float(c.get("down_pct"))
        up = _finite_float(c.get("up_pct"))
        if down is None or up is None:
            return False
        keys.append(key)
        if c.get("is_live") is True:
            live.append(key)
        elif c.get("is_live") not in (False, None):
            return False
        action = c.get("action")
        reason = c.get("reason_code")
        if reason not in _REASON_ACTION or _REASON_ACTION[reason] != action:
            return False
        t = run_at.time()
        if reason == "window_expired" and t <= _time(15, 20):
            return False
        if reason == "before_window" and t >= _time(10, 0):
            return False
        if reason in ("disclosure_unverified", "quote_unavailable") \
                and not (_time(10, 0) <= t < _time(15, 0)):
            # 공시 미확인은 창 전에도 WAIT가 먼저 반환된다.
            if reason == "quote_unavailable" or t >= _time(15, 0):
                return False
        if reason in ("disclosure_unverified_at_force",
                      "quote_unavailable_at_force") and t < _time(15, 0):
            return False
        reasons.append(reason)
        # gated는 기록된 등락률과 임계값으로 다시 계산해 대조한다.
        expected_gated = (None if change is None
                          else bool(change <= down or change >= up))
        if c.get("gated") is not expected_gated:
            return False
        if action == "EXECUTE":
            # 실행은 창 안·시세 확인·게이트 통과일 때만 가능하다.
            if not (_time(10, 0) <= run_at.time() <= _time(15, 20)):
                return False
            if change is None or price is None or price <= 0:
                return False
            if expected_gated:
                return False
            if (reason == "forced_execution") != (run_at.time() >= _time(15, 0)):
                return False
        if reason in ("safety_gate_wait", "safety_gate_at_force"):
            if not expected_gated:
                return False
            if (reason == "safety_gate_at_force") != (run_at.time() >= _time(15, 0)):
                return False
    independent = [r for r in reasons if r in _INDEPENDENT_REASONS]
    if independent and len(set(reasons)) != 1:
        return False
    return (len(keys) == len(set(keys))
            and set(keys) == EXPECTED_COMBOS
            and live == [LIVE_COMBO])

def replay(records: list[dict]) -> dict:
    return _replay_with_excluded(records)[0]


def _replay_with_excluded(records: list[dict]):
    """계획 항목별 조합 진입 복원.

    반환은 (재생 결과, 불완전 관측으로 제외된 항목 수).

    반환: {(date, code, tranche): {combo_key: {entered, run_at,
    price, down_pct, up_pct, is_live}}}
    같은 항목의 관측은 run_at 시간순으로 본다. 조합별로 첫
    EXECUTE(한 주를 살 수 있는 관측)가 진입이고, SKIP은 그
    조합의 그날 종결이다. planned보다 비싼 관측에서 EXECUTE한
    조합도 금액 부족(amount_below_price)으로 종결돼 이후
    가격 하락에 되살아나지 않는다. 기다리던(WAIT) 조합은
    이후 관측에서 진입할 수 있다. 하루 종일 한 주도 살 수
    없었던 항목은 표본에서 뺀다(분모 오염 방지).
    """
    items: dict[tuple, list[dict]] = defaultdict(list)
    invalid_identity: set[str] = set()
    for r in dedupe_records(records):
        if r.get("record_type") != "execution":
            continue
        # 과거 로그 소급 필터: 주문 경계 밖·dry-run 기록은
        # 표본이 아니다(summary.gate_shadow_eligible와 동일).
        if not gate_shadow_eligible(r):
            continue
        # gate_shadow 키 자체가 없으면 의도적 미기록으로 건너뛴다.
        # 키가 있는데 combos가 비었거나 없으면 손상된 관측이라
        # 항목에 넣어 완전성 검사에서 제외시킨다.
        if "gate_shadow" not in r:
            continue
        # 날짜 표기와 종목 코드 공백을 정규화해 같은 항목이
        # 두 건으로 세어지지 않게 한다. 정규화할 수 없으면
        # 항목을 특정할 수 없어 불완전으로 제외한다.
        day = _normalize_date(r.get("date"))
        code = r.get("stock_code")
        code = code.strip() if isinstance(code, str) else None
        if day is None or not code:
            invalid_identity.add(repr((r.get("date"), r.get("stock_code"),
                                       r.get("tranche"))))
            continue
        key = (day, code, r.get("tranche"))
        items[key].append(r)
    result: dict[tuple, dict] = {}
    excluded_incomplete = len(invalid_identity)
    excluded_unaffordable = 0
    excluded_quote_failed = 0
    for key, observations in items.items():
        # 관측 하나라도 조합이 누락·중복이거나 실주문 조합이
        # 다르면 진입·종결 복원이 틀어지므로 항목 전체 제외.
        if not all(_observation_complete(r, key[0])
                   for r in observations):
            excluded_incomplete += 1
            continue
        # 같은 항목의 계획 금액이 관측마다 다르면 어느 금액이
        # 계약인지 알 수 없어 항목 전체를 제외한다.
        if len({r.get("planned_amount_krw")
                for r in observations}) != 1:
            excluded_incomplete += 1
            continue
        # 같은 날 계획을 다시 작성한 관측이 섞이면 체크섬이 갈린다.
        checksums = {r.get("plan_checksum") for r in observations
                     if r.get("plan_checksum")}
        if len(checksums) > 1:
            excluded_incomplete += 1
            continue
        if not any(_affordable(r) for r in observations):
            # 시세 조회 실패와 실제 고가를 구분해 센다.
            if all(_finite_float(r.get("current_price")) is None
                   for r in observations):
                excluded_quote_failed += 1
            else:
                excluded_unaffordable += 1
            continue
        observations.sort(key=lambda r: _parse_run_at(
            r.get("verdict_at") or r.get("run_at")))
        combos: dict[str, dict] = {}
        closed: set[str] = set()
        for r in observations:
            for c in r["gate_shadow"]["combos"]:
                ckey = f"{c['down_pct']:+g}/{c['up_pct']:+g}"
                entry = combos.setdefault(ckey, {
                    "down_pct": c["down_pct"], "up_pct": c["up_pct"],
                    "is_live": c.get("is_live") is True,
                    "entered": False, "closed": False,
                    "planned_amount_krw":
                        observations[0].get("planned_amount_krw"),
                    "run_at": None, "price": None})
                if ckey in closed:
                    continue
                if c["action"] == "SKIP":
                    closed.add(ckey)
                elif c["action"] == "EXECUTE":
                    closed.add(ckey)
                    if _affordable(r):
                        entry.update(
                            entered=True, run_at=r.get("run_at"),
                            entry_verdict_at=(r.get("verdict_at")
                                              or r.get("run_at")),
                            price=r.get("current_price"))
        for ckey, entry in combos.items():
            entry["closed"] = ckey in closed
        result[key] = combos
    return (result, excluded_incomplete, excluded_unaffordable,
            excluded_quote_failed)


def _normalize_date(value) -> str | None:
    """날짜를 ISO(YYYY-MM-DD)로 정규화한다. 형식이 틀리면 None.

    '20261231' 같은 형식을 그대로 문자열 비교하면 '-'보다
    숫자가 커서 당일 종가가 미래로 잡히는 사고가 난다.
    """
    text = str(value or "").strip()[:10]
    if len(text) == 8 and text.isdigit():
        text = f"{text[:4]}-{text[4:6]}-{text[6:]}"
    try:
        return _date.fromisoformat(text).isoformat()
    except ValueError:
        return None


def _clean_series(rows) -> dict[str, float]:
    """(날짜, 종가) 목록 -> {ISO 날짜: 종가}. 중복·비정상 정리.

    같은 날짜·같은 종가는 하나로 합치고, 같은 날짜에 다른
    종가가 있으면 데이터 오류로 ValueError를 낸다. 비유한·
    0 이하 종가와 날짜 형식 오류 행은 버린다.
    """
    cleaned: dict[str, float] = {}
    for raw_date, raw_close in rows or []:
        day = _normalize_date(raw_date)
        try:
            close = float(raw_close)
        except (TypeError, ValueError, OverflowError):
            continue
        if day is None or not math.isfinite(close) or close <= 0:
            continue
        if day in cleaned and cleaned[day] != close:
            raise ValueError(
                f"같은 날짜에 다른 종가: {day} {cleaned[day]} vs {close}")
        cleaned[day] = close
    return cleaned


def load_prices(path: str) -> dict[str, list[tuple[str, float]]]:
    """CSV(date,stock_code,close) -> 종목별 날짜순 종가 목록."""
    raw: dict[str, list[tuple[str, float]]] = defaultdict(list)
    with open(path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            try:
                close = float(row["close"])
            except (KeyError, TypeError, ValueError):
                continue
            raw[str(row["stock_code"]).strip()].append(
                (str(row["date"]), close))
    return {code: sorted(_clean_series(rows).items())
            for code, rows in raw.items()}


def _classify_maturity(code, item_date, horizon, cleaned, calendar):
    """항목 단위 만기 판정. 조합과 무관하게 항목당 한 번만 한다.

    반환 (상태, 평가 종가): immature(시장이 horizon거래일
    미경과) / no_prices(달력상 만기 경과인데 종목 시계열 없음=
    수집 누락) / uncovered(진입일이 달력에 없음) / stalled(시장
    horizon거래일째 종가 없음이고 이후 종가도 없음=미해소 정지) /
    stalled_resolved(horizon일 종가는 없지만 재개 후 첫 종가로
    평가) / mature.
    """
    day = _normalize_date(item_date)
    if day is None:
        return "no_prices", None
    if day not in set(calendar):
        # 진입일이 달력에 없으면 CSV가 진입일 구간을 덮는지
        # 알 수 없다(최근 가격만 받은 경우 등).
        return "uncovered", None
    after = [d for d in calendar if d > day]
    if len(after) < horizon:
        return "immature", None
    series = cleaned.get(code)
    if not series:
        return "no_prices", None
    close = series.get(after[horizon - 1])
    if close is not None:
        return "mature", close
    # 정지 해소: horizon일 이후 첫 종가(실제 청산 가능 가격).
    later = [series[d] for d in sorted(series) if d > after[horizon - 1]]
    if later:
        return "stalled_resolved", later[0]
    return "stalled", None

def forward_return(series: list[tuple[str, float]], entry_date: str,
                   entry_price, horizon: int):
    """진입일 이후 horizon번째 거래일 종가 대비 수익률(%).

    종목 시계열 기준의 보조 함수다. analyze의 만기·평가 종가는
    시장 달력(_classify_maturity)을 쓴다.
    """
    try:
        price = float(entry_price)
    except (TypeError, ValueError, OverflowError):
        return None
    day = _normalize_date(entry_date)
    if day is None or not math.isfinite(price) or price <= 0:
        return None
    cleaned = _clean_series(series)
    future = [cleaned[d] for d in sorted(cleaned) if d > day]
    if len(future) < horizon:
        return None
    return 100.0 * (future[horizon - 1] / price - 1)


def _valid_entry_price(value) -> bool:
    try:
        price = float(value)
    except (TypeError, ValueError, OverflowError):
        return False
    return math.isfinite(price) and price > 0


def analyze(records: list[dict], prices: dict | None = None) -> dict:
    (replayed_all, excluded_incomplete, excluded_unaffordable,
     excluded_quote_failed) = _replay_with_excluded(records)
    # 조합 완전성: 기대 조합 집합(전체 합집합)을 다 갖추고
    # 실주문 조합이 정확히 하나이며 진입가가 유효한 항목만
    # 공통 비교 표본으로 쓴다. 누락 조합을 미진입으로 간주하면
    # 분모가 다시 갈린다.
    expected = EXPECTED_COMBOS
    replayed = {}
    excluded_unresolved = 0
    for key, combos in replayed_all.items():
        live_keys = {k for k, c in combos.items() if c["is_live"]}
        bad_price = any(c["entered"] and not _valid_entry_price(c["price"])
                        for c in combos.values())
        if set(combos) != expected or live_keys != {LIVE_COMBO} or bad_price:
            excluded_incomplete += 1
            continue
        # 마지막 관측에도 WAIT가 남은 항목은 하루가 종결되지
        # 않았다. 미진입 0%로 확정하면 관측이 끊긴 날이 특정
        # 조합에 유리하게 세어지므로 결론 표본에서 빼고 센다.
        if not all(c.get("closed") for c in combos.values()):
            excluded_unresolved += 1
            continue
        replayed[key] = combos

    combo_keys = sorted(expected, key=lambda k: (
        float(k.split("/")[0]), float(k.split("/")[1]))) if replayed else []

    def diverged_vs_live(combos, ckey=None):
        live = next(c for c in combos.values() if c["is_live"])
        targets = ([combos[ckey]] if ckey else
                   [c for c in combos.values() if not c["is_live"]])
        # 진입 시각만 다르고 진입가가 같으면 경제적으로 갈린
        # 것이 아니다. 진입 여부나 진입가가 다를 때만 센다.
        return any(c["entered"] != live["entered"]
                   or (c["entered"] and live["entered"]
                       and float(c["price"]) != float(live["price"]))
                   for c in targets)

    diverged = sum(1 for combos in replayed.values()
                   if diverged_vs_live(combos))

    # 항목·horizon 단위 공통 만기 판정 (E3). prices=None은
    # 가격 분석 미요청, prices={}는 요청했으나 유효 가격 없음.
    maturity: dict[tuple, tuple[str, float | None]] = {}
    maturity_counts: dict[int, dict[str, int]] = {}
    if prices is not None:
        cleaned = {str(code).strip(): _clean_series(rows)
                   for code, rows in prices.items()}
        calendar = sorted({d for series in cleaned.values()
                           for d in series})
        # 종가 간 가격제한폭(±30%)을 크게 넘는 변동은 분할·병합
        # 등 기업행위 신호다. 수정주가가 아니면 수익률이 틀어지므로
        # 분석을 거부한다(반올림 여유를 둬 32% 기준).
        item_codes = {key[1] for key in replayed}
        calendar_set = set(calendar)
        for code in item_codes:
            series = cleaned.get(code) or {}
            days = [d for d in calendar if d in series]
            for prev, nxt in zip(days, days[1:]):
                # 연속 거래일이 아니면 누적 변동일 수 있어 보지 않는다.
                if calendar.index(nxt) != calendar.index(prev) + 1:
                    continue
                ratio = series[nxt] / series[prev]
                if ratio > 1.32 or ratio < 0.68:
                    raise ValueError(
                        f"기업행위 의심 종가 변동: {code} {prev}->{nxt} "
                        f"{series[prev]}->{series[nxt]} "
                        f"(원시 종가 기준 확인 필요)")
        weekend = [d for d in calendar
                   if _date.fromisoformat(d).weekday() >= 5]
        if weekend:
            raise ValueError(f"주말 날짜 행이 달력을 오염시킨다: {weekend[:5]}")
        # 달력 내부 구멍: 진입일 직후 구간이 통째로 비면 h번째
        # 거래일이 엉뚱한 날로 밀린다. 평일 5일 누락까지는 긴
        # 연휴로 허용한다.
        for prev, nxt in zip(calendar, calendar[1:]):
            a = _date.fromisoformat(prev)
            b = _date.fromisoformat(nxt)
            missing = sum(1 for k in range(1, (b - a).days)
                          if (a + _timedelta(days=k)).weekday() < 5)
            if missing > 5:
                raise ValueError(
                    f"달력 구멍: {prev}->{nxt} 평일 {missing}일 누락")
        for horizon in HORIZONS:
            counts = {"mature": 0, "immature": 0, "no_prices": 0,
                      "stalled": 0, "stalled_resolved": 0,
                      "uncovered": 0}
            for (date, code, _tranche) in replayed:
                status, close = _classify_maturity(
                    code, date, horizon, cleaned, calendar)
                maturity[(date, code, _tranche, horizon)] = (status, close)
                counts[status] += 1
            maturity_counts[horizon] = counts

    def is_mature(key, horizon):
        # 정지 해소분(재개 후 종가)은 평가 시점이 달라 주 분석에
        # 넣지 않는다. 따로 세어 사람이 판단한다.
        return maturity.get((*key, horizon), (None, None))[0] == "mature"

    diverged_mature_5d = None
    stalled_diverged_5d = None
    if prices is not None:
        diverged_mature_5d = sum(
            1 for key, combos in replayed.items()
            if is_mature(key, 5) and diverged_vs_live(combos))
        stalled_diverged_5d = sum(
            1 for key, combos in replayed.items()
            if maturity.get((*key, 5), (None,))[0] == "stalled"
            and diverged_vs_live(combos))

    rows = []
    for ckey in combo_keys:
        entries = [combos[ckey] for combos in replayed.values()]
        entered = [e for e in entries if e["entered"]]
        row = {
            "combo": ckey,
            "down_pct": entries[0]["down_pct"] if entries else None,
            "up_pct": entries[0]["up_pct"] if entries else None,
            "is_live": bool(entries and entries[0]["is_live"]),
            "items": len(entries),
            "entered": len(entered),
            "entry_rate_pct": round(100 * len(entered) / len(entries), 1)
                              if entries else None,
            "diverged_vs_live": sum(
                1 for combos in replayed.values()
                if diverged_vs_live(combos, ckey)),
            "diverged_entry_vs_live": sum(
                1 for combos in replayed.values()
                if combos[ckey]["entered"]
                != next(c for c in combos.values()
                        if c["is_live"])["entered"]),
            "diverged_mature_5d_vs_live": (
                sum(1 for key, combos in replayed.items()
                    if is_mature(key, 5)
                    and diverged_vs_live(combos, ckey))
                if prices is not None else None),
        }
        # 결론 기준은 조합별이다(실주문 조합 자체는 None).
        # 만기 갈림 20건에 더해 데이터 완결을 요구한다: 고칠 수
        # 있는 결측(no_prices·uncovered)과 미해소 정지가 갈린
        # 항목에 있으면 그 허용폭이 선택의 여지가 된다.
        missing_diverged = (
            sum(1 for key, combos in replayed.items()
                if maturity.get((*key, 5), (None,))[0]
                in ("no_prices", "uncovered", "stalled",
                    "stalled_resolved")
                and diverged_vs_live(combos, ckey))
            if prices is not None else None)
        row["diverged_missing_5d_vs_live"] = missing_diverged
        # 공통 진입 항목의 결측도 손실률 순위를 뒤집으므로,
        # 후보나 실주문이 진입한 항목 전체의 결측을 막는다.
        required_missing = (
            sum(1 for key, combos in replayed.items()
                if (maturity.get((*key, 5), (None,))[0]
                    in ("no_prices", "uncovered", "stalled")
                    and (combos[ckey]["entered"] or next(
                        c for c in combos.values()
                        if c["is_live"])["entered"]))
                # 해소분은 갈린 항목일 때만 막는다. 공통 진입
                # 해소분까지 막으면 풀 방법이 없는 영구 차단이 된다.
                or (maturity.get((*key, 5), (None,))[0]
                    == "stalled_resolved"
                    and diverged_vs_live(combos, ckey)))
            if prices is not None else None)
        row["required_missing_5d_vs_live"] = required_missing
        row["diverged_mature_dates_5d_vs_live"] = (
            len({key[0] for key, combos in replayed.items()
                 if is_mature(key, 5)
                 and diverged_vs_live(combos, ckey)})
            if prices is not None else None)
        row["diverged_mature_stocks_5d_vs_live"] = (
            len({key[1] for key, combos in replayed.items()
                 if is_mature(key, 5)
                 and diverged_vs_live(combos, ckey)})
            if prices is not None else None)
        row["conclusion_ready"] = (
            None if row["is_live"] else bool(
                prices is not None
                and row["diverged_mature_5d_vs_live"] is not None
                and row["diverged_mature_5d_vs_live"]
                >= MIN_DIVERGED_ITEMS
                and required_missing == 0))
        if prices is not None:
            for horizon in HORIZONS:
                portfolio, portfolio_nodrag, entered_only = [], [], []
                for key, combos in replayed.items():
                    status, close = maturity[(*key, horizon)]
                    if not is_mature(key, horizon):
                        continue  # 진입·미진입 모두 같은 분모
                    e = combos[ckey]
                    if not e["entered"]:
                        portfolio.append(0.0)  # 현금 보유, 만기 후에만
                        portfolio_nodrag.append(0.0)
                        continue
                    ret = 100.0 * (close / float(e["price"]) - 1)
                    # 계획 금액 중 주식에 들어가는 몫만 수익에
                    # 반영한다(수량 내림으로 남는 현금은 0%).
                    planned = e.get("planned_amount_krw")
                    entry_price = int(float(e["price"]))
                    invested = (1.0 if not isinstance(planned, int)
                                or entry_price <= 0 else
                                (planned // entry_price) * entry_price
                                / planned)
                    portfolio.append(ret * invested)
                    portfolio_nodrag.append(ret)
                    entered_only.append(ret)
                row[f"portfolio_{horizon}d_pct"] = (
                    round(statistics.mean(portfolio), 3)
                    if portfolio else None)
                row[f"portfolio_{horizon}d_pct_nodrag"] = (
                    round(statistics.mean(portfolio_nodrag), 3)
                    if portfolio_nodrag else None)
                row[f"entered_median_{horizon}d_pct"] = (
                    round(statistics.median(entered_only), 3)
                    if entered_only else None)
                row[f"loss_le_-5_{horizon}d_pct"] = (
                    round(100 * sum(1 for x in entered_only if x <= -5)
                          / len(entered_only), 1)
                    if entered_only else None)
                row[f"n_{horizon}d"] = len(portfolio)
                row[f"n_entered_{horizon}d"] = len(entered_only)
        rows.append(row)
    return {
        "items": len(replayed),
        "excluded_incomplete_items": excluded_incomplete,
        "excluded_unresolved_items": excluded_unresolved,
        "diverged_items": diverged,
        "diverged_dates": len({key[0] for key, combos
                                in replayed.items()
                                if diverged_vs_live(combos)}),
        "excluded_unaffordable_items": excluded_unaffordable,
        "excluded_quote_failed_items": excluded_quote_failed,
        "min_diverged_items": MIN_DIVERGED_ITEMS,
        "observation_ready": diverged >= MIN_DIVERGED_ITEMS,
        "diverged_mature_5d": diverged_mature_5d,
        "stalled_diverged_5d": stalled_diverged_5d,
        "maturity_counts": {f"{h}d": maturity_counts[h]
                            for h in HORIZONS} if prices is not None
                           else None,
        # E3 강화: 결론은 조합별 5일 만기 갈림 20건 기준.
        # 상단 값은 ready인 조합이 하나라도 있는지를 뜻한다.
        "conclusion_ready": any(r["conclusion_ready"] for r in rows),
        "combos": rows,
    }


def main() -> None:
    ap = argparse.ArgumentParser(
        description="게이트 그림자 실험 재생 분석(기록 전용)")
    ap.add_argument("--log-dir", default=LOG_DIR)
    ap.add_argument("--prices", default=None,
                    help="종가 CSV(date,stock_code,close)")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    prices = load_prices(args.prices) if args.prices else None
    result = analyze(load_logs(args.log_dir), prices)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    print(f"계획 항목 {result['items']}건, 조합이 갈린 항목 "
          f"{result['diverged_items']}건, 5일 만기 갈림 "
          f"{result['diverged_mature_5d']}건 "
          f"(결론 기준 만기 {result['min_diverged_items']}건: "
          f"{'충족' if result['conclusion_ready'] else '미달, 관측 부족'})")
    print(f"  불완전 관측 제외 항목 {result['excluded_incomplete_items']}건, "
          f"미종결 제외 항목 {result['excluded_unresolved_items']}건")
    if result["maturity_counts"]:
        print(f"  5일 만기 상태: {result['maturity_counts']['5d']}, "
              f"정지 추정 갈림 {result['stalled_diverged_5d']}건"
              f"{' (정지 항목 검토 필요)' if result['stalled_diverged_5d'] else ''}")
    for row in result["combos"]:
        line = (f"  {row['combo']}%{' (실주문)' if row['is_live'] else ''}: "
                f"진입 {row['entered']}/{row['items']} "
                f"({row['entry_rate_pct']}%)")
        if prices is not None:
            line += (f", 5일 포트폴리오 {row.get('portfolio_5d_pct')}% "
                     f"(n={row.get('n_5d')}), 진입 중앙값 "
                     f"{row.get('entered_median_5d_pct')}%, "
                     f"-5% 이하 {row.get('loss_le_-5_5d_pct')}%")
        print(line)


if __name__ == "__main__":
    main()
