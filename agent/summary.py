"""운영 기록 요약: agent/logs의 판단/장중 로그를 읽어 기획서 숫자를 낸다.

운영 일수, 총 판단 수, 차단 수/비율, 차단 종목 목록, 주문 수,
매도 수(계획/실행)를 출력한다. 매도 기록(record_type="sell")과
장중 실행 기록(record_type="execution")은 매수 판단 수에 세지
않고, 주문 수는 아침 즉시 주문과 실행 창 주문을 합친다.
그림자 기록(record_type="shadow")은 판단/주문 수에 세지 않고
프로필별 최신 가상 평가액/수익률만 따로 집계한다.
"""
from __future__ import annotations

import argparse
import hashlib
import glob
import json
import math
import os
import re
from collections import Counter
from datetime import date as _date

LOG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")
import sys as _sys
_sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from config import MAIN_CAP_AMOUNT_KRW  # noqa: E402


def gate_shadow_eligible(record: dict) -> bool:
    """그림자 게이트 표본 관측인지 여부(재생 분석과 같은 규칙).

    주문 경계 밖 항목(planned 비정수·0 이하·상한 초과, 차수
    비정상)과 dry-run 관측은 표본이 아니다. planned보다 비싼
    관측은 여기서 거르지 않는다: 조합별 종결 판정은 재생
    분석이 맡고, 요약은 관측 수 모니터링이다. 단 요약 집계는
    한 주를 살 수 있는 관측만 센다(아래 summarize 참조).
    execution_window.orderable_item과 같은 경계를 유지한다.
    """
    planned = record.get("planned_amount_krw")
    tranche = record.get("tranche")
    if type(planned) is not int or not 0 < planned <= MAIN_CAP_AMOUNT_KRW:
        return False
    if type(tranche) is not int or tranche not in (1, 2):
        return False
    # dry_run=False가 명시된 정규 실행 기록만 표본이다. 표시
    # 없는 옛 기록을 일부만(order_status=dry_run) 제외하면
    # 실주문 판정에 따라 표본이 골라지는 비대칭이 생기고,
    # 남은 옛 dry-run SKIP이 실제 진입을 종결시킬 수도 있다.
    return record.get("dry_run") is False


_DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")
_CODE_RE = re.compile(r"^[0-9]{6}\Z")
_BOOL_FIELDS = ("blocked", "ordered", "sold", "ml_brake",
                "ml_queue_demoted", "dry_run")


def _valid_date(value) -> bool:
    if not isinstance(value, str) or not _DATE_RE.match(value):
        return False
    try:
        _date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _finite_number(value):
    """유한한 실수만 통과시킨다(bool·NaN·Inf는 None)."""
    if type(value) is bool or not isinstance(value, (int, float)):
        return None
    return value if math.isfinite(value) else None


def _reject_constant(value):
    raise ValueError(f"비표준 JSON 상수: {value}")


def load_logs_with_diagnostics(
        log_dir: str = LOG_DIR) -> tuple[list[dict], dict]:
    """로그를 읽되 깨진 입력이 정상 집계로 둔갑하지 않게 진단한다.

    반환 기록은 dict이고 날짜가 유효한 것만 남긴다. 진단의
    hold_reasons가 비어 있지 않으면 호출자(export)는 부분 집계를
    정상 수치로 공개하지 말고 마지막 정상본을 유지해야 한다.
    최신 파일 마지막 줄의 미완성 기록(append 도중 종료)은
    incomplete_tail로 따로 세고 보류 사유에서 제외한다.
    """
    paths = sorted(glob.glob(os.path.join(log_dir, "decisions-*.jsonl"))
                   + glob.glob(os.path.join(log_dir, "intraday-*.jsonl")))
    diag = {
        "log_file_count": len(paths),
        "record_count": 0,
        "corrupt_line_count": 0,
        "incomplete_tail_count": 0,
        "non_dict_count": 0,
        "invalid_date_count": 0,
        "invalid_field_count": 0,
        "dry_run_record_count": 0,
        "quarantined_count": 0,
    }
    # 승인 격리 목록: 사람이 사유를 적어 승인한 특정 파일의
    # 특정 줄만 집계에서 빼고 보류 사유에서도 제외한다. 형식은
    # logs/summary_quarantine.json의 [{"file":...,
    # "line_sha256":..., "reason":..., "approved_by":...,
    # "date":...}] 목록이다. 같은 문자열이 다른 파일·날짜에
    # 다시 나오면 자동 격리되지 않는다.
    quarantine = set()
    qpath = os.path.join(log_dir, "summary_quarantine.json")
    if os.path.exists(qpath):
        try:
            with open(qpath, encoding="utf-8") as f:
                qdata = json.load(f)
            def _q_ok(q):
                return isinstance(q, dict) \
                    and isinstance(q.get("file"), str) \
                    and q["file"].strip() \
                    and isinstance(q.get("line_sha256"), str) \
                    and re.fullmatch(r"[0-9a-f]{64}",
                                     q["line_sha256"]) \
                    and isinstance(q.get("reason"), str) \
                    and q["reason"].strip() \
                    and isinstance(q.get("approved_by"), str) \
                    and q["approved_by"].strip() \
                    and _valid_date(q.get("date"))
            if not isinstance(qdata, list) \
                    or any(not _q_ok(q) for q in qdata):
                raise ValueError("격리 목록 형식 오류")
            quarantine = {(q["file"], q["line_sha256"])
                          for q in qdata}
        except (OSError, ValueError, UnicodeError):
            diag["corrupt_line_count"] += 1
    records: list[dict] = []
    def _file_day(path):
        match = re.search(r"-(\d{8})\.jsonl\Z", os.path.basename(path))
        return match.group(1) if match else ""
    # 꼬리 면제는 스트림(decisions/intraday)별 최신 파일에 적용
    newest = set()
    for prefix in ("decisions-", "intraday-"):
        group = [p for p in paths
                 if os.path.basename(p).startswith(prefix)]
        if group:
            newest.add(max(group, key=lambda p: (_file_day(p), p)))
    for path in paths:
        try:
            with open(path, encoding="utf-8") as f:
                raw = f.read()
        except (OSError, UnicodeError):
            diag["corrupt_line_count"] += 1
            continue
        lines = raw.splitlines()
        last_nonempty = max(
            (i for i, line in enumerate(lines) if line.strip()),
            default=-1)
        for i, line in enumerate(lines):
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line,
                                    parse_constant=_reject_constant)
            except ValueError as e:
                if (os.path.basename(path),
                        hashlib.sha256(line.encode()).hexdigest()) \
                        in quarantine:
                    diag["quarantined_count"] += 1
                    continue
                # append 도중 종료된 꼬리만 미완성으로 본다. 오류
                # 위치가 줄 끝 근처인 절단형 오류만 해당하고,
                # 중간이 깨진 영구 손상은 corrupt로 남긴다.
                def _unclosed(text):
                    depth = 0
                    in_str = False
                    esc = False
                    for ch in text:
                        if in_str:
                            if esc:
                                esc = False
                            elif ch == "\\":
                                esc = True
                            elif ch == '"':
                                in_str = False
                        elif ch == '"':
                            in_str = True
                        elif ch in "{[":
                            depth += 1
                        elif ch in "}]":
                            depth -= 1
                    return depth > 0 or in_str
                truncated = isinstance(e, json.JSONDecodeError) \
                    and _unclosed(line) and (
                        e.msg.startswith("Unterminated string")
                        or (e.pos >= len(line)
                            and e.msg.startswith(
                                ("Expecting value",
                                 "Expecting ',' delimiter",
                                 "Expecting ':' delimiter",
                                 "Expecting property name"))))
                if path in newest and i == last_nonempty \
                        and truncated \
                        and not raw.endswith(("\n", "\r")):
                    diag["incomplete_tail_count"] += 1
                else:
                    diag["corrupt_line_count"] += 1
                continue
            if not isinstance(record, dict):
                if (os.path.basename(path),
                        hashlib.sha256(line.encode()).hexdigest()) \
                        in quarantine:
                    diag["quarantined_count"] += 1
                else:
                    diag["non_dict_count"] += 1
                continue
            if not _valid_date(record.get("date")):
                if (os.path.basename(path),
                        hashlib.sha256(line.encode()).hexdigest()) \
                        in quarantine:
                    diag["quarantined_count"] += 1
                else:
                    diag["invalid_date_count"] += 1
                continue
            invalid = False
            record_type = record.get("record_type")
            _KNOWN_TYPES = {
                None, "decision", "sell", "execution", "shadow",
                "candidate_queue", "candidate_funnel",
                "candidate_watch", "watch_panel", "intraday",
                "intraday_error", "order_intent", "reconciliation",
                "execution_plan", "shadow_execution_plan",
            }
            if record_type is not None and (
                    not isinstance(record_type, str)
                    or record_type not in _KNOWN_TYPES):
                invalid = True
            for field in _BOOL_FIELDS:
                if field in record and record[field] is not None \
                        and type(record[field]) is not bool:
                    invalid = True
            # 유형별 필수 판단값: 누락·null이면 미확인 판단을
            # 비차단/미주문으로 집계하지 않고 보류한다.
            required_bool = {
                None: ("blocked", "ordered"),
                "decision": ("blocked", "ordered"),
                "sell": ("sold",),
                "execution": ("ordered",),
            }.get(record_type if isinstance(record_type, str)
                       or record_type is None else "unknown", ())
            if any(type(record.get(f)) is not bool
                   for f in required_bool):
                invalid = True
            if record.get("record_type") in (None, "decision",
                                             "sell", "execution"):
                code = record.get("stock_code")
                if not isinstance(code, str) or not _CODE_RE.match(code):
                    invalid = True
            if record.get("record_type") == "sell" \
                    and "sell_qty" in record \
                    and type(record["sell_qty"]) is not int:
                invalid = True
            # dry-run execution은 정상 생산물이다(주문 표시 없음,
            # 게이트 표본 제외). 주문 표시까지 있으면 오염이다.
            dry = record.get("dry_run") is True and (
                record.get("record_type") in (
                    None, "decision", "sell", "shadow",
                    "candidate_queue")
                or (record.get("record_type") == "execution"
                    and record.get("ordered") is True))
            if (invalid or dry) and (
                    os.path.basename(path),
                    hashlib.sha256(line.encode()).hexdigest()) \
                    in quarantine:
                diag["quarantined_count"] += 1
                continue
            if invalid:
                diag["invalid_field_count"] += 1
            if dry:
                diag["dry_run_record_count"] += 1
            records.append(record)
    diag["record_count"] = len(records)
    reasons = []
    if not paths:
        reasons.append("no_log_files")
    elif not records:
        reasons.append("no_records")
    if diag["corrupt_line_count"]:
        reasons.append("corrupt_lines")
    if diag["non_dict_count"]:
        reasons.append("non_dict_records")
    if diag["invalid_date_count"]:
        reasons.append("invalid_dates")
    if diag["invalid_field_count"]:
        reasons.append("invalid_fields")
    if diag["dry_run_record_count"]:
        reasons.append("dry_run_records")
    diag["hold_reasons"] = reasons
    return records, diag


def load_logs(log_dir: str = LOG_DIR) -> list[dict]:
    """기존 호출자용. 깨진 입력은 진단 없이 조용히 버리지 않는다.

    부분 집계가 정상으로 보이는 것을 막기 위해 보류 사유가
    있으면 ValueError를 던진다. export는 진단판을 직접 쓴다.
    """
    records, diag = load_logs_with_diagnostics(log_dir)
    serious = [r for r in diag["hold_reasons"]
               if r not in ("no_log_files", "no_records")]
    if serious:
        raise ValueError(
            "운영 로그 입력이 완전하지 않습니다: "
            + ",".join(serious))
    return records


def dedupe_records(records: list[dict]) -> list[dict]:
    """같은 날 재실행으로 통째로 반복된 실행(run)을 한 번만 센다.

    SSH 단절 등으로 같은 판단 실행이 로그에 여러 번 append돼도
    공개 숫자가 부풀지 않게, run_at만 다르고 기록 집합이 완전히
    같은 실행은 첫 것만 남긴다. 서로 다른 실행에서 우연히 같은
    기록(예: 보유 종목 skip)이 나와도 각각 센다.
    """
    def record_key(r: dict) -> str:
        return json.dumps({k: v for k, v in r.items() if k != "run_at"},
                          sort_keys=True, ensure_ascii=False, default=str)

    runs: dict[str, list[dict]] = {}
    order: list[str] = []
    for r in records:
        run_at = str(r.get("run_at") or "")
        if run_at not in runs:
            runs[run_at] = []
            order.append(run_at)
        runs[run_at].append(r)
    seen_signatures = set()
    out = []
    for run_at in order:
        group = runs[run_at]
        if run_at:  # run_at 없는 옛 기록은 그대로 둔다
            signature = tuple(sorted(record_key(r) for r in group))
            if signature in seen_signatures:
                continue
            seen_signatures.add(signature)
        out.extend(group)
    return out


def summarize(records: list[dict]) -> dict:
    raw_count = len(records)
    records = [r for r in records
               if isinstance(r, dict) and _valid_date(r.get("date"))]
    invalid_record_count = raw_count - len(records)
    records = dedupe_records(records)
    dates = sorted({r["date"] for r in records})
    decisions = [r for r in records
                 if r.get("record_type") in (None, "decision")]
    sells = [r for r in records if r.get("record_type") == "sell"]
    executions = [r for r in records
                  if r.get("record_type") == "execution"]
    shadow_latest: dict[str, dict] = {}
    shadow_ambiguous: set[str] = set()
    for r in records:
        if r.get("record_type") != "shadow" \
                or not isinstance(r.get("profile"), str) \
                or not r["profile"]:
            continue
        prev = shadow_latest.get(r["profile"])
        if prev is None or r["date"] > prev["date"]:
            shadow_latest[r["profile"]] = r
            shadow_ambiguous.discard(r["profile"])
        elif r["date"] == prev["date"]:
            # 같은 날짜에 서로 다른 최신값이 있으면 어느 쪽이
            # 최종인지 파일 순서로 정하지 않는다.
            keys = ("status", "equity_krw", "return_pct",
                    "max_drawdown_pct", "invested_pct",
                    "shadow_version", "shadow_start_date")
            if _finite_number((r.get("config") or {}).get(
                    "total_budget") if isinstance(
                        r.get("config"), dict) else None) != \
                    _finite_number((prev.get("config") or {}).get(
                        "total_budget") if isinstance(
                            prev.get("config"), dict) else None):
                shadow_ambiguous.add(r["profile"])
            if any(r.get(k) != prev.get(k) for k in keys):
                shadow_ambiguous.add(r["profile"])
            if str(r.get("run_at") or "") > str(prev.get("run_at") or ""):
                shadow_latest[r["profile"]] = r
    shadow_profiles = {
        name: {
            "profile_label": r.get("profile_label")
            if isinstance(r.get("profile_label"), str) else None,
            "last_date": r.get("date"),
            "status": r.get("status")
            if isinstance(r.get("status"), str) else None,
            "equity_krw": _finite_number(r.get("equity_krw")),
            "return_pct": _finite_number(r.get("return_pct")),
            "daily_return_pct": _finite_number(
                r.get("daily_return_pct")),
            "invested_pct": _finite_number(r.get("invested_pct")),
            "invested_krw": _finite_number(r.get("invested_krw")),
            "cash_krw": _finite_number(r.get("cash_krw")),
            "cash_pct": _finite_number(r.get("cash_pct")),
            "total_budget": _finite_number(
                (r.get("config") if isinstance(r.get("config"), dict)
                 else {}).get("total_budget")),
            "position_count": r.get("position_count")
            if type(r.get("position_count")) is int
            and r["position_count"] >= 0 else None,
            "max_drawdown_pct": _finite_number(
                r.get("max_drawdown_pct")),
            "shadow_version": r.get("shadow_version")
            if type(r.get("shadow_version")) is int else None,
            "shadow_start_date": r.get("shadow_start_date")
            if _valid_date(r.get("shadow_start_date")) else None,
            "buy_krw": _finite_number(r.get("buy_krw")),
            "sell_krw": _finite_number(r.get("sell_krw")),
            "cumulative_buy_krw": _finite_number(
                r.get("cumulative_buy_krw")),
            "cumulative_sell_krw": _finite_number(
                r.get("cumulative_sell_krw")),
        }
        for name, r in shadow_latest.items()
    }
    def _short_term_decision(r):
        st = r.get("short_term")
        return st.get("decision") if isinstance(st, dict) else None

    blocked = [r for r in decisions if r.get("blocked") is True]
    ordered = [r for r in decisions + executions
               if r.get("ordered") is True]
    deferred = [r for r in decisions if r.get("order_status") == "deferred"
                or _short_term_decision(r) == "DEFER"]
    excluded_st = [r for r in decisions
                   if r.get("order_status") == "excluded_short_term"
                   or _short_term_decision(r) == "EXCLUDE"]
    blocked_counter = Counter(
        (r["stock_code"],
         r["corp_name"] if isinstance(r.get("corp_name"), str) else "")
        for r in blocked
        if isinstance(r.get("stock_code"), str)
        and _CODE_RE.match(r["stock_code"]))
    sold_counter = Counter(
        (r["stock_code"],
         r["corp_name"] if isinstance(r.get("corp_name"), str) else "")
        for r in sells if r.get("sold") is True
        and isinstance(r.get("stock_code"), str)
        and _CODE_RE.match(r["stock_code"]))
    queue_records = [r for r in records
                     if r.get("record_type") == "candidate_queue"]
    ml_decisions = [r for r in decisions if r.get("ml_brake") is True]
    ml_brake_summary = {
        "decision_count": len(ml_decisions),
        "selected_count": len([r for r in ml_decisions
                               if r.get("candidate_source") in (
                                   "liquidity_core", "hidden_gem")]),
        "warning_uplift_count": len([
            r for r in ml_decisions
            if type(r.get("ml_warning_uplift")) is int
            and r["ml_warning_uplift"] > 0]),
        "queue_count": len([r for r in queue_records
                            if r.get("ml_brake") is True]),
        "queue_demoted_count": len([
            r for r in queue_records
            if r.get("ml_queue_demoted") is True]),
        "score_missing_count": len([
            r for r in decisions
            if r.get("ml_score_status") == "missing"]),
        "score_error_count": len([
            r for r in records if r.get("ml_score_error")]),
    }
    # ML 그림자 쌍 차이: 평가일·시작일·버전·상태·예산이 모두
    # 같을 때만 같은 조건 비교다. 하나라도 다르면 차이를 만들지
    # 않고 보류 사유만 남긴다(날짜 다른 쌍이 정상 차이로 보이는
    # 것을 막는다). 인과 효과 표현은 이 게이트만으로 보장되지
    # 않으므로 공개 문구는 "쌍 차이"까지만 쓴다.
    ml_pair = None
    ml_pair_status = "missing_profile"
    brake_p = shadow_profiles.get("ml_brake")
    no_brake_p = shadow_profiles.get("ml_no_brake")
    if brake_p and no_brake_p:
        if shadow_ambiguous & {"ml_brake", "ml_no_brake"}:
            ml_pair_status = "ambiguous_latest"
        elif brake_p.get("last_date") != no_brake_p.get("last_date"):
            ml_pair_status = "date_mismatch"
        elif brake_p.get("status") != "virtual_v2" \
                or no_brake_p.get("status") != "virtual_v2":
            ml_pair_status = "status_mismatch"
        elif brake_p.get("shadow_version") is None \
                or brake_p.get("shadow_version") \
                != no_brake_p.get("shadow_version"):
            ml_pair_status = "version_mismatch"
        elif not brake_p.get("shadow_start_date") \
                or brake_p.get("shadow_start_date") \
                != no_brake_p.get("shadow_start_date"):
            ml_pair_status = "start_date_mismatch"
        elif brake_p.get("total_budget") is None \
                or brake_p.get("total_budget") \
                != no_brake_p.get("total_budget"):
            ml_pair_status = "budget_mismatch"
        elif any(brake_p.get(k) is None or no_brake_p.get(k) is None
                 for k in ("equity_krw", "return_pct",
                           "max_drawdown_pct", "invested_pct")):
            ml_pair_status = "missing_metrics"
        else:
            ml_pair_status = "ok"
            ml_pair = {
                "last_date": brake_p.get("last_date"),
                "equity_diff_krw": round(
                    brake_p["equity_krw"] - no_brake_p["equity_krw"], 2),
                "return_diff_pct": round(
                    brake_p["return_pct"] - no_brake_p["return_pct"], 2),
                "max_drawdown_diff_pct": round(
                    brake_p["max_drawdown_pct"]
                    - no_brake_p["max_drawdown_pct"], 2),
                "invested_diff_pct": round(
                    brake_p["invested_pct"]
                    - no_brake_p["invested_pct"], 2),
            }
    # 게이트 그림자 실험 집계: 조합별 가상 판정 수와 실주문
    # 조합(-5%/+7%)과 달라진 횟수. 수익률 비교는 재생 분석
    # (gate_shadow_analysis.py)이 맡고, 여기서는 기록이 쌓이는지
    # 와 조합이 실제로 갈리는지(live와 다른 판정 수)만 본다.
    gate_combos: dict[str, dict] = {}
    gate_observations = 0
    for r in executions:
        shadow = r.get("gate_shadow")
        combos = shadow.get("combos") if isinstance(shadow, dict) \
            else None
        if not isinstance(combos, list) or not combos \
                or not gate_shadow_eligible(r):
            continue
        combos = [c for c in combos if isinstance(c, dict)
                  and _finite_number(c.get("down_pct")) is not None
                  and _finite_number(c.get("up_pct")) is not None
                  and c.get("action") in ("EXECUTE", "WAIT", "SKIP")]
        if not combos:
            continue
        # 한 주를 살 수 없는 관측(planned<현재가)은 요약 관측
        # 수에서 뺀다. 재생 분석은 조합별 종결을 위해 기록을
        # 보지만, 모니터링 숫자는 살 수 있는 관측 기준이다.
        raw_price = r.get("current_price")
        if type(raw_price) is int:
            price = raw_price
        elif isinstance(raw_price, str) \
                and re.fullmatch(r"[0-9]+", raw_price.strip()):
            price = int(raw_price)
        else:
            continue
        if price <= 0 or price > r["planned_amount_krw"]:
            continue
        gate_observations += 1
        live_action = next((c["action"] for c in combos
                            if c.get("is_live") is True), None)
        for c in combos:
            key = f"{c['down_pct']:+g}/{c['up_pct']:+g}"
            agg = gate_combos.setdefault(key, {
                "down_pct": c["down_pct"], "up_pct": c["up_pct"],
                "is_live": c.get("is_live") is True,
                "execute": 0, "wait": 0, "skip": 0, "gated": 0,
                "differs_from_live": 0})
            agg[c["action"].lower()] = agg.get(c["action"].lower(), 0) + 1
            if c.get("gated") is True:
                agg["gated"] += 1
            if live_action is not None and c["action"] != live_action:
                agg["differs_from_live"] += 1
    gate_shadow_summary = {
        "observations": gate_observations,
        "combos": [gate_combos[k] for k in sorted(
            gate_combos,
            key=lambda k: (gate_combos[k]["down_pct"],
                           gate_combos[k]["up_pct"]))],
    }
    return {
        "operating_days": len(dates),
        "duplicate_records_removed":
            raw_count - invalid_record_count - len(records),
        "invalid_record_count": invalid_record_count,
        "first_date": dates[0] if dates else None,
        "last_date": dates[-1] if dates else None,
        "total_decisions": len(decisions),
        "blocked_count": len(blocked),
        "blocked_ratio_pct": round(100 * len(blocked) / len(decisions), 1)
                             if decisions else 0.0,
        "passed_count": len(decisions) - len(blocked),
        "order_count": len(ordered),
        "planned_count": len([r for r in decisions
                              if r.get("order_status") == "planned"]),
        "execution_count": len([r for r in executions
                                if r.get("ordered") is True]),
        "deferred_count": len(deferred),
        "excluded_short_term_count": len(excluded_st),
        "sell_check_count": len(sells),
        "sell_planned_count": len([
            r for r in sells
            if type(r.get("sell_qty")) is int and r["sell_qty"] > 0]),
        "sell_count": len([r for r in sells if r.get("sold") is True]),
        "sold_stocks": [
            {"stock_code": code, "corp_name": name, "times_sold": n}
            for (code, name), n in sold_counter.most_common()
        ],
        "shadow_profiles": shadow_profiles,
        "gate_shadow": gate_shadow_summary,
        "ml_brake": ml_brake_summary,
        "ml_shadow_pair": ml_pair,
        "ml_shadow_pair_status": ml_pair_status,
        "blocked_stocks": [
            {"stock_code": code, "corp_name": name, "times_blocked": n}
            for (code, name), n in blocked_counter.most_common()
        ],
    }


# 공개 ops_summary 허용 목록(최상위+중첩). 차단 목록 방식이
# 아니라 여기 없는 키는 새 키가 생겨도 공개로 나가지 않는다.
# 종목 실명 목록(sold_stocks/blocked_stocks)과 그림자 선택
# 종목·계획 파일·계획 금액·cost는 공개하지 않는다.
_PUBLIC_TOP_KEYS = (
    "operating_days", "duplicate_records_removed", "first_date",
    "last_date", "total_decisions", "blocked_count",
    "blocked_ratio_pct", "passed_count", "order_count",
    "planned_count", "execution_count", "deferred_count",
    "excluded_short_term_count", "sell_check_count",
    "sell_planned_count", "sell_count",
)
_PUBLIC_SHADOW_KEYS = (
    "profile_label", "last_date", "status", "equity_krw",
    "return_pct", "daily_return_pct", "invested_pct",
    "invested_krw", "cash_krw", "cash_pct", "total_budget",
    "position_count", "max_drawdown_pct", "shadow_version",
    "shadow_start_date", "buy_krw", "sell_krw",
    "cumulative_buy_krw", "cumulative_sell_krw",
)
_PUBLIC_GATE_COMBO_KEYS = (
    "down_pct", "up_pct", "is_live", "execute", "wait", "skip",
    "gated", "differs_from_live",
)
_PUBLIC_ML_BRAKE_KEYS = (
    "decision_count", "selected_count", "warning_uplift_count",
    "queue_count", "queue_demoted_count", "score_missing_count",
    "score_error_count",
)
_PUBLIC_ML_PAIR_KEYS = (
    "last_date", "equity_diff_krw", "return_diff_pct",
    "max_drawdown_diff_pct", "invested_diff_pct",
)


def _clean_public(value):
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {k: _clean_public(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_clean_public(v) for v in value]
    return value


_STRING_KEYS = {"first_date", "last_date", "profile_label",
                "status", "shadow_start_date"}
_BOOL_KEYS = {"is_live"}


def _pick(source, keys) -> dict:
    # 허용 키의 값은 전부 타입이 맞는 스칼라여야 한다. 기존
    # 공개본에 중첩 객체·문자열 숫자·bool이 들어 있어도
    # 재공개되지 않게 여기서 떨어뜨린다.
    source = source if isinstance(source, dict) else {}
    out = {}
    for k in keys:
        value = source.get(k)
        if k in _STRING_KEYS:
            out[k] = value if isinstance(value, str) else None
        elif k in _BOOL_KEYS:
            out[k] = value if type(value) is bool else None
        else:
            out[k] = _finite_number(value)
    return out


def public_summary(summary: dict) -> dict:
    """summarize 결과에서 공개 허용 목록만 남긴 복사본."""
    summary = summary if isinstance(summary, dict) else {}
    out = _pick(summary, _PUBLIC_TOP_KEYS)
    profiles = summary.get("shadow_profiles")
    out["shadow_profiles"] = {
        name: _pick(profile, _PUBLIC_SHADOW_KEYS)
        for name, profile in (profiles.items()
                              if isinstance(profiles, dict) else [])
    }
    gate = summary.get("gate_shadow")
    gate = gate if isinstance(gate, dict) else {}
    combos = gate.get("combos")
    observations = gate.get("observations")
    out["gate_shadow"] = {
        "observations": observations
        if type(observations) is int and observations >= 0 else None,
        "combos": [_pick(c, _PUBLIC_GATE_COMBO_KEYS)
                   for c in combos if isinstance(c, dict)]
        if isinstance(combos, list) else [],
    }
    out["ml_brake"] = _pick(summary.get("ml_brake"),
                            _PUBLIC_ML_BRAKE_KEYS)
    pair = summary.get("ml_shadow_pair")
    out["ml_shadow_pair"] = _pick(pair, _PUBLIC_ML_PAIR_KEYS) \
        if isinstance(pair, dict) else None
    status = summary.get("ml_shadow_pair_status")
    out["ml_shadow_pair_status"] = status \
        if isinstance(status, str) else None
    return out


def format_summary(s: dict) -> str:
    if not s["total_decisions"]:
        return "운영 기록이 없습니다. daily_run.py를 먼저 실행하세요."
    lines = [
        f"운영 일수: {s['operating_days']}일 ({s['first_date']} ~ {s['last_date']})",
        f"총 판단: {s['total_decisions']}건 "
        f"(통과 {s['passed_count']}건, 차단 {s['blocked_count']}건, "
        f"차단 비율 {s['blocked_ratio_pct']}%)",
        f"단기 연기: {s.get('deferred_count', 0)}건, "
        f"단기 제외: {s.get('excluded_short_term_count', 0)}건",
        f"모의 주문: {s['order_count']}건 "
        f"(실행 창 주문 {s.get('execution_count', 0)}건, "
        f"계획 {s.get('planned_count', 0)}건)",
        f"매도 점검: {s.get('sell_check_count', 0)}건, "
        f"매도 계획: {s.get('sell_planned_count', 0)}건, "
        f"모의 매도: {s.get('sell_count', 0)}건",
    ]
    profiles = s.get("shadow_profiles")
    for name in ("bold", "cautious", "ml_brake", "ml_no_brake"):
        p = profiles.get(name) if isinstance(profiles, dict) else None
        if isinstance(p, dict) and all(
                _finite_number(p.get(k)) is not None
                for k in ("equity_krw", "return_pct",
                          "daily_return_pct")):
            lines.append(
                f"그림자 {p['profile_label']}: 평가액 {p['equity_krw']:,}원, "
                f"누적 {p['return_pct']:+.2f}%, 당일 {p['daily_return_pct']:+.2f}%, "
                f"투자 {p['invested_pct']}%, 현금 {p['cash_pct']}% "
                f"({p['last_date']}, 실제 주문 없음)")
    ml = s.get("ml_brake") or {}
    if ml:
        lines.append(
            f"ML 브레이크: 판단 {ml.get('decision_count', 0)}건, "
            f"경고 상향 {ml.get('warning_uplift_count', 0)}건, "
            f"대기열 후순위 {ml.get('queue_demoted_count', 0)}건")
    gate = s.get("gate_shadow")
    gate = gate if isinstance(gate, dict) else {}
    combos = [c for c in gate.get("combos") or []
              if isinstance(c, dict)]
    live = next((c for c in combos if c.get("is_live") is True), None)
    if gate.get("observations") and live is not None:
        differs = max((c.get("differs_from_live") or 0
                       for c in combos), default=0)
        lines.append(
            f"게이트 그림자: 관측 {gate['observations']}건, "
            f"실주문 조합({live['down_pct']:+g}%/{live['up_pct']:+g}%) "
            f"게이트 {live['gated']}건, 조합 간 최대 판정 차이 {differs}건 "
            "(기록 전용, 주문 무관)")
    pair = s.get("ml_shadow_pair")
    if isinstance(pair, dict) and all(
            _finite_number(pair.get(k)) is not None
            for k in ("equity_diff_krw", "return_diff_pct")):
        lines.append(
            f"ML 그림자 쌍 차이(브레이크-무브레이크): "
            f"평가액 {pair['equity_diff_krw']:,}원, "
            f"누적 {pair['return_diff_pct']:+.2f}%p")
    lines.append("차단 종목:")
    blocked_stocks = s.get("blocked_stocks")
    if isinstance(blocked_stocks, list) and blocked_stocks:
        for b in blocked_stocks:
            if not isinstance(b, dict):
                continue
            lines.append(f"  {b['stock_code']} {b['corp_name']} "
                         f"({b['times_blocked']}회 차단)")
    else:
        lines.append("  없음")
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser(description="운영 기록 요약")
    ap.add_argument("--log-dir", default=LOG_DIR)
    ap.add_argument("--json", action="store_true", help="JSON으로 출력")
    args = ap.parse_args()
    s = summarize(load_logs(args.log_dir))
    print(json.dumps(s, ensure_ascii=False, indent=2) if args.json
          else format_summary(s))


if __name__ == "__main__":
    main()
